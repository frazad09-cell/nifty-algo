import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal as D

import httpx

from app.clock import IST
from app.notify import Notifier, entry_text, exit_text
from app.signals.strategies import Candle, daily_levels, entry_signal

from .conftest import Harness
from .test_web import client, login  # noqa: F401  (fixture)


def test_notifier_sends_whatsapp_and_telegram_without_logging_the_key(run, caplog):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, text="ok")

    async def go():
        n = Notifier("+919999999999", "SECRETKEY123", "123:TOKENXYZ", "42", transport=httpx.MockTransport(handler))
        assert n.enabled and n.channels() == ["WhatsApp", "Telegram"]
        with caplog.at_level(logging.DEBUG):
            assert await n.send_now("hello ₹ test") is True
        wa, tg = seen
        assert wa.url.host == "api.callmebot.com" and wa.url.params["text"] == "hello ₹ test"
        assert wa.url.params["apikey"] == "SECRETKEY123" and wa.url.params["phone"] == "+919999999999"
        assert tg.url.path == "/bot123:TOKENXYZ/sendMessage"
        assert "SECRETKEY123" not in caplog.text and "TOKENXYZ" not in caplog.text
        assert n.last["ok"] is True
    run(go())


def test_notifier_failure_is_quiet_and_recorded(run, caplog):
    def handler(request):
        raise httpx.ConnectError("down")

    async def go():
        n = Notifier("+91", "KEYSECRET", transport=httpx.MockTransport(handler))
        with caplog.at_level(logging.DEBUG):
            assert await n.send_now("x") is False
        assert n.last["ok"] is False and "WhatsApp" in n.last["error"]
        assert "KEYSECRET" not in caplog.text
        off = Notifier()
        assert not off.enabled and await off.send_now("x") is False
        off.send("nothing happens")
    run(go())


def test_message_texts():
    p = {"mode": "paper", "tradingsymbol": "NIFTY26DEC25350PE", "indicator": "lvl_brk", "tick_size": "0.05"}
    t = entry_text(p, D("143.45"), 65, D("126.25"), "10:25")
    assert "🔴 PAPER BUY NIFTY26DEC25350PE @ ₹143.45" in t and "SL" not in t and "Target ₹174.25" in t
    assert "lvl_brk" not in t and "Strategy" not in t
    e = exit_text(p, D("174.30"), D("2002.00"), "TARGET", "10:40")
    assert e.startswith("✅ PAPER EXIT") and "+₹2,002" in e
    assert exit_text(p, D("126.25"), D("-1124"), "STOP_LOSS", "10:30").startswith("❌")


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, text, ack=False):
        self.sent.append(text)
        self.acks = getattr(self, "acks", []) + [ack]


def test_engine_sends_entry_and_exit_messages(tmp_path, run):
    async def go():
        h = Harness(tmp_path, paper_entry_price="ltp", initial_stop_pct=D("12"))
        fake = FakeNotifier()
        h.engine.notifier = fake
        await h.signal("C")
        t = h.pos()["instrument_token"]
        await h.push(t, "100")
        assert len(fake.sent) == 1 and "PAPER BUY" in fake.sent[0] and "SL" not in fake.sent[0]
        await h.push(t, "87")
        assert h.pos()["status"] == "CLOSED"
        assert len(fake.sent) == 1  # stop-loss exits are not sent (owner's choice)
        h.clock.advance(1900)
        await h.signal("C")
        t2 = h.pos()["instrument_token"]
        await h.push(t2, "100")
        await h.push(t2, "131")  # +2,015 -> target
        assert len(fake.sent) == 2 and "PAPER BUY" in fake.sent[1]  # target exit not sent by default
        import dataclasses

        h.engine.settings = dataclasses.replace(h.engine.settings, notify_exits=True)
        h.clock.advance(1900)
        await h.signal("C")
        t3 = h.pos()["instrument_token"]
        await h.push(t3, "100")
        await h.push(t3, "131")
        assert len(fake.sent) == 4 and fake.sent[3].startswith("✅ PAPER EXIT") and "TARGET" in fake.sent[3]
    run(go())


def test_one_buy_message_per_contract_and_minute(tmp_path, run):
    async def go():
        h = Harness(tmp_path, paper_entry_price="ltp")
        fake = FakeNotifier()
        h.engine.notifier = fake
        await h.signal("C", indicator="a")
        await h.signal("C", indicator="b")  # second strategy, same contract, same candle
        t = h.pos()["instrument_token"]
        await h.push(t, "100")
        assert len(fake.sent) == 1 and "PAPER BUY" in fake.sent[0]
        h.clock.advance(600)  # another strategy, same contract, 10 minutes later: still one message
        await h.signal("C", indicator="c")
        await h.push(t, "101")
        assert len(fake.sent) == 1
        rows = h.db.all("SELECT status FROM positions")
        assert [r["status"] for r in rows] == ["OPEN", "OPEN", "OPEN"]  # both paper trades still run
    run(go())


def _day(closes, day=datetime(2026, 12, 24, tzinfo=IST)):
    t0 = day.replace(hour=9, minute=15)
    return [Candle(t0 + timedelta(minutes=5 * i), c, c + 2, c - 2, c) for i, c in enumerate(closes)]


def test_daily_levels_fire_once_per_side_inside_the_window():
    closes = [25400] * 6 + [25340] + [25360] * 3 + [25330] + [25480] * 3
    candles = _day(closes)
    assert set(daily_levels(candles, {})) == {0}  # no levels: never fires
    plan = {"date": "2026-12-24", "from": "09:45", "to": "15:00", "ce_above": 25475, "pe_below": 25350}
    out = daily_levels(candles, {"daily_levels": [plan]})
    # index 6 = 09:45 candle closing 09:50 below 25350 -> PE; the second close below (index 10) is ignored;
    # index 11 closes above 25475 -> CE once
    assert out[6] == -1 and out[10] == 0 and out[11] == 1 and out.count(1) == 1 and out.count(-1) == 1
    assert entry_signal(out[:7]) == -1 and entry_signal(out[:12]) == 1
    late = dict(plan, **{"from": "10:15"})
    assert daily_levels(candles, {"daily_levels": [late]})[6] == 0  # 09:50 close is before the window
    other_day = dict(plan, date="2026-12-23")
    assert set(daily_levels(candles, {"daily_levels": [other_day]})) == {0}


def test_levels_plan_and_notify_routes(client):  # noqa: F811
    csrf = login(client)
    page = client.get("/settings").text
    assert "Breakout levels for today" in page and "Phone notifications" in page and "Off." in page
    r = client.post("/admin/notify-test", data={"csrf": csrf}, follow_redirects=False)
    assert "No%20phone%20channel" in r.headers["location"] or "No phone channel" in r.headers["location"]
    bad = client.post("/admin/levels", data={"csrf": csrf, "ce_above": "25300", "pe_below": "25400"},
                      follow_redirects=False)
    assert "Not" in bad.headers["location"]
    ok = client.post("/admin/levels", data={"csrf": csrf, "ce_above": "25475", "pe_below": "25305",
                                                 "from": "12:30", "to": "15:00"}, follow_redirects=False)
    assert ok.status_code == 303
    plans = client.st.db.get_setting("daily_levels")
    assert plans[-1]["ce_above"] == 25475.0 and plans[-1]["from"] == "12:30"
    page = client.get("/settings").text
    assert re.search(r"25475(\.0)?", page)
    client.post("/admin/levels", data={"csrf": csrf, "clear": "1"})
    assert client.st.db.get_setting("daily_levels") == []
    assert client.post("/admin/levels", data={"ce_above": "1"}).status_code == 403  # csrf needed
    pre = client.get("/settings?ce=25480&pe=25310&from=09:50&to=11:00").text
    assert 'value="25480"' in pre and 'value="25310"' in pre and 'value="09:50"' in pre
    assert "filled in below" in pre
