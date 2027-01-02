#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/scan_services_leg.py: choice 6's scan step, the pure parts: the verdicts on the scanner's own counts, the
choice of service, and the test candidates. The walks that need the message core (the kiosk's y, the core's worked
list and its services_on) have no test here: no hand-written stand-in answers for the core (owner ruling 2027-01-02).

  python3 -I tests/test_scan_services_leg.py

Views: the verdicts on the scanner's own per-service channel counts, and the choice of service.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)

import scan_services_leg as sl  # noqa: E402

SVC_A, SVC_B = "qaaa", "qbbb"


def view(services, plan="scan-1.plan", channels=None, state="scan", worked=None):
    return {"plan": plan, "state": state, "reachable": True, "why": "", "services": sorted(services),
            "channels": channels, "worked": worked or {s: True for s in services}}


class Views(unittest.TestCase):
    def test_a_service_off_whose_channels_the_scanner_still_counts_has_not_left(self):
        before = view([SVC_A, SVC_B], channels={SVC_A: 2, SVC_B: 1})
        self.assertEqual(sl.left(view([SVC_A], channels={SVC_A: 2}), SVC_B, before), [])
        self.assertIn(f"the scanner still counts 1 {SVC_B} channel(s)",
                      sl.left(view([SVC_A], channels={SVC_A: 2, SVC_B: 1}), SVC_B, before))
        self.assertIn(f"{SVC_A} left the scan too", sl.left(view([], channels={}), SVC_B, before))

    def test_rejoined_needs_the_same_channels_and_plan(self):
        self.assertEqual(sl.joined(view([SVC_A, SVC_B], channels={SVC_B: 3}), SVC_B, 3, "scan-1.plan"), [])
        self.assertIn(f"the scanner counts 2 {SVC_B} channel(s), not 3",
                      sl.joined(view([SVC_A, SVC_B], channels={SVC_B: 2}), SVC_B, 3))
        self.assertIn("the scanner runs scan-2.plan, not scan-1.plan as before",
                      sl.joined(view([SVC_A, SVC_B], plan="scan-2.plan"), SVC_B, None, "scan-1.plan"))
        self.assertIn(f"the scanner counts no {SVC_B} channel", sl.joined(view([SVC_B], channels={}), SVC_B, None))

    def test_the_pick(self):
        self.assertEqual(sl.pick(view([SVC_A, SVC_B]), {SVC_A, SVC_B}, SVC_A), (SVC_B, "off-on"))
        self.assertEqual(sl.pick(view([SVC_A, SVC_B]), {SVC_A, SVC_B}, "other"), (SVC_B, "off-on"))
        self.assertEqual(sl.pick(view([SVC_A], worked={SVC_A: True, SVC_B: True}), {SVC_A}, SVC_A), (SVC_B, "on-off"))
        svc, why = sl.pick(view([SVC_A], worked={SVC_A: True, SVC_B: False}), {SVC_A}, SVC_A)
        self.assertIsNone(svc)
        self.assertIn("none can leave the scan", why)

    def test_scan_view_reads_the_scanner_s_receiver_only(self):
        self.assertIsNone(sl.scan_view({"ok": True, "receivers": [], "services": {}}))
        v = sl.scan_view({"ok": True, "receivers": [{"driver": "ale-scan", "reachable": True, "scanner": {
            "plan": "p", "state": "scan", "services": [SVC_B, SVC_A], "service_channels": {SVC_A: 2, "x": True}}}],
            "services": {SVC_A: {"worked": True}, SVC_B: {"worked": False}}})
        self.assertEqual((v["services"], v["channels"], v["worked"]), ([SVC_A, SVC_B], {SVC_A: 2},
                                                                       {SVC_A: True, SVC_B: False}))
        with self.assertRaises(RuntimeError):
            sl.scan_view({"ok": False, "reason": "no"})


class Run(unittest.TestCase):
    class NoScanner:
        station = "gangleri"

        def scan_status(self):
            return {"ok": True, "receivers": [], "services": {}}

    def test_no_station_with_a_scanner_fails(self):
        lines = []
        rc = sl.run({st: self.NoScanner() for st in sl.PAIR}, SVC_A, out=lines.append)
        self.assertEqual(rc, 1, lines)
        self.assertIn("gangleri: not run: no receiver there is driven by ale-scan", lines)
        self.assertIn("FAIL no station had a scanner and two services to move: the scan was checked on none", lines)

    def test_step_lines(self):
        self.assertEqual([sl.step_line(n) for n in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


FIXTURES = os.path.join(HERE, "fixtures", "test-services", "plans")


class Candidates(unittest.TestCase):
    def test_no_wait_is_over_the_ordinary_cap_for_a_wwv_block(self):
        """#203 item 7: WWV_WAIT_S (1600 s) is gone, and wait_ready takes no cap of its own for a block."""
        self.assertFalse(hasattr(sl, "WWV_WAIT_S"))
        import inspect
        self.assertEqual(list(inspect.signature(sl.wait_ready).parameters), ["io", "cap_s", "sleep", "clock"])

    def test_the_candidates_are_the_template_s_three_made_receive_only(self):
        c = sl.test_candidates()
        self.assertEqual([x["name"] for x in c],
                         sorted(f[:-5] for f in os.listdir(os.path.join(FIXTURES, "services"))))
        for x in c:
            self.assertIn('"transmit": false', x["table"])
            self.assertTrue(x["body"].startswith("window "), x["name"])


if __name__ == "__main__":
    unittest.main()
