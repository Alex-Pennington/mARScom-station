#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/rehearse_sis.sh builds the core only from a source that the caller names: it has no default commit.

  python3 -I tests/test_rehearse_source.py

The real script runs on an invented repository. cmake is a stand-in: nothing is built, no device is opened and no
network is used."""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")
SCRIPT = os.path.join(REPO, "scripts", "rehearse_sis.sh")
CMAKE = """#!/bin/sh
echo "$*" >>"$T/calls"
[ "$1" = --build ] || exit 0
mkdir -p "$2" && echo built >"$2/appliance-core"
"""


class CoreSource(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="rs.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)
        self.core = os.path.join(self.t, "core")
        os.makedirs(os.path.join(self.core, "src/appliance-core"))
        self.put("core/src/appliance-core/CMakeLists.txt", "invented\n")
        self.put("bin/cmake", CMAKE)
        os.chmod(os.path.join(self.t, "bin/cmake"), 0o755)
        for args in (["init", "-q"], ["add", "--", "src"], ["commit", "-q", "-m", "invented"]):
            subprocess.run(["git", "-C", self.core, "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
                           check=True, env={"HOME": self.t, "PATH": "/usr/bin:/bin"})

    def put(self, rel, text):
        path = os.path.join(self.t, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def build(self, *argv):
        return subprocess.run(
            ["bash", SCRIPT, "--build-only=appliance-core", "--core-repo", self.core, *argv], capture_output=True,
            text=True, timeout=60, env={"T": self.t, "HOME": self.t, "GALE_REHEARSE_BUILD": f"{self.t}/build",
                                        "PATH": f"{self.t}/bin:/usr/bin:/bin"})

    def test_no_source_commit_is_refused(self):
        r = self.build()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("--core-ref REF is needed", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.t, "calls")))

    def test_a_named_commit_is_built(self):
        r = self.build("--core-ref", "HEAD")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.t, "build/appliance-core")))

    def test_the_help_names_no_default(self):
        r = subprocess.run(["bash", SCRIPT, "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("default 9f65a97", r.stdout)
        self.assertIn("Exit status:", r.stdout)
        self.assertNotIn("set -euo", r.stdout)


if __name__ == "__main__":
    unittest.main()
