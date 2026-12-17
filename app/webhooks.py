"""Chartink and TradingView webhook parsing, validation, dedup keys and secret redaction."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs

from .clock import ist

SECRET_IN_PATH = re.compile(r"(/webhooks/(?:chartink|tradingview)/[^/\s?\"']+/)[^/\s?\"'&]+")
MAX_BODY = 64 * 1024


def redact(text: str) -> str:
    return SECRET_IN_PATH.sub(r"\1[REDACTED]", text)


class RedactingFilter(logging.Filter):
    """Removes route secrets from every log record (uvicorn access logs included)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args:
                record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
            if isinstance(record.msg, str):
                record.msg = redact(record.msg)
        except Exception:  # noqa: BLE001
            pass
        return True


def install_log_redaction() -> None:
    f = RedactingFilter()
    for name in ("", "uvicorn", "uvicorn.access", "uvicorn.error", "nifty"):
        logger = logging.getLogger(name)
        logger.addFilter(f)
        for h in logger.handlers:
            h.addFilter(f)


class PayloadError(ValueError):
    pass


@dataclass
class Alert:
    source: str
    indicator: str
    side: str  # C | P
    raw: dict
    signal_time_raw: str | None
    scan_name: str | None = None
    alert_name: str | None = None
    stocks: str | None = None
    trigger_prices: str | None = None

    def has_symbol(self, symbol: str | None) -> bool:
        """True when the Chartink stocks list contains this exact symbol (blank = accept any)."""
        if not symbol:
            return True
        names = [s.strip().upper() for s in (self.stocks or "").split(",")]
        return symbol.strip().upper() in names

    def dedup_key(self, received_at: datetime) -> str:
        day = ist(received_at).date().isoformat()
        if self.source == "chartink":
            basis = [self.source, self.indicator, self.side, day, self.signal_time_raw or "",
                     self.scan_name or "", self.alert_name or "", self.stocks or "",
                     self.trigger_prices or ""]
        else:
            basis = [self.source, self.indicator, self.side, self.signal_time_raw or ""]
        return hashlib.sha256("|".join(basis).encode()).hexdigest()

    def stored_payload(self) -> str:
        return redact(json.dumps(self.raw, sort_keys=True, default=str))


def decode_body(body: bytes, content_type: str | None) -> dict:
    if len(body) > MAX_BODY:
        raise PayloadError("payload too large")
    text = body.decode("utf-8", errors="strict").strip()
    if not text:
        raise PayloadError("empty body")
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PayloadError(f"invalid JSON: {exc.msg}") from exc
        if not isinstance(data, dict):
            raise PayloadError("JSON body must be an object")
        return data
    if content_type and "application/x-www-form-urlencoded" in content_type:
        return {k: v[0] for k, v in parse_qs(text).items()}
    raise PayloadError("body must be JSON")


def _str_field(data: dict, key: str, limit: int = 2000) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, (str, int, float)):
        raise PayloadError(f"{key} must be text")
    value = str(value).strip()
    if len(value) > limit:
        raise PayloadError(f"{key} too long")
    return value


def parse_side(value: str | None) -> str:
    v = (value or "").strip().upper()
    if v in ("C", "CE"):
        return "C"
    if v in ("P", "PE"):
        return "P"
    raise PayloadError("side must be C or P")


def parse_chartink(data: dict, indicator: str, side_param: str | None,
                   expected_scan_name: str | None) -> Alert:
    side = parse_side(side_param)
    stocks = _str_field(data, "stocks")
    trigger_prices = _str_field(data, "trigger_prices")
    if not stocks:
        raise PayloadError("stocks is required")
    if trigger_prices:
        n_stocks = len([s for s in stocks.split(",") if s.strip()])
        prices = [p.strip() for p in trigger_prices.split(",") if p.strip()]
        if len(prices) != n_stocks:
            raise PayloadError("stocks and trigger_prices have different lengths")
        for p in prices:
            try:
                float(p)
            except ValueError as exc:
                raise PayloadError(f"invalid trigger price {p!r}") from exc
    scan_name = _str_field(data, "scan_name", 200)
    if expected_scan_name and (scan_name or "").strip().lower() != expected_scan_name.strip().lower():
        raise PayloadError("scan_name does not match the configured indicator")
    raw = dict(data)
    return Alert(
        source="chartink", indicator=indicator, side=side, raw=raw,
        signal_time_raw=_str_field(data, "triggered_at", 100), scan_name=scan_name,
        alert_name=_str_field(data, "alert_name", 200), stocks=stocks, trigger_prices=trigger_prices,
    )


def parse_tradingview(data: dict, indicator: str) -> Alert:
    underlying = (_str_field(data, "underlying", 50) or "").upper()
    if underlying != "NIFTY":
        raise PayloadError("underlying must be NIFTY")
    action = (_str_field(data, "action", 20) or "").upper()
    if action != "BUY":
        raise PayloadError("action must be BUY")
    side = parse_side(_str_field(data, "side", 5))
    signal_time = _str_field(data, "signal_time", 100)
    if not signal_time or "{{" in signal_time:
        raise PayloadError("signal_time is required ({{time}} placeholder must be filled by TradingView)")
    return Alert(source="tradingview", indicator=indicator, side=side, raw=dict(data),
                 signal_time_raw=signal_time)
