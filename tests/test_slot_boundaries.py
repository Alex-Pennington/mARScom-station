# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the station's schedule boundary against the link slot parser."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

root = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and Path(sys.argv[1]).is_dir() else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "tools"))
import scan_set


class Schedule(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        # scan_set returns resolved paths (under_station), and TMPDIR can be a /proc/PID/fd alias.
        self.root = Path(scratch.name).resolve()
        self.plan = self.root / "schedule"
        self.now = int(datetime(2025, 1, 6, tzinfo=timezone.utc).timestamp())

    def slot(self, when):
        return scan_set.slot_now(self.plan, self.root, when)

    def test_week_rollover(self):
        self.plan.write_text("SUN 2359 last RX\nMON 0000 first ALE\n")
        self.assertEqual(self.slot(self.now - 1), (str(self.root / "last"), "RX", self.now))
        self.assertEqual(self.slot(self.now), (str(self.root / "first"), "ALE", self.now + 604740))

    def test_refuse_missing_invalid_and_escaping_plans(self):
        with self.assertRaises(scan_set.ScanError):
            self.slot(self.now)
        for entry in ("", "not a slot", "MON 0000 ../outside RX", "MON 0000 /outside RX"):
            self.plan.write_text(entry)
            with self.subTest(entry=entry), self.assertRaises(scan_set.ScanError):
                self.slot(self.now)


if __name__ == "__main__":
    unittest.main()
