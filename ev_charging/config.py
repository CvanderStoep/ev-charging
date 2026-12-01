"""Instellingen (uit de omgeving / .env) en entity-namen."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

TZ = "Europe/Amsterdam"

# Home Assistant-entities
CHARGER_MODE = "sensor.marielle_van_ooi_charger_mode"
SESSION_KWH = "sensor.marielle_van_ooi_session_total_charge"
CAR_POWER = "sensor.marielle_van_ooi_charge_power"
AVAILABLE_CURRENT = "number.marielle_van_ooi_available_current"
GRID_IMPORT = "sensor.tibber_pulse_scheepmakersingel_1_power"
GRID_EXPORT = "sensor.tibber_pulse_scheepmakersingel_1_power_production"
VOLTAGE = "sensor.tibber_pulse_scheepmakersingel_1_voltage_phase1"
BATTERY_POWER = "sensor.plug_in_battery_power"  # positief = laden
# Helpers (bediening); zolang ze nog niet bestaan gelden de standaardwaarden hieronder
MODE = "input_select.ev_modus"
DEPARTURE = "input_datetime.ev_vertrek"
CURRENT_PCT = "input_number.ev_huidig_procent"  # 0 = niet ingevuld
TARGET_PCT = "input_number.ev_doel_procent"
# Door de container gezet (alleen met HA_WRITE)
STATUS_SENSOR = "sensor.ev_charging"

SAMPLE_ENTITIES = (CHARGER_MODE, SESSION_KWH, CAR_POWER, GRID_IMPORT, GRID_EXPORT, VOLTAGE, BATTERY_POWER,
                   MODE, DEPARTURE, CURRENT_PCT, TARGET_PCT)


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "ja", "on")


@dataclass(frozen=True)
class Config:
    ha_url: str = "http://homeassistant:8123"
    ha_token: str = ""
    influx_url: str = ""
    influx_token: str = ""
    influx_org: str = "CVSIM"
    influx_bucket: str = "localdatadb2"

    dry_run: bool = True  # nooit de laadpaal sturen
    ha_write: bool = False  # sensor.ev_charging zetten en ev_huidig_procent terugzetten

    sample_seconds: int = 60
    decide_seconds: int = 300

    default_mode: str = "slim"
    default_departure: str = "17:00"
    default_target_pct: float = 80.0
    capacity_kwh: float = 42.0
    margin: float = 0.10
    default_kwh: float = 15.0

    min_current_a: int = 6
    max_current_a: int = 16
    default_power_kw: float = 2.2  # voorzichtig: liever te laag (plant dan meer uren)
    nominal_voltage_v: float = 230.0

    solar_margin_w: float = 200.0  # net licht op teruglevering houden, anders ontlaadt de thuisbatterij in de auto
    solar_avg_minutes: int = 5
    solar_stop_minutes: int = 10
    solar_beyond_need: bool = True  # zon ook na de behoefte (tot doel-%, of vol als niets is ingevuld)

    # Algoritme B "24-uursvenster" (window_algo.py)
    window_target_pct: float = 50.0  # blok lang genoeg voor dit deel van de accu (50 % van 42 kWh = 21 kWh)
    window_horizon_h: float = 24.0  # venster vanaf het inpluggen
    active_algo: str = "a"  # welk algoritme de laadpaal stuurt als DRY_RUN=false: "a" (zon + goedkoopste uren) of "b"

    switch_min_minutes: int = 15  # aan/uit hoogstens 1x per kwartier
    adjust_min_a: int = 2  # zon: alleen bijstellen bij >= 2 A verschil
    adjust_min_minutes: int = 5


def load_config(env: Mapping[str, str] | None = None) -> Config:
    e = os.environ if env is None else env
    d = Config()

    def get(name, default, cast=str):
        v = e.get(name)
        return default if v is None or v == "" else cast(v)

    return Config(
        ha_url=get("HA_URL", d.ha_url).rstrip("/"),
        ha_token=get("HA_TOKEN", d.ha_token),
        influx_url=get("INFLUX_URL", d.influx_url),
        influx_token=get("INFLUX_TOKEN", d.influx_token),
        influx_org=get("INFLUX_ORG", d.influx_org),
        influx_bucket=get("INFLUX_BUCKET", d.influx_bucket),
        dry_run=_bool(e.get("DRY_RUN"), d.dry_run),
        ha_write=_bool(e.get("HA_WRITE"), d.ha_write),
        sample_seconds=get("SAMPLE_SECONDS", d.sample_seconds, int),
        decide_seconds=get("DECIDE_SECONDS", d.decide_seconds, int),
        default_departure=get("DEFAULT_DEPARTURE", d.default_departure),
        default_target_pct=get("DEFAULT_TARGET_PCT", d.default_target_pct, float),
        default_kwh=get("DEFAULT_KWH", d.default_kwh, float),
        default_power_kw=get("DEFAULT_POWER_KW", d.default_power_kw, float),
        solar_margin_w=get("SOLAR_MARGIN_W", d.solar_margin_w, float),
        solar_beyond_need=_bool(e.get("SOLAR_BEYOND_NEED"), d.solar_beyond_need),
        window_target_pct=get("WINDOW_TARGET_PCT", d.window_target_pct, float),
        window_horizon_h=get("WINDOW_HORIZON_H", d.window_horizon_h, float),
        active_algo=get("ACTIVE_ALGO", d.active_algo).strip().lower(),
    )
