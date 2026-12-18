#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/tuner_primitive.py (the tuner primitive, #111): the provider contract on the simulator
provider and on the LDG provider over the LDG simulator, the RF-off refusals, the gate, idle, the recall,
the scan-plan check and the walks. Nothing keyed, no station.

  python3 -I tests/test_tuner_primitive.py
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_sim as sim  # noqa: E402
import ldg_tune_walk as tw  # noqa: E402
import tuner_primitive as tp  # noqa: E402

FAST = dict(reply=0.2, quiet=0.03, after_quiet=0.02, resync=0.01, read_tries=2, settle=0.005, settings=0.05,
            recall=0.05)
PLAN = [("A", 7102000), ("B", 10145500), ("C", 14109000)]


class Probe:
    def __init__(self, carrier):
        self.c = carrier

    def check(self):
        return (True, "test: keyed") if self.c.on() else (False, "test: not keyed")


class G:
    def __init__(self, u):
        self.unlocked = u


def ldg(**beh):
    carrier = sim.Carrier()
    line = sim.SimLine(**dict(dict(echo_sets=True), **beh))
    line.tuner.rf = carrier
    p = tp.LdgProvider({"port": "/dev/serial/by-id/x", "socket": None}, open_line=lambda: line,
                       probe=Probe(carrier), timing=lt.Timing(**FAST), port_check=lambda c: None,
                       holders_of=lambda p: ([], 0), daemon_up=lambda p: False)
    p.open()
    return p, line, carrier


class Contract:
    """What every provider answers the same way (mixed into one case per provider)."""

    def test_describe_has_every_field(self):
        d = self.p.describe()
        for k in ("kind", "ports", "ports_held", "has_memories", "recall_time_s", "tune_time_s", "needs_carrier",
                  "meters", "rf_on_w"):
            self.assertIn(k, d)
        self.assertIn(d["kind"], tp.KINDS)
        self.assertEqual(d["ports"], (1,))
        self.assertEqual(d["ports_held"], (2,), "tuning on the air antenna waits for the reconfigure")

    def test_select_port_one_is_read_back_and_two_is_refused(self):
        self.p.select_port(1)
        self.assertEqual(self.p.port_read_back(), 1)
        with self.assertRaises(tw.TargetRefused):
            self.p.select_port(2)
        self.assertEqual(self.p.port_read_back(), 1)

    def test_idle_facts(self):
        self.p.select_port(1)
        ok, detail = self.p.idle()
        self.assertTrue(ok, detail)
        self.assertEqual(set(self.p.idle_facts()), {"rf_off", "settled", "port"})

    def test_stop(self):
        self.assertEqual(self.p.stop(), {"stopped": True, "moving": False})

    def test_read_reports_rf_off(self):
        r = self.p.read()
        self.assertFalse(r["valid"])
        self.assertEqual(r["state"], "settled")


class SimCase(Contract, unittest.TestCase):
    def setUp(self):
        self.p = tp.SimProvider(memories={7102000: (3, 4, "hi")})

    def test_recall_applied_and_none(self):
        self.assertEqual(self.p.recall(7102000)["result"], "applied")
        self.assertEqual(self.p.recall(7103000)["result"], "none")

    def test_rf_on_refuses_every_relay_change(self):
        self.p.fwd_w = 5.0
        for fn in (self.p.bypass, lambda: self.p.recall(7102000), lambda: self.p.select_port(1)):
            with self.assertRaises(tw.TargetRefused):
                fn()
        self.assertFalse(self.p.idle()[0])

    def test_moving_refuses_and_is_not_idle(self):
        s = tp.SimProvider(memories={7102000: (1, 1, "lo")}, kind="external-stepper", moving_s=60.0)
        self.assertEqual(s.recall(7102000)["result"], "moving")
        self.assertFalse(s.idle()[0])
        with self.assertRaises(tw.TargetRefused):
            s.bypass()
        s.stop()
        self.assertTrue(s.idle()[0])

    def test_tune_needs_the_gate_and_never_opens_it(self):
        with self.assertRaises(tw.TargetRefused):
            self.p.tune(G(False), 5.0)
        self.p.fwd_w = 10.0
        g = G(True)
        self.assertTrue(self.p.tune(g, 5.0)["ok"])
        self.assertTrue(g.unlocked)  # the caller's gate, untouched


class LdgCase(Contract, unittest.TestCase):
    def setUp(self):
        self.p, self.line, self.carrier = ldg()
        self.addCleanup(self.p.close)

    def test_describe_is_unverified_until_a_recall_is_timed(self):
        self.assertIsNone(self.p.describe()["recall_time_s"]["max"])
        self.assertFalse(self.p.describe()["verified"])
        self.p.select_port(1)
        self.line.tuner.port_memories[1][lt.period_of(7102000)[0] << 8 | lt.period_of(7102000)[1]] = (5, 6, 1)
        r = self.p.recall(7102000)
        self.assertEqual((r["result"], r["L"], r["C"]), ("applied", 5, 6))
        d = self.p.describe()
        self.assertTrue(d["verified"])
        self.assertGreater(d["recall_time_s"]["max"], 0)

    def test_recall_none_moves_nothing(self):
        self.p.select_port(1)
        self.assertEqual(self.p.recall(7102000)["result"], "none")
        self.assertEqual(self.line.tuner.L, 0)
        self.assertEqual(self.p.describe()["recall_time_s"]["max"], None, "a none is not a timed recall")

    def test_recall_refused_with_rf_on(self):
        self.p.select_port(1)
        self.carrier.key(10.0, tone_s=5.0)
        with self.assertRaises(tw.TargetRefused):
            self.p.recall(7102000)
        sent = [c["cmd"] for c in self.line.tuner.commands if c["accepted"]]
        self.assertNotIn(lt.OPS["freq"], sent, "67 is not sent with RF on")
        self.carrier.release()

    def test_the_primitive_never_sends_ant2_or_the_standby_ops(self):
        self.assertFalse(tp.PROVIDER_OPS & lt.NEVER)
        self.assertNotIn(lt.OPS["ant2"], tp.PROVIDER_OPS)
        self.assertNotIn(lt.OPS["memory_tune"], tp.PROVIDER_OPS)
        line = tp.ProviderLine(sim.SimLine())
        with self.assertRaises(Exception):
            line.write(bytes([lt.SYNC, lt.OPS["ant2"], 0, 0]))

    def test_tune_gate_is_the_callers_and_shut_after(self):
        self.p.select_port(1)
        self.carrier.key(10.0, tone_s=2.0, tuned_ref_w=0.2, ref_w=3.0)
        r = self.p.tune(G(True), 1.0)
        self.assertTrue(r["ok"], r)
        self.assertFalse(self.p.tuner.gate.unlocked)
        self.carrier.release()


class ScanCheck(unittest.TestCase):
    def d(self, **kw):
        return tp.SimProvider(memories={hz: (1, 1, "lo") for _, hz in PLAN}, **kw).describe()

    def test_accepts_a_fast_tuner_with_every_match(self):
        self.assertEqual(tp.scan_check(self.d(), PLAN, 1.0, 0.1, lambda hz: True), (True, []))

    def test_refuses_a_slow_tuner(self):
        ok, why = tp.scan_check(self.d(recall_max_s=2.0), PLAN, 1.0, 0.1, lambda hz: True)
        self.assertFalse(ok)
        self.assertIn("Maximum Tune Time", why[0])

    def test_the_tune_order_counts(self):
        self.assertFalse(tp.scan_check(self.d(recall_max_s=0.95), PLAN, 1.0, 0.1, lambda hz: True)[0])
        self.assertTrue(tp.scan_check(self.d(recall_max_s=0.85), PLAN, 1.0, 0.1, lambda hz: True)[0])

    def test_refuses_an_unmatched_channel_and_says_why(self):
        ok, why = tp.scan_check(self.d(), PLAN, 1.0, 0.1, lambda hz: hz == 7102000)
        self.assertFalse(ok)
        self.assertIn("B, C", why[0])
        self.assertIn("never automatic", why[0])

    def test_unknown_match_counts_as_missing(self):
        self.assertFalse(tp.scan_check(self.d(), PLAN, 1.0, 0.1, lambda hz: None)[0])

    def test_fails_closed_on_unverified_and_on_no_tt(self):
        self.assertFalse(tp.scan_check(self.d(recall_max_s=None), PLAN, 1.0, 0.1, lambda hz: True)[0])
        self.assertFalse(tp.scan_check(self.d(), PLAN, None, 0.1, lambda hz: True)[0])
        self.assertFalse(tp.scan_check(self.d(), PLAN, 0, 0.1, lambda hz: True)[0])


class Walks(unittest.TestCase):
    def test_sim_walk_passes(self):
        lines = []
        self.assertEqual(tp.sim_walk(lines.append), 0, "\n".join(lines))

    def test_live_against_the_ldg_simulator(self):
        p, line, carrier = ldg()
        p.preflight = lambda: "sim"
        p.open = lambda: "open"

        class GK:
            def status(self, t=None):
                return {"ok": True, "keyed": False}
        lines = []
        self.assertEqual(tp.live(p, GK(), lines.append), 0, "\n".join(lines))
        self.assertTrue(any("select_port(2) refused" in x for x in lines))
        sent = {c["cmd"] for c in line.tuner.commands if c["accepted"]}
        self.assertFalse(sent & {lt.OPS["ant2"], lt.OPS["full_tune"], lt.OPS["memory_tune"]})

    def test_live_refuses_when_gale_key_says_keyed(self):
        class GK:
            def status(self, t=None):
                return {"ok": True, "keyed": True}
        p, _, _ = ldg()
        self.assertEqual(tp.live(p, GK(), lambda s: None), tp.EXIT_REFUSED)


if __name__ == "__main__":
    unittest.main()
