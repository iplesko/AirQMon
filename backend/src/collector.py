#!/usr/bin/env python3
"""Data collector: reads sensor and writes to SQLite periodically."""
import time
import argparse
import signal
import sys
from datetime import datetime

from db import get_conn, init_db, insert_measurement, prune_old_measurements
from paths import DEFAULT_DB_PATH
from sensor import read

running = True
PRUNE_EVERY_SECONDS = 3600


def handle_sig(signum, frame):
    global running
    running = False


def parse_args(argv: list[str] | None = None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', default=str(DEFAULT_DB_PATH))
    parser.add_argument('--interval', type=float, default=10.0, help='seconds between measurements')
    parser.add_argument('--verbose', action='store_true', help='log each collected reading to stdout')
    return parser.parse_args(argv)


def collect_once(
    conn,
    last_prune: int,
    *,
    ts: int | None = None,
    read_sensor=read,
    verbose: bool = False,
) -> tuple[int, bool]:
    if ts is None:
        ts = int(time.time())

    try:
        co2, temp, hum = read_sensor()
    except Exception as exc:
        print('Sensor read error:', exc, file=sys.stderr)
        return last_prune, False

    insert_measurement(conn, ts, co2, temp, hum)

    if ts - last_prune >= PRUNE_EVERY_SECONDS:
        deleted = prune_old_measurements(conn)
        if deleted:
            print(f'Pruned {deleted} rows older than 7 days')
        last_prune = ts

    if verbose:
        print(f'{datetime.fromtimestamp(ts).isoformat()}  co2={co2}ppm  temp={temp}C  hum={hum}%')
    return last_prune, True


def main():
    args = parse_args()

    conn = get_conn(args.db)
    init_db(conn)
    last_prune = 0

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    verbose = getattr(args, 'verbose', False)
    print('Starting collector, writing to', args.db)
    try:
        while running:
            last_prune, collected = collect_once(conn, last_prune, verbose=verbose)
            if not collected:
                time.sleep(args.interval)
                continue

            slept = 0.0
            while running and slept < args.interval:
                time.sleep(0.5)
                slept += 0.5
    finally:
        conn.close()
        print('Collector stopped')

if __name__ == '__main__':
    main()
