"""Dagsresultat: skriver results/ÅÅÅÅ-MM-DD.json og results/summary.md. Kun lesende kall mot Alpaca paper. Ingen nøkler eller kontonummer lagres."""
import json, os, sys, glob
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import requests

PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
s = requests.Session()
s.headers.update({"APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"], "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]})


def get(url, params=None):
    r = s.get(url, params=params, timeout=30)
    r.raise_for_status()
    return r.json()


day = sys.argv[1] if len(sys.argv) > 1 else datetime.now(ZoneInfo("America/New_York")).date().isoformat()
if not get(PAPER + "/v2/calendar", {"start": day, "end": day}):
    print("Ikke børsdag:", day)
    sys.exit(0)

acc = get(PAPER + "/v2/account")
end_eq, start_eq = float(acc["equity"]), float(acc["last_equity"])
pl = end_eq - start_eq

fills = get(PAPER + "/v2/account/activities/FILL", {"date": day, "page_size": 100})
by = {}
for f in fills:
    q, p = float(f["qty"]), float(f["price"])
    d = by.setdefault(f["symbol"], {"buy_qty": 0.0, "buy_val": 0.0, "sell_qty": 0.0, "sell_val": 0.0})
    if f["side"] == "buy":
        d["buy_qty"] += q; d["buy_val"] += q * p
    else:
        d["sell_qty"] += q; d["sell_val"] += q * p
trades = []
for sym, d in sorted(by.items()):
    closed = abs(d["buy_qty"] - d["sell_qty"]) < 1e-6
    trades.append({"symbol": sym, "kjøpt": round(d["buy_qty"], 4), "snitt_kjøp": round(d["buy_val"] / d["buy_qty"], 2) if d["buy_qty"] else None,
                   "solgt": round(d["sell_qty"], 4), "snitt_salg": round(d["sell_val"] / d["sell_qty"], 2) if d["sell_qty"] else None,
                   "lukket_i_dag": closed, "resultat_usd": round(d["sell_val"] - d["buy_val"], 2) if closed else None})
realized = [t["resultat_usd"] for t in trades if t["resultat_usd"] is not None]
# Brukt kapital = gjennomsnittlig verdi av inn- og utsiden per lukket handel (gir samme tall for long og short).
used = sum((d["buy_val"] + d["sell_val"]) / 2 for d in by.values() if abs(d["buy_qty"] - d["sell_qty"]) < 1e-6)

nd = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
b = get(DATA + "/v2/stocks/bars", {"symbols": "SPY", "timeframe": "1Day", "start": day, "end": nd, "feed": "iex", "adjustment": "raw"})["bars"].get("SPY", [])
spy = None
if b:
    o, c = b[0]["o"], b[0]["c"]
    spy = {"åpning": o, "stengning": c, "endring_pst_åpning_til_stengning": round((c / o - 1) * 100, 2)}

pct = round(pl / start_eq * 100, 3) if start_eq else None
out = {"dato": day, "bot": os.environ.get("BOT_NAME", "bot"), "startkapital_usd": round(start_eq, 2), "sluttkapital_usd": round(end_eq, 2),
       "endring_usd": round(pl, 2), "endring_pst": pct, "brukt_kapital_usd": round(used, 2), "andel_av_konto_brukt_pst": round(used / start_eq * 100, 1) if start_eq else None,
       "avkastning_pst_av_brukt_kapital": round(sum(realized) / used * 100, 3) if used else None,
       "antall_symboler_handlet": len(trades), "vinnere": sum(1 for x in realized if x > 0),
       "tapere": sum(1 for x in realized if x < 0), "handler": trades, "spy": spy,
       "bot_minus_spy_prosentpoeng": round(pct - spy["endring_pst_åpning_til_stengning"], 2) if (spy and pct is not None) else None,
       "brukt_kapital_minus_spy_prosentpoeng": round(sum(realized) / used * 100 - spy["endring_pst_åpning_til_stengning"], 2) if (spy and used) else None,
       "merknad": "Start = forrige dags sluttkapital. Avkastning av brukt kapital = dagens resultat delt på kapitalen som faktisk var i handler (rettferdig på tvers av ulike kontostørrelser). SPY er åpning til stengning (IEX-data)."}
os.makedirs("results", exist_ok=True)
json.dump(out, open(f"results/{day}.json", "w"), ensure_ascii=False, indent=2)

rows = ["| Dato | Start USD | Slutt USD | Endring USD | Endring % (hele konto) | Brukt kapital USD | % av brukt kapital | SPY % | Brukt kapital minus SPY | Vinnere/tapere |", "|---|---|---|---|---|---|---|---|---|---|"]
for fn in sorted(glob.glob("results/20*.json")):
    r = json.load(open(fn)); sp = (r.get("spy") or {}).get("endring_pst_åpning_til_stengning")
    rows.append(f"| {r['dato']} | {r['startkapital_usd']} | {r['sluttkapital_usd']} | {r['endring_usd']} | {r['endring_pst']} | {r.get('brukt_kapital_usd')} | {r.get('avkastning_pst_av_brukt_kapital')} | {sp} | {r.get('brukt_kapital_minus_spy_prosentpoeng')} | {r['vinnere']}/{r['tapere']} |")
open("results/summary.md", "w").write(f"# Resultater: {out['bot']}\n\n" + "\n".join(rows) + "\n")
print(json.dumps(out, ensure_ascii=False, indent=2))
