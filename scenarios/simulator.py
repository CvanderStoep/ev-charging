"""Speel een periode opnieuw af en vergelijk laadscenario's (scenarios.py) op kosten, zon en hoe vol de auto is.

    uv run python -m scenarios.simulator                                  # alles wat er aan echte gegevens is
    uv run python -m scenarios.simulator --van 2026-12-06 --tot 2026-12-13
    uv run python -m scenarios.simulator --voorjaar --van 2026-04-01 --tot 2026-06-01
    uv run python -m scenarios.simulator --jaar                           # tabel: kosten per maand, 12 hele maanden
    uv run python -m scenarios.simulator --scenario B --scenario "A:kwh=8,vertrek=17:00"

Toont een tabel en opent de grafiek (scenarios/uitvoer/scenarios.html). Er wordt nergens iets gestuurd.

Gewoon:    echte prijzen, zon, huisverbruik en aansluittijden.
Voorjaar:  echte zon en echte prijzen van die periode; huisverbruik, aansluittijden en kilometers zijn AANGENOMEN
           (het patroon van 29-11 t/m 19-12-2026, per week herhaald), want die meten we pas sinds november 2026.
Jaar:      rekent als voorjaar, over de laatste 12 hele maanden; toont alleen een tabel (standaard Zaptec met vertrek
           08:00, 15:00 en 17:00) en laat de grafiek ongemoeid.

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
"""
from __future__ import annotations

import argparse
import os
import sys
import webbrowser
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from ev_charging.config import TZ
from ev_charging.prices import PriceSlot

from .gegevens import CACHE, STAP, Wereld, echte_wereld, kopie_tot, voorjaars_wereld
from .grafiek import schrijf_grafiek
from .scenarios import SCENARIOS, Moment, maak

ENERGY_TAX = float(os.getenv("ENERGY_TAX_EUR_KWH", "0.1065"))  # EUR/kWh incl. btw, tarief 2027
FEED_IN_COST = float(os.getenv("FEED_IN_COST_EUR_KWH", "0.0"))  # EUR/kWh terugleverkosten
ACCU_KWH = 42.0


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
    leeg: int = 0  # zo vaak zou de accu bij thuiskomst leeg zijn geweest
    auto_w: np.ndarray | None = None  # laadvermogen per stap
    kosten_stap: np.ndarray | None = None  # EUR per stap

    @property
    def totaal(self) -> float:
        """Kosten voor dezelfde kWh als de andere scenario's: resttekort tegen de eigen gemiddelde prijs."""
        return self.kosten * (1 + self.rest_kwh / self.kwh) if self.kwh else float("nan")


# ---------- rekenen ----------

def kosten_eur(net_w: np.ndarray, prijs: np.ndarray) -> np.ndarray:
    """Kosten per stap van een netvermogen (W, + = afname) zonder salderen."""
    kwh = net_w / 1000 * (STAP / pd.Timedelta(hours=1))
    return np.where(kwh > 0, kwh * (prijs + ENERGY_TAX), kwh * (prijs - FEED_IN_COST))


def _slots(prijs: pd.Series) -> list[PriceSlot]:
    uur = timedelta(hours=1)
    return [PriceSlot(t.to_pydatetime(), t.to_pydatetime() + uur, float(p)) for t, p in prijs.dropna().items()]


class Prijskennis:
    """Welke prijzen waren op een moment bekend? Vandaag altijd, morgen vanaf 13:00."""

    def __init__(self, prijs: pd.Series):
        self.slots = _slots(prijs)
        self.dag = [s.start.astimezone(ZoneInfo(TZ)).date() for s in self.slots]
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
    delen = [(prijs[i] - FEED_IN_COST, i, zon[i] * uur) for i in range(len(basis)) if zon[i] > 0]
    delen += [(prijs[i] + ENERGY_TAX, i, (kw - zon[i]) * uur) for i in range(len(basis)) if kw > zon[i]]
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
        uit.leeg += tekort > ACCU_KWH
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
    uit.kosten_stap = kosten_eur(net + auto, prijs) - kosten_eur(net, prijs)
    uit.kosten = float(uit.kosten_stap.sum())
    uit.zon_kwh = float(np.minimum(auto, np.clip(-net, 0, None)).sum() / 1000 * uur)
    uit.rest_kwh = float(tekort)
    uit.auto_w = auto
    return uit


# ---------- uitvoer ----------

def tabel(uitkomsten: list[Uitkomst]) -> str:
    ijk = next((u for u in uitkomsten if u.naam == "zaptec"), uitkomsten[0])

    r = [f"{'scenario':24}{'kWh':>7}{'kosten':>9}{'verschil':>10}{'€/kWh':>8}{'zon':>6}{'tekort bij vertrek':>21}{'laagste':>9}",
         f"{'':24}{'':>7}{'':>9}{'':>10}{'':>8}{'':>6}{'gem':>12}{'max kWh':>9}{'accu':>9}"]
    for u in uitkomsten:
        laag = max(0.0, 1 - u.laagste / ACCU_KWH)
        r.append(f"{u.naam:24}{u.kwh:7.1f}{u.totaal:9.2f}{u.totaal - ijk.totaal:+10.2f}"
                 f"{u.kosten / u.kwh if u.kwh else 0:8.3f}{u.zon_kwh / u.kwh if u.kwh else 0:6.0%}"
                 f"{np.mean(u.tekorten):12.1f}{max(u.tekorten):9.1f}{laag:8.0%}{'!' if u.laagste > ACCU_KWH else ' '}")
    r += ["", f"kosten = zonder salderen, voor dezelfde kWh (resttekort tegen eigen €/kWh); verschil = t.o.v. {ijk.naam}",
          "tekort bij vertrek = kWh onder vol; laagste accu = schatting bij thuiskomst (! = kan niet, accu zou leeg zijn)", ""]
    r += [f"  {u.naam:22} {u.uitleg}" for u in uitkomsten]
    return "\n".join(r)


MAANDEN = ("jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec")


def maandtabel(uitkomsten: list[Uitkomst], tijd: pd.DatetimeIndex) -> str:
    """Kosten per maand (rijen) en per scenario (kolommen); * = goedkoopste van die maand."""
    maand = tijd.tz_convert(TZ).tz_localize(None).to_period("M")
    k = pd.DataFrame({u.naam: pd.Series(u.kosten_stap, index=tijd).groupby(maand).sum() for u in uitkomsten})
    breed = max(12, *(len(n) + 3 for n in k.columns))

    def rij(kop, waarden):
        laagst = min(waarden)
        return f"{kop:12}" + "".join(f"{f'{x:.2f}' + ('*' if x == laagst else ' '):>{breed}}" for x in waarden)

    r = [f"{'maand':12}" + "".join(f"{n + ' ':>{breed}}" for n in k.columns)]
    r += [rij(f"{MAANDEN[m.month - 1]} {m.year}", list(w)) for m, w in zip(k.index, k.to_numpy())]
    r += ["-" * len(r[0]), rij("totaal", list(k.sum()))]
    r += [f"{'accu leeg':12}" + "".join(f"{f'{u.leeg}x ':>{breed}}" for u in uitkomsten), "",
          "kosten in euro, zonder salderen, incl. energiebelasting; * = goedkoopste",
          "accu leeg = zo vaak zou de accu bij thuiskomst leeg zijn geweest (die kosten zijn dus niet zomaar haalbaar)"]
    r += [f"let op: {u.naam} laadde aan het eind nog {u.rest_kwh:.0f} kWh te weinig" for u in uitkomsten if u.rest_kwh > 1]
    return "\n".join(r + [""] + [f"  {u.naam:22} {u.uitleg}" for u in uitkomsten])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--van", help="eerste dag (JJJJ-MM-DD)")
    ap.add_argument("--tot", help="dag na de laatste dag")
    ap.add_argument("--voorjaar", action="store_true", help="zon en prijzen van --van/--tot, aansluitpatroon van december")
    ap.add_argument("--jaar", action="store_true", help="tabel met de kosten per maand (standaard de laatste 12 hele maanden)")
    ap.add_argument("--scenario", action="append", help=f"herhaalbaar; {', '.join(SCENARIOS)} (standaard allemaal, bij --jaar Z_08, Z_15 en Z_17)")
    ap.add_argument("--accu", choices=("negeren", "gemeten"), default="negeren", help="thuisbatterij (niet bij --voorjaar of --jaar)")
    ap.add_argument("--vers", action="store_true", help="alles opnieuw ophalen (gaat vanzelf als de Mac-kopie nieuwer is)")
    ap.add_argument("--niet-openen", action="store_true", help="de grafiek wel maken, maar niet openen")
    args = ap.parse_args(argv)
    aangenomen = args.voorjaar or args.jaar  # ritten en huisverbruik van december
    namen = args.scenario or (["Z_08", "Z_15", "Z_17"] if args.jaar else list(SCENARIOS))
    try:
        for n in namen:
            maak(n)
    except ValueError as e:
        ap.error(str(e))
    if aangenomen and args.accu == "gemeten":
        ap.error("--accu gemeten kan niet samen met --voorjaar of --jaar")
    if args.vers and CACHE.exists():
        for f in (*CACHE.glob("*.csv"), *CACHE.glob("kopie.txt")):
            f.unlink()

    laatste = kopie_tot()
    print(f"De Mac-kopie loopt tot {laatste.tz_convert(TZ):%d-%m-%Y %H:%M}.")
    if args.jaar:
        maand1 = laatste.tz_convert(TZ).tz_localize(None).to_period("M").start_time  # begin van de lopende maand
        std_van, std_tot = maand1 - pd.DateOffset(years=1), maand1
    elif args.voorjaar:
        std_van, std_tot = "2026-04-01", "2026-06-01"
    else:
        std_van, std_tot = "2026-11-28", None
    van = pd.Timestamp(args.van or std_van, tz=TZ)
    tot = pd.Timestamp(args.tot or std_tot, tz=TZ) if args.tot or std_tot is not None else laatste
    if tot <= van:
        ap.error("--tot moet na --van liggen")
    if tot > laatste:
        print("Let op: de gevraagde periode loopt verder dan de kopie en stopt daar. Voor nieuwere gegevens: backup van "
              "de Pi maken en op de Mac terugzetten (scripts in de map monitoring).")
        tot = laatste
        if tot <= van:
            return 1

    w = voorjaars_wereld(van, tot, laatste) if aangenomen else echte_wereld(van, tot, laatste, args.accu == "gemeten")
    if not w.beurten:
        print("Geen aansluitingen in deze periode.")
        return 1
    alles = namen if args.jaar else ([] if args.voorjaar else ["zaptec"]) + namen + ["ideaal"]
    with ProcessPoolExecutor(max_workers=min(4, len(alles))) as pool:
        uit = list(pool.map(simuleer, [w] * len(alles), alles))
    eind = w.basis_w.index[-1].tz_convert(TZ)
    kop = (f"{van:%d-%m-%Y} t/m {eind:%d-%m-%Y}: {len(w.beurten)} keer aangesloten, "
           f"{sum(b.rit_kwh for b in w.beurten):.0f} kWh verreden"
           + (" (zon en prijzen echt, aansluitpatroon AANGENOMEN)" if aangenomen else ""))
    if args.jaar:
        print(f"\n{kop}\n\n{maandtabel(uit, w.basis_w.index)}")
        return 0
    print(f"\n{kop}\n\n{tabel(uit)}")
    pad = schrijf_grafiek(uit, w, kop, ACCU_KWH, ENERGY_TAX)
    print(f"\nGrafiek: {pad}")
    if not args.niet_openen:
        webbrowser.open(pad.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
