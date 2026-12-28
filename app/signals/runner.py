"""Runs the internal strategies a few seconds after every 5-minute candle closes.

It fetches completed NIFTY 50 candles from the Kite historical API (included with the paid Kite Connect
plan), evaluates every enabled indicator that names an internal strategy, and queues a new alert with
source 'internal' when a strategy's state changes. From there the normal pipeline takes over: risk
limits, contract selection, paper/live entry, stop, trailing and target."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from datetime import date, datetime, timedelta
from typing import Protocol

from ..clock import IST, Clock, ist, to_iso
from ..db import Database
from ..instruments import NIFTY_SPOT_TOKEN
from .strategies import STRATEGIES, Candle, DayHLC, entry_signal

log = logging.getLogger("nifty.signals")

INTERVAL = timedelta(minutes=5)
SESSION_OPEN = (9, 15)
SESSION_CLOSE = (15, 30)


class CandleSource(Protocol):
    def fetch(self, token: int, start: datetime, end: datetime, interval: str) -> list[Candle]: ...


class KiteCandleSource:
    def __init__(self, kite) -> None:
        self.kite = kite

    def fetch(self, token, start, end, interval):
        rows = self.kite.historical_data(
            token, start.astimezone(IST).replace(tzinfo=None), end.astimezone(IST).replace(tzinfo=None), interval
        )
        out = []
        for r in rows:
            d = r["date"]
            if isinstance(d, str):
                d = datetime.fromisoformat(d)
            if d.tzinfo is None:
                d = d.replace(tzinfo=IST)
            out.append(Candle(d, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
                              float(r.get("volume") or 0)))
        return out


def floor_5m(dt: datetime) -> datetime:
    dt = ist(dt)
    return dt.replace(minute=dt.minute - dt.minute % 5, second=0, microsecond=0)


class SignalRunner:
    def __init__(self, db: Database, clock: Clock, source: CandleSource | None, wake=None, notify=None,
                 delay_seconds: float = 6.0, retry_seconds: float = 4.0, retries: int = 3,
                 lookback_days: int = 7) -> None:
        self.db = db
        self.clock = clock
        self.source = source
        self.wake = wake
        self.notify = notify or (lambda: None)
        self.delay_seconds = delay_seconds
        self.retry_seconds = retry_seconds
        self.retries = retries
        self.lookback_days = lookback_days
        self._daily_cache: tuple[date, list[Candle]] | None = None
        self._task: asyncio.Task | None = None
        self.state: dict = {"enabled": source is not None, "last_run": None, "last_candle": None,
                            "last_error": None, "last_signal": None}

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self.source is not None:
            self._task = asyncio.create_task(self._loop(), name="signals")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            now = ist(self.clock.now())
            nxt = floor_5m(now) + INTERVAL + timedelta(seconds=self.delay_seconds)
            await asyncio.sleep(max(1.0, (nxt - now).total_seconds()))
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001
                log.exception("signal run failed")
                self.state["last_error"] = str(exc)
            self.notify()

    # ---------------------------------------------------------------- helpers
    def internal_indicators(self) -> list[dict]:
        return [i for i in self.db.get_setting("indicators", []) if i.get("internal") in STRATEGIES]

    def in_session(self, now: datetime) -> bool:
        n = ist(now)
        if n.weekday() >= 5:
            return False
        first_close = n.replace(hour=SESSION_OPEN[0], minute=SESSION_OPEN[1] + 5, second=0, microsecond=0)
        last_close = n.replace(hour=SESSION_CLOSE[0], minute=SESSION_CLOSE[1], second=59, microsecond=0)
        return first_close <= n <= last_close + timedelta(minutes=1)

    async def _fetch(self, token, start, end, interval) -> list[Candle]:
        return await asyncio.to_thread(self.source.fetch, token, start, end, interval)

    async def today_breadth(self, now: datetime) -> dict:
        """Heavyweight breadth for today's completed 15-minute blocks (8 small requests); {} on failure."""
        from .breadth import fetch_breadth

        start = ist(now).replace(hour=9, minute=15, second=0, microsecond=0)
        try:
            return await asyncio.to_thread(fetch_breadth, self.source, start, now)
        except Exception as exc:  # noqa: BLE001
            self.state["last_error"] = f"heavyweight breadth unavailable: {type(exc).__name__}"
            return {}

    # strategies that are not filtered by the VIX floor (the owner's daily levels)
    VIX_EXEMPT = frozenset({"lvl_brk"})
    VIX_TOKEN = 264969

    async def vix_open(self, now: datetime) -> float | None:
        """India VIX at today's open (first 5-minute candle), fetched once a day; None if unavailable."""
        today = ist(now).date()
        cache = getattr(self, "_vix_cache", None)
        if cache and cache[0] == today and cache[1] is not None:
            return cache[1]
        start = ist(now).replace(hour=9, minute=15, second=0, microsecond=0)
        try:
            rows = await self._fetch(self.VIX_TOKEN, start, now, "5minute")
        except Exception:  # noqa: BLE001
            rows = []
        v = float(sorted(rows, key=lambda c: c.start)[0].open) if rows else None
        self._vix_cache = (today, v)
        self.state["vix_open"] = v
        return v

    async def vix_allows(self, strategy_key: str, now: datetime) -> bool:
        """VIX floor from Settings (0 = off): no auto-strategy entries on days when India VIX opened below it."""
        floor = float(self.db.get_setting("min_vix", 0) or 0)
        if floor <= 0 or strategy_key in self.VIX_EXEMPT:
            return True
        v = await self.vix_open(now)
        if v is None:
            self.state["last_error"] = "India VIX not available: VIX floor blocks auto-strategy entries"
            return False
        if v < floor:
            self.state["vix_blocked"] = f"VIX {v:.2f} < {floor:g}"
            return False
        return True

    async def prev_day_map(self, today: date) -> dict[date, DayHLC]:
        if self._daily_cache is None or self._daily_cache[0] != today:
            now = self.clock.now()
            days = await self._fetch(NIFTY_SPOT_TOKEN, now - timedelta(days=self.lookback_days + 10), now, "day")
            self._daily_cache = (today, days)
        days = sorted(self._daily_cache[1], key=lambda c: c.start)
        out: dict[date, DayHLC] = {}
        for i in range(1, len(days)):
            out[days[i].start.astimezone(IST).date()] = DayHLC(days[i - 1].high, days[i - 1].low, days[i - 1].close)
        # today's previous day = last completed daily candle before today
        before = [d for d in days if d.start.astimezone(IST).date() < today]
        if before:
            out[today] = DayHLC(before[-1].high, before[-1].low, before[-1].close)
        return out

    # ---------------------------------------------------------------- one evaluation
    async def run_once(self) -> list[int]:
        """Evaluate the latest completed candle. Returns ids of queued events."""
        now = self.clock.now()
        if self.source is None or not self.in_session(now):
            return []
        indicators = [i for i in self.internal_indicators() if i.get("enabled")]
        self.state["last_run"] = to_iso(now)
        if not indicators:
            self.state["last_error"] = None
            return []
        expected = floor_5m(now) - INTERVAL  # start of the candle that just closed
        # fetch enough history for the strategy that needs the most; each one gets only its own window below
        lookbacks = {i["internal"]: max(self.lookback_days, STRATEGIES[i["internal"]].lookback_days)
                     for i in indicators}
        fetch_days = max(lookbacks.values())
        candles: list[Candle] = []
        for attempt in range(self.retries):
            start = now - timedelta(days=fetch_days)
            rows = await self._fetch(NIFTY_SPOT_TOKEN, start, now, "5minute")
            candles = sorted((c for c in rows if c.start + INTERVAL <= ist(self.clock.now())), key=lambda c: c.start)
            if candles and ist(candles[-1].start) >= expected:
                break
            if attempt < self.retries - 1:
                await asyncio.sleep(self.retry_seconds)
        if not candles or ist(candles[-1].start) != expected:
            got = ist(candles[-1].start).strftime("%H:%M") if candles else "none"
            self.state["last_error"] = f"latest candle not available yet (expected {expected:%H:%M}, got {got})"
            return []
        self.state["last_candle"] = ist(candles[-1].start).strftime("%d-%b %H:%M")
        self.state["last_error"] = None
        ctx = {"prev_day": await self.prev_day_map(ist(now).date()),
               "daily_levels": self.db.get_setting("daily_levels", []) or []}
        if any("hw" in STRATEGIES[i["internal"]].needs for i in indicators):
            ctx["hw"] = await self.today_breadth(now)
        queued = []
        for indc in indicators:
            sd = STRATEGIES[indc["internal"]]
            since = now - timedelta(days=lookbacks[indc["internal"]])
            own = [c for c in candles if c.start >= since]
            if len(own) < sd.min_candles:
                self.state["last_error"] = f"{indc['name']}: only {len(own)} candles (needs {sd.min_candles})"
                continue
            states = sd.fn(own, ctx)
            sig = entry_signal(states)
            if not sig:
                continue
            side = "C" if sig > 0 else "P"
            if side not in indc.get("sides", []):
                continue
            if not await self.vix_allows(indc["internal"], now):
                continue
            eid = self.queue_alert(indc["name"], indc["internal"], side, candles[-1])
            if eid:
                queued.append(eid)
        if queued:
            self.state["last_signal"] = f"{len(queued)} at {ist(candles[-1].start) + INTERVAL:%H:%M}"
            if self.wake is not None:
                self.wake.set()
            self.notify()
        return queued

    def queue_alert(self, indicator: str, strategy: str, side: str, candle: Candle) -> int | None:
        ts = ist(candle.start)
        key = hashlib.sha256(f"internal|{indicator}|{side}|{ts.isoformat()}".encode()).hexdigest()
        payload = json.dumps({"strategy": strategy, "candle_start": ts.isoformat(), "close": candle.close,
                              "side": side})
        try:
            cur = self.db.execute(
                """INSERT INTO events(source, indicator, side, received_at, dedup_key, raw_payload, signal_time_raw,
                       scan_name, stocks, trigger_prices, status)
                   VALUES ('internal', ?, ?, ?, ?, ?, ?, ?, 'NIFTY', ?, 'QUEUED')""",
                (indicator, side, to_iso(self.clock.now()), key, payload,
                 (ts + INTERVAL).strftime("%H:%M"), strategy, f"{candle.close:.2f}"),
            )
        except sqlite3.IntegrityError:
            return None  # already queued (restart or duplicate run)
        log.info("internal signal %s %s at candle %s close %.2f", indicator, side, ts, candle.close)
        return cur.lastrowid

    def status(self) -> dict:
        s = dict(self.state)
        s["strategies"] = [i["name"] for i in self.internal_indicators() if i.get("enabled")]
        return s

