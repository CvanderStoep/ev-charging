"""Beslissen wat de laadpaal moet doen: zon eerst, dan de goedkoopste uren, met hysterese.

decide() is een pure functie: dezelfde invoer en toestand geven dezelfde beslissing. main.py doet de I/O.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .config import Config
from .planner import ChargeRequest, Plan, PriceSlot, make_plan

# Laadstatussen van Zaptec
CONNECTED = ("connected_requesting", "connected_charging")
FINISHED = "connected_finished"

# Redenen naast die van de planner
R_MODE_OFF = "modus uit"
R_NOT_CONNECTED = "niet aangesloten"
R_FULL = "vol"
R_DIRECT = "direct"
R_SOLAR = "zon"
R_HOLD = "hysterese"
R_BRIDGE = "doorladen tot volgend laaduur"


@dataclass(frozen=True)
class Inputs:
    now: datetime
    mode: str  # uit | slim | direct
    charger_mode: str | None
    session_kwh: float  # al geladen in deze sessie
    needed_kwh: float  # benodigd voor de hele sessie, incl. marge (energy.energy_needed_kwh)
    target_known: bool  # huidig % is ingevuld (dan geldt het doel-% ook voor zon)
    departure: datetime
    charge_power_kw: float  # verwacht vermogen bij volle stroom
    avg_available_w: float | None  # gemiddeld beschikbaar voor de auto (solar.SampleWindow)
    voltage_v: float
    prices: list[PriceSlot]


@dataclass(frozen=True)
class State:
    """Wat de controller onthoudt tussen twee beslissingen. In droge modus is current_a wat we *zouden* hebben gezet."""
    current_a: int | None = None  # None = onbekend / nog niets gestuurd
    last_switch: datetime | None = None  # laatste wissel tussen laden en pauze
    last_adjust: datetime | None = None  # laatste stroomwijziging
    solar_active: bool = False
    solar_low_since: datetime | None = None
    last_mode: str | None = None


@dataclass(frozen=True)
class Decision:
    current_a: int | None  # gewenste stroom; None = niet sturen
    send: bool  # moet er nu een commando uit
    reason: str
    wanted_a: int | None  # wat we zouden willen zonder hysterese
    remaining_kwh: float
    solar_a: float | None
    plan: Plan | None


def _on(a: int | None) -> bool:
    return a is not None and a > 0


def decide(inp: Inputs, st: State, cfg: Config) -> tuple[Decision, State]:
    mode_changed = st.last_mode is not None and inp.mode != st.last_mode
    st = replace(st, last_mode=inp.mode)
    remaining = max(0.0, inp.needed_kwh - inp.session_kwh)
    solar_a = None
    if inp.avg_available_w is not None:
        solar_a = max(0.0, (inp.avg_available_w - cfg.solar_margin_w) / (inp.voltage_v or cfg.nominal_voltage_v))

    def idle(reason: str, new_state: State) -> tuple[Decision, State]:
        return Decision(None, False, reason, None, remaining, solar_a, None), new_state

    def release(reason: str, new_state: State) -> tuple[Decision, State]:
        """Niet meer sturen, maar de paal eerst terug op de volle stroom zetten als wij hem lager hadden gezet.
        Zo laadt de volgende sessie gewoon, ook als de container dan niet draait."""
        if st.current_a is not None and st.current_a != cfg.max_current_a:
            return (Decision(cfg.max_current_a, True, f"{reason} (terug naar {cfg.max_current_a} A)",
                             cfg.max_current_a, remaining, solar_a, None),
                    replace(new_state, current_a=cfg.max_current_a))
        return idle(reason, new_state)

    if inp.mode == "uit":
        return release(R_MODE_OFF, replace(st, solar_active=False, solar_low_since=None))
    if inp.charger_mode not in CONNECTED + (FINISHED,):
        # geen auto: sessie vergeten (alleen de stroom die op de paal staat onthouden)
        return release(R_NOT_CONNECTED, State(current_a=st.current_a, last_mode=inp.mode))
    if inp.charger_mode == FINISHED:
        return idle(R_FULL, replace(st, solar_active=False, solar_low_since=None))

    plan = None
    if inp.mode == "direct":
        wanted, reason = cfg.max_current_a, R_DIRECT
    else:
        # zon: starten zodra het gemiddelde overschot genoeg is, pas stoppen na solar_stop_minutes te weinig
        solar_ok = solar_a is not None and solar_a >= cfg.min_current_a
        if solar_ok:
            st = replace(st, solar_active=True, solar_low_since=None)
        elif st.solar_active:
            low_since = st.solar_low_since or inp.now
            still = inp.now - low_since < timedelta(minutes=cfg.solar_stop_minutes)
            st = replace(st, solar_active=still, solar_low_since=low_since if still else None)

        solar_allowed = remaining > 0 or (cfg.solar_beyond_need and not inp.target_known)
        plan = make_plan(ChargeRequest(inp.now, inp.departure, remaining, inp.charge_power_kw), inp.prices)

        if remaining > 0 and plan.charge_now:
            wanted, reason = cfg.max_current_a, plan.reason
        elif st.solar_active and solar_allowed:
            a = math.floor(solar_a) if solar_a is not None else cfg.min_current_a
            wanted, reason = min(cfg.max_current_a, max(cfg.min_current_a, a)), R_SOLAR
        else:
            wanted, reason = 0, plan.reason
            # Niet kort pauzeren als het volgende geplande laaduur binnen de hysteresetijd begint: anders schakelt
            # hij aan het eind van elk uur uit, mag hij door de hysterese pas een kwartier later weer aan, en is
            # die laadtijd kwijt. Even doorladen tegen het lopende tarief is goedkoper dan dat.
            if remaining > 0 and _on(st.current_a):
                next_start = next((s.start for s in plan.slots if s.charge), None)
                if next_start is not None and next_start - inp.now <= timedelta(minutes=cfg.switch_min_minutes):
                    wanted, reason = st.current_a, R_BRIDGE

    # hysterese
    current = st.current_a
    if wanted == current:
        return Decision(current, False, reason, wanted, remaining, solar_a, plan), st

    if current is None or mode_changed:
        allowed = True
    elif _on(wanted) != _on(current):
        allowed = st.last_switch is None or inp.now - st.last_switch >= timedelta(minutes=cfg.switch_min_minutes)
    else:  # beide aan, alleen de stroom verschilt
        big = abs(wanted - current) >= cfg.adjust_min_a or wanted == cfg.max_current_a
        allowed = big and (st.last_adjust is None
                           or inp.now - st.last_adjust >= timedelta(minutes=cfg.adjust_min_minutes))

    if not allowed:
        return Decision(current, False, f"{reason} ({R_HOLD})", wanted, remaining, solar_a, plan), st

    switched = current is None or _on(wanted) != _on(current)
    st = replace(st, current_a=wanted, last_adjust=inp.now, last_switch=inp.now if switched else st.last_switch)
    return Decision(wanted, True, reason, wanted, remaining, solar_a, plan), st
