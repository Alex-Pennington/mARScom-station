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
import station_review as review  # noqa: E402

gs, sv = op.gs, op.sv
PEER = "peer/amateur/peer_5066_addresses.txt"
NODE = "identity/amateur/own_5066_address.txt"
OWN = "identity/amateur/own_address.txt"
HEAD = "name,kind,call,service\n"
ROW = "FAR,station,TESTB,amateur\n"


SILENT_ROW = "FAR  station  TESTB"
RADIO = {"radios": [{"radio": "FT897", "driver": "yaesu", "driver_file": "ft897.json", "transmit": True,
                     "cat_port": "/dev/serial/by-id/usb-X-if00-port0", "ptt_port": "/dev/serial/by-id/usb-X-if01-port0",
                     "ptt": "rts"}]}
HEAD_RADIO = {"radios": [{"radio": "FT897", "driver": "draws-unit", "ptt": "draws-send", "transmit": True}]}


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
