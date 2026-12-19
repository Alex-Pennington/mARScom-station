#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/install_dev_modem.sh: saga's dev gale-tx, with no unit written.

  python3 -I tests/test_install_dev_modem.py

Each run has HOME set to a new directory under the repo's .tmp/, a fake systemctl and loginctl
first on PATH (they record their arguments and change nothing), and no modem tree
(M110A_REPO points nowhere, in place of third_party/m110-modem), so nothing is built and nothing
outside .tmp/ is written.
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRIPT = os.path.join(REPO, "scripts", "install_dev_modem.sh")
TMP = os.path.join(REPO, ".tmp")
FAKE = "#!/bin/sh\necho \"$(basename \"$0\") $*\" >> \"$HOME/calls\"\n"


class DevModem(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.home = tempfile.mkdtemp(prefix="install_dev_modem.", dir=TMP)
        fakebin = os.path.join(self.home, "fakebin")
        os.makedirs(fakebin)
        for name in ("systemctl", "loginctl"):
            with open(os.path.join(fakebin, name), "w") as fh:
                fh.write(FAKE)
            os.chmod(os.path.join(fakebin, name), 0o755)
        self.env = dict(os.environ, HOME=self.home, PATH=fakebin + os.pathsep + os.environ["PATH"],
                        M110A_REPO=os.path.join(self.home, "no-modem"))
        self.lib = os.path.join(self.home, ".local", "lib", "greybeard-ale")

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def run_script(self, *args):
        return subprocess.run(["bash", SCRIPT, *args], capture_output=True, text=True, env=self.env, timeout=120)

    def test_installs_gale_tx_and_its_link(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.lib, "gale_tx.py"), "rb") as a, \
                open(os.path.join(REPO, "tools", "gale_tx.py"), "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertEqual(os.readlink(os.path.join(self.home, ".local", "bin", "gale-tx")),
                         os.path.join(self.lib, "gale_tx.py"))
        self.assertIn("no modem tree", r.stdout)

    def test_writes_no_unit_and_starts_nothing(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "calls")))
        self.assertEqual(sorted(os.listdir(self.lib)), ["gale_tx.py"])

    def test_refusals_change_nothing(self):
        for args in (["--gangleri"], ["--bogus"], ["extra"]):
            r = self.run_script(*args)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "calls")))

    def test_help(self):
        r = self.run_script("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("scripts/install_dev_modem.sh", r.stdout)
        self.assertNotIn("archive", r.stdout)


if __name__ == "__main__":
    unittest.main()
