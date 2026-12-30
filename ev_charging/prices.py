"""Uurprijzen ophalen via de EnergyZero-integratie in Home Assistant, met cache."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .config import TZ
from .ha import HAClient, HAError

log = logging.getLogger(__name__)
AMS = ZoneInfo(TZ)


@dataclass(frozen=True)
class PriceSlot:
    start: datetime
    end: datetime
    price: float  # EUR/kWh, marktprijs incl. btw


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def parse_energyzero(response: dict) -> list[PriceSlot]:
    """Antwoord van energyzero.get_energy_prices → PriceSlots (EUR/kWh, marktprijs incl. btw)."""
    out = []
    for p in (response or {}).get("prices", []):
        start = _parse_ts(p.get("start") or p["timestamp"])
        end = _parse_ts(p["end"]) if p.get("end") else start + timedelta(hours=1)
        out.append(PriceSlot(start, end, float(p["price"])))
    return sorted(out, key=lambda s: s.start)


class PriceCache:
    """Haalt prijzen voor vandaag en morgen op. Ververst elk uur, en tussen 13:00 en 16:00 elk kwartier
    zolang de prijzen van morgen er nog niet zijn."""

    def __init__(self, ha: HAClient):
        self.ha = ha
        self.slots: list[PriceSlot] = []
        self.fetched_at: datetime | None = None
        self._entry_id: str | None = None
        self.version = 0  # telt op bij elke geslaagde ophaling (main.py schrijft de prijzen dan naar InfluxDB)

    def _has_tomorrow(self, now: datetime) -> bool:
        tomorrow = (now.astimezone(AMS) + timedelta(days=1)).date()
        return any(s.start.astimezone(AMS).date() == tomorrow for s in self.slots)

    def needs_refresh(self, now: datetime) -> bool:
        if self.fetched_at is None:
            return True
        age = now - self.fetched_at
        if age >= timedelta(hours=1):
            return True
        if self.fetched_at.astimezone(AMS).date() != now.astimezone(AMS).date():
            return True
        local = now.astimezone(AMS)
        return 13 <= local.hour < 16 and not self._has_tomorrow(now) and age >= timedelta(minutes=15)

    def _fetch(self, start: datetime, end: datetime) -> list[PriceSlot]:
        if self._entry_id is None:
            self._entry_id = self.ha.config_entry_id("energyzero")
            if self._entry_id is None:
                raise HAError(None, "geen EnergyZero-integratie gevonden")
        resp = self.ha.call_service("energyzero", "get_energy_prices", {
            "config_entry": self._entry_id, "incl_vat": True,
            "start": start.isoformat(), "end": end.isoformat(),
        }, return_response=True)
        return parse_energyzero(resp)

    def get(self, now: datetime) -> list[PriceSlot]:
        if not self.needs_refresh(now):
            return self.slots
        today = now.astimezone(AMS).date()
        start = datetime.combine(today, time(0), AMS)
        end_today = datetime.combine(today, time(23, 59), AMS)
        end_tomorrow = datetime.combine(today + timedelta(days=1), time(23, 59), AMS)
        try:
            try:
                slots = self._fetch(start, end_tomorrow)
            except HAError as e:
                if e.status != 400:  # 400 = nog geen prijzen voor morgen
                    raise
                slots = self._fetch(start, end_today)
            self.slots, self.fetched_at = slots, now
            self.version += 1
        except HAError as e:
            # oude prijzen houden; InfluxDB houdt wat er al stond
            log.warning("prijzen ophalen mislukt: %s", e)
            self.fetched_at = now - timedelta(minutes=45)  # over ~15 min opnieuw proberen
        return self.slots
