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
    directory, a fake PTT port, the fake controller's channel table."""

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
    """The gates, called directly on a Service with the fake PTT port held."""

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
        s.ensure_port()
        self.assertTrue(s.handle({"cmd": "status"}, os.getuid(), os.getpid())["ok"])
        self.assertTrue(s.handle({"cmd": "revoke", "mode": "all"}, os.getuid(), os.getpid())["ok"])
        self.assertTrue(s.handle({"cmd": "unkey"}, os.getuid(), os.getpid())["ok"])
        s.port.close()

    def outsider(self):
        """A service whose every peer is outside the controller's unit."""
        s = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid: "0::/user.slice/x.scope\n")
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
            st = s.status()
        for k in ("world", "transmit_world"):
            self.assertNotIn(k, st)
        self.assertEqual(sorted(st["services"]), ["amateur", "auto-svc", "test-svc"])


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

    def test_from_anyone_else_it_is_refused(self):
        rep = self.s.key(self.order(), os.getuid() + 1, None)  # no peer pid: not the controller
        self.assertIn("no operator confirmation", rep["reason"])
        outsider = gale_key.Service(gale_key.HostConf(self.conf), peer_cgroup_fn=lambda pid: "0::/user.slice/x.scope\\n")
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

    def test_bench_and_first_from_the_controller_still_need_their_token(self):
        self.interlock()
        os.unlink(os.path.join(self.state, gale_key.ON_AIR_NAME))
        for kind, phrase in (("bench", "y"), ("first", "ON AIR")):
            req = {"cmd": "key", "kind": kind, "channel": "TEST2B", "service": "amateur", "tone": 1000,
                   "claim": CLAIM, "confirm": phrase}
            rep = self.h(req)
            self.assertIn("an order with no token is the controller's operator air key", rep["reason"], (kind, rep))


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

    def test_no_grant_refused(self):
        rep = self.key()
        self.assertEqual(rep["exit"], 2)
        self.assertIn("no standing grant for machine in service Auto test service", rep["reason"])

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
