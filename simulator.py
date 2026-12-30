#!/usr/bin/env python3
"""Simulator: speel een periode opnieuw af en vergelijk laadscenario's (scenarios.py) op kosten, zon en volle accu.

    uv run python simulator.py                                  # de echte periode 28-11 t/m 20-12-2026
    uv run python simulator.py --van 2026-12-06 --tot 2026-12-13
    uv run python simulator.py --voorjaar --van 2026-04-01 --tot 2026-06-01
    uv run python simulator.py --scenario B --scenario "A:kwh=8,vertrek=17:00"

Gewoon:    echte prijzen, zon, huisverbruik en aansluittijden.
Voorjaar:  echte zon en echte prijzen van die periode; huisverbruik, aansluittijden en kilometers zijn AANGENOMEN
           (het patroon van 29-11 t/m 19-12-2026, per week herhaald), want die meten we pas sinds november 2026.

Rekenwijze
- Stappen van 5 minuten. Kosten = energierekening met auto min zonder auto, zonder salderen: afname kost marktprijs +
  energiebelasting, teruglevering brengt de marktprijs min terugleverkosten op.
- De auto is een emmer: elke rit maakt een tekort, laden vult dat aan. Wat een scenario niet laadt, blijft als tekort
  staan tot de volgende keer. Het verbruik per rit volgt uit wat Zaptec laadde tot de auto vol was; zaten daar meer
  ritten tussen, dan wordt het verdeeld naar de duur dat de auto weg was.
- Tekort aan het eind telt mee tegen de eigen gemiddelde kosten per kWh, zodat elk scenario evenveel kWh levert.
- De thuisbatterij telt niet mee (de auto gaat voor), of met --accu gemeten zoals hij werkelijk liep.
- 'ideaal' weet alles vooraf en vult elke keer zo goedkoop mogelijk tot vol: de winst die er hooguit te halen is als
  de auto elke keer vol moet zijn.

Leest de Mac-kopie van InfluxDB en bewaart de gegevens in .simcache/ (niet in git: daar staat in wanneer jullie weg
zijn). Oude prijzen komen via Home Assistant (alleen lezen). Er wordt nergens iets gestuurd of geschreven.
"""
from __future__ import annotations

import argparse
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import backtest as bt
from ev_charging.planner import PriceSlot
from scenarios import SCENARIOS, Moment, maak

TZ = bt.TZ
STAP = pd.Timedelta(minutes=5)
CACHE = Path(__file__).parent / ".simcache"
REF_VAN, REF_TOT = "2026-11-29", "2026-12-20"  # drie hele weken met echte aansluittijden
ACCU_KWH = 42.0
STANDAARD_KW = 3.5
MAX_ZON_W = 6000  # hoger is een meetfout van de logger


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


@dataclass
class Uitkomst:
    naam: str
    uitleg: str
    kwh: float = 0.0
    kosten: float = 0.0
    zon_kwh: float = 0.0
    rest_kwh: float = 0.0
    tekorten: list[float] = field(default_factory=list)  # bij elk vertrek
    laagste: float = 0.0  # grootste tekort bij thuiskomst


# ---------- rekenen ----------

def kosten_eur(net_w: np.ndarray, prijs: np.ndarray) -> np.ndarray:
    """Kosten per stap van een netvermogen (W, + = afname) zonder salderen."""
    kwh = net_w / 1000 * (STAP / pd.Timedelta(hours=1))
    return np.where(kwh > 0, kwh * (prijs + bt.ENERGY_TAX), kwh * (prijs - bt.FEED_IN_COST))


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


def _slots(prijs: pd.Series) -> list[PriceSlot]:
    uur = timedelta(hours=1)
    return [PriceSlot(t.to_pydatetime(), t.to_pydatetime() + uur, float(p)) for t, p in prijs.dropna().items()]


class Prijskennis:
    """Welke prijzen waren op een moment bekend? Vandaag altijd, morgen vanaf 13:00."""

    def __init__(self, prijs: pd.Series):
        self.slots = _slots(prijs)
        self.dag = [s.start.astimezone(bt.at_local(pd.Timestamp("2026-01-01").date(), 0).tzinfo).date() for s in self.slots]
        self._cache: dict = {}

    def op(self, t: pd.Timestamp) -> tuple[list[PriceSlot], list[float]]:
        lokaal = t.tz_convert(TZ)
        sleutel = (lokaal.floor("h"))
        if sleutel not in self._cache:
            vandaag = lokaal.date()
            tm = vandaag + timedelta(days=1) if lokaal.hour >= 13 else vandaag
            nu = t.floor("h").to_pydatetime()
            bekend = [s for s, d in zip(self.slots, self.dag) if d <= tm and s.end > nu]
            week = [s.price for s in self.slots if nu - timedelta(days=7) <= s.start <= nu]
            self._cache = {sleutel: (bekend, week)}
        return self._cache[sleutel]


def ideaal_profiel(tekort: float, kw: float, basis: np.ndarray, prijs: np.ndarray) -> np.ndarray:
    """Goedkoopste verdeling (W per stap) om 'tekort' te laden, met alle prijzen en zon vooraf bekend."""
    uur = STAP / pd.Timedelta(hours=1)
    zon = np.minimum(np.clip(-basis, 0, None) / 1000, kw)
    delen = [(prijs[i] - bt.FEED_IN_COST, i, zon[i] * uur) for i in range(len(basis)) if zon[i] > 0]
    delen += [(prijs[i] + bt.ENERGY_TAX, i, (kw - zon[i]) * uur) for i in range(len(basis)) if kw > zon[i]]
    uit = np.zeros(len(basis))
    for _, i, kan in sorted(delen):
        neem = min(kan, tekort)
        uit[i] += neem / uur * 1000
        tekort -= neem
        if tekort <= 1e-9:
            break
    return uit


def simuleer(w: Wereld, naam: str) -> Uitkomst:
    """naam: een scenario uit scenarios.py (evt. met instellingen), 'zaptec' of 'ideaal'."""
    tijd, basis = w.basis_w.index, w.basis_w.to_numpy()
    prijs = w.prijs.reindex(tijd.floor("h")).to_numpy()
    accu = None if w.accu_w is None else w.accu_w.reindex(tijd).fillna(0).to_numpy()
    uur = STAP / pd.Timedelta(hours=1)
    auto = np.zeros(len(tijd))
    kennis = Prijskennis(w.prijs)
    sc = None if naam in ("zaptec", "ideaal") else maak(naam)
    uitleg = {"zaptec": "wat er echt gebeurde", "ideaal": "alles vooraf geweten: ondergrens bij steeds vol laden"}.get(naam) or sc.uitleg
    uit = Uitkomst(naam, uitleg)
    echt = None if w.zaptec_w is None else w.zaptec_w.reindex(tijd).fillna(0).to_numpy()

    tekort = 0.0
    for b in w.beurten:
        tekort += b.rit_kwh
        uit.laagste = max(uit.laagste, tekort)
        i0, i1 = tijd.searchsorted(b.van.ceil("5min")), tijd.searchsorted(b.tot.floor("5min"))
        if naam == "zaptec":
            # het gemeten deel valt soms net naast de afgeronde grens
            a0, a1 = tijd.searchsorted(b.van.floor("5min")), tijd.searchsorted(b.tot.ceil("5min"))
            auto[a0:a1] = echt[a0:a1]
            tekort = max(0.0, tekort - auto[a0:a1].sum() / 1000 * uur)
        elif naam == "ideaal":
            auto[i0:i1] = ideaal_profiel(tekort, b.kw, basis[i0:i1], prijs[i0:i1])
            tekort = max(0.0, tekort - auto[i0:i1].sum() / 1000 * uur)
        else:
            sc.start()
            geladen = 0.0
            for i in range(i0, i1):
                if tekort <= 1e-6:
                    break
                bekend, week = kennis.op(tijd[i])
                a = sc.stap(Moment(tijd[i].to_pydatetime(), b.van.to_pydatetime(), geladen, b.kw,
                                   -basis[max(i - 1, 0)], bekend, week, tekort if sc.weet_behoefte else None))
                if a < 6:
                    continue
                kwh = min(tekort, min(a * 0.230, b.kw) * uur)
                auto[i] = kwh / uur * 1000
                geladen += kwh
                tekort -= kwh
        uit.tekorten.append(float(tekort))

    net = basis if accu is None else basis + accu
    uit.kwh = float(auto.sum() / 1000 * uur)
    uit.kosten = float((kosten_eur(net + auto, prijs) - kosten_eur(net, prijs)).sum())
    uit.zon_kwh = float(np.minimum(auto, np.clip(-net, 0, None)).sum() / 1000 * uur)
    uit.rest_kwh = float(tekort)
    return uit


# ---------- gegevens ----------

def _cache(naam: str, haal):
    """CSV-cache, zodat een volgende run geen InfluxDB of HA nodig heeft."""
    pad = CACHE / f"{naam}.csv"
    if not pad.exists():
        s = haal()
        if s.empty:
            raise SystemExit(f"Geen gegevens voor {naam}. Draait InfluxDB op de Mac en zit deze periode in de kopie?")
        CACHE.mkdir(exist_ok=True)
        s.rename("waarde").rename_axis("tijd").to_csv(pad)
    s = pd.read_csv(pad, index_col="tijd")["waarde"]
    s.index = pd.to_datetime(s.index, utc=True, format="ISO8601")
    return s


def _influx(haal):
    from influxdb_client import InfluxDBClient
    url = os.getenv("INFLUX_URL", "http://localhost:8086")
    if any(h in url for h in bt.PI_HOSTS):
        raise SystemExit("INFLUX_URL wijst naar de Pi; de simulator draait alleen op de Mac-kopie.")
    with InfluxDBClient(url=url, token=os.getenv("INFLUX_TOKEN", ""), org=os.getenv("INFLUX_ORG", "CVSIM"),
                        timeout=60_000) as c:
        return haal(c, os.getenv("INFLUX_ORG", "CVSIM"), os.getenv("INFLUX_BUCKET", "localdatadb2"))


def _signaal(naam: str, filt: str) -> pd.Series:
    """HA-signaal per 5 min vanaf het begin van de metingen (17-11-2026)."""
    dagen = (pd.Timestamp.now(tz="UTC") - pd.Timestamp("2026-11-17", tz=TZ)).days + 1
    return _cache(naam, lambda: _influx(
        lambda c, org, bucket: bt.query_series(c, org, bucket, filt, "1m", dagen)).resample("5min").mean())


def _zon(van: pd.Timestamp, tot: pd.Timestamp) -> pd.Series:
    def haal(c, org, bucket):
        q = f'''from(bucket: "{bucket}") |> range(start: {van.isoformat()}, stop: {tot.isoformat()})
  |> filter(fn: (r) => r._measurement == "solarpanel" and r._field == "power" and r._value >= 0.0 and r._value < {MAX_ZON_W}.0)
  |> aggregateWindow(every: 5m, fn: mean, createEmpty: false, timeSrc: "_start") |> keep(columns: ["_time", "_value"])'''
        df = c.query_api().query_data_frame(q, org=org)
        df = pd.concat(df) if isinstance(df, list) else df
        s = df.set_index("_time")["_value"].astype(float)
        s.index = pd.to_datetime(s.index, utc=True)
        return s.groupby(level=0).mean()
    raster = pd.date_range(van, tot, freq=STAP, inclusive="left")
    s = _cache(f"zon_{van:%Y%m%d%H}_{tot:%Y%m%d%H}", lambda: _influx(haal))
    return s.reindex(raster).ffill(limit=6).fillna(0)


def _prijzen(van: pd.Timestamp, tot: pd.Timestamp) -> pd.Series:
    """Marktprijzen incl. btw per uur, via de EnergyZero-integratie in Home Assistant (alleen lezen), per maand."""
    from ev_charging.config import load_config
    from ev_charging.ha import HAClient
    from ev_charging.prices import parse_energyzero

    delen = []
    for maand in pd.period_range(van.tz_convert(TZ).tz_localize(None), tot.tz_convert(TZ).tz_localize(None), freq="M"):
        def haal(maand=maand):
            cfg = load_config()
            ha = HAClient(cfg.ha_url, cfg.ha_token)
            eind = min(maand.end_time.tz_localize(TZ), pd.Timestamp.now(tz=TZ).normalize() + pd.Timedelta(hours=23))
            r = ha.call_service("energyzero", "get_energy_prices", {
                "config_entry": ha.config_entry_id("energyzero"), "incl_vat": True,
                "start": maand.start_time.tz_localize(TZ).isoformat(), "end": eind.isoformat()}, return_response=True)
            sl = parse_energyzero(r)
            return pd.Series([s.price for s in sl], index=pd.DatetimeIndex([s.start for s in sl]).tz_convert("UTC"))
        # de lopende maand is nog niet compleet: per dag een eigen cachebestand
        lopend = maand == pd.Timestamp.now(tz=TZ).tz_localize(None).to_period("M")
        delen.append(_cache(f"prijs_{maand}" + (f"_tm{pd.Timestamp.now(tz=TZ):%d}" if lopend else ""), haal))
    s = pd.concat(delen).groupby(level=0).mean().sort_index()
    return s[(s.index >= van - pd.Timedelta(days=8)) & (s.index < tot + pd.Timedelta(days=2))]


def _statussen() -> pd.Series:
    dagen = (pd.Timestamp.now(tz="UTC") - pd.Timestamp("2026-11-17", tz=TZ)).days + 1
    return _cache("status", lambda: _influx(lambda c, org, bucket: bt.query_states(c, org, bucket, dagen)))


def echte_wereld(van: pd.Timestamp, tot: pd.Timestamp, accu: bool = False) -> Wereld:
    auto = _signaal("auto", bt.FILTER_CAR).fillna(0).clip(lower=0)
    batt = _signaal("accu", bt.FILTER_BATTERY).fillna(0)
    net = _signaal("afname", bt.FILTER_GRID_IMPORT).sub(_signaal("terug", bt.FILTER_GRID_EXPORT), fill_value=0)
    basis = net.sub(auto.reindex(net.index).fillna(0)).sub(batt.reindex(net.index).fillna(0))
    status = _statussen()
    # de signalen zijn doorgetrokken tot nu; de echte metingen stoppen bij de laatste verandering van de netmeting
    laatste = net.index[net.diff().fillna(0) != 0][-1]
    if tot > laatste + pd.Timedelta(hours=1):
        print(f"Let op: de Mac-kopie loopt tot {laatste.tz_convert(TZ):%d-%m-%Y %H:%M}; de periode stopt daar.")
        tot = laatste
    beurten, geladen, vol = [], [], []
    for a, b in bt.plug_windows(status, end=laatste):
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


def voorjaars_wereld(van: pd.Timestamp, tot: pd.Timestamp) -> Wereld:
    """Echte zon en prijzen van [van, tot); huisverbruik en aansluitpatroon uit de referentieweken, op kloktijd."""
    rv, rt = pd.Timestamp(REF_VAN, tz=TZ), pd.Timestamp(REF_TOT, tz=TZ)
    ref = echte_wereld(rv - pd.Timedelta(days=1), rt)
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


# ---------- uitvoer ----------

def tabel(uitkomsten: list[Uitkomst], w: Wereld) -> str:
    ijk = next((u for u in uitkomsten if u.naam == "zaptec"), uitkomsten[0])

    def totaal(u):
        return u.kosten * (1 + u.rest_kwh / u.kwh) if u.kwh else float("nan")

    r = [f"{'scenario':24}{'kWh':>7}{'kosten':>9}{'verschil':>10}{'€/kWh':>8}{'zon':>6}{'tekort bij vertrek':>21}{'laagste':>9}",
         f"{'':24}{'':>7}{'':>9}{'':>10}{'':>8}{'':>6}{'gem':>12}{'max kWh':>9}{'accu':>9}"]
    for u in uitkomsten:
        laag = max(0.0, 1 - u.laagste / ACCU_KWH)
        r.append(f"{u.naam:24}{u.kwh:7.1f}{totaal(u):9.2f}{totaal(u) - totaal(ijk):+10.2f}"
                 f"{u.kosten / u.kwh if u.kwh else 0:8.3f}{u.zon_kwh / u.kwh if u.kwh else 0:6.0%}"
                 f"{np.mean(u.tekorten):12.1f}{max(u.tekorten):9.1f}{laag:8.0%}{'!' if u.laagste > ACCU_KWH else ' '}")
    r += ["", f"kosten = zonder salderen, voor dezelfde kWh (resttekort tegen eigen €/kWh); verschil = t.o.v. {ijk.naam}",
          "tekort bij vertrek = kWh onder vol; laagste accu = schatting bij thuiskomst (! = kan niet, accu zou leeg zijn)", ""]
    r += [f"  {u.naam:22} {u.uitleg}" for u in uitkomsten]
    return "\n".join(r)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--van", help="eerste dag (JJJJ-MM-DD)")
    ap.add_argument("--tot", help="dag na de laatste dag")
    ap.add_argument("--voorjaar", action="store_true", help="zon en prijzen van --van/--tot, aansluitpatroon van december")
    ap.add_argument("--scenario", action="append", help=f"herhaalbaar; {', '.join(SCENARIOS)} (standaard allemaal)")
    ap.add_argument("--accu", choices=("negeren", "gemeten"), default="negeren", help="thuisbatterij (niet bij --voorjaar)")
    ap.add_argument("--vers", action="store_true", help="cache weggooien en opnieuw ophalen")
    args = ap.parse_args(argv)
    namen = args.scenario or list(SCENARIOS)
    try:
        for n in namen:
            maak(n)
    except ValueError as e:
        ap.error(str(e))
    if args.voorjaar and args.accu == "gemeten":
        ap.error("--accu gemeten kan niet samen met --voorjaar")
    if args.vers and CACHE.exists():
        for f in CACHE.glob("*.csv"):
            f.unlink()
    van = pd.Timestamp(args.van or ("2026-04-01" if args.voorjaar else "2026-11-28"), tz=TZ)
    tot = pd.Timestamp(args.tot or ("2026-06-01" if args.voorjaar else "2026-12-21"), tz=TZ)
    if tot <= van:
        ap.error("--tot moet na --van liggen")

    w = voorjaars_wereld(van, tot) if args.voorjaar else echte_wereld(van, tot, args.accu == "gemeten")
    if not w.beurten:
        print("Geen aansluitingen in deze periode.")
        return 1
    alles = ([] if args.voorjaar else ["zaptec"]) + namen + ["ideaal"]
    with ProcessPoolExecutor(max_workers=min(4, len(alles))) as pool:
        uit = list(pool.map(simuleer, [w] * len(alles), alles))
    eind = w.basis_w.index[-1].tz_convert(TZ)
    print(f"{van:%d-%m-%Y} t/m {eind:%d-%m-%Y}: {len(w.beurten)} keer aangesloten, {sum(b.rit_kwh for b in w.beurten):.0f} kWh verreden"
          + (" (zon en prijzen echt, aansluitpatroon AANGENOMEN)" if args.voorjaar else "") + "\n")
    print(tabel(uit, w))
    return 0


if __name__ == "__main__":
    sys.exit(main())
