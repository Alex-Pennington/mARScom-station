"""tools/wwv_timecode.py: WWV's 100 Hz time code, decoded from synthetic rtl_fm AM audio.

  python3 -I tests/test_wwv_timecode.py

The audio is made here (numpy, in the test only; the decoder is standard library only): WWV's format as NIST SP 250-67
ch. 2 describes it, at a known UTC, with noise at several levels. Scratch files go under this checkout's .t/.
"""
import ast
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import wwv_timecode as wt  # noqa: E402

SCRATCH = os.path.join(REPO, ".t")
RATE = 8000


def utc(y, mo, d, h, mi, s=0.0):
    return datetime.datetime(y, mo, d, h, mi, tzinfo=datetime.timezone.utc).timestamp() + s


# 2026-12-05 is day 339; the captures run over 23:59 into 2026-340 00:00
BEFORE_ONE = utc(2026, 12, 5, 23, 58, 59.3)   # one whole frame with its marker: 2026-340 00:00
BEFORE_TWO = utc(2026, 12, 5, 23, 58, 58.5)   # two: 2026-339 23:59 and 2026-340 00:00


def symbols(minute_epoch, dut1=-3, dst=(0, 0), leap=0):
    """The 60 seconds of one minute's frame: 0, 1, P or - (the hole at second 0)."""
    t = datetime.datetime.fromtimestamp(minute_epoch, datetime.timezone.utc)
    yy, doy = t.year % 100, t.timetuple().tm_yday
    bits = [0] * 60

    def put(name, v):
        for i, s in enumerate(wt.DIGITS[name]):
            bits[s] = (v >> i) & 1
    for name, v in (("year_units", yy % 10), ("year_tens", yy // 10), ("minute_units", t.minute % 10),
                    ("minute_tens", t.minute // 10), ("hour_units", t.hour % 10), ("hour_tens", t.hour // 10),
                    ("day_units", doy % 10), ("day_tens", doy // 10 % 10), ("day_hundreds", doy // 100),
                    ("dut1", abs(dut1))):
        put(name, v)
    bits[50] = 1 if dut1 >= 0 else 0
    bits[2], bits[55] = dst
    bits[3] = leap
    syms = ["P" if s in wt.MARKERS else str(b) for s, b in enumerate(bits)]
    syms[0] = "-"
    return syms


def wwv_s16(start, seconds=124.5, sigma=0.05, seed=1, corrupt=None, tick_hz=1000.0, rate=RATE, **frame):
    """rtl_fm AM audio as s16le bytes whose first sample is WWV's start (UTC as received): the carrier, the 100 Hz code
    (pulses from 30 ms to 200, 500 or 800 ms, none in second 0), the 5 ms second tick (none at seconds 0, 29, 59), the
    800 ms minute tone, a 600 Hz tone over seconds 1 to 44 outside the protected zone, and noise of sigma (the
    carrier is 1). corrupt: {minute_epoch: {second: symbol}}."""
    import numpy as np
    n = int(seconds * rate)
    t = start + np.arange(n) / rate
    sec_start = np.floor(t)
    u = t - sec_start
    sec = (sec_start % 60).astype(int)
    minute = sec_start - sec
    width = {"0": 0.2, "1": 0.5, "P": 0.8, "-": 0.0}
    w = np.zeros(n)
    for m in np.unique(minute):
        syms = symbols(int(m), **frame)
        for s, v in ((corrupt or {}).get(int(m), {})).items():
            syms[s] = v
        sel = minute == m
        w[sel] = np.array([width[syms[s]] for s in range(60)])[sec[sel]]
    env = np.ones(n)
    env += 0.5 * ((u >= 0.03) & (u < w)) * np.sin(2 * np.pi * 100 * u)
    env += 0.9 * ((u < 0.005) & (sec != 0) & (sec != 29) & (sec != 59)) * np.sin(2 * np.pi * tick_hz * u)
    env += 0.5 * ((sec == 0) & (u < 0.8)) * np.sin(2 * np.pi * 1000 * u)
    env += 0.4 * ((sec >= 1) & (sec <= 44) & (u >= 0.03) & (u < 0.99)) * np.sin(2 * np.pi * 600 * t)
    rng = np.random.default_rng(seed)
    x = 8000 * env + 8000 * sigma * rng.standard_normal(n)
    return np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes()


def as_array(raw):
    a = wt.array.array("h")
    a.frombytes(raw)
    if sys.byteorder == "big":
        a.byteswap()
    return a


def bracket(start, n, offset_s, lead=0.2, lag=0.2, rate=RATE):
    """The station's clock before and after a capture of n samples at the true rate whose first sample was at start
    (UTC), offset_s fast, rtl_fm taking lead to start and lag to stop: with lead == lag the bracket's midpoint is the
    first sample exactly."""
    return start + offset_s - lead, start + offset_s + n / rate + lag


class TestFormat(unittest.TestCase):
    def test_layout(self):
        used = set(wt.MARKERS) | set(wt.FLAGS.values()) | {s for b in wt.DIGITS.values() for s in b} | {0}
        self.assertEqual(sorted(used | set(wt.UNUSED)), list(range(60)))
        self.assertFalse(used & set(wt.UNUSED))
        self.assertEqual(wt.UNUSED, (1, 8, 14, 18, 24, 27, 28, 34, 42, 43, 44, 45, 46, 47, 48))

    def test_decode_frame(self):
        fr = wt.decode_frame(symbols(utc(2026, 12, 5, 23, 59), dut1=-3, dst=(1, 0), leap=1))
        self.assertEqual(fr, {"year": 2026, "day": 339, "hour": 23, "minute": 59, "dut1_tenths": -3,
                              "dst": "daylight time ends today", "leap_second_warning": True})
        fr = wt.decode_frame(symbols(utc(2028, 12, 31, 0, 0), dut1=7, dst=(0, 1)))
        self.assertEqual((fr["day"], fr["dut1_tenths"], fr["dst"]), (366, 7, "daylight time begins today"))

    def test_bad_frames_are_refused(self):
        good = symbols(utc(2026, 12, 5, 23, 59))
        for change, check in (({0: "0"}, "hole"), ({9: "1"}, "marker"), ({12: "P"}, "marker"), ({20: "?"}, "pulse"),
                              ({14: "1"}, "unused"), ({45: "1"}, "unused"), ({11: "1"}, "bcd"),
                              ({16: "1"}, "range"), ({25: "1"}, "range"), ({22: "1"}, "range")):
            syms = list(good)
            for s, v in change.items():
                syms[s] = v
            with self.assertRaises(wt.FrameError, msg=change) as e:
                wt.decode_frame(syms)
            self.assertEqual(str(e.exception), check, change)
        syms = symbols(utc(2027, 1, 1, 0, 0))     # day 366 of a common year
        for s, v in zip(wt.DIGITS["day_units"], (0, 1, 1, 0)):
            syms[s] = str(v)
        for s, v in zip(wt.DIGITS["day_tens"], (0, 1, 1, 0)):
            syms[s] = str(v)
        for s, v in zip(wt.DIGITS["day_hundreds"], (1, 1)):
            syms[s] = str(v)
        with self.assertRaises(wt.FrameError) as e:
            wt.decode_frame(syms)
        self.assertEqual(str(e.exception), "date")

    def test_stdlib_only(self):
        """It runs on a station with nothing but python3: every import is the standard library's."""
        with open(os.path.join(REPO, "tools", "wwv_timecode.py")) as f:
            tree = ast.parse(f.read())
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertTrue(mods <= set(sys.stdlib_module_names), mods - set(sys.stdlib_module_names))


class TestDecode(unittest.TestCase):
    def decode(self, raw, offset_s=0.0, start=BEFORE_ONE, **kw):
        x = as_array(raw)
        return wt.decode(x, RATE, *bracket(start, len(x), offset_s, **kw))

    def test_decodes_over_the_rollover_at_several_noise_levels(self):
        for sigma in (0.05, 0.3, 0.6, 0.9):
            r = self.decode(wwv_s16(BEFORE_ONE, sigma=sigma), offset_s=0.020)
            self.assertTrue(r["decoded"], (sigma, r))
            self.assertEqual(r["frame"], {"year": 2026, "day": 340, "hour": 0, "minute": 0, "dut1_tenths": -3,
                                          "dst": "standard time", "leap_second_warning": False}, sigma)
            self.assertIsNone(r["why"], sigma)
            self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], 20.0, delta=1.0, msg=sigma)
            self.assertAlmostEqual(r["clock"]["uncertainty_ms"], 200.0, delta=1.0, msg=sigma)
            self.assertGreaterEqual(r["ticks"], wt.TICK_MIN_COUNT, sigma)

    def test_two_frames_agree_across_the_day(self):
        r = self.decode(wwv_s16(BEFORE_TWO, seed=2), start=BEFORE_TWO)
        self.assertEqual(r["frames_decoded"], 2)
        self.assertEqual((r["frame"]["day"], r["frame"]["hour"], r["frame"]["minute"]), (339, 23, 59))

    def test_clock_difference_sign_and_size(self):
        for off in (-2.0, -0.25, 0.0, 0.035, 1.5, 180.0, -3600.0):
            r = self.decode(wwv_s16(BEFORE_TWO, seed=3), offset_s=off, start=BEFORE_TWO)
            self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], 1000 * off, delta=1.0, msg=off)

    def test_uncertainty_is_the_bracket(self):
        r = self.decode(wwv_s16(BEFORE_ONE), offset_s=0.1, lead=0.9, lag=0.1)
        # the first sample is known to [before, after - length]: 1.0 s wide, its midpoint 0.4 s after the true start
        self.assertAlmostEqual(r["clock"]["uncertainty_ms"], 500.0, delta=1.0)
        self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], 100.0 - 400.0, delta=1.0)

    def test_first_bytes_bracket(self):
        """The stamp when rtl_fm's first bytes arrived, lag_s at most after the first sample: U is lag_s / 2."""
        x = as_array(wwv_s16(BEFORE_ONE))
        before, after = bracket(BEFORE_ONE, len(x), 0.1)
        lag = 0.0231
        for late, offset in ((0.012, 0.1), (0.0, -0.05), (lag, 0.0)):
            first = BEFORE_ONE + offset + late
            r = wt.decode(x, RATE, *bracket(BEFORE_ONE, len(x), offset), first, lag)
            self.assertEqual(r["clock"]["bracket"], "first-bytes")
            self.assertAlmostEqual(r["clock"]["uncertainty_ms"], 1000 * lag / 2, delta=0.05)
            # the estimate is the bracket's midpoint, late - lag / 2 after the true first sample
            self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], 1000 * (offset + late - lag / 2), delta=1.0)
            self.assertLessEqual(abs(r["clock"]["station_minus_wwv_ms"] - 1000 * offset),
                                 r["clock"]["uncertainty_ms"] + 1.0)
        # no stamp, no lag, or a stamp outside the start-stop bracket: the start-stop bracket, as before
        for first, lag_s in ((None, lag), (BEFORE_ONE + 0.1, None), (before - 1.0, lag), (after + 1.0, lag)):
            r = wt.decode(x, RATE, before, after, first, lag_s)
            self.assertEqual(r["clock"]["bracket"], "start-stop", (first, lag_s))
            self.assertAlmostEqual(r["clock"]["uncertainty_ms"], 200.0, delta=1.0)
            self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], 100.0, delta=1.0)
        for args, want in (((10.3, 0.02), (10.28, 10.3)), ((10.01, 0.02), (10.0, 10.01))):  # clipped by before
            lo, hi, which = wt.first_sample_bracket(10.0, 20.0, 9.0, *args)
            self.assertEqual(which, "first-bytes")
            self.assertAlmostEqual(lo, want[0], places=9)
            self.assertAlmostEqual(hi, want[1], places=9)

    def test_wwvh_ticks(self):
        r = self.decode(wwv_s16(BEFORE_ONE, tick_hz=1200.0), offset_s=-0.01)
        self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], -10.0, delta=1.0)

    def test_dongle_clock_error(self):
        """A sample clock 40 ppm fast: the ticks' line gives the true rate, and the difference holds."""
        true = RATE * (1 + 40e-6)
        x = as_array(wwv_s16(BEFORE_ONE, rate=true))
        r = wt.decode(x, RATE, *bracket(BEFORE_ONE, len(x), 0.05, rate=true))
        self.assertAlmostEqual(r["clock"]["rate_ppm"], 40.0, delta=3.0)
        self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], 50.0, delta=2.0)

    def test_too_weak_is_not_decoded(self):
        for sigma in (2.0, 4.0):
            r = self.decode(wwv_s16(BEFORE_ONE, sigma=sigma, seed=4))
            self.assertEqual((r["decoded"], r["why"], r["frame"], r["clock"]), (False, "weak", None, None), sigma)

    def test_noise_alone_is_not_decoded(self):
        import numpy as np
        raw = np.round(8000 + 4000 * np.random.default_rng(5).standard_normal(int(124.5 * RATE))).astype("<i2")
        r = self.decode(raw.tobytes())
        self.assertFalse(r["decoded"])
        self.assertIn(r["why"], ("weak", "no-frame", "format"))

    def test_a_corrupted_frame_is_refused(self):
        m = utc(2026, 12, 6, 0, 0)
        r = self.decode(wwv_s16(BEFORE_ONE, corrupt={m: {45: "1"}}))
        self.assertEqual((r["decoded"], r["why"], r["check"], r["frame"]), (False, "format", "unused", None))
        r = self.decode(wwv_s16(BEFORE_ONE, corrupt={m: {19: "0"}}))
        self.assertEqual((r["decoded"], r["why"], r["check"]), (False, "format", "marker"))
        # two frames, the first bad: the second decodes on its own
        r = self.decode(wwv_s16(BEFORE_TWO, corrupt={utc(2026, 12, 5, 23, 59): {11: "1"}}), start=BEFORE_TWO)
        self.assertEqual((r["frames_decoded"], r["frame"]["day"], r["frame"]["minute"]), (1, 340, 0))

    def test_frames_that_disagree_are_refused(self):
        x = as_array(wwv_s16(BEFORE_TWO))
        y = as_array(wwv_s16(BEFORE_TWO - 3600))   # the second frame an hour back from the first's minute
        z = x[:int(61.5 * RATE)] + y[int(61.5 * RATE):]
        r = wt.decode(z, RATE, *bracket(BEFORE_TWO, len(z), 0.0))
        self.assertEqual((r["decoded"], r["why"]), (False, "disagree"))

    def test_no_marker_no_frame(self):
        r = self.decode(wwv_s16(BEFORE_ONE, seconds=62.0))
        self.assertEqual((r["decoded"], r["why"]), (False, "no-frame"))
        r = self.decode(wwv_s16(BEFORE_ONE, seconds=30.0))
        self.assertEqual((r["decoded"], r["why"], r["contrast_db"]), (False, "short", None))

    def test_no_clock_read(self):
        r = wt.decode(as_array(wwv_s16(BEFORE_ONE)), RATE)
        self.assertEqual((r["decoded"], r["why"], r["clock"]), (True, "clock", None))


class TestCli(unittest.TestCase):
    """As station_char runs it on the station: python3 -I, the file alone in a scratch dir."""

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="wwv-timecode-")
        self.d = self.tmp.name
        with open(os.path.join(REPO, "tools", "wwv_timecode.py")) as a, \
                open(os.path.join(self.d, "wwv_timecode.py"), "w") as b:
            b.write(a.read())

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, when, *extra):
        with open(os.path.join(self.d, "wwv-code.when"), "w") as f:
            f.write(when)
        return subprocess.run([sys.executable, "-I", os.path.join(self.d, "wwv_timecode.py"), "--audio",
                               os.path.join(self.d, "wwv-code.s16"), "--rate", str(RATE), "--when",
                               os.path.join(self.d, "wwv-code.when"), "--out", os.path.join(self.d, "out.json"),
                               *extra], capture_output=True, text=True, cwd=SCRATCH)

    def test_writes_the_result(self):
        raw = wwv_s16(BEFORE_ONE)
        with open(os.path.join(self.d, "wwv-code.s16"), "wb") as f:
            f.write(raw)
        before, after = bracket(BEFORE_ONE, len(raw) // 2, -0.5)
        p = self.run_cli(f"{before:.9f} 124 {after:.9f}\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(self.d, "out.json")) as f:
            r = json.load(f)
        self.assertEqual(sorted(r), sorted(wt.RESULT_KEYS))
        self.assertEqual(r["frame"]["minute"], 0)
        self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], -500.0, delta=1.0)
        self.assertEqual(r["clock"]["bracket"], "start-stop")
        # with the first-bytes stamp, 10 ms after the first sample, and its lag
        p = self.run_cli(f"{before:.9f} 124 {after:.9f} {BEFORE_ONE - 0.5 + 0.010:.9f}\n", "--first-lag-ms", "20")
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(self.d, "out.json")) as f:
            r = json.load(f)
        self.assertEqual(r["clock"]["bracket"], "first-bytes")
        self.assertAlmostEqual(r["clock"]["uncertainty_ms"], 10.0, delta=0.05)
        self.assertAlmostEqual(r["clock"]["station_minus_wwv_ms"], -500.0, delta=1.0)
        # an empty stamp (date failed): the start-stop bracket
        p = self.run_cli(f"{before:.9f} 124 {after:.9f} \n", "--first-lag-ms", "20")
        with open(os.path.join(self.d, "out.json")) as f:
            self.assertEqual(json.load(f)["clock"]["bracket"], "start-stop")

    def test_bad_use(self):
        p = self.run_cli("1 124 2\n")
        self.assertEqual(p.returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.d, "out.json")))


if __name__ == "__main__":
    unittest.main(verbosity=1)
