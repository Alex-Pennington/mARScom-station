#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/idle_cpu_leg.py's wait logic, on a scripted station and a fake clock.

  python3 -I tests/test_idle_cpu_leg.py

No station is reached: FakeStation plays the remote probe's lines (activity polls and samples), the core's
notice and the kiosk's screen, and each poll advances the fake clock by POLL_S.
"""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import idle_cpu_leg as leg  # noqa: E402

HOLD, CLEAR = 180.0, 120.0
QUIET = {"activity": []}
DECODE = {"activity": ["batch_decode"]}
VOID = {"sample": 1, "notice": {"process": None, "candidate": None, "high_s": 0, "low_s": 0},
        "activities": ["batch_decode"]}


def high(s, process=None):
    return {"sample": 1, "notice": {"process": process, "candidate": [leg.PROBE, "session-1.scope"],
                                    "high_s": s, "low_s": 0}, "activities": []}


def low(s, process=None):
    return {"sample": 1, "notice": {"process": process, "candidate": None, "high_s": 0, "low_s": s},
            "activities": []}


class FakeStation:
    """script: a list of poll results, each (lines, core process, notice on screen). The last repeats."""

    station = "gangleri"

    def __init__(self, script):
        self.name, self.shown = None, False
        self.script, self.t, self.events = list(script), 0.0, []

    def start(self):
        return HOLD, CLEAR

    def close(self):
        pass

    def clock(self):
        return self.t

    def poll(self):
        self.t += leg.POLL_S
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        self.lines, self.name, self.shown = step
        return list(self.lines)

    def core(self):
        return self.name

    def screen(self):
        return leg.NOTICE if self.shown else "MAIN"

    def begin(self):
        self.events.append(("begin", self.t))

    def stop(self):
        self.events.append(("stop", self.t))

    def on_kiosk(self, fn):
        return fn()


def quiet_for(seconds):
    return [([QUIET], None, False)] * int(seconds / leg.POLL_S + 1)


def raise_and_clear():
    return ([([high(60)], None, False), ([high(120)], None, False), ([high(180, leg.PROBE)], leg.PROBE, True),
             ([low(60, leg.PROBE)], leg.PROBE, True), ([low(120)], None, False)])


class Leg(unittest.TestCase):
    def run_leg(self, script):
        st = FakeStation(script)
        notes = []
        leg.measure(st, HOLD, CLEAR, clock=st.clock, out=notes.append)
        return st, notes

    def run_existing_notice(self, script):
        st = FakeStation(script)
        st.name, st.shown = "other", True
        stdout, stderr = io.StringIO(), io.StringIO()
        measure = leg.measure
        with (mock.patch.object(leg.aw, "RT_PAIR", [st.station]), mock.patch.object(leg.aw, "StationIO") as station,
              mock.patch("station_read.install_of", return_value={}),
              mock.patch.object(leg, "StationLink", return_value=st),
              mock.patch.object(leg, "measure", side_effect=lambda *args: measure(*args, clock=st.clock)),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            station.return_value.api.return_value = {"ok": True, "idle_cpu": {"sampled_at": 1, "process": "other"}}
            rc = leg.main()
        self.assertEqual(stderr.getvalue(), "")
        return st, rc, stdout.getvalue()

    def test_existing_notice_waits_for_clear_rule_before_probe(self):
        held = low(60, "other")
        held["activities"] = ["batch_decode"]
        before = [([low(60, "other")], "other", True), ([held, DECODE], "other", True)]
        before += [([QUIET, low(60)], None, False)] * 70
        before += [([QUIET, low(CLEAR)], None, False)]
        st, rc, output = self.run_existing_notice(before + quiet_for(leg.QUIET_S) + raise_and_clear())
        self.assertEqual(rc, 0, output)
        self.assertEqual([event for event, _ in st.events], ["begin", "stop"])
        self.assertGreaterEqual(st.events[0][1], len(before) * leg.POLL_S)
        self.assertIn("PASS gangleri: notice cleared", output)

    def test_existing_notice_never_clears_is_not_measured(self):
        st, rc, output = self.run_existing_notice([([QUIET, low(60, "other")], "other", True)])
        self.assertEqual(rc, 2, output)
        self.assertIn("NOT MEASURED gangleri: existing CPU notice", output)
        self.assertEqual(st.t, leg.QUIET_WAIT_S)
        self.assertEqual(st.events, [])

    def test_kiosk_still_showing_after_quiet_waits_without_spending_attempts(self):
        window = [([QUIET, low(CLEAR)], None, True)] * len(quiet_for(leg.QUIET_S))
        before = window * leg.ATTEMPTS + quiet_for(leg.QUIET_S)[:-1] + [([QUIET, low(CLEAR)], None, False)]
        st, _ = self.run_leg(before + raise_and_clear())
        self.assertEqual(st.events[0], ("begin", len(before) * leg.POLL_S))

    def test_quiet_window_found_then_raise_and_clear_pass(self):
        st, notes = self.run_leg([([DECODE], None, False)] * 40 + quiet_for(leg.QUIET_S) + raise_and_clear())
        self.assertEqual([e for e, _ in st.events], ["begin", "stop"])
        begin = st.events[0][1]
        self.assertGreaterEqual(begin, 40 * leg.POLL_S + leg.QUIET_S)
        self.assertTrue(any(n.startswith("PASS gangleri: notice named the probe") for n in notes), notes)
        self.assertTrue(any(n.startswith("PASS gangleri: notice cleared") for n in notes), notes)

    def test_progress_names_the_activity_at_least_once_a_minute(self):
        st, notes = self.run_leg([([DECODE], None, False)] * 200 + quiet_for(leg.QUIET_S) + raise_and_clear())
        waits = [n for n in notes if "waiting for a quiet window" in n]
        self.assertGreaterEqual(len(waits), int(200 * leg.POLL_S / leg.PROGRESS_S) - 1)
        self.assertIn("gangleri: waiting for a quiet window: batch decode in progress, 1 min so far", waits)

    def test_a_short_quiet_gap_does_not_start_the_probe(self):
        gap = quiet_for(leg.QUIET_S - 10)
        st, _ = self.run_leg(gap + [([DECODE], None, False)] + quiet_for(leg.QUIET_S) + raise_and_clear())
        self.assertGreaterEqual(st.events[0][1], len(gap) * leg.POLL_S + leg.QUIET_S)

    def test_missing_activity_evidence_is_not_quiet(self):
        with self.assertRaises(leg.NotMeasured) as caught:
            self.run_leg([([{"activity": None}], None, False)])
        self.assertIn("activity evidence missing", str(caught.exception))

    def test_a_voided_hold_stops_the_probe_and_retries_after_quiet(self):
        st, notes = self.run_leg(quiet_for(leg.QUIET_S) + [([high(60)], None, False), ([VOID], None, False)]
                                 + quiet_for(leg.QUIET_S) + raise_and_clear())
        self.assertEqual([e for e, _ in st.events], ["begin", "stop", "begin", "stop"])
        self.assertTrue(any("batch decode in a sampled interval: the sampler did not count it toward the hold" in n
                            for n in notes), notes)

    def test_no_quiet_window_is_not_measured_not_failed(self):
        with self.assertRaises(leg.NotMeasured) as caught:
            self.run_leg([([DECODE], None, False)])
        self.assertEqual(str(caught.exception),
                         f"no {leg.QUIET_S} s quiet window within 90 min: batch decode in progress")

    def test_activity_voiding_every_try_is_not_measured(self):
        try_once = quiet_for(leg.QUIET_S) + [([VOID], None, False)]
        with self.assertRaises(leg.NotMeasured) as caught:
            self.run_leg(try_once * leg.ATTEMPTS + quiet_for(leg.QUIET_S) + raise_and_clear())
        self.assertIn(f"all {leg.ATTEMPTS} tries", str(caught.exception))

    def test_a_clear_by_activity_does_not_count_and_the_try_is_retried(self):
        dropped = [([high(60)], None, False), ([high(180, leg.PROBE)], leg.PROBE, True), ([VOID], None, False)]
        st, notes = self.run_leg(quiet_for(leg.QUIET_S) + dropped + quiet_for(leg.QUIET_S) + raise_and_clear())
        self.assertEqual([e for e, _ in st.events], ["begin", "stop", "begin", "stop"])
        self.assertTrue(any("dropped the notice without the clear rule" in n for n in notes), notes)

    def test_activity_while_the_notice_shows_holds_it_and_extends_the_clear_wait(self):
        held = {"sample": 1, "notice": {"process": leg.PROBE, "candidate": None, "high_s": 0, "low_s": 60},
                "activities": ["batch_decode"]}
        after = ([([high(180, leg.PROBE)], leg.PROBE, True), ([low(60, leg.PROBE)], leg.PROBE, True)]
                 + [([held], leg.PROBE, True)] + [([], leg.PROBE, True)] * 59     # one sampler minute each
                 + [([held], leg.PROBE, True)] + [([], leg.PROBE, True)] * 59
                 + [([held], leg.PROBE, True)] + [([], leg.PROBE, True)] * 59
                 + [([low(120)], None, False)])
        st, notes = self.run_leg(quiet_for(leg.QUIET_S) + after)
        self.assertEqual([e for e, _ in st.events], ["begin", "stop"])          # no retry
        self.assertEqual(sum("the notice holds and the clear count pauses at 60 of 120 s" in n for n in notes), 3)
        self.assertTrue(any(n.startswith("PASS gangleri: notice cleared") for n in notes), notes)

    def test_a_notice_held_past_the_bound_is_not_measured(self):
        held = {"sample": 1, "notice": {"process": leg.PROBE, "candidate": None, "high_s": 0, "low_s": 0},
                "activities": ["batch_decode"]}
        with self.assertRaises(leg.NotMeasured) as caught:
            self.run_leg(quiet_for(leg.QUIET_S) + [([high(180, leg.PROBE)], leg.PROBE, True),
                                                   ([held], leg.PROBE, True)])
        self.assertIn("activity held the notice", str(caught.exception))

    def test_a_clear_counts_only_from_the_clear_rule(self):
        # the core and screen show no notice, but the sampler's last state has not met clear_s: keep waiting
        early = [([high(180, leg.PROBE)], leg.PROBE, True), ([low(60)], None, False), ([], None, False),
                 ([low(120)], None, False)]
        st, notes = self.run_leg(quiet_for(leg.QUIET_S) + early)
        cleared = [n for n in notes if n.startswith("PASS gangleri: notice cleared")]
        self.assertEqual(len(cleared), 1)
        self.assertGreaterEqual(float(cleared[0].split(" in ")[1].split()[0]), 3 * leg.POLL_S)

    def test_a_probe_that_never_counts_high_fails(self):
        with self.assertRaises(RuntimeError) as caught:
            self.run_leg(quiet_for(leg.QUIET_S) + [([low(60)], None, False)])
        self.assertIn("the notice did not appear on the kiosk", str(caught.exception))

    def test_an_unrelated_notice_fails(self):
        with self.assertRaises(RuntimeError) as caught:
            self.run_leg(quiet_for(leg.QUIET_S) + [([high(60)], "other", False)])
        self.assertIn("unrelated", str(caught.exception))

    def test_recording_move_alone_is_quiet(self):
        st, _ = self.run_leg(quiet_for(leg.QUIET_S)[:-1] + [([{"activity": ["recording_move"]}], None, False)]
                             + raise_and_clear())
        self.assertEqual(st.events[0][0], "begin")


if __name__ == "__main__":
    unittest.main()
