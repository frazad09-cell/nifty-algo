from datetime import date, datetime
from decimal import Decimal as D

import pytest

from app.clock import IST
from app.instruments import (
    DemoInstrumentSource,
    InstrumentResolver,
    ResolutionError,
    from_kite_rows,
)

WED = datetime(2026, 12, 16, 10, 0, tzinfo=IST)


def resolver(today=date(2026, 12, 16)):
    return InstrumentResolver(DemoInstrumentSource(today))


def test_nearest_expiry_and_strike_and_quantity_inputs():
    r = resolver()
    ce = r.resolve("C", D("24012.35"), WED)
    assert ce.option_type == "CE" and ce.strike == D("24000") and ce.expiry == date(2026, 12, 22)
    pe = r.resolve("P", D("24038"), WED)
    assert pe.option_type == "PE" and pe.strike == D("24050")
    assert ce.lot_size == 65


def test_tie_breaks_to_lower_strike():
    assert resolver().resolve("C", D("24025"), WED).strike == D("24000")


def test_explicit_expiry_and_strike_are_honoured():
    i = resolver().resolve("P", D("24012"), WED, "2026-12-29", D("23500"))
    assert i.expiry == date(2026, 12, 29) and i.strike == D("23500") and i.option_type == "PE"


def test_unlisted_or_expired_configuration_errors():
    r = resolver()
    with pytest.raises(ResolutionError):
        r.resolve("C", D("24012"), WED, "2026-12-23")
    with pytest.raises(ResolutionError):
        r.resolve("C", D("24012"), WED, None, D("24010"))
    with pytest.raises(ResolutionError):
        r.resolve("C", D("24012"), WED, "2026-12-15")
    with pytest.raises(ResolutionError):
        r.resolve("X", D("24012"), WED)


def test_expiry_day_after_close_rolls_to_next_week():
    tue_late = datetime(2026, 12, 22, 15, 45, tzinfo=IST)
    r = resolver(date(2026, 12, 16))
    assert r.resolve("C", D("24000"), tue_late).expiry == date(2026, 12, 29)
    tue_open = datetime(2026, 12, 22, 10, 0, tzinfo=IST)
    assert r.resolve("C", D("24000"), tue_open).expiry == date(2026, 12, 22)


def test_kite_rows_parsing_keeps_only_nifty_options():
    rows = [
        {"instrument_token": 1, "tradingsymbol": "NIFTY26DEC24000CE", "name": "NIFTY", "segment": "NFO-OPT",
         "instrument_type": "CE", "expiry": date(2026, 12, 29), "strike": 24000.0, "lot_size": 65,
         "tick_size": 0.05, "exchange": "NFO"},
        {"instrument_token": 2, "tradingsymbol": "BANKNIFTY..", "name": "BANKNIFTY", "segment": "NFO-OPT",
         "instrument_type": "CE", "expiry": date(2026, 12, 29), "strike": 50000.0, "lot_size": 30,
         "tick_size": 0.05, "exchange": "NFO"},
        {"instrument_token": 3, "tradingsymbol": "NIFTY26DECFUT", "name": "NIFTY", "segment": "NFO-FUT",
         "instrument_type": "FUT", "expiry": date(2026, 12, 29), "strike": 0, "lot_size": 65,
         "tick_size": 0.1, "exchange": "NFO"},
    ]
    out = from_kite_rows(rows)
    assert len(out) == 1 and out[0].strike == D("24000") and out[0].tick_size == D("0.05")


def test_roll_skips_an_expiry_one_day_away():
    mon = datetime(2026, 12, 21, 10, 0, tzinfo=IST)  # Monday; nearest expiry Tue 22-Dec
    r = resolver(date(2026, 12, 21))
    assert r.resolve("C", D("24000"), mon).expiry == date(2026, 12, 22)  # roll off (default 0 here)
    assert r.resolve("C", D("24000"), mon, roll_days=1).expiry == date(2026, 12, 29)
    tue = datetime(2026, 12, 22, 10, 0, tzinfo=IST)  # expiry day itself
    assert resolver(date(2026, 12, 22)).resolve("C", D("24000"), tue, roll_days=1).expiry == date(2026, 12, 29)
    # far from expiry nothing changes
    assert resolver().resolve("C", D("24000"), WED, roll_days=1).expiry == date(2026, 12, 22)
    # an explicit expiry is never rolled
    assert r.resolve("C", D("24000"), mon, "2026-12-22", roll_days=1).expiry == date(2026, 12, 22)
