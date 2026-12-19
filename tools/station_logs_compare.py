#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the ALE word logs of every dev and tester station over the last delta time, for test and engineering
(Alex, 2026-12-06: "compares all the station logs for the last delta time for all the testers/dev stations that
were active in that time frame").

  python3 -I tools/station_logs_compare.py [--since 6h] [--station NAME]... [--testers-root DIR]
                                           [--tolerance S] [--list N] [--json]

Run on saga. --since is a delta back from now: a number and m, h or d (default 24h). --station keeps only the
named stations (repeatable); without it every station is read.

The stations:
  dev      tools/fresh_station.py's STATIONS, each its own ssh alias. On the station the reader reads the worked
           service tables (/etc/greybeard-ale/services/*.json) and each one's data.word_log folder, by the core's
           rule: "<terminal>/x" is /srv/greybeard-store/greybeard-ale/<host's short name>/x, an absolute path is
           itself, a relative one is not read (it is named in the output). The day files read are
           words-YYYYMMDD.jsonl for the UTC days from the window's start to now: a word is filed under the day it
           arrives, never earlier than its "unix".
  tester   every LABEL under the testers root (tools/station_char.py's testers_root: --testers-root, else
           $GALE_TESTERS_ROOT, else ~/greybeard-testers/stations), loaded with station_char's own loader; the
           host is its access.ssh_host. The reader reads ~/ale-scan/ale-scan.log and ale-scan.log.1
           (deploy/tester-scan/run.sh): the JSON lines in it are ale-scan's words, the rest is skipped.
Every ssh runs with station_char's options (BatchMode=yes), as the station's own user. This file is sent on the
ssh stdin and run there as `python3 -I - reader ARGS`: the words inside the window are picked on the station and
only their unix, khz, sinad, type, chars, word and service come back. Nothing is written anywhere, here or there,
and no log is copied whole.

A station is
  active       it has words in the window;
  quiet        no word, but a log it reads was written in the window (counted active: it was running);
  idle         reachable, and nothing it reads was written in the window;
  unreachable  ssh failed (exit 255 or a timeout);
  failed       the profile was refused or the reader failed.
Only active and quiet stations are compared. An unreachable or failed station is reported, never fatal.

The comparison:
  per station  words, channels (distinct khz), stations heard (distinct TIS/TWAS addresses), SINAD min/median/max,
               its words no other station heard, and its repeats (below);
  shared       the same transmission heard by two or more stations: words of one channel ("khz" to the Hz) whose
               start ("unix") is within --tolerance (default 0.196 s, half a word, as tools/merge_records.py has it)
               of the first word of the group, one word per station. A second word of the same station inside the
               group joins it and is counted as a repeat of that station: a log two receivers write (Gangleri's
               scanner and its controller's FT-897D) shows them here. Each station's SINAD side by side, and whether the
               stations decoded the same word. Per pair: the words both heard and the median SINAD difference;
  only here    the addresses each station heard that no other station heard in the window.
The output names calls (it is for us, on saga; Alex 2026-12-01, station reads allowed). Never write it into a repo.

Exit: 0 report printed; 1 no station could be read (every one unreachable or failed); 2 bad use.
"""
import argparse
import json
import os
import re
import shlex
import statistics
import subprocess
import sys
import time

SLOT_S = 0.196            # half a word: tools/merge_records.py's SLOT_S
DEFAULT_SINCE = "24h"
DEFAULT_LIST = 20
SSH_TIMEOUT_S = 180
STORE = "/srv/greybeard-store"            # tools/fresh_station.py's STORE_ROOT
SERVICES_DIR = "/etc/greybeard-ale/services"
TESTER_LOGS = ("ale-scan/ale-scan.log.1", "ale-scan/ale-scan.log")   # in the station user's home, oldest first
CONCLUSIONS = ("TIS", "TWAS")              # the words that carry the sender's address (tools/scan_summary.py)
UNITS = {"m": 60, "h": 3600, "d": 86400}
ACTIVE = ("active", "quiet")


# ------------------------------------------------------------------ window

def parse_delta(text):
    """Seconds of a delta: a number and m, h or d ("6h", "90m", "1.5d"). ValueError otherwise."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", (text or "").strip())
    if not m or float(m.group(1)) <= 0:
        raise ValueError(f"not a delta: {text!r} (a number above 0 and m, h or d)")
    return float(m.group(1)) * UNITS[m.group(2)]


def window(delta_s, now):
    """(since, until) in unix seconds."""
    return now - delta_s, now


def days(since, until):
    """The UTC days YYYYMMDD from since's day to until's, in order."""
    out, t = [], since
    last = time.strftime("%Y%m%d", time.gmtime(until))
    while True:
        d = time.strftime("%Y%m%d", time.gmtime(t))
        out.append(d)
        if d >= last:
            return out
        t += 86400


def in_window(line, since, until):
    """The word of a log line, or None: a JSON object with a "type" and a numeric "unix" in [since, until]."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        w = json.loads(line)
    except ValueError:
        return None
    if not isinstance(w, dict) or "type" not in w:
        return None
    t, khz = w.get("unix"), w.get("khz")
    if not isinstance(t, (int, float)) or not isinstance(khz, (int, float)) or not since <= t <= until:
        return None
    sinad = w.get("sinad")
    return [float(t), float(khz), float(sinad) if isinstance(sinad, (int, float)) else None,
            w.get("type"), w.get("chars"), w.get("word"), w.get("service") or w.get("world")]


# ------------------------------------------------------------------ the reader, run on the station

def word_folders(services_dir, store, terminal):
    """[(service, folder or None, why)] for each worked service table in services_dir."""
    out = []
    try:
        names = sorted(n for n in os.listdir(services_dir) if n.endswith(".json") and not n.startswith("."))
    except OSError as e:
        return [(None, None, f"services dir not readable: {e.strerror or e}")]
    for n in names:
        try:
            with open(os.path.join(services_dir, n)) as f:
                t = json.load(f)
        except (OSError, ValueError) as e:
            out.append((n[:-5], None, f"table not read: {e.__class__.__name__}"))
            continue
        if not isinstance(t, dict) or t.get("worked") is not True:
            continue
        place = (t.get("data") or {}).get("word_log")
        name = t.get("service") or n[:-5]
        if not isinstance(place, str) or not place:
            out.append((name, None, "no data.word_log"))
        elif place == "<terminal>" or place.startswith("<terminal>/"):
            out.append((name, os.path.normpath(os.path.join(store, "greybeard-ale", terminal,
                                                            place[len("<terminal>/"):])), ""))
        elif os.path.isabs(place):
            out.append((name, place, ""))
        else:
            out.append((name, None, "relative data.word_log, not read"))
    return out


def read_file(path, since, until, words, stat):
    """The words of path in the window, appended to words; stat counts files, lines and the newest mtime."""
    try:
        st = os.stat(path)
    except OSError:
        return
    stat["files"] += 1
    stat["newest"] = max(stat["newest"] or 0, st.st_mtime)
    if st.st_mtime < since:
        return   # nothing written in the window: every line in it arrived before since
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            stat["lines"] += 1
            w = in_window(line, since, until)
            if w is not None:
                words.append(w)


def reader(args):
    """The station side: one JSON object on stdout."""
    since, until = float(args["since"]), float(args["until"])
    words, logs = [], []
    if args["kind"] == "dev":
        terminal = args.get("terminal") or os.uname().nodename.split(".")[0]
        for service, folder, why in word_folders(args.get("services_dir") or SERVICES_DIR,
                                                 args.get("store") or STORE, terminal):
            stat = {"log": service, "files": 0, "lines": 0, "newest": None, "note": why}
            if folder:
                for d in days(since, until):
                    read_file(os.path.join(folder, f"words-{d}.jsonl"), since, until, words, stat)
            logs.append(stat)
    else:
        home = args.get("home") or os.path.expanduser("~")
        stat = {"log": "ale-scan.log", "files": 0, "lines": 0, "newest": None, "note": ""}
        for rel in TESTER_LOGS:
            read_file(os.path.join(home, rel), since, until, words, stat)
        if not stat["files"]:
            stat["note"] = "no ale-scan.log"
        logs.append(stat)
    return {"ok": True, "logs": logs, "words": words}


# ------------------------------------------------------------------ the stations, on saga

def _tools():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)  # python -I adds nothing


def stations(testers_root=None, only=None):
    """[{name, kind, host, error}] for every dev and tester station, filtered to only (a set) when given."""
    _tools()
    import fresh_station   # noqa: E402  the dev stations' list
    import station_char as sc   # noqa: E402  the testers' loader and ssh options
    out = [{"name": n, "kind": "dev", "host": n, "error": None} for n in fresh_station.STATIONS]
    root = sc.testers_root(testers_root)
    try:
        labels = sorted(n for n in os.listdir(root)
                        if sc.LABEL_RE.match(n) and os.path.isdir(os.path.join(root, n)))
    except OSError:
        labels = []
    for label in labels:
        st = {"name": label, "kind": "tester", "host": None, "error": None}
        try:
            _, profile, _ = sc.load_instance(root, label)
            host = sc.get_known(profile, "access.ssh_host")
            if not host:
                st["error"] = "access.ssh_host is unknown"
            elif not sc.SSH_HOST_RE.match(host):
                st["error"] = "access.ssh_host is not an ssh alias"
            else:
                st["host"] = host
        except sc.Refused as e:
            st["error"] = f"profile refused: {e}"
        out.append(st)
    if only:
        out = [s for s in out if s["name"] in only]
    return out


def fetch(st, since, until, run=subprocess.run):
    """The reader's result for one station, with "state" and "error" set; never raises."""
    if st.get("error"):
        return {"state": "failed", "error": st["error"], "words": [], "logs": []}
    _tools()
    import station_char as sc   # noqa: E402
    args = json.dumps({"kind": st["kind"], "since": since, "until": until})
    with open(os.path.abspath(__file__), "rb") as f:
        me = f.read()
    try:
        p = run(["ssh", *sc.SSH_OPTS, st["host"], "python3 -I - reader " + shlex.quote(args)],
                input=me, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=SSH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"state": "unreachable", "error": f"no answer in {SSH_TIMEOUT_S} s", "words": [], "logs": []}
    except OSError as e:
        return {"state": "failed", "error": f"ssh did not run: {e}", "words": [], "logs": []}
    said = (p.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    if p.returncode == 255:
        return {"state": "unreachable", "error": "ssh: " + (said[-1] if said else "exit 255"), "words": [], "logs": []}
    try:
        doc = json.loads((p.stdout or b"").decode("utf-8", "replace"))
        assert p.returncode == 0 and doc.get("ok")
    except (ValueError, AssertionError, AttributeError):
        return {"state": "failed", "error": f"reader exit {p.returncode}: " + (said[-1] if said else "no output"),
                "words": [], "logs": []}
    return classify(doc, since)


def classify(doc, since):
    """doc with "state": active (words), quiet (a log written since since), else idle."""
    newest = max((l["newest"] or 0 for l in doc.get("logs", [])), default=0)
    doc["state"] = "active" if doc.get("words") else ("quiet" if newest >= since else "idle")
    doc["error"] = None
    return doc


# ------------------------------------------------------------------ the comparison

def khz_key(khz):
    return round(khz * 1000)


def sinad_stats(values):
    v = sorted(x for x in values if x is not None)
    return [round(v[0], 1), round(statistics.median(v), 1), round(v[-1], 1)] if v else None


def same_decode(entries):
    """True when every station decoded the same word: the hex "word" when all have one, else type and chars."""
    if all(e["word"] for e in entries):
        return len({e["word"] for e in entries}) == 1
    return len({(e["type"], e["chars"]) for e in entries}) == 1


def group(results, tol=SLOT_S):
    """Groups of words: per channel, in time order, a word joins the open group when it starts within tol of the
    group's first word; else it opens a new one. One word per station per group: a second word of the same
    station inside the group joins it as a repeat of that station. [{khz, unix, members: {name: word}, repeats,
    repeated_by: {name: n}}]."""
    rows = []
    for name, r in results.items():
        for w in r["words"]:
            rows.append((khz_key(w[1]), w[0], name, w))
    rows.sort(key=lambda x: (x[0], x[1], x[2]))
    groups, cur = [], None
    for key, t, name, w in rows:
        if cur is not None and cur["key"] == key and t - cur["unix"] < tol:
            if name in cur["members"]:
                cur["repeats"] += 1
                cur["repeated_by"][name] = cur["repeated_by"].get(name, 0) + 1
            else:
                cur["members"][name] = w
            continue
        cur = {"key": key, "khz": w[1], "unix": t, "members": {name: w}, "repeats": 0, "repeated_by": {}}
        groups.append(cur)
    return groups


def addresses(words):
    return {w[4].strip() for w in words if w[3] in CONCLUSIONS and isinstance(w[4], str) and w[4].strip()}


def compare(results, tol=SLOT_S):
    """The comparison of the active and quiet stations in results ({name: fetched doc})."""
    act = {n: r for n, r in results.items() if r["state"] in ACTIVE}
    groups = group(act, tol)
    per, pairs, shared = {}, {}, []
    heard = {n: addresses(r["words"]) for n, r in act.items()}
    for n, r in act.items():
        ws = r["words"]
        per[n] = {"words": len(ws), "channels": len({khz_key(w[1]) for w in ws}), "heard": len(heard[n]),
                  "sinad_db": sinad_stats(w[2] for w in ws), "only_here_words": 0, "shared_words": 0, "repeats": 0}
    for g in groups:
        for n, k in g["repeated_by"].items():
            per[n]["repeats"] += k
        names = sorted(g["members"])
        if len(names) == 1:
            per[names[0]]["only_here_words"] += 1 + g["repeats"]
            continue
        entries = [{"word": g["members"][n][5], "type": g["members"][n][3], "chars": g["members"][n][4]}
                   for n in names]
        for n in names:
            per[n]["shared_words"] += 1
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                p = pairs.setdefault(f"{a}+{b}", {"a": a, "b": b, "words": 0, "diffs": []})
                p["words"] += 1
                sa, sb = g["members"][a][2], g["members"][b][2]
                if sa is not None and sb is not None:
                    p["diffs"].append(sa - sb)
        shared.append({
            "unix": round(g["unix"], 3), "khz": g["khz"], "repeats": g["repeats"], "same_decode": same_decode(entries),
            "stations": {n: {"dt_s": round(g["members"][n][0] - g["unix"], 3), "sinad": g["members"][n][2],
                             "type": g["members"][n][3], "chars": g["members"][n][4]} for n in names}})
    for p in pairs.values():
        d = p.pop("diffs")
        p["sinad_diff_median_db"] = round(statistics.median(d), 1) if d else None
    only = {}
    for n in act:
        others = set().union(*(heard[m] for m in act if m != n)) if len(act) > 1 else set()
        only[n] = sorted(heard[n] - others)
    return {"stations": per, "shared_words": len(shared),
            "shared_differ": sum(1 for s in shared if not s["same_decode"]),
            "pairs": sorted(pairs.values(), key=lambda p: (p["a"], p["b"])), "shared": shared,
            "only_here_addresses": only}


# ------------------------------------------------------------------ output

def utc(t):
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t))


def text_report(doc, list_n=DEFAULT_LIST):
    out = [f"Station logs {utc(doc['since'])} to {utc(doc['until'])} ({doc['since_arg']}), "
           f"match tolerance {doc['tolerance_s']} s", ""]
    cmp = doc["compare"]
    out.append(f"{'station':<12} {'kind':<7} {'state':<12} {'words':>6} {'chan':>5} {'heard':>6} "
               f"{'sinad min/med/max':>18} {'shared':>7} {'only':>6} {'repeat':>7}")
    for st in doc["stations"]:
        n = st["name"]
        c = cmp["stations"].get(n)
        if c:
            s = "/".join(f"{x:g}" for x in c["sinad_db"]) if c["sinad_db"] else "-"
            out.append(f"{n:<12} {st['kind']:<7} {st['state']:<12} {c['words']:>6} {c['channels']:>5} "
                       f"{c['heard']:>6} {s:>18} {c['shared_words']:>7} {c['only_here_words']:>6} {c['repeats']:>7}")
        else:
            out.append(f"{n:<12} {st['kind']:<7} {st['state']:<12} {st['error'] or ''}")
        for l in st.get("logs") or []:
            if l.get("note"):
                out.append(f"{'':<12} {l['log']}: {l['note']}")
    out += ["", f"Shared words (heard by two or more stations): {cmp['shared_words']}"
            f" ({cmp['shared_differ']} decoded differently)"]
    for p in cmp["pairs"]:
        d = p["sinad_diff_median_db"]
        out.append(f"  {p['a']} + {p['b']}: {p['words']}" +
                   (f", SINAD median {p['a']} - {p['b']} {d:+g} dB" if d is not None else ""))
    if cmp["shared"] and list_n:
        rows = sorted(cmp["shared"], key=lambda s: -s["unix"])[:list_n]
        out += ["", f"Shared words, newest first ({len(rows)} of {cmp['shared_words']}; --list N):"]
        for s in rows:
            first = next(iter(s["stations"].values()))
            side = "  ".join(f"{n} {v['sinad'] if v['sinad'] is not None else '-'}" for n, v in s["stations"].items())
            mark = "" if s["same_decode"] else "  (decodes differ)"
            out.append(f"  {utc(s['unix'])}  {s['khz']:.3f} kHz  {first['type']} {first['chars'] or ''}  "
                       f"SINAD {side}{mark}")
    out += ["", "Addresses heard only at one station:"]
    for n, a in cmp["only_here_addresses"].items():
        out.append(f"  {n}: {len(a)}" + (f": {' '.join(a)}" if a else ""))
    return "\n".join(out)


def run(a, now=None, fetcher=fetch, station_list=None):
    """The whole run: (exit code, doc)."""
    delta = parse_delta(a.since)
    since, until = window(delta, time.time() if now is None else now)
    sts = station_list if station_list is not None else stations(a.testers_root, set(a.station or ()) or None)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, len(sts))) as ex:
        got = list(ex.map(lambda s: fetcher(s, since, until), sts))
    results = {s["name"]: r for s, r in zip(sts, got)}
    doc = {"since": since, "until": until, "since_arg": a.since, "tolerance_s": a.tolerance,
           "stations": [{"name": s["name"], "kind": s["kind"], "state": r["state"], "error": r.get("error"),
                         "logs": r.get("logs") or []} for s, r in zip(sts, got)],
           "compare": compare(results, a.tolerance)}
    readable = [r for r in got if r["state"] not in ("unreachable", "failed")]
    return (0 if readable else 1), doc


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["reader"]:   # the station side, sent on the ssh stdin
        json.dump(reader(json.loads(argv[1])), sys.stdout, separators=(",", ":"))
        return 0
    ap = argparse.ArgumentParser(prog="station_logs_compare.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", default=DEFAULT_SINCE, help="delta back from now: N and m, h or d (default %(default)s)")
    ap.add_argument("--station", action="append", metavar="NAME", help="only this station (repeatable)")
    ap.add_argument("--testers-root", help="the testers root (default station_char's)")
    ap.add_argument("--tolerance", type=float, default=SLOT_S, help="match tolerance, s (default %(default)s)")
    ap.add_argument("--list", type=int, default=DEFAULT_LIST, help="shared words listed (default %(default)s)")
    ap.add_argument("--json", action="store_true", help="the machine form")
    try:
        a = ap.parse_args(argv)
        parse_delta(a.since)
        if not 0 < a.tolerance < 10 or a.list < 0:
            raise ValueError("--tolerance above 0 and under 10 s, --list 0 or more")
    except SystemExit as x:
        return 0 if x.code == 0 else 2
    except ValueError as e:
        print(f"station_logs_compare: {e}", file=sys.stderr)
        return 2
    if a.station:
        known = {s["name"] for s in stations(a.testers_root)}
        bad = sorted(set(a.station) - known)
        if bad:
            print(f"station_logs_compare: no station {', '.join(bad)} (known: {', '.join(sorted(known))})",
                  file=sys.stderr)
            return 2
    rc, doc = run(a)
    if a.json:
        print(json.dumps(doc, indent=1))
    else:
        print(text_report(doc, a.list))
    return rc


if __name__ == "__main__":
    sys.exit(main())
