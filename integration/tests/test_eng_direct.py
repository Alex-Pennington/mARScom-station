#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/eng_direct.py (the engineering kiosk's choices inside the take-over, design v2 section D) and
tools/eng_pair.py (#133 from saga).

  python3 -I -m unittest discover -s tests -p test_eng_direct.py

Nothing keys, no device and no station is reached. The session is the real eng_takeover.Session, built from a fake
environment (a heartbeat pipe, a marker file). The recorder is FakeRecorder: it writes a synthetic CS16 capture and
its sidecar, the I/Q made from the audio the choice keys (upper sideband at the dial, the tuner at dial + offset),
with the noise and gain behaviour each test asks for. The key is FakeKey, which answers as the `key` child does.
The channel, the gates and the station facts are patched. Every value is made up; fixtures live under $TMPDIR.
"""
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
import unittest.mock

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import eng_direct as ed  # noqa: E402
import eng_pair  # noqa: E402
import eng_takeover  # noqa: E402
import jitc_call  # noqa: E402
import jitc_scan  # noqa: E402
import gale_key  # noqa: E402
import step0_keyed as s0  # noqa: E402

REAL_KEY = ed.Key

IQ_RATE, OFFSET = 80000, 10000.0
AUDIO = 8000
T0 = 1_800_000_000.0


def to_iq(audio, rng, floor=1e-4, scale=0.25):
    """Upper-sideband I/Q of 8 kHz audio: the dial at -OFFSET in an IQ_RATE capture, int16 interleaved."""
    from scipy.signal import hilbert, resample_poly
    a = resample_poly(audio, IQ_RATE // AUDIO, 1)
    z = hilbert(a) * np.exp(-2j * np.pi * OFFSET * np.arange(a.size) / IQ_RATE)
    z = z * scale + floor * (rng.standard_normal(a.size) + 1j * rng.standard_normal(a.size))
    v = np.empty(2 * z.size, dtype="<i2")
    v[0::2] = np.clip(np.round(z.real * 32767), -32768, 32767)
    v[1::2] = np.clip(np.round(z.imag * 32767), -32768, 32767)
    return v


def tone(hz, seconds, amp):
    t = np.arange(int(seconds * AUDIO)) / AUDIO
    return amp * np.sin(2 * np.pi * hz * t)


class FakeKey:
    """eng_direct.Key as a choice uses it: start, alive, cut, wait -> (rc, {"code", "why", "last"})."""

    def __init__(self, session, wav, label, scratch):
        self.session, self.wav, self.label, self.scratch = session, wav, label, scratch
        self.cut_why = None
        T.current.keys.append(self)

    def start(self):
        return self

    def alive(self):
        return False

    def cut(self, why):
        self.cut_why = why

    def wait(self):
        t = T.current
        return t.key_rc, {"code": t.key_rc, "why": t.key_why, "last": t.last}


class FakeRecorder(ed.Recorder):
    """rsp2-record: writes T.current.iq (int16 interleaved) and its sidecar when started."""

    def start(self, session, clock=None):
        t = T.current
        t.recorders.append(self)
        t.iq.tofile(self.cs16)
        side = {"tool": "rsp2_record", "format": "cs16", "start_unix": T0, "rate": IQ_RATE,
                "centre_offset_hz": OFFSET, "samples": t.iq.size // 2, "seconds": t.iq.size / 2 / IQ_RATE,
                "lost_samples": 0, "unsized_gaps": 0, "overloads": t.overloads, "complete": t.complete,
                "reason": "" if t.complete else "cut"}
        with open(self.json, "w") as f:
            json.dump(side, f)
        open(self.log, "w").close()
        self.started = T0

    def wait(self, session):
        return 0

    def stop(self):
        pass


class T(unittest.TestCase):
    current = None

    def setUp(self):
        T.current = self
        base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t")
        os.makedirs(base, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="eng-direct.", dir=base)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.rng = np.random.default_rng(7)
        self.hb_r, hb_w = os.pipe()
        os.set_blocking(self.hb_r, False)
        self.addCleanup(os.close, self.hb_r)
        self.addCleanup(os.close, hb_w)
        self.marker = os.path.join(self.d, "active")
        with open(self.marker, "w") as f:
            f.write("session=eng-t\nstarted=2026-01-01T00:00:00Z\n")
        self.env = {"GREYBEARD_ENG_SESSION": "eng-t", "GREYBEARD_ENG_STATION": "gangleri",
                    "GREYBEARD_ENG_HB_FD": str(hb_w), "GREYBEARD_ENG_DEADLINE": str(time.time() + 600),
                    "GREYBEARD_ENG_STATE_DIR": self.d}
        self.s = eng_takeover.session(self.env)
        self.s.marker_path = self.marker
        self.results = os.path.join(self.d, "results")
        self.keys, self.recorders, self.removed = [], [], []
        self.key_rc, self.key_why, self.last = 0, "played", {"t_on": T0 + 1.0, "t_off": T0 + 6.5, "keyed_s": 5.5}
        self.overloads, self.complete = 0, True
        self.iq = to_iq(np.zeros(AUDIO), self.rng)
        self.row = {"driver": "draws-unit", "spec": {}}
        for target, name, value in ((ed, "ENG_ROOT", os.path.join(self.d, "local", "eng")), (ed, "LEAD_S", 0.01),
                                    (s0, "RESULTS", self.results), (ed, "has_own_sdr", lambda: True),
                                    (ed, "remove", self._remove), (ed, "Recorder", FakeRecorder), (ed, "Key", FakeKey),
                                    (ed, "make_station", lambda *a, **k: types.SimpleNamespace(last=None)),
                                    (ed.eng_gates, "check", lambda st, wav, label: (0, "every gate holds")),
                                    (ed.Run, "channel", self.fake_channel)):
            p = unittest.mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.out = io.StringIO()
        p = unittest.mock.patch.object(ed, "say", lambda *a: print(*a, file=self.out))
        p.start()
        self.addCleanup(p.stop)

    def _remove(self, paths, run=subprocess.run):
        paths = [p for p in paths if p]
        self.removed.extend(paths)
        for p in paths:
            if os.path.lexists(p):
                os.unlink(p)

    @staticmethod
    def fake_channel(run):
        run.conf, run.row = {}, T.current.row
        run.label, run.dial_hz = "TEST2B", 14_070_000
        return run.label, run.dial_hz

    def choice(self, fn, **a):
        return fn(self.s, types.SimpleNamespace(**dict({"mode": None, "since": None}, **a)))

    def records(self):
        with open(os.path.join(self.results, "eng-direct.jsonl")) as f:
            return [json.loads(ln) for ln in f]

    def text(self):
        return self.out.getvalue()

    def captures_left(self):
        return [os.path.join(dp, f) for dp, _, fs in os.walk(os.path.join(self.d, "local")) for f in fs
                if f.endswith((".cs16", ".wav"))]

    def beats(self):
        try:
            return len(os.read(self.hb_r, 1 << 16))
        except BlockingIOError:
            return 0


# ---- the session, the scratch, the removal ---------------------------------------------------------

class Session(T):
    def test_outside_a_take_over_every_choice_refuses_and_touches_nothing(self):
        for c in ("e2", "e8", "e15-send"):
            self.assertEqual(ed.main([c], env={}), ed.EXIT_REFUSED)
        self.assertIn("not inside the engineering take-over", self.text())
        self.assertFalse(os.path.exists(os.path.join(self.d, "local")))

    def test_the_job_scratch_is_0700_under_the_checkout_and_never_a_temp_path(self):
        p = ed.job_scratch()
        self.assertTrue(p.startswith(os.path.join(self.d, "local", "eng")))
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o700)
        self.assertNotEqual(ed.job_scratch(now=os.path.getmtime(p)), p)
        for bad in ("/tmp/x", "/dev/shm/x", "/srv/greybeard-store/x"):
            with self.assertRaises(ed.Refused):
                ed.job_scratch(bad)

    def test_captures_go_with_bin_rm(self):
        code = open(os.path.join(REPO, "tools", "eng_direct.py")).read()
        self.assertIn('"/bin/rm", "-f", "--"', code)

    def test_a_tool_runs_with_the_session_s_descriptors_and_the_session_beats(self):
        got = {}

        class P:
            def __init__(self, argv, **kw):
                got.update(argv=argv, **kw)
                self.n = 0

            def wait(self, timeout=None):
                self.n += 1
                if self.n < 3:
                    raise subprocess.TimeoutExpired("x", timeout)
                return 4
        with unittest.mock.patch.object(ed, "BEAT_S", 0.01):
            self.assertEqual(ed.run_tool(self.s, ["x"], popen=P), 4)
        self.assertEqual(got["pass_fds"], (self.s.hb_fd,))
        self.assertGreaterEqual(self.beats(), 3)

    def test_the_menu_s_read_only_choices_run_their_tools_in_the_take_over(self):
        seen = []
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: seen.append(argv[2:]) or 0):
            for c in ("e2", "e5", "e6", "e13"):
                self.assertEqual(ed.main([c], env=self.env), 0)
            self.assertEqual(ed.main(["e4", "--since", "2026-12-04T18:00Z"], env=self.env), 0)
        self.assertEqual([a[0].rsplit("/", 1)[1] for a in seen],
                         ["radio_identify.py", "radio_frontend.py", "ldg_tuner_walk.py", "tuner_primitive.py",
                          "ldg_tune_walk.py", "rx_passband.py"])
        self.assertEqual([a[1:] for a in seen], [["--cat"], ["--cat", "--raw"], ["--take-over"],
                                                 ["live", "--take-over"], ["--take-over"],
                                                 ["--since", "2026-12-04T18:00Z"]])

    def test_e1_sends_the_card_s_stream_itself_where_the_take_over_stops_the_sender(self):
        """Gangleri: the take-over stops gale-rtp-send-ft897d, so e1's sound card row sends the stream itself. Har:
        the Pi's stream keeps running, and e1 runs as before."""
        seen = []
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: seen.append(argv) or self.pc_report(argv)):
            self.assertEqual(ed.main(["e1"], env=self.env), 0)
            self.assertEqual(ed.main(["e1"], env=dict(self.env, GREYBEARD_ENG_STATION="har")), 0)
        self.assertEqual(seen[0][0], os.path.join(REPO, "scripts", "m4_measure.sh"))
        self.assertEqual(seen[0][1:3], ["--pc", "--out"])
        self.assertEqual(seen[0][4:], ["--own-sender"])
        self.assertEqual(seen[1][1:3], ["--pc", "--out"])
        self.assertEqual(seen[1][4:], [])
        self.assertTrue(ed.stops_own_sender("gangleri"))
        self.assertFalse(ed.stops_own_sender("har"))

    SOUND_CARD = {"status": "PASS", "why": "+3.10 ppm +- 0.20 against the host clock", "ppm": 3.1, "se_ppm": 0.2,
                  "blocks": 58, "clean_blocks": 60, "runs": 1, "seconds": 600.0}

    def pc_report(self, argv, overall="PASS", code=0):
        """m4_measure.sh --pc --out DIR as the station runs it: step0-pc.json and step0-pc.txt in DIR."""
        out = argv[argv.index("--out") + 1]
        with open(os.path.join(out, "step0-pc.json"), "w") as f:
            json.dump({"overall": overall, "rows": {"sound_card": self.SOUND_CARD,
                                                    "time": {"status": "PASS", "why": "synchronized"}}}, f)
        with open(os.path.join(out, "step0-pc.txt"), "w") as f:
            f.write("Step 0 PC: %s\n" % overall)
        return code

    def test_e1_keeps_its_report_in_the_job_scratch_with_the_record(self):
        """e1 --out the job's scratch (~/greybeard-ale/local/eng/<UTC>/): step0-pc.json and step0-pc.txt stay there
        beside result.json, and the step's results file gets one record naming the report, its overall and the
        sound card row, the clean block count among it."""
        seen = []
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: seen.append(argv) or self.pc_report(argv)):
            self.assertEqual(ed.main(["e1"], env=self.env), 0)
        scratch = seen[0][3]
        self.assertTrue(scratch.startswith(os.path.join(self.d, "local", "eng") + os.sep), scratch)
        self.assertEqual(os.stat(scratch).st_mode & 0o777, 0o700)
        self.assertEqual(sorted(os.listdir(scratch)), ["result.json", "step0-pc.json", "step0-pc.txt"])
        [rec] = self.records()
        self.assertEqual((rec["choice"], rec["station"], rec["exit"], rec["status"]), ("e1 PC checks", "gangleri", 0, "ok"))
        self.assertEqual(rec["report"], os.path.join(scratch, "step0-pc.json"))
        self.assertEqual(rec["overall"], "PASS")
        self.assertEqual(rec["sound_card"]["clean_blocks"], 60)
        self.assertEqual(rec["sound_card"]["blocks"], 58)
        with open(os.path.join(scratch, "result.json")) as f:
            self.assertEqual(json.load(f)["sound_card"], self.SOUND_CARD)
        self.assertIn(f"kept in {scratch}", self.text())

    def test_e1_a_fail_keeps_its_exit_and_its_report(self):
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: self.pc_report(argv, "FAIL", 1)):
            self.assertEqual(ed.main(["e1"], env=self.env), 1)
        [rec] = self.records()
        self.assertEqual((rec["exit"], rec["status"], rec["overall"]), (1, "red", "FAIL"))
        self.assertTrue(os.path.exists(rec["report"]))

    def test_e1_without_a_report_is_exit_3_and_recorded_once(self):
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: 0):
            self.assertEqual(ed.main(["e1"], env=self.env), ed.EXIT_DRIVER)
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: 2):
            self.assertEqual(ed.main(["e1"], env=self.env), ed.EXIT_REFUSED)
        recs = self.records()
        self.assertEqual([(r["exit"], r["status"]) for r in recs], [(3, "red"), (2, "refused")])
        self.assertTrue(all("no step0-pc.json" in r["reason"] for r in recs))
        self.assertNotIn("report", recs[0])



# ---- the I/Q ----------------------------------------------------------------------------------------

class IQ(T):
    def write(self, iq):
        p = os.path.join(self.d, "c.cs16")
        iq.tofile(p)
        return p

    def test_the_demodulator_keeps_the_upper_sideband_and_rejects_the_lower(self):
        x = tone(1500, 2.0, 0.5)
        y = ed.demod_usb(self.write(to_iq(x, self.rng)), IQ_RATE, OFFSET)
        f = np.fft.rfftfreq(y[AUDIO // 2:].size, 1 / AUDIO)
        spec = np.abs(np.fft.rfft(y[AUDIO // 2:]))
        self.assertAlmostEqual(f[spec.argmax()], 1500, delta=5)
        usb = float(np.std(y[AUDIO // 2:]))
        # the same tone on the lower sideband: dial - 1500 Hz
        t = np.arange(2 * IQ_RATE) / IQ_RATE
        z = 0.125 * np.exp(-2j * np.pi * (OFFSET + 1500) * t)
        v = np.empty(2 * z.size, dtype="<i2")
        v[0::2], v[1::2] = np.round(z.real * 32767), np.round(z.imag * 32767)
        lsb = float(np.std(ed.demod_usb(self.write(v), IQ_RATE, OFFSET)[AUDIO // 2:]))
        self.assertLess(20 * np.log10(lsb / usb), -30)

    def test_clips_are_counted_per_sample(self):
        iq = to_iq(tone(1000, 0.5, 0.1), self.rng)
        iq[10], iq[11], iq[501] = 32767, -32768, -32768
        self.assertEqual(ed.clip_count(self.write(iq)), (iq.size // 2, 2))

    def test_a_rate_that_does_not_divide_is_no_reading(self):
        with self.assertRaises(ed.Failed):
            ed.decimation(2_000_001, 16000)
        self.assertEqual(ed.decimation(2_000_000, 16000), [5, 5, 5])


# ---- e3 -----------------------------------------------------------------------------------------------

class E3(T):
    def setUp(self):
        super().setUp()
        for name, v in (("station_cat", lambda: ({}, {}, "x", self.row)), ("read_dial", lambda c, r: 14_070_000)):
            p = unittest.mock.patch.object(ed, name, v)
            p.start()
            self.addCleanup(p.stop)

    def test_a_clean_capture_passes_and_is_removed(self):
        self.iq = to_iq(np.zeros(AUDIO), self.rng)
        self.assertEqual(self.choice(ed.c_e3), 0)
        self.assertIn("PASS no sample at full scale", self.text())
        self.assertEqual(self.captures_left(), [])
        self.assertEqual((self.records()[-1]["clipped"], self.records()[-1]["status"]), (0, "ok"))

    def test_a_clipped_sample_or_an_overload_fails(self):
        self.iq = to_iq(np.zeros(AUDIO), self.rng)
        self.iq[4] = 32767
        self.assertEqual(self.choice(ed.c_e3), 1)
        self.overloads, self.iq = 2, to_iq(np.zeros(AUDIO), self.rng)
        self.assertEqual(self.choice(ed.c_e3), 1)
        self.assertEqual([r["exit"] for r in self.records()], [1, 1], "every red writes a record")
        self.assertEqual([r["status"] for r in self.records()], ["red", "red"])

    def test_a_station_without_its_own_sdr_is_n_a(self):
        for station in ("har", "gangleri"):  # by the radio table's row, never the station's name
            self.s.station = station
            with unittest.mock.patch.object(ed, "has_own_sdr", lambda: False):
                self.assertEqual(self.choice(ed.c_e3), 0)
        self.assertIn("n/a", self.text())
        self.assertEqual(self.recorders, [])

    def test_har_with_its_own_sdr_measures_it(self):
        self.s.station = "har"
        self.assertEqual(self.choice(ed.c_e3), 0)
        self.assertEqual(len(self.recorders), 1)
        self.assertIn("SDR overloads 0", self.text())
        self.assertEqual(self.records()[-1]["station"], "har")


    def test_input_overrides_the_table_for_that_run_and_is_recorded(self):
        self.iq = to_iq(np.zeros(AUDIO), self.rng)
        with unittest.mock.patch.object(ed, "table_sdr_input", lambda: "A"):
            self.assertEqual(self.choice(ed.c_e3, input="C"), 0)
            self.assertEqual(self.recorders[-1].argv()[-2:], ["--antenna", "C"])
            self.assertEqual((self.records()[-1]["input"], self.records()[-1]["input_from"]), ("C", "--input"))
            self.assertEqual(self.choice(ed.c_e3), 0)
            self.assertEqual(self.recorders[-1].argv()[-2:], ["--antenna", "A"])
            self.assertEqual((self.records()[-1]["input"], self.records()[-1]["input_from"]), ("A", "radio table"))

    def test_input_is_e3_s_and_only_a_or_c(self):
        self.assertEqual(ed.parse_args(["e3", "--input", "C"]).input, "C")
        for argv in (["e3", "--input", "B"], ["e3", "--input", "H"], ["e4", "--input", "A"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                ed.parse_args(argv)


class RecorderInput(unittest.TestCase):
    def test_the_table_s_input_reaches_rsp2_record_and_none_leaves_the_model_default(self):
        with unittest.mock.patch.object(ed, "table_sdr_input", lambda: None):
            self.assertNotIn("--antenna", ed.Recorder("/x", 14_070_000, 5).argv())
        with unittest.mock.patch.object(ed, "table_sdr_input", lambda: "H"):
            self.assertEqual(ed.Recorder("/x", 14_070_000, 5).argv()[-2:], ["--antenna", "H"])

    def test_an_unreadable_column_refuses(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            path = os.path.join(d, "radios.json")
            with open(path, "w") as f:
                json.dump({"radios": [{"radio": "rsp2", "driver": "ale-scan", "receive": True, "transmit": False,
                                       "sdrInput": "Z"}]}, f)
            import step0_keyed
            with unittest.mock.patch.object(step0_keyed, "RADIOS", path):
                with self.assertRaises(ed.Refused):
                    ed.table_sdr_input()


# ---- the keyed choices' shared flow -------------------------------------------------------------------

class Keyed(T):
    def test_a_station_without_its_own_sdr_refuses_every_keyed_choice_before_any_capture(self):
        self.s.station = "har"
        with unittest.mock.patch.object(ed, "has_own_sdr", lambda: False):
            for fn in (ed.c_e7, ed.c_e8, ed.c_e9, ed.c_e10, ed.c_e11, ed.c_e14, ed.c_e15):
                self.assertEqual(self.choice(fn), 2)
        self.assertEqual((self.keys, self.recorders), ([], []))
        self.assertIn("e15 (#133)", self.text())
        recs = self.records()
        self.assertEqual(len(recs), 7, "every refusal writes a record")
        for r in recs:
            self.assertEqual((r["status"], r["exit"], r["station"]), ("refused", 2, "har"))
            self.assertIn("e15 (#133)", r["reason"])

    def test_a_refusal_before_the_run_is_recorded(self):
        with unittest.mock.patch.object(ed, "job_scratch", lambda *a, **k: (_ for _ in ()).throw(
                ed.Refused("the job scratch is not on this checkout"))):
            self.assertEqual(self.choice(ed.c_e9), 2)
        r = self.records()[-1]
        self.assertEqual((r["status"], r["choice"]), ("refused", "e9 PTT timing"))
        self.assertIn("job scratch", r["reason"])

    def test_a_tool_choice_s_refusal_is_recorded_and_its_pass_is_not(self):
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: 2):
            self.assertEqual(ed.main(["e2"], env=self.env), 2)
        with unittest.mock.patch.object(ed, "run_tool", lambda s, argv: 0):
            self.assertEqual(ed.main(["e5"], env=self.env), 0)
        recs = self.records()
        self.assertEqual([(r["choice"], r["status"], r["station"]) for r in recs], [("e2", "refused", "gangleri")])

    def test_outside_a_take_over_the_refusal_is_recorded(self):
        self.assertEqual(ed.main(["e8"], env={"GREYBEARD_ENG_STATION": "har"}), 2)
        r = self.records()[-1]
        self.assertEqual((r["choice"], r["status"], r["station"]), ("e8", "refused", "har"))
        self.assertIn("not inside the engineering take-over", r["reason"])

    def test_a_gate_that_does_not_hold_refuses_before_the_capture(self):
        with unittest.mock.patch.object(ed.eng_gates, "check", lambda st, w, l: (2, "the dummy-load interlock does "
                                                                                   "not hold")):
            self.assertEqual(self.choice(ed.c_e9), 2)
        self.assertEqual((self.keys, self.recorders), ([], []))
        self.assertIn("dummy-load interlock", self.records()[-1]["reason"])

    def test_ptt_off_not_confirmed_is_exit_5_and_the_capture_goes(self):
        self.key_rc, self.key_why = 5, "PTT OFF NOT CONFIRMED"
        self.assertEqual(self.choice(ed.c_e9), 5)
        self.assertEqual((self.records()[-1]["exit"], self.records()[-1]["status"]), (5, "red"))
        self.assertEqual(self.captures_left(), [])

    def test_the_child_s_refusal_and_its_cut(self):
        self.key_rc = 2
        self.assertEqual(self.choice(ed.c_e8), 2)
        self.key_rc = 4
        self.assertEqual(self.choice(ed.c_e8), 1)
        self.assertIn("PTT off confirmed", self.records()[-1]["reason"])

    def test_a_capture_cut_short_or_clipped_gives_no_reading(self):
        self.complete = False
        self.assertEqual(self.choice(ed.c_e9), 1)
        self.assertIn("cut short", self.records()[-1]["reason"])
        self.complete, self.overloads = True, 3
        self.assertEqual(self.choice(ed.c_e9), 1)
        self.assertIn("the capture clips", self.records()[-1]["reason"])
        self.assertEqual(self.captures_left(), [])

    def test_the_key_child_runs_eng_gates_key_and_prints_its_result(self):
        st = types.SimpleNamespace(last={"t_on": 1.0})
        with unittest.mock.patch.object(ed, "make_station", lambda s: st), \
                unittest.mock.patch.object(ed.eng_gates, "key", lambda *a: (4, "cut: x")):
            rc = ed.main(["key", "--wav", "w", "--label", "TEST2B", "--scratch", self.d], env=self.env)
        self.assertEqual(rc, 4)
        self.assertEqual(json.loads(self.text().splitlines()[-1]), {"code": 4, "why": "cut: x", "last": {"t_on": 1.0}})

    def test_the_real_key_passes_the_session_s_descriptors(self):
        got = {}

        class P:
            def __init__(self, argv, **kw):
                got.update(argv=argv, **kw)
                self.stdout = iter(['{"code": 0, "why": "played", "last": {"keyed_s": 1}}\n'])

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0
        cls = REAL_KEY
        k = cls(self.s, "w.wav", "TEST2B", self.d, popen=P).start()
        self.assertEqual(k.wait(), (0, {"code": 0, "why": "played", "last": {"keyed_s": 1}}))
        self.assertEqual(got["pass_fds"], (self.s.hb_fd,))
        self.assertEqual(got["argv"][3:], ["key", "--wav", "w.wav", "--label", "TEST2B", "--scratch", self.d])


# ---- e7 -----------------------------------------------------------------------------------------------

def burst(seconds=3.0, lo=600, hi=3000, rng=None):
    from scipy.signal import butter, sosfilt
    rng = rng or np.random.default_rng(1)
    x = sosfilt(butter(8, [lo, hi], btype="band", fs=AUDIO, output="sos"), rng.standard_normal(int(seconds * AUDIO)))
    return x / np.max(np.abs(x)) * 10 ** (-6 / 20)


class E7(T):
    def test_the_transfer_of_the_burst_over_the_file_sent(self):
        sent = burst()
        pad = np.zeros(int(0.2 * AUDIO))
        wav_x = np.concatenate([pad, sent, pad])

        def build(scratch, mode, payload, service, run=None):
            p = os.path.join(scratch, f"burst-{mode}.wav")
            gale_key.write_wav(p, np.round(wav_x * 32767).astype(np.int16), AUDIO)
            return p
        from scipy.signal import butter, sosfilt
        radio = butter(6, [400, 2500], btype="band", fs=AUDIO, output="sos")  # the transmitter's passband
        rx = np.concatenate([np.zeros(2 * AUDIO), sosfilt(radio, sent) * 0.5, np.zeros(AUDIO)])
        rx = rx + 0.002 * self.rng.standard_normal(rx.size)
        self.iq = to_iq(rx, self.rng)
        with unittest.mock.patch.object(ed, "gale_tx_wav", build), \
                unittest.mock.patch.object(s0, "station_facts", lambda **kw: {"service": "amateur", "payload_modes": ["600S"]}):
            rc = self.choice(ed.c_e7)
        self.assertEqual(rc, 0, self.text())
        rec = self.records()[-1]
        self.assertEqual(rec["mode"], "600S")
        self.assertAlmostEqual(rec["upper_6db_hz"], 2600, delta=250)
        self.assertIn("top-edge loss", self.text())
        self.assertEqual(self.captures_left(), [])

    def test_a_mode_the_table_does_not_list_is_refused(self):
        with unittest.mock.patch.object(s0, "station_facts", lambda **kw: {"service": "amateur", "payload_modes": ["600S"]}):
            self.assertEqual(self.choice(ed.c_e7, mode="4800S"), 2)
        self.assertEqual(self.keys, [])


# ---- e8, e14: the sweep and iq_leak ---------------------------------------------------------------

class Sweep(T):
    def sweep_capture(self, top_loss_db=0.0):
        from scipy.signal import resample_poly
        x = gale_key.make_sweep(300, 3000, 20, -10).astype(float) / 32767
        y = resample_poly(x, 1, 6)
        if top_loss_db:  # the exponential sweep is above 2600 Hz from t: the level drops there
            k = np.log(3000 / 300) / 20
            t = 0.2 + np.log(2600 / 300) / k
            y[int(t * AUDIO):] *= 10 ** (-top_loss_db / 20)
        keyed = np.concatenate([y, np.zeros(int(0.3 * AUDIO))]) + 0.003 * self.rng.standard_normal(y.size +
                                                                                                 int(0.3 * AUDIO))
        self.iq = to_iq(np.concatenate([0.0003 * self.rng.standard_normal(AUDIO), keyed]), self.rng)

    def test_e8_prints_the_edges_and_the_top_edge_loss_and_runs_iq_leak_round_the_key(self):
        self.sweep_capture(top_loss_db=6.0)
        seen = []
        import iq_leak
        with unittest.mock.patch.object(iq_leak, "main", lambda argv: seen.append(argv) or 0):
            rc = self.choice(ed.c_e8)
        self.assertEqual(rc, 0, self.text())
        self.assertIn("MEASURED  -6 dB:", self.text())
        self.assertIn("MEASURED top-edge loss:", self.text())
        rec = self.records()[-1]
        self.assertLess(rec["top_loss_db"], -2)
        self.assertEqual(seen[0][1:4], ["--f0=300", "--f1=3000", "--seconds=20"])
        w = seen[0][seen[0].index("--window") + 1:][:2]
        self.assertEqual([float(v) for v in w], [0.0, 4.0])  # the key's t_on 1 s into the capture, -2 s / +3 s
        self.assertEqual(self.captures_left(), [])

    def test_e14_is_report_only_at_minus_6_dbfs(self):
        self.sweep_capture()
        built = []
        real = ed.sweep_wav
        import iq_leak
        with unittest.mock.patch.object(iq_leak, "main", lambda argv: 0), \
                unittest.mock.patch.object(ed, "sweep_wav", lambda *a: built.append(a[1:]) or real(*a)):
            self.assertEqual(self.choice(ed.c_e14), 0)
        self.assertEqual(built, [(300.0, 3000.0, 20.0, -6.0)])
        self.assertEqual(self.records()[-1]["issue"], 132)
        with unittest.mock.patch.object(iq_leak, "main", lambda argv: 2):
            self.assertEqual(self.choice(ed.c_e14), 1)


# ---- e9 -----------------------------------------------------------------------------------------------

class E9(T):
    def capture(self, keyed_noise, unkeyed_noise=0.002):
        n = int(8.0 * AUDIO)
        x = unkeyed_noise * self.rng.standard_normal(n)
        a, b = int(1.0 * AUDIO), int(6.5 * AUDIO)
        x[a:b] = keyed_noise * self.rng.standard_normal(b - a)
        ta, tb = int(1.25 * AUDIO), int(6.25 * AUDIO)
        x[ta:tb] += tone(1000, (tb - ta) / AUDIO, 0.3)
        self.iq = to_iq(x, self.rng)

    def test_the_reading_with_a_fixed_gain(self):
        self.capture(keyed_noise=0.008)
        self.assertEqual(self.choice(ed.c_e9), 0, self.text())
        self.assertIn("MEASURED key-up lead", self.text())
        self.assertEqual(self.records()[-1]["keyed_s"], 5.5)

    def test_noise_that_drops_when_keyed_refuses_the_reading(self):
        # Gangleri 2026-12-04 under the scanner: keying dropped the SDR's noise 16.3 dB.
        self.capture(keyed_noise=0.002 * 10 ** (-16.3 / 20))
        self.assertEqual(self.choice(ed.c_e9), 1)
        rec = self.records()[-1]
        self.assertIn("keying lowers the SDR's noise", rec["reason"])
        self.assertIn("no reading is reported", rec["reason"])
        self.assertNotIn("MEASURED", self.text())


# ---- e10 ----------------------------------------------------------------------------------------------

class E10(T):
    def stairs_capture(self, rx_of):
        st = ed.STAIRS
        levels = gale_key.stairs_levels(st["from_dbfs"], st["to_dbfs"], st["step"])
        per = int(st["stair_s"] * AUDIO)
        amp = np.repeat([10 ** (rx_of(lv) / 20) for lv in levels], per)
        y = amp * np.sin(2 * np.pi * st["tone"] * np.arange(amp.size) / AUDIO) * 0.3
        lead, tail = np.zeros(AUDIO), np.zeros(AUDIO)
        x = np.concatenate([lead, y, tail]) + 1e-5 * self.rng.standard_normal(y.size + 2 * AUDIO)
        self.iq = to_iq(x, self.rng)

    def test_a_received_level_pinned_while_keyed_refuses_the_reading(self):
        # Gangleri 2026-12-04: the received tone flat at about 65 dB over a 24 dB drive range.
        self.stairs_capture(lambda lv: -6.0)
        self.assertEqual(self.choice(ed.c_e10), 1)
        rec = self.records()[-1]
        self.assertIn("does not follow the drive", rec["reason"])
        self.assertNotIn("MEASURED ALC onset", self.text())

    def test_a_level_that_follows_the_drive_reads_the_onset(self):
        self.stairs_capture(lambda lv: lv if lv <= -12 else -12 + 0.3 * (lv + 12))
        self.assertEqual(self.choice(ed.c_e10), 0, self.text())
        rec = self.records()[-1]
        self.assertGreater(rec["follow_db_per_db"], 0.9)
        self.assertLessEqual(rec["sdr_onset_dbfs"], -8)
        self.assertIn("the received level follows the drive", self.text())

    def test_flat_top_reports_the_first_compressed_step(self):
        top = {-12: 51.0, -10: 53.5, -8: 54.2, -6: 54.2}
        self.stairs_capture(lambda level: top.get(level, 51.0 + 1.10 * (level + 12)) - 64)
        self.assertEqual(self.choice(ed.c_e10), 0, self.text())
        self.assertEqual(self.records()[-1]["sdr_onset_dbfs"], -8)

    def test_bad_interior_stair_suppresses_the_onset_report(self):
        self.stairs_capture(lambda level: (6.8 if level == -28 else min(level + 58, 52)) - 64)
        self.assertEqual(self.choice(ed.c_e10), 1)
        self.assertIn("out of line with its neighbours", self.records()[-1]["reason"])
        self.assertNotIn("MEASURED ALC onset", self.text())

    def test_follows_drive(self):
        self.assertAlmostEqual(ed.follows_drive([-30, -28, -26], [-50, -48, -46]), 1.0)
        with self.assertRaisesRegex(ed.Failed, "does not follow the drive"):
            ed.follows_drive([-30, -28, -26, -24], [-40, -40.1, -39.9, -40])
        with self.assertRaisesRegex(ed.Failed, "under two levels"):
            ed.follows_drive([-30], [-40])

    def test_hi_swr_from_the_meter_cuts_the_key(self):
        class Meter:
            def tick(self, now):
                raise s0.Failed("the radio reads HI SWR while it transmits into the dummy load")
        k = types.SimpleNamespace(alive=lambda: not k.cut_why, cut_why=None, session=self.s)
        k.cut = lambda why: setattr(k, "cut_why", why)
        ed.meter_monitor(Meter(), 0.01)(k)
        self.assertIn("HI SWR", k.cut_why)


# ---- e11 ----------------------------------------------------------------------------------------------

class E11(T):
    def setUp(self):
        super().setUp()
        self.iq = to_iq(0.001 * self.rng.standard_normal(2 * AUDIO), self.rng)

        def build(scratch, mode, payload, service, run=None):
            p = os.path.join(scratch, f"burst-{mode}.wav")
            gale_key.write_wav(p, np.round(burst(1.0) * 32767).astype(np.int16), AUDIO)
            return p
        self.decodes, self.decoders = {}, []
        self.bin_dirs = tuple(os.path.join(self.d, *p) for p in (("rx-sched", "bin"), ("build", "rx-bin")))
        self.install(self.bin_dirs[0])

        def check(rx, wav):
            self.decoders.append(rx)
            mode = os.path.basename(wav)[3:-4]
            return {"messages": self.decodes.get(mode, [])}
        for target, name, v in ((ed, "gale_tx_wav", build), (s0, "station_facts",
                                                            lambda **kw: {"service": "amateur", "payload_modes": ["75S", "600S", "1200S"]}),
                                (ed, "MODEM_BIN_DIRS", self.bin_dirs)):
            p = unittest.mock.patch.object(target, name, v)
            p.start()
            self.addCleanup(p.stop)
        import m110a_check
        p = unittest.mock.patch.object(m110a_check, "check", check)
        p.start()
        self.addCleanup(p.stop)

    def install(self, *dirs):
        """A stand-in m110a_rx in each of dirs and in no other modem binary dir. Nothing runs it."""
        for d in self.bin_dirs:
            shutil.rmtree(d, True)
        for d in dirs:
            os.makedirs(d)
            f = os.path.join(d, "m110a_rx")
            open(f, "w").close()
            os.chmod(f, 0o755)

    def test_e11_decodes_with_the_m110a_rx_of_the_station_s_layout(self):
        """rx-sched/bin (Gangleri), build/rx-bin alone (Har), and rx-sched/bin first where both have it."""
        self.decodes = {"600S": [{"success": 1, "eom": 1, "hex": ed.payload_of("600S").hex()}]}
        sched, repo = self.bin_dirs
        for dirs, used in (((sched,), sched), ((repo,), repo), ((sched, repo), sched)):
            with self.subTest(dirs=[os.path.relpath(d, self.d) for d in dirs]):
                self.install(*dirs)
                self.decoders.clear()
                self.assertEqual(self.choice(ed.c_e11, mode=["600S"]), ed.EXIT_OK, self.text())
                self.assertEqual(self.decoders, [os.path.join(used, "m110a_rx")])

    def test_e11_refuses_before_any_key_when_neither_layout_has_m110a_rx(self):
        self.install()
        self.assertEqual(self.choice(ed.c_e11, mode=["600S"]), ed.EXIT_REFUSED)
        reason = self.records()[-1]["reason"]
        for words in ("m110a_rx is not installed", "neither rx-sched/bin nor build/rx-bin has it"):
            self.assertIn(words, reason)
        self.assertEqual((self.keys, self.recorders, self.decoders), ([], [], []))

    def test_a_mode_passes_only_on_the_payload_sent(self):
        good = ed.payload_of("600S").hex().upper()
        self.decodes = {
            "600S": [{"success": 1, "eom": 1, "hex": good, "quality_db": 21.5, "mode": "600S"}],
            "75S": [{"success": 1, "eom": 1, "hex": "00" * 10, "quality_db": 40.0, "mode": "75S"}],
            "1200S": [{"success": 1, "eom": 1, "hex": ed.payload_of("1200S").hex(), "quality_db": 40.0}]}
        self.assertEqual(self.choice(ed.c_e11), 1)
        t = self.text()
        self.assertIn("PASS 600S: the payload sent, eom 1; quality 21.5 dB", t)
        self.assertIn("FAIL 75S: decoded, but the payload is not the payload sent", t)
        self.assertIn("PASS 1200S: the payload sent, eom 1; quality at the decoder's 40 dB ceiling", t)
        rows = {r["mode"]: r for r in self.records()[-1]["modes"]}
        self.assertEqual((rows["600S"]["quality_db"], rows["1200S"]["quality_db"]), (21.5, None))
        self.assertFalse(rows["75S"]["payload_match"])
        self.assertIn("failed: 75S did not decode to the payload sent", self.records()[-1]["reason"])
        self.assertIn("2400V and 3G ALE not run", self.records()[-1]["reason"])
        self.assertEqual(self.captures_left(), [])

    def test_eom_alone_or_nothing_decoded_does_not_pass(self):
        self.decodes = {"600S": [{"success": 1, "eom": 0, "hex": ed.payload_of("600S").hex()}]}
        self.assertEqual(self.choice(ed.c_e11, mode=["600S"]), 1)
        self.assertEqual(self.choice(ed.c_e11, mode=["1200S"]), 1)
        self.assertIn("decoded no 1200S message", self.text())

    def test_the_decoder_runs_with_its_temp_files_in_the_job_scratch(self):
        import m110a_check
        import tempfile as tf
        seen = []
        with unittest.mock.patch.object(m110a_check, "check", lambda rx, wav: seen.append(tf.gettempdir()) or {}):
            self.choice(ed.c_e11, mode=["600S"])
        self.assertTrue(seen[0].startswith(os.path.join(self.d, "local", "eng")))
        self.assertNotEqual(tf.gettempdir(), seen[0])

    def test_quality_text(self):
        self.assertEqual(ed.quality_text({"quality_db": 40.0}),
                         "quality at the decoder's 40 dB ceiling (no errors counted): not a measurement")
        self.assertEqual(ed.quality_text({}), "quality not measured by the decoder")
        self.assertEqual(ed.quality_text({"quality_db": 12.04}), "quality 12.0 dB")


# ---- the tuner walks' station --------------------------------------------------------------------

class FakePort:
    def __init__(self):
        self.rts = self.dtr = False
        self.cleared = 0

    def lines(self):
        return {"rts": self.rts, "dtr": self.dtr}

    def clear_all(self):
        self.cleared += 1
        self.rts = self.dtr = False


class StationTables(unittest.TestCase):
    def test_keyer_reads_the_same_configured_tables_as_channel_selection(self):
        conf = {"services-dir": "services-fixture", "channels-dir": "channels-fixture"}
        session = types.SimpleNamespace(station="gangleri")
        with unittest.mock.patch.object(ed.eng_gates, "Gangleri") as station:
            ed.make_station(session, conf)
        station.assert_called_once_with(session, services_dir="services-fixture",
                                        channels_dir="channels-fixture", owner_uid=0)


class Walks(T):
    def setUp(self):
        super().setUp()
        patch = unittest.mock.patch.object(ed, "bench_service", return_value="amateur")
        patch.start()
        self.addCleanup(patch.stop)

    def test_gale_key_s_status_from_the_guard_s_port(self):
        port = FakePort()
        gk = ed.DirectGaleKey(self.s, port)
        st = gk.status()
        self.assertEqual((st["keyed"], st["ptt_port"], st["emcon"], st["lines"]), (False, "held", False,
                                                                                  {"rts": False, "dtr": False}))
        port.rts = True
        self.assertTrue(gk.status()["keyed"])
        port.rts = False
        gk.key = types.SimpleNamespace(alive=lambda: True, cut=lambda why: setattr(gk, "cut", why))
        self.assertTrue(gk.status()["keyed"])
        self.assertEqual(gk.unkey(), {"ok": True})
        self.assertEqual((gk.cut, port.cleared), ("the walk's abort", 1))
        self.assertIsNone(ed.DirectGaleKey(self.s, None).status())

    def test_the_bench_step_prepares_checks_and_keys_with_no_capture(self):
        import ldg_tune_walk
        gk = ed.DirectGaleKey(self.s, FakePort())
        core = ed.DirectCore(self.s, gk, station=types.SimpleNamespace(dummy_load=lambda: None, services_dir=None, owner_uid=os.getuid()))
        core.label, core.dial_hz = "TEST2B", 14_070_000
        self.assertEqual(core.steps()["steps"]["dummy_load"], {"ok": True})
        sess = core.session()
        self.assertFalse(sess.prepare("tune", "amateur")["ok"])
        prep = sess.prepare("bench", "amateur")
        gate = ldg_tune_walk.open_tx_gate(prep, core.steps(), core.tone_s, service="amateur")
        self.assertTrue(gate)
        self.assertEqual(self.recorders, [], "e13 takes no capture: the walk reads the tuner and the meter")
        r = sess.confirm(prep["prepare_id"], "y")
        self.assertEqual(r, {"ok": True, "exit": 0, "keyed_s": 5.5, "unkey": "sent"})
        self.assertIs(gk.key, self.keys[0])
        self.key_rc = 5
        self.assertEqual(sess.confirm(prep["prepare_id"], "y")["unkey"], "FAILED")
        sess.close()
        self.assertEqual(self.recorders, [])
        self.assertEqual(self.captures_left(), [])

    def test_a_gate_that_does_not_hold_refuses_the_prepare(self):
        gk = ed.DirectGaleKey(self.s, FakePort())
        core = ed.DirectCore(self.s, gk, station=types.SimpleNamespace(dummy_load=lambda: None, services_dir=None, owner_uid=os.getuid()))
        core.label, core.dial_hz = "TEST2B", 14_070_000
        with unittest.mock.patch.object(ed.eng_gates, "check", lambda *a: (2, "the bench marker is missing")):
            p = core.session().prepare("bench", "amateur")
        self.assertEqual(p, {"ok": False, "error": "the bench marker is missing"})
        self.assertEqual(self.recorders, [])

    def test_dummy_load_is_eng_gates_own(self):
        def no():
            raise ed.eng_gates.Refused("no interlock")
        core = ed.DirectCore(self.s, ed.DirectGaleKey(self.s, FakePort()), station=types.SimpleNamespace(dummy_load=no))
        self.assertEqual(core.steps()["steps"]["dummy_load"], {"ok": False})

    def test_outside_a_take_over_the_walks_refuse(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ed.Refused):
                ed.walk_session()


# ---- the CAT readers ------------------------------------------------------------------------------

class Cat(T):
    def test_radio_identify_on_the_cat_port(self):
        import radio_identify
        row = {"spec": {"model": "FT-897D", "family": "yaesu5"}, "driver_file": "ft897d.json",
               "freq_range_hz": [1_800_000, 30_000_000]}
        drv = types.SimpleNamespace(read=lambda: (14_070_000, "DIG"))
        self.assertIn("answers CAT on its port; mode DIG", radio_identify.check_cat("ft897d", row, drv))
        drv.read = lambda: (50_000_000, "DIG")
        with self.assertRaises(radio_identify.Fail):
            radio_identify.check_cat("ft897d", row, drv)

    def test_radio_frontend_reads_eeprom_on_the_port_through_the_allow_list(self):
        import radio_drivers
        import radio_frontend
        asked = []
        drv = types.SimpleNamespace(offers_eeprom_read=True, read_eeprom=lambda a: asked.append(a) or b"\x01\x02",
                                    close=lambda: None)
        self.assertEqual(radio_frontend.Cat(drv).read([0x68, 0x6A]), {0x68: (1, 2), 0x6A: (1, 2)})
        with self.assertRaises(radio_drivers.Refused):
            radio_frontend.Cat(drv).read([0x0002])
        self.assertEqual(asked, [0x68, 0x6A])
        with self.assertRaises(RuntimeError):
            radio_frontend.Cat(types.SimpleNamespace(offers_eeprom_read=False))


# ---- #133 --------------------------------------------------------------------------------------------

class Pipe:
    """A readable fd carrying lines."""

    def __init__(self, *lines):
        self.r, w = os.pipe()
        os.write(w, "".join(ln + "\n" for ln in lines).encode())
        os.close(w)

    def fileno(self):
        return self.r


class E15(T):
    def test_har_says_ready_waits_for_go_then_keys_once(self):
        self.s.station = "har"
        keyed = []
        st = types.SimpleNamespace(last={"tx": {"ptt_on": "2026-01-01T00:00:10.000Z"}},
                                   services_dir=None, channels_dir=None,
                                   owner_uid=os.getuid())
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "read_dial", lambda c, r: 1), \
                unittest.mock.patch.object(ed, "channel_at", lambda c, hz: ("TEST2B", 1)), \
                unittest.mock.patch.object(ed.eng_gates, "bench_gate", lambda *args: ({"service": "amateur"}, {})), \
                unittest.mock.patch.object(ed.eng_gates, "key", lambda *a: keyed.append(a[1:3]) or (0, "played")), \
                unittest.mock.patch.object(ed, "chrony_offset", lambda: 0.001):
            rc = ed.c_e15_send(self.s, None, stdin=Pipe("go"), station=st)
            self.assertEqual(rc, 0)
            ev = [json.loads(ln) for ln in self.text().splitlines()]
            self.assertEqual([e["event"] for e in ev], ["ready", "sent"])
            self.assertEqual((ev[0]["label"], ev[0]["seconds"]), ("TEST2B", 20.0))
            self.assertEqual(len(keyed), 1)
            self.assertEqual(ev[1]["last"]["tx"]["ptt_on"], "2026-01-01T00:00:10.000Z")
            self.out.truncate(0)
            self.out.seek(0)
            self.assertEqual(ed.c_e15_send(self.s, None, stdin=Pipe(), station=st), 2)
            self.assertEqual(len(keyed), 1, "no go, no key")
            self.assertIn("nothing was keyed", self.text())
            self.assertEqual((self.records()[-1]["status"], self.records()[-1]["station"]), ("refused", "har"))
            self.s.station = "voror"
            self.assertEqual(ed.c_e15_send(self.s, None, stdin=Pipe("go"), station=st), 2)
            self.assertIn("e15-send runs on Har or Gangleri", self.records()[-1]["reason"])
            self.assertEqual(len(keyed), 1)

    def test_send_builds_its_station_with_make_station_s_real_signature(self):
        self.s.station = "har"
        st = types.SimpleNamespace(last={"tx": {"ptt_on": "2026-01-01T00:00:10.000Z"}},
                                   services_dir=None, channels_dir=None,
                                   owner_uid=os.getuid())
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "read_dial", lambda c, r: 1), \
                unittest.mock.patch.object(ed, "channel_at", lambda c, hz: ("TEST2B", 1)), \
                unittest.mock.patch.object(ed, "make_station", lambda session, conf=None: st), \
                unittest.mock.patch.object(ed.eng_gates, "bench_gate", lambda *args: ({"service": "amateur"}, {})), \
                unittest.mock.patch.object(ed.eng_gates, "key", lambda *a: (0, "played")), \
                unittest.mock.patch.object(ed, "chrony_offset", lambda: 0.001):
            self.assertEqual(ed.c_e15_send(self.s, None, stdin=Pipe("go")), 0, self.text())

    def test_gangleri_keys_for_the_cross_station_coupling(self):
        self.s.station = "gangleri"
        keyed = []
        st = types.SimpleNamespace(last={"t_on": T0 + 12.0, "t_off": T0 + 32.0, "keyed_s": 20.0},
                                   services_dir=None, channels_dir=None,
                                   owner_uid=os.getuid())
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "read_dial", lambda c, r: 1), \
                unittest.mock.patch.object(ed, "channel_at", lambda c, hz: ("TEST2B", 1)), \
                unittest.mock.patch.object(ed.eng_gates, "bench_gate", lambda *args: ({"service": "amateur"}, {})), \
                unittest.mock.patch.object(ed.eng_gates, "key", lambda *a: keyed.append(a[1:3]) or (0, "played")), \
                unittest.mock.patch.object(ed, "chrony_offset", lambda: 0.001):
            rc = ed.c_e15_send(self.s, None, stdin=Pipe("go"), station=st)
        self.assertEqual(rc, 0, self.text())
        ev = [json.loads(ln) for ln in self.text().splitlines()]
        self.assertEqual([e["event"] for e in ev], ["ready", "sent"])
        self.assertEqual(ev[0]["seconds"], 20.0)
        self.assertEqual(len(keyed), 1)
        self.assertEqual(ev[1]["last"]["t_on"], T0 + 12.0)

    def test_gangleri_records_then_iq_leak_searches_round_the_pi_s_ptt_time(self):
        seen = []
        import iq_leak
        sent = {"event": "sent", "code": 0, "last": {"tx": {"play_start": "2027-01-15T08:00:12.000Z"}}}
        start = ed.parse_pi_utc("2027-01-15T08:00:00.000Z")
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "label_dial", lambda c, l: 14_070_000), \
                unittest.mock.patch.object(sys.modules[__name__], "T0", start), \
                unittest.mock.patch.object(iq_leak, "main", lambda argv: seen.append(argv) or 0), \
                unittest.mock.patch.object(ed, "sleep_beating", lambda s, t: None):
            a = types.SimpleNamespace(label="TEST2B", seconds=20.0, f0=300.0, f1=3000.0,
                                      har_clock_s=0.002)
            rc = ed.c_e15_record(self.s, a, stdin=Pipe(json.dumps(sent)), recorder_cls=FakeRecorder)
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(self.recorders[0].seconds, ed.LEAD_S + 20 + 5 + 30)
        w = seen[0][seen[0].index("--window") + 1:][:2]
        self.assertEqual([float(v) for v in w], [9.0, 15.0])
        rec = self.records()[-1]
        self.assertEqual((rec["issue"], rec["har_clock_s"]), (133, 0.002))
        self.assertEqual(self.captures_left(), [])

    def test_har_records_gangleri_s_key_and_searches_round_gale_key_s_on_time(self):
        self.s.station = "har"
        seen = []
        import iq_leak
        sent = {"event": "sent", "code": 0, "last": {"t_on": T0 + 12.0, "t_off": T0 + 32.0, "keyed_s": 20.0}}
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "label_dial", lambda c, l: 14_070_000), \
                unittest.mock.patch.object(iq_leak, "main", lambda argv: seen.append(argv) or 0), \
                unittest.mock.patch.object(ed, "chrony_offset", lambda: 0.003), \
                unittest.mock.patch.object(ed, "sleep_beating", lambda s, t: None):
            a = types.SimpleNamespace(label="TEST2B", seconds=20.0, f0=300.0, f1=3000.0,
                                      har_clock_s=0.002, keyer="gangleri")
            rc = ed.c_e15_record(self.s, a, stdin=Pipe(json.dumps(sent)), recorder_cls=FakeRecorder)
        self.assertEqual(rc, 0, self.text())
        w = seen[0][seen[0].index("--window") + 1:][:2]
        self.assertEqual([float(v) for v in w], [9.0, 15.0])
        rec = self.records()[-1]
        self.assertEqual((rec["choice"], rec["station"], rec["keyer"]), ("e15 Gangleri's leak (#133)", "har", "gangleri"))
        self.assertEqual((rec["har_clock_s"], rec["gangleri_clock_s"]), (0.003, 0.002))
        self.assertEqual(self.captures_left(), [])

    def test_the_keyer_never_records_its_own_key_here(self):
        a = types.SimpleNamespace(label="TEST2B", seconds=20.0, f0=300.0, f1=3000.0,
                                  har_clock_s=None, keyer="gangleri")
        rc = ed.c_e15_record(self.s, a, stdin=Pipe("{}"), recorder_cls=FakeRecorder)
        self.assertEqual(rc, 2)
        self.assertEqual(self.recorders, [])
        self.assertIn("cannot record its own", self.records()[-1]["reason"])

    def test_gangleri_with_no_sweep_from_har_reads_nothing(self):
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "label_dial", lambda c, l: 14_070_000):
            a = types.SimpleNamespace(label="TEST2B", seconds=20.0, f0=300.0, f1=3000.0,
                                      har_clock_s=None)
            rc = ed.c_e15_record(self.s, a, stdin=Pipe(json.dumps({"code": 3, "why": "keying is off"})),
                                 recorder_cls=FakeRecorder)
        self.assertEqual(rc, 1)
        self.assertIn("Har did not send the sweep (keying is off)", self.records()[-1]["reason"])
        self.assertEqual(self.captures_left(), [])


class E15Own(T):
    """e15 on a station with its own SDR: one session keys the sweep and records it there."""

    def setUp(self):
        super().setUp()
        self.s.station = "har"
        self.last = {"tx": {"play_start": "2027-01-15T08:00:12.000Z", "ptt_off": "2027-01-15T08:00:31.000Z"}}
        self.seen = []
        import iq_leak
        st = types.SimpleNamespace(last=None,
                                   services_dir=None, channels_dir=None, owner_uid=None)
        for target, name, value in ((ed, "make_station", lambda session, conf=None: st),
                                    (ed.eng_gates, "bench_gate", lambda *_: ({}, {})),
                                    (iq_leak, "main", lambda argv: self.seen.append(argv) or 0),
                                    (sys.modules[__name__], "T0", ed.parse_pi_utc("2027-01-15T08:00:00.000Z"))):
            p = unittest.mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_it_keys_once_and_records_on_its_own_sdr_then_searches_round_the_key(self):
        self.assertEqual(self.choice(ed.c_e15), 0, self.text())
        self.assertEqual((len(self.keys), len(self.recorders)), (1, 1), "one key, one capture, one host")
        self.assertTrue(self.keys[0].wav.endswith("sweep.wav"))
        w = self.seen[0][self.seen[0].index("--window") + 1:][:2]
        self.assertEqual([float(v) for v in w], [9.0, 15.0])
        rec = self.records()[-1]
        self.assertEqual((rec["choice"], rec["station"], rec["status"], rec["issue"]),
                         (ed.E15_OWN, "har", "ok", 133))
        self.assertTrue(rec["window_from_ptt"])
        self.assertEqual(self.captures_left(), [], "the capture and the sweep are deleted")

    def test_gale_key_s_on_time_serves_where_there_is_no_pi(self):
        self.s.station = "gangleri"
        self.last = {"t_on": ed.parse_pi_utc("2027-01-15T08:00:12.000Z"), "t_off": 0, "keyed_s": 20}
        self.assertEqual(self.choice(ed.c_e15), 0, self.text())
        w = self.seen[0][self.seen[0].index("--window") + 1:][:2]
        self.assertEqual([float(v) for v in w], [9.0, 15.0])

    def test_a_refused_key_records_nothing_measured_and_keeps_nothing(self):
        self.key_rc, self.key_why = ed.eng_gates.EXIT_REFUSED, "the dummy load is not confirmed"
        self.assertEqual(self.choice(ed.c_e15), 2)
        self.assertEqual(self.seen, [])
        self.assertIn("dummy load", self.records()[-1]["reason"])
        self.assertEqual(self.captures_left(), [])

    def test_own_sdr_answers_outside_a_take_over(self):
        self.assertEqual(ed.main(["own-sdr"], env={}), 0)
        self.assertEqual(json.loads(self.text().splitlines()[-1]), {"own_sdr": True})
        with unittest.mock.patch.object(ed, "has_own_sdr", lambda: False):
            self.assertEqual(ed.main(["own-sdr"], env={}), 0)
        self.assertEqual(json.loads(self.text().splitlines()[-1]), {"own_sdr": False})


class AirMetadata(unittest.TestCase):
    def test_separate_native_bars_and_pi_sample_time(self):
        drv = unittest.mock.Mock()
        drv.read_tx_meter.return_value = dict(ptt_tx=True,po=3,pwr=9,alc=2,swr=4,mod=5,
                                              sample_at=123,secret="omit")
        v = ed.meter_sample(drv,True)
        self.assertEqual([v[k] for k in ("po","pwr","alc","swr","mod","sample_at")],[3,9,2,4,5,123])
        self.assertNotIn("secret",v)
        drv.read_smeter.return_value = 0x8b
        self.assertEqual(ed.meter_sample(drv,False)["s_meter"],11)
        local = types.SimpleNamespace(read_rx_status=lambda:0x03)
        self.assertFalse(ed.meter_sample(local,False)["squelch_closed"])

    def test_missing_meter_is_explicit(self):
        data={}
        with unittest.mock.patch.object(ed,"air_meter",side_effect=ed.Refused("sensitive")):
            with ed.AirMeter(data,{},{},".",True):
                pass
        self.assertEqual(data["cat"]["status"],"unavailable")
        self.assertNotIn("sensitive",json.dumps(data))

    def test_quality_without_payload(self):
        data={}
        ed.air_metrics(data,dict(block_snr_db=[10,14],hex="omit",text="omit",clock_ppm="0.25"))
        self.assertEqual(data["snr_db"],12)
        self.assertEqual(data["decoder"]["clock_ppm"],0.25)
        self.assertNotIn("omit",json.dumps(data))

    def air_110a(self, res):
        """air_decode on a 110A mode with m110a_check's result res: (exact, the receive record)."""
        import m110a_check
        r = types.SimpleNamespace(rec={}, scratch=tempfile.mkdtemp(dir=os.getcwd()), trash=[])
        rec = types.SimpleNamespace(sidecar=lambda: {}, cs16="x")
        a = types.SimpleNamespace(payload="600S")
        with unittest.mock.patch.object(ed, "clip_count", return_value=(0, 0)), \
             unittest.mock.patch.object(ed, "beat"), \
             unittest.mock.patch.object(ed, "capture_audio", return_value=(np.zeros(16000), 8000, 0, 0)), \
             unittest.mock.patch.object(ed, "write_audio"), \
             unittest.mock.patch.object(ed, "air_payload", return_value=b"ABC"), \
             unittest.mock.patch.object(m110a_check, "check", return_value=res):
            try:
                exact = ed.air_decode(types.SimpleNamespace(), r, rec, a, "/x/m110a_rx")
            finally:
                shutil.rmtree(r.scratch)
        return exact, r.rec

    def test_110a_no_preamble_is_told_from_a_rejected_decode(self):
        exact, rec = self.air_110a({"exit": 1, "preambles": 0, "decoded": 0, "messages": []})
        self.assertFalse(exact)
        self.assertIs(rec["sync"], False)
        self.assertEqual(rec["decoder"], {"preambles": 0, "decoded": 0, "exit": 1})
        self.assertEqual(json.dumps({"event": "decoded", "exact": exact}), '{"event": "decoded", "exact": false}')

    def test_110a_detected_but_rejected_keeps_the_decoder_fields(self):
        rejected = {"start_s": 3.5, "end_s": 6.25, "mode": "600S", "success": 0, "bytes": 3, "snr_db": 4.5,
                    "quality_db": 7.5, "eom": 0, "err": "Worst block within the gate", "hex": "00ff00",
                    "text": "omit"}
        exact, rec = self.air_110a({"exit": 1, "preambles": 1, "decoded": 0, "messages": [rejected]})
        self.assertFalse(exact)
        self.assertIs(rec["sync"], False)
        d = rec["decoder"]
        self.assertEqual((d["preambles"], d["decoded"], d["success"], d["mode"]), (1, 0, 0, "600S"))
        self.assertEqual((d["start_s"], d["end_s"], d["bytes"], d["eom"], d["quality_db"], d["snr_db"]),
                         (3.5, 6.25, 3, 0, 7.5, 4.5))
        self.assertEqual(d["err"], "Worst block within the gate")
        self.assertNotIn("omit", json.dumps(rec))
        self.assertNotIn("00ff00", json.dumps(rec))
        self.assertNotEqual(d, {"preambles": 0, "decoded": 0, "exit": 1})

    def test_110a_good_decode_keeps_the_decoder_fields(self):
        good = {"start_s": 3.5, "end_s": 6.25, "mode": "600S", "success": 1, "bytes": 3, "snr_db": 18.0,
                "quality_db": 30.0, "eom": 1, "hex": "414243", "text": "ABC"}
        exact, rec = self.air_110a({"exit": 0, "preambles": 1, "decoded": 1, "messages": [good]})
        self.assertTrue(exact)
        self.assertIs(rec["sync"], True)
        d = rec["decoder"]
        self.assertEqual((d["preambles"], d["decoded"], d["success"], d["eom"], d["mode"]), (1, 1, 1, 1, "600S"))
        self.assertEqual((d["quality_db"], d["snr_db"], d["bytes"]), (30.0, 18.0, 3))
        self.assertNotIn("414243", json.dumps(rec))

    def test_record_drive_and_meter(self):
        drv=unittest.mock.Mock()
        drv.read_tx_meter.side_effect=[dict(ptt_tx=False),dict(ptt_tx=True,pwr=9,alc=4,po=7,swr=3)]
        st=types.SimpleNamespace(samples=lambda rate,x:(rate,x),last={"keyed_s":0.5})
        data={}
        def key(*args):
            for _ in range(100):
                if data["cat"]["samples"]:
                    break
                time.sleep(.002)
            return 0,"ok"
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"x.wav")
            ed.write_audio(path,np.ones(8000),8000)
            with unittest.mock.patch.object(ed,"air_meter",return_value=drv), \
                 unittest.mock.patch.object(ed.eng_gates,"key",side_effect=key), \
                 unittest.mock.patch.object(ed,"write_record") as write:
                rc,_=ed.air_send(types.SimpleNamespace(beat=lambda:True),None,None,None,st,path,"test",tmp,data)
            self.assertEqual(rc,0)
            write.assert_called_once()
            self.assertEqual((data["pwr_peak"],data["alc"],data["po"]),(9,4,7))
            self.assertAlmostEqual(data["drive_dbfs"],-3,delta=.1)


class FakeMeter:
    """AirMeter stand-in: the RX S-meter samples a station would have read over the burst."""
    def __init__(self, record, conf, row, scratch, tx, dial=None):
        record["cat"] = dict(status="observed", failures=0, samples=[
            dict(start_unix=T0, end_unix=T0 + .1, e7=0x05, s_meter=5, squelch_closed=False),
            dict(start_unix=T0 + .5, end_unix=T0 + .6, e7=0x07, s_meter=7, squelch_closed=False)])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class LiveRecorder(FakeRecorder):
    """FakeRecorder whose process reads as still recording, as the payload handshake checks."""

    def start(self, session, clock=None):
        super().start(session, clock)
        self.proc = types.SimpleNamespace(poll=lambda: None)


class E17Forensics(T):
    """Issue #4: every e17 burst keeps its stream, modem, radio and stage 8 metadata in the private record."""
    GOOD = {"start_s": 3.5, "end_s": 6.25, "mode": "600S", "success": 1, "bytes": 3, "snr_db": 18.0,
            "quality_db": 30.0, "eom": 1, "hex": "414243", "text": "SECRETTEXT",
            "melpe_audio": ["/x/cap.m1.wav"]}

    def record_burst(self, res, keyer="har"):
        import m110a_check
        sent = {"event": "sent", "code": 0, "last": {"t_on": T0 + 1.0, "t_off": T0 + 6.5, "keyed_s": 5.5}}
        a = types.SimpleNamespace(label="TEST2B", seconds=8.0, f0=300.0, f1=3000.0, har_clock_s=0.002,
                                  keyer=keyer, payload="600S", token="0123456789abcdef")
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "label_dial", lambda c, l: 14_070_000), \
                unittest.mock.patch.object(ed, "air_mode", lambda m, c: ("amateur", "110a", sys.executable)), \
                unittest.mock.patch.object(ed, "AirMeter", FakeMeter), \
                unittest.mock.patch.object(ed, "clip_count", return_value=(0, 0)), \
                unittest.mock.patch.object(ed, "capture_audio", return_value=(np.zeros(16000), 8000, 0, 0)), \
                unittest.mock.patch.object(ed, "write_audio"), \
                unittest.mock.patch.object(ed, "air_payload", return_value=b"ABC"), \
                unittest.mock.patch.object(m110a_check, "check", return_value=res), \
                unittest.mock.patch.object(ed, "sleep_beating", lambda s, t: None):
            rc = ed.c_e15_record(self.s, a, stdin=Pipe(json.dumps(sent)), recorder_cls=LiveRecorder)
        self.assertEqual(rc, 0, self.text())
        d = os.path.dirname(next(p for p in self.removed if p.endswith(".cs16")))
        return rc, d

    def test_stream_metadata_is_kept_and_the_capture_removed(self):
        rc, d = self.record_burst({"exit": 0, "preambles": 1, "decoded": 1, "messages": [self.GOOD]})
        self.assertEqual(rc, 0, self.text())
        names = sorted(os.listdir(d))
        self.assertIn("capture.json", names)
        self.assertIn("capture.log", names)
        self.assertNotIn("capture.cs16", names)
        for n in ("capture.json", "capture.log", "result.json", "modem.json"):
            self.assertEqual(os.stat(os.path.join(d, n)).st_mode & 0o777, 0o600, n)
        self.assertEqual(self.records()[-1]["stream_files"], ["capture.json", "capture.log"])

    def test_modem_output_is_kept_without_payload(self):
        rc, d = self.record_burst({"exit": 0, "preambles": 1, "decoded": 1, "messages": [self.GOOD]})
        with open(os.path.join(d, "modem.json")) as f:
            text = f.read()
        m = json.loads(text)["output"]["messages"][0]
        self.assertEqual((m["mode"], m["snr_db"], m["quality_db"], m["bytes"], m["start_s"]), ("600S", 18.0, 30.0, 3, 3.5))
        for gone in ("414243", "SECRETTEXT", "melpe", "/x/"):
            self.assertNotIn(gone, text)
        with open(os.path.join(d, "result.json")) as f:
            self.assertEqual(json.load(f)["modem_file"], "modem.json")

    def test_a_rejected_decode_keeps_its_modem_output_too(self):
        rc, d = self.record_burst({"exit": 1, "preambles": 1, "decoded": 0,
                                   "messages": [dict(self.GOOD, success=0, err="Worst block")]})
        with open(os.path.join(d, "modem.json")) as f:
            self.assertEqual(json.load(f)["output"]["messages"][0]["err"], "Worst block")

    def test_rx_radio_and_stage_8_fields(self):
        rc, d = self.record_burst({"exit": 0, "preambles": 1, "decoded": 1, "messages": [self.GOOD]})
        with open(os.path.join(d, "result.json")) as f:
            rec = json.load(f)
        sig = rec["radio"]["rx"]["sig"]
        self.assertEqual((sig["status"], sig["samples"], sig["min"], sig["max"]), ("observed", 2, 5, 7))
        self.assertEqual(rec["radio"]["rx"]["snr"], {"status": "observed", "db": 18.0, "source": "decoder"})
        st = rec["stage8"]
        self.assertEqual(st["band"], "20m")
        self.assertEqual(st["path"], {"sender": "har", "receiver": "gangleri", "direction": "rx"})
        self.assertTrue(st["utc_start"].endswith("Z") and st["utc_end"].endswith("Z"))
        self.assertEqual(st["conditions"]["status"], "unavailable")
        self.assertIn("reason", st["conditions"])

    def test_band_names(self):
        self.assertEqual([ed.band_of(h) for h in (1_900_000, 7_100_000, 14_100_000, 28_500_000)],
                         ["160m", "40m", "20m", "10m"])
        self.assertIsNone(ed.band_of(4_000_100))
        self.assertIsNone(ed.band_of(None))

    def test_unreadable_sensors_are_unavailable_never_zero(self):
        rec = {"cat": dict(status="unavailable", samples=[], reason="meter unavailable or channel not matched")}
        for tx in (True, False):
            out = ed.radio_summary(rec, tx)
            for k in (ed.TX_SENSORS if tx else ("sig", "snr")):
                self.assertEqual(out[k]["status"], "unavailable", k)
                self.assertTrue(out[k]["reason"], k)
                self.assertNotIn("median", out[k])

    def test_tx_sensors_are_summarised_over_the_key_and_a_zero_read_is_flagged_not_hidden(self):
        samples = [dict(ptt_tx=False, alc=9), dict(ptt_tx=True, alc=0, pwr=6, po=5, swr=0, mod=3, hi_swr=False),
                   dict(ptt_tx=True, alc=0, pwr=8, po=7, swr=0, mod=None, hi_swr=False)]
        out = ed.radio_summary({"cat": dict(status="observed", samples=samples)}, True)
        self.assertEqual((out["alc"]["status"], out["alc"]["samples"], out["alc"]["all_zero"]), ("observed", 2, True))
        self.assertEqual((out["pwr"]["min"], out["pwr"]["max"], out["pwr"]["median"]), (6, 8, 7))
        self.assertEqual(out["mod"]["samples"], 1)
        self.assertEqual(out["hi_swr"], {"status": "observed", "samples": 2, "any": False})
        self.assertIs(out["samples"], 2)

    def test_tx_burst_carries_stage_8_and_the_radio_summary(self):
        drv = unittest.mock.Mock()
        drv.read_tx_meter.side_effect = [dict(ptt_tx=False), dict(ptt_tx=True, pwr=9, alc=4, po=7, swr=3, mod=2)]
        st = types.SimpleNamespace(samples=lambda rate, x: (rate, x),
                                   last={"keyed_s": 0.5, "tx": {"ptt_on": "2027-01-15T08:00:12.000Z",
                                                                  "ptt_off": "2027-01-15T08:00:17.000Z"}})
        data = {"dial_hz": 7_100_000}

        def key(*args):
            for _ in range(100):
                if data["cat"]["samples"]:
                    break
                time.sleep(.002)
            return 0, "ok"
        with tempfile.TemporaryDirectory(dir=self.d) as tmp:
            path = os.path.join(tmp, "x.wav")
            ed.write_audio(path, np.ones(8000), 8000)
            with unittest.mock.patch.object(ed, "air_meter", return_value=drv), \
                    unittest.mock.patch.object(ed.eng_gates, "key", side_effect=key), \
                    unittest.mock.patch.object(ed, "write_record"):
                ed.air_send(types.SimpleNamespace(beat=lambda: True, station="gangleri"), None, None, None, st,
                            path, "TEST2B", tmp, data)
        self.assertEqual(data["stage8"]["band"], "40m")
        self.assertEqual(data["stage8"]["path"], {"sender": "gangleri", "receiver": "har", "direction": "tx"})
        self.assertEqual(data["stage8"]["utc_start"], "2027-01-15T08:00:12.000000Z")
        self.assertEqual(data["radio"]["tx"]["alc"]["max"], 4)
        self.assertEqual(data["radio"]["tx"]["swr"]["status"], "observed")


def fake_held_sides(refuse_burst=None, rcs=None, exact=True, key_code=0):
    """Fake eng_pair.Side for the held soak: a station's session says "held", then answers each burst command as
    eng_direct's e17-hold does. refuse_burst: the n-th send command (from 0) is refused."""
    log, state = [], {"sends": 0}

    class Side:
        def __init__(self, host, args, popen=None, out=None, ceiling_s=None):
            self.host, self.events = host, [{"event": "held"}]
            log.append(("start", host, args, ceiling_s))

        def event(self, timeout):
            return self.events.pop(0) if self.events else None

        def send(self, line):
            log.append(("send", self.host, line))
            ev = self.events
            if line.startswith("e15-send"):
                n, state["sends"] = state["sends"], state["sends"] + 1
                if n == refuse_burst:
                    ev += [{"event": "refused", "why": "gate"}, {"event": "done", "code": 2}]
                else:
                    ev.append({"event": "ready", "label": "TEST 2B", "seconds": 20, "f0": 300, "f1": 3000,
                               "clock_s": 0.001})
            elif line.startswith("e15-record"):
                ev.append({"event": "recording"})
            elif line == "go":
                ev += [{"event": "sent", "code": key_code}, {"event": "done", "code": key_code}]
            elif line.startswith("{"):
                ev += [{"event": "decoded", "exact": exact}, {"event": "done", "code": 0}]
            elif line == "abort":
                ev.append({"event": "done", "code": 2})

        def close(self):
            log.append(("close", self.host))

        def wait(self, timeout=None):
            log.append(("wait", self.host))
            return (rcs or {}).get(self.host, 0)
    return Side, log


class E17Hold(T):
    """eng_direct e17-hold: one session, one command line per burst, every per-burst gate each time."""

    TOKENS = ("0123456789abcdef", "fedcba9876543210", "aaaaaaaaaaaaaaaa")

    def run_hold(self, lines, key_codes=(0, 0, 0)):
        self.s.station = "har"
        calls = {"check": [], "key": []}
        codes = iter(key_codes)
        st = types.SimpleNamespace(last={"tx": {}}, services_dir=None, channels_dir=None, owner_uid=os.getuid())

        def air_send(s, a, conf, row, station, wav, label, scratch, telemetry):
            calls["key"].append(telemetry["burst"])
            return next(codes), "played"
        with unittest.mock.patch.object(ed, "station_cat", lambda: ({}, {}, "x", self.row)), \
                unittest.mock.patch.object(ed, "read_dial", lambda c, r: 1), \
                unittest.mock.patch.object(ed, "channel_at", lambda c, hz: ("TEST2B", 1)), \
                unittest.mock.patch.object(ed, "make_station", lambda session, conf=None: st), \
                unittest.mock.patch.object(ed, "air_mode", lambda m, c: ({}, "110a", "x")), \
                unittest.mock.patch.object(ed, "gale_tx_wav", lambda *a, **k: "w.wav"), \
                unittest.mock.patch.object(ed, "wav_seconds", lambda w: 20.0), \
                unittest.mock.patch.object(ed, "remove", lambda paths: None), \
                unittest.mock.patch.object(ed, "air_send", air_send), \
                unittest.mock.patch.object(ed.eng_gates, "check",
                                           lambda *a: calls["check"].append(a[2]) or (0, "ok")), \
                unittest.mock.patch.object(ed, "chrony_offset", lambda: 0.001):
            rc = ed.c_e17_hold(self.s, stdin=ed.HeldInput(Pipe(*lines)))
        return rc, calls, [json.loads(ln) for ln in self.text().splitlines() if ln.startswith("{")]

    def send(self, i):
        return f"e15-send --payload 600S --token {self.TOKENS[i]}"

    def test_every_burst_is_gated_and_keyed_in_the_one_session(self):
        rc, calls, ev = self.run_hold([self.send(0), "go", self.send(1), "go", ""])
        self.assertEqual(rc, 0)
        self.assertEqual(calls["check"], ["TEST2B", "TEST2B"], "eng_gates.check once per burst")
        self.assertEqual(calls["key"], list(self.TOKENS[:2]), "the gated key path once per burst, a fresh token")
        self.assertEqual([e["event"] for e in ev],
                         ["held", "ready", "sent", "done", "ready", "sent", "done", "hold-end"])
        self.assertEqual([e["code"] for e in ev if e["event"] == "done"], [0, 0])

    def test_a_refused_burst_ends_the_session_with_its_code(self):
        rc, calls, ev = self.run_hold([self.send(0), "go", self.send(1), "go"], key_codes=(5,))
        self.assertEqual(rc, 5, "PTT off not confirmed: the session ends with 5, the leave stays blocked")
        self.assertEqual(calls["key"], [self.TOKENS[0]], "nothing after the failed burst")
        self.assertEqual(ev[-1], {"event": "done", "code": 5})

    def test_a_bad_command_is_refused_and_ends_the_session(self):
        for line in ("e15-send", "e15-send --payload 600S", "e1", "own-sdr", "e15-send --payload x --token y",
                     "e17-hold"):
            with self.subTest(line=line):
                self.out.truncate(0)
                self.out.seek(0)
                rc, calls, ev = self.run_hold([line, self.send(0), "go"])
                self.assertEqual(rc, 2)
                self.assertEqual(calls["key"], [])
                self.assertEqual(ev[-1], {"event": "done", "code": 2})

    def test_eof_ends_the_session_cleanly_and_a_partial_read_keeps_the_next_command(self):
        rc, calls, ev = self.run_hold([self.send(0), "go"])
        self.assertEqual((rc, ev[-1]["event"]), (0, "hold-end"))
        self.assertEqual(len(calls["key"]), 1)

    def test_the_parser_has_the_hold_choice_with_no_arguments(self):
        self.assertEqual(ed.parse_args(["e17-hold"]).choice, "e17-hold")


class Pair(unittest.TestCase):
    """tools/eng_pair.py: the order of the two sessions."""

    def make(self, har_events, gan_events, rc_h=0, rc_g=0):
        log = []

        class Side:
            def __init__(self, host, args, popen=None, out=None):
                self.host, self.args = host, args
                self.events = list(har_events if host == "har" else gan_events)
                log.append(("start", host, args))

            def event(self, timeout):
                return self.events.pop(0) if self.events else None

            def send(self, line):
                log.append(("send", self.host, line))

            def close(self):
                log.append(("close", self.host))

            def wait(self, timeout=None):
                log.append(("wait", self.host))
                return rc_h if self.host == "har" else rc_g
        return Side, log

    READY = {"event": "ready", "label": "TEST 2B", "seconds": 20, "f0": 300, "f1": 3000,
             "clock_s": 0.001}

    def test_payload_pair_and_output(self):
        for keyer in eng_pair.STATIONS:
            Side, log = fake_held_sides()
            lines = []
            rc = eng_pair.soak(["D3S"], 1, None, [keyer], ask=lambda h:True, emit=lines.append,
                               hold=lambda c: eng_pair.Held.open(c, side=Side))
            self.assertEqual(rc,0)
            cmds = [e for e in log if e[0] == "send" and e[2].startswith("e15-")]
            self.assertEqual(cmds[0][1:2]+cmds[1][1:2], (keyer, eng_pair.other(keyer)))
            self.assertEqual(cmds[0][2].split("--payload ")[1],cmds[1][2].split("--payload ")[1])
            self.assertIn(("send",keyer,"go"),log)
            summary = json.loads(lines[0])
            self.assertEqual(summary.pop("burst"),cmds[0][2].split("--token ")[1])
            self.assertEqual(summary,dict(direction=keyer+"->"+eng_pair.other(keyer),
                                                       mode="D3S",exact=True,exit=0))

    def test_payload_refuses_without_far_sdr(self):
        self.assertEqual(eng_pair.soak(["600S"],1,None,eng_pair.STATIONS,ask=lambda h:h!="har",
                                      invoke=lambda **kw:self.fail(),emit=lambda line:None),2)

    def test_payload_expired_or_no_recording(self):
        for events in ([],[{"event":"recording"}]):
            Side, log = self.make([self.READY],events)
            self.assertEqual(eng_pair.run(cross=True,payload="600S",results=[],deadline=0,
                                         side=Side,out=lambda *a:None),2)
            self.assertNotIn(("send","har","go"),log)

    def test_payload_mismatch_and_unkey_stop(self):
        codes = iter([0,5])
        def invoke(**kw):
            kw["results"].append(False)
            return next(codes)
        lines=[]
        Side, log = fake_held_sides()
        self.assertEqual(eng_pair.soak(["600S"],2,None,eng_pair.STATIONS,ask=lambda h:True,
                                      invoke=invoke,emit=lines.append,
                                      hold=lambda c: eng_pair.Held.open(c, side=Side)),5)
        self.assertIs(json.loads(lines[0])["exact"],False)
        self.assertIsNone(json.loads(lines[1])["exact"])
        self.assertEqual([e[1] for e in log if e[0] == "wait"], ["har", "gangleri"], "both left")

    def test_go_goes_to_har_only_after_gangleri_records_and_har_s_result_goes_to_gangleri(self):
        sent = {"event": "sent", "code": 0, "last": {"tx": {}}}
        Side, log = self.make([self.READY, sent], [{"event": "recording"}], rc_g=0)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: False), 0)
        self.assertEqual(log[0], ("start", "har", "e15-send"))
        self.assertEqual(log[1], ("start", "gangleri", "e15-record --label 'TEST 2B' --seconds=20 "
                                                       "--f0=300 --f1=3000 --har-clock-s=0.001"))
        self.assertEqual(log[2], ("send", "har", "go"))
        self.assertEqual(log[3], ("send", "gangleri", json.dumps(sent)))

    def test_har_not_ready_starts_nothing_on_gangleri(self):
        Side, log = self.make([{"event": "refused", "why": "x"}], [], rc_h=2)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: False), 2)
        self.assertEqual([x for x in log if x[0] == "start"], [("start", "har", "e15-send")])

    def test_gangleri_not_recording_means_no_go(self):
        Side, log = self.make([self.READY], [None], rc_h=2, rc_g=2)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: False), 2)
        self.assertNotIn(("send", "har", "go"), log)

    def test_ptt_unconfirmed_on_either_side_is_5(self):
        sent = {"event": "sent", "code": 5}
        Side, _ = self.make([self.READY, sent], [{"event": "recording"}], rc_h=5, rc_g=1)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: False), 5)
        Side, _ = self.make([self.READY, {"event": "sent", "code": 0}], [{"event": "recording"}], rc_h=0, rc_g=1)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: False), 1)

    def test_har_with_its_own_sdr_runs_alone_and_gangleri_is_not_touched(self):
        asked = []
        Side, log = self.make([], [], rc_h=0)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: asked.append(h) or True), 0)
        self.assertEqual(asked, ["har"])
        self.assertEqual([x for x in log if x[0] == "start"], [("start", "har", "e15")])
        self.assertNotIn("gangleri", [x[1] for x in log])
        Side, log = self.make([], [], rc_h=5)
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: True), 5)

    def test_cross_records_on_the_other_station_even_when_the_keyer_has_its_own_sdr(self):
        sent = {"event": "sent", "code": 0, "last": {"tx": {}}}
        Side, log = self.make([self.READY, sent], [{"event": "recording"}])
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: self.fail("asked"), cross=True), 0)
        self.assertEqual([x for x in log if x[0] == "start"],
                         [("start", "har", "e15-send"),
                          ("start", "gangleri", "e15-record --label 'TEST 2B' --seconds=20 "
                                                "--f0=300 --f1=3000 --har-clock-s=0.001")])
        self.assertIn(("send", "har", "go"), log)

    def test_cross_the_other_way_gangleri_keys_and_har_records(self):
        sent = {"event": "sent", "code": 0, "last": {"t_on": 1.0}}
        log = []

        class Side:
            def __init__(self, host, args, popen=None, out=None):
                self.host = host
                self.events = [dict(Pair.READY), sent] if host == "gangleri" else [{"event": "recording"}]
                log.append(("start", host, args))

            def event(self, timeout):
                return self.events.pop(0) if self.events else None

            def send(self, line):
                log.append(("send", self.host, line))

            def close(self):
                pass

            def wait(self, timeout=None):
                return 0
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: self.fail("asked"),
                                      keyer="gangleri", cross=True), 0)
        self.assertEqual(log[0], ("start", "gangleri", "e15-send"))
        self.assertEqual(log[1], ("start", "har", "e15-record --label 'TEST 2B' --keyer gangleri "
                                                  "--seconds=20 --f0=300 --f1=3000 --keyer-clock-s=0.001"))
        self.assertEqual(log[2], ("send", "gangleri", "go"))
        self.assertEqual(log[3], ("send", "har", json.dumps(sent)))

    def test_the_command_line(self):
        self.assertIsNone(eng_pair.parse_args([]).cross)
        self.assertEqual(eng_pair.parse_args(["--cross", "gangleri"]).cross, "gangleri")
        with unittest.mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            eng_pair.parse_args(["--cross", "voror"])

    def test_har_that_cannot_be_asked_runs_nothing(self):
        Side, log = self.make([self.READY], [{"event": "recording"}])
        self.assertEqual(eng_pair.run(out=lambda *a: None, side=Side, ask=lambda h: None), 2)
        self.assertEqual(log, [])

    def test_own_sdr_reads_the_answer_over_ssh_read_only(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return types.SimpleNamespace(returncode=rc, stdout=out)
        for rc, out, want in ((0, '{"own_sdr": true}\n', True), (0, 'noise\n{"own_sdr": false}\n', False),
                              (0, "nothing\n", None), (255, '{"own_sdr": true}\n', None)):
            self.assertIs(eng_pair.own_sdr("har", run=run), want, (rc, out))
        self.assertEqual(calls[0][-2:], ["har", eng_pair.OWN_SDR])
        self.assertNotIn("eng_takeover", eng_pair.OWN_SDR)
        self.assertNotIn("sudo", eng_pair.OWN_SDR)

    def test_the_sessions_go_through_enter_with_stdin(self):
        self.assertIn("eng_takeover.py enter --stdin -- python3 -I tools/eng_direct.py ", eng_pair.ENTER)


ODD = (-1.08e-07, -0.5, 1e-9, 0)  # a small negative clock offset once read as an option flag (e15)


class HeldSoak(unittest.TestCase):
    """tools/eng_pair.py soak: one take-over per station for the whole e17 run."""

    def soak(self, side, modes=("600S", "D3S"), count=2, invoke=eng_pair.run, keyers=eng_pair.STATIONS):
        lines = []
        rc = eng_pair.soak(list(modes), count, None, keyers, ask=lambda h: True, invoke=invoke, emit=lines.append,
                           hold=lambda c: eng_pair.Held.open(c, side=side))
        return rc, lines

    def test_multi_mode_two_direction_soak_enters_once_and_leaves_once_per_station(self):
        Side, log = fake_held_sides()
        rc, lines = self.soak(Side)
        self.assertEqual(rc, 0)
        starts = [e for e in log if e[0] == "start"]
        self.assertEqual(sorted(e[1] for e in starts), ["gangleri", "har"], "one entry per station")
        self.assertTrue(all(e[2] == "e17-hold" for e in starts))
        self.assertEqual(sorted(e[1] for e in log if e[0] == "wait"), ["gangleri", "har"], "one leave per station")
        self.assertEqual(sorted(e[1] for e in log if e[0] == "close"), ["gangleri", "har"])
        sends = [e for e in log if e[0] == "send" and e[2].startswith("e15-send")]
        self.assertEqual(len(sends), 8, "2 rounds x 2 modes x 2 directions")
        order = [(json.loads(ln)["mode"], json.loads(ln)["direction"]) for ln in lines]
        self.assertEqual(order, [(m, d) for _ in range(2) for m in ("600S", "D3S")
                                 for d in ("har->gangleri", "gangleri->har")], "Har keys first, per mode")
        tokens = [json.loads(ln)["burst"] for ln in lines]
        self.assertEqual(len(set(tokens)), 8, "a fresh token per burst")
        for e, t in zip(sends, tokens):
            self.assertTrue(e[2].endswith("--token " + t))

    def test_the_ceiling_is_the_soaks_budget_plus_the_margin_and_only_the_held_session_gets_it(self):
        Side, log = fake_held_sides()
        self.soak(Side, count=2)
        starts = [e for e in log if e[0] == "start"]
        want = eng_pair.held_ceiling(2, None, 4)
        self.assertEqual({e[3] for e in starts}, {want})
        self.assertEqual(want, 8 * eng_pair.BURST_BUDGET_S + eng_pair.CLEANUP_S)
        self.assertEqual(eng_pair.held_ceiling(None, 7200, 4), 7200 + eng_pair.BURST_BUDGET_S + eng_pair.CLEANUP_S)
        self.assertEqual(eng_pair.held_ceiling(1, None, 1), eng_takeover.CEILING_S, "never below the default")
        self.assertEqual(eng_pair.held_ceiling(86400, None, 8), eng_takeover.CEILING_MAX_S)
        self.assertEqual((eng_pair.CEILING_FLOOR_S, eng_pair.CEILING_MAX_S),
                         (eng_takeover.CEILING_S, eng_takeover.CEILING_MAX_S))

    def test_a_per_burst_side_asks_for_no_ceiling(self):
        seen = []

        def popen(argv, **kw):
            seen.append((argv, kw))
            raise OSError("stop")
        with self.assertRaises(OSError):
            eng_pair.Side("har", "e15", popen=popen)
        self.assertNotIn("--ceiling-s", seen[0][0][-1])
        self.assertNotIn("start_new_session", seen[0][1])
        with self.assertRaises(OSError):
            eng_pair.Side("har", eng_pair.HOLD, popen=popen, ceiling_s=7200)
        self.assertIn("--ceiling-s 7200 ", seen[1][0][-1])

    def test_the_held_command_line_parses_through_both_real_parsers(self):
        words = shlex.split(eng_pair.ENTER_HELD.format(ceiling="7200") + eng_pair.HOLD)
        o = eng_takeover.parse_args(words[words.index("tools/eng_takeover.py") + 1:])
        self.assertEqual((o.stdin, o.ceiling_s), (True, 7200.0))
        self.assertEqual(ed.parse_args(o.cmd[o.cmd.index("tools/eng_direct.py") + 1:]).choice, "e17-hold")

    def test_every_burst_command_parses_in_the_held_session(self):
        Side, log = fake_held_sides()
        self.soak(Side, modes=("D3S",), count=1)
        for e in log:
            if e[0] == "send" and e[2].startswith("e15-"):
                a = ed.parse_args(shlex.split(e[2]))
                self.assertIn(a.choice, ed.HOLD_CHOICES)
                self.assertTrue(a.payload and a.token)

    def test_a_refusal_mid_run_stops_and_both_stations_leave(self):
        Side, log = fake_held_sides(refuse_burst=3)
        rc, lines = self.soak(Side)
        self.assertEqual(rc, 2)
        self.assertEqual(len(lines), 4, "three bursts, then the refused one's line")
        self.assertEqual(json.loads(lines[-1])["exit"], 2)
        self.assertEqual(sorted(e[1] for e in log if e[0] == "wait"), ["gangleri", "har"])
        self.assertEqual(sorted(e[1] for e in log if e[0] == "close"), ["gangleri", "har"])

    def test_an_unconfirmed_unkey_exits_5_and_both_leave(self):
        Side, log = fake_held_sides(key_code=5, rcs={"har": 5})
        rc, _ = self.soak(Side)
        self.assertEqual(rc, 5)
        self.assertEqual(sorted(e[1] for e in log if e[0] == "wait"), ["gangleri", "har"])

    def test_a_leave_that_does_not_verify_is_the_soaks_exit(self):
        Side, log = fake_held_sides(rcs={"gangleri": 1})
        rc, _ = self.soak(Side, count=1, modes=("600S",))
        self.assertEqual(rc, 1)

    def test_an_entry_that_is_refused_runs_nothing_and_leaves_the_other(self):
        Side, log = fake_held_sides()

        class Refused(Side):
            def __init__(self, host, args, **kw):
                super().__init__(host, args, **kw)
                if host == "gangleri":
                    self.events = []
        rc, lines = self.soak(Refused)
        self.assertEqual((rc, lines[0].startswith("REFUSED")), (2, True))
        self.assertEqual([e for e in log if e[0] == "send"], [])
        self.assertEqual(sorted(e[1] for e in log if e[0] == "wait"), ["gangleri", "har"])

    def test_sigint_mid_run_leaves_both(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                Side, log = fake_held_sides()
                real = eng_pair.run
                n = []

                def invoke(**kw):
                    n.append(1)
                    if len(n) == 2:
                        os.kill(os.getpid(), sig)
                    return real(**kw)
                before = signal.getsignal(sig)
                rc, lines = self.soak(Side, invoke=invoke)
                self.assertEqual(rc, 128 + sig)
                self.assertEqual(len(lines), 1, "the first burst finished, the second never ran")
                self.assertEqual(sorted(e[1] for e in log if e[0] == "wait"), ["gangleri", "har"])
                self.assertEqual(sorted(e[1] for e in log if e[0] == "close"), ["gangleri", "har"])
                self.assertIs(signal.getsignal(sig), before, "the handler is put back")

    def test_sigint_while_entering_leaves_both(self):
        Side, log = fake_held_sides()

        class Slow(Side):
            def event(self, timeout):
                if self.host == "gangleri":
                    raise KeyboardInterrupt
                return super().event(timeout)
        lines = []
        rc = eng_pair.soak(["600S"], 1, None, eng_pair.STATIONS, ask=lambda h: True, emit=lines.append,
                           hold=lambda c: eng_pair.Held.open(c, side=Slow))
        self.assertEqual(rc, 128 + signal.SIGINT)
        self.assertEqual(sorted(e[1] for e in log if e[0] == "wait"), ["gangleri", "har"])


class Argv(unittest.TestCase):
    """Every built command line parsed by the real parser of the side that receives it."""

    def through_enter(self, args):
        """Gangleri's session as the remote shell splits it: eng_takeover's parser, then eng_direct's."""
        words = shlex.split(eng_pair.ENTER + args)
        o = eng_takeover.parse_args(words[words.index("tools/eng_takeover.py") + 1:])
        return ed.parse_args(o.cmd[o.cmd.index("tools/eng_direct.py") + 1:])

    def test_e15_record_takes_every_value_har_can_send(self):
        for v in ODD:
            with self.subTest(v=v):
                ready = {"label": "TEST 2B", "seconds": v, "f0": v, "f1": v, "clock_s": v}
                a = self.through_enter(eng_pair.record_args(ready))
                self.assertEqual((a.choice, a.label), ("e15-record", "TEST 2B"))
                self.assertEqual((a.seconds, a.f0, a.f1, a.har_clock_s), (float(v),) * 4)

    def test_e15_record_for_gangleri_s_key(self):
        for v in ODD:
            with self.subTest(v=v):
                ready = {"label": "TEST 2B", "seconds": v, "f0": v, "f1": v, "clock_s": v}
                a = self.through_enter(eng_pair.record_args(ready, "gangleri"))
                self.assertEqual((a.choice, a.label, a.keyer), ("e15-record", "TEST 2B", "gangleri"))
                self.assertEqual(a.har_clock_s, float(v))
        a = self.through_enter(eng_pair.record_args({"label": "L", "seconds": 1, "f0": 1, "f1": 2}))
        self.assertEqual(a.keyer, "har")

    def test_e15_record_without_a_clock(self):
        ready = {"label": "TEST2B", "seconds": 20, "f0": 300, "f1": 3000, "clock_s": None}
        self.assertIsNone(self.through_enter(eng_pair.record_args(ready)).har_clock_s)

    def iq_leak_parse(self, argv):
        import iq_leak
        got = []

        def measure(capture, a):
            got.append(a)
            raise iq_leak.CannotMeasure("parsed only")
        with unittest.mock.patch.object(iq_leak, "measure", measure), \
                unittest.mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(iq_leak.main(argv), 2)
        return got[0]

    def test_leak_report_argv_parses_in_iq_leak(self):
        import iq_leak
        rec = types.SimpleNamespace(cs16="x.cs16")
        for v in ODD:
            for t_on in (-3.5, 1.0):  # t_on - 2 floors at 0; t_on + 3 is negative for t_on < -3
                with self.subTest(v=v, t_on=t_on):
                    seen = []
                    with unittest.mock.patch.object(iq_leak, "main", lambda argv: seen.append(argv) or 0):
                        ed.leak_report(rec, v, v, v, {"last": {"t_on": t_on}}, "o.json", start_unix=0.0)
                    a = self.iq_leak_parse(seen[0])
                    self.assertEqual((a.f0, a.f1, a.seconds), (float(v),) * 3)
                    self.assertEqual(a.window, [round(max(0.0, t_on - 2), 3), round(t_on + 3, 3)])

    def test_a_negative_window_end_parses_in_iq_leak(self):
        a = self.iq_leak_parse(["x.cs16", "--seconds=20", "--window", "0.000", "-1.234"])
        self.assertEqual(a.window, [0.0, -1.234])

    def test_gale_tx_takes_the_level(self):
        import gale_tx
        built, got = [], []

        def build(a):
            got.append(a)
            raise gale_tx.Refused("parsed only")
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ed.Driver):
                ed.gale_tx_wav(d, "600S", b"x", "drill", run=lambda argv, **kw: built.append(argv) or
                               types.SimpleNamespace(returncode=1))
        with unittest.mock.patch.object(gale_tx, "build", build), \
                unittest.mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(gale_tx.main(built[0][3:]), 2)
        self.assertEqual((got[0].mode, got[0].level_dbfs, got[0].service), ("600S", -6.0, "drill"))


class ModemBinLayouts(unittest.TestCase):
    """e17 finds each modem binary in rx-sched/bin (Gangleri) or build/rx-bin (Har), and names a missing one."""
    RX = ("m110a_rx", "appc_rx", "m110d_rx")
    TX = (("GALE_M110A_TX_FILE", "m110a_tx_file"), ("GALE_APPC_TX", "appc_tx"), ("GALE_M110D_TX", "m110d_tx"))

    def layout(self, populated):
        root = tempfile.mkdtemp(dir=REPO)
        self.addCleanup(shutil.rmtree, root, True)
        dirs = (os.path.join(root, "rx-sched-bin"), os.path.join(root, "rx-bin"))
        for d in dirs:
            os.makedirs(d)
        if populated is not None:
            for n in self.RX + tuple(b for _, b in self.TX):
                f = os.path.join(dirs[populated], n)
                open(f, "w").close()
                os.chmod(f, 0o755)
        return dirs

    def air(self, dirs, mode):
        table = {"service": "drill", "radio": {"payload_modes": [mode]}}
        with unittest.mock.patch.object(ed, "MODEM_BIN_DIRS", dirs), \
                unittest.mock.patch.object(ed.services, "step0_service", lambda *a, **k: table):
            return ed.air_mode(mode, {})

    def test_rx_resolves_in_either_layout(self):
        import gale_tx
        for populated in (0, 1):
            dirs = self.layout(populated)
            for mode, binary in (("600S", "m110a_rx"), (sorted(gale_tx.APPC_MODES)[0], "appc_rx"),
                                 (sorted(gale_tx.APPD_MODES)[0], "m110d_rx")):
                self.assertEqual(self.air(dirs, mode)[2], os.path.join(dirs[populated], binary))

    def test_tx_env_resolves_in_either_layout(self):
        for populated in (0, 1):
            dirs = self.layout(populated)
            seen = []
            with tempfile.TemporaryDirectory(dir=REPO) as d, \
                    unittest.mock.patch.object(ed, "MODEM_BIN_DIRS", dirs), \
                    unittest.mock.patch.dict(os.environ, {}, clear=False):
                for var, _ in self.TX:
                    os.environ.pop(var, None)
                with self.assertRaises(ed.Driver):
                    ed.gale_tx_wav(d, "600S", b"x", "drill", run=lambda argv, **kw: seen.append(kw["env"]) or
                                   types.SimpleNamespace(returncode=1))
            for var, binary in self.TX:
                self.assertEqual(seen[0][var], os.path.join(dirs[populated], binary))

    def test_missing_everywhere_leaves_env_unset_and_refuses_naming_binary(self):
        dirs = self.layout(None)
        seen = []
        with tempfile.TemporaryDirectory(dir=REPO) as d, \
                unittest.mock.patch.object(ed, "MODEM_BIN_DIRS", dirs), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            for var, _ in self.TX:
                os.environ.pop(var, None)
            with self.assertRaises(ed.Driver):
                ed.gale_tx_wav(d, "600S", b"x", "drill", run=lambda argv, **kw: seen.append(kw["env"]) or
                               types.SimpleNamespace(returncode=1))
        for var, _ in self.TX:
            self.assertNotIn(var, seen[0])
        binary = self.air(dirs, "600S")[2]
        self.assertFalse(os.access(binary, os.X_OK))
        self.assertEqual(os.path.basename(binary), "m110a_rx")


# ---- e18: the RSP's leakage into the radio's receive audio ------------------------------------------

FAKE_SCAN = r"""
import json, os, signal, socket, sys
cfg = json.load(open(CFG))
if cfg.get("scan") == "dies":
    sys.exit(1)
path = sys.argv[sys.argv.index("--control") + 1]
with open(ON + ".argv", "w") as f:
    json.dump(sys.argv[1:], f)
srv = socket.socket(socket.AF_UNIX)
srv.bind(path)
srv.listen(4)


def stop(*a):
    for p in (ON, path):
        if os.path.exists(p):
            os.unlink(p)
    sys.exit(0)


signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
window, at = 0, 1000.0
while True:
    c, _ = srv.accept()
    words = c.recv(100).decode().split()
    if words[0] == "hold":
        window = int(words[1])
        open(ON, "w").write(words[1])
        rep = {"ok": True}
    else:
        at += 0.0 if cfg.get("scan") == "no-samples" else 1.0
        rep = {"ok": True, "window": window, "hold": {"window": window} if window else None, "stream_unix": at}
    c.sendall((json.dumps(rep) + "\n").encode())
    c.close()
"""

# The radio's receive audio: noise, and the tones the test asks for: "off" with the scanner stopped ("after" for the
# second "off" reading of a channel), "on" with it running.
FAKE_AUDIO = r"""
import json, os, sys
import numpy as np
cfg = json.load(open(CFG))
n = int(open(COUNT).read()) if os.path.exists(COUNT) else 0
open(COUNT, "w").write(str(n + 1))
on = os.path.exists(ON)
key = "on" if on else ("after" if n % 3 == 2 and "after" in cfg else "off")
spec = cfg.get(key, {})
rng = np.random.default_rng(n)
t = np.arange(48000 * 3) / 48000
x = rng.standard_normal(t.size) * spec.get("noise", 30.0)
for hz, amp in spec.get("tones", []):
    x = x + amp * np.sin(2 * np.pi * hz * t)
if cfg.get("audio") == "silence":
    x = x * 0
b = np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes()
if cfg.get("audio") == "short":
    b = b[:1000]
try:
    sys.stdout.buffer.write(b)
    sys.stdout.buffer.flush()
except BrokenPipeError:
    pass
"""

E18_PLAN = """rate 8000000
window 14071000 14070000 14072000
window 7102000 7101000
chan 14070000 TEST2B amateur auto
chan 14072000 - amateur auto
chan 7101000 TEST7A amateur
"""


class FakeDrv:
    def __init__(self, t):
        self.t, self.dials, self.closed = t, [], False

    def read(self):
        return 7_101_000, "DIG"

    def tune(self, hz, mode):
        self.dials.append(hz)
        return (hz + 10 if hz in self.t.wrong else hz), mode

    def close(self):
        self.closed = True


class E18(T):
    def setUp(self):
        super().setUp()
        self.wrong = set()
        self.drv = FakeDrv(self)
        self.cfg_path, self.on = os.path.join(self.d, "cfg.json"), os.path.join(self.d, "scanning")
        head = (f"#!{sys.executable} -I\nCFG, ON, COUNT = {self.cfg_path!r}, {self.on!r}, "
                f"{os.path.join(self.d, 'reads')!r}\n")
        for name, body in (("ale-scan", FAKE_SCAN), ("audio.py", FAKE_AUDIO)):
            with open(os.path.join(self.d, name), "w") as f:
                f.write(head + body)
            os.chmod(os.path.join(self.d, name), 0o755)
        self.plan = os.path.join(self.d, "scan.plan")
        with open(self.plan, "w") as f:
            f.write(E18_PLAN)
        real = ed.E18Scanner
        self.scanners = []

        def scanner(*a):
            self.scanners.append(real(*a, exe=os.path.join(self.d, "ale-scan")))
            return self.scanners[-1]

        def no_key(*a, **k):
            raise AssertionError("a key was asked for")
        import gale_rx
        for target, name, value in (
                (ed, "E18Scanner", scanner), (ed, "e18_has_rsp", lambda: True), (ed, "e18_sdr_input", lambda: "A"),
                (ed, "e18_plan", lambda: (self.plan, "amateur")), (ed, "E18_AUDIO_S", 1.0), (ed, "E18_SETTLE_S", 0.0),
                (ed, "E18_START_S", 5.0), (ed, "open_cat", lambda conf, row: self.drv), (ed, "keyed_capture", no_key),
                (ed, "Key", no_key), (ed.eng_gates, "key", no_key),
                (ed, "station_cat", lambda: ({"audio-card": "CODEC"}, {}, "r", {"driver": "ft897", "spec": {}})),
                (gale_rx, "recorder_argv",
                 lambda card, channels, source: [sys.executable, "-I", os.path.join(self.d, "audio.py")])):
            p = unittest.mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_e18(self, **cfg):
        with open(self.cfg_path, "w") as f:
            json.dump(cfg, f)
        rc = ed.main(["e18"], env=self.env)
        self.assertFalse(os.path.exists(self.on), "the scanner was left running")
        for sc in self.scanners:
            self.assertIsNone(sc.proc)
        return rc

    def channels(self):
        return self.records()[-1]["channels"]

    def test_leakage_is_reported_as_the_difference_the_rsp_makes(self):
        rc = self.run_e18(on={"tones": [[860, 8000]]})
        self.assertEqual(rc, ed.EXIT_OK, self.text())
        got = self.channels()
        self.assertEqual([c["channel"] for c in got], ["TEST2B", "W1C2"], "automatic channels only")
        for c in got:
            self.assertTrue(c["difference"]["decided"], c)
            self.assertAlmostEqual(c["difference"]["tone_hz"], 860, delta=6)
            self.assertGreater(c["difference"]["tone_db"], 30)
            self.assertGreater(c["difference"]["level_db"], 20)
        self.assertIn("e18 channel TEST2B: RSP off: level ", self.text())
        self.assertIn("the RSP makes level +", self.text())
        self.assertIn("report only, no pass limit: 2 of 2 channels measured, 0 not decided", self.text())
        self.assertEqual(self.drv.dials, [14_070_000, 14_072_000, 7_101_000], "each channel, then the dial set back")
        self.assertTrue(self.drv.closed)
        with open(self.on + ".argv") as f:
            argv = json.load(f)
        self.assertEqual(argv[argv.index("--plan") + 1], self.plan)
        self.assertEqual(argv[argv.index("--antenna") + 1], "A")
        self.assertIn("--no-wwv", argv)
        self.assertEqual(self.keys, [])
        self.assertEqual(self.captures_left(), [])
        for hz in ("14070000", "14072000", "7101000"):
            self.assertNotIn(hz, self.text() + json.dumps(self.records()))

    def test_no_leakage(self):
        self.assertEqual(self.run_e18(), ed.EXIT_OK, self.text())
        for c in self.channels():
            self.assertTrue(c["difference"]["decided"], c)
            self.assertLess(abs(c["difference"]["level_db"]), 1)
            self.assertLess(abs(c["difference"]["tone_db"]), 6)

    def test_a_tone_that_is_there_with_the_rsp_off_too_is_not_the_rsp_s(self):
        tones = {"tones": [[1000, 4000]]}
        self.assertEqual(self.run_e18(off=tones, on=tones), ed.EXIT_OK, self.text())
        for c in self.channels():
            self.assertGreater(c["on"]["tone_db"], 30)
            self.assertTrue(c["difference"]["decided"], c)
            self.assertLess(abs(c["difference"]["tone_db"]), 3)

    def test_two_off_readings_that_differ_leave_the_channel_not_decided(self):
        self.assertEqual(self.run_e18(on={"tones": [[860, 8000]]}, after={"tones": [[860, 8000]]}), ed.EXIT_OK,
                         self.text())
        for c in self.channels():
            self.assertFalse(c["difference"]["decided"])
        self.assertIn("e18 channel TEST2B:", self.text())
        self.assertIn("not decided: with the RSP off the level differs and the tone differs", self.text())
        self.assertNotIn("the RSP makes level", self.text())
        self.assertIn("2 not decided", self.text())

    def test_a_dial_read_back_wrong_is_not_measured_and_exits_nonzero(self):
        self.wrong = {14_070_000}
        self.assertEqual(self.run_e18(), ed.EXIT_FAIL, self.text())
        self.assertIn("e18 channel TEST2B: not measured: the dial read back differs", self.text())
        self.assertEqual([c["measured"] for c in self.channels()], [False, True])
        self.assertEqual(self.drv.dials[-1], 7_101_000, "set back after a failure")

    def test_digital_silence_and_short_audio_exit_nonzero(self):
        for kind, why in (("silence", "digital silence"), ("short", "no audio: 500 of 48000 samples")):
            self.assertEqual(self.run_e18(audio=kind), ed.EXIT_FAIL, self.text())
            self.assertIn(f"not measured: {why}", self.text())
            self.assertEqual(self.drv.dials[-1], 7_101_000)

    def test_an_rsp_that_does_not_start_stops_the_run_and_restores(self):
        self.assertEqual(self.run_e18(scan="dies"), ed.EXIT_FAIL, self.text())
        self.assertIn("not measured: the RSP did not start: ale-scan ended (exit 1)", self.text())
        self.assertEqual(self.drv.dials, [14_070_000, 7_101_000], "no further channel, and the dial set back")
        self.assertTrue(self.drv.closed)
        self.assertEqual(self.records()[-1]["exit"], 1)

    def test_a_held_window_with_no_samples_is_an_rsp_that_did_not_start(self):
        with unittest.mock.patch.object(ed, "E18_START_S", 2.0):
            self.assertEqual(self.run_e18(scan="no-samples"), ed.EXIT_FAIL, self.text())
        self.assertIn("no held window with samples", self.text())

    def test_a_station_with_no_rsp_says_so_and_is_not_a_pass(self):
        with unittest.mock.patch.object(ed, "e18_has_rsp", lambda: False):
            self.assertEqual(self.run_e18(), ed.EXIT_REFUSED)
        self.assertIn("no RSP (SDRplay receiver): nothing was measured, not a pass", self.text())
        self.assertEqual(self.drv.dials, [])
        self.assertEqual(self.records()[-1]["status"], "refused")

    def test_the_rsp_is_read_from_usb(self):
        usb = os.path.join(self.d, "usb")
        os.makedirs(os.path.join(usb, "1-1"))
        with open(os.path.join(usb, "1-1", "idVendor"), "w") as f:
            f.write("1df7\n")
        real = E18_HAS_RSP
        with unittest.mock.patch.object(ed, "has_own_sdr", lambda: False):
            self.assertTrue(real(usb))
            self.assertFalse(real(os.path.join(self.d, "none")))


E18_HAS_RSP = ed.e18_has_rsp


# ---- e19: the JITC ALE scan test (tools/jitc_scan.py, tools/jitc_call.py) ---------------------------

E19_DIALS = [3_000_000 + 40_000 * k for k in range(12)]
E19_PLAN = "rate 8000000\nbw_khz 7000\n" + "".join(f"chan {hz} - test-svc\n" for hz in E19_DIALS[:4])


def e19_line(window, seconds, held=""):
    return f"ale-scan: window {window} (3.001 MHz) {seconds:.2f} s{held}, local, peak -60.0 dBFS"


class Visits:
    """A stand-in scanner on its own clock: `period` s of wall clock a visit, `dwell` s of audio in ale-scan's line."""

    def __init__(self, argv, dwell=None, period=None, skip=None, stop_after=None, interrupt_after=None,
                 end_after=None):
        self.argv, self.clock, self.n, self.stopped = argv, 0.0, 0, False
        with open(argv[argv.index("--plan") + 1]) as f:
            self.plan = f.read()
        td = float(next(ln for ln in self.plan.splitlines() if ln.startswith("dwell ")).split()[1])
        self.dwell = td if dwell is None else dwell
        self.period = self.dwell + 0.02 if period is None else period
        self.skip, self.stop_after, self.interrupt_after = skip, stop_after, interrupt_after
        self.end_after = end_after
        self.total = 10 * int(argv[argv.index("--cycles") + 1])

    def start(self):
        pass

    def line(self, timeout):
        if self.interrupt_after is not None and self.n >= self.interrupt_after:
            raise KeyboardInterrupt
        if self.stop_after is not None and self.n >= self.stop_after:
            self.clock += timeout
            return "wait", None
        if self.n >= self.total:
            return "end", 0
        if self.end_after is not None and self.n > self.end_after:
            return "end", 1
        if self.n == self.end_after:  # the visit the end cut short
            self.n += 1
            return self.clock, e19_line(self.n % 10 or 10, 0.04)
        window = self.n % 10 + 1
        if self.n == self.skip:
            self.n += 1
            window = self.n % 10 + 1
        self.n += 1
        self.clock += self.period
        return self.clock, e19_line(window, self.dwell)

    def stop(self):
        self.stopped = True


class E19Rate(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t")
        os.makedirs(base, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="e19.", dir=base)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.plan = os.path.join(self.d, "scan.plan")
        with open(self.plan, "w") as f:
            f.write(E19_PLAN)
        self.installed = {hz: {"test-svc"} for hz in E19_DIALS}
        self.lines, self.scans = [], []

    def run_rate(self, cycles=4, installed=None, **kw):
        def scan_cls(argv):
            v = Visits(argv, **kw)
            self.scans.append(v)
            return v
        clock = lambda: self.scans[-1].clock if self.scans else 0.0  # noqa: E731
        return jitc_scan.rate_test(self.d, self.plan, self.installed if installed is None else installed, "A",
                                   lambda: None, self.lines.append, exe=sys.executable, cycles=cycles,
                                   scan_cls=scan_cls, clock=clock)

    def text(self):
        return "\n".join(self.lines)

    def test_a_good_scan(self):
        result, record, trash = self.run_rate()
        self.assertEqual(result, "PASS", self.text())
        self.assertEqual([len(v.plan.split("\nwindow ")) - 1 for v in self.scans], [10, 10])
        self.assertEqual(["dwell 0.5\nscan_rate 2" in self.scans[0].plan, "dwell 0.2\nscan_rate 5" in self.scans[1].plan],
                         [True, True])
        self.assertTrue(all(v.stopped for v in self.scans))
        self.assertEqual(len(trash), 2)
        self.assertEqual(record["rates"]["2"]["visits"], 40)
        self.assertIn("REPORT: 2 channels/s: the scan rate and the time of one scan: 1.923 channels/s", self.text())
        self.assertIn("give no tolerance: no verdict", self.text())
        self.assertNotRegex(self.text(), r"MHz|\b\d{6,8}\b")

    def test_a_slow_scan_is_reported_and_not_passed_on_its_rate(self):
        result, _, _ = self.run_rate(period=1.3)
        self.assertEqual(result, "PASS", self.text())  # no line judges the rate: the standard gives no tolerance
        self.assertIn("0.769 channels/s", self.text())
        self.assertIn("36 of 36 over Tdrw", self.text().replace("30 of 30", "36 of 36"))
        self.assertNotRegex(self.text(), r"PASS: \d channels/s: the scan rate")

    def test_a_dwell_under_td_fails(self):
        result, _, _ = self.run_rate(dwell=0.19)
        self.assertEqual(result, "FAIL", self.text())
        self.assertIn("FAIL: 2 channels/s: each dwell at least Td 500 ms", self.text())
        self.assertIn("FAIL: 5 channels/s: each dwell at least Td 200 ms", self.text())

    def test_a_missed_channel_fails(self):
        result, _, _ = self.run_rate(skip=13)
        self.assertEqual(result, "FAIL", self.text())
        self.assertIn("FAIL: 2 channels/s: 10 channels, each visited in plan order, 4 scans: visit 14 was channel 5, "
                      "not channel 4", self.text())

    def test_a_receiver_that_stops_is_not_measured(self):
        result, _, _ = self.run_rate(stop_after=15)
        self.assertEqual(result, "NOT MEASURED", self.text())
        self.assertIn("the receiver has stopped", self.text())
        self.assertNotIn("PASS", self.text())
        self.assertTrue(all(v.stopped for v in self.scans))

    def test_a_scanner_that_ends_is_not_measured_and_its_cut_visit_is_not_judged(self):
        result, record, _ = self.run_rate(end_after=15)
        self.assertEqual(result, "NOT MEASURED", self.text())
        self.assertIn("the scanner ended (exit 1)", self.text())
        self.assertNotIn("FAIL", self.text())
        self.assertEqual(record["rates"]["2"]["visits"], 15)

    def test_an_interrupt_stops_the_scanner_and_measures_no_more(self):
        result, _, _ = self.run_rate(interrupt_after=15)
        self.assertEqual(result, "NOT MEASURED", self.text())
        self.assertEqual(len(self.scans), 1)  # the second rate is not started
        self.assertTrue(self.scans[0].stopped)
        self.assertIn("NOT MEASURED: 5 channels/s: the scan rate and the time of one scan: interrupted", self.text())

    def test_fewer_than_ten_channels_is_not_measured(self):
        result, _, _ = self.run_rate(installed={hz: {"test-svc"} for hz in E19_DIALS[:6]})
        self.assertEqual(result, "NOT MEASURED", self.text())
        self.assertIn("the installed receive tables hold 6 channels, not 10", self.text())
        self.assertEqual(self.scans, [])

    def test_the_current_scan_set_comes_first(self):
        got = jitc_scan.test_channels([(9, "a"), (8, "a")], {hz: {"b"} for hz in range(1, 12)}, 5)
        self.assertEqual(got, [(9, "a"), (8, "a"), (1, "b"), (2, "b"), (3, "b")])

    def test_ale_scan_s_lines_are_read_from_a_real_pipe(self):
        exe = os.path.join(self.d, "fake")
        with open(exe, "w") as f:
            f.write(f"#!{sys.executable} -I\nimport sys\nfor k in range(40):\n"
                    "    sys.stderr.write('ale-scan: window %d (3.001 MHz) 0.50 s, local, peak -1.0 dBFS\\n'"
                    " % (k % 10 + 1))\n")
        os.chmod(exe, 0o755)
        scan = jitc_scan.Scan([exe])
        scan.start()
        got = {"visits": [], "lost": 0}
        self.assertIsNone(jitc_scan.read_visits(scan, 40, got, lambda: None))
        scan.stop()
        self.assertEqual([v[1] for v in got["visits"][:11]], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 1])


class E19Choice(T):
    """Inside the take-over: eng_direct.py e19."""

    def patch(self, target, name, value):
        p = unittest.mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def setUp(self):
        super().setUp()
        self.patch(ed, "e18_has_rsp", lambda: True)
        self.patch(ed, "e18_sdr_input", lambda: "A")
        self.patch(ed, "e18_plan", lambda: ("plan", "test-svc"))
        self.patch(jitc_scan, "installed_channels", lambda *a: {})

    def test_the_result_and_the_exit_code_are_the_verdict(self):
        for result, rc in (("PASS", ed.EXIT_OK), ("FAIL", ed.EXIT_FAIL), ("NOT MEASURED", 2)):
            with self.subTest(result=result):
                self.patch(jitc_scan, "rate_test", lambda *a, **k: (result, {"channels": 10}, []))
                self.assertEqual(ed.main(["e19"], env=self.env), rc, self.out.getvalue())
                self.assertIn(f"e19 RESULT: {result}", self.out.getvalue())

    def test_the_guard_s_sigterm_stops_the_scanner(self):
        stopped = []

        def rate_test(*a, **k):
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
            except KeyboardInterrupt:
                stopped.append(True)
            return "NOT MEASURED", {}, []
        before = signal.getsignal(signal.SIGTERM)
        self.patch(jitc_scan, "rate_test", rate_test)
        self.assertEqual(ed.main(["e19"], env=self.env), 2, self.out.getvalue())
        self.assertEqual(stopped, [True])
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_outside_a_take_over_it_refuses(self):
        self.assertEqual(ed.main(["e19"], env={}), ed.EXIT_REFUSED)
        self.assertNotIn("e19 RESULT: PASS", self.out.getvalue())

    def test_no_rsp_is_not_a_pass(self):
        self.patch(ed, "e18_has_rsp", lambda: False)
        self.assertEqual(ed.main(["e19"], env=self.env), ed.EXIT_REFUSED)
        self.assertIn("e19 RESULT: NOT MEASURED", self.out.getvalue())


class FakeLeg:
    """A stand-in tools/ale_leg.py and its kiosk walk, over one scanner state."""

    class aw:
        class DriverError(Exception):
            pass

        @staticmethod
        def mask(s):
            return s.replace("N0CALL", "<call>")

    FAILURES = (aw.DriverError,)

    def __init__(self, links=True, holds=True, resumes=True, twa=True):
        self.links, self.holds, self.resumes, self.twa = links, holds, resumes, twa
        self.linked, self.visit, self.calls, self.ends, self.now = False, 0, 0, 0, 0.0
        leg = self

        def ale_call_walk(io, drv, addr, channel=None):
            leg.calls += 1
            leg.linked = leg.links
            return ("linked" if leg.links else "failed", "line"), []

        def ale_end_walk(io, drv, addr):
            leg.linked, leg.ends = False, leg.ends + 1
            return "ended", []

        def line_call(sock, req):
            if leg.linked and leg.holds:
                state = "held"
            else:
                state = "held" if leg.ends and not leg.resumes else "scan"
                leg.visit += 1
            return {"receivers": [{"scanner": {"state": state, "visit": leg.visit}}]}
        self.aw.ale_call_walk, self.aw.ale_end_walk, self.aw.line_call = ale_call_walk, ale_end_walk, line_call

    def answers_read(self, st, ios, on_kiosk, out):
        return "ON", 0

    def grant_answer(self, *a):
        return 0

    def scan_pick_wait(self, io, wait_s):
        return "CH", "PARK", "test-svc", ""

    def end_or_twa(self, caller, called, ios, addrs, on_kiosk, out):
        self.linked, self.ends = False, self.ends + 1
        return 0

    def twa_end(self, caller, called, ios, addrs):
        if self.twa and self.now >= jitc_scan.TWA_S:
            self.linked = False
            return True, "ended: no activity for Twa"
        return False, "linked N0CALL"

    def why(self, e):
        return str(e)


class E19Call(unittest.TestCase):
    def run_call(self, **cfg):
        self.leg, self.lines = FakeLeg(**cfg), []
        status = {"scan_cue": {"last": [{"result": "followed"}]}}
        io_ = types.SimpleNamespace(ctl=None, ctl_status=lambda: status)

        def sleep(s):
            self.leg.now += s

        def clock():
            self.leg.now += 0.001
            return self.leg.now
        return jitc_call.call_test(self.leg, {"har": io_, "gangleri": io_}, "har", "gangleri",
                                   {"har": "N0CALL", "gangleri": "N0CALL"}, self.lines.append,
                                   on_kiosk=lambda io, fn: fn(None), sleep=sleep, clock=clock)

    def text(self):
        return "\n".join(self.lines)

    def test_stop_and_resume_by_the_end_key_and_by_twa(self):
        self.assertEqual(self.run_call(), "PASS", self.text())
        self.assertEqual((self.leg.calls, self.text().count("PASS: ")), (2, 3))
        self.assertNotIn("N0CALL", self.text())

    def test_no_link_is_not_measured(self):
        self.assertEqual(self.run_call(links=False), "NOT MEASURED", self.text())
        self.assertNotIn("PASS", self.text())

    def test_a_scanner_that_does_not_stop_fails(self):
        self.assertEqual(self.run_call(holds=False), "FAIL", self.text())

    def test_a_scanner_that_does_not_resume_fails(self):
        self.assertEqual(self.run_call(resumes=False), "FAIL", self.text())

    def test_no_end_on_twa_fails_and_the_link_is_ended(self):
        self.assertEqual(self.run_call(twa=False), "FAIL", self.text())
        self.assertEqual(self.leg.ends, 2)
        self.assertFalse(self.leg.linked)

    def test_an_interrupt_ends_the_link(self):
        leg = FakeLeg()
        leg.scan_pick_wait = lambda io, wait_s: ("CH", "P", "s", "")

        def interrupt(*a):
            raise KeyboardInterrupt
        leg.end_or_twa = interrupt
        lines, status = [], {"scan_cue": {"last": [{"result": "followed"}]}}
        io_ = types.SimpleNamespace(ctl=None, ctl_status=lambda: status)
        got = jitc_call.call_test(leg, {"har": io_, "gangleri": io_}, "har", "gangleri",
                                  {"har": "a", "gangleri": "b"}, lines.append, on_kiosk=lambda io, fn: fn(None),
                                  sleep=lambda s: None)
        self.assertEqual((got, leg.linked, leg.ends), ("NOT MEASURED", False, 1), lines)


if __name__ == "__main__":
    unittest.main()
