#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/station_tables.py (#229): each station's installed service tables through the core's --check-services.
A fake core (a shell script that refuses a table by its content) and a fake fetcher stand for the core and the stations.

  python3 -I tests/test_station_tables.py
"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import station_tables as st  # noqa: E402

CORE = """#!/bin/sh
# fake appliance-core: --check-services DIR refuses a table that holds BAD, naming the file
[ "$1" = --check-services ] || exit 3
for f in "$2"/*.json; do
  if grep -q BAD "$f"; then echo "service table $(basename "$f"): payload-mode pattern 110D-3G is not known" >&2; exit 1; fi
done
exit 0
"""


class StationTables(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("TMPDIR") or os.path.join(ROOT, ".tmp")
        os.makedirs(base, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="station-tables-test.", dir=base)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.core = os.path.join(self.tmp, "core")
        with open(self.core, "w") as fh:
            fh.write(CORE)
        os.chmod(self.core, 0o755)
        self.cache = os.path.join(self.tmp, "cache")
        self.scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(self.scratch)

    def fetcher(self, tables, down=()):
        def fetch(station, dest):
            if station in down:
                raise OSError(f"{station}: tables not read (exit 255: ssh: connect timed out)")
            for name, text in tables[station].items():
                with open(os.path.join(dest, name), "w") as fh:
                    fh.write(text)
        return fetch

    def walk(self, tables, down=()):
        lines = []
        fails = st.walk(self.core, self.scratch, out=lines.append, cache=self.cache, fetcher=self.fetcher(tables, down))
        return fails, "\n".join(lines)

    def test_tables_the_core_accepts_pass_and_a_copy_is_kept(self):
        fails, out = self.walk({"gangleri": {"amateur.json": "{}"}, "har": {"mars.json": "{}", "amateur.json": "{}"}})
        self.assertEqual(fails, [], out)
        self.assertIn("gangleri: the core accepts 1 installed service table(s)", out)
        self.assertTrue(os.path.isfile(os.path.join(self.cache, "har", "mars.json")))
        self.assertEqual(oct(os.stat(os.path.join(self.cache, "har")).st_mode & 0o777), "0o700")

    def test_a_table_the_core_refuses_fails_naming_the_station_and_the_file(self):
        fails, out = self.walk({"gangleri": {"amateur.json": "BAD"}, "har": {"amateur.json": "{}"}})
        self.assertEqual(len(fails), 1, out)
        self.assertIn("FAIL gangleri", fails[0])
        self.assertIn("in amateur.json", fails[0])
        self.assertIn("110D-3G is not known", out)
        self.assertIn("har: the core accepts", out)

    def test_an_unreachable_station_is_checked_from_its_last_copy_and_says_so(self):
        self.walk({"gangleri": {"amateur.json": "{}"}, "har": {"amateur.json": "{}"}})
        fails, out = self.walk({}, down=("gangleri", "har"))
        self.assertEqual(fails, [], out)
        self.assertIn("checked its last copy", out)

    def test_a_refused_last_copy_still_fails(self):
        self.walk({"gangleri": {"amateur.json": "BAD"}, "har": {"amateur.json": "{}"}})
        fails, out = self.walk({"har": {"amateur.json": "{}"}}, down=("gangleri",))
        self.assertEqual(len(fails), 1, out)
        self.assertIn("FAIL gangleri", fails[0])

    def test_no_read_and_no_copy_fails(self):
        fails, out = self.walk({"har": {"amateur.json": "{}"}}, down=("gangleri",))
        self.assertEqual(len(fails), 1, out)
        self.assertIn("no earlier copy is kept", fails[0])

    def test_the_fetch_takes_only_tables_never_a_backup_or_a_path(self):
        import io
        import tarfile
        import subprocess
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name in ("amateur.json", "amateur.json.bak-1", "../evil.json", "sub/x.json"):
                data = b"{}"
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        real = subprocess.run
        st.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, buf.getvalue(), b"")
        try:
            d = os.path.join(self.tmp, "fetched")
            os.makedirs(d)
            st.fetch("gangleri", d)
        finally:
            st.subprocess.run = real
        self.assertEqual(os.listdir(d), ["amateur.json"])


if __name__ == "__main__":
    unittest.main()
