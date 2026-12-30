"""Internal strategies evaluated on completed 5-minute NIFTY candles.

Each strategy returns a state per candle: +1 (bullish -> buy CE), -1 (bearish -> buy PE), 0 (none).
The runner enters only when the state of the latest completed candle changes to +1 or -1, so a
condition that stays true for many candles produces one alert, not one per candle.

To add a strategy later: write a function with the same signature and register it in STRATEGIES.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable

from ..clock import IST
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


def go1(candles: list[Candle], ctx: Context) -> list[int]:
    """Internal twin of the GO_1 Chartink scanners (on completed candles):
    CE: EMA9 crosses above EMA21, RSI(14) > 55, green candle.
    PE: EMA9 crosses below EMA21, RSI(14) < 45, red candle."""
    close = [c.close for c in candles]
    e9, e21, r = ind.ema(close, 9), ind.ema(close, 21), ind.rsi(close, 14)
    out = [0]
    for i in range(1, len(candles)):
        c = candles[i]
        up = e9[i - 1] <= e21[i - 1] and e9[i] > e21[i]
        down = e9[i - 1] >= e21[i - 1] and e9[i] < e21[i]
        if up and r[i] is not None and r[i] > 55 and c.close > c.open:
            out.append(1)
        elif down and r[i] is not None and r[i] < 45 and c.close < c.open:
            out.append(-1)
        else:
            out.append(0)
    return out


def supertrend_flip(candles: list[Candle], ctx: Context) -> list[int]:
    """Internal twin of the Supertrend Chartink scanners: close crosses above/below Supertrend(10,3),
    i.e. the Supertrend direction flips on this candle."""
    _, d = ind.supertrend([c.high for c in candles], [c.low for c in candles], [c.close for c in candles])
    out = [0]
    for i in range(1, len(d)):
        out.append(d[i] if d[i] != d[i - 1] else 0)
    return out


def opening_range_breakout(candles: list[Candle], ctx: Context) -> list[int]:
    """Internal twin of the ORB Chartink scanners: close crosses above today's first 15-minute high
    (09:15-09:30) -> +1, below its low -> -1. Active from the 09:30 candle onwards."""
    ranges: dict[date, tuple[float, float]] = {}
    for c in candles:
        t = c.start.astimezone(IST)
        if t.hour == 9 and 15 <= t.minute < 30:
            hi, lo = ranges.get(t.date(), (float("-inf"), float("inf")))
            ranges[t.date()] = (max(hi, c.high), min(lo, c.low))
    out = [0]
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        t = c.start.astimezone(IST)
        rng = ranges.get(t.date())
        if rng is None or (t.hour, t.minute) < (9, 30) or p.start.astimezone(IST).date() != t.date():
            out.append(0)
            continue
        hi, lo = rng
        if p.close <= hi < c.close:
            out.append(1)
        elif p.close >= lo > c.close:
            out.append(-1)
        else:
            out.append(0)
    return out


def cpr_width_pct(day: DayHLC) -> float:
    lv = ind.cpr_camarilla(day.high, day.low, day.close)
    return (lv["cpr_tc"] - lv["cpr_bc"]) * 100.0 / lv["pivot"] if lv["pivot"] else 0.0


def narrow_cpr_breakout(candles: list[Candle], ctx: Context, narrow_ratio: float = 0.6, lookback: int = 5,
                        bar_minutes: int = 15) -> list[int]:
    """Narrow CPR + previous-day high/low breakout, at most one signal a day.

    A day counts as narrow when its CPR width (from the previous session) is below `narrow_ratio` x the average
    width of the previous `lookback` sessions: a compressed range that often precedes a trending day. On such days
    the first completed 15-minute bar (from 09:15) that closes above the previous day's high gives +1 (CE), below
    its low -1 (PE). The state then stays the same for the rest of the day, so there is one entry at most."""
    prev_day: dict[date, DayHLC] = ctx.get("prev_day", {})
    dates = sorted(prev_day)
    widths = {d: cpr_width_pct(prev_day[d]) for d in dates}
    narrow: set[date] = set()
    for k, d in enumerate(dates):
        prior = [widths[x] for x in dates[max(0, k - lookback):k]]
        if len(prior) == lookback and widths[d] < narrow_ratio * (sum(prior) / lookback):
            narrow.add(d)
    out: list[int] = []
    day = None
    state = 0
    for c in candles:
        t = c.start.astimezone(IST)
        if t.date() != day:
            day, state = t.date(), 0
        if state == 0 and day in narrow:
            mins = t.hour * 60 + t.minute + 5 - (9 * 60 + 15)
            if mins % bar_minutes == 0:  # this 5-minute candle completes a 15-minute bar
                pdh, pdl = prev_day[day].high, prev_day[day].low
                if c.close > pdh:
                    state = 1
                elif c.close < pdl:
                    state = -1
        out.append(state)
    return out


# ---------------------------------------------------------------- ported from the owner's TradingView scripts
# Signals only: entries follow the script, exits are this app's rules (stop %, trailing floors, target,
# square-off), so they can be compared fairly with the other strategies. Time checks use the candle's start
# time, like Pine's `time`. Pine's supertrend direction is -1 for an uptrend; ind.supertrend uses +1.

def _hhmm(c: Candle) -> int:
    t = c.start.astimezone(IST)
    return t.hour * 100 + t.minute


def _pop_std(values: list[float], window: int) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(values)):
        if i + 1 < window:
            out.append(None)
            continue
        w = values[i + 1 - window: i + 1]
        m = sum(w) / window
        out.append((sum((x - m) ** 2 for x in w) / window) ** 0.5)
    return out


def bb_kc_squeeze(candles: list[Candle], ctx: Context, length: int = 20, bb_mult: float = 2.0,
                  kc_mult: float = 1.5, start: int = 930, end: int = 1510) -> list[int]:
    """'BB-KC Squeeze v2': Bollinger(20,2) inside Keltner(EMA20 +/- 1.5 x ATR20) on the previous candle and not
    on this one (squeeze fires); +1 if close > BB middle, close > EMA21 and Supertrend(10,3) up; -1 mirrored."""
    close = [c.close for c in candles]
    hi, lo = [c.high for c in candles], [c.low for c in candles]
    mid = ind.rolling_mean(close, length)
    sd = _pop_std(close, length)  # Pine ta.bb uses the population standard deviation
    kc_mid, kc_rng = ind.ema(close, length), ind.atr(hi, lo, close, length)
    e21 = ind.ema(close, 21)
    _, st = ind.supertrend(hi, lo, close, 10, 3.0)
    on: list[bool] = []
    for i in range(len(close)):
        if mid[i] is None:
            on.append(False)
            continue
        bu, bl = mid[i] + bb_mult * sd[i], mid[i] - bb_mult * sd[i]
        ku, kl = kc_mid[i] + kc_mult * kc_rng[i], kc_mid[i] - kc_mult * kc_rng[i]
        on.append(bu < ku and bl > kl)
    out = [0]
    for i in range(1, len(close)):
        sig = 0
        if on[i - 1] and not on[i] and mid[i] is not None and start <= _hhmm(candles[i]) < end:
            if close[i] > mid[i] and close[i] > e21[i] and st[i] == 1:
                sig = 1
            elif close[i] < mid[i] and close[i] < e21[i] and st[i] == -1:
                sig = -1
        out.append(sig)
    return out


def magic_wave(candles: list[Candle], ctx: Context, tc: int = 1040, end: int = 1510,
               min_range: float = 0.0012) -> list[int]:
    """'MagicWave v2': the 10:40 candle is the time candle (used only if its range is >= 0.12% of its close).
    After it: +1 while close > its high with close > EMA21 and Supertrend(10,3) up; -1 mirrored below its low.
    The script re-enters every candle while flat; here an entry needs the state to turn on again."""
    close = [c.close for c in candles]
    hi, lo = [c.high for c in candles], [c.low for c in candles]
    e21 = ind.ema(close, 21)
    _, st = ind.supertrend(hi, lo, close, 10, 3.0)
    out: list[int] = []
    day = None
    tc_hl: tuple[float, float] | None = None
    for i, c in enumerate(candles):
        d = c.start.astimezone(IST).date()
        if d != day:
            day, tc_hl = d, None
        hm = _hhmm(c)
        if hm == tc:
            tc_hl = (c.high, c.low) if c.close and (c.high - c.low) / c.close >= min_range else None
        sig = 0
        if tc_hl is not None and tc < hm < end:
            if c.close > tc_hl[0] and c.close > e21[i] and st[i] == 1:
                sig = 1
            elif c.close < tc_hl[1] and c.close < e21[i] and st[i] == -1:
                sig = -1
        out.append(sig)
    return out


def fvg_retest(candles: list[Candle], ctx: Context, min_score: int = 3, start: int = 930,
               end: int = 1510) -> list[int]:
    """'FVG Reference Retest - Scored': a bearish fair value gap (high below the low two candles back) scores 1-5
    (gap >= 0.25 ATR14, middle candle body >= 0.6 ATR14, close < EMA21, Supertrend down); with score >= 3, the first
    red candle that trades up into the gap and closes below its top and below EMA21 gives -1. Bullish mirrored
    gives +1. Each gap is used once; zones reset every day. Both directions here (the script's default was PE
    only - choose sides in Settings)."""
    close = [c.close for c in candles]
    hi, lo = [c.high for c in candles], [c.low for c in candles]
    e21 = ind.ema(close, 21)
    atr = ind.atr(hi, lo, close, 14)
    _, st = ind.supertrend(hi, lo, close, 10, 3.0)
    bear = bull = None  # [top, bottom, score, used]
    day = None
    out: list[int] = []
    for i, c in enumerate(candles):
        d = c.start.astimezone(IST).date()
        if d != day:
            day, bear, bull = d, None, None
        if i >= 2:
            body = abs(candles[i - 1].close - candles[i - 1].open)
            if hi[i] < lo[i - 2]:
                gap = lo[i - 2] - hi[i]
                sc = 1 + (gap >= atr[i] * 0.25) + (body >= atr[i] * 0.60) + (c.close < e21[i]) + (st[i] == -1)
                bear = [lo[i - 2], hi[i], sc, False]
            if lo[i] > hi[i - 2]:
                gap = lo[i] - hi[i - 2]
                sc = 1 + (gap >= atr[i] * 0.25) + (body >= atr[i] * 0.60) + (c.close > e21[i]) + (st[i] == 1)
                bull = [lo[i], hi[i - 2], sc, False]
        sig = 0
        if start <= _hhmm(c) < end:
            if bear and not bear[3] and bear[2] >= min_score and c.high >= bear[1] and c.close < bear[0] \
                    and c.close < c.open and c.close < e21[i]:
                bear[3], sig = True, -1
            elif bull and not bull[3] and bull[2] >= min_score and c.low <= bull[0] and c.close > bull[1] \
                    and c.close > c.open and c.close > e21[i]:
                bull[3], sig = True, 1
        out.append(sig)
    return out


def daily_levels(candles: list[Candle], ctx: Context) -> list[int]:
    """Daily breakout levels (saved in Settings): +1 on the first 5-minute candle that closes above
    ce_above, -1 on the first that closes below pe_below, counting only candles whose close time falls inside
    the plan's [from, to] window. At most one CE and one PE per plan. Without saved levels it never fires
    (so it does nothing in backtests)."""
    plans = ctx.get("daily_levels") or []
    out = [0] * len(candles)
    if not plans:
        return out
    fired: set[tuple[int, str]] = set()
    for i, c in enumerate(candles):
        start = c.start.astimezone(IST)
        d = start.date().isoformat()
        close_hm = (start + timedelta(minutes=5)).strftime("%H:%M")
        for n, p in enumerate(plans):
            if p.get("date") != d or not (p.get("from", "09:20") <= close_hm <= p.get("to", "15:00")):
                continue
            ce, pe = p.get("ce_above"), p.get("pe_below")
            if ce is not None and c.close > ce and (n, "C") not in fired:
                fired.add((n, "C"))
                out[i] = 1
            elif pe is not None and c.close < pe and (n, "P") not in fired:
                fired.add((n, "P"))
                out[i] = -1
            if out[i]:
                break
    return out


def _blocks15(candles: list[Candle]) -> list[tuple[str, str, int, Candle]]:
    """Group 5-minute candles into complete 15-minute blocks from 09:15.
    Returns (day iso, block start HH:MM, index of the block's last 5m candle, block candle)."""
    out = []
    cur_key, group, last_i = None, [], -1
    def flush():
        if cur_key and len(group) == 3:
            o, h, lo, c = group[0].open, max(g.high for g in group), min(g.low for g in group), group[-1].close
            out.append((cur_key[0], cur_key[1], last_i, Candle(group[0].start, o, h, lo, c)))
    for i, c in enumerate(candles):
        t = c.start.astimezone(IST)
        mins = (t.hour * 60 + t.minute) - (9 * 60 + 15)
        b = 9 * 60 + 15 + (mins // 15) * 15
        key = (t.date().isoformat(), f"{b // 60:02d}:{b % 60:02d}")
        if key != cur_key:
            flush()
            cur_key, group = key, []
        group.append(c)
        last_i = i
    flush()
    return out


def vwap_pullback(candles: list[Candle], ctx: Context, trend_pct: float = 0.0032, gap_pct: float = 0.0040,
                  band: float = 0.0012, hw_long: float = 0.75, hw_short: float = 0.25,
                  use_hw: bool = True) -> list[int]:
    """'VWAP_PB' from the owner's notebook, on 15-minute blocks of NIFTY, at most one trade a day.

    Trend: by 09:45 NIFTY has moved >= 0.32% from its open (or gapped >= 0.40%). Then, on a block starting
    10:15-13:30: a pullback whose low reaches max(VWAP, EMA20) (+0.12%), closing green above VWAP, with >= 75%
    of the 8 heavyweights above their day open -> +1; mirrored -> -1. VWAP here is the day's average typical
    price (index candles have no volume; Kite keeps no intraday data for expired futures, and the notebook used
    the same average for most of its history). The Bank Nifty check of the notebook is left out (NIFTY only).
    Needs ctx["hw"] (heavyweight breadth); without it the strategy never fires. The signal is on the last
    5-minute candle of the block, so the entry is at the next candle's open."""
    out = [0] * len(candles)
    hw = ctx.get("hw") or {}
    prev = ctx.get("prev_day") or {}
    blocks = _blocks15(candles)
    if not blocks or (use_hw and not hw):
        return out
    e20 = ind.ema([b[3].close for b in blocks], 20)
    day = None
    for k, (d, hm, last_i, b) in enumerate(blocks):
        if d != day:
            day, day_open, done = d, b.open, False
            run_hi, run_lo, tp_sum, n = b.high, b.low, 0.0, 0
            pd_ = prev.get(date.fromisoformat(d))
            gap = (day_open - pd_.close) / pd_.close if pd_ and pd_.close else 0.0
        tp_sum += (b.high + b.low + b.close) / 3
        n += 1
        vwap = tp_sum / n
        if hm < "09:45":  # the 09:15 and 09:30 blocks build the opening trend
            run_hi, run_lo = max(run_hi, b.high), min(run_lo, b.low)
            continue
        if done or not ("10:15" <= hm <= "13:30"):
            continue
        r = hw.get(d, {}).get(hm) if use_hw else 0.5
        if r is None:
            continue
        if not use_hw:
            hw_long, hw_short = 0.0, 1.0
        up = (run_hi - day_open) / day_open >= trend_pct or gap >= gap_pct
        dn = (day_open - run_lo) / day_open >= trend_pct or gap <= -gap_pct
        e = e20[k]
        if e is None:
            continue
        if up and b.low <= max(vwap, e) * (1 + band) and b.close > b.open and b.close > vwap and r >= hw_long:
            out[last_i], done = 1, True
        elif dn and b.high >= min(vwap, e) * (1 - band) and b.close < b.open and b.close < vwap and r <= hw_short:
            out[last_i], done = -1, True
    return out


def noise_breakout(candles: list[Candle], ctx: Context, days: int = 14, mult: float = 1.0,
                   start: str = "09:45", every_30: bool = False) -> list[int]:
    """'Noise area' breakout after Zarattini, Aziz & Barbon, "Beat the Market" (2024).

    For each time of day, sigma = average absolute move from the day's open over the previous `days` sessions.
    Upper band = max(open, previous close) * (1 + mult*sigma); lower band = min(open, previous close) * (1 - mult*sigma)
    (the gap widens the band, as in the paper). +1 on the first close above the upper band and above the day's
    VWAP, -1 on the first close below the lower band and below VWAP; at most one signal per side per day,
    from `start` on. VWAP is the day's average typical price (index candles have no volume).
    With every_30 the check runs only on candles closing at :00 or :30, like the paper's half-hour checks."""
    out = [0] * len(candles)
    prev = ctx.get("prev_day") or {}
    days_seen: dict[date, list[int]] = {}
    for i, c in enumerate(candles):
        days_seen.setdefault(c.start.astimezone(IST).date(), []).append(i)
    order = sorted(days_seen)
    hist: list[dict[str, float]] = []  # per past day: close time -> abs move from open
    for d in order:
        idx = days_seen[d]
        day_open = float(candles[idx[0]].open)
        moves: dict[str, float] = {}
        ready = len(hist) >= days
        pd_ = prev.get(d)
        pc = float(pd_.close) if pd_ and pd_.close else day_open
        top, bot = max(day_open, pc), min(day_open, pc)
        tp_sum, n, fired = 0.0, 0, set()
        for i in idx:
            c = candles[i]
            close_t = (c.start.astimezone(IST) + timedelta(minutes=5)).strftime("%H:%M")
            cl = float(c.close)
            moves[close_t] = abs(cl / day_open - 1)
            tp_sum += (float(c.high) + float(c.low) + cl) / 3
            n += 1
            if not ready or close_t < start or (every_30 and close_t[3:] not in ("00", "30")):
                continue
            past = [h[close_t] for h in hist[-days:] if close_t in h]
            if len(past) < days // 2:
                continue
            sigma = mult * sum(past) / len(past)
            vwap = tp_sum / n
            if "C" not in fired and cl > top * (1 + sigma) and cl > vwap:
                out[i] = 1
                fired.add("C")
            elif "P" not in fired and cl < bot * (1 - sigma) and cl < vwap:
                out[i] = -1
                fired.add("P")
        hist.append(moves)
    return out


_SESSION_OPEN_MIN = 9 * 60 + 15
_FIVE = timedelta(minutes=5)


def htf_trend(candles: list[Candle], minutes: int, span: int = 20) -> list[int]:
    """For each 5m candle: +1/-1/0 = the higher-timeframe close above/below its EMA, from completed HTF bars only.

    HTF bars are built from the session open (09:15) in blocks of `minutes`; a bar counts once its last
    5-minute candle has closed, so the value at candle i never looks ahead."""
    alpha = 2.0 / (span + 1.0)
    ema_v = None
    count = 0
    cur = 0
    out: list[int] = []
    for c in candles:
        start = c.start.astimezone(IST)
        mins = (start.hour * 60 + start.minute + 5) - _SESSION_OPEN_MIN
        if mins % minutes == 0 or (start + _FIVE).time() >= time(15, 30):
            close = float(c.close)
            ema_v = close if ema_v is None else alpha * close + (1 - alpha) * ema_v
            count += 1
            if count >= span:
                cur = 1 if close > ema_v else (-1 if close < ema_v else 0)
        out.append(cur)
    return out


def with_htf(base: Callable[[list[Candle], Context], list[int]], minutes: int):
    """Wrap a strategy so it only fires when its fresh signal agrees with the higher-timeframe trend.

    The output is non-zero only on the candle where the base state changes to +1/-1 AND the HTF trend
    points the same way - exactly the entry rule the backtest uses with "higher timeframe" set, so a
    trend that turns later never triggers a late entry on an old signal."""
    def fn(candles: list[Candle], ctx: Context) -> list[int]:
        states = base(candles, ctx)
        trend = htf_trend(candles, minutes)
        out = [0] * len(states)
        for i in range(1, len(states)):
            s = states[i]
            if s != 0 and s != states[i - 1] and trend[i] == s:
                out[i] = s
        return out
    fn.__name__ = f"{base.__name__}_htf{minutes}"
    return fn


def with_entry_cutoff(base: Callable[[list[Candle], Context], list[int]], cutoff: str):
    """Wrap a strategy so it gives no entry on candles that close at or after `cutoff` (HH:MM, IST), the same
    as the backtest's entry_end. Exits are unaffected."""
    def fn(candles: list[Candle], ctx: Context) -> list[int]:
        states = base(candles, ctx)
        out = list(states)
        for i, c in enumerate(candles):
            if out[i] and (c.start.astimezone(IST) + timedelta(minutes=5)).strftime("%H:%M") >= cutoff:
                out[i] = 0
        return out
    fn.__name__ = f"{base.__name__}_until{cutoff.replace(':', '')}"
    return fn


@dataclass(frozen=True)
class StrategyDef:
    key: str
    title: str
    fn: Callable[[list[Candle], Context], list[int]]
    min_candles: int
    lookback_days: int = 7  # calendar days of 5m candles the live runner feeds this strategy
    paper_default: bool = True  # enabled in paper when first added; False = backtest first, enable in Settings
    needs: tuple = ()  # extra data the runner/backtest must put in ctx, e.g. ("hw",) for heavyweight breadth


STRATEGIES: dict[str, StrategyDef] = {
    "macd": StrategyDef("macd", "MACD histogram momentum (5m)", macd_momentum, 40),
    "bollinger": StrategyDef("bollinger", "Bollinger squeeze breakout (5m)", bollinger_squeeze, 85),
    "cpr": StrategyDef("cpr", "CPR + Camarilla + Fibonacci (5m)", cpr_camarilla_fib, 60),
    "go1_int": StrategyDef("go1_int", "GO_1: EMA9/21 cross + RSI + candle colour (5m, internal twin)", go1, 40),
    "st_int": StrategyDef("st_int", "Supertrend(10,3) flip (5m, internal twin)", supertrend_flip, 30),
    "orb_int": StrategyDef("orb_int", "Opening range breakout, first 15 min (5m, internal twin)", opening_range_breakout, 5),
    "cpr_pdh": StrategyDef("cpr_pdh", "Narrow CPR day + 15m close beyond previous day high/low (max 1 a day)",
                           narrow_cpr_breakout, 3),
    # trend-filtered variants (picked from backtests on 22 Dec 2026; run in paper next to the originals)
    "bollinger_htf15": StrategyDef("bollinger_htf15", "Bollinger squeeze breakout + 15m trend filter",
                                   with_htf(bollinger_squeeze, 15), 85, 20),
    "cpr_htf15": StrategyDef("cpr_htf15", "CPR + Camarilla + Fibonacci + 15m trend filter",
                             with_htf(cpr_camarilla_fib, 15), 60, 20),
    "go1_htf15": StrategyDef("go1_htf15", "GO_1 EMA9/21 cross + RSI + 15m trend filter", with_htf(go1, 15), 40, 20),
    "st_htf60": StrategyDef("st_htf60", "Supertrend(10,3) flip + 60m trend filter",
                            with_htf(supertrend_flip, 60), 30, 20),
    # ported from TradingView scripts (22 Dec 2026); added switched off until a backtest earns them a paper run
    "bbkc_sqz": StrategyDef("bbkc_sqz", "BB-KC squeeze fire + EMA21 + Supertrend (TradingView port)",
                            bb_kc_squeeze, 60, 7, False),
    "magicwave": StrategyDef("magicwave", "MagicWave: 10:40 candle breakout + EMA21 + Supertrend (TradingView port)",
                             magic_wave, 40, 7, False),
    "fvg": StrategyDef("fvg", "FVG retest, score >= 3 (TradingView port)", fvg_retest, 40, 7, False),
    # picked from 4 backtests (theta included, both halves profitable): cpr + 15m trend, no entries from 13:00
    "cpr_am": StrategyDef("cpr_am", "CPR + Camarilla + Fibonacci + 15m trend, entries before 13:00 only",
                          with_entry_cutoff(with_htf(cpr_camarilla_fib, 15), "13:00"), 60, 20),
    "vwap_pb": StrategyDef("vwap_pb", "VWAP pullback in a morning trend + 8-heavyweight breadth (15m, 1 a day)",
                           vwap_pullback, 40, 7, False, ("hw",)),
    "vwap_pb_nohw": StrategyDef("vwap_pb_nohw", "Same VWAP pullback without the heavyweight check (to compare)",
                                lambda c, ctx: vwap_pullback(c, ctx, use_hw=False), 40, 7, False),
    "noise_brk": StrategyDef("noise_brk", "Noise-area breakout + VWAP (Zarattini/Aziz/Barbon), 1 per side a day",
                             noise_breakout, 14 * 75, 25, False),
    "noise_brk30": StrategyDef("noise_brk30", "Noise-area breakout + VWAP, checked only at :00/:30 (as in the paper)",
                               lambda c, ctx: noise_breakout(c, ctx, every_30=True), 14 * 75, 25, False),
    "lvl_brk": StrategyDef("lvl_brk", "Daily breakout levels: CE above / PE below on a 5m close (set in Settings)",
                             daily_levels, 1, 7, True),
}


def entry_signal(states: list[int]) -> int:
    """+1/-1 when the latest state is new compared with the previous candle, else 0."""
    if len(states) < 2:
        return 0
    last, prev = states[-1], states[-2]
    return last if last != 0 and last != prev else 0
