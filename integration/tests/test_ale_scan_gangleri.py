#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for where scripts/ale_scan_gangleri.sh writes, and for the settings
scripts/install_scan_unit.sh puts in the scanner unit.

  python3 -I tests/test_ale_scan_gangleri.py [-v]

Each launcher run copies the launcher and tools/daylog.py into a fake repo under
$TMPDIR (the repo's .tmp/ when TMPDIR is unset), with a fake build/ale-scan (one word on
stdout, one line on stderr) and stubs for sudo, systemctl (calls logged) and pgrep first
on PATH. No radio, no engine, no systemd and no sudo are touched. The scratch
directories are left for inspection.

  - defaults: with GALE_WORDS and GALE_SCAN_LOG unset, the words go to
    local/words-YYYYMMDD.jsonl and the log to local/ale-scan.log, as before
  - set: GALE_WORDS=DIR and GALE_SCAN_LOG=FILE are honoured, their missing
    directories are created, and nothing of either lands in local/
  - GALE_RSP2_TRACE=FILE and GALE_WWV_DIR=DIR are honoured (the fake ale-scan appends
    to the trace and writes clock.json under its --wwv-dir), their missing directories
    are created; unset, they stay local/rsp2_trace.log and local/wwv
  - the store: a setting under GALE_STORE (default /srv/greybeard-store) is used while
    the store is a mount point (a stub mountpoint says so) and falls back to its local/
    default when it is not, with one STORE NOT MOUNTED line, writing nothing under it
  - a store that will not take writes at start (a stub mountpoint says mounted, but
    the target directories are read-only, or a stub findmnt says the mount is ro) falls
    back the same way, and the STORE NOT MOUNTED line says why; every output directory
    is probed, the probe syncs (a dd whose fsync fails), a rw mount carrying
    errors=remount-ro is used, probe files left behind are removed, GALE_STORE with a
    trailing slash still matches, and bad *_SECS settings take their defaults
  - a hung write probe (a stub dd that ignores TERM, or a stub timeout that never
    returns) is given up on after GALE_STORE_PROBE_SECS and the store is not used; a
    hung dd is killed, not left behind
  - daylog.py through the launcher: a store day file that takes no writes or no fsync
    sends the words to local/words
  - the store failing mid-run (it goes ro, or its directories stop taking writes): the
    watch logs one STORE FAILED line to stderr and local/ale-scan.log, ends ale-scan
    through TERM, and the launcher exits 75, its last line in local/ when its log was on
    the store (and where it was otherwise). The failure is kept in
    $XDG_RUNTIME_DIR/ale-scan.store-failed: for 60 min a start goes to local/ without
    probing; an older marker is dropped and the store probed. A run that will not end
    (ale-scan ignores TERM, a child holds the pipe) has ale-scan and daylog.py killed
    after GALE_STORE_GRACE_SECS; a launcher that will not end is killed by the watch
    after it stops sdrplay.service and writes the "stopped" line; a launcher ended from
    outside is left alone
  - decode routing: the launcher gives ale-scan the station's engine, the overflow engine
    (GALE_OVERFLOW, none when empty), the spool and the results directory; captures and
    spool on the store fall back to local/fallback/ with it, and at a start on the store
    the fallback's words and spool are moved in first (one catch-up line; files from before
    the store are left alone)
  - the station engine (scripts/ale_engine_station.sh): captures on the store when it
    passes, local/fallback/captures when not (or while the store-failed marker is fresh),
    the fallback's captures moved in at a start on the store, the modem hook only when the
    modem programs are there
  - the unit: install_scan_unit.sh --render sets none of them without --words,
    --scan-log, --rsp2-trace, --wwv-dir, --captures, --spool, and sets each with its
    option; a relative path is refused; three units, the link forwarding 7374
"""
import datetime
import json
import glob
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
LAUNCHER = os.path.join(EXAMPLE, "scripts", "ale_scan_gangleri.sh")
INSTALL = os.path.join(EXAMPLE, "scripts", "install_scan_unit.sh")
# The launcher's one service, made up, as the tables name it (docs/services.md): no code names one.
SVC = "test-svc"
WORD = '{"service":"%s","test":"word"}' % SVC
LATE_WORD = '{"service":"%s","test":"late"}' % SVC
# Its scan plan, made up (test-only dials).
SCAN_PLAN = "service %s\nrate 8000000\nbw_khz 7000\ndwell 2.0\nwindow 4120000 4100000\n" % SVC
# The test's settings that are now the table's data columns, and their old defaults (under local/).
DATA_SETTINGS = {"GALE_WORDS": ("word_log", "."), "GALE_CAPTURES": ("captures", "captures"),
                 "GALE_SPOOL": ("spool", "spool")}


def service_table(**data):
    """The test service's table, from the loader's fixture, with these data columns."""
    with open(os.path.join(REPO, "tests", "fixtures", "services", "test-svc.json")) as f:
        t = json.load(f)
    t["receive"].update(scan_plan="plans/x.plan", schedule_source=None, overflow_engine=True, trim=None)
    t["data"] = dict(word_log=".", captures="captures", spool="spool", store=".", fallback="fallback")
    t["data"].update(data)
    return t

STUBS = {
    # sudo -n CMD...: run CMD (the stub systemctl)
    "sudo": '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n',
    # systemctl: every call logged to ../systemctl.calls (beside bin/)
    "systemctl": ('#!/bin/sh\necho "$*" >> "$(dirname "$0")/../systemctl.calls"\n'
                  '[ "$1" = --user ] && { echo active; exit 0; }\n'
                  'case $1 in is-enabled) echo disabled ;; is-active) echo inactive ;; esac\nexit 0\n'),
    "pgrep": "#!/bin/sh\nexit 1\n",
}
# The fake ale-scan: logs its arguments, writes clock.json under its --wwv-dir (default
# local/wwv, as ale-scan's) and appends to $GALE_RSP2_TRACE when set (fopen "a", so the
# directory must exist), then one word.
ALE_SCAN = """#!/bin/sh
echo "ale-scan: fake args: $*" >&2
w=local/wwv
while [ $# -gt 0 ]; do [ "$1" = --wwv-dir ] && w=$2; shift; done
mkdir -p "$w" && echo '{}' > "$w/clock.json"
if [ -n "${GALE_RSP2_TRACE:-}" ]; then echo trace >> "$GALE_RSP2_TRACE" || exit 3; fi
echo '%s'
echo 'ale-scan: fake run' >&2
# FAKE_SCAN_HOLD=1: scan on until TERM, then finish the visit (one more word) and exit 0.
# FAKE_SCAN_HOLD=stuck: TERM is ignored, as by a scan blocked on a write to a dead disk.
if [ "${FAKE_SCAN_HOLD:-}" = stuck ]; then
  trap '' TERM
  sleep 60 &        # holds the word pipe open after this process is gone
  while :; do sleep 0.2; done
fi
if [ -n "${FAKE_SCAN_HOLD:-}" ]; then
  trap 'echo "%s"; echo "ale-scan: fake ended by TERM" >&2; exit 0' TERM
  while :; do sleep 0.2; done
fi
exit "${FAKE_SCAN_RC:-0}"   # FAKE_SCAN_RC=N: the scan fails with status N
""" % (WORD, LATE_WORD.replace('"', '\\"'))
SETTINGS = ("GALE_WORDS", "GALE_SCAN_LOG", "GALE_RSP2_TRACE", "GALE_WWV_DIR", "GALE_STORE", "GALE_OVERFLOW",
            "GALE_CAPTURES", "GALE_SPOOL", "GALE_STORE_CATCHUP_SECS",
            "GALE_STORE_WATCH_SECS", "GALE_STORE_PROBE_SECS", "GALE_STORE_GRACE_SECS", "FAKE_SCAN_HOLD",
            "FAKE_SCAN_RC")


def tables_in(base, repo, **data):
    """The fake repo's tools for the tables, its scan plan, and the services dir with the test
    service's table (data: its data columns); the env that points the launchers at it."""
    for t in ("services.py", "scan_set.py", "merge_plan.py", "qrg_plan.py", "ale_schedule.py", "daylog.py",
              "channels.py", "sdr_input.py"):  # scan_set checks the plans against the channel table
        shutil.copy(os.path.join(REPO, "tools", t), os.path.join(repo, "tools"))
    os.makedirs(os.path.join(repo, "plans"), exist_ok=True)
    with open(os.path.join(repo, "plans", "x.plan"), "w") as f:
        f.write(SCAN_PLAN)
    d = os.path.join(base, "services")
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o755)
    path = os.path.join(d, SVC + ".json")
    with open(path, "w") as f:
        json.dump(service_table(**data), f)
    os.chmod(path, 0o644)
    return dict(GREYBEARD_SERVICES_DIR=d, GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()),
                GALE_TERMINAL_DIR=os.path.join(base, "terminal"))


def write_exec(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class Launcher(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.base = tempfile.mkdtemp(prefix="ale_scan_gangleri.", dir=TMP)
        self.repo = os.path.join(self.base, "repo")
        for d in ("scripts", "tools", "build", "bin", "run"):
            os.makedirs(os.path.join(self.repo if d != "bin" and d != "run" else self.base, d))
        shutil.copy(LAUNCHER, os.path.join(self.repo, "scripts"))
        for t in ("daylog.py", "services.py", "scan_set.py", "merge_plan.py", "qrg_plan.py", "ale_schedule.py",
                  "channels.py", "sdr_input.py"):
            shutil.copy(os.path.join(REPO, "tools", t), os.path.join(self.repo, "tools"))
        os.makedirs(os.path.join(self.repo, "plans"))
        with open(os.path.join(self.repo, "plans", "x.plan"), "w") as f:
            f.write(SCAN_PLAN)
        self.services = os.path.join(self.base, "services")
        os.makedirs(self.services)
        os.chmod(self.services, 0o755)
        self.write_table()
        shutil.copy(os.path.join(REPO, "tools", "store_catchup.py"), os.path.join(self.repo, "tools"))
        write_exec(os.path.join(self.repo, "build", "ale-scan"), ALE_SCAN)
        for name, text in STUBS.items():
            write_exec(os.path.join(self.base, "bin", name), text)

    def write_table(self, **data):
        path = os.path.join(self.services, SVC + ".json")
        with open(path, "w") as f:
            json.dump(service_table(**data), f)
        os.chmod(path, 0o644)

    def launcher_env(self, **env):
        data = {col: env.pop(k) for k, (col, _) in DATA_SETTINGS.items() if k in env}
        self.write_table(**data)
        e = {k: v for k, v in os.environ.items() if k not in SETTINGS}
        e.update(PATH=os.path.join(self.base, "bin") + os.pathsep + e.get("PATH", "/usr/bin:/bin"),
                 HOME=self.base, XDG_RUNTIME_DIR=os.path.join(self.base, "run"),
                 WWV_LIVE=os.path.join(self.base, "no-wwv-live"), GALE_CONTROL="", GALE_RSP2_TRACE="",
                 GREYBEARD_SERVICES_DIR=self.services, GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()),
                 GALE_TERMINAL_DIR=os.path.join(self.base, "terminal"),
                 GREYBEARD_RADIO_TABLE=os.path.join(self.base, "no-radios.json"))   # none: the model's default
        e.update(env)
        return e

    def run_launcher(self, **env):
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_scan_gangleri.sh")],
                           env=self.launcher_env(**env), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def words_in(self, d):
        files = glob.glob(os.path.join(d, "words-[0-9]*.jsonl"))
        self.assertEqual(len(files), 1, (d, os.listdir(d) if os.path.isdir(d) else None))
        self.assertRegex(os.path.basename(files[0]), r"^words-\d{8}\.jsonl$")
        with open(files[0]) as f:
            self.assertEqual(f.read(), WORD + "\n")

    def log_in(self, path):
        with open(path) as f:
            log = f.read()
        self.assertIn("[ale_scan_gangleri] ", log)
        self.assertRegex(log, r"scan set: scan-[0-9a-f]{12}\.plan \(%s\) scan" % SVC)
        self.assertIn("ale-scan: fake run", log)   # ale-scan's own stderr
        self.assertIn("ale-scan exited 0", log)

    def test_defaults_unchanged(self):
        self.run_launcher()
        local = os.path.join(self.repo, "local")
        self.words_in(local)
        self.log_in(os.path.join(local, "ale-scan.log"))

    def test_the_radio_table_s_sdr_input_is_ale_scan_s_antenna(self):
        """No column, no --antenna: ale-scan takes the model's default, as before the column."""
        table = os.path.join(self.base, "radios.json")
        rows = {"radios": [{"radio": "rsp2", "driver": "ale-scan", "receive": True, "transmit": False}]}
        with open(table, "w") as f:
            json.dump(rows, f)
        self.run_launcher(GREYBEARD_RADIO_TABLE=table)
        log_path = os.path.join(self.repo, "local", "ale-scan.log")
        self.assertNotIn("--antenna", open(log_path).read())
        rows["radios"][0]["sdrInput"] = "C"
        with open(table, "w") as f:
            json.dump(rows, f)
        self.run_launcher(GREYBEARD_RADIO_TABLE=table)
        self.assertIn("--antenna C", open(log_path).read())

    def test_a_bad_sdr_input_refuses_the_start(self):
        table = os.path.join(self.base, "radios.json")
        with open(table, "w") as f:
            json.dump({"radios": [{"radio": "rsp2", "driver": "ale-scan", "receive": True, "transmit": False,
                                   "sdrInput": "Z"}]}, f)
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_scan_gangleri.sh")],
                           env=self.launcher_env(GREYBEARD_RADIO_TABLE=table), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("refusing: the radio table's SDR input: the radio table's sdrInput is not one of", r.stderr)

    def test_leg_wwv_deferral_names_the_leg(self):
        once = os.path.join(self.repo, "local", "scan", "wwv-defer-once")
        os.makedirs(os.path.dirname(once), exist_ok=True)
        with open(once, "w") as f:
            f.write("30 leg\n")
        r = self.run_launcher()
        self.assertIn("none for 30 min (leg WWV deferral)", r.stderr)
        self.assertNotIn("--fresh", r.stderr)

    def test_a_one_shot_wwv_defer_is_taken_once(self):
        """Alex, 2026-12-01: "Skip WWV on --fresh restart". --fresh leaves local/scan/wwv-defer-once when it restarts
        the scanner for a new build: that start passes --wwv-defer-mins and removes the file; the next start does not."""
        once = os.path.join(self.repo, "local", "scan", "wwv-defer-once")
        os.makedirs(os.path.dirname(once), exist_ok=True)
        with open(once, "w") as f:
            f.write("30 fresh\n")
        self.run_launcher()
        with open(os.path.join(self.repo, "local", "ale-scan.log")) as f:
            log = f.read()
        self.assertIn("--wwv-defer-mins 30", log)
        self.assertIn("this start skips its opening WWV block: none for 30 min (--fresh restarted it for a new build or launcher)", log)
        self.assertFalse(os.path.exists(once), "taken once")
        self.run_launcher()
        with open(os.path.join(self.repo, "local", "ale-scan.log")) as f:
            log = f.read()
        self.assertEqual(log.count("--wwv-defer-mins"), 1, "the next start carries nothing")

    def test_wwv_off_holds_on_every_start_while_its_file_is_there(self):
        """Alex, 2026-12-01: "The wwv needs to be disabled while we proof the rest of the system". --fresh leaves
        local/scan/wwv-off: every start passes --no-wwv and keeps the file; without it no start does."""
        self.run_launcher()
        log = open(os.path.join(self.repo, "local", "ale-scan.log")).read()
        self.assertNotIn("--no-wwv", log)
        off = os.path.join(self.repo, "local", "scan", "wwv-off")
        os.makedirs(os.path.dirname(off), exist_ok=True)
        with open(off, "w") as f:
            f.write("off\n")
        for n in (1, 2):
            self.run_launcher()
            log = open(os.path.join(self.repo, "local", "ale-scan.log")).read()
            self.assertEqual(log.count("--no-wwv"), n, "every start, not once")
            self.assertEqual(log.count("WWV off: no clock-sync block in this start"), n)
            self.assertTrue(os.path.exists(off), "persistent: the launcher never removes it")

    def run_failing(self, **env):
        """The launcher with a scan that exits 3: (returncode, its log). A launcher that loops on instead of
        exiting is a failure here, not a hang."""
        try:
            r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_scan_gangleri.sh")],
                               env=self.launcher_env(FAKE_SCAN_RC="3", **env), capture_output=True, text=True,
                               timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("the launcher did not exit after ale-scan failed: it ran the scan again")
        with open(os.path.join(self.repo, "local", "ale-scan.log")) as f:
            return r.returncode, f.read()

    def test_a_failed_scan_is_the_launcher_s_exit(self):
        """The unit's Restart=on-failure needs the scan's failure: ale-scan's status, not the day log's, is the
        launcher's exit."""
        rc, log = self.run_failing()
        self.assertEqual(rc, 3, log)
        self.assertIn("ale-scan exited 3", log)

    def test_a_failed_slot_is_the_launcher_s_exit(self):
        """In a slot (the scan set has a stop time) a failed ale-scan ends the launcher with its status, once; it
        is not read as 0 and run again."""
        real = os.path.join(self.repo, "tools", "scan_set_real.py")
        os.rename(os.path.join(self.repo, "tools", "scan_set.py"), real)
        # build answers a slot an hour long on the fake plan; folders and base are the real tool's.
        write_exec(os.path.join(self.repo, "tools", "scan_set.py"), textwrap.dedent(f"""\
            import runpy, sys, time
            if sys.argv[1:2] == ["build"]:
                print("plan={os.path.join(self.repo, 'plans', 'x.plan')} mode=scan stop=%d scanned=test" % (time.time() + 3600))
                print("a test slot", file=sys.stderr)
                sys.exit(0)
            sys.argv[0] = {real!r}
            runpy.run_path({real!r}, run_name="__main__")
            """))
        rc, log = self.run_failing()
        self.assertEqual(rc, 3, log)
        self.assertIn("slot ended (ale-scan exit 3)", log)
        self.assertEqual(log.count("ale-scan: fake run"), 1, "the failed slot is not run again")

    def test_settings_honoured(self):
        store = os.path.join(self.base, "store", "greybeard-ale", "gangleri")
        words = os.path.join(store, "words")
        log = os.path.join(store, "scan-log", "ale-scan.log")
        self.assertFalse(os.path.exists(store))
        self.run_launcher(GALE_WORDS=words, GALE_SCAN_LOG=log)
        self.words_in(words)
        self.log_in(log)
        local = os.path.join(self.repo, "local")
        self.assertEqual(glob.glob(os.path.join(local, "words*")), [])
        self.assertFalse(os.path.exists(os.path.join(local, "ale-scan.log")))

    def test_each_setting_alone(self):
        words = os.path.join(self.base, "w")
        self.run_launcher(GALE_WORDS=words)
        self.words_in(words)
        self.log_in(os.path.join(self.repo, "local", "ale-scan.log"))
        log = os.path.join(self.base, "l", "scan.log")
        self.run_launcher(GALE_SCAN_LOG=log)
        self.log_in(log)


    def stub_mountpoint(self, rc):
        # mountpoint -q PATH: logs PATH, answers rc (0: a mount point)
        write_exec(os.path.join(self.base, "bin", "mountpoint"),
                   '#!/bin/sh\necho "$2" >> "%s"\nexit %d\n' % (os.path.join(self.base, "mountpoint.calls"), rc))

    def test_trace_and_wwv_defaults(self):
        self.run_launcher(GALE_RSP2_TRACE="local/rsp2_trace.log")
        local = os.path.join(self.repo, "local")
        self.assertTrue(os.path.isfile(os.path.join(local, "wwv", "clock.json")))
        with open(os.path.join(local, "rsp2_trace.log")) as f:
            self.assertEqual(f.read(), "trace\n")

    def test_trace_default_when_unset(self):
        e = self.launcher_env()
        e.pop("GALE_RSP2_TRACE")
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_scan_gangleri.sh")],
                           env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "local", "rsp2_trace.log")))
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "local", "wwv", "clock.json")))

    def test_trace_and_wwv_honoured(self):
        store = os.path.join(self.base, "store", "greybeard-ale", "gangleri")
        trace = os.path.join(store, "rsp2-trace", "rsp2_trace.log")
        wwv = os.path.join(store, "wwv")
        self.run_launcher(GALE_RSP2_TRACE=trace, GALE_WWV_DIR=wwv)
        with open(trace) as f:
            self.assertEqual(f.read(), "trace\n")
        self.assertTrue(os.path.isfile(os.path.join(wwv, "clock.json")))
        local = os.path.join(self.repo, "local")
        self.assertFalse(os.path.exists(os.path.join(local, "wwv")))
        self.assertFalse(os.path.exists(os.path.join(local, "rsp2_trace.log")))

    def store_settings(self, root):
        g = os.path.join(root, "greybeard-ale", "gangleri")
        return dict(GALE_WORDS=os.path.join(g, "words"),
                    GALE_SCAN_LOG=os.path.join(g, "scan-log", "ale-scan.log"),
                    GALE_RSP2_TRACE=os.path.join(g, "rsp2-trace", "rsp2_trace.log"),
                    GALE_WWV_DIR=os.path.join(g, "wwv"))

    def assert_local(self, r):
        local = os.path.join(self.repo, "local")
        self.words_in(os.path.join(local, "fallback", "words"))
        self.log_in(os.path.join(local, "ale-scan.log"))
        self.assertTrue(os.path.isfile(os.path.join(local, "rsp2_trace.log")))
        self.assertTrue(os.path.isfile(os.path.join(local, "wwv", "clock.json")))
        lines = [l for l in r.stderr.splitlines() if "STORE NOT MOUNTED" in l]
        self.assertEqual(len(lines), 1, r.stderr)
        for what in ("words", "scan-log", "rsp2-trace", "wwv"):
            self.assertIn(what, lines[0])
        with open(os.path.join(local, "ale-scan.log")) as f:
            self.assertEqual(f.read().count("STORE NOT MOUNTED"), 1)

    def test_store_mounted(self):
        root = os.path.join(self.base, "srv-store")
        os.makedirs(root)
        self.stub_mountpoint(0)
        s = self.store_settings(root)
        r = self.run_launcher(GALE_STORE=root, **s)
        self.assertNotIn("STORE NOT MOUNTED", r.stderr)
        self.words_in(s["GALE_WORDS"])
        self.log_in(s["GALE_SCAN_LOG"])
        self.assertTrue(os.path.isfile(s["GALE_RSP2_TRACE"]))
        self.assertTrue(os.path.isfile(os.path.join(s["GALE_WWV_DIR"], "clock.json")))
        with open(os.path.join(self.base, "mountpoint.calls")) as f:
            self.assertEqual(set(f.read().split()), {root})

    def test_store_not_mounted(self):
        root = os.path.join(self.base, "srv-store")
        os.makedirs(root)
        self.stub_mountpoint(1)
        r = self.run_launcher(GALE_STORE=root, **self.store_settings(root))
        self.assert_local(r)
        self.assertEqual(os.listdir(root), [])   # nothing hidden under the mount point

    def test_store_not_mounted_real_check(self):
        # No stub: the real mountpoint(1) on a plain directory.
        root = os.path.join(self.base, "srv-store")
        os.makedirs(root)
        r = self.run_launcher(GALE_STORE=root, **self.store_settings(root))
        self.assert_local(r)
        self.assertEqual(os.listdir(root), [])

    def test_store_default_root(self):
        # GALE_STORE unset: /srv/greybeard-store. Only run where it is not mounted.
        if subprocess.run(["mountpoint", "-q", "/srv/greybeard-store"]).returncode == 0:
            self.skipTest("/srv/greybeard-store is mounted here")
        existed = os.path.exists("/srv/greybeard-store/greybeard-ale")
        r = self.run_launcher(**self.store_settings("/srv/greybeard-store"))
        self.assert_local(r)
        if not existed:
            self.assertFalse(os.path.exists("/srv/greybeard-store/greybeard-ale"))

    def test_off_store_paths_unchecked(self):
        # A setting outside the store is used as given, mounted or not.
        self.stub_mountpoint(1)
        words = os.path.join(self.base, "w")
        r = self.run_launcher(GALE_STORE=os.path.join(self.base, "srv-store"), GALE_WORDS=words)
        self.assertNotIn("STORE NOT MOUNTED", r.stderr)
        self.words_in(words)
        self.assertFalse(os.path.exists(os.path.join(self.base, "mountpoint.calls")))


    # --- the store will not take writes -------------------------------------------------

    def target_dirs(self, s):
        return [s["GALE_WORDS"], os.path.dirname(s["GALE_SCAN_LOG"]),
                os.path.dirname(s["GALE_RSP2_TRACE"]), s["GALE_WWV_DIR"]]

    def read_only_dirs(self, dirs):
        """Make DIRS, then take write permission away."""
        if os.geteuid() == 0:
            self.skipTest("root writes into a read-only directory")
        for d in dirs:
            os.makedirs(d, exist_ok=True)
        for d in dirs:
            os.chmod(d, 0o555)
            self.addCleanup(os.chmod, d, 0o755)
        return dirs

    def stub_findmnt(self, flag):
        # findmnt ... -T PATH: a ro mount while FLAG exists, otherwise a rw one; both carry
        # errors=remount-ro, which is not "ro"
        write_exec(os.path.join(self.base, "bin", "findmnt"),
                   '#!/bin/sh\nif [ -e "%s" ]; then echo "ro,relatime ro,errors=remount-ro"; '
                   'else echo "rw,relatime rw,errors=remount-ro"; fi\n' % flag)

    def assert_fell_back(self, r, why):
        self.assert_local(r)
        line = [l for l in r.stderr.splitlines() if "STORE NOT MOUNTED" in l][0]
        self.assertIn(why, line)
        self.assertNotIn("STORE FAILED", r.stderr)
        return line

    def assert_on_store(self, r, s):
        self.assertNotIn("STORE NOT MOUNTED", r.stderr)
        self.assertIn("in use (write probe passed)", r.stderr)
        self.words_in(s["GALE_WORDS"])
        self.log_in(s["GALE_SCAN_LOG"])

    def store_root(self, mounted=0):
        root = os.path.join(self.base, "srv-store")
        os.makedirs(root)
        self.stub_mountpoint(mounted)
        return root, self.store_settings(root)

    def mountpoint_calls(self):
        f = os.path.join(self.base, "mountpoint.calls")
        if not os.path.exists(f):
            return 0
        with open(f) as fh:
            return len(fh.read().split())

    def test_store_not_writable_at_start(self):
        root, s = self.store_root()
        dirs = self.read_only_dirs(self.target_dirs(s))
        r = self.run_launcher(GALE_STORE=root, **s)
        self.assert_fell_back(r, "not writable")
        for d in dirs:
            self.assertEqual(os.listdir(d), [])

    def test_every_store_directory_is_probed(self):
        # Only the last output directory (wwv) will not take writes.
        root, s = self.store_root()
        self.read_only_dirs([s["GALE_WWV_DIR"]])
        r = self.run_launcher(GALE_STORE=root, **s)
        line = self.assert_fell_back(r, "not writable")
        self.assertIn(s["GALE_WWV_DIR"], line)

    def test_store_mounted_read_only_at_start(self):
        root, s = self.store_root()
        flag = os.path.join(self.base, "store-ro")
        open(flag, "w").close()
        self.stub_findmnt(flag)
        r = self.run_launcher(GALE_STORE=root, **s)
        self.assert_fell_back(r, "read-only")
        self.assertEqual(os.listdir(root), [])

    def test_rw_store_with_errors_remount_ro_is_used(self):
        root, s = self.store_root()
        self.stub_findmnt(os.path.join(self.base, "store-ro"))     # no flag: rw,errors=remount-ro
        self.assert_on_store(self.run_launcher(GALE_STORE=root, **s), s)

    def test_fsync_failure_at_start(self):
        # Writes land in the page cache but fsync fails (a drive that has dropped): a dd
        # with conv=fsync fails, one without it would succeed.
        root, s = self.store_root()
        write_exec(os.path.join(self.base, "bin", "dd"),
                   '#!/bin/sh\ncase "$*" in *conv=fsync*) echo "dd: fsync failed" >&2; exit 1 ;; esac\n'
                   'exec /usr/bin/dd "$@"\n' if os.path.exists("/usr/bin/dd") else
                   '#!/bin/sh\ncase "$*" in *conv=fsync*) exit 1 ;; esac\nexec /bin/dd "$@"\n')
        r = self.run_launcher(GALE_STORE=root, **s)
        self.assert_fell_back(r, "not writable")

    def test_probe_leftovers_removed(self):
        root, s = self.store_root()
        dirs = self.target_dirs(s)
        for d in dirs:
            os.makedirs(d)
            open(os.path.join(d, ".ale-scan-probe.12345"), "w").close()
        self.assert_on_store(self.run_launcher(GALE_STORE=root, **s), s)
        for d in dirs:
            self.assertEqual(glob.glob(os.path.join(d, ".ale-scan-probe.*")), [], d)

    def test_store_trailing_slash(self):
        root, s = self.store_root(mounted=1)
        r = self.run_launcher(GALE_STORE=root + "/", **s)
        self.assert_local(r)
        self.assertEqual(os.listdir(root), [])

    def test_bad_seconds_settings_take_defaults(self):
        # WATCH_SECS "bad" used as given would make the watch check without pause.
        root, s = self.store_root()
        r = self.run_launcher(GALE_STORE=root, GALE_STORE_WATCH_SECS="bad", GALE_STORE_PROBE_SECS="0",
                              GALE_STORE_GRACE_SECS="-5", **s)
        self.assert_on_store(r, s)
        self.assertIn("checked every 30 s", r.stderr)
        self.assertLessEqual(self.mountpoint_calls(), 2)
        self.assertNotIn("invalid", r.stderr)

    def hang_stub(self, name):
        # NAME ignores TERM and sleeps, as a write blocked on a dropped disk would;
        # its pids are kept so the test can check on them and end them.
        pids = os.path.join(self.base, "hung.pids")
        write_exec(os.path.join(self.base, "bin", name),
                   "#!/bin/sh\ntrap '' TERM\necho $$ >> '%s'\nexec sleep 30\n" % pids)

        def found():
            if not os.path.exists(pids):
                return []
            with open(pids) as f:
                return [int(p) for p in f.read().split()]

        def reap():
            for p in found():
                try:
                    os.kill(p, 9)
                except ProcessLookupError:
                    pass
        self.addCleanup(reap)
        return found

    def test_hung_probe_times_out(self):
        for name in ("dd", "timeout"):
            with self.subTest(hung=name):
                self.setUp()
                root, s = self.store_root()
                found = self.hang_stub(name)
                t0 = time.monotonic()
                r = self.run_launcher(GALE_STORE=root, GALE_STORE_PROBE_SECS="1", **s)
                self.assertLess(time.monotonic() - t0, 20, r.stderr)
                self.assert_fell_back(r, "timed out")
                if name == "dd":
                    # timeout -k: the hung writer was killed, not left behind
                    time.sleep(0.5)
                    self.assertTrue(found())
                    for pid in found():
                        self.assertFalse(os.path.exists("/proc/%d" % pid), "hung dd %d left running" % pid)

    def test_store_without_hard_links_is_not_used(self):
        # The catch-up places files by link(2): a store that will not take a hard link is not
        # used (a stub ln that fails, standing in for such a file system).
        root, s = self.store_root()
        write_exec(os.path.join(self.base, "bin", "ln"), "#!/bin/sh\nexit 1\n")
        r = self.run_launcher(GALE_STORE=root, **s)
        line = [l for l in r.stderr.splitlines() if "STORE NOT MOUNTED" in l]
        self.assertEqual(len(line), 1, r.stderr)
        self.assertIn("write probe", line[0])

    # --- decode routing: engines, spool, results, catch-up --------------------------------

    def fake_args(self, log):
        with open(log) as f:
            return [l for l in f.read().splitlines() if "ale-scan: fake args:" in l][-1]

    def test_routing_defaults(self):
        self.run_launcher()
        a = self.fake_args(os.path.join(self.repo, "local", "ale-scan.log"))
        for want in ("--engine 127.0.0.1:7373", "--overflow-engine 127.0.0.1:7374", "--spool local/spool",
                     "--spool-fallback local/fallback/spool", "--results local/captures",
                     "--results-fallback local/fallback/results", "--verdicts-fallback local/fallback/captures"):
            self.assertIn(want, a)

    def test_no_overflow_engine(self):
        r = self.run_launcher(GALE_OVERFLOW="")
        a = self.fake_args(os.path.join(self.repo, "local", "ale-scan.log"))
        self.assertNotIn("--overflow-engine", a)
        self.assertIn("overflow none", r.stderr)

    def test_on_the_fallback_returned_captures_stay_apart(self):
        root, s = self.store_root(mounted=1)
        g = os.path.dirname(s["GALE_WORDS"])
        s.update(GALE_CAPTURES=os.path.join(g, "captures"))
        self.run_launcher(GALE_STORE=root, **s)
        a = self.fake_args(os.path.join(self.repo, "local", "ale-scan.log"))
        self.assertIn("--results local/fallback/captures ", a)
        self.assertIn("--remote-results local/fallback/results", a)

    def test_captures_and_spool_on_the_store(self):
        root, s = self.store_root()
        g = os.path.dirname(s["GALE_WORDS"])
        s.update(GALE_CAPTURES=os.path.join(g, "captures"), GALE_SPOOL=os.path.join(g, "spool"))
        self.run_launcher(GALE_STORE=root, **s)
        a = self.fake_args(s["GALE_SCAN_LOG"])
        self.assertIn("--spool %s " % s["GALE_SPOOL"], a)
        self.assertIn("--results %s " % s["GALE_CAPTURES"], a)
        self.assertTrue(os.path.isdir(s["GALE_SPOOL"]) and os.path.isdir(s["GALE_CAPTURES"]))

    def test_captures_and_spool_fall_back_with_the_store(self):
        root, s = self.store_root(mounted=1)
        g = os.path.dirname(s["GALE_WORDS"])
        s.update(GALE_CAPTURES=os.path.join(g, "captures"), GALE_SPOOL=os.path.join(g, "spool"))
        r = self.run_launcher(GALE_STORE=root, **s)
        a = self.fake_args(os.path.join(self.repo, "local", "ale-scan.log"))
        self.assertIn("--spool local/fallback/spool ", a)
        self.assertIn("--results local/fallback/captures ", a)
        line = [l for l in r.stderr.splitlines() if "STORE NOT MOUNTED" in l][0]
        self.assertIn("captures local/fallback/captures", line)
        self.assertIn("spool local/fallback/spool", line)
        self.assertNotIn("catch-up:", r.stderr)
        self.assertEqual(os.listdir(root), [])

    def test_catch_up_at_a_start_on_the_store(self):
        root, s = self.store_root()
        g = os.path.dirname(s["GALE_WORDS"])
        s.update(GALE_SPOOL=os.path.join(g, "spool"))
        local = os.path.join(self.repo, "local")
        fw, fs = os.path.join(local, "fallback", "words"), os.path.join(local, "fallback", "spool")
        os.makedirs(fw)
        os.makedirs(fs)
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        with open(os.path.join(fw, "words-%s.jsonl" % day), "w") as f:
            f.write('{"unix":1,"w":"fallback"}\n')
        with open(os.path.join(fs, "j0000000000001-v1.p00.galf"), "wb") as f:
            f.write(b"job")
        old = os.path.join(local, "words-20261101.jsonl")   # from before the store: left alone
        with open(old, "w") as f:
            f.write("old\n")
        r = self.run_launcher(GALE_STORE=root, **s)
        said = [l for l in r.stderr.splitlines() if "catch-up:" in l]
        self.assertEqual(len(said), 1, r.stderr)
        self.assertIn("1 file(s) moved", said[0])
        self.assertIn("from 1 day file(s); 0 left", said[0])
        with open(os.path.join(s["GALE_WORDS"], "words-%s.jsonl" % day)) as f:
            got = f.read().splitlines()
        self.assertEqual(got, ['{"unix":1,"w":"fallback"}', WORD])   # merged first, then the run's word
        self.assertEqual(os.listdir(fw), [])
        self.assertEqual(os.listdir(fs), [])
        self.assertTrue(os.path.exists(os.path.join(s["GALE_SPOOL"], "j0000000000001-v1.p00.galf")))
        with open(old) as f:
            self.assertEqual(f.read(), "old\n")

    def caps_setup(self, engine_dir):
        root, s = self.store_root()
        g = os.path.dirname(s["GALE_WORDS"])
        s.update(GALE_CAPTURES=os.path.join(g, "captures"))
        local = os.path.join(self.repo, "local")
        fc = os.path.join(local, "fallback", "captures")
        os.makedirs(fc)
        with open(os.path.join(fc, "c_7000.0kHz.json"), "w") as f:
            f.write("{}")
        os.utime(os.path.join(fc, "c_7000.0kHz.json"), (time.time() - 120,) * 2)   # settled
        with open(os.path.join(local, "engine_status.json"), "w") as f:
            f.write('{"t":1,"captures_dir":"%s"}' % engine_dir)
        return root, s, fc

    def test_spool_bad_caught_up_too(self):
        root, s = self.store_root()
        g = os.path.dirname(s["GALE_WORDS"])
        s.update(GALE_SPOOL=os.path.join(g, "spool"))
        bad = os.path.join(self.repo, "local", "fallback", "spool", "bad")
        os.makedirs(bad)
        with open(os.path.join(bad, "j0000000000009-v9.p00.galf"), "wb") as f:
            f.write(b"x")
        self.run_launcher(GALE_STORE=root, **s)
        self.assertEqual(os.listdir(bad), [])
        self.assertTrue(os.path.exists(os.path.join(s["GALE_SPOOL"], "bad", "j0000000000009-v9.p00.galf")))

    def test_results_in_the_fallback_caught_up(self):
        root, s, fc = self.caps_setup("/srv/greybeard-store/greybeard-ale/gangleri/captures")
        r = self.run_launcher(GALE_STORE=root, **s)
        self.assertEqual(os.listdir(fc), [])
        self.assertTrue(os.path.exists(os.path.join(s["GALE_CAPTURES"], "c_7000.0kHz.json")))
        self.assertIn("catch-up:", r.stderr)
        self.assertNotIn("restarting it onto the store", r.stderr)

    def test_a_held_captures_lock_skips_captures_not_words(self):
        import fcntl
        root, s, fc = self.caps_setup("/srv/greybeard-store/greybeard-ale/gangleri/captures")
        fw = os.path.join(self.repo, "local", "fallback", "words")
        os.makedirs(fw, exist_ok=True)
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        with open(os.path.join(fw, "words-%s.jsonl" % day), "w") as f:
            f.write('{"unix":1,"w":"fb"}\n')
        lock = open(os.path.join(self.repo, "local", "fallback", ".catchup-captures.lock"), "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        t0 = time.monotonic()
        r = self.run_launcher(GALE_STORE=root, **s)
        took = time.monotonic() - t0
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        self.assertLess(took, 40)
        self.assertIn("catch-up: %s captures skipped" % SVC, r.stderr)
        self.assertEqual(os.listdir(fc), ["c_7000.0kHz.json"])
        self.assertEqual(os.listdir(fw), [])   # the words, under their own lock, went in

    def test_engine_on_the_fallback_restarted_not_moved_under_it(self):
        root, s, fc = self.caps_setup("local/fallback/captures")
        r = self.run_launcher(GALE_STORE=root, **s)
        self.assertEqual(os.listdir(fc), ["c_7000.0kHz.json"])
        self.assertIn("restarting it onto the store", r.stderr)
        with open(os.path.join(self.base, "systemctl.calls")) as f:
            self.assertIn("try-restart ale-engine.service", f.read())

    # --- daylog.py's fallback, through the launcher --------------------------------------

    def test_words_fall_back_when_their_store_file_fails(self):
        # The store passes its checks, but the day file takes no writes (/dev/full) or
        # no fsync (/dev/null): the words land in local/words, the store keeps the log.
        for target in ("/dev/full", "/dev/null"):
            with self.subTest(day_file=target):
                self.setUp()
                root, s = self.store_root()
                os.makedirs(s["GALE_WORDS"])
                now = datetime.datetime.now(datetime.timezone.utc)
                for d in (now, now + datetime.timedelta(days=1)):
                    os.symlink(target, os.path.join(s["GALE_WORDS"], "words-%s.jsonl" % d.strftime("%Y%m%d")))
                r = self.run_launcher(GALE_STORE=root, **s)
                self.assertNotIn("STORE NOT MOUNTED", r.stderr)
                self.log_in(s["GALE_SCAN_LOG"])
                self.words_in(os.path.join(self.repo, "local", "fallback", "words"))
                said = [l for l in r.stderr.splitlines() if l.startswith("[daylog]")]
                self.assertEqual(len(said), 1, r.stderr)
                self.assertIn("local/fallback/words/words", said[0])

    # --- the store fails while the scan runs ------------------------------------------

    def wait_for(self, cond, secs, what):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.1)
        self.fail("timed out waiting for " + what)

    def start_launcher(self, env):
        err = open(os.path.join(self.base, "run1.err"), "w+")
        self.addCleanup(err.close)
        p = subprocess.Popen(["bash", os.path.join(self.repo, "scripts", "ale_scan_gangleri.sh")],
                             env=env, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)

        def stop():
            try:
                os.killpg(p.pid, 9)     # the launcher, or what it left behind
            except ProcessLookupError:
                pass
            p.wait()
        self.addCleanup(stop)
        return p, err

    def first_word_on(self, s):
        def ok():
            got = glob.glob(os.path.join(s["GALE_WORDS"], "words-[0-9]*.jsonl"))
            if not got:
                return False
            with open(got[0]) as f:
                return f.read() == WORD + "\n"
        self.wait_for(ok, 30, "the first word on the store")

    def wait_exit(self, p, err, secs=30):
        try:
            rc = p.wait(timeout=secs)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            p.wait()
            err.seek(0)
            self.fail("the launcher ran on after the store failed:\n" + err.read())
        err.seek(0)
        return rc, err.read()

    def local_log(self):
        try:
            with open(os.path.join(self.repo, "local", "ale-scan.log")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def mid_run_env(self, root, s, **more):
        return self.launcher_env(GALE_STORE=root, GALE_STORE_WATCH_SECS="1", GALE_STORE_PROBE_SECS="2",
                                 **s, **more)

    def store_fails_mid_run(self, break_store, why):
        root, s = self.store_root()
        flag = os.path.join(self.base, "store-ro")
        self.stub_findmnt(flag)
        p, err = self.start_launcher(self.mid_run_env(root, s, FAKE_SCAN_HOLD="1"))
        self.first_word_on(s)
        time.sleep(1.5)                      # a watch round passes on a good store
        self.assertIsNone(p.poll())
        break_store(s, flag)
        rc, stderr = self.wait_exit(p, err)
        self.assertEqual(rc, 75, stderr)
        failed = [l for l in stderr.splitlines() if "STORE FAILED" in l]
        self.assertEqual(len(failed), 1, stderr)
        self.assertIn(why, failed[0])
        log = self.local_log()
        self.assertEqual(log.count("STORE FAILED"), 1)
        # the launcher's own last line moved to local/ with the log
        self.assertIn("stopped; sdrplay.service", log)
        # ale-scan ended through TERM and finished its visit: its last word is kept
        with open(s["GALE_SCAN_LOG"]) as f:
            self.assertIn("ale-scan: fake ended by TERM", f.read())
        got = glob.glob(os.path.join(s["GALE_WORDS"], "words-[0-9]*.jsonl"))
        with open(got[0]) as f:
            self.assertEqual(f.read(), WORD + "\n" + LATE_WORD + "\n")
        # The failure is kept for the next starts.
        with open(os.path.join(self.base, "run", "ale-scan.store-failed")) as f:
            self.assertIn(why, f.read())
        # The restart (systemd, Restart=on-failure) goes to local/ without probing the
        # store again, even once the store looks good.
        if os.path.exists(flag):
            os.unlink(flag)
        for d in self.target_dirs(s):
            os.chmod(d, 0o755)
        calls = self.mountpoint_calls()
        t0 = time.monotonic()
        r = self.run_launcher(GALE_STORE=root, GALE_STORE_WATCH_SECS="1", GALE_STORE_PROBE_SECS="2", **s)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertNotIn("STORE FAILED", r.stderr)
        line = [l for l in r.stderr.splitlines() if "STORE NOT MOUNTED" in l]
        self.assertEqual(len(line), 1, r.stderr)
        self.assertIn(why, line[0])
        self.assertIn("not probed again until 60 min", line[0])
        self.assertEqual(self.mountpoint_calls(), calls)
        self.words_in(os.path.join(self.repo, "local", "fallback", "words"))

    def test_store_goes_read_only_mid_run(self):
        self.store_fails_mid_run(lambda s, flag: open(flag, "w").close(), "read-only")

    def test_store_stops_taking_writes_mid_run(self):
        if os.geteuid() == 0:
            self.skipTest("root writes into a read-only directory")

        def deny(s, flag):
            for d in self.target_dirs(s):
                os.chmod(d, 0o555)
                self.addCleanup(os.chmod, d, 0o755)
        self.store_fails_mid_run(deny, "not writable")

    def test_log_off_store_stays_put_after_store_failed(self):
        root, s = self.store_root()
        flag = os.path.join(self.base, "store-ro")
        self.stub_findmnt(flag)
        s["GALE_SCAN_LOG"] = os.path.join(self.base, "elsewhere", "ale-scan.log")
        p, err = self.start_launcher(self.mid_run_env(root, s, FAKE_SCAN_HOLD="1"))
        self.first_word_on(s)
        open(flag, "w").close()
        rc, stderr = self.wait_exit(p, err)
        self.assertEqual(rc, 75, stderr)
        with open(s["GALE_SCAN_LOG"]) as f:
            self.assertIn("stopped; sdrplay.service", f.read())
        self.assertNotIn("stopped; sdrplay.service", self.local_log())

    def test_marker_old_store_probed_again(self):
        root, s = self.store_root()
        marker = os.path.join(self.base, "run", "ale-scan.store-failed")
        with open(marker, "w") as f:
            f.write("%d is mounted read-only\n" % (time.time() - 3700))
        self.assert_on_store(self.run_launcher(GALE_STORE=root, **s), s)
        self.assertFalse(os.path.exists(marker))

    def test_marker_fresh_store_not_probed(self):
        root, s = self.store_root()
        marker = os.path.join(self.base, "run", "ale-scan.store-failed")
        with open(marker, "w") as f:
            f.write("%d is mounted read-only\n" % (time.time() - 600))
        r = self.run_launcher(GALE_STORE=root, **s)
        line = self.assert_fell_back(r, "failed 10 min ago (is mounted read-only)")
        self.assertIn("not probed again", line)
        self.assertEqual(self.mountpoint_calls(), 0)
        self.assertEqual(os.listdir(root), [])

    def test_store_failed_run_that_will_not_end_is_killed(self):
        # ale-scan ignores TERM and a child of it holds the word pipe open: after
        # GALE_STORE_GRACE_SECS ale-scan and daylog.py get KILL, and the launcher still
        # exits 75 through its own exit path (sdrplay stopped).
        root, s = self.store_root()
        flag = os.path.join(self.base, "store-ro")
        self.stub_findmnt(flag)
        p, err = self.start_launcher(self.mid_run_env(root, s, GALE_STORE_GRACE_SECS="2", FAKE_SCAN_HOLD="stuck"))
        self.wait_for(lambda: glob.glob(os.path.join(s["GALE_WORDS"], "words-[0-9]*.jsonl")), 30,
                      "the first word on the store")
        open(flag, "w").close()
        rc, stderr = self.wait_exit(p, err)
        self.assertEqual(rc, 75, stderr)
        self.assertIn("STORE FAILED", stderr)
        self.assertIn("KILL to ale-scan and daylog.py", stderr)
        self.assertIn("stopped; sdrplay.service", stderr)
        self.assertNotIn("KILL to the launcher", stderr)

    def test_launcher_that_will_not_end_is_killed_after_sdrplay_stops(self):
        # The launcher itself does not run its exit path (stopped with SIGSTOP): the
        # watch stops sdrplay.service and writes the "stopped" line, then kills it.
        root, s = self.store_root()
        flag = os.path.join(self.base, "store-ro")
        self.stub_findmnt(flag)
        p, err = self.start_launcher(self.mid_run_env(root, s, GALE_STORE_GRACE_SECS="2", FAKE_SCAN_HOLD="1"))
        self.first_word_on(s)
        os.kill(p.pid, signal.SIGSTOP)
        open(flag, "w").close()
        rc, stderr = self.wait_exit(p, err)
        self.assertEqual(rc, -signal.SIGKILL, stderr)
        self.assertIn("KILL to the launcher", stderr)
        log = self.local_log()
        self.assertIn("stopped; sdrplay.service", log)
        self.assertLess(log.index("stopped; sdrplay.service"), log.index("KILL to the launcher") + 1)
        with open(os.path.join(self.base, "systemctl.calls")) as f:
            self.assertIn("stop sdrplay.service", f.read())

    def test_watch_leaves_an_ended_launcher_alone(self):
        # The launcher is killed from outside during the grace period: the watch must
        # not go on to KILL anything or touch sdrplay.service.
        root, s = self.store_root()
        flag = os.path.join(self.base, "store-ro")
        self.stub_findmnt(flag)
        p, err = self.start_launcher(self.mid_run_env(root, s, GALE_STORE_GRACE_SECS="2", FAKE_SCAN_HOLD="stuck"))
        self.wait_for(lambda: glob.glob(os.path.join(s["GALE_WORDS"], "words-[0-9]*.jsonl")), 30,
                      "the first word on the store")
        calls = os.path.join(self.base, "systemctl.calls")
        open(flag, "w").close()
        self.wait_for(lambda: "STORE FAILED" in self.local_log(), 30, "STORE FAILED")
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        with open(calls) as f:
            before = f.read()
        time.sleep(4)                        # past the grace period
        self.assertNotIn("did not end", self.local_log())
        with open(calls) as f:
            self.assertEqual(f.read(), before)


FAKE_ENGINE = """#!/bin/sh
echo "ale-engine: fake args: $*" >> "$(dirname "$0")/../engine.args"
exit 0
"""


class StationEngine(unittest.TestCase):
    """scripts/ale_engine_station.sh: the station engine's captures under the store rules."""

    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.base = tempfile.mkdtemp(prefix="ale_engine_station.", dir=TMP)
        self.repo = os.path.join(self.base, "repo")
        for d in ("scripts", "tools", "build"):
            os.makedirs(os.path.join(self.repo, d))
        for d in ("bin", "run", "gbin"):
            os.makedirs(os.path.join(self.base, d))
        for n in ("ale_engine_station.sh", "lib_store.sh"):
            shutil.copy(os.path.join(EXAMPLE, "scripts", n), os.path.join(self.repo, "scripts"))
        shutil.copy(os.path.join(REPO, "tools", "store_catchup.py"), os.path.join(self.repo, "tools"))
        write_exec(os.path.join(self.repo, "build", "ale-engine"), FAKE_ENGINE)
        self.root = os.path.join(self.base, "srv-store")
        os.makedirs(self.root)
        self.caps = os.path.join(self.root, "greybeard-ale", "gangleri", "captures")

    def mounted(self, rc):
        write_exec(os.path.join(self.base, "bin", "mountpoint"), "#!/bin/sh\nexit %d\n" % rc)

    def run_it(self, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith("GALE_")}
        caps = env.pop("GALE_CAPTURES", self.caps)
        e.update(PATH=os.path.join(self.base, "bin") + os.pathsep + e.get("PATH", "/usr/bin:/bin"), HOME=self.base,
                 XDG_RUNTIME_DIR=os.path.join(self.base, "run"), GALE_STORE=self.root,
                 GALE_BIN=os.path.join(self.base, "gbin"), **tables_in(self.base, self.repo, captures=caps))
        e.update(env)
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_engine_station.sh")], env=e,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.repo, "engine.args")) as f:
            return r, f.read()

    def test_on_the_store_with_catch_up(self):
        self.mounted(0)
        fb = os.path.join(self.repo, "local", "fallback", "captures")
        os.makedirs(fb)
        with open(os.path.join(fb, "c.json"), "w") as f:
            f.write("{}")
        r, args = self.run_it()
        self.assertIn("--captures %s " % self.caps, args)
        self.assertIn("--tag station", args)
        self.assertIn("--listen 127.0.0.1:7373", args)
        self.assertIn("--status local/engine_status.json", args)
        self.assertIn("--captures-fallback local/fallback/captures", args)
        self.assertTrue(os.path.exists(os.path.join(self.caps, "c.json")))
        self.assertEqual(os.listdir(fb), [])
        self.assertEqual(sum("catch-up:" in l for l in r.stderr.splitlines()), 1, r.stderr)

    def test_store_not_mounted(self):
        self.mounted(1)
        r, args = self.run_it()
        self.assertIn("--captures local/fallback/captures ", args)
        self.assertIn("STORE NOT MOUNTED", r.stderr)
        self.assertEqual(os.listdir(self.root), [])

    def test_fresh_marker_keeps_it_off_the_store(self):
        self.mounted(0)
        with open(os.path.join(self.base, "run", "ale-scan.store-failed"), "w") as f:
            f.write("%d is mounted read-only\n" % int(time.time()))
        r, args = self.run_it()
        self.assertIn("--captures local/fallback/captures ", args)
        self.assertIn("failed 0 min ago", r.stderr)

    def test_catch_up_waits_for_the_other_one(self):
        # Boot: the launcher's catch-up and this one never run at once (local/.catchup.lock).
        import fcntl
        self.mounted(0)
        fb = os.path.join(self.repo, "local", "fallback", "captures")
        os.makedirs(fb)
        with open(os.path.join(fb, "c.json"), "w") as f:
            f.write("{}")
        lock = open(os.path.join(self.repo, "local", "fallback", ".catchup-captures.lock"), "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        t0 = time.monotonic()
        r, _ = self.run_it()
        self.assertLess(time.monotonic() - t0, 30)     # a short wait for the lock, not the 600 s
        self.assertIn("captures skipped", r.stderr)
        self.assertEqual(os.listdir(fb), ["c.json"])   # the other catch-up holds the lock: not touched
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        self.run_it()
        self.assertEqual(os.listdir(fb), [])

    def test_store_without_hard_links_is_not_used(self):
        self.mounted(0)
        write_exec(os.path.join(self.base, "bin", "ln"), "#!/bin/sh\nexit 1\n")
        r, args = self.run_it()
        self.assertIn("--captures local/fallback/captures ", args)
        self.assertIn("STORE NOT MOUNTED", r.stderr)

    def test_hook_only_with_the_modem_programs(self):
        self.mounted(0)
        _, args = self.run_it()
        self.assertNotIn("--on-capture", args)
        for n in ("m110a_rx", "m110d_rx"):
            write_exec(os.path.join(self.base, "gbin", n), "#!/bin/sh\n")
        _, args = self.run_it()
        self.assertNotIn("--on-capture", args)   # the checkout has no tools/modem_verdict.py
        with open(os.path.join(self.repo, "tools", "modem_verdict.py"), "w") as f:
            f.write("")
        write_exec(os.path.join(self.base, "gbin", "modem_verdict.py"), "#!/bin/sh\n")  # a stale copy in bin/
        _, args = self.run_it()
        # The checkout's own copy, beside content_check and the rest it imports (issue #25).
        self.assertIn("--on-capture nice -n 10 /usr/bin/python3 -I %s/tools/modem_verdict.py" % self.repo, args)
        self.assertNotIn("gbin/modem_verdict.py", args)
        self.assertIn("--offload-after 600", args)
        # A 3600 s net recording's verdict fits the hook's limit (issue #26).
        self.assertIn("--on-capture-timeout 2800", args)
        r, args = self.run_it(GALE_HOOK_TIMEOUT="3000")
        self.assertIn("--on-capture-timeout 3000", args)
        self.assertIn("110A verdicts are UNVERIFIED here", r.stderr)
        for n in ("modem_tx_wav", "reencode_check.py"):
            write_exec(os.path.join(self.base, "gbin", n), "#!/bin/sh\n")
        r, _ = self.run_it()
        self.assertNotIn("UNVERIFIED", r.stderr)


# The stub lqa_db.py: logs its arguments; a --merge-from goes to the real one.
FAKE_LQA = """import os, subprocess, sys
if "--merge-from" in sys.argv:
    sys.exit(subprocess.run([sys.executable, "-I", os.environ["REAL_LQA"], *sys.argv[1:]]).returncode)
open(os.path.join(os.path.dirname(__file__), "..", "lqa.args"), "a").write(" ".join(sys.argv[1:]) + "\\n")
"""
FAKE_HEALTH = """import os, sys
open(os.path.join(os.path.dirname(__file__), "..", "health.args"), "a").write(" ".join(sys.argv[1:]) + "\\n")
"""


class StationRecords(unittest.TestCase):
    """scripts/ale_records_station.sh: the LQA database and the health check on Gangleri."""

    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.base = tempfile.mkdtemp(prefix="ale_records_station.", dir=TMP)
        self.repo = os.path.join(self.base, "repo")
        for d in ("scripts", "tools"):
            os.makedirs(os.path.join(self.repo, d))
        for d in ("bin", "run"):
            os.makedirs(os.path.join(self.base, d))
        for n in ("ale_records_station.sh", "lib_store.sh"):
            shutil.copy(os.path.join(EXAMPLE, "scripts", n), os.path.join(self.repo, "scripts"))
        with open(os.path.join(self.repo, "tools", "lqa_db.py"), "w") as f:
            f.write(FAKE_LQA)
        with open(os.path.join(self.repo, "tools", "ale_health.py"), "w") as f:
            f.write(FAKE_HEALTH)
        self.root = os.path.join(self.base, "srv-store")
        self.g = os.path.join(self.root, "greybeard-ale", "gangleri")
        os.makedirs(self.root)

    def mounted(self, rc):
        write_exec(os.path.join(self.base, "bin", "mountpoint"), "#!/bin/sh\nexit %d\n" % rc)

    def run_it(self, what):
        e = {k: v for k, v in os.environ.items() if not k.startswith("GALE_")}
        e.update(PATH=os.path.join(self.base, "bin") + os.pathsep + e.get("PATH", "/usr/bin:/bin"), HOME=self.base,
                 XDG_RUNTIME_DIR=os.path.join(self.base, "run"), GALE_STORE=self.root,
                 GALE_LQA=os.path.join(self.g, "lqa"),
                 GALE_HEALTH=os.path.join(self.g, "health"), REAL_LQA=os.path.join(REPO, "tools", "lqa_db.py"),
                 **tables_in(self.base, self.repo, word_log=os.path.join(self.g, "words")))
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_records_station.sh"), what], env=e,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.repo, what + ".args")) as f:
            return r, f.read()

    def test_lqa_on_the_store(self):
        self.mounted(0)
        _, args = self.run_it("lqa")
        self.assertIn("--db %s/lqa/lqa.sqlite --words-prefix %s/words/words --follow" % (self.g, self.g), args)

    def test_lqa_falls_back(self):
        self.mounted(1)
        r, args = self.run_it("lqa")
        self.assertIn("--db local/fallback/lqa/lqa.sqlite --words-prefix local/fallback/words/words", args)
        self.assertIn("STORE NOT MOUNTED", r.stderr)
        self.assertEqual(os.listdir(self.root), [])

    def test_lqa_fallback_rows_merged_in(self):
        self.mounted(0)
        fb = os.path.join(self.repo, "local", "fallback", "lqa")
        os.makedirs(fb)
        words = os.path.join(self.base, "w.jsonl")
        with open(words, "w") as f:
            f.write(json.dumps({"unix": 1795564810.0, "khz": 7000.0, "word": "AAAAAA", "type": "TO", "chars": "ABC",
                                "fec": 0, "votes": 3, "sinad": 10.0}) + "\n")
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "lqa_db.py"), "--db",
                        os.path.join(fb, "lqa.sqlite"), "--words", words], check=True)
        r, _ = self.run_it("lqa")
        self.assertIn("catch-up: %s LQA rows" % SVC, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(fb, "lqa.sqlite")))
        import sqlite3
        db = sqlite3.connect(os.path.join(self.g, "lqa", "lqa.sqlite"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM words").fetchone()[0], 1)

    def test_health_on_the_store_and_back(self):
        self.mounted(1)
        _, args = self.run_it("health")
        self.assertIn("--dir local --out local/fallback/health", args)
        fb = os.path.join(self.repo, "local", "fallback", "health")
        with open(os.path.join(fb, "health.log"), "w") as f:
            f.write("2026-11-26T00:00:00Z WARN; x\n")
        self.mounted(0)
        _, args = self.run_it("health")
        self.assertIn("--dir local --out %s/health" % self.g, args)
        with open(os.path.join(self.g, "health", "health.log")) as f:
            self.assertIn("WARN; x", f.read())
        self.assertFalse(os.path.exists(os.path.join(fb, "health.log")))


class PeriodicCatchUp(unittest.TestCase):
    """scripts/ale_catchup_station.sh: the fallback into the store while everything runs."""

    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.base = tempfile.mkdtemp(prefix="ale_catchup_station.", dir=TMP)
        self.repo = os.path.join(self.base, "repo")
        for d in ("scripts", "tools"):
            os.makedirs(os.path.join(self.repo, d))
        for d in ("bin", "run"):
            os.makedirs(os.path.join(self.base, d))
        for n in ("ale_catchup_station.sh", "lib_store.sh"):
            shutil.copy(os.path.join(EXAMPLE, "scripts", n), os.path.join(self.repo, "scripts"))
        shutil.copy(os.path.join(REPO, "tools", "store_catchup.py"), os.path.join(self.repo, "tools"))
        self.root = os.path.join(self.base, "srv-store")
        self.g = os.path.join(self.root, "greybeard-ale", "gangleri")
        os.makedirs(os.path.join(self.g, "words"))
        write_exec(os.path.join(self.base, "bin", "mountpoint"), "#!/bin/sh\nexit 0\n")
        self.fw = os.path.join(self.repo, "local", "fallback", "words")
        self.fc = os.path.join(self.repo, "local", "fallback", "captures")
        os.makedirs(self.fw)
        os.makedirs(self.fc)

    def run_it(self):
        e = {k: v for k, v in os.environ.items() if not k.startswith("GALE_")}
        e.update(PATH=os.path.join(self.base, "bin") + os.pathsep + e.get("PATH", "/usr/bin:/bin"), HOME=self.base,
                 XDG_RUNTIME_DIR=os.path.join(self.base, "run"), GALE_STORE=self.root,
                 **tables_in(self.base, self.repo, word_log=os.path.join(self.g, "words"),
                             captures=os.path.join(self.g, "captures")))
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_catchup_station.sh")], env=e,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_moves_what_is_not_open_and_appends_to_the_live_day(self):
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        live = os.path.join(self.g, "words", "words-%s.jsonl" % day)
        with open(live, "w") as f:
            f.write('{"unix":2,"w":"store"}\n')
        ino = os.stat(live).st_ino
        with open(os.path.join(self.fw, "words-%s.jsonl" % day), "w") as f:
            f.write('{"unix":1,"w":"fb"}\n')
        for n in ("a.json", "b.wav", "b.json"):   # b: a finished capture, still held open
            with open(os.path.join(self.fc, n), "w") as f:
                f.write(n)
        old = time.time() - 120   # settled: written two minutes ago
        for n in os.listdir(self.fc):
            os.utime(os.path.join(self.fc, n), (old, old))
        held = open(os.path.join(self.fc, "b.wav"), "a")   # still being written
        r = self.run_it()
        held.close()
        self.assertEqual(os.stat(live).st_ino, ino)          # the live day file is never replaced
        with open(live) as f:
            self.assertEqual(f.read().splitlines(), ['{"unix":2,"w":"store"}', '{"unix":1,"w":"fb"}'])
        self.assertEqual(os.listdir(self.fw), [])
        self.assertEqual(sorted(os.listdir(self.fc)), ["b.json", "b.wav"])   # open: the next pass, whole
        self.assertTrue(os.path.exists(os.path.join(self.g, "captures", "a.json")))
        self.run_it()
        self.assertEqual(os.listdir(self.fc), [])

    def test_a_held_lock_skips_that_set(self):
        import fcntl
        with open(os.path.join(self.fc, "a.json"), "w") as f:
            f.write("{}")
        lock = open(os.path.join(self.repo, "local", "fallback", ".catchup-captures.lock"), "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        t0 = time.monotonic()
        r = self.run_it()
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        self.assertLess(time.monotonic() - t0, 30)
        self.assertIn("captures skipped", r.stderr)
        self.assertEqual(os.listdir(self.fc), ["a.json"])


class Unit(unittest.TestCase):
    def render(self, *opts):
        os.makedirs(TMP, exist_ok=True)
        out = tempfile.mkdtemp(prefix="install_scan_unit.", dir=TMP)
        r = subprocess.run(["bash", INSTALL, *opts, "--render", out],
                           capture_output=True, text=True, timeout=30)
        unit = None
        if r.returncode == 0:
            with open(os.path.join(out, "ale-scan.service")) as f:
                unit = f.read()
        return r, unit

    def test_no_options_no_environment(self):
        r, unit = self.render()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Environment=", unit)
        self.assertNotIn("GALE_", unit)
        self.assertIn("ExecStart=%h/greybeard-ale/scripts/ale_scan_gangleri.sh\n", unit)

    def test_no_scanner_is_in_the_health_unit_only(self):
        os.makedirs(TMP, exist_ok=True)
        out = tempfile.mkdtemp(prefix="install_scan_unit.", dir=TMP)
        r = subprocess.run(["bash", INSTALL, "--no-scanner", "--render", out], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(out, "ale-health.service")) as f:
            self.assertIn('Environment="GALE_NO_SCANNER=1"\n', f.read())
        for n in ("ale-scan.service", "ale-engine.service", "ale-lqa.service", "ale-catchup.service"):
            with open(os.path.join(out, n)) as f:
                self.assertNotIn("GALE_NO_SCANNER", f.read(), n)

    def test_health_unit_logs_to_the_journal_and_a_warn_is_a_success(self):
        # A warn exits ale_health.WARN_EXIT (3): the unit lists it as a success, sends its output to
        # the journal, and a crash (exit 1) stays a failed unit.
        sys.path.insert(0, os.path.join(REPO, "tools"))
        import ale_health
        os.makedirs(TMP, exist_ok=True)
        out = tempfile.mkdtemp(prefix="install_scan_unit.", dir=TMP)
        r = subprocess.run(["bash", INSTALL, "--render", out], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(out, "ale-health.service")) as f:
            unit = f.read()
        self.assertIn("StandardOutput=journal\n", unit)
        self.assertNotIn("StandardOutput=null", unit)
        self.assertIn("SuccessExitStatus=%d\n" % ale_health.WARN_EXIT, unit)
        self.assertNotEqual(ale_health.WARN_EXIT, 1)

    def test_rx_events_are_on_in_the_engine_unit_only(self):
        # The verdict hook is the engine's child: its events come on with the engine's environment
        # (docs/rx-events.md). No other unit runs a hook.
        os.makedirs(TMP, exist_ok=True)
        out = tempfile.mkdtemp(prefix="install_scan_unit.", dir=TMP)
        r = subprocess.run(["bash", INSTALL, "--render", out], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(out, "ale-engine.service")) as f:
            engine = f.read()
        self.assertIn('Environment="GALE_RX_EVENTS=1"\n', engine)
        self.assertLess(engine.index("GALE_RX_EVENTS"), engine.index("ExecStart="))
        for n in ("ale-scan.service", "ale-lqa.service", "ale-health.service", "ale-catchup.service"):
            with open(os.path.join(out, n)) as f:
                self.assertNotIn("GALE_RX_EVENTS", f.read(), n)

    def test_store_options(self):
        r, unit = self.render("--terminal-dir", "/srv/greybeard-store/greybeard-ale/gangleri",
                              "--scan-log", "/srv/greybeard-store/greybeard-ale/gangleri/scan-log/ale-scan.log")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Environment="GALE_TERMINAL_DIR=/srv/greybeard-store/greybeard-ale/gangleri"\n', unit)
        self.assertIn('Environment="GALE_SCAN_LOG=/srv/greybeard-store/greybeard-ale/gangleri/scan-log/'
                      'ale-scan.log"\n', unit)
        self.assertLess(unit.index("Environment="), unit.index("ExecStart="))

    def test_trace_and_wwv_options(self):
        g = "/srv/greybeard-store/greybeard-ale/gangleri/"
        r, unit = self.render("--rsp2-trace", g + "rsp2-trace/rsp2_trace.log", "--wwv-dir", g + "wwv")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Environment="GALE_RSP2_TRACE=%srsp2-trace/rsp2_trace.log"\n' % g, unit)
        self.assertIn('Environment="GALE_WWV_DIR=%swwv"\n' % g, unit)
        self.assertNotIn("GALE_TERMINAL_DIR", unit)
        self.assertNotIn("GALE_SCAN_LOG", unit)
        self.assertLess(unit.rindex("Environment="), unit.index("ExecStart="))

    def test_lag_file_option(self):
        r, unit = self.render("--lag-file", "/run/user/1000/ale-scan.lag.json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Environment="GALE_SCAN_LAG_FILE=/run/user/1000/ale-scan.lag.json"\n', unit)
        self.assertLess(unit.index("Environment="), unit.index("ExecStart="))
        r, unit = self.render("--lag-file", "lag.json")
        self.assertEqual(r.returncode, 2)

    def test_full_store_layout(self):
        g = "/srv/greybeard-store/greybeard-ale/gangleri/"
        r, unit = self.render("--terminal-dir", g.rstrip("/"), "--scan-log", g + "scan-log/ale-scan.log",
                              "--rsp2-trace", g + "rsp2-trace/rsp2_trace.log", "--wwv-dir", g + "wwv")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = [l for l in unit.splitlines() if l.startswith("Environment=")]
        self.assertEqual(env, ['Environment="GALE_SCAN_LOG=%sscan-log/ale-scan.log"' % g,
                               'Environment="GALE_RSP2_TRACE=%srsp2-trace/rsp2_trace.log"' % g,
                               'Environment="GALE_WWV_DIR=%swwv"' % g,
                               'Environment="GALE_TERMINAL_DIR=%s"' % g.rstrip("/")])

    def test_home_relative(self):
        r, unit = self.render("--terminal-dir", "~/w")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Environment="GALE_TERMINAL_DIR=%h/w"\n', unit)
        self.assertNotIn("GALE_SCAN_LOG", unit)

    def test_three_units(self):
        os.makedirs(TMP, exist_ok=True)
        out = tempfile.mkdtemp(prefix="install_scan_unit.", dir=TMP)
        g = "/srv/greybeard-store/greybeard-ale/gangleri/"
        r = subprocess.run(["bash", INSTALL, "--terminal-dir", g.rstrip("/"), "--render", out],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(os.listdir(out)), ["ale-catchup.service", "ale-catchup.timer", "ale-engine-link.service",
                                                   "ale-engine.service", "ale-health.service", "ale-health.timer",
                                                   "ale-lqa.service", "ale-scan.service"])
        def read(n):
            with open(os.path.join(out, n)) as f:
                return f.read()
        eng, link, scan = read("ale-engine.service"), read("ale-engine-link.service"), read("ale-scan.service")
        self.assertIn("ExecStart=%h/greybeard-ale/scripts/ale_engine_station.sh\n", eng)
        self.assertIn('Environment="GALE_TERMINAL_DIR=%s"\n' % g.rstrip("/"), eng)
        self.assertIn("-L 127.0.0.1:7374:127.0.0.1:7373 ale-overflow", link)
        self.assertIn("Wants=ale-engine.service ale-engine-link.service\n", scan)
        self.assertIn('Environment="GALE_TERMINAL_DIR=%s"\n' % g.rstrip("/"), scan)

    def test_install_order_stop_scanner_restart_engine_start_scanner(self):
        # A stub ssh logs each remote command (and its stdin) in order; nothing is reached.
        os.makedirs(TMP, exist_ok=True)
        d = tempfile.mkdtemp(prefix="install_order.", dir=TMP)
        log = os.path.join(d, "ssh.log")
        os.makedirs(os.path.join(d, "bin"))
        write_exec(os.path.join(d, "bin", "ssh"),
                   '#!/bin/bash\nwhile [ "$1" = -o ]; do shift 2; done\nshift\n{ echo "CMD $*"; '
                   '[ -t 0 ] || cat; } >> "%s"\nexit 0\n' % log)
        env = dict(os.environ, PATH=os.path.join(d, "bin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
        r = subprocess.run(["bash", INSTALL, "--host", "fake"], env=env, capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(log) as f:
            text = f.read()
        stop = text.index("systemctl --user stop ale-scan")
        restart = text.index("systemctl --user restart ale-engine &&")
        start = text.index("enable -q --now ale-scan")
        self.assertLess(stop, restart)
        self.assertLess(restart, start)

    def test_no_overflow(self):
        # --no-overflow: the scanner unit sets GALE_OVERFLOW= and no longer wants the link, and
        # the install disables and stops ale-engine-link instead of enabling and starting it.
        r, unit = self.render("--no-overflow")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('\nEnvironment="GALE_OVERFLOW="\n', unit)
        self.assertIn("\nWants=ale-engine.service\n", unit)
        self.assertIn("\nAfter=network-online.target ale-engine.service\n", unit)
        self.assertNotIn("ale-engine-link", unit)
        _, plain = self.render()
        self.assertNotIn("GALE_OVERFLOW", plain)
        self.assertIn("Wants=ale-engine.service ale-engine-link.service\n", plain)
        d = tempfile.mkdtemp(prefix="install_no_overflow.", dir=TMP)
        log = os.path.join(d, "ssh.log")
        os.makedirs(os.path.join(d, "bin"))
        write_exec(os.path.join(d, "bin", "ssh"),
                   '#!/bin/bash\nwhile [ "$1" = -o ]; do shift 2; done\nshift\n{ echo "CMD $*"; '
                   '[ -t 0 ] || cat; } >> "%s"\nexit 0\n' % log)
        env = dict(os.environ, PATH=os.path.join(d, "bin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
        r = subprocess.run(["bash", INSTALL, "--no-overflow", "--host", "fake"], env=env,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(log) as f:
            text = f.read()
        self.assertIn("systemctl --user disable -q --now ale-engine-link.service", text)
        self.assertNotIn("enable -q $u", text)              # the link is never enabled
        self.assertNotIn("restart $u", text)                # nor started
        self.assertLess(text.index("disable -q --now ale-engine-link"), text.index("enable -q --now ale-scan"))

    def test_refused(self):
        for opt, val in (("--terminal-dir", "local/t"), ("--scan-log", "/a%b/log"), ("--terminal-dir", '/a"b'),
                         ("--words", "/w"), ("--captures", "/c"), ("--spool", "/s"),
                         ("--rsp2-trace", "local/rsp2_trace.log"), ("--wwv-dir", "local/wwv"),
                         ("--wwv-dir", "/a\\b")):
            r, _ = self.render(opt, val)
            self.assertEqual(r.returncode, 2, (opt, val, r.stderr))


if __name__ == "__main__":
    unittest.main()
