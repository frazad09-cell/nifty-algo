"""Webhook -> queue -> contract -> ATP entry -> milestones -> target, through the running app."""

import time
from decimal import Decimal as D

from fastapi.testclient import TestClient

from app.clock import FakeClock
from app.instruments import NIFTY_SPOT_TOKEN, DemoInstrumentSource
from app.main import create_app
from app.market_data import ManualFeed, Tick

from .conftest import START, make_settings
from .test_web import CK, sample


def wait_for(fn, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("condition not met")


def test_alert_to_target_through_running_app(tmp_path):
    clock = FakeClock(START)
    feed = ManualFeed()
    app = create_app(make_settings(tmp_path, spot_wait_seconds=2), clock=clock, feed=feed,
                     instrument_source=DemoInstrumentSource(START.date()))
    with TestClient(app) as c:
        st = app.state.s

        def tick(token, ltp, atp=None):
            clock.advance(0.2)
            now = clock.now()
            feed.emit(Tick(token, D(ltp), D(atp) if atp else None, now, now))

        tick(NIFTY_SPOT_TOKEN, "24012.35")
        r = c.post(CK + "?side=C", json=sample("chartink_ce.json"))
        assert r.status_code == 202
        pos = wait_for(lambda: st.db.one("SELECT * FROM positions"))
        token = pos["instrument_token"]
        assert pos["tradingsymbol"].endswith("24000CE")
        tick(token, "120.50", "120.00")
        wait_for(lambda: st.db.one("SELECT 1 x FROM positions WHERE status='OPEN'"))
        for price in ("127.80", "135.50", "143.20", "151.00"):
            tick(token, price)
        closed = wait_for(lambda: st.db.one("SELECT * FROM positions WHERE status='CLOSED'"))
        assert closed["exit_reason"] == "TARGET"
        assert D(closed["realized_pnl"]) == (D("151.00") - D("120.00")) * 65
        ev = st.db.one("SELECT * FROM events")
        assert ev["outcome"] == "POSITION_CREATED" and ev["position_id"] == closed["id"]
