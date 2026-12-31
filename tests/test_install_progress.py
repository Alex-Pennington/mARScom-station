#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install.sh: while a command runs for a long time, the screen says that the installer still works, and stops
saying it when the command ends, fails or is stopped.

The functions and the main lines (the saved screen, the traps) are those of install.sh. They run on a pseudo-terminal,
so Ctrl+C and a closed window are the real signals. Times are short: the test sets PROGRESS_FIRST and progress_gap.
No command changes this computer.
"""
import fcntl
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import tempfile
import termios
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")
with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as _f:
    INSTALL = _f.read()


def cut(pattern):
    return re.search(pattern, INSTALL, re.M | re.S).group(0)


LINE = re.compile(r"The installer still works: |This command has not ended: ")
SCRIPT = "\n".join([
    "set -uo pipefail",
    cut(r"^# ---- Output and log ----\n.*?(?=^# ---- Downloads ----)"),
    cut(r"^download_try\(\) \{.*?^\}$"),
    cut(r"^stopped\(\) \{.*?^\}$"),
    "LOG=$T/log DRY=0 CURRENT=3 RUNNING=0 STOPPED=''",
    'NAMES=([3]="Sources")',
    cut(r"^exec 3>&1 4>&2.*?^trap 'stopped HUP 129' HUP$"),
    "PROGRESS_FIRST=1",
    "progress_gap() { GAP=1; }",
    # The processes that bash has now. Builtins only: nothing here is one of them.
    'left() { local k=""; read -r k </proc/$$/task/$$/children; echo "LEFT=[$k]"; }',
])


def session(sid):
    """The processes of a session that still run: pid and command line."""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as f:
                after = f.read().rpartition(")")[2].split()
            with open(f"/proc/{name}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if int(after[3]) == sid and after[0] != "Z":
            found.append((int(name), cmd))
    return found


class Terminal:
    """bash with BODY after the parts of install.sh, on a pseudo-terminal of its own."""

    def __init__(self, t, body):
        path = os.path.join(t, "run.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(SCRIPT + "\n" + body)
        self.master, slave = pty.openpty()

        def terminal():  # a new session with this as its terminal; a test in the background can ignore the signals
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
                signal.signal(s, signal.SIG_DFL)

        self.child = subprocess.Popen(["bash", path], stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                                      preexec_fn=terminal, env={"T": t, "HOME": t, "PATH": "/usr/bin:/bin"})
        os.close(slave)
        self.out = ""

    def read(self, seconds):
        if self.master is None or not select.select([self.master], [], [], seconds)[0]:
            return False
        try:
            data = os.read(self.master, 4096)
        except OSError:
            data = b""
        if not data:
            return False
        self.out += data.decode(errors="replace").replace("\r", "")
        return True

    def until(self, text, seconds=20):
        end = time.monotonic() + seconds
        while text not in self.out:
            if time.monotonic() > end or (not self.read(0.2) and self.child.poll() is not None and not self.read(0)):
                raise AssertionError(f"no {text!r} on the screen:\n{self.out}")

    def end(self, seconds=30):
        end = time.monotonic() + seconds
        while self.child.poll() is None:
            if time.monotonic() > end:
                raise AssertionError(f"the run did not end:\n{self.out}")
            self.read(0.1)
        while self.read(0.2):
            pass
        return self.child.returncode

    def close(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None


class Progress(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="progress.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)

    def start(self, body):
        term = Terminal(self.t, body)
        self.addCleanup(self.kill, term)
        return term

    def kill(self, term):
        term.close()
        for pid, _ in session(term.child.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        term.child.wait()

    def run_body(self, body, code=0):
        term = self.start(body)
        self.assertEqual(term.end(), code, term.out)
        self.assertNotIn("command not found", term.out)
        return term

    def log(self):
        with open(os.path.join(self.t, "log"), encoding="utf-8") as f:
            return f.read()

    def gone(self, term, but=""):
        """No process of the run stays behind, apart from those that the test itself names."""
        end = time.monotonic() + 10
        while left := [c for _, c in session(term.child.pid) if not but or but not in c]:
            self.assertLess(time.monotonic(), end, left)
            time.sleep(0.05)

    def test_a_long_command(self):
        out = self.run_body("run sleep 3.5; echo AFTER; left; sleep 2.5\n").out
        during, after = out.split("AFTER")
        self.assertRegex(during, r"(?m)^  The installer still works: sources\. Time: 1 seconds\.$")
        self.assertRegex(during, r"Time: 3 seconds\.")
        self.assertNotRegex(after, LINE)
        self.assertIn("LEFT=[]", after)
        self.assertNotIn("Killed", out)  # no notice of bash about the line writer that progress_stop ends
        self.assertNotRegex(self.log(), LINE)
        self.assertEqual([ln.split(" ", 1)[1] for ln in self.log().splitlines()], ["+ sleep 3.5", "= exit 0"])

    def test_a_short_command(self):
        out = self.run_body("run sleep 0.2; quiet sleep 0.2; download_try sleep 0.2; left; sleep 2\n").out
        self.assertNotRegex(out, LINE)
        self.assertIn("LEFT=[]", out)

    def test_quiet_and_download_say_it_too(self):
        out = self.run_body("""quiet sleep 1.5; echo ONE
dl() { sleep 1.5; echo got; }
download_try dl; echo "OUT=$DOWNLOAD_OUT"; left; sleep 2
""").out
        first, second = out.split("ONE")
        self.assertRegex(first, LINE)
        self.assertRegex(second.split("OUT=got")[0], LINE)
        self.assertNotRegex(second.split("OUT=got")[1], LINE)
        self.assertIn("LEFT=[]", out)

    def test_a_failing_command(self):
        out = self.run_body("""run bash -c 'sleep 1.5; exit 7'; echo "RC=$?"; left; sleep 2.5\n""").out
        before, after = out.split("RC=7")
        self.assertRegex(before, LINE)
        self.assertNotRegex(after, LINE)
        self.assertIn("LEFT=[]", after)

    def test_a_failing_must_ends_the_run_and_leaves_nothing(self):
        term = self.start("trap 'sleep 2.5' EXIT; must bash -c 'sleep 1.5; exit 7'\n")
        self.assertEqual(term.end(), 1, term.out)
        before, after = term.out.split("STOP: This command failed")
        self.assertRegex(before, LINE)
        self.assertNotRegex(after, LINE)
        self.gone(term)

    def ctrl_c(self, command):
        # The EXIT trap stands for the lock check: no line of the stopped command comes during it.
        term = self.start(f"trap 'sleep 2.5; left' EXIT; RUNNING=1; {command}; echo NOT-REACHED\n")
        term.until("still works")
        os.write(term.master, b"\x03")
        self.assertEqual(term.end(), 130, term.out)
        self.assertNotRegex(term.out.split("Stopped by Ctrl-C")[1], LINE)
        self.assertNotIn("NOT-REACHED", term.out)
        self.assertIn("LEFT=[]", term.out)
        self.gone(term)
        return term

    def test_ctrl_c(self):
        for command in ("run sleep 60", "quiet sleep 60", "download_try sleep 60"):
            with self.subTest(command):
                self.ctrl_c(command)

    def test_ctrl_c_and_a_command_that_needs_time_to_end(self):
        # A command that handles Ctrl+C runs on. The lines end with the Ctrl+C all the same.
        term = self.ctrl_c("""run bash -c 'trap "" INT; sleep 5'""")
        self.assertNotRegex(term.out.split("^C")[1], LINE)

    def test_term_to_the_installer_alone(self):
        # TERM does not reach the line writer, and the installer acts on it when the command ends. A function as the
        # command of quiet is cut while it still holds the pipe of the lines: the run must end all the same.
        for command in ("run sleep 3", "download_try sleep 3", "f() { sleep 3; true; }; quiet f"):
            with self.subTest(command):
                term = self.start(f"trap 'sleep 2.5; left' EXIT; RUNNING=1; {command}; echo NOT-REACHED\n")
                term.until("still works")
                term.child.terminate()
                self.assertEqual(term.end(), 143, term.out)
                self.assertNotRegex(term.out.split("Stopped by TERM")[1], LINE)
                self.assertNotIn("NOT-REACHED", term.out)
                self.assertIn("LEFT=[]", term.out)
                self.gone(term)

    def test_no_process_of_its_own_stays(self):
        # The wait for the next line is long here: whatever waits for it must be gone with the command.
        term = self.start("PROGRESS_FIRST=20; run sleep 0.5; echo DONE; sleep 3\n")
        term.until("DONE")
        end = time.monotonic() + 2
        while other := [c for _, c in session(term.child.pid) if "run.sh" not in c and c.strip() != "sleep 3"]:
            self.assertLess(time.monotonic(), end, other)
            time.sleep(0.05)
        self.assertEqual(len([c for _, c in session(term.child.pid) if "run.sh" in c]), 1)
        self.assertEqual(term.end(), 0, term.out)

    def test_closed_window(self):
        term = self.start("run sleep 60\n")
        term.until("still works")
        term.close()
        os.killpg(term.child.pid, signal.SIGHUP)  # as the shell of the window does for its job
        self.assertEqual(term.child.wait(20), 129)
        self.gone(term)

    def test_closed_window_and_a_command_that_stays(self):
        # The command ignores the closed window and runs on. The run ends after it, with nothing left behind.
        term = self.start("""run bash -c 'trap "" HUP; sleep 5'\n""")
        term.until("still works")
        term.close()
        self.assertEqual(term.child.wait(20), 129)
        self.gone(term)

    def test_a_killed_installer_leaves_no_line_writer(self):
        term = self.start("run sleep 6\n")
        term.until("still works")
        term.child.kill()
        term.child.wait()
        self.gone(term, but="sleep 6")  # the command itself is not the installer's to stop here

    def test_not_a_terminal(self):
        path = os.path.join(self.t, "run.sh")
        with open(path, "w", encoding="utf-8") as f:
            f.write(SCRIPT + '\necho "PROGRESS=$PROGRESS"; run sleep 2.5; quiet sleep 1.5\n')
        r = subprocess.run(["bash", path], capture_output=True, text=True, timeout=30,
                           env={"T": self.t, "HOME": self.t, "PATH": "/usr/bin:/bin"})
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "PROGRESS=0\n", ""))

    def test_the_command_keeps_its_input_and_gets_no_new_one(self):
        term = self.start("""run bash -c 'read -r a; echo "GOT=$a"; [ -t 0 ] && echo TTY; [ ! -e /proc/self/fd/7 ] && echo NO7'\n""")
        term.until("still works")
        os.write(term.master, b"typed words\n")
        self.assertEqual(term.end(), 0, term.out)
        log = self.log()
        for text in ("GOT=typed words", "TTY", "NO7", "= exit 0"):
            self.assertIn(text, log)

    def test_sudo_that_waits_for_a_password(self):
        out = self.start("""sudo() {
    if [[ $1 == -n ]]; then echo "$*" >>"$T/asked"; [[ -e $T/authed ]]; return; fi
    "$@"
}
run sudo sleep 2.5; echo ONE
: >"$T/authed"
run sudo sleep 2.5; echo TWO
""")
        self.assertEqual(out.end(), 0, out.out)
        first, second = out.out.split("ONE")
        self.assertIn("This command has not ended: sources. Time: 1 seconds. If the screen asks for your password, type it.", first)
        self.assertNotIn("still works", first)
        self.assertIn("still works: sources.", second)
        self.assertNotIn("password", second)
        with open(os.path.join(self.t, "asked"), encoding="utf-8") as f:
            self.assertEqual(set(f.read().splitlines()), {"-n -N true"})

    def test_the_words_and_the_number_of_lines(self):
        words = cut(r"^progress_what\(\) \{.*?^\}$")
        cases = [("sudo env A=b apt-get -o X=1 install -y git", "packages"),
                 ("sh /h/core/packaging/install.sh", "message core, build and tests"),
                 ("npm --prefix /h/web ci --no-audit", "npm packages"),
                 ("npm --prefix /h/web run build", "web screen"),
                 ("nice -n 19 cmake --build /h/b -j 2", "build of programs"),
                 ("git -C /h/src/x fetch -q url ref", "download of the sources")]
        script = words + '\nNAMES=([5]="Web screen"); CURRENT=5\n' + "".join(f"progress_what {c}\n" for c, _ in cases)
        r = subprocess.run(["bash", "-c", script + "CURRENT=''; progress_what true\n"], capture_output=True, text=True,
                           check=True)
        self.assertEqual(r.stdout.splitlines(), [w for _, w in cases] + ["preparation"])
        # The times of the lines of a command of four hours, with the real schedule.
        script = cut(r"^PROGRESS=0 PROGRESS_FIRST=.*?$") + "\n" + cut(r"^progress_gap\(\) \{.*?^\}$") + """
s=$PROGRESS_FIRST; while ((s <= 14400)); do echo "$s"; progress_gap "$s"; ((s += GAP)); done\n"""
        times = [int(x) for x in subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                                check=True).stdout.split()]
        self.assertEqual(times[:3], [30, 90, 150])
        self.assertLessEqual(len(times), 35)
        self.assertLessEqual(max(b - a for a, b in zip(times, times[1:])), 600)


if __name__ == "__main__":
    unittest.main()
