#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install.sh stage 9, the idle CPU sampler: its units, the core's setting and the reason it gives
when no notice can be raised. The installer's own functions run against a temporary home with stand-ins for
systemctl. Nothing of this computer is changed.

  python3 -I tests/test_install_idle_cpu.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as _f:
    INSTALL = _f.read()

# systemctl keeps what was enabled and started in $T; every call is noted.
STUBS = r'''
set -uo pipefail
systemctl() {
    echo "$*" >>"$T/calls"
    case " $* " in
        *" is-enabled "*) [[ -e $T/enabled ]] ;;
        *" is-active "*) [[ -e $T/active ]] ;;
        *" enable "*) : >"$T/enabled" ;;
        *" restart "*) : >"$T/active" ;;
    esac
}
log() { :; }
say() { printf '%s\n' "$*"; }
die() { echo "STOP: $*"; exit 1; }
would() { printf 'would %s\n' "$*"; }
must() { if ((DRY)); then would "run: $*"; else "$@" || die "failed: $*"; fi; }
record() { if ((DRY)); then would "write $1"; else printf '%s\n' "$2" >"$1"; fi; }
declare -a NOTES=()
'''


def block(name):
    """A function of install.sh: a one-line one, or up to the closing brace at the line start."""
    found = re.search(rf"(?m)^{name}\(\) \{{[^\n]*\}}(?:  #[^\n]*)?$", INSTALL)
    if not found:
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}$", INSTALL)
    return found.group(0)


def assignment(name):
    return re.search(rf"(?m)^{name}=[^\n]*$", INSTALL).group(0)


FUNCTIONS = "\n".join(block(n) for n in (
    "note", "user_unit", "core_setting", "core_setting_there", "idle_service", "idle_timer", "idle_ok",
    "work_idle", "idle_report"))
PATHS = "\n".join(assignment(n) for n in ("IDLE_SRC", "USER_UNITS", "IDLE_LIMITS", "IDLE_OUT"))


class IdleInstall(unittest.TestCase):
    def setUp(self):
        base = os.path.join(REPO, ".tmp")
        os.makedirs(base, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="idle.", dir=base)
        self.addCleanup(shutil.rmtree, self.t, True)
        self.home = os.path.join(self.t, "home")
        self.tree = os.path.join(self.t, "tree")
        self.conf = os.path.join(self.home, "appliance.conf")
        os.makedirs(os.path.join(self.tree, "tools"))
        os.makedirs(self.home)
        self.write(os.path.join(self.tree, "tools", "gale_rx.py"), "")
        self.write(self.conf, "station = TEST-A\n")

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def bash(self, script, dry=0):
        head = f"T={self.t} HOME={self.home} TREE={self.tree} CONF={self.conf} STATE={self.t} DRY={dry}\n"
        head += f"STATION_SRC={REPO}\n"
        r = subprocess.run(["bash", "-c", STUBS + head + PATHS + "\n" + FUNCTIONS + "\n" + script],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def unit(self, name):
        return os.path.join(self.home, ".config/systemd/user", name)

    def test_install_then_nothing_to_do(self):
        out = self.bash("idle_ok && echo there; work_idle; idle_ok && echo there")
        self.assertEqual(out.split(), ["there"])
        service = self.read(self.unit("greybeard-health.service"))
        self.assertIn(f"ExecStart=/usr/bin/python3 -I {self.tree}/tools/health_sample.py sample "
                      f"--idle-cpu-settings {self.home}/.config/greybeard-ale/idle-cpu.json "
                      f"--idle-cpu-output {self.home}/.local/state/greybeard-health/idle-cpu.json\n", service)
        self.assertIn("Type=oneshot\n", service)
        self.assertIn("OnCalendar=*:*:00\n", self.read(self.unit("greybeard-health.timer")))
        self.assertEqual(self.read(os.path.join(self.tree, "tools", "health_sample.py")),
                         self.read(os.path.join(REPO, "integration", "tools", "health_sample.py")))
        line = f"idle-cpu-file = {self.home}/.local/state/greybeard-health/idle-cpu.json\n"
        self.assertEqual(self.read(self.conf), "station = TEST-A\n" + line)
        self.bash("work_idle")
        self.assertEqual(self.read(self.conf), "station = TEST-A\n" + line)

    def test_a_setting_of_the_operator_is_kept(self):
        self.write(self.conf, "idle-cpu-file = /elsewhere\n")
        self.bash("work_idle")
        self.assertEqual(self.read(self.conf), "idle-cpu-file = /elsewhere\n")

    def test_dry_run_changes_nothing(self):
        out = self.bash("work_idle", dry=1)
        self.assertIn("would add to", out)
        self.assertIn("would write " + self.unit("greybeard-health.timer"), out)
        self.assertEqual(self.read(self.conf), "station = TEST-A\n")
        self.assertFalse(os.path.exists(self.unit("")))
        self.assertFalse(os.path.exists(os.path.join(self.tree, "tools", "health_sample.py")))
        self.assertFalse(os.path.exists(os.path.join(self.t, "calls")))

    def report(self):
        return self.bash('idle_report; printf "%s\\n" "${NOTES[@]}"')

    def test_the_reason_for_no_notice(self):
        self.bash("work_idle")
        limits = os.path.join(self.home, ".config/greybeard-ale/idle-cpu.json")
        self.assertIn("there is no limits file", self.report())
        for text in ("not json", "{}"):
            self.write(limits, text)
            self.assertIn("the limits file is not valid", self.report())
        self.assertFalse(os.path.exists(os.path.join(self.tree, "tools", "__pycache__")))
        self.write(limits, '{"quiet_cpu_pct": 30, "excess_cpu_pct": 8, "process_cpu_pct": 45, "hold_s": 180, '
                           '"clear_s": 120, "expected_units": [], "test_units": [], '
                           f'"controller_socket": "{self.t}/no.sock"}}')
        self.assertIn("the controller does not answer", self.report())

    def test_an_absent_test_unit_is_named_and_is_no_manual_step(self):
        self.bash("work_idle")
        fake = os.path.join(self.t, "bin", "systemctl")
        self.write(fake, "#!/bin/sh\necho ActiveState=inactive\necho LoadState=not-found\n"
                         "echo InactiveExitTimestampMonotonic=0\n")
        os.chmod(fake, 0o755)
        self.write(os.path.join(self.home, ".config/greybeard-ale/idle-cpu.json"),
                   '{"quiet_cpu_pct": 30, "excess_cpu_pct": 8, "process_cpu_pct": 45, "hold_s": 180, "clear_s": 120, '
                   '"expected_units": [], "test_units": ["station-test.service"], '
                   f'"controller_socket": "{self.t}/no.sock"}}')
        out = self.bash(f'PATH={self.t}/bin:$PATH; idle_report; printf "NOTE %s\\n" "${{NOTES[@]}}"')
        line = "  idle CPU notice: the test unit station-test.service is not on this computer and counts as not running."
        self.assertIn(line, out.splitlines())
        notes = [x for x in out.splitlines() if x.startswith("NOTE ")]
        self.assertEqual(len(notes), 1, out)
        self.assertIn("the controller does not answer", notes[0])
        self.assertNotIn("station-test", notes[0])


class NoLimits(unittest.TestCase):
    """The sampler with no valid limits file writes a notice with no process: it has no default limits."""

    def test_no_notice(self):
        base = os.path.join(REPO, ".tmp")
        os.makedirs(base, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="idle.", dir=base) as t:
            limits, out = os.path.join(t, "limits.json"), os.path.join(t, "idle-cpu.json")
            for text in (None, "{}", "not json"):
                if text is not None:
                    with open(limits, "w", encoding="utf-8") as f:
                        f.write(text)
                r = subprocess.run([sys.executable, "-IB", os.path.join(REPO, "integration/tools/health_sample.py"),
                                    "sample", "--dir", t, "--idle-cpu-settings", limits, "--idle-cpu-output", out],
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(out, encoding="utf-8") as f:
                    self.assertIn('"process": null', f.read())


if __name__ == "__main__":
    unittest.main()
