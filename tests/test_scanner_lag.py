#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Drive the real scanner on replay audio and read the scheduler's lag file."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from gale_rx import defer_reason


@unittest.skipUnless(os.environ.get("GALE_ALE_SCAN"), "build ale-scan and set GALE_ALE_SCAN")
class ScannerLag(unittest.TestCase):
    def test_replay_publishes_fresh_lag(self):
        fixtures = Path(__file__).resolve().parent / "fixtures/harness/plans/drill"
        plan = fixtures / "plan"
        words = [line.split() for line in plan.read_text().splitlines() if line.strip()]
        center = next(row[1] for row in words if row[0] == "window")
        rate = int(next(row[1] for row in words if row[0] == "rate"))
        with tempfile.TemporaryDirectory(prefix="scanner-lag-") as directory:
            root = Path(directory)
            data = root / "air.cs16"
            with data.open("wb") as stream:
                stream.truncate(rate * 6 * 4)
            lag = root / "lag.json"
            result = subprocess.run([os.environ["GALE_ALE_SCAN"], "--plan", plan, "--replay", f"{center}={data}",
                                     "--cycles", "1", "--no-wwv", "--wwv-dir", root / "wwv", "--lag-file", lag],
                                    cwd=root,
                                    capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(lag.read_text())
            self.assertGreaterEqual(record["lag_s"], 0)
            self.assertLess(abs(time.time() - record["t"]), 10)

            busy_plan = root / "busy.plan"
            busy_plan.write_text("\n".join("dwell 5" if line.startswith("dwell ") else line
                                            for line in plan.read_text().splitlines()) + "\n")
            conf = {"scanner-lag-file": lag, "defer-lag-s": "0.25"}
            with subprocess.Popen(
                [os.environ["GALE_ALE_SCAN"], "--plan", busy_plan, "--replay", f"{center}={data}",
                 "--replay-live", "--cycles", "1", "--no-wwv", "--wwv-dir", root / "wwv", "--lag-file", lag,
                 "--local-pace", "0.25"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=root,
            ) as scanner:
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and scanner.poll() is None:
                        reason, detail = defer_reason(conf)
                        if reason == "scanner-lag":
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("scheduler never observed scanner backlog above its threshold")
                    self.assertGreater(detail["lag_s"], float(conf["defer-lag-s"]))
                    self.assertEqual(scanner.wait(timeout=25), 0)
                finally:
                    if scanner.poll() is None:
                        scanner.kill()


if __name__ == "__main__":
    unittest.main()
