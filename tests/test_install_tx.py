#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install.sh, stage 10 after a run that did not complete: a step that such a run made lapse is not new when it
counts again with the same confirmation file (docs/install-from-scratch.md).

  python3 -I tests/test_install_tx.py

The functions are those of install.sh, with a test HOME. The transmit state is what the test gives; systemctl is a
stand-in. Nothing of this computer is read or changed. No standard governs an installer."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")

STUBS = r'''
mkdir -p "$STATE"
LOG=$STATE/run-test.log
: >>"$LOG"
systemctl() { return 1; }
sudo() { return 1; }
values() { return 1; }
all_services() { :; }
tx_state() { cat "$T/tx"; }
'''
OLD, NEW = "a" * 64, "b" * 64
CONFIRMED = ["marker DUMMY_LOAD_CONFIRMED " + OLD, "marker PTT_CONFIRMED " + OLD, "active gale-key",
             "enabled gale-key", "step dummy_load", "step ptt_line"]
LAPSED = [line for line in CONFIRMED if line != "step ptt_line"]  # the new core names no port yet


class Carry(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="tx.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)
        self.carry = os.path.join(self.t, "home/.local/state/marscom-install/tx.carry")

    def put(self, rel, text):
        path = os.path.join(self.t, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def run_setup(self, start, end, rc=0, options=""):
        """One run of the setup: the state at its start and at its end, and how it ends before stage 10."""
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            functions, _, main = f.read().partition("\n# ---- Run ----\n")
        functions += main.partition("\nif ((FRESH)); then\n    [[ -f")[0]  # stage() and finish()
        self.put("checkout/scripts/run.sh", "\n".join([
            functions, STUBS, options, "trap finish EXIT", "take_tx_start", 'cp "$T/end" "$T/tx"', f"exit {rc}"]))
        self.put("tx", "".join(line + "\n" for line in start))
        self.put("end", "".join(line + "\n" for line in end))
        r = subprocess.run(["bash", os.path.join(self.t, "checkout/scripts/run.sh")], capture_output=True, text=True,
                           timeout=60, env={"T": self.t, "HOME": os.path.join(self.t, "home"),
                                            "PATH": "/usr/bin:/bin"})
        self.assertNotIn("command not found", r.stderr)
        self.assertNotIn("unbound variable", r.stderr)
        return r.returncode, r.stdout + r.stderr

    def unfinished(self, start=CONFIRMED, end=LAPSED):
        code, out = self.run_setup(start, end, rc=1)
        self.assertEqual(code, 1, out)

    def second(self, start=LAPSED, end=CONFIRMED):
        return self.run_setup(start, end)

    def stops(self, out_and_code):
        code, out = out_and_code
        self.assertEqual(code, 1, out)
        self.assertIn("TRANSMIT IS NOT LOCKED", out)
        return out

    def test_the_run_after_an_unfinished_run_passes_and_says_why(self):
        self.unfinished()
        self.assertEqual(stat.S_IMODE(os.stat(self.carry).st_mode), 0o600)
        code, out = self.second()
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"The step ptt_line counted before the unfinished run of \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
        self.assertFalse(os.path.exists(self.carry))  # the run completed

    def test_two_unfinished_runs(self):
        self.unfinished()
        self.unfinished(start=LAPSED)
        code, out = self.second()
        self.assertEqual(code, 0, out)

    def test_a_run_of_one_stage_does_not_end_the_wait(self):
        self.unfinished()
        code, out = self.run_setup(LAPSED, LAPSED, options="ONLY=3")
        self.assertEqual(code, 0, out)
        code, out = self.second()
        self.assertEqual(code, 0, out)

    def test_with_no_unfinished_run_the_step_is_new(self):
        out = self.stops(self.second())
        self.assertIn("step ptt_line", out)

    def test_a_confirmation_file_new_in_the_second_run_stops(self):
        self.unfinished()
        new = "marker ON_AIR_ENABLED " + NEW
        self.assertIn("ON_AIR_ENABLED", self.stops(self.second(end=CONFIRMED + [new])))

    def test_a_confirmation_cleared_and_made_again_stops(self):
        self.unfinished()
        cleared = [line for line in LAPSED if "PTT_CONFIRMED" not in line]
        made = CONFIRMED + ["marker PTT_CONFIRMED " + NEW]
        made.remove("marker PTT_CONFIRMED " + OLD)
        self.assertIn("PTT_CONFIRMED", self.stops(self.second(cleared, made)))

    def test_a_changed_confirmation_file_carries_nothing(self):
        self.unfinished()
        changed = [line.replace("PTT_CONFIRMED " + OLD, "PTT_CONFIRMED " + NEW) for line in LAPSED]
        out = self.stops(self.second(changed, changed + ["step ptt_line"]))
        self.assertIn("step ptt_line", out)

    def test_a_newly_enabled_unit_stops(self):
        self.unfinished()
        self.assertIn("enabled gale-rx", self.stops(self.second(end=CONFIRMED + ["enabled gale-rx"])))

    def test_a_new_grant_stops(self):
        self.unfinished()
        self.assertIn("grant", self.stops(self.second(end=CONFIRMED + ["grant invented standing"])))

    def test_a_unit_that_was_disabled_after_the_unfinished_run_is_not_carried(self):
        self.unfinished()
        off = [line for line in LAPSED if line != "enabled gale-key"]
        self.assertIn("enabled gale-key", self.stops(self.second(off, CONFIRMED)))

    def test_a_damaged_or_open_file_carries_nothing(self):
        for damage in ("text", "line", "mode", "link"):
            with self.subTest(damage):
                self.unfinished()
                if damage == "text":
                    self.put(os.path.relpath(self.carry, self.t), "nothing\n")
                elif damage == "line":
                    with open(self.carry, "a", encoding="utf-8") as f:
                        f.write("enabled gale-key\n")
                elif damage == "mode":
                    os.chmod(self.carry, 0o644)
                else:
                    os.rename(self.carry, self.carry + ".real")
                    os.symlink(self.carry + ".real", self.carry)
                self.stops(self.second())
                if os.path.lexists(self.carry):
                    os.unlink(self.carry)

    def test_a_step_that_gale_key_did_not_answer_for_is_not_saved(self):
        self.unfinished(end=[line for line in LAPSED if line != "active gale-key"])
        self.assertFalse(os.path.exists(self.carry))


if __name__ == "__main__":
    unittest.main()
