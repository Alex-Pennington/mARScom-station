#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The T2 read of both stations in one command, read only, from saga (choice 6 finding 6, 2026-12-10).

  station_read.py                    before a run: each station's checkout (HEAD against saga/main, hand edits to
                                     tracked files), its units, a round trip running, the engineering take-over, a
                                     test service left by an earlier run (test_service.py probe), the WWV switch and
                                     the scanner (wwv_hold.py status), and saga's station lock. Exit 0 when a run may
                                     start, 1 when not, 2 when a station cannot be asked.
  station_read.py --ready TIER [--prekey] [STEP...]
                                     check deployment, lock access and station state before dispatch.
  station_read.py --deploy [STEP...]
                                     check deployment before bench tiers and locks. Fresh steps before the first
                                     deploy-dependent step skip the stations they replace (--fresh skips both).
                                     Exit 0 on a match and 2 on refusal.
  station_read.py --in-run --head SHA
                                     inside choice 6, after a harness fault (scripts/test-menu.sh): is each station in
                                     the state the run left it in? Its checkout at SHA (what --fresh deployed) and clean,
                                     its units up, no round trip running, no take-over, no test service left, WWV held
                                     off by this run's hold, the scanner scanning. The lock is the run's own: reported.
  station_read.py --only busy|eng [STATION...]
                                     one check alone, as scripts/test-menu.sh's busy and eng_marker give it (the menu
                                     calls these: no second copy of either check).

Each line is "STATION: what: value", or a fault line ("STATION: ..." only, for --only). The last line of a full read
is "station read: ..." with the verdict. Nothing here writes on a station or takes the lock. Values are states,
commits and unit names only: no call or address is read or printed.
"""
import argparse
import concurrent.futures
import os
import re
import socket
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import agent_walk  # noqa: E402
import prekey_check  # noqa: E402

STATIONS = ("gangleri", "har")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30"]
ROUND_TRIP_UNITS = ("gale-roundtrip.service", "gale-roundtrip-preflight.service")   # test-menu.sh's UNITS
ENG_MARKER = "/run/greybeard-eng/active"                                            # test-menu.sh's ENG_MARKER
UNITS_UP = ("appliance-core.service", "gale-rx.service")   # a station with either down is not in a known state
UNITS_SEEN = ("gale-key.service",)                        # reported only (Har has no gale-key unit)
LOCK = os.environ.get("GALE_STATION_LOCK") or os.path.expanduser("~/t9-station.lock")
CHECKOUT = "~/greybeard-ale"
ASK_S = 30
# Parallel quick checks, one host-script budget per sequential T2 walk, and startup overhead.
PREKEY_TIMEOUT_S = prekey_check.ASK_S + len(STATIONS) * agent_walk.HOST_SCRIPT_TIMEOUT_S + 10


def on(station, cmd, timeout=ASK_S):
    """(exit, stdout) of cmd on the station over ssh; exit 255 and the reason when ssh fails or times out."""
    try:
        p = subprocess.run(SSH + [station, cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 255, f"no answer within {timeout} s"
    return p.returncode, p.stdout


def eng(station):
    """(0|1|2, line or ""): the engineering take-over's marker."""
    rc, _ = on(station, f"test ! -e {ENG_MARKER}", 6)
    if rc == 0:
        return 0, ""
    if rc == 1:
        return 1, f"{station}: the engineering take-over is active ({ENG_MARKER})"
    return 2, f"{station}: cannot be asked whether the engineering take-over is active"


def busy(station):
    """(0|1|2, [lines]): a round-trip unit running."""
    rc, out = on(station, f"systemctl is-active {' '.join(ROUND_TRIP_UNITS)}; true", 6)
    if rc != 0:
        return 2, [f"{station}: cannot be asked"]
    lines = [f"{station} {u} is {s}" for u, s in zip(ROUND_TRIP_UNITS, out.split())
             if s in ("active", "activating", "deactivating", "reloading")]
    return (1 if lines else 0), lines


def units(station):
    """{unit: state} of UNITS_UP and UNITS_SEEN, or None when the station cannot be asked."""
    names = UNITS_UP + UNITS_SEEN
    rc, out = on(station, f"systemctl is-active {' '.join(names)}; true", 6)
    if rc != 0:
        return None
    got = out.split()
    return {u: (got[i] if i < len(got) else "unknown") for i, u in enumerate(names)}


def checkout(station, timeout=ASK_S):
    """(head, [modified tracked files]) of the station's greybeard-ale checkout, or (None, why)."""
    rc, out = on(station, f"cd {CHECKOUT} && git rev-parse HEAD && "
                 "git --no-optional-locks status --porcelain --untracked-files=no", timeout)
    if rc != 0 or not out.strip():
        return None, "the checkout cannot be read"
    lines = out.splitlines()
    return lines[0].strip(), [ln[3:] for ln in lines[1:] if ln.strip()]


# Read-only checks and cleanup can precede a refresh. Other steps require both deployments by default.
DEPLOY_INDEPENDENT = {"prekey", "scan-cleanup", "t2-both", "word-label", "tx-read"}
FRESH_STEPS = {f"fresh-{st}": st for st in STATIONS}


# Only the two clean reverts on batch 52, never an arbitrary dev tip.
DEV_BRANCH = "test/b52-revert-0b3105a2-b22db760"
DEV_PIN = "b96cc9309a4482b5daded29767c069b6a278e669"
DEV_BASE = "60678ebcf297cc928241229818df262089ed4154"


def deploy_pin(value, repo=REPO):
    """Resolve only hex object names against the menu's freshly fetched main."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=10)

    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", value):
        raise ValueError("GALE_DEPLOY_COMMIT needs a commit SHA")
    pin = git("rev-parse", "--verify", "--quiet", value + "^{commit}").stdout.strip()
    if not pin or not pin.startswith(value.lower()):
        raise ValueError("GALE_DEPLOY_COMMIT does not resolve to a unique commit")
    main = "refs/remotes/saga/main"
    branch = os.getenv("GALE_DEV_BRANCH")
    if branch is not None:
        tip = git("rev-parse", "--verify", "refs/remotes/saga/" + DEV_BRANCH)
        if (branch != DEV_BRANCH or tip.returncode or tip.stdout.strip() != DEV_PIN
                or pin not in (DEV_PIN, git("rev-parse", "--verify", main).stdout.strip())
                or git("merge-base", "--is-ancestor", DEV_BASE, main).returncode):
            raise ValueError("unreviewed comparison branch, commit or base")
    dev = branch == DEV_BRANCH and pin == DEV_PIN
    if not dev and git("merge-base", "--is-ancestor", pin, main).returncode:
        raise ValueError(f"{pin[:12]} is not an ancestor of saga/main")

    # Keep the current deploy protocol. A historical helper is never executed.
    changes = git("diff", "--no-renames", "--name-only", "-z", main, pin, "--")
    if changes.returncode:
        raise ValueError("cannot compare station interfaces")
    paths = set(changes.stdout.split("\0")) - {""}
    protected = {"tools/station_files.py", "tools/deploy_station.py", "scripts/deploy_station.sh", "station_private/config.json"}
    if paths & protected or any(re.search(r"migrat|schema|store|(?:^|_)db[./]|\.sql$", path, re.I)
                                for path in paths if not path.startswith(("docs/", "tests/"))):
        raise ValueError("store migration or older schema cannot be excluded")
    if "tools/fresh_station.py" in paths:
        # Batches 48 through 51b, or the fixed batch 52 comparison helper.
        old_helper = git("rev-parse", pin + ":tools/fresh_station.py").stdout.strip()
        expected = "7ca23f3b68dad5da2b764db5725094673f88f318" if dev else "2375800b25101f5617baffcf5e0565dc5f78e5a1"
        if old_helper != expected:
            raise ValueError("unreviewed fresh helper may require a store migration or older schema")
        paths.remove("tools/fresh_station.py")

    if dev:
        # The exact control is fixed above. Allow only this job's harness
        # changes on main since its base. The running helpers come from main.
        drift = git("diff", "--no-renames", "--name-only", "-z", DEV_BASE, main, "--")
        harness = {"scripts/test-menu.sh", "tools/agent_walk.py", "tools/ale_leg.py",
                   "tools/station_read.py", "tools/fresh_station.py"}
        if drift.returncode or any(p and p not in harness and not p.startswith(("tests/", "docs/", ".t/"))
                                   for p in drift.stdout.split("\0")):
            raise ValueError("station service interface drift since batch 52")
        return pin

    # No version handshake exists for the line API. Fail closed on a new
    # service/build contract, allowing the reviewed implementations of the
    # link fixes (batch 48, the two intermediate states, and batch 51b).
    interface = ("src/ale_link.cpp", "src/ale_link.h", "tools/ale_ctl.py", "tools/ale_rlsu.py",
                 "tools/arq_ctl.py", "tools/gale_rx.py", "tools/live_110d.py")
    if paths.intersection(interface):
        reviewed = ("1fe719bcb95b89ccd6d0d029408ea8c20c6abdf1", "3d16273e5aec2f0e9823e8d6b419d1689bdc5899",
                    "3c025209b8211866eec57732ed5978f3f25c8830", "62617f1f6fb2904cda48656596188d47cfa9c96c")
        for rev in (pin, main):
            if not any(git("diff", "--quiet", rev, known, "--", *interface).returncode == 0 for known in reviewed):
                raise ValueError("station service interface drift: unreviewed link/controller version")
    # These mapped harness clients run from the current saga checkout.
    clients = {"tools/" + name + ".py" for name in ("agent_walk", "link_quality", "mode_table",
               "payload_modes_leg", "prekey_check", "rlsu_leg", "station_read")}
    import station_files as sf
    try:
        maps = "\n".join(sf.resolve(f"deploy/stations/{st}.map", repo).read_text() for st in STATIONS)
    except OSError as ex:
        raise ValueError(str(ex)) from ex
    for path in sorted(paths.difference(interface, clients)):
        if path.startswith(("deploy/", "plans/", "src/", "third_party/")) or path in ("CMakeLists.txt",
                "apps/gale-web/package.json", "apps/gale-web/package-lock.json") or (
                path.startswith(("scripts/", "tools/")) and path in maps):
            raise ValueError(f"station service interface drift: {path} differs from saga/main")
    return pin


def docs_only(deployed, head):
    """Accept an ancestor only if neither station uses any changed document."""
    import deploy_station as ds

    def git(*args):
        return subprocess.run(["git", *args], cwd=REPO, capture_output=True, timeout=6)

    if git("merge-base", "--is-ancestor", deployed, head).returncode:
        return False
    diff = git("diff", "--name-only", "-z", "--no-renames", deployed, head, "--")
    if diff.returncode or not diff.stdout:
        return False
    paths = set(os.fsdecode(diff.stdout.rstrip(b"\0")).split("\0"))
    # station_setup.sh and store_first_run.sh read this staging directory directly.
    if any((p != "PROGRESS.md" and not p.startswith("docs/")) or
           (p + "/").startswith("docs/station-build-voror/store/") for p in paths):
        return False

    try:
        config = ds.station_config(REPO)
        for station in STATIONS:
            path = os.path.join(REPO, "deploy", "stations", station + ".map")
            manifest = ds.parse_map(ds.load_map(path, config), "/nonexistent-home", path)
            for entry in manifest["entries"]:
                if entry["repo"] != "greybeard-ale":
                    continue
                src = os.path.normpath(entry["src"])
                if src in paths or (entry["kind"] == "tree" and any(p.startswith(src + "/") for p in paths)):
                    return False
    except (ds.MapError, OSError, UnicodeError):
        return False
    return True


def pending_stations(steps, stations):
    """Stations whose current deployment is needed before any fresh step for them."""
    pending = list(stations)
    for step in steps:
        if step in DEPLOY_INDEPENDENT:
            continue
        if step == "--fresh":
            return []
        if step not in FRESH_STEPS:
            break
        station = FRESH_STEPS[step]
        if station in pending:
            pending.remove(station)
    return pending


def deploy_check(steps, out=print, tier="stations", stations=STATIONS):
    pin = os.getenv("GALE_DEPLOY_COMMIT")
    pending = pending_stations(steps, stations)
    if not pending:
        return 0

    import agent_walk
    try:
        head = pin or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        out(f"REFUSED: {tier}: unreadable checkout HEAD: restore the checkout")
        return 2

    def check(st):
        try:
            if socket.gethostname().split(".")[0] == st:
                edits = subprocess.check_output(["git", "--no-optional-locks", "status", "--porcelain",
                                                 "--untracked-files=no"], cwd=REPO, timeout=6, stderr=subprocess.DEVNULL)
                deployed = head
            else:
                deployed, edits = checkout(st, timeout=6)
            if not deployed or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", deployed):
                return "unknown", "checkout unreadable"
            if edits or (deployed != head and (pin or not docs_only(deployed, head))):
                return deployed[:12], "checkout differs"
            if deployed != head:
                out(f"{st}: docs-only difference (deployed {deployed[:12]}, checkout {head[:12]})")
            if agent_walk.StationIO(st).manifest(early=True)[0]:
                return deployed[:12], "T2 manifest verification failed"
        except (OSError, subprocess.SubprocessError):
            return "unknown", "deployment unreadable"
        return None

    with concurrent.futures.ThreadPoolExecutor(len(pending)) as pool:
        failures = [(st, result) for st, result in zip(pending, pool.map(check, pending)) if result]
    if failures:
        st, (sha, why) = failures[0]
        if tier == "mode-matrix" and os.environ.get("T6_MATRIX_NO_SETUP") == "1":
            detail = f" ({why})" if sha == head[:12] or sha == "unknown" else ""
            out(f"REFUSED: {tier}: T6_MATRIX_NO_SETUP=1 but {st} is deployed at {sha}, "
                f"checkout is {head[:12]}{detail}: run without it (or --fresh)")
        else:
            out(f"REFUSED: {tier}: {st}: {why} (deployed {sha}, checkout {head[:12]}): run --fresh first")
        return 2
    return 0


def ready(steps, out=print, tier="stations", stations=STATIONS, engineering=False, keyed=True, check_prekey=False):
    if deploy_check(steps, out, tier, stations):
        return 2
    if "rlsu" in steps or tier == "choice6":
        import rlsu_leg
        try:
            for station in stations:
                rlsu_leg.map_programs(station)
        except rlsu_leg.Refused as exc:
            out(f"REFUSED: {tier}: {exc}: check the ALE station deploy maps")
            return 2
    import test_slot
    if not test_slot.lock_available(test_slot.station_path()):
        out(f"REFUSED: {tier}: station lock not writable: check GALE_STATION_LOCK and its directory")
        return 2
    checks = [] if engineering else ["eng"]
    if keyed:
        checks.append("busy")
    repair = not os.getenv("GALE_DEPLOY_COMMIT") and steps and steps[0].startswith(("fresh-", "scan-cleanup"))
    if not engineering and not repair:
        checks.append("state")
    for name in checks:
        lines = []
        if only(name, stations, lines.append):
            out(f"REFUSED: {tier}: {lines[0]}: clear the station conflict and retry")
            return 2
    if check_prekey and steps and steps[0] == "payload-modes":
        import payload_modes_leg
        payload_modes_leg.finish_cleanup(out)
    if not check_prekey:
        return 0
    pending = pending_stations(steps, STATIONS)
    if repair and not pending:
        return 0
    if repair and len(pending) == 1:
        return prekey(tier, out, ["--station", pending[0]])
    # Keep pinned quick checks before setup. Each successful fresh runs its own pre-key T2.
    return prekey(tier, out, [f"--defer-t2={st}" for st in STATIONS if st not in pending])


def prekey(tier, out=print, flags=()):
    try:
        # Bound the whole process group, including the T2 walks started by prekey_check.
        p = subprocess.run(["timeout", "-k", "1", str(PREKEY_TIMEOUT_S), sys.executable, "-I",
                            os.path.join(HERE, "prekey_check.py"), "--progress", *flags],
                           capture_output=True, text=True, timeout=PREKEY_TIMEOUT_S + 3)
    except (OSError, subprocess.TimeoutExpired):
        out(f"REFUSED: {tier}: pre-key check unavailable: check both stations and retry")
        return 2
    if p.returncode in (124, 137):
        reason = f"pre-key check took over {PREKEY_TIMEOUT_S} s"
        steps = ["reading bare files", "quick checks", *(f"{st} t2" for st in STATIONS)]
        for line in reversed(p.stderr.splitlines()):
            if line.startswith("STEP ") and line[5:] in steps:
                reason += f" during {line[5:]}"
                break
        out(f"REFUSED: {tier}: {reason}")
        return 2
    if p.returncode:
        reason = next((line for line in p.stdout.splitlines() if line.startswith(("FAIL ", "REFUSED "))),
                      "station state check failed")
        out(f"REFUSED: {tier}: {reason}: run the read-only T2 check and correct station state")
        return 2
    return 0


def wwv(station):
    """The station's wwv_hold.py status line ("wwv-off none|held|other; defer-once ...; scanner STATE"), or None."""
    rc, out = on(station, f"cd {CHECKOUT} && python3 -I tools/wwv_hold.py status")
    line = out.strip().splitlines()[-1] if out.strip() else ""
    return line if line.startswith("wwv-off ") else None


def probe(station):
    """test_service.py's probe on the station: {"ok", "marker", "service", "why"}."""
    import test_service
    return test_service.station_op(station, "probe")


def lock_held(path=LOCK):
    """True when a process holds a lock on path (read from /proc/locks: the lock is never taken here), False when none
    does, None when it cannot be read."""
    try:
        ino = os.stat(path).st_ino
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        with open("/proc/locks") as fh:
            for ln in fh:
                f = ln.split()
                # "1: FLOCK  ADVISORY  WRITE 1234 08:02:123456 0 EOF"; a blocked waiter's line has "->"
                if "->" in f:
                    continue
                dev_ino = next((x for x in f if x.count(":") == 2), None)
                if dev_ino and dev_ino.rsplit(":", 1)[1] == str(ino):
                    return True
    except OSError:
        return None
    return False


def saga_main():
    p = subprocess.run(["git", "-C", REPO, "rev-parse", "saga/main"], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


def service_state(station, say):
    """Shared with the full station read. Return true if the units could not be read."""
    u = units(station)
    if u is None:
        say("units", "cannot be asked", True)
    else:
        for name in UNITS_UP:
            say(name, u[name], u[name] != "active")
        for name in UNITS_SEEN:
            say(name, u[name])
    pr = probe(station)
    if not pr.get("ok"):
        say("test service left by an earlier run", f"cannot be read: {pr.get('why')}", True)
    else:
        left = pr.get("marker") is not None
        say("test service left by an earlier run", (pr.get("service") or "a step's folder") if left else "none", left)
    return u is None


def state_check(station):
    problems = []

    def record(what, value, red=False):
        if red:
            problems.append(f"{station}: {what}")

    service_state(station, record)
    return int(bool(problems)), problems


def read_station(station, in_run, head, main):
    """([lines], verdict): verdict 0 known, 1 not, 2 cannot be asked."""
    lines, bad, cant = [], [], False

    def say(what, value, red=False):
        lines.append(f"{station}: {what}: {value}{'  <- not as a run needs' if red else ''}")
        if red:
            bad.append(what)

    e, eline = eng(station)
    if e == 2:
        cant = True
    say("engineering take-over", "active" if e == 1 else "none" if e == 0 else "cannot be asked", e != 0)
    b, blines = busy(station)
    cant = cant or b == 2
    say("round trip running", "; ".join(blines) if b else "none", b != 0)
    cant = service_state(station, say) or cant
    h, edits = checkout(station)
    if h is None:
        say("checkout", edits, True)
    else:
        if in_run:
            say("checkout", f"{h[:12]} ({'the commit deployed' if h == head else 'not ' + (head or '?')[:12] + ', the commit deployed'})",
                h != head)
        else:
            say("checkout", f"{h[:12]} ({'saga/main' if h == main else 'not saga/main ' + (main or '?')[:12] + ': --fresh moves it'})")
        say("hand edits to tracked files", ", ".join(edits) if edits else "none", bool(edits))
    w = wwv(station)
    if w is None:
        say("WWV", "cannot be read", in_run)
    else:
        held = "wwv-off held" in w
        scanning = w.endswith("scanner scan")
        say("WWV", w, in_run and not (held and scanning))
    return lines, (2 if cant else 1 if bad else 0), bad


def full(stations, in_run=False, head=None, out=print):
    main = None if in_run else saga_main()
    with concurrent.futures.ThreadPoolExecutor(len(stations)) as ex:   # read only: both stations at once
        res = list(ex.map(lambda st: read_station(st, in_run, head, main), stations))
    rc = 0
    for (lines, v, _), st in zip(res, stations):
        for ln in lines:
            out(ln)
        rc = max(rc, v)
    held = lock_held()
    if held and not in_run:   # the station lock this run holds itself (test-menu.sh station_lock) is not another run's
        import test_slot
        in_run = test_slot.inherited_station() is not None
    if in_run:
        out(f"saga: station lock {LOCK}: {'held (this run)' if held else 'free' if held is False else 'cannot be read'}")
    else:
        out(f"saga: station lock {LOCK}: {'held: another run has it' if held else 'free' if held is False else 'cannot be read'}"
            + ("  <- not as a run needs" if held is not False else ""))
        if held is not False:
            rc = max(rc, 1)
    reds = [f"{st} ({', '.join(b)})" for (_, v, b), st in zip(res, stations) if b]
    verdict = {0: "known state" if in_run else "a run may start", 1: "NOT " + ("in a known state" if in_run else "ready"),
               2: "a station cannot be asked"}[rc]
    out(f"station read: {verdict}" + (f": {'; '.join(reds)}" if reds else "") + f" (exit {rc})")
    return rc


def only(check, stations, out=print):
    """The menu's busy or eng_marker, as they printed and exited: 0 none, 1 one is, 2 one cannot be asked."""
    fn = {"busy": busy, "eng": eng, "state": state_check}[check]
    with concurrent.futures.ThreadPoolExecutor(len(stations)) as ex:
        res = list(ex.map(fn, stations))
    rc = 0
    for v, lines in res:
        for ln in ([lines] if isinstance(lines, str) else lines):
            if ln:
                out(ln)
        if v == 2:
            rc = 2
        elif v == 1 and rc != 2:
            rc = 1
    return rc


def main(argv=None):
    ap = argparse.ArgumentParser(prog="station_read", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pin", action="store_true")
    ap.add_argument("--ready", metavar="TIER")
    ap.add_argument("--engineering", choices=(*STATIONS, "both"))
    ap.add_argument("--read-only", action="store_true")
    ap.add_argument("--prekey", action="store_true")
    ap.add_argument("--prekey-station", choices=STATIONS, help="check one station after its fresh step")
    ap.add_argument("--deploy", action="store_true", help="check deployment before the supplied steps")
    ap.add_argument("--only", choices=("busy", "eng"))
    ap.add_argument("--in-run", action="store_true")
    ap.add_argument("--head", help="with --in-run: the commit choice 6 deployed")
    ap.add_argument("stations", nargs="*")
    # Keep --fresh in step order. Parsing it as a flag would also exempt earlier steps.
    argv = sys.argv[1:] if argv is None else argv
    if "--fresh" in argv and ("--deploy" in argv or "--ready" in argv):
        argv = [step for arg in argv for step in (FRESH_STEPS if arg == "--fresh" else (arg,))]
    a = ap.parse_args(argv)
    if a.pin:
        try:
            print(deploy_pin(os.environ["GALE_DEPLOY_COMMIT"]))
            return 0
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"REFUSED: pin preflight: {exc}", file=sys.stderr)
            return 2
    if a.prekey_station:
        return prekey("steps", flags=["--station", a.prekey_station])
    if a.ready:
        stations = (a.engineering,) if a.engineering in STATIONS else STATIONS
        return ready(a.stations, print, a.ready, stations, engineering=bool(a.engineering),
                     keyed=not a.read_only, check_prekey=a.prekey)
    if a.deploy:
        return deploy_check(a.stations)
    sts = tuple(a.stations) or STATIONS
    unknown = [s for s in sts if s not in STATIONS]
    if unknown:
        print(f"refused: no station {', '.join(unknown)}")
        return 2
    if a.only:
        return only(a.only, sts, lambda s: print(s, flush=True))
    if a.in_run and not a.head:
        print("refused: --in-run needs --head (the commit deployed)")
        return 2
    return full(sts, a.in_run, a.head, lambda s: print(s, flush=True))


if __name__ == "__main__":
    sys.exit(main())
