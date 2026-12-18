"""AI-beslutninger via Groq (openai/gpt-oss-120b), med hardt tokenbudsjett.

- maks 150 000 tokens per dag (lagres i state-filen mellom kjøringer)
- maks ca. 7 000 tokens per kall og ett kall per runde, altså godt under 8K per minutt
- ingen nye forsøk ved feil: uleselig svar gir ingen handel
"""
import json
import logging
import re
import time

import requests

from .config import GROQ_URL

log = logging.getLogger("ai")

ACTIONS = ("buy", "short", "close", "hold")

SYSTEM = """Du er en disiplinert intradag-trader på en liten paper-konto (amerikanske aksjer).
Hver 15. minutt får du et grovutvalg av aksjer med mye bevegelse og volum, markedet (SPY/QQQ),
åpne posisjoner og dagens resultat. Alle sammenligninger er ferdig regnet ut for deg.

Du bestemmer selv: buy (long), short, close (lukk en åpen posisjon) eller hold.
Vurder ALLE åpne posisjoner på nytt hver runde. Det er helt greit å ikke gjøre noe.
Koden håndhever grensene (maks 200 USD per posisjon, maks 2 000 USD totalt, maks 10 posisjoner,
hele aksjer, stop loss på alt, dagsstopp ved -40 USD). Forslag som bryter dem blir avvist.
Gi stop-nivå (kurs) for hver ny posisjon: under kursen for buy, over for short, 0,4–5 % unna.
Du kan stramme stoppen på en åpen posisjon med "hold" + nytt "stop" (bare strammere, aldri løsere).

Svar KUN med ett JSON-objekt, uten annen tekst:
{"market_view":"<en setning>",
 "decisions":[{"symbol":"ABC","action":"buy|short|close|hold","usd":200,"stop":12.34,"reason":"<kort begrunnelse>"}]}
Ta med en linje per åpen posisjon (close eller hold) og bare de nye kandidatene du vil handle."""

def make_system(cfg) -> str:
    """Standardteksten (paper, 2 500 USD) er uendret. Andre grenser/live/brøkaksjer settes inn i teksten."""
    s = SYSTEM
    if cfg.live_trading:
        s = s.replace("liten paper-konto", "liten konto med EKTE penger")
    s = s.replace("Hver 15. minutt", f"Hver {cfg.round_minutes}. minutt")
    tot = f"{cfg.max_total_exposure:,.0f}".replace(",", " ")
    shares = "brøkaksjer tillatt (kun kjøp)" if cfg.fractional else "hele aksjer"
    s = s.replace("maks 200 USD per posisjon, maks 2 000 USD totalt, maks 10 posisjoner,\nhele aksjer,",
                  f"maks {cfg.max_position_usd:.0f} USD per posisjon, maks {tot} USD totalt, "
                  f"maks {cfg.max_positions} posisjoner,\n{shares},")
    s = s.replace("dagsstopp ved -40 USD", f"dagsstopp ved -{cfg.daily_loss_limit:.0f} USD")
    s = s.replace('"usd":200', f'"usd":{cfg.max_position_usd:.0f}')
    return s


COLS = ["sym", "price", "chg_pct", "vs_spy", "vwap", "vs_vwap", "vs_vwap_pct", "rvol", "atr_d", "atr_d_pct",
        "range_used_atr", "atr5m", "or_high", "or_low", "vs_or", "from_high_pct", "from_low_pct", "last30m_pct"]


def fmt_row(f: dict) -> str:
    return "|".join("" if f.get(c) is None else str(f.get(c)) for c in COLS)


def _s(v):
    return "-" if v is None else f"{v:+}"


def build_prompt(ctx: dict, candidates: list[dict], news: dict) -> str:
    acct = ctx["account"]
    lines = [
        f"Tid (New York): {ctx['now_ny']}. Minutter til stenging: {ctx['min_to_close']}. "
        f"Nye posisjoner tillatt: {'ja' if ctx['entries_allowed'] else 'nei'}.",
        f"Konto: egenkapital {acct['equity']:.2f} USD, dagens resultat {acct['day_pl']:+.2f} USD "
        f"(dagsstopp ved -{acct.get('loss_limit', 40):.0f}), i posisjoner {acct['exposure']:.0f}/{acct.get('max_total', 2000):.0f} USD, "
        f"{acct['n_positions']}/{acct.get('max_n', 10)} posisjoner, short tillatt: {'ja' if acct['short_allowed'] else 'NEI'}.",
        "",
        "MARKED: " + "; ".join(
            f"{m['sym']} {m['price']} ({m['chg_pct']:+}%), {m.get('vs_vwap')} VWAP ({_s(m.get('vs_vwap_pct'))}%), "
            f"{m['vs_or']} åpningsområdet, siste 30 min {m.get('last30m_pct')}%"
            for m in ctx["market"] if m and m.get("chg_pct") is not None),
        "",
        "Kolonner: " + "|".join(COLS),
        "(chg_pct=endring i dag %, rvol=volum mot normalt på samme tid, atr_d=dagsATR 14 USD, "
        "range_used_atr=dagens spenn/ATR, atr5m=5-min ATR, or=åpningsområdet 9:30-9:45, vs_or=kurs mot det)",
        "",
        "ÅPNE POSISJONER:",
    ]
    if not ctx["positions"]:
        lines.append("(ingen)")
    for p in ctx["positions"]:
        f = p.get("features") or {}
        lines.append(f"{p['symbol']} {p['side']} {p['qty']} stk, inn {p['entry']}, nå {p['price']}, "
                     f"resultat {p['upl']:+.2f} USD ({p['upl_pct']:+.2f}%), stop {p.get('stop') or 'mangler'}"
                     + (f" | {fmt_row(f)}" if f else ""))
    lines += ["", "KANDIDATER:"]
    for c in candidates:
        short_ok = "S" if c.get("shortable") else "-"
        lines.append(f"{fmt_row(c)}|short:{short_ok}")
    lines += ["", "NYHETER (siste 24 t, nyeste først):"]
    any_news = False
    for sym in [p["symbol"] for p in ctx["positions"]] + [c["sym"] for c in candidates]:
        items = news.get(sym) or []
        if items:
            any_news = True
            lines.append(f"{sym}: " + " / ".join(items[:2]))
    if not any_news:
        lines.append("(ingen)")
    return "\n".join(lines)


def estimate_tokens(text: str) -> int:
    return int(len(text) / 3.2) + 40      # bevisst høyt anslag


def parse_reply(text: str) -> dict:
    """Streng tolkning. Kaster ValueError hvis svaret ikke kan leses sikkert."""
    if not text or not text.strip():
        raise ValueError("tomt svar")
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    data = json.loads(t)
    if not isinstance(data, dict) or not isinstance(data.get("decisions"), list):
        raise ValueError("mangler 'decisions'-liste")
    out = []
    for d in data["decisions"]:
        if not isinstance(d, dict):
            raise ValueError("beslutning er ikke et objekt")
        sym = str(d.get("symbol", "")).upper().strip()
        act = str(d.get("action", "")).lower().strip()
        if not re.fullmatch(r"[A-Z]{1,5}", sym) or act not in ACTIONS:
            raise ValueError(f"ugyldig beslutning: {d}")
        if act in ("buy", "short") and d.get("usd") in (0, 0.0, "0", "0.0"):
            continue   # AI-en skrev usd 0 på et kjøp/short: ingen handel for denne aksjen, men resten av svaret brukes
        def num(k):
            v = d.get(k)
            if v in (None, ""):
                return None
            v = float(v)
            if v == 0:
                return None   # 0 betyr "ikke oppgitt" (typisk for hold/close), ikke en feil
            if v != v or v < 0:
                raise ValueError(f"ugyldig {k}: {d.get(k)}")
            return v
        out.append({"symbol": sym, "action": act, "usd": num("usd"), "stop": num("stop"),
                    "reason": str(d.get("reason", ""))[:400]})
    return {"market_view": str(data.get("market_view", ""))[:400], "decisions": out}


class TokenBudget:
    def __init__(self, cfg, state):
        self.cfg, self.state = cfg, state

    @property
    def used(self) -> int:
        return int(self.state.get("tokens_used", 0))

    def remaining(self) -> int:
        return self.cfg.daily_token_budget - self.used

    def add(self, n: int):
        self.state["tokens_used"] = self.used + int(n)


class Brain:
    def __init__(self, cfg, budget: TokenBudget):
        self.cfg, self.budget = cfg, budget
        self.system = make_system(cfg)
        self.last_call = 0.0

    def plan_size(self, prompt: str) -> tuple[int, int]:
        p = estimate_tokens(self.system) + estimate_tokens(prompt)
        return p, self.cfg.max_completion_tokens

    def round_cap(self, rounds_left: int) -> int:
        """Tokens denne runden får: dagens rest fordelt på rundene som gjenstår, maks 7 000."""
        return int(min(self.cfg.max_tokens_per_call, self.budget.remaining() / max(1, rounds_left)))

    def decide(self, prompt: str, cap: int | None = None) -> dict:
        """Returnerer {"ok": bool, "result"|"error", "raw", "usage"}. Aldri mer enn ett kall."""
        p_est, comp = self.plan_size(prompt)
        need = p_est + comp
        cap = min(cap or self.cfg.max_tokens_per_call, self.cfg.max_tokens_per_call)
        if need > cap:
            return {"ok": False, "error": f"forespørselen ville brukt ca. {need} tokens (> {cap} tillatt denne runden)"}
        if need > self.budget.remaining():
            return {"ok": False, "error": f"dagsbudsjett nådd ({self.budget.used}/{self.cfg.daily_token_budget} tokens)"}
        wait = 61 - (time.time() - self.last_call)       # aldri to kall innen samme minutt
        if wait > 0 and self.last_call:
            time.sleep(wait)
        body = {"model": self.cfg.model,
                "messages": [{"role": "system", "content": self.system}, {"role": "user", "content": prompt}],
                "temperature": 0.2, "max_completion_tokens": comp,
                "reasoning_effort": self.cfg.reasoning_effort,
                "response_format": {"type": "json_object"}}
        self.last_call = time.time()
        try:
            r = requests.post(GROQ_URL, json=body, timeout=90,
                              headers={"Authorization": f"Bearer {self.cfg.groq_key}"})
        except requests.RequestException as e:
            self.budget.add(p_est)                       # kan ha blitt telt hos Groq: regn det med
            return {"ok": False, "error": f"nettverksfeil: {e}"}
        hdr = {k: v for k, v in r.headers.items() if k.lower().startswith("x-ratelimit")}
        if r.status_code != 200:
            if r.status_code not in (401, 403, 429):
                self.budget.add(p_est)
            return {"ok": False, "error": f"Groq {r.status_code}: {r.text[:300]}", "ratelimit": hdr}
        data = r.json()
        usage = data.get("usage") or {}
        self.budget.add(usage.get("total_tokens") or need)
        raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        try:
            return {"ok": True, "result": parse_reply(raw), "raw": raw, "usage": usage, "ratelimit": hdr}
        except (ValueError, TypeError) as e:
            return {"ok": False, "error": f"uleselig AI-svar: {e}", "raw": raw, "usage": usage, "ratelimit": hdr}


VETO_SYSTEM = ("Du er risikovakt for en regelstyrt intradag-bot (amerikanske aksjer/ETF-er). Koden har funnet et "
               "kjøpssignal. Du kan bare si JA eller NEI, ikke finne på handler. Si veto (true) KUN ved konkrete "
               "røde flagg i nyhetene eller dataene (f.eks. regnskaps-/rettssak-/handelsstans-nyhet, ekstrem gap, "
               "tydelig svekket marked). Uten klare røde flagg: veto false. Svar KUN med JSON: "
               '{"veto":true|false,"reason":"<kort>"}')


def veto(self, sym: str, f: dict, news: list, market: str) -> dict:
    """Ett lite kall (ca. 600-900 tokens). Svikter det, blir det INGEN veto (regelen får bestemme)."""
    prompt = (f"Signal: KJØP {sym}. Kurs {f.get('price')}, {f.get('vs_vwap')} VWAP, åpningsområde "
              f"{f.get('or_low')}-{f.get('or_high')}, rvol {f.get('rvol')}, endring i dag {f.get('chg_pct')}%, "
              f"dagsATR {f.get('atr_d_pct')}%. Marked: {market}. Nyheter: {' / '.join(news) or '(ingen)'}")
    need = estimate_tokens(VETO_SYSTEM) + estimate_tokens(prompt) + 300
    if need > self.budget.remaining():
        return {"veto": False, "reason": "tokenbudsjett: ingen veto-sjekk"}
    body = {"model": self.cfg.model,
            "messages": [{"role": "system", "content": VETO_SYSTEM}, {"role": "user", "content": prompt}],
            "temperature": 0.1, "max_completion_tokens": 300, "reasoning_effort": self.cfg.reasoning_effort,
            "response_format": {"type": "json_object"}}
    try:
        r = requests.post(GROQ_URL, json=body, timeout=60, headers={"Authorization": f"Bearer {self.cfg.groq_key}"})
        if r.status_code != 200:
            return {"veto": False, "reason": f"Groq {r.status_code}: ingen veto-sjekk"}
        data = r.json()
        self.budget.add((data.get("usage") or {}).get("total_tokens") or need)
        raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        out = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.S))
        return {"veto": out.get("veto") is True, "reason": str(out.get("reason", ""))[:200]}
    except Exception as e:  # noqa: BLE001
        return {"veto": False, "reason": f"veto-feil ({str(e)[:80]}): ingen veto"}


Brain.veto = veto
