from datetime import datetime

import httpx

from app.clock import IST
from app.daily import DailyRoutine, cpr
from app.notify import Notifier
from app.signals.strategies import DayHLC


class FakeClock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t


class FakeDB:
    def __init__(self):
        self.s = {}

    def get_setting(self, k, default=None):
        return self.s.get(k, default)

    def set_setting(self, k, v):
        self.s[k] = v


class FakeSignals:
    def __init__(self, last_candle=None):
        self.state = {"last_candle": last_candle}

    async def prev_day_map(self, d):
        return {d: DayHLC(25609.55, 25247.85, 25465.2)}


class FakeKite:
    def logged_in_today(self):
        return False


class RecNotifier:
    enabled = True

    def __init__(self):
        self.sent = []

    async def send_now(self, text, ack_key=None):
        self.sent.append(text)
        return True

    async def poll_seen(self):
        return 0

    async def resend_unseen(self, now):
        return 0


class FakeSettings:
    notify_summary = True
    notify_daily = True


class FakeState:
    def __init__(self, t, last_candle=None, stats=None):
        self.settings = FakeSettings()
        self.clock = FakeClock(t)
        self.db = FakeDB()
        self.signals = FakeSignals(last_candle)
        self.kite = FakeKite()
        self.notifier = RecNotifier()
        self._stats = stats or []

    def strategy_stats(self):
        return self._stats


def at(h, m, day=24):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def test_cpr_levels():
    p, lo, hi = cpr(25609.55, 25247.85, 25465.2)
    assert round(p, 1) == 25440.9 and round(lo, 1) == 25428.7 and round(hi, 1) == 25453.0


def test_brief_once_and_reminders_only_on_market_days(run):
    async def go():
        st = FakeState(at(8, 56))
        d = DailyRoutine(st)
        await d.tick()
        await d.tick()
        assert len(st.notifier.sent) == 1 and "Kite login needed" in st.notifier.sent[0]
        assert "CPR 25,429–25,453" in st.notifier.sent[0]
        st.clock.t = at(9, 46)  # no candle today (holiday): stay quiet
        await d.tick()
        assert len(st.notifier.sent) == 1
        st.signals.state["last_candle"] = "24-Dec 09:40"
        await d.tick()
        assert st.notifier.sent[-1].startswith("⏰ 09:45 plan time")
        st.clock.t = at(9, 56)  # 10 minutes later, nothing saved -> warning, once
        await d.tick()
        await d.tick()
        assert st.notifier.sent[-1].startswith("⚠️ 09:45 plan not saved") and len(st.notifier.sent) == 3
        st.db.s["daily_levels"] = [{"date": "2026-12-24", "saved_at": "11:03"}]
        st.clock.t = at(11, 1)
        await d.tick()
        st.clock.t = at(11, 12)
        await d.tick()
        assert not any(m.startswith("⚠️ 11:00") for m in st.notifier.sent)
        st.clock.t = at(9, 50, day=26)  # Saturday
        await d.tick()
        assert len(st.notifier.sent) == 4
    run(go())


def test_summary(run):
    async def go():
        stats = [{"indicator": "cpr_am", "today_trades": 1, "today_net": "403.71"},
                 {"indicator": "go1_int", "today_trades": 1, "today_net": "-1269.82"},
                 {"indicator": "bollinger", "today_trades": 0, "today_net": "0"}]
        st = FakeState(at(15, 36), last_candle="24-Dec 15:25", stats=stats)
        await DailyRoutine(st).tick()
        msg = st.notifier.sent[-1]
        assert msg.startswith("📊 Today 24-Dec") and "✅ cpr_am: 1 · ₹404" in msg and "❌ go1_int" in msg
        assert "bollinger" not in msg and "Total net ₹-866" in msg
        st2 = FakeState(at(15, 36), last_candle="24-Dec 15:25", stats=stats)
        st2.settings.notify_summary = False
        await DailyRoutine(st2).tick()
        assert st2.notifier.sent == []  # summary is off unless NOTIFY_SUMMARY is set
    run(go())


def test_seen_button_and_resend(run):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [
                {"update_id": 7, "callback_query": {"id": "q1", "data": "ack:m1",
                                                    "message": {"chat": {"id": 42}}}},
                {"update_id": 8, "callback_query": {"id": "q2", "data": "ack:m2",
                                                    "message": {"chat": {"id": 999}}}}]})
        return httpx.Response(200, json={"ok": True})

    async def go():
        n = Notifier(telegram_token="1:T", telegram_chat_id="42", transport=httpx.MockTransport(handler))
        n.send("🟢 PAPER BUY x", ack=True)
        n.send("🔴 PAPER BUY y", ack=True)
        await n.drain()
        body = calls[0].content.decode()
        assert "inline_keyboard" in body and "ack:m1" in body
        assert set(n.pending) == {"m1", "m2"}
        assert await n.poll_seen() == 1  # m2's press came from another chat: ignored
        assert set(n.pending) == {"m2"} and n._offset == 9
        start = n.pending["m2"]["sent"]
        assert await n.resend_unseen(start + 60) == 0
        assert await n.resend_unseen(start + 601) == 1
        assert "🔁 (2/3) 🔴 PAPER BUY y" in calls[-1].content.decode()
        await n.resend_unseen(start + 1300)
        await n.resend_unseen(start + 2000)  # third try was the last: dropped
        assert n.pending == {}
    run(go())


def test_daily_messages_off_by_default(run):
    async def go():
        st = FakeState(at(9, 0))
        st.settings.notify_daily = False  # NOTIFY_DAILY not set: the group only gets trade alerts
        await DailyRoutine(st).tick()
        st2 = FakeState(at(9, 46), last_candle="24-Dec 09:40")
        st2.settings.notify_daily = False
        await DailyRoutine(st2).tick()
        assert st.notifier.sent == [] and st2.notifier.sent == []
    run(go())
