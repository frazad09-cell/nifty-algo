"""Several strategies (indicators) run as independent paper books with their own limits."""

import sqlite3
from decimal import Decimal as D

from fastapi.testclient import TestClient

from app.clock import FakeClock
from app.db import Database
from app.instruments import DemoInstrumentSource
from app.main import create_app
from app.market_data import ManualFeed

from .conftest import START, Harness, make_settings


async def open_trade(h, indicator, side="C", entry="100"):
    ev = await h.signal(side, indicator=indicator)
    assert ev["outcome"] == "POSITION_CREATED", ev
    p = h.db.one("SELECT * FROM positions WHERE event_id=?", (ev["id"],))
    await h.push(p["instrument_token"], entry, atp=entry)
    return h.db.one("SELECT * FROM positions WHERE id=?", (p["id"],))


def test_two_strategies_trade_the_same_contract_independently(tmp_path, run):
    async def go():
        h = Harness(tmp_path)
        a = await open_trade(h, "go1")
        b = await open_trade(h, "supertrend")
        assert a["instrument_token"] == b["instrument_token"]
        assert a["status"] == b["status"] == "OPEN"
        await h.push(a["instrument_token"], "96")  # one tick closes both books on their own stops
        rows = h.db.all("SELECT indicator, status, exit_reason FROM positions ORDER BY id")
        assert [(r["indicator"], r["status"], r["exit_reason"]) for r in rows] == [
            ("go1", "CLOSED", "STOP_LOSS"), ("supertrend", "CLOSED", "STOP_LOSS")]
    run(go())


def test_same_strategy_still_one_position_per_contract(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_open_positions=3)
        await open_trade(h, "go1")
        assert (await h.signal("C", indicator="go1"))["outcome"] == "SKIPPED_ACTIVE_POSITION"
    run(go())


def test_limits_are_per_strategy(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_trades_per_day=1, max_daily_loss=D("200"))
        a = await open_trade(h, "go1")
        await h.push(a["instrument_token"], "96")  # go1 loses 260 and used its 1 trade
        assert (await h.signal("C", indicator="go1"))["outcome"] == "BLOCKED_MAX_TRADES_PER_DAY"
        assert (await h.signal("C", indicator="orb"))["outcome"] == "POSITION_CREATED"
    run(go())


def test_per_strategy_daily_loss(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_daily_loss=D("200"))
        a = await open_trade(h, "go1")
        await h.push(a["instrument_token"], "96")
        assert (await h.signal("C", indicator="go1"))["outcome"] == "BLOCKED_MAX_DAILY_LOSS"
        assert (await h.signal("P", indicator="rsi"))["outcome"] == "POSITION_CREATED"
    run(go())


def test_total_caps(tmp_path, run):
    async def go():
        h = Harness(tmp_path, max_open_total=2)
        await open_trade(h, "a")
        await open_trade(h, "b")
        assert (await h.signal("C", indicator="c"))["outcome"] == "BLOCKED_MAX_OPEN_TOTAL"
    run(go())

    async def loss():
        h = Harness(tmp_path / "x", max_daily_loss_total=D("300"))
        a = await open_trade(h, "a")
        b = await open_trade(h, "b", side="P")
        await h.push(a["instrument_token"], "96")
        await h.push(b["instrument_token"], "96")  # total -520
        assert (await h.signal("C", indicator="c"))["outcome"] == "BLOCKED_MAX_DAILY_LOSS_TOTAL"
    (tmp_path / "x").mkdir()
    run(loss())


def test_live_allows_only_one_position_per_contract_across_strategies(tmp_path, run):
    async def go():
        h = Harness(tmp_path, live=True, max_open_total=5)
        assert (await h.signal("C", indicator="a"))["outcome"] == "POSITION_CREATED"
        for t in list(h.engine._bg):
            t.cancel()
        assert (await h.signal("C", indicator="b"))["outcome"] == "SKIPPED_ACTIVE_POSITION"
    run(go())


def test_old_database_index_is_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE positions (id INTEGER PRIMARY KEY, instrument_token INTEGER, status TEXT, indicator TEXT);
        CREATE UNIQUE INDEX uq_active_contract ON positions(instrument_token)
            WHERE status IN ('PENDING', 'OPEN', 'EXITING');
    """)
    conn.close()
    db = Database(path)
    names = {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "uq_active_contract" not in names and "uq_active_indicator_contract" in names


def test_strategy_performance_table(tmp_path, run):
    async def trades():
        h = Harness(tmp_path, db_path=str(tmp_path / "s.db"), max_open_positions=2)
        a = await open_trade(h, "nifty_signal")
        await h.push(a["instrument_token"], "131")  # +2015 TARGET
        b = await open_trade(h, "nifty_signal", side="P")
        await h.push(b["instrument_token"], "96")  # -260 STOP_LOSS
        c = await open_trade(h, "orb")
        await h.engine.exit_position(c["id"], "MANUAL")  # 0, other exit
        h.db.close()

    run(trades())
    app = create_app(make_settings(tmp_path, database_path=str(tmp_path / "s.db")), clock=FakeClock(START),
                     feed=ManualFeed(), instrument_source=DemoInstrumentSource(START.date()), start_engine=False)
    with TestClient(app):
        stats = {r["indicator"]: r for r in app.state.s.snapshot()["strategies"]}
        n = stats["nifty_signal"]
        assert (n["trades"], n["wins"], n["losses"], n["win_rate"]) == (2, 1, 1, "50%")
        assert (n["targets"], n["stops"], n["other_exits"]) == (1, 1, 0)
        assert D(n["total_pnl"]) == D("1755") and D(n["avg_pnl"]) == D("877.50")
        assert D(n["best"]) == D("2015") and D(n["worst"]) == D("-260")
        assert n["today_trades"] == 2 and n["configured"] and n["sides"] == "CE/PE"
        assert D("120") < D(n["charges"]) < D("150")  # two round trips at ~Rs 65 each
        assert D(n["net_pnl"]) == D("1755") - D(n["charges"]) and D(n["today_net"]) == D(n["net_pnl"])
        summ = app.state.s.snapshot()["summary"]
        assert D(summ["net_today"]) == D(summ["realized_today"]) - D(summ["charges_today"])
        o = stats["orb"]
        assert o["trades"] == 1 and o["other_exits"] == 1 and not o["configured"]
        app.state.s.db.set_setting("stats_since", "2026-12-17")  # after these trades
        stats = {r["indicator"]: r for r in app.state.s.snapshot()["strategies"]}
        assert stats["nifty_signal"]["trades"] == 0 and "orb" not in stats


def test_cooldown_after_a_losing_trade(tmp_path, run):
    async def go():
        h = Harness(tmp_path, cooldown_after_loss_min=15)
        a = await open_trade(h, "go1")
        await h.push(a["instrument_token"], "96")  # stop-loss, a loss
        assert (await h.signal("C", indicator="go1"))["outcome"] == "BLOCKED_COOLDOWN_AFTER_LOSS"
        assert (await h.signal("C", indicator="supertrend"))["outcome"] == "POSITION_CREATED"  # others unaffected
        h.clock.advance(15 * 60)
        assert (await h.signal("C", indicator="go1"))["outcome"] == "POSITION_CREATED"
    run(go())
