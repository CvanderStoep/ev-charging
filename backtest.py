#!/usr/bin/env python3
"""Backtest: het eigen algoritme naast de echte (Zaptec-)laadsessies uit InfluxDB.

Per laadsessie drie kostenposten, voor dezelfde hoeveelheid kWh:
  direct  = meteen laden vanaf het aansluiten (de 'domme' basis)
  zaptec  = wat er werkelijk gebeurde (het slimme laden van Zaptec)
  A       = ev_charging.planner.make_plan (alleen het prijsdeel; zon zit niet in de backtest)
  B       = ev_charging.window_algo: 24 uur vanaf het inpluggen, goedkoopste blok voor 50 %, dan doorladen

Kosten zijn ZONDER SALDEREN (salderen stopt per 2027-01-01), per minuut:
  - stroom die extra van het net komt: marktprijs (EnergyZero, incl. btw) + energiebelasting (ENERGY_TAX_EUR_KWH,
    standaard 0,1065 = tarief 2027 incl. btw)
  - eigen zon die anders was teruggeleverd: de gemiste terugleverprijs = marktprijs - terugleverkosten
    (FEED_IN_COST_EUR_KWH, standaard 0)
Wat 'eigen zon' is, volgt uit de netmeting (Tibber Pulse): het net zonder de auto en zonder de thuisbatterij
('base' = huisverbruik - zon). Is dat negatief, dan is er zonne-overschot en dekt dat (een deel van) de auto; zo rekent
algoritme A live ook (de auto gaat voor de batterij). Stroom die de thuisbatterij in de auto ontlaadt, telt hier als
netstroom (zie kolom 'accu': klein).

Een sessie is een reeks laadminuten zonder pauze van --gap uur of langer (standaard 6), dus ook als hij over
middag of middernacht heen loopt.

Aansluiten en loskoppelen komen sinds 28-11-2026 uit sensor.marielle_van_ooi_charger_mode (plug_windows()).
Voor sessies daarvoor blijft de aanname van assumed_window() gelden (kolom 'bron' = aanname).

A wordt twee keer doorgerekend:
  A       vertrek = het echte loskoppelen (achteraf bekend; iets te gunstig)
  A_vt    vertrek = de ev_vertrek-instelling van dat moment (DEPARTURE_HISTORY), wat A live ook ziet
'laat_*' = kWh die bij het loskoppelen nog niet geladen waren (de auto was dan niet zo vol als bij Zaptec).
'accu' = kWh die de thuisbatterij ontlaadde terwijl de auto werkelijk (Zaptec) laadde.

Live (wat de container op de Pi in droge modus besliste, sinds 01-12-2026; measurement ev_charging):
  A_live  wat A op elk moment zou laden (would_kw), met de informatie die hij toen had. In droge modus telt A
          af op wat Zaptec werkelijk laadt, en laadt hij niet meer als Zaptec de auto al vol heeft: kWh_Al is
          daarom vaak minder dan kWh. Vergelijk A_live dus op EUR/kWh (A_l/kWh), niet op het totaal.
  B_live  zelfde kWh als Zaptec, vanaf het blok dat B live koos (laatste window_start in de sessie).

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
FILTER_MODE = 'r.entity_id == "marielle_van_ooi_charger_mode" and r._field == "state"'
FILTER_BATTERY = 'r.entity_id == "plug_in_battery_power" and r._field == "value"'  # positief = laden
FILTER_GRID_IMPORT = 'r.entity_id == "tibber_pulse_scheepmakersingel_1_power" and r._field == "value"'
FILTER_GRID_EXPORT = 'r.entity_id == "tibber_pulse_scheepmakersingel_1_power_production" and r._field == "value"'
ENERGY_TAX = float(os.getenv("ENERGY_TAX_EUR_KWH", "0.1065"))  # EUR/kWh incl. btw, tarief 2027
FEED_IN_COST = float(os.getenv("FEED_IN_COST_EUR_KWH", "0.0"))  # EUR/kWh terugleverkosten
# ev_vertrek door de tijd (lokale datum vanaf, uur): 17:00 bij de start, 08:00 sinds 04-12-2026
DEPARTURE_HISTORY = ((datetime(2000, 1, 1).date(), 17), (datetime(2026, 12, 4).date(), 8))
MIN_PLUG_MINUTES = 5  # kortere 'aansluitingen' zijn flitsen bij het loskoppelen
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


def query_states(client: InfluxDBClient, org: str, bucket: str, days: int) -> pd.Series:
    """Ruwe statuswissels van de laadpaal (tekst), op tijd gesorteerd."""
    q = f'''
from(bucket: "{bucket}")
  |> range(start: -{days}d)
  |> filter(fn: (r) => {FILTER_MODE})
  |> keep(columns: ["_time", "_value"])
'''
    df = client.query_api().query_data_frame(q, org=org)
    if isinstance(df, list):
        df = pd.concat(df) if df else pd.DataFrame()
    if df.empty:
        return pd.Series(dtype=str)
    s = df.set_index("_time")["_value"].astype(str)
    s.index = pd.to_datetime(s.index, utc=True)
    return s.sort_index()


def plug_windows(states: pd.Series, end=None) -> list[tuple[pd.Timestamp, pd.Timestamp | None]]:
    """(aangesloten, losgekoppeld) uit de statuswissels. Eerste connected_* na 'disconnected' = aansluiten;
    'disconnected' = loskoppelen. Een venster korter dan MIN_PLUG_MINUTES is een flits bij het loskoppelen en telt
    niet. Nog aangesloten aan het eind: losgekoppeld = None (of 'end' als die is opgegeven)."""
    out, plugged = [], None
    for t, state in states.items():
        if state == "disconnected":
            if plugged is not None:
                if t - plugged >= pd.Timedelta(minutes=MIN_PLUG_MINUTES):
                    out.append((plugged, t))
                plugged = None
        elif state.startswith("connected") and plugged is None:
            plugged = t
    if plugged is not None:
        out.append((plugged, end))
    return out


def find_window(windows, first, last):
    """Het aansluitvenster waarin de laadsessie (first..last) valt, of None."""
    for plug_in, unplug in windows:
        if plug_in <= first + pd.Timedelta(minutes=1) and (unplug is None or unplug >= last):
            return plug_in, unplug
    return None


def setting_departure(plug_in: pd.Timestamp) -> pd.Timestamp:
    """Eerstvolgende ev_vertrek na het aansluiten, volgens DEPARTURE_HISTORY."""
    local = plug_in.tz_convert(TZ)
    hour = [h for since, h in DEPARTURE_HISTORY if since <= local.date()][-1]
    dep = at_local(local.date(), hour)
    if dep <= local:
        dep = at_local(local.date() + timedelta(days=1), hour)
    return dep


def kwh_after(start, energy_kwh: float, power_kw: float, unplug) -> float:
    """Onafgebroken laden vanaf 'start': hoeveel kWh valt na het loskoppelen?"""
    if unplug is None:
        return 0.0
    in_time = max(0.0, (unplug - start) / pd.Timedelta(hours=1)) * power_kw
    return max(0.0, energy_kwh - in_time)


def plan_outcome(plan, energy_kwh: float, power_kw: float, departure, unplug,
                 prices: pd.Series) -> tuple[float, float, pd.Series]:
    """(kosten op marktprijs, kWh te laat, laadprofiel in W) van plan A. Wat niet vóór het vertrek past, laadt A
    live direct na het vertrek (REASON_AFTER_DEPARTURE); dat deel wordt hier ook zo gerekend."""
    cost = plan.expected_cost_eur if plan.expected_cost_eur is not None else float("nan")
    rest = max(0.0, energy_kwh - sum(s.kwh for s in plan.slots))
    late = plan_kwh_after(plan, unplug)
    profile = plan_profile(plan)
    if rest > 1e-6:
        cost += cost_direct(departure, rest, power_kw, prices)
        late += kwh_after(departure, rest, power_kw, unplug)
        profile = profile.add(continuous_profile(departure, rest, power_kw), fill_value=0)
    return cost, late, profile


def continuous_profile(start, energy_kwh: float, power_kw: float) -> pd.Series:
    """Laadvermogen (W) per minuut (UTC) bij onafgebroken laden vanaf 'start' tot de energie binnen is."""
    start = pd.Timestamp(start).tz_convert("UTC")
    minutes = int(energy_kwh / power_kw * 60)
    rest_kwh = energy_kwh - minutes * power_kw / 60
    values = [power_kw * 1000] * minutes + ([rest_kwh * 60 * 1000] if rest_kwh > 1e-9 else [])
    idx = pd.date_range(start.floor("min"), periods=len(values), freq="min")
    return pd.Series(values, index=idx, dtype=float)


def plan_profile(plan) -> pd.Series:
    """Laadvermogen (W) per minuut (UTC) volgens de geplande kWh per slot, gelijk verdeeld over het slot."""
    parts = []
    for s in plan.slots:
        if s.kwh <= 0:
            continue
        idx = pd.date_range(pd.Timestamp(s.start).tz_convert("UTC").floor("min"),
                            pd.Timestamp(s.end).tz_convert("UTC"), freq="min", inclusive="left")
        if len(idx):
            parts.append(pd.Series(s.kwh / len(idx) * 60 * 1000, index=idx))
    if not parts:
        return pd.Series(dtype=float)
    return pd.concat(parts).groupby(level=0).sum()


def solar_kwh(profile_w: pd.Series, base_w: pd.Series | None) -> float:
    """kWh van het laadprofiel die gedekt worden door teruglevering die er zonder de auto was geweest.
    base_w = netvermogen zonder auto en thuisbatterij (W, + = afname, - = zonne-overschot). Onbekend = geen zon."""
    if base_w is None or base_w.empty or profile_w.empty:
        return 0.0
    export = (-base_w.reindex(profile_w.index)).clip(lower=0).fillna(0)
    return float(pd.concat([profile_w.clip(lower=0), export], axis=1).min(axis=1).sum() / 1000 / 60)


def query_live(client: InfluxDBClient, org: str, bucket: str, days: int, field: str, algo_b: bool) -> pd.Series:
    """Ruwe live waarden (elke ~5 min) van algoritme A (geen algo-tag) of B (algo=b)."""
    algo = 'r.algo == "b"' if algo_b else "not exists r.algo"
    q = f'''
from(bucket: "{bucket}")
  |> range(start: -{days}d)
  |> filter(fn: (r) => r._measurement == "ev_charging" and r._field == "{field}" and {algo})
  |> keep(columns: ["_time", "_value"])
'''
    df = client.query_api().query_data_frame(q, org=org)
    if isinstance(df, list):
        df = pd.concat(df) if df else pd.DataFrame()
    if df.empty:
        return pd.Series(dtype=float)
    out = df.set_index("_time")["_value"].astype(float)
    out.index = pd.to_datetime(out.index, utc=True)
    return out.sort_index()


def live_profile(would_kw: pd.Series, start, end) -> pd.Series | None:
    """Live laadprofiel (W per minuut, UTC) tussen start en end: de laatste beslissing geldt tot de volgende,
    hooguit 10 minuten (langer stil = container gestopt, telt als 0). None als er in dit venster geen data is."""
    start, end = pd.Timestamp(start).tz_convert("UTC"), pd.Timestamp(end).tz_convert("UTC")
    if would_kw[(would_kw.index >= start) & (would_kw.index < end)].empty:
        return None
    grid = pd.DataFrame({"t": pd.date_range(start.floor("min"), end, freq="min", inclusive="left")})
    samples = pd.DataFrame({"t": would_kw.index, "kw": would_kw.to_numpy()})
    merged = pd.merge_asof(grid, samples, on="t", direction="backward",
                           tolerance=pd.Timedelta(minutes=10) - pd.Timedelta(seconds=1))
    return pd.Series(merged["kw"].fillna(0).clip(lower=0).to_numpy() * 1000, index=pd.DatetimeIndex(merged["t"]))


def profile_market_cost(profile_w: pd.Series, prices: pd.Series) -> float:
    """Kosten van een laadprofiel tegen de marktprijs (alle kWh)."""
    if profile_w.empty:
        return 0.0
    p = prices.reindex(profile_w.index.floor("h")).to_numpy()
    kwh = profile_w.to_numpy() / 1000 / 60
    used = kwh > 0
    if pd.isna(p[used]).any():
        return float("nan")
    return float((kwh[used] * p[used]).sum())


def without_netting(market_cost: float, energy_kwh: float, solar: float) -> float:
    """Kosten zonder salderen. market_cost telt alle kWh tegen de marktprijs; dat is voor zon ook goed (gemiste
    teruglevering). Netstroom krijgt er energiebelasting bij, zon de terugleverkosten eraf."""
    return market_cost + ENERGY_TAX * (energy_kwh - solar) - FEED_IN_COST * solar


def plan_kwh_after(plan, unplug) -> float:
    """kWh uit het plan die na het loskoppelen vallen."""
    late = 0.0
    for s in plan.slots:
        if s.kwh <= 0 or unplug is None or s.end <= unplug:
            continue
        span = (s.end - s.start).total_seconds()
        after = (s.end - max(s.start, unplug.to_pydatetime())).total_seconds()
        late += s.kwh * min(1.0, after / span)
    return max(0.0, late)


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


def battery_to_car(part_w: pd.Series, battery_w: pd.Series | None) -> float:
    """kWh die de thuisbatterij ontlaadde terwijl de auto laadde (per minuut het kleinste van de twee)."""
    if battery_w is None or battery_w.empty:
        return float("nan")
    batt = battery_w.reindex(part_w.index.tz_convert("UTC")).to_numpy()
    discharge = (-pd.Series(batt, index=part_w.index)).clip(lower=0).fillna(0)
    car = part_w.where(part_w > CHARGING_W, 0)
    return float(pd.concat([car, discharge], axis=1).min(axis=1).sum() / 1000 / 60)


def sessions(power_w: pd.Series, prices: pd.Series, plug_in_hour: int, departure_hour: int,
             gap_hours: float = 6.0, windows=None, battery_w: pd.Series | None = None,
             base_w: pd.Series | None = None, live_a: pd.Series | None = None,
             live_b_start: pd.Series | None = None) -> pd.DataFrame:
    """Per sessie de kosten ZONDER salderen per methode. base_w: net zonder auto en thuisbatterij (W, UTC/minuut)."""
    local = power_w.tz_convert(TZ)
    rows = []
    prev_end = None
    for first, last in split_sessions(local, gap_hours):
        part = local[(local.index >= first) & (local.index <= last)].fillna(0)
        charging = part[part > CHARGING_W]
        kwh_minute = part.clip(lower=0) / 1000 / 60
        energy = kwh_minute.sum()
        window = find_window(windows or [], first, last)
        if window is not None:
            plug_in = window[0].tz_convert(TZ)
            unplug = None if window[1] is None else window[1].tz_convert(TZ)
            # nog aangesloten: neem als vertrek het moment waarop het laden klaar was
            departure = unplug if unplug is not None else last + pd.Timedelta(minutes=1)
            departure_setting = setting_departure(plug_in)
            source = "echt"
        else:
            plug_in, departure = assumed_window(first, last, prev_end, plug_in_hour, departure_hour)
            unplug, departure_setting, source = None, departure, "aanname"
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
        unplug_utc = None if unplug is None else unplug.tz_convert("UTC")
        ours, late_a, prof_a = plan_outcome(plan, energy, power_kw, departure_utc, unplug_utc, prices)
        # A zoals hij live rekent: met de ev_vertrek-instelling als vertrektijd
        dep_set_utc = departure_setting.tz_convert("UTC")
        plan_vt = make_plan(
            ChargeRequest(plug_in_utc.to_pydatetime(), dep_set_utc.to_pydatetime(), energy, power_kw),
            price_slots(prices, plug_in_utc, dep_set_utc),
        )
        ours_vt, late_avt, prof_avt = plan_outcome(plan_vt, energy, power_kw, dep_set_utc, unplug_utc, prices)
        # algoritme B: 24 uur vanaf het inpluggen, goedkoopste blok voor 50 %, dan doorladen
        cfg = Config()
        b_slots = price_slots(prices, plug_in_utc, plug_in_utc + pd.Timedelta(hours=cfg.window_horizon_h + 12))
        b_cost, b_start = window_algo.simulate_cost(plug_in_utc.to_pydatetime(), energy, power_kw, b_slots, cfg)
        direct_cost = cost_direct(plug_in_utc, energy, power_kw, prices)

        # zon per methode (kWh die door anders teruggeleverde stroom gedekt worden)
        zaptec_profile = part.clip(lower=0).tz_convert("UTC")
        zon = {
            "direct": solar_kwh(continuous_profile(plug_in_utc, energy, power_kw), base_w),
            "zaptec": solar_kwh(zaptec_profile, base_w),
            "A": solar_kwh(prof_a, base_w),
            "A_vt": solar_kwh(prof_avt, base_w),
            "B": solar_kwh(continuous_profile(pd.Timestamp(b_start), energy, power_kw), base_w),
        }
        market = {"direct": direct_cost, "zaptec": actual, "A": ours, "A_vt": ours_vt,
                  "B": float("nan") if b_cost is None else b_cost}

        # live: A zoals hij in droge modus besliste, B vanaf het blok dat hij live koos
        a_live = b_live = kwh_al = laat_bl = float("nan")
        b_live_start = ""
        if source == "echt" and live_a is not None and not live_a.empty:
            prof = live_profile(live_a, plug_in_utc, departure_utc)
            if prof is not None:
                kwh_al = float(prof.sum() / 1000 / 60)
                a_live = without_netting(profile_market_cost(prof, prices), kwh_al, solar_kwh(prof, base_w))
        if source == "echt" and live_b_start is not None and not live_b_start.empty:
            sel = live_b_start[(live_b_start.index >= plug_in_utc) & (live_b_start.index < departure_utc)]
            if not sel.empty:
                bl_start = pd.Timestamp(int(sel.iloc[-1]), unit="s", tz="UTC")
                prof_bl = continuous_profile(bl_start, energy, power_kw)
                b_live = without_netting(profile_market_cost(prof_bl, prices), energy, solar_kwh(prof_bl, base_w))
                laat_bl = kwh_after(bl_start, energy, power_kw, unplug_utc)
                b_live_start = f"{bl_start.tz_convert(plug_in.tz):%d-%m %H:%M}"

        rows.append({
            "bron": source,
            "aangesloten": f"{plug_in:%a %d-%m %H:%M}",
            "los": f"{departure:%d-%m %H:%M}" + ("" if unplug is not None or source == "aanname" else "*"),
            "laden": f"{first:%H:%M}-{last + pd.Timedelta(minutes=1):%H:%M}",
            "kWh": energy,
            "kW": power_kw,
            **{k: without_netting(market[k], energy, zon[k]) for k in market},
            "zon_Z": zon["zaptec"],
            "zon_A": zon["A"],
            "laat_dir": kwh_after(plug_in_utc, energy, power_kw, unplug_utc),
            "laat_A": late_a,
            "laat_Avt": late_avt,
            "laat_B": kwh_after(pd.Timestamp(b_start), energy, power_kw, unplug_utc),
            "B_live": b_live,
            "laat_Bl": laat_bl,
            "A_live": a_live,
            "kWh_Al": kwh_al,
            "accu": battery_to_car(part, battery_w),
            "A_uren": ",".join(f"{s.start.astimezone(plug_in.tz):%H}" for s in plan.slots if s.charge),
            "B_start": f"{pd.Timestamp(b_start).tz_convert(plug_in.tz):%d-%m %H:%M}",
            "Bl_start": b_live_start,
        })
    return pd.DataFrame(rows)


def summarize(df: pd.DataFrame, title: str, show_live: bool = True) -> None:
    ok = df.dropna(subset=["zaptec", "A", "A_vt", "B", "direct"])
    kwh = ok["kWh"].sum()
    print(f"\n{title}: {len(df)} sessies, {len(ok)} met volledige prijzen, {kwh:.1f} kWh "
          f"(alle methodes op dezelfde kWh), kosten zonder salderen")
    for col, late, name in (("direct", "laat_dir", "direct laden"), ("zaptec", None, "Zaptec (werkelijk)"),
                            ("A", "laat_A", "A, vertrek = loskoppelen"), ("A_vt", "laat_Avt", "A, vertrek = ev_vertrek"),
                            ("B", "laat_B", "B: 24-uursvenster")):
        per_kwh = ok[col].sum() / kwh if kwh else float("nan")
        late_txt = "" if late is None else (f"   te laat {ok[late].sum():5.1f} kWh in "
                                            f"{int((ok[late] > 0.05).sum())} sessies")
        print(f"  {name:26} EUR {ok[col].sum():7.2f}   EUR {per_kwh:.3f}/kWh   "
              f"t.o.v. Zaptec {ok[col].sum() - ok['zaptec'].sum():+6.2f}{late_txt}")
    live = df.dropna(subset=["zaptec", "B_live", "A_live"])
    if show_live and len(live):
        z_kwh = live["kWh"].sum()
        print(f"  live (droge modus, {len(live)} sessies sinds 01-12, {z_kwh:.1f} kWh):")
        print(f"    {'Zaptec (zelfde sessies)':24} EUR {live['zaptec'].sum():7.2f}   EUR {live['zaptec'].sum() / z_kwh:.3f}/kWh")
        print(f"    {'B live (zelfde kWh)':24} EUR {live['B_live'].sum():7.2f}   EUR {live['B_live'].sum() / z_kwh:.3f}/kWh   "
              f"t.o.v. Zaptec {live['B_live'].sum() - live['zaptec'].sum():+6.2f}   te laat {live['laat_Bl'].sum():5.1f} kWh in "
              f"{int((live['laat_Bl'] > 0.05).sum())} sessies")
        a_kwh = live["kWh_Al"].sum()
        print(f"    {'A live (eigen kWh)':24} EUR {live['A_live'].sum():7.2f}   EUR {live['A_live'].sum() / a_kwh:.3f}/kWh   "
              f"over {a_kwh:.1f} kWh ({a_kwh / z_kwh:.0%} van wat Zaptec laadde)")
    if ok["accu"].notna().any():
        print(f"  thuisbatterij -> auto tijdens Zaptec-laden: {ok['accu'].sum():.1f} kWh "
              f"in {int((ok['accu'] > 0.05).sum())} sessies")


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
        states = query_states(client, org, bucket, args.days)
        battery = query_series(client, org, bucket, FILTER_BATTERY, "1m", args.days)
        grid_in = query_series(client, org, bucket, FILTER_GRID_IMPORT, "1m", args.days)
        grid_out = query_series(client, org, bucket, FILTER_GRID_EXPORT, "1m", args.days)
        live_a = query_live(client, org, bucket, args.days, "would_kw", algo_b=False)
        live_b_start = query_live(client, org, bucket, args.days, "window_start", algo_b=True)
    if power.empty or prices.empty:
        print(f"Geen data: {len(power)} laadpunten, {len(prices)} prijzen.")
        return 1

    windows = plug_windows(states)
    base = None
    if not grid_in.empty and not grid_out.empty:
        net = grid_in.sub(grid_out, fill_value=0)  # + = afname, - = teruglevering
        # net zonder auto en zonder thuisbatterij (batterij + = laden) = huisverbruik - zon
        base = net.sub(power.reindex(net.index).fillna(0)).sub(battery.reindex(net.index).fillna(0))
    print(f"Kosten zonder salderen: marktprijs + energiebelasting {ENERGY_TAX:.4f} EUR/kWh voor netstroom, "
          f"gemiste terugleverprijs (marktprijs - {FEED_IN_COST:.4f}) voor eigen zon.\n")
    df = sessions(power, prices, args.plug_in, args.departure, args.gap, windows=windows, battery_w=battery,
                  base_w=base, live_a=live_a, live_b_start=live_b_start)
    if df.empty:
        print("Geen laadsessies gevonden.")
        return 1

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    print(df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))
    print("* = nog aangesloten; als vertrek geldt het einde van het laden")
    real = df[df["bron"] == "echt"]
    split = bool(len(real)) and len(real) < len(df)
    summarize(df, "Alle sessies", show_live=not split)
    if split:
        summarize(real, "Alleen sessies met echte aansluittijden")
    if args.csv:
        df.to_csv(args.csv, index=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
