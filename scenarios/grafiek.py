"""Maakt de scenariografiek: één losse HTML-pagina in scenarios/uitvoer/ (niet in git en niet in Grafana)."""
from __future__ import annotations

import html
import json
from pathlib import Path

import numpy as np

from ev_charging.config import TZ

UITVOER = Path(__file__).resolve().parent / "uitvoer" / "scenarios.html"
SJABLOON = Path(__file__).resolve().parent / "grafiek.html"


def _stukken(w: np.ndarray) -> list[list[float]]:
    """Laadvermogen als [eerste stap, stap na de laatste, kW]; gelijke stappen samengevoegd, nullen weggelaten."""
    kw = np.round(w / 1000, 1)
    grens = np.flatnonzero(np.diff(kw)) + 1
    van, tot = np.r_[0, grens], np.r_[grens, len(kw)]
    return [[int(a), int(b), float(kw[a])] for a, b in zip(van, tot) if kw[a] > 0]


def schrijf_grafiek(uitkomsten, w, kop: str, accu_kwh: float, belasting: float) -> Path:
    tijd = w.basis_w.index
    uren = tijd.floor("h").unique()
    lokaal = tijd.tz_convert(TZ)
    dagen = [i for i in range(len(tijd)) if i == 0 or lokaal[i].date() != lokaal[i - 1].date()]
    ijk = next((u for u in uitkomsten if u.naam == "zaptec"), uitkomsten[0])
    gegevens = {
        "start": int(tijd[0].timestamp() * 1000),
        "n": len(tijd),
        "dagen": dagen,
        "prijs": [[int(tijd.searchsorted(u)), None if np.isnan(p) else round(float(p) + belasting, 4)]
                  for u, p in zip(uren, w.prijs.reindex(uren))],
        "beurten": [[int(tijd.searchsorted(b.van)), int(tijd.searchsorted(b.tot))] for b in w.beurten],
        "scenarios": [{
            "naam": u.naam, "uitleg": u.uitleg, "ijk": u.naam in ("zaptec", "ideaal"),
            "kwh": round(u.kwh, 1), "kosten": round(u.totaal, 2), "verschil": round(u.totaal - ijk.totaal, 2),
            "zon": round(u.zon_kwh / u.kwh * 100, 1) if u.kwh else 0,
            "vol": round(max(0.0, 1 - float(np.mean(u.tekorten)) / accu_kwh) * 100, 1),
            "laagste": round(max(0.0, 1 - u.laagste / accu_kwh) * 100), "leeg": bool(u.laagste > accu_kwh),
            "laden": _stukken(u.auto_w),
        } for u in uitkomsten],
    }
    pagina = SJABLOON.read_text(encoding="utf-8")
    pagina = pagina.replace("{{KOP}}", html.escape(kop)).replace("{{BELASTING}}", f"{belasting:.4f}".replace(".", ","))
    pagina = pagina.replace("{{GEGEVENS}}", json.dumps(gegevens, ensure_ascii=False).replace("</", "<\\/"))
    UITVOER.parent.mkdir(exist_ok=True)
    UITVOER.write_text(pagina, encoding="utf-8")
    return UITVOER
