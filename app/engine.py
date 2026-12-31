"""Trading engine: turns queued alerts into positions, applies the stop/target rules on every fresh
tick, and exits exactly once. Paper mode simulates every fill; live mode sends orders for one
Zerodha account through app.broker.KiteBroker.

Concurrency model: one asyncio loop owns all decisions. Ticks are applied one at a time, and every
state change is a guarded UPDATE (WHERE status=...), so duplicate or simultaneous events cannot
open two positions on one contract or close one twice."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable

from . import strategy
from .broker import Broker, OrderState
from .clock import Clock, from_iso, ist, to_iso
from .config import Settings
from .db import Database
from .instruments import NIFTY_SPOT_TOKEN, InstrumentResolver, ResolutionError
from .market_data import MarketFeed, QuoteCache, Tick
from .notify import entry_text, exit_text

log = logging.getLogger("nifty.engine")

ACTIVE = ("PENDING", "OPEN", "EXITING")


def D(value) -> Decimal | None:
    return None if value is None or value == "" else Decimal(str(value))


def S(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


class Engine:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        clock: Clock,
        feed: MarketFeed,
        resolver: InstrumentResolver,
        broker: Broker | None = None,
        notify: Callable[[], None] | None = None,
        poll_interval: float = 0.25,
        notifier=None,
    ) -> None:
        if settings.is_live and broker is None:
            raise RuntimeError("live mode requires a broker")
        if not settings.is_live:
            broker = None  # paper mode can never send an order
        self.db = db
        self.settings = settings
        self.clock = clock
        self.feed = feed
        self.resolver = resolver
        self.broker = broker
        self.notify = notify or (lambda: None)
        self.notifier = notifier  # phone messages (WhatsApp/Telegram); None = off
        self.poll_interval = poll_interval
        self.quotes = QuoteCache()
        self.ticks: asyncio.Queue[Tick] = asyncio.Queue()
        self.wake = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._bg: set[asyncio.Task] = set()
        self._busy: set[tuple[str, int]] = set()
        self._last_reconcile: float = 0.0

    @property
    def mode(self) -> str:
        return "live" if self.settings.is_live else "paper"

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.feed.attach(loop, self.ticks)
        self.recover()
        self.feed.subscribe([NIFTY_SPOT_TOKEN])
        await self.feed.start()
        self._tasks = [
            asyncio.create_task(self._tick_loop(), name="ticks"),
            asyncio.create_task(self._queue_loop(), name="queue"),
            asyncio.create_task(self._housekeeping_loop(), name="housekeeping"),
        ]
        self.resume_live_work()

    async def stop(self) -> None:
        for t in self._tasks + list(self._bg):
            t.cancel()
        await asyncio.gather(*self._tasks, *self._bg, return_exceptions=True)
        await self.feed.stop()

    def spawn(self, coro, key: tuple[str, int] | None = None) -> asyncio.Task | None:
        if key is not None:
            if key in self._busy:
                coro.close()
                return None
            self._busy.add(key)

        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("background task %s failed", key)
            finally:
                if key is not None:
                    self._busy.discard(key)

        task = asyncio.create_task(runner())
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    async def idle(self) -> None:
        """Test helper: wait until queued ticks and background tasks are drained."""
        for _ in range(200):
            await asyncio.sleep(0)
            if self.ticks.empty() and not self._bg:
                return
            if self._bg:
                await asyncio.gather(*list(self._bg), return_exceptions=True)

    # ------------------------------------------------------------------ helpers
    def now(self) -> datetime:
        return self.clock.now()

    def plog(self, pid: int, kind: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO position_log(position_id, at, kind, detail) VALUES (?,?,?,?)",
            (pid, to_iso(self.now()), kind, detail),
        )

    def position(self, pid: int) -> dict:
        row = self.db.one("SELECT * FROM positions WHERE id=?", (pid,))
        if row is None:
            raise KeyError(pid)
        return row

    def tick_is_stale(self, tick: Tick) -> bool:
        limit = self.settings.quote_stale_seconds
        if (self.now() - tick.received_at).total_seconds() > limit:
            return True
        if tick.exchange_ts and (tick.received_at - tick.exchange_ts).total_seconds() > limit:
            return True
        return False

    def fresh_quote(self, token: int) -> Tick | None:
        t = self.quotes.fresh(token, self.now(), self.settings.quote_stale_seconds)
        if t is None or self.tick_is_stale(t):
            return None
        return t

    async def wait_fresh(self, token: int, seconds: float, after: datetime | None = None) -> Tick | None:
        deadline = time.monotonic() + seconds
        while True:
            t = self.fresh_quote(token)
            if t is not None and t.ltp > 0 and (after is None or t.received_at >= after):
                return t
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(self.poll_interval)

    def trail_state(self, p: dict) -> strategy.TrailState:
        return strategy.TrailState(
            peak_pnl=D(p["peak_pnl"]) or Decimal("0"),
            stop_price=D(p["stop_price"]),
            stop_floor=D(p["stop_floor"]),
            display_target=D(p["display_target"]) or strategy.INITIAL_TARGET,
        )

    # ------------------------------------------------------------------ risk
    def today_bounds(self) -> tuple[str, str]:
        n = ist(self.now())
        start = n.replace(hour=0, minute=0, second=0, microsecond=0)
        return to_iso(start), to_iso(start + timedelta(days=1))

    def realized_today(self, indicator: str | None = None) -> Decimal:
        lo, hi = self.today_bounds()
        sql = "SELECT realized_pnl FROM positions WHERE status='CLOSED' AND exit_time>=? AND exit_time<?"
        args: list = [lo, hi]
        if indicator is not None:
            sql += " AND indicator=?"
            args.append(indicator)
        return sum((D(r["realized_pnl"]) or Decimal(0) for r in self.db.all(sql, args)), Decimal(0))

    def entry_block_reason(self, indicator: str | None = None) -> str | None:
        """Global blocks first, then the per-strategy limits for `indicator`."""
        if self.db.get_setting("kill_switch", False):
            return "KILL_SWITCH"
        n = ist(self.now())
        if self.settings.enforce_market_hours:
            if n.weekday() >= 5:
                return "MARKET_CLOSED"
            if not (self.settings.entry_start <= n.time() < self.settings.entry_end):
                return "OUTSIDE_ENTRY_WINDOW"
        total_cap = self.settings.max_daily_loss_total
        if total_cap > 0 and self.realized_today() <= -total_cap:
            return "MAX_DAILY_LOSS_TOTAL"
        if indicator is None:
            return None
        lo, hi = self.today_bounds()
        trades = self.db.one(
            "SELECT COUNT(*) AS n FROM positions WHERE indicator=? AND created_at>=? AND created_at<? "
            "AND status!='FAILED'",
            (indicator, lo, hi),
        )["n"]
        if trades >= self.settings.max_trades_per_day:
            return "MAX_TRADES_PER_DAY"
        if self.realized_today(indicator) <= -self.settings.max_daily_loss:
            return "MAX_DAILY_LOSS"
        cool = self.settings.cooldown_after_loss_min
        if cool > 0:
            last = self.db.one(
                "SELECT exit_time FROM positions WHERE indicator=? AND status='CLOSED' AND exit_time>=? "
                "AND CAST(realized_pnl AS REAL) < 0 ORDER BY exit_time DESC LIMIT 1",
                (indicator, lo),
            )
            if last and self.now() < from_iso(last["exit_time"]) + timedelta(minutes=cool):
                return "COOLDOWN_AFTER_LOSS"
        return None

    # ------------------------------------------------------------------ alert queue
    async def _queue_loop(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            await self.process_queue()

    async def process_queue(self) -> None:
        while True:
            ev = self.db.one("SELECT * FROM events WHERE status='QUEUED' ORDER BY id LIMIT 1")
            if ev is None:
                return
            claimed = self.db.execute(
                "UPDATE events SET status='PROCESSING' WHERE id=? AND status='QUEUED'", (ev["id"],)
            ).rowcount
            if claimed:
                try:
                    await self.handle_event(ev)
                except Exception as exc:  # noqa: BLE001
                    log.exception("event %s failed", ev["id"])
                    self.finish_event(ev["id"], "ERROR", error=str(exc))
                self.notify()

    def finish_event(self, eid: int, outcome: str, error: str | None = None,
                     position_id: int | None = None) -> None:
        self.db.execute(
            "UPDATE events SET status='DONE', outcome=?, error=?, position_id=?, processed_at=? WHERE id=?",
            (outcome, error, position_id, to_iso(self.now()), eid),
        )

    async def handle_event(self, ev: dict) -> None:
        block = self.entry_block_reason(ev["indicator"])
        if block:
            self.finish_event(ev["id"], f"BLOCKED_{block}")
            return
        spot = await self.wait_fresh(NIFTY_SPOT_TOKEN, self.settings.spot_wait_seconds)
        if spot is None:
            last = self.quotes.latest(NIFTY_SPOT_TOKEN)
            detail = "no tick received" if last is None else (
                f"last tick {int((self.now() - last.received_at).total_seconds())}s ago, "
                f"exchange time {int((last.received_at - last.exchange_ts).total_seconds()) if last.exchange_ts else '?'}s behind")
            self.finish_event(ev["id"], "ERROR", error=f"no fresh NIFTY spot price ({detail})")
            return
        expiry = self.db.get_setting("option_expiry", self.settings.option_expiry) or None
        strike_raw = self.db.get_setting(
            "option_strike", S(self.settings.option_strike) if self.settings.option_strike else None
        )
        lots = int(self.db.get_setting("lots", self.settings.lots))
        try:
            # the Kite instrument dump is large: load it off the event loop
            await asyncio.to_thread(self.resolver.ensure_loaded, ist(self.now()).date())
        except Exception as exc:  # noqa: BLE001
            self.finish_event(ev["id"], "CONTRACT_ERROR", error=f"instrument download failed: {exc}")
            return
        try:
            inst = self.resolver.resolve(
                ev["side"], spot.ltp, ist(self.now()), expiry, D(strike_raw) if strike_raw else None,
                roll_days=self.settings.roll_expiry_days,
            )
        except ResolutionError as exc:
            self.finish_event(ev["id"], "CONTRACT_ERROR", error=str(exc))
            return

        now = to_iso(self.now())
        try:
            with self.db.transaction() as conn:
                active = "status IN ('PENDING','OPEN','EXITING')"
                # live: one real position per contract across strategies; paper: per strategy
                same_sql = f"SELECT id FROM positions WHERE instrument_token=? AND {active}"
                same_args: list = [inst.instrument_token]
                if not self.settings.is_live:
                    same_sql += " AND indicator=?"
                    same_args.append(ev["indicator"])
                active_same = conn.execute(same_sql, same_args).fetchone()
                if active_same:
                    raise _Skip("SKIPPED_ACTIVE_POSITION", active_same[0])
                n_strategy = conn.execute(
                    f"SELECT COUNT(*) FROM positions WHERE indicator=? AND {active}", (ev["indicator"],)
                ).fetchone()[0]
                if n_strategy >= self.settings.max_open_positions:
                    raise _Skip("BLOCKED_MAX_OPEN_POSITIONS", None)
                n_total = conn.execute(f"SELECT COUNT(*) FROM positions WHERE {active}").fetchone()[0]
                if n_total >= self.settings.max_open_total:
                    raise _Skip("BLOCKED_MAX_OPEN_TOTAL", None)
                cur = conn.execute(
                    """INSERT INTO positions(event_id, mode, source, indicator, exchange, tradingsymbol,
                        instrument_token, expiry, strike, option_type, lot_size, tick_size, lots, quantity,
                        spot_at_signal, status, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'PENDING', ?, ?)""",
                    (ev["id"], self.mode, ev["source"], ev["indicator"], inst.exchange,
                     inst.tradingsymbol, inst.instrument_token, inst.expiry.isoformat(),
                     S(inst.strike), inst.option_type, inst.lot_size, S(inst.tick_size), lots,
                     lots * inst.lot_size, S(spot.ltp), now, now),
                )
                pid = cur.lastrowid
        except _Skip as skip:
            self.finish_event(ev["id"], skip.outcome, position_id=skip.pid)
            return
        except sqlite3.IntegrityError:
            self.finish_event(ev["id"], "SKIPPED_ACTIVE_POSITION")
            return

        self.plog(pid, "CREATED", f"{inst.tradingsymbol} qty={lots * inst.lot_size} spot={spot.ltp}")
        self.finish_event(ev["id"], "POSITION_CREATED", position_id=pid)
        self.feed.subscribe([inst.instrument_token])
        if self.settings.is_live:
            self.spawn(self.live_entry(pid), ("entry", pid))

    # ------------------------------------------------------------------ ticks
    async def _tick_loop(self) -> None:
        while True:
            tick = await self.ticks.get()
            try:
                await self.apply_tick(tick)
            except Exception:  # noqa: BLE001
                log.exception("tick handling failed")

    async def apply_tick(self, tick: Tick) -> None:
        if not self.quotes.update(tick):
            return  # duplicate or out-of-order
        if self.tick_is_stale(tick):
            return
        rows = self.db.all(
            "SELECT * FROM positions WHERE instrument_token=? AND status IN ('PENDING','OPEN')",
            (tick.instrument_token,),
        )
        for p in rows:
            if p["status"] == "PENDING" and p["mode"] == "paper":
                self.paper_try_entry(p, tick)
            elif p["status"] == "OPEN":
                self.on_open_tick(p, tick)
        if rows:
            self.notify()

    def stop_pct_for(self, indicator: str | None) -> Decimal:
        """Initial stop % for a strategy: its own value from Settings if set, else INITIAL_STOP_PCT."""
        for ind in self.db.get_setting("indicators", []) or []:
            if ind.get("name") == indicator and ind.get("stop_pct"):
                try:
                    v = D(ind["stop_pct"])
                    if Decimal("1") <= v <= Decimal("100"):
                        return v
                except Exception:  # noqa: BLE001
                    break
        return self.settings.initial_stop_pct

    def paper_try_entry(self, p: dict, tick: Tick) -> None:
        """Fill a paper entry on the first fresh tick after the signal. By default at the LTP (what a live order
        would pay now); PAPER_ENTRY_PRICE=atp uses the day's average traded price instead."""
        created = from_iso(p["created_at"])
        price = tick.atp if self.settings.paper_entry_price == "atp" else tick.ltp
        if price is None or price <= 0 or tick.received_at < created:
            return
        self.mark_open(p, price, p["quantity"], tick.received_at)

    def mark_open(self, p: dict, entry: Decimal, qty: int, at: datetime,
                  entry_order_id: str | None = None) -> strategy.TrailState | None:
        tick_size = D(p["tick_size"])
        st = strategy.initial_state(entry, tick_size, self.stop_pct_for(p.get("indicator")))
        n = self.db.execute(
            """UPDATE positions SET status='OPEN', entry_price=?, entry_time=?, quantity=?, ltp=?, ltp_time=?,
                   peak_pnl='0', stop_price=?, stop_floor=NULL, display_target=?, updated_at=?,
                   entry_order_id=COALESCE(?, entry_order_id), version=version+1
               WHERE id=? AND status='PENDING'""",
            (S(entry), to_iso(at), qty, S(entry), to_iso(at), S(st.stop_price),
             S(st.display_target), to_iso(self.now()), entry_order_id, p["id"]),
        ).rowcount
        if n:
            self.plog(p["id"], "ENTRY", f"price={entry} qty={qty} stop={st.stop_price}")
            # several strategies often buy the same contract within minutes; the group sees no strategy names,
            # so send one message per contract per 30 minutes
            sym = p.get("tradingsymbol")
            last = self.__dict__.setdefault("_entry_msgs", {})
            prev_at = last.get(sym)
            if prev_at is None or abs((at - prev_at).total_seconds()) >= 30 * 60:
                last[sym] = at
                if len(last) > 200:
                    last.clear()
                    last[sym] = at
                self._phone(entry_text, p, entry, qty, st.stop_price, ist(at).strftime("%H:%M"))
            return st
        return None

    def on_open_tick(self, p: dict, tick: Tick) -> None:
        if p["mode"] == "live" and not self.settings.is_live:
            if not p["needs_attention"]:
                self.attention(p["id"], "LIVE position but app runs in PAPER mode: manage it in Kite")
            return
        entry = D(p["entry_price"])
        qty = int(p["quantity"])
        tick_size = D(p["tick_size"])
        before = self.trail_state(p)
        ev = strategy.evaluate(before, entry, qty, tick.ltp, tick_size)
        self.db.execute(
            """UPDATE positions SET ltp=?, ltp_time=?, peak_pnl=?, stop_price=?, stop_floor=?,
                   display_target=?, updated_at=?, version=version+1
               WHERE id=? AND status='OPEN' AND version=?""",
            (S(tick.ltp), to_iso(tick.received_at), S(ev.state.peak_pnl), S(ev.state.stop_price),
             S(ev.state.stop_floor), S(ev.state.display_target), to_iso(self.now()), p["id"],
             p["version"]),
        )
        if ev.stop_changed:
            self.plog(p["id"], "STOP_RAISED",
                      f"stop={ev.state.stop_price} floor={ev.state.stop_floor} peak={ev.state.peak_pnl}")
            if self.settings.is_live and p["mode"] == "live":
                self.spawn(self.live_sync_stop(p["id"]), ("stop", p["id"]))
        if ev.exit_reason is None:
            return
        if p["mode"] == "paper":
            self.close(p["id"], tick.ltp, tick.received_at, ev.exit_reason)
        elif ev.exit_reason == strategy.EXIT_TARGET:
            self.spawn(self.live_exit(p["id"], strategy.EXIT_TARGET), ("exit", p["id"]))
        else:
            self.spawn(self.live_watch_stop(p["id"]), ("watch", p["id"]))

    def _phone(self, make, *args) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.send(make(*args), ack=True)
        except Exception:  # noqa: BLE001  - a message must never break trading
            log.exception("notification text failed")

    def close(self, pid: int, exit_price: Decimal, at: datetime, reason: str,
              exit_order_id: str | None = None) -> bool:
        p = self.position(pid)
        entry = D(p["entry_price"])
        qty = int(p["quantity"])
        pnl = strategy.gross_pnl(entry, exit_price, qty)
        n = self.db.execute(
            """UPDATE positions SET status='CLOSED', exit_price=?, exit_time=?, exit_reason=?, realized_pnl=?,
                   ltp=?, ltp_time=?, exit_order_id=COALESCE(?, exit_order_id), updated_at=?, version=version+1
               WHERE id=? AND status IN ('OPEN','EXITING')""",
            (S(exit_price), to_iso(at), reason, S(pnl), S(exit_price), to_iso(at), exit_order_id,
             to_iso(self.now()), pid),
        ).rowcount
        if n:
            self.plog(pid, "EXIT", f"reason={reason} price={exit_price} pnl={pnl}")
            # owner's choice: the group gets BUY messages (with the target price) only; exits only with NOTIFY_EXITS
            if reason == "TARGET" and getattr(self.settings, "notify_exits", False):
                self._phone(exit_text, p, exit_price, pnl, reason, ist(at).strftime("%H:%M"))
            self.feed.unsubscribe([p["instrument_token"]])
            self.notify()
        return bool(n)

    def fail(self, pid: int, error: str) -> None:
        n = self.db.execute(
            "UPDATE positions SET status='FAILED', error=?, updated_at=?, version=version+1 "
            "WHERE id=? AND status='PENDING'",
            (error, to_iso(self.now()), pid),
        ).rowcount
        if n:
            self.plog(pid, "FAILED", error)
            self.notify()

    def attention(self, pid: int, message: str) -> None:
        self.db.execute("UPDATE positions SET needs_attention=?, updated_at=? WHERE id=?",
                        (message, to_iso(self.now()), pid))
        self.plog(pid, "ATTENTION", message)
        log.error("position %s needs attention: %s", pid, message)
        if self.notifier is not None and getattr(self.settings, "notify_attention", False):
            self.notifier.send(f"⚠️ ATTENTION position {pid}: {message}", ack=True)
        self.notify()

    # ------------------------------------------------------------------ housekeeping
    async def _housekeeping_loop(self) -> None:
        while True:
            try:
                await self.housekeeping()
            except Exception:  # noqa: BLE001
                log.exception("housekeeping failed")
            await asyncio.sleep(1)

    async def housekeeping(self) -> None:
        now = self.now()
        # paper entries that never saw a qualifying ATP tick
        for p in self.db.all("SELECT * FROM positions WHERE status='PENDING' AND mode='paper'"):
            if (now - from_iso(p["created_at"])).total_seconds() > self.settings.entry_timeout_seconds:
                self.fail(p["id"], "ENTRY_TIMEOUT: no fresh positive price tick")
        # end-of-day square off
        n = ist(now)
        if self.settings.enforce_market_hours and n.weekday() < 5 and n.time() >= self.settings.square_off:
            for p in self.db.all("SELECT * FROM positions WHERE status='OPEN'"):
                await self.exit_position(p["id"], "SQUARE_OFF")
        if self.settings.is_live and time.monotonic() - self._last_reconcile >= 5:
            self._last_reconcile = time.monotonic()
            await self.reconcile_live()
        if self.db.one("SELECT 1 AS x FROM events WHERE status='QUEUED' LIMIT 1"):
            self.wake.set()

    async def exit_position(self, pid: int, reason: str) -> None:
        """Manual close, kill-switch flatten or square-off."""
        p = self.position(pid)
        if p["status"] == "PENDING":
            if p["mode"] == "paper":
                self.fail(pid, f"CANCELLED_{reason}")
            return
        if p["status"] != "OPEN":
            return
        if p["mode"] == "live" and not self.settings.is_live:
            self.attention(pid, "LIVE position but app runs in PAPER mode: close it in Kite")
            return
        if p["mode"] == "paper":
            q = self.quotes.latest(p["instrument_token"])
            price = q.ltp if q else D(p["ltp"]) or D(p["entry_price"])
            at = q.received_at if q else self.now()
            self.close(pid, price, at, reason)
        else:
            self.spawn(self.live_exit(pid, reason), ("exit", pid))

    async def flatten_all(self, reason: str = "KILL_SWITCH") -> None:
        for p in self.db.all("SELECT * FROM positions WHERE status IN ('PENDING','OPEN')"):
            await self.exit_position(p["id"], reason)

    # ------------------------------------------------------------------ recovery
    def recover(self) -> None:
        # alerts that were mid-processing when the process stopped
        for ev in self.db.all("SELECT * FROM events WHERE status='PROCESSING'"):
            pos = self.db.one("SELECT id FROM positions WHERE event_id=?", (ev["id"],))
            if pos:
                self.finish_event(ev["id"], "POSITION_CREATED", position_id=pos["id"])
            else:
                self.db.execute("UPDATE events SET status='QUEUED' WHERE id=?", (ev["id"],))
        active = self.db.all("SELECT * FROM positions WHERE status IN ('PENDING','OPEN','EXITING')")
        tokens = [p["instrument_token"] for p in active]
        if tokens:
            self.feed.subscribe(tokens)
        for p in active:
            self.plog(p["id"], "RECOVERED", f"status={p['status']} stop={p['stop_price']} peak={p['peak_pnl']}")
        if self.db.one("SELECT 1 AS x FROM events WHERE status='QUEUED' LIMIT 1"):
            self.wake.set()

    def resume_live_work(self) -> None:
        if not self.settings.is_live:
            for p in self.db.all("SELECT id FROM positions WHERE mode='live' AND status IN ('PENDING','OPEN','EXITING')"):
                self.attention(p["id"], "LIVE position but app runs in PAPER mode: manage it in Kite")
            return
        for p in self.db.all("SELECT * FROM positions WHERE mode='live' AND status IN ('PENDING','OPEN','EXITING')"):
            if p["status"] == "PENDING":
                self.spawn(self.live_entry(p["id"], resume=True), ("entry", p["id"]))
            elif p["status"] == "OPEN" and not p["sl_order_id"]:
                self.spawn(self.live_place_stop(p["id"]), ("stop", p["id"]))
            elif p["status"] == "EXITING":
                self.spawn(self.live_exit(p["id"], p["exit_reason"] or "RESUMED_EXIT", resume=True),
                           ("exit", p["id"]))

    # ------------------------------------------------------------------ live orders
    async def call(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    async def wait_order(self, order_id: str, timeout: float) -> OrderState:
        deadline = time.monotonic() + timeout
        while True:
            st = await self.call(self.broker.order_state, order_id)
            if st.is_final or time.monotonic() >= deadline:
                return st
            await asyncio.sleep(self.poll_interval)

    def tag(self, kind: str, pid: int) -> str:
        return f"NA{kind}{pid}"[:20]

    async def live_entry(self, pid: int, resume: bool = False) -> None:
        p = self.position(pid)
        oid = p["entry_order_id"]
        if resume or oid == "SENDING":
            found = await self.call(self.broker.orders_by_tag, self.tag("E", pid))
            oid = found[-1].order_id if found else None
            if oid is None:
                self.fail(pid, "ENTRY_NOT_SENT (recovered after restart)")
                return
        if not oid:
            tick = await self.wait_fresh(p["instrument_token"], self.settings.entry_timeout_seconds)
            if tick is None:
                self.fail(pid, "ENTRY_TIMEOUT: no fresh option quote")
                return
            tick_size = D(p["tick_size"])
            price = strategy.round_up_tick(
                tick.ltp * (Decimal(100) + self.settings.entry_limit_buffer_pct) / Decimal(100), tick_size
            )
            self.db.execute("UPDATE positions SET entry_order_id='SENDING' WHERE id=?", (pid,))
            try:
                oid = await self.call(self.broker.place_entry, p["tradingsymbol"], p["exchange"],
                                      int(p["quantity"]), price, self.settings.product, self.tag("E", pid))
            except Exception as exc:  # noqa: BLE001
                self.db.execute("UPDATE positions SET entry_order_id=NULL WHERE id=?", (pid,))
                self.fail(pid, f"ENTRY_ORDER_ERROR: {exc}")
                return
            self.db.execute("UPDATE positions SET entry_order_id=? WHERE id=?", (oid, pid))
            self.plog(pid, "ENTRY_ORDER", f"order={oid} limit={price}")
        st = await self.wait_order(oid, self.settings.order_fill_timeout_seconds)
        if not st.is_final:
            try:
                await self.call(self.broker.cancel, oid)
            except Exception as exc:  # noqa: BLE001
                log.warning("cancel entry %s failed: %s", oid, exc)
            st = await self.wait_order(oid, self.settings.order_fill_timeout_seconds)
        if st.filled_quantity <= 0 or st.average_price is None:
            self.fail(pid, f"ENTRY_NOT_FILLED: {st.status} {st.status_message or ''}".strip())
            return
        if self.mark_open(self.position(pid), st.average_price, st.filled_quantity, self.now(), oid):
            self.notify()
            await self.live_place_stop(pid)

    def sl_limit(self, trigger: Decimal, tick_size: Decimal) -> Decimal:
        price = strategy.round_down_tick(
            trigger * (Decimal(100) - self.settings.sl_limit_buffer_pct) / Decimal(100), tick_size
        )
        return max(price, tick_size)

    async def live_place_stop(self, pid: int) -> None:
        p = self.position(pid)
        if p["status"] != "OPEN" or p["sl_order_id"]:
            return
        found = await self.call(self.broker.orders_by_tag, self.tag("S", pid))
        live_found = [o for o in found if not o.is_final or o.status == "COMPLETE"]
        if live_found:
            oid = live_found[-1].order_id
        else:
            trigger = D(p["stop_price"])
            try:
                oid = await self.call(self.broker.place_stop, p["tradingsymbol"], p["exchange"],
                                      int(p["quantity"]), trigger, self.sl_limit(trigger, D(p["tick_size"])),
                                      self.settings.product, self.tag("S", pid))
            except Exception as exc:  # noqa: BLE001
                self.attention(pid, f"SL order rejected ({exc}); exiting position")
                await self.live_exit(pid, "SL_PLACEMENT_FAILED")
                return
        self.db.execute("UPDATE positions SET sl_order_id=?, sl_order_stop=? WHERE id=?",
                        (oid, p["stop_price"], pid))
        self.plog(pid, "SL_ORDER", f"order={oid} trigger={p['stop_price']}")
        self.notify()
        # the stop may have been raised while the SL order was being placed
        await self.live_sync_stop(pid)

    async def live_sync_stop(self, pid: int) -> None:
        """Bring the resting SL order up to the stored stop. Coalesces rapid raises."""
        for _ in range(10):
            p = self.position(pid)
            if p["status"] != "OPEN" or not p["sl_order_id"]:
                return
            if D(p["sl_order_stop"]) == D(p["stop_price"]):
                return
            trigger = D(p["stop_price"])
            try:
                await self.call(self.broker.modify_stop, p["sl_order_id"], trigger,
                                self.sl_limit(trigger, D(p["tick_size"])))
            except Exception as exc:  # noqa: BLE001
                st = await self.call(self.broker.order_state, p["sl_order_id"])
                if st.status == "COMPLETE":
                    await self.live_stop_filled(pid, st)
                else:
                    self.attention(pid, f"SL modify failed: {exc}")
                return
            self.db.execute("UPDATE positions SET sl_order_stop=? WHERE id=?", (S(trigger), pid))
            self.plog(pid, "SL_MODIFIED", f"trigger={trigger}")

    async def live_stop_filled(self, pid: int, st: OrderState) -> None:
        p = self.position(pid)
        reason = strategy.stop_reason(self.trail_state(p))
        self.close(pid, st.average_price or D(p["stop_price"]), self.now(), reason, st.order_id)

    async def live_watch_stop(self, pid: int) -> None:
        """LTP crossed the stop: the exchange SL order should fill. If it has not filled after the
        grace period and the price is still through the stop, exit directly."""
        deadline = time.monotonic() + self.settings.sl_grace_seconds
        while True:
            p = self.position(pid)
            if p["status"] != "OPEN":
                return
            if p["sl_order_id"]:
                st = await self.call(self.broker.order_state, p["sl_order_id"])
                if st.status == "COMPLETE":
                    await self.live_stop_filled(pid, st)
                    return
            if time.monotonic() >= deadline:
                q = self.quotes.latest(p["instrument_token"])
                if q and q.ltp <= D(p["stop_price"]):
                    reason = strategy.stop_reason(self.trail_state(p)) + "_FALLBACK"
                    await self.live_exit(pid, reason)
                return
            await asyncio.sleep(self.poll_interval)

    async def live_exit(self, pid: int, reason: str, resume: bool = False) -> None:
        n = self.db.execute(
            "UPDATE positions SET status='EXITING', exit_reason=?, updated_at=? WHERE id=? AND status='OPEN'",
            (reason, to_iso(self.now()), pid),
        ).rowcount
        p = self.position(pid)
        if not n and not (resume and p["status"] == "EXITING"):
            return
        self.notify()
        qty = int(p["quantity"])
        sl_filled, sl_value = 0, Decimal(0)
        if p["sl_order_id"]:
            st = await self.call(self.broker.order_state, p["sl_order_id"])
            if not st.is_final:
                try:
                    await self.call(self.broker.cancel, p["sl_order_id"])
                except Exception as exc:  # noqa: BLE001
                    log.warning("cancel SL %s failed: %s", p["sl_order_id"], exc)
                st = await self.wait_order(p["sl_order_id"], self.settings.order_fill_timeout_seconds)
            if st.filled_quantity >= qty and st.average_price is not None:
                # the stop filled first; record it as the real exit
                reason = strategy.stop_reason(self.trail_state(p))
                self.close(pid, st.average_price, self.now(), reason, st.order_id)
                return
            if st.filled_quantity and st.average_price is not None:
                sl_filled, sl_value = st.filled_quantity, st.average_price * st.filled_quantity
        remaining = qty - sl_filled
        tick_size = D(p["tick_size"])
        exit_filled, exit_value, last_oid = 0, Decimal(0), None
        prior = await self.call(self.broker.orders_by_tag, self.tag("X", pid)) if resume else []
        for o in prior:
            if o.filled_quantity and o.average_price is not None:
                exit_filled += o.filled_quantity
                exit_value += o.average_price * o.filled_quantity
                last_oid = o.order_id
        for attempt in range(3):
            left = remaining - exit_filled
            if left <= 0:
                break
            q = self.quotes.latest(p["instrument_token"])
            ref = q.ltp if q else D(p["ltp"]) or D(p["entry_price"])
            buffer = self.settings.exit_limit_buffer_pct * (attempt + 1)
            price = max(strategy.round_down_tick(ref * (Decimal(100) - buffer) / Decimal(100), tick_size),
                        tick_size)
            try:
                oid = await self.call(self.broker.place_exit, p["tradingsymbol"], p["exchange"], left, price,
                                      self.settings.product, self.tag("X", pid))
            except Exception as exc:  # noqa: BLE001
                self.attention(pid, f"exit order error: {exc}")
                await asyncio.sleep(1)
                continue
            self.db.execute("UPDATE positions SET exit_order_id=? WHERE id=?", (oid, pid))
            self.plog(pid, "EXIT_ORDER", f"order={oid} qty={left} limit={price}")
            st = await self.wait_order(oid, self.settings.order_fill_timeout_seconds)
            if not st.is_final:
                try:
                    await self.call(self.broker.cancel, oid)
                except Exception:  # noqa: BLE001
                    pass
                st = await self.wait_order(oid, self.settings.order_fill_timeout_seconds)
            if st.filled_quantity and st.average_price is not None:
                exit_filled += st.filled_quantity
                exit_value += st.average_price * st.filled_quantity
                last_oid = oid
        if exit_filled < remaining:
            self.attention(pid, f"EXIT NOT FILLED: {remaining - exit_filled} qty still open. Close it in Kite.")
            return
        avg = (sl_value + exit_value) / Decimal(qty)
        self.close(pid, avg.quantize(Decimal("0.01")), self.now(), reason, last_oid)

    async def reconcile_live(self) -> None:
        for p in self.db.all("SELECT * FROM positions WHERE mode='live' AND status='OPEN' AND sl_order_id IS NOT NULL"):
            try:
                st = await self.call(self.broker.order_state, p["sl_order_id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("reconcile %s failed: %s", p["id"], exc)
                continue
            if st.status == "COMPLETE":
                await self.live_stop_filled(p["id"], st)
            elif st.status in ("CANCELLED", "REJECTED"):
                self.attention(p["id"], f"SL order {st.status}; placing a new one")
                self.db.execute("UPDATE positions SET sl_order_id=NULL WHERE id=?", (p["id"],))
                self.spawn(self.live_place_stop(p["id"]), ("stop", p["id"]))


class _Skip(Exception):
    def __init__(self, outcome: str, pid: int | None) -> None:
        super().__init__(outcome)
        self.outcome = outcome
        self.pid = pid
