"""Alpaca REST: kun paper-konto. Alle skrivende kall går via _write(), som nekter i dry_run."""
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

from .config import DATA_URL, LIVE_TRADING_URL, PAPER_TRADING_URL

log = logging.getLogger("alpaca")


class DryRunBlocked(RuntimeError):
    pass


class Alpaca:
    def __init__(self, cfg):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": cfg.alpaca_key, "APCA-API-SECRET-KEY": cfg.alpaca_secret})
        # Nøkkeltypen må stemme med modusen: paper-nøkler (PK...) mot paper, live-nøkler (AK...) KUN i live-modus.
        if cfg.live_trading:
            if not cfg.alpaca_key.startswith("AK"):
                raise SystemExit("STOPP: live-modus, men nøkkelen ser ikke ut som en live-nøkkel (AK...).")
            self.base = LIVE_TRADING_URL
        else:
            if cfg.alpaca_key.startswith("AK"):
                raise SystemExit("STOPP: dette er en live-nøkkel, men ekte-penger-modus er ikke slått på.")
            self.base = PAPER_TRADING_URL
            assert self.base == "https://paper-api.alpaca.markets", "kun paper-konto er tillatt"

    # ---------- lavnivå ----------
    def _get(self, url, params=None, tries=3):
        for i in range(tries):
            try:
                r = self.s.get(url, params=params, timeout=30)
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.HTTPError(f"{r.status_code} {r.text[:120]}")
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                if i == tries - 1:
                    raise
                log.warning("GET %s feilet (%s), prøver igjen", url.split("?")[0], e)
                time.sleep(2 * (i + 1))

    def _write(self, method, path, json=None, params=None):
        if self.cfg.dry_run:
            raise DryRunBlocked(f"dry_run: {method} {path} ble IKKE sendt")
        r = self.s.request(method, self.base + path, json=json, params=params, timeout=30)
        if r.status_code >= 400:
            raise requests.HTTPError(f"{method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.text else {}

    # ---------- konto ----------
    def account(self):
        return self._get(self.base + "/v2/account")

    def clock(self):
        return self._get(self.base + "/v2/clock")

    def calendar(self, day: str) -> list[dict]:
        return self._get(self.base + "/v2/calendar", {"start": day, "end": day})

    def positions(self) -> list[dict]:
        return self._get(self.base + "/v2/positions")

    def open_orders(self) -> list[dict]:
        return self._get(self.base + "/v2/orders", {"status": "open", "nested": "false", "limit": 500})

    def assets(self) -> dict[str, dict]:
        rows = self._get(self.base + "/v2/assets", {"status": "active", "asset_class": "us_equity"})
        return {a["symbol"]: a for a in rows}

    # ---------- markedsdata (gratis IEX-feed) ----------
    def most_actives(self, by="volume", top=100) -> list[str]:
        d = self._get(DATA_URL + "/v1beta1/screener/stocks/most-actives", {"by": by, "top": top})
        return [x["symbol"] for x in d.get("most_actives", [])]

    def movers(self, top=50) -> list[str]:
        d = self._get(DATA_URL + "/v1beta1/screener/stocks/movers", {"top": top})
        return [x["symbol"] for x in d.get("gainers", []) + d.get("losers", [])]

    def snapshots(self, symbols) -> dict:
        out = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 100):
            d = self._get(DATA_URL + "/v2/stocks/snapshots", {"symbols": ",".join(symbols[i:i + 100]), "feed": "iex"})
            out.update({k: v for k, v in d.items() if v})
        return out

    def bars(self, symbols, timeframe: str, start: datetime) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 50):
            params = {"symbols": ",".join(symbols[i:i + 50]), "timeframe": timeframe, "feed": "iex",
                      "start": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                      "limit": 10000, "adjustment": "raw"}
            while True:
                d = self._get(DATA_URL + "/v2/stocks/bars", params)
                for sym, rows in (d.get("bars") or {}).items():
                    out.setdefault(sym, []).extend(rows)
                tok = d.get("next_page_token")
                if not tok:
                    break
                params["page_token"] = tok
        return out

    def news(self, symbols, hours=24, limit=50) -> dict[str, list[dict]]:
        start = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
        out: dict[str, list[dict]] = {}
        symbols = list(dict.fromkeys(symbols))
        for i in range(0, len(symbols), 25):
            try:
                d = self._get(DATA_URL + "/v1beta1/news", {"symbols": ",".join(symbols[i:i + 25]), "start": start,
                                                            "limit": limit, "sort": "desc"})
            except Exception as e:
                log.warning("nyheter feilet: %s", e)
                continue
            for n in d.get("news", []):
                for s in n.get("symbols", []):
                    if s in symbols:
                        out.setdefault(s, []).append(n)
        return out

    # ---------- ordre (sperret i dry_run) ----------
    @staticmethod
    def _q(qty):
        q = float(qty)
        return str(int(q)) if q == int(q) else f"{q:.3f}".rstrip("0")

    def submit_entry(self, symbol, side, qty, limit_price, stop_price):
        """Inngang med limit + stop loss festet (OTO). Stoppen ligger hos Alpaca og virker selv om boten stopper."""
        body = {"symbol": symbol, "qty": self._q(qty), "side": side, "type": "limit",
                "limit_price": f"{limit_price:.2f}", "time_in_force": "day", "order_class": "oto",
                "stop_loss": {"stop_price": f"{stop_price:.2f}"},
                "client_order_id": f"ai-{uuid.uuid4().hex[:20]}"}
        try:
            return self._write("POST", "/v2/orders", json=body)
        except requests.HTTPError:
            if float(qty) == int(float(qty)):
                raise
            # Brøkantall: hvis Alpaca ikke tillater OTO, send vanlig limit. Stopp legges av safety() i neste kontroll.
            body.pop("order_class"); body.pop("stop_loss")
            return self._write("POST", "/v2/orders", json=body)

    def submit_stop(self, symbol, side, qty, stop_price):
        body = {"symbol": symbol, "qty": self._q(qty), "side": side, "type": "stop",
                "stop_price": f"{stop_price:.2f}", "time_in_force": "day",
                "client_order_id": f"ai-stop-{uuid.uuid4().hex[:16]}"}
        return self._write("POST", "/v2/orders", json=body)

    def replace_stop(self, order_id, stop_price):
        return self._write("PATCH", f"/v2/orders/{order_id}", json={"stop_price": f"{stop_price:.2f}"})

    def cancel_order(self, order_id):
        return self._write("DELETE", f"/v2/orders/{order_id}")

    def cancel_all(self):
        return self._write("DELETE", "/v2/orders")

    def close_position(self, symbol):
        return self._write("DELETE", f"/v2/positions/{symbol}")

    def close_all(self):
        return self._write("DELETE", "/v2/positions", params={"cancel_orders": "true"})
