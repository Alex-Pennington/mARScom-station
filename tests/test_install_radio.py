#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/station_radio.py, the radio side and tuner step of scripts/install.sh.

  STATION_TREE=DIR python3 -I tests/test_install_radio.py

STATION_TREE holds the controller's files (tools/, plans/), as scripts/install.sh assembles them. No radio, no
sudo, no systemd and no real port is reached: a fake root, a fake CAT port and a table for udevadm. Ports,
serials and values are made up."""
import contextlib
import fcntl
import glob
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
TREE = os.environ.get("STATION_TREE") or REPO
sys.path[:0] = [os.path.join(REPO, "scripts"), os.path.join(TREE, "tools")]

import radio_drivers  # noqa: E402
import station_radio as sr  # noqa: E402
import station_values as sv  # noqa: E402

SCRATCH = os.path.join(REPO, ".t", "tmp")
CAT = "usb-Invented_CP2105_TEST0000-if00-port0"
PTT = "usb-Invented_CP2105_TEST0000-if01-port0"
TUNER = "usb-Invented_Adapter_FAKE1234-if00-port0"
BY_ID = "/dev/serial/by-id/"


def props(path):
    n = os.path.basename(path)
    if n == TUNER:
        return {"ID_VENDOR_ID": "aaaa", "ID_MODEL_ID": "bbbb", "ID_SERIAL_SHORT": "FAKE1234", "ID_USB_INTERFACE_NUM": "00"}
    return {"ID_VENDOR_ID": "10c4", "ID_MODEL_ID": "ea70", "ID_SERIAL_SHORT": "TEST0000",
            "ID_USB_INTERFACE_NUM": "00" if n == CAT else "01"}


class Port:
    """A CAT port that answers Read Frequency & Mode with a made-up dial in DIG."""

    def __init__(self):
        self.buf, self.timeout = b"", None

    def write(self, b):
        if bytes(b)[-1:] == b"\x03":
            self.buf = bytes.fromhex("00700000") + b"\x0a"
        return len(b)

    def read(self, n):
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def reset_input_buffer(self):
        self.buf = b""

    flush = close = lambda self: None


class Silent(Port):
    def write(self, b):
        return len(b)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        top = tempfile.mkdtemp(prefix="ir.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, top, True)
        self.root, self.values, self.state = (os.path.join(top, n) for n in ("root", "values", "state"))
        for d in (self.root + BY_ID, self.values, self.state, self.root + "/home/member"):
            os.makedirs(d)
        with open(os.path.join(REPO, "examples", "plans", "radios.json"), encoding="utf-8") as f:
            self.table = json.load(f)
        self.table["radios"][1]["sdrInput"] = "C"
        self.put("radios.json", json.dumps(self.table))
        self.put("gale-key.conf", "ptt-port = /dev/scu17-ptt\nptt-line = rts\naudio-card = CODEC\n"
                 "station-dir = /home/old/greybeard-ale\noutbox = /run/greybeard/tx\n")
        self.put("ram/run-greybeard-tx.mount", "[Mount]\nWhat=tmpfs\nType=tmpfs\nWhere=/run/greybeard/tx\n"
                 "Options=size=256M,mode=0700,uid=4321,gid=4321,nosuid,nodev,noexec\n"
                 "[Install]\nWantedBy=multi-user.target\n")
        self.put("health/idle-cpu.json", "{}\n")
        self.plug_radio()

    def put(self, rel, text):
        path = os.path.join(self.values, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def port(self, name):
        with open(self.root + BY_ID + name, "w"):
            pass

    def plug_radio(self):
        self.port(CAT)
        self.port(PTT)
        card = self.root + "/proc/asound/card1"
        for sub in ("pcm0c", "pcm0p"):
            os.makedirs(os.path.join(card, sub))
        for name, text in (("id", "CODEC\n"), ("usbid", "0000:0000\n")):
            with open(os.path.join(card, name), "w") as f:
                f.write(text)
        os.symlink(card, self.root + "/proc/asound/CODEC")

    def run_step(self, step, port=Port):
        hooks = {"missing_packages": lambda: [], "udev_props": props,
                 "opener": lambda spec, path: radio_drivers.open_driver(spec, port=port())}
        files = sv.read_values(self.values)
        sv.check(files)
        host = sr.Host(self.state, TREE, self.root, "/home/member", "member", hooks)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sr.radio(files, self.values, host) if step == "radio" else sr.tuner(files, host)
        return code, out.getvalue()

    def at(self, path):
        return read(self.root + path)

    def installed(self):
        return sorted(os.path.join(d, f) for top in ("etc", "usr", "var", "home")
                      for d, _, fs in os.walk(os.path.join(self.root, top)) for f in fs)


class Radio(Base):
    def check_installed(self, out):
        self.assertNotIn("TEST0000", out)
        self.assertEqual(self.at("/etc/greybeard-ale/radios.json"), read(os.path.join(self.values, "radios.json")))
        table = json.loads(self.at("/etc/greybeard-ale/radios.json"))
        self.assertEqual(table["radios"][1]["sdrInput"], "C")
        rules = self.at("/etc/udev/rules.d/99-greybeard-radio-ports.rules")
        self.assertIn("gale-ptt", rules)
        self.assertNotIn("SYSTEMD_WANTS", rules)
        conf = self.at("/etc/greybeard-ale/gale-key.conf")
        for line in ("ptt-line = rts", f"ptt-port = {BY_ID}{PTT}", "outbox = /run/greybeard/tx", "keyed-dir = /run/greybeard/tx/keyed",
                     "station-dir = /home/member/greybeard-ale"):
            self.assertIn(line + "\n", conf)
        self.assertIn("uid=1000,gid=1000", self.at("/etc/systemd/system/run-greybeard-tx.mount"))
        for unit in ("gale-rx", "gale-key"):
            self.assertIn("RequiresMountsFor", self.at(f"/etc/systemd/system/{unit}.service.d/greybeard-tx.conf"))
        self.assertEqual(os.listdir(self.root + "/var/lib/gale-key"), [])  # no step marker
        self.assertEqual(self.at("/home/member/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"),
                         "scu17-serial = TEST0000\n")

    def test_radio_on(self):
        code, out = self.run_step("radio")
        self.assertEqual(code, sr.RESTART, out)
        self.assertNotIn("DOES NOT ANSWER", out)
        self.check_installed(out)
        lib = self.root + "/home/member/.local/lib/greybeard-ale/rx-sched"
        need = "gale_rx.sis and gale_rx.ale_ctl and gale_rx.arq_ctl and gale_rx.radio_head"
        subprocess.run([sys.executable, "-IBc",
                        f"import sys; sys.path.insert(0, sys.argv[1]); import gale_rx; assert {need}", lib], check=True)
        self.assertTrue(os.access(os.path.join(lib, "draws_ssh_held"), os.X_OK))

    def test_new_program_files(self):
        self.run_step("radio")
        lib = "/home/member/.local/lib/greybeard-ale/rx-sched"
        conf = "/etc/greybeard-ale/gale-key.conf"
        before = self.at(conf)
        for path in (f"{lib}/gale_rx.py", "/usr/local/lib/greybeard-ale/gale_key.py"):
            with open(self.root + path, "w") as f:
                f.write("# an earlier version\n")

        def update():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = sr.code(sr.Host(self.state, TREE, self.root, "/home/member", "member"))
            return result, out.getvalue()
        code, out = update()
        self.assertEqual(code, sr.RESTART, out)
        self.assertIn("NOT restarted", out)
        for path, name in ((f"{lib}/gale_rx.py", "gale_rx.py"), ("/usr/local/lib/greybeard-ale/gale_key.py", "gale_key.py")):
            self.assertEqual(self.at(path), read(os.path.join(TREE, "tools", name)))
        self.assertEqual(self.at(conf), before)
        code, out = update()
        self.assertEqual(code, sr.DONE, out)
        self.assertNotIn("NOT restarted", out)

    UNIT = "/etc/systemd/system/gale-rx.service"

    def update_unit(self, text):
        """Install the radio, put text(the installed gale-rx unit) there, run the update's code step."""
        self.run_step("radio")
        now = self.at(self.UNIT)
        with open(self.root + self.UNIT, "w") as f:
            f.write(text(now))
        plans = []
        host = sr.Host(self.state, TREE, self.root, "/home/member", "member")
        apply = host.apply
        host.apply = lambda plan: (plans.append(plan), apply(plan))[1]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = sr.code(host)
        changed = [op.get("dest") or " ".join(op["argv"]) for p in plans for op in p.ops
                   if op["kind"] == "cmd" or "gale-rx.service" in op["dest"]]
        return now, result, out.getvalue(), changed

    @staticmethod
    def old_unit(text):
        """The unit as the renderer wrote it before the wait for the sound card."""
        return "".join(ln for ln in text.splitlines(True) if not ln.startswith(
            ("# At boot the radio's", "# restarted).", "ExecStartPre=")))

    def test_an_old_unit_gets_the_present_one(self):
        now, result, out, ops = self.update_unit(self.old_unit)
        self.assertIn("ExecStartPre=", now)
        self.assertEqual((result, self.at(self.UNIT)), (sr.RESTART, now), out)
        self.assertEqual(ops, [self.UNIT, "systemctl daemon-reload"])  # nothing is enabled, started or restarted
        kept = glob.glob(self.root + "/var/**/gale-rx.service", recursive=True)
        self.assertEqual([read(p) for p in kept], [self.old_unit(now)])

    def test_the_same_unit_is_not_written_again(self):
        now, result, out, ops = self.update_unit(lambda text: text)
        self.assertEqual((result, self.at(self.UNIT), ops), (sr.DONE, now, []), out)

    def test_a_unit_a_person_changed_is_kept_and_named(self):
        def by_hand(text):
            return self.old_unit(text).replace("Nice=0\n", "Nice=-5\n")
        now, result, out, ops = self.update_unit(by_hand)
        self.assertEqual((result, self.at(self.UNIT), ops), (sr.DONE, by_hand(now), []), out)
        self.assertIn(f"{self.UNIT} is not as this installation wrote it. It is kept", out)

    def test_radio_off(self):
        code, out = self.run_step("radio", Silent)
        self.assertEqual(code, sr.RESTART, out)
        self.assertIn("THE RADIO DOES NOT ANSWER", out)
        self.check_installed(out)

    def test_two_adapters_are_installed_only_when_the_radio_answers(self):
        """The fallback of this step for a silent radio does not save a pair of adapters that nothing examined."""
        names = ("usb-Invented_A_AAAA1111-if00-port0", "usb-Invented_B_BBBB2222-if00-port0")
        for name in names:
            self.port(name)
        row = next(r for r in self.table["radios"] if r.get("transmit"))
        row.update(cat_port=BY_ID + names[0], ptt_port=BY_ID + names[1])
        self.put("radios.json", json.dumps(self.table))

        def two(path, one_device=props):
            n = os.path.basename(path)
            return {"ID_VENDOR_ID": "aaaa", "ID_MODEL_ID": "bbbb", "ID_SERIAL_SHORT": n.split("_")[2][:8],
                    "ID_USB_INTERFACE_NUM": "00"} if n in names else one_device(path)
        with mock.patch.object(sys.modules[__name__], "props", two):
            code, out = self.run_step("radio", Silent)
            self.assertEqual((code, self.installed()), (sr.REFUSED, []), out)
            self.assertIn("which adapter is which", out)
            code, out = self.run_step("radio")
        self.assertEqual(code, sr.RESTART, out)

    def test_usb_not_there(self):
        os.remove(self.root + BY_ID + CAT)
        os.remove(self.root + BY_ID + PTT)
        code, out = self.run_step("radio")
        self.assertEqual(code, sr.ABSENT, out)
        self.assertEqual([p for p in self.installed() if "idle-cpu" not in p], [])

    def test_bad_mount_is_refused_before_any_change(self):
        self.put("ram/run-greybeard-tx.mount", "[Mount]\nWhat=tmpfs\n")
        with self.assertRaises(sv.Refused):
            self.run_step("radio")
        self.assertFalse(os.path.exists(self.root + "/etc"))


class Health(Base):
    LIMITS = "/home/member/.config/greybeard-ale/idle-cpu.json"

    def health(self):
        files = sv.read_values(self.values)
        host = sr.Host(self.state, TREE, self.root, "/home/member", "member")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sr.health(files, host)
        return code, out.getvalue()

    def test_limits_alone_and_the_operators_file_is_kept(self):
        code, out = self.health()
        self.assertEqual(code, sr.DONE, out)
        self.assertEqual(self.at(self.LIMITS), "{}\n")
        self.assertFalse(os.path.exists(self.root + "/etc"))  # no radio setup
        with open(self.root + self.LIMITS, "w") as f:
            f.write('{"mine": 1}\n')
        self.put("health/idle-cpu.json", '{"newer": 2}\n')
        code, out = self.health()
        self.assertEqual(code, sr.DONE, out)
        self.assertEqual(self.at(self.LIMITS), '{"mine": 1}\n')
        self.assertIn("kept as you changed it 1", out)


class CoreUnit(Base):
    CONF = "/home/member/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"

    def conf(self, text=None):
        path = self.root + self.CONF
        if text is not None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        return read(path)

    def run_core_unit(self):
        host = sr.Host(self.state, TREE, self.root, "/home/member", "member")
        with contextlib.redirect_stdout(io.StringIO()):
            return sr.core_unit(host, wait_s=0.2)

    def test_added_once(self):
        self.conf("# mine\nscu17-serial = TEST0000")
        self.assertEqual(self.run_core_unit(), sr.RESTART)
        self.assertEqual(self.conf(), "# mine\nscu17-serial = TEST0000\ncore-unit = appliance-core.service\n")
        self.assertEqual(self.run_core_unit(), sr.DONE)

    def test_another_value_is_kept(self):
        for text in ("core-unit = other.service\n", "core-cgroup = /user.slice/x\n"):
            self.conf(text)
            self.assertEqual(self.run_core_unit(), sr.DONE)
            self.assertEqual(self.conf(), text)

    def test_nothing_is_written_under_another_lock(self):
        self.conf("decode = no\n")
        fd = os.open(os.path.dirname(self.root + self.CONF), os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(self.run_core_unit(), sr.FAILED)
        self.assertEqual(self.conf(), "decode = no\n")


class TimeServer(unittest.TestCase):
    def check(self, line):
        sv.check({"chrony/timesync.conf": line + "\n"})

    def test_server_lines(self):
        for tail in ("", " iburst prefer", " iburst prefer minpoll 2 maxpoll 4", " maxpoll 24 minpoll -7"):
            self.check("server 192.0.2.10" + tail)

    def test_refused(self):
        for line in ("server 192.0.2.10 minpoll -8", "server 192.0.2.10 maxpoll 25", "server 192.0.2.10 minpoll",
                     "server 192.0.2.10 minpoll 2.5", "server 192.0.2.10 key 1", "allow all"):
            with self.assertRaises(sv.Refused, msg=line):
                self.check(line)


# A stand-in for ssh to the Pi: FAKE_PI names how the Pi behaves. It writes down the options it was given.
FAKE_SSH = """#!/bin/bash
printf '%s\\n' "$@" >"$FAKE_ARGS"
case $FAKE_PI in
    off) echo 'ssh: connect to host pi.invalid: No route to host' >&2; exit 255 ;;
    nokey) echo 'member@pi.invalid: Permission denied (publickey).' >&2; exit 255 ;;
    wrongkey) echo 'Host key verification failed.' >&2; exit 255 ;;
    penalty) printf '%s\\n' 'kex_exchange_identification: read: Connection reset by peer' \
        'Connection reset by 192.0.2.7 port 22' >&2; exit 255 ;;
    banner) printf '%s\\n' 'kex_exchange_identification: banner line 0: Not allowed at this time' >&2; exit 255 ;;
    absent) echo 'GATE absent' ;;
    present) printf 'GATE present 0 644\\nmarker = invented\\n' ;;
    link) echo 'GATE link' ;;
    broken) exit 1 ;;
esac
"""
HOST_KEY = "pi.invalid ssh-ed25519 AAAAinvented"


class Head(Base):
    """A transmitter on a Raspberry Pi: this computer's side, on a fake root, with invented values."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(REPO, "examples", "plans", "radios-bravo.json"), encoding="utf-8") as f:
            self.put("radios.json", f.read())
        os.remove(os.path.join(self.values, "ram", "run-greybeard-tx.mount"))
        self.put("draws/upstream.env", 'DRAWS_PI_HOST="member@pi.invalid"\nDRAWS_PI_SSH_OPTS="-p 2222"\n'
                 "PI_TX_SPOOL=/var/spool/invented\nPI_TXWAV=/usr/local/bin/draws-txwav\n")
        self.put("draws/pi_known_hosts", HOST_KEY + "\n")
        top = os.path.dirname(self.values)
        self.src = os.path.join(top, "src")
        for rel in sr.HEAD_SOURCES:
            path = os.path.join(self.src, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("RTP_DEST=239.0.0.1\nRTP_PORT=5004\nRTP_IFACE=\n" if rel == "config/rtp.env" else f"# {rel}\n")
        for name, kind in (("wired0", "1"), ("wifi0", "1"), ("virtual0", "1")):
            d = self.root + "/sys/class/net/" + name
            os.makedirs(d)
            with open(d + "/type", "w") as f:
                f.write(kind + "\n")
            if name != "virtual0":
                os.mkdir(d + "/device")
            if name == "wifi0":
                os.mkdir(d + "/wireless")
        self.ssh, self.args = os.path.join(top, "ssh"), os.path.join(top, "args")
        with open(self.ssh, "w") as f:
            f.write(FAKE_SSH)
        os.chmod(self.ssh, 0o755)
        self.upstream = self.root + "/home/member/" + sr.UPSTREAM

    def install(self):
        files = sv.read_values(self.values)
        sv.check(files)
        host = sr.Host(self.state, TREE, self.root, "/home/member", "member")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sr.radio_head_side(files, host, self.src)
        return code, out.getvalue()

    def env(self, pi):
        return dict(os.environ, DRAWS_SSH=self.ssh, FAKE_PI=pi, FAKE_ARGS=self.args)

    def test_installed_with_no_value_shown(self):
        code, out = self.install()
        self.assertEqual(code, sr.RESTART, out)
        for value in ("pi.invalid", "invented", "wired0"):
            self.assertNotIn(value, out)
        for name in sr.HEAD_HELPERS:
            self.assertTrue(os.access(self.root + "/home/member/.local/bin/" + name, os.X_OK))
        self.assertIn("RTP_IFACE=wired0\n", self.at(sr.RTP_ENV))
        self.assertEqual(self.at("/etc/greybeard-ale/radios.json"), read(os.path.join(self.values, "radios.json")))
        conf = self.at("/home/member/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf")
        for line in ("draws-ssh-hold = yes", "unit-spool = /run/greybeard/tx/unit-tx", "audio-card = Draws857"):
            self.assertIn(line + "\n", conf)
        self.assertIn("mode=0700", self.at("/etc/systemd/system/run-greybeard-tx.mount"))
        unit = self.at("/etc/systemd/system/gale-rx.service")
        self.assertIn("RequiresMountsFor=/run/greybeard/tx", unit)
        self.assertNotIn("gale-key", unit)
        self.assertFalse(any("gale-key" in p or "gale_key" in p for p in self.installed()))
        self.assertEqual(self.at("/home/member/" + sr.KNOWN_HOSTS), HOST_KEY + "\n")
        self.assertEqual(os.stat(self.root + "/home/member/" + sr.SSH_KEY).st_mode & 0o077, 0)
        self.assertNotIn("PRIVATE KEY", out)

    def test_again_keeps_what_the_operator_changed(self):
        self.install()
        key = read(self.root + "/home/member/" + sr.SSH_KEY + ".pub")
        with open(self.upstream, "a") as f:
            f.write("# mine\n")
        _code, out = self.install()
        self.assertIn("kept as you changed it 1", out)
        self.assertIn("station SSH key: already there", out)
        self.assertTrue(read(self.upstream).endswith("# mine\n"))
        self.assertEqual(read(self.root + "/home/member/" + sr.SSH_KEY + ".pub"), key)

    def test_no_host_key_is_refused_before_any_change(self):
        os.remove(os.path.join(self.values, "draws", "pi_known_hosts"))
        with self.assertRaises(sv.Refused):
            self.install()
        self.assertEqual(self.installed(), [])

    def test_the_lock(self):
        self.install()

        def lock(pi, grants=(), active=("gale-rx",)):
            return sv.locked_head(self.upstream, self.env(pi), lambda u: u in active,
                                  lambda _path: {"ok": True, "grants": list(grants)}, self.proc)
        self.proc = os.path.join(os.path.dirname(self.values), "proc")
        os.makedirs(self.proc + "/10")
        with open(self.proc + "/10/cmdline", "wb") as f:
            f.write(b"/bin/sleep\x009\x00")
        why, note = lock("absent")
        self.assertIsNone(why)
        self.assertIn("absent", note)
        with open(self.args) as f:
            args = f.read()
        # ssh takes the first value: the pinned options stand before the operator's own.
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertLess(args.index("UserKnownHostsFile=/home/member/" + sr.KNOWN_HOSTS), args.index("2222"))
        why, note = lock("off")
        self.assertIsNone(why)
        self.assertIn("NOT CHECKED", note)
        for pi in ("present", "link", "broken"):
            self.assertIsNotNone(lock(pi)[0], pi)
        self.assertIsNotNone(lock("absent", grants=[{"mode": "ale"}])[0])
        self.assertIsNotNone(lock("absent", active=("gale-key",))[0])
        with open(self.proc + "/10/cmdline", "wb") as f:
            f.write(b"/bin/bash\x00/home/member/.local/bin/draws-send\x00burst.wav\x00")
        self.assertIsNotNone(lock("off")[0])

    def test_what_is_said_of_the_pi(self):
        self.install()
        host = sr.Host(self.state, TREE, self.root, "/home/member", "member")
        for pi, words, key_line in (("absent", "takes this station's key", False), ("off", "does not answer", True),
                                    ("nokey", "does not take", True), ("wrongkey", "host key is not", False),
                                    ("penalty", "refuses the connection for the moment", True),
                                    ("banner", "refuses the connection for the moment", True)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                sr.pi(host, self.env(pi))
            text = out.getvalue()
            self.assertIn(words, text, pi)
            self.assertEqual("ssh-ed25519 " in text and sr.KEY_COMMENT in text, key_line, pi)
            self.assertNotIn("pi.invalid", text)
            self.assertNotIn("192.0.2.7", text)
            if pi in ("penalty", "banner"):
                self.assertNotIn("does not answer", text)
                self.assertIn("lock was not checked", text)


class Tuner(Base):
    def setUp(self):
        super().setUp()
        self.put("ldg-tuner.conf", f"port = {BY_ID}{TUNER}\nusb-vendor = aaaa\nusb-product = bbbb\n"
                 "usb-serial = FAKE1234\nlog = /home/old/tuner.jsonl\n")
        self.conf = "/home/member/.config/greybeard-ale/ldg-tuner.conf"

    def test_absent_then_again_then_operator_change(self):
        code, out = self.run_step("tuner")
        self.assertEqual(code, sr.RESTART, out)
        self.assertIn("not there", out)
        self.assertNotIn("FAKE1234", out)
        conf = self.at(self.conf)
        self.assertIn(f"cat-port = {BY_ID}{CAT}\n", conf)
        self.assertNotIn("/home/old", conf)
        self.assertIn('ENV{ID_SERIAL_SHORT}=="FAKE1234"', self.at(sr.TUNER_RULES))
        self.assertIn("ldg_tuner.py", self.at("/home/member/.config/systemd/user/ldg-tuner.service"))
        self.assertIn("ExecStopPost=-/bin/rm -f %t/ldg-tuner/control.sock\n",
                      self.at("/home/member/.config/systemd/user/ldg-tuner.service"))
        self.assertEqual(self.run_step("tuner")[0], sr.DONE)
        with open(self.root + self.conf, "a") as f:
            f.write("poll-s = 9\n")
        code, out = self.run_step("tuner")
        self.assertEqual(code, sr.DONE, out)
        self.assertIn("kept as you changed it 1", out)
        self.assertIn("poll-s = 9", self.at(self.conf))

    def test_radio_port_is_refused(self):
        self.put("ldg-tuner.conf", f"port = {BY_ID}{PTT}\nusb-vendor = aaaa\nusb-product = bbbb\n"
                 "usb-serial = TEST0000\n")
        with self.assertRaises(sv.Refused):
            self.run_step("tuner")


if __name__ == "__main__":
    unittest.main()
