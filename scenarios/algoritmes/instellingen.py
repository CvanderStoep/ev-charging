"""Vaste gegevens van auto en laadpaal, en de instellingen van algoritme A en B."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    capacity_kwh: float = 42.0  # accu van de Fiat 500e
    margin: float = 0.10
    min_current_a: int = 6
    max_current_a: int = 16
    nominal_voltage_v: float = 230.0

    # Algoritme A: zon eerst, dan de goedkoopste uren
    solar_margin_w: float = 200.0  # net licht op teruglevering houden, anders ontlaadt de thuisbatterij in de auto
    solar_stop_minutes: int = 10
    solar_beyond_need: bool = True  # zon ook na de behoefte (tot vol als er geen percentage is ingevuld)
    switch_min_minutes: int = 15  # aan/uit hoogstens 1x per kwartier
    adjust_min_a: int = 2  # zon: alleen bijstellen bij >= 2 A verschil
    adjust_min_minutes: int = 5

    # Algoritme B: 24-uursvenster
    window_target_pct: float = 50.0  # blok lang genoeg voor dit deel van de accu (50 % van 42 kWh = 21 kWh)
    window_horizon_h: float = 24.0  # venster vanaf het inpluggen
