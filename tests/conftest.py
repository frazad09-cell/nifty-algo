from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest

from app.auth import hash_password
from app.broker import FakeBroker
from app.clock import IST, FakeClock, to_iso
from app.config import LIVE_CONFIRM_PHRASE, Settings
from app.db import Database
from app.engine import Engine
from app.instruments import NIFTY_SPOT_TOKEN, DemoInstrumentSource, InstrumentResolver
from app.market_data import ManualFeed, Tick

PASSWORD = "correct horse battery"
PASSWORD_HASH = hash_password(PASSWORD, iterations=1000)
START = datetime(2026, 12, 16, 10, 0, 0, tzinfo=IST)  # Wednesday 10:00 IST


def make_settings(tmp_path, **kw) -> Settings:
    base = Settings(
        database_path=str(tmp_path / "test.db"),
        admin_username="owner",
        admin_password_hash=PASSWORD_HASH,
        cookie_secure=False,
        route_secret="test-secret-123",
        public_hostname="demo.duckdns.org",
        tradingview_enabled=True,
        entry_timeout_seconds=30,
        quote_stale_seconds=5,
        spot_wait_seconds=0,
        order_fill_timeout_seconds=1,
        sl_grace_seconds=0,
        max_trades_per_day=10,
        max_open_positions=1,
        paper_entry_price="atp",
    )
    if kw.get("trading_mode") == "live":
        kw.setdefault("live_confirm", LIVE_CONFIRM_PHRASE)
        kw.setdefault("market_data", "kite")
        kw.setdefault("kite_api_key", "k")
        kw.setdefault("kite_api_secret", "s")
    return replace(base, **kw)


class Harness:
    """Drives the engine step by step without background loops."""

    def __init__(self, tmp_path, live: bool = False, db_path=None, **kw) -> None:
        settings = make_settings(tmp_path, trading_mode="live" if live else "paper", **kw)
        if db_path:
            settings = replace(settings, database_path=db_path)
        self.settings = settings
        self.clock = FakeClock(START)
        self.db = Database(settings.database_path)
        self.feed = ManualFeed()
        self.resolver = InstrumentResolver(DemoInstrumentSource(START.date()))
        self.broker = FakeBroker() if live else None
        self.engine = Engine(self.db, settings, self.clock, self.feed, self.resolver, self.broker,
                             poll_interval=0.001)
        self.engine.recover()
        self.ts = 0

    def tick(self, token: int, ltp, atp=None, exchange_ts=None) -> Tick:
        now = self.clock.now()
        return Tick(token, Decimal(str(ltp)), Decimal(str(atp)) if atp is not None else None,
                    exchange_ts or now, now)

    async def push(self, token: int, ltp, atp=None, advance: float = 1.0, exchange_ts=None) -> None:
        self.clock.advance(advance)
        await self.engine.apply_tick(self.tick(token, ltp, atp, exchange_ts))
        await self.engine.idle()

    async def spot(self, price="24012.35") -> None:
        await self.push(NIFTY_SPOT_TOKEN, price)

    def add_event(self, source="chartink", side="C", indicator="nifty_signal", key=None) -> int:
        cur = self.db.execute(
            "INSERT INTO events(source, indicator, side, received_at, dedup_key, raw_payload, status) "
            "VALUES (?,?,?,?,?, '{}', 'QUEUED')",
            (source, indicator, side, to_iso(self.clock.now()), key or f"k{self.clock.now().timestamp()}{source}{side}"),
        )
        return cur.lastrowid

    async def signal(self, side="C", source="chartink", spot="24012.35", indicator="nifty_signal") -> dict:
        await self.spot(spot)
        eid = self.add_event(source=source, side=side, indicator=indicator,
                             key=f"k{self.clock.now().timestamp()}{source}{side}{indicator}")
        await self.engine.process_queue()
        if not self.settings.is_live:
            await self.engine.idle()
        return self.db.one("SELECT * FROM events WHERE id=?", (eid,))

    def pos(self, pid=None) -> dict:
        if pid is None:
            return self.db.one("SELECT * FROM positions ORDER BY id DESC LIMIT 1")
        return self.db.one("SELECT * FROM positions WHERE id=?", (pid,))


@pytest.fixture
def run():
    def _run(coro):
        return asyncio.run(coro)

    return _run
