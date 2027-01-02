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

  station_read.py --layout [--layout-for STEPS] [STATION...]
                                     how the stations were set up: "installed" (scripts/install.sh, installed.record),
                                     "deployed" (the old --fresh deploy), "mixed" or "unknown", then one reason line
                                     each. Exit 0 for "deployed" and for "installed" with every station fit, else 2.
                                     A station that a fresh step among STEPS sets up first need not be fit.
  station_read.py --route STATION    which fresh setup the station takes: "installed" or "deployed"; exit 2 with
                                     "REFUSED: ..." when it cannot be asked.
  station_read.py --hosted-suite     is T0/T1 of the published index pins proven by a hosted suite run? Exit 0 when
                                     every T0 and T1 case of one ran and passed, else 2 ("NOT PROVEN: ...").

An installed station is judged by its own means (install_state), never by a deploy manifest or a ~/greybeard-ale
checkout, and the old --fresh deploy is never sent to it (fresh_station.py sets it up with install.sh --fresh).

Each line is "STATION: what: value", or a fault line ("STATION: ..." only, for --only). The last line of a full read
is "station read: ..." with the verdict. Nothing here writes on a station or takes the lock
(install.sh --verify, run on an installed station, writes only its own verify.diff). Values are states,
commits and unit names only: no call or address is read or printed.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import urllib.request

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

# A station set up by scripts/install.sh (docs/install-from-scratch.md).
RECORD = "$HOME/.local/state/marscom-install/installed.record"
OWNS_CORE = "$HOME/.local/state/marscom-install/owns-core"
INDEX_REPO = "Alex-Pennington/mARScom"
INDEX_RAW = f"https://raw.githubusercontent.com/{INDEX_REPO}/"
# Saga's bare repositories. Where mARScom.git is there, the version list is read from it, not from GitHub.
BARE = os.environ.get("MARSCOM_BARE_REPOS") or "/opt/repos"
SUITE_WORKFLOW = "station pin suite"
# Paths whose difference from the pin changes nothing a station runs: install.sh copies no tests, documents or
# workflows, and the harness's test map is read by no station service.
TEST_ONLY_DIRS = ("tests/", "docs/", ".github/")
TEST_ONLY_FILES = ("tools/harness_targets.json",)


def on(station, cmd, timeout=ASK_S):
    """(exit, stdout) of cmd on the station over ssh; exit 255 and the reason when ssh fails or times out."""
    try:
        p = subprocess.run(SSH + [station, cmd], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 255, f"no answer within {timeout} s"
    return p.returncode, p.stdout


def record_state(station, run=None):
    """True: scripts/install.sh installs the station: it has installed.record, or the mark of a core install.sh made (a
    fresh setup that stopped partway leaves no record). False: neither. None: it cannot be asked."""
    rc, out = (run or on)(station, f'if test -f "{RECORD}" || test -f "{OWNS_CORE}"; then echo marscom-installed; '
                                   'else echo marscom-not-installed; fi')
    return {"marscom-installed": True, "marscom-not-installed": False}.get(out.strip()) if rc == 0 else None


def fresh_refusal(station, run=None):
    """Why the old --fresh deploy must not touch the station, or None. Fails closed when the station cannot be asked."""
    state = record_state(station, run)
    if state is False:
        return None
    if state:
        return (f"{station} was installed by scripts/install.sh (installed.record): the old deploy would overwrite "
                "that installation; nothing was changed")
    return f"{station}: cannot be asked whether it was installed by scripts/install.sh; nothing was changed"


# Run on the station in bash. Read only, except that install.sh --verify writes its own verify.diff.
INSTALL_SCRIPT = r"""
R=$HOME/.local/state/marscom-install/installed.record
test -f "$R" || { echo installed=no; exit 0; }
echo installed=yes
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
echo "core=$(systemctl --user is-active appliance-core.service)"
if grep -q '^pin mARScom-station ' "$R"; then d=.local/share/marscom-install/src/mARScom-station; else d=mARScom-station; fi
D=$HOME/$d
echo "src=$d"
grep '^pin ' "$R"
echo "commit=$(git -C "$D" rev-parse HEAD 2>/dev/null)"
if s=$(git -C "$D" --no-optional-locks status --porcelain --untracked-files=no 2>/dev/null); then
    echo "edits=$(printf '%s' "$s" | grep -c .)"
fi
if l=$(git -C "$D" ls-files tools plans scripts 2>/dev/null) && [ -n "$l" ]; then
    n=0
    while IFS= read -r f; do
        cmp -s "$D/$f" "$HOME/.local/share/marscom-install/station/$f" || n=$((n + 1))
    done <<<"$l"
    echo "stale=$n"
fi
bash "$D/scripts/install.sh" --verify >/dev/null 2>&1
echo "verify=$?"
"""

_PINS = {}
_BARE_AT = {}   # ref -> the index commit of the bare repository that _PINS[ref] was read from


def fetch(url):
    """The bytes at a public URL of the index."""
    with urllib.request.urlopen(url, timeout=15) as response:
        return response.read(1 << 20)


def bare_git(*args):
    """The output of git in saga's bare index repository; ValueError when it fails: never a change to GitHub."""
    try:
        p = subprocess.run(["git", "--no-replace-objects", "--git-dir", os.path.join(BARE, "mARScom.git"), *args],
                           capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{BARE}/mARScom.git does not answer") from None
    if p.returncode:
        raise ValueError(f"{BARE}/mARScom.git cannot be read: {p.stderr.decode(errors='replace').strip()[-200:]}")
    return p.stdout


def bare_source(ref="main"):
    """(the folder of the bare repositories, the index commit) when index_release(ref) was read there, else None."""
    return (BARE, _BARE_AT[ref]) if ref in _BARE_AT else None


def index_release(ref="main"):
    """The index's published receipt and its station pins, checked against the receipt's digest. From saga's bare
    repository where there is one, else from GitHub; the source is named on stderr."""
    if ref not in _PINS:
        if os.path.isdir(os.path.join(BARE, "mARScom.git")):
            at = bare_git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
            read = lambda name: bare_git("cat-file", "blob", f"{at}:{name}")
            source = f"{BARE}/mARScom.git {ref} ({at[:12]})"
        else:
            at, source = None, f"GitHub, {INDEX_REPO} {ref}"
            read = lambda name: fetch(f"{INDEX_RAW}{ref}/{name}")
        receipt = json.loads(read("station-candidate.json"))
        raw = read("station-pins.txt")
        if hashlib.sha256(raw).hexdigest() != receipt["station-pins.txt"]:
            raise ValueError("the index's station-pins.txt is not the one its receipt names")
        _PINS[ref] = (receipt, dict(line.split() for line in raw.decode().splitlines() if line.strip()))
        if at:
            _BARE_AT[ref] = at
        print(f"version list: {source}", file=sys.stderr)
    return _PINS[ref]


def changed_paths(pin, commit, station, src, run):
    """The paths that differ between the pin and the station's commit, read from a checkout that holds both (this
    one, its sibling mARScom-station, or the station's), or None."""
    diff = ["diff", "--name-only", "--no-renames", pin, commit, "--"]
    for repo in (REPO, os.path.join(os.path.dirname(REPO), "mARScom-station")):
        try:
            p = subprocess.run(["git", "-C", repo, *diff], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if p.returncode == 0:
            return p.stdout.split("\n")[:-1]
    rc, out = run(station, f'git -C "$HOME/{src}" ' + " ".join(diff))
    return out.split("\n")[:-1] if rc == 0 else None


def test_only(path):
    return path.startswith(TEST_ONLY_DIRS) or path in TEST_ONLY_FILES or ("/" not in path and path.endswith(".md"))


def install_state(station, run):
    """A station set up by scripts/install.sh, judged by its own means. run(station, command) -> (exit, stdout) runs a
    shell command on it (station_read.on is one). Returns {"installed": bool, "ok": bool, "commit": str|None,
    "reason": str}. A station that cannot be asked is installed False, ok False, reason "cannot be asked...".

    ok needs all of: the user unit appliance-core active; install.sh --verify exit 0; the sources it was installed
    from with no tracked edit and byte for byte what is installed; every pin in installed.record the index's; and the
    station sources at the index's mARScom-station pin. The one difference accepted from that pin is in tests,
    documents, workflows and the harness's test map alone, and the reason then says TESTS-ONLY DIFFERENCE and names
    both commits."""
    def answer(ok, reason, commit=None, installed=True):
        return {"installed": installed, "ok": ok, "commit": commit, "reason": reason}

    rc, out = run(station, "bash -c " + shlex.quote(INSTALL_SCRIPT))
    lines = out.splitlines()
    if rc != 0 or not lines or lines[0] not in ("installed=yes", "installed=no"):
        return answer(False, f"cannot be asked (exit {rc})", installed=False)
    if lines[0] == "installed=no":
        return answer(False, "no installed.record", installed=False)
    got = dict(ln.split("=", 1) for ln in lines if "=" in ln)
    recorded = dict(ln.split()[1:3] for ln in lines if ln.startswith("pin ") and len(ln.split()) == 3)
    commit = got.get("commit") if re.fullmatch(r"[0-9a-f]{40}", got.get("commit", "")) else None
    if got.get("core") != "active":
        return answer(False, f"the user unit appliance-core is {got.get('core') or 'unknown'}, not active", commit)
    if got.get("verify") != "0":
        return answer(False, f"install.sh --verify exit {got.get('verify', 'unknown')}: the installed files or units "
                             "are not as recorded", commit)
    if commit is None:
        return answer(False, "the commit of the sources it was installed from cannot be read")
    if got.get("edits") != "0":
        return answer(False, f"the sources it was installed from have tracked edits ({got.get('edits', 'unreadable')})",
                      commit)
    if got.get("stale") != "0":
        return answer(False, f"the installed station files are not those of the checkout at {commit[:12]} "
                             f"({got.get('stale', 'unreadable')} differ): run scripts/install.sh on it", commit)
    try:
        _, pins = index_release()
        pin = pins["mARScom-station"]
    except (OSError, ValueError, KeyError) as ex:
        return answer(False, f"the index's pins cannot be read ({type(ex).__name__})", commit)
    other = sorted(repo for repo, sha in recorded.items() if repo != "mARScom-station" and pins.get(repo) != sha)
    if other or not recorded:
        return answer(False, ("installed from pins that are not the index's: " + ", ".join(other)) if other else
                      "installed.record names no pin", commit)
    if commit == pin:
        return answer(True, f"--verify passed, core active, station commit {commit[:12]} is the index pin", commit)
    paths = changed_paths(pin, commit, station, got.get("src", "mARScom-station"), run)
    if not paths:
        return answer(False, f"station commit {commit[:12]} is not the index pin {pin[:12]} and the difference "
                             "cannot be read", commit)
    real = [p for p in paths if not test_only(p)]
    if real:
        return answer(False, f"station commit {commit[:12]} differs from the index pin {pin[:12]} in "
                             f"{len(real)} installed or built file(s): {', '.join(real[:5])}", commit)
    return answer(True, f"TESTS-ONLY DIFFERENCE from the index pin: station commit {commit[:12]}, pin {pin[:12]}, "
                        f"differing only in {', '.join(paths[:5])}{' and more' if len(paths) > 5 else ''}; "
                        "--verify passed, core active", commit)


def install_of(aw, station):
    """What a leg passes to aw.StationIO for station: {"install": its install_state} when scripts/install.sh set it up,
    else {}. aw.installed_stations decides, so the legs open an installed station's screen as agent_walk does (a browser
    here through ssh); it raises aw.DriverError for a station that cannot be asked. An agent_walk without the function
    opens every station the older way."""
    find = getattr(aw, "installed_stations", None)
    got = find([station]) if find else {}
    return {"install": got[station]} if station in got else {}


def layout(stations=STATIONS, run=None, replaced=()):
    """("installed"|"deployed"|"mixed"|"unknown", {station: reason}, fit). fit: a run may use this layout. replaced:
    the stations a fresh step sets up before anything depends on them, so how they are now does not count."""
    run = run or on
    with concurrent.futures.ThreadPoolExecutor(len(stations)) as pool:
        states = dict(zip(stations, pool.map(lambda st: record_state(st, run), stations)))
    if any(v is None for v in states.values()):
        return "unknown", {st: "cannot be asked" for st, v in states.items() if v is None}, False
    if not any(states.values()):
        return "deployed", {st: "no installed.record" for st in stations}, True
    if not all(states.values()):
        return "mixed", {st: "installed by scripts/install.sh" if v else "not installed by scripts/install.sh"
                         for st, v in states.items()}, False
    with concurrent.futures.ThreadPoolExecutor(len(stations)) as pool:
        got = dict(zip(stations, pool.map(lambda st: install_state(st, run), stations)))
    return ("installed", {st: s["reason"] for st, s in got.items()},
            all(s["ok"] for st, s in got.items() if st not in replaced))


def gh(path):
    """The GitHub API through saga's gh: job logs need a signed-in reader, also on a public repository."""
    for flags in (["--allow-escape-sequences"], []):
        p = subprocess.run(["gh", "api", *flags, path], capture_output=True, text=True, errors="replace", timeout=60)
        if p.returncode == 0:
            return p.stdout
    raise ValueError("gh api failed")


def hosted_suite():
    """(proven, line): T0 and T1 of the published index pins by a hosted suite run of the index. A run's conclusion
    proves nothing (its wrapper exits 0 over failed cases), so every T0 and T1 case its job list names must be in its
    logs with rc=0."""
    try:
        receipt, _ = index_release()
        for page in (1, 2, 3):
            runs = json.loads(gh(f"repos/{INDEX_REPO}/actions/runs?event=push&per_page=100&page={page}"))
            for r in runs["workflow_runs"]:
                if (r["name"] != SUITE_WORKFLOW or r["conclusion"] != "success"
                        or r["head_repository"]["full_name"] != INDEX_REPO):
                    continue
                sha = r["head_sha"]
                if any(hashlib.sha256(fetch(f"{INDEX_RAW}{sha}/{name}")).hexdigest() != receipt[name]
                       for name in ("station-pins.txt", "station-files.txt")):
                    continue
                return suite_cases(r["id"], sha)
            if len(runs["workflow_runs"]) < 100:
                break
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as ex:
        return False, f"NOT PROVEN: the hosted suite of the index cannot be read ({type(ex).__name__})"
    return False, "NOT PROVEN: no successful hosted suite run of the index has the published station pins and files"


def suite_cases(run_id, sha):
    """hosted_suite's verdict on one run of the published pins."""
    named = f"hosted suite run {run_id} of {INDEX_REPO}, commit {sha[:12]}"
    wanted = {}
    for job in json.loads(fetch(f"{INDEX_RAW}{sha}/ci/jobs.json")):
        cases = [c for c in job["cases"].split() if c.startswith(("t0:", "t1:"))]
        if cases:
            wanted[f"{job['side']} {job['name']}"] = cases
    every = [c for cases in wanted.values() for c in cases]
    if not all(any(c.startswith(tier) for c in every) for tier in ("t0:", "t1:")):
        return False, f"NOT PROVEN: {named}: its job list names no T0 or no T1 case"
    jobs = {j["name"]: j["id"] for j in
            json.loads(gh(f"repos/{INDEX_REPO}/actions/runs/{run_id}/jobs?per_page=100"))["jobs"]}
    bad = []
    for name, cases in wanted.items():
        log = gh(f"repos/{INDEX_REPO}/actions/jobs/{jobs[name]}/logs") if name in jobs else ""
        results = {}
        for case, rc in re.findall(r"CASE (t[01]:\S+) rc=(\d+)", log):
            results[case] = results.get(case, True) and rc == "0"
        bad += [f"{c} {'failed' if c in results else 'did not report'}" for c in cases if not results.get(c)]
    if bad:
        return False, f"NOT PROVEN: {named}: {', '.join(bad)}"
    return True, f"PROVEN by {named}: all {len(every)} T0 and T1 cases passed on the published pins"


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
    """{unit: state} of UNITS_UP and UNITS_SEEN, each in the scope (system or user) where it exists, or None when the
    station cannot be asked."""
    names = UNITS_UP + UNITS_SEEN
    rc, out = on(station, 'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
                 f'for u in {" ".join(names)}; do if systemctl cat "$u" >/dev/null 2>&1; then systemctl is-active "$u"; '
                 'else systemctl --user is-active "$u"; fi; done; true', 6)
    if rc != 0:
        return None
    got = out.split()
    return {u: (got[i] if i < len(got) else "unknown") for i, u in enumerate(names)}


# station#121 item 2: with s5066-air = radio each ARQ transmission goes to the Appendix A transmitter
# (gale-appa-tx) on appa-tx's TCP port. Read as gale-rx reads gale-rx.conf (the last line wins); asked of the
# kernel's socket table only (ss): nothing connects to the program.
RX_CONF = "$HOME/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
APPA_TX_DEFAULT = "127.0.0.1:3400"   # tools/gale_rx.py DEFAULTS["appa-tx"]
APPA_SCRIPT = (f'c="{RX_CONF}"; '
               'v() { [ -r "$c" ] && awk -v key="$1" \'{ sub(/#.*/, ""); i = index($0, "="); if (!i) next; '
               'k = tolower(substr($0, 1, i - 1)); gsub(/[ \\t\\r]/, "", k); v = substr($0, i + 1); '
               'gsub(/^[ \\t]+|[ \\t\\r]+$/, "", v); if (k == key) last = v } END { print last }\' "$c"; }; '
               f'air=$(v s5066-air); at=$(v appa-tx); at=${{at:-{APPA_TX_DEFAULT}}}; port=${{at##*:}}; '
               'case $port in ""|*[!0-9]*) echo "air=$air port=? listen=?"; exit 0;; esac; '
               'if o=$(ss -Hltn "sport = :$port" 2>/dev/null); then n=$(printf "%s" "$o" | grep -c .); else n="?"; fi; '
               'echo "air=$air port=$port listen=${n:-?}"')


def appa_tx(station):
    """(air, port, listening) of the station's ARQ transmitter: s5066-air, appa-tx's port and whether a program
    listens on it (None when the port or the socket table cannot be read), or None when it cannot be asked."""
    rc, out = on(station, APPA_SCRIPT, 6)
    m = re.search(r"^air=(\S*) port=(\S+) listen=(\S+)$", out or "", re.M)
    if rc != 0 or not m:
        return None
    air, port, n = m.groups()
    return air, port, (int(n) > 0 if n.isdigit() else None)


def appa_line(a):
    """(value, red) of the read's ARQ transmitter line, from appa_tx()."""
    if a is None:
        return "cannot be asked", True
    air, port, listening = a
    if air != "radio":
        return "not used (s5066-air is not radio)", False
    if listening:
        return f"listens on port {port}", False
    if listening is False:
        return f"nothing listens on port {port} (s5066-air = radio)", True
    return f"cannot be read on port {port}", True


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

    installed = {}

    def check(st):
        installed[st] = record_state(st)
        if installed[st]:
            if pin:
                return "installed", "a pinned deploy cannot apply to a station installed by scripts/install.sh"
            got = install_state(st, on)
            if not got["ok"]:
                return "installed", got["reason"]
            if got["reason"].startswith("TESTS-ONLY"):
                out(f"{st}: {got['reason']}")
            return None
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
        if installed.get(st):
            out(f"REFUSED: {tier}: {st}: {why}")
        elif installed.get(st) is None and sha == "unknown":
            out(f"REFUSED: {tier}: {st}: {why}: check that the station answers")
        elif tier == "mode-matrix" and os.environ.get("T6_MATRIX_NO_SETUP") == "1":
            detail = f" ({why})" if sha == head[:12] or sha == "unknown" else ""
            out(f"REFUSED: {tier}: T6_MATRIX_NO_SETUP=1 but {st} is deployed at {sha}, "
                f"checkout is {head[:12]}{detail}: run without it (or --fresh)")
        else:
            out(f"REFUSED: {tier}: {st}: {why} (deployed {sha}, checkout {head[:12]}): run --fresh first")
        return 2
    return 0


def ready(steps, out=print, tier="stations", stations=STATIONS, engineering=False, keyed=True, check_prekey=False):
    for step in steps:
        if step in FRESH_STEPS and os.getenv("GALE_DEPLOY_COMMIT") and record_state(FRESH_STEPS[step]):
            out(f"REFUSED: {tier}: {step}: a pinned deploy cannot apply to a station installed by scripts/install.sh")
            return 2
    if deploy_check(steps, out, tier, stations):
        return 2
    if "rlsu" in steps or tier == "choice6":
        import rlsu_leg
        try:
            for station in stations:
                if not record_state(station):   # an installed station's programs are the RLSU step's own read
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
    a = appa_tx(station)
    cant = cant or a is None
    say("ARQ transmitter (gale-appa-tx)", *appa_line(a))
    installed = record_state(station)
    if installed:
        got = install_state(station, on)
        say("installed by scripts/install.sh", got["reason"], not got["ok"])
    h, edits = (None, None) if installed else checkout(station)
    if installed:
        pass
    elif h is None:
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
    ap.add_argument("--layout", action="store_true")
    ap.add_argument("--layout-for", metavar="STEPS", help="--layout: the run's steps, to leave out what they replace")
    ap.add_argument("--route", choices=STATIONS, help="installed or deployed: which fresh setup the station takes")
    ap.add_argument("--hosted-suite", action="store_true")
    ap.add_argument("stations", nargs="*")
    # Keep --fresh in step order. Parsing it as a flag would also exempt earlier steps.
    argv = sys.argv[1:] if argv is None else argv
    if "--fresh" in argv and ("--deploy" in argv or "--ready" in argv):
        argv = [step for arg in argv for step in (FRESH_STEPS if arg == "--fresh" else (arg,))]
    a = ap.parse_args(argv)
    if a.hosted_suite:
        proven, line = hosted_suite()
        print(line)
        return 0 if proven else 2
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
    if a.route:
        state = record_state(a.route)
        if state is None:
            print(f"REFUSED: {fresh_refusal(a.route)}")
            return 2
        print("installed" if state else "deployed")
        return 0
    if a.layout:
        steps = (a.layout_for or "").split()
        replaced = set(STATIONS) - set(pending_stations(steps, STATIONS)) if steps else ()
        kind, reasons, fit = layout(sts, replaced=replaced)
        print(kind)
        for st, why in reasons.items():
            print(f"{st}: {why}")
        return 0 if fit else 2
    if a.only:
        return only(a.only, sts, lambda s: print(s, flush=True))
    if a.in_run and not a.head:
        print("refused: --in-run needs --head (the commit deployed)")
        return 2
    return full(sts, a.in_run, a.head, lambda s: print(s, flush=True))


if __name__ == "__main__":
    sys.exit(main())
