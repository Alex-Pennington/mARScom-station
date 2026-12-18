#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The input the station's SDR listens on, from its radio table: the sdrInput of the receive-only ale-scan row
(docs/station-controller.md, "The radio table"; tools/gale_rx.py checks the column).

  sdr_input.py [--table PATH]

Prints the letter (RSP2: H, A or B; RSPdx and RSPdxR2: A, B or C; src/sdr_model.h), or nothing when the row
names none or there is no such row or table: then ale-scan and rsp2-record take the model's default (RSP2 H,
RSPdx A), as before the column. Whether the attached model has the letter is the receiver's to say: ale-scan
and rsp2-record refuse a letter it does not have. Exit 2, with the reason, when the table cannot be read or
the column is not one letter of those. scripts/ale_scan_gangleri.sh passes it to ale-scan as --antenna;
tools/eng_direct.py to rsp2-record.
"""
import argparse
import json
import os
import sys

TABLE = os.environ.get("GREYBEARD_RADIO_TABLE") or "/etc/greybeard-ale/radios.json"
SCANNER_DRIVER = "ale-scan"
COLUMN = "sdrInput"
LETTERS = ("H", "A", "B", "C")


class Refused(Exception):
    pass


def sdr_rows(table):
    """The receive-only rows the scanner drives."""
    rows = table.get("radios") if isinstance(table, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("driver") == SCANNER_DRIVER
            and r.get("receive") is True and r.get("transmit") is False]


def sdr_input(path=None):
    """The letter the table names for its SDR, or None (the model's default). Refused when it cannot be read."""
    path = path or TABLE
    try:
        with open(path, encoding="utf-8") as f:
            table = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise Refused(f"the radio table cannot be read ({type(e).__name__})")
    rows = sdr_rows(table)
    if len(rows) > 1:
        raise Refused(f"the radio table has {len(rows)} receive-only {SCANNER_DRIVER} rows, not one")
    v = rows[0].get(COLUMN) if rows else None
    if v is None:
        return None
    if v not in LETTERS:
        raise Refused(f"the radio table's {COLUMN} is not one of {', '.join(LETTERS)}")
    return v


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sdr_input.py", description=__doc__.split("\n")[0])
    ap.add_argument("--table", default=None)
    a = ap.parse_args(argv)
    try:
        v = sdr_input(a.table)
    except Refused as e:
        print(f"sdr_input: {e}", file=sys.stderr)
        return 2
    if v:
        print(v)
    return 0


if __name__ == "__main__":
    sys.exit(main())
