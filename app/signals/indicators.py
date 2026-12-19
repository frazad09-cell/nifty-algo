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
