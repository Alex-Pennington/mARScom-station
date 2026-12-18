#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/ldg_tuner_walk.py (the read-only AT-200PC walk) against tools/ldg_tuner_sim.py.

  python3 -I tests/test_ldg_tuner_walk.py

No serial port is opened and no device is touched: the tuner is the in-process simulator, gale-key
is a fake service on a Unix socket under $TMPDIR, and the holder scan reads a fake /proc.

Class CommandSet is the gate Alex asked for: it fails if the walk's command set includes the tuner's
tune or memory-tune commands, ant2 (the on-air antenna), or any gale-key request but status.

Command numbers are decimal, the manual's (ldg_tuner.OPS). The simulator echoes sets here
(echo_sets), so ant1 is answered with an antenna reply (parameter 0, port 1); class Antenna covers a
tuner that does not answer, one that reports port 2 (parameter 1) and one that sends anything else.
Class RawBytes covers the raw log.
"""
import ast
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_sim as sim  # noqa: E402
import ldg_tuner_walk as w  # noqa: E402

OPS = lt.OPS
FAST = dict(reply=0.2, quiet=0.03, after_quiet=0.02, resync=0.01, read_tries=2, settle=0.005)
WALK_SRC = os.path.join(REPO, "tools", "ldg_tuner_walk.py")
# The full sequence on a quiet tuner: 59, 64, rule 2's 60 then 10 (ANT1), rule 2's 60 then 57, 41,
# then 60, 61, 62.
HAPPY = [OPS["auto_off"], OPS["live_off"], OPS["fwd"], OPS["ant1"], OPS["fwd"], OPS["bypass"],
         OPS["version"], OPS["fwd"], OPS["ref"], OPS["swr"]]
UNKEYED = {"ok": True, "service": "gale-key", "keyed": False}
KEYED = {"ok": True, "service": "gale-key", "keyed": True}
ALL_REQUESTS = []  # every request any fake gale-key saw, across the suite: checked in CommandSet


class FixedProbe:
    def __init__(self, keyed=False):
        self.keyed, self.calls = keyed, 0

    def check(self):
        self.calls += 1
        return (True, "test: keyed") if self.keyed else (False, "test: not keyed")


class FakeGaleKey:
    """gale-key's service socket. replies: one per connection, in order (the last repeats): a dict
    (sent as JSON), bytes (sent raw), or None (closed with no answer)."""

    def __init__(self, path, replies):
        self.path, self.replies, self.requests = path, list(replies), []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(4)
        self.srv.settimeout(0.1)
        self._stop = threading.Event()
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def _run(self):
        n = 0
        while not self._stop.is_set():
            try:
                c, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with c:
                c.settimeout(1.0)
                buf = b""
                try:
                    while b"\n" not in buf:
                        d = c.recv(4096)
                        if not d:
                            break
                        buf += d
                except OSError:
                    pass
                req = json.loads(buf.split(b"\n", 1)[0]) if buf.strip() else None
                self.requests.append(req)
                ALL_REQUESTS.append(req)
                rep = self.replies[min(n, len(self.replies) - 1)]
                n += 1
                try:
                    if isinstance(rep, dict):
                        c.sendall(json.dumps(rep).encode() + b"\n")
                    elif isinstance(rep, bytes):
                        c.sendall(rep)
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        self.th.join(2)
        self.srv.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="walk.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key_path = os.path.join(self.tmp, "key.sock")
        self.gk = None
        self.opened = 0
        self.line = None

    def tearDown(self):
        if self.gk:
            self.gk.close()

    def gale_key(self, *replies):
        self.gk = FakeGaleKey(self.key_path, replies)
        return self.gk

    def ask(self):
        return lt.gale_key_status(self.key_path, 0.5)

    def open_line(self, **beh):
        beh.setdefault("echo_sets", True)  # the tuner answers ant1 with its antenna reply

        def opener():
            self.opened += 1
            self.line = sim.SimLine(**beh)
            return self.line
        return opener

    def run_walk(self, *, probe=None, opener=None, held=None, daemon=False, port_error=None, raw_log=None,
                 conf_log=None, **beh):
        out = io.StringIO()

        def port_check(conf):
            if port_error:
                raise lt.Refused(port_error, "no-port")

        conf = {"port": "/dev/serial/by-id/usb-test-if00-port0", "socket": os.path.join(self.tmp, "none.sock")}
        if conf_log:
            conf["log"] = conf_log
        self.raw_path = raw_log if raw_log or conf_log else os.path.join(self.tmp, "raw.log")
        code = w.walk(conf, out, ask=self.ask, open_line=opener or self.open_line(**beh),
                      probe=probe or FixedProbe(False), port_check=port_check,
                      holders_of=lambda tty: (held or [], 0), daemon_up=lambda p: daemon,
                      timing=lt.Timing(**FAST), raw_log=None if conf_log and not raw_log else self.raw_path)
        self.out = out.getvalue()
        return code

    def verdicts(self):
        return [ln.split()[:2] for ln in self.out.splitlines() if ln[:4] in ("PASS", "FAIL", "SKIP")]

    def sent(self):
        return self.line.sent(accepted_only=True) if self.line else []


class Steps(Base):
    def test_every_step_passes_on_a_quiet_tuner(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(), 0, self.out)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["PASS", "1"], ["PASS", "2"], ["PASS", "3"],
                                           ["PASS", "4"], ["PASS", "5"]])
        self.assertEqual(self.sent(), HAPPY)
        t = self.line.tuner
        self.assertTrue(t.bypass)
        self.assertFalse(t.auto)
        self.assertFalse(t.live)
        self.assertTrue(self.line.closed)
        self.assertIn("version reply 1 2", self.out)
        self.assertIn("forward 0.00 W, reflected 0.00 W", self.out)
        self.assertEqual(self.gk.requests, [{"cmd": "status"}] * 2)
        self.assertTrue(self.out.rstrip().endswith("No tune, carrier or key was sent."))

    def test_every_command_carries_the_rts_pulse(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(), 0, self.out)
        for c in self.line.tuner.commands:
            self.assertTrue(c["accepted"])
            self.assertGreaterEqual(c["rts_high_s"], sim.RTS_HIGH_MIN_S)
            self.assertGreaterEqual(c["rts_low_s"], sim.RTS_LOW_MIN_S)

    def test_keyed_radio_is_refused_before_the_port_opens(self):
        self.gale_key(KEYED)
        self.assertEqual(self.run_walk(), 1)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["FAIL", "1"]])
        self.assertIn("gale-key says it is keyed", self.out)
        self.assertEqual(self.opened, 0)
        self.assertEqual(self.gk.requests, [{"cmd": "status"}])

    def test_no_gale_key_service_is_unreadable_status(self):
        self.assertEqual(self.run_walk(), 1)  # nothing listens on the socket
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["FAIL", "1"]])
        self.assertIn("could not be read", self.out)
        self.assertEqual(self.opened, 0)

    def test_garbage_and_silent_and_partial_status_are_refused(self):
        for rep, why in ((b"not json\n", "could not be read"), (None, "could not be read"),
                         (b"[1, 2]\n", "could not be read"), ({"ok": True}, 'does not say "keyed": false'),
                         ({"ok": True, "keyed": "no"}, 'does not say "keyed": false')):
            with self.subTest(rep=rep):
                if self.gk:
                    self.gk.close()
                    os.unlink(self.key_path)
                self.gale_key(rep)
                self.assertEqual(self.run_walk(), 1)
                self.assertEqual(self.verdicts(), [["PASS", "pre"], ["FAIL", "1"]])
                self.assertIn(why, self.out)
                self.assertEqual(self.opened, 0)

    def test_keyed_after_the_reads_fails_step_5(self):
        self.gale_key(UNKEYED, KEYED)
        self.assertEqual(self.run_walk(), 1)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["PASS", "1"], ["PASS", "2"], ["PASS", "3"],
                                           ["PASS", "4"], ["FAIL", "5"]])

    def test_status_unreadable_after_the_reads_fails_step_5(self):
        self.gale_key(UNKEYED, b"\n")
        self.assertEqual(self.run_walk(), 1)
        self.assertEqual(self.verdicts()[-1], ["FAIL", "5"])

    def test_rf_at_the_tuner_refuses_bypass_and_skips_the_reads(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(fwd_w=5.0), 1)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["PASS", "1"], ["FAIL", "2"], ["SKIP", "3"],
                                           ["SKIP", "4"], ["PASS", "5"]])
        self.assertIn("refused-keyed", self.out)
        self.assertNotIn(OPS["ant1"], self.sent())
        self.assertNotIn(OPS["bypass"], self.sent())
        self.assertTrue(self.line.closed)

    def test_keyed_probe_refuses_bypass(self):
        self.gale_key(UNKEYED)
        probe = FixedProbe(True)
        self.assertEqual(self.run_walk(probe=probe), 1)
        self.assertEqual(self.verdicts()[2], ["FAIL", "2"])
        self.assertEqual(probe.calls, 1)
        self.assertNotIn(OPS["ant1"], self.sent())
        self.assertNotIn(OPS["bypass"], self.sent())

    def test_reflected_power_with_no_forward_is_not_idle(self):
        self.gale_key(UNKEYED)
        tuner = sim.SimTuner(echo_sets=True)
        tuner.ref_cw = 300

        def opener():
            self.opened += 1
            self.line = sim.SimLine(tuner=tuner)
            return self.line
        self.assertEqual(self.run_walk(opener=opener), 1)
        self.assertEqual(self.verdicts()[4], ["FAIL", "4"])
        self.assertIn("not idle", self.out)
        self.assertEqual(self.verdicts()[5], ["PASS", "5"])

    # The idle limit: lt.RF_ON_CW, 1.00 W (Alex 2026-12-03), for forward and reflected alike.
    def walk_with_meters(self, fwd_cw, ref_cw):
        tuner = sim.SimTuner(echo_sets=True)
        tuner.fwd_cw, tuner.ref_cw = fwd_cw, ref_cw

        def opener():
            self.opened += 1
            self.line = sim.SimLine(tuner=tuner)
            return self.line
        return self.run_walk(opener=opener)

    def test_idle_limit_is_one_watt(self):
        self.assertEqual(lt.RF_ON_CW, 100)

    def test_bench_noise_passes_step_4(self):
        # Gangleri bench 2026-12-03, unkeyed: reflected 0.12 W with forward 0.
        self.gale_key(UNKEYED)
        self.assertEqual(self.walk_with_meters(0, 12), 0, self.out)
        self.assertEqual(self.verdicts()[4], ["PASS", "4"])
        self.assertIn("forward 0.00 W, reflected 0.12 W", self.out)
        self.assertIn(": idle", self.out)

    def test_just_under_one_watt_is_idle(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.walk_with_meters(99, 99), 0, self.out)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["PASS", "1"], ["PASS", "2"], ["PASS", "3"],
                                           ["PASS", "4"], ["PASS", "5"]])

    def test_one_watt_reflected_fails_step_4(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.walk_with_meters(0, 100), 1)
        self.assertEqual(self.verdicts()[4], ["FAIL", "4"])
        self.assertIn("reflected 1.00 W", self.out)
        self.assertIn("not idle", self.out)

    def test_one_watt_forward_refuses_bypass_at_step_2(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.walk_with_meters(100, 0), 1)
        self.assertEqual(self.verdicts()[2:5], [["FAIL", "2"], ["SKIP", "3"], ["SKIP", "4"]])
        self.assertIn("refused-keyed", self.out)
        self.assertNotIn(OPS["bypass"], self.sent())

    def test_silent_tuner_fails_step_2(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(reply_mode="silent"), 1)
        self.assertEqual(self.verdicts()[2:], [["FAIL", "2"], ["SKIP", "3"], ["SKIP", "4"], ["PASS", "5"]])

    def test_version_unanswered_fails_step_3(self):
        self.gale_key(UNKEYED)
        tuner = sim.SimTuner(echo_sets=True)
        real = tuner.handle
        tuner.handle = lambda c, a, b: [] if c == OPS["version"] else real(c, a, b)

        def opener():
            self.line = sim.SimLine(tuner=tuner)
            return self.line
        self.assertEqual(self.run_walk(opener=opener), 1)
        self.assertEqual(self.verdicts()[2:], [["PASS", "2"], ["FAIL", "3"], ["SKIP", "4"], ["PASS", "5"]])

    def test_port_open_failure_fails_step_2_and_still_checks_step_5(self):
        self.gale_key(UNKEYED)

        def opener():
            raise lt.TunerError("tuner port open failed: SerialException", "tuner-absent")
        self.assertEqual(self.run_walk(opener=opener), 1)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["PASS", "1"], ["FAIL", "2"], ["SKIP", "3"],
                                           ["SKIP", "4"], ["PASS", "5"]])


class Antenna(Base):
    """ANT1 is the dummy load and ANT2 the on-air antenna. Step 2 passes only when the tuner
    answers ant1 with an antenna reply saying port 1; otherwise it fails and the walk stops."""

    def test_ant1_is_selected_and_confirmed_before_bypass(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(), 0, self.out)
        self.assertEqual(self.line.tuner.antenna, 1)
        sent = self.sent()
        self.assertLess(sent.index(OPS["ant1"]), sent.index(OPS["bypass"]))
        self.assertNotIn(OPS["ant2"], self.line.sent())
        self.assertIn("ANT1 (10) confirmed", self.out)

    def test_ant1_unanswered_fails_step_2_and_stops(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(echo_sets=False), 1)
        self.assertEqual(self.verdicts(), [["PASS", "pre"], ["PASS", "1"], ["FAIL", "2"], ["SKIP", "3"],
                                           ["SKIP", "4"], ["PASS", "5"]])
        self.assertIn("no antenna reply", self.out)
        self.assertEqual(self.sent(), [OPS["auto_off"], OPS["live_off"], OPS["fwd"], OPS["ant1"]])
        self.assertTrue(self.line.closed)

    def ant1_answered_with(self, p1):
        self.gale_key(UNKEYED)
        tuner = sim.SimTuner(echo_sets=True)
        real = tuner.handle
        tuner.handle = lambda c, a, b: [(sim.R_ANT, p1, 0, 0)] if c == OPS["ant1"] else real(c, a, b)

        def opener():
            self.line = sim.SimLine(tuner=tuner)
            return self.line
        return self.run_walk(opener=opener)

    def test_tuner_reporting_antenna_2_fails_step_2_and_stops(self):
        """Parameter 1 is port 2 (manual p. 17), the on-air antenna: FAIL, and no bypass."""
        self.assertEqual(self.ant1_answered_with(1), 1)
        self.assertEqual(self.verdicts()[2:], [["FAIL", "2"], ["SKIP", "3"], ["SKIP", "4"], ["PASS", "5"]])
        self.assertIn("reports antenna 2", self.out)
        self.assertNotIn(OPS["bypass"], self.sent())
        self.assertNotIn(OPS["ant2"], self.line.sent())

    def test_antenna_reply_0_is_port_1_and_passes(self):
        self.assertEqual(self.ant1_answered_with(0), 0, self.out)
        self.assertIn(OPS["bypass"], self.sent())
        self.assertIn("ANT1 (10) confirmed", self.out)

    def test_any_other_antenna_reply_is_malformed_and_stops(self):
        for p1 in (2, 3, 0x80):
            self.line = None
            self.assertEqual(self.ant1_answered_with(p1), 1, (p1, self.out))
            self.assertEqual(self.verdicts()[2:], [["FAIL", "2"], ["SKIP", "3"], ["SKIP", "4"], ["PASS", "5"]])
            self.assertIn("malformed", self.out)
            self.assertNotIn(OPS["bypass"], self.sent())
            self.gk.close()
            self.gk = None
            os.unlink(self.key_path)


class RawBytes(Base):
    """The raw log: every byte sent and received in steps 2 to 4, in hex, with ms since the wake,
    and each FAIL line's hex summary."""

    def raw_lines(self):
        with open(self.raw_path, encoding="utf-8") as f:
            return [ln.rstrip("\n") for ln in f if not ln.startswith("#")]

    def test_happy_walk_logs_every_frame_with_ms_since_the_wake(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(), 0, self.out)
        lines = self.raw_lines()
        tx = [ln for ln in lines if " tx " in ln]
        self.assertEqual(len(tx), len(HAPPY))
        self.assertEqual([int(ln.split()[-3], 16) for ln in tx], HAPPY)  # "a5 <cmd> 00 00"
        self.assertIn("step 2", tx[0])
        self.assertTrue(any(ln.startswith("step 2") and " rx " in ln and ln.endswith("a5") for ln in lines))
        self.assertTrue(any(" rx " in ln and ln.endswith("04 00 00") for ln in lines), lines)  # ANT1: port 1
        self.assertTrue(any(ln.startswith("step 3") and ln.endswith("0b 01 02") for ln in lines), lines)
        for ln in lines:
            if " tx " in ln:
                self.assertGreaterEqual(float(ln.split()[2]), 7.0, ln)  # the frame follows 5 + 2 ms
        self.assertIn(f"walk: raw log {self.raw_path}", self.out)

    def test_fail_lines_carry_the_received_bytes(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(reply_mode="silent"), 1)
        fail = [ln for ln in self.out.splitlines() if ln.startswith("FAIL 2")]
        self.assertEqual(len(fail), 1)
        self.assertTrue(fail[0].endswith("rx: nothing"), fail[0])

    def test_fail_line_shows_the_bytes_that_did_come(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(reply_mode="bad_sync"), 1)
        fail = [ln for ln in self.out.splitlines() if ln.startswith("FAIL 2")][0]
        self.assertIn("rx ", fail)
        self.assertRegex(fail, r"rx \d+ bytes: (5a [0-9a-f]{2} [0-9a-f]{2} [0-9a-f]{2} ?)+")
        self.assertTrue(any(" drop " in ln or " rx " in ln for ln in self.raw_lines()))

    def test_bytes_dropped_at_an_input_reset_are_logged(self):
        raw = w.RawLog()
        line = sim.SimLine()
        wl = w.WalkLine(line, raw)
        line._rx = [(0.0, b) for b in b"\xa5\x05\x00\x00"]
        raw.begin("2")
        wl.reset_input()
        self.assertEqual(line._rx, [])
        self.assertEqual(raw.received("2"), ["a5", "05", "00", "00"])
        self.assertEqual(raw.records[-1][2], "drop")

    def test_a_frequency_reply_is_masked_however_it_is_split(self):
        clock = iter(i / 1000 for i in range(100))
        raw = w.RawLog(clock=lambda: next(clock))
        raw.begin("4")
        raw.add("wake")
        raw.add("rx", b"\xa5")
        raw.add("rx", b"\x07\x05")
        raw.add("rx", b"\x9f\xa5\x05\x00\x00")
        self.assertEqual(raw.received("4"), ["a5", "07", "xx", "xx", "a5", "05", "00", "00"])
        self.assertEqual(raw.summary("4"), "rx 8 bytes: a5 07 xx xx a5 05 00 00")
        self.assertEqual(list(raw.lines())[1], "step 4     1.000 ms rx   a5")
        self.assertNotIn("9f", "\n".join(raw.lines()))
        self.assertEqual(w.FREQ_REPLY, lt.REPLY["freq"])

    def test_default_path_is_beside_the_configurations_log(self):
        self.gale_key(UNKEYED)
        logdir = os.path.join(self.tmp, "logs")
        self.assertEqual(self.run_walk(conf_log=os.path.join(logdir, "ldg-tuner.jsonl")), 0, self.out)
        names = os.listdir(logdir)
        self.assertEqual(len(names), 1)
        self.assertRegex(names[0], r"^ldg-tuner-walk-raw-\d{8}T\d{6}Z\.log$")
        self.assertIsNone(w.raw_log_path({}))

    def test_no_raw_log_when_the_port_never_opened(self):
        self.gale_key(KEYED)
        self.assertEqual(self.run_walk(), 1)
        self.assertFalse(os.path.exists(self.raw_path))

    def test_main_takes_raw_log(self):
        self.assertEqual(w.parse_args(["--raw-log", "x.log"]).raw_log, "x.log")
        self.assertIsNone(w.parse_args([]).raw_log)


class Preflight(Base):
    def test_a_serving_daemon_stops_the_walk(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(daemon=True), 2)
        self.assertIn("does not fight it for the port", self.out)
        self.assertEqual((self.opened, self.gk.requests), (0, []))

    def test_a_held_port_stops_the_walk(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(held=[(4321, "python3")]), 2)
        self.assertIn("held by python3 (pid 4321)", self.out)
        self.assertEqual((self.opened, self.gk.requests), (0, []))

    def test_a_bad_port_stops_the_walk(self):
        self.gale_key(UNKEYED)
        self.assertEqual(self.run_walk(port_error="no tuner port: set port in the configuration"), 2)
        self.assertEqual(self.verdicts(), [["FAIL", "pre"]])
        self.assertEqual((self.opened, self.gk.requests), (0, []))

    def test_main_with_no_port_configured_refuses(self):
        conf = os.path.join(self.tmp, "ldg-tuner.conf")
        with open(conf, "w") as f:
            f.write(f"gale-key-socket = {self.key_path}\nsocket = {os.path.join(self.tmp, 'd.sock')}\n")
        self.gale_key(UNKEYED)
        out = io.StringIO()
        self.assertEqual(w.main(["--conf", conf], out), 2)
        self.assertIn("FAIL pre tuner port: no tuner port", out.getvalue())
        self.assertEqual(self.gk.requests, [])

    def test_main_with_take_over_outside_one_refuses_and_asks_nothing(self):
        conf = os.path.join(self.tmp, "ldg-tuner.conf")
        with open(conf, "w") as f:
            f.write(f"gale-key-socket = {self.key_path}\nport = /dev/null\n")
        self.gale_key(UNKEYED)
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(w.main(["--conf", conf, "--take-over"], out), w.EXIT_PREFLIGHT)
        self.assertIn("FAIL pre take-over", out.getvalue())
        self.assertEqual(self.gk.requests, [])

    def test_main_with_take_over_asks_the_guard_s_port_not_gale_key(self):
        import eng_direct
        conf = os.path.join(self.tmp, "ldg-tuner.conf")
        with open(conf, "w") as f:
            f.write(f"gale-key-socket = {self.key_path}\nsocket = {os.path.join(self.tmp, 'd.sock')}\n")
        self.gale_key(UNKEYED)
        asked = []
        gk = type("GK", (), {"status": lambda self: asked.append(1) or {"keyed": False}})()
        out = io.StringIO()
        with unittest.mock.patch.object(eng_direct, "walk_session", lambda: ("S", gk)):
            w.main(["--conf", conf, "--take-over"], out)
        self.assertEqual(self.gk.requests, [], "gale-key is stopped under the take-over: never asked")

    def test_main_with_a_bad_configuration_refuses(self):
        conf = os.path.join(self.tmp, "ldg-tuner.conf")
        with open(conf, "w") as f:
            f.write("tune-on-start = yes\n")
        out = io.StringIO()
        self.assertEqual(w.main(["--conf", conf], out), 2)
        self.assertIn("FAIL pre configuration", out.getvalue())

    def test_daemon_answers(self):
        p = os.path.join(self.tmp, "d.sock")
        self.assertFalse(w.daemon_answers(p))
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(p)
        s.listen(1)
        try:
            self.assertTrue(w.daemon_answers(p))
        finally:
            s.close()
        self.assertFalse(w.daemon_answers(p))  # a stale socket file, nobody listening

    def test_port_holders_reads_fds_and_locks(self):
        dev = os.path.join(self.tmp, "ttyTEST0")
        open(dev, "w").close()
        proc = os.path.join(self.tmp, "proc")
        for pid, comm, link in (("100", "holder", dev), ("200", "other", "/dev/null")):
            os.makedirs(os.path.join(proc, pid, "fd"))
            os.symlink(link, os.path.join(proc, pid, "fd", "3"))
            with open(os.path.join(proc, pid, "comm"), "w") as f:
                f.write(comm + "\n")
        os.makedirs(os.path.join(proc, "300"))
        with open(os.path.join(proc, "300", "comm"), "w") as f:
            f.write("locker\n")
        st = os.stat(dev)
        with open(os.path.join(proc, "locks"), "w") as f:
            f.write(f"1: FLOCK  ADVISORY  WRITE 300 {os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:"
                    f"{st.st_ino} 0 EOF\n")
        held, unreadable = w.port_holders(dev, proc)
        self.assertEqual(held, [(100, "holder"), (300, "locker")])
        self.assertEqual(unreadable, 0)


class PortByPath(Base):
    """The walk's own preflight (load_conf, then its default port_check) over a fake /dev, sysfs and
    /dev/serial/by-id and by-path: an adapter with no USB serial is pinned by its USB socket."""

    NAME = "pci-0000:00:14.0-usb-0:2:1.0-port0"

    def setUp(self):
        super().setUp()
        self.sysfs, self.dev = os.path.join(self.tmp, "sys"), os.path.join(self.tmp, "dev")
        self.byid, self.bypath = os.path.join(self.tmp, "by-id") + "/", os.path.join(self.tmp, "by-path") + "/"
        for d in (self.sysfs, self.dev, self.byid, self.bypath):
            os.makedirs(d)
        real = lt.check_tuner_port

        def check(path, vendor, product, serial):  # the real check, on the fake tree
            return real(path, vendor, product, serial, by_id=self.byid, sysfs=self.sysfs,
                        dev_re=os.path.realpath(self.dev) + r"/tty(USB|ACM)[0-9]+", need_chr=False, by_path=self.bypath)
        lt.check_tuner_port = check
        self.addCleanup(setattr, lt, "check_tuner_port", real)

    def usb_tty(self, tty, vid, pid, ifnum, serial, link):
        usb = os.path.join(self.sysfs, "devices", f"usb-{tty}")
        intf = os.path.join(usb, f"{tty}-intf")
        os.makedirs(intf)
        for k, v in (("idVendor", vid), ("idProduct", pid), ("serial", serial)):
            if v is not None:
                with open(os.path.join(usb, k), "w") as f:
                    f.write(v + "\n")
        with open(os.path.join(intf, "bInterfaceNumber"), "w") as f:
            f.write(ifnum + "\n")
        os.makedirs(os.path.join(self.sysfs, "class", "tty", tty))
        os.symlink(intf, os.path.join(self.sysfs, "class", "tty", tty, "device"))
        open(os.path.join(self.dev, tty), "w").close()
        os.symlink(os.path.join(self.dev, tty), link)
        return link

    def walk_conf(self, port, vendor="067b", product="2303", serial=None):
        conf = os.path.join(self.tmp, "ldg-tuner.conf")
        with open(conf, "w") as f:
            f.write(f"port = {port}\nusb-vendor = {vendor}\nusb-product = {product}\n"
                    f"socket = {os.path.join(self.tmp, 'none.sock')}\n")
            if serial is not None:
                f.write(f"usb-serial = {serial}\n")
        out = io.StringIO()
        code = w.walk(lt.load_conf(conf), out, ask=self.ask, open_line=self.open_line(),
                      probe=FixedProbe(False), holders_of=lambda tty: ([], 0), daemon_up=lambda p: False,
                      timing=lt.Timing(**FAST))
        self.out = out.getvalue()
        return code

    def refused(self, *a, **k):
        self.gale_key(UNKEYED)
        self.assertEqual(self.walk_conf(*a, **k), 2, self.out)
        self.assertEqual(self.verdicts(), [["FAIL", "pre"]])
        self.assertEqual((self.opened, self.gk.requests), (0, []))

    def test_by_path_with_no_serial_walks(self):
        port = self.usb_tty("ttyUSB3", "067b", "2303", "00", None, self.bypath + self.NAME)
        for serial in (None, ""):
            self.gale_key(UNKEYED, UNKEYED)
            self.assertEqual(self.walk_conf(port, serial=serial), 0, self.out)
            self.assertIn(["PASS", "pre"], self.verdicts())
            self.assertEqual(self.sent(), HAPPY)
            self.gk.close()
            self.gk = None
            os.unlink(self.key_path)

    def test_by_path_when_sysfs_shows_a_serial_is_refused(self):
        port = self.usb_tty("ttyUSB3", "067b", "2303", "00", "PLSER001", self.bypath + self.NAME)
        self.refused(port)
        self.assertIn("pin its port by serial", self.out)

    def test_by_path_to_the_scu17_is_refused(self):
        port = self.usb_tty("ttyUSB1", "10c4", "ea70", "01", None, self.bypath + self.NAME)
        self.refused(port)
        self.assertIn("SCU-17", self.out)

    def test_by_id_without_a_serial_is_refused(self):
        port = self.usb_tty("ttyUSB3", "067b", "2303", "00", None,
                            self.byid + "usb-Prolific_Technology_Inc._USB-Serial_Controller-if00-port0")
        self.refused(port)
        self.assertIn("usb-serial is not set", self.out)

    def test_by_path_vendor_or_product_mismatch_is_refused(self):
        port = self.usb_tty("ttyUSB3", "067b", "2303", "00", None, self.bypath + self.NAME)
        self.refused(port, vendor="0403", product="6001")
        self.assertIn("another USB vendor or product", self.out)


class CommandSet(unittest.TestCase):
    """The gate: no tune, no carrier, no key, no PTT, no ANT2 (the on-air antenna), anywhere in the walk."""

    FORBIDDEN_OPS = {"memory_tune", "full_tune", "store", "auto_on", "live_on", "swr_threshold_1_5",
                     "standby", "active", "set_l", "set_c", "hi_z", "lo_z", "ant2", "freq"}
    # Identifiers and attributes the walk's code must never name: the tune path and the daemon's
    # socket commands (which include tuner_tune).
    FORBIDDEN_NAMES = {"tune", "memory_tune", "full_tune", "TUNE_OPS", "_tune_armed", "store", "recall",
                       "set_relays", "antenna", "select_and_recall", "request", "Daemon", "handle_line",
                       "dispatch", "gale_key", "Cat", "set_ptt", "key", "unkey", "prepare"}
    # gale-key's requests other than status, the daemon's tune, and the SCU-17's ports.
    FORBIDDEN_TEXT = ("tuner_tune", '"key"', '"unkey"', '"prepare"', '"grant"', '"step"', "scu17-ptt",
                      "ptt-port", "cat-ptt", "/dev/scu17", "TxGate(True")

    def test_walk_ops_hold_no_tune_and_nothing_but_the_walk(self):
        self.assertEqual(w.WALK_OPS, {59, 64, 10, 57, 41, 60, 61, 62})
        self.assertFalse(w.WALK_OPS & lt.TUNE_OPS)
        self.assertNotIn(OPS["ant2"], w.WALK_OPS)
        self.assertNotIn("ant2", w.WALK_OP_NAMES)
        self.assertFalse(w.WALK_OPS & {OPS[n] for n in self.FORBIDDEN_OPS})
        self.assertFalse(set(w.WALK_OP_NAMES) & self.FORBIDDEN_OPS)
        self.assertTrue(w.WALK_OPS <= set(lt.ALLOWED))

    def test_walk_line_refuses_every_other_command(self):
        for op in range(256):
            line = sim.SimLine()
            wl = w.WalkLine(line)
            frame = bytes([lt.SYNC, op, 0, 0])
            if op in w.WALK_OPS:
                self.assertEqual(wl.write(frame), 4)
            else:
                with self.assertRaises(w.WalkRefused, msg=op):
                    wl.write(frame)
                self.assertEqual(line.tuner.commands, [], op)
        with self.assertRaises(w.WalkRefused):
            w.WalkLine(sim.SimLine()).write(bytes([lt.SYNC, OPS["version"], 0, 0]) * 2)
        for name in ("ant2", "memory_tune", "full_tune"):
            line = sim.SimLine()
            with self.assertRaises(w.WalkRefused, msg=name):
                w.WalkLine(line).write(bytes([lt.SYNC, OPS[name], 0, 0]))
            self.assertEqual(line.tuner.commands, [], name)

    def test_ant2_cannot_run_through_the_walk_line(self):
        line = sim.SimLine(echo_sets=True)
        t = lt.Tuner(w.WalkLine(line), FixedProbe(False), lt.TxGate(False), lt.Timing(**FAST))
        with self.assertRaises(lt.TunerError):
            t.antenna(2)
        self.assertNotIn(OPS["ant2"], line.sent())
        self.assertEqual(line.tuner.antenna, 1)

    def test_the_tune_path_cannot_run_through_the_walk_line(self):
        line = sim.SimLine()
        t = lt.Tuner(w.WalkLine(line), FixedProbe(False), lt.TxGate(True), lt.Timing(**FAST))
        with self.assertRaises(lt.TunerError):
            t.tune("memory")
        with self.assertRaises(lt.TunerError):
            t.tune("full")
        self.assertFalse(set(line.sent()) & lt.TUNE_OPS)
        self.assertEqual(line.tuner.tunes, [])

    def test_source_names_no_tune_key_or_ptt(self):
        with open(WALK_SRC, encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src)
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                      and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        names, strings, gates = set(), [], []
        for n in ast.walk(tree):
            if isinstance(n, ast.Name):
                names.add(n.id)
            elif isinstance(n, ast.Attribute):
                names.add(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings:
                strings.append(n.value)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "TxGate":
                gates.append(n)
        self.assertFalse(names & self.FORBIDDEN_NAMES, names & self.FORBIDDEN_NAMES)
        for s in strings:
            self.assertNotIn(s, self.FORBIDDEN_OPS)
            self.assertNotIn("tuner_", s)
        code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
        for t in self.FORBIDDEN_TEXT:
            self.assertNotIn(t, code)
        self.assertEqual(len(gates), 1)
        self.assertEqual([type(a) for a in gates[0].args], [ast.Constant])
        self.assertIs(gates[0].args[0].value, False)
        self.assertNotIn("tx-unlocked", strings)

    def test_gale_key_is_only_asked_for_status(self):
        """Every request any fake gale-key saw in this suite was {"cmd": "status"}, and the one
        helper the walk calls sends only that."""
        self.assertTrue(ALL_REQUESTS, "run the whole suite: the step tests feed this check")
        for r in ALL_REQUESTS:
            self.assertEqual(r, {"cmd": "status"})


if __name__ == "__main__":
    # CommandSet last: test_gale_key_is_only_asked_for_status reads what the step tests recorded.
    loader = unittest.TestLoader()
    suite = unittest.TestSuite([loader.loadTestsFromTestCase(c)
                                for c in (Steps, Antenna, RawBytes, Preflight, PortByPath, CommandSet)])
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
