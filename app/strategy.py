"""Stop and target rules for one long option position (pure functions, Decimal money).

Gross P&L = (LTP - entry) x quantity, before charges.
Initial stop price = entry x (1 - initial_stop_pct/100), default 0.97. Initial displayed target = Rs 1,000.

Peak gross P&L milestones (highest eligible tier applies when a tick jumps several):
    >= 500  : stop floor Rs 0     , displayed target Rs 1,500
    >= 1000 : stop floor +Rs 500  , displayed target Rs 2,000
    >= 1500 : stop floor +Rs 1,000, displayed target Rs 2,000
    >= 2000 : exit at the observed LTP (TARGET)

A floor becomes a stop *price* of entry + floor / quantity, rounded UP to the contract tick so the
stop is never looser than the rule. The stop only ever tightens. A tick exits on the stop when
LTP <= stop price, and on the target when gross P&L >= 2,000. The target is checked first.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

FINAL_TARGET = Decimal("2000")
INITIAL_TARGET = Decimal("1000")

# (peak P&L threshold, stop floor in rupees, displayed target)
TIERS: tuple[tuple[Decimal, Decimal, Decimal], ...] = (
    (Decimal("500"), Decimal("0"), Decimal("1500")),
    (Decimal("1000"), Decimal("500"), Decimal("2000")),
    (Decimal("1500"), Decimal("1000"), Decimal("2000")),
)

def tiers_with_breakeven_at(amount: Decimal) -> tuple[tuple[Decimal, Decimal, Decimal], ...]:
    """The standard tiers, but the stop moves to break-even (floor Rs 0) only once peak P&L reaches `amount`."""
    return ((amount, Decimal("0"), Decimal("1500")),) + TIERS[1:]


EXIT_TARGET = "TARGET"
EXIT_STOP = "STOP_LOSS"


def round_up_tick(price: Decimal, tick: Decimal) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_CEILING) * tick


def round_down_tick(price: Decimal, tick: Decimal) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def gross_pnl(entry: Decimal, ltp: Decimal, quantity: int) -> Decimal:
    return (ltp - entry) * quantity


@dataclass(frozen=True)
class TrailState:
    peak_pnl: Decimal
    stop_price: Decimal
    stop_floor: Decimal | None  # None = still on the initial % stop
    display_target: Decimal


def initial_state(
    entry: Decimal, tick: Decimal, initial_stop_pct: Decimal = Decimal("3")
) -> TrailState:
    stop = round_up_tick(entry * (Decimal(100) - initial_stop_pct) / Decimal(100), tick)
    return TrailState(
        peak_pnl=Decimal("0"),
        stop_price=stop,
        stop_floor=None,
        display_target=INITIAL_TARGET,
    )


def stop_reason(state: TrailState) -> str:
    if state.stop_floor is None:
        return EXIT_STOP
    return f"TRAIL_STOP_{int(state.stop_floor)}"


@dataclass(frozen=True)
class Evaluation:
    state: TrailState
    pnl: Decimal
    exit_reason: str | None
    stop_changed: bool


def evaluate(
    state: TrailState, entry: Decimal, quantity: int, ltp: Decimal, tick: Decimal,
    tiers: tuple[tuple[Decimal, Decimal, Decimal], ...] = TIERS,
) -> Evaluation:
    """Apply one fresh LTP observation. `tiers` is only changed by the backtest to try other trailing steps."""
    pnl = gross_pnl(entry, ltp, quantity)
    peak = max(state.peak_pnl, pnl)
    new = replace(state, peak_pnl=peak)

    if pnl >= FINAL_TARGET:
        return Evaluation(new, pnl, EXIT_TARGET, False)

    floor = state.stop_floor
    target = state.display_target
    for threshold, tier_floor, tier_target in tiers:
        if peak >= threshold:
            if floor is None or tier_floor > floor:
                floor = tier_floor
            target = max(target, tier_target)

    stop = state.stop_price
    if floor is not None:
        floor_price = round_up_tick(entry + floor / Decimal(quantity), tick)
        stop = max(stop, floor_price)  # a stop can only tighten
    stop_changed = stop != state.stop_price
    new = replace(new, stop_price=stop, stop_floor=floor, display_target=target)

    if ltp <= stop:
        return Evaluation(new, pnl, stop_reason(new), stop_changed)
    return Evaluation(new, pnl, None, stop_changed)
