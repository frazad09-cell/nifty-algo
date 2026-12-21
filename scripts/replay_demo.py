"""Deterministic replay demo (paper mode, no credentials, no network).

Sends the sample Chartink CE alert and TradingView PE alert through the real webhook endpoints,
then replays a fixed tick script: ATP entry, every trailing milestone, the final target for the CE
trade, and a stop-loss for the PE trade. Prints the audit trail. Run: python scripts/replay_demo.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.clock import IST, FakeClock, ist_str  # noqa: E402
from app.config import Settings  # noqa: E402
from app.instruments import NIFTY_SPOT_TOKEN, DemoInstrumentSource  # noqa: E402
from app.main import create_app  # noqa: E402
from app.market_data import ManualFeed, Tick  # noqa: E402

START = datetime(2026, 12, 16, 10, 0, tzinfo=IST)
SECRET = "demo-secret"


def main() -> int:
    tmp = tempfile.mkdtemp()
    settings = replace(Settings(), database_path=f"{tmp}/demo.db", route_secret=SECRET,
                       public_hostname="demo.duckdns.org", tradingview_enabled=True, max_open_positions=2,
                       spot_wait_seconds=2, cookie_secure=False,
                       paper_entry_price="atp")  # the scripted price path below is written for ATP fills
    clock = FakeClock(START)
    feed = ManualFeed()
    app = create_app(settings, clock=clock, feed=feed, instrument_source=DemoInstrumentSource(START.date()))

    with TestClient(app) as c:
        st = app.state.s

        def tick(token, ltp, atp=None):
            clock.advance(1)
            now = clock.now()
            feed.emit(Tick(token, Decimal(ltp), Decimal(atp) if atp else None, now, now))
            time.sleep(0.05)

        def wait(sql, timeout=5):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                row = st.db.one(sql)
                if row:
                    return row
                time.sleep(0.02)
            raise SystemExit(f"demo failed waiting for: {sql}")

        tick(NIFTY_SPOT_TOKEN, "24012.35")
        ce = json.loads((ROOT / "samples/chartink_ce.json").read_text())
        pe = json.loads((ROOT / "samples/tradingview_pe.json").read_text())
        r1 = c.post(f"/webhooks/chartink/nifty_signal/{SECRET}?side=C", json=ce)
        r1b = c.post(f"/webhooks/chartink/nifty_signal/{SECRET}?side=C", json=ce)  # Chartink retry
        r2 = c.post(f"/webhooks/tradingview/nifty_signal/{SECRET}", json=pe)
        print(f"Chartink CE  -> HTTP {r1.status_code} {r1.json()}")
        print(f"Chartink CE retry -> HTTP {r1b.status_code} {r1b.json()}")
        print(f"TradingView PE -> HTTP {r2.status_code} {r2.json()}")

        ce_pos = wait("SELECT * FROM positions WHERE option_type='CE'")
        pe_pos = wait("SELECT * FROM positions WHERE option_type='PE'")
        ce_t, pe_t = ce_pos["instrument_token"], pe_pos["instrument_token"]

        tick(ce_t, "120.50", "120.00")       # CE entry at ATP 120.00
        tick(pe_t, "95.40", "95.00")         # PE entry at ATP 95.00
        wait("SELECT 1 x FROM positions WHERE status='OPEN' AND option_type='PE'")
        for p in ("124.00", "127.80", "126.00", "135.50", "131.00", "143.20", "140.00", "151.00"):
            tick(ce_t, p)                    # +500, +1000, +1500 milestones, then +2000 target
        tick(pe_t, "93.00")
        tick(pe_t, "92.10")                  # below 92.15 (= 95 x 0.97) -> stop-loss
        wait("SELECT 1 x FROM positions WHERE status='CLOSED' AND option_type='CE'")
        wait("SELECT 1 x FROM positions WHERE status='CLOSED' AND option_type='PE'")

        print()
        for p in st.db.all("SELECT * FROM positions ORDER BY id"):
            print(f"#{p['id']} {p['source']:<11} {p['tradingsymbol']}  qty {p['quantity']}  "
                  f"entry {p['entry_price']}  exit {p['exit_price']}  P&L {p['realized_pnl']}  {p['exit_reason']}")
            for log in st.db.all("SELECT * FROM position_log WHERE position_id=? ORDER BY id", (p["id"],)):
                print(f"    {ist_str(log['at'])}  {log['kind']:<12} {log['detail'] or ''}")
        print()
        for e in st.db.all("SELECT * FROM events ORDER BY id"):
            print(f"event #{e['id']} {e['source']:<11} side={e['side']} {e['status']} {e['outcome']} "
                  f"duplicates={e['duplicate_count']}")
        ok = [p["exit_reason"] for p in st.db.all("SELECT exit_reason FROM positions ORDER BY id")]
        assert ok == ["TARGET", "STOP_LOSS"], ok
    print("\nReplay demo OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
