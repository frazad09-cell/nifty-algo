"""Market data: a quote cache that drops duplicate/out-of-order ticks, a deterministic replay feed,
and a read-only Kite WebSocket (KiteTicker) adapter in full mode (LTP + average traded price)."""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Iterable

log = logging.getLogger("nifty.marketdata")


@dataclass(frozen=True)
class Tick:
    instrument_token: int
    ltp: Decimal
    atp: Decimal | None
    exchange_ts: datetime | None
    received_at: datetime


class QuoteCache:
    def __init__(self) -> None:
        self._latest: dict[int, Tick] = {}

    def update(self, tick: Tick) -> bool:
        """Store the tick. Returns False for duplicates and out-of-order ticks."""
        prev = self._latest.get(tick.instrument_token)
        if prev is not None and tick.exchange_ts and prev.exchange_ts:
            if tick.exchange_ts < prev.exchange_ts:
                return False
            if (
                tick.exchange_ts == prev.exchange_ts
                and tick.ltp == prev.ltp
                and tick.atp == prev.atp
            ):
                return False
        self._latest[tick.instrument_token] = tick
        return True

    def latest(self, token: int) -> Tick | None:
        return self._latest.get(token)

    def fresh(self, token: int, now: datetime, max_age_s: float) -> Tick | None:
        t = self._latest.get(token)
        if t is None:
            return None
        if (now - t.received_at).total_seconds() > max_age_s:
            return None
        return t


class MarketFeed:
    """Base feed. Ticks are delivered to the engine through an asyncio queue."""

    name = "base"

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Tick] | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.subscribed: set[int] = set()
        self.connected = False
        self.last_error: str | None = None
        self.last_tick_at: datetime | None = None

    def attach(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        self.loop = loop
        self.queue = queue

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    def subscribe(self, tokens: Iterable[int]) -> None:
        self.subscribed.update(int(t) for t in tokens)

    def unsubscribe(self, tokens: Iterable[int]) -> None:
        for t in tokens:
            self.subscribed.discard(int(t))

    def emit(self, tick: Tick) -> None:
        """Thread-safe hand-off into the engine loop."""
        self.last_tick_at = tick.received_at
        if self.queue is None or self.loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.queue.put_nowait(tick)
        else:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, tick)

    def status(self) -> dict:
        return {
            "feed": self.name,
            "connected": self.connected,
            "subscribed": len(self.subscribed),
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_error": self.last_error,
        }


class ManualFeed(MarketFeed):
    """Tests push ticks directly."""

    name = "manual"


class ReplayFeed(MarketFeed):
    """Deterministic demo feed. The spot walks a fixed path; each subscribed option follows a
    fixed premium path that starts when it is first subscribed. Same script, same results."""

    name = "replay"

    SPOT_PATH = [Decimal("24012.35"), Decimal("24018.10"), Decimal("24009.80"), Decimal("24021.55")]
    # premium path relative to the start premium (multipliers), designed to walk every milestone:
    # entry -> +500 -> +1000 -> +1500 -> +2000 (target) for a 65-lot at ~120 premium.
    OPTION_PATH = [
        "1.000", "1.010", "1.035", "1.066", "1.050", "1.140", "1.110",
        "1.200", "1.190", "1.260", "1.240",
    ]

    def __init__(
        self, spot_token: int, clock: Callable[[], datetime], interval_s: float = 1.0,
        start_premium: Decimal = Decimal("120"),
    ) -> None:
        super().__init__()
        self.spot_token = spot_token
        self.clock = clock
        self.interval_s = interval_s
        self.start_premium = start_premium
        self._task: asyncio.Task | None = None
        self._step: dict[int, int] = {}
        self._spot_step = 0

    async def start(self) -> None:
        self.connected = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self.connected = False
        if self._task:
            self._task.cancel()

    def subscribe(self, tokens: Iterable[int]) -> None:
        for t in tokens:
            self._step.setdefault(int(t), 0)
        super().subscribe(tokens)

    def next_ticks(self) -> list[Tick]:
        now = self.clock()
        ticks = [
            Tick(self.spot_token, self.SPOT_PATH[self._spot_step % len(self.SPOT_PATH)], None,
                 now, now)
        ]
        self._spot_step += 1
        for token in sorted(self.subscribed):
            if token == self.spot_token:
                continue
            i = self._step.get(token, 0)
            mult = Decimal(self.OPTION_PATH[min(i, len(self.OPTION_PATH) - 1)])
            ltp = (self.start_premium * mult).quantize(Decimal("0.05"))
            atp = (self.start_premium * (Decimal("1") + (mult - 1) / 2)).quantize(Decimal("0.05"))
            ticks.append(Tick(token, ltp, atp, now, now))
            self._step[token] = i + 1
        return ticks

    async def _run(self) -> None:
        while True:
            for t in self.next_ticks():
                self.emit(t)
            await asyncio.sleep(self.interval_s)


class KiteFeed(MarketFeed):
    """Read-only Kite WebSocket. One connection; subscriptions are re-sent on every reconnect."""

    name = "kite"

    def __init__(self, api_key: str, access_token_getter: Callable[[], str | None]) -> None:
        super().__init__()
        self.api_key = api_key
        self.access_token_getter = access_token_getter
        self.ticker = None
        self._lock = threading.Lock()

    async def start(self) -> None:
        token = self.access_token_getter()
        if not token:
            self.last_error = "No Kite access token. Log in to Kite from the dashboard."
            self.connected = False
            return
        from kiteconnect import KiteTicker

        if self.ticker is not None:
            try:
                self.ticker.close()
            except Exception:  # noqa: BLE001
                pass
        kt = KiteTicker(self.api_key, token, reconnect=True, reconnect_max_tries=300,
                        reconnect_max_delay=30)
        kt.on_ticks = self._on_ticks
        kt.on_connect = self._on_connect
        kt.on_close = self._on_close
        kt.on_error = self._on_error
        kt.on_reconnect = lambda ws, attempts: log.warning("kite reconnect attempt %s", attempts)
        self.ticker = kt
        kt.connect(threaded=True)

    async def stop(self) -> None:
        if self.ticker is not None:
            try:
                self.ticker.close()
            except Exception:  # noqa: BLE001
                pass
        self.connected = False

    def subscribe(self, tokens: Iterable[int]) -> None:
        tokens = [int(t) for t in tokens]
        super().subscribe(tokens)
        with self._lock:
            if self.ticker is not None and self.connected and tokens:
                self.ticker.subscribe(tokens)
                self.ticker.set_mode(self.ticker.MODE_FULL, tokens)

    def _on_connect(self, ws, response) -> None:
        self.connected = True
        self.last_error = None
        tokens = sorted(self.subscribed)
        if tokens:
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
        log.info("kite websocket connected; %d tokens", len(tokens))

    def _on_close(self, ws, code, reason) -> None:
        self.connected = False
        self.last_error = f"closed {code}: {reason}"

    def _on_error(self, ws, code, reason) -> None:
        self.last_error = f"error {code}: {reason}"

    def _on_ticks(self, ws, ticks: list[dict]) -> None:
        now = datetime.now(timezone.utc)
        for raw in ticks:
            tick = parse_kite_tick(raw, now)
            if tick is not None:
                self.emit(tick)


def parse_kite_tick(raw: dict, received_at: datetime) -> Tick | None:
    ltp = raw.get("last_price")
    if ltp is None:
        return None
    atp = raw.get("average_traded_price")
    ts = raw.get("exchange_timestamp") or raw.get("last_trade_time")
    if isinstance(ts, datetime) and ts.tzinfo is None:
        # kiteconnect builds these with datetime.fromtimestamp(epoch): naive, in the SERVER's
        # local time zone (UTC on EC2). .timestamp() on a naive value reverses exactly that.
        ts = datetime.fromtimestamp(ts.timestamp(), tz=timezone.utc)
    return Tick(
        instrument_token=int(raw["instrument_token"]),
        ltp=Decimal(str(ltp)),
        atp=Decimal(str(atp)) if atp not in (None, 0) else None,
        exchange_ts=ts.astimezone(timezone.utc) if isinstance(ts, datetime) else None,
        received_at=received_at,
    )
