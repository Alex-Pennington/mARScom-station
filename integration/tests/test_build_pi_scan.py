#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/build_pi_scan.sh and tools/pi_sysroot.py: the Pi's RTL-SDR ale-scan, cross-built.

Off the network: the sysroot builder's index reading, dependency walk, signature and symlink handling on made-up
input; the script's refusals and its check refusing a binary that is not AArch64. With a build on disk (GALE_PI_OUT,
default .t/pi-scan in this checkout; tools/build_pi_scan.sh makes it), the script's own check on it: AArch64, every
library resolved by the target loader under QEMU user emulation, librtlsdr among them.

  python3 -I tests/test_build_pi_scan.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO, "tools"))
import pi_sysroot  # noqa: E402

SCRIPT = os.path.join(REPO, "tools", "build_pi_scan.sh")
TMP = os.path.join(REPO, ".tmp")
BUILT = os.environ.get("GALE_PI_OUT") or os.path.join(REPO, ".t", "pi-scan")

INDEX = """Package: app
Version: 1
Depends: libfoo (>= 2), libbar:any | libbaz, virt
Pre-Depends: libpre

Package: libfoo
Version: 2
Depends: libc6

Package: libbaz
Version: 1

Package: libpre
Version: 1
Depends: libc6 [arm64]

Package: libc6
Version: 2.41
Depends: libgcc-s1

Package: libgcc-s1
Version: 14
Depends: libc6

Package: impl
Version: 3
Provides: virt (= 1)
"""


def scratch():
    os.makedirs(TMP, exist_ok=True)
    return tempfile.mkdtemp(prefix="build_pi_scan.", dir=TMP)


class Sysroot(unittest.TestCase):
    def test_depends_fields(self):
        self.assertEqual(pi_sysroot.dep_names("a (>= 1), b:any | c [arm64], d <!nocheck>"),
                         [["a"], ["b", "c"], ["d"]])
        self.assertEqual(pi_sysroot.dep_names(None), [])

    def test_the_closure_takes_the_first_alternative_the_index_has_and_providers(self):
        pkgs = pi_sysroot.parse_packages(INDEX)
        got = pi_sysroot.resolve(pkgs, ["app"])
        self.assertEqual(set(got), {"app", "libpre", "libfoo", "libbaz", "impl", "libc6", "libgcc-s1"})
        self.assertEqual(got[0], "app")
        self.assertEqual(len(got), len(set(got)))  # a cycle (libc6, libgcc-s1) is walked once

    def test_a_dependency_the_index_lacks_stops_it(self):
        pkgs = pi_sysroot.parse_packages(INDEX.replace("Package: libbaz", "Package: libqux"))
        with self.assertRaises(pi_sysroot.Failed):
            pi_sysroot.resolve(pkgs, ["app"])
        with self.assertRaises(pi_sysroot.Failed):
            pi_sysroot.resolve(pkgs, ["nothing"])

    def test_release_hash(self):
        text = "Origin: Debian\nSHA256:\n abc 12 main/binary-arm64/Packages.xz\n def 3 main/x\nMD5Sum:\n zz 1 y\n"
        self.assertEqual(pi_sysroot.release_hash(text, "main/binary-arm64/Packages.xz"), ("abc", 12))
        with self.assertRaises(pi_sysroot.Failed):
            pi_sysroot.release_hash(text, "y")  # only the SHA256 section counts

    @unittest.skipUnless(shutil.which("gpgv") and os.path.isfile(pi_sysroot.KEYRING), "no gpgv or Debian keyring")
    def test_an_unsigned_release_is_refused(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "InRelease")
        with open(p, "w") as f:
            f.write("Origin: Debian\nSHA256:\n abc 12 main/binary-arm64/Packages.xz\n")
        with self.assertRaises(pi_sysroot.Failed):
            pi_sysroot.verify_inrelease(p, pi_sysroot.KEYRING, p + ".verified")

    def test_absolute_symlinks_resolve_inside_the_sysroot(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "usr", "lib", "x"))
        open(os.path.join(d, "usr", "lib", "x", "libz.so.1"), "w").close()
        os.symlink("/usr/lib/x/libz.so.1", os.path.join(d, "usr", "lib", "x", "libz.so"))
        os.symlink("libz.so.1", os.path.join(d, "usr", "lib", "x", "rel.so"))
        self.assertEqual(pi_sysroot.relink(d), 1)
        self.assertEqual(os.readlink(os.path.join(d, "usr", "lib", "x", "libz.so")), "libz.so.1")
        self.assertEqual(os.readlink(os.path.join(d, "usr", "lib", "x", "rel.so")), "libz.so.1")

    def test_never_under_tmp(self):
        self.assertEqual(pi_sysroot.main(["--out", "/tmp/x", "--cache", os.path.join(REPO, ".t", "c")]), 2)


class Script(unittest.TestCase):
    def run_script(self, *args, out=None):
        env = dict(os.environ)
        if out is not None:
            env["GALE_PI_OUT"] = out
        return subprocess.run(["bash", SCRIPT, *args], capture_output=True, text=True, env=env, timeout=600)

    def test_refusals(self):
        self.assertEqual(self.run_script("--bogus").returncode, 2)
        self.assertEqual(self.run_script("--check-only", out="/tmp/pi").returncode, 2)
        self.assertEqual(self.run_script("--check-only", out="relative/pi").returncode, 2)

    def test_the_check_refuses_a_binary_that_is_not_aarch64(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "sysroot", "lib"))
        open(os.path.join(d, "sysroot", "lib", "ld-linux-aarch64.so.1"), "w").close()
        shutil.copy("/bin/true", os.path.join(d, "ale-scan"))  # this host's own
        r = self.run_script("--check-only", out=d)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is not AArch64", r.stderr)

    @unittest.skipUnless(os.path.isfile(os.path.join(BUILT, "ale-scan")) and shutil.which("qemu-aarch64"),
                         f"no build in {BUILT} (tools/build_pi_scan.sh), or no qemu-aarch64")
    def test_the_build_is_aarch64_and_resolves_in_the_sysroot(self):
        r = self.run_script("--check-only", out=BUILT)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Machine: AArch64", r.stdout)
        self.assertIn("librtlsdr.so.0 => ", r.stdout)
        self.assertNotIn("not found", r.stdout)
        self.assertIn("build_pi_scan: ok:", r.stdout)
        if os.path.isfile(os.path.join(BUILT, "ale-rx")):  # the receive-only walk's decoder, checked the same way
            self.assertIn("ale-rx: readelf -h: Machine: AArch64", r.stdout)
            self.assertIn("ale-rx is AArch64 and its libraries resolve", r.stdout)


if __name__ == "__main__":
    unittest.main()
