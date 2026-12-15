from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from bot.ai import parse_reply
from bot.config import Config
from bot.features import stock_features
from bot.risk import plan

CFG = Config()


def st(**kw):
    base = {"equity": 2500.0, "exposure": 0.0, "n_positions": 0, "pending_entries": 0, "positions": {},
            "candidates": {"ABC": {"sym": "ABC", "price": 10.0, "atr5m": 0.05, "shortable": True},
                           "XYZ": {"sym": "XYZ", "price": 50.0, "atr5m": 0.2, "shortable": False}},
            "entries_allowed": True, "halted": False, "buying_power": 5000}
    base.update(kw)
    return base


def d(sym, act, usd=None, stop=None):
    return {"symbol": sym, "action": act, "usd": usd, "stop": stop, "reason": "test"}


def test_position_cap_whole_shares_and_stop():
    acts, rows = plan([d("ABC", "buy", 500, 9.8)], st(), CFG)
    a = acts[0]
    assert a["qty"] == 19 and a["notional"] <= 200 and a["stop"] == 9.8 and a["stop"] < a["price"]


def test_total_exposure_cap():
    acts, _ = plan([d("ABC", "buy", 200, 9.8)], st(exposure=1950), CFG)
    assert acts[0]["notional"] <= 50


def test_max_positions():
    _, rows = plan([d("ABC", "buy")], st(n_positions=10), CFG)
    assert rows[0]["outcome"] == "avvist"


def test_no_short_under_2000():
    _, rows = plan([d("ABC", "short", 200, 10.2)], st(equity=1999), CFG)
    assert rows[0]["outcome"] == "avvist" and rows[0]["short_blocked_low_equity"]


def test_short_requires_borrowable():
    _, rows = plan([d("XYZ", "short", 200, 51)], st(), CFG)
    assert rows[0]["outcome"] == "avvist"


def test_short_ok_and_stop_above():
    acts, _ = plan([d("ABC", "short", 200, 10.3)], st(), CFG)
    assert acts[0]["side"] == "sell" and acts[0]["stop"] > 10


def test_bad_stop_replaced():
    acts, _ = plan([d("ABC", "buy", 200, 11)], st(), CFG)
    assert acts[0]["stop"] < 10
    acts, _ = plan([d("ABC", "buy", 200, 5)], st(), CFG)
    assert acts[0]["stop"] == pytest.approx(9.5)


def test_halted_and_time():
    assert plan([d("ABC", "buy")], st(halted=True), CFG)[1][0]["outcome"] == "avvist"
    assert plan([d("ABC", "buy")], st(entries_allowed=False), CFG)[1][0]["outcome"] == "avvist"


def test_not_in_candidates_and_close_needs_position():
    _, rows = plan([d("ZZZ", "buy"), d("QQQQ", "close")], st(), CFG)
    assert all(r["outcome"] == "avvist" for r in rows)


def test_close_and_tighten():
    pos = {"ABC": {"side": "long", "qty": 10, "stop": 9.5, "stop_order_id": "x", "price": 10.0}}
    acts, _ = plan([d("ABC", "hold", stop=9.7)], st(positions=pos, n_positions=1), CFG)
    assert acts[0]["type"] == "tighten"
    acts, _ = plan([d("ABC", "hold", stop=9.0)], st(positions=pos, n_positions=1), CFG)
    assert acts == []
    acts, _ = plan([d("ABC", "close")], st(positions=pos, n_positions=1), CFG)
    assert acts[0]["type"] == "close"


def test_parse_strict():
    r = parse_reply('{"market_view":"x","decisions":[{"symbol":"abc","action":"BUY","usd":150,"stop":9.8,"reason":"r"}]}')
    assert r["decisions"][0]["symbol"] == "ABC" and r["decisions"][0]["action"] == "buy"
    for bad in ["", "kjøp ABC", '{"decisions":"x"}', '{"decisions":[{"symbol":"ABC","action":"yolo"}]}',
                '{"decisions":[{"symbol":"ABC","action":"buy","usd":-5}]}']:
        with pytest.raises(Exception):
            parse_reply(bad)


def test_features():
    now = pd.Timestamp("2026-12-14 11:00", tz="America/New_York")
    bars = []
    for day in range(8, 15):
        if pd.Timestamp(f"2026-12-{day:02d}").weekday() >= 5:
            continue
        t = pd.Timestamp(f"2026-12-{day:02d} 09:30", tz="America/New_York")
        for i in range(78 if day < 14 else 18):
            px = 10 + i * 0.01
            bars.append({"t": (t + timedelta(minutes=5 * i)).tz_convert("UTC").isoformat(), "o": px, "h": px + 0.05,
                         "l": px - 0.05, "c": px, "v": 1000 * (2 if day == 14 else 1), "vw": px})
    daily = [{"t": f"2026-11-{d:02d}T05:00:00Z", "o": 10, "h": 10.5, "l": 9.5, "c": 10, "v": 1e6} for d in range(1, 30)]
    snap = {"latestTrade": {"p": 10.3}, "prevDailyBar": {"c": 10.0}, "dailyBar": {"v": 36000}}
    f = stock_features("ABC", snap, bars, daily, now, spy_chg=0.5)
    assert f["chg_pct"] == 3.0 and f["vs_vwap"] == "over" and f["vs_or"] == "over"
    assert f["rvol"] == pytest.approx(2.0, rel=0.05) and f["atr_d"] == 1.0 and f["vs_spy"] == "sterkere"


def test_fractional_buy_only_when_enabled_and_fractionable():
    import copy
    cfg = copy.copy(CFG)
    cfg.fractional, cfg.max_position_usd, cfg.max_total_exposure = True, 40.0, 97.0
    s = st(equity=97.0, buying_power=97.0)
    s["candidates"]["BIG"] = {"sym": "BIG", "price": 180.0, "atr5m": 0.5, "shortable": True, "fractionable": True}
    s["candidates"]["NOF"] = {"sym": "NOF", "price": 180.0, "atr5m": 0.5, "shortable": True, "fractionable": False}
    acts, rows = plan([d("BIG", "buy", 40, 178.0), d("NOF", "buy", 40, 178.0)], s, cfg)
    assert len(acts) == 1 and acts[0]["symbol"] == "BIG" and 0 < acts[0]["qty"] < 1
    assert acts[0]["notional"] <= 40.0
    cfg.fractional = False
    acts, _ = plan([d("BIG", "buy", 40, 178.0)], s, cfg)
    assert acts == []


def test_live_guards(monkeypatch):
    import pytest
    from bot.config import Config
    from bot.alpaca import Alpaca
    monkeypatch.setenv("ALPACA_API_KEY", "AKTESTLIVE")
    monkeypatch.delenv("LIVE_TRADING", raising=False)
    with pytest.raises(SystemExit):                      # live-nøkkel uten live-modus
        Alpaca(Config())
    monkeypatch.setenv("LIVE_TRADING", "true")           # live uten bekreftelsestekst: forblir paper
    assert Config().live_trading is False
    monkeypatch.setenv("LIVE_CONFIRM", "JA-EKTE-PENGER")
    assert Alpaca(Config()).base == "https://api.alpaca.markets"
    monkeypatch.setenv("ALPACA_API_KEY", "PKTEST")       # paper-nøkkel i live-modus
    with pytest.raises(SystemExit):
        Alpaca(Config())


def test_system_prompt_unchanged_for_paper_and_scaled_for_live(monkeypatch):
    from bot.config import Config
    from bot.ai import make_system, SYSTEM
    for k in ("LIVE_TRADING", "FRACTIONAL", "MAX_POSITION_USD", "MAX_TOTAL_USD", "MAX_POSITIONS", "DAILY_LOSS_USD", "ROUND_MINUTES"):
        monkeypatch.delenv(k, raising=False)
    assert make_system(Config()) == SYSTEM
    monkeypatch.setenv("MAX_POSITION_USD", "35"); monkeypatch.setenv("MAX_TOTAL_USD", "90")
    monkeypatch.setenv("MAX_POSITIONS", "3"); monkeypatch.setenv("DAILY_LOSS_USD", "8")
    monkeypatch.setenv("FRACTIONAL", "true")
    s = make_system(Config())
    assert "maks 35 USD per posisjon" in s and "-8 USD" in s and "maks 3 posisjoner" in s and "brøkaksjer" in s


def test_live_log_only_posts_in_live_mode(monkeypatch):
    from bot import notify as N
    calls = []

    class R:
        def raise_for_status(self): pass
        def json(self): return {"number": 7}
    monkeypatch.setattr(N.requests, "post", lambda *a, **k: calls.append((a, k)) or R())
    monkeypatch.setenv("GITHUB_REPOSITORY", "x/y"); monkeypatch.setenv("GITHUB_TOKEN", "t")
    n = N.Notifier({}, False, live=False)
    n.live_log("2026-12-15", "hei")
    assert calls == []                                   # paper-boten posterer ikke
    st = {}
    n = N.Notifier(st, False, live=True)
    n.live_log("2026-12-15", "runde 1"); n.live_log("2026-12-15", "runde 2")
    assert len(calls) == 3 and st["live_issue"] == 7     # ett issue + to kommentarer


def test_parse_reply_tolerates_zero_usd():
    from bot.ai import parse_reply
    r = parse_reply('{"market_view":"x","decisions":['
                    '{"symbol":"AAA","action":"hold","usd":0,"stop":0,"reason":"r"},'
                    '{"symbol":"BBB","action":"close","usd":0,"reason":"r"},'
                    '{"symbol":"CCC","action":"buy","usd":0,"reason":"r"},'
                    '{"symbol":"DDD","action":"buy","usd":25,"stop":9.5,"reason":"r"}]}')
    syms = [d["symbol"] for d in r["decisions"]]
    assert syms == ["AAA", "BBB", "DDD"]                 # buy med usd 0 droppes, resten beholdes
    assert r["decisions"][0]["usd"] is None and r["decisions"][0]["stop"] is None


def test_safety_uses_planned_ai_stop_for_fractional_fallback():
    from types import SimpleNamespace
    from bot.main import Bot
    placed = []
    api = SimpleNamespace(cancel_order=lambda i: None, close_position=lambda s: placed.append(("close", s)),
                          submit_stop=lambda sym, side, qty, stop: placed.append((sym, side, qty, stop)))
    bot = SimpleNamespace(api=api, cfg=SimpleNamespace(), journal=SimpleNamespace(event=lambda *a, **k: None),
                          notify=SimpleNamespace(send=lambda *a, **k: None),
                          state={"planned_stops": {"ORCL": 104.0, "GONE": 5.0}}, day="d")
    pos = {"ORCL": {"side": "long", "qty": 0.32, "entry": 108.8, "price": 108.9, "stop": None,
                    "stop_order_id": None, "stop_qty": 0}}
    Bot.ensure_stops(bot, {"positions": pos, "orders": [], "entries": []})
    assert placed == [("ORCL", "sell", 0.32, 104.0)]       # AI-ens stop, ikke standardstoppen
    assert "GONE" not in bot.state["planned_stops"]         # utdatert planlagt stop ryddes bort
