# ev-charging

Eigen laadalgoritme voor de Zaptec Go: **eerst laden op zonne-overschot, de rest in de goedkoopste uren vóór
vertrek**. De container beslist; Home Assistant voert uit.

Status: **fase 3** — draait sinds 2026-11-28 op de Pi (`~/ev-charging`) in droge modus (`DRY_RUN=true`,
`HA_WRITE=true`): er wordt niets naar de laadpaal gestuurd; beslissingen staan in InfluxDB en in
`sensor.ev_charging`. Het slimme laden van Zaptec doet intussen het echte werk (vergelijkingsbasis).

## Uitgangspunten

- Fiat 500e, accu 42 kWh, meldt zijn laadniveau niet → invoer met de hand (huidig % en doel %), anders 15 kWh.
- 1 fase, 6–16 A (1,4–3,7 kW). Gemeten 2,2 of 3,5 kW per sessie; zonder meting rekent hij met 2,2 kW.
- De auto staat overdag meestal thuis → standaard vertrektijd **17:00**.
- Prijzen: `energyzero.get_energy_prices` (uurprijzen, marktprijs incl. btw, t/m morgen 23:00 vanaf ~13:00).
- Het slimme laden in de Zaptec-app moet **uit** zodra dit live stuurt; tijdens de droge modus is het juist de
  vergelijkingsbasis.

## Twee algoritmes naast elkaar

ev-charging rekent elke 5 minuten **twee algoritmes** uit en logt ze allebei; alleen het actieve
(`ACTIVE_ALGO`, standaard `a`) zou de laadpaal sturen als `DRY_RUN=false`.

| | **A: zon + goedkoopste uren** (`controller.py`) | **B: 24-uursvenster** (`window_algo.py`) |
|---|---|---|
| Invoer | modus, vertrektijd, laadniveau nu/doel (helpers in HA) | geen (alleen de modus `uit`/`direct` telt) |
| Idee | zon eerst, dan de goedkoopste uren tot vertrek tot 'nog nodig' op is | vanaf het inpluggen 24 uur; daarin het goedkoopste aaneengesloten blok voor 50 % van de accu (21 kWh, bij 3,5 kW 6 uur); vanaf het begin van dat blok doorladen tot de auto vol is |
| Verschuiven | plan wordt elke 5 min opnieuw gemaakt | het blok mag verschuiven (nieuwe prijzen rond 13:00) tot het begonnen is; daarna doorladen |
| Zon | ja | nee |
| InfluxDB | `ev_charging`, `ev_charging_plan` zonder `algo`-tag | dezelfde measurements met tag `algo=b` (o.a. `would_kw`, `window_start`, `window_avg_price`, `plug_in`, `started`) |

Het inplugmoment van B (overgang naar `connected_*`) overleeft een herstart: bij het opstarten haalt ev-charging het
uit de eigen B-data, of anders uit de `charger_mode`-historie die HA naar InfluxDB exporteert.

## Hoe algoritme A beslist (`ev_charging/controller.py`)

Elke 60 s meten, elke 5 min beslissen:

| Situatie | Stroom |
|---|---|
| modus `uit` | niet sturen (eerst terug naar 16 A als wij hem lager hadden gezet) |
| niet aangesloten | idem; sessie vergeten, `ev_huidig_procent` terug op 0 |
| `connected_finished` | niet sturen (auto vol) |
| modus `direct` | 16 A |
| plan zegt "nu laden" (goedkoop uur, te weinig tijd, geen prijzen) | 16 A |
| zonne-overschot ≥ 6 A (gemiddelde over 5 min) | 6–16 A, met het overschot mee |
| anders | 0 A (wachten) |

- **Overschot** = teruglevering − afname + vermogen auto + laadvermogen thuisbatterij (de auto gaat voor de batterij),
  min 200 W marge zodat de thuisbatterij niet in de auto gaat ontladen.
- **Nog nodig** = `energy_needed_kwh(huidig %, doel %)` − `session_total_charge`. Zon mag door na de behoefte als
  er geen percentage is ingevuld (`SOLAR_BEYOND_NEED`), anders tot het doel-%.
- **Hysterese**: laden ↔ pauze hoogstens 1× per 15 min (behalve bij een andere modus); zon-stroom alleen bijstellen
  bij ≥ 2 A verschil en hoogstens elke 5 min; zon stopt pas na 10 min te weinig overschot.
- **Doorladen tot het volgende laaduur**: laadt hij al en begint het volgende geplande laaduur binnen 15 min, dan
  pauzeert hij niet even (reden `doorladen tot volgend laaduur`). Anders zou hij aan het eind van elk uur uit- en
  door de hysterese pas een kwartier later weer aanschakelen.
- **Sturen**: `number.set_value` op `number.marielle_van_ooi_available_current` (0 = pauze). Bij stoppen in
  live-modus gaat hij terug naar 16 A.

De planner (`planner.py`) is die van fase 1: goedkoopste slots tot vertrek, vangnetten voor te weinig tijd en geen
prijzen, intern in UTC.

## Bediening in HA (helpers, nog te deployen)

`input_select.ev_modus` (uit/slim/direct), `input_datetime.ev_vertrek`, `input_number.ev_huidig_procent`
(0 = niet ingevuld), `input_number.ev_doel_procent`. Zolang ze niet bestaan gelden de standaardwaarden: slim,
17:00, 15 kWh, 80 %. Met `HA_WRITE=true` zet de container `sensor.ev_charging` (status, volgende laaduur, …).

## Logging (InfluxDB)

- `ev_charging` (tag `source: ev-charging`): per beslissing modus, laadstatus, reden, gewenste/gezette stroom,
  overschot, resterende kWh, `dry_run`, en `would_kw`: wat ons algoritme zou laden in kW (0 als er geen auto laadt,
  anders begrensd op het vermogen dat de auto haalt), voor de vergelijking met het gemeten laadvermogen.
- `ev_charging_plan`: gepland vermogen per slot, op het begin van het kwartier (elke beslissing overschrijft het plan).
- `energy_prices` (tag `source: energyzero`): de uurprijzen van vandaag en (vanaf ~13:00) morgen, bij elke nieuwe
  ophaling, ook als de auto niet aangesloten is. Marktprijs incl. btw, excl. energiebelasting. Gebruikt door het
  Grafana-dashboard Thuisbatterij.

## Instellingen (`.env`, niet in git)

| Variabele | Standaard | |
|---|---|---|
| `HA_URL`, `HA_TOKEN` | – | in Docker: `http://homeassistant:8123` |
| `INFLUX_URL`, `INFLUX_TOKEN`, `INFLUX_ORG`, `INFLUX_BUCKET` | – | leeg = geen logging; in Docker `http://influxdb:8086` |
| `DRY_RUN` | `true` | `false` = echt sturen (pas in fase 4) |
| `HA_WRITE` | `false` | status-sensor zetten en percentage terugzetten |
| `DEFAULT_DEPARTURE` | `17:00` | als `ev_vertrek` niet bestaat |
| `DEFAULT_KWH`, `DEFAULT_TARGET_PCT`, `DEFAULT_POWER_KW` | 15, 80, 2.2 | |
| `SOLAR_MARGIN_W`, `SOLAR_BEYOND_NEED` | 200, `true` | |
| `ACTIVE_ALGO` | `a` | welk algoritme stuurt als `DRY_RUN=false`: `a` of `b` |
| `WINDOW_TARGET_PCT`, `WINDOW_HORIZON_H` | 50, 24 | algoritme B: blok voor dit % van de accu, venster in uren |

## Draaien

```bash
uv sync
uv run pytest
uv run python -m ev_charging.main --once     # één beslissing (Mac, droge modus)
uv run python -m ev_charging.main            # doorlopend

docker compose up --build -d                 # container (DRY_RUN=true tenzij .env iets anders zegt)
docker compose logs -f
```

Op de Mac: alleen droge modus, `HA_WRITE=false`, en InfluxDB alleen naar de Mac-kopie (`localhost`).

## Backtest

Vergelijkt per laadsessie *direct laden*, *wat Zaptec deed*, *algoritme A* (alleen de prijsplanner, zonder zon) en
*algoritme B* (met de prijs per kWh) voor
dezelfde kWh, op marktprijs. Een sessie is een reeks laadminuten zonder pauze van `--gap` uur of langer (standaard
6). Draai hem op de **Mac-kopie** van InfluxDB, niet op de Pi.

```bash
uv run python backtest.py --days 60                 # aanname: aangesloten 17:00, vertrek volgende dag 17:00
uv run python backtest.py --plug-in 18 --departure 7 --csv backtest.csv
```

Aansluit- en vertrektijd zijn een aanname (`assumed_window`): laden dat 's avonds of vóór 07:00 begint →
aangesloten om `--plug-in`; laden dat overdag begint → aangesloten op dat moment. Een te ruim venster geeft ons
algoritme een te gunstig beeld. Sinds 2026-11-28 exporteert HA `sensor.marielle_van_ooi_charger_mode`
(field `state`); daarmee kan de backtest later echte aansluittijden gebruiken.

## Simulator

`simulator.py` speelt een periode opnieuw af in stappen van 5 minuten en vergelijkt scenario's (`scenarios.py`) op
kosten zonder salderen, aandeel eigen zon en hoe vol de auto bij vertrek is. A en B draaien daarin met dezelfde code
als de container. Een scenario ziet alleen wat toen bekend was (prijzen van morgen pas vanaf 13:00).

```bash
uv run python simulator.py                                             # echte periode
uv run python simulator.py --voorjaar --van 2026-04-01 --tot 2026-06-01  # echte zon en prijzen, aangenomen ritten
uv run python simulator.py --scenario B --scenario "A:kwh=8,vertrek=17:00" --scenario E_combi:minimum_pct=60
```

Nieuw scenario: een klasse met `stap(moment) -> ampère` in `scenarios.py`, en een regel in `SCENARIOS`. Draait op de
Mac-kopie van InfluxDB; oude prijzen komen via Home Assistant (alleen lezen). Opgehaalde gegevens staan in
`.simcache/` (niet in git); `--vers` haalt ze opnieuw op. Aannames en beperkingen staan bovenin `simulator.py`.
