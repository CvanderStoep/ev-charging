"""Beslissingen en plan naar InfluxDB, voor Grafana."""
from __future__ import annotations

from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS

from .controller import CONNECTED, Decision, Inputs

MEASUREMENT = "ev_charging"
MEASUREMENT_PLAN = "ev_charging_plan"
MEASUREMENT_PRICES = "energy_prices"  # uurprijzen vandaag/morgen, ook voor andere dashboards (thuisbatterij)
SOURCE = "ev-charging"


def would_kw(inp: Inputs, dec: Decision) -> float:
    """Wat ons algoritme zou laden, in kW, vergelijkbaar met het gemeten laadvermogen van de auto.

    0 als er geen auto laadt of mag laden (niet aangesloten, vol, modus uit). Anders de gezette stroom × spanning,
    maar nooit meer dan het verwachte vermogen van de auto: 16 A × 230 V = 3,7 kW haalt de auto niet.
    """
    if inp.mode == "uit" or inp.charger_mode not in CONNECTED or not dec.current_a:
        return 0.0
    return min(dec.current_a * inp.voltage_v / 1000, inp.charge_power_kw)


def _quarter(t):
    """Begin van het kwartier: het eerste planslot begint op 'nu', maar moet steeds hetzelfde tijdstip krijgen."""
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def decision_point(inp: Inputs, dec: Decision, dry_run: bool) -> Point:
    p = (Point(MEASUREMENT).tag("source", SOURCE).time(inp.now, WritePrecision.S)
         .field("would_kw", float(would_kw(inp, dec)))
         .field("mode", inp.mode)
         .field("charger_mode", inp.charger_mode or "unknown")
         .field("reason", dec.reason)
         .field("dry_run", dry_run)
         .field("send", dec.send)
         .field("needed_kwh", float(inp.needed_kwh))
         .field("session_kwh", float(inp.session_kwh))
         .field("remaining_kwh", float(dec.remaining_kwh))
         .field("charge_power_kw", float(inp.charge_power_kw)))
    if dec.current_a is not None:
        p = p.field("current_a", int(dec.current_a))
    if dec.wanted_a is not None:
        p = p.field("wanted_a", int(dec.wanted_a))
    if inp.avg_available_w is not None:
        p = p.field("available_w", float(inp.avg_available_w))
    if dec.solar_a is not None:
        p = p.field("solar_a", float(dec.solar_a))
    if dec.plan is not None and dec.plan.expected_cost_eur is not None:
        p = p.field("expected_cost_eur", float(dec.plan.expected_cost_eur))
    return p


def plan_points(dec, algo: str | None = None) -> list[Point]:
    """Per slot het geplande vermogen, op het begin van het kwartier. Elke beslissing overschrijft dezelfde
    tijdstippen, dus Grafana toont het laatste plan zonder losse punten op 'nu'."""
    if dec.plan is None:
        return []
    out = []
    for s in dec.plan.slots:
        hours = (s.end - s.start).total_seconds() / 3600
        p = Point(MEASUREMENT_PLAN).tag("source", SOURCE)
        if algo:
            p = p.tag("algo", algo)
        p = (p.time(_quarter(s.start), WritePrecision.S)
             .field("planned_kwh", float(s.kwh))
             .field("planned_kw", float(s.kwh / hours) if hours > 0 else 0.0)
             .field("charge", bool(s.charge)))
        if s.price is not None:
            p = p.field("price", float(s.price))
        out.append(p)
    return out


def plan_updates(prev_times: set, inp: Inputs, dec, algo: str | None = None) -> tuple[list[Point], set]:
    """Planpunten van deze beslissing, plus nullen voor toekomstige tijdstippen uit het vorige plan die niet meer in
    het nieuwe plan zitten (auto vol of losgekoppeld, modus uit, korter plan). Anders blijft een oud plan in de
    grafiek staan. Geeft (punten, tijdstippen van dit plan) terug."""
    points = plan_points(dec, algo)
    times = {p._time for p in points}
    now_q = _quarter(inp.now)
    for t in sorted(prev_times - times):
        if t >= now_q:
            p = Point(MEASUREMENT_PLAN).tag("source", SOURCE)
            if algo:
                p = p.tag("algo", algo)
            points.append(p.time(t, WritePrecision.S)
                          .field("planned_kwh", 0.0).field("planned_kw", 0.0).field("charge", False))
    return points, times


def decision_point_b(inp: Inputs, dec, state, dry_run: bool) -> Point:
    """Beslissing van algoritme B (tag algo=b). plug_in/started maken herstel na een herstart mogelijk."""
    p = (Point(MEASUREMENT).tag("source", SOURCE).tag("algo", "b").time(inp.now, WritePrecision.S)
         .field("would_kw", float(would_kw(inp, dec)))
         .field("reason", dec.reason)
         .field("dry_run", dry_run)
         .field("started", bool(state.started)))
    if dec.current_a is not None:
        p = p.field("current_a", int(dec.current_a))
    if state.plug_in is not None:
        p = p.field("plug_in", int(state.plug_in.timestamp()))
    if dec.window is not None:
        p = p.field("window_start", int(dec.window.start.timestamp()))
        if dec.window.avg_price is not None:
            p = p.field("window_avg_price", float(dec.window.avg_price))
    return p


def plug_in_from_modes(modes) -> object:
    """Inplugmoment uit de laadstatus-historie [(tijd, status), ...] (oud -> nieuw): het eerste 'connected_*' na de
    laatste 'disconnected'. None als de auto nu niet aangesloten is of er geen historie is."""
    if not modes or not str(modes[-1][1]).startswith("connected"):
        return None
    last_disc = max((i for i, (_, m) in enumerate(modes) if m == "disconnected"), default=-1)
    for t, m in modes[last_disc + 1:]:
        if str(m).startswith("connected"):
            return t
    return None


def price_points(slots) -> list[Point]:
    """Uurprijzen (EnergyZero, marktprijs incl. btw, excl. energiebelasting) op het begin van elk uur.
    Steeds dezelfde tijdstippen, dus opnieuw schrijven overschrijft alleen."""
    return [Point(MEASUREMENT_PRICES).tag("source", "energyzero").time(s.start, WritePrecision.S)
            .field("price", float(s.price)) for s in slots]


class InfluxWriter:
    def __init__(self, url: str, token: str, org: str, bucket: str):
        self.client = InfluxDBClient(url=url, token=token, org=org, timeout=15_000)
        self.write_api = self.client.write_api(write_options=SYNCHRONOUS)
        self.bucket, self.org = bucket, org
        self._plan_times: set = set()  # tijdstippen van het laatst geschreven plan
        self._plan_times_b: set = set()

    def write(self, inp: Inputs, dec: Decision, dry_run: bool) -> None:
        plan, self._plan_times = plan_updates(self._plan_times, inp, dec)
        self.write_api.write(self.bucket, self.org, [decision_point(inp, dec, dry_run), *plan])

    def write_b(self, inp: Inputs, dec, state, dry_run: bool) -> None:
        plan, self._plan_times_b = plan_updates(self._plan_times_b, inp, dec, algo="b")
        self.write_api.write(self.bucket, self.org, [decision_point_b(inp, dec, state, dry_run), *plan])

    def read_b_state(self):
        """Laatste plug_in/started van algoritme B (afgelopen 2 dagen), voor herstel na een herstart.
        Geeft (plug_in als datetime of None, started) of None als er niets is."""
        q = (f'from(bucket: "{self.bucket}") |> range(start: -2d)\n'
             '  |> filter(fn: (r) => r._measurement == "ev_charging" and r.algo == "b"\n'
             '      and (r._field == "plug_in" or r._field == "started" or r._field == "reason"))\n'
             '  |> last()')
        rows = {r.get_field(): r.get_value() for t in self.client.query_api().query(q, org=self.org) for r in t.records}
        if rows and rows.get("reason") != "niet aangesloten" and "plug_in" in rows:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(rows["plug_in"], timezone.utc), bool(rows.get("started", False))
        # nog geen B-data: inplugmoment uit de laadstatus die HA exporteert
        q = (f'from(bucket: "{self.bucket}") |> range(start: -3d)\n'
             '  |> filter(fn: (r) => r.entity_id == "marielle_van_ooi_charger_mode" and r._field == "state")')
        modes = [(r.get_time(), r.get_value()) for t in self.client.query_api().query(q, org=self.org) for r in t.records]
        plug_in = plug_in_from_modes(sorted(modes, key=lambda m: m[0]))
        return (plug_in, False) if plug_in else None

    def write_prices(self, slots) -> None:
        if slots:
            self.write_api.write(self.bucket, self.org, price_points(slots))

    def close(self) -> None:
        self.client.close()
