from decimal import Decimal as D

from app import strategy as s

TICK = D("0.05")


def run_path(entry, qty, prices):
    st = s.initial_state(D(entry), TICK)
    ev = None
    for p in prices:
        ev = s.evaluate(st, D(entry), qty, D(str(p)), TICK)
        st = ev.state
        if ev.exit_reason:
            break
    return st, ev


def test_initial_stop_is_three_percent_rounded_up_to_tick():
    assert s.initial_state(D("100"), TICK).stop_price == D("97.00")
    assert s.initial_state(D("123.45"), TICK).stop_price == D("119.75")  # 119.7465 -> 119.75
    st = s.initial_state(D("100"), TICK)
    assert st.display_target == D("1000") and st.stop_floor is None


def test_initial_stop_exit_and_gap_records_actual_pnl():
    st, ev = run_path("100", 65, ["99", "97.00"])
    assert ev.exit_reason == s.EXIT_STOP
    assert ev.pnl == D("-195.00")
    st, ev = run_path("100", 65, ["99", "90.50"])  # gap far through the stop
    assert ev.exit_reason == s.EXIT_STOP and ev.pnl == (D("90.50") - 100) * 65


def test_milestone_500_moves_stop_to_breakeven_and_target_to_1500():
    st, ev = run_path("100", 65, ["107.70"])  # pnl 500.50
    assert ev.exit_reason is None
    assert st.stop_floor == D("0") and st.stop_price == D("100.00")
    assert st.display_target == D("1500")


def test_milestone_1000_and_1500():
    st, _ = run_path("100", 65, ["107.70", "115.40"])  # pnl 1001
    assert st.stop_floor == D("500") and st.stop_price == D("107.70")  # 107.6923 -> 107.70
    assert st.display_target == D("2000")
    st, _ = run_path("100", 65, ["107.70", "115.40", "123.10"])  # pnl 1501.5
    assert st.stop_floor == D("1000") and st.stop_price == D("115.40")  # 115.3846 -> 115.40
    assert st.display_target == D("2000")


def test_final_target_exits_at_observed_ltp():
    st, ev = run_path("100", 65, ["107.70", "115.40", "123.10", "131.00"])
    assert ev.exit_reason == s.EXIT_TARGET
    assert ev.pnl == D("2015.00")


def test_target_equality_exits():
    _, ev = run_path("100", 100, ["120"])
    assert ev.exit_reason == s.EXIT_TARGET and ev.pnl == D("2000")


def test_jump_applies_highest_tier():
    st, ev = run_path("100", 65, ["125"])  # straight to pnl 1625
    assert ev.exit_reason is None
    assert st.stop_floor == D("1000") and st.stop_price == D("115.40")


def test_stop_only_tightens_and_trailing_exit_reason():
    st, ev = run_path("100", 65, ["115.40", "110", "108"])
    assert st.stop_price == D("107.70")
    assert ev.exit_reason is None
    st, ev = run_path("100", 65, ["115.40", "110", "107.70"])
    assert ev.exit_reason == "TRAIL_STOP_500"
    assert ev.pnl == D("500.50")


def test_breakeven_stop_hits_at_equality():
    _, ev = run_path("100", 65, ["108", "100.00"])
    assert ev.exit_reason == "TRAIL_STOP_0" and ev.pnl == 0


def test_peak_never_decreases():
    st, _ = run_path("100", 65, ["110", "104", "105"])
    assert st.peak_pnl == D("650")
