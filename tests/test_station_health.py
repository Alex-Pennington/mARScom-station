#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the host clock judgement of tools/station_health.py. chronyc is a stand-in.

  python3 -I tests/test_station_health.py
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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


@unittest.skipUnless(importlib.util.find_spec("content_check"), "needs the assembled tree: gale_rx.py imports it")
class StoreWarning(unittest.TestCase):
    """The disk warning names its own level and the level at which gale-rx pauses, from gale-rx.conf."""

    def warning(self, conf):
        import gale_rx
        disk = os.statvfs_result((4096, 4096, 10**7, 10**6, 4_000_000, 0, 0, 0, 0, 255))  # 16.4 GB free
        with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(__file__))) as d:
            with open(os.path.join(d, "gale-rx.conf"), "w", encoding="utf-8") as f:
                f.write(conf)
            with mock.patch.object(gale_rx, "private_dir", lambda *a: d), mock.patch.object(os.path, "ismount",
                    lambda p: True), mock.patch.object(os, "statvfs", lambda p: disk):
                return sh.store_problems("/invented", 25)[1][0]

    def test_it_names_both_levels(self):
        for conf, pause in (("", "10"), ("min-free-gb = 12.5\n", "12.5")):
            text = self.warning(conf)
            self.assertTrue(text.startswith("records store: 16.4 GB free"), text)
            self.assertIn("warning level of 25 GB", text)
            self.assertIn(f"Below {pause} GB no recording moves to it.", text)
            self.assertIn(f"Recording pauses when this computer's disk is below {pause} GB.", text)
        text = self.warning("not a setting\n")
        self.assertIn("which cannot be read now, no recording moves to it.", text)


if __name__ == "__main__":
    unittest.main()
