#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/station_tables.py (#229): the fetch of each station's installed service tables. The walk through the core's
--check-services is judged by a run on a real core; no test here answers in place of one.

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

class StationTables(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("TMPDIR") or os.path.join(ROOT, ".tmp")
        os.makedirs(base, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="station-tables-test.", dir=base)
        self.addCleanup(shutil.rmtree, self.tmp, True)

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
