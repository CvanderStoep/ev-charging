"""Gegevens voor de scenario's: leest de Mac-kopie van InfluxDB, nooit de Pi.

Opgehaalde gegevens staan in .simcache/ (niet in git: daar staat in wanneer jullie weg zijn). Is de Mac-kopie
vernieuwd, dan wordt alles vanzelf opnieuw opgehaald. Uurprijzen komen uit InfluxDB (energy_prices, sinds 29-11-2026);
ontbrekende uren worden aangevuld via de EnergyZero-integratie in Home Assistant (alleen lezen).
"""
from __future__ import annotations

import os
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from influxdb_client import InfluxDBClient
from influxdb_client.client.warnings import MissingPivotFunction

from ev_charging.config import TZ, load_config
from ev_charging.ha import HAClient
from ev_charging.prices import parse_energyzero

warnings.simplefilter("ignore", MissingPivotFunction)
load_dotenv()

FILTER_CAR = 'r.entity_id == "marielle_van_ooi_charge_power" and r._field == "value"'
FILTER_MODE = 'r.entity_id == "marielle_van_ooi_charger_mode" and r._field == "state"'
FILTER_BATTERY = 'r.entity_id == "plug_in_battery_power" and r._field == "value"'  # positief = laden
FILTER_GRID_IMPORT = 'r.entity_id == "tibber_pulse_scheepmakersingel_1_power" and r._field == "value"'
FILTER_GRID_EXPORT = 'r.entity_id == "tibber_pulse_scheepmakersingel_1_power_production" and r._field == "value"'
FILTER_PRICE = 'r._measurement == "energy_prices" and r._field == "price"'
MAX_ZON_W = 6000  # hoger is een meetfout van de logger
FILTER_SOLAR = f'r._measurement == "solarpanel" and r._field == "power" and r._value >= 0.0 and r._value < {MAX_ZON_W}.0'
PI_HOSTS = ("192.168.68.131", "raspberrypi400")

STAP = pd.Timedelta(minutes=5)
CACHE = Path(__file__).resolve().parent.parent / ".simcache"
BEGIN = pd.Timestamp("2026-11-17", tz=TZ)  # sinds dan exporteert HA laadpaal, netmeting en thuisbatterij
REF_VAN, REF_TOT = "2026-11-29", "2026-12-20"  # drie hele weken met echte aansluittijden
STANDAARD_KW = 3.5
MIN_AANGESLOTEN = pd.Timedelta(minutes=5)  # korter is een flits bij het loskoppelen


@dataclass
class Beurt:
    """Eén keer aangesloten zijn. rit_kwh = verbruikt sinds de vorige keer."""
    van: pd.Timestamp
    tot: pd.Timestamp
    rit_kwh: float = 0.0
    kw: float = STANDAARD_KW


@dataclass
class Wereld:
    basis_w: pd.Series  # huisverbruik - zon (W), per 5 min, UTC
    prijs: pd.Series  # marktprijs per uur, UTC
    beurten: list[Beurt]
    accu_w: pd.Series | None = None
    zaptec_w: pd.Series | None = None  # wat er echt geladen werd


def verdeel_ritten(beurten: list[Beurt], geladen: list[float], vol: list[bool]) -> None:
    """Vul rit_kwh: tussen twee volle accu's is er precies zoveel verreden als er geladen is."""
    groep: list[int] = []

    def sluit():
        totaal = sum(geladen[i] for i in groep)
        weg = [((beurten[i].van - beurten[i - 1].tot) / pd.Timedelta(hours=1)) if i else 12.0 for i in groep]
        som = sum(weg) or 1.0
        gereden = nodig = 0.0
        for i, w in zip(groep, weg):
            nodig += geladen[i]
            deel = max(totaal * w / som, nodig - gereden)  # nooit minder tekort dan er echt bij ging
            beurten[i].rit_kwh = min(deel, totaal - gereden)
            gereden += beurten[i].rit_kwh
        groep.clear()

    for i in range(len(beurten)):
        groep.append(i)
        if vol[i]:
            sluit()
    if groep:
        sluit()


# ---------- InfluxDB en cache ----------

def _vraag(flux: str) -> pd.Series:
    """Voer een Flux-vraag uit op de Mac-kopie; geeft een reeks op tijd (UTC)."""
    url = os.getenv("INFLUX_URL", "http://localhost:8086")
    if any(h in url for h in PI_HOSTS):
        raise SystemExit("INFLUX_URL wijst naar de Pi; scenario's draaien alleen op de Mac-kopie.")
    org, bucket = os.getenv("INFLUX_ORG", "CVSIM"), os.getenv("INFLUX_BUCKET", "localdatadb2")
    with InfluxDBClient(url=url, token=os.getenv("INFLUX_TOKEN", ""), org=org, timeout=60_000) as c:
        df = c.query_api().query_data_frame(f'from(bucket: "{bucket}") {flux} |> keep(columns: ["_time", "_value"])', org=org)
    if isinstance(df, list):
        df = pd.concat(df) if df else pd.DataFrame()
    if df.empty:
        return pd.Series(dtype=float)
    s = df.set_index("_time")["_value"]
    s.index = pd.to_datetime(s.index, utc=True)
    return s.sort_index()


def _bereik(van: pd.Timestamp, tot: pd.Timestamp) -> str:
    return f'|> range(start: {van.tz_convert("UTC"):%Y-%m-%dT%H:%M:%SZ}, stop: {tot.tz_convert("UTC"):%Y-%m-%dT%H:%M:%SZ})'


def _cache(naam: str, haal) -> pd.Series:
    """CSV-cache, zodat een volgende run geen InfluxDB of HA nodig heeft."""
    pad = CACHE / f"{naam}.csv"
    if not pad.exists():
        s = haal()
        if s.empty:
            raise SystemExit(f"Geen gegevens voor {naam}. Zit deze periode in de Mac-kopie?")
        CACHE.mkdir(exist_ok=True)
        s.rename("waarde").rename_axis("tijd").to_csv(pad)
    s = pd.read_csv(pad, index_col="tijd")["waarde"]
    s.index = pd.to_datetime(s.index, utc=True, format="ISO8601")
    return s


def kopie_tot() -> pd.Timestamp:
    """Tot wanneer de Mac-kopie loopt (laatste netmeting). Is de kopie veranderd, dan vervalt de cache; alleen prijzen
    van hele maanden uit Home Assistant blijven staan. Draait InfluxDB niet, dan geldt de cache."""
    merk = CACHE / "kopie.txt"
    vorige = merk.read_text().strip() if merk.exists() else None
    try:
        s = _vraag(f'|> range(start: {BEGIN.isoformat()}) |> filter(fn: (r) => {FILTER_GRID_IMPORT}) |> group() '
                   '|> sort(columns: ["_time"]) |> last()')
    except OSError as e:  # geen verbinding
        s = None
        fout = e
    except Exception as e:
        if "Connection" not in type(e).__name__ and "MaxRetry" not in type(e).__name__:
            raise
        s, fout = None, e
    if s is None:
        if vorige is None:
            raise SystemExit(f"InfluxDB op de Mac draait niet ({type(fout).__name__}). Start hem in de map monitoring: "
                             "docker compose up -d influxdb")
        print("InfluxDB op de Mac draait niet; ik gebruik de eerder opgehaalde gegevens.")
        return pd.Timestamp(vorige)
    if s.empty:
        raise SystemExit("De Mac-kopie bevat geen netmetingen.")
    nu = s.index[-1]
    if vorige != nu.isoformat():
        for f in CACHE.glob("*.csv"):
            if not f.name.startswith("prijs_") or "_tm" in f.name:
                f.unlink()
        CACHE.mkdir(exist_ok=True)
        merk.write_text(nu.isoformat() + "\n")
    return nu


def _signaal(naam: str, filt: str, tot: pd.Timestamp) -> pd.Series:
    """HA-signaal per 5 minuten. HA schrijft alleen bij een wijziging, dus de laatste waarde blijft gelden."""
    return _cache(naam, lambda: _vraag(
        f'{_bereik(BEGIN, tot)} |> filter(fn: (r) => {filt}) '
        '|> aggregateWindow(every: 1m, fn: last, createEmpty: true, timeSrc: "_start") |> fill(usePrevious: true)'
    ).astype(float).resample("5min").mean())


def _zon(van: pd.Timestamp, tot: pd.Timestamp) -> pd.Series:
    raster = pd.date_range(van, tot, freq=STAP, inclusive="left")
    s = _cache(f"zon_{van:%Y%m%d%H}_{tot:%Y%m%d%H}", lambda: _vraag(
        f'{_bereik(van, tot)} |> filter(fn: (r) => {FILTER_SOLAR}) '
        '|> aggregateWindow(every: 5m, fn: mean, createEmpty: false, timeSrc: "_start")'
    ).astype(float).groupby(level=0).mean())
    return s.reindex(raster).ffill(limit=6).fillna(0)


def _prijzen_ha(maand: pd.Period) -> pd.Series:
    """Marktprijzen van een maand via Home Assistant."""
    cfg = load_config()
    ha = HAClient(cfg.ha_url, cfg.ha_token)
    eind = min(maand.end_time.tz_localize(TZ), pd.Timestamp.now(tz=TZ).normalize() + pd.Timedelta(hours=23))
    r = ha.call_service("energyzero", "get_energy_prices", {
        "config_entry": ha.config_entry_id("energyzero"), "incl_vat": True,
        "start": maand.start_time.tz_localize(TZ).isoformat(), "end": eind.isoformat()}, return_response=True)
    sl = parse_energyzero(r)
    return pd.Series([s.price for s in sl], index=pd.DatetimeIndex([s.start for s in sl]).tz_convert("UTC"))


def _prijzen(van: pd.Timestamp, tot: pd.Timestamp) -> pd.Series:
    """Marktprijzen incl. btw per uur: uit InfluxDB, en per maand via HA als daar uren ontbreken."""
    try:
        eigen = _cache("uurprijzen", lambda: _vraag(
            f'|> range(start: {BEGIN.isoformat()}, stop: 2d) |> filter(fn: (r) => {FILTER_PRICE})').astype(float))
    except SystemExit:  # kopie van voor 29-11-2026
        eigen = pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
    delen = []
    lokaal = [t.tz_convert(TZ).tz_localize(None) for t in (van, tot - pd.Timedelta(seconds=1))]
    for maand in pd.period_range(*lokaal, freq="M"):
        a, z = max(van, maand.start_time.tz_localize(TZ)), min(tot, (maand + 1).start_time.tz_localize(TZ))
        nodig = pd.date_range(a.tz_convert("UTC").floor("h"), z.tz_convert("UTC"), freq="h", inclusive="left")
        if nodig.isin(eigen.index).all():
            continue
        # de lopende maand is nog niet compleet: per dag een eigen cachebestand
        nu = pd.Timestamp.now(tz=TZ)
        lopend = maand == nu.tz_localize(None).to_period("M")
        delen.append(_cache(f"prijs_{maand}" + (f"_tm{nu:%d}" if lopend else ""), lambda m=maand: _prijzen_ha(m)))
    s = pd.concat([eigen, *delen])
    s = s[~s.index.duplicated(keep="first")].sort_index()
    return s[(s.index >= van - pd.Timedelta(days=8)) & (s.index < tot + pd.Timedelta(days=2))]


# ---------- perioden ----------

def aansluitingen(status: pd.Series, eind: pd.Timestamp) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """(aangesloten, losgekoppeld) uit de statuswissels van de laadpaal; nog aangesloten = tot 'eind'."""
    uit, sinds = [], None
    for t, s in status.items():
        if s == "disconnected":
            if sinds is not None and t - sinds >= MIN_AANGESLOTEN:
                uit.append((sinds, t))
            sinds = None
        elif s.startswith("connected") and sinds is None:
            sinds = t
    if sinds is not None:
        uit.append((sinds, eind))
    return uit


def echte_wereld(van: pd.Timestamp, tot: pd.Timestamp, laatste: pd.Timestamp, accu: bool = False) -> Wereld:
    """Wat er echt gebeurde in [van, tot). laatste = kopie_tot()."""
    auto = _signaal("auto", FILTER_CAR, laatste).fillna(0).clip(lower=0)
    batt = _signaal("accu", FILTER_BATTERY, laatste).fillna(0)
    net = _signaal("afname", FILTER_GRID_IMPORT, laatste).sub(_signaal("terug", FILTER_GRID_EXPORT, laatste), fill_value=0)
    basis = net.sub(auto.reindex(net.index).fillna(0)).sub(batt.reindex(net.index).fillna(0))
    status = _cache("status", lambda: _vraag(f'{_bereik(BEGIN, laatste)} |> filter(fn: (r) => {FILTER_MODE})'))
    tot = min(tot, laatste)
    beurten, geladen, vol = [], [], []
    for a, b in aansluitingen(status, laatste):
        deel = auto[(auto.index >= a.floor("5min")) & (auto.index < b.ceil("5min"))]
        laadt = deel[deel > 1000]
        beurten.append(Beurt(a, b, kw=float(laadt.quantile(.95) / 1000) if len(laadt) else STANDAARD_KW))
        geladen.append(float(deel.sum() / 12000))
        vol.append(bool((status[(status.index >= a) & (status.index <= b)] == "connected_finished").any()))
    verdeel_ritten(beurten, geladen, vol)
    beurten = [b for b in beurten if b.van >= van and b.tot <= tot]
    raster = pd.date_range(van.tz_convert("UTC"), tot.tz_convert("UTC").floor("5min"), freq=STAP, inclusive="left")
    return Wereld(basis.reindex(raster).ffill(limit=12).fillna(0), _prijzen(van, tot), beurten,
                  batt if accu else None, auto)


def voorjaars_wereld(van: pd.Timestamp, tot: pd.Timestamp, laatste: pd.Timestamp) -> Wereld:
    """Echte zon en prijzen van [van, tot); huisverbruik en aansluitpatroon uit de referentieweken, op kloktijd."""
    rv, rt = pd.Timestamp(REF_VAN, tz=TZ), pd.Timestamp(REF_TOT, tz=TZ)
    ref = echte_wereld(rv - pd.Timedelta(days=1), rt, laatste)
    raster = pd.date_range(rv.tz_convert("UTC"), rt.tz_convert("UTC"), freq=STAP, inclusive="left")
    huis = (ref.basis_w.reindex(raster) + _zon(rv, rt).to_numpy()).clip(lower=0)
    huis.index = huis.index.tz_convert(TZ).tz_localize(None)
    weken = (rt - rv).days

    def wand(t):  # kloktijd zonder zone
        return t.tz_convert(TZ).tz_localize(None)

    # eerste dag op dezelfde weekdag laten vallen
    begin = wand(van) - pd.Timedelta(days=(wand(van).weekday() - rv.weekday()) % 7)
    doel = pd.date_range(van.tz_convert("UTC"), tot.tz_convert("UTC"), freq=STAP, inclusive="left")
    klok = doel.tz_convert(TZ).tz_localize(None)
    verschil = (klok - begin) % pd.Timedelta(days=weken)
    verbruik = huis.reindex(wand(rv) + verschil).to_numpy()
    basis = pd.Series(np.nan_to_num(verbruik), index=doel) - _zon(van, tot).to_numpy()

    beurten = []
    n = 0
    while begin + pd.Timedelta(days=n * weken) < wand(tot):
        schuif = begin + pd.Timedelta(days=n * weken) - wand(rv)
        for b in ref.beurten:
            if b.van < rv:
                continue
            a, z = ((wand(x) + schuif).tz_localize(TZ, ambiguous=True, nonexistent="shift_forward").tz_convert("UTC")
                    for x in (b.van, b.tot))
            if a >= van and z <= tot:
                beurten.append(Beurt(a, z, b.rit_kwh, b.kw))
        n += 1
    return Wereld(basis, _prijzen(van, tot), beurten)
