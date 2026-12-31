"""Server configuration, read once from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal

LIVE_CONFIRM_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"


class ConfigError(RuntimeError):
    pass


def _get(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _bool(name: str, default: bool) -> bool:
    value = _get(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _time(name: str, default: str) -> time:
    value = _get(name, default) or default
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def _dec(name: str, default: str) -> Decimal:
    return Decimal(_get(name, default) or default)


def _int(name: str, default: int) -> int:
    return int(_get(name, str(default)) or default)


@dataclass(frozen=True)
class Settings:
    trading_mode: str = "paper"  # paper | live
    live_confirm: str = ""
    public_hostname: str = "example.duckdns.org"
    database_path: str = "data/nifty.db"

    admin_username: str = "admin"
    admin_password_hash: str = ""
    cookie_secure: bool = True
    session_hours: int = 12

    route_secret: str | None = None  # initial route secret; can be rotated in the UI
    default_indicator: str = "nifty_signal"
    tradingview_enabled: bool = False

    market_data: str = "replay"  # replay | kite
    kite_api_key: str | None = None
    kite_api_secret: str | None = None
    kite_access_token: str | None = None
    configured_elastic_ip: str | None = None
    # phone notifications (optional); secrets kept out of repr
    whatsapp_phone: str | None = field(default=None, repr=False)
    whatsapp_apikey: str | None = field(default=None, repr=False)
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_chat_id: str | None = field(default=None, repr=False)
    notify_attention: bool = False  # phone message when a position needs attention (turn on before going live)
    notify_summary: bool = False  # 15:35 P&L summary on the phone
    notify_resend: bool = False  # send unseen phone messages again (up to 3 times)
    notify_exits: bool = False  # phone message when a target is hit
    notify_daily: bool = False  # morning brief, plan-time reminders and saved-levels messages on the phone

    lots: int = 1
    product: str = "MIS"
    option_expiry: str | None = None  # YYYY-MM-DD, optional
    option_strike: Decimal | None = None

    entry_timeout_seconds: int = 30
    quote_stale_seconds: int = 5
    spot_wait_seconds: int = 5
    order_fill_timeout_seconds: int = 15
    entry_limit_buffer_pct: Decimal = Decimal("1.0")
    exit_limit_buffer_pct: Decimal = Decimal("2.0")
    sl_limit_buffer_pct: Decimal = Decimal("5.0")
    sl_grace_seconds: int = 5
    initial_stop_pct: Decimal = Decimal("3")
    roll_expiry_days: int = 1  # use the next expiry when the nearest is this many days away or fewer; 0 = off
    cooldown_after_loss_min: int = 0  # per strategy: no new entry for N minutes after a losing exit; 0 = off
    paper_entry_price: str = "ltp"  # paper fill: "ltp" (price now, like a live order) or "atp" (day average)

    entry_start: time = time(9, 20)
    entry_end: time = time(15, 0)
    square_off: time = time(15, 15)
    max_trades_per_day: int = 5
    max_daily_loss: Decimal = Decimal("3000")
    max_open_positions: int = 1       # per strategy (indicator)
    max_open_total: int = 10          # across all strategies; live default is 1
    max_daily_loss_total: Decimal = Decimal("0")  # across all strategies; 0 = off (live default: MAX_DAILY_LOSS)

    replay_speed: float = 1.0
    enforce_market_hours: bool = True  # paper demo only may switch this off
    extra: dict = field(default_factory=dict)

    @property
    def is_live(self) -> bool:
        return self.trading_mode == "live"


def load_settings() -> Settings:
    strike = _get("OPTION_STRIKE")
    live = (_get("TRADING_MODE", "paper") or "paper").lower() == "live"
    s = Settings(
        trading_mode=(_get("TRADING_MODE", "paper") or "paper").lower(),
        live_confirm=_get("LIVE_TRADING_CONFIRM", "") or "",
        public_hostname=_get("PUBLIC_HOSTNAME", "example.duckdns.org") or "",
        database_path=_get("DATABASE_PATH", "data/nifty.db") or "data/nifty.db",
        admin_username=_get("ADMIN_USERNAME", "admin") or "admin",
        admin_password_hash=_get("ADMIN_PASSWORD_HASH", "") or "",
        cookie_secure=_bool("COOKIE_SECURE", True),
        session_hours=_int("SESSION_HOURS", 12),
        route_secret=_get("ROUTE_SECRET"),
        default_indicator=_get("DEFAULT_INDICATOR", "nifty_signal") or "nifty_signal",
        tradingview_enabled=_bool("TRADINGVIEW_ENABLED", False),
        market_data=(_get("MARKET_DATA", "replay") or "replay").lower(),
        kite_api_key=_get("KITE_API_KEY"),
        kite_api_secret=_get("KITE_API_SECRET"),
        kite_access_token=_get("KITE_ACCESS_TOKEN"),
        configured_elastic_ip=_get("ELASTIC_IP"),
        whatsapp_phone=_get("WHATSAPP_PHONE"),
        whatsapp_apikey=_get("WHATSAPP_APIKEY"),
        telegram_bot_token=_get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_get("TELEGRAM_CHAT_ID"),
        notify_attention=(_get("NOTIFY_ATTENTION") or "").lower() in ("1", "true", "yes"),
        notify_summary=(_get("NOTIFY_SUMMARY") or "").lower() in ("1", "true", "yes"),
        notify_resend=(_get("NOTIFY_RESEND") or "").lower() in ("1", "true", "yes"),
        notify_exits=(_get("NOTIFY_EXITS") or "").lower() in ("1", "true", "yes"),
        notify_daily=(_get("NOTIFY_DAILY") or "").lower() in ("1", "true", "yes"),
        lots=_int("LOTS", 1),
        product=(_get("PRODUCT", "MIS") or "MIS").upper(),
        option_expiry=_get("OPTION_EXPIRY"),
        option_strike=Decimal(strike) if strike else None,
        entry_timeout_seconds=_int("ENTRY_TIMEOUT_SECONDS", 30),
        quote_stale_seconds=_int("QUOTE_STALE_SECONDS", 5),
        spot_wait_seconds=_int("SPOT_WAIT_SECONDS", 5),
        order_fill_timeout_seconds=_int("ORDER_FILL_TIMEOUT_SECONDS", 15),
        entry_limit_buffer_pct=_dec("ENTRY_LIMIT_BUFFER_PCT", "1.0"),
        exit_limit_buffer_pct=_dec("EXIT_LIMIT_BUFFER_PCT", "2.0"),
        sl_limit_buffer_pct=_dec("SL_LIMIT_BUFFER_PCT", "5.0"),
        sl_grace_seconds=_int("SL_GRACE_SECONDS", 5),
        initial_stop_pct=_dec("INITIAL_STOP_PCT", "3"),
        roll_expiry_days=_int("ROLL_EXPIRY_DAYS", 1),
        cooldown_after_loss_min=_int("COOLDOWN_AFTER_LOSS_MIN", 0),
        paper_entry_price=(_get("PAPER_ENTRY_PRICE", "ltp") or "ltp").lower(),
        entry_start=_time("ENTRY_START", "09:20"),
        entry_end=_time("ENTRY_END", "15:00"),
        square_off=_time("SQUARE_OFF", "15:15"),
        max_trades_per_day=_int("MAX_TRADES_PER_DAY", 5),
        max_daily_loss=_dec("MAX_DAILY_LOSS", "3000"),
        max_open_positions=_int("MAX_OPEN_POSITIONS", 1),
        max_open_total=_int("MAX_OPEN_TOTAL", 1 if live else 10),
        max_daily_loss_total=_dec("MAX_DAILY_LOSS_TOTAL", (_get("MAX_DAILY_LOSS", "3000") or "3000") if live else "0"),
        replay_speed=float(_get("REPLAY_SPEED", "1.0") or 1.0),
        enforce_market_hours=_bool("ENFORCE_MARKET_HOURS", True),
    )
    validate(s)
    return s


def validate(s: Settings) -> None:
    if s.trading_mode not in {"paper", "live"}:
        raise ConfigError("TRADING_MODE must be 'paper' or 'live'")
    if s.market_data not in {"replay", "kite"}:
        raise ConfigError("MARKET_DATA must be 'replay' or 'kite'")
    if s.paper_entry_price not in ("ltp", "atp"):
        raise ConfigError("PAPER_ENTRY_PRICE must be 'ltp' or 'atp'")
    if s.lots < 1 or s.lots > 10:
        raise ConfigError("LOTS must be between 1 and 10")
    if s.product not in {"MIS", "NRML"}:
        raise ConfigError("PRODUCT must be MIS or NRML")
    if s.is_live:
        # Fail closed: live trading needs an explicit phrase, Kite credentials and Kite market data.
        if s.live_confirm != LIVE_CONFIRM_PHRASE:
            raise ConfigError(
                f"TRADING_MODE=live requires LIVE_TRADING_CONFIRM={LIVE_CONFIRM_PHRASE}"
            )
        if s.market_data != "kite":
            raise ConfigError("TRADING_MODE=live requires MARKET_DATA=kite")
        if not s.enforce_market_hours:
            raise ConfigError("TRADING_MODE=live requires ENFORCE_MARKET_HOURS=true")
        if not (s.kite_api_key and s.kite_api_secret):
            raise ConfigError("TRADING_MODE=live requires KITE_API_KEY and KITE_API_SECRET")
    if s.market_data == "kite" and not (s.kite_api_key and s.kite_api_secret):
        raise ConfigError("MARKET_DATA=kite requires KITE_API_KEY and KITE_API_SECRET")
