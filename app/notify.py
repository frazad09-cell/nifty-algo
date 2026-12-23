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

    @property
    def enabled(self) -> bool:
        return bool(self.whatsapp or self.telegram)

    def channels(self) -> list[str]:
        return [n for n, v in (("WhatsApp", self.whatsapp), ("Telegram", self.telegram)) if v]

    def send(self, text: str) -> None:
        """Fire and forget from sync code; does nothing when no channel is configured or no loop runs."""
        if not self.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.send_now(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_now(self, text: str) -> bool:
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
                    r = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                          json={"chat_id": chat, "text": text})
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
            f"SL {_rs(stop)} | Target {_rs(target)} (₹2,000)\n"
            f"Strategy {p.get('indicator')} | qty {qty} | {at_hhmm}")


def exit_text(p: dict, exit_price: Decimal, pnl: Decimal, reason: str, at_hhmm: str) -> str:
    mode = "PAPER" if p.get("mode") == "paper" else "LIVE"
    icon = "✅" if pnl > 0 else ("⚪" if pnl == 0 else "❌")
    sign = "+" if pnl > 0 else ""
    return (f"{icon} {mode} EXIT {p.get('tradingsymbol')} @ {_rs(exit_price)}\n"
            f"P&L {sign}₹{pnl:,.0f} (before charges) | {reason}\n"
            f"Strategy {p.get('indicator')} | {at_hhmm}")
