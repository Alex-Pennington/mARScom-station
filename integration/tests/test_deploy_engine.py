#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/deploy_engine.sh --dry-run: munin's engine as the overflow engine only. Its
captures go to a directory of their own (local/overflow), so the history in local/captures
is never sent over the link; results go back (--return-files); its words go nowhere; it runs
at nice 19 with idle I/O; ale-lqa and ale-health.timer are stopped and disabled there.
Touches no host (the dry run writes what it would do). Builds ale-engine in build/.

  python3 -I tests/test_deploy_engine.py
"""
import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")


class DryRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(TMP, exist_ok=True)
        cls.d = tempfile.mkdtemp(prefix="deploy_engine.", dir=TMP)
        r = subprocess.run(["bash", os.path.join(REPO, "scripts", "deploy_engine.sh"), "--dry-run", cls.d, "--no-modems"],
                           capture_output=True, text=True, timeout=900)
        assert r.returncode == 0, r.stderr
        with open(os.path.join(cls.d, "units", "ale-engine.service")) as f:
            cls.unit = f.read()
        with open(os.path.join(cls.d, "remote.sh")) as f:
            cls.remote = f.read()

    def test_overflow_captures_apart_from_the_history(self):
        self.assertIn("--captures %h/greybeard-ale/local/overflow ", self.unit)
        self.assertNotIn("local/captures", self.unit)

    def test_results_back_words_nowhere(self):
        self.assertIn("--tag remote --return-files", self.unit)
        self.assertIn("> /dev/null'", self.unit)
        self.assertNotIn("words.jsonl", self.unit)

    def test_priority(self):
        self.assertIn("Nice=19\n", self.unit)
        self.assertIn("IOSchedulingClass=idle\n", self.unit)

    def test_no_records_on_munin(self):
        self.assertEqual(sorted(os.listdir(os.path.join(self.d, "units"))), ["ale-engine.service"])
        self.assertIn("disable --now ale-lqa.service ale-health.timer", self.remote)


if __name__ == "__main__":
    unittest.main()
