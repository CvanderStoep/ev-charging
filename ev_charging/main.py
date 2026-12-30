"""Haalt de uurprijzen van vandaag en (vanaf ~13:00) morgen op en schrijft ze naar InfluxDB.

    uv run python -m ev_charging.main                    # blijft draaien
    uv run python -m ev_charging.main --once --dry-run   # één keer ophalen, niets schrijven

Leest alleen uit Home Assistant en stuurt niets aan.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .config import TZ, load_config
from .ha import HAClient
from .prices import PriceCache

log = logging.getLogger("ev_charging")
AMS = ZoneInfo(TZ)
CHECK_SECONDS = 60  # PriceCache bepaalt zelf wanneer er echt opgehaald wordt


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="één keer ophalen, dan stoppen")
    ap.add_argument("--dry-run", action="store_true", help="niet naar InfluxDB schrijven")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    cfg = load_config()
    writer = None
    if not args.dry_run:
        if not (cfg.influx_url and cfg.influx_token):
            log.error("INFLUX_URL of INFLUX_TOKEN ontbreekt")
            return 1
        from .influx import InfluxWriter
        writer = InfluxWriter(cfg.influx_url, cfg.influx_token, cfg.influx_org, cfg.influx_bucket)
    log.info("start: HA=%s, InfluxDB=%s", cfg.ha_url, cfg.influx_url if writer else "niet schrijven")

    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    prices = PriceCache(HAClient(cfg.ha_url, cfg.ha_token))
    written = 0  # PriceCache.version die al in InfluxDB staat
    ok = False
    while not stop.is_set():
        try:
            slots = prices.get(datetime.now(timezone.utc))
            if prices.version != written:
                if writer:
                    writer.write_prices(slots)
                written, ok = prices.version, True
                log.info("%d uurprijzen %s (t/m %s)", len(slots), "geschreven" if writer else "opgehaald",
                         slots[-1].end.astimezone(AMS).strftime("%d-%m %H:%M") if slots else "-")
        except Exception as e:  # een fout mag de container niet stoppen; de volgende ronde probeert het weer
            log.warning("prijzen verwerken mislukt: %s", e)
        if args.once:
            break
        stop.wait(CHECK_SECONDS)
    if writer:
        writer.close()
    return 0 if ok or not args.once else 1


if __name__ == "__main__":
    sys.exit(main())
