from decimal import Decimal as D

from app import backtest as bt
from app.charges import round_trip, total


def test_round_trip_breakdown_at_120_premium():
    c = round_trip(D("120"), D("116.40"), 65)
    # buy 7800, sell 7566, turnover 15366
    assert c["brokerage"] == D("40.00")
    assert c["stt"] == D("11.35")  # 0.15% of 7566
    assert c["exchange"] == D("5.46")  # 0.03553% of 15366
    assert c["stamp"] == D("0.23")  # 0.003% of 7800
    assert c["gst"] == D("8.18") or c["gst"] == D("8.19")
    assert D("65") <= c["total"] <= D("65.5")


def test_charges_grow_with_premium_but_brokerage_dominates():
    small, big = total(D("120"), D("150.80"), 65), total(D("300"), D("340"), 65)
    assert small < big
    assert D("40") * D("1.18") / small > D("0.65")  # brokerage + its GST is most of the bill at 1 lot


def test_backtest_trades_carry_charges():
    trades = [
        {"strategy": "macd", "pnl": "2002", "reason": "TARGET", "entry_time": "2026-12-16 10:00",
         "charges": str(total(D("120"), D("150.80"), 65))},
        {"strategy": "macd", "pnl": "-234", "reason": "STOP_LOSS", "entry_time": "2026-12-16 11:00",
         "charges": str(total(D("120"), D("116.40"), 65))},
    ]
    s = bt.summarize("macd", trades, D("10"))
    costs = D(trades[0]["charges"]) + D(trades[1]["charges"]) + D("20")
    assert D(s["costs"]) == costs and D(s["net_pnl"]) == D("1768") - costs
