#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline example and fixture checks. No unit, device or network operations."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import shlex
import sys

ROOT = Path(__file__).resolve().parents[1]
RADIOS = {"gangleri": ("ft897d", "-ft897d", "rx897"), "har": ("draws857", "", "rx857draws")}
COUNTERS = ("received", "lost", "late", "duplicates", "malformed", "gaps", "zero_frames",
            "new_streams", "resyncs", "sender_reports", "modem_queue_drops", "appa_crc_drops", "fed_frames")
EVENTS = ("appc-unavailable", "appc-drop", "appc-error")
BINARIES = ("m110_lan", "appc_rx", "m110d_rx", "m110a_rx", "ale-link", "ale-rx", "ale3g-decode",
            "ale-scan", "ale-engine", "modem_tx_wav", "reencode_check.py")
WORKER_TOOLS = ("ale-rx", "appc_rx", "m110a_rx", "m110d_rx", "modem_tx_wav", "reencode_check.py")


def option(argv, flag):
    for i, arg in enumerate(argv):
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1:]
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def source(argv):
    return (option(argv, "--group") or "239.192.85.7", option(argv, "--port") or "5004",
            option(argv, "--iface") or "")


def unit_argv(path):
    text = path.read_text().replace("\\\n", " ")
    return shlex.split(next(line.split("=", 1)[1] for line in text.splitlines() if line.startswith("ExecStart=")))


def example(station):
    radio, suffix, folder = RADIOS[station]
    root = ROOT / "examples"
    units = root / "scripts/units"
    table = root / "plans" / ("radios.json" if suffix else "radios-bravo.json")
    radios = json.loads(table.read_text())["radios"]
    scanner = next((r for r in radios if r["driver"] == "ale-scan"), {})
    a, d = [units / f"gale-live-110{letter}{suffix}.service" for letter in "ad"]
    live, companion = unit_argv(a), unit_argv(d)
    deployment = (ROOT / "deploy/stations" / (station + ".map.example")).read_text()
    mapped = set(re.findall(r"^unit\s+(?:system|user)\s+(\S+)", deployment, re.M))
    sender = "gale-rtp-send-ft897d.service" if suffix else "draws-rtprecv.service"
    names = [a.name, d.name, sender, "gale-rx.service", "ale-engine.service", "ale-scan.service"]
    agrees = (option(live, "--radio") == option(companion, "--radio") == radio and
              option(live, "--feed") == option(companion, "--feed") and bool(option(live, "--feed")) and
              source(live) == source(companion))
    if suffix:
        agrees &= source(live) == source(unit_argv(units / sender))
    table_ok = any(r["radio"] == radio and r.get("recordings_dir") == folder for r in radios)
    return {"evidence": "example", "station": station, "radio": radio, "store_example": folder,
            "radio_table_matches": table_ok, "scanner": bool(scanner),
            "scanner_id": scanner.get("radio"), "scanner_input": scanner.get("sdrInput"),
            "scanner_description": scanner.get("hfPortDescr"),
            "mapped": {n: n in mapped for n in names}, "transport": "loopback-RTP" if suffix else "LAN-RTP",
            "parent_no_110d": "--no-110d" in live, "input_and_feed_agree": agrees,
            "appc_path_declared": "GALE_APPC_RX=" in a.read_text(),
            "companion_wanted": d.name in a.read_text().split("[Service]")[0],
            "worker_selection_in_map": bool(re.search(r"^key\s+.*\srecorded-decode-worker\s", deployment, re.M)),
            "enabled": None, "runtime": None}


def evaluate(snapshot):
    """Allowlist output. Use observations from the same radio and time interval."""
    issues = []
    a, d = snapshot.get("parent", {}), snapshot.get("companion", {})
    args, dargs = a.get("argv", []), d.get("argv", [])
    enabled = {name: entry.get("enabled") if type(entry.get("enabled")) is bool else None
               for name, entry in (("parent", a), ("companion", d))}
    status = a.get("status", {})
    if not (a.get("active") is True and a.get("fresh") is True and status.get("modem_alive") is True
            and status.get("dte_up") is True and "--rx-fast" in a.get("modem_argv", [])):
        issues.append("110A-unconfirmed")
    if not option(args, "--feed") or not option(args, "--radio"):
        issues.append("missing-live-feed")
    counts = Counter(e.get("event") for e in a.get("events", []) if isinstance(e, dict))
    for event in EVENTS:
        if counts[event]:
            issues.append(event)
    if "--stream-48k" not in a.get("appc_argv", []):
        issues.append("appc-child-unconfirmed")
    combined = "--rx-110d" in a.get("modem_argv", [])
    if combined != ("--no-110d" not in args):
        issues.append("110D-mode-mismatch")
    companion = d.get("active") is True
    if combined and companion:
        issues.append("110D-double-receiver")
    if combined and type(d.get("active")) is not bool:
        issues.append("110D-companion-state-unknown")
    if not combined and not (companion and d.get("fresh") is True and "--stream" in d.get("modem_argv", [])):
        issues.append("110D-companion-unconfirmed")
    if companion and (source(args) != source(dargs) or any(option(args, k) != option(dargs, k)
                                                          for k in ("--feed", "--radio"))):
        issues.append("110D-route-mismatch")
    counters = {}
    for label, row in (("parent", a), ("companion", d)):
        if label == "companion" and not companion:
            continue
        c = row.get("status", {})
        counters[label] = {k: c[k] for k in COUNTERS if type(c.get(k)) is int and c[k] >= 0}
        if not counters[label].get("received"):
            issues.append(label + "-no-rtp-evidence")
        if any(counters[label].get(k) for k in ("gaps", "zero_frames", "lost", "modem_queue_drops", "resyncs")):
            issues.append(label + "-loss")
    return {"coverage": "degraded" if issues else "observed", "reasons": issues, "enabled": enabled,
            "combined": combined, "companion_active": d.get("active") if type(d.get("active")) is bool else None,
            "counters": counters,
            "appc_events": {k: counts[k] for k in EVENTS}}


def identities(directory):
    result = {}
    for name in BINARIES:
        path = directory / name
        if path.is_file():
            with path.open("rb") as stream:
                h = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
                result[name] = h.hexdigest()
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot", type=Path, help="optional offline receiver fixture")
    p.add_argument("--fixture-bin", type=Path, help="optional fixture build directory, never executed")
    args = p.parse_args()
    result = {"examples": [example(s) for s in RADIOS]}
    if args.snapshot:
        result["snapshot"] = evaluate(json.loads(args.snapshot.read_text()))
    if args.fixture_bin:
        result["fixture_sha256"] = identities(args.fixture_bin)
        result["missing_worker_tools"] = sorted(set(WORKER_TOOLS) - result["fixture_sha256"].keys())
    print(json.dumps(result, sort_keys=True, indent=2))
    return int(bool(result.get("missing_worker_tools")) or
               result.get("snapshot", {}).get("coverage") == "degraded")


if __name__ == "__main__":
    sys.exit(main())
