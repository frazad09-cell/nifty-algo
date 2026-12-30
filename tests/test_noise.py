from datetime import datetime, timedelta

from app.backtest import DayHLC
from app.clock import IST
from app.signals.strategies import STRATEGIES, Candle, noise_breakout


def day(d, closes, spread=2.0):
    start = datetime(2026, 12, 1, 9, 15, tzinfo=IST) + timedelta(days=d)
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(Candle(start + timedelta(minutes=5 * i), prev, max(prev, c) + spread, min(prev, c) - spread, c))
        prev = c
    return out


def quiet(d):  # +-0.1% wiggle around 24000
    return day(d, [24000 + (24 if i % 2 else -24) for i in range(75)])


def test_breakout_after_enough_history():
    cs = []
    for d in range(14):
        cs += quiet(d)
    trend = day(14, [24000 + 8 * i for i in range(75)])  # steady rally: leaves the noise area
    cs += trend
    st = noise_breakout(cs, {})
    hit = [i for i, v in enumerate(st) if v]
    assert hit and all(st[i] == 1 for i in hit) and len(hit) == 1
    t = cs[hit[0]].start.astimezone(IST) + timedelta(minutes=5)
    assert t.strftime("%H:%M") >= "09:45" and t.date() == trend[0].start.date()
    st30 = noise_breakout(cs, {}, every_30=True)
    j = st30.index(1)
    assert (cs[j].start.astimezone(IST) + timedelta(minutes=5)).minute in (0, 30) and j >= hit[0]


def test_no_signal_without_history_or_inside_noise():
    cs = []
    for d in range(10):
        cs += quiet(d)
    cs += day(10, [24000 + 8 * i for i in range(75)])
    assert not any(noise_breakout(cs, {}))  # only 10 days of history
    cs = []
    for d in range(16):
        cs += quiet(d)
    assert not any(noise_breakout(cs, {}))


def test_gap_down_day_needs_to_clear_previous_close_for_ce():
    cs = []
    for d in range(14):
        cs += quiet(d)
    gap_day = day(14, [23700 + 4 * i for i in range(75)])  # gap down, then grinds up to ~23,996
    cs += gap_day
    d14 = gap_day[0].start.astimezone(IST).date()
    assert 1 in noise_breakout(cs, {})  # without the previous close the rally leaves the band
    assert 1 not in noise_breakout(cs, {"prev_day": {d14: DayHLC(24050, 23950, 24000)}})  # never clears 24,000+


def test_registered_paper_off():
    sd = STRATEGIES["noise_brk"]
    assert sd.paper_default is False and sd.lookback_days >= 21
