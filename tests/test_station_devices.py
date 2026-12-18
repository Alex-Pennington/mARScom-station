#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/station_devices.py: the station's devices under their stable names, against a baseline.

  python3 -I tests/test_station_devices.py [-v]

A fake /dev, /sys and /proc tree in scratch, shaped as Linux lays them out: the SCU-17's two ttys
(interfaces 00 and 01 of one CP2105) behind its udev names, its USB CODEC as an ALSA card by id, an
RSP2 on USB, and for the radio-head station an snd-aloop card with no USB at all. The station files
(gale-rx.conf, gale-key.conf, the radio table) are fakes with a made-up serial number. Nothing real is
read and no device exists to be opened. The serial number may never reach the output or the baseline.
Scratch goes to a new directory under TMPDIR and is left there.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import station_devices as sd  # noqa: E402

WORK = tempfile.mkdtemp(prefix="test_station_devices.", dir=os.path.realpath(tempfile.gettempdir()))
SERIAL = "ZZ00TEST1"       # made up
SDR_SERIAL = "SDR0FAKE77"  # made up


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text + "\n")


def load(path):
    with open(path) as f:
        return f.read()


def link(target, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.lexists(path):
        os.unlink(path)
    os.symlink(target, path)


class Tree:
    """A fake station: root/dev, root/sys, root/proc and the station files under root/etc."""

    def __init__(self, base):
        self.root = tempfile.mkdtemp(dir=base)
        self.r = sd.Roots(dev=os.path.join(self.root, "dev"), sys_=os.path.join(self.root, "sys"),
                          proc=os.path.join(self.root, "proc"))
        self.usb = os.path.join(self.r.sys, "devices", "pci0000:00", "0000:00:14.0", "usb1")
        self.boot("aaaa-1111")

    def boot(self, bid):
        write(os.path.join(self.r.proc, "sys", "kernel", "random", "boot_id"), bid)

    def usb_dev(self, port, vid, pid, serial=None):
        d = os.path.join(self.usb, port)
        write(os.path.join(d, "idVendor"), vid)
        write(os.path.join(d, "idProduct"), pid)
        if serial:
            write(os.path.join(d, "serial"), serial)
        link(os.path.relpath(d, os.path.join(self.r.sys, "bus", "usb", "devices")),
             os.path.join(self.r.sys, "bus", "usb", "devices", port))
        return d

    def tty(self, port, intf, node, name, serial=SERIAL):
        d = self.usb_dev(port, "10c4", "ea70", serial)
        idir = os.path.join(d, f"{port}:1.{int(intf)}")
        write(os.path.join(idir, "bInterfaceNumber"), intf)
        tdir = os.path.join(idir, node)
        os.makedirs(tdir, exist_ok=True)
        cls = os.path.join(self.r.sys, "class", "tty", node)
        os.makedirs(cls, exist_ok=True)
        link(os.path.relpath(tdir, cls), os.path.join(cls, "device"))
        os.makedirs(self.r.dev, exist_ok=True)
        link(node, os.path.join(self.r.dev, name))

    def usb_card(self, port, num, cid, serial=None):
        d = self.usb_dev(port, "08bb", "29b3", serial)
        idir = os.path.join(d, f"{port}:1.0")
        os.makedirs(idir, exist_ok=True)
        self._card(num, cid, idir)

    def platform_card(self, num, cid):
        d = os.path.join(self.r.sys, "devices", "platform", "snd_aloop.0")
        os.makedirs(d, exist_ok=True)
        self._card(num, cid, d)

    def _card(self, num, cid, devdir):
        cls = os.path.join(self.r.sys, "class", "sound", f"card{num}")
        os.makedirs(cls, exist_ok=True)
        link(os.path.relpath(devdir, cls), os.path.join(cls, "device"))
        os.makedirs(os.path.join(self.r.proc, "asound", f"card{num}"), exist_ok=True)
        link(f"card{num}", os.path.join(self.r.proc, "asound", cid))

    def station(self, rx_conf, key_conf=None, radios=()):
        etc = os.path.join(self.root, "etc")
        table = os.path.join(etc, "radios.json")
        write(table, json.dumps({"version": 1, "radios": list(radios)}))
        self.private = os.path.join(self.root, "private", "rx-sched")
        write(os.path.join(self.private, "gale-rx.conf"), rx_conf + f"\nradio-table = {table}")
        self.host_conf = os.path.join(etc, "gale-key.conf")
        if key_conf is not None:
            write(self.host_conf, key_conf)
        self.state = os.path.join(self.root, "state")

    def check(self, **kw):
        return sd.check(self.r, private=self.private, state=self.state, host_conf=self.host_conf,
                        env=kw.pop("env", {}), **kw)


def gangleri_like(base):
    t = Tree(base)
    t.tty("1-12.1", "00", "ttyUSB0", "scu17-cat")
    t.tty("1-12.1", "01", "ttyUSB1", "scu17-ptt")
    t.usb_card("1-12.2", 1, "CODEC")
    t.usb_dev("1-5", "1df7", "3010", SDR_SERIAL)
    t.station(f"scu17-serial = {SERIAL}",
              "ptt-port = /dev/scu17-ptt\nptt-line = rts\ncat-port = /dev/scu17-cat\naudio-card = CODEC",
              [{"radio": "ft897d", "driver": "gale-rx"}, {"radio": "rsp2", "driver": "ale-scan"}])
    return t


GANGLERI_ENV = {"cat-port": "/dev/scu17-cat", "audio-card": "CODEC"}


class Station(unittest.TestCase):
    def setUp(self):
        self.t = gangleri_like(WORK)

    def run_check(self, **kw):
        return self.t.check(env=dict(GANGLERI_ENV), **kw)

    def test_expected_from_station_files(self):
        want, pinned = sd.expected(self.t.private, GANGLERI_ENV, self.t.host_conf)
        self.assertEqual(want, [("CAT port", "tty", "scu17-cat"), ("PTT port", "tty", "scu17-ptt"),
                                ("radio audio", "card", "CODEC"), ("SDR 1", "sdr", "rsp2")])
        self.assertEqual(pinned, SERIAL)

    def test_first_run_writes_the_baseline(self):
        row = self.run_check()
        self.assertEqual(row["status"], "PASS", row)
        self.assertEqual(row["baseline"], "written")
        self.assertEqual(row["exit"], 0)
        base = json.loads(load(os.path.join(self.t.state, "devices.json")))
        self.assertEqual(base["boot_id"], "aaaa-1111")
        self.assertEqual(base["devices"]["CAT port"]["port"], "1-12.1")
        self.assertEqual(base["devices"]["CAT port"]["interface"], "00")
        self.assertEqual(base["devices"]["radio audio"]["id"], "08bb:29b3")
        text = load(os.path.join(self.t.state, "devices.json"))
        self.assertNotIn(SERIAL, text)
        self.assertNotIn(SDR_SERIAL, text)

    def test_same_boot(self):
        self.run_check()
        row = self.run_check()
        self.assertEqual((row["status"], row["baseline"]), ("PASS", "same boot"))
        self.assertIn("no reboot proven", row["why"])

    def test_held_across_a_reboot(self):
        self.run_check()
        self.t.boot("bbbb-2222")
        # The kernel numbered the ttys and cards the other way round this boot: the names still hold.
        shutil.rmtree(os.path.join(self.t.r.sys, "class"))
        shutil.rmtree(os.path.join(self.t.r.dev))
        shutil.rmtree(os.path.join(self.t.r.proc, "asound"))
        self.t.tty("1-12.1", "00", "ttyUSB3", "scu17-cat")
        self.t.tty("1-12.1", "01", "ttyUSB2", "scu17-ptt")
        self.t.usb_card("1-12.2", 3, "CODEC")
        row = self.run_check()
        self.assertEqual((row["status"], row["baseline"]), ("PASS", "held across a reboot"), row)

    def test_name_on_another_device_fails(self):
        self.run_check()
        self.t.tty("1-7", "00", "ttyUSB0", "scu17-cat")   # same serial, other USB port
        row = self.run_check()
        self.assertEqual(row["status"], "FAIL")
        self.assertEqual(row["exit"], 1)
        self.assertIn("CAT port: another physical device", row["why"])
        self.assertIn("PTT port: not on the same SCU-17", row["why"])

    def test_missing_card_fails(self):
        self.run_check()
        os.unlink(os.path.join(self.t.r.proc, "asound", "CODEC"))
        row = self.run_check()
        self.assertEqual(row["status"], "FAIL")
        self.assertFalse(row["devices"]["radio audio"])
        self.assertIn("radio audio: not present under its stable name", row["why"])

    def test_missing_sdr_fails(self):
        shutil.rmtree(os.path.join(self.t.usb, "1-5"))
        os.unlink(os.path.join(self.t.r.sys, "bus", "usb", "devices", "1-5"))
        row = self.run_check()
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("SDR 1: not present", row["why"])
        self.assertFalse(os.path.exists(os.path.join(self.t.state, "devices.json")))

    def test_two_sdrs_of_one_model_fail(self):
        self.t.usb_dev("1-6", "1df7", "3010", "OTHER0")
        self.assertIn("2 devices of this model", self.run_check()["why"])

    def test_rsp2_row_takes_any_sdrplay_receiver(self):
        """The rsp2 row is the SDRplay scanner: an RSP2 (3010), RSPdx (3030) or RSPdxR2 (3060) on USB passes;
        a second one of them fails, as two RSP2s did."""
        for pid in ("3010", "3030", "3060"):
            t = Tree(WORK)
            t.usb_dev("1-5", "1df7", pid, SDR_SERIAL)
            t.station("audio-card = CODEC", None, [{"radio": "rsp2", "driver": "ale-scan"}])
            t.usb_card("1-12.2", 1, "CODEC")
            row = t.check()
            self.assertEqual((row["status"], row["devices"]), ("PASS", {"radio audio": True, "SDR 1": True}), pid)
        t = Tree(WORK)
        t.usb_dev("1-5", "1df7", "3010", SDR_SERIAL)
        t.usb_dev("1-6", "1df7", "3030", "OTHER0")
        t.station("audio-card = CODEC", None, [{"radio": "rsp2", "driver": "ale-scan"}])
        t.usb_card("1-12.2", 1, "CODEC")
        self.assertIn("SDR 1: 2 devices of this model on USB", t.check()["why"])

    def test_rtl_sdr_under_either_id(self):
        for pid in ("2838", "2832"):
            t = Tree(WORK)
            t.usb_dev("1-3", "0bda", pid)
            t.station("audio-card = CODEC", None, [{"radio": "rtl-sdr", "driver": "ale-scan"}])
            t.usb_card("1-12.2", 1, "CODEC")
            row = t.check()
            self.assertEqual((row["status"], row["devices"]), ("PASS", {"radio audio": True, "SDR 1": True}), pid)
        t = Tree(WORK)
        t.usb_dev("1-3", "0bda", "2838")
        t.usb_dev("1-4", "0bda", "2832")
        t.station("audio-card = CODEC", None, [{"radio": "RTL-SDR", "driver": "ale-scan"}])
        t.usb_card("1-12.2", 1, "CODEC")
        self.assertIn("SDR 1: 2 devices of this model on USB", t.check()["why"])

    def test_unknown_sdr_model_fails(self):
        self.t.station(f"scu17-serial = {SERIAL}", None, [{"radio": "mystery", "driver": "ale-scan"}])
        self.assertIn("no USB id is known", self.run_check()["why"])

    def test_wrong_serial_fails_without_printing_either(self):
        self.t.station("scu17-serial = OTHER9999", None, [])
        row = self.run_check()
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("serial number gale-rx.conf pins", row["why"])
        self.assertNotIn("OTHER9999", row["why"])
        self.assertNotIn(SERIAL, row["why"])

    def test_cat_name_on_the_ptt_interface_fails(self):
        self.t.tty("1-12.1", "01", "ttyUSB1", "scu17-cat")
        row = self.run_check()
        self.assertIn("CAT port: not the SCU-17's interface 00", row["why"])

    def test_reset_baseline(self):
        self.run_check()
        self.t.tty("1-7", "00", "ttyUSB0", "scu17-cat")
        self.t.tty("1-7", "01", "ttyUSB1", "scu17-ptt")
        self.assertEqual(self.run_check()["status"], "FAIL")
        row = self.run_check(reset=True)
        self.assertEqual((row["status"], row["baseline"]), ("PASS", "written"))
        self.assertEqual(self.run_check()["status"], "PASS")

    def test_device_dropped_from_station_files_fails(self):
        self.run_check()
        self.t.station(f"scu17-serial = {SERIAL}",
                       "ptt-port = /dev/scu17-ptt\ncat-port = /dev/scu17-cat\naudio-card = CODEC", [])
        self.assertIn("SDR 1: in the baseline, no longer", self.run_check()["why"])

    def test_unreadable_baseline(self):
        os.makedirs(self.t.state)
        write(os.path.join(self.t.state, "devices.json"), "{not json")
        row = self.run_check()
        self.assertEqual((row["status"], row["exit"]), ("FAIL", 2))

    def test_bad_radio_table(self):
        write(os.path.join(self.t.root, "etc", "radios.json"), "[")
        self.assertEqual(self.run_check()["exit"], 2)


class RadioHead(unittest.TestCase):
    """Har's shape: the radio is a unit on the LAN; the host holds only an snd-aloop card."""

    def setUp(self):
        self.t = Tree(WORK)
        self.t.platform_card(0, "Draws857")
        self.t.station("audio-card = Draws857", None, [{"radio": "draws857", "driver": "draws-unit"}])
        self.t.host_conf = os.path.join(self.t.root, "etc", "no-gale-key.conf")

    def test_only_the_card(self):
        want, pinned = sd.expected(self.t.private, {}, self.t.host_conf)
        self.assertEqual(want, [("radio audio", "card", "Draws857")])
        self.assertIsNone(pinned)
        row = self.t.check()
        self.assertEqual(row["status"], "PASS", row)
        base = json.loads(load(os.path.join(self.t.state, "devices.json")))
        self.assertEqual(base["devices"]["radio audio"], {"bus": "other", "path": "platform/snd_aloop.0"})

    def test_no_device_named(self):
        self.t.station("", None, [])
        import gale_rx
        with mock.patch.dict(gale_rx.DEFAULTS, {"audio-card": ""}):
            row = self.t.check()
        self.assertEqual((row["status"], row["exit"]), ("NOT MEASURED", 2))
        self.assertEqual(row["why"], "the station files name no device")


class FreshUnit(unittest.TestCase):
    """An alpha unit before its station build: no station files at all. Nothing is named, so nothing is measured,
    and the step's devices row is NOT MEASURED, never FAIL (a FAIL becomes a public issue)."""

    def setUp(self):
        self.t = Tree(WORK)
        self.private = os.path.join(self.t.root, "private", "rx-sched")        # never made
        self.host_conf = os.path.join(self.t.root, "etc", "gale-key.conf")     # never made
        self.table = os.path.join(self.t.root, "etc", "radios.json")           # never made
        self.state = os.path.join(self.t.root, "state")

    def check(self, env=None):
        import gale_rx
        with mock.patch.dict(gale_rx.DEFAULTS, {"radio-table": self.table}):
            return sd.check(self.t.r, private=self.private, state=self.state, host_conf=self.host_conf,
                            env=env or {})

    def test_no_station_files_is_not_measured(self):
        row = self.check()
        self.assertEqual(row["status"], "NOT MEASURED", row)
        self.assertIn("no station files", row["why"])
        self.assertFalse(os.path.exists(self.state))                            # no baseline written

    def test_the_pc_step_is_not_failed_by_it(self):
        import m4_measure
        dev = self.check()
        dev.pop("exit")
        rep = {"when_utc": "2026-12-04T00:00:00Z",
               "host": {"hostname": "u00", "nproc": 4, "usb_audio": [], "cpu": {"model": "Test CPU"}},
               "rows": {"devices": dev}}
        _, overall, reason = m4_measure.pc_summarise(rep)
        self.assertEqual(overall, "INCOMPLETE", reason)
        self.assertIn("devices", reason)

    def test_a_unit_setting_alone_names_its_device(self):
        row = self.check(env={"audio-card": "CODEC"})                          # named, and not plugged in
        self.assertEqual((row["status"], row["exit"]), ("FAIL", 1), row)

    def test_a_station_file_brings_in_the_default_card(self):
        write(self.host_conf, "ptt-line = rts")                                 # a station file, naming no port
        row = self.check()
        self.assertEqual(row["status"], "FAIL", row)                            # gale-rx's default card, missing
        self.assertIn("radio audio", row["why"])


class Cli(unittest.TestCase):
    def test_audio_inventory_reports_stable_cards_and_directions(self):
        t = Tree(WORK)
        asound = os.path.join(t.r.proc, "asound")
        for num, card, streams in ((4, "Input", ("pcm2c",)), (1, "Duplex", ("pcm0c", "pcm0p"))):
            t.platform_card(num, card)
            directory = os.path.join(asound, f"card{num}")
            write(os.path.join(directory, "id"), card + "\n")
            for stream in streams:
                os.makedirs(os.path.join(directory, stream))

        out = io.StringIO()
        state = os.path.join(t.root, "inventory-state")
        with mock.patch.object(sd, "Roots", lambda: t.r), contextlib.redirect_stdout(out):
            self.assertEqual(sd.main(["--audio-inventory", "--state", state]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"audio": [
            {"card": "Duplex", "device": 0, "capture": True, "playback": True},
            {"card": "Input", "device": 2, "capture": True, "playback": False},
        ]})
        self.assertFalse(os.path.exists(state))

    def test_audio_inventory_distinguishes_the_radio_head(self):
        out = io.StringIO()
        local = [{"card": "Local", "device": 0, "capture": True, "playback": False}]
        remote = [{"card": "Remote", "device": 0, "capture": True, "playback": True}]
        with mock.patch.object(sd, "audio_inventory", return_value=local), \
                mock.patch("radio_head.DrawsUnit") as unit, contextlib.redirect_stdout(out):
            unit.return_value.audio_inventory.return_value = remote
            self.assertEqual(sd.main(["--audio-inventory", "--radio-head-env", "fixture.env"]), 0)
        unit.assert_called_once_with("fixture.env")
        self.assertEqual(json.loads(out.getvalue()), {"audio": local, "radio_head_audio": remote})

    def test_main_prints_labels_only(self):
        t = gangleri_like(WORK)
        out = io.StringIO()
        with mock.patch.object(sd, "Roots", lambda: t.r), \
                mock.patch("radio_mode.HOST_CONF", t.host_conf), \
                mock.patch("sound_card_ppm.unit_env", lambda: dict(GANGLERI_ENV)), \
                contextlib.redirect_stdout(out):
            rc = sd.main(["--private", t.private, "--state", t.state])
        self.assertEqual(rc, 0, out.getvalue())
        text = out.getvalue()
        self.assertIn("CAT port", text)
        self.assertIn("devices: PASS", text)
        for secret in (SERIAL, SDR_SERIAL, "1-12.1"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
