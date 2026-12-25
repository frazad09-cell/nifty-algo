from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest

from app.broker import FakeBroker
from app.clock import IST
from app.config import ConfigError, Settings, validate
from app.engine import Engine
from app.market_data import ManualFeed

from .conftest import START, Harness


def token_of(h):
    return h.pos()["instrument_token"]


# ---------------------------------------------------------------- paper entry
def test_paper_entry_waits_for_first_fresh_positive_atp(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        ev = await h.signal("C")
        assert ev["outcome"] == "POSITION_CREATED"
        p = h.pos()
        assert p["status"] == "PENDING" and p["option_type"] == "CE" and p["strike"] == "24000"
        assert p["quantity"] == 65 and p["source"] == "chartink"
        t = token_of(h)
        await h.push(t, "120", atp=None)  # no ATP yet
        assert h.pos()["status"] == "PENDING"
        await h.push(t, "120", atp="0")  # non-positive ATP
        assert h.pos()["status"] == "PENDING"
        await h.push(t, "121.00", atp="120.40")
        p = h.pos()
        assert p["status"] == "OPEN" and D(p["entry_price"]) == D("120.40")
        assert D(p["stop_price"]) == D("116.80")  # 120.40 * 0.97 = 116.788 -> 116.80
        assert D(p["display_target"]) == D("1000")
    run(go())


def test_per_strategy_stop_pct_from_settings(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        h.db.set_setting("indicators", [{"name": "nifty_signal", "enabled": True, "sides": ["C", "P"],
                                         "chartink": True, "stop_pct": "20"}])
        await h.signal("C")
        await h.push(token_of(h), "100.00", atp="100.00")
        assert D(h.pos()["stop_price"]) == D("80.00")  # own 20%, not the app default 3%
        assert h.engine.stop_pct_for("other") == h.settings.initial_stop_pct
    run(go())


def test_paper_entry_at_ltp_by_default(tmp_path, run):
    async def go():
        h = Harness(tmp_path, paper_entry_price="ltp")
        await h.signal("C")
        t = token_of(h)
        await h.push(t, "81.20", atp="93.58")  # day average far from the price now (near expiry)
        p = h.pos()
        assert p["status"] == "OPEN" and D(p["entry_price"]) == D("81.20")
        assert D(p["stop_price"]) == D("78.80")  # 81.20 * 0.97 = 78.764 -> 78.80
        await h.push(t, "81.00")
        assert h.pos()["status"] == "OPEN"  # no instant stop-out
    run(go())


def test_pe_signal_buys_put(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        await h.signal("P", source="tradingview")
        p = h.pos()
        assert p["option_type"] == "PE" and p["source"] == "tradingview"
    run(go())


def test_stale_tick_does_not_fill_entry(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        await h.signal("C")
        t = token_of(h)
        old = h.clock.now() - timedelta(seconds=30)
        await h.push(t, "120", atp="120", exchange_ts=old)  # exchange time 30 s old
        assert h.pos()["status"] == "PENDING"
    run(go())


def test_entry_timeout_fails_position(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        await h.signal("C")
        h.clock.advance(31)
        await h.engine.housekeeping()
        p = h.pos()
        assert p["status"] == "FAILED" and "ENTRY_TIMEOUT" in p["error"]
    run(go())


def test_no_fresh_spot_records_error(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        eid = h.add_event()
        await h.engine.process_queue()
        ev = h.db.one("SELECT * FROM events WHERE id=?", (eid,))
        assert ev["outcome"] == "ERROR" and "spot" in ev["error"]
    run(go())


def test_contract_error_is_recorded(tmp_path, run):
    async def go():
        h = Harness(tmp_path, option_expiry="2026-12-23")
        ev = await h.signal("C")
        assert ev["outcome"] == "CONTRACT_ERROR" and "not listed" in ev["error"]
    run(go())


# ---------------------------------------------------------------- exits
async def opened(h, entry="100"):
    await h.signal("C")
    t = token_of(h)
    await h.push(t, entry, atp=entry)
    assert h.pos()["status"] == "OPEN"
    return t


def test_all_milestones_then_final_target(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        t = await opened(h)
        await h.push(t, "107.70")
        p = h.pos()
        assert D(p["stop_price"]) == D("100.00") and D(p["display_target"]) == D("1500")
        await h.push(t, "115.40")
        p = h.pos()
        assert D(p["stop_price"]) == D("107.70") and D(p["display_target"]) == D("2000")
        await h.push(t, "123.10")
        assert D(h.pos()["stop_price"]) == D("115.40")
        await h.push(t, "131.05")
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "TARGET"
        assert D(p["exit_price"]) == D("131.05") and D(p["realized_pnl"]) == D("2018.25")
        # no second close
        assert h.engine.close(p["id"], D("200"), h.clock.now(), "MANUAL") is False
    run(go())


def test_initial_stop_exit(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        t = await opened(h)
        await h.push(t, "96.50")
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "STOP_LOSS"
        assert D(p["realized_pnl"]) == D("-227.50")
    run(go())


def test_trailing_stop_exit(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        t = await opened(h)
        await h.push(t, "116")  # pnl 1040 -> floor 500
        await h.push(t, "107.00")  # gap below 107.70
        p = h.pos()
        assert p["exit_reason"] == "TRAIL_STOP_500" and D(p["realized_pnl"]) == D("455.00")
    run(go())


def test_duplicate_and_out_of_order_ticks_ignored(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        t = await opened(h)
        await h.push(t, "110")
        newer = h.clock.now()
        # an older tick arriving late must not drag LTP back or trigger the stop
        await h.push(t, "90", exchange_ts=newer - timedelta(seconds=1), advance=0.1)
        p = h.pos()
        assert p["status"] == "OPEN" and D(p["ltp"]) == D("110")
        tick = h.tick(t, "110", exchange_ts=newer)
        assert h.engine.quotes.update(tick) is False
    run(go())


def test_square_off_closes_open_positions(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        t = await opened(h)
        await h.push(t, "103")
        h.clock.set(datetime(2026, 12, 16, 15, 15, 1, tzinfo=IST))
        await h.engine.housekeeping()
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "SQUARE_OFF"
        assert D(p["realized_pnl"]) == D("195")
    run(go())


# ---------------------------------------------------------------- routing / risk
def test_simultaneous_sources_open_only_one_position(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        await h.spot()
        e1 = h.add_event("chartink", "C", key="a")
        e2 = h.add_event("tradingview", "C", key="b")
        await h.engine.process_queue()
        evs = {e["id"]: e for e in h.db.all("SELECT * FROM events")}
        assert evs[e1]["outcome"] == "POSITION_CREATED"
        assert evs[e2]["outcome"] == "SKIPPED_ACTIVE_POSITION"
        assert h.db.one("SELECT COUNT(*) n FROM positions")["n"] == 1
    run(go())


def test_unique_index_blocks_second_active_position_on_contract(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_open_positions=5)
        await h.signal("C")
        ev = await h.signal("C")
        assert ev["outcome"] == "SKIPPED_ACTIVE_POSITION"
        ev = await h.signal("P")
        assert ev["outcome"] == "POSITION_CREATED"
    run(go())


def test_max_open_positions(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        await h.signal("C")
        ev = await h.signal("P")
        assert ev["outcome"] == "BLOCKED_MAX_OPEN_POSITIONS"
    run(go())


def test_kill_switch_and_entry_window(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        h.db.set_setting("kill_switch", True)
        assert (await h.signal("C"))["outcome"] == "BLOCKED_KILL_SWITCH"
        h.db.set_setting("kill_switch", False)
        h.clock.set(datetime(2026, 12, 16, 9, 16, tzinfo=IST))
        assert (await h.signal("C"))["outcome"] == "BLOCKED_OUTSIDE_ENTRY_WINDOW"
        h.clock.set(datetime(2026, 12, 19, 10, 0, tzinfo=IST))  # Saturday
        assert (await h.signal("C"))["outcome"] == "BLOCKED_MARKET_CLOSED"
    run(go())


def test_daily_loss_and_trade_limits(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_daily_loss=D("200"), max_trades_per_day=2)
        t = await opened(h)
        await h.push(t, "96")  # -260
        assert (await h.signal("C"))["outcome"] == "BLOCKED_MAX_DAILY_LOSS"
    run(go())


def test_max_trades_per_day(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_trades_per_day=1)
        t = await opened(h)
        await h.push(t, "103")
        await h.engine.exit_position(h.pos()["id"], "MANUAL")
        assert h.pos()["exit_reason"] == "MANUAL"
        assert (await h.signal("C"))["outcome"] == "BLOCKED_MAX_TRADES_PER_DAY"
    run(go())


# ---------------------------------------------------------------- restart recovery
def test_restart_restores_trail_and_closes_once(tmp_path, run):
    path = str(tmp_path / "persist.db")

    async def first():
        h = Harness(tmp_path, db_path=path)
        t = await opened(h)
        await h.push(t, "116")  # floor 500, stop 107.70
        h.db.close()
        return t

    t = run(first())

    async def second():
        h = Harness(tmp_path, db_path=path)
        p = h.pos()
        assert p["status"] == "OPEN" and D(p["stop_price"]) == D("107.70") and D(p["peak_pnl"]) == D("1040")
        assert t in h.feed.subscribed
        await h.push(t, "110")  # lower than peak: trail must not reset
        assert D(h.pos()["stop_price"]) == D("107.70") and D(h.pos()["peak_pnl"]) == D("1040")
        await h.push(t, "107.5")
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "TRAIL_STOP_500"
        logs = [r["kind"] for r in h.db.all("SELECT kind FROM position_log WHERE position_id=?", (p["id"],))]
        assert "RECOVERED" in logs and logs.count("EXIT") == 1

    run(second())


def test_restart_requeues_event_that_was_processing(tmp_path, run):
    path = str(tmp_path / "q.db")

    async def go():
        h = Harness(tmp_path, db_path=path)
        eid = h.add_event()
        h.db.execute("UPDATE events SET status='PROCESSING' WHERE id=?", (eid,))
        h.db.close()
        h2 = Harness(tmp_path, db_path=path)
        assert h2.db.one("SELECT status FROM events WHERE id=?", (eid,))["status"] == "QUEUED"
    run(go())


# ---------------------------------------------------------------- live mode (fake exchange)
def test_paper_engine_never_keeps_a_broker(tmp_path):
    h = Harness(tmp_path)
    e = Engine(h.db, h.settings, h.clock, ManualFeed(), h.resolver, FakeBroker())
    assert e.broker is None


def test_live_requires_confirmation_phrase():
    with pytest.raises(ConfigError):
        validate(Settings(trading_mode="live", market_data="kite", kite_api_key="k", kite_api_secret="s"))
    with pytest.raises(ConfigError):
        validate(Settings(trading_mode="live", live_confirm="I_ACCEPT_REAL_MONEY_RISK", market_data="replay",
                          kite_api_key="k", kite_api_secret="s"))


async def live_open(h, ltp="100"):
    await h.signal("C")  # spawns the live entry task, which waits for a fresh option quote
    t = token_of(h)
    h.clock.advance(0.5)
    await h.engine.apply_tick(h.tick(t, ltp))
    await h.engine.idle()
    return t


def test_live_entry_places_limit_then_sl_limit(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True)
        await live_open(h, "100")
        p = h.pos()
        entry_call = h.broker.calls[0]
        assert entry_call[0] == "entry" and entry_call[3] == D("101.00") and entry_call[2] == 65
        assert entry_call[4] == f"NAE{p['id']}"
        assert p["status"] == "OPEN" and D(p["entry_price"]) == D("101.00")  # actual fill price
        stop_call = [c for c in h.broker.calls if c[0] == "stop"][0]
        assert stop_call[3] == D("98.00") and stop_call[4] == D("93.10")  # trigger 97% of 101; limit 5% below
        assert p["sl_order_id"] and D(p["sl_order_stop"]) == D("98.00")
    run(go())


def test_live_trailing_modifies_sl_and_target_cancels_it(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True)
        t = await live_open(h, "100")
        await h.push(t, "117")  # (117-101)*65 = 1040 -> floor 500 -> 101 + 7.6923 = 108.70
        mods = [c for c in h.broker.calls if c[0] == "modify"]
        assert mods and mods[-1][2] == D("108.70")
        assert D(h.pos()["sl_order_stop"]) == D("108.70")
        await h.push(t, "132")  # pnl 2015 -> target
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "TARGET"
        kinds = [c[0] for c in h.broker.calls]
        assert kinds.index("cancel") < kinds.index("exit")
        sl = h.broker.orders[p["sl_order_id"]]
        assert sl["status"] == "CANCELLED"
        assert D(p["exit_price"]) == D("129.35")  # limit 2% below 132, filled there by the fake
    run(go())


def test_live_stop_fills_at_exchange_and_reconcile_closes(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True)
        t = await live_open(h, "100")
        p = h.pos()
        h.broker.fill(p["sl_order_id"], D("97.90"))
        await h.push(t, "97.50")
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "STOP_LOSS"
        assert D(p["exit_price"]) == D("97.90") and D(p["realized_pnl"]) == D("-201.50")
        assert not [c for c in h.broker.calls if c[0] == "exit"]
    run(go())


def test_live_stop_not_filled_falls_back_to_direct_exit(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True)
        t = await live_open(h, "100")
        await h.push(t, "97.00")
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "STOP_LOSS_FALLBACK"
    run(go())


def test_live_sl_rejected_exits_immediately(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True)
        h.broker.fail_place_stop = True
        await live_open(h, "100")
        p = h.pos()
        assert p["status"] == "CLOSED" and p["exit_reason"] == "SL_PLACEMENT_FAILED"
        assert "SL order rejected" in p["needs_attention"]
    run(go())


def test_live_entry_not_filled_is_cancelled(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True)
        h.broker.fill_entries = False
        await live_open(h, "100")
        p = h.pos()
        assert p["status"] == "FAILED" and "ENTRY_NOT_FILLED" in p["error"]
        assert ("cancel", p["entry_order_id"]) in h.broker.calls
    run(go())


def test_live_restart_finds_entry_order_by_tag(tmp_path, run):
    path = str(tmp_path / "live.db")

    async def go():
        h = Harness(tmp_path, live=True, db_path=path)
        await h.signal("C")
        for task in list(h.engine._bg):  # the process "crashes" before the entry task runs
            task.cancel()
        p = h.pos()
        # simulate a crash right after sending the entry order but before saving its id
        oid = h.broker.place_entry(p["tradingsymbol"], "NFO", 65, D("101"), "MIS", f"NAE{p['id']}")
        h.db.execute("UPDATE positions SET entry_order_id='SENDING' WHERE id=?", (p["id"],))
        broker = h.broker
        h.db.close()
        h2 = Harness(tmp_path, live=True, db_path=path)
        h2.broker = broker
        h2.engine.broker = broker
        await h2.engine.live_entry(p["id"], resume=True)
        p2 = h2.pos(p["id"])
        assert p2["status"] == "OPEN" and p2["entry_order_id"] == oid and p2["sl_order_id"]
        assert len([c for c in broker.calls if c[0] == "entry"]) == 1
    run(go())


def test_start_and_stop_with_background_loops(tmp_path, run):
    async def go():
        h = Harness(tmp_path, spot_wait_seconds=1)
        await h.engine.start()
        h.feed.emit(h.tick(256265, "24012"))
        h.add_event()
        h.engine.wake.set()
        import asyncio

        for _ in range(100):
            await asyncio.sleep(0.01)
            if h.pos():
                break
        assert h.pos() and h.pos()["status"] == "PENDING"
        await h.engine.stop()
    run(go())


assert START.weekday() == 2


def test_live_position_is_not_touched_when_app_restarts_in_paper_mode(tmp_path, run):
    path = str(tmp_path / "switch.db")

    async def go():
        h = Harness(tmp_path, live=True, db_path=path)
        await live_open(h, "100")
        h.db.close()
        p = Harness(tmp_path, db_path=path)  # paper now
        p.engine.resume_live_work()
        t = p.pos()["instrument_token"]
        await p.push(t, "50")  # far below the stop: paper engine must not act on a live position
        row = p.pos()
        assert row["status"] == "OPEN" and "PAPER mode" in row["needs_attention"]
        await p.engine.exit_position(row["id"], "MANUAL")
        assert p.pos()["status"] == "OPEN"
    run(go())
