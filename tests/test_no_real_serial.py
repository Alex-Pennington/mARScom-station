#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build check: no device's serial number is written in this repo. The SCU-17's CP2105 serial
is the station's own: the installers take it as an option and keep it in a 0600 file, and no
profile, document or test carries one.

It looks at every place a serial is written (the --scu17-serial option, the scu17-serial
setting, an ID_SERIAL_SHORT match, a CP2105 by-id name, "on Gangleri it is ...") in every
tracked text file. A value there that is shaped like a device serial (eight of A-Z and 0-9,
with a letter and a digit) must be one of PLACEHOLDERS. A failure names the file and line,
never the value.

  python3 -I -m unittest discover -s tests -p test_no_real_serial.py
"""
import os
import re
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLACEHOLDERS = {"TEST0000", "FAKE1234", "ABCD1234"}  # the serial of no device
SUFFIXES = (".md", ".py", ".sh", ".rules", ".txt", ".json", ".conf", ".lua", ".ts", ".tsx", ".cpp", ".h")
PLACES = [re.compile(p) for p in (
    r"--scu17-serial[ =]+`?([A-Za-z0-9]+)",
    r"scu17-serial\s*=\s*`?([A-Za-z0-9]+)",
    r"ID_SERIAL_SHORT\}?`?\s*(?:[!=]=)?\s*\\?\"?([A-Za-z0-9]+)",
    r"CP2105[A-Za-z0-9_]*_([A-Za-z0-9]+)-if0[01]",
    r"on Gangleri it is `([A-Za-z0-9]+)`",
)]


def serial_shaped(v):
    return bool(re.fullmatch(r"[A-Z0-9]{8}", v)) and any(c.isdigit() for c in v) and any(c.isalpha() for c in v)


def tracked():
    p = subprocess.run(["git", "-C", REPO, "ls-files", "-z"], capture_output=True)
    if p.returncode != 0:
        return None
    return [f for f in p.stdout.decode().split("\0") if f.endswith(SUFFIXES)]


class NoRealSerial(unittest.TestCase):
    def test_the_check_knows_a_serial_when_it_sees_one(self):
        # The example is put together here, so that no line of this file holds a value shaped
        # like a serial where a serial is written: this file is tracked, and the check below
        # reads it like any other.
        example = "AB12" + "CD34"
        self.assertTrue(serial_shaped(example))
        for v in ("SERIAL", "SER", "XXXXXXXX", "12345678", "ab12cd34", "TEST00001"):
            self.assertFalse(serial_shaped(v), v)
        for text in ("--scu17-serial %s", "scu17-serial = %s", 'ENV{ID_SERIAL_SHORT}!="%s"',
                     "`ID_SERIAL_SHORT` %s", "usb-Silicon_Labs_CP2105_Dual_X_%s-if00-port0",
                     "on Gangleri it is `%s`"):
            text %= example
            self.assertTrue(any(m.group(1) == example for p in PLACES for m in p.finditer(text)), text)
        self.assertNotIn(example, PLACEHOLDERS)

    def test_this_file_passes_its_own_check(self):
        """The check was written while this file was not yet tracked, so it never read itself."""
        with open(__file__, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        found = [n for n, line in enumerate(lines, 1)
                 if any(serial_shaped(m.group(1)) and m.group(1) not in PLACEHOLDERS
                        for p in PLACES for m in p.finditer(line))]
        self.assertEqual(found, [])

    def test_no_tracked_file_holds_a_device_s_serial(self):
        files = tracked()
        if files is None:
            self.skipTest("not a git checkout: nothing says which files are the repo's")
        found = []
        for f in files:
            try:
                with open(os.path.join(REPO, f), encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                continue
            for n, line in enumerate(lines, 1):
                if any(serial_shaped(m.group(1)) and m.group(1) not in PLACEHOLDERS
                       for p in PLACES for m in p.finditer(line)):
                    found.append("%s:%d" % (f, n))
        self.assertEqual(found, [], "a value shaped like a device's serial, where a serial is written")


if __name__ == "__main__":
    unittest.main()
