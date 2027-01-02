#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the parts of scripts/install.sh stage 9 that stand in for the old deploy: the 5066 node's settings, the
Appendix A transmitter, ale-lqa and ale-catchup, the scanner's lag file and MELPe from the operator's own source;
and for the tools folder that a station gets, against the programs that are run from it.

  python3 -I tests/test_install_gaps.py

The shell functions of scripts/install_modems.sh and scripts/install_receiver.sh are sourced with stand-ins for those
of install.sh. No command of theirs that changes a computer runs: `must` and `put` only write what was asked.
Values are made up. No standard governs an installer.

StationTools needs the assembled tree and, beside it, the source repositories (mARScom-station, -web, -link,
-modem). In a checkout of one repository it is skipped."""
import ast
import base64
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib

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


class CheckPair(Base):
    def test_the_reader_takes_the_commit_of_the_check_scripts(self):
        """Stage 9 alone installs a new reencode_check.py; each content_check.py that is there goes with it."""
        lib = ".local/lib/greybeard-ale/rx-sched"
        for rel in ("tree/tools/content_check.py", lib + "/content_check.py"):
            self.put(rel, "old\n")
        rc, out = self.sh('at_pin() { true; }; build_programs')
        self.assertEqual(rc, 0, out)
        calls = self.calls()
        self.assertIn(f"must install -m 644 {self.t}/src/mARScom-modem/third_party/m110-modem/test/rx/"
                      f"reencode_check.py {self.t}/{lib}/bin/reencode_check.py", calls)
        new = f"must install -m 644 {self.t}/src/mARScom-modem/tools/content_check.py {self.t}/"
        self.assertEqual([c for c in calls if "content_check.py" in c],
                         [new + "tree/tools/content_check.py", new + lib + "/content_check.py"])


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


# A station's copy of the tools: ~/greybeard-ale, or the controller's tree that it is copied from.
ON_STATION = re.compile(r"greybeard-ale[/\"' ]|CHECKOUT|ENG_ENTER=|eng_run |eng_keyed |\$(?:RECV|TREE)/")
IMPORT_LINE = re.compile(r"^\s*(?:import|from)[ \t]+(\w+(?:[ \t]*,[ \t]*\w+)*)", re.M)


# Every version of plans/services/amateur.json that was published without messages.module, newest first: zlib and
# base64 of a JSON list of the files' texts. test_the_list_is_these_versions checks them against plans/services-before-module.txt.
PUBLISHED = """
eNrtWW1v2zYQ/iuBsQ8bkCyiXmypGFZky7oOsPdhQfNhdiYwEh0LoUmNkp16bf77SIqkqMSpumEoMOCMID0e7znyHp3ie9Dl5MOKnZysJnsimoqz1eTV
CTrtXA0R+6ogyrWa4C1uyU6sJmazrJqa4kPO8NZEXPx25XYfuLgnpfK3YkeMsxWYNduqfeIWuKy48umbKM8tZmWTb/5SzuUSpYH6nJ6E+t/g5vRkGSXG
F/e+WWB8s8j5UICMU1pJ5+1OGXyWKLZgFEeJQ6fBNO28KdKW8obIxoYo/kTOME4zExdnmc0Zpg6ddTe+sXBJKm5x3pC7LWHtZxIQTY8QgMLkpWv1JR+h
ZkgEOk4ECkZz+xSF7n4DQqIjhKTRU0LwruXPCYmSNHlWPHLFB0n/9OPPePp+F2SJKT7IlNlRIlMnhhJdTkdJd84/oMQW34UbSrIwOUJJx5qiBGnO/B4h
a7yjbb7lpXnxLn/52bx4ar/GTaNeIMOWSur2HvCerLnYNprH1UTeBEuoIprKZDdekgPluNSH2GDJ9VUXPEucMe8Mdd8rd4nnHxmRWLS0DCpyGaVlfFNn
qZzGDGMXqUzjjdOxQy8t6jJYWGP+aQR6ZwKRhSILRSPQ0EJDCw0tNByBRhYaWWhkodEINLbQ2EJjC41HoImF2ud5mVhoMgKdWujUQqcWOh2Bzix0ZqEz
C52NQFMLTS00tdB0BJpZaGahmYVmYy0RuJ5w/YRcQ6HRjupbqu+pvqnGugq5tkKur5BrLDTWWci1FnK9hVxzoZHu+jGSL+E7g9OLa3/h2wvPnvuAkRPU
W+xOUItrf+HbC8+e+4CRE6axd4JaXPsL31549twHjJygvsLcCWpx7S98e+HZcx8wckI29U5Qi2t/4dsLz577gJETUGgeRP8tsOdy/Bt8BxTSLsIzOWkU
XeotoTU5k+n9pfrL7a/V32yZV6V9NEPfPTlU7G4w9TUtqYP8lrBiM5gQuz3cyuk0r/RMyXaUuq2qlLNB1R7ydUWHs+o5f2A5LktBmubb9n3rfUkWmNK8
xm1LBOswfywvzn4PzrKbD+gUJY9fecG0kldjOWf0kD9U7Ybv2lwlsLf066pFxYW8TVdZP9uiQNHBayJwy4XyTLVHDTjytlWhXGFg02zllfFdR7sjSDIj
DnVrpvQ1pk1PkOQzb/hO2HFdzuasObdEyN3mvN7d0qo4M/ODVx8u7psOxTgj/oa93KAH9Kig7i4kEfoh6ieNi03FzI4e2/5sqN9MgqyJkCWQnNMy18nC
JAu96URJiSaXDO7lrV2JPruCFKTak2HbFJjlqtxjhW/WzKunKTak3FHiMTVopRqL+7zYYMYI7bKh+IeL+U9eCi510pryh5ywO13u0wfRimprulCRoJpm
NfFrUDP+oACplcqc8rsO9Z1syW3FMP3eFaECmkHz1u1OkOZFQB/Ql15zTl8EmF3vdeOCvBTtxcnS6a1sn+Fr13t13Ssmf2Rb/IdK80kEqE1Qm6A2QW2C
2gS1CWoT1CaoTVCboDZBbYLaBLUJahPUJqhNUJugNkFtgtoEtQlqE9QmqM1eBZHWpnFEvH3za1fh2zdznzJQpqBMQZmCMgVlCsoUlCkoU1CmoExBmYIy
BWUKyvTfKtOvX79S4lQp0/DxozaXSql+1L/1+pvelFHxo16+hv8yBWEKwhSEKQhTEKYgTEGYgjAFYQrCFIQpCFMQpv8bYeoCt/h9rhVi9x3tq0YpuIjI
JVSLUsklqFlQs6BmQc2CmgU1C2r2y6lZGIRgEIJBCAYhGIRgEIJBCAYhGIS++CAEww4MOzDswLDz0rBz8zeTQezQ
"""


class MessageRules(Base):
    """scripts/install.sh name_modules: messages.module for a table that has none."""

    LIST = os.path.join("plans", "services-before-module.txt")

    def setUp(self):
        super().setUp()
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            install = f.read()
        self.functions = "\n".join(re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}$", install).group(0)
                                   for name in ("table_has_module", "name_modules"))
        with open(os.path.join(REPO, self.LIST), encoding="utf-8") as f:
            self.rows = [line.split() for line in f if not line.startswith("#") and line.strip()]
        self.versions = [t.encode() for t in json.loads(zlib.decompress(base64.b64decode(PUBLISHED)))]
        self.table = os.path.join(self.t, "etc", "services", "amateur.json")
        os.makedirs(os.path.dirname(self.table))

    def write(self, data):
        with open(self.table, "wb") as f:
            f.write(data)

    def read(self):
        with open(self.table, "rb") as f:
            return f.read()

    def name_modules(self, source=REPO, fails=False):
        # must runs the install for real, without sudo: the tables are in the test's own folder.
        code, out = self.sh(f'STATION_SRC="{source}"\n' + self.functions + '\nmust() { shift; "$@"; }\nname_modules\n')
        self.assertEqual(code, 1 if fails else 0, out)
        return out

    def named(self, was):
        line = re.search(rb'\n([ \t]*)"encryption": false,', was)
        return was[:line.end()] + b"\n" + line.group(1) + b'"module": "ars",' + was[line.end():]

    def test_the_list_is_these_versions(self):
        self.assertEqual(self.rows, [[hashlib.sha256(v).hexdigest(), "amateur.json", "ars"] for v in self.versions])

    def test_each_published_version_gets_the_column_and_nothing_else(self):
        for version in self.versions:
            self.write(version)
            self.assertIn('messages.module is now "ars".', self.name_modules())
            self.assertEqual(self.read(), self.named(version))
            self.assertEqual(json.loads(self.read())["messages"]["module"], "ars")

    def test_a_second_run_changes_nothing(self):
        self.write(self.versions[0])
        self.name_modules()
        once = self.read()
        self.assertEqual(self.name_modules(), "")
        self.assertEqual(self.read(), once)

    def test_a_changed_table_is_not_touched(self):
        changed = self.versions[0].replace(b'"reference_old_s": ', b'"reference_old_s": 1', 1)
        self.assertNotEqual(changed, self.versions[0])
        self.write(changed)
        self.put("state/owns-radio", "")
        out = self.name_modules()
        self.assertEqual(self.read(), changed)
        self.assertIn("keeps the message rules that it had before", out)
        self.assertIn("set messages.module as docs/services.md tells", out)
        self.assertIn('is your own version, so it is not changed. The published one uses "ars".', out)

    def test_a_table_with_the_column_is_not_touched(self):
        for value in (b'"mars"', b"null"):
            data = self.named(self.versions[0]).replace(b'"ars",', value + b",")
            self.write(data)
            self.assertEqual(self.name_modules(), "")
            self.assertEqual(self.read(), data)

    def test_another_service_is_told_not_changed(self):
        self.table = os.path.join(self.t, "etc", "services", "other.json")
        self.write(self.versions[0])
        out = self.name_modules()
        self.assertEqual(self.read(), self.versions[0])
        self.assertIn("set messages.module as docs/services.md tells", out)
        self.assertNotIn("your own version", out)

    def test_no_list_stops_with_nothing_changed(self):
        self.write(self.versions[0])
        out = self.name_modules(source=self.t, fails=True)
        self.assertIn("die The list of published service tables is not there: " + os.path.join(self.t, self.LIST), out)
        self.assertEqual(self.read(), self.versions[0])


# station_values.py tables as it is, with the computer's folders moved into the test's and no sudo.
VALUES_RUN = """import os, subprocess, sys
repo, t = os.environ["REPO"], os.environ["T"]
sys.path.insert(0, os.path.join(repo, "scripts"))
import station_values as sv
sv.ETC, sv.GALE_DIR, sv.CONF = t + "/etc", t + "/gale", t + "/appliance.conf"
real = subprocess.run
subprocess.run = lambda argv, **kw: real(argv[1:] if argv[0] == "sudo" else argv, **kw)
sys.exit(sv.main(sys.argv[1:]))
"""

# What stage 8 calls and this test does not run. An install into the test's own folder is done; all else is noted.
STAGE_STUBS = r'''
STATION_SRC=$REPO BIN=$T/bin CTL=$T/ctl.sock CHANGED=0 ONLY='' PEERS=() ACTIVE=' gale-rx '
declare -a NAMES RESULT
NAMES[8]=controller
must() { echo "must $*" >>"$T/calls"; local a=("$@"); [[ ${a[0]} == sudo ]] && a=("${a[@]:1}")
    [[ ${a[0]} != install || ${!#} != "$T"/* ]] || "${a[@]}" || die "install failed"; }
quiet() { :; }; sudo() { :; }; getent() { :; }; at_pin() { :; }; radio_stamp() { echo stamp; }
build_tree() { mkdir -p "$TREE/tools" && touch "$TREE/tools/gale_rx.py"; }
systemctl() { [[ " $* " != *" is-active "* && " $* " != *" is-enabled "* ]] || return 0; }
answers() { :; }; controller_answers() { :; }; fresh_tree() { :; }; fresh_py() { :; }; radio_refresh() { :; }
health_side() { :; }; radio_side() { :; }; tuner_side() { :; }
values() { [[ $1 != tables ]] || python3 -IB "$T/values.py" "$@"; }
'''


class StageEight(Base):
    """install.sh stage 8 as a run takes it, with the values step: the published table gets its column, once."""

    FUNCTIONS = ("table_has_module", "name_modules", "no_radio_conf", "radio_configured", "shipped_services",
                 "tables_there", "rx_unit", "check_8", "work_8", "restart_both", "apply_values", "stage")

    def setUp(self):
        super().setUp()
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            install = f.read()
        self.functions = "\n".join(re.search(rf"(?ms)^{name}\(\) \{{[^\n]*\}}$|^{name}\(\) \{{.*?^\}}$", install).group(0)
                                   for name in self.FUNCTIONS)
        self.old = json.loads(zlib.decompress(base64.b64decode(PUBLISHED)))[0]
        self.named = self.old.replace('"encryption": false,\n', '"encryption": false,\n    "module": "ars",\n', 1)
        self.assertEqual(json.loads(self.named)["messages"]["module"], "ars")
        self.put("values.py", VALUES_RUN)
        self.put("bin/appliance-core", "")
        os.chmod(os.path.join(self.t, "bin", "appliance-core"), 0o755)

    def radio(self):
        self.put("etc/radios.json", "{}")

    def read(self, rel="etc/services/amateur.json"):
        with open(os.path.join(self.t, rel), "rb") as f:
            return f.read().decode()

    def run_stage(self, values=None, fresh=False):
        """One run of stage 8: (its output, the restarts of the core, the restarts of the controller)."""
        if values is not None:
            self.put("values/services/amateur.json", values)
        folder = "$T/values" if values is not None else ""
        before = len(self.calls())
        code, out = self.sh(STAGE_STUBS + self.functions + f'\nFRESH={int(fresh)} VALUES={folder}\nstage 8\n')
        self.assertEqual(code, 0, out)
        if values is not None:
            self.assertEqual(self.read("values/services/amateur.json"), values)  # never written
        calls = self.calls()[before:]
        core = calls.count("must systemctl --user restart appliance-core")
        return out, core, sum(c.startswith("restart_rx ") for c in calls)

    def check(self, radio, values, fresh=False):
        if radio:
            self.radio()
        else:
            os.unlink(os.path.join(self.t, "gale-rx.conf"))  # an empty file counts as a configured radio
        self.put("etc/services/amateur.json", self.old)
        out, core, controller = self.run_stage(values, fresh)
        self.assertEqual(self.read(), self.named, out)
        self.assertEqual(core, 1, out)
        # A controller with a radio reads the table at its next start; with none, stage 8 starts it.
        self.assertEqual(controller == 0, radio, out)
        out, core, controller = self.run_stage(values)
        self.assertEqual(self.read(), self.named, out)
        self.assertEqual(core, 0, out)

    def test_radio_and_the_old_table_in_the_values(self):
        self.check(True, self.old)

    def test_radio_and_no_values(self):
        self.check(True, None)

    def test_radio_fresh_run(self):
        self.check(True, self.old, fresh=True)

    def test_no_radio_and_the_old_table_in_the_values(self):
        self.check(False, self.old)

    def test_no_radio_and_no_values(self):
        self.check(False, None)

    def test_the_old_table_in_the_values_and_none_installed_or_the_shipped_one(self):
        with open(os.path.join(REPO, "plans", "services", "amateur.json"), encoding="utf-8") as f:
            shipped = f.read()
        self.radio()
        for installed in (None, shipped):
            if installed:
                self.put("etc/services/amateur.json", installed)
            out = self.run_stage(self.old)[0]
            self.assertEqual(self.read(), self.named, out)

    def test_an_operator_changed_table_is_not_changed(self):
        self.radio()
        changed = self.old.replace('"reference_old_s": ', '"reference_old_s": 1', 1)
        for values in (self.old, None):
            self.put("etc/services/amateur.json", changed)
            out, core, _ = self.run_stage(values)
            self.assertEqual(self.read(), changed, out)
            self.assertEqual(core, 0, out)
            self.assertIn("is your own version, so it is not changed", out)
        self.assertIn("kept as you changed it 1", self.run_stage(self.old)[0])

    def test_a_table_with_the_column_is_not_changed(self):
        self.radio()
        data = self.named.replace('"ars",', '"mars",')
        for values in (None, self.old):
            self.put("etc/services/amateur.json", data)
            out, core, _ = self.run_stage(values)
            self.assertEqual(self.read(), data, out)
            self.assertEqual(core, 0, out)

    def test_a_table_named_by_an_earlier_run_takes_newer_values(self):
        self.radio()
        self.put("etc/services/amateur.json", self.old)
        self.run_stage()
        newer = self.named.replace('"reference_old_s": ', '"reference_old_s": 1', 1)
        out, core, _ = self.run_stage(newer)
        self.assertEqual(self.read(), newer, out)
        self.assertEqual(core, 1, out)


class Kiosk(Base):
    """install.sh stage 7: the check of the station screen, with `ss` answers as the test gives them. The browser
    loses its connection for a moment when it goes from its waiting page to the station page."""

    STUBS = r'''
SCREEN=monitor KIOSK_DIR=$T/kiosk KIOSK_UNIT=$T/kiosk.service KIOSK_FALLBACK=$T/kiosk-fallback.service
KIOSK_DESCRIPTION=invented KIOSK_FILES=() URL=invented
sleep() { :; }
cmp() { true; }
diff() { true; }
systemctl() { true; }
# One character of $T/readings for each look: 1 the browser is connected, 0 it is not. The last one stays.
sudo() {
    local r
    [[ $1 == ss && $2 == -tnpH ]] || return 0
    r=$(<"$T/readings")
    ((${#r} == 1)) || echo "${r:1}" >"$T/readings"
    [[ ${r:0:1} == 0 ]] || echo 'ESTAB 0 0 x y users:(("chromium",pid=1,fd=1))'
}
'''

    def check(self, readings, body="check_7"):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            part = f.read().split("\n# ---- Stage 7: ")[1].split("\n# ---- Stage 8, ")[0]
        self.put("readings", readings + "\n")
        return self.sh(self.STUBS + part.partition("\n")[2] + "\n" + body + "\n")[0]

    def test_a_connection_that_holds_passes(self):
        self.assertEqual(self.check("1"), 0)

    def test_a_connection_lost_after_the_first_success_passes(self):
        # The first look is that of work_7, which returns at the first success.
        for readings in ("101", "1001"):
            self.assertEqual(self.check(readings, "kiosk_shows && check_7"), 0, readings)

    def test_no_connection_stops(self):
        self.assertNotEqual(self.check("0"), 0)

    def test_a_connection_that_does_not_hold_stops(self):
        self.assertNotEqual(self.check("10" * 30 + "0"), 0)


class WebScreen(Base):
    """install.sh stage 5: the two field guides that the GUIDE screen opens lie below the web folder."""

    GUIDES = ("NIFOG-2.02-2025-01.pdf", "AUXFOG-1.1.pdf")
    STUBS = r'''
WEB=$T/web SRC=$T/src DRY=0
at_pin() { true; }
npm_ci() { :; }
npm() { mkdir -p "$SRC/mARScom-web/dist" && echo page >"$SRC/mARScom-web/dist/index.html"; }
must() { "$@" || die "This command failed: $*"; }
'''

    def setUp(self):
        super().setUp()
        for name in self.GUIDES:
            self.put("src/mARScom-web/docs/references/cisa/" + name, "invented " + name)

    def stage(self, body):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            part = f.read().split("\n# ---- Stage 5: ")[1].split("\n# ---- Stage 6: ")[0]
        return self.sh(self.STUBS + part.partition("\n")[2] + "\n" + body + "\n")

    def guide(self, name):
        with open(os.path.join(self.t, "web/references", name), encoding="utf-8") as f:
            return f.read()

    def test_both_guides_are_installed(self):
        self.assertEqual(self.stage("work_5 && check_5")[0], 0)
        for name in self.GUIDES:
            self.assertEqual(self.guide(name), "invented " + name)

    def test_the_same_command_repairs_a_missing_guide(self):
        self.assertEqual(self.stage("work_5")[0], 0)
        for name in self.GUIDES:
            path = os.path.join(self.t, "web/references", name)
            if os.path.exists(path):
                os.remove(path)
            self.assertNotEqual(self.stage("check_5")[0], 0, name)
            self.assertEqual(self.stage("check_5 || work_5; check_5")[0], 0, name)
            self.assertEqual(self.guide(name), "invented " + name)


class InstalledCopy(unittest.TestCase):
    """install.sh started from the tree that it installs, which stage 8 deletes and copies from its own source. Only the
    part of the script before its first function runs here, then a line that says that the run would go on."""

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.home = tempfile.mkdtemp(prefix="ic.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.home, True)
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            head, mark, _ = f.read().partition("\n# ---- Output and log ----\n")
        self.assertTrue(mark)
        self.head = head + "\necho GOES ON\n"
        self.base = os.path.join(self.home, ".local/share/marscom-install")
        self.tree = self.copy(os.path.join(self.base, "station"))

    def copy(self, top):
        for rel, text in (("scripts/install.sh", self.head), ("tools/gale_rx.py", "")):
            path = os.path.join(top, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        return top

    def start(self, top, *argv, home=None):
        r = subprocess.run(["bash", os.path.join(top, "scripts/install.sh"), *argv], capture_output=True, text=True,
                           env={"HOME": home or self.home, "PATH": "/usr/bin:/bin"})
        return r.returncode, r.stdout, r.stderr

    def refused(self, *args, **kw):
        code, out, err = self.start(*args, **kw)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn("installed copy", err)
        self.assertIn("Start scripts/install.sh in", err)
        return err

    def test_an_installation_is_refused(self):
        for argv in ((), ("--stage", "8"), ("--station-files", "x"), ("--fresh", "--station-files", "x")):
            self.assertIn("folder that you installed from", self.refused(self.tree, *argv))

    def test_a_symbolic_link_does_not_get_past(self):
        link, home = os.path.join(self.home, "link"), os.path.join(self.home, "home")
        os.symlink(self.tree, link)
        self.refused(link)
        os.symlink(self.home, home)
        self.refused(self.tree, home=home)
        checkout = self.copy(os.path.join(self.home, "checkout"))
        shutil.rmtree(self.tree)
        os.symlink(checkout, self.tree)
        self.refused(checkout)

    def test_it_names_the_fetched_sources_when_they_are_there(self):
        source = self.copy(os.path.join(self.base, "src/mARScom-station"))
        self.assertIn(source, self.refused(self.tree))
        self.assertEqual(self.start(source)[:2], (0, "GOES ON\n"))

    def test_what_does_not_touch_the_tree_goes_on(self):
        for argv in (("--verify",), ("--dry-run",), ("--undo-quiet",)):
            self.assertEqual(self.start(self.tree, *argv)[:2], (0, "GOES ON\n"), argv)

    def test_a_checkout_goes_on(self):
        checkout = self.copy(os.path.join(self.home, "station"))
        self.assertEqual(self.start(checkout)[:2], (0, "GOES ON\n"))


# The station files that hold a station's identity (scripts/station_values.py, PLACES).
IDENTITY = {"appliance.conf", "book.csv", "core-channels.csv", "own_address.txt", "own_5066_address.txt",
            "peer_5066_addresses.txt", "upstream.env", "pi_known_hosts"}


class ReleaseFolder(Base):
    """mARScom#65: the installer takes no station's values and no identity from its source folder. build_tree is that
    of scripts/install.sh; the values folder is put in the release folder, where it does not belong."""

    @staticmethod
    def identity(top):
        return sorted(os.path.relpath(os.path.join(d, n), top) for d, _, names in os.walk(top) for n in names
                      if n in IDENTITY)

    def build(self):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            function = "\nbuild_tree() {" + f.read().split("\nbuild_tree() {")[1].split("\n}\n")[0] + "\n}\n"
        code, out = self.sh('must() { "$@"; }\nDRY=1 STATION_SRC=$T/release IDLE_SRC=$T/none\n' + function + "build_tree\n")
        self.assertEqual(code, 0, out)
        return self.identity(os.path.join(self.t, "tree"))

    def test_a_values_folder_and_an_identity_are_not_taken(self):
        release = os.path.join(self.t, "release")
        for folder in ("tools", "plans", "scripts"):
            shutil.copytree(os.path.join(REPO, folder), os.path.join(release, folder),
                            ignore=shutil.ignore_patterns("__pycache__"))
        self.assertEqual(self.identity(release), [], "the release folder holds an identity")
        for rel in ("appliance.conf", "book.csv", "identity/amateur/own_address.txt"):
            self.put(f"release/{rel}", "made up\n")
            self.put(f"release/station-files/{rel}", "made up\n")
        self.assertEqual(self.build(), [])
        self.put("release/plans/identity/amateur/own_address.txt", "made up\n")  # the search does find one
        self.assertEqual(self.build(), ["plans/identity/amateur/own_address.txt"])


@unittest.skipUnless(os.path.isfile(os.path.join(REPO, "tools", "agent_walk.py")), "not the assembled tree")
class StationTools(Base):
    """Every program that is run out of a station's tools folder, with every tools/ module it imports, is in the
    folder that scripts/install.sh build_tree makes. The programs are read from the sources: the command lines
    that name the station's folder, and the Python that is sent to a station over ssh. On a station they run out
    of ~/greybeard-ale, which holds what stage 9 (scripts/install_receiver.sh) copies from that folder."""

    def setUp(self):
        super().setUp()
        self.sources = os.path.dirname(REPO)
        for owner in ("station", "web", "link", "modem", "harness"):
            self.assertTrue(os.path.isdir(os.path.join(self.sources, "mARScom-" + owner)),
                            f"mARScom-{owner} is not beside the assembled tree")
        self.tree = os.path.join(self.t, "installed")
        self.build_tree()
        self.recv = os.path.join(self.t, "greybeard-ale")
        self.build_receiver()

    def station_files(self):
        """The rows of the index's station-files.txt for the other repositories' tools, plans and scripts."""
        station = os.path.join(self.sources, "mARScom-station")
        for top in ("tools", "plans", "scripts"):
            for path in sorted(glob.glob(os.path.join(REPO, top, "**"), recursive=True)):
                rel = os.path.relpath(path, REPO)
                if not os.path.isfile(path) or "__pycache__" in rel or os.path.exists(os.path.join(station, rel)):
                    continue
                # a repository keeps a file of the tree at the same path, or under integration/ (web: operator/)
                names = [(owner, os.path.join(sub, rel))
                         for owner, sub in (("modem", ""), ("modem", "integration"), ("link", ""),
                                            ("link", "integration"), ("web", "operator"), ("web", "integration"),
                                            ("harness", ""))]
                for owner, name in names:
                    if os.path.isfile(os.path.join(self.sources, "mARScom-" + owner, name)):
                        yield f"{owner} {name} {rel}\n"
                        break

    def build_tree(self):
        self.put("src/mARScom/station-files.txt", "".join(self.station_files()))
        for owner in ("web", "link", "modem", "harness"):
            os.symlink(os.path.join(self.sources, "mARScom-" + owner), os.path.join(self.t, "src", "mARScom-" + owner))
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            function = re.search(r"^build_tree\(\) \{\n.*?^\}\n", f.read(), re.M | re.S).group(0)
        station = os.path.join(self.sources, "mARScom-station")
        r = subprocess.run(["bash", "-c", 'set -euo pipefail\nmust() { "$@"; }\ndie() { echo "$*"; exit 1; }\n'
                            + function + "build_tree"], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "DRY": "0", "STATION_SRC": station, "TREE": self.tree,
                                "SRC": os.path.join(self.t, "src"),
                                "IDLE_SRC": os.path.join(station, "integration", "tools", "health_sample.py")})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def build_receiver(self):
        """The folder of an installed receiver, by the copy lines of work_receiver, from mkdir to cmake."""
        with open(os.path.join(REPO, "scripts", "install_receiver.sh"), encoding="utf-8") as f:
            lines = re.search(r'^    must mkdir -p "\$RECV/local".*?(?=^    # shellcheck [^\n]*SDR_CMAKE)', f.read(),
                              re.M | re.S).group(0)
        r = subprocess.run(["bash", "-c", 'set -euo pipefail\nmust() { "$@"; }\n' + lines], capture_output=True,
                           text=True, env={"PATH": "/usr/bin:/bin", "RECV": self.recv, "TREE": self.tree,
                                           "STATION_SRC": os.path.join(self.sources, "mARScom-station"),
                                           "USER_UNITS": os.path.join(self.t, "user")})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def programs(self):
        """{tools file: where it is run from}, with all that each one imports, also inside functions."""
        tools = os.path.join(REPO, "tools")
        local = {n[:-3] for n in os.listdir(tools) if n.endswith(".py")}

        def read(path):
            with open(path, encoding="utf-8") as f:
                return f.read()

        found = {}
        scripts = glob.glob(os.path.join(REPO, "scripts", "install*.sh"))
        python = glob.glob(os.path.join(tools, "*.py"))
        for path in [os.path.join(REPO, "scripts", "test-menu.sh"), *scripts, *python]:
            for number, line in enumerate(read(path).splitlines(), 1):
                if not line.lstrip().startswith("#") and ON_STATION.search(line):
                    for name in re.findall(r"\btools/(\w+\.(?:py|sh))\b", line):
                        found.setdefault(name, f"{os.path.relpath(path, REPO)}:{number}")
        for path in python:  # Python in a string: what is sent to a station
            for node in ast.walk(ast.parse(read(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and "\n" in node.value:
                    for names in IMPORT_LINE.findall(node.value):
                        for name in local.intersection(re.split(r"[ \t]*,[ \t]*", names)):
                            found.setdefault(name + ".py", f"{os.path.relpath(path, REPO)}:{node.lineno}")
        todo = list(found)
        while todo:
            name = todo.pop()
            path = os.path.join(tools, name)
            if not name.endswith(".py") or not os.path.isfile(path):
                continue
            for node in ast.walk(ast.parse(read(path))):
                if isinstance(node, ast.Import):
                    modules = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules = [node.module]
                else:
                    continue
                for module in local.intersection(m.split(".")[0] for m in modules):
                    if module + ".py" not in found:
                        found[module + ".py"] = f"tools/{name}:{node.lineno}"
                        todo.append(module + ".py")
        return found

    def test_every_program_and_import_is_installed(self):
        found = self.programs()
        for name in ("payload_modes_leg.py", "word_label_leg.py", "air_steps_leg.py", "frontend_leg.py",
                     "wwv_hold.py", "agent_walk.py", "gale_ctl.py", "health_sample.py", "test_slot.py"):
            self.assertIn(name, found)  # the reading of the sources still finds them
        self.assertEqual({n: w for n, w in found.items()
                          if not os.path.isfile(os.path.join(self.tree, "tools", n))}, {})

    def test_the_receiver_folder_has_the_scripts_modules_that_are_imported(self):
        local = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(REPO, "scripts", "*.py"))}
        todo = [os.path.join("tools", n) for n in self.programs() if n.endswith(".py")]
        needed = {}
        while todo:
            rel = todo.pop()
            if not os.path.isfile(os.path.join(REPO, rel)):
                continue
            with open(os.path.join(REPO, rel), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules = [node.module]
                else:
                    continue
                for module in local.intersection(m.split(".")[0] for m in modules):
                    name = os.path.join("scripts", module + ".py")
                    if name not in needed:
                        needed[name] = f"{rel}:{node.lineno}"
                        todo.append(name)
        self.assertIn(os.path.join("scripts", "station_values.py"), needed)  # the reading still finds it
        self.assertEqual({n: w for n, w in needed.items() if not os.path.isfile(os.path.join(self.recv, n))}, {})

    def test_the_payload_modes_station_side_answers(self):
        for folder in (self.tree, self.recv):
            with self.subTest(folder=os.path.basename(folder)):
                r = subprocess.run([sys.executable, "-I", "-B", "tools/payload_modes_leg.py", "step0"], cwd=folder,
                                   env={"HOME": self.t, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True,
                                   timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("ok", json.loads(r.stdout.strip().splitlines()[-1]))


class LiveUnits(Base):
    def test_the_check_of_a_live_unit_writes_no_pipe_error(self):
        """grep -q ends at its first match. The list must not come to it by a pipe: with PIPE ignored, as in the
        report at the end of a run, the list's printf then says "write error" (issue 172)."""
        self.put("units/gale-rtp-send.service", "unit\n")
        code, out = self.sh(r'''
trap '' PIPE
exec 2>&1
live_units() { printf '%s\n' gale-rtp-send; sleep 0.5; printf '%s\n' gale-live-110a; }
live_unit() { echo unit; }
systemctl() { :; }
receive_only_unit gale-rtp-send.service && echo OURS
''')
        self.assertEqual((code, out), (0, "OURS\n"))

    def test_only_a_unit_exactly_as_written_here_counts_as_receive_only(self):
        """Stage 10 leaves such a unit out of its list of what could transmit."""
        unit = "[Service]\nExecStart=/usr/bin/true %s\nNice=-5\n"
        for name, text in (("gale-rtp-send", unit), ("gale-live-110a", unit.replace("Nice=-5", "Nice=-6")),
                           ("gale-live-110d", unit), ("gale-other", unit)):
            self.put(f"units/{name}.service", text % name)
        out = self.sh(r'''
live_units() { printf '%s\n' gale-rtp-send gale-live-110a gale-live-110d; }
live_unit() { printf '[Service]\nExecStart=/usr/bin/true %s\nNice=-5\n' "$1"; }
systemctl() { [[ $2 != gale-live-110d ]] || echo /etc/systemd/system/gale-live-110d.service.d/x.conf; }
for u in gale-rtp-send gale-live-110a gale-live-110d gale-other; do
    if receive_only_unit "$u.service"; then echo "$u accepted"; else echo "$u refused"; fi
done
''')[1]
        self.assertEqual(out.splitlines(), ["gale-rtp-send accepted", "gale-live-110a refused",  # one line changed
                                            "gale-live-110d refused",  # a drop-in
                                            "gale-other refused"])  # not a name of ours


class ResultTexts(unittest.TestCase):
    """The result of the installer: the services that the operator added, and the way to give the values."""

    def test_an_added_service_is_listed_by_its_name(self):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            text = f.read()
        parts = [text[text.index(f"\n{n}() {{"):] for n in ("shipped_services", "service_label", "all_services")]
        functions = "".join(p[:p.index("\n}\n") + 3] for p in parts)
        with tempfile.TemporaryDirectory(dir=REPO) as d:
            os.makedirs(os.path.join(d, "values", "services"))
            with open(os.path.join(d, "values", "services", "invented.json"), "w", encoding="utf-8") as f:
                f.write('{"display_name": "INVENTED"}')
            p = subprocess.run(["bash", "-c", functions + 'for n in $(all_services); do service_label "$n"; done'],
                               capture_output=True, text=True,
                               env={**os.environ, "STATION_SRC": REPO, "VALUES": f"{d}/values", "TABLES": f"{d}/none"})
        self.assertEqual(p.stdout.split(), ["ARS", "INVENTED"], p.stderr)

    def test_no_call_names_the_guided_setup_first(self):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            end = f.read().split("This station has no call yet.")[1][:400]
        self.assertLess(end.index("guided_setup.py"), end.index("$URL"))


class Columns(unittest.TestCase):
    """say() of install.sh: no line on the screen is longer than 80 columns, except a command that the person copies."""

    def say(self, *texts, how="say"):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            text = f.read()
        functions = text[text.index("\nlog() {"):text.index("\ndie() {")]
        p = subprocess.run(["bash", "-c", f'LOG=\n{functions}\nfor t; do {how} "$t"; done', "say", *texts],
                           capture_output=True, text=True, check=True)
        self.assertEqual(p.stderr, "")
        return p.stdout

    def test_every_text_of_the_installer_fits(self):
        texts = []
        for name in ("install.sh", "install_fresh.sh", "install_modems.sh", "install_receiver.sh"):
            with open(os.path.join(REPO, "scripts", name), encoding="utf-8") as f:
                for kind, t in re.findall(r'\b(say|die) "((?:[^"\\\n]|\\.)*)"', f.read()):
                    texts.append(t if kind == "say" else f"STOP: {t}")
        self.assertGreater(len(texts), 80)
        out = self.say(*texts)
        long = [x for x in out.splitlines() if len(x) > 80 and not x.lstrip().startswith("python3 ")]
        self.assertEqual(long, [])
        self.assertEqual(out.split(), " ".join(texts).split())  # no word is lost or cut

    def test_a_command_stays_on_one_line(self):
        long = "/home/person/" + "a" * 90
        for command in (f"python3 {long}/guided_setup.py --dir {long}", f"  cd {long}",
                        f"  export MARSCOM_INDEX_REF={'0' * 90}", f"  {long}/scripts/install.sh --guided --screen monitor",
                        f"  git clone https://example.org/{'b' * 60}.git mARScom-station-000000000000"):
            self.assertEqual(self.say(command), command + "\n")
        text = "REFUSED: " + "word " * 30 + f"\n  cd {long}\n"
        self.assertIn(f"\n  cd {long}\n", self.say(text))
        self.assertEqual(self.say("  ./x " + "--more " * 20, how="say_command"), "  ./x " + "--more " * 20 + "\n")

    def test_a_command_in_a_stop_message_stays_whole(self):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            text = f.read()
        functions = text[text.index("\nmask() {"):text.index("\nwould() {")]
        functions += "".join(text[text.index(f"\n{n}() {{"):].split("\n}\n")[0] + "\n}\n" for n in ("must", "quiet"))
        command = "false " + "--option /a/long/path " * 6 + "end"
        for how in ("must", "quiet"):
            stand_ins = 'LOG=$1; shift; DRY=0; run() { "$@"; }; progress_start() { :; }; progress_stop() { :; }\n'
            os.makedirs(SCRATCH, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=SCRATCH) as d:
                p = subprocess.run(["bash", "-c", stand_ins + functions + f'{how} "$@"', "x", f"{d}/log",
                                    *command.split()], capture_output=True, text=True)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn(f"STOP: This command failed:\n  {command}\n", p.stderr)

    def test_the_settings_lines_of_a_stop_pass_the_check_as_printed(self):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            text = f.read()
        functions = text[text.index("\nmask() {"):text.index("\nwould() {")]
        functions += "\n" + re.search(r"^settings\(\) \{.*$", text, re.M).group(0) + "\n"
        functions += "".join(re.search(rf"^{n}\(\) \{{\n.*?^\}}\n", text, re.M | re.S).group(0)
                             for n in ("settings_ok", "write_settings"))
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d:
            for name, body in (("conf", "link = changed by hand\n"), ("example", "link = example\n")):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(body)
            names = f"LOG={d}/log DRY=0 CONF={d}/conf EXAMPLE={d}/example CAPTURES={d} WEB=/invented/{'w' * 90}\n"
            def run(command):
                return subprocess.run(["bash", "-c", names + functions + command], capture_output=True, text=True)
            stop = run("write_settings")
            self.assertEqual(stop.returncode, 1, stop.stderr)
            lines = stop.stderr.split("run again:\n")[1].split("The log is")[0]
            with open(os.path.join(d, "conf"), "a", encoding="utf-8") as f:
                f.write(lines)
            self.assertEqual(run("settings_ok").returncode, 0, lines)

    def test_layout_is_kept(self):
        self.assertEqual(self.say(""), "\n")
        self.assertEqual(self.say("   3  Sources                already there"), "   3  Sources                already there\n")
        self.assertEqual(self.say("      manual: " + "abcdefghi " * 10),
                         "      manual: " + "abcdefghi " * 5 + "abcdefghi\n      " + "abcdefghi " * 3 + "abcdefghi \n")
        self.assertEqual(self.say("The log is /" + "p" * 90), "The log is\n/" + "p" * 90 + "\n")

    def test_the_command_to_start_again_is_not_wrapped(self):
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            self.assertIn('say_command "  ${cmd% }"', f.read())


if __name__ == "__main__":
    unittest.main()
