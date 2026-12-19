#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/eng_gates.py, the engineering kiosk's own gates and its one key (design v2, section B).

  python3 -I -m unittest discover -s tests -p test_eng_gates.py

Nothing keys and no device is opened. The take-over session is FakeSession. Gangleri's PTT port is
gale-key's fake (a plain file of JSON lines, honoured with gale_key.FAKES), its watchdog the real one on
that file, its player a Python script that records what it played and the PTT lines while it played. Har's
unit is FakeUnit, which answers as radio_head.DrawsUnit.send does. The service tables are the fixture
tables; the channel table of record is made here. Every value is fake: labels TEST*, dials made up inside
and outside the fixture amateur table's segments. Fixtures live in a fresh directory under $TMPDIR.
"""
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import eng_gates  # noqa: E402
import gale_key  # noqa: E402
import gale_rx  # noqa: E402
import radio_head  # noqa: E402

SERVICE_FIXTURES = os.path.join(HERE, "fixtures", "services")
DATA_FREQ = 14_070_000  # made up: inside the fixture table's 20 m data segment
PHONE_FREQ = 14_200_000  # made up: in the band, outside its data segment
SVC_FREQ = 12_350_000  # made up: test-svc's range
ROWS = {"amateur": [{"label": "TEST2B", "dial_hz": DATA_FREQ, "mode": "USB"},
                    {"label": "TESTPH", "dial_hz": PHONE_FREQ, "mode": "USB"},
                    {"label": "TESTLSB", "dial_hz": DATA_FREQ, "mode": "LSB"}],
        "test-svc": [{"label": "TEST1", "dial_hz": SVC_FREQ, "mode": "USB"}]}
PTT_OFF = "2026-01-01T00:00:01.000Z"

# The fake player: records the file it was given, its rate, and the PTT lines as it starts; sleeps
# PLAY_S (or exits PLAY_EXIT).
FAKE_PLAYER = r'''
import json, os, sys, time, wave
path = sys.argv[-1]
with wave.open(path, "rb") as w:
    rate = w.getframerate()
last = {}
with open(os.environ["FAKE_PTT"]) as f:
    for ln in f:
        if ln.strip():
            last = json.loads(ln)
with open(os.environ["FAKE_PLAY_LOG"], "a") as f:
    f.write(json.dumps({"path": path, "rate": rate, "rts": last.get("rts"), "dtr": last.get("dtr")}) + "\n")
time.sleep(float(os.environ.get("PLAY_S", "0.1")))
sys.exit(int(os.environ.get("PLAY_EXIT", "0")))
'''


def write_wav(path, seconds, rate=8000, amp=16000, hz=1800.0):
    import numpy as np
    n = int(seconds * rate)
    x = np.round(np.sin(2 * np.pi * hz * np.arange(n) / rate) * amp).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(x.tobytes())


def jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class FakeSession:
    """The take-over session as eng_gates sees it: id, state_dir, ptt_fd, marker_ok(), heartbeat()."""

    def __init__(self, state_dir):
        self.id, self.state_dir, self.ptt_fd = "eng-test-1", state_dir, None
        self.marker = True
        self.marker_after = None  # marker_ok answers True this many times, then False
        self.beats = 0

    def marker_ok(self):
        if self.marker_after is not None:
            self.marker_after -= 1
            return self.marker_after >= 0
        return self.marker

    def heartbeat(self):
        self.beats += 1


class Base(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t")
        os.makedirs(base, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="eng-gates.", dir=base)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.services = self.mkdir("services")
        for n in ("amateur", "test-svc"):
            with open(os.path.join(SERVICE_FIXTURES, n + ".json")) as f:
                table = json.load(f)
            if n == "amateur":
                table["keying"]["step0_bench"] = True
            self.put(os.path.join(self.services, n + ".json"), json.dumps(table))
        self.channels = self.mkdir("channels")
        for svc, rows in ROWS.items():
            self.put(os.path.join(self.channels, svc + ".json"),
                     json.dumps({"version": 1, "service": svc, "channels": rows}))
        self.state = self.mkdir("eng-state", 0o700)
        self.scratch = self.mkdir("scratch", 0o700)
        self.session = FakeSession(self.state)
        self.unit_state = "inactive"
        self.wav = os.path.join(self.d, "burst.wav")
        write_wav(self.wav, 0.5)

    def mkdir(self, name, mode=0o755):
        p = os.path.join(self.d, name)
        os.makedirs(p)
        os.chmod(p, mode)
        return p

    def put(self, path, text):
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o644)

    def common(self):
        return {"state_of": lambda unit: self.unit_state, "services_dir": self.services,
                "channels_dir": self.channels, "owner_uid": os.getuid()}

    def key(self, label="TEST2B", wav=None):
        return eng_gates.key(self.station, wav or self.wav, label, self.scratch)


class Gangleri(Base):
    def setUp(self):
        super().setUp()
        p = unittest.mock.patch.object(gale_key, "FAKES", True)
        p.start()
        self.addCleanup(p.stop)
        self.gk_state = self.mkdir("gale-key-state", 0o770)
        self.ptt = os.path.join(self.d, "ptt.fake")
        open(self.ptt, "w").close()
        self.player = os.path.join(self.d, "player.py")
        self.put(self.player, FAKE_PLAYER)
        self.play_log = os.path.join(self.d, "play.jsonl")
        env = {"FAKE_PTT": self.ptt, "FAKE_PLAY_LOG": self.play_log, "PLAY_S": "0.1", "PLAY_EXIT": "0"}
        p = unittest.mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.hc = types.SimpleNamespace(state_dir=self.gk_state,
                                        radio_table=None, channels_dir=None, audio_card="FAKECARD")
        self.interlock_why = None
        self.station = self.make()

    def make(self, port=None):
        def interlock():
            if self.interlock_why:
                raise gale_key.Interlock(self.interlock_why)
        return eng_gates.Gangleri(self.session, hc=self.hc, port=port or gale_key.PttPort.from_fake(self.ptt),
                                  line="rts", player=[sys.executable, "-I", self.player], interlock=interlock,
                                  **self.common())

    def keylog(self):
        return jsonl(os.path.join(self.gk_state, gale_key.LOG_NAME))

    def ptt_events(self):
        return [r["ev"] for r in jsonl(self.ptt)]

    def lines_low(self):
        last = jsonl(self.ptt)[-1]
        return not (last["rts"] or last["dtr"])

    def refused(self, code=eng_gates.EXIT_REFUSED, **kw):
        got, why = self.key(**kw)
        self.assertEqual(got, code, why)
        self.assertNotIn("assert-rts", self.ptt_events())
        self.assertEqual(self.keylog(), [])
        self.assertEqual(os.listdir(self.scratch), [])
        return why

    # ---- a key ----
    def test_a_key_passes_every_gate_keys_once_and_records_eng_key_up_and_key_down(self):
        code, why = self.key()
        self.assertEqual((code, why), (0, "played"))
        recs = self.keylog()
        self.assertEqual([r["event"] for r in recs], ["key-up", "key-down"])
        for r in recs:
            self.assertEqual((r["by"], r["kind"], r["service"], r["channel"], r["ptt"]),
                             ("eng-gates", "eng", "amateur", "TEST2B", "rts"))
        self.assertEqual((recs[1]["exit"], recs[1]["unkey"]), (0, "sent"))
        self.assertEqual(recs[0]["playback_s"], 1.5)
        evs = self.ptt_events()
        self.assertEqual(evs.count("assert-rts"), 1)
        self.assertGreater(evs.index("clear", evs.index("assert-rts")), evs.index("assert-rts"))
        self.assertTrue(self.lines_low())
        played = jsonl(self.play_log)
        self.assertEqual(len(played), 1)
        self.assertEqual((played[0]["rate"], played[0]["rts"], played[0]["dtr"]), (48000, 1, 0))
        self.assertEqual(os.listdir(self.scratch), [])  # the 48 kHz copy is deleted after the key
        self.assertGreater(self.session.beats, 0)
        self.assertNotIn(str(DATA_FREQ), json.dumps(recs) + why)

    def test_the_key_up_is_written_before_ptt_on(self):
        order = []
        real_on = gale_key.LinePtt.ptt_on

        def on(ptt):
            order.append(("ptt_on", [r["event"] for r in self.keylog()]))
            return real_on(ptt)
        with unittest.mock.patch.object(gale_key.LinePtt, "ptt_on", on):
            self.assertEqual(self.key()[0], 0)
        self.assertEqual(order, [("ptt_on", ["key-up"])])

    def test_each_key_starts_its_own_watchdog_with_the_key_time(self):
        seen = []
        real = gale_key.start_watchdog

        def wd(o, port):
            seen.append((o.playback_s, o.tx_dir, port.path))
            return real(o, port)
        with unittest.mock.patch.object(gale_key, "start_watchdog", wd):
            self.assertEqual(self.key()[0], 0)
            self.assertEqual(self.key()[0], 0)
        self.assertEqual(seen, [(1.5, self.gk_state, self.ptt)] * 2)
        pids = [r["watchdog_pid"] for r in self.keylog() if r["event"] == "key-up"]
        self.assertEqual(len(set(pids)), 2)

    def test_a_watchdog_that_does_not_start_means_no_key(self):
        def bad(o, port):
            raise gale_key.Failed("the watchdog did not report ready; not keyed")
        with unittest.mock.patch.object(gale_key, "start_watchdog", bad):
            code, why = self.key()
        self.assertEqual(code, eng_gates.EXIT_FAILED)
        self.assertIn("watchdog", why)
        self.assertNotIn("assert-rts", self.ptt_events())
        self.assertEqual(self.keylog(), [])

    def test_a_line_high_before_ptt_on_means_no_key(self):
        gale_key.PttPort.from_fake(self.ptt)._fake_write("stuck", False, True)
        code, why = self.key()
        self.assertEqual(code, eng_gates.EXIT_FAILED)
        self.assertIn("reads high before PTT on", why)
        self.assertNotIn("key-up", [r["event"] for r in self.keylog()])

    # ---- each gate refuses before anything keys ----
    def test_not_in_take_over(self):
        self.session.marker = False
        self.assertIn("marker does not name this session", self.refused())

    def test_gale_key_running(self):
        for st in ("active", "activating", "reloading", None):
            self.unit_state = st
            self.assertIn("gale-key is", self.refused())
        self.unit_state = "failed"
        self.assertEqual(self.key()[0], 0)

    def test_another_keyer_on_the_host(self):
        fd = eng_gates.take_lock(self.state)
        try:
            self.assertIn("another engineering tool", self.refused(code=eng_gates.EXIT_LOCKED))
        finally:
            os.close(fd)
        self.assertEqual(self.key()[0], 0)

    def test_the_dummy_load_not_confirmed(self):
        self.interlock_why = "no interlock file: the dummy load has not been confirmed"
        self.assertIn("dummy-load interlock does not hold", self.refused())

    def test_the_default_interlock_reads_gale_keys_marker(self):
        st = eng_gates.Gangleri(self.session, hc=self.hc, port=gale_key.PttPort.from_fake(self.ptt), line="rts",
                                player=["true"], **self.common())
        seen = []
        with unittest.mock.patch.object(gale_key, "check_interlock",
                                        lambda path, flag, **kw: seen.append((path, flag, kw))):
            st.dummy_load()
        self.assertEqual(seen, [(os.path.join(self.gk_state, "DUMMY_LOAD_CONFIRMED"), True,
                                 {"radio_table": None, "channels_dir": None})])

    def test_step0_service_is_explicit_and_unique(self):
        path = os.path.join(self.services, "amateur.json")
        with open(path) as f:
            table = json.load(f)
        self.assertEqual(eng_gates.bench_gate("TEST2B", self.services, self.channels, os.getuid())[0]["service"],
                         "amateur")
        second = os.path.join(self.services, "test-svc.json")
        with open(second) as f:
            other = json.load(f)
        other["transmit"] = True
        other["keying"]["step0_bench"] = True
        other["radio"]["bands_hz"] = other["radio"]["data_segments_hz"] = [[SVC_FREQ, SVC_FREQ + 4000]]
        self.put(second, json.dumps(other))
        with self.assertRaisesRegex(eng_gates.Refused, "exactly one"):
            eng_gates.bench_gate("TEST2B", self.services, self.channels, os.getuid())
        table["keying"].pop("step0_bench")
        self.put(path, json.dumps(table))
        self.assertEqual(eng_gates.bench_gate("TEST1", self.services, self.channels, os.getuid())[0]["service"],
                         "test-svc")
        other["keying"].pop("step0_bench")
        self.put(second, json.dumps(other))
        with self.assertRaisesRegex(eng_gates.Refused, "exactly one"):
            eng_gates.bench_gate("TEST2B", self.services, self.channels, os.getuid())

    def test_amateur_only(self):
        self.assertIn("not a amateur channel", self.refused(label="TEST1"))  # test-svc's
        self.assertIn("not a amateur channel", self.refused(label="TESTNONE"))
        self.assertIn("outside the data segments", self.refused(label="TESTPH"))
        self.assertIn("not a USB channel", self.refused(label="TESTLSB"))
        self.assertIn("by its label", self.refused(label="bad label!"))

    def test_no_amateur_table(self):
        os.unlink(os.path.join(self.services, "amateur.json"))
        self.assertIn("exactly one service table", self.refused())

    def test_long_audio_passes(self):
        write_wav(self.wav, 34)
        self.assertEqual(eng_gates.check(self.station, self.wav, "TEST2B")[0], eng_gates.EXIT_OK)

    def test_the_level(self):
        write_wav(self.wav, 0.5, amp=23000)  # about -3 dBFS
        self.assertIn("over the -6 dBFS cap; refused, not scaled", self.refused())
        write_wav(self.wav, 0.5, amp=16384)  # -6.02 dBFS: inside the cap
        self.assertEqual(self.key()[0], 0)

    def test_a_bad_wav(self):
        self.assertIn("the WAV", self.refused(wav=os.path.join(self.d, "none.wav")))
        write_wav(self.wav, 0.5, rate=44100)
        self.assertIn("44100 Hz", self.refused())

    def test_no_scratch_under_a_temp_path(self):
        code, why = eng_gates.key(self.station, self.wav, "TEST2B", "/tmp")
        self.assertEqual(code, eng_gates.EXIT_REFUSED)
        self.assertIn("temp path", why)
        self.assertEqual(self.keylog(), [])

    # ---- cuts, and PTT off ----
    def cut(self, code=eng_gates.EXIT_CUT):
        got, why = self.key()
        self.assertEqual(got, code, why)
        down = [r for r in self.keylog() if r["event"] == "key-down"]
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0]["exit"], code)
        return why, down[0]

    def test_stalled_playback_cuts_a_key(self):
        os.environ["PLAY_S"] = "10"
        t = time.monotonic()
        why, down = self.cut()
        self.assertIn("cut: playback deadline 1.5 s", why)
        self.assertLess(time.monotonic() - t, 6)
        self.assertEqual(down["unkey"], "sent")
        self.assertTrue(self.lines_low())

    def test_the_marker_going_cuts_a_key(self):
        os.environ["PLAY_S"] = "10"
        self.session.marker_after = 2  # the gate, the check before PTT on, then gone
        with unittest.mock.patch.object(eng_gates, "CHECK_S", 0.1):
            why, _ = self.cut()
        self.assertIn("marker no longer names this session", why)
        self.assertTrue(self.lines_low())

    def test_a_signal_cuts_a_key_and_ptt_goes_off(self):
        os.environ["PLAY_S"] = "10"
        threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGTERM)).start()
        before = signal.getsignal(signal.SIGTERM)
        why, down = self.cut()
        self.assertIn("cut: SIGTERM", why)
        self.assertEqual(down["unkey"], "sent")
        self.assertTrue(self.lines_low())
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_player_that_fails_cuts(self):
        os.environ["PLAY_EXIT"] = "3"
        why, _ = self.cut()
        self.assertIn("player exited 3", why)
        self.assertTrue(self.lines_low())

    def test_ptt_off_not_read_back_low_is_exit_5_and_the_watchdog_clears(self):
        class Stuck(gale_key.PttPort):
            def clear_all(self):
                self._fake_write("clear-ignored", *self._fake_state().values())

        self.station = self.make(port=Stuck("fake", self.ptt))
        why, down = self.cut(code=eng_gates.EXIT_UNKEY)
        self.assertIn("PTT OFF NOT CONFIRMED", why)
        self.assertEqual(down["unkey"], "FAILED")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and "watchdog-unkey-done" not in [r["event"] for r in self.keylog()]:
            time.sleep(0.05)
        done = [r for r in self.keylog() if r["event"] == "watchdog-unkey-done"]
        self.assertEqual([r["lines_low"] for r in done], [True])
        self.assertTrue(self.lines_low())

    # ---- check(): the gates with nothing taken, and last ----
    def test_check_runs_the_gates_and_keys_nothing_and_takes_no_lock(self):
        self.assertEqual(eng_gates.check(self.station, self.wav, "TEST2B"), (0, "every gate holds"))
        self.assertNotIn("assert-rts", self.ptt_events())
        self.assertEqual(self.keylog(), [])
        fd = eng_gates.take_lock(self.state)  # check() held no lock
        os.close(fd)
        self.interlock_why = "no interlock file"
        code, why = eng_gates.check(self.station, self.wav, "TEST2B")
        self.assertEqual(code, eng_gates.EXIT_REFUSED)
        self.assertIn("dummy-load interlock does not hold", why)
        self.assertEqual(self.keylog(), [])

    def test_last_holds_the_key_s_times_and_a_refusal_clears_it(self):
        t = time.time()
        ready = gale_key.LinePtt.ready

        def slow_ready(ptt):
            time.sleep(0.12)
            return ready(ptt)

        with unittest.mock.patch.object(gale_key.LinePtt, "ready", slow_ready):
            self.assertEqual(self.key()[0], 0)
        last = self.station.last
        self.assertLessEqual(t, last["t_on"])
        self.assertLess(last["t_on"], last["t_off"])
        self.assertAlmostEqual(last["keyed_s"], last["t_off"] - last["t_on"], delta=0.05)
        self.interlock_why = "no"
        self.assertEqual(self.key()[0], eng_gates.EXIT_REFUSED)
        self.assertIsNone(self.station.last)


class FakeUnit:
    """radio_head.DrawsUnit as eng_gates uses it: send(wav, timeout_s) -> an Outcome."""

    def __init__(self, test):
        self.t, self.sends = test, []
        self.outcome = radio_head.Outcome(True, 0, "", tx={"ptt_off": PTT_OFF})
        self.send_s = 0.0

    def send(self, wav, timeout_s):
        with wave.open(wav, "rb") as w:
            rate = w.getframerate()
        self.sends.append({"rate": rate, "timeout_s": timeout_s,
                           "mode": os.stat(wav).st_mode & 0o777})
        time.sleep(self.send_s)
        return self.outcome


class Har(Base):
    def setUp(self):
        super().setUp()
        self.unit = FakeUnit(self)
        self.pi = (0, "draws-txwav --check exit 0")
        self.station = eng_gates.Har(self.session, self.unit, pi_check=lambda: self.pi,
                                     **self.common())

    def refused(self, code=eng_gates.EXIT_REFUSED, **kw):
        got, why = self.key(**kw)
        self.assertEqual(got, code, why)
        self.assertEqual(self.unit.sends, [])
        return why

    def test_last_is_draws_send_s_tx_line(self):
        self.assertEqual(self.key(), (0, "played"))
        self.assertEqual(self.station.last["tx"], {"ptt_off": PTT_OFF})
        self.assertEqual(eng_gates.check(self.station, self.wav, "TEST2B"), (0, "every gate holds"))
        self.assertEqual(len(self.unit.sends), 1, "check() sends nothing")

    def test_a_send_counts_before_draws_send_and_confirms_ptt_off(self):
        self.assertEqual(self.key(), (0, "played"))
        self.assertEqual(len(self.unit.sends), 1)
        s = self.unit.sends[0]
        self.assertEqual((s["rate"], s["mode"]), (8000, 0o600))
        self.assertEqual(s["timeout_s"], 1.5 + eng_gates.SEND_MARGIN_S)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_the_session_heartbeats_while_the_pi_keys(self):
        self.unit.send_s = 0.5
        with unittest.mock.patch.object(eng_gates, "CHECK_S", 0.05):
            self.assertEqual(self.key()[0], 0)
        self.assertGreaterEqual(self.session.beats, 5)

    def test_no_ptt_off_time_is_exit_5(self):
        self.unit.outcome = radio_head.Outcome(True, 0, "", tx={"ptt_off": None})
        code, why = self.key()
        self.assertEqual(code, eng_gates.EXIT_UNKEY)
        self.assertIn("no PTT-off time", why)
        self.unit.outcome = radio_head.Outcome(True, 0, "", tx=None)
        self.assertEqual(self.key()[0], eng_gates.EXIT_UNKEY)

    def test_an_outcome_not_known_is_exit_5(self):
        self.unit.outcome = radio_head.Outcome(None, 6, radio_head.MAY_HAVE_GONE.format(code=6))
        code, why = self.key()
        self.assertEqual(code, eng_gates.EXIT_UNKEY)
        self.assertIn("may have gone out", why)

    def test_not_keyed_by_the_pi(self):
        self.unit.outcome = radio_head.Outcome(False, 3, radio_head.SEND_NOT_KEYED_WHY[3])
        self.assertEqual(self.key(), (eng_gates.EXIT_INTERLOCK, radio_head.SEND_NOT_KEYED_WHY[3]))
        self.unit.outcome = radio_head.Outcome(False, 10, radio_head.SEND_NOT_KEYED_WHY[10])
        self.assertEqual(self.key()[0], eng_gates.EXIT_REFUSED)

    def test_the_pi_dummy_load_check(self):
        self.pi = (3, "draws-txwav --check exit 3")
        self.assertIn("dummy-load check does not hold (draws-txwav --check exit 3)",
                      self.refused(code=eng_gates.EXIT_INTERLOCK))
        self.pi = (None, "draws-txwav --check did not answer (TimeoutExpired)")
        self.refused()
        self.pi = (255, "draws-txwav --check exit 255")
        self.refused()

    def test_the_default_pi_check_runs_draws_txwav_check_over_the_units_ssh(self):
        unit = types.SimpleNamespace(upstream_env="/nonexistent/upstream.env",
                                     child_env=lambda: {"PATH": "/usr/bin:/bin"})
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return types.SimpleNamespace(returncode=0)
        with unittest.mock.patch.object(eng_gates.subprocess, "run", run):
            self.assertEqual(eng_gates.txwav_check(unit), (0, "draws-txwav --check exit 0"))
        self.assertEqual(seen[0][:5], ["bash", "-c", radio_head.SSH_SCRIPT, "draws-unit", "/nonexistent/upstream.env"])
        self.assertEqual(seen[0][5], "exec /usr/local/bin/draws-txwav --check")

    def test_take_over_and_lock(self):
        self.session.marker = False
        self.refused()
        self.session.marker = True
        fd = eng_gates.take_lock(self.state)
        try:
            self.refused(code=eng_gates.EXIT_LOCKED)
        finally:
            os.close(fd)

    def test_amateur_only(self):
        self.refused(label="TEST1")
        self.refused(label="TESTPH")

    def test_the_level(self):
        write_wav(self.wav, 0.5, amp=23000)
        self.assertIn("-6 dBFS cap", self.refused())


class RealSession(Base):
    """eng_gates against the real eng_takeover.Session, built by eng_takeover.session() from the environment the
    guard gives: a heartbeat pipe, a marker file naming the session, a state dir. The PTT descriptor is
    gale-key's fake port (gale_key.PttPort.from_fd stands in from_fake on it)."""

    def setUp(self):
        super().setUp()
        import eng_takeover
        self.et = eng_takeover
        p = unittest.mock.patch.object(gale_key, "FAKES", True)
        p.start()
        self.addCleanup(p.stop)
        self.hb_r, hb_w = os.pipe()
        os.set_blocking(self.hb_r, False)
        self.addCleanup(os.close, self.hb_r)
        self.addCleanup(os.close, hb_w)
        self.marker = os.path.join(self.d, "active")
        self.mark("eng-real-1")
        env = {"GREYBEARD_ENG_SESSION": "eng-real-1", "GREYBEARD_ENG_STATION": "gangleri",
               "GREYBEARD_ENG_HB_FD": str(hb_w), "GREYBEARD_ENG_PTT_FD": "99",
               "GREYBEARD_ENG_DEADLINE": str(time.time() + 600), "GREYBEARD_ENG_STATE_DIR": self.state}
        self.session = eng_takeover.session(env)
        self.assertIsInstance(self.session, eng_takeover.Session)
        self.assertIs(eng_gates.Session, eng_takeover.Session)  # one interface
        self.session.marker_path = self.marker
        self.ptt = os.path.join(self.d, "ptt.fake")
        open(self.ptt, "w").close()
        p = unittest.mock.patch.object(gale_key.PttPort, "from_fd",
                                       classmethod(lambda cls, fd: cls.from_fake(self.ptt) if fd == 99 else None))
        p.start()
        self.addCleanup(p.stop)
        self.gk_state = self.mkdir("gale-key-state", 0o770)
        self.player = os.path.join(self.d, "player.py")
        self.put(self.player, FAKE_PLAYER)
        env = {"FAKE_PTT": self.ptt, "FAKE_PLAY_LOG": os.path.join(self.d, "play.jsonl"), "PLAY_S": "0.3",
               "PLAY_EXIT": "0"}
        p = unittest.mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.hc = types.SimpleNamespace(state_dir=self.gk_state,
                                        radio_table=None, channels_dir=None, audio_card="FAKECARD")
        self.station = eng_gates.Gangleri(self.session, hc=self.hc, line="rts",
                                          player=[sys.executable, "-I", self.player], interlock=lambda: None,
                                          **self.common())

    def mark(self, sid):
        self.put(self.marker, f"session={sid}\nstarted=2026-01-01T00:00:00Z\n")

    def beats(self):
        try:
            return len(os.read(self.hb_r, 1 << 16))
        except BlockingIOError:
            return 0

    def test_the_port_is_the_sessions_ptt_port_and_a_key_beats_the_guards_pipe(self):
        self.assertEqual(self.station.port.path, self.ptt)
        with unittest.mock.patch.object(eng_gates, "CHECK_S", 0.05):
            self.assertEqual(self.key(), (0, "played"))
        self.assertGreater(self.beats(), 0)
        evs = [r["ev"] for r in jsonl(self.ptt)]
        self.assertEqual(evs.count("assert-rts"), 1)
        last = jsonl(self.ptt)[-1]
        self.assertFalse(last["rts"] or last["dtr"])

    def test_the_marker_file_decides(self):
        self.mark("someone-else")
        self.assertFalse(self.session.marker_ok())
        code, why = self.key()
        self.assertEqual(code, eng_gates.EXIT_REFUSED)
        self.assertIn("marker does not name this session", why)
        os.unlink(self.marker)
        self.assertFalse(self.session.marker_ok())
        self.assertEqual(self.key()[0], eng_gates.EXIT_REFUSED)
        self.assertNotIn("assert-rts", [r["ev"] for r in jsonl(self.ptt)])
        self.mark("eng-real-1")
        self.assertTrue(self.session.marker_ok())

    def test_a_session_without_a_ptt_descriptor_cannot_build_gangleri(self):
        self.session.ptt_fd = None
        self.assertIsNone(self.session.ptt_port())
        with self.assertRaises(eng_gates.Refused):
            eng_gates.Gangleri(self.session, hc=self.hc, line="rts", player=["true"], interlock=lambda: None,
                               **self.common())

    def test_har_on_the_real_session(self):
        unit = FakeUnit(self)
        unit.send_s = 0.3
        st = eng_gates.Har(self.session, unit, pi_check=lambda: (0, "ok"), **self.common())
        with unittest.mock.patch.object(eng_gates, "CHECK_S", 0.05):
            self.assertEqual(eng_gates.key(st, self.wav, "TEST2B", self.scratch), (0, "played"))
        self.assertGreater(self.beats(), 0)
        self.assertEqual(len(unit.sends), 1)


if __name__ == "__main__":
    unittest.main()
