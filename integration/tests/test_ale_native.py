# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the link project's native ALE receive checks as a unit. The harness passes a test no arguments, and the
timing check needs its two programs named. No radio."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path(os.environ.get("GALE_TEST_BUILD") or ROOT / "build")


class AleNative(unittest.TestCase):
    def test_goertzel_tones(self):
        subprocess.run([BUILD / "ale_goertzel_test"], check=True)

    def test_ale_rx_timing(self):
        subprocess.run([sys.executable, "-I", ROOT / "tests/ale_rx_timing_test.py",
                        BUILD / "make_ale_wav", BUILD / "ale-rx"], check=True)


if __name__ == "__main__":
    unittest.main()
