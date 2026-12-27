#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests that scripts/install.sh run alone installs what a setup from saga installs: the role rows of the channel
plan and the 5066 peer map.

  python3 -I tests/test_install_alone.py

Both paths end in the same two steps of scripts/station_values.py (tables, core). They run here with the message
core and `sudo install` faked, and the files and calls of the two are compared. Every value is invented."""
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
INSTALL = os.path.join(REPO, "scripts", "install.sh")
sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, os.path.join(REPO, "tools"))

import station_values as sv  # noqa: E402

PEER_MAP = "peer_5066_addresses.txt"


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def role_names():
    with open(os.path.join(REPO, "plans", "channels", "amateur.json"), encoding="utf-8") as f:
        return [c["label"].upper() for c in json.load(f)["channels"] if c.get("ale_role")]


class Base(unittest.TestCase):
    TYPED = "name,label,service,ant_rx\nMINE,,amateur,2\n"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="alone.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.values = os.path.join(self.tmp, "values")
        for station, call, node in (("gangleri", "QQ9OTHER", "0x0000101"), ("har", "QQ9SELF", "0x0000102")):
            top = os.path.join(self.values, station)
            put(os.path.join(top, "appliance.conf"), f"station = {call}\n")
            put(os.path.join(top, "identity", "amateur", "own_address.txt"), f"{call}\n{call}X\n")
            put(os.path.join(top, "identity", "amateur", "own_5066_address.txt"), node + "\n")
        self.har = os.path.join(self.values, "har")
        self.other = os.path.join(self.values, "gangleri")
        put(os.path.join(self.har, "core-channels.csv"), self.TYPED)
        put(os.path.join(self.har, "book.csv"), "name,service,call\nOTHER,amateur,QQ9OTHERX\n")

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
            put(os.path.join(etc, os.path.relpath(dest, sv.ETC)), text)

        with mock.patch.multiple(sv, api=api, install_table=install_table, GALE_DIR=gale,
                                 CONF=os.path.join(home, "appliance.conf")), contextlib.redirect_stdout(out):
            codes = (sv.main(["tables", top, state, *argv_peers]), sv.main(["core", top, state]))
        self.assertIn(codes[0], (0, 10), out.getvalue())
        self.assertEqual(codes[1], 0, out.getvalue())
        installed = {os.path.relpath(os.path.join(dp, f), home): read(os.path.join(dp, f)).replace(home.encode(), b"~")
                     for dp, _, fns in os.walk(home) for f in fns}
        installed["calls"] = calls
        return installed, out.getvalue()

    def channels(self, installed):
        return [json.loads(c)["name"] for c in installed["calls"] if '"channel_put"' in c]


class Alone(Base):
    def test_the_role_rows_follow_the_operators_rows(self):
        installed, out = self.station_run("a", [], self.har)
        self.assertEqual(self.channels(installed), ["MINE"] + role_names())
        self.assertIn(f"after yours: {len(role_names())}", out)
        self.assertEqual(read(os.path.join(self.har, "core-channels.csv")).decode(), self.TYPED,
                         "the operator's file is not rewritten")

    def test_the_peer_map_is_built_from_the_other_stations_files(self):
        installed, _ = self.station_run("a", [self.other], self.har)
        self.assertEqual(installed[f"gale/amateur/{PEER_MAP}"].decode().splitlines()[1:],
                         ["QQ9OTHERX 0x0000101", "QQ9OTHER 0x0000101"])

    def test_without_the_option_no_peer_map_is_made(self):
        installed, _ = self.station_run("a", [], self.har)
        self.assertNotIn(f"gale/amateur/{PEER_MAP}", installed)

    def test_a_typed_peer_map_is_taken_as_typed(self):
        put(os.path.join(self.har, "peer", "amateur", PEER_MAP), "QQ9TYPED 0x0000103\n")
        installed, _ = self.station_run("a", [], self.har)
        self.assertEqual(installed[f"gale/amateur/{PEER_MAP}"], b"QQ9TYPED 0x0000103\n")


class BothPaths(Base):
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
            put(os.path.join(top, rel), base64.b64decode(data).decode())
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


class Refusals(Base):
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
        put(os.path.join(self.har, "peer", "amateur", PEER_MAP), "QQ9TYPED 0x0000103\n")
        self.refused([self.other], "not both")

    def test_a_peer_folder_with_a_peer_file(self):
        put(os.path.join(self.other, "peer", "amateur", PEER_MAP), "QQ9TYPED 0x0000103\n")
        self.refused([self.other], "peer folder 1", "peer/")

    def test_the_stations_own_folder(self):
        self.refused([self.har], "twice")

    def test_a_folder_that_is_not_there(self):
        self.refused([os.path.join(self.tmp, "absent")], "peer folder 1", "not a directory")


class Notes(Base):
    def notes(self):
        out = io.StringIO()
        with mock.patch.multiple(sv, ETC=os.path.join(self.tmp, "etc"), GALE_DIR=os.path.join(self.tmp, "gale")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(sv.main(["peer-notes"]), 0)
        return out.getvalue()

    def test_a_service_that_runs_arq_with_no_peer_map_is_named(self):
        self.assertIn("manual: amateur runs STANAG 5066 ARQ and has no 5066 peer map", self.notes())
        put(os.path.join(self.tmp, "gale", "amateur", PEER_MAP), "# nobody\n")
        self.assertIn("amateur", self.notes())
        put(os.path.join(self.tmp, "gale", "amateur", PEER_MAP), "QQ9PEER 0x0000101\n")
        self.assertEqual(self.notes(), "")


class Script(Base):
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
