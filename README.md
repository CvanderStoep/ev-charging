# ev-charging

Eigen laadalgoritme voor de Zaptec Go: laad in de goedkoopste uren tussen nu en het vertrek. De container
beslist; Home Assistant voert uit (fase 2 en later).

Status: **fase 1** — planner, tests en backtest. Nog geen container, geen koppeling met HA, niets op de Pi.
Lokale git-repo zonder remote.

## Uitgangspunten

- Fiat 500e, accu 42 kWh, meldt zijn laadniveau niet → invoer met de hand (huidig % en doel %), anders 15 kWh.
- 1 fase, 16 A (max ~3,7 kW). Gemeten tot nu toe max ~2,2 kW; de planner rekent met het gemeten vermogen.
- Prijzen: `energyzero.get_energy_prices` (uurprijzen, marktprijs incl. btw, t/m morgen 23:00 vanaf ~13:00).

## Algoritme (v1, `ev_charging/planner.py`)

`make_plan(ChargeRequest, [PriceSlot]) -> Plan`, een pure functie:

1. Niets nodig → niet laden (`klaar`). Na het vertrektijdstip → laden (`na vertrek`).
2. Deel nu → vertrek op in prijsslots. Van het lopende uur telt alleen de resterende tijd.
3. Past de energie zelfs niet als je alles laadt → alles laden, vanaf nu (`te weinig tijd`).
4. Anders: goedkoopste slots tot de energie gedekt is; bij gelijke prijs het vroegste (`goedkoop uur` / `wachten`).
5. Slots zonder prijs tellen als de duurste bekende prijs (alleen gekozen als het moet); geen enkele prijs →
   meteen laden (`geen prijzen`). Elke paar minuten opnieuw plannen zet dit recht zodra de prijzen er zijn.

Intern wordt in UTC gerekend, zodat nachten van 23 en 25 uur (zomer-/wintertijd) kloppen.

`ev_charging/energy.py`: `energy_needed_kwh(huidig_pct, doel_pct)` → kWh uit het net, incl. 10 % marge.

## Ontwikkelen

```bash
uv sync
uv run pytest
```

## Backtest

Vergelijkt per laadsessie *direct laden*, *wat Zaptec deed* en *ons plan* voor dezelfde kWh, op marktprijs.
Een sessie is een reeks laadminuten zonder pauze van `--gap` uur of langer (standaard 6); pauzes waarin Zaptec op
een goedkoper uur wacht horen er dus bij, en een sessie mag over middag of middernacht lopen.
Draai hem op de **Mac-kopie** van InfluxDB (zie `monitoring/restore-influx-on-mac.command`), niet op de Pi.

`.env` (niet in git):

```
INFLUX_URL=http://localhost:8086
INFLUX_TOKEN=...
INFLUX_ORG=CVSIM
INFLUX_BUCKET=localdatadb2
```

```bash
uv run python backtest.py --days 60                 # standaard venster 17:00-07:00
uv run python backtest.py --plug-in 18 --departure 8 --csv backtest.csv
```

Beperking: aansluit- en vertrektijd staan niet in InfluxDB; het venster is een aanname (`assumed_window`):
laden dat 's avonds of 's nachts begint → aangesloten om `--plug-in` (17:00); laden dat overdag begint → aangesloten
op dat moment; vertrek om `--departure` (07:00) of later als het laden langer doorliep. Een te ruim venster geeft
ons algoritme een te gunstig beeld. Exporteer later `sensor.marielle_van_ooi_charger_mode` vanuit HA voor
echte sessies.
