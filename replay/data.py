"""Historiske data fra Alpaca (kun lesing, gratis IEX-feed). Brukes bare av replay-testen.
Ingen ordre sendes noen gang herfra: klassen bruker bare GET."""
import logging
from datetime import datetime, timedelta, timezone

import pandas as pd

from bot import features as F
from bot.alpaca import Alpaca
from bot.config import DATA_URL

log = logging.getLogger("replay.data")
EXCHANGES = {"NASDAQ", "NYSE", "ARCA", "AMEX", "BATS"}
COLS = ["o", "h", "l", "c", "v", "vw", "n"]


def _z(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class DataSource:
    def __init__(self, cfg):
        self.api = Alpaca(cfg)          # bruker bare _get (lesing)
        self._assets = None

    # ---------- kalender og papirer ----------
    def assets(self) -> dict[str, dict]:
        if self._assets is None:
            self._assets = self.api.assets()
        return self._assets

    def calendar(self, day: str) -> list[dict]:
        return self.api.calendar(day)

    def trading_days(self, start: str, end: str) -> list[str]:
        rows = self.api._get(self.api.base + "/v2/calendar", {"start": start, "end": end})
        return [r["date"] for r in rows]

    # ---------- kurser ----------
    def bars(self, symbols, timeframe: str, start: datetime, end: datetime) -> dict[str, pd.DataFrame]:
        rows: dict[str, list[dict]] = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 50):
            params = {"symbols": ",".join(symbols[i:i + 50]), "timeframe": timeframe, "feed": "iex",
                      "start": _z(start), "end": _z(end), "limit": 10000, "adjustment": "raw"}
            while True:
                d = self.api._get(DATA_URL + "/v2/stocks/bars", params)
                for sym, r in (d.get("bars") or {}).items():
                    rows.setdefault(sym, []).extend(r)
                tok = d.get("next_page_token")
                if not tok:
                    break
                params["page_token"] = tok
        out = {}
        for sym, r in rows.items():
            df = pd.DataFrame(r)
            df.index = pd.to_datetime(df["t"], utc=True)
            for c in COLS:
                if c not in df:
                    df[c] = float("nan")
            out[sym] = df[COLS].astype(float).sort_index()
        return out

    def news(self, symbols, start: datetime, end: datetime, limit=50) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 25):
            chunk = symbols[i:i + 25]
            try:
                d = self.api._get(DATA_URL + "/v1beta1/news", {"symbols": ",".join(chunk), "start": _z(start),
                                                                "end": _z(end), "limit": limit, "sort": "desc"})
            except Exception as e:
                log.warning("nyheter feilet: %s", e)
                continue
            for n in d.get("news", []):
                for s in n.get("symbols", []):
                    if s in chunk:
                        out.setdefault(s, []).append(n)
        return out

    # ---------- utvalg uten å se dagens data ----------
    def load_pool_bars(self, day: str, pool_dollar=250, pool_movers=100):
        """Bygger en pool av likvide aksjer bare ut fra dagene FØR `day`, og henter 5-min og dagskurser for dem.
        Returnerer (bars5, daily)."""
        d0 = pd.Timestamp(day, tz="UTC").to_pydatetime()
        assets = self.assets()
        cand = [s for s, a in assets.items()
                if a.get("tradable") and s.isalpha() and len(s) <= 5 and a.get("exchange") in EXCHANGES
                and not F.looks_like_fund(a.get("name", ""))]
        log.info("%d kandidater i papirlisten", len(cand))
        daily0 = self.bars(cand, "1Day", d0 - timedelta(days=10), d0)     # slutter før dagens åpning
        rows = []
        for s, df in daily0.items():
            if len(df) < 1:
                continue
            last = df.iloc[-1]
            if not (3.0 <= last["c"] < 200.0) or last["v"] < 20000:
                continue
            mv = abs(last["c"] / df.iloc[-2]["c"] - 1) * 100 if len(df) >= 2 else 0.0
            rows.append((s, last["c"] * last["v"], mv, last["v"]))
        by_dollar = [r[0] for r in sorted(rows, key=lambda r: -r[1])[:pool_dollar]]
        movers = [r[0] for r in sorted((r for r in rows if r[3] >= 100000), key=lambda r: -r[2])[:pool_movers]]
        pool = list(dict.fromkeys(by_dollar + movers + ["SPY", "QQQ"]))
        log.info("pool: %d aksjer (kun data før %s)", len(pool), day)
        end = d0 + timedelta(days=1)
        bars5 = self.bars(pool, "5Min", d0 - timedelta(days=16), end)
        daily = self.bars(pool, "1Day", d0 - timedelta(days=40), d0)
        return bars5, daily
