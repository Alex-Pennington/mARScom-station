#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The scanner's scan set, built from the service tables (Data link; docs/station-controller.md,
"The scanner"). The station controller and the scanner's launcher both build it here, so the two
cannot differ.

  scan_set.py build   --station-dir DIR [--services-dir D] [--now UNIX]   the plan to scan now
  scan_set.py folders --station-dir DIR [--services-dir D] [--store ROOT] each service's folders
  scan_set.py on      --station-dir DIR [--services-dir D]                the services on
  scan_set.py base    --station-dir DIR [--services-dir D]                the base service

`folders` prints one tab-separated line per worked service: service, word_log, captures, spool,
store, fallback, overflow (1: its windows may go to the overflow engine and the spool), the
identity file the scanner shows (its table's identity_file, when listen_only_without_call; "-"
otherwise) and its scan plan ("-" for a net schedule).

The scan set is every channel of each service that is worked (its table) and on (the operator's
list, kept by the controller in DIR/local/scan/services-on, one name a line; with no file, every
worked service is on). Each service's channels come from its table's receive.scan_plan, a path
under DIR. At most one service's scan_plan may be a net schedule (.txt, tools/ale_schedule.py):
in its net slots its slot plan is scanned alone; in its free slots the slot plan joins the
others. The plan is merged by tools/merge_plan.py, with local-only for a table whose
overflow_engine is false, and the trim from DIR/local/scan/trim-<service> ("on": only its
channels marked auto; else, with receive.trim auto_only, trimmable).

`build` writes DIR/local/scan/scan-<hash>.plan (mode 0600: it may hold restricted frequencies)
and prints one line of key=value words: plan, mode (scan, or net for a net slot), stop (UNIX, 0:
none), scanned (comma list) and summary (no frequency). Refusals exit 2 with the reason. No
service's name is in this code: the tables say which there are.
"""
import argparse
import datetime
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import merge_plan  # noqa: E402
import services  # noqa: E402

SCAN_DIR = os.path.join("local", "scan")
ON_FILE = "services-on"
KEEP_PLANS = 4


class ScanError(Exception):
    """The scan set cannot be built; the message carries no frequency."""


def scan_dir(station_dir):
    return os.path.join(station_dir, SCAN_DIR)


def worked(tables):
    return [s for s in sorted(tables) if tables[s]["worked"]]


def base_service(tables):
    """The worked service whose folders take a channel the plans name no service for (the net
    schedule's slot plans), and the only one whose windows may go to the overflow engine and the
    spool, which are one each: the service with the net schedule, else the first whose table
    allows the overflow engine, else the first worked. Fixed by the tables, not by the operator's
    list, so the launch's folders hold for every list. None with no worked service."""
    w = worked(tables)
    for pick in (lambda s: tables[s]["receive"]["scan_plan"].endswith(".txt"),
                 lambda s: tables[s]["receive"]["overflow_engine"], lambda s: True):
        found = [s for s in w if pick(s)]
        if found:
            return found[0]
    return None


def overflow_ok(tables, s):
    """True when service s's windows may go to the overflow engine and the spool: its table allows
    it and it is the base service (one spool, one overflow engine: no service's visits in
    another's spool)."""
    return bool(tables[s]["receive"]["overflow_engine"]) and s == base_service(tables)


def read_on(tables, station_dir):
    """The services on: the operator's list as the controller keeps it, cut to the worked
    services with a table; with no list, every worked service."""
    path = os.path.join(scan_dir(station_dir), ON_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            names = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    except FileNotFoundError:
        return worked(tables)
    return [s for s in worked(tables) if s in names]


def write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def check_on(tables, names):
    """The list as given, checked: every name has a table and is worked, and one at least is
    left. Raises ScanError naming the rule."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ScanError("on is a list of service names")
    for n in names:
        if n not in tables:
            shown = n if services.NAME_RE.match(n) else "(not a service name)"
            raise ScanError(f"no table for service `{shown}`")
        if not tables[n]["worked"]:
            raise ScanError(f"service {n} is not worked on this station (its table)")
    if not names:
        raise ScanError("at least one service must be scanned")
    return sorted(set(names))


def write_on(station_dir, names):
    write_private(os.path.join(scan_dir(station_dir), ON_FILE), "".join(n + "\n" for n in names))


def trim_on(station_dir, service):
    try:
        with open(os.path.join(scan_dir(station_dir), "trim-" + service), encoding="utf-8") as f:
            return f.read().split()[:1] == ["on"]
    except OSError:
        return False


def write_trim(station_dir, service, on):
    write_private(os.path.join(scan_dir(station_dir), "trim-" + service), "on\n" if on else "off\n")


def under_station(station_dir, rel, what):
    """rel resolved under station_dir; refused when it leads out of it."""
    root = os.path.realpath(station_dir)
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + os.sep):
        raise ScanError(f"{what} leads out of the station directory")
    return path


def slot_now(schedule, station_dir, now):
    """(plan path, mode, stop UNIX) of the schedule's slot at now."""
    import ale_schedule
    try:
        slots = ale_schedule.load(schedule)
    except (OSError, ValueError, IndexError):
        raise ScanError(f"the net schedule {os.path.basename(schedule)} is unreadable") from None
    if not slots:
        raise ScanError(f"the net schedule {os.path.basename(schedule)} has no slots")
    (_, plan, mode, _), stop = ale_schedule.current(slots, datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
    return under_station(station_dir, plan, "a slot's plan"), mode, int(stop.timestamp())


def check_channels(plans, channel_tables):
    """Each labelled chan line of a service's plan must be a row of that service's channel table of
    record (tools/channels.py), its label with its dial within 50 Hz. A service with no channel
    file is not checked (stage 1's places, one release). Raises ScanError naming the label."""
    import channels
    for p in plans:
        s = p["service"]
        if s not in channel_tables:
            continue
        for hz, (label, _) in p["chan"].items():
            if label == merge_plan.NO_LABEL:
                continue
            if channels.find(channel_tables, s, label) is None:
                raise ScanError(f"channel `{label}` of {s}'s scan plan is not in the channel table")
            if channels.find(channel_tables, s, label, hz) is None:
                raise ScanError(f"channel `{label}` of {s}'s scan plan has another dial than the channel table's")


def load_channels(owner_uid=0):
    """The channel table of record when its directory is there, else {} (nothing checked)."""
    import channels
    d = os.environ.get(channels.DIR_ENV) or channels.DEFAULT_DIR
    return channels.load_all(d, owner_uid=owner_uid) if os.path.isdir(d) else {}


def receiver_plan(table, station_dir):
    """Use the same default for launcher starts and controller rescans. Keep custom plans."""
    plan = table["receive"]["scan_plan"]
    if (plan == "plans/amateur/hfn" and table["service"] == "amateur"
            and os.path.isfile(os.path.join(station_dir, "scripts", "rtlsdr.enabled"))):
        return "plans/amateur/hfn-rtlsdr"
    return plan


def build(tables, station_dir, on=None, now=None, channel_tables=None):
    """The scan set now, written: {"plan", "mode", "stop", "scanned", "summary"}. Raises ScanError.
    channel_tables: the channel table of record ({service: rows}); None: none is checked."""
    on = read_on(tables, station_dir) if on is None else on
    on = [s for s in worked(tables) if s in on]
    if not on:
        raise ScanError("at least one service must be scanned")
    now = now if now is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    sched = [s for s in on if tables[s]["receive"]["scan_plan"].endswith(".txt")]
    if len(sched) > 1:
        raise ScanError("two services have a net schedule: " + ", ".join(sched))
    mode, stop, plans = "scan", 0, []
    for s in on:
        path = under_station(station_dir, receiver_plan(tables[s], station_dir), f"service {s}'s scan_plan")
        if s in sched:
            path, slot_mode, stop = slot_now(path, station_dir, now)
            if slot_mode == "net":
                mode, plans = "net", [(s, path)]
                break
        plans.append((s, path))
    names = [s for s, _ in plans]
    local_only = [s for s in names if not overflow_ok(tables, s)]
    auto_only = [s for s in names if tables[s]["receive"]["trim"] and trim_on(station_dir, s)]
    trimmable = [s for s in names if tables[s]["receive"]["trim"] and s not in auto_only]
    try:
        read = [merge_plan.read_plan(p, s) for s, p in plans]
        check_channels(read, channel_tables or {})
        lines, summary = merge_plan.merge(read, local_only, trimmable, auto_only)
    except merge_plan.PlanError as e:
        raise ScanError(str(e)) from None
    text = "\n".join(lines) + "\n"
    d = scan_dir(station_dir)
    out = os.path.join(d, "scan-" + hashlib.sha256(text.encode()).hexdigest()[:12] + ".plan")
    os.makedirs(d, mode=0o700, exist_ok=True)
    if not os.path.exists(out):
        merge_plan.write_plan(lines, out)
    prune(d, keep=out)
    return {"plan": out, "mode": mode, "stop": stop, "scanned": names, "summary": summary}


TRW_MS = 392.0     # the redundant word, Trw (MIL-STD-188-141B Table A-XV)
TS_MAX_MS = 50000  # the maximum scan period, Ts max (Table A-XV): the longest scanning call


def scan_call_ms(table, station_dir):
    """(Tsc in ms, why): the scanning call a call to a station of this service's network opens with
    (MIL-STD-188-141B A.5.5.3.1). The network's scan set is the service's scan plan, and it scans when
    that plan carries a scan_rate line; then Tsc is 2 Trw for each channel of the plan, and never under
    one scan period, Ts = C / rate (Table A-XV, Tsc >= Ts), at most Ts max. (0, why) when the plan
    gives no scan rate (a single-channel call, Tsc = 0, Annex B), is a net schedule, or cannot be read."""
    rel = table["receive"]["scan_plan"]
    s = table["service"]
    if rel.endswith(".txt"):
        return 0, f"service {s}'s scan plan is a net schedule: single-channel calls"
    try:
        p = merge_plan.read_plan(under_station(station_dir, rel, f"service {s}'s scan_plan"), s)
    except (ScanError, merge_plan.PlanError) as e:
        return 0, f"service {s}'s scan plan: {e}"
    if not p["scan_rate"]:
        return 0, f"service {s}'s scan plan gives no scan_rate: single-channel calls"
    c = len(set(p["dials"]))
    return min(TS_MAX_MS, max(c * 2 * TRW_MS, c / p["scan_rate"] * 1000.0)), None


def prune(d, keep):
    """Keep the newest KEEP_PLANS built plans (and keep), so a plan the scanner runs is there."""
    built = sorted((p for p in os.listdir(d) if p.startswith("scan-") and p.endswith(".plan")),
                   key=lambda p: os.path.getmtime(os.path.join(d, p)), reverse=True)
    for p in built[KEEP_PLANS:]:
        if os.path.join(d, p) != keep:
            try:
                os.unlink(os.path.join(d, p))
            except OSError:
                pass


def dial_services(tables, station_dir):
    """{dial Hz: {service, ...}} from every worked service's scan plan (a net schedule's: every
    slot plan it names). For placing a row from before services by its dial."""
    out = {}

    def add(path, s):
        try:
            p = merge_plan.read_plan(path, s)
        except merge_plan.PlanError:
            return
        for hz in p["dials"]:
            out.setdefault(hz, set()).add(s)
    for s in worked(tables):
        try:
            path = under_station(station_dir, receiver_plan(tables[s], station_dir), f"service {s}'s scan_plan")
        except ScanError:
            continue
        if path.endswith(".txt"):
            import ale_schedule
            try:
                slots = ale_schedule.load(path)
            except (OSError, ValueError, IndexError):
                continue
            for plan in {sl[1] for sl in slots}:
                try:
                    add(under_station(station_dir, plan, "a slot's plan"), s)
                except ScanError:
                    pass
        else:
            add(path, s)
    return out


def folders(tables, station_dir, store):
    """[(service, {word_log, captures, spool, store, fallback})] for each worked service:
    <terminal> becomes the store root, and a relative path is under local/ (relative to DIR,
    where the launchers run)."""
    local = "local"  # relative to the station directory, where the launchers run
    out = []
    for s in worked(tables):
        f = {}
        for k, v in tables[s]["data"].items():
            if v.startswith("<terminal>"):
                v = store.rstrip("/") + v[len("<terminal>"):]
            elif not os.path.isabs(v):
                v = os.path.join(local, v)
            f[k] = os.path.normpath(v)
        out.append((s, f))
    return out


def main(argv=None, owner_uid=0):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("build", "folders", "on", "base"))
    ap.add_argument("--station-dir", required=True)
    ap.add_argument("--services-dir")
    ap.add_argument("--store", default="/srv/greybeard-store")
    ap.add_argument("--now", type=float)
    a = ap.parse_args(argv)
    tables = services.load_all(a.services_dir, owner_uid=owner_uid, caller="scan-set", quiet=True)
    for name, why in services.refused():
        print(f"scan_set: service table {name} refused: {why}", file=sys.stderr)
    try:
        if a.command == "on":
            print(",".join(read_on(tables, a.station_dir)))
        elif a.command == "base":
            print(base_service(tables) or "")
        elif a.command == "folders":
            local = "local"
            for s, f in folders(tables, a.station_dir, a.store):
                t = tables[s]
                idf = t["keying"]["identity_file"]
                ident = os.path.normpath(os.path.join(local, idf)) if idf and t["keying"]["listen_only_without_call"] else "-"
                plan = receiver_plan(t, a.station_dir)
                plan = "-" if plan.endswith(".txt") else under_station(a.station_dir, plan, f"service {s}'s scan_plan")
                print("\t".join([s] + [f[k] for k in ("word_log", "captures", "spool", "store", "fallback")]
                                 + ["1" if overflow_ok(tables, s) else "0", ident, plan]))
        else:
            r = build(tables, a.station_dir, now=a.now, channel_tables=load_channels(owner_uid))
            print(f"plan={r['plan']} mode={r['mode']} stop={r['stop']} scanned={','.join(r['scanned'])}")
            print(r["summary"], file=sys.stderr)
    except ScanError as e:
        print(f"scan_set: refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(owner_uid=int(os.environ.get("GREYBEARD_SERVICES_OWNER_UID", "0"))))
