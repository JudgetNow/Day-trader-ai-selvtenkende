"""Gjør AI-forslag om til ordre, eller avviser dem. Ren logikk uten nettverk, så alt kan testes.

Grenser: paper-konto, maks 2 000 USD totalt i posisjoner, maks 200 USD per posisjon, maks 10 posisjoner,
hele aksjer, stop loss på alt, ingen short under 2 000 USD egenkapital, ingen nye posisjoner etter dagsstopp.
"""
import math

LIMIT_BUFFER = 0.003    # limit-pris 0,3 % unna kursen, så ordren fylles som en markedsordre men aldri dyrere


def round_px(x: float) -> float:
    return round(x + 1e-9, 2)


def default_stop(price: float, side: str, atr5m: float | None, cfg) -> float:
    dist = (atr5m or 0) * cfg.default_stop_atr5_mult
    dist = min(max(dist, price * cfg.min_stop_pct / 100 * 2), price * 3 / 100)   # 0,8 %–3 %
    return round_px(price - dist if side == "buy" else price + dist)


def check_stop(price: float, side: str, stop: float | None, atr5m, cfg) -> tuple[float, str]:
    """Gyldig stop på riktig side og 0,4–5 % unna. Ugyldig/manglende -> standardstopp, for langt/kort -> justert."""
    if stop is None:
        return default_stop(price, side, atr5m, cfg), "AI ga ingen stop: standardstopp brukt"
    if (side == "buy" and stop >= price) or (side == "sell" and stop <= price):
        return default_stop(price, side, atr5m, cfg), f"AI-stop {stop} på feil side av kursen: standardstopp brukt"
    dist_pct = abs(price - stop) / price * 100
    if dist_pct < cfg.min_stop_pct or dist_pct > cfg.max_stop_pct:
        d = min(max(dist_pct, cfg.min_stop_pct), cfg.max_stop_pct) / 100 * price
        s = round_px(price - d if side == "buy" else price + d)
        return s, f"AI-stop {stop} ({dist_pct:.2f} %) justert til {s}"
    return round_px(stop), ""


def plan(decisions: list[dict], st: dict, cfg) -> tuple[list[dict], list[dict]]:
    """st: equity, exposure, n_positions, pending_entries, positions{sym:{side,qty,stop,stop_order_id,price}},
    candidates{sym: features+shortable}, entries_allowed, halted, buying_power.
    Returnerer (handlinger, logg-rader). Hver AI-beslutning får en loggrad med utfall."""
    actions, log = [], []
    seen = set()
    exposure = float(st["exposure"])
    slots = cfg.max_positions - st["n_positions"] - st.get("pending_entries", 0)
    bp = float(st.get("buying_power", 1e12))
    short_ok = st["equity"] >= cfg.min_equity_for_short

    # lukking først
    ordered = sorted(decisions, key=lambda d: 0 if d["action"] == "close" else 1)
    for d in ordered:
        sym, act = d["symbol"], d["action"]
        row = {**d, "outcome": "", "note": ""}
        log.append(row)
        if sym in seen:
            row.update(outcome="avvist", note="symbolet står flere ganger i svaret")
            continue
        seen.add(sym)
        pos = st["positions"].get(sym)

        if act == "hold":
            row["outcome"] = "hold"
            if pos and d.get("stop"):
                new, old, px = d["stop"], pos.get("stop"), pos["price"]
                tighter = old is None or (new > old if pos["side"] == "long" else new < old)
                correct_side = new < px * 0.998 if pos["side"] == "long" else new > px * 1.002
                if tighter and correct_side and pos.get("stop_order_id"):
                    actions.append({"type": "tighten", "symbol": sym, "order_id": pos["stop_order_id"],
                                    "stop": round_px(new), "old": old})
                    row["note"] = f"stop strammet {old} -> {round_px(new)}"
                else:
                    row["note"] = "nytt stop ikke brukt (ikke strammere / feil side)"
            continue

        if act == "close":
            if not pos:
                row.update(outcome="avvist", note="ingen åpen posisjon")
            else:
                actions.append({"type": "close", "symbol": sym, "reason": d["reason"]})
                row["outcome"] = "lukkes"
            continue

        # buy / short
        side = "buy" if act == "buy" else "sell"
        c = st["candidates"].get(sym)
        why = None
        if st.get("halted"):
            why = "dagsstopp nådd (-40 USD): ingen nye posisjoner i dag"
        elif not st["entries_allowed"]:
            why = "utenfor tiden for nye posisjoner"
        elif pos:
            why = "har allerede posisjon i aksjen"
        elif c is None:
            why = "ikke i dagens kandidatliste"
        elif c["price"] is None or c["price"] >= cfg.max_price:
            why = "kurs mangler eller er 200 USD eller mer"
        elif slots <= 0:
            why = "maks 10 posisjoner"
        elif act == "short" and not short_ok:
            why = f"short sperret: egenkapital {st['equity']:.2f} er under {cfg.min_equity_for_short:.0f} USD"
            row["short_blocked_low_equity"] = True
        elif act == "short" and not c.get("shortable"):
            why = "aksjen kan ikke shortes (ikke easy-to-borrow)"
        if why:
            row.update(outcome="avvist", note=why)
            continue

        price = float(c["price"])
        usd = min(d.get("usd") or cfg.max_position_usd, cfg.max_position_usd,
                  cfg.max_total_exposure - exposure, bp)
        limit = round_px(price * (1 + LIMIT_BUFFER) if side == "buy" else price * (1 - LIMIT_BUFFER))
        # antall regnes mot den høyeste prisen ordren kan få, så posisjonen aldri passerer grensen
        qty = math.floor(usd / (price * (1 + LIMIT_BUFFER)))
        if cfg.fractional and side == "buy" and c.get("fractionable"):
            qty = math.floor(usd / (price * (1 + LIMIT_BUFFER)) * 1000) / 1000   # 3 desimaler, rundet ned
            if qty * price * (1 + LIMIT_BUFFER) < 1.0:
                row.update(outcome="avvist", note=f"under 1 USD (ledig {usd:.2f} USD)")
                continue
        if qty < 1 and not (cfg.fractional and side == "buy" and c.get("fractionable") and qty > 0):
            row.update(outcome="avvist", note=f"plass til 0 hele aksjer (ledig {usd:.2f} USD)")
            continue
        stop, stop_note = check_stop(price, side, d.get("stop"), c.get("atr5m"), cfg)
        notional = qty * price * (1 + LIMIT_BUFFER)
        actions.append({"type": "enter", "symbol": sym, "side": side, "qty": qty, "limit": limit,
                        "stop": stop, "price": price, "notional": round(notional, 2), "reason": d["reason"]})
        exposure += notional
        slots -= 1
        row.update(outcome="sendes" , note=f"{qty} stk à ca. {price} (maks {notional:.2f} USD), stop {stop}"
                   + (f"; {stop_note}" if stop_note else ""))
    return actions, log
