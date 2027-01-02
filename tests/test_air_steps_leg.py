"""tools/air_steps_leg.py: choice 6's bench key, PTT line and first on-air step, on a stand-in station.

  python3 -I tests/test_air_steps_leg.py

No station. The bench, PTT-line and first on-air step tests that ran on test_step0_keyed.py's BenchIO (a hand-made
message core) are removed (Alex, 2027-01-02: no test may depend on a fake core). What stays is the leg's source rules.
"""
import json
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)

import air_steps_leg as al  # noqa: E402


class Saga(unittest.TestCase):
    def test_each_station_over_ssh_a_head_not_run_and_the_exit(self):
        seen = []

        def ssh(argv, **kw):
            seen.append(argv)
            st = argv[5]
            if st == "har":
                return subprocess.CompletedProcess(argv, al.NOT_APPLICABLE, "not run: not on the 857Draws unit\n", "")
            return subprocess.CompletedProcess(argv, 0, "the bench key and first on-air step: exit 0: done\n", "")
        lines = []
        rc = al.run(side=lambda st, out: al.on_station(st, run=ssh, out=out), out=lines.append)
        self.assertEqual(rc, 0, lines)
        self.assertEqual([a[-1] for a in seen], ["cd ~/greybeard-ale && python3 -I tools/air_steps_leg.py station"] * 2)
        self.assertIn("har: not run: the steps do not apply there", lines)
        self.assertIn("PASS gangleri: the bench key, the PTT line and the first on-air step", lines)

    def test_a_failing_station_fails_and_none_applying_fails(self):
        lines = []
        self.assertEqual(al.run(side=lambda st, out: 1 if st == "gangleri" else al.NOT_APPLICABLE, out=lines.append), 1)
        self.assertEqual(al.run(side=lambda st, out: al.NOT_APPLICABLE, out=lines.append), 1)
        self.assertIn("FAIL the steps applied on no station: nothing was walked", lines)
        self.assertEqual(al.run(side=lambda st, out: 3 if st == "gangleri" else al.NOT_APPLICABLE, out=lines.append), 3)


if __name__ == "__main__":
    unittest.main()
