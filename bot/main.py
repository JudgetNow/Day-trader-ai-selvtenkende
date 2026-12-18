"""Hovedløkke: hvert 15. minutt i børstiden -> grovutvalg -> AI -> risikosjekk -> ordre (eller bare logg i dry_run)."""
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from . import features as F
from .ai import Brain, TokenBudget, build_prompt, estimate_tokens
from .alpaca import Alpaca, DryRunBlocked
from .config import Config
from .journal import Journal
from .notify import Notifier
from . import orb as O
from .risk import default_stop, plan, round_px

log = logging.getLogger("bot")
NY = "America/New_York"
STOP_TYPES = ("stop", "stop_limit", "trailing_stop")


def now_ny():
    return pd.Timestamp.now(tz=NY)


# ---------------- state (tokens brukt, dagsstopp, varsler) ----------------
def load_state(cfg, day):
    os.makedirs(cfg.state_dir, exist_ok=True)
    p = os.path.join(cfg.state_dir, f"{day}.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return {"day": day, "tokens_used": 0, "halted": False, "notified": [], "rounds": 0}


def save_state(cfg, state):
    with open(os.path.join(cfg.state_dir, f"{state['day']}.json"), "w") as f:
        json.dump(state, f, indent=1)


# ---------------- hjelpere ----------------
def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def check_account(cfg, acct):
    """Skriver saldoen og stopper hvis kontoen ikke ser riktig ut."""
    os.makedirs(cfg.journal_dir, exist_ok=True)
    eq, last = fnum(acct.get("equity")), fnum(acct.get("last_equity"))
    num = str(acct.get("account_number", ""))
    masked = num[:2] + "*" * max(0, len(num) - 4) + num[-2:]
    print("=" * 60)
    print(f"KONTO {masked}: egenkapital {eq:,.2f} USD | gårsdagens {last:,.2f} USD | "
          f"kontanter {fnum(acct.get('cash')):,.2f} | kjøpekraft {fnum(acct.get('buying_power')):,.2f} | "
          f"status {acct.get('status')} | short aktivert {acct.get('shorting_enabled')}")
    print("=" * 60)
    with open(os.path.join(cfg.journal_dir, "account.txt"), "w") as f:
        f.write(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC  konto {masked}  egenkapital {eq:.2f} USD  "
                f"gårsdagens {last:.2f} USD  kontanter {fnum(acct.get('cash')):.2f}  status {acct.get('status')}\n")
    if cfg.live_trading:
        if num.startswith("PA"):
            sys.exit("STOPP: live-modus, men kontoen er en paper-konto.")
        print("*** EKTE PENGER: LIVE-KONTO ***")
        if eq < cfg.live_equity_floor:
            print(f"::error title=Under bunngrensen::Egenkapital {eq:.2f} USD er under bunngrensen "
                  f"{cfg.live_equity_floor:.2f} USD. Boten handler ikke mer før du selv har sjekket.")
            sys.exit(3)
    elif not num.startswith("PA"):
        sys.exit("STOPP: kontonummeret ser ikke ut som en paper-konto (PA...).")
    lo, hi = cfg.expected_equity * (1 - cfg.equity_tolerance), cfg.expected_equity * (1 + cfg.equity_tolerance)
    if not (lo <= eq <= hi):
        print(f"::error title=Feil saldo::Egenkapital {eq:,.2f} USD, forventet ca. {cfg.expected_equity:,.0f} USD. "
              "Boten stopper uten å gjøre noe. Sjekk at GitHub-secretene er nøklene til riktig paper-konto.")
        sys.exit(2)
    if acct.get("trading_blocked") or acct.get("account_blocked"):
        sys.exit("STOPP: kontoen er sperret for handel.")
    return eq


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.api = Alpaca(cfg)
        self.day = now_ny().strftime("%Y-%m-%d")
        self.state = load_state(cfg, self.day)
        self.journal = Journal(cfg)
        self.notify = Notifier(self.state, cfg.dry_run, cfg.live_trading)
        self.brain = Brain(cfg, TokenBudget(cfg, self.state))
        self._assets = None

    # ---------- konto og posisjoner ----------
    def snapshot(self):
        acct = self.api.account()
        positions = self.api.positions()
        orders = self.api.open_orders()
        eq = fnum(acct.get("equity"))
        base = fnum(acct.get("last_equity"))
        if base < 1:  # nyopprettet/nettopp finansiert konto: ingen forrige sluttkurs hos Alpaca
            base = self.state.setdefault("day_start_equity", eq)
        day_pl = eq - base
        pos = {}
        for p in positions:
            sym, qty = p["symbol"], fnum(p["qty"])
            side = "long" if qty > 0 else "short"
            stops = [o for o in orders if o["symbol"] == sym and o.get("type") in STOP_TYPES
                     and o["side"] == ("sell" if side == "long" else "buy")]
            active = [o for o in stops if o.get("status") != "held"]
            pos[sym] = {"symbol": sym, "side": side, "qty": abs(qty), "entry": round(fnum(p["avg_entry_price"]), 2),
                        "price": round(fnum(p["current_price"]), 2), "value": abs(fnum(p["market_value"])),
                        "upl": fnum(p["unrealized_pl"]), "upl_pct": fnum(p["unrealized_plpc"]) * 100,
                        "stop": fnum(stops[0].get("stop_price")) if stops else None,
                        "stop_order_id": active[0]["id"] if active else None,
                        "stop_qty": sum(fnum(o["qty"]) - fnum(o.get("filled_qty")) for o in active)}
        entries = [o for o in orders if str(o.get("client_order_id", "")).startswith("ai-")
                   and not str(o.get("client_order_id", "")).startswith("ai-stop")
                   and o.get("type") == "limit" and o.get("status") in ("new", "accepted", "partially_filled", "pending_new")]
        pending = sum((fnum(o["qty"]) - fnum(o.get("filled_qty"))) * fnum(o.get("limit_price")) for o in entries)
        exposure = sum(p["value"] for p in pos.values()) + pending
        return {"acct": acct, "equity": eq, "day_pl": day_pl, "positions": pos, "orders": orders,
                "entries": entries, "exposure": exposure, "buying_power": fnum(acct.get("buying_power"))}

    # ---------- sikkerhet hvert minutt ----------
    def safety(self, snap):
        cfg = self.cfg
        if snap["equity"] < cfg.min_equity_for_short:
            self.notify.send(f"short-sperret-{self.day}", "Short er sperret: kontoen er under 2 000 USD",
                             f"Egenkapital {snap['equity']:.2f} USD. Boten tar ingen nye short-posisjoner så lenge "
                             "kontoen er under 2 000 USD.")
        if snap["day_pl"] <= -cfg.daily_loss_limit and not self.state["halted"]:
            self.state["halted"] = True
            save_state(cfg, self.state)
            self.journal.event("halt", f"dagens resultat {snap['day_pl']:.2f} USD: stopper for dagen")
            self.notify.send(f"dagsstopp-{self.day}", "Dagsstopp: -40 USD nådd",
                             f"Dagens resultat {snap['day_pl']:.2f} USD. Alt selges, ingen flere handler i dag.")
            self.flatten("dagsstopp")
            return
        if not cfg.dry_run:
            self.ensure_stops(snap)

    def ensure_stops(self, snap):
        """Hver posisjon skal ha en aktiv stop loss som dekker hele antallet."""
        planned = self.state.get("planned_stops", {})
        pending = {o["symbol"] for o in snap["entries"]}
        for sym in [k for k in planned if k not in snap["positions"] and k not in pending]:
            planned.pop(sym, None)  # posisjonen finnes ikke lenger: glem planlagt stop
        for sym, p in snap["positions"].items():
            if p["stop_order_id"] and p["stop_qty"] >= p["qty"]:
                continue
            try:
                for o in snap["orders"]:
                    if o["symbol"] == sym:
                        self.api.cancel_order(o["id"])
                time.sleep(2)
                side = "long" if p["side"] == "long" else "short"
                stop = p["stop"] or planned.get(sym) or default_stop(p["entry"], "buy" if side == "long" else "sell", None, self.cfg)
                beyond = p["price"] <= stop if side == "long" else p["price"] >= stop
                if beyond:
                    self.api.close_position(sym)
                    msg = f"{sym}: kurs {p['price']} er forbi stop {stop}, posisjonen lukkes"
                else:
                    self.api.submit_stop(sym, "sell" if side == "long" else "buy", p["qty"], stop)
                    msg = f"{sym}: manglende/ufullstendig stop erstattet med stop {stop} for {p['qty']:.0f} stk"
                log.warning(msg)
                self.journal.event("stop_fix", msg)
            except Exception as e:
                log.error("kunne ikke sikre stop for %s: %s", sym, e)
                self.notify.send(f"stopfeil-{sym}-{self.day}", f"Stop loss mangler på {sym}", str(e)[:500])

    def flatten(self, why):
        log.warning("Selger alt (%s)", why)
        self.journal.event("flatten", why)
        if self.cfg.dry_run:
            log.info("dry_run: ville solgt alle posisjoner nå")
            return
        for attempt in range(6):
            try:
                self.api.close_all()
            except Exception as e:
                log.warning("close_all feilet: %s", e)
            time.sleep(10)
            left = [p["symbol"] for p in self.api.positions()]
            if not left:
                log.info("Alle posisjoner lukket")
                return
        self.notify.send(f"flatfeil-{self.day}", "Klarte ikke å selge alt", f"Fortsatt åpne: {', '.join(left)}")

    def cancel_stale_entries(self, snap):
        for o in snap["entries"]:
            age = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(o["created_at"])).total_seconds()
            if age > 180:
                try:
                    self.api.cancel_order(o["id"])
                    self.journal.event("cancel", f"ufylt inngang {o['symbol']} kansellert etter {age:.0f}s")
                except Exception as e:
                    log.warning("kansellering feilet: %s", e)

    # ---------- utvalg ----------
    def assets(self):
        if self._assets is None:
            self._assets = self.api.assets()
        return self._assets

    def universe(self, elapsed_frac):
        cfg = self.cfg
        pool = []
        for fn in (lambda: self.api.most_actives("volume", 100), lambda: self.api.most_actives("trades", 100),
                   lambda: self.api.movers(50)):
            try:
                pool += fn()
            except Exception as e:
                log.warning("screener feilet: %s", e)
        assets = self.assets()
        syms = []
        for s in dict.fromkeys(pool):
            a = assets.get(s)
            if not a or not a.get("tradable") or not s.isalpha() or len(s) > 5:
                continue
            if a.get("exchange") in ("OTC", "CRYPTO") or F.looks_like_fund(a.get("name", "")):
                continue
            syms.append(s)
        snaps = self.api.snapshots(syms + ["SPY", "QQQ"])
        daily = self.api.bars(syms, "1Day", datetime.now(timezone.utc) - timedelta(days=40))
        today = now_ny().date()
        rows = []
        for s in syms:
            sn = snaps.get(s) or {}
            px = (sn.get("latestTrade") or {}).get("p")
            prev = (sn.get("prevDailyBar") or {}).get("c")
            vol = (sn.get("dailyBar") or {}).get("v") or 0
            if not px or not prev or not (cfg.min_price <= px < cfg.max_price) or vol < cfg.min_today_volume:
                continue
            d = F.to_frame(daily.get(s, []))
            d = d[d.index.date < today] if not d.empty else d
            avg = float(d["v"].tail(20).mean()) if len(d) >= 5 else None
            rows.append({"sym": s, "price": px, "abs_move": abs(px / prev - 1) * 100,
                         "rvol_est": vol / (avg * elapsed_frac) if avg else None, "dollar_vol": vol * px,
                         "shortable": bool(assets[s].get("shortable") and assets[s].get("easy_to_borrow")),
                         "fractionable": bool(assets[s].get("fractionable"))})
        ranked = F.coarse_score(rows)
        return ranked[:cfg.max_candidates], snaps, len(syms)

    # ---------- én runde ----------
    def run_round_orb(self, sess, force_entries=False):
        """Regelstyrt ORB: koden bestemmer entry/exit/stop. AI-en kan bare gi veto på ett ferdig kjøpssignal."""
        cfg = self.cfg
        self.state["rounds"] += 1
        rid = f"{self.day}-{now_ny():%H%M}"
        snap = self.snapshot()
        self.safety(snap)
        if not cfg.dry_run:
            self.cancel_stale_entries(snap)
        now = now_ny()
        min_to_close = int((sess["close"] - now).total_seconds() // 60)
        in_window = (now >= sess["open"] + timedelta(minutes=cfg.orb_entry_after_open)
                     and min_to_close > cfg.orb_no_entry_before_close)
        trades = int(self.state.get("orb_trades", 0))
        entered = self.state.setdefault("orb_entered", {})
        entries_allowed = (not self.state["halted"]) and (in_window or force_entries) and trades < cfg.orb_max_trades
        pos_syms = list(snap["positions"].keys())
        if not entries_allowed and not pos_syms:
            log.info("Runde %s: ORB, ingen entry tillatt (vindu=%s, trades=%d/%d) og ingen posisjoner", rid,
                     in_window, trades, cfg.orb_max_trades)
            return
        universe = [s.strip().upper() for s in cfg.orb_universe.split(",") if s.strip()]
        need = list(dict.fromkeys(universe + pos_syms + ["SPY"]))
        snaps = self.api.snapshots(need)
        b5 = self.api.bars(need, "5Min", datetime.now(timezone.utc) - timedelta(days=16))
        dly = self.api.bars(need, "1Day", datetime.now(timezone.utc) - timedelta(days=40))
        spy_f = F.stock_features("SPY", snaps.get("SPY"), b5.get("SPY", []), dly.get("SPY", []), now)
        spy_chg = spy_f["chg_pct"] if spy_f else None
        feats = {s: F.stock_features(s, snaps.get(s), b5.get(s, []), dly.get(s, []), now, spy_chg) for s in need}
        mkt = O.market_ok(spy_f)
        assets = self.assets()
        decisions, cands, notes = [], {}, []
        # 1) åpne posisjoner: momentum-exit
        for s, p in snap["positions"].items():
            t_in = entered.get(s)
            held = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(t_in)).total_seconds() / 60 if t_in else 999
            close, why = O.exit_signal(feats.get(s), O.last_closed_close(b5.get(s, []), now), held, cfg.orb_min_hold)
            decisions.append({"symbol": s, "action": "close" if close else "hold", "usd": None, "stop": None, "reason": why})
        # 2) nye entries: best signal først, maks én per runde
        sigs = []
        if entries_allowed:
            for s in universe:
                if s in snap["positions"] or s in entered:      # ingen re-entry i samme aksje samme dag
                    continue
                if {s, *snap["positions"].keys()} >= {"SMH", "NVDA"}:   # aldri SMH og NVDA samtidig (høy korrelasjon)
                    notes.append(f"{s}: nei (SMH og NVDA ikke samtidig)")
                    continue
                lx = self.state.get("orb_last_exit")
                if lx and (pd.Timestamp.now(tz="UTC") - pd.Timestamp(lx)).total_seconds() < cfg.orb_cooldown_min * 60:
                    notes.append(f"{s}: nei (pause {cfg.orb_cooldown_min} min etter exit)")
                    continue
                q = (snaps.get(s) or {}).get("latestQuote") or {}
                ap, bp = q.get("ap") or 0, q.get("bp") or 0
                if ap > 0 and bp > 0 and ap >= bp:
                    sp = (ap - bp) / ((ap + bp) / 2) * 100
                    if sp > cfg.orb_max_spread_pct:
                        notes.append(f"{s}: nei (spread {sp:.3f}% > {cfg.orb_max_spread_pct}%)")
                        continue
                ok, why, stop, strength = O.entry_signal(feats.get(s), O.last_closed_close(b5.get(s, []), now), mkt)
                notes.append(f"{s}: {'SIGNAL' if ok else 'nei'} ({why})")
                if ok:
                    sigs.append((strength, s, why, stop))
        sigs.sort(reverse=True)
        for strength, s, why, stop in sigs[:1]:
            f = feats[s]
            veto = {"veto": False, "reason": "veto av"}
            if cfg.orb_veto:
                nws = []
                for n in (self.api.news([s], 24).get(s) or [])[:3]:
                    nws.append(f"{n.get('headline', '')[:120]}")
                veto = self.brain.veto(s, f, nws, f"SPY {spy_f.get('chg_pct') if spy_f else '?'}% {spy_f.get('vs_vwap') if spy_f else ''} VWAP")
            if veto["veto"] and cfg.orb_veto_shadow:
                notes.append(f"{s}: AI-VETO i skygge-modus, kjøper likevel ({veto['reason']})")
                self.journal.event("shadow_veto", f"{s}: {veto['reason']}"[:500])
                veto = {"veto": False, "reason": f"skygge-veto: {veto['reason']}"}
            if veto["veto"]:
                notes.append(f"{s}: AI-VETO ({veto['reason']})")
                decisions.append({"symbol": s, "action": "hold", "usd": None, "stop": None, "reason": f"AI-veto: {veto['reason']}"})
                continue
            a = assets.get(s) or {}
            cands[s] = {**f, "shortable": False, "fractionable": bool(a.get("fractionable"))}
            decisions.append({"symbol": s, "action": "buy", "usd": cfg.max_position_usd, "stop": stop,
                              "reason": f"{why}. {veto['reason']}"})
        st = {"equity": snap["equity"], "exposure": snap["exposure"], "n_positions": len(snap["positions"]),
              "pending_entries": len(snap["entries"]), "positions": snap["positions"], "candidates": cands,
              "entries_allowed": entries_allowed, "halted": self.state["halted"], "buying_power": snap["buying_power"]}
        actions, rows = plan(decisions, st, cfg)
        for a in actions:
            self.execute(a, rid)
        for r in rows:
            self.journal.decision(rid, r)
        self.journal.round({"round": rid, "strategy": "orb", "equity": snap["equity"], "day_pl": round(snap["day_pl"], 2),
                            "market_ok": mkt, "trades_today": self.state.get("orb_trades", 0), "n_actions": len(actions)})
        start_eq = snap["equity"] - snap["day_pl"]
        bot_pct = snap["day_pl"] / start_eq * 100 if start_eq else 0.0
        bench = f"**Bot i dag: {bot_pct:+.2f} %, SPY i dag: {spy_chg:+.2f} %, forskjell {bot_pct - spy_chg:+.2f} %-poeng.**" if spy_chg is not None else "(SPY-sammenligning mangler)"
        md = [f"### Runde {rid} ORB {'(DRY RUN)' if cfg.dry_run else ''}",
              f"Egenkapital {snap['equity']:.2f} USD, dagens resultat {snap['day_pl']:+.2f} USD, {len(snap['positions'])} posisjoner, "
              f"trades i dag {self.state.get('orb_trades', 0)}/{cfg.orb_max_trades}, marked OK: {'ja' if mkt else 'nei'}, "
              f"entry-vindu: {'ja' if entries_allowed else 'nei'}. Tokens i dag: {self.state['tokens_used']}/{cfg.daily_token_budget}.",
              bench,
              "\n".join(f"- {n}" for n in notes) or "(ingen signaler vurdert)"]
        if rows:
            md.append("| Aksje | Beslutning | Begrunnelse | Utfall |\n|---|---|---|---|\n" + "\n".join(
                f"| {r['symbol']} | {r['action']} | {r['reason']} | {r['outcome']}: {r['note']} |" for r in rows))
        self.journal.summary("\n\n".join(md))
        self.notify.live_log(self.day, "\n\n".join(md))
        save_state(cfg, self.state)

    def run_round(self, sess, force_entries=False):
        cfg = self.cfg
        if cfg.strategy == "orb":
            return self.run_round_orb(sess, force_entries)
        t0 = time.time()
        self.state["rounds"] += 1
        rid = f"{self.day}-{now_ny():%H%M}"
        snap = self.snapshot()
        self.safety(snap)
        if not cfg.dry_run:
            self.cancel_stale_entries(snap)
        now = now_ny()
        min_to_close = int((sess["close"] - now).total_seconds() // 60)
        elapsed = min(1.0, max(0.05, (now - sess["open"]).total_seconds() / max(1, (sess["close"] - sess["open"]).total_seconds())))
        entries_allowed = (not self.state["halted"]) and min_to_close > cfg.no_entry_before_close and \
            now >= sess["open"] + timedelta(minutes=cfg.first_round_after_open)
        if force_entries:
            entries_allowed = not self.state["halted"]

        if not entries_allowed and not snap["positions"]:
            log.info("Runde %s: ingen nye posisjoner tillatt og ingen åpne: hopper over AI", rid)
            return

        top, snaps, n_universe = self.universe(elapsed)
        cand_syms = [c["sym"] for c in top]
        pos_syms = list(snap["positions"].keys())
        need = list(dict.fromkeys(cand_syms + pos_syms + ["SPY", "QQQ"]))
        extra = [s for s in pos_syms if s not in snaps]
        if extra:
            snaps.update(self.api.snapshots(extra))
        b5 = self.api.bars(need, "5Min", datetime.now(timezone.utc) - timedelta(days=16))
        dly = self.api.bars(need, "1Day", datetime.now(timezone.utc) - timedelta(days=40))
        market = [F.stock_features(s, snaps.get(s), b5.get(s, []), dly.get(s, []), now) for s in ("SPY", "QQQ")]
        spy_chg = market[0]["chg_pct"] if market[0] else None
        feats = {s: F.stock_features(s, snaps.get(s), b5.get(s, []), dly.get(s, []), now, spy_chg)
                 for s in dict.fromkeys(cand_syms + pos_syms)}
        cands = []
        for c in top:
            f = feats.get(c["sym"])
            if f:
                f["shortable"] = c["shortable"]
                f["fractionable"] = c.get("fractionable", False)
                cands.append(f)
        raw_news = self.api.news(cand_syms + pos_syms)
        news = {}
        for s, items in raw_news.items():
            out = []
            for n in items[:2]:
                age = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(n["created_at"])).total_seconds() / 3600
                out.append(f"[{age:.0f}t siden] {n.get('headline', '')[:140]}")
            news[s] = out

        positions_ctx = [{**p, "features": feats.get(s)} for s, p in snap["positions"].items()]
        ctx = {"now_ny": f"{now:%Y-%m-%d %H:%M}", "min_to_close": min_to_close, "entries_allowed": entries_allowed,
               "market": market, "positions": positions_ctx,
               "account": {"equity": snap["equity"], "day_pl": snap["day_pl"], "exposure": snap["exposure"],
                           "n_positions": len(snap["positions"]),
                           "loss_limit": cfg.daily_loss_limit, "max_total": cfg.max_total_exposure,
                           "max_n": cfg.max_positions,
                           "short_allowed": snap["equity"] >= cfg.min_equity_for_short}}
        last_round = sess["close"] - timedelta(minutes=cfg.no_entry_before_close)
        rounds_left = 1 + max(0, int((last_round - now).total_seconds() // (cfg.round_minutes * 60)))
        cap = self.brain.round_cap(rounds_left)
        prompt = build_prompt(ctx, cands, news)
        while len(cands) > 5 and estimate_tokens(self.brain.system) + estimate_tokens(prompt) + cfg.max_completion_tokens > cap:
            cands = cands[:-1]                       # kutt svakeste kandidat til forespørselen får plass
            prompt = build_prompt(ctx, cands, news)
        self.journal.text(f"prompt-{rid}.txt", self.brain.system + "\n\n---\n\n" + prompt)

        res = self.brain.decide(prompt, cap)
        save_state(cfg, self.state)
        base = {"round": rid, "candidates": [c["sym"] for c in cands], "universe": n_universe,
                "equity": snap["equity"], "day_pl": round(snap["day_pl"], 2), "exposure": round(snap["exposure"], 2),
                "tokens_used_today": self.state["tokens_used"], "token_cap": cap, "usage": res.get("usage"),
                "ratelimit": res.get("ratelimit"), "entries_allowed": entries_allowed}
        if res.get("raw") is not None:
            self.journal.text(f"ai-{rid}.txt", res["raw"])
        md = [f"### Runde {rid} {'(DRY RUN)' if cfg.dry_run else ''}",
              f"Egenkapital {snap['equity']:.2f} USD, dagens resultat {snap['day_pl']:+.2f} USD, "
              f"i posisjoner {snap['exposure']:.0f} USD, {len(snap['positions'])} posisjoner. "
              f"Tokens brukt i dag: {self.state['tokens_used']}/{cfg.daily_token_budget}.",
              f"Kandidater ({len(cands)} av {n_universe}): " + ", ".join(
                  f"{c['sym']} {c['price']} ({c['chg_pct']:+}%, rvol {c['rvol']})" for c in cands)]
        if not res["ok"]:
            log.warning("Ingen handel denne runden: %s", res["error"])
            self.journal.round({**base, "ok": False, "error": res["error"]})
            self.journal.decision(rid, {"symbol": "-", "action": "ingen", "outcome": "ingen handel",
                                        "reason": res["error"]})
            md.append(f"**Ingen handel:** {res['error']}")
            self.journal.summary("\n\n".join(md))
            self.notify.live_log(self.day, "\n\n".join(md))
            return

        result = res["result"]
        st = {"equity": snap["equity"], "exposure": snap["exposure"], "n_positions": len(snap["positions"]),
              "pending_entries": len(snap["entries"]), "positions": snap["positions"],
              "candidates": {c["sym"]: c for c in cands}, "entries_allowed": entries_allowed,
              "halted": self.state["halted"], "buying_power": snap["buying_power"]}
        # posisjoner AI-en ikke nevnte: hold
        mentioned = {d["symbol"] for d in result["decisions"]}
        decisions = result["decisions"] + [{"symbol": s, "action": "hold", "usd": None, "stop": None,
                                            "reason": "(ikke nevnt av AI: beholdes)"}
                                           for s in snap["positions"] if s not in mentioned]
        actions, rows = plan(decisions, st, cfg)
        if any(r.get("short_blocked_low_equity") for r in rows):
            self.notify.send(f"short-sperret-{self.day}", "Short er sperret: kontoen er under 2 000 USD",
                             f"AI-en ville shorte, men egenkapitalen er {snap['equity']:.2f} USD.")
        for a in actions:
            self.execute(a, rid)
        for r in rows:
            self.journal.decision(rid, r)
        self.journal.round({**base, "ok": True, "market_view": result["market_view"], "n_actions": len(actions),
                            "seconds": round(time.time() - t0, 1)})
        md.append(f"**AI om markedet:** {result['market_view']}")
        md.append("| Aksje | AI vil | Begrunnelse | Utfall |\n|---|---|---|---|\n" + "\n".join(
            f"| {r['symbol']} | {r['action']}{' ' + str(r['usd']) + ' USD' if r.get('usd') else ''}"
            f"{' stop ' + str(r['stop']) if r.get('stop') else ''} | {r['reason']} | {r['outcome']}: {r['note']} |"
            for r in rows))
        self.journal.summary("\n\n".join(md))
        self.notify.live_log(self.day, "\n\n".join(md))
        save_state(cfg, self.state)

    def execute(self, a, rid):
        tag = "DRY RUN, ikke sendt: " if self.cfg.dry_run else ""
        try:
            if a["type"] == "enter":
                desc = (f"{'KJØP' if a['side'] == 'buy' else 'SHORT'} {a['qty']} {a['symbol']} limit {a['limit']} "
                        f"stop {a['stop']} (maks {a['notional']} USD)")
                self.state["orb_trades"] = int(self.state.get("orb_trades", 0)) + 1
                self.state.setdefault("orb_entered", {})[a["symbol"]] = pd.Timestamp.now(tz="UTC").isoformat()
                if not self.cfg.dry_run:
                    self.api.submit_entry(a["symbol"], a["side"], a["qty"], a["limit"], a["stop"])
                    # husk AI-ens stop: faller ordren tilbake til vanlig limit (brøkaksjer), legger safety() inn denne
                    self.state.setdefault("planned_stops", {})[a["symbol"]] = a["stop"]
                    save_state(self.cfg, self.state)
            elif a["type"] == "close":
                desc = f"LUKK {a['symbol']}"
                if not self.cfg.dry_run:
                    for o in self.api.open_orders():
                        if o["symbol"] == a["symbol"]:
                            self.api.cancel_order(o["id"])
                    time.sleep(1)
                    self.api.close_position(a["symbol"])
                self.state["orb_last_exit"] = pd.Timestamp.now(tz="UTC").isoformat()
            elif a["type"] == "tighten":
                desc = f"STRAM STOP {a['symbol']} {a['old']} -> {a['stop']}"
                if not self.cfg.dry_run:
                    self.api.replace_stop(a["order_id"], a["stop"])
            else:
                return
            log.info("%s%s", tag, desc)
            self.journal.event("order", tag + desc, round=rid, **a)
        except DryRunBlocked as e:
            log.info(str(e))
        except Exception as e:
            log.error("ordre feilet %s: %s", a, e)
            self.journal.event("order_error", str(e)[:500], round=rid, **a)

    # ---------- dagens løkke ----------
    def session(self):
        cal = self.api.calendar(self.day)
        if not cal or cal[0]["date"] != self.day:
            return None
        o = pd.Timestamp(f"{self.day} {cal[0]['open']}", tz=NY)
        c = pd.Timestamp(f"{self.day} {cal[0]['close']}", tz=NY)
        return {"open": o, "close": c}

    def run(self):
        cfg = self.cfg
        sess = self.session()
        if cfg.one_round:
            if sess is None:       # testkjøring på en ikke-børsdag: bruk forrige økt sine tider
                sess = {"open": now_ny().replace(hour=9, minute=30), "close": now_ny().replace(hour=16, minute=0)}
            log.info("ONE_ROUND: kjører én runde nå (dry_run=%s)", cfg.dry_run)
            self.run_round(sess, force_entries=cfg.dry_run)
            return
        if sess is None:
            log.info("Ikke børsdag i dag. Avslutter.")
            return
        start = time.time()
        now = now_ny()
        if now >= sess["close"] - timedelta(minutes=cfg.flatten_before_close):
            log.info("Børsen er stengt for i dag. Avslutter.")
            return
        if now < sess["open"]:
            wait = (sess["open"] - now).total_seconds()
            if wait > cfg.wait_for_open_minutes * 60:
                log.info("Mer enn %d min til åpning. Avslutter.", cfg.wait_for_open_minutes)
                return
            log.info("Venter %.0f min på åpning", wait / 60)
            time.sleep(wait + 5)
        first = sess["open"] + timedelta(minutes=cfg.first_round_after_open)
        step = timedelta(minutes=cfg.round_minutes)
        now = now_ny()
        next_round = first if now <= first else first + step * math.ceil((now - first) / step)
        last_entry_round = sess["close"] - timedelta(minutes=cfg.no_entry_before_close)
        flatten_at = sess["close"] - timedelta(minutes=cfg.flatten_before_close)
        log.info("Økt %s-%s. Første runde %s. Alt selges %s.", sess["open"].strftime("%H:%M"),
                 sess["close"].strftime("%H:%M"), next_round.strftime("%H:%M"), flatten_at.strftime("%H:%M"))
        while True:
            now = now_ny()
            if now >= flatten_at:
                self.flatten("børsslutt nærmer seg")
                break
            try:
                if now >= next_round:
                    if now <= last_entry_round and not self.state["halted"]:
                        self.run_round(sess)
                    else:
                        self.safety(self.snapshot())
                    next_round += step
                    while next_round <= now_ny():
                        next_round += step
                else:
                    self.safety(self.snapshot())
            except Exception as e:
                log.exception("feil i løkken: %s", e)
                self.journal.event("error", str(e)[:500])
            save_state(cfg, self.state)
            if (time.time() - start) / 60 > cfg.max_runtime_minutes:
                log.info("Maks kjøretid nådd: neste jobb tar over (stop loss ligger hos Alpaca).")
                break
            time.sleep(max(5, 60 - now_ny().second))
        save_state(cfg, self.state)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config()
    missing = cfg.missing_secrets()
    if missing:
        sys.exit("Mangler secrets: " + ", ".join(missing))
    print(f"Modus: {'DRY RUN (ingen ordre sendes)' if cfg.dry_run else 'PAPER-HANDEL'} | modell {cfg.model}")
    bot = Bot(cfg)
    check_account(cfg, bot.api.account())
    bot.journal.event("start", "start", dry_run=cfg.dry_run, one_round=cfg.one_round)
    bot.run()
    save_state(cfg, bot.state)


if __name__ == "__main__":
    main()
