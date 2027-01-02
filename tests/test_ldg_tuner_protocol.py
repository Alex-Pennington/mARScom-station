#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/ldg_tuner_protocol.py (the RF path protocol, docs/ldg-tuner.md section 1).

  TMPDIR=.t python3 -I tests/test_ldg_tuner_protocol.py

Off air, one script, no prompts. Nothing opens a serial port or keys anything. The tuner is the
simulator (tools/ldg_tuner_sim.py) on a SimLine. The protocol's exit paths ran against a
hand-written message core; those tests are removed (Alex, 2027-01-02: no test may depend on a fake
core). What stays is the line's allow-list, the source rules, the walk verdicts and the S-meter maths.
"""
import ast
import os
import re
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOLS = os.path.join(REPO, "tools")
sys.path.insert(0, TOOLS)
sys.path.insert(0, HERE)

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_sim as sim  # noqa: E402
import ldg_tuner_walk as rw  # noqa: E402
import ldg_tune_walk as tw  # noqa: E402
import ldg_tuner_protocol as tp  # noqa: E402
import test_ldg_tune_walk as twt  # noqa: E402 - the tune walk's fakes of the core and gale-key

OPS = lt.OPS
CH = ("03DALE", "14BALE")
SECRET_CALL = twt.SECRET_CALL  # an ale-link LEVEL line's "from": never printed or recorded
QUIET = {1: 1, 2: 6}  # S-meter nibble by antenna port: the dummy load, and the antenna


def limits(**kw):
    return tp.Limits(**dict(dict(baseline_s=0.3, window_s=0.25, read_every_s=0.05, claim_wait_s=1.0,
                                 ant1_retry_s=0.5, tone_s=twt.TONE_S, read_at_s=(0.45, 1.0),
                                 abort_wait_s=0.8, status_timeout_s=0.3), **kw))


def _scratch_base():
    """The worktree's .t/tmp (or $TMPDIR when set), never the system temp folder."""
    base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t", "tmp")
    os.makedirs(base, exist_ok=True)
    return base


class Line(unittest.TestCase):
    """ANT2 (11) only in the receive-only step's switch; nothing that tunes, stores or keys."""

    def test_protocol_ops(self):
        self.assertEqual(tp.PROTOCOL_OPS, rw.WALK_OPS | {11})
        self.assertEqual(rw.WALK_OPS, {59, 64, 10, 57, 41, 60, 61, 62}, "the read-only walk is unchanged")
        self.assertFalse(tp.PROTOCOL_OPS & {5, 6, 46, 58, 63, 65, 66, 67, 44, 45, 40})

    def test_line_refuses_11_outside_the_switch_and_everything_else(self):
        for op in range(256):
            line = sim.SimLine()
            pl = tp.ProtocolLine(line)
            frame = bytes([lt.SYNC, op, 0, 0])
            if op in tp.PROTOCOL_OPS and op != 11:
                self.assertEqual(pl.write(frame), 4)
                continue
            with self.assertRaises(rw.WalkRefused, msg=op):
                pl.write(frame)
            self.assertEqual(line.tuner.commands, [], op)
        pl = tp.ProtocolLine(sim.SimLine())
        pl.ant2_open = True
        self.assertEqual(pl.write(bytes([lt.SYNC, 11, 0, 0])), 4)

    def test_select_2_closes_the_line_again(self):
        line = sim.SimLine(echo_sets=True)
        t = tp.TunerSide(lambda: line, twt.GkProbe(sim.Carrier()), lt.Timing(**twt.FAST))
        self.assertIn("ANT2 (11) confirmed", t.select(2))
        self.assertFalse(t.line.ant2_open)
        with self.assertRaises(lt.TunerError):
            t.tuner.antenna(2)  # the driver's own path: refused by the line
        self.assertIn("ANT1 (10) confirmed", t.select(1))
        silent = tp.TunerSide(lambda: sim.SimLine(), twt.GkProbe(sim.Carrier()), lt.Timing(**twt.FAST))
        with self.assertRaises(lt.TunerError):
            silent.select(1)  # no echo: not confirmed

    def test_source_sends_11_in_one_place_and_never_tunes(self):
        with open(os.path.join(TOOLS, "ldg_tuner_protocol.py"), encoding="utf-8") as f:
            src = f.read()
        code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
        self.assertEqual(len(re.findall(r'OPS\["ant2"\]', code)), 2, "PROTOCOL_OPS' name list and select only")
        for bad in ("full_tune", "memory_tune", "TxGate(True)", "tuner.tune(", "t.tune(", "Tuner.tune", "tx-unlocked", "input(", "scu17",
                    "SerialLine(conf[\"cat"):
            self.assertNotIn(bad, code, bad)
        tree = ast.parse(src)
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "TxGate":
                self.assertIsInstance(n.args[0], ast.Constant)
                self.assertIs(n.args[0].value, False)

    def test_walk_verdict(self):
        self.assertEqual(tp.walk_verdict(0, ""), "pass")
        self.assertEqual(tp.walk_verdict(2, "FAIL pre port free: x"), "refused")
        self.assertEqual(tp.walk_verdict(1, "FAIL 2 tuner safe state: RF state unknown (forward power not read: "
                                            "no reply); ant1 refused (refused-keyed); rx: nothing"), "hung")
        self.assertEqual(tp.walk_verdict(1, "FAIL 3 firmware version: no reply (timeout); rx: nothing"), "hung")
        self.assertEqual(tp.walk_verdict(1, "FAIL 4 SWR idle: forward 3.00 W: not idle, the tuner reads RF"),
                         "rf_on")
        self.assertEqual(tp.walk_verdict(1, "FAIL 1 radio unkeyed: gale-key says it is keyed"), "fail")
        self.assertEqual(tp.walk_verdict(1, "FAIL 2 tuner safe state: the tuner reports antenna 2"), "fail")

    def test_s_units(self):
        self.assertEqual([tp.s_units(n) for n in (0, 3, 9)], [0.0, 3.0, 9.0])
        self.assertAlmostEqual(tp.s_units(10), 9 + 10 / 6)
        self.assertEqual((tp.s_text(5), tp.s_text(11)), ("S5", "S9+20"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
