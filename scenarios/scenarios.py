"""Hier definieer je de scenario's: per stap van 5 minuten beslissen hoeveel ampère de auto krijgt (0 of 6-16).

Een scenario ziet alleen wat op dat moment bekend was (Moment). Nieuw scenario: maak een klasse met start() en
stap(), en zet hem in SCENARIOS. Wat de auto nog nodig heeft is in het echt onbekend (de auto meldt geen
laadniveau); alleen scenario's met weet_behoefte = True krijgen dat te zien, alsof je het percentage invult.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from ev_charging.prices import PriceSlot

from .algoritmes.a_zon_goedkoop import Inputs, State, decide
from .algoritmes.b_venster import BState, choose_window, decide_b
from .algoritmes.instellingen import Config
from .algoritmes.vertrek import next_departure, parse_clock


@dataclass(frozen=True)
class Moment:
    now: datetime  # UTC
    plug_in: datetime
    geladen_kwh: float  # sinds het aansluiten
    vermogen_kw: float  # wat de auto maximaal haalt
    zon_over_w: float  # zonne-overschot zonder auto en thuisbatterij, gemeten in de vorige 5 minuten (negatief = tekort)
    prijzen: list[PriceSlot]  # bekend op dit moment: t/m vandaag, vanaf 13:00 ook morgen
    prijzen_week: list[float]  # marktprijzen van de afgelopen 7 dagen
    tekort_kwh: float | None  # wat er nog bij moet tot vol; None = onbekend


class Scenario:
    uitleg = ""
    weet_behoefte = False

    def start(self) -> None:
        """Auto wordt aangesloten."""

    def stap(self, m: Moment) -> int:
        raise NotImplementedError


class Direct(Scenario):
    uitleg = "meteen laden tot vol"

    def stap(self, m):
        return 16


class A(Scenario):
    """Algoritme A (algoritmes/a_zon_goedkoop.py)."""
    uitleg = "zon + goedkoopste uren, rekent op 15 kWh"

    def __init__(self, kwh: float = 15.0, vertrek: str = "08:00", weet: bool = False, vol_genoeg_pct: float = 100.0):
        self.kwh, self.vertrek, self.weet_behoefte = float(kwh), parse_clock(vertrek, "08:00"), bool(weet)
        self.speling = (1 - float(vol_genoeg_pct) / 100) * Config().capacity_kwh  # zoveel mag er bij vertrek ontbreken
        self.cfg = Config()

    def start(self):
        self.st = State()

    def stap(self, m):
        if self.weet_behoefte:
            nodig = m.geladen_kwh + max(0.0, m.tekort_kwh - self.speling)
        else:
            nodig = self.kwh * (1 + self.cfg.margin)
        inp = Inputs(now=m.now, mode="slim", charger_mode="connected_requesting", session_kwh=m.geladen_kwh,
                     needed_kwh=nodig, target_known=False, departure=next_departure(m.now, self.vertrek),
                     charge_power_kw=m.vermogen_kw, avg_available_w=m.zon_over_w,
                     voltage_v=self.cfg.nominal_voltage_v, prices=m.prijzen)
        dec, self.st = decide(inp, self.st, self.cfg)
        return dec.current_a or 0


class AWeet(A):
    uitleg = "A, maar je vult het accupercentage steeds in"

    def __init__(self, vertrek: str = "08:00"):
        super().__init__(vertrek=vertrek, weet=True)


class ZonWint(A):
    uitleg = "'s nachts alleen tot 60 % vol, de rest met zon (percentage invullen)"

    def __init__(self, minimum_pct: float = 60.0, vertrek: str = "08:00"):
        super().__init__(vertrek=vertrek, weet=True, vol_genoeg_pct=minimum_pct)


class B(Scenario):
    """Algoritme B (algoritmes/b_venster.py)."""
    uitleg = "goedkoopste blok van 24 uur, dan doorladen tot vol (geen invoer)"

    def __init__(self, blok_pct: float = 50.0):
        self.cfg = replace(Config(), window_target_pct=float(blok_pct))

    def start(self):
        self.st = None

    def stap(self, m):
        if self.st is None:
            self.st = BState(plug_in=m.plug_in)
        inp = Inputs(now=m.now, mode="slim", charger_mode="connected_requesting", session_kwh=m.geladen_kwh,
                     needed_kwh=0.0, target_known=False, departure=m.now + timedelta(days=1),
                     charge_power_kw=m.vermogen_kw, avg_available_w=None, voltage_v=230.0, prices=m.prijzen)
        dec, self.st = decide_b(inp, self.st, self.cfg)
        return dec.current_a or 0


class ZaptecEco(Scenario):
    """Nabootsing van Eco Mode in de Zaptec-app: kWh-doel / maximale laadsnelheid, naar boven afgerond, is het aantal
    uren; het goedkoopste aaneengesloten blok voor de vertrektijd. Is de auto dan niet vol, dan laadt hij door."""

    def __init__(self, vertrek: str = "08:00", kwh: float = 15.0, ampere: float = 16.0):
        self.vertrek = parse_clock(vertrek, "08:00")
        self.uren = max(1, math.ceil(float(kwh) / (float(ampere) * 0.230)))
        self.ampere = int(float(ampere))
        self.uitleg = f"Zaptec Eco Mode nagebootst: goedkoopste {self.uren} uur voor {vertrek}, dan doorladen tot vol"

    def start(self):
        self.begonnen = False

    def stap(self, m):
        if not self.begonnen:
            venster = (next_departure(m.plug_in, self.vertrek) - m.plug_in) / timedelta(hours=1)
            blok = choose_window(m.plug_in, m.now, m.prijzen, self.uren, venster)
            self.begonnen = blok.start <= m.now
        return self.ampere if self.begonnen else 0


class ZaptecEco15(ZaptecEco):
    def __init__(self, vertrek: str = "15:00", kwh: float = 15.0, ampere: float = 16.0):
        super().__init__(vertrek, kwh, ampere)


class ZaptecEco17(ZaptecEco):
    def __init__(self, vertrek: str = "17:00", kwh: float = 15.0, ampere: float = 16.0):
        super().__init__(vertrek, kwh, ampere)


class Prijsgrens(Scenario):
    uitleg = "laden zolang de prijs bij de laagste 30 % van de afgelopen week hoort, plus zon (geen invoer)"

    def __init__(self, laagste_pct: float = 30.0, zon: bool = True):
        self.deel, self.zon = float(laagste_pct) / 100, bool(int(zon))

    def stap(self, m):
        prijs = next((p.price for p in m.prijzen if p.start <= m.now < p.end), None)
        if prijs is not None and m.prijzen_week:
            week = sorted(m.prijzen_week)
            if prijs <= week[min(len(week) - 1, int(self.deel * len(week)))]:
                return 16
        zon_a = (m.zon_over_w - 200) / 230
        return min(16, int(zon_a)) if self.zon and zon_a >= 6 else 0


class Combi(Scenario):
    """Bodem zoals C, daarboven de prijsgrens en zon van D."""
    uitleg = "bij vertrek minstens 75 % vol, daarboven alleen goedkope uren (laagste 20 %) en zon (percentage invullen)"
    weet_behoefte = True

    def __init__(self, minimum_pct: float = 75.0, laagste_pct: float = 20.0, vertrek: str = "08:00"):
        self.bodem, self.goedkoop = ZonWint(minimum_pct, vertrek), Prijsgrens(laagste_pct)

    def start(self):
        self.bodem.start()

    def stap(self, m):
        return max(self.bodem.stap(m), self.goedkoop.stap(m))


SCENARIOS: dict[str, type[Scenario]] = {
    "direct": Direct, "Z_08": ZaptecEco, "Z_15": ZaptecEco15, "Z_17": ZaptecEco17, "A": A, "A_weet": AWeet,
    "B": B, "C_zon": ZonWint, "D_prijs": Prijsgrens, "E_combi": Combi,
}


def maak(tekst: str) -> Scenario:
    """'A' of met instellingen: 'A:kwh=8,vertrek=17:00'."""
    naam, _, opties = tekst.partition(":")
    if naam not in SCENARIOS:
        raise ValueError(f"onbekend scenario {naam!r}; kies uit {', '.join(SCENARIOS)}")
    kw = dict(o.split("=", 1) for o in opties.split(",") if o)
    try:
        return SCENARIOS[naam](**kw)
    except TypeError as e:
        raise ValueError(f"onbekende instelling in {tekst!r}: {e}") from None
