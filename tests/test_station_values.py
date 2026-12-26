#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the check of the station values (scripts/station_values.py check DIR): a folder that passes is
taken by the loaders that read it at run time, and a refusal names the file and the row, never the value.

  python3 -I tests/test_station_values.py

Every value here is invented."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRIPT = os.path.join(REPO, "scripts", "station_values.py")
sys.path.insert(0, os.path.join(REPO, "scripts"))

import station_values as sv  # noqa: E402


def public(rel):
    with open(os.path.join(REPO, rel), encoding="utf-8") as f:
        return f.read()


def channel_file(**change):
    row = {"label": "INVENTED1", "dial_hz": 7000000, "mode": "USB", **change}
    return json.dumps({"version": 1, "service": "amateur", "channels": [row]})


class Base(unittest.TestCase):
    def refused(self, files, *say, hide=()):
        with self.assertRaises(sv.Refused) as caught:
            sv.check(files)
        text = str(caught.exception)
        for s in say:
            self.assertIn(s, text)
        for s in hide:
            self.assertNotIn(s, text)


class Calls(Base):
    def test_the_documented_examples_pass(self):
        sv.check({"appliance.conf": "station = TEST-A\n", "book.csv": "name,service\nTEST-B,amateur\n",
                  "core-channels.csv": "name,service\n14BALE,amateur\n",
                  "identity/amateur/own_address.txt": "TESTA\n",
                  "identity/amateur/own_5066_address.txt": "0x0000101\n",
                  "peer/amateur/peer_5066_addresses.txt": "TESTB 0x0000102\n"})

    def test_an_ale_address_has_no_hyphen(self):
        self.refused({"identity/amateur/own_address.txt": "TEST-A\n"}, "own_address.txt", hide=("TEST-A",))
        self.refused({"peer/amateur/peer_5066_addresses.txt": "TEST-B 0x0000102\n"}, "peer_5066", hide=("TEST-B",))

    def test_an_address_matches_the_call_pattern(self):
        self.refused({"identity/amateur/own_address.txt": "TEST@\n"}, "call_pattern", hide=("TEST@",))


class Services(Base):
    def test_every_named_service_has_a_table(self):
        self.refused({"book.csv": "name,service\nTEST-B,invented\n"}, "book.csv row 1", "no table", hide=("TEST-B",))
        self.refused({"core-channels.csv": "name,service\nAB1,amateur\nAB2,invented\n"}, "core-channels.csv row 2")
        self.refused({"identity/invented/own_address.txt": "TESTA\n"}, "identity/", "no table")
        self.refused({"peer/invented/peer_5066_addresses.txt": "TESTB 0x0000102\n"}, "peer/", "no table")
        self.refused({"channels/invented.json": channel_file()}, "channels/", "no table")

    def test_a_table_of_the_folder_counts(self):
        table = json.loads(public("plans/services/amateur.json"))
        table["service"] = "invented"
        table["keying"]["identity_file"] = "invented/own_address.txt"
        sv.check({"services/invented.json": json.dumps(table), "identity/invented/own_address.txt": "TESTA\n"})

    def test_one_name_rule(self):
        for name in ("both", "Ab", "a_b", "1a"):
            self.refused({f"identity/{name}/own_address.txt": "TESTA\n"}, "not a service name")


class Channels(Base):
    def test_the_shipped_table_passes(self):
        sv.check({"channels/amateur.json": public("plans/channels/amateur.json")})

    def test_the_loaders_rules(self):
        for change in ({"dial_hz": 50000000}, {"mode": "XYZ"}, {"extra": 1}):
            self.refused({"channels/amateur.json": channel_file(**change)}, "channels/amateur.json",
                         hide=("INVENTED1", "50000000", "XYZ"))


class Radio(Base):
    def files(self, change=None, **more):
        table = json.loads(public("examples/plans/radios.json"))
        if change:
            change(table["radios"][0])
        return {"radios.json": json.dumps(table), "gale-key.conf": "ptt-line = rts\n", **more}

    def test_the_examples_pass(self):
        sv.check(self.files())
        sv.check({"radios.json": public("examples/plans/radios-bravo.json"), "draws/pi_known_hosts": "h k v\n",
                  "draws/upstream.env": "DRAWS_PI_HOST=x\nPI_TX_SPOOL=/x\nPI_TXWAV=/x\n"})

    def test_not_a_table(self):
        self.refused({"radios.json": '{"x": 1}'}, "radios.json")

    def test_an_empty_object_is_no_table(self):
        self.assertIn("no radio table", " ".join(sv.check({"radios.json": "{}"})))

    def test_the_receivers_row_alone(self):
        row = {"driver": "ale-scan", "receive": True, "transmit": False, "sdrInput": "C"}
        self.assertIn("receiver's input", " ".join(sv.check({"radios.json": json.dumps({"radios": [row]})})))
        self.refused({"radios.json": json.dumps({"radios": [dict(row, sdrInput="Q")]})}, "sdrInput")
        self.refused({"radios.json": json.dumps({"radios": [dict(row, transmit=True)]})}, "radios.json")

    def test_the_loaders_rules_name_the_row(self):
        self.refused(self.files(lambda r: r.update(modes=["AM"])), "radio row 1", hide=("ft897d",))
        self.refused(self.files(lambda r: r.update(driver_file="invented.json")), "radio row 1", hide=("invented",))
        self.refused(self.files(**{"radios/ft897d.json": "{}"}), "radio row 1", hide=("ft897d",))
        self.refused(self.files(lambda r: r.update(cat_port="/dev/ttyUSB0")), "cat_port", hide=("ttyUSB0",))

    def test_key_names(self):
        self.refused(self.files(**{"gale-key.conf": "ptt-line = rts\nptt-lines = secretvalue\n"}), "ptt-lines",
                     hide=("secretvalue",))

    def test_ptt_line_disagrees(self):
        self.refused(self.files(**{"core-settings.conf": "ptt-line = DTR\n"}), "disagree")
        sv.check(self.files(**{"core-settings.conf": "ptt-line = RTS\n"}))

    def test_tuner_by_id_needs_a_serial(self):
        conf = "port = {}\nusb-vendor = aaaa\nusb-product = bbbb\n"
        self.refused({"ldg-tuner.conf": conf.format("/dev/serial/by-id/usb-Invented-port0")}, "usb-serial")
        sv.check({"ldg-tuner.conf": conf.format("/dev/serial/by-path/pci-invented-port0")})


class Notes(Base):
    def test_what_is_not_used(self):
        notes = " ".join(sv.check({"ram/other.mount": "x\n", "radios/spare.json": "{}", "health/other.json": "{}",
                                   "chrony/other.conf": "x\n",
                                   "core-channels.csv": "name,service,ant_rx,ant_tx\nAB1,amateur,1,2\n"}))
        for s in ("chrony (1)", "health (1)", "radios (1)", "ram (1)", "ant_rx and ant_tx"):
            self.assertIn(s, notes)


class BareComputer(unittest.TestCase):
    """Before anything is installed: no numpy, no pyserial, no modem or link checkout."""

    def test_the_loaders_run_without_site_packages(self):
        top = tempfile.mkdtemp(prefix="sv.", dir=os.path.expanduser("~"))
        self.addCleanup(shutil.rmtree, top, True)
        os.mkdir(os.path.join(top, "radios"))
        for rel, text in (("radios.json", public("examples/plans/radios.json")),
                          ("radios/ft897d.json", public("plans/radios/ft897d.json")),
                          ("gale-key.conf", "ptt-line = rts\n")):
            with open(os.path.join(top, rel), "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(os.path.join(top, rel), 0o644)
        p = subprocess.run([sys.executable, "-IBS", SCRIPT, "loaders", top], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
