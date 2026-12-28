#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/scan_services_leg.py: choice 6's scan step, against the real station controller (tools/gale_rx.py) and a
stand-in scanner (test_gale_rx.FakeScanner), with a stand-in kiosk that gives the controller the operator's list as
the core does on the kiosk's y (services_on).

  python3 -I tests/test_scan_services_leg.py

RealController: a service off leaves the scan the controller reports, on again rejoins it on the same plan, and the
station ends as it began; a controller that does not follow the list, or a kiosk change that never reaches it, fails
the step. Views: the verdicts on the scanner's own per-service channel counts, and the choice of service.
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)

import scan_services_leg as sl  # noqa: E402
import test_gale_rx as tg  # noqa: E402

SVC_A, SVC_B = tg.SVC_A, tg.SVC_B


class StandIn:
    """A station as the leg sees it: the real controller's scan_status, and a stand-in kiosk whose y gives the
    controller the list, as the core does (services_on). reach=False: the kiosk's change never reaches it."""

    def __init__(self, case, worked, reach=True, fail_on=None):
        self.case, self.station, self.reach, self.fail_on = case, "gangleri", reach, fail_on
        self.now = set(worked)
        self.picks = []

    def scan_status(self):
        return self.case.ask({"cmd": "scan_status"})

    def worked(self):
        return set(self.now)

    def pick(self, want):
        want = set(want)
        self.picks.append(sorted(want))
        if self.fail_on is not None and len(self.picks) == self.fail_on:
            raise RuntimeError("the question did not close after y")
        if self.reach:
            r = self.case.ask({"cmd": "services_on", "on": sorted(want)})
            self.case.assertTrue(r.get("ok"), r)
        self.now = want
        return ["F8", "F10", "x", "s", "Home", "Space", "Ctrl+Enter", "y"]


class RealController(tg.ScannerUnder):
    """The leg's station check against the real controller. Only these tests run here (load_tests)."""

    def go_with(self, *on):
        self.go()
        self.turn(*on)
        plan = self.scanner.plan
        self.wait(lambda: self.ask({"cmd": "scan_status"})["receivers"][0]["scanner"].get("plan") == plan,
                  "the controller has polled the plan it runs")
        return plan

    def check(self, io, run_service=SVC_A):
        lines = []
        rc = sl.station_check(io, run_service, lines.append)
        return rc, "\n".join(lines)

    def test_leg_off_then_on_leaves_and_rejoins_the_scan_and_ends_as_it_began(self):
        plan = self.go_with(SVC_A, SVC_B)
        io = StandIn(self, {SVC_A, SVC_B})
        rc, out = self.check(io)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"PASS gangleri: {SVC_B} turned off on the kiosk", out)
        self.assertIn("it left the scan", out)
        self.assertIn(f"PASS gangleri: {SVC_B} turned on on the kiosk", out)
        self.assertIn("it rejoined the scan", out)
        self.assertIn("MEASURED gangleri:", out)
        self.assertIn("PASS gangleri: restored", out)
        self.assertEqual(io.picks, [[SVC_A], [SVC_A, SVC_B]], "off, then on: the run's service is not the one moved")
        self.assertEqual(self.scanner.plan, plan)
        self.stop()

    def test_leg_one_service_worked_turns_another_on_then_off(self):
        plan = self.go_with(SVC_A)
        io = StandIn(self, {SVC_A})
        rc, out = self.check(io)
        self.assertEqual(rc, 0, out)
        self.assertEqual(io.picks, [[SVC_A, SVC_B], [SVC_A]])
        self.assertIn(f"PASS gangleri: {SVC_B} turned on on the kiosk", out)
        self.assertIn(f"PASS gangleri: {SVC_B} turned off on the kiosk", out)
        self.assertEqual(self.scanner.plan, plan)
        self.stop()

    def test_leg_a_kiosk_change_that_never_reaches_the_controller_fails(self):
        self.go_with(SVC_A, SVC_B)
        sl_settle = sl.SETTLE_S
        sl.SETTLE_S = 5
        try:
            rc, out = self.check(StandIn(self, {SVC_A, SVC_B}, reach=False))
        finally:
            sl.SETTLE_S = sl_settle
        self.assertEqual(rc, 1, out)
        self.assertIn(f"the scanner still names {SVC_B}", out)
        self.stop()

    def test_leg_a_walk_that_fails_still_restores(self):
        plan = self.go_with(SVC_A, SVC_B)
        io = StandIn(self, {SVC_A, SVC_B}, fail_on=2)   # the off goes through, the on's walk fails
        rc, out = self.check(io)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAIL gangleri: turning {SVC_B} on on the kiosk", out)
        self.assertIn("PASS gangleri: restored", out)
        self.assertEqual(io.now, {SVC_A, SVC_B})
        self.assertEqual(self.scanner.plan, plan)
        self.stop()


def view(services, plan="scan-1.plan", channels=None, state="scan", worked=None):
    return {"plan": plan, "state": state, "reachable": True, "why": "", "services": sorted(services),
            "channels": channels, "worked": worked or {s: True for s in services}}


class Views(unittest.TestCase):
    def test_a_service_off_whose_channels_the_scanner_still_counts_has_not_left(self):
        before = view([SVC_A, SVC_B], channels={SVC_A: 2, SVC_B: 1})
        self.assertEqual(sl.left(view([SVC_A], channels={SVC_A: 2}), SVC_B, before), [])
        self.assertIn(f"the scanner still counts 1 {SVC_B} channel(s)",
                      sl.left(view([SVC_A], channels={SVC_A: 2, SVC_B: 1}), SVC_B, before))
        self.assertIn(f"{SVC_A} left the scan too", sl.left(view([], channels={}), SVC_B, before))

    def test_rejoined_needs_the_same_channels_and_plan(self):
        self.assertEqual(sl.joined(view([SVC_A, SVC_B], channels={SVC_B: 3}), SVC_B, 3, "scan-1.plan"), [])
        self.assertIn(f"the scanner counts 2 {SVC_B} channel(s), not 3",
                      sl.joined(view([SVC_A, SVC_B], channels={SVC_B: 2}), SVC_B, 3))
        self.assertIn("the scanner runs scan-2.plan, not scan-1.plan as before",
                      sl.joined(view([SVC_A, SVC_B], plan="scan-2.plan"), SVC_B, None, "scan-1.plan"))
        self.assertIn(f"the scanner counts no {SVC_B} channel", sl.joined(view([SVC_B], channels={}), SVC_B, None))

    def test_the_pick(self):
        self.assertEqual(sl.pick(view([SVC_A, SVC_B]), {SVC_A, SVC_B}, SVC_A), (SVC_B, "off-on"))
        self.assertEqual(sl.pick(view([SVC_A, SVC_B]), {SVC_A, SVC_B}, "other"), (SVC_B, "off-on"))
        self.assertEqual(sl.pick(view([SVC_A], worked={SVC_A: True, SVC_B: True}), {SVC_A}, SVC_A), (SVC_B, "on-off"))
        svc, why = sl.pick(view([SVC_A], worked={SVC_A: True, SVC_B: False}), {SVC_A}, SVC_A)
        self.assertIsNone(svc)
        self.assertIn("none can leave the scan", why)

    def test_scan_view_reads_the_scanner_s_receiver_only(self):
        self.assertIsNone(sl.scan_view({"ok": True, "receivers": [], "services": {}}))
        v = sl.scan_view({"ok": True, "receivers": [{"driver": "ale-scan", "reachable": True, "scanner": {
            "plan": "p", "state": "scan", "services": [SVC_B, SVC_A], "service_channels": {SVC_A: 2, "x": True}}}],
            "services": {SVC_A: {"worked": True}, SVC_B: {"worked": False}}})
        self.assertEqual((v["services"], v["channels"], v["worked"]), ([SVC_A, SVC_B], {SVC_A: 2},
                                                                       {SVC_A: True, SVC_B: False}))
        with self.assertRaises(RuntimeError):
            sl.scan_view({"ok": False, "reason": "no"})


class Run(unittest.TestCase):
    class NoScanner:
        station = "gangleri"

        def scan_status(self):
            return {"ok": True, "receivers": [], "services": {}}

    def test_no_station_with_a_scanner_fails(self):
        lines = []
        rc = sl.run({st: self.NoScanner() for st in sl.PAIR}, SVC_A, out=lines.append)
        self.assertEqual(rc, 1, lines)
        self.assertIn("gangleri: not run: no receiver there is driven by ale-scan", lines)
        self.assertIn("FAIL no station had a scanner and two services to move: the scan was checked on none", lines)

    def test_step_lines(self):
        self.assertEqual([sl.step_line(n) for n in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


FIXTURES = os.path.join(HERE, "fixtures", "test-services", "plans")
BASE = "qbase"   # the fake station's own one service: a template table under a made-up name


def tree(*dirs):
    """{path: bytes} of every file under dirs, names included: what byte-identical is checked against."""
    out = {}
    for d in dirs:
        for root, _, files in os.walk(d):
            for f in files:
                p = os.path.join(root, f)
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, os.path.dirname(d))] = fh.read()
    return out


class FakeStation:
    """A station with a scanner that works one service. Its tables directory, channel tables directory and station
    directory are real folders, and the test service goes in and out through the leg's own station script
    (TESTSVC_PY) run here, with no sudo and no restart: a "restart" reloads the tables, as gale-rx and the core do at
    start. The kiosk is the core's services row; each pick builds the scan set with tools/scan_set.py, as the
    controller does on services_on. gale-key loaded its tables before the step and is never restarted.
    The scanner is ale-scan as it runs on the stations: it scans only the services it was started with (its launcher's
    --services, the worked services at its start), and refuses a plan naming another. The controller is
    tools/scan_driver.py's own rule: a refusal that a restart mends (scan_driver.restarts_for) restarts the scanner,
    which starts with the worked services and the list; any other puts the list back (set_on's undo) and the scanner
    keeps its plan. The step restarts it too where test_args' restart_user names it (after the removal only). After the install the core turns the new worked service on, as the stations'
    cores did (choice 6, 2026-12-07T21:27Z log: "services worked afmars, amateur" before the check).
    fail_on: the pick of that number (1-based) raises, as a kiosk walk that fails does."""

    station = "gangleri"
    local = True

    def __init__(self, home, fail_on=None):
        import json
        import scan_set
        import services
        self.root, self.fail_on, self.picks, self.ops = home, fail_on, [], []
        self.station_dir = os.path.join(home, "station")
        self.sdir, self.cdir = os.path.join(home, "services"), os.path.join(home, "channels")
        for d in (self.sdir, self.cdir, os.path.join(self.station_dir, "local", "scan"),
                  os.path.join(self.station_dir, "plans", BASE)):
            os.makedirs(d, mode=0o755)
        os.chmod(os.path.join(self.station_dir, "local"), 0o700)
        with open(os.path.join(FIXTURES, "services", "amars.json")) as f:
            t = json.load(f)
        t.update(service=BASE)
        t["receive"]["scan_plan"] = f"plans/{BASE}/plan"
        with open(os.path.join(self.sdir, BASE + ".json"), "w") as f:
            json.dump(t, f, indent=2)
        with open(os.path.join(FIXTURES, "channels", "amars.json")) as f:
            c = json.load(f)
        c["service"] = BASE
        with open(os.path.join(self.cdir, BASE + ".json"), "w") as f:
            json.dump(c, f, indent=1)
        with open(os.path.join(FIXTURES, "amars", "plan")) as f:
            plan = f.read().replace("amars", BASE)
        with open(os.path.join(self.station_dir, "plans", BASE, "plan"), "w") as f:
            f.write(plan)
        for d, (fn,) in ((self.sdir, (BASE + ".json",)), (self.cdir, (BASE + ".json",))):
            os.chmod(os.path.join(d, fn), 0o644)
        self.services, self.scan_set = services, scan_set
        self.restart()
        self.key_tables = dict(self.tables)   # gale-key's, loaded at its start: never restarted by the step
        self.on = {BASE}
        self.scanner_services = {BASE}       # ale-scan's --services
        self.refusals, self.scanner_restarts = [], 0
        self.build()

    def restart(self):
        self.tables = self.services.load_all(self.sdir, owner_uid=os.getuid(), quiet=True)

    def build(self):
        """The controller's services_on: the list and the rescan; a plan naming a service the scanner was not started
        with is refused, and the list goes back."""
        import scan_driver
        names = [s for s in sorted(self.on) if s in self.tables]
        other = [s for s in names if s not in self.scanner_services]
        if other:
            why = f"plan: service {other[0]} is not one this scanner was started with (--services)"
            self.refusals.append(why)
            if not getattr(scan_driver, "restarts_for", lambda e: False)(why):
                return
            self.scanner_restarts += 1
            self.scanner_services = {s for s, t in self.tables.items() if t["worked"]}
        self.scan_set.write_on(self.station_dir, names)
        self.plan = os.path.basename(self.scan_set.build(self.tables, self.station_dir, on=names)["plan"])
        self.scanned = names

    def restarted(self, op):
        """What the step's restart does here: gale-rx and the core load the tables; the core turns a new worked
        service on; ale-scan, when the step restarts it, starts with the worked services and the list it kept."""
        was = set(self.tables)
        self.restart()
        if op == "install":
            self.on |= {s for s, t in self.tables.items() if t["worked"] and s not in was}
        if any(u.startswith("ale-scan") for u in sl.test_args(op).get("restart_user", [])):
            self.scanner_services = {s for s, t in self.tables.items() if t["worked"]}
            on = self.scan_set.read_on(self.tables, self.station_dir)
            self.plan = os.path.basename(self.scan_set.build(self.tables, self.station_dir, on=on)["plan"])
            self.scanned = on
        self.build()   # the core gives the controller its list at its start

    def scan_status(self):
        counts = {}
        for s in self.scanned:
            p = self.scan_set.merge_plan.read_plan(self.scan_set.under_station(
                self.station_dir, self.tables[s]["receive"]["scan_plan"], s), s)
            counts[s] = len(p["chan"])
        return {"ok": True, "receivers": [{"driver": "ale-scan", "reachable": True, "scanner": {
            "plan": self.plan, "state": "scan", "services": list(self.scanned), "service_channels": counts}}],
            "services": {n: {"worked": t["worked"]} for n, t in self.tables.items()}}

    def emcon_released(self, out):
        """The step's own restart of the core left the station in EMCON (tests/test_emcon_start.py has the proof)."""
        self.emcon_releases = getattr(self, "emcon_releases", 0) + 1
        return getattr(self, "emcon_rc", 0)

    def worked(self):
        return set(self.on)

    def pick(self, want):
        self.picks.append(sorted(want))
        if self.fail_on is not None and len(self.picks) == self.fail_on:
            raise RuntimeError("the question did not close after y")
        for s in want:
            if s not in self.tables:
                raise RuntimeError(f"the core lists no service {s}")
        self.on = set(want)
        self.build()
        return ["F8", "F10", "x", "s", "Space", "Ctrl+Enter", "y"]

    def home(self):
        return []

    def test_service(self, op, **extra):
        import subprocess
        self.ops.append(op)
        args = sl.test_args(op, local_home=self.root, **extra)
        env = dict(os.environ, GREYBEARD_SERVICES_UNLOCKED="1")
        p = subprocess.run([sys.executable, "-I", "-"], input=sl.station_script(args), capture_output=True,
                           text=True, env=env, timeout=60)
        r = sl.answer(p)
        if op in ("install", "remove"):
            self.restarted(op)
        if op in ("remove", "unblock"):   # the scanner's start takes the one-shot skip
            once = os.path.join(self.station_dir, "local", "scan", "wwv-defer-once")
            self.skips = getattr(self, "skips", []) + [os.path.exists(once)]
            if os.path.exists(once):
                os.unlink(once)
        return r

    def key_refused(self, service, dial_hz):
        """gale-key's answer to a key order: its own tables, then the table's key rule."""
        if service not in self.key_tables:
            return f"no table for service {service}"
        return self.services.key_refusal(self.key_tables[service], dial_hz)

    def snapshot(self):
        return tree(self.sdir, self.cdir, os.path.join(self.station_dir, "local"))


class Ticks:
    """A clock that moves one second a read; sleep does nothing."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


class TestService(unittest.TestCase):
    """One service worked and no other table: the step brings in a test service, checks it, and takes it out."""

    def setUp(self):
        import tempfile
        tmp = os.environ.get("TMPDIR") or os.path.join(ROOT, ".t", "tmp")
        os.makedirs(tmp, exist_ok=True)
        self.home = tempfile.mkdtemp(prefix="scan-leg.", dir=os.path.realpath(tmp))
        import shutil
        self.addCleanup(shutil.rmtree, self.home, True)

    def check(self, io):
        lines = []
        rc = sl.station_check(io, BASE, lines.append, sleep=lambda s: None, clock=Ticks())
        return rc, "\n".join(lines)

    def test_one_service_installs_checks_and_removes_a_test_service_and_the_station_ends_byte_identical(self):
        io = FakeStation(self.home)
        before, plan0 = io.snapshot(), io.plan
        rc, out = self.check(io)
        self.assertEqual(rc, 0, out)
        svc = sorted(f[:-5] for f in os.listdir(os.path.join(FIXTURES, "services")))[0]
        self.assertEqual(io.ops, ["install", "remove", "settle"], out)
        self.assertIn(f"test service {svc} installed, receive and scan only", out)
        # the core turned it on at its restart (as on the stations), so it goes off and on again, then off for good
        self.assertEqual(io.picks, [[BASE], sorted([BASE, svc]), [BASE]])
        # the step did not restart the scanner: the controller did, when the kiosk turned the test service on
        self.assertEqual(len(io.refusals), 1, io.refusals)
        self.assertEqual(io.scanner_restarts, 1)
        self.assertIn(f"PASS gangleri: {svc} turned on on the kiosk", out)
        self.assertIn("it rejoined the scan", out)
        self.assertIn(f"PASS gangleri: {svc} turned off on the kiosk", out)
        self.assertIn(f"PASS gangleri: test service {svc} removed: the service tables, channel tables and scan folder "
                      "byte for byte as before", out)
        self.assertEqual(io.snapshot(), before, "the tables, channel tables and local/ byte for byte as before")
        self.assertNotIn(svc, io.tables)
        self.assertEqual((io.plan, io.on), (plan0, {BASE}))
        self.assertEqual(io.scanner_services, {BASE}, "the scanner started again with the station's own services")

    def test_a_failure_mid_check_still_removes_the_test_service(self):
        io = FakeStation(self.home, fail_on=2)   # the test service goes off; turning it on again fails
        before = io.snapshot()
        rc, out = self.check(io)
        self.assertEqual(rc, 1, out)
        svc = sorted(f[:-5] for f in os.listdir(os.path.join(FIXTURES, "services")))[0]
        self.assertIn(f"FAIL gangleri: turning {svc} on on the kiosk: RuntimeError", out)
        self.assertEqual(io.ops, ["install", "remove", "settle"], out)
        self.assertIn("removed: the service tables, channel tables and scan folder byte for byte as before", out)
        self.assertEqual(io.snapshot(), before)
        self.assertEqual(io.on, {BASE})

    def _remove_fails(self, io):
        real = io.test_service

        def broken(op, **extra):
            if op == "remove":
                io.ops.append(op)
                return {"ok": False, "why": "gale-rx.service did not restart: Job for gale-rx.service failed."}
            return real(op, **extra)
        io.test_service = broken

    def test_a_removal_that_fails_after_a_passing_check_is_a_harness_fault(self):
        """Finding 5 (choice 6, 2026-12-10, #202): every check passed and the fixture's removal failed: exit 5, not 1."""
        io = FakeStation(self.home)
        self._remove_fails(io)
        rc, out = self.check(io)
        self.assertEqual(rc, sl.HARNESS, out)
        self.assertIn("HARNESS FAULT gangleri: test service", out)
        self.assertIn("it rejoined the scan", out)

    def test_a_failed_check_outranks_a_removal_that_fails(self):
        io = FakeStation(self.home, fail_on=2)
        self._remove_fails(io)
        rc, out = self.check(io)
        self.assertEqual(rc, 1, out)
        self.assertEqual(sl.merge(sl.HARNESS, 1), 1)
        self.assertEqual(sl.merge(0, sl.HARNESS), sl.HARNESS)
        self.assertEqual(sl.merge(0, 0), 0)

    def test_the_test_service_never_keys(self):
        io = FakeStation(self.home)
        seen = {}
        pick = io.pick

        def watch(want):   # while the test service is installed: its table as the controller loaded it
            for s in set(want) - {BASE}:
                seen[s] = io.tables[s]
            return pick(want)
        io.pick = watch
        rc, out = self.check(io)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(seen), 1, out)
        (svc, table), = seen.items()
        import json
        with open(os.path.join(FIXTURES, "channels", svc + ".json")) as f:
            dials = [c["dial_hz"] for c in json.load(f)["channels"]]
        self.assertIs(table["transmit"], False)
        self.assertEqual(table["messages"]["automatic_modes"], [])
        self.assertFalse(table["keying"].get("step0_bench", False))
        self.assertIsNone(table["receive"]["park_channel"])
        for hz in dials:
            self.assertEqual(io.services.key_refusal(table, hz), f"service {svc} only receives")
            self.assertEqual(io.key_refused(svc, hz), f"no table for service {svc}", "gale-key is never restarted")
        for k in ("word_log", "captures", "spool", "store", "fallback"):
            self.assertFalse(table["data"][k].startswith(("<terminal>", "/")), "never the store")

    def test_a_killed_run_s_test_service_is_taken_out_first_next_run(self):
        io = FakeStation(self.home)
        before = io.snapshot()
        r = io.test_service("install", candidates=sl.test_candidates())   # killed here: never taken out
        self.assertTrue(r.get("ok"), r)
        svc = r["service"]
        io.pick({BASE, svc})
        self.assertNotEqual(io.snapshot(), before)
        lines = []
        left = sl.cleanup({"gangleri": io, "har": Run.NoScanner()}, lines.append, sleep=lambda s: None, clock=Ticks())
        out = "\n".join(lines)
        self.assertEqual(left, {"gangleri": 0}, out)
        self.assertIn(f"gangleri: a test service from an earlier run is left ({svc}): removed first", out)
        self.assertEqual(io.snapshot(), before, out)
        self.assertEqual(io.on, {BASE})

    def test_a_kiosk_restore_that_fails_is_a_failure_not_a_note_on_a_pass(self):
        """#203 item 5: the services could not be set back first went into the PASS line's note."""
        io = FakeStation(self.home)
        r = io.test_service("install", candidates=sl.test_candidates())
        svc = r["service"]
        io.pick({BASE, svc})

        def broken(want):
            raise RuntimeError("the kiosk did not answer")
        io.pick = broken
        lines = []
        left = sl.cleanup({"gangleri": io, "har": Run.NoScanner()}, lines.append, sleep=lambda s: None, clock=Ticks())
        out = "\n".join(lines)
        self.assertEqual(left, {"gangleri": sl.HARNESS}, out)   # a fixture's restore: a harness fault (finding 5)
        self.assertIn("FAIL gangleri: test service", out)
        self.assertIn("HARNESS FAULT gangleri: test service", out)
        self.assertIn("the services could not be set back first: RuntimeError: the kiosk did not answer", out)
        self.assertNotIn("PASS gangleri: test service", out)

    def _removal_after(self, gone):
        """Install a test service on a station whose scan folder holds wwv-defer-once and other.txt; the scanner's
        restart takes `gone` from the folder; then the removal and the settle's comparison with the snapshot (its answer)."""
        io = FakeStation(self.home)
        scan = os.path.join(io.station_dir, "local", "scan")
        for n in ("wwv-defer-once", "other.txt"):
            with open(os.path.join(scan, n), "w") as f:
                f.write(n)
        r = io.test_service("install", candidates=sl.test_candidates())
        self.assertTrue(r.get("ok"), r)
        os.unlink(os.path.join(scan, gone))
        r = io.test_service("remove")
        self.assertTrue(r.get("ok"), r)
        return io.test_service("settle")

    def test_a_removal_whose_only_difference_is_the_taken_wwv_defer_file_is_clean(self):
        r = self._removal_after("wwv-defer-once")
        self.assertTrue(r.get("ok"), r)

    def _scan_file(self, io, name):
        return os.path.join(io.station_dir, "local", "scan", name)

    def test_unblock_preserves_a_scanner_already_back_in_scan(self):
        from unittest.mock import patch
        import json
        import subprocess
        io = FakeStation(self.home)
        args = sl.test_args("unblock", local_home=self.home, units_live=True, restart_user=["ale-scan.service"])
        with patch("socket.socket") as sock, patch("subprocess.run") as run:
            sock.return_value.__enter__.return_value.makefile.return_value.readline.return_value = json.dumps(
                {"ok": True, "receivers": [{"reachable": True, "scanner": {"state": "scan"}}]})
            run.return_value = subprocess.CompletedProcess([], 0, "ActiveState=active\n", "")
            with patch("builtins.print") as answer, self.assertRaises(SystemExit):
                exec(sl.station_script(args), {})
            self.assertTrue(json.loads(answer.call_args.args[0])["ok"])
            self.assertFalse(any("restart" in c.args[0] for c in run.call_args_list))
        self.assertTrue(os.path.isfile(self._scan_file(io, "wwv-defer-leg")))

    def test_the_removal_restarts_the_scanner_past_its_opening_wwv_block(self):
        """The stopped scanner gets a one-shot leg marker before its restart."""
        io = FakeStation(self.home)
        self.assertTrue(io.test_service("install", candidates=sl.test_candidates()).get("ok"))
        self.assertEqual(getattr(io, "skips", []), [], "the install restarts no scanner")
        self.assertTrue(io.test_service("remove").get("ok"))
        self.assertEqual(io.skips, [True], "the skip was in place when the scanner restarted")
        self.assertTrue(io.test_service("settle").get("ok"))

    def test_the_removal_leaves_a_wwv_off_hold_alone_and_writes_no_skip(self):
        io = FakeStation(self.home)
        with open(self._scan_file(io, "wwv-off"), "w") as f:
            f.write("hold\n")
        self.assertTrue(io.test_service("install", candidates=sl.test_candidates()).get("ok"))
        self.assertTrue(io.test_service("remove").get("ok"))
        with open(self._scan_file(io, "wwv-off")) as f:
            self.assertEqual(f.read(), "hold\n")
        self.assertEqual(io.skips, [False])

    def test_a_removal_with_any_other_file_gone_from_the_scan_folder_still_fails(self):
        r = self._removal_after("other.txt")
        self.assertFalse(r.get("ok"), r)
        self.assertIn("other.txt", r.get("why", ""))

    def test_run_switches_in_the_scan_folder_are_no_station_state(self):
        """wwv-off (tools/wwv_hold.py) and wwv-defer-once belong to the run: a snapshot taken while they were there,
        by this code or by an earlier run's (state.json written before they were left out), compares clean once they
        are gone."""
        import json
        io = FakeStation(self.home)
        scan = os.path.join(io.station_dir, "local", "scan")
        for n in ("wwv-off", "wwv-defer-once"):
            with open(os.path.join(scan, n), "w") as f:
                f.write(n)
        r = io.test_service("install", candidates=sl.test_candidates())
        self.assertTrue(r.get("ok"), r)
        marks = [os.path.join(d, "state.json") for d, _, fs in os.walk(os.path.join(io.station_dir, "local"))
                 if "state.json" in fs]
        self.assertEqual(len(marks), 1, marks)
        with open(marks[0]) as f:
            st = json.load(f)
        st["snapshot"]["scan"].update({"wwv-off": "x", "wwv-defer-once": "y"})   # an older run's snapshot
        with open(marks[0], "w") as f:
            json.dump(st, f)
        for n in ("wwv-off", "wwv-defer-once"):
            os.unlink(os.path.join(scan, n))
        self.assertTrue(io.test_service("remove").get("ok"))
        r = io.test_service("settle")
        self.assertTrue(r.get("ok"), r)

    FAKE_SYSTEMCTL = """#!/bin/sh
# a unit with StartLimitBurst=5: the sixth restart since the last reset-failed is refused (start-limit-hit)
d="$HOME/sysd"; mkdir -p "$d"
[ "$1" = --user ] && shift
verb="$1"; shift
for u in "$@"; do :; done
case "$verb" in
  reset-failed) [ -n "$FAKE_NO_RESET" ] || rm -f "$d/n-$u" ;;
  restart) n=$(cat "$d/n-$u" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$d/n-$u"
           echo "$verb $u" >> "$d/calls"
           if [ $n -gt 5 ]; then echo "Result=start-limit-hit" > "$d/result"; echo "Job for $u failed." >&2; exit 1; fi ;;
  show) echo "Result=$(sed s/Result=// "$d/result" 2>/dev/null || echo success)"; echo "ActiveState=failed" ;;
esac
exit 0
"""

    def limited(self, restarted_before, no_reset=False):
        """A station whose gale-rx has been restarted restarted_before times in the window: the removal's and the
        install's restarts go through a fake systemctl that refuses the sixth."""
        io = FakeStation(self.home)
        b = os.path.join(self.home, "bin")
        os.makedirs(os.path.join(self.home, "sysd"))
        os.makedirs(b)
        with open(os.path.join(b, "systemctl"), "w") as f:
            f.write(self.FAKE_SYSTEMCTL)
        os.chmod(os.path.join(b, "systemctl"), 0o755)
        with open(os.path.join(self.home, "sysd", "n-gale-rx.service"), "w") as f:
            f.write(f"{restarted_before}\n")
        env = {"HOME": self.home, "PATH": b + os.pathsep + os.environ["PATH"]}
        if no_reset:
            env["FAKE_NO_RESET"] = "1"
        patch = __import__("unittest.mock").mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        return io

    def test_the_harness_restarts_cannot_trip_the_start_limit(self):
        """#202: choice 6 restarted gale-rx five times before the install and the removal; the sixth was refused and
        gale-rx stayed down. reset-failed before each restart (the unit's limits are left alone)."""
        io = self.limited(5)
        r = io.test_service("install", candidates=sl.test_candidates(), restart=["gale-rx.service"])
        self.assertTrue(r.get("ok"), r)
        r = io.test_service("remove", restart=["gale-rx.service"])
        self.assertTrue(r.get("ok"), r)
        with open(os.path.join(self.home, "sysd", "calls")) as f:
            self.assertEqual(f.read().split("\n")[:-1], ["restart gale-rx.service"] * 2)

    def test_a_restart_systemd_still_refuses_is_reported_with_its_result(self):
        io = self.limited(5, no_reset=True)
        r = io.test_service("install", candidates=sl.test_candidates(), restart=["gale-rx.service"])
        self.assertFalse(r.get("ok"), r)
        self.assertIn("gale-rx.service did not restart", r["why"])
        self.assertIn("Result=start-limit-hit", r["why"], "systemctl show's Result is in the report")

    def test_a_scanner_inside_a_wwv_block_is_restarted_past_it_not_waited_out(self):
        io = FakeStation(self.home)
        real, calls = io.scan_status, []
        in_block = lambda: len(calls) < 400 and not getattr(io, "skips", [])

        def status(state=None):
            calls.append(1)
            r = real()
            r["receivers"][0]["scanner"]["state"] = state or ("wwv" if in_block() else "scan")
            return r
        io.scan_status = status
        self.assertEqual(sl.wait_ready(io, 180, lambda s: None, Ticks()), "")
        self.assertEqual(io.skips, [True], "the scanner is restarted past the block, once")
        self.assertLess(len(calls), 20, "and the block is not waited out")
        io.skips = []
        io.scan_status = lambda: status("wwv")
        why = sl.wait_ready(io, 180, lambda s: None, Ticks())
        self.assertIn("reads state wwv", why, "a block that survives the restart fails at the ordinary cap")
        self.assertEqual(io.skips, [True])

    def test_no_wait_is_over_the_ordinary_cap_for_a_wwv_block(self):
        """#203 item 7: WWV_WAIT_S (1600 s) is gone, and wait_ready takes no cap of its own for a block."""
        self.assertFalse(hasattr(sl, "WWV_WAIT_S"))
        import inspect
        self.assertEqual(list(inspect.signature(sl.wait_ready).parameters), ["io", "cap_s", "sleep", "clock"])

    def test_any_other_state_still_fails_at_the_cap(self):
        io = FakeStation(self.home)
        real = io.scan_status
        io.scan_status = lambda: dict(real(), receivers=[dict(real()["receivers"][0], scanner=dict(
            real()["receivers"][0]["scanner"], state="idle"))])
        t = Ticks()
        why = sl.wait_ready(io, 180, lambda s: None, t)
        self.assertIn("reads state idle", why)
        self.assertLess(t.t, 400)

    def test_two_services_worked_keep_today_s_path(self):
        io = FakeStation(self.home)
        io.ops = []
        io.worked = lambda: {BASE, "qother"}
        rc, out = self.check(io)
        self.assertEqual(io.ops, [], "no test service when two are worked")

    def test_the_candidates_are_the_template_s_three_made_receive_only(self):
        c = sl.test_candidates()
        self.assertEqual([x["name"] for x in c],
                         sorted(f[:-5] for f in os.listdir(os.path.join(FIXTURES, "services"))))
        for x in c:
            self.assertIn('"transmit": false', x["table"])
            self.assertTrue(x["body"].startswith("window "), x["name"])


def load_tests(loader, tests, pattern):
    """RealController takes ScannerUnder's set-up, not its tests (or Controller's): only its own test_leg_*."""
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromNames(
        [n for n in loader.getTestCaseNames(RealController) if n.startswith("test_leg_")], RealController))
    for cls in (Views, Run, TestService):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    return suite


if __name__ == "__main__":
    t0 = time.monotonic()
    unittest.main()
