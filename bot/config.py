"""Alle innstillinger. Grensene brukeren har satt står her som faste tall og håndheves i koden (risk.py)."""
import os
from dataclasses import dataclass, field


def _env(name, default, cast=str):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    if cast is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return cast(raw)


# Kun paper-konto: adressen er hardkodet og kan ikke endres via miljøvariabler.
PAPER_TRADING_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


@dataclass
class Config:
    alpaca_key: str = field(default_factory=lambda: _env("ALPACA_API_KEY", ""))
    alpaca_secret: str = field(default_factory=lambda: _env("ALPACA_SECRET_KEY", ""))
    groq_key: str = field(default_factory=lambda: _env("GROQ_API_KEY", ""))
    model: str = field(default_factory=lambda: _env("GROQ_MODEL", "openai/gpt-oss-120b"))

    dry_run: bool = field(default_factory=lambda: _env("DRY_RUN", True, bool))
    # Brøkaksjer (kun kjøp, kun aksjer Alpaca merker som fractionable). AV som standard: live-oppførselen er uendret.
    fractional: bool = field(default_factory=lambda: _env("FRACTIONAL", False, bool))
    one_round: bool = field(default_factory=lambda: _env("ONE_ROUND", False, bool))

    # --- Kontosjekk: stopper hvis saldoen ikke ser ut som den riktige kontoen (ca. 2 500 USD) ---
    expected_equity: float = field(default_factory=lambda: _env("EXPECTED_EQUITY", 2500.0, float))
    equity_tolerance: float = field(default_factory=lambda: _env("EQUITY_TOLERANCE", 0.5, float))  # ±50 %

    # --- Faste grenser (brukerens regler) ---
    max_total_exposure: float = 2000.0      # aldri mer enn 2 000 USD i posisjoner til sammen
    max_position_usd: float = 200.0         # maks 200 USD per posisjon
    max_positions: int = 10                 # maks 10 posisjoner
    daily_loss_limit: float = 40.0          # stopp for dagen ved 40 USD tap
    min_equity_for_short: float = 2000.0    # ingen short under 2 000 USD

    # --- Utvalg ---
    max_candidates: int = 20
    max_price: float = 200.0                # kun aksjer under 200 USD
    min_price: float = field(default_factory=lambda: _env("MIN_PRICE", 3.0, float))
    min_today_volume: int = field(default_factory=lambda: _env("MIN_TODAY_VOLUME", 20000, int))  # IEX-volum

    # --- Stop loss (prosent av kurs) ---
    min_stop_pct: float = 0.4
    max_stop_pct: float = 5.0               # 5 % av 200 USD = maks ca. 10 USD tap per posisjon ved stopp
    default_stop_atr5_mult: float = 2.0     # standard-stopp hvis AI-en ikke gir et gyldig nivå

    # --- Timing (minutter) ---
    round_minutes: int = 15
    first_round_after_open: int = 15        # åpningsområdet (første 15 min) må være ferdig
    no_entry_before_close: int = 30         # ingen nye posisjoner siste 30 min
    flatten_before_close: int = 10          # alt selges 10 min før børsslutt
    wait_for_open_minutes: int = field(default_factory=lambda: _env("WAIT_FOR_OPEN_MINUTES", 90, int))
    max_runtime_minutes: int = field(default_factory=lambda: _env("MAX_RUNTIME_MINUTES", 345, int))

    # --- Groq-tokenbudsjett (gratisgrensen deles med en annen bot) ---
    daily_token_budget: int = 150_000
    max_tokens_per_call: int = 7_000        # én samtale per runde, godt under 8K per minutt
    max_completion_tokens: int = 2_500
    reasoning_effort: str = "low"

    journal_dir: str = field(default_factory=lambda: _env("JOURNAL_DIR", "journal"))
    state_dir: str = field(default_factory=lambda: _env("STATE_DIR", "state"))

    def missing_secrets(self) -> list[str]:
        out = []
        if not self.alpaca_key:
            out.append("ALPACA_API_KEY")
        if not self.alpaca_secret:
            out.append("ALPACA_SECRET_KEY")
        if not self.groq_key:
            out.append("GROQ_API_KEY")
        return out
