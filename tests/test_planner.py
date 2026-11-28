from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ev_charging.planner import (
    REASON_AFTER_DEPARTURE,
    REASON_CHEAP,
    REASON_DONE,
    REASON_NO_PRICES,
    REASON_NOT_ENOUGH_TIME,
    REASON_WAIT,
    ChargeRequest,
    PriceSlot,
    make_plan,
)

AMS = ZoneInfo("Europe/Amsterdam")
H = timedelta(hours=1)


def local(*args):
    return datetime(*args, tzinfo=AMS)


def hourly(start_local, values):
    """Uurprijzen vanaf start_local, in UTC (zoals EnergyZero ze geeft)."""
    t = start_local.astimezone(timezone.utc)
    return [PriceSlot(t + i * H, t + (i + 1) * H, v) for i, v in enumerate(values)]


def charged_hours_local(plan):
    return [s.start.astimezone(AMS).hour for s in plan.slots if s.charge]


# 17:00 t/m 06:00 lokaal (14 uur): goedkoopst 03:00 (0.10), dan 02:00 (0.11), dan 04:00 (0.12)
NIGHT = [0.30, 0.28, 0.25, 0.22, 0.20, 0.18, 0.15, 0.14, 0.13, 0.11, 0.10, 0.12, 0.16, 0.25]


def test_picks_cheapest_hours():
    req = ChargeRequest(local(2026, 11, 28, 17), local(2026, 11, 29, 7), energy_needed_kwh=4.4, charge_power_kw=2.2)
    plan = make_plan(req, hourly(local(2026, 11, 28, 17), NIGHT))
    assert charged_hours_local(plan) == [2, 3]
    assert plan.charge_now is False
    assert plan.reason == REASON_WAIT
    assert plan.expected_kwh == pytest.approx(4.4)
    assert plan.expected_cost_eur == pytest.approx(2.2 * 0.11 + 2.2 * 0.10)


def test_last_slot_partially_used():
    req = ChargeRequest(local(2026, 11, 28, 17), local(2026, 11, 29, 7), energy_needed_kwh=5.0, charge_power_kw=2.2)
    plan = make_plan(req, hourly(local(2026, 11, 28, 17), NIGHT))
    assert charged_hours_local(plan) == [2, 3, 4]
    four = next(s for s in plan.slots if s.start.astimezone(AMS).hour == 4)
    assert four.kwh == pytest.approx(5.0 - 4.4)


def test_tie_goes_to_earliest():
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 29, 2), energy_needed_kwh=2.0, charge_power_kw=2.0)
    plan = make_plan(req, hourly(local(2026, 11, 28, 22), [0.20, 0.10, 0.10, 0.20]))
    assert charged_hours_local(plan) == [23]


def test_charge_now_when_current_hour_is_cheapest():
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 29, 2), energy_needed_kwh=2.0, charge_power_kw=2.0)
    plan = make_plan(req, hourly(local(2026, 11, 28, 22), [0.05, 0.10, 0.10, 0.20]))
    assert plan.charge_now is True
    assert plan.reason == REASON_CHEAP


def test_current_hour_counts_only_remaining_time():
    # 22:30: van het goedkope uur 22-23 is nog een half uur over, dus 1 kWh; de rest komt uit 23:00
    req = ChargeRequest(local(2026, 11, 28, 22, 30), local(2026, 11, 29, 2), energy_needed_kwh=2.0, charge_power_kw=2.0)
    plan = make_plan(req, hourly(local(2026, 11, 28, 22), [0.05, 0.10, 0.20, 0.20]))
    assert plan.slots[0].start == local(2026, 11, 28, 22, 30)
    assert plan.slots[0].kwh == pytest.approx(1.0)
    assert charged_hours_local(plan) == [22, 23]
    assert plan.charge_now is True


def test_departure_mid_hour():
    # vertrek 06:30: van het goedkoopste uur 06-07 telt maar een half uur
    req = ChargeRequest(local(2026, 11, 29, 4), local(2026, 11, 29, 6, 30), energy_needed_kwh=2.0, charge_power_kw=2.0)
    plan = make_plan(req, hourly(local(2026, 11, 29, 4), [0.30, 0.20, 0.05]))
    assert plan.slots[-1].end == local(2026, 11, 29, 6, 30)
    assert plan.slots[-1].kwh == pytest.approx(1.0)
    assert charged_hours_local(plan) == [5, 6]


def test_not_enough_time_charges_everything_now():
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 29, 1), energy_needed_kwh=10.0, charge_power_kw=2.2)
    plan = make_plan(req, hourly(local(2026, 11, 28, 22), [0.30, 0.10, 0.10]))
    assert plan.reason == REASON_NOT_ENOUGH_TIME
    assert plan.charge_now is True
    assert charged_hours_local(plan) == [22, 23, 0]
    assert plan.expected_kwh == pytest.approx(6.6)


def test_no_prices_charges_now():
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 29, 7), energy_needed_kwh=4.4, charge_power_kw=2.2)
    plan = make_plan(req, [])
    assert plan.reason == REASON_NO_PRICES
    assert plan.charge_now is True
    assert charged_hours_local(plan) == [22, 23]
    assert plan.expected_cost_eur is None


def test_after_departure():
    req = ChargeRequest(local(2026, 11, 29, 7, 5), local(2026, 11, 29, 7), energy_needed_kwh=4.0)
    plan = make_plan(req, hourly(local(2026, 11, 29, 0), [0.1] * 10))
    assert plan.reason == REASON_AFTER_DEPARTURE
    assert plan.charge_now is True


def test_done_when_nothing_needed():
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 29, 7), energy_needed_kwh=0.0)
    plan = make_plan(req, hourly(local(2026, 11, 28, 22), [0.1] * 9))
    assert plan.reason == REASON_DONE
    assert plan.charge_now is False


def test_unpriced_hours_only_used_when_needed():
    # prijzen alleen tot middernacht (die van morgen komen pas rond 13:00)
    prices = hourly(local(2026, 11, 28, 20), [0.30, 0.20, 0.10, 0.25])
    req = ChargeRequest(local(2026, 11, 28, 20), local(2026, 11, 29, 7), energy_needed_kwh=2.0, charge_power_kw=2.0)
    plan = make_plan(req, prices)
    assert charged_hours_local(plan) == [22]
    assert plan.expected_cost_eur == pytest.approx(0.20)

    # meer nodig dan de bekende uren kunnen leveren: dan ook uren zonder prijs, vanaf de vroegste
    req = ChargeRequest(local(2026, 11, 28, 20), local(2026, 11, 29, 7), energy_needed_kwh=10.0, charge_power_kw=2.0)
    plan = make_plan(req, prices)
    assert charged_hours_local(plan) == [20, 21, 22, 23, 0]
    assert plan.expected_cost_eur is None
    assert all(s.price is None for s in plan.slots if s.start >= local(2026, 11, 29, 0))


def test_unpriced_hours_lose_from_known_equal_price():
    # uur zonder prijs krijgt de duurste bekende prijs (0.30); het bekende uur met 0.30 gaat voor
    prices = hourly(local(2026, 11, 28, 22), [0.10, 0.30])
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 29, 1), energy_needed_kwh=4.0, charge_power_kw=2.0)
    plan = make_plan(req, prices)
    assert charged_hours_local(plan) == [22, 23]


def test_dst_end_night_has_25_hours():
    # 25 oktober 2026: 03:00 zomertijd wordt 02:00 wintertijd; 18:00 -> 07:00 is dan 14 uur
    req = ChargeRequest(local(2026, 10, 24, 18), local(2026, 10, 25, 7), energy_needed_kwh=14.0, charge_power_kw=1.0)
    plan = make_plan(req, hourly(local(2026, 10, 24, 18), [0.2] * 14))
    assert plan.reason != REASON_NOT_ENOUGH_TIME
    assert len(plan.slots) == 14
    assert plan.expected_kwh == pytest.approx(14.0)

    req = ChargeRequest(local(2026, 10, 24, 18), local(2026, 10, 25, 7), energy_needed_kwh=14.5, charge_power_kw=1.0)
    assert make_plan(req, hourly(local(2026, 10, 24, 18), [0.2] * 14)).reason == REASON_NOT_ENOUGH_TIME


def test_dst_start_night_has_23_hours():
    # 28 maart 2027: 02:00 wintertijd wordt 03:00 zomertijd; 18:00 -> 07:00 is dan 12 uur
    req = ChargeRequest(local(2027, 3, 27, 18), local(2027, 3, 28, 7), energy_needed_kwh=12.5, charge_power_kw=1.0)
    plan = make_plan(req, hourly(local(2027, 3, 27, 18), [0.2] * 12))
    assert plan.reason == REASON_NOT_ENOUGH_TIME
    assert plan.expected_kwh == pytest.approx(12.0)


def test_quarter_hour_prices_also_work():
    t = local(2026, 11, 28, 22).astimezone(timezone.utc)
    q = timedelta(minutes=15)
    prices = [PriceSlot(t + i * q, t + (i + 1) * q, p) for i, p in enumerate([0.3, 0.1, 0.3, 0.3])]
    req = ChargeRequest(local(2026, 11, 28, 22), local(2026, 11, 28, 23), energy_needed_kwh=0.5, charge_power_kw=2.0)
    plan = make_plan(req, prices)
    assert [s.charge for s in plan.slots] == [False, True, False, False]


def test_naive_datetime_is_rejected():
    req = ChargeRequest(datetime(2026, 11, 28, 22), local(2026, 11, 29, 7), energy_needed_kwh=1.0)
    with pytest.raises(ValueError):
        make_plan(req, [])
