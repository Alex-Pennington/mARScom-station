#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/eng_takeover.py (design-v2 A, and the PTT and dial parts of C) against a fake host: a fake systemd (unit
states and a call log), a fake gale-key and core, a fake PTT port, a fake dial. No station, no root, no systemd.

The two systemd-run behaviours not proven live (the exit code through --wait --pipe; ExecStopPost= on a transient
unit) are covered by a fake systemd-run here, and by what the take-over does when either is missing: the guard's own
loop leaves, and enter reads the station after systemd-run returns (after_guard)."""
import io
import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import unittest.mock
from contextlib import redirect_stderr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import eng_takeover as et  # noqa: E402


class FakePort:
    def __init__(self, stuck_high=False):
        self.rts = self.dtr = False
        self.stuck_high = stuck_high
        self.events = []
        self.closed = False
        self.fd = None

    def clear_all(self):
        self.events.append("clear")
        if not self.stuck_high:
            self.rts = self.dtr = False

    def lines(self):
        return {"rts": self.rts, "dtr": self.dtr}

    def close(self):
        self.events.append("close")
        self.closed = True


class FakeHost:
    """The Host surface TakeOver uses. Every act is logged in self.log, in order."""

    def __init__(self, station="gangleri", tmp=None, real_clock=False):
        self.station = station
        self.user = "stationuser"
        self.tmp = tmp
        self.pw = types.SimpleNamespace(pw_dir=tmp or "/nonexistent", pw_uid=os.getuid(), pw_gid=os.getgid())
        self.marker = os.path.join(tmp or "/nonexistent", "run", "active")
        self.state_dir = os.path.join(tmp or "/nonexistent", "state")
        self.port = None
        self.log = []
        self.units = {}
        for scope, unit in et.PLAN[station]:
            self.units[(scope, unit)] = "active"
        self.units[("system", "gale-kiosk-fallback.service")] = "inactive"  # OnFailure='s oneshot: not running
        self.units[("user", "ale-world.path")] = "not-found"
        for u in et.ROUNDTRIP_UNITS:
            self.units[("system", u)] = "inactive"
        self.units[("user", et.DECODE_UNIT)] = "inactive"
        self.units[("user", "ale-catchup.service")] = "inactive"
        self.busy_polls = {}  # (scope, unit): how many more shows read it active
        self.freezer = {}  # (scope, unit): FreezerState, "running" when not given
        self.no_start = set()  # units that do not come up when started
        self.no_stop = set()  # (scope, unit) that keep running when stopped
        self.keyed = False
        self.gk_answers = True
        self.dummy_load = True
        self.dummy_load_after = None  # what the interlock reads after the leave, when not as before
        self.state = None
        self.boot = "boot-1"
        self.marker_on = False
        self.dial = {"hz": 7000000, "mode": "DIG", "label": "CH1", "service": "amateur"}
        self.dial_result = ("set", "set CH1")
        self.port_factory = FakePort
        self.guard_state = "inactive"
        self.clock = 1_800_000_000.0
        self.real_clock = real_clock
        self.spawned = []

    # systemd
    def show(self, scope, unit):
        st = self.units.get((scope, unit), "not-found")
        if st == "not-found":
            return {"LoadState": "not-found", "ActiveState": "inactive"}
        fr = self.freezer.get((scope, unit), "running")
        n = self.busy_polls.get((scope, unit), 0)
        if n:
            self.busy_polls[(scope, unit)] = n - 1
            return {"LoadState": "loaded", "ActiveState": "active", "FreezerState": fr}
        return {"LoadState": "loaded", "ActiveState": st, "FreezerState": fr}

    def stop(self, scope, unit):
        self.log.append(("stop", scope, unit))
        if (scope, unit) not in self.no_stop:
            self.units[(scope, unit)] = "inactive"
        if unit == et.SCANNER_UNIT and ("system", et.SDRPLAY_UNIT) in self.units:
            self.units[("system", et.SDRPLAY_UNIT)] = "inactive"  # the launcher's stop_sdrplay on its way out
        return 0, ""

    def start(self, scope, units):
        self.log.append(("start", scope, tuple(units)))
        for u in units:
            if self.marker_on and u in et.DROPINS[self.station][scope]:
                continue  # the drop-in: skipped
            if u not in self.no_start:
                self.units[(scope, u)] = "active"
        return 0, ""

    def reset_failed(self, scope, units):
        self.log.append(("reset-failed", scope, tuple(units)))

    def gale_key_status(self):
        if self.units.get(("system", "gale-key.service")) != "active" or not self.gk_answers:
            return None
        dl = self.dummy_load
        if self.dummy_load_after is not None and any(a[0] == "start" for a in self.log):
            dl = self.dummy_load_after
        return {"ok": True, "keyed": self.keyed, "lines": {"rts": False, "dtr": False},
                "interlock": {"dummy_load": {"ok": dl, "why": ""}}}

    def core_status(self):
        return None  # no message core answers in a test

    # state and marker
    def state_read(self):
        return None if self.state is None else json.loads(json.dumps(self.state))

    def state_write(self, obj):
        self.log.append(("state", obj.get("phase")))
        self.state = json.loads(json.dumps(obj))

    def state_remove(self):
        self.log.append(("state-remove",))
        self.state = None

    def boot_id(self):
        return self.boot

    def marker_exists(self):
        return self.marker_on

    def marker_write(self, sid, started):
        self.log.append(("marker", sid))
        self.marker_on = True

    def marker_remove(self):
        self.log.append(("marker-remove",))
        self.marker_on = False

    def tty_write(self, text):
        self.log.append(("tty", text))

    def ptt_open(self):
        self.log.append(("ptt-open",))
        self.port = self.port_factory()
        return self.port

    def dial_read(self):
        self.log.append(("dial-read",))
        if isinstance(self.dial, Exception):
            raise self.dial
        return dict(self.dial)

    def dial_set(self, dial, via_controller):
        self.log.append(("dial-set", "controller" if via_controller else "direct", dial.get("label")))
        return self.dial_result

    def guard_unit_state(self):
        return self.guard_state

    def stop_guard_unit(self):
        self.log.append(("stop-guard",))
        return 0, ""

    def unit_procs(self):
        return []

    def spawn(self, cmd, env, pass_fds):
        self.log.append(("spawn",))
        self.spawned.append(env)
        return subprocess.Popen(cmd, env=dict(os.environ, **env), pass_fds=pass_fds, start_new_session=True,
                                stdin=subprocess.DEVNULL)

    def now(self):
        return time.time() if self.real_clock else self.clock

    def sleep(self, s):
        if self.real_clock:
            time.sleep(s)
        else:
            self.clock += s

    # helpers for the tests
    def acts(self, *kinds):
        return [a for a in self.log if a[0] in kinds]


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with redirect_stderr(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


class Enter(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.t = et.TakeOver(self.h, wait_s=60, verify_s=10, poll_s=1)

    def assert_refused_nothing_changed(self, h, needle):
        t = et.TakeOver(h, wait_s=60, verify_s=10)
        with self.assertRaises(et.Refused) as cm:
            quiet(t.enter)
        self.assertIn(needle, str(cm.exception))
        self.assertEqual(h.acts("stop", "marker", "state", "ptt-open", "dial-read", "tty"), [])

    def test_refusals(self):
        cases = [
            ("marker", lambda h: setattr(h, "marker_on", True), "a take-over is active"),
            ("saved", lambda h: setattr(h, "state", {"session": "old"}), "a saved take-over state exists"),
            ("roundtrip", lambda h: h.units.__setitem__(("system", "gale-roundtrip.service"), "activating"),
             "a round trip runs"),
            ("preflight", lambda h: h.units.__setitem__(("system", "gale-roundtrip-preflight.service"), "active"),
             "a round trip runs"),
            ("keyed", lambda h: setattr(h, "keyed", True), "gale-key reads keyed"),
            ("gale-key silent", lambda h: setattr(h, "gk_answers", False), "does not answer its status"),
        ]
        for name, set_up, needle in cases:
            with self.subTest(name):
                h = FakeHost()
                set_up(h)
                self.assert_refused_nothing_changed(h, needle)

class Leave(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.t = et.TakeOver(self.h, wait_s=60, verify_s=10, poll_s=1)

    def entered(self):
        quiet(self.t.enter, "s1")
        self.h.log.clear()

    def test_a_marker_with_no_state(self):
        self.h.marker_on = True
        rc, err = quiet(self.t.leave)
        self.assertEqual(rc, et.EXIT_FAIL)
        self.assertFalse(self.h.marker_on)
        self.assertEqual(self.h.acts("start"), [])


class Sdrplay(unittest.TestCase):
    """ale-scan's launcher stops sdrplay.service when ale-scan stops; rsp2-record refuses without it. Enter starts
    it again after the stops; leave leaves it to ale-scan's start."""

    def setUp(self):
        self.h = FakeHost()
        self.h.units[("system", et.SDRPLAY_UNIT)] = "active"
        self.t = et.TakeOver(self.h, wait_s=60, verify_s=5, poll_s=1)

class DecodeTransient(unittest.TestCase):
    """gale-rx-decode depends on nothing the take-over stops (tools/gale_rx.py decode: files, the modem binaries,
    the store's event lines): enter does not wait for it, nothing stops it, and status reports it."""

    def setUp(self):
        self.h = FakeHost()
        self.h.units[("user", et.DECODE_UNIT)] = "active"
        self.t = et.TakeOver(self.h, wait_s=60, verify_s=5, poll_s=1)

    def test_status_reports_it_frozen_or_not(self):
        for freezer in ("running", "frozen"):
            with self.subTest(freezer=freezer):
                self.h.freezer[("user", et.DECODE_UNIT)] = freezer
                out = io.StringIO()
                with unittest.mock.patch.object(sys, "stdout", out):
                    rc = self.t.status()
                self.assertEqual(rc, et.EXIT_OK)
                self.assertEqual(json.loads(out.getvalue())["decode"], {"active": "active", "freezer": freezer})

    def test_status_with_no_decode(self):
        self.h.units[("user", et.DECODE_UNIT)] = "inactive"
        out = io.StringIO()
        with unittest.mock.patch.object(sys, "stdout", out):
            self.t.status()
        self.assertEqual(json.loads(out.getvalue())["decode"]["active"], "inactive")


class AfterReboot(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.t = et.TakeOver(self.h, wait_s=60, verify_s=10)
        quiet(self.t.enter, "s1")
        # the reboot: /run is empty, the appliance came up, the PTT port's holder is gone
        self.h.marker_on = False
        self.h.port = None
        self.h.boot = "boot-2"
        self.h.log.clear()

SESSION_PY = r"""
import os, sys, time
sys.path.insert(0, os.environ["TOOLS"])
import eng_takeover
s = eng_takeover.session()
mode = os.environ["MODE"]
with open(os.environ["OUT"], "w") as f:
    f.write("%s %s %s\n" % (s.id, s.ptt_fd, int(s.left_s() > 0)))
if mode == "beat-exit":
    for _ in range(4):
        s.beat(); time.sleep(0.1)
    sys.exit(int(os.environ.get("RC", "0")))
if mode == "silent":
    time.sleep(60)
if mode == "beat-forever":
    while True:
        s.beat(); time.sleep(0.1)
"""


class Guard(unittest.TestCase):
    """The guard with a real child process as the session, a fake port and the fake host."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eng-guard.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.h = FakeHost(tmp=self.tmp, real_clock=True)
        self.t = et.TakeOver(self.h, wait_s=5, verify_s=2, poll_s=0.05)
        self.out = os.path.join(self.tmp, "session.out")
        self.patch("HEARTBEAT_STALE_S", 0.6)
        self.patch("END_GRACE_S", 1.0)
        self.setup_port_log()

    def patch(self, name, value):
        orig = getattr(et, name)
        setattr(et, name, value)
        self.addCleanup(setattr, et, name, orig)

    def run_guard(self, mode, rc="0", stop=lambda: False):
        cmd = [sys.executable, "-I", "-c", SESSION_PY]
        os.environ.update(TOOLS=os.path.join(ROOT, "tools"), MODE=mode, OUT=self.out, RC=rc)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("TOOLS", "MODE", "OUT", "RC")])
        return quiet(self.t.guard, cmd, stop, None, "g1")

    def port_events(self):
        return [a[1] for a in self.h.log if a[0] == "port"]

    def test_the_default_ceiling_is_unchanged(self):
        self.assertEqual(et.CEILING_S, 3600.0)
        self.assertIsNone(self.t.ceiling_s)
        self.assertEqual(et.parse_args(["enter", "--", "x"]).ceiling_s, None)
        self.assertEqual(et.parse_args(["enter", "--stdin", "--ceiling-s", "7200", "--", "x"]).ceiling_s, 7200.0)

    def setup_port_log(self):
        h = self.h

        class LoggedPort(FakePort):
            def clear_all(self):
                h.log.append(("port", "clear"))
                super().clear_all()

            def close(self):
                h.log.append(("port", "close"))
                super().close()
        h.port_factory = LoggedPort



class SessionApi(unittest.TestCase):
    def test_session_outside_a_take_over(self):
        self.assertIsNone(et.session({}))
        self.assertIsNone(et.session({"GREYBEARD_ENG_SESSION": "x"}))

    def test_session_reads_the_guard_s_environment_and_beats(self):
        r, w = os.pipe()
        try:
            s = et.session({"GREYBEARD_ENG_SESSION": "abc", "GREYBEARD_ENG_HB_FD": str(w), "GREYBEARD_ENG_PTT_FD": "7",
                            "GREYBEARD_ENG_DEADLINE": "2000000000", "GREYBEARD_ENG_STATION": "gangleri"})
            self.assertEqual((s.id, s.ptt_fd, s.station), ("abc", 7, "gangleri"))
            self.assertTrue(s.beat())
            self.assertEqual(os.read(r, 10), b".")
            self.assertEqual(s.left_s(now=1999999990), 10)
        finally:
            os.close(r)
        self.assertFalse(s.beat(), "the guard's end closed")
        os.close(w)

    def test_marker_session(self):
        d = tempfile.mkdtemp(prefix="eng-m.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "active")
        self.assertIsNone(et.marker_session(p))
        with open(p, "w") as f:
            f.write("session=abc\nstarted=2026-12-04T00:00:00Z\n")
        self.assertEqual(et.marker_session(p), "abc")


def fake_systemd_run(argv, exit_code_lost=False, no_stop_post=False):
    """A stand-in for systemd-run --wait --pipe: runs the main command (here a python callable stands for the guard),
    then ExecStopPost= unless it is absent; returns the main command's exit code, or 0 when it is lost."""
    props = [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]
    post = [p.split("=", 1)[1] for p in props if p.startswith("ExecStopPost=")]
    main_cmd = argv[argv.index("--") + 1:]
    return main_cmd, (post[0] if post and not no_stop_post else None), exit_code_lost


class SystemdRun(unittest.TestCase):
    """The behaviours of systemd-run not proven live: covered by the fake, and safe without them."""

    def test_stdin_reaches_the_session_only_when_asked(self):
        argv = et.systemd_run_argv(["python3", "-I", "tools/x.py"], 600, 120)
        self.assertNotIn("--stdin", argv)
        main_cmd, _post, _ = fake_systemd_run(et.systemd_run_argv(["python3", "-I", "tools/x.py"], 600, 120, True))
        g = et.parse_args(main_cmd[3:])
        self.assertEqual((g.op, g.stdin, g.cmd), ("guard", True, ["python3", "-I", "tools/x.py"]))
        self.assertTrue(et.parse_args(["enter", "--stdin", "--", "x"]).stdin)
        self.assertFalse(et.parse_args(["enter", "--", "x"]).stdin)
        import getpass
        import unittest.mock
        h = et.Host("gangleri", getpass.getuser())
        seen = []
        with unittest.mock.patch.object(et.subprocess, "Popen", lambda cmd, **kw: seen.append(kw["stdin"])), \
                unittest.mock.patch.object(et.os, "geteuid", lambda: 1000):
            h.spawn(["x"], {}, ())
            h.session_stdin = True
            h.spawn(["x"], {}, ())
        self.assertEqual(seen, [et.subprocess.DEVNULL, None])

    def test_the_session_takes_the_station_s_audio_group(self):
        """Gangleri's CODEC is root:scu17-audio 0660 and nobody is in the group: the session gets it beside gale-ptt."""
        import getpass
        import unittest.mock
        gids = {et.PTT_GROUP: 4001, "scu17-audio": 4002, "audio": 4003}

        def getgrnam(name):
            if name not in gids:
                raise KeyError(name)
            return types.SimpleNamespace(gr_gid=gids[name])
        for station, want, missing in (("gangleri", {4001, 4002}, False), ("har", {4001, 4003}, False),
                                       ("gangleri", None, True)):
            with self.subTest(station=station, missing=missing):
                h = et.Host(station, getpass.getuser())
                seen = []
                look = (lambda n: getgrnam(n) if n != "scu17-audio" else (_ for _ in ()).throw(KeyError(n))) \
                    if missing else getgrnam
                with unittest.mock.patch.object(et.subprocess, "Popen", lambda cmd, **kw: seen.append(kw)), \
                        unittest.mock.patch.object(et.os, "geteuid", lambda: 0), \
                        unittest.mock.patch.object(et.os, "getgrouplist", lambda u, g: [g]), \
                        unittest.mock.patch.object(et.grp, "getgrnam", look):
                    if missing:
                        with self.assertRaises(et.Failed) as cm:
                            h.spawn(["x"], {}, ())
                        self.assertIn("no group scu17-audio", str(cm.exception))
                        continue
                    h.spawn(["x"], {}, ())
                self.assertTrue(want <= set(seen[0]["extra_groups"]))
                if station == "har":  # Har's cards are root:audio, so it takes audio and never Gangleri's group
                    self.assertNotIn(4002, seen[0]["extra_groups"])

    def test_the_transient_unit_s_argv(self):
        argv = et.systemd_run_argv(["python3", "-I", "tools/x.py"], 600, 120)
        self.assertEqual(argv[0], et.SYSTEMD_RUN)
        for a in (f"--unit={et.GUARD_UNIT}", "--wait", "--pipe", "--collect", "--service-type=exec"):
            self.assertIn(a, argv)
        main_cmd, post, _ = fake_systemd_run(argv)
        self.assertEqual(main_cmd[2:4], [et.SELF, "guard"])
        self.assertEqual(main_cmd[-3:], ["python3", "-I", "tools/x.py"])
        self.assertTrue(post.startswith("-"), "a failing ExecStopPost does not fail the unit")
        words = shlex.split(post[1:])
        o = et.parse_args(words[3:])
        self.assertEqual((o.op, o.stop_post), ("leave", True))
        g = et.parse_args(main_cmd[3:])
        self.assertEqual((g.op, g.cmd), ("guard", ["python3", "-I", "tools/x.py"]))

    def test_a_lost_exit_code_is_not_believed_while_the_station_is_not_handed_back(self):
        for name, set_up, want in (
                ("handed back", lambda h: None, 0),
                ("marker left", lambda h: setattr(h, "marker_on", True), et.EXIT_FAIL),
                ("state left", lambda h: setattr(h, "state", {"phase": "leave-failed"}), et.EXIT_FAIL),
                ("blocked", lambda h: (setattr(h, "marker_on", True),
                                       setattr(h, "state", {"phase": "leave-blocked"})), et.EXIT_PTT)):
            with self.subTest(name):
                h = FakeHost()
                set_up(h)
                t = et.TakeOver(h)
                self.assertEqual(quiet(t.after_guard, 0)[0], want, "systemd-run said 0")

    def test_the_session_s_code_passes_when_handed_back(self):
        t = et.TakeOver(FakeHost())
        self.assertEqual(quiet(t.after_guard, 3)[0], 3)
        self.assertEqual(quiet(t.after_guard, et.EXIT_REFUSED)[0], et.EXIT_REFUSED)

class CeilingArgument(unittest.TestCase):
    """--ceiling-s: the e17 held session only."""

    def refused(self, *argv):
        rc, err = quiet(et.main, list(argv))
        return rc == et.EXIT_REFUSED and "--ceiling-s" in err

    def test_it_needs_stdin_and_stays_in_range(self):
        self.assertTrue(self.refused("enter", "--ceiling-s", "7200", "--", "x"), "no --stdin")
        self.assertTrue(self.refused("enter", "--stdin", "--ceiling-s", "100", "--", "x"), "below the default")
        self.assertTrue(self.refused("enter", "--stdin", "--ceiling-s", str(et.CEILING_MAX_S + 1), "--", "x"))
        self.assertTrue(self.refused("guard", "--ceiling-s", "7200", "--", "x"))
        self.assertFalse(self.refused("enter", "--stdin", "--ceiling-s", "7200", "--", "x"),
                         "in range: not refused for the ceiling")

    def test_it_reaches_the_guard_only_when_asked(self):
        cmd = ["python3", "-I", "tools/x.py"]
        self.assertNotIn("--ceiling-s", et.systemd_run_argv(cmd, 600, 120, True))
        argv = et.systemd_run_argv(cmd, 600, 120, True, 7200)
        self.assertEqual(argv[argv.index("--ceiling-s") + 1], "7200")
        main_cmd, _post, _ = fake_systemd_run(argv)
        g = et.parse_args(main_cmd[3:])
        self.assertEqual((g.op, g.stdin, g.ceiling_s, g.cmd), ("guard", True, 7200.0, cmd))


class Files(unittest.TestCase):
    """Root never creates a file in a results, store or private dir: the only files this process writes are the
    marker and tty1; the state goes through a child as the station user (_state), 0700 dir and 0600 file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="eng-files.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def real_host(self):
        h = et.Host.__new__(et.Host)
        h.station, h.user = "gangleri", "stationuser"
        h.pw = types.SimpleNamespace(pw_dir=self.home, pw_uid=os.getuid(), pw_gid=os.getgid())
        h.marker = os.path.join(self.tmp, "run", "greybeard-eng", "active")
        h.tty = os.path.join(self.tmp, "tty1")
        open(h.tty, "w").close()
        h.state_dir = os.path.join(self.home, et.STATE_REL)
        h.port = None
        return h

    def test_state_and_marker_files(self):
        h = self.real_host()
        writes = []
        real_open = os.open

        def spy(path, flags, *a, **kw):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                writes.append(os.path.abspath(path))
            return real_open(path, flags, *a, **kw)
        os.open = spy
        try:
            h.state_write({"phase": "entering", "session": "x"})
            h.marker_write("x", "2026-12-04T00:00:00Z")
            h.tty_write(et.TTY_TEXT)
            h.marker_remove()
            h.tty_write("")
        finally:
            os.open = real_open
        for w in writes:
            self.assertFalse(w.startswith(self.home + os.sep), f"this process wrote {w} in the station user's home")
        self.assertTrue(all(w.startswith((os.path.dirname(h.marker), h.tty)) for w in writes), writes)
        p = os.path.join(h.state_dir, et.STATE_NAME)
        self.assertEqual(os.stat(h.state_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        self.assertEqual(h.state_read()["session"], "x")
        h.state_remove()
        self.assertIsNone(h.state_read())

    def test_the_marker_holds_the_session_and_the_start_only(self):
        h = self.real_host()
        h.marker_write("abc", "2026-12-04T00:00:00Z")
        self.assertEqual(os.stat(h.marker).st_mode & 0o777, 0o644)
        with open(h.marker) as f:
            self.assertEqual(f.read(), "session=abc\nstarted=2026-12-04T00:00:00Z\n")
        with open(h.tty, "rb") as f:
            self.assertEqual(f.read(), b"")

    def test_the_code_writes_no_other_file(self):
        """Every open for writing in eng_takeover.py is the marker's, tty1's or _state's (the station user's child)."""
        with open(et.SELF) as f:
            src = f.read()
        self.assertEqual(src.count("os.O_CREAT"), 2, "marker_write and state_main only")
        self.assertNotIn('open(path, "w"', src)
        self.assertNotIn("makedirs(self.state_dir", src)


class Plan(unittest.TestCase):
    def test_every_stopped_unit_has_the_drop_in(self):
        for st in et.PLAN:
            for scope, unit in et.PLAN[st]:
                if unit != "ale-world.path":
                    self.assertIn(unit, et.DROPINS[st][scope], (st, scope, unit))

    def test_the_round_trip_and_timer_started_units_have_it(self):
        g = et.DROPINS["gangleri"]
        for u in et.ROUNDTRIP_UNITS:
            self.assertIn(u, g["system"])
        for u in ("ale-catchup.service", "ale-health.service", "greybeard-health.service"):
            self.assertIn(u, g["user"])



class AudioGroup(unittest.TestCase):
    """A station set up by scripts/install.sh has no scu17-audio group: its cards are root:audio."""

    def spawn(self, groups, installed):
        def getgrnam(name):
            if name not in groups:
                raise KeyError(name)
            return types.SimpleNamespace(gr_gid=groups[name])
        base = os.environ.get("TMPDIR") or os.path.join(ROOT, ".t")
        os.makedirs(base, exist_ok=True)
        home = tempfile.mkdtemp(prefix="eng-home.", dir=base)
        self.addCleanup(shutil.rmtree, home, True)
        if installed:
            os.makedirs(os.path.join(home, et.INSTALL_STATE_REL))
            open(os.path.join(home, et.INSTALL_STATE_REL, installed), "w").close()
        got = {}
        host = et.Host("gangleri", pwd.getpwuid(os.getuid()).pw_name)
        host.pw = types.SimpleNamespace(pw_dir=home, pw_uid=os.getuid(), pw_gid=100)
        with unittest.mock.patch.object(et.os, "geteuid", lambda: 0), \
                unittest.mock.patch.object(et.os, "getgrouplist", lambda *a: [100]), \
                unittest.mock.patch.object(et.grp, "getgrnam", getgrnam), \
                unittest.mock.patch.object(et.subprocess, "Popen", lambda cmd, **kw: got.update(kw)):
            host.spawn(["x"], {}, ())
        return got["extra_groups"]

    def test_on_an_installed_station_the_audio_group_stands_in(self):
        for mark in ("installed.record", "owns-core"):
            self.assertEqual(self.spawn({"gale-ptt": 1, "audio": 3}, mark), [1, 3, 100])
        self.assertEqual(self.spawn({"gale-ptt": 1, "scu17-audio": 2, "audio": 3}, "installed.record"), [1, 2, 100])
        for groups, mark in (({"gale-ptt": 1}, "installed.record"), ({"gale-ptt": 1, "audio": 3}, None)):
            with self.assertRaises(et.Failed):
                self.spawn(groups, mark)


if __name__ == "__main__":
    unittest.main()
