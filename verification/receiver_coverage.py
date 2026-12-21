#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline example and fixture checks. No unit, device or network operations."""
import argparse
from collections import Counter
import hashlib
import json
import os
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


def option(argv, flag, default=None):
    """argparse stores the last value, including --flag=value."""
    value = default
    for i, arg in enumerate(argv):
        if arg.startswith(flag + "="):
            value = arg[len(flag) + 1:]
        if arg == flag:
            if i + 1 == len(argv) or argv[i + 1].startswith("--"):
                raise ValueError("option without a value")
            value = argv[i + 1]
    return value


def source(argv):
    port = int(option(argv, "--port", "5004"))
    group = option(argv, "--group", "239.192.85.7")
    if not group or not 1 <= port < 65535:  # RTCP also needs port + 1
        raise ValueError("invalid RTP source")
    return group, port, option(argv, "--iface", "")


def route(argv):
    # The Python wrappers permit unambiguous abbreviations. Require
    # complete option names in evidence so a later --ifa or --po cannot
    # silently override an earlier --iface or --port in our comparison.
    flags = ("--group", "--port", "--iface", "--feed", "--radio", "--no-110d")
    for arg in argv:
        name = arg.partition("=")[0]
        if name.startswith("--") and any(flag.startswith(name) and flag != name for flag in flags):
            raise ValueError("abbreviated route option")
    return source(argv), option(argv, "--feed"), option(argv, "--radio")


def arguments(row, key):
    args = row.get(key)
    return args if isinstance(args, list) and all(isinstance(v, str) for v in args) else []


def feed_events(row, label, issues):
    """Keep transport failures separate from normal modem refusals."""
    entries = row.get("events")
    counts = Counter()
    if not isinstance(entries, list):
        issues.append(label + "-events-unknown")
        return counts
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("event"), str):
            counts["invalid"] += 1
            continue
        event = entry["event"]
        if event in EVENTS:
            counts[event] += 1
        elif event == "feed":
            why = entry.get("why")
            if entry.get("ok") is True:
                counts["accepted"] += 1
            elif entry.get("ok") is not False:
                counts["invalid"] += 1
            elif why == "the feed queue is full":
                counts["queue-full"] += 1
            elif isinstance(why, str) and re.fullmatch(
                    r"live modem did not verify the burst \((quality-rejected|decode-failed|aborted|no-eom)\)", why):
                counts["refused"] += 1
            else:
                counts["error"] += 1
    for error in ("queue-full", "error", "invalid"):
        if counts[error]:
            issues.append(label + "-feed-" + error)
    return counts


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
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    a, d = (snapshot[k] if isinstance(snapshot.get(k), dict) else {} for k in ("parent", "companion"))
    args, dargs = arguments(a, "argv"), arguments(d, "argv")
    modem = arguments(a, "modem_argv")
    enabled = {name: entry.get("enabled") if type(entry.get("enabled")) is bool else None
               for name, entry in (("parent", a), ("companion", d))}
    status = a["status"] if isinstance(a.get("status"), dict) else {}
    if not (a.get("active") is True and a.get("fresh") is True and status.get("modem_alive") is True
            and status.get("dte_up") is True and "--rx-fast" in modem):
        issues.append("110A-unconfirmed")
    # m110_lan has a literal two-argument --rx-in option. Fast disables
    # pacing, but without stdin selected no live PCM reaches this receiver.
    inputs = [modem[i + 1:i + 2] for i, word in enumerate(modem) if word == "--rx-in"]
    if not inputs or inputs[-1] != ["-"] or any(v.startswith("--rx-in=") for v in modem):
        issues.append("110A-live-input-unconfirmed")
    try:
        parent_route = route(args)
        if not all(parent_route[1:]):
            issues.append("missing-live-feed")
    except ValueError:
        parent_route = None
        issues.append("invalid-live-route")
    counts = feed_events(a, "parent", issues)
    for event in EVENTS:
        if counts[event]:
            issues.append(event)
    if "--stream-48k" not in arguments(a, "appc_argv"):
        issues.append("appc-child-unconfirmed")
    combined = "--rx-110d" in modem
    if combined != ("--no-110d" not in args):
        issues.append("110D-mode-mismatch")
    companion = d.get("active") is True
    if combined and companion:
        issues.append("110D-double-receiver")
    if combined and type(d.get("active")) is not bool:
        issues.append("110D-companion-state-unknown")
    if not combined and not (companion and d.get("fresh") is True and "--stream" in arguments(d, "modem_argv")):
        issues.append("110D-companion-unconfirmed")
    feeds = {"parent": counts}
    if companion:
        feeds["companion"] = feed_events(d, "companion", issues)
        try:
            if parent_route != route(dargs):
                issues.append("110D-route-mismatch")
        except ValueError:
            issues.append("invalid-companion-route")
    counters = {}
    for label, row in (("parent", a), ("companion", d)):
        if label == "companion" and not companion:
            continue
        c = row["status"] if isinstance(row.get("status"), dict) else {}
        valid = counters[label] = {k: c[k] for k in COUNTERS if type(c.get(k)) is int and c[k] >= 0}
        # Stream counts a packet before rejecting it as too late to play.
        if valid.get("received", 0) <= valid.get("late", 0):
            issues.append(label + "-no-rtp-evidence")
        if label == "parent":
            if not valid.get("fed_frames"):
                issues.append("parent-no-modem-progress")
            required = {"gaps", "zero_frames", "lost", "late", "modem_queue_drops", "resyncs", "appa_crc_drops"}
            if not required.issubset(valid):
                issues.append("parent-counters-incomplete")
        # The companion emits a sparse Stream Counter. A supplied negative
        # or noninteger value is invalid even for an optional counter.
        if any(k in c and k not in valid for k in COUNTERS):
            issues.append(label + "-invalid-counter")
        if valid.get("appa_crc_drops"):
            issues.append(label + "-appa-crc-drops")
        if any(valid.get(k) for k in ("gaps", "zero_frames", "lost", "late", "modem_queue_drops", "resyncs", "malformed")):
            issues.append(label + "-loss")
    return {"coverage": "degraded" if issues else "observed", "reasons": issues, "enabled": enabled,
            "combined": combined, "companion_active": d.get("active") if type(d.get("active")) is bool else None,
            "counters": counters,
            "feed_events": {label: {k: values[k] for k in ("accepted", "refused", "queue-full", "error", "invalid")}
                            for label, values in feeds.items()},
            "appc_events": {k: counts[k] for k in EVENTS}}


def identities(directory):
    result = {}
    for name in BINARIES:
        path = directory / name
        if path.is_file() and os.access(path, os.R_OK):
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
        present = [name for name in WORKER_TOOLS if (args.fixture_bin / name).is_file()]
        result["missing_worker_tools"] = sorted(set(WORKER_TOOLS) - set(present))
        result["unusable_worker_tools"] = sorted(name for name in present
            if name not in result["fixture_sha256"]
            or (not name.endswith(".py") and not os.access(args.fixture_bin / name, os.X_OK)))
    print(json.dumps(result, sort_keys=True, indent=2))
    return int(bool(result.get("missing_worker_tools") or result.get("unusable_worker_tools")) or
               result.get("snapshot", {}).get("coverage") == "degraded")


if __name__ == "__main__":
    sys.exit(main())
