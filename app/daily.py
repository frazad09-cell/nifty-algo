"""Daily Telegram/WhatsApp routine: morning brief, plan check-in reminders, missed-plan warnings,
"seen" button handling and the evening summary.

Each message is sent at most once a day (remembered in the database, so a restart does not repeat it).
Reminders after the open are sent only when today's NIFTY candles have arrived, so a market holiday stays
quiet. Weekends are skipped."""

from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import datetime, timedelta
from decimal import Decimal

from .clock import IST, ist

log = logging.getLogger("nifty.daily")

CHECKINS = ("09:45", "11:00", "12:30", "14:00")
BRIEF_AT = "08:55"
SUMMARY_AT = "15:35"
MISSED_AFTER_MIN = 10
SITE = "https://frazadnifty.duckdns.org"


def cpr(h: float, low: float, c: float) -> tuple[float, float, float]:
    p = (h + low + c) / 3
    bc = (h + low) / 2
    tc = 2 * p - bc
    return p, min(bc, tc), max(bc, tc)


class DailyRoutine:
    def __init__(self, state, interval_s: float = 20.0) -> None:
        self.st = state  # AppState: db, clock, notifier, signals, kite, strategy_stats()
        self.interval_s = interval_s
        self._task: asyncio.Task | None = None

    # ---------------------------------------------------------------- bookkeeping
    def _sent(self, day: str) -> list[str]:
        rec = self.st.db.get_setting("daily_sent", {}) or {}
        return rec.get(day, [])

    def _mark(self, day: str, key: str) -> None:
        rec = self.st.db.get_setting("daily_sent", {}) or {}
        rec = {d: v for d, v in rec.items() if d >= (ist(self.st.clock.now()).date() - timedelta(days=7)).isoformat()}
        rec.setdefault(day, []).append(key)
        self.st.db.set_setting("daily_sent", rec)

    def market_open_today(self, now: datetime) -> bool:
        last = (self.st.signals.state or {}).get("last_candle")
        # the runner stores the last candle as "24-Dec 09:20" (IST)
        return bool(last) and str(last).startswith(ist(now).strftime("%d-%b"))

    def plans_today(self, day: str) -> list[dict]:
        return [p for p in self.st.db.get_setting("daily_levels", []) or [] if p.get("date") == day]

    # ---------------------------------------------------------------- texts
    async def brief_text(self, now: datetime) -> str:
        lines = [f"☀️ Good morning · {ist(now).strftime('%a %d-%b')}"]
        try:
            prev = (await self.st.signals.prev_day_map(ist(now).date())).get(ist(now).date())
        except Exception:  # noqa: BLE001
            prev = None
        if prev:
            p, lo, hi = cpr(prev.high, prev.low, prev.close)
            lines.append(f"Prev day H {prev.high:,.0f} · L {prev.low:,.0f} · C {prev.close:,.0f}")
            lines.append(f"CPR {lo:,.0f}–{hi:,.0f} (pivot {p:,.0f}) · width {(hi - lo) / p * 100:.2f}%")
        kite_ok = self.st.kite.logged_in_today()
        lines.append("✅ Kite logged in" if kite_ok else f"⚠️ Kite login needed: {SITE}/settings")
        lines.append("⏰ Plans at 09:45 · 11:00 · 12:30 · 14:00")
        return "\n".join(lines)

    def summary_text(self, now: datetime) -> str:
        rows = [r for r in self.st.strategy_stats() if int(r.get("today_trades") or 0) > 0]
        head = f"📊 Today {ist(now).strftime('%d-%b')} (paper)"
        if not rows:
            return head + "\nNo trades today.\n👉 Review time"
        total = Decimal(0)
        lines = [head]
        for r in sorted(rows, key=lambda r: Decimal(r.get("today_net") or 0), reverse=True):
            net = Decimal(r.get("today_net") or 0)
            total += net
            icon = "✅" if net > 0 else "❌" if net < 0 else "⚪"
            lines.append(f"{icon} {r['indicator']}: {r['today_trades']} · ₹{net:,.0f}")
        lines.append(f"Total net ₹{total:,.0f} (after charges)")
        lines.append("👉 Review time")
        return "\n".join(lines)

    # ---------------------------------------------------------------- one tick
    async def tick(self) -> None:
        n = self.st.notifier
        if n is None or not n.enabled:
            return
        now = self.st.clock.now()
        t = ist(now)
        if t.weekday() >= 5:
            return
        day, hm = t.date().isoformat(), t.strftime("%H:%M")
        sent = self._sent(day)
        daily = getattr(self.st.settings, "notify_daily", False)

        if daily and BRIEF_AT <= hm < "09:15" and "brief" not in sent:
            self._mark(day, "brief")
            await n.send_now(await self.brief_text(now))

        if daily and self.market_open_today(now):
            for slot in CHECKINS:
                key = f"remind {slot}"
                slot_end = (datetime.strptime(slot, "%H:%M") + timedelta(minutes=30)).strftime("%H:%M")
                if slot <= hm < slot_end and key not in sent:
                    self._mark(day, key)
                    await n.send_now(f"⏰ {slot} plan time")
                miss_at = (datetime.strptime(slot, "%H:%M") + timedelta(minutes=MISSED_AFTER_MIN)).strftime("%H:%M")
                mkey = f"missed {slot}"
                if miss_at <= hm < slot_end and mkey not in sent:
                    saved = [p for p in self.plans_today(day) if p.get("saved_at", "") >= slot]
                    if not saved:
                        self._mark(day, mkey)
                        await n.send_now(f"⚠️ {slot} plan not saved yet")
                    elif hm >= miss_at:
                        self._mark(day, mkey)  # saved in time: nothing to say

        if self.market_open_today(now):
            if (getattr(self.st.settings, "notify_summary", False)
                    and SUMMARY_AT <= hm < "16:15" and "summary" not in sent):
                self._mark(day, "summary")
                await n.send_now(self.summary_text(now))

        await n.poll_seen()
        if getattr(self.st.settings, "notify_resend", False):  # off: resends looked like new signals in the group
            await n.resend_unseen(_time.time())

    # ---------------------------------------------------------------- loop
    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("daily routine tick failed")
            await asyncio.sleep(self.interval_s)

    async def start(self) -> None:
        if self.st.notifier is not None and self.st.notifier.enabled:
            self._task = asyncio.create_task(self._loop(), name="daily")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


__all__ = ["DailyRoutine", "CHECKINS", "IST"]
