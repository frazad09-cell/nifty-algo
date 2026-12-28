"""Phone notifications for trade events: WhatsApp (CallMeBot, personal use) and/or Telegram.

Both are optional and configured only in the server environment file:
  WHATSAPP_PHONE + WHATSAPP_APIKEY        (CallMeBot: messages go to your own WhatsApp number)
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID   (your own Telegram bot)
Sending never blocks or breaks trading: it runs in the background, has a short timeout, and errors are
only logged. The request URLs carry the key/token, so they are never logged (httpx's own request log
is turned down to WARNING for that reason)."""

from __future__ import annotations

import asyncio
import logging
from decimal import ROUND_CEILING, Decimal

import httpx

from . import strategy as rules

log = logging.getLogger("nifty.notify")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines would print URLs with the key
logging.getLogger("httpcore").setLevel(logging.WARNING)

CALLMEBOT_URL = "https://api.callmebot.com/whatsapp.php"


class Notifier:
    def __init__(self, whatsapp_phone: str | None = None, whatsapp_apikey: str | None = None,
                 telegram_token: str | None = None, telegram_chat_id: str | None = None,
                 timeout: float = 10.0, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.whatsapp = (whatsapp_phone, whatsapp_apikey) if whatsapp_phone and whatsapp_apikey else None
        self.telegram = (telegram_token, telegram_chat_id) if telegram_token and telegram_chat_id else None
        self.timeout = timeout
        self.transport = transport
        self._tasks: set[asyncio.Task] = set()
        self.last: dict = {"at": None, "ok": None, "error": None}
        # Telegram messages waiting for the "seen" button: key -> {"text", "sent": epoch seconds, "tries"}
        self.pending: dict[str, dict] = {}
        self._offset = 0
        self._seq = 0

    @property
    def enabled(self) -> bool:
        return bool(self.whatsapp or self.telegram)

    def channels(self) -> list[str]:
        return [n for n, v in (("WhatsApp", self.whatsapp), ("Telegram", self.telegram)) if v]

    def send(self, text: str, ack: bool = False) -> None:
        """Fire and forget from sync code; does nothing when no channel is configured or no loop runs.
        ack=True adds a "seen" button on Telegram; unseen messages are sent again (see resend_unseen)."""
        if not self.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        key = None
        if ack and self.telegram:
            self._seq += 1
            key = f"m{self._seq}"
            import time as _t

            self.pending[key] = {"text": text, "sent": _t.time(), "tries": 1}
        task = loop.create_task(self.send_now(text, ack_key=key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_now(self, text: str, ack_key: str | None = None) -> bool:
        if not self.enabled:
            return False
        ok = True
        errors = []
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            if self.whatsapp:
                phone, key = self.whatsapp
                try:
                    r = await client.get(CALLMEBOT_URL, params={"phone": phone, "apikey": key, "text": text})
                    if r.status_code != 200:
                        ok = False
                        errors.append(f"WhatsApp HTTP {r.status_code}")
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    errors.append(f"WhatsApp {type(exc).__name__}")
            if self.telegram:
                token, chat = self.telegram
                try:
                    body: dict = {"chat_id": chat, "text": text}
                    if ack_key:
                        body["reply_markup"] = {"inline_keyboard": [[
                            {"text": "✅ பார்த்தேன் (seen)", "callback_data": f"ack:{ack_key}"}]]}
                    r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body)
                    if r.status_code != 200:
                        ok = False
                        errors.append(f"Telegram HTTP {r.status_code}")
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    errors.append(f"Telegram {type(exc).__name__}")
        from datetime import datetime

        self.last = {"at": datetime.now().strftime("%d-%b %H:%M:%S"), "ok": ok, "error": "; ".join(errors) or None}
        if errors:
            log.warning("notification not sent: %s", "; ".join(errors))
        return ok

    async def poll_seen(self) -> int:
        """Read button presses from Telegram (getUpdates, no waiting) and clear those messages. Returns count."""
        if not self.telegram:
            return 0
        token, chat = self.telegram
        cleared = 0
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                r = await client.get(f"https://api.telegram.org/bot{token}/getUpdates",
                                     params={"offset": self._offset, "timeout": 0,
                                             "allowed_updates": '["callback_query"]'})
                if r.status_code != 200:
                    return 0
                for upd in r.json().get("result", []):
                    self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
                    cq = upd.get("callback_query") or {}
                    data = str(cq.get("data", ""))
                    if str((cq.get("message") or {}).get("chat", {}).get("id")) != str(chat):
                        continue  # only our own chat may acknowledge
                    if data.startswith("ack:"):
                        if self.pending.pop(data[4:], None) is not None:
                            cleared += 1
                        await client.post(f"https://api.telegram.org/bot{token}/answerCallbackQuery",
                                          json={"callback_query_id": cq.get("id"), "text": "👍"})
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram poll failed: %s", type(exc).__name__)
        return cleared

    async def resend_unseen(self, now_epoch: float, every_s: int = 600, max_tries: int = 3) -> int:
        """Send again any message whose button was not pressed within every_s seconds, up to max_tries."""
        sent = 0
        for key, m in list(self.pending.items()):
            if now_epoch - m["sent"] < every_s:
                continue
            if m["tries"] >= max_tries:
                self.pending.pop(key, None)
                continue
            m["tries"] += 1
            m["sent"] = now_epoch
            await self.send_now(f"🔁 ({m['tries']}/{max_tries}) " + m["text"], ack_key=key)
            sent += 1
        return sent

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


# ---------------------------------------------------------------- message texts
def _rs(x: Decimal) -> str:
    return f"₹{x:,.2f}"


def entry_text(p: dict, entry: Decimal, qty: int, stop: Decimal, at_hhmm: str) -> str:
    tick = Decimal(str(p.get("tick_size") or "0.05"))
    target = (entry + rules.FINAL_TARGET / Decimal(qty))
    target = (target / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    mode = "PAPER" if p.get("mode") == "paper" else "LIVE"
    icon = "🟢" if str(p.get("tradingsymbol", "")).endswith("CE") else "🔴"
    return (f"{icon} {mode} BUY {p.get('tradingsymbol')} @ {_rs(entry)}\n"
            f"Target {_rs(target)} (₹2,000)\n"
            f"qty {qty} | {at_hhmm}")  # no strategy name: the group should not see it (owner's choice)


def exit_text(p: dict, exit_price: Decimal, pnl: Decimal, reason: str, at_hhmm: str) -> str:
    mode = "PAPER" if p.get("mode") == "paper" else "LIVE"
    icon = "✅" if pnl > 0 else ("⚪" if pnl == 0 else "❌")
    sign = "+" if pnl > 0 else ""
    return (f"{icon} {mode} EXIT {p.get('tradingsymbol')} @ {_rs(exit_price)}\n"
            f"P&L {sign}₹{pnl:,.0f} (before charges) | {reason}\n"
            f"Strategy {p.get('indicator')} | {at_hhmm}")
