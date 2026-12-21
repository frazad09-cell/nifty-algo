"""Plain-Python technical indicators over lists of floats. Missing values are None.

Definitions follow the 5.13 Gemini notebook (pandas defaults): EMA with adjust=False, rolling standard
deviation with ddof=1, rolling quantile with linear interpolation and a full window required."""

from __future__ import annotations

import math
from typing import Sequence

Series = list  # list[float | None]


def ema(values: Sequence[float], span: int) -> Series:
    alpha = 2.0 / (span + 1.0)
    out: Series = []
    prev = None
    for v in values:
        prev = v if prev is None else alpha * v + (1.0 - alpha) * prev
        out.append(prev)
    return out


def ema_of(values: Sequence[float | None], span: int) -> Series:
    """EMA that starts at the first non-missing value."""
    alpha = 2.0 / (span + 1.0)
    out: Series = []
    prev = None
    for v in values:
        if v is None:
            out.append(None)
            continue
        prev = v if prev is None else alpha * v + (1.0 - alpha) * prev
        out.append(prev)
    return out


def rolling_mean(values: Sequence[float], window: int) -> Series:
    out: Series = []
    for i in range(len(values)):
        if i + 1 < window:
            out.append(None)
        else:
            out.append(sum(values[i + 1 - window:i + 1]) / window)
    return out


def rolling_std(values: Sequence[float], window: int) -> Series:
    out: Series = []
    for i in range(len(values)):
        if i + 1 < window:
            out.append(None)
            continue
        w = values[i + 1 - window:i + 1]
        m = sum(w) / window
        out.append(math.sqrt(sum((x - m) ** 2 for x in w) / (window - 1)))
    return out


def quantile(sorted_vals: Sequence[float], q: float) -> float:
    pos = (len(sorted_vals) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def rolling_quantile(values: Sequence[float | None], window: int, q: float) -> Series:
    out: Series = []
    for i in range(len(values)):
        if i + 1 < window:
            out.append(None)
            continue
        w = values[i + 1 - window:i + 1]
        if any(x is None for x in w):
            out.append(None)
            continue
        out.append(quantile(sorted(w), q))
    return out


def rolling_max(values: Sequence[float], window: int) -> Series:
    return [None if i + 1 < window else max(values[i + 1 - window:i + 1]) for i in range(len(values))]


def rolling_min(values: Sequence[float], window: int) -> Series:
    return [None if i + 1 < window else min(values[i + 1 - window:i + 1]) for i in range(len(values))]


def macd(close: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[Series, Series, Series]:
    e_fast, e_slow = ema(close, fast), ema(close, slow)
    line = [a - b for a, b in zip(e_fast, e_slow, strict=True)]
    sig = ema(line, signal)
    hist = [a - b for a, b in zip(line, sig, strict=True)]
    return line, sig, hist


def bollinger(close: Sequence[float], window: int = 20, k: float = 2.0) -> tuple[Series, Series, Series, Series]:
    mid = rolling_mean(close, window)
    sd = rolling_std(close, window)
    upper = [None if m is None else m + k * s for m, s in zip(mid, sd, strict=True)]
    lower = [None if m is None else m - k * s for m, s in zip(mid, sd, strict=True)]
    width = [None if m in (None, 0) else (u - lo) / m for m, u, lo in zip(mid, upper, lower, strict=True)]
    return mid, upper, lower, width


def cpr_camarilla(prev_high: float, prev_low: float, prev_close: float) -> dict:
    """Central pivot range and Camarilla H3/L3 from the previous session's high, low and close."""
    rng = prev_high - prev_low
    p = (prev_high + prev_low + prev_close) / 3.0
    bc = (prev_high + prev_low) / 2.0
    tc = (p - bc) + p
    return {
        "pivot": p,
        "cpr_bc": min(bc, tc),
        "cpr_tc": max(bc, tc),
        "cam_h3": prev_close + rng * (1.1 / 4.0),
        "cam_l3": prev_close - rng * (1.1 / 4.0),
    }


def rsi(close: Sequence[float], period: int = 14) -> Series:
    """Wilder-style RSI (exponential smoothing with alpha = 1/period), as in the notebook."""
    alpha = 1.0 / period
    out: Series = [None]
    avg_gain = avg_loss = None
    for i in range(1, len(close)):
        d = close[i] - close[i - 1]
        g, lo = max(d, 0.0), max(-d, 0.0)
        if avg_gain is None:
            avg_gain, avg_loss = g, lo
        else:
            avg_gain = alpha * g + (1 - alpha) * avg_gain
            avg_loss = alpha * lo + (1 - alpha) * avg_loss
        if avg_loss == 0:
            out.append(100.0 if avg_gain > 0 else 50.0)
        else:
            out.append(100.0 - 100.0 / (1.0 + avg_gain / avg_loss))
    return out


def atr(high: Sequence[float], low: Sequence[float], close: Sequence[float], period: int = 14) -> Series:
    trs = []
    for i in range(len(close)):
        if i == 0:
            trs.append(high[i] - low[i])
        else:
            trs.append(max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    alpha = 1.0 / period
    out: Series = []
    prev = None
    for tr in trs:
        prev = tr if prev is None else alpha * tr + (1 - alpha) * prev
        out.append(prev)
    return out


def supertrend(high: Sequence[float], low: Sequence[float], close: Sequence[float],
               period: int = 10, mult: float = 3.0) -> tuple[Series, list[int]]:
    """Standard Supertrend. Returns (line, direction) with direction +1 (up) / -1 (down)."""
    a = atr(high, low, close, period)
    n = len(close)
    line: Series = [None] * n
    direction = [1] * n
    fub = flb = None
    for i in range(n):
        hl2 = (high[i] + low[i]) / 2.0
        bub, blb = hl2 + mult * a[i], hl2 - mult * a[i]
        if i == 0:
            fub, flb = bub, blb
            direction[i] = 1 if close[i] >= hl2 else -1
        else:
            fub = bub if (bub < fub or close[i - 1] > fub) else fub
            flb = blb if (blb > flb or close[i - 1] < flb) else flb
            d = direction[i - 1]
            if d == 1 and close[i] < flb:
                d = -1
            elif d == -1 and close[i] > fub:
                d = 1
            direction[i] = d
        line[i] = flb if direction[i] == 1 else fub
    return line, direction


def adx(high: Sequence[float], low: Sequence[float], close: Sequence[float], period: int = 14) -> Series:
    """Wilder's ADX (trend strength, 0-100; above ~20-25 is usually read as trending). None until warmed up."""
    n = len(close)
    out: Series = [None] * n
    if n < 2:
        return out
    alpha = 1.0 / period
    tr_s = pdm_s = mdm_s = adx_v = None
    for i in range(1, n):
        up, down = high[i] - high[i - 1], low[i - 1] - low[i]
        pdm = up if (up > down and up > 0) else 0.0
        mdm = down if (down > up and down > 0) else 0.0
        tr = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
        if tr_s is None:
            tr_s, pdm_s, mdm_s = tr, pdm, mdm
        else:
            tr_s = alpha * tr + (1 - alpha) * tr_s
            pdm_s = alpha * pdm + (1 - alpha) * pdm_s
            mdm_s = alpha * mdm + (1 - alpha) * mdm_s
        if tr_s <= 0:
            continue
        pdi, mdi = 100 * pdm_s / tr_s, 100 * mdm_s / tr_s
        dx = 0.0 if pdi + mdi == 0 else 100 * abs(pdi - mdi) / (pdi + mdi)
        adx_v = dx if adx_v is None else alpha * dx + (1 - alpha) * adx_v
        if i >= 2 * period:
            out[i] = adx_v
    return out
