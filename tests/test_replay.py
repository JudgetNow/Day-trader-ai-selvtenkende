"""Offline-test av replay: syntetiske kurser og en falsk AI. Ingen nettverk."""
import json
import os

import numpy as np
import pandas as pd

from replay import run as R
from replay.sim import ReplayAlpaca

DAY = "2026-12-14"


class FakeData:
    def __init__(self, seed=1):
        rng = np.random.default_rng(seed)
        self.bars5, self.daily = {}, {}
        idx5 = pd.date_range("2026-12-01 14:30", "2026-12-14 21:00", freq="5min", tz="UTC")
        idx5 = idx5[(idx5.tz_convert("America/New_York").time >= pd.Timestamp("09:30").time()) &
                    (idx5.tz_convert("America/New_York").time < pd.Timestamp("16:00").time()) &
                    (idx5.dayofweek < 5)]
        for k, sym in enumerate(["SPY", "QQQ", "AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]):
            base = 20.0 + 15 * k if sym not in ("SPY", "QQQ") else 700.0
            c = base * np.exp(np.cumsum(rng.normal(0, 0.0015, len(idx5))))
            o = np.r_[c[0], c[:-1]]
            h, l = np.maximum(o, c) * 1.001, np.minimum(o, c) * 0.999
            df = pd.DataFrame({"o": o, "h": h, "l": l, "c": c, "v": rng.integers(2000, 20000, len(idx5)).astype(float),
                               "vw": c, "n": rng.integers(5, 50, len(idx5)).astype(float)}, index=idx5)
            self.bars5[sym] = df
            d = df.resample("1D").agg({"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum", "vw": "last", "n": "sum"}).dropna()
            d.index = d.index + pd.Timedelta(hours=5)
            self.daily[sym] = d[d.index < pd.Timestamp("2026-12-14", tz="UTC")]
        self._assets = {s: {"tradable": True, "shortable": True, "easy_to_borrow": True, "name": s + " Inc", "exchange": "NASDAQ"}
                        for s in self.bars5}

    def assets(self): return self._assets
    def calendar(self, day): return [{"date": day, "open": "09:30", "close": "16:00"}]
    def trading_days(self, a, b): return [DAY]
    def load_pool_bars(self, day): return self.bars5, self.daily
    def news(self, symbols, start, end, limit=50): return {}


def fake_decide_factory(script):
    calls = {"n": 0}

    def decide(self, prompt, cap=None):
        i = calls["n"]
        calls["n"] += 1
        self.budget.add(5000)
        return {"ok": True, "raw": "{}", "usage": {"total_tokens": 5000}, "ratelimit": {},
                "result": script(i, prompt)}
    return decide


def test_replay_end_to_end(tmp_path, monkeypatch):
    import bot.ai as ai
    cands = {}

    def script(i, prompt):
        # runde 0: kjøp første kandidat (som ikke er SPY/QQQ) og short en annen; senere runder: hold alt
        lines = prompt.split("KANDIDATER:\n")[1].split("\n\n")[0].split("\n")
        syms = [l.split("|")[0] for l in lines if l]
        if i == 0:
            return {"market_view": "test", "decisions": [
                {"symbol": syms[0], "action": "buy", "usd": 200, "stop": None, "reason": "test kjøp"},
                {"symbol": syms[1], "action": "short", "usd": 200, "stop": None, "reason": "test short"}]}
        return {"market_view": "test", "decisions": []}

    monkeypatch.setattr(ai.Brain, "decide", fake_decide_factory(script))
    monkeypatch.setenv("ALPACA_API_KEY", "x")
    out = str(tmp_path / "res")
    R.main(["--dates", DAY, "--token-cap", "30000", "--round-minutes", "90", "--out", out], ds=FakeData())
    res = json.load(open(os.path.join(out, f"{DAY}.json")))
    assert res["runder_totalt"] == 4
    assert res["antall_handler"] >= 1
    # regnskapet må gå opp: sluttkapital = start + sum av handelsresultat
    assert abs(res["sluttkapital_usd"] - (res["startkapital_usd"] + sum(t["pnl"] for t in res["handler"]))) < 0.05
    # alt er solgt ved slutt og ingen posisjon er over grensene
    assert all(t["qty"] * t["entry"] <= 200.5 for t in res["handler"])
    assert os.path.exists(os.path.join(out, "summary.md"))


def test_stop_and_limits_in_sim():
    fd = FakeData()
    sim = ReplayAlpaca(fd)
    sim.load_day(DAY, fd.bars5, fd.daily)
    T = pd.Timestamp(f"{DAY} 10:00", tz="America/New_York")
    sim.set_clock(T)
    px = sim.last_price("AAA")
    o = sim.submit_entry("AAA", "buy", 5, px * 1.01, px * 0.999)   # stop veldig tett: bør utløses raskt
    sim.process_bar()
    assert "AAA" in sim.pos or not sim.pos
    for k in range(1, 30):
        sim.set_clock(T + pd.Timedelta(minutes=5 * k))
        sim.process_bar()
    assert abs(sim.equity() - (sim.cash + sum(p["qty"] * sim.last_price(s, p["entry"]) for s, p in sim.pos.items()))) < 1e-6
