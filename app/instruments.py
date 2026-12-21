"""NIFTY option contract resolution from instrument metadata (Kite NFO instrument dump)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Protocol

NIFTY_SPOT_TOKEN = 256265  # NSE:NIFTY 50 index token on Kite
EXPIRY_CUTOFF = time(15, 30)


class ResolutionError(Exception):
    pass


@dataclass(frozen=True)
class Instrument:
    instrument_token: int
    exchange: str
    tradingsymbol: str
    name: str
    expiry: date
    strike: Decimal
    option_type: str  # CE | PE
    lot_size: int
    tick_size: Decimal


class InstrumentSource(Protocol):
    def load(self) -> list[Instrument]: ...


def from_kite_rows(rows: Iterable[dict]) -> list[Instrument]:
    out: list[Instrument] = []
    for r in rows:
        if r.get("name") != "NIFTY" or r.get("segment") != "NFO-OPT":
            continue
        if r.get("instrument_type") not in ("CE", "PE"):
            continue
        expiry = r["expiry"]
        if isinstance(expiry, str):
            expiry = date.fromisoformat(expiry)
        elif isinstance(expiry, datetime):
            expiry = expiry.date()
        out.append(
            Instrument(
                instrument_token=int(r["instrument_token"]),
                exchange=r.get("exchange", "NFO"),
                tradingsymbol=r["tradingsymbol"],
                name="NIFTY",
                expiry=expiry,
                strike=Decimal(str(r["strike"])),
                option_type=r["instrument_type"],
                lot_size=int(r["lot_size"]),
                tick_size=Decimal(str(r["tick_size"])),
            )
        )
    return out


class KiteInstrumentSource:
    def __init__(self, kite) -> None:
        self.kite = kite

    def load(self) -> list[Instrument]:
        return from_kite_rows(self.kite.instruments("NFO"))


class DemoInstrumentSource:
    """Deterministic synthetic NIFTY chain for the local demo and tests (NOT real contracts)."""

    def __init__(self, today: date, lot_size: int = 65, weeks: int = 4) -> None:
        self.today = today
        self.lot_size = lot_size
        self.weeks = weeks

    def load(self) -> list[Instrument]:
        out: list[Instrument] = []
        # weekly expiries on Tuesdays
        days_ahead = (1 - self.today.weekday()) % 7
        first = self.today + timedelta(days=days_ahead)
        token = 10_000_000
        for w in range(self.weeks):
            exp = first + timedelta(weeks=w)
            for strike in range(20000, 30001, 50):
                for side in ("CE", "PE"):
                    token += 1
                    out.append(
                        Instrument(
                            instrument_token=token,
                            exchange="NFO",
                            tradingsymbol=f"NIFTY{exp:%y%m%d}{strike}{side}",
                            name="NIFTY",
                            expiry=exp,
                            strike=Decimal(strike),
                            option_type=side,
                            lot_size=self.lot_size,
                            tick_size=Decimal("0.05"),
                        )
                    )
        return out


class InstrumentResolver:
    def __init__(self, source: InstrumentSource) -> None:
        self.source = source
        self._instruments: list[Instrument] = []
        self._loaded_on: date | None = None

    def refresh(self, today: date) -> None:
        self._instruments = self.source.load()
        self._loaded_on = today

    def ensure_loaded(self, today: date) -> None:
        if self._loaded_on != today or not self._instruments:
            self.refresh(today)

    def by_token(self, token: int) -> Instrument | None:
        for i in self._instruments:
            if i.instrument_token == token:
                return i
        return None

    def resolve(
        self,
        side: str,
        spot: Decimal,
        now_ist: datetime,
        expiry_override: str | None = None,
        strike_override: Decimal | None = None,
        roll_days: int = 0,
    ) -> Instrument:
        option_type = {"C": "CE", "P": "PE"}.get(side)
        if option_type is None:
            raise ResolutionError(f"invalid side {side!r}")
        self.ensure_loaded(now_ist.date())
        today = now_ist.date()
        candidates = [i for i in self._instruments if i.option_type == option_type]
        if not candidates:
            raise ResolutionError("no NIFTY option instruments loaded")

        if expiry_override:
            try:
                want = date.fromisoformat(expiry_override)
            except ValueError as exc:
                raise ResolutionError(f"bad OPTION_EXPIRY {expiry_override!r}") from exc
            if want < today or (want == today and now_ist.time() >= EXPIRY_CUTOFF):
                raise ResolutionError(f"configured expiry {want} has already expired")
            chain = [i for i in candidates if i.expiry == want]
            if not chain:
                raise ResolutionError(f"configured expiry {want} is not listed")
        else:
            live = sorted(
                {
                    i.expiry
                    for i in candidates
                    if i.expiry > today or (i.expiry == today and now_ist.time() < EXPIRY_CUTOFF)
                }
            )
            if not live:
                raise ResolutionError("no unexpired NIFTY expiry listed")
            if roll_days > 0:
                # close to expiry the premium is small and jumpy: a 3% stop is a couple of rupees of noise
                later = [e for e in live if (e - today).days > roll_days]
                if later:
                    live = later
            chain = [i for i in candidates if i.expiry == live[0]]

        if strike_override is not None:
            match = [i for i in chain if i.strike == strike_override]
            if not match:
                raise ResolutionError(f"configured strike {strike_override} is not listed")
            return match[0]

        if spot <= 0:
            raise ResolutionError("spot price is not positive")
        # nearest listed strike; tie -> lower strike (deterministic)
        return min(chain, key=lambda i: (abs(i.strike - spot), i.strike))
