"""Algoritme B "24-uursvenster": geen gebruikersinvoer.

Bij het inpluggen begint een venster van 24 uur. Daarin wordt het goedkoopste aaneengesloten blok gekozen dat lang
genoeg is om 50 % van de accu te laden (21 kWh; bij 3,5 kW 6 uur). Vanaf het begin van dat blok wordt doorgeladen,
ook na die 50 %, tot de auto vol is. Zolang het blok nog niet begonnen is, mag het verschuiven als er nieuwe prijzen
binnenkomen (die van morgen komen rond 13:00); is het begonnen, dan laadt hij door.

Pure functies; main.py doet de I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from .config import Config
from .controller import CONNECTED, FINISHED, Inputs
from .planner import Plan, PlannedSlot, PriceSlot

HOUR = timedelta(hours=1)

R_WAIT = "wachten op venster"
R_START = "venster begonnen"
R_CONTINUE = "doorladen tot vol"
R_FULL = "vol"
R_NOT_CONNECTED = "niet aangesloten"
R_MODE_OFF = "modus uit"
R_DIRECT = "direct"


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc)


def _price_at(t: datetime, slots: list[PriceSlot]) -> float | None:
    for s in slots:
        if s.start <= t < s.end:
            return s.price
    return None


def block_cost(start: datetime, hours: float, slots: list[PriceSlot], unknown_price: float) -> tuple[float, bool]:
    """Gemiddelde prijs over [start, start + hours) (per uur gewogen) en of alle prijzen bekend waren."""
    end = start + timedelta(hours=hours)
    t, total, complete = start, 0.0, True
    while t < end:
        nxt = min(end, t.replace(minute=0, second=0, microsecond=0) + HOUR)
        for s in slots:  # kwartierprijzen: grens van het prijsslot gaat voor
            if s.start <= t < s.end:
                nxt = min(nxt, s.end)
                break
        p = _price_at(t, slots)
        if p is None:
            p, complete = unknown_price, False
        total += p * (nxt - t) / HOUR
        t = nxt
    return total / hours, complete


@dataclass(frozen=True)
class WindowChoice:
    start: datetime
    end: datetime
    avg_price: float | None  # None als er geen enkele prijs bekend is
    complete: bool  # alle prijzen in het blok bekend


def choose_window(plug_in: datetime, now: datetime, prices: list[PriceSlot], hours: float,
                  horizon_h: float = 24) -> WindowChoice:
    """Goedkoopste aaneengesloten blok van 'hours' uur dat begint tussen nu (of het inpluggen) en uiterlijk
    plug_in + horizon - hours. Kandidaten: nu, en elk heel uur daarna. Bij gelijke prijs wint het vroegste.
    Uren zonder prijs tellen als de duurste bekende prijs (alleen gekozen als het niet anders kan)."""
    plug_in, now = _utc(plug_in), _utc(now)
    slots = sorted((PriceSlot(_utc(p.start), _utc(p.end), p.price) for p in prices), key=lambda p: p.start)
    first = max(plug_in, now)
    latest = plug_in + timedelta(hours=horizon_h - hours)
    if not slots:
        return WindowChoice(first, first + timedelta(hours=hours), None, False)
    unknown = max(s.price for s in slots)
    candidates = [first]
    h = first.replace(minute=0, second=0, microsecond=0) + HOUR
    while h <= latest:
        candidates.append(h)
        h += HOUR
    best = None
    for c in candidates:
        avg, complete = block_cost(c, hours, slots, unknown)
        key = (round(avg, 9), not complete, c)
        if best is None or key < best[0]:
            best = (key, c, avg, complete)
    _, c, avg, complete = best
    return WindowChoice(c, c + timedelta(hours=hours), avg, complete)


def window_hours(cfg: Config, power_kw: float) -> float:
    """Hoe lang het blok is: 50 % van de accu bij het verwachte laadvermogen."""
    target_kwh = cfg.capacity_kwh * cfg.window_target_pct / 100
    return target_kwh / power_kw


def plan_slots(choice: WindowChoice, now: datetime, horizon_end: datetime, power_kw: float,
               prices: list[PriceSlot]) -> tuple[PlannedSlot, ...]:
    """Uurvakken van nu tot het eind van het venster, met het gekozen blok als 'laden' (voor Grafana)."""
    now, horizon_end = _utc(now), _utc(horizon_end)
    out = []
    t = now.replace(minute=0, second=0, microsecond=0)
    while t < max(horizon_end, choice.end):
        end = t + HOUR
        overlap = (min(end, choice.end) - max(t, choice.start)) / HOUR
        overlap = max(0.0, overlap)
        out.append(PlannedSlot(t, end, _price_at(t, prices), overlap > 0, overlap * power_kw))
        t = end
    return tuple(out)


@dataclass(frozen=True)
class BState:
    plug_in: datetime | None = None
    started: bool = False
    current_a: int | None = None  # wat B zou hebben gezet


@dataclass(frozen=True)
class BDecision:
    current_a: int | None  # None = niet sturen
    send: bool
    reason: str
    wanted_a: int | None
    window: WindowChoice | None
    plan: Plan | None
    remaining_kwh: float = 0.0  # voor gedeelde code (would_kw e.d.)
    solar_a: float | None = None


def decide_b(inp: Inputs, st: BState, cfg: Config) -> tuple[BDecision, BState]:
    def out(current_a, reason, state, window=None, plan=None):
        send = current_a is not None and current_a != st.current_a
        new = replace(state, current_a=current_a if current_a is not None else state.current_a)
        return BDecision(current_a, send, reason, current_a, window, plan), new

    if inp.mode == "uit":
        return out(None, R_MODE_OFF, st)
    if inp.charger_mode not in CONNECTED + (FINISHED,):
        # geen auto: venster vergeten; paal terug op volle stroom als B hem op 0 had gezet
        released = cfg.max_current_a if st.current_a not in (None, cfg.max_current_a) else None
        return out(released, R_NOT_CONNECTED, BState(current_a=st.current_a))
    if st.plug_in is None:
        st = replace(st, plug_in=inp.now)  # opstarten zonder bekend inplugmoment
    if inp.charger_mode == FINISHED:
        return out(None, R_FULL, st)
    if inp.mode == "direct":
        return out(cfg.max_current_a, R_DIRECT, st)

    hours = window_hours(cfg, inp.charge_power_kw)
    horizon_end = _utc(st.plug_in) + timedelta(hours=cfg.window_horizon_h)
    if st.started:
        return out(cfg.max_current_a, R_CONTINUE, st)
    choice = choose_window(st.plug_in, inp.now, inp.prices, hours, cfg.window_horizon_h)
    slots = plan_slots(choice, inp.now, horizon_end, inp.charge_power_kw, inp.prices)
    plan = Plan(False, R_WAIT, slots, sum(s.kwh for s in slots), None)
    if choice.start <= _utc(inp.now) + timedelta(seconds=60):
        return out(cfg.max_current_a, R_START, replace(st, started=True), choice, plan)
    return out(0, R_WAIT, st, choice, plan)


def simulate_cost(plug_in: datetime, energy_kwh: float, power_kw: float, prices: list[PriceSlot],
                  cfg: Config) -> tuple[float | None, datetime]:
    """Backtest: wat had B gekost voor 'energy_kwh', bij bekende prijzen? Kiest het blok bij het inpluggen en laadt
    vanaf het begin onafgebroken tot de energie binnen is. Geeft (kosten of None bij ontbrekende prijzen, start)."""
    hours = window_hours(cfg, power_kw)
    choice = choose_window(plug_in, plug_in, prices, hours, cfg.window_horizon_h)
    slots = sorted((PriceSlot(_utc(p.start), _utc(p.end), p.price) for p in prices), key=lambda p: p.start)
    t, remaining, cost = choice.start, energy_kwh, 0.0
    while remaining > 1e-9:
        nxt = t.replace(minute=0, second=0, microsecond=0) + HOUR
        kwh = min(remaining, power_kw * (nxt - t) / HOUR)
        p = _price_at(t, slots)
        if p is None:
            return None, choice.start
        cost += kwh * p
        remaining -= kwh
        t = nxt
    return cost, choice.start


__all__ = ["BDecision", "BState", "WindowChoice", "block_cost", "choose_window", "decide_b", "plan_slots",
           "simulate_cost", "window_hours"]
