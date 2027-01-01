#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""EMCON stops and cuts a frame on a radio head (mARScom-station#178; docs/station-controller.md,
"EMCON on a radio head").

  PYTHONDONTWRITEBYTECODE=1 python3 tests/test_unit_cut.py

No Pi, no ssh and no radio are reached. The cut script of tools/radio_head.py runs for real, here,
against a fake Pi: a draws-ptt whose PTT pin is a file, a send program and players that are real
processes, and the transmit lock that is a real lock. The fake send program follows the order of the
Pi's draws-txwav: the lock, the TERM trap, the watchdog in a session of its own, go?, PTT on, the
player (aplay under timeout, or a client of the held player), PTT off, the tx line. The fake
draws-send copies the file under the name draws-send gives it, and answers go? by the go file.

With DRAWS_PI_BIN naming the directory of the Pi's own programs, RealPrograms and RealGo also run the real
draws-txwav and draws-ptt (RealGo: draws-send too) against a fake pinctrl and a fake aplay (optional: skipped
without it).
"""
import fcntl
import json
import re
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import gale_rx  # noqa: E402
import radio_head  # noqa: E402
import sis  # noqa: E402
import test_gale_rx as T  # noqa: E402
import test_radio_head as H  # noqa: E402

FAKE_PTT = r'''#!/bin/bash
d="$(cd "$(dirname "$0")" && pwd)"
case "${1:-}" in
    on) echo hi >"$d/pin"; echo "on $EPOCHREALTIME" >>"$d/ptt.log" ;;
    off)
        if [[ -e "$d/off-slow-once" ]]; then
            rm "$d/off-slow-once"; sleep 1.5; echo lo >"$d/pin"; echo "slow-off-done $EPOCHREALTIME" >>"$d/ptt.log"; exit 0
        fi
        if [[ -e "$d/off-hangs-once" ]]; then rm "$d/off-hangs-once"; sleep 30; fi
        [[ -e "$d/stuck-high" ]] || echo lo >"$d/pin"
        echo "off $EPOCHREALTIME" >>"$d/ptt.log" ;;
    status)
        [[ ! -e "$d/no-pin" ]] || exit 1
        level="$(cat "$d/pin" 2>/dev/null || echo lo)"
        echo "12: op -- pd | $level // GPIO12 = output" ;;
esac
'''

FAKE_TXWAV = r'''#!/bin/bash
set -euo pipefail
d="$(cd "$(dirname "$0")" && pwd)"
PTT="$d/draws-ptt"
[[ "${1:-}" == --ale-answer ]] && shift
exec 9>"${FAKE_LOCK:-$d/tx.lock}"
flock -n 9 || exit 1
CHILD=""
if [[ "${FAKE_PLAYER:-aplay}" == held ]]; then
    coproc HELD { exec 9>&- timeout --signal=KILL 60 python3 -I -c '
import signal, sys, time
if sys.argv[2]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(float(sys.argv[1]))
print("DONE", flush=True)
time.sleep(60)
' "${FAKE_AUDIO_S:-6}" "${FAKE_PLAYER_DEAF:-}"; }
    CHILD="$HELD_PID"
    out="${HELD[0]}"
fi
WATCHDOG=""
unkey() {
    "$PTT" off >&2 || true
    [[ -z "$WATCHDOG" || -n "${FAKE_DOG_LEFT:-}" ]] || kill "$WATCHDOG" 2>/dev/null || true
    [[ -z "$CHILD" ]] || kill "$CHILD" 2>/dev/null || true
    [[ -z "${FAKE_EXIT:-}" ]] || exit "$FAKE_EXIT"  # whatever ended it, it ends with this code
}
trap unkey EXIT
if [[ -n "${FAKE_TXWAV_DEAF:-}" ]]; then trap '' TERM HUP; else trap 'exit 143' TERM HUP; fi
setsid bash -c 'sleep "$1"; "$2" off' _ "${FAKE_DOG_S:-60}" "$PTT" </dev/null >/dev/null 2>&1 9>&- &
WATCHDOG=$!
echo "$WATCHDOG" >"$d/watchdog.pid"
echo "$$" >"$d/txwav.pid"
[[ -z "${FAKE_EARLY_EXIT:-}" ]] || exit "$FAKE_EARLY_EXIT"
sleep "${FAKE_BEFORE_GO_S:-0}"
if [[ "${DRAWS_TXWAV_GO:-0}" == 1 && -z "${FAKE_NO_ASK:-}" ]]; then
    echo "draws-txwav: go?"
    ans=""
    read -r -t 2 ans || true
    [[ "$ans" == go ]] || exit 4
fi
sleep "${FAKE_GO_TO_PTT_S:-0}"
[[ -z "${FAKE_REFUSED:-}" ]] || exit 3  # draws-ptt refuses PTT on
"$PTT" on
if [[ "${FAKE_PLAYER:-aplay}" == held ]]; then
    line=""
    read -r -t 60 -u "$out" line || true
    [[ "$line" == DONE ]] || exit 1
else
    timeout --signal=KILL 60 "$d/aplay" "${FAKE_AUDIO_S:-6}"
fi
"$PTT" off
[[ -n "${FAKE_NO_TX:-}" ]] || printf '{"event":"tx","ptt_off":"%s","audio_s":1.0,"player":"aplay"}\n' "$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)"
sleep "${FAKE_END_DELAY_S:-0}"
'''

FAKE_APLAY = r'''#!/bin/sh
[ -z "${FAKE_PLAYER_DEAF:-}" ] || trap '' TERM
echo $$ >"$(dirname "$0")/aplay.pid"
exec sleep "$1"
'''

# draws-send: the copy (FAKE_COPY_S), the Pi's remote shell in a session of its own (as sshd gives each
# order one), go? answered by the go file. FAKE_LOSE=1: the connection is lost once PTT is on: exit 11,
# and the Pi carries on.
FAKE_SEND = r'''#!/usr/bin/env python3
import json, os, shlex, shutil, signal, subprocess, sys, time
args = sys.argv[1:]
wav = args[-1]
pi = os.environ["FAKE_CUT_PI"]
spool = os.path.join(pi, "spool")
os.makedirs(spool, exist_ok=True)
go_file, go_wait = os.environ.get("DRAWS_SEND_GO"), os.environ.get("DRAWS_SEND_GO_WAIT")
with open(os.path.join(pi, "send.log"), "a") as f:
    f.write(json.dumps({"argv": args, "go": go_file, "go_wait": go_wait}) + "\n")
if os.environ.get("FAKE_NO_COPY"):  # draws-send's own end, before any copy
    sys.stderr.write("draws-send: PI_TX_SPOOL is not set\n")
    sys.exit(2)
base = os.path.splitext(os.path.basename(wav))[0][:60]
name = "send-%s-%d-%s.wav" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), os.getpid(), base)
time.sleep(float(os.environ.get("FAKE_COPY_S", "0")))
shutil.copyfile(wav, os.path.join(spool, name))
if not os.environ.get("FAKE_NO_MARK"):
    # FAKE_BANNER: a login banner of the Pi with no newline at its end, on the same pipe
    sys.stderr.write(("banner " if os.environ.get("FAKE_BANNER") else "") + "draws-copy-end %.6f\n" % time.time())
sys.stderr.flush()
remote = "cd %s || exit 10\ntrap 'rm -f -- %s' EXIT\n%s%s %s" % (
    shlex.quote(spool), name, "DRAWS_TXWAV_GO=1 " if go_file else "",
    shlex.quote(os.path.join(pi, "bin", "draws-txwav")), name)
p = subprocess.Popen(["bash", "-c", remote], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, text=True, start_new_session=True)
def answer():
    if not go_wait:
        return "go" if os.path.exists(go_file) else "stop"
    end = time.time() + 1.5
    while time.time() < end:
        try:
            with open(go_file) as f:
                first = f.readline().strip()
        except OSError:
            return "stop"
        if first in ("go", "stop"):
            return first
        time.sleep(0.005)
    return "stop"
def lose():
    end = time.time() + 10
    while time.time() < end:
        try:
            with open(os.path.join(pi, "bin", "pin")) as f:
                if f.read().strip() == "hi":
                    break
        except OSError:
            pass
        time.sleep(0.01)
    sys.exit(11)
if os.environ.get("FAKE_LOSE") and not go_file:
    lose()
for line in p.stdout:
    if line.strip() == "draws-txwav: go?":
        word = answer()
        if os.environ.get("FAKE_SIGPIPE"):  # the write of the answer to a connection that is gone
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGPIPE)
        p.stdin.write(word + "\n")
        p.stdin.flush()
        if os.environ.get("FAKE_LOSE"):
            lose()
    else:
        sys.stdout.write(line)
        sys.stdout.flush()
rc = p.wait()
time.sleep(float(os.environ.get("FAKE_HANG_S", "0")))
sys.exit(rc if rc >= 0 else 128 - rc)
'''

# ssh: a cut order runs the controller's own script here, against the fake Pi; every other order goes
# to tests/test_radio_head.py's fake (the tune and the gate).
FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
kind = a[-1].split("\n", 1)[0] if a else ""
if kind not in ("# gale-rx cut", "# gale-rx watch"):
    os.execv(os.environ["FAKE_OTHER_SSH"], [os.environ["FAKE_OTHER_SSH"]] + a)
pi = os.environ["FAKE_CUT_PI"]
if kind == "# gale-rx watch":
    with open(os.path.join(pi, "watch.log"), "a") as f:
        f.write(json.dumps({"argv": a[:-1], "at": time.time()}) + "\n")
    mode = os.environ.get("FAKE_WATCH")
    if os.environ.get("FAKE_MASTER_DEAD") and any(x.startswith("ControlPath=") for x in a):
        time.sleep(30)
    if mode == "dead":
        sys.exit(255)
    if mode:  # a watch that is ready, and then says this or nothing at all
        print("WATCH ready", flush=True)
        time.sleep(float(os.environ.get("FAKE_WATCH_STAY_S", "0.5")))  # still there at go?
        if mode != "silent":
            print(mode, flush=True)
        sys.exit(0)
    time.sleep(float(os.environ.get("FAKE_WATCH_DELAY_S", "0")))
    script = a[-1].replace("/etc/draws-station/station.env", os.path.join(pi, "station.env"))
    os.execvp("bash", ["bash", "-c", script])
log = os.path.join(pi, "cut.log")
n = sum(1 for _ in open(log)) if os.path.exists(log) else 0
with open(log, "a") as f:
    f.write(json.dumps({"argv": a[:-1], "at": time.time()}) + "\n")
if os.environ.get("FAKE_MASTER_DEAD") and any(x.startswith("ControlPath=") for x in a):
    time.sleep(30)
if n < int(os.environ.get("FAKE_CUT_FAIL_FIRST", "0")):
    sys.exit(255)
script = a[-1].replace("/etc/draws-station/station.env", os.path.join(pi, "station.env"))
script = script.replace("/usr/bin/python3", os.environ.get("FAKE_CUT_PYTHON") or "/usr/bin/python3")
os.execvp("bash", ["bash", "-c", script])
'''

KNOBS = ("FAKE_CUT_PI", "FAKE_OTHER_SSH", "FAKE_LOCK", "FAKE_PLAYER", "FAKE_AUDIO_S", "FAKE_PLAYER_DEAF",
         "FAKE_TXWAV_DEAF", "FAKE_GO_TO_PTT_S", "FAKE_END_DELAY_S", "FAKE_COPY_S", "FAKE_LOSE", "FAKE_MASTER_DEAD",
         "FAKE_CUT_FAIL_FIRST", "FAKE_CUT_PYTHON", "FAKE_HANG_S", "FAKE_WATCH", "FAKE_DOG_S", "FAKE_DOG_LEFT", "FAKE_EXIT", "FAKE_EARLY_EXIT",
         "FAKE_NO_TX", "FAKE_REFUSED", "FAKE_WATCH_DELAY_S",
         "FAKE_NO_COPY", "FAKE_SIGPIPE", "FAKE_BEFORE_GO_S", "FAKE_NO_ASK", "FAKE_NO_MARK", "FAKE_BANNER",
         "FAKE_WATCH_STAY_S")


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0] not in (b"Z", b"X")
    except OSError:
        return False


def until(cond, seconds=10, what="the condition"):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"{what} did not come within {seconds} s")


class FakePi:
    """The fake Pi and the upstream host's fakes in directory d; the knobs go into os.environ."""

    def __init__(self, case, d, other_ssh=None):
        self.case, self.d = case, d
        self.pi, self.bin = os.path.join(d, "cutpi"), os.path.join(d, "cutpi", "bin")
        os.makedirs(self.bin)
        for name, text in (("draws-ptt", FAKE_PTT), ("draws-txwav", FAKE_TXWAV), ("aplay", FAKE_APLAY)):
            H.write(os.path.join(self.bin, name), text, 0o755)
        self.send, self.ssh = os.path.join(d, "cut-draws-send"), os.path.join(d, "cut-ssh")
        H.write(self.send, FAKE_SEND, 0o755)
        H.write(self.ssh, FAKE_SSH, 0o755)
        H.write(os.path.join(self.pi, "station.env"), f"DRAWS_LOCK={self.bin}/tx.lock\n", 0o644)
        self.envfile = os.path.join(d, "cut-upstream.env")
        H.write(self.envfile, f"DRAWS_PI_HOST=test@pi\nPI_TXWAV={self.bin}/draws-txwav\n", 0o644)
        saved = {k: os.environ.get(k) for k in KNOBS}

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        case.addCleanup(restore)
        for k in KNOBS:
            os.environ.pop(k, None)
        os.environ["FAKE_CUT_PI"] = self.pi
        os.environ["FAKE_OTHER_SSH"] = other_ssh or "/bin/false"
        self.procs = []
        case.addCleanup(self.cleanup)

    def cleanup(self):
        for p in self.procs:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        # whatever a failed test left of the fake Pi's processes (a watchdog too)
        for n in os.listdir("/proc"):
            if n.isdigit() and int(n) != os.getpid():
                try:
                    with open(f"/proc/{n}/cmdline", "rb") as f:
                        if os.fsencode(self.bin) in f.read():
                            os.kill(int(n), signal.SIGKILL)
                except OSError:
                    pass
        for name in ("aplay.pid",):
            pid = self.read(name)
            if pid and alive(int(pid)):
                os.kill(int(pid), signal.SIGKILL)

    def start(self, argv, **env):
        """A process of the test's own, in a session of its own: a bystander."""
        p = subprocess.Popen(argv, env=dict(os.environ, **env), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                             cwd=self.bin)
        self.procs.append(p)
        return p

    def read(self, name):
        try:
            with open(os.path.join(self.bin, name)) as f:
                return f.read().strip()
        except OSError:
            return None

    def flag(self, name):
        H.write(os.path.join(self.bin, name), "x\n", 0o644)

    def pin(self):
        return self.read("pin") or "lo"

    def ptt(self):
        return [x.split() for x in (self.read("ptt.log") or "").splitlines()]

    def keyed_ever(self):
        return any(x[0] == "on" for x in self.ptt())

    def cuts(self):
        try:
            with open(os.path.join(self.pi, "cut.log")) as f:
                return [json.loads(x) for x in f]
        except OSError:
            return []

    def send_left(self):
        """The processes of the send that are still there: the send program and its player."""
        return [name for name in ("txwav.pid", "aplay.pid") if self.read(name) and alive(int(self.read(name)))]

    def wav(self, name="burst.wav", seconds=0.1):
        path = os.path.join(self.d, name)
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\0\0" * int(8000 * seconds))
        return path


class Driver(unittest.TestCase):
    """DrawsUnit.send with a Frame, and the cut script, against the fake Pi."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="cut-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.pi = FakePi(self, self.d)
        self.unit = radio_head.DrawsUnit(self.pi.envfile, send_bin=self.pi.send, env={"DRAWS_SSH": self.pi.ssh})
        self.logged = []
        self.patch("CUT_LIMIT_S", 4.0)
        self.patch("CUT_EVERY_S", 0.2)

    def patch(self, name, value):
        p = unittest.mock.patch.object(radio_head, name, value)
        p.start()
        self.addCleanup(p.stop)

    def frame(self, go_text=None):
        """go_text None: a go FIFO, answered by GoAnswer. Else a prepared reply's go file."""
        self.wav = self.pi.wav()
        self.go = self.wav + ".go"
        if go_text is None:
            radio_head.make_go(self.go)
        else:
            if os.path.exists(self.go):
                os.unlink(self.go)  # a FIFO left by the frame before would block the write
            H.write(self.go, go_text, 0o644)
        return radio_head.Frame(self.unit, self.go, log=lambda ev, **kw: self.logged.append((ev, kw)))

    def send(self, frame, **kw):
        """draws-send from a thread, as the controller runs it. Returns a function that waits for the Outcome."""
        got = []
        t = threading.Thread(target=lambda: got.append(
            self.unit.send(self.wav, 30, go=self.go, frame=frame, **kw)), daemon=True)
        t.start()

        def result(seconds=25):
            t.join(seconds)
            self.assertEqual(len(got), 1, "draws-send ended")
            return got[0]
        return result

    def on_air(self):
        until(lambda: self.pi.pin() == "hi", what="PTT on")

    def assert_cut(self, out, frame):
        self.assertEqual((out.emcon, out.keyed), ("cut", False), out.why)
        self.assertIn("cut on the air: ", out.why)
        self.assertTrue(frame.proven)
        self.assertEqual(self.pi.pin(), "lo")
        self.assertEqual(self.pi.send_left(), [], "neither the send program nor its player is left")

    def bystanders(self):
        """Programs that are not ours: another send by the same program, under another name and another
        lock; a player of its own; the held player's service."""
        other = self.pi.start(["bash", "-c", "trap '' PIPE; sleep 30; :", os.path.join(self.pi.bin, "draws-txwav"),
                               "send-20270101T000000Z-1-tx-" + "0" * 32 + ".wav"])
        player = self.pi.start(["sleep", "30"])
        service = self.pi.start([sys.executable, "-I", "-c", "import time; time.sleep(30)", "draws-txplay"])
        return [other, player, service]

    def cut_mid_frame(self, player):
        os.environ["FAKE_PLAYER"] = player
        others = self.bystanders()
        f = self.frame()
        result = self.send(f)
        self.on_air()
        watchdog = int(self.pi.read("watchdog.pid"))
        t0 = time.time()
        f.cut("EMCON is on")
        out = result()
        self.assert_cut(out, f)
        self.assertEqual(out.code, 143, "the send program's own TERM trap ran")
        self.assertFalse(os.path.exists(self.go))
        self.assertEqual([p.poll() for p in others], [None] * 3, "nothing else is stopped")
        off = next(float(x[1]) for x in self.pi.ptt() if x[0] == "off" and float(x[1]) > t0)
        self.assertLess(off - t0, 2.0, "PTT off after F11's order")
        print(f"\n  F11's order to PTT off here ({player}): {off - t0:.3f} s", file=sys.stderr)
        until(lambda: not alive(watchdog), what="the send program ends its own watchdog")

    def test_cut_in_the_middle_of_a_frame_with_aplay(self):
        self.cut_mid_frame("aplay")

    def test_cut_in_the_middle_of_a_frame_with_the_held_player(self):
        self.cut_mid_frame("held")

    def test_without_emcon_the_frame_is_sent_and_the_name_is_taken_away(self):
        os.environ["FAKE_AUDIO_S"] = "0.3"
        f = self.frame()
        out = self.send(f)()
        self.assertEqual((out.keyed, out.code, out.emcon), (True, 0, None), out.why)
        sent = json.loads(open(os.path.join(self.pi.pi, "send.log")).readline())
        self.assertEqual(sent["argv"], [os.path.join(self.d, f"tx-{f.token}.wav")])
        self.assertEqual(sent["go"], self.go)
        self.assertFalse(os.path.lexists(sent["argv"][0]))
        self.assertEqual(self.pi.cuts(), [])
        self.assertFalse(f.live)

    def test_f11_before_the_order_sends_nothing(self):
        f = self.frame()
        f.cut("EMCON is on")
        out = self.send(f)()
        self.assertEqual((out.emcon, out.keyed), ("not keyed", False))
        self.assertFalse(os.path.exists(os.path.join(self.pi.pi, "send.log")))
        self.assertEqual(self.pi.cuts(), [])

    def test_f11_during_the_copy_keys_nothing(self):
        os.environ["FAKE_COPY_S"] = "1.5"
        f = self.frame()
        result = self.send(f)
        until(lambda: os.path.exists(os.path.join(self.pi.pi, "send.log")), what="draws-send started")
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.emcon, out.keyed, out.code), ("not keyed", False, 4), out.why)
        self.assertFalse(self.pi.keyed_ever())

    def good_frame(self):
        """One frame that the Pi asks go? for and sends; what it left on the fake Pi is taken away."""
        os.environ["FAKE_AUDIO_S"] = "0.2"
        out = self.send(self.frame())()
        self.assertEqual(out.keyed, True, out.why)
        for name in ("ptt.log", "txwav.pid"):
            os.unlink(os.path.join(self.pi.bin, name))
        os.environ.pop("FAKE_AUDIO_S")

    def cut_before_go(self, seen=True):
        if seen:
            self.good_frame()
        os.environ["FAKE_BEFORE_GO_S"] = "3"
        f = self.frame()
        result = self.send(f)
        until(lambda: self.pi.read("txwav.pid"), what="the send program")
        time.sleep(0.3)
        f.cut("EMCON is on")
        out = result()
        self.assertFalse(f.go_written)
        self.assertFalse(self.pi.keyed_ever())
        return out

    def test_a_proven_cut_before_go_was_written_is_not_keyed(self):
        out = self.cut_before_go()
        self.assertEqual((out.emcon, out.keyed), ("not keyed", False), out.why)
        self.assertNotIn("on the air", out.why)
        self.assertNotIn(radio_head.HALTED_NOW, out.why)

    def test_a_cut_before_go_on_a_pi_never_seen_to_ask_stays_a_cut(self):
        out = self.cut_before_go(seen=False)
        self.assertEqual((out.emcon, out.keyed), ("cut", False), out.why)

    def test_a_pi_that_stops_asking_loses_the_mark_and_halts_nothing(self):
        self.good_frame()
        self.assertIn(self.unit.upstream_env, radio_head.PI_ASKS)
        os.environ.update(FAKE_NO_ASK="1", FAKE_AUDIO_S="0.2")
        out = self.send(self.frame())()
        self.assertEqual((out.code, out.keyed), (0, True), out.why)
        self.assertNotIn(self.unit.upstream_env, radio_head.PI_ASKS)
        self.assertEqual([kw["why_code"] for ev, kw in self.logged if ev == "unit-go"], ["pi-does-not-ask-go"])

    def test_an_error_on_a_pi_known_not_to_ask_is_not_known(self):
        os.environ.update(FAKE_NO_ASK="1", FAKE_AUDIO_S="0.2")
        self.assertEqual(self.send(self.frame())().keyed, True)  # exit 0, never asked: known not to ask
        os.environ.update(FAKE_EXIT="1", FAKE_NO_TX="1")  # then an end after PTT on with no transmit line
        out = self.send(self.frame())()
        self.assertEqual((out.code, out.keyed), (1, None), out.why)
        self.assertIn(radio_head.HALTED_NOW, out.why)

    def test_exit_2_after_go_with_the_copy_s_line_joined_or_lost_is_not_known(self):
        for name, knob in (("a banner before it", "FAKE_BANNER"), ("no such line", "FAKE_NO_MARK")):
            with self.subTest(name), unittest.mock.patch.dict(os.environ, {knob: "1"}):
                out = self.after_go_exit_2()
                self.assertEqual((out.code, out.keyed), (2, None), out.why)
                self.assertEqual(out.verified, knob == "FAKE_BANNER")

    def after_go_exit_2(self):
        os.environ.update(FAKE_EXIT="2", FAKE_AUDIO_S="0.2", FAKE_NO_TX="1")
        return self.send(self.frame())()

    def test_a_watch_that_ended_before_the_go_gives_no_go(self):
        os.environ.update(FAKE_WATCH="silent", FAKE_WATCH_STAY_S="0", FAKE_BEFORE_GO_S="1")
        out = self.send(self.frame())()
        self.assertEqual((out.code, out.keyed, out.why), (4, False, radio_head.WATCH_ENDED))
        self.assertFalse(self.pi.keyed_ever())

    def test_a_cut_before_go_with_no_proof_stays_not_known(self):
        self.pi.flag("no-pin")
        out = self.cut_before_go()
        self.assertEqual((out.emcon, out.keyed), ("not known", None), out.why)

    def test_f11_between_go_and_ptt_on_ends_in_a_cut(self):
        os.environ["FAKE_GO_TO_PTT_S"] = "3"
        f = self.frame()
        result = self.send(f)
        until(lambda: self.pi.read("txwav.pid"), what="the send program")
        time.sleep(0.5)  # go? is answered: the program is on its way to PTT on
        f.cut("EMCON is on")
        self.assert_cut(result(), f)
        time.sleep(3)
        self.assertFalse(self.pi.keyed_ever(), "PTT on never comes")

    def test_f11_just_after_ptt_on(self):
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        self.assert_cut(result(), f)

    def test_a_stop_that_fails_gives_ptt_off_and_is_never_sent(self):
        """The program that stops the send fails: PTT is off all the same, the send program runs on and ends with
        exit 0 and its tx line, and that is not "sent" and not "cut"."""
        os.environ.update(FAKE_CUT_PYTHON="/bin/false", FAKE_AUDIO_S="2")
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        until(lambda: self.pi.pin() == "lo", 2, "PTT off while the program still runs")
        out = result()
        self.assertEqual((out.emcon, out.keyed, out.code), ("not known", None, 0), out.why)
        self.assertIn("may have gone out", out.why)
        self.assertGreater(len(self.pi.cuts()), 1, "the cut is tried again")

    def test_a_send_program_and_a_player_that_ignore_term_are_killed(self):
        for player in ("aplay", "held"):
            with self.subTest(player=player):
                os.environ.update(FAKE_PLAYER=player, FAKE_TXWAV_DEAF="1", FAKE_PLAYER_DEAF="1")
                f = self.frame()
                result = self.send(f)
                self.on_air()
                watchdog = int(self.pi.read("watchdog.pid"))
                f.cut("EMCON is on")
                self.assert_cut(result(), f)
                self.assertFalse(alive(watchdog), "ended after the proof: it could cut a later frame")
                for name in ("txwav.pid", "aplay.pid", "watchdog.pid"):
                    try:
                        os.unlink(os.path.join(self.pi.bin, name))
                    except OSError:
                        pass

    def test_the_watchdog_of_a_killed_send_program_stays_while_the_pin_is_high(self):
        os.environ.update(FAKE_TXWAV_DEAF="1", FAKE_PLAYER_DEAF="1")
        self.pi.flag("stuck-high")
        f = self.frame()
        result = self.send(f)
        self.on_air()
        watchdog = int(self.pi.read("watchdog.pid"))
        f.cut("EMCON is on")
        self.assertEqual(result().emcon, "not known")
        self.assertTrue(alive(watchdog), "with no proof it is still a guard")
        os.kill(watchdog, signal.SIGKILL)

    def test_term_alone_that_leaves_the_watchdog_ends_it_and_the_next_frame_keeps_ptt(self):
        """TERM only, the script's output closed, and the send program's trap does not end its watchdog. Frame B
        is on the air when that watchdog would fire."""
        os.environ.update(FAKE_AUDIO_S="8", FAKE_DOG_LEFT="1", FAKE_DOG_S="4")
        a = self.frame()
        result = self.send(a)
        self.on_air()
        watchdog = int(self.pi.read("watchdog.pid"))
        other = self.pi.start(["bash", "-c", 'sleep "$1"; "$2" off', "_", "60", os.path.join(self.pi.bin, "draws-ptt")])
        script = radio_head.CUT_PI_SCRIPT.replace("/etc/draws-station/station.env",
                                                  os.path.join(self.pi.pi, "station.env"))
        read, write = os.pipe()
        os.close(read)
        try:
            subprocess.run(["bash", "-c", f"set -- {a.token} {shlex.quote(self.pi.bin + '/draws-txwav')}\n{script}"],
                           stdin=subprocess.DEVNULL, stdout=write, stderr=write, timeout=20)
        finally:
            os.close(write)
        result()
        self.assertFalse(alive(watchdog), "ended after the proof")
        self.assertIsNone(other.poll(), "another frame's watchdog is never touched")
        os.environ.update(FAKE_AUDIO_S="6", FAKE_DOG_LEFT="", FAKE_DOG_S="60")
        before = time.time()
        out = self.send(self.frame())()
        self.assertEqual(out.keyed, True, out.why)
        on, off = [float(x[1]) for x in self.pi.ptt() if float(x[1]) > before][:2]
        self.assertGreater(off - on, 5.8, "frame B kept PTT")

    def test_a_later_cut_order_ends_the_watchdog_that_an_earlier_one_noted(self):
        os.environ.update(FAKE_DOG_LEFT="1", FAKE_AUDIO_S="8")
        self.pi.flag("no-pin")  # the first order has no proof, so the watchdog stays
        f = self.frame()
        result = self.send(f)
        self.on_air()
        watchdog = int(self.pi.read("watchdog.pid"))
        f.cut("EMCON is on")
        until(lambda: any(ev == "unit-cut" for ev, _kw in self.logged), what="the first order's answer")
        self.assertTrue(alive(watchdog))
        os.unlink(os.path.join(self.pi.bin, "no-pin"))
        result()
        until(lambda: not alive(watchdog), what="a later order ends it, with no send program left")

    def test_a_ptt_off_that_hangs_is_given_again(self):
        f = self.frame()
        result = self.send(f)
        self.on_air()
        self.pi.flag("off-hangs-once")
        f.cut("EMCON is on")
        self.assert_cut(result(), f)

    def test_a_pin_that_cannot_be_read_is_not_known_and_is_tried_again(self):
        self.pi.flag("no-pin")
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.emcon, out.keyed), ("not known", None), out.why)
        self.assertGreater(len(self.pi.cuts()), 1)
        self.assertEqual({k["pin"] for e, k in self.logged if e == "unit-cut"}, {None})

    def test_a_pin_that_stays_high_is_not_known(self):
        self.pi.flag("stuck-high")
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.emcon, out.keyed), ("not known", None), out.why)
        self.assertEqual({k["pin"] for e, k in self.logged if e == "unit-cut"}, {"hi"})

    def test_a_pin_that_reads_again_proves_the_cut(self):
        self.pi.flag("no-pin")
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        until(lambda: self.pi.cuts(), what="a first cut order")
        time.sleep(0.5)
        os.unlink(os.path.join(self.pi.bin, "no-pin"))
        self.assert_cut(result(), f)

    def test_a_lock_that_another_send_holds_is_not_known(self):
        f = self.frame()
        result = self.send(f)
        self.on_air()
        holder = self.pi.start(["flock", os.path.join(self.pi.bin, "other.lock"), "sleep", "30"])
        H.write(os.path.join(self.pi.pi, "station.env"), f"DRAWS_LOCK={self.pi.bin}/other.lock\n", 0o644)
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.emcon, out.keyed), ("not known", None), out.why)
        self.assertEqual({k["lock"] for e, k in self.logged if e == "unit-cut"}, {"held"})
        self.assertIsNone(holder.poll())

    def test_cut_orders_that_fail_are_made_again(self):
        os.environ["FAKE_CUT_FAIL_FIRST"] = "2"
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        self.assert_cut(result(), f)
        self.assertEqual(len(self.pi.cuts()), 3)

    def test_a_held_connection_that_hangs_does_not_hold_the_cut(self):
        """The real limits: PTT is off in about CUT_HEDGE_S, by a second order over its own connection, which
        proves the cut. The first one is never answered, so the result waits until its script cannot run."""
        os.environ["FAKE_MASTER_DEAD"] = "1"
        run = tempfile.mkdtemp(dir=self.d)
        os.chmod(run, 0o700)
        f = self.frame()
        result = self.send(f)
        self.on_air()
        self.unit.hold = radio_head.Hold(os.path.join(run, "m.ssh"))
        if self.unit.hold.refusal() is not None:
            self.skipTest("the test's directory is too long for a Unix socket")
        before = time.time()
        f.cut("EMCON is on")
        until(lambda: self.pi.pin() == "lo", 3, "PTT off")
        off = next(float(x[1]) for x in self.pi.ptt() if x[0] == "off" and float(x[1]) > before) - before
        print(f"\n  held connection hung: F11's order to PTT off here: {off:.3f} s", file=sys.stderr)
        out = result(40)
        self.assertGreater(time.time() - before, radio_head.CUT_ORDER_TIMEOUT_S + radio_head.CUT_LOST_S - 1)
        self.assertEqual((out.emcon, out.keyed), ("cut", False), out.why)
        argvs = [c["argv"] for c in self.pi.cuts()]
        self.assertTrue(any(x.startswith("ControlPath=") for x in argvs[0]))
        self.assertFalse(any(x.startswith("ControlPath=") for x in argvs[1]))

    def test_the_connection_of_the_send_is_lost_and_the_cut_still_stops_the_pi(self):
        os.environ["FAKE_LOSE"] = "1"
        f = self.frame()
        out = self.send(f)()
        self.assertEqual((out.keyed, out.code, out.emcon), (None, 11, None), out.why)
        self.assertTrue(f.live, "the frame may still be on the air")
        self.assertEqual(self.pi.pin(), "hi")
        f.cut("EMCON is on")
        until(f.settled.is_set, what="the cut")
        self.assertTrue(f.proven)
        self.assertEqual((self.pi.pin(), self.pi.send_left()), ("lo", []))

    def test_emcon_after_the_pi_s_ptt_off_is_run_to_its_end(self):
        os.environ.update(FAKE_AUDIO_S="0.2", FAKE_END_DELAY_S="2")
        f = self.frame()
        result = self.send(f)
        until(lambda: self.pi.keyed_ever() and self.pi.pin() == "lo", what="the Pi's PTT off")
        time.sleep(0.2)
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.emcon, out.keyed), ("run to its end", True), out.why)

    def next_frame_keeps_ptt(self, a):
        """Frame B directly after A's result: no order of A's cut is left, and B keeps PTT to its own end."""
        self.assertTrue(a.settled.is_set(), "A has no result before its cut orders have stopped")
        orders = len(self.pi.cuts())
        os.environ.update(FAKE_AUDIO_S="1.5", FAKE_END_DELAY_S="0", FAKE_COPY_S="0")
        before = time.time()
        b = self.frame()
        out = self.send(b)()
        self.assertEqual(out.keyed, True, out.why)
        on, off = [float(x[1]) for x in self.pi.ptt() if float(x[1]) > before][:2]
        self.assertGreater(off - on, 1.4, "nothing of A's cut took B's PTT")
        self.assertEqual(len(self.pi.cuts()), orders)

    def test_the_frame_after_one_that_ran_to_its_end_keeps_ptt(self):
        os.environ.update(FAKE_AUDIO_S="0.2", FAKE_END_DELAY_S="2")
        a = self.frame()
        result = self.send(a)
        until(lambda: self.pi.keyed_ever() and self.pi.pin() == "lo", what="the Pi's PTT off")
        time.sleep(0.2)
        a.cut("EMCON is on")
        self.assertEqual(result().emcon, "run to its end")
        self.next_frame_keeps_ptt(a)

    def test_the_frame_after_one_that_was_not_keyed_keeps_ptt(self):
        os.environ["FAKE_COPY_S"] = "1"
        a = self.frame()
        result = self.send(a)
        until(lambda: os.path.exists(os.path.join(self.pi.pi, "send.log")), what="draws-send started")
        a.cut("EMCON is on")
        self.assertEqual(result().emcon, "not keyed")
        self.next_frame_keeps_ptt(a)

    def test_the_script_stops_the_send_program_with_its_output_closed(self):
        """A connection that is lost during the cut: no line the script cannot say ends it."""
        os.environ["FAKE_AUDIO_S"] = "8"
        f = self.frame()
        result = self.send(f)
        self.on_air()
        script = radio_head.CUT_PI_SCRIPT.replace("/etc/draws-station/station.env",
                                                  os.path.join(self.pi.pi, "station.env"))
        read, write = os.pipe()
        os.close(read)
        try:
            subprocess.run(["bash", "-c", f"set -- {f.token} {shlex.quote(self.pi.bin + '/draws-txwav')}\n{script}"],
                           stdin=subprocess.DEVNULL, stdout=write, stderr=write, timeout=20)
        finally:
            os.close(write)
        until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), 4, "PTT off and nothing left")
        result()

    def test_a_draws_send_that_never_ends_is_ended_after_the_cut(self):
        os.environ.update(FAKE_AUDIO_S="8", FAKE_HANG_S="60")
        self.patch("CUT_END_S", 0.5)
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        self.assert_cut(result(8), f)

    def test_a_cut_frame_that_ends_with_a_code_from_before_ptt_on_is_not_called_unkeyed(self):
        for code in ("2", "3"):
            with self.subTest(code=code):
                os.environ["FAKE_EXIT"] = code
                f = self.frame()
                result = self.send(f)
                self.on_air()
                f.cut("EMCON is on")
                out = result()
                self.assertEqual(out.code, int(code))
                self.assert_cut(out, f)

    def test_with_no_proof_of_the_cut_such_a_code_is_not_known(self):
        os.environ.update(FAKE_EXIT="2", FAKE_AUDIO_S="1", FAKE_CUT_PYTHON="/bin/false")
        self.patch("CUT_LIMIT_S", 1.0)
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.code, out.keyed, out.emcon), (2, None, "not known"), out.why)
        self.assertNotIn("nothing was keyed", out.why)

    def after_go(self, code, watch=None):
        """draws-txwav gets "go", keys, and ends with code; watch: what this frame's watch says."""
        os.environ.update(FAKE_EXIT=code, FAKE_AUDIO_S="0.5", FAKE_NO_TX="1")
        if watch:
            os.environ["FAKE_WATCH"] = watch
        out = self.send(self.frame())()
        self.assertTrue(self.pi.keyed_ever())
        return out

    def test_exit_2_after_go_with_no_cut_is_not_known(self):
        out = self.after_go("2")
        self.assertEqual((out.code, out.keyed, out.emcon), (2, None, None), out.why)
        self.assertIn(radio_head.HALTED_NOW, out.why)

    def test_exit_3_after_go_with_no_cut_is_draws_ptt_refusing(self):
        os.environ["FAKE_REFUSED"] = "1"
        out = self.send(self.frame())()
        self.assertEqual((out.code, out.keyed), (3, False), out.why)
        self.assertFalse(self.pi.keyed_ever())

    def test_a_result_with_a_transmit_line_is_never_unkeyed(self):
        for code in ("2", "3", "4", "10"):
            with self.subTest(code=code):
                os.environ.update(FAKE_EXIT=code, FAKE_AUDIO_S="0.2")
                out = self.send(self.frame())()
                self.assertEqual((out.code, out.keyed), (int(code), None), out.why)

    def test_exit_2_or_3_after_go_and_the_watch_s_cut_is_not_known(self):
        for code in ("2", "3"):
            with self.subTest(code=code):
                out = self.after_go(code, "WATCH cut")
                self.assertEqual((out.code, out.keyed, out.emcon), (int(code), None, "not known"), out.why)
                self.assertTrue(out.why.startswith(radio_head.WATCH_CUT), out.why)

    def test_exit_2_of_a_frame_not_asked_on_a_pi_never_seen_to_ask_is_not_known(self):
        os.environ.update(FAKE_NO_ASK="1", FAKE_AUDIO_S="0.2", FAKE_NO_TX="1")
        os.environ["FAKE_EXIT"] = "2"
        out = self.send(self.frame())()
        self.assertEqual((out.code, out.keyed), (2, None), out.why)
        self.assertIn(radio_head.HALTED_NOW, out.why)

    def test_keying_off_on_the_first_frame_is_not_keyed_and_does_not_halt(self):
        os.environ["FAKE_EARLY_EXIT"] = "3"  # the interlock check comes before go?
        out = self.send(self.frame())()
        self.assertEqual((out.code, out.keyed), (3, False), out.why)
        self.assertNotIn(radio_head.HALTED_NOW, out.why)
        self.assertFalse(self.pi.keyed_ever())

    def test_exit_2_before_go_was_written_keys_nothing_watch_s_cut_or_not(self):
        self.good_frame()  # this Pi asks go?
        os.environ["FAKE_EARLY_EXIT"] = "2"
        for watch in (None, "WATCH cut"):
            with self.subTest(watch=watch):
                if watch:
                    os.environ["FAKE_WATCH"] = watch
                out = self.send(self.frame())()
                self.assertEqual((out.code, out.keyed), (2, False), out.why)
                self.assertFalse(self.pi.keyed_ever())

    def test_with_no_thread_to_answer_go_the_send_ends_not_keyed(self):
        f = self.frame()
        t0 = time.monotonic()
        with unittest.mock.patch.object(radio_head, "GoAnswer", side_effect=RuntimeError("no thread")):
            out = self.send(f)(8)
        self.assertEqual(out.keyed, False, out.why)
        self.assertLess(time.monotonic() - t0, 6.0)
        self.assertFalse(self.pi.keyed_ever())

    def test_a_go_answer_that_fails_ends_the_send_not_keyed(self):
        f = self.frame()
        t0 = time.monotonic()
        with unittest.mock.patch.object(threading, "excepthook", lambda a: None), \
                unittest.mock.patch.object(radio_head.GoAnswer, "_go", side_effect=ZeroDivisionError):
            out = self.send(f)(8)
        self.assertEqual(out.keyed, False, out.why)
        self.assertLess(time.monotonic() - t0, 6.0)
        self.assertFalse(self.pi.keyed_ever())

    def test_a_prepared_reply_keeps_its_timed_go(self):
        os.environ["FAKE_AUDIO_S"] = "0.2"
        f = self.frame("wait\n")
        result = self.send(f, ale_answer=False, go_wait=True)
        time.sleep(0.5)
        self.assertFalse(self.pi.keyed_ever(), "held until go")
        with open(self.go, "r+") as fh:
            fh.write("go\n")
            fh.truncate()
        self.assertEqual(result().keyed, True)

    def test_f11_while_a_prepared_reply_waits_for_its_go(self):
        f = self.frame("wait\n")
        result = self.send(f, go_wait=True)
        until(lambda: self.pi.read("txwav.pid"), what="the send program")
        f.cut("EMCON is on")
        out = result()
        self.assertEqual(out.keyed, False, out.why)
        self.assertFalse(self.pi.keyed_ever())

    def test_the_cut_script_does_not_stop_the_order_s_own_shell_or_itself(self):
        """The remote shell of the send holds the file's name in its one long argument: it stays, and it ends with
        the send program's status."""
        f = self.frame()
        result = self.send(f)
        self.on_air()
        f.cut("EMCON is on")
        out = result()
        self.assertEqual(out.code, 143, "not the shell's own death by a signal")
        self.assertEqual(os.listdir(os.path.join(self.pi.pi, "spool")), [], "its trap removed the file")


class ControllerCall(unittest.TestCase):
    """An ALE call's frame, through gale-rx's own order (unit_ale_order), its watch and its end."""

    def setUp(self):
        T.UnitAleGrant.setUp(self)
        self.pi = FakePi(self, self.d)
        self.r.cat = radio_head.DrawsUnit(self.pi.envfile, send_bin=self.pi.send, env={"DRAWS_SSH": self.pi.ssh})

    call = T.UnitAleGrant.call
    call_claim = T.UnitAleGrant.call_claim
    call_order = T.UnitAleGrant.call_order
    frame = T.UnitAleGrant.frame
    OWN = T.UnitAleGrant.OWN

    def order(self, state="calling"):
        f = self.frame()
        self.r.ale.frames = {7: {"state": state}}
        self.call("unit_ale_order", 7, dict(self.call_claim(), claim="C1"), self.call_order(f))
        return f

    grant = T.UnitAleGrant.grant
    answer_order = T.UnitAleGrant.order
    claim = T.UnitAleGrant.claim

    def answer(self):
        """The answer to a call to this station, under the ale grant."""
        self.grant()
        f = self.frame()
        self.r.ale.frames = {7: {"state": "responding"}}
        self.call("unit_ale_order", 7, dict(self.claim(), claim="C1"), self.answer_order(f))
        return f

    def sent(self):
        with open(os.path.join(self.pi.pi, "send.log")) as f:
            return json.loads(f.readline())

    def no_go_for_answers(self):
        """ANSWER_ASKS_GO off: the way back, and what holds for a frame whose go file cannot be removed."""
        p = unittest.mock.patch.object(gale_rx, "ANSWER_ASKS_GO", False)
        p.start()
        self.addCleanup(p.stop)

    def slow_copy_is_cut(self, order):
        """A frame with no go? that still starts after EMCON: cut on the Pi, and never "cut" before that."""
        self.no_go_for_answers()
        os.environ.update(FAKE_COPY_S="2", FAKE_AUDIO_S="8")
        order()
        until(lambda: os.path.exists(os.path.join(self.pi.pi, "send.log")), what="draws-send started")
        self.emcon = gale_rx.EMCON_ON_WHY
        until(lambda: self.pi.cuts(), what="a cut order during the copy")
        self.assertIsNone(self.sent()["go"], "no go?: the orders to the Pi are those of the base")
        until(self.pi.keyed_ever, what="the frame reaches the Pi")
        on = float(next(x[1] for x in self.pi.ptt() if x[0] == "on"))
        self.assertEqual([k for e, k in self.events if e == "unit-cut" and k["ok"]], [], "never cut before that")
        until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), 4, "the cut of the started frame")
        off = next(float(x[1]) for x in self.pi.ptt() if x[0] == "off" and float(x[1]) > on)
        print(f"\n  a frame with no go?: on the air {off - on:.3f} s here", file=sys.stderr)
        self.ended("cut")

    def test_emcon_on_and_off_at_once_still_ends_the_links(self):
        os.environ["FAKE_AUDIO_S"] = "8"
        self.order()
        until(self.pi.keyed_ever, what="the frame on the air")
        self.emcon = gale_rx.EMCON_ON_WHY
        until(lambda: any(f.ordered.is_set() for f in self.r.unit_frames), what="the watch's cut")
        self.emcon = None
        until(lambda: self.r.arq_emcon_on, 2, "the loop is told to end the links")
        self.ended("cut")

    def test_a_core_that_does_not_answer_cuts_and_ends_no_link(self):
        os.environ["FAKE_AUDIO_S"] = "8"
        self.order()
        until(self.pi.keyed_ever, what="the frame on the air")
        self.emcon = "the core does not answer"
        self.ended("cut")
        self.assertFalse(self.r.arq_emcon_on)

    def only_go_sees(self, word):
        """The core's word reaches the question at go? and no other (the revoke is lost, F11 at the last moment)."""
        self.r.emcon_refusal = lambda short=False, **at_go: word if at_go else None

    def test_f11_that_only_the_question_at_go_finds_keys_nothing(self):
        self.only_go_sees(gale_rx.EMCON_ON_WHY)
        self.order()
        self.ended("not keyed")
        self.assertFalse(self.pi.keyed_ever())
        self.assertTrue(self.r.arq_emcon_on)

    def test_a_core_silent_at_go_keys_nothing_and_ends_no_link(self):
        self.only_go_sees("the core does not answer")
        self.order()
        self.ended("not keyed")
        self.assertFalse(self.pi.keyed_ever())
        self.assertFalse(self.r.arq_emcon_on)

    def test_a_raising_tuner_leaves_no_frame(self):
        with unittest.mock.patch.object(gale_rx, "unit_tuner", side_effect=RuntimeError("tuner")), \
                unittest.mock.patch.object(threading, "excepthook", lambda a: None):
            self.order()
            until(lambda: not self.r.unit_frames, 5, "the frame is ended")

    def answers_are_not_keyed(self, order):
        os.environ.update(FAKE_COPY_S="1", FAKE_AUDIO_S="2")
        order()
        until(lambda: os.path.exists(os.path.join(self.pi.pi, "send.log")), what="draws-send started")
        self.assertIsNotNone(self.sent()["go"], "it asks go?")
        self.emcon = gale_rx.EMCON_ON_WHY
        self.ended("not keyed")
        self.assertFalse(self.pi.keyed_ever())

    def test_f11_during_the_copy_of_an_answer_keys_nothing(self):
        self.answers_are_not_keyed(self.answer)

    def test_f11_during_the_copy_of_an_acknowledgment_keys_nothing(self):
        self.answers_are_not_keyed(lambda: self.order("acknowledging"))

    def test_answers_ask_the_core_at_go_with_the_short_limit(self):
        for state, quick in (("responding", True), ("acknowledging", True), ("calling", False)):
            with self.subTest(state=state):
                asked = []
                self.r.emcon_refusal = lambda short=False, **at_go: asked.append(at_go) if at_go else None
                os.environ["FAKE_AUDIO_S"] = "0.2"
                self.answer() if state == "responding" else self.order(state)
                until(lambda: self.r.done, 20, "the frame's end")
                self.r.done.pop(0)
                self.assertEqual(asked, [{"limit": gale_rx.UNIT_GO_QUICK_S if quick else gale_rx.UNIT_GO_ASK_S}])

    def test_the_channel_reply_asks_the_core_at_go_with_the_short_limit(self):
        self.grant()
        f = self.frame()
        self.r.ale.frames = {7: {"state": "channel-reply"}}
        claim, mode = dict(self.claim(), claim="C1", owner="ale"), gale_rx.services.ALE_FOLLOW_ON_MODE
        order = dict(self.answer_order(f), standing=mode,
                     ale_follow_on={"to": "TOWN1", "peer": "TPEER1"})
        self.r.ale.proc.address = "TOWN1"  # the reply grant: addresses of an AQC link, 6 characters at most
        self.r.grants[claim["service"]] = {mode, gale_rx.ANSWER_MODE}
        self.r.tables[claim["service"]]["messages"]["automatic_modes"] += [mode]
        asked = []
        self.r.emcon_refusal = lambda short=False, **at_go: asked.append(at_go) if at_go else None
        os.environ["FAKE_AUDIO_S"] = "0.2"
        self.call("unit_ale_order", 7, claim, order)
        self.assertEqual([k.get("why") for e, k in self.events if e == "ale-frame-refused"], [])
        until(lambda: self.r.done, 20, "the frame's end")
        self.assertEqual(asked, [{"limit": gale_rx.UNIT_GO_QUICK_S}])

    def test_emcon_during_the_copy_of_an_answer(self):
        self.slow_copy_is_cut(self.answer)

    def test_emcon_during_the_copy_of_an_acknowledgment(self):
        self.slow_copy_is_cut(lambda: self.order("acknowledging"))

    def test_a_lost_connection_before_the_cut_of_an_answer_is_not_known(self):
        """No go?, the connection lost, and no order finds the program: never "cut"."""
        self.no_go_for_answers()
        p = unittest.mock.patch.object(radio_head, "CUT_LIMIT_S", 2.0)
        p.start()
        self.addCleanup(p.stop)
        os.environ.update(FAKE_COPY_S="1", FAKE_LOSE="1", FAKE_AUDIO_S="0.2", FAKE_CUT_PYTHON="/bin/false")
        self.answer()
        until(lambda: os.path.exists(os.path.join(self.pi.pi, "send.log")), what="draws-send started")
        self.emcon = gale_rx.EMCON_ON_WHY
        self.ended("not known")

    def ended(self, emcon):
        until(lambda: self.r.done, 20, "the frame's end")
        _tag, n, _sent, out, _why = self.r.done.pop(0)
        self.call("unit_ale_done", n, out)
        self.assertEqual(out.emcon, emcon, out.why)
        self.assertIn(emcon.replace(" ", "-"), [k.get("why_code") for e, k in self.events if e == "unit-send"])
        self.assertFalse(self.done_calls[-1][1]["keyed"])
        self.assertIn("EMCON", self.done_calls[-1][1]["reason"])

    def test_emcon_cuts_a_call_s_frame_on_the_air(self):
        f = self.order()
        until(lambda: self.pi.pin() == "hi", what="PTT on")
        t0 = time.time()
        self.emcon = gale_rx.EMCON_ON_WHY
        self.ended("cut")
        self.assertEqual((self.pi.pin(), self.pi.send_left()), ("lo", []))
        off = next(float(x[1]) for x in self.pi.ptt() if x[0] == "off" and float(x[1]) > t0)
        print(f"\n  EMCON on in the core to PTT off here (the watch's question): {off - t0:.3f} s", file=sys.stderr)
        self.assertLess(off - t0, 2.5)
        self.assertFalse(os.path.exists(f + ".go"))
        until(lambda: not self.r.unit_frames, what="the frame leaves the list")

    def test_a_core_that_does_not_answer_cuts_too(self):
        self.order()
        until(lambda: self.pi.pin() == "hi", what="PTT on")
        self.emcon = "the core does not answer its status: EMCON cannot be checked, so nothing is sent"
        self.ended("cut")
        self.assertIn("could not be checked", self.done_calls[-1][1]["reason"])

    def test_emcon_during_the_copy_of_a_call_keys_nothing(self):
        os.environ["FAKE_COPY_S"] = "2.5"
        self.order()
        time.sleep(0.3)
        self.emcon = gale_rx.EMCON_ON_WHY
        self.ended("not keyed")
        self.assertFalse(self.pi.keyed_ever())

    def test_the_core_s_revoke_asks_at_once(self):
        self.patch_every(30.0)
        self.order()
        until(lambda: self.pi.pin() == "hi", what="PTT on")
        self.emcon = gale_rx.EMCON_ON_WHY
        self.r.unit = lambda: True
        self.call("req_keyer", {"cmd": "revoke", "mode": "all"})
        self.ended("cut")

    def patch_every(self, value):
        p = unittest.mock.patch.object(gale_rx, "UNIT_CUT_EVERY_S", value)
        p.start()
        self.addCleanup(p.stop)

    def test_the_5066_watch_s_emcon_cuts_every_frame(self):
        self.patch_every(30.0)
        self.order()
        until(lambda: self.pi.pin() == "hi", what="PTT on")
        self.r.emcon_own_links, self.r.arq_link_held = lambda: [], lambda: False
        self.call("arq_emcon_end")
        self.ended("cut")

    def test_without_emcon_a_call_s_frame_is_sent(self):
        os.environ["FAKE_AUDIO_S"] = "0.3"
        f = self.order()
        until(lambda: self.r.done, 20, "the frame's end")
        out = self.r.done[0][3]
        self.assertEqual((out.keyed, out.emcon), (True, None), out.why)
        self.assertEqual(self.pi.cuts(), [])
        self.assertFalse(os.path.exists(f + ".go"))
        until(lambda: not self.r.unit_frames, what="the frame leaves the list")

    def test_the_length_limit_for_a_message_an_ale_frame_and_a_5066_frame(self):
        wav = self.frame()
        sha = gale_rx.sha256_file(wav)[0]
        claim, order = self.call_claim(), {"standing": None, "control": "local", "wav": wav, "wav_sha256": sha}
        for seconds, refused in ((119.75, False), (119.76, True)):
            for kind, why in (
                    ("message", self.call("unit_send_gates", {"c": {"service": T.SVC_A, "control": "local"},
                                                              "wav": wav, "wav_sha256": sha, "wav_s": seconds})),
                    ("ALE", self.call("unit_call_gate", T.SVC_A, seconds)),
                    ("5066", self.call("unit_arq_gate", claim, order, seconds))):
                with self.subTest(kind=kind, seconds=seconds):
                    if refused:
                        self.assertIn("this radio sends at most 119 s", why or "")
                    else:
                        self.assertIsNone(why)


class Controller5066(unittest.TestCase):
    """A 5066 frame, through gale-rx's own order (arq_order), its watch and its end."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="cut-arq-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.pi = FakePi(self, self.d)
        self.r = r = T.ArqRadio.runner(self, unit=True)
        self.emcon = None
        r.emcon_refusal = lambda short=False, limit=None: self.emcon
        r.unit_arq_gate = lambda c, order, seconds: None
        r.cat = radio_head.DrawsUnit(self.pi.envfile, send_bin=self.pi.send, env={"DRAWS_SSH": self.pi.ssh})
        self.claim = {"claim": "C1", "service": T.SVC_A, "ale_channel": "N1", "kind": "operator"}
        r.claim_by_id = lambda cid: self.claim
        r.arq = types.SimpleNamespace(air=None)
        self.wav = self.pi.wav("arq-1-5.wav")

    def order(self):
        self.assertIsNone(self.r.arq_order(5, self.claim, self.wav, "ab" * 32, 1.6, "local", None, "TEST2"))

    def ended(self, emcon):
        until(lambda: self.r.done, 20, "the frame's end")
        tag, n, sent, rep, why = self.r.done.pop(0)
        self.r.arq_key_done(tag, n, sent, rep, why)
        self.assertEqual(rep[0].emcon, emcon, rep[0].why)
        done = next(k for e, k in self.r.events if e == "arq-frame-done")
        self.assertFalse(done["ok"])
        self.assertIn("EMCON", done["why"])
        return done

    def test_emcon_cuts_a_5066_frame_on_the_air(self):
        self.order()
        until(lambda: self.pi.pin() == "hi", what="PTT on")
        self.emcon = gale_rx.EMCON_ON_WHY
        self.assertNotIn("not keyed", self.ended("cut")["why"], "part of it was keyed")
        self.assertEqual((self.pi.pin(), self.pi.send_left()), ("lo", []))

    def test_emcon_during_the_copy_of_a_5066_frame(self):
        os.environ["FAKE_COPY_S"] = "2.5"
        self.order()
        time.sleep(0.3)
        self.emcon = gale_rx.EMCON_ON_WHY
        self.ended("not keyed")
        self.assertFalse(self.pi.keyed_ever())

    def test_a_lost_connection_keeps_the_watch_on_the_frame(self):
        os.environ["FAKE_LOSE"] = "1"
        self.order()
        until(lambda: self.r.done, 20, "draws-send's end")
        self.assertEqual(self.pi.pin(), "hi")
        self.emcon = gale_rx.EMCON_ON_WHY
        until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), what="the Pi's send is cut")


class ControllerMessage(T.Base):
    """A message, through gale-rx run with the unit as its radio: SIS from the core, the burst, draws-send, F11
    (EMCON on in the core's status, then its revoke) and the SIS answer."""

    cgroup, stop, ask, wait, client, status = H.Run.cgroup, H.Run.stop, H.Run.ask, H.Run.wait, H.Run.client, H.Run.status
    tearDown, antenna, interlock, start = H.Run.tearDown, H.Run.antenna, H.Run.interlock, H.Run.start
    unit_row, tunes, on_net = H.Run.unit_row, H.Run.tunes, H.Run.on_net

    def setUp(self):
        H.Run.setUp(self)
        self.pi = FakePi(self, self.d, other_ssh=self.f.ssh)
        os.environ["FAKE_AUDIO_S"] = "8"
        self.env.update({k: os.environ[k] for k in KNOBS if k in os.environ})
        self.env["GALE_RX_DRAWS_SSH"] = self.pi.ssh
        self.f.envfile, self.f.send = self.pi.envfile, self.pi.send

    def f11(self):
        self.core.emcon = True
        self.assertTrue(self.ask({"cmd": "revoke", "mode": "all"})["ok"])

    def rejected(self, c):
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        last = self.status()["last"][0]
        self.assertEqual(last["result"], "refused")
        self.assertIn("EMCON is on", last["why"])
        return last["why"]

    def test_f11_cuts_a_message_on_the_air(self):
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"frame", ttl=30)
        until(lambda: self.pi.pin() == "hi", 20, "PTT on")
        t0 = time.time()
        self.f11()
        self.assertIn("cut on the air", self.rejected(c))
        self.assertEqual((self.pi.pin(), self.pi.send_left()), ("lo", []))
        off = next(float(x[1]) for x in self.pi.ptt() if x[0] == "off" and float(x[1]) > t0)
        print(f"\n  F11 at the controller to PTT off here (a message): {off - t0:.3f} s", file=sys.stderr)
        self.core.emcon = False
        c.send(b"frame two", ttl=30)  # a proven cut halts nothing
        until(lambda: self.pi.pin() == "hi", 20, "the next message keys")
        self.f11()
        self.rejected(c)
        self.stop()

    def test_f11_during_the_copy_of_a_message(self):
        os.environ["FAKE_COPY_S"] = self.env["FAKE_COPY_S"] = "3"
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"frame", ttl=30)
        until(lambda: os.path.exists(os.path.join(self.pi.pi, "send.log")), 20, "draws-send started")
        self.f11()
        self.assertIn("nothing was keyed", self.rejected(c))
        self.assertFalse(self.pi.keyed_ever())
        self.stop()


@unittest.skipUnless(os.environ.get("DRAWS_PI_BIN"), "DRAWS_PI_BIN: the directory of the Pi's own programs")
class RealGo(unittest.TestCase):
    """The real draws-send, draws-txwav and draws-ptt, with the go? through the go FIFO, and the cut script.
    Fake: ssh (the order runs here, in a session of its own), pinctrl, sox, soxi and aplay. No radio."""

    def setUp(self):
        d = self.d = tempfile.mkdtemp(prefix="go-real-")
        self.addCleanup(shutil.rmtree, d, True)
        shims = os.path.join(d, "shims")
        ssh = os.path.join(shims, "other-ssh")
        H.write(ssh, '#!/bin/sh\nfor last; do :; done\nexec setsid -w bash -c "$last"\n', 0o755)
        pi = self.pi = FakePi(self, d, other_ssh=ssh)
        for name in ("draws-send", "draws-txwav", "draws-ptt"):
            shutil.copy(os.path.join(os.environ["DRAWS_PI_BIN"], name), os.path.join(pi.bin, name))
        # dh: "keying" is written first; PIN_ON_S later the pin goes high. ptt.log has each change of the pin.
        H.write(os.path.join(shims, "pinctrl"), f"""#!/bin/bash
if [ "$1" = set ]; then
    if [ "$4" = dh ]; then : >"{pi.bin}/keying"; sleep "${{PIN_ON_S:-0}}"; echo hi >"{pi.bin}/pin"
    else echo lo >"{pi.bin}/pin"; fi
    echo "$4 $EPOCHREALTIME" >>"{pi.bin}/ptt.log"
else echo "12: op -- pd | $(cat "{pi.bin}/pin" 2>/dev/null || echo lo) // GPIO12 = output"; fi
""", 0o755)
        H.write(os.path.join(shims, "sox"), '#!/bin/sh\nsleep "${CONVERT_S:-0}"\ncp "$2" "${11}"\n', 0o755)
        H.write(os.path.join(shims, "soxi"), '#!/bin/sh\necho "${SOXI_S:-1}"\n', 0o755)
        H.write(os.path.join(shims, "aplay"),
                '#!/bin/sh\n[ -z "$APLAY_EXIT" ] || exit "$APLAY_EXIT"\nexec sleep "${AUDIO_S:-1}"\n', 0o755)
        gate, env, spool = (os.path.join(d, "tx-enabled"), os.path.join(pi.pi, "station.env"),
                            os.path.join(pi.pi, "spool"))
        os.makedirs(spool)
        H.write(gate, "marker = DUMMY_LOAD_CONFIRMED\nradio = r\nhost = h\ndate = 2027-01-01\n"
                      "written = 2027-01-01T00:00:00Z\n", 0o644)
        H.write(env, f"DRAWS_LOCK={pi.bin}/tx.lock\nTX_ENABLE_FILE={gate}\nTX_ENABLE_RADIO=r\nTX_ENABLE_HOST=h\n"
                     "TX_ENABLE_OWNER=$(id -un)\nPTT_GPIO_LEFT=12\nPTT_LEAD_MS=50\nPTT_TAIL_MS=50\n"
                     "TX_MAX_SECONDS=30\n", 0o644)
        with open(pi.envfile, "a") as f:
            f.write(f"PI_TX_SPOOL={spool}\n")
        patch = unittest.mock.patch.dict(os.environ, DRAWS_ENV=env, DRAWS_TXPLAY_SOCK=os.path.join(d, "none.sock"),
                                         TMPDIR=d, PATH=shims + ":" + os.environ["PATH"])
        patch.start()
        self.addCleanup(patch.stop)
        self.unit = radio_head.DrawsUnit(pi.envfile, send_bin=os.path.join(pi.bin, "draws-send"),
                                         env={"DRAWS_SSH": pi.ssh})
        self.said_go = []

    def send(self, may_go=None, **knobs):
        """A frame as the controller orders it. Returns (frame, a function that waits for the Outcome)."""
        os.environ.update(knobs)
        for name in ("keying", "ptt.log"):
            if os.path.exists(os.path.join(self.pi.bin, name)):
                os.unlink(os.path.join(self.pi.bin, name))
        wav = self.pi.wav()
        radio_head.make_go(wav + ".go")
        f = radio_head.Frame(self.unit, wav + ".go")

        def answer(quick):
            cause = may_go(f) if may_go else None
            if not cause:
                self.said_go.append(time.time())
            return cause
        f.may_go = answer
        got = []
        t = threading.Thread(target=lambda: got.append(self.unit.send(wav, 30, go=f.go, frame=f)), daemon=True)
        t.start()

        def result():
            t.join(25)
            self.assertEqual(len(got), 1, "draws-send ended")
            return got[0]
        return f, result

    def changes(self, level):
        return [float(x[1]) for x in self.pi.ptt() if x[0] == level]

    def assert_never_keyed(self, out, says=("not keyed",)):
        self.assertFalse(os.path.exists(os.path.join(self.pi.bin, "keying")), "PTT on was never asked")
        self.assertEqual((self.changes("dh"), self.pi.pin()), ([], "lo"), out.why)
        self.assertIn(out.emcon, says, out.why)

    def assert_whole(self, result, audio_s):
        out = result()
        self.assertEqual((out.keyed, out.code, out.emcon), (True, 0, None), out.why)
        on, off = self.changes("dh"), self.changes("dl")
        # draws-txwav gives PTT off after the audio, and again as it exits
        self.assertEqual(len(on), 1, "one PTT on")
        self.assertTrue(off, "PTT off")
        self.assertGreaterEqual(off[0] - on[0], audio_s, "PTT stayed on for the whole audio")
        self.assertLessEqual(off[0] - on[0], audio_s + 0.5, "PTT went off soon after the audio")
        self.assertLess(on[0], off[0], "no PTT on after PTT off")
        self.assertEqual(self.pi.pin(), "lo")
        return out

    def test_a_good_frame_and_the_time_from_go_to_ptt_on(self):
        _f, result = self.send()
        out = self.assert_whole(result, 1.0)
        self.assertTrue(out.tx["go_at"])
        print(f"\n  the real programs on this host: 'go' to PTT on {self.changes('dh')[0] - self.said_go[0]:.3f} s",
              file=sys.stderr)

    def test_f11_before_the_go_question_keys_nothing(self):
        self.assert_whole(self.send()[1], 1.0)  # a good frame first: this Pi has asked go?
        self.said_go.clear()
        f, result = self.send(CONVERT_S="3")
        until(lambda: os.listdir(os.path.join(self.pi.pi, "spool")), what="the copy on the Pi")
        time.sleep(0.5)
        f.cut("EMCON is on")
        out = result()
        # the cut ends the send program by TERM, and no "go" was written: a proven cut, and "not keyed"
        self.assert_never_keyed(out)
        self.assertEqual(out.keyed, False, out.why)
        print(f"\n  F11 before go?: {out.emcon!r}, draws-send exit {out.code}", file=sys.stderr)
        self.assertEqual(self.said_go, [])

    def test_f11_found_at_the_go_question_keys_nothing(self):
        _f, result = self.send(may_go=lambda f: "EMCON is on")
        self.assert_never_keyed(result())

    def test_f11_between_go_and_ptt_on_leaves_ptt_off(self):
        f, result = self.send(PIN_ON_S="1.5")
        until(lambda: os.path.exists(os.path.join(self.pi.bin, "keying")), what="PTT on is asked")
        f.cut("EMCON is on")
        out = result()
        time.sleep(2)  # a PTT on that was left would come now
        self.assertEqual(self.pi.pin(), "lo", out.why)
        on, off = self.changes("dh"), self.changes("dl")
        self.assertTrue(not on or max(off) > max(on), "the last change of the pin is PTT off")
        self.assertEqual(len(self.said_go), 1, "\"go\" was written")
        self.assertIn(out.emcon, ("cut", "not known"), out.why)  # never "not keyed" after "go"

    def test_the_frame_after_a_cut_keeps_its_ptt(self):
        f, result = self.send(AUDIO_S="8")
        until(lambda: self.pi.pin() == "hi", what="PTT on")
        time.sleep(0.5)
        t0 = time.time()
        f.cut("EMCON is on")
        out = result()
        self.assertEqual((out.emcon, out.code), ("cut", 143), out.why)
        print(f"\n  the real programs: PTT off {next(x for x in self.changes('dl') if x > t0) - t0:.3f} s after "
              "the order", file=sys.stderr)
        _f, result = self.send(AUDIO_S="3")
        self.assert_whole(result, 3.0)

    def test_an_error_before_ptt_keys_nothing_and_the_next_frame_goes(self):
        for name, knobs in (("another transmission runs", {}), ("no audio", {"SOXI_S": "0"}),
                            ("too long for the Pi", {"SOXI_S": "40"})):
            with self.subTest(name), open(os.path.join(self.pi.bin, "tx.lock"), "a") as lock:
                if not knobs:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                _f, result = self.send(**knobs)
                out = result()
                self.assertEqual((out.keyed, out.code), (False, 1), out.why)
                self.assertTrue(out.why.startswith("draws-txwav: "), out.why)
                self.assertIn("nothing was keyed", out.why)
                self.assertEqual((self.changes("dh"), self.said_go), ([], []))
                print(f"\n  {name}: {out.why!r}", file=sys.stderr)
                fcntl.flock(lock, fcntl.LOCK_UN)
                os.environ["SOXI_S"] = "1"
                self.assert_whole(self.send()[1], 1.0)
                self.said_go.clear()

    def test_exit_1_after_go_halts(self):
        _f, result = self.send(APLAY_EXIT="1")
        out = result()
        self.assertEqual((out.keyed, out.code), (None, 1), out.why)
        self.assertIn(radio_head.HALTED_NOW, out.why)
        self.assertEqual((len(self.said_go), self.pi.pin()), (1, "lo"))


@unittest.skipUnless(os.environ.get("DRAWS_PI_BIN"), "DRAWS_PI_BIN: the directory of the Pi's own programs")
class RealPrograms(unittest.TestCase):
    """The real draws-txwav and draws-ptt under the cut script, with a fake pinctrl, sox and aplay. No radio."""

    def test_the_real_send_program_is_cut(self):
        d = tempfile.mkdtemp(prefix="cut-real-")
        self.addCleanup(shutil.rmtree, d, True)
        pi = FakePi(self, d)
        real = os.environ["DRAWS_PI_BIN"]
        for name in ("draws-txwav", "draws-ptt"):
            shutil.copy(os.path.join(real, name), os.path.join(pi.bin, name))
        shims = os.path.join(d, "shims")
        H.write(os.path.join(shims, "pinctrl"), f'''#!/bin/sh
if [ "$1" = set ]; then case "$4" in dh) echo hi >"{pi.bin}/pin" ;; dl) echo lo >"{pi.bin}/pin" ;; esac
else echo "12: op -- pd | $(cat "{pi.bin}/pin") // GPIO12 = output"; fi
''', 0o755)
        H.write(os.path.join(shims, "sox"), '#!/bin/sh\ncp "$2" "${11}"\n', 0o755)
        H.write(os.path.join(shims, "soxi"), '#!/bin/sh\necho 8\n', 0o755)
        H.write(os.path.join(shims, "aplay"), '#!/bin/sh\nexec sleep 8\n', 0o755)
        gate = os.path.join(d, "tx-enabled")
        H.write(gate, "marker = DUMMY_LOAD_CONFIRMED\nradio = r\nhost = h\ndate = 2027-01-01\n"
                      "written = 2027-01-01T00:00:00Z\n", 0o644)
        H.write(os.path.join(pi.pi, "station.env"),
                f"DRAWS_LOCK={pi.bin}/tx.lock\nTX_ENABLE_FILE={gate}\nTX_ENABLE_RADIO=r\nTX_ENABLE_HOST=h\n"
                f"TX_ENABLE_OWNER=$(id -un)\nPTT_GPIO_LEFT=12\nPTT_LEAD_MS=50\nPTT_TAIL_MS=50\n"
                f"TX_MAX_SECONDS=30\n", 0o644)
        with unittest.mock.patch.dict(os.environ, DRAWS_ENV=os.path.join(pi.pi, "station.env"),
                                      DRAWS_TXPLAY_SOCK=os.path.join(d, "none.sock"), TMPDIR=d,
                                      PATH=shims + ":" + os.environ["PATH"]):
            unit = radio_head.DrawsUnit(pi.envfile, send_bin=pi.send, env={"DRAWS_SSH": pi.ssh})
            wav = pi.wav()
            go = wav + ".go"
            H.write(go, "C1\n", 0o644)
            f = radio_head.Frame(unit, go)
            got = []
            t = threading.Thread(target=lambda: got.append(unit.send(wav, 30, go=go, frame=f)), daemon=True)
            t.start()
            until(lambda: pi.pin() == "hi", what="PTT on")
            time.sleep(0.5)
            t0 = time.monotonic()
            f.cut("EMCON is on")
            until(lambda: pi.pin() == "lo", 5, "PTT off")
            print(f"\n  the real programs: PTT off {time.monotonic() - t0:.3f} s after the order", file=sys.stderr)
            t.join(25)
        self.assertEqual((got[0].emcon, got[0].code), ("cut", 143), got[0].why)


class TheWords(unittest.TestCase):
    """What the operator reads at a halt stays whole where it is cut at 200 characters (status, ALE outcomes)."""

    def test_the_result_of_the_frame_and_the_refusal_keep_the_instruction(self):
        causes = (gale_rx.UNIT_CUT_ON, gale_rx.UNIT_CUT_UNKNOWN)
        results = [f"{c}: not known, may have gone out. {radio_head.HALTED_NOW}" for c in causes]
        results += [f"{w} {radio_head.HALTED_NOW}" for w in (radio_head.WATCH_CUT, radio_head.WATCH_NO_WORD)]
        results += [radio_head.MAY_HAVE_GONE.format(code=c) for c in (143, "none within 136 s")]
        for text in results + [radio_head.HALTED_LATER]:
            with self.subTest(text=text):
                self.assertLessEqual(len(text), 200)
                self.assertTrue(gale_rx.plain_why(text).endswith("turn the station computer off and on."))


class TheGo(unittest.TestCase):
    """The answer to go? through the go FIFO, with draws-send's own kind of read."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="go-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.go = os.path.join(self.d, "frame.go")
        radio_head.make_go(self.go)
        self.frame = radio_head.Frame(None, self.go)
        self.frame.quick = True  # no watch is waited for

    def reader(self):
        p = subprocess.Popen(["bash", "-c", 'IFS= read -r w <"$1"; echo "$w"', "_", self.go], stdout=subprocess.PIPE,
                             text=True)
        self.addCleanup(p.kill)
        return p

    def answered(self, may_go):
        self.frame.may_go = may_go
        answer = radio_head.GoAnswer(self.go, self.frame, None)
        self.addCleanup(answer.stop)
        time.sleep(0.1)
        return self.reader().communicate(timeout=5)[0].strip()

    def test_go_when_emcon_is_off_now_and_at_once(self):
        t0 = time.monotonic()
        self.assertEqual(self.answered(lambda quick: None), "go")
        self.assertLess(time.monotonic() - t0 - 0.1, 0.2)

    def test_stop_when_emcon_is_on_now(self):
        self.assertEqual(self.answered(lambda quick: "EMCON is on"), "stop")
        self.assertEqual(self.frame.cause, "EMCON is on")

    def test_stop_for_a_frame_with_a_cut(self):
        self.frame.cut("EMCON is on")
        radio_head.make_go(self.go)
        self.assertEqual(self.answered(lambda quick: None), "stop")

    def test_an_answer_that_raises_still_says_stop(self):
        with unittest.mock.patch.object(threading, "excepthook", lambda a: None), \
                unittest.mock.patch.object(radio_head.GoAnswer, "_standing", side_effect=ZeroDivisionError):
            self.assertEqual(self.answered(lambda quick: None), "stop")

    def test_a_reader_that_already_waits_is_released(self):
        with unittest.mock.patch.object(radio_head, "GO_POLL_S", 5.0):
            answer = radio_head.GoAnswer(self.go, self.frame, None)
            time.sleep(0.05)
            p = self.reader()
            time.sleep(0.15)
            self.assertIsNone(p.poll(), "the read waits")
            release = threading.Thread(target=answer._release, daemon=True)
            release.start()
            self.assertEqual(p.communicate(timeout=4)[0].strip(), "stop")
            self.assertFalse(os.path.exists(self.go))
            answer.stop()
            release.join(2)

    def test_a_reader_that_waits_when_the_file_is_removed_gets_stop(self):
        with unittest.mock.patch.object(radio_head, "GO_POLL_S", 0.5):
            self.frame.may_go = lambda quick: None
            answer = radio_head.GoAnswer(self.go, self.frame, None)
            self.addCleanup(answer.stop)
            time.sleep(0.05)
            p = self.reader()
            time.sleep(0.15)
            self.assertIsNone(p.poll(), "the read waits")
            os.unlink(self.go)
            self.assertEqual(p.communicate(timeout=5)[0].strip(), "stop")


class TheWatch(unittest.TestCase):
    """The watch of the connection: the real script, its real lines and times, against the fake Pi."""

    setUp, patch, frame, send, on_air = Driver.setUp, Driver.patch, Driver.frame, Driver.send, Driver.on_air
    assert_cut = Driver.assert_cut

    def mute(self):
        """No line of this host reaches a watch while the returned event is set (a network gap)."""
        gap, line = threading.Event(), radio_head.Watch._line
        p = unittest.mock.patch.object(radio_head.Watch, "_line",
                                       lambda w, data: None if gap.is_set() else line(w, data))
        p.start()
        self.addCleanup(p.stop)
        return gap

    def said(self):
        return [k["why_code"] for e, k in self.logged if e == "unit-watch"]

    def test_a_normal_frame_ends_the_watch_with_no_cut(self):
        os.environ["FAKE_AUDIO_S"] = "0.5"
        out = self.send(self.frame())()
        self.assertEqual((out.keyed, out.emcon, self.said()), (True, None, ["ran"]), out.why)

    def test_silence_cuts_the_frame(self):
        os.environ["FAKE_AUDIO_S"] = "20"
        gap = self.mute()
        result = self.send(self.frame())
        self.on_air()
        gap.set()
        t0 = time.time()
        until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), 8, "the watch's cut")
        off = next(float(x[1]) for x in self.pi.ptt() if x[0] == "off" and float(x[1]) > t0) - t0
        print(f"\n  silence to PTT off by the watch here: {off:.3f} s", file=sys.stderr)
        self.assertTrue(4.0 < off < 6.0, off)
        out = result()
        self.assertEqual((out.keyed, out.emcon), (None, "not known"), out.why)
        self.assertIn("its watch stopped the frame", out.why)

    def test_gaps_of_1_2_and_3_seconds_do_not_cut_also_under_a_busy_main_thread(self):
        long = float(os.environ.get("WATCH_LONG_S", "0"))
        os.environ["FAKE_AUDIO_S"] = str(long or 14)
        gap = self.mute()
        result = self.send(self.frame())
        self.on_air()
        for seconds in (1, 2, 3):
            gap.set()
            time.sleep(seconds)
            gap.clear()
            end = time.monotonic() + 1.0
            while time.monotonic() < end:  # the main thread is busy
                sum(range(1000))
        out = result(long + 25 if long else 25)
        self.assertEqual((out.keyed, out.emcon, self.said()), (True, None, ["ran"]), out.why)

    def test_a_gap_of_3_seconds_over_the_end_of_a_frame_reads_sent(self):
        """The lines are held back, as TCP holds them, from before the frame's end until 3 s later."""
        os.environ["FAKE_AUDIO_S"] = "2"
        gap, held, line = threading.Event(), [], radio_head.Watch._line

        def hold(w, data):
            if gap.is_set():
                held.append((w, data))
            else:
                line(w, data)
        p = unittest.mock.patch.object(radio_head.Watch, "_line", hold)
        p.start()
        self.addCleanup(p.stop)
        result = self.send(self.frame())
        self.on_air()
        time.sleep(1.0)
        gap.set()
        time.sleep(3.0)
        gap.clear()
        for w, data in held:
            line(w, data)
        self.assertIn(b"end\n", [data for _w, data in held], "the frame ended inside the gap")
        out = result()
        self.assertEqual((out.keyed, out.emcon, self.said()), (True, None, ["ran"]), out.why)

    def test_the_controller_killed_in_the_middle_of_a_frame(self):
        os.environ["FAKE_AUDIO_S"] = "20"
        f = self.frame()
        prog = ("import sys, radio_head\n"
                "u = radio_head.DrawsUnit(sys.argv[1], send_bin=sys.argv[2], env={'DRAWS_SSH': sys.argv[3]})\n"
                "u.send(sys.argv[4], 30, go=sys.argv[4] + '.go', frame=radio_head.Frame(u, sys.argv[4] + '.go'))\n")
        tools = os.path.dirname(os.path.abspath(radio_head.__file__))
        p = self.pi.start([sys.executable, "-c", prog, self.pi.envfile, self.pi.send, self.pi.ssh, self.wav],
                          PYTHONPATH=tools)
        self.on_air()
        time.sleep(1.0)
        p.kill()
        t0 = time.time()
        until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), 9, "the watch's cut")
        print(f"\n  controller killed to nothing left here: {time.time() - t0:.3f} s", file=sys.stderr)

    def test_the_connection_of_the_send_lost_the_watch_cuts(self):
        os.environ.update(FAKE_LOSE="1", FAKE_AUDIO_S="20")
        result = self.send(self.frame())
        out = result()
        self.assertEqual(out.keyed, None, out.why)
        until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), 9, "the watch's cut")

    def test_a_watch_that_does_not_start_keys_no_frame_that_asks_go(self):
        os.environ.update(FAKE_WATCH="dead", FAKE_AUDIO_S="0.2")
        out = self.send(self.frame())()
        self.assertEqual((out.keyed, out.why), (False, radio_head.WATCH_NOT_THERE))
        self.assertFalse(self.pi.keyed_ever())

    def test_a_watch_that_does_not_start_lets_an_answer_go(self):
        os.environ.update(FAKE_WATCH="dead", FAKE_AUDIO_S="0.2")
        f = self.frame()
        self.go = None
        f.go = None
        out = self.send(f)()
        self.assertEqual((out.keyed, self.said()), (True, ["not-there"]), out.why)

    def test_a_frame_the_watch_cut_or_may_have_cut_never_reads_sent(self):
        os.environ["FAKE_AUDIO_S"] = "0.5"
        self.patch("WATCH_END_S", 0.5)
        for mode, words in (("WATCH cut", "its watch stopped the frame"), ("silent", "Connection to the Pi lost")):
            with self.subTest(mode=mode):
                os.environ["FAKE_WATCH"] = mode
                f = self.frame()
                self.go = None  # an answer: it does not wait for the watch
                f.go = None
                time.sleep(0.1)
                out = self.send(f)()
                self.assertEqual((out.code, out.keyed, out.emcon), (0, None, "not known"), out.why)
                self.assertIn(words, out.why)

    def short(self, may_go=lambda quick: None):
        """An answer's frame: go? asked, and no watch before "go" is written."""
        f = self.frame()
        f.may_go, f.quick = may_go, True
        return f

    def watches(self):
        try:
            with open(os.path.join(self.pi.pi, "watch.log")) as w:
                return len(w.readlines())
        except OSError:
            return 0

    def holding(self, word):
        """This user's processes whose command line has word."""
        found = []
        for p in os.listdir("/proc"):
            if p.isdigit() and alive(p):
                try:
                    with open(f"/proc/{p}/cmdline", "rb") as c:
                        if word.encode() in c.read():
                            found.append(int(p))
                except OSError:
                    pass
        return found

    def test_a_short_frame_s_watch_starts_after_go(self):
        os.environ["FAKE_AUDIO_S"] = "1.5"
        seen = []
        out = self.send(self.short(lambda quick: seen.append(self.watches())))()
        self.assertEqual((out.keyed, seen), (True, [0]), out.why)
        self.assertEqual(self.watches(), 1)
        self.assertEqual([k["why_code"] for e, k in self.logged if e == "unit-watch"], ["ran"])

    def test_no_go_no_watch(self):
        out = self.send(self.short(lambda quick: "EMCON is on"))()
        self.assertEqual((out.keyed, self.watches()), (False, 0), out.why)

    def test_f11_just_after_go_cuts_whatever_the_watch_does(self):
        for ms in (0, 20, 50, 100, 150):
            with self.subTest(ms=ms):
                os.environ["FAKE_AUDIO_S"] = "8"
                f = self.short()
                result = self.send(f)
                until(lambda: f.go_written, what="go written")
                time.sleep(ms / 1000)
                f.cut("EMCON is on")
                out = result()
                until(lambda: self.pi.pin() == "lo" and not self.pi.send_left(), 4, "the cut")
                self.assert_cut(out, f)

    def test_a_short_frame_that_ends_before_its_watch_is_ready_does_not_wait_and_leaves_none(self):
        os.environ.update(FAKE_AUDIO_S="0.1", FAKE_WATCH_DELAY_S="4")
        f = self.short()
        t0 = time.monotonic()
        out = self.send(f)()
        self.assertEqual(out.keyed, True, out.why)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(self.watches(), 1)
        edges = len(self.pi.ptt())
        until(lambda: not self.holding(f.token), 12, "no watch left")
        self.assertEqual(len(self.pi.ptt()), edges, "it touched PTT no more")

    def test_the_watch_of_one_frame_does_not_touch_the_next_and_ends_by_itself(self):
        self.patch("WATCH_SILENCE_S", 1.0)
        self.patch("WATCH_LIMIT_S", 6.0)
        first = radio_head.Watch(self.unit, "0" * 32)
        self.addCleanup(first.drop)
        self.assertTrue(first.ready.wait(5))
        first.drop()  # silence from here on
        self.patch("WATCH_SILENCE_S", 5.0)
        self.patch("WATCH_LIMIT_S", 135.0)
        os.environ["FAKE_AUDIO_S"] = "3"
        out = self.send(self.frame())()
        self.assertEqual(out.keyed, True, out.why)
        on, off = [float(x[1]) for x in self.pi.ptt()][:2]
        self.assertGreater(off - on, 2.8)
        self.assertFalse(first.cut)
        until(lambda: first.p.poll() is not None, 8, "no watch is left")


class NoGoReachedThePi(unittest.TestCase):
    """Not keyed, with no halt, when no "go" can have reached the Pi; else as before."""

    setUp, patch, frame, send, on_air = Driver.setUp, Driver.patch, Driver.frame, Driver.send, Driver.on_air
    short = TheWatch.short

    def run_once(self, frame=None, cut=False):
        f = frame or self.frame()
        result = self.send(f)
        if cut:
            f.cut("EMCON is on")
        return result()

    def test_an_error_before_go_keys_nothing_and_the_next_frame_goes(self):
        os.environ["FAKE_EARLY_EXIT"] = "1"
        out = self.run_once()
        self.assertEqual((out.code, out.keyed), (1, False), out.why)
        self.assertNotIn(radio_head.HALTED_NOW, out.why)
        os.environ.pop("FAKE_EARLY_EXIT")
        os.environ["FAKE_AUDIO_S"] = "0.2"
        self.assertTrue(self.run_once().keyed)

    def test_exit_1_after_go_halts_as_before(self):
        os.environ.update(FAKE_EXIT="1", FAKE_NO_TX="1", FAKE_AUDIO_S="0.2")
        out = self.run_once()
        self.assertEqual((out.code, out.keyed), (1, None), out.why)

    def test_the_connection_lost_at_the_answer_keys_nothing(self):
        for name, make in (("a long frame", self.frame), ("a short one", self.short)):
            with self.subTest(name):
                os.environ["FAKE_SIGPIPE"] = "1"
                out = self.run_once(make())
                self.assertEqual((out.code, out.keyed, out.why),
                                 (-signal.SIGPIPE, False, radio_head.LOST_AT_GO))
                self.assertFalse(self.pi.keyed_ever())

    def test_a_go_that_would_come_too_late_is_a_stop(self):
        self.patch("GO_IN_TIME_S", -1.0)
        out = self.run_once()
        self.assertEqual((out.code, out.keyed), (4, False), out.why)
        self.assertFalse(self.pi.keyed_ever())

    def test_draws_send_s_own_exit_2_before_the_copy_keys_nothing(self):
        os.environ["FAKE_NO_COPY"] = "1"
        for name, go in (("a go FIFO", None), ("a prepared reply", "wait\n")):
            with self.subTest(name):
                out = self.run_once(self.frame(go))
                # a plain go file counts as maybe written, so its exit 2 with no confirmed copy is not known
                self.assertEqual((out.code, out.keyed), (2, False if go is None else None), out.why)

    def test_a_watch_past_its_limit_does_not_make_a_good_frame_unknown(self):
        self.patch("WATCH_LIMIT_S", 2.0)
        os.environ["FAKE_AUDIO_S"] = "4"
        out = self.run_once()
        self.assertEqual((out.code, out.keyed, out.emcon), (0, True, None), out.why)

    def test_a_watch_started_long_ago_and_never_ready_is_waited_for_and_judged_as_nothing(self):
        self.patch("WATCH_SILENCE_S", 0.3)
        self.patch("WATCH_END_S", 1.0)
        os.environ.update(FAKE_WATCH_DELAY_S="30", FAKE_AUDIO_S="1")
        f = self.short()
        out = self.run_once(f)
        self.assertEqual((out.keyed, out.emcon), (True, None), out.why)

    def test_the_cut_leaves_the_send_program_s_own_ptt_off_to_end(self):
        os.environ["FAKE_AUDIO_S"] = "0.5"
        H.write(os.path.join(self.pi.bin, "off-slow-once"), "", 0o644)
        f = self.frame()
        result = self.send(f)
        until(lambda: not os.path.exists(os.path.join(self.pi.bin, "off-slow-once")), what="the program's PTT off")
        f.cut("EMCON is on")
        result()
        until(lambda: any(x[0] == "slow-off-done" for x in self.pi.ptt()), 4, "that PTT off ran to its end")

    def test_no_result_while_a_cut_order_still_runs(self):
        slow = os.path.join(self.d, "slow-python")
        H.write(slow, '#!/bin/bash\n/usr/bin/python3 "$@"; rc=$?\nsleep 3\nexit $rc\n', 0o755)
        os.environ.update(FAKE_CUT_PYTHON=slow, FAKE_AUDIO_S="8")
        f = self.frame()
        result = self.send(f)
        self.on_air()
        t0 = time.monotonic()
        f.cut("EMCON is on")
        result()
        self.assertTrue(f.settled.is_set(), "the orders have ended")
        self.assertGreater(time.monotonic() - t0, 3.0)


class TheLength(unittest.TestCase):
    """The refusals that need no Pi: a frame too long, a core that never ends its line, the cut before."""

    def runner(self):
        r = gale_rx.Runner.__new__(gale_rx.Runner)
        r.unit_frames = set()
        return r

    def test_a_frame_longer_than_the_pi_plays_is_refused_with_a_text_the_core_passes(self):
        r = self.runner()
        self.assertIsNone(r.unit_key_refusal({}, 119.75))
        why = r.unit_key_refusal({}, 119.8)
        self.assertEqual(why, "this frame is 120 s long; this radio sends at most 119 s. Make the message "
                              "shorter or use a faster mode.")
        self.assertIsNone(re.search(r"\d{6}|MHZ|KHZ|HZ\b|\bMC\b|\bKC\b|FREQ", why.upper()))

    def test_no_frame_while_the_cut_of_the_one_before_has_not_ended(self):
        r = self.runner()
        f = radio_head.Frame(None)
        f.ordered.set()
        r.unit_frames = {f}
        self.assertIn("the cut of the frame before has not ended", r.unit_key_refusal({}, 1.0))
        f.settled.set()
        self.assertIsNone(r.unit_key_refusal({}, 1.0))

    def test_the_question_at_go_has_a_limit_as_a_whole(self):
        r = self.runner()
        r.emcon_refusal = lambda short=False, limit=None: time.sleep(5)
        for quick, most in ((True, 0.3), (False, 0.9)):
            with self.subTest(quick=quick):
                t0 = time.monotonic()
                self.assertEqual(r.unit_may_go(quick), gale_rx.UNIT_CUT_UNKNOWN)
                self.assertLess(time.monotonic() - t0, most)

    def test_the_node_s_longest_transmission_on_a_radio_head(self):
        top = str(gale_rx.UNIT_NODE_MAX_TX_MS)
        for given, got in (("", top), ("127500", top), ("90000", "90000"), ("junk", top), ("0", top)):
            with self.subTest(given=given):
                conf = {"s5066-max-tx-ms": given}
                gale_rx.unit_node_max_tx(conf)
                self.assertEqual(conf["s5066-max-tx-ms"], got)

    def test_only_a_radio_head_limits_the_node_s_setting(self):
        """load_tables on the station's own tables: a radio at the computer (gale-key) keeps its value."""
        d = tempfile.mkdtemp(prefix="cap-")
        self.addCleanup(shutil.rmtree, d, True)
        T.copy_radio_files(d)
        os.mkdir(os.path.join(d, "services"), 0o755)
        top = str(gale_rx.UNIT_NODE_MAX_TX_MS)
        self.addCleanup(setattr, gale_rx, "CAT_SPEC", gale_rx.CAT_SPEC)
        self.addCleanup(setattr, gale_rx, "CAT_UNIT", gale_rx.CAT_UNIT)
        for table, got in (("radios.json", "127500"), ("radios-har.json", top)):
            with self.subTest(table):
                path = os.path.join(d, "radios.json")
                H.write(path, pathlib.Path(H.EXAMPLE, "plans", table).read_text(), 0o644)
                r = gale_rx.Runner.__new__(gale_rx.Runner)
                r.conf = {"services-dir": os.path.join(d, "services"), "radio-table": path,
                          "channels-dir": os.path.join(d, "none"), "s5066-max-tx-ms": "127500"}
                r.owner_uid, r.log, r.no_radio, r.others = os.getuid, lambda *a, **k: None, False, {}
                r.load_tables()
                self.assertTrue(r.radios, r.radios_why)
                self.assertEqual(r.conf["s5066-max-tx-ms"], got)


# arq_ctl.UNCONFIRMED: a reason with one of these words says that the frame may have gone out; a reason with none
# says that this station did not transmit. A copy of mARScom-link 8d9120b, used when that module is not there.
UNCONFIRMED_COPY = ("keyed, then cut short: ", "keyed, then: ", "cut on the air: ", "may have gone out",
                    "The Pi had no word", "Connection to the Pi lost")
UNCONFIRMED = getattr(getattr(gale_rx, "arq_ctl", None), "UNCONFIRMED", UNCONFIRMED_COPY)


class TheSentences(unittest.TestCase):
    """Each result of a radio head's frame, from the code that makes it: the words that the 5066 node reads say
    what happened, also cut at 200 characters and with words in front."""

    setUp, patch, frame, send = Driver.setUp, Driver.patch, Driver.frame, Driver.send

    def check(self, label, out, may_have_gone):
        with self.subTest(label, why=out.why):
            self.assertEqual(out.keyed is None or out.emcon == "cut", may_have_gone, out.keyed)
            self.assertNotEqual(out.keyed, True)
            self.words(out.why, may_have_gone)
            self.node(out, may_have_gone)

    def words(self, why, may_have_gone):
        for text in (why, why[:200], f"not keyed by the station controller: {why}"[:200], f"not keyed: {why}"[:200],
                     f"the ALE link ended; {why}"[:200]):
            self.assertEqual(any(w in text for w in UNCONFIRMED), may_have_gone, text)

    def node(self, out, may_have_gone):
        """The reason that arq_key_done gives the node's air."""
        r = T.ArqRadio.runner(self, unit=True)
        got = []
        air = types.SimpleNamespace(kind="radio", busy=None, done=lambda n, keyed, why, **kw: got.append(why))
        r.arq = types.SimpleNamespace(air=air)
        r.arq_key_done("arq-unit", 1, True, (out, time.time(), T.SVC_A), None)
        self.assertEqual(any(w in got[0] for w in UNCONFIRMED), may_have_gone, got[0])
        self.assertEqual(got[0].startswith("not keyed: "), not may_have_gone, got[0])
        self.assertNotIn("not keyed: not keyed", got[0])

    def test_draws_send_s_own_ends(self):
        script = os.path.join(self.d, "ends")
        H.write(script, '#!/bin/sh\nsleep "${END_SLEEP:-0}"\n[ -z "$END_ERR" ] || echo "$END_ERR" >&2\n'
                        '[ -z "$END_TX" ] || echo "$END_TX"\nexit "${END_RC:-0}"\n', 0o755)
        unit = radio_head.DrawsUnit(self.pi.envfile, send_bin=script, env={"DRAWS_SSH": self.pi.ssh})
        tx = '{"event":"tx","audio_s":1.0,"ptt_off":"2027-01-01T00:00:00.000Z","player":"aplay"}'
        wav = self.pi.wav()

        def run(timeout=10, dry=False, **env):
            with unittest.mock.patch.dict(os.environ, {k: str(v) for k, v in env.items()}):
                return unit.send(wav, timeout, dry=dry)
        for code in (2, 3, 4, 10):
            self.check(f"exit {code}", run(END_RC=code), False)
            self.check(f"exit {code} with a transmit line", run(END_RC=code, END_TX=tx), True)
        for code in (1, 11, 130, 143):
            self.check(f"exit {code}", run(END_RC=code), True)
        self.check("no end in time", run(timeout=0.2, END_SLEEP=3), True)
        self.check("a dry run", run(dry=True), False)
        self.check("a dry run that fails", run(dry=True, END_RC=2), False)
        unit.send_bin = os.path.join(self.d, "not-there")
        self.check("draws-send cannot run", unit.send(wav, 10), False)

    def test_the_watched_send_s_ends(self):
        base = dict(os.environ, FAKE_AUDIO_S="0.5")
        for label, knobs, may in (
                ("the watch did not start", {"FAKE_WATCH": "dead"}, False),
                ("the watch cut", {"FAKE_WATCH": "WATCH cut"}, True),
                ("the watch had no word", {"FAKE_WATCH": "silent"}, True),
                ("exit 2 after go", {"FAKE_EXIT": "2", "FAKE_NO_TX": "1"}, True),
                ("the connection lost at go?", {"FAKE_SIGPIPE": "1"}, False),
                ("an error before go", {"FAKE_EARLY_EXIT": "1"}, False),
                ("the connection lost on the air", {"FAKE_LOSE": "1"}, True)):
            with unittest.mock.patch.dict(os.environ, dict(base, **knobs), clear=True):
                out = self.send(self.frame())()
            self.check(label, out, may)
        f = self.frame()
        f.cut("EMCON is on")
        self.check("cut before the order", self.send(f)(), False)

    def test_the_ends_after_a_cut(self):
        tx = {"ptt_off": "2027-01-01T00:00:00.000Z"}

        def settled(cause, keyed, code, proven=False, tx=None, verified=False, **flags):
            f = radio_head.Frame(None)
            f.cause, f.proven, f.asks, f.had_go = cause, proven, True, True
            for k, v in flags.items():
                setattr(f, k, v)
            for event in (f.ordered, f.tried, f.settled):
                event.set()
            why = radio_head.MAY_HAVE_GONE.format(code=code) if keyed is None else "not keyed by the program"
            return f.settle(radio_head.Outcome(keyed, code, why, tx=tx, verified=verified))
        for cause in (gale_rx.UNIT_CUT_ON, gale_rx.UNIT_CUT_UNKNOWN):
            self.check("stop at go?", settled(cause, False, 4), False)
            self.check("proven, no go", settled(cause, None, 143, proven=True, asked=True), False)
            self.check("proven, no go, never asked", settled(cause, None, 143, proven=True), True)
            self.check("exit 2 with no confirmed copy after go", settled(cause, False, 2, go_written=True), True)
            # exit 2 or 3 with a confirmed copy, not asked, no go? from this Pi: the cut's own proof, or not known
            for code in (2, 3):
                run = settled(cause, False, code, proven=True, verified=True)
                self.assertEqual((run.emcon, run.keyed), ("cut", False), run.why)
                self.check(f"exit {code}, never asked, no proof", settled(cause, False, code, verified=True), True)
            self.check("proven, go written", settled(cause, None, 143, proven=True, go_written=True), True)
            self.check("no proof", settled(cause, None, 143), True)
            self.check("no proof, no go", settled(cause, None, 143, go_written=False), True)
            self.check("a code from before PTT on, after go", settled(cause, False, 3, go_written=True), True)
            self.check("a script that may still run", settled(cause, None, 143, proven=True, open=True), True)
            run = settled(cause, None, 143, tx=tx, ats=["2027-01-01T00:00:01.000Z"], go_written=True)
            self.assertEqual((run.keyed, run.emcon), (True, "run to its end"), run.why)

    def test_the_refusals_before_the_order(self):
        r = TheLength.runner(self)
        texts = [r.unit_key_refusal({}, None), r.unit_key_refusal({}, 200.0), radio_head.HALTED_LATER]
        with unittest.mock.patch.object(gale_rx.os.path, "exists", return_value=True):
            texts.append(r.unit_key_refusal({}, 1.0))
        f = radio_head.Frame(None)
        f.ordered.set()
        r.unit_frames = {f}
        texts.append(r.unit_key_refusal({}, 1.0))
        for f.cause in (gale_rx.UNIT_CUT_ON, gale_rx.UNIT_CUT_UNKNOWN):
            texts.append(gale_rx.unit_cut_why(f))
        for why in texts:
            with self.subTest(why=why):
                self.assertFalse(why.startswith("not keyed"), "the node and the core put that in front")
                self.assertFalse(why.endswith(": not keyed"))
                self.words(why, False)


if __name__ == "__main__":
    unittest.main()
