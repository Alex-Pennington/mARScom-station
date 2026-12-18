#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_cat: a two-way CAT line helper for ale-scan --source cat-audio (issue #172, route (b)).

  python3 -I tools/radio_cat.py serve --data-file radios/pcr2500.json --port /dev/serial/by-id/...

ROUTE (b) TEST PATH, A DEPARTURE FROM THE STATION'S DESIGN. docs/cat-hamlib.md says only the station controller
writes CAT. On this route ale-scan becomes a second CAT writer: it tunes a receive-only radio (the IC-PCR2500)
through this helper while it decodes the radio's audio. Alex chose to test both routes of #172 ("we will test
both", 2026-12-07); this helper exists for that test, on a receive-only row only, and does not change the rule
for any other radio or station. docs/cat-hamlib.md, "Route (b) test path", says the same.

The radio is driven only by tools/radio_drivers.py (open_driver on the data file): the family's guard and allow-list
apply to every frame, and the PCR family stays one copy, in Python. The data file is parsed as a receive-only row's
(transmit=False). Nothing here keys; no family has a keying command in its allow-list.

On start: the data file is parsed and the port opened; a set-only radio is identified (radio_drivers IcomPCR.identify:
G300 from either auto update state, H101, G300, G0? and J4100, the squelch opened). Then one line on stdout:

  ready set-only cat_p95_ms=N after_set_ms=M     the data file's measured CAT p95 and settle (settle_s.cat, after_set)
  ready set-only not-measured after_set_ms=M     settle_s.cat is null: the walk has not measured the radio yet
  ready read-back after_set_ms=M                 a family that reads back (tune() sets and reads back)
  fail WHY                                       and exit 2: nothing more is read

Then one request a line on stdin, one answer a line on stdout, in order:

  set HZ    a set-only radio: one set (radio_drivers set(hz, "DIG"), confirmed by the radio's G000):
                ok set-only cat_ms=N
            any other: tune(hz, "DIG") and the read back compared:   ok read-back cat_ms=N
            cat_ms is the set alone: the K0 write to G000 (what the walk's measure step times), or the tune and its
            read back. Nothing else is sent in a visit's budget: no squelch or signal read.
            Failure:   fail WHY   (and the helper goes on: the next request is answered)
  quit      the port closed, exit 0. End of stdin does the same.

The settle (settle_s.after_set) is not slept here: ale-scan discards the audio of it. WHY never carries a frequency,
the port or the data file's path. Exit: 0 after quit or end of stdin; 2 refused at start.
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import radio_drivers  # noqa: E402

EXIT_OK, EXIT_REFUSED = 0, 2


def say(out, line):
    out.write(line + "\n")
    out.flush()


def ms(s):
    return int(round(s * 1000))


def private(text, port, data_file):
    for v, name in ((port, "the CAT port"), (data_file, "the data file")):
        if v:
            text = text.replace(v, name)
    return text


def open_radio(data_file, port, opener=None):
    """(driver, spec, ready line). Refused or CatError when the file, the port or the identify fails."""
    try:
        with open(data_file, "rb") as f:
            spec = radio_drivers.parse_radio_file(f.read(), os.path.basename(data_file), transmit=False)
    except OSError as e:
        raise radio_drivers.Refused(f"the data file cannot be read ({e.strerror})")
    drv = (opener or (lambda s, p: radio_drivers.open_driver(s, p)))(spec, port)
    try:
        drv.after_set_s = 0  # ale-scan discards the settle's audio; nothing sleeps here
        settle = spec["settle_s"]
        after = f"after_set_ms={ms(settle['after_set'])}"
        if radio_drivers.is_set_only(spec):
            drv.identify()
            cat = settle.get("cat")
            ready = f"ready set-only {'not-measured' if cat is None else f'cat_p95_ms={ms(cat)}'} {after}"
        else:
            ready = f"ready read-back {after}"
    except Exception:
        drv.close()
        raise
    return drv, spec, ready


def answer(drv, spec, hz):
    """The answer line to one set request."""
    if radio_drivers.is_set_only(spec):
        return f"ok set-only cat_ms={ms(drv.set(hz, 'DIG'))}"
    t0 = time.monotonic()
    got = drv.tune(hz, "DIG")
    took = time.monotonic() - t0
    if got != (hz, "DIG"):
        raise radio_drivers.CatError("the dial read back differs" if got[0] != hz else f"the mode read back {got[1]}")
    return f"ok read-back cat_ms={ms(took)}"


def serve(data_file, port, stdin=None, out=None, opener=None):
    stdin, out = stdin or sys.stdin, out or sys.stdout
    try:
        drv, spec, ready = open_radio(data_file, port, opener)
    except (radio_drivers.Refused, radio_drivers.CatError) as e:
        say(out, "fail " + private(str(e), port, data_file))
        return EXIT_REFUSED
    except ImportError:
        say(out, "fail pyserial is not installed (python3 -c 'import serial' fails)")
        return EXIT_REFUSED
    try:
        say(out, ready)
        for line in stdin:
            words = line.split()
            if words == ["quit"]:
                break
            if len(words) != 2 or words[0] != "set" or not words[1].isdigit() or len(words[1]) > 9:
                say(out, "fail the request is set HZ or quit")
                continue
            try:
                say(out, answer(drv, spec, int(words[1])))
            except (radio_drivers.Refused, radio_drivers.CatError) as e:
                say(out, "fail " + private(str(e), port, data_file))
    finally:
        drv.close()
    return EXIT_OK


def main(argv=None, stdin=None, out=None):
    ap = argparse.ArgumentParser(prog="radio_cat.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--data-file", required=True)
    s.add_argument("--port", required=True)
    try:
        a = ap.parse_args(argv)
    except SystemExit as x:
        return EXIT_OK if x.code == 0 else EXIT_REFUSED
    return serve(a.data_file, a.port, stdin, out)


if __name__ == "__main__":
    sys.exit(main())
