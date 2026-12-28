"""FastAPI application: webhooks, owner dashboard (WebSocket), settings, Kite login."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import time as dt_time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .auth import COOKIE, LoginThrottle, SessionStore, verify_password
from .broker import KiteBroker
from .charges import total as charges_total
from .clock import Clock, ist, ist_str, to_iso
from .config import Settings, load_settings
from .daily import DailyRoutine
from .db import Database
from .engine import D, Engine
from .instruments import DemoInstrumentSource, InstrumentResolver, KiteInstrumentSource
from .kite_session import KiteSession
from .market_data import KiteFeed, MarketFeed, ReplayFeed
from .notify import Notifier
from .signals.runner import KiteCandleSource, SignalRunner
from .signals.strategies import STRATEGIES
from .webhooks import (
    MAX_BODY,
    PayloadError,
    decode_body,
    install_log_redaction,
    parse_chartink,
    parse_tradingview,
)

log = logging.getLogger("nifty.web")
BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.filters["ist"] = ist_str


def _asset_version() -> str:
    """Short hash of the static files, so browsers fetch new JS/CSS after each deploy."""
    h = hashlib.sha256()
    for f in sorted((BASE / "static").glob("*")):
        if f.is_file():
            h.update(f.name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:10]


templates.env.globals["asset_v"] = _asset_version()


class Broadcaster:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self.dirty = asyncio.Event()

    def notify(self) -> None:
        self.dirty.set()

    async def run(self, snapshot) -> None:
        while True:
            await self.dirty.wait()
            await asyncio.sleep(0.3)  # coalesce bursts
            self.dirty.clear()
            if not self.clients:
                continue
            payload = json.dumps(snapshot(), default=str)
            for ws in list(self.clients):
                try:
                    await ws.send_text(payload)
                except Exception:  # noqa: BLE001
                    self.clients.discard(ws)


def position_charges(r) -> Decimal:
    """Estimated round-trip charges of a closed position (0 if prices are missing)."""
    entry, exit_ = D(r["entry_price"]), D(r["exit_price"])
    if entry is None or exit_ is None or not r["quantity"]:
        return Decimal(0)
    return charges_total(entry, exit_, int(r["quantity"]))


class AppState:
    def __init__(self, settings: Settings, clock: Clock, feed: MarketFeed | None = None,
                 broker=None, instrument_source=None, kite_factory=None, candle_source=None) -> None:
        self.settings = settings
        self.clock = clock
        self.db = Database(settings.database_path)
        self.sessions = SessionStore(self.db, clock, settings.session_hours)
        self.throttle = LoginThrottle()
        self.broadcaster = Broadcaster()
        self.kite = KiteSession(self.db, clock, settings.kite_api_key, settings.kite_api_secret,
                                settings.kite_access_token, kite_factory)
        self._init_settings()
        if feed is None:
            if settings.market_data == "kite":
                feed = KiteFeed(settings.kite_api_key, self.kite.access_token)
            else:
                feed = ReplayFeed(256265, clock.now, interval_s=1.0 / max(settings.replay_speed, 0.01))
        if instrument_source is None:
            if settings.market_data == "kite":
                instrument_source = KiteInstrumentSource(_LazyKite(self.kite))
            else:
                instrument_source = DemoInstrumentSource(ist(clock.now()).date())
        if settings.is_live and broker is None:
            broker = KiteBroker(_LazyKite(self.kite))
        self.feed = feed
        self.resolver = InstrumentResolver(instrument_source)
        self.notifier = Notifier(settings.whatsapp_phone, settings.whatsapp_apikey,
                                 settings.telegram_bot_token, settings.telegram_chat_id)
        self.engine = Engine(self.db, settings, clock, feed, self.resolver, broker,
                             notify=self.broadcaster.notify, notifier=self.notifier)
        self.daily = None  # DailyRoutine, created after the signal runner below
        if candle_source is None and settings.market_data == "kite":
            candle_source = KiteCandleSource(_LazyKite(self.kite))
        self.signals = SignalRunner(self.db, clock, candle_source, wake=self.engine.wake,
                                    notify=self.broadcaster.notify)
        self.backtest_job: dict = {"running": False, "started": None, "error": None}

    def _init_settings(self) -> None:
        s = self.settings
        if self.db.get_setting("route_secret") is None:
            self.db.set_setting("route_secret", s.route_secret or secrets.token_urlsafe(24))
        if self.db.get_setting("indicators") is None:
            self.db.set_setting("indicators", [{
                "name": s.default_indicator, "enabled": True, "chartink": True,
                "tradingview": s.tradingview_enabled, "sides": ["C", "P"], "chartink_scan_name": "",
                "chartink_symbol": "NIFTY",
            }])
        # one-time rename of the daily-levels strategy (old key claude_lv, old setting claude_levels)
        old_inds = self.db.get_setting("indicators", []) or []
        if any(i.get("internal") == "claude_" + "lv" for i in old_inds):
            for i in old_inds:
                if i.get("internal") == "claude_" + "lv":
                    i["internal"] = "lvl_brk"
                    if i.get("name") == "claude_" + "lv":
                        i["name"] = "lvl_brk"
            self.db.set_setting("indicators", old_inds)
            seeded_old = set(self.db.get_setting("internal_seeded", []) or [])
            if "claude_" + "lv" in seeded_old:
                self.db.set_setting("internal_seeded", sorted((seeded_old - {"claude_" + "lv"}) | {"lvl_brk"}))
        if self.db.get_setting("claude_" + "levels") is not None:
            self.db.set_setting("daily_levels", self.db.get_setting("claude_" + "levels"))
            self.db.set_setting("claude_" + "levels", None)
        # internal strategies (computed from Kite candles); added once, then managed in Settings
        inds = self.db.get_setting("indicators", [])
        names = {i["name"] for i in inds}
        seeded = set(self.db.get_setting("internal_seeded", []))
        added = False
        for key in STRATEGIES:
            if key in seeded:
                continue  # offered once; if the owner removed it, keep it removed
            seeded.add(key)
            if key not in names:
                inds.append({"name": key, "internal": key,
                             "enabled": not s.is_live and STRATEGIES[key].paper_default, "chartink": False,
                             "tradingview": False, "sides": ["C", "P"], "chartink_scan_name": "",
                             "chartink_symbol": ""})
                added = True
        if added:
            self.db.set_setting("indicators", inds)
        self.db.set_setting("internal_seeded", sorted(seeded))
        # once: wider initial stop for the GO_1 strategies (backtest Dec 2026: 20% beat 12% in both halves,
        # with and without time decay); the owner can change or clear it in Settings
        if not self.db.get_setting("stop_overrides_seeded", False):
            inds = self.db.get_setting("indicators", []) or []
            for i in inds:
                if i.get("internal") in ("go1_int", "go1_htf15") and not i.get("stop_pct"):
                    i["stop_pct"] = "20"
            self.db.set_setting("indicators", inds)
            self.db.set_setting("stop_overrides_seeded", True)
        if self.db.get_setting("tradingview_enabled") is None:
            self.db.set_setting("tradingview_enabled", s.tradingview_enabled)

    # ---------------------------------------------------------------- helpers
    def route_secret(self) -> str:
        return self.db.get_setting("route_secret")

    def indicators(self) -> list[dict]:
        return self.db.get_setting("indicators", [])

    def indicator(self, name: str) -> dict | None:
        for ind in self.indicators():
            if ind["name"] == name:
                return ind
        return None

    def webhook_urls(self) -> list[dict]:
        host = self.settings.public_hostname
        secret = self.route_secret()
        out = []
        for ind in self.indicators():
            if ind.get("internal"):
                continue
            base = f"https://{host}/webhooks"
            out.append({
                "indicator": ind["name"],
                "chartink_ce": f"{base}/chartink/{ind['name']}/{secret}?side=C",
                "chartink_pe": f"{base}/chartink/{ind['name']}/{secret}?side=P",
                "tradingview": f"{base}/tradingview/{ind['name']}/{secret}",
            })
        return out

    def stats_since_iso(self) -> str | None:
        since = self.db.get_setting("stats_since")
        if not since:
            return None
        from datetime import date as _date
        from datetime import datetime as _dt

        from .clock import IST

        d = _date.fromisoformat(since)
        return to_iso(_dt(d.year, d.month, d.day, tzinfo=IST))

    def strategy_stats(self) -> list[dict]:
        """Closed-trade performance per strategy (indicator) and mode, from the optional start date."""
        since = self.stats_since_iso()
        sql = (
            "SELECT indicator, mode, realized_pnl, exit_reason, exit_time, entry_price, exit_price, quantity "
            "FROM positions WHERE status='CLOSED'"
        )
        args: list = []
        if since:
            sql += " AND exit_time>=?"
            args.append(since)
        closed = self.db.all(sql, args)
        lo, hi = self.engine.today_bounds()
        active = self.db.all("SELECT indicator, mode FROM positions WHERE status IN ('PENDING','OPEN','EXITING')")
        configured = {i["name"]: i for i in self.indicators()}
        mode = self.settings.trading_mode
        keys = {(n, mode) for n in configured} | {(r["indicator"], r["mode"]) for r in closed + active}
        out = []
        for name, m in sorted(keys):
            rows = [r for r in closed if r["indicator"] == name and r["mode"] == m]
            pnls = [D(r["realized_pnl"]) or Decimal(0) for r in rows]
            reasons = [r["exit_reason"] or "" for r in rows]
            today = [D(r["realized_pnl"]) or Decimal(0) for r in rows if lo <= (r["exit_time"] or "") < hi]
            fees = [position_charges(r) for r in rows]
            fees_today = sum((f for f, r in zip(fees, rows, strict=True) if lo <= (r["exit_time"] or "") < hi), Decimal(0))
            wins = sum(1 for x in pnls if x > 0)
            targets = sum(1 for x in reasons if x == "TARGET")
            stops = sum(1 for x in reasons if x.startswith(("STOP_LOSS", "TRAIL_STOP")))
            ind = configured.get(name, {})
            out.append({
                "indicator": name, "mode": m, "configured": name in configured,
                "enabled": bool(ind.get("enabled", False)),
                "sides": "/".join({"C": "CE", "P": "PE"}[x] for x in ind.get("sides", [])),
                "trades": len(rows), "wins": wins, "losses": sum(1 for x in pnls if x < 0),
                "win_rate": f"{wins * 100 / len(rows):.0f}%" if rows else "",
                "targets": targets, "stops": stops, "other_exits": len(rows) - targets - stops,
                "total_pnl": str(sum(pnls, Decimal(0))),
                "avg_pnl": str((sum(pnls, Decimal(0)) / len(rows)).quantize(Decimal("0.01"))) if rows else None,
                "best": str(max(pnls)) if pnls else None, "worst": str(min(pnls)) if pnls else None,
                "charges": str(sum(fees, Decimal(0))),
                "net_pnl": str(sum(pnls, Decimal(0)) - sum(fees, Decimal(0))),
                "today_trades": len(today), "today_pnl": str(sum(today, Decimal(0))),
                "today_net": str(sum(today, Decimal(0)) - fees_today),
                "open": sum(1 for a in active if a["indicator"] == name and a["mode"] == m),
            })
        return out

    def snapshot(self) -> dict:
        db = self.db
        active = db.all("SELECT * FROM positions WHERE status IN ('PENDING','OPEN','EXITING') ORDER BY id DESC")
        recent = db.all("SELECT * FROM positions WHERE status IN ('CLOSED','FAILED') ORDER BY id DESC LIMIT 50")
        events = db.all("SELECT id, source, indicator, side, received_at, status, outcome, error, "
                        "duplicate_count, position_id, scan_name, signal_time_raw "
                        "FROM events ORDER BY id DESC LIMIT 30")
        lo, hi = self.engine.today_bounds()
        closed_today = db.all(
            "SELECT realized_pnl, entry_price, exit_price, quantity FROM positions "
            "WHERE status='CLOSED' AND exit_time>=? AND exit_time<?",
            (lo, hi),
        )
        realized = sum((D(r["realized_pnl"]) or Decimal(0) for r in closed_today), Decimal(0))
        charges_today = sum((position_charges(r) for r in closed_today), Decimal(0))
        rows = []
        unrealized_total = Decimal(0)
        for p in active + recent:
            entry, ltp = D(p["entry_price"]), D(p["ltp"])
            unreal = None
            if p["status"] in ("OPEN", "EXITING") and entry is not None and ltp is not None:
                unreal = (ltp - entry) * int(p["quantity"])
                unrealized_total += unreal
            rows.append({
                "id": p["id"], "mode": p["mode"], "source": p["source"], "indicator": p["indicator"],
                "contract": p["tradingsymbol"], "expiry": p["expiry"], "strike": p["strike"],
                "side": p["option_type"], "quantity": p["quantity"], "lots": p["lots"],
                "entry_price": p["entry_price"], "ltp": p["ltp"], "next_target": p["display_target"],
                "stop": p["stop_price"], "stop_floor": p["stop_floor"], "peak_pnl": p["peak_pnl"],
                "unrealized_pnl": str(unreal) if unreal is not None else None,
                "realized_pnl": p["realized_pnl"], "entry_time": ist_str(p["entry_time"]),
                "exit_time": ist_str(p["exit_time"]), "status": p["status"],
                "exit_reason": p["exit_reason"], "error": p["error"],
                "needs_attention": p["needs_attention"], "created_at": ist_str(p["created_at"]),
            })
        for e in events:
            e["received_at"] = ist_str(e["received_at"])
        return {
            "mode": self.settings.trading_mode,
            "now": ist(self.clock.now()).strftime("%d-%b-%Y %H:%M:%S IST"),
            "kill_switch": bool(db.get_setting("kill_switch", False)),
            "market": self.feed.status(),
            "kite": {"configured": self.kite.configured, "logged_in": self.kite.logged_in_today(),
                     "user_id": self.kite.user_id()},
            "elastic_ip": self.settings.configured_elastic_ip,
            "ip_check": db.get_setting("ip_check"),
            "summary": {"realized_today": str(realized), "charges_today": str(charges_today),
                        "net_today": str(realized - charges_today), "unrealized": str(unrealized_total),
                        "open": len(active), "entry_block": self.engine.entry_block_reason()},
            "positions": rows,
            "events": events,
            "strategies": self.strategy_stats(),
            "signals": self.signals.status(),
            "stats_since": self.db.get_setting("stats_since"),
        }


class _LazyKite:
    """Defers building KiteConnect until first use so the app starts before the daily login."""

    def __init__(self, session: KiteSession) -> None:
        self._session = session

    def __getattr__(self, item):
        return getattr(self._session.kite(), item)


def create_app(settings: Settings | None = None, clock: Clock | None = None, feed: MarketFeed | None = None,
               broker=None, instrument_source=None, kite_factory=None, start_engine: bool = True,
               candle_source=None) -> FastAPI:
    settings = settings or load_settings()
    clock = clock or Clock()
    install_log_redaction()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        st = AppState(settings, clock, feed, broker, instrument_source, kite_factory, candle_source)
        app.state.s = st
        bg = asyncio.create_task(st.broadcaster.run(st.snapshot))
        st.daily = DailyRoutine(st)
        if start_engine:
            await st.engine.start()
            await st.signals.start()
            await st.daily.start()
        log.warning("started in %s mode (market data: %s)", settings.trading_mode.upper(), settings.market_data)
        try:
            yield
        finally:
            bg.cancel()
            if start_engine:
                await st.daily.stop()
                await st.signals.stop()
                await st.engine.stop()
            st.db.close()

    app = FastAPI(title="nifty-algo", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")

    def S(request: Request) -> AppState:
        return request.app.state.s

    def session_of(request: Request) -> dict | None:
        return S(request).sessions.get(request.cookies.get(COOKIE))

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin")
        if not origin:
            return True
        return urlparse(origin).netloc == request.headers.get("host")

    async def require_csrf(request: Request) -> dict | None:
        sess = session_of(request)
        if sess is None or not same_origin(request):
            return None
        token = request.headers.get("x-csrf-token")
        if token is None:
            form = await request.form()
            token = form.get("csrf")
        if not token or not secrets.compare_digest(str(token), sess["csrf"]):
            return None
        return sess

    # ------------------------------------------------------------ health
    @app.get("/healthz")
    async def healthz(request: Request):
        return {"ok": True, "mode": settings.trading_mode}

    # ------------------------------------------------------------ webhooks
    async def accept(request: Request, source: str, indicator: str, secret: str) -> Response:
        st = S(request)
        if not secrets.compare_digest(secret.encode(), st.route_secret().encode()):
            return JSONResponse({"error": "not found"}, status_code=404)
        ind = st.indicator(indicator)
        if ind is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        if source == "tradingview" and not st.db.get_setting("tradingview_enabled", False):
            return JSONResponse({"error": "tradingview source disabled"}, status_code=403)
        body = await request.body()
        received = st.clock.now()
        try:
            data = decode_body(body, request.headers.get("content-type"))
            if source == "chartink":
                alert = parse_chartink(data, indicator, request.query_params.get("side"),
                                       ind.get("chartink_scan_name") or None)
            else:
                alert = parse_tradingview(data, indicator)
        except (PayloadError, UnicodeDecodeError) as exc:
            st.db.execute(
                "INSERT INTO events(source, indicator, side, received_at, dedup_key, raw_payload, status, outcome, error) "
                "VALUES (?,?,?,?,?,?, 'REJECTED', 'INVALID_PAYLOAD', ?)",
                (source, indicator, None, to_iso(received), f"rejected-{uuid.uuid4()}",
                 body[:2000].decode("utf-8", "replace"), str(exc)),
            )
            st.broadcaster.notify()
            return JSONResponse({"error": str(exc)}, status_code=400)

        reject = None
        if not ind.get("enabled", True):
            reject = "INDICATOR_DISABLED"
        elif not ind.get(source, False):
            reject = "SOURCE_NOT_ASSIGNED"
        elif alert.side not in ind.get("sides", []):
            reject = "SIDE_NOT_ASSIGNED"
        elif source == "chartink" and not alert.has_symbol(ind.get("chartink_symbol", "NIFTY")):
            reject = "SYMBOL_NOT_IN_ALERT"
        key = alert.dedup_key(received)
        try:
            st.db.execute(
                """INSERT INTO events(source, indicator, side, received_at, dedup_key, raw_payload, signal_time_raw,
                       scan_name, alert_name, stocks, trigger_prices, status, outcome)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (alert.source, indicator, alert.side, to_iso(received), key, alert.stored_payload(),
                 alert.signal_time_raw, alert.scan_name, alert.alert_name, alert.stocks, alert.trigger_prices,
                 "REJECTED" if reject else "QUEUED", reject),
            )
        except sqlite3.IntegrityError:
            st.db.execute("UPDATE events SET duplicate_count=duplicate_count+1, last_duplicate_at=? WHERE dedup_key=?",
                          (to_iso(received), key))
            st.broadcaster.notify()
            return JSONResponse({"status": "duplicate"}, status_code=200)
        st.broadcaster.notify()
        if reject:
            return JSONResponse({"status": "ignored", "reason": reject}, status_code=202)
        st.engine.wake.set()
        return JSONResponse({"status": "queued"}, status_code=202)

    @app.post("/webhooks/chartink/{indicator}/{secret}")
    async def chartink(request: Request, indicator: str, secret: str):
        return await accept(request, "chartink", indicator, secret)

    @app.post("/webhooks/tradingview/{indicator}/{secret}")
    async def tradingview(request: Request, indicator: str, secret: str):
        return await accept(request, "tradingview", indicator, secret)

    # ------------------------------------------------------------ auth
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        return templates.TemplateResponse(request, "login.html", {"error": None})

    @app.post("/login")
    async def login(request: Request):
        st = S(request)
        ip = request.client.host if request.client else "?"
        if st.throttle.blocked(ip):
            return templates.TemplateResponse(request, "login.html", {"error": "Too many attempts. Wait 5 minutes."},
                                              status_code=429)
        form = await request.form()
        ok = (
            secrets.compare_digest(str(form.get("username", "")), settings.admin_username)
            and bool(settings.admin_password_hash)
            and verify_password(str(form.get("password", "")), settings.admin_password_hash)
        )
        if not ok:
            st.throttle.fail(ip)
            return templates.TemplateResponse(request, "login.html", {"error": "Wrong username or password"},
                                              status_code=401)
        st.throttle.reset(ip)
        token, _ = st.sessions.create()
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, token, httponly=True, secure=settings.cookie_secure, samesite="lax",
                        max_age=settings.session_hours * 3600)
        return resp

    @app.post("/logout")
    async def logout(request: Request):
        if await require_csrf(request):
            S(request).sessions.delete(request.cookies.get(COOKIE))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # ------------------------------------------------------------ pages
    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        sess = session_of(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        st = S(request)
        return templates.TemplateResponse(request, "dashboard.html", {
            "csrf": sess["csrf"], "snap": st.snapshot(), "mode": settings.trading_mode,
        })

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        sess = session_of(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        st = S(request)
        return templates.TemplateResponse(request, "settings.html", {
            "csrf": sess["csrf"], "mode": settings.trading_mode, "urls": st.webhook_urls(),
            "indicators": st.indicators(), "default_stop_pct": settings.initial_stop_pct,
            "tv_enabled": st.db.get_setting("tradingview_enabled", False),
            "lots": st.db.get_setting("lots", settings.lots),
            "min_vix": st.db.get_setting("min_vix", 0) or 0,
            "expiry": st.db.get_setting("option_expiry", settings.option_expiry) or "",
            "strike": st.db.get_setting("option_strike", str(settings.option_strike or "")) or "",
            "kite": {"configured": st.kite.configured, "logged_in": st.kite.logged_in_today(),
                     "user_id": st.kite.user_id()},
            "elastic_ip": settings.configured_elastic_ip, "ip_check": st.db.get_setting("ip_check"),
            "host": settings.public_hostname, "msg": request.query_params.get("msg"),
            "stats_since": st.db.get_setting("stats_since") or "",
            "strategy_titles": {k: v.title for k, v in STRATEGIES.items()},
            "notify_channels": st.notifier.channels(), "notify_last": st.notifier.last,
            "level_plans": plans_today(st),
            "prefill": {k: str(request.query_params.get(k, ""))[:10] for k in ("ce", "pe", "from", "to")},
            "today": ist(st.clock.now()).date().isoformat(),
        })

    @app.get("/api/state")
    async def api_state(request: Request):
        if session_of(request) is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        return JSONResponse(json.loads(json.dumps(S(request).snapshot(), default=str)))

    @app.get("/api/positions/{pid}/log")
    async def position_log(request: Request, pid: int):
        if session_of(request) is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        rows = S(request).db.all("SELECT at, kind, detail FROM position_log WHERE position_id=? ORDER BY id", (pid,))
        for r in rows:
            r["at"] = ist_str(r["at"])
        return rows

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        st: AppState = websocket.app.state.s
        sess = st.sessions.get(websocket.cookies.get(COOKIE))
        origin = websocket.headers.get("origin")
        if sess is None or (origin and urlparse(origin).netloc != websocket.headers.get("host")):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        st.broadcaster.clients.add(websocket)
        try:
            await websocket.send_text(json.dumps(st.snapshot(), default=str))
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            st.broadcaster.clients.discard(websocket)

    # ------------------------------------------------------------ admin writes (CSRF)
    def back(msg: str, to: str = "/settings") -> RedirectResponse:
        return RedirectResponse(f"{to}?msg={msg}", status_code=303)

    @app.post("/admin/kill-switch")
    async def kill_switch(request: Request):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        st = S(request)
        form = await request.form()
        on = form.get("on") == "1"
        st.db.set_setting("kill_switch", on)
        if on and form.get("flatten") == "1":
            await st.engine.flatten_all("KILL_SWITCH")
        st.broadcaster.notify()
        return RedirectResponse("/", status_code=303)

    @app.post("/admin/positions/{pid}/close")
    async def close_position(request: Request, pid: int):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        await S(request).engine.exit_position(pid, "MANUAL")
        return RedirectResponse("/", status_code=303)

    @app.post("/admin/rotate-secret")
    async def rotate_secret(request: Request):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        S(request).db.set_setting("route_secret", secrets.token_urlsafe(24))
        return back("Secret rotated. Update the URLs in Chartink/TradingView.")

    @app.post("/admin/settings")
    async def save_settings(request: Request):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        st = S(request)
        form = await request.form()
        try:
            lots = int(form.get("lots", "1"))
            if not 1 <= lots <= 10:
                raise ValueError("lots must be 1-10")
            expiry = str(form.get("expiry", "")).strip() or None
            strike = str(form.get("strike", "")).strip() or None
            if strike:
                Decimal(strike)
            if expiry:
                from datetime import date

                date.fromisoformat(expiry)
        except Exception as exc:  # noqa: BLE001
            return back(f"Not saved: {exc}")
        stats_since = str(form.get("stats_since", "")).strip() or None
        if stats_since:
            try:
                from datetime import date as _date

                _date.fromisoformat(stats_since)
            except ValueError:
                return back("Not saved: performance start date must be YYYY-MM-DD")
        try:
            min_vix = float(str(form.get("min_vix", "") or "0"))
        except ValueError:
            return back("Not saved: VIX floor must be a number")
        if not (0 <= min_vix <= 40):
            return back("Not saved: VIX floor must be 0-40")
        st.db.set_setting("min_vix", min_vix)
        st.db.set_setting("stats_since", stats_since)
        st.db.set_setting("lots", lots)
        st.db.set_setting("option_expiry", expiry)
        st.db.set_setting("option_strike", strike)
        st.db.set_setting("tradingview_enabled", form.get("tradingview_enabled") == "1")
        names = form.getlist("ind_name")
        indicators = []
        for i, name in enumerate(names):
            name = str(name).strip()
            if not name:
                continue
            if not all(c.isalnum() or c in "-_" for c in name) or len(name) > 40:
                return back(f"Not saved: indicator name {name!r} may use letters, digits, - and _ only")
            if form.get(f"ind_remove_{i}") == "1":
                continue
            indicators.append({
                "name": name,
                "enabled": form.get(f"ind_enabled_{i}") == "1",
                "chartink": form.get(f"ind_chartink_{i}") == "1",
                "tradingview": form.get(f"ind_tradingview_{i}") == "1",
                "sides": [s for s in ("C", "P") if form.get(f"ind_side_{s}_{i}") == "1"],
                "chartink_scan_name": str(form.get(f"ind_scan_{i}", "")).strip(),
                "chartink_symbol": str(form.get(f"ind_symbol_{i}", "NIFTY")).strip().upper(),
            })
            stop_raw = str(form.get(f"ind_stop_{i}", "")).strip()
            if stop_raw:
                try:
                    stop_v = Decimal(stop_raw)
                except Exception:  # noqa: BLE001
                    return back(f"Not saved: stop % for {name} must be a number")
                if not (Decimal("1") <= stop_v <= Decimal("100")):
                    return back(f"Not saved: stop % for {name} must be 1-100")
                indicators[-1]["stop_pct"] = str(stop_v)
            internal = str(form.get(f"ind_internal_{i}", "")).strip()
            if internal:
                if internal not in STRATEGIES:
                    return back(f"Not saved: unknown internal strategy {internal!r}")
                indicators[-1]["internal"] = internal
        if len({i["name"] for i in indicators}) != len(indicators):
            return back("Not saved: duplicate indicator names")
        st.db.set_setting("indicators", indicators)
        st.broadcaster.notify()
        return back("Saved. Changes apply to the next alert.")

    @app.post("/admin/notify-test")
    async def notify_test(request: Request):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        st = S(request)
        if not st.notifier.enabled:
            return back("No phone channel configured: add WHATSAPP_PHONE + WHATSAPP_APIKEY (or Telegram) to the env file")
        ok = await st.notifier.send_now("✅ NIFTY algo: test message. Trade alerts will arrive here.")
        return back("Test message sent" if ok else f"Test message failed: {st.notifier.last.get('error')}")

    @app.post("/admin/levels")
    async def levels_plan(request: Request):
        """Daily breakout levels: the 'lvl_brk' strategy buys CE on a 5-minute close above
        ce_above and PE on a close below pe_below, only for candles that close inside [from, to]."""
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        st = S(request)
        form = await request.form()
        today = ist(st.clock.now()).date().isoformat()
        plans = [p for p in st.db.get_setting("daily_levels", []) or [] if p.get("date", "") >= today]
        if form.get("clear") == "1":
            st.db.set_setting("daily_levels", [p for p in plans if p.get("date") != today])
            return back("Today's levels removed")
        try:
            def num(name):
                raw = str(form.get(name, "")).strip()
                if not raw:
                    return None
                v = float(raw)
                if not 1000 <= v <= 100000:
                    raise ValueError(f"{name} looks wrong")
                return v
            ce, pe = num("ce_above"), num("pe_below")
            if ce is None and pe is None:
                raise ValueError("enter a CE level, a PE level or both")
            if ce is not None and pe is not None and pe >= ce:
                raise ValueError("PE level must be below the CE level")
            frm = str(form.get("from") or "09:20").strip()[:5]
            to = str(form.get("to") or "15:00").strip()[:5]
            for t in (frm, to):
                hh, mm = t.split(":")
                dt_time(int(hh), int(mm))
            if frm >= to:
                raise ValueError("'from' must be before 'to'")
        except Exception as exc:  # noqa: BLE001
            return back(f"Not saved: {exc}")
        plans.append({"date": today, "from": frm, "to": to, "ce_above": ce, "pe_below": pe,
                      "saved_at": ist(st.clock.now()).strftime("%H:%M")})
        st.db.set_setting("daily_levels", plans)
        text = (f"🧭 Levels {frm}-{to}: "
                + (f"CE if 5m close > {ce:,.2f}" if ce else "")
                + (" | " if ce and pe else "")
                + (f"PE if 5m close < {pe:,.2f}" if pe else ""))
        if settings.notify_daily:
            st.notifier.send(text)
        return back("Levels saved")

    @app.post("/admin/check-ip")
    async def check_ip(request: Request):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        import httpx

        st = S(request)
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get("https://checkip.amazonaws.com")
                observed = r.text.strip()
            result = {"observed": observed, "configured": settings.configured_elastic_ip,
                      "match": observed == settings.configured_elastic_ip, "at": ist_str(to_iso(st.clock.now()))}
        except Exception as exc:  # noqa: BLE001
            result = {"observed": None, "configured": settings.configured_elastic_ip, "match": False,
                      "error": str(exc), "at": ist_str(to_iso(st.clock.now()))}
        st.db.set_setting("ip_check", result)
        return back("IP checked")

    # ------------------------------------------------------------ backtest
    @app.get("/backtest", response_class=HTMLResponse)
    async def backtest_page(request: Request):
        sess = session_of(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        st = S(request)
        return templates.TemplateResponse(request, "backtest.html", {
            "csrf": sess["csrf"], "mode": settings.trading_mode, "job": st.backtest_job,
            "result": st.db.get_setting("backtest_last"), "strategies": STRATEGIES,
            "compare": st.db.get_setting("backtest_compare"),
            "settings_entry_from": settings.entry_start.strftime("%H:%M"),
            "settings_entry_to": settings.entry_end.strftime("%H:%M"),
            "settings_max_trades": settings.max_trades_per_day,
            "available": st.signals.source is not None, "msg": request.query_params.get("msg"),
            "settings_cooldown": settings.cooldown_after_loss_min,
            "settings_stop_pct": settings.initial_stop_pct,
        })

    @app.get("/backtest.csv")
    async def backtest_csv(request: Request):
        if session_of(request) is None:
            return RedirectResponse("/login", status_code=303)
        import csv
        import io

        result = S(request).db.get_setting("backtest_last") or {"trades": []}
        buf = io.StringIO()
        cols = ["strategy", "side", "entry_time", "exit_time", "entry_index", "entry_premium", "exit_premium",
                "reason", "pnl", "charges", "stop_pct"]
        w = csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for t in result.get("trades", []):
            w.writerow({k: t.get(k) for k in cols})
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=backtest_trades.csv"})

    @app.get("/backtest_compare.csv")
    async def backtest_compare_csv(request: Request):
        if session_of(request) is None:
            return RedirectResponse("/login", status_code=303)
        import csv
        import io

        result = S(request).db.get_setting("backtest_compare") or {"rows": []}
        buf = io.StringIO()
        cols = ["strategy", "setting", "trades", "win_rate", "net_early", "net_late", "net_total", "max_drawdown",
                "both_positive", "vs_baseline"]
        w = csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for r in result.get("rows", []):
            w.writerow({k: r.get(k) for k in cols})
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=backtest_compare.csv"})

    @app.post("/admin/backtest")
    async def start_backtest(request: Request):
        if not await require_csrf(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        from . import backtest as bt

        st = S(request)
        if st.signals.source is None:
            return RedirectResponse("/backtest?msg=Backtest needs MARKET_DATA=kite and a Kite login", status_code=303)
        if st.backtest_job["running"]:
            return RedirectResponse("/backtest?msg=A backtest is already running", status_code=303)
        form = await request.form()
        try:
            days = int(form.get("days", "60"))
            if days not in (30, 60, 90, 180):
                raise ValueError("days must be 30, 60, 90 or 180")
            premium = Decimal(str(form.get("premium", "120")))
            delta = Decimal(str(form.get("delta", "0.5")))
            stop_pct = Decimal(str(form.get("stop_pct") or settings.initial_stop_pct))
            if not (Decimal("1") <= stop_pct <= Decimal("100")):
                raise ValueError("initial stop must be 1-100%")
            cooldown = int(form.get("cooldown") or "0")
            if not (0 <= cooldown <= 120):
                raise ValueError("cooldown must be 0-120 minutes")
            adx_min = float(form.get("adx_min") or "0")
            if not (0 <= adx_min <= 60):
                raise ValueError("ADX minimum must be 0-60")
            htf = int(form.get("htf") or "0")
            if htf not in (0, 15, 30, 60):
                raise ValueError("higher timeframe must be 0, 15, 30 or 60 minutes")
            atr_mult = float(form.get("atr_mult") or "0")
            if not (0 <= atr_mult <= 5):
                raise ValueError("ATR stop multiple must be 0-5")
            theta = Decimal(str(form.get("theta") or "0"))
            if not (Decimal("0") <= theta <= Decimal("20")):
                raise ValueError("time decay must be 0-20 per hour")
            extra = Decimal(str(form.get("extra") or "0"))
            if not (Decimal("0") <= extra <= Decimal("1000")):
                raise ValueError("extra cost per trade must be 0-1000")
            if not (Decimal("10") <= premium <= Decimal("1000")) or not (Decimal("0.1") <= delta <= Decimal("1")):
                raise ValueError("premium must be 10-1000 and delta 0.1-1")
            def hhmm(name, default):
                raw = (form.get(name) or "").strip()
                if not raw:
                    return default
                hh, mm = raw.split(":")[:2]
                return dt_time(int(hh), int(mm))

            entry_from = hhmm("entry_from", settings.entry_start)
            entry_to = hhmm("entry_to", settings.entry_end)
            if not (dt_time(9, 15) <= entry_from < entry_to <= dt_time(15, 15)):
                raise ValueError("entry window must be inside 09:15-15:15 and start before it ends")
            max_trades = int(form.get("max_trades") or settings.max_trades_per_day)
            if not (1 <= max_trades <= 20):
                raise ValueError("max trades a day must be 1-20")
            skip_days = frozenset({1}) if form.get("skip_tue") else frozenset()
            mode = "compare" if form.get("mode") == "compare" else "single"
            keys = [k for k in form.getlist("strategy") if k in STRATEGIES]
            if not keys:
                raise ValueError("choose at least one strategy")
        except Exception as exc:  # noqa: BLE001
            return RedirectResponse(f"/backtest?msg=Not started: {exc}", status_code=303)
        lot = next((i.lot_size for i in st.resolver._instruments), 65) if st.resolver._instruments else 65
        params = bt.Params(
            premium=premium, delta=delta, lot_size=lot, lots=int(st.db.get_setting("lots", settings.lots)),
            initial_stop_pct=stop_pct, entry_start=entry_from,
            entry_end=entry_to, square_off=settings.square_off,
            max_trades_per_day=max_trades, max_daily_loss=settings.max_daily_loss,
            extra_cost_per_trade=extra, cooldown_after_loss_min=cooldown,
            adx_min=adx_min, htf_minutes=htf, atr_stop_mult=atr_mult, skip_weekdays=skip_days,
            theta_per_hour=theta,
        )
        setup = {"days": days, "premium": str(premium), "delta": str(delta), "extra": str(extra),
                 "cooldown": cooldown, "stop_pct": str(stop_pct), "adx_min": adx_min, "htf": htf,
                 "atr_mult": atr_mult, "lot_size": lot, "lots": params.lots,
                 "entry_from": entry_from.strftime("%H:%M"), "entry_to": entry_to.strftime("%H:%M"),
                 "max_trades": max_trades, "skip_tue": bool(skip_days), "theta": str(theta)}
        st.backtest_job.update({"running": True, "started": ist_str(to_iso(st.clock.now())), "error": None})

        async def job():
            try:
                candles, daily = await asyncio.to_thread(bt.fetch_history, st.signals.source, st.clock.now(), days)
                if not candles:
                    raise RuntimeError("Kite returned no candles (is Kite logged in today?)")
                extra = {}
                vix = await asyncio.to_thread(bt.fetch_vix, st.signals.source, st.clock.now(), days)
                if vix:
                    extra["vix"] = vix
                if bt.needs_breadth(keys):
                    from .signals.breadth import fetch_breadth

                    now = st.clock.now()
                    extra["hw"] = await asyncio.to_thread(fetch_breadth, st.signals.source,
                                                          now - timedelta(days=days), now)
                if mode == "compare":
                    result = await asyncio.to_thread(bt.compare, candles, daily, keys, params, extra)
                    result.update(setup, ran_at=ist_str(to_iso(st.clock.now())))
                    st.db.set_setting("backtest_compare", result)
                else:
                    result = await asyncio.to_thread(bt.run, candles, daily, keys, params, extra)
                    result.update(setup, ran_at=ist_str(to_iso(st.clock.now())))
                    st.db.set_setting("backtest_last", result)
            except Exception as exc:  # noqa: BLE001
                log.exception("backtest failed")
                st.backtest_job["error"] = str(exc)
            finally:
                st.backtest_job["running"] = False

        st.backtest_task = asyncio.create_task(job())
        what = "Compare settings" if mode == "compare" else "Backtest"
        return RedirectResponse(f"/backtest?msg={what} started", status_code=303)

    # ------------------------------------------------------------ Kite daily login
    @app.get("/kite/login")
    async def kite_login(request: Request):
        if session_of(request) is None:
            return RedirectResponse("/login", status_code=303)
        st = S(request)
        if not st.kite.configured:
            return back("Kite API key/secret are not configured on the server")
        return RedirectResponse(st.kite.login_url(), status_code=303)

    @app.get("/kite/callback")
    async def kite_callback(request: Request):
        if session_of(request) is None:
            return RedirectResponse("/login", status_code=303)
        st = S(request)
        token = request.query_params.get("request_token")
        if request.query_params.get("status") != "success" or not token:
            return back("Kite login was not completed")
        try:
            await asyncio.to_thread(st.kite.complete_login, token)
        except Exception as exc:  # noqa: BLE001
            log.error("kite login failed: %s", exc)
            return back("Kite login failed. Try again.")
        if settings.market_data == "kite":
            await st.feed.stop()
            await st.feed.start()
            st.resolver._loaded_on = None  # reload instruments with the new session
        return back("Kite login OK for today")

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_BODY:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    return app


def plans_today(st) -> list[dict]:
    today = ist(st.clock.now()).date().isoformat()
    return [p for p in st.db.get_setting("daily_levels", []) or [] if p.get("date") == today]


def app_factory() -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return create_app()
