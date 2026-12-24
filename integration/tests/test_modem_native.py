# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the modem project's Appendix C checks, file bench and conformance runner tests as a unit. The last two want
the build layout of the modem's build.sh, so link the suite's two builds into it. No radio."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUILD = Path(os.environ.get("GALE_TEST_BUILD") or ROOT / "build")
MODEM = ROOT / "local/modem-build/bin"


class ModemNative(unittest.TestCase):
    def setUp(self):
        # The runner tests compare resolved paths. The harness's scratch is a /proc alias.
        tmp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        for folder, source, names in (("dsp", BUILD, ("appc_rx", "appc_tx")),
                                      ("bM/bin", MODEM, ("m110_lan", "m110a_rx", "m110d_rx", "m110d_tx",
                                                         "modem_tx_wav"))):
            (self.work / folder).mkdir(parents=True)
            for name in names:
                (self.work / folder / name).symlink_to(source / name)

    def test_appendix_c(self):
        for case in ("--quick", "--post-eom"):
            with self.subTest(case=case):
                subprocess.run([BUILD / "appc_test", case], check=True)

    def test_air_preflight(self):
        subprocess.run([sys.executable, "-I", ROOT / "tests/air_preflight.py", self.work], check=True)

    def test_conformance_runner(self):
        subprocess.run([sys.executable, "-I", ROOT / "tests/conformance_runner_checks.py"], check=True,
                       env=dict(os.environ, CONF_BUILD=str(self.work), TMPDIR=str(self.work)))


if __name__ == "__main__":
    unittest.main()
