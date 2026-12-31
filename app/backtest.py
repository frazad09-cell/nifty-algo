"""Backtest of the internal strategies on historical NIFTY 5-minute candles from Kite.

Kite keeps index history but not the prices of expired option contracts, so option premiums are MODELLED:
an ATM option is assumed to start at `premium` and move by `delta` x the index move (no theta, gamma or IV
change). The trade rules are the live ones from app.strategy: 3% initial stop on premium, Rs 500/1000/1500
trailing floors, Rs 2,000 target, entries only in the entry window, square-off, per-strategy daily limits.

Signals use the close of a completed candle; the entry is the next candle's open. Inside each later candle
the adverse extreme is checked before the favourable one (pessimistic), and a gap through the stop or target
at a candle's open exits at that open. P&L is shown gross and net of
estimated Zerodha charges per round trip (app.charges) plus an optional extra amount per trade for slippage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from . import strategy as rules
from .charges import total as charges_total
from .clock import IST
from .signals import indicators as ind
from .signals.strategies import STRATEGIES, Candle, DayHLC, htf_trend

FIVE = timedelta(minutes=5)


@dataclass
class Params:
    premium: Decimal = Decimal("120")
    delta: Decimal = Decimal("0.5")
    lot_size: int = 65
    lots: int = 1
    tick: Decimal = Decimal("0.05")
    initial_stop_pct: Decimal = Decimal("3")
    entry_start: time = time(9, 20)
    entry_end: time = time(15, 0)
    square_off: time = time(15, 15)
    max_trades_per_day: int = 5
    max_daily_loss: Decimal = Decimal("3000")
    cooldown_after_loss_min: int = 0  # no new entry for N minutes after a losing exit (same strategy)
    extra_cost_per_trade: Decimal = Decimal("0")  # optional slippage allowance on top of the computed charges
    # optional filters (0 = off)
    adx_min: float = 0  # enter only when ADX(14) on 5m candles is at least this (skips sideways markets)
    htf_minutes: int = 0  # enter only in the direction of the 15/30/60-minute trend (close vs EMA20)
    atr_stop_mult: float = 0  # initial stop = this x ATR(14) of 5m candles in index points, via delta
    theta_per_hour: Decimal = Decimal("0")  # premium lost per hour held (time decay), Rs per unit; 0 = ignored
    breakeven_at: Decimal = Decimal("500")  # peak P&L at which the stop moves to break-even (live rule: 500)
    skip_weekdays: frozenset = frozenset()  # no new entries on these weekdays (0=Mon ... 1=Tue = NIFTY expiry)
    max_signal_candle_pct: float = 0  # skip a signal whose 5m candle range (high-low) is above this % of price
    min_vix: float = 0  # trade only on days when India VIX opened at or above this (needs ctx["vix"])
    max_cpr_width_pct: float = 0  # skip days whose CPR (from the previous day's H/L/C) is wider than this % of pivot

    @property
    def qty(self) -> int:
        return self.lot_size * self.lots


def prev_day_map(daily: list[Candle], dates: set[date]) -> dict[date, DayHLC]:
    days = sorted(daily, key=lambda c: c.start)
    out: dict[date, DayHLC] = {}
    for d in dates:
        before = [x for x in days if x.start.astimezone(IST).date() < d]
        if before:
            out[d] = DayHLC(before[-1].high, before[-1].low, before[-1].close)
    return out


def _round(p: Decimal, tick: Decimal) -> Decimal:
    return (p / tick).quantize(Decimal("1")) * tick


OPEN_T = time(9, 15)


def _decay(p: Params, entry_time: datetime, at: datetime) -> Decimal:
    """Time decay since entry, in premium points (linear within the day; positions never stay overnight)."""
    if not p.theta_per_hour:
        return Decimal(0)
    hours = Decimal(str(max((at - entry_time).total_seconds(), 0) / 3600))
    return p.theta_per_hour * hours


def simulate_strategy(key: str, candles: list[Candle], ctx: dict, p: Params) -> list[dict]:
    sd = STRATEGIES[key]
    states = sd.fn(candles, ctx)
    hi = [float(c.high) for c in candles]
    lo = [float(c.low) for c in candles]
    cl = [float(c.close) for c in candles]
    adx_s = ind.adx(hi, lo, cl) if p.adx_min else None
    atr_s = ind.atr(hi, lo, cl) if p.atr_stop_mult else None
    htf = htf_trend(candles, p.htf_minutes) if p.htf_minutes else None
    trades: list[dict] = []
    pos: dict | None = None
    day_trades: dict[date, int] = {}
    day_pnl: dict[date, Decimal] = {}
    cool_until: datetime | None = None
    qty = p.qty
    target_px_offset = rules.FINAL_TARGET / qty
    tiers = rules.TIERS if p.breakeven_at == Decimal("500") else rules.tiers_with_breakeven_at(p.breakeven_at)

    for i, c in enumerate(candles):
        start = c.start.astimezone(IST)
        d = start.date()
        close_t = (start + FIVE).time()

        if pos is not None:
            direction = pos["dir"]
            adverse, favourable = (c.low, c.high) if direction > 0 else (c.high, c.low)
            points = [("adverse", adverse), ("favourable", favourable), ("close", c.close)]
            if pos["entry_i"] != i:
                points.insert(0, ("open", c.open))
            for kind, idx_px in points:
                move = Decimal(str(idx_px)) - pos["entry_idx"]
                decay = _decay(p, pos["entry_time"], start if kind == "open" else start + FIVE)
                prem = _round(pos["entry_prem"] + direction * p.delta * move - decay, p.tick)
                prem = max(prem, p.tick)
                ev = rules.evaluate(pos["state"], pos["entry_prem"], qty, prem, p.tick, tiers)
                pos["state"] = ev.state
                if ev.exit_reason:
                    if kind == "open":
                        exit_prem = prem
                    elif ev.exit_reason == rules.EXIT_TARGET:
                        exit_prem = rules.round_up_tick(pos["entry_prem"] + target_px_offset, p.tick)
                    else:
                        exit_prem = ev.state.stop_price
                    _close(trades, pos, key, start, exit_prem, ev.exit_reason, qty, day_pnl)
                    if p.cooldown_after_loss_min and Decimal(trades[-1]["pnl"]) < 0:
                        # the exit happened inside this candle; count the cooldown from its close
                        cool_until = start + FIVE + timedelta(minutes=p.cooldown_after_loss_min)
                    pos = None
                    break
            if pos is not None and close_t >= p.square_off:
                move = Decimal(str(c.close)) - pos["entry_idx"]
                decay = _decay(p, pos["entry_time"], start + FIVE)
                prem = max(_round(pos["entry_prem"] + direction * p.delta * move - decay, p.tick), p.tick)
                _close(trades, pos, key, start + FIVE, prem, "SQUARE_OFF", qty, day_pnl)
                pos = None

        if pos is None and i + 1 < len(candles) and i > 0:
            nxt = candles[i + 1]
            if nxt.start.astimezone(IST).date() != d:
                continue
            sig = states[i] if states[i] != 0 and states[i] != states[i - 1] else 0
            if not sig:
                continue
            if not (p.entry_start <= close_t < p.entry_end):
                continue
            if d.weekday() in p.skip_weekdays:
                continue
            if day_trades.get(d, 0) >= p.max_trades_per_day:
                continue
            if day_pnl.get(d, Decimal(0)) <= -p.max_daily_loss:
                continue
            if cool_until is not None and start + FIVE < cool_until:
                continue
            if adx_s is not None and (adx_s[i] is None or adx_s[i] < p.adx_min):
                continue
            if htf is not None and htf[i] != sig:
                continue
            if p.max_signal_candle_pct and (c.high - c.low) * 100 / c.close > p.max_signal_candle_pct:
                continue  # the move already happened inside the signal candle: entering now chases it
            if p.max_cpr_width_pct:
                pd_ = (ctx.get("prev_day") or {}).get(d)
                if pd_ is None or cpr_width_pct(pd_) > p.max_cpr_width_pct:
                    continue
            if p.min_vix:
                v = (ctx.get("vix") or {}).get(d)
                if v is None or v < p.min_vix:
                    continue
            stop_pct = p.initial_stop_pct
            if atr_s is not None:
                # stop distance in index points -> premium points via delta -> % of entry premium, kept 2-25%
                pts = Decimal(str(atr_s[i])) * Decimal(str(p.atr_stop_mult)) * p.delta
                stop_pct = min(max(pts * 100 / p.premium, Decimal(2)), Decimal(25)).quantize(Decimal("0.01"))
            day_trades[d] = day_trades.get(d, 0) + 1
            pos = {
                "dir": sig, "entry_i": i + 1, "entry_idx": Decimal(str(nxt.open)), "entry_prem": p.premium,
                "entry_time": nxt.start.astimezone(IST),
                "state": rules.initial_state(p.premium, p.tick, stop_pct), "stop_pct": stop_pct,
            }
    return trades


def _close(trades, pos, key, at: datetime, exit_prem: Decimal, reason: str, qty: int, day_pnl) -> None:
    pnl = (exit_prem - pos["entry_prem"]) * qty
    d = pos["entry_time"].date()
    day_pnl[d] = day_pnl.get(d, Decimal(0)) + pnl
    trades.append({
        "strategy": key, "side": "CE" if pos["dir"] > 0 else "PE",
        "entry_time": pos["entry_time"].strftime("%Y-%m-%d %H:%M"), "exit_time": at.strftime("%Y-%m-%d %H:%M"),
        "entry_index": float(pos["entry_idx"]), "entry_premium": str(pos["entry_prem"]),
        "exit_premium": str(exit_prem), "reason": reason, "pnl": str(pnl),
        "charges": str(charges_total(pos["entry_prem"], exit_prem, qty)),
        "stop_pct": str(pos.get("stop_pct", "")),
    })


def summarize(key: str, trades: list[dict], extra_cost_per_trade: Decimal = Decimal("0")) -> dict:
    pnls = [Decimal(t["pnl"]) for t in trades]
    costs = sum((Decimal(t.get("charges") or 0) for t in trades), Decimal(0)) + extra_cost_per_trade * len(trades)
    wins = sum(1 for x in pnls if x > 0)
    cum = peak = Decimal(0)
    max_dd = Decimal(0)
    for x in pnls:
        cum += x
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    days = {t["entry_time"][:10] for t in trades}
    return {
        "strategy": key, "title": STRATEGIES[key].title, "trades": len(trades), "wins": wins,
        "losses": sum(1 for x in pnls if x < 0),
        "win_rate": f"{wins * 100 / len(trades):.0f}%" if trades else "",
        "targets": sum(1 for t in trades if t["reason"] == rules.EXIT_TARGET),
        "stops": sum(1 for t in trades if t["reason"].startswith(("STOP_LOSS", "TRAIL_STOP"))),
        "square_offs": sum(1 for t in trades if t["reason"] == "SQUARE_OFF"),
        "total_pnl": str(sum(pnls, Decimal(0))),
        "avg_pnl": str((sum(pnls, Decimal(0)) / len(pnls)).quantize(Decimal("0.01"))) if pnls else None,
        "best": str(max(pnls)) if pnls else None, "worst": str(min(pnls)) if pnls else None,
        "max_drawdown": str(max_dd), "trading_days": len(days),
        "costs": str(costs),
        "net_pnl": str(sum(pnls, Decimal(0)) - costs),
    }


def needs_breadth(keys: list[str]) -> bool:
    return any("hw" in STRATEGIES[k].needs for k in keys if k in STRATEGIES)


def run(candles: list[Candle], daily: list[Candle], keys: list[str], p: Params, extra_ctx: dict | None = None) -> dict:
    candles = sorted(candles, key=lambda c: c.start)
    dates = {c.start.astimezone(IST).date() for c in candles}
    ctx = {"prev_day": prev_day_map(daily, dates), **(extra_ctx or {})}
    summary, all_trades = [], []
    for key in keys:
        trades = simulate_strategy(key, candles, ctx, p)
        summary.append(summarize(key, trades, p.extra_cost_per_trade))
        all_trades.extend(trades)
    all_trades.sort(key=lambda t: t["entry_time"])
    first = candles[0].start.astimezone(IST).strftime("%d-%b-%Y") if candles else ""
    last = candles[-1].start.astimezone(IST).strftime("%d-%b-%Y") if candles else ""
    return {"summary": summary, "trades": all_trades, "from": first, "to": last, "candles": len(candles),
            "sessions": len(dates)}


# ---------------------------------------------------------------- compare settings
def split_date(candles: list[Candle]) -> date | None:
    """The first session of the second half: trades before it are the 'earlier' half, from it the 'later' half."""
    dates = sorted({c.start.astimezone(IST).date() for c in candles})
    return dates[len(dates) // 2] if len(dates) >= 2 else None


def compare_variants(base: Params, has_vix: bool = False) -> list[tuple[str, Params]]:
    """Baseline plus one change at a time. A short, fixed list (not every combination) on purpose: the more
    settings you try on the same history, the more likely one looks good by luck."""
    from dataclasses import replace

    out = [("Baseline (your settings)", base)]

    def add(label, **kw):
        v = replace(base, **kw)
        if v != base:
            out.append((label, v))

    for sp in (Decimal("8"), Decimal("12"), Decimal("15"), Decimal("20")):
        add(f"Stop {sp}%", initial_stop_pct=sp, atr_stop_mult=0)
    add("No initial stop (trailing floors only)", initial_stop_pct=Decimal("100"), atr_stop_mult=0)
    for m in (0, 15, 60):
        add("Trend filter off" if m == 0 else f"Trend filter {m}m", htf_minutes=m)
    add("Entries 09:30-14:30 only", entry_start=max(base.entry_start, time(9, 30)),
        entry_end=min(base.entry_end, time(14, 30)))
    add("No entries after 13:00", entry_end=min(base.entry_end, time(13, 0)))
    for n in (1, 2):
        if n < base.max_trades_per_day:
            add(f"Max {n} trade{'s' if n > 1 else ''} a day", max_trades_per_day=n)
    add("Skip Tuesday (NIFTY expiry day)", skip_weekdays=base.skip_weekdays | {1})
    for be in (Decimal("700"), Decimal("800")):
        add(f"Break-even stop from Rs {be} profit", breakeven_at=be)
    add("Cooldown 30 min after a loss", cooldown_after_loss_min=max(base.cooldown_after_loss_min, 30))
    for pct in (0.2, 0.3):
        add(f"Skip if the signal candle is bigger than {pct}%", max_signal_candle_pct=pct)
    for w in (0.25, 0.4):
        add(f"Skip days with a CPR wider than {w}%", max_cpr_width_pct=w)
    if has_vix:
        for v in (12, 13, 14):
            add(f"India VIX at open >= {v}", min_vix=v)
    return out


def _net(t: dict, extra: Decimal) -> Decimal:
    return Decimal(t["pnl"]) - Decimal(t.get("charges") or 0) - extra


def compare(candles: list[Candle], daily: list[Candle], keys: list[str], base: Params,
            extra_ctx: dict | None = None) -> dict:
    """Run every strategy under each variant; net P&L for the earlier and later half of the period separately.

    Pick settings on the earlier half and check them on the later half without changing anything: a setting
    that is only good in one half is probably luck."""
    candles = sorted(candles, key=lambda c: c.start)
    dates = {c.start.astimezone(IST).date() for c in candles}
    ctx = {"prev_day": prev_day_map(daily, dates), **(extra_ctx or {})}
    cut = split_date(candles)
    cut_s = cut.isoformat() if cut else "9999-12-31"
    rows = []
    for key in keys:
        base_total = None
        for label, p in compare_variants(base, bool(ctx.get("vix"))):
            trades = simulate_strategy(key, candles, ctx, p)
            summ = summarize(key, trades, p.extra_cost_per_trade)
            early = sum((_net(t, p.extra_cost_per_trade) for t in trades if t["entry_time"][:10] < cut_s), Decimal(0))
            late = sum((_net(t, p.extra_cost_per_trade) for t in trades if t["entry_time"][:10] >= cut_s), Decimal(0))
            total = early + late
            if base_total is None:
                base_total = total
            rows.append({
                "strategy": key, "setting": label, "trades": len(trades), "win_rate": summ["win_rate"],
                "net_early": str(early.quantize(Decimal("1"))), "net_late": str(late.quantize(Decimal("1"))),
                "net_total": str(total.quantize(Decimal("1"))), "max_drawdown": summ["max_drawdown"],
                "both_positive": early > 0 and late > 0,
                "vs_baseline": str((total - base_total).quantize(Decimal("1"))),
            })
    first = candles[0].start.astimezone(IST).strftime("%d-%b-%Y") if candles else ""
    last = candles[-1].start.astimezone(IST).strftime("%d-%b-%Y") if candles else ""
    return {"rows": rows, "from": first, "to": last, "sessions": len(dates),
            "split": cut.strftime("%d-%b-%Y") if cut else "", "variants": [v[0] for v in compare_variants(base)]}


def cpr_width_pct(pd_) -> float:
    """Width of the central pivot range (|TC - BC|) as % of the pivot, from one day's high/low/close."""
    h, lo, c = float(pd_.high), float(pd_.low), float(pd_.close)
    pivot = (h + lo + c) / 3
    return abs((h + lo) / 2 - pivot) * 2 * 100 / pivot


INDIA_VIX_TOKEN = 264969


def fetch_vix(source, now: datetime, days: int) -> dict[date, float]:
    """India VIX opening value per day (one daily-candle request); {} if Kite does not return it."""
    try:
        rows = source.fetch(INDIA_VIX_TOKEN, now - timedelta(days=days + 5), now, "day")
    except Exception:  # noqa: BLE001
        return {}
    return {c.start.astimezone(IST).date(): float(c.open) for c in rows}


def fetch_history(source, now: datetime, days: int) -> tuple[list[Candle], list[Candle]]:
    """Fetch 5-minute candles in chunks of at most 90 days (Kite allows 100 per request) plus daily candles."""
    from .instruments import NIFTY_SPOT_TOKEN

    end = now
    start = now - timedelta(days=days)
    candles: list[Candle] = []
    cur = start
    while cur < end:
        chunk_end = min(cur + timedelta(days=90), end)
        candles.extend(source.fetch(NIFTY_SPOT_TOKEN, cur, chunk_end, "5minute"))
        cur = chunk_end
    seen, uniq = set(), []
    for c in sorted(candles, key=lambda c: c.start):
        if c.start not in seen and c.start + FIVE <= now:
            seen.add(c.start)
            uniq.append(c)
    daily = source.fetch(NIFTY_SPOT_TOKEN, start - timedelta(days=20), end, "day")
    return uniq, daily
