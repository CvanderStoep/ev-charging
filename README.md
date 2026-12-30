# ev-charging

Twee losse delen voor het laden van de auto (Fiat 500e, Zaptec Go):

| Map | Wat | Waar |
|---|---|---|
| `ev_charging/` | haalt de uurprijzen op en schrijft ze naar InfluxDB | container op de Pi, altijd aan |
| `scenarios/` | rekent laadscenario's door op echte gegevens en maakt een grafiek | Mac, alleen als je het start |

Er wordt niets naar de laadpaal gestuurd; het slimme laden van Zaptec doet het echte werk. De eerdere versie die de
laadpaal kon aansturen (droge modus, 28-11 t/m 12-2026), de backtest en de tests staan in de git-geschiedenis: commit
`cf1aff8`.

## Uurprijzen (`ev_charging/`)

Schrijft measurement `energy_prices` (tag `source: energyzero`, field `price`): marktprijs incl. btw, excl.
energiebelasting, voor vandaag en vanaf ongeveer 13:00 ook morgen. Bron: `energyzero.get_energy_prices` in Home
Assistant. Gebruikt door Grafana en door de scenario's.

`.env` (niet in git): `HA_URL`, `HA_TOKEN`, `INFLUX_URL`, `INFLUX_TOKEN`, `INFLUX_ORG`, `INFLUX_BUCKET`. In Docker zet
de compose-file `HA_URL` en `INFLUX_URL` op de containernamen.

```bash
uv run python -m ev_charging.main --once --dry-run   # één keer ophalen, niets schrijven
docker compose up --build -d                         # container
docker compose logs -f
```

## Scenario's (`scenarios/`)

```bash
(cd ../monitoring && docker compose up -d influxdb)   # de Mac-kopie van InfluxDB
uv sync
uv run python -m scenarios.simulator                  # alle scenario's, opent de grafiek
uv run python -m scenarios.simulator --van 2026-12-06 --tot 2026-12-13
uv run python -m scenarios.simulator --scenario B --scenario "A:kwh=8,vertrek=17:00"
uv run python -m scenarios.simulator --voorjaar --van 2026-04-01 --tot 2026-06-01   # echte zon, aangenomen ritten
uv run python -m scenarios.simulator --jaar           # tabel met de kosten per maand
```

| Bestand | |
|---|---|
| `scenarios.py` | **hier definieer je scenario's**: een klasse met `stap(moment) -> ampère`, en een regel in `SCENARIOS` |
| `simulator.py` | rekent ze door in stappen van 5 minuten; rekenwijze en aannames staan bovenin |
| `grafiek.py`, `grafiek.html` | maken `uitvoer/scenarios.html` |
| `gegevens.py` | leest de Mac-kopie van InfluxDB (weigert de Pi) |
| `algoritmes/` | algoritme A (zon, dan goedkoopste uren) en B (24-uursvenster) |

- `--jaar` toont een tabel met de kosten per maand over de laatste 12 hele maanden, standaard voor `Z_08`, `Z_15` en
  `Z_17`. Zon en prijzen zijn echt; de ritten en het huisverbruik zijn het patroon van december.
- `Z_08`, `Z_15` en `Z_17` bootsen Eco Mode van Zaptec na (15 kWh, 16 A, vertrek 08:00, 15:00 of 17:00); `zaptec` is wat er echt
  gebeurde. Andere instelling: `--scenario "Z_08:kwh=20,vertrek=07:00"`.
- **Nieuwere gegevens**: maak een backup van de Pi en zet hem terug op de Mac (scripts in `monitoring/`). De simulator
  meldt tot wanneer de kopie loopt en haalt alles vanzelf opnieuw op als die vernieuwd is.
- Echte aansluittijden zijn er sinds 28-11-2026. De auto meldt zijn laadniveau niet; het verbruik per rit is geschat uit
  wat er geladen werd tot hij vol was.
- `.simcache/` en `scenarios/uitvoer/` staan niet in git: daaraan is te zien wanneer de auto weg is.
