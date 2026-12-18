"""Opening range breakout (ORB), kun long, kode bestemmer. Rene funksjoner uten nettverk.
Entry: kurs over åpningsområdets topp (første 15 min), siste ferdige 5-min-stearinlys over toppen, over VWAP,
ikke for langt opp fra toppen, markedet (SPY) ikke under VWAP. Stop: under åpningsområdets bunn / 0,4 x dagsATR.
Exit: kurs og siste ferdige stearinlys under VWAP (etter minimum holdetid). Stopp ligger hos Alpaca, alt selges før stengetid."""
import pandas as pd

from . import features as F


def last_closed_close(bars5: list[dict], now) -> float | None:
    """Sluttkurs for siste FERDIGE 5-min-stearinlys i dag (det som pågår telles ikke)."""
    df = F.regular(F.to_frame(bars5))
    if df.empty:
        return None
    now = pd.Timestamp(now).tz_convert(F.NY)
    today = df[df.index.date == now.date()]
    done = today[today.index + pd.Timedelta(minutes=5) <= now]
    return float(done["c"].iloc[-1]) if not done.empty else None


def market_ok(spy: dict | None) -> bool:
    return bool(spy) and spy.get("vs_vwap") != "under" and (spy.get("chg_pct") is None or spy["chg_pct"] > -1.5)


def entry_signal(f: dict | None, closed: float | None, mkt_ok: bool):
    """Returnerer (ok, begrunnelse, stop, styrke)."""
    if not f:
        return False, "ingen data", None, 0
    px, hi, lo, vw, atr_d = f.get("price"), f.get("or_high"), f.get("or_low"), f.get("vwap"), f.get("atr_d")
    if None in (px, hi, lo, vw) or closed is None:
        return False, "mangler åpningsområde/VWAP/ferdig lys", None, 0
    if not mkt_ok:
        return False, "markedet (SPY) under VWAP", None, 0
    if px <= hi:
        return False, f"kurs {px} ikke over åpningstopp {hi}", None, 0
    if closed <= hi:
        return False, f"siste ferdige lys {closed} ikke over åpningstopp {hi}", None, 0
    if px <= vw:
        return False, f"kurs {px} under VWAP {vw}", None, 0
    width = max(hi - lo, 1e-9)
    max_ext = max(0.5 * width, 0.15 * (atr_d or 0))
    if px - hi > max_ext:
        return False, f"for sent: {px - hi:.2f} over toppen (maks {max_ext:.2f})", None, 0
    rv = f.get("rvol")
    if rv is not None and rv < float(__import__('os').environ.get('ORB_MIN_RVOL','0.6')):
        return False, f"lavt volum (rvol {rv})", None, 0
    stop = lo
    if atr_d:
        stop = min(stop, px - 0.4 * atr_d)
    if stop >= px:
        return False, "ugyldig stop", None, 0
    strength = (px - hi) / width
    return True, f"ORB: {px} over åpningstopp {hi}, over VWAP {vw}, lys {closed}, stop ca. {stop:.2f}", round(stop, 2), strength


def exit_signal(f: dict | None, closed: float | None, held_min: float, min_hold: int):
    """Returnerer (lukk?, begrunnelse). Stopp hos Alpaca gjelder alltid; dette er momentum-exit."""
    if not f or closed is None or f.get("vwap") is None:
        return False, "ingen data: beholdes"
    if held_min < min_hold:
        return False, f"holdt {held_min:.0f} min (< {min_hold}): beholdes"
    if f["price"] < f["vwap"] and closed < f["vwap"]:
        return True, f"kurs {f['price']} og lys {closed} under VWAP {f['vwap']}: momentum borte"
    return False, "over VWAP: beholdes"
