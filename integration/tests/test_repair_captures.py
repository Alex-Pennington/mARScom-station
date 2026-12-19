#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/repair_captures.py finishes unclosed captures (issue #6).

  python3 -I tests/test_repair_captures.py [-v]

Off-air, under the repo's .tmp/. The captures folder holds one capture the engine closed and
one it left open (empty 44-byte header, no sidecar), as an engine stop did before #6.
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent

RATE = 8000
OLD = 1_700_000_000  # mtime well past the 10-minute idle limit


def write_capture(d, name, secs, closed):
    samples = struct.pack(f"<{int(secs * RATE)}h", *([1000, -1000] * int(secs * RATE / 2)))
    p = d / f"{name}.wav"
    if closed:
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(samples)
        (d / f"{name}.json").write_text(json.dumps({"utc_start_unix": 1.0, "seconds": secs, "trigger": "data"}) + "\n")
        os.utime(d / f"{name}.json", (OLD, OLD))
    else:
        p.write_bytes(b"\0" * 44 + samples)
    os.utime(p, (OLD, OLD))


class RepairCaptures(unittest.TestCase):
    def setUp(self):
        # Under the repo's .tmp/, never the system temp directory.
        (HERE.parent / ".tmp").mkdir(exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="repair.", dir=HERE.parent / ".tmp"))
        self.caps = self.tmp / "captures"
        self.caps.mkdir()
        write_capture(self.caps, "20261121T190000Z_5000.0kHz", 3, closed=True)
        write_capture(self.caps, "20261121T200000Z_5000.0kHz", 4, closed=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unclosed_capture_is_repaired(self):
        self.repair()
        with wave.open(str(self.caps / "20261121T200000Z_5000.0kHz.wav")) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()),
                             (1, 2, RATE, 4 * RATE))
        side = json.loads((self.caps / "20261121T200000Z_5000.0kHz.json").read_text())
        self.assertTrue(side["repaired"])
        self.assertEqual(side["trigger"], "unclosed")
        self.assertEqual(side["seconds"], 4.0)

    def test_dry_run_changes_nothing(self):
        before = {p.name: (p.read_bytes(), p.stat().st_mtime) for p in self.caps.iterdir()}
        subprocess.run([sys.executable, "-I", str(HERE.parent / "tools" / "repair_captures.py"), str(self.caps),
                        "--dry-run"], capture_output=True, text=True, check=True)
        after = {p.name: (p.read_bytes(), p.stat().st_mtime) for p in self.caps.iterdir()}
        self.assertEqual(before, after)

    def test_repair_keeps_mtime(self):
        out = subprocess.run([sys.executable, "-I", str(HERE.parent / "tools" / "repair_captures.py"), str(self.caps)],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("repaired 1 unclosed capture", out)
        for ext in (".wav", ".json"):
            self.assertEqual((self.caps / f"20261121T200000Z_5000.0kHz{ext}").stat().st_mtime, OLD)

    # --- entries that are not a regular capture -------------------------------------------

    def repair(self):
        r = subprocess.run([sys.executable, "-I", str(HERE.parent / "tools" / "repair_captures.py"), str(self.caps)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def unclosed_elsewhere(self, name):
        """An unclosed capture outside captures/, for a symlink to point at."""
        d = self.tmp / "elsewhere"
        d.mkdir(exist_ok=True)
        write_capture(d, name, 2, closed=False)
        return d / f"{name}.wav"

    def test_dangling_symlink_skipped_and_the_rest_repaired(self):
        link = self.caps / "20261121T180000Z_5000.0kHz.wav"
        link.symlink_to(self.tmp / "no-such.wav")
        self.repair()
        self.assertTrue(link.is_symlink(), "the link is left where it is")
        self.assertFalse((self.tmp / "no-such.wav").exists(), "nothing created through the link")
        self.assertFalse((self.caps / "20261121T180000Z_5000.0kHz.json").exists())
        self.assertTrue((self.caps / "20261121T200000Z_5000.0kHz.json").exists(),
                        "the unclosed capture beside it is still repaired")

    def test_dangling_symlink_counted_in_summary(self):
        (self.caps / "20261121T180000Z_5000.0kHz.wav").symlink_to(self.tmp / "no-such.wav")
        out = self.repair()
        self.assertEqual(out.splitlines(), ["repaired 1 unclosed capture(s)", "skipped 1 symlink(s), 0 failed"])

    def test_live_symlink_target_left_byte_identical(self):
        target = self.unclosed_elsewhere("20261121T170000Z_5000.0kHz")
        before = (target.read_bytes(), target.stat().st_mtime)
        (self.caps / "20261121T170000Z_5000.0kHz.wav").symlink_to(target)
        out = self.repair()
        self.assertEqual(out.splitlines(), ["repaired 1 unclosed capture(s)", "skipped 1 symlink(s), 0 failed"])
        self.assertEqual((target.read_bytes(), target.stat().st_mtime), before)
        self.assertFalse((self.caps / "20261121T170000Z_5000.0kHz.json").exists())
        self.assertFalse(target.with_suffix(".json").exists())

    def test_dry_run_counts_a_symlink_too(self):
        (self.caps / "20261121T180000Z_5000.0kHz.wav").symlink_to(self.tmp / "no-such.wav")
        out = subprocess.run([sys.executable, "-I", str(HERE.parent / "tools" / "repair_captures.py"), str(self.caps),
                              "--dry-run"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.splitlines()[-2:], ["would repair 1 unclosed capture(s)", "skipped 1 symlink(s), 0 failed"])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_unreadable_file_reported_and_the_rest_repaired(self):
        bad = self.caps / "20261121T160000Z_5000.0kHz.wav"   # sorts first: the run must go on past it
        write_capture(self.caps, "20261121T160000Z_5000.0kHz", 2, closed=False)
        before = bad.read_bytes()
        bad.chmod(0)
        try:
            out = self.repair()
        finally:
            bad.chmod(0o644)
        self.assertEqual(out.splitlines(), ["failed 20261121T160000Z_5000.0kHz.wav: PermissionError",
                                            "repaired 1 unclosed capture(s)", "skipped 0 symlink(s), 1 failed"])
        self.assertEqual(bad.read_bytes(), before)
        self.assertFalse((self.caps / "20261121T160000Z_5000.0kHz.json").exists())
        self.assertTrue((self.caps / "20261121T200000Z_5000.0kHz.json").exists())

    def test_dotfile_ignored(self):
        write_capture(self.caps, ".20261121T150000Z_5000.0kHz", 2, closed=False)
        before = (self.caps / ".20261121T150000Z_5000.0kHz.wav").read_bytes()
        out = self.repair()
        self.assertEqual(out.splitlines(), ["repaired 1 unclosed capture(s)", "skipped 0 symlink(s), 0 failed"])
        self.assertEqual((self.caps / ".20261121T150000Z_5000.0kHz.wav").read_bytes(), before)
        self.assertFalse((self.caps / ".20261121T150000Z_5000.0kHz.json").exists())

    def test_symlinked_sidecar_is_never_written_through(self):
        # A dangling link where the sidecar goes: the capture counts as closed, and nothing is
        # created at the link's target.
        (self.caps / "20261121T200000Z_5000.0kHz.json").symlink_to(self.tmp / "made.json")
        before = (self.caps / "20261121T200000Z_5000.0kHz.wav").read_bytes()
        out = self.repair()
        self.assertEqual(out.splitlines(), ["repaired 0 unclosed capture(s)", "skipped 0 symlink(s), 0 failed"])
        self.assertFalse((self.tmp / "made.json").exists())
        self.assertEqual((self.caps / "20261121T200000Z_5000.0kHz.wav").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
