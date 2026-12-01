"""Hoofdlus: elke SAMPLE_SECONDS meten, elke DECIDE_SECONDS beslissen.

    uv run python -m ev_charging.main            # leest .env; DRY_RUN staat standaard aan
    uv run python -m ev_charging.main --once     # één meting + beslissing, dan stoppen
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import config as C
from .controller import CONNECTED, Decision, Inputs, State, decide
from .energy import energy_needed_kwh
from .ha import HAClient, HAError, as_float, as_str
from .prices import PriceCache
from .schedule import next_departure, parse_clock
from .solar import PowerSample, SampleWindow
from .window_algo import BState, decide_b

log = logging.getLogger("ev_charging")
C_AMS = ZoneInfo(C.TZ)


@dataclass
class Session:
    """Wat we per laadsessie bijhouden (wordt gewist bij loskoppelen)."""
    max_power_kw: float = 0.0


def read_inputs(states: dict, cfg: C.Config, now: datetime, window: SampleWindow, session: Session, prices) -> Inputs:
    current_pct = as_float(states[C.CURRENT_PCT])
    current_pct = current_pct if current_pct else None  # 0 = niet ingevuld
    target_pct = as_float(states[C.TARGET_PCT], cfg.default_target_pct)
    needed = energy_needed_kwh(current_pct, target_pct, cfg.capacity_kwh, cfg.margin, cfg.default_kwh)
    departure = next_departure(now, parse_clock(as_str(states[C.DEPARTURE]), cfg.default_departure))
    voltage = as_float(states[C.VOLTAGE], cfg.nominal_voltage_v) or cfg.nominal_voltage_v
    return Inputs(
        now=now,
        mode=as_str(states[C.MODE], cfg.default_mode),
        charger_mode=as_str(states[C.CHARGER_MODE]),
        session_kwh=as_float(states[C.SESSION_KWH], 0.0) or 0.0,
        needed_kwh=needed,
        target_known=current_pct is not None,
        departure=departure,
        charge_power_kw=session.max_power_kw or cfg.default_power_kw,
        avg_available_w=window.average_available_w(now, cfg.solar_avg_minutes),
        voltage_v=voltage,
        prices=prices,
    )


def sample(states: dict, now: datetime, cfg: C.Config) -> PowerSample:
    return PowerSample(
        t=now,
        grid_import_w=as_float(states[C.GRID_IMPORT], 0.0) or 0.0,
        grid_export_w=as_float(states[C.GRID_EXPORT], 0.0) or 0.0,
        car_w=as_float(states[C.CAR_POWER], 0.0) or 0.0,
        battery_w=as_float(states[C.BATTERY_POWER], 0.0) or 0.0,
        voltage_v=as_float(states[C.VOLTAGE], cfg.nominal_voltage_v) or cfg.nominal_voltage_v,
    )


def describe(inp: Inputs, dec: Decision) -> str:
    nxt = ""
    if dec.plan is not None:
        upcoming = [s for s in dec.plan.slots if s.charge]
        if upcoming:
            nxt = f" | volgende laaduur {upcoming[0].start.astimezone(C_AMS):%d-%m %H:%M}"
    a = "-" if dec.current_a is None else f"{dec.current_a} A"
    sol = "" if dec.solar_a is None else f" | zon {dec.solar_a:.1f} A"
    return (f"{inp.mode}/{inp.charger_mode}: {a} ({dec.reason}) | nog {dec.remaining_kwh:.1f} kWh "
            f"| vertrek {inp.departure:%d-%m %H:%M}{sol}{nxt}")


def describe_b(dec, st: BState) -> str:
    a = "-" if dec.current_a is None else f"{dec.current_a} A"
    w = ""
    if dec.window is not None:
        price = "" if dec.window.avg_price is None else f", gem. € {dec.window.avg_price:.3f}"
        w = (f" | venster {dec.window.start.astimezone(C_AMS):%d-%m %H:%M}–"
             f"{dec.window.end.astimezone(C_AMS):%H:%M}{price}")
    ing = "" if st.plug_in is None else f" | ingeplugd {st.plug_in.astimezone(C_AMS):%d-%m %H:%M}"
    return f"[B] {a} ({dec.reason}){w}{ing}"


class Runner:
    def __init__(self, cfg: C.Config, ha: HAClient, writer=None):
        self.cfg, self.ha, self.writer = cfg, ha, writer
        self.prices = PriceCache(ha)
        self.window = SampleWindow()
        self.state = State()
        self.session = Session()
        self.prev_charger_mode: str | None = None
        self.last_decision: float | None = None
        self.prices_written = 0  # PriceCache.version die al naar InfluxDB is geschreven
        self.b_state = BState()
        self._restore_b()

    def _restore_b(self) -> None:
        """Inplugmoment en 'begonnen' van algoritme B terughalen na een herstart van de container."""
        if self.writer is None or not hasattr(self.writer, "read_b_state"):
            return
        try:
            restored = self.writer.read_b_state()
        except Exception as e:
            log.warning("herstel algoritme B mislukt: %s", e)
            return
        if restored:
            plug_in, started = restored
            self.b_state = BState(plug_in=plug_in, started=started)
            log.info("algoritme B hersteld: ingeplugd %s, begonnen %s",
                     plug_in.astimezone(C_AMS).strftime("%d-%m %H:%M") if plug_in else "-", started)

    def tick(self, now: datetime, force_decide: bool = False) -> Decision | None:
        states = self.ha.get_states(C.SAMPLE_ENTITIES)
        s = sample(states, now, self.cfg)
        self.window.add(s)
        charger_mode = as_str(states[C.CHARGER_MODE])

        if charger_mode == "connected_charging" and s.car_w > 500 and not self.state.solar_active:
            self.session.max_power_kw = max(self.session.max_power_kw, s.car_w / 1000)
        plugged = CONNECTED + ("connected_finished",)
        if self.prev_charger_mode is not None and self.prev_charger_mode not in plugged and charger_mode in plugged:
            log.info("auto ingeplugd: venster van algoritme B begint")
            self.b_state = BState(plug_in=now, current_a=self.b_state.current_a)
        if self.prev_charger_mode in plugged and charger_mode == "disconnected":
            log.info("auto losgekoppeld")
            self.session = Session()
            if self.cfg.ha_write:
                self._reset_current_pct()
        self.prev_charger_mode = charger_mode

        due = self.last_decision is None or time.monotonic() - self.last_decision >= self.cfg.decide_seconds
        if not (due or force_decide):
            return None
        self.last_decision = time.monotonic()

        inp = read_inputs(states, self.cfg, now, self.window, self.session, self.prices.get(now))
        self._write_prices()
        dec, self.state = decide(inp, self.state, self.cfg)
        dec_b, self.b_state = decide_b(inp, self.b_state, self.cfg)
        dry = "[DRY RUN] " if self.cfg.dry_run else ""
        log.info(dry + describe(inp, dec))
        log.info(dry + describe_b(dec_b, self.b_state))

        # alleen het actieve algoritme stuurt (ACTIVE_ALGO); het andere wordt alleen gelogd
        active = dec_b if self.cfg.active_algo == "b" else dec
        if active.send:
            if self.cfg.dry_run:
                log.info("[DRY RUN] zou %s op %s A zetten (algoritme %s)", C.AVAILABLE_CURRENT, active.current_a,
                         self.cfg.active_algo.upper())
            else:
                self.ha.call_service("number", "set_value", {"entity_id": C.AVAILABLE_CURRENT, "value": active.current_a})
                log.info("%s op %s A gezet (algoritme %s)", C.AVAILABLE_CURRENT, active.current_a,
                         self.cfg.active_algo.upper())
        if self.writer is not None:
            try:
                self.writer.write(inp, dec, self.cfg.dry_run)
                if hasattr(self.writer, "write_b"):
                    self.writer.write_b(inp, dec_b, self.b_state, self.cfg.dry_run)
            except Exception as e:  # logging mag het sturen nooit blokkeren
                log.warning("schrijven naar InfluxDB mislukt: %s", e)
        if self.cfg.ha_write:
            self._publish(inp, dec, dec_b)
        return dec

    def _write_prices(self) -> None:
        """Nieuw opgehaalde uurprijzen naar InfluxDB (measurement energy_prices), los van de laadsessie."""
        if self.writer is None or self.prices.version == self.prices_written:
            return
        try:
            self.writer.write_prices(self.prices.slots)
            self.prices_written = self.prices.version
            log.info("%d uurprijzen naar InfluxDB geschreven (t/m %s)", len(self.prices.slots),
                     self.prices.slots[-1].end.astimezone(C_AMS).strftime("%d-%m %H:%M") if self.prices.slots else "-")
        except Exception as e:  # logging mag het sturen nooit blokkeren
            log.warning("prijzen naar InfluxDB mislukt: %s", e)

    def _publish(self, inp: Inputs, dec: Decision, dec_b=None) -> None:
        upcoming = [s for s in (dec.plan.slots if dec.plan else ()) if s.charge]
        try:
            self.ha.set_state(C.STATUS_SENSOR, dec.reason, {
                "friendly_name": "Laadalgoritme",
                "icon": "mdi:ev-station",
                "modus": inp.mode,
                "laadstatus": inp.charger_mode,
                "stroom_a": dec.current_a,
                "resterend_kwh": round(dec.remaining_kwh, 2),
                "vertrek": inp.departure.isoformat(),
                "volgende_laaduur": upcoming[0].start.isoformat() if upcoming else None,
                "zon_a": None if dec.solar_a is None else round(dec.solar_a, 1),
                "droge_modus": self.cfg.dry_run,
                "actief_algoritme": self.cfg.active_algo.upper(),
                "b_reden": dec_b.reason if dec_b else None,
                "b_venster_start": dec_b.window.start.isoformat() if dec_b and dec_b.window else None,
                "b_ingeplugd": self.b_state.plug_in.isoformat() if self.b_state.plug_in else None,
                "bijgewerkt": inp.now.isoformat(),
            })
        except HAError as e:
            log.warning("status naar HA mislukt: %s", e)

    def _reset_current_pct(self) -> None:
        try:
            self.ha.call_service("input_number", "set_value", {"entity_id": C.CURRENT_PCT, "value": 0})
        except HAError as e:
            log.warning("ev_huidig_procent terugzetten mislukt: %s", e)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="één meting en beslissing, dan stoppen")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    cfg = C.load_config()
    ha = HAClient(cfg.ha_url, cfg.ha_token)
    writer = None
    if cfg.influx_url and cfg.influx_token:
        from .influx import InfluxWriter
        writer = InfluxWriter(cfg.influx_url, cfg.influx_token, cfg.influx_org, cfg.influx_bucket)
    log.info("start: HA=%s, InfluxDB=%s, DRY_RUN=%s, HA_WRITE=%s, ACTIVE_ALGO=%s",
             cfg.ha_url, cfg.influx_url or "uit", cfg.dry_run, cfg.ha_write, cfg.active_algo.upper())
    runner = Runner(cfg, ha, writer)

    stop = False

    def on_signal(signum, _frame):
        nonlocal stop
        log.info("signaal %s: stoppen", signum)
        stop = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    while True:
        try:
            runner.tick(datetime.now(timezone.utc), force_decide=args.once)
        except HAError as e:
            log.warning("HA niet bereikbaar: %s", e)
        if args.once or stop:
            break
        for _ in range(cfg.sample_seconds):
            if stop:
                break
            time.sleep(1)
        if stop:
            break

    # Bij stoppen in live-modus: paal terug op volle stroom, zodat de auto gewoon laadt zonder ons
    active_current = runner.b_state.current_a if cfg.active_algo == "b" else runner.state.current_a
    if not cfg.dry_run and active_current not in (None, cfg.max_current_a):
        try:
            ha.call_service("number", "set_value", {"entity_id": C.AVAILABLE_CURRENT, "value": cfg.max_current_a})
            log.info("bij stoppen: %s terug op %s A", C.AVAILABLE_CURRENT, cfg.max_current_a)
        except HAError as e:
            log.error("terugzetten bij stoppen mislukt: %s", e)
    if writer is not None:
        writer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
