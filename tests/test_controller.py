from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ev_charging.config import Config
from ev_charging.controller import (
    R_BRIDGE,
    R_DIRECT,
    R_FULL,
    R_HOLD,
    R_MODE_OFF,
    R_NOT_CONNECTED,
    R_SOLAR,
    Inputs,
    State,
    decide,
)
from ev_charging.planner import REASON_CHEAP, REASON_DONE, REASON_NO_PRICES, REASON_WAIT, PriceSlot

AMS = ZoneInfo("Europe/Amsterdam")
H = timedelta(hours=1)
M = timedelta(minutes=1)
CFG = Config()


def local(*a):
    return datetime(*a, tzinfo=AMS)


def hourly(start_local, values):
    t = start_local.astimezone(timezone.utc)
    return [PriceSlot(t + i * H, t + (i + 1) * H, v) for i, v in enumerate(values)]


# 28-11 12:00 t/m 29-11 17:00 (29 uur): overal 0.30, behalve 29-11 02:00-05:00 0.10
PRICES = hourly(local(2026, 11, 28, 12), [0.10 if h in (14, 15, 16) else 0.30 for h in range(29)])


def inputs(now=None, **kw):
    base = dict(
        now=now or local(2026, 11, 28, 20),
        mode="slim",
        charger_mode="connected_requesting",
        session_kwh=0.0,
        needed_kwh=4.4,
        target_known=False,
        departure=local(2026, 11, 29, 17),
        charge_power_kw=2.2,
        avg_available_w=0.0,
        voltage_v=230.0,
        prices=PRICES,
    )
    base.update(kw)
    return Inputs(**base)


def sun_w(amps):
    """Beschikbaar vermogen dat na de marge precies 'amps' oplevert bij 230 V."""
    return amps * 230 + CFG.solar_margin_w


def test_waits_for_cheap_hours():
    dec, st = decide(inputs(), State(), CFG)
    assert (dec.current_a, dec.reason, dec.send) == (0, REASON_WAIT, True)
    assert st.current_a == 0


def test_charges_in_cheap_hour():
    dec, _ = decide(inputs(now=local(2026, 11, 29, 2, 10)), State(), CFG)
    assert (dec.current_a, dec.reason) == (16, REASON_CHEAP)


def test_no_prices_charges_now():
    dec, _ = decide(inputs(prices=[]), State(), CFG)
    assert (dec.current_a, dec.reason) == (16, REASON_NO_PRICES)


def test_direct_mode():
    dec, _ = decide(inputs(mode="direct"), State(), CFG)
    assert (dec.current_a, dec.reason) == (16, R_DIRECT)


def test_not_connected_and_full_do_nothing():
    for cm, reason in (("disconnected", R_NOT_CONNECTED), (None, R_NOT_CONNECTED), ("connected_finished", R_FULL)):
        dec, _ = decide(inputs(charger_mode=cm), State(), CFG)
        assert (dec.current_a, dec.send, dec.reason) == (None, False, reason)


def test_release_to_full_current_when_unplugged_or_off():
    paused = State(current_a=0, last_switch=local(2026, 11, 28, 19, 55))
    for kw in (dict(charger_mode="disconnected"), dict(mode="uit")):
        dec, st = decide(inputs(**kw), paused, CFG)
        assert (dec.current_a, dec.send) == (16, True)
        assert st.current_a == 16
        # daarna niets meer
        dec2, _ = decide(inputs(now=local(2026, 11, 28, 20, 5), **kw), st, CFG)
        assert dec2.send is False
    assert decide(inputs(mode="uit"), State(), CFG)[0].reason == R_MODE_OFF


def test_session_energy_counts_down():
    dec, _ = decide(inputs(session_kwh=5.0), State(), CFG)
    assert dec.remaining_kwh == 0
    assert (dec.current_a, dec.reason) == (0, REASON_DONE)


def test_solar_first_with_current_following_surplus():
    dec, st = decide(inputs(now=local(2026, 11, 28, 13), avg_available_w=sun_w(9.6)), State(), CFG)
    assert (dec.current_a, dec.reason) == (9, R_SOLAR)
    assert st.solar_active


def test_solar_capped_at_max_and_needs_min_current():
    dec, _ = decide(inputs(now=local(2026, 11, 28, 13), avg_available_w=sun_w(30)), State(), CFG)
    assert dec.current_a == 16
    dec, st = decide(inputs(now=local(2026, 11, 28, 13), avg_available_w=sun_w(5.5)), State(), CFG)
    assert dec.reason != R_SOLAR and not st.solar_active


def test_solar_stops_only_after_ten_minutes_low():
    t0 = local(2026, 11, 28, 13)
    _, st = decide(inputs(now=t0, avg_available_w=sun_w(8)), State(), CFG)
    # wolk: te weinig, maar nog geen 10 minuten → blijft op zon (minimale stroom)
    dec, st = decide(inputs(now=t0 + 5 * M, avg_available_w=sun_w(2)), st, CFG)
    assert dec.reason.startswith(R_SOLAR) and st.solar_active
    dec, st = decide(inputs(now=t0 + 10 * M, avg_available_w=sun_w(2)), st, CFG)
    assert dec.reason.startswith(R_SOLAR) and st.solar_active
    dec, st = decide(inputs(now=t0 + 15 * M, avg_available_w=sun_w(2)), st, CFG)
    assert not st.solar_active
    assert dec.wanted_a == 0


def test_solar_returns_resets_low_timer():
    t0 = local(2026, 11, 28, 13)
    _, st = decide(inputs(now=t0, avg_available_w=sun_w(8)), State(), CFG)
    _, st = decide(inputs(now=t0 + 5 * M, avg_available_w=sun_w(2)), st, CFG)
    _, st = decide(inputs(now=t0 + 10 * M, avg_available_w=sun_w(8)), st, CFG)
    assert st.solar_low_since is None
    _, st = decide(inputs(now=t0 + 15 * M, avg_available_w=sun_w(2)), st, CFG)
    assert st.solar_active  # timer begon opnieuw om +15


def test_solar_beyond_need_only_without_target():
    now = local(2026, 11, 28, 13)
    dec, _ = decide(inputs(now=now, session_kwh=5, avg_available_w=sun_w(8)), State(), CFG)
    assert dec.reason == R_SOLAR  # geen % ingevuld: door tot vol
    dec, _ = decide(inputs(now=now, session_kwh=5, target_known=True, avg_available_w=sun_w(8)), State(), CFG)
    assert dec.current_a == 0  # doel bereikt
    dec, _ = decide(inputs(now=now, session_kwh=5, avg_available_w=sun_w(8)), State(), replace(CFG, solar_beyond_need=False))
    assert dec.current_a == 0


def test_cheap_hour_beats_solar_current():
    dec, _ = decide(inputs(now=local(2026, 11, 29, 2, 10), avg_available_w=sun_w(8)), State(), CFG)
    assert (dec.current_a, dec.reason) == (16, REASON_CHEAP)


def test_on_off_hysteresis():
    t0 = local(2026, 11, 28, 20)
    st = State(current_a=16, last_switch=t0 - 5 * M, last_adjust=t0 - 5 * M, last_mode="slim")
    dec, st2 = decide(inputs(now=t0), st, CFG)
    assert (dec.current_a, dec.send, dec.wanted_a) == (16, False, 0)
    assert R_HOLD in dec.reason and st2.current_a == 16
    dec, st3 = decide(inputs(now=t0 + 10 * M), st2, CFG)
    assert (dec.current_a, dec.send) == (0, True)
    assert st3.last_switch == t0 + 10 * M


def test_mode_change_bypasses_hysteresis():
    t0 = local(2026, 11, 28, 20)
    st = State(current_a=0, last_switch=t0 - 1 * M, last_mode="slim")
    dec, _ = decide(inputs(now=t0, mode="direct"), st, CFG)
    assert (dec.current_a, dec.send) == (16, True)


def test_small_solar_adjustments_are_skipped():
    t0 = local(2026, 11, 28, 13)
    st = State(current_a=9, last_switch=t0 - H, last_adjust=t0 - H, solar_active=True, last_mode="slim")
    dec, _ = decide(inputs(now=t0, avg_available_w=sun_w(10.2)), st, CFG)
    assert (dec.current_a, dec.send, dec.wanted_a) == (9, False, 10)
    dec, _ = decide(inputs(now=t0, avg_available_w=sun_w(11.5)), st, CFG)
    assert (dec.current_a, dec.send) == (11, True)
    # groot genoeg, maar te kort na de vorige aanpassing
    st = replace(st, last_adjust=t0 - 2 * M)
    dec, _ = decide(inputs(now=t0, avg_available_w=sun_w(11.5)), st, CFG)
    assert (dec.current_a, dec.send) == (9, False)


def test_unchanged_sends_nothing():
    st = State(current_a=0, last_switch=local(2026, 11, 28, 19), last_mode="slim")
    dec, _ = decide(inputs(), st, CFG)
    assert (dec.current_a, dec.send) == (0, False)


def test_unplug_forgets_session_state():
    st = State(current_a=16, last_switch=local(2026, 11, 28, 19), solar_active=True, last_mode="slim")
    _, st2 = decide(inputs(charger_mode="disconnected"), st, CFG)
    assert st2 == State(current_a=16, last_mode="slim")


@pytest.mark.parametrize("cm", ["connected_requesting", "connected_charging"])
def test_both_connected_states_are_controlled(cm):
    dec, _ = decide(inputs(charger_mode=cm), State(), CFG)
    assert dec.current_a == 0


# --- doorladen tot het volgende laaduur (geen aan/uit rond het hele uur) -------------------------------

# 29-11 03:00 t/m 17:00: uur 03 kost 0.25, 04-06 0.10, daarna 0.30
NIGHT_PRICES = hourly(local(2026, 11, 29, 3), [0.25] + [0.10] * 3 + [0.30] * 10)


def night(now, **kw):
    return inputs(now=now, prices=NIGHT_PRICES, needed_kwh=4.4, charge_power_kw=2.2,
                  departure=local(2026, 11, 29, 17), charger_mode="connected_charging", **kw)


def test_bridges_short_gap_before_next_planned_hour():
    # 03:52: de rest van uur 03 is niet nodig (04-05 zijn goedkoper), maar 04:00 begint over 8 minuten
    st = State(current_a=16, last_switch=local(2026, 11, 29, 2), last_adjust=local(2026, 11, 29, 2), last_mode="slim")
    dec, st2 = decide(night(local(2026, 11, 29, 3, 52)), st, CFG)
    assert (dec.current_a, dec.send, dec.reason) == (16, False, R_BRIDGE)
    assert st2.current_a == 16
    # en om 04:02 gewoon verder in het geplande uur, zonder wissel
    dec, _ = decide(night(local(2026, 11, 29, 4, 2)), st2, CFG)
    assert (dec.current_a, dec.send) == (16, False)


def test_no_bridge_when_next_hour_is_far_away():
    # 03:30: het volgende laaduur (04:00) is 30 minuten weg -> wel pauzeren
    st = State(current_a=16, last_switch=local(2026, 11, 29, 2), last_adjust=local(2026, 11, 29, 2), last_mode="slim")
    dec, _ = decide(night(local(2026, 11, 29, 3, 30)), st, CFG)
    assert (dec.current_a, dec.send, dec.reason) == (0, True, REASON_WAIT)


def test_no_bridge_when_not_charging():
    st = State(current_a=0, last_switch=local(2026, 11, 29, 2), last_mode="slim")
    dec, _ = decide(night(local(2026, 11, 29, 3, 52)), st, CFG)
    assert (dec.current_a, dec.send, dec.reason) == (0, False, REASON_WAIT)


def test_no_bridge_when_done():
    st = State(current_a=16, last_switch=local(2026, 11, 29, 2), last_adjust=local(2026, 11, 29, 2), last_mode="slim")
    dec, _ = decide(night(local(2026, 11, 29, 3, 52), session_kwh=5.0), st, CFG)
    assert (dec.current_a, dec.reason) == (0, REASON_DONE)
