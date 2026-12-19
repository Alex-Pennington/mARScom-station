#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""health_export: a sanitized export of the dev-box health sampler's logs, with labeled activity intervals.

  python3 -I tools/health_export.py --out DIR \
      --s1-health FILE --s1-events FILE [--s1-keys FILE] \
      --s2-health FILE --s2-events FILE [--s2-keys FILE] [--runs-dir DIR]

Writes DIR/station-1.jsonl, DIR/station-2.jsonl, DIR/intervals.json and DIR/roles.json (id -> role). Reads files only.

Inputs, copied read-only from each station beforehand:
  --sN-health  health-<date>.jsonl, tools/health_sample.py's log (one JSON line a minute).
  --sN-events  lines "<UTC time> <event>" taken from the station controller's gale-rx.log, for the events
               send-ordered, send-done, buffer-flush-start, buffer-flush-ended, decode-start, decode-done.
               Nothing else of the log is read, so no message, address or channel reaches the export.
  --sN-keys    optional: one UTC time per line, one per keying record (the station controller's unit-keys.jsonl).
  --runs-dir   the test menu's logs of choice 6 (*YYYYMMDDTHHMMSSZ-6.log). A run starts at the time in its file name
               and ends at the file's last write. A run that ends before it starts, or lasts under a minute, is
               not a run.

Names: every distinct process name and unit name becomes an id (p01.., u01..), the same id on both stations,
numbered in sorted order of the normalized name. Digits in session scopes, browser scopes and kernel worker
names are folded away first. The name map is never written. Each id carries a coarse role (ROLES).
Samples drop per-process entries under --min-proc-s CPU seconds (0.05); every sample is kept.
A sample's "overlap" lists the interval kinds that overlap [t - dur_s, t]; a sample with none is idle.
"""

import argparse
import datetime
import glob
import json
import os
import re
import sys

MIN_PROC_S = 0.05
FETCH_GAP_S = 90        # keying records closer than this form one send interval
DECODE_MAX_S = 600      # a decode-start with no decode-done ends at the next start, or after this
KINDS = ("send", "batch_decode", "recording_move", "station_test_run")

# first match wins; matched against the normalized name
PROC_ROLES = [
    (r"^(ale-rx|ale-engine|live_110a|python3:live_110a|ale3g-decode)", "receive"),
    (r"^(m110|appc_rx|ale-link)", "modem"),
    (r"^(sdrplay|python3:(rtp_send|draws-rtp)|pipewire|wireplumber)", "radio-audio"),
    (r"^(ale-scan|ale_rlsu|python3:ale_rlsu)", "scan"),
    (r"^appliance-core", "core"),
    (r"^python3:gale_rx", "controller"),
    (r"^python3:gale_key", "keying"),
    (r"^(chromium|cage)", "kiosk-browser"),
    (r"^python3:health_sample", "sampler"),
    (r"^python3:gale-kiosk", "kiosk-browser"),
    (r"^(init|systemd|kswapd|kworker|rcu_|usb-storage|udisksd|@dbus|dbus)", "system"),
    (r"^python3:gps", "system"),
]
UNIT_ROLES = [
    (r"gale-rx-decode", "batch-decode"),
    (r"^(user:)?gale-rx\.service", "controller"),
    (r"^(user:)?(ale-engine|gale-live|sdrplay)", "receive"),
    (r"^(user:)?(ale-scan)", "scan"),
    (r"gale-rtp-send|draws-rtprecv", "radio-audio"),
    (r"^(user:)?(pipewire|wireplumber)", "radio-audio"),
    (r"appliance-core", "core"),
    (r"gale-key|gale-appa-tx", "keying"),
    (r"chromium|Chromium|gale-kiosk", "kiosk-browser"),
    (r"greybeard-health", "sampler"),
    (r"^session-", "other"),
    (r"^(user:)?(init\.scope|dbus|ssh|udisks|systemd|fwupd|gps)", "system"),
]


def norm_proc(name):
    if name.startswith("python3:import"):
        return "python3:stdin"
    name = re.sub(r"^(kworker)[^ ]*", r"\1", name)
    return re.sub(r"\d+", "N", name) if name.startswith(("rcu_", "kworker")) else name


def norm_unit(name):
    return re.sub(r"\d+", "N", name) if re.match(r"^(user:)?(session-|app-)", name) else name


def role_of(name, table):
    for pat, role in table:
        if re.search(pat, name):
            return role
    return "other"


def parse_t(s):
    s = s.strip().rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(s, fmt).replace(tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            pass
    raise ValueError("bad time")


def iso(t, ms=False):
    d = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S") + (".%03d" % (d.microsecond // 1000) if ms else "") + "Z"


def read_health(path):
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            try:
                r = json.loads(ln)
                parse_t(r["t"])
            except (ValueError, KeyError):
                continue
            out.append(r)
    return out


def read_events(path):
    ev = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            p = ln.split()
            if len(p) == 2:
                try:
                    ev.append((parse_t(p[0]), p[1]))
                except ValueError:
                    pass
    return sorted(ev)


def pair(events, start, end, kind, max_s):
    """Each `start` event to the next `end` event; an unclosed start ends at the next start or max_s."""
    out, open_t = [], None
    for t, e in events:
        if e == start:
            if open_t is not None:
                out.append((open_t, min(t, open_t + max_s)))
            open_t = t
        elif e == end and open_t is not None:
            out.append((open_t, t))
            open_t = None
    if open_t is not None:
        out.append((open_t, open_t + 1))
    return [{"kind": kind, "s": a, "e": b} for a, b in out if b >= a]


def key_intervals(path):
    ts = []
    with open(path) as f:
        for ln in f:
            if ln.strip():
                try:
                    ts.append(parse_t(ln))
                except ValueError:
                    pass
    out = []
    for t in sorted(ts):
        if out and t - out[-1]["e"] <= FETCH_GAP_S:
            out[-1]["e"] = t
            out[-1]["count"] += 1
        else:
            out.append({"kind": "send", "s": t, "e": t, "count": 1})
    return out


def run_windows(d):
    out = []
    for p in sorted(glob.glob(os.path.join(d, "*-6.log"))):
        m = re.search(r"(\d{8}T\d{6}Z)-6\.log", p)
        if not m:
            continue
        s = datetime.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
        e = os.path.getmtime(p)
        if e - s >= 60:
            out.append({"kind": "station_test_run", "s": s, "e": e})
    return out


def sample_row(r, ids):
    iv = r.get("interval_s")
    cpu = r.get("cpu")
    if not iv or cpu is None:
        return None
    ncpu = r.get("ncpu")
    temp = None
    for k, v in (r.get("temps") or {}).items():
        if "Package" in k:
            temp = v
            break
    procs, units = {}, {}
    for p in r.get("procs", []):
        if p.get("cpu_s", 0) >= MIN_PROC_S:
            i = ids["p"][norm_proc(p["name"])]
            procs[i] = round(procs.get(i, 0) + p["cpu_s"], 2)
    for u in r.get("units", []):
        i = ids["u"][norm_unit(u["unit"])]
        a = units.setdefault(i, [0.0, 0.0])
        a[0] += u["cpu_s"]
        a[1] += u.get("gone_s", 0.0)
    return {
        "t": r["t"], "dur_s": iv, "ncpu": ncpu,
        "cpu_s": round(cpu * iv, 2), "cpu_pct": round(100.0 * cpu / ncpu, 1) if ncpu else None,
        "load": r.get("load"), "pkg_temp_c": temp,
        "procs": [{"id": i, "cpu_s": s} for i, s in sorted(procs.items())],
        "units": [{"id": i, "cpu_s": round(a[0], 2), "gone_s": round(a[1], 2)} for i, a in sorted(units.items())],
    }


def build(stations, runs):
    """stations: [{health, events, keys}] in order. Returns (rows per station, intervals per station, roles)."""
    pn, un = set(), set()
    for st in stations:
        for r in st["health"]:
            pn.update(norm_proc(p["name"]) for p in r.get("procs", []))
            un.update(norm_unit(u["unit"]) for u in r.get("units", []))
    ids = {"p": {n: "p%02d" % (i + 1) for i, n in enumerate(sorted(pn))},
           "u": {n: "u%02d" % (i + 1) for i, n in enumerate(sorted(un))}}
    roles = {"procs": {ids["p"][n]: role_of(n, PROC_ROLES) for n in pn},
             "units": {ids["u"][n]: role_of(n, UNIT_ROLES) for n in un}}
    rows, ivs = [], []
    for st in stations:
        rs = [x for x in (sample_row(r, ids) for r in st["health"]) if x]
        lo = parse_t(st["health"][0]["t"]) - 61 if st["health"] else 0
        hi = parse_t(st["health"][-1]["t"]) if st["health"] else 0
        ev = st["events"]
        lab = pair(ev, "send-ordered", "send-done", "send", 120)
        if st.get("keys"):  # the controller keeps only the last hour of keys: add those no send event covers
            lab += [k for k in key_intervals(st["keys"])
                    if not any(x["s"] - 2 <= k["e"] and k["s"] <= x["e"] + 2 for x in lab)]
        lab += pair(ev, "decode-start", "decode-done", "batch_decode", DECODE_MAX_S)
        lab += pair(ev, "buffer-flush-start", "buffer-flush-ended", "recording_move", 120)
        lab += runs
        lab = sorted((x for x in lab if x["e"] >= lo and x["s"] <= hi), key=lambda x: (x["s"], x["kind"]))
        for row in rs:
            t1 = parse_t(row["t"])
            t0 = t1 - row["dur_s"]
            row["overlap"] = sorted({x["kind"] for x in lab if x["s"] <= t1 and x["e"] >= t0})
        rows.append(rs)
        ivs.append([dict({"start_utc": iso(x["s"], True), "end_utc": iso(x["e"], True), "kind": x["kind"]},
                         **({"count": x["count"]} if "count" in x else {})) for x in lab])
    return rows, ivs, roles


def write(out, rows, ivs, roles):
    os.makedirs(out, exist_ok=True)
    for n, rs in enumerate(rows, 1):
        with open(os.path.join(out, "station-%d.jsonl" % n), "w") as f:
            for r in rs:
                f.write(json.dumps(r, separators=(",", ":")) + "\n")
    with open(os.path.join(out, "roles.json"), "w") as f:
        json.dump(roles, f, indent=0, separators=(",", ":"), sort_keys=True)
        f.write("\n")
    with open(os.path.join(out, "intervals.json"), "w") as f:
        json.dump({"station-1": ivs[0], "station-2": ivs[1]}, f, indent=0, separators=(",", ":"))
        f.write("\n")


def main(argv=None):
    global MIN_PROC_S
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    for n in ("s1", "s2"):
        ap.add_argument("--%s-health" % n, required=True)
        ap.add_argument("--%s-events" % n, required=True)
        ap.add_argument("--%s-keys" % n)
    ap.add_argument("--runs-dir")
    ap.add_argument("--min-proc-s", type=float, default=MIN_PROC_S)
    a = ap.parse_args(argv)
    MIN_PROC_S = a.min_proc_s
    sts = [{"health": read_health(getattr(a, "%s_health" % n)), "events": read_events(getattr(a, "%s_events" % n)),
            "keys": getattr(a, "%s_keys" % n)} for n in ("s1", "s2")]
    rows, ivs, roles = build(sts, run_windows(a.runs_dir) if a.runs_dir else [])
    write(a.out, rows, ivs, roles)
    for n in (0, 1):
        idle = sum(1 for r in rows[n] if not r["overlap"])
        c = {k: sum(1 for x in ivs[n] if x["kind"] == k) for k in KINDS}
        print("station-%d: %d samples, %d idle, intervals %s" % (n + 1, len(rows[n]), idle, c))
    return 0


if __name__ == "__main__":
    sys.exit(main())
