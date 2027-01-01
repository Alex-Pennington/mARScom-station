#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The station health (tools/ale_health.py) plus an early warning for the records store
(docs/install-from-scratch.md, stage 9). It only reads the store: it never moves or deletes a
recording. Below min-free-gb gale-rx moves nothing to the store; this warns long before that (--warn-gb).

  station_health.py --dir DIR --out DIR [--store PATH] [--warn-gb N] [ale_health options]

ale_health.py warns when the scanner has no WWV clock fix. A station with no WWV program has none
ever, so there the host's clock is judged from chrony, and the warning is given only when that
clock is not good. No standard governs the limit below.

Writes OUT/health.json (the file the core shows on the screen) and appends OUT/health.log when
the state or the problems change. ale_health.py's own files go to OUT/raw. Exit 3 on a warning.
"""
import argparse
import json
import os
import subprocess
import sys

WARN_EXIT = 3
WWV_LIVE = "~/wwv-live/mbfcf6fa/build/wwv_live"  # as examples/scripts/ale_scan_alpha.sh looks for it
NO_WWV = "no WWV clock fix"  # the start of ale_health.py's warning
CLOCK_MAX_ERROR_S = 0.5      # offset + root dispersion + half the root delay: chrony.conf's error bound


def clock_trouble(run=subprocess.run):
    """Why the host's clock is not good by chrony, or None when it is."""
    try:
        p = run(["chronyc", "-c", "tracking"], capture_output=True, text=True, timeout=20)
        f = p.stdout.strip().split(",")
        if p.returncode != 0 or len(f) < 14:
            return "chrony does not answer"
        stratum, offset, delay, dispersion = int(f[2]), float(f[4]), float(f[10]), float(f[11])
    except (OSError, ValueError, subprocess.SubprocessError):
        return "chrony does not answer"
    if f[13] == "Not synchronised" or not 1 <= stratum <= 15:
        return "chrony is not synchronised"
    bound = abs(offset) + dispersion + delay / 2
    return f"chrony's error bound is {bound:.1f} s" if bound > CLOCK_MAX_ERROR_S else None


def host_clock(problems, run=subprocess.run, wwv=None):
    """problems, with the WWV warning replaced on a station with no WWV program."""
    wwv = wwv or os.path.expanduser(os.environ.get("WWV_LIVE") or WWV_LIVE)
    if os.access(wwv, os.X_OK) or not any(p.startswith(NO_WWV) for p in problems):
        return problems
    why = clock_trouble(run)
    out = [p for p in problems if not p.startswith(NO_WWV)]
    if why:
        out.append(f"the host's clock is not good: {why}. Word times are from it")
    return out


def pause_gb():
    """gale-rx's limit of free space (min-free-gb), in words: its own setting, read as it reads it. The
    health is still written when it cannot be read."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import gale_rx
        return f"{float(gale_rx.load_conf(gale_rx.private_dir())['min-free-gb']):g} GB"
    except Exception:  # a bad gale-rx.conf stops gale-rx too, and this must then still say so
        return "min-free-gb of gale-rx.conf, which cannot be read now"


def store_problems(store, warn_gb):
    """What is wrong with the records store, as messages for the operator."""
    if not os.path.ismount(store):
        return None, ["the records store is not mounted: recordings wait in the buffer"]
    st = os.statvfs(store)
    free = st.f_bavail * st.f_frsize / 1e9
    if free >= warn_gb:
        return free, []
    pause = pause_gb()  # gale-rx: a full store takes no recording; it pauses for the disk of its buffer
    comma = "," if "," in pause else ""  # the text for a value that cannot be read ends a clause
    return free, [f"records store: {free:.1f} GB free, below the warning level of {warn_gb:g} GB. Below {pause}{comma} no "
                  f"recording moves to it. Recording pauses when this computer's disk is below {pause}. Copy "
                  "recordings to another disk. Nothing is deleted automatically"]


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
    health["problems"] = problems + host_clock(health["problems"])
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
