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
import glob
import json
import os
import re
import shutil
import subprocess
import sys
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


# A station's copy of the tools: ~/greybeard-ale, or the controller's tree that it is copied from.
ON_STATION = re.compile(r"greybeard-ale[/\"' ]|CHECKOUT|ENG_ENTER=|eng_run |eng_keyed |\$(?:RECV|TREE)/")
IMPORT_LINE = re.compile(r"^\s*(?:import|from)[ \t]+(\w+(?:[ \t]*,[ \t]*\w+)*)", re.M)


@unittest.skipUnless(os.path.isfile(os.path.join(REPO, "tools", "agent_walk.py")), "not the assembled tree")
class StationTools(Base):
    """Every program that is run out of a station's tools folder, with every tools/ module it imports, is in the
    folder that scripts/install.sh build_tree makes. The programs are read from the sources: the command lines
    that name the station's folder, and the Python that is sent to a station over ssh. On a station they run out
    of ~/greybeard-ale, which holds what stage 9 (scripts/install_receiver.sh) copies from that folder."""

    def setUp(self):
        super().setUp()
        self.sources = os.path.dirname(REPO)
        for owner in ("station", "web", "link", "modem"):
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
                                            ("link", "integration"), ("web", "operator"), ("web", "integration"))]
                for owner, name in names:
                    if os.path.isfile(os.path.join(self.sources, "mARScom-" + owner, name)):
                        yield f"{owner} {name} {rel}\n"
                        break

    def build_tree(self):
        self.put("src/mARScom/station-files.txt", "".join(self.station_files()))
        for owner in ("web", "link", "modem"):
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


if __name__ == "__main__":
    unittest.main()
