#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/fresh_station.py: the decisions --fresh makes on saga before it changes anything.

  python3 -I tests/test_fresh_station.py

Offline: no station, no ssh.
"""
import base64
import contextlib
import grp
import hashlib
import io
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import CONFIG, example_tree, isolate_station_files  # noqa: E402
EXAMPLE = example_tree()

import deploy_station as ds  # noqa: E402
import fresh_station as fs  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
import station_values  # noqa: E402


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

class Guard(unittest.TestCase):
    def test_scan_waits_for_first_controller_poll(self):
        sx = mock.Mock()
        sx.show.return_value = {"ActiveState": "active"}
        sx.clock.return_value = 0
        station = fs.Station(dict(utc="", files={}, wwv=sys.executable), ds, sx, io.StringIO())
        station.scanner_unit = lambda: ({"unit": "ale-scan.service", "scope": "user"}, None)
        station.wait_unit = mock.Mock()
        ready = ("scan", "plan", ["svc"], "2099-01-01T00:00:00Z")
        station.scan_read = mock.Mock(side_effect=[(None, "", [], None), ready, ready])
        with mock.patch.object(fs, "restart_unit") as restart:
            station.ensure_scanning(False)
            restart.assert_not_called()


    def test_a_running_round_trip_refuses(self):
        # `systemctl is-active` prints one state per unit, in ROUNDTRIP_UNITS' order
        self.assertEqual(fs.roundtrip_busy("active\ninactive\n"), ["gale-roundtrip.service"])
        self.assertEqual(fs.roundtrip_busy("inactive\nactivating\n"), ["gale-roundtrip-preflight.service"])
        self.assertEqual(fs.roundtrip_busy("failed\ninactive\n"), [])       # Alex's T3 that ended failed
        self.assertEqual(fs.roundtrip_busy("inactive\ninactive\n"), [])     # a station without the units


def git(path, *args):
    return subprocess.run(["git", "-C", path, "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def put(path, how, text):
    with open(path, how) as fh:
        fh.write(text)


class GitPair(unittest.TestCase):
    """Saga and a station checkout, two git checkouts here; the station gets commits only from saga's bundle."""

    A_FILES = {}  # more tracked files, path: text, in A (and so in B), for a subclass
    B_FILES = {}  # more tracked files, path: text, new or changed in B

    def put_tracked(self, files):
        for rel, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(self.saga, rel)), exist_ok=True)
            put(os.path.join(self.saga, rel), "w", text)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fresh-commit.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        isolate_station_files(self, self.tmp)
        self.saga = os.path.join(self.tmp, "saga")
        os.makedirs(os.path.join(self.saga, "tools"))
        os.makedirs(os.path.join(self.saga, "deploy", "stations"))
        git(self.tmp, "init", "-q", "-b", "main", self.saga)
        for f in fs.SENT_FILES:
            os.makedirs(os.path.dirname(os.path.join(self.saga, f)), exist_ok=True)
            put(os.path.join(self.saga, f), "w", "# tool\n")
        put(os.path.join(self.saga, "deploy", "stations", "fake.map"), "w", "# map\n")
        put(os.path.join(self.saga, "tools", "gale_rx.py"), "w", "# controller, A\n")  # changes in B
        self.put_tracked(self.A_FILES)
        git(self.saga, "add", "-A")
        git(self.saga, "commit", "-q", "-m", "A")
        self.a = git(self.saga, "rev-parse", "HEAD")
        # the station's checkout, cloned at A; afterwards it never reaches saga
        self.st = os.path.join(self.tmp, "station", "greybeard-ale")
        git(self.tmp, "clone", "-q", self.saga, self.st)
        git(self.st, "remote", "remove", "origin")
        # B, on saga only: the two files #62 mapped
        os.makedirs(os.path.join(self.saga, "deploy", "units"))
        put(os.path.join(self.saga, "deploy", "units", "gale-roundtrip-start.path"), "w", "[Path]\n")
        put(os.path.join(self.saga, ds.CONFIG), "w", json.dumps(CONFIG))
        put(os.path.join(self.saga, "deploy", "units", "gale-roundtrip.tmpfiles"), "w",
            "d /run/x 0770 {{gangleri_user}} {{gangleri_user}} -\n")
        # and tracked files that run from the checkout, changed and new (2026-11-30: the dry run compared the
        # old working tree's tools/gale_rx.py with B's and refused it, "the checkout's file differs from HEAD")
        put(os.path.join(self.saga, "tools", "gale_rx.py"), "w", "# controller, B\n")
        put(os.path.join(self.saga, "tools", "new_in_b.py"), "w", "# new in B\n")
        self.put_tracked(self.B_FILES)
        git(self.saga, "add", "-A")
        git(self.saga, "commit", "-q", "-m", "B")
        self.b = git(self.saga, "rev-parse", "HEAD")

    def commit(self):
        sha, bundle, _ = fs.deploy_commit(self.saga, self.a, "deploy/stations/fake.map")
        return {"repo": fs.DEPLOY_REPO, "sha": sha, "from": self.a, "bundle": base64.b64encode(bundle).decode()}


class DeployCommit(GitPair):
    """--fresh deploys saga's HEAD to a station whose checkout is behind it (2026-11-30: Gangleri at an older main
    refused gale-roundtrip-start.path and gale-roundtrip.conf, "not tracked at greybeard-ale HEAD", because
    the deploy read the station's checkout, which nothing had moved). A fake host: saga and the station are two
    git checkouts here; the station gets new commits only from saga's bundle, as Gangleri does (#32)."""

    def fake_station(self, commit):
        """What Station.deploy needs, on the fake host: the map copying the two new files into run/."""
        me, group = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name
        run = os.path.join(self.tmp, "run")
        text = (f"station fake\nrepo greybeard-ale {self.st}\n"
                f"copy {run}/gale-roundtrip-start.path greybeard-ale:deploy/units/gale-roundtrip-start.path {me}:{group} 0644\n"
                f"copy {run}/gale-roundtrip.conf greybeard-ale:deploy/units/gale-roundtrip.tmpfiles {me}:{group} 0644\n"
                "run greybeard-ale:tools/gale_rx.py\nrun greybeard-ale:tools/new_in_b.py\n")
        said = []
        st = types.SimpleNamespace(ds=ds, m=ds.parse_map(text, self.tmp, "fake.map"), say=said.append,
                                   p={"map_text": text, "map_name": "fake.map", "commit": commit},
                                   manifest=os.path.join(self.tmp, "manifest.json"))
        return st, said

    def test_the_old_checkout_refuses_the_new_files(self):
        st, said = self.fake_station(None)
        self.assertNotEqual(fs.Station.deploy(st, dry=True), 0)
        self.assertIn("not tracked at greybeard-ale HEAD", "\n".join(said))

    def test_the_deploy_checks_the_commit_being_deployed_and_the_checkout_moves_to_it(self):
        c = self.commit()
        self.assertEqual(c["sha"], self.b)
        fs.take_commit(self.st, c, "fresh-test.bundle")
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.a)  # checked, not moved
        self.assertEqual(git(self.st, "status", "--porcelain"), "")
        self.assertFalse([f for f in os.listdir(git(self.st, "rev-parse", "--absolute-git-dir")) if f.endswith(".bundle")])
        st, said = self.fake_station(c)
        self.assertEqual(fs.Station.deploy(st, dry=True), 0, "\n".join(said))
        self.assertIn("WOULD COPY", "\n".join(said))
        self.assertNotIn("REFUSED", "\n".join(said))
        fs.move_checkout(self.st, c["sha"])
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.b)
        self.assertTrue(os.path.isfile(os.path.join(self.st, "deploy", "units", "gale-roundtrip-start.path")))
        st, said = self.fake_station(c)  # moved: the plain checkout is the commit
        self.assertEqual(fs.Station.deploy(st, dry=False), 0, "\n".join(said))
        self.assertEqual(ds.station_config(self.st), CONFIG)
        with open(os.path.join(self.tmp, "run", "gale-roundtrip.conf")) as f:
            self.assertEqual(f.read(), "d /run/x 0770 stationa stationa -\n")

    def test_pending_summary_blocks_fresh_and_pin_before_fetch(self):
        pending = os.path.join(self.st, "local/test-results/modes/pending")
        os.makedirs(pending)
        summary = os.path.join(pending, "run.json")
        put(summary, "w", '{"results":{"PASS":[["1200L","A>B"]]}}')
        for pinned in (False, True):
            with self.assertRaisesRegex(fs.Refused, "unpublished.*1200L A>B"):
                fs.take_commit(self.st, dict(self.commit(), pinned=pinned), "fresh-test.bundle")
            self.assertTrue(os.path.isfile(summary))
            self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.a)

    def test_a_station_already_at_the_commit_gets_no_bundle(self):
        self.assertEqual(fs.deploy_commit(self.saga, self.b, "deploy/stations/fake.map"), (self.b, None, False))

    def test_a_changed_map_or_tool_here_refuses(self):
        put(os.path.join(self.saga, "tools", "fresh_station.py"), "a", "# edit\n")
        with self.assertRaisesRegex(fs.Refused, "differ from HEAD here"):
            fs.deploy_commit(self.saga, self.a, "deploy/stations/fake.map")

    def test_a_station_checkout_not_behind_saga_refuses(self):
        put(os.path.join(self.st, "local.txt"), "w", "x\n")
        git(self.st, "add", "local.txt")
        git(self.st, "commit", "-q", "-m", "station only")
        with self.assertRaisesRegex(fs.Refused, "not behind"):
            fs.deploy_commit(self.saga, git(self.st, "rev-parse", "HEAD"), "deploy/stations/fake.map")
        with self.assertRaisesRegex(fs.Refused, "no HEAD commit"):
            fs.deploy_commit(self.saga, "", "deploy/stations/fake.map")

    def test_the_dry_run_still_refuses_a_hand_edit_or_a_file_in_the_way(self):
        c = self.commit()
        fs.take_commit(self.st, c, "fresh-test.bundle")
        put(os.path.join(self.st, "tools", "gale_rx.py"), "a", "# hand edit\n")
        st, said = self.fake_station(c)
        self.assertNotEqual(fs.Station.deploy(st, dry=True), 0)
        self.assertIn("tools/gale_rx.py: the checkout's file differs from its commit", "\n".join(said))
        git(self.st, "checkout", "-q", "--", ".")
        put(os.path.join(self.st, "tools", "new_in_b.py"), "w", "# untracked, in the way\n")
        st, said = self.fake_station(c)
        self.assertNotEqual(fs.Station.deploy(st, dry=True), 0)
        self.assertIn("tools/new_in_b.py: the checkout's file differs from its commit", "\n".join(said))
        with self.assertRaisesRegex(fs.Refused, "untracked files the commit being deployed adds"):
            fs.take_commit(self.st, c, "fresh-test.bundle")

    def test_a_dirty_or_moved_station_checkout_refuses_and_is_not_touched(self):
        c = self.commit()
        put(os.path.join(self.st, "tools", "deploy_station.py"), "a", "# hand edit\n")
        with self.assertRaisesRegex(fs.Refused, "changes to tracked files"):
            fs.take_commit(self.st, c, "fresh-test.bundle")
        git(self.st, "checkout", "-q", "--", ".")
        with self.assertRaisesRegex(fs.Refused, "as read from saga"):
            fs.take_commit(self.st, dict(c, **{"from": self.b}), "fresh-test.bundle")
        with self.assertRaisesRegex(fs.Refused, "could not be fetched|does not carry"):
            fs.take_commit(self.st, dict(c, bundle=base64.b64encode(b"not a bundle").decode()), "fresh-test.bundle")
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.a)


class CorePair(GitPair):
    """GitPair plus the core: saga's phoenix_nest_mars repository (bare) with main and
    feat/appliance-core apart, and the station's core checkout, cloned at the commit both branches share."""

    def setUp(self):
        super().setUp()
        self.core_saga = os.path.join(self.tmp, "phoenix_nest_mars.git")
        work = os.path.join(self.tmp, "core-work")
        git(self.tmp, "init", "-q", "-b", "main", work)
        os.makedirs(os.path.join(work, "src", "appliance-core"))
        put(os.path.join(work, "src", "appliance-core", "core.cpp"), "w", "// X\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "X")
        self.x = git(work, "rev-parse", "HEAD")
        git(work, "checkout", "-q", "-b", fs.CORE_BRANCH)
        put(os.path.join(work, "src", "appliance-core", "core.cpp"), "w", "// Y: PR 12 and 14 merged\n")
        put(os.path.join(work, "src", "appliance-core", "new.cpp"), "w", "// new in Y\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "Y")
        self.y = git(work, "rev-parse", "HEAD")
        git(work, "checkout", "-q", "main")
        put(os.path.join(work, "README.md"), "w", "main only\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "Z, on main only")
        self.z = git(work, "rev-parse", "HEAD")
        git(self.tmp, "clone", "-q", "--bare", work, self.core_saga)
        git(self.core_saga, "fetch", "-q", work, f"{fs.CORE_BRANCH}:{fs.CORE_BRANCH}")
        # the station's core checkout, at X on a branch of its own; it never reaches saga afterwards
        self.stc = os.path.join(self.tmp, "station", "phoenix_nest_mars")
        git(self.tmp, "clone", "-q", "--branch", "main", work, self.stc)
        git(self.stc, "reset", "-q", "--hard", self.x)
        git(self.stc, "remote", "remove", "origin")

    def core(self, station_head=None):
        sha, bundle, ref = fs.core_commit(self.core_saga, station_head or self.x)
        return {"repo": fs.CORE_REPO, "sha": sha, "from": station_head or self.x, "ref": ref,
                "bundle": None if bundle is None else base64.b64encode(bundle).decode()}


class CoreCommit(CorePair):
    """The core --fresh deploys follows what is merged: saga's feat/appliance-core (2026-11-30: Gangleri ran the core
    at ebb2e76 after core PRs 12 and 14 put feat/appliance-core at 393bf3f7, because --fresh moved only greybeard-ale and
    no map built the core)."""

    def test_the_core_is_saga_s_feat_appliance_core_not_main(self):
        c = self.core()
        self.assertEqual(c["sha"], self.y)
        self.assertNotEqual(c["sha"], self.z)
        self.assertEqual(c["ref"], f"refs/heads/{fs.CORE_BRANCH}")
        fs.take_commit(self.stc, c, "fresh-test-core.bundle")
        self.assertEqual(git(self.stc, "rev-parse", "HEAD"), self.x)  # checked, not moved
        self.assertFalse([f for f in os.listdir(git(self.stc, "rev-parse", "--absolute-git-dir")) if f.endswith(".bundle")])
        fs.move_checkout(self.stc, c["sha"], fs.CORE_REPO)
        self.assertEqual(git(self.stc, "rev-parse", "HEAD"), self.y)
        self.assertTrue(os.path.isfile(os.path.join(self.stc, "src", "appliance-core", "new.cpp")))

    def test_a_station_core_already_there_gets_no_bundle(self):
        self.assertEqual(fs.core_commit(self.core_saga, self.y), (self.y, None, f"refs/heads/{fs.CORE_BRANCH}"))

    def test_a_station_core_not_behind_the_branch_refuses(self):
        with self.assertRaisesRegex(fs.Refused, "not behind saga's feat/appliance-core"):
            fs.core_commit(self.core_saga, self.z)        # main's own commit: not on the branch
        put(os.path.join(self.stc, "local.cpp"), "w", "// station only\n")
        git(self.stc, "add", "local.cpp")
        git(self.stc, "commit", "-q", "-m", "station only")
        with self.assertRaisesRegex(fs.Refused, "not behind"):
            fs.core_commit(self.core_saga, git(self.stc, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(fs.Refused, "no HEAD commit"):
            fs.core_commit(self.core_saga, "")

    def test_no_branch_on_saga_refuses(self):
        with self.assertRaisesRegex(fs.Refused, "has no feat/gone branch"):
            fs.core_commit(self.core_saga, self.x, branch="feat/gone")
        with self.assertRaisesRegex(fs.Refused, "has no feat/appliance-core branch"):
            fs.core_commit(os.path.join(self.tmp, "no-such.git"), self.x)

    def test_the_draws_checkout_follows_the_same_branch_and_refuses_the_same_way(self):
        """Har's ~/draws-pi-src (the map's draws repo) moves to saga's feat/appliance-core as the core's checkout does:
        no other line (feat/draws-station, main), no HEAD, no branch: each refused, naming the draws checkout."""
        self.assertEqual(fs.core_commit(self.core_saga, self.x, repo=fs.DRAWS_REPO)[0], self.y)
        self.assertEqual(fs.core_commit(self.core_saga, self.y, repo=fs.DRAWS_REPO), (self.y, None, f"refs/heads/{fs.CORE_BRANCH}"))
        with self.assertRaisesRegex(fs.Refused, "the station's draws checkout is at .* not behind saga's feat/appliance-core"
                                                ".* the 857Draws unit's scripts being deployed"):
            fs.core_commit(self.core_saga, self.z, repo=fs.DRAWS_REPO)
        with self.assertRaisesRegex(fs.Refused, "the station's draws checkout has no HEAD commit"):
            fs.core_commit(self.core_saga, "", repo=fs.DRAWS_REPO)
        with self.assertRaisesRegex(fs.Refused, "has no feat/gone branch to deploy the 857Draws unit's scripts"):
            fs.core_commit(self.core_saga, self.x, branch="feat/gone", repo=fs.DRAWS_REPO)

    def test_a_dirty_or_moved_station_core_refuses_and_is_not_touched(self):
        c = self.core()
        put(os.path.join(self.stc, "src", "appliance-core", "core.cpp"), "a", "// hand edit\n")
        with self.assertRaisesRegex(fs.Refused, "the phoenix_nest_mars checkout has changes to tracked files"):
            fs.take_commit(self.stc, c, "fresh-test-core.bundle")
        git(self.stc, "checkout", "-q", "--", ".")
        with self.assertRaisesRegex(fs.Refused, "phoenix_nest_mars checkout is at .* as read from saga"):
            fs.take_commit(self.stc, dict(c, **{"from": self.y}), "fresh-test-core.bundle")
        with self.assertRaisesRegex(fs.Refused, "does not carry"):
            fs.take_commit(self.stc, dict(c, sha=self.z), "fresh-test-core.bundle")
        self.assertEqual(git(self.stc, "rev-parse", "HEAD"), self.x)


class FakeHost(fs.Sys):
    """The station's host, faked: systemd's unit states, one appliance-core whose start makes the station
    identity in the db-dir, its API (book, channel plan, status, steps), and the DUMMY LOAD step. Files are
    real, under the test's directory; sudo is never run."""

    def __init__(self, tmp, call, argv, db, unit_file):
        self.store_root = os.path.join(tmp, "store")
        self.call, self.argv, self.db, self.unit_file = call, argv, db, unit_file
        self.state = {fs.CORE_UNIT: "active", fs.CONTROLLER_UNIT: "active"}
        self.calls, self.book, self.chans = [], [], []
        self.steps_taken = []  # (step, fields) in order
        self.cmds = []  # the core's line API requests, by cmd
        # each unit's start, as systemd's ActiveEnterTimestampMonotonic gives it: an hour ago until restarted
        self.started = {}
        self.long_ago = time.time() - 3600
        self.refuse = {}  # unit: the reason its restart fails
        self.dropped = set()  # units that systemd no longer holds in memory
        # The scanner as the controller's scan_status gives it: its state now, and the state a start or restart of
        # ale-scan.service leaves it in (a scanner that cannot leave WWV, say, stays "wwv").
        self.scan = {"state": "scan", "after": "scan"}
        self.now, self.read_s, self.reads = 0.0, 0.0, 0   # a clock only sleep and a slow read move
        self.decode_replaced = False  # the recorded-decode unit runs a program the deploy replaced on disk
        self.boot_units = set()  # the units that are enabled

    def decoder_replaced(self):
        return self.decode_replaced

    def run(self, argv, data=None, check=True, env=None):
        return subprocess.CompletedProcess(argv, 1, b"", b"faked: no sudo here")

    def hostname(self):
        return "fake"

    def can_sudo(self):
        return True

    def store_mounted(self):
        return True

    def systemctl(self, scope, *args, check=True):
        self.calls.append(args)
        verb, unit = args[0], args[-1]
        if verb == "reset-failed" and self.refuse.get(unit) == "start-limit-hit":
            del self.refuse[unit]
        if verb == "reset-failed" and unit in self.dropped:  # systemd: "Unit ... not loaded."
            raise fs.Failed(f"systemctl reset-failed {unit}: exit 1: Unit {unit} not loaded.")
        if verb == "restart" and unit in self.refuse:
            raise fs.Failed(f"systemctl restart {unit}: exit 1: {self.refuse[unit]}")
        if verb in ("start", "restart"):
            self.started[unit] = time.time()
            if unit == "ale-scan.service":
                self.scan["state"] = self.scan["after"]
                # its launcher stops sdrplay when it stops and starts it when it starts (ale_scan_gangleri.sh)
                if fs.SCAN_SOURCE[1] in self.state:
                    self.started[fs.SCAN_SOURCE[1]] = time.time()
                    self.state[fs.SCAN_SOURCE[1]] = "active"
        if verb == "enable":
            if unit in self.refuse:
                raise fs.Failed(f"systemctl enable {unit}: exit 1: {self.refuse[unit]}")
            self.boot_units.add(unit)
        if verb == "disable":
            self.boot_units.discard(unit)
        if verb == "enable" and "--now" in args:
            verb = "start"
            self.started[unit] = time.time()
        if verb == "stop":
            self.state[unit] = "inactive"
        elif verb in ("start", "restart"):
            self.state[unit] = "active"
            if unit == fs.CORE_UNIT:
                for ext in ("id", "db"):
                    with open(os.path.join(self.db, f"{self.call}.{ext}"), "w") as fh:
                        fh.write("x\n")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def show(self, scope, unit, *props):
        if self.refuse.get(unit) == "start-limit-hit":
            return {"ActiveState": "failed", "Result": "start-limit-hit", "NRestarts": "64"}
        if unit not in self.state:
            return {"LoadState": "not-found", "ActiveState": "inactive"}
        return {"LoadState": "loaded", "ActiveState": self.state[unit], "FragmentPath": self.unit_file,
                "UnitFileState": "enabled" if unit in self.boot_units else "disabled",
                "ActiveEnterTimestampMonotonic": str(self.started.get(unit, self.long_ago)),
                "ExecStart": f"{{ path={self.argv[0]} ; argv[]={' '.join(self.argv)} ; }}"}

    def unit_start(self, ds_, scope, unit, job=False):
        if unit not in self.state:
            return ("inactive", None)
        return (self.state[unit], self.started.get(unit, self.long_ago))

    def core_cmdlines(self):
        return [list(self.argv)] if self.state[fs.CORE_UNIT] == "active" else []

    def holders(self, d):
        return []

    def api(self, port, req, timeout=20):
        """No message core runs. The request is noted and nothing answers."""
        self.cmds.append(req["cmd"])
        raise ConnectionRefusedError

    def ctl(self, req, timeout=20):
        """The controller's scan_status (gale_rx.py scan_status; the shape read from Gangleri's on 2026-12-01, the
        values made up): receivers[0], the RSP2 under ale-scan, with its scanner's fields."""
        assert req == {"cmd": "scan_status"}, req
        self.now += self.read_s
        self.reads += 1
        if self.state.get("ale-scan.service") != "active":
            return {"ok": True, "receivers": [{"radio": "rsp2", "driver": "ale-scan", "reachable": False,
                                               "why": "ale-scan is not answering", "services": ["amateur"],
                                               "polled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                               "scanner": {}}]}
        return {"ok": True, "receivers": [{
            "radio": "rsp2", "driver": "ale-scan", "reachable": True, "why": "",
            "polled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "services": ["amateur"],
            "scanner": {"ok": True, "state": self.scan["state"], "plan": "scan-0123456789ab.plan", "windows": 4,
                        "window": 1, "channels": ["03DALE", "07DALE"], "services": ["amateur"], "world": "amateur",
                        "cycle_s": 4.5, "clock": "wwv", "wwv_blocks": 0, "trim_channels": ["03DALE", "07DALE", "14BALE"],
                        "hold": None, "engine": True, "listen_only": False}}]}

    def step(self, port, step, wait=1.0, **fields):
        self.steps_taken.append((step, fields))
        raise ConnectionRefusedError  # no message core runs: nothing answers

    def sleep(self, s):
        self.now += s

    def clock(self):
        return self.now


class StationFixture(CorePair):
    """Station.run, through station_main, on a fake host, from the checks to the DUMMY LOAD (2026-11-30: a
    --fresh from 806fb150 stopped at step 7 with KeyError 'sha', the channels loop having taken the commit's
    name, and left Gangleri's core on the new store with the book and channels put)."""

    CALL = "QQ9AAA1"

    def payload(self, utc):
        me, group = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name
        self.db = os.path.join(self.tmp, "store", "core", "db")
        os.makedirs(self.db, exist_ok=True)
        self.unit_file = os.path.join(self.tmp, "appliance-core.service")
        self.argv = ["/usr/bin/appliance-core", "--station", self.CALL, "--db-dir", self.db]
        run = os.path.join(self.tmp, "run")
        text = (f"station fake\nrepo greybeard-ale {self.st}\n"
                f"bare {self.unit_file} core.argv {me}:{group} 0644\n"
                f"copy {run}/gale-roundtrip-start.path greybeard-ale:deploy/units/gale-roundtrip-start.path {me}:{group} 0644\n"
                "run greybeard-ale:tools/gale_rx.py\nrun greybeard-ale:tools/new_in_b.py\n")
        book = "name,kind,call,ri,ale,members,note,service\nfar,station,QQ9BBB2,,,,,amateur\n"
        return {"station": "fake", "dry": False, "utc": utc, "call": self.CALL, "argv": self.argv, "db_dir": self.db,
                "port": 1, "files": {"core.argv": base64.b64encode(" ".join(self.argv).encode()).decode()},
                "book_csv": book, "book_rows": [["amateur", "QQ9BBB2"]],
                "channels": [{"name": "PRAC-A", "service": "amateur"}, {"name": "PRAC-B", "service": "amateur"}],
                "settings": {}, "map_text": text, "map_name": "fake.map", "mask": [], "commit": self.commit()}

    def with_core(self, p):
        """The payload with the core: the map names the station's core checkout, and both commits move."""
        p["map_text"] = p["map_text"].replace("\n", f"\nrepo phoenix_nest_mars {self.stc}\n", 1)
        p["commits"] = [p.pop("commit"), self.core()]
        return p

    def with_guide(self, p, station="gangleri"):
        # The fixture's bare main is X -> Z, independent of the core's X -> Y.
        self.guide = os.path.join(self.tmp, "station", fs.GUIDE_REPO)
        git(self.tmp, "clone", "-q", self.stc, self.guide)
        return self.with_extra(p, station, fs.GUIDE_REPO, self.guide, self.x)

    def with_extra(self, p, station, repo, path, head):
        commit = fs.extra_commit(station, repo, head, self.core_saga)
        self.assertNotIn("fetch", commit)
        self.assertTrue(commit["bundle"])
        p["map_text"] += f"repo {repo} {path}\n"
        p["commits"].append(commit)
        return p

    def run_station(self, p, host):
        out = io.StringIO()
        rc = fs.station_main(io.StringIO(json.dumps(p) + "\n"), out=out, ds=ds, sysx=host,
                             manifest=os.path.join(self.tmp, "manifest.json"))
        return rc, out.getvalue()

    def host(self, p):
        put(self.unit_file, "w", "[Service]\n")
        return FakeHost(self.tmp, self.CALL, self.argv, self.db, self.unit_file)

    def check_melpe_build(self, commit, present):
        p = self.payload("20261214T000000Z")
        p.update(commit=commit, dry=True)
        host = self.host(p)
        owner = f"{pwd.getpwuid(os.getuid()).pw_name}:{grp.getgrgid(os.getgid()).gr_name}"
        lib = "libgale_melpe_stream.so"
        dest = os.path.join(self.tmp, lib)
        when = f"when greybeard-ale:{fs.MELPE}"
        make = f"greybeard-ale cmake {fs.MELPE} build melpe"
        p["map_text"] += (f"{when} make {make}\n"
                          f"{when} build {dest} greybeard-ale:build/{lib} {owner} 0755\n")
        rc, out = self.run_station(p, host)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"WOULD BUILD {make}" if present else f"SKIPPED make {make}", out)
        self.assertIn(f"WOULD COPY {dest}" if present else f"SKIPPED build {dest}", out)

        def commands(mk, builds):
            stage = builds[fs.DEPLOY_REPO].path
            self.assertNotEqual(stage, self.st)
            self.assertEqual(git(stage, "rev-parse", "HEAD"), commit["sha"])
            self.assertEqual(git(self.st, "rev-parse", "HEAD"), commit["from"])
            return [(["sh", "-c", f"mkdir -p build && cat {fs.MELPE}/local.c > build/{lib}"], stage)]

        p["dry"] = False
        with mock.patch.object(ds, "make_cmds", commands):
            rc, out = self.run_station(p, host)
        self.assertEqual(rc, 0, out)
        if present:
            self.assertIn(f"BUILT {make}", out)
            self.assertEqual(text(dest), "local side-load")
        else:
            self.assertNotIn(f"BUILT {make}", out)
            self.assertFalse(os.path.exists(dest))


class Comparison(GitPair):
    def test_only_reviewed_branch_can_leave_and_return_to_main(self):
        import station_read as sr

        git(self.saga, "update-ref", "refs/remotes/saga/main", self.b)
        git(self.saga, "checkout", "-qb", sr.DEV_BRANCH)
        self.put_tracked({"tools/gale_rx.py": "# reviewed revert"})
        git(self.saga, "commit", "-qam", "control")
        tip = git(self.saga, "rev-parse", "HEAD")
        remote = "refs/remotes/saga/" + sr.DEV_BRANCH
        git(self.saga, "update-ref", remote, tip)
        with mock.patch.multiple(sr, DEV_BASE=self.b, DEV_PIN=tip), mock.patch.dict(os.environ, GALE_STATION_FILES=EXAMPLE):
            os.environ.pop("GALE_DEV_BRANCH", None)
            with self.assertRaisesRegex(ValueError, "ancestor"):
                sr.deploy_pin(tip, self.saga)
            self.assertIsNotNone(fs.saga_main_refusal(self.saga, saga=self.saga))
            os.environ["GALE_DEV_BRANCH"] = sr.DEV_BRANCH
            self.assertEqual(sr.deploy_pin(tip, self.saga), tip)
            self.assertIsNone(fs.saga_main_refusal(self.saga, saga=self.saga, comparison=True))
            path = "deploy/stations/fake.map"
            sha, bundle, _ = fs.deploy_commit(self.saga, self.b, path, pin=tip, dev_head=tip)
            self.assertEqual(sha, tip)
            self.assertTrue(bundle)
            git(self.saga, "checkout", "-q", "main")
            self.assertEqual(sr.deploy_pin(self.b, self.saga), self.b)
            with self.assertRaises(fs.Refused):
                fs.deploy_commit(self.saga, tip, path, pin=self.b)
            self.assertEqual(fs.deploy_commit(self.saga, tip, path, pin=self.b, dev_head=tip), (self.b, None, False))
            self.put_tracked({"tools/migrate_store.py": "# migration"})
            git(self.saga, "add", "tools/migrate_store.py")
            git(self.saga, "commit", "-qm", "migration")
            git(self.saga, "update-ref", "refs/remotes/saga/main", "HEAD")
            with self.assertRaisesRegex(ValueError, "migration"):
                sr.deploy_pin(tip, self.saga)
            git(self.saga, "update-ref", remote, "HEAD")
            with self.assertRaisesRegex(ValueError, "unreviewed"):
                sr.deploy_pin(tip, self.saga)


class PublicSwitch(StationFixture):
    B_FILES = {".gitignore": "/DEPLOYED_COMMIT\n"}

    def setUp(self):
        super().setUp()
        self.private = os.path.join(self.tmp, "greybeard-ale.git")
        self.st = os.path.join(self.tmp, "private-station")
        git(self.tmp, "init", "-q", "-b", "main", self.st)
        os.makedirs(os.path.join(self.st, "tools"))
        put(os.path.join(self.st, "tools", "gale_rx.py"), "w", "# old controller")
        os.makedirs(os.path.join(self.st, "plans"))
        put(os.path.join(self.st, "plans/radios.json"), "w", "private radio table")
        self.src = os.path.join(self.st, fs.MELPE)
        os.makedirs(self.src)
        put(os.path.join(self.src, "codec.c"), "w", "private source")
        git(self.st, "add", "-A")
        git(self.st, "commit", "-qm", "private root")
        git(self.tmp, "clone", "--bare", self.st, self.private)
        self.old = git(self.st, "rev-parse", "HEAD")
        sha, bundle, switch = fs.deploy_commit(self.saga, self.old, "deploy/stations/fake.map",
                                               private_saga=self.private)
        self.assertTrue(switch)
        self.c = {"repo": fs.DEPLOY_REPO, "sha": sha, "from": self.old, "public_switch": switch,
                  "bundle": base64.b64encode(bundle).decode()}

    def test_detached_head_refuses_main_with_unsaved_commit(self):
        git(self.st, "commit", "--allow-empty", "-qm", "only on main")
        git(self.st, "checkout", "-q", "--detach", self.old)
        with self.assertRaisesRegex(fs.Refused, "different local main"):
            fs.take_commit(self.st, self.c, "test.bundle")

    def test_switch_refuses_untracked_file(self):
        local = os.path.join(self.st, "tools/new_in_b.py")
        put(local, "w", "local")
        with self.assertRaisesRegex(fs.Refused, "untracked"):
            fs.take_commit(self.st, self.c, "test.bundle")
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.old)
        with open(local) as saved:
            self.assertEqual(saved.read(), "local")

    def test_switch_refuses_ignored_file_blocking_directory(self):
        put(os.path.join(self.st, ".git/info/exclude"), "a", "\n/deploy\n")
        put(os.path.join(self.st, "deploy"), "w", "local")
        with self.assertRaisesRegex(fs.Refused, "ignored"):
            fs.take_commit(self.st, self.c, "test.bundle")

    def test_switch_refuses_directory_blocking_file(self):
        os.mkdir(os.path.join(self.st, "tools/new_in_b.py"))
        with self.assertRaisesRegex(fs.Refused, "local directory"):
            fs.take_commit(self.st, self.c, "test.bundle")

    def test_shared_history_cannot_use_switch(self):
        git(self.st, "fetch", self.saga, "HEAD")
        with self.assertRaisesRegex(fs.Refused, "unrelated"):
            fs.check_public_switch(self.st, dict(self.c, **{"from": self.a}))

    def test_backup_mismatch_stops_before_checkout(self):
        fs.take_commit(self.st, self.c, "test.bundle")
        with mock.patch.object(fs, "tree_sums", side_effect=[{"file": "expected"}, {}]):
            with self.assertRaisesRegex(fs.Failed, "SHA256"):
                fs.switch_public(self.st, self.c, lambda line: None)
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.old)

    def test_refuse_unknown_dirty_or_already_saved(self):
        git(self.st, "commit", "--allow-empty", "-qm", "local")
        with self.assertRaisesRegex(fs.Refused, "not behind"):
            fs.deploy_commit(self.saga, git(self.st, "rev-parse", "HEAD"), "deploy/stations/fake.map",
                             private_saga=self.private)
        git(self.st, "checkout", "--detach", self.old)
        with self.assertRaisesRegex(fs.Refused, "different local main"):
            fs.take_commit(self.st, self.c, "test.bundle")
        git(self.st, "branch", "-f", "main", self.old)
        git(self.st, "branch", fs.PRIVATE_BRANCH)
        with self.assertRaisesRegex(fs.Refused, "switch twice"):
            fs.take_commit(self.st, self.c)
        put(os.path.join(self.src, "codec.c"), "a", "edit")
        with self.assertRaisesRegex(fs.Refused, "tracked files"):
            fs.take_commit(self.st, self.c)


class FreshChannelPlan(StationFixture):
    def channel_plan(self, complete=False):
        path = "channels/alpha.json"
        record = json.dumps({"service": "alpha", "channels": [
            {"label": name, "ale_role": role, "ale_net": "test"}
            for name, role in zip(("ITEM-A", "ITEM-B", "ITEM-C"), ("calling", "data", "voice"))
        ]}).encode()
        files = {"services/alpha.json": b'{"service":"alpha","worked":true,"keying":{"identity_file":"own.txt"}}',
                 "identity/own.txt": b"LOCAL"}
        if complete:
            files[path] = record
        entries = [{"kind": "bare", "src": rel} for rel in files]
        if not complete:
            entries.append({"kind": "copy", "run": fs.table_target(path), "repo": "test", "src": path})
        csv = b"name,service,ant_rx\nITEM-A,alpha,1\n"
        if complete:
            csv += b"item-b,alpha,2\nITEM-C,alpha,1\n"
        files.update({"core.argv": f"--station LOCAL --db-dir {fs.STORE_ROOT}/greybeard-ale/gangleri/db --api-port 1".encode(),
                      "book.csv": b"service,call,name,ale\nalpha,REMOTE,,\n",
                      "core-channels.csv": csv, "core-settings.conf": b""})
        peer = {"services/alpha.json": files["services/alpha.json"], "identity/own.txt": b"REMOTE"}
        sets = {"gangleri": files, "har": peer}
        return fs.validate("gangleri", {"entries": entries}, sets, lambda repo, src: record)["channels"]

    def test_validate_keeps_the_typed_row_and_adds_the_role_rows(self):
        self.assertEqual(self.channel_plan(), [
            {"name": "ITEM-A", "service": "alpha", "ant_rx": "1", "ale_role": "calling"},
            {"name": "ITEM-B", "service": "alpha", "ale_role": "data"},
            {"name": "ITEM-C", "service": "alpha", "ale_role": "voice"}])

class StationRun(StationFixture):
    def test_a_dirty_station_core_refuses_before_anything_changes(self):
        p = self.with_core(self.payload("20261130T000006Z"))
        h = self.host(p)
        put(os.path.join(self.stc, "src", "appliance-core", "core.cpp"), "a", "// hand edit\n")
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn("REFUSED the phoenix_nest_mars checkout has changes to tracked files", out)
        self.assertEqual(h.calls, [], "nothing was stopped or started")
        self.assertEqual((git(self.st, "rev-parse", "HEAD"), git(self.stc, "rev-parse", "HEAD")), (self.a, self.x))

    def with_draws(self, p):
        """The payload with the core and the 857Draws unit's scripts: a detached worktree of the station's core checkout
        at X, as Har's ~/draws-pi-src is of ~/phoenix_nest_mars; the map names it as the draws repo."""
        p = self.with_core(p)
        self.draws = os.path.join(self.tmp, "station", "draws-pi-src")
        git(self.stc, "worktree", "add", "-q", "--detach", self.draws, self.x)
        p["map_text"] = p["map_text"].replace("\n", f"\nrepo draws {self.draws}\n", 1)
        sha, bundle, ref = fs.core_commit(self.core_saga, self.x, repo=fs.DRAWS_REPO)
        p["commits"].append({"repo": fs.DRAWS_REPO, "sha": sha, "from": self.x, "ref": ref,
                             "bundle": None if bundle is None else base64.b64encode(bundle).decode()})
        return p

    def test_a_dirty_draws_checkout_refuses_before_anything_changes(self):
        p = self.with_draws(self.payload("20261130T000009Z"))
        h = self.host(p)
        put(os.path.join(self.draws, "src", "appliance-core", "core.cpp"), "a", "// hand edit on the Pi's source\n")
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn("REFUSED the draws checkout has changes to tracked files", out)
        self.assertEqual(h.calls, [], "nothing was stopped or started")
        self.assertEqual([git(x, "rev-parse", "HEAD") for x in (self.st, self.stc, self.draws)], [self.a, self.x, self.x])

    def test_a_draws_checkout_moved_since_saga_read_it_refuses(self):
        p = self.with_draws(self.payload("20261130T000010Z"))
        h = self.host(p)
        put(os.path.join(self.draws, "local.txt"), "w", "x\n")
        git(self.draws, "add", "local.txt")
        git(self.draws, "commit", "-q", "-m", "a commit on the station only")
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertRegex(out, r"REFUSED the draws checkout is at [0-9a-f]{12}, not " + self.x[:12])
        self.assertEqual(h.calls, [])

    def test_db_file_shrinking_at_core_stop_is_a_breach(self):
        p = self.payload("20261130T000004Z")
        h = self.host(p)
        name = "fixture.db"
        db_file = os.path.join(self.db, name)
        put(db_file, "w", "synthetic database")
        systemctl = h.systemctl

        def close_db(scope, *args, check=True):
            result = systemctl(scope, *args, check=check)
            if args == ("stop", fs.CORE_UNIT):
                put(db_file, "w", "shorter")
            return result

        h.systemctl = close_db
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 1, out)
        moved = os.path.join(os.path.dirname(self.db), "core-backups", "20261130T000004Z-fresh", "db-dir", name)
        self.assertIn(f"RECORDS BREACH store: shrank: {moved}", out)

class GuideRun(StationFixture):
    def plan(self, station="gangleri"):
        return self.with_guide(self.with_core(self.payload("20261212T080500Z")), station)

    def moved(self, station):
        p = self.plan(station)
        h = self.host(p)
        with mock.patch.object(h, "systemctl", wraps=h.systemctl) as ctl:
            rc, out = self.run_station(p, h)
        self.assertEqual(rc, 0, out)
        self.assertEqual(git(self.guide, "rev-parse", "HEAD"), self.z)
        ctl.assert_any_call("user", "restart", fs.GUIDE_UNIT)
        self.assertIn(f"RESTARTED {fs.GUIDE_UNIT} and checked active", out)

    def test_dirty_guide_refuses_before_moves(self):
        p = self.plan()
        put(os.path.join(self.guide, "src", "appliance-core", "core.cpp"), "a", "// local\n")
        h = self.host(p)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"{fs.GUIDE_REPO} checkout has local changes", out)
        self.assertEqual(h.calls, [])
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.a)

    def test_not_ancestor(self):
        for repo in fs.EXTRA_CHECKOUTS:
            with self.assertRaisesRegex(fs.Refused, f"{repo}.*not behind saga's main"):
                fs.extra_commit("har", repo, self.y, self.core_saga)

    def test_dry_run(self):
        p = self.plan()
        p["dry"] = True
        h = self.host(p)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"PLAN {fs.GUIDE_REPO} at {self.z[:12]}", out)
        self.assertIn(f"systemctl --user restart {fs.GUIDE_UNIT}", out)
        self.assertEqual(git(self.guide, "rev-parse", "HEAD"), self.x)
        self.assertEqual(h.calls, [])

    def test_current_guide_still_requires_a_clean_checkout(self):
        p = self.plan()
        p["commits"][-1].update(sha=self.x, bundle=None)
        put(os.path.join(self.guide, "local.py"), "w", "# untracked\n")
        h = self.host(p)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"{fs.GUIDE_REPO} checkout has local changes", out)
        self.assertEqual(h.calls, [])

class SuiteRun(StationFixture):
    def plan(self, station="gangleri", existing=False, update_guide=False):
        p = self.with_guide(self.with_core(self.payload("20261212T080500Z")), station)
        if not update_guide:
            git(self.guide, "fetch", "-q", self.core_saga, "main")
            git(self.guide, "merge", "--ff-only", "FETCH_HEAD")
            p["commits"][-1] = fs.extra_commit(station, fs.GUIDE_REPO, self.z, self.core_saga)
        self.suite = os.path.join(self.tmp, "station", fs.SUITE_REPO)
        if existing:
            git(self.tmp, "clone", "-q", self.stc, self.suite)
        return self.with_extra(p, station, fs.SUITE_REPO, self.suite, self.x if existing else None)

    def deploy_suite(self, p, restarts):
        h = self.host(p)
        with mock.patch.object(h, "systemctl", wraps=h.systemctl) as ctl:
            rc, out = self.run_station(p, h)
        self.assertEqual(rc, 0, out)
        self.assertEqual(ctl.call_args_list.count(mock.call("user", "restart", fs.GUIDE_UNIT)), restarts)
        self.assertEqual(git(self.suite, "rev-parse", "HEAD"), self.z)
        self.assertEqual(json.loads(text(os.path.join(self.tmp, "manifest.json")))["checkouts"][fs.SUITE_REPO],
                         {"path": self.suite, "commit": self.z})
        return out

    def test_dirty_refuses(self):
        p = self.plan(existing=True)
        put(os.path.join(self.suite, "local"), "w", "local")
        rc, out = self.run_station(p, self.host(p))
        self.assertEqual(rc, 2, out)
        self.assertIn("mars-suite checkout has local changes", out)
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.a)

    def test_har_refuses_mismatched_clone_bundle_before_moves(self):
        p = self.plan("har")
        p["commits"][-1]["sha"] = self.x
        rc, out = self.run_station(p, self.host(p))
        self.assertEqual(rc, 2, out)
        self.assertIn("could not clone the planned mars-suite commit", out)
        self.assertFalse(os.path.lexists(self.suite))
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.a)

    def test_clone_refuses_existing_directory(self):
        p = self.plan()
        os.mkdir(self.suite)
        rc, out = self.run_station(p, self.host(p))
        self.assertEqual(rc, 2, out)
        self.assertIn("cannot clone mars-suite", out)
        self.assertEqual(os.listdir(self.suite), [])

    def test_dry_run(self):
        p = self.plan()
        p["dry"] = True
        rc, out = self.run_station(p, self.host(p))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"PLAN clone mars-suite at {self.z[:12]}", out)
        self.assertIn(f"PLAN systemctl --user restart {fs.GUIDE_UNIT}", out)
        self.assertFalse(os.path.lexists(self.suite))


class FreshBuild(StationFixture):
    def build_run(self, script, check_services=False):
        p = self.with_guide(self.with_core(self.payload("20261212T080500Z")))
        self.suite = os.path.join(self.tmp, "station", fs.SUITE_REPO)
        self.with_extra(p, "gangleri", fs.SUITE_REPO, self.suite, None)
        owner = f"{pwd.getpwuid(os.getuid()).pw_name}:{grp.getgrgid(os.getgid()).gr_name}"
        self.conf = os.path.join(self.tmp, "appliance.conf")
        core = os.path.join(self.tmp, "appliance-core")
        p["map_text"] += ("make phoenix_nest_mars cmake src/appliance-core build appliance-core\n"
                          f"build {core} phoenix_nest_mars:build/core {owner} 0755\n"
                          f"bare {self.conf} appliance.conf {owner} 0600\n")
        if check_services:
            p["map_text"] += f"check-services phoenix_nest_mars:build/core {self.tmp}/services\n"
        p["files"]["appliance.conf"] = base64.b64encode(b"tx-level-dbfs = -10\n").decode()
        h = self.host(p)
        put(os.path.join(self.db, "original"), "w", "old")
        events = []
        install, systemctl = ds.install_bytes, h.systemctl

        def record_install(path, *args):
            install(path, *args)
            if path in (core, self.conf):
                events.append(os.path.basename(path))

        def record_unit(scope, verb, unit):
            if unit == fs.CORE_UNIT and verb in ("start", "restart"):
                events.append("start")
            return systemctl(scope, verb, unit)

        h.systemctl = record_unit

        def commands(mk, builds):
            path = builds[fs.CORE_REPO].path
            self.assertEqual(git(path, "rev-parse", "HEAD"), self.y)
            self.assertEqual(git(self.stc, "rev-parse", "HEAD"), self.x)
            return [(["sh", "-c", script], path)]

        with mock.patch.object(ds, "make_cmds", commands), \
                mock.patch.object(ds, "install_bytes", record_install):
            rc, out = self.run_station(p, h)
        return rc, out, events, h

    def test_failed_service_check_leaves_all_heads_in_place(self):
        rc, out, events, h = self.build_run(
            "mkdir -p build && printf '#!/bin/sh\\nexit 7\\n' > build/core && chmod +x build/core",
            check_services=True)
        self.assertEqual(rc, 1, out)
        self.assertIn("service table check failed (exit 7)", out)
        self.assertEqual(events, [])
        self.assertEqual(h.calls, [])
        self.assertFalse(os.path.lexists(self.suite))
        for path, head in ((self.st, self.a), (self.stc, self.x), (self.guide, self.x)):
            self.assertEqual(git(path, "rev-parse", "HEAD"), head)

    def test_failed_build_leaves_core_store_and_config_alone(self):
        rc, out, events, h = self.build_run("exit 1")
        self.assertEqual(rc, 1, out)
        self.assertIn("REFUSED build failed", out)
        self.assertIn("the backup is not made", out)
        self.assertEqual(events, [])
        self.assertEqual(h.calls, [])
        self.assertTrue(os.path.exists(os.path.join(self.db, "original")))
        self.assertFalse(os.path.exists(self.conf))
        self.assertFalse(os.path.lexists(self.suite))
        for path, head in ((self.st, self.a), (self.stc, self.x), (self.guide, self.x)):
            self.assertEqual(git(path, "rev-parse", "HEAD"), head)


class CoreDown(StationRun):
    """#226: --fresh repairs a station whose core will not start. The unit is failed with no core process; the tables the
    installed core refuses are put back from their last deploy copy that it accepts, the refused file kept beside it."""

    def down(self, **tables):
        """A payload with the core and a check-services line, a services dir holding tables (name: text), and a host
        whose installed core refuses any table with BAD in it."""
        p = self.with_core(self.payload("20261211T000001Z"))
        self.svc = os.path.join(self.tmp, "svc")
        os.makedirs(self.svc)
        for name, text in tables.items():
            put(os.path.join(self.svc, name), "w", text)
        os.makedirs(os.path.join(self.stc, "build"), exist_ok=True)
        binary = os.path.join(self.stc, "build", "core")
        put(binary, "w", "#!/bin/sh\nexit 0\n")
        os.chmod(binary, 0o755)
        p["map_text"] += f"build = phoenix_nest_mars:build/core\ncheck-services phoenix_nest_mars:build/core {self.svc}\n"
        h = self.host(p)
        h.state[fs.CORE_UNIT] = "failed"
        svc = self.svc

        def check(binary, cwd, directory):
            bad = [n for n in sorted(os.listdir(svc)) if n.endswith(".json") and "BAD" in open(os.path.join(svc, n)).read()]
            return (1, "".join(f"services: {n} refused: payload-mode pattern\n" for n in bad)) if bad else (0, "")
        h.check_services = check
        h.move_aside = lambda path, to: os.rename(path, to)    # the real ones run mv and cat through sudo
        h.read_root = lambda path: open(path, "rb").read()
        return p, h

    def read(self, name):
        with open(os.path.join(self.svc, name)) as fh:
            return fh.read()

    def test_a_refused_table_with_no_earlier_copy_refuses_before_anything_changes(self):
        p, h = self.down(**{"amateur.json": "BAD"})
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn("amateur.json is refused by the installed core and no amateur.json.bak-deploy-* earlier copy", out)
        self.assertEqual(h.calls, [], "nothing was stopped or started")
        self.assertEqual(self.read("amateur.json"), "BAD")

    def test_no_copy_accepted_fails_with_the_refused_table_back_in_place(self):
        p, h = self.down(**{"amateur.json": "BAD", "amateur.json.bak-deploy-20261201T000000Z": "BAD old"})
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 1, out)
        self.assertIn("no earlier deploy copy of", out)
        self.assertEqual(self.read("amateur.json"), "BAD")
        self.assertEqual(self.read("amateur.json.bak-deploy-20261201T000000Z"), "BAD old")

    def test_two_core_processes_still_refuse(self):
        p, h = self.down(**{"amateur.json": "good"})
        h.state[fs.CORE_UNIT] = "active"
        h.core_cmdlines = lambda: [list(h.argv), list(h.argv)]
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn("2 appliance-core processes run in", out)

class Keys(unittest.TestCase):
    """with_keys and conf_keys: a key = value file as gale-rx reads it (radio_mode.read_kv)."""

    def test_a_key_no_line_sets_is_added_and_every_other_line_kept(self):
        text = "# the station's own\ncat-port = /dev/x  # a note\n\naudio-source = rtp:a:b:lo\n"
        got = fs.with_keys(text, {"ale-link": "/bin/ale-link"})
        self.assertTrue(got.startswith(text))
        self.assertEqual(fs.conf_keys(got), {"cat-port": "/dev/x", "audio-source": "rtp:a:b:lo", "ale-link": "/bin/ale-link"})
        self.assertEqual(fs.with_keys(got, {"ale-link": "/bin/ale-link"}), got)  # a second run changes nothing

    def test_a_percent_t_value_is_the_station_users_runtime_dir(self):
        old = os.environ.get("XDG_RUNTIME_DIR")
        try:
            os.environ["XDG_RUNTIME_DIR"] = "/run/user/77"
            self.assertEqual(fs.runtime_value("%t/ale-scan.lag.json"), "/run/user/77/ale-scan.lag.json")
            del os.environ["XDG_RUNTIME_DIR"]
            self.assertEqual(fs.runtime_value("%t/x.json"), f"/run/user/{os.getuid()}/x.json")
        finally:
            if old is not None:
                os.environ["XDG_RUNTIME_DIR"] = old
        self.assertEqual(fs.runtime_value("/bin/ale-link"), "/bin/ale-link")

    def test_a_key_set_already_takes_the_value_in_its_first_line_and_later_lines_go(self):
        text = "ALE-LINK = /old  # was\ndecode = yes\nale-link=/older\n"
        got = fs.with_keys(text, {"ale-link": "/new"})
        self.assertEqual(got, "ale-link = /new\ndecode = yes\n")
        self.assertEqual(fs.conf_keys(text)["ale-link"], "/older")  # the last line wins, as read_kv reads it


class KeyLines(StationRun):
    """The map's key lines (docs/deploy-station.md, "The map"): --fresh sets gale-rx.conf's ale-link, keeps the old
    file beside it and in the backup, reads it back, and the controller must then read it set (ROADMAP stage 4:
    choice 6's ALE leg read "ale-link is not set in gale-rx.conf: this station makes no ALE link" on Gangleri)."""

    UTC = "20261201T000001Z"

    def payload(self, utc):
        p = super().payload(utc)
        self.conf = os.path.join(self.tmp, "rx", "gale-rx.conf")
        os.makedirs(os.path.dirname(self.conf), exist_ok=True)
        if not os.path.exists(self.conf):
            put(self.conf, "w", "cat-port = /dev/fake\naudio-source = rtp:a:b:lo\n")
            os.chmod(self.conf, 0o600)
        self.prog = os.path.join(self.tmp, "bin", "ale-link")
        p["map_text"] += f"local {self.conf}\nkey {self.conf} ale-link {self.prog}\n"
        return p

    def test_no_file_refuses_before_anything_changes(self):
        p = self.payload(self.UTC)
        os.unlink(self.conf)
        h = self.host(p)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"{self.conf} is not there: --fresh sets ale-link in the station's own file and never makes it", out)
        self.assertEqual(h.calls, [], "nothing was stopped or started")

class RemoteKeyLines(StationRun):
    """The Pi's PTT lead (Alex, 2026-12-01), the one allow-listed key in a remote station-only file
    (docs/deploy-station.md, "The DRAWS Pi"): --fresh edits it on the remote through the deploy's own sudo -n route,
    every other line left byte for byte, the old file kept beside it there, read back; only hashes and the two values
    come back to the station's backup. A remote that refuses sudo -n refuses the run before anything changes. The
    remote here is this host through sh -c, as test_deploy_station's is."""

    UTC = "20261201T000002Z"
    ENV = ("# the unit's own settings\nDRAWS_PORT=left\nRIG_MODEL=1022\nTX_ENABLE_FILE=/etc/draws-station/tx-enabled\n"
           "PTT_LEAD_MS=150\nPTT_TAIL_MS=100\n")

    def setUp(self):
        super().setUp()
        orig_login, orig_sudo = ds.Remote.login, ds.Remote.sudo
        ds.Remote.login = lambda self: ["sh", "-c"]
        ds.Remote.sudo = []
        self.addCleanup(setattr, ds.Remote, "login", orig_login)
        self.addCleanup(setattr, ds.Remote, "sudo", orig_sudo)

    def payload(self, utc):
        p = super().payload(utc)
        me, group = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name
        env = os.path.join(self.tmp, "upstream.env")
        put(env, "w", 'PIH=operator@pi.example.invalid\nPIO=""\n')
        self.pi_env = os.path.join(self.tmp, "pi", "etc", "station.env")
        os.makedirs(os.path.dirname(self.pi_env), exist_ok=True)
        if not os.path.exists(self.pi_env):
            put(self.pi_env, "w", self.ENV)
            os.chmod(self.pi_env, 0o640)
        p["map_text"] = p["map_text"].replace("\n", f"\nremote pi {env} PIH PIO\n", 1) + (
            f"present pi:{self.pi_env} {me}:{group} 0640\n"
            f"key pi:{self.pi_env} PTT_LEAD_MS 100\n")
        return p

    def test_a_remote_that_refuses_sudo_refuses_the_run_before_anything_changes(self):
        ds.Remote.sudo = ["sh", "-c", 'echo "sudo: a password is required" >&2; exit 1', "sudo"]
        p = self.payload(self.UTC)
        h = self.host(p)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"PTT_LEAD_MS in pi:{self.pi_env} cannot be set: remote pi: PTT_LEAD_MS in {self.pi_env}: "
                      "sudo: a password is required (the deploy writes there through sudo -n over ssh, and asks no one)", out)
        self.assertEqual(h.calls, [], "nothing was stopped or started")
        self.assertEqual(read_text(self.pi_env), self.ENV)

    def test_not_exactly_one_lead_line_refuses(self):
        p = self.payload(self.UTC)
        put(self.pi_env, "w", self.ENV + "PTT_LEAD_MS=200\n")
        h = self.host(p)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 2, out)
        self.assertIn("2 PTT_LEAD_MS= lines, not one", out)
        self.assertEqual(h.calls, [])


def read_text(path):
    with open(path) as fh:
        return fh.read()


class TimeSync(StationRun):
    """The station's time from the Pi (Alex, 2026-12-01; Tyr's route B): --fresh installs the map's package (chrony)
    where it is missing, through apt-get under sudo -n, and prints "chrony: installed" or "chrony: present"; a failed
    install fails the run before anything else changes. It writes the station's chrony bare file and the Pi's allow
    file (a bare file on the remote, through its sudo -n route, the old one kept beside it there), and restarts chrony
    here and on the Pi because their files changed after they started. The remote is this host through sh -c."""

    UTC = "20261201T000031Z"
    CONF = b"server 192.0.2.10 iburst prefer minpoll 2 maxpoll 4\n"
    ALLOW = b"allow 192.0.2.0/24\n"

    def setUp(self):
        super().setUp()
        orig_login, orig_sudo, orig_restart = ds.Remote.login, ds.Remote.sudo, ds.Remote.restart
        ds.Remote.login = lambda self: ["sh", "-c"]
        ds.Remote.sudo = []
        self.pi_restarts = []
        orig_run = ds.Remote.run
        self.pi_calls = []
        def run(rem, words, data=None):
            if words[0] == "systemctl":
                self.pi_calls.append(words[1:3])
                return subprocess.CompletedProcess(words, 0, b"ActiveState=active\nResult=success\n", b"")
            return orig_run(rem, words, data)
        ds.Remote.run = run
        self.addCleanup(setattr, ds.Remote, "run", orig_run)
        def restart(rem, unit):  # the Pi's systemctl restart, faked: the unit starts again now
            self.pi_restarts.append(unit)
            self.h.started[f"pi:{unit}"] = time.time()
            rem.cache = None
        ds.Remote.restart = restart
        self.addCleanup(setattr, ds.Remote, "login", orig_login)
        self.addCleanup(setattr, ds.Remote, "sudo", orig_sudo)
        self.addCleanup(setattr, ds.Remote, "restart", orig_restart)

    def payload(self, utc):
        p = super().payload(utc)
        me, group = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name
        env = os.path.join(self.tmp, "upstream.env")
        put(env, "w", 'PIH=operator@pi.example.invalid\nPIO=""\n')
        self.conf = os.path.join(self.tmp, "etc", "chrony", "conf.d", "greybeard-timesync.conf")
        self.allow = os.path.join(self.tmp, "pi", "chrony", "conf.d", "station-lan.conf")
        p["map_text"] = p["map_text"].replace("\n", f"\nremote pi {env} PIH PIO\n", 1) + (
            "package chrony\n"
            f"bare {self.conf} chrony/timesync.conf {me}:{group} 0644\n"
            f"unit system chrony.service {self.conf}\n"
            f"bare pi:{self.allow} pi/chrony-allow.conf {me}:{group} 0644\n"
            f"unit system pi:chrony.service pi:{self.allow}\n")
        p["files"]["chrony/timesync.conf"] = base64.b64encode(self.CONF).decode()
        p["files"]["pi/chrony-allow.conf"] = base64.b64encode(self.ALLOW).decode()
        return p

    def host(self, p, have=True, refuse=None):
        h = super().host(p)
        h.state.update({"chrony.service": "active", "pi:chrony.service": "active"})
        h.installs, h.have = [], have

        def installed(name):
            return h.have

        def install(name):
            h.installs.append(name)
            if refuse:
                raise fs.Failed(f"{name}: apt-get install failed: exit 100: {refuse}")
            h.have = True
            h.state["chrony.service"] = "active"
            h.started["chrony.service"] = time.time() - 5  # apt starts it, before --fresh writes its file
        h.package_installed, h.install_package = installed, install
        self.h = h
        return h

    def test_a_failed_install_fails_the_run_before_anything_else_changes(self):
        p = self.payload(self.UTC)
        h = self.host(p, have=False, refuse="E: Unable to locate package chrony")
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAILED step: chrony: apt-get install failed: exit 100: E: Unable to locate package chrony", out)
        self.assertEqual(h.calls, [], "the core was not stopped, nothing restarted")
        self.assertFalse(os.path.exists(self.conf))
        self.assertFalse(os.path.exists(self.allow))
        self.assertNotIn("BACKED UP", out)

    def test_the_dry_run_installs_nothing(self):
        p = self.payload(self.UTC)
        p["dry"] = True
        h = self.host(p, have=False)
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 0, out)
        self.assertEqual(h.installs, [])
        self.assertIn("PLAN chrony: install it", out)

GOOD_TX_MOUNT = (b"[Unit]\nDescription=RAM for outgoing audio\n[Mount]\nWhat=tmpfs\nWhere=/run/greybeard/tx\nType=tmpfs\n"
                 b"Options=size=64M,mode=0700,uid=1001,gid=1001,nosuid,nodev,noexec\n[Install]\nWantedBy=multi-user.target\n")


class TxRamChecks(unittest.TestCase):
    """Outgoing audio in RAM (issue #98): on saga, --fresh refuses a mount unit for the RAM outbox that is not a capped,
    private tmpfs at /run/greybeard/tx, and a gale-key.conf whose outbox or keyed-dir is not in it."""

    def setUp(self):
        isolate_station_files(self)

    def test_the_stations_form_passes(self):
        self.assertEqual(fs.tx_mount_problems(GOOD_TX_MOUNT), [])
        self.assertEqual(fs.tx_mount_problems(GOOD_TX_MOUNT.replace(b"size=64M", b"size=262144k")), [])

    def test_each_refusal(self):
        for old, new, why in ((b"size=64M", b"size=512M", "size must be 16M to 256M"),
                              (b"size=64M", b"size=1G", "size must be 16M to 256M"),
                              (b"size=64M", b"size=50%", "size=N with K, M or G"),
                              (b"size=64M,", b"", "size=N with K, M or G"),
                              (b"mode=0700", b"mode=0755", "mode=0700"),
                              (b"uid=1001", b"uid=user", "uid= and gid= as numbers"),
                              (b"uid=1001", b"uid=0", "not root"),
                              (b",noexec", b"", "noexec"),
                              (b"Where=/run/greybeard/tx", b"Where=/srv/greybeard-store", "Where must be /run/greybeard/tx"),
                              (b"What=tmpfs", b"What=/dev/sda1", "What must be tmpfs"),
                              (b"WantedBy=multi-user.target", b"", "WantedBy must be multi-user.target")):
            with self.subTest(new=new):
                got = fs.tx_mount_problems(GOOD_TX_MOUNT.replace(old, new))
                self.assertTrue(any(why in g for g in got), got)
                self.assertFalse(any("1001" in g for g in got), "no value is echoed")

    def test_gale_key_conf_keys_in_ram(self):
        good = b"ptt-line = rts\noutbox = /run/greybeard/tx\nkeyed-dir = /run/greybeard/tx/keyed\n"
        self.assertEqual(fs.gale_key_tx_problems(good), [])
        self.assertEqual(len(fs.gale_key_tx_problems(good.replace(b"outbox = /run/greybeard/tx",
                                                                  b"outbox = /srv/greybeard-store/x/outbox"))), 1)
        self.assertEqual(len(fs.gale_key_tx_problems(good.replace(b"keyed-dir = /run/greybeard/tx/keyed\n", b""))), 1)
        self.assertEqual(len(fs.gale_key_tx_problems(good.replace(b"/run/greybeard/tx/keyed",
                                                                  b"/run/greybeard/tx/../x"))), 1)

    def test_the_maps_place_the_mount_and_enable_it(self):
        for n, home in (("gangleri.map", "/home/stationa"), ("har.map", "/home/stationb")):
            with self.subTest(map=n):
                m = ds.parse_map(ds.load_map(os.path.join(EXAMPLE, "deploy", "stations", n), CONFIG), home, n)
                bare = {e["src"]: e for e in m["entries"] if e["kind"] == "bare"}
                e = bare[fs.TX_MOUNT_BARE]
                self.assertEqual((e["run"], e["owner"], e["mode"]),
                                 (fs.SYSTEM_UNIT_DIR + fs.TX_MOUNT_UNIT, "root", 0o644))
                self.assertIn(fs.TX_MOUNT_UNIT, [u["unit"] for u in m["enabled"]])
                # enabled before the units that write in it
                order = [u["unit"] for u in m["enabled"]]
                appa = next(u for u in order if u.startswith("gale-appa-tx"))
                self.assertLess(order.index(fs.TX_MOUNT_UNIT), order.index(appa))


class TxRamRun(StationRun):
    """Step 6 (issue #98): the RAM outbox's mount unit, a bare file, is written; systemd reads it again; a mount not
    yet mounted is enabled and started at once, and one mounted is remounted at its new size (reload), before the
    deploy and the restarts of the units that write in it. Written as before when it is the same: nothing is called."""

    UTC = "20261202T000041Z"

    def setUp(self):
        super().setUp()
        self.units = os.path.join(self.tmp, "etc-systemd-system") + "/"
        orig = fs.SYSTEM_UNIT_DIR
        fs.SYSTEM_UNIT_DIR = self.units
        self.addCleanup(setattr, fs, "SYSTEM_UNIT_DIR", orig)
        # the deploy's own enable line asks this host's systemd: the mount reads enabled and active there, as it does
        # once step 6 has started it, so the deploy has nothing to enable
        orig_state = ds.unit_state
        ds.unit_state = lambda scope, unit: ("enabled", "active") if unit == fs.TX_MOUNT_UNIT else orig_state(scope, unit)
        self.addCleanup(setattr, ds, "unit_state", orig_state)

    def payload(self, utc):
        p = super().payload(utc)
        me, group = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name
        self.mount = self.units + fs.TX_MOUNT_UNIT
        p["map_text"] += (f"bare {self.mount} {fs.TX_MOUNT_BARE} {me}:{group} 0644\n"
                          f"enable system {fs.TX_MOUNT_UNIT}\n")
        p["files"][fs.TX_MOUNT_BARE] = base64.b64encode(GOOD_TX_MOUNT).decode()
        return p

    def test_a_mount_that_does_not_come_up_fails_the_run(self):
        p = self.payload(self.UTC)
        h = self.host(p)
        orig = h.systemctl

        def no_mount(scope, *args, check=True):
            if args[:2] == ("enable", "--now"):
                h.calls.append(args)
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return orig(scope, *args, check=check)
        h.systemctl = no_mount
        rc, out = self.run_station(p, h)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"{fs.TX_MOUNT_UNIT} does not read active after it was enabled and started", out)


class StaleUnits(StationRun):
    """After the deploy, --fresh restarts every running unit the map's unit lines say runs from a file changed
    after its start: verify's own data (2026-11-30: choice 6 stopped at T2, "DIFF tools/services.py: changed
    after ale-lqa.service started: restart ale-lqa.service"; --fresh restarted only the core, gale-rx and the
    keyers). In the fake, B changes tools/gale_rx.py and leaves tools/deploy_station.py as A had it."""

    UNITS = ("run greybeard-ale:tools/deploy_station.py\n"
             "unit system gale-rx.service greybeard-ale:tools/gale_rx.py\n"
             "unit system gale-key-approver.service greybeard-ale:tools/gale_rx.py\n"
             "unit system gale-key.service greybeard-ale:tools/gale_rx.py\n"
             "unit user ale-lqa.service greybeard-ale:tools/gale_rx.py greybeard-ale:tools/deploy_station.py\n"
             "unit user gps-pps.service greybeard-ale:tools/deploy_station.py\n"
             "unit user ale-engine.service greybeard-ale:tools/gale_rx.py\n"
             "job system gale-roundtrip.service greybeard-ale:tools/gale_rx.py\n")

    def stale_run(self, utc, units=None, core=False, active=(), refuse=None, built=()):
        p = self.payload(utc)
        if core:
            p = self.with_core(p)
        p["map_text"] += units or self.UNITS
        h = self.host(p)
        for u in ("ale-lqa.service", "gps-pps.service", *fs.KEYER_UNITS, *active):
            h.state[u] = "active"
        h.refuse.update(refuse or {})
        h.state["ale-engine.service"] = "failed"        # a unit that is down: verify names it; never started here
        h.state["gale-roundtrip.service"] = "inactive"  # an on-demand job: it reads its files when it starts
        old = time.time() - 7200  # every checkout file as it was before the units started
        for root, _, names in os.walk(self.st):
            if "/.git" not in root + "/":
                for n in names:
                    os.utime(os.path.join(root, n), (old, old))
        for rel in built:  # a file the deploy's build just wrote (after the units started)
            os.makedirs(os.path.dirname(os.path.join(self.st, rel)), exist_ok=True)
            with open(os.path.join(self.st, rel), "w") as fh:
                fh.write("built\n")
        rc, out = self.run_station(p, h)
        return rc, out, h, [u for verb, *rest in h.calls if verb == "restart" for u in rest[-1:]]

    def test_a_unit_that_systemd_dropped_from_memory(self):
        """A keyer that is stopped and disabled since the start of the computer: reset-failed fails with "not loaded",
        and the unit is started. A failed reset-failed in any other state stops the setup."""
        for state, stops in (("inactive", False), ("active", True), ("failed", True)):
            with self.subTest(state=state):
                p = self.payload("20261229T100000Z")
                h = self.host(p)
                unit = "gale-key-approver.service"
                h.state[unit] = state
                h.dropped = {unit}
                said = []
                if stops:
                    with self.assertRaises(fs.Failed):
                        fs.restart_unit(h, "system", unit, said.append)
                    self.assertNotIn(("restart", unit), h.calls)
                else:
                    fs.restart_unit(h, "system", unit, said.append)
                    self.assertEqual(h.calls[-2:], [("reset-failed", unit), ("restart", unit)])
                    self.assertEqual(said, [])

    # Gangleri's scanner line, as deploy/stations/gangleri.map gives it: its build is build/ale-scan.
    SCAN_LINE = ("build =  greybeard-ale:build/ale-scan\nunit user ale-scan.service greybeard-ale:build/ale-scan "
                 "greybeard-ale:tools/deploy_station.py\n")

    def wwv_off_file(self):
        return os.path.join(self.st, "local", "scan", "wwv-off")

    def wwv_already_on(self):
        """WWV on already: no wwv-off file in the scanner's checkout."""
        if os.path.exists(self.wwv_off_file()):
            os.unlink(self.wwv_off_file())

    def wwv_off_by_fresh(self, text=None):
        """WWV off, as an earlier --fresh left it (its text), or as an operator's own file (any other text)."""
        os.makedirs(os.path.dirname(self.wwv_off_file()), exist_ok=True)
        with open(self.wwv_off_file(), "w") as fh:
            fh.write(fs.WWV_OFF_TEXT if text is None else text)

    def built_before(self):
        os.makedirs(os.path.join(self.st, "build"), exist_ok=True)
        with open(os.path.join(self.st, "build", "ale-scan"), "w") as fh:  # built before the scanner started
            fh.write("built earlier\n")

    def scan_run(self, utc, state="scan", after="scan", running=True, source=None, built=(), refuse=None, line=None):
        """stale_run with Gangleri's scanner: its state now and after a (re)start, whether it runs, and sdrplay's."""
        orig = self.host

        def host(p):
            h = orig(p)
            h.scan.update(state=state, after=after)
            h.state["ale-scan.service"] = "active" if running else "inactive"
            if source is not None:
                h.state[fs.SCAN_SOURCE[1]] = source
            return h
        self.host = host
        live = os.path.join(self.tmp, "wwv_live")  # the program the launcher runs for the clock
        with open(live, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(live, 0o755)
        try:
            with mock.patch.object(fs, "WWV_LIVE", live):
                return self.stale_run(utc, units=self.UNITS + (line or self.SCAN_LINE), built=built, refuse=refuse)
        finally:
            self.host = orig

    def test_the_scanner_wait_is_sixty_seconds_measured_not_sixty_reads(self):
        """#203 item 7: a scan_status read that takes seconds must not stretch the 60 s the failure names."""
        self.built_before()
        self.wwv_already_on()
        orig = self.host

        def host(p):
            h = orig(p)
            h.read_s = 5.0
            self.slow = h
            return h
        self.host = host
        try:
            rc, out, h, restarts = self.scan_run("20261130T000035Z", state="wwv", after="wwv")
        finally:
            self.host = orig
        self.assertEqual(rc, 1, out)
        self.assertLessEqual(self.slow.now, fs.SCAN_WAIT_S + 15, "the wait ended at the 60 s cap, measured")
        self.assertLess(self.slow.reads, 20, "about a dozen 5 s reads, not 60 passes")

    # The scanner's line with a file other than its build that this deploy changed (the fixture's B changes
    # tools/gale_rx.py), as Gangleri's ale_scan_gangleri.sh changed on 2026-12-01.
    STALE_SCAN_LINE = ("build =  greybeard-ale:build/ale-scan\nunit user ale-scan.service greybeard-ale:build/ale-scan "
                       "greybeard-ale:tools/gale_rx.py\n")

    def test_verify_and_fresh_read_the_same_check(self):
        """deploy_station.verify's unit check is deploy_station.unit_check, which --fresh calls: one rule."""
        u = {"scope": "user", "unit": "x.service", "job": False, "files": [os.path.join(self.st, "tools", "gale_rx.py")]}
        now = time.time()
        os.utime(u["files"][0], (now, now))
        self.assertEqual(ds.unit_check(u, lambda *a: ("active", now - 60))[0:3], ("running", "active", now - 60))
        self.assertEqual(len(ds.unit_check(u, lambda *a: ("active", now - 60))[3]), 1)
        self.assertEqual(ds.unit_check(u, lambda *a: ("active", now + 5))[3], [])
        self.assertEqual(ds.unit_check(u, lambda *a: ("failed", now - 60))[0], "down")
        self.assertEqual(ds.unit_check(dict(u, job=True), lambda *a: ("inactive", now - 60))[0], "idle")
        self.assertEqual(ds.unit_check(u, lambda *a: None)[0], "unasked")


class ScannerLauncherRun(StationRun):
    """Alex, 2026-12-03: --fresh restarts the scanner when its launcher changed, as when its build changed. Its
    launcher, scripts/ale_scan_gangleri.sh, is a tracked `run` file, in A as the scanner started with it.
    StaleUnits's fixture and helpers otherwise: B changes tools/gale_rx.py. No tests of its own."""

    LAUNCHER = "scripts/ale_scan_gangleri.sh"
    A_FILES = {LAUNCHER: "# launcher, A\n"}
    UNITS = StaleUnits.UNITS
    stale_run = StaleUnits.stale_run
    scan_run = StaleUnits.scan_run
    built_before = StaleUnits.built_before
    wwv_off_file = StaleUnits.wwv_off_file
    wwv_already_on = StaleUnits.wwv_already_on
    wwv_off_by_fresh = StaleUnits.wwv_off_by_fresh

    # Gangleri's scanner line with its launcher, a `run` file, as deploy/stations/gangleri.map gives it.
    LAUNCHER_SCAN_LINE = ("build =  greybeard-ale:build/ale-scan\nrun greybeard-ale:scripts/ale_scan_gangleri.sh\n"
                          "unit user ale-scan.service "
                          "greybeard-ale:scripts/ale_scan_gangleri.sh greybeard-ale:build/ale-scan "
                          "greybeard-ale:tools/deploy_station.py\n")
    # ... and with a file other than its build and launcher that this deploy changed (the fixture's B changes
    # tools/gale_rx.py).
    LAUNCHER_STALE_SCAN_LINE = ("build =  greybeard-ale:build/ale-scan\nrun greybeard-ale:scripts/ale_scan_gangleri.sh\n"
                                "unit user ale-scan.service "
                                "greybeard-ale:scripts/ale_scan_gangleri.sh greybeard-ale:build/ale-scan "
                                "greybeard-ale:tools/gale_rx.py\n")


class ScannerLauncherChanged(ScannerLauncherRun):
    """ScannerLauncher with B changing the launcher: the deploy installs it after the scanner started (2026-12-03:
    T2's verify named it, "restart ale-scan.service")."""

    B_FILES = {ScannerLauncherRun.LAUNCHER: "# launcher, B\n"}

class SelfAddresses(unittest.TestCase):
    def validate(self, own=b"LOCAL", peer=b"REMOTE", row="REMOTE,,"):
        table = b'{"service":"alpha","worked":true,"keying":{"identity_file":"own.txt"}}'
        local = {"services/alpha.json": table, "identity/own.txt": own}
        m = {"entries": [{"kind": "bare", "src": path} for path in local]}
        local.update({"core.argv": f"--station LOCAL --db-dir {fs.STORE_ROOT}/greybeard-ale/gangleri/db --api-port 1".encode(),
                      "book.csv": f"service,call,name,ale\nalpha,{row}\n".encode(),
                      "core-channels.csv": b"name,service\n", "core-settings.conf": b""})
        sets = {"gangleri": local, "har": {"services/alpha.json": table, "identity/own.txt": peer}}
        return fs.validate("gangleri", m, sets, lambda repo, src: b"")

    def test_rule_12(self):
        self.validate(own=b"LOCAL\nL")
        self.validate(own=b"L\nlocal@ # second")
        with self.assertRaisesRegex(fs.Refused, "rule 12"):
            self.validate(own=b"L")

    def test_peer_call_or_name(self):
        self.validate(peer=b"REMOTE\nR", row="REMOTE,,R")
        self.validate(peer=b"R\nREMOTE", row="REMOTE,,R")
        self.validate(peer=b"R\nREMOTE", row=",REMOTE,REMOTE")
        with self.assertRaisesRegex(fs.Refused, "book.csv"):
            self.validate(peer=b"R")

    def test_unknown_peer_ale(self):
        with self.assertRaisesRegex(fs.Refused, "book.csv"):
            self.validate(row="REMOTE,,LOCAL")


class AleTable(unittest.TestCase):
    """--fresh refuses before it changes anything when a worked table that offers the ale waveform does not list
    ale in automatic_modes: the ALE ANSWER step would have nothing to grant (Alex, 2026-11-30)."""

    def causes(self, modes):
        with open(os.path.join(os.path.dirname(HERE), "plans", "services", "amateur.json")) as fh:
            t = json.load(fh)
        t["messages"]["automatic_modes"] = modes
        sets = {"gangleri": {"services/amateur.json": json.dumps(t).encode()}, "har": {}}
        with self.assertRaises(fs.Refused) as cm:
            fs.validate("gangleri", {"entries": []}, sets, lambda repo, src: b"")
        return str(cm.exception)

    def test_a_table_without_ale_refuses(self):
        self.assertIn("services/amateur.json: automatic_modes has no ale", self.causes([]))

    def test_the_repo_table_lists_ale(self):
        self.assertNotIn("automatic_modes has no ale", self.causes(["ale"]))


class IdleCpuArgv(unittest.TestCase):
    """--fresh refuses before it sends anything when the map places health/idle-cpu.json and core.argv gives no
    --idle-cpu-file, or one that is not the file the greybeard-health unit writes under the station user's home.
    Made-up home and call only."""

    HOME = "/home/op"
    WANT = "/home/op/.local/state/greybeard-health/idle-cpu.json"

    def setUp(self):
        isolate_station_files(self)
        path = os.path.join(EXAMPLE, "deploy", "stations", "gangleri.map")
        self.m = ds.parse_map(ds.load_map(path, CONFIG), "/nonexistent-home", "gangleri.map")
        with open(os.path.join(fs.REPO, fs.HEALTH_UNIT), "rb") as fh:
            unit = fh.read()
        self.blob = lambda repo, src: unit if (repo, src) == (fs.DEPLOY_REPO, fs.HEALTH_UNIT) else None

    def argv(self, *extra):
        return [self.HOME + "/phoenix_nest_mars/build/appliance-core", "--station", "AA1AAA", *extra]

    def problems(self, argv, m=None):
        return fs.idle_cpu_argv_problems(self.m if m is None else m, argv, self.blob)

    def test_the_unit_writes_the_file_the_check_wants(self):
        self.assertIn(b"--idle-cpu-output %h/.local/state/greybeard-health/idle-cpu.json", self.blob(fs.DEPLOY_REPO, fs.HEALTH_UNIT))

    def test_a_missing_flag_refuses_naming_the_fix(self):
        got = self.problems(self.argv())
        self.assertEqual(len(got), 1, got)
        self.assertIn("core.argv gives no --idle-cpu-file", got[0])
        self.assertIn(f"add `--idle-cpu-file {self.WANT}`", got[0])

    def test_a_wrong_path_refuses_naming_the_fix(self):
        for bad in (("--idle-cpu-file", "/home/other/.local/state/greybeard-health/idle-cpu.json"),
                    ("--idle-cpu-file", "/srv/greybeard-store/idle-cpu.json"),
                    ("--idle-cpu-file", self.WANT, "--idle-cpu-file", self.WANT)):
            with self.subTest(bad=bad):
                got = self.problems(self.argv(*bad))
                self.assertEqual(len(got), 1, got)
                self.assertIn("core.argv's --idle-cpu-file is not " + self.WANT, got[0])
                self.assertIn(f"give `--idle-cpu-file {self.WANT}` once", got[0])

    def test_the_right_path_is_accepted(self):
        self.assertEqual(self.problems(self.argv("--idle-cpu-file", self.WANT)), [])
        self.assertEqual(self.problems(self.argv("--idle-cpu-file=" + self.WANT)), [])

    def test_a_map_with_no_idle_cpu_bare_line_is_unaffected(self):
        m = dict(self.m, entries=[e for e in self.m["entries"] if e.get("src") != fs.IDLE_CPU_BARE])
        self.assertEqual(self.problems(self.argv(), m), [])
        self.assertEqual(self.problems(self.argv("--idle-cpu-file", "/elsewhere"), m), [])

    def test_validate_takes_the_launcher_order(self):
        """Gangleri's core.argv gives --idle-cpu-file after --health-file, where the launcher adds it."""
        self.assertEqual(self.problems(self.argv("--health-file", "/srv/s/h.json", "--idle-cpu-file", self.WANT)), [])

    def test_validate_refuses_before_anything_is_sent(self):
        argv = " ".join(self.argv()).encode()
        with self.assertRaises(fs.Refused) as cm:
            fs.validate("gangleri", self.m, {"gangleri": {"core.argv": argv}, "har": {}}, self.blob)
        self.assertIn("core.argv gives no --idle-cpu-file", str(cm.exception))
        argv = " ".join(self.argv("--idle-cpu-file", self.WANT)).encode()
        with self.assertRaises(fs.Refused) as cm:
            fs.validate("gangleri", self.m, {"gangleri": {"core.argv": argv}, "har": {}}, self.blob)
        self.assertNotIn("idle-cpu-file", str(cm.exception))


RENDER_LAUNCHER = r'''
S=$1
eval "$(sed -n '/^q() /p' "$S")"
eval "$(sed -n '/^hp() {/,/^}/p' "$S")"
a=$(grep -n '^store_probe_fns() {' "$S" | cut -d: -f1)
b=$(grep -n '^core_conf_default() {' "$S" | cut -d: -f1)
eval "$(sed -n "${a},$((b-1))p" "$S")"
core_launch
'''


class LauncherCoreArgs(unittest.TestCase):
    """--fresh adds the options core.argv gives and the running core lacks to the launcher install_core.sh writes,
    on its RADIO=(...) line, and changes nothing else; any other difference refuses. The launcher is rendered from
    scripts/install_core.sh's core_launch, with made-up values."""

    HOME = "/home/op"
    IDLE = "/home/op/.local/state/greybeard-health/idle-cpu.json"

    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, RUSER="op", PROG="install_core", COMMIT="0" * 40, DATA="/home/op/greybeard-ale/local",
                   CORE_DB="/srv/s/greybeard-ale/t/core", CORE_OUTBOX="/srv/s/greybeard-ale/t/core/outbox",
                   CORE_CAPS="/srv/s/greybeard-ale/t/captures", CORE_STORE_MOUNT="/srv/s",
                   WEB_ARGS="--web-port 4101 --web-root /home/op/w",
                   RADIO_ARGS="--store-root /srv/s --lqa-db '/srv/s/lqa/lqa db.sqlite' --health-file /srv/s/health/health.json",
                   SIS_ARGS="--link controller --controller-socket /run/gale-rx/control.sock --controller-sis-dir /run/gale-rx",
                   SIS_REFUSED="", LIB="/home/op/.local/lib/greybeard-ale", CORE_ID_GUARD="1", CORE_PORT="4100",
                   OPT_CONTROL="/run/ale-scan/control.sock", BIN="/home/op/.local/bin", ROOT="", RHOME="/home/op")
        r = subprocess.run(["bash", "-c", RENDER_LAUNCHER, "render", os.path.join(fs.REPO, "scripts", "install_core.sh")],
                           capture_output=True, env=env, check=True)
        cls.launcher = r.stdout
        # the line that launcher makes the core run, as bash expands it (ARGS: --config, FIXED, --station)
        cls.running = ["/home/op/.local/lib/greybeard-ale/appliance-core",
                       "--config", "/home/op/greybeard-ale/local/appliance.conf",
                       "--db-dir", "/srv/s/greybeard-ale/t/core", "--captures", "/srv/s/greybeard-ale/t/captures",
                       "--outbox", "/srv/s/greybeard-ale/t/core/outbox", "--api-port", "4100",
                       "--link-socket", "/run/ale-scan/control.sock", "--web-port", "4101", "--web-root", "/home/op/w",
                       "--store-root", "/srv/s", "--lqa-db", "/srv/s/lqa/lqa db.sqlite",
                       "--health-file", "/srv/s/health/health.json",
                       "--link", "controller", "--controller-socket", "/run/gale-rx/control.sock",
                       "--controller-sis-dir", "/run/gale-rx", "--station", "AA1AAA"]

    def with_idle(self):
        i = self.running.index("--health-file") + 2
        return self.running[:i] + ["--idle-cpu-file", self.IDLE] + self.running[i:]

    def bash_args(self, text):
        """The core's command line the launcher text builds, as bash expands it (its header and ARGS, run alone)."""
        head = text.split(b"\n# The places are fixed", 1)[0]
        prog = (head + b'\nCONF=$L/appliance.conf\nCORE=$LIB/appliance-core\n'
                + re.search(rb"(?ms)^FIXED=\(.*?\)\n", text).group(0)
                + re.search(rb"(?m)^if \[ \$\{#SIS\[@\]\} -gt 0 \].*\n", text).group(0)
                + b'STATION=AA1AAA\nARGS=(--config "$CONF" "${FIXED[@]}" --station "$STATION")\n'
                + b'printf "%s\\0" "$CORE" "${ARGS[@]}"\n')
        out = subprocess.run(["bash", "-c", prog.decode()], capture_output=True, check=True).stdout
        return out.decode().split("\0")[:-1]

    def test_the_rendered_launcher_runs_the_line_the_test_says(self):
        self.assertEqual(self.bash_args(self.launcher), self.running)

    def test_a_missing_option_is_added_and_nothing_else_changes(self):
        new, added = fs.launcher_core_update(self.launcher, self.running, self.with_idle())
        self.assertEqual(added, ["--idle-cpu-file"])
        old_lines, new_lines = self.launcher.split(b"\n"), new.split(b"\n")
        self.assertEqual(len(old_lines), len(new_lines))
        diff = [i for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
        self.assertEqual(len(diff), 1, "one line changes")
        self.assertTrue(old_lines[diff[0]].startswith(b"RADIO=("))
        self.assertEqual(new_lines[diff[0]], old_lines[diff[0]][:-1] + b" --idle-cpu-file " + self.IDLE.encode() + b")")
        # and the launcher now runs core.argv's line
        self.assertEqual(self.bash_args(new), self.with_idle())

    def test_already_matching_is_a_no_op(self):
        self.assertEqual(fs.launcher_core_update(self.launcher, self.running, self.running), (None, []))
        other_call = self.running[:-1] + ["BB2BBB"]
        self.assertEqual(fs.launcher_core_update(self.launcher, self.running, other_call), (None, []))

    def test_an_unrecognised_launcher_refuses(self):
        for old, new in ((b"\nRADIO=(", b"\nRADIOS=("), (b'"${RADIO[@]}")', b')'),
                         (b"\nRADIO=(", b"\nRADIO=(--x 1)\nRADIO=(")):
            with self.subTest(change=new):
                with self.assertRaises(fs.Refused) as cm:
                    fs.launcher_core_update(self.launcher.replace(old, new, 1), self.running, self.with_idle())
                self.assertNotIn(self.IDLE, str(cm.exception), "no value is echoed")

    def test_any_other_difference_refuses(self):
        moved = self.running[:-2] + ["--idle-cpu-file", self.IDLE] + self.running[-2:]
        changed = [("/srv/other" if t == "/srv/s" else t) for t in self.with_idle()]
        dropped = [t for t in self.with_idle() if t not in ("--lqa-db", "/srv/s/lqa/lqa db.sqlite")]
        for argv in (moved, changed, dropped):
            with self.subTest(argv=argv):
                with self.assertRaises(fs.Refused):
                    fs.launcher_core_update(self.launcher, self.running, argv)


def text(path):
    with open(path) as fh:
        return fh.read()


def quiet(fn, *a, **kw):
    """fn(*a, **kw) with its log's echo on stdout dropped (the log file keeps every line)."""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


class FakeSaga:
    """fresh_station.run and both_t2 on saga with every reach outward faked: ssh (ssh_out and the station's BOOT),
    the wrapper and T2 are recorded, never run; the bare files, their checks and the commits are stubbed."""

    def __init__(self, tc):
        gate = mock.patch.object(fs, "suite_checkout", return_value=False)
        gate.start()
        tc.addCleanup(gate.stop)
        config = mock.patch.object(ds, "station_config", return_value=CONFIG)
        config.start()
        tc.addCleanup(config.stop)
        isolate_station_files(tc)
        self.calls, self.tc = [], tc
        names = ("ssh_out", "read_bare", "validate", "t2_env", "mask_pairs", "payload", "checkout_head",
                 "deploy_commit", "core_commit", "subprocess", "saga_main_refusal", "refresh_saga_main")
        self.keep = {n: getattr(fs, n, None) for n in names}
        tc.addCleanup(lambda: [setattr(fs, n, v) for n, v in self.keep.items()])
        me = self

        def ssh_out(host, command):
            me.calls.append(("ssh", host, command))
            return 0, "inactive\ninactive\n"
        fs.ssh_out = ssh_out
        fs.read_bare = lambda source: {"gangleri": {"a": b"1"}, "har": {"b": b"2"}}
        fs.validate = lambda station, m, sets, blob: {"notes": []}
        fs.t2_env = lambda sets: {"GALE_RT_GANGLERI_ADDR": "QQ9GGG", "GALE_RT_HAR_ADDR": "QQ9HHH"}
        fs.mask_pairs = lambda sets, station: []
        fs.payload = lambda *a: {"station": a[0]}

        def checkout_head(m, repo_name, host):
            me.calls.append(("head", host, repo_name))
            return "1" * 40
        fs.checkout_head = checkout_head
        fs.saga_main_refusal = lambda repo, ref="HEAD", *, comparison=False: None
        fs.deploy_commit = lambda repo, head, map_name, **kwargs: ("2" * 40, b"bundle", False)

        def branch_commit(saga_git, head, branch=fs.CORE_BRANCH, repo=fs.CORE_REPO, sibling=None):
            digit = {fs.CORE_REPO: "3", fs.DRAWS_REPO: "4", fs.GUIDE_REPO: "5", fs.SUITE_REPO: "6"}[repo]
            return digit * 40, b"bundle", f"refs/heads/{branch}"
        fs.core_commit = branch_commit
        fs.refresh_saga_main = lambda *args: None

        class Proc:
            def __init__(self, argv, **kw):
                me.calls.append(("popen", argv[-2] if argv[0] == "ssh" else argv[0], argv))
                self.stdin, self.stdout = io.BytesIO(), iter([b"fresh: station side faked\n"])
                self.stdin.close = lambda: None

            def wait(self, timeout):
                tc.assertEqual(timeout, 60)
                return 0

        def run(argv, **kw):
            me.calls.append(("run", argv))
            return subprocess.CompletedProcess(argv, 0, "PASS T2\n", "")
        fs.subprocess = types.SimpleNamespace(SubprocessError=subprocess.SubprocessError, run=run, Popen=Proc, PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT,
                                              DEVNULL=subprocess.DEVNULL, CompletedProcess=subprocess.CompletedProcess)

    def runs(self):
        return [c[1] for c in self.calls if c[0] == "run"]


class SuiteSync(GitPair):
    def setUp(self):
        super().setUp()
        # The working repo plays GitHub (A -> B). Saga and the local station start at A.
        self.bare = os.path.join(self.tmp, "mars-suite.git")
        git(self.tmp, "clone", "-q", "--bare", self.st, self.bare)
        self.fake = FakeSaga(self)
        fs.refresh_saga_main = self.fake.keep["refresh_saga_main"]
        fs.checkout_head = lambda *args: self.a
        self.sent = {}
        fs.payload = lambda *args: self.sent
        stub_commit = fs.core_commit
        stub_run = fs.subprocess.run

        def commit(path, *args, **kwargs):
            fn = self.fake.keep["core_commit"] if path == self.bare else stub_commit
            return fn(path, *args, **kwargs)

        def run(argv, **kwargs):
            if argv[:2] == ["git", "-C"] and argv[2] in (self.bare, self.st):
                return subprocess.run(argv, **kwargs)
            return stub_run(argv, **kwargs)

        fs.core_commit = commit
        fs.subprocess.run = run

    def fresh(self, dry=False):
        with mock.patch.dict(fs.EXTRA_CHECKOUTS[fs.SUITE_REPO], saga=self.bare, github=self.saga):
            rc, log = quiet(fs.run, "gangleri", "/nowhere", dry, t2=["T2"], out_dir=self.tmp)
        self.assertEqual(git(self.bare, "for-each-ref", "refs/fresh"), "")
        return rc, text(log)

    def test_fast_forward_then_deploy_bundle(self):
        rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.b)
        c = self.sent["commits"][-1]
        self.assertEqual(c["repo"], fs.SUITE_REPO)
        fs.take_commit(self.st, c, "suite.bundle")
        fs.move_checkout(self.st, c["sha"])
        self.assertEqual(git(self.st, "rev-parse", "HEAD"), self.b)

    def test_divergence_stops_before_payload(self):
        local = git(self.bare, "commit-tree", "main^{tree}", "-p", self.a, "-m", "saga only")
        git(self.bare, "update-ref", fs.SAGA_MAIN, local, self.a)
        before = git(self.bare, "show-ref")
        rc, log = self.fresh()
        self.assertEqual(rc, 2, log)
        self.assertIn("mars-suite: cannot fast-forward saga main", log)
        self.assertEqual(git(self.bare, "show-ref"), before)
        self.assertFalse(self.sent)
        self.assertFalse(any(c[0] == "popen" for c in self.fake.calls))

    def test_dry_run_does_not_even_fetch(self):
        before = git(self.bare, "show-ref")
        rc, log = self.fresh(dry=True)
        self.assertEqual(rc, 0, log)
        self.assertIn("PLAN saga: fast-forward mars-suite main from GitHub main", log)
        self.assertEqual(git(self.bare, "show-ref"), before)
        self.assertNotEqual(fs.git_run(self.bare, "cat-file", "-e", self.b)[0], 0)
        self.assertEqual(self.sent["commits"][-1]["sha"], self.a)
        self.assertFalse(any(c[0] == "popen" for c in self.fake.calls))
        self.assertIn("No payload sent", log)


# ---- a fresh installed station (run_installed and its station side), against a stand-in of install.sh --fresh ------

STAND_IN = r"""#!/usr/bin/env bash
# stand-in of scripts/install.sh --fresh --station-files DIR [--screen monitor|none]
while (($#)); do
    case $1 in --fresh) ;; --station-files) D=$2; shift ;; --screen) S=$2; shift ;; *) exit 2 ;; esac
    shift
done
printf '%s\n' "$D" >"$HOME/private"
stat -c %a "$D" >"$HOME/private-mode"
(cd "$D" && find . -type f | sort) >"$HOME/private-files"
echo "screen=${S:-unset}"
echo "call QQ9CALL set from $D"
[ -z "${STAND_BREACH:-}" ] || echo "RECORDS BREACH: /srv/greybeard-store/x gone"
if [ "${STAND_RC:-0}" = 0 ] && [ -z "${STAND_NO_RECORD:-}" ]; then
    mkdir -p "$HOME/.local/state/marscom-install"
    echo record >"$HOME/.local/state/marscom-install/installed.record"
fi
exit "${STAND_RC:-0}"
"""


class InstalledHost(FakeHost):
    """FakeHost with an installed station's units."""

    def __init__(self, tmp):
        super().__init__(tmp, "QQ9CALL", ["core"], tmp, "unit")
        self.kiosk = "disabled"

    def show(self, scope, unit, *props):
        got = super().show(scope, unit, *props)
        if unit == fs.KIOSK_UNIT:
            got["UnitFileState"] = self.kiosk
        return got


class InstalledSide(unittest.TestCase):
    """The station side, run here with HOME in a temporary folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="installed-side.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.co = os.path.join(self.home, fs.STATION_CHECKOUT)
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(os.path.join(self.co, "scripts"))
        os.makedirs(self.run_dir)
        env = mock.patch.dict(os.environ, HOME=self.home, XDG_RUNTIME_DIR=self.run_dir)
        env.start()
        self.addCleanup(env.stop)
        git(self.tmp, "init", "-q", "-b", "main", self.co)
        self.install_sh = os.path.join(self.co, "scripts", "install.sh")
        put(self.install_sh, "w", "# no fresh mode\n")
        git(self.co, "add", "-A")
        git(self.co, "commit", "-q", "-m", "A")
        self.a = git(self.co, "rev-parse", "HEAD")
        put(self.install_sh, "w", STAND_IN)
        git(self.co, "commit", "-q", "-a", "-m", "B")
        self.b = git(self.co, "rev-parse", "HEAD")
        git(self.co, "checkout", "-q", "--detach", self.a)
        self.host = InstalledHost(self.tmp)

    def payload(self, phase="install", files=None, **more):
        files = {"appliance.conf": b"station = QQ9CALL\n", "identity/amateur/own_address.txt": b"QQ9CALL\n",
                 "radios.json": b'{"radios": []}'} if files is None else files
        return dict({"station": "fake", "phase": phase, "utc": "20261226T000000Z", "port": 4100, "pin": self.b,
                     "url": "/nonexistent", "screen": None, "mask": [["QQ9CALL", "<call>"]],
                     "files": {r: base64.b64encode(d).decode() for r, d in files.items()}}, **more)

    def go(self, p, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, **env):
            rc = fs.installed_main(p, out, ds, self.host)
        return rc, out.getvalue()

    def read(self, name):
        with open(os.path.join(self.home, name)) as fh:
            return fh.read().strip()

    def head(self):
        return git(self.co, "rev-parse", "HEAD")

    def assert_files_removed(self):
        self.assertFalse(os.path.lexists(self.read("private")))
        self.assertEqual(os.listdir(self.run_dir), [])

    def test_a_pass_moves_the_checkout_runs_the_installer_and_removes_the_files(self):
        rc, out = self.go(self.payload())
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.head(), self.b)
        self.assertEqual(self.read("private-mode"), "700")
        self.assertIn("./identity/amateur/own_address.txt", self.read("private-files"))
        self.assertNotIn("QQ9CALL", out)
        self.assertIn("installed.record written by this run", out)
        self.assertIn("screen=unset", out)
        self.assertIn(fs.MARKS, out)
        self.assert_files_removed()

    def test_a_monitor_screen_is_kept(self):
        self.host.kiosk = "enabled"
        rc, out = self.go(self.payload())
        self.assertIn("screen=monitor", out)
        rc, out = self.go(self.payload(screen="none"))
        self.assertIn("screen=none", out)

    def test_tracked_edits_refuse_before_anything_moves(self):
        put(self.install_sh, "a", "# edited\n")
        rc, out = self.go(self.payload())
        self.assertEqual(rc, 2, out)
        self.assertIn("changes to tracked files", out)
        self.assertEqual(self.head(), self.a)
        self.assertFalse(os.path.exists(os.path.join(self.home, "private")))

    def test_a_pin_without_a_fresh_mode_refuses(self):
        rc, out = self.go(self.payload(pin=self.a))
        self.assertEqual(rc, 2, out)
        self.assertIn("has no --fresh", out)
        self.assertEqual(self.head(), self.a)

    def test_the_installers_refusal_puts_the_checkout_back(self):
        rc, out = self.go(self.payload(), STAND_RC="2")
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.head(), self.a)
        self.assert_files_removed()

    def test_a_failed_step_a_breach_and_a_missing_record_fail(self):
        for env, why in (({"STAND_RC": "1"}, "exit 1"), ({"STAND_BREACH": "1"}, "records breach"),
                         ({"STAND_NO_RECORD": "1"}, "installed.record")):
            with self.subTest(env=env):
                record = os.path.join(self.home, fs.INSTALL_RECORD)
                if os.path.exists(record):
                    os.remove(record)
                rc, out = self.go(self.payload(), **env)
                self.assertEqual(rc, 1, out)
                self.assertIn(why, out)
                self.assertNotIn(fs.MARKS, out)
                self.assert_files_removed()

    def test_an_unsafe_name_is_refused_and_nothing_stays(self):
        rc, out = self.go(self.payload(files={"../x": b"1"}))
        self.assertEqual(rc, 2, out)
        self.assertEqual(os.listdir(self.run_dir), [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x")))

    def post(self, files=None, before=None, t0=None, **host):
        self.host.state.update(host)
        before = fs.unit_marks(self.host, fs.UNTOUCHED_UNITS) if before is None else before
        marks = {"before": before, "t0": time.time() if t0 is None else t0}
        return self.go(self.payload("post", files=files, marks=marks))

    def ship_amateur(self):
        """The shipped amateur tables in the stand-in checkout: {role: [NAME]} of its channel table."""
        for rel in ("services/amateur.json", "channels/amateur.json"):
            dest = os.path.join(self.co, "plans", rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy(os.path.join(os.path.dirname(HERE), "plans", rel), dest)
        with open(os.path.join(self.co, "plans", "channels", "amateur.json"), "rb") as fh:
            rows = json.load(fh)["channels"]
        return {role: [c["label"].upper() for c in rows if c.get("ale_role") == role] for role in fs.ROLES}

class InstalledSaga(unittest.TestCase):
    """run_installed on saga: every reach outward faked."""

    def setUp(self):
        import station_read
        self.sr = station_read
        self.tmp = tempfile.mkdtemp(prefix="installed-saga.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.values = os.path.join(self.tmp, "values")
        for station, call, node in (("har", "QQ9SECRET", "0x0000102"), ("gangleri", "QQ9OTHER", "0x0000101")):
            folder = os.path.join(self.values, station, "identity", "amateur")
            os.makedirs(folder)
            put(os.path.join(folder, "own_address.txt"), "w", call + "\n")
            put(os.path.join(folder, "own_5066_address.txt"), "w", node + "\n")
        put(os.path.join(self.values, "har", "book.csv"), "w", "name,service\nQQ9PEER,amateur\n")
        self.calls, self.sent, self.ok, self.rc = [], [], True, {"install": 0, "post": 0}
        self.busy = "inactive\ninactive\n"

        def send(log, station, p, repo, ssh_host=None):
            self.calls.append(p["phase"])
            self.sent.append(p)
            log(f"[{station}] QQ9SECRET and QQ9PEER")
            return self.rc[p["phase"]], {"before": {}, "t0": 0}

        def state(station, run):
            self.calls.append("state")
            return {"installed": True, "ok": self.ok, "commit": "a" * 40, "reason": "judged"}

        def t2(log, env, t2dir, station=None, repo=None, t2=None, sets=None):
            self.calls.append(("t2", station))
            return 3 if self.rc.get("t2") else 0

        for target, name, value in (
                (station_read, "index_release", lambda ref="main": ({}, {"mARScom-station": "c" * 40})),
                (station_read, "install_state", state), (fs, "send_station", send), (fs, "run_t2", t2),
                (fs, "ssh_out", lambda host, cmd: (0, self.busy)), (fs, "read_bare", lambda source: {}),
                (fs, "t2_env", lambda sets: {}),
                (fs, "mask_pairs", lambda sets, station: [])):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def fresh(self, dry=False, station="har", **kw):
        rc, log = quiet(fs.run_installed, station, self.values, "/nowhere", dry, out_dir=self.tmp,
                        read=lambda host, cmd: (0, "a" * 40 + "\n"), **kw)
        return rc, text(log)

    def test_the_order_and_the_payload(self):
        rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.calls, ["install", "state", "post", ("t2", "har")])
        self.assertEqual(self.sent[0]["pin"], "c" * 40)
        self.assertEqual(sorted(self.sent[0]["files"]),
                         ["book.csv", "core-channels.csv", "identity/amateur/own_5066_address.txt",
                          "identity/amateur/own_address.txt",
                          "peer/amateur/peer_5066_addresses.txt"])
        self.assertNotIn("QQ9", log)
        self.assertIn("fresh har: PASS; T2 on har exit 0", log)

    def role_names(self):
        with open(os.path.join(os.path.dirname(HERE), "plans", "channels", "amateur.json"), "rb") as fh:
            return [c["label"] for c in json.load(fh)["channels"] if c.get("ale_role") in fs.ROLES]

    def sent_plan(self, payload):
        text = base64.b64decode(payload["files"]["core-channels.csv"]).decode()
        return text, station_values.rows(text, "core-channels.csv", station_values.CHANNEL_COLUMNS, ("name", "service"))

    def test_the_payload_has_the_role_rows_of_the_service_channel_table(self):
        rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        for p in self.sent:
            self.assertEqual(self.sent_plan(p)[1], [{"name": n, "service": "amateur"} for n in self.role_names()])
        self.assertIn(f"BUILT {len(self.role_names())} core channel row(s)", log)

    def test_a_typed_channel_row_is_kept(self):
        first, rest = self.role_names()[0], self.role_names()[1:]
        typed = f"name,label,service,ant_rx\n{first.lower()},MINE,amateur,2\nOTHER,,amateur,"  # no last newline
        put(os.path.join(self.values, "har", "core-channels.csv"), "w", typed)
        rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        text, got = self.sent_plan(self.sent[0])
        self.assertTrue(text.startswith(typed + "\n"), "the operator's lines are as typed")
        self.assertEqual([r["name"] for r in got], [first.lower(), "OTHER"] + rest)
        self.assertEqual({(r["label"], r["ant_rx"]) for r in got[2:]}, {("", "")})

    def test_a_channel_plan_that_does_not_parse_is_refused(self):
        put(os.path.join(self.values, "har", "core-channels.csv"), "w", 'name,service\n"QQ9X,amateur\n')
        self.refused_before_sending("core-channels.csv does not parse")

    def peer_map(self, payload):
        data = base64.b64decode(payload["files"]["peer/amateur/peer_5066_addresses.txt"])
        return data.decode().splitlines()[1:]

    def shipped_amateur(self):
        with open(os.path.join(os.path.dirname(HERE), "plans", "services", "amateur.json"), "rb") as fh:
            return json.loads(fh.read())

    def test_each_station_gets_the_peer_map_of_the_other(self):
        for station, want in (("har", "QQ9OTHER 0x0000101"), ("gangleri", "QQ9SECRET 0x0000102")):
            with self.subTest(station=station):
                self.sent.clear()
                rc, log = self.fresh(station=station)
                self.assertEqual(rc, 0, log)
                self.assertEqual(self.peer_map(self.sent[0]), [want])
                self.assertEqual(self.peer_map(self.sent[1]), [want])

    def test_the_peer_map_values_are_masked(self):
        send = fs.send_station

        def echo(log, station, p, repo, ssh_host=None):
            log(base64.b64decode(p["files"]["peer/amateur/peer_5066_addresses.txt"]).decode())
            log("node 0x101")
            return send(log, station, p, repo, ssh_host)
        with mock.patch.object(fs, "send_station", echo):
            rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        for value in ("QQ9OTHER", "0x0000101", "0x101"):
            self.assertNotIn(value, log)
        self.assertIn("<har 5066 address>", log)
        self.assertIn(("0x101", "<har 5066 address>"), [tuple(x) for x in self.sent[0]["mask"]])

    def refused_before_sending(self, *words):
        rc, log = self.fresh()
        self.assertEqual(rc, 2, log)
        self.assertEqual(self.calls, [])
        for word in ("REFUSED",) + words:
            self.assertIn(word, log)
        for value in ("QQ9", "0x0000101", "0x0000102"):
            self.assertNotIn(value, log)

    def test_a_peer_file_in_a_station_folder_is_refused(self):
        for station in ("har", "gangleri"):
            with self.subTest(station=station):
                folder = os.path.join(self.values, station, "peer", "amateur")
                os.makedirs(folder)
                put(os.path.join(folder, "peer_5066_addresses.txt"), "w", "QQ9TYPED 0x0000103\n")
                self.refused_before_sending(f"{station}'s station-files folder holds a peer/ file")
                shutil.rmtree(os.path.join(self.values, station, "peer"))

    def test_no_folder_for_the_other_station_is_refused(self):
        shutil.rmtree(os.path.join(self.values, "gangleri"))
        self.refused_before_sending("har amateur", "there is no station-files folder for gangleri")

    def test_no_5066_address_for_the_other_station_is_refused(self):
        os.remove(os.path.join(self.values, "gangleri", "identity", "amateur", "own_5066_address.txt"))
        self.refused_before_sending("gangleri: identity/amateur/own_5066_address.txt is missing")

    def test_a_station_that_runs_no_arq_needs_no_other_folder(self):
        shutil.rmtree(os.path.join(self.values, "gangleri"))
        os.makedirs(os.path.join(self.values, "har", "services"))
        put(os.path.join(self.values, "har", "services", "amateur.json"), "w",
            json.dumps(dict(self.shipped_amateur(), transmit=False)))
        rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        self.assertFalse([r for r in self.sent[0]["files"] if r.startswith("peer/")])

    def test_each_failure_stops_there(self):
        for change, want, calls in ((("install", 1), 1, ["install"]), (("install", 2), 2, ["install"]),
                                    (("install", None), 1, ["install"]), (("post", 1), 1, ["install", "state", "post"]),
                                    (("t2", 1), 3, ["install", "state", "post", ("t2", "har")])):
            with self.subTest(change=change):
                self.calls, self.rc = [], {"install": 0, "post": 0, change[0]: change[1]}
                rc, log = self.fresh()
                self.assertEqual((rc, self.calls), (want, calls), log)
        self.calls, self.rc, self.ok = [], {"install": 0, "post": 0}, False
        rc, log = self.fresh()
        self.assertEqual((rc, self.calls), (1, ["install", "state"]), log)

    def test_refusals_send_nothing(self):
        for why, kw, env in (("no station-files folder", {"station": "gangleri"}, {}),
                             ("a round trip is running", {}, {}),
                             ("a pinned deploy", {}, {"GALE_DEPLOY_COMMIT": "abcd"})):
            with self.subTest(why=why):
                self.busy = "active\n" if why.startswith("a round") else "inactive\ninactive\n"
                folder = os.path.join(self.values, "gangleri")
                if why == "no station-files folder":
                    os.rename(folder, folder + ".away")
                with mock.patch.dict(os.environ, env):
                    rc, log = self.fresh(**kw)
                if why == "no station-files folder":
                    os.rename(folder + ".away", folder)
                self.assertEqual(rc, 2, log)
                self.assertIn(why, log)
                self.assertEqual(self.calls, [])

    def test_a_link_in_the_station_files_is_refused(self):
        os.symlink("/etc/hostname", os.path.join(self.values, "har", "appliance.conf"))
        rc, log = self.fresh()
        self.assertEqual((rc, self.calls), (2, []), log)

    def test_a_dry_run_sends_nothing(self):
        rc, log = self.fresh(dry=True)
        self.assertEqual((rc, self.calls), (0, []), log)
        self.assertIn("No file sent; nothing was changed", log)

    def test_main_never_sends_the_old_deploy_to_an_installed_station(self):
        for state, want in ((True, "installed"), (False, "old"), (None, None)):
            with self.subTest(state=state):
                took = []
                with mock.patch.object(self.sr, "record_state", lambda host: state), \
                        mock.patch.object(fs, "run", lambda *a, **k: took.append("old") or (0, "")), \
                        mock.patch.object(fs, "run_installed", lambda *a, **k: took.append("installed") or (0, "")), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc = fs.main(["run", "--host", "har"])
                self.assertEqual((rc, took), (0, [want]) if want else (2, []))


class T3Limit(unittest.TestCase):
    """t3_from_saga with a stand-in walk in place of agent_walk.py."""

    def walk(self, body, walk_s=fs.T3_WALK_S, stop_s=fs.T3_STOP_S):
        tmp = tempfile.mkdtemp(prefix="t3-limit.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, tmp, True)
        os.mkdir(os.path.join(tmp, "tools"))
        head = f"import os, signal, subprocess, sys, time\nMARK = {os.path.join(tmp, 'mark')!r}\n"
        put(os.path.join(tmp, "tools", "agent_walk.py"), "w", head + body)
        out = io.StringIO()
        with mock.patch.object(fs, "read_bare", lambda source: {}), mock.patch.object(fs, "add_peer_files", lambda s: s), \
                mock.patch.object(fs, "t2_env", lambda s: {}), mock.patch.object(fs, "T3_WALK_S", walk_s), \
                mock.patch.object(fs, "T3_STOP_S", stop_s), contextlib.redirect_stdout(out):
            rc = fs.t3_from_saga("/nowhere", tmp, repo=tmp)
        return rc, out.getvalue(), os.path.join(tmp, "mark")

    def test_the_limits_are_those_of_the_round_trip_unit(self):
        self.assertEqual((fs.T3_WALK_S, fs.T3_STOP_S), (3600, 360))

    def test_a_walk_in_time_keeps_its_exit(self):
        for code in (0, 1, 2, 3):
            self.assertEqual(self.walk(f"sys.exit({code})\n")[0], code)

    def test_the_limit_stops_the_walk_lets_restore_run_and_fails(self):
        rc, out, mark = self.walk("def stop(n, f):\n    time.sleep(0.2)\n    open(MARK, 'w').write('RESTORE')\n"
                                  "    sys.exit(0)\nsignal.signal(signal.SIGTERM, stop)\ntime.sleep(60)\n",
                                  walk_s=1, stop_s=20)
        self.assertEqual(rc, 1, out)
        self.assertIn("T3 FAILED: the walk reached its limit", out)
        with open(mark) as fh:
            self.assertEqual(fh.read(), "RESTORE")

    def test_a_walk_that_ignores_the_stop_is_killed_with_its_children(self):
        rc, out, mark = self.walk("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                  "p = subprocess.Popen(['sleep', '60'])\nopen(MARK, 'w').write(str(p.pid))\n"
                                  "time.sleep(60)\n", walk_s=2, stop_s=1)
        self.assertEqual(rc, 1, out)
        self.assertIn("killed", out)
        with open(mark) as fh:
            pid = int(fh.read())
        end = time.time() + 10
        while os.path.exists(f"/proc/{pid}") and time.time() < end:
            with open(f"/proc/{pid}/stat") as fh:
                if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            time.sleep(0.05)
        else:
            self.assertFalse(os.path.exists(f"/proc/{pid}"), "the walk's child still runs")


class OneStationT2(unittest.TestCase):
    """Alex, 2026-11-30: "The T2 after --fresh on one station must check only that station; both get checked once
    both are fresh, before T3." Choice 6's first --fresh failed on Har's manifest, so it could never reach Har."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fresh-saga.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_published_pair(self):
        import suite_release as release
        saga = FakeSaga(self)
        data = dict(commit="2"*40, base="1"*40, core_commit="3"*40, core_base="1"*40)
        with mock.patch.object(fs, "suite_checkout", return_value=True), \
             mock.patch.object(release, "published", return_value=data), \
             mock.patch.object(release, "check", return_value="/test/core") as check, \
             mock.patch.object(fs, "saga_main_refusal", side_effect=AssertionError):
            for dry in (True, False):
                saga.calls.clear()
                rc, log = quiet(fs.run, "gangleri", "/nowhere", dry, t2=["T2"], out_dir=self.tmp)
                self.assertEqual(rc, 0, text(log))
                self.assertEqual(any(c[0]=="popen" for c in saga.calls), not dry)
            data["core_commit"] = "9"*40
            saga.calls.clear()
            rc, log = quiet(fs.run, "gangleri", "/nowhere", False, t2=["T2"], out_dir=self.tmp)
            self.assertNotEqual(rc, 0)
            self.assertFalse(any(c[0]=="popen" for c in saga.calls))
            check.side_effect = ValueError("wrong release")
            saga.calls.clear()
            rc, log = quiet(fs.run, "gangleri", "/nowhere", False, t2=["T2"], out_dir=self.tmp)
            self.assertNotEqual(rc, 0)
            self.assertFalse(saga.calls)

    def test_a_single_station_fresh_never_checks_the_other_station(self):
        for st, other in (("gangleri", "har"), ("har", "gangleri")):
            with self.subTest(station=st):
                saga = FakeSaga(self)
                rc, log = quiet(fs.run, st, "/nowhere", False, t2=["T2"], out_dir=self.tmp)
                self.assertEqual(rc, 0, text(log))
                t2 = [a for a in saga.runs() if a[0] == "T2"]
                self.assertEqual(t2, [["T2", "--station", st]], "T2 runs once, on this station alone")
                # nothing but the round-trip guard asks the other station anything: no verify, no deploy, no T2
                for c in saga.calls:
                    if c[0] == "ssh" and c[1] == other:
                        self.assertTrue(c[2].startswith("systemctl is-active gale-roundtrip.service"), c)
                    else:
                        self.assertNotIn(other, json.dumps(c), c)
                self.assertNotIn(other, text(log).replace(f"{other}: ", "").replace(f"on {other}", ""))
                for k, v in saga.keep.items():
                    setattr(fs, k, v)

    def test_extra_checkout_plans_never_fetch_from_saga(self):
        FakeSaga(self)
        for station in ("har", "gangleri"):
            with self.subTest(station=station):
                sent = {}
                fs.payload = lambda *a: sent.setdefault("p", {"station": a[0]})
                rc, log = quiet(fs.run, station, "/nowhere", True, out_dir=self.tmp)
                self.assertEqual(rc, 0, text(log))
                self.assertEqual(sent["p"]["wwv"], CONFIG["wwv"])
                extras = {c["repo"]: c for c in sent["p"]["commits"] if c["repo"] in fs.EXTRA_CHECKOUTS}
                self.assertEqual(set(extras), set(fs.EXTRA_CHECKOUTS))
                for commit in extras.values():
                    self.assertNotIn("fetch", commit)
                    self.assertTrue(commit["bundle"])

    def test_missing_guide_stops_before_sending(self):
        saga = FakeSaga(self)
        fs.checkout_head = lambda m, repo, host: "" if repo == fs.GUIDE_REPO else "1" * 40
        rc, log = quiet(fs.run, "har", "/nowhere", False, out_dir=self.tmp)
        self.assertEqual(rc, 2)
        self.assertIn(f"PLAN har: missing or unreadable {fs.GUIDE_REPO} checkout", text(log))
        self.assertIn(f"REFUSED har needs an existing {fs.GUIDE_REPO} checkout", text(log))
        self.assertFalse(any(c[0] == "popen" for c in saga.calls))

    def test_har_plans_first_clone_only_for_absent_docs(self):
        saga = FakeSaga(self)
        fs.checkout_head = lambda m, repo, host: "" if repo == fs.SUITE_REPO else "1" * 40
        rc, log = quiet(fs.run, "har", "/nowhere", True, out_dir=self.tmp)
        self.assertEqual(rc, 2, text(log))
        self.assertFalse(any(c[0] == "popen" for c in saga.calls))
        fs.checkout_head = lambda m, repo, host: None if repo == fs.SUITE_REPO else "1" * 40
        sent = {}
        fs.payload = lambda *a: sent.setdefault("p", {"station": a[0]})
        rc, log = quiet(fs.run, "har", "/nowhere", True, out_dir=self.tmp)
        self.assertEqual(rc, 0, text(log))
        self.assertIn("PLAN har: clone mars-suite", text(log))
        clone = sent["p"]["commits"][-1]
        self.assertNotIn("fetch", clone)
        self.assertTrue(clone["bundle"])

    def sent_files(self, station, root=None):
        sent = {}
        fs.payload = lambda *a: sent.setdefault("p", {"station": a[0]})
        with mock.patch.dict(os.environ, GALE_STATION_FILES=str(root or example_tree())):
            rc, log = quiet(fs.run, station, "/nowhere", True, out_dir=self.tmp)
        self.assertEqual(rc, 0, text(log))
        return sent["p"]["station_files"]

    def test_each_station_ships_the_peer_map(self):
        FakeSaga(self)
        for station, peer in (("gangleri", "har"), ("har", "gangleri")):
            with self.subTest(station=station):
                files = self.sent_files(station)
                for name in (station, peer):
                    rel = f"deploy/stations/{name}.map"
                    want = fs.sf.resolve(rel, fs.REPO).read_bytes()
                    self.assertEqual(base64.b64decode(files[rel]), want)

    def test_a_changed_peer_map_is_shipped_by_the_next_fresh(self):
        FakeSaga(self)
        root = os.path.join(self.tmp, "station-files-copy")
        shutil.copytree(example_tree(), root)
        peer = os.path.join(root, "deploy", "stations", "har.map")
        before = base64.b64decode(self.sent_files("gangleri", root)["deploy/stations/har.map"])
        with open(peer, "a") as fh:
            fh.write("run greybeard-ale:tools/frames_tap.py\n")
        after = base64.b64decode(self.sent_files("gangleri", root)["deploy/stations/har.map"])
        self.assertNotEqual(before, after)
        self.assertEqual(after, text(peer).encode())

    def test_the_peer_map_leaves_the_stations_own_entries_alone(self):
        FakeSaga(self)
        files = self.sent_files("gangleri")
        own = "deploy/stations/gangleri.map"
        m = ds.parse_map(ds.load_map(os.path.join(EXAMPLE, own), CONFIG), "/nonexistent-home", own)
        self.assertNotIn("deploy/stations/har.map", {e["src"] for e in m["entries"]})
        self.assertIn("deploy/stations/har.map", files)
        alone, both = ds.Checkout(EXAMPLE), ds.Checkout(EXAMPLE)
        alone.station_files = {rel: base64.b64decode(v) for rel, v in files.items() if rel != "deploy/stations/har.map"}
        both.station_files = {rel: base64.b64decode(v) for rel, v in files.items()}
        for e in m["entries"]:
            if e["repo"] == fs.DEPLOY_REPO and e["kind"] in ("copy", "run") and e["src"] in fs.sf.FILES:
                self.assertEqual(both.blob(e["src"]), alone.blob(e["src"]))

    def test_gangleri_sends_ale_core_and_extras(self):
        saga = FakeSaga(self)
        sent = {}
        fs.payload = lambda *a: sent.setdefault("p", {"station": a[0]})
        rc, log = quiet(fs.run, "gangleri", "/nowhere", False, t2=["T2"], out_dir=self.tmp)
        self.assertEqual(rc, 0, text(log))
        self.assertEqual([(c["repo"], c["sha"], c["ref"]) for c in sent["p"]["commits"]],
                         [("greybeard-ale", "2" * 40, "HEAD"), ("phoenix_nest_mars", "3" * 40, "refs/heads/feat/appliance-core"),
                          (fs.GUIDE_REPO, "5" * 40, "refs/heads/main"),
                          (fs.SUITE_REPO, "6" * 40, "refs/heads/main")])
        self.assertIn("CHECKED the core being deployed is saga's feat/appliance-core, 333333333333", text(log))
        self.assertEqual({(c[1], c[2]) for c in saga.calls if c[0] == "head"},
                         {("gangleri", fs.GUIDE_REPO), ("gangleri", fs.SUITE_REPO),
                          ("gangleri", "greybeard-ale"), ("gangleri", "phoenix_nest_mars")})

    def test_fresh_har_sends_the_draws_commit_too(self):
        """har.map names the draws repo (~/draws-pi-src): --fresh har reads its HEAD and moves it to saga's
        feat/appliance-core, as it moves the core's checkout; Gangleri's map names none."""
        saga = FakeSaga(self)
        sent = {}
        fs.payload = lambda *a: sent.setdefault("p", {"station": a[0]})
        rc, log = quiet(fs.run, "har", "/nowhere", False, t2=["T2"], out_dir=self.tmp)
        self.assertEqual(rc, 0, text(log))
        self.assertEqual([(c["repo"], c["sha"], c["ref"]) for c in sent["p"]["commits"]],
                         [("greybeard-ale", "2" * 40, "HEAD"), ("phoenix_nest_mars", "3" * 40, "refs/heads/feat/appliance-core"),
                          ("draws", "4" * 40, "refs/heads/feat/appliance-core"),
                          (fs.GUIDE_REPO, "5" * 40, "refs/heads/main"),
                          (fs.SUITE_REPO, "6" * 40, "refs/heads/main")])
        self.assertIn("CHECKED the 857Draws unit's scripts being deployed are saga's feat/appliance-core, 444444444444", text(log))
        self.assertEqual({(c[1], c[2]) for c in saga.calls if c[0] == "head"},
                         {("har", fs.GUIDE_REPO), ("har", fs.SUITE_REPO),
                          ("har", "greybeard-ale"), ("har", "phoenix_nest_mars"), ("har", "draws")})

    def test_a_draws_refusal_refuses_the_run_before_anything_is_sent(self):
        saga = FakeSaga(self)
        core = fs.core_commit

        def refuse(saga_git, head, repo=fs.CORE_REPO):
            if repo == fs.DRAWS_REPO:
                raise fs.Refused("the station's draws checkout is at 111111111111, which is not behind saga's "
                                 "feat/appliance-core")
            return core(saga_git, head, repo=repo)
        fs.core_commit = refuse
        rc, log = quiet(fs.run, "har", "/nowhere", False, t2=["T2"], out_dir=self.tmp)
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED the station's draws checkout is at 111111111111", text(log))
        self.assertFalse([c for c in saga.calls if c[0] in ("popen", "run")], "nothing sent, no T2")

    def test_a_core_refusal_refuses_the_run_before_anything_is_sent(self):
        saga = FakeSaga(self)

        def refuse(saga_git, head, repo=fs.CORE_REPO):
            raise fs.Refused("the station's phoenix_nest_mars checkout is at 111111111111, which is not behind")
        fs.core_commit = refuse
        rc, log = quiet(fs.run, "har", "/nowhere", False, t2=["T2"], out_dir=self.tmp)
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED the station's phoenix_nest_mars checkout", text(log))
        self.assertFalse([c for c in saga.calls if c[0] in ("popen", "run")], "nothing sent, no T2")

    def test_both_station_t2_checks_both(self):
        saga = FakeSaga(self)
        rc, log = quiet(fs.both_t2, "/nowhere", t2=["T2"], out_dir=self.tmp)
        self.assertEqual(rc, 0, text(log))
        self.assertEqual(saga.runs(), [["T2"]], "T2 with no --station: both stations")
        self.assertFalse([c for c in saga.calls if c[0] in ("ssh", "popen", "head")], "it changes nothing")
        self.assertTrue(os.path.basename(log).startswith("both-"))
        self.assertIn("T2 on both stations: PASS; exit 0", text(log))

    def test_the_command_line(self):
        FakeSaga(self)
        got = []
        self.addCleanup(setattr, fs, "both_t2", fs.both_t2)
        fs.both_t2 = lambda source: got.append(source) or (0, "log")
        self.assertEqual(fs.main(["t2", "--bare-from", "/b"]), 0)
        self.assertEqual(got, ["/b"])
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                fs.main(["t2", "--host", "har"])
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                fs.main(["run"])


class S5066Address(unittest.TestCase):
    """The 5066 node address: one per station per service in the bare files, the peer map built by --fresh, and
    T2's check (empty, duplicate). Made-up values only (the node docs' test range)."""

    def sets(self, g=b"# test value\n0x0000101\n", h=b"0x0000102\n"):
        with open(os.path.join(os.path.dirname(HERE), "plans", "services", "amateur.json"), "rb") as fh:
            table = fh.read()

        def one(call, own):
            files = {"services/amateur.json": table, "identity/amateur/own_address.txt": call + b"\n"}
            if own is not None:
                files["identity/amateur/own_5066_address.txt"] = own
            return files
        return {"gangleri": one(b"AA1AAA", g), "har": one(b"BB2BBB", h)}

    def test_values_parse_and_refuse(self):
        self.assertEqual(fs.s5066_value(b"# a comment\n0x0000101\n"), (0x101, None))
        self.assertEqual(fs.s5066_value(b"\n# only a comment\n"), (None, None))
        for bad in (b"0x10000000\n", b"257\n", b"0x0\n", b"0x0FFFFFFF\n", b"0x101\n0x102\n", b"0xZZ\n"):
            self.assertIsNotNone(fs.s5066_value(bad)[1], bad)

    def test_peer_map_from_the_other_station(self):
        sets = fs.add_peer_files(self.sets())
        self.assertEqual(sets["gangleri"]["peer/amateur/peer_5066_addresses.txt"].decode().splitlines()[1:],
                         ["BB2BBB 0x0000102"])
        self.assertEqual(sets["har"]["peer/amateur/peer_5066_addresses.txt"].decode().splitlines()[1:],
                         ["AA1AAA 0x0000101"])

    def test_peer_map_keeps_all_self_addresses_with_book_call_first(self):
        sets = self.sets()
        sets["har"]["identity/amateur/own_address.txt"] = b"ZZ1\nTEST123\nALT123\n"
        sets["gangleri"]["book.csv"] = b"service,call,ale\namateur,TEST123,ZZ1\n"
        rows = fs.add_peer_files(sets)["gangleri"]["peer/amateur/peer_5066_addresses.txt"].splitlines()[1:]
        self.assertTrue([r.split()[0] for r in rows] == [b"TEST123", b"ZZ1", b"ALT123"])
        self.assertEqual(len({r.split()[1] for r in rows}), 1)

    def test_a_typed_peer_file_is_refused(self):
        sets = self.sets()
        sets["har"]["peer/amateur/peer_5066_addresses.txt"] = b"AA1AAA 0x0000101\n"
        with self.assertRaises(fs.Refused):
            fs.add_peer_files(sets)

    def test_t2_passes_with_two_values(self):
        self.assertEqual(fs.s5066_t2(fs.add_peer_files(self.sets())), [])

    def test_t2_fails_empty_and_missing_naming_station_and_service_only(self):
        for g in (b"", b"# nothing\n", None):
            fails = fs.s5066_t2(fs.add_peer_files(self.sets(g=g)))
            self.assertEqual(len(fails), 1, fails)
            self.assertTrue(fails[0].startswith("FAIL gangleri amateur: no 5066 node address"), fails)

    def test_t2_fails_a_shared_value_without_printing_it(self):
        fails = fs.s5066_t2(fs.add_peer_files(self.sets(h=b"0x0000101\n")))
        self.assertEqual(len(fails), 1, fails)
        self.assertIn("gangleri amateur and har amateur", fails[0])
        self.assertNotIn("101", fails[0])
        # one station's T2 still compares both stations' files
        self.assertEqual(len(fs.s5066_t2(fs.add_peer_files(self.sets(h=b"0x0000101\n")), ("har",))), 1)

    def test_the_mask_covers_every_spelling(self):
        mask = fs.Mask(fs.mask_pairs(fs.add_peer_files(self.sets()), "gangleri"))
        for v in ("0x0000101", "0x101", "0X0000101", "0x0000102"):
            self.assertNotIn(v.lower(), mask(f"node {v} up").lower(), v)


# ---- the sources from saga's bare repositories (MARSCOM_BARE_REPOS) -------------------------------------------

# a stand-in ssh to one station: the command runs here, with the station's HOME and in it
FAKE_SSH = r"""#!/bin/sh
while [ "$1" = -o ]; do shift 2; done
shift
cd "$FAKE_STATION_HOME" && HOME="$FAKE_STATION_HOME" exec sh -c "$*"
"""


class BareSaga(unittest.TestCase):
    """Saga's bare repositories in a temporary folder, a station home beside them, and GitHub not usable: git may use
    local folders and the stand-in ssh only."""

    REPOS = ("mARScom-apps", "mARScom-network", "mARScom-contracts", "mARScom-web", "mARScom-modem", "mARScom-link",
             "mARScom-harness")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bare.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bare, self.home = os.path.join(self.tmp, "repos"), os.path.join(self.tmp, "station")
        bin_dir = os.path.join(self.tmp, "bin")
        for d in (self.bare, self.home, bin_dir):
            os.makedirs(d)
        put(os.path.join(bin_dir, "ssh"), "w", FAKE_SSH)
        os.chmod(os.path.join(bin_dir, "ssh"), 0o755)
        env = mock.patch.dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"], HOME=self.home,
                              FAKE_STATION_HOME=self.home, GIT_ALLOW_PROTOCOL="file:ssh",
                              GIT_SSH_COMMAND=os.path.join(bin_dir, "ssh"), GIT_SSH_VARIANT="ssh",
                              XDG_CONFIG_HOME=os.path.join(self.home, ".config"))
        env.start()
        self.addCleanup(env.stop)
        with open(os.path.join(os.path.dirname(HERE), "scripts", "install.sh")) as fh:
            self.install_sh = fh.read()
        draws = self.repo("phoenix_nest_mars", {"a": "main\n"})
        side = self.commit("phoenix_nest_mars", {"a": "draws\n"}, branch="side")  # not on main, as the real one
        self.draws = side
        self.assertNotEqual(draws, side)
        script = re.sub(r"(?m)^DRAWS_PIN=\S+$", f"DRAWS_PIN={side}", self.install_sh)
        self.pins = {r: self.repo(r, {"name": r + "\n"}) for r in self.REPOS}
        self.pins["mARScom-station"] = self.repo("mARScom-station", {"scripts/install.sh": script})
        self.index = self.publish(self.pins)

    def work(self, name):
        return os.path.join(self.tmp, "work", name)

    def repo(self, name, files):
        os.makedirs(self.work(name))
        git(self.tmp, "init", "-q", "-b", "main", self.work(name))
        git(self.tmp, "init", "-q", "--bare", "-b", "main", os.path.join(self.bare, name + ".git"))
        return self.commit(name, files)

    def commit(self, name, files, branch="main"):
        work = self.work(name)
        if branch != "main":
            git(work, "checkout", "-q", "-b", branch)
        for rel, data in files.items():
            os.makedirs(os.path.dirname(os.path.join(work, rel)), exist_ok=True)
            put(os.path.join(work, rel), "w", data)
        git(work, "add", *files)
        git(work, "commit", "-q", "--allow-empty", "-m", "c")
        sha = git(work, "rev-parse", "HEAD")
        git(work, "push", "-q", os.path.join(self.bare, name + ".git"), branch)
        if branch != "main":
            git(work, "checkout", "-q", "main")
        return sha

    def publish(self, pins, digest=None):
        raw = "".join(f"{r} {s}\n" for r, s in pins.items())
        files = {"station-pins.txt": raw, "download-source.sh": 'download_source() { git "$@"; }\n',
                 "station-candidate.json": json.dumps(
            {"format": "marscom-pair-1", "station-pins.txt": digest or hashlib.sha256(raw.encode()).hexdigest()}) + "\n"}
        if os.path.isdir(self.work("mARScom")):
            return self.commit("mARScom", files)
        return self.repo("mARScom", files)


class BareSources(BareSaga):
    def stage3(self, env):
        """The source stage of scripts/install.sh, cut from the script, on the station home, with the installer's own
        output and download functions, cut the same way."""
        def cut(start, end):
            return self.install_sh.split(f"# ---- {start} ----")[1].split(f"# ---- {end}")[0]
        base = re.search(r"(?m)^GIT_BASE=.*$", self.install_sh).group(0)
        repos = " ".join(self.REPOS + ("mARScom-station",))
        script = (f"set -u\n{base}\nSRC=$HOME/src REPOS=({repos}) FETCHED='' DRY=0 FRESH=0 CURRENT=3\n"
                  "LOG=$HOME/install.log\n"
                  f"{cut('Output and log', 'Downloads')}{cut('Downloads', 'The version of this folder')}"
                  f"{cut('Stage 3: sources at the index' + chr(39) + 's pins', 'Stage 4')}"
                  f"work_3 && fetch phoenix_nest_mars {self.draws}\n")
        return subprocess.run(["bash", "-c", script], env=dict(os.environ, **env), capture_output=True, text=True,
                              timeout=60)

    def test_the_station_gets_the_pins_and_the_sources(self):
        sources = fs.bare_sources(self.bare, self.index, self.pins)
        self.assertIn(("phoenix_nest_mars", self.draws), sources)
        self.assertIn(("mARScom", self.index), sources)
        lines = []
        fs.send_sources(lines.append, "fake", self.bare, sources)
        fs.send_sources(lines.append, "fake", self.bare, sources)  # a second setup: nothing to force
        got = self.stage3({"MARSCOM_GIT_BASE": "file://" + os.path.join(self.home, fs.STATION_GIT_DIR),
                           "MARSCOM_INDEX_REF": self.index, "GIT_ALLOW_PROTOCOL": "file"})
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        for repo, sha in list(self.pins.items()) + [("phoenix_nest_mars", self.draws), ("mARScom", self.index)]:
            self.assertEqual(git(os.path.join(self.home, "src", repo), "rev-parse", "HEAD"), sha, repo)

    def test_without_the_variable_the_installer_keeps_github(self):
        got = self.stage3({"GIT_ALLOW_PROTOCOL": "file", "MARSCOM_INDEX_REF": self.index})
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("transport 'https' not allowed", got.stderr)

    def test_a_pin_that_the_bare_repository_lacks_is_refused_by_name(self):
        for repo in ("mARScom-web", "mARScom-station"):
            with self.subTest(repo=repo):
                with self.assertRaises(fs.Refused) as caught:
                    fs.bare_sources(self.bare, self.index, dict(self.pins, **{repo: "e" * 40}))
                self.assertIn(f"{repo}: the bare repository", str(caught.exception))
                self.assertIn("e" * 40, str(caught.exception))
        shutil.rmtree(os.path.join(self.bare, "phoenix_nest_mars.git"))
        with self.assertRaisesRegex(fs.Refused, "phoenix_nest_mars.*" + self.draws):
            fs.bare_sources(self.bare, self.index, self.pins)

    def test_a_pinned_installer_without_the_variable_is_refused(self):
        old = self.commit("mARScom-station", {"scripts/install.sh": "# --fresh)\n"})
        with self.assertRaisesRegex(fs.Refused, "cannot take saga's sources"):
            fs.bare_sources(self.bare, self.index, dict(self.pins, **{"mARScom-station": old}))


class BareVersionList(BareSaga):
    def reader(self, bare):
        import station_read
        patches = [mock.patch.object(station_read, "BARE", bare), mock.patch.dict(station_read._PINS, clear=True),
                   mock.patch.dict(station_read._BARE_AT, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return station_read

    def test_station_read_takes_the_bare_list_and_says_so(self):
        sr = self.reader(self.bare)
        err = io.StringIO()
        with mock.patch.object(sr, "fetch", side_effect=AssertionError("GitHub")), contextlib.redirect_stderr(err):
            self.assertEqual(sr.index_release()[1], self.pins)
        self.assertEqual(sr.bare_source(), (self.bare, self.index))
        self.assertIn(f"version list: {self.bare}/mARScom.git main", err.getvalue())

    def test_a_bad_digest_and_a_bad_repository_fail_without_github(self):
        self.publish(self.pins, digest="0" * 64)
        sr = self.reader(self.bare)
        with mock.patch.object(sr, "fetch", side_effect=AssertionError("GitHub")):
            with self.assertRaisesRegex(ValueError, "is not the one its receipt names"):
                sr.index_release()
            with self.assertRaisesRegex(ValueError, "cannot be read"):
                sr.index_release("absent")

    def test_without_bare_repositories_it_reads_github(self):
        sr = self.reader(os.path.join(self.tmp, "none"))
        raw = b"mARScom-station " + b"a" * 40 + b"\n"
        receipt = json.dumps({"station-pins.txt": hashlib.sha256(raw).hexdigest()}).encode()
        urls = []

        def fetch(url):
            urls.append(url)
            return receipt if url.endswith(".json") else raw

        err = io.StringIO()
        with mock.patch.object(sr, "fetch", fetch), contextlib.redirect_stderr(err):
            sr.index_release()
        self.assertEqual([u.startswith(sr.INDEX_RAW) for u in urls], [True, True])
        self.assertIsNone(sr.bare_source())
        self.assertIn("version list: GitHub", err.getvalue())

    def test_suite_release_takes_the_bare_list_and_checks_it(self):
        import suite_release
        with mock.patch.object(suite_release, "BARE", self.bare), \
                mock.patch.object(suite_release.urllib.request, "urlopen", side_effect=AssertionError("GitHub")):
            self.assertEqual(suite_release.published()["format"], "marscom-pair-1")
            self.assertEqual(suite_release.source(), self.bare + "/mARScom.git main")
            self.publish(self.pins, digest="0" * 64)
            with self.assertRaisesRegex(ValueError, "inconsistent published pins"):
                suite_release.published()
        with mock.patch.object(suite_release, "BARE", os.path.join(self.tmp, "none")):
            self.assertEqual(suite_release.source(), "GitHub main")


class BareRedirects(InstalledSide):
    """The station side with the sources saga sent."""

    def git_config(self, *args):
        return subprocess.run(["git", "config", "--global", *args], capture_output=True, text=True).stdout

    def redirect(self, repo, folder=None):
        folder = folder or os.path.join(self.home, fs.STATION_GIT_DIR)
        self.git_config("--add", f"url.file://{folder}/{repo}.git.insteadOf",
                        f"https://github.com/Alex-Pennington/{repo}.git")

    def test_the_installer_gets_the_sent_sources(self):
        put(self.install_sh, "w", STAND_IN.replace("echo \"screen=", "echo \"base=${MARSCOM_GIT_BASE:-none} "
                                                   "ref=${MARSCOM_INDEX_REF:-none}\"\necho \"screen="))
        git(self.co, "commit", "-q", "-a", "-m", "C")
        pin = git(self.co, "rev-parse", "HEAD")
        sent = os.path.join(self.home, fs.STATION_GIT_DIR, "mARScom-station.git")
        git(self.tmp, "clone", "-q", "--bare", self.co, sent)
        git(self.co, "checkout", "-q", "--detach", self.a)
        other = os.path.join(self.tmp, "other")
        git(self.tmp, "clone", "-q", "--depth=1", "file://" + self.co, other)  # a checkout that lacks the pin
        shutil.rmtree(self.co)
        os.rename(other, self.co)
        rc, out = self.go(self.payload(pin=pin, index="d" * 40), GIT_ALLOW_PROTOCOL="file")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.head(), pin)
        self.assertIn(f"base=file://{os.path.join(self.home, fs.STATION_GIT_DIR)} ref={'d' * 40}", out)

    def test_the_hand_made_lines_go_and_other_settings_stay(self):
        self.redirect("mARScom-web")
        self.redirect("phoenix_nest_mars")
        self.redirect("mARScom-apps", "/srv/elsewhere")  # another folder: not ours to remove
        self.git_config("user.name", "operator")
        self.git_config("url.ssh://host/.insteadOf", "https://example.invalid/")
        rc, out = self.go(self.payload(index="d" * 40))
        self.assertEqual(rc, 0, out)
        self.assertIn("REMOVED 2 insteadOf line(s)", out)
        left = self.git_config("--list")
        self.assertNotIn("marscom-git/mARScom-web", left)
        self.assertNotIn("marscom-git/phoenix_nest_mars", left)
        self.assertIn("url.file:///srv/elsewhere/mARScom-apps.git.insteadof", left)
        self.assertIn("user.name=operator", left)
        self.assertIn("url.ssh://host/.insteadof", left)

    def test_a_gitconfig_left_empty_goes(self):
        self.redirect("mARScom-web")
        rc, out = self.go(self.payload(index="d" * 40))
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".gitconfig")))

    def test_without_sent_sources_the_settings_stay(self):
        self.redirect("mARScom-web")
        rc, out = self.go(self.payload())
        self.assertEqual(rc, 0, out)
        self.assertIn("marscom-git/mARScom-web", self.git_config("--list"))


class BareRunInstalled(InstalledSaga):
    """run_installed with a version list from the bare repositories."""

    def test_the_sources_are_sent_before_the_station_side(self):
        order = []
        with mock.patch.object(station_read_module(), "bare_source", lambda ref="main": ("/repos", "d" * 40)), \
                mock.patch.object(fs, "bare_sources", lambda bare, index, pins: [("mARScom", index)]), \
                mock.patch.object(fs, "send_sources", lambda log, host, bare, sources: order.append(list(self.calls))):
            rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        self.assertEqual(order, [[]])
        self.assertEqual([p["index"] for p in self.sent], ["d" * 40] * 2)
        self.assertIn("those of the bare repositories in /repos", log)

    def test_a_missing_commit_refuses_and_nothing_is_sent(self):
        def lacks(bare, index, pins):
            raise fs.Refused("mARScom-web: the bare repository does not hold the pinned commit " + "e" * 40)

        with mock.patch.object(station_read_module(), "bare_source", lambda ref="main": ("/repos", "d" * 40)), \
                mock.patch.object(fs, "bare_sources", lacks):
            rc, log = self.fresh()
        self.assertEqual((rc, self.calls), (2, []), log)
        self.assertIn("REFUSED mARScom-web", log)

    def test_without_bare_repositories_the_payload_has_no_index(self):
        rc, log = self.fresh()
        self.assertEqual(rc, 0, log)
        self.assertNotIn("index", self.sent[0])
        self.assertIn("takes its sources from GitHub", log)


def station_read_module():
    import station_read
    return station_read


class EnabledRecord(unittest.TestCase):
    def test_an_installed_station_records_what_this_run_enabled(self):
        """install.sh --verify compares each unit's state with installed.record, so the record follows the enable."""
        with tempfile.TemporaryDirectory() as home:
            record = os.path.join(home, fs.INSTALL_RECORD)
            os.makedirs(os.path.dirname(record))
            with open(record, "w") as fh:
                fh.write("unit gale-key.service disabled\nunit gale-rx.service enabled\n")
            station = object.__new__(fs.InstalledStation)
            station.home, station.p, station.sys = home, {}, types.SimpleNamespace()
            station.record_enabled(["gale-key.service"])
            with open(record) as fh:
                self.assertEqual(fh.read(), "unit gale-key.service enabled\nunit gale-rx.service enabled\n")


if __name__ == "__main__":
    unittest.main()
