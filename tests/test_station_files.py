"""Offline station mirror and operator CLI tests."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import station_files as sf
import deploy_station as ds


class StationFiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name, "checkout")
        self.mirror = Path(temp.name, "mirror")
        env = mock.patch.dict(os.environ, GALE_STATION_FILES=str(self.mirror))
        env.start()
        self.addCleanup(env.stop)
        self.rel = "scripts/ale_scan_gangleri.sh"
        self.source = self.repo / self.rel
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"example")
        self.source.chmod(0o755)

    def test_order_and_missing_message(self):
        self.assertEqual(sf.resolve(self.rel, self.repo), self.source)
        self.assertEqual(sf.main(["seed", "--from", str(self.repo)]), 0)
        self.assertEqual(sf.resolve(self.rel, self.repo), self.mirror / self.rel)
        with self.assertRaises(FileNotFoundError) as error:
            sf.resolve("missing.map", self.repo)
        self.assertIn("missing.map", str(error.exception))
        self.assertIn(str(self.mirror), str(error.exception))
        for rel in ("../escape", "/absolute"):
            with self.assertRaises(ValueError):
                sf.resolve(rel, self.repo)

    def test_only_mirror_supplies_map_and_units(self):
        example = sf.REPO / "examples"
        with mock.patch.dict(os.environ, GALE_STATION_FILES=str(example)):
            config = ds.station_config(self.repo)
            for host in ("alpha", "bravo"):
                name = f"deploy/stations/{host}.map"
                mapped = ds.parse_map(ds.load_map(self.repo / name, config), "/home/test", name)
                self.assertEqual(mapped["station"], host)
                self.assertIn("tools/station_files.py", {e["src"] for e in mapped["entries"]})
        with mock.patch.object(ds, "git", return_value=None):
            checkout = ds.Checkout(str(self.repo))
        checkout._tree = {}
        unit = "deploy/units/gale-rx-har.service"
        for rel, data in ((unit, "User={{har_user}}"), (sf.CONFIG, '{"har_user":"tester"}')):
            dest = self.mirror / rel
            dest.parent.mkdir(parents=True)
            dest.write_text(data)
        self.assertEqual(checkout.blob(unit), b"User=tester")

    def test_seed_idempotence_conflict_and_check(self):
        args = ["seed", "--from", str(self.repo)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sf.main(args), 0)
            self.assertEqual(sf.main(args), 0)
            self.assertEqual(sf.main(["check"]), 1)
            with mock.patch.object(sf, "FILES", [self.rel]):
                self.assertEqual(sf.main(["check"]), 0)
        self.assertIn("present " + self.rel, output.getvalue())
        self.assertIn("missing " + sf.CONFIG, output.getvalue())
        self.source.write_bytes(b"changed")
        with contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            sf.main(args)
        self.assertIn("refusing to overwrite", error.getvalue())
        self.assertEqual((self.mirror / self.rel).read_bytes(), b"example")
        self.assertTrue(os.access(self.mirror / self.rel, os.X_OK))


if __name__ == "__main__":
    unittest.main()
