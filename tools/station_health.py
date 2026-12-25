#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The station health (tools/ale_health.py) plus an early warning for the records store
(docs/install-from-scratch.md, stage 9). It only reads the store: it never moves or deletes a
recording. gale-rx pauses recording below min-free-gb (10 GB); this warns long before that.

  station_health.py --dir DIR --out DIR [--store PATH] [--warn-gb N] [ale_health options]

Writes OUT/health.json (the file the core shows on the screen) and appends OUT/health.log when
the state or the problems change. ale_health.py's own files go to OUT/raw. Exit 3 on a warning.
"""
import argparse
import json
import os
import subprocess
import sys

WARN_EXIT = 3


def store_problems(store, warn_gb):
    """What is wrong with the records store, as messages for the operator."""
    if not os.path.ismount(store):
        return None, ["the records store is not mounted: recordings wait in the buffer"]
    st = os.statvfs(store)
    free = st.f_bavail * st.f_frsize / 1e9
    if free >= warn_gb:
        return free, []
    return free, [f"records store: {free:.1f} GB free; recording pauses below 10 GB. Copy recordings "
                  "to another disk. Nothing is deleted automatically"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--store", default="/srv/greybeard-store")
    ap.add_argument("--warn-gb", type=float, default=30)
    ap.add_argument("--recorder", help="a user unit that records; a warning when it is not running")
    a, rest = ap.parse_known_args(argv)
    raw = os.path.join(a.out, "raw")
    ale = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ale_health.py")
    rc = subprocess.run([sys.executable, "-I", ale, "--dir", a.dir, "--out", raw, *rest],
                        stdout=subprocess.DEVNULL).returncode
    if rc not in (0, WARN_EXIT):
        return rc
    with open(os.path.join(raw, "health.json"), encoding="utf-8") as f:
        health = json.load(f)
    free, problems = store_problems(a.store, a.warn_gb)
    if free is not None:
        health["store_free_gb"] = round(free, 1)
    if a.recorder and subprocess.run(["systemctl", "--user", "is-active", "-q", a.recorder]).returncode != 0:
        problems.insert(0, "the recording program is not running: nothing is recorded. See: journalctl --user -u "
                        + a.recorder)
    health["problems"] = problems + health["problems"]
    health["state"] = "warn" if health["problems"] else "ok"
    path = os.path.join(a.out, "health.json")
    try:
        with open(path, encoding="utf-8") as f:
            before = json.load(f)
    except (OSError, ValueError):
        before = {}
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(health, f, indent=1)
    os.replace(path + ".tmp", path)
    # A changing number of free GB is not a change of state.
    seen = lambda h: (h.get("state"), [p.split(":")[0] for p in h.get("problems", [])])
    if seen(before) != seen(health):
        with open(os.path.join(a.out, "health.log"), "a", encoding="utf-8") as f:
            f.write(f"{health['utc']} {health['state'].upper()}" + "".join(f"; {p}" for p in health["problems"]) + "\n")
    print(health["utc"], health["state"], *health["problems"], sep="\n  ")
    return WARN_EXIT if health["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
