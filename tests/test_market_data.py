import time as _time
from datetime import datetime, timezone
from decimal import Decimal as D

from app.market_data import parse_kite_tick


def test_kite_naive_timestamps_are_server_local_time():
    # kiteconnect: datetime.fromtimestamp(epoch) -> naive local time of the machine running it
    epoch = int(_time.time())
    raw = {"instrument_token": 256265, "last_price": 24012.35,
           "exchange_timestamp": datetime.fromtimestamp(epoch)}
    now = datetime.now(timezone.utc)
    tick = parse_kite_tick(raw, now)
    assert tick.exchange_ts == datetime.fromtimestamp(epoch, tz=timezone.utc)
    assert abs((now - tick.exchange_ts).total_seconds()) < 5
    assert tick.ltp == D("24012.35") and tick.atp is None


def test_kite_option_tick_with_atp():
    raw = {"instrument_token": 1, "last_price": 120.5, "average_traded_price": 119.8,
           "last_trade_time": datetime.fromtimestamp(int(_time.time()))}
    tick = parse_kite_tick(raw, datetime.now(timezone.utc))
    assert tick.atp == D("119.8") and tick.exchange_ts is not None
