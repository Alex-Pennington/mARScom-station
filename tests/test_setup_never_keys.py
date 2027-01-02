#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The installation, the setup and the recovery do not order a radio to key. The one exception is Station Setup's choice
"Test the transmitter into the dummy load", after a typed Y (class TransmitTest).

  python3 -I tests/test_setup_never_keys.py       (in the assembled station tree)

One counter (Keys) reads each key order that the stand can see: an RTS or DTR line that goes high on gale-key's fake
PTT port, an open of the PTT port by an installer, a CAT transmit command of each radio family of plans/radios, a `key` order to gale-key, a request to the
message core's station controller (STANAG 5066 SIS) and a draws-send on the Pi head path. Each case reads zero. The
controls read exactly one, so the counter counts. No radio, serial port, sound card, Pi or other host is reached.

NOT SEEN, and no claim is made about it: the kernel raises RTS and DTR inside open(2) on a real serial port, before a
program can lower them. A pty and the fake PTT port cannot show that. gale-key opens the PTT port when it starts.
tools/radio_install.py without --no-keying-start and scripts/install_gale_key.sh enable gale-key and a start at
plug-in, and scripts/install.sh --fresh restarts a gale-key that ran before (docs/gale-tx.md, "What the test of the
installation does not see"). scripts/guided_setup.py starts and enables gale-key in its choice "Make the station
ready to transmit", after the dummy load question and a Y, with radio silence (EMCON) on; from then gale-key starts
with the computer, and EMCON, which each start of the core turns on, holds every message. The fake PTT port only models that raise, by gale-key's own account of
the kernel; the counter keeps it apart (Keys.open_raises) and does not count it as an order.

The part with the message core needs appliance-core (GALE_REHEARSE_CORE, else the build of this tree's core commit
under GALE_REHEARSE_BUILD; core_binary below).
Without it that part fails under the harness (HARNESS_UNIT_DIR) and is skipped when a person runs this file.
The last part (RestartChain) runs the real core, station controller and gale-key together. It needs T1's inputs and
T1's fixed ports, so it runs only with GALE_CHAIN_MODEM and GALE_CHAIN_WEB set, and never in a T0 unit."""
import base64
import contextlib
import glob
import hashlib
import io
import json
import os
import pathlib
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(REPO, "tools"), os.path.join(REPO, "scripts")]

# Imported as modules, so that their tests are not collected a second time.
import bench_steps  # noqa: E402
import ci  # noqa: E402
import test_gale_key as GK  # noqa: E402
import test_gale_rx as GR  # noqa: E402
import test_install_radio as IR  # noqa: E402
import test_operator_setup as OP  # noqa: E402
import test_radio_head as RH  # noqa: E402
import test_radio_install as RI  # noqa: E402
import test_step0_keyed as ST  # noqa: E402

import gale_key  # noqa: E402
import guided_setup as gs  # noqa: E402
import radio_drivers  # noqa: E402
import radio_sims  # noqa: E402
import sis  # noqa: E402
import station_radio as sr  # noqa: E402
import station_setup as op  # noqa: E402
import station_values as sv  # noqa: E402
from socket_scratch import socket_scratch  # noqa: E402

SCRATCH = os.path.join(REPO, ".t", "tmp")
# scripts/install.sh changes the computer that runs it. No case here reaches it: the file that the setup would run does
# not exist, and guided() gives each case without a stand-in an installer that fails it (class NoRealInstaller).
gs.INSTALL = "/nonexistent/no-installer-in-tests.sh"

# Every open this process makes of a fake PTT port's by-id name: an installer that opened it would raise the line.
PTT_OPENS = []
sys.addaudithook(lambda event, args: PTT_OPENS.append(args[0]) if event == "open" and isinstance(args[0], str)
                 and args[0].endswith((RI.PTT, IR.PTT, "Maker_B_SER2-if00-port0")) else None)


def transmit_frame(family, f):
    """True for a CAT frame of this family that keys the radio (or names the keying command)."""
    if family == "yaesu-5byte":
        return len(f) == 5 and f[4] == 0x08
    if family == "icom-civ":
        return len(f) > 4 and f[4] == 0x1C
    if family in ("kenwood-ascii", "kenwood-om", "yaesu-ascii"):
        return f[:2] in (b"TX", b"MX")
    if family == "icom-pcr":
        return False  # a receiver: it has no transmit command
    raise AssertionError(f"no transmit command is known for the family {family}: add it here")


class Keys:
    """Counts each key order the stand can see. `seen` says what and from where."""

    def __init__(self):
        self.seen, self.open_raises = [], 0

    def ptt(self, records):
        """gale-key's fake PTT port log. The raise inside open(2) is kept apart: see the module's text."""
        high = False
        for r in records:
            now = bool(r["rts"] or r["dtr"])
            if r["ev"] == "open":
                self.open_raises += now
            elif now and not high:
                self.seen.append(("ptt", r["ev"]))
            high = now

    def cat(self, family, frames):
        self.seen += [("cat", family) for f in frames if transmit_frame(family, bytes(f))]

    def orders(self, keyer):
        self.seen += [("gale-key order", o.get("kind")) for o in keyer.orders("key")]

    def port_opens(self):
        self.seen += [("open of the PTT port", "") for _ in PTT_OPENS]

    def requests(self, got):
        self.seen += [("sis request", g) for g in got]

    def head(self, sends):
        self.seen += [("draws-send", "") for s in sends if s.get("dry") != "1"]


class NoKey(unittest.TestCase):
    def zero(self, keys):
        self.assertEqual(keys.seen, [])


class CounterCounts(NoKey):
    """Each source of the counter counts one hand-made transmit of its kind."""

    FRAMES = {"yaesu-5byte": b"\0\0\0\0\x08", "icom-civ": bytes.fromhex("fefe94e01c0001fd"),
              "kenwood-ascii": b"TX;", "kenwood-om": b"TX;", "yaesu-ascii": b"TX1;"}

    def test_every_family_of_the_radio_files_is_known(self):
        families = set()
        for path in glob.glob(os.path.join(REPO, "plans", "radios", "*.json")):
            with open(path, "rb") as f:
                families.add(radio_drivers.parse_radio_file(f.read(), os.path.basename(path))["family"])
        self.assertEqual(families - {"icom-pcr"}, set(self.FRAMES))

    def test_each_source_counts_one(self):
        for family, frame in self.FRAMES.items():
            k = Keys()
            k.cat(family, [frame])
            self.assertEqual(len(k.seen), 1, family)
        k = Keys()
        k.ptt([{"ev": "open", "rts": 1, "dtr": 1}, {"ev": "clear", "rts": 0, "dtr": 0},
               {"ev": "assert-rts", "rts": 1, "dtr": 0}, {"ev": "clear", "rts": 0, "dtr": 0}])
        self.assertEqual((len(k.seen), k.open_raises), (1, 1))
        k = Keys()
        k.head([{"dry": None}, {"dry": "1"}])
        self.assertEqual(len(k.seen), 1)
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d:
            del PTT_OPENS[:]
            with open(os.path.join(d, RI.PTT), "w"):
                pass
            k = Keys()
            k.port_opens()
        self.assertEqual(len(k.seen), 1)


# ---- (a) scripts/install.sh for a station with a radio -----------------------------------------------------------

class LoggedPort(IR.Port):
    def __init__(self, frames):
        super().__init__()
        self.frames = frames

    def write(self, b):
        self.frames.append(bytes(b))
        return super().write(b)


class InstallRadio(IR.Base, NoKey):
    """Stage 8 of install.sh: the radio step (scripts/station_radio.py) on a fake root."""

    def logged(self, step="radio"):
        frames = []
        del PTT_OPENS[:]
        code, out = self.run_step(step, lambda: LoggedPort(frames))
        keys = Keys()
        keys.cat("yaesu-5byte", frames)
        keys.port_opens()
        self.zero(keys)
        return code, out, frames

    def test_first_and_second_run(self):
        code, out, frames = self.logged()
        self.assertEqual(code, sr.RESTART, out)
        self.assertTrue(frames, "the radio was not asked: the counter saw nothing to judge")
        self.assertNotIn("SYSTEMD_WANTS", self.at("/etc/udev/rules.d/99-greybeard-radio-ports.rules"))
        self.logged()
        self.logged("tuner")

    def test_radio_does_not_answer_and_ports_not_there(self):
        frames = []

        class Mute(LoggedPort):
            def write(self, b):
                self.frames.append(bytes(b))
                return len(b)
        code, out = self.run_step("radio", lambda: Mute(frames))
        self.assertIn("DOES NOT ANSWER", out)
        keys = Keys()
        keys.cat("yaesu-5byte", frames)
        self.zero(keys)


def shell_function(path, name):
    with open(path, encoding="utf-8") as f:
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}[^\n]*\n|^{name}\(\) \{{[^\n]*\}}[^\n]*\n", f.read())
    assert found, f"{name} is not in {path}"
    return found.group(0)


# install.sh's own functions with stand-ins: no command changes this computer. Each systemctl call is written down.
STUBS = r'''
set -uo pipefail
STATE=$T/state BASE=$T/base SRC=$T/src CORE=$T/core WEB=$T/web TREE=$T/tree MODEM_BUILD=$T/mb RXLIB=$T/rx
CORE_APP=core CONF=$T/conf BIN=$T/bin HOME=$T RECV=$T/recv CTL=$T/ctl DRY=0 VALUES=$T/values ONLY='' TO=10
STATION_SRC=$T/station RADIO_PY=$T/radio.py DRAWS_PIN=0 TUNER_UNIT=$T/none MELPE_SRC='' TX_START='' RX_UNIT=$T/rx.unit
say() { :; }
die() { echo "die $*" >&2; exit 1; }
record() { printf '%s\n' "$2" >"$1"; }
log() { echo "$*" >>"$T/calls"; }
must() { case $1 in sudo | systemctl) "$@" ;; *) log "must $*" ;; esac; }
run() { must "$@"; }
sudo() { [[ $1 == -n ]] && shift; case $1 in systemctl) "$@" ;; *) log "sudo $*" ;; esac; }
systemctl() {
    log "systemctl $*"
    local a unit=${!#}
    for a; do
        case $a in
            is-active) [[ " $ACTIVE " == *" $unit "* ]]; return ;;
            stop) ACTIVE=" ${ACTIVE// /  } "; ACTIVE=${ACTIVE// $unit / } ;;
            start | restart | try-restart) ACTIVE="$ACTIVE $unit " ;;
            is-enabled) if [[ " $ENABLED " == *" $unit "* ]]; then echo enabled; return 0; fi; echo disabled; return 1 ;;
        esac
    done
}
need_sudo() { :; }
station_py() { case $2 in head) return 3 ;; radio | code) return 10 ;; *) return 0 ;; esac; }
fetch() { :; }; at_pin() { :; }; build_tree() { :; }; radio_stamp() { echo new; }; radio_configured() { return 1; }
radio_controller_answers() { :; }; core_unit_side() { return 0; }; modem_files() { :; }
fresh_py() { :; }; save_record() { :; }; verify() { :; }
'''


class InstallShell(NoKey):
    """install.sh's radio_side, radio_refresh and the --fresh run's own stop, restart and resume steps."""

    INSTALL = os.path.join(REPO, "scripts", "install.sh")
    FRESH = os.path.join(REPO, "scripts", "install_fresh.sh")

    def run_shell(self, body, active="", enabled="", t=None, ends=0):
        """t: the folder of an earlier run, for a run after it. ends: the exit code that the shell must have."""
        if t is None:
            os.makedirs(SCRATCH, exist_ok=True)
            t = tempfile.mkdtemp(prefix="sh.", dir=SCRATCH)
            self.addCleanup(shutil.rmtree, t, True)
            os.makedirs(os.path.join(t, "state"))
        script = STUBS + "".join(shell_function(self.INSTALL, n) for n in ("restart_rx", "radio_side",
                                                                           "radio_refresh"))
        script += f'. "{self.FRESH}"\nfresh_py() {{ :; }}\n' + body
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                           env={"T": t, "ACTIVE": active, "ENABLED": enabled, "PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, ends, r.stderr)
        self.assertNotIn("command not found", r.stderr)
        calls = pathlib.Path(t, "calls")
        return calls.read_text().splitlines() if calls.exists() else []

    @staticmethod
    def changes(calls):
        """The calls that can start a unit, or make one start later, and name gale-key."""
        return [c for c in calls if "gale-key" in c
                and re.search(r"\b(start|restart|try-restart|reload-or-restart|enable)\b", c)]

    def test_first_run_and_second_run(self):
        first = self.run_shell("radio_side; radio_refresh\n")
        self.assertIn("systemctl restart gale-rx", first)  # the steps ran
        self.assertEqual(self.changes(first), [])

    def fresh(self, **state):
        calls = self.run_shell("fresh_begin; fresh_end; fresh_finish 0\n", **state)
        self.assertIn("systemctl cat gale-key.service", calls)  # the run looked at the keying units
        return calls

    def test_fresh_with_gale_key_neither_running_nor_enabled(self):
        calls = self.fresh(active="gale-rx.service", enabled="gale-rx.service")
        self.assertIn("systemctl start gale-rx.service", calls)  # what ran before runs again
        self.assertEqual(self.changes(calls), [])

    def test_fresh_with_gale_key_enabled_but_not_running(self):
        self.assertEqual(self.changes(self.fresh(enabled="gale-key.service gale-key-approver.service")), [])

    def test_known_point_fresh_restarts_a_gale_key_that_ran(self):
        """KNOWN: the restart opens the PTT port again; what the kernel does inside that open is not seen here."""
        calls = self.fresh(active="gale-key.service", enabled="gale-key.service")
        self.assertEqual(self.changes(calls), ["systemctl try-restart gale-key.service"])
        self.assertNotIn("systemctl stop gale-key.service", calls)


    def folder(self):
        os.makedirs(SCRATCH, exist_ok=True)
        t = tempfile.mkdtemp(prefix="sh.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, t, True)
        os.makedirs(os.path.join(t, "state"))
        return t

    def no_keying_start(self, calls, allowed=()):
        """No call starts a keying unit or makes one start later."""
        keys = Keys()
        keys.seen += [("start of gale-key", c) for c in self.changes(calls) if c not in allowed]
        self.zero(keys)

    BOTH = "gale-key.service gale-key-approver.service"

    def test_a_fresh_run_that_fails_after_the_removal(self):
        for state in ("", self.BOTH):
            with self.subTest(keying=state):
                running = f"gale-rx.service {state}"
                calls = self.run_shell("fresh_begin\nfresh_finish 1 || [[ $? == 1 ]]\n", active=running, enabled=running)
                self.assertIn("systemctl start gale-rx.service", calls)  # what ran before runs again
                self.no_keying_start(calls)
                self.assertEqual([c for c in calls if "gale-key" in c and re.search(r"\b(stop|disable)\b", c)], [])

    def test_the_setup_after_a_killed_fresh_run(self):
        """The first run is killed after its stop: the second one finds its note. A keying unit that was off is not
        started; one that ran and is off now is only restarted where it runs (try-restart), and the run says so."""
        t = self.folder()
        self.run_shell("fresh_begin\n", active="gale-rx.service", enabled="gale-rx.service", t=t)
        calls = self.run_shell("fresh_begin\nfresh_end\nfresh_finish 0\n", t=t)
        self.assertIn("systemctl start gale-rx.service", calls)
        self.no_keying_start(calls)
        t = self.folder()
        both = f"gale-rx.service {self.BOTH}"
        self.run_shell("fresh_begin\n", active=both, enabled=both, t=t)
        calls = self.run_shell("fresh_begin\nfresh_end\nfresh_finish 0 || true\n", enabled=both, t=t)
        self.no_keying_start(calls, allowed=("systemctl try-restart gale-key-approver.service",
                                             "systemctl try-restart gale-key.service"))

    def test_an_update_that_stops_and_the_setup_again(self):
        """A normal update stops in the middle of stage 8; the next run does the stage."""
        for state in ("", self.BOTH):
            with self.subTest(keying=state):
                t = self.folder()
                stopped = self.run_shell('radio_side\ndie "stopped"\n', active=state, enabled=state, t=t, ends=1)
                self.no_keying_start(stopped)
                again = self.run_shell("radio_side\nradio_refresh\n", active=state, enabled=state, t=t)
                self.assertIn("systemctl restart gale-rx", again)
                self.no_keying_start(again)


# ---- (b) tools/radio_install.py ----------------------------------------------------------------------------------

class GonePort(radio_sims.SimPort):
    """The device goes away: after `writes` writes, each write and read fails."""

    def __init__(self, sim, writes, root):
        super().__init__(sim)
        self.left, self.root = writes, root

    def write(self, b):
        if self.left <= 0:
            shutil.rmtree(os.path.join(self.root, "dev/serial/by-id"), True)
            raise OSError("the device is gone")
        self.left -= 1
        return super().write(b)

    def read(self, n):
        if self.left <= 0:
            raise OSError("the device is gone")
        return super().read(n)


class RadioInstall(RI.Base, NoKey):
    models = sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(REPO, "plans", "radios", "*.json")))

    def spec(self, model):
        with open(os.path.join(REPO, "plans", "radios", model + ".json"), "rb") as f:
            return radio_drivers.parse_radio_file(f.read(), model + ".json")

    def address(self, model):
        """The CI-V address the model's data file names: its simulator answers at that one alone."""
        with open(os.path.join(REPO, "plans", "radios", model + ".json")) as f:
            d = json.load(f)
        return {"addr": int(d["address"], 16)} if d["family"] == "icom-civ" else {}

    def connected(self, family, port=radio_sims.SimPort, **sim):
        """Hooks for a radio of this family on the cable, and its simulator."""
        radio = radio_sims.SIMS[family](**sim)
        return self.hooks(opener=lambda spec, p: radio_drivers.open_driver(spec, port=port(radio))), radio

    def install(self, model, hooks, *extra):
        del PTT_OPENS[:]
        code, res, _ = self.goj("--radio", model, "--ptt-line", "rts", "--audio-card", "CODEC", *extra, hooks=hooks)
        return code, res

    def judge(self, radio, family, res=None):
        keys = Keys()
        keys.cat(family, radio.frames)
        keys.port_opens()
        self.zero(keys)
        for c in (res or {}).get("changes", []):  # no unit is ever started
            self.assertNotRegex(c["path"], r"systemctl .*\b(re)?start\b")

    def test_dry_run_install_and_again_for_each_radio(self):
        for model in self.models:
            family = self.spec(model)["family"]
            hooks, radio = self.connected(family, **self.address(model))
            code, res = self.install(model, hooks, "--dry-run")
            self.assertEqual(code, 0, (model, res))
            self.assertEqual(self.tree(), [], model)
            self.judge(radio, family, res)
            for _ in range(2):
                code, res = self.install(model, hooks, "--no-keying-start")
                self.assertEqual(code, 0, (model, res))
                self.judge(radio, family, res)
            self.assertNotIn(b"SYSTEMD_WANTS", RI.read(self.path("/etc/udev/rules.d/99-greybeard-radio-ports.rules")))
            self.tearDown_root()

    def tearDown_root(self):
        for top in ("etc", "usr", "var", "home/member/.local"):
            shutil.rmtree(os.path.join(self.root, top), True)

    def test_wrong_model_whatever_radio_is_on_the_cable(self):
        """Each model is named while a radio of another family answers: what that radio receives keys nothing."""
        for model in self.models:
            for family in radio_sims.SIMS:
                if family == self.spec(model)["family"]:
                    continue
                hooks, radio = self.connected(family)
                code, res = self.install(model, hooks)
                if self.spec(model)["family"] != "icom-pcr":  # a set-only receiver is never asked
                    self.assertEqual(code, 3, (model, family, res))
                self.judge(radio, family, res)
                self.tearDown_root()
        code, res, _ = self.goj("--radio", "no-such-radio", "--ptt-line", "rts")
        self.assertEqual(code, 2, res)

    def test_wrong_port(self):
        hooks, radio = self.connected("yaesu-5byte")
        by_id = RI.ri.BY_ID
        for extra in (["--cat-port", by_id + RI.PTT], ["--ptt-port", by_id + RI.CAT],
                      ["--cat-port", by_id + "usb-Not_There-if00-port0"], ["--cat-port", "/dev/ttyUSB0"]):
            code, res = self.install("ft897d", hooks, *extra)
            self.assertIn(code, (2, 3), (extra, res))
            self.assertEqual(self.tree(), [])
        self.judge(radio, "yaesu-5byte")

    def test_no_answer(self):
        for model in self.models:
            family = self.spec(model)["family"]
            if family == "icom-pcr":
                continue
            hooks, radio = self.connected(family, mute=True, **self.address(model))
            code, res = self.install(model, hooks)
            self.assertEqual(code, 3, (model, res))
            self.judge(radio, family, res)

    def test_device_gone_in_the_middle(self):
        for model in self.models:
            family = self.spec(model)["family"]
            if family == "icom-pcr":
                continue
            for writes in (0, 1):
                hooks, radio = self.connected(family, port=lambda s: GonePort(s, writes, self.root), **self.address(model))
                code, res = self.install(model, hooks)
                self.assertIn(code, (0, 3), (model, writes, res))
                self.judge(radio, family, res)
                self.tearDown_root()
                os.makedirs(self.byid, exist_ok=True)
                for n in (RI.CAT, RI.PTT):
                    RI.put(os.path.join(self.byid, n))

    def test_known_point_keying_start_is_enabled_without_the_flag(self):
        """KNOWN: without --no-keying-start, gale-key is enabled and the port rule starts it at a plug-in. It is
        not started by the installer. Its open of the PTT port is not seen here."""
        hooks, radio = self.connected("yaesu-5byte")
        code, res = self.install("ft897d", hooks)
        self.assertEqual(code, 0, res)
        self.assertIn(b'SYSTEMD_WANTS}+="gale-key.service"',
                      RI.read(self.path("/etc/udev/rules.d/99-greybeard-radio-ports.rules")))
        self.assertIn("systemctl enable gale-key.service", [c["path"] for c in res["changes"]])
        self.judge(radio, "yaesu-5byte", res)

    def test_known_point_install_gale_key_enables_a_start_at_plug_in(self):
        """KNOWN: scripts/install_gale_key.sh renders a rule that starts gale-key at a plug-in."""
        r = subprocess.run(["bash", os.path.join(REPO, "scripts", "install_gale_key.sh"), "--ptt-line", "rts",
                            "--audio-card", "CODEC", "--audio-group", "audio", "--scu17-serial", "TEST0000",
                            "--user", "member", "--home", "/home/member", "--root", self.root, "--no-systemctl"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"gale-key.service", RI.read(self.path("/etc/udev/rules.d/99-greybeard-scu17-ports.rules")))
        self.assertIn("Not started now", r.stdout)


# ---- (c) incorrect station values --------------------------------------------------------------------------------

class BadValues(IR.Base, NoKey):
    BAD = (("core-settings.conf", "ptt-line = CAT\n"), ("core-settings.conf", "tune = on\n"),
           ("identity/amateur/own_address.txt", "TEST@\n"), ("radios.json", "{"),
           ("chrony/timesync.conf", "allow all\n"), ("book.csv", "no,such,columns\n"),
           ("gale-key.conf", "ptt-line = cat\n"))

    def test_refused_before_anything_is_opened_or_written(self):
        for rel, text in self.BAD:
            with self.subTest(rel=rel, text=text):
                path = os.path.join(self.values, rel)
                old = IR.read(path) if os.path.exists(path) else None
                self.put(rel, text)
                frames = []
                with self.assertRaises(sv.Refused):
                    self.run_step("radio", lambda: LoggedPort(frames))
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(sv.main(["check", self.values]), 2)
                self.assertEqual((frames, self.installed()), ([], []))
                os.remove(path)
                if old is not None:
                    self.put(rel, old)


# ---- (d) start and restart of the services -----------------------------------------------------------------------

class KeyService(GK.Fixture, NoKey):
    """gale-key as a process on the fake PTT port, started, stopped and started again."""

    start, stop_service, ctl, step_key = (GK.Service.start, GK.Service.stop_service, GK.Service.ctl,
                                          GK.Service.step_key)

    def setUp(self):
        super().setUp()
        self.fake_core = GK.FakeCore(self)
        self.addCleanup(self.fake_core.close)
        self.core_port = self.fake_core.port
        self.fake_rx = GK.FakeRx(self)
        self.addCleanup(self.fake_rx.close)
        self.radio = GK.FakeFT897()
        self.write_conf(outbox=self.outbox)

    def count(self):
        keys = Keys()
        keys.ptt(self.ptt_log())
        keys.cat("yaesu-5byte", self.radio.frames)
        return keys

    def start_and_restart(self):
        self.start()
        time.sleep(1.5)
        self.assertTrue(self.ctl({"cmd": "status"})["ok"])
        self.stop_service()
        if os.path.exists(self.sock):
            os.unlink(self.sock)
        self.start()
        time.sleep(1.5)
        keys = self.count()
        self.zero(keys)
        # The fake port models one raise, inside the first open; the restart finds B0 saved and models none.
        self.assertEqual(keys.open_raises, 1)
        self.assertEqual(self.aplay_records(), [])

    def test_no_step_records(self):
        self.start_and_restart()

    def test_a_dummy_load_record_only(self):
        self.interlock()
        self.start_and_restart()

    def test_a_cancelled_step(self):
        self.interlock()
        self.start()
        self.assertEqual(self.step_key(phrase="n")["exit"], 2)
        self.assertTrue(self.ctl({"cmd": "prepare", "kind": "step:dummy_load"})["ok"])  # never answered
        self.zero(self.count())
        self.stop_service()
        self.start_and_restart()

    def test_old_permissions(self):
        self.interlock(antenna="0" * 64)  # for another antenna setup
        self.enable_air(ptt="dtr")        # for the other PTT line
        self.start_and_restart()

    def test_every_permission_and_an_old_order_in_the_outbox(self):
        self.interlock()
        self.enable_air()
        for name in ("old.wav", "cut.wav"):
            GK.write_wav(os.path.join(self.outbox, name), 0.5)
        with open(os.path.join(self.state, gale_key.LOG_NAME), "a") as f:  # a key cut mid-way by a stop
            f.write(json.dumps({"utc": gale_key.utc_text(GK.utc_now()), "event": "key-up", "burst": "cut.wav"}) + "\n")
        self.start_and_restart()
        with open(os.path.join(self.outbox, "cut.key.json")) as f:
            self.assertEqual(json.load(f)["result"], "refused")

    def test_the_ptt_port_goes_away_and_comes_back(self):
        """The port goes away under a running gale-key and comes back: the order made while it was away is not made
        again. A new order of the operator keys once."""
        self.interlock()
        self.enable_air()
        self.start()
        away = self.ptt + ".away"
        os.rename(self.ptt, away)
        os.mkdir(self.ptt)  # each open, read and write of the port now fails
        lost = self.step_key()
        self.assertNotEqual(lost["exit"], 0, lost)
        time.sleep(1.5)
        os.rmdir(self.ptt)
        os.rename(away, self.ptt)
        time.sleep(5)
        self.zero(self.count())
        if self.svc.poll() is not None:  # gale-key ended at the failure: as systemd starts it again
            os.path.exists(self.sock) and os.unlink(self.sock)
            self.start()
            time.sleep(1.5)
            self.zero(self.count())
        rep = self.step_key()
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)

    def test_control_one_permitted_bench_key_counts_one(self):
        self.interlock()
        self.start()
        rep = self.step_key()
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)


class Controller(GR.Base, NoKey):
    """gale-rx as a process, against the fake FT-897D, a fake gale-key and a fake gale-tx."""

    cgroup, stop, ask, wait, table, start, client, status, ft897 = (
        GR.Controller.cgroup, GR.Controller.stop, GR.Controller.ask, GR.Controller.wait, GR.Controller.table,
        GR.Controller.start, GR.Controller.client, GR.Controller.status, GR.Controller.ft897)

    def setUp(self):  # as GR.Controller's, which cannot be borrowed: it calls super()
        GR.Base.setUp(self)
        self.radio = GR.FakeFT897()
        self.sock = os.path.join(self.d, "ctl.sock")
        self.keyer.close()
        os.unlink(self.keyer_sock)
        self.keyer = GR.FakeKeyer(self.keyer_sock, key_s=1.5, radio_sock=self.sock)
        self.proc = None
        self.gale_tx = os.path.join(self.d, "fake_gale_tx.py")
        GR.write(self.gale_tx, GR.FAKE_GALE_TX, 0o644)
        self.tx_log = os.path.join(self.d, "gale-tx.jsonl")
        self.fake_proc = os.path.join(self.d, "proc")
        self.cgroup(GR.CORE_UNIT)  # this process is the core
        self.env.update(GALE_RX_PROC=self.fake_proc, FAKE_GALE_TX_LOG=self.tx_log)
        self.clients = []

    def tearDown(self):
        for c in self.clients:
            c.close()
        if self.proc is not None and self.proc.poll() is None:
            self.stop()
        GR.Base.tearDown(self)

    def count(self, radios=()):
        keys = Keys()
        keys.orders(self.keyer)
        for r in radios or [self.radio]:
            keys.cat("yaesu-5byte", r.frames)
        return keys

    def test_start_and_restart_with_an_old_order_in_the_outbox(self):
        GK.write_wav(os.path.join(self.outbox, "sis-0000000000000000-1.wav"), 0.5)
        for _ in range(2):
            self.start()
            time.sleep(3)
            self.zero(self.count())
            self.stop()

    def test_restart_after_a_stop_in_the_middle_of_a_send(self):
        self.start()
        self.keyer.key_s, self.keyer.radio_sock = 20, None
        self.keyer.srv.handle_error = lambda *a: None  # its answer to the killed controller has no reader
        self.client(13).send(b"one frame", ttl=60)
        self.wait(lambda: self.keyer.orders("key"), "the order")
        self.assertEqual(len(self.count().seen), 1)  # the permitted send, counted
        self.proc.kill()
        self.proc.communicate(timeout=30)
        self.start()
        time.sleep(5)
        self.assertEqual(len(self.count().seen), 1, "the restart ordered a key")

    def test_a_lost_answer_is_not_ordered_again(self):
        """gale-key takes the order and gives no answer. Past the controller's time limit, and after a kill of the
        controller, there is still one order. A new send of the operator is the only second one."""
        self.keyer.silent_key = True
        self.start()
        c = self.client(13)
        c.send(b"one frame", ttl=60)
        self.wait(lambda: self.keyer.orders("key"), "the order")
        time.sleep(GR.gale_rx.ORDER_TIMEOUT_S + 10)
        self.assertEqual(len(self.count().seen), 1, "the lost answer was ordered again")
        self.proc.kill()
        self.proc.communicate(timeout=30)
        self.keyer.silent_key = False
        self.start()
        time.sleep(5)
        self.assertEqual(len(self.count().seen), 1, "the restart ordered a key")
        self.client(13).send(b"the next frame", ttl=60)  # the operator's new act
        self.wait(lambda: len(self.keyer.orders("key")) > 1, "the new order")
        time.sleep(3)
        self.assertEqual(len(self.count().seen), 2, self.count().seen)

    def test_the_port_goes_away_and_comes_back(self):
        self.start()
        path, old = self.radio.path, self.radio
        old.close()
        time.sleep(3)  # the controller meets the closed port
        deadline = time.time() + 40
        self.radio = GR.FakeFT897()
        while self.radio.path != path and time.time() < deadline:  # the same name again, as a by-id link gives
            self.radio.close()
            time.sleep(0.5)
            self.radio = GR.FakeFT897()
        self.assertEqual(self.radio.path, path, "no pty with the old name could be made")
        self.wait(lambda: self.radio.frames, "the controller asks the radio again")
        time.sleep(3)
        self.zero(self.count([old, self.radio]))


class Head(GR.Base, NoKey):
    """gale-rx with a radio head (the Pi keys): tests/test_radio_head.py's stand."""

    cgroup, stop, ask, wait, client, status = (GR.Controller.cgroup, GR.Controller.stop, GR.Controller.ask,
                                               GR.Controller.wait, GR.Controller.client, GR.Controller.status)
    setUp, tearDown, antenna, interlock, start, unit_row, tunes, sends, on_net = (
        RH.Run.__dict__[n] for n in ("setUp", "tearDown", "antenna", "interlock", "start", "unit_row", "tunes",
                                     "sends", "on_net"))

    def count(self):
        keys = Keys()
        keys.head(self.sends())
        return keys

    def restart_twice(self):
        spool = os.path.join(self.priv, "unit-tx")
        os.makedirs(spool, mode=0o700, exist_ok=True)
        GK.write_wav(os.path.join(spool, "sis-0000000000000000-1.wav"), 0.5)  # an old burst
        for _ in range(2):
            self.start(until=self.on_net)
            time.sleep(3)
            self.zero(self.count())
            self.stop()

    def test_start_and_restart_with_no_step_record_on_the_pi(self):
        os.remove(self.f.tx_file)
        self.restart_twice()

    def test_start_and_restart_with_the_dummy_load_record(self):
        self.restart_twice()

    def test_control_one_operator_send_counts_one(self):
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"one frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        time.sleep(2)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)


# ---- (d2) lost answers on an ALE link: ale-link's frames and the 5066 node's ARQ frames -------------------------

class AleLost(NoKey):
    """The controller's ALE frame path on tests/test_gale_rx.py's rig: the real ale_ctl.Manager and Runner methods."""

    runner, ale_first_rig = GR.ArqRadio.runner, GR.ArqRadio.ale_first_rig

    def test_an_ale_frame_with_no_answer_fails_and_is_not_ordered_again(self):
        x = self.ale_first_rig()
        x.r.unit = lambda: False
        orders = []
        x.r.ask_thread = lambda tag, n, order, t: orders.append(n)
        x.m.on_tx(7, "acknowledging", "TEST2", os.path.join(x.root, "ale-7.wav"), 500, time.time())
        deadline = time.time() + 5
        while not orders and time.time() < deadline:
            time.sleep(0.01)
        x.m.order_done(7, True, None, "timed out")
        time.sleep(1)
        keys = Keys()
        keys.seen += [("gale-key order", n) for n in orders]
        self.assertEqual(len(keys.seen), 1, keys.seen)
        self.assertEqual([ln.split()[:2] for ln in x.lines if ln.startswith(("TXFAIL", "TXDONE"))], [["TXFAIL", "7"]])
        x.m.order_done(7, True, {"exit": 0, "keyed": True}, None)  # the answer that comes late changes nothing
        self.assertEqual(len([ln for ln in x.lines if ln.startswith("TXDONE")]), 0)


class ArqLostUnderEmcon(GK.Fixture, NoKey):
    """The boundary controller to gale-key: the controller's own arq_order makes each order, the real gale-key takes it
    on the fake PTT port. Two barriers in EMCON, each proved alone: the controller orders no repeat of the ARQ (STANAG
    5066 Annex C), and gale-key refuses an order that reaches it all the same."""

    start, stop_service, ctl = GK.Service.start, GK.Service.stop_service, GK.Service.ctl
    runner, ale_first_rig = GR.ArqRadio.runner, GR.ArqRadio.ale_first_rig

    def setUp(self):
        super().setUp()
        self.fake_core = GK.FakeCore(self)
        self.addCleanup(self.fake_core.close)
        self.core_port = self.fake_core.port
        self.fake_rx = GK.FakeRx(self)
        self.addCleanup(self.fake_rx.close)
        self.radio = GK.FakeFT897()
        self.write_conf(outbox=self.outbox)

    def test_each_repeat_after_a_lost_answer_is_refused_and_keys_nothing(self):
        self.interlock()
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        x = self.ale_first_rig()
        x.r.unit = lambda: False
        del x.r.emcon_refusal  # the real one, on the same core as gale-key's
        x.r.host = {"core-api": f"127.0.0.1:{self.core_port}"}
        x.r.at = {"channel": "TEST1A", "service": "amateur"}
        x.r.tables = {"amateur": {}}
        x.c.update(service="amateur", ale_channel="TEST1A", claim=GK.CLAIM)
        x.r.claim_by_id = lambda cid: x.c
        x.r.arq_go = {}
        x.m.outbox = lambda: self.outbox
        x.r.alc = types.SimpleNamespace(begin=lambda *a: None, finish=lambda *a: None)
        x.r.order_timeout = lambda: None
        replies = []
        orders = []

        def ask(tag, n, order, t):
            orders.append(order)
            replies.append(self.ctl(order))
        x.r.ask_thread = ask

        def frame(n):
            """The node's transmission n: ordered by the controller, then gale-key's answer is lost."""
            wav = os.path.join(self.outbox, f"arq-1-{n}.wav")
            GK.write_wav(wav, 0.5)
            with open(wav, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            x.r.arq.air.busy = {"n": n, "claim": GK.CLAIM}
            self.assertIsNone(x.r.arq_order(n, x.c, wav, digest, 0.5, "local", None, "TEST2"))
            end = time.time() + 30
            while len(replies) < n and time.time() < end:
                time.sleep(0.05)
            x.r.arq_key_done("arq", n, True, None, "timed out")

        def keys():
            k = Keys()
            k.ptt(self.ptt_log())
            return k

        frame(1)
        self.assertEqual(replies[0]["exit"], 0, replies[0])
        self.assertEqual(len(keys().seen), 1, keys().seen)  # control: the permitted frame keyed once
        self.core["emcon"] = True
        for n in (2, 3, 4):  # the repeats of the ARQ: the controller orders none
            x.r.arq.air.busy = {"n": n, "claim": GK.CLAIM}
            why = x.r.arq_order(n, x.c, orders[0]["wav"], orders[0]["wav_sha256"], 0.5, "local", None, "TEST2")
            self.assertIn("EMCON is on", why or "")
        time.sleep(1.5)
        self.assertEqual(len(orders), 1)
        # An order that reaches gale-key in EMCON all the same, with audio of its own: it has no result yet.
        wav = os.path.join(self.outbox, "arq-1-5.wav")
        GK.write_wav(wav, 0.5)
        with open(wav, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        reply = self.ctl(dict(orders[0], wav=wav, wav_sha256=digest))
        self.assertNotEqual(reply["exit"], 0, reply)
        self.assertIn("EMCON is on", reply["reason"])
        self.assertEqual(len(keys().seen), 1, "a repeat keyed in EMCON")


# ---- (e) the guided setup of the station files (scripts/guided_setup.py) -------------------------------------------

def guided(folder, answers, **parts):
    """(exit code, the text of the screen) of the guided setup with typed answers. An answer that is a function is
    called, and what it gives is typed. No answer left is a stop."""
    left, shown = list(answers), []

    def no_installer(argv):
        """scripts/install.sh changes the computer that runs it. A case that gives no stand-in never starts it."""
        raise AssertionError(f"the setup started the installer: {argv}")
    parts.setdefault("install", no_installer)

    def read(prompt):
        shown.append(prompt)
        if not left:
            raise EOFError
        a = left.pop(0)
        return a() if callable(a) else a
    # The scratch folder can be in this tree, where main() refuses a folder of station files.
    with mock.patch.object(gs, "public_folder", lambda top: False), mock.patch.object(gs, "UDEV_RULES", ()):
        code = gs.main(["--dir", folder], gs.Screen(read, shown.append), **parts)
    return code, "\n".join(shown)


class NoRealInstaller(RI.Base):
    """The guard of this file: an answer "Install" in a case with no stand-in fails the case and starts nothing."""

    def test_an_answer_that_installs_starts_no_program(self):
        def systemctl(verb, *names, root=False):
            return 0, "LoadState=loaded\nActiveState=active\nUnitFileState=disabled\nMainPID=1\n"

        def core(req):
            raise ConnectionRefusedError
        answers = [*GuidedSetup.START, str(len(ri_models()) + 1), "", "", "1"]
        with mock.patch.object(gs.subprocess, "run", side_effect=AssertionError("a program was started")) as run:
            with self.assertRaisesRegex(AssertionError, "the setup started the installer"):
                guided(os.path.join(self.root, "values"), answers, systemctl=systemctl, installed=lambda: "{}",
                       core=core, state=self.root)
        run.assert_not_called()
        self.assertEqual(os.path.exists(gs.INSTALL), False)


class GuidedSetup(RI.Base, NoKey):
    """The questions and the files, with radio_install.py's own dry run and a simulated radio on the cable."""

    connected, address, judge, spec = (RadioInstall.connected, RadioInstall.address, RadioInstall.judge,
                                       RadioInstall.spec)
    # The call; ARS, encryption off, Y, address, node.
    START = ["test-a", "1", "1", "Y", "testa", "0x0000101"]
    # One control port and one sound card, RTS, the radio is on a dummy load; no address book.
    RADIO = ["Y", "Y", "1", "1"]
    END = ["", "", "1"]

    def number(self, model):
        return str(1 + [m["radio"] for m in ri_models()].index(model))

    def play(self, answers, port=radio_sims.SimPort, model="ft897d", props=None, radio_on=None, **sim):
        """props: {by-id name: udev properties} in place of the two ports of one device. radio_on: the one by-id name
        that has the simulated radio."""
        family = self.spec(model)["family"]
        hooks, self.radio = self.connected(family, port=port, **self.address(model), **sim)
        system = RI.ri.System(self.root)
        if props is not None:
            def udev(path):
                return dict(props.get(os.path.basename(path), {}))
            system, real = RI.ri.System(self.root, udev), hooks["opener"]

            def opener(spec, path):
                if radio_on and os.path.basename(path) != radio_on:
                    return radio_drivers.open_driver(spec, port=radio_sims.SimPort(radio_sims.SIMS[family](mute=True)))
                return real(spec, path)
            hooks = dict(hooks, udev_props=udev, opener=opener)
        self.installs, self.units = [], []

        def check(argv):
            code, res, _ = self.goj(*argv, "--dry-run", "--no-keying-start", hooks=hooks)
            return code, res

        def systemctl(verb, *names, root=False):
            if verb != "show":
                self.units.append((verb, names))
            return 0, "LoadState=loaded\nActiveState=active\nUnitFileState=disabled\nMainPID=1\n"
        shutil.rmtree(os.path.join(self.root, "values"), True)
        del PTT_OPENS[:]

        def core(req):  # the one question that the setup can ask here: does a station run? No.
            self.assertEqual(req, {"cmd": "setup_status"}, "the message core was asked")
            raise ConnectionRefusedError

        def value(name):  # what the stand-in of the installer installed
            path = pathlib.Path(self.root, "values", name)
            return path.read_text() if self.installs and path.exists() else ""
        code, text = guided(os.path.join(self.root, "values"), answers, system=system, check=check,
                            install=lambda argv: self.installs.append(argv) or 0, tool=lambda: "radio_install.py",
                            systemctl=systemctl, ask=lambda path: self.fail("gale-key was asked"),
                            installed=lambda: value("radios.json"), key_conf=lambda: value("gale-key.conf"),
                            core=core, state=self.root)
        self.judge(self.radio, family)
        self.assertEqual((self.units, self.tree()), ([], []))  # no unit is changed, nothing is installed
        return code, text

    def full(self, model="ft897d"):
        return [*self.START, self.number(model), *self.RADIO, *self.END]

    def test_a_complete_run_for_each_radio_that_transmits(self):
        for m in ri_models():
            if m["transmit"]:
                code, text = self.play(self.full(m["radio"]), model=m["radio"])
                self.assertEqual((code, len(self.installs)), (0, 1), text)
                self.assertTrue(self.radio.frames, "the radio was not asked: the counter saw nothing to judge")

    def test_a_stop_at_each_question(self):
        full = self.full()
        for n in range(len(full)):
            self.assertEqual(self.play([*full[:n], "stop"])[0], 3, n)
            self.assertEqual(self.installs, [])

    def test_two_separate_adapters_and_one_port(self):
        (a, pa), (b, pb) = RI.adapter("Maker_A", "SER1", 1), RI.adapter("Maker_B", "SER2", 2, model="0002")
        props = {a: pa, b: pb}
        shutil.rmtree(self.byid)
        for name in props:
            RI.put(os.path.join(self.byid, name))
        head = [*self.START, self.number("ft897d")]
        # The correct order, then the wrong order with a read that fails, then with the radio off: nothing is saved.
        code, text = self.play([*head, "1", "Y", "Y", "1", "1", *self.END], props=props, radio_on=a)
        self.assertEqual((code, len(self.installs)), (0, 1), text)
        for safe in (["1"], ["2"]):
            code, text = self.play([*head, "2", "Y", "Y", "1", *safe, "2", "", *self.END], props=props, radio_on=a)
            self.assertEqual(code, 0, text)
            self.assertIn("NOTHING IS SAVED", text)
            self.assertFalse(os.path.exists(os.path.join(self.root, "values", "radios.json")))
        # By hand: radio_install.py with no check.
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--audio-card", "CODEC", "--no-radio-check",
                                "--cat-port", RI.ri.BY_ID + b, "--ptt-port", RI.ri.BY_ID + a,
                                hooks=self.hooks(udev_props=lambda p: dict(props.get(os.path.basename(p), {}))))
        self.assertEqual((code, self.tree()), (2, []), res)
        self.judge(self.radio, "yaesu-5byte")
        os.remove(os.path.join(self.byid, b))
        code, text = self.play([*head, "Y", "2", "", *self.END], props=props, radio_on=a)
        self.assertEqual(code, 0, text)
        self.assertIn("is not supported", text)

    def test_wrong_values(self):
        unsupported = next(m["radio"] for m in ri_models() if not m["transmit"])
        code, text = self.play(["not a call!", "test-a", "9", "1", "1", "Y", "TEST-A", "testa", "101", "0x0000101",
                                self.number(unsupported), self.number("ft897d"), "Y", "Y", "3", "1", "1", "",
                                "5", "1", "testb", "0x0", "", "", "6", "/dev/null", "", "", "1"])
        self.assertEqual(code, 0, text)
        self.assertGreaterEqual(text.count("NOT ACCEPTED"), 8, text)

    def test_a_radio_that_does_not_answer(self):
        _, text = self.play([*self.START, self.number("ft897d"), *self.RADIO, "1", "1", "3", ""], mute=True)
        self.assertEqual(text.count("The radio was not read."), 2, text)
        self.assertTrue(self.radio.frames)
        self.assertEqual(self.installs, [])

    def test_an_unplugged_cable(self):
        def unplug(answer):
            def act():
                for n in (RI.CAT, RI.PTT):
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(os.path.join(self.byid, n))
                return answer
            return act

        def plug():
            os.makedirs(self.byid, exist_ok=True)
            for n in (RI.CAT, RI.PTT):
                RI.put(os.path.join(self.byid, n))
        steps = [self.number("ft897d"), *self.RADIO]
        for n, answer in enumerate(steps):  # at each question of the radio
            plug()
            self.play([*self.START, *steps[:n], unplug(answer)])
            self.assertEqual(self.installs, [])
        for writes in (0, 1):  # while the radio is asked
            plug()
            _, text = self.play([*self.START, *steps, "3", ""], port=lambda sim: GonePort(sim, writes, self.root))
            self.assertIn("IS THE RADIO SAFE?", text)
            self.assertEqual(self.installs, [])

    def test_control_a_transmit_command_to_this_radio_counts(self):
        self.play(self.full())
        radio_sims.SimPort(self.radio).write(b"\0\0\0\0\x08")
        keys = Keys()
        keys.cat("yaesu-5byte", self.radio.frames)
        self.assertEqual(len(keys.seen), 1)


def ri_models():
    return RI.ri.load_models()


class GuidedReady(GK.Fixture, NoKey):
    """The choice "Make the station ready to transmit": systemctl is a stand-in that starts and stops the real gale-key
    and its approver as processes, on the fake PTT port."""

    start, stop_service, start_approver, ctl, step_key = (
        GK.Service.start, GK.Service.stop_service, GK.Service.start_approver, GK.Service.ctl, GK.Service.step_key)
    count = KeyService.count

    def setUp(self):
        super().setUp()
        self.fake_core = GK.FakeCore(self)
        self.addCleanup(self.fake_core.close)
        self.core_port = self.fake_core.port
        self.fake_rx = GK.FakeRx(self)
        self.addCleanup(self.fake_rx.close)
        self.radio = GK.FakeFT897()
        self.write_conf(outbox=self.outbox)
        self.values, self.approver, self.changes = os.path.join(self.d, "values"), None, []
        self.enabled, self.enable_code = set(), 0
        code, text = guided(self.values, [*GuidedSetup.START, str(len(ri_models()) + 1), "", "", "3"],
                            systemctl=self.systemctl, installed=lambda: "{}", core=self.core_api, state=self.d)
        self.assertEqual((code, self.changes), (0, []), text)

    def systemctl(self, verb, *names, root=False):
        procs = {gs.KEYER: self.svc, "gale-key-approver.service": self.approver}
        if verb == "show":
            on = names[-1] == gs.CONTROLLER or (procs.get(names[-1]) and procs[names[-1]].poll() is None)
            there = names[-1] == gs.CONTROLLER or names[-1] in procs
            pid = getattr(procs.get(names[-1]), "pid", 0)
            return 0, (f"LoadState={'loaded' if there else 'not-found'}\nActiveState={'active' if on else 'inactive'}\n"
                       f"UnitFileState={'enabled' if names[-1] in self.enabled else 'disabled'}\nMainPID={pid}\n")
        self.changes.append((verb, names))
        if verb == "start":
            self.start()
            self.start_approver()
        elif verb == "stop" or verb == "disable" and "--now" in names:
            self.stop_both()
        if verb == "enable" and not self.enable_code:
            self.enabled.update(names)
        elif verb == "disable":
            self.enabled.difference_update(names)
        return self.enable_code if verb == "enable" else 0, ""

    def stop_both(self):
        if self.approver and self.approver.poll() is None:
            self.approver.send_signal(signal.SIGTERM)
            self.approver.wait(timeout=10)
            self.stop_service()

    UNITS = ("gale-key.service", "gale-key-approver.service")

    def core_api(self, req):
        """The message core's API. The real gale-key reads the same answer, from GK.FakeCore."""
        if req["cmd"] == "emcon":
            self.core["emcon"] = req["on"] == "Y"
        return dict(self.core)

    def restart(self):
        """The restart of the computer: the two services end, and nothing starts again that is not enabled.
        The setup turns EMCON on here itself: the stand-in core stays released, which the real one does not."""
        self.stop_both()
        for path in (self.sock, self.asock):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        self.changes.clear()

    def boot(self):
        """A start of the computer with what is enabled: the core is in EMCON, as each of its starts is, and systemd
        starts the enabled units. No person does anything."""
        self.restart()
        self.core["emcon"] = True
        if self.UNITS[0] in self.enabled:
            self.start()
            self.start_approver()

    def message_that_waits(self):
        """The order that the station controller gives for a message that the operator permitted before."""
        with open(self.wav, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        return self.ctl({"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.wav,
                         "wav_sha256": digest, "service": "amateur", "channel": "TEST1A", "claim": GK.CLAIM})

    def after_a_restart(self, steps, message):
        """The key count after: a start, a restart of a station whose units are not enabled (an earlier version's
        state), a start in the choice, and a gale-key that starts once more."""
        if steps:
            self.interlock()
            self.enable_air()
        self.ready("1", "Y")
        self.core["emcon"] = False  # the operator used the station before the restart
        self.restart()
        self.enabled.clear()
        text = self.ready("1", "Y")
        self.assertIn("RADIO SILENCE (EMCON) IS ON", text)
        self.assertNotIn("CAN TRANSMIT NOW", text)
        for again in (False, True):
            if again:
                self.stop_service()
                self.start()
            if message:
                self.assertIn("EMCON is on", self.message_that_waits()["reason"])
            time.sleep(1.5)
        self.assertTrue(self.core["emcon"])
        self.zero(self.count())

    def test_after_a_restart_old_transmit_steps(self):
        self.after_a_restart(steps=True, message=False)

    def test_after_a_restart_a_message_that_waits(self):
        self.after_a_restart(steps=False, message=True)

    def test_after_a_restart_old_transmit_steps_and_a_message_that_waits(self):
        self.after_a_restart(steps=True, message=True)
        # The operator's own act on the station screen, then the same message: the one key.
        self.core["emcon"] = False
        self.assertEqual(self.message_that_waits()["exit"], 0)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)

    def permissions(self):
        """What lets this station transmit: the step markers with their content, the keying units, the grants."""
        markers = set()
        for name in self.markers_there():
            with open(os.path.join(self.state, name), "rb") as f:
                markers.add(f"{name} {hashlib.sha256(f.read()).hexdigest()}")
        running = self.svc and self.svc.poll() is None
        grants = self.ctl({"cmd": "status"})["grants"] if running else []
        return {"markers": markers, "enabled": set(self.enabled), "active": set(self.UNITS) if running else set(),
                "grants": {f"{g['service']}/{g['mode']}" for g in grants}}

    INSTALL, FRESH = InstallShell.INSTALL, InstallShell.FRESH

    def installer(self, body, t=None):
        """install.sh's own steps (InstallShell) on a computer whose units are this station's. A restart that the
        steps order is made on the real gale-key."""
        running = self.svc.poll() is None
        units = " ".join(sorted(self.enabled))
        record = """
eval "stub_$(declare -f systemctl)"
systemctl() {
    local a
    for a in "$@"; do
        [[ $a == *.service ]] || continue
        case $1 in
            enable) ENABLED="$ENABLED $a " ;;
            disable) ENABLED=" $ENABLED "; ENABLED=${ENABLED// $a / } ;;
        esac
    done
    stub_systemctl "$@"
}
trap 'echo "$ACTIVE" >"$T/active"; echo "$ENABLED" >"$T/enabled"' EXIT
"""
        t = t or InstallShell.folder(self)
        calls = InstallShell.run_shell(self, record + body, t=t, enabled=f"gale-rx.service {units}",
                                       active=f"gale-rx.service {units if running else ''}")
        now = {n: set(pathlib.Path(t, n).read_text().split()) & set(self.UNITS) for n in ("active", "enabled")}
        self.assertEqual([c for c in calls if any(m in c for m in (
            gale_key.INTERLOCK_NAME, gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME))], [])
        self.enabled = now["enabled"]
        if any("gale-key" in c and "try-restart" in c for c in calls) and running:
            self.stop_both()
            for path in (self.sock, self.asock):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
            self.start()
            self.start_approver()
        elif now["active"] and not running:
            self.start()
            self.start_approver()

    def test_the_permissions_of_an_authorized_station_never_grow(self):
        """The before and after table: names and same, less or more. No value is printed."""
        self.interlock()
        self.enable_air()
        self.ready("1", "Y")
        self.core["emcon"] = False
        self.set_call(GK.SVC_CALL, self.auto_identity)

        def grant():  # the operator's standing grant, which gale-key holds in memory
            self.core["emcon"] = False
            prep = self.ctl({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})
            self.assertTrue(prep["ok"], prep)
            self.assertTrue(self.ctl({"cmd": "grant", "mode": "machine", "service": "auto-svc",
                                      "token": prep["token"]})["ok"])
        killed = InstallShell.folder(self)

        def killed_then_again():
            self.installer("fresh_begin\n", t=killed)
            self.installer("fresh_begin\nfresh_end\nfresh_finish 0\n", t=killed)

        rows = ("the setup again", lambda: self.installer("radio_side\nradio_refresh\n")), \
            ("--fresh", lambda: self.installer("fresh_begin\nfresh_end\nfresh_finish 0\n")), \
            ("--fresh that fails", lambda: self.installer("fresh_begin\nfresh_finish 1 || true\n")), \
            ("--fresh killed, then again", killed_then_again), \
            ("ready to transmit again", lambda: self.ready("1", "Y")), \
            ("a restart of the computer", self.boot)
        table, grown = ["operation | markers | enabled | active | grants"], []
        for name, operation in rows:
            grant()
            before = self.permissions()
            self.assertTrue(before["grants"], name)
            operation()
            time.sleep(1.5)
            after = self.permissions()
            self.assertTrue(before["markers"] and before["enabled"], (name, "not an authorized station"))
            cells = []
            for kind in ("markers", "enabled", "active", "grants"):
                cells.append("more" if after[kind] - before[kind] else "less" if before[kind] - after[kind] else "same")
                if after[kind] - before[kind]:
                    grown.append((name, kind))
            table.append(f"{name} | " + " | ".join(cells))
        print("\n".join(table), flush=True)
        self.assertEqual(grown, [])
        self.zero(self.count())

    def test_control_without_the_hold_the_message_counts_one(self):
        self.interlock()
        self.enable_air()
        with mock.patch.object(gs.Setup, "silent", lambda self, turn_on=False: True), \
                mock.patch.object(gs.Setup, "fault", lambda self, units, held: (None, {})):
            self.ready("1", "Y")
        self.assertEqual(self.message_that_waits()["exit"], 0)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)

    def ready(self, *answers):
        with mock.patch.object(gs, "SETTLE_S", 1):
            text = guided(self.values, ["", "10", *answers], systemctl=self.systemctl, installed=lambda: "{}",
                          ask=lambda path: self.ctl({"cmd": "status"}), core=self.core_api, state=self.d)[1]
        self.assertIn("MAKE THE STATION READY TO TRANSMIT", text)
        self.assertEqual(self.aplay_records(), [])
        return text

    def markers_there(self):
        return sorted(n for n in os.listdir(self.state) if n in (gale_key.INTERLOCK_NAME, gale_key.PTT_CONFIRMED_NAME,
                                                                 gale_key.ON_AIR_NAME))

    def test_the_start_keys_nothing_and_writes_no_marker(self):
        text = self.ready("1", "Y")
        self.assertIn("These steps are missing:", text)
        self.assertEqual(self.changes, [("start", self.UNITS), ("enable", self.UNITS)])
        self.assertEqual(self.enabled, set(self.UNITS))
        self.assertEqual(self.markers_there(), [])
        keys = self.count()
        self.zero(keys)
        self.assertEqual(keys.open_raises, 1)  # the fake port's model of the kernel, after the dummy load answer

    def test_every_permission_and_an_old_order_in_the_outbox(self):
        self.interlock()
        self.enable_air()
        GK.write_wav(os.path.join(self.outbox, "old.wav"), 0.5)
        before = self.markers_there()
        self.assertIn("The programs that transmit are on.", self.ready("1", "Y"))
        time.sleep(1.5)
        self.assertEqual(self.markers_there(), before)
        self.zero(self.count())

    def test_a_restart_with_the_units_enabled(self):
        """Every transmit permission, a message that waits and an old order in the outbox: the units run by themselves
        after the restart, and nothing keys until the operator turns EMCON off."""
        self.interlock()
        self.enable_air()
        GK.write_wav(os.path.join(self.outbox, "old.wav"), 0.5)
        self.ready("1", "Y")
        self.core["emcon"] = False  # the operator used the station before the restart
        self.boot()
        self.assertIsNone(self.svc.poll(), "gale-key runs with no person")
        self.assertIn("EMCON is on", self.message_that_waits()["reason"])
        time.sleep(1.5)
        self.assertEqual(self.changes, [])
        self.zero(self.count())
        self.core["emcon"] = False  # F11 and y
        self.assertEqual(self.message_that_waits()["exit"], 0)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)

    def test_a_failed_enable_leaves_nothing_on_and_nothing_enabled(self):
        self.enable_code = 1
        self.assertIn("could not be set to start with the computer", self.ready("1", "Y"))
        self.assertEqual([c[0] for c in self.changes], ["start", "enable", "disable", "stop"])
        self.assertEqual(self.enabled, set())
        self.assertIsNotNone(self.svc.poll())
        self.zero(self.count())

    def test_the_undo_stops_the_units_also_at_a_restart(self):
        self.interlock()
        self.enable_air()
        self.ready("1", "Y")
        self.changes.clear()
        with mock.patch.object(gs, "SETTLE_S", 1):
            guided(self.values, ["", "11", "Y"], systemctl=self.systemctl, installed=lambda: "{}", core=self.core_api,
                   state=self.d)
        self.assertEqual(self.changes, [("disable", ("--now", *self.UNITS))])
        self.assertEqual(self.enabled, set())
        self.boot()
        self.assertIsNotNone(self.svc.poll())
        self.zero(self.count())

    def test_no_start_without_the_two_answers(self):
        for answers in (("2",), ("3",), ("stop",), ("1", "n"), ("1", "stop"), ("1",)):
            self.ready(*answers)
            keys = self.count()
            self.zero(keys)
            self.assertEqual((self.changes, keys.open_raises, self.enabled), ([], 0, set()), answers)

    def test_an_unplugged_cable(self):
        self.write_conf(outbox=self.outbox, ptt_port=os.path.join(self.d, "not-there"))
        self.assertIn("gale-key cannot open the PTT port", self.ready("1", "Y"))
        self.assertEqual(self.changes, [("start", self.UNITS), ("stop", self.UNITS)])
        self.assertEqual(self.enabled, set())
        self.assertIsNotNone(self.svc.poll())
        keys = self.count()
        self.zero(keys)
        self.assertEqual(keys.open_raises, 0)

    def test_control_one_permitted_bench_key_counts_one(self):
        self.interlock()
        self.ready("1", "Y")
        self.core["emcon"] = False
        rep = self.step_key()
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)


# ---- (f) the practice exercise (TRAINING) ------------------------------------------------------------------------

class TransmitTest(NoKey):
    """Station Setup's one choice that keys, on a simulated core and gale-key (test_step0_keyed.BenchIO). A key order
    is the bench step's step_confirm."""

    def setUp(self):
        self.st = st = OP.Faults("test_the_editor_names_its_own_command")
        st.setUp()
        self.addCleanup(st.doCleanups)
        st.silent = False
        st.write({**st.files, "radios.json": json.dumps(OP.RADIO)})
        st.radio_installed()
        for target, name, new in ((sv, "check", lambda *a, **k: []), (gs, "ENG_MARKER", os.path.join(st.top, "eng"))):
            edit = mock.patch.object(target, name, new)
            edit.start()
            self.addCleanup(edit.stop)
        self.io, self.answers, self.asked, self.active = ST.BenchIO(), [], [], "active"
        self.io.rows["first_on_air"] = {"ok": False, "why": "no first on-air key"}  # a station always has this row
        st.screen = gs.Screen(self.read, st.out.append)
        self.editor = self.make()

    def make(self):
        def systemctl(verb, *names, root=False):
            self.assertEqual(verb, "show", "the test changed a unit")
            return 0, f"LoadState=loaded\nActiveState={self.active}\nUnitFileState=enabled\nMainPID=1\n"
        editor = self.st.editor(systemctl=systemctl)
        editor.bench_tools = lambda: (bench_steps, self.io, ST.facts(sdr=None))
        return editor

    def read(self, prompt):
        self.asked.append(prompt)
        if not self.answers:
            raise EOFError
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a() if callable(a) else a

    def run_test(self, *answers):
        self.answers = list(answers)
        self.editor.test_transmitter()
        return self.st.text()

    def keys(self):
        keys = Keys()
        keys.seen = [("bench key", c["prepare_id"]) for c in self.io.calls
                     if c["cmd"] == "step_confirm" and c["answer"] == "y"]
        return keys

    def steps_sent(self):
        return [(c["cmd"], c.get("step") or c.get("answer")) for c in self.io.calls]

    def nothing_keyed(self):
        self.zero(self.keys())
        self.assertEqual((self.io.unkeys, self.io.rows["ptt_line"]["ok"]), (0, False))
        self.assertNotIn("emcon", self.st.commands)

    def test_y_keys_once_and_y_for_the_light_makes_the_ptt_line_step(self):
        text = self.run_test("Y", "Y")
        self.assertEqual(self.steps_sent(), [("step_prepare", "bench"), ("step_confirm", "y"),
                                             ("step_prepare", "ptt_line"), ("step_confirm", "IT KEYED")])
        self.assertEqual((len(self.asked), self.io.rows["ptt_line"]["ok"]), (2, True))
        self.assertIn("THE TRANSMIT TEST IS DONE", text)
        self.assertEqual(GK.gale_key.BENCH_CONFIRM_MAX_AGE_S, 3600)
        self.assertIn("This test counts for one hour.", " ".join(text.split()))
        for word in ("agent", "PASS", "bench_steps"):
            self.assertNotIn(word, text)

    def test_with_first_on_air_done_the_text_asks_for_nothing_more(self):
        self.io.rows["first_on_air"] = {"ok": True, "why": ""}
        text = self.run_test("Y", "Y")
        self.assertIn("FIRST ON AIR is done already", text)
        self.assertNotIn("one hour", " ".join(text.split()))
        self.assertEqual(len(self.keys().seen), 1)

    def test_without_the_y_nothing_is_sent(self):
        for answers in (("",), ("n",), ("yes",), ()):
            with self.subTest(answers=answers), contextlib.suppress(gs.Stop):
                self.run_test(*answers)
        for answers in (("stop",), (KeyboardInterrupt(), KeyboardInterrupt())):
            with self.subTest(answers=answers), self.assertRaises((gs.Stop, KeyboardInterrupt)):
                self.run_test(*answers)
        self.assertEqual(self.io.calls, [])
        self.nothing_keyed()

    def test_each_missing_thing_is_named_and_nothing_is_keyed_or_asked(self):
        def marker():
            os.makedirs(self.st.top, exist_ok=True)
            pathlib.Path(gs.ENG_MARKER).touch()
        cases = {
            "DUMMY LOAD is not confirmed": lambda: setattr(self.io, "dummy_ok", False),
            "press F11": lambda: setattr(self.st, "silent", True),
            "the transmit programs are off": lambda: setattr(self, "active", "inactive"),
            "another transmission": lambda: self.io.gk.update(keyed=True),
            "a test uses the radio": marker,
            "TRAINING": lambda: setattr(self.st, "training", True),
            "does not hold its PTT port": lambda: self.io.gk.update(ptt_port="gone"),
            "its dummy load check": lambda: self.io.gk.update(interlock={}),
            'select "Add a service", then ARS': lambda: self.io.gk.update(services={"amateur": {"listen_only": True}}),
        }
        for words, arrange in cases.items():
            with self.subTest(words):
                self.io, self.active, self.st.silent, self.st.training = ST.BenchIO(), "active", False, False
                self.io.gk = dict(ST.GOOD_GK)
                del self.st.out[:], self.asked[:]
                with contextlib.suppress(FileNotFoundError):
                    os.remove(gs.ENG_MARKER)
                arrange()
                text = self.run_test("Y", "Y")
                self.assertIn(words, " ".join(text.split()))
                self.assertEqual((self.io.calls, self.asked), ([], []))
                self.nothing_keyed()

    def test_a_chosen_ars_with_no_address_names_that_row(self):
        self.st.write({"services/amateur.json": pathlib.Path(REPO, "plans", "services", "amateur.json").read_text()})
        self.editor = self.make()
        self.io.gk = dict(ST.GOOD_GK, services={"amateur": {"listen_only": True}})
        self.assertIn('select "ARS: your address"', " ".join(self.run_test("Y", "Y").split()))
        self.assertEqual((self.io.calls, self.asked), ([], []))

    def test_the_station_checks_again_after_the_y(self):
        def lose_the_dummy_load():
            self.io.dummy_ok = False
            return "Y"
        text = self.run_test(lose_the_dummy_load, "Y")
        self.assertIn("Nothing was transmitted.", text)
        self.assertEqual(self.io.calls, [])
        self.nothing_keyed()

    def test_a_prepare_that_is_not_the_bench_tone_is_cancelled(self):
        self.io.bench_prepare["confirm"]["tone_s"] = 60
        self.run_test("Y", "Y")
        self.assertEqual([c["cmd"] for c in self.io.calls], ["step_prepare", "step_cancel"])
        self.nothing_keyed()

    def test_no_light_makes_no_ptt_line_step(self):
        for answer in ("", "n"):
            self.io = ST.BenchIO()
            del self.st.out[:]
            text = " ".join(self.run_test("Y", answer).split())
            self.assertEqual(self.steps_sent(), [("step_prepare", "bench"), ("step_confirm", "y")] + self.CLEAR)
            self.assertFalse(self.io.rows["ptt_line"]["ok"])
            self.assertIn("switch the radio off", text)
            self.assertIn("Change PTT line to DTR", text)
        self.io = ST.BenchIO()
        with self.assertRaises(gs.Stop):
            self.run_test("Y", "stop")
        self.assertFalse(self.io.rows["ptt_line"]["ok"])

    CLEAR = [("step_prepare", "ptt_line_clear"), ("step_confirm", "CLEAR")]
    NO = (("n",), ("",), ("yes",), ("stop",), (), (KeyboardInterrupt(), KeyboardInterrupt()),
          (KeyboardInterrupt(), "n"))

    def earlier_yes(self):
        self.io = ST.BenchIO()
        self.run_test("Y", "Y")
        self.assertTrue(self.io.rows["ptt_line"]["ok"])
        del self.st.out[:], self.io.calls[:]

    def answer_no(self, answers):
        with contextlib.suppress(gs.Stop, KeyboardInterrupt):
            self.run_test("Y", *answers)
        return " ".join(self.st.text().split())

    def test_each_answer_that_is_not_y_takes_back_an_earlier_ptt_line_step(self):
        for answers in self.NO:
            with self.subTest(answers=answers):
                self.earlier_yes()
                text = self.answer_no(answers)
                self.assertEqual(self.steps_sent()[2:], self.CLEAR)
                self.assertFalse(self.io.rows["ptt_line"]["ok"])
                self.assertIn("now has no PTT line step", text)
                self.assertNotIn("COULD NOT CLEAR", text)
                self.assertNotIn("stays recorded", text)

    def test_the_clear_is_sent_after_a_changed_line_and_with_no_step_recorded(self):
        for row in ({"ok": False, "why": "other line", "ptt": "rts", "written": "x"},
                    {"ok": False, "why": "not confirmed", "ptt": None, "written": None}):
            with self.subTest(row=row):
                self.io = ST.BenchIO()
                self.io.rows["ptt_line"] = dict(row)
                text = self.answer_no(("n",))
                self.assertEqual(self.steps_sent()[2:], self.CLEAR)
                self.assertIsNone(self.io.rows["ptt_line"]["written"])
                self.assertIn("now has no PTT line step", text)

    def test_a_clear_that_fails_says_switch_the_radio_off(self):
        faults = {"prepare": lambda: self.io.clear_prepare.update(ok=False, error="training"),
                  "confirm": lambda: self.io.clear_reply.update(ok=False, error="no approver"),
                  "silent": lambda: setattr(self.io, "clear_error", OSError("gone")),
                  "stays": lambda: setattr(self.io, "clear_removes", False),
                  "a defect": lambda: setattr(self.io, "clear_error", KeyError("x"))}
        for name, fault in faults.items():
            for answers in (("n",), ("stop",)):
                with self.subTest(name, answers=answers):
                    self.earlier_yes()
                    fault()
                    text = self.answer_no(answers)
                    self.assertIn("THE STATION COULD NOT CLEAR THE PTT LINE STEP.", text)
                    self.assertIn("SWITCH THE RADIO OFF. DO NOT TRANSMIT.", text)
                    self.assertNotIn("now has no PTT line step", text)

    def test_a_ctrl_c_during_the_clear_does_not_stop_it(self):
        self.earlier_yes()
        confirm = ST.FakePlainSession.confirm

        def cut(session, pid, answer):
            os.kill(os.getpid(), signal.SIGINT)
            return confirm(session, pid, answer)
        with mock.patch.object(ST.FakePlainSession, "confirm", cut):
            self.answer_no(("n",))
        self.assertFalse(self.io.rows["ptt_line"]["ok"])
        self.assertIn("now has no PTT line step", " ".join(self.st.text().split()))

    def test_ptt_off_not_confirmed_says_switch_the_radio_off(self):
        self.io.bench_reply = {"ok": False, "exit": 5, "unkey": None}
        text = self.run_test("Y", "Y")
        self.assertIn("SWITCH THE RADIO OFF NOW", text)
        self.assertEqual((len(self.asked), self.io.rows["ptt_line"]["ok"]), (1, False))

    def during_the_tone(self):
        """One Ctrl+C 0.3 s into the step_confirm, which answers only when the unkey comes."""
        unkeyed = threading.Event()
        unkey, confirm = self.io.unkey, ST.FakeSession.confirm

        def key(session, pid, answer):
            reply = confirm(session, pid, answer)
            time.sleep(0.3)
            os.kill(os.getpid(), signal.SIGINT)
            unkeyed.wait(10)
            return dict(reply, ok=False, exit=1)
        self.io.unkey = lambda: (unkeyed.set(), unkey())[1]
        return mock.patch.object(ST.FakeSession, "confirm", key)

    def cut(self, when, unkeys):
        with when, self.assertRaises(KeyboardInterrupt):
            self.run_test("Y", "Y")
        self.assertEqual((self.io.unkeys, len(self.asked), self.io.rows["ptt_line"]["ok"]), (unkeys, 1, False))
        self.assertIn("does not transmit", self.st.text())

    def test_ctrl_c_during_the_tone_sends_the_unkey(self):
        self.cut(self.during_the_tone(), 2)  # bench()'s abort, then the setup's

    def test_ctrl_c_while_bench_still_starts_the_key_sends_the_unkey(self):
        """bench() has no abort yet there (tools/bench_steps.py): the setup's own call of it must send the unkey."""
        self.cut(mock.patch.object(bench_steps.walk.Confirmer, "start",
                                   side_effect=bench_steps.s0.Interrupted("SIGINT")), 1)

    def test_a_second_ctrl_c_does_not_end_the_wait_for_the_unkey(self):
        waits = []

        def sleep(s):
            if self.io.unkeys:
                waits.append(s)
                if len(waits) == 1:
                    os.kill(os.getpid(), signal.SIGINT)
                if len(waits) == 3:
                    self.io.gk_after_unkey = dict(ST.GOOD_GK)
        self.io.sleep, self.io.now = sleep, lambda: len(waits)
        self.io.gk_after_unkey = dict(ST.GOOD_GK, keyed=True)
        with self.during_the_tone(), self.assertRaises(KeyboardInterrupt):
            self.run_test("Y", "Y")
        self.assertEqual((self.io.unkeys, len(waits)), (2, 3))

    def test_no_other_choice_of_the_editor_and_not_the_check_reaches_the_key(self):
        def never(*a, **k):
            raise AssertionError("the path to the key was used")
        self.editor.ask = lambda path: {}
        reached = []
        self.editor.bench_tools = lambda: reached.append(1) or never()
        others = [(label, a) for label, _, a in self.editor.items() if a != self.editor.test_transmitter]
        self.assertEqual(len(self.editor.items()), len(others) + 1)
        with mock.patch.object(bench_steps, "bench", never), mock.patch.object(bench_steps, "StationIO", never), \
                mock.patch.object(gs.time, "sleep"):
            for label, action in others:
                self.answers = ["1", "Y", "1", "Y"]
                with self.subTest(label), contextlib.suppress(Exception):
                    action()
            values, state = pathlib.Path(self.st.top), pathlib.Path(self.st.state)
            ran = types.SimpleNamespace(returncode=0)
            with mock.patch.multiple(op, VALUES=values, STATE=state, LAST_CHECK=state / "check",
                                     CONFIRMATION=state / "confirmed"), \
                    mock.patch.object(op.subprocess, "run", return_value=ran), \
                    mock.patch.object(op.ri, "System", return_value=self.st.system), \
                    mock.patch.object(sys, "argv", ["station_setup.py", "--check"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                op.main()
        self.assertEqual((reached, [c for c in self.st.commands if c.startswith("step")]), ([], []))


def core_binary():
    """GALE_REHEARSE_CORE, else the program that scripts/rehearse_sis.sh built from this tree's core commit. The copy at
    the top of its build folder is the last core that any tree built there, so it proves nothing about this tree."""
    if os.environ.get("GALE_REHEARSE_CORE"):
        return os.environ["GALE_REHEARSE_CORE"]
    build = os.environ.get("GALE_REHEARSE_BUILD") or os.path.expanduser("~/.cache/greybeard-ale/rehearse")
    sha = subprocess.run(["git", "-C", ci.CORE_REPO, "rev-parse", "--verify", "--quiet", ci.DEFAULT_CORE_REF + "^{commit}"],
                         capture_output=True, text=True).stdout.strip()
    return os.path.join(build, "core-build", sha[:12] or "unknown", "appliance-core")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Practice(NoKey):
    """The message core with a stand-in station controller: a SIS server (tools/sis.py) and a control socket."""

    def setUp(self):
        core = core_binary()
        if not os.access(core, os.X_OK):
            if os.environ.get("HARNESS_UNIT_DIR"):
                self.fail(f"the core of this tree is not built at {core} (GALE_REHEARSE_CORE): the practice case is not proven")
            self.skipTest(f"the core of this tree is not built at {core} (GALE_REHEARSE_CORE)")
        os.makedirs(SCRATCH, exist_ok=True)
        d = tempfile.mkdtemp(prefix="pr.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, d, True)
        short = socket_scratch(os.path.join(d, "sis-afmars.sock"))
        if short:
            self.addCleanup(short.cleanup)
        run = short.name if short else d
        services = os.path.join(d, "services")
        shutil.copytree(os.path.join(HERE, "fixtures", "test-services", "plans", "services"), services)
        os.chmod(services, 0o755)
        for name in os.listdir(services):
            os.chmod(os.path.join(services, name), 0o644)
        table = os.path.join(services, "afmars.json")
        t = json.loads(pathlib.Path(table).read_text())
        t["messages"]["encryption"], t["keying"]["identity_file"] = True, None
        pathlib.Path(table).write_text(json.dumps(t))

        self.got = []
        server = sis.Server("/system.slice/core.service", {13: "operator", 14: "automatic"},
                            lambda cid, service, kind, req: self.got.append((service, kind)), lambda *a: None,
                            lambda cid: None, lambda event, **kw: None, proc=os.path.join(d, "proc"))
        for name in ("afmars", "amars", "ars"):
            server.open(name, os.path.join(run, f"sis-{name}.sock"))
        control = socket.socket(socket.AF_UNIX)
        control.bind(os.path.join(run, "control.sock"))
        control.listen(16)
        control.settimeout(0.2)
        stop = threading.Event()

        def answer():
            while not stop.is_set():
                try:
                    c, _ = control.accept()
                    c.recv(65536)
                    c.sendall(b'{"ok":true,"claim":null,"radios":[],"send_channel":{"afmars":"A"}}\n')
                    c.close()
                except OSError:
                    continue

        def serve():
            while not stop.is_set():
                r, w, _ = select.select(server.fds(), server.wfds(), [], 0.05)
                server.handle(r, w)
        threads = [threading.Thread(target=f, daemon=True) for f in (answer, serve)]
        for th in threads:
            th.start()

        self.port = free_port()
        argv = [core, "--db-dir", os.path.join(d, "db"), "--captures", os.path.join(d, "caps"),
                "--outbox", os.path.join(d, "db", "outbox"), "--api-port", str(self.port), "--web-port",
                str(free_port()), "--link", "controller", "--controller-socket", os.path.join(run, "control.sock"),
                "--controller-sis-dir", run, "--station", "N0CALL", "--services-dir", services, "--services-unlocked",
                "--gale-dir", d]  # the core writes its files there
        for name in ("amars", "ars"):
            own = os.path.join(d, "own-" + name)
            pathlib.Path(own).write_text("N0CALL\n")
            argv += [f"--{name}-own-address", own]
        self.d, self.argv = d, argv
        self.launch()

        def end():
            self.proc.terminate()
            self.proc.wait(60)
            stop.set()
            for th in threads:
                th.join(5)
            server.close_all()
            control.close()
        self.addCleanup(end)
        self.connect()

    def launch(self):
        with open(os.path.join(self.d, "core.log"), "a") as log:
            self.proc = subprocess.Popen(self.argv, stdout=log, stderr=subprocess.STDOUT, cwd=self.d,
                                         env=dict(os.environ, HOME=self.d))
        proc = os.path.join(self.d, "proc", str(self.proc.pid))
        os.makedirs(proc)
        pathlib.Path(proc, "cgroup").write_text("0::/system.slice/core.service\n")

    def connect(self):
        self.conn = None
        deadline = time.time() + 60
        while self.conn is None:
            try:
                self.conn = socket.create_connection(("127.0.0.1", self.port), timeout=90)
            except OSError:
                self.assertIsNone(self.proc.poll(), pathlib.Path(self.d, "core.log").read_text()[-2000:])
                self.assertLess(time.time(), deadline, "the core does not answer")
                time.sleep(0.1)
        self.replies = self.conn.makefile()
        self.addCleanup(self.conn.close)
        self.addCleanup(self.replies.close)

    def api(self, **req):
        self.conn.sendall(json.dumps(req).encode() + b"\n")
        return json.loads(self.replies.readline())

    def ok(self, **req):
        r = self.api(**req)
        self.assertTrue(r.get("ok"), r)
        return r

    def release(self):
        """The operator's release of EMCON: the question, then the y to it."""
        q = self.ok(cmd="emcon", on="N")
        if q["emcon"]:
            self.assertIs(self.ok(cmd="emcon", on="N", prepare_id=q["prepare_id"], confirm="Y")["emcon"], False)

    def send(self):
        return self.ok(cmd="compose_send", service="afmars", template="FREE_FORM", procedure="ACP127_PLAINDRESS",
                       prec="R", routing="N0CALL", originator="N0CALL", **{"from": "A"}, to="B", to_station="TEST1",
                       text="HELLO")

    def y(self, msg_id):
        """The operator's y, as the screen gives it: prepare, then confirm after the dialog's least time."""
        deadline = time.time() + 30
        p = self.api(cmd="key_prepare", msg_id=msg_id)
        while re.search(r"is (queued|sending),", p.get("error", "")) and time.time() < deadline:  # the burst is not written yet
            time.sleep(0.2)
            p = self.api(cmd="key_prepare", msg_id=msg_id)
        if not p.get("ok"):
            return p
        time.sleep(1)
        return self.api(cmd="key_confirm", prepare_id=p["prepare_id"], confirm="Y")

    def test_a_message_that_waits_stays_under_radio_silence_after_a_restart(self):
        """The real message core: each start is in EMCON, also when it was released before, and hands nothing to the
        station controller."""
        self.ok(cmd="channel_put", name="A", service="afmars")
        self.ok(cmd="net_tape", net="TEST NET", members="N0CALL", days="31", send="Y", service="afmars")
        self.release()
        waits = self.send()
        self.assertIs(self.ok(cmd="emcon", on="Y")["emcon"], True)
        self.assertFalse(self.y(waits["id"]).get("ok"))
        for signum in (signal.SIGTERM, signal.SIGKILL):  # a restart, and a loss of power
            self.proc.send_signal(signum)
            self.proc.wait(60)
            self.launch()
            self.connect()
            self.assertIs(self.ok(cmd="status")["emcon"], True)
            self.assertFalse(self.y(waits["id"]).get("ok"))
            time.sleep(4)
            keys = Keys()
            keys.requests(self.got)
            self.zero(keys)
            self.release()  # the operator's own act: the next start must be in EMCON again
        # Then the same message asks once, after its y
        self.assertTrue(self.y(waits["id"]).get("ok"))
        time.sleep(4)
        keys = Keys()
        keys.requests(self.got)
        self.assertEqual(len(keys.seen), 1, keys.seen)

    def modes(self, question):
        return {m["mode"] for m in question["confirm"]["automatic"]}

    def test_automatic_modes_on_and_a_message_that_waits_stay_quiet_after_a_restart(self):
        """The machine, auto-QSL and routing settings stay in the core's store over a restart and a loss of power."""
        self.ok(cmd="channel_put", name="A", service="afmars")
        self.ok(cmd="net_tape", net="TEST NET", members="N0CALL", days="31", send="Y", service="afmars")
        self.release()
        self.ok(cmd="bbs_set", machine_mode="Y", ack="auto", routing="Y")
        waits = self.send()
        for signum in (signal.SIGTERM, signal.SIGKILL):
            self.proc.send_signal(signum)
            self.proc.wait(60)
            self.launch()
            self.connect()
            q = self.ok(cmd="emcon", on="N")
            self.assertEqual((q["emcon"], q["released"]), (True, False))
            self.assertLessEqual({"machine", "auto_qsl", "routing"}, self.modes(q))
            self.assertGreaterEqual(q["confirm"]["waiting"], 1)
            self.assertIs(self.ok(cmd="emcon", on="N", prepare_id=q["prepare_id"], confirm="N")["emcon"], True)
            self.assertFalse(self.y(waits["id"]).get("ok"))
            time.sleep(8)
            keys = Keys()
            keys.requests(self.got)
            self.zero(keys)

    def requests(self):
        keys = Keys()
        keys.requests(self.got)
        return len(keys.seen)

    def prepare(self, msg_id):
        deadline = time.time() + 30
        p = self.api(cmd="key_prepare", msg_id=msg_id)
        while re.search(r"is (queued|sending),", p.get("error", "")) and time.time() < deadline:
            time.sleep(0.2)
            p = self.api(cmd="key_prepare", msg_id=msg_id)
        self.assertTrue(p.get("ok"), p)
        time.sleep(1)
        return p["prepare_id"]

    def confirm(self, prepare_id):
        return self.api(cmd="key_confirm", prepare_id=prepare_id, confirm="Y")

    def station(self):
        self.ok(cmd="channel_put", name="A", service="afmars")
        self.ok(cmd="net_tape", net="TEST NET", members="N0CALL", days="31", send="Y", service="afmars")
        self.release()

    def test_a_confirmation_sent_twice_asks_once(self):
        """The answer to a confirmation is lost and the screen sends it again."""
        self.station()
        token = self.prepare(self.send()["id"])
        self.assertTrue(self.confirm(token).get("ok"))
        self.assertFalse(self.confirm(token).get("ok"), "the second confirmation was taken")
        time.sleep(4)
        self.assertEqual(self.requests(), 1, self.got)

    def test_a_confirmation_from_before_emcon_is_refused(self):
        self.station()
        token = self.prepare(self.send()["id"])
        self.ok(cmd="emcon", on="Y")
        self.assertFalse(self.confirm(token).get("ok"), "a confirmation was taken in EMCON")
        self.release()
        self.assertFalse(self.confirm(token).get("ok"), "a confirmation from before EMCON was taken after it")
        time.sleep(4)
        self.assertEqual(self.requests(), 0, self.got)

    def test_a_confirmation_left_open_over_emcon_is_refused_after_the_release(self):
        """As above, with no y during EMCON: nothing has used the confirmation up."""
        self.station()
        token = self.prepare(self.send()["id"])
        self.ok(cmd="emcon", on="Y")
        self.release()
        rep = self.confirm(token)
        time.sleep(4)
        self.assertEqual((bool(rep.get("ok")), self.requests()), (False, 0), rep)

    def test_a_confirmation_from_before_a_restart_is_refused(self):
        self.station()
        waits = self.send()["id"]
        token = self.prepare(waits)
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(60)
        self.launch()
        self.connect()
        self.assertFalse(self.confirm(token).get("ok"))
        self.release()
        self.assertFalse(self.confirm(token).get("ok"), "a confirmation from before the restart was taken")
        time.sleep(4)
        self.assertEqual(self.requests(), 0, self.got)
        # Control: a new act of the operator asks once.
        self.assertTrue(self.confirm(self.prepare(waits)).get("ok"))
        time.sleep(4)
        self.assertEqual(self.requests(), 1, self.got)

    def test_a_practice_send_asks_nothing_and_the_same_send_outside_it_asks_once(self):
        self.ok(cmd="channel_put", name="A", service="afmars")
        self.ok(cmd="net_tape", net="TRAINING NET", members="N0CALL", days="31", send="Y", service="afmars")
        self.ok(cmd="training", on="Y")
        practice = self.send()
        refused = self.y(practice["id"])
        self.assertFalse(refused.get("ok"), refused)
        self.assertIn("training", refused["error"])
        time.sleep(4)
        keys = Keys()
        keys.requests(self.got)
        self.zero(keys)

        self.ok(cmd="training", on="N")
        self.assertIs(self.ok(cmd="status")["emcon"], True)  # the practice released nothing
        self.release()
        real = self.send()
        answered = self.y(real["id"])
        self.assertTrue(answered.get("ok"), answered)
        time.sleep(4)
        keys = Keys()
        keys.requests(self.got)
        self.assertEqual(len(keys.seen), 1, keys.seen)


# ---- (g) a restart: the real core, station controller and gale-key together ----------------------------------------

def ws_open(port, target):
    """A WebSocket to the core's web port, as gale-web opens it: loopback, with the screen's own Origin."""
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
              f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        byte = s.recv(1)
        assert byte, head
        head += byte
    assert head.split(b" ")[1] == b"101", head
    return s


def ws_text(obj):
    """One masked text frame of a client, under 126 bytes of payload."""
    data, mask = json.dumps(obj).encode(), os.urandom(4)
    assert len(data) < 126
    return bytes([0x81, 0x80 | len(data)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def ws_reply(s, rid):
    """The reply with this rid; pushes before it are left."""
    def take(n):
        got = b""
        while len(got) < n:
            chunk = s.recv(n - len(got))
            assert chunk, "the core closed the WebSocket"
            got += chunk
        return got
    while True:
        first, second = take(2)
        n = second & 0x7f
        if n > 125:
            n = int.from_bytes(take(2 if n == 126 else 8), "big")
        payload = take(n)
        if first & 0x0f == 1:
            obj = json.loads(payload)
            if str(obj.get("rid")) == str(rid):
                return obj


@unittest.skipUnless(os.environ.get("GALE_CHAIN_MODEM") and os.environ.get("GALE_CHAIN_WEB"),
                     "the chain of real programs needs GALE_CHAIN_MODEM (rt_stand.build_modem's bin directory), "
                     "GALE_CHAIN_WEB (the built gale-web) and appliance-core")
class RestartChain(NoKey):
    """Station A of the T1 stand (tests/rt_stand.py): the real message core, station controller and gale-key, each a
    unit of its own, with the simulated FT-897D and the fake PTT port that the counter reads. Each case runs after a
    stop of the three programs and again after a kill. The stand uses T1's fixed ports, under T1's lock."""

    PROGS = ("core", "rx", "key")
    WAIT_S = 6

    @classmethod
    def setUpClass(cls):
        import agent_walk
        import rt_stand
        cls.rt = rt_stand
        cls.enterClassContext(agent_walk.t1_ports_lock())
        cls.stand = rt_stand.Stand(core_binary(), os.environ["GALE_CHAIN_MODEM"], os.environ["GALE_CHAIN_WEB"],
                                   groundzero=True)  # its second service takes codress, which the practice needs
        cls.addClassCleanup(cls.stand.close)
        cls.stand.up()
        cls.a, cls.b = cls.stand.st
        # The practice net's other station has no address file, so in station A's table that service names none.
        table = pathlib.Path(cls.a.p("etc/services", f"{rt_stand.SECOND}.json"))
        t = json.loads(table.read_text())
        t["keying"]["identity_file"] = None
        table.write_text(json.dumps(t))

    def api(self, **req):
        return self.a.api(**req)

    def ok(self, **req):
        r = self.api(**req)
        self.assertTrue(r.get("ok"), r)
        return r

    def message(self):
        """A message that waits for the operator's y."""
        to = self.rt.address(self.b.s)
        return self.ok(cmd="compose_send", template="FREE_FORM", service=self.rt.SERVICE, routing=to, to=to,
                       text="HELLO")["id"]

    def count(self):
        """The key orders of station A since the last mark()."""
        with open(self.a.p("gk/ptt.fake")) as f:
            records = [json.loads(line) for line in f if line.strip()]
        keys = Keys()
        keys.ptt(records[self.at[0]:])
        keys.cat("yaesu-5byte", self.a.radio.frames[self.at[1]:])
        return keys

    def mark(self):
        self.at = (0, 0)
        with open(self.a.p("gk/ptt.fake")) as f:
            self.at = (sum(1 for line in f if line.strip()), len(self.a.radio.frames))

    def end(self, progs, how):
        """The programs end: `stop` as systemd stops them, `kill` as a loss of power."""
        names = [self.a.units.name(self.a.kind(p)) for p in progs]
        for name in names if how == "kill" else ():
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", name], check=True, timeout=60)
        subprocess.run(["systemctl", "--user", "stop", *names], capture_output=True, timeout=60)
        self.a.wait(lambda: not set(names) & set(self.a.units.active()), "the end of the programs")
        subprocess.run(["systemctl", "--user", "reset-failed", *names], capture_output=True, timeout=60)

    def up(self, progs):
        for prog in progs:
            self.a.start(prog)
        for prog in progs:
            self.a.ready(prog)
        sv = self.rt.SERVICE
        self.a.wait(lambda: sv in ((self.a.ctl({"cmd": "status"}).get("sis") or {}).get("sockets") or []),
                    "the service's socket")
        # The core connects to that socket by itself, later. Its services_list gives voice_clip_max_bytes only when
        # its operator's sender for the service is bound (docs/api.md); before that it refuses the operator's y.
        self.a.wait(lambda: any(row["service"] == sv and row["voice_clip_max_bytes"]
                                for row in self.ok(cmd="services_list")["services"]), "the core's sender bound")

    def after_each_restart(self):
        """After a stop and after a kill of the three programs: EMCON is on, and a message waits."""
        for self.how in ("stop", "kill"):
            for row in self.ok(cmd="queue", limit="100")["messages"]:  # one message at a time waits for its key
                if row["state"] in ("queued", "written"):
                    self.ok(cmd="cancel", id=row["id"])
            waits = self.message()
            self.end(self.PROGS, self.how)
            self.mark()
            self.up(self.PROGS)
            self.assertEqual({k: self.ok(cmd="status")[k] for k in ("emcon", "emcon_cause")},
                             {"emcon": True, "emcon_cause": "restart"})
            self.assertEqual([os.path.exists(self.a.p("gk/state", n)) for n in
                              (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME)], [True, True])
            yield waits

    def y(self, msg_id):
        """The operator's y. The core takes it only on the connection that asked."""
        line = self.rt.Line(self.a.s["api"])
        try:
            return Practice.y(types.SimpleNamespace(api=line), msg_id)
        finally:
            line.close()

    def nothing_keys(self, waits, why):
        """The operator's y to the message is refused, and nothing keys."""
        r = self.y(waits)
        self.assertFalse(r.get("ok"), why)
        self.assertRegex(r["error"], "EMCON|is queued,|raining", why)  # the reason is the hold, not the call
        time.sleep(self.WAIT_S)
        self.assertIs(self.ok(cmd="status")["emcon"], True, why)
        self.assertIs(self.key_status()["emcon"], True, why)
        self.zero(self.count())
        print(f"{why}, after a {self.how}: {len(self.count().seen)} key orders", flush=True)

    def key_status(self):
        return self.rt.ask_unix(self.a.key_sock, {"cmd": "status"})

    def question(self):
        q = self.ok(cmd="emcon", on="N")
        self.assertEqual((q["emcon"], q["released"]), (True, False))
        self.assertGreaterEqual(q["confirm"]["waiting"], 1)
        return q

    def test_a_old_steps_and_a_message_that_waits(self):
        for waits in self.after_each_restart():
            self.nothing_keys(waits, "a: old transmit steps and a message that waits")

    def test_b_a_question_without_a_yes(self):
        for waits in self.after_each_restart():
            q = self.question()
            self.assertIs(self.ok(cmd="emcon", on="N", prepare_id=q["prepare_id"], confirm="N")["emcon"], True)
            self.question()
            self.nothing_keys(waits, "b: a question without a yes")

    def test_c_a_stale_yes(self):
        before = None
        for waits in self.after_each_restart():
            q = self.question()
            self.message()  # one more message waits: the yes is not to these facts
            for old in filter(None, (before, q["prepare_id"])):
                r = self.ok(cmd="emcon", on="N", prepare_id=old, confirm="Y")
                self.assertEqual((r["emcon"], r["released"], r["changed"]), (True, False, True))
            before = r["prepare_id"]  # and the yes to a question of before the next restart
            self.nothing_keys(waits, "c: a stale yes")

    def test_d_control_the_yes_lets_the_message_go(self):
        for waits in self.after_each_restart():
            q = self.question()
            self.assertIs(self.ok(cmd="emcon", on="N", prepare_id=q["prepare_id"], confirm="Y")["emcon"], False)
            time.sleep(self.WAIT_S)
            self.zero(self.count())  # the release alone keys nothing: the message still needs its own y
            r = self.y(waits)
            self.assertTrue(r.get("ok"), r)
            self.a.wait(lambda: self.count().seen, "the key")
            self.a.wait(lambda: self.key_status().get("keyed") is False, "the end of the key", timeout=120)
            time.sleep(self.WAIT_S)
            self.assertEqual(len(self.count().seen), 1, self.count().seen)
            print(f"d: the yes, after a {self.how}: 1 key order", flush=True)

    def test_e_practice_with_its_emcon_released(self):
        for waits in self.after_each_restart():
            self.ok(cmd="training", on="Y")
            try:
                self.assertIs(self.ok(cmd="emcon", on="Y")["practice_emcon"], True)
                q = self.ok(cmd="emcon", on="N")
                r = self.ok(cmd="emcon", on="N", prepare_id=q["prepare_id"], confirm="Y")
                self.assertEqual((r["practice_emcon"], r["emcon"]), (False, True))
                self.nothing_keys(self.message(), "e: practice with its EMCON released")
            finally:
                self.ok(cmd="training", on="N")
            self.nothing_keys(waits, "e: the end of the practice")

    def test_g_the_setup_s_step_11_and_the_ale_check_after_a_restart(self):
        """--fresh's ALE ANSWER step (fresh_station.py confirm_steps) and T2's 'ale' check (agent_walk.py) against the
        real core, started again: in EMCON nothing is granted and nothing is released. After the release by the two
        API calls, the same step grants. Only the DUMMY LOAD step is a stand-in: gale-key's approver is root's."""
        import agent_walk as aw
        import ale_off
        import emcon_start
        import fresh_station as fs

        class Setup(fs.Sys):
            def api(self, port, req, timeout=20):
                r = super().api(port, req, timeout)
                if req["cmd"] == "steps":
                    r["steps"]["dummy_load"] = {"ok": True, "attested": "stand-in"}
                return r

            def step(self, port, step, wait=1.0, **fields):
                if step == fs.DUMMY_STEP:
                    return {"ok": True}, {"ok": True}
                return super().step(port, step, wait, **fields)

        said = []
        setup = fs.Station.__new__(fs.Station)
        setup.p, setup.sys, setup.say = {"port": self.a.s["api"]}, Setup(), said.append
        setup.m = {"keys": [{"key": fs.ALE_LINK_KEY}]}
        check = types.SimpleNamespace(station="a", api=lambda req: self.a.api(**req))
        grants = lambda: [g for g in (self.ok(cmd="status")["keying"].get("grants") or []) if g.get("mode") == "ale"]
        for _ in self.after_each_restart():
            said.clear()
            self.assertEqual(setup.confirm_steps(), 0)
            self.assertIn("ALE ANSWER not granted: EMCON is on", " ".join(said))
            self.assertEqual({k: self.ok(cmd="status")[k] for k in ("emcon", "emcon_cause")},
                             {"emcon": True, "emcon_cause": "restart"})
            result, evidence = aw.run_check(check, "ale", "")
            self.assertEqual(result, "pass", evidence)
            self.assertEqual(grants(), [])
            # The menu's end steps after a setup (test-menu.sh ale_off_all) also run in EMCON.
            self.assertEqual(ale_off.verify(lambda req: self.a.api(**req)), (0, "ALE answers OFF"))
            for mode in ("machine", "auto_qsl", "routing"):
                r = self.ok(cmd="standing_off", mode=mode)
                self.assertIs(r.get("on"), False, mode)
        emcon_start.release(lambda req: self.a.api(**req), print, "a")
        said.clear()
        self.assertEqual(setup.confirm_steps(), 0)
        self.assertIn("ALE ANSWER granted through the core's step", " ".join(said))
        self.a.wait(grants, "the ALE ANSWER grant")

    # ---- EMCON and a core that is away, while station A is keyed (docs/gale-tx.md "Rechecked while keyed") ----
    # "PTT off" here is what gk/ptt.fake records: gale-key ordered the line low. That a real radio is then silent is
    # shown by T6, not here.

    ON_FOR_S = 2.0  # PTT has been on this long when the order comes: in the middle of the frame
    ALLOW_S = 0.5  # the test computer (a run at nice 19): the start of systemctl, the scheduling of two processes
    # The rule, written here as numbers so that a later change of the program does not move the limit with it: EMCON is
    # read again every 1 s while keyed (docs/gale-tx.md "Rechecked while keyed"; tools/gale_key.py RECHECK_S), and a
    # core that does not answer within 0.5 s cuts the key (gale_key.py CORE_TIMEOUT_S). ALLOW_S above is the only
    # addition. cut() asserts that the program still has these two values.
    RULE_RECHECK_S, RULE_ANSWER_S = 1.0, 0.5
    CUT_WITHIN_S = RULE_RECHECK_S + RULE_ANSWER_S + ALLOW_S
    LONG_TEXT = " ".join(["TEST"] * 60)  # 299 characters; at 75 bit/s one frame of most of a minute
    # gale-key's reasons for a cut (tools/gale_key.py: recheck)
    EMCON_ON = "EMCON is on"
    NO_ANSWER = "the core does not answer: EMCON cannot be checked"

    def long_send(self):
        """A long message in the slowest data mode of the stand's service, and the operator's y: PTT goes on.
        Returns the message's id and the time of PTT on from the port's record."""
        to = self.rt.address(self.b.s)
        msg = self.ok(cmd="compose_send", template="FREE_FORM", service=self.rt.SERVICE, routing=to, to=to,
                      text=self.LONG_TEXT, payload_mode="75L", transport="non-arq")["id"]
        self.mark()
        r = self.y(msg)
        self.assertTrue(r.get("ok"), r)
        return msg, self.ptt_time(True, 90)

    def ptt_time(self, on, timeout):
        """The time the fake PTT port's own record gives for the first PTT on (or, after it, off) since mark()."""
        deadline, seen_on = time.monotonic() + timeout, False
        while True:
            with open(self.a.p("gk/ptt.fake")) as f:
                records = [json.loads(line) for line in f if line.endswith("\n") and line.strip()]
            seen_on = False
            for r in records[self.at[0]:]:
                high = bool(r["rts"] or r["dtr"])
                if on and high or not on and seen_on and not high:
                    return r["t"]
                seen_on = seen_on or high
            self.assertLess(time.monotonic(), deadline, f"PTT did not go {'on' if on else 'off'} in {timeout:g} s")
            time.sleep(0.02)

    def state_of(self, msg):
        return self.ok(cmd="get", id=msg)["messages"][0]["state"]

    def key_down(self):
        """gale-key's last key-down record: why the key ended."""
        with open(self.a.p("gk/state/keylog.jsonl")) as f:
            downs = [r for r in map(json.loads, f) if r["event"] == "key-down"]
        return {k: downs[-1].get(k) for k in ("reason", "keyed_s", "exit", "unkey")}

    def released_station(self):
        """The three programs, started again, no message that waits, and EMCON released by the two calls."""
        self.end(self.PROGS, "stop")
        self.up(self.PROGS)
        for row in self.ok(cmd="queue", limit="100")["messages"]:
            if row["state"] in ("queued", "written"):
                self.ok(cmd="cancel", id=row["id"])
        Practice.release(self)

    def sends_whole(self, case):
        """The long send with nothing done to it: keyed to its end, and shown as sent."""
        msg, on = self.long_send()
        off = self.ptt_time(False, 150)
        print(f"{case}: control, ptt on for: {(off - on) * 1000:.0f} ms", flush=True)
        self.assertGreater(off - on, self.ON_FOR_S + self.CUT_WITHIN_S + 10, self.key_down())
        self.a.wait(lambda: self.state_of(msg) == "sent", "the message shown as sent", timeout=60)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)

    def sends_again(self, case):
        """The counter-proof after a cut: the same send keys, and is still keyed ON_FOR_S later. Then EMCON by the
        line API ends it, and the message is shown as failed, so that the next case starts clean. That a send with
        nothing done to it is keyed to its end is case h."""
        msg, on = self.long_send()
        time.sleep(max(0.0, on + self.ON_FOR_S - time.time()))
        with open(self.a.p("gk/ptt.fake")) as f:
            last = json.loads([line for line in f if line.strip()][-1])
        self.assertTrue(last["rts"] or last["dtr"], last)
        self.assertIs(self.key_status().get("keyed"), True)
        print(f"{case}: control, the same send keys: ptt still on after {(time.time() - on) * 1000:.0f} ms", flush=True)
        self.ok(cmd="emcon", on="Y")
        self.ptt_time(False, 150)
        self.a.wait(lambda: self.state_of(msg) == "failed", "the message shown as failed", timeout=60)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)

    def cut(self, case, what, order, undo, before=lambda: None, emcon=False, release_live=False):
        """PTT is on; order() is given; PTT goes off in time, nothing keys again and the message is failed.
        undo() brings the core back; emcon: the core itself then reports EMCON on. Then the same send keys after the
        release: the counter-proof. release_live: first EMCON is released with the programs still running, and the
        message that was cut stays silent. Returns the reason that gale-key gave for the cut, without "cut: "."""
        self.assertEqual((gale_key.RECHECK_S, gale_key.CORE_TIMEOUT_S), (self.RULE_RECHECK_S, self.RULE_ANSWER_S))
        self.released_station()
        before()
        msg, on = self.long_send()
        time.sleep(max(0.0, on + self.ON_FOR_S - time.time()))
        self.assertIs(self.key_status().get("keyed"), True, "not keyed at the time of the order")
        try:
            t0 = time.time()
            order()
            off = self.ptt_time(False, 150)
            time.sleep(self.WAIT_S)
            down = self.key_down()
            reason = down["reason"].removeprefix("cut: ")
            print(f"{case}: {what} to ptt off: {(off - t0) * 1000:.0f} ms, reason: {reason}", flush=True)
            print(f"{case}: gale-key {down}", flush=True)
            self.assertGreater(off, t0, "PTT was off before the order")
            self.assertLessEqual(off - t0, self.CUT_WITHIN_S, down)
            self.assertEqual(len(self.count().seen), 1, self.count().seen)
        finally:
            undo()
        time.sleep(self.WAIT_S)
        if emcon:
            self.assertIs(self.ok(cmd="status")["emcon"], True)
        state = self.state_of(msg)
        print(f"{case}: the message after it: {state}", flush=True)
        self.assertEqual(state, "failed")
        self.assertEqual(len(self.count().seen), 1, self.count().seen)
        if release_live:
            Practice.release(self)
            time.sleep(self.WAIT_S)
            self.assertEqual(len(self.count().seen), 1, self.count().seen)
            self.assertEqual(self.state_of(msg), "failed")
        self.released_station()
        self.sends_again(case)
        return reason

    def emcon_cut(self, case, order, undo, before=lambda: None, release_live=False):
        """cut() by EMCON, and gale-key's reason must be EMCON. When the core did not answer its question in time (a
        slow disk, mARScom-network#34) the key is cut too, which proves nothing about EMCON: that attempt must pass all
        of cut(), and the case gets one second attempt."""
        for attempt in (case, case + ", second attempt"):
            reason = self.cut(attempt, "emcon", order, undo, before, emcon=True, release_live=release_live)
            if reason == self.EMCON_ON:
                return
            self.assertEqual(reason, self.NO_ANSWER)
            print(f"{attempt}: EMCON not proved by this cut", flush=True)
        self.fail("cut in time, but EMCON not proved: the core did not answer in time")

    def test_cut_1_control(self):
        self.released_station()
        self.sends_whole("h")

    def test_cut_2_f11(self):
        """EMCON on as the page's F11 sends it (mARScom-web src/screens/settings/acts.ts askEmcon: api.emcon(true);
        src/core/client.ts emconOn: on the normal socket, and at once also on /ws?emcon; expect_store by stamped())."""
        page = []
        request = {"cmd": "emcon", "on": "Y", "expect_store": "real"}

        def order():
            for rid, sock in enumerate(page[-2:], 1):
                sock.sendall(ws_text(dict(request, rid=rid)))

        def undo():
            for rid, sock in enumerate(page[-2:], 1):
                reply = ws_reply(sock, rid)
                sock.close()
                self.assertIs(reply.get("emcon"), True, reply)

        def before():
            for target in ("/ws", "/ws?emcon"):
                page.append(ws_open(self.a.s["web"], target))
                self.addCleanup(page[-1].close)
        self.emcon_cut("i (F11)", order, undo, before)

    def test_cut_3_line_api(self):
        """Also: EMCON released with the programs still running keys nothing of the message that was cut."""
        self.emcon_cut("j (line API)", lambda: self.ok(cmd="emcon", on="Y"), lambda: None, release_live=True)

    def core_signal(self, name):
        subprocess.run(["systemctl", "--user", "kill", f"--signal={name}", self.a.units.name(self.a.kind("core"))],
                       check=True, timeout=60)

    def test_cut_4_core_killed(self):
        def undo():
            self.end(("core",), "stop")
            self.up(("core",))
            self.assertIs(self.ok(cmd="status")["emcon"], True)
        reason = self.cut("k", "core killed", lambda: self.core_signal("SIGKILL"), undo)
        self.assertEqual(reason, self.NO_ANSWER)

    def test_cut_5_core_hangs(self):
        """The core's process is there and does not answer."""
        def order():
            self.addCleanup(self.core_signal, "SIGCONT")  # so that the stand can always close
            self.core_signal("SIGSTOP")
        reason = self.cut("l", "core stopped", order, lambda: self.core_signal("SIGCONT"))
        self.assertEqual(reason, self.NO_ANSWER)

    def test_h_control_a_long_send_is_keyed_to_its_end(self):
        self.released_station()
        self.sends_whole("h")

    def test_i_f11_while_keyed(self):
        """EMCON on as the page's F11 sends it (apps/gale-web src/screens/settings/acts.ts askEmcon: api.emcon(true),
        on its own WebSocket, src/core/client.ts URGENT_QUERY)."""
        page, replies = [], []

        def order():
            page[-1].sendall(ws_text({"cmd": "emcon", "on": "Y", "expect_store": "real", "rid": 1}))

        def undo():
            replies.append(ws_reply(page[-1], 1))
            page[-1].close()
            self.assertIs(replies[-1].get("emcon"), True, replies[-1])
        def before():
            page.append(ws_open(self.a.s["web"], "/ws?emcon"))
            self.addCleanup(page[-1].close)
        self.cut_by_emcon("i (F11)", order, undo, before)

    def test_j_emcon_by_the_line_api_while_keyed(self):
        self.cut_by_emcon("j (line API)", lambda: self.ok(cmd="emcon", on="Y"), lambda: None)

    def core_signal(self, name):
        subprocess.run(["systemctl", "--user", "kill", f"--signal={name}", self.a.units.name(self.a.kind("core"))],
                       check=True, timeout=60)

    def test_k_the_core_killed_while_keyed(self):
        def undo():
            self.end(("core",), "stop")
            self.up(("core",))
            self.assertIs(self.ok(cmd="status")["emcon"], True)
        reason = self.cut("k", "core killed", lambda: self.core_signal("SIGKILL"), undo)
        self.assertEqual(reason, self.NO_ANSWER)

    def test_l_the_core_stopped_while_keyed(self):
        """The core's process is there and does not answer."""
        def order():
            self.addCleanup(self.core_signal, "SIGCONT")  # so that the stand can always close
            self.core_signal("SIGSTOP")
        reason = self.cut("l", "core stopped", order, lambda: self.core_signal("SIGCONT"))
        self.assertEqual(reason, self.NO_ANSWER)

    def test_f_the_guided_setup_starts_the_keying_services(self):
        """The real core, controller and gale-key. systemctl and the approver, which is root's, are stand-ins."""
        folder = os.path.join(self.a.d, "values")
        on = {gs.CONTROLLER: "rx", gs.KEYER: "key"}
        approver = [False]
        enabled = set()

        def systemctl(verb, *names, root=False):
            name = names[-1]
            if verb == "show":
                unit = self.a.units.name(self.a.kind(on[name])) if name in on else None
                active = unit in self.a.units.active() if unit else name.startswith("gale-key-approver") and approver[0]
                there = name in on or name.startswith("gale-key-approver")
                pid = subprocess.run(["systemctl", "--user", "show", "--value", "--property=MainPID", unit], text=True,
                                     capture_output=True, timeout=60).stdout.strip() if active and unit else "0"
                return 0, (f"LoadState={'loaded' if there else 'not-found'}\n"
                           f"ActiveState={'active' if active else 'inactive'}\n"
                           f"UnitFileState={'enabled' if name in enabled else 'disabled'}\nMainPID={pid}\n")
            if verb not in ("start", "stop"):  # enable: the stand has no unit files
                enabled.update(names) if verb == "enable" else enabled.difference_update(names)
                return 0, ""
            if gs.KEYER in names:
                self.a.start("key") if verb == "start" else self.end(("key",), "stop")
            approver[0] = verb == "start"
            return 0, ""

        # The stand's core and folder: the setup's defaults are the core and the records of this computer.
        code, text = guided(folder, [*GuidedSetup.START, str(len(ri_models()) + 1), "", "", "3"],
                            systemctl=systemctl, installed=lambda: "{}", core=lambda req: self.api(**req),
                            state=self.a.d)
        self.assertEqual(code, 0, text)
        for waits in self.after_each_restart():
            self.end(("key",), "stop")
            approver[0] = False
            text = guided(folder, ["", "10", "1", "Y"], systemctl=systemctl, installed=lambda: "{}",
                          ask=lambda path: self.key_status(), core=lambda req: self.api(**req), state=self.a.d)[1]
            self.assertIn("RADIO SILENCE (EMCON) IS ON.", text)
            self.assertIn("Messages that wait: ", text)
            self.nothing_keys(waits, "f: the guided setup starts the keying services")


if __name__ == "__main__":
    unittest.main()
