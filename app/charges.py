"""Estimated charges for one round trip (buy then sell) of NSE index options at Zerodha.

Rates from zerodha.com/charges (checked 21-Dec-2026). They change with budgets and exchange circulars, so check
that page now and then and update RATES. Values are estimates for comparing net results, not a contract note.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

RATES = {
    "brokerage_per_order": Decimal("20"),  # flat per executed order
    "stt_sell": Decimal("0.0015"),  # 0.15% of premium, sell side
    "exchange_txn": Decimal("0.0003553"),  # NSE 0.03553% of premium, both sides
    "sebi_per_crore": Decimal("10"),  # Rs 10 per crore of turnover
    "stamp_buy": Decimal("0.00003"),  # 0.003% of premium, buy side
    "gst": Decimal("0.18"),  # on brokerage + exchange + SEBI
}

CRORE = Decimal("10000000")
PAISA = Decimal("0.01")


def round_trip(buy_price, sell_price, qty: int, rates: dict | None = None) -> dict:
    """Charges for buying `qty` at `buy_price` and selling at `sell_price`. Returns each part and the total."""
    r = rates or RATES
    buy_val = Decimal(str(buy_price)) * qty
    sell_val = Decimal(str(sell_price)) * qty
    turnover = buy_val + sell_val
    brokerage = r["brokerage_per_order"] * 2
    stt = sell_val * r["stt_sell"]
    exchange = turnover * r["exchange_txn"]
    sebi = turnover * r["sebi_per_crore"] / CRORE
    stamp = buy_val * r["stamp_buy"]
    gst = (brokerage + exchange + sebi) * r["gst"]
    parts = {"brokerage": brokerage, "stt": stt, "exchange": exchange, "sebi": sebi, "stamp": stamp, "gst": gst}
    out = {k: v.quantize(PAISA, ROUND_HALF_UP) for k, v in parts.items()}
    out["total"] = sum(parts.values(), Decimal(0)).quantize(PAISA, ROUND_HALF_UP)
    return out


def total(buy_price, sell_price, qty: int) -> Decimal:
    return round_trip(buy_price, sell_price, qty)["total"]
