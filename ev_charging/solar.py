"""Zonne-overschot: hoeveel vermogen is er voor de auto, met voorrang op de thuisbatterij."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class PowerSample:
    t: datetime
    grid_import_w: float  # afname (>= 0)
    grid_export_w: float  # teruglevering (>= 0)
    car_w: float  # wat de auto nu laadt
    battery_w: float  # thuisbatterij, positief = laden, negatief = ontladen
    voltage_v: float


def available_for_car_w(s: PowerSample) -> float:
    """Vermogen dat de auto zou kunnen gebruiken zonder van het net te halen.

    Netto teruglevering + wat de auto al gebruikt + wat de thuisbatterij laadt (de auto gaat voor).
    Ontlaadt de batterij, dan telt dat negatief: die stroom is niet van de zon.
    """
    return s.grid_export_w - s.grid_import_w + s.car_w + s.battery_w


def surplus_current_a(available_w: float, voltage_v: float, margin_w: float) -> float:
    return max(0.0, (available_w - margin_w) / voltage_v)


class SampleWindow:
    def __init__(self, keep: timedelta = timedelta(minutes=30)):
        self.samples: deque[PowerSample] = deque()
        self.keep = keep

    def add(self, s: PowerSample) -> None:
        self.samples.append(s)
        while self.samples and s.t - self.samples[0].t > self.keep:
            self.samples.popleft()

    def average_available_w(self, now: datetime, minutes: int) -> float | None:
        recent = [available_for_car_w(s) for s in self.samples if now - s.t <= timedelta(minutes=minutes)]
        return sum(recent) / len(recent) if recent else None

    def latest(self) -> PowerSample | None:
        return self.samples[-1] if self.samples else None
