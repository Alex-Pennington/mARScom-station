#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The test services AMARS, AFMARS and ARS: one template, three sets of values (Alex, 2026-12-07: "All services are
templates with different values; tests needing several services use AMARS, AFMARS, ARS").

  python3 -I tests/make_test_services.py                  writes tests/fixtures/test-services/
  python3 -I tests/make_test_services.py --check          exit 1 when a written file differs from what it makes
  python3 -I tests/make_test_services.py --core DIR       also writes each table into DIR (the core's
                                                          src/appliance-core/tests/fixtures/test-services)

The template is the one every shipped table follows: the loader's own format, tools/services.py SCHEMA
(docs/services.md, "The table format"). A table is made by walking SCHEMA column by column and taking each value
from the service's VALUES; a required column with no value, or a value for no column, stops the build. So no table
is a copy of another, and a column the format gains is missing from all three at once. Each table is then read back
through the loader's own parse.

A service is the five files of docs/services.md ("A third service is five files"), less the two the stand sets
through the core (book and call): its table, its channel table of record and its scan plan, laid out as the repo
is (plans/services, plans/channels, plans/<service>/plan). Every value is made up: the dials are on no plan, every
label and address starts with Q, which is never issued, and no station value is here.

Which service is which is a value, not a rule: AFMARS is the one with ALE and the automatic modes, because the stand
runs its round trip in the service gale-rx parks on with every service on, the first by name
(tools/gale_rx.py table_park), and that is afmars.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import services  # noqa: E402  (the loader: its SCHEMA is the template, its parse the check)

OUT = os.path.join(HERE, "fixtures", "test-services")
# The scan plan's receiver lines, the same for every service (tools/merge_plan.py refuses plans that differ in them).
PLAN_HEAD = ("rate 8000000", "bw_khz 7000", "dwell 1.125", "scan_rate 2")
PASSBAND_HZ = 3000


def data_dirs(name):
    """Each service's data in its own folders (docs/services.md, "Data")."""
    return {"word_log": f"<terminal>/{name}/words", "captures": f"<terminal>/{name}/captures",
            "spool": f"<terminal>/{name}/spool", "store": f"<terminal>/{name}", "fallback": f"{name}/fallback"}


# Each service's values. channels: (label, dial_hz, automatic control allowed there); calling: the channel the radio
# rests on and calls on (receive.park_channel). Everything else is the table's columns, by group.
VALUES = {
    "afmars": {
        "channels": (("QAF1", 6_123_000, True), ("QAF2", 9_234_000, True), ("QAF3", 11_345_000, True)),
        "calling": "QAF2",
        "table": {
            "display_name": "AFMARS", "worked": True, "transmit": True,
            "radio": {
                "bands_hz": [[6_100_000, 6_200_000], [9_200_000, 9_300_000], [11_300_000, 11_400_000]],
                "data_segments_hz": [[6_110_000, 6_150_000], [9_220_000, 9_260_000], [11_330_000, 11_370_000]],
                "auto_segments_hz": [[6_120_000, 6_130_000], [9_230_000, 9_240_000], [11_340_000, 11_350_000]],
                "default_mode": "DIG", "passband_hz": PASSBAND_HZ, "waveforms": ["110a", "ale"],
                "payload_modes": ["600S", "75S", "75L", "1200S"],
                "voice_modes": ["codec2-700c", "melpe-600", "melpe-1200", "melpe-2400"],
            },
            "keying": {
                "step0_bench": True, "station_id": None, "identity_file": "afmars/own_address.txt",
                "call_pattern": "^QQ[0-9][A-Z]{3}[0-9]$", "listen_only_without_call": True,
            },
            "priority": {"radio": 10, "operator": 60, "automatic": 20},
            "messages": {
                "encryption": False, "module": "mars", "key_source": None, "acks": "none",
                "automatic_modes": ["ale", "routing", "machine", "auto_qsl"],
                "reference_old_s": 259200, "names_private": False,
            },
            "receive": {"schedule_source": None, "overflow_engine": False, "trim": "auto_only"},
        },
    },
    "amars": {
        "channels": (("QAM1", 4_210_000, False), ("QAM2", 5_320_000, False)),
        "calling": "QAM1",
        "table": {
            "display_name": "AMARS", "worked": True, "transmit": True,
            "radio": {
                "bands_hz": [[4_200_000, 4_220_000], [5_310_000, 5_330_000]],
                "data_segments_hz": None, "auto_segments_hz": [],
                "default_mode": "DIG", "passband_hz": PASSBAND_HZ, "waveforms": ["110a"],
            },
            "keying": {
                "station_id": None, "identity_file": "amars/own_address.txt",
                "call_pattern": "^QQM[A-Z]{2}[0-9]$", "listen_only_without_call": False,
            },
            "priority": {"radio": 20, "operator": 65, "automatic": 25},
            "messages": {
                "encryption": False, "module": "mars", "key_source": None, "acks": "none", "automatic_modes": [],
                "reference_old_s": 172800, "names_private": True,
            },
            "receive": {"schedule_source": None, "overflow_engine": True, "trim": None},
        },
    },
    "ars": {
        "channels": (("QRS1", 7_430_000, False), ("QRS2", 8_540_000, False)),
        "calling": "QRS2",
        "table": {
            "display_name": "ARS", "worked": True, "transmit": True,
            "radio": {
                "bands_hz": None, "data_segments_hz": [[7_420_000, 7_440_000], [8_530_000, 8_550_000]],
                "auto_segments_hz": [],
                "default_mode": "DIG", "passband_hz": PASSBAND_HZ, "waveforms": ["110a"],
            },
            "keying": {
                "station_id": None, "identity_file": "ars/own_address.txt",
                "call_pattern": "^QQR[A-Z]{2}[0-9]$", "listen_only_without_call": True,
            },
            "priority": {"radio": 15, "operator": 70, "automatic": 30},
            "messages": {
                "encryption": False, "module": "ars", "key_source": None, "acks": "none", "automatic_modes": [],
                "reference_old_s": 86400, "names_private": True,
            },
            "receive": {"schedule_source": None, "overflow_engine": True, "trim": None},
        },
    },
}


class TemplateError(Exception):
    pass


def fill(schema, values, where=""):
    """The template (a SCHEMA group) filled from values, in the template's column order."""
    extra = sorted(set(values) - set(schema))
    if extra:
        raise TemplateError(f"{where or 'the table'}: a value for no column: {', '.join(where + k for k in extra)}")
    out = {}
    for key, kind in schema.items():
        if key not in values:
            if kind == "ignored" or key in services.OPTIONAL:
                continue
            raise TemplateError(f"no value for column {where + key}")
        out[key] = fill(kind, values[key], where + key + ".") if isinstance(kind, dict) else values[key]
    return out


def table(name):
    """The service's table: the template filled with its values, the columns made from them added."""
    v = VALUES[name]
    vals = json.loads(json.dumps(v["table"]))   # a copy: VALUES stays as written
    vals.update(version=services.VERSION, service=name)
    vals["receive"].update(scan_plan=f"plans/{name}/plan", park_channel=v["calling"])
    vals["data"] = data_dirs(name)
    return fill(services.SCHEMA, vals)


def channels(name):
    return {"version": 1, "service": name,
            "channels": [{"label": lab, "dial_hz": hz, "mode": "USB"} for lab, hz, _ in VALUES[name]["channels"]]}


def plan(name):
    """The scan plan: one window over the service's channels, each chan line naming the service."""
    rows = VALUES[name]["channels"]
    dials = [hz for _, hz, _ in rows]
    center = (min(dials) + max(dials)) // 2
    lines = [f"# {VALUES[name]['table']['display_name']}: a made-up test plan; no dial of any real plan.",
             f"service {name}", *PLAN_HEAD, "window " + " ".join(str(x) for x in (center, *dials))]
    lines += [f"chan {hz} {lab} {name}{' auto' if auto else ''}" for lab, hz, auto in rows]
    return "\n".join(lines) + "\n"


def files():
    """{path under OUT: text} for every service."""
    out = {}
    for name in sorted(VALUES):
        t = table(name)
        services._parse(json.dumps(t).encode(), name, "make_test_services")   # the loader's check; raises Refused
        out[os.path.join("plans", "services", f"{name}.json")] = json.dumps(t, indent=2) + "\n"
        out[os.path.join("plans", "channels", f"{name}.json")] = json.dumps(channels(name), indent=1) + "\n"
        out[os.path.join("plans", name, "plan")] = plan(name)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 when a written file differs")
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--core", help="also write each table into this directory (the core's tests/fixtures/test-services)")
    a = ap.parse_args(argv)
    want = files()
    targets = {os.path.join(a.out, rel): text for rel, text in want.items()}
    if a.core:
        targets.update({os.path.join(a.core, os.path.basename(rel)): text
                        for rel, text in want.items() if rel.startswith(os.path.join("plans", "services"))})
    stale = []
    for path, text in sorted(targets.items()):
        try:
            with open(path, encoding="utf-8") as f:
                same = f.read() == text
        except OSError:
            same = False
        if same:
            continue
        stale.append(path)
        if not a.check:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
    for path in stale:
        print(f"{'differs' if a.check else 'wrote'}: {os.path.relpath(path)}")
    return 1 if a.check and stale else 0


if __name__ == "__main__":
    sys.exit(main())
