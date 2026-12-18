#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/ldg_tuner.py (the LDG AT-200PC driver and daemon) against
tools/ldg_tuner_sim.py.

  python3 -I tests/test_ldg_tuner.py

No serial port is opened and no device is touched: the tuner is the in-process simulator, the
keyed probe reads a fake /proc and /sys built under $TMPDIR, and the port checks read fake by-id
links. Frequencies are round test values, not anyone's channel.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_sim as sim  # noqa: E402

OPS = lt.OPS
FAST = dict(reply=0.2, quiet=0.03, after_quiet=0.02, recall=0.06, memory_tune=0.3, full_tune=0.3, resync=0.01,
            bypass_wait=0.3, read_tries=2, settle=0.005)
TEST_HZ = 7_000_000


class FixedProbe:
    def __init__(self, keyed=False, why="test"):
        self.keyed, self.why, self.calls = keyed, why, 0

    def check(self):
        self.calls += 1
        return self.keyed, self.why


def make(keyed=False, unlocked=False, probe=None, memories=None, **beh):
    line = sim.SimLine(**beh)
    t = lt.Tuner(line, probe or FixedProbe(keyed), lt.TxGate(unlocked), lt.Timing(**FAST),
                 memories=memories)
    return t, line


def cmds(line, since=0, accepted=True):
    return [c["cmd"] for c in line.tuner.commands[since:] if c["accepted"] or not accepted]


def ops(*names):
    """The command numbers of names, in order (ldg_tuner.OPS)."""
    return [OPS[n] for n in names]


def without_reads(seq):
    """The command sequence with the rule 2 forward-power reads (60) taken out."""
    return [c for c in seq if c != OPS["fwd"]]


class Frames(unittest.TestCase):
    def test_every_allowed_command_builds_and_others_are_refused(self):
        for op, rule in lt.ALLOWED.items():
            p = (5, 0) if rule == "0-127" else (0x05, 0xB6) if rule == "period" else (0, 0)
            self.assertEqual(lt.check_command(op, *p), bytes([0xA5, op, *p]))
        for op in sorted(lt.NEVER) + [0, 1, 99, 255]:
            with self.assertRaises(lt.Refused) as cm:
                lt.check_command(op)
            self.assertEqual(cm.exception.code, "refused-opcode")

    def test_parameters_are_checked(self):
        bad = [(OPS["set_l"], 128, 0), (OPS["set_c"], 0, 1), (OPS["bypass"], 1, 0), (OPS["version"], 0, 1),
               (OPS["freq"], 0, 0), (OPS["set_l"], -1, 0), (OPS["set_l"], 256, 0), (OPS["set_l"], True, 0)]
        for op, a, b in bad:
            with self.assertRaises(lt.Refused, msg=(op, a, b)):
                lt.check_command(op, a, b)

    def test_tables_are_the_manuals_decimal_numbers(self):
        """The AT-200PC operating manual, pp. 13-18, lists every command and reply in decimal (its
        own example sends 67 as 0x43); MARS-ALE 2019's ldg.h defines the same numbers."""
        self.assertEqual(dict(lt.OPS), {
            "version": 41, "bypass": 57, "auto_on": 58, "auto_off": 59, "memory_tune": 5,
            "full_tune": 6, "store": 46, "swr_threshold_1_5": 52, "fwd": 60, "ref": 61,
            "swr": 62, "live_on": 63, "live_off": 64, "set_l": 65, "set_c": 66, "hi_z": 8,
            "lo_z": 9, "ant1": 10, "ant2": 11, "freq": 67, "standby": 44, "active": 45,
            "settings": 40})  # 40: "Update setting data" (manual p. 14)
        self.assertEqual(dict(lt.REPLY), {
            "woken": 0, "L": 1, "C": 2, "hilo": 3, "antenna": 4, "fwd": 5, "swr": 6, "freq": 7,
            "tune_ok": 9, "tune_fail": 10, "version": 11, "clear_done": 12, "standby": 13, "active": 14,
            "store": 15, "threshold": 16, "auto": 17, "ref": 18, "live": 19})
        self.assertEqual(OPS["freq"], 0x43)  # the manual's example: "sent as: 0x43 0x05 0x9F"
        self.assertEqual(len(set(lt.OPS.values())), len(lt.OPS))
        self.assertEqual(len(set(lt.REPLY.values())), len(lt.REPLY))

    def test_the_benchs_first_answer_reads_as_auto_status(self):
        """Gangleri's bench, 2026-12-03: 59 (auto tune off), sent as 0x3B, was answered with type
        0x11. In the manual's decimal table that is 17, auto status."""
        self.assertEqual(OPS["auto_off"], 0x3B)
        self.assertEqual(lt.REPLY_NAMES[0x11], "auto")
        self.assertEqual(lt.parse_reply(bytes([0xA5, 0x11, 0, 0])), (17, 0, 0))

    def test_a_command_number_is_never_read_as_a_reply(self):
        """Commands and replies share numbers (11 is ant2 and the version reply): the parser
        reads 11 as the version reply, and a command number that is no reply is malformed."""
        self.assertEqual(lt.REPLY_NAMES[11], "version")
        self.assertEqual(lt.OP_NAMES[11], "ant2")
        self.assertEqual(lt.parse_reply(bytes([0xA5, 11, 1, 2])), (11, 1, 2))
        with self.assertRaises(lt.Malformed):
            lt.parse_reply(bytes([0xA5, OPS["version"], 0, 0]))  # 41 is a command, not a reply

    def test_simulator_uses_the_same_table(self):
        self.assertEqual([sim.C_AUTO_OFF, sim.C_LIVE_OFF, sim.C_VERSION, sim.C_ANT1, sim.C_ANT2],
                         ops("auto_off", "live_off", "version", "ant1", "ant2"))
        self.assertEqual((sim.R_VERSION, sim.R_ANT, sim.R_TUNE_FAIL, sim.R_WOKEN), (11, 4, 10, 0))

    def test_antenna_reply_is_0_for_port_1_and_1_for_port_2(self):
        """Manual p. 17: "0 indicates port 1, 1 indicates port 2". Anything else is malformed."""
        self.assertEqual(dict(lt.ANTENNA_PORT), {0: 1, 1: 2})
        self.assertEqual(lt.parse_reply(bytes([0xA5, 4, 0, 0])), (4, 0, 0))
        self.assertEqual(lt.parse_reply(bytes([0xA5, 4, 1, 0])), (4, 1, 0))
        for p1 in (2, 3, 255):
            with self.assertRaises(lt.Malformed, msg=p1):
                lt.parse_reply(bytes([0xA5, 4, p1, 0]))
        t, _ = make()
        t._note(4, 0, 0)
        self.assertEqual(t.state["relays"]["antenna"], 1)
        t._note(4, 1, 0)
        self.assertEqual(t.state["relays"]["antenna"], 2)

    def test_simulator_antenna_mapping_cannot_select_ant2_for_ant1(self):
        """10 selects port 1 and 11 port 2, and the echo carries 0 and 1. The hex readings of those
        numbers (0x10, 0x11, decimal 16 and 17) are no command: the driver refuses them and the
        simulator's antenna does not move."""
        for cmd, port, p1 in ((OPS["ant1"], 1, 0), (OPS["ant2"], 2, 1)):
            tu = sim.SimTuner(echo_sets=True)
            tu.antenna = 2 if port == 1 else 1
            self.assertEqual([f[:3] for f in tu.handle(cmd, 0, 0) if f[0] == sim.R_ANT], [(4, p1, 0)])
            self.assertEqual(tu.antenna, port)
        self.assertEqual((OPS["ant1"], OPS["ant2"]), (10, 11))
        for op in (0x10, 0x11):
            with self.assertRaises(lt.Refused):
                lt.check_command(op)
            tu = sim.SimTuner(echo_sets=True)
            tu.handle(op, 0, 0)
            self.assertEqual(tu.antenna, 1)
        t, line = make(echo_sets=True)
        t.antenna(1)
        self.assertEqual(line.tuner.antenna, 1)
        self.assertNotIn(OPS["ant2"], cmds(line))
        self.assertEqual(t.state["relays"]["antenna"], 1)

    def test_never_list_holds_auto_on_and_live_on(self):
        self.assertIn(OPS["auto_on"], lt.NEVER)
        self.assertIn(OPS["live_on"], lt.NEVER)
        self.assertIn(OPS["standby"], lt.NEVER)
        self.assertIn(OPS["active"], lt.NEVER)
        self.assertFalse(lt.NEVER & set(lt.ALLOWED))

    def test_parse_reply_validates(self):
        self.assertEqual(lt.parse_reply(bytes([0xA5, 1, 127, 0])), (1, 127, 0))
        for f in (b"\xa5\x01\x80\x00", b"\x5a\x01\x00\x00", b"\xa5\x77\x00\x00", b"\xa5\x03\x02\x00",
                  b"\xa5\x04\x02\x00", b"\xa5\x0a\x03\x00", b"\xa5\x09\x01\x00", b"\xa5\x01\x00",
                  b"\xa5\x10\x07\x00", b"\xa5\x11\x02\x00", b"\xa5\x13\x02\x00", b"\xa5\x14\x00\x00"):
            with self.assertRaises(lt.Malformed, msg=f):
                lt.parse_reply(f)

    def test_period(self):
        self.assertEqual(lt.period_of(14_000_000), (1463 >> 8, 1463 & 0xFF))
        for hz in (1_799_999, 54_000_001, 7_000_000.0, "7000000", True):
            with self.assertRaises(lt.Refused):
                lt.period_of(hz)

    def test_swr_from_fwd_ref(self):
        self.assertIsNone(lt.swr_from_fwd_ref(0, 0))
        self.assertEqual(lt.swr_from_fwd_ref(10000, 0), 1.0)
        self.assertEqual(lt.swr_from_fwd_ref(10000, 1111), 2.0)


class RtsPulse(unittest.TestCase):
    def test_every_command_is_preceded_by_the_pulse(self):
        t, line = make()
        t.start()
        t.poll()
        t.set_relays(10, 20, "hi")
        self.assertGreaterEqual(len(line.tuner.commands), 10)
        for c in line.tuner.commands:
            self.assertTrue(c["accepted"], c)
            self.assertGreaterEqual(c["rts_high_s"], 0.003, c)
            self.assertGreaterEqual(c["rts_low_s"], 0.001, c)
            self.assertLess(c["rts_high_s"], 0.05, c)
            self.assertLess(c["rts_low_s"], 0.05, c)

    def test_edges_alternate_high_low_write(self):
        t, line = make()
        t.version()
        kinds = [(e[1], e[2] if e[1] == "rts" else None) for e in line.events]
        self.assertEqual(kinds[:3], [("rts", True), ("rts", False), ("write", None)])
        writes = [e for e in line.events if e[1] == "write"]
        self.assertTrue(all(len(w[2]) == 4 for w in writes))

    def test_without_the_pulse_the_simulator_ignores_the_command(self):
        line = sim.SimLine()
        line.write(bytes([0xA5, OPS["version"], 0, 0]))
        self.assertFalse(line.tuner.commands[0]["accepted"])
        self.assertEqual(line.read(4, 0.05), b"")
        line.set_rts(True)
        time.sleep(0.0005)
        line.set_rts(False)
        time.sleep(0.002)
        line.write(bytes([0xA5, OPS["version"], 0, 0]))
        self.assertFalse(line.tuner.commands[1]["accepted"], "a 0.5 ms high is too short")


class Wake(unittest.TestCase):
    """The wake before each command and the settle after it. The manual (p. 13): RTS asserted 3 ms,
    de-asserted 1 ms, before each command. The MARS-ALE app note (2006): the tuner acts on one
    command, then sleeps again. MARS-ALE 2019 pulses 5 ms and 2 ms and waits 20 ms after a write."""

    def test_pulse_is_5_ms_high_then_2_ms_low(self):
        self.assertEqual((lt.RTS_HIGH_S, lt.RTS_LOW_S), (0.005, 0.002))
        t, line = make()
        t.start()
        for c in line.tuner.commands:
            self.assertGreaterEqual(c["rts_high_s"], 0.005, c)
            self.assertGreaterEqual(c["rts_low_s"], 0.002, c)

    def test_settle_defaults_to_50_ms_and_is_configurable(self):
        self.assertEqual(lt.Timing().settle, 0.05)
        self.assertEqual(lt.Timing(settle=0.2).settle, 0.2)

    def test_each_send_is_pulse_write_settle(self):
        """Every command: RTS up, 5 ms, RTS down, 2 ms, the frame, then the settle, in that order."""
        calls = []
        line = sim.SimLine(require_rts_pulse=False)
        real = (line.set_rts, line.write)
        line.set_rts = lambda lv: (calls.append(("rts", lv)), real[0](lv))[1]
        line.write = lambda d: (calls.append(("write", d[1])), real[1](d))[1]
        t = lt.Tuner(line, FixedProbe(False), lt.TxGate(False), lt.Timing(**dict(FAST, settle=0.07)),
                     sleep=lambda s: calls.append(("sleep", s)))
        t._send(OPS["version"])
        t._send(OPS["auto_off"])
        one = lambda op: [("rts", True), ("sleep", 0.005), ("rts", False), ("sleep", 0.002), ("write", op),
                          ("sleep", 0.07)]
        self.assertEqual(calls, one(OPS["version"]) + one(OPS["auto_off"]))

    def test_every_command_gets_its_own_wake(self):
        """Exactly one RTS rising edge between consecutive writes, for the whole start and a poll."""
        t, line = make()
        t.start()
        t.poll()
        rises, writes = 0, 0
        for _, kind, v in line.events:
            if kind == "rts" and v:
                rises += 1
            elif kind == "write":
                writes += 1
                self.assertEqual(rises, 1, "one wake per command")
                rises = 0
        self.assertEqual(writes, 6)  # 59, 64, 41, then 60, 61, 62

    def test_settle_spaces_the_commands(self):
        """From one write to the next pulse: at least the settle."""
        t, line = make(**{})
        t.t.settle = 0.04
        t.start()
        ev = line.events
        for i, (at, kind, _) in enumerate(ev):
            if kind == "write":
                nxt = next((e for e in ev[i + 1:] if e[1] == "rts" and e[2]), None)
                if nxt:
                    self.assertGreaterEqual(nxt[0] - at, 0.04)

    def test_a_busy_tuner_misses_a_wake_without_the_settle_and_sees_it_with(self):
        """The simulator ignores a pulse that starts within busy_s of the last accepted command."""
        t, line = make(busy_s=0.03)
        t.t.settle = 0.0
        t.start()  # 64 has no reply, so nothing here notices that the tuner never saw it
        self.assertEqual(line.tuner.commands[1]["cmd"], OPS["live_off"])
        self.assertTrue(line.tuner.commands[1].get("missed_wake"), line.tuner.commands[1])
        self.assertTrue(line.tuner.live, "live updates are still on: 64 was missed")
        t, line = make(busy_s=0.03)
        t.t.settle = 0.05
        self.assertEqual(t.start(), [1, 2])
        self.assertTrue(all(c["accepted"] for c in line.tuner.commands))
        self.assertTrue(line.tuner.live is False and line.tuner.auto is False)

    def test_woken_reply_is_never_an_answer(self):
        """Reply 0 ("sent to indicate AT200PC has woken up", manual p. 17) ahead of each answer is
        dropped and not counted; a tuner that sends only reply 0 has not answered."""
        counts = []
        for wake in (False, True):
            t, line = make(announce_wake=wake)
            self.assertEqual(t.start(), [1, 2])
            t.poll()
            counts.append((t.state["stray_frames"], t.state["live_frames_discarded"]))
        self.assertEqual(counts[0], counts[1], "reply 0 changes no count")
        self.assertEqual(counts[1][0], 0)
        t, line = make()
        real = line.tuner.handle
        line.tuner.handle = lambda c, a, b: [(sim.R_WOKEN, 0, 0, 0)] if c == OPS["version"] else real(c, a, b)
        with self.assertRaises(lt.Timeout):
            t.version()
        self.assertIsNone(t.state["version"])

    def test_status_replies_to_59_and_64_are_read_and_not_taken_for_answers(self):
        """The bench answered 59 with reply 17 (auto status, 0 = off)."""
        t, line = make(status_replies=True)
        self.assertEqual(t.start(), [1, 2])
        self.assertEqual(t.poll()["fwd_w"], 0.0)
        self.assertEqual(lt.parse_reply(bytes([0xA5, 17, 0, 0])), (17, 0, 0))
        self.assertEqual(lt.parse_reply(bytes([0xA5, 19, 0, 0])), (19, 0, 0))


class Commands(unittest.TestCase):
    def test_start_sends_59_then_64_then_41(self):
        t, line = make()
        self.assertEqual(t.start(), [1, 2])
        self.assertEqual(cmds(line)[:3], ops("auto_off", "live_off", "version"))
        self.assertFalse(line.tuner.auto)
        self.assertFalse(line.tuner.live)
        self.assertEqual(t.state["auto_tune"], "off-sent")
        self.assertEqual(t.state["live"], "off-sent")

    def test_version(self):
        t, line = make()
        line.tuner.version = (3, 7)
        self.assertEqual(t.version(), [3, 7])

    def test_poll_reads_60_61_62(self):
        t, line = make()
        line.tuner.fwd_cw, line.tuner.ref_cw, line.tuner.swr_raw = 0, 0, (1, 50)
        m = t.poll()
        self.assertEqual(cmds(line), ops("fwd", "ref", "swr"))
        self.assertEqual(m["swr_raw"], [1, 50])
        self.assertEqual(m["fwd_w"], 0)

    def test_poll_converts_centiwatts(self):
        t, line = make()
        line.tuner.fwd_cw, line.tuner.ref_cw = 2500, 100
        m = t.poll()
        self.assertEqual((m["fwd_w"], m["ref_w"]), (25.0, 1.0))
        self.assertEqual(m["swr_from_fwd_ref"], 1.5)

    def test_bypass(self):
        t, line = make()
        line.tuner.bypass, line.tuner.L = False, 40
        t.bypass()
        self.assertEqual(without_reads(cmds(line)), ops("bypass"))
        self.assertTrue(line.tuner.bypass)
        self.assertTrue(t.state["relays"]["bypass"])

    def test_antenna(self):
        t, line = make()
        t.antenna(2)
        t.antenna(1)
        self.assertEqual(without_reads(cmds(line)), ops("ant2", "ant1"))
        self.assertEqual(line.tuner.antenna, 1)
        for bad in (0, 3, "1", True):
            with self.assertRaises(lt.Refused):
                t.antenna(bad)

    def test_set(self):
        t, line = make()
        t.set_relays(12, 99, "lo")
        self.assertEqual(without_reads(cmds(line)), ops("set_l", "set_c", "lo_z"))
        self.assertEqual((line.tuner.L, line.tuner.C, line.tuner.hilo), (12, 99, 0))
        self.assertEqual([c["p1"] for c in line.tuner.commands if c["cmd"] in ops("set_l", "set_c")], [12, 99])
        t.set_relays(0, 127, "hi")
        self.assertEqual(line.tuner.hilo, 1)
        for bad in ((128, 0, "hi"), (0, -1, "hi"), (0, 0, "HI"), (1.0, 0, "hi")):
            with self.assertRaises(lt.Refused):
                t.set_relays(*bad)

    def test_set_with_echoes(self):
        t, line = make(echo_sets=True)
        t.set_relays(5, 6, "hi")
        t.antenna(2)
        r = t.state["relays"]
        self.assertEqual((r["L"], r["C"], r["hilo"], r["antenna"]), (5, 6, "hi", 2))

    def test_store(self):
        t, line = make()
        self.assertEqual(t.store(), {"stored": True})
        self.assertEqual(cmds(line), ops("store"))
        self.assertEqual(line.tuner.stored, 1)

    def test_recall_from_the_tuner_memory(self):
        t, line = make()
        p = lt.period_of(TEST_HZ)
        line.tuner.memories[p[0] << 8 | p[1]] = (30, 40, 0)
        r = t.recall(TEST_HZ)
        self.assertEqual(r, {"source": "tuner", "applied": True, "L": 30, "C": 40, "hilo": "lo"})
        self.assertEqual(without_reads(cmds(line)), ops("freq", "set_l", "set_c", "lo_z"))
        f = [c for c in line.tuner.commands if c["cmd"] == OPS["freq"]][0]
        self.assertEqual((f["p1"], f["p2"]), p)
        self.assertEqual((line.tuner.L, line.tuner.C, line.tuner.hilo), (30, 40, 0))

    def test_recall_when_67_switches_relays_itself(self):
        t, line = make(recall_applies=True)
        p = lt.period_of(TEST_HZ)
        line.tuner.memories[p[0] << 8 | p[1]] = (31, 41, 1)
        self.assertEqual(t.recall(TEST_HZ)["source"], "tuner")
        self.assertEqual((line.tuner.L, line.tuner.C, line.tuner.hilo), (31, 41, 1))

    def test_recall_from_the_memories_table(self):
        mem = {(TEST_HZ, 2): {"name": "t", "freq_hz": TEST_HZ, "L": 7, "C": 8, "hilo": "hi", "antenna": 2}}
        t, line = make(memories=mem)
        r = t.recall(TEST_HZ)
        self.assertEqual(r["source"], "memories")
        # No port sent since open: the entry's port is selected first, then its L and C.
        self.assertEqual(without_reads(cmds(line)), ops("freq", "ant2", "set_l", "set_c", "hi_z"))

    def test_recall_from_the_memories_table_uses_the_port_the_tuner_is_on(self):
        mem = {(TEST_HZ, 1): {"freq_hz": TEST_HZ, "L": 1, "C": 2, "hilo": "lo", "antenna": 1},
               (TEST_HZ, 2): {"freq_hz": TEST_HZ, "L": 7, "C": 8, "hilo": "hi", "antenna": 2}}
        t, line = make(memories=mem)
        t.antenna(2)
        n = len(line.tuner.commands)
        self.assertEqual(t.recall(TEST_HZ)["L"], 7)
        self.assertEqual(without_reads(cmds(line, n)), ops("freq", "set_l", "set_c", "hi_z"))  # no port switch
        t.antenna(1)
        self.assertEqual(t.recall(TEST_HZ)["L"], 1)

    def test_recall_with_no_memory_changes_nothing(self):
        t, line = make()
        self.assertEqual(t.recall(TEST_HZ), {"source": "none", "applied": False})
        self.assertEqual(without_reads(cmds(line)), ops("freq"))

    def test_recall_tolerates_msb_lsb_order_as_a_switch(self):
        t, line = make(byte_order="lsb")
        line.tuner.fwd_cw = 0x0102
        # what an LSB-first unit reads as, if MSB is assumed
        self.assertEqual(t._read_value(OPS["fwd"], lt.REPLY["fwd"]), 0x0201)


class Rules(unittest.TestCase):
    # rule 1
    def test_rule1_auto_tune_off_first_at_every_start(self):
        for _ in range(2):
            t, line = make()
            line.tuner.auto = True
            t.start()
            self.assertEqual(cmds(line)[0], OPS["auto_off"])
            self.assertFalse(line.tuner.auto)

    def test_rule1_auto_on_cannot_be_sent(self):
        t, _ = make()
        with self.assertRaises(lt.Refused):
            t._send(OPS["auto_on"])

    # rule 2
    def test_rule2_relays_refused_while_keyed(self):
        for op in (lambda t: t.bypass(), lambda t: t.antenna(1), lambda t: t.set_relays(1, 2, "hi"),
                   lambda t: t.recall(TEST_HZ)):
            t, line = make(keyed=True)
            with self.assertRaises(lt.Refused) as cm:
                op(t)
            self.assertEqual(cm.exception.code, "refused-keyed")
            self.assertFalse(set(cmds(line)) & lt.RELAY_OPS, cmds(line))

    def test_rule2_relays_refused_while_the_tuner_reads_rf(self):
        t, line = make()
        line.tuner.fwd_cw = 500
        with self.assertRaises(lt.Refused) as cm:
            t.set_relays(1, 2, "hi")
        self.assertEqual(cm.exception.code, "refused-keyed")
        self.assertIn("forward power", str(cm.exception))
        self.assertEqual(cmds(line), ops("fwd"))

    def test_rule2_limit_is_one_watt(self):
        # Alex 2026-12-03: 1.00 W, up from 0.1 W (bench noise read 0.12 W reflected, unkeyed).
        self.assertEqual(lt.RF_ON_CW, 100)

    def test_rule2_just_under_one_watt_is_idle(self):
        t, line = make()
        line.tuner.fwd_cw = 99
        t.set_relays(1, 2, "hi")
        self.assertEqual(without_reads(cmds(line)), ops("set_l", "set_c", "hi_z"))
        self.assertEqual(line.tuner.L, 1)

    def test_rule2_refuses_at_one_watt_forward(self):
        t, line = make()
        line.tuner.fwd_cw = 100
        with self.assertRaises(lt.Refused) as cm:
            t.set_relays(1, 2, "hi")
        self.assertEqual(cm.exception.code, "refused-keyed")
        self.assertIn("forward power (1.00 W)", str(cm.exception))
        self.assertEqual(cmds(line), ops("fwd"))

    def test_rule2_rf_state_unknown_is_refused(self):
        t, line = make(reply_mode="silent")
        with self.assertRaises(lt.Refused) as cm:
            t.bypass()
        self.assertEqual(cm.exception.code, "refused-keyed")
        self.assertNotIn(OPS["bypass"], cmds(line, accepted=False))

    def test_rule2_probe_rechecked_before_each_relay_command(self):
        class Flip:
            def __init__(self):
                self.n = 0

            def check(self):
                self.n += 1
                return (self.n >= 2), "keyed from the second check"
        probe = Flip()
        t, line = make(probe=probe)
        with self.assertRaises(lt.Refused):
            t.set_relays(1, 2, "hi")
        self.assertEqual(without_reads(cmds(line)), ops("set_l"))  # set_c not sent: the probe said keyed
        self.assertEqual(probe.n, 2)

    def test_rule2_reads_and_store_are_allowed_while_keyed(self):
        t, line = make(keyed=True)
        t.start()
        t.poll()
        t.store()
        self.assertEqual(cmds(line), ops("auto_off", "live_off", "version", "fwd", "ref", "swr", "store"))

    # rule 3
    def test_rule3_tune_refused_while_tx_locked(self):
        for kind in ("memory", "full"):
            t, line = make(unlocked=False)
            with self.assertRaises(lt.Refused) as cm:
                t.tune(kind)
            self.assertEqual(cm.exception.code, "refused-tx-locked")
            self.assertEqual(cmds(line, accepted=False), [])

    def test_rule3_tune_opcodes_never_leave_send_unarmed(self):
        t, line = make(unlocked=True)
        for op in (OPS["memory_tune"], OPS["full_tune"]):
            with self.assertRaises(lt.Refused):
                t._send(op)
        self.assertEqual(cmds(line, accepted=False), [])

    def test_rule3_gate_defaults_shut(self):
        self.assertFalse(lt.TxGate().unlocked)
        self.assertFalse(lt.TxGate("yes").unlocked)
        self.assertFalse(lt.TxGate(1).unlocked)
        self.assertEqual(lt.load_conf(None)["tx-unlocked"], "no")

    def test_rule3_tune_ok_with_gate_open(self):
        for kind, op in (("memory", OPS["memory_tune"]), ("full", OPS["full_tune"])):
            t, line = make(unlocked=True)
            r = t.tune(kind)
            self.assertTrue(r["ok"])
            self.assertEqual(cmds(line), [OPS["fwd"], op])  # the 25 W check reads forward power first

    def test_tune_without_bypass_on_fail_sends_no_57(self):
        """The tune walk's call: a failed tune leaves 57 to the caller, after the unkey."""
        for res, why in (("no_rf", "no-rf"), ("rf_lost", "rf-lost"), ("above", "above-threshold"),
                         ("timeout", "timeout")):
            t, line = make(unlocked=True, tune_result=res)
            r = t.tune("full", bypass_on_fail=False)
            self.assertEqual((r["ok"], r["reason"]), (False, why))
            self.assertNotIn("bypass", r)
            self.assertNotIn(OPS["bypass"], cmds(line), res)

    def test_settings_read_40(self):
        t, line = make(echo_sets=True)
        t.antenna(1)
        got = t.settings()
        self.assertEqual(cmds(line)[-1], OPS["settings"])
        self.assertEqual(got, {"L": 0, "C": 0, "hilo": "hi", "antenna_ports": [1]})
        self.assertNotIn(OPS["settings"], lt.RELAY_OPS)
        t, line = make(antenna_report="port2_on_settings")
        self.assertEqual(t.settings()["antenna_ports"], [2])
        t, line = make(settings_replies=False)
        self.assertEqual(t.settings(), {"L": None, "C": None, "hilo": None, "antenna_ports": []})

    def test_settings_is_40_a_read_with_no_parameters(self):
        self.assertEqual(OPS["settings"], 40)
        self.assertEqual(lt.check_command(40), bytes([0xA5, 40, 0, 0]))
        with self.assertRaises(lt.Refused):
            lt.check_command(40, 1)

    def test_swr_from_reply_is_the_manuals_formula(self):
        """Manual p. 17: parameter 2 is 256 * rho^2; SWR = (1 + rho) / (1 - rho)."""
        self.assertEqual(lt.swr_from_reply(0, 0), 1.0)
        self.assertEqual(lt.swr_from_reply(0, 64), 3.0)  # rho 0.5
        self.assertEqual(lt.swr_from_reply(0, 16), 1.67)  # rho 0.25
        self.assertEqual(lt.swr_from_reply(99, 16), 1.67)  # parameter 1 is unused
        self.assertEqual(lt.swr_from_reply(0, 255), round((1 + (255 / 256) ** 0.5) / (1 - (255 / 256) ** 0.5), 2))
        t, line = make()
        line.tuner.swr_raw = (0, 64)
        self.assertEqual(t.poll()["swr"], 3.0)

    def test_min_tune_w(self):
        self.assertEqual(lt.MIN_TUNE_W, 5)
        self.assertLess(lt.RF_ON_CW, lt.MIN_TUNE_W * 100)
        self.assertLess(lt.MIN_TUNE_W, lt.MAX_TUNE_W)

    def test_sim_carrier_timeline(self):
        t, line = make(unlocked=True, tune_delay_s=0.05)
        c = sim.Carrier()
        line.tuner.rf = c
        self.assertEqual(t.tune("full", bypass_on_fail=False)["reason"], "no-rf")  # no carrier
        c.key(20.0, ref_w=0.8, tone_s=1.0)
        self.assertEqual(t._read_value(OPS["fwd"], lt.REPLY["fwd"]), 2000)
        self.assertEqual(t._read_value(OPS["ref"], lt.REPLY["ref"]), 80)
        self.assertEqual(t.poll()["swr_raw"], [0, 10])  # 256 * 0.8 / 20
        self.assertTrue(t.tune("full", bypass_on_fail=False)["ok"])
        c.unkey()
        self.assertEqual(t._read_value(OPS["fwd"], lt.REPLY["fwd"]), 0)
        c.key(20.0, tone_s=0.1)
        line.tuner.b["tune_delay_s"] = 0.5  # longer than the carrier
        self.assertEqual(t.tune("full", bypass_on_fail=False)["reason"], "rf-lost")
        c.stuck = True
        c.key(20.0, tone_s=30)
        c.unkey()
        self.assertTrue(c.on())
        c.release()
        self.assertFalse(c.on())

    # rule 5
    def test_rule5_failed_tune_sends_bypass_and_says_why(self):
        for res, why in (("no_rf", "no-rf"), ("rf_lost", "rf-lost"), ("above", "above-threshold"),
                         ("timeout", "timeout")):
            t, line = make(unlocked=True, tune_result=res)
            line.tuner.bypass = False
            r = t.tune("full")
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], why)
            self.assertEqual(r["bypass"], "sent")
            self.assertEqual(without_reads(cmds(line)), ops("full_tune", "bypass"))
            self.assertTrue(line.tuner.bypass)

    def test_rule5_bypass_after_fail_waits_for_rf_off_then_reports(self):
        t, line = make(unlocked=True, keyed=True, tune_result="no_rf")
        r = t.tune("memory")
        self.assertTrue(r["bypass"].startswith("refused:"), r)
        self.assertNotIn(OPS["bypass"], cmds(line))

    # rule 6
    def test_rule6_live_off_and_live_frames_discarded(self):
        t, line = make(ignore_live_off=True)
        t.start()
        line.tuner.swr_raw = (1, 1)
        self.assertEqual(t.version(), [1, 2])
        t.poll()
        self.assertGreater(t.state["live_frames_discarded"], 0)
        self.assertNotIn(OPS["live_on"], cmds(line))

    def test_rule6_live_on_cannot_be_sent(self):
        t, _ = make()
        with self.assertRaises(lt.Refused):
            t._send(OPS["live_on"])


class MalformedReplies(unittest.TestCase):
    def check_fails(self, mode, exc=(lt.Timeout, lt.Malformed)):
        t, line = make(reply_mode=mode)
        with self.assertRaises(exc):
            t.version()
        self.assertEqual(cmds(line).count(OPS["version"]), FAST["read_tries"], "retried")

    def test_silent(self):
        self.check_fails("silent", lt.Timeout)

    def test_inverted_levels(self):
        t, line = make(reply_mode="inverted")
        with self.assertRaises((lt.Timeout, lt.Malformed)) as cm:
            t.version()
        self.assertIn("levels", str(cm.exception))

    def test_truncated(self):
        self.check_fails("truncated", lt.Malformed)

    def test_truncated_then_live_frames_is_misalignment_not_a_value(self):
        t, line = make(reply_mode="truncated")  # live still on: A5 11 01 then A5 05 00 ...
        with self.assertRaises(lt.Malformed):
            t.version()

    def test_garbage_after_a_reply_is_misalignment(self):
        t, line = make(reply_mode="garbage_prefix")  # live on: garbage ahead of each live frame
        with self.assertRaises(lt.Malformed) as cm:
            t.version()
        self.assertIn("misaligned", str(cm.exception))

    def test_bad_sync(self):
        self.check_fails("bad_sync")

    def test_bad_type(self):
        self.check_fails("bad_type", lt.Malformed)

    def test_garbage_ahead_of_a_frame_is_skipped(self):
        t, line = make(reply_mode="garbage_prefix")
        self.assertEqual(t.start(), [1, 2])  # live off first: garbage after a reply is misalignment
        self.assertEqual(t.version(), [1, 2])
        self.assertGreater(t.state["stray_frames"], 0)

    def test_out_of_range_value(self):
        t, line = make(reply_mode="out_of_range")
        p = lt.period_of(TEST_HZ)
        line.tuner.memories[p[0] << 8 | p[1]] = (30, 40, 0)
        with self.assertRaises(lt.Malformed):
            t.recall(TEST_HZ)

    def test_tune_malformed_reply_bypasses(self):
        t, line = make(unlocked=True)
        enc = line.tuner.encode
        # Only the tune's own reply is malformed: the forward-power read before it is answered.
        tune_replies = (lt.REPLY["tune_ok"], lt.REPLY["tune_fail"])
        line.tuner.encode = lambda ty, a, b: bytes([0xA5, 0x77, a, b]) if ty in tune_replies else enc(ty, a, b)
        r = t.tune("full")
        self.assertEqual(r["reason"], "malformed-reply")
        self.assertIn(OPS["full_tune"], cmds(line))

    def test_tune_refused_when_power_cannot_be_read(self):
        t, line = make(unlocked=True, reply_mode="bad_type")
        with self.assertRaises(lt.Refused) as cm:
            t.tune("full")
        self.assertEqual(cm.exception.code, "refused-power")
        self.assertNotIn(OPS["full_tune"], cmds(line, accepted=False))


class Fixture(unittest.TestCase):
    """A fake /proc, /sys and /dev/serial/by-id under $TMPDIR."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ldg-tuner-test-", dir=os.path.realpath(tempfile.gettempdir()))
        self.proc = os.path.join(self.d, "proc")
        self.sysfs = os.path.join(self.d, "sys")
        self.byid = os.path.join(self.d, "by-id") + "/"
        self.bypath = os.path.join(self.d, "by-path") + "/"
        self.dev = os.path.join(self.d, "dev")
        for p in (self.proc, self.sysfs, self.byid, self.bypath, self.dev):
            os.makedirs(p)
        self.rx_argv = ["/usr/bin/python3", "-I", "/opt/x/rx-sched/gale_rx.py", "run"]
        self.cat = self.usb_tty("ttyUSB0", "10c4", "ea70", "00", "ABCD1234",
                                "usb-Silicon_Labs_CP2105_Dual_USB_to_UART_Bridge_Controller_ABCD1234-if00-port0")
        self.locks("")

    def tearDown(self):
        os.chmod(self.d, 0o700)
        for root, dirs, _ in os.walk(self.d):
            for x in dirs:
                os.chmod(os.path.join(root, x), 0o700)
        shutil.rmtree(self.d)

    def usb_tty(self, tty, vid, pid, ifnum, serial, name, links=None):
        """A USB serial tty in the fake sysfs and /dev, linked as links + name (by-id by default).
        serial None: the device has no serial attribute, as an adapter with no USB serial."""
        usb = os.path.join(self.sysfs, "devices", f"usb-{tty}")
        intf = os.path.join(usb, f"{tty}-intf")
        os.makedirs(intf)
        for k, v in (("idVendor", vid), ("idProduct", pid), ("serial", serial)):
            if v is None:
                continue
            with open(os.path.join(usb, k), "w") as f:
                f.write(v + "\n")
        with open(os.path.join(intf, "bInterfaceNumber"), "w") as f:
            f.write(ifnum + "\n")
        os.makedirs(os.path.join(self.sysfs, "class", "tty", tty))
        os.symlink(intf, os.path.join(self.sysfs, "class", "tty", tty, "device"))
        node = os.path.join(self.dev, tty)
        open(node, "w").close()
        link = (links or self.byid) + name
        os.symlink(node, link)
        return link

    def locks(self, text):
        with open(os.path.join(self.proc, "locks"), "w") as f:
            f.write(text)

    def lock_line(self, pid, path=None, waiter=False):
        st = os.stat(path or self.cat)
        dev = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
        return f"1: {'-> ' if waiter else ''}FLOCK  ADVISORY  WRITE {pid} {dev} 0 EOF\n"

    def process(self, pid, argv, comm=None):
        d = os.path.join(self.proc, str(pid))
        os.makedirs(d)
        with open(os.path.join(d, "cmdline"), "wb") as f:
            f.write(b"\0".join(a.encode() for a in argv) + (b"\0" if argv else b""))
        with open(os.path.join(d, "comm"), "w") as f:
            f.write((comm or (os.path.basename(argv[0]) if argv else "kthread"))[:15] + "\n")
        return d

    gale_key = {"ok": True, "service": "gale-key", "keyed": False}  # gale-key's status reply

    def probe(self, cat=None):
        return lt.KeyedProbe(cat or self.cat, self.rx_argv, proc=self.proc, sysfs=self.sysfs, by_id=self.byid,
                             own_pid=1, ask=lambda: self.gale_key)


class GaleKeyStatus(unittest.TestCase):
    """gale_key_status over a real Unix socket in a scratch directory: gale-key's own protocol."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ldgk.")
        self.addCleanup(shutil.rmtree, self.d)
        self.path = os.path.join(self.d, "k.sock")

    def serve(self, reply, delay=0.0):
        import socket
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        srv.listen(1)
        got = []

        def run():
            c, _ = srv.accept()
            got.append(c.recv(4096))
            time.sleep(delay)
            try:
                c.sendall(reply)
            except OSError:
                pass
            c.close()
            srv.close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return got, t

    def test_reads_the_status(self):
        got, t = self.serve(b'{"ok": true, "keyed": false}\n')
        self.assertEqual(lt.gale_key_status(self.path), {"ok": True, "keyed": False})
        t.join(2)
        self.assertEqual(json.loads(got[0]), {"cmd": "status"})

    def test_no_service_garbled_or_slow_is_none(self):
        self.assertIsNone(lt.gale_key_status(self.path))  # no socket
        _, t = self.serve(b"not json\n")
        self.assertIsNone(lt.gale_key_status(self.path))
        t.join(2)
        os.unlink(self.path)
        _, t = self.serve(b'{"keyed": false}\n', delay=0.6)  # busy keying: no answer in time
        self.assertIsNone(lt.gale_key_status(self.path, timeout=0.2))
        t.join(2)

    def test_probe_uses_the_configured_socket(self):
        got, t = self.serve(b'{"ok": true, "keyed": true}\n')
        p = lt.KeyedProbe("/nowhere", gale_key_socket=self.path)
        self.assertEqual(p.ask(), {"ok": True, "keyed": True})
        t.join(2)


class Probe(Fixture):
    def test_free_port_no_gale_key_is_not_keyed(self):
        self.process(100, ["/usr/bin/bash"])
        self.process(101, [])
        self.assertEqual(self.probe().check()[0], False)

    def test_held_by_gale_rx_is_not_keyed(self):
        self.process(200, self.rx_argv)
        self.locks(self.lock_line(999, path=__file__) + self.lock_line(200))
        keyed, why = self.probe().check()
        self.assertFalse(keyed, why)
        self.assertIn("gale-rx", why)

    def test_held_by_gale_rx_with_another_path_is_keyed(self):
        self.process(200, ["/usr/bin/python3", "-I", "/somewhere/gale_rx.py", "run"])
        self.locks(self.lock_line(200))
        self.assertTrue(self.probe().check()[0])

    def test_held_by_gale_rx_decode_is_keyed(self):
        self.process(200, self.rx_argv[:3] + ["decode", "x.wav"])
        self.locks(self.lock_line(200))
        self.assertTrue(self.probe().check()[0])

    def test_held_by_gale_key_is_keyed(self):
        self.process(300, ["/usr/bin/python3", "-I", "/opt/x/tools/gale_key.py", "--dummy-load", "--wav", "a"])
        self.locks(self.lock_line(300))
        self.assertTrue(self.probe().check()[0])

    def test_held_by_unknown_program_is_keyed(self):
        self.process(301, ["/usr/bin/rigctld"])
        self.locks(self.lock_line(301))
        keyed, why = self.probe().check()
        self.assertTrue(keyed)
        self.assertIn("other than gale-rx", why)

    def test_holder_gone_or_unidentifiable_is_keyed(self):
        self.locks(self.lock_line(4242))
        self.assertTrue(self.probe().check()[0])
        self.locks(self.lock_line(-1))
        self.assertTrue(self.probe().check()[0])

    def test_waiter_counts_as_holder(self):
        self.process(200, self.rx_argv)
        self.process(301, ["/usr/bin/rigctld"])
        self.locks(self.lock_line(200) + self.lock_line(301, waiter=True))
        self.assertTrue(self.probe().check()[0])

    def test_gale_key_watchdog_alive_without_lock_is_keyed(self):
        self.process(400, ["gale-key-watchdog", "-I", "-c", "x", "--watchdog"], comm="gale-key-watchdog")
        self.assertTrue(self.probe().check()[0])

    def test_gale_key_service_alive_and_not_keyed_is_not_keyed(self):
        """gale-key is a long-running service: its process alone is not a key."""
        self.process(403, ["/usr/bin/python3", "-I", "/usr/local/lib/greybeard-ale/gale_key.py", "--serve"])
        self.process(404, ["/usr/bin/python3", "/opt/x/gale_key.py", "--status"])
        keyed, why = self.probe().check()
        self.assertFalse(keyed, why)

    def test_gale_key_service_says_keyed_is_keyed(self):
        self.gale_key = dict(self.gale_key, keyed=True)
        keyed, why = self.probe().check()
        self.assertTrue(keyed)
        self.assertIn("says it is keyed", why)

    def test_gale_key_service_silent_or_unclear_is_keyed(self):
        """Fail safe: no answer, or an answer that does not say keyed false."""
        for st in (None, {}, {"ok": True}, {"keyed": None}, {"keyed": "false"}, {"keyed": 0}, ["keyed", False]):
            self.gale_key = st
            keyed, why = self.probe().check()
            self.assertTrue(keyed, st)
            self.assertIn("treated as keyed", why)

    def test_gale_key_watchdog_by_comm_alone_is_keyed(self):
        self.process(402, ["/usr/bin/python3", "-I", "-c", "x"], comm="gale-key-watchdog")  # comm: 15 chars
        with open(os.path.join(self.proc, "402", "comm")) as f:
            self.assertEqual(f.read().strip(), "gale-key-watchd")
        self.assertTrue(self.probe().check()[0])

    def test_gale_key_keyed_while_gale_rx_holds_is_keyed(self):
        self.process(200, self.rx_argv)
        self.locks(self.lock_line(200))
        self.assertFalse(self.probe().check()[0])
        self.gale_key = dict(self.gale_key, keyed=True)
        self.assertTrue(self.probe().check()[0])

    def test_unreadable_locks_is_keyed(self):
        os.unlink(os.path.join(self.proc, "locks"))
        keyed, why = self.probe().check()
        self.assertTrue(keyed)
        self.assertIn("/proc/locks", why)

    def test_unparseable_locks_line_is_keyed(self):
        self.locks("1: FLOCK something odd\n")
        self.assertTrue(self.probe().check()[0])

    def test_unreadable_process_is_keyed(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        d = self.process(500, ["/usr/bin/bash"])
        os.chmod(os.path.join(d, "cmdline"), 0)
        self.assertTrue(self.probe().check()[0])

    def test_wrong_cat_port_is_keyed(self):
        other = self.usb_tty("ttyUSB1", "0403", "6001", "00", "ZZZZ9999", "usb-FTDI_FT232R_ZZZZ9999-if00-port0")
        for p in (None, "", "/dev/ttyUSB0", other, self.byid + "usb-Silicon_Labs_CP2105_x-if01-port0"):
            self.assertTrue(self.probe(cat=p).check()[0] if p else
                            lt.KeyedProbe(p, proc=self.proc, sysfs=self.sysfs, by_id=self.byid).check()[0], p)

    def fixed_probe(self, target):
        link = os.path.join(self.dev, "scu17-cat")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(target, link)
        return lt.KeyedProbe(link, self.rx_argv, proc=self.proc, sysfs=self.sysfs, by_id=self.byid, own_pid=1,
                             ask=lambda: self.gale_key, dev=self.dev)

    def test_fixed_name_scu17_cat_is_accepted(self):
        """/dev/scu17-cat (tools/udev/99-greybeard-scu17-ports.rules) is the CAT port by its fixed name."""
        keyed, why = self.fixed_probe(os.path.join(self.dev, "ttyUSB0")).check()
        self.assertFalse(keyed, why)
        self.gale_key = dict(self.gale_key, keyed=True)
        self.assertTrue(self.fixed_probe(os.path.join(self.dev, "ttyUSB0")).check()[0])

    def test_fixed_name_on_the_ptt_interface_is_keyed(self):
        self.usb_tty("ttyUSB1", "10c4", "ea70", "01", "ABCD1234",
                     "usb-Silicon_Labs_CP2105_Dual_USB_to_UART_Bridge_Controller_ABCD1234-if01-port0")
        keyed, why = self.fixed_probe(os.path.join(self.dev, "ttyUSB1")).check()
        self.assertTrue(keyed)
        self.assertIn("interface 00", why)

    def test_fixed_name_elsewhere_is_not_accepted(self):
        p = lt.KeyedProbe("/elsewhere/scu17-cat", self.rx_argv, proc=self.proc, sysfs=self.sysfs, by_id=self.byid,
                          own_pid=1, ask=lambda: self.gale_key, dev=self.dev)
        self.assertTrue(p.check()[0])

    def test_missing_cat_port_is_keyed(self):
        os.unlink(os.path.join(self.dev, "ttyUSB0"))
        self.assertTrue(self.probe().check()[0])

    def test_probe_never_opens_the_cat_port(self):
        os.chmod(os.path.join(self.dev, "ttyUSB0"), 0)  # an open would fail; stat does not
        self.assertFalse(self.probe().check()[0])
        import builtins
        real, opened = builtins.open, []

        def spy(path, *a, **k):
            opened.append(os.path.realpath(path) if isinstance(path, str) else path)
            return real(path, *a, **k)
        builtins.open = spy
        try:
            self.probe().check()
        finally:
            builtins.open = real
        self.assertNotIn(os.path.realpath(self.cat), opened)
        self.assertTrue(all(p.startswith(self.d) for p in opened if isinstance(p, str)))


class Port(Fixture):
    def setUp(self):
        super().setUp()
        self.port = self.usb_tty("ttyUSB2", "0403", "6001", "00", "TUNR0001", "usb-FTDI_FT232R_USB_UART_TUNR0001-if00-port0")

    def check(self, path=None, v="0403", p="6001", s="TUNR0001"):
        return lt.check_tuner_port(path or self.port, v, p, s, by_id=self.byid, sysfs=self.sysfs,
                                   dev_re=self.dev + r"/tty(USB|ACM)[0-9]+", need_chr=False,
                                   by_path=self.bypath)

    # An adapter with no USB serial (a PL2303, 067b:2303) is pinned by its physical USB socket.
    BYPATH_NAME = "pci-0000:00:14.0-usb-0:2:1.0-port0"

    def no_serial_adapter(self, tty="ttyUSB3", vid="067b", pid="2303", serial=None, name=BYPATH_NAME):
        return self.usb_tty(tty, vid, pid, "00", serial, name, links=self.bypath)

    def test_by_path_without_a_serial_is_accepted(self):
        port = self.no_serial_adapter()
        for s in (None, ""):
            self.assertEqual(self.check(port, "067b", "2303", s), port)

    def test_by_path_resolving_to_acm_is_accepted(self):
        port = self.no_serial_adapter(tty="ttyACM0")
        self.assertEqual(self.check(port, "067b", "2303", None), port)

    def test_by_path_when_sysfs_shows_a_serial_is_refused(self):
        port = self.no_serial_adapter(serial="PLSER001")
        with self.assertRaises(lt.Refused) as cm:
            self.check(port, "067b", "2303", None)
        self.assertEqual(cm.exception.code, "no-port")
        self.assertIn("pin its port by serial", str(cm.exception))

    def test_by_path_with_a_serial_configured_follows_the_serial_rule(self):
        port = self.no_serial_adapter(serial="PLSER001")
        self.assertEqual(self.check(port, "067b", "2303", "PLSER001"), port)
        with self.assertRaises(lt.Refused):
            self.check(port, "067b", "2303", "OTHER999")
        bare = self.no_serial_adapter(tty="ttyUSB4", name="pci-0000:00:14.0-usb-0:3:1.0-port0")
        with self.assertRaises(lt.Refused):  # a serial configured, and sysfs shows none
            self.check(bare, "067b", "2303", "PLSER001")

    def test_by_path_resolving_to_the_scu17_is_refused(self):
        for tty, ifnum in (("ttyUSB0", "00"), ("ttyUSB1", "01")):
            if tty == "ttyUSB1":
                self.usb_tty("ttyUSB1", "10c4", "ea70", "01", None, "scu17-if01")
            link = self.bypath + f"pci-0000:00:14.0-usb-0:1:1.{ifnum}-port0"
            os.symlink(os.path.join(self.dev, tty), link)
            # Whatever the configuration says: the PL2303's ids, or the SCU-17's own.
            for v, p, s in (("067b", "2303", None), ("10c4", "ea70", None), ("10c4", "ea70", "ABCD1234")):
                with self.assertRaises(lt.Refused, msg=(tty, v, p, s)) as cm:
                    self.check(link, v, p, s)
                self.assertEqual(cm.exception.code, "no-port")
                self.assertIn("SCU-17", str(cm.exception))

    def test_by_id_without_a_serial_is_refused(self):
        for s in (None, ""):
            with self.assertRaises(lt.Refused) as cm:
                self.check(self.port, "0403", "6001", s)
            self.assertEqual(cm.exception.code, "no-port")
            self.assertIn("usb-serial is not set", str(cm.exception))

    def test_by_path_vendor_or_product_mismatch_is_refused(self):
        port = self.no_serial_adapter()
        for v, p in (("0403", "6001"), ("067b", "23a3"), ("0404", "2303")):
            with self.assertRaises(lt.Refused, msg=(v, p)) as cm:
                self.check(port, v, p, None)
            self.assertEqual(cm.exception.code, "no-port")

    def test_by_path_keeps_the_other_refusals(self):
        port = self.no_serial_adapter()
        for path in ("/dev/ttyUSB3", os.path.join(self.dev, "ttyUSB3"), self.bypath, self.bypath + "a/b"):
            with self.assertRaises(lt.Refused, msg=path):
                self.check(path, "067b", "2303", None)
        elsewhere = self.bypath + "pci-0000:00:14.0-usb-0:4:1.0-port0"
        os.symlink(os.path.join(self.d, "not-a-tty"), elsewhere)
        with self.assertRaises(lt.Refused):
            self.check(elsewhere, "067b", "2303", None)
        with self.assertRaises(lt.Refused) as cm:  # the real character-device check, on by default
            lt.check_tuner_port(port, "067b", "2303", None, by_id=self.byid, sysfs=self.sysfs,
                                dev_re=self.dev + r"/tty(USB|ACM)[0-9]+", by_path=self.bypath)
        self.assertIn("not a character device", str(cm.exception))

    def test_conf_without_usb_serial_loads(self):
        conf = os.path.join(self.d, "ldg-tuner.conf")
        with open(conf, "w") as f:
            f.write(f"port = {self.BYPATH_NAME}\nusb-vendor = 067b\nusb-product = 2303\n")
        self.assertIsNone(lt.load_conf(conf).get("usb-serial"))
        with open(conf, "a") as f:
            f.write("usb-serial =\n")
        self.assertEqual(lt.load_conf(conf).get("usb-serial"), "")

    def test_accepts_the_configured_adapter(self):
        self.assertEqual(self.check(), self.port)

    def test_refuses(self):
        cases = [
            dict(path="/dev/ttyUSB2"), dict(path=os.path.join(self.dev, "ttyUSB2")),
            dict(s="OTHER999"), dict(v="0404"), dict(p="6015"), dict(v="10c4", p="ea70"),
            dict(v=None), dict(s="x"), dict(path=self.cat, v="10c4", p="ea70", s="ABCD1234"),
            dict(path=self.cat, s="ABCD1234"),
        ]
        for c in cases:
            with self.assertRaises(lt.Refused, msg=c) as cm:
                self.check(**c)
            self.assertEqual(cm.exception.code, "no-port")

    def test_real_device_check_is_on_by_default(self):
        with self.assertRaises(lt.Refused):
            lt.check_tuner_port(self.port, "0403", "6001", "TUNR0001", by_id=self.byid, sysfs=self.sysfs,
                                dev_re=self.dev + r"/tty(USB|ACM)[0-9]+")


class Socket(unittest.TestCase):
    """The daemon over its socket, with the simulator."""

    def start(self, keyed=False, unlocked=False, absent=False, **beh):
        self.d = tempfile.mkdtemp(prefix="ldg-tuner-sock-")
        self.line = sim.SimLine(**beh)
        conf = lt.load_conf(None)
        conf.update({"tx-unlocked": "yes" if unlocked else "no",
                     "memories": os.path.join(self.d, "memories.json"), "log": os.path.join(self.d, "log.jsonl")})
        self.probe = FixedProbe(keyed)

        def open_line():
            if absent:
                raise lt.TunerError("tuner port open failed: test", "tuner-absent")
            return self.line
        self.log_path = conf["log"]
        # The simulator's line: the one case where the daemon reads tx-unlocked (rule 3).
        self.daemon = lt.Daemon(conf, open_line, self.probe, lt.Log(conf["log"], quiet=True), lt.Timing(**FAST),
                                simulate=True)
        self.daemon.connect()
        self.path = os.path.join(self.d, "s", "control.sock")
        self.srv = lt.serve_socket(self.daemon, self.path)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        if hasattr(self, "srv"):
            self.srv.shutdown()
            self.srv.server_close()
            shutil.rmtree(self.d)

    def req(self, cmd, args=None, rid=7):
        return lt.request(self.path, cmd, args, rid=rid, timeout=5)

    def raw(self, data, n=1):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(5)
        c.connect(self.path)
        c.sendall(data)
        buf = b""
        while buf.count(b"\n") < n:
            got = c.recv(65536)
            if not got:
                break
            buf += got
        c.close()
        return [json.loads(x) for x in buf.splitlines()]

    def test_permissions(self):
        self.start()
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(self.path)).st_mode & 0o777, 0o700)

    def test_status_block(self):
        self.start()
        r = self.req("tuner_status")
        self.assertTrue(r["ok"])
        self.assertEqual((r["id"], r["protocol"], r["cmd"]), (7, "ldg-tuner/1", "tuner_status"))
        st = r["tuner"]
        for k in ("protocol", "present", "port", "port_error", "version", "auto_tune", "live", "keyed",
                  "keyed_why", "tx_locked", "tx_why", "relays", "meter", "last_tune", "last_error", "busy",
                  "live_frames_discarded", "stray_frames", "unverified"):
            self.assertIn(k, st)
        self.assertTrue(st["present"])
        self.assertTrue(st["tx_locked"])
        self.assertEqual(st["auto_tune"], "off-sent")
        self.assertEqual(st["version"], [1, 2])
        self.assertEqual(self.line.sent()[:3], ops("auto_off", "live_off", "version"))

    def test_every_command(self):
        self.start(unlocked=True)
        p = lt.period_of(TEST_HZ)
        self.line.tuner.memories[p[0] << 8 | p[1]] = (3, 4, 1)
        r = self.req("tuner_recall", {"freq_hz": TEST_HZ})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["source"], "tuner")
        self.assertEqual(self.req("tuner_set", {"L": 1, "C": 2, "hilo": "lo"})["result"], {"L": 1, "C": 2, "hilo": "lo"})
        self.assertEqual(self.req("tuner_antenna", {"port": 2})["result"], {"antenna": 2})
        self.assertEqual(self.req("tuner_bypass")["result"], {"bypass": True})
        self.assertEqual(self.req("tuner_store")["result"], {"stored": True})
        r = self.req("tuner_tune", {"kind": "memory", "confirm": "Y"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["result"]["ok"])
        self.assertEqual(r["tuner"]["last_tune"]["kind"], "memory")

    def test_tune_refused_while_tx_locked(self):
        self.start()
        n = len(self.line.tuner.commands)
        r = self.req("tuner_tune", {"kind": "full", "confirm": "Y"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "refused-tx-locked")
        self.assertEqual(len(self.line.tuner.commands), n)

    def test_tune_needs_capital_y(self):
        self.start(unlocked=True)
        for c in ("y", "yes", "YES", ""):
            r = self.req("tuner_tune", {"kind": "full", "confirm": c})
            self.assertEqual(r["error"]["code"], "refused-confirm", c)
        r = self.req("tuner_tune", {"kind": "full", "confirm": True})
        self.assertEqual(r["error"]["code"], "refused-args")
        self.assertNotIn(OPS["full_tune"], self.line.sent())

    def test_failed_tune_reply(self):
        self.start(unlocked=True, tune_result="above")
        r = self.req("tuner_tune", {"kind": "full", "confirm": "Y"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "tune-failed")
        self.assertEqual(r["tuner"]["last_tune"]["reason"], "above-threshold")
        self.assertEqual(r["tuner"]["last_tune"]["bypass"], "sent")

    def test_relays_refused_while_keyed(self):
        self.start(keyed=True)
        for cmd, a in (("tuner_bypass", {}), ("tuner_antenna", {"port": 1}),
                       ("tuner_set", {"L": 1, "C": 1, "hilo": "hi"}), ("tuner_recall", {"freq_hz": TEST_HZ})):
            r = self.req(cmd, a)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "refused-keyed", cmd)
            self.assertTrue(r["tuner"]["keyed"])
        self.assertFalse(set(self.line.sent()) & lt.RELAY_OPS)

    def test_bad_requests(self):
        self.start()
        cases = [
            (b"not json\n", "bad-request"), (b"[1]\n", "bad-request"),
            (b'{"cmd":"tuner_unlock"}\n', "unknown-cmd"), (b'{"cmd":"tuner_status","x":1}\n', "bad-request"),
            (b'{"cmd":"tuner_status","args":{"a":1}}\n', "refused-args"),
            (b'{"cmd":"tuner_antenna","args":{"port":"1"}}\n', "refused-args"),
            (b'{"cmd":"tuner_antenna","args":{"port":3}}\n', "refused-args"),
            (b'{"cmd":"tuner_recall","args":{"freq_hz":1000}}\n', "refused-args"),
            (b'{"cmd":"tuner_recall","args":{"freq_hz":true}}\n', "refused-args"),
            (b'{"cmd":"tuner_set","args":{"L":1,"C":200,"hilo":"hi"}}\n', "refused-args"),
            (b'{"cmd":"tuner_status","id":[1]}\n', "bad-request"),
            (b"\xff\xfe\n", "bad-request"),
        ]
        for data, code in cases:
            r = self.raw(data)[0]
            self.assertFalse(r["ok"], data)
            self.assertEqual(r["error"]["code"], code, data)

    def test_oversize_line(self):
        self.start()
        r = self.raw(b'{"cmd":"tuner_status","id":"' + b"x" * 5000 + b'"}\n')
        self.assertEqual(r[0]["error"]["code"], "bad-request")

    def test_pipelined_requests_answer_in_order(self):
        self.start()
        rs = self.raw(b'{"id":1,"cmd":"tuner_status"}\n{"id":"two","cmd":"tuner_status"}\n', n=2)
        self.assertEqual([r["id"] for r in rs], [1, "two"])

    def test_tuner_absent(self):
        self.start(absent=True)
        r = self.req("tuner_status")
        self.assertTrue(r["ok"])
        self.assertFalse(r["tuner"]["present"])
        self.assertEqual(r["tuner"]["port"], "absent")
        r = self.req("tuner_bypass")
        self.assertEqual(r["error"]["code"], "tuner-absent")

    def test_tuner_silent(self):
        self.start(reply_mode="silent")
        r = self.req("tuner_status")
        self.assertEqual(r["tuner"]["port"], "no-answer")
        self.assertEqual(self.line.sent()[:2], ops("auto_off", "live_off"),
                         "0x59 and 0x64 go out even when nothing answers")

    def test_reconnect_closes_the_old_line_and_resends_59_64(self):
        self.start(reply_mode="silent")
        self.line.tuner.b["reply_mode"] = "normal"
        self.line.closed = False
        r = self.req("tuner_bypass")
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.line.closed, "the old line was closed before the reopen")
        self.assertEqual(self.line.sent(accepted_only=True).count(OPS["auto_off"]), 2)

    def test_no_frequency_in_log_or_replies(self):
        self.start()
        p = lt.period_of(TEST_HZ)
        self.line.tuner.memories[p[0] << 8 | p[1]] = (3, 4, 1)
        r = self.req("tuner_recall", {"freq_hz": TEST_HZ})
        with open(self.log_path) as f:
            log = f.read()
        for text in (log, json.dumps(r)):
            self.assertNotIn(str(TEST_HZ), text)
            self.assertNotIn(str(p[0] << 8 | p[1]), text)
        self.assertIn('"recall"', log)

    def test_poll_loop_reads_meters(self):
        self.start()
        self.line.tuner.fwd_cw = 0
        th = threading.Thread(target=self.daemon.poll_loop, args=(0.05,), daemon=True)
        th.start()
        time.sleep(0.6)
        self.daemon.stop()
        self.assertIsNotNone(self.req("tuner_status")["tuner"]["meter"])

    def test_no_socket_command_opens_the_gate(self):
        self.assertEqual(set(lt.COMMANDS), {"tuner_status", "tuner_recall", "tuner_bypass", "tuner_antenna",
                                            "tuner_set", "tuner_tune", "tuner_store", "tuner_channel",
                                            "tuner_pre_tx", "tuner_post_tx"})
        with open(lt.__file__) as f:
            src = f.read()
        self.assertEqual(src.count("TxGate("), 1, "the gate is built in one place: Daemon")
        self.assertIn('self.gate = TxGate(simulate is True and conf.get("tx-unlocked") == "yes")', src)
        self.assertIn("d = Daemon(conf, open_line, probe, log, simulate=o.simulate)", src)

    def test_a_real_port_gate_is_shut_whatever_the_configuration(self):
        """Ruling 2 (Alex, 2026-12-03): on hardware only the tune walk opens the gate."""
        conf = dict(lt.load_conf(None), **{"tx-unlocked": "yes"})
        d = lt.Daemon(conf, lambda: None, FixedProbe(False), lt.Log(None, quiet=True))
        self.assertFalse(d.gate.unlocked)
        self.assertFalse(lt.Daemon(conf, lambda: None, FixedProbe(False), lt.Log(None, quiet=True),
                                   simulate="yes").gate.unlocked)
        self.assertTrue(lt.Daemon(conf, lambda: None, FixedProbe(False), lt.Log(None, quiet=True),
                                  simulate=True).gate.unlocked)

    def test_tx_unlocked_yes_is_refused_off_the_simulator(self):
        d = tempfile.mkdtemp(prefix="ldg-tuner-yes-")
        self.addCleanup(shutil.rmtree, d)
        conf = os.path.join(d, "t.conf")
        with open(conf, "w") as f:
            f.write(f"tx-unlocked = yes\nlog = {d}/log.jsonl\n")
        for argv in (["check"], ["probe"], ["serve", "--socket", os.path.join(d, "s.sock")]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = lt.main(["--conf", conf] + argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn("bad-config", buf.getvalue())
        self.assertFalse(os.path.exists(os.path.join(d, "s.sock")))


class ChannelAntennas(unittest.TestCase):
    """Per-channel ant_rx and ant_tx over the socket, against the two-port simulator."""

    start, tearDown, req = Socket.start, Socket.tearDown, Socket.req
    PERIOD = (lambda p: p[0] << 8 | p[1])(lt.period_of(TEST_HZ))

    def mem(self, port, L, C, hilo):
        self.line.tuner.port_memories[port][self.PERIOD] = (L, C, hilo)

    def since(self, n):
        return without_reads(cmds(self.line, n))

    def n(self):
        return len(self.line.tuner.commands)

    def channel(self, **ants):
        return self.req("tuner_channel", dict({"freq_hz": TEST_HZ}, **ants))

    def test_channel_change_selects_ant_rx_and_recalls(self):
        self.start()
        self.mem(2, 3, 4, 1)
        self.mem(1, 50, 60, 0)
        n = self.n()
        r = self.channel(ant_rx=2, ant_tx=1)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"], {"antenna": 2, "role": "ant_rx", "switched": True,
                                       "recall": {"source": "tuner", "applied": True, "L": 3, "C": 4, "hilo": "hi"}})
        # the port first, then the recall on it
        self.assertEqual(self.since(n), ops("ant2", "freq", "set_l", "set_c", "hi_z"))
        tu = self.line.tuner
        self.assertEqual((tu.antenna, tu.L, tu.C, tu.hilo), (2, 3, 4, 1))
        st = r["tuner"]
        self.assertEqual(st["channel"], {"ant_rx": 2, "ant_tx": 1, "recalled_on": 2, "post_tx_pending": False,
                                        "post_tx_pending_since": None})
        self.assertEqual(st["relays"]["antenna"], 2)
        self.assertGreaterEqual(st["contract_rev"], 2)
        self.assertEqual(st["protocol"], "ldg-tuner/1")

    def test_tx_with_ant_tx_not_ant_rx_switches_before_and_back_after(self):
        self.start()
        self.mem(1, 5, 6, 0)
        self.mem(2, 9, 10, 1)
        self.assertTrue(self.channel(ant_rx=1, ant_tx=2)["ok"])
        tu = self.line.tuner
        self.assertEqual((tu.antenna, tu.L), (1, 5))
        n = self.n()
        r = self.req("tuner_pre_tx")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["result"]["antenna"], r["result"]["role"], r["result"]["switched"]), (2, "ant_tx", True))
        self.assertEqual(self.since(n), ops("ant2", "freq", "set_l", "set_c", "hi_z"))
        self.assertEqual((tu.antenna, tu.L, tu.C, tu.hilo), (2, 9, 10, 1))
        # The transmit: keyed, then unkeyed. Nothing is sent to the tuner meanwhile by these calls.
        n = self.n()
        r = self.req("tuner_post_tx")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["result"]["antenna"], r["result"]["role"], r["result"]["switched"]), (1, "ant_rx", True))
        self.assertEqual(self.since(n), ops("ant1", "freq", "set_l", "set_c", "lo_z"))
        self.assertEqual((tu.antenna, tu.L, tu.C, tu.hilo), (1, 5, 6, 0))
        self.assertEqual(r["tuner"]["channel"]["recalled_on"], 1)

    def test_tx_with_ant_tx_equal_to_ant_rx_sends_nothing(self):
        self.start()
        self.mem(1, 5, 6, 0)
        self.assertTrue(self.channel(ant_rx=1, ant_tx=1)["ok"])
        n = self.n()
        for cmd in ("tuner_pre_tx", "tuner_post_tx"):
            r = self.req(cmd)
            self.assertTrue(r["ok"], r)
            self.assertEqual((r["result"]["switched"], r["result"]["recall"]), (False, None))
        self.assertEqual(cmds(self.line, n), [])

    def test_a_manual_relay_change_makes_the_next_pre_tx_recall(self):
        self.start()
        self.mem(1, 5, 6, 0)
        self.assertTrue(self.channel()["ok"])
        self.assertTrue(self.req("tuner_set", {"L": 1, "C": 1, "hilo": "hi"})["ok"])
        n = self.n()
        r = self.req("tuner_pre_tx")
        self.assertEqual((r["result"]["switched"], r["result"]["recall"]["L"]), (False, 5))
        self.assertEqual(self.since(n), ops("freq", "set_l", "set_c", "lo_z"))

    def test_a_switch_while_keyed_is_refused(self):
        self.start()
        self.mem(1, 5, 6, 0)
        self.mem(2, 9, 10, 1)
        self.assertTrue(self.channel(ant_rx=1, ant_tx=2)["ok"])
        tu = self.line.tuner
        for cmd in ("tuner_pre_tx", "tuner_channel"):
            self.probe.keyed = True
            n = self.n()
            r = self.req(cmd, {"freq_hz": TEST_HZ, "ant_rx": 2, "ant_tx": 2} if cmd == "tuner_channel" else None)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "refused-keyed", r)
            self.assertTrue(r["error"]["reason"].endswith("ant2 refused"), r["error"])
            self.assertEqual(self.since(n), [])
            self.assertEqual(tu.antenna, 1)
            self.assertEqual(r["tuner"]["relays"]["antenna"], 1)
            self.assertIsNone(r["tuner"]["channel"]["recalled_on"])
        # RF on, read by the tuner, with the probe saying unkeyed: refused the same way.
        self.probe.keyed = False
        tu.fwd_cw = 500
        r = self.req("tuner_post_tx")
        self.assertEqual(r["error"]["code"], "refused-keyed")
        self.assertIn("RF is on", r["error"]["reason"])
        self.assertEqual(tu.antenna, 1)
        # RF off: the channel named while keyed is followed now.
        tu.fwd_cw = 0
        r = self.req("tuner_post_tx")
        self.assertTrue(r["ok"], r)
        self.assertEqual((tu.antenna, tu.L), (2, 9))

    def test_tune_and_store_go_to_ant_tx(self):
        self.start(unlocked=True)
        self.mem(1, 5, 6, 0)
        self.assertTrue(self.channel(ant_rx=1, ant_tx=2)["ok"])
        tu = self.line.tuner
        n = self.n()
        for cmd, a in (("tuner_tune", {"kind": "full", "confirm": "Y"}), ("tuner_store", None)):
            r = self.req(cmd, a)
            self.assertEqual(r["error"]["code"], "refused-antenna", r)
            self.assertIn("ant_tx (2)", r["error"]["reason"])
        self.assertEqual(cmds(self.line, n, accepted=False), [])  # no tune, no store, not even a read
        self.assertTrue(self.req("tuner_pre_tx")["ok"])
        tu.tuned_to = (20, 30, 1)
        r = self.req("tuner_tune", {"kind": "full", "confirm": "Y"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.req("tuner_store")["ok"])
        self.assertEqual(tu.tunes, [2])
        self.assertEqual(tu.port_memories[2][self.PERIOD], (20, 30, 1))
        self.assertEqual(tu.port_memories[1][self.PERIOD], (5, 6, 0))  # ant_rx's memory untouched
        self.assertTrue(self.req("tuner_post_tx")["ok"])
        self.assertEqual((tu.antenna, tu.L), (1, 5))
        r = self.req("tuner_pre_tx")  # the stored memory comes back on ant_tx
        self.assertEqual(r["result"]["recall"], {"source": "tuner", "applied": True, "L": 20, "C": 30, "hilo": "hi"})

    def test_a_tune_above_25_w_is_refused(self):
        self.start(unlocked=True)
        tu = self.line.tuner
        tu.fwd_cw = 2501
        n = self.n()
        r = self.req("tuner_tune", {"kind": "memory", "confirm": "Y"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "refused-power", r)
        self.assertIn("25.01 W", r["error"]["reason"])
        self.assertEqual(cmds(self.line, n, accepted=False), ops("fwd"))  # read, and no memory tune
        self.assertEqual(tu.tunes, [])
        tu.fwd_cw = 2500  # 25 W is allowed
        r = self.req("tuner_tune", {"kind": "memory", "confirm": "Y"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(tu.tunes, [1])

    def test_a_tune_is_still_refused_while_tx_is_pinned(self):
        self.start(unlocked=False)
        self.assertTrue(self.channel()["ok"])
        self.assertTrue(self.req("tuner_pre_tx")["ok"])
        n = self.n()
        r = self.req("tuner_tune", {"kind": "full", "confirm": "Y"})
        self.assertEqual(r["error"]["code"], "refused-tx-locked")
        self.assertEqual(cmds(self.line, n, accepted=False), [])

    def test_old_tables_default_to_1_1(self):
        self.start()
        self.mem(1, 5, 6, 0)
        r = self.channel()  # a channel record without ant_rx and ant_tx
        self.assertTrue(r["ok"], r)
        self.assertEqual({k: r["tuner"]["channel"][k] for k in ("ant_rx", "ant_tx", "recalled_on")},
                         {"ant_rx": 1, "ant_tx": 1, "recalled_on": 1})
        self.assertEqual((r["result"]["antenna"], self.line.tuner.antenna), (1, 1))
        r = self.req("tuner_pre_tx")
        self.assertEqual((r["result"]["antenna"], r["result"]["switched"]), (1, False))
        # The private memories table: an entry without "antenna" is port 1.
        p = os.path.join(self.d, "m.json")
        with open(p, "w") as f:
            json.dump({"channels": [{"name": "t", "freq_hz": TEST_HZ, "L": 1, "C": 2, "hilo": "hi"}]}, f)
        self.assertEqual(lt.load_memories(p)[(TEST_HZ, 1)]["antenna"], 1)

    def test_channel_requests_are_checked(self):
        self.start()
        n = self.n()
        for a in ({"freq_hz": TEST_HZ, "ant_rx": 3}, {"freq_hz": TEST_HZ, "ant_tx": 0},
                  {"freq_hz": TEST_HZ, "ant_rx": "1"}, {"freq_hz": TEST_HZ, "ant_rx": True},
                  {"freq_hz": TEST_HZ, "ant": 1}, {"ant_rx": 1}, {"freq_hz": 1}):
            r = self.req("tuner_channel", a)
            self.assertEqual(r["error"]["code"], "refused-args", a)
            self.assertIsNone(r["tuner"]["channel"], a)
        for cmd in ("tuner_pre_tx", "tuner_post_tx"):
            self.assertEqual(self.req(cmd)["error"]["code"], "refused-no-channel")
        self.assertEqual(cmds(self.line, n, accepted=False), [])

    def test_no_frequency_in_log_or_replies(self):
        self.start()
        self.mem(1, 5, 6, 0)
        self.mem(2, 9, 10, 1)
        out = [self.channel(ant_rx=1, ant_tx=2), self.req("tuner_pre_tx"), self.req("tuner_post_tx")]
        with open(self.log_path) as f:
            log = f.read()
        for text in [log] + [json.dumps(r) for r in out]:
            self.assertNotIn(str(TEST_HZ), text)
            self.assertNotIn(str(self.PERIOD), text)
        self.assertIn('"channel"', log)


class StatusFields(unittest.TestCase):
    """contract_rev 3: relays.port_by and channel.post_tx_pending(_since)."""

    start, tearDown, req = Socket.start, Socket.tearDown, Socket.req
    channel = ChannelAntennas.channel

    def port_by(self, r):
        return r["tuner"]["relays"]["port_by"]

    def test_port_by_names_who_set_the_port(self):
        self.start()
        r = self.req("tuner_status")
        self.assertEqual(r["tuner"]["contract_rev"], 3)
        self.assertEqual(self.port_by(r), "unknown")  # the power-up port is question 15
        self.assertEqual(self.port_by(self.channel(ant_rx=2, ant_tx=1)), "channel")
        self.assertEqual(self.port_by(self.req("tuner_pre_tx")), "pre_tx")
        self.assertEqual(self.port_by(self.req("tuner_post_tx")), "post_tx")
        self.assertEqual(self.port_by(self.req("tuner_antenna", {"port": 1})), "operator")
        self.assertEqual(self.port_by(self.channel(ant_rx=1, ant_tx=1)), "operator")  # no switch: unchanged
        self.assertEqual(self.port_by(self.req("tuner_pre_tx")), "operator")
        # A refused switch leaves the port, and who set it, as they were.
        self.probe.keyed = True
        r = self.channel(ant_rx=2, ant_tx=2)
        self.assertEqual(r["error"]["code"], "refused-keyed")
        self.assertEqual((r["tuner"]["relays"]["antenna"], self.port_by(r)), (1, "operator"))

    def test_pre_tx_takes_over_a_port_the_operator_set(self):
        self.start()
        self.line.tuner.port_memories[2][ChannelAntennas.PERIOD] = (9, 10, 1)
        self.assertTrue(self.channel(ant_rx=1, ant_tx=2)["ok"])
        self.assertEqual(self.port_by(self.req("tuner_antenna", {"port": 2})), "operator")
        # Keyed: the recall is refused, and the port stays the operator's.
        self.probe.keyed = True
        r = self.req("tuner_pre_tx")
        self.assertEqual(r["error"]["code"], "refused-keyed")
        self.assertEqual(self.port_by(r), "operator")
        self.probe.keyed = False
        n = len(self.line.tuner.commands)
        r = self.req("tuner_pre_tx")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["result"]["switched"], r["result"]["recall"]["L"]), (False, 9))
        # no ant2: only the recall
        self.assertEqual(without_reads(cmds(self.line, n)), ops("freq", "set_l", "set_c", "hi_z"))
        self.assertEqual((r["tuner"]["relays"]["antenna"], self.port_by(r)), (2, "pre_tx"))

    def test_port_by_recall_and_unknown(self):
        mem = {(TEST_HZ, 2): {"freq_hz": TEST_HZ, "L": 7, "C": 8, "hilo": "hi", "antenna": 2}}
        t, line = make(memories=mem)
        t.recall(TEST_HZ)  # no port sent since open: the table's entry selects its port
        self.assertEqual((t.state["relays"]["antenna"], t.state["relays"]["port_by"]), (2, "recall"))
        t._note(4, 0, 0)  # the tuner reports a port nobody here sent (0: port 1)
        self.assertEqual((t.state["relays"]["antenna"], t.state["relays"]["port_by"]), (1, "unknown"))
        t, line = make(echo_sets=True)
        t.antenna(2)  # an echo of the port just sent keeps who sent it
        self.assertEqual((t.state["relays"]["antenna"], t.state["relays"]["port_by"]), (2, "operator"))

    def test_post_tx_pending_until_the_receive_port_is_selected(self):
        self.start()
        tu = self.line.tuner
        r = self.channel(ant_rx=1, ant_tx=2)
        self.assertEqual((r["tuner"]["channel"]["post_tx_pending"], r["tuner"]["channel"]["post_tx_pending_since"]),
                         (False, None))
        self.assertTrue(self.req("tuner_pre_tx")["ok"])
        self.probe.keyed = True
        r = self.req("tuner_post_tx")
        self.assertEqual(r["error"]["code"], "refused-keyed")
        ch = r["tuner"]["channel"]
        self.assertTrue(ch["post_tx_pending"])
        self.assertRegex(ch["post_tx_pending_since"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        since = ch["post_tx_pending_since"]
        time.sleep(0.01)
        r = self.req("tuner_post_tx")  # a second refusal keeps the first one's time
        self.assertEqual(r["tuner"]["channel"]["post_tx_pending_since"], since)
        r = self.req("tuner_status")
        self.assertTrue(r["tuner"]["channel"]["post_tx_pending"])
        self.assertEqual((r["tuner"]["relays"]["antenna"], tu.antenna), (2, 2))  # RX still on ant_tx
        r = self.channel(ant_rx=1, ant_tx=2)  # a refused channel change does not clear it
        self.assertEqual(r["error"]["code"], "refused-keyed")
        self.assertEqual(r["tuner"]["channel"]["post_tx_pending_since"], since)
        self.probe.keyed = False
        r = self.req("tuner_post_tx")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["tuner"]["channel"]["post_tx_pending"], r["tuner"]["channel"]["post_tx_pending_since"]),
                         (False, None))
        self.assertEqual((tu.antenna, self.port_by(r)), (1, "post_tx"))
        # Owed again, then cleared by a channel change that selects the receive port.
        self.assertTrue(self.req("tuner_pre_tx")["ok"])
        self.probe.keyed = True
        self.assertTrue(self.req("tuner_post_tx")["tuner"]["channel"]["post_tx_pending"])
        self.probe.keyed = False
        r = self.channel(ant_rx=1, ant_tx=1)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["tuner"]["channel"]["post_tx_pending"])

    def test_a_failed_post_tx_that_is_not_a_refusal_is_pending_too(self):
        self.start()
        self.assertTrue(self.channel(ant_rx=1, ant_tx=2)["ok"])
        self.assertTrue(self.req("tuner_pre_tx")["ok"])
        def broken(*a):
            raise lt.TunerError("write failed: test", "io")
        self.daemon.tuner.select_and_recall = broken
        r = self.req("tuner_post_tx")
        self.assertEqual(r["error"]["code"], "io")
        self.assertTrue(r["tuner"]["channel"]["post_tx_pending"], r["error"])


class SimFwdW(unittest.TestCase):
    """--sim fwd_w=W: the simulator's forward power, with the daemon as its own process."""

    def test_fwd_w_is_checked(self):
        self.assertEqual(sim.SimTuner(fwd_w=40).fwd_cw, 4000)
        self.assertEqual(sim.SimTuner(fwd_w=25.5).fwd_cw, 2550)
        for bad in (-1, "40", True, 1000):
            with self.assertRaises(ValueError, msg=bad):
                sim.SimTuner(fwd_w=bad)

    def serve(self, fwd_w):
        d = tempfile.mkdtemp(prefix="ldg-tuner-proc-")
        self.addCleanup(shutil.rmtree, d)
        conf = os.path.join(d, "t.conf")
        with open(conf, "w") as f:  # the simulator only: the gate opened for the test, as P2 would
            f.write(f"tx-unlocked = yes\nlog = {d}/log.jsonl\nmemories = {d}/m.json\npoll-s = 60\n")
        path = os.path.join(d, "s", "control.sock")
        p = subprocess.Popen([sys.executable, "-I", os.path.join(REPO, "tools", "ldg_tuner.py"), "--conf", conf,
                              "serve", "--simulate", "--sim", f"fwd_w={fwd_w}", "--socket", path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait, 10)
        self.addCleanup(p.terminate)
        deadline = time.monotonic() + 15
        while not os.path.exists(path):
            self.assertIsNone(p.poll(), "the daemon exited")
            self.assertLess(time.monotonic(), deadline, "no socket")
            time.sleep(0.05)
        return lambda cmd, args=None: lt.request(path, cmd, args, timeout=30)

    def test_refused_power_out_of_process(self):
        req = self.serve(40)
        r = req("tuner_tune", {"kind": "memory", "confirm": "Y"})
        self.assertEqual(r["error"]["code"], "refused-power", r)
        self.assertIn("40.00 W", r["error"]["reason"])
        r = req("tuner_antenna", {"port": 2})  # RF on: rule 2 too
        self.assertEqual(r["error"]["code"], "refused-keyed", r)
        self.assertIn("RF is on", r["error"]["reason"])

    def test_25_w_is_allowed_out_of_process(self):
        req = self.serve(25)
        r = req("tuner_tune", {"kind": "memory", "confirm": "Y"})
        self.assertTrue(r["ok"], r)


class Config(unittest.TestCase):
    def test_conf(self):
        d = tempfile.mkdtemp(prefix="ldg-tuner-conf-")
        try:
            p = os.path.join(d, "c.conf")
            with open(p, "w") as f:
                f.write('rx-argv = ["/usr/bin/python3", "-I", "/a b/gale_rx.py", "run"]\n')
            c = lt.load_conf(p)
            self.assertEqual(lt.rx_argv(c), ("/usr/bin/python3", "-I", "/a b/gale_rx.py", "run"))
            with open(p, "w") as f:
                f.write("tx-unlocked = maybe\n")
            with self.assertRaises(lt.Refused):
                lt.load_conf(p)
            with open(p, "w") as f:
                f.write("bogus = 1\n")
            with self.assertRaises(lt.Refused):
                lt.load_conf(p)
            m = os.path.join(d, "m.json")
            with open(m, "w") as f:
                json.dump({"channels": [{"name": "a", "freq_hz": TEST_HZ, "L": 1, "C": 2, "hilo": "hi"},
                                        {"name": "bad", "freq_hz": 1, "L": 999, "C": 2, "hilo": "hi"}]}, f)
            self.assertEqual(list(lt.load_memories(m)), [(TEST_HZ, 1)])  # no antenna: port 1
            self.assertEqual(lt.load_memories(os.path.join(d, "none.json")), {})
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main(verbosity=1)
