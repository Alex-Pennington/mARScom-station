#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the parts of scripts/install.sh stage 9 that stand in for the old deploy: the 5066 node's settings, the
Appendix A transmitter, ale-lqa and ale-catchup, the scanner's lag file and MELPe from the operator's own source.

  python3 -I tests/test_install_gaps.py

The shell functions of scripts/install_modems.sh and scripts/install_receiver.sh are sourced with stand-ins for those
of install.sh. No command of theirs that changes a computer runs: `must` and `put` only write what was asked.
Values are made up. No standard governs an installer."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")

PRELUDE = r'''
set -uo pipefail
BASE=$T/base STATE=$T/state TREE=$T/tree TABLES=$T/etc RX_CONF=$T/gale-rx.conf RX_UNIT=$T/gale-rx.service
GALE_DATA=$T SRC=$T/src USER_UNITS=$T/user HEALTH_DIR=$T/health STORE=/srv/greybeard-store DRY=0
SDR_RUN='' MELPE_SRC=''
say() { echo "say $*"; }
note() { echo "note $*"; }
would() { echo "would $*"; }
die() { echo "die $*"; exit 1; }
must() { echo "must $*" >>"$T/calls"; }
put() { echo "put $1" >>"$T/calls"; cat >/dev/null; }
run() { must "$@"; }
restart_rx() { echo "restart_rx $1" >>"$T/calls"; }
record() { printf '%s\n' "$2" >"$1"; }
pin() { echo "pin-$1"; }
no_radio_conf() { false; }
core_setting_there() { true; }
terminal_dir() { echo "$STORE/greybeard-ale/host"; }
. "$REPO/scripts/install_modems.sh"
. "$REPO/scripts/install_receiver.sh"
SYSTEM_UNITS=$T/units
'''


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="ig.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("state", "etc", "units", "user", "tree/tools"):
            os.makedirs(os.path.join(self.t, d))
        self.put("gale-rx.conf", "")

    def put(self, rel, text):
        path = os.path.join(self.t, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def calls(self):
        try:
            with open(os.path.join(self.t, "calls"), encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def sh(self, body):
        r = subprocess.run(["bash", "-c", PRELUDE + body], capture_output=True, text=True,
                           env={"T": self.t, "REPO": REPO, "HOME": self.t, "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
        self.assertNotIn("command not found", r.stderr)
        return r.returncode, r.stdout

    def station(self, pi=False):
        self.put("state/radio-side.done", "")
        driver, ptt = ("draws-unit", "draws-send") if pi else ("gale-rx", "gale-key")
        self.put("etc/radios.json", '{"radios": [{"radio": "testradio", "driver": "%s", "ptt": "%s", '
                                    '"transmit": true}]}' % (driver, ptt))


def keys(text):
    return dict(line.split(" ", 1) for line in text.splitlines())


class Settings(Base):
    def test_usb_and_pi_get_the_5066_keys(self):
        for pi in (False, True):
            self.station(pi)
            got = keys(self.sh("rx_wanted")[1])
            self.assertEqual(got["s5066-air"], "radio")
            self.assertEqual(got["s5066-node"], f"{self.t}/.local/lib/greybeard-ale/rx-sched/bin/s5066-node")
            self.assertEqual(got["appa-tx-spool"], "/run/gale-appa-tx/spool.wav")

    def test_lag_keys_only_with_a_receiver(self):
        self.station()
        self.assertNotIn("defer-lag-s", keys(self.sh("driver_there() { false; }; rx_wanted")[1]))
        self.put("state/owns-receiver", "")
        got = keys(self.sh("rx_wanted")[1])
        self.assertEqual(got["defer-lag-s"], "30")
        self.assertEqual(got["scanner-lag-file"], f"/run/user/{os.getuid()}/ale-scan.lag.json")
        unit = self.sh("sdr_table() { echo none; }; scan_unit")[1]
        self.assertIn("Environment=GALE_SCAN_LAG_FILE=%t/ale-scan.lag.json\n", unit)

    def test_every_key_is_one_gale_rx_knows(self):
        self.station()
        self.put("state/owns-receiver", "")
        with open(os.path.join(REPO, "tools", "gale_rx.py"), encoding="utf-8") as f:
            source = f.read()
        for key in keys(self.sh("rx_wanted")[1]):
            self.assertRegex(source, rf'"{re.escape(key)}": ', key)

    def test_no_radio_side_no_keys(self):
        self.assertEqual(self.sh("rx_wanted")[1], "")


class Appa(Base):
    def test_installed_never_enabled_or_started(self):
        self.station()
        self.sh("work_appa")
        calls = self.calls()
        self.assertIn(f"put {self.t}/units/gale-appa-tx.service", calls)
        self.assertEqual([c for c in calls if "systemctl" in c],
                         ["must sudo systemctl daemon-reload", "must sudo systemctl try-restart gale-appa-tx"])

    def test_spool_is_in_ram(self):
        self.station(pi=True)
        unit = self.sh("appa_unit")[1]
        self.assertIn("RuntimeDirectory=gale-appa-tx\n", unit)
        self.assertNotIn("RequiresMountsFor", unit)
        self.put("units/run-greybeard-tx.mount", "")
        unit = self.sh("appa_unit")[1]
        self.assertIn("RequiresMountsFor=/run/greybeard/tx\n", unit)
        self.assertIn("testradio --port 3400 --spool /run/greybeard/tx/appa-tx/spool.wav\n", unit)
        self.assertNotIn("RuntimeDirectory=", unit)

    def test_the_operators_spool_and_port_are_used(self):
        self.station()
        self.put("gale-rx.conf", "appa-tx-spool = /run/mine/s.wav\nappa-tx = 127.0.0.1:3500\n")
        self.assertIn("--port 3500 --spool /run/mine/s.wav\n", self.sh("appa_unit")[1])

    def test_a_transmitter_installed_by_hand_is_left(self):
        self.station()
        self.put("units/gale-appa-tx-mine.service", "[Unit]\n")
        self.assertNotIn("s5066-air", self.sh("rx_wanted")[1])


class Records(Base):
    def test_units_run_scripts_that_are_there(self):
        out = self.sh('receiver_units | while read -r u f; do sdr_table() { echo none; }; "$f"; done')[1]
        for script in re.findall(r"ExecStart=\S*/greybeard-ale/(scripts/\S+)", out):
            here = os.path.join(REPO, script)
            if not os.path.isfile(here):
                here = os.path.join(REPO, "examples", script)
            self.assertTrue(os.access(here, os.X_OK), script)
        for script in ("ale_records_station.sh lqa", "ale_catchup_station.sh"):
            self.assertIn(script, out)
        self.assertIn("OnCalendar=*:0/10", out)


class Melpe(Base):
    def test_absent_without_the_option(self):
        code, out = self.sh("melpe_ok")
        self.assertEqual(code, 0)
        self.assertIn("MELPe voice profiles are absent", out)
        self.assertEqual(self.calls(), [])

    def test_built_out_of_the_operators_folder(self):
        self.put("own/CMakeLists.txt", "gale_melpe_stream\n")
        body = 'MELPE_SRC=$T/own; '
        self.assertEqual(self.sh(body + "melpe_ok")[0], 1)
        self.sh(body + "work_melpe")
        cmake = [c for c in self.calls() if " cmake " in c]
        self.assertIn(f"-S {self.t}/own -B {self.t}/base/melpe-build", cmake[0])
        self.assertIn("--target gale_melpe_stream", cmake[1])
        self.assertEqual(os.listdir(os.path.join(self.t, "own")), ["CMakeLists.txt"])


if __name__ == "__main__":
    unittest.main()
