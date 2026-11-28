"""Hoeveel energie moet er bij? De auto (Fiat 500e) meldt zijn laadniveau niet, dus dit komt uit handmatige invoer."""
from __future__ import annotations

CAPACITY_KWH = 42.0  # accu Fiat 500e
DEFAULT_KWH = 15.0  # als er niets is ingevuld (zelfde als in de Zaptec-app)
MARGIN = 0.10  # laadverliezen en onzekerheid


def energy_needed_kwh(
    current_pct: float | None = None,
    target_pct: float | None = None,
    capacity_kwh: float = CAPACITY_KWH,
    margin: float = MARGIN,
    default_kwh: float = DEFAULT_KWH,
) -> float:
    """Benodigde energie uit het net in kWh, inclusief marge.

    Zonder huidig of doelpercentage geldt default_kwh. Ligt het doel onder het huidige niveau, dan is het 0.
    De marge geldt in beide gevallen.
    """
    if current_pct is None or target_pct is None:
        base = default_kwh
    else:
        for name, value in (("current_pct", current_pct), ("target_pct", target_pct)):
            if not 0 <= value <= 100:
                raise ValueError(f"{name} moet tussen 0 en 100 liggen: {value}")
        base = max(0.0, target_pct - current_pct) / 100 * capacity_kwh
    return base * (1 + margin)
