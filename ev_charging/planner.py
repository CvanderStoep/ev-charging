"""Laadplanner: kies de goedkoopste uren tussen nu en het vertrek.

Pure functies zonder I/O, zodat ze los te testen en te backtesten zijn.

Alle tijden moeten tijdzone-bewust zijn. Intern wordt in UTC gerekend: in Python negeert het aftrekken van twee
datetimes met dezelfde tzinfo de zomer-/wintertijdovergang, in UTC niet.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

HOUR = timedelta(hours=1)

# Redenen (vast, zodat ze in InfluxDB/Grafana te filteren zijn)
REASON_DONE = "klaar"
REASON_AFTER_DEPARTURE = "na vertrek"
REASON_NO_PRICES = "geen prijzen"
REASON_NOT_ENOUGH_TIME = "te weinig tijd"
REASON_CHEAP = "goedkoop uur"
REASON_WAIT = "wachten"


@dataclass(frozen=True)
class PriceSlot:
    start: datetime
    end: datetime
    price: float  # EUR/kWh, marktprijs incl. btw


@dataclass(frozen=True)
class ChargeRequest:
    now: datetime
    departure: datetime
    energy_needed_kwh: float  # al inclusief marge, zie energy.energy_needed_kwh
    charge_power_kw: float = 2.2  # gemeten laadvermogen


@dataclass(frozen=True)
class PlannedSlot:
    start: datetime
    end: datetime
    price: float | None  # None = (nog) geen prijs bekend
    charge: bool
    kwh: float  # geplande energie in dit slot


@dataclass(frozen=True)
class Plan:
    charge_now: bool
    reason: str
    slots: tuple[PlannedSlot, ...]
    expected_kwh: float
    expected_cost_eur: float | None  # None als er geladen wordt in een slot zonder prijs


def _utc(dt: datetime, name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} moet tijdzone-bewust zijn: {dt!r}")
    return dt.astimezone(timezone.utc)


def _next_full_hour(t: datetime) -> datetime:
    """Volgend heel uur in UTC; de Nederlandse uurgrenzen vallen daar samen mee."""
    return t.replace(minute=0, second=0, microsecond=0) + HOUR


def _segments(now: datetime, departure: datetime, prices: list[PriceSlot]) -> list[tuple[datetime, datetime, float | None]]:
    """Deel [now, departure) op in stukken met één prijs. Gaten krijgen prijs None, per heel uur."""
    slots = sorted(
        (PriceSlot(_utc(p.start, "price.start"), _utc(p.end, "price.end"), p.price) for p in prices),
        key=lambda p: p.start,
    )
    out = []
    t = now
    while t < departure:
        current = next((p for p in slots if p.start <= t < p.end), None)
        if current is not None:
            end = min(current.end, departure)
            out.append((t, end, current.price))
        else:
            upcoming = next((p.start for p in slots if p.start > t), None)
            end = min(x for x in (_next_full_hour(t), upcoming, departure) if x is not None)
            out.append((t, end, None))
        t = end
    return out


def make_plan(req: ChargeRequest, prices: list[PriceSlot]) -> Plan:
    now = _utc(req.now, "now")
    departure = _utc(req.departure, "departure")
    if req.charge_power_kw <= 0:
        raise ValueError("charge_power_kw moet > 0 zijn")

    if req.energy_needed_kwh <= 0:
        return Plan(False, REASON_DONE, (), 0.0, 0.0)
    if now >= departure:
        return Plan(True, REASON_AFTER_DEPARTURE, (), 0.0, None)

    segments = _segments(now, departure, prices)
    capacity = [(end - start) / HOUR * req.charge_power_kw for start, end, _ in segments]
    known = [p for _, _, p in segments if p is not None]
    needed = req.energy_needed_kwh

    if not known:
        order, reason = list(range(len(segments))), REASON_NO_PRICES
    elif sum(capacity) < needed:
        order, reason = list(range(len(segments))), REASON_NOT_ENOUGH_TIME
    else:
        # Uren zonder prijs tellen als de duurste bekende prijs en komen bij gelijke prijs achteraan:
        # ze worden alleen gekozen als het niet anders kan. Bij gelijke prijs wint het vroegste uur.
        fallback = max(known)
        order = sorted(
            range(len(segments)),
            key=lambda i: (
                segments[i][2] if segments[i][2] is not None else fallback,
                segments[i][2] is None,
                segments[i][0],
            ),
        )
        reason = None

    planned_kwh = [0.0] * len(segments)
    remaining = needed
    for i in order:
        if remaining <= 1e-9:
            break
        take = min(capacity[i], remaining)
        planned_kwh[i] = take
        remaining -= take

    slots = tuple(
        PlannedSlot(start, end, price, planned_kwh[i] > 0, planned_kwh[i])
        for i, (start, end, price) in enumerate(segments)
    )
    charge_now = slots[0].charge
    if reason is None:
        reason = REASON_CHEAP if charge_now else REASON_WAIT

    charging = [s for s in slots if s.charge]
    if any(s.price is None for s in charging):
        cost = None
    else:
        cost = sum(s.kwh * s.price for s in charging)
    return Plan(charge_now, reason, slots, sum(planned_kwh), cost)
