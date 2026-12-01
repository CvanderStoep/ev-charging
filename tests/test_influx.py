"""Wat ev-charging naar InfluxDB schrijft voor het Grafana-dashboard."""
from datetime import datetime, timedelta, timezone

import pytest

from ev_charging.controller import Decision, Inputs
from ev_charging.influx import decision_point, plan_points, plan_updates, plug_in_from_modes, would_kw
from ev_charging.planner import Plan, PlannedSlot

T0 = datetime(2026, 12, 1, 18, 3, 27, tzinfo=timezone.utc)


def _field(line_protocol, name):
    """Waarde van een veld uit één regel line protocol."""
    fields = line_protocol.split(" ")[-2]
    return float(dict(f.split("=", 1) for f in fields.split(","))[name].rstrip("i"))


def inputs(**kw):
    base = dict(now=T0, mode="slim", charger_mode="connected_charging", session_kwh=0.0, needed_kwh=6.9,
                target_known=True, departure=T0 + timedelta(hours=14), charge_power_kw=3.5,
                avg_available_w=None, voltage_v=230.0, prices=[])
    base.update(kw)
    return Inputs(**base)


def decision(current_a, plan=None):
    return Decision(current_a, False, "test", current_a, 6.9, None, plan)


@pytest.mark.parametrize("charger_mode,mode,current_a,expected", [
    ("connected_charging", "slim", 16, 3.5),      # begrensd op het vermogen van de auto, niet 3,68
    ("connected_requesting", "slim", 16, 3.5),
    ("connected_charging", "slim", 9, 2.07),      # zon: 9 A × 230 V
    ("connected_charging", "slim", 0, 0.0),       # wachten
    ("disconnected", "slim", 16, 0.0),            # 'terug naar 16 A' na loskoppelen: er laadt niets
    ("connected_finished", "slim", None, 0.0),    # vol
    ("connected_charging", "uit", 16, 0.0),       # modus uit: wij sturen niet
    (None, "slim", None, 0.0),
])
def test_would_kw(charger_mode, mode, current_a, expected):
    assert would_kw(inputs(charger_mode=charger_mode, mode=mode), decision(current_a)) == pytest.approx(expected)


def test_decision_point_always_has_would_kw():
    lp = decision_point(inputs(charger_mode="disconnected"), decision(None), True).to_line_protocol()
    assert _field(lp, "would_kw") == 0.0


def test_plan_points_on_quarter_hours():
    first = PlannedSlot(T0, datetime(2026, 12, 1, 19, tzinfo=timezone.utc), 0.25, True, 3.5 * (56 + 33 / 60) / 60)
    second = PlannedSlot(datetime(2026, 12, 1, 19, tzinfo=timezone.utc), datetime(2026, 12, 1, 20, tzinfo=timezone.utc),
                         0.20, False, 0.0)
    plan = Plan(True, "goedkoop uur", (first, second), first.kwh, None)
    pts = plan_points(decision(16, plan))
    times = [p._time for p in pts]
    assert times == [datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc), datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc)]
    assert _field(pts[0].to_line_protocol(), "planned_kw") == pytest.approx(3.5)  # deel-slot: toch het vermogen


def _plan(*slots):
    return Plan(True, "test", tuple(slots), sum(x.kwh for x in slots), None)


def _slot(h, kwh):
    start = datetime(2026, 12, 1, h, tzinfo=timezone.utc)
    return PlannedSlot(start, start + timedelta(hours=1), 0.2, kwh > 0, kwh)


def test_plan_updates_zeroes_future_slots_when_plan_disappears():
    # om 19:55 plan: niet om 19:00, wel 20:00 en een rest om 21:00; om 20:46 is de auto vol en is er geen plan meer
    p1 = _plan(_slot(19, 0.0), _slot(20, 3.5), _slot(21, 0.4))
    pts, times = plan_updates(set(), inputs(now=datetime(2026, 12, 1, 19, 55, tzinfo=timezone.utc)), decision(0, p1))
    assert len(pts) == 3
    pts, times2 = plan_updates(times, inputs(now=datetime(2026, 12, 1, 20, 46, tzinfo=timezone.utc)), decision(None))
    zeroed = {p._time: _field(p.to_line_protocol(), "planned_kw") for p in pts}
    # 19:00 en 20:00 zijn verleden en blijven staan; 21:00 (toekomst) wordt 0
    assert zeroed == {datetime(2026, 12, 1, 21, tzinfo=timezone.utc): 0.0}
    assert times2 == set()


def test_plan_updates_zeroes_slots_dropped_from_shorter_plan():
    p1 = _plan(_slot(20, 3.5), _slot(21, 3.5), _slot(22, 3.5))
    _, times = plan_updates(set(), inputs(now=datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)), decision(16, p1))
    p2 = _plan(_slot(20, 3.5), _slot(21, 3.5))  # bijv. vertrektijd vervroegd of minder nodig
    pts, _ = plan_updates(times, inputs(now=datetime(2026, 12, 1, 20, 5, tzinfo=timezone.utc)), decision(16, p2))
    extra = [p for p in pts if p._time == datetime(2026, 12, 1, 22, tzinfo=timezone.utc)]
    assert len(extra) == 1 and _field(extra[0].to_line_protocol(), "planned_kw") == 0.0


def test_plug_in_from_modes():
    t = lambda h, m=0: datetime(2026, 12, 1, h, m, tzinfo=timezone.utc)
    modes = [(t(8), "connected_finished"), (t(11, 38), "disconnected"), (t(20, 43), "connected_requesting"),
             (t(22), "connected_charging"), (t(23, 45), "connected_finished")]
    assert plug_in_from_modes(modes) == t(20, 43)
    assert plug_in_from_modes(modes[:2]) is None  # nu niet aangesloten
    assert plug_in_from_modes([(t(9), "connected_requesting")]) == t(9)  # geen 'disconnected' in de historie
    assert plug_in_from_modes([]) is None
