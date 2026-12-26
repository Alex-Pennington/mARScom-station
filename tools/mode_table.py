#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Last mode checks (#236). One JSON object per line so a run changes only its rows."""
import argparse
import contextlib
import csv
import datetime as dt
import fnmatch
import functools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
TABLE = ROOT / "docs/mode-table.jsonl"
LOCAL = ROOT / "local/test-results/modes"
PAIR = ("gangleri", "har")
RADIOS = "Gangleri FT-897D / Har FT-857D"
WAYS = ("A>B", "B>A")
WIDE = "110D >3 kHz"
NEVER_SENT = "never sent before 2026-12-13"
MEASUREMENT = "#131"
FIELDS = ("mode", "direction", "result", "utc", "greybeard_ale", "phoenix_nest_mars", "radio_pair", "log", "cause")
WIP_FIELDS = FIELDS[2:]
HASH = re.compile("[0-9a-f]{7,40}")


# Treat punctuation (including underscores in filenames) as token boundaries.
CALL = re.compile(
    r"(?<![a-z0-9])(?:[a-z]{1,4}\d{1,4}[a-z]{1,4}\d?|[a-z]{2,4}\d{1,4}|"
    r"\d[a-z]{1,4}\d{1,4}[a-z]{0,4}\d?|qq[mr9][a-z0-9]*)(?![a-z0-9])", re.I)
CHANNEL = re.compile(
    r"(?<![a-z0-9])(?:[pn]\d+|(?:channel|chan|ch)(?:[\s_:#=.-]+[a-z0-9]+|\d+[a-z0-9]*))(?![a-z0-9])", re.I)
FREQUENCY = re.compile(
    r"(?<![a-z0-9])(?:\d+(?:[.,]\d+)?\s*[mk]?hz|\d{1,3}\.\d{3,}|\d{4,5}\.\d+)(?![a-z0-9])", re.I)


def check_public(row):
    import gale_tx

    for field, value in row.items():
        if not isinstance(value, str):
            continue
        # These catalog bandwidths describe the waveform, not the dial.
        if field == "mode" and value == WIDE:
            continue
        if FREQUENCY.search(value) or CHANNEL.search(value):
            raise ValueError(f"unsafe frequency or channel in {field}")
        for match in CALL.finditer(value):
            word = match.group()
            if (word in gale_tx.APPD_MODES or word in gale_tx.APPC_MODES
                    or word == f"BW{gale_tx.APPD_BANDWIDTH_KHZ}kHz" or HASH.fullmatch(word)):
                continue
            raise ValueError(f"unsafe call sign in {field}")


def payload(mode):
    if mode.startswith("D"):
        import gale_tx
        # A bare number followed by kHz is masked as a dial in T1 summaries.
        return f"{mode} BW{gale_tx.APPD_BANDWIDTH_KHZ}kHz"
    return mode


def offered():
    import appa_tx
    import gale_tx as tx
    import gale_voice
    import payload_modes_leg
    import rlsu_leg
    import services
    import voice_leg

    # MIL-STD-188-110B §5.3.2.3.7.2.1, Table XV reserves the 600/1200
    # voice designations for application use and defines 2400 secure voice.
    # Count these modem labels only when explicitly offered as payloads.
    data = set(tx.STANDARD + payload_modes_leg.DEFAULT_MODES)
    data.update(tx.APPC_MODES | tx.APPD_MODES)
    voices = set(voice_leg.PROFILES) | set(services.VOICE_MODES)
    voices.update("codec2-" + codec.lower() for codec in gale_voice.ENCODE_MODES)
    for path in (ROOT / "plans/services").glob("*.json"):
        radio = json.loads(path.read_text())["radio"]
        data.update(radio.get("payload_modes", []))
        voices.update(radio.get("voice_modes", []))
    modes = {payload(m) for m in data} | voices | {"ARQ " + m for m in appa_tx.MODES}
    modes.update((services.ALE_WAVEFORM, services.AQC_ALE_WAVEFORM, services.ALE_FOLLOW_ON_MODE,
                  rlsu_leg.PROTOCOL, WIDE))
    keys = {(mode, way) for mode in modes for way in WAYS}
    # A self-decode has no far station. Never displace an on-air direction with it.
    keys.update((m, "self") for m in set(tx.STANDARD) | set(appa_tx.MODES) | {payload("D0L")})
    return keys


def blank(key):
    row = dict.fromkeys(FIELDS)
    row.update(mode=key[0], direction=key[1], result="NOT RUN")
    if key[0] == WIDE:
        row.update(result="NOT APPLICABLE", measurement=MEASUREMENT)
    return row


def instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value):
        raise ValueError("expected ISO 8601 UTC time")
    return dt.datetime.fromisoformat(value[:-1] + "+00:00")


def validate(row, seed=False):
    check_public(row)
    key = row["mode"], row["direction"]
    if key[0] == WIDE or row["result"] == "NOT APPLICABLE" or (row["result"] == "NOT RUN" and not row["utc"]):
        if key[0] != WIDE and row == dict(blank(key), cause=NEVER_SENT):
            return key
        if seed or row != blank(key):
            raise ValueError(f"{key}: invalid placeholder or missing measurement {MEASUREMENT}")
        return key
    instant(row["utc"])
    cause = row["cause"]
    valid_cause = cause is None if row["result"] == "PASS" else isinstance(cause, str) and cause.strip()
    if "wip" in row:
        wip = row["wip"]
        if (row["result"] != "PASS" or not isinstance(wip, dict)
                or set(wip) != set(WIP_FIELDS) or wip["result"] not in ("FAIL", "LINK QUALITY")
                or instant(wip["utc"]) <= instant(row["utc"])):
            raise ValueError(f"{key}: expected a later FAIL or LINK QUALITY for wip")
        validate(dict(wip, mode=key[0], direction=key[1]))
    if (set(row) - {"core_evidence", "wip"} != set(FIELDS)
            or (row.get("core_evidence") is not None and not isinstance(row["core_evidence"], str))
            or row["result"] not in ("PASS", "FAIL", "LINK QUALITY", "NOT RUN")
            or not HASH.fullmatch(row["greybeard_ale"] or "")
            or not (HASH.fullmatch(row["phoenix_nest_mars"] or "") or
                    (row["phoenix_nest_mars"] is None and row["radio_pair"] == "modem loopback"))
            or not isinstance(row["radio_pair"], str) or not row["radio_pair"].strip()
            or not re.fullmatch(r".+:[1-9]\d*", row["log"] or "")
            or not valid_cause):
        raise ValueError(f"{key}: invalid result, commits, radio pair, citation or cause")
    return key


def load_rows(path, *, prune_against=None):
    rows = {}
    for line in path.read_text().splitlines() if path.exists() else []:
        row = json.loads(line)
        # Filter each input before a newer NOT RUN can displace a real result.
        if prune_against is not None and (row["mode"], row["direction"]) not in prune_against:
            result = row.get("result")
            if result is None or result == "NOT RUN" or (isinstance(result, str) and not result.strip()):
                continue
        key = validate(row)
        if key in rows:
            raise ValueError(f"duplicate row {key}")
        rows[key] = row
    return rows


def read(path, sync=False, *, check=False):
    keys = offered()
    rows = load_rows(path, prune_against=keys if sync else None)
    if check and (extra := rows.keys() - keys):
        raise ValueError(f"unoffered mode rows: {sorted(extra)}")
    missing = keys - rows.keys()
    if missing and not sync:
        raise ValueError(f"missing mode rows: {sorted(missing)}")
    rows.update((key, blank(key)) for key in missing)
    return rows


@contextlib.contextmanager
def table_lock():
    # Lock a stable inode, separate from the atomically replaced table.
    LOCAL.mkdir(parents=True, exist_ok=True)
    with (LOCAL / "table.lock").open("a") as lock:
        import test_slot
        test_slot.wait_lock(lock.fileno(), 'mode table lock')
        yield


def update(events, path=TABLE, sync=False, pending=None):
    if "GALE_DEPLOY_COMMIT" in os.environ:
        raise ValueError("REFUSED: pinned runs cannot update the mode table")
    with table_lock():
        rows = read(path, sync)
        for row in events:
            key = validate(row, seed=True)
            if key not in rows:
                raise ValueError(f"unknown mode/direction {key}")
            merge_rows(rows, {key: row})
        if pending:
            destination, summary = pending
            write_summary(destination, summary)
        try:
            write_table(path, rows)
        except Exception:
            if pending:
                destination.unlink()
            raise


def seed_rows(path):
    catalog = {mode for mode, way in offered()}
    seen = set()
    directions = {"gangleri>har": "A>B", "har>gangleri": "B>A"}
    with path.open(newline="", encoding="utf-8") as stream:
        for item in csv.DictReader(stream, delimiter="\t"):
            check_public(item)
            mode = item["mode"]
            if item["family"].upper() == "ARQ" and not mode.startswith("ARQ "):
                mode = "ARQ " + mode
            elif item["family"].upper() == "VOICE":
                mode = mode.lower().replace(" ", "-")
            elif mode not in catalog and mode.startswith("D") and " " not in mode:
                mode = payload(mode)
            seen.add(mode)
            if mode not in catalog:
                continue
            if item["result"] == "NEVER SENT":
                for way in WAYS:
                    yield dict(blank((mode, way)), cause=NEVER_SENT)
                continue
            row = blank((mode, directions[item["direction"]]))
            row["result"] = item["result"]
            for field, column in (("utc", "log_written_utc"), ("greybeard_ale", "commit"),
                                  ("phoenix_nest_mars", "core_commit"), ("core_evidence", "core_evidence"),
                                  ("radio_pair", "radio_pair"), ("log", "evidence"), ("cause", "cause_as_recorded")):
                value = item[column]
                row[field] = None if value in ("", "-") else value
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z", row["utc"] or ""):
                row["utc"] = row["utc"][:-1] + ":00Z"
            if row["result"] == "PASS":
                row["cause"] = None
            yield row
    print("Seed only:", ", ".join(sorted(seen - catalog)) or "none")
    print("Catalog only:", ", ".join(sorted(catalog - seen)) or "none")


def is_stand(row):
    """Use the recorded pair, since table snapshots can span multiple run kinds."""
    return row["radio_pair"] in ("T1 stand A/B", "T1 self-receive", "modem loopback")


def with_failure(passed, wip):
    # A PASS snapshot can also carry a WIP result from a different pair.
    if is_stand(wip) and not is_stand(passed):
        return passed
    latest = passed.get("wip", passed)
    if instant(wip["utc"]) <= instant(latest["utc"]):
        return passed
    return dict(passed, wip={field: wip[field] for field in WIP_FIELDS})


def merge_row(old, row):
    """Keep a proven PASS through link misses and track later failures separately."""
    if old is None:
        return row
    if old["result"] != "NOT RUN" and is_stand(row) and not is_stand(old):
        return old
    if old["result"] == "PASS":
        if row["result"] == "LINK QUALITY" and "wip" not in old:
            return old
        if row["result"] in ("FAIL", "LINK QUALITY"):
            return with_failure(old, row)
        if row["result"] == "PASS":
            # Two snapshots may carry different WIP results on the same PASS.
            if instant(row["utc"]) > instant(old["utc"]):
                old, row = row, old
            return with_failure(old, row["wip"]) if "wip" in row else old
    if ((old["result"] == "LINK QUALITY" and row["result"] == "PASS") or
            (row["utc"] and (not old["utc"] or instant(row["utc"]) > instant(old["utc"]))) or
            (not old["utc"] and not old["cause"] and row["cause"])):
        return row
    return old


def merge_rows(rows, incoming):
    changed = 0
    for key, row in incoming.items():
        old = rows.get(key)
        merged = merge_row(old, row)
        if merged != old:
            rows[key] = merged
            changed += 1
    return changed


def promoted(row):
    return dict(mode=row["mode"], direction=row["direction"], **row["wip"])


@table_lock()
def stop_wip(path, key):
    rows = read(path)
    if "wip" not in rows.get(key, {}):
        raise ValueError(f"{key}: no wip to stop")
    rows[key] = promoted(rows[key])
    write_table(path, rows)


def family(mode):
    if mode.startswith("ARQ "):
        return "ARQ"
    if mode.startswith(("codec2-", "melpe-")):
        return "Voice"
    if mode in {"ale", "aqc-ale", "ale_follow_on", "rlsu"}:
        return "Link setup"
    return "Payload"


def changed_components():
    """Compare only committed paths. Cache each base across modes and directions."""
    import harness_paths
    import t1_inputs

    manifest = harness_paths.load()
    ci = t1_inputs.Ops()._ci()
    patterns = {
        name: [harness_paths.glob_re(path) for tid in targets
               for path in harness_paths.target_paths(manifest["by_id"][tid])]
        for name, targets in manifest["components"].items()
    }

    @functools.lru_cache(None)
    def changes(base, core=False):
        repo, tip = (ci.CORE_REPO, ci.DEFAULT_CORE_REF) if core else (ROOT, "HEAD")
        if not base:
            return set()
        try:
            files = subprocess.check_output(
                ["git", "diff", "--no-renames", "--name-only", "-z", base, tip, "--"],
                cwd=repo, text=True, stderr=subprocess.DEVNULL).split("\0")
        except (OSError, subprocess.CalledProcessError):
            print(f"mode table: cannot compare {base[:12]} to {tip}", file=sys.stderr)
            return set()
        if core:
            files = [path for path in files if path.startswith(ci.CORE_SUB + "/")]
        return {name for name, pats in patterns.items()
                if any(p.match(path) for path in files for p in pats)}

    def touched(row):
        component = {"Payload": "modem", "ARQ": "5066", "Link setup": "ale",
                     "Voice": "voice"}[family(row["mode"])]
        return (component in changes(row["greybeard_ale"]) or
                component in changes(row["phoenix_nest_mars"], True))

    return touched


def pick(rows, touched, deferred):
    """Return Gate, Later and soak candidates separately so preview can show the queue."""

    gate, later, passed = [], [], []
    for key, original in sorted(rows.items()):
        row = promoted(original) if "wip" in original else original
        result = row["result"]
        if result in deferred["results"] or any(fnmatch.fnmatchcase(key[0], pattern)
                                                for pattern in deferred["mode_patterns"]):
            continue
        if result == "PASS":
            passed.append(key)
        elif result in ("NOT RUN", "LINK QUALITY") or (result == "FAIL" and touched(row)):
            (later if key[0] == "codec2-1200" else gate).append(key)
    gate.sort(key=lambda key: rows[key]["result"] != "NOT RUN")
    return gate, later, passed if not gate and not later else []


def runners():
    import appa_tx
    import services
    import voice_leg

    try:
        radio = services.step0_plan(ROOT / "plans/services")["radio"]
    except services.ServiceError as error:
        raise ValueError(str(error)) from error
    matrix = {payload(m): ("Payload", m) for m in radio["payload_modes"]}
    matrix.update({"ARQ " + m: ("ARQ", m) for m in appa_tx.MODES})
    steps = {"rlsu": "rlsu", "ale_follow_on": "follow-on", "ale": "ale"}
    steps.update({m: "voice" for m in voice_leg.PROFILES})
    # T1 records these independently of the station menu's direction filters.
    local = {(services.AQC_ALE_WAVEFORM, way): "--aqc" for way in WAYS}
    local["4800S", "self"] = "--payload-modes --skip-station-tables"
    return matrix, steps, local


def print_pick(table, group=None):
    if not table.is_file():
        raise ValueError("missing mode ledger")
    deferred = json.loads((ROOT / "docs/mode-table-deferred.json").read_text())
    gate, later, soak = pick(load_rows(table), changed_components(), deferred)
    matrix, steps, local = runners()
    picked = []
    directions = []
    commands = {"Payload": [], "ARQ": [], "steps": []}
    for label, keys in (("Gate", gate), ("Later", later), ("soak", soak)):
        for mode, way in keys:
            kind, name = matrix.get(mode, ("steps", steps.get(mode)))
            if way == "self" or (mode, way) in local:
                name = None  # Never put a T1 case into a station plan.
            if (mode, way) in local:
                command = f"python3 -I tools/agent_walk.py t1 {local[mode, way]}"
            elif mode == "codec2-1200" and not name:
                command = "no service table offers codec2-1200"
            elif not name:
                command = "no runner"
            elif kind == "steps":
                command = f"scripts/test-menu.sh mode-steps  # steps {name}"
            else:
                command = "scripts/test-menu.sh mode-matrix"
            if not group:
                print(label, mode, way, command, sep="\t")
            elif label == "Later" and gate:
                continue
            elif not name:
                print(label, mode, way, command, file=sys.stderr)
            elif (group == "steps") == (kind == "steps"):
                picked.append((mode, way))
                directions.append(f"{kind}:{name}:{PAIR[WAYS.index(way)]}")
                if name not in commands[kind]:
                    commands[kind].append(name)
    if group and picked:
        print("soak" if soak else "pick", json.dumps(picked),
              " ".join(commands["steps"]), " ".join(commands["Payload"]),
              " ".join(commands["ARQ"]), " ".join(directions), sep="|")


def selected(mode, sender):
    keys = os.getenv("GALE_MODE_KEYS")
    return not keys or [mode, WAYS[PAIR.index(sender)]] in json.loads(keys)


RESULTS = ("PASS", "FAIL", "LINK QUALITY", "NOT RUN", "NOT APPLICABLE")
FAMILIES = ("Payload", "ARQ", "Voice", "Link setup")
RUN_KINDS = {"ale_leg", "follow_on_leg", "payload_modes_leg", "rlsu_leg", "standing_leg",
             "voice_leg", "t1", "t3", "mode-table", "station", "soak"}
SUMMARY_FIELDS = {"run_id", "commits", "start_utc", "end_utc", "kind", "counts", "results"}


def counts(results):
    directions = list(WAYS)
    if any(way == "self" for keys in results.values() for mode, way in keys):
        directions.append("self")
    totals = {group: {way: dict.fromkeys(RESULTS, 0) for way in directions} for group in FAMILIES}
    for result, keys in results.items():
        for mode, way in keys:
            totals[family(mode)][way][result] += 1
    return totals


def run_summary(run_id, kind, start, end, events):
    # Count attempts before the table's PASS preference or later runs hide them.
    results = {result: [] for result in RESULTS}
    for row in events:
        results[row["result"]].append([row["mode"], row["direction"]])
    return dict(run_id=run_id, kind=kind, start_utc=start, end_utc=end,
                commits=sorted({row["greybeard_ale"] for row in events}),
                counts=counts(results), results=results)


ADDRESS = re.compile(r"@|(?:\d{1,3}\.){3}\d{1,3}|::|(?:[0-9a-f]{1,4}:){4}", re.I)


def scan_summary(value):
    if isinstance(value, dict):
        for item in value.values():
            scan_summary(item)
    elif isinstance(value, list):
        for item in value:
            scan_summary(item)
    elif isinstance(value, str):
        if ADDRESS.search(value):
            raise ValueError("unsafe address in run summary")
        check_public({"mode": value})


def validate_summary(path, data):
    scan_summary(data)
    # No free text. Only catalog modes may contain waveform/call lookalikes.
    fields = SUMMARY_FIELDS
    menu = isinstance(data, dict) and data.get("kind") in ("station", "soak")
    if menu:
        fields = fields | {"log", "exit_code"}
        if data["kind"] == "soak":
            fields = fields | {"changed"}
    if (not isinstance(data, dict) or set(data) != fields
            or not re.fullmatch("[0-9a-f]{32}", data["run_id"])
            or path.name != data["run_id"] + ".json"
            or data["kind"] not in RUN_KINDS
            or instant(data["start_utc"]) > instant(data["end_utc"])
            or not isinstance(data["commits"], list) or not data["commits"]
            or any(not HASH.fullmatch(commit) for commit in data["commits"])):
        raise ValueError("invalid run summary metadata")
    results = data["results"]
    if not isinstance(results, dict) or set(results) != set(RESULTS) or (not menu and not any(results.values())):
        raise ValueError("invalid run results")
    catalog = offered()
    for result, keys in results.items():
        if not isinstance(keys, list):
            raise ValueError("invalid run result list")
        for key in keys:
            if not isinstance(key, list) or len(key) != 2 or tuple(key) not in catalog:
                raise ValueError("unknown or unsafe run key")
            if (key[0] == WIDE) != (result == "NOT APPLICABLE"):
                raise ValueError("invalid applicability")
    if menu:
        log = Path(data["log"])
        if (not MENU_RUN.fullmatch(log.stem) or log.stem.split("-")[0] != data["run_id"]
                or data["log"] != f"local/test-menu/{log.stem}.log"
                or type(data["exit_code"]) is not int or not 0 <= data["exit_code"] <= 255):
            raise ValueError("invalid menu log")
        if data["kind"] == "soak":
            changes = [key for result, keys in results.items() if result != "PASS" for key in keys]
            if sorted(data["changed"]) != sorted(changes):
                raise ValueError("invalid soak changes")
    # Compare serialized values to reject boolean or floating-point counts too.
    if json.dumps(data["counts"], sort_keys=True) != json.dumps(counts(results), sort_keys=True):
        raise ValueError("invalid run counts")


def write_summary(path, data):
    validate_summary(path, data)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


def read_summary(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate run summary field")
        return obj

    data = json.loads(path.read_text(), object_pairs_hook=unique)
    validate_summary(path, data)
    return data


def cell(value):
    if value is None:
        return "—"
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace("\\", "\\\\")
            .replace("|", "\\|").replace("\r", "").replace("\n", "<br>"))


def markdown(rows):
    lines = ["# Last run by mode", "",
             "A is Gangleri or stand A. B is Har or stand B. See [the harness guide](harness.md#last-run-by-mode).",
             "", "For the historical seed, `core_commit` is the phoenix_nest_mars commit recorded by the last",
             "`--fresh` from the mode-matrix tree before each log. A core deployed from another tree",
             "in between would not be seen."]
    totals = [f"{result}: {sum(r['result'] == result for r in rows.values())}" for result in RESULTS]
    lines.extend(["", " · ".join(totals), "", f"WIP: {sum('wip' in r for r in rows.values())}"])
    previous = None
    for mode, way in sorted(rows, key=lambda k: (family(k[0]), *k)):
        group = family(mode)
        if previous != group:
            lines.extend(["", "## " + group, "",
                          "| Mode | Direction | Result | UTC time | greybeard-ale commit | Core commit | Radio pair | log:line | Cause |",
                          "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
            previous = group
        row = rows[mode, way]
        values = [row[k][:8] if k in ("greybeard_ale", "phoenix_nest_mars") and row[k] else row[k]
                  for k in FIELDS]
        if "wip" in row:
            wip = row["wip"]
            label = "fails" if wip["result"] == "FAIL" else wip["result"]
            values[FIELDS.index("cause")] = f"WIP: {label} at {wip['greybeard_ale'][:7]} {wip['utc']}"
        lines.append("| " + " | ".join(map(cell, values)) + " |")
    return "\n".join(lines) + "\n"


def write_table(path, rows, render=True):
    for row in rows.values():
        validate(row)
    data = "".join(json.dumps(rows[k], ensure_ascii=False) + "\n" for k in sorted(rows))
    outputs = {path: data}
    if render:
        outputs[path.with_suffix(".md")] = markdown(rows)
    for target, content in outputs.items():
        with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False, encoding="utf-8") as tmp:
            tmp.write(content)
        os.chmod(tmp.name, 0o644)
        os.replace(tmp.name, target)


MENU_RUN = re.compile(r"([0-9a-f]{32})-(mode-matrix|steps|6|9)")


def menu_results(run, start, code):
    """One menu invocation, including setup failures with no mode attempts."""
    match = MENU_RUN.fullmatch(run)
    if not match:
        raise ValueError("invalid menu run")
    run_id = match[1]
    events = []
    soak = os.getenv("GALE_MODE_LABEL") == "soak"
    for citation in sorted((LOCAL / run_id).glob("*.jsonl")):
        with citation.open() as stream:
            for line in stream:
                row = json.loads(line)
                row.pop("silent", None)
                if row.pop("soak", False) != soak:
                    raise ValueError("inconsistent soak log")
                validate(row, seed=True)
                events.append(row)
    events.sort(key=lambda row: instant(row["utc"]))
    summary = run_summary(run_id, "soak" if soak else "station", start, utc(), events)
    summary.update(log=f"local/test-menu/{run}.log", exit_code=code)
    if not events:
        summary["commits"] = [subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()]
    incoming = {}
    if soak:
        summary["changed"] = [[r["mode"], r["direction"]] for r in events if r["result"] != "PASS"]
    else:
        for row in events:
            merge_rows(incoming, {(row["mode"], row["direction"]): row})
    return incoming, summary


@table_lock()
def publish(menu=None):
    if "GALE_DEPLOY_COMMIT" in os.environ:
        raise ValueError("REFUSED: pinned runs cannot publish mode-table rows")

    def git(*args, cwd=ROOT):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    keys = offered()
    if menu:
        incoming, summary = menu_results(*menu)
        branch = "results/" + summary["run_id"]
        pending = {Path(summary["run_id"] + ".json"): summary}
    else:
        incoming = load_rows(TABLE, prune_against=keys)
        pending = {p: read_summary(p) for p in sorted((LOCAL / "pending").glob("*.json"))}
        if not pending:
            raise ValueError("no pending mode runs to publish")
        branch = "table/" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    git("fetch", "--no-tags", "saga", "refs/heads/main:refs/remotes/saga/main")
    parent = ROOT / ".claude/worktrees"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        tree = Path(tmp) / "publish"
        git("worktree", "add", "-b", branch, tree, "saga/main")
        try:
            path = tree / "docs/mode-table.jsonl"
            rows = load_rows(path, prune_against=keys)
            changed = merge_rows(rows, incoming)
            if not menu or incoming:
                write_table(path, rows)
            tables = ["docs/mode-table.jsonl", "docs/mode-table.md"]
            files = tables.copy()
            for source, summary in pending.items():
                relative = Path("docs/runs") / source.name
                if (ROOT / relative).exists():
                    raise ValueError("duplicate run id")
                write_summary(tree / relative, summary)
                files.append(str(relative))
            git("add", "--", *files, cwd=tree)
            git("commit", "--only", "-m", "Update mode results (refs #236)", "--", *files, cwd=tree)
            commit = git("rev-parse", "HEAD", cwd=tree)
            git("push", "--no-follow-tags", "saga", "HEAD:refs/heads/" + branch, cwd=tree)
            if menu:
                print(f"published {changed} rows to {branch} {commit}")
                return
            git("restore", "--source=HEAD", "--staged", "--worktree", "--", *tables)
            for source in pending:
                source.unlink()
            noun = "row" if changed == 1 else "rows"
            print(f"published {changed} {noun} to {branch} {commit}; checkout table restored")
        finally:
            git("worktree", "remove", "--force", tree)


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


class Run:
    def __init__(self, mask, table=TABLE, directory=LOCAL, env=os.environ, kind=None, tier=None):
        self.start = utc()
        self.end = None
        # Remote tiers have already finished by the time their rows arrive.
        if tier and tier.get("started") and tier.get("ended"):
            self.start, self.end = (dt.datetime.strptime(tier[field], "%Y%m%dT%H%M%SZ")
                                    .strftime("%Y-%m-%dT%H:%M:%SZ") for field in ("started", "ended"))
        script = Path(sys.argv[0]).stem
        self.kind = kind or (script if script in RUN_KINDS else
                             "t1" if script in ("agent_walk", "harness") else "mode-table")
        self.local_only = env.get("GALE_NO_TABLE") == "1" or "GALE_DEPLOY_COMMIT" in env
        self.mask, self.table, self.directory = mask, table, directory
        self.menu = env.get("GALE_MENU_RUN") if not self.local_only else None
        self.soak = env.get("GALE_MODE_LABEL") == "soak"
        self.keys = json.loads(env["GALE_MODE_KEYS"]) if env.get("GALE_MODE_KEYS") else None
        if self.menu:
            if not MENU_RUN.fullmatch(self.menu):
                raise ValueError("invalid menu run")
            self.directory = directory / self.menu.split("-")[0]
        self.rows = []
        self.core = os.getenv("GALE_CORE_COMMIT")
        self.commit = os.getenv("GALE_ALE_COMMIT")

    def public_cause(self, cause):
        if not cause:
            return None
        masked = self.mask(str(cause))
        try:
            check_public({"cause": masked})
        except ValueError:
            return "cause withheld, see log"
        return masked

    def record(self, mode, sender, result, cause=None, pair=None, silent=None):
        way = {"gangleri": "A>B", "har": "B>A", "a": "A>B", "b": "B>A", "self": "self"}[sender]
        station = sender in PAIR
        pair = pair or (RADIOS if station else "T1 stand A/B")
        commit, core = self.commit, self.core if pair != "modem loopback" else None
        row = blank((mode, way))
        row.update(result=result, utc=utc(), greybeard_ale=commit, phoenix_nest_mars=core,
                   radio_pair=pair, cause=self.public_cause(cause))
        if silent:
            row["silent"] = silent
        self.rows.append(row)

    def finish(self):
        if self.keys and self.kind in ("t1", "t3"):
            return  # Setup checks are not station attempts in the picked queue.
        if self.keys:
            self.rows = [r for r in self.rows if [r["mode"], r["direction"]] in self.keys]
        if not self.rows:
            return
        end = self.end or utc()
        # Fetch provenance after timing-sensitive legs and their cleanup.
        station_versions = {}
        for row in self.rows:
            if row["radio_pair"] == RADIOS:
                import link_quality
                sender = PAIR[WAYS.index(row["direction"])]
                if sender not in station_versions:
                    station_versions[sender] = link_quality.run_on(sender, "versions") or {}
                versions = station_versions[sender]
                row.update(greybeard_ale=versions.get("ale"), phoenix_nest_mars=versions.get("core"))
            elif not row["greybeard_ale"]:
                if not self.commit:
                    self.commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
                row["greybeard_ale"] = self.commit
            if not HASH.fullmatch(row["greybeard_ale"] or "") or (
                    row["radio_pair"] != "modem loopback" and not HASH.fullmatch(row["phoenix_nest_mars"] or "")):
                raise ValueError(f"missing commit for {row['radio_pair']}, check the deploy manifest "
                                 "(installed station: installed.record and its release receipt) or set GALE_CORE_COMMIT for a supplied T1 binary")
        self.directory.mkdir(parents=True, exist_ok=True)
        # Random tempfile names can resemble calls or channel IDs in public citations.
        citation = self.directory / (uuid.uuid4().hex + ".jsonl")
        with citation.open("x", encoding="utf-8") as log:
            # Keep self-contained fixture logs relative to their table so scratch
            # directory names never become public text. Runner logs stay repo-relative.
            base = self.table.parent if citation.is_relative_to(self.table.parent) else ROOT
            path = os.path.relpath(citation, base)
            for n, row in enumerate(self.rows, 1):
                row["log"] = f"{path}:{n}"
                log.write(json.dumps(dict(row, soak=True) if self.soak else row) + "\n")
                # Frozen send evidence belongs only in the local citation.
                row.pop("silent", None)
        if self.menu or self.soak:
            return  # Publish only this run's citations in a separate worktree.
        if self.local_only:
            catalog = offered()
            for row in self.rows:
                key = validate(row, seed=True)
                if key not in catalog:
                    raise ValueError(f"unknown mode/direction {key}")
            with (self.directory / "rows.jsonl").open("a", encoding="utf-8") as local:
                import test_slot
                test_slot.wait_lock(local.fileno(), "local mode rows lock")
                local.writelines(json.dumps(row) + "\n" for row in self.rows)
        else:
            summary = run_summary(citation.stem, self.kind, self.start, end, self.rows)
            pending = self.directory / "pending" / (citation.stem + ".json")
            update(self.rows, self.table, pending=(pending, summary))


# Enable writes only at runner entry points. Imported tests and preflight helpers are inert.
active = None


@contextlib.contextmanager
def recording(mask, **kwargs):
    global active
    previous = active
    active = run = Run(mask, **kwargs)
    try:
        yield run
    finally:
        active = previous
        if not os.getenv("GALE_REMOTE_MODE_ROWS"):
            run.finish()


def record(mode, sender, ok, error=None, miss=None, pair=None, silent=None):
    if active:
        active.record(mode, sender, "LINK QUALITY" if miss else "PASS" if ok else "FAIL",
                      miss or (None if ok else error), pair, silent)


def voice(case, profiles, ok, error=None, miss=None):
    if active:
        profile = case["profile"]
        record(profile, case["from"], ok, error, miss)
        send = profiles[profile]["send"]
        if (send, WAYS[0]) in offered():
            record(send, case["from"], ok, error, miss)


class Verdict:
    """Keep the leg's own failure or #190 judgement while forwarding its output."""
    def __init__(self, out):
        self.out, self.failure, self.miss = out, None, None

    def __call__(self, line):
        import link_quality
        if line.startswith(("FAIL ", "observation timeout ")):
            self.failure = self.failure or line  # an unfinished step is never a pass
        if link_quality.is_line(line):
            self.miss = line
        self.out(line)

    def save(self, mode, sender, rc):
        record(mode, sender, rc == 0, self.failure or f"exit {rc}", None if rc else self.miss)


def phase(mode, sender, steps, pair=None, miss=None, channels=()):
    if active and steps:
        bad = next((s for s in steps if s["result"] == "fail"), None)
        cause = ": ".join([bad.get("label", mode), *(bad.get("evidence") or [])]) if bad else None
        # Step labels and evidence can name a channel without any identifying prefix.
        for label in sorted(channels, key=len, reverse=True):
            if cause:
                cause = cause.replace(label, "<channel>")
            elif miss:
                miss = miss.replace(label, "<channel>")
        record(mode, sender, not bad, cause, miss=None if bad else miss, pair=pair)


def compose_report(path):
    """Playwright's JSON reporter preserves test.step(mode), including the failing step."""
    if not active or not path.exists():
        return
    import gale_tx
    for suite in json.loads(path.read_text())["suites"]:
        for spec in suite["specs"]:
            for test in spec["tests"]:
                for attempt in test["results"]:
                    for step in attempt.get("steps", []):
                        if step["title"] in gale_tx.STANDARD:
                            error = step.get("error")
                            record(step["title"], "self", not error, (error or {}).get("message") or error,
                                   pair="T1 self-receive")


def roundtrip(steps, station=False, miss=None):
    """BothWays stops at the first failed step. An unstarted leg has no verdict."""
    for n, sender in enumerate(PAIR if station else ("a", "b"), 1):
        leg = [s for s in steps if s["label"].startswith(f"leg {n}: ")]
        if not any("A sends to B" in s["label"] for s in leg):
            continue
        if miss and any("LINK QUALITY" in s["label"] for s in leg):
            record("600S", sender, False, miss=miss)
        else:
            phase("600S", sender, leg)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", type=Path, default=TABLE)
    parser.add_argument("action", choices=("finish-menu", "pick", "print", "check", "sync", "import", "t3", "publish", "merge", "stop-wip"))
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    if args.action == "publish" and "GALE_DEPLOY_COMMIT" in os.environ:
        parser.exit(2, "REFUSED: pinned runs cannot publish mode-table rows\n")
    try:
        if args.action == "finish-menu":
            run, start, code = map(str, args.paths)
            publish((run, start, int(code)))
        elif args.action == "pick":
            if list(map(str, args.paths)) not in ([], ["steps"], ["matrix"]):
                parser.error("pick takes matrix or steps")
            print_pick(args.table, str(args.paths[0]) if args.paths else None)
        elif args.action == "stop-wip":
            if len(args.paths) != 2:
                parser.error("stop-wip requires MODE DIRECTION")
            stop_wip(args.table, tuple(map(str, args.paths)))
        elif args.action == "merge":
            base, ours, theirs = args.paths
            keys = offered()
            left, right, ancestor = (load_rows(path, prune_against=keys) for path in (ours, theirs, base))
            # An explicit stop on either side retires the unchanged base PASS.
            for key, row in list(ancestor.items()):
                if "wip" in row and promoted(row) in (left.get(key), right.get(key)):
                    for side in (left, right, ancestor):
                        if side.get(key) == row:
                            del side[key]
            candidates = [item for side in (left, right, ancestor) for item in side.items()]
            earliest = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
            rows = {}
            # Resolve station history first, even when a stand PASS predates a station FAIL.
            def merge_order(item):
                row = item[1]
                return is_stand(row), instant(row["utc"]) if row["utc"] else earliest

            for key, row in sorted(candidates, key=merge_order):
                merge_rows(rows, {key: row})
            write_table(ours, rows, render=False)
        elif args.action == "publish":
            publish()
        elif args.action == "t3":
            import agent_walk
            summary = json.load(sys.stdin)
            with recording(agent_walk.mask, table=args.table, kind="t3", tier=summary):
                for item in summary["phases"]:
                    if item["name"].startswith("both ways, both kiosks through their relays"):
                        roundtrip(item["steps"], station=True, miss=next(iter(summary.get("link_quality") or []), None))
        elif args.action == "import":
            if len(args.paths) != 1:
                parser.error("import requires a JSON or TSV file")
            path = args.paths[0]
            if path.suffix == ".tsv":
                seed = seed_rows(path)
            else:
                seed = json.loads(path.read_text())
                if not isinstance(seed, list):
                    raise ValueError("expected a JSON array of cited rows")
            update(seed, args.table)
        elif args.action == "sync":
            update([], args.table, sync=True)
        else:
            rows = read(args.table, check=args.action == "check")
            if args.action == "print":
                columns = (*FIELDS, "measurement", "core_evidence")
                print(*columns, sep="\t")
                for row in rows.values():
                    print(*(row.get(k) or "-" for k in columns), sep="\t")
            else:
                if args.table.with_suffix(".md").read_bytes() != markdown(rows).encode():
                    raise ValueError("stale Markdown table, run mode_table.py sync")
                for path in (args.table.parent / "runs").glob("*.json"):
                    read_summary(path)
                print(f"{len(rows)} mode rows checked")
    except subprocess.CalledProcessError as e:
        parser.exit(1, f"mode table: git failed (exit {e.returncode})\n")
    except (ValueError, OSError, KeyError, TypeError) as e:
        parser.exit(1, f"mode table: {e}\n")


if __name__ == "__main__":
    main()
