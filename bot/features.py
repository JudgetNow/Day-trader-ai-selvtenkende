"""Rene beregninger (ingen nettverk): VWAP, ATR, åpningsområde, relativt volum og alle sammenligninger.
AI-en får ferdig utregnede tall og ord som "over"/"under", så den slipper å regne selv."""
from datetime import date, datetime, time as dtime

import numpy as np
import pandas as pd

NY = "America/New_York"
OPEN, CLOSE = dtime(9, 30), dtime(16, 0)


def to_frame(rows: list[dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["o", "h", "l", "c", "v", "vw"])
    df = pd.DataFrame(rows)
    df.index = pd.to_datetime(df["t"], utc=True).dt.tz_convert(NY)
    for col in ("o", "h", "l", "c", "v", "vw"):
        if col not in df:
            df[col] = np.nan
    return df[["o", "h", "l", "c", "v", "vw"]].astype(float).sort_index()


def regular(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    t = df.index.time
    return df[(t >= OPEN) & (t < CLOSE)]


def vwap(today: pd.DataFrame) -> float | None:
    if today.empty or today["v"].sum() <= 0:
        return None
    px = today["vw"].where(today["vw"].notna(), (today["h"] + today["l"] + today["c"]) / 3)
    return float((px * today["v"]).sum() / today["v"].sum())


def atr(df: pd.DataFrame, n=14) -> float | None:
    if len(df) < 2:
        return None
    prev = df["c"].shift()
    tr = pd.concat([df["h"] - df["l"], (df["h"] - prev).abs(), (df["l"] - prev).abs()], axis=1).max(axis=1)
    tr = tr.iloc[1:]
    return float(tr.tail(n).mean()) if len(tr) else None


def opening_range(today: pd.DataFrame, minutes=15):
    end = dtime(9, 30 + minutes)
    r = today[today.index.time < end]
    if r.empty:
        return None
    return float(r["h"].max()), float(r["l"].min())


def rel_volume_by_time(reg: pd.DataFrame, day: date, now_t: dtime, lookback=10) -> float | None:
    """Dagens volum hittil / snittvolum fram til samme klokkeslett de siste dagene."""
    if reg.empty:
        return None
    upto = reg[reg.index.time < now_t]
    today_v = upto[upto.index.date == day]["v"].sum()
    past = upto[upto.index.date < day]
    if past.empty:
        return None
    per_day = past["v"].groupby(pd.Series(past.index.date, index=past.index)).sum().tail(lookback)
    per_day = per_day[per_day > 0]
    if len(per_day) < 3 or per_day.mean() <= 0:
        return None
    return float(today_v / per_day.mean())


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a / b - 1) * 100


def side_word(value, ref, flat_pct=0.05):
    if value is None or ref is None:
        return "ukjent"
    p = pct(value, ref)
    if abs(p) <= flat_pct:
        return "på"
    return "over" if p > 0 else "under"


def r2(x, n=2):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), n)


def stock_features(sym: str, snap: dict, bars5: list[dict], daily: list[dict], now: datetime,
                   spy_chg: float | None = None) -> dict | None:
    """Alle tall og sammenligninger for én aksje."""
    lt = (snap or {}).get("latestTrade") or {}
    prev = (snap or {}).get("prevDailyBar") or {}
    price = lt.get("p")
    if not price:
        return None
    prev_close = prev.get("c")
    df = regular(to_frame(bars5))
    day = pd.Timestamp(now).tz_convert(NY).date()
    today = df[df.index.date == day] if not df.empty else df
    dly = to_frame(daily)
    dly = dly[dly.index.date < day] if not dly.empty else dly   # bare fullførte dager
    if prev_close is None and not dly.empty:
        prev_close = float(dly["c"].iloc[-1])

    vw = vwap(today)
    atr_d = atr(dly.tail(15)) if not dly.empty else None
    atr5 = atr(today.tail(15)) if len(today) >= 3 else atr(df.tail(15))
    orng = opening_range(today)
    now_t = pd.Timestamp(now).tz_convert(NY).time()
    rvol = rel_volume_by_time(df, day, now_t)
    day_hi = float(today["h"].max()) if not today.empty else None
    day_lo = float(today["l"].min()) if not today.empty else None
    chg = pct(price, prev_close)
    last30 = pct(price, float(today["c"].iloc[-7])) if len(today) >= 7 else None
    day_open = float(today["o"].iloc[0]) if not today.empty else None
    today_vol = float((snap.get("dailyBar") or {}).get("v") or (today["v"].sum() if not today.empty else 0))

    f = {
        "sym": sym,
        "price": r2(price),
        "chg_pct": r2(chg),
        "vs_open_pct": r2(pct(price, day_open)),
        "vwap": r2(vw),
        "vs_vwap": side_word(price, vw),
        "vs_vwap_pct": r2(pct(price, vw)),
        "rvol": r2(rvol, 1),
        "vol_today": int(today_vol),
        "atr_d": r2(atr_d),
        "atr_d_pct": r2(atr_d / price * 100 if atr_d else None),
        "range_used_atr": r2((day_hi - day_lo) / atr_d if atr_d and day_hi is not None else None),
        "atr5m": r2(atr5, 3),
        "or_high": r2(orng[0]) if orng else None,
        "or_low": r2(orng[1]) if orng else None,
        "vs_or": ("over" if price > orng[0] else "under" if price < orng[1] else "inni") if orng else "ukjent",
        "day_high": r2(day_hi),
        "day_low": r2(day_lo),
        "from_high_pct": r2(pct(price, day_hi)),
        "from_low_pct": r2(pct(price, day_lo)),
        "last30m_pct": r2(last30),
    }
    if spy_chg is not None and chg is not None:
        f["vs_spy_pct"] = r2(chg - spy_chg)
        f["vs_spy"] = "sterkere" if chg - spy_chg > 0.1 else "svakere" if chg - spy_chg < -0.1 else "lik"
    return f


def coarse_score(rows: list[dict]) -> list[dict]:
    """Grovutvalg: rangerer på bevegelse (|endring|) og volum mot normalt. Høyest først."""
    if not rows:
        return []
    df = pd.DataFrame(rows)
    df["move_rank"] = df["abs_move"].rank(pct=True)
    df["vol_rank"] = df["rvol_est"].fillna(0).rank(pct=True)
    df["dv_rank"] = df["dollar_vol"].rank(pct=True)
    df["score"] = df["move_rank"] + df["vol_rank"] + 0.5 * df["dv_rank"]
    return df.sort_values("score", ascending=False).to_dict("records")


FUND_WORDS = ("ETF", " FUND", "TRUST", "PROSHARES", "DIREXION", "ISHARES", "2X", "3X", "LEVERAGED",
              "ULTRA", "BULL ", "BEAR ", "DAILY", "INVERSE", "SPDR", "INVESCO", "VANGUARD", "GRANITESHARES",
              "T-REX", "DEFIANCE", "YIELDMAX", "ETN")


def looks_like_fund(name: str) -> bool:
    n = f" {(name or '').upper()} "
    return any(w in n for w in FUND_WORDS)
