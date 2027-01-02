# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/sdr_input.py: the SDR input from the radio table's receive-only ale-scan row."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
import sdr_input  # noqa: E402

SCANNER = {"radio": "rsp2", "driver": "ale-scan", "receive": True, "transmit": False}
KEYED = {"radio": "ft897d", "driver": "gale-rx", "receive": True, "transmit": True}


class SdrInput(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.d.cleanup)
        self.path = os.path.join(self.d.name, "radios.json")

    def table(self, *rows):
        with open(self.path, "w") as f:
            json.dump({"version": 1, "radios": list(rows)}, f)

    def run_main(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = sdr_input.main(["--table", self.path])
        return rc, out.getvalue(), err.getvalue()

    def test_the_row_s_letter(self):
        for letter in ("H", "A", "B", "C"):
            self.table(KEYED, dict(SCANNER, sdrInput=letter))
            self.assertEqual(self.run_main(), (0, letter + "\n", ""))

    def test_no_column_no_row_or_no_table_is_the_model_s_default(self):
        self.table(KEYED, SCANNER)
        self.assertEqual(self.run_main(), (0, "", ""))
        self.table(KEYED)
        self.assertEqual(self.run_main(), (0, "", ""))
        os.unlink(self.path)
        self.assertEqual(self.run_main(), (0, "", ""))

    def test_the_keyed_radio_s_column_is_not_the_sdr_s(self):
        self.table(dict(KEYED, sdrInput="B"), SCANNER)
        self.assertEqual(self.run_main(), (0, "", ""))

    def test_a_bad_letter_two_scanners_or_a_bad_table_refuse(self):
        for rows in ((dict(SCANNER, sdrInput="Z"),), (dict(SCANNER, sdrInput="a"),),
                     (dict(SCANNER, sdrInput=1),), (SCANNER, dict(SCANNER, radio="rsp3"))):
            self.table(*rows)
            rc, out, err = self.run_main()
            self.assertEqual((rc, out), (2, ""), rows)
            self.assertTrue(err.startswith("sdr_input: "), err)
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(self.run_main()[0], 2)


class ImageScanner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        (self.local / "plans").mkdir(parents=True)
        (self.local / "plans/scan.plan").touch()
        (self.root / "tools").mkdir()
        shutil.copy(Path(REPO) / "tools/sdr_input.py", self.root / "tools")
        launcher = Path(REPO) / "image/mkosi.extra/opt/greybeard-ale/libexec/ale-scan-launch"
        self.launcher = launcher.read_text().replace("G=/opt/greybeard-ale", f"G={shlex.quote(tmp.name)}")
        self.launcher = self.launcher.replace("L=/var/lib/gale/local", f"L={shlex.quote(str(self.local))}")

    def run_launcher(self, row):
        table = self.root / "radios.json"
        table.write_text(json.dumps({"radios": [row]}))
        # Stub the image OS and scanner boundaries. The launcher and parser run as shipped.
        shims = """
ldd() { echo 'libsdrplay_api.so.3 => /image/lib'; }
systemctl() { return 0; }
systemd-notify() { return 0; }
chown() { return 0; }
sleep() { return 0; }
setpriv() { printf '%s\n' "$@" > "$L/scanner.args"; return 0; }
"""
        return subprocess.run(["bash", "-c", shims + self.launcher],
                              env=dict(os.environ, GREYBEARD_RADIO_TABLE=str(table)),
                              capture_output=True, text=True, timeout=5)

    def test_image_passes_only_the_configured_input(self):
        for row, expected in ((dict(SCANNER, sdrInput="C"), ["--antenna", "C"]), (SCANNER, [])):
            with self.subTest(expected=expected):
                self.assertEqual(self.run_launcher(row).returncode, 0)
                args = (self.local / "scanner.args").read_text().splitlines()
                actual = args[args.index("--antenna"):][:2] if "--antenna" in args else []
                self.assertEqual(actual, expected)

    def test_image_refuses_invalid_input_before_scanning(self):
        result = self.run_launcher(dict(SCANNER, sdrInput="Z"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("the radio table's SDR input", result.stderr)
        self.assertFalse((self.local / "scanner.args").exists())

    def test_image_stages_the_shared_parser(self):
        script = (Path(REPO) / "scripts/build_image.sh").read_text()
        loop = re.search(r'^ +for t in ((?:[^\n]*\\\n)*[^\n]*); do\n\s+echo "\$t"\n +done > "\$PLAN/tools"', script, re.M)
        self.assertIsNotNone(loop, "the loop that installs tools/ into the image was not found")
        self.assertIn("sdr_input.py", loop.group(1).replace("\\\n", " ").split())


if __name__ == "__main__":
    unittest.main()
