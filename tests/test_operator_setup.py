#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator setup in temporary folders. Set GALE_REHEARSE_CORE to include the isolated restart test."""
import contextlib
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import station_setup as op  # noqa: E402
import station_review as review  # noqa: E402

gs, sv = op.gs, op.sv
PEER = "peer/amateur/peer_5066_addresses.txt"
NODE = "identity/amateur/own_5066_address.txt"
OWN = "identity/amateur/own_address.txt"
HEAD = "name,kind,call,service\n"
ROW = "FAR,station,TESTB,amateur\n"


class Operator(unittest.TestCase):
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

    def test_delete_last_peer_and_contact_and_keep_screen_entry(self):
        self.seed()
        edit = self.plan()
        self.assertIn("Remove contact FAR (amateur)", edit.lines)
        self.assertIn("Remove amateur peer TESTB", edit.lines)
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
        self.assertIn("Remove amateur peer TESTB", plan.lines)
        self.assertIn("Keep amateur peer TESTC", plan.lines)
        self.peer.write_text("ADDED 0x109\n")
        with self.assertRaises(sv.Refused):
            plan.apply(lambda: True)
        self.assertTrue(self.plan().conflicts)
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

    def test_contact_name_collision_across_services_blocks_apply(self):
        self.seed()
        self.files["book.csv"] += ROW.replace("amateur", "other")
        with self.assertRaisesRegex(sv.Refused, "another name"):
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
        self.assertIn("Remove the address for amateur", edit.lines)
        self.assertIn("Remove the installed amateur 5066 node address", edit.lines)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(edit.apply(lambda: True), 10)
        self.assertFalse(Path(review.installed(NODE)).exists())
        self.assertFalse(self.address)

    def test_verify_after_reboot_detects_stale_values_and_emcon(self):
        self.seed()
        self.silent = False
        problems = op.problems(self.files, self.state, self.api, lambda a: True)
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

    def test_a_saved_draft_is_not_confirmation_even_if_it_matches_the_station(self):
        receipt = self.home / "confirmed"
        with (patch.object(op, "CONFIRMATION", receipt), patch.object(op, "problems", side_effect=lambda *_: []),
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
        with patch.object(os, "geteuid", return_value=1000), patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, "STOP: unsupported computer")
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

    def test_no_transmitter_action_in_editor(self):
        editor = op.Editor(gs.Folder(str(self.home / "new")), self.screen, core=self.api)
        for _, _, action in editor.items():
            self.assertNotIn(action, (editor.ready, editor.stop_at_start))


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
