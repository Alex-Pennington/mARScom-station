"""tools/wwv_hold.py: choice 6's hold of WWV blocks off on a station's scanner, and its release.

  python3 -I tests/test_wwv_hold.py

No station: the checkout is a temporary directory, systemctl is a fake script that records its arguments, and the
scanner's socket is a fake that answers the state the test sets.
"""
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import fresh_station as fs  # noqa: E402
import wwv_hold as wh  # noqa: E402


class WwvHold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wwvh.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.co = os.path.join(self.tmp, "co")
        os.makedirs(os.path.join(self.co, "local", "scan"))
        self.log = os.path.join(self.tmp, "systemctl.log")
        self.sysctl = os.path.join(self.tmp, "systemctl")
        self.write_sysctl(0)
        self.sock = os.path.join(self.tmp, "s.sock")
        self.state = "scan"
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(self.sock)
        srv.listen(4)
        self.addCleanup(srv.close)

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                with c:
                    c.recv(64)
                    c.sendall(json.dumps({"ok": True, "state": self.state}).encode() + b"\n")
        server = threading.Thread(target=serve, daemon=True)
        server.start()
        # Cleanups run in reverse order. Wake accept and finish serving before
        # close lets the next test reuse this listener's file descriptor.
        self.addCleanup(server.join)
        self.addCleanup(srv.shutdown, socket.SHUT_RDWR)

    def write_sysctl(self, rc):
        with open(self.sysctl, "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s"\nexit %d\n' % (self.log, rc))
        os.chmod(self.sysctl, os.stat(self.sysctl).st_mode | stat.S_IXUSR)

    def off(self):
        return os.path.join(self.co, "local", "scan", "wwv-off")

    def go(self, verb, wait=2):
        return wh.run(verb, self.co, [self.sysctl], self.sock, wait)

    def restarts(self):
        try:
            with open(self.log) as fh:
                return fh.read().splitlines()
        except FileNotFoundError:
            return []

    def test_status_reads_the_switch_and_the_scanner_and_changes_nothing(self):
        """tools/station_read.py's WWV read (choice 6 finding 6): read only, no restart."""
        self.assertEqual(self.go("status"), (0, "wwv-off none; defer-once no; scanner scan"))
        self.go("hold")
        n = len(self.restarts())
        self.assertEqual(self.go("status"), (0, "wwv-off held; defer-once no; scanner scan"))
        with open(self.off(), "w") as fh:
            fh.write("an operator's\n")
        self.assertEqual(self.go("status")[1], "wwv-off other; defer-once no; scanner scan")
        self.assertEqual(len(self.restarts()), n, "status restarts nothing")

    def test_hold_writes_the_scanners_off_file_and_restarts_it(self):
        rc, line = self.go("hold")
        self.assertEqual(rc, 0, line)
        with open(self.off()) as fh:
            self.assertEqual(fh.read(), wh.HOLD_TEXT)
        self.assertEqual(self.restarts(), ["--user restart ale-scan.service"])
        self.assertIn("WWV held off", line)

    def test_a_scanner_still_in_a_block_after_the_restart_fails_the_hold(self):
        self.state = "wwv"
        rc, line = self.go("hold", wait=1)
        self.assertEqual(rc, 1)
        self.assertIn("reads state wwv, not scan", line)

    def test_release_takes_the_file_away_and_restarts_past_the_opening_block(self):
        self.go("hold")
        rc, line = self.go("release")
        self.assertEqual(rc, 0, line)
        self.assertFalse(os.path.exists(self.off()))
        with open(os.path.join(self.co, "local", "scan", "wwv-defer-once")) as fh:
            self.assertEqual(fh.read(), "%d\n" % wh.WWV_DEFER_MINS)
        self.assertEqual(len(self.restarts()), 2)

    def test_an_operators_wwv_off_file_is_not_touched_by_either(self):
        with open(self.off(), "w") as fh:
            fh.write("off, by hand\n")
        for verb in ("hold", "release"):
            rc, line = self.go(verb)
            self.assertEqual(rc, 0, line)
            with open(self.off()) as fh:
                self.assertEqual(fh.read(), "off, by hand\n")
        self.assertEqual(self.restarts(), [], "no restart for a file that is not ours")

    def test_release_with_no_hold_does_nothing(self):
        rc, line = self.go("release")
        self.assertEqual(rc, 0, line)
        self.assertEqual(self.restarts(), [])

    def test_an_operators_file_is_not_reported_as_held_without_reading_the_scanner(self):
        """#203 item 8: "WWV off already" read nothing of the scanner and exited 0."""
        with open(self.off(), "w") as fh:
            fh.write("off, by hand\n")
        self.state = "wwv"
        rc, line = self.go("hold", wait=1)
        self.assertEqual(rc, 1, line)
        self.assertIn("reads state wwv", line)
        self.state = "scan"
        rc, line = self.go("hold")
        self.assertEqual(rc, 0, line)
        self.assertIn("scanner reads state scan", line)

    def test_a_release_with_nothing_to_release_reads_the_scanner_and_says_so(self):
        rc, line = self.go("release")
        self.assertEqual(rc, 0, line)
        self.assertIn("the scanner reads state scan", line)
        os.unlink(self.sock)   # nothing answers
        rc, line = self.go("release")
        self.assertEqual(rc, 1, line)
        self.assertIn("scanner cannot be read", line)

    def test_a_restart_that_fails_fails_the_step(self):
        self.write_sysctl(1)
        rc, line = self.go("hold")
        self.assertEqual(rc, 1)
        self.assertIn("did not restart", line)

    def test_the_launcher_holds_on_every_start_while_the_file_is_there(self):
        """The hold survives any step that restarts the scanner: the launcher reads the file at every start."""
        with open(os.path.join(EXAMPLE, "scripts", "ale_scan_gangleri.sh")) as fh:
            text = fh.read()
        self.assertIn('if [ -f "$SCANDIR/wwv-off" ]; then\n  WWV+=(--no-wwv)', text)

    def test_fresh_station_takes_the_same_text_as_its_own(self):
        self.assertEqual(fs.WWV_HOLD_TEXT, wh.HOLD_TEXT)
        self.assertEqual(fs.WWV_OFF, wh.WWV_OFF)
        self.assertEqual(fs.WWV_DEFER_ONCE, wh.WWV_DEFER_ONCE)


if __name__ == "__main__":
    unittest.main()
