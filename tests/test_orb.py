import pandas as pd

from bot import orb as O
from bot.config import Config
from bot.main import Bot
from bot.risk import plan

NY = "America/New_York"


def bars(day, series, start="09:30"):
    """series: liste av (o,h,l,c,v) per 5 min fra start."""
    t0 = pd.Timestamp(f"{day} {start}", tz=NY)
    return [{"t": (t0 + pd.Timedelta(minutes=5 * i)).tz_convert("UTC").isoformat(), "o": o, "h": h, "l": l, "c": c,
             "v": v, "vw": (h + l + c) / 3} for i, (o, h, l, c, v) in enumerate(series)]


def breakout_series():
    s = [(100, 100.4, 99.8, 100.2, 1000), (100.2, 100.5, 100.0, 100.3, 1000), (100.3, 100.6, 100.1, 100.4, 1000)]  # OR 99.8-100.6
    s += [(100.4, 100.5, 100.2, 100.4, 900)] * 3
    s += [(100.4, 101.0, 100.4, 100.9, 1500), (100.9, 101.1, 100.8, 101.0, 1500)]
    return s


def feats_for(series, now, day="2026-12-17"):
    from bot.features import stock_features
    b = bars(day, series)
    daily = [{"t": f"2026-12-{d:02d}T05:00:00Z", "o": 99, "h": 101, "l": 98, "c": 100, "v": 1e6, "vw": 100} for d in range(1, 17)]
    snap = {"latestTrade": {"p": series[-1][3]}, "prevDailyBar": {"c": 100}, "dailyBar": {"v": 9000}}
    return stock_features("TST", snap, b, daily, now), b


def test_entry_signal_on_breakout():
    now = pd.Timestamp("2026-12-17 10:50", tz=NY)
    f, b = feats_for(breakout_series(), now)
    closed = O.last_closed_close(b, now)
    ok, why, stop, _ = O.entry_signal(f, closed, True)
    assert ok, why
    assert stop < f["price"] and stop <= f["or_low"]


def test_no_entry_when_market_weak_or_inside_range():
    now = pd.Timestamp("2026-12-17 10:50", tz=NY)
    f, b = feats_for(breakout_series(), now)
    assert not O.entry_signal(f, O.last_closed_close(b, now), False)[0]
    inside = breakout_series()[:5] + [(100.4, 100.5, 100.3, 100.4, 900)] * 2
    f2, b2 = feats_for(inside, now)
    assert not O.entry_signal(f2, O.last_closed_close(b2, now), True)[0]


def test_exit_needs_min_hold_and_vwap_loss():
    f = {"price": 99.5, "vwap": 100.0}
    assert not O.exit_signal(f, 99.6, 5, 20)[0]
    assert O.exit_signal(f, 99.6, 30, 20)[0]
    assert not O.exit_signal({"price": 100.5, "vwap": 100.0}, 100.4, 30, 20)[0]


def test_plan_accepts_etf_price_with_max_price_raised(monkeypatch):
    monkeypatch.setenv("MAX_PRICE", "2000")
    monkeypatch.setenv("FRACTIONAL", "true")
    monkeypatch.setenv("MAX_POSITION_USD", "60")
    monkeypatch.setenv("MAX_TOTAL_USD", "90")
    monkeypatch.setenv("MAX_POSITIONS", "1")
    monkeypatch.setenv("MIN_STOP_PCT", "0.6")
    cfg = Config()
    st = {"equity": 95.0, "exposure": 0.0, "n_positions": 0, "pending_entries": 0, "positions": {},
          "candidates": {"QQQ": {"sym": "QQQ", "price": 600.0, "atr5m": 1.0, "shortable": False, "fractionable": True}},
          "entries_allowed": True, "halted": False, "buying_power": 95.0}
    acts, rows = plan([{"symbol": "QQQ", "action": "buy", "usd": 60, "stop": 595.0, "reason": "t"}], st, cfg)
    a = acts[0]
    assert a["notional"] <= 60 and a["qty"] > 0 and a["stop"] == 595.0, rows
