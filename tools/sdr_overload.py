#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""sdr_overload: the station's SDR overload check, read only. Counts the scanner's ADC overloads over a period.

  sdr_overload.py [--period-s 300] [--max 0] [--status FILE] [--radio-table PATH]

The count is the scanner's own: ale-scan's front end reports overloads_total (the SDR source's ADC overload
count since ale-scan started, src/ale_scan.cpp, its STATUS line) to the engine, which writes it in its status
file's front_end block (engine_status.json, the file tools/ale_health.py reads). The check reads that file at the
start and the end of the period and counts the difference.

Whether an SDR is fitted is the radio table's word, as gale-rx reads it: a row with driver ale-scan
(scan_driver.SCAN_DRIVER). With none, the check does not apply and passes as "n/a".

One line out, and the exit code: 0 "PASS ..." with the count, 1 "FAIL <reason>". It fails when the count is over
MAX_OVERLOADS (or --max), when the front end restarted during the period (its counters went back), and when the
status file is missing or its front end has not reported for STALE_S. It asks nothing and prints no frequency.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PERIOD_S = 300  # ale-health's own cadence: the ale-health timer runs every 5 min
# Any overload in the period fails, as ale-health counts any overload since its last check a problem
# (tools/ale_health.py: d_ovl > 0).
MAX_OVERLOADS = 0
STALE_S = 60  # ale-health's: a front end silent this long is a problem
DEFAULT_STATUS = "~/greybeard-ale/local/engine_status.json"  # ale_health.py's --dir default, its status file
from scan_driver import SCAN_DRIVER  # noqa: E402  the radio table's driver name for the scanner


class Fail(Exception):
    pass


def sdr_rows(table_path):
    """The names of the radio table's SDR rows (driver ale-scan), read as gale-rx reads the table."""
    import gale_rx
    try:
        radios = gale_rx.load_radio_table(table_path, gale_rx.table_owner_uid())
    except gale_rx.Refused as e:
        raise Fail(f"the radio table is refused: {e}")
    return sorted(n for n, r in radios.items() if r["driver"] == SCAN_DRIVER)


def front_end(path, now):
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except OSError:
        raise Fail("the engine's status file cannot be read (is ale-engine running with --status?)")
    except ValueError:
        raise Fail("the engine's status file is not JSON")
    fe = st.get("front_end") if isinstance(st, dict) else None
    if not isinstance(fe, dict) or not all(isinstance(fe.get(k), (int, float)) and not isinstance(fe.get(k), bool)
                                           for k in ("t", "overloads_total", "visits")):
        raise Fail("the engine's status file has no front-end report (overloads_total, visits, t)")
    if now - fe["t"] > STALE_S:
        raise Fail(f"the scanner's front end has not reported for {now - fe['t']:.0f} s")
    return fe


def count(path, period_s, sleep=time.sleep, clock=time.time):
    a = front_end(path, clock())
    sleep(period_s)
    b = front_end(path, clock())
    if b["overloads_total"] < a["overloads_total"] or b["visits"] < a["visits"]:
        raise Fail("the scanner restarted during the period (its counters went back): run the check again")
    return int(b["overloads_total"] - a["overloads_total"]), int(b["visits"] - a["visits"])


def run(a, sleep=time.sleep, clock=time.time):
    if a.radio_table is None:
        import radio_identify
        a.radio_table = radio_identify.station_conf()["radio-table"]
    sdrs = sdr_rows(a.radio_table)
    if not sdrs:
        return "PASS n/a: the radio table names no SDR (no ale-scan row)"
    n, visits = count(os.path.expanduser(a.status), a.period_s, sleep, clock)
    words = f"{n} ADC overload(s) in {a.period_s:g} s over {visits} visit(s) ({', '.join(sdrs)})"
    if n > a.max:
        raise Fail(f"{words}: more than {a.max}")
    return f"PASS {words}"


def main(argv=None, sleep=time.sleep, clock=time.time):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--period-s", type=float, default=PERIOD_S)
    ap.add_argument("--max", type=int, default=MAX_OVERLOADS, help="overloads allowed in the period")
    ap.add_argument("--status", default=DEFAULT_STATUS, help="the engine's status file")
    ap.add_argument("--radio-table", help="the radio table (default: gale-rx's radio-table)")
    a = ap.parse_args(argv)
    if a.period_s <= 0 or a.max < 0:
        print("FAIL --period-s must be over 0 and --max 0 or more")
        return 1
    try:
        print(run(a, sleep, clock))
        return 0
    except Fail as e:
        print(f"FAIL {e}")
        return 1
    except Exception as e:  # noqa: BLE001  one line, exit 1
        print(f"FAIL {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
