#!/usr/bin/python3 -I
"""Tests of draws-setfreq's authorised channel list (exit 8), with no Pi and no radio.

    TMPDIR=<scratch> python3 -I -B tests/chanlist-test.py

On the list: the change goes ahead. Off the list, a missing list, an unreadable list, a list
with a line that does not parse, an empty list, a list over 64 KiB: exit 8 before the transmit
lock, the PTT read or rigctld, with no frequency in the message. Every dial here is made up.
"""

import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SETFREQ = os.path.join(os.path.dirname(HERE), "bin", "draws-setfreq")
ON, OFF = 7_123_450, 7_123_460


class ChannelList(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="chanlist.")
        self.list = os.path.join(self.d, "channels")
        self.station = os.path.join(self.d, "station.env")
        self.pinlog = os.path.join(self.d, "pinctrl.log")
        with open(self.station, "w") as f:
            f.write("DRAWS_PORT=left\nPTT_GPIO_LEFT=12\nPTT_GPIO_RIGHT=23\n")
        self.pinctrl = os.path.join(self.d, "fake-pinctrl")
        with open(self.pinctrl, "w") as f:
            f.write(f'#!/bin/bash\necho "$*" >> {self.pinlog}\n'
                    'printf "%2d: op dl pd | lo // GPIO%d = output\\n" "$2" "$2"\n')
        os.chmod(self.pinctrl, 0o755)

    def tearDown(self):
        for f in os.listdir(self.d):
            p = os.path.join(self.d, f)
            os.chmod(p, 0o600)
            os.unlink(p)
        os.rmdir(self.d)

    def write(self, text, mode=0o644):
        with open(self.list, "w") as f:
            f.write(text)
        os.chmod(self.list, mode)

    def run_setfreq(self, hz, dry=True):
        env = dict(os.environ, DRAWS_CHANNELS=self.list, DRAWS_ENV=self.station,
                   DRAWS_LOCK=os.path.join(self.d, "tx.lock"), DRAWS_PINCTRL=self.pinctrl,
                   DRAWS_DRY_RUN="1" if dry else "0", DRAWS_RIGCTLD_PORT="1",
                   DRAWS_READBACK_WAIT="0")
        p = subprocess.run([sys.executable, "-I", "-B", SETFREQ, str(hz)], env=env,
                           capture_output=True, text=True, timeout=20)
        return p.returncode, p.stdout, p.stderr

    def refused(self, hz, why):
        rc, out, err = self.run_setfreq(hz, dry=False)
        self.assertEqual(rc, 8, err)
        self.assertEqual(out, "")
        self.assertIn(why, err)
        self.assertNotIn(str(hz), err)                     # no frequency in the message
        self.assertFalse(os.path.exists(os.path.join(self.d, "tx.lock")), "took the lock")
        self.assertFalse(os.path.exists(self.pinlog), "read the PTT line")

    def test_on_the_list_goes_ahead(self):
        self.write(f"# made from the channel table\n\n{ON} TEST1 test-svc\n{OFF + 990} TEST2 test-svc\n")
        rc, out, err = self.run_setfreq(ON)
        self.assertEqual(rc, 0, err)
        self.assertIn(f"<- F {ON}", out)

    def test_on_the_list_then_rigctld(self):
        # Past the list, the next guard is rigctld: nothing listens on port 1, so exit 1.
        self.write(f"{ON} TEST1 test-svc\n")
        rc, _, err = self.run_setfreq(ON, dry=False)
        self.assertEqual(rc, 1, err)
        self.assertIn("rigctld is not answering", err)

    def test_off_the_list(self):
        self.write(f"{ON} TEST1 test-svc\n")
        self.refused(OFF, "not on the authorised channel list")

    def test_missing_list(self):
        self.refused(ON, "missing or unreadable")

    def test_unreadable_list(self):
        if os.geteuid() == 0:
            self.skipTest("root reads a mode 000 file")
        self.write(f"{ON} TEST1 test-svc\n", mode=0o000)
        self.refused(ON, "missing or unreadable")

    def test_a_directory_is_not_a_list(self):
        os.mkdir(self.list)
        try:
            self.refused(ON, "missing or unreadable")
        finally:
            os.rmdir(self.list)

    def test_a_bad_line_refuses_the_whole_list(self):
        for bad in (f"{ON} TEST1\n", f"{ON}.0 TEST1 s\n", f"x{ON} TEST1 s\n", f"{ON} A B C\n",
                    f"{ON} TEST1 s\n\xff\n"):
            with self.subTest(bad=bad):
                self.write(f"{ON} TEST1 test-svc\n" + bad)
                self.refused(ON, "missing or unreadable")

    def test_empty_list_refuses_everything(self):
        self.write("# no channels\n")
        self.refused(ON, "not on the authorised channel list")

    def test_oversized_list(self):
        self.write(f"{ON} TEST1 test-svc\n" + "#" * 70000 + "\n")
        self.refused(ON, "missing or unreadable")

    def test_near_is_not_on(self):
        self.write(f"{ON} TEST1 test-svc\n")
        self.refused(ON + 10, "not on the authorised channel list")
        self.refused(ON - 10, "not on the authorised channel list")


if __name__ == "__main__":
    unittest.main(verbosity=2)
