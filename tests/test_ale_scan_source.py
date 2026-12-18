#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-scan --source: the radio is rsp2 (the default, unchanged) or rtlsdr; a plan the RTL-SDR cannot scan
is refused before any device is opened; a radio's own options are refused with the other radio; a WWV
block at a rate its decimator cannot divide is refused at start instead of throwing mid-scan.

No radio is opened: every case is refused before the source is made, or runs on --replay files.

  GALE_TEST_BUILD=DIR python3 -I tests/test_ale_scan_source.py     (default build/)

Test-only frequencies.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "tests"))
import qrg_plan  # noqa: E402
from local_replay_test import DIALS_KHZ, RATE  # noqa: E402

BUILD = os.environ.get("GALE_TEST_BUILD") or os.path.join(REPO, "build")
ALE_SCAN = os.path.join(BUILD, "ale-scan")
TMP = os.path.join(REPO, ".tmp")


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class Source(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="ale_scan_source.", dir=TMP)
        self.addCleanup(shutil.rmtree, self.d, True)

    def plan(self, rate, bw_khz, wwv=True, center=7400000, dial=7102000):
        p = os.path.join(self.d, "plan")
        with open(p, "w") as f:
            f.write(f"service amateur\nrate {rate}\nbw_khz {bw_khz}\ndwell 0.2\n")
            if wwv:
                f.write("wwv 10000000 60 25\n")
            f.write(f"window {center} {dial}\n")
        return p

    def replay_file(self, rate, secs=0.5):
        p = os.path.join(self.d, "zeros.cs16")
        with open(p, "wb") as f:
            f.write(b"\0" * (4 * int(rate * secs)))
        return p

    def run_scan(self, *args):
        r = subprocess.run([ALE_SCAN, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
                           cwd=self.d)
        self.assertGreaterEqual(r.returncode, 0, f"ale-scan died by signal {-r.returncode}: {r.stderr[-800:]}")
        return r

    def test_jitc_ten_channel_scan(self):
        # One channel per window, deliberately out of sorted order. Replay shares
        # one sample timeline across tunes. Leave slack so EOF cannot end a dwell.
        centers = [DIALS_KHZ[i] * 1000 for i in (3, 1, 8, 4, 0, 9, 2, 7, 5, 6)]
        windows = [(hz, [hz]) for hz in centers]
        iq = self.replay_file(RATE, secs=12)
        replay = [arg for hz in centers for arg in ("--replay", f"{hz}={iq}")]
        plan = os.path.join(self.d, "plan")
        for chps, td_ms, ts_ms in ((2, 500, 5000), (5, 200, 2000)):
            with self.subTest(chps=chps):
                with open(plan, "w") as out:
                    qrg_plan.write_plan(out, RATE, 60, qrg_plan.rate_dwell(10, 10, chps),
                                        None, windows, head=("service test",), scan_rate=chps)
                r = self.run_scan("--plan", plan, *replay, "--cycles", "2", "--threads", "2", "-v")
                self.assertEqual(r.returncode, 0)
                # -v reports hundredths of a second, finer than the 20 ms read block.
                visits = re.findall(r"^ale-scan: window (\d+) \(([\d.]+) MHz\) ([\d.]+) s", r.stderr, re.M)
                self.assertEqual(len(visits), 20)
                for i, (number, center, seconds) in enumerate(visits):
                    self.assertEqual(int(number), i % 10 + 1)
                    self.assertTrue(round(float(center) * 1e6) == centers[i % 10], f"wrong tune at visit {i}")
                    self.assertEqual(round(float(seconds) * 1000), td_ms)
                for start in (0, 10):
                    self.assertEqual(sum(round(float(v[2]) * 1000) for v in visits[start:start + 10]), ts_ms)

    def test_help_names_the_sources(self):
        r = self.run_scan("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--source rsp2|rtlsdr", r.stderr)
        self.assertIn("--rtl-direct auto|0|1|2", r.stderr)

    def test_an_unknown_source_is_refused(self):
        r = self.run_scan("--plan", self.plan(2000000, 1600), "--source", "airspy")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--source is rsp2, rtlsdr or cat-audio", r.stderr)

    def test_the_rsp2_plan_is_refused_for_the_rtlsdr_before_any_device(self):
        r = self.run_scan("--plan", os.path.join(REPO, "plans", "amateur", "hfn"), "--source", "rtlsdr")
        self.assertEqual(r.returncode, 2)
        self.assertIn("ale-scan: rtlsdr: plan rate 8000000 S/s", r.stderr)
        self.assertIn("make an RTL-SDR plan", r.stderr)
        self.assertNotIn("source rtlsdr", r.stderr)  # never opened

    def test_a_span_wider_than_the_rate_is_refused(self):
        r = self.run_scan("--plan", self.plan(2000000, 2400, wwv=False), "--source", "rtlsdr")
        self.assertEqual(r.returncode, 2)
        self.assertIn("wider than the RTL-SDR's span", r.stderr)

    def test_rtl_options_need_the_rtlsdr_source(self):
        # the default is rsp2: an RTL-SDR option without --source rtlsdr is refused, as before any radio
        r = self.run_scan("--plan", self.plan(2000000, 1600), "--rtl-direct", "2")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--rtl-direct is an RTL-SDR option: give --source rtlsdr", r.stderr)

    def test_bad_rtl_values_are_refused(self):
        for opt, val in (("--rtl-direct", "3"), ("--rtl-gain", "x"), ("--rtl-index", "-1"), ("--rtl-ppm", "1.5")):
            r = self.run_scan("--plan", self.plan(2000000, 1600), "--source", "rtlsdr", opt, val)
            self.assertEqual(r.returncode, 2, opt)
            self.assertIn(f"bad {opt} {val}", r.stderr)

    def test_rsp2_options_are_refused_with_the_rtlsdr(self):
        r = self.run_scan("--plan", self.plan(2000000, 1600), "--source", "rtlsdr", "--lna", "2")
        self.assertEqual(r.returncode, 2)
        # with the SDRplay API built in: named as an RSP2 option; without it: unknown, as before
        self.assertTrue("--lna is an RSP2 option" in r.stderr or "unknown option --lna" in r.stderr, r.stderr)

    def test_wwv_at_a_rate_it_cannot_divide_is_refused_not_thrown(self):
        rate = 2400000
        rp = self.replay_file(rate)
        for src in ([], ["--source", "rtlsdr"]):
            # a replay file at the WWV tuning too: without the refusal the block would start, and throw
            r = self.run_scan("--plan", self.plan(rate, 1600), *src, "--wwv-live", "/bin/true",
                              "--wwv-first-mins", "0.001", "--replay", f"7400000={rp}", "--replay", f"9900000={rp}",
                              "--cycles", "1")
            self.assertEqual(r.returncode, 2, r.stderr[-600:])
            self.assertIn("its WWV blocks decimate to 500000 S/s", r.stderr)
            self.assertIn("2000000 for an RTL-SDR", r.stderr)

    def test_without_wwv_blocks_the_same_rate_scans(self):
        rate = 2400000
        rp = self.replay_file(rate)
        for extra in (["--no-wwv", "--wwv-live", "/bin/true"], []):  # skipped, or no wwv_live: no block runs
            r = self.run_scan("--plan", self.plan(rate, 1600), *extra, "--replay", f"7400000={rp}", "--cycles", "1")
            self.assertEqual(r.returncode, 0, r.stderr[-600:])
            self.assertIn("source replay", r.stderr)

    def test_the_rtlsdr_rate_takes_wwv_blocks(self):
        # 2 MS/s divides to 500 kS/s: the block starts (the replay ends inside it). The fake wwv_live
        # reads its input and says nothing.
        rate = 2000000
        rp = self.replay_file(rate)
        fake = os.path.join(self.d, "wwv_live")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nexec cat >/dev/null\n")
        os.chmod(fake, 0o700)
        r = self.run_scan("--plan", self.plan(rate, 1600), "--wwv-live", fake, "--wwv-first-mins", "0.001",
                          "--replay", f"7400000={rp}", "--replay", f"9900000={rp}", "--cycles", "1")
        self.assertNotIn("decimate to 500000", r.stderr)
        self.assertIn("ale-scan: WWV 10000 kHz for up to", r.stderr)

    def test_the_committed_rtlsdr_plan_passes_the_rtlsdr_checks(self):
        # --source rtlsdr with --replay: the plan is checked as for the dongle, the files stand in for it
        plan = os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr")
        rp = self.replay_file(2000000, 0.05)
        with open(plan) as f:
            centers = [ln.split()[1] for ln in f if ln.startswith("window ")]
        reps = [a for c in centers for a in ("--replay", f"{c}={rp}")]
        r = self.run_scan("--plan", plan, "--source", "rtlsdr", *reps, "--cycles", "1")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        self.assertIn("9 channels in 9 windows, 2000000 S/s, bw 1600 kHz", r.stderr)
        self.assertNotIn("ale-scan: rtlsdr:", r.stderr)  # neither refused nor noted

    def tone_file(self, rate, secs, amp):
        """CS16: one complex tone at amp of full scale, 20 kHz off the tuning."""
        import math
        import struct
        p = os.path.join(self.d, f"tone{amp}.cs16")
        n = int(rate * secs)
        w = 2 * math.pi * 20000 / rate
        with open(p, "wb") as f:
            f.write(b"".join(struct.pack("<hh", round(amp * 32767 * math.cos(w * i)), round(amp * 32767 * math.sin(w * i)))
                             for i in range(n)))
        return p

    def test_the_rsp2_gain_rule_is_unchanged(self):
        # The default source keeps the RSP2's rule exactly: a peak above -6 dBFS steps the LNA up one
        # attenuation state a visit, to +6 at most, and nothing of the RTL-SDR's rule runs. (The replay
        # source stands in for the RSP2: the rule reads only the visit's peak and overload count.)
        rate = 80000
        loud = self.tone_file(rate, 2.0, 0.9)          # -0.9 dBFS
        plan = os.path.join(self.d, "plan80k")
        with open(plan, "w") as f:
            f.write("service amateur\nrate 80000\nbw_khz 70\ndwell 0.2\nwindow 5000000 4990000\n")
        r = self.run_scan("--plan", plan, "--replay", f"5000000={loud}", "--cycles", "9")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        steps = [ln for ln in r.stderr.splitlines() if "little headroom" in ln]
        self.assertEqual([ln.rsplit("LNA ", 1)[1] for ln in steps], [f"+{k}" for k in range(1, 7)])
        self.assertTrue(all("(peak -0.9 dBFS)" in ln for ln in steps), steps)
        self.assertNotIn("rtlsdr", r.stderr)
        quiet = self.tone_file(rate, 2.0, 0.01)        # -40 dBFS: no step either way from +0
        r = self.run_scan("--plan", plan, "--replay", f"5000000={quiet}", "--cycles", "9")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        self.assertNotIn("LNA +", r.stderr)

    def test_the_default_replay_run_is_unchanged(self):
        # the default source, an RSP2-rate plan on replay: runs as before, no rtlsdr line
        rate = 8000000
        rp = self.replay_file(rate, 0.3)
        r = self.run_scan("--plan", self.plan(rate, 7000), "--replay", f"7400000={rp}", "--cycles", "1")
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        self.assertNotIn("rtlsdr", r.stderr)


if __name__ == "__main__":
    unittest.main()
