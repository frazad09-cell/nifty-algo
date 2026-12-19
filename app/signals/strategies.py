"""Internal strategies evaluated on completed 5-minute NIFTY candles.

Each strategy returns a state per candle: +1 (bullish -> buy CE), -1 (bearish -> buy PE), 0 (none).
The runner enters only when the state of the latest completed candle changes to +1 or -1, so a
condition that stays true for many candles produces one alert, not one per candle.

To add a strategy later: write a function with the same signature and register it in STRATEGIES.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from . import indicators as ind


@dataclass(frozen=True)
class Candle:
    start: datetime  # candle start time, timezone-aware
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class DayHLC:
    high: float
    low: float
    close: float


Context = dict  # {"prev_day": {date: DayHLC}} plus anything a strategy needs


def macd_momentum(candles: list[Candle], ctx: Context) -> list[int]:
    """Notebook strategy 5: MACD(12,26,9) histogram above zero and rising -> +1;
    below zero and falling -> -1."""
    close = [c.close for c in candles]
    _, _, hist = ind.macd(close)
    out = [0]
    for i in range(1, len(hist)):
        if hist[i] > 0 and hist[i] > hist[i - 1]:
            out.append(1)
        elif hist[i] < 0 and hist[i] < hist[i - 1]:
            out.append(-1)
        else:
            out.append(0)
    return out


def bollinger_squeeze(candles: list[Candle], ctx: Context) -> list[int]:
    """Notebook strategy 6: Bollinger(20,2) width below its 60-bar 25th percentile on the previous
    candle (a squeeze), then a close above the upper band -> +1, below the lower band -> -1."""
    close = [c.close for c in candles]
    _, upper, lower, width = ind.bollinger(close)
    q25 = ind.rolling_quantile(width, 60, 0.25)
    out = [0]
    for i in range(1, len(candles)):
        squeeze_prev = width[i - 1] is not None and q25[i - 1] is not None and width[i - 1] < q25[i - 1]
        if squeeze_prev and upper[i] is not None and close[i] > upper[i]:
            out.append(1)
        elif squeeze_prev and lower[i] is not None and close[i] < lower[i]:
            out.append(-1)
        else:
            out.append(0)
    return out


def cpr_camarilla_fib(candles: list[Candle], ctx: Context) -> list[int]:
    """Notebook strategy 8, using the previous trading day's high/low/close for CPR and Camarilla:
    long  when close > CPR top and (close > Camarilla H3 or (close in the 60-bar Fibonacci
          38.2-61.8% zone and EMA9 > EMA21));
    short when close < CPR bottom and (close < Camarilla L3 or (close < Fib 61.8% and EMA9 < EMA21))."""
    prev_day: dict[date, DayHLC] = ctx.get("prev_day", {})
    close = [c.close for c in candles]
    high = [c.high for c in candles]
    low = [c.low for c in candles]
    e9, e21 = ind.ema(close, 9), ind.ema(close, 21)
    sh, sl = ind.rolling_max(high, 60), ind.rolling_min(low, 60)
    out = []
    for i, c in enumerate(candles):
        day = prev_day.get(c.start.date())
        if day is None or sh[i] is None or sl[i] is None:
            out.append(0)
            continue
        lv = ind.cpr_camarilla(day.high, day.low, day.close)
        rng = sh[i] - sl[i]
        fib382 = sh[i] - 0.382 * rng
        fib618 = sh[i] - 0.618 * rng
        golden = rng > 0 and fib618 <= close[i] <= fib382
        if close[i] > lv["cpr_tc"] and (close[i] > lv["cam_h3"] or (golden and e9[i] > e21[i])):
            out.append(1)
        elif close[i] < lv["cpr_bc"] and (close[i] < lv["cam_l3"] or (rng > 0 and close[i] < fib618 and e9[i] < e21[i])):
            out.append(-1)
        else:
            out.append(0)
    return out


@dataclass(frozen=True)
class StrategyDef:
    key: str
    title: str
    fn: Callable[[list[Candle], Context], list[int]]
    min_candles: int


STRATEGIES: dict[str, StrategyDef] = {
    "macd": StrategyDef("macd", "MACD histogram momentum (5m)", macd_momentum, 40),
    "bollinger": StrategyDef("bollinger", "Bollinger squeeze breakout (5m)", bollinger_squeeze, 85),
    "cpr": StrategyDef("cpr", "CPR + Camarilla + Fibonacci (5m)", cpr_camarilla_fib, 60),
}


def entry_signal(states: list[int]) -> int:
    """+1/-1 when the latest state is new compared with the previous candle, else 0."""
    if len(states) < 2:
        return 0
    last, prev = states[-1], states[-2]
    return last if last != 0 and last != prev else 0
