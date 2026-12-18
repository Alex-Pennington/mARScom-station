#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the front-end set of issue #116 (Alex, 2026-12-03: "Read, and set by BC"): BC (the EEPROM write) in the
5-byte family's allow-list at the front-end addresses only, the byte merge that keeps the neighbour byte, the set
(tools/frontend_set.py: read, write what differs, read again), gale-rx's `frontend` request, and the 857Draws unit's
write through rigctld (tools/radio_head.py, EEPROM_WRITE_PI_PROG).

  PYTHONDONTWRITEBYTECODE=1 TMPDIR=<the worktree's .tmp> python3 -I tests/test_frontend_set.py

No radio, no Pi and no rigctld are reached: a simulated 5-byte radio holds an EEPROM image on a port stub, and the unit's
write runs EEPROM_WRITE_PI_PROG itself against a fake rigctld on a loopback port.
"""
import os
import socket
import subprocess
import sys
import threading
import tempfile
import types
from unittest.mock import Mock
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import ft897_fake  # noqa: E402
import frontend_set  # noqa: E402
import radio_drivers  # noqa: E402
import radio_frontend as rf  # noqa: E402
import radio_head  # noqa: E402
import test_gale_rx as T  # noqa: E402

Refused = radio_drivers.Refused
IPO14, ATT_BIT, IPO_BIT = 0x0148, 0x10, 0x20


def image(over=None):
    """An FT-897D-like EEPROM image as the radios read: VFO A in VFO mode, 14 MHz, NB off, AGC on, every record
    with IPO and ATT off and a neighbour byte that is not zero. over: {addr: byte}."""
    img = bytearray(0x2000)
    img[0x0068] = 0x80
    img[0x006C] = 0x05
    img[0x00A8] = 0x20
    for i in range(16):
        a = rf.ipo_addr("A", i)
        img[a], img[a + 1] = 0x00, 0x41 + i
    for a, v in (over or {}).items():
        img[a] = v
    return img


class SimPort:
    """A 5-byte radio's CAT port with an EEPROM image: BB answers the pair, BC stores it (unless stuck)."""

    def __init__(self, img, stuck=False, silent=False):
        self.img, self.stuck, self.silent = img, stuck, silent
        self.written, self.pending, self.timeout = bytearray(), bytearray(), None
        self.frames = []

    def write(self, b):
        self.written += b
        self.frames.append(bytes(b))
        a = b[0] << 8 | b[1]
        if b[4] == 0xBB and not self.silent:
            self.pending += self.img[a:a + 2]
        elif b[4] == 0xBC and not self.stuck:
            self.img[a], self.img[a + 1] = b[2], b[3]
        return len(b)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.pending.clear()

    def read(self, n):
        r, self.pending = bytes(self.pending[:n]), self.pending[n:]
        return r

    def close(self):
        pass


def driver(port, spec=None):
    d = radio_drivers.open_driver(spec or T.FT897D, port=port)
    d._idle_until = 0.0
    radio_drivers.WRITE_EEPROM_SETTLE_S = 0.0
    return d


class FakeRW:
    """read/write over an image, no driver: for the set's logic."""

    def __init__(self, img, fail_read_at=None, stuck=False):
        self.img, self.fail_read_at, self.stuck = img, fail_read_at, stuck
        self.writes = []

    def read(self, addrs):
        if self.fail_read_at in addrs:
            raise RuntimeError("no answer")
        return {a: (self.img[a], self.img[a + 1]) for a in addrs}

    def write(self, a, d1, d2):
        self.writes.append((a, d1, d2))
        if not self.stuck:
            self.img[a], self.img[a + 1] = d1, d2


class DigGain(unittest.TestCase):
    def test_gain_pair_only_and_verified(self):
        rw = FakeRW(image({0x7C: 42, 0x7D: 0x80 | 50}))
        self.assertEqual(frontend_set.dig_gain(rw), 50)
        frontend_set.dig_gain(rw, 50)
        frontend_set.dig_gain(rw, 49)
        self.assertEqual(rw.writes, [(0x7C, 42, 0x80 | 49)])
        for limit in (0, 47, 48):
            with self.assertRaises(Refused):
                frontend_set.dig_gain(rw, step_from=limit)
        self.assertEqual(len(rw.writes), 1)
        rw.stuck = True
        with self.assertRaises(frontend_set.NotApplied):
            frontend_set.dig_gain(rw, 48)
        for n in (-1, 101, True):
            with self.assertRaises(Refused):
                frontend_set.dig_gain(rw, n)

    def test_step_refuses_zero_and_forbidden_bytes(self):
        for first, second in ((42, 0), (42, 9), (42, 0xBF), (0xBE, 15), (8, 15)):
            rw = FakeRW(image({0x7C: first, 0x7D: second}))
            with self.assertRaises(Refused):
                frontend_set.dig_gain(rw, step_from=100)
            self.assertEqual(rw.writes, [])

    def test_step_checks_whole_pair_on_readback(self):
        for pair in ((43, 14), (42, 0x80 | 14)):
            rw = Mock()
            rw.read.side_effect = [{0x7C: (42, 15)}, {0x7C: pair}]
            with self.assertRaises(frontend_set.NotApplied):
                frontend_set.dig_gain(rw, step_from=15)
            rw.write.assert_called_once_with(0x7C, 42, 14)

    def test_allow_list_preserves_other_bits(self):
        d = driver(SimPort(image({0x7C: 42, 0x7D: 50})))
        for a, x, y in ((0x7B, 42, 49), (0x7D, 42, 49), (0x7E, 42, 49),
                        (0x7C, 43, 49), (0x7C, 42, 177), (0x7C, 42, 101), (0x7C, 42, 8)):
            d.read_eeprom(0x7C)
            with self.assertRaises(Refused):
                d.write_eeprom(a, x, y)

    def floor(self, cat, rw):
        with tempfile.TemporaryDirectory() as path:
            runner = types.SimpleNamespace(cat=cat, cat_stopped=False, conf={"terminal": "a"},
                                           log=Mock(), pdir=path)
            loop = T.gale_rx.AlcFeedback(runner)
            loop.dig_start(rw)
            loop.gains["110a"]["N1"] = T.gale_rx.ALC_FLOOR_DB
            cat.read_tx_meter = Mock(side_effect=[{"ptt_tx": False}, {"ptt_tx": True, "alc": 4,
                                      "sample_at": 102}, {"ptt_tx": False}])
            loop.begin(1, "110a", {"channel": "N1"})
            loop.poll(loop.due)
            loop.finish(1, dict(exit=0, keyed=True, played_end=104, seconds=4, payload_s=4))
            return loop.gains["110a"]["N1"]

    def test_floor_on_ft897(self):
        fake = ft897_fake.FakeFT897D(dig_pair=bytes([42, 50]))
        self.addCleanup(fake.close)
        d = radio_drivers.open_driver(T.FT897D, path=fake.path)
        self.addCleanup(d.close)
        self.assertEqual(self.floor(d, frontend_set.Cat(d)), -6)
        self.assertEqual(d.read_eeprom(0x7C), bytes([42, 49]))

    def test_floor_on_unit_and_stuck_write(self):
        for stuck in (False, True):
            mem = FakeRW(image({0x7C: 42, 0x7D: 50}), stuck=stuck)
            unit = types.SimpleNamespace(offers_tx_meter=True, read_eeprom=mem.read, write_eeprom=mem.write)
            self.assertEqual(self.floor(unit, frontend_set.Unit(unit)), -12 if stuck else -6)
            self.assertEqual(mem.writes, [(0x7C, 42, 49)])


class AllowList(unittest.TestCase):
    def check(self, f, **kw):
        return radio_drivers.yaesu5_check_frame(f, {0x0A}, **kw)

    def test_bc_is_refused_unless_the_radio_is_an_857_or_897(self):
        f = bytes([0x01, 0x48, 0x20, 0x41, 0xBC])
        with self.assertRaises(Refused):
            self.check(f)
        self.assertEqual(self.check(f, frontend_set=True), f)
        with open(os.path.join(REPO, "plans/radios/ft817.json"), "rb") as fh:
            spec817 = radio_drivers.parse_radio_file(fh.read(), "ft817.json")
        with self.assertRaises(Refused):  # the FT-817's data file
            driver(SimPort(image()), spec=spec817).write_eeprom(0x0148, 0x20, 0x41)

    def test_bc_is_allowed_only_at_the_front_end_addresses(self):
        good = [0x006A, 0x00A8] + [rf.ipo_addr(v, i) for v in "AB" for i in range(16)]
        for a in good:
            f = bytes([a >> 8, a & 0xFF, 0x20, 0x41, 0xBC])
            if 0x08 in f[:4] or 0xBE in f[:4]:
                continue
            self.assertEqual(self.check(f, frontend_set=True), f, f"{a:04X}")
        bad = [0x0000, 0x0001, 0x0002, 0x0003, 0x0004, 0x0068, 0x006B, 0x006C, 0x0069, 0x0078, 0x0094, 0x0095, 0x00A9,
               0x00BA, 0x00BD, 0x0149, 0x1FFE, 0x0260 + 1, 0x0095, 0x009B]
        for a in bad:
            with self.assertRaises(Refused, msg=f"{a:04X}"):
                self.check(bytes([a >> 8, a & 0xFF, 0x20, 0x41, 0xBC]), frontend_set=True)

    def test_a_frame_with_08_or_be_never_passes(self):
        for f in (bytes([0x01, 0x48, 0x08, 0x41, 0xBC]), bytes([0x01, 0x48, 0x20, 0x08, 0xBC])):
            with self.assertRaises(Refused):
                self.check(f, frontend_set=True)
        for d in (0xBE,):
            with self.assertRaises(Refused):
                driver(SimPort(image())).write_eeprom(0x0148, d, 0x41)
        # the factory reset is in no allow-list, in any form
        for p in (b"\x00\x00\x00\x00", b"\x01\x48\x20\x41"):
            with self.assertRaises(Refused):
                self.check(p + b"\xBE", frontend_set=True)

    def test_the_write_is_built_only_by_frame_write_eeprom(self):
        self.assertEqual(radio_drivers.frame_write_eeprom(0x0148, 0x20, 0x45), bytes.fromhex("01482045BC"))
        for a, d1, d2 in ((0x0068, 0, 0), (0x0000, 0, 0), (0x0148, 256, 0), (0x0148, -1, 0), (0x0148, True, 0),
                          (0x0148, 0, "A")):
            with self.assertRaises(Refused, msg=repr((a, d1, d2))):
                radio_drivers.frame_write_eeprom(a, d1, d2)

    def test_the_driver_writes_the_frame_and_nothing_else(self):
        port = SimPort(image())
        driver(port).write_eeprom(0x0148, 0x20, 0x45)
        self.assertEqual(port.frames, [bytes.fromhex("01482045BC")])
        with self.assertRaises(Refused):
            driver(port).write_eeprom(0x0094, 0, 0)
        self.assertEqual(len(port.frames), 1, "a refused write sends nothing")


class Merge(unittest.TestCase):
    def test_only_the_masked_bits_change_and_the_neighbour_is_kept(self):
        self.assertEqual(radio_drivers.merge_frontend(0x0148, (0x00, 0x4D), {5: 1}), (0x20, 0x4D))
        self.assertEqual(radio_drivers.merge_frontend(0x0148, (0xFF, 0x4D), {5: 0, 4: 0}), (0xCF, 0x4D))
        self.assertEqual(radio_drivers.merge_frontend(0x006A, (0x41, 0x99), {5: 1}), (0x61, 0x99))
        self.assertEqual(radio_drivers.merge_frontend(0x00A8, (0x0F, 0x01), {5: 1}), (0x2F, 0x01))

    def test_a_bit_outside_the_mask_or_an_address_outside_the_list_is_refused(self):
        for a, bits in ((0x0148, {6: 1}), (0x0148, {3: 0}), (0x006A, {0: 1}), (0x006A, {1: 1}), (0x00A8, {4: 1}),
                        (0x0068, {5: 1}), (0x0148, {5: 2})):
            with self.assertRaises(Refused, msg=f"{a:04X} {bits}"):
                radio_drivers.merge_frontend(a, (0, 0), bits)


class Set(unittest.TestCase):
    def test_a_radio_that_is_right_is_never_written(self):
        rw = FakeRW(image())
        res = frontend_set.apply(rw)
        self.assertEqual((res["ok"], res["written"], rw.writes), (True, [], []))

    def test_it_writes_only_what_differs_and_reads_it_back(self):
        img = image({0x0148: IPO_BIT, 0x0110: ATT_BIT | 0x03, 0x006A: 0x21, 0x00A8: 0x00})
        rw = FakeRW(img)
        res = frontend_set.apply(rw)
        self.assertEqual({w["addr"] for w in res["written"]}, {"0148", "0110", "006A", "00A8"})
        self.assertEqual(len(rw.writes), 4)
        self.assertEqual((img[0x0148], img[0x0110], img[0x006A], img[0x00A8]), (0x00, 0x03, 0x01, 0x20))
        for a in (0x0148, 0x0110, 0x006A, 0x00A8):
            self.assertEqual(img[a + 1], image()[a + 1], f"neighbour of {a:04X} kept")

    def test_other_bits_and_other_vfo_are_left_alone(self):
        img = image({0x0148: 0xC0 | IPO_BIT | 0x0F, rf.ipo_addr("B", 5): IPO_BIT, 0x00A8: 0x2F})
        before = bytes(img)
        frontend_set.apply(FakeRW(img))
        self.assertEqual(img[0x0148], 0xCF)
        diff = [a for a in range(len(img)) if img[a] != before[a]]
        self.assertEqual(diff, [0x0148])

    def test_the_station_works_only_the_hf_records(self):
        img = image({rf.ipo_addr("A", i): IPO_BIT for i in range(16)})
        frontend_set.apply(FakeRW(img))
        for i in range(16):
            want = 0x00 if i in frontend_set.HF_RECORDS else IPO_BIT
            self.assertEqual(img[rf.ipo_addr("A", i)], want, rf.BANDS[i])

    def test_a_failed_read_writes_nothing(self):
        for at in (0x0068, 0x0148):
            rw = FakeRW(image({0x0148: IPO_BIT}), fail_read_at=at)
            with self.assertRaises(frontend_set.ReadFailed):
                frontend_set.apply(rw)
            self.assertEqual(rw.writes, [])

    def test_memory_mode_is_refused_and_nothing_is_written(self):
        rw = FakeRW(image({0x0068: 0x00, 0x0148: IPO_BIT}))
        with self.assertRaises(Refused):
            frontend_set.apply(rw)
        self.assertEqual(rw.writes, [])

    def test_a_pair_that_still_differs_after_the_write_fails(self):
        rw = FakeRW(image({0x0148: IPO_BIT}), stuck=True)
        with self.assertRaises(frontend_set.NotApplied) as cm:
            frontend_set.apply(rw)
        self.assertIn("0148", str(cm.exception))

    def test_check_lists_the_writes_and_makes_none(self):
        rw = FakeRW(image({0x0148: IPO_BIT}))
        res = frontend_set.apply(rw, check=True)
        self.assertEqual([w["addr"] for w in res["written"]], ["0148"])
        self.assertEqual(rw.writes, [])

    def test_vfo_b_is_read_when_the_radio_is_on_vfo_b(self):
        img = image({0x0068: 0x81, 0x006C: 0x60, rf.ipo_addr("B", 6): IPO_BIT})
        frontend_set.apply(FakeRW(img))
        self.assertEqual(img[rf.ipo_addr("B", 6)], 0)

    def test_through_the_driver_on_the_wire(self):
        img = image({0x0148: IPO_BIT | 0x01})
        port = SimPort(img)
        frontend_set.apply(frontend_set.Cat(driver(port)))
        writes = [f for f in port.frames if f[4] == 0xBC]
        self.assertEqual(writes, [bytes.fromhex("01480146BC")])
        self.assertTrue(all(f[4] in (0xBB, 0xBC) for f in port.frames))
        self.assertNotIn(0xBE, port.written)
        self.assertNotIn(0x08, [f[i] for f in port.frames for i in range(5)])


class Blocked(unittest.TestCase):
    """A pair whose neighbour byte is 08 (the PTT-on byte) is in no frame, so BC cannot write it: the others are written, and
    the set warns naming it (Har's FT-857D holds such pairs: the no-08 rule stands)."""

    def img(self):
        return image({0x0110: IPO_BIT | 0x03, 0x0111: 0x08, 0x0148: IPO_BIT})

    def test_the_other_pairs_are_written_and_the_set_warns_naming_band_setting_and_key(self):
        img = self.img()
        rw = FakeRW(img)
        res = frontend_set.apply(rw)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["blocked"]), 1)
        w = res["blocked"][0]
        for word in ("WARN", "7M", "IPO", "0110", "byte 08", "panel IPO key"):
            self.assertIn(word, w)
        self.assertEqual([x[0] for x in rw.writes], [0x0148], "only the clean pair is written")
        self.assertEqual(img[0x0110], IPO_BIT | 0x03, "the pair holding 08 is left as it was")

    def test_check_names_it_and_writes_nothing(self):
        rw = FakeRW(self.img())
        res = frontend_set.apply(rw, check=True)
        self.assertEqual(rw.writes, [])
        self.assertEqual(len(res["blocked"]), 1)
        self.assertIn("0110", res["blocked"][0])

    def test_the_driver_never_puts_08_on_the_wire(self):
        port = SimPort(self.img())
        res = frontend_set.apply(frontend_set.Cat(driver(port)))
        self.assertEqual(len(res["blocked"]), 1)
        self.assertNotIn(0x08, [x for f in port.frames if f[4] == 0xBC for x in f])


class LivenessModel:
    """A radio with an EEPROM and a receive floor that follows ATT of the record in force: when `how` is "live" at once,
    when "hop" only after a band change, when "never" not at all."""

    def __init__(self, how, band_pairs=None, drift=0.0):
        self.how, self.img = how, image(band_pairs)
        self.drift, self.reads = drift, 0
        self.hz = 14_100_000
        self.loaded = False
        self.writes = []

    def band(self):
        return {1_850_000: 0, 3_700_000: 1, 7_100_000: 3, 10_120_000: 4, 14_100_000: 5, 18_100_000: 6, 21_100_000: 7,
                28_100_000: 9}[self.hz]

    def att_now(self, i):
        return bool(self.img[rf_addr(i)] & ATT_BIT)

    # rw
    def read(self, addrs):
        return {a: (self.img[a], self.img[a + 1]) for a in addrs}

    def write(self, a, d1, d2):
        self.writes.append((a, d1, d2))
        self.img[a], self.img[a + 1] = d1, d2
        if self.how == "live" and a == rf_addr(self.band()):
            self.loaded = bool(d1 & ATT_BIT)

    # drv
    def read_freq_mode(self):
        return self.hz, 0x0A

    def set_freq(self, hz):
        self.hz = hz
        if self.how in ("live", "hop"):
            self.loaded = self.att_now(self.band())

    def level(self):
        self.reads += 1
        return -60.0 - (10.0 if self.loaded else 0.0) + self.drift * self.reads


def rf_addr(i):
    return rf.ipo_addr("A", i)


class Liveness(unittest.TestCase):
    def run_(self, how, **kw):
        m = LivenessModel(how, **kw)
        orig, hz0 = bytes(m.img), m.hz
        out = frontend_set.liveness_bands(m, m.level, m, settle=0.0, n=1)
        self.assertEqual(bytes(m.img), orig, "the EEPROM is as it was found")
        self.assertEqual(m.hz, hz0, "the dial is put back")
        self.assertTrue(out["restored_ok"])
        return out, m

    def test_a_write_the_radio_takes_at_once_is_live(self):
        self.assertTrue(self.run_("live")[0]["verdict"].startswith("live"))

    def test_a_write_the_radio_takes_on_a_band_change_is_a_hop(self):
        self.assertTrue(self.run_("hop")[0]["verdict"].startswith("band-hop"))

    def test_a_write_the_radio_does_not_follow_is_neither(self):
        self.assertTrue(self.run_("never")[0]["verdict"].startswith("not live and not by a hop"))

    def test_a_floor_that_drifts_is_not_a_result(self):
        for d in (-0.4, 0.4, -1.0, 1.0):
            out, m = self.run_("never", drift=d)
            self.assertTrue(out["verdict"].startswith("not live and not by a hop"), (d, out))

    def test_a_live_write_is_seen_through_a_small_drift(self):
        self.assertTrue(self.run_("live", drift=-0.05)[0]["verdict"].startswith("live"))

    def test_the_protocol_repeats_its_baseline_and_has_a_no_write_hop_control(self):
        out, m = self.run_("never")
        lv = out["levels"]
        self.assertEqual(len(lv["baseline"]), frontend_set.LIVE_CYCLES)
        self.assertEqual(len(lv["hop_no_write"]), frontend_set.LIVE_CYCLES)
        self.assertEqual(len(lv["live_att"]), len(lv["live_orig"]))

    def test_a_band_whose_pair_holds_08_is_not_the_one_written(self):
        out, m = self.run_("live", band_pairs={rf_addr(5) + 1: 0x08})
        self.assertNotEqual(out["target"], "14M")
        self.assertTrue(all(w[0] != rf_addr(5) for w in m.writes))


class RunnerRequest(unittest.TestCase):
    """{"cmd":"frontend"} on gale-rx's control socket."""

    def runner(self, port, unit=False):
        r = T.StatusRadioMode.runner(self)
        r.unit = lambda: unit
        r.cat_stopped = False
        r.cat_radio = lambda: "ft897d"
        r.frame_busy = lambda: False
        r.clock = types.SimpleNamespace(now=lambda: T.t("2026-12-09T12:00:00Z"))
        r.cat = driver(port)
        r.log = lambda *a, **k: self.logged.append((a, k))
        return r

    def setUp(self):
        self.logged = []

    def test_sets_and_answers(self):
        img = image({0x0148: IPO_BIT})
        r = self.runner(SimPort(img))
        rep = r.control_answer({"cmd": "frontend"})
        self.assertTrue(rep["ok"], rep)
        self.assertEqual([w["addr"] for w in rep["written"]], ["0148"])
        self.assertEqual(img[0x0148], 0)
        self.assertEqual(r.frontend_state, "set")

    def test_check_writes_nothing(self):
        img = image({0x0148: IPO_BIT})
        port = SimPort(img)
        rep = self.runner(port).control_answer({"cmd": "frontend", "check": True})
        self.assertTrue(rep["ok"])
        self.assertEqual(img[0x0148], IPO_BIT)
        self.assertFalse([f for f in port.frames if f[4] == 0xBC])

    def test_read_failure_is_code_read(self):
        rep = self.runner(SimPort(image(), silent=True)).control_answer({"cmd": "frontend"})
        self.assertEqual((rep["ok"], rep["code"]), (False, "read"))

    def test_a_radio_that_does_not_take_the_write_is_not_applied(self):
        rep = self.runner(SimPort(image({0x0148: IPO_BIT}), stuck=True)).control_answer({"cmd": "frontend"})
        self.assertEqual((rep["ok"], rep["code"]), (False, "not-applied"))

    def test_memory_mode_is_refused(self):
        rep = self.runner(SimPort(image({0x0068: 0x00}))).control_answer({"cmd": "frontend"})
        self.assertEqual((rep["ok"], rep["code"]), (False, "refused"))

    def test_not_while_a_frame_is_keyed(self):
        port = SimPort(image({0x0148: IPO_BIT}))
        r = self.runner(port)
        r.frame_busy = lambda: True
        rep = r.control_answer({"cmd": "frontend"})
        self.assertEqual((rep["ok"], rep["code"]), (False, "refused"))
        self.assertEqual(port.frames, [])

    def test_no_dial_in_the_answer(self):
        rep = self.runner(SimPort(image({0x0148: IPO_BIT}))).control_answer({"cmd": "frontend"})
        text = repr(rep)
        self.assertNotIn("hz", text.lower().replace("bhz", ""))


class UnitWrite(unittest.TestCase):
    """DrawsUnit.write_eeprom runs EEPROM_WRITE_PI_PROG itself against a fake rigctld on loopback."""

    def run_prog(self, stdin, port, lock_dir):
        prog = radio_head.EEPROM_WRITE_PI_PROG.replace("127.0.0.1\", 4532", f"127.0.0.1\", {port}") \
            .replace("/run/lock/draws-tx.lock", os.path.join(lock_dir, "lock"))
        return subprocess.run([sys.executable, "-I", "-c", prog], input=stdin, capture_output=True, text=True, timeout=20)

    reply = b"0x00 \n"   # the radio's one-byte acknowledgement as rigctld prints it

    def fake_rigctld(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        got = []

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                data = b""
                while not data.endswith(b"\n"):
                    d = c.recv(256)
                    if not d:
                        break
                    data += d
                got.append(data)
                c.sendall(self.reply)
                c.close()
        threading.Thread(target=serve, daemon=True).start()
        return srv, got

    def test_the_pi_program_sends_one_bc_line_for_a_front_end_pair(self):
        import tempfile
        srv, got = self.fake_rigctld()
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
                r = self.run_prog("0148 20 41\n", srv.getsockname()[1], d)
        finally:
            srv.close()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("WROTE 0148"))
        self.assertEqual(got, [b"\\send_raw 1 0x01:0x48:0x20:0x41:0xBC\n"])

    def test_the_pi_program_refuses_every_other_pair(self):
        import tempfile
        srv, got = self.fake_rigctld()
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
                for line in ("007C 00 65\n", "007D 00 32\n", "0068 00 00\n", "0000 00 00\n", "0149 00 00\n", "0148 BE 41\n", "0148 08 41\n", "0148 20 BE\n",
                             "00BE 00 00\n", "0148 20\n", "0148 20 41 00\n", "zzzz 00 00\n", "0148 2 41\n", "", "1FFE 00 00\n"):
                    r = self.run_prog(line, srv.getsockname()[1], d)
                    self.assertEqual(r.returncode, 2, repr(line))
        finally:
            srv.close()
        self.assertEqual(got, [], "a refused write sends nothing")

    def test_the_caller_refuses_before_ssh(self):
        u = radio_head.DrawsUnit.__new__(radio_head.DrawsUnit)
        u._pi_run = lambda *a: self.fail("a refused write reaches no ssh")
        for a, d1, d2 in ((0x0068, 0, 0), (0x0148, 0xBE, 0), (0x0148, 0x08, 0), (0x0000, 0, 0)):
            with self.assertRaises(Refused):
                u.write_eeprom(a, d1, d2)

    def test_a_write_the_radio_did_not_acknowledge_is_an_error(self):
        """Measured on Har (2026-12-09): the FT-857D acknowledges a BC with one byte; left unread it puts the next read one byte off."""
        u = radio_head.DrawsUnit.__new__(radio_head.DrawsUnit)
        u._pi_run = lambda *a: "WROTE 0148 " + b"No answer\n".hex() + "\n"
        with self.assertRaises(radio_head.CatError):
            u.write_eeprom(0x0148, 0x20, 0x41)
        u._pi_run = lambda *a: "WROTE 0148 " + b"0x00 \n".hex() + "\n"
        self.assertTrue(u.write_eeprom(0x0148, 0x20, 0x41).startswith("WROTE 0148"))

    def test_the_unit_offers_the_set_through_the_adapter(self):
        calls = []
        u = types.SimpleNamespace(write_eeprom=lambda *a: calls.append(a),
                                  read_eeprom=lambda addrs: {a: (0, 0x41) for a in addrs})
        a = frontend_set.Unit(u)
        a.write(0x0148, 0, 0x41)
        self.assertEqual(calls, [(0x0148, 0, 0x41)])


if __name__ == "__main__":
    unittest.main()
