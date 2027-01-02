#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the check of the station values (scripts/station_values.py check DIR): a folder that passes is
taken by the loaders that read it at run time, and a refusal names the file and the row, never the value.

  python3 -I tests/test_station_values.py

Every value here is invented."""
import base64
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRIPT = os.path.join(REPO, "scripts", "station_values.py")
sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, os.path.join(REPO, "tools"))
INSTALL = os.path.join(REPO, "scripts", "install.sh")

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

    def test_the_form_of_an_address(self):
        import re
        for pattern, words in (("^[A-Z0-9]{1,15}$", "1 to 15 letters or digits"),
                               ("^QQM[A-Z]{2}[0-9]$", "QQM, then 2 letters, then 1 digit"),
                               ("^QQ[0-9][A-Z]{3}[0-9]$", "QQ, then 1 digit, then 3 letters, then 1 digit"),
                               ("[A-Z]+", "1 to 15 letters")):
            form, example = sv.address_form(pattern)
            self.assertEqual(form, words)
            self.assertTrue(re.fullmatch(pattern, example), example)
        self.assertIsNone(sv.address_form("^(QA|QB)[0-9]$")[1])

    def test_the_call_that_is_not_in_use(self):
        with tempfile.TemporaryDirectory(dir=REPO) as d, mock.patch.object(sv, "wait_core", lambda: {"call": "TEST-A"}):
            with mock.patch.object(sv, "api", lambda req: {"ok": True, "call": "TEST-A"}):
                for call, other in (("TEST-B", True), ("TEST-A", False)):
                    sv.core({"appliance.conf": f"station = {call}\n"}, d)
                    got, text = sv.not_in_use(d)
                    self.assertEqual(got, other)
                    self.assertEqual("The station keeps its call, TEST-A." in " ".join(text), other)
                    self.assertEqual("Your files name another call, TEST-B." in " ".join(text), other)
            sv.core({"appliance.conf": "station = TEST-A\n"}, d)
            with mock.patch.object(sv, "api", lambda req: {"ok": True, "call": "TEST-Z"}):
                self.assertTrue(sv.not_in_use(d)[0])  # the station got another call after the installation
            with mock.patch.object(sv, "api", mock.Mock(side_effect=ConnectionRefusedError)):
                got, text = sv.not_in_use(d)
                self.assertTrue(got and "does not answer" in " ".join(text))

    def test_the_call_that_is_not_in_use_says_why_the_run_fails(self):
        with tempfile.TemporaryDirectory(dir=REPO) as d, mock.patch.object(sv, "wait_core", lambda: {"call": "TEST-A"}), \
                mock.patch.object(sv, "api", lambda req: {"ok": True, "call": "TEST-A"}):
            sv.core({"appliance.conf": "station = TEST-B\n"}, d)
            self.assertIn("The call is the reason if this run ends with an error", sv.not_in_use(d)[1][-1])

    def test_another_call_is_explained_one_time_and_within_80_columns(self):
        with tempfile.TemporaryDirectory(dir=REPO) as d, mock.patch.object(sv, "wait_core", lambda: {"call": "TEST-A"}), \
                mock.patch.object(sv, "api", lambda req: {"ok": True, "call": "TEST-A"}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                sv.core({"appliance.conf": "station = TEST-B\n"}, d)
                self.assertEqual(sv.main(["not-in-use", d]), 1)
        text = out.getvalue()
        self.assertEqual(" ".join(text.split()).count("another call") + text.count("names another one"), 1, text)
        self.assertEqual([ln for ln in text.split("\n") if len(ln) > 80], [])

    def test_a_new_station_call(self):  # the cases of the message core's test_firststart
        for good in ("A1B", "ABCDEFGHIJ12", "STA-B", "TEST-A"):
            self.assertTrue(sv.own_call_ok(good), good)
        for bad in ("A", "A1", "ABCDEFGHIJ123", "1234", "-AB1", "AB1-", "ALL", "AB_1", ""):
            self.assertFalse(sv.own_call_ok(bad), bad)

    def test_a_new_call_that_the_message_core_refuses(self):
        files = {"appliance.conf": "station = AB\n"}
        sv.check(files)  # the station files of a station that has this call stay good
        with tempfile.TemporaryDirectory(dir=REPO) as d:
            conf, db = os.path.join(d, "appliance.conf"), os.path.join(d, "db")
            os.mkdir(db)
            with mock.patch.object(sv, "CONF", conf), mock.patch.object(sv, "HOME", d), \
                    mock.patch.object(sv, "api", mock.Mock(side_effect=ConnectionRefusedError)):
                with self.assertRaises(sv.Refused) as caught:
                    sv.refuse_new_call(files)
                self.assertIn("3 to 12", str(caught.exception))
                for path, text in ((conf, "station = AB\n"), (os.path.join(db, "station-call"), "AB\n")):
                    put_file(conf, f"db-dir = {db}\n")
                    put_file(path, text)
                    sv.refuse_new_call(files)
                    os.remove(path)
            with mock.patch.object(sv, "CONF", conf), \
                    mock.patch.object(sv, "api", lambda req: {"ok": True, "call": "AB"}):
                sv.refuse_new_call(files)

    def test_an_address_matches_the_call_pattern(self):
        self.refused({"identity/amateur/own_address.txt": "TEST@\n"}, "1 to 15 letters or digits", hide=("TEST@",))


class Services(Base):
    def test_every_named_service_has_a_table(self):
        self.refused({"book.csv": "name,service\nTEST-B,invented\n"}, "book.csv row 1", "no table", hide=("TEST-B",))
        self.refused({"core-channels.csv": "name,service\nAB1,amateur\nAB2,invented\n"}, "core-channels.csv row 2")
        self.refused({"identity/invented/own_address.txt": "TESTA\n"}, "identity/", "no table")
        self.refused({"peer/invented/peer_5066_addresses.txt": "TESTB 0x0000102\n"}, "peer/", "no table")
        self.refused({"channels/invented.json": channel_file()}, "channels/", "no table")

    def test_the_address_book_rule_of_the_message_core(self):
        """Ops::book_put (mARScom-network host/addresses.inc): what it refuses is refused before the installation."""
        head = "name,kind,call,ri,ale,members,note,service\n"
        ok = ["Test  b/1.a-c,,testb,,,,,", "TB,station,,ABC,T@?,,note \u00e9,", "NET,,,,,TB;TC,,", "N,collective,,,,N1|N2,,",
              f"{'N' * 64},,{'C' * 12},{'R' * 12},{'A' * 15},,{'x' * 80},"]
        for row in ok:
            sv.check({"book.csv": f"{head}{row}amateur\n"})
        for row, says in (("TEST_B,,TESTB,,,,,", "name"), ("T\u00c9ST,,TESTB,,,,,", "simple signs"),
                          (f"{'N' * 65},,TESTB,,,,,", "name"), ("TB,,T,,,,,", "call"), ("TB,,TEST B,,,,,", "call"),
                          (f"TB,,{'C' * 13},,,,,", "call"), ("TEST B,,,,,,,", "call"), ("TB,,TESTB,AB,,,,", "ri"),
                          ("TB,,TESTB,,A-B,,,", "ale"), (f"TB,,TESTB,,{'A' * 16},,,", "ale"),
                          (f"TB,,TESTB,,,,{'x' * 81},", "note"), ("TB,net,TESTB,,,,,", "kind"),
                          ("TB,station,TESTB,,,TC,,", "members"), ("TB,collective,,,,,,", "member"),
                          ("TB,,,,,TB;TC,,", "member")):
            with self.subTest(row=row):
                self.refused({"book.csv": f"{head}{ok[0]}amateur\n{row}amateur\n"}, "book.csv row 2: ", says)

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
        self.assertIn("no transmitter", " ".join(sv.check({"radios.json": "{}"})))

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

    def test_encryption_is_not_a_station_setting(self):
        """mARScom#65: encryption is in the service files; the station values give the settings the PTT line only."""
        self.refused(self.files(**{"core-settings.conf": "encryption = on\n"}), "only ptt-line")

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


# ---- install.sh run alone installs what a setup from saga installs ------------------------------------------
# Both paths end in the tables and core steps. They run here with the message core and `sudo install` faked, and
# the files and calls of the two are compared.

PEER_MAP = "peer_5066_addresses.txt"


def put_file(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def role_names():
    with open(os.path.join(REPO, "plans", "channels", "amateur.json"), encoding="utf-8") as f:
        return [c["label"].upper() for c in json.load(f)["channels"] if c.get("ale_role")]


class AloneBase(unittest.TestCase):
    TYPED = "name,label,service,ant_rx\nMINE,,amateur,2\n"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="alone.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.values = os.path.join(self.tmp, "values")
        for station, call, node in (("gangleri", "QQ9OTHER", "0x0000101"), ("har", "QQ9SELF", "0x0000102")):
            top = os.path.join(self.values, station)
            put_file(os.path.join(top, "appliance.conf"), f"station = {call}\n")
            put_file(os.path.join(top, "identity", "amateur", "own_address.txt"), f"{call}\n{call}X\n")
            put_file(os.path.join(top, "identity", "amateur", "own_5066_address.txt"), node + "\n")
        self.har = os.path.join(self.values, "har")
        self.other = os.path.join(self.values, "gangleri")
        put_file(os.path.join(self.har, "core-channels.csv"), self.TYPED)
        put_file(os.path.join(self.har, "book.csv"), "name,service,call\nOTHER,amateur,QQ9OTHERX\n")

    def station_run(self, name, argv_peers, top):
        """tables then core, as apply_values runs them, on an empty station. Returns (what was installed, output)."""
        home = os.path.join(self.tmp, name)
        state, gale, etc = (os.path.join(home, d) for d in ("state", "gale", "etc"))
        os.makedirs(state)
        calls, out = [], io.StringIO()

        def api(req):
            calls.append(json.dumps(req, sort_keys=True))
            if req["cmd"] == "setup_status":
                return {"ok": True, "setup_needed": False, "call": "QQ9SELF"}
            return {"ok": True, "imported": 1}

        def install_table(state_dir, dest, text):
            put_file(os.path.join(etc, os.path.relpath(dest, sv.ETC)), text)

        with mock.patch.multiple(sv, api=api, install_table=install_table, GALE_DIR=gale,
                                 CONF=os.path.join(home, "appliance.conf")), contextlib.redirect_stdout(out):
            codes = (sv.main(["tables", top, state, *argv_peers]), sv.main(["core", top, state]))
        self.assertIn(codes[0], (0, 10), out.getvalue())
        self.assertEqual(codes[1], 0, out.getvalue())
        installed = {os.path.relpath(os.path.join(dp, f), home): read_bytes(os.path.join(dp, f)).replace(home.encode(), b"~")
                     for dp, _, fns in os.walk(home) for f in fns}
        installed["calls"] = calls
        return installed, out.getvalue()

    def channels(self, installed):
        return [json.loads(c)["name"] for c in installed["calls"] if '"channel_put"' in c]


class Alone(AloneBase):
    def test_the_role_rows_follow_the_operators_rows(self):
        installed, out = self.station_run("a", [], self.har)
        self.assertEqual(self.channels(installed), ["MINE"] + role_names())
        self.assertIn(f"after yours: {len(role_names())}", out)
        self.assertEqual(read_bytes(os.path.join(self.har, "core-channels.csv")).decode(), self.TYPED,
                         "the operator's file is not rewritten")

    def test_the_peer_map_is_built_from_the_other_stations_files(self):
        installed, _ = self.station_run("a", [self.other], self.har)
        self.assertEqual(installed[f"gale/amateur/{PEER_MAP}"].decode().splitlines()[1:],
                         ["QQ9OTHERX 0x0000101", "QQ9OTHER 0x0000101"])

    def test_without_the_option_no_peer_map_is_made(self):
        installed, _ = self.station_run("a", [], self.har)
        self.assertNotIn(f"gale/amateur/{PEER_MAP}", installed)

    def test_a_typed_peer_map_is_taken_as_typed(self):
        put_file(os.path.join(self.har, "peer", "amateur", PEER_MAP), "QQ9TYPED 0x0000103\n")
        installed, _ = self.station_run("a", [], self.har)
        self.assertEqual(installed[f"gale/amateur/{PEER_MAP}"], b"QQ9TYPED 0x0000103\n")


@unittest.skipUnless(os.path.isfile(os.path.join(REPO, "tools", "agent_walk.py")), "not the assembled tree")
class BothPaths(AloneBase):
    def saga_payload(self, station):
        """The station files that tools/fresh_station.py sends to scripts/install.sh."""
        import fresh_station as fs
        import station_read
        sent = []

        def send(log, st, p, repo, ssh_host=None):
            sent.append(p)
            return 1, None  # the install phase is enough

        patches = [mock.patch.object(t, n, v) for t, n, v in (
            (station_read, "index_release", lambda ref="main": ({}, {"mARScom-station": "c" * 40})),
            (fs, "send_station", send), (fs, "read_bare", lambda s: {}),
            (fs, "t2_env", lambda sets: {}), (fs, "mask_pairs", lambda sets, st: []),
            (fs, "ssh_out", lambda host, cmd: (0, "inactive\ninactive\n")))]
        patches.append(mock.patch.object(station_read, "bare_source", lambda: None, create=True))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            fs.run_installed(station, self.values, "/nowhere", False, out_dir=self.tmp)
        self.assertEqual(len(sent), 1, out.getvalue())
        top = os.path.join(self.tmp, f"payload-{station}")
        for rel, data in sent[0]["files"].items():
            put_file(os.path.join(top, rel), base64.b64decode(data).decode())
        return top

    def test_both_paths_install_the_same_bytes(self):
        for station, peer in (("har", "gangleri"), ("gangleri", "har")):
            with self.subTest(station=station):
                saga, _ = self.station_run(f"saga-{station}", [], self.saga_payload(station))
                alone, _ = self.station_run(f"alone-{station}", [os.path.join(self.values, peer)],
                                            os.path.join(self.values, station))
                self.assertIn(f"gale/amateur/{PEER_MAP}", saga)
                self.assertEqual(alone, saga)

    def test_a_setup_from_saga_gets_no_row_twice(self):
        top = self.saga_payload("har")
        self.assertEqual(sv.built(top)[1], 0)
        self.assertEqual(sv.built(top)[0], sv.read_values(top))


class Refusals(AloneBase):
    def refused(self, peers, *say):
        with self.assertRaises(sv.Refused) as caught:
            sv.built(self.har, peers)
        text = str(caught.exception)
        for s in say:
            self.assertIn(s, text)
        for value in ("QQ9", "0x00001", "gangleri"):
            self.assertNotIn(value, text)

    def test_a_peer_with_no_5066_address(self):
        os.unlink(os.path.join(self.other, "identity", "amateur", "own_5066_address.txt"))
        self.refused([self.other], "would hold no peer", "peer folder 1")

    def test_a_typed_peer_map_and_the_option(self):
        put_file(os.path.join(self.har, "peer", "amateur", PEER_MAP), "QQ9TYPED 0x0000103\n")
        self.refused([self.other], "not both")

    def test_a_peer_folder_with_a_peer_file(self):
        put_file(os.path.join(self.other, "peer", "amateur", PEER_MAP), "QQ9TYPED 0x0000103\n")
        self.refused([self.other], "peer folder 1", "peer/")

    def test_the_stations_own_folder(self):
        self.refused([self.har], "twice")

    def test_a_folder_that_is_not_there(self):
        self.refused([os.path.join(self.tmp, "absent")], "peer folder 1", "is not there")


class PeerNotes(AloneBase):
    def notes(self):
        out = io.StringIO()
        with mock.patch.multiple(sv, ETC=os.path.join(self.tmp, "etc"), GALE_DIR=os.path.join(self.tmp, "gale")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(sv.main(["peer-notes"]), 0)
        return out.getvalue()

    def test_a_service_that_runs_arq_with_no_peer_map_is_named(self):
        self.assertIn("manual: ARS: the station has no node address (STANAG 5066) of another station", self.notes())
        put_file(os.path.join(self.tmp, "gale", "amateur", PEER_MAP), "# nobody\n")
        self.assertIn("ARS: node addresses of the other stations", self.notes())
        self.assertNotIn("amateur", self.notes())
        put_file(os.path.join(self.tmp, "gale", "amateur", PEER_MAP), "QQ9PEER 0x0000101\n")
        self.assertEqual(self.notes(), "")


class Script(AloneBase):
    def test_the_option_needs_station_files(self):
        r = subprocess.run(["bash", INSTALL, "--peer-station-files", self.other], capture_output=True, text=True,
                           env={"HOME": self.tmp, "PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("goes with --station-files", r.stderr)

    def test_the_peer_folders_reach_the_check_and_the_tables_step(self):
        body = r'''set -uo pipefail
eval "$(sed -n '/^apply_values() {/,/^}/p' "$INSTALL")"
values() { echo "values $*"; }
say() { :; }; die() { exit 1; }; answers() { true; }; health_side() { :; }; radio_side() { :; }; tuner_side() { :; }
DRY=0 FRESH=0 BIN=$T STATE=$T/state VALUES=$T/own PEERS=("$T/one peer" "$T/two")
touch "$T/appliance-core"; chmod +x "$T/appliance-core"
apply_values
'''
        r = subprocess.run(["bash", "-c", body], capture_output=True, text=True,
                           env={"INSTALL": INSTALL, "T": self.tmp, "PATH": "/usr/bin:/bin"})
        self.assertIn(f"values tables {self.tmp}/own {self.tmp}/state {self.tmp}/one peer {self.tmp}/two\n", r.stdout,
                      r.stderr)
        with open(INSTALL, encoding="utf-8") as f:
            self.assertIn('values check "$VALUES" "${PEERS[@]}"', f.read())

    def test_the_flac_library_is_a_package(self):
        r = subprocess.run(["bash", "-c", 'eval "$(sed -n \'/^PACKAGES=(/,/)/p\' "$1")"; printf "%s\\n" "${PACKAGES[@]}"',
                            "-", INSTALL], capture_output=True, text=True)
        self.assertIn("libsndfile1", r.stdout.split())


if __name__ == "__main__":
    unittest.main()
