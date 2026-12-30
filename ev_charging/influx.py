"""Uurprijzen naar InfluxDB, voor Grafana en de scenario's."""
from __future__ import annotations

from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS

MEASUREMENT_PRICES = "energy_prices"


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

    def write_prices(self, slots) -> None:
        if slots:
            self.write_api.write(self.bucket, self.org, price_points(slots))

    def close(self) -> None:
        self.client.close()
