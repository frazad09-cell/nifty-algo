"""Backtest engine and the internal twins of the Chartink strategies."""

import time
from datetime import datetime, timedelta
from decimal import Decimal as D

from fastapi.testclient import TestClient

from app import backtest as bt
from app.clock import IST, FakeClock
from app.instruments import DemoInstrumentSource
from app.main import create_app
from app.market_data import ManualFeed
from app.signals import indicators as ind
from app.signals.strategies import (
    STRATEGIES,
    Candle,
    DayHLC,
    StrategyDef,
    go1,
    opening_range_breakout,
    supertrend_flip,
)

from .conftest import START, make_settings
from .test_web import login

DAY = datetime(2026, 12, 16, 9, 15, tzinfo=IST)


def c(i, o, h, lo, cl, day=DAY):
    return Candle(day + timedelta(minutes=5 * i), o, h, lo, cl)


def flat(n, px=24000.0, day=DAY, offset=0):
    return [c(offset + i, px, px + 1, px - 1, px, day) for i in range(n)]


# ---------------------------------------------------------------- indicators / twins
def test_rsi_and_supertrend_directions():
    up = [100 + i for i in range(30)]
    assert ind.rsi(up)[-1] == 100.0
    down = [130 - i for i in range(30)]
    assert ind.rsi(down)[-1] < 1
    hi = [x + 1 for x in up + down]
    lo = [x - 1 for x in up + down]
    _, d = ind.supertrend(hi, lo, up + down)
    assert d[25] == 1 and d[-1] == -1


def test_supertrend_flip_signals_once_per_flip():
    closes = [24000 + 10 * i for i in range(30)] + [24290 - 25 * i for i in range(20)]
    candles = [c(i, x, x + 5, x - 5, x) for i, x in enumerate(closes)]
    states = supertrend_flip(candles, {})
    assert states.count(-1) == 1 and all(s in (0, 1, -1) for s in states)


def test_go1_needs_cross_rsi_and_green_candle():
    closes = [24100 - 3 * i for i in range(30)] + [24010 + 12 * i for i in range(12)]
    candles = [c(i, x - 2, x + 3, x - 4, x) for i, x in enumerate(closes)]  # green candles
    s = go1(candles, {})
    assert 1 in s and -1 not in s
    red = [c(i, x + 2, x + 4, x - 3, x) for i, x in enumerate(closes)]  # same closes, red candles
    assert 1 not in go1(red, {})


def test_opening_range_breakout_after_0930_only():
    candles = [c(0, 24000, 24010, 23990, 24005), c(1, 24005, 24008, 23995, 24000),
               c(2, 24000, 24009, 23992, 24002),  # range 23990-24010
               c(3, 24002, 24009, 24000, 24005), c(4, 24005, 24020, 24004, 24015),  # 09:35 close above
               c(5, 24015, 24016, 23980, 23985)]  # 09:40 close below low
    s = opening_range_breakout(candles, {})
    assert s == [0, 0, 0, 0, 1, -1]


# ---------------------------------------------------------------- simulator
def with_states(monkeypatch, states):
    monkeypatch.setitem(STRATEGIES, "t", StrategyDef("t", "test", lambda cs, ctx: list(states), 0))


P = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65)


def run_t(monkeypatch, candles, states, p=P):
    with_states(monkeypatch, states)
    return bt.simulate_strategy("t", candles, {}, p)


def base(extra):
    # candle 2 (closes 09:30) signals; entry at candle 3 open
    return flat(3) + extra


def test_target_exits_at_threshold(monkeypatch):
    candles = base([c(3, 24000, 24070, 23998, 24060)])
    t = run_t(monkeypatch, candles, [0, 0, 1, 1])
    assert len(t) == 1 and t[0]["reason"] == "TARGET" and t[0]["side"] == "CE"
    assert D(t[0]["exit_premium"]) == D("130.80") and D(t[0]["pnl"]) == D("2002.00")


def test_initial_stop(monkeypatch):
    t = run_t(monkeypatch, base([c(3, 24000, 24002, 23990, 23995)]), [0, 0, 1, 1])
    assert t[0]["reason"] == "STOP_LOSS" and D(t[0]["pnl"]) == D("-195.00")


def test_trailing_breakeven_and_gap(monkeypatch):
    candles = base([c(3, 24000, 24020, 23999, 24015), c(4, 24010, 24011, 23999, 24005)])
    t = run_t(monkeypatch, candles, [0, 0, 1, 1, 1])
    assert t[0]["reason"] == "TRAIL_STOP_0" and D(t[0]["pnl"]) == D("0")
    gap = base([c(3, 24000, 24004, 23999, 24003), c(4, 23980, 23985, 23975, 23980)])
    t = run_t(monkeypatch, gap, [0, 0, 1, 1, 1])
    assert t[0]["reason"] == "STOP_LOSS" and D(t[0]["exit_premium"]) == D("90.00")


def test_put_side_moves_opposite(monkeypatch):
    t = run_t(monkeypatch, base([c(3, 24000, 24002, 23930, 23940)]), [0, 0, -1, -1])
    assert t[0]["side"] == "PE" and t[0]["reason"] == "TARGET"


def test_square_off_and_entry_window(monkeypatch):
    day = flat(75)  # 09:15 ... 15:25
    states = [0] * 75
    states[70] = 1  # candle closing 15:05: outside the entry window
    assert run_t(monkeypatch, day, states) == []
    states = [0] * 75
    states[66] = 1  # closes 14:50 -> entry 14:50 open of candle 67, held flat until square-off
    t = run_t(monkeypatch, day, states)
    assert len(t) == 1 and t[0]["reason"] == "SQUARE_OFF" and t[0]["exit_time"].endswith("15:15")


def test_daily_trade_limit(monkeypatch):
    candles = [c(i, 24000, 24001, 23980, 24000) for i in range(20)]  # every entry candle hits the stop
    states = [0, 1, 0, 1, 0, 1, 0, 1, 0, 1] + [0] * 10
    p = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, max_trades_per_day=2)
    t = run_t(monkeypatch, candles, states, p)
    assert len(t) == 2


def test_summary_and_drawdown():
    trades = [{"strategy": "macd", "pnl": p, "reason": r, "entry_time": "2026-12-16 10:00"}
              for p, r in (("2000", "TARGET"), ("-300", "STOP_LOSS"), ("-200", "STOP_LOSS"), ("500", "TRAIL_STOP_500"))]
    s = bt.summarize("macd", trades, D("60"))
    assert (s["trades"], s["wins"], s["losses"], s["win_rate"]) == (4, 2, 2, "50%")
    assert (s["targets"], s["stops"]) == (1, 3)
    assert D(s["total_pnl"]) == D("2000") and D(s["max_drawdown"]) == D("500")
    assert D(s["costs"]) == D("240") and D(s["net_pnl"]) == D("1760")


def test_run_all_internal_strategies_on_synthetic_history():
    days = [DAY + timedelta(days=k) for k in range(0, 3)]
    candles = []
    for k, d in enumerate(days):
        px = 24000 + 40 * k
        for i in range(75):
            x = px + 30 * __import__("math").sin(i / 6)
            candles.append(Candle(d + timedelta(minutes=5 * i), x, x + 4, x - 4, x + (1 if i % 2 else -1)))
    daily = [Candle(DAY - timedelta(days=1), 23950, 24050, 23900, 24000)]
    out = bt.run(candles, daily, list(STRATEGIES), bt.Params())
    assert out["sessions"] == 3 and len(out["summary"]) == len(STRATEGIES)
    assert sum(r["trades"] for r in out["summary"]) == len(out["trades"])


# ---------------------------------------------------------------- web page
class FakeSource:
    def fetch(self, token, start, end, interval):
        if interval == "day":
            return [Candle(DAY - timedelta(days=1), 23950, 24050, 23900, 24000)]
        closes = [24000.0] * 40 + [24000 + 15 * i for i in range(1, 30)]
        return [Candle(DAY + timedelta(minutes=5 * i), x - 2, x + 3, x - 3, x) for i, x in enumerate(closes)]


def test_backtest_page_runs_job_and_exports_csv(tmp_path):
    app = create_app(make_settings(tmp_path), clock=FakeClock(START), feed=ManualFeed(),
                     instrument_source=DemoInstrumentSource(START.date()), start_engine=False,
                     candle_source=FakeSource())
    with TestClient(app) as client:
        csrf = login(client)
        assert "Run backtest" in client.get("/backtest").text
        r = client.post("/admin/backtest", data={"csrf": csrf, "days": "30", "premium": "120", "delta": "0.5",
                                                 "strategy": ["macd", "st_int", "go1_int"]}, follow_redirects=False)
        assert r.status_code == 303
        st = app.state.s
        for _ in range(100):
            if not st.backtest_job["running"]:
                break
            time.sleep(0.05)
        assert st.backtest_job["error"] is None
        result = st.db.get_setting("backtest_last")
        assert [s["strategy"] for s in result["summary"]] == ["macd", "st_int", "go1_int"]
        page = client.get("/backtest").text
        assert "Results" in page and "st_int" in page
        csv = client.get("/backtest.csv")
        assert csv.status_code == 200 and csv.text.startswith("strategy,side,entry_time")
        bad = client.post("/admin/backtest", data={"csrf": csrf, "days": "7", "strategy": ["macd"]},
                          follow_redirects=False)
        from urllib.parse import unquote

        assert "Not started" in unquote(bad.headers["location"])

        r = client.post("/admin/backtest", data={"csrf": csrf, "days": "30", "mode": "compare", "stop_pct": "10",
                                                 "entry_from": "09:30", "entry_to": "14:30", "max_trades": "3",
                                                 "skip_tue": "1", "theta": "2", "strategy": ["st_int"]},
                        follow_redirects=False)
        assert "Compare" in unquote(r.headers["location"])
        for _ in range(200):
            if not st.backtest_job["running"]:
                break
            time.sleep(0.05)
        assert st.backtest_job["error"] is None
        cmp_ = st.db.get_setting("backtest_compare")
        assert cmp_["theta"] == "2" and cmp_["entry_from"] == "09:30" and cmp_["skip_tue"] and cmp_["rows"][0]["strategy"] == "st_int"
        assert st.db.get_setting("backtest_last")["summary"][0]["strategy"] == "macd"  # single result kept
        page = client.get("/backtest").text
        assert "Compare settings" in page and "Earlier half" in page
        c2 = client.get("/backtest_compare.csv")
        assert c2.status_code == 200 and c2.text.startswith("strategy,setting,trades")
        bad2 = client.post("/admin/backtest", data={"csrf": csrf, "days": "30", "entry_from": "14:00",
                                                    "entry_to": "10:00", "strategy": ["macd"]}, follow_redirects=False)
        assert "entry window" in unquote(bad2.headers["location"])


def test_backtest_unavailable_without_kite(tmp_path):
    app = create_app(make_settings(tmp_path), clock=FakeClock(START), feed=ManualFeed(),
                     instrument_source=DemoInstrumentSource(START.date()), start_engine=False)
    with TestClient(app) as client:
        csrf = login(client)
        r = client.post("/admin/backtest", data={"csrf": csrf, "days": "30", "strategy": ["macd"]},
                        follow_redirects=False)
        assert "needs" in r.headers["location"].lower()


def test_cooldown_after_a_loss_skips_signals(monkeypatch):
    candles = [c(i, 24000, 24001, 23980, 24000) for i in range(20)]  # every entry candle hits the stop
    states = [0, 1, 0, 1, 0, 1, 0, 1, 0, 1] + [0] * 10
    free = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, max_trades_per_day=10)
    assert len(run_t(monkeypatch, candles, states, free)) == 5
    cool = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, max_trades_per_day=10,
                     cooldown_after_loss_min=15)
    t = run_t(monkeypatch, candles, states, cool)
    # stop inside 09:25-09:30 -> blocked until 09:45; next allowed signal closes 09:45, and so on
    assert [x["entry_time"][-5:] for x in t] == ["09:25", "09:45", "10:05"]


def test_wider_initial_stop_survives_small_moves(monkeypatch):
    candles = base([c(3, 24000, 24002, 23990, 23995), c(4, 23995, 24070, 23994, 24060)])
    tight = run_t(monkeypatch, candles, [0, 0, 1, 1, 1])
    assert tight[0]["reason"] == "STOP_LOSS"  # 3% of 100 = 3 premium = 6 index points
    wide = run_t(monkeypatch, candles, [0, 0, 1, 1, 1],
                 bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, initial_stop_pct=D("10")))
    assert wide[0]["reason"] == "TARGET"


def test_adx_is_high_in_a_trend_and_low_in_chop():
    trend = [24000 + 10 * i for i in range(80)]
    a = ind.adx([x + 5 for x in trend], [x - 5 for x in trend], trend)
    assert a[27] is None and a[-1] > 50
    chop = [24000 + (10 if i % 2 else -10) for i in range(80)]
    b = ind.adx([x + 5 for x in chop], [x - 5 for x in chop], chop)
    assert b[-1] < 20


def test_adx_filter_skips_sideways_entries(monkeypatch):
    chop = [c(i, 24000, 24010, 23990, 24000 + (5 if i % 2 else -5)) for i in range(60)]
    states = [0] * 59 + [1]
    states[40] = 1
    states[41] = 0
    t = run_t(monkeypatch, chop, states[:60])
    assert len(t) >= 1
    p = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, adx_min=25)
    assert run_t(monkeypatch, chop, states[:60], p) == []


def test_htf_trend_uses_completed_bars_only():
    up = [c(i, 24000 + i, 24001 + i, 23999 + i, 24000 + i) for i in range(75)]  # one session, rising
    h = bt.htf_trend(up, 15, span=3)
    # 15-minute bars close after candles 2, 5, 8 (09:30, 09:45, 10:00); the trend needs 3 of them
    assert h[7] == 0 and h[8] == 1 and h[-1] == 1


def test_htf_filter_blocks_counter_trend(monkeypatch):
    up = [c(i, 24000 + 2 * i, 24001 + 2 * i, 23999 + 2 * i, 24000 + 2 * i) for i in range(75)]
    states = [0] * 75
    states[66] = -1  # a PE signal late in a rising day
    assert len(run_t(monkeypatch, up, states)) == 1
    p = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, htf_minutes=15)
    assert run_t(monkeypatch, up, states, p) == []
    states[66] = 1  # a CE signal agrees with the trend
    assert len(run_t(monkeypatch, up, states, p)) == 1


def test_atr_stop_sets_the_initial_stop_from_volatility(monkeypatch):
    candles = [c(i, 24000, 24020, 23980, 24000) for i in range(30)] + [c(30, 24000, 24001, 23999, 24000)]
    states = [0] * 31
    states[28] = 1
    p = bt.Params(premium=D("100"), delta=D("0.5"), lot_size=65, atr_stop_mult=1)
    t = run_t(monkeypatch, candles, states, p)
    # ATR ~40 points x 1 x delta 0.5 = 20 premium points = 20% of 100
    assert t and D("15") <= D(t[0]["stop_pct"]) <= D("25")


def test_live_htf_variant_matches_backtest_htf_filter():
    """bollinger_htf15 in paper must take exactly the trades the backtest shows for bollinger + HTF 15."""
    import random
    from datetime import datetime, timedelta

    from app.clock import IST
    rnd = random.Random(7)
    candles, px = [], 24000.0
    day = datetime(2026, 11, 2, tzinfo=IST)
    while len(candles) < 75 * 15:
        if day.weekday() < 5:
            for k in range(75):
                o = px
                px += rnd.gauss(0, 12)
                candles.append(Candle(day.replace(hour=9, minute=15) + timedelta(minutes=5 * k), o,
                                      max(o, px) + 4, min(o, px) - 4, px))
        day += timedelta(days=1)
    ctx = {"prev_day": {}}  # these three strategies do not use previous-day levels
    from datetime import time as dtime
    for var, base, m, extra in [("bollinger_htf15", "bollinger", 15, {}), ("st_htf60", "st_int", 60, {}),
                                ("go1_htf15", "go1_int", 15, {}),
                                ("cpr_am", "cpr", 15, {"entry_end": dtime(13, 0)})]:
        if var == "cpr_am":
            days = sorted({c.start.date() for c in candles})
            ctx = {"prev_day": {d: DayHLC(24100.0, 23900.0, 24000.0) for d in days}}
        a = bt.simulate_strategy(var, candles, ctx, bt.Params())
        b = bt.simulate_strategy(base, candles, ctx, bt.Params(htf_minutes=m, **extra))
        strip = lambda ts: [{k: v for k, v in t.items() if k != "strategy"} for t in ts]  # noqa: E731
        assert strip(a) == strip(b) and len(a) > 0


def test_skip_tuesday_and_entry_window(monkeypatch):
    from datetime import time as t
    tue = datetime(2026, 12, 15, 9, 15, tzinfo=IST)  # Tuesday
    candles = [Candle(tue + timedelta(minutes=5 * i), 24000, 24003, 23997, 24000) for i in range(75)]
    states = [0, 1] + [1] * 73
    monkeypatch.setitem(STRATEGIES, "t", StrategyDef("t", "test", lambda cs, ctx: list(states), 0))
    assert len(bt.simulate_strategy("t", candles, {}, bt.Params())) == 1
    assert bt.simulate_strategy("t", candles, {}, bt.Params(skip_weekdays=frozenset({1}))) == []
    assert bt.simulate_strategy("t", candles, {}, bt.Params(entry_start=t(9, 30))) == []  # signal at 09:25 close


def test_big_signal_candle_and_vix_filters(monkeypatch):
    tue = datetime(2026, 12, 15, 9, 15, tzinfo=IST)
    candles = [Candle(tue + timedelta(minutes=5 * i), 24000, 24003, 23997, 24000) for i in range(75)]
    candles[1] = Candle(candles[1].start, 24000, 24070, 23990, 24060)  # signal candle: 80 points = 0.33%
    states = [0, 1] + [1] * 73
    monkeypatch.setitem(STRATEGIES, "t", StrategyDef("t", "test", lambda cs, ctx: list(states), 0))
    assert len(bt.simulate_strategy("t", candles, {}, bt.Params(max_signal_candle_pct=0.4))) == 1
    assert bt.simulate_strategy("t", candles, {}, bt.Params(max_signal_candle_pct=0.3)) == []
    d = tue.date()
    assert len(bt.simulate_strategy("t", candles, {"vix": {d: 13.5}}, bt.Params(min_vix=13))) == 1
    assert bt.simulate_strategy("t", candles, {"vix": {d: 12.4}}, bt.Params(min_vix=13)) == []
    assert bt.simulate_strategy("t", candles, {}, bt.Params(min_vix=13)) == []  # no VIX data: no trade
    narrow, wide = bt.DayHLC(24050, 23950, 24000), bt.DayHLC(24200, 23800, 24150)
    assert round(bt.cpr_width_pct(narrow), 3) == 0.0 and bt.cpr_width_pct(wide) > 0.4
    assert len(bt.simulate_strategy("t", candles, {"prev_day": {d: narrow}}, bt.Params(max_cpr_width_pct=0.25))) == 1
    assert bt.simulate_strategy("t", candles, {"prev_day": {d: wide}}, bt.Params(max_cpr_width_pct=0.25)) == []
    labels = [lbl for lbl, _ in bt.compare_variants(bt.Params(), has_vix=True)]
    assert "India VIX at open >= 13" in labels and "Skip if the signal candle is bigger than 0.2%" in labels
    assert not any("VIX" in lbl for lbl, _ in bt.compare_variants(bt.Params()))


def test_compare_variants_change_one_thing_and_split_halves(monkeypatch):
    base = bt.Params(initial_stop_pct=D("10"), htf_minutes=15, max_trades_per_day=3)
    labels = [lbl for lbl, _ in bt.compare_variants(base)]
    assert labels[0].startswith("Baseline") and "Trend filter 15m" not in labels  # same as baseline: skipped
    assert {"Stop 8%", "Stop 12%", "Trend filter off", "Trend filter 60m", "Max 1 trade a day",
            "Skip Tuesday (NIFTY expiry day)"} <= set(labels)
    variants = dict(bt.compare_variants(base))
    assert variants["Stop 12%"].htf_minutes == 15 and variants["Stop 12%"].initial_stop_pct == D("12")

    day1 = datetime(2026, 12, 14, 9, 15, tzinfo=IST)
    candles = []
    for d in range(4):
        start = day1 + timedelta(days=d)
        candles += [Candle(start + timedelta(minutes=5 * i), 24000 + 10 * i, 24003 + 10 * i, 23997 + 10 * i,
                           24000 + 10 * i) for i in range(30)]
    monkeypatch.setitem(STRATEGIES, "t", StrategyDef("t", "test",
                        lambda cs, ctx: [1 if c.start.minute == 25 and c.start.hour == 9 else 0 for c in cs], 0))
    out = bt.compare(candles, [], ["t"], bt.Params(initial_stop_pct=D("10")))
    assert out["split"] == "16-Dec-2026"
    base_row = out["rows"][0]
    assert base_row["setting"].startswith("Baseline") and base_row["trades"] == 4
    assert D(base_row["net_early"]) > 0 and D(base_row["net_late"]) > 0 and base_row["both_positive"]
    skip = next(r for r in out["rows"] if r["setting"].startswith("Skip Tuesday"))
    assert skip["trades"] == 3 and D(skip["vs_baseline"]) < 0


def _flat_day_long(monkeypatch, n=75):
    t0 = datetime(2026, 12, 14, 9, 15, tzinfo=IST)  # Monday
    candles = [Candle(t0 + timedelta(minutes=5 * i), 24000, 24000.5, 23999.5, 24000) for i in range(n)]
    states = [0, 1] + [1] * (n - 2)
    monkeypatch.setitem(STRATEGIES, "t", StrategyDef("t", "test", lambda cs, ctx: list(states), 0))
    return candles


def test_time_decay_bleeds_a_flat_trade_into_the_stop(monkeypatch):
    candles = _flat_day_long(monkeypatch)
    flat = bt.simulate_strategy("t", candles, {}, bt.Params(initial_stop_pct=D("10")))
    assert flat[0]["reason"] == "SQUARE_OFF" and D(flat[0]["pnl"]) == 0  # no decay: held all day at entry price
    decayed = bt.simulate_strategy("t", candles, {}, bt.Params(initial_stop_pct=D("10"), theta_per_hour=D("3")))
    assert decayed[0]["reason"] == "STOP_LOSS"  # 12 points of a 120 premium decay in ~4 hours
    hours = (datetime.strptime(decayed[0]["exit_time"], "%Y-%m-%d %H:%M")
             - datetime.strptime(decayed[0]["entry_time"], "%Y-%m-%d %H:%M")).total_seconds() / 3600
    assert 3.5 <= hours <= 4.3
    small = bt.simulate_strategy("t", candles, {}, bt.Params(initial_stop_pct=D("10"), theta_per_hour=D("1")))
    assert small[0]["reason"] == "SQUARE_OFF" and D(small[0]["pnl"]) < 0


def test_breakeven_from_a_higher_profit():
    from app import strategy as rules
    tiers = rules.tiers_with_breakeven_at(D("800"))
    st = rules.initial_state(D("120"), D("0.05"), D("10"))
    ev = rules.evaluate(st, D("120"), 65, D("129"), D("0.05"), tiers)  # +585: below 800, stop unchanged
    assert ev.state.stop_floor is None
    ev2 = rules.evaluate(st, D("120"), 65, D("129"), D("0.05"))  # live rule: break-even at 500
    assert ev2.state.stop_floor == 0
    ev3 = rules.evaluate(ev.state, D("120"), 65, D("133"), D("0.05"), tiers)  # +845
    assert ev3.state.stop_floor == 0 and ev3.state.stop_price == D("120")
    labels = [lbl for lbl, _ in bt.compare_variants(bt.Params(initial_stop_pct=D("10")))]
    assert "Stop 20%" in labels and "Break-even stop from Rs 700 profit" in labels


def test_no_initial_stop_keeps_the_trade_until_trailing_or_square_off(monkeypatch):
    t0 = datetime(2026, 12, 14, 9, 15, tzinfo=IST)
    closes = [24000] * 4 + [23975] + [23900] * 70  # dips past the 10% stop, then falls further
    candles = [Candle(t0 + timedelta(minutes=5 * i), c, c + 1, c - 1, c) for i, c in enumerate(closes)]
    states = [0, 1] + [1] * 73
    monkeypatch.setitem(STRATEGIES, "t", StrategyDef("t", "test", lambda cs, ctx: list(states), 0))
    with_stop = bt.simulate_strategy("t", candles, {}, bt.Params(initial_stop_pct=D("10")))
    no_stop = bt.simulate_strategy("t", candles, {}, bt.Params(initial_stop_pct=D("100")))
    assert with_stop[0]["reason"] == "STOP_LOSS"
    assert no_stop[0]["reason"] == "SQUARE_OFF" and D(no_stop[0]["pnl"]) < D(with_stop[0]["pnl"])
    assert "No initial stop (trailing floors only)" in [lbl for lbl, _ in bt.compare_variants(bt.Params())]
