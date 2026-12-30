#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/radio_drivers.py, the station controller's radio drivers (D16), against
simulated radios (tests/radio_sims.py), and the harness test of stage 2's done-when: a second
receiver added as a row in the radio table with a simulated driver, with no change to the core or
the kiosk.

  cd tests && python3 -m unittest test_radio_drivers

No radio is touched: every port is a simulator in memory or on a pty. The frequencies are
made-up test values, not anyone's channel.
"""
import json
import os
import pathlib
import random
import re
import sys
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import radio_drivers as rd  # noqa: E402
from radio_sims import SIMS, PtyRadio, SimCIV, SimPCR, SimPort  # noqa: E402
import test_gale_rx as T  # noqa: E402  (the gale-rx harness: fixtures, fakes, the tool runner)

FILES = os.path.join(REPO, "plans", "radios")
NET_HZ = 14_234_560
NET2_HZ = 7_123_450
BAD_08_HZ = 10_850_000  # 5-byte packed BCD 01 08 50 00: carries byte 08
KEYING = {"icom-civ": lambda f: len(f) > 4 and f[4] == 0x1C,
          "kenwood-ascii": lambda f: f[:2] in (b"TX", b"RX", b"VX"),
          "kenwood-om": lambda f: f[:2] in (b"TX", b"RX", b"VX", b"MX"),
          "yaesu-ascii": lambda f: f[:2] in (b"TX", b"RX", b"VX"),
          "yaesu-5byte": lambda f: 0x08 in f,
          "icom-pcr": lambda f: f.startswith(b"K1")}  # no keying command: K1, the sub receiver, is the refusal


def spec(name):
    return rd.parse_radio_file(pathlib.Path(FILES, name).read_bytes(), name)


def all_specs():
    return {n: spec(n) for n in sorted(os.listdir(FILES))}


def readable_specs():
    """The files whose family reads back: every one but a set-only family's (icom-pcr)."""
    return {n: s for n, s in all_specs().items() if not rd.is_set_only(s)}


def drv_on(s, **sim_kw):
    sim = SIMS[s["family"]](**sim_kw)
    if s["family"] == "icom-civ":
        sim.addr = int(s["address"], 16)
    port = SimPort(sim)
    d = rd.open_driver(s, port=port)
    d._idle_until = 0.0
    return d, sim, port


class DataFiles(unittest.TestCase):
    """One data file per radio: each parses, names its family, and holds no frequency, call or serial."""

    def test_every_file_parses_and_every_family_has_one(self):
        specs = all_specs()
        self.assertEqual({s["family"] for s in specs.values()}, set(rd.FAMILIES))
        for n, s in specs.items():
            self.assertEqual(set(s["modes"]), {"DIG"}, n)

    def test_hardware_test_status(self):
        for n, s in all_specs().items():
            self.assertEqual(s["tested"], n in ("ft897d.json", "pcr2500.json"), n)
            if not s["tested"]:
                self.assertIsNone(s["tested_on"])
                self.assertTrue(any(x.startswith("Untested") for x in s["sources"]), n)

    def test_ft897d_matches_gale_keys_dig_byte_and_the_old_constants(self):
        import radio_mode
        s = spec("ft897d.json")
        self.assertEqual(int(s["modes"]["DIG"]["code"], 16), radio_mode.MODES["DIG"])
        self.assertEqual((s["baud"], s["stop_bits"], s["tune_order"]), (4800, 2, ["freq", "mode", "freq"]))
        self.assertEqual(s["settle_s"], {"resync_idle": 0.3, "ack": 0.3, "reply_quiet": 0.05, "reply": 0.5,
                                         "write": 0.5, "after_set": 0})
        self.assertEqual(s["quirks"], {"ack_byte": True, "mode_mask": "7F"})

    def test_no_frequency_call_or_serial(self):
        """No number of four or more digits standing alone (a frequency in Hz, kHz or MHz, or a
        serial), no decimal, and no call sign shape, in any data file. A model name such as
        IC-7300 is not standing alone."""
        for n in os.listdir(FILES):
            text = pathlib.Path(FILES, n).read_text()
            obj = json.loads(text)
            if n == "k3s.json":  # The exact product name looks like a call. Still check every other field.
                self.assertEqual(obj.pop("model"), "Elecraft K3S")
            nums = [v for v in _walk(obj) if isinstance(v, (int, float)) and not isinstance(v, bool)]
            self.assertTrue(all(v in rd.BAUDS or v <= 11 for v in nums), (n, "a number outside the schema"))
            for v in _walk(obj):
                if isinstance(v, str):
                    self.assertNotRegex(v, r"(?<![A-Za-z0-9-])\d{4,}(?![A-Za-z0-9])", n)
                    self.assertNotRegex(v, r"\d+\.\d+", n)
                    self.assertNotRegex(v, r"\b[AKNW][A-Z]?\d[A-Z]{1,3}\b", n)

    def test_refused_files(self):
        base = json.loads(pathlib.Path(FILES, "ic7300.json").read_text())
        y5 = json.loads(pathlib.Path(FILES, "ft897d.json").read_text())
        kw = json.loads(pathlib.Path(FILES, "ts590sg.json").read_text())
        cases = [(dict(base, address="BE"), "address"), (dict(base, address="E0"), "address"),
                 (dict(base, extra=1), "exactly the fields"), (dict(base, family="radio.dll"), "family"),
                 (dict(base, tested=True), "tested_on"), (dict(base, baud=4801), "baud"),
                 (dict(base, modes={"USB": base["modes"]["DIG"]}), "modes"),
                 (dict(base, tune_order=["freq", "mode"]), "tune_order"),
                 (dict(base, tune_order=["freq", "data", "mode"]), "tune_order"),
                 (dict(base, modes={"DIG": {"code": "01", "data": [{"set": "1C0001", "read": "1A06",
                                                                     "expect": "00"}]}}), "modes.DIG"),
                 (dict(kw, modes={"DIG": {"code": "2", "data": [{"set": "TX", "read": "DA", "expect": "DA1"}]}}),
                  "modes.DIG"),
                 (dict(y5, modes={"DIG": {"code": "08", "data": []}}), "PTT on"),
                 (dict(y5, address="01"), "address"), (dict(base, quirks={}), "quirks"),
                 (dict(base, settle_s=dict(base["settle_s"], reply=60)), "settle_s")]
        for obj, why in cases:
            with self.assertRaisesRegex(rd.Refused, why, msg=why):
                rd.parse_radio_file(json.dumps(obj).encode(), "x.json")
        with self.assertRaisesRegex(rd.Refused, "not JSON"):
            rd.parse_radio_file(b"{", "x.json")


def _walk(o):
    if isinstance(o, dict):
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)
    else:
        yield o


class Families(unittest.TestCase):
    """Each family against its simulated radio: set, read back, compare; refusals; the guard."""

    def test_tune_sets_and_reads_back_every_radio(self):
        for n, s in readable_specs().items():
            d, sim, port = drv_on(s)
            self.assertEqual(d.tune(NET_HZ, "DIG"), (NET_HZ, "DIG"), n)
            self.assertEqual(sim.freq, NET_HZ, n)
            want = s["modes"]["DIG"]["code"]
            self.assertEqual(f"{sim.mode:02X}" if isinstance(sim.mode, int) else sim.mode, want, n)
            if s["modes"]["DIG"]["data"]:
                self.assertTrue(sim.data, f"{n}: data mode set up")
            for f in sim.frames:
                self.assertNotIn(0xBE, f, n)
                self.assertFalse(KEYING[s["family"]](f), (n, f))

    def test_tune_order_is_the_files(self):
        d, sim, _ = drv_on(spec("ic7300.json"))
        d.tune(NET_HZ, "DIG")
        cmds = [f[4] for f in sim.frames if f[2] == sim.addr]
        self.assertEqual(cmds[:3], [0x05, 0x06, 0x1A], "frequency, mode, then data mode")
        d, sim, _ = drv_on(spec("ft897d.json"))
        d.tune(NET_HZ, "DIG")
        self.assertEqual([f[4] for f in sim.frames], [0x01, 0x07, 0x01, 0x03])

    def test_data_mode_off_reads_back_as_usb(self):
        """A CI-V mode set turns data mode off; read back without it is USB, not DIG."""
        d, sim, _ = drv_on(spec("ic7300.json"))
        d.set_freq(NET_HZ)
        d.set_mode("DIG")
        self.assertEqual(d.read(), (NET_HZ, "USB"))
        d.data_setup("DIG")
        self.assertEqual(d.read(), (NET_HZ, "DIG"))
        d, sim, _ = drv_on(spec("ts590sg.json"))
        d.set_freq(NET_HZ)
        d.set_mode("DIG")
        self.assertEqual(d.read(), (NET_HZ, "USB"))

    def test_wrong_readback_is_returned_for_the_caller_to_compare(self):
        for n, s in readable_specs().items():
            d, sim, _ = drv_on(s, fault="wrong-readback")
            hz, mode = d.tune(NET_HZ, "DIG")
            self.assertNotEqual(hz, NET_HZ, n)

    def test_a_silent_radio_is_a_cat_error(self):
        for n, s in all_specs().items():
            d, sim, _ = drv_on(s, mute=True)
            with self.assertRaises(rd.CatError, msg=n):
                d.identify() if rd.is_set_only(s) else d.read()

    def test_refusals_by_the_radio(self):
        d, sim, _ = drv_on(spec("ic7300.json"), fault="nak-data")
        with self.assertRaisesRegex(rd.CatError, "NAK"):
            d.tune(NET_HZ, "DIG")
        d, sim, port = drv_on(spec("ts590sg.json"))
        port.pending += b"?;"
        with self.assertRaisesRegex(rd.CatError, "refused"):
            d.set_freq(NET_HZ)

    def test_settable(self):
        for n, s in all_specs().items():
            self.assertIsNone(rd.settable(s, NET_HZ, "DIG"), n)
            for hz, mode in ((NET_HZ, "USB"), (NET_HZ, "FM"), (1_000_000, "DIG"), (31_000_000, "DIG")):
                self.assertIsNotNone(rd.settable(s, hz, mode), (n, hz, mode))
            self.assertEqual(rd.settable(s, BAD_08_HZ, "DIG") is None, s["family"] != "yaesu-5byte", n)

    def test_keying_refused_in_code_and_nothing_written(self):
        frames = {"icom-civ": [bytes.fromhex("FEFE94E01C0001FD"), bytes.fromhex("FEFE94E01C00FD"),
                               bytes.fromhex("FEFE94E01A0501FD"), bytes.fromhex("FEFE94E00701FD"),
                               bytes.fromhex("FEFE00E00501FD"), bytes.fromhex("FEFE94E0BEFD")],
                  "kenwood-ascii": [b"TX;", b"TX0;", b"RX;", b"VX1;", b"FA00014234560;TX;", b"EX0010000;"],
                  "kenwood-om": [b"TX;", b"TX1;", b"RX;", b"VX1;", b"MX1;", b"OM0D;TX;", b"OM1D;",
                                 b"OM02;", b"MD2;", b"DA1;", b"PC100;", b"AN1;"],
                  "yaesu-ascii": [b"TX1;", b"TX;", b"VX1;", b"EX0620;", b"MD0C;TX1;"],
                  "yaesu-5byte": [bytes([0, 0, 0, 0, 0x08]), bytes([0x08, 0, 0, 0, 0x03]), bytes([0, 0, 0, 0, 0x88]),
                                  bytes([0x0A, 0, 0, 0, 0xBE])],
                  "icom-pcr": [b"K10014234560010000\n", b"K0003123456010000\n", b"K00014234560020000\n",
                               b"K00014234560010100\n", b"H100\n", b"G301\n", b"G0?", b"K00014234560010000\r\n",
                               b"K00050100000010000\n", b"\xbe\n", b"G0?\nK1?\n"]}
        for n, s in all_specs().items():
            d, sim, port = drv_on(s)
            for f in frames[s["family"]]:
                with self.assertRaises(rd.Refused, msg=(n, f)):
                    d._write_frame(f)
            self.assertEqual(bytes(port.written), b"", n)

    def test_fuzz_nothing_keying_and_no_be_reaches_any_radio(self):
        rnd = random.Random(16)
        for n, s in all_specs().items():
            d, sim, port = drv_on(s)
            fam = s["family"]
            for _ in range(4000):
                if fam in ("kenwood-ascii", "kenwood-om", "yaesu-ascii"):
                    f = (rnd.choice(["TX", "RX", "VX", "FA", "MD", "OM", "DA", "EX", "IF", "AI"])
                         + "".join(rnd.choice("0123456789ABCD") for _ in range(rnd.randrange(0, 12))) + ";").encode()
                elif fam == "icom-pcr":
                    f = (rnd.choice(["K0", "K1", "H1", "G0", "G3", "J41", "I0", "I1", "\xbe"])
                         + "".join(rnd.choice("0123456789ABF?") for _ in range(rnd.randrange(0, 17)))
                         + rnd.choice(["\n", "\r\n", ""])).encode("latin-1")
                elif fam == "icom-civ":
                    f = bytes([0xFE, 0xFE, d.addr, 0xE0, rnd.choice([0x03, 0x04, 0x05, 0x06, 0x1A, 0x1C, 0x07, 0xBE])]
                              + [rnd.randrange(256) for _ in range(rnd.randrange(0, 6))] + [0xFD])
                else:
                    f = bytes(rnd.randrange(256) for _ in range(5))
                try:
                    d._write_frame(f)
                except rd.Refused:
                    pass
                port.pending.clear()
            self.assertNotIn(0xBE, bytes(port.written), n)
            for f in sim.frames:
                self.assertFalse(KEYING[fam](f), (n, f))

    def test_the_guard_runs_on_every_family(self):
        import cat_guard
        seen, orig = [], cat_guard.check_frame

        def spy(b):
            seen.append(bytes(b))
            return orig(b)
        cat_guard.check_frame = spy
        try:
            for n, s in all_specs().items():
                seen.clear()
                d, sim, port = drv_on(s)
                if rd.is_set_only(s):
                    d.identify()
                    d.set(NET_HZ, "DIG")
                    d.confirm()
                else:
                    d.tune(NET_HZ, "DIG")
                self.assertEqual(bytes(port.written), b"".join(seen), f"{n}: every byte written went through the guard")
        finally:
            cat_guard.check_frame = orig

    def test_the_moved_code_sends_what_gale_rx_sent(self):
        """The FT-897D's frames are the ones gale-rx's own code built (OM p.65 examples)."""
        d, sim, port = drv_on(spec("ft897d.json"))
        d.set_freq(NET_HZ)
        d.set_mode("DIG")
        d.read_freq_mode()
        d.read_rx_status()
        self.assertEqual(bytes(port.written), bytes.fromhex("0142345601" "0A00000007" "0000000003" "00000000E7"))
        self.assertEqual(d.acks, 2)


class PalProfiles(unittest.TestCase):
    """Wire expectations independent of the data files and of the simulators."""

    def test_icom_addresses_frequency_width_and_data_readback(self):
        # PC-ALE-PAL 67ff773, IcomRadioAddress, restricted to HF radios.
        addresses = {"ic735": "04", "ic706": "48", "ic706mkii": "4E", "ic706mkiig": "58", "ic718": "5E",
                     "ic746": "56", "ic756": "50", "ic756pro": "5C", "ic7000": "70", "ic7100": "88",
                     "ic7200": "76", "ic7300": "94", "ic7600": "7A", "ic7610": "98", "ic7700": "74",
                     "ic7800": "6A", "ic7850": "8E", "ic7851": "8E"}
        for name, addr in addresses.items():
            with self.subTest(name=name):
                d, sim, _ = drv_on(spec(name + ".json"))
                self.assertEqual(d.tune(14_250_000, "DIG"), (14_250_000, "DIG"))
                freq = "0500002514" if name == "ic735" else "050000251400"
                data = name in ("ic7100", "ic7300", "ic7600", "ic7610", "ic7700", "ic7800", "ic7850", "ic7851")
                bodies = [freq, "0601", "1A060101", "03", "04", "1A06"] if data else [freq, "0601", "03", "04"]
                self.assertEqual(sim.frames, [bytes.fromhex(f"FEFE{addr}E0{body}FD") for body in bodies])
                if data:
                    sim.data = False
                    self.assertEqual(d.read(), (14_250_000, "USB"))

    def test_yaesu_dial_mode_and_read(self):
        for name in ("ft817", "ft857", "ft897", "ft991"):
            with self.subTest(name=name):
                d, sim, _ = drv_on(spec(name + ".json"))
                self.assertEqual(d.tune(14_250_000, "DIG"), (14_250_000, "DIG"))
                if name == "ft991":
                    self.assertEqual(sim.frames, [b"FA014250000;", b"MD0C;", b"FA014250000;", b"FA;", b"MD0;"])
                else:
                    self.assertEqual(sim.frames, [bytes.fromhex(f) for f in
                                                  ("0142500001", "0A00000007", "0142500001", "0000000003")])

    def test_kenwood_and_elecraft_commands(self):
        for name in ("ts480", "ts590", "ts890", "ts990", "k2", "k3", "k3s", "kx2", "kx3"):
            with self.subTest(name=name):
                s = spec(name + ".json")
                d, sim, port = drv_on(s)
                self.assertEqual(d.tune(14_250_000, "DIG"), (14_250_000, "DIG"))
                if name in ("ts890", "ts990"):
                    rest = [b"OM0D;", b"FA;", b"OM0;"]
                elif name == "ts590":
                    rest = [b"MD2;", b"DA1;", b"FA;", b"MD;", b"DA;"]
                else:
                    rest = [b"MD2;", b"FA;", b"MD;"]
                self.assertEqual(sim.frames, [b"FA00014250000;"] + rest)
                if name.startswith("k"):
                    settings = (4800, 2) if name == "k2" else (38400, 1)
                    self.assertEqual((s["baud"], s["stop_bits"]), settings)
                    port.written.clear()
                    for f in (b"PC100;", b"AN1;", b"DA1;", b"OM0D;", b"TX;", b"RX;"):
                        with self.assertRaises(rd.Refused):
                            d._write_frame(f)
                    self.assertEqual(port.written, b"")

    def test_main_band_mode_is_checked(self):
        s = spec("ts990.json")
        d, sim, _ = drv_on(s)
        self.assertEqual(d.read()[1], "USB")
        sim.mode = "C"
        self.assertEqual(d.read()[1], "LSB-D1")
        with unittest.mock.patch.object(sim, "handle", side_effect=[b"FA00014250000;", b"OM1D;"]), \
                self.assertRaisesRegex(rd.CatError, "read mode"):
            d.read()
        for change in ({"modes": {"DIG": {"code": "2", "data": []}}},
                       {"modes": spec("ts590.json")["modes"], "tune_order": ["freq", "mode", "data"]},
                       {"quirks": {"freq_digits": 9}}, {"quirks": {"freq_digits": 11.0}}):
            with self.assertRaises(rd.Refused):
                rd.parse_radio_file(json.dumps(dict(s, **change)), "bad.json")


class IC746PRO(unittest.TestCase):
    """plans/radios/ic746pro.json (issue #169): CI-V at address 66, a 5-byte frequency field, DIG as USB with no
    data command. Untested on the radio: the file says so, and its walk settles it."""

    def setUp(self):
        self.s = spec("ic746pro.json")

    def test_the_file(self):
        s = self.s
        self.assertEqual((s["family"], s["address"], s["baud"], s["quirks"]),
                         ("icom-civ", "66", 19200, {"controller_address": "E0", "freq_bytes": 5}))
        self.assertEqual(s["modes"], {"DIG": {"code": "01", "data": []}})
        self.assertEqual(s["read_modes"], {"00": "LSB", "01": "USB", "02": "AM", "03": "CW", "04": "RTTY",
                                           "05": "FM", "07": "CW-R", "08": "RTTY-R"})
        self.assertEqual(s["tune_order"], ["freq", "mode"])
        self.assertEqual((s["tested"], s["tested_on"]), (False, None))
        text = " ".join(s["sources"])
        for fact in ("ic746.c", "icom_defs.h", "LGPL", "baud", "1A 06", "filter byte"):
            self.assertIn(fact, text)

    def test_set_and_read_back_dig_on_two_frequencies(self):
        d, sim, port = drv_on(self.s)
        self.assertEqual(sim.addr, 0x66)
        for hz in (NET_HZ, NET2_HZ):
            self.assertEqual(d.tune(hz, "DIG"), (hz, "DIG"))
            self.assertEqual((sim.freq, sim.mode, sim.data), (hz, 0x01, False))
        mine = [f for f in sim.frames if f[2] == 0x66]
        self.assertEqual({f[3] for f in mine}, {0xE0})
        sets = [f for f in mine if f[4] == 0x05]
        self.assertEqual(len(sets[0]), 6 + 5, "a 5-byte frequency field")
        self.assertEqual(bytes(sets[0][5:10]), rd.civ_bcd(NET_HZ, 5))
        self.assertNotIn(0x1A, [f[4] for f in mine], "no data command: the file names none")
        self.assertNotIn(0x1C, [f[4] for f in mine], "never a transmit command")
        self.assertNotIn(0xBE, bytes(port.written))

    def test_another_mode_reads_back_as_its_name_not_dig(self):
        d, sim, _ = drv_on(self.s, mode=0x03)
        self.assertEqual(d.read()[1], "CW")
        sim.mode = 0x06
        self.assertEqual(d.read()[1], "RAW06")

    def test_refusals(self):
        d, sim, port = drv_on(self.s)
        for hz, mode in ((NET_HZ, "USB"), (NET_HZ, "LSB"), (1_000_000, "DIG"), (31_000_000, "DIG")):
            self.assertIsNotNone(rd.settable(self.s, hz, mode), (hz, mode))
        for f in (bytes.fromhex("FEFE66E01C0001FD"), bytes.fromhex("FEFE66E01C00FD"),
                  bytes.fromhex("FEFE66E01A0601FD"), bytes.fromhex("FEFE66E01A06FD"),  # 1A 06: not in the file
                  bytes.fromhex("FEFE66E00600FD"), bytes.fromhex("FEFE94E00301FD"), bytes.fromhex("FEFE66E0BEFD"),
                  bytes.fromhex("FEFE66E00500001000FD")):  # 4 bytes: the field is 5
            with self.assertRaises(rd.Refused, msg=f.hex()):
                d._write_frame(f)
        self.assertEqual(bytes(port.written), b"")

    def test_a_radio_that_naks_1a06_still_tunes_dig(self):
        """The simulator's nak-1a06 mode: a radio with no data mode command. The file sends none, so DIG tunes."""
        d, sim, _ = drv_on(self.s, fault="nak-1a06")
        self.assertEqual(d.tune(NET_HZ, "DIG"), (NET_HZ, "DIG"))
        ic7300, sim2, _ = drv_on(spec("ic7300.json"), fault="nak-1a06")
        with self.assertRaisesRegex(rd.CatError, "NAK"):
            ic7300.tune(NET_HZ, "DIG")

    def test_the_wrong_address_is_silence(self):
        d, sim, _ = drv_on(self.s)
        sim.addr = 0x94
        with self.assertRaises(rd.CatError):
            d.read()

    def test_1c_is_never_sent_under_fuzz(self):
        rnd = random.Random(746)
        d, sim, port = drv_on(self.s)
        for _ in range(3000):
            f = bytes([0xFE, 0xFE, 0x66, 0xE0, rnd.choice([0x03, 0x04, 0x05, 0x06, 0x1A, 0x1C, 0xBE])]
                      + [rnd.randrange(256) for _ in range(rnd.randrange(0, 7))] + [0xFD])
            try:
                d._write_frame(f)
            except rd.Refused:
                pass
            port.pending.clear()
        self.assertFalse(any(len(f) > 4 and f[4] == 0x1C for f in sim.frames))
        self.assertNotIn(0xBE, bytes(port.written))


class PCR2500(unittest.TestCase):
    """plans/radios/pcr2500.json and the icom-pcr family (issue #172): set-only, receive-only rows only. One K0
    frame per set, confirmed by G000; read() and tune() refuse; the allow-list holds under fuzz."""

    def setUp(self):
        self.s = spec("pcr2500.json")

    def test_the_file(self):
        s = self.s
        self.assertEqual(set(json.loads(pathlib.Path(FILES, "pcr2500.json").read_text())), rd.FILE_KEYS)
        self.assertEqual((s["family"], s["model"], s["address"], s["baud"], s["stop_bits"], s["quirks"]),
                         ("icom-pcr", "Icom IC-PCR2500", None, 38400, 1, {}))
        self.assertEqual(s["modes"], {"DIG": {"code": "01", "data": []}})
        self.assertEqual((s["read_modes"], s["tune_order"]), ({}, ["freq", "mode"]))
        self.assertTrue(s["tested"])
        self.assertIn("alpha-01", s["tested_on"])
        self.assertEqual(s["settle_s"]["reply"], 0.4)
        self.assertEqual(s["settle_s"]["after_set"], 0)
        self.assertEqual(s["settle_s"]["cat"], 0.016)
        text = " ".join(s["sources"])
        for fact in ("IC-PCR1500/PCR2500 Instruction Manual", "pp. 136-137", "rigs/pcr", "LGPL", "Reference only",
                     "CAT from the K0 write to G000", "Audio settle after a set is indeterminate"):
            self.assertIn(fact, text)
        self.assertTrue(rd.is_set_only(s))
        self.assertTrue(rd.FAMILIES["icom-pcr"].set_only)
        self.assertFalse(any(rd.FAMILIES[f].set_only for f in rd.FAMILIES if f != "icom-pcr"))

    IDENTIFY = b"G300\nH101\nG300\nG0?\nJ4100\n"

    def test_identify_set_and_confirm(self):
        d, sim, port = drv_on(self.s, signal=0x3A)
        d.identify()
        self.assertEqual(bytes(port.written), self.IDENTIFY,
                         "auto update off, power on, auto update off again, the check, squelch open")
        self.assertEqual(sim.squelch_level, "00", "J4100: the squelch fully open")
        port.written.clear()
        took = d.set(NET_HZ, "DIG")
        self.assertGreaterEqual(took, 0)
        self.assertEqual(bytes(port.written), b"K0" + f"{NET_HZ:010d}".encode() + b"010000\n", "one K0 frame")
        self.assertEqual((sim.freq, sim.mode), (NET_HZ, "01"))
        self.assertEqual(d.confirm(), {"confirm": "G000", "squelch": "open", "signal": 0x3A})
        sim.squelch_open = False
        self.assertEqual(d.confirm()["squelch"], "closed")
        self.assertEqual((d.unsolicited, d.resynced), (0, 0), "auto update off: nothing skipped")

    def test_a_radio_left_in_auto_update(self):
        """As found on the radio: status frames streamed with no CR LF between them, the answers unterminated in the
        stream, no answer to H101, and the first burst starting mid-frame. identify sends G300 first, takes its G000
        from the stream, drains the frame in flight, and from then on every answer is the first frame back."""
        d, sim, port = drv_on(self.s, auto_update=True, signal=0x3A)
        d.identify()
        self.assertEqual(bytes(port.written), self.IDENTIFY)
        self.assertFalse(sim.auto_update, "G300 turned it off")
        self.assertEqual(sim.unsolicited, sim.AUTO_STATUS_FRAMES + 1, "one burst ahead of G300's G000, one frame after")
        self.assertEqual(d.unsolicited, sim.AUTO_STATUS_FRAMES, "the status frames skipped ahead of G000")
        self.assertEqual(d.resynced, len(sim.AUTO_CUT_TAIL) + 4, "the cut frame's tail, and the frame in flight")
        d.set(NET_HZ, "DIG")
        self.assertEqual(d.confirm(), {"confirm": "G000", "squelch": "open", "signal": 0x3A})
        self.assertEqual(d.unsolicited, sim.AUTO_STATUS_FRAMES, "none after G300")
        self.assertEqual(sim.freq, NET_HZ)

    def test_the_bytes_found_on_the_radio_parse_as_frames(self):
        """The stream as seen on the radio, unterminated, then an answer: every status frame is skipped."""
        d, sim, port = drv_on(self.s)
        stream = b"I080I480I100I500I280I680NE1000" + b"0" * 32 + b"NE1100" + b"0" * 31 + b"G000"
        port.pending += stream
        self.assertEqual(d._answer("G0", "test"), "G000")
        self.assertEqual(d.unsolicited, 8)
        port.pending += b"\r\nI004\r\n"
        self.assertEqual(d._frame("test"), "I004", "CR LF or none, the same frames")
        self.assertIsNone(d._frame("test"), "nothing more: no frame, no error")

    def test_a_radio_that_does_not_answer_the_first_g300(self):
        d, sim, port = drv_on(self.s)
        orig = sim.handle
        seen = []

        def handle(f):
            seen.append(f)
            return b"" if len(seen) == 1 else orig(f)
        sim.handle = handle
        d.identify()
        self.assertEqual(bytes(port.written), self.IDENTIFY, "the second G300 is answered")

    def test_a_radio_that_keeps_streaming_fails_identify(self):
        d, sim, port = drv_on(self.s, auto_update=True)

        class Endless(type(port)):
            def read(self, n):  # the radio's answers, then status frames for ever
                return super().read(n) or (b"I080" * 16)[:n]
        port.__class__ = Endless
        with unittest.mock.patch.object(rd, "PCR_RESYNC_S", 0.05), \
                self.assertRaisesRegex(rd.CatError, "kept sending .* auto update did not stop"):
            d.identify()

    def test_only_status_frames_are_skipped(self):
        d, sim, port = drv_on(self.s)
        for junk in (b"H100\r\n", b"K0\r\n", b"I1\r\n", b"NX", b"I08Z", b"NE" + b"0" * (rd.PCR_SCOPE_MAX + 1)):
            # a stray frame that is no status frame, or bytes that are no frame, ahead of the answer: never skipped
            orig = sim.handle
            sim.handle = lambda f, junk=junk, orig=orig: junk + orig(f)
            with self.assertRaisesRegex(rd.CatError, "misshapen", msg=junk):
                d.identify()
            sim.handle = orig
        sim.handle = lambda f, orig=sim.handle: b"I120\r\n" * (rd.PCR_UNSOLICITED_MAX + 1) + orig(f)
        with self.assertRaisesRegex(rd.CatError, "status frames and no answer"):
            d.identify()

    def test_read_and_tune_refuse_and_write_nothing(self):
        d, sim, port = drv_on(self.s)
        for call in (d.read, lambda: d.tune(NET_HZ, "DIG")):
            with self.assertRaisesRegex(rd.Refused, "set-only"):
                call()
        self.assertEqual(bytes(port.written), b"", "no frame for a read back that cannot exist")

    def test_g001_is_a_cat_error(self):
        d, sim, port = drv_on(self.s, fault="reject")
        with self.assertRaisesRegex(rd.CatError, "G001"):
            d.set(NET_HZ, "DIG")
        d, sim, port = drv_on(self.s, fault="reject-identify")
        with self.assertRaisesRegex(rd.CatError, "G001"):
            d.identify()

    def test_the_settle_delay_is_in_the_cat_time(self):
        d, sim, port = drv_on(self.s, settle_s=0.05)
        self.assertGreaterEqual(d.set(NET2_HZ, "DIG"), 0.05)

    def test_settable(self):
        self.assertIsNone(rd.settable(self.s, NET_HZ, "DIG"))
        for hz, mode in ((NET_HZ, "USB"), (1_000_000, "DIG"), (31_000_000, "DIG"), (NET_HZ + 0.5, "DIG")):
            self.assertIsNotNone(rd.settable(self.s, hz, mode), (hz, mode))

    def test_the_allow_list(self):
        d, sim, port = drv_on(self.s)
        for f in (b"H101\n", b"H1?\n", b"G300\n", b"G0?\n", b"I0?\n", b"I1?\n", b"J4100\n", b"J41FF\n",
                  rd.pcr_k0(NET_HZ)):
            self.assertEqual(d.check_frame(f), f)
        for f in (b"K1" + rd.pcr_k0(NET_HZ)[2:], b"H100\n", b"G301\n", b"J4200\n", b"J41GG\n", b"K0\n",
                  b"H101", b"H101\r\n", b"G0?\nG0?\n", b"\xbe\n", b"LD8200\n"):
            with self.assertRaises(rd.Refused, msg=f):
                d._write_frame(f)
        self.assertEqual(bytes(port.written), b"")
        with self.assertRaisesRegex(rd.Refused, "K1"):
            d._write_frame(b"K1" + rd.pcr_k0(NET_HZ)[2:])

    def test_fuzz_no_be_no_k1_hf_only(self):
        rnd = random.Random(172)
        d, sim, port = drv_on(self.s)
        for _ in range(5000):
            kind = rnd.randrange(3)
            if kind == 0:  # a K0 or K1 with any 10 digits and any mode, filter and tail
                f = (rnd.choice(["K0", "K1"]) + f"{rnd.randrange(10 ** 10):010d}"
                     + rnd.choice(["01", "00", "02", "05"]) + rnd.choice(["00", "01", "03"])
                     + rnd.choice(["00", "01"]) + "\n").encode()
            elif kind == 1:  # a K0 on any frequency up to 60 MHz
                f = f"K0{rnd.randrange(60_000_000):010d}010000\n".encode()
            else:
                f = bytes(rnd.choice([0x4B, 0x30, 0x31, 0xBE, 0x0A, 0x3F, 0x47, 0x48, 0x49, 0x4A])
                          for _ in range(rnd.randrange(1, 20)))
            try:
                d._write_frame(f)
            except rd.Refused:
                pass
            port.pending.clear()
        self.assertNotIn(0xBE, bytes(port.written))
        self.assertGreater(len(sim.frames), 100, "the fuzz reached the radio")
        for f in sim.frames:
            self.assertFalse(f.startswith(b"K1"), f)
            if f.startswith(b"K0"):
                hz = int(f[2:12])
                self.assertTrue(rd.FREQ_RANGE_HZ[0] <= hz <= rd.FREQ_RANGE_HZ[1], f)
                self.assertEqual(f[12:], b"010000\n")

    def test_a_set_only_file_on_a_transmit_row_is_refused(self):
        data = pathlib.Path(FILES, "pcr2500.json").read_bytes()
        self.assertEqual(rd.parse_radio_file(data, "pcr2500.json", transmit=False)["family"], "icom-pcr")
        with self.assertRaisesRegex(rd.Refused, "set-only .*receive-only row only"):
            rd.parse_radio_file(data, "pcr2500.json", transmit=True)
        for n in readable_specs():  # a family that reads back is unchanged on a transmit row
            rd.parse_radio_file(pathlib.Path(FILES, n).read_bytes(), n, transmit=True)
        base = json.loads(data)
        for obj, why in ((dict(base, read_modes={"01": "USB"}), "read_modes"),
                         (dict(base, modes={"DIG": {"code": "02", "data": []}}), "modes"),
                         (dict(base, address="01"), "address"), (dict(base, quirks={"x": 1}), "quirks")):
            with self.assertRaisesRegex(rd.Refused, why, msg=why):
                rd.parse_radio_file(json.dumps(obj).encode(), "x.json")

    def test_the_loader_refuses_it_on_a_transmit_row(self):
        import gale_rx
        os.makedirs(os.path.join(REPO, ".t"), exist_ok=True)
        tmp = __import__("tempfile").TemporaryDirectory(dir=os.path.join(REPO, ".t"), prefix="pcr-row-")
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, "radios"))
        for n in ("ft897d.json", "pcr2500.json"):
            p = os.path.join(tmp.name, "radios", n)
            pathlib.Path(p).write_bytes(pathlib.Path(FILES, n).read_bytes())
            os.chmod(p, 0o644)

        def load(rows):
            t = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
            rows(t["radios"])
            p = os.path.join(tmp.name, "radios.json")
            pathlib.Path(p).write_text(json.dumps(t))
            os.chmod(p, 0o644)
            return gale_rx.load_radio_table(p, os.getuid())

        with self.assertRaisesRegex(gale_rx.Refused, "radio ft897d: pcr2500.json: family icom-pcr is set-only"):
            load(lambda rs: rs[0].update(driver_file="pcr2500.json"))  # the transmitter's row
        row = dict(SecondReceiver.ROW, radio="pcr", hfPortDescr="a test IC-PCR2500", driver_file="pcr2500.json")
        radios = load(lambda rs: rs.append(row))
        self.assertEqual(radios["pcr"]["spec"]["family"], "icom-pcr")
        self.assertFalse(radios["pcr"]["transmit"])


class RowPorts(unittest.TestCase):
    """A radio table row names its CAT and PTT ports by /dev/serial/by-id/ path (issue #169); the SCU-17 stays the
    default when it names none. gale_rx's side: the row columns and the CAT port it opens."""

    BYID = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_TESTCIV-if00-port0"
    PTT = "/dev/serial/by-id/usb-Silicon_Labs_CP2102_TESTPTT-if00-port0"

    def setUp(self):
        import gale_rx
        import unittest.mock
        self.rx = gale_rx
        os.makedirs(os.path.join(REPO, ".t"), exist_ok=True)
        self.tmp = __import__("tempfile").TemporaryDirectory(dir=os.path.join(REPO, ".t"), prefix="rowports-")
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name
        os.makedirs(os.path.join(self.d, "radios"))
        for n in ("ft897d.json", "ic746pro.json"):
            p = os.path.join(self.d, "radios", n)
            pathlib.Path(p).write_bytes(pathlib.Path(FILES, n).read_bytes())
            os.chmod(p, 0o644)

    def table(self, **cols):
        t = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        t["radios"][0].update(driver_file="ic746pro.json", hfPortDescr="a test IC-746PRO", **cols)
        p = os.path.join(self.d, "radios.json")
        pathlib.Path(p).write_text(json.dumps(t))
        os.chmod(p, 0o644)
        return self.rx.load_radio_table(p, os.getuid())

    def test_the_columns(self):
        r = self.table(cat_port=self.BYID, ptt_port=self.PTT)["ft897d"]
        self.assertEqual((r["cat_port"], r["ptt_port"], r["spec"]["address"]), (self.BYID, self.PTT, "66"))
        self.assertNotIn("cat_port", self.table()["ft897d"], "no column: the SCU-17's, as before")
        for cols, why in (({"cat_port": "/dev/ttyUSB0"}, "cat_port is not valid"),
                          ({"cat_port": "/dev/serial/by-id/../ttyUSB0"}, "cat_port is not valid"),
                          ({"ptt_port": "/dev/scu17-ptt"}, "ptt_port is not valid"),
                          ({"ptt_port": self.BYID, "cat_port": self.BYID}, "not its cat_port")):
            with self.assertRaisesRegex(self.rx.Refused, why, msg=cols):
                self.table(**cols)
        t = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        t["radios"][1]["cat_port"] = self.BYID  # the ale-scan row
        p = os.path.join(self.d, "radios.json")
        pathlib.Path(p).write_text(json.dumps(t))
        with self.assertRaisesRegex(self.rx.Refused, "cat_port is for a radio with driver gale-rx"):
            self.rx.load_radio_table(p, os.getuid())

    def test_the_row_cat_port_is_checked_and_opened(self):
        import unittest.mock
        radio = PtyRadio(SimCIV(addr=0x66))
        self.addCleanup(radio.close)
        row = self.table(cat_port=self.BYID)["ft897d"]
        conf = dict(self.rx.DEFAULTS)
        with self.assertRaisesRegex(self.rx.Refused, "by-id"):  # a pty is not a by-id link without --test-fakes
            self.rx.open_row_cat(conf, dict(row, cat_port=radio.path), "")
        with unittest.mock.patch.object(self.rx, "FAKES", True):
            drv = self.rx.open_row_cat(conf, dict(row, cat_port=radio.path), "")
            try:
                self.assertEqual(drv.read()[1], "DIG")
            finally:
                drv.close()
            with self.assertRaisesRegex(self.rx.Refused, "hamlib"):
                self.rx.open_row_cat(dict(conf, **{"cat-backend": "hamlib"}), dict(row, cat_port=radio.path), "")

    def test_no_row_port_is_the_scu17_as_before(self):
        import unittest.mock
        row = self.table()["ft897d"]
        with unittest.mock.patch.object(self.rx, "open_cat_port", return_value="scu17") as o:
            self.assertEqual(self.rx.open_row_cat(dict(self.rx.DEFAULTS, **{"cat-port": "/dev/scu17-cat"}), row, "S1"),
                             "scu17")
        o.assert_called_once_with(unittest.mock.ANY, "/dev/scu17-cat", "S1", row["spec"])
        with self.assertRaisesRegex(self.rx.Refused, "scu17-serial"):  # no port, no serial: refused, as before
            self.rx.open_row_cat(dict(self.rx.DEFAULTS), row, "")

    def test_the_scu17_ptt_interface_is_never_a_row_cat_port(self):
        import unittest.mock
        with unittest.mock.patch.object(self.rx, "check_other_port", side_effect=lambda p: p), \
                unittest.mock.patch.object(self.rx, "usb_identity", return_value=("10c4", "ea70", "01", "X")):
            with self.assertRaisesRegex(self.rx.Refused, "interface 01"):
                self.rx.check_row_cat_port(self.BYID)
        with unittest.mock.patch.object(self.rx, "check_other_port", side_effect=lambda p: p), \
                unittest.mock.patch.object(self.rx, "usb_identity", return_value=("0403", "6001", "00", "X")):
            self.assertEqual(self.rx.check_row_cat_port(self.BYID), self.BYID)


class TxMeter(unittest.TestCase):
    """The FT-857/897 TX meter read (docs/yaesu-cat-undocumented.md, "The TX meters"): F7, then BD
    only while F7 says transmitting; the two frames exact, and for those two radios only."""

    F7, BD = bytes.fromhex("00000000F7"), bytes.fromhex("00000000BD")

    def test_only_the_exact_frames_and_only_on_the_857_and_897(self):
        for n, s in all_specs().items():
            if s["family"] != "yaesu-5byte":
                continue
            d, sim, port = drv_on(s)
            meter = n in ("ft857.json", "ft857d.json", "ft897.json", "ft897d.json")
            self.assertEqual(d.offers_tx_meter, meter, n)
            for f in (self.F7, self.BD):
                if meter:
                    self.assertEqual(d.check_frame(f), f, n)
                else:
                    with self.assertRaisesRegex(rd.Refused, "FT-857 or FT-897", msg=n):
                        d._write_frame(f)
            for f in (bytes.fromhex("01000000F7"), bytes.fromhex("000000FFBD"), bytes.fromhex("00000000BE"),
                      bytes.fromhex("00000000BC"), bytes.fromhex("00000000BA"), bytes.fromhex("0000000008"),
                      bytes.fromhex("0000000088"), bytes.fromhex("00950000BC")):
                with self.assertRaises(rd.Refused, msg=(n, f)):
                    d._write_frame(f)
            self.assertEqual(bytes(port.written), b"", n)

    def test_unkeyed_f7_alone_and_no_hi_swr(self):
        d, sim, port = drv_on(spec("ft857d.json"))
        m = d.read_tx_meter()  # the radio reads ff unkeyed: every bit, HI SWR included
        self.assertEqual(bytes(port.written), self.F7, "BD is not sent while F7 says not transmitting")
        self.assertEqual((m["ptt_tx"], m["hi_swr"], m["alc"], m["hex"]), (False, None, None, "ff"))

    def test_keyed_reads_bd_and_decodes_hamlibs_layout(self):
        """A keyed read as draws-txmeter recorded on Har's FT-857D: F7 PO 2, HI SWR off; BD b0 high (PWR)
        with PO, b1 high (SWR) 0 into the dummy load."""
        d, sim, port = drv_on(spec("ft897d.json"))
        sim.tx_status, sim.tx_meter = 0x02, bytes([0x24, 0x03])
        m = d.read_tx_meter()
        self.assertEqual(bytes(port.written), self.F7 + self.BD)
        self.assertEqual({k: m[k] for k in ("ptt_tx", "po", "hi_swr", "pwr", "alc", "swr", "mod", "hex")},
                         {"ptt_tx": True, "po": 2, "hi_swr": False, "pwr": 2, "alc": 4, "swr": 0, "mod": 3,
                          "hex": "02 2403"})
        sim.tx_status = 0x42  # HI SWR, transmitting
        self.assertIs(d.read_tx_meter()["hi_swr"], True)

    def test_a_short_bd_reply_is_a_cat_error(self):
        d, sim, port = drv_on(spec("ft857d.json"))
        sim.tx_status, sim.tx_meter = 0x02, b"\xff"  # unkeyed between the two reads
        with self.assertRaisesRegex(rd.CatError, "Read TX metering"):
            d.read_tx_meter()

    def test_the_817_offers_none(self):
        d, sim, port = drv_on(spec("ft817.json"))
        with self.assertRaises(rd.Refused):
            d.read_tx_meter()
        self.assertEqual(bytes(port.written), b"")

    def test_the_literals(self):
        self.assertEqual((rd.OP_READ_TX_STATUS, rd.OP_READ_TX_METER), (0xF7, 0xBD))
        self.assertNotIn(0xBE, rd.ALLOWED_OPCODES)
        # BC, the EEPROM write, is in the allow-list for an FT-857 or FT-897 at the front-end addresses only (#116;
        # tests/test_frontend_set.py); BE, the factory reset, is in none
        self.assertEqual(rd.OP_WRITE_EEPROM, 0xBC)
        self.assertEqual(rd.OP_WRITE_EEPROM + 2, 0xBE)
        self.assertNotIn(0x08, rd.ALLOWED_OPCODES)


class TxKeyedAndGuard(unittest.TestCase):
    """Issue #88: opcode 10 (TX keyed state) beside F7 and BD, read only, and the 0xBE guard in every
    position of every frame the 5-byte family sends. BC and BE stay refused."""

    K = bytes.fromhex("0000000010")

    def test_decode_tx_keyed(self):
        self.assertIs(rd.decode_tx_keyed(0xF0), True)
        self.assertIs(rd.decode_tx_keyed(0x00), False)
        for b in (0x01, 0x0F, 0x80, 0xFF):  # not the documented form: recorded, never a state
            self.assertIsNone(rd.decode_tx_keyed(b))

    def test_the_literals_and_the_frame(self):
        self.assertEqual((rd.OP_READ_TX_KEYED, rd.OP_READ_TX_METER, rd.OP_READ_TX_STATUS), (0x10, 0xBD, 0xF7))
        self.assertEqual(rd.FRAME_READ_TX_KEYED, self.K)
        self.assertEqual(rd.FRAME_READ_TX_METER, bytes.fromhex("00000000BD"))
        for op in (0xBE, 0xBA, 0xA7):   # BC is in, for the front end's addresses only (#116)
            self.assertNotIn(op, rd.ALLOWED_OPCODES)

    def test_10_takes_four_zero_bytes_and_only_for_the_857_and_897(self):
        for n, s in all_specs().items():
            if s["family"] != "yaesu-5byte":
                continue
            d, sim, port = drv_on(s)
            if n in ("ft857.json", "ft857d.json", "ft897.json", "ft897d.json"):
                self.assertEqual(d.check_frame(self.K), self.K, n)
                for bad in ("0100000010", "0000000110", "FF00000010", "0800000010"):
                    with self.assertRaises(rd.Refused, msg=(n, bad)):
                        d._write_frame(bytes.fromhex(bad))
            else:
                with self.assertRaisesRegex(rd.Refused, "FT-857 or FT-897", msg=n):
                    d._write_frame(self.K)
            self.assertEqual(bytes(port.written), b"", n)

    def test_the_guard_refuses_0xBE_in_every_position_of_every_frame(self):
        d, sim, port = drv_on(spec("ft897d.json"))
        for op in sorted(rd.ALLOWED_OPCODES):
            for pos in range(5):
                f = bytearray([0, 0, 0, 0, op])
                f[pos] = 0xBE
                with self.subTest(op=op, pos=pos):
                    with self.assertRaisesRegex(rd.Refused, "cat_guard"):
                        d._write_frame(bytes(f))
        for f in ("00000000BE", "BE00000010", "00BE0000BB", "0000BE00F7", "000000BEBD", "00BE000000"):
            with self.assertRaisesRegex(rd.Refused, "cat_guard"):
                d._write_frame(bytes.fromhex(f))
        for f in ("00950000BC", "00000000BC"):
            with self.assertRaises(rd.Refused):
                d._write_frame(bytes.fromhex(f))
        self.assertEqual(bytes(port.written), b"", "nothing reached the port")

    def test_the_guard_function_alone(self):
        self.assertEqual(rd.guard(bytes.fromhex("0000000010")), self.K)
        with self.assertRaises(rd.Refused):
            rd.guard(b"\x00\x00\x00\x00\xbe")
        with self.assertRaises(rd.Refused):
            rd.guard("0000000010")

    def test_unkeyed_probe_reads_10_f7_and_a_one_byte_bd(self):
        d, sim, port = drv_on(spec("ft897d.json"))
        sim.tx_keyed, sim.tx_status, sim.tx_meter = 0x00, 0xFF, b"\x00"
        r = d.read_tx_probe()
        self.assertEqual(bytes(port.written), self.K + bytes.fromhex("00000000F7" "00000000BD"))
        self.assertIs(r["keyed"], False)
        self.assertEqual((r["keyed_hex"], r["f7"]["hex"], r["f7"]["ptt_tx"], r["bd"]), ("00", "ff", False, {"hex": "00"}))

    def test_keyed_probe_reads_a_two_byte_bd_and_decodes_it(self):
        d, sim, port = drv_on(spec("ft897d.json"))
        sim.tx_keyed, sim.tx_status, sim.tx_meter = 0xF0, 0x02, bytes([0x24, 0x03])
        r = d.read_tx_probe()
        self.assertIs(r["keyed"], True)
        self.assertEqual((r["f7"]["ptt_tx"], r["f7"]["po"]), (True, 2))
        self.assertEqual(r["bd"], {"hex": "2403", "pwr": 2, "alc": 4, "swr": 0, "mod": 3})

    def test_an_odd_10_reply_is_recorded_not_taken(self):
        d, sim, port = drv_on(spec("ft897d.json"))
        sim.tx_keyed = 0x5A
        r = d.read_tx_probe()
        self.assertIsNone(r["keyed"])
        self.assertEqual(r["keyed_hex"], "5a")

    def test_a_radio_silent_to_10_still_has_f7_and_bd_read(self):
        """The FT-897D does not answer 10 (issue #88): the silence is recorded, F7 and BD are still read."""
        d, sim, port = drv_on(spec("ft897d.json"))
        sim.tx_keyed, sim.tx_status, sim.tx_meter = None, 0x02, bytes([0x24, 0x03])
        r = d.read_tx_probe()
        self.assertEqual((r["keyed"], r["keyed_hex"]), (None, ""))
        self.assertEqual((r["f7"]["ptt_tx"], r["bd"]["hex"]), (True, "2403"))
        self.assertEqual(bytes(port.written), self.K + bytes.fromhex("00000000F7" "00000000BD"))

    def test_f7_silent_reads_bd_as_one_byte_and_names_no_state(self):
        d, sim, port = drv_on(spec("ft897d.json"))
        sim.tx_keyed = None
        sim.tx_status = None
        sim.tx_meter = b"\x00"
        r = d.read_tx_probe()
        self.assertEqual((r["f7"]["hex"], r["f7"]["ptt_tx"], r["bd"]["hex"]), ("", None, "00"))

    def test_the_817_offers_none(self):
        d, sim, port = drv_on(spec("ft817.json"))
        with self.assertRaises(rd.Refused):
            d.read_tx_probe()
        self.assertEqual(bytes(port.written), b"")


class SecondReceiver(T.Base):
    """Stage 2's done-when (roadmap #18): the harness adds a second receiver as a row in the radio
    table, with a simulated driver (a simulated IC-7300 on the CI-V family, on a pty), and the
    station controller drives it, with no change to the core or the kiosk: the requests are the
    ones station tools and the core already make (claim, tune, release, status), and the radio's
    status row has the shape every row has."""

    ROW = {"radio": "rx2", "hfPortDescr": "a second receiver: a simulated Icom IC-7300", "hfChannelType": "listen",
           "transmit": False, "receive": True, "freq_range_hz": [1800000, 29999990], "modes": ["DIG"],
           "driver": "gale-rx", "ptt": None, "driver_file": "ic7300.json", "radioActiveAntenna": 2,
           "radioScanSet": None}

    def setUp(self):
        super().setUp()
        self.radio = T.FakeFT897()
        self.civ = SimCIV()
        self.rx2 = PtyRadio(self.civ)
        table = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        table["radios"].append(self.ROW)  # the one change: a row
        T.write(self.radio_table, json.dumps(table), 0o644)
        self.sock = os.path.join(self.d, "ctl.sock")
        self.proc = None

    def tearDown(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.communicate(timeout=30)
        self.rx2.close()
        super().tearDown()

    def ask(self, obj):
        return T.ask_unix(self.sock, obj)

    def wait(self, cond, what, timeout=40):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.2)
        self.fail(f"timed out waiting for {what}")

    def row(self, name):
        return next(r for r in self.ask({"cmd": "status"})["radios"] if r["radio"] == name)

    def test_a_second_receiver_is_a_row_and_a_data_file(self):
        self.conf(**{"control-socket": self.sock, "cat-port.rx2": self.rx2.path})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        p = self.run_tool("check")
        self.assertIn('"rx2"', p.stdout)
        self.proc = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK="2026-11-23T01:00:00Z,1"))
        self.wait(lambda: os.path.exists(self.sock) and self.ask({"cmd": "radio"}).get("ok"), "the controller")
        self.wait(lambda: self.radio.freq == T.NET_HZ, "the schedule tunes the FT-897D")
        self.wait(lambda: self.row("rx2")["why"] == "", "rx2's driver open")
        st = self.ask({"cmd": "status"})
        self.assertEqual([r["radio"] for r in st["radios"]], ["ft897d", "rsp2", "rx2"])
        rx2, rsp2 = self.row("rx2"), self.row("rsp2")
        self.assertEqual(set(rx2) - {"since", "source"}, set(rsp2) - {"services"}, "the shape the core already reads")  # services: ale-scan rows only
        self.assertEqual((rx2["radioChannel"], rx2["claim"], rx2["transmit"]), (None, None, False))
        self.assertEqual(self.civ.sets, 0, "nothing is set before a claim")

        # A receive claim takes the receive-only radio; a send's claim still takes the transmitter.
        c = self.ask({"cmd": "claim", "owner": "tool", "service": T.SVC_A, "kind": "receive", "hold_s": 60,
                      "channel": "A"})
        self.assertEqual((c["ok"], c["granted"], c["radio"]), (True, True, "rx2"), c)
        k = self.ask({"cmd": "claim", "owner": "tool", "service": T.SVC_A, "kind": "operator", "hold_s": 60})
        self.assertEqual(k["radio"], "ft897d", k)
        self.assertTrue(self.ask({"cmd": "release", "claim": k["claim"]})["ok"])

        r = self.ask({"cmd": "tune", "claim": c["claim"], "service": T.SVC_A, "channel": "A"})
        self.assertEqual(r, {"ok": True, "channel": "A", "service": T.SVC_A})
        self.assertEqual((self.civ.freq, self.civ.mode, self.civ.data), (T.NET2_HZ, 0x01, True),
                         "USB with data mode on: DIG, set and read back")
        self.assertEqual(self.radio.freq, T.NET_HZ, "the FT-897D did not move")
        rx2 = self.row("rx2")
        self.assertEqual((rx2["radioChannel"], rx2["service"], rx2["source"], rx2["claim"]["claim"]),
                         ("A", T.SVC_A, "claim", c["claim"]))
        self.assertTrue(self.ask({"cmd": "release", "claim": c["claim"]})["released"])
        self.assertIsNone(self.row("rx2")["claim"])
        self.assertEqual(self.radio.freq, T.NET_HZ)

        self.proc.terminate()
        out, err = self.proc.communicate(timeout=30)
        self.assertEqual(self.proc.returncode, 0, err[-2000:])
        self.assertEqual(self.bad_opens(), [])
        for f in self.civ.frames:
            self.assertFalse(len(f) > 4 and f[2] == self.civ.addr and f[4] == 0x1C, "never a transmit command")
            self.assertNotIn(0xBE, f)
        text = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assert_no_frequency([("log", text), ("stdout", out), ("stderr", err)])
        ev = [json.loads(x) for x in text.splitlines() if x.strip()]
        self.assertTrue(any(e["event"] == "tune" and e.get("radio") == "rx2" and e["ok"] for e in ev))

    def test_a_receiver_that_reads_back_wrong_is_stopped(self):
        self.civ.fault = "wrong-readback"
        self.conf(**{"control-socket": self.sock, "cat-port.rx2": self.rx2.path})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        self.proc = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK="2026-11-23T01:00:00Z,1"))
        self.wait(lambda: os.path.exists(self.sock) and self.ask({"cmd": "radio"}).get("ok"), "the controller")
        self.wait(lambda: self.row("rx2")["why"] == "", "rx2's driver open")
        c = self.ask({"cmd": "claim", "owner": "tool", "service": T.SVC_A, "kind": "receive", "hold_s": 60,
                      "channel": "A"})
        r = self.ask({"cmd": "tune", "claim": c["claim"], "service": T.SVC_A, "channel": "A"})
        self.assertEqual((r["ok"], r["reason"]), (False, "read back differs"))
        self.assertIn("CAT-DESYNC", self.row("rx2")["why"])
        n = len(self.civ.frames)
        r = self.ask({"cmd": "tune", "claim": c["claim"], "service": T.SVC_A, "channel": "A"})
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.civ.frames), n, "no CAT on that radio after CAT-DESYNC")

    def test_no_port_no_driver(self):
        self.conf(**{"control-socket": self.sock})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        self.proc = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK="2026-11-23T01:00:00Z,1"))
        self.wait(lambda: os.path.exists(self.sock) and self.ask({"cmd": "radio"}).get("ok"), "the controller")
        self.wait(lambda: "CAT is not open" in self.row("rx2")["why"], "rx2's reason")
        self.assertTrue(self.ask({"cmd": "radio"})["ok"], "the FT-897D is driven as before")


if __name__ == "__main__":
    unittest.main()
