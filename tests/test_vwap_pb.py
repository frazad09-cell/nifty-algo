from datetime import datetime, timedelta

from app.backtest import DayHLC
from app.clock import IST
from app.signals.breadth import breadth_map
from app.signals.strategies import STRATEGIES, Candle, vwap_pullback

DAY = datetime(2026, 12, 23, 9, 15, tzinfo=IST)


def day_bars(closes, start=DAY, spread=4.0):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(Candle(start + timedelta(minutes=5 * i), o, max(o, c) + spread, min(o, c) - spread, c))
        prev = c
    return out


def uptrend_with_pullback():
    """Morning rally (09:15-09:45 +0.5%), drifts up, then a 15m block that dips to VWAP/EMA and closes green."""
    closes = [24000 + 20 * i for i in range(9)]       # 09:15-09:55: up to 24160
    closes += [24160 + 5 * i for i in range(1, 25)]    # 10:00-11:55: slow drift up
    last = closes[-1]
    closes += [last - 60, last - 70, last + 10]        # 12:00 block: dips, closes green above its open
    closes += [last] * 6
    return day_bars(closes)


def hw_all(value):
    return {DAY.date().isoformat(): {f"{h:02d}:{m:02d}": value for h in range(9, 16) for m in (0, 15, 30, 45)}}


def test_needs_heavyweights_and_fires_once():
    cs = uptrend_with_pullback()
    ctx = {"prev_day": {DAY.date(): DayHLC(24000, 23900, 23980)}}
    assert not any(vwap_pullback(cs, ctx))                 # no breadth -> never fires
    weak = vwap_pullback(cs, {**ctx, "hw": hw_all(0.5)})
    assert not any(weak)                                    # breadth too weak
    st = vwap_pullback(cs, {**ctx, "hw": hw_all(1.0)})
    assert st.count(1) == 1 and -1 not in st
    i = st.index(1)
    assert cs[i].start.astimezone(IST).minute % 15 == 10   # last 5m candle of a 15m block


def test_no_trend_no_signal():
    flat = day_bars([24000 + (i % 2) for i in range(60)])
    ctx = {"prev_day": {DAY.date(): DayHLC(24010, 23990, 24000)}, "hw": hw_all(1.0)}
    assert not any(vwap_pullback(flat, ctx))


def test_breadth_map_counts_stocks_above_open():
    a = day_bars([100, 101, 102, 103, 104, 105])   # green all day
    b = day_bars([100, 99, 98, 101, 102, 103])     # red in first block, green in second
    m = breadth_map({"A": a, "B": b})[DAY.date().isoformat()]
    assert m["09:15"] == 0.5 and m["09:30"] == 1.0


def test_registered_paper_off():
    sd = STRATEGIES["vwap_pb"]
    assert sd.paper_default is False and "hw" in sd.needs


def test_without_heavyweights_variant_ignores_breadth():
    cs = uptrend_with_pullback()
    ctx = {"prev_day": {DAY.date(): DayHLC(24000, 23900, 23980)}}
    assert STRATEGIES["vwap_pb_nohw"].fn(cs, ctx).count(1) == 1
