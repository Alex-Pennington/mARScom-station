#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/gps_pps.py against a simulated device on a pty.

  python3 -I tests/test_gps_pps_host.py

The simulated device (tests/sim_gps_pps_device.py) defines true UTC as this
host's clock minus a known offset, runs its counter at a known rate error,
and delays every request and reply by a random USB delay with spikes.
The host tool must recover the offset within 0.2 ms.
Each scenario runs the tool for about 18 s.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOL = os.path.join(REPO, "tools", "gps_pps.py")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

from sim_gps_pps_device import SimDevice  # noqa: E402
import gps_pps  # noqa: E402


def setUpModule():
    global BUILD
    scratch = tempfile.TemporaryDirectory(prefix="gps-pps-host-")
    unittest.addModuleCleanup(scratch.cleanup)
    BUILD = scratch.name


def run_tool(dev, name, seconds=18, extra=()):
    out = os.path.join(BUILD, name)
    os.makedirs(out, exist_ok=True)
    for f in ("status.json", "offsets.jsonl"):
        p = os.path.join(out, f)
        if os.path.exists(p):
            os.unlink(p)
    r = subprocess.run([sys.executable, "-I", TOOL, "--port", dev.path,
                        "--out-dir", out, "--duration", str(seconds), "--quiet",
                        *extra],
                       capture_output=True, text=True, timeout=seconds + 20)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    with open(os.path.join(out, "status.json")) as f:
        return json.load(f), r


class HostTool(unittest.TestCase):
    def check_offset(self, name, offset_ms, ppm, **kw):
        dev = SimDevice(host_offset_ms=offset_ms, ppm=ppm, **kw).start()
        try:
            st, r = run_tool(dev, name)
        finally:
            dev.close()
        print("\n  %s: %s" % (name, json.dumps({k: st[k] for k in (
            "host_minus_utc_ms", "last_edge_ms", "edges_used", "uncertainty_ms", "asym_bound_ms", "fix",
            "sats", "pps_age_s", "device_ppm", "device_ppm_ref")})))
        self.assertTrue(st["fix"])
        self.assertIsNotNone(st["host_minus_utc_ms"])
        err = abs(st["host_minus_utc_ms"] - offset_ms)
        self.assertLess(err, 0.2, "offset error %.4f ms" % err)
        self.assertLess(st["pps_age_s"], 3.0)
        self.assertEqual(st["device_ppm_ref"], "gps")
        self.assertAlmostEqual(st["device_ppm"], ppm, delta=2.0)
        self.assertGreater(st["device"]["junk_lines"], 0)  # sim sends junk mid-run
        self.assertGreaterEqual(st["edges_used"], 5)
        self.assertEqual(st["device"]["d2_rises_last_s"], 1)
        return st

    def test_positive_offset_fast_crystal(self):
        self.check_offset("pos", 23.456, 3000.0)

    def test_negative_offset_slow_crystal(self):
        self.check_offset("neg", -11.959, -8500.0)

    def test_heavy_jitter(self):
        self.check_offset("jitter", 4.321, 1200.0, delay_min_ms=0.1,
                          delay_max_ms=2.0, spike_prob=0.3, spike_ms=8.0, seed=7)

    def test_no_gps(self):
        dev = SimDevice(host_offset_ms=5.0, ppm=2000.0, gps=False).start()
        try:
            st, _ = run_tool(dev, "nogps", seconds=6)
        finally:
            dev.close()
        self.assertFalse(st["fix"])
        self.assertIsNone(st["host_minus_utc_ms"])
        self.assertIsNone(st["utc"])
        self.assertIsNone(st["pps_age_s"])
        self.assertGreater(st["device"]["exchanges"], 50)  # T/R still answered
        self.assertEqual(st["device_ppm_ref"], "host")
        # Against the host over a few seconds of jittery exchanges: coarse.
        self.assertAlmostEqual(st["device_ppm"], 2000.0, delta=100.0)
        self.assertEqual(st["device"]["version"], "gps_pps_r4 sim tick_hz=48000000")

    def test_missing_port_does_not_crash(self):
        out = os.path.join(BUILD, "noport")
        os.makedirs(out, exist_ok=True)
        r = subprocess.run([sys.executable, "-I", TOOL, "--port",
                            os.path.join(BUILD, "no-such-port"), "--out-dir", out,
                            "--duration", "2.5", "--quiet"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(out, "status.json")) as f:
            st = json.load(f)
        self.assertFalse(st["device"]["connected"])


class NmeaMark(unittest.TestCase):
    """The NMEA burst start as a stand-in time mark (no PPS pin)."""
    OFFSET = 9.0
    LAT = 137.5
    JIT = 2.0     # uniform +-2 ms: std 1.155 ms

    def run_sim(self, name, pps, extra=()):
        dev = SimDevice(host_offset_ms=self.OFFSET, ppm=2500.0, pps=pps,
                        nmea_latency_ms=self.LAT, nmea_jitter_ms=self.JIT,
                        seed=11).start()
        try:
            st, _ = run_tool(dev, name, extra=extra)
        finally:
            dev.close()
        print("\n  %s: source=%s host_minus_utc_ms=%s unc=%s nmea=%s" % (
            name, st["source"], st["host_minus_utc_ms"], st["uncertainty_ms"],
            json.dumps({k: st["nmea"][k] for k in (
                "host_minus_nmea_ms", "mean_10s_ms", "mark", "jitter_1min",
                "latency_measured")})))
        return st

    def test_nmea_only_claims_no_utc(self):
        st = self.run_sim("nmea_only", pps=False)
        nb = st["nmea"]
        self.assertIsNone(st["source"])
        self.assertIsNone(st["host_minus_utc_ms"])
        self.assertIsNone(nb["latency_ms_assumed"])
        self.assertEqual(nb["mark"], "start_bit")
        # Nothing subtracted: offset + latency.
        self.assertAlmostEqual(nb["mean_10s_ms"], self.OFFSET + self.LAT, delta=1.5)
        j = nb["jitter_1min"]
        self.assertGreaterEqual(j["n"], 10)
        self.assertAlmostEqual(j["std_ms"], self.JIT / 3 ** 0.5, delta=0.6)
        self.assertLess(j["pp_ms"], 2 * self.JIT + 0.5)
        self.assertEqual(nb["burst"]["order"][0], "GPRMC")
        self.assertEqual(st["device"]["loop_max_us"], 40)

    def test_nmea_with_assumed_latency(self):
        st = self.run_sim("nmea_assumed", pps=False,
                          extra=("--nmea-latency-ms", str(self.LAT)))
        self.assertEqual(st["source"], "nmea")
        self.assertAlmostEqual(st["host_minus_utc_ms"], self.OFFSET, delta=1.5)
        self.assertGreaterEqual(st["uncertainty_ms"], 10.0)   # not pretended small

    def test_pps_measures_nmea_latency(self):
        st = self.run_sim("pps_and_nmea", pps=True)
        self.assertEqual(st["source"], "pps")
        self.assertAlmostEqual(st["host_minus_utc_ms"], self.OFFSET, delta=0.2)
        lm = st["nmea"]["latency_measured"]
        self.assertIsNotNone(lm)
        self.assertGreaterEqual(lm["n"], 8)
        self.assertAlmostEqual(lm["mean_ms"], self.LAT, delta=1.0)
        self.assertAlmostEqual(lm["std_ms"], self.JIT / 3 ** 0.5, delta=0.6)


class FitUnit(unittest.TestCase):
    def test_fit_exact_line(self):
        ex = gps_pps.Exchanges()
        # device runs 1 % fast; host = 1e18 ns + dev_s / 1.01; zero delay
        for i in range(80):
            dev = 1_000_000 + i * 50_000
            host = 10**18 + int((dev - 1_000_000) * 1000 / 1.01)
            ex.add(host, dev, dev, host)
        f = ex.fit(3_000_000)
        want = 10**18 + int(2_000_000 * 1000 / 1.01)
        self.assertLess(abs(f["host_ns"] - want), 1000)
        self.assertAlmostEqual(f["slope"], 1 / 1.01, places=9)

    def test_rejects_nonsense(self):
        ex = gps_pps.Exchanges()
        ex.add(100, 10, 5, 200)        # tx before rx
        ex.add(300, 10, 20, 200)       # t4 before t1
        self.assertEqual(ex.count(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
