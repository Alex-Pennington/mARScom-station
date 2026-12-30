#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/radio_install.py, the radio-side installer (greybeard-ale-public#93).

  python3 -I -m unittest discover -s tests -p test_radio_install.py

No radio, no sudo, no systemd and no real port is reached. Each test builds a fake root under this checkout's
.t/tmp (by-id links, /proc/asound, /sys/bus/usb) and runs the installer against it with --root. The radio's CAT
side is a fake serial port under the real family driver (Yaesu 5-byte) or a stand-in driver, and udevadm's answer
is a table. Serials, ports and frequencies are made-up test values.
"""
import ast
import contextlib
import io
import json
import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import radio_drivers  # noqa: E402
import radio_install as ri  # noqa: E402

SCRATCH = os.path.join(REPO, ".t", "tmp")
CAT = "usb-Test_Dual_UART_TEST0000-if00-port0"
PTT = "usb-Test_Dual_UART_TEST0000-if01-port0"
PROPS = {CAT: {"ID_VENDOR_ID": "aaaa", "ID_MODEL_ID": "bbbb", "ID_SERIAL_SHORT": "TEST0000", "ID_USB_INTERFACE_NUM": "00"},
         PTT: {"ID_VENDOR_ID": "aaaa", "ID_MODEL_ID": "bbbb", "ID_SERIAL_SHORT": "TEST0000", "ID_USB_INTERFACE_NUM": "01"}}


def adapter(maker, serial, socket, vendor="aaaa", model="0001", number="00"):
    """(by-id name, udev properties) of a USB serial adapter. serial "": the adapter has none."""
    name = f"usb-{maker}{'_' + serial if serial else ''}-if{number}-port0"
    props = {"ID_VENDOR_ID": vendor, "ID_MODEL_ID": model, "ID_MODEL": maker, "ID_USB_INTERFACE_NUM": number,
             "ID_PATH": f"pci-0000:00:14.0-usb-0:{socket}:1.{int(number)}"}
    return name, dict(props, **({"ID_SERIAL_SHORT": serial} if serial else {}))


def put(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def read(path):
    with open(path, "rb") as f:
        return f.read()


class FakePort:
    """A serial port that answers Read Frequency & Mode (03) with a made-up dial in DIG, and nothing else."""

    def __init__(self):
        self.buf, self.timeout, self.sent = b"", None, []

    def write(self, b):
        self.sent.append(bytes(b))
        if bytes(b)[-1:] == b"\x03":
            self.buf = bytes.fromhex("0070000000")[:4] + b"\x0a"
        return len(b)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.buf = b""

    def read(self, n):
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def close(self):
        pass


class FakeDrv:
    def __init__(self, mode="DIG", exc=None):
        self.mode, self.exc = mode, exc

    def read(self):
        if self.exc:
            raise self.exc
        return 7_000_000, self.mode

    def close(self):
        pass


def yaesu_opener(spec, path):
    return radio_drivers.open_driver(spec, port=FakePort())


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix="ri-root.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.byid = os.path.join(self.root, "dev/serial/by-id")
        os.makedirs(self.byid)
        for n in (CAT, PTT):
            put(os.path.join(self.byid, n))
        card = os.path.join(self.root, "proc/asound/card1")
        for sub in ("pcm0c", "pcm0p"):
            os.makedirs(os.path.join(card, sub))
        put(os.path.join(card, "id"), "CODEC\n")
        put(os.path.join(card, "usbid"), "0000:0000\n")
        os.symlink(card, os.path.join(self.root, "proc/asound/CODEC"))
        self.home = os.path.join(self.root, "home/member")
        os.makedirs(self.home)

    def add_sdr(self, api=True, device=True):
        if device:
            d = os.path.join(self.root, "sys/bus/usb/devices/1-2")
            os.makedirs(d, exist_ok=True)
            put(os.path.join(d, "idVendor"), "1df7\n")
        if api:
            d = os.path.join(self.root, "usr/local/lib")
            os.makedirs(d, exist_ok=True)
            put(os.path.join(d, "libsdrplay_api.so.3.15"))

    def hooks(self, **kw):
        h = {"missing_packages": lambda: [], "udev_props": lambda p: dict(PROPS[os.path.basename(p)]),
             "opener": yaesu_opener}
        h.update(kw)
        return h

    def go(self, *argv, hooks=None, root=True):
        args = list(argv)
        if root:
            args += ["--root", self.root, "--home", "/home/member", "--user", "member", "--terminal", "term1"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = ri.main(args, hooks if hooks is not None else self.hooks())
            except SystemExit as e:  # argparse
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def goj(self, *argv, **kw):
        code, out, err = self.go(*argv, "--json", **kw)
        return code, json.loads(out), err

    def path(self, p):
        return self.root + p

    def table(self):
        return json.loads(read(self.path("/etc/greybeard-ale/radios.json")))

    def tree(self):
        out = []
        for top in ("etc", "usr", "var"):
            for d, _, files in os.walk(self.path("/" + top)):
                out += [os.path.join(d, f) for f in files]
        return sorted(out)


class ListAndRefusals(Base):
    def test_list_prints_the_models(self):
        code, out, _ = self.go("--list", root=False)
        self.assertEqual(code, 0)
        for m in ("ft897d", "ic7300", "ts590sg"):
            self.assertIn(m, out)
        code, res, _ = self.goj("--list", root=False)
        rows = {r["radio"]: r for r in res["radios"]}
        self.assertTrue(rows["ft897d"]["transmit"])       # a walked family
        self.assertFalse(rows["ic7300"]["transmit"])      # an unwalked family: receive only
        self.assertEqual(rows["ic7300"]["family"], "icom-civ")

    def test_pal_profiles_follow_family_eligibility(self):
        code, res, _ = self.goj("--list", root=False)
        self.assertEqual(code, 0)
        rows = {r["radio"]: r for r in res["radios"]}
        self.assertNotIn("ic9700", rows)  # outside HF
        for family, names in (
            ("yaesu-5byte", ("ft857", "ft897")),
            ("yaesu-ascii", ("ft991",)),
            ("icom-civ", ("ic735", "ic706mkiig", "ic7200", "ic7851")),
            ("kenwood-ascii", ("ts480", "ts590", "k2", "k3", "k3s", "kx2", "kx3")),
            ("kenwood-om", ("ts890", "ts990")),
        ):
            for name in names:
                row = rows[name]
                self.assertEqual(row["family"], family, name)
                self.assertFalse(row["tested"], name)
                self.assertEqual(row["transmit"], family == "yaesu-5byte", name)

    def test_unknown_model_is_refused_with_nothing_changed(self):
        code, res, _ = self.goj("--radio", "no-such-radio", "--ptt-line", "rts")
        self.assertEqual(code, 2)
        self.assertFalse(res["ok"])
        self.assertIn("--list", res["error"])
        self.assertEqual(self.tree(), [])

    def test_no_model_given_is_refused(self):
        # No family has an identity command in the drivers' allow-list, so the model must be named.
        code, res, _ = self.goj()
        self.assertEqual(code, 2)
        self.assertIn("--radio", res["error"])

    def test_transmitting_radio_needs_the_ptt_line(self):
        code, res, _ = self.goj("--radio", "ft897d")
        self.assertEqual(code, 2)
        self.assertIn("--ptt-line", res["error"])

    def test_missing_packages_are_named_never_installed(self):
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", hooks=self.hooks(missing_packages=lambda: ["numpy"]))
        self.assertEqual(code, 2)
        self.assertIn("apt-get install", res["error"])
        self.assertEqual(self.tree(), [])

    def test_root_slash_is_not_a_test_root(self):
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--root", "/", root=False)
        self.assertEqual(code, 2)


class NotFound(Base):
    def test_no_radio_port_present(self):
        for n in (CAT, PTT):
            os.remove(os.path.join(self.byid, n))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 3)
        self.assertIn("no USB serial port", res["error"])
        self.assertEqual(self.tree(), [])

    def test_radio_does_not_answer(self):
        def silent(spec, path):
            return FakeDrv(exc=radio_drivers.CatError("no answer to Read Frequency & Mode (0 of 5 bytes)"))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", hooks=self.hooks(opener=silent))
        self.assertEqual(code, 3)
        self.assertIn("no radio answered", res["error"])
        self.assertEqual(self.tree(), [])

    def test_no_sound_card(self):
        os.remove(os.path.join(self.root, "proc/asound/CODEC"))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 3)
        self.assertIn("sound card", res["error"])

    def test_two_serial_devices_are_not_guessed(self):
        put(os.path.join(self.byid, "usb-Other_Thing_X-if00-port0"))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 3)
        self.assertIn("--cat-port", res["error"])


class Modules(unittest.TestCase):
    # Only command-line and engineering paths import these, inside a function: the controller runs without them.
    COMMAND_ONLY = {"eng_direct.py", "eng_takeover.py"}

    def test_rx_modules_hold_all_that_the_controller_imports_or_runs(self):
        tools = os.path.dirname(ri.__file__)

        def refs(name):
            """(file, inside a function) for every import of a file here and every one joined to a path."""
            with open(os.path.join(tools, name), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            inside = {id(n) for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                      for n in ast.walk(fn)}
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    names = [a.name.split(".")[0] + ".py" for a in n.names]
                elif isinstance(n, ast.ImportFrom) and n.module:
                    names = [n.module.split(".")[0] + ".py"]
                elif isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "join":
                    names = [a.value for a in n.args if isinstance(a, ast.Constant) and isinstance(a.value, str)
                             and a.value.endswith((".py", "_held"))]
                else:
                    continue
                for x in names:
                    if os.path.isfile(os.path.join(tools, x)):
                        yield x, id(n) in inside

        seen, todo = set(), ["gale_rx.py"]
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            if not name.endswith(".py"):
                continue
            for x, lazy in refs(name):
                if x in self.COMMAND_ONLY:
                    self.assertTrue(lazy, f"{name} imports {x} when it loads")
                else:
                    todo.append(x)
        self.assertEqual(sorted(seen - set(ri.RX_MODULES) - set(ri.RX_OPTIONAL)), [])


class Install(Base):
    def test_dry_run_prints_every_change_and_makes_none(self):
        code, out, _ = self.go("--radio", "ft897d", "--ptt-line", "rts", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("dry run: nothing changed", out)
        for want in ("/etc/greybeard-ale/radios.json", "/etc/greybeard-ale/radios/ft897d.json",
                     "/usr/local/lib/greybeard-ale/gale_key.py", "gale-key.service", "gale-rx.service",
                     "99-greybeard-radio-ports.rules", "/var/lib/gale-key"):
            self.assertIn(want, out)
        self.assertEqual(self.tree(), [])
        self.assertFalse(os.path.exists(self.path("/etc")))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--dry-run")
        self.assertTrue(res["dry_run"])
        self.assertTrue(all(c["action"] in ("create", "run") for c in res["changes"]))

    def test_gale_rx_conf_takes_the_radio(self):
        conf = self.path("/home/member/" + ri.RX_CONF)
        os.makedirs(os.path.dirname(conf))
        put(conf, "# mine\nradio = none\ndecode = no\n")  # as scripts/install.sh leaves it, with a line of the operator's
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0, err)
        self.assertEqual(read(conf).decode(), "# mine\ndecode = no\nscu17-serial = TEST0000\n")
        self.assertTrue(any("until it is restarted" in w for w in res["warnings"]), res["warnings"])
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual([c["action"] for c in res["changes"] if c["path"].endswith("gale-rx.conf")], ["unchanged"])

    def test_gale_rx_conf_is_written_where_there_is_none(self):
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0, err)
        self.assertEqual(read(self.path("/home/member/" + ri.RX_CONF)), b"scu17-serial = TEST0000\n")

    def test_no_keying_start_enables_no_keying_unit(self):
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--no-keying-start", "--dry-run")
        self.assertEqual(code, 0, err)
        cmds = [c["path"] for c in res["changes"] if c["kind"] == "cmd"]
        self.assertIn("systemctl enable gale-rx.service", cmds)
        self.assertEqual([c for c in cmds if "gale-key" in c], [])
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--no-keying-start")
        self.assertEqual(code, 0, err)
        self.assertNotIn(b"SYSTEMD_WANTS", read(self.path(ri.RULES)))
        self.assertIn(b"gale-ptt", read(self.path(ri.RULES)))

    def test_the_boot_order_of_the_keying_units(self):
        """gale-key asks for the controller's control group once, at its start: it starts after gale-rx, and gale-rx
        waits for the radio's sound card before its program starts. No unit releases EMCON."""
        code, _, err = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--no-keying-start")
        self.assertEqual(code, 0, err)
        units = {n: read(self.path(f"{ri.UNITS}/{n}.service")).decode() for n in ("gale-rx", "gale-key",
                                                                               "gale-key-approver")}
        self.assertIn("\nAfter=local-fs.target gale-rx.service\n", units["gale-key"])
        self.assertIn("\nAfter=local-fs.target gale-key.service\n", units["gale-key-approver"])
        for unit in units.values():
            self.assertIn("\nWantedBy=multi-user.target\n", unit)
            self.assertNotIn("emcon", unit.lower())
        self.assertRegex(units["gale-rx"], r"(?m)^ExecStartPre=-/bin/sh -c '.*/proc/asound/CODEC/id.*'\nExecStart=")

    def test_a_restart_of_gale_rx_leaves_a_running_gale_key_its_controller(self):
        """gale-key reads the controller's control group once, at its start. A restart of gale-rx keeps that group
        (the unit's name and slice do not change) and does not stop or restart gale-key (no Requires, BindsTo or
        PartOf on it), so the new process of gale-rx is the controller to the same gale-key."""
        code, _, err = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--no-keying-start")
        self.assertEqual(code, 0, err)
        rx, key = (read(self.path(f"{ri.UNITS}/{n}.service")).decode() for n in ("gale-rx", "gale-key"))
        self.assertNotRegex(key, r"(?m)^(Requires|Requisite|BindsTo|PartOf|Upholds)=")
        self.assertNotRegex(rx, r"(?m)^(Slice|Delegate|PropagatesStopTo|PropagatesReloadTo)=")
        import gale_key
        service = object.__new__(gale_key.Service)
        service.controller_cgroup = "/system.slice/gale-rx.service"
        service.peer_cgroup = lambda pid: {101: "0::/system.slice/gale-rx.service\n",
                                          202: "0::/system.slice/gale-rx.service\n",
                                          303: "0::/system.slice/other.service\n"}[pid]
        self.assertEqual([service.from_controller(p) for p in (101, 202, 303)], [True, True, False])

    def test_five_byte_yaesu_row(self):
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0, err)
        self.assertTrue(res["ok"])
        # A 5-byte Yaesu has no identity command: the model is the argument's, and the result says so.
        self.assertIn("no identity command", res["radio"]["identity"])
        self.assertTrue(res["radio"]["checked"])
        t = self.table()
        self.assertEqual([r["radio"] for r in t["radios"]], ["ft897d"])  # no SDR: one row only
        row = t["radios"][0]
        self.assertEqual((row["driver"], row["ptt"], row["driver_file"], row["transmit"]), ("gale-rx", "gale-key", "ft897d.json", True))
        self.assertEqual(row["cat_port"], "/dev/serial/by-id/" + CAT)
        self.assertEqual(row["ptt_port"], "/dev/serial/by-id/" + PTT)
        self.assertEqual(read(os.path.join(REPO, "plans/radios/ft897d.json")), read(self.path("/etc/greybeard-ale/radios/ft897d.json")))
        conf = read(self.path("/etc/greybeard-ale/gale-key.conf")).decode()
        self.assertIn("ptt-line = rts", conf)
        self.assertIn("audio-card = CODEC", conf)
        self.assertIn("cat-ptt = off", conf)
        rules = read(self.path("/etc/udev/rules.d/99-greybeard-radio-ports.rules")).decode()
        self.assertIn("setfacl -m u:member:rw", rules)
        self.assertIn('GROUP:="gale-ptt"', rules)
        self.assertIn('ENV{ID_SERIAL_SHORT}!="TEST0000"', rules)
        unit = read(self.path("/etc/systemd/system/gale-rx.service")).decode()
        self.assertIn("Environment=GALE_RX_AUDIO_CARD=CODEC", unit)
        self.assertIn("User=member", unit)
        self.assertTrue(os.path.exists(self.path("/home/member/.local/lib/greybeard-ale/rx-sched/gale_rx.py")))
        self.assertTrue(any("decoders are not built" in w for w in res["warnings"]))
        self.assertIn("ready for the steps", res["next"])

    def test_never_keys_and_writes_no_marker(self):
        self.goj("--radio", "ft897d", "--ptt-line", "dtr")
        self.assertEqual(os.listdir(self.path("/var/lib/gale-key")), [])
        text = " ".join(self.tree())
        for marker in ("DUMMY_LOAD_CONFIRMED", "PTT_CONFIRMED", "ON_AIR_ENABLED"):
            self.assertNotIn(marker, text)
        # The check reads the dial and sends no PTT frame (08 or 88).
        port = FakePort()
        drv = radio_drivers.open_driver(json.loads(read(os.path.join(REPO, "plans/radios/ft897d.json"))), port=port)
        ri.check_radio({"spec": drv.spec}, "x", lambda s, p: drv)
        self.assertTrue(all(f[-1:] == b"\x03" for f in port.sent) and port.sent)

    def test_family_with_identity_and_an_unwalked_family_is_receive_only(self):
        # IDENTITY maps a family to a function that asks the radio its model; the answer must match the data file.
        ident = {"icom-civ": lambda drv: "Icom IC-7300"}
        h = self.hooks(opener=lambda s, p: FakeDrv("USB"), identity=ident)
        code, res, err = self.goj("--radio", "ic7300", hooks=h)
        self.assertEqual(code, 0, err)
        self.assertEqual(res["radio"]["identity"], "Icom IC-7300")
        self.assertFalse(res["radio"]["transmit"])
        row = self.table()["radios"][0]
        self.assertEqual((row["transmit"], row["ptt"]), (False, None))
        self.assertNotIn("ptt_port", row)
        self.assertFalse(os.path.exists(self.path("/etc/systemd/system/gale-key.service")))
        self.assertTrue(any("receive-only" in w for w in res["warnings"]))

    def test_identity_that_disagrees_is_refused(self):
        h = self.hooks(opener=lambda s, p: FakeDrv("USB"), identity={"icom-civ": lambda drv: "Icom IC-9700"})
        code, res, _ = self.goj("--radio", "ic7300", hooks=h)
        self.assertEqual(code, 3)
        self.assertIn("IC-9700", res["error"])
        self.assertEqual(self.tree(), [])

    def test_rerun_changes_nothing(self):
        self.goj("--radio", "ft897d", "--ptt-line", "rts")
        files = self.tree()
        stamps = {f: (os.lstat(f).st_mtime_ns, None if os.path.islink(f) else read(f)) for f in files}
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0)
        self.assertTrue(all(c["action"] in ("unchanged", "run") for c in res["changes"]), res["changes"])
        self.assertEqual(self.tree(), files)
        self.assertEqual({f: (os.lstat(f).st_mtime_ns, None if os.path.islink(f) else read(f)) for f in files}, stamps)
        self.assertFalse(os.path.exists(self.path("/var/backups")))

    def test_a_changed_file_is_backed_up_before_it_is_replaced(self):
        self.goj("--radio", "ft897d", "--ptt-line", "rts")
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "dtr")
        self.assertEqual(code, 0)
        self.assertIn("ptt-line = dtr", read(self.path("/etc/greybeard-ale/gale-key.conf")).decode())
        backups = [os.path.join(d, f) for d, _, fs in os.walk(self.path("/var/backups")) for f in fs]
        self.assertTrue(any(b.endswith("gale-key.conf") and "ptt-line = rts" in read(b).decode() for b in backups))


class Sdr(Base):
    def test_no_sdrplay_present(self):
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0)
        self.assertFalse(res["sdr"]["row"])
        self.assertTrue(any("no SDRplay" in w for w in res["warnings"]))
        self.assertEqual(len(self.table()["radios"]), 1)

    def test_sdrplay_without_its_api_is_reported_not_fetched(self):
        self.add_sdr(api=False)
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0)
        self.assertEqual((res["sdr"]["device"], res["sdr"]["api"], res["sdr"]["row"]), (True, False, False))
        self.assertTrue(any("hand install" in w for w in res["warnings"]))
        self.assertEqual(len(self.table()["radios"]), 1)

    def test_sdrplay_and_api_make_the_receiver_row(self):
        self.add_sdr()
        code, res, err = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--sdr-input", "B")
        self.assertEqual(code, 0, err)
        rows = {r["radio"]: r for r in self.table()["radios"]}
        self.assertEqual(set(rows), {"ft897d", "sdr"})
        self.assertEqual((rows["sdr"]["driver"], rows["sdr"]["transmit"], rows["sdr"]["sdrInput"]), ("ale-scan", False, "B"))


class Runner:
    """Stands in for every command the installer runs (sudo, getent, install, cp, systemctl): records argv."""

    def __init__(self, ptt_group=False, members="", passwd="", sudo_ok=True):
        self.calls, self.ptt_group, self.members, self.passwd, self.sudo_ok = [], ptt_group, members, passwd, sudo_ok

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[:3] == ["sudo", "-n", "true"]:
            return (0 if self.sudo_ok else 1), "", ""
        if argv[:3] == ["getent", "group", "gale-ptt"]:
            return (0, f"gale-ptt:x:998:{self.members}\n", "") if self.ptt_group else (2, "", "")
        if argv[:2] == ["getent", "group"]:
            return 0, f"{argv[2]}:x:29:\n", ""
        if argv[:2] == ["getent", "passwd"]:
            return 0, self.passwd, ""
        return 0, "", ""


class RealPath(Base):
    """The non-root path: no --root, so every change is a real command line (sudo -n in front of a root step).
    The commands go to a Runner, and reads go to the fake root."""

    def run_real(self, *argv, runner=None, **hk):
        self.runner = runner or Runner()
        base = dict(runner=self.runner, fs_root=self.root, geteuid=lambda: 1000,
                    getpw=lambda u: ("/home/member", 1000, "member"), owner_of=lambda p: ("root", "gale-ptt"))
        h = self.hooks(**{**base, **hk})
        return self.goj(*argv, "--user", "member", "--terminal", "term1", hooks=h, root=False)

    def calls(self, *prefix):
        return [c for c in self.runner.calls if c[:len(prefix)] == list(prefix)]

    def test_every_root_step_is_sudo_n_with_its_argv(self):
        code, res, err = self.run_real("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0, err)
        S = ["sudo", "-n"]
        self.assertEqual(self.calls("sudo", "-n", "groupadd"), [S + ["groupadd", "--system", "gale-ptt"]])
        self.assertEqual([c[:-2] for c in self.calls("sudo", "-n", "install", "-D") if c[-1] == "/etc/greybeard-ale/radios.json"],
                         [S + ["install", "-D", "-m", "644"]])
        self.assertIn(S + ["install", "-d", "-m", "3770", "-o", "root", "-g", "gale-ptt", "/var/lib/gale-key"], self.runner.calls)
        self.assertIn(S + ["install", "-d", "-m", "700", "-o", "member", "-g", "member", "/var/lib/gale-rx/outbox"], self.runner.calls)
        self.assertIn(S + ["ln", "-sfn", "/usr/local/lib/greybeard-ale/gale_key.py", "/usr/local/bin/gale-key"], self.runner.calls)
        for unit in ("gale-key.service", "gale-key-approver.service", "gale-rx.service"):
            self.assertIn(S + ["systemctl", "enable", unit], self.runner.calls)
        self.assertIn(S + ["udevadm", "control", "--reload"], self.runner.calls)
        # A file in the user's own home is installed without sudo, and nothing is started or triggered.
        mine = [c for c in self.runner.calls if c[:3] == ["install", "-D", "-m"] and c[-1].startswith("/home/member/")]
        self.assertTrue(mine)
        self.assertFalse([c for c in self.runner.calls if "start" in c or "trigger" in c])
        # Nothing was written to the fake root: only the runner's commands would have.
        self.assertEqual(self.tree(), [])

    def test_groupadd_is_guarded_when_the_group_exists(self):
        code, _, err = self.run_real("--radio", "ft897d", "--ptt-line", "rts", runner=Runner(ptt_group=True))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls("sudo", "-n", "groupadd"), [])

    def test_a_replaced_root_file_and_a_replaced_user_file_are_backed_up(self):
        os.makedirs(self.path("/etc/greybeard-ale"))
        put(self.path("/etc/greybeard-ale/gale-key.conf"), "old\n")
        rx = self.path("/home/member/.local/lib/greybeard-ale/rx-sched")
        os.makedirs(rx)
        put(os.path.join(rx, "gale_rx.py"), "old\n")
        code, res, err = self.run_real("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 0, err)
        cps = self.calls("sudo", "-n", "cp", "-p")
        self.assertEqual(len(cps), 1)
        self.assertEqual(cps[0][4], "/etc/greybeard-ale/gale-key.conf")
        self.assertTrue(cps[0][5].startswith("/var/backups/greybeard-radio-install/"))
        mine = self.calls("cp", "-p")
        self.assertEqual(len(mine), 1)
        self.assertIn("/radio-install-backups/", mine[0][3])
        self.assertEqual(mine[0][2], "/home/member/.local/lib/greybeard-ale/rx-sched/gale_rx.py")

    def test_members_of_gale_ptt_are_refused(self):
        code, res, _ = self.run_real("--radio", "ft897d", "--ptt-line", "rts", runner=Runner(ptt_group=True, members="someone"))
        self.assertEqual(code, 2)
        self.assertIn("has members", res["error"])
        self.assertEqual(self.calls("sudo", "-n", "install"), [])

    def test_a_user_whose_primary_group_is_gale_ptt_is_refused(self):
        code, res, _ = self.run_real("--radio", "ft897d", "--ptt-line", "rts",
                                     runner=Runner(ptt_group=True, passwd="svc:x:900:998::/home/svc:/bin/sh\n"))
        self.assertEqual(code, 2)
        self.assertIn("primary group", res["error"])

    def test_running_as_root_is_refused(self):
        code, res, _ = self.run_real("--radio", "ft897d", "--ptt-line", "rts", geteuid=lambda: 0)
        self.assertEqual(code, 2)

    def test_no_sudo_is_refused_before_a_change(self):
        code, res, _ = self.run_real("--radio", "ft897d", "--ptt-line", "rts", runner=Runner(sudo_ok=False))
        self.assertEqual(code, 2)
        self.assertEqual(self.calls("sudo", "-n", "install"), [])

    def test_a_dir_with_another_mode_is_refused_not_chmodded(self):
        os.makedirs(self.path("/var/lib/gale-key"))
        os.chmod(self.path("/var/lib/gale-key"), 0o755)
        code, res, _ = self.run_real("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 2)
        self.assertIn("/var/lib/gale-key", res["error"])
        self.assertEqual(self.calls("sudo", "-n", "install"), [])

    def test_a_dir_with_another_owner_is_refused(self):
        os.makedirs(self.path("/var/lib/gale-key"))
        os.chmod(self.path("/var/lib/gale-key"), 0o3770)
        code, res, _ = self.run_real("--radio", "ft897d", "--ptt-line", "rts", owner_of=lambda p: ("someone", "gale-ptt"))
        self.assertEqual(code, 2)

    def test_a_dir_with_the_right_mode_and_owner_is_left_alone(self):
        for d, m in (("/var/lib/gale-key", 0o3770), ("/var/lib/gale-rx", 0o755), ("/var/lib/gale-rx/outbox", 0o700)):
            os.makedirs(self.path(d), exist_ok=True)
            os.chmod(self.path(d), m)
        code, res, err = self.run_real("--radio", "ft897d", "--ptt-line", "rts",
                                       owner_of=lambda p: ("member", "member") if p.endswith("outbox") else
                                       (("root", "gale-ptt") if p.endswith("gale-key") else ("root", "root")))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls("sudo", "-n", "install", "-d"), [])


class Safety(Base):
    def test_the_ptt_interface_is_never_the_cat_port(self):
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--cat-port", "/dev/serial/by-id/" + PTT)
        self.assertEqual(code, 2)
        self.assertIn("not interface 00", res["error"])

    def test_a_cat_port_whose_udev_interface_is_not_00_is_refused(self):
        props = {CAT: dict(PROPS[CAT], ID_USB_INTERFACE_NUM="01"), PTT: PROPS[PTT]}
        h = self.hooks(udev_props=lambda p: dict(props[os.path.basename(p)]))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", hooks=h)
        self.assertEqual(code, 2)
        self.assertEqual(self.tree(), [])

    def test_a_ptt_port_that_is_interface_00_is_refused(self):
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--ptt-port", "/dev/serial/by-id/" + CAT)
        self.assertEqual(code, 2)

    def test_a_refused_port_never_opens(self):
        opened = []
        h = self.hooks(opener=lambda s, p: opened.append(p) or FakeDrv())
        self.goj("--radio", "ft897d", "--ptt-line", "rts", "--cat-port", "/dev/serial/by-id/" + PTT, hooks=h)
        self.assertEqual(opened, [])

    def test_two_ports_with_one_identity_and_no_interface_number_are_refused(self):
        same = {"ID_VENDOR_ID": "aaaa", "ID_MODEL_ID": "bbbb", "ID_SERIAL_SHORT": "S1"}
        h = self.hooks(udev_props=lambda p: dict(same))
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", hooks=h)
        self.assertEqual(code, 2)
        self.assertIn("told apart", res["error"])

    def test_one_port_with_an_interface_number_and_one_without_are_refused(self):
        h = self.hooks(udev_props=lambda p: dict(PROPS[os.path.basename(p)]) if p.endswith(CAT) else
                       {k: v for k, v in PROPS[PTT].items() if k != "ID_USB_INTERFACE_NUM"})
        code, _, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", hooks=h)
        self.assertEqual(code, 2)

    def test_the_rule_selects_its_device_and_not_the_sibling(self):
        self.goj("--radio", "ft897d", "--ptt-line", "rts")
        rules = read(self.path("/etc/udev/rules.d/99-greybeard-radio-ports.rules")).decode()

        def acts(props, kernel="ttyUSB0"):
            dev = {"ACTION": "add", "SUBSYSTEM": "tty", "KERNEL": kernel, **props}
            out, skip = [], None
            for ln in rules.splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                if skip:
                    skip = None if ln == f'LABEL="{skip}"' else skip
                    continue
                m = re.match(r'^(ENV\{(\w+)\}|ACTION|SUBSYSTEM|KERNEL)(!=|==)"([^"]*)", GOTO="(\w+)"$', ln)
                if m:
                    key = m.group(2) or m.group(1)
                    hit = any(fnmatch.fnmatchcase(dev.get(key, ""), g) for g in m.group(4).split("|"))
                    if hit == (m.group(3) == "=="):
                        skip = m.group(5)
                    continue
                if not ln.startswith("LABEL"):
                    out.append(ln)
            return " ".join(out)
        cat, ptt = acts(PROPS[CAT]), acts(PROPS[PTT])
        self.assertIn("setfacl", cat)
        self.assertNotIn("gale-ptt", cat)
        self.assertIn('GROUP:="gale-ptt"', ptt)
        self.assertNotIn("setfacl", ptt)
        self.assertEqual(acts(dict(PROPS[CAT], ID_SERIAL_SHORT="OTHER")), "")
        self.assertEqual(acts(dict(PROPS[CAT], ID_VENDOR_ID="cccc")), "")
        self.assertEqual(acts(PROPS[CAT], kernel="ttyS0"), "")

    def test_a_non_link_in_usr_local_bin_is_not_replaced(self):
        os.makedirs(self.path("/usr/local/bin"))
        put(self.path("/usr/local/bin/gale-key"), "mine\n")
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 2)
        self.assertEqual(read(self.path("/usr/local/bin/gale-key")), b"mine\n")

    def test_going_from_transmit_to_receive_only_is_refused(self):
        self.goj("--radio", "ft897d", "--ptt-line", "rts")
        h = self.hooks(opener=lambda s, p: FakeDrv("USB"))
        code, res, _ = self.goj("--radio", "ic7300", hooks=h)
        self.assertEqual(code, 2)
        self.assertIn("gale-key is installed", res["error"])

    def test_a_home_with_a_space_is_refused(self):
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", "--root", self.root, "--home", "/home/a b",
                                "--user", "member", "--terminal", "t1", root=False)
        self.assertEqual(code, 2)

    def test_an_oserror_is_exit_1_with_json(self):
        def boom(spec, path):
            raise OSError("disk fault")
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts", hooks=self.hooks(opener=boom))
        self.assertEqual(code, 1)
        self.assertFalse(res["ok"])
        self.assertIn("OSError", res["error"])

    def test_a_table_the_controller_refuses_is_an_installer_fault_exit_1(self):
        real = ri.build_table
        ri.build_table = lambda *a, **k: dict(real(*a, **k), version=2)
        self.addCleanup(setattr, ri, "build_table", real)
        code, res, _ = self.goj("--radio", "ft897d", "--ptt-line", "rts")
        self.assertEqual(code, 1)
        self.assertIn("installer fault", res["error"])
        self.assertEqual(self.tree(), [])


class TwoAdapters(Base):
    """A radio interface that is two USB adapters: each one has interface 00 (issue #154)."""

    def plug(self, *adapters):
        shutil.rmtree(self.byid)
        os.makedirs(self.byid)
        self.props = dict(adapters)
        for name in self.props:
            put(os.path.join(self.byid, name))

    def two(self, cat, ptt, radio_on=None, **hk):
        """The installation with these two ports. radio_on: the by-id name of the adapter that has the radio."""
        def opener(spec, path):
            if radio_on and os.path.basename(path) != radio_on:
                return FakeDrv(exc=radio_drivers.CatError("no answer"))
            return yaesu_opener(spec, path)
        hooks = self.hooks(udev_props=lambda p: dict(self.props.get(os.path.basename(p), {})), opener=opener, **hk)
        return self.goj("--radio", "ft897d", "--ptt-line", "rts", "--audio-card", "CODEC", "--cat-port",
                        ri.BY_ID + cat, "--ptt-port", ri.BY_ID + ptt, hooks=hooks)

    def setUp(self):
        super().setUp()
        (self.a, a), (self.b, b) = adapter("Maker_A", "SER1", 1), adapter("Maker_B", "SER2", 2, model="0002")
        self.plug((self.a, a), (self.b, b))

    def test_the_ptt_port_on_another_adapter_is_accepted_with_interface_00(self):
        code, res, _ = self.two(self.a, self.b, radio_on=self.a)
        self.assertEqual(code, 0, res)
        row = json.loads(read(self.path("/etc/greybeard-ale/radios.json")))["radios"][0]
        self.assertEqual((row["cat_port"], row["ptt_port"]), (ri.BY_ID + self.a, ri.BY_ID + self.b))

    def test_the_wrong_order_finds_no_radio_and_changes_nothing(self):
        code, res, _ = self.two(self.b, self.a, radio_on=self.a)
        self.assertEqual((code, self.tree()), (3, []), res)

    def test_by_hand_two_adapters_are_never_installed_with_no_read(self):
        for cat, ptt in ((self.a, self.b), (self.b, self.a)):
            argv = ("--radio", "ft897d", "--ptt-line", "rts", "--audio-card", "CODEC", "--no-radio-check",
                    "--cat-port", ri.BY_ID + cat, "--ptt-port", ri.BY_ID + ptt)
            hooks = self.hooks(udev_props=lambda p: dict(self.props.get(os.path.basename(p), {})),
                               opener=lambda spec, path: self.fail("a port was opened"))
            code, res, _ = self.goj(*argv, hooks=hooks)
            self.assertEqual((code, res["error"], self.tree()), (2, ri.READ_FIRST, []))
            code, res, _ = self.goj(*argv, "--dry-run", hooks=hooks)
            self.assertEqual((code, self.tree()), (0, []), res)
            self.assertIn(ri.READ_FIRST, " ".join(res["warnings"]))

    def test_two_adapters_of_one_identity_are_refused_with_that_reason(self):
        for serial in ("", "0001"):
            (one, p), (two, q) = adapter("Maker_A", serial, 1), adapter("Maker_C", serial, 2)
            self.plug((one, p), (two, q))
            code, res, _ = self.two(one, two)
            self.assertEqual((code, res["error"], self.tree()), (2, ri.SAME_IDENTITY, []), serial)

    def test_a_twin_that_has_no_link_of_its_own_is_refused(self):
        """Two adapters of one kind with no serial number get one by-id name: one of them has the link."""
        (one, p), (other, q) = adapter("Maker_A", "", 1), adapter("Maker_B", "SER2", 2, model="0002")
        self.plug((one, p), (other, q))
        bypath = self.path(ri.BY_PATH)
        for name, socket in (("pci-usb-0:1:1.0-port0", 1), ("pci-usb-0:3:1.0-port0", 3)):
            put(os.path.join(bypath, name))
            self.props[name] = adapter("Maker_A", "", socket)[1]
        os.remove(os.path.join(self.byid, one))
        os.symlink(os.path.join(bypath, "pci-usb-0:1:1.0-port0"), os.path.join(self.byid, one))
        os.remove(os.path.join(self.byid, other))
        put(os.path.join(bypath, "pci-usb-0:2:1.0-port0"))
        os.symlink(os.path.join(bypath, "pci-usb-0:2:1.0-port0"), os.path.join(self.byid, other))
        self.props["pci-usb-0:2:1.0-port0"] = self.props[other]
        code, res, _ = self.two(one, other)
        self.assertEqual((code, res["error"], self.tree()), (2, ri.SAME_IDENTITY, []))

    def test_interface_00_of_another_cp2105_is_never_the_ptt_port(self):
        other = adapter("Maker_D", "SER4", 4, vendor="10c4", model="ea70")
        self.plug((self.a, self.props[self.a]), other)
        code, res, _ = self.two(self.a, other[0])
        self.assertEqual((code, self.tree()), (2, []))
        self.assertIn("CP2105", res["error"])

    def test_a_control_adapter_with_no_serial_number_needs_none(self):
        one = adapter("Maker_A", "", 1)
        self.plug(one, (self.b, self.props[self.b]))
        code, res, _ = self.two(one[0], self.b)
        self.assertEqual(code, 0, res)
        self.assertEqual([w for w in res["warnings"] if "serial number" in w], [])

    def test_a_link_that_ends_at_the_interface_number_can_be_the_control_port(self):
        acm = "usb-Maker_E_SER5-if00"
        self.assertEqual(ri.cat_candidates([ri.BY_ID + self.a, ri.BY_ID + acm]), [ri.BY_ID + self.a, ri.BY_ID + acm])


class Cli(unittest.TestCase):
    def test_list_json_from_the_command_line(self):
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "radio_install.py"), "--list", "--json"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)["radios"])

    def test_unknown_model_exit_code(self):
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "radio_install.py"), "--radio", "nope"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
