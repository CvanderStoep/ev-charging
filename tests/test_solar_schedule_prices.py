from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ev_charging.config import load_config
from ev_charging.ha import HAError
from ev_charging.prices import PriceCache, parse_energyzero
from ev_charging.schedule import next_departure, parse_clock
from ev_charging.solar import PowerSample, SampleWindow, available_for_car_w, surplus_current_a

AMS = ZoneInfo("Europe/Amsterdam")
T0 = datetime(2026, 6, 1, 12, tzinfo=AMS)


def ps(t=T0, imp=0.0, exp=0.0, car=0.0, bat=0.0, v=230.0):
    return PowerSample(t, imp, exp, car, bat, v)


# --- solar ---------------------------------------------------------------

def test_available_counts_export_car_and_battery_charging():
    assert available_for_car_w(ps(exp=1500, car=0, bat=800)) == 2300  # batterij laadt: auto gaat voor
    assert available_for_car_w(ps(exp=200, car=2000)) == 2200  # auto laadt al op zon
    assert available_for_car_w(ps(imp=300, car=2000)) == 1700


def test_discharging_battery_is_not_solar():
    # batterij ontlaadt 1000 W in de auto: dat is geen zon
    assert available_for_car_w(ps(imp=0, exp=0, car=1500, bat=-1000)) == 500


def test_surplus_current():
    assert surplus_current_a(2500, 230, 200) == pytest.approx(10.0)
    assert surplus_current_a(100, 230, 200) == 0.0


def test_window_average_and_pruning():
    w = SampleWindow(keep=timedelta(minutes=30))
    for i in range(40):
        w.add(ps(t=T0 + timedelta(minutes=i), exp=1000 if i >= 35 else 0))
    assert len(w.samples) == 31
    assert w.average_available_w(T0 + timedelta(minutes=39), 4) == pytest.approx(1000)
    assert w.average_available_w(T0 + timedelta(minutes=39), 9) == pytest.approx(500)
    assert SampleWindow().average_available_w(T0, 5) is None


# --- schedule ------------------------------------------------------------

def test_parse_clock():
    assert parse_clock("17:00:00", "07:00") == time(17)
    assert parse_clock(None, "17:00") == time(17)
    assert parse_clock("onzin", "06:30") == time(6, 30)


def test_next_departure_today_or_tomorrow():
    assert next_departure(datetime(2026, 11, 28, 16, 59, tzinfo=AMS), time(17)) == datetime(2026, 11, 28, 17, tzinfo=AMS)
    assert next_departure(datetime(2026, 11, 28, 17, 0, tzinfo=AMS), time(17)) == datetime(2026, 11, 29, 17, tzinfo=AMS)
    utc_now = datetime(2026, 11, 28, 20, tzinfo=timezone.utc)  # 21:00 lokaal
    assert next_departure(utc_now, time(17)) == datetime(2026, 11, 29, 17, tzinfo=AMS)


def test_next_departure_across_dst():
    # 24-10 18:00 → 25-10 17:00 (wintertijd): 24 echte uren + 1
    now = datetime(2026, 10, 24, 18, tzinfo=AMS)
    dep = next_departure(now, time(17))
    assert dep == datetime(2026, 10, 25, 17, tzinfo=AMS)
    assert dep.astimezone(timezone.utc) - now.astimezone(timezone.utc) == timedelta(hours=24)


# --- prices --------------------------------------------------------------

RESPONSE = {"prices": [
    {"price": 0.27, "timestamp": "2026-11-28 16:00:00+00:00", "start": "2026-11-28 16:00:00+00:00",
     "end": "2026-11-28 17:00:00+00:00"},
    {"price": 0.24, "timestamp": "2026-11-28 17:00:00+00:00", "start": "2026-11-28 17:00:00+00:00",
     "end": "2026-11-28 18:00:00+00:00"},
]}


def test_parse_energyzero():
    slots = parse_energyzero(RESPONSE)
    assert [s.price for s in slots] == [0.27, 0.24]
    assert slots[0].start == datetime(2026, 11, 28, 16, tzinfo=timezone.utc)
    assert slots[0].end - slots[0].start == timedelta(hours=1)


class FakeHA:
    def __init__(self, fail_tomorrow=True, fail_all=False):
        self.calls = []
        self.fail_tomorrow, self.fail_all = fail_tomorrow, fail_all

    def config_entry_id(self, domain):
        return "abc"

    def call_service(self, domain, service, data, return_response=False):
        self.calls.append(data)
        if self.fail_all:
            raise HAError(None, "weg")
        if self.fail_tomorrow and data["end"].startswith("2026-11-29"):
            raise HAError(400, "No price data available")
        return RESPONSE


def test_price_cache_falls_back_to_today_and_caches():
    ha = FakeHA()
    cache = PriceCache(ha)
    now = datetime(2026, 11, 28, 10, tzinfo=AMS)
    assert len(cache.get(now)) == 2
    assert [c["end"][:10] for c in ha.calls] == ["2026-11-29", "2026-11-28"]
    cache.get(now + timedelta(minutes=30))
    assert len(ha.calls) == 2  # uit de cache


def test_price_cache_polls_every_quarter_in_afternoon_until_tomorrow_known():
    ha = FakeHA()
    cache = PriceCache(ha)
    t = datetime(2026, 11, 28, 13, 0, tzinfo=AMS)
    cache.get(t)
    assert not cache.needs_refresh(t + timedelta(minutes=10))
    assert cache.needs_refresh(t + timedelta(minutes=15))


def test_price_cache_keeps_old_prices_on_error():
    ha = FakeHA()
    cache = PriceCache(ha)
    now = datetime(2026, 11, 28, 10, tzinfo=AMS)
    cache.get(now)
    ha.fail_all = True
    assert len(cache.get(now + timedelta(hours=2))) == 2
    assert not cache.needs_refresh(now + timedelta(hours=2, minutes=10))
    assert cache.needs_refresh(now + timedelta(hours=2, minutes=15))


# --- config --------------------------------------------------------------

def test_config_defaults_are_safe():
    cfg = load_config({})
    assert cfg.dry_run is True and cfg.ha_write is False
    assert cfg.default_departure == "17:00"
    cfg = load_config({"DRY_RUN": "false", "HA_WRITE": "ja", "DEFAULT_POWER_KW": "3.5"})
    assert (cfg.dry_run, cfg.ha_write, cfg.default_power_kw) == (False, True, 3.5)
