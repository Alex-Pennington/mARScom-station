#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the host clock judgement of tools/station_health.py. chronyc is a stand-in.

  python3 -I tests/test_station_health.py
"""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import station_health as sh  # noqa: E402

WWV = "no WWV clock fix: word times are from the host's clock"
ABSENT = "/nonexistent/wwv_live"


def chrony(stratum=2, offset=0.00001, delay=0.001, dispersion=0.001, leap="Normal", rc=0):
    line = f"C0000201,invented,{stratum},1.0,{offset},0.0,0.0,1.0,0.0,0.1,{delay},{dispersion},16.0,{leap}\n"
    return lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout=line if not rc else "", stderr="")


class HostClock(unittest.TestCase):
    def test_locked_clock_drops_the_warning(self):
        self.assertEqual(sh.host_clock([WWV, "other"], chrony(), ABSENT), ["other"])

    def test_bad_clock_warns(self):
        for run, word in ((chrony(leap="Not synchronised", stratum=0), "not synchronised"),
                          (chrony(offset=2.0), "error bound"), (chrony(dispersion=3.0), "error bound"),
                          (chrony(rc=1), "does not answer")):
            out = sh.host_clock([WWV], run, ABSENT)
            self.assertEqual(len(out), 1)
            self.assertIn(word, out[0])
            self.assertNotIn("WWV", out[0])

    def test_no_chronyc(self):
        def missing(*a, **k):
            raise FileNotFoundError
        self.assertIn("does not answer", sh.host_clock([WWV], missing, ABSENT)[0])

    def test_wwv_program_keeps_the_warning(self):
        self.assertEqual(sh.host_clock([WWV], chrony(), sys.executable), [WWV])

    def test_nothing_to_judge(self):
        def never(*a, **k):
            raise AssertionError("chronyc was asked")
        self.assertEqual(sh.host_clock(["other"], never, ABSENT), ["other"])


if __name__ == "__main__":
    unittest.main()
