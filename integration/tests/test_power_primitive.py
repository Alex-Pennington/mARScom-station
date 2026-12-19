#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/power_primitive.py (the power primitive, #129): the simulator and no-UPS providers,
the monitor's states and the status line. No UPS, no shutdown, nothing outside the test's own directory.

  python3 -I tests/test_power_primitive.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import power_primitive as pp  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self._td.cleanup)
        self.dir = self._td.name
        self.sim = os.path.join(self.dir, "sim.json")

    def mon(self, **kw):
        return pp.PowerMonitor(pp.SimProvider(self.sim), **kw)


class TestProviders(Base):
    def test_sim_reads_every_field(self):
        pp.SimProvider.write(self.sim, source="battery", charge_pct=50, runtime_s=600, low_battery=False,
                             faults=["overload"])
        r = pp.SimProvider(self.sim, clock=lambda: 7.0).read()
        self.assertEqual((r.source, r.charge_pct, r.runtime_s, r.low_battery, r.faults, r.at),
                         ("battery", 50, 600, False, ["overload"], 7.0))

    def test_sim_refuses_bad_files(self):
        p = pp.SimProvider(self.sim)
        with self.assertRaises(pp.PowerReadError):       # missing
            p.read()
        for bad in ("not json", "[]", '{"source": "solar"}', '{"charge_pct": 101}', '{"charge_pct": true}',
                    '{"runtime_s": -1}', '{"low_battery": 1}', '{"faults": [1]}', '{"serial": "x"}'):
            with open(self.sim, "w") as f:
                f.write(bad)
            with self.assertRaises(pp.PowerReadError, msg=bad):
                p.read()

    def test_none_provider(self):
        p = pp.NoneProvider(clock=lambda: 3.0)
        r = p.read()
        self.assertEqual((r.source, r.charge_pct, r.runtime_s, r.at), ("unknown", None, None, 3.0))
        b = pp.PowerMonitor(p).poll()
        self.assertEqual((b["state"], b["line"], b["provider"]), ("no-ups", "POWER: NO UPS", "none"))

    def test_describe_has_no_serial(self):
        self.assertEqual(pp.NoneProvider().describe(), "no UPS fitted")
        self.assertEqual(pp.SimProvider(self.sim).describe(), "simulated UPS")


class TestMonitor(Base):
    def test_mains_battery_low_mains(self):
        m = self.mon()
        pp.SimProvider.write(self.sim, source="mains", charge_pct=100, runtime_s=2400)
        self.assertEqual(m.poll()["line"], "POWER: MAINS")
        pp.SimProvider.write(self.sim, source="battery", charge_pct=84, runtime_s=1380)
        b = m.poll()
        self.assertEqual((b["state"], b["minutes_left"], b["line"]), ("on-battery", 23, "POWER: BATTERY 84 %, 23 MIN"))
        pp.SimProvider.write(self.sim, source="battery", charge_pct=12, runtime_s=240, low_battery=True)
        b = m.poll()
        self.assertEqual((b["state"], b["line"]), ("low-battery", "POWER: BATTERY LOW 12 %, 4 MIN"))
        pp.SimProvider.write(self.sim, source="mains", charge_pct=15, runtime_s=300)
        self.assertEqual(m.poll()["state"], "mains")

    def test_no_threshold_by_default(self):
        pp.SimProvider.write(self.sim, source="battery", charge_pct=3, runtime_s=10)
        self.assertEqual(self.mon().poll()["state"], "on-battery")     # only the UPS's own flag sets low

    def test_runtime_floor_is_the_callers(self):
        pp.SimProvider.write(self.sim, source="battery", charge_pct=40, runtime_s=100)
        self.assertEqual(self.mon(low_runtime_s=120).poll()["state"], "low-battery")
        self.assertEqual(self.mon(low_runtime_s=60).poll()["state"], "on-battery")
        pp.SimProvider.write(self.sim, source="battery", charge_pct=40)         # runtime not reported
        self.assertEqual(self.mon(low_runtime_s=120).poll()["state"], "on-battery")

    def test_battery_without_numbers(self):
        pp.SimProvider.write(self.sim, source="battery")
        self.assertEqual(self.mon().poll()["line"], "POWER: BATTERY")

    def test_three_failed_reads_make_unknown(self):
        m = self.mon()
        pp.SimProvider.write(self.sim, source="mains", charge_pct=100)
        self.assertEqual(m.poll()["state"], "mains")
        os.unlink(self.sim)
        self.assertEqual(m.poll()["state"], "mains")        # one and two keep the last good reading
        self.assertEqual(m.poll()["state"], "mains")
        b = m.poll()
        self.assertEqual((b["state"], b["line"]), ("unknown", "POWER: UNKNOWN"))
        self.assertIn("communication lost", b["faults"])
        pp.SimProvider.write(self.sim, source="battery", charge_pct=90, runtime_s=600)
        self.assertEqual(m.poll()["state"], "on-battery")    # a good read clears it

    def test_first_read_failing_is_unknown(self):
        self.assertEqual(self.mon().poll()["state"], "unknown")

    def test_source_unknown_is_unknown(self):
        pp.SimProvider.write(self.sim, source="unknown")
        self.assertEqual(self.mon().poll()["state"], "unknown")

    def test_faults_and_time_carried(self):
        pp.SimProvider.write(self.sim, source="mains", faults=["overload", "battery replace"])
        b = pp.PowerMonitor(pp.SimProvider(self.sim, clock=lambda: 42.0)).poll()
        self.assertEqual((b["faults"], b["at"]), (["overload", "battery replace"], 42.0))

    def test_status_file_round_trip(self):
        pp.SimProvider.write(self.sim, source="battery", charge_pct=60, runtime_s=900)
        b = self.mon().poll()
        path = os.path.join(self.dir, "status.json")
        pp.write_status(path, b)
        self.assertEqual(pp.read_status(path), b)
        self.assertEqual(sorted(os.listdir(self.dir)), ["sim.json", "status.json"])   # no temp file left

    def test_nothing_shuts_down(self):
        # The primitive holds no shutdown: the module names no power-off, reboot or systemctl call.
        with open(os.path.join(REPO, "tools", "power_primitive.py"), encoding="utf-8") as f:
            src = f.read()
        for word in ("systemctl", "poweroff", "subprocess", "os.system", "shutdown("):
            self.assertNotIn(word, src)


class TestCli(Base):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "power_primitive.py"), *args],
                              capture_output=True, text=True, timeout=30)

    def test_walk_passes(self):
        r = self.run_cli("walk", "--dir", self.dir)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("PASS"), 4)

    def test_status_none_and_sim(self):
        r = self.run_cli("status", "--none")
        self.assertEqual(json.loads(r.stdout)["line"], "POWER: NO UPS")
        pp.SimProvider.write(self.sim, source="mains")
        r = self.run_cli("status", "--sim", self.sim)
        self.assertEqual(json.loads(r.stdout)["state"], "mains")

    def test_walk_fails_on_a_wrong_reading(self):
        # A provider that reports mains whatever the file says must fail the walk: the check is not a rubber stamp.
        real = pp.SimProvider.read
        pp.SimProvider.read = lambda self: pp.Reading("mains", 100, 2400, at=1.0)
        try:
            fails = pp.walk(self.dir, out=lambda *_: None)
        finally:
            pp.SimProvider.read = real
        self.assertTrue(any(f.startswith("battery") for f in fails), fails)
        self.assertTrue(any(f.startswith("low") for f in fails), fails)


if __name__ == "__main__":
    unittest.main(verbosity=1)
