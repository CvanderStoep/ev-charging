#!/usr/bin/env python3
"""Backtest: het eigen algoritme naast de echte (Zaptec-)laadsessies uit InfluxDB.

Per laadsessie drie kostenposten, voor dezelfde hoeveelheid kWh:
  direct  = meteen laden vanaf het aansluiten (de 'domme' basis)
  zaptec  = wat er werkelijk gebeurde (het slimme laden van Zaptec)
  A       = ev_charging.planner.make_plan (alleen het prijsdeel; zon zit niet in de backtest)
  B       = ev_charging.window_algo: 24 uur vanaf het inpluggen, goedkoopste blok voor 50 %, dan doorladen

Kosten zijn op marktprijs incl. btw (EnergyZero). Energiebelasting is per kWh gelijk en valt in het verschil weg.

Een sessie is een reeks laadminuten zonder pauze van --gap uur of langer (standaard 6), dus ook als hij over
middag of middernacht heen loopt.

Beperking: het tijdstip van aansluiten en vertrekken staat niet in InfluxDB; zie assumed_window(). Het
aangenomen venster kan ruimer zijn dan in werkelijkheid, en dan ziet ons plan er te gunstig uit.

Standaard op de Mac-kopie van InfluxDB (localhost); niet op de Pi draaien (zware query's).

    uv run python backtest.py --days 60
"""
from __future__ import annotations

import argparse
import os
import sys
import warnings
from datetime import datetime, time, timedelta

import pandas as pd
from influxdb_client import InfluxDBClient
from influxdb_client.client.warnings import MissingPivotFunction

from ev_charging.config import Config
from ev_charging.planner import ChargeRequest, PriceSlot, make_plan
from ev_charging import window_algo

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


def split_sessions(power_w: pd.Series, gap_hours: float) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """(eerste, laatste) laadminuut per sessie. Een pauze korter dan gap_hours (bijv. Zaptec dat op een goedkoper
    uur wacht) hoort bij dezelfde sessie; een langere pauze begint een nieuwe."""
    charging = power_w[power_w.fillna(0) > CHARGING_W].index
    if charging.empty:
        return []
    out, start, prev = [], charging[0], charging[0]
    for t in charging[1:]:
        if t - prev >= pd.Timedelta(hours=gap_hours):
            out.append((start, prev))
            start = t
        prev = t
    out.append((start, prev))
    return out


def assumed_window(first, last, prev_end, plug_in_hour: int, departure_hour: int, night_end_hour: int = 7):
    """Aangenomen aansluit- en vertrektijd (lokaal); de echte staan niet in InfluxDB.

    - Begint het laden na plug_in_hour, of 's nachts vóór night_end_hour: aangesloten om plug_in_hour
      (die dag resp. de dag ervoor), Zaptec heeft dan gewacht.
    - Begint het overdag: aangesloten op het moment dat het laden begon.
    - Nooit vóór het einde van de vorige sessie.
    - Vertrek: het eerstvolgende departure_hour na aansluiten, of later als het laden langer doorliep.
    """
    day = first.date()
    if first.hour >= plug_in_hour:
        plug_in = at_local(day, plug_in_hour)
    elif first.hour < night_end_hour:
        plug_in = at_local(day - timedelta(days=1), plug_in_hour)
    else:
        plug_in = first
    if prev_end is not None:
        plug_in = max(plug_in, prev_end)
    plug_in = min(plug_in, first)

    departure = at_local(plug_in.date(), departure_hour)
    if departure <= plug_in:
        departure = at_local(plug_in.date() + timedelta(days=1), departure_hour)
    departure = max(departure, last + pd.Timedelta(minutes=1))
    return plug_in, departure


def at_local(day, hour: int) -> pd.Timestamp:
    """Kloktijd 'hour' op 'day' in Nederland, ook op dagen met een zomer-/wintertijdwissel."""
    return pd.Timestamp(datetime.combine(day, time(hour))).tz_localize(
        TZ, ambiguous=True, nonexistent="shift_forward")


def sessions(power_w: pd.Series, prices: pd.Series, plug_in_hour: int, departure_hour: int,
             gap_hours: float = 6.0) -> pd.DataFrame:
    local = power_w.tz_convert(TZ)
    rows = []
    prev_end = None
    for first, last in split_sessions(local, gap_hours):
        part = local[(local.index >= first) & (local.index <= last)].fillna(0)
        charging = part[part > CHARGING_W]
        kwh_minute = part.clip(lower=0) / 1000 / 60
        energy = kwh_minute.sum()
        plug_in, departure = assumed_window(first, last, prev_end, plug_in_hour, departure_hour)
        prev_end = last + pd.Timedelta(minutes=1)
        if energy < MIN_SESSION_KWH:
            continue

        power_kw = charging.quantile(0.95) / 1000

        price_per_minute = prices.reindex(kwh_minute.index.tz_convert("UTC").floor("h")).to_numpy()
        actual = float((kwh_minute.to_numpy() * price_per_minute).sum()) if not pd.isna(price_per_minute).any() else float("nan")

        plug_in_utc, departure_utc = plug_in.tz_convert("UTC"), departure.tz_convert("UTC")
        plan = make_plan(
            ChargeRequest(plug_in_utc.to_pydatetime(), departure_utc.to_pydatetime(), energy, power_kw),
            price_slots(prices, plug_in_utc, departure_utc),
        )
        ours = plan.expected_cost_eur if plan.expected_cost_eur is not None else float("nan")
        # algoritme B: 24 uur vanaf het inpluggen, goedkoopste blok voor 50 %, dan doorladen
        cfg = Config()
        b_slots = price_slots(prices, plug_in_utc, plug_in_utc + pd.Timedelta(hours=cfg.window_horizon_h + 12))
        b_cost, b_start = window_algo.simulate_cost(plug_in_utc.to_pydatetime(), energy, power_kw, b_slots, cfg)

        rows.append({
            "aangesloten": f"{plug_in:%d-%m %H:%M}",
            "vertrek": f"{departure:%d-%m %H:%M}",
            "laden": f"{first:%d-%m %H:%M}-{last + pd.Timedelta(minutes=1):%H:%M}",
            "kWh": energy,
            "kW": power_kw,
            "direct": cost_direct(plug_in_utc, energy, power_kw, prices),
            "zaptec": actual,
            "A": ours,
            "B": float("nan") if b_cost is None else b_cost,
            "A_uren": ",".join(f"{s.start.astimezone(plug_in.tz):%H}" for s in plan.slots if s.charge),
            "B_start": f"{pd.Timestamp(b_start).tz_convert(plug_in.tz):%d-%m %H:%M}",
        })
    return pd.DataFrame(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--plug-in", type=int, default=17, help="aangenomen aansluituur (lokaal), standaard 17")
    ap.add_argument("--departure", type=int, default=17, help="aangenomen vertrekuur (lokaal), standaard 17")
    ap.add_argument("--gap", type=float, default=6.0,
                    help="pauze (uren) waarna een nieuwe sessie begint, standaard 6")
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

    df = sessions(power, prices, args.plug_in, args.departure, args.gap)
    if df.empty:
        print("Geen laadsessies gevonden.")
        return 1

    pd.set_option("display.width", 160)
    print(df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))
    ok = df.dropna(subset=["zaptec", "A", "B", "direct"])
    kwh = ok["kWh"].sum()
    print(f"\n{len(df)} sessies, {len(ok)} met volledige prijzen, {kwh:.1f} kWh (alle methodes op dezelfde kWh)")
    for col, name in (("direct", "direct laden"), ("zaptec", "Zaptec (werkelijk)"),
                      ("A", "A: zon + goedkoopste uren"), ("B", "B: 24-uursvenster")):
        per_kwh = ok[col].sum() / kwh if kwh else float("nan")
        print(f"  {name:28} EUR {ok[col].sum():7.2f}   EUR {per_kwh:.3f}/kWh   "
              f"t.o.v. Zaptec {ok[col].sum() - ok['zaptec'].sum():+.2f}")
    if args.csv:
        df.to_csv(args.csv, index=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
