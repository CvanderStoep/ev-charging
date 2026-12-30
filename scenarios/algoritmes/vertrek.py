"""Vertrektijd: de eerstvolgende keer dat het de ingestelde kloktijd is."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from ev_charging.config import TZ

AMS = ZoneInfo(TZ)


def parse_clock(value: str | None, default: str) -> time:
    """'17:00' of '17:00:00' (zoals input_datetime het geeft) → time."""
    for v in (value, default):
        if not v:
            continue
        try:
            parts = [int(x) for x in v.split(":")]
            return time(parts[0], parts[1] if len(parts) > 1 else 0)
        except (ValueError, IndexError):
            continue
    raise ValueError(f"ongeldige tijd: {value!r} / {default!r}")


def next_departure(now: datetime, clock: time) -> datetime:
    """Vandaag om 'clock' als dat nog komt, anders morgen. Kloktijd in Nederland, ook bij zomer-/wintertijd."""
    local = now.astimezone(AMS)
    candidate = datetime.combine(local.date(), clock, AMS)
    if candidate <= local:
        candidate = datetime.combine(local.date() + timedelta(days=1), clock, AMS)
    return candidate
