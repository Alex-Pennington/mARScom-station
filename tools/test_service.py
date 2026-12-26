#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A test service brought onto a station for one of choice 6's steps, and taken out again (Alex, 2026-12-07: "All
services are templates with different values; tests needing several services use AMARS, AFMARS, ARS"; "if the test
harness needs to change setup files for a new service that's fine").

Shared by the scan services step (tools/scan_services_leg.py) and the LQA step (tools/lqa_service_leg.py). The test
service is one of the template's fixtures (tests/make_test_services.py), made receive and scan only (test_table), and
installed through the station's table path as the deploy installs a table: its table and channel table by sudo -n
install root:root 0644, checked by the station's loader and the core's --check-services, then the readers restarted.
Before the install the station's service tables, channel tables and scan folder are snapshotted file by file
(sha256) into the step's folder, local/scan-services-test, which is also the marker a later run finds; the remove
takes out only what the install put in place, and the settle compares every file with the snapshot before the folder
goes. No reply from the station carries a value from a table or a plan: names of files, services and labels, and
counts.

take_from (the LQA step): the test service's channels are not the fixture's made-up dials but some of a service's own
channel table rows on the station (never the labels it is told to leave), so the scanner scans it on real dials the
station already works. The dials are read on the station and never leave it. The test service must sort before that
service by name: the merged plan gives a dial two services hold to the first (tools/merge_plan.py), so the test service
holds them while it is on, and they go back when it is taken out.
"""
import base64
import json
import os
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

# The test services: the template's fixtures (tests/make_test_services.py), and the step's own folder on the station,
# relative to its station directory: the test plan, the snapshot of what the station held, and its marker.
FIXTURES = os.path.join(REPO, "tests", "fixtures", "test-services", "plans")
TEST_DIR = "local/scan-services-test"
SERVICES_DIR = "/etc/greybeard-ale/services"   # the deploy map's places for the tables (deploy/stations/*.map)
CHANNELS_DIR = "/etc/greybeard-ale/channels"
RESTART_UNITS = ("gale-rx.service", "appliance-core.service")   # the readers that must load the test table
# The scanner, the station user's own unit: ale-scan scans only the services it was started with (its launcher passes
# --services, the worked services' folders made at its start; src/ale_scan.cpp load_plan refuses a plan naming any
# other). After the install it is not restarted: turning the test service on at the kiosk must reach the scanner
# through the product (the controller restarts the scanner, tools/scan_driver.py). On removal leg_scan checks its state.
SCANNER_UNITS = ("ale-scan.service",)
RESTART_S = 60            # the core and the controller back after a restart, and the kiosk home
TAKE_LABEL_PREFIX = "Q"    # a taken row's label in the test service's channel table: Q is never issued


def test_table(name, table):
    """A test service's table made receive and scan only: it never keys (transmit false, so every key is refused as
    "only receives"), answers nothing (no automatic mode), is no Step 0 service, has no identity and no park channel
    (the transceiver is never moved for it), and its scan plan and data folders are under the step's own folder in
    the station's local/, never in the store. Raises ValueError when the loader refuses it or a channel could key."""
    import services
    t = json.loads(json.dumps(table))
    t["transmit"] = False
    t["keying"].pop("step0_bench", None)
    t["keying"]["identity_file"] = None
    t["messages"]["automatic_modes"] = []
    t["receive"].update(scan_plan=f"{TEST_DIR}/{name}.plan", schedule_source=None, park_channel=None,
                        overflow_engine=False, trim=None)
    t["data"] = {k: f"{os.path.basename(TEST_DIR)}/{name}/{k}" for k in ("word_log", "captures", "spool", "store",
                                                                        "fallback")}
    try:
        services._parse(json.dumps(t).encode(), name, "scan_services_leg")
    except services.Refused as e:
        raise ValueError(f"the test table {name} is refused: {e}") from None
    return t


def keys_off(table, chans):
    """[] when the table refuses a key on every one of its channels, else the labels it would key on."""
    import services
    return [c["label"] for c in chans if services.key_refusal(table, c["dial_hz"]) is None]


def test_candidates(fixtures=None):
    """The test services, from the template's fixtures (tests/make_test_services.py writes them): [{name, table,
    channels, body}], each table made receive only (test_table), its plan's window and chan lines as body. Sorted by
    name; the station takes the first it has no table of. Raises ValueError when one would key."""
    import services  # noqa: F401  (test_table and keys_off use the loader)
    root = fixtures or FIXTURES
    out = []
    for fn in sorted(os.listdir(os.path.join(root, "services"))):
        if not fn.endswith(".json"):
            continue
        name = fn[:-len(".json")]
        with open(os.path.join(root, "services", fn), encoding="utf-8") as f:
            table = test_table(name, json.load(f))
        with open(os.path.join(root, "channels", fn), encoding="utf-8") as f:
            chans_text = f.read()
        bad = keys_off(table, json.loads(chans_text)["channels"])
        if bad:
            raise ValueError(f"the test table {name} would key on {', '.join(bad)}")
        with open(os.path.join(root, name, "plan"), encoding="utf-8") as f:
            body = "".join(ln for ln in f if ln.split()[:1] in (["window"], ["chan"]))
        out.append({"name": name, "table": json.dumps(table, indent=2) + "\n", "channels": chans_text, "body": body})
    return out

# Run on the station (python3 -I -), as the user the ssh lands as, with its data in the script's own text. Ops:
#   probe    read only: is the step's folder there (a run that did not finish), and which test service it holds.
#   install  the first candidate the station has no table of, whose plan merges with the plans of the services on
#            (the receiver lines taken from theirs): the snapshot first (every file in the services and channel
#            table directories and the scan folder, by sha256, and a copy of each built plan), into the step's folder,
#            which is the marker a later run finds; then its plan in that folder, its table and channel table through
#            sudo -n install root:root 0644 (the deploy's way), the station's own loader and the core's own
#            --check-services on the directory (anything refused: taken out again, nothing restarted), then the
#            readers (gale-rx and the core) restarted and waited for; the scanner is not (see SCANNER_UNITS).
#   remove   each file the install put in place taken out (only while it is byte for byte what was installed), and
#            the readers restarted when the install had restarted them, and the scanner checked.
#   settle   the built plans put back as the snapshot held them (the test's own builds taken away, a plan they pruned
#            put back from its copy), every file compared with the snapshot; only when all match is the step's folder
#            removed.
# No reply carries a value from a table or a plan: names of files and services, and counts.
# Sent verbatim in the three isolated station scripts. Read before restarting gale-rx,
# while its scanner poll is still available (the scanner may restrict its socket to gale-rx).
import station_files as sf

LEG_SCAN_PY = sf.bundled_resolver().decode() + r'''
import json, os, socket, subprocess, time

def leg_scan_state():
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect("/run/gale-rx/control.sock")
            sock.sendall(b'{"cmd":"scan_status"}\n')
            reply = json.loads(sock.makefile("rb").readline(1 << 20))
        for rx in reply.get("receivers", []):
            sc = rx.get("scanner") or {}
            if rx.get("reachable") and not sc.get("stale"):
                return sc.get("state")
    except (OSError, ValueError):
        pass
    return None

def leg_scan(scan, live=True):
    root = os.path.dirname(os.path.dirname(scan))
    try:
        launcher = sf.resolve("scripts/ale_scan_gangleri.sh", root)
    except FileNotFoundError:
        if not os.path.isdir(scan):
            return ""  # station has no scanner
        launcher = None
    if not os.path.isdir(scan):
        os.makedirs(scan, mode=0o700, exist_ok=True)
    unit = "ale-scan.service"
    base = ["systemctl", "--user"]
    restart = True
    if live:
        show = subprocess.run(base + ["show", "-p", "ActiveState", "-p",
                              "ActiveEnterTimestampMonotonic", unit], capture_output=True, text=True, timeout=5)
        props = dict(line.split("=", 1) for line in show.stdout.splitlines() if "=" in line)
        if show.returncode or not props.get("ActiveState"):
            return "cannot read ale-scan.service state"
        if props.get("ActiveState") in ("active", "activating", "reloading"):
            state = leg_scan_state()
            if not state:
                time.sleep(2)  # scan_driver.POLL_S, as in --fresh
                state = leg_scan_state()
            # An unknown poll alone is no reason to interrupt an active unit.
            restart = bool(state and state != "scan")
            # Match deploy_station.unit_start even if the clock was set after boot.
            mono = props.get("ActiveEnterTimestampMonotonic", "0")
            if mono.isdigit() and int(mono):
                start = time.time() - (time.monotonic() - int(mono) / 1e6)
                for path in (os.path.join(root, "build/ale-scan"), launcher):
                    if path and os.path.isfile(path) and os.path.getmtime(path) > start:
                        restart = True
    if not os.path.lexists(os.path.join(scan, "wwv-off")):
        try:
            if restart:
                with open(os.path.join(scan, "wwv-defer-once"), "w") as f:
                    f.write("30 leg\n")
            else:
                # The scanner measures the 30 minutes from this request's mtime.
                with open(os.path.join(scan, "wwv-defer-leg"), "w"):
                    pass
        except OSError:
            return "cannot defer WWV"
    if restart and live:
        subprocess.run(base + ["reset-failed", unit], capture_output=True, timeout=5)
        if subprocess.run(base + ["restart", unit], capture_output=True, timeout=60).returncode:
            held = subprocess.run(base + ["show", "-p", "Result", "-p", "ActiveState", unit],
                                  capture_output=True, text=True, timeout=5)
            return "ale-scan.service did not restart: " + " ".join(held.stdout.split())
    return ""
'''

TESTSVC_PY = LEG_SCAN_PY + r'''
import base64, hashlib, json, os, shutil, socket, subprocess, sys, time
A = json.loads(base64.b64decode("__ARGS__"))
X = os.path.expanduser
STATION = X(A["station_dir"])
sys.path.insert(0, X(A["tools_dir"]))
import merge_plan, qrg_plan, scan_set, services
SDIR, CDIR, SUDO = A["services_dir"], A["channels_dir"], A["sudo"]
MARK = os.path.join(STATION, A["test_dir"])
STATE, BEFORE = os.path.join(MARK, "state.json"), os.path.join(MARK, "scan-before")
SCAN = scan_set.scan_dir(STATION)
def say(**k):
    print(json.dumps(k)); sys.exit(0)
def run(argv, **kw):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=kw.pop("timeout", 60), **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, type(e).__name__
    return r.returncode, (r.stderr or r.stdout).strip()[-300:]
def sha(p):
    try:
        with open(p, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except PermissionError:
        r = subprocess.run(SUDO + ["sha256sum", "--", p], capture_output=True, text=True)
        w = r.stdout.split()
        return w[0] if r.returncode == 0 and w else "unreadable"
# Run switches in the scan folder, owned by the run (tools/wwv_hold.py writes wwv-off, --fresh and the deploy leave
# wwv-defer-once, the scanner's start takes it): never station state, so neither the snapshot nor its comparison counts them.
SWITCHES = ("wwv-off", "wwv-defer-once", "wwv-defer-leg")
def listing(d):
    if not os.path.isdir(d):
        return None
    out = {}
    for n in sorted(os.listdir(d)):
        if n in SWITCHES:
            continue
        p = os.path.join(d, n)
        out[n] = "link" if os.path.islink(p) else "dir" if os.path.isdir(p) else sha(p)
    return out
def snapshot():
    return {"services": listing(SDIR), "channels": listing(CDIR), "scan": listing(SCAN)}
def built(n):
    return n.startswith("scan-") and n.endswith(".plan")
def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
def save_state(st):
    tmp = STATE + ".part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)
def write(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
def tables():
    t = services.load_all(SDIR, owner_uid=services.trusted_uid(0), caller="scan-services-test", quiet=True)
    return t, sorted(n for n, _ in services.refused())
def user_scope(u):
    # appliance-core is a user unit on a station set up by scripts/install.sh, a system unit on a deployed one
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return run(["systemctl", "cat", u])[0] != 0
def ready():
    end, why = time.time() + A["wait_s"], ""
    while True:
        why = ""
        for u in A["ready"].get("units", []):
            if run(["systemctl"] + (["--user"] if user_scope(u) else []) + ["is-active", "--quiet", u])[0]:
                why = f"{u} is not active"
        for u in A["ready"].get("user_units", []):
            if run(["systemctl", "--user", "is-active", "--quiet", u])[0]:
                why = f"{u} is not active"
        s = A["ready"].get("socket")
        if not why and s and not os.path.exists(s):
            why = "the controller's control socket is not there"
        port = A["ready"].get("port")
        if not why and port:
            try:
                socket.create_connection(("127.0.0.1", port), 2).close()
            except OSError:
                why = "the core's port does not answer"
        if not why or time.time() >= end:
            return why
        time.sleep(1)
def user_units(extra=()):
    """The user units to restart: the op's, then those the install restarted for its step (state.json)."""
    if not A.get("units_live", True):
        return list(A["restart_user"])
    return list(A["restart_user"]) + [u for u in extra if u not in A["restart_user"]]
def restart_unit(u, user=False):
    """One restart of u (a user unit when user). "" or why not. The harness's restarts must not be able to trip the
    unit's start limit (#202: choice 6's late steps restarted gale-rx more than its StartLimitBurst=5 in 10 min allows,
    and the removal's restart was refused with start-limit-hit): reset-failed first, which clears the unit's failed
    state and its start-rate counter. The unit's own limits are left as they are. A restart that still fails names
    what systemd holds (Result, ActiveState)."""
    user = user or user_scope(u)
    base = ["systemctl", "--user"] if user else SUDO + ["systemctl"]
    run(base + ["reset-failed", u])
    rc, err = run(base + ["restart", u])
    if not rc:
        return ""
    _, held = run(base + ["show", "-p", "Result", "-p", "ActiveState", u])
    return f"{u} did not restart: {err}; systemd holds " + (" ".join(held.split()) or "nothing readable")
def restart(extra=()):
    if A.get("defer_wwv"):
        w = leg_scan(SCAN, A.get("units_live", True))
        if w:
            return w
    for u in A["restart"]:
        w = restart_unit(u)
        if w:
            return w
    for u in user_units(extra):
        if A.get("defer_wwv") and u == "ale-scan.service":
            continue
        w = restart_unit(u, user=True)
        if w:
            return w
    w = ready()
    return f"not within {A['wait_s']} s of the restart: {w}" if w else ""
def core_check():
    if not A["core_check"]:
        return ""
    rc, pid = run(["pgrep", "-x", "-o", "appliance-core"])
    if rc or not pid.strip():
        return "the core is not running: its --check-services cannot be run"
    pid = pid.split()[0]
    try:
        exe, cwd = os.readlink(f"/proc/{pid}/exe"), os.readlink(f"/proc/{pid}/cwd")
    except OSError as e:
        return f"the core's program cannot be read ({type(e).__name__})"
    rc, err = run([exe, "--check-services", SDIR], cwd=cwd, timeout=30)
    return f"the core's --check-services refused the tables (exit {rc}): {err}" if rc else ""
def take_out(st):
    """Each installed file out, while it is what was installed. [problems]."""
    bad = []
    for dst, want in sorted(st.get("installed", {}).items()):
        if not os.path.lexists(dst):
            continue
        if sha(dst) != want:
            bad.append(f"{os.path.basename(dst)} changed since the test installed it: left in place")
            continue
        rc, err = run(SUDO + ["rm", "-f", "--", dst])
        if rc:
            bad.append(f"{os.path.basename(dst)} could not be removed: {err}")
    return bad

op = A["op"]
if op == "probe":
    st = load_state() if os.path.isdir(MARK) else None
    say(ok=True, marker=None if not os.path.isdir(MARK) else "left", service=(st or {}).get("service"))

if op == "install":
    if os.path.lexists(MARK):
        say(ok=False, touched=False, why="the step's folder from an earlier run is still there: remove it first")
    tabs, refused0 = tables()
    on = scan_set.read_on(tabs, STATION)
    plans = []
    for s in on:
        rel = tabs[s]["receive"]["scan_plan"]
        if not rel.endswith(".txt"):
            plans.append((s, scan_set.under_station(STATION, rel, f"service {s}'s scan_plan")))
    if not plans:
        say(ok=False, touched=False, why="no service on has a scan plan to take the receiver lines from")
    try:
        with open(plans[0][1], encoding="utf-8") as f:
            head = [ln.strip() for ln in f if ln.split()[:1] in (["rate"], ["bw_khz"], ["dwell"], ["scan_rate"], ["receiver"])]
        read = [merge_plan.read_plan(p, s) for s, p in plans]
    except (OSError, merge_plan.PlanError) as e:
        say(ok=False, touched=False, why=f"the scan plans of the services on cannot be read: {e}")
    take = A.get("take_from")
    rows = []
    if take:
        ts = take["service"]
        if ts not in tabs:
            say(ok=False, touched=False, why=f"no table of {ts} to take channels from")
        try:
            with open(os.path.join(CDIR, ts + ".json"), encoding="utf-8") as f:
                trows = [r for r in json.load(f)["channels"] if isinstance(r, dict)]
            tplan = merge_plan.read_plan(scan_set.under_station(STATION, tabs[ts]["receive"]["scan_plan"],
                                                                f"service {ts}'s scan_plan"), ts)
        except (OSError, ValueError, KeyError, TypeError, merge_plan.PlanError) as e:
            say(ok=False, touched=False, why=f"{ts}'s channel table or scan plan cannot be read ({type(e).__name__})")
        scanned = set(tplan["dials"])
        mine = [r for r in trows if r.get("dial_hz") in scanned and isinstance(r.get("label"), str)]
        stay = [r["label"] for r in mine if r["label"] in take["exclude"]]
        if not stay:
            say(ok=False, touched=False, why=f"none of {', '.join(take['exclude']) or 'no label'} is a channel of "
                f"{ts}'s scan: no channel would stay in it for the call")
        rows = [r for r in mine if r["label"] not in take["exclude"]][:take["n"]]
        if not rows:
            say(ok=False, touched=False, why=f"{ts} has no channel in its scan to lend but {', '.join(stay)}")
        hw = dict(ln.split()[:2] for ln in head if len(ln.split()) >= 2)
        try:
            half = min(float(hw.get("bw_khz", 7000)) * 1000, float(hw.get("rate", 8e6))) / 2 - qrg_plan.EDGE_GUARD_HZ
        except ValueError:
            say(ok=False, touched=False, why="the receiver lines of the plans on cannot be read")
    def lent(n):
        """The candidate n's channel table and plan body on the taken rows: (channels text, body)."""
        labels = [A["label_prefix"] + r["label"] for r in rows]
        chans = {"version": 1, "service": n, "channels": [
            {"label": lb, "dial_hz": r["dial_hz"], "mode": r.get("mode") or "USB"} for lb, r in zip(labels, rows)]}
        body = "".join("window " + str(c) + " " + " ".join(str(d) for d in m) + "\n"
                       for c, m in qrg_plan.plan_windows([r["dial_hz"] for r in rows], half))
        body += "".join(f"chan {r['dial_hz']} {lb} {n}\n" for lb, r in zip(labels, rows))
        return json.dumps(chans, indent=2) + "\n", body
    os.makedirs(MARK, mode=0o700)
    os.makedirs(BEFORE, mode=0o700)
    st = {"service": None, "snapshot": snapshot(), "installed": {}, "restarted": False,
          "user_units": list(A.get("install_user_units") or [])}
    for n in (st["snapshot"]["scan"] or {}):
        if built(n):
            shutil.copy2(os.path.join(SCAN, n), os.path.join(BEFORE, n))
    save_state(st)
    whys, pick = [], None
    for c in A["candidates"]:
        n = c["name"]
        if n in tabs or os.path.lexists(os.path.join(SDIR, n + ".json")) or os.path.lexists(os.path.join(CDIR, n + ".json")):
            whys.append(f"{n}: the station has a table of that name")
            continue
        if take:
            if not n < take["service"]:
                whys.append(f"{n}: sorts after {take['service']}, so the merged plan would leave it none of the dials")
                continue
            c = dict(c)
            c["channels"], c["body"] = lent(n)
        try:
            t = services._parse(c["table"].encode(), n, "scan-services-test")
        except services.Refused as e:
            whys.append(f"{n}: the station's loader refuses it: {e}")
            continue
        dials = [ch["dial_hz"] for ch in json.loads(c["channels"])["channels"]]
        if t["transmit"] is not False or any(services.key_refusal(t, d) is None for d in dials):
            say(ok=False, touched=False, why=f"{n}: its table would key: not installed")
        plan = scan_set.under_station(STATION, t["receive"]["scan_plan"], f"service {n}'s scan_plan")
        if os.path.dirname(plan) != MARK:
            whys.append(f"{n}: its scan plan is not in the step's folder")
            continue
        first = (f"# a test plan on {len(rows)} channel(s) of {take['service']}'s own table, lent for the step; "
                 "local/ only." if take else "# a made-up test plan; no dial of any real plan.")
        write(plan, "\n".join([first, f"service {n}"] + head) + "\n" + c["body"])
        try:
            if take:
                # The order the station merges in (scan_set.build: name order): the test service must hold every
                # dial it was lent, and its lender keep the ones it was told to.
                lines, _ = merge_plan.merge(sorted(read + [merge_plan.read_plan(plan, n)], key=lambda p: p["service"]))
                held = [ln.split()[2] for ln in lines if ln.startswith("chan ") and ln.split()[3] == n]
                kept = [ln.split()[2] for ln in lines if ln.startswith("chan ") and ln.split()[3] == take["service"]]
                if len(held) != len(rows) or not set(stay) <= set(kept):
                    raise merge_plan.PlanError(f"merged, it holds {len(held)} of the {len(rows)} channel(s) lent, "
                                               f"and {take['service']} keeps {len(set(stay) & set(kept))} of "
                                               f"{len(stay)} it was to keep")
            else:
                merge_plan.merge(read + [merge_plan.read_plan(plan, n)])
        except merge_plan.PlanError as e:
            whys.append(f"{n}: its plan does not merge with the plans on: {e}")
            os.unlink(plan)
            continue
        pick = c
        break
    if pick is None:
        shutil.rmtree(MARK)
        say(ok=False, touched=False, why="no test service fits: " + "; ".join(whys))
    n = pick["name"]
    st["service"] = n
    save_state(st)
    def undo(why):
        bad = take_out(st)
        if not bad:
            shutil.rmtree(MARK)
        say(ok=False, touched=True, undone=not bad, service=n, why=why + ("; " + "; ".join(bad) if bad else
                                                                          "; taken out again, nothing restarted"))
    for d, text in ((SDIR, pick["table"]), (CDIR, pick["channels"])):
        dst = os.path.join(d, n + ".json")
        tmp = os.path.join(MARK, os.path.basename(d) + "-" + n + ".json")
        write(tmp, text)
        st["installed"][dst] = hashlib.sha256(text.encode()).hexdigest()
        save_state(st)
        rc, err = run(SUDO + ["install"] + A["owner"] + ["-m", "0644", tmp, dst])
        os.unlink(tmp)
        if rc:
            undo(f"{dst} could not be installed: {err}")
    tabs2, refused = tables()
    if n not in tabs2 or refused != refused0:
        undo(f"the station's loader does not load it with the others (refused: {', '.join(refused) or 'none'})")
    if take:
        import channels
        if n not in channels.load_all(CDIR, owner_uid=services.trusted_uid(0)):
            undo("the channel table loader does not load its channel table (refused: "
                 f"{', '.join(os.path.basename(str(f)) for f, _ in channels.refused()) or 'none'})")
    w = core_check()
    if w:
        undo(w)
    st["restarted"] = True
    save_state(st)
    w = restart(st["user_units"])
    if w:
        say(ok=False, touched=True, undone=False, service=n, why=w)
    said = ", ".join(A["restart"] + user_units(st["user_units"])) or "none"
    say(ok=True, touched=True, service=n, lent=[r["label"] for r in rows], kept=sorted(set(stay)) if take else [],
        why=f"its table and channel table installed" + (f", on {len(rows)} channel(s) of {take['service']}'s own "
        f"table" if take else "") + f", the readers restarted ({said}); gale-key not restarted, so it has no table "
        f"for it either")

if op == "remove":
    if not os.path.lexists(MARK):
        say(ok=True, removed=False, why="nothing to remove")
    st = load_state()
    if st is None:
        shutil.rmtree(MARK)
        say(ok=True, removed=False, why="an earlier run's folder with nothing installed: removed")
    bad = take_out(st)
    if st.get("restarted"):
        w = restart(st.get("user_units") or [])
        if w:
            bad.append(w)
    say(ok=not bad, removed=True, service=st.get("service"), why="; ".join(bad) or "taken out")

if op == "unblock":
    # a scanner found inside a WWV block by a step that does not test WWV: restarted past the block (one-shot skip)
    w = restart()
    say(ok=not w, why=w or "scanner checked and WWV deferred")

if op == "settle":
    st = load_state() if os.path.lexists(MARK) else None
    if st is None:
        if os.path.lexists(MARK):
            shutil.rmtree(MARK)
        say(ok=True, why="nothing to settle")
    snap = st["snapshot"]
    for g in snap:   # a snapshot an earlier run took before the switches were left out
        if isinstance(snap[g], dict):
            snap[g] = {n: v for n, v in snap[g].items() if n not in SWITCHES}
    was = snap["scan"] or {}
    now = listing(SCAN) or {}
    for n in now:
        if built(n) and n not in was:
            os.unlink(os.path.join(SCAN, n))
    for n in was:
        if built(n) and n not in now and os.path.exists(os.path.join(BEFORE, n)):
            shutil.copy2(os.path.join(BEFORE, n), os.path.join(SCAN, n))
    after, diffs, count = snapshot(), [], 0
    for g in ("services", "channels", "scan"):
        a, b = snap[g], after[g]
        if (a is None) != (b is None):
            diffs.append(f"the {g} folder {'is gone' if b is None else 'was not there'}")
            continue
        a, b = a or {}, b or {}
        count += len(a)
        diffs += [f"{g}: {n} {'added' if n not in a else 'gone' if n not in b else 'changed'}"
                  for n in sorted(set(a) | set(b)) if a.get(n) != b.get(n)]
    if diffs:
        say(ok=False, why="; ".join(diffs) + " (the step's folder is kept: the next run removes the test again)")
    shutil.rmtree(MARK)
    say(ok=True, why=f"the service tables, channel tables and scan folder byte for byte as before ({count} files, "
        f"sha256)")
say(ok=False, why=f"no op {op}")
'''


def test_args(op, local_home=None, **extra):
    """The station script's arguments: the station's places (or, for a test, places under local_home, with no sudo,
    no owner, no restart and no core check)."""
    if local_home is None:
        a = {"station_dir": "~/greybeard-ale", "tools_dir": "~/greybeard-ale/tools", "services_dir": SERVICES_DIR,
             "channels_dir": CHANNELS_DIR, "sudo": ["sudo", "-n"], "owner": ["-o", "root", "-g", "root"],
             "restart": [] if op == "unblock" else list(RESTART_UNITS), "restart_user": list(SCANNER_UNITS) if op in ("remove", "unblock") else [],
             "core_check": True, "wait_s": RESTART_S,
             "ready": {"units": list(RESTART_UNITS), "user_units": list(SCANNER_UNITS) if op in ("remove", "unblock") else [],
                       "socket": "/run/gale-rx/control.sock", "port": 4100}}
    else:
        a = {"station_dir": os.path.join(local_home, "station"), "tools_dir": HERE,
             "services_dir": os.path.join(local_home, "services"), "channels_dir": os.path.join(local_home, "channels"),
             "sudo": [], "owner": [], "restart": [], "restart_user": [], "core_check": False, "wait_s": 1,
             "ready": {}, "units_live": False}
    # Check the scanner before restarting the controller that reports its state.
    a.update(op=op, test_dir=TEST_DIR, candidates=[], label_prefix=TAKE_LABEL_PREFIX, defer_wwv=(op in ("remove", "unblock")))
    a.update(extra)
    return a


def station_script(args):
    return TESTSVC_PY.replace("__ARGS__", base64.b64encode(json.dumps(args).encode()).decode())


def answer(p):
    """The station script's JSON answer from a finished process."""
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "why": f"no answer (exit {p.returncode}: {(p.stderr or '').strip()[-300:]})"}


def station_op(station, op, local=False, **extra):
    """The station script (TESTSVC_PY) for op, over ssh to station (local: on this host, without); its JSON answer."""
    script = station_script(test_args(op, **extra))
    argv = ["python3", "-I", "-"]
    if not local:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station] + argv
    # The operation can restart services twice, including rollback.
    process_seconds = 480
    if op == "probe":
        process_seconds = 6
    try:
        p = subprocess.run(argv, input=script, capture_output=True, text=True, timeout=process_seconds)
    except subprocess.TimeoutExpired:
        return {"ok": False, "why": f"station operation did not finish within {process_seconds} s"}
    return answer(p)
