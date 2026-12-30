"""Internal signal engine: indicators, the three strategies and the 5-minute runner."""

import math
from datetime import datetime, timedelta

import pytest

from app.clock import IST, FakeClock
from app.signals import indicators as ind
from app.signals.runner import SignalRunner, floor_5m
from app.signals.strategies import (
    STRATEGIES,
    Candle,
    DayHLC,
    bollinger_squeeze,
    cpr_camarilla_fib,
    entry_signal,
    macd_momentum,
)

from .conftest import Harness

DAY = datetime(2026, 12, 16, tzinfo=IST)  # Wednesday


def bars(closes, start=None, spread=2.0):
    start = start or DAY.replace(hour=9, minute=15)
    return [Candle(start + timedelta(minutes=5 * i), c, c + spread, c - spread, c) for i, c in enumerate(closes)]


# ---------------------------------------------------------------- indicators
def test_ema_matches_pandas_adjust_false():
    out = ind.ema([1.0, 2.0, 3.0], 2)
    assert out[0] == 1.0 and math.isclose(out[1], 5 / 3) and math.isclose(out[2], 23 / 9)


def test_rolling_std_is_sample_std_and_quantile_is_linear():
    assert ind.rolling_std([1, 2, 3, 4], 4)[-1] == pytest.approx(1.2909944, rel=1e-6)
    assert ind.rolling_std([1, 2, 3], 4) == [None, None, None]
    assert ind.quantile([1, 2, 3, 4], 0.25) == 1.75
    assert ind.rolling_quantile([1, 2, None, 4, 5], 2, 0.5) == [None, 1.5, None, None, 4.5]


def test_macd_and_bollinger_shapes():
    close = [100 + i for i in range(40)]
    line, sig, hist = ind.macd(close)
    assert len(hist) == 40 and hist[-1] > 0 and line[-1] > sig[-1]
    mid, up, lo, width = ind.bollinger(close)
    assert mid[18] is None and mid[19] == pytest.approx(109.5) and up[-1] > mid[-1] > lo[-1] and width[-1] > 0


def test_cpr_and_camarilla_levels():
    lv = ind.cpr_camarilla(24100, 23900, 24050)
    assert lv["pivot"] == pytest.approx(24016.6667, rel=1e-6)
    assert lv["cpr_bc"] == pytest.approx(24000) and lv["cpr_tc"] == pytest.approx(24033.3333, rel=1e-6)
    assert lv["cam_h3"] == pytest.approx(24105) and lv["cam_l3"] == pytest.approx(23995)


# ---------------------------------------------------------------- strategies
def test_entry_only_when_state_changes():
    assert entry_signal([0, 1]) == 1
    assert entry_signal([1, 1]) == 0
    assert entry_signal([1, -1]) == -1
    assert entry_signal([-1, 0]) == 0
    assert entry_signal([1]) == 0


def test_macd_momentum_turns_bullish_then_bearish():
    up = [24000 + 3 * i for i in range(30)] + [24090 + 8 * i for i in range(10)]
    states = macd_momentum(bars(up), {})
    assert states[-1] == 1
    down = up + [up[-1] - 15 * i for i in range(1, 12)]
    assert macd_momentum(bars(down), {})[-1] == -1


def test_bollinger_squeeze_breakouts():
    noisy = [24000 + (6 if i % 2 else -6) for i in range(60)]
    quiet = [24000 + (0.5 if i % 2 else -0.5) for i in range(30)]
    up = bollinger_squeeze(bars(noisy + quiet + [24030]), {})
    assert up[-1] == 1 and entry_signal(up) == 1
    down = bollinger_squeeze(bars(noisy + quiet + [23970]), {})
    assert down[-1] == -1
    no_squeeze = bollinger_squeeze(bars(noisy + [24030]), {})
    assert no_squeeze[-1] == 0  # breakout without a prior squeeze is ignored


def test_cpr_camarilla_fib_long_and_short():
    prev = {DAY.date(): DayHLC(24100, 23900, 24000)}  # P=BC=TC=24000, H3=24055, L3=23945
    base = [24000 + (3 if i % 2 else -3) for i in range(60)]
    long_ = cpr_camarilla_fib(bars(base + [24070]), {"prev_day": prev})
    assert long_[-1] == 1
    short = cpr_camarilla_fib(bars(base + [23930]), {"prev_day": prev})
    assert short[-1] == -1
    inside = cpr_camarilla_fib(bars(base + [23999]), {"prev_day": prev})  # between the levels
    assert inside[-1] == 0
    golden = cpr_camarilla_fib(bars(base + [24001]), {"prev_day": prev})  # above TC, in Fib zone, EMA9>EMA21
    assert golden[-1] == 1
    no_prev = cpr_camarilla_fib(bars(base + [24070]), {"prev_day": {}})
    assert no_prev[-1] == 0


def test_registry_has_all_internal_strategies():
    assert set(STRATEGIES) == {"macd", "bollinger", "cpr", "go1_int", "st_int", "orb_int", "cpr_pdh",
                               "bollinger_htf15", "cpr_htf15", "go1_htf15", "st_htf60",
                               "bbkc_sqz", "magicwave", "fvg", "lvl_brk", "cpr_am", "vwap_pb", "vwap_pb_nohw", "noise_brk", "noise_brk30"}
    assert not any(STRATEGIES[k].paper_default for k in ("bbkc_sqz", "magicwave", "fvg"))


def _day(rows):
    """rows of (open, high, low, close) from 09:15 on DAY."""
    t0 = DAY.replace(hour=9, minute=15)
    return [Candle(t0 + timedelta(minutes=5 * i), o, h, lo, c) for i, (o, h, lo, c) in enumerate(rows)]


def test_bbkc_squeeze_fires_up_after_quiet_market():
    from app.signals.strategies import bb_kc_squeeze
    rows = [(24000, 24001.5, 23998.5, 24000 + (0.5 if i % 2 else -0.5)) for i in range(70)]
    rows.append((24000, 24042, 23999, 24040))  # 15:05 candle: inside the 09:30-15:10 window
    out = bb_kc_squeeze(_day(rows), {})
    assert out[-1] == 1 and set(out[:-1]) == {0}


def test_magic_wave_breaks_the_1040_candle_with_trend():
    from app.signals.strategies import magic_wave
    rows = []
    px = 24000.0
    for _ in range(60):
        o, px = px, px + 40
        rows.append((o, px + 1, o - 1, px))
    out = magic_wave(_day(rows), {})
    tc = 17  # 09:15 + 17 x 5 min = 10:40
    assert set(out[: tc + 1]) == {0} and out[tc + 1] == 1
    flat = [(24000, 24010, 23999, 24000)] * 60  # 10:40 range ok but no breakout
    assert set(magic_wave(_day(flat), {})) == {0}
    tiny = [(o, h, lo, c) if i != tc else (c, c + 1, c - 1, c) for i, (o, h, lo, c) in enumerate(rows)]
    assert set(magic_wave(_day(tiny), {})) == {0}  # time candle range below 0.12%: no trades that day


def test_fvg_bearish_gap_gives_pe_only_inside_session():
    from app.signals.strategies import fvg_retest
    rows = []
    px = 24000.0
    for _ in range(40):  # red candles stepping down 30 points: each leaves a bearish gap
        c = px - 30
        rows.append((c + 10, c + 11, c - 1, c))
        px = c
    out = fvg_retest(_day(rows), {})
    assert -1 in out and 1 not in out
    assert set(out[:3]) == {0}  # before 09:30 nothing



def test_htf_variant_fires_only_on_fresh_signal_with_trend():
    from app.signals.strategies import with_htf
    base_states = [0, 1, 1, 1, 0, -1, -1, 1]
    trend = [0, -1, 1, 1, 1, 1, -1, 1]
    import app.signals.strategies as S
    orig = S.htf_trend
    S.htf_trend = lambda cs, m: trend
    try:
        fn = with_htf(lambda cs, ctx: base_states, 15)
        out = fn([None] * len(base_states), {})
    finally:
        S.htf_trend = orig
    # i=1: +1 against a falling trend -> no; i=2: trend turns up but the signal is old -> no (no late entry)
    # i=5: -1 with trend +1 -> no; i=7: fresh +1 with trend +1 -> yes
    assert out == [0, 0, 0, 0, 0, 0, 0, 1]
    assert [entry_signal(out[: i + 1]) for i in range(len(out))] == out


# ---------------------------------------------------------------- runner
class FakeSource:
    def __init__(self, five_min, daily):
        self.five_min, self.daily, self.calls = five_min, daily, []

    def fetch(self, token, start, end, interval):
        self.calls.append((token, interval))
        return list(self.daily if interval == "day" else self.five_min)


def runner_setup(tmp_path, closes, now, indicators=None, **kw):
    h = Harness(tmp_path, **kw)
    h.clock.set(now)
    h.db.set_setting("indicators", indicators or [
        {"name": "macd", "internal": "macd", "enabled": True, "sides": ["C", "P"]}])
    # candles end with the one that closed at floor(now); include one still-forming candle
    last_start = floor_5m(now) - timedelta(minutes=5)
    first = last_start - timedelta(minutes=5 * (len(closes) - 1))
    five = bars(closes, start=first) + [Candle(floor_5m(now), 1, 1, 1, 1)]
    daily = [Candle(DAY - timedelta(days=1), 24000, 24100, 23900, 24000)]
    src = FakeSource(five, daily)
    r = SignalRunner(h.db, h.clock, src, wake=h.engine.wake, retry_seconds=0)
    return h, r, src


RISING = [24000.0] * 40 + [24040.0]  # MACD state flips to +1 on the last closed candle
NOW = DAY.replace(hour=10, minute=0, second=6)


def test_runner_queues_internal_alert_once(tmp_path, run):
    async def go():
        h, r, _ = runner_setup(tmp_path, RISING, NOW)
        ids = await r.run_once()
        assert len(ids) == 1
        ev = h.db.one("SELECT * FROM events WHERE id=?", (ids[0],))
        assert (ev["source"], ev["indicator"], ev["side"], ev["status"]) == ("internal", "macd", "C", "QUEUED")
        assert ev["signal_time_raw"] == "10:00" and ev["stocks"] == "NIFTY"
        assert await r.run_once() == []  # same candle again: no duplicate
        assert r.status()["last_candle"].endswith("09:55") and r.status()["last_error"] is None
    run(go())


def test_runner_vix_floor_blocks_auto_strategies(tmp_path, run):
    async def go():
        for vix, floor, expect in ((12.6, 13, 0), (13.4, 13, 1), (12.6, 0, 1)):
            h, r, src = runner_setup(tmp_path / f"{vix}-{floor}", RISING, NOW)
            orig = src.fetch
            src.fetch = lambda tok, a, b, iv, orig=orig, vix=vix: (
                [Candle(DAY.replace(hour=9, minute=15), vix, vix, vix, vix)] if tok == SignalRunner.VIX_TOKEN
                else orig(tok, a, b, iv))
            h.db.set_setting("min_vix", floor)
            assert len(await r.run_once()) == expect, (vix, floor)
    run(go())


def test_runner_alert_flows_into_paper_position(tmp_path, run):
    async def go():
        h, r, _ = runner_setup(tmp_path, RISING, NOW)
        await r.run_once()
        await h.spot()
        await h.engine.process_queue()
        await h.engine.idle()
        p = h.pos()
        assert p and p["indicator"] == "macd" and p["source"] == "internal" and p["option_type"] == "CE"
    run(go())


def test_runner_skips_disabled_side_and_stale_candles(tmp_path, run):
    async def go():
        h, r, _ = runner_setup(tmp_path, RISING, NOW, indicators=[
            {"name": "macd", "internal": "macd", "enabled": False, "sides": ["C", "P"]}])
        assert await r.run_once() == []
        h.db.set_setting("indicators", [{"name": "macd", "internal": "macd", "enabled": True, "sides": ["P"]}])
        assert await r.run_once() == []  # CE signal but only PE assigned
        h.db.set_setting("indicators", [{"name": "macd", "internal": "macd", "enabled": True, "sides": ["C"]}])
        r.source.five_min = r.source.five_min[:-1]  # Kite has not published newer candles
        h.clock.advance(300)  # 10:05:06: the 10:00 candle is expected but missing
        assert await r.run_once() == []
        assert "not available" in r.status()["last_error"]
    run(go())


def test_runner_needs_enough_candles(tmp_path, run):
    async def go():
        h, r, _ = runner_setup(tmp_path, RISING[-20:], NOW)
        assert await r.run_once() == []
        assert "needs" in r.status()["last_error"]
    run(go())


def test_runner_idle_outside_session_and_weekends(tmp_path, run):
    async def go():
        h, r, src = runner_setup(tmp_path, RISING, DAY.replace(hour=9, minute=16))
        assert await r.run_once() == [] and src.calls == []  # first candle not closed yet
        h.clock.set(datetime(2026, 12, 19, 11, 0, 6, tzinfo=IST))  # Saturday
        assert await r.run_once() == [] and src.calls == []
    run(go())


def test_runner_gives_each_strategy_its_own_candle_window(tmp_path, run):
    async def go():
        seen = {}
        import app.signals.runner as R
        from app.signals.strategies import StrategyDef
        short = StrategyDef("short", "t", lambda cs, ctx: seen.setdefault("short", cs) and [0] * len(cs), 0, 7)
        long_ = StrategyDef("long", "t", lambda cs, ctx: seen.setdefault("long", cs) and [0] * len(cs), 0, 20)
        R.STRATEGIES["short"], R.STRATEGIES["long"] = short, long_
        try:
            closes = [24000.0] * (288 * 12)  # 12 days of back-to-back 5m candles
            h, r, _ = runner_setup(tmp_path, closes, NOW, indicators=[
                {"name": "short", "internal": "short", "enabled": True, "sides": ["C", "P"]},
                {"name": "long", "internal": "long", "enabled": True, "sides": ["C", "P"]}])
            await r.run_once()
        finally:
            del R.STRATEGIES["short"], R.STRATEGIES["long"]
        assert min(c.start for c in seen["short"]) >= NOW - timedelta(days=7)
        assert len(seen["long"]) > len(seen["short"]) and seen["long"][-1] == seen["short"][-1]
    run(go())


def test_runner_uses_previous_day_for_cpr(tmp_path, run):
    async def go():
        base = [24000 + (3 if i % 2 else -3) for i in range(60)]
        h, r, _ = runner_setup(tmp_path, base + [24070], NOW, indicators=[
            {"name": "cpr", "internal": "cpr", "enabled": True, "sides": ["C", "P"]}])
        ids = await r.run_once()
        assert len(ids) == 1
        assert h.db.one("SELECT side FROM events WHERE id=?", (ids[0],))["side"] == "C"
    run(go())


def test_runner_without_source_is_off(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        r = SignalRunner(h.db, FakeClock(NOW), None)
        assert await r.run_once() == [] and r.status()["enabled"] is False
    run(go())


def _prev_days(today_hlc):
    """Five ordinary days (CPR width ~0.28%) before DAY, then DAY's previous-session values."""
    from datetime import timedelta as td
    wide = DayHLC(24100, 23900, 24080)  # |2C-H-L|/3 = 53 points
    prev = {(DAY - td(days=k)).date(): wide for k in range(1, 6)}
    prev[DAY.date()] = today_hlc
    return prev


def test_narrow_cpr_breakout_fires_once_on_a_narrow_day():
    from app.signals.strategies import narrow_cpr_breakout
    prev = _prev_days(DayHLC(24100, 23900, 24002))  # CPR width ~1 point: narrow
    closes = [24000, 24050, 24090, 24095, 24120, 24130, 24060, 23850, 23800]
    s = narrow_cpr_breakout(bars(closes), {"prev_day": prev})
    # 15-minute bars close on candles 2 (09:30), 5 (09:45), 8 (10:00); 24130 > PDH 24100 at 09:45
    assert s[:5] == [0, 0, 0, 0, 0] and s[5] == 1
    assert s[6:] == [1, 1, 1]  # sticky: the drop below PDL later gives no second entry
    assert entry_signal(s[:6]) == 1 and entry_signal(s) == 0


def test_narrow_cpr_breakout_ignores_normal_days_and_mid_bar_closes():
    from app.signals.strategies import narrow_cpr_breakout
    wide_today = _prev_days(DayHLC(24100, 23900, 24080))
    closes = [24000, 24050, 24130, 24140, 24150, 24160]
    assert set(narrow_cpr_breakout(bars(closes), {"prev_day": wide_today})) == {0}
    narrow = _prev_days(DayHLC(24100, 23900, 24002))
    closes = [24000, 24150, 24050, 24060, 24070, 24080]  # above PDH only inside the first 15-min bar
    assert set(narrow_cpr_breakout(bars(closes), {"prev_day": narrow})) == {0}
