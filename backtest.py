#!/usr/bin/env python3
"""Backtest: het eigen algoritme naast de echte (Zaptec-)laadsessies uit InfluxDB.

Per nacht drie kostenposten, voor dezelfde hoeveelheid kWh:
  direct  = meteen laden vanaf het aansluiten (de 'domme' basis)
  zaptec  = wat er werkelijk gebeurde (het slimme laden van Zaptec)
  ons     = ev_charging.planner.make_plan

Kosten zijn op marktprijs incl. btw (EnergyZero). Energiebelasting is per kWh gelijk en valt in het verschil weg.

Beperking: het tijdstip van aansluiten en vertrekken staat niet in InfluxDB. Het venster is daarom
[min(eerste laadminuut, --plug-in), max(laatste laadminuut, --departure)], dus mogelijk ruimer dan in werkelijkheid.

Standaard op de Mac-kopie van InfluxDB (localhost); niet op de Pi draaien (zware query's).

    uv run python backtest.py --days 60
"""
from __future__ import annotations

import argparse
import os
import sys
import warnings
from datetime import timedelta

import pandas as pd
from influxdb_client import InfluxDBClient
from influxdb_client.client.warnings import MissingPivotFunction

from ev_charging.planner import ChargeRequest, PriceSlot, make_plan

warnings.simplefilter("ignore", MissingPivotFunction)
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

TZ = "Europe/Amsterdam"
FILTER_CAR = 'r.entity_id == "marielle_van_ooi_charge_power" and r._field == "value"'
FILTER_PRICE = 'r.entity_id == "energyzero_today_energy_current_hour_price" and r._field == "value"'
CHARGING_W = 100  # vanaf dit vermogen telt een minuut als 'laden'
MIN_SESSION_KWH = 0.5
PI_HOSTS = ("192.168.68.131", "raspberrypi400")


def query_series(client: InfluxDBClient, org: str, bucket: str, filt: str, every: str, days: int) -> pd.Series:
    """Signaal op een vast raster; HA schrijft alleen bij een wijziging, dus de laatste waarde blijft gelden."""
    q = f'''
from(bucket: "{bucket}")
  |> range(start: -{days}d)
  |> filter(fn: (r) => {filt})
  |> aggregateWindow(every: {every}, fn: last, createEmpty: true, timeSrc: "_start")
  |> fill(usePrevious: true)
  |> keep(columns: ["_time", "_value"])
'''
    df = client.query_api().query_data_frame(q, org=org)
    if isinstance(df, list):
        df = pd.concat(df) if df else pd.DataFrame()
    if df.empty:
        return pd.Series(dtype=float)
    s = df.set_index("_time")["_value"].astype(float)
    s.index = pd.to_datetime(s.index, utc=True)
    return s.sort_index()


def price_slots(prices: pd.Series, start, end) -> list[PriceSlot]:
    sel = prices[(prices.index >= start.floor("h")) & (prices.index < end)].dropna()
    return [PriceSlot(t.to_pydatetime(), (t + pd.Timedelta(hours=1)).to_pydatetime(), float(p)) for t, p in sel.items()]


def cost_direct(start, energy_kwh: float, power_kw: float, prices: pd.Series) -> float:
    """Kosten als je meteen vanaf 'start' laadt tot de energie binnen is."""
    t, remaining, cost = start, energy_kwh, 0.0
    while remaining > 1e-9:
        hour = t.floor("h")
        end = hour + pd.Timedelta(hours=1)
        kwh = min(remaining, power_kw * (end - t) / pd.Timedelta(hours=1))
        price = prices.get(hour)
        if price is None or pd.isna(price):
            return float("nan")
        cost += kwh * price
        remaining -= kwh
        t = end
    return cost


def sessions(power_w: pd.Series, prices: pd.Series, plug_in_hour: int, departure_hour: int) -> pd.DataFrame:
    local = power_w.tz_convert(TZ)
    rows = []
    # een 'nacht' loopt van 12:00 tot 12:00 de volgende dag
    first_day = (local.index.min() - pd.Timedelta(hours=12)).normalize()
    last_day = (local.index.max() - pd.Timedelta(hours=12)).normalize()
    for day in pd.date_range(first_day, last_day, freq="D"):
        lo, hi = day + pd.Timedelta(hours=12), day + pd.Timedelta(hours=36)
        night = local[(local.index >= lo) & (local.index < hi)].fillna(0)
        charging = night[night > CHARGING_W]
        kwh_minute = night.clip(lower=0) / 1000 / 60
        energy = kwh_minute.sum()
        if charging.empty or energy < MIN_SESSION_KWH:
            continue

        plug_in = min(charging.index.min(), day + pd.Timedelta(hours=plug_in_hour))
        departure = max(charging.index.max() + pd.Timedelta(minutes=1), day + pd.Timedelta(hours=24 + departure_hour))
        power_kw = charging.quantile(0.95) / 1000

        price_per_minute = prices.reindex(kwh_minute.index.tz_convert("UTC").floor("h")).to_numpy()
        actual = float((kwh_minute.to_numpy() * price_per_minute).sum()) if not pd.isna(price_per_minute).any() else float("nan")

        plug_in_utc, departure_utc = plug_in.tz_convert("UTC"), departure.tz_convert("UTC")
        plan = make_plan(
            ChargeRequest(plug_in_utc.to_pydatetime(), departure_utc.to_pydatetime(), energy, power_kw),
            price_slots(prices, plug_in_utc, departure_utc),
        )
        ours = plan.expected_cost_eur if plan.expected_cost_eur is not None else float("nan")

        rows.append({
            "nacht": day.date(),
            "kWh": energy,
            "kW": power_kw,
            "venster": f"{plug_in:%H:%M}-{departure:%H:%M}",
            "direct": cost_direct(plug_in_utc, energy, power_kw, prices),
            "zaptec": actual,
            "ons": ours,
            "ons_uren": ",".join(f"{s.start.astimezone(plug_in.tz):%H}" for s in plan.slots if s.charge),
        })
    return pd.DataFrame(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--plug-in", type=int, default=17, help="aangenomen aansluituur (lokaal), standaard 17")
    ap.add_argument("--departure", type=int, default=7, help="aangenomen vertrekuur (lokaal), standaard 7")
    ap.add_argument("--csv", help="schrijf de tabel ook naar dit CSV-bestand")
    ap.add_argument("--allow-pi", action="store_true", help="toch tegen de InfluxDB op de Pi draaien")
    args = ap.parse_args()

    url = os.getenv("INFLUX_URL", "http://localhost:8086")
    token, org = os.getenv("INFLUX_TOKEN", ""), os.getenv("INFLUX_ORG", "CVSIM")
    bucket = os.getenv("INFLUX_BUCKET", "localdatadb2")
    if any(h in url for h in PI_HOSTS) and not args.allow_pi:
        print(f"INFLUX_URL wijst naar de Pi ({url}). Draai de backtest op de Mac-kopie, of gebruik --allow-pi.")
        return 2
    if not token:
        print("INFLUX_TOKEN ontbreekt (zet hem in .env).")
        return 2

    with InfluxDBClient(url=url, token=token, org=org, timeout=120_000) as client:
        power = query_series(client, org, bucket, FILTER_CAR, "1m", args.days)
        prices = query_series(client, org, bucket, FILTER_PRICE, "1h", args.days)
    if power.empty or prices.empty:
        print(f"Geen data: {len(power)} laadpunten, {len(prices)} prijzen.")
        return 1

    df = sessions(power, prices, args.plug_in, args.departure)
    if df.empty:
        print("Geen laadsessies gevonden.")
        return 1

    pd.set_option("display.width", 160)
    print(df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))
    ok = df.dropna(subset=["zaptec", "ons", "direct"])
    print(f"\n{len(df)} nachten, {len(ok)} met volledige prijzen, {ok['kWh'].sum():.1f} kWh")
    print(f"totaal  direct: EUR {ok['direct'].sum():.2f}   zaptec: EUR {ok['zaptec'].sum():.2f}   ons: EUR {ok['ons'].sum():.2f}")
    print(f"ons t.o.v. zaptec: EUR {ok['ons'].sum() - ok['zaptec'].sum():+.2f}   "
          f"ons t.o.v. direct: EUR {ok['ons'].sum() - ok['direct'].sum():+.2f}")
    if args.csv:
        df.to_csv(args.csv, index=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
