"""Algoritme B: 24-uursvenster vanaf het inpluggen, goedkoopste blok voor 50 %, dan doorladen tot vol."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ev_charging.config import Config
from ev_charging.controller import Inputs
from ev_charging.planner import PriceSlot
from ev_charging.window_algo import (
    R_CONTINUE, R_DIRECT, R_FULL, R_MODE_OFF, R_NOT_CONNECTED, R_START, R_WAIT,
    BState, choose_window, decide_b, plan_slots, simulate_cost, window_hours,
)

AMS = ZoneInfo("Europe/Amsterdam")
H = timedelta(hours=1)
CFG = Config()


def local(*a):
    return datetime(*a, tzinfo=AMS)


def hourly(start_local, values):
    t = start_local.astimezone(timezone.utc)
    return [PriceSlot(t + i * H, t + (i + 1) * H, v) for i, v in enumerate(values)]


# 1-12 18:00 t/m 2-12 18:00: duur, behalve 01:00-07:00 (0.10); 13:00 ook goedkoop maar te kort
PRICES = hourly(local(2026, 12, 1, 18), [0.30] * 7 + [0.10] * 6 + [0.30] * 6 + [0.12] + [0.30] * 4)


def inputs(now, **kw):
    base = dict(now=now, mode="slim", charger_mode="connected_requesting", session_kwh=0.0, needed_kwh=16.5,
                target_known=False, departure=now + timedelta(hours=12), charge_power_kw=3.5,
                avg_available_w=None, voltage_v=230.0, prices=PRICES)
    base.update(kw)
    return Inputs(**base)


def test_window_hours_is_half_battery_at_measured_power():
    assert window_hours(CFG, 3.5) == pytest.approx(6.0)
    assert window_hours(CFG, 2.2) == pytest.approx(21 / 2.2)


def test_chooses_cheapest_contiguous_block():
    c = choose_window(local(2026, 12, 1, 18), local(2026, 12, 1, 18), PRICES, 6)
    assert c.start == local(2026, 12, 2, 1) and c.end == local(2026, 12, 2, 7)
    assert c.avg_price == pytest.approx(0.10) and c.complete


def test_block_starts_within_horizon_and_not_in_the_past():
    # om 03:00 is het blok 01:00-07:00 al deels voorbij: een nieuw blok vanaf nu
    c = choose_window(local(2026, 12, 1, 18), local(2026, 12, 2, 3), PRICES, 6)
    assert c.start >= local(2026, 12, 2, 3)
    assert c.start <= local(2026, 12, 2, 18) - timedelta(hours=6)


def test_tie_goes_to_earliest():
    flat = hourly(local(2026, 12, 1, 18), [0.20] * 24)
    c = choose_window(local(2026, 12, 1, 18), local(2026, 12, 1, 18), flat, 6)
    assert c.start == local(2026, 12, 1, 18)


def test_unknown_prices_are_avoided():
    # alleen prijzen tot middernacht; blok 19:00-01:00 zou in onbekende uren vallen
    known = hourly(local(2026, 12, 1, 18), [0.30, 0.10, 0.10, 0.10, 0.10, 0.10])
    c = choose_window(local(2026, 12, 1, 18), local(2026, 12, 1, 18), known, 6)
    assert c.start == local(2026, 12, 1, 18)  # 0.30 + 5x0.10 bekend is goedkoper dan blokken met onbekende uren


def test_decide_waits_then_starts_then_keeps_charging():
    st = BState(plug_in=local(2026, 12, 1, 18))
    dec, st = decide_b(inputs(local(2026, 12, 1, 18, 5)), st, CFG)
    assert (dec.current_a, dec.reason) == (0, R_WAIT)
    assert dec.window.start == local(2026, 12, 2, 1)
    dec, st = decide_b(inputs(local(2026, 12, 2, 1, 0, 30)), st, CFG)
    assert (dec.current_a, dec.reason, st.started) == (16, R_START, True)
    # na de 6 uur (en ook als de prijzen nu iets anders zeggen) gewoon doorladen
    dec, st = decide_b(inputs(local(2026, 12, 2, 9), prices=[]), st, CFG)
    assert (dec.current_a, dec.reason) == (16, R_CONTINUE)


def test_send_only_on_change():
    st = BState(plug_in=local(2026, 12, 1, 18))
    dec, st = decide_b(inputs(local(2026, 12, 1, 18, 5)), st, CFG)
    assert dec.send is True
    dec, st = decide_b(inputs(local(2026, 12, 1, 18, 10)), st, CFG)
    assert dec.send is False


def test_full_unplugged_off_direct():
    st = BState(plug_in=local(2026, 12, 1, 18), current_a=0)
    assert decide_b(inputs(local(2026, 12, 1, 20), charger_mode="connected_finished"), st, CFG)[0].reason == R_FULL
    assert decide_b(inputs(local(2026, 12, 1, 20), mode="uit"), st, CFG)[0].reason == R_MODE_OFF
    assert decide_b(inputs(local(2026, 12, 1, 20), mode="direct"), st, CFG)[0].current_a == 16
    assert decide_b(inputs(local(2026, 12, 1, 20), mode="direct"), st, CFG)[0].reason == R_DIRECT
    dec, st2 = decide_b(inputs(local(2026, 12, 1, 20), charger_mode="disconnected"), st, CFG)
    assert (dec.reason, dec.current_a, dec.send) == (R_NOT_CONNECTED, 16, True)  # terug naar 16 A
    assert st2.plug_in is None and st2.started is False


def test_unknown_plug_in_uses_now():
    dec, st = decide_b(inputs(local(2026, 12, 1, 18, 7)), BState(), CFG)
    assert st.plug_in == local(2026, 12, 1, 18, 7)


def test_plan_slots_mark_block():
    c = choose_window(local(2026, 12, 1, 18), local(2026, 12, 1, 18), PRICES, 6)
    slots = plan_slots(c, local(2026, 12, 1, 18, 5), local(2026, 12, 2, 18), 3.5, PRICES)
    charging = [s.start.astimezone(AMS).hour for s in slots if s.charge]
    assert charging == [1, 2, 3, 4, 5, 6]
    assert sum(s.kwh for s in slots) == pytest.approx(21.0)


def test_simulate_cost_charges_actual_energy_from_block_start():
    cost, start = simulate_cost(local(2026, 12, 1, 18), 10.0, 3.5, PRICES, CFG)
    assert start == local(2026, 12, 2, 1)
    assert cost == pytest.approx(10.0 * 0.10)
    # meer dan het blok: na 07:00 duur
    cost, _ = simulate_cost(local(2026, 12, 1, 18), 24.5, 3.5, PRICES, CFG)
    assert cost == pytest.approx(21.0 * 0.10 + 3.5 * 0.30)
