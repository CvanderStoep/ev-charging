"""Runner met een nagebootste Home Assistant: wordt er in droge modus echt niets gestuurd?"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ev_charging import config as C
from ev_charging.config import Config
from ev_charging.main import Runner

AMS = ZoneInfo("Europe/Amsterdam")


class FakeHA:
    def __init__(self, states):
        self.states = dict(states)
        self.services, self.set_states = [], []

    def get_states(self, ids):
        return {i: ({"state": str(self.states[i])} if i in self.states else None) for i in ids}

    def call_service(self, domain, service, data, return_response=False):
        self.services.append((domain, service, data))
        if (domain, service) == ("energyzero", "get_energy_prices"):
            return {"prices": []}
        return None

    def config_entry_id(self, domain):
        return "abc"

    def set_state(self, entity_id, state, attributes):
        self.set_states.append((entity_id, state, attributes))


STATES = {
    C.CHARGER_MODE: "connected_requesting",
    C.SESSION_KWH: 0.0,
    C.CAR_POWER: 0.0,
    C.GRID_IMPORT: 400,
    C.GRID_EXPORT: 0,
    C.VOLTAGE: 230,
    C.BATTERY_POWER: 0,
    # helpers bestaan nog niet → standaardwaarden
}
NOW = datetime(2026, 11, 28, 20, tzinfo=AMS).astimezone(timezone.utc)


def control_calls(ha):
    return [s for s in ha.services if s[0] == "number"]


def test_dry_run_never_sends_and_never_writes_ha():
    ha = FakeHA(STATES)
    r = Runner(Config(dry_run=True, ha_write=False), ha)
    dec = r.tick(NOW, force_decide=True)
    assert dec.send is True and dec.current_a == 16  # geen prijzen → zou laden
    assert control_calls(ha) == []
    assert ha.set_states == []


def test_live_mode_sends_set_value():
    ha = FakeHA(STATES)
    r = Runner(Config(dry_run=False), ha)
    r.tick(NOW, force_decide=True)
    assert control_calls(ha) == [("number", "set_value", {"entity_id": C.AVAILABLE_CURRENT, "value": 16})]


def test_ha_write_publishes_status_and_resets_pct_on_unplug():
    ha = FakeHA({**STATES, C.CURRENT_PCT: 40})
    r = Runner(Config(dry_run=True, ha_write=True), ha)
    r.tick(NOW, force_decide=True)
    assert ha.set_states and ha.set_states[-1][0] == C.STATUS_SENSOR
    ha.states[C.CHARGER_MODE] = "disconnected"
    r.tick(NOW, force_decide=True)
    assert ("input_number", "set_value", {"entity_id": C.CURRENT_PCT, "value": 0}) in ha.services
    assert control_calls(ha) == []  # droge modus: ook het terugzetten naar 16 A niet


def test_measured_power_is_used_for_planning():
    ha = FakeHA({**STATES, C.CHARGER_MODE: "connected_charging", C.CAR_POWER: 3500})
    r = Runner(Config(), ha)
    r.tick(NOW, force_decide=True)
    assert r.session.max_power_kw == 3.5
