"""Live order adapter for ONE Zerodha account via Kite Connect.

Used only when TRADING_MODE=live. Paper mode never constructs it. Orders are:
  * entry   : LIMIT BUY slightly above LTP (marketable limit; no plain MARKET orders)
  * stop    : SL (stop-loss LIMIT) SELL resting at the exchange; SL-M is not allowed for index options
  * target  : LIMIT SELL slightly below LTP after the resting SL order is cancelled
Every order carries a tag derived from the position id so a restart can find it again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

log = logging.getLogger("nifty.broker")

OPEN_STATES = {"OPEN", "TRIGGER PENDING", "OPEN PENDING", "VALIDATION PENDING", "PUT ORDER REQ RECEIVED",
               "MODIFY PENDING", "MODIFY VALIDATION PENDING", "AMO REQ RECEIVED"}
FINAL_STATES = {"COMPLETE", "CANCELLED", "REJECTED"}


@dataclass
class OrderState:
    order_id: str
    status: str
    filled_quantity: int
    average_price: Decimal | None
    tag: str | None = None
    status_message: str | None = None

    @property
    def is_final(self) -> bool:
        return self.status in FINAL_STATES


class Broker(Protocol):
    def place_entry(self, tradingsymbol: str, exchange: str, qty: int, price: Decimal,
                    product: str, tag: str) -> str: ...
    def place_stop(self, tradingsymbol: str, exchange: str, qty: int, trigger: Decimal,
                   price: Decimal, product: str, tag: str) -> str: ...
    def modify_stop(self, order_id: str, trigger: Decimal, price: Decimal) -> None: ...
    def place_exit(self, tradingsymbol: str, exchange: str, qty: int, price: Decimal,
                   product: str, tag: str) -> str: ...
    def cancel(self, order_id: str) -> None: ...
    def order_state(self, order_id: str) -> OrderState: ...
    def orders_by_tag(self, tag: str) -> list[OrderState]: ...


def _state_from_row(row: dict) -> OrderState:
    avg = row.get("average_price")
    return OrderState(
        order_id=str(row["order_id"]),
        status=str(row.get("status", "")),
        filled_quantity=int(row.get("filled_quantity") or 0),
        average_price=Decimal(str(avg)) if avg not in (None, 0, 0.0) else None,
        tag=row.get("tag"),
        status_message=row.get("status_message"),
    )


class KiteBroker:
    def __init__(self, kite) -> None:
        self.kite = kite

    def place_entry(self, tradingsymbol, exchange, qty, price, product, tag):
        return str(self.kite.place_order(
            variety=self.kite.VARIETY_REGULAR, exchange=exchange, tradingsymbol=tradingsymbol,
            transaction_type=self.kite.TRANSACTION_TYPE_BUY, quantity=qty, product=product,
            order_type=self.kite.ORDER_TYPE_LIMIT, price=float(price),
            validity=self.kite.VALIDITY_DAY, tag=tag,
        ))

    def place_stop(self, tradingsymbol, exchange, qty, trigger, price, product, tag):
        return str(self.kite.place_order(
            variety=self.kite.VARIETY_REGULAR, exchange=exchange, tradingsymbol=tradingsymbol,
            transaction_type=self.kite.TRANSACTION_TYPE_SELL, quantity=qty, product=product,
            order_type=self.kite.ORDER_TYPE_SL, price=float(price), trigger_price=float(trigger),
            validity=self.kite.VALIDITY_DAY, tag=tag,
        ))

    def modify_stop(self, order_id, trigger, price):
        self.kite.modify_order(
            variety=self.kite.VARIETY_REGULAR, order_id=order_id, order_type=self.kite.ORDER_TYPE_SL,
            trigger_price=float(trigger), price=float(price),
        )

    def place_exit(self, tradingsymbol, exchange, qty, price, product, tag):
        return str(self.kite.place_order(
            variety=self.kite.VARIETY_REGULAR, exchange=exchange, tradingsymbol=tradingsymbol,
            transaction_type=self.kite.TRANSACTION_TYPE_SELL, quantity=qty, product=product,
            order_type=self.kite.ORDER_TYPE_LIMIT, price=float(price),
            validity=self.kite.VALIDITY_DAY, tag=tag,
        ))

    def cancel(self, order_id):
        self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=order_id)

    def order_state(self, order_id):
        history = self.kite.order_history(order_id)
        if not history:
            raise RuntimeError(f"no history for order {order_id}")
        return _state_from_row(history[-1])

    def orders_by_tag(self, tag):
        return [_state_from_row(r) for r in self.kite.orders() if r.get("tag") == tag]


class FakeBroker:
    """In-memory exchange double used by tests and the live-mode dry demo. Never sends anything."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self._n = 0
        self.fill_entries = True
        self.fail_place_stop = False

    def _new(self, **kw) -> str:
        self._n += 1
        oid = f"F{self._n}"
        self.orders[oid] = {"order_id": oid, "filled_quantity": 0, "average_price": None, **kw}
        return oid

    def place_entry(self, tradingsymbol, exchange, qty, price, product, tag):
        self.calls.append(("entry", tradingsymbol, qty, price, tag))
        oid = self._new(kind="entry", qty=qty, price=price, tag=tag, status="OPEN")
        if self.fill_entries:
            self.fill(oid, price)
        return oid

    def place_stop(self, tradingsymbol, exchange, qty, trigger, price, product, tag):
        self.calls.append(("stop", tradingsymbol, qty, trigger, price, tag))
        if self.fail_place_stop:
            raise RuntimeError("stop rejected")
        return self._new(kind="stop", qty=qty, trigger=trigger, price=price, tag=tag,
                         status="TRIGGER PENDING")

    def modify_stop(self, order_id, trigger, price):
        self.calls.append(("modify", order_id, trigger, price))
        o = self.orders[order_id]
        if o["status"] in FINAL_STATES:
            raise RuntimeError(f"order {order_id} is {o['status']}")
        o["trigger"], o["price"] = trigger, price

    def place_exit(self, tradingsymbol, exchange, qty, price, product, tag):
        self.calls.append(("exit", tradingsymbol, qty, price, tag))
        oid = self._new(kind="exit", qty=qty, price=price, tag=tag, status="OPEN")
        self.fill(oid, price)
        return oid

    def cancel(self, order_id):
        self.calls.append(("cancel", order_id))
        o = self.orders[order_id]
        if o["status"] in FINAL_STATES:
            raise RuntimeError(f"order {order_id} is {o['status']}")
        o["status"] = "CANCELLED"

    def fill(self, order_id: str, price: Decimal) -> None:
        o = self.orders[order_id]
        o["status"] = "COMPLETE"
        o["filled_quantity"] = o["qty"]
        o["average_price"] = price

    def order_state(self, order_id):
        return _state_from_row(self.orders[order_id])

    def orders_by_tag(self, tag):
        return [_state_from_row(o) for o in self.orders.values() if o.get("tag") == tag]
