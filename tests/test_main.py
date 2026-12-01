"""Runner met een nagebootste Home Assistant: wordt er in droge modus echt niets gestuurd?"""
from datetime import datetime, timedelta, timezone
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


# --- uurprijzen naar InfluxDB (measurement energy_prices) --------------------------------------------

PRICE_RESPONSE = {"prices": [
    {"price": 0.27, "start": "2026-11-28 19:00:00+00:00", "end": "2026-11-28 20:00:00+00:00", "timestamp": "2026-11-28 19:00:00+00:00"},
    {"price": 0.24, "start": "2026-11-28 20:00:00+00:00", "end": "2026-11-28 21:00:00+00:00", "timestamp": "2026-11-28 20:00:00+00:00"},
]}


class PricedHA(FakeHA):
    def call_service(self, domain, service, data, return_response=False):
        self.services.append((domain, service, data))
        if (domain, service) == ("energyzero", "get_energy_prices"):
            return PRICE_RESPONSE
        return None


class FakeWriter:
    def __init__(self):
        self.prices, self.decisions = [], 0

    def write(self, inp, dec, dry_run):
        self.decisions += 1

    def write_prices(self, slots):
        self.prices.append([(s.start.isoformat(), s.price) for s in slots])


def test_prices_written_once_per_fetch_even_without_car():
    ha = PricedHA({**STATES, C.CHARGER_MODE: "disconnected"})
    w = FakeWriter()
    r = Runner(Config(), ha, writer=w)
    r.tick(NOW, force_decide=True)
    r.tick(NOW, force_decide=True)  # uit de cache: niet opnieuw schrijven
    assert w.prices == [[("2026-11-28T19:00:00+00:00", 0.27), ("2026-11-28T20:00:00+00:00", 0.24)]]


def test_price_points_shape():
    from ev_charging.influx import MEASUREMENT_PRICES, price_points
    from ev_charging.prices import parse_energyzero
    pts = price_points(parse_energyzero(PRICE_RESPONSE))
    lp = [p.to_line_protocol() for p in pts]
    assert len(lp) == 2 and all(l.startswith(MEASUREMENT_PRICES + ",source=energyzero price=") for l in lp)


# --- algoritme B in de lus ---------------------------------------------------------------------------

class FakeWriterB(FakeWriter):
    def __init__(self, restored=None):
        super().__init__()
        self.b, self.restored = [], restored

    def write_b(self, inp, dec, state, dry_run):
        self.b.append((dec.reason, dec.current_a, state.plug_in, state.started))

    def read_b_state(self):
        return self.restored


def test_plug_in_starts_window_for_b():
    ha = PricedHA({**STATES, C.CHARGER_MODE: "disconnected"})
    w = FakeWriterB()
    r = Runner(Config(), ha, writer=w)
    r.tick(NOW, force_decide=True)
    assert r.b_state.plug_in is None
    ha.states[C.CHARGER_MODE] = "connected_requesting"
    later = NOW + timedelta(minutes=7)
    r.tick(later, force_decide=True)
    assert r.b_state.plug_in == later
    assert w.b[-1][2] == later


def test_only_active_algorithm_sends():
    ha = PricedHA({**STATES})  # aangesloten, prijzen bekend
    r = Runner(Config(dry_run=False, active_algo="b"), ha, writer=FakeWriterB())
    dec = r.tick(NOW, force_decide=True)
    sent = control_calls(ha)
    assert len(sent) == 1
    assert sent[0][2]["value"] == r.b_state.current_a  # B's waarde, niet die van A


def test_b_state_restored_after_restart():
    plug_in = NOW - timedelta(hours=3)
    r = Runner(Config(), PricedHA(STATES), writer=FakeWriterB(restored=(plug_in, True)))
    assert (r.b_state.plug_in, r.b_state.started) == (plug_in, True)
