"""Heavyweight breadth for NIFTY: how many of its 8 largest stocks are above their own day open, per 15 minutes.

Used by the VWAP pullback strategy as a "is the move broad?" check. Instrument tokens are NSE equity tokens
(verified on Kite, Dec 2026); they do not change for listed equities."""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta

from ..clock import IST
from .strategies import Candle

log = logging.getLogger("nifty.breadth")

HEAVYWEIGHTS: dict[str, int] = {
    "HDFCBANK": 341249,
    "RELIANCE": 738561,
    "ICICIBANK": 1270529,
    "INFY": 408065,
    "BHARTIARTL": 2714625,
    "ITC": 424961,
    "LT": 2939649,
    "TCS": 2953217,
}

Breadth = dict[str, dict[str, float]]  # {"2026-12-23": {"10:15": 0.75, ...}} keyed by 15-minute block start


def block_start(c: Candle) -> str:
    t = c.start.astimezone(IST)
    mins = (t.hour * 60 + t.minute) - (9 * 60 + 15)
    b = 9 * 60 + 15 + (mins // 15) * 15
    return f"{b // 60:02d}:{b % 60:02d}"


def breadth_map(stock_candles: dict[str, list[Candle]]) -> Breadth:
    """Fraction of stocks whose last price in each 15-minute block is above that stock's day open.
    Accepts 5- or 15-minute candles; a block counts a stock only if the stock traded in it."""
    green: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    total: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for _, cs in stock_candles.items():
        by_day: dict[str, list[Candle]] = defaultdict(list)
        for c in sorted(cs, key=lambda c: c.start):
            by_day[c.start.astimezone(IST).date().isoformat()].append(c)
        for d, day in by_day.items():
            day_open = day[0].open
            last_in_block: dict[str, float] = {}
            for c in day:
                last_in_block[block_start(c)] = c.close
            for blk, close in last_in_block.items():
                total[d][blk] += 1
                if close > day_open:
                    green[d][blk] += 1
    return {d: {blk: green[d][blk] / n for blk, n in blocks.items() if n} for d, blocks in total.items()}


def fetch_breadth(source, start: datetime, end: datetime) -> Breadth:
    """15-minute candles of the heavyweights from Kite, in chunks of 90 days. Missing stocks are skipped."""
    stock: dict[str, list[Candle]] = {}
    for sym, tok in HEAVYWEIGHTS.items():
        got: list[Candle] = []
        cur = start
        try:
            while cur < end:
                nxt = min(cur + timedelta(days=90), end)
                got.extend(source.fetch(tok, cur, nxt, "15minute"))
                cur = nxt
        except Exception as exc:  # noqa: BLE001
            log.warning("breadth: %s candles failed: %s", sym, type(exc).__name__)
            continue
        stock[sym] = [c for c in got if c.start + timedelta(minutes=15) <= end]
    return breadth_map(stock)
