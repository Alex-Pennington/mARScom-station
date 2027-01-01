#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/gale_key.py, the station's PTT gate under the station controller (roadmap #18,
stage 1, item 4; docs/station-controller.md, "What gale-key keeps").

  python3 -I -m unittest discover -s tests -p test_gale_key.py

No radio, serial port or sound card is touched. The radio's CAT side is FakeFT897, a Python fake
on a pty pair that records every CAT byte: gale-key must never write one. The station controller
is FakeRx, its `radio` request only. The service tables are the fixture tables of
tests/fixtures/services (amateur, and the fictional test-svc), plus a fictional auto-svc made here.
Every order comes from the controller by GALE_KEY_TEST_PEER_CGROUP, unless a test says otherwise;
GALE_KEY_TEST_CONTROLLER_CGROUP stands in for the control group systemctl reports for its unit.
The PTT port is a fake: a plain file of JSON lines, one
per change of RTS and DTR, which gale-key honours only with --test-fakes (and records the raise
open(2) makes, as the kernel would). The audio player is a fake aplay that plays nothing.
/proc/asound is a fixture directory. The service runs through a runner with a Python audit hook
that refuses and records any open of /dev/tty*, /dev/snd/* or /dev/serial/*, and every test
asserts that list is empty.

Every value is fake: the calls are N0CALL and TEST1, the channel labels are TEST*, and the
frequencies are the FT-897D manual's own encoding example (14.23456 MHz, OM p.65), made-up dials
inside and outside the amateur table's segments, and test-svc's made-up range. Fixtures live in a
fresh directory under $TMPDIR.
"""
import datetime
import hashlib
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import types
import unittest
import unittest.mock
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
TOOL = os.path.join(REPO, "tools", "gale_key.py")
sys.path.insert(0, os.path.join(REPO, "tools"))

import cat_guard  # noqa: E402
import gale_key  # noqa: E402
import radio_mode  # noqa: E402
import services  # noqa: E402
sys.path.insert(0, HERE)
from socket_scratch import socket_scratch  # noqa: E402
from ft897_fake import band_change, band_stack_model, shifted  # noqa: E402

FREQ = 14_234_560  # FT-897D OM p.65 example: 01 42 34 56 = 14.23456 MHz; outside every 97.221(b) segment
AUTO_FREQ = 14_104_560  # made up: its 3 kHz passband lies inside a 97.221(b) segment
DATA_FREQ = 14_070_000  # made up: inside the 97.305(c) 20 m data segment, outside every 97.221(b) one
PHONE_FREQ = 14_200_000  # made up: inside the 20 m band, outside its 97.305(c) data segment
SVC_FREQ = 12_350_000  # made up: inside test-svc's one made-up range
SVC_OUT_FREQ = 12_360_000  # made up: outside it
CALL = "N0CALL"
SVC_CALL = "TEST1"  # test-svc's call pattern is ^TEST[0-9]$
CLAIM = "C-1a2b"
SERVICE_FIXTURES = os.path.join(HERE, "fixtures", "services")
CONTROLLER_PATH = "/system.slice/gale-rx.service"  # the unit's ControlGroup, as systemctl show gives it
CONTROLLER_CGROUP = "0::" + CONTROLLER_PATH + "\n"
KEYER_PATH = "/system.slice/gale-key.service"  # gale-key's own unit: the root approver's one peer
KEYER_CGROUP = "0::" + KEYER_PATH + "\n"
# The spoof (review 1): `systemd-run --user --unit=gale-rx` makes a user unit of the same name.
SPOOF_CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/gale-rx.service\n"


def shows(group="", state="loaded"):
    """What `systemctl show -p LoadState -p ControlGroup UNIT` prints."""
    return f"LoadState={state}\nControlGroup={group}\n"


# The FT-897D's CAT opcodes (OM p.65), for the fake radio alone: gale-key has none.
OP_SET_FREQ, OP_SET_MODE, OP_READ_FREQ_MODE, OP_PTT_ON, OP_PTT_OFF = 0x01, 0x07, 0x03, 0x08, 0x88


def freq_bcd(hz):
    d = f"{hz // 10:08d}"
    return bytes(int(d[i]) << 4 | int(d[i + 1]) for i in range(0, 8, 2))


def bcd_freq(b):
    return int("".join(f"{x >> 4}{x & 0x0F}" for x in b)) * 10

GUARD = r'''
import json, os, runpy, socket, subprocess, sys, time
LOG, TOOL = sys.argv[1], sys.argv[2]
if os.environ.get("TEST_FAKE_HOSTNAME"):
    socket.gethostname = lambda: os.environ["TEST_FAKE_HOSTNAME"]
BAD = ("/dev/tty", "/dev/snd", "/dev/serial", "/dev/scu17", "/dev/greybeard")
WATCH = os.environ.get("GUARD_WATCH")  # a fake device to record (never refuse) every open of
def hook(ev, args):
    if ev == "open" and args:
        p = args[0]
        if isinstance(p, bytes):
            p = p.decode("utf-8", "replace")
        if WATCH and isinstance(p, str) and os.path.realpath(p) == os.path.realpath(WATCH):
            with open(LOG, "a") as f:
                f.write(json.dumps({"watched": p}) + "\n")
        if isinstance(p, str) and (p.startswith(BAD) or os.path.realpath(p).startswith(BAD)):
            with open(LOG, "a") as f:
                f.write(json.dumps({"open": p}) + "\n")
            raise PermissionError("test guard: no real device may be opened: " + p)
KEYLOG = os.environ.get("GUARD_KEYLOG_FSYNC")
if KEYLOG:
    real_fsync, real_popen = os.fsync, subprocess.Popen
    KEYLOG = os.path.realpath(KEYLOG)

    def trace_fsync(fd):
        if os.readlink(f"/proc/self/fd/{fd}") == KEYLOG:
            with open(KEYLOG, "rb") as f:
                event = json.loads(f.read().splitlines()[-1])["event"]
            if event == "key-up":
                time.sleep(0.6)  # a stalled disk sync in the real writer
                with open(LOG, "a") as f:
                    f.write(json.dumps({"keylog_sync_pid": os.getpid(), "player_started": os.path.exists(
                        os.environ["FAKE_APLAY_LOG"])}) + "\n")
        return real_fsync(fd)

    def guard_writer(argv, *args, **kwargs):
        if len(argv) > 3 and argv[3] == "--write-key-up":
            argv = [sys.executable, "-I", __file__, LOG, TOOL, *argv[3:]]
        return real_popen(argv, *args, **kwargs)

    os.fsync, subprocess.Popen = trace_fsync, guard_writer
    if "--write-key-up" in sys.argv:
        time.sleep(float(os.environ.get("GUARD_WRITER_START_PAUSE", "0")))

if os.environ.get("GUARD_SYNC_TRACE"):
    # every disk sync this process asks for, with the wall clock: the gate that none falls between the order
    # and PTT on (issue #99)
    def traced(name, real):
        def call(*args):
            with open(LOG, "a") as f:
                f.write(json.dumps({"sync": name, "pid": os.getpid(), "t": time.time()}) + "\n")
            return real(*args)
        return call
    os.fsync, os.fdatasync, os.sync = (traced(n, getattr(os, n)) for n in ("fsync", "fdatasync", "sync"))

sys.addaudithook(hook)
sys.argv = [TOOL] + sys.argv[3:]
runpy.run_path(TOOL, run_name="__main__")
'''

FAKE_APLAY = r'''#!/usr/bin/env python3
import json, os, sys, time, wave
rec = os.environ["FAKE_APLAY_LOG"]
def log(d):
    try:
        with open(rec, "a") as f:
            f.write(json.dumps(d) + "\n")
    except OSError:
        pass
log({"start": time.time(), "args": sys.argv[1:]})
pcm = os.environ.get("FAKE_APLAY_PCM")
if pcm:
    # The sound card's start, as /proc/asound shows a running playback substream: its owner and trigger_time.
    time.sleep(float(os.environ.get("FAKE_APLAY_START_S", "0.05")))
    wall = os.environ.get("FAKE_APLAY_TSTAMP") == "wall"
    trig = time.time() if wall else time.monotonic()
    owner = int(os.environ.get("FAKE_APLAY_OWNER", os.getpid()))
    with open(pcm, "w") as f:
        f.write(f"state: RUNNING\nowner_pid   : {owner}\ntrigger_time: {trig:.9f}\ntstamp      : {trig:.9f}\n")
    log({"trigger": trig, "wall": wall, "trigger_wall": time.time()})
length = os.environ.get("FAKE_APLAY_SLEEP")
if length is None:  # as a sound card: the audio takes its own length (gale-key refuses a player that ends early)
    try:
        with wave.open(sys.argv[-1], "rb") as w:
            length = w.getnframes() / w.getframerate()
    except (OSError, EOFError, wave.Error):
        length = 0.3
time.sleep(float(length))
if pcm:
    with open(pcm, "w") as f:
        f.write("closed\n")
log({"end": time.time()})
sys.exit(int(os.environ.get("FAKE_APLAY_RC", "0")))
'''


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


class FakeFT897:
    """The FT-897D's CAT side on a pty: 5-byte frames in, Read Frequency & Mode answered.

    Like a live FT-897D (gale-rx on a bench rig; Hamlib's ft817_read_ack), it answers each set
    command, 01, 07, 08 and 88, with one acknowledgement byte, 00. ack=False sends none;
    ptt_ack_delay sends the 08 and 88 acknowledgements late, from a timer, without holding up
    the frames behind them. mode_flag is ORed into the 03 reply's mode byte (bit 7).

    fault: None; "mute" (never answers 03); "wrong-freq" / "wrong-mode" (answers 03 with
    another frequency / mode byte); "hangup-on-ptt" (closes the pty after PTT ON, so PTT OFF
    cannot be written); "trailing" (one extra byte after the 03 reply); "ack-ahead" (each 01's
    acknowledgement is held back; the one held last, the 01 just before 03, comes late, just
    ahead of the first 03 reply, and an earlier one is never sent); "ack-ahead-always" (a stray
    byte ahead of every 03 reply).

    mode and dig_shift: the mode it starts in, and how far a mode change into or out of DIG
    moves the frequency it reports, as a bench FT-897D did with menu 038 not at USER-U
    (ft897_fake.shifted). band_stack: None, no band stack; {Hz: mode byte}, a set frequency
    onto another band loads that band's stored mode (ft897_fake.band_change)."""

    def __init__(self, fault=None, ack=True, ptt_ack_delay=0.0, mode_flag=0, mode=0x01, dig_shift=0,
                 band_stack=None):
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.fault = fault
        self.ack, self.ptt_ack_delay, self.mode_flag = ack, ptt_ack_delay, mode_flag
        self._held_ack = b""
        self.frames = []  # (time.time(), bytes)
        self.freq, self.mode, self.ptt = 7_000_000, mode, False
        self.dig_shift = dig_shift
        self.stack = band_stack_model(band_stack)
        self.termios_at_first_frame = None
        self._stop = False
        self._buf = b""
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _reply(self, b):
        try:
            os.write(self.master, b)
        except OSError:
            pass

    def _run(self):
        while not self._stop:
            try:
                r, _, _ = select.select([self.master], [], [], 0.05)
            except (OSError, ValueError):
                return
            if not r:
                continue
            try:
                data = os.read(self.master, 64)
            except OSError:
                time.sleep(0.01)
                continue
            self._buf += data
            while len(self._buf) >= 5:
                f, self._buf = self._buf[:5], self._buf[5:]
                if self.termios_at_first_frame is None:
                    self.termios_at_first_frame = termios.tcgetattr(self.slave)
                self.frames.append((time.time(), f))
                self._handle(f)

    def _ack(self, late=0.0):
        if not self.ack:
            return
        if late:
            threading.Timer(late, self._reply, args=(b"\x00",)).start()
        else:
            self._reply(b"\x00")

    def _handle(self, f):
        op = f[4]
        if op == OP_SET_FREQ:
            hz = bcd_freq(f[:4])
            self.mode = band_change(self.freq, hz, self.mode, self.stack)
            self.freq = hz
            if self.fault == "ack-ahead" and self.ack:
                self._held_ack = b"\x00"
            else:
                self._ack()
        elif op == OP_SET_MODE:
            self.freq = shifted(self.freq, self.mode, f[0], self.dig_shift)
            self.mode = f[0]
            self._ack()
        elif op == OP_READ_FREQ_MODE:
            if self.fault == "mute":
                return
            hz = self.freq + 1000 if self.fault == "wrong-freq" else self.freq
            mode = 0x01 if self.fault == "wrong-mode" else self.mode
            reply = freq_bcd(hz) + bytes([mode | self.mode_flag])
            if self.fault == "trailing":
                reply += b"\x00"
            if self.fault == "ack-ahead-always":
                reply = b"\x00" + reply
            self._reply(self._held_ack + reply)
            self._held_ack = b""
        elif op == OP_PTT_ON:
            self.ptt = True
            if self.fault == "hangup-on-ptt":
                self._stop = True
                os.close(self.master)
                os.close(self.slave)
                return
            self._ack(self.ptt_ack_delay)
        elif op == OP_PTT_OFF:
            self.ptt = False
            self._ack(self.ptt_ack_delay)

    def ops(self):
        return [f[4] for _, f in self.frames]

    def time_of(self, op):
        return [t for t, f in self.frames if f[4] == op]

    def wait_for(self, op, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if op in self.ops():
                return True
            time.sleep(0.01)
        return op in self.ops()

    def close(self):
        if not self._stop:
            self._stop = True
            self.t.join(timeout=1)
            for fd in (self.master, self.slave):
                try:
                    os.close(fd)
                except OSError:
                    pass


def write_wav(path, seconds, rate=8000, hz=1800.0, amp=16000):
    import numpy as np
    n = int(seconds * rate)
    x = np.round(np.sin(2 * np.pi * hz * np.arange(n) / rate) * amp).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(x.tobytes())


def wav_sha(path):
    """The sha256 the controller puts in a key order (wav_sha256): of the WAV file's bytes, in hex."""
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def hashed(order):
    """The order with wav_sha256 for its WAV, as the controller sends it (a tone has none)."""
    if order.get("wav") and "wav_sha256" not in order:
        return dict(order, wav_sha256=wav_sha(order["wav"]))
    return order


class CollectiveGrant(unittest.TestCase):
    def test_ptt_lead_must_fit_inside_response_slot(self):
        answer = dict(to="ABC", peer="XYZ", call="anycall", addresses="@@?", slot=1, lqa=True, end=100)
        duration = 4 * .392
        remaining = duration + gale_key.PTT_SETTLE_S / 2
        now = answer["end"] + 46 * .392 / 3 - remaining
        self.assertTrue(gale_key.services.ale_slot_fits(answer, now, duration))
        self.assertFalse(gale_key.services.ale_slot_fits(answer, now, duration + gale_key.PTT_SETTLE_S))

    def test_selected_response_in_slot_only(self):
        service = types.SimpleNamespace(hc=None)
        identity = {"to": "ABC", "peer": "XYZ"}
        def check(**fields):
            req = {"ale_answer": dict(identity, **fields)}
            gale_key.Service.ale_answer_check(service, req, "ale", {"service": "test"})

        with unittest.mock.patch.object(gale_key, "service_call", return_value=("ABC", None)), \
                unittest.mock.patch.object(time, "time", return_value=100):
            check()
            for kind, addresses, slot, ticks in (("group", "ABC,DEF", 2, 28), ("group", "DEF,ABC", 1, 14),
                                                 ("anycall", "@@?", 16, 320), ("anycall", "@BC", 5, 100),
                                                 ("anycall", "@@C", 1, 20)):
                valid = dict(call=kind, addresses=addresses, slot=slot, end=100 - ticks * .392 / 3 - .01, lqa=False)
                check(**valid)
                for bad in (dict(end=100), dict(end=1), dict(slot=0), dict(slot=17), dict(slot=True),
                            dict(call="allcall", addresses="@?@"), dict(call="allcall", addresses="@C@"),
                            dict(addresses="DEF,GHI"), dict(addresses="@@X"), dict(addresses="@AB"),
                            dict(peer="ABCDEFGHI")):
                    with self.assertRaises(gale_key.Refused, msg=(kind, bad)):
                        check(**dict(valid, **bad))


class Base(unittest.TestCase):
    def setUp(self):
        # Every test stands in for a host gale-key is installed on: host_name is a fixed test name
        # (TEST_FAKE_HOSTNAME in gale-key's own process, GUARD) and HOST_CONF a fixture file. The
        # not-installed test points HOST_CONF at nothing.
        self.tmp = tempfile.TemporaryDirectory(prefix="gk6a_test.")
        self.d = self.tmp.name
        hc = os.path.join(self.d, "installed-gale-key.conf")
        open(hc, "w").close()
        for p in (unittest.mock.patch.object(gale_key, "host_name", return_value="testhost"),
                  unittest.mock.patch.object(gale_key, "HOST_CONF", hc),
                  unittest.mock.patch.object(gale_key, "FAKES", True),  # markers owned by the test user
                  unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_MARKER_UID": str(os.getuid())})):
            p.start()
            self.addCleanup(p.stop)
        self.tx = os.path.join(self.d, "tx")
        os.makedirs(self.tx)
        with open(os.path.join(self.tx, "6a-channels.txt"), "w") as f:
            f.write(f"# test channel list\n{FREQ}\n")
        self.asound = os.path.join(self.d, "asound")
        os.makedirs(os.path.join(self.asound, "FAKECARD"))
        with open(os.path.join(self.asound, "FAKECARD", "id"), "w") as f:
            f.write("FAKECARD\n")
        self.aplay = os.path.join(self.d, "fake_aplay.py")
        with open(self.aplay, "w") as f:
            f.write(FAKE_APLAY)
        os.chmod(self.aplay, 0o755)
        self.aplay_log = os.path.join(self.d, "aplay.jsonl")
        self.guard = os.path.join(self.d, "guard.py")
        with open(self.guard, "w") as f:
            f.write(GUARD)
        self.guard_log = os.path.join(self.d, "guard.jsonl")
        self.wav = os.path.join(self.d, "burst.wav")
        write_wav(self.wav, 0.5)
        self.radio = None

    def tearDown(self):
        if self.radio:
            time.sleep(0.2)  # let a watchdog that is exiting finish with the pty
            self.radio.close()
        self.assertEqual(self.bad_opens(), [], "a real device was opened")
        self.tmp.cleanup()

    def interlock(self, radio="FT-897D", written=None, date=None, with_written=True, host=None, with_host=True):
        written = written or utc_now()
        text = f"marker = {gale_key.INTERLOCK_NAME}\nradio = {radio}\ndate = {date or utc_now().date().isoformat()}\n"
        if with_host:
            text += f"host = {host or gale_key.host_name()}\n"
        if with_written:
            text += f"written = {written.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        path = os.path.join(self.tx, gale_key.INTERLOCK_NAME)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o644)  # as the root step writes it: writable by its owner alone

    def env(self, **kw):
        e = dict(os.environ, GALE_KEY_APLAY=self.aplay, GALE_KEY_ASOUND=self.asound,
                 FAKE_APLAY_LOG=self.aplay_log, TEST_FAKE_HOSTNAME="testhost")
        e.update({k: str(v) for k, v in kw.items()})
        return e

    def args(self, *extra, port=None, wav=True, fakes=True):
        a = ["--tx-dir", self.tx, "--cat-port", port or self.radio.path, "--audio-card", "FAKECARD",
             "--freq-hz", str(FREQ)]
        if fakes:
            a.append("--test-fakes")
        if wav:
            a += ["--wav", self.wav]
        return a + list(extra)

    def cmd(self, args):
        return [sys.executable, "-I", self.guard, self.guard_log, TOOL] + args

    def run_tool(self, args, timeout=60, **env):
        r = subprocess.run(self.cmd(args), capture_output=True, text=True, timeout=timeout, env=self.env(**env))
        lines = r.stdout.strip().splitlines()
        res = json.loads(lines[-1]) if lines else None
        return r.returncode, res, r.stderr

    def guard_records(self):
        if not os.path.exists(self.guard_log):
            return []
        with open(self.guard_log) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def bad_opens(self):
        return [r["open"] for r in self.guard_records() if "open" in r]

    def popens(self):
        return [r["popen"] for r in self.guard_records() if "popen" in r]

    def aplay_records(self):
        if not os.path.exists(self.aplay_log):
            return []
        with open(self.aplay_log) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def keylog(self):
        p = os.path.join(self.tx, gale_key.LOG_NAME)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def keylog_text(self):
        p = os.path.join(self.tx, gale_key.LOG_NAME)
        if not os.path.exists(p):
            return ""
        with open(p) as f:
            return f.read()




HOST = "testhost"

# The station controller's channel table, as its `radio` report gives a row it tuned
# (docs/station-controller.md, "What gale-key keeps"): (service, label) -> (dial_hz, mode). gale-key
# holds no channel table: the fake controller (FakeRx) reports these. A row with no service names
# none, and gale-key never keys it; TESTM3 names mars, which has no fixture table. TEST1A's passband
# is inside a 97.221(b) segment; TEST2B's is not, but is inside a 97.305(c) data segment; TESTPH is
# in the band but outside its data segment; TESTX is not inside any US amateur band. TEST1, TEST2,
# TEST3 and TESTAM are test-svc's (the radio in DIG, USB, LSB and AM: only DIG keys); TESTOUT is
# outside its range. TESTAU is auto-svc's. None of these is in the core: it keeps labels only.
CHANNELS = {
    (None, "TESTM1"): (14234560, "DIG"),
    ("mars", "TESTM3"): (14234560, "DIG"),
    ("amateur", "TEST1A"): (AUTO_FREQ, "DIG"),
    ("amateur", "TEST2B"): (DATA_FREQ, "DIG"),
    ("amateur", "TESTPH"): (PHONE_FREQ, "DIG"),
    ("amateur", "TESTX"): (14400000, "DIG"),
    ("test-svc", "TEST1"): (SVC_FREQ, "DIG"),
    ("test-svc", "TEST2"): (SVC_FREQ, "USB"),
    ("test-svc", "TEST3"): (SVC_FREQ, "LSB"),
    ("test-svc", "TESTAM"): (SVC_FREQ, "AM"),
    ("test-svc", "TESTOUT"): (SVC_OUT_FREQ, "DIG"),
    ("auto-svc", "TESTAU"): (SVC_FREQ, "DIG"),
}


# The amateur table carries no station ID (Alex, 2026-11-29: the 2G ALE sounding identifies the station,
# MIL-STD-188-141B). gale-key still sends an ID for a table that sets one, so the tests of that code
# use the amateur fixture with this ID set; shipped_table reads the fixture as it is.
TEST_STATION_ID = {"interval_s": 600, "margin_s": 30, "form": "cw", "wpm": 20, "tone_hz": 1000,
                   "level_dbfs": -10, "gap_s": 0.3, "counts": ["air", "first"]}


def shipped_table(name):
    with open(os.path.join(SERVICE_FIXTURES, name + ".json")) as f:
        return json.load(f)


def fixture_table(name):
    t = shipped_table(name)
    if name == "amateur":
        t["keying"]["station_id"] = dict(TEST_STATION_ID)
    return t


def auto_svc_table():
    """A fictional service whose automatic sends may key: test-svc with automatic control allowed
    over its whole range and two automatic modes."""
    t = fixture_table("test-svc")
    t["service"], t["display_name"] = "auto-svc", "Auto test service"
    t["radio"]["auto_segments_hz"] = t["radio"]["bands_hz"]
    t["keying"]["identity_file"] = "auto-svc/own_address.txt"
    t["messages"]["automatic_modes"] = ["machine", "routing"]
    return t


class Fixture(unittest.TestCase):
    """A station in a directory: host file, keying.json, identity files, the service tables, state
    directory, a fake PTT port, a fake core status and the fake controller's channel table."""

    def setUp(self):
        p = unittest.mock.patch.object(gale_key, "host_name", return_value=HOST)
        p.start()
        self.addCleanup(p.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="gk.")
        self.d = self.tmp.name
        self.station = os.path.join(self.d, "greybeard-ale")
        self.local = os.path.join(self.station, "local")
        self.state = os.path.join(self.d, "state")
        self.identity = os.path.join(self.local, "amateur", "own_address.txt")
        self.svc_identity = os.path.join(self.local, "test-svc", "own_address.txt")
        self.auto_identity = os.path.join(self.local, "auto-svc", "own_address.txt")
        self.keying_path = os.path.join(self.local, "keying.json")
        for x in (self.state, os.path.dirname(self.identity), os.path.dirname(self.svc_identity),
                  os.path.dirname(self.auto_identity)):
            os.makedirs(x)
        self.services = os.path.join(self.d, "services")  # owned by the test user, its trusted uid
        os.makedirs(self.services)
        os.chmod(self.services, 0o755)
        shutil.copyfile(os.path.join(SERVICE_FIXTURES, "test-svc.json"), os.path.join(self.services, "test-svc.json"))
        os.chmod(os.path.join(self.services, "test-svc.json"), 0o644)
        with open(os.path.join(self.services, "amateur.json"), "w") as f:  # the fixture with the test ID set
            json.dump(fixture_table("amateur"), f)
        os.chmod(os.path.join(self.services, "amateur.json"), 0o644)
        self.put_table(auto_svc_table())
        self.chans = dict(CHANNELS)  # the fake controller's channel table
        self.outbox = os.path.join(self.d, "outbox")
        os.makedirs(self.outbox)
        self.ptt = os.path.join(self.d, "ptt.fake")
        open(self.ptt, "w").close()
        self.asound = os.path.join(self.d, "asound")
        os.makedirs(os.path.join(self.asound, "FAKECARD"))
        with open(os.path.join(self.asound, "FAKECARD", "id"), "w") as f:
            f.write("FAKECARD\n")
        self.aplay = os.path.join(self.d, "fake_aplay.py")
        with open(self.aplay, "w") as f:
            f.write(FAKE_APLAY)
        os.chmod(self.aplay, 0o755)
        self.aplay_log = os.path.join(self.d, "aplay.jsonl")
        self.guard = os.path.join(self.d, "guard.py")
        with open(self.guard, "w") as f:
            f.write(GUARD)
        self.guard_log = os.path.join(self.d, "guard.jsonl")
        short = socket_scratch(os.path.join(self.d, "approve.sock"))
        if short:
            self.addCleanup(short.cleanup)
        socket_dir = short.name if short else self.d
        self.sock = os.path.join(socket_dir, "k.sock")
        self.usock = os.path.join(socket_dir, "u.sock")
        self.rx_sock = os.path.join(socket_dir, "rx.sock")  # the fake controller's control socket
        self.asock = os.path.join(socket_dir, "approve.sock")  # the root approver's socket
        self.rx_channel = None  # the channel the test keys: the fake controller reports the radio on it
        self.rx_claim = CLAIM  # the claim the fake controller reports
        self.rx_reply = None  # a reply of the test's own in place of that
        self.rx_replies = []  # replies for the next radio asks, in order (None: the default), then rx_reply
        self.rx_claim_reply = self.rx_tune_reply = None  # the fake controller's claim and tune answers
        # The radio table and the channel table of record the dummy-load confirmation is bound to
        # (docs/gale-tx.md, "The dummy-load interlock"): the repo's Gangleri table, and no table of
        # record until a test makes one.
        self.radios = os.path.join(self.d, "radios.json")
        shutil.copyfile(os.path.join(EXAMPLE, "plans", "radios.json"), self.radios)
        os.chmod(self.radios, 0o644)
        self.chdir = os.path.join(self.d, "channels")
        self.conf = os.path.join(self.d, "gale-key.conf")
        self.wav = os.path.join(self.d, "burst.wav")
        write_wav(self.wav, 0.5)
        self.core = {"ok": True, "emcon": False, "cap": {"per_hour": 12, "used": 0, "room": 12, "resets_at": 0}}
        self.core_port = None
        self.set_call(CALL)
        self.keying()
        self.radio = None
        self.write_conf()
        self.svc = None
        for k, v in (("GALE_KEY_TEST_MARKER_UID", str(os.getuid())), ("GALE_KEY_TEST_ROOT_UID", str(os.getuid())),
                     ("GALE_KEY_TEST_PEER_CGROUP", CONTROLLER_CGROUP),
                     ("GALE_KEY_TEST_CONTROLLER_CGROUP", CONTROLLER_PATH), (services.DIR_ENV, self.services)):
            p = unittest.mock.patch.dict(os.environ, {k: v})
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        if self.svc and self.svc.poll() is None:
            self.svc.send_signal(signal.SIGTERM)
            try:
                self.svc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.svc.kill()
        if self.radio:
            time.sleep(0.2)
            self.radio.close()
        self.assertEqual(self.bad_opens(), [], "a real device was opened")
        self.tmp.cleanup()

    def add_channel(self, label, hz, service, mode="DIG"):
        """A row of the controller's channel table, which the core holds by label alone."""
        self.chans[(service, label)] = (hz, mode)

    def put_table(self, table):
        path = os.path.join(self.services, table["service"] + ".json")
        with open(path, "w") as f:
            json.dump(table, f)
        os.chmod(path, 0o644)

    def write_conf(self, **kw):
        # cat-port is a retired key: an older installer writes it, and gale-key accepts and ignores it.
        kv = {"ptt-port": self.ptt, "cat-port": self.radio.path if self.radio else "/dev/pts/999",
              "audio-card": "FAKECARD", "station-dir": self.station, "state-dir": self.state, "socket": self.sock,
              "unkey-socket": self.usock, "ptt-line": "rts", "cat-ptt": "off",
              "core-api": f"127.0.0.1:{self.core_port or 1}",
              "rx-socket": self.rx_sock, "approver-socket": self.asock,
              "radio-table": self.radios, "channels-dir": self.chdir}
        kv.update({k.replace("_", "-"): v for k, v in kw.items()})
        with open(self.conf, "w") as f:
            f.write("# test host file\n" + "".join(f"{k} = {v}\n" for k, v in kv.items() if v is not None))

    def keying(self, **kw):
        """keying.json as the core writes it (its world and tx_world are no longer read)."""
        d = {"version": 1, "ptt_line": "RTS", "cat_ptt": False, "world": "both", "tx_world": "mars",
             "engineering_readouts": False, "screen_profile": "new:en", "station": "TESTCALL", "updated_at": 1}
        d.update(kw)
        with open(self.keying_path, "w") as f:
            json.dump(d, f)

    def set_call(self, text, path=None):
        path = path or self.identity
        if text is None:
            if os.path.exists(path):
                os.unlink(path)
            return
        with open(path, "w") as f:
            f.write("# test identity\n" + text + "\n")

    def marker(self, name, **kv):
        gale_key.write_marker(os.path.join(self.state, name), dict({"marker": name, "host": HOST, "written": "x"}, **kv))

    def antenna(self):
        """The antenna setup's hash as the station's tables give it now."""
        h, why = radio_mode.current_antenna_hash(self.radios, self.chdir, os.getuid(), ptt="gale-key")
        self.assertIsNone(why)
        return h

    def interlock(self, age_s=0, antenna=True, date=None):
        """The interlock as the approver writes it, written age_s ago, bound to the antenna setup
        now (antenna True), to the hash given, or to none (antenna None)."""
        now = utc_now() - datetime.timedelta(seconds=age_s)
        path = os.path.join(self.state, gale_key.INTERLOCK_NAME)
        a = self.antenna() if antenna is True else antenna
        with open(path, "w") as f:
            f.write(f"marker = {gale_key.INTERLOCK_NAME}\nradio = FT-897D\nhost = {HOST}\n"
                    f"date = {date or now.date().isoformat()}\n"
                    f"written = {now.strftime('%Y-%m-%dT%H:%M:%SZ')}\n" + (f"antenna = {a}\n" if a else ""))
        os.chmod(path, 0o644)

    def edit_radios(self, change):
        """The radio table, changed by change(table), written back root's (the test user's) 0644."""
        with open(self.radios) as f:
            t = json.load(f)
        change(t)
        with open(self.radios, "w") as f:
            json.dump(t, f)
        os.chmod(self.radios, 0o644)

    def channel_table(self, rows):
        """A channel table of record with one service file holding rows."""
        os.makedirs(self.chdir, exist_ok=True)
        path = os.path.join(self.chdir, "amateur.json")
        with open(path, "w") as f:
            json.dump({"version": 1, "service": "amateur", "channels": rows}, f)
        os.chmod(path, 0o644)

    def enable_air(self, ptt="rts"):
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt=ptt)
        self.marker(gale_key.ON_AIR_NAME, ptt=ptt)

    # -- records --
    def jsonl(self, path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def bad_opens(self):
        return [r["open"] for r in self.jsonl(self.guard_log) if "open" in r]

    def ptt_log(self):
        return self.jsonl(self.ptt)

    def keylog(self):
        return self.jsonl(os.path.join(self.state, gale_key.LOG_NAME))

    def events(self):
        return [r["event"] for r in self.keylog()]

    def aplay_records(self):
        return self.jsonl(self.aplay_log)


class InProcess(Fixture):
    """The gates, called directly on a Service with the fake PTT port held and a fake core."""

    def setUp(self):
        super().setUp()
        for name, v in (("FAKES", True), ("SERVING", True)):
            p = unittest.mock.patch.object(gale_key, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.fake_rx = FakeRx(self)  # the controller's radio report: the channel comes from it
        self.addCleanup(self.fake_rx.close)
        plan, fx = gale_key.Service.plan, self

        def tuned_plan(svc, req, *a, **kw):  # the controller has tuned the order's channel
            if isinstance(req, dict) and isinstance(req.get("channel"), str):
                fx.rx_channel = req["channel"]
            return plan(svc, req, *a, **kw)
        p = unittest.mock.patch.object(gale_key.Service, "plan", tuned_plan)
        p.start()
        self.addCleanup(p.stop)
        self.s = self.service()

    def service(self):
        s = gale_key.Service(gale_key.HostConf(self.conf))
        s.core_status = lambda **_options: (dict(self.core) if self.core is not None else None)
        s.ensure_port()
        self.assertIsNotNone(s.port, s.port_why)
        return s

    def plan(self, peer=None, **req):
        r = {"cmd": "key", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav, "claim": CLAIM}
        r.update(req)
        r = {k: v for k, v in r.items() if v is not None}
        return self.s.plan(r, time.time(), os.getuid() + 1 if peer is None else peer)

    def refused(self, exc=gale_key.Refused, peer=None, **req):
        with self.assertRaises(exc) as cm:
            self.plan(peer=peer, **req)
        return str(cm.exception)

    def h(self, req, pid=None):
        """A request on the socket, from the station controller's process unless pid says otherwise."""
        return self.s.handle(req, os.getuid() + 1, os.getpid() if pid is None else pid)


class NoCat(unittest.TestCase):
    """CAT PTT retires: gale-key never writes CAT and never tunes (docs/station-controller.md,
    "What gale-key keeps"). Only cat_guard, gale-rx's 0xBE guard, stays, and it is tested here."""

    def test_gale_key_has_no_cat_writer(self):
        for n in ("Cat", "CatPtt", "check_frame", "frame", "cmd_set_freq", "cmd_set_mode", "CMD_PTT_ON",
                  "CMD_PTT_OFF", "native_unkey_tries", "check_cat_port", "freq_bcd", "OP_PTT_ON", "cat_guard"):
            self.assertFalse(hasattr(gale_key, n), n)
        with open(TOOL) as f:
            src = f.read()
        for text in ("import serial", "self.s.write(", "--wd-cat-ptt", "--cat-port", "OP_PTT", "TIOCMBIS, struct.pack(\"I\", TIOCM[\"rts\"] | "):
            self.assertNotIn(text, src, text)

    def test_cat_guard_imports_without_side_effects(self):
        """gale-rx's CAT writer imports cat_guard: no environment change, no thread, nothing else."""
        code = ("import os, sys, threading; before = dict(os.environ); mods = set(sys.modules); "
                "sys.path.insert(0, sys.argv[1]); import cat_guard; "
                "print(dict(os.environ) == before, threading.active_count(), "
                "sorted(set(sys.modules) - mods - {'cat_guard'}))")
        r = subprocess.run([sys.executable, "-I", "-c", code, os.path.join(REPO, "tools")], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.stdout.strip(), "True 1 []", r.stderr)
        self.assertEqual(cat_guard.check_frame(b"\x00\x00\x00\x00\x88"), b"\x00\x00\x00\x00\x88")
        self.assertTrue(issubclass(cat_guard.ForbiddenFrame, ValueError))
        for f in (b"\xbe\x00\x00\x00\x00", b"\x00\x00\x00\x00\xbe"):
            with self.assertRaises(cat_guard.ForbiddenFrame):
                cat_guard.check_frame(f)


class CwId(unittest.TestCase):
    def test_timing_is_paris(self):
        self.assertEqual(gale_key.morse_units("E"), [(True, 1)])
        self.assertEqual(gale_key.morse_units("ET"), [(True, 1), (False, 3), (True, 3)])
        self.assertAlmostEqual(gale_key.morse_seconds("E", 20), 1.2 / 20)

    def test_audio_level_and_length(self):
        x = gale_key.morse_audio(CALL, 20, 1000.0, -10.0)
        self.assertAlmostEqual(x.size / gale_key.OUT_RATE, gale_key.morse_seconds(CALL, 20), delta=0.01)
        self.assertLessEqual(gale_key.peak_dbfs(x), -10.0 + 0.1)

    def test_unknown_character_refused(self):
        with self.assertRaises(gale_key.Refused):
            gale_key.morse_units("N0CALL!")

    def test_every_address_character_has_morse(self):
        for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
            gale_key.morse_units(ch)


class Identity(Fixture):
    """Identity is per service: the call is the first address in the service's own identity file
    that matches its own call_pattern (docs/services.md, Keying)."""

    PATTERN = fixture_table("amateur")["keying"]["call_pattern"]

    def test_rules(self):
        cases = [(None, None), ("", None), ("# only a comment", None), ("not_an_address", None),
                 ("n0call  anything after", CALL), ("bad!\nN0CALL", CALL)]
        for text, want in cases:
            self.set_call(text)
            self.assertEqual(gale_key.read_identity(self.identity, self.PATTERN)[0], want, text)

    def test_the_id_is_the_first_address_the_pattern_matches(self):
        """The characters are identity_set's (1 to 15 of A-Z, 0-9 and @, appliance-core api.md); the
        ID is the first address that matches the service's call_pattern."""
        for text, want in (("N0CALL@\nN0CALL", CALL), ("HFN\nN0CALL", "HFN"), ("N0CALL@", None),
                           ("AA4XX", "AA4XX"), ("2E0ABC", "2E0ABC"), ("K1A", "K1A"), ("W1AW", "W1AW"),
                           ("n0call", CALL), ("N0CALL-1", None), ("N0@CALL", None), ("1234", "1234"),
                           ("N0CALLLONGER", "N0CALLLONGER"), ("A" * 16, None)):
            self.set_call(text)
            self.assertEqual(gale_key.read_identity(self.identity, self.PATTERN)[0], want, text)
        self.set_call("N0CALL\nTEST1")
        self.assertEqual(gale_key.read_identity(self.identity, "^TEST[0-9]$")[0], "TEST1")

    def test_amateur_individual_addresses(self):
        for address in ("A", "BEACON", "K9ZZ1", "K9ZZ12", "K91", "A" * 15):
            self.set_call(address)
            self.assertEqual(gale_key.read_identity(self.identity, self.PATTERN)[0], address)

    def test_each_service_reads_its_own_file(self):
        hc = gale_key.HostConf(self.conf)
        self.set_call(SVC_CALL, self.svc_identity)
        self.assertEqual(gale_key.service_call(hc, fixture_table("amateur"))[0], CALL)
        self.assertEqual(gale_key.service_call(hc, fixture_table("test-svc"))[0], SVC_CALL)
        self.set_call(None)  # a test-svc key never needs the amateur file
        self.assertEqual(gale_key.service_call(hc, fixture_table("test-svc"))[0], SVC_CALL)
        self.assertIsNone(gale_key.service_call(hc, fixture_table("amateur"))[0])

    def test_an_identity_file_outside_local_is_refused(self):
        hc = gale_key.HostConf(self.conf)
        for rel in ("../own_address.txt", "/etc/own_address.txt", "a/../../b"):
            t = fixture_table("test-svc")
            t["keying"]["identity_file"] = rel
            with self.assertRaisesRegex(gale_key.Refused, "under the station's local/"):
                gale_key.identity_path(hc, t)
        t["keying"]["identity_file"] = None
        self.assertIsNone(gale_key.identity_path(hc, t))


class HostFile(Fixture):
    def test_retired_caps_are_ignored_but_unknown_keys_are_refused(self):
        self.write_conf(key_per_hour="unused", max_key_s="unused")
        hc = gale_key.HostConf(self.conf)
        self.assertEqual(hc.retired, ["cat-port", "key-per-hour", "max-key-s"])
        self.write_conf(key_per_hour="off", max_key_s="120", keys_per_hour="1")
        with self.assertRaisesRegex(gale_key.Refused, "unknown key 'keys-per-hour'"):
            gale_key.HostConf(self.conf)

    def test_retired_keys_are_accepted_and_listed(self):
        """A host file an older installer wrote still loads; gale-key reads none of these."""
        self.write_conf(cat_backend="hamlib", amateur_plan="/x/hfn", dig_sideband="lsb", identity="/x/own",
                        mode="USB", cat_baud="4800", channel_plan="/x/TEST.channels")
        hc = gale_key.HostConf(self.conf)
        self.assertEqual(hc.retired, ["amateur-plan", "cat-backend", "cat-baud", "cat-port", "channel-plan",
                                      "dig-sideband", "identity", "mode"])
        for attr in ("amateur_plan", "dig_sideband", "identity", "mode", "cat_port", "cat_baud", "channel_plan"):
            self.assertFalse(hasattr(hc, attr), attr)

    def test_bad_values(self):
        for kw in ({"ptt_line": "cts"}, {"cat_ptt": "maybe"},
                   {"bogus": "1"}, {"core_api": "10.0.0.1:4100"}, {"core_api": "127.0.0.1:x"},
                   {"controller_unit": "gale-rx"}, {"controller_unit": "../x.service"}):
            self.write_conf(**kw)
            with self.assertRaises(gale_key.Refused, msg=kw):
                gale_key.HostConf(self.conf)

    def test_defaults(self):
        with open(self.conf, "w") as f:
            f.write("audio-card = FAKECARD\n")
        hc = gale_key.HostConf(self.conf)
        self.assertEqual((hc.ptt_port, hc.socket, hc.unkey_socket, hc.state_dir, hc.core_api, hc.rx_socket),
                         ("/dev/scu17-ptt", "/run/gale-key/key.sock", "/run/gale-key/unkey.sock",
                          "/var/lib/gale-key", ("127.0.0.1", 4100), "/run/gale-rx/control.sock"))
        self.assertEqual(hc.controller_unit, "gale-rx.service")
        self.assertEqual(hc.keying, os.path.join(hc.station_dir, "local", "keying.json"))
        self.assertIsNone(hc.outbox)
        self.assertFalse(hc.cat_ptt)
        self.assertEqual(hc.keyed_dir, "/var/lib/gale-key/keyed")  # no keyed-dir: in the state directory, as before

    def test_keyed_dir_is_a_setting_and_absolute(self):
        self.write_conf(keyed_dir="/run/greybeard/tx/keyed")
        self.assertEqual(gale_key.HostConf(self.conf).keyed_dir, "/run/greybeard/tx/keyed")
        self.write_conf(keyed_dir="run/keyed")
        with self.assertRaises(gale_key.Refused):
            gale_key.HostConf(self.conf)

    def test_the_controller_unit_is_a_setting(self):
        self.write_conf(controller_unit="station-controller@1.service")
        self.assertEqual(gale_key.HostConf(self.conf).controller_unit, "station-controller@1.service")


class KeyingFile(Fixture):
    def hc(self):
        return gale_key.HostConf(self.conf)

    def test_reads_the_cores_file(self):
        k = gale_key.Keying(self.hc())
        self.assertEqual((k.method, k.ptt_line), ("rts", "rts"))
        self.keying(ptt_line="DTR")
        self.assertEqual(gale_key.Keying(self.hc()).method, "dtr")
        for w in ({"world": "amateur", "tx_world": "amateur"}, {"world": "x", "tx_world": "y"}, {}):
            self.keying(**w)  # world and tx_world are the core's: gale-key reads neither
            self.assertEqual(gale_key.Keying(self.hc()).method, "rts")
        self.assertFalse(hasattr(gale_key.Keying(self.hc()), "tx_world"))

    def test_cat_ptt_is_retired(self):
        self.keying(cat_ptt=True, ptt_line=None)
        with self.assertRaisesRegex(gale_key.Refused, "CAT PTT, which is retired"):
            gale_key.Keying(self.hc())
        self.keying(cat_ptt=True, ptt_line="RTS")
        with self.assertRaisesRegex(gale_key.Refused, "retired"):
            gale_key.Keying(self.hc())

    def test_missing_or_bad_means_nothing_keys(self):
        os.unlink(self.keying_path)
        with self.assertRaisesRegex(gale_key.Refused, "nothing keys"):
            gale_key.Keying(self.hc())
        with open(self.keying_path, "w") as f:
            f.write("{not json")
        with self.assertRaises(gale_key.Refused):
            gale_key.Keying(self.hc())
        for kw in ({"version": 2}, {"ptt_line": "rts"}, {"ptt_line": "CTS"}, {"cat_ptt": "no"}, {"ptt_line": None}):
            self.keying(**kw)
            with self.assertRaises(gale_key.Refused, msg=kw):
                gale_key.Keying(self.hc())
            self.keying(version=1, ptt_line="RTS", cat_ptt=False)


class Channels(InProcess):
    """gale-key holds no channel table and reads no channel plan: the channel's label, service,
    dial and mode come from the station controller's radio report (docs/station-controller.md,
    "What gale-key keeps"). The core keeps labels only."""

    def setUp(self):
        super().setUp()
        self.enable_air()

    def test_no_channel_table_and_no_plan_reader(self):
        for name in ("channels", "read_amateur_plan", "read_core_plan"):
            self.assertFalse(hasattr(gale_key, name), name)
        self.assertNotIn("channel-plan", gale_key.HostConf.KNOWN)
        self.assertIn("channel-plan", gale_key.HostConf.RETIRED)

    def test_the_row_is_the_controllers_report(self):
        p = self.plan()
        self.assertEqual(p["channel"], {"label": "TEST1A", "dial_hz": AUTO_FREQ, "mode": "DIG"})
        self.assertEqual(self.fake_rx.cmds(), ["radio"])
        self.add_channel("TEST1A", AUTO_FREQ + 500, "amateur")  # the controller's table moved the dial
        self.assertEqual(self.plan()["channel"]["dial_hz"], AUTO_FREQ + 500)

    def test_a_label_the_core_holds_alone_is_planned_from_the_controller(self):
        """A channel added to the core by label has no dial there: the controller supplies it."""
        plan = os.path.join(self.d, "labels.channels")
        with open(plan, "w") as f:
            f.write("PNA CHANNEL PLAN 1\nTESTLB\n")  # labels only, no dial: never read
        self.write_conf(channel_plan=plan)
        self.s = self.service()
        self.assertIn("not on channel TESTLB", self.refused(channel="TESTLB"))  # not in the controller's table
        self.add_channel("TESTLB", AUTO_FREQ, "amateur")
        p = self.plan(channel="TESTLB")
        self.assertEqual((p["channel"]["label"], p["channel"]["dial_hz"], p["service"]),
                         ("TESTLB", AUTO_FREQ, "amateur"))

    def test_the_report_must_be_the_orders_channel_service_and_claim(self):
        self.rx_reply = {"ok": True, "dial_hz": AUTO_FREQ, "mode": "DIG", "channel": "TEST2B", "service": "amateur",
                         "claim": CLAIM}
        self.assertIn("not on channel TEST1A", self.refused())
        self.rx_reply = dict(self.rx_reply, channel="TEST1A", service="test-svc")
        self.assertIn("TEST1A is a test-svc channel, not amateur", self.refused())
        self.rx_reply = dict(self.rx_reply, service="amateur", claim="C-other")
        self.assertIn("not under the order's claim", self.refused())
        p = self.s.plan({"kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav}, time.time(),
                        os.getuid() + 1, for_key=False)  # a prepare with no claim: the claim is not checked
        self.assertIsNone(p["claim"])
        self.rx_reply = "silent"
        self.assertIn("the channel can't be checked", self.refused())
        for why in (self.refused(channel="Bad|Label"), self.refused(channel=7)):
            self.assertIn("channel is the channel's label", why)

    def test_no_dial_is_ever_in_a_refusal(self):
        self.rx_reply = {"ok": True, "dial_hz": 14400000, "mode": "DIG", "channel": "TEST1A", "service": "amateur",
                         "claim": CLAIM}
        self.assertNotIn("14400000", self.refused(control="local"))


class ControllerOnly(InProcess):
    """Orders come from the controller only (docs/station-controller.md, "What gale-key keeps"):
    the peer's /proc/<pid>/cgroup names the controller's systemd unit, gale-rx.service by default."""

    def setUp(self):
        super().setUp()
        self.enable_air()
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"})
        p.start()
        self.addCleanup(p.stop)

    def test_only_the_0_line_is_read(self):
        """The peer's place is the path of the one "0::" line (cgroup v2), whole. A v1 hierarchy line
        is never read, and no line means no place."""
        for text, want in ((CONTROLLER_CGROUP, CONTROLLER_PATH),
                           ("0::/system.slice/gale-rx.service", CONTROLLER_PATH),
                           (SPOOF_CGROUP, SPOOF_CGROUP[3:-1]),
                           ("0::/system.slice/gale-rx.service/child\n", "/system.slice/gale-rx.service/child"),
                           ("0::/system.slice/gale-rx.service/\n", "/system.slice/gale-rx.service/"),
                           ("0::/system.slice/gale-rx.service (deleted)\n", "/system.slice/gale-rx.service (deleted)"),
                           ("12:pids:/system.slice/x.service\n1:name=systemd:/system.slice/gale-rx.service\n", None),
                           ("1:name=systemd:/system.slice/gale-rx.service\n0::/user.slice/x.scope\n",
                            "/user.slice/x.scope"),
                           ("0::/system.slice/gale-rx.service\n0::/user.slice/x.scope\n", None),  # two: neither
                           ("00::/system.slice/gale-rx.service\n", None), (" 0::/system.slice/gale-rx.service\n", None),
                           ("", None), (None, None), ("garbage", None)):
            self.assertEqual(gale_key.cgroup_v2_path(text), want, text)
        self.assertFalse(hasattr(gale_key, "cgroup_names_unit"))  # the last-part match is gone

    def test_this_process_is_not_the_controller(self):
        """The real /proc: the test runner is in no gale-rx.service."""
        with unittest.mock.patch.object(gale_key, "FAKES", False):
            text = gale_key.peer_cgroup(os.getpid())
        self.assertIsInstance(text, str)
        self.assertNotEqual(gale_key.cgroup_v2_path(text), CONTROLLER_PATH)

    def service_with_peer(self, text):
        s = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid, t=text: t)
        s.core_status = lambda **_options: dict(self.core)
        s.ensure_port()
        self.addCleanup(s.port.close)
        return s

    def test_a_unit_of_the_same_name_elsewhere_is_not_the_controller(self):
        """Review 1, the spoof: a user unit started with `systemd-run --user --unit=gale-rx` ends in
        the unit's name. The whole path must be the controller unit's control group."""
        tokenless = {"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.wav,
                     "service": "amateur", "channel": "TEST1A", "claim": CLAIM}
        for text in (SPOOF_CGROUP,
                     "0::/user.slice/user-1000.slice/user@1000.service/gale-rx.service\n",
                     "0::/gale-rx.service\n", "0::/system.slice/x.slice/gale-rx.service\n",
                     "0::/system.slice/gale-rx.service/child\n", "0::/system.slice/gale-rx.service/\n",
                     "0::/system.slice/gale-rx.service (deleted)\n",
                     "0::system.slice/gale-rx.service\n",
                     "1:name=systemd:/system.slice/gale-rx.service\n",  # a v1 line: never read
                     "1:name=systemd:/system.slice/gale-rx.service\n0::/user.slice/x.scope\n",
                     "0::/user.slice/x.scope\n0::/system.slice/gale-rx.service\n"):
            s = self.service_with_peer(text)
            self.assertFalse(s.from_controller(os.getpid()), text)
            self.refusals(s, os.getpid())
            rep = s.handle(tokenless, os.getuid() + 1, os.getpid())
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, (text, rep))
            self.assertIn("orders come from the station controller only", rep["reason"], text)
            self.assertIn("no operator confirmation", s.key(tokenless, os.getuid() + 1, os.getpid())["reason"], text)
        self.assertNotIn("key-up", self.events())
        self.assertTrue(self.service_with_peer(CONTROLLER_CGROUP).from_controller(os.getpid()))

    # -- the controller unit's control group, resolved once at start --
    def systemctl(self, answers):
        """A stand-in for subprocess.run: answers maps "system" and "user" to (returncode, stdout),
        or to an exception to raise. Returns (run, the argv lists it was given)."""
        calls = []

        def run(argv, **kw):
            calls.append(list(argv))
            got = answers["user" if "--user" in argv else "system"]
            if isinstance(got, Exception):
                raise got
            return types.SimpleNamespace(returncode=got[0], stdout=got[1])
        return run, calls

    USER_PATH = "/user.slice/user-1000.slice/user@1000.service/app.slice/gale-rx.service"
    SHOW = ["show", "-p", "LoadState", "-p", "ControlGroup", "gale-rx.service"]

    def asked(self, system, user):
        """controller_cgroup with these two answers: (the group, the argv lists, the cause)."""
        run, calls = self.systemctl({"system": system, "user": user})
        cause = []
        with unittest.mock.patch.object(gale_key, "FAKES", False):
            got = gale_key.controller_cgroup("gale-rx.service", run=run, cause=cause)
        return got, [c[1:] for c in calls], cause

    def test_the_system_managers_unit_is_taken_and_the_users_is_never_asked(self):
        user = (0, shows(self.USER_PATH))
        got, calls, cause = self.asked((0, shows(CONTROLLER_PATH)), user)
        self.assertEqual((got, calls, cause), (CONTROLLER_PATH, [self.SHOW], []))

    def test_a_stopped_system_unit_is_never_replaced_by_a_user_unit(self):
        """The system manager has the unit (any LoadState but not-found), with no control group or a wrong one."""
        user = (0, shows(self.USER_PATH))
        for state, group in (("loaded", ""), ("masked", ""), ("error", ""), ("bad-setting", ""),
                             ("loaded", "/system.slice/other.service")):
            got, calls, cause = self.asked((0, shows(group, state)), user)
            self.assertEqual((got, calls, cause), (None, [self.SHOW], []), (state, group))

    def test_the_users_manager_is_asked_when_the_system_has_no_such_unit(self):
        absent = (0, shows(state="not-found"))
        got, calls, cause = self.asked(absent, (0, shows(self.USER_PATH)))
        self.assertEqual((got, calls, cause), (self.USER_PATH, [self.SHOW, ["--user", *self.SHOW]], []))
        for user in ((0, shows()), absent):  # stopped there, or in neither
            self.assertEqual(self.asked(absent, user)[::2], (None, []), user)
        self.assertEqual(self.asked(absent, (1, ""))[::2], (None, [gale_key.NO_ANSWER]))

    def test_no_answer_of_the_system_manager_never_asks_the_users(self):
        """A timeout, a failed or missing systemctl, or an answer that is not the two properties asked for."""
        user = (0, shows(self.USER_PATH))
        for system in (subprocess.TimeoutExpired("systemctl", 5), OSError("no systemctl"), (1, ""),
                       (1, shows(CONTROLLER_PATH)), (0, ""), (0, "\n"), (0, CONTROLLER_PATH + "\n"),
                       (0, "ControlGroup=\n"), (0, "LoadState=not-found\n")):
            got, calls, cause = self.asked(system, user)
            self.assertEqual((got, calls, cause), (None, [self.SHOW], [gale_key.NO_ANSWER]), system)

    def test_the_users_manager_is_asked_with_a_runtime_directory(self):
        """gale-key is a system service with no XDG_RUNTIME_DIR: systemctl --user finds the user
        manager by it. One already set is kept."""
        envs = []

        def run(argv, **kw):
            envs.append(("--user" in argv, kw["env"].get("XDG_RUNTIME_DIR"), kw.get("timeout")))
            return types.SimpleNamespace(returncode=0, stdout=shows(state="not-found").encode())
        with unittest.mock.patch.object(gale_key, "FAKES", False):
            env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                self.assertIsNone(gale_key.controller_cgroup("gale-rx.service", run=run))
            with unittest.mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/elsewhere"}):
                self.assertIsNone(gale_key.controller_cgroup("gale-rx.service", run=run))
        t = gale_key.SYSTEMCTL_TIMEOUT_S
        self.assertEqual(envs, [(False, None, t), (True, f"/run/user/{os.getuid()}", t),
                                (False, "/run/user/elsewhere", t), (True, "/run/user/elsewhere", t)])
        self.assertLessEqual(t, 5.0)

    def test_an_answer_that_is_not_the_units_control_group_is_not_believed(self):
        unit = "gale-rx.service"
        with unittest.mock.patch.object(gale_key, "FAKES", False):
            for out in ("/\n", "system.slice/gale-rx.service\n", "/system.slice/other.service\n",
                        "/system.slice/not-gale-rx.service\n", "/system.slice/gale-rx.service/\n",
                        "/system.slice/gale-rx.service\n/user.slice/gale-rx.service\n", "/gale-rx.service extra\n",
                        "ControlGroup=/system.slice/gale-rx.service\n", "/system.slice/../gale-rx.service\n",
                        "/system.slice//gale-rx.service\n", "/system.slice/./gale-rx.service\n"):
                answer = (0, "LoadState=loaded\nControlGroup=" + out)
                run, _ = self.systemctl({"system": answer, "user": answer})
                self.assertIsNone(gale_key.controller_cgroup(unit, run=run), out)
            answer = (1, shows(CONTROLLER_PATH))
            run, _ = self.systemctl({"system": answer, "user": answer})
            self.assertIsNone(gale_key.controller_cgroup(unit, run=run))  # a failed systemctl says nothing

    def test_the_stand_in_is_for_test_fakes_only(self):
        absent = (0, shows(state="not-found"))
        run, calls = self.systemctl({"system": absent, "user": absent})
        self.assertEqual(gale_key.controller_cgroup("gale-rx.service", run=run), CONTROLLER_PATH)  # FAKES: the stand-in
        self.assertEqual(calls, [])
        with unittest.mock.patch.object(gale_key, "FAKES", False):
            self.assertIsNone(gale_key.controller_cgroup("gale-rx.service", run=run))
        self.assertEqual(len(calls), 2)

    def test_it_is_resolved_once_when_the_service_starts(self):
        self.assertEqual(self.s.controller_cgroup, CONTROLLER_PATH)
        with unittest.mock.patch.object(gale_key, "controller_cgroup", side_effect=AssertionError("asked again")):
            self.assertTrue(self.h({"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur",
                                    "wav": self.wav})["ok"])
            self.assertTrue(self.h({"cmd": "status"})["ok"])
        self.assertEqual(self.h({"cmd": "status"})["controller_cgroup"], "resolved")

    # -- the controller starts after gale-key (mARScom-station#148) --
    ORDER = {"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur"}

    def without_controller(self, peer=CONTROLLER_CGROUP):
        """A service that started while systemd named no control group for the controller."""
        with unittest.mock.patch.dict(os.environ, GALE_KEY_TEST_CONTROLLER_CGROUP=""):
            s = self.service_with_peer(peer)
        self.assertIsNone(s.controller_cgroup)
        return s

    def order(self, s):
        return s.handle(dict(self.ORDER, wav=self.wav), os.getuid() + 1, os.getpid())

    def systemd(self, answer):
        """The real controller_cgroup asks answer[0] through subprocess.run, no stand-in: a control group,
        a return code, or an exception. Returns the keyword arguments of each call."""
        calls = []

        def run(argv, **kw):
            calls.append(kw)
            got = answer[0]
            if isinstance(got, Exception):
                raise got
            rc, out = (got, "") if isinstance(got, int) else (0, shows(got))
            return types.SimpleNamespace(returncode=rc, stdout=out)
        env = {k: v for k, v in os.environ.items() if k != "GALE_KEY_TEST_CONTROLLER_CGROUP"}
        for p in (unittest.mock.patch.dict(os.environ, env, clear=True),
                  unittest.mock.patch.object(gale_key.subprocess, "run", run)):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_a_controller_started_after_gale_key_is_taken_at_the_next_order(self):
        s = self.without_controller()
        with unittest.mock.patch.dict(os.environ, GALE_KEY_TEST_CONTROLLER_CGROUP=""):
            rep = self.order(s)
        self.assertEqual((rep["ok"], rep["exit"]), (False, gale_key.EXIT_REFUSED), rep)
        self.assertIn("has no control group", rep["reason"])
        self.assertIn("start the station controller", rep["reason"])
        self.assertNotIn("restart gale-key", rep["reason"])
        rep = self.order(s)  # at once: no wait for the periodic question
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(s.handle({"cmd": "status"}, os.getuid(), os.getpid())["controller_cgroup"], "resolved")
        self.assertIn("controller-found", self.events())

    def test_a_late_controller_passes_the_same_check(self):
        """A wrong unit or a path that is not absolute is not believed; once the group is found, a peer on
        another path is refused as before."""
        s = self.without_controller(SPOOF_CGROUP)
        answer = ["/system.slice/other.service"]
        self.systemd(answer)
        for wrong in ("/system.slice/other.service", "system.slice/gale-rx.service", "/"):
            answer[0] = wrong
            self.assertIn("has no control group", self.order(s)["reason"], wrong)
            self.assertIsNone(s.controller_cgroup, wrong)
        answer[0] = CONTROLLER_PATH
        rep = self.order(s)
        self.assertEqual(s.controller_cgroup, CONTROLLER_PATH)
        self.assertFalse(rep["ok"], rep)
        self.assertIn("the peer does not run in gale-rx.service", rep["reason"])

    def test_the_question_is_rate_limited_and_ends_when_the_group_is_found(self):
        s = self.without_controller()
        answer = [""]
        calls = self.systemd(answer)
        for _ in range(20):
            s.find_controller()
            s.handle({"cmd": "status"}, os.getuid(), os.getpid())
        self.assertEqual(len(calls), 0)  # within CGROUP_RETRY_S of the question at start
        self.assertGreaterEqual(gale_key.CGROUP_RETRY_S, 2.0)
        s.cgroup_asked -= gale_key.CGROUP_RETRY_S
        for _ in range(20):
            s.find_controller()
        self.assertEqual(len(calls), 1)  # one question: the system unit is there, stopped
        self.order(s)
        self.assertEqual(len(calls), 2)  # an order asks at once, one time
        answer[0] = CONTROLLER_PATH
        self.assertTrue(self.order(s)["ok"])
        self.assertEqual(len(calls), 3)
        answer[0] = "/user.slice/gale-rx.service"  # found: kept, and never asked again
        s.cgroup_asked -= gale_key.CGROUP_RETRY_S
        s.find_controller()
        self.assertTrue(self.order(s)["ok"])
        self.assertEqual((len(calls), s.controller_cgroup), (3, CONTROLLER_PATH))

    def test_systemd_is_not_asked_while_keyed(self):
        s = self.without_controller()
        calls = self.systemd([CONTROLLER_PATH])
        s.cgroup_asked -= gale_key.CGROUP_RETRY_S
        s.keyed = True
        s.find_controller()
        s.find_controller(for_order=True)
        here, there = socket.socketpair()  # an order that arrives during a key (busy_poll)
        with here, there:
            there.sendall(json.dumps(dict(self.ORDER, wav=self.wav)).encode() + b"\n")
            s.one(here, busy=True)
            self.assertIn("busy: keyed", there.recv(4096).decode())
        self.assertEqual(calls, [])
        s.keyed = False
        s.find_controller()
        self.assertEqual((len(calls), s.controller_cgroup), (1, CONTROLLER_PATH))

    def test_a_systemctl_that_hangs_or_fails_refuses_and_is_asked_again(self):
        s = self.without_controller()
        answer = [1]
        calls = self.systemd(answer)
        for bad in (subprocess.TimeoutExpired("systemctl", gale_key.SYSTEMCTL_TIMEOUT_S), OSError("no systemctl"), 1):
            answer[0] = bad
            rep = self.order(s)
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, (bad, rep))
            self.assertIn("systemd did not answer about gale-rx.service", rep["reason"], bad)
            self.assertNotIn("start the station controller", rep["reason"], bad)
            why = s.handle({"cmd": "status"}, os.getuid(), os.getpid())["why_not"]
            self.assertTrue(any("systemd did not answer" in w for w in why), why)
        answer[0] = ""  # it answers again, the unit stopped: the controller is what to start
        self.assertIn("start the station controller", self.order(s)["reason"])
        self.assertEqual({kw["timeout"] for kw in calls}, {gale_key.SYSTEMCTL_TIMEOUT_S})
        answer[0] = CONTROLLER_PATH
        self.assertTrue(self.order(s)["ok"])

    def test_the_serving_loop_finds_a_late_controller_with_no_order(self):
        s = self.without_controller()
        asked = []

        def resolve(unit, **kw):
            asked.append(time.monotonic())
            if len(asked) < 2:
                return None
            s.stop = True
            return CONTROLLER_PATH
        s.cgroup_asked = time.monotonic()
        signals = [(n, signal.getsignal(n)) for n in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)]
        guard = threading.Timer(10, lambda: setattr(s, "stop", True))
        self.addCleanup(lambda: [signal.signal(n, h) for n, h in signals])
        with unittest.mock.patch.object(gale_key, "controller_cgroup", resolve), \
                unittest.mock.patch.object(gale_key, "CGROUP_RETRY_S", 0.2), \
                unittest.mock.patch.object(gale_key, "PORT_RETRY_S", 0.02):
            guard.start()
            try:
                self.assertEqual(s.serve(), gale_key.EXIT_OK)
            finally:
                guard.cancel()
        self.assertEqual(s.controller_cgroup, CONTROLLER_PATH)
        self.assertEqual(len(asked), 2)
        self.assertGreaterEqual(asked[1] - asked[0], 0.2)

    def test_unresolved_it_takes_no_controller_order(self):
        """No control group for the unit at start (not running, not installed, no systemctl): every
        order from the controller is refused, the genuine controller's too, a step's as well."""
        self.interlock()
        for stand_in in ("", "/system.slice/other.service"):
            with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONTROLLER_CGROUP": stand_in}):
                for text in (CONTROLLER_CGROUP, SPOOF_CGROUP, "0::\n", "0::/\n", ""):
                    s = self.service_with_peer(text)
                    self.assertIsNone(s.controller_cgroup)
                    self.assertFalse(s.from_controller(os.getpid()), text)
                    reps = self.refusals(s, os.getpid())
                    self.assertIn("has no control group", reps[0]["reason"])
                st = s.handle({"cmd": "status"}, os.getuid(), os.getpid())
                self.assertEqual(st["controller_cgroup"], "unresolved")
                self.assertFalse(st["ready"])
                self.assertTrue(any("no control group" in w for w in st["why_not"]), st["why_not"])
                bench = {"cmd": "prepare", "kind": "bench", "channel": "TEST2B", "service": "amateur", "tone": 1000}
                rep = s.handle(bench, os.getuid(), os.getpid())  # the test uid stands for root: no exception
                self.assertIn("orders come from the station controller only", rep["reason"])
        self.assertNotIn("key-up", self.events())

    def refusals(self, s, pid):
        reps = [s.handle({"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur",
                          "wav": self.wav}, os.getuid(), pid),
                s.handle({"cmd": "key", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav,
                          "claim": CLAIM, "token": "0" * 32}, os.getuid(), pid),
                s.handle({"cmd": "grant", "mode": "machine", "service": "auto-svc", "token": "0" * 32}, os.getuid(),
                         pid)]
        for rep in reps:
            self.assertEqual((rep["ok"], rep["exit"]), (False, gale_key.EXIT_REFUSED), rep)
            self.assertIn("orders come from the station controller only", rep["reason"])
        return reps

    def test_an_order_not_from_the_controller_is_refused(self):
        for other in ("0::/system.slice/gale-key.service\n", "0::/user.slice/user-1000.slice/session-2.scope\n", ""):
            s = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid, t=other: t)
            s.core_status = lambda **_options: dict(self.core)
            s.ensure_port()
            reps = self.refusals(s, os.getpid())
            self.assertIn("gale-rx.service", reps[0]["reason"])
            s.port.close()
        self.assertIn("order-refused", self.events())
        self.assertNotIn("key-up", self.events())

    def test_no_peer_pid_is_never_the_controller(self):
        self.refusals(self.s, None)

    def test_status_revoke_and_unkey_are_not_orders(self):
        s = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid: "")
        s.core_status = lambda **_options: dict(self.core)
        s.ensure_port()
        self.assertTrue(s.handle({"cmd": "status"}, os.getuid(), os.getpid())["ok"])
        self.assertTrue(s.handle({"cmd": "revoke", "mode": "all"}, os.getuid(), os.getpid())["ok"])
        self.assertTrue(s.handle({"cmd": "unkey"}, os.getuid(), os.getpid())["ok"])
        s.port.close()

    def test_the_controller_passes_the_gate(self):
        rep = self.h({"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav})
        self.assertTrue(rep["ok"], rep)

    def test_the_expected_unit_is_the_host_files(self):
        """The control group asked for at start is that of controller-unit in the host file."""
        self.write_conf(controller_unit="station-ctl.service", core_api=f"127.0.0.1:{self.core_port or 1}")
        asked = []

        def resolve(unit, **kw):
            asked.append(unit)
            return "/system.slice/" + unit
        with unittest.mock.patch.object(gale_key, "controller_cgroup", resolve):
            s = self.service_with_peer(CONTROLLER_CGROUP)  # the peer is in gale-rx.service, not the controller
            self.assertEqual(asked, ["station-ctl.service"])
            self.assertIn("station-ctl.service", self.refusals(s, os.getpid())[0]["reason"])
            s = self.service_with_peer("0::/system.slice/station-ctl.service\n")
            rep = s.handle({"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur",
                            "wav": self.wav}, os.getuid() + 1, os.getpid())
            self.assertTrue(rep["ok"], rep)
        # the stand-in is believed only as that unit's control group
        self.assertIsNone(gale_key.Service(gale_key.HostConf(self.conf)).controller_cgroup)

    def outsider(self):
        """A service whose every peer is outside the controller's unit."""
        s = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid: "0::/user.slice/x.scope\n")
        s.core_status = lambda **_options: dict(self.core)
        s.ensure_port()
        self.addCleanup(s.port.close)
        return s

    def test_a_root_peer_orders_nothing(self):
        """The root CLI steps are retired (Alex, 2026-11-29: the steps are on the kiosk's screen): a
        bench or first on-air prepare or key, or a step's prepare or act, from a root peer outside the
        controller's unit is refused like any other order."""
        s, root = self.outsider(), os.getuid()  # GALE_KEY_TEST_ROOT_UID: the test's uid stands for root
        self.interlock()
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        bench = {"cmd": "prepare", "kind": "bench", "channel": "TEST2B", "service": "amateur", "tone": 1000}
        for req in (bench, dict(bench, kind="first"), dict(bench, cmd="key", claim=CLAIM, token="0" * 32, confirm="y"),
                    {"cmd": "prepare", "kind": "step:dummy_load"}, {"cmd": "prepare", "kind": "step:ptt_line"},
                    {"cmd": "step", "step": "dummy_load", "token": "0" * 32, "phrase": "DUMMY LOAD"},
                    {"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav},
                    {"cmd": "grant", "mode": "machine", "service": "auto-svc", "token": "0" * 32}):
            for uid in (root, root + 1):
                rep = s.handle(req, uid, os.getpid())
                self.assertIn("orders come from the station controller only", rep["reason"], req)
        self.assertEqual(os.listdir(self.state).count(gale_key.ON_AIR_NAME), 0)

    def test_the_cgroup_stand_in_is_for_test_fakes_only(self):
        with unittest.mock.patch.object(gale_key, "FAKES", False):
            self.assertNotEqual(gale_key.peer_cgroup(os.getpid()), CONTROLLER_CGROUP)


class NoTransmitWorld(Fixture):
    """The service comes with the order: no transmit world anywhere in gale-key."""

    def test_no_world_resolver_and_no_tx_world(self):
        with open(TOOL) as f:
            src = f.read()
        for text in ("tx_world", "transmit_world", "gale_msg", "TX_WORLDS", "WORLDS", "station_world",
                     "transmit world changed", "tx-world"):
            self.assertNotIn(text, src, text)
        for n in ("worlds", "TX_WORLDS", "WORLDS"):
            self.assertFalse(hasattr(gale_key, n), n)

    def test_no_service_rule_constants(self):
        for n in ("AMATEUR_BANDS_HZ", "DATA_SEGMENTS_HZ", "AUTO_SEGMENTS_HZ", "AUDIO_HZ", "ID_DUE_S", "ID_WPM",
                  "ID_TONE_HZ", "ID_DBFS", "ID_GAP_S", "ID_KINDS", "CALLSIGN_RE", "DEFAULT_KEY_PER_HOUR",
                  "DEFAULT_MAX_KEY_S", "auto_control_ok", "in_amateur_band", "in_data_segment", "passband"):
            self.assertFalse(hasattr(gale_key, n), n)

    def test_status_names_no_world(self):
        with unittest.mock.patch.object(gale_key, "FAKES", True):
            s = gale_key.Service(gale_key.HostConf(self.conf))
            s.core_status = lambda **_options: dict(self.core)
            st = s.status()
        for k in ("world", "transmit_world"):
            self.assertNotIn(k, st)
        self.assertEqual(sorted(st["services"]), ["amateur", "auto-svc", "test-svc"])


class TableGates(InProcess):
    """Band, segment, automatic-control, mode, and ID come from the service's table through
    tools/services.py: the amateur fixture table and the fictional test-svc."""

    def setUp(self):
        super().setUp()
        self.enable_air()
        self.set_call(SVC_CALL, self.svc_identity)

    def test_an_unknown_service_is_refused(self):
        self.assertIn("no table for service `mars`", self.refused(service="mars", channel="TESTM3"))
        self.assertIn("no table for service `both`", self.refused(service="both"))
        self.assertIn("no table for service `nosuch`", self.refused(service="nosuch"))
        self.assertIn("no table for service `(not a service name)`", self.refused(service="Bad Name"))
        self.assertIn("no table for service", self.refused(service=["amateur"]))
        self.assertIn("names no service", self.refused(service=None))
        self.assertIn("names no service", self.refused(service=None, world="amateur"))  # no alias here

    def test_a_refused_table_is_no_table(self):
        os.chmod(os.path.join(self.services, "test-svc.json"), 0o664)
        self.s = self.service()
        self.assertEqual([n for n, _ in self.s.tables_refused], ["test-svc.json"])
        self.assertIn("no table for service `test-svc`", self.refused(service="test-svc", channel="TEST1"))
        self.plan()  # the other services still load

    def test_a_receive_only_service_never_keys(self):
        t = auto_svc_table()
        t["service"], t["transmit"] = "rx-only", False
        self.put_table(t)
        self.add_channel("TESTRX", SVC_FREQ, "rx-only")
        self.s = self.service()
        self.assertIn("only receives", self.refused(service="rx-only", channel="TESTRX", control="local"))

    def test_the_channel_belongs_to_the_service(self):
        self.assertIn("TEST1 is a test-svc channel, not amateur", self.refused(channel="TEST1"))
        self.assertIn("TEST1A is a amateur channel, not test-svc", self.refused(service="test-svc"))
        self.assertIn("not on channel TEST9Z", self.refused(channel="TEST9Z"))  # no row in the controller's table
        self.assertIn("TESTM3 is a mars channel, not amateur", self.refused(channel="TESTM3"))
        self.assertIn("TESTM1 is a no-service channel, not amateur", self.refused(channel="TESTM1"))

    def test_amateur_segments_and_bands(self):
        p = self.plan()  # TEST1A, automatic: inside a 97.221(b) segment
        self.assertEqual((p["service"], p["control"], p["call"]), ("amateur", "automatic", CALL))
        self.assertIn("automatic-control segments of service amateur", self.refused(channel="TEST2B"))
        self.assertEqual(self.plan(channel="TEST2B", control="local")["control"], "local")
        self.assertIn("data segments of service amateur", self.refused(channel="TESTPH", control="local"))
        self.assertIn("bands of service amateur", self.refused(channel="TESTX", control="local"))
        for why in (self.refused(channel="TEST2B"), self.refused(channel="TESTX", control="local")):
            self.assertNotIn(str(DATA_FREQ), why)
            self.assertNotIn("14400000", why)

    def test_the_shipped_amateur_table_keys_with_a_call_and_no_id(self):
        t = shipped_table("amateur")  # station_id null: Alex, 2026-11-29, no CW ID
        self.assertIsNone(t["keying"]["station_id"])
        self.put_table(t)
        self.s = self.service()
        p = self.plan(service="amateur", channel="TEST1A", control="local")
        self.assertEqual((p["service"], p["call"], p["station_id"]), ("amateur", CALL, None))
        self.assertIsNone(self.s.recheck(p))
        self.set_call(None)  # listen_only_without_call still holds without a call
        self.assertIn("no ID call for service ARS", self.refused(service="amateur", channel="TEST1A",
                                                                       control="local"))

    def test_test_svc_rules_come_from_its_table(self):
        p = self.plan(service="test-svc", channel="TEST1", control="local")
        self.assertEqual((p["service"], p["call"], p["station_id"]), ("test-svc", SVC_CALL, None))  # no station ID
        self.assertIsNone(self.s.recheck(p))
        self.set_call(None, self.svc_identity)  # listen only without a call: the call is rechecked while keyed
        self.assertIn("ID call is gone", self.s.recheck(p))
        self.set_call(SVC_CALL, self.svc_identity)
        self.assertIn("automatic-control segments of service test-svc",  # auto_segments_hz []: never automatic
                      self.refused(service="test-svc", channel="TEST1"))
        self.assertIn("bands of service test-svc", self.refused(service="test-svc", channel="TESTOUT",
                                                                 control="local"))
        self.set_call(None, self.svc_identity)  # listen_only_without_call
        self.assertIn("no ID call for service Test service", self.refused(service="test-svc", channel="TEST1",
                                                                       control="local"))
        self.set_call("N0CALL", self.svc_identity)  # not test-svc's pattern
        self.assertIn("no ID call for service Test service", self.refused(service="test-svc", channel="TEST1",
                                                                       control="local"))

    def test_a_service_without_an_id_or_a_call_keys_with_neither(self):
        t = auto_svc_table()
        t["service"] = "no-id"
        t["keying"].update(identity_file=None, listen_only_without_call=False)
        self.put_table(t)
        self.add_channel("TESTNI", SVC_FREQ, "no-id")
        self.s = self.service()
        p = self.plan(service="no-id", channel="TESTNI", control="local")
        self.assertEqual((p["call"], p["station_id"]), (None, None))
        t["service"], t["keying"]["station_id"] = "id-no-file", fixture_table("amateur")["keying"]["station_id"]
        self.put_table(t)
        self.add_channel("TESTIF", SVC_FREQ, "id-no-file")
        self.s = self.service()
        self.assertIn("no ID call", self.refused(service="id-no-file", channel="TESTIF", control="local"))

    def test_an_id_form_or_level_gale_key_cannot_make_is_refused(self):
        for change, why in (({"form": "voice"}, "station ID form"), ({"level_dbfs": -3}, "station ID level")):
            t = fixture_table("amateur")
            t["keying"]["station_id"].update(change)
            self.put_table(t)
            self.s = self.service()
            self.assertIn(why, self.refused())

    def test_only_dig_keys(self):
        """All digital traffic is USB, worked in DIG (Alex, 2026-11-26): the controller reports the
        radio in DIG on a USB channel, with the passband above the dial; the radio reported in USB,
        LSB, AM or anything else is refused. There is no dig-sideband."""
        p = self.plan(service="test-svc", channel="TEST1", control="local")
        self.assertEqual(p["channel"]["mode"], "DIG")
        for label in ("TEST2", "TEST3", "TESTAM"):
            self.assertIn(f"channel {label} is not worked in DIG", self.refused(service="test-svc", channel=label,
                                                                               control="local"))
        self.add_channel("TESTU", SVC_FREQ, "test-svc", mode="dig")  # rx_radio reads the mode in capitals
        self.assertEqual(self.plan(service="test-svc", channel="TESTU", control="local")["channel"]["mode"], "DIG")
        self.assertFalse(hasattr(gale_key.HostConf(self.conf), "dig_sideband"))

    def test_the_mode_is_the_tables(self):
        t = fixture_table("test-svc")
        t["radio"]["default_mode"] = "USB"
        self.put_table(t)
        self.s = self.service()
        self.assertIn("not service test-svc's mode", self.refused(service="test-svc", channel="TEST1",
                                                                   control="local"))

class PttPortCheck(unittest.TestCase):
    def test_defaults_are_the_fixed_names(self):
        self.assertEqual(gale_key.PTT_PORT, "/dev/scu17-ptt")

    def test_only_the_fixed_name(self):
        for p in ("/dev/ttyUSB57", "/dev/serial/by-id/usb-x-if01-port0", "/dev/scu17-cat", ""):
            with self.assertRaises(gale_key.Refused):
                gale_key.check_ptt_port(p)

    def test_cat_interface_refused_as_ptt(self):
        with tempfile.TemporaryDirectory(prefix="gks.") as d:
            sysfs = os.path.join(d, "sys")
            usb = os.path.join(sysfs, "devices", "usb1", "1-1")
            intf = os.path.join(usb, "1-1:1.0")
            ttyd = os.path.join(intf, "ttyUSB57")
            os.makedirs(ttyd)
            for path, v in ((os.path.join(usb, "idVendor"), "10c4"), (os.path.join(usb, "idProduct"), "ea70"),
                            (os.path.join(intf, "bInterfaceNumber"), "00")):
                with open(path, "w") as f:
                    f.write(v + "\n")
            os.makedirs(os.path.join(sysfs, "class", "tty"))
            os.symlink(ttyd, os.path.join(sysfs, "class", "tty", "ttyUSB57"))
            os.symlink(ttyd, os.path.join(ttyd, "device"))
            dev = os.path.join(d, "dev")
            os.makedirs(dev)
            os.symlink("/dev/ttyUSB57", os.path.join(dev, "scu17-ptt"))
            env = {"GALE_KEY_SYSFS": sysfs, "GALE_KEY_DEV": dev}
            with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(gale_key, "FAKES", True):
                with self.assertRaisesRegex(gale_key.Refused, "interface 00"):
                    gale_key.check_ptt_port(os.path.join(dev, "scu17-ptt"))
                with open(os.path.join(intf, "bInterfaceNumber"), "w") as f:
                    f.write("01\n")
                # interface 01 passes the sysfs check; the fake guard then refuses a real tty target
                with self.assertRaisesRegex(gale_key.Refused, "test-fakes"):
                    gale_key.check_ptt_port(os.path.join(dev, "scu17-ptt"))


class ByIdPttPort(unittest.TestCase):
    """A radio table row names its PTT port by /dev/serial/by-id/ path (ptt_port, issue #169); the SCU-17's fixed
    name stays the default when it names none."""

    def sysfs(self, d, vendor, product, ifnum, tty="ttyUSB57"):
        sysfs = os.path.join(d, "sys")
        usb = os.path.join(sysfs, "devices", "usb1", "1-1")
        intf = os.path.join(usb, "1-1:1.0")
        ttyd = os.path.join(intf, tty)
        os.makedirs(ttyd)
        for path, v in ((os.path.join(usb, "idVendor"), vendor), (os.path.join(usb, "idProduct"), product),
                        (os.path.join(intf, "bInterfaceNumber"), ifnum)):
            with open(path, "w") as f:
                f.write(v + "\n")
        os.makedirs(os.path.join(sysfs, "class", "tty"))
        os.symlink(ttyd, os.path.join(sysfs, "class", "tty", tty))
        os.symlink(ttyd, os.path.join(ttyd, "device"))
        byid = os.path.join(d, "by-id") + "/"
        os.makedirs(byid)
        link = byid + "usb-FTDI_TESTPTT-if00-port0"
        os.symlink(f"/dev/{tty}", link)
        return {"GALE_KEY_SYSFS": sysfs, "GALE_KEY_BYID": byid}, link

    def test_a_by_id_link_is_checked_not_refused_by_name(self):
        with tempfile.TemporaryDirectory(prefix="gkb.") as d:
            env, link = self.sysfs(d, "0403", "6001", "00")
            with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(gale_key, "FAKES", True):
                # every name and sysfs check holds; the fake guard then refuses the real tty target, as for the SCU-17
                with self.assertRaisesRegex(gale_key.Refused, "test-fakes"):
                    gale_key.check_ptt_port(link)
                for bad in (env["GALE_KEY_BYID"], env["GALE_KEY_BYID"] + "x/y", env["GALE_KEY_BYID"] + "missing"):
                    with self.assertRaisesRegex(gale_key.Refused, "by-id/ link"):
                        gale_key.check_ptt_port(bad)

    def test_the_scu17_cat_interface_is_refused_by_id(self):
        with tempfile.TemporaryDirectory(prefix="gkb.") as d:
            env, link = self.sysfs(d, "10c4", "ea70", "00")
            with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(gale_key, "FAKES", True):
                with self.assertRaisesRegex(gale_key.Refused, "interface 00 is its CAT port"):
                    gale_key.check_ptt_port(link)

    def test_not_a_usb_tty_refused(self):
        with tempfile.TemporaryDirectory(prefix="gkb.") as d:
            env, link = self.sysfs(d, "0403", "6001", "00")
            os.unlink(link)
            os.symlink("/dev/ttyS0", link)
            with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(gale_key, "FAKES", True):
                with self.assertRaisesRegex(gale_key.Refused, "USB serial tty"):
                    gale_key.check_ptt_port(link)

    def table(self, d, **cols):
        with open(os.path.join(EXAMPLE, "plans", "radios.json")) as f:
            t = json.load(f)
        t["radios"][0].update(cols)
        p = os.path.join(d, "radios.json")
        with open(p, "w") as f:
            json.dump(t, f)
        os.chmod(p, 0o644)
        return p

    def test_the_row_names_the_port_and_the_scu17_is_the_default(self):
        port = "/dev/serial/by-id/usb-FTDI_TESTPTT-if00-port0"
        with tempfile.TemporaryDirectory(prefix="gkb.") as d:
            self.assertEqual(gale_key.row_ptt_port(self.table(d, ptt_port=port), os.getuid()), port)
            self.assertIsNone(gale_key.row_ptt_port(self.table(d), os.getuid()))
            self.assertIsNone(gale_key.row_ptt_port(os.path.join(d, "none.json"), os.getuid()))
            p = self.table(d, ptt_port=port)
            self.assertIsNone(gale_key.row_ptt_port(p, os.getuid() + 1), "a table not owned is not read")
            conf = os.path.join(d, "gale-key.conf")
            with open(conf, "w") as f:
                f.write(f"radio-table = {p}\n")
            with unittest.mock.patch.object(gale_key, "FAKES", True), \
                    unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_ROOT_UID": str(os.getuid())}):
                self.assertEqual(gale_key.HostConf(conf).ptt_port, port)
                self.table(d)
                self.assertEqual(gale_key.HostConf(conf).ptt_port, gale_key.PTT_PORT)


class PortHold(InProcess):
    def test_first_open_raises_both_then_clears_and_holds_b0_hupcl(self):
        log = self.ptt_log()
        self.assertEqual([(r["ev"], r["rts"], r["dtr"]) for r in log[:2]], [("open", 1, 1), ("clear", 0, 0)])
        self.assertEqual(self.s.port.lines(), {"rts": False, "dtr": False})
        self.assertEqual(self.s.port.termios_state(), {"hupcl": True, "baud": 0})

    def test_a_reopen_after_b0_does_not_raise(self):
        """A restart: the tty's saved termios is B0, so the kernel's open does not raise the lines."""
        self.s.port.close()
        s2 = self.service()
        opens = [(r["rts"], r["dtr"]) for r in self.ptt_log() if r["ev"] == "open"]
        self.assertEqual(opens, [(1, 1), (0, 0)])
        s2.port.close()

    def test_a_line_found_high_is_cleared(self):
        self.s.port._fake_write("stray", True, False)
        self.s.ensure_port()
        self.assertEqual(self.s.port.lines(), {"rts": False, "dtr": False})
        self.assertIn("ptt-line-found-high", self.events())

    def test_line_ptt_never_asserts_the_other_line(self):
        for line in ("rts", "dtr"):
            p = gale_key.LinePtt(self.s.port, line)
            self.assertIsNone(p.ready())
            p.ptt_on()
            self.assertEqual(self.s.port.lines(), {"rts": line == "rts", "dtr": line == "dtr"})
            p.ptt_off()
            self.assertEqual(self.s.port.lines(), {"rts": False, "dtr": False})

    def test_other_line_following_is_an_error(self):
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_HOOK": "other-line-follows"}):
            p = gale_key.LinePtt(self.s.port, "rts")
            with self.assertRaisesRegex(OSError, "other line"):
                p.ptt_on()
            p.ptt_off()
        self.assertEqual(self.s.port.lines(), {"rts": False, "dtr": False})


class Gates(InProcess):
    def setUp(self):
        super().setUp()
        self.enable_air()

    def test_a_good_automatic_amateur_key(self):
        p = self.plan()
        self.assertEqual((p["kind"], p["method"], p["service"], p["control"], p["call"], p["claim"]),
                         ("air", "rts", "amateur", "automatic", CALL, CLAIM))

    def test_no_call_never_keys(self):
        for text in (None, "", "# none"):
            self.set_call(text)
            self.assertIn("no ID call for service ARS", self.refused())
            self.interlock()
            self.assertIn("no ID call", self.refused(kind="bench", tone=1000))

    def test_emcon_and_a_silent_core(self):
        self.core["emcon"] = True
        self.assertIn("EMCON", self.refused())
        self.interlock()
        self.assertIn("EMCON", self.refused(kind="bench", tone=1000))
        self.core = None
        self.assertIn("core does not answer", self.refused())

    def test_the_claim_comes_with_the_key(self):
        self.assertIn("names no claim", self.refused(claim=None))
        p = self.s.plan({"kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav}, time.time(),
                        os.getuid() + 1, for_key=False)
        self.assertIsNone(p["claim"])  # a prepare: the radio has not been claimed yet
        for bad in ("", "has space", "x" * 65, 7):
            self.assertIn("claim", self.refused(claim=bad))

    def test_id_due_is_the_orders(self):
        self.assertIs(self.plan()["id_due"], False)
        self.assertIs(self.plan(id_due=True)["id_due"], True)
        self.assertIn("id_due", self.refused(id_due="yes"))

    def test_an_amateur_row_of_the_controller_is_amateur(self):
        """An amateur row of the controller's channel table is an amateur channel: it gets the
        amateur table's gates."""
        self.add_channel("TESTA9", PHONE_FREQ, "amateur")
        self.add_channel("TESTA8", AUTO_FREQ, "amateur")
        self.assertIn("data segments", self.refused(channel="TESTA9"))
        self.assertIn("data segments", self.refused(channel="TESTA9", control="local"))
        self.plan(channel="TESTA8")  # inside a 97.221(b) segment: the gates pass

    def test_on_air_needs_bench_confirmation_of_the_method_in_use(self):
        self.keying(ptt_line="DTR")
        self.assertIn("(dtr) has not been confirmed", self.refused(gale_key.Interlock))
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="dtr")
        self.assertEqual(self.plan()["method"], "dtr")
        self.keying(cat_ptt=True)
        self.assertIn("retired", self.refused())

    def test_on_air_needs_the_first_on_air_marker(self):
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        self.assertIn("first on-air key is not recorded", self.refused(gale_key.Interlock))
        self.marker(gale_key.ON_AIR_NAME, ptt="rts", host="otherhost")
        self.assertIn("first on-air key is not recorded", self.refused(gale_key.Interlock))

    def test_first_on_air_needs_its_typed_answer(self):
        """The first on-air step's key, from the controller, carries the typed answer ON AIR."""
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        self.assertIn("typed answer", self.refused(kind="first", channel="TEST2B", tone=1000))
        self.assertIn("typed answer", self.refused(kind="first", confirm="on air", channel="TEST2B", tone=1000))
        p = self.plan(kind="first", confirm="ON AIR", channel="TEST2B", tone=1000)
        self.assertEqual((p["control"], p["call"], p["final"]), ("local", CALL, True))
        self.enable_air()
        self.assertIn("already recorded", self.refused(kind="first", confirm="ON AIR", tone=1000))

    def test_bench_needs_the_interlock_the_service_and_ids(self):
        for n in (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME):
            os.unlink(os.path.join(self.state, n))
        self.assertIn("dummy load is not confirmed", self.refused(gale_key.Interlock, kind="bench", tone=1000))
        self.interlock(antenna="0" * 64)  # confirmed on another antenna setup
        self.assertEqual(radio_mode.ANTENNA_CHANGED, self.refused(gale_key.Interlock, kind="bench", tone=1000))
        self.interlock(age_s=3700)  # an hour and more: it holds
        self.assertIn("names no service", self.refused(kind="bench", tone=1000, service=None, confirm="y"))
        self.assertIn("mars channel, not amateur", self.refused(kind="bench", tone=1000, channel="TESTM3", confirm="y"))
        self.assertIn("typed answer", self.refused(kind="bench", tone=1000, channel="TEST2B"))
        p = self.plan(kind="bench", tone=1000, channel="TEST2B", confirm="y")
        self.assertEqual((p["kind"], p["call"], p["control"]), ("bench", CALL, "local"))  # the ID applies

    def test_tone_only_on_the_bench_and_first(self):
        self.assertIn("give wav", self.refused(wav=None, tone=1000))


class BenchItem(InProcess):
    """The bench step keys its plain tone only: an order carrying any item_* field is refused, on the prepare and
    on the key, on every kind (Alex, 2026-12-04: sweeps and stairs are the engineering kiosk's). make_sweep and
    make_stairs stay, for the engineering kiosk (tools/eng_direct.py)."""

    SWEEP = {"item_shape": "sweep", "item_f0_hz": 300, "item_f1_hz": 3000, "item_s": 2, "item_level_dbfs": -10}
    STAIRS = {"item_shape": "stairs", "item_tone_hz": 1000, "item_from_dbfs": -30, "item_to_dbfs": -6,
              "item_step_db": 2, "item_stair_s": 0.5}

    def setUp(self):
        super().setUp()
        self.interlock()
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"})
        p.start()
        self.addCleanup(p.stop)

    def bench(self, **kw):
        return dict({"kind": "bench", "channel": "TEST2B", "confirm": "y", "wav": None}, **kw)

    def test_an_item_field_is_refused_never_ignored(self):
        for item in (self.SWEEP, self.STAIRS, {"item_shape": "tone"}, {"item_s": 2}):
            with self.subTest(item=item):
                self.assertIn("item_* fields", self.refused(**self.bench(tone=1000, **item)))
                prep = self.h(dict(self.bench(tone=1000, **item), cmd="prepare", service="amateur"))
                self.assertFalse(prep["ok"], prep)
                self.assertIn("item_* fields", prep["reason"])
                self.assertNotIn("token", prep)
        self.enable_air()
        self.assertIn("item_* fields", self.refused(**self.SWEEP))

    def test_the_bench_tone_is_unchanged(self):
        p = self.plan(**self.bench(tone=1000))
        self.assertEqual(p["src"], {"tone": 1000.0, "tone_s": 5.0})
        self.assertEqual(self.s.item(p), (None, "tone:1000:5"))
        prep = self.h(dict(self.bench(tone=1000), cmd="prepare", service="amateur"))
        self.assertTrue(prep["ok"], prep)
        self.assertEqual((prep["confirm"]["tone_hz"], prep["confirm"]["tone_s"]), (1000.0, 5.0))
        self.assertFalse([k for k in prep["confirm"] if k.startswith("item_")])
        self.assertIn("a 1000 Hz tone for 5 s", prep["confirm"]["question"])

    def test_make_sweep_is_soxs_law_at_the_asked_level(self):
        import numpy as np
        x = gale_key.make_sweep(300, 3000, 2, -10).astype(float) / 32767.0
        self.assertAlmostEqual(len(x) / 48000, 2.4, places=3)  # 0.2 s of silence each side
        self.assertAlmostEqual(gale_key.peak_dbfs(gale_key.make_sweep(300, 3000, 2, -10)), -10.0, delta=0.05)
        y = x[int(0.2 * 48000):int(2.2 * 48000)]
        zc = np.flatnonzero((y[:-1] < 0) & (y[1:] >= 0))  # rising zero crossings: one a cycle
        tc = zc[1:] / 48000.0
        f = 1.0 / np.diff(zc / 48000.0)
        want = 300 * np.exp(np.log(10.0) / 2 * tc)
        self.assertLess(np.median(np.abs(f / want - 1)), 0.01)

    def test_make_stairs_steps_up_to_the_top_level(self):
        import numpy as np
        x16 = gale_key.make_stairs(1000, -30, -6, 2, 0.5)
        x = x16.astype(float) / 32767.0
        self.assertAlmostEqual(len(x) / 48000, 13 * 0.5 + 0.4, places=3)
        self.assertAlmostEqual(gale_key.peak_dbfs(x16), -6.0, delta=0.05)
        self.assertEqual(gale_key.stairs_levels(-30, -6, 2), [float(v) for v in range(-30, -5, 2)])
        for i, lv in enumerate(range(-30, -5, 2)):
            a = int((0.2 + i * 0.5 + 0.1) * 48000)
            seg = x[a:a + int(0.3 * 48000)]
            self.assertAlmostEqual(20 * np.log10(np.sqrt(2) * np.sqrt(np.mean(seg ** 2))), lv, delta=0.1)


class StartOrder(InProcess):
    """Issue #16: the start-up reconciliation is done before either socket exists, so a socket
    there means the service is reconciled and serving (callers, and the tests, read it so)."""

    def test_reconcile_before_the_sockets(self):
        order = []
        real_listen = self.s.listen

        def listen(path):
            order.append(("listen", os.path.basename(path)))
            return real_listen(path)

        def reconcile():
            order.append(("reconcile", None))
            self.assertFalse(os.path.exists(self.sock))
            self.assertFalse(os.path.exists(self.usock))
            self.s.stop = True  # one pass: serve() returns at once

        self.s.listen = listen
        self.s.reconcile_outbox = reconcile
        old = {sg: signal.getsignal(sg) for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            self.assertEqual(self.s.serve(), gale_key.EXIT_OK)
        finally:
            for sg, h in old.items():
                signal.signal(sg, h)
        self.assertEqual([o[0] for o in order], ["reconcile", "listen", "listen"], order)


class StatusInterlock(InProcess):
    """gale-key's status shows the three interlocks without a prepare (asked by gale-term), from the
    same checks plan() makes: {"ok", "why"} each, why "" when ok."""

    def il(self):
        st = self.s.status()
        self.assertEqual(set(st["interlock"]), {"dummy_load", "ptt_line", "on_air"})
        for v in st["interlock"].values():
            self.assertEqual(set(v), {"ok", "why"})
            self.assertEqual(v["why"] == "", v["ok"], v)
        text = json.dumps(st["interlock"])
        for secret in (str(AUTO_FREQ), str(DATA_FREQ), str(FREQ), CALL, HOST):
            self.assertNotIn(secret, text)
        return st["interlock"]

    def same_as_plan(self, il, **req):
        """The status's why is the very refusal plan() gives."""
        with self.assertRaises(gale_key.Interlock) as cm:
            self.plan(**req)
        self.assertEqual(str(cm.exception), il)

    def test_all_missing(self):
        il = self.il()
        self.assertFalse(il["dummy_load"]["ok"])
        self.assertIn("dummy load is not confirmed", il["dummy_load"]["why"])
        self.assertIn("(the dummy-load step, on the STEPS screen)", il["dummy_load"]["why"])
        self.same_as_plan(il["dummy_load"]["why"], kind="bench", tone=1000)
        self.assertIn("has not been confirmed", il["ptt_line"]["why"])
        self.same_as_plan(il["ptt_line"]["why"])
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="rts")
        il = self.il()
        self.assertIn("on-air keying is not enabled", il["on_air"]["why"])
        self.assertIn("(the first on-air step, on the STEPS screen)", il["on_air"]["why"])
        self.same_as_plan(il["on_air"]["why"])

    def test_all_good(self):
        self.interlock()
        self.enable_air()
        il = self.il()
        self.assertEqual(il, {"dummy_load": {"ok": True, "why": ""}, "ptt_line": {"ok": True, "why": ""},
                              "on_air": {"ok": True, "why": ""}})

    def test_dummy_load_holds_past_an_hour_and_past_the_day(self):
        """Alex, 2026-11-30: it stays in force until cleared or the antenna setup changes. No age
        limit, no day limit, and no clock comparison at all."""
        for age in (3600 + 60, 26 * 3600, 30 * 86400, -3600):
            self.interlock(age_s=age)
            il = self.il()
            self.assertEqual(il["dummy_load"], {"ok": True, "why": ""}, age)
        self.assertFalse(hasattr(gale_key, "INTERLOCK_MAX_AGE_S"))
        self.assertFalse(hasattr(gale_key, "INTERLOCK_SKEW_S"))

    def test_a_malformed_date_or_written_line_still_refuses(self):
        for kw, words in (({"date": "yesterday"}, "no 'date = YYYY-MM-DD' line"),):
            self.interlock(**kw)
            il = self.il()
            self.assertFalse(il["dummy_load"]["ok"])
            self.assertIn(words, il["dummy_load"]["why"])
        path = os.path.join(self.state, gale_key.INTERLOCK_NAME)
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write("".join(ln + "\n" for ln in text.splitlines() if not ln.startswith("written")))
        il = self.il()
        self.assertIn("no 'written = ", il["dummy_load"]["why"])
        self.same_as_plan(il["dummy_load"]["why"], kind="bench", tone=1000)

    def test_void_after_the_radio_row_changes(self):
        """A change to the keyed radio's row, its antenna row or its patch rows voids it, in
        status as in plan(); confirming it again on the new setup holds."""
        changes = (
            lambda t: t["radios"][0].update(hfPortDescr="the FT-897D, now through a linear"),
            lambda t: t["radios"][0].update(radioActiveAntenna=2),
            lambda t: t["antennaTable"][0].update(antennaModel="a dipole, no tuner"),
            lambda t: t["patchConnectionsTable"].append({"patchPortA": "ft897d:ant", "patchPortB": "switch:3",
                                                         "patchConnectionStatus": "seized"}),
        )
        for change in changes:
            shutil.copyfile(os.path.join(EXAMPLE, "plans", "radios.json"), self.radios)  # each change on its own
            self.interlock()
            self.assertTrue(self.il()["dummy_load"]["ok"])
            self.edit_radios(change)
            il = self.il()
            self.assertEqual(il["dummy_load"], {"ok": False, "why": radio_mode.ANTENNA_CHANGED})
            self.same_as_plan(radio_mode.ANTENNA_CHANGED, kind="bench", tone=1000)
        self.interlock()
        self.assertTrue(self.il()["dummy_load"]["ok"])

    def test_not_void_for_what_is_not_the_antenna_setup(self):
        """The receiver's row, the keyed radio's modes, range and recordings folder are not where
        its power goes: changing them leaves the confirmation in force."""
        self.interlock()
        self.edit_radios(lambda t: (t["radios"][0].update(recordings_dir="rx897b", freq_range_hz=[1800000, 29000000]),
                                    t["radios"][1].update(hfPortDescr="another receiver"),
                                    t["antennaTable"][1].update(antennaModel="a loop")))
        self.assertTrue(self.il()["dummy_load"]["ok"])

    def test_void_after_a_channel_first_transmits_on_another_tuner_port(self):
        self.channel_table([{"label": "A1", "dial_hz": 1, "mode": "USB"}])
        self.interlock()
        self.channel_table([{"label": "A1", "dial_hz": 1, "mode": "USB"}, {"label": "A2", "dial_hz": 2, "mode": "USB",
                                                                            "ant_tx": 1}])
        self.assertTrue(self.il()["dummy_load"]["ok"], "a channel on a port in use changes nothing")
        self.channel_table([{"label": "A1", "dial_hz": 1, "mode": "USB"}, {"label": "A2", "dial_hz": 2, "mode": "USB",
                                                                            "ant_tx": 2}])
        self.assertEqual(self.il()["dummy_load"]["why"], radio_mode.ANTENNA_CHANGED)

    def test_void_when_it_records_no_antenna_setup_or_the_setup_is_not_known(self):
        self.interlock(antenna=None)  # written before the setup was recorded
        self.assertEqual(self.il()["dummy_load"]["why"], radio_mode.ANTENNA_NONE)
        self.interlock()
        os.chmod(self.radios, 0o666)
        why = self.il()["dummy_load"]["why"]
        self.assertIn("the antenna setup is not known", why)
        self.same_as_plan(why, kind="bench", tone=1000)
        os.chmod(self.radios, 0o644)
        os.unlink(self.radios)
        self.assertIn("there is no such file", self.il()["dummy_load"]["why"])

    def test_wrong_name(self):
        """Each marker renamed from another is not believed (S1), in status as in plan()."""
        st = self.state
        self.enable_air()
        self.interlock()
        os.rename(os.path.join(st, gale_key.ON_AIR_NAME), os.path.join(st, "x"))
        os.rename(os.path.join(st, gale_key.PTT_CONFIRMED_NAME), os.path.join(st, gale_key.ON_AIR_NAME))
        os.rename(os.path.join(st, "x"), os.path.join(st, gale_key.PTT_CONFIRMED_NAME))
        il = self.il()
        self.assertFalse(il["ptt_line"]["ok"])
        self.assertFalse(il["on_air"]["ok"])
        self.assertTrue(il["dummy_load"]["ok"])
        os.rename(os.path.join(st, gale_key.INTERLOCK_NAME), os.path.join(st, "y"))
        with open(os.path.join(st, gale_key.INTERLOCK_NAME), "w") as f:
            f.write(f"marker = {gale_key.ON_AIR_NAME}\nradio = FT-897D\nhost = {HOST}\n"
                    f"date = {utc_now().date().isoformat()}\nwritten = {utc_now().strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
                    f"antenna = {self.antenna()}\n")
        os.chmod(os.path.join(st, gale_key.INTERLOCK_NAME), 0o644)
        il = self.il()
        self.assertIn("names marker", il["dummy_load"]["why"])
        self.same_as_plan(il["dummy_load"]["why"], kind="bench", tone=1000)

    def test_ptt_line_names_the_method_in_use(self):
        self.enable_air(ptt="rts")
        self.assertTrue(self.il()["ptt_line"]["ok"])
        self.keying(ptt_line="DTR")
        il = self.il()
        self.assertFalse(il["ptt_line"]["ok"])
        self.assertIn("(dtr)", il["ptt_line"]["why"])

    def test_another_hosts_interlock_names_no_host(self):
        self.interlock()
        path = os.path.join(self.state, gale_key.INTERLOCK_NAME)
        text = open(path).read().replace(f"host = {HOST}", "host = otherbox")
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o644)
        il = self.il()
        self.assertFalse(il["dummy_load"]["ok"])
        self.assertIn("another host", il["dummy_load"]["why"])
        self.assertNotIn("otherbox", il["dummy_load"]["why"])

    def test_shown_when_the_keying_file_is_bad(self):
        self.interlock()
        os.unlink(self.keying_path)
        st = self.s.status()
        self.assertTrue(st["interlock"]["dummy_load"]["ok"])
        self.assertFalse(st["interlock"]["ptt_line"]["ok"])
        self.assertIn("keying file", st["interlock"]["ptt_line"]["why"])


class Forging(InProcess):
    """Blocker 1: a station-user process cannot pass the gates by writing files."""

    def setUp(self):
        super().setUp()
        self.forged_dir = os.path.join(self.local, "tx")  # the old, station-user-writable marker place
        os.makedirs(self.forged_dir)

    def test_markers_in_the_station_users_tree_count_for_nothing(self):
        for n in (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME, gale_key.INTERLOCK_NAME):
            with open(os.path.join(self.forged_dir, n), "w") as f:
                f.write(f"host = {HOST}\nptt = rts\nradio = FT-897D\n")
        self.assertIn("has not been confirmed", self.refused(gale_key.Interlock))
        self.assertIn("dummy load is not confirmed", self.refused(gale_key.Interlock, kind="bench", tone=1000))

    def test_a_marker_not_roots_is_not_believed(self):
        self.enable_air()
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_MARKER_UID": str(os.getuid() + 1)}):
            self.assertIn("has not been confirmed", self.refused(gale_key.Interlock))
            self.interlock()
            self.assertIn("not root's", self.refused(gale_key.Interlock, kind="bench", tone=1000))

    def test_a_writable_or_linked_marker_is_not_believed(self):
        self.enable_air()
        os.chmod(os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME), 0o666)
        self.assertIn("has not been confirmed", self.refused(gale_key.Interlock))
        os.unlink(os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME))
        real = os.path.join(self.d, "elsewhere")
        gale_key.write_marker(real, {"host": HOST, "ptt": "rts"})
        os.symlink(real, os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME))
        self.assertIn("has not been confirmed", self.refused(gale_key.Interlock))

    def test_markers_cannot_be_renamed_into_each_other(self):
        """S1: each marker names itself, so root's DUMMY_LOAD_CONFIRMED renamed to ON_AIR_ENABLED,
        or ON_AIR_ENABLED (which carries ptt) renamed to PTT_CONFIRMED, is not believed."""
        st = self.state
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="rts")
        self.interlock()
        os.rename(os.path.join(st, gale_key.INTERLOCK_NAME), os.path.join(st, gale_key.ON_AIR_NAME))
        self.assertIn("on-air keying is not enabled", self.refused(gale_key.Interlock))
        os.unlink(os.path.join(st, gale_key.ON_AIR_NAME))
        os.unlink(os.path.join(st, gale_key.PTT_CONFIRMED_NAME))
        self.marker(gale_key.ON_AIR_NAME, ptt="rts")
        os.rename(os.path.join(st, gale_key.ON_AIR_NAME), os.path.join(st, gale_key.PTT_CONFIRMED_NAME))
        self.marker(gale_key.ON_AIR_NAME, ptt="rts")
        self.assertIn("has not been confirmed", self.refused(gale_key.Interlock))
        with open(os.path.join(st, gale_key.INTERLOCK_NAME), "w") as f:  # an interlock text naming another marker
            f.write(f"marker = {gale_key.PTT_CONFIRMED_NAME}\nradio = FT-897D\nhost = {HOST}\n"
                    f"date = {utc_now().date().isoformat()}\nwritten = {utc_now().strftime('%Y-%m-%dT%H:%M:%SZ')}\n")
        os.chmod(os.path.join(st, gale_key.INTERLOCK_NAME), 0o644)
        self.assertIn("names marker", self.refused(gale_key.Interlock, kind="bench", tone=1000))

    def test_the_service_never_writes_a_marker(self):
        for cmd in ("confirm-dummy-load", "confirm-ptt-line"):
            rep = self.s.handle({"cmd": cmd, "confirm": "IT KEYED"}, os.getuid())
            self.assertEqual(rep["reason"], "unknown cmd")
        import inspect
        self.assertNotIn("write_marker", inspect.getsource(gale_key.Service))

    def test_a_planted_temp_file_is_never_written_through(self):
        """The state dir is group-writable for the service (gale-ptt): a temp name planted there,
        a link or a file of the service's, is replaced, never followed or reused, so the root
        steps' markers stay root's own and nothing outside is overwritten."""
        target = os.path.join(self.d, "outside")
        with open(target, "w") as f:
            f.write("untouched\n")
        path = os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME)
        os.symlink(target, path + ".tmp")
        gale_key.write_marker(path, {"host": HOST, "ptt": "rts"})
        self.assertEqual(open(target).read(), "untouched\n")
        self.assertTrue(stat.S_ISREG(os.lstat(path).st_mode))
        self.assertFalse(os.path.lexists(path + ".tmp"))
        il = os.path.join(self.state, gale_key.INTERLOCK_NAME)
        os.symlink(target, il + ".tmp")
        gale_key.write_whole(il, gale_key.interlock_text())
        self.assertEqual(open(target).read(), "untouched\n")
        self.assertEqual(stat.S_IMODE(os.lstat(il).st_mode), 0o644)
        self.assertIsNone(gale_key.marker_trust(il))

    def test_the_key_log_stays_writable_by_the_service_whoever_makes_it(self):
        """A root step may write the first line of the key log; the file it makes is 0660, so the
        service (group gale-ptt, the state dir's setgid group) can still append to it."""
        path = os.path.join(self.state, "fresh.jsonl")
        old = os.umask(0o022)
        try:
            gale_key.KeyLog(path, who="gale-key-root").write("interlock-written")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o660)
        os.symlink(os.path.join(self.d, "elsewhere.jsonl"), os.path.join(self.state, "linked.jsonl"))
        gale_key.KeyLog(os.path.join(self.state, "linked.jsonl")).write("x")
        self.assertFalse(os.path.exists(os.path.join(self.d, "elsewhere.jsonl")))


class IdDue(InProcess):
    SID = fixture_table("amateur")["keying"]["station_id"]


    def logged(self, *records):
        with open(os.path.join(self.state, gale_key.LOG_NAME), "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_last_id_is_monotonic_and_restored_from_counted_keys_only(self):
        """A bench key's ID is not an on-air ID: the key log restores last_id from the kinds the
        table's station_id counts, per service; and last_id is a monotonic time, so a wall-clock
        step cannot move the ID."""
        t = (utc_now() - datetime.timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.logged({"utc": t, "event": "key-down", "kind": "bench", "id_sent": True, "exit": 0, "service": "amateur"})
        self.assertEqual(self.service().last_id, {})
        self.logged({"utc": t, "event": "key-down", "kind": "air", "id_sent": True, "exit": 0, "service": "nosuch"},
                    {"utc": t, "event": "key-down", "kind": "air", "id_sent": True, "exit": 0, "service": "test-svc"})
        self.assertEqual(self.service().last_id, {})  # no table, and no station_id
        self.logged({"utc": t, "event": "key-down", "kind": "air", "id_sent": True, "exit": 0, "service": "amateur"})
        s = self.service()
        self.assertAlmostEqual(time.monotonic() - s.last_id["amateur"], 100, delta=5)


class StepTimesUnit(unittest.TestCase):
    def test_marks_are_deltas_and_a_repeat_adds_up(self):
        st = gale_key.StepTimes(t0=time.monotonic() - 0.05)
        st.mark("a")
        self.assertGreaterEqual(st.ms["a"], 50.0)
        time.sleep(0.02)
        st.mark("b")
        first_b = st.ms["b"]
        self.assertGreaterEqual(first_b, 20.0)
        time.sleep(0.01)
        st.mark("b")
        self.assertGreaterEqual(st.ms["b"], first_b + 10.0)
        f = st.fields()
        self.assertEqual(set(f), {"t_ms", "t_total_ms"})
        self.assertAlmostEqual(f["t_total_ms"], st.ms["a"] + st.ms["b"], delta=0.2)
        self.assertEqual(set(st.fields("t_post_ms")), {"t_post_ms", "t_post_total_ms"})
        self.assertEqual(gale_key.StepTimes().fields(), {})  # nothing marked: nothing written


class Recheck(InProcess):
    def test_changes_after_the_gates_stop_the_key(self):
        self.enable_air()
        p = self.plan()
        self.assertIsNone(self.s.recheck(p))
        self.core["emcon"] = True
        self.assertIn("EMCON", self.s.recheck(p))
        self.core["emcon"] = False
        self.keying(ptt_line="DTR")
        self.assertIn("PTT method changed", self.s.recheck(p))
        self.keying(ptt_line="RTS")
        self.set_call(None)
        self.assertIn("ID call is gone", self.s.recheck(p))
        self.set_call("W1AW")
        self.assertIn("ID call changed", self.s.recheck(p))
        self.set_call(CALL)
        self.core = None
        self.assertIn("core does not answer", self.s.recheck(p))

    def test_the_recheck_marks_its_parts(self):
        self.enable_air()
        p = self.plan()
        st = gale_key.StepTimes()
        self.assertIsNone(self.s.recheck(p, st))
        self.assertEqual(list(st.ms), ["recheck_keying", "recheck_core", "recheck_call"])
        self.keying(ptt_line="DTR")
        st = gale_key.StepTimes()
        self.assertIn("PTT method changed", self.s.recheck(p, st))
        self.assertEqual(list(st.ms), ["recheck_keying"])


class Confirmation(InProcess):
    """The operator's y, enforced in gale-key: a key needs a one-shot token from prepare, bound to
    the item and to what goes on air, spent on use, not too soon and not too late."""

    def setUp(self):
        super().setUp()
        self.enable_air()

    def req(self, **kw):
        r = {"cmd": "key", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav, "claim": CLAIM}
        r.update(kw)
        return hashed(r)

    def prepare(self, **kw):
        rep = self.s.prepare(dict(self.req(**kw), cmd="prepare"), os.getuid() + 1)
        self.assertTrue(rep["ok"], rep)
        return rep

    def key(self, **kw):
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"}):
            return self.s.key(self.req(**kw), os.getuid() + 1)

    def test_no_token_refused(self):
        rep = self.key()
        self.assertEqual(rep["exit"], 2)
        self.assertIn("no operator confirmation", rep["reason"])
        self.assertIn("no operator confirmation", self.key(token="0" * 32)["reason"])

    def test_prepare_says_what_it_confirms_and_nothing_secret(self):
        rep = self.prepare()
        self.assertEqual(rep["confirm"], {"kind": "air", "service": "amateur", "channel": "TEST1A",
                                          "control": "automatic", "id": True, "ptt": "rts"})
        self.assertEqual(len(rep["token"]), 32)
        self.assertNotIn(CALL, json.dumps(rep))
        self.assertNotIn(str(AUTO_FREQ), json.dumps(rep))
        self.set_call(SVC_CALL, self.svc_identity)
        self.assertIs(self.prepare(service="test-svc", channel="TEST1", control="local")["confirm"]["id"], False)

    def test_prepare_refused_when_a_gate_refuses(self):
        self.core["emcon"] = True
        rep = self.s.prepare(dict(self.req(), cmd="prepare"), os.getuid() + 1)
        self.assertFalse(rep["ok"])
        self.assertNotIn("token", rep)
        self.assertEqual(self.s.tokens, {})

    def test_token_bound_to_the_item(self):
        other = os.path.join(self.d, "other.wav")
        write_wav(other, 0.5, hz=1500.0)
        for keyed in ({"wav": other}, {"final": True}, {"control": "local"}):
            tok = self.prepare()["token"]
            rep = self.key(token=tok, **keyed)
            self.assertEqual(rep["exit"], 2, (keyed, rep))
            self.assertIn("another item", rep["reason"])

    def test_token_bound_to_the_service_and_channel(self):
        self.add_channel("TEST1B", AUTO_FREQ, "amateur")
        self.add_channel("TEST1C", AUTO_FREQ, "auto-svc")
        self.set_call(SVC_CALL, self.auto_identity)
        tok = self.prepare()["token"]
        self.assertIn("another item", self.key(token=tok, channel="TEST1B")["reason"])
        t = auto_svc_table()
        t["radio"]["bands_hz"] = t["radio"]["auto_segments_hz"] = [[14000000, 14350000]]
        self.put_table(t)
        self.s = self.service()
        tok = self.prepare()["token"]
        rep = self.key(token=tok, service="auto-svc", channel="TEST1C")
        self.assertIn("another item", rep["reason"])

    def test_token_bound_to_frequency_mode_and_method(self):
        tok = self.prepare()["token"]
        self.add_channel("TEST1A", AUTO_FREQ + 1000, "amateur")  # the controller reports another dial
        self.assertIn("frequency", self.key(token=tok)["reason"])
        self.add_channel("TEST1A", AUTO_FREQ, "amateur")
        tok = self.prepare()["token"]
        self.keying(ptt_line="DTR")
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="dtr")
        self.assertIn("PTT method", self.key(token=tok)["reason"])

    def test_the_claim_is_not_bound(self):
        """The key's claim is checked against the controller's report, not against the token."""
        tok = self.prepare(claim=None)["token"]
        self.rx_claim = "C-other"
        self.assertIn("ALSA card", self.key(token=tok, claim="C-other")["reason"])

    def test_wav_changed_after_the_prompt_refused(self):
        tok = self.prepare()["token"]
        write_wav(self.wav, 0.5, hz=1500.0)  # the same path, other audio
        self.assertIn("another item", self.key(token=tok)["reason"])

    def test_the_item_is_read_once_per_key(self):
        tok = self.prepare()["token"]
        calls = []
        real = self.s.item
        self.s.item = lambda p: (calls.append(1), real(p))[1]
        self.key(token=tok)
        self.assertEqual(len(calls), 1)

    def test_token_is_spent_once(self):
        tok = self.prepare()["token"]
        first = self.key(token=tok)
        self.assertIn("ALSA card", first["reason"])  # past the token: refused later, at the card
        self.assertIn("no operator confirmation", self.key(token=tok)["reason"])

    def test_refused_token_is_spent_too(self):
        tok = self.prepare()["token"]
        self.key(token=tok, final=True)
        self.assertIn("no operator confirmation", self.key(token=tok)["reason"])

    def test_too_soon_and_too_late(self):
        tok = self.prepare()["token"]
        rep = self.s.key(self.req(token=tok), os.getuid() + 1)  # the real minimum, 0.5 s: answered at once
        self.assertIn("too soon", rep["reason"])
        tok = self.prepare()["token"]
        b, t = self.s.tokens[tok]
        self.s.tokens[tok] = (b, t - gale_key.CONFIRM_TTL_S - 1)
        self.assertIn("over 120 s old", self.key(token=tok)["reason"])


class ErrorAfterTheKey(InProcess):
    """An error that no gate caught, after the key started: the reply and BURST.key.json never say "not keyed"."""

    def setUp(self):
        super().setUp()
        self.enable_air()
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_APLAY": self.aplay, "GALE_KEY_ASOUND": self.asound,
                                                  "FAKE_APLAY_LOG": self.aplay_log})
        p.start()
        self.addCleanup(p.stop)
        self.s.port.close()
        self.write_conf(outbox=self.outbox)
        self.s = self.service()
        self.burst = os.path.join(self.outbox, "E-1.wav")
        write_wav(self.burst, 0.5)
        self.ran = []

    def order(self):
        return hashed({"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.burst,
                       "service": "amateur", "channel": "TEST1A", "claim": CLAIM})

    def keyed_as(self, code, reason, ptt_on=True):
        """key_and_play stood in for: it ran, reached PTT on or not, and gave (code, reason)."""
        def key_and_play(o, *a):
            self.ran.append(code)
            if ptt_on:
                o.on_keyed()
            return code, reason, 0.5, []
        p = unittest.mock.patch.object(gale_key, "key_and_play", key_and_play)
        p.start()
        self.addCleanup(p.stop)

    def fail_after_the_key(self, name="refresh_grants"):
        real = getattr(self.s, name)

        def fail(*a, **kw):
            if self.ran:
                raise KeyError("after")
            return real(*a, **kw)
        setattr(self.s, name, fail)

    def why(self):
        with open(os.path.join(self.outbox, "E-1.key.json")) as f:
            res = json.load(f)
        self.assertEqual(res["result"], "refused")
        return res["why"]

    def test_after_a_clean_key_it_says_keyed_and_no_cut(self):
        self.keyed_as(gale_key.EXIT_OK, "played")
        self.fail_after_the_key()
        rep = self.h(self.order())
        self.assertEqual(self.ran, [gale_key.EXIT_OK], rep)
        self.assertEqual((rep["keyed"], rep["exit"]), (True, gale_key.EXIT_FAILED), rep)
        self.assertEqual(self.why(), "keyed, then: KeyError after the key")
        self.assertIs(self.s.keyed, False)

    def test_a_cut_keeps_its_own_words(self):
        self.keyed_as(gale_key.EXIT_CUT, "cut: EMCON is on")
        self.fail_after_the_key()
        rep = self.h(self.order())
        self.assertEqual((rep["keyed"], rep["exit"]), (True, gale_key.EXIT_CUT), rep)
        self.assertEqual(self.why(), "keyed, then cut short: cut: EMCON is on")

    def test_an_error_before_ptt_on_is_not_keyed(self):
        def watchdog(*a):
            raise OSError("no pipe")
        p = unittest.mock.patch.object(gale_key, "start_watchdog", watchdog)
        p.start()
        self.addCleanup(p.stop)
        rep = self.h(self.order())
        self.assertEqual((rep["keyed"], rep["exit"], rep["reason"]), (False, gale_key.EXIT_FAILED, "OSError"), rep)
        self.assertEqual(self.why(), "OSError")

    def test_a_missed_slot_is_not_keyed(self):
        reason = "missed ALE response slot; not keyed"
        self.keyed_as(gale_key.EXIT_REFUSED, reason, ptt_on=False)
        rep = self.h(self.order())
        self.assertEqual((rep["keyed"], rep["exit"]), (False, gale_key.EXIT_REFUSED), rep)
        self.assertEqual(self.why(), reason)

    def test_the_ptt_warning_stays(self):
        warning = "PTT OFF COULD NOT BE SENT: switch the radio off, it may still transmit (the watchdog is trying); x"
        self.keyed_as(gale_key.EXIT_UNKEY, warning)
        self.fail_after_the_key()
        rep = self.h(self.order())
        self.assertEqual((rep["keyed"], rep["exit"], rep["reason"]), (True, gale_key.EXIT_UNKEY, warning))
        self.assertEqual(self.why(), "keyed, then: " + warning)

    def test_the_socket_s_own_handler_says_keyed_too(self):
        self.keyed_as(gale_key.EXIT_OK, "played")
        self.fail_after_the_key("write_result")
        mine, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(mine.close)
        self.addCleanup(theirs.close)
        mine.sendall(json.dumps(self.order()).encode() + b"\n")
        self.s.one(theirs)
        rep = json.loads(mine.recv(65536))
        self.assertEqual(self.ran, [gale_key.EXIT_OK], rep)
        self.assertEqual((rep["keyed"], rep["exit"]), (True, gale_key.EXIT_FAILED), rep)

    def test_an_error_before_the_key_is_still_not_keyed(self):
        self.keyed_as(gale_key.EXIT_OK, "played")
        self.assertTrue(self.h(self.order())["keyed"])
        os.unlink(os.path.join(self.outbox, "E-1.key.json"))
        write_wav(self.burst, 0.5)

        def fail(*a, **kw):
            raise KeyError("before")
        self.s.plan = fail  # the last order's key does not count for this one
        rep = self.h(self.order())
        self.assertEqual((rep["keyed"], rep["exit"], rep["reason"]), (False, gale_key.EXIT_FAILED, "KeyError"))
        self.assertEqual(self.why(), "KeyError")


class LeanSis(InProcess):
    """Lean SIS (Alex, #18 D11 and D13): the operator's y is checked in the kiosk and the core, so
    the controller orders an operator's air key with no token (feat/sis-server's keyer_order).
    Every other gate holds, and a token-less order from anyone else is refused."""

    def setUp(self):
        super().setUp()
        self.enable_air()

    def order(self, **kw):
        o = {"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.wav, "service": "amateur",
             "channel": "TEST1A", "claim": CLAIM}
        o.update(kw)
        return hashed({k: v for k, v in o.items() if v is not None})

    def passed_the_gates(self, rep):
        self.assertIn("ALSA card", rep["reason"], rep)  # past every gate: refused only at the fake card

    def test_local_ale_without_outbox_still_needs_live_emcon_off(self):
        self.s.hc.outbox = None
        self.core["emcon"] = True
        self.assertIn("EMCON", self.h(self.order(final=False))["reason"])
        self.core = None
        self.assertIn("EMCON", self.h(self.order(final=False))["reason"])
        self.assertNotIn("key-up", self.events())

    def test_a_tokenless_air_order_from_the_controller_passes(self):
        self.passed_the_gates(self.h(self.order()))
        self.passed_the_gates(self.h(self.order(channel="TEST2B")))

    def test_from_anyone_else_it_is_refused(self):
        rep = self.s.key(self.order(), os.getuid() + 1, None)  # no peer pid: not the controller
        self.assertIn("no operator confirmation", rep["reason"])
        outsider = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid: "0::/user.slice/x.scope\\n")
        outsider.core_status = lambda **_options: dict(self.core)
        outsider.ensure_port()
        self.addCleanup(outsider.port.close)
        for uid in (os.getuid() + 1, os.getuid()):  # a station-user peer, and a root peer (the test uid stands for root)
            rep = outsider.handle(self.order(), uid, os.getpid())
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
            self.assertIn("orders come from the station controller only", rep["reason"])
            rep = outsider.key(self.order(), uid, os.getpid())  # past the socket's gate, the key's own
            self.assertIn("no operator confirmation", rep["reason"])
        self.assertNotIn("key-up", self.events())

    def test_only_an_operator_air_key_goes_without_a_token(self):
        for kw in ({"control": "automatic"}, {"control": None}, {"kind": "bench", "tone": 1000, "wav": None},
                   {"kind": "first", "tone": 1000, "wav": None, "confirm": "ON AIR"}):
            rep = self.h(self.order(**kw))
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, (kw, rep))
            self.assertIn("an order with no token is the controller's operator air key", rep["reason"])

    def test_every_other_gate_still_applies(self):
        self.core["emcon"] = True
        self.assertIn("EMCON", self.h(self.order())["reason"])
        self.core["emcon"] = False
        self.assertIn("no table for service `nosuch`", self.h(self.order(service="nosuch"))["reason"])
        self.assertIn("TEST1 is a test-svc channel", self.h(self.order(channel="TEST1"))["reason"])
        self.assertIn("bands of service amateur", self.h(self.order(channel="TESTX"))["reason"])
        self.assertIn("names no claim", self.h(self.order(claim=None))["reason"])
        self.assertIn("claim", self.h(self.order(claim="has space"))["reason"])
        self.set_call(None)
        self.assertIn("no ID call", self.h(self.order())["reason"])
        self.set_call(CALL)
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        self.assertEqual(self.h(self.order())["exit"], gale_key.EXIT_INTERLOCK)
        self.enable_air()
        self.assertNotIn("key-up", self.events())  # the audio's level and length: Service, below

    def test_a_token_still_works_and_the_standing_path_is_unchanged(self):
        prep = self.h({"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav,
                       "control": "local", "final": True})
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"}):
            self.passed_the_gates(self.h(self.order(token=prep["token"])))
            self.assertIn("no operator confirmation", self.h(self.order(token="0" * 32))["reason"])
        self.assertIn("no standing grant", self.h(self.order(control="automatic", standing="machine",
                                                             service="auto-svc", channel="TESTAU"))["reason"])

    def test_bench_and_first_from_the_controller_still_need_their_token(self):
        self.interlock()
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        for kind, phrase in (("bench", "y"), ("first", "ON AIR")):
            req = {"cmd": "key", "kind": kind, "channel": "TEST2B", "service": "amateur", "tone": 1000,
                   "claim": CLAIM, "confirm": phrase}
            rep = self.h(req)
            self.assertIn("an order with no token is the controller's operator air key", rep["reason"], (kind, rep))


class WavSha256(InProcess):
    """Review 2: every key order from the controller carries wav_sha256, the sha256 of the WAV it
    built. gale-key reads the WAV once, refuses the order unless those bytes' sha256 is the order's,
    and keys the bytes it hashed. The bench and first on-air steps' tones keep their token binding."""

    def setUp(self):
        super().setUp()
        self.enable_air()
        self.set_call(SVC_CALL, self.auto_identity)
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"})
        p.start()
        self.addCleanup(p.stop)
        prep = self.h({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})
        self.assertTrue(self.h({"cmd": "grant", "mode": "machine", "service": "auto-svc",
                                "token": prep["token"]})["ok"])

    def orders(self):
        """The controller's key orders, without wav_sha256: an operator's (no token), an automatic
        one (its standing grant) and one with a token from prepare."""
        op = {"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.wav,
              "service": "amateur", "channel": "TEST1A", "claim": CLAIM}
        auto = {"cmd": "key", "kind": "air", "channel": "TESTAU", "service": "auto-svc", "wav": self.wav,
                "standing": "machine", "claim": CLAIM}
        tok = {"cmd": "key", "kind": "air", "channel": "TEST1A", "service": "amateur", "wav": self.wav,
               "claim": CLAIM}
        prep = self.h(dict(tok, cmd="prepare"))
        self.assertTrue(prep["ok"], prep)
        return {"operator": op, "automatic": auto, "token": dict(tok, token=prep["token"])}

    def passed(self, rep, what=None):
        self.assertIn("ALSA card", rep["reason"], (what, rep))  # past every gate: refused only at the fake card

    def refused(self, rep, what=None):
        self.assertEqual((rep["exit"], rep["keyed"]), (gale_key.EXIT_REFUSED, False), (what, rep))
        self.assertIn("wav_sha256", rep["reason"], (what, rep))

    def test_an_order_with_its_wavs_sha256_passes(self):
        for name, o in self.orders().items():
            rep = self.h(hashed(o))
            self.passed(rep, name)
            self.assertEqual(rep["sha256"], wav_sha(self.wav))

    def test_an_order_without_it_is_refused(self):
        for name, o in self.orders().items():
            self.refused(self.h(o), name)
        good = wav_sha(self.wav)
        for bad in ("", good[:63], good + "0", good.upper(), good + "\n", " " + good, "sha256:" + good, 123, True,
                    [good], {"hex": good}):
            for name, o in self.orders().items():
                self.refused(self.h(dict(o, wav_sha256=bad)), (name, bad))
        self.assertNotIn("key-up", self.events())

    def test_another_wavs_sha256_is_refused(self):
        other = os.path.join(self.d, "other.wav")
        write_wav(other, 0.5, hz=1200.0)
        for name, o in self.orders().items():
            rep = self.h(dict(o, wav_sha256=wav_sha(other)))
            self.refused(rep, name)
            self.assertEqual(rep["sha256"], wav_sha(self.wav))  # what gale-key read
        for name, o in self.orders().items():  # the WAV changed after the controller hashed it
            o = hashed(o)
            write_wav(self.wav, 0.5, hz=1000.0 + 50 * len(name))  # never the first WAV's 1800 Hz
            self.assertNotEqual(wav_sha(self.wav), o["wav_sha256"])
            if name == "token":  # a new prepare: the token is for the new bytes, the order's hash is not
                o["token"] = self.h(dict({k: v for k, v in o.items() if k != "token"}, cmd="prepare"))["token"]
            self.refused(self.h(o), name)
        self.assertNotIn("key-up", self.events())

    def test_the_wav_is_read_once_and_those_bytes_are_keyed(self):
        """The bytes hashed are the bytes the audio is made from: the file is opened once, and what
        is at its path after that read is never looked at."""
        first = wav_sha(self.wav)
        for name, o in self.orders().items():
            o = hashed(o)
            got, opens = [], []
            real_item, real_open = self.s.item, open

            def item(p):
                out = real_item(p)
                write_wav(self.wav + ".new", 0.5, hz=1200.0)  # the path now holds other bytes
                os.replace(self.wav + ".new", self.wav)
                return out

            def audio(p, data, now):
                got.append(data)
                raise gale_key.Refused("stopped by the test")

            def counting_open(file, *a, **kw):
                if file == o["wav"]:
                    opens.append(a[:1] or kw.get("mode"))
                return real_open(file, *a, **kw)
            with unittest.mock.patch.object(self.s, "item", item), unittest.mock.patch.object(self.s, "audio", audio), \
                    unittest.mock.patch.dict(os.environ, {"GALE_KEY_ASOUND": self.asound}), \
                    unittest.mock.patch("builtins.open", counting_open):
                rep = self.s.handle(o, os.getuid() + 1, os.getpid())
            self.assertIn("stopped by the test", rep["reason"], (name, rep))
            self.assertEqual(opens, [("rb",)], name)
            self.assertEqual(len(got), 1, name)
            self.assertEqual(hashlib.sha256(got[0]).hexdigest(), o["wav_sha256"], name)
            self.assertEqual(rep["sha256"], o["wav_sha256"], name)
            self.assertNotEqual(wav_sha(self.wav), o["wav_sha256"], name)  # the swap happened
            write_wav(self.wav, 0.5)
            self.assertEqual(wav_sha(self.wav), first)

    def root_outsider(self):
        s = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid: "0::/user.slice/x.scope\n")
        s.core_status = lambda **_options: dict(self.core)
        s.ensure_port()
        self.addCleanup(s.port.close)
        return s

    def test_a_steps_tone_keeps_its_token_and_carries_no_wav_sha256(self):
        self.interlock()
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        for kind, phrase in (("bench", "y"), ("first", "ON AIR")):
            req = {"kind": kind, "channel": "TEST2B", "service": "amateur", "confirm": phrase, "tone": 1000}
            prep = self.h(dict(req, cmd="prepare"))
            self.assertTrue(prep["ok"], (kind, prep))
            self.assertEqual((prep["confirm"]["phrase"], prep["confirm"]["tone_hz"]), (phrase, 1000), prep)
            self.assertIn("TEST2B", prep["confirm"]["question"])
            self.passed(self.h(dict(req, cmd="key", claim=CLAIM, token=prep["token"])), kind)
            prep = self.h(dict(req, cmd="prepare"))
            rep = self.h(dict(req, cmd="key", claim=CLAIM, token=prep["token"], tone=1200))  # the token binds the tone
            self.assertIn("another item", rep["reason"], kind)

    def test_a_bench_order_from_the_controller_carries_it_too(self):
        """A step's WAV names its bytes like any key: only a step's tone goes without."""
        self.interlock()
        for src, check in (({"wav": self.wav}, self.refused),
                           ({"wav": self.wav, "wav_sha256": wav_sha(self.wav)}, self.passed),
                           ({"tone": 1000, "wav_sha256": wav_sha(self.wav)}, self.refused)):
            req = dict({"kind": "bench", "channel": "TEST2B", "service": "amateur", "confirm": "y"}, **src)
            prep = self.h(dict(req, cmd="prepare"))
            self.assertTrue(prep["ok"], prep)
            check(self.h(dict(req, cmd="key", claim=CLAIM, token=prep["token"])), src)


class Standing(InProcess):
    """Standing y per service and mode (Alex, 2026-11-26): a grant made through prepare and the
    operator's y, for a mode the service's table lists, held in memory, revoked on mode off or EMCON.
    A key under it still passes every other gate. auto-svc is a fictional
    service whose table allows machine and routing over its whole range."""

    def setUp(self):
        super().setUp()
        self.enable_air()
        self.set_call(SVC_CALL, self.auto_identity)
        self.set_call(SVC_CALL, self.svc_identity)
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"})
        p.start()
        self.addCleanup(p.stop)

    def grant(self, mode, service="auto-svc"):
        prep = self.h({"cmd": "prepare", "kind": "standing:" + mode, "service": service})
        self.assertTrue(prep["ok"], prep)
        rep = self.h({"cmd": "grant", "mode": mode, "service": service, "token": prep["token"]})
        self.assertTrue(rep["ok"], rep)
        return rep

    def key(self, mode="machine", **kw):
        r = {"cmd": "key", "kind": "air", "channel": "TESTAU", "service": "auto-svc", "wav": self.wav,
             "standing": mode, "claim": CLAIM}
        r.update(kw)
        return self.h(hashed(r))

    def passed_grant(self, rep):
        self.assertIn("ALSA card", rep["reason"], rep)

    def test_grant_then_use(self):
        self.assertEqual(self.grant("machine")["service"], "auto-svc")
        self.passed_grant(self.key())
        self.passed_grant(self.key())  # standing: not spent by a key
        self.assertEqual(self.s.status()["grants"], [{"service": "auto-svc", "mode": "machine"}])
        self.assertIn("grant", self.events())

    def test_rlsu_busy_reply_is_bound_to_its_own_sha256(self):
        self.grant("ale", "amateur")
        other = os.path.join(self.d, "continue.wav")
        write_wav(other, 0.5, hz=1200.0)
        target = time.time() + 0.92
        schedule = dict(frame="7", target=target, latest=target + 0.092,
                        alt=dict(wav=other, wav_sha256=wav_sha(other)))
        for changed in (False, True):
            if changed:
                write_wav(other, 0.5, hz=1500.0)
            stop = [(None, 0.5, -6, False), gale_key.Refused("alternative passed")]
            with unittest.mock.patch.object(gale_key, "check_card", return_value="fake"), \
                    unittest.mock.patch.object(self.s, "audio", side_effect=stop):
                rep = self.key("ale", service="amateur", channel="TEST1A", rlsu_reply=schedule,
                               ale_answer={"to": CALL, "peer": "QQ9BBB2"})
            self.assertFalse(rep["keyed"])
            self.assertIn("alternative WAV" if changed else "alternative passed", rep["reason"])

    def test_an_ale_answer_keys_under_the_ale_grant_in_the_automatic_segments_only(self):
        """The called station's ALE answer (Alex, 2026-11-30, option A): control automatic under the
        operator's standing grant of ale, which amateur's table lists. A frame on a channel outside
        the automatic-control segments, or outside the service's table, is refused by gale-key."""
        frame = {"control": "automatic", "service": "amateur", "standing": "ale", "final": False,
                 "ale_answer": {"to": CALL, "peer": "QQ9BBB2"}}
        self.assertIn("no standing grant for ale in service ARS", self.key("ale", channel="TEST1A", **frame)["reason"])
        self.grant("ale", "amateur")
        self.assertEqual(self.s.status()["grants"], [{"service": "amateur", "mode": "ale"}])
        self.passed_grant(self.key("ale", channel="TEST1A", **frame))
        self.assertIn("automatic-control segments", self.key("ale", channel="TEST2B", **frame)["reason"])
        for label in ("TESTPH", "TESTX"):  # outside its data segments; outside its bands
            rep = self.key("ale", channel=label, **frame)
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, (label, rep))
            self.assertFalse(rep["keyed"], label)
        self.assertNotIn("key-up", self.events())
        self.assertIn("allows no ale sends", self.h({"cmd": "prepare", "kind": "standing:ale",
                                                    "service": "auto-svc"})["reason"])

    def test_follow_on_reply_has_its_own_standing_grant_and_key_scope(self):
        table = fixture_table("amateur")
        table["messages"]["automatic_modes"].append("ale_follow_on")
        self.put_table(table)
        self.s.tables = gale_key.services.load_all(self.services, owner_uid=os.getuid(), quiet=True)
        frame = {"service": "amateur", "channel": "TEST1A", "control": "automatic", "final": False}
        binding = {"to": CALL, "peer": SVC_CALL}
        self.grant("ale", "amateur")
        self.assertFalse(self.key("ale", ale_follow_on=binding, **frame)["keyed"])
        self.grant("ale_follow_on", "amateur")
        self.assertIn("follow-on reply", self.key("ale_follow_on", **frame)["reason"])
        self.assertIn("follow-on reply", self.key("ale_follow_on", ale_follow_on={"to": SVC_CALL,
                                                                                 "peer": CALL}, **frame)["reason"])
        self.passed_grant(self.key("ale_follow_on", ale_follow_on=binding, **frame))
        self.assertIn("automatic-control segments", self.key("ale_follow_on", ale_follow_on=binding,
                                                              **dict(frame, channel="TEST2B"))["reason"])
        self.assertNotIn("key-up", self.events())

    def test_the_ale_grant_covers_the_answer_to_a_call_to_our_own_address_only(self):
        """Alex, 2026-11-30: never a call, an acknowledgment, a TWAS or a message under ale, and never
        an answer to a net, group or AllCall call. The controller names the call answered
        (ale_answer); gale-key checks it is individual and to this station's own address."""
        self.grant("ale", "amateur")
        base = {"control": "automatic", "service": "amateur", "standing": "ale", "final": False, "channel": "TEST1A"}
        self.passed_grant(self.key("ale", ale_answer={"to": CALL, "peer": "QQ9BBB2"}, **{k: v for k, v in base.items()
                                                                                       if k != "standing"}))
        cases = {
            "no ale_answer (a call, an acknowledgment, a TWAS or a message)": {},
            "a call to another address": {"ale_answer": {"to": "QQ9OTH1", "peer": "QQ9BBB2"}},
            "an AllCall": {"ale_answer": {"to": "@?@", "peer": "QQ9BBB2"}},
            "a wildcard (AnyCall or group) address": {"ale_answer": {"to": "N0CAL?", "peer": "QQ9BBB2"}},
            "a net call from a wildcard": {"ale_answer": {"to": CALL, "peer": "QQ9BB?"}},
            "an answer to itself": {"ale_answer": {"to": CALL, "peer": CALL}},
            "more than the call": {"ale_answer": {"to": CALL, "peer": "QQ9BBB2", "net": "NET1"}},
            "not an object": {"ale_answer": "QQ9BBB2"},
        }
        for what, kw in cases.items():
            rep = self.key("ale", **{k: v for k, v in base.items() if k != "standing"}, **kw)
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, (what, rep))
            self.assertIn("ale", rep["reason"], what)
        self.grant("machine")  # ale_answer under any other grant, or on an operator's order, is refused
        rep = self.key("machine", ale_answer={"to": CALL, "peer": "QQ9BBB2"})
        self.assertIn("ale_answer belongs to a key under the standing grant of ale alone", rep["reason"])
        rep = self.h(hashed({"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.wav,
                             "service": "amateur", "channel": "TEST1A", "claim": CLAIM,
                             "ale_answer": {"to": CALL, "peer": "QQ9BBB2"}}))
        self.assertIn("ale_answer belongs to a key under the standing grant of ale alone", rep["reason"])
        self.assertNotIn("key-up", self.events())

    def test_no_grant_refused(self):
        rep = self.key()
        self.assertEqual(rep["exit"], 2)
        self.assertIn("no standing grant for machine in service Auto test service", rep["reason"])

    def test_the_mode_must_be_in_the_services_table(self):
        """test-svc's automatic_modes is routing alone (amateur's lists every mode)."""
        rep = self.h({"cmd": "prepare", "kind": "standing:machine", "service": "test-svc"})
        self.assertIn("service Test service allows no machine sends", rep["reason"])
        self.assertIn("service Test service allows no auto_qsl sends",
                      self.h({"cmd": "prepare", "kind": "standing:auto_qsl", "service": "test-svc"})["reason"])
        self.grant("routing", "test-svc")  # allowed, but test-svc's auto_segments_hz is []: never automatic
        self.assertIn("automatic-control segments of service test-svc",
                      self.key("routing", service="test-svc", channel="TEST1")["reason"])
        for bad in ("amateur_auto", "bogus"):
            self.assertIn("standing mode is one of", self.h({"cmd": "prepare", "kind": "standing:" + bad,
                                                            "service": "auto-svc"})["reason"])
        self.assertIn("no table", self.h({"cmd": "prepare", "kind": "standing:machine", "service": "nosuch"})["reason"])

    def test_a_grant_is_for_one_service(self):
        self.grant("routing", "test-svc")
        self.assertIn("no standing grant for routing in service Auto test service", self.key("routing")["reason"])

    def test_grant_needs_the_operators_y(self):
        self.assertIn("no operator confirmation",
                      self.h({"cmd": "grant", "mode": "machine", "service": "auto-svc"})["reason"])
        key_tok = self.s.prepare({"cmd": "prepare", "kind": "air", "channel": "TEST1A", "service": "amateur",
                                  "wav": self.wav}, os.getuid() + 1)["token"]
        self.assertIn("another mode or service",
                      self.h({"cmd": "grant", "mode": "machine", "service": "auto-svc", "token": key_tok})["reason"])
        prep = self.h({"cmd": "prepare", "kind": "standing:routing", "service": "auto-svc"})
        self.assertIn("another mode or service",
                      self.h({"cmd": "grant", "mode": "machine", "service": "auto-svc", "token": prep["token"]})["reason"])
        prep = self.h({"cmd": "prepare", "kind": "standing:routing", "service": "auto-svc"})
        self.assertIn("another mode or service",
                      self.h({"cmd": "grant", "mode": "routing", "service": "test-svc", "token": prep["token"]})["reason"])
        self.assertEqual(self.s.grants, {})
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": ""}):
            prep = self.h({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})
            self.assertIn("too soon", self.h({"cmd": "grant", "mode": "machine", "service": "auto-svc",
                                              "token": prep["token"]})["reason"])

    def test_standing_token_cannot_key(self):
        prep = self.h({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})
        rep = self.h(hashed({"cmd": "key", "kind": "air", "channel": "TESTAU", "service": "auto-svc", "wav": self.wav,
                             "claim": CLAIM, "token": prep["token"]}))
        self.assertIn("another item", rep["reason"])

    def test_standing_ignores_core_room(self):
        self.core["cap"]["room"] = 0
        self.grant("machine")
        self.passed_grant(self.key())
        del self.core["cap"]
        self.passed_grant(self.key())


    def test_grant_refused_when_a_gate_refuses(self):
        self.core["emcon"] = True
        self.assertFalse(self.h({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})["ok"])
        self.core["emcon"] = False
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        self.assertEqual(self.h({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})["exit"], 3)
        self.enable_air()
        self.set_call(None, self.auto_identity)
        self.assertIn("no ID call", self.h({"cmd": "prepare", "kind": "standing:machine",
                                            "service": "auto-svc"})["reason"])

    def test_mode_off_revokes(self):
        self.grant("machine")
        self.grant("routing")
        self.grant("routing", "test-svc")
        rep = self.h({"cmd": "revoke", "mode": "machine"})
        self.assertEqual(rep["grants"], [{"service": "auto-svc", "mode": "routing"},
                                         {"service": "test-svc", "mode": "routing"}])
        self.assertIn("no standing grant for machine", self.key()["reason"])
        rep = self.h({"cmd": "revoke", "mode": "routing", "service": "test-svc"})
        self.assertEqual(rep["grants"], [{"service": "auto-svc", "mode": "routing"}])
        self.h({"cmd": "revoke", "mode": "all"})
        self.assertEqual(self.s.grants, {})

    def test_removed_service_loses_its_grant(self):
        self.grant("machine")
        del self.s.tables["auto-svc"]
        self.s.refresh_grants()
        self.assertEqual(self.s.grants, {})

    def test_emcon_revokes(self):
        self.grant("machine")
        self.grant("routing")
        self.core["emcon"] = True
        self.h({"cmd": "status"})
        self.assertEqual(self.s.grants, {})
        self.core["emcon"] = False  # EMCON off again does not bring the grant back
        self.assertIn("no standing grant", self.key()["reason"])
        self.assertIn("EMCON on", [r.get("reason") for r in self.keylog() if r["event"] == "grant-revoked"])

    def test_every_other_gate_still_applies(self):
        self.grant("machine")
        self.set_call(None, self.auto_identity)
        self.assertIn("no ID call", self.key()["reason"])
        self.set_call(SVC_CALL, self.auto_identity)
        self.assertIn("automatic control", self.key(control="local")["reason"])
        self.assertIn("TEST1 is a test-svc channel", self.key(channel="TEST1")["reason"])
        self.assertIn("names no claim", self.key(claim=None)["reason"])

    def test_restart_drops_grants(self):
        self.grant("machine")
        self.s = self.service()
        self.assertEqual(self.s.grants, {})
        self.assertIn("no standing grant", self.key()["reason"])


class Steps(InProcess):
    """The steps on the screen that key nothing (docs/gale-tx.md, "The steps on the screen"): the
    dummy-load and confirm-PTT steps, each a prepare with its question and a one-shot token, then an
    act with the typed answer, from the controller only; then the root approver writes the marker
    (here a stand-in that records what it was asked). And steps, what the kiosk shows."""

    def setUp(self):
        super().setUp()
        for n in (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME, gale_key.INTERLOCK_NAME):
            p = os.path.join(self.state, n)
            if os.path.exists(p):
                os.unlink(p)
        self.asked = []
        p = unittest.mock.patch.object(gale_key, "approver_ask", self.approver)
        p.start()
        self.addCleanup(p.stop)
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"})
        p.start()
        self.addCleanup(p.stop)
        self.approver_reply = None

    def approver(self, hc, step):
        self.asked.append(step)
        return self.approver_reply or {"ok": True, "marker": {"name": "X", "written": "now"}}

    def bench_line(self, age_s=0, **kw):
        t = utc_now() - datetime.timedelta(seconds=age_s)
        r = {"utc": gale_key.utc_text(t), "event": "key-down", "by": "gale-key", "kind": "bench", "ptt": "rts",
             "exit": 0, "unkey": "sent", "service": "amateur", "channel": "TEST2B", "keyed_s": 0.6}
        r.update(kw)
        with open(os.path.join(self.state, gale_key.LOG_NAME), "a") as f:
            f.write(json.dumps(r) + "\n")

    def prep(self, step, pid=None):
        return self.h({"cmd": "prepare", "kind": "step:" + step}, pid)

    def test_the_dummy_load_step(self):
        prep = self.prep("dummy_load")
        self.assertTrue(prep["ok"], prep)
        self.assertEqual((prep["confirm"]["phrase"], prep["expires_s"]), ("DUMMY LOAD", gale_key.CONFIRM_TTL_S))
        self.assertIn("dummy load", prep["confirm"]["question"])
        rep = self.h({"cmd": "step", "step": "dummy_load", "token": prep["token"], "phrase": "DUMMY  LOAD"})
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertEqual(self.asked, [])
        rep = self.h({"cmd": "step", "step": "dummy_load", "token": prep["token"], "phrase": "DUMMY LOAD"})
        self.assertIn("no operator confirmation", rep["reason"])  # a wrong answer spent the token
        prep = self.prep("dummy_load")
        rep = self.h({"cmd": "step", "step": "dummy_load", "token": prep["token"], "phrase": "DUMMY LOAD"})
        self.assertTrue(rep["ok"], rep)
        self.assertEqual((rep["step"], self.asked), ("dummy_load", ["dummy_load"]))
        self.assertEqual(self.ptt_log()[-1:], [r for r in self.ptt_log()[-1:] if not (r["rts"] or r["dtr"])])
        self.assertNotIn("key-up", self.events())

    def test_the_dummy_load_step_is_refused_while_the_antenna_setup_is_not_known(self):
        os.chmod(self.radios, 0o666)
        prep = self.prep("dummy_load")
        self.assertEqual(prep["exit"], gale_key.EXIT_INTERLOCK, prep)
        self.assertIn("the antenna setup is not known", prep["reason"])
        self.assertEqual(self.asked, [])

    def test_the_clear_step(self):
        """dummy_load_clear (typed CLEAR): its own question and token; the approver removes the
        marker. Refused when there is nothing to clear."""
        prep = self.prep("dummy_load_clear")
        self.assertEqual(prep["exit"], gale_key.EXIT_REFUSED, prep)
        self.assertEqual(prep["reason"], gale_key.NOTHING_TO_CLEAR)
        self.interlock(antenna="0" * 64)  # a voided one may be cleared too
        prep = self.prep("dummy_load_clear")
        self.assertTrue(prep["ok"], prep)
        self.assertEqual((prep["confirm"]["phrase"], prep["confirm"]["question"]), ("CLEAR", gale_key.CLEAR_QUESTION))
        rep = self.h({"cmd": "step", "step": "dummy_load_clear", "token": prep["token"], "phrase": "DUMMY LOAD"})
        self.assertIn("typed answer is not CLEAR", rep["reason"])
        dl = self.prep("dummy_load")
        rep = self.h({"cmd": "step", "step": "dummy_load_clear", "token": dl["token"], "phrase": "CLEAR"})
        self.assertIn("another question", rep["reason"])
        self.assertEqual(self.asked, [])
        self.approver_reply = {"ok": True, "cleared": {"name": gale_key.INTERLOCK_NAME, "at": "now", "was": True}}
        prep = self.prep("dummy_load_clear")
        rep = self.h({"cmd": "step", "step": "dummy_load_clear", "token": prep["token"], "phrase": "CLEAR"})
        self.assertEqual(rep, {"ok": True, "exit": 0, "step": "dummy_load_clear"})
        self.assertEqual(self.asked, ["dummy_load_clear"])
        self.assertNotIn("key-up", self.events())

    def test_a_token_is_for_its_own_step_and_in_time(self):
        prep = self.prep("dummy_load")
        rep = self.h({"cmd": "step", "step": "ptt_line", "token": prep["token"], "phrase": "IT KEYED"})
        self.assertEqual(rep["exit"], gale_key.EXIT_INTERLOCK, rep)  # no bench key: the gates first
        self.bench_line()
        prep = self.prep("dummy_load")
        rep = self.h({"cmd": "step", "step": "ptt_line", "token": prep["token"], "phrase": "IT KEYED"})
        self.assertIn("another question", rep["reason"])
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "5"}):
            prep = self.prep("dummy_load")
            rep = self.h({"cmd": "step", "step": "dummy_load", "token": prep["token"], "phrase": "DUMMY LOAD"})
            self.assertIn("too soon", rep["reason"])
        prep = self.prep("dummy_load")
        tok, (b, t) = prep["token"], self.s.tokens[prep["token"]]
        self.s.tokens[tok] = (b, t - gale_key.CONFIRM_TTL_S - 1)
        rep = self.h({"cmd": "step", "step": "dummy_load", "token": tok, "phrase": "DUMMY LOAD"})
        self.assertIn("over 120 s old", rep["reason"])
        self.assertIn("bench and first on-air steps are keys",
                      self.h({"cmd": "step", "step": "bench", "token": "x", "phrase": "y"})["reason"])
        self.assertEqual(self.asked, [])

    def test_the_confirm_ptt_step_confirms_the_last_clean_bench_key_on_the_line_in_use(self):
        for line, why in (({}, None), ({"ptt": "dtr"}, "not the method in use"), ({"exit": 4}, "did not end cleanly"),
                          ({"age_s": 3700}, "over an hour old")):
            with open(os.path.join(self.state, gale_key.LOG_NAME), "w"):
                pass
            self.bench_line(**line)
            prep = self.prep("ptt_line")
            if why:
                self.assertEqual(prep["exit"], gale_key.EXIT_INTERLOCK, (line, prep))
                self.assertIn(why, prep["reason"])
                continue
            self.assertTrue(prep["ok"], prep)
            self.assertEqual(prep["confirm"]["phrase"], "IT KEYED")
            self.bench_line(age_s=1)  # another bench key since the question: the answer was for another
            rep = self.h({"cmd": "step", "step": "ptt_line", "token": prep["token"], "phrase": "IT KEYED"})
            self.assertIn("another question", rep["reason"])
            prep = self.prep("ptt_line")
            rep = self.h({"cmd": "step", "step": "ptt_line", "token": prep["token"], "phrase": "IT KEYED"})
            self.assertTrue(rep["ok"], rep)
        self.assertEqual(self.asked, ["ptt_line"])

    def test_an_approver_that_refuses_writes_nothing_and_says_so(self):
        self.approver_reply = {"ok": False, "reason": "the approver says no"}
        prep = self.prep("dummy_load")
        rep = self.h({"cmd": "step", "step": "dummy_load", "token": prep["token"], "phrase": "DUMMY LOAD"})
        self.assertEqual((rep["ok"], rep["exit"], rep["reason"]), (False, gale_key.EXIT_FAILED, "the approver says no"))

    def test_only_from_the_controller(self):
        for req in ({"cmd": "prepare", "kind": "step:dummy_load"},
                    {"cmd": "step", "step": "dummy_load", "token": "x", "phrase": "DUMMY LOAD"}):
            rep = self.s.handle(req, os.getuid(), None)
            self.assertIn("orders come from the station controller only", rep["reason"])
        self.assertTrue(self.s.handle({"cmd": "steps"}, os.getuid() + 1, None)["ok"])  # read only: open

    def test_steps_says_what_is_done_and_what_is_next(self):
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["next"], st["dummy_load"]["ok"], st["dummy_load"]["age_s"], st["bench"]["at"]),
                         ("dummy_load", False, None, None))
        self.interlock(age_s=600)
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["next"], st["dummy_load"]["ok"], st["dummy_load"]["attested"]), ("bench", True, "root"))
        self.assertAlmostEqual(st["dummy_load"]["age_s"], 600, delta=5)
        self.assertIsNone(st["dummy_load"]["left_s"])
        self.bench_line(age_s=60)
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["next"], st["bench"]["ok"], st["bench"]["result"], st["bench"]["ptt"]),
                         ("ptt_line", True, "keyed", "rts"))
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="rts", attested="agent")
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["next"], st["ptt_line"]["ok"], st["ptt_line"]["attested"]), ("first_on_air", True, "agent"))
        # Before the first on-air key: the first step not done, in table order, whatever holds after
        # it. A voided interlock is next again with PTT confirmed; so is a stale bench. An old one
        # still holds.
        self.interlock(age_s=4000)
        self.assertEqual(self.h({"cmd": "steps"})["dummy_load"]["ok"], True)
        self.interlock(antenna="0" * 64)  # confirmed on another antenna setup
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["dummy_load"]["ok"], st["dummy_load"]["left_s"]), (False, None))
        self.assertEqual(st["dummy_load"]["why"], radio_mode.ANTENNA_CHANGED)
        self.assertEqual(st["next"], "dummy_load")
        self.interlock(age_s=60)
        self.bench_line(age_s=3700)
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["next"], st["bench"]["ok"]), ("bench", False))
        self.assertIn("over an hour old", st["bench"]["why"])
        self.bench_line(age_s=10)
        self.assertEqual(self.h({"cmd": "steps"})["next"], "first_on_air")
        self.marker(gale_key.ON_AIR_NAME, ptt="rts", attested="agent")
        st = self.h({"cmd": "steps"})
        self.assertIsNone(st["next"])  # every step holds
        # On air (the coordinator's ruling, 2026-11-29): the dummy-load and bench steps are bench work
        # only, and next skips them while the PTT line is confirmed.
        self.interlock(antenna="0" * 64)
        self.bench_line(age_s=3700)
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["dummy_load"]["ok"], st["bench"]["ok"], st["first_on_air"]["ok"]), (False, False, True))
        self.assertIsNone(st["next"])
        # Another PTT line set in the kiosk: confirming it is bench work, and the table order stands.
        self.keying(ptt_line="DTR")
        st = self.h({"cmd": "steps"})
        self.assertEqual((st["ptt_line"]["ok"], st["next"]), (False, "dummy_load"))
        self.keying(ptt_line="RTS")
        text = json.dumps(st)
        self.assertNotIn(CALL, text)
        for hz in CHANNELS.values():
            self.assertNotIn(str(hz[0]), text)


class PttLineClearStep(InProcess):
    """ptt_line_clear on gale-key's socket (typed CLEAR): taken with no step recorded and with a bad keying
    file; it ends the standing grants, also when the approver then fails."""

    def setUp(self):
        super().setUp()
        self.enable_air()
        self.set_call(SVC_CALL, self.auto_identity)
        self.set_call(SVC_CALL, self.svc_identity)
        self.asked, self.reply = [], {"ok": True, "cleared": {"name": gale_key.PTT_CONFIRMED_NAME, "was": True}}
        for p in (unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_CONFIRM_MIN_S": "0"}),
                  unittest.mock.patch.object(gale_key, "approver_ask",
                                             lambda hc, step: self.asked.append(step) or self.reply)):
            p.start()
            self.addCleanup(p.stop)

    def clear(self, phrase="CLEAR"):
        prep = self.h({"cmd": "prepare", "kind": "step:ptt_line_clear"})
        self.assertTrue(prep["ok"], prep)
        self.assertEqual((prep["confirm"]["step"], prep["confirm"]["phrase"], prep["confirm"]["question"]),
                         ("ptt_line_clear", "CLEAR", gale_key.PTT_CLEAR_QUESTION))
        return self.h({"cmd": "step", "step": "ptt_line_clear", "token": prep["token"], "phrase": phrase})

    def grant(self):
        prep = self.h({"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"})
        self.assertTrue(self.h({"cmd": "grant", "mode": "machine", "service": "auto-svc", "token": prep["token"]})["ok"])
        self.assertTrue(self.s.grants)

    def test_the_answer_is_clear_and_the_approver_is_asked(self):
        self.assertEqual(self.clear("IT KEYED")["exit"], gale_key.EXIT_REFUSED)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.clear(), {"ok": True, "exit": 0, "step": "ptt_line_clear"})
        self.assertEqual(self.asked, ["ptt_line_clear"])
        self.assertNotIn("key-up", self.events())

    def test_a_token_of_another_step_is_refused(self):
        prep = self.h({"cmd": "prepare", "kind": "step:dummy_load"})
        rep = self.h({"cmd": "step", "step": "ptt_line_clear", "token": prep["token"], "phrase": "CLEAR"})
        self.assertIn("another question", rep["reason"])
        self.assertEqual(self.asked, [])

    def test_it_is_taken_with_no_step_and_a_bad_keying_file(self):
        os.unlink(os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME))
        self.assertTrue(self.clear()["ok"])
        self.keying(cat_ptt=True)
        self.assertTrue(self.clear()["ok"])
        self.assertEqual(self.asked, ["ptt_line_clear"] * 2)

    def test_it_ends_the_standing_grants(self):
        self.grant()
        self.assertTrue(self.clear()["ok"])
        self.assertEqual(self.s.grants, {})

    def test_a_failed_clear_says_so_and_still_ends_the_standing_grants(self):
        self.grant()
        self.reply = {"ok": False, "reason": "the approver did not answer"}
        rep = self.clear()
        self.assertEqual((rep["ok"], rep["exit"], rep["reason"]),
                         (False, gale_key.EXIT_FAILED, "the approver did not answer"))
        self.assertEqual(self.s.grants, {})


class ApproverChecks(InProcess):
    """The root approver (docs/gale-tx.md, "The approver"): only gale-key's own unit asks it, and it
    checks the key log and the markers itself before it writes."""

    def setUp(self):
        super().setUp()
        for n in (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME, gale_key.INTERLOCK_NAME):
            p = os.path.join(self.state, n)
            if os.path.exists(p):
                os.unlink(p)
        for k, v in (("GALE_KEY_TEST_PEER_CGROUP", KEYER_CGROUP), ("GALE_KEY_TEST_KEYER_CGROUP", KEYER_PATH)):
            p = unittest.mock.patch.dict(os.environ, {k: v})
            p.start()
            self.addCleanup(p.stop)
        self.a = gale_key.Approver(gale_key.HostConf(self.conf))

    def line(self, kind, age_s=0, **kw):
        t = utc_now() - datetime.timedelta(seconds=age_s)
        r = {"utc": gale_key.utc_text(t), "event": "key-down", "by": "gale-key", "kind": kind, "ptt": "rts",
             "exit": 0, "unkey": "sent"}
        r.update(kw)
        with open(os.path.join(self.state, gale_key.LOG_NAME), "a") as f:
            f.write(json.dumps(r) + "\n")

    def ask(self, step):
        return self.a.handle({"cmd": "approve", "step": step}, os.getpid())

    def test_only_gale_keys_unit(self):
        for text in (CONTROLLER_CGROUP, "0::/user.slice/user-1000.slice/user@1000.service/app.slice/gale-key.service\n",
                     ""):
            with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_PEER_CGROUP": text}):
                rep = self.ask("dummy_load")
                self.assertIn("approvals come from gale-key.service only", rep["reason"])
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_KEYER_CGROUP": ""}):
            self.assertIn("has no control group", self.ask("dummy_load")["reason"])
        self.assertIn("one request", self.a.handle({"cmd": "write", "step": "dummy_load"}, os.getpid())["reason"])
        self.assertIn("one request", self.ask("first_on_air")["reason"])
        self.assertFalse(os.path.exists(os.path.join(self.state, gale_key.INTERLOCK_NAME)))

    def test_dummy_load(self):
        rep = self.ask("dummy_load")
        self.assertTrue(rep["ok"], rep)
        path = os.path.join(self.state, gale_key.INTERLOCK_NAME)
        self.assertIsNone(gale_key.marker_trust(path))
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o644)
        self.s.check_dummy_load(self.s.markers(), time.time())  # the very check a bench key makes
        kv = gale_key.read_marker(path)
        self.assertEqual((kv["attested"], kv["by"], kv["host"]), ("agent", "kiosk step", HOST))
        self.assertEqual(kv["antenna"], self.antenna())
        self.assertEqual((kv["date"], kv["written"][:10]), (kv["written"][:10], kv["date"]))  # the Pi's own check
        self.assertEqual(self.keylog()[-1]["by"], "gale-key-approver")

    def test_dummy_load_is_refused_while_the_antenna_setup_is_not_known(self):
        os.unlink(self.radios)
        rep = self.ask("dummy_load")
        self.assertFalse(rep["ok"])
        self.assertIn("the antenna setup is not known", rep["reason"])
        self.assertFalse(os.path.exists(os.path.join(self.state, gale_key.INTERLOCK_NAME)))

    def test_the_clear_removes_the_marker_and_the_check_then_fails(self):
        """Void after clear: the bench key's own check refuses once the approver has cleared it."""
        self.assertTrue(self.ask("dummy_load")["ok"])
        self.s.check_dummy_load(self.s.markers(), time.time())
        rep = self.ask("dummy_load_clear")
        self.assertEqual((rep["ok"], rep["cleared"]["name"], rep["cleared"]["was"]), (True, gale_key.INTERLOCK_NAME, True))
        self.assertFalse(os.path.lexists(os.path.join(self.state, gale_key.INTERLOCK_NAME)))
        with self.assertRaises(gale_key.Interlock) as cm:
            self.s.check_dummy_load(self.s.markers(), time.time())
        self.assertIn("not confirmed", str(cm.exception))
        self.assertEqual(self.keylog()[-1]["event"], "interlock-cleared")
        self.assertFalse(self.ask("dummy_load_clear")["cleared"]["was"])

    def confirmed(self, ptt="rts"):
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt=ptt)
        self.s.check_ptt_line(self.s.markers(), ptt)

    def test_the_ptt_line_clear_removes_the_step_for_both_lines_and_nothing_else(self):
        self.confirmed("rts")
        self.marker(gale_key.ON_AIR_NAME)
        self.assertTrue(self.ask("dummy_load")["ok"])
        rep = self.ask("ptt_line_clear")
        self.assertEqual((rep["ok"], rep["cleared"]["name"], rep["cleared"]["was"]),
                         (True, gale_key.PTT_CONFIRMED_NAME, True))
        self.assertEqual(self.keylog()[-1]["event"], "ptt-cleared")
        self.assertEqual(sorted(n for n in os.listdir(self.state) if n.isupper()),
                         [gale_key.INTERLOCK_NAME, gale_key.ON_AIR_NAME])
        for line in ("rts", "dtr"):
            with self.subTest(line), self.assertRaises(gale_key.Interlock):
                self.s.check_ptt_line(self.s.markers(), line)

    def test_the_ptt_line_clear_removes_a_step_of_the_line_that_is_not_in_use(self):
        """A changed line and back: the step of the other line must not count again."""
        self.confirmed("dtr")  # the keying file is on rts
        self.assertTrue(self.ask("ptt_line_clear")["cleared"]["was"])
        with self.assertRaises(gale_key.Interlock):
            self.s.check_ptt_line(self.s.markers(), "dtr")

    def test_the_ptt_line_clear_with_no_step_recorded(self):
        rep = self.ask("ptt_line_clear")
        self.assertEqual((rep["ok"], rep["cleared"]["was"]), (True, False))

    def test_a_ptt_line_clear_that_fails_says_so(self):
        self.confirmed()
        with unittest.mock.patch.object(gale_key.os, "unlink", side_effect=PermissionError(13, "Permission denied")):
            rep = self.ask("ptt_line_clear")
        self.assertFalse(rep["ok"], rep)
        self.assertIn("Permission denied", rep["reason"])
        self.s.check_ptt_line(self.s.markers(), "rts")

    def test_the_ptt_line_clear_takes_no_other_use(self):
        self.confirmed()
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_PEER_CGROUP": CONTROLLER_CGROUP}):
            self.assertIn("approvals come from gale-key.service only", self.ask("ptt_line_clear")["reason"])
        for step in ("ptt_line_clearx", "PTT_LINE_CLEAR", "clear", "on_air_clear", "PTT_CONFIRMED"):
            self.assertIn("one request", self.ask(step)["reason"])
        self.assertIn("one request",
                      self.a.handle({"cmd": "remove", "step": "ptt_line_clear"}, os.getpid())["reason"])
        self.s.check_ptt_line(self.s.markers(), "rts")

    def test_ptt_line_checks_the_key_log_itself(self):
        self.assertIn("no bench key", self.ask("ptt_line")["reason"])
        self.line("bench", exit=4)
        self.assertIn("did not end cleanly", self.ask("ptt_line")["reason"])
        self.line("bench", by="someone")  # not the service's line
        self.assertIn("did not end cleanly", self.ask("ptt_line")["reason"])
        self.line("bench")
        rep = self.ask("ptt_line")
        self.assertTrue(rep["ok"], rep)
        kv = gale_key.read_marker(os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME))
        self.assertEqual((kv["ptt"], kv["attested"], kv["marker"]), ("rts", "agent", gale_key.PTT_CONFIRMED_NAME))
        self.assertTrue(self.s.marker_ok(kv, gale_key.PTT_CONFIRMED_NAME, "rts"))

    def test_on_air_checks_the_markers_and_the_key_log_itself(self):
        self.line("first")
        self.assertIn("is not confirmed", self.ask("on_air")["reason"])
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="dtr")
        self.assertIn("is not confirmed", self.ask("on_air")["reason"])
        self.marker(gale_key.PTT_CONFIRMED_NAME, ptt="rts")
        self.line("air")
        self.assertIn("not a first on-air key", self.ask("on_air")["reason"])
        self.line("first", exit=4, unkey="sent")
        self.assertIn("did not end cleanly", self.ask("on_air")["reason"])
        self.line("first", age_s=400)
        self.assertIn("over 5 min ago", self.ask("on_air")["reason"])
        self.line("first")
        rep = self.ask("on_air")
        self.assertTrue(rep["ok"], rep)
        self.s.check_on_air(self.s.markers())  # the very check an on-air key makes
        self.assertIn("already recorded", self.ask("on_air")["reason"])


class FakeCore:
    """The core's local API, status only: one JSON line in, one out, from a dict a test changes."""

    def __init__(self, fx):
        self.fx = fx
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.stop = False
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def run(self):
        self.srv.settimeout(0.2)
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            try:
                c.settimeout(1.0)
                c.recv(4096)
                if self.fx.core is not None:
                    c.sendall(json.dumps(self.fx.core).encode() + b"\n")
            except OSError:
                pass
            c.close()

    def close(self):
        self.stop = True
        self.t.join(2)
        self.srv.close()


class FakeRx:
    """The station controller's control socket, the radio request only (gale_key.RX_REQUEST,
    docs/station-controller.md, `radio`). By default it reports the radio tuned to the channel the
    test is keying (fx.rx_channel, a row of fx.chans, the controller's channel table), in its
    service, under fx.rx_claim, as the controller would after tuning it for the claim; fx.rx_replies
    gives the next replies in order (None: that default), then fx.rx_reply replaces it;
    "silent" never answers. It also answers claim, tune and release in the shapes of
    feat/station-controller's gale_rx.py (req_claim, req_tune, req_release): a claim it grants is
    the one `radio` reports until it is released. fx.rx_claim_reply and fx.rx_tune_reply replace
    those answers. Every request is kept in self.requests."""

    def __init__(self, fx):
        self.fx = fx
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(fx.rx_sock)
        self.srv.listen(16)
        self.asked = 0
        self.requests = []
        self.held = None  # (claim, service, channel) granted and not yet released
        self.n = 0
        self.stop = False
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def answer(self, req):
        cmd = req.get("cmd")
        if cmd == "claim":
            r = getattr(self.fx, "rx_claim_reply", None)
            if r is not None:
                return r
            self.n += 1
            cid = f"C-root{self.n}"
            self.held = (cid, req.get("service"), req.get("channel"))
            return {"ok": True, "claim": cid, "granted": True, "radio": "ft897d", "linked": []}
        if cmd == "tune":
            r = getattr(self.fx, "rx_tune_reply", None)
            if r is not None:
                return r
            if self.held is None or req.get("claim") != self.held[0]:
                return {"ok": False, "reason": "tune needs a claim"}
            self.fx.rx_channel = req.get("channel")
            return {"ok": True, "channel": req.get("channel"), "service": req.get("service")}
        if cmd == "release":
            if self.held is not None and req.get("claim") == self.held[0]:
                self.held = None
                return {"ok": True, "released": True}
            return {"ok": False, "reason": f"claim {req.get('claim')} is not held"}
        assert req == gale_key.RX_REQUEST, req
        self.asked += 1
        return self.reply()

    def cmds(self):
        return [r.get("cmd") for r in self.requests]

    def reply(self):
        if self.fx.rx_replies:
            r = self.fx.rx_replies.pop(0)
            if r is not None:
                return r
        elif self.fx.rx_reply is not None:
            return self.fx.rx_reply
        for (svc, label), (hz, mode) in self.fx.chans.items():
            if label == self.fx.rx_channel:
                return {"ok": True, "dial_hz": hz, "mode": mode, "radio": "ft897d", "channel": label,
                        "service": svc, "claim": self.held[0] if self.held else self.fx.rx_claim}
        # No row of its table is the channel: the radio is somewhere the controller put it for no channel.
        return {"ok": True, "dial_hz": 14_100_000, "mode": "DIG", "radio": "ft897d", "channel": None,
                "service": None, "claim": self.held[0] if self.held else self.fx.rx_claim}

    def run(self):
        self.srv.settimeout(0.2)
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            try:
                c.settimeout(3.0)
                req = json.loads(c.recv(4096).split(b"\n", 1)[0])
                self.requests.append(req)
                r = self.answer(req)
                if r == "silent":
                    time.sleep(gale_key.RX_TIMEOUT_S + 1.0)
                else:
                    c.sendall(json.dumps(r).encode() + b"\n")
            except (OSError, ValueError, AssertionError):
                pass
            c.close()

    def close(self):
        self.stop = True
        self.t.join(3)
        self.srv.close()


class Service(Fixture):
    """The service as a process, under the device guard, against the fakes."""

    def setUp(self):
        super().setUp()
        self.fake_core = FakeCore(self)
        self.addCleanup(self.fake_core.close)
        self.core_port = self.fake_core.port
        self.fake_rx = FakeRx(self)
        self.addCleanup(self.fake_rx.close)
        real_ask = gale_key.ask

        def ask(sock_path, req, timeout):  # the channel a test asks for is the one the controller reports
            if isinstance(req, dict) and req.get("channel"):
                self.rx_channel = req["channel"]
            return real_ask(sock_path, req, timeout)
        p = unittest.mock.patch.object(gale_key, "ask", ask)
        p.start()
        self.addCleanup(p.stop)
        self.write_conf()

    def start(self, **env):
        if self.radio is None:
            self.radio = FakeFT897()
            self.write_conf()
        e = dict(os.environ, GALE_KEY_APLAY=self.aplay, GALE_KEY_ASOUND=self.asound, FAKE_APLAY_LOG=self.aplay_log,
                 TEST_FAKE_HOSTNAME=HOST, GALE_KEY_TEST_CONFIRM_MIN_S="0", GUARD_WATCH=self.radio.path)
        e.update({k: str(v) for k, v in env.items()})
        self.svc = subprocess.Popen([sys.executable, "-I", self.guard, self.guard_log, TOOL, "--serve", "--conf",
                                     self.conf, "--test-fakes"], env=e, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        end = time.time() + 15
        while time.time() < end and not os.path.exists(self.sock):
            self.assertIsNone(self.svc.poll(), self.svc.stderr.read().decode() if self.svc.poll() is not None else "")
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.sock))

    def stop_service(self):
        self.svc.send_signal(signal.SIGTERM)
        self.assertEqual(self.svc.wait(timeout=10), 0)

    def client(self, *args, stdin="", **env):
        if "--channel" in args:
            self.rx_channel = args[list(args).index("--channel") + 1]
        e = dict(os.environ, TEST_FAKE_HOSTNAME=HOST)
        e.update({k: str(v) for k, v in env.items()})
        r = subprocess.run([sys.executable, "-I", self.guard, self.guard_log, TOOL, "--socket", self.sock,
                            "--unkey-socket", self.usock, "--conf", self.conf, "--test-fakes"] + list(args),
                           input=stdin, capture_output=True, text=True, timeout=120, env=e)
        lines = r.stdout.strip().splitlines()
        return r.returncode, (json.loads(lines[-1]) if lines else None), r.stderr

    def start_approver(self):
        """The root approver as a process, its peer check against gale-key's unit: under --test-fakes
        every peer stands in as a process of that unit (KEYER_CGROUP), and the test uid for root."""
        e = dict(os.environ, TEST_FAKE_HOSTNAME=HOST, GALE_KEY_TEST_PEER_CGROUP=KEYER_CGROUP,
                 GALE_KEY_TEST_KEYER_CGROUP=KEYER_PATH)
        self.approver = subprocess.Popen([sys.executable, "-I", self.guard, self.guard_log, TOOL, "--approver",
                                          "--conf", self.conf, "--test-fakes"], env=e, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)

        def stop():
            if self.approver.poll() is None:
                self.approver.send_signal(signal.SIGTERM)
                self.approver.wait(timeout=10)
        self.addCleanup(stop)
        end = time.time() + 15
        while time.time() < end and not os.path.exists(self.asock):
            self.assertIsNone(self.approver.poll(), self.approver.stderr.read().decode()
                              if self.approver.poll() is not None else "")
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.asock))
        self.assertEqual(stat.S_IMODE(os.stat(self.asock).st_mode), 0o660)

    def ctl(self, req, timeout=30):
        """A request on the key socket as the station controller sends it (every peer is the
        controller here, by GALE_KEY_TEST_PEER_CGROUP)."""
        if req.get("channel"):
            self.rx_channel = req["channel"]
        return gale_key.ask(self.sock, req, timeout)

    def act(self, step, phrase):
        """A step that keys nothing: its prepare, then its act with the typed answer."""
        prep = self.ctl({"cmd": "prepare", "kind": "step:" + step})
        if not prep or not prep.get("ok"):
            return prep
        self.assertEqual(prep["confirm"]["step"], step)
        return self.ctl({"cmd": "step", "step": step, "token": prep["token"], "phrase": phrase})

    def step_key(self, kind="bench", phrase=None, channel="TEST2B", tone_s=0.5):
        """A step that keys, as the controller orders it once it has claimed and tuned the radio:
        prepare under the claim, then the key with the token and the typed answer."""
        req = {"kind": kind, "service": "amateur", "channel": channel, "tone": 1000, "tone_s": tone_s,
               "control": "local", "final": True, "claim": CLAIM}
        prep = self.ctl(dict(req, cmd="prepare"))
        if not prep or not prep.get("ok"):
            return prep
        phrase = phrase if phrase is not None else prep["confirm"]["phrase"]
        return self.ctl(dict(req, cmd="key", token=prep["token"], confirm=phrase), 120)

    def key(self, *extra, wav=None, stdin="y\n"):
        return self.client("--wav", wav or self.wav, "--service", "amateur", "--channel", "TEST1A", "--claim", CLAIM,
                           *extra, stdin=stdin)

    def radio_opened(self):
        """True when the service (or anything under the guard) opened the CAT pty (GUARD_WATCH)."""
        return bool([r for r in self.jsonl(self.guard_log) if "watched" in r])

    def assert_lines_low(self):
        last = self.ptt_log()[-1]
        self.assertEqual((last["rts"], last["dtr"]), (0, 0), self.ptt_log()[-4:])

    def assert_dtr_never_after_open(self):
        self.assertFalse([r for r in self.ptt_log()[1:] if r["dtr"]], "DTR was asserted")

    def test_status_names_why_not_ready_without_values(self):
        self.start()
        code, st, err = self.client("--status")
        self.assertEqual(code, 0, err)
        self.assertEqual(st["ptt_port"], "held")
        self.assertEqual(st["lines"], {"rts": False, "dtr": False})
        self.assertFalse(st["ready"])
        self.assertTrue(any("not confirmed on the bench" in w for w in st["why_not"]))
        self.assertTrue(any("the first on-air step" in w for w in st["why_not"]))
        self.assertIs(st["emcon"], False)
        self.assertEqual(st["interlock"]["dummy_load"]["ok"], False)  # over the socket too
        text = json.dumps(st)
        self.assertNotIn(CALL, text)
        self.assertNotIn(str(AUTO_FREQ), text)

    def test_the_root_cli_steps_are_retired(self):
        """--bench, --confirm-dummy-load, --confirm-ptt-line and --first-on-air refuse at once, as
        root and from a terminal too: nothing is asked of the service or the controller, and no
        marker is written."""
        self.start()
        for step, where in ((["--confirm-dummy-load"], "operator kiosk"), (["--confirm-ptt-line"], "engineering kiosk"),
                            (["--bench", "--tone", "1000"], "engineering kiosk"),
                            (["--dummy-load", "--tone", "1000"], "engineering kiosk"),
                            (["--first-on-air", "--tone", "1000", "--service", "amateur", "--channel", "TEST2B"],
                             "operator kiosk")):
            code, rep, err = self.client(*step, stdin="DUMMY LOAD\nIT KEYED\nON AIR\ny\n")
            self.assertEqual(code, 2, (step, rep))
            self.assertIn("retired", rep["reason"])
            self.assertIn(where, rep["reason"])
        for n in (gale_key.INTERLOCK_NAME, gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME):
            self.assertFalse(os.path.exists(os.path.join(self.state, n)))
        self.assertEqual(self.fake_rx.requests, [])

    def test_the_steps_from_the_controller_then_air(self):
        """The four steps on the screen, as the controller carries them from the core: dummy load,
        bench, confirm PTT, first on air; each marker written by the root approver, attested by an
        agent; then an on-air key. Into the fakes: nothing real keys."""
        self.start()
        self.start_approver()
        st = self.ctl({"cmd": "steps"})
        self.assertEqual((st["next"], st["dummy_load"]["ok"], st["ptt"]), ("dummy_load", False, "rts"), st)
        rep = self.step_key()
        self.assertEqual(rep["exit"], 3, rep)  # no dummy-load interlock yet
        rep = self.act("dummy_load", "dummy load")
        self.assertEqual(rep["exit"], 2, rep)
        self.assertIn("typed answer", rep["reason"])
        self.assertFalse(os.path.exists(os.path.join(self.state, gale_key.INTERLOCK_NAME)))
        rep = self.act("dummy_load", "DUMMY LOAD")
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["marker"]["name"], gale_key.INTERLOCK_NAME)
        il = gale_key.read_kv(os.path.join(self.state, gale_key.INTERLOCK_NAME))
        self.assertEqual((il["attested"], il["by"], il["host"]), ("agent", "kiosk step", HOST))
        st = self.ctl({"cmd": "steps"})
        self.assertEqual((st["next"], st["dummy_load"]["ok"], st["dummy_load"]["attested"]), ("bench", True, "agent"))
        self.assertIsNone(st["dummy_load"]["left_s"])
        self.assertEqual(il["antenna"], self.antenna())
        rep = self.act("ptt_line", "IT KEYED")
        self.assertEqual(rep["exit"], 3, rep)
        self.assertIn("no bench key", rep["reason"])
        rep = self.step_key(phrase="n")
        self.assertEqual(rep["exit"], 2, rep)
        self.assertIn("typed answer", rep["reason"])
        rep = self.step_key()
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual((rep["kind"], rep["ptt"], rep["keyed"], rep["unkey"]), ("bench", "rts", True, "sent"))
        self.assertEqual(self.radio.ops(), [])  # line PTT: CAT is gale-rx's, gale-key sends it nothing
        self.assert_lines_low()
        self.assert_dtr_never_after_open()
        st = self.ctl({"cmd": "steps"})
        self.assertEqual((st["next"], st["bench"]["result"], st["bench"]["channel"]), ("ptt_line", "keyed", "TEST2B"))
        code, rep, err = self.key()
        self.assertEqual(code, 3, rep)  # not confirmed on the bench
        rep = self.act("ptt_line", "IT KEYED")
        self.assertTrue(rep["ok"], rep)
        ptt = gale_key.read_kv(os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME))
        self.assertEqual((ptt["ptt"], ptt["attested"]), ("rts", "agent"))
        self.assertEqual(self.ctl({"cmd": "steps"})["next"], "first_on_air")
        code, rep, err = self.key()
        self.assertEqual(code, 3, rep)
        self.assertIn("first on-air key is not recorded", rep["reason"])
        rep = self.step_key("first", phrase="on air")
        self.assertEqual(rep["exit"], 2, rep)
        self.assertFalse(os.path.exists(os.path.join(self.state, gale_key.ON_AIR_NAME)))
        rep = self.step_key("first")
        self.assertEqual(rep["exit"], 0, rep)
        self.assertTrue(rep["id_sent"])
        self.assertEqual(rep["marker"]["name"], gale_key.ON_AIR_NAME, rep)
        air = gale_key.read_kv(os.path.join(self.state, gale_key.ON_AIR_NAME))
        self.assertEqual((air["ptt"], air["attested"]), ("rts", "agent"))
        st = self.ctl({"cmd": "steps"})
        self.assertIsNone(st["next"])
        self.assertEqual(st["first_on_air"]["attested"], "agent")
        rep = self.step_key("first")
        self.assertIn("already recorded", rep["reason"])
        code, rep, err = self.key()
        self.assertEqual(code, 0, (rep, err))
        self.assertTrue(rep["id_sent"])  # the next key has no known length
        self.assertNotIn(0x08, self.radio.ops())
        self.assert_lines_low()
        self.assertEqual(self.events().count("key-up"), 3)
        text = open(os.path.join(self.state, gale_key.LOG_NAME)).read() + json.dumps(st)
        self.assertNotIn(str(AUTO_FREQ), text)
        self.assertNotIn(str(DATA_FREQ), text)
        self.assertNotIn(CALL, text)
        by = {r["event"]: r["by"] for r in self.keylog()}
        self.assertEqual((by["interlock-written"], by["ptt-confirmed"], by["on-air-enabled"]),
                         ("gale-key-approver",) * 3)

    def test_after_the_ptt_line_clear_no_air_key_also_after_a_restart_and_a_changed_line(self):
        self.enable_air()
        self.start()
        self.start_approver()
        self.assertEqual(self.key()[0], 0)
        rep = self.act("ptt_line_clear", "CLEAR")
        self.assertEqual(rep, {"ok": True, "exit": 0, "step": "ptt_line_clear"})

        def refused():
            code, rep, err = self.key()
            self.assertEqual(code, 3, (rep, err))
            self.assertIn("has not been confirmed", rep["reason"])
            st = self.ctl({"cmd": "steps"})
            self.assertEqual((st["ptt_line"]["ok"], st["ptt_line"]["written"]), (False, None), st)
        refused()
        self.stop_service()
        self.start()
        refused()
        self.keying(ptt_line="DTR")
        refused()
        self.keying(ptt_line="RTS")
        refused()
        self.assertEqual(self.events().count("key-up"), 1)

    def test_without_the_approver_a_ptt_line_clear_fails(self):
        self.enable_air()
        self.start()
        rep = self.act("ptt_line_clear", "CLEAR")
        self.assertEqual(rep["exit"], 1, rep)
        self.assertIn("approver", rep["reason"])
        self.assertTrue(os.path.exists(os.path.join(self.state, gale_key.PTT_CONFIRMED_NAME)))

    def test_without_the_approver_a_step_writes_nothing(self):
        self.start()
        rep = self.act("dummy_load", "DUMMY LOAD")
        self.assertEqual(rep["exit"], 1, rep)
        self.assertIn("approver", rep["reason"])
        self.assertFalse(os.path.exists(os.path.join(self.state, gale_key.INTERLOCK_NAME)))

    def test_forged_bench_line_outside_the_state_dir_confirms_nothing(self):
        self.start()
        forged = os.path.join(self.local, "tx")
        os.makedirs(forged)
        with open(os.path.join(forged, gale_key.LOG_NAME), "w") as f:
            f.write(json.dumps({"utc": gale_key.utc_text(), "event": "key-down", "kind": "bench", "ptt": "rts",
                                "exit": 0, "unkey": "sent", "by": "gale-key"}) + "\n")
        rep = self.act("ptt_line", "IT KEYED")
        self.assertEqual(rep["exit"], 3, rep)
        self.assertIn("no bench key", rep["reason"])

    def test_the_id_lengthens_the_key(self):
        self.enable_air()
        self.start()
        code, rep, err = self.key("--final")
        self.assertEqual(code, 0, (rep, err))
        sid = fixture_table("amateur")["keying"]["station_id"]
        self.assertAlmostEqual(rep["seconds"], 0.5 + sid["gap_s"] + gale_key.morse_seconds(CALL, sid["wpm"]) + 0.2,
                               delta=0.05)

    def test_dtr_line(self):
        self.keying(ptt_line="DTR")
        self.enable_air("dtr")
        self.start()
        code, rep, err = self.key()
        self.assertEqual(code, 0, (rep, err))
        self.assertIn(("assert-dtr", 0, 1), [(r["ev"], r["rts"], r["dtr"]) for r in self.ptt_log()])
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"]], "RTS was asserted")
        self.assert_lines_low()

    def test_cat_ptt_in_the_keying_file_is_refused(self):
        self.keying(cat_ptt=True)
        self.enable_air()
        self.start()
        code, rep, err = self.key()
        self.assertEqual(code, 2, (rep, err))
        self.assertIn("CAT PTT, which is retired", rep["reason"])
        self.assertEqual(self.radio.ops(), [])
        self.assertFalse(self.radio_opened())
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"] or r["dtr"]], "a line was asserted")

    def test_cat_ptt_on_in_the_host_file_refuses_to_start(self):
        self.radio = FakeFT897()
        self.write_conf(cat_ptt="on")
        e = dict(os.environ, TEST_FAKE_HOSTNAME=HOST)
        r = subprocess.run([sys.executable, "-I", self.guard, self.guard_log, TOOL, "--serve", "--conf", self.conf,
                            "--test-fakes"], env=e, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, gale_key.EXIT_REFUSED, r.stderr)
        self.assertIn("cat-ptt is on, and CAT PTT is retired", r.stderr)
        self.assertFalse(os.path.exists(self.sock))
        self.assertEqual(self.ptt_log(), [])  # not started: the PTT port was never opened
        self.assertEqual(self.radio.ops(), [])

    # -- no root exception: a step's order comes from the controller only --
    OUTSIDE = "0::/user.slice/user-1000.slice/session-2.scope\n"

    def test_a_root_peer_outside_the_controller_starts_no_step(self):
        self.interlock()
        self.start(GALE_KEY_TEST_PEER_CGROUP=self.OUTSIDE)  # the test uid stands for root (GALE_KEY_TEST_ROOT_UID)
        for req in ({"cmd": "prepare", "kind": "bench", "service": "amateur", "channel": "TEST2B", "tone": 1000},
                    {"cmd": "prepare", "kind": "first", "service": "amateur", "channel": "TEST2B", "tone": 1000},
                    {"cmd": "prepare", "kind": "step:dummy_load"},
                    {"cmd": "step", "step": "dummy_load", "token": "0" * 32, "phrase": "DUMMY LOAD"}):
            rep = gale_key.ask(self.sock, req, 30)
            self.assertIn("orders come from the station controller only", rep["reason"], req)
        self.assertEqual(self.fake_rx.cmds(), [])
        self.assertNotIn("key-up", self.events())

    # -- lean SIS: the controller's token-less operator air order (#18 D11, D13) --
    def sis_order(self, **kw):
        o = {"cmd": "key", "kind": "air", "control": "local", "final": True, "wav": self.wav, "service": "amateur",
             "channel": "TEST1A", "claim": CLAIM}
        o.update(kw)
        return hashed(o)

    def test_long_audio_plays_in_full(self):
        self.put_table(shipped_table("amateur"))
        self.enable_air()
        self.radio = FakeFT897()
        self.rx_channel = "TEST1A"
        self.start()
        for seconds in (34, 121):
            write_wav(self.wav, seconds)
            rep = gale_key.ask(self.sock, self.sis_order(), seconds + 60)
            self.assertEqual(rep["exit"], 0, rep)
            self.assertTrue(rep["keyed"])

    def test_a_player_that_ends_much_too_early_is_a_fault_of_the_sound_card(self):
        """A sound card that plays too fast ends the player before the audio can have left it. One that ends up to
        KEY_MARGIN_S early, or at any later time, is "played"."""
        self.enable_air()
        self.rx_channel = "TEST1A"
        write_wav(self.wav, 5.0)
        self.start(FAKE_APLAY_SLEEP=2.1)
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual((rep["exit"], rep["ok"], rep["unkey"]), (4, False, "sent"), rep)
        self.assertIn("the sound card FAKECARD played too fast", rep["reason"])
        self.assertNotIn("played_end", rep)
        down = [r for r in self.keylog() if r["event"] == "key-down"][-1]
        self.assertFalse(gale_key.ended_clean(down), down)
        self.assert_lines_low()
        self.stop_service()
        self.start(FAKE_APLAY_SLEEP=rep["seconds"] - 0.6)
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual((rep["exit"], rep["ok"]), (0, True), rep)

    def test_a_tokenless_controller_order_keys(self):
        """feat/sis-server's keyer_order for an operator send: no token, no prepare."""
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        t0 = time.time()
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        t1 = time.time()
        self.assertEqual(rep["exit"], 0, rep)
        self.assertTrue(rep["keyed"])
        self.assertTrue(rep["id_sent"])  # final: the ID goes
        # played_end: the player's start plus what it played, so never later than the audio's end (the station
        # controller's ALE timing, docs/ale-link.md "The reply's start"): its start lies within the order.
        self.assertIsInstance(rep["played_end"], float)
        self.assertLessEqual(t0, rep["played_end"] - rep["seconds"] + 0.001)
        self.assertLessEqual(rep["played_end"] - rep["seconds"], t1)
        # ptt_on: just after PTT on read back high; the player starts the lead (PTT_SETTLE_S) after it, counted from
        # there and not from after the key-up line's fsync (docs/test-procedure.md, "The PTT lead")
        self.assertEqual(rep["lead_set_ms"], 50)
        self.assertLessEqual(t0, rep["ptt_on"])
        lead = rep["played_end"] - rep["seconds"] - rep["ptt_on"]
        self.assertGreaterEqual(lead, gale_key.PTT_SETTLE_S - 0.001, rep)
        self.assertLess(lead, gale_key.PTT_SETTLE_S + 0.03, rep)
        self.assertEqual(self.fake_rx.asked, 2)  # the channel for the gates, then the check before PTT
        up = [r for r in self.keylog() if r["event"] == "key-up"][0]
        self.assertEqual((up["service"], up["channel"], up["claim"], up["control"]), ("amateur", "TEST1A", CLAIM,
                                                                                         "local"))
        self.assert_lines_low()

    # -- the step times (issue #98): every key carries the ms of each step, in the record written anyway --
    PRE_PTT_STEPS = ("handle", "gates", "gates_controller", "wav_read", "checks", "card", "wav_write", "controller",
                     "watchdog", "keylog_writer", "ptt_ready", "recheck_keying", "recheck_core", "recheck_call",
                     "proc_checks", "ptt_on")

    def test_blocked_key_up_sync_does_not_stall_audio(self):
        self.enable_air()
        self.start(GUARD_KEYLOG_FSYNC=os.path.join(self.state, gale_key.LOG_NAME))
        self.rx_channel = "TEST1A"
        for _ in range(2):
            rep = gale_key.ask(self.sock, self.sis_order(), 60)
            self.assertEqual(rep["exit"], 0, rep)
            os.unlink(self.aplay_log)
        syncs = [r for r in self.jsonl(self.guard_log) if "keylog_sync_pid" in r]
        self.assertEqual(len(syncs), 2, syncs)
        self.assertNotEqual(syncs[0]["keylog_sync_pid"], self.svc.pid)
        self.assertEqual(syncs[0]["keylog_sync_pid"], syncs[1]["keylog_sync_pid"])
        self.assertTrue(all(r["player_started"] for r in syncs), syncs)
        self.assertEqual(self.events().count("key-up"), 2, "the writer persisted both key-up lines")
        self.assert_lines_low()

    def test_the_key_path_makes_no_disk_sync_between_the_order_and_ptt_on(self):
        # Issue #99: a 4 KB fsync held 1.4 s inside a writeback burst on Gangleri. The keying process makes no
        # fsync, fdatasync or sync from the order to PTT on; the key-up writer does the sync after.
        self.enable_air()
        self.start(GUARD_SYNC_TRACE="1")
        self.rx_channel = "TEST1A"
        for _ in range(2):
            n_ptt = len(self.ptt_log())
            t_order = time.time()
            rep = gale_key.ask(self.sock, self.sis_order(), 60)
            self.assertEqual(rep["exit"], 0, rep)
            os.unlink(self.aplay_log)
            on = [r["t"] for r in self.ptt_log()[n_ptt:] if str(r.get("ev", "")).startswith("assert-")]
            self.assertEqual(len(on), 1, self.ptt_log()[n_ptt:])
            before = [r for r in self.jsonl(self.guard_log)
                      if "sync" in r and r["pid"] == self.svc.pid and t_order <= r["t"] <= on[0]]
            self.assertEqual(before, [], "the keying process synced to disk before PTT on")
        self.assert_lines_low()

    def test_a_key_records_each_steps_time(self):
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        t0 = time.monotonic()
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        took_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(rep["exit"], 0, rep)
        up = [r for r in self.keylog() if r["event"] == "key-up"][0]
        down = [r for r in self.keylog() if r["event"] == "key-down"][0]
        self.assertEqual(set(up["t_ms"]), set(self.PRE_PTT_STEPS), up)
        for k, v in up["t_ms"].items():
            self.assertIsInstance(v, float, k)
            self.assertGreaterEqual(v, 0.0, k)
        # the total runs from the order's connection to PTT on: the steps but gates_controller (inside gates) add up
        parts = sum(v for k, v in up["t_ms"].items() if k != "gates_controller")
        self.assertAlmostEqual(up["t_total_ms"], parts, delta=0.1 * len(up["t_ms"]))
        self.assertLessEqual(up["t_ms"]["gates_controller"], up["t_ms"]["gates"] + 0.1)
        self.assertLess(up["t_total_ms"], took_ms)
        # after PTT on: queuing the key-up record, the lead, the player's start, in the key-down record
        self.assertEqual(set(down["t_post_ms"]), {"keyup_queue", "lead", "player_start"}, down)
        self.assertGreaterEqual(down["t_post_ms"]["keyup_queue"] + down["t_post_ms"]["lead"],
                                gale_key.PTT_SETTLE_S * 1000.0 - 1.0)
        self.assertNotIn("t_ms", down)
        self.assertNotIn("t_post_ms", up)

    def test_a_refusal_records_the_steps_it_took(self):
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        self.rx_replies = [None, "silent"]  # the check before PTT gets no answer
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        r = [r for r in self.keylog() if r["event"] == "refused"][-1]
        self.assertEqual(list(r["t_ms"])[-1], "controller", r)
        self.assertGreaterEqual(r["t_ms"]["controller"], gale_key.RX_TIMEOUT_S * 1000.0 * 0.9, r)
        self.assertNotIn("watchdog", r["t_ms"])

    def test_t1_payload_gain_at_the_player(self):
        import numpy as np
        from rt_stand import AIR_APLAY

        with open(self.aplay, "w") as f:
            f.write(AIR_APLAY)
        spool = os.path.join(self.d, "air")
        os.mkdir(spool)
        self.enable_air()
        capture = os.path.join(self.d, "played-sis.wav")
        self.start(RT_AIR_SPOOL=spool, RT_PLAYED_SIS=capture)
        self.rx_channel = "TEST1A"
        self.wav = os.path.join(self.d, "sis-test.wav")
        write_wav(self.wav, 0.5, amp=16422)  # gale-tx's -6 dBFS
        order = self.sis_order(gain_db=-4)
        rep = gale_key.ask(self.sock, order, 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(wav_sha(self.wav), order["wav_sha256"])
        self.assertEqual(wav_sha(capture), wav_sha(os.path.join(spool, os.listdir(spool)[0])))
        rate, played = gale_key.load_wav(capture)
        self.assertEqual(rate, 48000)
        self.assertEqual(rep["payload_s"], 0.5)
        self.assertAlmostEqual(gale_key.peak_dbfs(played), -10, delta=0.05)
        original = gale_key.to_out_rate(*gale_key.load_wav(self.wav))
        np.testing.assert_array_equal(played[:len(original)], np.rint(original * 10 ** (-4 / 20)))
        for bad in (1, True, "0", -100):
            self.assertEqual(gale_key.ask(self.sock, self.sis_order(gain_db=bad), 60)["exit"], gale_key.EXIT_REFUSED)

    def test_the_keyed_copy_is_written_in_keyed_dir_and_removed(self):
        """Outgoing audio in RAM (issue #98): the 48 kHz copy the player plays is written in keyed-dir (on the stations
        the RAM outbox's keyed/), never in the state directory, and is gone after the key."""
        ram = os.path.join(self.d, "ram-tx", "keyed")
        self.radio = FakeFT897()
        self.write_conf(keyed_dir=ram)
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual(rep["exit"], 0, rep)
        played = [r["args"][-1] for r in self.aplay_records() if "args" in r]
        self.assertEqual(len(played), 1)
        self.assertEqual(os.path.dirname(played[0]), ram)
        self.assertEqual(os.listdir(ram), [])  # removed after the key
        self.assertEqual(os.stat(ram).st_mode & 0o777, 0o700)
        self.assertFalse(os.path.exists(os.path.join(self.state, "keyed")))

    def start_up_order(self, **env):
        """One controller order keyed with the fake aplay showing its substream's start (FAKE_APLAY_PCM); its reply
        and the fake's trigger record."""
        pcm = os.path.join(self.asound, "FAKECARD", "pcm0p", "sub0")
        os.makedirs(pcm)
        self.enable_air()
        self.start(FAKE_APLAY_PCM=os.path.join(pcm, "status"), FAKE_APLAY_START_S="0.08", **env)
        self.rx_channel = "TEST1A"
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertIn("played_end", rep)
        return rep, [r for r in self.aplay_records() if "trigger" in r][-1]

    def check_start_up(self, rep, rec):
        # start_up_s: from gale-key's clock read before the player to ALSA's trigger_time of the substream the player
        # owns (docs/ale-link.md, "The reply's start", tx_start): the fake's 80 ms lie inside it.
        self.assertIsInstance(rep.get("start_up_s"), float, rep)
        self.assertGreaterEqual(rep["start_up_s"], 0.08, rep)
        self.assertAlmostEqual(rep["played_end"] - rep["seconds"] + rep["start_up_s"], rec["trigger_wall"], delta=0.01)

    def test_the_players_start_up_on_the_monotonic_clock(self):
        self.check_start_up(*self.start_up_order(FAKE_APLAY_TSTAMP="monotonic"))

    def test_the_players_start_up_on_the_wall_clock(self):
        self.check_start_up(*self.start_up_order(FAKE_APLAY_TSTAMP="wall"))

    def test_the_key_comes_up_at_the_audios_end_not_when_the_player_exits(self):
        """The player drains its sound card after the last sample (about 100 ms on the station): the key must come
        up when the audio ends at the card, the card's start plus the WAV's seconds (MIL-STD-188-141B 5.3.5.2,
        release time), not when the player exits. The fake player stays 12 s, past the audio."""
        rep, rec = self.start_up_order(FAKE_APLAY_TSTAMP="monotonic", FAKE_APLAY_SLEEP="12")
        down = [r for r in self.keylog() if r["event"] == "key-down"][0]
        self.assertEqual(down["exit"], 0, down)
        self.assertEqual(down["reason"], "played", down)
        self.assertEqual(down["unkey"], "sent", down)
        # Not before the last sample left the card, and not long after it.
        self.assertGreaterEqual(down["unkey_after_audio_s"], 0.0, down)
        self.assertLess(down["unkey_after_audio_s"], 0.15, down)
        self.assertGreaterEqual(down["keyed_s"], rep["seconds"] + rep["start_up_s"], down)
        self.assertLess(down["keyed_s"], rep["seconds"] + rep["start_up_s"] + 0.5, "the key waited for the player")

    def test_another_processs_stream_is_not_the_players_start(self):
        rep, _ = self.start_up_order(FAKE_APLAY_OWNER="1")
        self.assertNotIn("start_up_s", rep)

    def test_a_channel_the_core_holds_by_label_alone_keys_from_the_controller(self):
        """The core keeps channel labels only: a channel added there by label has no dial. The
        controller's channel table has the row, its radio report supplies label, service and dial,
        and the controller's order keys on it. The labels-only plan under the retired channel-plan
        key is never read."""
        plan = os.path.join(self.d, "labels.channels")
        with open(plan, "w") as f:
            f.write("PNA CHANNEL PLAN 1\nTESTLB\n")
        self.radio = FakeFT897()  # start() keeps a host file written after the fake radio
        self.write_conf(channel_plan=plan)
        self.add_channel("TESTLB", AUTO_FREQ, "amateur")
        self.enable_air()
        self.start()
        self.rx_channel = "TESTLB"
        rep = gale_key.ask(self.sock, self.sis_order(channel="TESTLB"), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertTrue(rep["keyed"])
        self.assertEqual(self.fake_rx.asked, 2)
        up = [r for r in self.keylog() if r["event"] == "key-up"][0]
        self.assertEqual((up["service"], up["channel"], up["claim"]), ("amateur", "TESTLB", CLAIM))
        self.assertNotIn(str(AUTO_FREQ), json.dumps(self.keylog()))  # no frequency in the key log
        st = gale_key.ask(self.sock, {"cmd": "status"}, 10)
        self.assertIn("channel-plan", st["retired_host_keys"])
        self.assertNotIn("channels", st)
        self.assert_lines_low()

    def test_a_tokenless_order_from_outside_the_controller_is_refused(self):
        self.enable_air()
        self.start(GALE_KEY_TEST_PEER_CGROUP="0::/user.slice/user-1000.slice/session-2.scope\\n")
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("orders come from the station controller only", rep["reason"])
        self.assertEqual(self.fake_rx.asked, 0)
        self.assertNotIn("key-up", self.events())

    def test_a_tokenless_order_from_a_user_unit_of_the_controllers_name_is_refused(self):
        """Review 1, on the socket: `systemd-run --user --unit=gale-rx` and the token-less air key."""
        self.enable_air()
        self.start(GALE_KEY_TEST_PEER_CGROUP=SPOOF_CGROUP)
        self.rx_channel = "TEST1A"
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("orders come from the station controller only", rep["reason"])
        self.assertFalse(rep["keyed"])
        self.assertEqual(self.fake_rx.asked, 0)
        self.assertNotIn("key-up", self.events())
        self.assertEqual(self.aplay_records(), [])
        self.assert_lines_low()

    def test_with_no_control_group_found_at_start_the_controllers_order_is_refused(self):
        self.enable_air()
        self.start(GALE_KEY_TEST_CONTROLLER_CGROUP="")  # systemd named none: the unit was not running
        self.rx_channel = "TEST1A"
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("has no control group", rep["reason"])
        st = gale_key.ask(self.sock, {"cmd": "status"}, 10)
        self.assertEqual((st["controller_cgroup"], st["ready"]), ("unresolved", False))
        start = [r for r in self.keylog() if r["event"] == "service-start"][0]
        self.assertEqual(start["controller_cgroup"], "unresolved")
        self.assertNotIn("key-up", self.events())
        self.assert_lines_low()

    def test_a_wav_changed_after_the_controller_hashed_it_is_not_keyed(self):
        """Review 2, on the socket: the controller took the WAV's sha256 when it built the burst;
        other bytes at that path when the order arrives are not keyed."""
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        order = self.sis_order()
        write_wav(self.wav, 0.5, hz=1200.0)  # the same path, other audio
        self.assertNotEqual(wav_sha(self.wav), order["wav_sha256"])
        rep = gale_key.ask(self.sock, order, 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("wav_sha256", rep["reason"])
        self.assertFalse(rep["keyed"])
        self.assertEqual(rep["sha256"], wav_sha(self.wav))  # what was read, for the controller's log
        no_hash = {k: v for k, v in self.sis_order().items() if k != "wav_sha256"}
        rep = gale_key.ask(self.sock, no_hash, 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("wav_sha256", rep["reason"])
        self.assertEqual(self.fake_rx.asked, 2)  # each order's channel for the gates; no check before PTT
        self.assertNotIn("key-up", self.events())
        self.assertEqual(self.aplay_records(), [])
        self.assert_lines_low()
        rep = gale_key.ask(self.sock, self.sis_order(), 60)  # the hash of what is there now: keyed
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(rep["sha256"], wav_sha(self.wav))

    def test_a_tokenless_order_meets_the_radio_check(self):
        """A wrong claim, or the radio anywhere else, refuses the token-less order before PTT."""
        self.enable_air()
        self.start()
        self.rx_channel = "TEST1A"
        rep = gale_key.ask(self.sock, self.sis_order(claim="C-other"), 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("reports another claim", rep["reason"])
        dial = self.chans[("amateur", "TEST1A")][0]
        good = {"ok": True, "dial_hz": dial, "mode": "DIG", "channel": "TEST1A", "service": "amateur",
                "claim": CLAIM}
        for change, what in (({"dial_hz": dial + 1000}, "dial"), ({"mode": "USB"}, "mode"),
                             ({"channel": "TEST2B"}, "channel"), ({"service": "test-svc"}, "service")):
            self.rx_replies = [None, dict(good, **change)]  # the radio moved after the gates, before PTT
            rep = gale_key.ask(self.sock, self.sis_order(), 60)
            self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
            self.assertIn(f"reports another {what}", rep["reason"])
        loud = os.path.join(self.d, "loud.wav")
        write_wav(loud, 0.5, amp=32000)
        self.assertIn("dBFS", gale_key.ask(self.sock, self.sis_order(wav=loud), 60)["reason"])
        # Last: a silent fake controller holds its one thread past gale-key's timeout.
        self.rx_replies = [None, "silent"]
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertIn("the station controller isn't answering: the radio can't be checked", rep["reason"])
        time.sleep(gale_key.RX_TIMEOUT_S + 0.5)
        self.rx_reply = "silent"
        rep = gale_key.ask(self.sock, self.sis_order(), 60)
        self.assertIn("the station controller isn't answering: the channel can't be checked", rep["reason"])
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"] or r["dtr"]], "PTT asserted")
        self.assertEqual(self.aplay_records(), [])

    def test_a_tokenless_outbox_order_writes_its_result(self):
        self.svc_station()
        wav = self.outbox_wav("S-1")
        self.rx_channel = "TEST1"
        rep = gale_key.ask(self.sock, self.sis_order(wav=wav, service="test-svc", channel="TEST1"), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(self.result("S-1")["result"], "keyed")
        self.core["emcon"] = True
        wav = self.outbox_wav("S-2")
        rep = gale_key.ask(self.sock, self.sis_order(wav=wav, service="test-svc", channel="TEST1"), 60)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)
        self.assertIn("EMCON", self.result("S-2")["why"])

    def test_the_controllers_order_without_id_due_keys(self):
        """feat/station-controller's keyer_order: the send's fields, the claim and the token, with a
        `to` and no id_due. A missing id_due is false; the table still requires an ID."""
        self.enable_air()
        self.start()
        order = hashed({"kind": "air", "wav": self.wav, "service": "amateur", "channel": "TEST1A",
                        "control": "automatic", "final": False, "to": "N0CALL"})
        self.rx_channel = "TEST1A"
        prep = gale_key.ask(self.sock, dict(order, cmd="prepare"), 10)
        self.assertTrue(prep["ok"], prep)
        rep = gale_key.ask(self.sock, dict(order, cmd="key", claim=CLAIM, token=prep["token"]), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertTrue(rep["id_sent"])
        prep = gale_key.ask(self.sock, dict(order, cmd="prepare"), 10)
        rep = gale_key.ask(self.sock, dict(order, cmd="key", claim=CLAIM, token=prep["token"]), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertTrue(rep["id_sent"])

    def test_an_order_not_from_the_controller_is_refused_on_the_socket(self):
        self.enable_air()
        self.start(GALE_KEY_TEST_PEER_CGROUP="0::/user.slice/user-1000.slice/session-2.scope\n")
        code, rep, err = self.key()
        self.assertEqual(code, 2, (rep, err))
        self.assertIn("orders come from the station controller only", rep["reason"])
        self.assertIn("gale-rx.service", rep["reason"])
        self.assertEqual(self.client("--status")[0], 0)  # status is not an order
        self.assertEqual(self.client("--revoke", "all")[0], 0)
        self.assertEqual(self.fake_rx.asked, 0)
        self.assertEqual(self.aplay_records(), [])
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"] or r["dtr"]], "PTT asserted")

    def test_stalled_playback_unkeys(self):
        self.enable_air()
        self.radio = FakeFT897()
        pcm = os.path.join(self.asound, "FAKECARD", "pcm0p", "sub0")
        os.makedirs(pcm)
        # The card starts 1.9 s after the player: its audio ends after the playback deadline, which cuts it.
        self.start(FAKE_APLAY_SLEEP=30, FAKE_APLAY_PCM=os.path.join(pcm, "status"), FAKE_APLAY_START_S="1.9")
        write_wav(self.wav, 0.3)
        t0 = time.time()
        code, rep, err = self.key()
        self.assertEqual(code, 4, (rep, err))
        self.assertIn("playback deadline", rep["reason"])
        self.assertLess(time.time() - t0, 14)
        up = next(r for r in self.keylog() if r["event"] == "key-up")
        self.assertAlmostEqual(up["playback_s"], up["seconds"] + gale_key.KEY_MARGIN_S, places=3)
        self.assertGreaterEqual(rep["keyed_s"] + 0.001, up["playback_s"])
        self.assert_lines_low()

    def test_emcon_while_keyed_cuts(self):
        self.enable_air()
        self.start(FAKE_APLAY_SLEEP=6)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=self.key()))
        t.start()
        end = time.time() + 10
        while time.time() < end and "key-up" not in self.events():
            time.sleep(0.02)
        self.core["emcon"] = True
        t.join(30)
        code, rep, err = out["r"]
        self.assertEqual(code, 4, (rep, err))
        self.assertIn("EMCON", rep["reason"])
        self.assertLess(rep["keyed_s"], 4)
        self.assertNotIn("played_end", rep, "a key cut short did not play its burst out")
        self.assert_lines_low()

    def test_status_is_answered_while_keyed(self):
        """Alex, "Keep the guard": gale-rx defers a tune while gale-key says keyed, so status is
        answered during a key, within 200 ms, keyed true; anything else is refused as busy."""
        self.enable_air()
        self.start()
        out = {}
        t = threading.Thread(target=lambda: out.update(r=self.key()))
        t.start()
        end = time.time() + 10
        while time.time() < end and "key-up" not in self.events():
            time.sleep(0.02)
        self.assertIn("key-up", self.events())
        t0 = time.monotonic()
        st = gale_key.ask(self.sock, {"cmd": "status"}, 2)
        took = time.monotonic() - t0
        self.assertIsNotNone(st)
        self.assertIs(st["keyed"], True, st)
        self.assertLess(took, 0.2, took)
        rep = gale_key.ask(self.sock, {"cmd": "prepare", "kind": "air", "wav": self.wav, "service": "amateur",
                                       "channel": "TEST1A"}, 2)
        self.assertEqual((rep["ok"], rep["reason"]), (False, "busy: keyed"))
        t.join(30)
        self.assertEqual(out["r"][0], 0, out["r"])
        self.assertIs(gale_key.ask(self.sock, {"cmd": "status"}, 5)["keyed"], False)

    def test_unkey_cuts_a_key_in_progress(self):
        self.enable_air()
        self.start(FAKE_APLAY_SLEEP=6)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=self.key()))
        t.start()
        end = time.time() + 10
        while time.time() < end and "key-up" not in self.events():
            time.sleep(0.02)
        code, urep, err = self.client("--unkey")
        t.join(30)
        self.assertEqual(code, 0, (urep, err))
        self.assertTrue(urep["cut"])
        kcode, rep, _ = out["r"]
        self.assertEqual(kcode, 4, rep)
        self.assertIn("an unkey request", rep["reason"])
        self.assertLess(rep["keyed_s"], 4)
        self.assert_lines_low()

    # -- the controller holds CAT and the claim: the one check before PTT on --
    def test_the_controller_on_the_channel_keys_and_cat_is_never_opened(self):
        self.enable_air()
        self.start()
        code, rep, err = self.key()
        self.assertEqual(code, 0, (rep, err))
        self.assertTrue(rep["keyed"])
        self.assertEqual(self.fake_rx.asked, 3)  # the prepare's channel, the key's, the check before PTT
        self.assertEqual(self.radio.ops(), [])  # no frame: CAT is the controller's, never opened by gale-key
        self.assertFalse(self.radio_opened(), "gale-key opened the CAT port")
        up = [r for r in self.keylog() if r["event"] == "key-up"][0]
        self.assertEqual((up["service"], up["channel"], up["claim"]), ("amateur", "TEST1A", CLAIM))

    def test_the_radio_not_where_the_order_says_refuses(self):
        self.enable_air()
        self.start()
        dial = self.chans[("amateur", "TEST1A")][0]
        good = {"ok": True, "dial_hz": dial, "mode": "DIG", "channel": "TEST1A", "service": "amateur",
                "claim": CLAIM}
        for change, what in (({"dial_hz": dial + 1000}, "dial"), ({"mode": "USB"}, "mode"),
                             ({"channel": "TEST2B"}, "channel"), ({"service": "test-svc"}, "service"),
                             ({"claim": "C-other"}, "claim"), ({"claim": None}, "claim"),
                             ({"channel": None, "service": None, "claim": None}, "channel, service, claim")):
            self.rx_replies = [None, None, dict(good, **change)]  # the prepare's, the key's, then before PTT
            code, rep, err = self.key()
            self.assertEqual(code, 2, (rep, err))
            self.assertEqual(rep["reason"], f"the radio is not where the order says (the station controller "
                                            f"reports another {what}): not keyed")
            self.assertNotIn(str(dial), json.dumps(rep))
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"] or r["dtr"]], "PTT asserted")
        self.assertEqual(self.aplay_records(), [])

    def test_no_controller_refuses(self):
        self.enable_air()
        self.start()
        self.fake_rx.close()
        os.unlink(self.rx_sock)
        code, rep, err = self.key()
        self.assertEqual(code, 2, (rep, err))
        self.assertEqual(rep["reason"], "the station controller isn't answering: the channel can't be checked; not keyed")
        self.fake_rx = FakeRx(self)
        self.addCleanup(self.fake_rx.close)
        self.rx_reply = "silent"  # there, but no answer within 1 s
        t0 = time.monotonic()
        code, rep, err = self.key()
        self.assertEqual(code, 2, (rep, err))
        self.assertIn("the station controller isn't answering", rep["reason"])
        self.assertLess(time.monotonic() - t0, gale_key.RX_TIMEOUT_S + 10)
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"] or r["dtr"]], "PTT asserted")
        self.assertEqual(self.radio.ops(), [])

    def test_the_watchdog_clears_the_line_when_the_service_dies_keyed(self):
        self.enable_air()
        self.start(GALE_KEY_TEST_HOOK="exit-while-keyed")
        code, rep, err = self.key()
        self.assertEqual(code, 6, (rep, err))
        end = time.time() + 10
        while time.time() < end and "watchdog-unkey-done" not in self.events():
            time.sleep(0.05)
        self.assertIn("watchdog-unkey-done", self.events())
        end = time.time() + 10
        while time.time() < end and "key-up" not in self.events():
            time.sleep(0.05)
        self.assertIn("key-up", self.events(), "the queued record survives the keyer's death")
        self.assert_lines_low()
        self.assertTrue([r for r in self.ptt_log() if r["ev"] == "clear" and r["pid"] != self.svc.pid])

    def test_other_line_following_cuts_before_audio(self):
        self.enable_air()
        self.start(GALE_KEY_TEST_HOOK="other-line-follows")
        code, rep, err = self.key()
        self.assertEqual(code, 4, (rep, err))
        self.assertIn("other line", rep["reason"])
        self.assertEqual(self.aplay_records(), [])
        self.assert_lines_low()

    def test_sigterm_while_keyed_unkeys_then_stops(self):
        self.enable_air()
        self.start(FAKE_APLAY_SLEEP=5)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=self.key()))
        t.start()
        end = time.time() + 10
        while time.time() < end and "key-up" not in self.events():
            time.sleep(0.02)
        self.svc.send_signal(signal.SIGTERM)
        t.join(30)
        code, rep, err = out["r"]
        self.assertEqual(code, 4, (rep, err))
        self.assertIn("SIGTERM", rep["reason"])
        self.assertEqual(self.svc.wait(timeout=10), 0)
        self.assert_lines_low()
        self.assertIn("service-stop", self.events())

    def test_a_restart_does_not_raise_the_lines(self):
        self.start()
        self.stop_service()
        self.start()
        opens = [(r["rts"], r["dtr"]) for r in self.ptt_log() if r["ev"] == "open"]
        self.assertEqual(opens, [(1, 1), (0, 0)])

    def test_loud_audio_refused_never_scaled(self):
        self.enable_air()
        self.start()
        write_wav(self.wav, 0.5, amp=32000)
        code, rep, err = self.key()
        self.assertEqual(code, 2, rep)
        self.assertIn("dBFS", rep["reason"])
        self.assertEqual(self.radio.ops(), [])

    def test_unkey_with_the_service_idle_and_without_it(self):
        self.start()
        code, rep, err = self.client("--unkey")
        self.assertEqual((code, rep["lines_low"]), (0, True), err)
        self.assertNotIn("cat_88_sent", rep)
        self.stop_service()
        code, rep, err = self.client("--unkey")
        self.assertEqual(code, gale_key.EXIT_NO_SERVICE, (rep, err))
        self.assertEqual(rep["service"], None)
        self.assertIn("HUPCL", rep["reason"])
        time.sleep(0.5)
        self.assertEqual(self.radio.ops(), [])  # nothing on CAT, ever
        self.assertFalse(self.radio_opened())

    def test_no_service(self):
        code, rep, err = self.key()
        self.assertEqual(code, 6, rep)

    def test_bad_request_does_not_end_the_service(self):
        self.start()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.sock)
        s.sendall(b"[1,2]\n")
        self.assertIn(b"one JSON object", s.recv(4096))
        s.close()
        self.assertEqual(self.client("--status")[0], 0)
        self.assertEqual(os.stat(self.sock).st_mode & 0o777, 0o600)

    def test_many_recent_keys_do_not_refuse_after_restart(self):
        self.enable_air()
        self.radio = FakeFT897()
        self.start()
        self.assertEqual(self.key()[0], 0)
        self.stop_service()
        with open(os.path.join(self.state, gale_key.LOG_NAME), "a") as log:
            record = {"utc": utc_now().strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "event": "key-up", "service": "amateur"}
            log.write((json.dumps(record) + "\n") * 150)
        self.start()
        code, rep, err = self.key()
        self.assertEqual(code, 0, rep)

    # -- the core's outbox (appliance-core docs/api.md, "Transmit: written, then sent") --
    def outbox_wav(self, stem):
        wav = os.path.join(self.outbox, stem + ".wav")
        write_wav(wav, 0.5)
        return wav

    def result(self, stem):
        """BURST.key.json, gale-key's result for the core; asserts it is there."""
        p = os.path.join(self.outbox, stem + ".key.json")
        self.assertTrue(os.path.exists(p), os.listdir(self.outbox))
        with open(p) as f:
            return json.load(f)

    def outbox_req(self, wav, **kw):
        req = {"kind": "air", "wav": wav, "service": "test-svc", "channel": "TEST1", "control": "local", "final": False,
               "claim": CLAIM}
        req.update(kw)
        return hashed(req) if os.path.exists(wav) else req

    def prepare_for(self, wav, **kw):
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav, **kw), cmd="prepare"), 10)
        self.assertTrue(rep and rep["ok"], rep)
        return rep["token"]

    def svc_station(self, **env):
        """A test-svc station (its own call set; the amateur call is not needed) on its outbox."""
        self.set_call(None)
        self.set_call(SVC_CALL, self.svc_identity)
        self.set_call(SVC_CALL, self.auto_identity)
        self.enable_air()
        self.radio = FakeFT897()
        self.write_conf(outbox=self.outbox)
        self.start(**env)

    def test_outbox_key_with_a_token_writes_keyed(self):
        """The core asks prepare, holds the token, keys after the operator's y: keyed, the result
        in api.md's shape, written whole, and the WAV moved to sent/."""
        self.svc_station()
        stem = "20261126T000000Z-1"
        wav = self.outbox_wav(stem)
        tok = self.prepare_for(wav)
        self.assertEqual(os.listdir(self.outbox), [stem + ".wav"])  # a prepare that passes writes nothing
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="key", token=tok), 60)
        self.assertEqual(rep["exit"], 0, rep)
        res = self.result(stem)
        self.assertEqual(set(res), {"version", "burst", "result", "why", "at"})
        self.assertEqual((res["version"], res["burst"], res["result"], res["why"]), (1, stem + ".wav", "keyed", ""))
        self.assertRegex(res["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertFalse(os.path.exists(wav))
        self.assertTrue(os.path.exists(os.path.join(self.outbox, "sent", stem + ".wav")))
        self.assertFalse([n for n in os.listdir(self.outbox) if n.endswith(".tmp")])
        self.assertIn("outbox-result", self.events())

    def test_outbox_refusals_write_refused_with_why(self):
        """No y, or a gate that refuses: refused with why, nothing keyed; the WAV leaves the outbox
        so a later key can never put a failed message on the air."""
        self.svc_station()
        wav = self.outbox_wav("A-1")
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="key", token="0" * 32), 30)
        self.assertEqual(rep["exit"], 2, rep)
        res = self.result("A-1")
        self.assertEqual((res["burst"], res["result"]), ("A-1.wav", "refused"))
        self.assertIn("no operator confirmation", res["why"])
        self.assertFalse(os.path.exists(wav))
        self.assertTrue(os.path.exists(os.path.join(self.outbox, "refused", "A-1.wav")))
        wav = self.outbox_wav("A-2")
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="key", standing="machine",
                                           control="automatic"), 30)
        self.assertIn("no standing grant", self.result("A-2")["why"])
        wav = self.outbox_wav("A-3")  # S9a: refused at prepare writes no result, so a passing
        self.core["emcon"] = True       # refusal (EMCON) does not fail the message
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="prepare"), 10)
        self.core["emcon"] = False
        self.assertEqual(rep["exit"], 2, rep)
        self.assertIn("EMCON", rep["reason"])
        self.assertFalse(os.path.exists(os.path.join(self.outbox, "A-3.key.json")))
        self.assertTrue(os.path.exists(wav))
        self.assertEqual(self.radio.ops(), [])
        self.assertFalse([r for r in self.ptt_log()[1:] if r["rts"] or r["dtr"]])

    def test_restart_waits_for_the_previous_key_up_writer(self):
        self.svc_station(GALE_KEY_TEST_HOOK="exit-while-keyed",
                         GUARD_KEYLOG_FSYNC=os.path.join(self.state, gale_key.LOG_NAME),
                         GUARD_WRITER_START_PAUSE=1)
        stem = "restart-while-keyed"
        wav = self.outbox_wav(stem)
        token = self.prepare_for(wav)
        self.assertIsNone(gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="key", token=token), 30))
        self.assertEqual(self.svc.wait(timeout=10), 9)
        for path in (self.sock, self.usock):
            os.unlink(path)
        self.start()
        result = self.result(stem)
        self.assertEqual(result["result"], "refused", result)
        self.assertIn("restarted mid-key", result["why"])
        self.assert_lines_low()

    def test_a_key_cut_by_a_restart_gets_a_refused_result(self):
        """S9b: a key that started on an outbox WAV and has no result (the service died mid-key)
        gets a refused result at the next start; one that has its result gets nothing more."""
        t = utc_now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with open(os.path.join(self.state, gale_key.LOG_NAME), "w") as f:
            for r in ({"utc": t, "event": "key-up", "kind": "air", "burst": "F-1.wav"},
                      {"utc": t, "event": "key-up", "kind": "air", "burst": "F-2.wav"},
                      {"utc": t, "event": "outbox-result", "burst": "F-2.wav", "result": "keyed"}):
                f.write(json.dumps(r) + "\n")
        self.outbox_wav("F-1")
        self.outbox_wav("F-2")
        self.svc_station()
        res = self.result("F-1")
        self.assertEqual(res["result"], "refused")
        self.assertIn("gale-key restarted mid-key; may have partly transmitted", res["why"])
        self.assertTrue(os.path.exists(os.path.join(self.outbox, "refused", "F-1.wav")))
        self.assertFalse(os.path.exists(os.path.join(self.outbox, "F-2.key.json")))
        self.assertTrue(os.path.exists(os.path.join(self.outbox, "F-2.wav")))
        self.stop_service()
        os.unlink(os.path.join(self.outbox, "F-1.key.json"))  # the core read it
        self.start()  # returns when the socket is there: the start-up reconciliation is done by then
        self.assertFalse(os.path.exists(os.path.join(self.outbox, "F-1.key.json")))  # never twice
        self.assertEqual([r.get("burst") for r in self.keylog() if r.get("event") == "outbox-result"],
                         ["F-2.wav", "F-1.wav"])
        self.assertEqual(self.events().count("service-start"), 2)

    def test_the_48k_copy_is_removed_after_the_key(self):
        self.svc_station()
        wav = self.outbox_wav("G-1")
        tok = self.prepare_for(wav)
        self.assertEqual(gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="key", token=tok), 60)["exit"], 0)
        left = []
        for dp, _, fs in os.walk(self.state):
            left += [f for f in fs if f.endswith(".48k.wav")]
        self.assertEqual(left, [])

    def test_a_bench_id_is_not_an_on_air_id(self):
        """S3: a bench key in the amateur world sends the ID, but the next on-air key does not
        count it."""
        self.interlock()
        self.radio = FakeFT897()
        self.write_conf()
        self.start()
        rep = self.step_key()
        self.assertEqual(rep["exit"], 0, rep)
        self.assertTrue(rep["id_sent"], rep)
        self.assertIsNone(gale_key.ask(self.sock, {"cmd": "status"}, 10)["services"]["amateur"]["id_last_s_ago"])

    def test_a_bench_item_is_refused_through_the_service(self):
        """An order carrying item_* fields, as the controller once ordered the bench item: refused on the
        prepare, nothing keyed."""
        self.interlock()
        self.radio = FakeFT897()
        self.write_conf()
        self.start()
        req = {"kind": "bench", "service": "amateur", "channel": "TEST2B", "control": "local", "final": True,
               "claim": CLAIM, "item_shape": "sweep", "item_f0_hz": 300, "item_f1_hz": 3000, "item_s": 1,
               "item_level_dbfs": -10}
        self.rx_channel = "TEST2B"
        prep = gale_key.ask(self.sock, dict(req, cmd="prepare"), 10)
        self.assertEqual((prep["ok"], prep["exit"]), (False, gale_key.EXIT_REFUSED), prep)
        self.assertIn("item_* fields", prep["reason"])
        rep = gale_key.ask(self.sock, dict(req, cmd="key", token="0" * 32, confirm="y"), 30)
        self.assertEqual(rep["exit"], gale_key.EXIT_REFUSED, rep)  # no token was given: nothing keys
        self.assertFalse(rep.get("keyed"), rep)

    def test_outbox_key_under_a_standing_grant(self):
        """Automatic sends: the controller orders the key with standing MODE (auto-svc allows machine)."""
        self.svc_station()
        prep = gale_key.ask(self.sock, {"cmd": "prepare", "kind": "standing:machine", "service": "auto-svc"}, 10)
        self.assertTrue(gale_key.ask(self.sock, {"cmd": "grant", "mode": "machine", "service": "auto-svc",
                                                 "token": prep["token"]}, 10)["ok"])
        wav = self.outbox_wav("B-1")
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav, control="automatic", service="auto-svc",
                                                           channel="TESTAU"), cmd="key", standing="machine"), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(self.result("B-1")["result"], "keyed")

    def test_only_a_clean_key_is_keyed(self):
        """A key cut short (here, EMCON while keyed) went partly out: refused, so the message is
        never marked sent."""
        self.svc_station(FAKE_APLAY_SLEEP=6)
        wav = self.outbox_wav("C-1")
        tok = self.prepare_for(wav)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=gale_key.ask(
            self.sock, dict(self.outbox_req(wav), cmd="key", token=tok), 60)))
        t.start()
        end = time.time() + 10
        while time.time() < end and "key-up" not in self.events():
            time.sleep(0.02)
        self.core["emcon"] = True
        t.join(30)
        rep = out["r"]
        self.assertEqual(rep["exit"], gale_key.EXIT_CUT, rep)
        res = self.result("C-1")
        self.assertEqual(res["result"], "refused")
        self.assertIn("EMCON", res["why"])

    def test_no_request_file_and_no_timeout(self):
        """api.md: no request file, and no timeout. A WAV nobody asks to key stays as it is, with
        no result; a file named like fc2f280's request is not read as one."""
        wav = self.outbox_wav("D-1")
        old = time.time() - 3600
        os.utime(wav, (old, old))
        self.outbox_wav("D-2")
        with open(os.path.join(self.outbox, "D-2.key.json"), "w") as f:
            json.dump({"version": 1, "wav": "D-2.wav", "world": "mars", "channel": "TESTM1", "standing": "machine"}, f)
        self.svc_station()
        time.sleep(gale_key.PORT_RETRY_S + 1.0)
        self.assertEqual(sorted(os.listdir(self.outbox)), ["D-1.wav", "D-2.key.json", "D-2.wav"])
        self.assertEqual(self.radio.ops(), [])
        self.assertFalse(hasattr(gale_key, "OUTBOX_ORPHAN_S"))

    def test_a_wav_outside_the_outbox_writes_no_result(self):
        self.svc_station()
        tok = self.prepare_for(self.wav)
        rep = gale_key.ask(self.sock, dict(self.outbox_req(self.wav), cmd="key", token=tok), 60)
        self.assertEqual(rep["exit"], 0, rep)
        self.assertEqual(os.listdir(self.outbox), [])
        self.assertTrue(os.path.exists(self.wav))

    def test_a_burst_with_a_result_not_yet_read_is_not_keyed_again(self):
        self.svc_station()
        wav = self.outbox_wav("E-1")
        with open(os.path.join(self.outbox, "E-1.key.json"), "w") as f:
            f.write('{"version":1,"burst":"E-1.wav","result":"refused","why":"x","at":"2026-11-26T00:00:00Z"}')
        rep = gale_key.ask(self.sock, dict(self.outbox_req(wav), cmd="prepare"), 10)
        self.assertEqual(rep["exit"], 2, rep)
        self.assertIn("result", rep["reason"])
        self.assertEqual(self.result("E-1")["why"], "x")  # never overwritten
        self.assertTrue(os.path.exists(wav))
        self.assertEqual(self.radio.ops(), [])


class KeyLogFile(Fixture):
    """The nit: a key log that is a FIFO (or any non-regular file) never hangs a writer or a root
    step; the root step refuses it."""

    def test_a_fifo_key_log_never_hangs(self):
        path = os.path.join(self.state, gale_key.LOG_NAME)
        os.mkfifo(path)
        done = []
        t = threading.Thread(target=lambda: (gale_key.KeyLog(path).write("x"), done.append(1)), daemon=True)
        t.start()
        t.join(5)
        self.assertEqual(done, [1], "KeyLog.write hung on a FIFO")
        done.clear()
        t = threading.Thread(target=lambda: done.append(gale_key.read_keylog(path)), daemon=True)
        t.start()
        t.join(5)
        self.assertEqual(done, [[]], "read_keylog hung on a FIFO")
        self.assertIn("not a plain file", gale_key.keylog_refusal(path))
        self.assertIsNone(gale_key.keylog_refusal(os.path.join(self.state, "none.jsonl")))


class EngKeys(InProcess):
    """The engineering kiosk's keys in gale-key's keylog (tools/eng_gates.py; design v2, section B): key-up and
    key-down, kind eng, by eng-gates.
    no step takes one for a bench key or a first on-air key."""

    def setUp(self):
        super().setUp()
        import eng_gates
        self.eng = eng_gates
        self.log_path = os.path.join(self.state, gale_key.LOG_NAME)

    def eng_key(self, service="amateur", ptt="rts"):
        log = gale_key.KeyLog(self.log_path, who=self.eng.ENG_WHO)
        f = {"kind": self.eng.ENG_KIND, "service": service, "channel": "TEST2B"}
        log.write("key-up", ptt=ptt, seconds=0.5, playback_s=1.5, **f)
        log.write("key-down", reason="played", keyed_s=0.6, unkey="sent", exit=0, ptt=ptt, **f)

    def service_key(self, kind, ptt="rts"):
        """A key-down by the service itself, as _key writes it."""
        gale_key.KeyLog(self.log_path).write("key-down", reason="played", keyed_s=0.6, unkey="sent", exit=0,
                                             ptt=ptt, kind=kind, service="amateur", channel="TEST2B")

    def test_an_eng_key_is_no_bench_key(self):
        self.eng_key()
        self.assertIsNone(gale_key.last_key_down(self.log_path))
        self.assertIsNone(gale_key.last_key_down(self.log_path, ("bench",)))
        self.assertEqual(gale_key.bench_fact(self.log_path, "rts"), (None, "no bench key in the key log"))

    def test_an_eng_key_after_a_bench_key_leaves_the_bench_key_the_last(self):
        self.service_key("bench", ptt="rts")
        self.eng_key(ptt="dtr")
        last, why = gale_key.bench_fact(self.log_path, "rts")
        self.assertIsNone(why)
        self.assertEqual((last["kind"], last["by"]), ("bench", "gale-key"))
        self.assertEqual(gale_key.last_key_down(self.log_path)["kind"], "bench")

    def test_an_eng_key_is_no_first_key_and_does_not_hide_one(self):
        self.eng_key()
        self.assertEqual(gale_key.first_fact(self.log_path), "the last key in the key log is not a first on-air key")
        self.service_key("first")
        self.eng_key()
        self.assertIsNone(gale_key.first_fact(self.log_path))

class OperatorSaysNo(Fixture):
    def setUp(self):
        super().setUp()
        self.fake_core = FakeCore(self)
        self.addCleanup(self.fake_core.close)
        self.core_port = self.fake_core.port
        self.fake_rx = FakeRx(self)
        self.addCleanup(self.fake_rx.close)
        real_ask = gale_key.ask

        def ask(sock_path, req, timeout):  # the channel a test asks for is the one gale-rx reports
            if isinstance(req, dict) and req.get("channel"):
                self.rx_channel = req["channel"]
            return real_ask(sock_path, req, timeout)
        p = unittest.mock.patch.object(gale_key, "ask", ask)
        p.start()
        self.addCleanup(p.stop)
        self.write_conf()

    start, client, key = Service.start, Service.client, Service.key  # the helpers, not Service's tests

    def test_no_y_no_key(self):
        self.enable_air()
        self.start()
        for answer in ("n\n", "", "yes\n", "Y\n"):
            code, rep, err = self.key(stdin=answer)
            self.assertEqual(code, 2, (answer, rep))
            self.assertIn("not confirmed by the operator", rep["reason"])
        self.assertNotIn("key-up", self.events())
        self.assertEqual(self.radio.ops(), [])


class Interfaces(unittest.TestCase):
    """What other tools import from gale_key (gale-term's 6a lines; ldg_tuner's process names)."""

    def test_names_kept(self):
        for n in ("INTERLOCK_NAME", "interlock_state", "host_allowed", "sig_name", "Failed", "HostConf", "HOST_CONF",
                  "DEFAULT_SOCKET", "DEFAULT_UNKEY_SOCKET", "Refused", "CONFIRM_MIN_S",
                  "CONFIRM_TTL_S", "EXIT_UNKEY"):
            self.assertTrue(hasattr(gale_key, n), n)
        self.assertEqual(gale_key.WATCHDOG_NAME, "gale-key-watchdog")

    def test_runs_through_the_installed_link(self):
        """/usr/local/bin/gale-key is a link to the library copy: gale_key.py finds radio_mode.py and
        services.py beside its real path, not beside the link."""
        with tempfile.TemporaryDirectory(prefix="gk-link.") as d:
            lib, bindir = os.path.join(d, "lib"), os.path.join(d, "bin")
            os.makedirs(lib)
            os.makedirs(bindir)
            for n in ("gale_key.py", "radio_mode.py", "services.py"):
                with open(os.path.join(REPO, "tools", n), "rb") as src, open(os.path.join(lib, n), "wb") as dst:
                    dst.write(src.read())
            os.symlink(os.path.join(lib, "gale_key.py"), os.path.join(bindir, "gale-key"))
            r = subprocess.run([sys.executable, "-I", os.path.join(bindir, "gale-key"), "--help"],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-500:])
            r = subprocess.run([sys.executable, "-I", "-c",
                                "import runpy,sys; sys.argv=['gale-key']; "
                                f"g=runpy.run_path({os.path.join(bindir, 'gale-key')!r}, run_name='x'); "
                                "print(g['HERE'])"], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.stdout.strip(), os.path.realpath(lib), r.stderr[-500:])

    def test_hamlib_unkey_child_is_gone(self):
        self.assertFalse(hasattr(gale_key, "hamlib_unkey_child"))
        self.assertFalse(hasattr(gale_key, "hamlib_unkey"))
        with open(TOOL) as f:
            self.assertNotIn("--hamlib-unkey-child", f.read())

    def test_no_host_named_in_code(self):
        """The host that may key is the one it is installed on (Alex, 2026-11-26): no host name,
        and no munin, in gale-key, its rule, its installer or its doc section."""
        self.assertFalse(hasattr(gale_key, "KEY_HOSTS"))
        for rel in ("tools/gale_key.py", "tools/cat_guard.py", "tools/radio_mode.py",
                    "tools/udev/99-greybeard-scu17-ports.rules",
                    "scripts/install_gale_key.sh"):
            with open(os.path.join(REPO, rel)) as f:
                self.assertNotIn("munin", f.read().lower(), rel)
        with open(os.path.join(REPO, "docs", "gale-tx.md")) as f:
            doc = f.read()
        self.assertNotIn("munin", doc[doc.index("# gale-key: the station's one keying service"):].lower())


class FakeKeyService:
    """A fake gale-key service on two Unix sockets (docs/gale-tx.md, "The service's interface"):
    it answers status, prepare, key and unkey, records every request and keys nothing. Tokens are
    one-shot as the real service's are. key_mode: ok, hold (keyed until an unkey arrives, then
    exit 4), drop (the connection closes with no reply: the service died mid-key), exit5 (PTT off
    could not be sent)."""

    def __init__(self, d):
        self.path, self.upath = os.path.join(d, "key.sock"), os.path.join(d, "unkey.sock")
        self.requests, self.unkeys, self.tokens, self.n = [], [], {}, 0
        self.prepare_refusal, self.key_mode = None, "ok"
        self.keyed, self.unkeyed = threading.Event(), threading.Event()
        self.status = {"ok": True, "service": "gale-key", "keyed": False, "ptt_port": "held", "ptt": "rts",
                       "world": "mars", "transmit_world": "mars", "emcon": False, "cap": {"per_hour": 12, "used": 0},
                       "id_call_set": True, "bench_confirmed": False, "on_air_enabled": False,
                       "interlock": {"dummy_load": {"ok": True, "why": ""},
                                     "ptt_line": {"ok": False, "why": "not confirmed on the bench"},
                                     "on_air": {"ok": False, "why": "the first on-air key is not recorded"}},
                       "ready": False, "why_not": ["the PTT method rts is not confirmed on the bench"]}
        self.servers = {}
        for path, h in ((self.path, self.handle), (self.upath, self.handle_unkey)):
            self.listen(path, h)

    def listen(self, path, handler):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(8)
        srv.settimeout(0.1)
        stop = threading.Event()
        self.servers[path] = (srv, stop)

        def loop():
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except (socket.timeout, OSError):
                    continue
                threading.Thread(target=self.conn, args=(conn, handler), daemon=True).start()
            srv.close()
        threading.Thread(target=loop, daemon=True).start()

    def conn(self, conn, handler):
        with conn:
            buf = b""
            while b"\n" not in buf:
                d = conn.recv(65536)
                if not d:
                    return
                buf += d
            req = json.loads(buf.split(b"\n", 1)[0])
            rep = handler(req)
            if rep is not None:
                conn.sendall(json.dumps(rep).encode() + b"\n")

    def handle(self, req):
        self.requests.append(req)
        cmd = req.get("cmd")
        if cmd == "status":
            return self.status
        if cmd == "prepare":
            if self.prepare_refusal:
                return {"ok": False, "exit": self.prepare_refusal[0], "reason": self.prepare_refusal[1]}
            self.n += 1
            t = f"faketoken{self.n}"
            self.tokens[t] = False
            return {"ok": True, "exit": 0, "token": t, "expires_s": 120.0,
                    "confirm": {"kind": req.get("kind"), "world": req.get("world"), "channel": req.get("channel"),
                                "control": "local", "id": False, "ptt": "rts"}}
        if cmd == "key":
            t = req.get("token")
            if t not in self.tokens:
                return {"ok": False, "exit": 2, "reason": "the token is not one gale-key gave", "keyed": False}
            if self.tokens[t]:
                return {"ok": False, "exit": 2, "reason": "the token was already used", "keyed": False}
            self.tokens[t] = True
            self.keyed.set()
            if self.key_mode == "drop":
                return None
            if self.key_mode == "exit5":
                return {"ok": False, "exit": 5, "reason": "PTT OFF COULD NOT BE SENT: switch the radio off",
                        "keyed": True, "unkey": "FAILED"}
            if self.key_mode == "hold":
                self.unkeyed.wait(20)
                return {"ok": False, "exit": 4, "reason": "cut by an unkey request", "keyed": True, "keyed_s": 0.3,
                        "unkey": "sent"}
            return {"ok": True, "exit": 0, "keyed": True, "keyed_s": 0.4, "id_sent": False, "unkey": "sent",
                    "sha256": "0" * 64}
        return {"ok": False, "exit": 2, "reason": "unknown cmd"}

    def handle_unkey(self, req):
        self.unkeys.append(req)
        self.unkeyed.set()
        return {"ok": True, "exit": 0, "lines_low": True, "cat_88_sent": None}

    def keys(self):
        return [r for r in self.requests if r.get("cmd") == "key"]

    def prepares(self):
        return [r for r in self.requests if r.get("cmd") == "prepare"]

    def stop(self, path=None):
        for p in ([path] if path else list(self.servers)):
            srv, stop = self.servers.pop(p)
            stop.set()
            try:
                os.unlink(p)
            except OSError:
                pass


@unittest.skip("retired: gale-term's k keys through gale-key directly, and gale-key now takes orders from the "
               "station controller only (roadmap #18 stage 1 item 4); stage 4 removes k or puts it through the "
               "controller")
class Terminal(Base):
    """gale-term's 6a action, k: a bench key into the dummy load through the gale-key service
    (prepare, the operator's y, the key with the one-shot token). Shown only while the service
    answers its status. A fake service and a fake core; nothing keys."""

    CHANNEL = "TESTCH1"

    def setUp(self):
        super().setUp()
        # The send-path world guard (feat/v19-sendpath-worlds) refuses a queued WAV of another world
        # than the transmit world; these fixtures are MARS stations, so the world is set explicitly.
        p = unittest.mock.patch.dict(os.environ, {"GALE_WORLD": "mars"})
        p.start()
        self.addCleanup(p.stop)
        self.svc = FakeKeyService(self.d)
        self.addCleanup(self.svc.stop)
        self.radio_channel = {"label": self.CHANNEL, "world": "mars", "since": "2026-11-26T00:00:00Z",
                              "source": "tuner_channel"}
        import gale_term
        # A fake message core: status carries radio_channel; nothing reaches a real port.
        p = unittest.mock.patch.object(gale_term.gale_msg, "request", self.fake_core)
        p.start()
        self.addCleanup(p.stop)
        # gale-term never runs gale-key as a keyer: only `gale-key --unkey`, as the fallback.
        self.popen = unittest.mock.patch.object(gale_term.subprocess, "Popen",
                                                lambda *x, **k: self.fail(f"a process was started: {x}"))
        self.popen.start()
        self.addCleanup(self.popen.stop)

    def fake_core(self, port, req, timeout=None):
        if req.get("cmd") == "status":
            st = {"ok": True}
            if self.radio_channel is not None:
                st["radio_channel"] = self.radio_channel
            return st
        return {"ok": False, "error": "fake core: no such call"}

    def term(self, *extra, core=True):
        import gale_term
        a = gale_term.parse_args(["--dir", self.d, "--tx-dir", self.tx, "--key-socket", self.svc.path,
                                  "--unkey-socket", self.svc.upath, "--gale-key", self.fake_gale_key()]
                                 + (["--core-port", "1"] if core else []) + list(extra))
        a._send_route = "file"
        return gale_term, a

    def fake_gale_key(self):
        """An executable for --gale-key that only logs its arguments and exits 0: the unkey
        fallback, never a keyer."""
        p = os.path.join(self.d, "fake_gale_key")
        if not os.path.exists(p):
            with open(p, "w") as f:
                f.write(f'#!/bin/sh\necho "$*" >> {os.path.join(self.d, "fake_gale_key.log")}\nexit 0\n')
            os.chmod(p, 0o755)
        return p

    def fake_gale_key_runs(self):
        try:
            with open(os.path.join(self.d, "fake_gale_key.log")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def queue_wav(self, stem="20261123T000000Z-600S", complete=True):
        write_wav(os.path.join(self.tx, stem + ".wav"), 0.4)
        with open(os.path.join(self.tx, stem + ".bin"), "w") as f:
            f.write("TEST")
        rec = {"unix": 1, "waveform": "110A", "mode": stem.rsplit("-", 1)[1], "payload_file": stem + ".bin",
               "wav": stem + ".wav", "state": "queued, not keyed: stage 6a"}
        if complete:
            rec["gale_tx"] = {"out": stem + ".wav"}
        with open(os.path.join(self.tx, stem + ".json"), "w") as f:
            json.dump(rec, f)
        return os.path.join(self.tx, stem + ".wav")

    def text(self, gt, a):
        a._key_status["t"] = a._key_chan["t"] = None
        return "\n".join(t for t, _ in gt.send_lines(a, {"messages": []}, 80))

    @staticmethod
    def person(answer="y"):
        """An operator: answers after a person's time, never under gale-key's 0.5 s."""
        def ask(text):
            time.sleep(gale_key.CONFIRM_MIN_S + 0.1)
            return answer
        return ask

    def poll_done(self, gt, a, timeout=30):
        end = time.time() + timeout
        while a._key_job and time.time() < end:
            gt.key6a_poll(a)
            time.sleep(0.05)

    def voice_screen(self, gt, a):
        a._key_status["t"] = a._key_chan["t"] = None
        lines = gt.render(a, time.time(), 80, 25, "voice").text().splitlines()
        self.assertTrue(all(len(l) <= 80 for l in lines), [l for l in lines if len(l) > 80])
        return "\n".join(lines)

    # -- shown or hidden: the service's status --

    def test_hidden_without_interlock(self):
        """The service not answering: k is hidden, and the Send screen says why."""
        self.svc.stop()
        gt, a = self.term()
        out = self.text(gt, a)
        self.assertNotIn("dummy load", out.lower())
        self.assertIn("k is hidden: gale-key not answering", out)
        self.assertFalse(gt.key6a_visible(a))
        self.assertFalse(gt.key6a_offered(a))

    def test_shown_with_interlock(self):
        gt, a = self.term()
        self.assertTrue(gt.key6a_visible(a))
        self.assertTrue(gt.key6a_offered(a))
        out = self.text(gt, a)
        self.assertIn("k: key the newest queued WAV into the dummy load", out)
        self.assertIn("gale-key ready for a bench key", out)
        self.assertIn("interlock dummy load confirmed", out)
        self.assertIn("channel  " + self.CHANNEL, out)
        self.assertNotIn(str(FREQ), out)
        self.assertEqual([r["cmd"] for r in self.svc.requests], ["status"] * len(self.svc.requests))

    def test_older_service_without_interlock_field(self):
        """A service whose status has no interlock field: the line says gale-key checks it at
        prepare, and k is still offered."""
        del self.svc.status["interlock"]
        gt, a = self.term()
        self.assertIn("interlock checked by gale-key when k prepares the key", self.text(gt, a))
        self.assertTrue(gt.key6a_offered(a))

    def test_stale_interlock_shown_but_refuses(self):
        """interlock.dummy_load not ok (the 1 h expiry): its why shows, k is not offered, and k's
        prepare is refused with the service's reason, with no question and no key."""
        why = "the interlock file is 75 min old, over 60 min (one bench session): confirm the dummy load again"
        self.svc.status["interlock"]["dummy_load"] = {"ok": False, "why": why}
        self.svc.prepare_refusal = (3, why)
        gt, a = self.term()
        self.assertTrue(gt.key6a_visible(a))
        self.assertFalse(gt.key6a_offered(a))
        out = self.text(gt, a)
        self.assertIn("not ready: dummy load: the interlock file is 75 min old", out)
        self.queue_wav()
        gt.key6a_start(a, lambda text: self.fail("asked after a refused prepare"))
        self.assertIsNone(a._key_job)
        self.assertTrue(a._send_err)
        self.assertIn("gale-key refused (exit 3): the interlock file is 75 min old", a._send_msg)
        self.assertEqual(self.svc.keys(), [])

    def test_status_not_ready_shown(self):
        """The status fields that gate a bench key show as the service gives them; the on-air
        markers do not gate it."""
        self.svc.status.update(emcon=True, id_call_set=False)
        gt, a = self.term()
        out = self.text(gt, a)
        self.assertIn("gale-key not ready: EMCON is on; no ID call: listen only", out)
        self.assertNotIn("first on-air", out)
        self.assertFalse(gt.key6a_offered(a))

    def test_other_host_offers_no_k(self):
        """On a host gale-key is not installed on (no socket at all), gale-term offers no k, and the
        Voice view says nothing is keyed."""
        self.queue_wav(stem="20261123T000001Z-1200S-voice")
        gt, a = self.term("--key-socket", os.path.join(self.d, "none", "key.sock"))
        self.assertFalse(gt.key6a_visible(a))
        self.assertFalse(gt.key6a_offered(a))
        self.assertNotIn("dummy load", self.text(gt, a).lower())
        out = self.voice_screen(gt, a)
        self.assertIn("GALE-TERM  Voice (Codec2, files only, nothing is keyed)", out)
        self.assertNotIn("Send's k", out)

    # -- the Voice view and the KEYED lines --

    def test_voice_view_says_what_k_keys(self):
        """A queued voice WAV is what Send's k keys when it is the newest: the Voice view says
        so while k would key, and "Nothing is keyed" only while it would not."""
        self.svc.stop()
        gt, a = self.term()
        out = self.voice_screen(gt, a)
        self.assertIn("GALE-TERM  Voice (Codec2, files only, nothing is keyed)", out)
        self.assertIn("not MELPe. Nothing is keyed.", out)
        self.assertNotIn("Send's k", out)

        self.svc = FakeKeyService(self.d)
        self.addCleanup(self.svc.stop)
        self.queue_wav()
        voice = self.queue_wav(stem="20261123T000001Z-1200S-voice")
        self.assertEqual(gt.newest_queued(self.tx)["wav"], voice)
        out = self.voice_screen(gt, a)
        self.assertIn("GALE-TERM  Voice (Codec2; Send's k: 6a dummy load)", out)
        self.assertIn("not MELPe. Enter keys nothing.", out)
        self.assertIn("  6a       Send's k keys the newest queued WAV, voice too, into the dummy load", out)
        self.assertNotIn("othing is keyed", out)
        asked = []
        gt.key6a_start(a, lambda text: asked.append(text) or "n")
        self.assertIn("20261123T000001Z-1200S-voice.wav", asked[0])
        self.assertIsNone(a._key_job)

        # On the core route Send has no k: nothing is keyed from the terminal.
        a._send_route = "core"
        self.assertFalse(gt.key6a_offered(a))
        out = self.voice_screen(gt, a)
        self.assertIn("GALE-TERM  Voice (Codec2, files only, nothing is keyed)", out)
        self.assertNotIn("Send's k", out)

    def test_voice_view_stale_interlock_offers_nothing(self):
        """An interlock that no longer holds: k refuses, so the view does not say k keys."""
        self.svc.status["interlock"]["dummy_load"] = {"ok": False, "why": "over 60 min old"}
        self.queue_wav(stem="20261123T000001Z-1200S-voice")
        gt, a = self.term()
        self.assertTrue(gt.key6a_visible(a))
        self.assertFalse(gt.key6a_offered(a))
        out = self.voice_screen(gt, a)
        self.assertIn("GALE-TERM  Voice (Codec2, files only, nothing is keyed)", out)
        self.assertNotIn("Send's k", out)

    def test_voice_view_while_keying(self):
        """While a key runs the view says it is keying, whatever the route or the service do
        meanwhile: c to the core route during the job, or the service gone mid-burst."""
        wav = self.queue_wav(stem="20261123T000001Z-1200S-voice")
        gt, a = self.term()
        a._key_job = {"done": threading.Event(), "wav": wav, "started": time.monotonic()}
        for change in ("none", "route to core", "service gone"):
            if change == "route to core":
                a._send_route = "core"
            elif change == "service gone":
                self.svc.stop()
            out = self.voice_screen(gt, a)
            self.assertIn("GALE-TERM  Voice (Codec2; 6a: KEYED now)", out, change)
            self.assertIn("not MELPe. gale-key is keying.", out, change)
            self.assertIn("KEYED    20261123T000001Z-1200S-voice.wav: gale-key running (Ctrl-C unkeys)", out, change)
            self.assertNotIn("othing is keyed", out, change)
        # Ended abnormally: the alarm, not "Nothing is keyed".
        a._key_job, a._key_alarm = None, gt.KEY6A_WARN + ": gale-key exit 5; gale-key unkeyed: PTT off sent."
        out = self.voice_screen(gt, a)
        self.assertIn("(Codec2; 6a: RADIO MAY BE KEYED)", out)
        self.assertIn("6a: RADIO MAY BE KEYED: gale-key exit 5", out)
        self.assertNotIn("othing is keyed", out)

    def test_send_shows_keyed_on_every_route(self):
        """While a key runs, Send says KEYED on the core route, in the core's compose screen, and
        on the file route with the service gone; after an abnormal end, the alarm, the same way.
        Without either, the core route says nothing of 6a."""
        def screen():
            a._key_status["t"] = a._key_chan["t"] = None
            lines = gt.render(a, time.time(), 80, 25, "send").text().splitlines()
            self.assertTrue(all(len(l) <= 80 for l in lines), [l for l in lines if len(l) > 80])
            return "\n".join(lines)

        wav = self.queue_wav(stem="20261123T000001Z-1200S-voice")
        gt, a = self.term()
        a._send_route = "core"
        out = screen()
        self.assertIn("GALE-TERM  Send (to the message core)", out)
        self.assertNotIn("KEYED", out)

        a._key_job = {"done": threading.Event(), "wav": wav, "started": time.monotonic()}
        keyed = "KEYED    20261123T000001Z-1200S-voice.wav: gale-key running (Ctrl-C unkeys)"
        out = screen()
        self.assertIn("GALE-TERM  Send (6a: KEYED now)", out)
        self.assertIn(keyed, out)
        a._cmp["stage"], a._cmp["templates"] = "pick", []
        out = screen()
        self.assertIn("Send 6a: KEYED 20261123T000001Z-1200S-voice.wav: gale-key running", out.splitlines()[0])
        a._cmp["stage"] = None
        a._send_route = "file"
        self.svc.stop()
        out = screen()
        self.assertIn("GALE-TERM  Send (6a: KEYED now)", out)
        self.assertIn(keyed, out)
        self.assertNotIn("othing is keyed", out)

        a._key_job, a._key_alarm = None, gt.KEY6A_WARN + ": gale-key exit 5; gale-key unkeyed: PTT off sent."
        for route in ("file", "core"):
            a._send_route = route
            out = screen()
            self.assertIn("GALE-TERM  Send (6a: RADIO MAY BE KEYED)", out, route)
            self.assertIn("6a: RADIO MAY BE KEYED: gale-key exit 5", out, route)
            self.assertNotIn("othing is keyed", out, route)
        a._cmp["stage"] = "pick"
        self.assertIn("6a: RADIO MAY BE KEYED: gale-key exit 5", screen().splitlines()[0])

    # -- k: checks before the question --

    def test_prompt_names_wav_mode_length(self):
        """The y question names the WAV, its mode and length, the DUMMY LOAD, and gale-key's
        summary from prepare: the channel's label, the world and the PTT method. Never a
        frequency."""
        self.queue_wav("20261123T000100Z-1200S")
        gt, a = self.term()
        asked = []
        gt.key6a_start(a, lambda text: asked.append(text) or "n")
        self.assertEqual(len(asked), 1)
        for want in ("20261123T000100Z-1200S.wav", "1200S", "0.4 s", "DUMMY LOAD", self.CHANNEL, "mars world",
                     "PTT rts"):
            self.assertIn(want, asked[0])
        self.assertNotIn(str(FREQ), asked[0])
        self.assertIsNone(a._key_job)
        prep = self.svc.prepares()
        self.assertEqual(len(prep), 1)
        self.assertEqual({k: prep[0][k] for k in ("kind", "world", "channel", "control", "final")},
                         {"kind": "bench", "world": "mars", "channel": self.CHANNEL, "control": "local",
                          "final": False})

    def test_incomplete_wav_refused(self):
        self.queue_wav("20261123T000100Z-1200S", complete=False)  # no gale-tx summary yet
        gt, a = self.term()
        gt.key6a_start(a, lambda text: self.fail("asked about an incomplete WAV"))
        self.assertIn("nothing complete is queued", a._send_msg)
        self.assertEqual(self.svc.prepares(), [])

    def test_refused_while_gale_tx_writes(self):
        self.queue_wav()
        gt, a = self.term()
        a._send_job = {"base": "x"}
        gt.key6a_start(a, lambda text: self.fail("asked while gale-tx writes"))
        self.assertIn("gale-tx is still writing", a._send_msg)

    def test_refused_while_gale_voice_writes(self):
        self.queue_wav()
        gt, a = self.term()
        a._voice_job = {"base": "x"}
        gt.key6a_start(a, lambda text: self.fail("asked while gale-voice writes"))
        self.assertIn("still writing", a._send_msg)

    def test_no_channel_refuses(self):
        """The radio's channel comes from the core's radio_channel, never typed. Null, missing, no
        core, or a channel of another world: no prepare, no question, no key, and the reason."""
        self.queue_wav()
        for case, rc, core, want in (
                ("null", {"label": None, "world": None, "since": None, "source": "tuner_channel"}, True,
                 "the radio's channel is not known to the station (not set since the core started)"),
                ("missing", None, True,
                 "the radio's channel is not known to the station (not set since the core started)"),
                ("no core", self.radio_channel, False,
                 "the radio's channel is not known: no message core (--core-port) to ask"),
                ("other world", dict(self.radio_channel, world="amateur"), True,
                 "the radio's channel is a amateur channel, and this station transmits in mars")):
            with self.subTest(case=case):
                self.radio_channel = rc
                gt, a = self.term(core=core)
                self.assertFalse(gt.key6a_offered(a))
                self.assertIn(want, self.text(gt, a))
                gt.key6a_start(a, lambda text: self.fail("asked with no channel"))
                self.assertIn("6a: not keyed: " + want, a._send_msg)
                self.assertIsNone(a._key_job)
        self.assertEqual(self.svc.prepares(), [])
        self.assertEqual(self.svc.keys(), [])

    def test_refused_prepare_shows_reason(self):
        """Every gale-key refusal shows its reason as it comes: no question, no key."""
        self.svc.prepare_refusal = (2, "EMCON is on: nothing is keyed")
        self.queue_wav()
        gt, a = self.term()
        gt.key6a_start(a, lambda text: self.fail("asked after a refused prepare"))
        self.assertEqual(a._send_msg, "6a: not keyed: gale-key refused (exit 2): EMCON is on: nothing is keyed")
        self.assertTrue(a._send_err)
        self.assertIsNone(a._key_job)
        self.assertEqual(self.svc.keys(), [])

    def test_service_down_means_no_key(self):
        """The service not answering prepare: shown plainly, no question, nothing keyed, and no
        fallback to direct keying (no process started). Down between prepare and key: the key never
        reaches it, nothing keyed, and no alarm."""
        self.queue_wav()
        gt, a = self.term()
        self.svc.stop()
        gt.key6a_start(a, lambda text: self.fail("asked with no service"))
        self.assertEqual(a._send_msg, "6a: not keyed: " + gt.KEY6A_NO_SERVICE)
        self.assertIsNone(a._key_job)

        self.svc = FakeKeyService(self.d)
        self.addCleanup(self.svc.stop)
        svc = self.svc

        def ask(text):
            time.sleep(gale_key.CONFIRM_MIN_S + 0.1)
            svc.stop(svc.path)  # the service goes away while the question is up
            return "y"
        gt.key6a_start(a, ask)
        self.poll_done(gt, a)
        self.assertEqual(a._send_msg, "6a: not keyed: " + gt.KEY6A_NO_SERVICE)
        self.assertEqual(a._key_alarm, "")
        self.assertEqual(svc.keys(), [])
        self.assertEqual(self.fake_gale_key_runs(), [])

    # -- k: the operator's y --

    def test_no_confirm_no_key(self):
        """Anything but y: n, Enter, Esc (the prompt gives ""), "yes": the token is dropped unsent."""
        self.queue_wav()
        gt, a = self.term()
        for answer in ("n", "", "yes", "Y y", None):
            with self.subTest(answer=answer):
                gt.key6a_start(a, self.person(answer))
                self.assertIsNone(a._key_job)
                self.assertEqual(a._send_msg, "6a: not keyed")
        self.assertEqual(len(self.svc.prepares()), 5)
        self.assertEqual(self.svc.keys(), [])

    def test_fast_y_is_not_a_person(self):
        """A y under gale-key's 0.5 s after the question shows is not taken: no auto-confirm."""
        self.queue_wav()
        gt, a = self.term()
        gt.key6a_start(a, lambda text: "y")
        self.assertIsNone(a._key_job)
        self.assertIn("6a: not keyed: that y came under 0.5 s after the question", a._send_msg)
        self.assertEqual(self.svc.keys(), [])

    def test_world_change_at_the_question(self):
        """The world checks run before the question and again after the y."""
        self.queue_wav()
        gt, a = self.term()

        def ask(text):
            os.environ["GALE_WORLD"] = "amateur"
            return "y"
        gt.key6a_start(a, ask)
        self.assertIn("6a: not keyed: cross-world refused", a._send_msg)
        self.assertEqual(len(self.svc.prepares()), 1)
        self.assertEqual(self.svc.keys(), [])

    def test_prompt_y_takes_a_lone_y_only(self):
        """The terminal's question: one key; a y alone is y; any other key, Esc, a y with input
        behind it (a paste), or no key in the timeout is No."""
        import gale_term

        class Scr:
            def __init__(self, keys):
                self.keys, self.timeouts = list(keys), []

            def getmaxyx(self):
                return 25, 80

            def move(self, *x):
                pass

            clrtoeol = refresh = move

            def addnstr(self, *x):
                pass

            def timeout(self, ms):
                self.timeouts.append(ms)

            def nodelay(self, on):
                pass

            def getch(self):
                return self.keys.pop(0) if self.keys else -1

        with unittest.mock.patch.object(gale_term.curses, "flushinp", lambda: None):
            for keys, want in (([ord("y")], "y"), ([ord("Y")], "y"), ([], ""), ([27], ""), ([ord("n")], ""),
                               ([10], ""), ([ord("y"), ord("y")], "")):
                with self.subTest(keys=keys):
                    scr = Scr(keys)
                    self.assertEqual(gale_term.prompt_y(scr, "q? ", 1000, gale_term.KEY6A_ASK_S), want)
                    self.assertEqual(scr.timeouts[0], int(gale_term.KEY6A_ASK_S * 1000))
                    self.assertEqual(scr.timeouts[-1], 1000)
        self.assertLess(gale_term.KEY6A_ASK_S, gale_key.CONFIRM_TTL_S)

    # -- k: the key --

    def test_key_runs_gale_key_on_newest_wav(self):
        """y: the key goes to the service with the token prepare gave, for the newest queued WAV,
        as a bench key on the radio's channel. No process is started."""
        self.queue_wav("20261123T000000Z-600S")
        newest = self.queue_wav("20261123T000100Z-1200S")
        gt, a = self.term()
        gt.key6a_start(a, self.person("y"))
        self.assertIsNotNone(a._key_job, a._send_msg)
        self.poll_done(gt, a)
        self.assertIsNone(a._key_job)
        self.assertFalse(a._send_err, a._send_msg)
        self.assertEqual(a._send_msg, "6a: keyed 20261123T000100Z-1200S.wav for 0.4 s, PTT off sent")
        (prep,), (key,) = self.svc.prepares(), self.svc.keys()
        self.assertEqual(key["token"], "faketoken1")
        self.assertEqual({k: v for k, v in key.items() if k not in ("cmd", "token")},
                         {k: v for k, v in prep.items() if k != "cmd"})
        self.assertEqual(key["wav"], newest)
        self.assertEqual((key["kind"], key["channel"], key["world"]), ("bench", self.CHANNEL, "mars"))
        self.assertEqual(self.svc.unkeys, [])

    def test_token_never_reused(self):
        """Each k gets its own token from its own prepare and sends it once; a token whose
        question was answered No is never sent; a second key never carries a spent token."""
        self.queue_wav()
        gt, a = self.term()
        gt.key6a_start(a, self.person("y"))
        self.poll_done(gt, a)
        gt.key6a_start(a, self.person("n"))
        gt.key6a_start(a, self.person("y"))
        self.poll_done(gt, a)
        self.assertEqual([r["token"] for r in self.svc.keys()], ["faketoken1", "faketoken3"])
        self.assertEqual(len(self.svc.prepares()), 3)
        self.assertNotIn("faketoken", json.dumps(vars(a), default=str))
        self.assertFalse(a._send_err, a._send_msg)

    def test_ctrl_c_forwarded_as_sigint(self):
        """Ctrl-C while keyed: gale-term sends unkey to the service's unkey socket, which cuts the
        key (exit 4, PTT off sent). No signal and no process: the key is the service's."""
        self.svc.key_mode = "hold"
        self.queue_wav()
        gt, a = self.term()
        gt.key6a_start(a, self.person("y"))
        self.assertTrue(self.svc.keyed.wait(10))
        gt.key6a_interrupt(a)
        self.assertEqual(self.svc.unkeys, [{"cmd": "unkey"}])
        self.assertIn("6a: Ctrl-C: gale-key unkeyed: PTT off sent", a._send_msg)
        self.poll_done(gt, a)
        self.assertIsNone(a._key_job)
        self.assertEqual(a._send_msg, "6a: gale-key exit 4: cut by an unkey request")
        self.assertEqual(a._key_alarm, "")
        self.assertEqual(self.fake_gale_key_runs(), [])

    def test_killed_gale_key_runs_unkey_and_warns(self):
        """The service gone mid-key (no reply), or PTT off not sent (exit 5): unkey through the
        service and raise the alarm. With the unkey socket not answering too: the documented
        fallback, gale-key --unkey, and nothing else."""
        for mode, unkey_up, how, unkeyed in (
                ("drop", True, "gale-key gave no reply", "gale-key unkeyed: PTT off sent"),
                ("exit5", True, "gale-key exit 5: PTT OFF COULD NOT BE SENT", "gale-key unkeyed: PTT off sent"),
                ("drop", False, "gale-key gave no reply",
                 "the unkey socket did not answer; gale-key --unkey sent PTT off")):
            with self.subTest(mode=mode, unkey_up=unkey_up):
                self.svc.stop()
                self.svc = FakeKeyService(self.d)
                self.addCleanup(self.svc.stop)
                self.svc.key_mode = mode
                if not unkey_up:
                    self.svc.stop(self.svc.upath)
                self.queue_wav()
                gt, a = self.term()
                self.popen.stop()  # the fallback runs gale-key --unkey (the fake): the one process allowed
                try:
                    gt.key6a_start(a, self.person("y"))
                    self.poll_done(gt, a)
                finally:
                    self.popen.start()
                self.assertIn("RADIO MAY BE KEYED", a._key_alarm)
                self.assertIn(how, a._key_alarm)
                self.assertIn(unkeyed, a._key_alarm)
                self.assertTrue(a._send_err)
                self.assertEqual(len(self.svc.unkeys), 1 if unkey_up else 0)
                runs = self.fake_gale_key_runs()
                if unkey_up:
                    self.assertEqual(runs, [])
                else:
                    self.assertEqual(runs, [f"--unkey --unkey-socket {self.svc.upath}"])
                self.assertIn("RADIO MAY BE KEYED", self.text(gt, a))

    def test_quit_while_keyed_unkeys(self):
        """Quitting during a key: unkey through the service, wait for the reply, keep the result."""
        self.svc.key_mode = "hold"
        self.queue_wav()
        gt, a = self.term()
        gt.key6a_start(a, self.person("y"))
        self.assertTrue(self.svc.keyed.wait(10))
        gt.key6a_stop(a)
        self.assertIsNone(a._key_job)
        self.assertEqual(self.svc.unkeys, [{"cmd": "unkey"}])
        self.assertEqual(a._exit_note, "6a: gale-key exit 4: cut by an unkey request")

    def test_no_direct_keyer_left(self):
        """gale-term holds no path that runs gale-key as a keyer and no stale host list."""
        with open(os.path.join(REPO, "tools", "gale_term.py")) as f:
            src = f.read()
        for gone in ("--dummy-load", "KEY_HOSTS", "host_allowed", "interlock_state", '"--wav"', "--bench"):
            self.assertNotIn(gone, src)


class RlsuGate(unittest.TestCase):
    """rlsu_gate, a prepared RLSU reply's wait at its PTT for the controller's go (ale_ctl rlsu_ready), against a
    stand-in controller socket that answers each rlsu_reply ask with the next of its answers (the last repeats).
    The listen times are made up, in ms after the call's end."""

    LISTEN = {"clear": False, "until_ms": None, "quiet_since_ms": 440.0, "quiet_end_ms": 880.0,
              "max_dbfs": -45.5, "busy_dbfs": -46.0}

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gk-rlsu.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.path = os.path.join(self.d, "rx.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(8)
        self.answers, self.asked, self.stop = [], [], False
        t = threading.Thread(target=self.serve, daemon=True)
        t.start()
        self.addCleanup(lambda: (setattr(self, "stop", True), t.join(2), self.srv.close()))

    def serve(self):
        self.srv.settimeout(0.05)
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except OSError:
                continue
            with c:
                buf = b""
                while b"\n" not in buf:
                    d = c.recv(4096)
                    if not d:
                        break
                    buf += d
                self.asked.append((time.time(), json.loads(buf.split(b"\n", 1)[0])))
                a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
                c.sendall(json.dumps(a).encode() + b"\n")

    def gate(self, target_in=0.15, clock=time):
        o = types.SimpleNamespace(hc=types.SimpleNamespace(rx_socket=self.path), unkey_poll=lambda: False)
        now = clock.time()
        sched = {"frame": "7", "target": now + target_in, "latest": now + target_in + 0.092}
        return gale_key.Service.rlsu_gate(o, sched, CLAIM), sched, clock.time()

    def missed_deadline(self, listen):
        # Test the deadline decision independently of the socket transport.
        # The other gate tests still exercise requests over the fake socket.
        now = time.time()

        def advance(seconds):
            nonlocal now
            now += seconds

        def read_clock():
            return now

        clock = types.SimpleNamespace(time=read_clock, monotonic=read_clock, sleep=advance)
        reply = {"ok": True, "ready": False, "listen": listen}
        with unittest.mock.patch.object(gale_key, "time", clock), \
                unittest.mock.patch.object(gale_key, "rx_radio", return_value=reply):
            return self.gate(clock=clock)

    def test_a_go_keys_at_the_reply_s_target_less_the_ptt_lead(self):
        self.answers = [{"ok": True, "ready": True, "listen": self.LISTEN}]
        why, sched, at = self.gate()
        self.assertIsNone(why)
        self.assertEqual(self.asked[0][1], dict(gale_key.RX_REQUEST, rlsu_reply="7", claim=CLAIM))
        self.assertGreaterEqual(self.asked[0][0], sched["target"] - gale_key.PTT_SETTLE_S - 0.010 - 0.002,
                                "not asked before the slot's PTT lead")
        self.assertLess(at, sched["target"] - gale_key.PTT_SETTLE_S + 0.03)

    def test_a_busy_listen_takes_the_alternative_reply_at_the_go(self):
        # Table C-XXXI R_Listen: occupied sends CONTINUE, NO_TRAF_CHAN; the controller's go says which one.
        for busy in (True, False):
            with self.subTest(busy=busy):
                self.answers = [{"ok": True, "ready": True, "listen": self.LISTEN, "busy": busy}]
                o = types.SimpleNamespace(hc=types.SimpleNamespace(rx_socket=self.path), unkey_poll=lambda: False,
                                          alt_wav="alt.wav", alt_taken=False)
                now = time.time()
                sched = {"frame": "7", "target": now + 0.1, "latest": now + 0.192}
                self.assertIsNone(gale_key.Service.rlsu_gate(o, sched, CLAIM, o))
                self.assertEqual(o.alt_taken, busy)

    def test_a_missed_deadline_says_what_the_listen_read(self):
        why, sched, at = self.missed_deadline(self.LISTEN)
        self.assertEqual(why, "RLSU reply missed its PTT deadline (listen: clear=no until=- quiet_since=440 ms "
                              "quiet_end=880 ms max 0-0.9 s=-45.5 dBFS busy=-46 dBFS)")
        self.assertGreaterEqual(at, sched["latest"] - gale_key.PTT_SETTLE_S - 0.010 - 0.002)

    def test_a_missed_deadline_with_no_rlsu_clear_says_so(self):
        why, _sched, _at = self.missed_deadline({"rlsu_clear": "absent"})
        self.assertEqual(why, "RLSU reply missed its PTT deadline (listen: RLSU_CLEAR absent)")

    def test_a_cancelled_reply_carries_the_listen_it_last_had(self):
        self.answers = [{"ok": True, "ready": False, "listen": self.LISTEN}, {"ok": False, "ready": None}]
        why, _sched, _at = self.gate()
        self.assertTrue(why.startswith("RLSU reply clearance is unavailable (listen: clear=no "), why)

    def test_a_controller_with_no_listen_gives_the_bare_reason(self):
        self.answers = [{"ok": True, "ready": False}]
        why, _sched, _at = self.gate()
        self.assertEqual(why, "RLSU reply missed its PTT deadline")


if __name__ == "__main__":
    unittest.main()
