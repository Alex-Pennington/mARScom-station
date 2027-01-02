#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator setup in temporary folders. Set GALE_REHEARSE_CORE to include the isolated restart test."""
import contextlib
import functools
import io
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import station_setup as op  # noqa: E402
import station_radio  # noqa: E402
import station_review as review  # noqa: E402

gs, sv, ri = op.gs, op.sv, op.ri
PEER = "peer/amateur/peer_5066_addresses.txt"
NODE = "identity/amateur/own_5066_address.txt"
OWN = "identity/amateur/own_address.txt"
HEAD = "name,kind,call,service\n"
ROW = "FAR,station,TESTB,amateur\n"


class Station(unittest.TestCase):
    """A station in temporary folders."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = str(self.home / "state")
        os.mkdir(self.state)
        self.files = {"appliance.conf": "station = TESTA\n", "book.csv": HEAD}
        self.live = {}
        self.commands = []
        self.address = []
        self.silent = True
        self.training = False
        self.system = Mock()
        self.screen = gs.Screen(read=lambda _: "Y", write=lambda line: None)
        for name, loc in (("GALE_DIR", "gale"), ("ETC", "etc"), ("CONF", "conf")):
            edit = patch.object(sv, name, str(self.home / loc))
            edit.start()
            self.addCleanup(edit.stop)
        edit = patch.object(sv, "api", self.api)
        edit.start()
        self.addCleanup(edit.stop)
        self.peer = Path(review.installed(PEER))
        self.peer.parent.mkdir(parents=True)

    def api(self, req):
        cmd = req["cmd"]
        self.commands.append(cmd)
        if cmd == "setup_status":
            return {"setup_needed": False, "call": "TESTA"}
        if cmd == "status":
            return {"emcon": self.silent, "training": self.training}
        if cmd == "book_list":
            return {"entries": [dict(e) for e in self.live.values()]}
        if cmd == "book_remove":
            del self.live[req["name"]]
        elif cmd == "book_import":
            row = sv.rows(req["csv"], "book.csv", sv.BOOK_COLUMNS, ("name", "service"))[0]
            self.live[row["name"]] = dict(row, source=req["source"])
            return {"imported": 1}
        elif cmd == "identity_get":
            return {"addresses": self.address}
        elif cmd == "identity_set":
            self.address = req["addresses"].split()
        elif cmd == "channels_list":
            return {"channels": []}
        else:
            self.fail(f"Unexpected station command {cmd}")
        return {"ok": True}

    def seed(self):
        old = dict(self.files, **{"book.csv": HEAD + ROW, PEER: "TESTB 0x102\n"})
        with contextlib.redirect_stdout(io.StringIO()):
            sv.tables(old, self.state)
            sv.core(old, self.state)
        self.live["LOCAL"] = dict(self.live["FAR"], name="LOCAL", source="local")
        self.commands.clear()

    def plan(self):
        return review.Review(self.files, self.state, self.api)

class Operator(Station):
    def test_delete_last_peer_and_contact_and_keep_screen_entry(self):
        self.seed()
        edit = self.plan()
        self.assertIn("Remove contact FAR (ARS)", edit.lines)
        self.assertIn("Remove ARS peer TESTB", edit.lines)
        self.assertIn("Keep station contact LOCAL", edit.lines)
        self.assertEqual(edit.apply(lambda: True), 10)
        self.assertEqual(set(self.live), {"LOCAL"})
        self.assertFalse(self.peer.exists())
        self.assertEqual(self.plan().differences, [])
        self.assertEqual(self.plan().apply(lambda: True), 0)
        self.assertEqual(self.commands.count("book_remove"), 1)

    def test_cancel_and_edited_live_row(self):
        self.seed()
        with self.assertRaises(sv.Refused):
            self.plan().apply(lambda: False)
        self.assertIn("FAR", self.live)
        self.assertTrue(self.peer.exists())
        plan = self.plan()
        self.live["FAR"].update(call="OTHER", source="local")
        with self.assertRaises(sv.Refused):
            plan.apply(lambda: True)
        self.assertFalse(self.plan().remove)
        self.assertNotIn("book_remove", self.commands)

    def test_partial_peer_removal_and_changed_peer_conflict(self):
        self.seed()
        self.files["book.csv"] += ROW
        extra = "TESTC 0x103\n"
        with contextlib.redirect_stdout(io.StringIO()):
            sv.tables({PEER: self.peer.read_text() + extra}, self.state)
        self.files[PEER] = extra
        plan = self.plan()
        self.assertIn("Remove ARS peer TESTB", plan.lines)
        self.assertIn("Keep ARS peer TESTC", plan.lines)
        self.peer.write_text("ADDED 0x109\n")
        with self.assertRaises(sv.Refused):
            plan.apply(lambda: True)
        self.assertTrue(self.plan().asks)
        self.assertEqual(self.peer.read_text(), "ADDED 0x109\n")

    def test_external_peer_is_preserved_and_no_book_is_not_empty_book(self):
        self.seed()
        del self.files["book.csv"]
        self.files[OWN] = "TESTA\n"
        self.peer.write_text("MANUAL 0x111\n")
        self.assertFalse(self.plan().remove)
        with self.assertRaises(sv.Refused):
            self.plan().apply(lambda: True)
        self.assertEqual(self.peer.read_text(), "MANUAL 0x111\n")
        self.assertIn("FAR", self.live)

    def test_screen_collision_blocks_import(self):
        self.seed()
        self.files["book.csv"] += ROW.replace("FAR", "LOCAL").replace("TESTB", "TESTC")
        with self.assertRaises(sv.Refused):
            self.plan().apply(lambda: True)
        self.assertEqual(set(self.live), {"FAR", "LOCAL"})

    def test_unrelated_service_retains_installed_peers(self):
        self.seed()
        self.files = {"appliance.conf": "station = TESTA\n"}
        self.assertFalse(self.plan().replace)
        self.plan().apply(lambda: True)
        self.assertTrue(self.peer.exists())
        self.assertEqual(set(self.live), {"FAR", "LOCAL"})

    def test_a_row_that_the_core_would_refuse_stops_apply_before_a_contact_is_removed(self):
        self.seed()
        self.files["book.csv"] = HEAD + ROW.replace("TESTB", "AB")
        plan = self.plan()
        self.assertTrue(any("messages cannot go to AB" in c for c in plan.conflicts), plan.conflicts)
        with self.assertRaisesRegex(sv.Refused, "messages cannot go to AB"):
            plan.apply(lambda: True)
        self.assertNotIn("book_remove", self.commands)
        self.assertEqual(self.live["FAR"]["call"], "TESTB")

    def test_contact_name_collision_across_services_blocks_apply(self):
        self.seed()
        self.files["book.csv"] += ROW.replace("amateur", "other")
        with self.assertRaisesRegex(sv.Refused, "contact FAR on the station is different"):
            self.plan().apply(lambda: True)
        self.assertEqual(self.live["FAR"]["service"], "amateur")

    def test_no_changes_if_silence_is_off_or_changes_during_review(self):
        self.seed()
        plan = self.plan()
        self.silent = False
        with self.assertRaises(sv.Refused):
            plan.apply(lambda: True)
        with self.assertRaisesRegex(sv.Refused, "radio silence"):
            self.plan().apply(lambda: True)
        self.assertIn("FAR", self.live)
        self.assertTrue(self.peer.exists())
        self.assertNotIn("book_remove", self.commands)

    def test_reject_duplicate_normalized_names(self):
        self.files["book.csv"] += ROW + ROW.lower()
        with self.assertRaises(sv.Refused):
            self.plan()

    def test_training_refuses_changes(self):
        self.seed()
        self.training = True
        with self.assertRaises(sv.Refused):
            self.plan().apply(lambda: True)
        self.assertNotIn("book_remove", self.commands)
        self.assertTrue(self.peer.exists())

    def test_active_address_and_node_change(self):
        self.files.update({OWN: "TESTA\n", NODE: "0x011\n"})
        with contextlib.redirect_stdout(io.StringIO()):
            sv.tables(self.files, self.state)
            sv.core(self.files, self.state)
        self.assertEqual(self.plan().differences, [])
        del self.files[OWN]
        del self.files[NODE]
        self.files[PEER] = "TESTB 0x102\n"
        edit = self.plan()
        self.assertIn("Remove the address for ARS", edit.lines)
        self.assertIn("Remove the installed ARS 5066 node address", edit.lines)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(edit.apply(lambda: True), 10)
        self.assertFalse(Path(review.installed(NODE)).exists())
        self.assertFalse(self.address)

    def test_verify_after_reboot_detects_stale_values_and_emcon(self):
        self.seed()
        self.silent = False
        problems = op.problems(self.files, self.state, self.api, lambda a: True, boot=True)
        self.assertTrue(any("Radio silence" in msg for msg in problems))
        self.assertTrue(any("removed contact" in msg for msg in problems))
        self.assertNotIn("book_remove", self.commands)
        self.assertNotIn("emcon", self.commands)
        self.silent = True
        self.plan().apply(lambda: True)
        self.assertFalse(op.problems(self.files, self.state, self.api, lambda a: True))
        self.files["core-channels.csv"] = "name,service\nTEST,amateur\n"
        self.assertIn("channel plan", " ".join(op.problems(self.files, self.state, self.api, lambda a: True)))

    def test_inactive_services_are_reported_without_writes(self):
        problems = op.problems(self.files, self.state, self.api, lambda a: False)
        self.assertEqual(len(problems), 3)
        self.assertEqual(self.commands, [])

    def test_the_check_names_two_versions_as_the_cause(self):
        run = lambda a: "--verify" not in a
        self.seed()
        self.assertIn("Installed files or services differ", " ".join(
            op.problems(self.files, self.state, self.api, run)))
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "version.cause"), "w", encoding="utf-8") as f:
            f.write("The versions do not agree. Invented.\n")
        found = op.problems(self.files, self.state, self.api, run)
        self.assertIn("The versions do not agree. Invented.", found)
        self.assertNotIn("Installed files or services differ", " ".join(found))

    def test_a_saved_draft_is_not_confirmation_even_if_it_matches_the_station(self):
        receipt = self.home / "confirmed"
        with (patch.object(op, "CONFIRMATION", receipt), patch.object(op, "problems", side_effect=lambda *_, **__: []),
              patch.object(sv, "built", return_value=(self.files, 0, [])),
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(op.verify(), 1)
            self.assertIn("Unconfirmed", output.getvalue())
            sv.write_private(receipt, sv.State.h(self.files))
            self.assertEqual(op.verify(), 0)
            self.files["book.csv"] += ROW
            self.assertEqual(op.verify(), 1)
            self.assertNotIn("FAR", receipt.read_text())

    def test_check_display_before_installing_monitor_mode(self):
        with self.assertRaisesRegex(sv.Refused, "connected monitor"):
            op.monitor_check(self.home)
        status = self.home / "card1-HDMI-A-1" / "status"
        status.parent.mkdir()
        status.write_text("disconnected\n")
        with self.assertRaisesRegex(sv.Refused, "connected monitor"):
            op.monitor_check(self.home)
        status.write_text("connected\n")
        op.monitor_check(self.home)

    def test_devices_only_inspects_inventory(self):
        radio = Mock()
        radio.by_id_ports.return_value = []
        radio.audio_cards.return_value = []
        with self.assertRaisesRegex(sv.Refused, "PTT"):
            op.devices(radio)
        radio.by_id_ports.return_value = ["/dev/serial/by-id/usb-DUAL-if00-port0",
                                          "/dev/serial/by-id/usb-DUAL-if01-port0"]
        radio.udev_props.return_value = {}
        radio.usb_twin.return_value = False
        with self.assertRaisesRegex(sv.Refused, "sound"):
            op.devices(radio)
        radio.audio_cards.return_value = ["USB"]
        self.assertEqual(len(op.devices(radio)[0]), 1)
        radio.usb_twin.return_value = True
        with self.assertRaises(sv.Refused):
            op.devices(radio)
        self.assertTrue(all(call[0] in ("usb_twin", "by_id_ports", "audio_cards", "udev_props")
                            for call in radio.mock_calls))

    def test_preflight_failure_does_not_install(self):
        args = ["--keep-desktop", "--screen", "none"]
        with patch.object(os, "geteuid", return_value=1000), patch.object(gs, "run_installer") as run:
            run.return_value = (1, "STOP: unsupported computer")
            with self.assertRaises(sv.Refused):
                op.preflight(args, False, self.screen, self.system)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ["bash", gs.INSTALL, "--dry-run", *args])

    def test_retry_uses_the_same_checks(self):
        run = Mock(side_effect=[1, 0])
        args = ["bash", gs.INSTALL, "--screen", "none"]
        self.assertEqual(op.retry(args, self.screen, run), 0)
        self.assertEqual([call.args[0] for call in run.call_args_list], [args, args])
        self.assertNotIn("--no-tests", args)
        run = Mock(return_value=1)
        self.assertEqual(op.retry(args, gs.Screen(lambda _: "N", lambda _: None), run), 1)
        run.assert_called_once()

    def test_shortcuts_and_startup_check(self):
        with patch.object(gs, "systemctl", return_value=(0, "")) as ctl:
            op.shortcuts(self.home)
            op.shortcuts(self.home)
        self.assertTrue(all(c.args[0] == "--user" and c.args[1] in ("daemon-reload", "enable")
                            for c in ctl.call_args_list))
        unit = self.home / ".config/systemd/user" / op.CHECK
        self.assertIn("--boot-check", unit.read_text())
        self.assertNotIn("gale-key", unit.read_text())
        self.assertIn("--edit", (self.home / ".local/share/applications/marscom-setup.desktop").read_text())
        self.assertEqual((self.home / ".local/bin/marscom-setup").resolve(), op.SCRIPT)

    def menu_entry(self):
        """The command of the menu entry after shortcuts() ran over the entry of an earlier version."""
        entry = self.home / ".local/share/applications/marscom-setup.desktop"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("# mARScom station setup\n[Desktop Entry]\nTerminal=true\nExec=marscom-setup --edit\n")
        with patch.object(gs, "systemctl", return_value=(0, "")):
            op.shortcuts(self.home)
        line = next(x for x in entry.read_text().splitlines() if x.startswith("Exec="))
        argv = shlex.split(line[len("Exec="):])
        self.assertEqual(argv[2:], [str(self.home / ".local/bin/marscom-setup"), "--edit"])
        return argv[:2]

    def test_the_menu_window_stays_open_until_enter(self):
        """Issue 175: at a good end, at a stop, at Ctrl+C and when the setup does not start."""
        window = self.menu_entry()
        ctrl_c = ("import signal, sys, time\nsignal.signal(signal.SIGINT, lambda *_: sys.exit(3))\n"
                  "print('up', flush=True)\ntime.sleep(30)\n")
        for status, command in ((0, ["/bin/true"]), (1, ["/bin/false"]), (127, [str(self.home / "gone")]),
                                (3, [sys.executable, "-c", ctrl_c])):
            with self.subTest(status=status):
                p = subprocess.Popen([*window, *command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, start_new_session=True)
                self.addCleanup(p.stdout.close)
                self.addCleanup(p.kill)
                if status == 3:
                    self.assertEqual(p.stdout.readline(), b"up\n")
                    os.killpg(p.pid, signal.SIGINT)
                said = b""
                while b"Press Enter to close this window." not in said:
                    line = p.stdout.readline()
                    self.assertTrue(line, said)  # it ended and did not wait
                    said += line
                with self.assertRaises(subprocess.TimeoutExpired):
                    p.wait(0.3)
                p.stdin.write(b"\n")
                p.stdin.close()
                self.assertEqual(p.wait(10), status)
                self.assertEqual(b"did not start" in said, status == 127, said)

    def test_no_transmitter_action_in_editor(self):
        editor = op.Editor(gs.Folder(str(self.home / "new")), self.screen, core=self.api)
        for _, _, action in editor.items():
            self.assertNotIn(action, (editor.ready, editor.stop_at_start, editor.test_transmitter))


SILENT_ROW = "FAR  station  TESTB"
RADIO = {"radios": [{"radio": "FT897", "driver": "yaesu", "driver_file": "ft897.json", "transmit": True,
                     "cat_port": "/dev/serial/by-id/usb-X-if00-port0", "ptt_port": "/dev/serial/by-id/usb-X-if01-port0",
                     "ptt": "rts"}]}
HEAD_RADIO = {"radios": [{"radio": "FT897", "driver": "draws-unit", "ptt": "draws-send", "transmit": True}]}


class Faults(Station):
    """The faults that a clean installation found (Alex-Pennington/mARScom#111)."""

    def setUp(self):
        super().setUp()
        self.top = str(self.home / "values")
        self.out, self.channels = [], {}
        self.screen = gs.Screen(read=lambda _: "Y", write=self.out.append)

    def api(self, req):
        if req["cmd"] == "setup_status" and getattr(self, "new", False):
            return {"setup_needed": True}
        if req["cmd"] == "keying_settings":
            return {"keying": {"ptt_line": "rts"}}
        if req["cmd"] == "channel_put":
            self.channels[req["name"]] = {k: v for k, v in req.items() if k != "cmd"}
            return {"ok": True}
        if req["cmd"] == "channels_list":
            return {"channels": list(self.channels.values())}
        return super().api(req)

    def write(self, files):
        for rel, text in files.items():
            path = Path(self.top, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def text(self):
        return "\n".join(self.out)

    def review(self, *answers):
        left, output = list(answers), io.StringIO()
        with patch("builtins.input", lambda prompt="": (print(prompt), left.pop(0))[1]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = review.main(self.top, self.state)
        self.assertEqual(left, [], output.getvalue())
        return code, output.getvalue()

    def editor(self, **parts):
        folder = gs.Folder(self.top)
        return op.Editor(folder, self.screen, core=self.api, state=self.state, **parts)

    def test_each_missing_value_at_finish_returns_to_the_list(self):
        editor = self.editor()
        missing = "select a station call, a service and a radio or No transmitter"
        self.write(self.files)
        editor.chosen = lambda: ["invented"]
        for rel in ("radios.json", "core-settings.conf"):
            editor.files = editor.folder.files()
            editor.files.pop(rel, None)
            self.out.clear()
            self.assertTrue(editor.unfinished(), rel)
            self.assertIn(missing, " ".join(self.text().split()))
        self.write({"radios.json": json.dumps(RADIO)})  # its ports are not on this computer
        editor.files = editor.folder.files()
        self.out.clear()
        with patch.object(op, "devices", return_value=([], [])):
            self.assertTrue(editor.unfinished())
        self.assertIn("USB ports are missing", " ".join(self.text().split()))

    def test_enter_at_the_radio_question_does_not_end_the_setup(self):
        self.write(self.files)
        editor = self.editor()
        editor.files.pop("radios.json", None)
        asked = []

        def choose(prompt, items, keep="", lines=None):
            asked.append(prompt)
            if len(asked) > 4:
                raise gs.Stop
            return None

        editor.screen.choose = choose
        with patch.object(editor, "call"), patch.object(editor, "add_service"), patch.object(editor, "radio"), \
                patch.object(editor, "first_book"), self.assertRaises(gs.Stop):
            editor.run()
        self.assertIn("NOT ACCEPTED", self.text())

    def radio_installed(self, table=RADIO):
        Path(sv.ETC).mkdir(parents=True, exist_ok=True)
        Path(sv.ETC, "radios.json").write_text(json.dumps(table))

    # F2

    def test_ready_is_offered_only_with_a_transmitting_radio(self):
        def offered():
            editor = self.editor()
            found = [a for _, _, a in editor.items()]
            self.assertEqual(found.count(editor.test_transmitter), found.count(editor.ready))
            return found.count(editor.ready), found.count(editor.stop_at_start)
        self.write(self.files)
        self.assertEqual(offered(), (0, 0))
        self.radio_installed()
        self.assertEqual(offered(), (0, 1), "the files name no transmitter")
        self.write({"radios.json": json.dumps(RADIO)})
        with patch.object(sv, "check", return_value=[]):
            self.assertEqual(offered(), (1, 1))
            self.radio_installed(HEAD_RADIO)
            self.assertEqual(offered(), (0, 0))

    def test_the_editor_names_its_own_command(self):
        self.assertIn("marscom-setup --edit", self.editor().again())

    # F3

    def screen_contact(self):
        self.seed()
        self.files["book.csv"] = HEAD + ROW
        self.files[PEER] = "TESTB 0x102\n"
        self.live["FAR"].update(call="TESTE", source="local")
        self.write(self.files)

    def settled(self):
        files = sv.built(self.top)[0]
        self.assertEqual(review.Review(files, self.state, self.api).differences, [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sv.core(files, self.state), 0)
        self.assertEqual(sv.read_kept(os.path.join(self.state, sv.KEPT)).keys() - {"station call"}, set())
        self.assertEqual(sv.read_text(os.path.join(self.state, review.RECEIPT)), sv.State.h(files))

    def test_keep_the_contact_of_the_station(self):
        self.screen_contact()
        code, out = self.review("1", "Y")
        self.assertEqual(code, 0, out)
        self.assertIn("TESTE", out)
        self.assertIn("TESTB  ARS", out)
        self.assertNotIn("book_remove", self.commands)
        self.assertIn("FAR,station,TESTE,amateur", sv.built(self.top)[0]["book.csv"])
        self.settled()

    def test_use_the_contact_of_the_setup(self):
        self.screen_contact()
        code, out = self.review("7", "2", "Y")
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAR", self.live)  # the next step of the installer adds the row of the setup
        with contextlib.redirect_stdout(io.StringIO()):
            sv.core(sv.built(self.top)[0], self.state)
        self.assertEqual(self.live["FAR"]["call"], "TESTB")
        self.settled()

    def test_nothing_changes_without_the_y(self):
        self.screen_contact()
        for choice in ("1", "2"):
            self.commands.clear()
            self.assertEqual(self.review(choice, "N")[0], 2)
            self.assertNotIn("book_remove", self.commands)
            self.assertEqual(self.live["FAR"]["call"], "TESTE")
            self.assertEqual(Path(self.top, "book.csv").read_text(), HEAD + ROW)

    def changed_lists(self):
        self.files.update({OWN: "TESTA\n", NODE: "0x011\n", PEER: "TESTB 0x102\n"})
        with contextlib.redirect_stdout(io.StringIO()):
            sv.tables(self.files, self.state)
            sv.core(self.files, self.state)
        self.address = ["TESTS"]
        Path(review.installed(NODE)).write_text("0x022\n")
        self.peer.write_text("TESTC 0x103\n")
        self.write(self.files)

    def test_keep_the_address_and_the_lists_of_the_station(self):
        self.changed_lists()
        code, out = self.review("1", "1", "1", "Y")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.address, self.peer.read_text()), (["TESTS"], "TESTC 0x103\n"))
        self.assertEqual(Path(self.top, PEER).read_text(), "TESTC 0x103\n")
        self.settled()

    def test_use_the_address_and_the_lists_of_the_setup(self):
        self.changed_lists()
        code, out = self.review("2", "2", "2", "Y")
        self.assertEqual(code, 10, out)
        with contextlib.redirect_stdout(io.StringIO()):
            sv.core(sv.built(self.top)[0], self.state)
        self.assertEqual((self.address, self.peer.read_text()), (["TESTA"], "TESTB 0x102\n"))
        self.assertEqual(Path(review.installed(NODE)).read_text(), "0x011\n")
        self.settled()

    # F4

    def test_the_review_covers_each_kind_of_station_file(self):
        self.assertEqual(set(review.COVER), set(sv.PLACES.values()), "a kind of station file is not in the review")
        service = json.loads((ROOT / "plans/services/amateur.json").read_text())
        service["messages"]["encryption"] = True
        samples = {"conf": ("appliance.conf", "station = TESTB\n"), "book": ("book.csv", HEAD + ROW),
                   "plan": ("core-channels.csv", "name,service\nTEST1,amateur\n"),
                   "settings": ("core-settings.conf", "ptt-line = DTR\n"),
                   "service": ("services/amateur.json", json.dumps(service)),
                   "channel": ("channels/amateur.json", '{"channels": [{"label": "TEST1"}]}'),
                   "identity": (OWN, "TESTA\n"), "address5066": (NODE, "0x101\n"), "peers": (PEER, "TESTB 0x102\n"),
                   "time": ("chrony/timesync.conf", "server time.invalid\n"), "radio": ("radios.json", json.dumps(RADIO)),
                   "tuner": ("ldg-tuner.conf", "x = 1\n"), "unused": ("core.argv", "x\n"),
                   "manual": ("network/lan.conf", "x\n")}
        self.assertEqual(set(samples), set(sv.PLACES.values()))
        self.new = True
        base = {"appliance.conf": "station = TESTA\n"}
        before = review.Review(base, self.state, self.api).lines
        self.assertIn("Set the station call  TESTA", before)
        for kind, (rel, value) in samples.items():
            with self.subTest(kind):
                self.assertEqual(sv.kind_of(rel), kind)
                self.assertNotEqual(review.Review({**base, rel: value}, self.state, self.api).lines, before)

    def test_the_review_of_a_new_station_names_the_values(self):
        self.new = True
        service = json.loads((ROOT / "plans/services/amateur.json").read_text())
        service["messages"]["encryption"] = True
        files = {"appliance.conf": "station = TESTA\n", OWN: "TESTA\n", NODE: "0x101\n",
                 "services/amateur.json": json.dumps(service), "radios.json": json.dumps(RADIO),
                 "gale-key.conf": "ptt-line = rts\naudio-card = CODEC\n"}
        lines = "\n".join(review.Review(files, self.state, self.api).lines)
        for words in ("Set the station call  TESTA", "Set address for ARS  TESTA", "Set ARS node address  0x101",
                      "encryption OFF to ON", "Install the radio  FT897: control port usb-X-if00-port0",
                      "PTT line RTS, sound card CODEC", "gives no permission to transmit"):
            self.assertIn(words, lines)
        self.assertNotIn("amateur", lines)

    # F5 and F6

    def checking(self):
        self.seed()
        self.files = {"appliance.conf": "station = TESTA\n", "book.csv": HEAD + ROW, PEER: "TESTB 0x102\n"}
        self.write(self.files)
        del self.live["LOCAL"]
        with contextlib.redirect_stdout(io.StringIO()):
            sv.core(sv.built(self.top)[0], self.state)
        for name, value in (("VALUES", Path(self.top)), ("CONFIRMATION", self.home / "ok"),
                            ("LAST_CHECK", self.home / "last")):
            edit = patch.object(op, name, value)
            edit.start()
            self.addCleanup(edit.stop)
        edit = patch.object(op, "problems", functools.partial(op.problems, run=lambda a: True, system=self.system))
        edit.start()
        self.addCleanup(edit.stop)
        sv.write_private(str(self.home / "ok"), sv.State.h(sv.built(self.top)[0]))

    def verify(self, boot=False):
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(time, "sleep"):
            code = op.verify(boot)
        return code, out.getvalue()

    def test_a_check_in_operation_is_not_a_fault(self):
        self.checking()
        self.silent = False
        code, out = self.verify()
        self.assertEqual(code, 0, out)
        self.assertIn("Radio silence (EMCON) is off", out)
        code, out = self.verify(boot=True)
        self.assertEqual(code, 1)
        self.assertIn("F11", out)

    def test_a_station_with_no_transmitter_is_not_said_to_send(self):
        """mARScom-station#182: the check names a transmitter only when one is installed."""
        self.checking()
        self.silent = False
        table = Path(sv.ETC, "radios.json")
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text(json.dumps(RADIO))
        with patch.object(op, "missing_radio", return_value=False):
            self.assertIn("The station can send.", " ".join(self.verify()[1].split()))
        table.write_text("{}\n")
        out = " ".join(self.verify()[1].split())
        self.assertIn("receives only", out)
        self.assertNotIn("can send", out)
        table.unlink()  # nothing says what is installed, and the setup files name no radio
        out = " ".join(self.verify()[1].split())
        self.assertIn("Radio silence (EMCON) is off.", out)
        self.assertNotIn("can send", out)

    def test_the_result_of_the_check_at_startup_is_shown_later(self):
        self.checking()
        self.silent = False
        self.verify(boot=True)
        self.silent = True
        code, out = self.verify()
        self.assertEqual(code, 0, out)
        self.assertIn("Check at the last start", out)
        self.assertIn("Restore EMCON", out)

    def long_lines(self, text):
        return [ln for ln in text.split("\n") if len(ln) > 80]

    def test_the_check_and_the_last_start_fit_80_columns(self):
        self.checking()
        self.silent = False
        code, out = self.verify()
        self.assertEqual((code, self.long_lines(out)), (0, []), out)
        with patch.object(op, "problems", functools.partial(op.problems.func, run=lambda a: False, system=self.system)):
            code, out = self.verify(boot=True)
            self.assertEqual((code, self.long_lines(out)), (1, []), out)
            code, out = self.verify()
        self.assertIn("Check at the last start", out)
        self.assertEqual((code, self.long_lines(out)), (1, []), out)

    def test_a_refusal_of_the_review_fits_and_has_no_file_names(self):
        self.write({"appliance.conf": "station = @@@\n"})
        code, out = self.review()
        self.assertEqual(code, 2, out)
        self.assertNotIn("appliance.conf", out)
        self.assertEqual(self.long_lines(out), [])

    def test_another_call_in_the_files_is_named_one_time(self):
        self.write({"appliance.conf": "station = TESTZ\n"})
        self.screen = gs.Screen(lambda _: "n", self.out.append)
        editor = self.editor()
        with patch.object(gs.Setup, "run", lambda s: s.call() or 0):
            self.assertEqual(editor.run(), 0)
        said = " ".join(self.text().split())
        self.assertEqual(said.count("different call") + said.count("keeps its call"), 1, self.text())

    def test_an_apply_waits_for_radio_silence(self):
        self.silent = False
        def read(prompt):
            self.out.append(prompt)
            self.silent = True
            return ""
        op.wait_silence(gs.Screen(read, self.out.append), self.api)
        self.assertIn("F11", self.text())
        self.assertNotIn("emcon", self.commands)

    def test_the_editor_opens_with_radio_silence_off(self):
        self.write(self.files)
        self.silent = False
        editor = self.editor()
        with patch.object(gs.Setup, "run", return_value=0):
            self.assertEqual(editor.run(), 0)
        self.assertIn("F11", self.text())

    # F7

    def test_a_radio_on_a_pi(self):
        files = {"radios.json": json.dumps(HEAD_RADIO)}
        op.check_radio(files, self.system)
        self.write(self.files)
        self.radio_installed(HEAD_RADIO)
        editor = self.editor()
        with patch.object(gs.Setup, "run", return_value=0):
            editor.run()
        self.assertIn("THE RADIO OF THIS STATION IS ON A RASPBERRY PI", self.text())
        editor.radio()
        self.assertIsNone(editor.radio_not_installed())
        self.assertNotIn("radios.json", editor.files)

    def test_no_false_fault_for_a_radio_on_a_pi(self):
        self.seed()
        self.files = {"appliance.conf": "station = TESTA\n", "radios.json": json.dumps(HEAD_RADIO)}
        self.radio_installed(HEAD_RADIO)
        self.write({"appliance.conf": self.files["appliance.conf"]})
        with patch.object(sv, "check", return_value=[]):
            found = op.problems(self.files, self.state, self.api, lambda a: True, folder=self.top, system=self.system)
        self.assertNotIn("The active radio differs", " ".join(found))

    # F8

    def link(self, target):
        binary = self.home / ".local/bin" / op.APP
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.unlink(missing_ok=True)
        binary.symlink_to(target)
        return binary

    def test_a_moved_release_folder(self):
        old = self.home / "old/scripts/station_setup.py"
        with patch.object(gs, "systemctl", return_value=(0, "")):
            binary = self.link(old)
            with self.assertRaises(sv.Refused):
                op.shortcuts(self.home, gs.Screen(lambda _: "N", self.out.append))
            self.assertEqual(os.readlink(binary), str(old))
            op.shortcuts(self.home, self.screen)
            self.assertEqual(binary.resolve(), op.SCRIPT)
            old.parent.mkdir(parents=True)
            old.write_text("x")
            self.link(old)
            with self.assertRaisesRegex(sv.Refused, "another release folder"):
                op.shortcuts(self.home, self.screen)
            for foreign in ("/usr/bin/true", str(self.home / "gone/tool")):
                binary = self.link(foreign)
                with self.assertRaisesRegex(sv.Refused, "another program"):
                    op.shortcuts(self.home, self.screen)
                self.assertEqual(os.readlink(binary), foreign)

    # F9

    def test_an_absent_usb_radio(self):
        self.radio_installed()
        self.system.by_id_ports.return_value = []
        self.system.audio_cards.return_value = []
        found = " ".join(op.problems(self.files, self.state, self.api, lambda a: "is-active" not in a or "--user" in a,
                                     system=self.system))
        self.assertIn("The radio is not connected", found)
        self.assertNotIn("installer", found)

    # texts

    def test_the_address_book_counts_the_station(self):
        self.seed()
        self.write({"appliance.conf": "station = TESTA\n", "book.csv": HEAD})
        values = {label: value for label, value, _ in self.editor().items()}
        self.assertEqual(values["Address book"], "0 in your setup, 2 on the station")


class PttLine(Station):
    """The PTT line has one place (mARScom-station#164): the station's value goes into the setup files."""

    write, text, editor, radio_installed = Faults.write, Faults.text, Faults.editor, Faults.radio_installed

    def setUp(self):
        super().setUp()
        self.top, self.out = str(self.home / "values"), []
        self.screen = gs.Screen(read=lambda _: "Y", write=self.out.append)
        self.line, self.channels = None, {}
        self.installed_conf = "ptt-line = rts\naudio-card = CODEC\n"
        self.files = {"appliance.conf": "station = TESTA\n", "radios.json": json.dumps(RADIO),
                      "gale-key.conf": self.installed_conf, "core-settings.conf": "ptt-line = RTS\n"}
        self.write(self.files)
        loaders = patch.object(sv, "run_loaders")  # the radio table itself is not examined here
        loaders.start()
        self.addCleanup(loaders.stop)
        self.asked = []
        self.install()  # the first installation
        self.radio_installed()
        Path(sv.ETC, "gale-key.conf").write_text(self.installed_conf)

    def api(self, req):
        if req["cmd"] == "keying_settings":
            return {"keying": {"ptt_line": self.line and self.line.lower()}}
        if req["cmd"] == "settings_set":
            self.assertEqual(req["key"], "ptt-line")
            self.line = req["value"]
            return {"ok": True}
        if req["cmd"] == "channel_put":
            self.channels[req["name"]] = {k: v for k, v in req.items() if k != "cmd"}
            return {"ok": True}
        if req["cmd"] == "channels_list":
            return {"channels": list(self.channels.values())}
        return super().api(req)

    def install(self, argv=None, choice="1"):
        """Stage 8 of the installer: the review, then the core values."""
        def answer(prompt=""):
            self.asked.append(prompt)
            return choice if prompt.startswith("Type 1 or 2") else "Y"
        out = io.StringIO()
        with patch("builtins.input", answer), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = review.main(self.top, self.state)
            if not code:
                code = sv.core(sv.built(self.top)[0], self.state)
        self.installer_text = out.getvalue()
        return code

    def finish(self, choice="1"):
        editor = self.editor(install=functools.partial(self.install, choice=choice),
                             key_conf=lambda: self.installed_conf)
        editor.unit = lambda name: {"LoadState": "loaded", "UnitFileState": "disabled"}
        editor.screen.choose = lambda prompt, items, **kw: 0
        del self.out[:]
        code = gs.Setup.finish(editor)
        return code, " ".join((self.installer_text + self.text()).split())

    def values(self):
        files = sv.built(self.top)[0]
        return [sv.key_values(files[rel], rel).get("ptt-line") for rel in ("core-settings.conf", "gale-key.conf")]

    def complete(self, result):
        code, text = result
        self.assertEqual(code, 0, text)
        self.assertIn("The installation is complete.", text)
        for words in ("are not installed", "are not in use", "keeps it", "does not install them"):
            self.assertNotIn(words, text)
        self.assertEqual(sv.read_kept(os.path.join(self.state, sv.KEPT)).keys() - {"station call"}, set())

    def test_a_line_changed_on_the_station_goes_into_the_setup_files(self):
        self.line = "DTR"
        result = self.finish()
        self.complete(result)
        self.assertIn("The PTT line on the station is different from your setup. On the station: DTR", result[1])
        self.assertEqual((self.values(), self.line), (["DTR", "dtr"], "DTR"))
        self.complete(self.finish())  # the next run has nothing to ask
        self.assertNotIn("different from your setup", self.installer_text)

    def test_the_person_can_keep_the_line_of_the_setup(self):
        self.line = "DTR"
        self.complete(self.finish(choice="2"))
        self.assertEqual((self.values(), self.line), (["RTS", "rts"], "RTS"))

    def test_the_same_line_chosen_under_radio_is_complete(self):
        self.line = "DTR"
        self.write({"core-settings.conf": "ptt-line = DTR\n", "gale-key.conf": "ptt-line = dtr\naudio-card = CODEC\n"})
        self.complete(self.finish())
        self.assertEqual(self.line, "DTR")

    def test_another_line_chosen_under_radio_is_set_and_complete(self):
        self.write({"core-settings.conf": "ptt-line = DTR\n", "gale-key.conf": "ptt-line = dtr\naudio-card = CODEC\n"})
        self.complete(self.finish())
        self.assertEqual(self.line, "DTR")

    def test_another_sound_card_is_still_not_installed(self):
        self.write({"gale-key.conf": "ptt-line = rts\naudio-card = OTHER\n"})
        code, text = self.finish()
        self.assertEqual(code, 1, text)
        self.assertIn("your radio values are not installed", text)

    def test_a_line_only_in_gale_key_conf_is_compared_with_the_installed_one(self):
        Path(self.top, "core-settings.conf").unlink()
        self.write({"gale-key.conf": "ptt-line = dtr\naudio-card = CODEC\n"})
        code, text = self.finish()
        self.assertEqual(code, 1, text)
        self.assertIn("your radio values are not installed", text)

    def check_at_startup(self):
        self.system.by_id_ports.return_value = [RADIO["radios"][0][k] for k in ("cat_port", "ptt_port")]
        self.system.audio_cards.return_value = ["CODEC"]
        with patch.object(gs.Setup, "unit", lambda editor, name: {"LoadState": "loaded"}), \
                patch.object(op, "check_radio"):
            return op.problems(sv.built(self.top)[0], self.state, self.api, run=lambda a: True, folder=self.top,
                               system=self.system)

    def test_the_startup_check_names_the_line_and_not_the_radio(self):
        self.line = "DTR"
        self.assertEqual(self.check_at_startup(),
                         ["Check PTT line in Station Setup. Review the active values and apply the corrections."])

    def test_the_startup_check_passes_after_the_setup_took_the_line(self):
        self.line = "DTR"
        self.complete(self.finish())
        self.assertEqual(self.check_at_startup(), [])


    def test_values_of_the_last_installation_are_not_said_to_be_not_installed(self):
        """Issue 171: Station Setup closed with nothing changed, after the values were installed."""
        receipt = self.home / "confirmed"
        with patch.object(op, "CONFIRMATION", receipt):
            code, text = self.finish()  # no record of an installation yet
            self.assertIn("They are saved, and not installed yet.", text)
            sv.write_private(receipt, sv.State.h(sv.built(self.top)[0]))
            for answer, installs in (("N", False), ("Y", True)):
                self.screen = gs.Screen(read=lambda _: answer, write=self.out.append)
                self.installer_text = ""
                code, text = self.finish()
                self.assertEqual(code, 0, text)
                self.assertIn("the same as at the last installation", text)
                self.assertNotIn("not installed yet", text)
                self.assertEqual("The installation is complete." in text, installs, text)
            self.screen = gs.Screen(read=lambda _: "N", write=self.out.append)
            self.installer_text = ""
            self.write({"gale-key.conf": "ptt-line = rts\naudio-card = OTHER\n"})
            self.assertIn("They are saved, and not installed yet.", self.finish()[1])
            sv.write_private(receipt, sv.State.h(sv.built(self.top)[0]))  # recorded, and the radio differs
            self.assertIn("They are saved, and not installed yet.", self.finish()[1])


FAKE_SUDO = """#!/bin/bash
# Runs the command as this user. It stops the change at command STOP_AT: "fail" ends it with an error before it runs,
# "late" after it ran, "int" sends Ctrl+C to the program that called sudo. NO_PASSWORD: the person gives none.
here=$(dirname "$0")
if [[ $1 == -v || $* == "-n true" ]]; then
    [[ $1 != -v ]] || echo asked >>"$here/asked"
    [[ ! -e $here/NO_PASSWORD ]]; exit
fi
[[ $1 != -n ]] || shift
echo "$*" >>"$here/commands"
n=$(wc -l <"$here/commands")
read -r how at 2>/dev/null <"$here/STOP_AT"
[[ $how != fail || $n != "$at" ]] || exit 1
[[ $1 == systemctl ]] || "$@" || exit
[[ $how != late || $n != "$at" ]] || exit 1
[[ $how != int || $n != "$at" ]] || { kill -INT "$PPID"; sleep 0.1; }
"""


class SudoRoot(str):
    """A test folder that the program takes for the real root: it then uses sudo, as on a station."""

    def __bool__(self):
        return False


class SoundCard(Station):
    """Station Setup changes only the sound card of an installed radio (Alex-Pennington/mARScom-station#17). The
    installed files are those that tools/radio_install.py writes, under a test root."""

    write, text, review, editor = Faults.write, Faults.text, Faults.review, Faults.editor

    def api(self, req):
        if req["cmd"] == "keying_settings":
            return {"keying": {"ptt_line": "rts"}}
        if req["cmd"] == "channels_list":
            return {"channels": []}
        return super().api(req)

    def setUp(self):
        super().setUp()
        self.top, self.out = str(self.home / "values"), []
        self.root = str(self.home / "root")
        self.card(0, "CODEC")
        self.card(1, "Device")
        self.card(2, "Mic", playback=False)
        model = ri.pick_model(ri.load_models(), "ft897d")
        table = ri.build_table(model, model["radio"], "/dev/serial/by-id/usb-X-if00-port0",
                               "/dev/serial/by-id/usb-X-if01-port0", True, False, None, "CODEC")
        a = {"home": "/home/member", "user": "member", "group": "member", "uid": 1000, "card": "CODEC",
             "audio_group": "audio", "terminal": "test", "core_port": None, "ptt_line": "rts", "ptt_port": None,
             "outbox": None}
        self.etc = self.root + ri.ETC
        self.put(self.etc + "/radios.json", ri.jdump(table).decode())
        self.put(self.etc + "/gale-key.conf", ri.render_key_conf(a).decode())
        self.unit_file = self.root + ri.UNITS + "/gale-rx.service"
        self.put(self.unit_file, ri.render_rx_unit(a).decode())
        self.record = os.path.join(self.state, "installed.record")
        self.put(self.record, f"file {'0' * 64}  {ri.UNITS}/gale-rx.service\nunit gale-rx.service enabled")
        self.put(os.path.join(self.state, "radio-side.done"), "done\n")
        self.files = {"appliance.conf": "station = TESTA\n", "radios.json": ri.jdump(table).decode(),
                      "gale-key.conf": "ptt-line = rts\naudio-card = CODEC\n", "core-settings.conf": "ptt-line = RTS\n"}
        self.write(self.files)
        for target, name, value in ((sv, "ETC", self.etc), (sv, "run_loaders", lambda *a: None),
                                    (review, "system", lambda: ri.System(self.root)),
                                    (review, "radio_host", lambda state: station_radio.Host(
                                        state, sv.REPO, root=self.root, home="/home/member", user="member"))):
            edit = patch.object(target, name, value)
            edit.start()
            self.addCleanup(edit.stop)

    def put(self, path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)

    def card(self, number, name, playback=True):
        top = Path(self.root, f"proc/asound/card{number}")
        for sub in ("pcm0c", *(("pcm0p",) if playback else ())):
            (top / sub).mkdir(parents=True)
        (top / "id").write_text(name + "\n")
        (top / "usbid").write_text("0000:0000\n")
        os.symlink(top, Path(self.root, "proc/asound", name))

    def installed(self):
        return [Path(p).read_text() for p in (self.etc + "/radios.json", self.etc + "/gale-key.conf", self.unit_file)]

    def choose_card(self, *answers):
        left = list(answers)
        self.screen = gs.Screen(lambda prompt: (self.out.append(prompt), left.pop(0))[1], self.out.append)
        editor = self.editor(system=ri.System(self.root), installed=lambda: self.installed()[0],
                             key_conf=lambda: self.installed()[1])
        editor.unit = lambda name: {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "disabled"}
        row = [action for label, _, action in editor.items() if label == "Radio sound card"]
        self.assertEqual(len(row), 1)
        row[0]()
        self.assertEqual(left, [], self.text())
        return editor

    def number(self, name):
        return str(1 + ["CODEC", "Device", "Mic"].index(name))

    def sudo(self):
        """The program changes the files with sudo, a stand-in in a folder of its own."""
        folder = self.home / "sudo"
        folder.mkdir()
        self.put(folder / "sudo", FAKE_SUDO)
        (folder / "sudo").chmod(0o755)
        for edit in (patch.dict(os.environ, PATH=f"{folder}:{os.environ['PATH']}"),
                     patch.object(review, "radio_host", lambda state: station_radio.Host(
                         state, sv.REPO, root=SudoRoot(self.root), home="/home/member", user="member"))):
            edit.start()
            self.addCleanup(edit.stop)
        return folder

    def cards(self):
        """The card that each of the three installed files names."""
        table, key, unit = self.installed()
        return [json.loads(table)["patchConnectionsTable"][0]["patchPortB"].split(":")[1],
                sv.key_values(key, "gale-key.conf")["audio-card"],
                *{ln.split("=")[-1] for ln in unit.split("\n") if "GALE_RX_AUDIO_CARD=" in ln}]

    def verify_finds_it(self):
        """install.sh --verify: its own check of what is not in use, or a record that differs from the unit."""
        with contextlib.redirect_stdout(io.StringIO()):
            return sv.main(["not-in-use", self.state]) == 1 or not self.recorded()

    def recorded(self):
        return sv.hashlib.sha256(self.installed()[2].encode()).hexdigest() in Path(self.record).read_text()

    def stop_and_repair(self, how):
        """Stop the change at each command, then install again: the first run never says that all is well while the
        files disagree, and the second brings each of them to the new card."""
        folder = self.sudo()
        before, commands = self.installed(), folder / "commands"
        self.put(self.record, Path(self.record).read_text().replace(
            "0" * 64, sv.hashlib.sha256(before[2].encode()).hexdigest()))
        record = Path(self.record).read_text()
        self.choose_card(self.number("Device"), "Y")
        code, out = self.review("Y")
        self.assertEqual((code, self.cards()), (0, ["Device"] * 3), out)
        steps = commands.read_text().splitlines()
        self.assertIn("systemctl daemon-reload", steps)
        for at in range(1, len(steps) + 1):
            with self.subTest(how=how, step=steps[at - 1]):
                for path, text in zip((self.etc + "/radios.json", self.etc + "/gale-key.conf", self.unit_file), before):
                    self.put(path, text)
                self.put(self.record, record)
                self.put(commands, "")
                self.put(folder / "STOP_AT", f"{how} {at}\n")
                first, text = self.review("Y")
                found = self.verify_finds_it()
                self.put(folder / "STOP_AT", "\n")
                code, out = self.review("Y")
                self.assertEqual((code, self.cards()), (0, ["Device"] * 3), out)
                self.assertNotEqual(first, 0, text)
                self.assertTrue(found)
                said = " ".join(text.split())
                self.assertIn("The change of the sound card is not complete.", said)
                self.assertIn("finish and install again. Until then do not transmit", said)
                self.assertNotIn("was not changed", said)
                self.assertTrue(self.recorded())
                self.assertFalse(self.verify_finds_it())
        last = [s for s in steps if s.startswith("install ")][-1]
        self.assertTrue(last.endswith("gale-key.conf"), steps)
        self.assertGreater(steps.index(last), steps.index("systemctl daemon-reload"))

    def test_a_command_that_fails_at_each_step_and_a_second_try(self):
        self.stop_and_repair("fail")

    def test_a_command_that_ran_and_failed_at_each_step_and_a_second_try(self):
        self.stop_and_repair("late")

    def test_control_c_at_each_step_and_a_second_try(self):
        self.stop_and_repair("int")

    def stopped_change(self, at=3):
        folder = self.sudo()
        self.choose_card(self.number("Device"), "Y")
        self.put(folder / "STOP_AT", f"late {at}\n")  # the radio table is written, and no other file
        code, out = self.review("Y")
        self.assertEqual((code, self.cards()), (2, ["Device", "CODEC", "CODEC"]), out)
        self.put(folder / "STOP_AT", "\n")

    def test_the_earlier_card_again_after_a_change_that_stopped(self):
        before = self.installed()
        self.stopped_change()
        self.write(self.files)
        code, out = self.review("Y")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.installed(), before)
        self.assertFalse(sv.main(["not-in-use", self.state]))

    def test_a_third_card_set_by_hand_is_refused(self):
        for stopped in (False, True):
            if stopped:
                self.write(self.files)
                self.stopped_change()
            else:
                self.choose_card(self.number("Device"), "Y")
            start = self.installed()
            for n, path in enumerate((self.etc + "/radios.json", self.etc + "/gale-key.conf", self.unit_file)):
                with self.subTest(stopped=stopped, path=os.path.basename(path)):
                    self.put(path, start[n].replace("CODEC", "Third").replace("Device", "Third"))
                    before = self.installed()
                    code, out = self.review()
                    self.assertEqual(code, 2, out)
                    self.assertIn("by hand", out)
                    self.assertEqual(self.installed(), before)
                    self.put(path, start[n])

    def test_the_password_is_asked_before_the_first_change(self):
        folder = self.sudo()
        self.put(folder / "NO_PASSWORD", "")
        with contextlib.redirect_stdout(io.StringIO()):
            old = dict(self.files, **{"book.csv": HEAD + ROW})
            sv.core(old, self.state)
        self.address = ["TESTA1"]  # given on the station; the setup has none, so the apply would clear it
        self.write({"book.csv": HEAD, OWN: "TESTA\n"})
        self.choose_card(self.number("Device"), "Y")
        before, live = self.installed(), dict(self.live)
        self.assertEqual(set(live), {"FAR"})
        self.commands.clear()
        code, out = self.review("2", "Y")
        self.assertEqual(code, 2, out)
        self.assertEqual((self.live, self.address, self.installed()), (live, ["TESTA1"], before))
        self.assertEqual({"book_remove", "identity_set"} & set(self.commands), set())
        self.assertIn("needs your password. Nothing was changed.", " ".join(out.split()))
        self.assertIn("asked", (folder / "asked").read_text())
        self.assertIsNone(sv.open_card_change(self.state))
        code, out = self.review("1", "Y")  # the station's address goes into the setup files: not before the password
        self.assertEqual(code, 2, out)
        self.assertEqual(Path(self.top, OWN).read_text(), "TESTA\n")
        os.unlink(folder / "NO_PASSWORD")
        code, out = self.review("2", "Y")
        self.assertIn(code, (0, 10), out)  # 10: the message core must restart for the address
        self.assertEqual((self.live, self.cards()), ({}, ["Device"] * 3), out)

    def steps_named(self, text):
        said = " ".join(text.split())
        for words in ("DO NOT TRANSMIT ON THE AIR", "transmit level", "RADIO screen", gs.TEST_TX, "must pass"):
            self.assertIn(words, said)
        self.assertEqual([ln for ln in text.split("\n") if len(ln) > 80], [])

    def finish(self, install):
        editor = self.editor(system=ri.System(self.root), installed=lambda: self.installed()[0],
                             key_conf=lambda: self.installed()[1], install=install)
        editor.unit = lambda name: {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "disabled"}
        editor.screen.choose = lambda prompt, items, **kw: 0
        del self.out[:]
        try:
            return editor.finish()
        finally:
            self.said = self.text()

    def test_the_review_and_the_end_name_the_steps_before_the_air(self):
        self.choose_card(self.number("Device"), "Y")
        reviews = []

        def install(argv):
            code, out = self.review("Y")
            reviews.append(out)
            return code
        self.assertEqual(self.finish(install), 0, self.text())
        self.steps_named(reviews[0][:reviews[0].index("Type Y to apply")])
        self.steps_named(self.said)
        self.finish(install)  # no change of the card: no word of it
        self.assertNotIn("DO NOT TRANSMIT ON THE AIR", self.said)

    def test_the_end_names_the_steps_also_after_control_c_in_a_later_stage(self):
        self.choose_card(self.number("Device"), "Y")

        def install(argv):
            self.review("Y")
            raise gs.Interrupted
        with self.assertRaises(gs.Interrupted):
            self.finish(install)
        self.steps_named(self.said)

    def test_the_end_says_that_the_change_is_not_complete(self):
        self.stopped_change()
        self.assertNotEqual(self.finish(lambda argv: 1), 0)
        said = " ".join(self.said.split())
        self.assertIn("The change of the sound card is not complete.", said)
        self.assertNotIn("The radio now uses", said)
        found = op.problems(sv.built(self.top)[0], self.state, self.api, folder=self.top, system=ri.System(self.root),
                            run=lambda argv: "--verify" not in argv or not self.verify_finds_it())
        self.assertIn("not complete", " ".join(found))

    def rows_offered(self):
        return [label for label, _, _ in self.editor(installed=lambda: self.installed()[0]).items()]

    def test_not_offered_for_a_radio_on_a_raspberry_pi(self):
        self.put(self.etc + "/radios.json", json.dumps(HEAD_RADIO))
        self.assertNotIn("Radio sound card", self.rows_offered())
        self.write({"radios.json": json.dumps(HEAD_RADIO)})
        with patch.object(sv, "check", return_value=[]):
            self.assertNotIn("Radio sound card", self.rows_offered())

    def test_not_offered_with_no_transmitter(self):
        self.write({"radios.json": "{}\n"})
        os.unlink(Path(self.top, "gale-key.conf"))
        os.unlink(Path(self.top, "core-settings.conf"))
        self.assertNotIn("Radio sound card", self.rows_offered())  # the files name none
        self.put(self.etc + "/radios.json", "{}\n")
        self.assertNotIn("Radio sound card", self.rows_offered())  # and none is installed

    def test_offered_only_for_a_radio_that_the_installer_installed(self):
        def offered():
            return "Radio sound card" in self.rows_offered()
        self.assertTrue(offered())
        os.unlink(os.path.join(self.state, "radio-side.done"))
        self.assertFalse(offered())

    def test_only_the_card_changes_after_the_y_of_the_installation(self):
        before = self.installed()
        editor = self.choose_card(self.number("Device"), "Y")
        self.assertIn("Sound card: CODEC -> Device", self.text())
        self.assertEqual(self.installed(), before)  # saved in the values only
        self.assertIsNotNone(editor.radio_not_installed())
        code, out = self.review("Y")
        self.assertEqual(code, 0, out)
        self.assertIn("Change the sound card of the radio: CODEC to Device", out)
        self.assertLess(out.index("Change the sound card"), out.index("Type Y to apply"))
        table, key, unit = self.installed()
        self.assertEqual([json.loads(table)["patchConnectionsTable"][0]["patchPortB"]], ["audio:Device"])
        self.assertEqual(key, before[1].replace("audio-card = CODEC", "audio-card = Device"))
        self.assertEqual(unit, before[2].replace("=CODEC\n", "=Device\n").replace("asound/CODEC/", "asound/Device/"))
        self.assertIsNone(editor.radio_not_installed())
        self.assertIn(sv.hashlib.sha256(unit.encode()).hexdigest(), Path(self.record).read_text())

    def test_without_the_y_the_installed_files_stay(self):
        before = self.installed()
        self.choose_card(self.number("Device"), "Y")
        code, out = self.review("N")
        self.assertEqual(code, 2, out)
        self.assertEqual(self.installed(), before)

    def test_a_card_that_cannot_record_and_play_is_refused_with_the_remedy(self):
        before = self.files
        self.choose_card(self.number("Mic"), "")
        self.assertIn("NOT ACCEPTED", self.text())
        self.assertIn("record and play", self.text())
        self.assertIn("WHAT TO DO:", self.text())
        self.assertEqual(gs.Folder(self.top).files()["gale-key.conf"], before["gale-key.conf"])

    def test_a_card_that_is_gone_at_the_installation_is_refused(self):
        before = self.installed()
        self.choose_card(self.number("Device"), "Y")
        os.unlink(Path(self.root, "proc/asound/Device"))
        code, out = self.review()
        self.assertEqual(code, 2, out)
        self.assertIn("is not connected", out)
        self.assertEqual(self.installed(), before)

    def test_a_controller_unit_that_a_person_changed_is_kept(self):
        self.put(self.unit_file, self.installed()[2] + "# mine\n")
        before = self.installed()
        self.choose_card(self.number("Device"), "Y")
        code, out = self.review()
        self.assertEqual(code, 2, out)
        self.assertIn("by hand", out)
        self.assertEqual(self.installed(), before)


class TransmitTestEnd(Station):
    """Issue 171: what the setup says after a good transmit test."""

    write, editor = Faults.write, Faults.editor

    def setUp(self):
        super().setUp()
        self.top, self.out = str(self.home / "values"), []
        self.screen = gs.Screen(read=lambda _: "Y", write=self.out.append)
        self.write(self.files)

    def said(self, first_on_air):
        def rows(_io):
            if first_on_air is None:
                raise s0.Refused("the steps cannot be read")
            return {"first_on_air": {"ok": first_on_air}}
        s0 = SimpleNamespace(**{n: type(n, (Exception,), {}) for n in
                                ("Refused", "Failed", "Driver", "Interrupted", "PttUnconfirmed")})
        bench = SimpleNamespace(s0=s0, bench=lambda *_: None, ptt_line=lambda *_: None, rows=rows)
        editor = self.editor()
        editor.bench_tools = lambda: (bench, None, lambda: {"service": "amateur"})
        editor.not_ready_to_test = lambda *_: None
        del self.out[:]
        editor.test_transmitter()
        text = " ".join(" ".join(self.out).split())
        self.assertIn("THE TRANSMIT TEST IS DONE.", text)
        return text

    def test_first_on_air_is_not_done(self):
        text = self.said(False)
        self.assertIn("Do FIRST ON AIR.", text)
        self.assertIn("counts for one hour", text)

    def test_first_on_air_is_done(self):
        text = self.said(True)
        self.assertIn("FIRST ON AIR is done already.", text)
        for words in ("Do FIRST ON AIR", "one hour", "bench key"):
            self.assertNotIn(words, text)

    def test_the_steps_cannot_be_read(self):
        text = self.said(None)
        self.assertIn("It shows the next step.", text)
        self.assertNotIn("Do FIRST ON AIR", text)


class Names(Station):
    """One contact name two times, and other saved values that must not end the editor at its start."""

    TWICE = HEAD + ROW + "far,station,TESTC,amateur\n"

    def setUp(self):
        super().setUp()
        self.top = str(self.home / "values")
        self.out = []
        self.seed()

    def write(self, files):
        for rel, text in files.items():
            path = Path(self.top, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def editor(self, *answers):
        left = list(answers)

        def read(prompt):
            self.out.append(prompt)
            if not left:
                raise EOFError
            return left.pop(0)

        screen = gs.Screen(read, self.out.append)
        return op.Editor(gs.Folder(self.top), screen, core=self.api, state=self.state), left

    def api(self, req):
        if req["cmd"] == "channels_list":
            return {"channels": []}
        return super().api(req)

    def test_the_editor_opens_and_the_address_book_corrects_it(self):
        self.write({"appliance.conf": "station = TESTA\n", "book.csv": self.TWICE, "radios.json": "{}\n",
                    "services/amateur.json": (ROOT / "plans/services/amateur.json").read_text()})
        # finish: refused, back to the list. Then Address book (9), Remove (2), the second row (2), no change.
        probe, _ = self.editor()
        book = str([a == probe.book for _, _, a in probe.items()].index(True) + 1)
        editor, left = self.editor("", book, "2", "2", "", "stop")
        with self.assertRaises(gs.Stop):
            editor.run()
        text = "\n".join(self.out)
        self.assertEqual(left, [], text)
        self.assertIn("a name two times: FAR.", text)
        self.assertEqual(text.count("a name two times: FAR."), 2)  # at the start and at the finish
        self.assertEqual(Path(self.top, "book.csv").read_text(), HEAD + ROW)

    def test_the_check_names_the_cause(self):
        files = {"appliance.conf": "station = TESTA\n", "book.csv": self.TWICE, PEER: "TESTB 0x102\n"}
        found = " ".join(op.problems(files, self.state, self.api, lambda a: True))
        self.assertIn("has a name two times: FAR. Open Station Setup", found)
        at_start = " ".join(op.problems(files, self.state, self.api, lambda a: True, boot=True))
        self.assertIn("has a name two times. Open Station Setup", at_start)
        self.assertNotIn("FAR", at_start)

    def test_a_new_service_with_an_address_does_not_end_the_editor(self):
        def api(req):
            if req["cmd"] == "identity_get" and req["service"] == "added":
                raise sv.Refused("the message core refused the call identity_get")
            return self.api(req)

        files = {"appliance.conf": "station = TESTA\n", "identity/added/own_address.txt": "TESTA\n"}
        lines = review.Review(files, self.state, api).lines
        self.assertIn("Set address for added  TESTA", lines)
        table = Path(sv.ETC, "services", "added.json")  # an installed service that does not answer is a fault
        table.parent.mkdir(parents=True)
        table.write_text("{}")
        with self.assertRaises(sv.Refused):
            review.Review(files, self.state, api)


class CtrlC(unittest.TestCase):
    """A real SIGINT to a real process group: the installer's stop work runs to its end."""

    PARENT = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
              "import guided_setup as gs\n"
              "try:\n    sys.exit(gs.run_install(['bash', sys.argv[3], sys.argv[4]]))\n"
              "except KeyboardInterrupt:\n    sys.exit(130)\n")
    # The installer: after Ctrl-C it needs 1.5 s, as for its lock check, then it ends with 130.
    CHILD = ("trap 'trap \"\" INT; sleep 1.5; echo checked >\"$1\"; exit 130' INT\n"
             "echo ready\nwhile :; do sleep 0.1; done\n")

    def stop(self, times):
        with tempfile.TemporaryDirectory() as tmp:
            child, done = Path(tmp, "install.sh"), Path(tmp, "done")
            child.write_text(self.CHILD)
            with subprocess.Popen([sys.executable, "-IB", "-c", self.PARENT, str(ROOT / "scripts"), str(ROOT / "tools"),
                                   str(child), str(done)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  start_new_session=True) as parent:
                self.assertEqual(parent.stdout.readline(), "ready\n")
                for _ in range(times):
                    os.killpg(parent.pid, signal.SIGINT)
                    time.sleep(0.5)
                out = parent.communicate(timeout=20)[0]
            self.assertTrue(done.exists(), "the installer was killed before the end of its stop work: " + out)
            self.assertEqual((parent.returncode, out), (130, ""))

    def test_one_control_c(self):
        self.stop(1)

    def test_a_second_control_c(self):
        self.stop(2)

    def test_no_further_advice_after_a_stopped_installer(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(sys, "argv", ["marscom-setup"]), \
                patch.object(op, "operate", side_effect=gs.Interrupted):
            self.assertEqual(op.main(), 130)
        self.assertEqual(out.getvalue(), "")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(os.environ.get("GALE_REHEARSE_CORE"), "set GALE_REHEARSE_CORE to a built message core")
class Restart(unittest.TestCase):
    @contextlib.contextmanager
    def station(self):
        cmd = [self.binary, "--db-dir", str(self.home / "db"), "--api-port", str(sv.API_PORT),
               "--web-port", str(free_port()), "--link", "appa", "--appa-port", str(free_port()),
               "--gale-dir", sv.GALE_DIR, "--services-dir", str(ROOT / "plans/services"), "--services-unlocked"]
        with subprocess.Popen(cmd, cwd=self.home, env={**os.environ, "HOME": str(self.home)},
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as core:
            try:
                for _ in range(100):
                    self.assertIsNone(core.poll(), "the test core stopped")
                    try:
                        sv.api({"cmd": "setup_status"})
                        break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail("the test core did not start")
                yield
            finally:
                core.terminate()
                try:
                    core.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    core.kill()

    def test_last_peer_and_contact_after_restart(self):
        self.binary = str(Path(os.environ["GALE_REHEARSE_CORE"]).resolve())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for subdir in ("state", "db", "gale"):
            (self.home / subdir).mkdir()
        state = str(self.home / "state")
        folder = gs.Folder(str(self.home / "operator"))
        folder.lock()
        self.addCleanup(folder.close)

        def apply():
            files = sv.built(folder.top)[0]
            edit = review.Review(files, state, sv.api)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIn(edit.apply(lambda: True), (0, 10))
                self.assertEqual(sv.core(files, state), 0)

        with patch.multiple(sv, GALE_DIR=str(self.home / "gale"), CONF=str(self.home / "appliance.conf"),
                            ETC=str(self.home / "etc"), API_PORT=free_port()):
            folder.save({"appliance.conf": "station = TESTA\n", "book.csv": HEAD + ROW, PEER: "TESTB 0x102\n"})
            with self.station():
                apply()
                self.assertTrue(Path(review.installed(PEER)).is_file())
                self.assertIn("FAR", review.live_book(sv.api))
                sv.api({"cmd": "book_put", "name": "LOCAL", "kind": "station", "service": "amateur", "call": "TESTX"})
                answers = iter(["2", "1", "", "2", "1", ""])
                setup = gs.Setup(folder, gs.Screen(lambda _: next(answers), lambda _: None))
                setup.book()
                setup.peers("amateur")
                apply()
            with self.station():
                self.assertTrue(sv.api({"cmd": "status"})["emcon"])
                self.assertEqual(set(review.live_book(sv.api)), {"LOCAL"})
                self.assertFalse(Path(review.installed(PEER)).exists())


if __name__ == "__main__":
    unittest.main()
