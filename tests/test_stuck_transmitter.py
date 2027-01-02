#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A transmission is ended by an ordinary stop of gale-key and by the operator's unkey command; and gale-key makes no
disk sync between an order and PTT on, and its key-up line's sync does not hold the audio (issue #99). The real message
core, station controller, gale-key and its watchdog on station A of the T1 stand (tests/rt_stand.py), each case in the
middle of one long send. The radio, the PTT port (a plain file) and the player are simulated.

  python3 -I tests/test_stuck_transmitter.py       (in the assembled station tree)

It runs as CutChain of tests/test_setup_never_keys.py does, and borrows its helpers: only with GALE_CHAIN_MODEM and
GALE_CHAIN_WEB set, and never in a T0 unit. The full send with nothing done to it is that class's test_cut_1_control.

Not tested, by the owner's decision: gale-key killed hard while it keys. Run once on 2027-01-02: PTT off after 8 ms, by
the watchdog, which systemd then killed before it had written its record.

LIMITS OF THE PROOF. "PTT off" is what the fake port's file records. The player is the stand's aplay (a Python process
that lasts as long as the audio), not alsa's, and there is no sound card."""
import json
import os
import pathlib
import re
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
    # Nothing keys again, watched this long: over gale-key's PORT_RETRY_S 2 s and RECHECK_S 1 s, the controller's
    # GRANTS_POLL_S 2 s and the installed unit's RestartSec 2 s.
    WATCH_S = 12
    HELD_S = 0.6  # how long GUARD_KEYLOG_FSYNC (tests/test_gale_key.py GUARD) holds the key-up line's sync

    @classmethod
    def setUpClass(cls):
        import rt_stand
        cls.unit_file = installed_unit()
        cls.key_unit = []
        cls.enterClassContext(mock.patch.object(rt_stand, "subprocess", KeyUnit(cls)))
        SNK.StationChain.__dict__["setUpClass"].__func__(cls)

    def setUp(self):
        self.assertEqual((gale_key.UNKEY_BUDGET_S, gale_key.KEY_MARGIN_S), (self.UNKEY_S, self.DEADLINE_S))
        self.assertEqual(self.unit_file, {"KillMode": "mixed", "TimeoutStopSec": "15", "RestartSec": "2"})
        # The settings of gale-key's unit from its next start: the installed unit's. And test_gale_key's GUARD, under
        # which the stand runs gale-key, records each disk sync that gale-key asks for, and holds the key-up line's.
        type(self).key_unit = [*(f"{k}={self.unit_file[k]}" for k in ("KillMode", "TimeoutStopSec")),
                               "Environment=GUARD_SYNC_TRACE=1",
                               f"Environment=GUARD_KEYLOG_FSYNC={self.a.p('gk/state/keylog.jsonl')}"]

    # -- what is there
    def unit(self):
        return self.a.units.name(self.a.kind("key"))

    def show(self, prop):
        return subprocess.run(["systemctl", "--user", "show", "--value", f"--property={prop}", self.unit()],
                              capture_output=True, text=True, check=True, timeout=60).stdout.strip()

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

    # -- the steps
    def begin(self, case):
        """A station started again, the long send and its y; PTT on, proved. Sets the facts of this key."""
        self.released_station()
        self.assertEqual((self.show("KillMode"), self.show("TimeoutStopUSec")), (self.unit_file["KillMode"], "15s"))
        self.log_at = len(self.jsonl("gk/state/keylog.jsonl"))
        self.played_at, self.held_at = len(self.played()), len(self.held_syncs())
        self.msg, self.on = self.long_send()
        self.a.wait(lambda: self.logged("key-up"), "the key-up record")
        up = self.logged("key-up")[0]
        self.seconds, self.playback_s, self.watchdog = up["seconds"], up["playback_s"], up["watchdog_pid"]
        self.assertAlmostEqual(self.playback_s, self.seconds + self.DEADLINE_S, delta=0.01)
        self.assertGreater(self.seconds, 50, "not the long transmission")
        self.main = int(self.show("MainPID"))
        self.assertTrue(self.off_record() is None and self.key_status().get("keyed") is True, "PTT is not on")
        print(f"{case}: ptt on, audio {self.seconds:g} s, deadline {self.playback_s:g} s", flush=True)
        self.no_sync_before_ptt(case, up)
        self.held_sync_does_not_stall_audio(case)

    def no_sync_before_ptt(self, case, up):
        """Issue #99: a 4 KB fsync held 1.4 s inside a writeback burst on Gangleri. gale-key makes no fsync, fdatasync
        or sync from the order to PTT on (the key-up record's t_total_ms); its key-up writer syncs after."""
        syncs = [r for r in self.jsonl("key_guard.jsonl") if "sync" in r and r["pid"] == self.main]
        self.assertTrue([r for r in syncs if r["t"] < self.on], "no sync of gale-key recorded at all: the trace is off")
        order = self.on - up["t_total_ms"] / 1000
        print(f"{case}: order to ptt on {up['t_total_ms']:g} ms", flush=True)
        self.assertEqual([r for r in syncs if order <= r["t"] <= self.on], [], "gale-key synced to disk before PTT on")

    def played(self):
        """The player's own records, one for each start; no file before the first."""
        return self.jsonl("aplay.jsonl") if os.path.exists(self.a.p("aplay.jsonl")) else []

    def held_syncs(self):
        return [r for r in self.jsonl("key_guard.jsonl") if "keylog_sync_pid" in r]

    def held_sync_does_not_stall_audio(self, case):
        """Issue #99: the key-up line's sync is another process's, and the player starts while it is held."""
        self.a.wait(lambda: self.held_syncs()[self.held_at:], "the end of the held key-up sync")
        self.a.wait(lambda: self.played()[self.played_at:], "the player's start")
        held = self.held_syncs()[self.held_at:]
        self.assertEqual(len(held), 1, held)
        pid = held[0]["keylog_sync_pid"]
        # The guard writes the sync's time before it holds it; the player's own record has its start.
        sync = [r["t"] for r in self.jsonl("key_guard.jsonl") if "sync" in r and r["pid"] == pid and r["t"] >= self.on]
        self.assertEqual(len(sync), 1, sync)
        played = [r["start"] for r in self.played()[self.played_at:] if "start" in r]
        self.assertEqual(len(played), 1, played)
        print(f"{case}: after ptt on: the key-up line's sync at {(sync[0] - self.on) * 1000:.0f} ms, held for "
              f"{self.HELD_S * 1000:g} ms; the player's start at {(played[0] - self.on) * 1000:.0f} ms", flush=True)
        self.assertNotEqual(pid, self.main, "gale-key itself synced the key-up line")
        self.assertLess(played[0], sync[0] + self.HELD_S, "the player waited for the key-up line's sync")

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


if __name__ == "__main__":
    unittest.main()
