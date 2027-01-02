#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install.sh, stage 10 after a run that did not complete: a step that such a run made lapse is not new when it
counts again with the same confirmation file (docs/install-from-scratch.md). And a run that Ctrl-C, TERM or HUP
stops: it never reports success.

  python3 -I tests/test_install_tx.py

The functions are those of install.sh, with a test HOME. The transmit state is what the test gives; systemctl is a
stand-in. Nothing of this computer is read or changed. No standard governs an installer."""
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")

STUBS = r'''
wrap() { printf '%s\n' "$1"; }  # each text whole; test_install_gaps.py (Columns) judges the wrapping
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


# The main flow of install.sh with stand-ins for the work of the stages. stage() and finish() are those of the script.
STAGES = r'''
version_gate() { :; }  # the version of the folder has its tests in test_install_download.py; it reads the index
sudo() { echo "sudo $*" >>"$T/calls"; }
installed_record() { echo invented; }
BIN=$T/bin VALUES_PY=$T/no-values.py
check_0() { take_tx_start; hold 0; }
for n in {1..9}; do
    eval "check_$n() { [[ -e \$T/done.$n ]]; }"
    eval "work_$n() { hold $n; [[ \${FAIL-} != $n ]] || die invented; : >\"\$T/done.$n\"; }"
done
check_10() { echo checked >>"$T/calls"; [[ -z ${AGAIN_AT_CHECK-} ]] || { kill -INT 0; kill -TERM 0; kill -HUP 0; sleep 0.2; }; }
name_modules() { :; }; radio_refresh() { :; }; idle_report() { :; }; load_parts() { :; }; receiver_possible() { :; }
apply_values() { :; }
screen_plan() { :; }; update_fetch() { hold between; }; verify() { hold verify; }
systemctl() { [[ -n ${CORE_RUNS-} && $* == "--user is-active -q appliance-core" ]]; }
# A program that runs when the signal comes. die: it ends by the signal. handles: it takes the signal and ends well.
hold() {
    [[ $HOLD == "$1" ]] || return 0
    must python3 -I -c 'import signal, sys, time
if sys.argv[2] == "handles":
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda *a: sys.exit(0))
open(sys.argv[1], "w").close()
time.sleep(float(sys.argv[3]))' "$T/ready" "$CHILD" "$WAIT"
}
'''
# After install_fresh.sh: the parts of a fresh run that change a computer. fresh_finish() is that of the script.
FRESH_STAGES = r'''
fresh_preflight() { hold preflight; }
fresh_fetch() { hold fetch; }
fresh_begin() { FRESH_BEGUN=1; hold note; : >"$FRESH_UNITS"; : >"$FRESH_BASELINE"; hold begin; }
fresh_resume() { echo "resume $*" >>"$T/calls"; }
fresh_disabled() { :; }; fresh_tree() { :; }; fresh_end() { hold end; }
'''
SIGNALS = (("INT", "Ctrl-C", 130), ("TERM", "TERM", 143), ("HUP", "HUP", 129))


class Stopped(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="stop.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)
        self.state = os.path.join(self.t, "home/.local/state/marscom-install")
        self.download = os.path.join(self.t, "home/.local/share/marscom-install/download")
        with open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8") as f:
            functions, _, main = f.read().partition("\n# ---- Run ----\n")
        call = "\n    fresh_preflight  #"
        assert call in main
        main = main.replace(call, FRESH_STAGES + call)
        self.put("checkout/scripts/run.sh", "\n".join([functions, STUBS, STAGES, main]))
        self.put("checkout/tools/gale_rx.py", "")
        with open(os.path.join(REPO, "scripts", "install_fresh.sh"), encoding="utf-8") as f:
            self.put("checkout/scripts/install_fresh.sh", f.read())

    put = Carry.put

    def old_state(self):
        for rel in ("owns-core", "tx.carry"):
            self.put(os.path.join(self.state, rel), "old\n")
        os.makedirs(self.download, exist_ok=True)

    def has(self, name):
        return os.path.exists(os.path.join(self.state, name))

    def calls(self):
        try:
            with open(os.path.join(self.t, "calls"), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def run_setup(self, argv=(), hold="", sig="", child="die", group=True, **env):
        ready = os.path.join(self.t, "ready")
        for name in os.listdir(self.t):
            if name == "ready" or name == "calls" or name.startswith("done."):
                os.unlink(os.path.join(self.t, name))

        def default_signals():  # a test that runs in the background can have them ignored
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(s, signal.SIG_DFL)

        # A signal to the script alone waits for the program that runs, so that program ends soon.
        p = subprocess.Popen(
            ["bash", os.path.join(self.t, "checkout/scripts/run.sh"), *argv], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, start_new_session=True, preexec_fn=default_signals,
            env={"T": self.t, "HOME": os.path.join(self.t, "home"), "PATH": "/usr/bin:/bin", "HOLD": hold,
                 "CHILD": child, "WAIT": "60" if group else "2", **env})
        try:
            if sig:
                end = time.monotonic() + 30
                while not os.path.exists(ready):
                    if p.poll() is not None:
                        self.fail("the run ended before the signal:\n" + p.communicate()[0])
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.02)
                number = getattr(signal, "SIG" + sig)
                (os.killpg if group else os.kill)(p.pid, number)
            out = p.communicate(timeout=40)[0]
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.communicate()
        self.assertNotIn("command not found", out)
        self.assertNotIn("unbound variable", out)
        return p.returncode, out

    def assert_stopped(self, code, out, where, name="Ctrl-C", status=130):
        self.assertEqual(code, status, out)
        self.assertIn(f"STOPPED {where} by {name}. The run did not complete.", out)
        self.assertNotIn("Each stage of this run passed", out)
        self.assertNotIn("This station has no call yet", out)
        self.assertIn("Start the same command again to continue:", out)
        self.assertEqual(self.calls().count("checked"), 1, out)  # the lock check
        self.assertFalse(self.has("installed.record"), out)

    def test_a_failed_stage_does_not_offer_the_setup(self):
        code, out = self.run_setup(FAIL="4", CORE_RUNS="1")
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED in stage 4 (Message core). The run did not complete.\n", out)
        self.assertIn("The station is not complete.\nThe message core runs.\n", out)
        self.assertRegex(out, r"Start the same command again to continue:\n  \S+run\.sh\n")
        for advice in ("guided", "http://", "F11", "no call yet"):
            self.assertNotIn(advice, out)
        code, out = self.run_setup()
        self.assertEqual(code, 0, out)
        self.assertIn("This station has no call yet. Start the guided setup.", out)
        self.assertIn("http://127.0.0.1:4101/", out)

    def test_the_command_to_continue_keeps_the_version_list_that_the_person_gave(self):
        code, out = self.run_setup(FAIL="4", MARSCOM_INDEX_REF="pre release")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"to continue:\n  MARSCOM_INDEX_REF=pre\\ release \S+run\.sh\n")
        _, out = self.run_setup(FAIL="4", MARSCOM_INDEX_REF="abc", MARSCOM_GUIDED_RUN="install.sh --guided ")
        self.assertIn("to continue:\n  MARSCOM_INDEX_REF=abc install.sh --guided\n", out)
        _, out = self.run_setup(FAIL="4")
        self.assertNotIn("MARSCOM_INDEX_REF", out)

    def test_the_texts_of_the_end_need_no_program_words(self):
        """mARScom#111: a stopped run of the setup names no option of the program; a station call that is not set is
        "not set". The radio side and the channel plan read "manual": this run did not set them, but a person can have."""
        script = os.path.join(self.t, "checkout/scripts/run.sh")
        with open(script, encoding="utf-8") as f:
            plain = f.read()
        self.assertEqual(plain.count("\ntrap finish EXIT"), 1)
        self.put(script, plain.replace("\ntrap finish EXIT", "\nREVIEW=1 ARGS=(--review-values)\ntrap finish EXIT"))
        code, out = self.run_setup(FAIL="4")
        self.assertNotIn("--review-values", out)
        self.assertIn("start the setup again", out)
        self.assertNotIn("browser", out)  # no advice for a finished station after a failed stage
        self.put(script, plain)
        _, out = self.run_setup()
        lines = [" ".join(line.split()) for line in out.splitlines()]
        self.assertIn("Station call not set", lines)
        self.assertEqual([line for line in lines if "manual" in line],
                         ["Radio and receiver manual", "Channels and licence manual"])

    def test_a_repeated_run_reports_an_own_address_that_is_set(self):
        script = os.path.join(self.t, "checkout/scripts/run.sh")
        with open(script, encoding="utf-8") as f:
            self.put(script, f.read().replace("all_services() { :; }", "all_services() { echo invented; }"))
        _, out = self.run_setup()
        self.assertIn("own address not set (sends are refused without it)", " ".join(out.split()).replace("invented ", ""))
        self.put("home/greybeard-ale/local/invented/own_address.txt", "TESTA\n")
        _, out = self.run_setup()
        self.assertIn("own address already set", " ".join(out.split()))

    def test_each_signal_in_a_stage(self):
        for sig, name, status in SIGNALS:
            for child, group in (("die", True), ("handles", True), ("die", False)):
                with self.subTest(sig=sig, child=child, group=group):
                    self.old_state()
                    code, out = self.run_setup(hold="4", sig=sig, child=child, group=group)
                    self.assert_stopped(code, out, "in stage 4 (Message core)", name, status)
                    self.assertRegex(out, r"4  Message core +stopped\n")
                    self.assertRegex(out, r"5  Web screen +not run\n")
                    self.assertRegex(out, r"10  Lock check +done\n")
                    self.assertIn("The station is not complete.", out)
                    self.assertTrue(self.has("tx.carry"), out)
                    self.assertTrue(os.path.isdir(self.download), out)

    def test_between_stages_and_the_command(self):
        self.old_state()
        code, out = self.run_setup(("--screen", "none", "--keep-desktop"), hold="between", sig="INT")
        self.assert_stopped(code, out, "after stage 2 (Packages)")
        self.assertRegex(out, r"run\.sh --screen none --keep-desktop\n")

    def test_in_stage_0(self):
        code, out = self.run_setup(hold="0", sig="INT", child="handles")
        self.assert_stopped(code, out, "in stage 0 (Preflight)")

    def test_the_guided_command_is_named(self):
        code, out = self.run_setup(hold="4", sig="INT", MARSCOM_GUIDED_RUN="install.sh --guided ")
        self.assertIn("\n  install.sh --guided\n", out)

    def test_a_second_signal_does_not_stop_the_lock_check(self):
        code, out = self.run_setup(hold="4", sig="INT", AGAIN_AT_CHECK="1")
        self.assert_stopped(code, out, "in stage 4 (Message core)")
        self.assertIn("The log is ", out)

    def test_the_next_run_completes(self):
        self.old_state()
        self.run_setup(hold="4", sig="INT")
        code, out = self.run_setup()
        self.assertEqual(code, 0, out)
        self.assertNotIn("STOPPED", out)
        self.assertTrue(self.has("installed.record"), out)
        self.assertFalse(self.has("tx.carry"), out)
        self.assertFalse(os.path.exists(self.download), out)

    def test_complete_runs_keep_their_result(self):
        for argv in ((), ("--to", "5"), ("--stage", "4"), ("--dry-run",), ("--verify",), ("--undo-quiet",)):
            with self.subTest(argv):
                code, out = self.run_setup(argv)
                self.assertEqual(code, 0, out)
                self.assertNotIn("STOPPED", out)

    def test_verify_stopped(self):
        code, out = self.run_setup(("--verify",), hold="verify", sig="INT", child="handles")
        self.assertEqual(code, 130, out)
        self.assertIn("The run did not complete.", out)

    def test_an_end_with_status_0_before_the_last_stage_is_a_failure(self):
        with open(os.path.join(self.t, "checkout/scripts/run.sh"), encoding="utf-8") as f:
            script = f.read()
        self.put("checkout/scripts/run.sh", script.replace('hold() {\n', 'hold() {\n    [[ $1 != 4 ]] || exit 0\n'))
        code, out = self.run_setup()
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"4  Message core +failed\n")
        self.assertNotIn("Each stage of this run passed", out)

    def test_an_update_stopped_in_its_download(self):
        with open(os.path.join(self.t, "checkout/scripts/run.sh"), encoding="utf-8") as f:
            script = f.read()
        self.put("checkout/scripts/run.sh", script.replace("update_fetch() { hold between; }; ", ""))
        with open(os.path.join(self.t, "checkout/scripts/install_fresh.sh"), "a", encoding="utf-8") as f:
            f.write("fresh_fetch() { hold fetch; }\n")
        self.put("home/.local/share/marscom-install/src/mARScom/station-pins.txt", "")
        for installed in (False, True):
            with self.subTest(installed=installed):
                if installed:
                    self.put(os.path.join(self.state, "installed.record"), "invented\n")
                code, out = self.run_setup(hold="fetch", sig="INT", child="handles")
                self.assertEqual(code, 130, out)
                self.assertIn("STOPPED in stage 3 (Sources) by Ctrl-C.", out)
                kept = "The old installation was not changed. Its services were not stopped."
                self.assertEqual(kept in out, installed, out)
                self.assertEqual("The station is not complete." in out, not installed, out)

    def fresh(self, hold, **more):
        self.old_state()
        return self.run_setup(("--fresh", "--station-files", "values"), hold=hold, sig="INT", **more)

    def test_fresh_stopped_before_the_removal(self):
        for hold, where in (("fetch", "after stage 0 (Preflight)"), ("note", "after stage 0 (Preflight)")):
            with self.subTest(hold):
                code, out = self.fresh(hold, child="handles")
                self.assert_stopped(code, out, where)
                self.assertIn("The old installation was not changed. Its services were not stopped.", out)
                self.assertNotIn("The station is not complete.", out)
                self.assertNotIn("resume", self.calls())
                self.assertNotIn("fresh_records.py compare", self.calls())

    def test_fresh_stopped_after_the_removal(self):
        for hold, where in (("begin", "after stage 0 (Preflight)"), ("4", "in stage 4 (Message core)"),
                            ("end", "after stage 9 (Receiver)")):
            with self.subTest(hold):
                code, out = self.fresh(hold, child="handles")
                self.assert_stopped(code, out, where)
                self.assertIn("The station is not complete.", out)
                self.assertNotIn("was not changed", out)
                self.assertIn("resume user", self.calls())
                self.assertTrue(self.has("fresh.units"), out)  # the next run takes the state before this one
                os.unlink(os.path.join(self.state, "fresh.units"))

    def test_fresh_stopped_in_the_preflight(self):
        code, out = self.fresh("preflight", child="handles")
        self.assertEqual(code, 130, out)
        self.assertIn("The run did not complete.", out)


if __name__ == "__main__":
    unittest.main()
