"""Manual CORE6 tracker. Public output is hypothetical, with no brokerage orders.

Each run reconstructs a model account from the same start date. Only completed
sessions are used. No durable account state, no broker account or order routes.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from math import floor, isfinite
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo
import json
import os
import time as clock

NY = ZoneInfo("America/New_York")
SYMBOLS = ("SPY", "QQQ", "SMH")
CAPITAL = 95.0  # hypothetical USD
INCEPTION = date(2026, 12, 21)
WARMUP = date(2026, 4, 1)
CALENDAR = "https://paper-api.alpaca.markets/v2/calendar"
BARS = "https://data.alpaca.markets/v2/stocks/bars"
CONTROLS = {
    "SPY": {"SPY": 1.0},
    "Fast 50/25/25": {"SPY": .5, "QQQ": .25, "SMH": .25},
    "Fast 50/50": {"SPY": .5, "SMH": .5},
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def get(endpoint, **params):
    key = os.environ.get("PAPER_KEY", "")
    secret = os.environ.get("PAPER_SECRET", "")
    if endpoint not in (CALENDAR, BARS) or not key.startswith("PK") or not secret:
        raise ValueError("Krever en paper-nøkkel og en godkjent datakilde")
    req = Request(endpoint + "?" + urlencode(params), method="GET",
                  headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
    client = build_opener(NoRedirect)
    for attempt in range(3):
        try:
            with client.open(req, timeout=25) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise RuntimeError(f"Alpaca avviste datakall med HTTP {exc.code}") from None
        except (TimeoutError, URLError):
            if attempt == 2:
                raise RuntimeError("Alpaca svarte ikke") from None
        clock.sleep(2 ** attempt)


def calendar(today):
    rows = get(CALENDAR, start=WARMUP.isoformat(), end=(today+timedelta(days=12)).isoformat())
    dates = [date.fromisoformat(row["date"]) for row in rows]
    if dates != sorted(set(dates)) or any(d.weekday() > 4 for d in dates):
        raise ValueError("Uventet børskalender")
    if any((b-a).days > 6 for a, b in zip(dates, dates[1:])):
        raise ValueError("Hull i børskalender")
    done = [d for d in dates if d < today]
    future = [d for d in dates if d >= today]
    if not done or not future or (today-done[-1]).days > 6 or (future[0]-today).days > 6:
        raise ValueError("Ufullstendig børskalender")
    return done, future[0]


def history(days):
    # End well outside the latest 15 minutes, even for runs just after midnight.
    args = dict(symbols=",".join(SYMBOLS), timeframe="1Day", feed="sip", adjustment="all",
                start=datetime.combine(days[0], time(), NY).isoformat(),
                end=datetime.combine(days[-1], time(20), NY).isoformat(),
                limit=10000, sort="asc")
    data = {d: {} for d in days}
    seen = set()
    while True:
        result = get(BARS, **args)
        for s, rows in result["bars"].items():
            if s not in SYMBOLS:
                raise ValueError("Uventet symbol")
            for row in rows:
                stamp = datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                d = stamp.astimezone(NY).date()
                price = float(row["c"])
                if (not stamp.tzinfo or d not in data or s in data[d]
                        or not isfinite(price) or price <= 0):
                    raise ValueError(f"Ugyldig eller duplisert kurs for {s} på {d}")
                data[d][s] = price
        token = result.get("next_page_token")
        if not token:
            break
        if token in seen or len(seen) >= 20:
            raise ValueError("Kunne ikke avslutte datahentingen")
        seen.add(token)
        args["page_token"] = token
    for d, px in data.items():
        if set(px) != set(SYMBOLS):
            raise ValueError(f"Ufullstendige dagskurser på {d}")
    return data


def month(d):
    return d.year * 12 + d.month


def signal(prices, session):
    # The session month's prices must never influence its own targets.
    ends = {month(d): d for d in sorted(prices) if month(d) < month(session)}
    cutoff = month(session) - 1
    if any(k not in ends for k in range(cutoff-6, cutoff+1)):
        raise ValueError("Mangler kurser til seks fullførte måneder")
    first, last = ends[cutoff-6], ends[cutoff]
    changes = {s: prices[last][s]/prices[first][s]-1 for s in SYMBOLS}
    winner = max(SYMBOLS, key=changes.get)
    weights = {"SPY": .5}
    if changes[winner] > 0:
        weights[winner] = weights.get(winner, 0.) + .5
    return weights, changes, first, last


@dataclass
class Book:
    fee: float
    cash: float = CAPITAL
    units: dict = field(default_factory=lambda: dict.fromkeys(SYMBOLS, 0))
    net: float = CAPITAL
    high: float = CAPITAL
    drawdown: float = 0.
    trades: int = 0

    def invested(self, px):
        return sum(q * px[s] / 1000 for s, q in self.units.items())

    def rebalance(self, px, weights):
        if not weights or min(weights.values()) < 0 or sum(weights.values()) > 1:
            raise ValueError("Ugyldig fordeling")
        nav = self.cash + self.invested(px)
        # Integer thousandths. Sell first, then cap buys by actual available cash.
        goals = {s: floor(1000 * nav * weights.get(s, 0) / px[s]) for s in SYMBOLS}
        for direction in (-1, 1):
            for s in SYMBOLS:
                delta = goals[s] - self.units[s]
                if delta * direction <= 0:
                    continue
                fill = px[s] * (1 + direction*self.fee)
                if delta > 0:
                    delta = min(delta, floor(1000*self.cash/fill))
                if abs(delta)*px[s] < 1000 and (direction > 0 or goals[s] != 0):
                    continue
                self.cash -= delta*fill/1000
                self.units[s] += delta
                self.trades += 1
                if self.cash < -1e-7 or self.units[s] < 0:
                    raise ValueError("Kontantgrense overskredet")

    def mark(self, px):
        self.net = self.cash + self.invested(px)*(1-self.fee)
        self.high = max(self.high, self.net)
        self.drawdown = min(self.drawdown, self.net/self.high-1)


def replay(prices, bps, start=INCEPTION):
    books = {name: Book(bps/10000) for name in ("CORE6", *CONTROLS)}
    previous = None
    for day in sorted(prices):
        if day < start:
            continue
        px = prices[day]
        if previous is None or month(day) != month(previous):
            weights, _, _, known = signal(prices, day)
            if known >= day:
                raise ValueError("Signal må være kjent før simulert handel")
            books["CORE6"].rebalance(px, weights)
            for name, target in CONTROLS.items():
                if previous is None or name != "SPY":
                    books[name].rebalance(px, target)
        for book in books.values():
            book.mark(px)
        previous = day
    return books


def summary(today):
    days, session = calendar(today)
    prices = history(days)
    weights, momentum, first, last = signal(prices, session)
    base = replay(prices, 3)
    stress = replay(prices, 8)
    if days[-1] < INCEPTION:
        status = "Første modellkjøp beregnes når sluttkursene for startdagen er tilgjengelige."
    elif month(days[-1]) != month(session):
        status = "Ny måned. Modellen justerer vektene ved neste sluttkurs."
    else:
        status = "Ingen ny rebalansering denne økten. Modellen beholder fordelingen."
    if session != today:
        status = f"Ingen børsøkt i dag. Neste økt er {session}. " + status

    report = [
        "## CORE6 · kun simulering",
        "Ingen ordre sendes. Ingen tilgang til livekonto. Kjøringen er ferdig etter denne rapporten.",
        f"**Økt {session}** · Siste fullførte handelsdag i beregningen er {days[-1]}.",
        status,
        "### Månedens målvekter",
        f"Oppgangen måles fra {first} til {last}. Tallene under gjelder modellen.",
        "| Fond | Seks måneder | Målvekt |", "|:--|--:|--:|",
    ]
    for s in SYMBOLS:
        report.append(f"| {s} | {momentum[s]:+.2%} | {weights.get(s,0):.0%} |")
    report += [
        f"| Kontanter | – | {1-sum(weights.values()):.0%} |",
        "### Simulert utvikling på samme startkapital",
        f"Modellstart {INCEPTION} med {CAPITAL:.2f} virtuelle USD. Rebalansering ved første "
        "sluttkurs og deretter første sluttkurs i hver måned.",
        "| Modell | USD | Avkastning | Mot SPY · prosentpoeng | Største fall | USD ved høyere kostnad |",
        "|:--|--:|--:|--:|--:|--:|",
    ]
    for name, book in base.items():
        excess = (book.net-base["SPY"].net)/CAPITAL*100
        report.append(f"| {name} | {book.net:.2f} | {book.net/CAPITAL-1:+.2%} | "
                      f"{excess:+.2f} | {book.drawdown:.2%} | {stress[name].net:.2f} |")
    report += [
        "", "Fast 50/25/25 fordeler SPY, QQQ og SMH. Fast 50/50 fordeler SPY og SMH.",
        "Hver start regner på nytt fra samme dato med justerte SIP-sluttkurser gjennom "
        "forrige børsdag. Historikken kan revideres. Antatt kostnad per side er 0,03 % "
        "og 0,08 % ved stresstest. Nettoverdi inkluderer beregnet salgskostnad. "
        "Skatt, renter og øvrige gebyrer er utelatt.",
    ]
    return "\n".join(x + ("\n" if not x.startswith("|") else "") for x in report)


if __name__ == "__main__":
    try:
        text = summary(datetime.now(NY).date())
    except (ValueError, RuntimeError, KeyError, TypeError, ArithmeticError) as exc:
        print("::error::Simuleringen stoppet uten å sende ordre. Kontroller kalender, data og paper-tilgang.")
        if isinstance(exc, RuntimeError):
            print(exc)
        raise SystemExit(1)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(text, encoding="utf-8")
    else:
        print(text)
