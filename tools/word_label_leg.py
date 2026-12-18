#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's word label step: the ALE word rows each station received carry their channel's label
(docs/test-procedure.md, "Choice 6: word rows carry the channel label").

  python3 -I tools/word_label_leg.py                    on saga: each station in turn, over ssh, from its own checkout
  python3 -I tools/word_label_leg.py station [--since S] on a station, from its checkout: its report, one JSON line

docs/station-controller.md, "What a row holds": each word row carries `label`, the label of the channel it was heard
on, from the channel table, never a dial (issue #29): the scanner's engine writes it from its service plan's chan lines,
and the station controller from the recording's sidecar. Until now only tests/test_gale_rx.py checked it. On each
station, read only, from its own word logs (each service's table's data.word_log, as gale-rx finds it):
  1. Every word row received within SINCE_S (choice 6's ALE leg keyed its call into the dummy loads, and the scanning
     station heard it), service by service, and only since the scanner first ran the build it runs now: the first
     start of its unit (the user journal's "Started" line) at or after its build/ale-scan was written, else the
     build's own time. Rows an earlier build wrote, before this run's deploy, are not this run's. A station with no row
     in that time is not run, and said so (a station with no scanner lands its park recordings' words when the mover
     lands them).
  2. Each row must carry `label`, by that key, and the label must be one of the channel table's labels in the row's
     service. A row with no label, or with a label its service's table does not hold, fails, named by count, service
     and the engine that wrote it.
No dial leaves the station: its report gives counts, services, engines and labels only. Channel labels are printed;
frequencies never are. Nothing keys, and nothing is asked of the station's services.

Exit 0 pass, 1 fail (any row, or a station with no row to check), 3 driver error (a station that cannot be read). It
asks nothing (ROADMAP 4.1 rule 13).
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PAIR = ("gangleri", "har")
STEP_TITLE = "the word label step"
SINCE_S = 3 * 3600        # the rows read: this run's ALE leg keyed its call within this
DAY_FILES = 2             # each service's newest day files read (today's and yesterday's, across midnight)
CHECKOUT = "~/greybeard-ale"
NOT_RUN = 4
SCANNER_UNIT = "ale-scan.service"   # the scanner, the station user's own unit (tools/fresh_station.py SCANNER_BUILDS)
SCANNER_BUILD = "build/ale-scan"    # its build in the station's checkout; --fresh restarts it when this changes


# ---- the station side ---------------------------------------------------------------------------------------------

def read_rows(folder, since):
    """The word rows of a service's newest DAY_FILES day logs with unix >= since: a list of dicts."""
    out = []
    for path in sorted(glob.glob(os.path.join(folder, "*.jsonl")))[-DAY_FILES:]:
        try:
            with open(path, encoding="utf-8") as f:
                for ln in f:
                    try:
                        w = json.loads(ln)
                    except ValueError:
                        continue
                    u = w.get("unix") if isinstance(w, dict) else None
                    if isinstance(u, (int, float)) and not isinstance(u, bool) and u >= since:
                        out.append(w)
        except OSError:
            continue
    return out


def service_report(rows, service, labels):
    """One service's verdict material from its rows: counts, the labels seen, and the rows without a label or with a
    label the service's channel table does not hold, by engine. No dial."""
    rep = {"rows": 0, "labelled": 0, "unlabelled": {}, "foreign": {}, "labels": []}
    seen = set()
    for w in rows:
        if w.get("service") not in (service, None) and w.get("world") not in (service, None):
            continue   # a row of another service in this log: that service's own log is where it is judged
        rep["rows"] += 1
        eng = str(w.get("engine") or "unnamed")
        lab = w.get("label")
        if not isinstance(lab, str) or not lab:
            rep["unlabelled"][eng] = rep["unlabelled"].get(eng, 0) + 1
        elif lab not in labels:
            rep["foreign"][eng] = rep["foreign"].get(eng, 0) + 1
        else:
            rep["labelled"] += 1
            seen.add(lab)
    rep["labels"] = sorted(seen)
    return rep


def station_report(folders, labels, since):
    """{"services": {service: service_report}, "no_folder": [service]}: folders {service: its word folder or None},
    labels {service: set of its channel table's labels}."""
    out = {"services": {}, "no_folder": []}
    for svc in sorted(folders):
        if folders[svc] is None:
            out["no_folder"].append(svc)
            continue
        out["services"][svc] = service_report(read_rows(folders[svc], since), svc, labels.get(svc, set()))
    return out


def journal_starts(text):
    """The unix times of the unit's "Started" lines in journalctl -o short-unix text."""
    out = []
    for ln in (text or "").splitlines():
        w = ln.split(None, 1)
        if len(w) == 2 and " Started " in " " + w[1]:
            try:
                out.append(float(w[0]))
            except ValueError:
                continue
    return out


def scanner_since(build_mtime, starts):
    """(unix, words): when the scanner first ran the build it runs now, the first start at or after the build was
    written; the build's own time when no start is known after it; (None, words) with no build."""
    if build_mtime is None:
        return None, "no scanner build in the checkout"
    after = sorted(t for t in starts if t >= build_mtime)
    if after:
        return after[0], "the scanner's first start on its current build"
    return build_mtime, "the scanner's current build (no start of it in the journal)"


def scanner_start(checkout=".", run=subprocess.run):
    """scanner_since for this station: its build's time and its unit's starts from the user journal."""
    try:
        mtime = os.stat(os.path.join(checkout, SCANNER_BUILD)).st_mtime
    except OSError:
        return scanner_since(None, [])
    try:
        p = run(["journalctl", "--user", "-u", SCANNER_UNIT, "-o", "short-unix", "--no-pager", "-q",
                 "--since", f"@{int(mtime) - 1}"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        starts = journal_starts(p.stdout) if p.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        starts = []
    return scanner_since(mtime, starts)


def station_side(since_s=SINCE_S, now=None, start=None):
    """This station's report, from gale-rx's own settings, tables and channel table: one JSON line. start: (unix,
    words) of scanner_start."""
    import channels
    import gale_rx
    import services
    conf = gale_rx.load_conf(gale_rx.private_dir())
    uid = gale_rx.table_owner_uid()
    tables = services.load_all(conf.get("services-dir") or None, owner_uid=uid, caller="gale-rx", quiet=True)
    chans = channels.load_all(conf.get("channels-dir") or None, owner_uid=uid)
    labels = {svc: {r["label"] for r in rows} for svc, rows in chans.items()}
    folders = {svc: gale_rx.word_folder(conf, svc) for svc in tables}
    now = time.time() if now is None else now
    since = now - since_s
    first, words = start if start is not None else scanner_start()
    if first is not None and first > since:
        since = first
        rep_from = words
    else:
        rep_from = f"the last {since_s // 3600} h"
    rep = station_report(folders, labels, since)
    rep["since_s"] = since_s
    rep["read_s"] = int(now - since)
    rep["read_from"] = rep_from
    print(json.dumps(rep))
    return 0


# ---- saga ---------------------------------------------------------------------------------------------------------

class DriverError(Exception):
    """A station that could not be read (exit 3)."""


def on_station(station, run=subprocess.run, since_s=SINCE_S):
    """The station side's report, over ssh from the station's own checkout."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station,
            f"cd {CHECKOUT} && python3 -I tools/word_label_leg.py station --since {int(since_s)}"]
    try:
        p = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise DriverError(f"{station}: the station side did not answer within 180 s") from None
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        tail = ((p.stderr or "").strip().splitlines() or ["no output"])[-1]
        raise DriverError(f"{station}: the station side gave no report (exit {p.returncode}: {tail[:200]})") from None


def judge(station, rep, out):
    """One station's verdicts: 0 pass, 1 fail, NOT_RUN when it holds no row in the time read."""
    svcs = rep.get("services") or {}
    total = sum(s.get("rows", 0) for s in svcs.values())
    hours = (rep.get("since_s") or SINCE_S) / 3600
    frm = (f"since {rep['read_from']}, {rep['read_s'] / 60:.0f} min" if rep.get("read_from") and "read_s" in rep
           else f"in the last {hours:.0f} h")
    if not total:
        out(f"{station}: not run: no ALE word row received {frm} "
            f"({', '.join(sorted(svcs)) or 'no service'} read)")
        return NOT_RUN
    rc = 0
    for svc, s in sorted(svcs.items()):
        if not s.get("rows"):
            continue
        bad = []
        if s.get("unlabelled"):
            bad.append("no label: " + ", ".join(f"{n} by {e}" for e, n in sorted(s["unlabelled"].items())))
        if s.get("foreign"):
            bad.append(f"a label {svc}'s channel table does not hold: "
                       + ", ".join(f"{n} by {e}" for e, n in sorted(s["foreign"].items())))
        if bad:
            out(f"FAIL {station}: {svc}: of {s['rows']} word row(s), {'; '.join(bad)}")
            rc = 1
        else:
            out(f"PASS {station}: {svc}: {s['rows']} word row(s) received {frm}, each with its channel's label "
                f"({', '.join(s.get('labels') or [])})")
    for svc in rep.get("no_folder") or []:
        out(f"{station}: {svc}: its table names no word log folder gale-rx can find: not read")
    return rc


def run(stations=PAIR, report=on_station, out=print, since_s=SINCE_S):
    """Both stations must hold a word row in the time read (since_s: choice 6 gives the run's own age, so no row an
    earlier run wrote is read); a station with none fails the step."""
    rc, ran, missing = 0, [], []
    for st in stations:
        out(f"== {st}: received ALE word rows carry their channel's label")
        r = judge(st, report(st, since_s=since_s), out)
        if r == NOT_RUN:
            missing.append(st)
            continue
        ran.append(st)
        rc = r or rc
    if not ran:
        out("FAIL no station received an ALE word row in the time read: the labels were checked on none")
        return 1
    if missing:
        out(f"FAIL {', '.join(missing)}: no ALE word row received in the time read: the labels were checked on "
            f"{', '.join(ran)} only, and the step needs both stations")
        return 1
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="word_label_leg", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("where", nargs="?", choices=("station",), help="this station's report, on the station")
    ap.add_argument("--since", type=int, default=SINCE_S,
                    help="seconds of word rows read: on a station its own read; on saga each station's (choice 6 gives "
                         "the age of its run)")
    a = ap.parse_args(argv)
    if a.where == "station":
        return station_side(a.since)
    try:
        rc = run(since_s=a.since)
    except DriverError as e:
        print(f"driver error: {e}")
        rc = 3
    print(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
