# Day-trader-ai-selvtenkende

AI-styrt day trading-bot for en **Alpaca paper-konto**, bygget på ideer og kode fra
[day-trader-bot](https://github.com/JudgetNow/day-trader-bot). AI-en (`openai/gpt-oss-120b` hos Groq)
bestemmer selv, og koden håndhever grensene.

## Slik virker den
Hvert 15. minutt i børstiden (første runde 9:45 New York-tid, siste 15:30):
1. **Grovutvalg (kode):** de mest aktive aksjene og dagens største bevegere fra Alpacas screener. Bare vanlige aksjer
   (ingen fond/ETF), kurs 3–200 USD og nok volum. Rangert på bevegelse i dag og volum mot normalt. Topp 20 går videre.
2. **Tall (kode):** kurs, endring i dag, VWAP, volum mot normalt på samme tid av dagen, ATR (daglig 14 og 5 min),
   åpningsområdet 9:30–9:45, dagens topp og bunn, siste 30 min, styrke mot SPY og ferske nyheter.
   Alle sammenligninger (over/under VWAP, over/inni/under åpningsområdet, sterkere/svakere enn SPY) regnes ut i koden.
3. **AI:** får dette, i tillegg til SPY/QQQ, åpne posisjoner og dagens resultat, og svarer buy/short/close/hold
   med stop-nivå og begrunnelse. Alle åpne posisjoner vurderes på nytt hver runde.
4. **Risikosjekk (kode)** før noe sendes:

| Regel | Hvordan |
|---|---|
| Kun paper | Adressen `paper-api.alpaca.markets` er hardkodet, og kontonummeret må starte med `PA` |
| Riktig konto | Saldoen skrives i loggen ved start. Avvik fra ca. 2 500 USD (±50 %) stopper boten |
| Maks 2 000 USD totalt | Verdien av posisjoner pluss ventende kjøp sjekkes før hver ny ordre |
| Maks 200 USD per posisjon, hele aksjer | Antall = rundet ned av 200 / (kurs + 0,3 %) |
| Maks 10 posisjoner | Telles med ventende ordre |
| Stop loss på alt | Hver ordre sendes med stop festet (OTO). Hvert minutt sjekkes at alle posisjoner har stopp, og manglende stopp legges inn. Stoppen må ligge 0,4–5 % unna, ellers justeres den |
| -40 USD på dagen | Sjekkes hvert minutt. Da selges alt, og det blir ingen flere handler den dagen |
| Børsslutt | Ingen nye posisjoner siste 30 min. Alt selges 10 min før stengning (halve dager håndteres) |
| Short | Bare hvis egenkapitalen er minst 2 000 USD og aksjen er easy-to-borrow. Er kontoen under 2 000, får du et varsel |
| Uleselig AI-svar | Ingen handel den runden, og ingen nytt forsøk |

**Varsler** kommer som GitHub-issue i dette repoet (du får e-post), som advarsel i Actions-loggen og på ntfy hvis du
legger inn secret `NTFY_TOPIC`.

## Groq-budsjett
Gratisgrensen for `openai/gpt-oss-120b` er 8K tokens/min og 200K/dag, og den deles med en annen bot. Boten bruker
derfor **maks 150 000 tokens per dag** (telleren lagres mellom jobbene i Actions-cache) og gjør **ett kall per
runde på maks 7 000 tokens**, med minst 61 sekunder mellom kall. Dagens rest fordeles på rundene som gjenstår.

## Logg
Hver kjøring har oppsummeringen på Actions-siden og en `journal-<id>`-artefakt (90 dager) med:
`decisions.jsonl` (hver beslutning med AI-ens begrunnelse og utfallet etter risikosjekken), `rounds.jsonl`,
`events.jsonl` (ordre, stopp, dagsstopp), `prompt-*.txt` (nøyaktig hva AI-en fikk) og `ai-*.txt` (råsvaret).

## Oppsett
Secrets (Settings → Secrets and variables → Actions): `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `GROQ_API_KEY`.

**Ekte paper-handel er av** til repo-variabelen `PAPER_TRADING_CONFIRMED` settes til `true`
(Settings → Secrets and variables → Actions → *Variables*). Uten den kjører alle planlagte kjøringer som dry run.

Arbeidsflyten `ai-day-trader` starter selv hver børsdag (to jobber etter hverandre dekker 9:30–16:00).
Manuell test: Actions → ai-day-trader → *Run workflow* (dry run + én runde).
NB: planlagte kjøringer virker bare fra standardgrenen (`main`), og GitHub slår dem av etter 60 dager uten
aktivitet i repoet.

## Lokalt
```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

Dette er et eksperiment på papirpenger, ikke en bevist strategi.


## Ekte penger (valgfritt, liten konto)
Egen jobb `ai-day-trader-LIVE` (`.github/workflows/trader-live.yml`), adskilt fra paper-boten: egne nøkler
(`ALPACA_LIVE_KEY`, `ALPACA_LIVE_SECRET`), egen state, egne grenser. Startes bare for hånd.
Ekte ordrer sendes bare når **alle tre** er oppfylt: repo-variabelen `LIVE_TRADING_CONFIRMED=true`, `dry_run=false`
og `confirm=JA-EKTE-PENGER`. Ellers er det tørrkjøring.
Grenser (konto ca. 97 USD): maks 35 USD per posisjon, 3 posisjoner, 90 USD totalt, dagsstopp 8 USD, bunngrense 85 USD,
kun kjøp (short krever 2 000 USD), brøkaksjer, runde hver 30. min. Nøkkeltype må stemme med modus (AK = live, PK = paper).
Ingen garanti for gevinst; hele innsatsen kan gå tapt.
