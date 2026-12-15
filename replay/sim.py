"""Simulert Alpaca for replay: samme metoder som boten bruker, men data kuttes ved simulert klokke og
ordre fylles mot historiske 5-min-søyler. Ingen nettverk i denne klassen (data hentes av DataSource)."""
import uuid

import numpy as np
import pandas as pd

NY = "America/New_York"
FIVE = pd.Timedelta(minutes=5)
STOP_SLIP = 0.0005     # stopp fylles 0,05 % dårligere enn stoppnivået
MKT_SLIP = 0.0003      # markedsordre (lukking) 0,03 % dårligere enn første kurs


def _iso(ts: pd.Timestamp) -> str:
    return ts.tz_convert("UTC").isoformat().replace("+00:00", "Z")


class ReplayAlpaca:
    def __init__(self, ds, equity0: float = 2500.0):
        self.ds = ds
        self.equity0 = equity0
        self.cash = equity0
        self.clock = None
        self.pos: dict[str, dict] = {}
        self.orders: list[dict] = []
        self.trades: list[dict] = []
        self.curve: list[tuple[str, float]] = []
        self.day = None
        self.full5, self.daily, self.today, self.prev_daily = {}, {}, {}, {}

    # ---------- klokke ----------
    def set_clock(self, ts: pd.Timestamp):
        self.clock = ts

    def now(self) -> pd.Timestamp:
        return self.clock

    # ---------- last dagen ----------
    def load_day(self, day: str, bars5: dict, daily: dict):
        self.day = day
        # pandas kan gi mikrosekund-oppløsning: tving nanosekunder så alle tidsregnestykker stemmer
        for dct in (bars5, daily):
            for k, df in dct.items():
                df.index = df.index.as_unit("ns")
        self.full5, self.daily = bars5, daily
        self.today, self.prev_daily = {}, {}
        for sym, df in bars5.items():
            idx = df.index.tz_convert(NY)
            m = (idx.strftime("%Y-%m-%d") == day) & (idx.time >= pd.Timestamp("09:30").time()) & \
                (idx.time < pd.Timestamp("16:00").time())
            t = df[m]
            if t.empty:
                continue
            self.today[sym] = {"ts": t.index.asi8, "o": t["o"].values, "h": t["h"].values, "l": t["l"].values,
                               "c": t["c"].values, "v": t["v"].values, "n": t["n"].fillna(0).values,
                               "cumv": t["v"].cumsum().values, "cumn": t["n"].fillna(0).cumsum().values}
        for sym, df in daily.items():
            prev = df[df.index.tz_convert(NY).strftime("%Y-%m-%d") < day]
            if not prev.empty:
                r = prev.iloc[-1]
                self.prev_daily[sym] = {"o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"], "v": r["v"]}

    # ---------- hjelp ----------
    def _cut(self):
        return (self.clock - FIVE).tz_convert("UTC").value        # søyler som startet senest her er ferdige

    def _idx(self, sym):
        d = self.today.get(sym)
        if not d:
            return None, None
        i = int(np.searchsorted(d["ts"], self._cut(), side="right")) - 1
        return (d, i) if i >= 0 else (None, None)

    def last_price(self, sym, fallback=None):
        d, i = self._idx(sym)
        return float(d["c"][i]) if d is not None else fallback

    def bar_at(self, sym, ts: pd.Timestamp):
        d = self.today.get(sym)
        if not d:
            return None
        k = int(np.searchsorted(d["ts"], ts.tz_convert("UTC").value, side="left"))
        if k < len(d["ts"]) and d["ts"][k] == ts.tz_convert("UTC").value:
            return {"o": float(d["o"][k]), "h": float(d["h"][k]), "l": float(d["l"][k]), "c": float(d["c"][k])}
        return None

    def equity(self) -> float:
        return self.cash + sum(p["qty"] * self.last_price(s, p["entry"]) for s, p in self.pos.items())

    def exposure(self) -> float:
        return sum(abs(p["qty"]) * self.last_price(s, p["entry"]) for s, p in self.pos.items())

    # ---------- kontodata (samme form som Alpaca) ----------
    def account(self):
        eq = self.equity()
        return {"equity": f"{eq:.2f}", "last_equity": f"{self.equity0:.2f}", "cash": f"{self.cash:.2f}",
                "buying_power": f"{max(0.0, (eq * 2 if eq >= 2000 else eq) - self.exposure()):.2f}", "account_number": "PA_REPLAY",
                "status": "ACTIVE", "shorting_enabled": True}

    def positions(self):
        out = []
        for s, p in self.pos.items():
            px = self.last_price(s, p["entry"])
            upl = p["qty"] * (px - p["entry"])
            out.append({"symbol": s, "qty": str(p["qty"]), "avg_entry_price": str(p["entry"]),
                        "current_price": str(px), "market_value": str(p["qty"] * px),
                        "unrealized_pl": str(upl), "unrealized_plpc": str(upl / (abs(p["qty"]) * p["entry"]))})
        return out

    def open_orders(self):
        return [{k: v for k, v in o.items() if not k.startswith("_")} for o in self.orders]

    def assets(self):
        return self.ds.assets()

    def calendar(self, day):
        return self.ds.calendar(day)

    def clock_info(self):
        return {}

    # ---------- markedsdata ----------
    def most_actives(self, by="volume", top=100):
        key = "cumn" if by == "trades" else "cumv"
        rows = []
        for s in self.today:
            d, i = self._idx(s)
            if d is not None:
                rows.append((float(d[key][i]), s))
        return [s for _, s in sorted(rows, reverse=True)[:top]]

    def movers(self, top=50):
        rows = []
        for s in self.today:
            d, i = self._idx(s)
            prev = self.prev_daily.get(s)
            if d is not None and prev and prev["c"]:
                rows.append((float(d["c"][i]) / prev["c"] - 1, s))
        rows.sort()
        return [s for _, s in rows[::-1][:top]] + [s for _, s in rows[:top]]

    def snapshots(self, symbols):
        out = {}
        for s in dict.fromkeys(symbols):
            d, i = self._idx(s)
            if d is None:
                continue
            out[s] = {"latestTrade": {"p": float(d["c"][i])}, "prevDailyBar": self.prev_daily.get(s),
                      "dailyBar": {"o": float(d["o"][0]), "h": float(d["h"][:i + 1].max()),
                                   "l": float(d["l"][:i + 1].min()), "c": float(d["c"][i]),
                                   "v": float(d["cumv"][i])}}
        return out

    def bars(self, symbols, timeframe, start):
        start_ns = pd.Timestamp(start).tz_convert("UTC").value
        out = {}
        for s in dict.fromkeys(symbols):
            if timeframe == "5Min":
                df = self.full5.get(s)
                if df is None:
                    continue
                ts = df.index.asi8
                lo = int(np.searchsorted(ts, start_ns, side="left"))
                hi = int(np.searchsorted(ts, self._cut(), side="right"))
            else:
                df = self.daily.get(s)
                if df is None:
                    continue
                ts = df.index.asi8
                lo = int(np.searchsorted(ts, start_ns, side="left"))
                hi = len(df)
            sub = df.iloc[lo:hi]
            if sub.empty:
                continue
            out[s] = [{"t": _iso(t), "o": o, "h": h, "l": l, "c": c, "v": v, "vw": vw, "n": n}
                      for t, o, h, l, c, v, vw, n in zip(sub.index, sub["o"], sub["h"], sub["l"], sub["c"],
                                                         sub["v"], sub["vw"], sub["n"])]
        return out

    def news(self, symbols, hours=24, limit=50):
        end = self.clock.tz_convert("UTC").to_pydatetime()
        return self.ds.news(symbols, end - pd.Timedelta(hours=hours).to_pytimedelta(), end, limit)

    # ---------- ordre ----------
    def _order(self, symbol, side, qty, typ, **kw):
        o = {"id": uuid.uuid4().hex, "symbol": symbol, "side": side, "qty": str(float(qty)), "filled_qty": "0",
             "type": typ, "status": "new", "created_at": _iso(self.clock), **kw}
        self.orders.append(o)
        return o

    def submit_entry(self, symbol, side, qty, limit_price, stop_price):
        return self._order(symbol, side, qty, "limit", limit_price=f"{limit_price:.2f}",
                           client_order_id=f"ai-{uuid.uuid4().hex[:20]}", _stop=float(stop_price))

    def submit_stop(self, symbol, side, qty, stop_price):
        return self._order(symbol, side, qty, "stop", stop_price=f"{stop_price:.2f}",
                           client_order_id=f"ai-stop-{uuid.uuid4().hex[:16]}")

    def replace_stop(self, order_id, stop_price):
        for o in self.orders:
            if o["id"] == order_id:
                o["stop_price"] = f"{stop_price:.2f}"

    def cancel_order(self, order_id):
        self.orders = [o for o in self.orders if o["id"] != order_id]

    def cancel_all(self):
        self.orders = []

    def _open_px(self, sym):
        b = self.bar_at(sym, self.clock)
        return b["o"] if b else self.last_price(sym, self.pos[sym]["entry"])

    def _close(self, sym, price, reason, ts):
        p = self.pos.pop(sym)
        self.cash += p["qty"] * price
        self.trades.append({"symbol": sym, "side": "long" if p["qty"] > 0 else "short", "qty": abs(p["qty"]),
                            "entry": round(p["entry"], 4), "exit": round(price, 4),
                            "pnl": round(p["qty"] * (price - p["entry"]), 2),
                            "opened": p["opened"], "closed": str(ts), "reason": reason,
                            "stop": p.get("stop")})

    def close_position(self, symbol):
        if symbol not in self.pos:
            return {}
        p = self.pos[symbol]
        px = self._open_px(symbol)
        px = px * (1 - MKT_SLIP) if p["qty"] > 0 else px * (1 + MKT_SLIP)
        self.orders = [o for o in self.orders if o["symbol"] != symbol]
        self._close(symbol, px, "lukket av bot", self.clock)
        return {}

    def close_all(self):
        for s in list(self.pos):
            self.close_position(s)
        self.orders = []

    # ---------- simuler søylen som starter nå ----------
    def process_bar(self):
        T = self.clock
        for o in [o for o in self.orders if o["type"] == "limit"]:
            self.orders.remove(o)                                     # ufylte inngangs-ordre utløper
            sym, qty = o["symbol"], float(o["qty"])
            b = self.bar_at(sym, T)
            if not b or sym in self.pos:
                continue
            lim = float(o["limit_price"])
            if o["side"] == "buy" and b["l"] <= lim:
                px, signed = min(lim, b["o"]), qty
            elif o["side"] == "sell" and b["h"] >= lim:
                px, signed = max(lim, b["o"]), -qty
            else:
                continue
            self.cash -= signed * px
            self.pos[sym] = {"qty": signed, "entry": px, "opened": str(T), "stop": o["_stop"]}
            self._order(sym, "sell" if signed > 0 else "buy", qty, "stop", stop_price=f"{o['_stop']:.2f}",
                        client_order_id=f"ai-stop-{uuid.uuid4().hex[:16]}")
        for o in [o for o in self.orders if o["type"] == "stop"]:
            sym = o["symbol"]
            p = self.pos.get(sym)
            b = self.bar_at(sym, T)
            if not p or not b:
                continue
            stop = float(o["stop_price"])
            p["stop"] = stop
            if p["qty"] > 0 and b["l"] <= stop:
                px = min(stop, b["o"]) * (1 - STOP_SLIP)
            elif p["qty"] < 0 and b["h"] >= stop:
                px = max(stop, b["o"]) * (1 + STOP_SLIP)
            else:
                continue
            self.orders.remove(o)
            self._close(sym, px, "stop loss", T + FIVE)
        self.curve.append((str(T + FIVE), round(self.equity_at(T + FIVE), 2)))

    def equity_at(self, ts):
        keep = self.clock
        self.clock = ts
        try:
            return self.equity()
        finally:
            self.clock = keep
