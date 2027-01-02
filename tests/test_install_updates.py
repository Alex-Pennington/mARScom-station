#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/install.sh with an update program at work: the Update Manager of Linux Mint or Ubuntu can hold
the package system and take the keyboard. Stage 0 stops before the first change while the package system is held. A
program that only runs gets a notice before the first password question. A wait of apt is named on the screen.

  python3 -I tests/test_install_updates.py

The real functions of install.sh run. The lock is a real lock on a file in a scratch folder, and the programs are
real processes that have the names of the update programs. Nothing on the computer changes and no process is stopped
but those that a test started. Linux only."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")
with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as _f:
    INSTALL = _f.read()


def cut(pattern):
    return re.search(pattern, INSTALL, re.M | re.S).group(0)


# A program that takes the lock of the file it is given, if it is given one, and then stays.
PROGRAM = """import fcntl, sys, time
if len(sys.argv) > 1:
    f = open(sys.argv[1], "w")
    fcntl.lockf(f, fcntl.LOCK_EX)
print("ready", flush=True)
time.sleep(60)
"""

FUNCTIONS = "\n".join([
    "set -uo pipefail",
    cut(r"^# ---- Output and log ----\n.*?(?=^# ---- Downloads ----)"),
    "LOG= DRY=0 CURRENT=0 LOCKS=($T/lock $T/lists-lock)",
])


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="up.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)

    def program(self, name, lock=False):
        path = os.path.join(self.t, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(PROGRAM)
        argv = [sys.executable, path] + ([os.path.join(self.t, "lock")] if lock else [])
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline(), "ready\n")
        return p

    def bash(self, script):
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                           env={"T": self.t, "HOME": self.t, "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
        self.assertNotIn("command not found", r.stderr)
        self.assertNotIn("unbound variable", r.stderr)
        return r.returncode, r.stdout, r.stderr


class Preflight(Base):
    """The real check_0: it stops, or gives its notice, before the first change."""

    def check(self, dry=0):
        stubs = (f"STATE=$T/state DATA=$T/data CONF=$T/conf BIN=$T/bin UNIT=$T/unit VALUES= MELPE_SRC= PEERS=() "
                 f"DRY={dry}\ntake_tx_start() {{ echo PASSWORD; }}; receiver_preflight() {{ :; }}")
        return self.bash("\n".join([FUNCTIONS, stubs, cut(r"^(?:updates_preflight\(\) \{.*?^\}\n\n)?check_0\(\) \{.*?^\}$"),
                                     "check_0; echo PASSED"]))

    def stopped(self, name):
        code, out, err = self.check()
        self.assertEqual((code, out), (1, ""), err)
        text = " ".join(err.split())
        self.assertIn(name, text)
        self.assertIn("run the installer again", text)
        self.assertIn("Nothing was changed.", text)
        self.assertEqual([x for x in err.splitlines() if len(x) > 80], [])
        return text

    def noticed(self, name):
        code, out, err = self.check()
        self.assertEqual((code, out.splitlines()[-1:]), (0, ["PASSED"]), err)
        # The notice comes before the first step that can ask for the password.
        notice = out.partition("PASSWORD")[0]
        self.assertEqual([x for x in out.splitlines() if len(x) > 80], [])
        text = " ".join(notice.split())
        for part in (f"NOTICE: {name} is running.", "take the keyboard", "Close it now",
                     "Never type your password into another window."):
            self.assertIn(part, text)
        return text

    def test_nothing_at_work_passes(self):
        self.program("another")
        code, out, err = self.check()
        self.assertEqual((code, out.splitlines()[-1:]), (0, ["PASSED"]), err)
        self.assertNotIn("NOTICE", out)

    def test_the_update_manager_of_mint_without_a_lock_goes_on(self):
        p = self.program("mintUpdate")
        self.assertIn("next to the clock", self.noticed("The Update Manager"))
        self.assertIsNone(p.poll())

    def test_the_update_manager_of_ubuntu_without_a_lock_goes_on(self):
        self.program("update-manager")
        self.assertNotIn("next to the clock", self.noticed("The Software Updater"))

    def test_the_update_manager_with_a_held_lock_stops(self):
        p = self.program("mintUpdate", lock=True)
        self.assertIn("next to the clock", self.stopped("The Update Manager"))
        self.assertIsNone(p.poll())

    def test_a_held_package_lock_names_its_holder(self):
        for name, plain in (("apt-get", "Another installation program"), ("unattended-upgrade", "automatic updates"),
                            ("zz", "Another program")):
            p = self.program(name, lock=True)
            self.stopped(plain)
            self.assertIsNone(p.poll(), name)
            p.kill()
            p.wait()

    def test_the_watcher_of_ubuntu_that_always_runs_is_not_an_update(self):
        self.program("unattended-upgrade-shutdown")
        self.assertEqual(self.check()[0], 0)

    def test_a_dry_run_goes_on(self):
        self.program("mintUpdate", lock=True)
        self.assertEqual(self.check(dry=1)[0], 0)


CHURN = """import fcntl, sys
files = [open(sys.argv[1] + str(n), "w") for n in range(40)]
print("ready", flush=True)
while True:
    for how in (fcntl.LOCK_EX, fcntl.LOCK_UN):
        for f in files:
            fcntl.lockf(f, how)
"""


class Holder(Base):
    def test_a_held_lock_is_seen_while_other_programs_take_and_release_locks(self):
        """The list of locks changes while it is read. A line must not be missed for that reason."""
        churn = subprocess.Popen([sys.executable, "-c", CHURN, os.path.join(self.t, "churn")],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(churn.stdout.close)
        self.addCleanup(churn.wait)
        self.addCleanup(churn.kill)
        self.assertEqual(churn.stdout.readline(), "ready\n")
        self.program("apt-get", lock=True)
        code, out, err = self.bash(FUNCTIONS + "\nfor n in {1..100}; do [[ -n $(lock_holder) ]] || echo MISSED; done")
        self.assertEqual((code, out), (0, ""), err)


class Waiting(Base):
    """The progress lines of a package command, while another program holds the lock."""

    def lines(self, body):
        code, out, err = self.bash(FUNCTIONS + "\n" + body)
        self.assertEqual(code, 0, err)
        self.assertEqual([x for x in out.splitlines() if len(x) > 80], [])
        return out

    def test_the_holder_is_named_once_and_soon(self):
        self.program("mintUpdate", lock=True)
        # The first "still works" line comes after 30 s; the command here ends after 7 s.
        out = self.lines("sleep 7 | progress_lines packages env")
        self.assertEqual(out.count("The installer waits"), 1, out)
        self.assertIn("the Update Manager", out)
        self.assertNotIn("still works", out)

    def test_the_lock_of_our_own_command_is_not_a_wait(self):
        path = os.path.join(self.t, "apt-get")
        with open(path, "w", encoding="utf-8") as f:
            f.write(PROGRAM.replace("time.sleep(60)", "time.sleep(7)"))
        out = self.lines(f"{sys.executable} $T/apt-get $T/lock | progress_lines packages env")
        self.assertNotIn("The installer waits", out)

    def test_other_work_does_not_look(self):
        self.program("mintUpdate", lock=True)
        self.assertEqual(self.lines("sleep 5 | progress_lines 'build of programs' env"), "")


if __name__ == "__main__":
    unittest.main()
