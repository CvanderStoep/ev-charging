"""Instellingen uit de omgeving (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

TZ = "Europe/Amsterdam"


@dataclass(frozen=True)
class Config:
    ha_url: str = "http://homeassistant:8123"
    ha_token: str = ""
    influx_url: str = ""
    influx_token: str = ""
    influx_org: str = "CVSIM"
    influx_bucket: str = "localdatadb2"


def load_config(env: Mapping[str, str] | None = None) -> Config:
    e = os.environ if env is None else env
    d = Config()
    return Config(
        ha_url=(e.get("HA_URL") or d.ha_url).rstrip("/"),
        ha_token=e.get("HA_TOKEN") or d.ha_token,
        influx_url=e.get("INFLUX_URL") or d.influx_url,
        influx_token=e.get("INFLUX_TOKEN") or d.influx_token,
        influx_org=e.get("INFLUX_ORG") or d.influx_org,
        influx_bucket=e.get("INFLUX_BUCKET") or d.influx_bucket,
    )
