import numpy as np
import pandas as pd
import pytest

import backtest as bt
import simulator as sim
from scenarios import SCENARIOS, Scenario, maak

VAN = pd.Timestamp("2026-12-01 12:00", tz=bt.TZ).tz_convert("UTC")


def wereld(basis=500.0, beurten=None, dagen=2, prijs=None):
    raster = pd.date_range(VAN, periods=dagen * 288, freq="5min")
    uren = pd.date_range(VAN - pd.Timedelta(days=8), VAN + pd.Timedelta(days=dagen + 2), freq="h")
    p = prijs or (lambda t: 0.05 if 2 <= t.tz_convert(bt.TZ).hour < 6 else 0.30)
    return sim.Wereld(pd.Series(basis, index=raster) if np.isscalar(basis) else pd.Series(basis, index=raster),
                      pd.Series([p(t) for t in uren], index=uren),
                      beurten or [sim.Beurt(VAN + pd.Timedelta(hours=6), VAN + pd.Timedelta(hours=24), 7.0, 3.5)])


def test_direct_kost_precies_de_avondprijs():
    u = sim.simuleer(wereld(), "direct")
    assert u.kwh == pytest.approx(7.0)
    assert u.kosten == pytest.approx(7.0 * (0.30 + bt.ENERGY_TAX))
    assert u.rest_kwh == pytest.approx(0, abs=1e-5)


@pytest.mark.parametrize("naam", ["A:kwh=6.4", "A_weet", "D_prijs:laagste_pct=10", "ideaal"])
def test_slimme_scenarios_pakken_de_goedkope_nacht(naam):
    u = sim.simuleer(wereld(), naam)
    assert u.kwh == pytest.approx(7.0, abs=1e-3)
    assert u.kosten == pytest.approx(7.0 * (0.05 + bt.ENERGY_TAX), abs=0.12)


def test_zon_kost_alleen_de_gemiste_teruglevering():
    u = sim.simuleer(wereld(basis=-5000.0), "direct")
    assert u.zon_kwh == pytest.approx(7.0)
    assert u.kosten == pytest.approx(7.0 * (0.30 - bt.FEED_IN_COST))


def test_ideaal_is_nooit_duurder_dan_direct_bij_wisselende_zon():
    rng = np.random.default_rng(1)
    w = wereld(basis=rng.uniform(-3000, 2000, 576), prijs=lambda t: 0.2 + 0.1 * np.sin(t.hour))
    assert sim.simuleer(w, "ideaal").kosten <= sim.simuleer(w, "direct").kosten + 1e-9


def test_tekort_gaat_mee_naar_de_volgende_keer():
    kort = sim.Beurt(VAN, VAN + pd.Timedelta(hours=1), 7.0, 3.5)
    lang = sim.Beurt(VAN + pd.Timedelta(hours=10), VAN + pd.Timedelta(hours=20), 1.0, 3.5)
    u = sim.simuleer(wereld(beurten=[kort, lang]), "direct")
    assert u.tekorten == pytest.approx([3.5, 0.0], abs=1e-5)
    assert u.laagste == pytest.approx(7.0)
    assert u.kwh == pytest.approx(8.0)


def test_prijzen_van_morgen_pas_vanaf_13_uur():
    k = sim.Prijskennis(wereld().prijs)
    morgen = pd.Timestamp("2026-12-02", tz=bt.TZ).date()

    def dagen(uur):
        s, _ = k.op(pd.Timestamp(f"2026-12-01 {uur}", tz=bt.TZ).tz_convert("UTC"))
        return {x.start.astimezone(VAN.tz_convert(bt.TZ).tzinfo).date() for x in s}
    assert morgen not in dagen("12:55")
    assert morgen in dagen("13:00")


def test_scenario_ziet_het_tekort_alleen_als_het_mag(monkeypatch):
    gezien = []

    class Spion(Scenario):
        def stap(self, m):
            gezien.append((m.tekort_kwh, max(p.start for p in m.prijzen)))
            return 0
    monkeypatch.setitem(SCENARIOS, "spion", Spion)
    sim.simuleer(wereld(), "spion")
    assert gezien and all(t is None for t, _ in gezien)


def test_verdeel_ritten_behoudt_de_energie():
    b = [sim.Beurt(VAN + pd.Timedelta(hours=h), VAN + pd.Timedelta(hours=h + 2)) for h in (0, 12, 15, 30)]
    sim.verdeel_ritten(b, [4.0, 0.0, 9.0, 5.0], [True, False, True, True])
    assert [x.rit_kwh for x in b[:1]] == [4.0]
    assert b[1].rit_kwh + b[2].rit_kwh == pytest.approx(9.0)
    assert b[1].rit_kwh > b[2].rit_kwh  # langer weg = meer verbruikt
    assert b[3].rit_kwh == pytest.approx(5.0)


def test_maak_met_instellingen_en_fouten():
    assert maak("A:kwh=8,vertrek=17:00").kwh == 8.0
    for fout in ("bestaatniet", "B:onzin=1"):
        with pytest.raises(ValueError):
            maak(fout)


def test_combi_laadt_de_bodem_ook_zonder_goedkoop_uur():
    b = [sim.Beurt(VAN + pd.Timedelta(hours=6), VAN + pd.Timedelta(hours=20), 20.0, 3.5)]
    # oplopende prijs: geen enkel uur hoort bij de laagste 20 % van de week ervoor
    w = wereld(beurten=b, prijs=lambda t: 0.2 + (t - VAN) / pd.Timedelta(days=100))
    u = sim.simuleer(w, "E_combi")
    assert u.tekorten[0] == pytest.approx(0.25 * 42, abs=0.4)
