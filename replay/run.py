"""Replay av bot 3 på historiske dager. Bruker NØYAKTIG samme beslutningskode som den levende boten
(bot/main.py, bot/ai.py, bot/risk.py, bot/features.py) mot en simulert Alpaca. Sender aldri ordre.

Bruk:  python -m replay.run --dates last:1 --token-cap 30000 --round-minutes 90
"""
import argparse
import json
import logging
import os
import sys
import types
from datetime import datetime, timedelta

import pandas as pd

from bot.config import Config
from replay.data import DataSource
from replay.sim import FIVE, NY, ReplayAlpaca

log = logging.getLogger("replay")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_patched_main():
    """Leser bot/main.py som tekst og bytter ut KUN klokke og Alpaca-klient. Selve filen endres ikke."""
    src = open(os.path.join(ROOT, "bot", "main.py"), encoding="utf-8").read()
    reps = [
        ("    return pd.Timestamp.now(tz=NY)", "    return _SIM.now()", 1),
        ('pd.Timestamp.now(tz="UTC")', '_SIM.now().tz_convert("UTC")', 2),
        ("datetime.now(timezone.utc)", '_SIM.now().tz_convert("UTC").to_pydatetime()', 4),
        ("self.api = Alpaca(cfg)", "self.api = _SIM", 1),
        ("import time\n", "import time as _rt\n\n\nclass _T:\n    time = staticmethod(_rt.time)\n\n"
                          "    @staticmethod\n    def sleep(s):\n        pass\n\n\ntime = _T\n", 1),
    ]
    for old, new, n in reps:
        found = src.count(old)
        if found < n:
            sys.exit(f"replay: bot/main.py har endret seg ({old!r} funnet {found} ganger, forventet minst {n})")
        src = src.replace(old, new)
    mod = types.ModuleType("bot.main_replay")
    mod.__package__ = "bot"
    mod.__file__ = os.path.join(ROOT, "bot", "main.py")
    mod._SIM = None
    exec(compile(src, "bot/main.py (replay)", "exec"), mod.__dict__)
    return mod


def install_lenient_zero():
    """KUN replay: tolk "usd": 0 / "stop": 0 som "ikke oppgitt" i stedet for å kaste hele runden."""
    import re
    import bot.ai as ai
    orig = ai.parse_reply

    def wrapped(text, *a, **k):
        try:
            t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S)
            data = json.loads(t)
            for d in data.get("decisions", []):
                for key in ("usd", "stop"):
                    if isinstance(d, dict) and d.get(key) in (0, 0.0, "0"):
                        d[key] = None
            text = json.dumps(data)
        except Exception:
            pass
        return orig(text, *a, **k)
    ai.parse_reply = wrapped


def resolve_dates(ds, spec: str) -> list[str]:
    if spec.startswith("last:"):
        n = int(spec.split(":")[1])
        today = pd.Timestamp.now(tz=NY).normalize()
        days = ds.trading_days((today - timedelta(days=30)).strftime("%Y-%m-%d"),
                               (today - timedelta(days=1)).strftime("%Y-%m-%d"))
        return days[-n:]
    return [d.strip() for d in spec.split(",") if d.strip()]


def run_day(mod, ds, day: str, out: str, args) -> dict | None:
    cal = ds.calendar(day)
    if not cal or cal[0]["date"] != day:
        log.info("%s er ikke en børsdag", day)
        return None
    open_ts = pd.Timestamp(f"{day} {cal[0]['open']}", tz=NY)
    close_ts = pd.Timestamp(f"{day} {cal[0]['close']}", tz=NY)
    log.info("== %s: henter data (kun lesing)", day)
    bars5, daily = ds.load_pool_bars(day)
    sim = ReplayAlpaca(ds, args.equity)
    sim.load_day(day, bars5, daily)
    sim.set_clock(open_ts)
    mod._SIM = sim

    cfg = Config()
    cfg.expected_equity = args.equity
    if args.max_position: cfg.max_position_usd = args.max_position
    if args.max_total: cfg.max_total_exposure = args.max_total
    if args.max_positions: cfg.max_positions = args.max_positions
    if args.daily_loss: cfg.daily_loss_limit = args.daily_loss
    cfg.fractional = args.fractional
    cfg.dry_run = False                         # ordre går til simulatoren, aldri til Alpaca
    cfg.round_minutes = args.round_minutes
    cfg.daily_token_budget = args.token_cap
    cfg.journal_dir = os.path.join(out, "journal", day)
    cfg.state_dir = os.path.join(out, "state")
    bot = mod.Bot(cfg)
    sess = {"open": open_ts, "close": close_ts}
    step = pd.Timedelta(minutes=cfg.round_minutes)
    last_entry = close_ts - pd.Timedelta(minutes=cfg.no_entry_before_close)
    flatten_at = close_ts - pd.Timedelta(minutes=cfg.flatten_before_close)
    rounds, t = set(), open_ts + pd.Timedelta(minutes=cfg.first_round_after_open)
    while t <= last_entry:
        rounds.add(t)
        t += step
    log.info("runder: %s", ", ".join(sorted(f"{r:%H:%M}" for r in rounds)))

    T = open_ts
    while T < close_ts:
        sim.set_clock(T)
        if T >= flatten_at:
            bot.flatten("børsslutt nærmer seg")
            break
        try:
            if T in rounds and not bot.state["halted"]:
                bot.run_round(sess)
            elif sim.pos:
                bot.safety(bot.snapshot())
        except Exception as e:
            log.exception("feil i runde %s: %s", T, e)
        sim.process_bar()
        T += FIVE
    if sim.pos:                                 # skal ikke skje, men aldri la noe stå åpent
        sim.set_clock(flatten_at)
        sim.close_all()
    return summarize(sim, bot, cfg, day)


def summarize(sim, bot, cfg, day) -> dict:
    trades = sim.trades
    start, end = sim.equity0, round(sim.cash, 2)
    deployed = sum((t["qty"] * t["entry"] + t["qty"] * t["exit"]) / 2 for t in trades)
    spy = sim.today.get("SPY")
    spy_pct = round((float(spy["c"][-1]) / float(spy["o"][0]) - 1) * 100, 2) if spy else None
    pnl = round(end - start, 2)
    pct = round(pnl / start * 100, 2)
    on_dep = round(pnl / deployed * 100, 2) if deployed else None
    jdir = cfg.journal_dir

    def lines(name):
        p = os.path.join(jdir, name)
        return [json.loads(x) for x in open(p, encoding="utf-8")] if os.path.exists(p) else []

    rnds, decs = lines("rounds.jsonl"), lines("decisions.jsonl")
    curve = [v for _, v in sim.curve] or [start]
    return {"dato": day, "bot": "bot 3 (AI-styrt, Groq) – REPLAY", "startkapital_usd": start, "sluttkapital_usd": end,
            "endring_usd": pnl, "endring_pst": pct, "brukt_kapital_usd": round(deployed, 2),
            "avkastning_pst_av_brukt_kapital": on_dep, "antall_handler": len(trades),
            "vinnere": sum(1 for t in trades if t["pnl"] > 0), "tapere": sum(1 for t in trades if t["pnl"] < 0),
            "laveste_egenkapital_usd": round(min(curve), 2), "dagsstopp_utløst": bool(bot.state.get("halted")),
            "spy_endring_pst_åpning_til_stengning": spy_pct,
            "bot_minus_spy_prosentpoeng": round(pct - spy_pct, 2) if spy_pct is not None else None,
            "runder_totalt": len(rnds), "runder_uten_ai_svar": sum(1 for r in rnds if not r.get("ok")),
            "tokens_brukt": bot.state.get("tokens_used"), "token_tak": cfg.daily_token_budget,
            "handler": trades,
            "beslutninger": [{k: d.get(k) for k in ("round", "symbol", "action", "usd", "stop", "reason", "outcome", "note")}
                             for d in decs if d.get("symbol") != "-"],
            "feil": [r.get("error") for r in rnds if not r.get("ok")],
            "metode": "Replay: samme beslutningskode som live, simulert Alpaca. Kurser: IEX 5-min. Pool av aksjer "
                      "bygget kun fra dagene før. Stopp fylles 0,05 % dårligere, lukking 0,03 % dårligere."}


def write_summary(out_dir):
    rows = []
    for f in sorted(os.listdir(out_dir)):
        if f[:2] == "20" and f.endswith(".json"):
            rows.append(json.load(open(os.path.join(out_dir, f), encoding="utf-8")))
    md = ["# Replay: bot 3 på historiske dager", "",
          "Samme beslutningskode som live-boten, kjørt mot historiske IEX-kurser og nyheter. Ingen ordre sendes. "
          "Se `metode` i hver dagsfil for forutsetninger. Treffer kun et fåtall runder per dag (gratis kvote).", "",
          "| Dato | Start | Slutt | Endring USD | Endring % | % av brukt kapital | SPY % | Bot minus SPY | Handler | V/T | Runder (uten svar) |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['dato']} | {r['startkapital_usd']} | {r['sluttkapital_usd']} | {r['endring_usd']} | "
                  f"{r['endring_pst']} | {r['avkastning_pst_av_brukt_kapital']} | "
                  f"{r['spy_endring_pst_åpning_til_stengning']} | {r['bot_minus_spy_prosentpoeng']} | "
                  f"{r['antall_handler']} | {r['vinnere']}/{r['tapere']} | {r['runder_totalt']} ({r['runder_uten_ai_svar']}) |")
    open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8").write("\n".join(md) + "\n")


def main(argv=None, ds=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", default="last:1", help="'last:N' eller kommaseparerte datoer (YYYY-MM-DD)")
    ap.add_argument("--token-cap", type=int, default=30000, help="maks Groq-tokens per simulert dag")
    ap.add_argument("--round-minutes", type=int, default=90, help="minutter mellom AI-runder (multiple av 5)")
    ap.add_argument("--equity", type=float, default=2500.0)
    ap.add_argument("--max-position", type=float, default=0, help="overstyr maks USD per posisjon (kun replay)")
    ap.add_argument("--max-total", type=float, default=0, help="overstyr maks USD totalt i posisjoner (kun replay)")
    ap.add_argument("--max-positions", type=int, default=0, help="overstyr maks antall posisjoner (kun replay)")
    ap.add_argument("--daily-loss", type=float, default=0, help="overstyr dagsstopp i USD (kun replay)")
    ap.add_argument("--lenient-zero", action="store_true", help="kun replay: 0 i usd/stop regnes som ikke oppgitt")
    ap.add_argument("--fractional", action="store_true", help="brøkaksjer (kun kjøp)")
    ap.add_argument("--out", default="results/replay")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.round_minutes % 5 or args.round_minutes < 15:
        sys.exit("--round-minutes må være et multiplum av 5 og minst 15")
    cfg = Config()
    missing = cfg.missing_secrets()
    if missing and ds is None:
        sys.exit("Mangler secrets: " + ", ".join(missing))
    ds = ds or DataSource(cfg)
    dates = resolve_dates(ds, args.dates)
    if not dates or len(dates) > 5:
        sys.exit(f"Ugyldig datoliste ({len(dates)} dager, maks 5 per kjøring)")
    os.makedirs(args.out, exist_ok=True)
    mod = load_patched_main()
    if args.lenient_zero:
        install_lenient_zero()
    for day in dates:
        res = run_day(mod, ds, day, args.out, args)
        if res:
            with open(os.path.join(args.out, f"{day}.json"), "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=1, default=str)
            print(f"{day}: {res['endring_usd']:+} USD ({res['endring_pst']:+} %), SPY {res['spy_endring_pst_åpning_til_stengning']} %, "
                  f"{res['antall_handler']} handler, tokens {res['tokens_brukt']}")
    write_summary(args.out)


if __name__ == "__main__":
    main()
