#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the guided setup of the station files (scripts/guided_setup.py), with typed answers.

  python3 -I tests/test_guided_setup.py

The devices are a fake root (by-id links, /proc/asound) and a fake CAT port. The installer is never run. Every value
is invented. systemctl is a stand-in (Units): no unit of this computer is asked, started or stopped. An audit hook sees
each file that this process opens: no name under a dev/ folder may be opened, and the fake CAT port may be opened
only after the answer to the dummy load question.

radio_install.py needs files of the modem repository (gale_msg.py and others), which this checkout alone does not
have. Here a stand-in takes the place of its dry run: the same device functions, and the same read of the radio. The
class RealRadioCheck uses the real dry run and runs only in the assembled station tree."""
import contextlib
import glob
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(REPO, "scripts"), os.path.join(REPO, "tools")]
SCRATCH = os.path.join(REPO, ".t")

import guided_setup as gs  # noqa: E402
import radio_drivers  # noqa: E402
import radio_install as ri  # noqa: E402
import station_values as sv  # noqa: E402
from test_radio_install import adapter  # noqa: E402

# scripts/install.sh changes the computer that runs it. No case here reaches it: play() gives a stand-in, and the file
# that the setup would run without one does not exist.
gs.INSTALL = "/nonexistent/no-installer-in-tests.sh"
CAT, PTT = "usb-Test_Dual_UART_TEST0000-if00-port0", "usb-Test_Dual_UART_TEST0000-if01-port0"
OPENED = []
sys.addaudithook(lambda event, args: OPENED.append(str(args[0])) if event == "open" else None)

CALL, NONE = "test-a", ""
SERVICE = ["1", "1", "Y", "testa", "0x0000101"]  # ARS, off, Y, address, node
BOOK = ["Far", "testb", "", ""]  # name, address, no node address, no more stations


def models():
    return ri.load_models()


def number(radio):
    return str(1 + [m["radio"] for m in models()].index(radio))


def put(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class Drv:
    def __init__(self, answers=True):
        self.answers = answers

    def read(self):
        if not self.answers:
            raise radio_drivers.CatError("no answer")
        return 7_000_000, "DIG"

    def close(self):
        pass


class Units:
    """The stand-in of systemctl and of gale-key's status. A start gives each unit a process."""

    def __init__(self, events):
        self.events, self.pid = events, 100
        self.state = {u: {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "disabled", "MainPID": "0"}
                      for u in gs.KEYING}
        self.state[gs.CONTROLLER] = dict(self.state[gs.KEYER], ActiveState="active", UnitFileState="enabled")
        self.status = {"ok": True, "service": "gale-key", "ptt_port": "held", "controller_cgroup": "resolved",
                       "ready": False, "why_not": ["the first on-air key is not recorded"]}
        self.start_code, self.at_start, self.at_stop, self.stops, self.loops = 0, None, None, True, ()
        self.enable_code, self.at_enable, self.disables = 0, None, True

    def __call__(self, verb, *names, root=False):
        if verb == "show":
            state = self.state.get(names[-1], {"LoadState": "not-found", "ActiveState": "inactive"})
            if names[-1] in self.loops:  # it ends and starts again: another process at each look
                self.pid += 1
                state = dict(state, MainPID=str(self.pid))
            return 0, "".join(f"{k}={v}\n" for k, v in state.items())
        self.events.append((verb, names, root))
        if verb == "start" and self.at_start:
            if callable(self.at_start):
                self.at_start()
            else:
                raise self.at_start
        if verb == "stop" and self.at_stop:
            self.at_stop()
        if verb == "enable" and self.at_enable:
            self.at_enable()
        for u in (n for n in names if n != "--now"):
            if verb == "start" and not self.start_code:
                self.pid += 1
                self.state[u].update(ActiveState="active", MainPID=str(self.pid))
            elif verb == "stop" and self.stops:
                self.state[u].update(ActiveState="inactive", MainPID="0")
            elif verb == "enable" and not self.enable_code:
                self.state[u].update(UnitFileState="enabled")
            elif verb == "disable" and self.disables:  # disable --now also stops
                self.state[u].update(UnitFileState="disabled")
                if "--now" in names:
                    self.state[u].update(ActiveState="inactive", MainPID="0")
        if verb == "disable":
            return 0 if self.disables else 1, ""
        return {"start": self.start_code, "enable": self.enable_code}.get(verb, 0), ""

    def ask(self, path):
        assert path == sv.KEY_SOCKET
        if self.status is None:
            raise ConnectionRefusedError
        return self.status

    def on(self):
        return [u for u in gs.KEYING if self.state[u]["ActiveState"] == "active"]


class Core:
    """The stand-in of the message core's API: radio silence (EMCON) and the status."""

    def __init__(self, events):
        self.events, self.emcon, self.training, self.queued, self.answers, self.takes = events, False, False, 0, True, True
        self.written, self.call, self.line = 0, None, None

    def __call__(self, req):
        if not self.answers:
            raise ConnectionRefusedError
        if req["cmd"] == "setup_status":
            return {"ok": True, "setup_needed": self.call is None, **({"call": self.call} if self.call else {})}
        if req["cmd"] == "emcon":
            assert req["on"] == "Y", "the setup must never turn radio silence off"
            self.events.append(("silence", "Y"))
            self.emcon = self.takes
        elif req == {"cmd": "keying_settings"}:
            return {"ok": True, "keying": {"ptt_line": self.line}}
        else:
            assert req == {"cmd": "status"}, req
        return {"ok": True, "emcon": self.emcon, "queued": self.queued, "written": self.written, **({"training": True} if self.training else {})}


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix="guided.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.dir = os.path.join(self.root, "values")
        self.fake = os.path.join(self.root, "fake")
        self.byid = os.path.join(self.fake, "dev/serial/by-id")
        os.makedirs(self.byid)
        os.makedirs(os.path.join(self.fake, "home/member"))
        self.events, self.shown, self.installs, self.answers_cat = [], [], [], True
        self.install_code, self.tool = 0, "radio_install.py"
        self.units, self.core, self.installed, self.key_conf = Units(self.events), Core(self.events), "{}", ""
        self.sleep = lambda seconds: None
        self.installs_radio, self.rules = True, os.path.join(self.root, "rules.d")
        self.props, self.radio_port = {}, None  # udev properties by name; the one port that has the radio

    def port(self, *names):
        for n in names:
            put(os.path.join(self.byid, n))

    def card(self, index, name):
        card = os.path.join(self.fake, f"proc/asound/card{index}")
        for sub in ("pcm0c", "pcm0p"):
            os.makedirs(os.path.join(card, sub))
        put(os.path.join(card, "id"), f"{name}\n")
        put(os.path.join(card, "usbid"), "0000:0000\n")
        os.symlink(card, os.path.join(self.fake, "proc/asound", name))

    def devices(self):
        self.port(CAT, PTT)
        self.card(1, "CODEC")

    def opener(self, spec, port):
        self.events.append(("open", port))
        return Drv(self.answers_cat and (self.radio_port is None or port == self.radio_port))

    def check(self, system, argv):
        """The stand-in of radio_install.py --dry-run --json."""
        a = ri.parser().parse_args(argv)
        model = ri.pick_model(models(), a.radio)
        try:
            ri.choose_ports(system, a.cat_port, a.ptt_port, True)
            ri.choose_card(system, a.audio_card)
            ri.load_table(a.table, model)
            if not a.no_radio_check:
                ri.check_radio(model, a.cat_port, self.opener)
        except ri.NotFound as e:
            return ri.EXIT_NOTFOUND, {"error": str(e)}
        except ri.Refused as e:
            return ri.EXIT_REFUSED, {"error": str(e)}
        return ri.EXIT_OK, {"ok": True}

    width = 10_000  # no line is broken, so that a sentence can be looked for; the 80 columns have their own test

    def play(self, *answers):
        """(exit code, text of the screen). An answer that is an exception is raised; no answer left is a stop."""
        left, shown = list(answers), []

        def read(prompt):
            shown.append(prompt)
            if not left:
                raise EOFError
            a = left.pop(0)
            if isinstance(a, BaseException):
                raise a
            asked = next((i for i in range(len(shown) - 1, -1, -1) if "IS THE RADIO SAFE?" in shown[i]), None)
            self.events.append(("safe" if asked is not None and asked >= len(shown) - 5 else "answer", a))
            return a

        def install(argv):
            self.events.append(("install", argv))
            self.installs.append(argv)
            if self.installs_radio and not self.install_code:
                files = self.files()
                self.installed, self.key_conf = files.get("radios.json", ""), files.get("gale-key.conf", "")
            return self.install_code

        def ask(path):
            return {"emcon": self.core.emcon, **self.units.ask(path)}

        system = ri.System(self.fake, lambda p: dict(self.props.get(os.path.basename(p), {})))
        OPENED.clear()
        # The scratch folder is in this checkout, which main() refuses (class Start proves that).
        with mock.patch.object(gs, "public_folder", lambda top: False), mock.patch.object(gs, "WIDTH", self.width, create=True), \
                mock.patch.object(gs, "UDEV_RULES", (self.rules,)), mock.patch.dict(os.environ, {"TMPDIR": self.root}), \
                mock.patch.object(gs.time, "sleep", side_effect=self.sleep), \
                mock.patch.object(gs, "ENG_MARKER", os.path.join(self.root, "eng")):
            code = gs.main(["--dir", self.dir], gs.Screen(read, shown.append), install=install,
                           system=system, check=lambda argv: self.check(system, argv), tool=lambda: self.tool,
                           systemctl=self.units, ask=ask, installed=lambda: self.installed,
                           key_conf=lambda: self.key_conf, core=self.core, state=self.root)
        self.left, text = left, "\n".join(shown)
        self.safety(text)
        return code, text

    def safety(self, text):
        """On every path: no device file is opened, the CAT port only after "dummy load", an install only after an
        answer that the radio is safe, and nothing of a keying unit or a marker is written. A unit is started only
        after "dummy load", then Y, then radio silence on; only units of gs.KEYING are started or stopped, and none is
        enabled."""
        self.assertEqual([p for p in OPENED if "/dev/serial" in p or p.startswith(("/dev/tty", "/dev/snd"))], [])
        safe = answer = silent = None
        for kind, what, *root in self.events:
            if kind in ("start", "stop"):
                self.assertEqual(root, [True])
                self.assertLessEqual(set(what), set(gs.KEYING))
                self.assertEqual((safe, answer, silent), ("1", "Y", "Y"), "a unit was changed without the two answers "
                                 "and radio silence")
                continue
            if kind == "enable":  # after the two answers: a unit starts with the computer from then
                self.assertEqual(root, [True])
                self.assertLessEqual(set(what), set(gs.KEYING))
                self.assertEqual((safe, answer), ("1", "Y"), "a unit was enabled without the two answers")
                continue
            if kind == "disable":  # the undo after its Y, or the rollback of a ready step
                self.assertEqual(root, [True])
                self.assertLessEqual(set(what), {"--now", *gs.KEYING})
                self.assertEqual(answer, "Y", "a unit was disabled without a Y")
                continue
            if kind == "silence":
                self.assertEqual((safe, answer), ("1", "Y"))
                silent = what
                continue
            self.assertIn(kind, ("safe", "answer", "open", "install"))
            if kind in ("safe", "answer"):
                answer = what
            if kind == "safe":
                safe = what
            elif kind == "open":
                self.assertEqual(safe, "1", "a port was opened with no dummy load answer")
                self.assertTrue(what.endswith("-if00-port0") or "if0" not in what, what)
            elif kind == "install" and (self.installed_rows_have_a_radio() or self.units.state):
                self.assertIn(safe, ("1", "2"))
        self.assertEqual(glob.glob(os.path.join(self.fake, "etc", "**"), recursive=True), [])
        self.assertEqual(glob.glob(os.path.join(self.fake, "var", "**"), recursive=True), [])
        for w in ("DUMMY_LOAD_CONFIRMED", "PTT_CONFIRMED", "ON_AIR_ENABLED"):
            self.assertEqual(glob.glob(os.path.join(self.root, "**", w), recursive=True), [])

    def files(self):
        return sv.read_values(self.dir)

    def installed_rows_have_a_radio(self):
        try:
            return any(r.get("transmit") for f in (self.installed, self.files().get("radios.json", "{}"))
                       for r in json.loads(f or "{}").get("radios", []))
        except ValueError:
            return True

    def radio(self, *more, model="ft897d"):
        """Select the model, the one control port and the one sound card, RTS; then more."""
        return [number(model), "Y", "Y", "1", *more]


class Complete(Base):
    def test_a_station_with_a_radio(self):
        self.devices()
        code, text = self.play(CALL, *SERVICE, *self.radio("1"), *BOOK, "", "1")
        self.assertEqual((code, self.left), (0, []), text)
        files = self.files()
        sv.check(files)
        self.assertEqual(sv.station_of(files), "TEST-A")
        self.assertEqual(files["identity/amateur/own_address.txt"], "TESTA\n")
        self.assertEqual(files["identity/amateur/own_5066_address.txt"], "0x0000101\n")
        row = json.loads(files["radios.json"])["radios"][0]
        self.assertEqual((row["cat_port"], row["ptt_port"]), (ri.BY_ID + CAT, ri.BY_ID + PTT))
        self.assertEqual(files["gale-key.conf"], "ptt-line = rts\naudio-card = CODEC\n")
        self.assertEqual(files["core-settings.conf"], "ptt-line = RTS\n")
        self.assertIn("TESTB", files["book.csv"])
        self.assertEqual(self.installs, [["bash", gs.INSTALL, "--station-files", self.dir]])
        self.assertIn(("open", ri.BY_ID + CAT), [e for e in self.events if e[0] == "open"])
        p = subprocess.run([sys.executable, "-I", os.path.join(REPO, "scripts/station_values.py"), "check", self.dir],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_the_steps_to_transmit_are_named_and_no_command_is_printed(self):
        self.devices()
        code, text = self.play(CALL, *SERVICE, *self.radio("1"), *BOOK, "", "1")
        self.assertEqual(code, 0, text)
        self.assertNotIn("--review-values", text)
        steps = ("To transmit, do these steps in this order:", "Restart the computer.",
                 'Select "Make the station ready to transmit".')
        for words in steps:
            self.assertIn(words, text)
        self.assertIn("Message rules: the ARS rules", text)

    def test_the_address_book_names_the_service_on_the_screen(self):
        _code, text = self.play(CALL, *SERVICE, str(len(models()) + 1), *BOOK, "9")
        self.assertIn("  Far  TESTB  ARS", text)
        self.assertNotIn("TESTB  amateur", text)

    def test_a_radio_that_nobody_tested_is_marked(self):
        self.devices()
        _code, text = self.play(CALL, *SERVICE, *self.radio("1", model="ft857d"))
        self.assertRegex(text, r"Yaesu FT-857D  \(not tested on a real radio\)")
        self.assertRegex(text, r"Yaesu FT-897D\n")
        self.assertEqual(text.count("Nobody has tested the Yaesu FT-857D on a real radio"), 1)
        self.assertIn("dummy load", text.split("Nobody has tested the Yaesu FT-857D")[1].split("\n")[0])
        _code, text = self.play("8", *self.radio("1"))
        self.assertNotIn("Nobody has tested the Yaesu FT-897D", text)

    def test_a_long_list_of_radios_fits_the_screen(self):
        many = [{"model": f"Maker MODEL-{i:04}SG", "transmit": i < 5, "tested": i == 4} for i in range(37)]
        lines = gs.radio_list(many)
        shown = ["", "RADIO", "Now: (empty)", "Select your radio.", *lines, "Type the number. Enter: no change.", "> "]
        self.assertLessEqual(len(shown), 24)
        self.assertLessEqual(max(map(len, shown)), 80)
        numbers = [int(n) for line in lines for n in re.findall(r"(?:^|\s)(\d+)  [MN]", line)]
        self.assertEqual(numbers, list(range(1, 39)))

    def add_again(self, *answers):
        """A station with two contacts, then Address book (9), Add a station (1) and the name of the first."""
        self.play(CALL, *SERVICE, str(len(models()) + 1), "Far", "testb", "", "Near", "testc", "", "")
        before = self.files()["book.csv"]
        _code, text = self.play("9", "1", " far ", *answers)
        return before, self.files()["book.csv"], text

    def test_a_name_that_is_there_already_replaces_its_row(self):
        before, after, text = self.add_again("Y", "testd", "")
        self.assertIn("The address book has this name already:\n  Far  TESTB  ARS", text)
        self.assertLess(text.index("Replace it with new values?"), text.index("Type its address in the service"))
        self.assertEqual(after, before.replace("TESTB", "TESTD"))
        self.assertEqual(after.count("Far"), 1)

    def test_the_rule_of_a_contact_address_is_before_the_question(self):
        _before, _after, text = self.add_again("Y", "testd", "")
        asked = " ".join(text[text.index("Type its address in the service"):].split())
        self.assertIn(gs.sv.MESSAGE_CALL, asked.split("For example TESTB.")[0])

    def peers_after(self, *replace):
        """Far and Near with node addresses; then Far replaced. The peer list."""
        self.play(CALL, *SERVICE, str(len(models()) + 1), "Far", "testb", "0x0000102", "Near", "testc", "0x0000103",
                  "", "")
        rel = "peer/amateur/peer_5066_addresses.txt"
        self.assertEqual(self.files()[rel], "TESTB 0x0000102\nTESTC 0x0000103\n")
        self.play("9", "1", "Far", "Y", *replace)
        return self.files().get(rel)

    def test_a_replaced_address_takes_its_node_address_line_with_it(self):
        self.assertEqual(self.peers_after("testd", ""), "TESTC 0x0000103\n")

    def test_a_replacement_with_the_same_address_keeps_the_node_address_line(self):
        self.assertEqual(self.peers_after("testb"), "TESTB 0x0000102\nTESTC 0x0000103\n")

    def test_a_node_address_line_that_another_contact_uses_stays(self):
        self.play(CALL, *SERVICE, str(len(models()) + 1), "Far", "testb", "0x0000102", "Near", "testb", "", "")
        self.play("9", "1", "Far", "Y", "testd", "")
        self.assertIn("TESTB 0x0000102", self.files()["peer/amateur/peer_5066_addresses.txt"])

    def test_a_name_that_is_there_already_stays_with_no_y(self):
        before, after, text = self.add_again("n")
        self.assertEqual(after, before)
        self.assertIn("Nothing was changed.", text)

    def test_an_address_that_messages_do_not_take_is_not_saved(self):
        before, after, text = self.add_again("Y", "ab")
        self.assertIn("Nothing was saved. Messages go only to an address of 3 to 12", text)
        self.assertEqual(after, before)
        path = os.path.join(self.root, "book.csv")
        put(path, "name,kind,call,service\nFar,station,AB,amateur\n")
        _code, text = self.play("9", "3", path, "")
        self.assertIn("messages cannot go to: AB.", text)
        self.assertEqual(self.files()["book.csv"], before)

    def test_an_address_book_file_with_a_double_name_is_not_saved(self):
        path = os.path.join(self.root, "book.csv")
        put(path, "name,kind,call,service\nFar,station,TESTB,amateur\nfar,station,TESTC,amateur\n")
        self.play(CALL, *SERVICE, str(len(models()) + 1), *BOOK)
        before = self.files()["book.csv"]
        _code, text = self.play("9", "3", path, "")
        self.assertIn("the file has a name two times: FAR", text)
        self.assertEqual(self.files()["book.csv"], before)

    def test_ars_with_no_private_module(self):
        code, text = self.play(CALL, *SERVICE, str(len(models()) + 1), "", "", "3")
        self.assertEqual((code, self.left), (0, []), text)
        with open(os.path.join(REPO, "plans/services/amateur.json"), encoding="utf-8") as f:
            self.assertEqual(self.files()["services/amateur.json"], f.read())
        self.assertIn("The ARS key is published. It is not secret.", text)
        self.assertNotIn("is not in this program", text)
        self.assertEqual(self.files()["radios.json"], "{}\n")
        self.assertEqual(self.installs, [])

    def test_the_permissions(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.play(CALL, *SERVICE)
        for dp, _dns, fns in os.walk(self.dir):
            self.assertEqual(stat.S_IMODE(os.stat(dp).st_mode), 0o700)
            for n in fns:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(dp, n)).st_mode), 0o600)

    def test_the_permissions_from_the_first_moment(self):
        """Another user cannot look into a folder before the setup sets its mode."""
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.dir = os.path.join(self.root, "new", "deep", "values")
        self.play(CALL, *SERVICE)
        for d in ("new", "new/deep"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, d)).st_mode), 0o700, d)
        seen, real = [], os.chmod

        def chmod(path, mode, **kw):
            if str(path).startswith(self.root):  # not the private copy of the tables that the checks make
                seen.append((path, oct(stat.S_IMODE(os.stat(path).st_mode) & 0o077)))
            real(path, mode, **kw)
        with mock.patch.object(gs.os, "chmod", chmod):
            self.play("", str(len(models()) + 1), "")
            shutil.rmtree(self.dir)
            self.play(CALL, *SERVICE)
        self.assertTrue(seen)
        self.assertEqual([x for x in seen if x[1] != "0o0"], [])
        self.assertEqual(os.umask(0), 0)  # the installer gets the umask of the person

    def test_the_installer_is_not_run_when_the_radio_is_not_safe(self):
        self.play(CALL, *SERVICE, str(len(models()) + 1), "", "", "3")
        self.assertEqual(self.installs, [])

    def test_an_installer_that_fails(self):
        self.install_code = 2
        code, text = self.play(CALL, *SERVICE, str(len(models()) + 1), "", "", "2")
        self.assertEqual(code, 1)
        self.assertIn("WHAT TO DO", text)


class Encryption(Base):
    def table(self):
        return json.loads(self.files()["services/amateur.json"])["messages"]

    def test_on_needs_a_y(self):
        _, text = self.play(CALL, "1", "2", "", "2", "n", "2", "y")
        self.assertIs(self.table()["encryption"], True)
        self.assertEqual(self.table()["module"], "ars")
        self.assertIn("You are responsible", text)

    def test_nothing_is_written_without_a_y(self):
        self.play(CALL, "1", "2", "")
        self.assertNotIn("services/amateur.json", self.files())

    def test_no_law_is_named(self):
        _, text = self.play(CALL, *SERVICE)
        for word in ("CFR", "FCC", "Part 97", " law"):
            self.assertNotIn(word, text)


class CallAndBook(Base):
    def test_a_call_with_a_comment_sign(self):
        _code, text = self.play("test#a", CALL)
        self.assertIn("a station call has no '#'", text)
        self.assertEqual(self.files()["appliance.conf"], "station = TEST-A\n")

    def test_a_call_that_the_message_rules_refuse(self):
        _code, text = self.play("t1", "abcdefghij123", CALL)
        self.assertEqual(" ".join(text.split()).count("a station call is 3 to 12"), 2)
        self.assertEqual(self.files()["appliance.conf"], "station = TEST-A\n")

    def test_a_station_that_the_message_core_refuses(self):
        for name, call in (("Far_away", "testb"), ("Far", "t"), ("Far", "testb-too-long"), ("Far away station", "")):
            self.play(CALL, *SERVICE)
            _code, text = self.play(str(len(models()) + 1), name, call, "")
            self.assertIn("NOT ACCEPTED: the address book row 1: ", text)
            self.assertNotIn("book.csv", self.files())
            shutil.rmtree(self.dir)


class RunningCall(Base):
    """The call of a station that runs: the setup cannot change it, and says so before the person types."""

    def test_the_files_get_the_call_of_the_station_with_no_question(self):
        self.core.call = "TEST-A"
        _, text = self.play()
        self.assertEqual(self.files()["appliance.conf"], "station = TEST-A\n")
        self.assertIn("It keeps this call.", text)
        self.assertNotIn("SETTINGS", text)  # no text gives the change of a call as a normal step
        self.assertNotIn("Type the station call", text)

    def test_another_call_in_the_files_is_never_complete(self):
        none = str(len(models()) + 1)
        self.play(CALL, *SERVICE, none, *BOOK, "", "3")
        self.core.call = "TEST-Z"
        code, text = self.play("n", "", "2")
        self.assertEqual(code, 1, text)
        self.assertIn("The station keeps its call, TEST-Z. This is correct", text)
        self.assertIn("Your files name another call, TEST-A. It is not in use.", text)
        self.assertIn("Station call: TEST-A (not in use: the station keeps TEST-Z)", text)
        self.assertIn("The call TEST-A in your files is not in use.", " ".join(text[text.index("NOT COMPLETE"):].split()))
        self.assertNotIn("The installation is complete", text)
        code, text = self.play("Y", "", "2")
        self.assertEqual((code, self.files()["appliance.conf"]), (0, "station = TEST-Z\n"), text)

    def test_a_value_that_the_station_keeps_is_never_complete(self):
        self.play(CALL, *SERVICE, str(len(models()) + 1), *BOOK, "", "3")
        put(os.path.join(self.root, sv.KEPT), json.dumps({"own address": ["amateur"]}))
        code, text = self.play("", "2")
        self.assertEqual(code, 1)
        self.assertIn("it keeps them: own address", text)
        self.assertNotIn("The installation is complete", text)

    def test_one_control_c_returns_to_the_question(self):
        code, text = self.play(KeyboardInterrupt(), CALL)
        self.assertEqual(self.files()["appliance.conf"], "station = TEST-A\n")
        self.assertIn("To continue, answer the question.", text)
        self.assertEqual(self.play(KeyboardInterrupt(), KeyboardInterrupt())[0], 3)


class ServiceFiles(Base):
    def service(self, change=None):
        with open(os.path.join(REPO, "plans/services/amateur.json"), encoding="utf-8") as f:
            table = json.load(f)
        table.update(service="invented", display_name="INVENTED")
        table["keying"]["identity_file"] = "invented/own_address.txt"
        if change:
            change(table)
        path = os.path.join(self.root, "stick.json")
        put(path, json.dumps(table))
        return path

    def test_an_invalid_file_is_refused_and_can_be_corrected(self):
        bad = self.service(lambda t: t.pop("keying"))
        code, text = self.play(CALL, "2", bad, "")
        self.assertIn("is not a correct service file", text)
        self.assertIn("WHAT TO DO: get a correct service file", text)
        self.assertEqual(list(self.files()), ["appliance.conf"])

    def test_a_module_that_the_program_does_not_have(self):
        path = self.service(lambda t: t["messages"].update(module="invented"))
        _, text = self.play(CALL, "2", path, "1", "Y")
        self.assertIn("The module invented is not in this program", text)
        self.assertEqual(json.loads(self.files()["services/invented.json"])["messages"]["module"], "invented")

    def test_a_file_that_names_no_module(self):
        path = self.service(lambda t: t["messages"].pop("module"))
        self.play(CALL, "2", path, "1", "1", "Y")
        self.assertIsNone(json.loads(self.files()["services/invented.json"])["messages"]["module"])

    def test_the_example_of_a_refused_address_is_accepted(self):
        path = self.service(lambda t: t["keying"].update(call_pattern="^QQM[A-Z]{2}[0-9]$"))
        _, text = self.play(CALL, "2", path, "1", "Y", "testa", "QQMTE1")
        self.assertIn("NOT ACCEPTED: the address does not have the form that this service uses: QQM, then 2 letters, "
                      "then 1 digit", text)
        self.assertIn("For example QQMTE1.", text)
        self.assertEqual(self.files()["identity/invented/own_address.txt"], "QQMTE1\n")

    def test_the_only_choice_is_not_a_question(self):
        self.play(CALL, *SERVICE, str(len(models()) + 1), *BOOK)
        _, text = self.play("7", self.service(), "1", "Y")
        self.assertIn("services/invented.json", self.files())

    def test_a_device_name_is_not_opened(self):
        _, text = self.play(CALL, "2", "/dev/null")
        self.assertIn("there is no plain file", text)
        self.assertNotIn("/dev/null", OPENED)

    def test_wrong_values(self):
        _, text = self.play("not a call!", CALL, "1", "1", "Y", "TEST-A", "TESTA", "101", "0x101")
        self.assertEqual(text.count("NOT ACCEPTED"), 3)
        self.assertEqual(self.files()["identity/amateur/own_5066_address.txt"], "0x101\n")


class Peers(Base):
    REL = "peer/amateur/peer_5066_addresses.txt"
    FIRST = [CALL, *SERVICE[:5]]

    def test_the_file_is_the_one_that_the_installer_takes(self):
        _, text = self.play(*self.FIRST, str(len(models()) + 1), "Far", "testb", "0x0000102", "", "", "3")
        self.assertIn("Type the node address of TESTB", text)
        self.assertEqual(self.files()[self.REL], "TESTB 0x0000102\n")
        self.assertEqual(sv.built(self.dir)[0][self.REL], "TESTB 0x0000102\n")
        self.assertEqual(sv.kind_of(self.REL), "peers")
        self.assertIn("node addresses of the other stations: 1 station", text)

    def test_no_station_comes_with_the_tool(self):
        _, text = self.play(CALL, *SERVICE, str(len(models()) + 1), "", "", "3")
        self.assertNotIn(self.REL, self.files())
        self.assertIn("  ARS: node addresses of the other stations", text.split("These values are empty:")[1])

    def test_wrong_values_are_not_saved(self):
        for call, node in (("testb", "102"), ("testb", "0x0"), ("testb", "0x0FFFFFFF"), ("test b", "0x102"),
                           ("test-b", "0x102")):
            shutil.rmtree(self.dir, True)
            _, text = self.play(*self.FIRST, str(len(models()) + 1), "", "5", "1", call, node, "", "")
            self.assertIn("NOT ACCEPTED", text, (call, node))
            self.assertIn("WHAT TO DO", text)
            self.assertNotIn(self.REL, self.files())

    def test_change_and_remove_keep_the_other_lines(self):
        self.play(*self.FIRST)
        put(os.path.join(self.dir, self.REL), "# invented note\nTESTB 0x0000102\nTESTC 0x0000103\n")
        self.play(str(len(models()) + 1), "", "5", "1", "testb", "0x0000109", "")
        self.assertEqual(self.files()[self.REL], "# invented note\nTESTC 0x0000103\nTESTB 0x0000109\n")
        self.play("", "5", "2", "1", "")
        self.assertEqual(self.files()[self.REL], "# invented note\nTESTB 0x0000109\n")
        self.play("", "5", "2", "1", "")
        self.assertNotIn(self.REL, self.files())

    def test_only_a_service_that_runs_arq_is_asked(self):
        with open(os.path.join(REPO, "plans/services/amateur.json"), encoding="utf-8") as f:
            table = json.load(f)
        table.update(service="invented", display_name="INVENTED", transmit=False)
        table["keying"]["identity_file"] = "invented/own_address.txt"
        path = os.path.join(self.root, "stick.json")
        put(path, json.dumps(table))
        _, text = self.play(CALL, "2", path, "1", "Y", "testa", "", str(len(models()) + 1), "")
        self.assertIn("CHANNELS of INVENTED", text)
        self.assertIn("INVENTED: channels: (empty)", text)
        self.assertNotIn("node address", text.lower())


class ContactRule(Base):
    """The rule before the question of a contact address, against what the setup then saves."""

    def invented(self):
        """The file of a service that runs no ARQ."""
        with open(os.path.join(REPO, "plans/services/amateur.json"), encoding="utf-8") as f:
            table = json.load(f)
        table.update(service="invented", display_name="INVENTED", transmit=False)
        table["keying"]["identity_file"] = "invented/own_address.txt"
        path = os.path.join(self.root, "stick.json")
        put(path, json.dumps(table))
        return path

    def question(self, text):
        return " ".join(text[text.index("Type its address in the service"):].split()).split(" For example TESTB.")[0]

    def saved(self):
        return [r["call"] for r in gs.book_rows(self.files())]

    def test_a_service_that_runs_arq_takes_no_hyphen(self):
        _, text = self.play(CALL, *SERVICE, str(len(models()) + 1), "One", "test-b", "Two", "ab", "Three", "all",
                            "Four", "testb", "", "")
        self.assertIn(gs.sv.MESSAGE_CALL, self.question(text))
        self.assertIn("In ARS, use no '-'.", self.question(text))
        self.assertIn("TEST-B cannot have a node address", text)
        self.assertEqual(self.saved(), ["TESTB"])

    def test_a_service_with_no_arq_takes_a_hyphen(self):
        _, text = self.play(CALL, "2", self.invented(), "1", "Y", "testa", "", str(len(models()) + 1),
                            "One", "test-b", "Two", "ab", "Three", "all", "", "")
        self.assertEqual(self.question(text), f"Type its address in the service: {gs.sv.MESSAGE_CALL}.")
        self.assertEqual(self.saved(), ["TEST-B"])

    def test_with_two_services_the_one_that_takes_no_hyphen_is_named(self):
        self.play(CALL, *SERVICE, str(len(models()) + 1), *BOOK)
        with open(self.invented(), encoding="utf-8") as f:
            put(os.path.join(self.dir, "services", "invented.json"), f.read())
        book = re.search(r"(\d+)  Address book", self.play()[1]).group(1)
        _, text = self.play(book, "1", "One", "test-b", "2", "")
        self.assertIn("In ARS, use no '-'.", self.question(text))
        self.assertNotIn("INVENTED", self.question(text))
        self.assertEqual(self.saved(), ["TESTB", "TEST-B"])


class Devices(Base):
    START = [CALL, *SERVICE]

    def no_radio_written(self):
        self.assertFalse({"radios.json", "gale-key.conf", "core-settings.conf"} & set(self.files()))

    def test_no_cable(self):
        _, text = self.play(*self.START, number("ft897d"), "2", "")
        self.assertIn("no USB serial port was found", text)
        self.assertIn("WHAT TO DO: connect the USB cable", text)
        self.no_radio_written()

    def test_no_sound_card(self):
        self.port(CAT, PTT)
        _, text = self.play(*self.START, number("ft897d"), "Y", "2", "")
        self.assertIn("no USB sound card with input and output was found", text)
        self.no_radio_written()

    def test_two_of_each_are_never_guessed(self):
        self.devices()
        other = [n.replace("TEST0000", "TEST0001") for n in (CAT, PTT)]
        self.port(*other)
        self.card(2, "OTHER")
        _, text = self.play(*self.START, number("ft897d"), "", "2", "2", "2", "2", "", "3")
        self.assertIn("Found 2 for the control port", text)
        self.assertIn("Found 2 for the sound card", text)
        row = json.loads(self.files()["radios.json"])["radios"][0]
        self.assertEqual((row["cat_port"], row["ptt_port"]), tuple(ri.BY_ID + n for n in other))
        self.assertEqual(self.files()["gale-key.conf"], "ptt-line = dtr\naudio-card = OTHER\n")
        self.assertNotIn("open", [e[0] for e in self.events])  # "The radio is off": it is not asked

    def test_a_ptt_port_that_is_not_beside_the_control_port(self):
        self.port("usb-Test_One_A-port0", "usb-Test_One_B-port0")
        self.card(1, "CODEC")
        self.play(*self.START, number("ft897d"), "1", "Y", "Y", "1", "3")
        row = json.loads(self.files()["radios.json"])["radios"][0]
        self.assertEqual(row["ptt_port"], ri.BY_ID + "usb-Test_One_B-port0")

    def test_an_unsupported_radio(self):
        self.devices()
        name = next(m["radio"] for m in models() if not m["transmit"])
        _, text = self.play(*self.START, number(name), "")
        self.assertIn("this version cannot transmit with", text)
        self.no_radio_written()

    def test_a_radio_that_does_not_answer(self):
        self.devices()
        self.answers_cat = False
        _, text = self.play(*self.START, *self.radio("1", "3"))
        self.assertIn("no radio answered", text)
        self.assertIn("WHAT TO DO: examine the cable", text)
        self.no_radio_written()

    def test_no_port_is_opened_before_the_question(self):
        self.devices()
        for answer, opens in ((None, 0), ("3", 0), ("2", 0), ("1", 1)):
            shutil.rmtree(self.dir, True)
            self.events.clear()
            self.play(*self.START, *self.radio(*([answer] if answer else [])))
            self.assertEqual([e[0] for e in self.events].count("open"), opens, answer)
            self.assertEqual("radios.json" in self.files(), answer is not None)


    def test_the_radio_programs_are_not_installed(self):
        self.devices()
        self.tool = None
        _, text = self.play(*self.START, number("ft897d"), str(len(models()) + 1))
        self.assertIn('select "No transmitter" now and install', text)
        self.assertEqual(self.files()["radios.json"], "{}\n")


@unittest.skipUnless(gs.radio_tool() == os.path.join(REPO, "tools", "radio_install.py"),
                     "needs the assembled station tree: radio_install.py reads files of the modem repository")
class RealRadioCheck(Base):
    def check(self, system, argv):
        hooks = {"missing_packages": lambda: [], "opener": self.opener,
                 "udev_props": lambda p: {"ID_VENDOR_ID": "aaaa", "ID_MODEL_ID": "bbbb", "ID_SERIAL_SHORT": "TEST0000",
                                          "ID_USB_INTERFACE_NUM": ri.iface(p) or ""}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ri.main([*argv, "--dry-run", "--no-keying-start", "--json", "--root", self.fake, "--home",
                            "/home/member", "--user", "member", "--terminal", "term1"], hooks)
        return code, json.loads(out.getvalue())

    def test_the_real_dry_run_takes_the_files(self):
        self.devices()
        code, text = self.play(CALL, *SERVICE, *self.radio("1"), "", "", "3")
        self.assertEqual((code, self.left), (0, []), text)
        self.assertIn("radios.json", self.files())


class TwoAdapters(Base):
    """A radio interface that is two USB adapters (issue #154), or one port only."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.plug(adapter("Maker_A", "SER1", 1), adapter("Maker_B", "SER2", 2, model="0002"))
        self.card(1, "CODEC")
        self.radio_port = ri.BY_ID + self.a

    def plug(self, *adapters):
        self.props.update(adapters)
        self.port(*(name for name, _ in adapters))
        return [name for name, _ in adapters]

    def unplug(self, *names):
        for n in names:
            os.remove(os.path.join(self.byid, n))

    def row(self):
        return json.loads(self.files()["radios.json"])["radios"][0]

    def run_radio(self, *radio):
        return self.play(CALL, *SERVICE, number("ft897d"), *radio)

    def test_the_two_adapters_in_the_correct_order(self):
        code, text = self.run_radio("1", "Y", "Y", "1", "1", *BOOK, "", "1")
        self.assertEqual((code, self.left), (0, []), text)
        self.assertEqual((self.row()["cat_port"], self.row()["ptt_port"]), (ri.BY_ID + self.a, ri.BY_ID + self.b))
        self.assertIn("adapter: Maker A, serial number SER1, USB socket 1", text)
        self.assertIn("adapter: Maker B, serial number SER2, USB socket 2", text)
        self.assertIn("two different USB adapters", text)
        self.assertNotIn("DID NOT EXAMINE", text)
        self.assertEqual([e for e in self.events if e[0] == "open"], [("open", ri.BY_ID + self.a)])

    def installed_radio(self, cat, ptt):
        self.installed = json.dumps({"radios": [{"transmit": True, "cat_port": ri.BY_ID + cat,
                                                 "ptt_port": ri.BY_ID + ptt}]})

    def closed_port(self, opens_after_grant):
        """This user cannot open the port until the grant works."""
        granted = []

        def grant(port):
            granted.append((port, sum(e[0] == "open" for e in self.events)))  # with the reads before it
            return opens_after_grant

        return granted, mock.patch.multiple(gs, create=True, grant_port=grant,
                                            may_open=lambda port: opens_after_grant and bool(granted))

    def test_a_port_that_this_user_cannot_open_is_permitted_before_the_read(self):
        granted, patched = self.closed_port(True)
        with patched:
            _, text = self.run_radio("1", "Y", "Y", "1", "1", *BOOK, "", "1")
        self.assertIn("cannot open the control port yet", text)
        self.assertIn("radios.json", self.files())
        cat = os.path.realpath(os.path.join(self.byid, self.a))
        self.assertEqual(granted, [(cat, 0)])  # before the read; the control port only, never the PTT port
        self.assertEqual([e[0] for e in self.events].count("open"), 1)

    def test_a_port_that_stays_closed_is_a_permission_and_not_the_cable(self):
        _, patched = self.closed_port(False)
        with patched:
            _, text = self.run_radio("1", "Y", "Y", "1", "1", "2", "")
        self.assertIn("no permission to open the control port", text)
        self.assertNotIn("examine the cable", text)
        self.assertNotIn("open", [e[0] for e in self.events])
        self.assertNotIn("radios.json", self.files())

    def test_no_permission_is_asked_before_the_radio_is_safe(self):
        granted, patched = self.closed_port(True)
        with patched:
            self.run_radio("1", "Y", "Y", "1", "3", "2", "")
        self.assertEqual(granted, [])

    def test_the_wrong_order_is_not_saved_by_go_back(self):
        _, text = self.run_radio("2", "Y", "Y", "1", "1", "2", "")
        self.assertIn("no radio answered", text)
        self.assertIn("the two adapters are in the wrong order", text)
        self.assertNotIn("Save the values without this check", text)
        self.assertNotIn("radios.json", self.files())

    def test_nothing_is_saved_when_the_radio_is_not_on_a_dummy_load(self):
        for order in (("1", "Y"), ("2", "Y")):
            for safe in ("2", "3"):
                shutil.rmtree(self.dir, True)
                self.events.clear()
                _, text = self.run_radio(*order, "Y", "1", safe, "2", "")
                self.assertIn("NOTHING IS SAVED", text)
                self.assertIn('select "Go back", then "No transmitter"', text)
                self.assertNotIn("Save the values without this check", text)
                self.assertNotIn("radios.json", self.files())
                self.assertNotIn("open", [e[0] for e in self.events])

    def test_try_again_with_the_radio_on_saves(self):
        _, text = self.run_radio("1", "Y", "Y", "1", "2", "1", "1")
        self.assertIn("NOTHING IS SAVED", text)
        self.assertEqual(self.row()["ptt_port"], ri.BY_ID + self.b)
        self.assertEqual([e for e in self.events if e[0] == "open"], [("open", ri.BY_ID + self.a)])

    def test_the_two_ports_that_the_station_uses_already_are_saved_with_no_read(self):
        self.installed_radio(self.a, self.b)
        _, text = self.run_radio("1", "Y", "Y", "1")
        self.assertIn("uses these two ports already", text)
        self.assertEqual(self.row()["ptt_port"], ri.BY_ID + self.b)
        self.assertNotIn("open", [e[0] for e in self.events])

    def test_the_same_control_port_with_another_ptt_port_is_not_saved(self):
        (c,) = self.plug(adapter("Maker_C", "SER3", 3, model="0003"))
        self.installed_radio(self.a, c)
        _, text = self.run_radio("1", "1", "Y", "1", "2", "")  # PTT: B, not the installed C
        self.assertIn("The station does not use this PTT port now", text)
        self.assertNotIn("Save the values without this check", text)
        self.assertNotIn("radios.json", self.files())
        self.assertNotIn("open", [e[0] for e in self.events])

    def test_the_installation_of_two_adapters_has_no_radio_off_choice(self):
        code, text = self.run_radio("1", "Y", "Y", "1", "1", *BOOK, "", "2")
        self.assertEqual((code, self.installs), (0, []), text)
        self.assertIn("The installation must read the radio", text)
        self.assertNotIn("Install. The radio is off", text)

    def test_a_control_adapter_with_no_serial_number(self):
        self.unplug(self.a)
        (one,) = self.plug(adapter("Maker_A", "", 1))
        self.radio_port = ri.BY_ID + one
        _, text = self.run_radio("1", "Y", "Y", "1", "1")
        self.assertIn("no serial number, USB socket 1", text)
        self.assertEqual(self.row()["cat_port"], ri.BY_ID + one)

    def test_one_port_only(self):
        self.unplug(self.b)
        _, text = self.run_radio("Y", "2", "")
        self.assertIn("One port for both control and PTT is not supported", text)
        self.assertIn("a second USB adapter for the PTT line", text)
        self.assertNotIn("connect the USB cable", text)
        self.assertNotIn("radios.json", self.files())

    def test_two_adapters_of_one_identity(self):
        self.unplug(self.a, self.b)
        self.plug(adapter("Maker_A", "0001", 1), adapter("Maker_C", "0001", 2))
        _, text = self.run_radio("1", "2", "")
        self.assertIn("they have the same USB identity and no serial number of their own", text)
        self.assertNotIn("radios.json", self.files())

    def test_two_adapters_with_one_link_name(self):
        self.unplug(self.a, self.b)
        (one, props) = adapter("Maker_A", "", 1)
        bypath = os.path.join(self.fake, "dev/serial/by-path")
        for socket in (1, 2):
            name = f"pci-usb-0:{socket}:1.0-port0"
            put(os.path.join(bypath, name))
            self.props[name] = adapter("Maker_A", "", socket)[1]
        self.props[one] = props
        os.symlink(os.path.join(bypath, "pci-usb-0:1:1.0-port0"), os.path.join(self.byid, one))
        _, text = self.run_radio("Y", "")
        self.assertIn("they have the same USB identity", text)
        self.assertNotIn("radios.json", self.files())

    def test_go_back_returns_to_the_radio_question(self):
        _, text = self.run_radio("3", "2", str(len(models()) + 1), *BOOK)
        self.assertEqual(text.count("Select your radio."), 2, text)
        self.assertEqual(self.files()["radios.json"], "{}\n")

    def test_no_line_is_longer_than_80_columns(self):
        self.width = 80
        code, text = self.run_radio("1", "Y", "Y", "1", "1", *BOOK, "10", "1", "Y", "", "1")
        self.assertEqual(code, 0, text)
        self.assertEqual([ln for ln in text.split("\n") if len(ln) > 80 and not ln.startswith("  bash ")], [])


class Texts(Base):
    """The text points of issue #144."""

    NONE_ANSWERS = (CALL, *SERVICE)

    def none(self):
        return str(len(models()) + 1)

    def test_no_safety_question_with_no_transmitter(self):
        self.units.state = {}
        code, text = self.play(*self.NONE_ANSWERS, self.none(), "", "", "1")
        self.assertEqual((code, len(self.installs)), (0, 1), text)
        self.assertNotIn("IS THE RADIO SAFE", text)

    def test_the_safety_question_stays_while_a_transmitter_is_installed(self):
        self.units.state = {}
        self.installed = json.dumps({"radios": [{"transmit": True}]})
        _, text = self.play(*self.NONE_ANSWERS, self.none(), "", "", "3")
        self.assertIn("IS THE RADIO SAFE", text)
        self.installed = "{}"
        _, text = self.play("", "", "1")
        self.assertIn("INSTALL NOW?", text)
        self.assertNotIn("IS THE RADIO SAFE", text)

    def test_an_address_book_row_that_cannot_have_a_node_address_is_not_saved(self):
        _, text = self.play(*self.NONE_ANSWERS, self.none(), "Far", "test-b")
        self.assertIn("Nothing was saved.", text)
        self.assertNotIn("TEST-B", self.files().get("book.csv", ""))

    def test_refusals_have_no_file_names_or_program_words(self):
        _, text = self.play(CALL, "1", "1", "Y", "test@@@")
        self.assertIn("NOT ACCEPTED", text)
        self.assertNotIn(".txt", text)
        self.assertNotIn("identity/", text)
        self.assertEqual(gs.plain("the channel file is not correct (channels/x.json): the frequency (dial_hz) is not "
                                  "correct"), "the channel file is not correct: the frequency is not correct")
        self.assertEqual(gs.plain("appliance.conf: station is not a call"), "this is not a station call")

    def test_the_text_for_another_call_is_not_repeated_at_the_end(self):
        self.play(*self.NONE_ANSWERS, self.none(), *BOOK, "", "3")
        self.core.call = "TEST-Z"
        code, text = self.play("n", "", "2")
        end = text[text.index("NOT COMPLETE"):]
        self.assertEqual(code, 1, text)
        self.assertIn("The station keeps its call, TEST-Z.", " ".join(end.split()))
        self.assertNotIn("SETTINGS", end)


class Ready(Base):
    """The choice "Make the station ready to transmit"."""

    ALL = tuple(gs.KEYING)

    def setUp(self):
        super().setUp()
        self.play(CALL, *SERVICE, str(len(models()) + 1), *BOOK)
        self.events.clear()
        self.before = self.files()

    def tearDown(self):
        self.assertEqual(self.files(), self.before)  # it changes no station file

    def ready(self, *answers):
        return self.play("10", *answers)[1]

    def changes(self):
        return [e[:2] for e in self.events if e[0] in ("start", "stop", "enable", "disable")]

    def enabled(self):
        return [u for u in gs.KEYING if self.units.state[u]["UnitFileState"] == "enabled"]

    def record(self, state="disabled"):
        """An install record, as install.sh writes it."""
        path = os.path.join(self.root, "installed.record")
        put(path, "".join(f"unit {u} {state}\n" for u in ("gale-rx.service", *self.ALL)))
        return path

    def stop_at_start(self, *answers):
        return self.play("11", *answers)[1]

    def test_the_units_and_their_order(self):
        text = self.ready("1", "Y")
        self.assertIn("10  Make the station ready to transmit", text)
        self.assertEqual(self.ALL, ("gale-key.service", "gale-key-approver.service", "gale-appa-tx.service"))
        self.assertEqual(self.changes(), [("start", self.ALL), ("enable", self.ALL)])
        self.assertEqual(self.enabled(), list(self.ALL))
        self.assertLess(text.index("IS THE RADIO SAFE?"), text.index("The setup will start these programs"))
        self.assertLess(text.index("also when no person is there"), text.index("Do this now?"))
        self.assertIn("These steps are missing:\n  the first on-air key is not recorded", text)
        self.assertIn("On the station screen open SETTINGS, then STEPS.", text)
        self.assertIn('Test the transmitter into the dummy load', text)
        self.assertIn("These programs now start at each start of the computer.", text)

    def test_an_enable_that_fails_restores_both_states(self):
        self.units.enable_code = 1
        text = self.ready("1", "Y")
        self.assertIn("could not be set to start with the computer (exit 1)", text)
        self.assertEqual(self.changes(), [("start", self.ALL), ("enable", self.ALL), ("disable", self.ALL),
                                          ("stop", self.ALL)])
        self.assertEqual((self.units.on(), self.enabled()), ([], []))
        self.assertNotIn("now start at each start", text)

    def test_a_stop_by_the_person_during_the_enable_disables_again(self):
        path = self.record()

        def interrupt():
            self.units.at_enable = None
            os.kill(os.getpid(), signal.SIGINT)
        self.units.at_enable = interrupt
        self.ready("1", "Y")
        self.assertEqual((self.units.on(), self.enabled()), ([], []))
        with open(path) as f:
            self.assertNotIn(" enabled", f.read().replace("unit gale-rx.service enabled", ""))

    def test_a_failure_keeps_a_unit_that_was_enabled_before(self):
        self.units.state[gs.KEYER].update(UnitFileState="enabled")
        self.units.status = None
        self.ready("1", "Y")
        self.assertEqual((self.units.on(), self.enabled()), ([], [gs.KEYER]))
        self.assertNotIn("enable", [c[0] for c in self.changes()])

    def test_a_cancel_changes_nothing(self):
        self.ready("1", "n")
        self.assertEqual((self.changes(), self.enabled()), ([], []))

    def test_units_that_run_and_are_not_enabled_are_enabled(self):
        """The state that an earlier version left: started until the next restart only."""
        for u in self.ALL:
            self.units.state[u].update(ActiveState="active", MainPID="9")
        self.ready("1", "Y")
        self.assertEqual(self.changes(), [("enable", self.ALL)])

    def test_the_install_record_follows_the_choice_and_its_undo(self):
        path = self.record()
        self.ready("1", "Y")
        with open(path) as f:
            self.assertEqual(f.read(), "".join(f"unit {u} enabled\n" for u in self.ALL).join(
                ("unit gale-rx.service disabled\n", "")))
        self.stop_at_start("Y")
        with open(path) as f:
            self.assertEqual(f.read(), "".join(f"unit {u} disabled\n" for u in ("gale-rx.service", *self.ALL)))

    def test_the_undo_stops_and_disables(self):
        self.ready("1", "Y")
        self.events.clear()
        text = self.stop_at_start("Y")
        self.assertIn("11  Stop the transmit programs, also at each start", text)
        self.assertEqual(self.changes(), [("disable", ("--now", *self.ALL))])
        self.assertEqual((self.units.on(), self.enabled()), ([], []))
        self.assertIn("They stay off after a restart of the computer.", text)

    def test_the_undo_needs_a_y(self):
        self.ready("1", "Y")
        self.events.clear()
        for answers in (("n",), ("",), ("stop",), ()):
            self.stop_at_start(*answers)
            self.assertEqual((self.changes(), self.enabled()), ([], list(self.ALL)), answers)

    def test_an_undo_that_fails_says_so(self):
        self.ready("1", "Y")
        self.units.disables = False
        text = self.stop_at_start("Y")
        self.assertIn("SWITCH THE RADIO OFF. These programs did not stop:", text)
        self.assertIn("These programs still start with the computer:", text)
        self.assertNotIn("They stay off after a restart", text)

    def test_a_station_whose_steps_are_done_and_a_message_that_waits(self):
        self.units.status.update(why_not=["EMCON is on"])
        self.core.queued, self.core.written = 2, 1
        text = self.ready("1", "Y")
        self.assertNotIn("CAN TRANSMIT NOW", text)
        self.assertIn("RADIO SILENCE (EMCON) IS ON. The station sends nothing until you turn it off.", text)
        self.assertIn("Messages that wait: 3.", text)
        self.assertIn("Press y to turn radio silence off, or n to keep it on.", text)
        self.assertNotIn("These steps are missing", text)
        self.assertTrue(self.core.emcon)

    def test_radio_silence_of_the_restart_stays_on(self):
        self.core.emcon = True  # each start of the message core is in EMCON
        self.assertIn("RADIO SILENCE (EMCON) IS ON.", self.ready("1", "Y"))
        self.assertTrue(self.core.emcon)

    def test_no_start_without_radio_silence(self):
        for change, says in ((dict(answers=False), "the message core does not answer"),
                             (dict(training=True), "the practice (TRAINING) is on"),
                             (dict(takes=False), "radio silence (EMCON) could not be turned on")):
            self.core = Core(self.events)
            vars(self.core).update(change)
            self.assertIn(says, self.ready("1", "Y"))
            self.assertEqual(self.changes(), [], says)

    def test_radio_silence_that_ends_during_the_start(self):
        for reads, core in ((False, True), (True, False)):  # gale-key reads another core; the core itself
            self.units, self.core = Units(self.events), Core(self.events)
            self.units.status["emcon"] = reads
            self.units.at_start = lambda: setattr(self.core, "emcon", core)
            self.assertIn("radio silence (EMCON) does not stay on", self.ready("1", "Y"))
            self.assertEqual(self.units.on(), [])

    def test_only_the_dummy_load_and_y_start_it(self):
        for answers in (("2",), ("3",), ("2", "Y"), ("3", "Y"), ("1", ""), ("1", "n"), ("1", "stop"), ("stop",), ()):
            self.events.clear()
            self.assertIn("IS THE RADIO SAFE?", self.ready(*answers))
            self.assertEqual((self.changes(), self.units.on(), self.core.emcon), ([], [], False), answers)

    def test_the_settle_time(self):
        """A unit that ends and starts again after a moment is seen: only the time shows it."""
        slept = []
        self.sleep = lambda n: (slept.append(n), self.units.state[gs.APPA].update(MainPID="1"))
        self.assertIn("gale-appa-tx.service does not stay on", self.ready("1", "Y"))
        self.assertEqual((slept, self.units.on()), ([gs.SETTLE_S], []))
        self.assertGreaterEqual(gs.SETTLE_S, 3)

    def test_what_starts_the_programs_at_a_restart(self):
        rule = os.path.join(self.rules, "99-test.rules")
        put(rule, '# ENV{SYSTEMD_WANTS}+="gale-key.service"\nENV{SYSTEMD_WANTS}+="other.service"\n')
        self.assertNotIn("99-test.rules", self.ready("1", "Y"))
        put(rule, 'SUBSYSTEM=="tty", \\\n  ENV{SYSTEMD_WANTS}+="gale-key.service"\n')
        text = self.ready("1")
        self.assertIn("These files also start gale-key when the USB cable is connected:\n  99-test.rules", text)
        self.assertIn("99-test.rules", self.stop_at_start("Y"))

    def test_a_rules_file_that_only_root_can_read(self):
        """Mint has one from netplan (/run/udev/rules.d/90-netplan.rules, mode 640). It stops neither choice. A
        dangling link gives the same OSError, also to a test that runs as root."""
        path = self.record()
        put(os.path.join(self.rules, "99-test.rules"), 'ENV{SYSTEMD_WANTS}+="gale-key.service"\n')
        os.symlink(os.path.join(self.root, "not-there"), os.path.join(self.rules, "90-netplan.rules"))
        text = self.ready("1", "Y")
        self.assertIn("These programs now start at each start of the computer.", text)
        self.assertIn("99-test.rules", text)
        self.assertEqual(self.enabled(), list(self.ALL))
        self.assertIn("They stay off after a restart of the computer.", self.stop_at_start("Y"))
        with open(path) as f:
            self.assertNotIn("enabled", f.read())

    def test_a_failure_after_the_record_puts_the_record_back(self):
        path = self.record()
        with mock.patch.object(gs.Setup, "started", side_effect=PermissionError(13, "Permission denied")):
            self.ready("1", "Y")
        self.assertEqual((self.units.on(), self.enabled()), ([], []))
        with open(path) as f:
            self.assertNotIn("enabled", f.read())

    def test_what_must_be_there_first(self):
        def state(unit, **kw):
            return lambda: self.units.state[unit].update(kw)
        for change, says in (
                (state(gs.KEYER, LoadState="not-found"), "are not installed"),
                (state("gale-key-approver.service", LoadState="masked"), "are not installed"),
                (state(gs.CONTROLLER, ActiveState="failed"), "the station controller does not run"),
                (lambda: setattr(self, "installed", json.dumps({"radios": [
                    {"radio": "x", "driver": "draws-unit", "ptt": "draws-send", "transmit": True}]})), "Raspberry Pi"),
                (lambda: put(os.path.join(self.root, "eng")), "a test uses the radio")):
            self.units, self.installed = Units(self.events), "{}"
            change()
            text = self.ready("1", "Y")
            self.assertIn(says, text)
            self.assertIn("WHAT TO DO", text)
            self.assertEqual(self.changes(), [], says)

    def test_no_5066_transmitter(self):
        del self.units.state[gs.APPA]
        self.assertIn("STANAG 5066 data is not installed", self.ready("1", "Y"))
        self.assertEqual(self.changes(), [("start", self.ALL[:2]), ("enable", self.ALL[:2])])

    def test_a_failure_leaves_nothing_on(self):
        for change, says in ((dict(status=None), "gale-key does not answer"),
                             (dict(status={"ok": True, "service": "gale-key", "ptt_port": "not held"}), "PTT port"),
                             (dict(status={"ok": True, "service": "gale-key", "ptt_port": "held",
                                           "controller_cgroup": "unresolved"}), "does not find the station controller"),
                             (dict(loops=(gs.APPA,)), "gale-appa-tx.service does not stay on")):
            self.units, self.core = Units(self.events), Core(self.events)
            self.events.clear()
            vars(self.units).update(change)
            text = self.ready("1", "Y")
            self.assertIn(says, text)
            self.assertIn("are off again", text)
            self.assertEqual(self.changes(), [("start", self.ALL), ("stop", self.ALL)])
            self.assertEqual(self.units.on(), [])
            self.assertNotIn("The programs that transmit are on.", text)

    def test_a_start_that_systemd_or_sudo_refuses(self):
        self.units.start_code = 1
        self.assertIn("the start failed (exit 1)", self.ready("1", "Y"))
        self.assertEqual(self.changes(), [("start", self.ALL)])

    def test_a_stop_by_the_person_during_the_start(self):
        self.units.at_start = KeyboardInterrupt()
        self.ready("1", "Y")
        self.assertEqual(self.changes(), [("start", self.ALL), ("stop", self.ALL)])

    def test_a_second_signal_does_not_end_the_rollback(self):
        for first in gs.STOP_SIGNALS:
            for second in gs.STOP_SIGNALS:
                self.units = Units(self.events)
                self.events.clear()
                went_on = []  # the signal is noted: an exception could come at a moment when no code takes it
                self.units.at_start = lambda: (os.kill(os.getpid(), first), went_on.append(True))
                self.units.at_stop = lambda: os.kill(os.getpid(), second)
                before = [signal.getsignal(s) for s in gs.STOP_SIGNALS]
                text = self.ready("1", "Y")
                self.assertEqual(went_on, [True])
                self.assertEqual(self.units.on(), [])
                self.assertIn("The programs that this choice started are off again.", text)
                self.assertIn("Stopped.", text)
                self.assertEqual([signal.getsignal(s) for s in gs.STOP_SIGNALS], before)

    def test_a_stop_command_that_fails_is_given_again(self):
        def interrupted():
            self.units.at_stop = None
            raise OSError
        self.units.status, self.units.at_stop = None, interrupted
        self.assertIn("are off again", self.ready("1", "Y"))
        self.assertEqual(self.units.on(), [])

    def test_the_stop_command_inherits_the_ignored_signals(self):
        got = []
        self.units.status = None
        self.units.at_stop = lambda: got.extend(signal.getsignal(s) for s in gs.STOP_SIGNALS)
        self.ready("1", "Y")
        self.assertEqual(got, [signal.SIG_IGN] * 3)

    def test_a_program_that_does_not_stop_is_named(self):
        self.units.status, self.units.stops = None, False
        self.assertIn("SWITCH THE RADIO OFF. These programs did not stop:\n  gale-key.service", self.ready("1", "Y"))

    def test_a_program_that_ran_before_is_neither_started_nor_stopped(self):
        self.units.state[gs.KEYER].update(ActiveState="active", MainPID="9", UnitFileState="enabled")
        self.ready("1", "Y")
        self.assertEqual(self.changes(), [("start", self.ALL[1:]), ("enable", self.ALL[1:])])
        self.events.clear()
        self.assertIn("The programs run already, and they start at each start of the computer.", self.ready("1"))
        self.assertEqual(self.changes(), [])
        self.units.status = None
        self.ready("1")
        self.assertEqual((self.changes(), self.units.on()), ([], list(self.ALL)))


class Installed(Base):
    """What the setup says after an installation that did not install the radio of the files."""

    def setUp(self):
        super().setUp()
        self.devices()
        self.play(CALL, *SERVICE, *self.radio("2"), *BOOK, "", "1")
        self.installs_radio = False  # as install.sh: a radio is installed one time only

    def end(self, *change):
        code, text = self.play(*change, "", "2")
        self.assertIn("The other values are installed.", text)
        self.assertNotIn("The installation is complete.", text)
        self.assertEqual(code, 1)
        return text

    def test_the_same_radio(self):
        code, text = self.play("", "1")
        self.assertEqual(code, 0)
        self.assertIn("The installation is complete.", text)

    def test_a_changed_line(self):
        self.key_conf = self.key_conf.replace("rts", "dtr")
        self.assertIn("The station uses the earlier radio values.", self.end())

    def test_a_changed_table(self):
        self.installed = self.installed.replace(PTT, PTT + "x")
        self.assertIn("your radio values are not installed", self.end())

    def test_from_a_radio_to_no_transmitter(self):
        self.assertIn("a radio stays installed", self.end("8", str(len(models()) + 1)))

    def test_values_that_cannot_be_read(self):
        self.installed = "{"
        self.assertIn("cannot read the installed radio values", self.end())

    def test_usb_devices_that_are_not_there(self):
        self.units.state[gs.KEYER]["LoadState"] = "not-found"
        self.assertIn("the radio is not installed. Usually, the computer did not find its USB devices.", self.end())

    def test_the_port_that_the_controller_uses(self):
        """No port is opened, and the cable is not named as the cause."""
        self.events.clear()
        code, text = self.play("8", *self.radio("2"), "n")
        self.assertIn("The station controller uses the control port now.", text)
        self.assertNotIn("examine the cable", text)
        self.assertNotIn("open", [e[0] for e in self.events])
        self.units.state[gs.CONTROLLER]["ActiveState"] = "inactive"
        self.assertNotIn("uses the control port now", self.play("8", *self.radio("1"), "", "3")[1])
        self.assertIn("open", [e[0] for e in self.events])


class Again(Base):
    def test_a_second_run_shows_the_values_and_changes_one(self):
        self.devices()
        self.play(CALL, *SERVICE, *self.radio("2"), *BOOK, "", "3")
        before = self.files()
        code, text = self.play("3", "testc", "", "3")
        self.assertEqual((code, self.left), (0, []), text)
        for shown in ("Station call: TEST-A", "ARS: encryption: OFF", "ARS: your address: TESTA", "Yaesu FT-897D",
                      "Address book: 1 station"):
            self.assertIn(shown, text)
        after = self.files()
        self.assertEqual(after.pop("identity/amateur/own_address.txt"), "TESTC\n")
        before.pop("identity/amateur/own_address.txt")
        self.assertEqual(after, before)

    def test_from_a_radio_to_no_transmitter(self):
        self.devices()
        self.play(CALL, *SERVICE, *self.radio("2"), "", "", "3")
        self.play("", "8", str(len(models()) + 1))  # the book is empty, then the menu
        self.assertEqual(self.files()["radios.json"], "{}\n")
        self.assertNotIn("gale-key.conf", self.files())

    def test_a_table_of_the_person_keeps_its_other_values(self):
        self.devices()
        self.play(CALL, *SERVICE, *self.radio("2"), "", "", "3")
        path = os.path.join(self.dir, "radios.json")
        table = json.loads(self.files()["radios.json"])
        table["radios"][0]["hfPortDescr"] = "invented text"
        put(path, json.dumps(table))
        self.play("", "8", *self.radio("2"))
        self.assertEqual(json.loads(self.files()["radios.json"])["radios"][0]["hfPortDescr"], "invented text")

    def test_a_stop_at_each_question(self):
        self.devices()
        full = [CALL, *SERVICE, *self.radio("1"), *BOOK, "", "1"]
        for stop in ("stop", KeyboardInterrupt()):
            for n in range(len(full)):
                shutil.rmtree(self.dir, True)
                self.events.clear()
                self.assertEqual(self.play(*full[:n], stop)[0], 3, n)
                if os.path.isdir(self.dir):
                    sv.check(self.files())
                self.assertEqual([f for f in os.listdir(self.root) if f.endswith(".new")], [])
        self.assertEqual(self.installs, [])

    def test_a_failure_in_a_save_leaves_the_earlier_files(self):
        self.play(CALL, *SERVICE)
        before = self.files()
        for name in ("exchange", "fsync"):  # fsync: that of the new files, before the exchange
            with mock.patch.object(gs, name, side_effect=OSError(28, "No space left on device")):
                code, text = self.play("", "")
                self.assertEqual(code, 3)
                code, text = self.play(str(len(models()) + 1))
            self.assertEqual(code, 1, name)
            self.assertIn("WHAT TO DO", text)
            self.assertEqual(self.files(), before)

    def test_a_disk_that_does_not_confirm_the_exchange(self):
        """The new files are there: the setup must not say that the earlier files are not changed."""
        self.play(CALL, *SERVICE)
        real = gs.fsync

        def fsync(path):
            if path == os.path.dirname(self.dir):
                raise OSError(5, "Input/output error")
            real(path)
        with mock.patch.object(gs, "fsync", fsync):
            code, text = self.play(str(len(models()) + 1))
        self.assertEqual(code, 1)
        self.assertEqual(self.files()["radios.json"], "{}\n")
        self.assertIn("the new values are saved, but the disk did not confirm them", text)
        self.assertNotIn("not changed", text)

    def test_a_kill_before_the_exchange_leaves_the_earlier_files(self):
        self.play(CALL, *SERVICE)
        before = self.files()
        child = ("import os,sys; sys.path[:0]=[sys.argv[1]]; import guided_setup as g\n"
                 "g.exchange=lambda a,b: os._exit(9)\n"
                 "g.Folder(sys.argv[2]).save({'appliance.conf':'station = TEST-Z\\n'})\n")
        p = subprocess.run([sys.executable, "-I", "-c", child, os.path.join(REPO, "scripts"), self.dir])
        self.assertEqual(p.returncode, 9)
        self.assertEqual(self.files(), before)
        self.play("", "", "1", "test-b")
        self.assertEqual(sv.station_of(self.files()), "TEST-B")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".values.new")))

    def test_one_setup_at_a_time(self):
        first = gs.Folder(self.dir)
        first.lock()
        with contextlib.closing(first):
            code, text = self.play()
        self.assertEqual(code, 2)
        self.assertIn("another window", text)


class Start(unittest.TestCase):
    def test_the_one_call_of_systemctl(self):
        with mock.patch.object(gs.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "x")
            self.assertEqual(gs.systemctl("show", "a"), (0, "x"))
            gs.systemctl("start", "a", root=True)
        self.assertEqual([c[0][0] for c in run.call_args_list], [["systemctl", "show", "a"],
                                                                ["sudo", "systemctl", "start", "a"]])
        with open(os.path.join(REPO, "scripts/guided_setup.py"), encoding="utf-8") as f:
            self.assertEqual(f.read().count('"systemctl"'), 1)

    def test_the_installed_copy_does_not_run_the_installer(self):
        shown = []
        with mock.patch.object(gs, "TREE", REPO):
            self.assertEqual(gs.main([], gs.Screen(None, shown.append)), 2)
        self.assertIn("installed copy", "\n".join(shown))

    def test_the_radio_check_is_always_a_dry_run(self):
        with mock.patch.object(gs, "radio_tool", lambda: "/x/radio_install.py"), \
                mock.patch.object(gs.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 3, '{"error": "x"}', "")
            self.assertEqual(gs.radio_check(["--radio", "x"]), (3, {"error": "x"}))
        self.assertLessEqual({"--dry-run", "--no-keying-start", "--json"}, set(run.call_args[0][0]))

    def test_a_folder_in_the_public_checkout_is_refused(self):
        shown = []
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d:
            program, link = os.path.join(d, "program"), os.path.join(d, "link")  # neither is in the other
            os.mkdir(program)
            os.symlink(program, link)
            for repo, folder in ((program, program), (program, link), (link, program), (link, link)):
                with mock.patch.object(gs, "REPO", repo), \
                        mock.patch.object(gs.os.path, "lexists", lambda path: False):  # no .git: an unpacked archive
                    code = gs.main(["--dir", os.path.join(folder, "values")], gs.Screen(None, shown.append))
                self.assertEqual((code, "public" in shown.pop()), (2, False), (repo, folder))
                self.assertIn("can be public", "\n".join(shown))
                shown.clear()

    def test_a_folder_in_another_checkout_is_refused(self):
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d, mock.patch.object(gs, "REPO", os.path.join(d, "program")):
            for git in (os.makedirs, put):  # a checkout has a folder .git, a worktree a file
                top = os.path.join(d, git.__name__)
                git(os.path.join(top, ".git"))
                self.assertTrue(gs.public_folder(os.path.join(top, "a", "values")))
            self.assertFalse(gs.public_folder("/values"))

    def test_the_root_account_is_refused(self):
        shown = []
        with mock.patch.object(gs.os, "geteuid", lambda: 0), \
                mock.patch.object(gs, "Setup", side_effect=AssertionError("the setup started as root")):
            self.assertEqual(gs.main(["--dir", "/nowhere/values"], gs.Screen(None, shown.append)), 2)
        self.assertIn("this is the root account", "\n".join(shown))


if __name__ == "__main__":
    unittest.main()
