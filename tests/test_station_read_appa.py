# SPDX-License-Identifier: GPL-3.0-or-later
"""station#121 item 2: station_read's ARQ transmitter check. The check's own command (APPA_SCRIPT: the
gale-rx.conf read and the kernel's socket table, ss) runs on this host in place of the station's ssh; a
listening socket of this test stands where gale-appa-tx listens. Nothing connects to it."""
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
import station_read  # noqa: E402


class AppaTx(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(subprocess.run, ["rm", "-rf", self.home])
        self.conf_dir = os.path.join(self.home, ".local/share/greybeard-ale/private/rx-sched")
        os.makedirs(self.conf_dir)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()

    def conf(self, text):
        with open(os.path.join(self.conf_dir, "gale-rx.conf"), "w") as f:
            f.write(text)

    def on_here(self, station, cmd, timeout=station_read.ASK_S):
        self.assertEqual(station, "station-a")
        p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ, HOME=self.home))
        return p.returncode, p.stdout

    def read(self):
        with mock.patch.object(station_read, "on", self.on_here):
            a = station_read.appa_tx("station-a")
        return a, station_read.appa_line(a)

    def test_radio_air_and_nothing_listening_is_a_fault(self):
        self.conf(f"s5066-air = radio\nappa-tx = 127.0.0.1:{self.port}\n")
        a, line = self.read()
        self.assertEqual(a, ("radio", str(self.port), False))
        self.assertEqual(line, (f"nothing listens on port {self.port} (s5066-air = radio)", True))

    def test_radio_air_and_the_transmitter_listening_is_fine(self):
        self.conf(f"# a comment\ns5066-air = none\nappa-tx = 127.0.0.1:{self.port}  # its port\ns5066-air = radio\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.port))
            s.listen(1)
            a, line = self.read()
        self.assertEqual(a, ("radio", str(self.port), True))
        self.assertEqual(line, (f"listens on port {self.port}", False))

    def test_no_radio_air_needs_no_transmitter(self):
        self.conf(f"appa-tx = 127.0.0.1:{self.port}\n")
        a, line = self.read()
        self.assertEqual(a, ("", str(self.port), False))
        self.assertEqual(line, ("not used (s5066-air is not radio)", False))

    def test_default_port_and_a_station_that_cannot_be_asked(self):
        self.conf("s5066-air = radio\n")
        self.assertEqual(self.read()[0][:2], ("radio", "3400"))
        with mock.patch.object(station_read, "on", return_value=(255, "no answer within 6 s")):
            a = station_read.appa_tx("station-a")
        self.assertIsNone(a)
        self.assertEqual(station_read.appa_line(a), ("cannot be asked", True))

    def test_the_whole_read_says_not_ready(self):
        """Through read_station: the other checks of the read answer as a ready station would (patched), and
        this check's own command runs here. Nothing listens with s5066-air = radio: the read is NOT ready."""
        self.conf(f"s5066-air = radio\nappa-tx = 127.0.0.1:{self.port}\n")
        ok = {u: "active" for u in station_read.UNITS_UP + station_read.UNITS_SEEN}
        with mock.patch.object(station_read, "on", self.on_here), \
                mock.patch.object(station_read, "eng", return_value=(0, "")), \
                mock.patch.object(station_read, "busy", return_value=(0, [])), \
                mock.patch.object(station_read, "units", return_value=ok), \
                mock.patch.object(station_read, "probe", return_value={"ok": True, "marker": None}), \
                mock.patch.object(station_read, "record_state", return_value=False), \
                mock.patch.object(station_read, "checkout", return_value=("0" * 40, [])), \
                mock.patch.object(station_read, "wwv", return_value="scanner scan"):
            lines, verdict, bad = station_read.read_station("station-a", False, None, "0" * 40)
        self.assertEqual((verdict, bad), (1, ["ARQ transmitter (gale-appa-tx)"]))
        self.assertIn(f"station-a: ARQ transmitter (gale-appa-tx): nothing listens on port {self.port} "
                      "(s5066-air = radio)  <- not as a run needs", lines)


if __name__ == "__main__":
    unittest.main()
