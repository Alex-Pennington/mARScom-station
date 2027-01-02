#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A stuck transmitter is switched off: the real message core, station controller, gale-key and its real watchdog on
station A of the T1 stand (tests/rt_stand.py), each case in the middle of one long send. The radio, the PTT port (a
plain file) and the player are simulated.

  python3 -I tests/test_stuck_transmitter.py       (in the assembled station tree)

It runs as CutChain of tests/test_setup_never_keys.py does, and borrows its helpers: only with GALE_CHAIN_MODEM and
GALE_CHAIN_WEB set, and never in a T0 unit. The full send with nothing done to it is that class's test_cut_1_control.

LIMITS OF THE PROOF. "PTT off" is what the fake port's file records. A real port also drops both lines by HUPCL at its
last close, when gale-key and its watchdog are both dead (docs/gale-tx.md, "The other line is held low from boot"); the
fake port has no HUPCL, so nothing here shows that. The player is the stand's aplay (a Python process that lasts as
long as the audio), not alsa's, and there is no sound card."""
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(REPO, "tools"), os.path.join(REPO, "scripts")]

import test_setup_never_keys as SNK  # noqa: E402  imported as a module: its tests are not collected a second time
import gale_key  # noqa: E402


def installed_unit():
    """KillMode, TimeoutStopSec and RestartSec of the gale-key.service that scripts/install_gale_key.sh writes."""
    text = pathlib.Path(REPO, "scripts", "install_gale_key.sh").read_text()
    unit = re.search(r'cat > "\$WORK/gale-key\.service" <<EOF\n(.*?)\nEOF\n', text, re.S).group(1)
    return {k: re.search(rf"^{k}=(\S+)$", unit, re.M).group(1) for k in ("KillMode", "TimeoutStopSec", "RestartSec")}


class KeyUnit:
    """The stand's subprocess module, with more properties on the transient unit of station A's gale-key."""

    def __init__(self, owner):
        self.owner = owner

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, *a, **kw):
        if argv[0] == "systemd-run" and any(x.startswith("--unit=") and x.endswith("-a-key.service") for x in argv):
            argv = [*argv[:2], *(f"--property={p}" for p in self.owner.key_unit), *argv[2:]]
        return subprocess.run(argv, *a, **kw)


@unittest.skipUnless(os.environ.get("GALE_CHAIN_MODEM") and os.environ.get("GALE_CHAIN_WEB"),
                     "the chain of real programs needs GALE_CHAIN_MODEM (rt_stand.build_modem's bin directory), "
                     "GALE_CHAIN_WEB (the built gale-web) and appliance-core")
class StuckTransmitter(SNK.NoKey):
    Chain = SNK.CutChain  # named here and not in the module: unittest would run its tests in this file too
    PROGS, WAIT_S, LONG_TEXT, ON_FOR_S, ALLOW_S = (Chain.PROGS, Chain.WAIT_S, Chain.LONG_TEXT, Chain.ON_FOR_S,
                                                   Chain.ALLOW_S)
    (api, ok, count, mark, end, up, y, key_status, long_send, ptt_time, state_of, released_station) = (
        Chain.api, Chain.ok, Chain.count, Chain.mark, Chain.end, Chain.up, Chain.y, Chain.key_status, Chain.long_send,
        Chain.ptt_time, Chain.state_of, Chain.released_station)

    # The documents' numbers, written here so that a later change of the program does not move a limit with it.
    UNKEY_S = 1.0     # "PTT off has a 1 s budget" (docs/gale-tx.md, "The watchdog and the bounded unkey")
    DEADLINE_S = 1.0  # "the measured WAV length including any ID plus 1 s" (docs/gale-tx.md, "The playback deadline")
    WATCHDOG_S = 2.0  # "The watchdog keeps its extra 2 s" (the same place)
    # The player that hangs: gale-key ends the key at the audio's end (tools/gale_key.py key_and_play: audio_end, the
    # player's start, PTT_SETTLE_S 0.05 s after PTT on, plus the audio). Less than DEADLINE_S, so that the case fails
    # when only the deadline acts.
    AUDIO_END_S = 0.4
    LATE_CARD_S = 1.8  # the card's reported start after PTT on; inside DEVICE_START_WAIT_S (2 s), over DEADLINE_S
    # Nothing keys again, watched this long: over gale-key's PORT_RETRY_S 2 s and RECHECK_S 1 s, the controller's
    # GRANTS_POLL_S 2 s and the installed unit's RestartSec 2 s.
    WATCH_S = 12

    @classmethod
    def setUpClass(cls):
        import rt_stand
        cls.unit_file = installed_unit()
        cls.key_unit = []
        cls.enterClassContext(mock.patch.object(rt_stand, "subprocess", KeyUnit(cls)))
        SNK.StationChain.__dict__["setUpClass"].__func__(cls)

    def setUp(self):
        self.assertEqual((gale_key.UNKEY_BUDGET_S, gale_key.KEY_MARGIN_S, gale_key.WATCHDOG_MARGIN_S),
                         (self.UNKEY_S, self.DEADLINE_S, self.WATCHDOG_S))
        self.assertEqual(self.unit_file, {"KillMode": "mixed", "TimeoutStopSec": "15", "RestartSec": "2"})
        self.use_unit(installed=True)

    def use_unit(self, installed):
        """The settings of gale-key's unit from its next start: the installed unit's, or the stand's own."""
        type(self).key_unit = [f"{k}={self.unit_file[k]}" for k in ("KillMode", "TimeoutStopSec")] if installed else []

    # -- what is there
    def unit(self):
        return self.a.units.name(self.a.kind("key"))

    def show(self, prop):
        return subprocess.run(["systemctl", "--user", "show", "--value", f"--property={prop}", self.unit()],
                              capture_output=True, text=True, check=True, timeout=60).stdout.strip()

    def signal_main(self, name, check=True):
        """A signal to the service's main process only: the watchdog, in the same unit, is not sent it."""
        subprocess.run(["systemctl", "--user", "kill", "--kill-whom=main", f"--signal={name}", self.unit()],
                       check=check, capture_output=True, timeout=60)

    def jsonl(self, path):
        with open(self.a.p(path)) as f:
            return [json.loads(line) for line in f if line.endswith("\n") and line.strip()]

    def keylog(self):
        return self.jsonl("gk/state/keylog.jsonl")[self.log_at:]

    def logged(self, event):
        return [r for r in self.keylog() if r["event"] == event]

    def off_record(self):
        """The first record of the fake port with both lines low after one high, since mark(); or None."""
        high = False
        for r in self.jsonl("gk/ptt.fake")[self.at[0]:]:
            now = bool(r["rts"] or r["dtr"])
            if high and not now:
                return r
            high = high or now
        return None

    def wait_off(self, until):
        """off_record(), waited for until the time `until`."""
        while not (off := self.off_record()) and time.time() < until:
            time.sleep(0.02)
        return off

    def player_pid(self):
        exe = os.fsencode(self.a.p("bin/aplay"))
        found = []
        for d in os.listdir("/proc"):
            try:
                if d.isdigit() and exe in pathlib.Path("/proc", d, "cmdline").read_bytes().split(b"\0"):
                    found.append(int(d))
            except OSError:
                pass
        self.assertEqual(len(found), 1, f"the player's process: {found}")
        return found[0]

    def stop_player(self):
        pid = self.player_pid()

        def cont():
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        self.addCleanup(cont)
        os.kill(pid, signal.SIGSTOP)
        return pid

    # -- the steps
    def begin(self, case):
        """A station started again, the long send and its y; PTT on, proved. Sets the facts of this key."""
        self.released_station()
        want = (self.unit_file["KillMode"], "15s") if self.key_unit else ("control-group", None)
        self.assertEqual(self.show("KillMode"), want[0])
        if want[1]:
            self.assertEqual(self.show("TimeoutStopUSec"), want[1])
        self.log_at = len(self.jsonl("gk/state/keylog.jsonl"))
        self.msg, self.on = self.long_send()
        self.a.wait(lambda: self.logged("key-up"), "the key-up record")
        up = self.logged("key-up")[0]
        self.seconds, self.playback_s, self.watchdog = up["seconds"], up["playback_s"], up["watchdog_pid"]
        self.assertAlmostEqual(self.playback_s, self.seconds + self.DEADLINE_S, delta=0.01)
        self.assertGreater(self.seconds, 50, "not the long transmission")
        self.main = int(self.show("MainPID"))
        self.assertTrue(self.off_record() is None and self.key_status().get("keyed") is True, "PTT is not on")
        print(f"{case}: ptt on, audio {self.seconds:g} s, deadline {self.playback_s:g} s", flush=True)

    def middle(self):
        time.sleep(max(0.0, self.on + self.ON_FOR_S - time.time()))
        self.assertIsNone(self.off_record(), "PTT was off before the act")

    def who(self, record):
        names = {self.watchdog: "gale-key-watchdog", self.main: "gale-key"}
        return names.get(record["pid"], "a gale-key started again")

    def restart_key(self):
        self.end(("key",), "stop")
        self.up(("key",))

    def nothing_again(self, case):
        time.sleep(self.WATCH_S)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)
        print(f"{case}: 1 key order in all, {self.WATCH_S} s after", flush=True)

    def failed(self, case, why):
        """The core shows the message as failed, and its reason holds `why`."""
        self.a.wait(lambda: self.state_of(self.msg) == "failed", "the message shown as failed", timeout=60)
        row = self.ok(cmd="get", id=self.msg)["messages"][0]
        print(f"{case}: the message: {row['state']}, {row.get('last_error')!r}", flush=True)
        self.assertIn(why, row.get("last_error") or "")

    def unkey_command(self):
        """The operator's `gale-key --unkey`, pointed at the stand's gale-key."""
        return subprocess.run(
            [sys.executable, "-I", os.path.join(REPO, "tools", "gale_key.py"), "--unkey", "--conf",
             self.a.p("gk/gale-key.conf"), "--unkey-socket", os.path.join(self.a.key_dir, "unkey.sock")],
            capture_output=True, text=True, timeout=30)

    def still_keyed_without_the_act(self, case, after_s):
        """The control: the same send, with nothing done to it, is keyed past the case's limit."""
        self.begin(f"{case}, control")
        time.sleep(max(0.0, self.on + after_s - time.time()))
        self.assertIsNone(self.off_record())
        self.assertIs(self.key_status().get("keyed"), True)
        print(f"{case}: control, still keyed {(time.time() - self.on):.1f} s after ptt on", flush=True)
        self.assertEqual(self.unkey_command().returncode, 0)
        self.a.wait(lambda: self.state_of(self.msg) == "failed", "the control's send ended", timeout=60)

    # -- the cases
    def killed(self, case, label):
        """gale-key's main process is killed. Its watchdog must clear the lines; who did is read from the port."""
        self.begin(case)
        self.middle()
        t0 = time.time()
        self.signal_main("SIGKILL")
        limit, again = self.UNKEY_S + self.ALLOW_S, float(self.unit_file["RestartSec"])
        off = self.wait_off(t0 + again)
        by_then = off is not None
        time.sleep(max(0.0, t0 + again - time.time()))  # the installed unit starts gale-key again after RestartSec
        self.restart_key()
        off = off or self.wait_off(time.time() + 5)
        cleared = "nobody" if off is None else self.who(off)
        ms = None if off is None else round((off["t"] - t0) * 1000)
        records = [(r["by"], r["event"], r.get("reason"), r.get("lines_low")) for r in self.keylog()
                   if r["event"].startswith("watchdog")]
        said = (f"{case} ({label}): SIGKILL to ptt off: {ms} ms, cleared by {cleared}, before the restart: {by_then}; "
                f"watchdog records: {records}")
        print(said, flush=True)
        if cleared != "gale-key-watchdog" or (off["t"] - t0) > limit:
            self.fail(f"not proved on a simulated port (a real port also has HUPCL). {said}")
        self.assertIn(("gale-key-watchdog", "watchdog-unkey", "gale-key ended without reporting PTT off", None),
                      records, said)
        self.assertIn(("gale-key-watchdog", "watchdog-unkey-done", None, True), records, said)
        self.assertEqual(self.logged("key-down"), [])
        self.failed(case, "restarted mid-key")  # docs/gale-tx.md, "A restart mid-key"
        self.nothing_again(case)

    def test_stuck_1_service_killed(self):
        self.killed("1", "the installed unit's KillMode and TimeoutStopSec: the proof that counts")
        self.still_keyed_without_the_act("1", self.ON_FOR_S + self.UNKEY_S + self.ALLOW_S)

    def test_stuck_1b_watchdog_own_act(self):
        """Not the installed unit: with the stand's KillMode systemd leaves the watchdog alive, so this shows only the
        watchdog's own act."""
        self.use_unit(installed=False)
        self.killed("1b", "the stand's KillMode: the watchdog's own act only")

    def ended_by_gale_key(self, case, t0, reason, why_in_message):
        """PTT off by gale-key itself, within its budget, for `reason`."""
        limit = self.UNKEY_S + self.ALLOW_S
        off = self.wait_off(t0 + 150)
        self.assertIsNotNone(off, "PTT stayed on")
        print(f"{case}: to ptt off: {(off['t'] - t0) * 1000:.0f} ms, by {self.who(off)}", flush=True)
        self.assertLessEqual(off["t"] - t0, limit)  # before the wait: a key cut too late may leave no key-down record
        self.a.wait(lambda: self.logged("key-down"), "the key-down record")
        down = self.logged("key-down")[0]
        print(f"{case}: {down['by']}: {down['reason']!r}", flush=True)
        self.assertEqual((self.who(off), down["by"], down["reason"]), ("gale-key", "gale-key", reason))
        self.assertEqual(self.logged("watchdog-unkey"), [])
        self.failed(case, why_in_message)

    def test_stuck_2_service_stopped(self):
        """docs/gale-tx.md: "The service stops cleanly on SIGTERM: a key in progress is cut, the lines are cleared,
        then the service exits." """
        self.begin("2")
        self.middle()
        t0 = time.time()
        subprocess.run(["systemctl", "--user", "stop", self.unit()], check=True, capture_output=True, timeout=60)
        took = time.time() - t0
        self.ended_by_gale_key("2", t0, "cut: SIGTERM", "SIGTERM")
        self.assertLess(took, float(self.unit_file["TimeoutStopSec"]), "the stop ran into systemd's time limit")
        self.assertEqual([r["by"] for r in self.logged("service-stop")], ["gale-key"])
        self.assertNotIn("Traceback", pathlib.Path(self.a.units.logdir, f"{self.a.kind('key')}.log").read_text())
        self.restart_key()
        self.nothing_again("2")
        self.still_keyed_without_the_act("2", self.ON_FOR_S + self.UNKEY_S + self.ALLOW_S)

    def test_stuck_3_unkey_command(self):
        """docs/gale-tx.md: "An unkey cuts a key in progress." """
        self.begin("3")
        self.middle()
        t0 = time.time()
        r = self.unkey_command()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIs(json.loads(r.stdout.splitlines()[-1]).get("cut"), True, r.stdout)
        self.ended_by_gale_key("3", t0, "cut: an unkey request", "an unkey request")
        self.assertIn(("gale-key", True), [(u["by"], u["lines_low"]) for u in self.logged("unkey-command")])
        self.restart_key()
        self.nothing_again("3")
        self.still_keyed_without_the_act("3", self.ON_FOR_S + self.UNKEY_S + self.ALLOW_S)

    def test_stuck_4_player_hangs(self):
        """The player (the stand's, not alsa's) no longer ends. PTT goes off at the audio's end, and never later than
        the playback deadline. What the message is shown as is printed, not judged."""
        self.begin("4")
        self.middle()
        self.stop_player()
        off = self.wait_off(self.on + self.playback_s + self.WATCHDOG_S + 10)
        self.assertIsNotNone(off, "PTT stayed on")
        self.a.wait(lambda: self.logged("key-down"), "the key-down record")
        down = self.logged("key-down")[0]
        on_for = off["t"] - self.on
        print(f"4: ptt on for {on_for:.2f} s (audio {self.seconds:g} s, deadline {self.playback_s:g} s), off by "
              f"{self.who(off)}; {down['by']}: {down['reason']!r}, exit {down['exit']}", flush=True)
        self.assertGreaterEqual(on_for, self.seconds, "cut before the audio's end: not this case")
        self.assertLessEqual(on_for, self.seconds + gale_key.PTT_SETTLE_S + self.AUDIO_END_S, down)
        self.assertLessEqual(on_for, self.playback_s + self.ALLOW_S, down)
        self.assertEqual((self.who(off), down["by"]), ("gale-key", "gale-key"))
        self.assertEqual(self.logged("watchdog-unkey"), [])
        self.a.wait(lambda: self.state_of(self.msg) in ("sent", "failed"), "the message settled", timeout=60)
        print(f"4: the message is shown as {self.state_of(self.msg)}: printed, not judged: see docs/gale-tx.md, "
              "result keyed", flush=True)
        self.restart_key()
        self.nothing_again("4")

    def test_stuck_4b_service_hangs(self):
        """gale-key itself hangs (SIGSTOP): only the watchdog is left. It acts at the playback deadline plus 2 s."""
        self.begin("4b")
        self.middle()
        self.addCleanup(self.signal_main, "SIGCONT", False)  # no stopped process is left, whatever fails
        self.signal_main("SIGSTOP")
        latest = self.playback_s + self.WATCHDOG_S + self.ALLOW_S
        off = self.wait_off(self.on + latest + 10)
        self.assertIsNotNone(off, "PTT stayed on")
        time.sleep(1)  # the watchdog writes its records after it has cleared the lines
        on_for = off["t"] - self.on
        records = [(r["by"], r["event"], r.get("reason"), r.get("lines_low")) for r in self.keylog()
                   if r["event"].startswith("watchdog")]
        print(f"4b: ptt on for {on_for:.2f} s (limit {latest:.2f} s), off by {self.who(off)}; {records}", flush=True)
        self.assertGreater(on_for, self.playback_s, "off before gale-key's own deadline: not the watchdog's limit")
        self.assertLessEqual(on_for, latest, records)
        self.assertEqual(self.who(off), "gale-key-watchdog")
        self.assertIn(("gale-key-watchdog", "watchdog-unkey", "the playback deadline plus 2 s passed", None), records)
        self.assertIn(("gale-key-watchdog", "watchdog-unkey-done", None, True), records)
        self.signal_main("SIGCONT")
        # The audio had played whole before the watchdog acted: result keyed (docs/gale-tx.md, "keyed only for a clean
        # key: keyed, played whole, PTT off sent").
        self.a.wait(lambda: self.state_of(self.msg) in ("sent", "failed"), "the message settled", timeout=60)
        print(f"4b: the message is shown as {self.state_of(self.msg)}; gale-key's own record: "
              f"{[r['reason'] for r in self.logged('key-down')]}", flush=True)
        self.assertEqual(self.state_of(self.msg), "sent")
        self.restart_key()
        self.nothing_again("4b")

    def test_stuck_4c_playback_deadline(self):
        """gale-key's own deadline: the sound card reports its start late (a status file in the stand's asound folder,
        as /proc/asound shows a running stream) and the player hangs, so the audio's end lies after the deadline."""
        self.begin("4c")
        pid = self.stop_player()
        folder = pathlib.Path(self.a.p("asound", "FAKECARD", "pcm0p"))
        self.assertFalse(folder.exists())
        self.addCleanup(shutil.rmtree, str(folder), True)
        time.sleep(max(0.0, self.on + self.LATE_CARD_S - time.time()))
        (folder / "sub0").mkdir(parents=True)
        (folder / "sub0" / "new").write_text(f"state: RUNNING\nowner_pid   : {pid}\n"
                                             f"trigger_time: {time.monotonic():.9f}\n")
        os.replace(folder / "sub0" / "new", folder / "sub0" / "status")
        latest = self.playback_s + self.AUDIO_END_S
        off = self.wait_off(self.on + self.playback_s + self.WATCHDOG_S + 10)
        self.assertIsNotNone(off, "PTT stayed on")
        self.a.wait(lambda: self.logged("key-down"), "the key-down record")
        down = self.logged("key-down")[0]
        on_for = off["t"] - self.on
        print(f"4c: ptt on for {on_for:.2f} s (deadline {self.playback_s:g} s), off by {self.who(off)}; "
              f"{down['by']}: {down['reason']!r}", flush=True)
        self.assertEqual((down["by"], down["reason"], down["exit"]),
                         ("gale-key", f"cut: playback deadline {self.playback_s:g} s", gale_key.EXIT_CUT))
        self.assertLessEqual(on_for, latest, down)
        self.assertEqual(self.who(off), "gale-key")
        self.assertEqual(self.logged("watchdog-unkey"), [])
        self.failed("4c", "playback deadline")
        self.restart_key()
        self.nothing_again("4c")


if __name__ == "__main__":
    unittest.main()
