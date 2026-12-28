"""scripts/test-menu.sh: its own checkout brought to saga's main before anything runs, and choice 6: --fresh
Gangleri, --fresh Har, T2 on both stations, then T3, continuing independent legs after a failure; the log lists each step's exit.

  python3 -I tests/test_test_menu.py

No station and no ssh: the menu runs from a clone of a bare "saga" repository made here, which holds the menu,
a fake deploy_station.sh and a fake tools/fresh_station.py; a fake ssh is first on PATH. No fake reaches
anything; each only records what it was asked.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import pty
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from station_fixture import isolate_station_files  # noqa: E402

FAKE_DEPLOY = """#!/usr/bin/env bash
# fake deploy_station.sh: record the call, exit with FRESH_RC_<station>
st=${@: -1}
echo "deploy $*" >> "$CALLS"
if [[ -n ${TRACK_HEAD:-} ]]; then
  git -C "${GALE_PIN_TREE:-$(dirname "$0")/..}" rev-parse HEAD > "$HOME/$st.deployed"
fi
v=FRESH_RC_$st
[ -n "${FRESH_KILL:-}" ] && kill -TERM "$PPID"   # FRESH_KILL=1: the menu is signalled while --fresh runs
exit "${!v:-0}"
"""

FAKE_FRESH = """# fake fresh_station.py: record the call, exit with T2_BOTH_RC
import os, sys
if sys.argv[1:2] == ["t3"]:   # as the real one: agent_walk.py t3 --from-saga
    walk = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_walk.py")
    os.execv(sys.executable, [sys.executable, "-I", walk, "t3", "--from-saga", *sys.argv[2:]])
if sys.argv[1:] == ["check-mode-results"]:
    import runpy
    runpy.run_path(os.path.join(os.path.dirname(__file__), "real_fresh.py"), run_name="__main__")
with open(os.environ["CALLS"], "a") as fh:
    fh.write("fresh " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["run", "--host"]:   # an installed station's fresh setup: FRESH_RC_<station>, as the fake deploy
    sys.exit(int(os.environ.get("FRESH_RC_" + sys.argv[3]) or 0))
sys.exit(int(os.environ.get("T2_BOTH_RC") or 0))
"""

FAKE_LEG = """# fake ale_leg.py: record the call; exit with LEG_RC; LEG_KILL=1 signals the menu (TERM) first
import os, signal, sys
with open(os.environ["CALLS"], "a") as fh:
    fh.write("leg " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("LEG_OUT"):
    print(os.environ["LEG_OUT"])
if os.environ.get("LEG_KILL"):
    os.kill(os.getppid(), signal.SIGTERM)
sys.exit(int(os.environ.get("LEG_RC") or 0))
"""

FAKE_VOICE = """# fake voice_leg.py: record the call; print VOICE_OUT; exit with VOICE_RC
import os, sys
with open(os.environ["CALLS"], "a") as fh:
    fh.write("voice " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("VOICE_OUT"):
    print(os.environ["VOICE_OUT"])
sys.exit(int(os.environ.get("VOICE_RC") or 0))
"""

FAKE_EMCON_START = '''import os, sys
if sys.argv[1:2] not in (["own"], ["left"]):
    with open(os.environ["CALLS"] + ".emcon", "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    rc = int(os.environ.get("EMCON_START_RC") or 0)
    print({0: "EMCON READY gangleri\\nEMCON READY har", 2: "refused: gangleri: the operator turned EMCON on"}.get(
        rc, "EMCON READY gangleri\\nFAIL har: after the restart: gale-key keyed after the core started"))
    sys.exit(rc)
'''
FAKE_STEP = """# fake __NAME___leg.py: record the call; print __UP___OUT; exit with __UP___RC
import os, sys
class Refused(Exception):
    pass

def finish_cleanup(out):
    pass

def map_programs(station):
    if os.environ.get("MISSING_ALE") == station:
        raise Refused(f"{station}: its deploy map installs no ale-link")
    return {}

if __name__ == "__main__":
    with open(os.environ["CALLS"], "a") as fh:
        fh.write("__NAME__ " + " ".join("N" if a.isdigit() else a for a in sys.argv[1:]) + "\\n")   # a number: the word label step's age
    if os.environ.get("__UP___OUT"):
        print(os.environ["__UP___OUT"])
    sys.exit(int(os.environ.get("__UP___RC") or 0))
"""

# fake jitc_call.py (e19's call phase): record the call; print JITC_OUT; exit with JITC_RC; JITC_KILL=1 signals the menu
FAKE_JITC = """# fake jitc_call.py
import os, signal, sys
with open(os.environ["CALLS"], "a") as fh:
    fh.write("jitc " + " ".join(sys.argv[1:]) + "\\n")
if os.environ.get("JITC_KILL"):
    os.killpg(os.getpgrp(), signal.SIGINT)
if os.environ.get("JITC_OUT"):
    print(os.environ["JITC_OUT"])
sys.exit(int(os.environ.get("JITC_RC") or 0))
"""

# fake scan_services_leg.py: as FAKE_STEP; with --cleanup (choice 6's first step) SCAN_CLEANUP_OUT and SCAN_CLEANUP_RC
FAKE_SCAN = """# fake scan_services_leg.py: record the call; print and exit as its step, or as the cleanup with --cleanup
import os, sys
with open(os.environ["CALLS"], "a") as fh:
    fh.write("scan_services " + " ".join(sys.argv[1:]) + "\\n")
up = "SCAN_CLEANUP" if "--cleanup" in sys.argv[1:] else "SCAN_SERVICES"
if os.environ.get(up + "_OUT"):
    print(os.environ[up + "_OUT"])
sys.exit(int(os.environ.get(up + "_RC") or 0))
"""
# fake prekey_check.py (#228): records to PREKEY_CALLS only (so the call lists of the other tests stay as they were),
# prints PREKEY_OUT and exits PREKEY_RC
FAKE_PREKEY = """# fake prekey_check.py
import os, sys
ASK_S = 60
if __name__ == "__main__":
    if os.environ.get("CHECK_DEPLOYED"):
        from pathlib import Path
        stations = [sys.argv[sys.argv.index("--station") + 1]] if "--station" in sys.argv else ["gangleri", "har"]
        for st in stations:
            if "--quick" in sys.argv or "--defer-t2=" + st in sys.argv:
                continue
            with open(os.environ["CALLS"], "a") as fh:
                fh.write("prekey " + st + "\\n")
            if (Path.home() / (st + ".deployed")).read_text().strip() != os.environ["CHECK_DEPLOYED"]:
                print("FAIL " + st + " t2: checkout differs: run --fresh first")
                sys.exit(2)
    if os.environ.get("PREKEY_CALLS"):
        with open(os.environ["PREKEY_CALLS"], "a") as fh:
            fh.write("prekey\\n")
    if os.environ.get("PREKEY_OUT"):
        print(os.environ["PREKEY_OUT"])
    sys.exit(int(os.environ.get("PREKEY_RC") or 0))
"""
CLEANUP = "scan_services --cleanup"   # choice 6's first call, before the deploys

# Choice 6's unattended steps, in the order it runs them (after the voice step, before the transmit-path steps)
UNATTENDED = ("scan_services", "word_label", "payload_modes", "tx_read")


def called(n):
    """The call line of an unattended step's fake: the word label step is given the run's age (--since SECONDS, shown as N)."""
    return "word_label --since N" if n == "word_label" else f"{n} "


# Choice 6's last step, after the transmit-path steps: LQA by service (Tyr, 2026-12-08)
LQA = "lqa_service"
# Choice 6's LQA polling step (c_lqa_poll, #147), after the transmit-path steps and before LQA by service: one more
# tools/ale_leg.py call, with --lqa
COLLECTIVE_LEG = "leg --caller har --called gangleri --scanning --collective"
LQA_LEG = "leg --lqa --caller har --called gangleri"
LQA_POLL_STEP = ("LQA polling across the scan channels, and the call on the channel its LQA ranks best "
                 "(rx=/tx= read; into the dummy loads)")
LQA_STEP = ("LQA kept and reported per service, a test service beside the run's (last; one ALE call in the run's "
            "service, into the dummy loads)")

# Fake the local walk and remote harness. It records its call in CALLS only when WALK_RECORD is set (so the
# calls lists of the older tests stay as they are) and exits with WALK_RC_T0 / WALK_RC_T1.
FAKE_WALK = """# fake agent_walk.py: record the call (WALK_RECORD); exit with WALK_RC_<tier>
import os, subprocess, sys
HOST_SCRIPT_TIMEOUT_S = 60
CTL_SOCK = "/run/gale-rx/control.sock"
def line_call(path, req, timeout):
    from pathlib import Path
    key = Path.home() / "keyed"
    if path == CTL_SOCK:
        if req["cmd"] == "release":
            assert req["claim"] == "held"
            if os.environ.get("REAL_HANDLER"):
                key.unlink(missing_ok=True)
            return {"ok": True, "released": False}
        assert req["cmd"] == "status"
        held = key.exists()
        return {"ok": True, "radios": [{"transmit": True, "radioKeyed": held,
                "claim": {"claim": "held"} if held else None}]}
    if req["cmd"] == "unkey":
        assert path == "/run/gale-key/unkey.sock"
        return {"ok": True}
    assert path == "/run/gale-key/key.sock" and req["cmd"] == "status"
    if os.environ.get("UNKNOWN_LINES"):
        return {"ok": True, "keyed": False, "ptt_port": "held", "lines": None}
    return {"ok": True, "keyed": False, "ptt_port": "held", "lines": {"rts": False, "dtr": False}}

class StationIO:
    def __init__(self, station):
        self.station = station
    def manifest(self, early):
        return (int(self.station == os.environ.get("BAD_MANIFEST")), "")
if __name__ == "__main__":
    if sys.argv[1] == "preflight":
        if os.environ.get("NO_HOST"):
            print("REFUSED: remote T1: no free ondemand host: retry later")
            sys.exit(2)
        sys.exit(0)
    if os.environ.get("WALK_REQUIRE_STATIONS_FREE"):   # saga's bench tiers never hold the station lock (Alex, 2026-12-11)
        import fcntl
        with open(os.environ.get("GALE_STATION_LOCK") or os.path.join(os.environ["HOME"], "t9-station.lock"), "a") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit("choice 6 held the station lock through T0 and T1")
    if os.environ.get("WALK_RECORD"):
        with open(os.environ["CALLS"], "a") as fh:
            fh.write(os.path.basename(sys.argv[0])[:-3] + " " + " ".join(sys.argv[1:]) + "\\n")
    if "--from-saga" in sys.argv:   # the menu must hold the station lock for this walk
        import fcntl
        with open(os.environ.get("GALE_STATION_LOCK") or os.path.join(os.environ["HOME"], "t9-station.lock"), "a") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with open(os.environ["CALLS"], "a") as fh:
                    fh.write("T3-WITHOUT-THE-STATION-LOCK\\n")
            except OSError:
                pass
    if "--from-saga" in sys.argv and not int(os.environ.get("WALK_RC_T3") or 0):
        out = sys.argv[sys.argv.index("--summary-dir") + 1]
        os.makedirs(out, exist_ok=True)
        for name in ("last.txt", "last.json"):
            with open(os.path.join(out, name), "w") as fh:
                fh.write("PASS T3 from saga")
    sys.exit(int(os.environ.get("WALK_RC_" + sys.argv[2 if sys.argv[1] == "run" else 1].upper()) or 0))
"""

FAKE_PAIR = """# fake eng_pair.py: record the call; exit with PAIR_RC
import os, sys
with open(os.environ["CALLS"], "a") as fh:
    fh.write("pair " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("PAIR_RC") or 0))
"""

FAKE_LOGS = """# fake station_logs_compare.py: record the call and what its stdin held; exit with LOGS_RC
import os, sys
data = sys.stdin.read()
with open(os.environ["CALLS"], "a") as fh:
    if os.environ.get("SHOW_TMP"):
        fh.write("scratch " + "|".join(os.environ[k] for k in ("TMPDIR", "TMP", "TEMP")) + "\\n")
    fh.write("logs " + " ".join(sys.argv[1:]) + ("" if not data else " <stdin>") + "\\n")
sys.exit(int(os.environ.get("LOGS_RC") or 0))
"""

FAKE_SSH = """#!/usr/bin/env bash
# fake ssh: skip the options, record host and command, answer as a quiet station would
while [ "${1:-}" = -o ]; do shift 2; done
host=$1; shift
cmd="$*"
if [[ $cmd == *"python3 -I - leg-stop "* ]]; then
  echo "${cmd##* } $host" >> "$CALLS"
  cd "$HOME/repo" || exit 1
  exec python3 -I - leg-stop "$host" "${cmd##* }"
fi
if [[ ( -n ${MENU_PREFLIGHT:-} || -z ${STATION_HEAD:-} ) && $cmd == *"git --no-optional-locks status"* ]] && ! grep -q '^deploy ' "$CALLS"; then
  echo "${DEPLOY_HEAD:-$(git -C "$HOME/repo" rev-parse HEAD)}"
  exit 0
fi
if grep -q '^deploy ' "$CALLS"; then
  UNIT_DOWN_HOST=${LATER_UNIT_DOWN_HOST:-${UNIT_DOWN_HOST:-}}
  TEST_LEFT_HOST=${LATER_TEST_LEFT_HOST:-${TEST_LEFT_HOST:-}}
fi
if [[ $cmd == *installed.record* ]]; then echo "ssh $host install-read" >> "$CALLS"; else echo "ssh $host $cmd" >> "$CALLS"; fi
case $cmd in
  # tools/station_read.py (choice 6 finding 6): the units, the checkout, the WWV switch and the test-service probe
  'if test -f "$HOME/.local/state/marscom-install/installed.record"'*)
    [ "$host" = "${RECORD_FAIL_HOST:-}" ] && exit 255
    [[ " ${INSTALLED_HOSTS:-} " == *" $host "* ]] && echo marscom-installed || echo marscom-not-installed ;;
  'bash -c '*installed.record*)
    printf 'installed=yes\ncore=%s\nsrc=mARScom-station\npin mARScom-web %s\ncommit=%s\nedits=0\nstale=0\nverify=%s\n' \
      "${CORE_STATE:-active}" bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb "${STATION_COMMIT:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}" \
      "$([ "$host" = "${STALE_HOST:-}" ] && echo 1 || echo "${VERIFY_RC:-0}")" ;;
  *"for u in appliance-core.service gale-rx.service gale-key.service"*)
    echo active; [ "$host" = "${UNIT_DOWN_HOST:-}" ] && echo failed || echo active; echo active ;;
  "cd ~/greybeard-ale && git rev-parse HEAD && git --no-optional-locks status --porcelain --untracked-files=no")
    echo "${STATION_HEAD:-0000000000000000000000000000000000000000}"; [ "$host" = "${HAND_EDIT_HOST:-}" ] && echo " M tools/x.py"; exit 0 ;;
  "cd ~/greybeard-ale && python3 -I tools/wwv_hold.py status")
    echo "wwv-off ${WWV_SWITCH:-held}; defer-once no; scanner scan" ;;
  "systemctl is-active"*) [ "$host" = "${RT_ACTIVE_HOST:-}" ] && echo active || echo inactive; echo inactive ;;
  "python3 -I - on") cat > /dev/null; [ "${ALE_ON_RC:-0}" = 0 ] && echo "ALE answers ON" || echo "not turned on: refused"; exit "${ALE_ON_RC:-0}" ;;
  "python3 -I - off 4100")
    # FAKE_CORE_PORT: run the menu's own script here, against the test's fake core on that port
    if [ -n "${FAKE_CORE_PORT:-}" ]; then exec python3 -I - off "$FAKE_CORE_PORT"; fi
    cat > /dev/null; [ "${ALE_OFF_RC:-0}" = 0 ] && echo "ALE answers OFF" || echo "not turned off: no answer"; exit "${ALE_OFF_RC:-0}" ;;
  "python3 -I - own emcon 4100"|"python3 -I - left emcon 4100")
    if [ -n "${FAKE_CORE_PORT:-}" ]; then
      case "$*" in *" left emcon"*) own=left ;; *) own=own ;; esac
      exec python3 -I - "$own" emcon "$FAKE_CORE_PORT"; fi
    cat > /dev/null; [ "${EMCON_OFF_RC:-0}" = 0 ] && echo "EMCON OFF" || echo "not turned off: no answer"; exit "${EMCON_OFF_RC:-0}" ;;
  "python3 -I - grants 4100")
    if [ -n "${FAKE_CORE_PORT:-}" ]; then exec python3 -I - grants "$FAKE_CORE_PORT"; fi
    cat > /dev/null; [ "${GRANTS_OFF_RC:-0}" = 0 ] && echo "standing grants OFF (machine mode, auto-QSL, routing)" || echo "not turned off: no answer"; exit "${GRANTS_OFF_RC:-0}" ;;
  "python3 -I -")
    script=$(cat)
    case $script in   # test_service.py's station script (its probe, from tools/station_read.py), or Har's DUMMY LOAD read
      *test_dir*) [ "$host" = "${TEST_LEFT_HOST:-}" ] && echo '{"ok": true, "marker": "x", "service": "afmars"}' \
                    || echo '{"ok": true, "marker": null}' ;;
      *) echo "${HAR_DUMMY-ok 2026-11-30T00:00:00Z}" ;;
    esac ;;
  "cd ~/greybeard-ale && python3 -I tools/wwv_hold.py "*)
    # choice 6's WWV hold and release (tools/wwv_hold.py): WWV_HOLD_RC / WWV_RELEASE_RC, "WWV_FAIL_HOST" fails both there
    verb=${cmd##* }; v=WWV_${verb^^}_RC
    rc=${!v:-0}; [ "$host" = "${WWV_FAIL_HOST:-}" ] && rc=1
    echo "WWV $verb fake ($rc)"; exit "$rc" ;;
  "cd ~/greybeard-ale && "*)
    # the engineering kiosk: a script in the station's own checkout; the script on stdin is kept in ENG_STDIN
    echo "eng $host ${cmd#"cd ~/greybeard-ale && "}" >> "$CALLS"
    if [ -n "${ENG_STDIN:-}" ]; then cat > "$ENG_STDIN"; fi
    echo "fake $host script"; [ -z "${ENG_OUT:-}" ] || echo "$ENG_OUT"; exit "${ENG_RC:-0}" ;;
  "test ! -e /run/greybeard-eng/active")  # the engineering take-over's marker: ENG_ACTIVE_HOST has it, ENG_ASK_FAIL_HOST is unreachable
    [ "$host" = "${ENG_ASK_FAIL_HOST:-}" ] && exit 255
    [ "$host" = "${ENG_ACTIVE_HOST:-}" ] && exit 1
    exit 0 ;;
  "T=~/greybeard-ale/tools/eng_takeover.py;"*)  # the after-reboot step before an engineering choice
    echo "after-reboot $host" >> "$CALLS"; echo "${ENG_REBOOT_OUT:-}" ;;
  "date +%s") echo 1000 ;;   # the station's clock: T3 reads it before it starts the unit
  "sudo -n systemctl start gale-roundtrip")
    if [[ -n ${T3_INTERRUPT:-} ]]; then kill -TERM "$GALE_MENU_PARENT"; sleep 10; fi
    exit "${T3_START_RC:-0}" ;;
  "sudo -n systemctl --no-block stop gale-roundtrip") exit 0 ;;
  *"ExecMainStatus --value gale-roundtrip") echo "${T3_RC:-0}" ;;
  *"ExecMainStartTimestamp --value gale-roundtrip"*) echo "${T3_STARTED-1001}" ;;   # the unit's start, in epoch seconds
  "stat -c %Y "*) echo "${T3_LAST_MTIME-1002}" ;;
  "cat "*) echo "PASS T3 run" ;;
  *) echo "fake ssh: unexpected $cmd" >&2; exit 99 ;;
esac
"""

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t.invalid", "GIT_CONFIG_NOSYSTEM": "1"}


# No unit test reaches a real station: from some computers Gangleri and Har answer ssh. A stand-in ssh and scp are
# first on PATH for this whole file, and a test that reaches one with no stand-in of its own fails, on each computer.
NO_STATION = tempfile.TemporaryDirectory(prefix="no-station-", dir=os.environ.get("TMPDIR") or None)
for _tool in ("ssh", "scp"):
    with open(os.path.join(NO_STATION.name, _tool), "w") as _fh:
        _fh.write('#!/bin/sh\nprintf "%.120s\\n" "$*" >>"${0%/*}/calls"\nexit 255\n')
    os.chmod(os.path.join(NO_STATION.name, _tool), 0o755)
os.environ["PATH"] = NO_STATION.name + os.pathsep + os.environ.get("PATH", "")
_run_test = unittest.TestCase.run


def _no_station(test):
    calls = os.path.join(NO_STATION.name, "calls")
    if os.path.exists(calls):
        with open(calls) as fh:
            got = fh.read()
        os.remove(calls)
        test.fail("this test called ssh or scp with no stand-in of its own:\n" + got)


def _run_guarded(test, result=None):
    test.addCleanup(_no_station, test)  # registered first, so it runs after the test's own cleanups
    return _run_test(test, result)


unittest.TestCase.run = _run_guarded


class NoStationGuard(unittest.TestCase):
    def test_ssh_and_scp_are_the_stand_ins(self):
        for tool in ("ssh", "scp"):
            self.assertEqual(shutil.which(tool), os.path.join(NO_STATION.name, tool))

    def test_a_call_fails_the_test_that_made_it(self):
        subprocess.run(["ssh", "gangleri", "true"])
        with self.assertRaisesRegex(AssertionError, "gangleri"):
            _no_station(self)

def _write(path, text, exe=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if exe:
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Menu(unittest.TestCase):
    """A bare saga with main, the menu's checkout cloned from it (remote saga), and the fakes."""

    def setUp(self):
        isolate_station_files(self)
        self.tmp = tempfile.mkdtemp(prefix="test-menu.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = dict(GIT_ENV, PATH=os.path.join(self.tmp, "bin") + os.pathsep + os.environ.get("PATH", ""),
                        HOME=self.tmp, GALE_STATION_FILES=os.environ["GALE_STATION_FILES"],
                        CALLS=os.path.join(self.tmp, "calls"), MARSCOM_RESULTS="off")
        _write(os.path.join(self.tmp, "bin", "ssh"), FAKE_SSH, exe=True)
        open(self.env["CALLS"], "w").close()
        self.saga = os.path.join(self.tmp, "saga.git")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", self.saga)
        self.src = os.path.join(self.tmp, "src")
        self.git(self.tmp, "init", "-q", "-b", "main", self.src)
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            _write(os.path.join(self.src, "scripts", "test-menu.sh"), f.read(), exe=True)
        _write(os.path.join(self.src, "scripts", "deploy_station.sh"), FAKE_DEPLOY, exe=True)
        _write(os.path.join(self.src, "tools", "fresh_station.py"), FAKE_FRESH)
        shutil.copyfile(os.path.join(ROOT, "tools/fresh_station.py"), os.path.join(self.src, "tools/real_fresh.py"))
        with open(os.path.join(ROOT, "scripts", "station_values.py")) as f:   # real_fresh.py imports it
            _write(os.path.join(self.src, "scripts", "station_values.py"), f.read())
        _write(os.path.join(self.src, "tools", "ale_leg.py"), FAKE_LEG)
        _write(os.path.join(self.src, "tools", "voice_leg.py"), FAKE_VOICE)
        for tool in ("agent_walk.py", "harness.py"):
            _write(os.path.join(self.src, "tools", tool), FAKE_WALK)
        _write(os.path.join(self.src, "tools", "eng_pair.py"), FAKE_PAIR)
        _write(os.path.join(self.src, "tools", "station_logs_compare.py"), FAKE_LOGS)
        for real in ("station_read.py", "deploy_station.py", "station_files.py", "test_service.py", "test_slot.py", "leg_stop.py", "run_record.py", "ale_off.py"):   # the real read, over the fake ssh (no station)
            with open(os.path.join(ROOT, "tools", real)) as f:
                source = f.read()
                if real == "leg_stop.py":
                    # Only the fixture sees a private proc tree. A concurrent station
                    # run on the test host must still block a real menu's stop report.
                    self.proc = os.path.join(self.tmp, "proc")
                    os.mkdir(self.proc)
                    self.assertIn('Path("/proc")', source)
                    source = source.replace('Path("/proc")', 'Path.home().joinpath("proc")')
                _write(os.path.join(self.src, "tools", real), source)
        for name in ("standing", "emcon", "rlsu", "follow_on", "idle_cpu", "key_order", "air_steps", "frontend", *UNATTENDED, LQA):
            _write(os.path.join(self.src, "tools", f"{name}_leg.py"),
                   FAKE_STEP.replace("__NAME__", name).replace("__UP__", name.upper()))
        # The menu runs emcon_start.py before the first step that transmits: faked. At a run's end it sends the same
        # file to the station: the real code.
        with open(os.path.join(ROOT, "tools", "emcon_start.py")) as f:
            _write(os.path.join(self.src, "tools", "emcon_start.py"), FAKE_EMCON_START + f.read())
        _write(os.path.join(self.src, "tools", "first_send_live.py"),
               FAKE_STEP.replace("__NAME__", "first-send-live").replace("__UP__", "FIRST_SEND"))
        _write(os.path.join(self.src, "tools", "scan_services_leg.py"), FAKE_SCAN)
        _write(os.path.join(self.src, "tools", "prekey_check.py"), FAKE_PREKEY)
        _write(os.path.join(self.src, ".gitignore"), "local/\n")
        _write(os.path.join(self.src, "tools", "mode_table.py"), """
import os, sys
if sys.argv[1] == 'pick':
    if sys.argv[2] == 'steps':
        print('pick|[["rlsu","A>B"]]|rlsu|||steps:rlsu:gangleri')
    elif 'PLAN' in os.environ:
        print(os.environ['PLAN'])
    else:
        print('pick|[["600S","A>B"]]||600S||Payload:600S:gangleri')
elif sys.argv[1] == 'finish-menu':
    assert sys.argv[2] == os.environ['GALE_MENU_RUN']
    with open(os.path.join(os.environ['HOME'], 'finished'), 'a') as f:
        print(sys.argv[2], os.environ['GALE_MODE_LABEL'], sys.argv[4], file=f)
""")
        self.setup_src()
        self.git(self.src, "add", "-A")
        self.git(self.src, "commit", "-q", "-m", "A")
        self.git(self.src, "push", "-q", self.saga, "main")
        self.repo = os.path.join(self.tmp, "repo")
        self.clone()

    def setup_src(self):
        pass

    def clone(self):
        self.git(self.tmp, "clone", "-q", "-o", "saga", self.saga, self.repo)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", cwd, *args], env=dict(os.environ, **GIT_ENV, HOME=self.tmp),
                              capture_output=True, text=True, check=True).stdout.strip()

    def saga_moves(self, path="news.txt", text="B\n"):
        """A commit on saga's main that the menu's checkout does not have."""
        _write(os.path.join(self.src, path), text, exe=path.endswith(".sh"))
        self.git(self.src, "add", "-A")
        self.git(self.src, "commit", "-q", "-m", f"B: {path}")
        self.git(self.src, "push", "-q", self.saga, "main")
        return self.git(self.src, "rev-parse", "HEAD")

    def run_menu_process(self, cmd, *, env, timeout, input=None, stdin=None):
        if input is not None:
            stdin = subprocess.PIPE
        with subprocess.Popen(cmd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(input, timeout=timeout)
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)

    def menu(self, choice="6", answer=None, *, steps=(), **env):
        e = dict(self.env, MENU_PREFLIGHT="1", **env)
        if "STATION_HEAD" not in e and os.path.isdir(os.path.join(self.repo, ".git")):
            e["STATION_HEAD"] = self.head()   # the stations run what choice 6 deployed: this checkout's HEAD
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), choice, *steps],
                           env=e, timeout=60,
                           **({"input": answer} if answer is not None else {"stdin": subprocess.DEVNULL}))
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines() if not ln.startswith("ssh") or "start" in ln]
        return r, calls

    def head(self):
        return self.git(self.repo, "rev-parse", "HEAD")


class Pinned(Menu):
    steps = ("fresh-gangleri", "fresh-har", "ale")

    def test_prekey_after_fresh(self):
        pin = self.head()
        main = self.saga_moves()
        steps = ("fresh-gangleri", "fresh-har", "scan-cleanup", "t2-both", "rlsu", "ale", "follow-on")
        for expected, old, env in ((pin, main, {"GALE_DEPLOY_COMMIT": pin}), (main, pin, {})):
            with self.subTest(expected=expected):
                for st in ("gangleri", "har"):
                    _write(os.path.join(self.tmp, st + ".deployed"), old)
                _write(self.env["CALLS"], "")
                result, calls = self.menu("steps", steps=steps, TRACK_HEAD="1", CHECK_DEPLOYED=expected,
                                          DEPLOY_HEAD=old, **env)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(calls[:6], ["deploy --fresh --host gangleri", "prekey gangleri",
                                             "deploy --fresh --host har", "prekey har", CLEANUP, "fresh t2"])
                self.assertEqual([line.split()[0] for line in calls[6:9]], ["rlsu", "leg", "follow_on"])

    def test_prekey_checks_peer_before_fresh_and_stops_on_failed_recheck(self):
        head = self.head()
        _write(os.path.join(self.tmp, "har.deployed"), head)
        _write(os.path.join(self.tmp, "gangleri.deployed"), "c" * 40)
        for env in ({"GALE_DEPLOY_COMMIT": head}, {}):
            _write(self.env["CALLS"], "")
            # Without TRACK_HEAD the fake deploy reports success but leaves the old checkout.
            result, calls = self.menu("steps", steps=("fresh-gangleri", "scan-cleanup", "ale"),
                                      CHECK_DEPLOYED=head, **env)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("FAIL gangleri t2", result.stdout)
            self.assertEqual(calls[:3], ["prekey har", "deploy --fresh --host gangleri", "prekey gangleri"])
            self.assertNotIn(CLEANUP, calls)
            self.assertFalse(any(line.startswith("leg ") for line in calls))

    def test_missing_fresh_still_refuses_stale_peer(self):
        for env in ({"GALE_DEPLOY_COMMIT": self.head()}, {}):
            result, calls = self.menu("steps", steps=("fresh-gangleri", "scan-cleanup", "t2-both", "ale"),
                                      DEPLOY_HEAD="c" * 40, **env)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("har: checkout differs", result.stdout)
            self.assertIn("run --fresh first", result.stdout)
            self.assertEqual(calls, [])

    def test_pin_both_then_return_to_main(self):
        pin = self.head()
        main = self.saga_moves()
        for value, expected in (({"GALE_DEPLOY_COMMIT": pin[:8]}, pin), ({}, main)):
            result, _ = self.menu("steps", steps=self.steps, TRACK_HEAD="1", **value)
            self.assertEqual(result.returncode, 0, result.stdout)
            for st in ("gangleri", "har"):
                with open(os.path.join(self.tmp, st + ".deployed")) as f:
                    self.assertEqual(f.read().strip(), expected)
            self.assertEqual(self.head(), main)
            self.assertEqual(self.git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
            if value:
                with open(result.stdout.strip().split("log ")[-1]) as f:
                    self.assertEqual(f.readline().strip(), "PINNED " + pin)
                    log = f.read()
                for name in self.steps:
                    self.assertIn(f"== step {name} PINNED {pin[:12]}", log)
            else:
                self.assertNotIn("PINNED", result.stdout)

    def test_dev_flag_selects_only_the_reviewed_tip_and_pinned_restore(self):
        branch = "test/b52-revert-0b3105a2-b22db760"
        base = self.head()
        self.git(self.repo, "commit", "--allow-empty", "-m", "comparison")
        tip = self.head()
        self.git(self.saga, "fetch", self.repo, "HEAD:refs/heads/" + branch)
        self.git(self.repo, "checkout", "--detach", base)
        source = os.path.join(self.src, "tools", "station_read.py")
        with open(source) as f:
            guard = f.read()
        for key, value in (("DEV_BASE", base), ("DEV_PIN", tip)):
            guard = re.sub(rf'^{key} = ".*"$', f'{key} = "{value}"', guard, flags=re.M)
        main = self.saga_moves("tools/station_read.py", guard)
        for flags, expected in (((), tip), (("--restore-main",), main)):
            result, _ = self.menu("steps", steps=("--dev-branch", branch, *flags, *self.steps), TRACK_HEAD="1")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("PINNED " + expected, result.stdout)
            self.assertEqual(self.head(), main)
            for st in ("gangleri", "har"):
                with open(os.path.join(self.tmp, st + ".deployed")) as f:
                    self.assertEqual(f.read().strip(), expected)

    def test_pin_refuses_off_main_missing_and_choice_six(self):
        main = self.head()
        self.git(self.repo, "commit", "--allow-empty", "-m", "unmerged")
        other = self.head()
        self.git(self.repo, "checkout", "--detach", main)
        for choice, pin in (("steps", other), ("steps", "deadbeef"), ("steps", "HEAD"), ("6", main)):
            result, calls = self.menu(choice, steps=self.steps, GALE_DEPLOY_COMMIT=pin)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("REFUSED:", result.stdout)
            self.assertEqual(calls, [])

    def test_pin_preflight_refuses_schema_and_interface_drift(self):
        for path, reason in (("tools/migrate_store.py", "migration"), ("tools/gale_rx.py", "interface drift")):
            pin = self.head()
            self.saga_moves(path, "# changed")
            result, calls = self.menu("steps", steps=self.steps, GALE_DEPLOY_COMMIT=pin)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn(reason, result.stdout)
            self.assertEqual(calls, [])


class ModeMatrix(Menu):
    def test_first_send_requires_one_explicit_station(self):
        for args in [("steps", "first-send-live"), ("steps", "first-send-live", "ale"),
                     ("first-send-live", "--station", "invalid")]:
            result, calls = self.menu(args[0], steps=args[1:])
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("first-send-live har", calls)
        for choice, args in [("steps", ("first-send-live",)), ("first-send-live", ("--station", "har"))]:
            result, calls = self.menu(choice, steps=args, GALE_FIRST_SEND_STATION="har")
            self.assertEqual(result.returncode, 2)
            self.assertIn("person at the host", result.stdout)
            self.assertNotIn("first-send-live har", calls)
        master, slave = pty.openpty()
        try:
            result = self.run_menu_process(
                ["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), "first-send-live", "--station", "har"],
                env=dict(self.env, MENU_PREFLIGHT="1", STATION_HEAD=self.head()), timeout=60, stdin=slave)
        finally:
            os.close(slave)
            os.close(master)
        with open(self.env["CALLS"]) as log:
            calls = log.read().splitlines()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(calls.count("first-send-live har"), 1)
        self.assertIn("first-send-live: 0: exit 0", result.stdout)

    def test_invalid_steps_do_not_read_deployments(self):
        for steps in ((), ("bogus",)):
            result, _ = self.menu("steps", steps=steps, DEPLOY_HEAD="c" * 40)
            self.assertEqual(result.returncode, 2)
            self.assertIn("steps:", result.stdout)
            self.assertTrue(result.stdout.startswith("REFUSED: steps: "))
            self.assertNotIn("checkout differs", result.stdout)

    def test_cleanup_before_both_fresh_steps_allows_stale_deployments(self):
        steps = ("scan-cleanup", "fresh-gangleri", "fresh-har", "t2-both")
        result, _ = self.menu("steps", steps=steps, DEPLOY_HEAD="c" * 40)
        self.assertEqual(result.returncode, 0, result.stdout)
        for step in steps:
            self.assertIn(f"{step}: 0:", result.stdout)

    def test_deploy_mismatch_precedes_tiers_and_lock(self):
        old = "c" * 40
        line = f"gangleri: checkout differs (deployed {old[:12]}, checkout {self.head()[:12]}): run --fresh first"
        for choice, steps in (("mode-matrix", ()), ("6", ()), ("steps", ("voice",)), ("5", ()), ("e15", ()), ("e7", ("gangleri",))):
            with self.subTest(choice=choice):
                lock = os.path.join(self.tmp, "station.lock")
                result, calls = self.menu(choice, steps=steps, DEPLOY_HEAD=old, WALK_RECORD="1",
                                          GALE_STATION_LOCK=lock, MATRIX_FAKE="1", WALK_RC_T0="1")
                self.assertEqual(result.returncode, 2, result.stdout)
                lines = result.stdout.splitlines()
                self.assertEqual(lines[0], lines[-1])
                self.assertTrue(lines[0].startswith("REFUSED: "), lines)
                self.assertIn(line, lines[0])
                self.assertEqual(calls, [])
                self.assertFalse(os.path.exists(lock))

    def test_station_and_remote_failures_precede_bench_and_lock(self):
        for choice in ("6", "mode-matrix", "steps"):
            for failure in ({"PREKEY_RC": "1"}, {"NO_HOST": "1"}):
                if choice == "steps" and "NO_HOST" in failure:
                    continue
                lock = os.path.join(self.tmp, "lock")
                r, calls = self.menu(choice, steps=("voice",) if choice == "steps" else (),
                                     WALK_RECORD="1", GALE_STATION_LOCK=lock, **failure)
                self.assertEqual(r.returncode, 2, r.stdout)
                lines = r.stdout.splitlines()
                self.assertTrue(lines[0].startswith("REFUSED: "), lines)
                self.assertEqual(lines[0], lines[-1])
                self.assertIn("remote T1" if "NO_HOST" in failure else "station state", lines[0])
                self.assertFalse(os.path.exists(lock))
                self.assertEqual(calls, [])

    def test_station_state_failure_precedes_bench_and_setup(self):
        for choice, args in (("6", ()), ("steps", ("voice",)), ("mode-matrix", ())):
            r, calls = self.menu(choice, steps=args, UNIT_DOWN_HOST="har", WALK_RECORD="1")
            self.assertEqual(r.returncode, 2)
            self.assertEqual(len(r.stdout.splitlines()), 1)
            self.assertIn("har: gale-rx.service", r.stdout)
            self.assertEqual(calls, [])

    def test_manifest_failure_and_leading_fresh_exemption(self):
        result, calls = self.menu("steps", steps=("fresh-har",), BAD_MANIFEST="gangleri")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("gangleri: T2 manifest verification failed", result.stdout)
        self.assertEqual(calls, [])
        result, calls = self.menu("steps", steps=("fresh-har",), BAD_MANIFEST="har")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("deploy --fresh --host har", calls)

    def setup_src(self):
        for name in ("appa_tx.py", "live_110a.py", "services.py"):
            shutil.copyfile(os.path.join(ROOT, "tools", name), os.path.join(self.src, "tools", name))
        path = os.path.join("plans", "services", "amateur.json")
        os.makedirs(os.path.join(self.src, os.path.dirname(path)))
        shutil.copyfile(os.path.join(ROOT, path), os.path.join(self.src, path))
        with open(os.path.join(self.src, path)) as f:
            self.modes = json.load(f)["radio"]["payload_modes"]
        for script, flag, label in (("ale_leg", "--arq-mode", "ARQ"), ("payload_modes_leg", "--modes", "Payload")):
            path = os.path.join(self.src, "tools", script + ".py")
            with open(path) as f:
                original = f.read()
            fakes = f"""
import fcntl, os, sys
if sys.argv[1:2] == ['--arq-only'] or ({flag!r} in sys.argv and os.environ.get('MATRIX_FAKE')):
    mode = sys.argv[sys.argv.index({flag!r}) + 1]
    with open(os.path.join(os.environ['HOME'], 't9-station.lock'), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('the matrix did not hold the station lock')
    with open(os.environ['CALLS'], 'a') as f:
        f.write(f'matrix {{ {label!r} }} {{mode}}\\n')
    if os.environ.get("READY"):
        import signal, time
        from pathlib import Path
        root = Path.home()
        def drop(sig, frame):
            if not os.environ.get("STUCK"):
                (root / "keyed").unlink()
                (root / "dropped").touch()
            sys.exit(128 + sig)
        if os.environ.get("REAL_HANDLER"):
            sys.path.insert(0, str(Path(__file__).parent))
            import leg_stop
            leg_stop.install()
        else:
            signal.signal(signal.SIGTERM, drop)
        (root / "keyed").touch()
        (root / "pid").write_text(str(os.getpid()))
        (root / "pid").rename(os.environ["READY"])
        time.sleep(30)
    if mode == os.environ.get('MATRIX_REFUSE'):
        print('refused: LQA poll found no usable channel')
        sys.exit(2)
    rc = 7 if mode == os.environ.get('MATRIX_FAIL') else 0
    for direction in ('gangleri to har', 'har to gangleri'):
        verdict = 'FAIL' if rc else 'LINK QUALITY (#190)' if mode == '600S' else 'PASS'
        if {label!r} == 'Payload':
            assert '--matrix-start' in sys.argv
        print(f'{{ {label!r} }} {{mode}} {{direction}}: {{verdict}}')
    sys.exit(rc)
"""
            _write(path, fakes + original)

    def interrupt_matrix(self, sig, stuck="", wrapped=False):
        ready = os.path.join(self.tmp, "ready")
        env = dict(self.env, MENU_PREFLIGHT="1", STATION_HEAD=self.head(), READY=ready, MATRIX_FAKE="1",
                   T6_NO_T0_T1="1", T6_MATRIX_NO_SETUP="1", T6_MATRIX_PAYLOAD="none",
                   T6_MATRIX_ARQ="75L,600L", STUCK=stuck)
        cmd = ["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), "mode-matrix"]
        if wrapped:
            cmd = [sys.executable, "-I", os.path.join(self.repo, "tools", "test_slot.py"),
                   "_supervise", str(os.getpid()), "", *cmd]
        with subprocess.Popen(cmd, env=env, start_new_session=True, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as menu:
            try:
                end = time.monotonic() + 12
                while not os.path.exists(ready) and menu.poll() is None and time.monotonic() < end:
                    time.sleep(.02)
                if not os.path.exists(ready):
                    self.fail(menu.communicate(timeout=2)[0])
                with open(ready) as f:
                    pid = int(f.read())
                menu.send_signal(sig)
                menu.wait(timeout=12)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                output = menu.communicate(timeout=2)[0]
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(menu.pid, signal.SIGKILL)
        with open(os.path.join(self.tmp, "t9-station.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with open(self.env["CALLS"]) as f:
            calls = f.read()
        self.assertNotIn("matrix ARQ 600L", calls)
        for host in ("gangleri", "har"):
            self.assertIn("status " + host, calls)
        self.assertNotEqual(menu.returncode, 0)
        return output

    def test_term_parent_drops_key_and_reaps_matrix(self):
        output = self.interrupt_matrix(signal.SIGTERM)
        self.assertIn("stopped", output)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "dropped")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "keyed")))

    def test_int_reaches_leg_handler_and_supervisor(self):
        self.env["REAL_HANDLER"] = "1"
        self.assertIn("stopped", self.interrupt_matrix(signal.SIGINT))
        with open(self.env["CALLS"]) as f:
            calls = f.read().splitlines()
        for host in ("gangleri", "har"):
            self.assertEqual(calls.count("unkey " + host), 2)

    def test_term_during_remote_walk_stops_its_unit(self):
        result, _ = self.menu("steps", steps=("t3",), T3_INTERRUPT="1")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("stopped:", result.stderr)
        with open(self.env["CALLS"]) as f:
            self.assertIn("ssh gangleri sudo -n systemctl --no-block stop gale-roundtrip", f.read())

    def test_slot_supervisor_allows_menu_cleanup(self):
        self.assertIn("stopped", self.interrupt_matrix(signal.SIGTERM, wrapped=True))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "dropped")))

    def test_host_leg_outside_fake_station_does_not_block_stop(self):
        script = os.path.join(self.tmp, "payload_modes_leg.py")
        _write(script, "import time; time.sleep(30)")
        with subprocess.Popen([sys.executable, "-I", script]) as other:
            try:
                self.assertIn("stopped:", self.interrupt_matrix(signal.SIGTERM))
                self.assertIsNone(other.poll())
            finally:
                other.terminate()

    def test_other_leg_is_named_and_left_alone(self):
        script = os.path.join(self.tmp, "other_leg.py")
        _write(script, "import time; time.sleep(30)")
        with subprocess.Popen([sys.executable, "-I", script]) as other:
            try:
                os.symlink(f"/proc/{other.pid}", os.path.join(self.proc, str(other.pid)))
                output = self.interrupt_matrix(signal.SIGTERM)
                self.assertIn(f"other_leg.py PID {other.pid}", output)
                self.assertNotIn("stopped", output)
                self.assertIsNone(other.poll())
            finally:
                other.terminate()

    def test_missing_ptt_readback_refuses_stop(self):
        self.env["UNKNOWN_LINES"] = "1"
        output = self.interrupt_matrix(signal.SIGTERM)
        self.assertIn("gangleri: PTT", output)
        self.assertNotIn("stopped", output)

    def test_hup_refuses_stuck_key(self):
        output = self.interrupt_matrix(signal.SIGHUP, "har")
        self.assertIn("har: PTT", output)
        self.assertNotIn("stopped", output)

    def test_choice_6_passes_selections_to_only_the_two_steps(self):
        r, calls = self.menu(T6_PAYLOAD_MODES="4800S,600L", T6_ARQ_MODE="600L")
        self.assertIn("SKIP: first-send-live", r.stdout)
        self.assertIn("disk passphrase", r.stdout)
        self.assertFalse(any(line.startswith("first-send-live") for line in calls))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("payload_modes --modes 4800S,600L", calls)
        self.assertTrue(any(line.startswith("leg ") and line.endswith("--arq-mode 600L") for line in calls))

    def test_choice_6_refuses_unlisted_selection_before_setup(self):
        r, calls = self.menu(T6_PAYLOAD_MODES="600S,4800L")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("does not list payload mode 4800L", r.stdout)
        self.assertEqual(calls, [])

    def test_picker_limits_directions_and_labels_soak(self):
        for label in ("pick", "soak"):
            _write(self.env["CALLS"], "")
            plan = label + '|[["75S","B>A"]]||75S||Payload:75S:har'
            r, calls = self.menu("mode-matrix", PLAN=plan, MATRIX_FAKE="1", T6_MATRIX_NO_SETUP="1")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual([c for c in calls if c.startswith("matrix ")], ["matrix Payload 75S"])
            self.assertNotIn("Payload 75S gangleri to har:", r.stdout)
            with open(os.path.join(self.tmp, "finished")) as f:
                run, kind, code = f.readlines()[-1].split()
            self.assertEqual((kind, code), (label, "0"))
            with open(os.path.join(self.repo, "local/test-menu", run + ".log")) as log:
                prefix = "soak " if label == "soak" else ""
                self.assertIn(prefix + "Payload 75S har to gangleri: PASS", log.read())

    def test_picked_steps_and_empty_matrix(self):
        r, calls = self.menu("mode-matrix", PLAN="")
        self.assertEqual((r.returncode, calls), (0, []))
        r, calls = self.menu("mode-steps")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rlsu ", calls)
        self.assertNotIn("voice ", calls)

    def test_matrix_uses_setup_and_cleanup_and_continues_after_a_failure(self):
        r, calls = self.menu("mode-matrix", MATRIX_FAKE="1", MATRIX_FAIL="75S",
                             T6_MATRIX_PAYLOAD=",".join(self.modes))
        self.assertIn("SKIP: first-send-live", r.stdout)
        self.assertIn("disk passphrase", r.stdout)
        self.assertFalse(any(line.startswith("first-send-live") for line in calls))
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        arq_modes = [f"{rate}{il}" for rate in (75, 150, 300, 600, 1200, 2400) for il in "SL"]
        self.assertEqual([line for line in calls if line.startswith("matrix ")],
                         [f"matrix Payload {m}" for m in self.modes] + [f"matrix ARQ {m}" for m in arq_modes])
        appc = [f"C{rate}{il}" for rate in (3200, 4800, 6400, 8000, 9600)
                for il in ("US", "VS", "S", "M", "L", "VL")] + ["C12800US"]
        self.assertEqual(self.modes[-31:], appc)
        first = calls.index("matrix Payload 600S")
        self.assertEqual(calls[:5], [CLEANUP, "deploy --fresh --host gangleri", "deploy --fresh --host har",
                                     "fresh t2", "frontend "])
        self.assertTrue(any("systemctl start gale-roundtrip" in line for line in calls[:first]))
        summary = r.stdout.split("== Payload and 5066 mode matrix\n")[1].splitlines()[:-1]
        self.assertEqual(len(summary), 2 * (len(self.modes) + len(arq_modes)))
        self.assertIn("Payload 600S gangleri to har: LINK QUALITY (#190)", summary)
        self.assertIn("Payload D7S gangleri to har: PASS", summary)
        self.assertIn("Payload D7S har to gangleri: PASS", summary)
        for mode in appc:
            self.assertIn(f"Payload {mode} gangleri to har: PASS", summary)
            self.assertIn(f"Payload {mode} har to gangleri: PASS", summary)
        self.assertIn("ARQ 75S har to gangleri: FAIL", summary)
        self.assertIn("ARQ 2400L har to gangleri: PASS", summary)
        with open(self.env["CALLS"]) as f:
            all_calls = f.read().splitlines()
        self.assertIn("ssh har python3 -I - own emcon 4100", all_calls[all_calls.index("matrix ARQ 2400L"):])

    def check_matrix(self, payload, arq, expected):
        r, calls = self.menu("mode-matrix", MATRIX_FAKE="1", T6_MATRIX_PAYLOAD=payload, T6_MATRIX_ARQ=arq)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([line for line in calls if line.startswith("matrix ")], expected)

    def test_matrix_no_setup_starts_with_first_mode_after_prekey(self):
        r, calls = self.menu("mode-matrix", MATRIX_FAKE="1", T6_MATRIX_NO_SETUP="1",
                             T6_MATRIX_PAYLOAD="600S", T6_MATRIX_ARQ="none",
                             PREKEY_CALLS=self.env["CALLS"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["prekey", "prekey", "matrix Payload 600S"])
        self.assertIn("skipping scan cleanup, --fresh, T2, front end and T3", r.stdout)
        with open(self.env["CALLS"]) as f:
            all_calls = f.read().splitlines()
        self.assertIn("ssh har python3 -I - own emcon 4100", all_calls[all_calls.index("matrix Payload 600S"):])

    def test_matrix_no_setup_refuses_before_setup_or_modes(self):
        head = self.head()[:12]
        for failure, reason in (
            ({"DEPLOY_HEAD": "c" * 40}, f"gangleri is deployed at {'c' * 12}, checkout is {head}"),
            ({"BAD_MANIFEST": "har"}, f"har is deployed at {head}, checkout is {head} (T2 manifest verification failed)"),
        ):
            with self.subTest(failure=failure):
                r, calls = self.menu("mode-matrix", MATRIX_FAKE="1", T6_MATRIX_NO_SETUP="1",
                                     WALK_RECORD="1", PREKEY_CALLS=self.env["CALLS"], **failure)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual(r.stdout.strip(), f"REFUSED: mode-matrix: T6_MATRIX_NO_SETUP=1 but {reason}: "
                                 "run without it (or --fresh)")
                self.assertEqual(calls, [])

    def test_matrix_poll_refusal_does_not_invent_mode_failures(self):
        r, calls = self.menu("mode-matrix", MATRIX_FAKE="1", MATRIX_REFUSE="600S",
                             T6_MATRIX_PAYLOAD="600S,75S", T6_MATRIX_ARQ="none")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refused: LQA poll found no usable channel", r.stdout)
        self.assertNotIn("Payload 600S gangleri to har: FAIL", r.stdout)
        self.assertNotIn("matrix Payload 75S", calls)

    def test_matrix_payload_only(self):
        self.check_matrix("600S", "none", ["matrix Payload 600S"])

    def test_matrix_arq_only(self):
        self.check_matrix("none", "75L", ["matrix ARQ 75L"])

    def test_matrix_subset(self):
        self.check_matrix("D7S,600S", "600L,75S", ["matrix Payload D7S", "matrix Payload 600S",
                                                  "matrix ARQ 600L", "matrix ARQ 75S"])

    def test_matrix_refuses_bad_modes_before_setup(self):
        for payload, arq, why in (("600S,4800L", "none", "does not list payload mode 4800L"),
                                  ("600S", "75S,D7S", "ARQ mode must be one of")):
            with self.subTest(payload=payload, arq=arq):
                r, calls = self.menu("mode-matrix", MATRIX_FAKE="1",
                                     T6_MATRIX_PAYLOAD=payload, T6_MATRIX_ARQ=arq)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(why, r.stdout)
                self.assertEqual(calls, [])

    def test_t2_stops_all_chains_and_runs_cleanup(self):
        for choice in ("6", "steps", "mode-matrix"):
            for code, verdict in ((1, "FAIL"), (2, "REFUSED")):
                with self.subTest(choice=choice, verdict=verdict):
                    open(self.env["CALLS"], "w").close()
                    steps = ("fresh-gangleri", "fresh-har", "t2-both", "t3", "ale", "voice", "air-steps")
                    r, calls = self.menu(choice, steps=steps if choice == "steps" else (),
                                         T2_BOTH_RC=str(code), MATRIX_FAKE="1")
                    self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                    self.assertIn(f"stopped: T2 gate {verdict} (both stations, exit {code})", r.stdout)
                    # Nothing after T2 except cleanup, including when no frontend step was requested.
                    after = calls[calls.index("fresh t2") + 1:]
                    self.assertCountEqual(after, ["unkey gangleri", "unkey har", "status gangleri", "status har"])
                    with open(self.env["CALLS"]) as f:
                        lines = f.read().splitlines()
                    ends = lines[lines.index("fresh t2") + 1:]
                    for st in ("gangleri", "har"):
                        self.assertIn(f"ssh {st} python3 -I - off 4100", ends)
                        self.assertIn(f"ssh {st} cd ~/greybeard-ale && python3 -I tools/wwv_hold.py release", ends)

    def test_matrix_setup_failure_stops_before_modes_and_still_cleans_up(self):
        r, calls = self.menu("mode-matrix", MATRIX_FAKE="1", T2_BOTH_RC="7")
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertFalse(any(line.startswith("matrix ") for line in calls))
        with open(self.env["CALLS"]) as f:
            self.assertIn("ssh har python3 -I - left emcon 4100", f.read().splitlines())


class StandingGrantsReadyStep(Menu):
    def test_menu_lists_no_operator_step_and_dispatches_nothing(self):
        """Alex, 2026-12-03 ("Script both"): stage 5's watched follow-up is choice 6's own step now."""
        result = self.run_menu_process(
            ["bash", os.path.join(self.repo, "scripts", "test-menu.sh")],
            input="q\n", env=self.env, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("follow-up", result.stdout)
        self.assertIn("the station runs itself (stage 5),\n     EMCON revokes every grant (stage 5), RLSU (stage 6), follow-on, "
                      "the station voice step", result.stdout)
        with open(self.env["CALLS"]) as calls:
            self.assertEqual(calls.read(), "")


ENTER = "sudo -n python3 -I tools/eng_takeover.py enter -- python3 -I tools/eng_direct.py"


class Engineering(Menu):
    """Alex, 2026-12-04: the engineering kiosk is choices of this menu, each on one station from its own checkout,
    ending in the script's exit code. It asks nothing. Design v2 section D: every choice but e12 runs inside the
    take-over (eng_takeover.py enter -- eng_direct.py eN); e12 stays on the appliance path; e15 (#133)
    runs both stations from saga (tools/eng_pair.py)."""

    def setup_src(self):
        _write(os.path.join(self.src, "tools", "jitc_call.py"), FAKE_JITC)

    def run_menu(self, *args, **env):
        open(self.env["CALLS"], "w").close()
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), *args],
                           env=dict(self.env, **env), timeout=30,
                           stdin=subprocess.DEVNULL)
        with open(self.env["CALLS"]) as f:
            lines = f.read().splitlines()
        return r, lines

    @staticmethod
    def ran(lines):
        return [ln for ln in lines if ln.startswith(("eng", "pair", "logs", "jitc"))]

    def test_the_menu_lists_the_engineering_kiosk(self):
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh")], input="q\n", env=self.env,
                           timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Engineering kiosk", r.stdout)
        for line in ("e1   PC checks (scripts/m4_measure.sh --pc)", "e12  Bench key, then PTT line",
                     "e13  LDG tune walk (tools/ldg_tune_walk.py --take-over)", "e14  Sweep leak check, #132",
                     "e15  Har's sweep leak on Har's own SDR, else Gangleri's, #133", "takes the\n  station over from the appliance",
                     "e18  RSP leakage into the radio's receive audio, keys nothing",
                     "e19  JITC ALE scan test on the station's SDR scanner",
                     "e16  Every dev and tester station's ALE word logs compared over the last 24h "
                     "(tools/station_logs_compare.py)", '"e16 --since 6h" for another delta'):
            self.assertIn(line, r.stdout)

    def test_read_only_choices_run_inside_the_take_over(self):
        for choice, st in (("e1", "gangleri"), ("e2", "har"), ("e3", "gangleri"), ("e4", "har"), ("e5", "gangleri"),
                           ("e6", "gangleri"), ("e18", "gangleri"), ("e18", "har")):
            r, lines = self.run_menu(choice, st)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.ran(lines), [f"eng {st} {ENTER} {choice}"])
            self.assertFalse([ln for ln in lines if "systemctl is-active" in ln], "a read-only choice keys nothing")
            self.assertIn(f"choice {choice}: exit 0; log ", r.stdout)
            self.assertTrue(any(n.endswith(f"-{choice}-{st}.log") for n in os.listdir(os.path.join(self.repo, "local",
                                                                                                  "test-menu"))))

    def test_the_script_s_exit_is_the_choice_s(self):
        r, calls = self.menu("e2", ENG_RC="1")
        self.assertEqual(r.returncode, 2, "no station named")
        self.assertIn("REFUSED: e2: name the station: e2 gangleri or e2 har; nothing was run", r.stdout)
        self.assertEqual(calls, [])
        r, _ = self.run_menu("e2", "har", ENG_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Radio identify on har: exit 1", r.stdout)
        r, _ = self.run_menu("e9", "gangleri", ENG_RC="5")
        self.assertEqual(r.returncode, 5, "PTT off not confirmed is the choice's exit")

    def test_the_front_end_runs_inside_the_take_over_with_nothing_on_stdin(self):
        script = os.path.join(self.tmp, "frontend.py")
        r, lines = self.run_menu("e5", "gangleri", ENG_STDIN=script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.ran(lines), [f"eng gangleri {ENTER} e5"])
        with open(script) as f:
            self.assertEqual(f.read(), "", "no script goes on stdin now")

    def test_keyed_choices_check_for_a_round_trip_then_run_inside_the_take_over(self):
        for choice in ("e7", "e8", "e9", "e10", "e11", "e13", "e14"):
            r, lines = self.run_menu(choice, "gangleri")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.ran(lines), [f"eng gangleri {ENTER} {choice}"])
            self.assertIn("ssh gangleri systemctl is-active gale-roundtrip.service gale-roundtrip-preflight.service; true",
                          lines)
            self.assertNotIn("ssh har systemctl is-active gale-roundtrip.service gale-roundtrip-preflight.service; true",
                             lines)

    def test_a_round_trip_running_refuses_a_keyed_choice(self):
        r, lines = self.run_menu("e8", "gangleri", RT_ACTIVE_HOST="gangleri")
        self.assertEqual(r.returncode, 2)
        self.assertIn("is active", r.stdout)
        self.assertEqual(self.ran(lines), [])

    def test_e12_stays_on_the_appliance_path(self):
        r, lines = self.run_menu("e12", "gangleri")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.ran(lines), [
                                           "eng gangleri python3 -I tools/bench_steps.py both"])
        self.assertFalse([ln for ln in lines if "eng_takeover.py enter" in ln])

    def test_a_keyed_script_s_refusal_is_the_choice_s_exit(self):
        r, _ = self.run_menu("e7", "har", ENG_RC="2")
        self.assertEqual(r.returncode, 2)
        self.assertIn("TX passband on har: exit 2", r.stdout)

    def test_e4_passes_since_through_and_nothing_else(self):
        r, lines = self.run_menu("e4", "gangleri", "--since", "2026-12-04T18:00Z")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.ran(lines), [f"eng gangleri {ENTER} e4 --since 2026-12-04T18:00Z"])
        for args in (["e4", "gangleri", "--count", "3"], ["e2", "gangleri", "--since", "2026-12-04T18:00Z"],
                     ["e4", "gangleri", "--since"]):
            r, lines = self.run_menu(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("nothing was run", r.stdout)
            self.assertFalse([ln for ln in lines if ln.startswith("eng")])

    def test_e3_passes_input_a_or_c_through_and_nothing_else(self):
        for x in ("A", "C"):
            r, lines = self.run_menu("e3", "gangleri", "--input", x)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.ran(lines), [f"eng gangleri {ENTER} e3 --input {x}"])
        for args in (["e3", "gangleri", "--input", "B"], ["e3", "gangleri", "--input", "H"],
                     ["e3", "gangleri", "--input"], ["e4", "gangleri", "--input", "A"]):
            r, lines = self.run_menu(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("nothing was run", r.stdout)
            self.assertFalse([ln for ln in lines if ln.startswith("eng")])

    def test_e15_runs_the_pair_from_saga_after_both_after_reboot_steps(self):
        for args in (["e15"], ["e15", "both"]):
            r, lines = self.run_menu(*args, PAIR_RC="1")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertEqual(self.ran(lines), ["pair "])
            self.assertEqual([ln for ln in lines if ln.startswith("after-reboot")],
                             ["after-reboot gangleri", "after-reboot har"])
            for host in ("gangleri", "har"):
                self.assertIn(f"ssh {host} systemctl is-active gale-roundtrip.service gale-roundtrip-preflight.service; "
                              "true", lines)
            self.assertIn("#133 on both stations: exit 1", r.stdout)

    def test_e15_cross_runs_the_pair_with_the_keyer_named(self):
        for st in ("har", "gangleri"):
            r, lines = self.run_menu("e15", "--cross", st)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.ran(lines), [f"pair --cross {st}"])
            self.assertEqual([ln for ln in lines if ln.startswith("after-reboot")],
                             ["after-reboot gangleri", "after-reboot har"])
        for args in (["e15", "--cross"], ["e15", "--cross", "voror"], ["e15", "--cross", "har", "x"]):
            r, lines = self.run_menu(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("nothing was run", r.stdout)
            self.assertEqual(self.ran(lines), [])
        r, lines = self.run_menu("e15", "--cross", "har", RT_ACTIVE_HOST="gangleri")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.ran(lines), [])

    def test_e15_refuses_one_station_and_a_round_trip(self):
        r, lines = self.run_menu("e15", "gangleri")
        self.assertEqual(r.returncode, 2)
        self.assertIn("e15 runs on both stations", r.stdout)
        self.assertEqual(self.ran(lines), [])
        r, lines = self.run_menu("e15", RT_ACTIVE_HOST="har")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.ran(lines), [])

    def test_menu_exports_local_scratch(self):
        for job in ("", os.path.join(self.tmp, "job")):
            expected = os.path.realpath(os.path.join(job or os.path.join(self.repo, ".t"), "tmp"))
            r, lines = self.run_menu("e16", SHOW_TMP="1", CLAUDE_JOB_DIR=job, TMPDIR="/tmp")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("scratch " + "|".join([expected] * 3), lines)
            self.assertTrue(os.path.isdir(expected))

    def test_e16_compares_the_station_logs_from_saga_and_keys_nothing(self):
        """Alex, 2026-12-06: tools/station_logs_compare.py in the engineering kiosk's toolkit. It runs on saga with
        nothing on its stdin: no ssh from the menu, no round-trip check, no take-over."""
        for args, want, rc in ((["e16"], "logs ", "0"), (["e16", "--since", "6h"], "logs --since 6h", "1"),
                               (["e16", "--since", "6h; x"], "logs --since 6h; x", "2")):
            r, lines = self.run_menu(*args, LOGS_RC=rc)
            self.assertEqual(r.returncode, int(rc), r.stdout + r.stderr)
            self.assertEqual(self.ran(lines), [want], "one argument, passed through whole; the tool checks it")
            self.assertFalse([ln for ln in lines if ln.startswith(("ssh", "after-reboot"))], "nothing asked of a station")
            if rc == "2":
                self.assertTrue(r.stdout.startswith("REFUSED: e16: "))
                self.assertEqual(len(r.stdout.splitlines()), 1)
                continue
            self.assertIn(f"station logs compared: exit {rc}", r.stdout)
            self.assertIn(f"choice e16: exit {rc}; log ", r.stdout)

    def test_e16_refuses_a_station_and_extra_arguments(self):
        for args in (["e16", "gangleri"], ["e16", "har"], ["e16", "both"], ["e16", "--since"],
                     ["e16", "--since", ""], ["e16", "--since", "6h", "x"], ["e16", "--station", "har"]):
            r, lines = self.run_menu(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("REFUSED: e16: e16 takes no ", r.stdout)
            self.assertIn("nothing was run", r.stdout)
            self.assertEqual(lines, [], args)

    def test_e17_interlocked_pair(self):
        args = ("e17","--payload","600S","D3S","--count","1")
        r, lines = self.run_menu(*args)
        self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        self.assertEqual(self.ran(lines),["pair --payload 600S D3S --count 1"])
        for station in ("har","gangleri"):
            r, lines = self.run_menu(*args,RT_ACTIVE_HOST=station)
            self.assertEqual(r.returncode,2)
            self.assertEqual(self.ran(lines),[])

    def reports(self):
        root = os.path.join(self.repo, "local", "jitc-scan")
        out = []
        for d in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            with open(os.path.join(root, d, "report.txt")) as f:
                out.append(f.read())
        return out

    def test_e19_a_refused_take_over_is_not_measured(self):
        r, lines = self.run_menu("e19", "gangleri", ENG_RC="2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.ran(lines), [f"eng gangleri {ENTER} e19"])
        self.assertIn("NOT MEASURED: the scan rate phase gave no result (exit 2)", self.reports()[-1])

    def test_e19_with_call_runs_the_call_after_the_take_over_and_turns_answers_off(self):
        for call_rc, verdict in ((0, "PASS"), (1, "FAIL"), (2, "NOT MEASURED")):
            with self.subTest(verdict=verdict):
                r, lines = self.run_menu("e19", "gangleri", "--with-call", "har", ENG_OUT="e19 RESULT: PASS",
                                         JITC_OUT=f"e19 call RESULT: {verdict}", JITC_RC=str(call_rc),
                                         GALE_CHROME="/bin/true")
                self.assertEqual(r.returncode, call_rc, r.stdout + r.stderr)
                self.assertEqual(self.ran(lines), [f"eng gangleri {ENTER} e19",
                                                   "jitc --caller har --called gangleri"])
                self.assertIn("ALE answers off on both stations", r.stdout)
                self.assertIn(f"e19 call RESULT: {verdict}", self.reports()[-1])

    def test_e19_with_call_and_no_dummy_load_takes_no_station_over(self):
        r, lines = self.run_menu("e19", "gangleri", "--with-call", "har", HAR_DUMMY="none", GALE_CHROME="/bin/true")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.ran(lines), [])

    def test_e19_interrupted_in_the_call_still_turns_answers_off(self):
        r, lines = self.run_menu("e19", "gangleri", "--with-call", "har", ENG_OUT="e19 RESULT: PASS",
                                 JITC_KILL="1", GALE_CHROME="/bin/true")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.env["CALLS"]) as f:
            self.assertIn("ssh har python3 -I - own emcon 4100", f.read().splitlines())

    def test_e19_takes_only_har_as_the_caller_and_only_on_gangleri(self):
        for args in (("e19", "har", "--with-call", "har"), ("e19", "gangleri", "--with-call", "gangleri"),
                     ("e19", "gangleri", "--since", "x")):
            r, lines = self.run_menu(*args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("nothing was run", r.stdout)
            self.assertEqual(self.ran(lines), [])

    def test_an_unknown_engineering_choice(self):
        r, calls = self.menu("e20")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no choice e20", r.stdout)

    def test_the_interactive_menu_takes_the_choice_and_the_station_on_one_line(self):
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh")], input="e2 gangleri\nq\n",
                           env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("choice e2: exit 0", r.stdout)
        with open(self.env["CALLS"]) as f:
            self.assertIn(f"eng gangleri {ENTER} e2", f.read())


class EngineeringTakeOver(Menu):
    """design-v2 A: choices 5 and 6 refuse (exit 2) while either station is in the engineering take-over (its marker
    /run/greybeard-eng/active), or when that cannot be asked; before an engineering choice the menu runs the
    after-reboot step (tools/eng_takeover.py status, then leave --after-reboot when a saved state waits)."""

    def test_choice_6_refuses_before_anything_while_a_station_is_taken_over(self):
        for host in ("gangleri", "har"):
            open(self.env["CALLS"], "w").close()
            r, calls = self.menu("6", ENG_ACTIVE_HOST=host)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(f"REFUSED: choice6: {host}: the engineering take-over is active", r.stdout)
            self.assertEqual(calls, [], "no --fresh, no round trip")

    def test_choice_5_refuses_while_a_station_is_taken_over(self):
        r, calls = self.menu("5", ENG_ACTIVE_HOST="har")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("REFUSED: T2: har: the engineering take-over is active", r.stdout)
        self.assertNotIn("ssh gangleri sudo -n systemctl start gale-roundtrip-preflight", calls)

    def test_a_station_that_cannot_be_asked_refuses(self):
        r, calls = self.menu("6", ENG_ASK_FAIL_HOST="gangleri")
        self.assertEqual(r.returncode, 2)
        self.assertIn("gangleri: cannot be asked whether the engineering take-over is active", r.stdout)
        self.assertEqual(calls, [])

    def test_no_marker_runs_as_before(self):
        r, calls = self.menu("6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls[:2], [CLEANUP, "deploy --fresh --host gangleri"])
        with open(self.env["CALLS"]) as f:
            raw = f.read()
        for host in ("gangleri", "har"):
            self.assertIn(f"ssh {host} test ! -e /run/greybeard-eng/active", raw)

    def test_an_engineering_choice_runs_the_after_reboot_step_first(self):
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), "e2", "har"],
                           env=dict(self.env, ENG_REBOOT_OUT="eng-takeover: dial set back to channel X (amateur)"),
                           timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines() if ln.startswith(("after-reboot", "eng "))]
        self.assertEqual(calls, ["after-reboot har", f"eng har {ENTER} e2"])
        self.assertIn("har: engineering take-over, after a reboot: eng-takeover: dial set back", r.stdout)


class Choice6(Menu):
    def test_all_pass_runs_both_fresh_then_t2_on_both_then_t3(self):
        r, calls = self.menu()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, [CLEANUP, "deploy --fresh --host gangleri", "deploy --fresh --host har", "fresh t2", "frontend ",
                                 "ssh gangleri sudo -n systemctl start gale-roundtrip",
                                 "leg --caller har --called gangleri --scanning --reply-windows --sis-delivery",
                                 "standing ", "emcon ", "rlsu ", "follow_on ", "voice ", *(called(n) for n in UNATTENDED),
                                 COLLECTIVE_LEG, "key_order ", "air_steps ", LQA_LEG, f"{LQA} "])
        self.assertIn("--fresh gangleri (deploy, T2 on gangleri): exit 0", r.stdout)
        self.assertIn("--fresh har (deploy, T2 on har): exit 0", r.stdout)
        self.assertIn("T2 on both stations: exit 0", r.stdout)
        self.assertIn("T3 round trip: exit 0", r.stdout)
        self.assertIn("choice 6: exit 0", r.stdout)

    def test_choice_6_does_not_run_the_idle_cpu_check(self):
        """Alex, 2026-12-06 ("Idle CPU check on its own"): choice 6 ends at the standing grants step."""
        r, calls = self.menu(IDLE_CPU_RC="3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("idle_cpu ", calls)
        self.assertNotIn("Idle CPU", r.stdout)
        self.assertIn("Standing grants off on both stations: exit 0", r.stdout)

    def check_unkey(self, calls):
        self.assertCountEqual(calls[-4:-2], ["unkey gangleri", "unkey har"])
        self.assertCountEqual(calls[-2:], ["status gangleri", "status har"])
        return calls[:-4]

    def test_gangleri_fresh_failure_allows_har_but_blocks_t2_and_t3(self):
        r, calls = self.menu(FRESH_RC_gangleri="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.check_unkey(calls), [CLEANUP, "deploy --fresh --host gangleri", "deploy --fresh --host har"])
        self.assertIn("--fresh har (deploy, T2 on har): exit 0", r.stdout)
        self.assertIn("T2 on both stations: not run", r.stdout)
        self.assertIn("T3 round trip: not run", r.stdout)

    def test_har_fresh_refused_stops_before_t2_on_both_and_t3(self):
        r, calls = self.menu(FRESH_RC_har="2")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.check_unkey(calls), [CLEANUP, "deploy --fresh --host gangleri", "deploy --fresh --host har"])
        self.assertIn("T2 on both stations: not run", r.stdout)
        self.assertIn("T3 round trip: not run", r.stdout)

    def test_t2_on_both_fails_stops_before_t3_with_its_code(self):
        r, calls = self.menu(T2_BOTH_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.check_unkey(calls), [CLEANUP, "deploy --fresh --host gangleri", "deploy --fresh --host har", "fresh t2"])
        self.assertIn("T2 on both stations: exit 1", r.stdout)
        self.assertIn("T3 round trip: not run", r.stdout)

    def test_t3_exit_code_is_the_menu_exit_code(self):
        r, _ = self.menu(T3_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("T3 round trip: exit 1", r.stdout)
        self.assertIn(f"{VoiceStep.STEP}: exit 0", r.stdout)

    def test_dummy_load_not_confirmed_refuses_without_asking(self):
        r, calls = self.menu(HAR_DUMMY="none")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("ssh gangleri sudo -n systemctl start gale-roundtrip", calls)
        self.assertIn("T3 round trip: exit 2", r.stdout)

    def test_log_holds_the_steps(self):
        self.menu()
        logdir = os.path.join(self.repo, "local", "test-menu")
        logs = [f for f in os.listdir(logdir) if f.endswith("-6.log")]
        self.assertEqual(len(logs), 1)
        with open(os.path.join(logdir, logs[0])) as f:
            text = f.read()
        self.assertIn("T2 on both stations: exit 0", text)
        self.assertIn("T3 round trip: exit 0", text)

    def test_choice_6_starts_with_cleanup_and_deploy(self):
        r, calls = self.menu()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls[:2], [CLEANUP, "deploy --fresh --host gangleri"])
        steps = r.stdout[r.stdout.index("== steps"):].splitlines()[1:]
        self.assertEqual(steps[0], "--fresh gangleri (deploy, T2 on gangleri): exit 0")


class Harness203(Menu):
    """Issue #203, choice 6's harness defects: T3's result tied to its own run (item 1), the busy check before the cleanup
    (item 6), T0 and T1 before station setup (item 10), the WWV hold line (item 8)."""

    def all_calls(self):
        with open(self.env["CALLS"]) as f:
            return f.read().splitlines()

    def test_t3_fails_when_systemctl_start_fails_though_the_unit_reads_0(self):
        r, _ = self.menu(T3_START_RC="1", T3_RC="0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("T3 FAILED: systemctl start gale-roundtrip exited 1", r.stdout)
        self.assertIn("T3 round trip: exit 1", r.stdout)

    def test_t3_start_that_fails_with_the_units_own_failing_status_returns_that_status(self):
        r, _ = self.menu(T3_START_RC="1", T3_RC="2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_t3_fails_on_an_old_result(self):
        for env, what in (({"T3_STARTED": "999"}, "the unit's last start"), ({"T3_LAST_MTIME": "999"}, "last.txt")):
            r, _ = self.menu(**env)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("an old result", r.stdout)
            self.assertIn(what, r.stdout)
            self.assertNotIn("PASS T3 run", r.stdout, "an old last.txt is not shown as this run's")

    def test_t3_fails_when_the_start_time_cannot_be_read(self):
        r, _ = self.menu(T3_STARTED="")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("not shown to be this run's", r.stdout)

    def test_local_t0_and_remote_t1_after_deploy_check_before_setup(self):
        r, _ = self.menu(WALK_RECORD="1", WALK_REQUIRE_STATIONS_FREE="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = [c for c in self.all_calls() if not c.startswith("ssh") or "start" in c]
        self.assertEqual(calls[:2], ["agent_walk t0 --slot gate", "harness run t1 --remote --slot choice6"])
        self.assertEqual(calls[2], CLEANUP)
        self.assertIn("T0 and T1, before any station is touched (ROADMAP 4.1 rule 9): t0 exit 0, t1 exit 0", r.stdout)

    def write_gate_result(self, tier, commit, result="pass", root=None):
        root = root or os.path.join(self.repo, "local", "test-results")
        path = os.path.join(root, tier, "last.json")
        _write(path, json.dumps({"tier": tier, "tested_commit": commit, "result": result, "run_id": "gate"}))
        return path

    def test_choice6_reuses_a_green_gate_on_the_deployed_commit(self):
        head = self.git(self.repo, "rev-parse", "HEAD")
        t0 = self.write_gate_result("T0", head)
        gate = os.path.join(self.tmp, "gate")
        t1 = self.write_gate_result("T1", head, root=gate)
        r, _ = self.menu(WALK_RECORD="1", GALE_GATE_SUMMARY_DIR=gate)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith(("agent_walk", "harness")) for c in self.all_calls()))
        self.assertIn(f"T0 reused {t0} (run gate, commit {head})", r.stdout)
        self.assertIn(f"T1 reused {t1} (run gate, commit {head})", r.stdout)

    def test_choice6_reuses_only_matching_tree_after_no_ff_merge(self):
        base = self.git(self.src, "rev-parse", "HEAD")
        old_tree = self.git(self.src, "rev-parse", "HEAD^{tree}")
        _write(os.path.join(self.src, "batch.txt"), "batch")
        self.git(self.src, "add", "batch.txt")
        tree = self.git(self.src, "write-tree")
        tested = self.git(self.src, "commit-tree", tree, "-p", base, "-m", "batch")
        self.git(self.src, "restore", "--staged", "--worktree", "batch.txt")
        self.git(self.src, "merge", "--no-ff", "-m", "land batch", tested)
        head = self.git(self.src, "rev-parse", "HEAD")
        self.assertNotEqual(head, tested)
        self.git(self.src, "push", "-q", self.saga, "main")
        for tier, commit, key in (("T0", base, old_tree), ("T1", tested, tree)):
            path = os.path.join(self.tmp, ".local/state/greybeard-ale/passes", tier, key + ".json")
            _write(path, json.dumps(dict(tier=tier, result="pass", tested_commit=commit, tested_tree=key,
                                         run_id="landing", ended="20261212T010203Z", checkout=self.src)))
        r, _ = self.menu(WALK_RECORD="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c for c in self.all_calls() if c.startswith(("agent_walk", "harness"))],
                         ["agent_walk t0 --slot gate"])
        self.assertIn(f"T1 PASS reused gate pass from {tested} (landing) on tree {tree} "
                      f"in checkout {self.src}, run landing, age ", r.stdout)
        self.assertIn(f"(HEAD {head})", r.stdout)

    def test_choice6_runs_tiers_for_an_old_commit_or_a_red_result(self):
        head = self.git(self.repo, "rev-parse", "HEAD")
        self.write_gate_result("T0", "0" * len(head))
        self.write_gate_result("T1", head, result="fail")
        r, _ = self.menu(WALK_RECORD="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c for c in self.all_calls() if not c.startswith("ssh")][:2], ["agent_walk t0 --slot gate", "harness run t1 --remote --slot choice6"])
        self.assertNotIn(" reused ", r.stdout)

    def test_t6_no_t0_t1_runs_the_station_part_only(self):
        r, _ = self.menu(WALK_RECORD="1", T6_NO_T0_T1="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)  # a step not run is not a pass
        self.assertFalse([c for c in self.all_calls() if c.startswith(("agent_walk", "harness"))], "no T0 or T1 call")
        self.assertIn("T0 and T1 not run (T6_NO_T0_T1): the station part only", r.stdout)
        self.assertIn("before any station is touched (ROADMAP 4.1 rule 9): not run (T6_NO_T0_T1)", r.stdout)

    def test_a_red_t1_stops_the_run_before_station_setup(self):
        r, _ = self.menu(WALK_RECORD="1", WALK_RC_T1="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([c for c in self.all_calls() if not c.startswith("ssh")], ["agent_walk t0 --slot gate", "harness run t1 --remote --slot choice6"], "only the deployment read, no deploy or cleanup")
        self.assertIn("stopped: t1 exit 1", r.stdout)

    def test_a_red_t0_stops_before_t1(self):
        r, _ = self.menu(WALK_RECORD="1", WALK_RC_T0="3")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual([c for c in self.all_calls() if not c.startswith("ssh")], ["agent_walk t0 --slot gate"])

    def test_a_busy_station_is_not_touched_by_the_cleanup(self):
        r, calls = self.menu(RT_ACTIVE_HOST="har")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn(CLEANUP, calls, "the cleanup changes a station: not while a round trip runs")
        self.assertFalse([c for c in calls if c.startswith("deploy")])
        self.assertIn("REFUSED: choice6: har gale-roundtrip.service is active", r.stdout)

    def test_a_run_that_attempts_no_hold_does_not_report_exit_0(self):
        r, _ = self.menu(FRESH_RC_gangleri="1", FRESH_RC_har="1")
        self.assertIn("WWV blocks held off on both stations after --fresh, given back at the end: no hold attempted",
                      r.stdout)


class WwvHold(Menu):
    """Alex, 2026-12-09 (landing order item 9): WWV is on at both stations, so choice 6 holds WWV blocks off on both
    scanners from each --fresh to the run's end, and gives them back on every exit path. Without the hold a WWV block
    started mid-run leaves the scanner reading state wwv, and the ALE leg has no channel to call it on."""

    def wwv(self, *steps, **env):
        if steps:
            cmd = ["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), "steps", *steps]
            r = self.run_menu_process(cmd, env=dict(self.env, MENU_PREFLIGHT="1", STATION_HEAD=self.head(), **env),
                                      timeout=60, stdin=subprocess.DEVNULL)
        else:
            r, _ = self.menu(**env)
        with open(self.env["CALLS"]) as f:
            lines = f.read().splitlines()
        marks = []
        for ln in lines:
            if "tools/wwv_hold.py" in ln and not ln.endswith(" status"):   # status: tools/station_read.py, read only
                marks.append("%s %s" % (ln.split()[1], ln.rsplit(" ", 1)[1]))
            elif steps and ln.startswith("scan_services "):
                marks.append("scan_services")
            elif ln.startswith(("deploy", "fresh t2", "leg ")) or ln.endswith("start gale-roundtrip"):
                marks.append(ln.split()[0] if not ln.startswith("deploy") else ln)
        return r, marks

    def test_payload_summary_keeps_each_verdict_and_failed_exit(self):
        verdicts = ("Payload 600S gangleri to har: PASS\nPayload 75S gangleri to har: FAIL\n"
                    "Payload 75L gangleri to har: LINK QUALITY (#190)\nPayload 1200S gangleri to har: PASS")
        r, _ = self.wwv("payload-modes", PAYLOAD_MODES_RC="1", PAYLOAD_MODES_OUT=verdicts)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("payload-modes: 1: exit 1\n" + verdicts, r.stdout)

    def test_payload_alone_holds_scanners_for_its_own_poll(self):
        r, marks = self.wwv("payload-modes", PAYLOAD_MODES_RC="2",
                            PAYLOAD_MODES_OUT="refused: LQA poll found no usable channel")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(marks[:2], ["gangleri hold", "har hold"])
        self.assertEqual(sorted(marks[2:]), ["gangleri release", "har release"])
        self.assertIn("payload-modes: 2: refused (exit 2): LQA poll found no usable channel", r.stdout)

    def test_named_scan_steps_share_one_hold_until_the_end(self):
        r, m = self.wwv("scan-services", "lqa-poll")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(m[:-2], ["gangleri hold", "har hold", "scan_services", "leg"])
        self.assertEqual(sorted(m[-2:]), ["gangleri release", "har release"])

    def test_scan_services_alone_releases_even_on_failure(self):
        r, m = self.wwv("scan-services", SCAN_SERVICES_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(m[:-2], ["gangleri hold", "har hold", "scan_services"])
        self.assertEqual(sorted(m[-2:]), ["gangleri release", "har release"])

    def test_failed_hold_stops_the_poll_and_releases_both_stations(self):
        r, m = self.wwv("lqa-poll", WWV_FAIL_HOST="har")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(m[:2], ["gangleri hold", "har hold"])
        self.assertEqual(sorted(m[2:]), ["gangleri release", "har release"])

    def test_t3_alone_leaves_wwv_alone(self):
        r, m = self.wwv("t3")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(line.endswith((" hold", " release")) for line in m), m)

    def test_each_station_is_held_after_its_fresh_and_both_are_released_after_the_last_step(self):
        r, m = self.wwv()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(m[:5], ["deploy --fresh --host gangleri", "gangleri hold", "deploy --fresh --host har",
                                 "har hold", "fresh"])
        leg = m.index("leg")
        self.assertLess(m.index("har hold"), leg, "no WWV block can start after the hold and before the ALE leg")
        self.assertEqual(sorted(m[-2:]), ["gangleri release", "har release"])
        self.assertIn("WWV hold gangleri: WWV hold fake (0)", r.stdout)
        self.assertIn("WWV release har: WWV release fake (0)", r.stdout)
        self.assertIn("== WWV blocks back on, gangleri har", r.stdout)
        self.assertIn("WWV blocks held off on both stations after --fresh, given back at the end: exit 0", r.stdout)

    def test_a_failed_step_still_gives_wwv_back(self):
        r, m = self.wwv(LEG_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(sorted(m[-2:]), ["gangleri release", "har release"])

    def test_a_signal_mid_run_still_gives_wwv_back(self):
        r, m = self.wwv(LEG_KILL="1")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertEqual(sorted(m[-2:]), ["gangleri release", "har release"])   # both at once: either order

    def test_a_hold_that_fails_stops_the_run_and_releases_what_it_held(self):
        r, m = self.wwv(WWV_FAIL_HOST="har")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("fresh", m, "T2 on both did not run")
        self.assertEqual(sorted(m[-2:]), ["gangleri release", "har release"], "a half written hold is released too")
        self.assertIn("exit 1", r.stdout[r.stdout.index("== steps"):])

    def test_a_gangleri_fresh_that_fails_holds_only_har(self):
        r, m = self.wwv(FRESH_RC_gangleri="1")
        self.assertEqual(m, ["deploy --fresh --host gangleri", "deploy --fresh --host har", "har hold", "har release"])


class Choice10IdleCpu(Menu):
    """Alex, 2026-12-06 ("Idle CPU check on its own"): choice 10 runs tools/idle_cpu_leg.py alone."""

    def test_runs_the_leg_after_turning_emcon_answers_and_grants_off(self):
        r, calls = self.menu("10")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([c for c in calls if not c.startswith("ssh")], ["idle_cpu "])
        self.assertIn("Idle CPU notice raises and clears on both kiosks: exit 0", r.stdout)
        with open(self.env["CALLS"]) as log:
            lines = log.read().splitlines()
        cleanup = [i for i, line in enumerate(lines) if line.endswith(" grants 4100")]
        self.assertEqual(len(cleanup), 2)
        self.assertGreater(lines.index("idle_cpu "), max(cleanup))

    def test_a_round_trip_running_refuses_and_runs_nothing(self):
        r, calls = self.menu("10", RT_ACTIVE_HOST="har")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("REFUSED: 10:", r.stdout)
        self.assertNotIn("idle_cpu ", calls)

    def test_failure_reaches_the_summary_and_the_exit_code(self):
        r, _ = self.menu("10", IDLE_CPU_RC="3")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("Idle CPU notice raises and clears on both kiosks: exit 3", r.stdout)

    def test_not_measured_is_reported_as_not_measured_with_its_reasons(self):
        out = "NOT MEASURED gangleri: no 120 s quiet window within 90 min: batch decode in progress\nPASS har: x"
        r, _ = self.menu("10", IDLE_CPU_RC="2", IDLE_CPU_OUT=out)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("Idle CPU notice raises and clears on both kiosks: not measured (exit 2): gangleri: no 120 s "
                      "quiet window within 90 min: batch decode in progress", r.stdout)

    def test_menu_lists_it_and_choice_6_no_longer_mentions_it(self):
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh")], input="q\n", env=self.env,
                           timeout=10)
        self.assertIn("10 Idle CPU notice raises and clears on both kiosks (tools/idle_cpu_leg.py)", r.stdout)
        self.assertNotIn("check the idle CPU notice", r.stdout)


class OwnCheckout(Menu):
    """Alex, 2026-11-30: "The menu must bring its own checkout to current main before it runs anything." An
    earlier run from the stale station-tests worktree ran 2aa7a87e with none of that day's merges."""

    def setup_src(self):
        _write(os.path.join(self.src, "docs", "mode-table.md"), "initial")
        _write(os.path.join(self.src, "docs", "mode-table.jsonl"), "initial")
        _write(os.path.join(self.src, "tools", "mode_table.py"),
               'import pathlib, sys\nif sys.argv[1] == "finish-menu": sys.exit(0)\nassert sys.argv[1:] == ["check"]\n'
               'assert (pathlib.Path(__file__).parents[1] / "docs/mode-table.jsonl").read_text().startswith(("valid", "{"))\n')

    def test_only_valid_generated_mode_updates_are_allowed(self):
        table = os.path.join(self.repo, "docs", "mode-table.jsonl")
        _write(os.path.join(self.repo, "docs", "mode-table.md"), "generated")
        _write(table, "broken")
        r, calls = self.menu("7")
        self.assert_refused(r, calls, "invalid mode table", self.head())
        _write(table, "valid")
        r, _ = self.menu("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(table) as f:
            self.assertEqual(f.read(), "valid")

    def test_already_current_runs(self):
        r, calls = self.menu("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"at saga/main {self.head()[:12]}", r.stdout)
        self.assertNotIn("moved", r.stdout)
        self.assertIn("choice 7: exit 0", r.stdout)

    def test_a_stale_clean_checkout_is_moved_and_runs_saga_s_menu(self):
        old = self.head()
        with open(os.path.join(self.src, "scripts", "test-menu.sh")) as f:
            menu = f.read().replace("set -uo pipefail\n", "set -uo pipefail\necho \"menu: saga's main\"\n", 1)
        new = self.saga_moves("scripts/test-menu.sh", menu)
        r, calls = self.menu()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.git(self.repo, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertIn(f"moved {old[:12]} -> saga/main {new[:12]}", r.stdout)
        self.assertIn("menu: saga's main", r.stdout, "the moved menu is the one that runs the choice")
        self.assertIn("choice 6: exit 0", r.stdout)
        self.assertEqual(calls[:2], [CLEANUP, "deploy --fresh --host gangleri"])

    def test_a_stale_detached_checkout_is_moved_detached(self):
        self.git(self.repo, "checkout", "-q", "--detach", "HEAD")
        new = self.saga_moves()
        r, _ = self.menu("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertNotEqual(subprocess.run(["git", "-C", self.repo, "symbolic-ref", "-q", "HEAD"],
                                           capture_output=True).returncode, 0, "still detached")

    def test_detached_worktree_waits_for_index_lock_and_refetches(self):
        linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-q", "--detach", linked)
        self.repo = linked
        new = self.saga_moves()
        lock = self.git(linked, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")
        _write(lock, "held")
        # Release the fixture lock only after Git has actually refused the first move.
        _write(os.path.join(self.tmp, "bin", "git"), """#!/bin/bash
if [[ $3 == fetch ]]; then echo fetch >> "$HOME/fetches"; fi
if [[ $3 == checkout && -e $LOCK ]]; then
    "$REAL_GIT" "$@"
    rc=$?
    (sleep 0.4; mv "$LOCK" "$HOME/released") </dev/null >/dev/null 2>&1 &
    exit "$rc"
fi
exec "$REAL_GIT" "$@"
""", exe=True)
        r, _ = self.menu("7", REAL_GIT=shutil.which("git"), LOCK=lock)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("index.lock", r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        with open(os.path.join(self.tmp, "fetches")) as f:
            self.assertEqual(len(f.readlines()), 3)  # first, retry, re-exec

    def test_conflicting_generated_tables_survive_refused_fast_forward(self):
        old = self.head()
        row = json.dumps(dict(mode="C12800US LINK QUALITY", direction="A>B"))
        for name, value in (("mode-table.jsonl", row), ("mode-table.md", "generated")):
            _write(os.path.join(self.repo, "docs", name), value)
            _write(os.path.join(self.src, "docs", name), "published")
        self.saga_moves()
        pending = os.path.join(self.repo, "local/test-results/modes/pending/run.json")
        _write(pending, '{"results": {}}')
        r, calls = self.menu("7")
        self.assert_refused(r, calls, "unpublished", old)
        self.assertIn("C12800US LINK QUALITY A>B", r.stdout)
        for path, value in ((pending, '{"results": {}}'), ("docs/mode-table.jsonl", row),
                            ("docs/mode-table.md", "generated")):
            with open(os.path.join(self.repo, path)) as f:
                self.assertEqual(f.read(), value)

    def test_dirty_table_alone_blocks_unrelated_fast_forward(self):
        old = self.head()
        self.saga_moves()
        table = os.path.join(self.repo, "docs", "mode-table.jsonl")
        row = json.dumps(dict(mode="1200L", direction="A>B"))
        _write(table, row)
        r, calls = self.menu("7")
        self.assert_refused(r, calls, "unpublished", old)
        self.assertIn("1200L A>B", r.stdout)
        with open(table) as f:
            self.assertEqual(f.read(), row)

    def test_pending_alone_blocks_detached_move(self):
        self.git(self.repo, "checkout", "-q", "--detach")
        old = self.head()
        self.saga_moves()
        pending = os.path.join(self.repo, "local/test-results/modes/pending/run.json")
        summary = '{"results": {"PASS": [["1200L", "B>A"]]}}'
        _write(pending, summary)
        r, calls = self.menu("7")
        self.assert_refused(r, calls, "unpublished", old)
        self.assertIn("1200L B>A", r.stdout)
        with open(pending) as f:
            self.assertEqual(f.read(), summary)

    def test_staged_table_is_never_restored(self):
        old = self.head()
        path = "docs/mode-table.jsonl"
        self.saga_moves(path, "published")
        _write(os.path.join(self.repo, path), "valid")
        self.git(self.repo, "add", "--", path)
        r, calls = self.menu("7")
        self.assert_refused(r, calls, "unpublished", old)
        self.assertEqual(self.git(self.repo, "show", ":" + path), "valid")

    def test_untracked_collision_refuses_with_git_error_and_keeps_local_files(self):
        self.git(self.repo, "checkout", "-q", "--detach")
        old = self.head()
        self.saga_moves()
        _write(os.path.join(self.repo, "news.txt"), "mine")
        r, calls = self.menu("7")
        self.assert_refused(r, calls, "the checkout did not move", old)
        self.assertEqual((r.stdout + r.stderr).count("untracked working tree files"), 2)
        refusal = r.stdout.split("REFUSED: menu: ", 1)[1]
        self.assertIn("untracked working tree files", refusal)
        self.assertIn("news.txt", refusal)
        with open(os.path.join(self.repo, "news.txt")) as f:
            self.assertEqual(f.read(), "mine")

    def assert_refused(self, r, calls, why, head):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("REFUSED: menu: ", r.stdout)
        self.assertIn(why, r.stdout)
        self.assertEqual(calls, [], "no choice ran")
        logdir = os.path.join(self.repo, "local", "test-menu")
        self.assertFalse(os.path.isdir(logdir) and os.listdir(logdir), "no choice log")
        self.assertEqual(self.head(), head, "the checkout was not moved")

    def test_a_dirty_checkout_is_refused(self):
        old = self.head()
        self.saga_moves()
        with open(os.path.join(self.repo, "scripts", "deploy_station.sh"), "a") as f:
            f.write("# a hand edit\n")
        r, calls = self.menu()
        self.assert_refused(r, calls, "a tracked file is changed", old)
        # an untracked file is not a change
        self.git(self.repo, "checkout", "-q", "--", ".")
        _write(os.path.join(self.repo, "scratch.txt"), "x\n")
        r, _ = self.menu("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_another_branch_is_refused(self):
        self.git(self.repo, "checkout", "-q", "-b", "fix/other")
        old = self.head()
        self.saga_moves()
        r, calls = self.menu()
        self.assert_refused(r, calls, "is on branch fix/other, not main", old)

    def test_a_local_commit_not_on_main_is_refused(self):
        _write(os.path.join(self.repo, "local-only.txt"), "x\n")
        self.git(self.repo, "add", "local-only.txt")
        self.git(self.repo, "commit", "-q", "-m", "local only")
        old = self.head()
        self.saga_moves()
        r, calls = self.menu()
        self.assert_refused(r, calls, "local commit not on saga's main", old)

    def test_no_saga_is_refused(self):
        self.git(self.repo, "remote", "rename", "saga", "elsewhere")
        r, calls = self.menu()
        self.assert_refused(r, calls, "cannot fetch saga's main", self.head())


class AiRules(Menu):
    """.ai-rules, the submodule: a pointer that differs from main's is not a change, and the menu sets it to the
    commit main records; a changed file inside it, when it must move, is refused."""

    def setup_src(self):
        self.rules = os.path.join(self.tmp, "rules")
        self.git(self.tmp, "init", "-q", "-b", "project/greybeard-ale", self.rules)
        for n in ("R1", "R2"):
            _write(os.path.join(self.rules, "CLAUDE.md"), f"{n}\n")
            self.git(self.rules, "add", "-A")
            self.git(self.rules, "commit", "-q", "-m", n)
        self.r2 = self.git(self.rules, "rev-parse", "HEAD")
        self.r1 = self.git(self.rules, "rev-parse", "HEAD~1")
        self.git(self.src, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "-b", "project/greybeard-ale",
                 self.rules, ".ai-rules")
        self.git(os.path.join(self.src, ".ai-rules"), "checkout", "-q", self.r1)

    def clone(self):
        self.git(self.tmp, "-c", "protocol.file.allow=always", "clone", "-q", "--recurse-submodules", "-o", "saga",
                 self.saga, self.repo)
        self.sub = os.path.join(self.repo, ".ai-rules")
        self.assertEqual(self.git(self.sub, "rev-parse", "HEAD"), self.r1)

    def test_a_moved_pointer_is_not_a_change_and_is_set_to_main_s(self):
        self.git(self.sub, "checkout", "-q", self.r2)             # " M .ai-rules"
        self.assertTrue(self.git(self.repo, "status", "--porcelain"))
        r, _ = self.menu("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git(self.sub, "rev-parse", "HEAD"), self.r1)
        self.assertIn(f".ai-rules set to {self.r1[:12]}, the commit main records", r.stdout)
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_a_pointer_already_main_s_is_left(self):
        r, _ = self.menu("7")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(".ai-rules set", r.stdout)

    def test_a_changed_file_inside_it_is_refused_when_it_must_move(self):
        self.git(self.sub, "checkout", "-q", self.r2)
        _write(os.path.join(self.sub, "CLAUDE.md"), "a rule being edited\n")
        r, calls = self.menu("7")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("a tracked file is changed inside", r.stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self.git(self.sub, "rev-parse", "HEAD"), self.r2, "left where it was")


class AleLeg(Menu):
    """The ALE leg (Alex, 2026-11-30). No question anywhere ("No user gates"): --fresh grants ALE answers through
    the steps; choice 6 runs the leg after T3 and turns ALE answers off on both stations when the run ends, pass
    or fail (a trap covers a signal). Choice 6 requires timing evidence from both stations. Choice 9 may skip a
    station without ALE keying and still turns ALE answers off."""

    OFF = ["ssh gangleri python3 -I - off 4100", "ssh har python3 -I - off 4100"]
    LEG = "leg --caller har --called gangleri --scanning"
    WINDOWS = LEG + " --reply-windows --sis-delivery"
    WINDOWS_STEP = "Live reply windows and SIS delivery both ways"

    def run_(self, choice="6", answer=None, **env):
        r, _ = self.menu(choice, answer=answer, **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("leg", "deploy", "fresh")) or ln.endswith((" off 4100", "start gale-roundtrip"))]
        return r, calls

    def test_choice_6_runs_the_leg_after_t3_then_turns_ale_answers_off_on_both(self):
        r, calls = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls[-5:], [self.WINDOWS, COLLECTIVE_LEG, LQA_LEG] + self.OFF)
        self.assertIn(f"{self.WINDOWS_STEP}: exit 0", r.stdout)
        self.assertIn("ALE answers off on both stations: exit 0", r.stdout)
        self.assertIn("gangleri: ALE answers OFF", r.stdout)
        self.assertIn("har: ALE answers OFF", r.stdout)

    def test_a_failed_step_before_the_leg_still_turns_them_off(self):
        r, calls = self.run_(FRESH_RC_har="1")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(self.WINDOWS, calls)
        self.assertEqual(calls[-2:], self.OFF)
        self.assertIn(f"{self.WINDOWS_STEP}: not run", r.stdout)

    def test_the_leg_fails_and_they_still_go_off(self):
        r, calls = self.run_(LEG_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls[-5:], [self.WINDOWS, COLLECTIVE_LEG, LQA_LEG] + self.OFF)
        self.assertIn(f"{self.WINDOWS_STEP}: exit 1", r.stdout)

    def test_choice_6_fails_missing_timing_and_choice_9_can_skip(self):
        line = "not run: har: not applicable: draws-ssh-hold is not yes in gale-rx.conf: without the held-open connection the 857Draws unit cannot start an answer inside Twr"
        r, calls = self.run_(LEG_RC="4", LEG_OUT=line)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{self.WINDOWS_STEP}: exit 4", r.stdout)
        self.assertEqual(calls[-2:], self.OFF)
        r, _ = self.run_("9", LEG_RC="4", LEG_OUT=line)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"ALE leg: {line}", r.stdout)
        r, _ = self.run_(LEG_RC="4", LEG_OUT=line, T3_RC="1")
        self.assertEqual(r.returncode, 1, "T3's exit stands")

    def test_off_that_fails_fails_the_run_and_says_so(self):
        r, calls = self.run_(ALE_OFF_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ALE ANSWERS MAY STILL BE ON at gangleri", r.stdout)
        self.assertIn("ALE answers off on both stations: exit 1", r.stdout)

    def core(self, row_after, delay=0):
        """A fake core on a free port for the off step's own script: standing_off answers off, and steps then
        reads the ALE ANSWER row row_after (granted before standing_off). Returns the port; requests in self.asked."""
        import socketserver
        self.asked = []
        state = {"off": False}
        test = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                test.asked.append(req["cmd"])
                if req["cmd"] == "standing_off":
                    state["off"] = True
                    state["clear_at"] = time.monotonic() + delay
                    rep = {"ok": True, "on": False}
                elif req["cmd"] == "emcon":   # the run's end
                    rep = {"ok": True, "emcon": False}
                elif req["cmd"] == "status":
                    rep = {"ok": True, "emcon": False, "keying": {"standing": []}}
                else:
                    row = row_after if state["off"] and time.monotonic() >= state["clear_at"] else {"ok": True, "applies": True, "granted": ["svc"]}
                    rep = {"ok": True, "steps": {"ale_answer": row}}
                self.wfile.write(json.dumps(rep).encode() + b"\n")
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_off_reads_the_row_back_granted_then_off(self):
        port = self.core({"ok": False, "applies": True, "granted": [], "why": "not granted"})
        r, _ = self.run_(choice="9", FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("gangleri: ALE answers OFF", r.stdout)
        self.assertIn("har: ALE answers OFF", r.stdout)
        self.assertEqual(self.asked[:4], ["standing_off", "steps"] * 2, "each station: off, then the row read back")
        self.assertEqual(self.asked[4:12], (["standing_off"] * 3 + ["status"]) * 2, "then the standing grants' off")
        self.assertEqual(self.asked[12:], ["status"] * 2, "then EMCON read: off already, so nothing is released")

    def test_off_waits_for_delayed_controller_readback(self):
        port = self.core({"ok": False, "applies": True, "granted": []}, delay=0.3)
        r, _ = self.run_(choice="9", FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ALE answers off on both stations: exit 0", r.stdout)
        self.assertGreater(self.asked.count("steps"), 2)
        self.assertEqual(self.asked.count("standing_off"), 8)  # once per mode per station

    def test_off_that_still_reads_granted_fails_the_run(self):
        port = self.core({"ok": True, "applies": True, "granted": ["svc"]})
        r, _ = self.run_(FAKE_CORE_PORT=str(port))
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertGreater(self.asked.count("steps"), 2)
        self.assertNotIn("ALE answers OFF", r.stdout)
        self.assertIn("har: ALE answers still granted after standing_off", r.stdout)
        self.assertIn("gangleri: ALE answers still granted after standing_off", r.stdout)
        self.assertIn("ALE answers off on both stations: exit 1", r.stdout)

    def test_a_row_that_does_not_apply_counts_as_off(self):
        port = self.core({"ok": False, "applies": False, "why": "not applicable: draws-ssh-hold is not yes"})
        r, _ = self.run_(FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("har: ALE answers OFF", r.stdout)

    def test_a_signal_during_the_leg_still_turns_them_off_once(self):
        r, calls = self.run_(LEG_KILL="1", LEG_RC="1")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertEqual(calls[-3:], [self.WINDOWS] + self.OFF, "off once, from the trap")
        self.assertEqual(calls.count(self.OFF[0]), 1)

    def test_the_run_never_asks_anything(self):
        """ROADMAP 4.1 rule 13: no y, no consent flag, no read in the run; an answer on stdin changes nothing."""
        for answer in (None, "n\n", "y\n"):
            open(self.env["CALLS"], "w").close()
            r, calls = self.run_(answer=answer)
            self.assertEqual(r.returncode, 0, (answer, r.stdout + r.stderr))
            self.assertEqual(calls[-5:], [self.WINDOWS, COLLECTIVE_LEG, LQA_LEG] + self.OFF, answer)
            self.assertNotRegex(r.stdout + r.stderr, r"(?i)consent|y to go on|\? y")
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        for fn in ("c_update_t3", "c_ale_leg", "c_ale", "ale_off_all", "ale_off", "c_fresh", "c_t2_both", "c_t3",
                   "c_voice"):
            body = menu[menu.index(f"\n{fn}() {{"):]
            body = body[:body.index("\n}\n")]
            self.assertNotRegex(body, r"(^|[\s;&|(])read -", f"{fn} reads nothing from a person")
        self.assertNotIn("--yes-ale", menu)

    def test_choice_9_is_the_leg_then_off(self):
        r, calls = self.run_("9")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, [self.LEG] + self.OFF)
        r, calls = self.run_("9", LEG_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls[-2:], self.OFF)

    def test_dummy_load_not_confirmed_refuses_the_leg_and_still_turns_them_off(self):
        r, calls = self.run_("9", HAR_DUMMY="none")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(calls, self.OFF)


class FreshEnd(Menu):
    """Choices 2, 3 and 4, --fresh alone: its T2 grants ALE ANSWER, so each run ends with choice 6's end step
    (ale_off_all) for the stations it deployed: EMCON, ALE answers and standing grants off, pass or fail, on every
    exit path. A station whose --fresh never started is left alone."""

    @staticmethod
    def end(*stations):
        return ([f"ssh {st} python3 -I - off 4100" for st in stations]
                + [f"ssh {st} python3 -I - grants 4100" for st in stations]
                + [f"ssh {st} python3 -I - left emcon 4100" for st in stations])   # not released by a fresh setup

    def run_(self, choice, **env):
        open(self.env["CALLS"], "w").close()
        r, _ = self.menu(choice, **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines() if ln.startswith("deploy") or ln.endswith(" 4100")]
        return r, calls

    def steps(self, r):
        return [ln for ln in r.stdout[r.stdout.rindex("== steps\n") + 9:].splitlines()
                if not ln.startswith("choice ")]

    def test_each_fresh_choice_ends_with_the_end_step_on_the_stations_it_deployed(self):
        for choice, sts, where in (("3", ["gangleri"], "gangleri"), ("4", ["har"], "har"),
                                   ("2", ["gangleri", "har"], "both stations")):
            r, calls = self.run_(choice)
            self.assertEqual(r.returncode, 0, (choice, r.stdout + r.stderr))
            self.assertEqual(calls, [f"deploy --fresh --host {st}" for st in sts] + self.end(*sts), choice)
            self.assertEqual(self.steps(r), [f"--fresh {st}: exit 0" for st in sts]
                             + [f"EMCON left as the start set it on {where} (F11 on the screen, then y, releases it): exit 0", f"ALE answers off on {where}: exit 0",
                                f"Standing grants off on {where}: exit 0"], choice)
            self.assertIn(f"== ALE answers off on {where} (the run's end", r.stdout)

    def test_a_failed_fresh_still_turns_them_off_and_keeps_its_exit(self):
        for choice, st in (("3", "gangleri"), ("4", "har")):
            r, calls = self.run_(choice, **{f"FRESH_RC_{st}": "3"})
            self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
            self.assertEqual(calls, [f"deploy --fresh --host {st}"] + self.end(st))
            self.assertEqual(self.steps(r)[0], f"--fresh {st}: exit 3")

    def test_choice_2_stopped_at_gangleri_leaves_har_alone(self):
        r, calls = self.run_("2", FRESH_RC_gangleri="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(calls, ["deploy --fresh --host gangleri"] + self.end("gangleri"))
        self.assertEqual(self.steps(r)[:3], ["--fresh gangleri: exit 1", "--fresh har: not run",
                                             "EMCON left as the start set it on gangleri (F11 on the screen, then y, releases it): exit 0"])

    def test_choice_2_har_failed_turns_both_off(self):
        r, calls = self.run_("2", FRESH_RC_har="4")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(calls[-6:], self.end("gangleri", "har"))
        self.assertIn("ALE answers off on both stations: exit 0", r.stdout)

    def test_an_off_that_fails_fails_the_run_and_says_so(self):
        for choice, st in (("3", "gangleri"), ("4", "har")):
            r, calls = self.run_(choice, ALE_OFF_RC="1")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertEqual(calls[-3:], self.end(st))
            self.assertIn(f"ALE ANSWERS MAY STILL BE ON at {st}", r.stdout)
            self.assertIn(f"ALE answers off on {st}: exit 1", r.stdout)

    def test_a_signal_during_fresh_still_turns_them_off_once(self):
        for choice, sts in (("3", ["gangleri"]), ("4", ["har"]), ("2", ["gangleri"])):
            r, calls = self.run_(choice, FRESH_KILL="1")
            self.assertEqual(r.returncode, 130, (choice, r.stdout + r.stderr))
            self.assertEqual(calls, [f"deploy --fresh --host {sts[0]}"] + self.end(*sts), choice)

    def test_the_menu_says_so(self):
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        self.assertIn("2 to 4 end with ALE answers and standing grants off on each station deployed", menu)
        for line in ("2) c_fresh_end gangleri har ;;", "3) c_fresh_end gangleri ;;", "4) c_fresh_end har ;;"):
            self.assertIn(line, menu)


class VoiceStep(Menu):
    """Stage 7's station voice step (Alex, 2026-12-03: "Script it into choice 6", "But i provide the voice files, me
    recording myself identifying"): choice 6 runs tools/voice_leg.py after the ALE leg and the stage 5 and 6 steps
    (Alex, 2026-12-04: "Run 5 and 6 first") and before ALE answers go off,
    its exit is the step line, and its exit 2 (no source clip) is reported as refused, not failed."""

    STEP = "Stage 7 voice both directions (Codec2 700C and MELPe, the source clip)"
    LEG = "leg --caller har --called gangleri --scanning --reply-windows --sis-delivery"
    OFF = ["ssh gangleri python3 -I - off 4100", "ssh har python3 -I - off 4100"]

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines() if ln.startswith(("leg", "voice")) or ln.endswith(" off 4100")]
        return r, calls

    def test_the_step_runs_after_the_leg_and_before_ale_answers_go_off(self):
        r, calls = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, [self.LEG, "voice ", COLLECTIVE_LEG, LQA_LEG] + self.OFF)
        self.assertIn(f"{self.STEP}: exit 0", r.stdout)
        steps = r.stdout[r.stdout.index("== steps"):].splitlines()[1:14]
        self.assertEqual([ln.split(":")[0] for ln in steps][4:],
                         ["Live reply windows and SIS delivery both ways", StationSteps.STANDING, EmconStep.STEP,
                          StationSteps.RLSU, StationSteps.FOLLOW_ON, self.STEP, "EMCON off on both stations", "ALE answers off on both stations",
                          "Standing grants off on both stations"])

    def test_the_supervised_walk_line_is_gone(self):
        r, _ = self.run_()
        self.assertNotIn("Stage 7 Codec2 and MELPe voice", r.stdout)
        self.assertNotIn("supervised", r.stdout.split("== steps")[1])
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            self.assertNotIn("ready for supervised dummy-load walk (docs/gale-voice.md)", f.read())

    def test_no_source_clip_is_refused_not_failed(self):
        why = "no source clip in /home/x/.local/share/greybeard-ale/testdata/voice"
        r, calls = self.run_(VOICE_RC="2", VOICE_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"{self.STEP}: refused (exit 2): {why}", r.stdout)
        self.assertNotIn(f"{self.STEP}: exit", r.stdout)
        self.assertEqual(calls[-2:], self.OFF, "ALE answers still go off")

    def test_failed_step_logs_its_exit(self):
        for code in ("1", "3"):
            r, calls = self.run_(VOICE_RC=code)
            self.assertEqual(r.returncode, 1)
            self.assertIn(f"{self.STEP}: exit {code}", r.stdout)
            self.assertEqual(calls[-2:], self.OFF)

    def test_a_failed_ale_leg_allows_voice(self):
        r, calls = self.run_(LEG_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("voice ", calls)
        self.assertIn(f"{self.STEP}: exit 0", r.stdout)

    def test_dummy_load_not_confirmed_refuses_the_step(self):
        """c_voice reads Har's DUMMY LOAD itself, as c_ale_leg does: the step is refused, never run."""
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        body = menu[menu.index("\nc_voice() {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("har_dummy", body)
        self.assertIn("busy", body)
        self.assertRegex(body, r'VOICE="refused \(exit 2\)')


class LinkQuality(Menu):
    """Choice 6 lists every LINK QUALITY line a leg printed (#190) in its steps, and a leg that logged one and exited 0
    does not fail the run; a leg that exits non-zero still does, with or without the line."""

    LINE = ("LINK QUALITY (to test on air, #190): har to gangleri: the ALE call did not link and the called station logged "
            "no call: har keyed (gale-key's last key timestamp rose 5 to 6); gangleri: its ALE controller measured no frame")
    HEAD = "== link quality, to test on air (#190)"

    def test_a_logged_miss_is_listed_and_the_run_passes(self):
        r, _ = self.menu("6", LEG_OUT=self.LINE)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tail = r.stdout[r.stdout.index(self.HEAD):r.stdout.index("== steps")].splitlines()
        self.assertTrue(tail[0].startswith(self.HEAD + ": "), tail[0])
        listed = [x for x in tail[1:] if x.startswith("LINK QUALITY")]
        self.assertEqual(listed, [self.LINE] * 3, "individual, collective and poll each ran the fake leg")
        self.assertIn(": 3 step(s) logged, not failed", tail[0])

    def test_none_logged_says_none(self):
        r, _ = self.menu("6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(self.HEAD + ": 0 step(s) logged, not failed", r.stdout)

    def test_a_failing_leg_still_fails_the_run_with_the_line_listed(self):
        r, _ = self.menu("6", LEG_OUT=self.LINE, LEG_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)

    def test_the_prefix_is_the_one_the_legs_print(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import link_quality
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        self.assertIn(f'LINK_QUALITY_PREFIX="{link_quality.PREFIX}"', menu)
        self.assertEqual(link_quality.lines_in("x\n" + self.LINE + "\ny"), [self.LINE])


class StationSteps(Menu):
    """Stages 5 and 6 (Alex, 2026-12-03: "Script both"): choice 6 runs tools/standing_leg.py, then tools/rlsu_leg.py,
    after the ALE leg and before the voice step (Alex, 2026-12-04: "Run 5 and 6 first"), and before ALE answers and
    the standing grants go off; each exit is its step line, an exit 2
    is refused with its reason, and the supervised-walk line is gone."""

    STANDING = "Stage 5 the station runs itself, both directions (machine mode and auto-QSL)"
    FOLLOW_ON = "ALE follow-on data channel, both directions"
    RLSU = "Stage 6 RLSU and 5066 ARQ, both directions"
    OFF = ["ssh gangleri python3 -I - off 4100", "ssh har python3 -I - off 4100",
           "ssh gangleri python3 -I - grants 4100", "ssh har python3 -I - grants 4100"]

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("voice", "standing", "rlsu")) or ln.endswith((" off 4100", " grants 4100"))]
        return r, calls

    NO_FIT = ("REFUSED: follow-on: no service address fits AQC-ALE "
              "(gangleri: trial address is 7 characters, limit 6 per MIL-STD-188-141B §A.5.8.1.3.1)")

    def test_missing_ale_modem_refuses_before_the_rlsu_step(self):
        r, calls = self.menu("steps", steps=("rlsu",), MISSING_ALE="har")
        self.assertEqual(r.returncode, 2)
        self.assertIn("har: its deploy map installs no ale-link", r.stdout)
        self.assertNotIn("rlsu ", calls)

    def test_steps_continue_after_follow_on_address_refusal(self):
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh"),
                                   "steps", "follow-on", "voice", "lqa-poll"],
                                  env=dict(self.env, MENU_PREFLIGHT="1", FOLLOW_ON_RC="2", FOLLOW_ON_OUT=self.NO_FIT),
                                  timeout=20, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2)
        self.assertIn("voice: 0: exit 0", r.stdout)
        self.assertIn("lqa-poll: 0: exit 0", r.stdout)
        self.assertIn("follow-on: 2: refused (exit 2): " + self.NO_FIT, r.stdout)

    def test_choice6_continues_after_follow_on_address_refusal(self):
        r, calls = self.run_(FOLLOW_ON_RC="2", FOLLOW_ON_OUT=self.NO_FIT)
        self.assertEqual(r.returncode, 2)
        self.assertIn("voice ", calls)
        self.assertIn(self.FOLLOW_ON + ": refused (exit 2): " + self.NO_FIT, r.stdout)

    def test_follow_on_alone_keeps_the_restored_grants(self):
        r = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh"), "steps", "follow-on"],
                                  env=dict(self.env, MENU_PREFLIGHT="1"), timeout=20, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("follow-on: 0: exit 0", r.stdout)
        with open(self.env["CALLS"]) as f:
            calls = f.read().splitlines()
        self.assertEqual(calls.count("follow_on "), 1)
        self.assertFalse(any(c.endswith((" off 4100", " grants 4100")) for c in calls))

    def test_the_steps_run_before_voice_then_everything_goes_off(self):
        r, calls = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["standing ", "rlsu ", "voice "] + self.OFF)
        self.assertIn(f"{self.STANDING}: exit 0", r.stdout)
        self.assertIn(f"{self.RLSU}: exit 0", r.stdout)
        self.assertIn("Standing grants off on both stations: exit 0", r.stdout)

    def test_the_supervised_walk_line_is_gone(self):
        r, _ = self.run_()
        self.assertNotIn("ready for the supervised dummy-load walk", r.stdout)
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        self.assertNotIn("supervised dummy-load walk", menu)
        self.assertNotIn("6 follow-up", menu)

    def test_a_refusal_names_its_reason(self):
        why = "har: no receive floor measured: status.ale.rx_level is empty (the ALE leg runs first)"
        r, calls = self.run_(RLSU_RC="2", RLSU_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"{self.RLSU}: refused (exit 2): {why}", r.stdout)
        self.assertEqual(calls[-4:], self.OFF)

    def test_a_failed_standing_step_allows_rlsu_and_still_turns_everything_off(self):
        for code in ("1", "3"):
            open(self.env["CALLS"], "w").close()
            r, calls = self.run_(STANDING_RC=code)
            self.assertEqual(r.returncode, 1)
            self.assertIn(f"{self.STANDING}: exit {code}", r.stdout)
            self.assertIn(f"{self.RLSU}: exit 0", r.stdout)
            self.assertIn(f"{VoiceStep.STEP}: exit 0", r.stdout)
            self.assertIn("rlsu ", calls)
            self.assertIn("voice ", calls)
            self.assertEqual(calls[-4:], self.OFF)

    def test_a_failed_rlsu_step_allows_voice(self):
        r, calls = self.run_(RLSU_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls, ["standing ", "rlsu ", "voice "] + self.OFF)
        self.assertIn(f"{VoiceStep.STEP}: exit 0", r.stdout)

    def test_a_failed_voice_step_comes_after_both(self):
        r, calls = self.run_(VOICE_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls, ["standing ", "rlsu ", "voice "] + self.OFF)
        self.assertIn(f"{self.STANDING}: exit 0", r.stdout)
        self.assertIn(f"{self.RLSU}: exit 0", r.stdout)

    def test_grants_that_do_not_go_off_fail_the_run(self):
        r, _ = self.run_(GRANTS_OFF_RC="2")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("STANDING GRANTS MAY STILL BE ON at har", r.stdout)
        self.assertIn("Standing grants off on both stations: exit 1", r.stdout)

    def core(self, left):
        """A fake core for the grants' off script: standing_off answers off; status then reads `left` standing."""
        import socketserver
        self.asked = []
        test = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                test.asked.append(req.get("mode") or req["cmd"])
                if req["cmd"] == "standing_off":
                    rep = {"ok": True, "on": False, "mode": req["mode"]}
                elif req["cmd"] == "emcon":   # the run's end
                    rep = {"ok": True, "emcon": False}
                elif req["cmd"] == "status":
                    rep = {"ok": True, "emcon": False, "keying": {"standing": left}}
                else:  # the ALE off script's steps read
                    rep = {"ok": True, "steps": {"ale_answer": {"ok": False, "applies": True, "granted": []}}}
                self.wfile.write(json.dumps(rep).encode() + b"\n")
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_the_off_script_turns_each_mode_off_and_reads_status_back(self):
        port = self.core([])
        r, _ = self.run_(FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("har: standing grants OFF (machine mode, auto-QSL, routing)", r.stdout)
        grants = [x for x in self.asked if x in ("machine", "auto_qsl", "routing", "status")]
        self.assertEqual(grants, ["machine", "auto_qsl", "routing", "status"] * 2 + ["status"] * 2,
                         "each mode off and status on both, then EMCON read on both")

    def test_a_mode_still_on_after_the_off_script_fails(self):
        port = self.core(["auto_qsl"])
        r, _ = self.run_(FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("gangleri: standing grants still on after standing_off: auto_qsl", r.stdout)

    def test_the_steps_ask_nothing(self):
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        for fn in ("leg_step", "grants_off", "ale_off_all"):
            body = menu[menu.index(f"\n{fn}() {{"):]
            body = body[:body.index("\n}\n")]
            self.assertNotRegex(body, r"(^|[\s;&|(])read -", f"{fn} reads nothing from a person")
        body = menu[menu.index("\nleg_step() {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("har_dummy", body)
        self.assertIn("busy", body)




class EmconStep(Menu):
    """Stage 5's EMCON step (Alex, 2026-12-04: "EMCON on revokes every grant, checked by a step of choice 6"):
    tools/emcon_leg.py runs after stage 5's station step and before the RLSU step; its exit is its step line, an exit 2
    is refused with its reason; and EMCON goes off on both stations at the run's end, pass or fail."""

    STEP = "Stage 5 EMCON revokes every grant, both stations (SETTINGS e)"
    EMCON_OFF = ["ssh gangleri python3 -I - own emcon 4100", "ssh har python3 -I - own emcon 4100"]

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("standing", "emcon", "rlsu", "voice")) or ln.endswith(" emcon 4100")]
        return r, calls

    def test_the_step_runs_after_stage_5_and_before_rlsu_then_emcon_goes_off(self):
        r, calls = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["standing ", "emcon ", "rlsu ", "voice "] + self.EMCON_OFF)
        self.assertIn(f"{self.STEP}: exit 0", r.stdout)
        self.assertIn("EMCON off on both stations: exit 0", r.stdout)

    def test_a_failed_step_allows_rlsu_and_emcon_still_goes_off(self):
        for code in ("1", "3"):
            open(self.env["CALLS"], "w").close()
            r, calls = self.run_(EMCON_RC=code)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertEqual(calls, ["standing ", "emcon ", "rlsu ", "voice "] + self.EMCON_OFF)
            self.assertIn(f"{self.STEP}: exit {code}", r.stdout)
            self.assertIn(f"{StationSteps.RLSU}: exit 0", r.stdout)

    def test_a_refusal_names_its_reason(self):
        why = "har: EMCON is on already: the grants cannot be given to be revoked"
        r, _ = self.run_(EMCON_RC="2", EMCON_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn(f"{self.STEP}: refused (exit 2): {why}", r.stdout)

    def test_a_failed_standing_step_allows_it_and_emcon_still_goes_off(self):
        r, calls = self.run_(STANDING_RC="1")
        self.assertEqual(calls, ["standing ", "emcon ", "rlsu ", "voice "] + self.EMCON_OFF)
        self.assertIn(f"{self.STEP}: exit 0", r.stdout)

    def test_emcon_that_does_not_go_off_fails_the_run(self):
        r, _ = self.run_(EMCON_OFF_RC="2")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("EMCON MAY STILL BE ON at gangleri", r.stdout)
        self.assertIn("EMCON off on both stations: exit 1", r.stdout)

    def test_emcon_goes_off_from_the_trap_on_a_signal(self):
        r, calls = self.run_(LEG_KILL="1", LEG_RC="1")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertEqual(calls, self.EMCON_OFF, "off once, from the trap")

    def core(self, emcon_after):
        """A fake core that the run's EMCON step left in EMCON: it asks first, then takes the y; status then reads
        emcon `emcon_after`."""
        import socketserver
        self.asked = []
        state = {}
        test = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                test.asked.append(f"{req['cmd']} {req.get('on') or req.get('mode') or ''} {req.get('confirm') or ''}".strip())
                if req["cmd"] == "emcon":
                    rep = {"ok": True, "emcon": True, "released": False, "prepare_id": "p1", "confirm": {
                        "waiting": 1, "queued": 1, "written": 0, "answers": 0, "timed": 0, "automatic": []}}
                    if req.get("confirm") == "Y" and req.get("prepare_id") == "p1":
                        rep, state["released"] = {"ok": True, "emcon": False}, 1
                elif req["cmd"] == "status":
                    now = emcon_after if state.pop("released", 0) else True
                    rep = {"ok": True, "emcon": now, "emcon_cause": "operator", "keying": {"standing": []}}
                elif req["cmd"] == "standing_off":
                    rep = {"ok": True, "on": False}
                else:
                    rep = {"ok": True, "steps": {"ale_answer": {"ok": False, "applies": True, "granted": []}}}
                self.wfile.write(json.dumps(rep).encode() + b"\n")
        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_the_off_script_sends_emcon_n_and_reads_status_back(self):
        port = self.core(False)
        r, _ = self.run_(FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("gangleri: EMCON OFF; ", r.stdout)
        self.assertIn("1 message(s) wait", r.stdout, "the release logs what it accepted")
        self.assertEqual(self.asked[-8:], ["status", "emcon N", "emcon N Y", "status"] * 2)

    def test_emcon_still_on_after_the_off_script_fails(self):
        port = self.core(True)
        r, _ = self.run_(FAKE_CORE_PORT=str(port))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("har: EMCON still on after the release", r.stdout)

    def test_a_transmitting_step_waits_for_the_proof_and_the_release(self):
        """Each restart starts in EMCON: a run whose proof or release fails keys nothing. Only a released station is
        taken out of EMCON at the end."""
        for rc, word, own in (("1", "exit 1", "own"), ("2", "refused (exit 2): gangleri: the operator turned EMCON on", "left")):
            open(self.env["CALLS"], "w").close()
            r, _ = self.menu("9", EMCON_START_RC=rc)
            self.assertEqual(r.returncode, int(rc), r.stdout + r.stderr)
            self.assertIn(f"ALE leg: not run: EMCON: {word}", r.stdout)
            with open(self.env["CALLS"]) as f:
                calls = f.read().splitlines()
            self.assertIn("ssh har python3 -I - left emcon 4100", calls)
            self.assertIn(f"ssh gangleri python3 -I - {own} emcon 4100", calls)

    def test_the_proof_runs_once_in_choice_6_and_knows_the_run_s_start(self):
        r, _ = self.menu("6")
        with open(self.env["CALLS"] + ".emcon") as f:
            asked = f.read().splitlines()
        self.assertEqual(len(asked), 1, r.stdout)
        self.assertRegex(asked[0], r"^--since [0-9]{9,}$")

    def test_choice_9_turns_emcon_off_too_and_says_so(self):
        """Choice 9 ends through the same path as choice 6: EMCON, ALE answers and the standing grants off on both."""
        r, calls = self.menu("9")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.env["CALLS"]) as f:
            ends = [ln for ln in f.read().splitlines() if ln.endswith((" emcon 4100", " off 4100", " grants 4100"))]
        self.assertEqual(ends, ["ssh gangleri python3 -I - off 4100", "ssh har python3 -I - off 4100",
                                                "ssh gangleri python3 -I - grants 4100", "ssh har python3 -I - grants 4100"] + self.EMCON_OFF)
        steps = r.stdout[r.stdout.index("== steps"):].splitlines()[1:5]
        self.assertEqual(steps, ["ALE leg: exit 0", "EMCON off on both stations: exit 0",
                                 "ALE answers off on both stations: exit 0", "Standing grants off on both stations: exit 0"])
        menu = self.run_menu_process(["bash", os.path.join(self.repo, "scripts", "test-menu.sh")], input="q\n", env=self.env,
                           timeout=10).stdout
        self.assertIn("then EMCON, ALE answers and standing grants\n     off on both stations, pass or fail", menu)

    def test_the_step_and_the_off_script_ask_nothing(self):
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as f:
            menu = f.read()
        for fn in ("c_emcon", "emcon_off"):
            body = menu[menu.index(f"\n{fn}() {{"):]
            body = body[:body.index("\n}\n")]
            self.assertNotRegex(body, r"(^|[\s;&|(])read -", f"{fn} reads nothing from a person")


class TxPathSteps(Menu):
    """Choice 6's transmit-path steps, after the voice step: gale-key refuses an order not from the station controller
    (tools/key_order_leg.py), then the bench key, PTT line and first on-air step (tools/air_steps_leg.py). Each exit is
    its step line, a refusal names its reason, independent steps and cleanup still run after a failure."""

    KEY_ORDER = "gale-key refuses an order not from the station controller, both stations (keys nothing)"
    AIR_STEPS = "Bench key, PTT line and first on-air step into the dummy load (Step 0 service)"
    ENDS = ("ssh gangleri python3 -I - own emcon 4100", "ssh har python3 -I - own emcon 4100")

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("voice", "key_order", "air_steps")) or ln.endswith(self.ENDS)]
        steps = [ln for ln in r.stdout[r.stdout.rindex("== steps\n") + 9:].splitlines()
                 if not ln.startswith(("choice 6:", LQA_POLL_STEP + ":", LQA_STEP + ":"))]
        return r, calls, steps

    def test_both_run_after_the_voice_step_and_are_listed(self):
        r, calls, steps = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["voice ", "key_order ", "air_steps ", *self.ENDS])
        self.assertEqual(steps[-2:], [f"{self.KEY_ORDER}: exit 0", f"{self.AIR_STEPS}: exit 0"])

    def test_a_failed_order_step_allows_the_air_steps_and_the_ends_still_run(self):
        for code in ("1", "3"):
            open(self.env["CALLS"], "w").close()
            r, calls, steps = self.run_(KEY_ORDER_RC=code)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertEqual(calls, ["voice ", "key_order ", "air_steps ", *self.ENDS])
            self.assertEqual(steps[-2:], [f"{self.KEY_ORDER}: exit {code}", f"{self.AIR_STEPS}: exit 0"])

    def test_the_air_steps_exit_is_the_run_s_and_a_refusal_names_its_reason(self):
        r, _, steps = self.run_(AIR_STEPS_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(steps[-1], f"{self.AIR_STEPS}: exit 1")
        why = "the opted-in Step 0 service is not amateur: the air stays amateur only, so nothing is keyed"
        r, _, steps = self.run_(AIR_STEPS_RC="2", AIR_STEPS_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(steps[-1], f"{self.AIR_STEPS}: refused (exit 2): {why}")

    def test_voice_failure_allows_both(self):
        r, calls, steps = self.run_(VOICE_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(calls, ["voice ", "key_order ", "air_steps ", *self.ENDS])
        self.assertEqual(steps[-2:], [f"{self.KEY_ORDER}: exit 0", f"{self.AIR_STEPS}: exit 0"])

    def test_har_s_dummy_load_not_confirmed_refuses_the_steps_and_keys_nothing(self):
        r, calls, steps = self.run_(HAR_DUMMY="none")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertNotIn("key_order ", calls)
        self.assertNotIn("air_steps ", calls)


class UnattendedSteps(Menu):
    """Choice 6's unattended steps, after the voice step and before the transmit-path steps: services leave and rejoin
    the scan (tools/scan_services_leg.py), LQA by service (tools/lqa_service_leg.py), word rows carry the channel label
    (tools/word_label_leg.py), payload modes both ways (tools/payload_modes_leg.py). Each exit is its step line, a
    refusal names its reason, independent steps and cleanup still run after a failure."""

    STEPS = {"scan_services": "Services leave and rejoin the scan, each station with a scanner (keys nothing)",
             "word_label": "Received ALE word rows carry their channel's label, both stations (read only)",
             "payload_modes": "Payload modes both directions, decoded and content checked (Step 0 service, into the dummy loads)",
             "tx_read": "The radio's TX state and meters read on receive through gale-rx (opcodes 10, F7, BD; read only)"}
    ENDS = ("ssh gangleri python3 -I - own emcon 4100", "ssh har python3 -I - own emcon 4100")

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("voice", *UNATTENDED, "key_order")) or ln.endswith(self.ENDS)]
        listed = r.stdout[r.stdout.rindex("== steps\n") + 9:].splitlines()
        steps = {n: next((ln[len(t) + 2:] for ln in listed if ln.startswith(t + ": ")), None) for n, t in self.STEPS.items()}
        return r, calls, steps

    def test_each_runs_after_the_voice_step_in_order_and_is_listed(self):
        r, calls, steps = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, [CLEANUP, "voice ", *(called(n) for n in UNATTENDED), "key_order ", *self.ENDS])
        self.assertEqual(steps, {n: "exit 0" for n in UNATTENDED})

    def test_a_failed_step_allows_later_steps_and_cleanup(self):
        for n, name in enumerate(UNATTENDED):
            open(self.env["CALLS"], "w").close()
            r, calls, steps = self.run_(**{f"{name.upper()}_RC": "1"})
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertEqual(calls, [CLEANUP, "voice ", *(called(x) for x in UNATTENDED), "key_order ", *self.ENDS])
            self.assertEqual(steps[name], "exit 1")
            for later in UNATTENDED[n + 1:]:
                self.assertEqual(steps[later], "exit 0")
            self.assertIn("gale-key refuses an order not from the station controller, both stations (keys nothing): "
                          "exit 0", r.stdout)

    def test_a_refusal_names_its_reason(self):
        why = "the two stations opt in different services for Step 0"
        r, _, steps = self.run_(PAYLOAD_MODES_RC="2", PAYLOAD_MODES_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(steps["payload_modes"], f"refused (exit 2): {why}")

    def test_voice_failure_allows_all(self):
        r, calls, steps = self.run_(VOICE_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(calls, [CLEANUP, "voice ", *(called(n) for n in UNATTENDED), "key_order ", *self.ENDS])
        self.assertEqual(steps, {n: "exit 0" for n in UNATTENDED})

    def test_the_scan_cleanup_runs_first_and_a_failure_stops_the_run_before_the_deploys(self):
        r, calls = self.menu()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls[0], CLEANUP)
        self.assertIn("Test service left by an earlier scan step taken out, each station (first; keys nothing): exit 0",
                      r.stdout)
        open(self.env["CALLS"], "w").close()
        r, calls = self.menu(SCAN_CLEANUP_RC="1", SCAN_CLEANUP_OUT="FAIL gangleri: test service q not cleanly removed")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(calls, [CLEANUP])
        self.assertIn("FAIL gangleri: test service q not cleanly removed", r.stdout)
        self.assertIn("Test service left by an earlier scan step taken out, each station (first; keys nothing): exit 1",
                      r.stdout)
        self.assertIn("--fresh gangleri (deploy, T2 on gangleri): not run", r.stdout)
        self.assertIn(f"{self.STEPS['scan_services']}: not run", r.stdout)

    def test_har_s_dummy_load_not_confirmed_refuses_and_keys_nothing(self):
        r, calls, _ = self.run_(HAR_DUMMY="none")
        self.assertEqual(r.returncode, 2, r.stdout)
        for n in UNATTENDED:
            self.assertNotIn(f"{n} ", calls)



class FrontendStep(Menu):
    """Choice 6's front-end step (tools/frontend_leg.py, issue #116): after T2 on both stations and before T3, so nothing keys
    before the radios are set. Its exit is its step line and the run's, a refusal names its reason, a failure stops the run
    before T3, and the end steps still run. It keys nothing, so it asks for no DUMMY LOAD confirmation."""

    TITLE = "Radio front end read, set by BC and read again, both stations (keys nothing)"
    ENDS = ("ssh gangleri python3 -I - own emcon 4100", "ssh har python3 -I - own emcon 4100")

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("fresh", "frontend", "voice")) or ("gale-roundtrip" in ln and "is-active" not in ln) or ln.replace("- left ", "- own ").endswith(self.ENDS)]
        listed = r.stdout[r.stdout.rindex("== steps\n") + 9:].splitlines()
        step = next((ln[len(self.TITLE) + 2:] for ln in listed if ln.startswith(self.TITLE + ": ")), None)
        return r, calls, step

    def test_it_runs_after_t2_and_before_t3_and_is_listed(self):
        r, calls, step = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls[:2], ["fresh t2", "frontend "])
        self.assertIn("ssh gangleri sudo -n systemctl start gale-roundtrip", calls[2:], "T3 starts after the front-end step")
        self.assertEqual(step, "exit 0")

    def test_a_failure_stops_the_run_before_t3_and_the_ends_still_run(self):
        r, calls, step = self.run_(FRONTEND_RC="1", FRONTEND_OUT="FAIL gangleri: a pair still differs after its write")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(calls, ["fresh t2", "frontend ", *[e.replace("- own ", "- left ") for e in self.ENDS]])
        self.assertEqual(step, "exit 1")
        self.assertIn("T3 round trip: not run", r.stdout)

    def test_a_refusal_names_its_reason(self):
        why = "gangleri: the front end was not read or set: no usable answer at 0068"
        r, calls, step = self.run_(FRONTEND_RC="2", FRONTEND_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(step, f"refused (exit 2): {why}")
        self.assertNotIn("ssh gangleri sudo -n systemctl start gale-roundtrip", calls)

    def test_it_does_not_wait_for_har_s_dummy_load(self):
        r, calls, step = self.run_(HAR_DUMMY="none")
        self.assertIn("frontend ", calls)
        self.assertEqual(step, "exit 0")


class PreKeyCheck(Menu):
    """#228: choice 6 starts with tools/prekey_check.py: a seconds-long read of both stations. A station that fails
    stops the run before scan cleanup or any setup, and the output names the station and the failed check."""

    def test_a_passing_check_is_revalidated_under_lock_before_cleanup(self):
        pc = os.path.join(self.tmp, "prekey-calls")
        r, calls = self.menu(PREKEY_CALLS=pc, PREKEY_OUT="prekey: PASS")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(pc) as f:
            self.assertEqual(f.read().split(), ["prekey", "prekey"])
        self.assertEqual(calls[0], CLEANUP)
        self.assertIn("== both stations checked before any setup", r.stdout)

    def test_a_failed_check_stops_the_run_before_the_cleanup_and_any_setup_and_names_it(self):
        r, calls = self.menu(PREKEY_RC="1", PREKEY_OUT="FAIL har check-services: the core's --check-services refused the tables\n"
                                                      "prekey: FAIL har check-services; nothing was changed")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("FAIL har check-services", r.stdout)
        self.assertTrue(r.stdout.startswith("REFUSED: choice6: "))
        self.assertEqual([c for c in calls if not c.startswith("walk")], [], "no cleanup, no --fresh, no step ran")
        self.assertNotIn("--fresh gangleri", r.stdout.replace("--fresh gangleri (deploy, T2 on gangleri): not run", ""))


class LqaStepLast(Menu):
    """Choice 6's LQA step runs last, after the transmit-path steps (Tyr, 2026-12-08: the other new steps get their run
    even when it fails): its exit is its step line and the run's, a refusal names its reason, it needs the ALE call, and the end steps still run."""

    ENDS = ("ssh gangleri python3 -I - own emcon 4100", "ssh har python3 -I - own emcon 4100")

    def run_(self, **env):
        r, _ = self.menu("6", **env)
        with open(self.env["CALLS"]) as f:
            calls = [ln for ln in f.read().splitlines()
                     if ln.startswith(("air_steps", LQA, *UNATTENDED)) or ln.endswith(self.ENDS)]
        listed = r.stdout[r.stdout.rindex("== steps\n") + 9:].splitlines()
        step = next((ln[len(LQA_STEP) + 2:] for ln in listed if ln.startswith(LQA_STEP + ": ")), None)
        return r, calls, step, listed

    def test_it_runs_after_the_air_steps_and_is_listed_last(self):
        r, calls, step, listed = self.run_()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, [CLEANUP, *(called(n) for n in UNATTENDED), "air_steps ", f"{LQA} ", *self.ENDS])
        self.assertEqual(step, "exit 0")
        steps = [ln for ln in listed if not ln.startswith("choice 6:")]
        self.assertTrue(steps[-1].startswith(LQA_STEP + ": "), steps[-1])

    def test_its_failure_is_the_run_s_and_the_ends_still_run(self):
        r, calls, step, _ = self.run_(LQA_SERVICE_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(calls[-3:], [f"{LQA} ", *self.ENDS])
        self.assertEqual(step, "exit 1")
        why = "no station's core lists a service other than the run's"
        r, _, step, _ = self.run_(LQA_SERVICE_RC="2", LQA_SERVICE_OUT=f"refused: {why}")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(step, f"refused (exit 2): {why}")

    def test_a_failed_air_step_or_word_label_step_allows_it(self):
        for env in ({"AIR_STEPS_RC": "1"}, {"WORD_LABEL_RC": "1"}):
            open(self.env["CALLS"], "w").close()
            r, calls, step, _ = self.run_(**env)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn(f"{LQA} ", calls)
            self.assertEqual(step, "exit 0")


class LegsStandAlone(Menu):
    """Choice 6 finding 5 (Alex, 2026-12-10): a step's harness fault (exit 5, its fixture failed) is marked known broken
    and logged, the stations are read (tools/station_read.py --in-run), and the run goes on when they are as the run
    left them; the run's exit is 5. A product failure takes precedence."""

    HF = "HARNESS FAULT gangleri: test service afmars not cleanly removed (the step's fixture, not what it tests)"

    def legs(self):
        with open(self.env["CALLS"]) as f:
            return [ln.split()[0] for ln in f.read().splitlines()
                    if ln.split() and ln.split()[0] in ("air_steps", "key_order", LQA, *UNATTENDED)
                    and "--cleanup" not in ln]

    def test_a_harness_fault_is_marked_and_the_run_goes_on(self):
        r, _ = self.menu("6", SCAN_SERVICES_RC="5", SCAN_SERVICES_OUT=self.HF)
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertEqual(self.legs(), ["scan_services", "word_label", "payload_modes", "tx_read", "key_order",
                                       "air_steps", LQA], r.stdout)
        self.assertIn("== harness fault: Services leave and rejoin the scan", r.stdout)
        self.assertIn("station read: known state (exit 0)", r.stdout)
        self.assertIn("Services leave and rejoin the scan, each station with a scanner (keys nothing): harness fault "
                      "(exit 5), known broken, logged: gangleri: test service afmars not cleanly removed", r.stdout)
        tail = r.stdout[r.stdout.rindex("== harness faults"):]
        self.assertIn("Services leave and rejoin the scan", tail.split("== steps")[0])
        self.assertIn("EMCON off on both stations: exit 0", r.stdout, "the end steps still run")

    def test_a_harness_fault_with_a_station_not_as_left_stops_the_run(self):
        r, _ = self.menu("6", SCAN_SERVICES_RC="5", SCAN_SERVICES_OUT=self.HF, LATER_UNIT_DOWN_HOST="gangleri")
        self.assertEqual(r.returncode, 5, r.stdout)
        self.assertEqual(self.legs(), ["scan_services"], r.stdout)
        self.assertIn("gangleri: gale-rx.service: failed  <- not as a run needs", r.stdout)
        self.assertIn("stopped: after the harness fault in Services leave", r.stdout)
        self.assertIn("EMCON off on both stations: exit 0", r.stdout)

    def test_a_test_service_left_or_a_checkout_moved_is_not_a_known_state(self):
        for env in ({"LATER_TEST_LEFT_HOST": "har"}, {"STATION_HEAD": "1" * 40}, {"HAND_EDIT_HOST": "har"},
                    {"WWV_SWITCH": "none"}):
            open(self.env["CALLS"], "w").close()
            r, _ = self.menu("6", SCAN_SERVICES_RC="5", SCAN_SERVICES_OUT=self.HF, **env)
            self.assertEqual(self.legs(), ["scan_services"], (env, r.stdout))

    def test_voice_failure_keeps_later_legs_and_wins_over_harness_fault(self):
        r, _ = self.menu("6", VOICE_RC="1", SCAN_SERVICES_RC="5", SCAN_SERVICES_OUT=self.HF)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"{VoiceStep.STEP}: exit 1", r.stdout)
        self.assertEqual(self.legs(), [*UNATTENDED, "key_order", "air_steps", LQA])

    def test_named_steps_attempt_both_deploys_before_holding_pair(self):
        r, _ = self.menu("steps", steps=("fresh-gangleri", "fresh-har", "t2-both", "voice"),
                         FRESH_RC_gangleri="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("fresh-gangleri: 1: exit 1", r.stdout)
        self.assertIn("fresh-har: 0: exit 0", r.stdout)
        self.assertIn("t2-both: -: not run", r.stdout)
        self.assertIn("voice: -: not run", r.stdout)

    def test_named_collective_step(self):
        r, calls = self.menu("steps", steps=("collective",))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(COLLECTIVE_LEG, calls)
        self.assertIn("collective: 0: exit 0", r.stdout)

    def test_named_steps_skip_only_readers_of_failed_ale(self):
        r, _ = self.menu("steps", steps=("ale", "voice", "word-label", "tx-read", "lqa-service"), LEG_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        for name in ("word-label", "lqa-service"):
            self.assertIn(f"{name}: 0: not run: it reads this run's ALE call", r.stdout)
        self.assertIn("voice: 0: exit 0", r.stdout)
        self.assertIn("tx-read: 0: exit 0", r.stdout)

    def test_the_last_step_s_harness_fault_is_the_run_s_exit(self):
        r, _ = self.menu("6", LQA_SERVICE_RC="5", LQA_SERVICE_OUT=self.HF)
        self.assertEqual(r.returncode, 5, r.stdout)
        self.assertIn(f"{LQA_STEP}: harness fault (exit 5), known broken, logged", r.stdout)

    def test_the_stations_are_read_before_the_run_into_the_log(self):
        r, _ = self.menu("6")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("== the stations, read before the run (tools/station_read.py)", r.stdout)
        self.assertIn("har: test service left by an earlier run: none", r.stdout)
        self.assertIn("The stations read before the run (tools/station_read.py; read only): exit", r.stdout)
        self.assertIn("== harness faults (known broken, logged; the run goes on where the stations read as it left "
                      "them)\nnone\n== steps", r.stdout)


class StationRead(Menu):
    """tools/station_read.py on its own (choice 6 finding 6): one command, both stations, an exit code."""

    def read(self, *args, **env):
        e = dict(self.env, **env)
        e.setdefault("STATION_HEAD", "0" * 40)
        e["GALE_STATION_LOCK"] = os.path.join(self.tmp, "station.lock")
        return subprocess.run([sys.executable, "-I", os.path.join(self.repo, "tools", "station_read.py"), *args],
                              env=e, capture_output=True, text=True, timeout=60)

    def test_quiet_stations_may_start_a_run(self):
        r = self.read(WWV_SWITCH="none")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("gangleri: engineering take-over: none", r.stdout)
        self.assertIn("har: hand edits to tracked files: none", r.stdout)
        self.assertIn("station lock", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("station read: a run may start (exit 0)"), r.stdout)

    def test_each_red_names_its_station_and_check(self):
        for env, want in (({"HAND_EDIT_HOST": "har"}, "har (hand edits to tracked files)"),
                          ({"TEST_LEFT_HOST": "gangleri"}, "gangleri (test service left by an earlier run)"),
                          ({"RT_ACTIVE_HOST": "har"}, "har (round trip running)"),
                          ({"ENG_ACTIVE_HOST": "gangleri"}, "gangleri (engineering take-over)")):
            r = self.read(**env)
            self.assertEqual(r.returncode, 1, (env, r.stdout))
            self.assertIn(want, r.stdout.splitlines()[-1], env)
        r = self.read(ENG_ASK_FAIL_HOST="har")
        self.assertEqual(r.returncode, 2, r.stdout)

    def test_a_held_lock_is_red_before_a_run_and_noted_inside_one(self):
        import fcntl
        lk = os.path.join(self.tmp, "station.lock")
        with open(lk, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            r = self.read()
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("held: another run has it", r.stdout)
            r = self.read("--in-run", "--head", "0" * 40)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("held (this run)", r.stdout)
        self.assertEqual(self.read().returncode, 0, "the read never takes the lock")

    def test_busy_and_eng_alone_print_as_the_menu_did(self):
        r = self.read("--only", "busy", RT_ACTIVE_HOST="har")
        self.assertEqual((r.returncode, r.stdout), (1, "har gale-roundtrip.service is active\n"))
        r = self.read("--only", "eng", ENG_ACTIVE_HOST="gangleri")
        self.assertEqual((r.returncode, r.stdout),
                         (1, "gangleri: the engineering take-over is active (/run/greybeard-eng/active)\n"))
        self.assertEqual(self.read("--only", "busy", "gangleri").stdout, "")


# Stations set up by scripts/install.sh. The wrapper stands in for the two reads of the index over the network.
STATION_READ_WRAPPER = """import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import real_station_read as real

real.index_release = lambda ref="main": ({}, {"mARScom-station": "a" * 40, "mARScom-web": "b" * 40})
real.gh = lambda path: sys.exit("the menu asked GitHub for a test result")
if __name__ == "__main__":
    sys.exit(real.main())
else:
    sys.modules[__name__] = real
"""

BOTH = "gangleri har"
T3_WALK = "agent_walk t3 --from-saga"
TIERS = ["agent_walk t0 --slot gate", "harness run t1 --remote --slot choice6"]
SUITE_TIERS = [f"harness run {t} --no-table --no-reuse --slot choice6" for t in ("t0", "t1")]


class InstalledStations(Menu):
    """Choice 6 and the fresh paths on stations set up by scripts/install.sh."""

    def setup_src(self):
        shutil.copyfile(os.path.join(ROOT, "tools", "station_read.py"),
                        os.path.join(self.src, "tools", "real_station_read.py"))
        _write(os.path.join(self.src, "tools", "station_read.py"), STATION_READ_WRAPPER)

    def installed(self, choice="6", *, steps=(), **env):
        env.setdefault("INSTALLED_HOSTS", BOTH)
        env.setdefault("GALE_CHROME", "/bin/true")
        r, calls = self.menu(choice, steps=steps, WALK_RECORD="1", **env)
        with open(self.env["CALLS"]) as f:
            self.every = f.read()
        return r, calls

    def assert_ended(self, emcon="own"):   # "left": the run stopped before it released EMCON
        for off in (f"python3 -I - {emcon} emcon 4100", "python3 -I - off 4100", "python3 -I - grants 4100"):
            for st in BOTH.split():
                self.assertIn(f"ssh {st} {off}", self.every)

    def assert_nothing_written(self, calls):
        self.assertEqual(calls, [])
        for word in ("emcon 4100", "off 4100", "grants 4100", "wwv_hold.py hold", "deploy --fresh"):
            self.assertNotIn(word, self.every)

    FRESH = ["fresh run --host gangleri", "fresh run --host har"]

    def assert_no_old_deploy(self, calls):
        self.assertFalse(any(c.startswith("deploy") for c in calls), calls)
        self.assertNotIn("start gale-roundtrip", self.every)

    def test_choice_six_freshes_both_by_their_route_and_walks_t3_from_saga(self):
        r, calls = self.installed()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assert_no_old_deploy(calls)
        self.assertEqual(calls[:2], TIERS, "T0 and T1 before any station is touched")
        self.assertTrue(any(c.startswith(T3_WALK) for c in calls), calls)
        t3 = next(i for i, c in enumerate(calls) if c.startswith(T3_WALK))
        order = [calls.index(c) for c in (*self.FRESH, "fresh t2")]
        self.assertEqual(order, sorted(order), calls)
        self.assertLess(order[-1], t3)
        self.assertNotIn("T3-WITHOUT-THE-STATION-LOCK", calls)
        for st in BOTH.split():
            self.assertIn(f"ssh {st} cd ~/greybeard-ale && python3 -I tools/wwv_hold.py hold", self.every)
        self.assertIn("--fresh gangleri (deploy, T2 on gangleri): exit 0", r.stdout)
        self.assertIn("--fresh har (deploy, T2 on har): exit 0", r.stdout)
        self.assertNotIn("cannot pass", r.stdout)
        self.assertNotRegex(r.stdout, r"(?m)^--fresh \w+[^\n]*not run")
        self.assertIn("(ROADMAP 4.1 rule 9): t0 exit 0, t1 exit 0", r.stdout)
        self.assert_ended()

    def test_mode_matrix_freshes_both_by_their_route(self):
        r, calls = self.installed("mode-matrix")
        for c in (*self.FRESH, "fresh t2"):
            self.assertIn(c, calls, r.stdout)
        self.assert_no_old_deploy(calls)
        self.assert_ended()

    def test_a_failed_fresh_in_choice_six_has_the_old_consequences(self):
        r, calls = self.installed(FRESH_RC_gangleri="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        for c in self.FRESH:  # a failed Gangleri still lets Har's run
            self.assertIn(c, calls, r.stdout)
        self.assertIn("stopped: T2 gate FAIL (--fresh gangleri including T2, exit 1); no further keyed steps", r.stdout)
        self.assertNotIn("fresh t2", calls)
        self.assertFalse(any(c.startswith((T3_WALK, "leg ")) for c in calls), calls)
        self.assert_ended("left")

    def test_choices_two_three_four_take_the_route(self):
        for choice, want in (("2", self.FRESH), ("3", self.FRESH[:1]), ("4", self.FRESH[1:])):
            with self.subTest(choice=choice):
                _write(self.env["CALLS"], "")
                r, calls = self.installed(choice)
                self.assertEqual(r.returncode, 0, r.stdout)
                self.assertEqual([c for c in calls if c.startswith("fresh ")], want, r.stdout)
                self.assert_no_old_deploy(calls)
        _write(self.env["CALLS"], "")
        r, calls = self.installed("2", FRESH_RC_gangleri="1")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("stopped: --fresh gangleri did not pass", r.stdout)
        self.assertEqual([c for c in calls if c.startswith("fresh ")], self.FRESH[:1])

    def test_an_installed_station_beside_a_deployed_one_keeps_its_own_route(self):
        r, calls = self.installed("2", INSTALLED_HOSTS="har")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual([c for c in calls if c.startswith(("fresh ", "deploy "))],
                         ["deploy --fresh --host gangleri", self.FRESH[1]], r.stdout)

    def test_a_station_that_cannot_be_asked_is_refused_before_anything(self):
        for choice, steps in (("2", ()), ("4", ()), ("steps", ("fresh-har",))):
            with self.subTest(choice=choice):
                _write(self.env["CALLS"], "")
                r, calls = self.installed(choice, steps=steps, RECORD_FAIL_HOST="har")
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("har: cannot be asked", r.stdout)
                self.assert_nothing_written(calls)

    def test_a_fresh_step_replaces_a_station_that_is_not_as_installed(self):
        r, calls = self.installed("steps", steps=("fresh-har",), STALE_HOST="har")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn(self.FRESH[1], calls)
        _write(self.env["CALLS"], "")
        r, calls = self.installed("steps", steps=("ale",), STALE_HOST="har")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assert_nothing_written(calls)

    def test_each_step_name_has_a_route_on_an_installed_station(self):
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as fh:
            names = re.search(r'(?s)\nSTEP_NAMES="(.*?)"', fh.read()).group(1).split()
        self.assertGreater(len(names), 20)
        for name in names:
            with self.subTest(step=name):
                steps = ("ale", name) if name in ("word-label", "lqa-service") else (name,)
                _write(self.env["CALLS"], "")
                r, calls = self.installed("steps", steps=steps)
                self.assertEqual(r.returncode, 0, r.stdout)
                self.assertNotIn("REFUSED", r.stdout)
                self.assertRegex(r.stdout, rf"(?m)^{name}: 0: ")
                self.assert_no_old_deploy(calls)
                if name.startswith("fresh-"):
                    self.assertIn(f"fresh run --host {name[6:]}", calls, r.stdout)

    def test_a_red_tier_stops_before_any_station_is_touched(self):
        for choice in ("6", "mode-matrix"):
            for tier, ran in (("T0", TIERS[:1]), ("T1", TIERS)):
                with self.subTest(choice=choice, tier=tier):
                    _write(self.env["CALLS"], "")
                    r, calls = self.installed(choice, **{"WALK_RC_" + tier: "1"})
                    self.assertEqual(r.returncode, 1, r.stdout)
                    self.assertIn(f"stopped: {tier.lower()} exit 1; no station was touched", r.stdout)
                    self.assertEqual(calls, ran)
                    self.assert_nothing_written([])

    def test_a_t3_the_walk_refuses_is_not_run_and_ends_the_stations(self):
        r, calls = self.installed(WALK_RC_T3="2")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("T3 NOT RUN", r.stdout)
        self.assertFalse(any(c.startswith("leg ") for c in calls), calls)
        self.assert_ended()

    def test_a_step_that_says_not_run_does_not_stop_the_later_legs(self):
        r, calls = self.installed(RLSU_RC="2", RLSU_OUT="refused: NOT RUN: no ale3g-gen")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("refused (exit 2): NOT RUN: no ale3g-gen", r.stdout)
        self.assertTrue(any(c.startswith("follow_on") for c in calls), calls)
        self.assert_ended()

    def test_named_steps_work_the_same_way(self):
        r, calls = self.installed("steps", steps=("t2-both", "t3", "ale"))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(calls[0], "fresh t2")
        self.assertTrue(calls[1].startswith(T3_WALK), calls)
        self.assert_ended()

    def test_no_chromium_refuses_before_anything(self):
        r, calls = self.installed(GALE_CHROME="/nonexistent")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("set GALE_CHROME", r.stdout)
        self.assert_nothing_written(calls)

    def test_the_headless_shell_of_greybeard_ale_is_used(self):
        shell = os.path.join(self.env["HOME"], "greybeard-ale", ".t", "pw", "chromium_headless_shell-9",
                             "chrome-headless-shell-linux64", "chrome-headless-shell")
        _write(shell, "#!/bin/sh\n", exe=True)
        r, calls = self.installed(GALE_CHROME="")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(any(c.startswith(T3_WALK) for c in calls), calls)

    def test_choice_five_is_t2_from_saga(self):
        r, calls = self.installed("5")
        self.assertIn("fresh t2", calls, r.stdout)
        self.assertNotIn("start gale-roundtrip", self.every)

    def test_mixed_and_unfit_stations_are_refused(self):
        for env, why in (({"INSTALLED_HOSTS": "har"}, "not installed by scripts/install.sh"),
                         ({"VERIFY_RC": "1"}, "--verify exit 1"), ({"CORE_STATE": "failed"}, "appliance-core is failed"),
                         ({"STATION_COMMIT": "c" * 40}, "difference cannot be read")):
            with self.subTest(env=env):
                _write(self.env["CALLS"], "")
                r, calls = self.installed(**env)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn(why, r.stdout)
                self.assertNotIn("run --fresh", r.stdout)
                self.assert_nothing_written(calls)


class SuiteTiers(Menu):
    """Choice 6 in the assembled suite (tools/suite_release.py is there): T0, T1, then the stations, as before the
    split. A tier that passed on this station tree and this core is not run again."""

    installed = InstalledStations.installed

    def setup_src(self):
        InstalledStations.setup_src(self)
        _write(os.path.join(self.src, "tools", "suite_release.py"), "")

    def setUp(self):
        super().setUp()
        self.core = os.path.join(os.path.dirname(self.repo), "station-core", "P")
        self.core_commit("one")

    def core_commit(self, text):
        if not os.path.isdir(self.core):
            os.makedirs(self.core)
            self.git(self.core, "init", "-q")
        _write(os.path.join(self.core, "core.txt"), text)
        self.git(self.core, "add", "core.txt")
        self.git(self.core, "commit", "-q", "-m", text)

    def record(self, *tiers, **more):
        tree, commit = (self.git(self.repo, "rev-parse", r) for r in ("HEAD^{tree}", "HEAD"))
        doc = dict(result="pass", tested_commit=commit, run_id="before", ended="2026-12-26T01:02:03Z")
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import test_slot; "
                "test_slot.publish_pass(sys.argv[2], sys.argv[3], json.loads(sys.argv[4]))")
        for tier in tiers:
            subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "tools"), self.repo, tier.lower(),
                            json.dumps(dict(doc, tier=tier, **more))], check=True, env=self.env)
        return tree

    def ran(self, **env):
        _write(self.env["CALLS"], "")
        r, calls = self.installed(**env)
        self.all = calls
        return r, [c for c in calls if c.startswith(("agent_walk t0", "agent_walk t1", "harness run"))]

    def test_both_tiers_run_first_and_nothing_else_is_added(self):
        r, tiers = self.ran()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(tiers, SUITE_TIERS)
        self.assertEqual(self.all[:2], SUITE_TIERS)

    def test_a_red_tier_stops_before_any_station_is_touched(self):
        for tier, want in (("T0", SUITE_TIERS[:1]), ("T1", SUITE_TIERS)):
            with self.subTest(tier=tier):
                r, _ = self.ran(**{"WALK_RC_" + tier: "1"})
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertEqual(self.all, want)
                self.assertIn(f"stopped: {tier.lower()} exit 1; no station was touched", r.stdout)

    def test_a_pass_of_the_same_station_and_core_is_reused(self):
        self.record("T0", "T1")
        r, tiers = self.ran()
        self.assertEqual((r.returncode, tiers), (0, []), r.stdout)
        self.assertIn("T0 PASS reused gate pass from", r.stdout)
        self.assertIn("T1 PASS reused gate pass from", r.stdout)

    def test_only_the_tier_without_a_pass_runs(self):
        self.record("T0")
        r, tiers = self.ran()
        self.assertEqual((r.returncode, tiers), (0, SUITE_TIERS[1:]), r.stdout)

    def test_a_pass_of_another_core_or_a_dirty_core_is_not_reused(self):
        self.record("T0", "T1")
        self.core_commit("two")
        self.assertEqual(self.ran()[1], SUITE_TIERS, "another core")
        self.record("T0", "T1")
        self.assertEqual(self.ran()[1], [], "the pass of the core that is there")
        _write(os.path.join(self.core, "core.txt"), "edited")
        self.assertEqual(self.ran()[1], SUITE_TIERS, "an edited core")

    def test_a_partial_pass_is_not_reused(self):
        self.record("T1", skip_station_tables=True)
        self.assertEqual(self.ran()[1], SUITE_TIERS)

    def test_a_local_result_that_names_no_core_is_not_reused(self):
        head = self.git(self.repo, "rev-parse", "HEAD")
        for tier in ("T0", "T1"):
            _write(os.path.join(self.repo, "local/test-results", tier, "last.json"),
                   json.dumps(dict(tier=tier, result="pass", tested_commit=head, run_id="x",
                                   ended="2026-12-26T01:02:03Z")))
        self.assertEqual(self.ran()[1], SUITE_TIERS)

    def test_the_station_part_alone_runs_and_is_not_a_pass(self):
        r, tiers = self.ran(T6_NO_T0_T1="1")
        self.assertEqual(tiers, [])
        self.assertTrue(any(c.startswith(T3_WALK) for c in self.all), r.stdout)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("(ROADMAP 4.1 rule 9): not run (T6_NO_T0_T1)", r.stdout)


sys.path.insert(0, os.path.join(ROOT, "tools"))


class InstalledReads(unittest.TestCase):
    """tools/station_read.py's install_state, its station script, the hosted suite's proof and the restarts, offline."""

    PIN = "a" * 40

    def setUp(self):
        import station_read
        self.sr = station_read
        self.tmp = tempfile.mkdtemp(prefix="installed.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(self.sr, "index_release",
                                    lambda ref="main": ({}, {"mARScom-station": self.PIN, "mARScom-web": "b" * 40}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self, rc=0, record="installed=yes", **over):
        got = dict(core="active", src="mARScom-station", commit=self.PIN, edits="0", stale="0", verify="0")
        web = over.pop("web", "b" * 40)
        got.update(over)
        text = "\n".join([record, f"pin mARScom-web {web}", *(f"{k}={v}" for k, v in got.items())]) + "\n"
        return self.sr.install_state("gangleri", lambda station, cmd: (rc, text))

    def test_the_station_at_the_pin_is_ok(self):
        got = self.state()
        self.assertEqual(sorted(got), ["commit", "installed", "ok", "reason"])
        self.assertEqual((got["installed"], got["ok"], got["commit"]), (True, True, self.PIN))

    def test_each_fault_is_not_ok(self):
        for over, why in ((dict(core="inactive"), "not active"), (dict(verify="1"), "--verify exit 1"),
                          (dict(commit=""), "cannot be read"), (dict(edits="2"), "tracked edits"),
                          (dict(stale="3"), "not those of the checkout"), (dict(web="c" * 40), "mARScom-web")):
            with self.subTest(over=over):
                got = self.state(**over)
                self.assertEqual((got["installed"], got["ok"]), (True, False))
                self.assertIn(why, got["reason"])

    def test_not_installed_and_unreachable(self):
        got = self.state(record="installed=no")
        self.assertEqual((got["installed"], got["ok"], got["commit"]), (False, False, None))
        got = self.state(rc=255)
        self.assertEqual((got["installed"], got["ok"]), (False, False))
        self.assertTrue(got["reason"].startswith("cannot be asked"), got)
        self.assertIsNone(self.sr.record_state("har", lambda *a: (255, "")))
        self.assertIn("cannot be asked", self.sr.fresh_refusal("har", lambda *a: (255, "")))

    def test_only_a_difference_no_station_runs_is_accepted_and_it_is_named(self):
        other = "c" * 40
        with mock.patch.object(self.sr, "changed_paths",
                               return_value=["tests/test_x.py", "tools/harness_targets.json"]):
            got = self.state(commit=other)
        self.assertTrue(got["ok"], got)
        self.assertIn("TESTS-ONLY DIFFERENCE", got["reason"])
        for path in ("tools/gale_rx.py", "scripts/install.sh", "src/ale_link.cpp", "plans/services/amateur.json"):
            with mock.patch.object(self.sr, "changed_paths", return_value=["tests/test_x.py", path]):
                got = self.state(commit=other)
            self.assertFalse(got["ok"], got)
            self.assertIn(path, got["reason"])

    def test_fresh_station_refuses_before_it_runs(self):
        import fresh_station
        for state in (True, None):
            with mock.patch.object(self.sr, "record_state", return_value=state), \
                    mock.patch.object(fresh_station, "run") as run, mock.patch("sys.stderr"):
                self.assertEqual(fresh_station.main(["run", "--host", "har"]), 2)
                run.assert_not_called()

    def script(self, name, text):
        _write(os.path.join(self.tmp, "bin", name), "#!/bin/bash\n" + text, exe=True)

    def shell(self, station, cmd):
        env = dict(GIT_ENV, HOME=self.tmp, PATH=os.path.join(self.tmp, "bin") + os.pathsep + os.environ["PATH"])
        p = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout

    def test_the_station_script_reads_a_real_layout(self):
        self.script("systemctl", "echo active\n")
        src = os.path.join(self.tmp, "mARScom-station")
        tree = os.path.join(self.tmp, ".local", "share", "marscom-install", "station")
        for root in (src, tree):
            _write(os.path.join(root, "tools", "a.py"), "a\n")
        _write(os.path.join(src, "scripts", "install.sh"), "exit 0\n")
        _write(os.path.join(tree, "scripts", "install.sh"), "exit 0\n")
        _, out = self.shell("x", "true")
        for args in (("init", "-q"), ("add", "tools", "scripts"), ("commit", "-qm", "one")):
            self.shell("x", f"git -C '{src}' " + " ".join(args))
        head = self.shell("x", f"git -C '{src}' rev-parse HEAD")[1].strip()
        self.assertEqual(self.sr.install_state("x", self.shell)["reason"], "no installed.record")
        _write(os.path.join(self.tmp, ".local", "state", "marscom-install", "installed.record"),
               f"pin mARScom-web {'b' * 40}\n")
        self.PIN = head
        got = self.sr.install_state("x", self.shell)
        self.assertEqual((got["ok"], got["commit"]), (True, head), got)
        _write(os.path.join(tree, "tools", "a.py"), "old\n")
        self.assertIn("1 differ", self.sr.install_state("x", self.shell)["reason"])

    def test_restart_uses_the_scope_that_holds_the_unit(self):
        import follow_on_leg
        log = os.path.join(self.tmp, "restarts")
        self.script("sudo", 'shift; echo "sudo $*" >>"$HOME/restarts"; "$@"\n')
        self.script("systemctl", '[ "$1" = cat ] && { [ "$2" = gale-rx.service ]; exit; }\n'
                                 '[ "$1" = --user ] && echo "user $*" >>"$HOME/restarts"; exit 0\n')
        for unit in ("appliance-core.service", "gale-rx.service"):
            rc, _ = self.shell("x", shlex.join(["sh", "-c", follow_on_leg.RESTART_SH, "restart", unit]))
            self.assertEqual(rc, 0)
        with open(log) as fh:
            self.assertEqual(fh.read().splitlines(),
                             ["user --user reset-failed appliance-core.service",
                              "user --user restart appliance-core.service",
                              "sudo systemctl reset-failed gale-rx.service",
                              "sudo systemctl restart gale-rx.service"])

    def test_the_station_script_restarts_in_the_same_scope(self):
        import test_service
        log = os.path.join(self.tmp, "restarts")
        self.script("systemctl", '[ "$1" = cat ] && { [ "$2" = gale-rx.service ]; exit; }\n'
                                 'echo "$*" >>"$HOME/restarts"; exit 0\n')
        units = ["appliance-core.service", "gale-rx.service"]
        args = test_service.test_args("unblock", local_home=self.tmp, restart=units, defer_wwv=False,
                                      ready={"units": units})
        env = dict(os.environ, HOME=self.tmp, PATH=os.path.join(self.tmp, "bin") + os.pathsep + os.environ["PATH"])
        p = subprocess.run([sys.executable, "-I", "-"], input=test_service.station_script(args), env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertTrue(test_service.answer(p)["ok"], p.stdout + p.stderr)
        with open(log) as fh:
            calls = fh.read().splitlines()
        self.assertEqual(calls, ["--user reset-failed appliance-core.service",
                                 "--user restart appliance-core.service", "reset-failed gale-rx.service",
                                 "restart gale-rx.service", "--user is-active --quiet appliance-core.service",
                                 "is-active --quiet gale-rx.service"])

    def test_t3_gets_its_values_from_the_bare_files(self):
        import fresh_station
        got = {}

        def start(argv, env, **kw):
            got.update(argv=argv, env=env)
            return SimpleNamespace(returncode=1, poll=lambda: 1)

        with mock.patch.object(fresh_station, "read_bare", return_value={}), \
                mock.patch.object(fresh_station, "add_peer_files", lambda s: s), \
                mock.patch.object(fresh_station, "t2_env", return_value={"GALE_RT_HAR_ADDR": "X"}):
            self.assertEqual(fresh_station.t3_from_saga("bare", "out", start=start), 1)
        self.assertEqual(got["argv"][-4:], ["t3", "--from-saga", "--summary-dir", "out"])
        self.assertEqual(got["env"]["GALE_RT_HAR_ADDR"], "X")
        with mock.patch.object(fresh_station, "read_bare", side_effect=OSError("gone")), mock.patch("sys.stdout"):
            self.assertEqual(fresh_station.t3_from_saga("bare", "out", start=self.fail), 2)

    def test_the_legs_open_an_installed_station_as_agent_walk_does(self):
        state = {"installed": True, "ok": True, "commit": "a" * 40, "reason": ""}
        aw = SimpleNamespace(installed_stations=lambda sts: {s: state for s in sts if s == "har"})
        self.assertEqual(self.sr.install_of(aw, "har"), {"install": state})
        self.assertEqual(self.sr.install_of(aw, "gangleri"), {})
        self.assertEqual(self.sr.install_of(SimpleNamespace(), "har"), {})
        opened = 0
        for name in sorted(os.listdir(os.path.join(ROOT, "tools"))):
            if name.endswith("_leg.py"):
                with open(os.path.join(ROOT, "tools", name)) as fh:
                    for line in fh:
                        if "aw.StationIO(" in line:
                            opened += 1
                            self.assertIn("station_read.install_of(aw, ", line, name)
        self.assertGreaterEqual(opened, 10)

    def test_the_view_starts_on_a_terminal_only_and_never_fails(self):
        with open(os.path.join(ROOT, "scripts", "test-menu.sh")) as fh:
            menu = fh.read()
        start = menu[menu.index("view_start() {"):]
        start = start[:start.index("\n}\n") + 3]
        walk = os.path.join(self.tmp, "tools", "agent_walk.py")
        # a relative socket path: a UNIX socket address has 108 bytes, and the scratch path may be long
        _write(walk, "import os, socket, sys\ns = socket.socket(socket.AF_UNIX)\np = 'v.sock'\n"
                     "os.path.exists(p) and os.unlink(p)\ns.bind(p)\nprint(p, flush=True)\nos.read(0, 1)\n")
        script = f'cd {shlex.quote(self.tmp)}\n' + start + \
            f'REPO={shlex.quote(self.tmp)}; INSTALLED=1; view_start; echo "view=${{GALE_VIEW:-none}}"\n'
        out = os.path.join(self.tmp, "out")

        def terminal():
            pid, fd = pty.fork()
            if pid == 0:
                os.execvp("bash", ["bash", "-c", f"{{\n{script}}} >{shlex.quote(out)}"])
            while True:
                try:
                    if not os.read(fd, 4096):
                        break
                except OSError:
                    break
            os.waitpid(pid, 0)
            os.close(fd)
            with open(out) as fh:
                return fh.read().strip()

        self.assertTrue(terminal().endswith("v.sock"))
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, start_new_session=True)
        self.assertEqual(p.stdout.strip(), "view=none")
        _write(walk, "print('usage')\n")   # an agent_walk without the view
        self.assertEqual(terminal(), "view=none")

    def test_rlsu_reads_the_installed_programs(self):
        import rlsu_leg
        with self.assertRaisesRegex(rlsu_leg.Refused, "NOT RUN: .* no ale3g-gen, ale3g-decode"):
            rlsu_leg.installed_programs("har", self.shell)
        bin_dir = os.path.join(self.tmp, ".local", "lib", "rx", "bin")
        for prog in ("ale-link", "ale3g-gen", "ale3g-decode"):
            _write(os.path.join(bin_dir, prog), "x\n", exe=True)
        _write(os.path.join(self.tmp, ".local", "share", "greybeard-ale", "private", "rx-sched", "gale-rx.conf"),
               "ale-link = ~/.local/lib/rx/bin/ale-link\n")
        self.assertEqual(rlsu_leg.installed_programs("har", self.shell),
                         {"ale-rlsu-generator": "~/.local/lib/rx/bin/ale3g-gen",
                          "ale-rlsu-decoder": "~/.local/lib/rx/bin/ale3g-decode"})

    def suite(self, t0_rc=0, t1=True, files=b"files\n"):
        pins = b"pins\n"
        receipt = {"station-pins.txt": hashlib.sha256(pins).hexdigest(),
                   "station-files.txt": hashlib.sha256(files).hexdigest()}
        jobs = [{"side": "base", "name": "t0", "cases": "t0:a t0:b"}, {"side": "base", "name": "t1", "cases": "t1:c"}]

        def fetch(url):
            return {"station-pins.txt": pins, "station-files.txt": b"files\n",
                    "jobs.json": json.dumps(jobs).encode()}[url.rsplit("/", 1)[1]]

        def gh(path):
            if path.endswith("/logs"):
                if path.endswith("/1/logs"):
                    return f"x CASE t0:a rc=0 1s\nx CASE t0:b rc={t0_rc} 1s\n"
                return "x CASE t1:c rc=0 1s\n" if t1 else ""
            if "/jobs?" in path:
                return json.dumps({"jobs": [{"name": "base t0", "id": 1}, {"name": "base t1", "id": 2}]})
            return json.dumps({"workflow_runs": [{"id": 7, "name": "station pin suite", "conclusion": "success",
                                                  "head_sha": "d" * 40,
                                                  "head_repository": {"full_name": "Alex-Pennington/mARScom"}}]})

        with mock.patch.object(self.sr, "index_release", lambda ref="main": (receipt, {})), \
                mock.patch.object(self.sr, "fetch", fetch), mock.patch.object(self.sr, "gh", gh):
            return self.sr.hosted_suite()

    def test_the_hosted_suite_proves_only_by_its_case_results(self):
        proven, line = self.suite()
        self.assertTrue(proven, line)
        self.assertIn("run 7", line)
        self.assertIn("d" * 12, line)
        for kwargs, why in ((dict(t0_rc=1), "t0:b failed"), (dict(t1=False), "t1:c did not report"),
                            (dict(files=b"other\n"), "no successful hosted suite run")):
            proven, line = self.suite(**kwargs)
            self.assertFalse(proven, line)
            self.assertTrue(line.startswith("NOT PROVEN"), line)
            self.assertIn(why, line)


if __name__ == "__main__":
    unittest.main()
