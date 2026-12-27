#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""eng_direct: the engineering kiosk's choices inside the take-over (design v2, section D). The station's own
appliance is stopped (tools/eng_takeover.py), so each choice reaches the radios itself: CAT directly, keys
through tools/eng_gates.py on the guard's held PTT port (Har: draws-send), captures by rsp2-record.

  python3 -I tools/eng_takeover.py enter -- python3 -I tools/eng_direct.py CHOICE [ARGS]

It runs only as the take-over's session (eng_takeover.session(): the guard's environment); outside one it
refuses, exit 2, and touches nothing. scripts/test-menu.sh eN STATION runs it that way.

  e1   PC checks: scripts/m4_measure.sh --pc; with --own-sender where the take-over stops the station's RTP
       sender (Gangleri's gale-rtp-send-ft897d): the sound card row sends the card's stream itself for its window
       (tools/sound_card_ppm.py --own-sender). Har's stream is the Pi's and keeps running. Its report,
       step0-pc.json and step0-pc.txt (--out), stays in the job's scratch beside result.json; the record names it
       and carries its overall and the sound card row (the clean block count among it).
  e2   radio identify: tools/radio_identify.py --cat (Gangleri: the CAT port; Har: rigctld on the unit)
  e3   SDR clips: an unkeyed rsp2-record capture of E3_S; the samples at full scale and the SDR's overloads
       (a station with no SDR of its own: n/a, as tools/sdr_overload.py says it)
  e4   receive passband: tools/rx_passband.py, files only
  e5   radio front end: tools/radio_frontend.py --cat --raw
  e6   LDG tuner read-only walk: tools/ldg_tuner_walk.py --take-over (the guard's port state for gale-key's), then the
       tuner primitive on the LDG, unkeyed: tools/tuner_primitive.py live --take-over (#111)
  e7   TX passband, a 110A burst built by gale_tx.py at -6 dBFS (file only); its transfer over the sent file
  e8   TX passband, make_sweep 300-3000 Hz: tx_passband's sweep reading (edges and top-edge loss) and iq_leak
  e9   PTT timing, a 1000 Hz tone: ptt_timing's reading
  e10  drive level, make_stairs: drive_level's SDR onset, and the radio's meter over CAT where it offers one
  e11  TX chain: each 110A payload mode the opted-in service table lists, built by gale_tx.py, decoded by m110a_rx from
       the capture; a mode passes only when the decoded payload is the payload sent. 2400V is left out:
       tools/gale_melpe.py is a stdin-to-stdout MELPe codec and writes no modem file on its own. 3G ALE is left
       out: a station sends it only in the two-station RLSU step (docs/ale3g.md).
  e13  LDG tune walk: tools/ldg_tune_walk.py --take-over (its carrier is a 1000 Hz tone keyed here)
  e14  issue #132: a 5 s unkeyed lead, then make_sweep 300-3000 Hz at -6 dBFS for 20 s; iq_leak, report only
  e15  issue #133 on a station with its own SDR: it keys the sweep (e15-send's, at 8 kHz) through eng_gates and
       records it on its own SDR in the same session; iq_leak round the key's on time, report only
  e18  RSP leakage into the radio's receive audio, receive only, never a key: for each automatic-control channel
       of the scan plan, the radio tuned to the channel and its receive audio read with the RSP off, with the RSP
       running (build/ale-scan, the station's plan and input, held on the channel's window) and off again; the
       level and the strongest tone of 300-2700 Hz of each, and the difference the RSP makes; report only
  e19  the JITC ALE scan test's rate phase (tools/jitc_scan.py), receive only, never a key: build/ale-scan on the
       station's SDR input visits ten channels, one in each window, at 2 and then 5 channels per second; each
       line PASS, FAIL or NOT MEASURED (exit 2)
  e15-send, e15-record   issue #133's two halves for a keying station with no SDR of its own, and the
       cross-station coupling either way round (tools/eng_pair.py runs them, one on each station; e15-record
       --keyer names the keying station, Har by default)
  e17-hold   e17's held session (tools/eng_pair.py): one take-over for the whole soak. It reads one e15-send or
       e15-record command line per burst on stdin (with --payload and --token), runs it as above, and prints
       {"event": "done", "code": N}; a code other than 0 ends the session, EOF ends it with 0
  own-sdr   outside a take-over, read only: {"own_sdr": true|false}, whether the radio table has a receive-only
       ale-scan row (tools/eng_pair.py asks it first)
  key  --wav W --label L --scratch DIR   one key through eng_gates.key, as a child of a choice above

Every key (e7 to e11, e13, e14) is eng_gates.key() in a child process (`key`), so its signal handlers run in a
main thread and the choice can cut it (SIGTERM: eng_gates unkeys and reads both lines low). An rsp2-record
capture runs through every key, at the recorder's fixed gain (AGC off; LNA: the RSP2's most attenuation, 37 dB
on Hi-Z, and on an RSPdx the state closest to it, src/sdr_model.h fixed_lna; IF gain reduction 59 dB: the
dummy-load leakage stays far under full scale), into the job's scratch
~/greybeard-ale/local/eng/<UTC>/ (0700, never /tmp or the store). Each reading refuses (exit 1, a reason)
when the capture clips, and e9 and e10 when the received level does not follow the drive. Results are kept
there (result.json) and in the step's results file (step0_keyed.RESULTS, one record for every run, its status
ok, red or refused, and a refusal before any run recorded the same way); the capture and every audio cut are deleted with /bin/rm once analysed. A capture that cannot be
analysed is kept, and its path printed.

A station with no SDR of its own (no receive-only ale-scan row in its radio table) refuses e7 to e11, e14 and
e15 (exit 2); its leakage is read by e15-send and e15-record (#133), on the other station's SDR. e13 keys through
eng_gates with no capture: the tune walk reads the tuner and the meter.

Exit: 0 pass or measured; 1 failed (the key ran, the reading did not pass or could not be made); 2 refused,
nothing keyed; 3 a tool or a device did not answer; 5 PTT off not confirmed (the take-over's leave is blocked).
No output, log or file names a call, a frequency, a serial or a port path.
"""
import argparse
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import types

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
SELF = os.path.realpath(__file__)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import eng_gates  # noqa: E402
import eng_takeover  # noqa: E402
import services  # noqa: E402

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_DRIVER, EXIT_PTT = 0, 1, 2, 3, 5
NAME = "eng-direct"
ENG_ROOT = os.path.join(REPO, "local", "eng")
RSP2_RECORD = os.path.join(REPO, "build", "rsp2-record")
# A station's modem binaries sit in the rx-scheduler's bin dir (Gangleri) or the repo's build/rx-bin (Har), in that
# order; docs/live-110a.md. No MIL-STD or STANAG governs this lookup.
MODEM_BIN_DIRS = (os.path.expanduser("~/.local/lib/greybeard-ale/rx-sched/bin"),
                  os.path.join(REPO, "build", "rx-bin"))
TX_ENV = (("GALE_M110A_TX_FILE", "m110a_tx_file"), ("GALE_APPC_TX", "appc_tx"), ("GALE_M110D_TX", "m110d_tx"))
STORE = "/srv/greybeard-store"
BEAT_S = 2.0            # the heartbeat, well inside eng_takeover.HEARTBEAT_STALE_S
LEAD_S = 5.0            # unkeyed capture before every key (iq_leak's and the readings' noise reference)
TAIL_S = 3.0            # after the key's audio
START_WAIT_S = 30.0     # rsp2-record's first samples, from its start
KEY_SLACK_S = 10.0      # the key's gates, its watchdog and its unkey, past the audio
E3_S = 30.0
OUT_RATE = 8000         # the demodulated audio every reading works on
FULL_SCALE = 32767
TONE_HZ, TONE_S, TONE_DBFS = 1000.0, 5.0, -10.0
SWEEP = {"f0": 300.0, "f1": 3000.0, "seconds": 20.0, "level": -10.0}
E14_LEVEL = -6.0
STAIRS = {"tone": 1000.0, "from_dbfs": -30.0, "to_dbfs": -6.0, "step": 2.0, "stair_s": 1.0}
FOLLOW_MIN = 0.5        # dB of received level per dB of drive over the lowest stairs, at least
FOLLOW_STAIRS = 4       # the lowest stairs that judge it
E7_MODE = "600S"
E11_BODY = "STEP 0 TRANSMIT CHAIN {mode} "
QUALITY_CEIL_DB = 40.0  # m110a_rx's quality is 10 log10((1-p)/max(p, 1e-4)): 40 dB is its ceiling, not a reading
CHRONY = ("chronyc", "-c", "tracking")


class Refused(Exception):
    """Nothing keyed (exit 2)."""


class Failed(Exception):
    """The key ran; the reading did not pass or could not be made (exit 1)."""


class Driver(Exception):
    """A tool or a device did not answer (exit 3)."""


class PttUnconfirmed(Exception):
    """PTT off not confirmed (exit 5)."""


def say(*a):
    print(*a, flush=True)


# ---- the session --------------------------------------------------------------------------------

def need_session(env=None):
    s = eng_takeover.session(env)
    if s is None:
        raise Refused("not inside the engineering take-over: run it as eng_takeover.py enter -- (test-menu eN)")
    return s


def beat(session):
    if not session.beat():
        raise Failed("the take-over's guard is gone: stopping")


def sleep_beating(session, seconds, clock=time.monotonic, sleep=time.sleep):
    end = clock() + seconds
    while True:
        beat(session)
        left = end - clock()
        if left <= 0:
            return
        sleep(min(BEAT_S, left))


def session_fds(session):
    return tuple(fd for fd in (session.hb_fd, session.ptt_fd) if fd is not None)


def wait_beating(proc, session, timeout=None, clock=time.monotonic):
    """proc's exit code, beating while it runs; None when timeout passed (proc is left running)."""
    end = None if timeout is None else clock() + timeout
    while True:
        beat(session)
        try:
            return proc.wait(timeout=BEAT_S)
        except subprocess.TimeoutExpired:
            if end is not None and clock() >= end:
                return None


def run_tool(session, argv, popen=subprocess.Popen):
    """A tool of this checkout as part of the session: its stdout and stderr are the session's; it gets the
    heartbeat and the PTT descriptor; the session beats while it runs. Its exit code."""
    p = popen(argv, cwd=REPO, stdin=subprocess.DEVNULL, pass_fds=session_fds(session))
    return wait_beating(p, session)


def job_scratch(root=None, now=None):
    """~/greybeard-ale/local/eng/<UTC>/, made 0700; never under a temp path or the store."""
    root = root or ENG_ROOT
    real = os.path.realpath(root)
    for bad in eng_gates.TEMP_ROOTS + (STORE,):
        if real == bad or real.startswith(bad + "/"):
            raise Refused("the job scratch is under a temp path or the store")
    os.makedirs(root, mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now if now is not None else time.time()))
    path = os.path.join(root, stamp)
    n = 1
    while True:
        try:
            os.mkdir(path, 0o700)
            break
        except FileExistsError:
            n += 1
            path = os.path.join(root, f"{stamp}-{n}")
    os.chmod(path, 0o700)
    return path


def remove(paths, run=subprocess.run):
    """/bin/rm -f on each that exists: the captures and cuts, after the analysis."""
    paths = [p for p in paths if p and os.path.lexists(p)]
    if paths:
        run(["/bin/rm", "-f", "--", *paths], check=False)


def keep_private(paths):
    """Make each kept forensic file that exists owner-only (0600)."""
    for p in paths:
        if p and os.path.lexists(p) and not os.path.islink(p):
            os.chmod(p, 0o600)


def private_write(path, obj):
    """A JSON file in the private record dir, 0600, never following a link."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)


def status_of(code):
    """A record's status: ok, refused (exit 2: nothing was keyed or measured) or red (every other exit)."""
    return "ok" if code == EXIT_OK else ("refused" if code == EXIT_REFUSED else "red")


def record_refusal(choice, station, reason, scratch=None):
    """A refusal outside a measured run, recorded: {choice, station, exit 2, status refused, reason}."""
    try:
        write_record(scratch, {"choice": choice, "station": station, "exit": EXIT_REFUSED, "reason": reason})
    except OSError as e:
        say(f"{choice}: the refusal could not be recorded ({e.strerror})")


def write_record(scratch, rec, name=NAME, results_dir=None):
    """The run's result, kept: result.json in its scratch (0600) and one line in the step's results file."""
    import step0_keyed as s0
    rec = dict(rec, utc=s0.utc(time.time()), status=status_of(rec.get("exit")))
    if rec.get("choice")=="e17" and rec.get("exact") is False:
        rec["status"]="red"
    path = os.path.join(scratch, "result.json") if scratch else None
    if path:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=1)
    s0.write_result(name, rec, results_dir or s0.RESULTS)
    return path


# ---- the radio: CAT, the dial, the channel -----------------------------------------------------

def station_cat():
    """(conf, radios, name, row) of the radio the station's files drive by CAT, as gale-rx reads them."""
    import gale_rx
    import radio_identify
    conf = radio_identify.station_conf()
    try:
        radios = gale_rx.load_radio_table(conf["radio-table"], gale_rx.table_owner_uid())
    except gale_rx.Refused as e:
        raise Refused(f"the radio table is refused: {e}")
    name = gale_rx.cat_radio_of(radios)
    if name is None:
        raise Refused("the radio table names no radio driven by CAT")
    return conf, radios, name, radios[name]


def is_unit(row):
    import gale_rx
    return row["driver"] == gale_rx.UNIT_DRIVER


def open_cat(conf, row):
    """The family driver on the CAT port, opened here (gale-rx is stopped in the take-over); every frame passes
    radio_drivers' guard and allow-list. Gangleri only: a radio head's CAT is rigctld on its unit."""
    import gale_rx
    import radio_drivers
    if is_unit(row):
        raise Refused("the radio is the 857Draws unit: its CAT is rigctld on the unit")
    try:
        return gale_rx.open_row_cat(conf, row, conf["scu17-serial"])  # the row's cat_port, else the SCU-17's
    except (gale_rx.Refused, radio_drivers.Refused) as e:
        raise Refused(f"the CAT port: {e}")
    except (OSError, radio_drivers.CatError) as e:
        raise Driver(f"the CAT port did not open ({type(e).__name__})")


def draws_unit(conf):
    import radio_head
    return radio_head.DrawsUnit(os.path.expanduser(conf["draws-upstream-env"]), setfreq=conf["draws-setfreq"])


def read_dial(conf, row):
    """The radio's dial, Hz, read directly (never printed)."""
    import radio_drivers
    try:
        if is_unit(row):
            return int(draws_unit(conf).identify()["hz"])
        drv = open_cat(conf, row)
        try:
            return int(drv.read()[0])
        finally:
            drv.close()
    except (radio_drivers.CatError, radio_drivers.Refused) as e:
        raise Driver(f"the dial was not read: {e}")


def bench_service(directory=None, owner_uid=0):
    try:
        return services.step0_service(directory, owner_uid)["service"]
    except services.ServiceError as e:
        raise Refused(str(e)) from e


def channel_at(conf, hz):
    """Find the current dial in the opted-in service's USB channels."""
    import channels
    import gale_rx
    owner_uid = gale_rx.table_owner_uid()
    svc = bench_service(conf.get("services-dir") or None, owner_uid)
    tables = channels.load_all(conf.get("channels-dir") or None, owner_uid=owner_uid)
    row = channels.find(tables, svc, dial_hz=hz)
    if row is None or row.get("mode") != "USB":
        raise Refused(f"the radio's dial is not on a {svc} USB channel of the channel table: set it to one")
    return row["label"], row["dial_hz"]


def label_dial(conf, label):
    """The channel table's dial for a USB label of the opted-in service."""
    import channels
    import gale_rx
    owner_uid = gale_rx.table_owner_uid()
    svc = bench_service(conf.get("services-dir") or None, owner_uid)
    row = channels.find(channels.load_all(conf.get("channels-dir") or None, owner_uid=owner_uid),
                        svc, label=label)
    if row is None or row.get("mode") != "USB":
        raise Refused(f"channel {label} is not a {svc} USB channel of the channel table")
    return int(row["dial_hz"])


def has_own_sdr():
    """True when the radio table has a receive-only ale-scan row: the station's own SDR (an RSP2 or an RSPdx)."""
    import step0_keyed as s0
    try:
        with open(s0.RADIOS, encoding="utf-8") as f:
            rows = json.load(f).get("radios") or []
    except (OSError, ValueError, AttributeError):
        return False
    return any(isinstance(r, dict) and r.get("transmit") is False and r.get("receive") is True
               and r.get("driver") == s0.SCANNER_DRIVER for r in rows)


def table_sdr_input():
    """The SDR input the radio table names (tools/sdr_input.py), or None for the model's default. Refused when
    the table's column cannot be read: rsp2-record then listens on no input the table did not name."""
    import step0_keyed as s0
    import sdr_input
    try:
        return sdr_input.sdr_input(s0.RADIOS)
    except sdr_input.Refused as e:
        raise Refused(str(e))


# e3's --input: the A/C comparison on the RSPdx (Alex, 2026-12-05: "Test a and c"). For that run only: the
# scanner keeps the radio table's input. B is not offered: it is the RSPdx-R2's bias-T input.
E3_INPUTS = ("A", "C")


def need_own_sdr(session):
    """By the station's radio table, never its name: the station that has the SDR row records on it."""
    if not has_own_sdr():
        raise Refused("this station has no SDR of its own to read its leakage: e15 (#133) reads it on the other "
                      "station's SDR")


def chrony_offset(run=subprocess.run, argv=CHRONY):
    """chronyc's System time field (seconds), as it prints it; None when it cannot be read. Reported only."""
    try:
        p = run(list(argv), capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
        return float(p.stdout.strip().splitlines()[0].split(",")[4]) if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, IndexError, ValueError):
        return None


# ---- the recorder ---------------------------------------------------------------------------------

class Recorder:
    """rsp2-record into the job's scratch, at its fixed gain, through a key."""

    def __init__(self, scratch, dial_hz, seconds, name="capture", exe=None, popen=subprocess.Popen, antenna=None):
        self.scratch, self.dial_hz, self.seconds, self.name = scratch, int(dial_hz), float(seconds), name
        # The input: the one given (e3's --input), else the radio table's, else none (the model's default).
        self.antenna = antenna or table_sdr_input()
        self.exe, self.popen = exe or RSP2_RECORD, popen
        self.cs16 = os.path.join(scratch, name + ".cs16")
        self.json = os.path.join(scratch, name + ".json")
        self.log = os.path.join(scratch, name + ".log")
        self.proc, self.started = None, None

    def argv(self):
        return [self.exe, "--out-dir", self.scratch, "--name", self.name, "--dial-hz", str(self.dial_hz),
                "--seconds", f"{self.seconds:g}", "--ifgr", "59"] + (["--antenna", self.antenna] if self.antenna else [])

    def start(self, session, clock=time.monotonic):
        if not os.access(self.exe, os.X_OK):
            raise Refused("rsp2-record is not built in this checkout (build/rsp2-record)")
        with open(self.log, "wb") as lf:
            self.proc = self.popen(self.argv(), cwd=REPO, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf)
        end = clock() + START_WAIT_S
        while True:
            beat(session)
            rc = self.proc.poll()
            if rc is not None:
                if rc == 2:
                    raise Refused(f"rsp2-record refused (exit 2): {self.tail()}")
                raise Driver(f"rsp2-record ended before it recorded (exit {rc}): {self.tail()}")
            if os.path.exists(self.cs16) and os.path.getsize(self.cs16) > 0:
                self.started = time.time()
                return
            if clock() > end:
                self.stop()
                raise Driver(f"rsp2-record wrote nothing within {START_WAIT_S:g} s")
            time.sleep(0.2)

    def tail(self):
        try:
            with open(self.log, encoding="utf-8", errors="replace") as f:
                return (f.read().strip().splitlines() or ["no output"])[-1][:200]
        except OSError:
            return "no output"

    def wait(self, session):
        rc = wait_beating(self.proc, session, timeout=self.seconds + 30)
        if rc is None:
            self.stop()
            rc = self.proc.returncode
        return rc

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)  # rsp2-record keeps a cut-short capture, complete false
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def sidecar(self):
        try:
            with open(self.json, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            raise Failed("the capture has no readable sidecar")

    def files(self):
        return [self.cs16, self.json, self.log]


# ---- the I/Q: clips and USB audio -----------------------------------------------------------------

def clip_count(path, chunk=1 << 20):
    """(complex samples, those with I or Q at full scale) in a CS16 file."""
    import numpy as np
    n = clipped = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk * 4)
            if len(b) < 4:
                break
            v = np.frombuffer(b[:len(b) // 4 * 4], dtype="<i2").reshape(-1, 2)
            full = (v >= FULL_SCALE) | (v <= -FULL_SCALE - 1)
            clipped += int(np.count_nonzero(full.any(axis=1)))
            n += v.shape[0]
    return n, clipped


def decimation(rate, out_rate):
    d = rate / out_rate
    if abs(d - round(d)) > 1e-9:
        raise Failed(f"the capture's rate is not a whole multiple of {out_rate} Hz")
    d, out = int(round(d)), []
    for f in (10, 8, 5, 4, 3, 2):
        while d % f == 0 and d > 1:
            out.append(f)
            d //= f
    if d != 1:
        raise Failed("the capture's rate does not divide down to the audio rate")
    return out


def demod_usb(path, rate, offset_hz, out_rate=OUT_RATE, chunk=1 << 20, beat_fn=None):
    """The upper sideband at the dial, as audio at out_rate (float, full scale 1.0). The tuner sits at
    dial + offset, so the dial is at -offset in the capture: it is mixed to 0 Hz and decimated in stages to
    2 * out_rate, complex; the band 0 to out_rate/2 alone is kept (mixed down by out_rate/4, low-passed,
    mixed back), so the lower sideband does not fold onto the audio; the real part is then decimated by 2."""
    import numpy as np
    from scipy.signal import butter, sosfilt, sosfilt_zi
    mid = 2 * out_rate
    stages, fs = [], float(rate)
    for d in decimation(rate, mid):
        nxt = fs / d
        sos = butter(8, 0.45 * nxt / (fs / 2), output="sos")
        stages.append({"d": d, "sos": sos, "zi": sosfilt_zi(sos).astype(complex) * 0, "pos": 0})
        fs = nxt
    q = out_rate / 4.0
    ssb = butter(10, 0.95 * q / (mid / 2), output="sos")
    ssb_zi = sosfilt_zi(ssb).astype(complex) * 0
    dec = butter(8, 0.45 * out_rate / (mid / 2), output="sos")
    dec_zi, dec_pos = sosfilt_zi(dec) * 0, 0
    out, n0, m0 = [], 0, 0
    w = 2 * np.pi * offset_hz / rate
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk * 4)
            if len(b) < 4:
                break
            if beat_fn:
                beat_fn()
            v = np.frombuffer(b[:len(b) // 4 * 4], dtype="<i2").astype(np.float64).reshape(-1, 2)
            z = (v[:, 0] + 1j * v[:, 1]) / 32768.0
            z = z * np.exp(1j * w * (n0 + np.arange(z.size)))
            n0 += z.size
            for st in stages:
                y, st["zi"] = sosfilt(st["sos"], z, zi=st["zi"])
                k = (-st["pos"]) % st["d"]
                st["pos"] += z.size
                z = y[k::st["d"]]
            rot = np.exp(-2j * np.pi * q * (m0 + np.arange(z.size)) / mid)
            m0 += z.size
            y, ssb_zi = sosfilt(ssb, z * rot, zi=ssb_zi)
            r = (y * np.conj(rot)).real
            r, dec_zi = sosfilt(dec, r, zi=dec_zi)
            k = (-dec_pos) % 2
            dec_pos += r.size
            out.append(r[k::2])
    return np.concatenate(out) if out else np.zeros(0)


def capture_audio(rec, session, need_complete=True):
    """(audio, rate, start_unix, sidecar) of a finished capture; Failed when it clips or is cut short."""
    side = rec.sidecar()
    if need_complete and side.get("complete") is not True:
        raise Failed(f"the capture was cut short ({side.get('reason') or 'no reason'})")
    if side.get("lost_samples") or side.get("unsized_gaps"):
        raise Failed("the capture lost samples")
    n, clipped = clip_count(rec.cs16)
    if clipped or side.get("overloads"):
        raise Failed(f"the capture clips ({clipped} of {n} samples at full scale, {side.get('overloads')} RSP2 "
                     "overloads): its gain is too high for the leakage")
    x = demod_usb(rec.cs16, float(side["rate"]), float(side["centre_offset_hz"]), beat_fn=lambda: beat(session))
    return x, OUT_RATE, float(side["start_unix"]), side


def write_audio(path, x, rate=OUT_RATE):
    """x (full scale 1.0) as 16-bit PCM, scaled so its peak sits at -3 dBFS."""
    import numpy as np
    from scipy.io import wavfile
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    y = x * (0.7071 / peak) if peak > 0 else x
    wavfile.write(path, rate, np.clip(np.round(y * 32767), -32768, 32767).astype("<i2"))


# ---- the waveforms --------------------------------------------------------------------------------

def wav_of(path, x, rate=None):
    import gale_key
    gale_key.write_wav(path, x, rate or gale_key.OUT_RATE)
    return path


def tone_wav(scratch, hz=TONE_HZ, seconds=TONE_S, dbfs=TONE_DBFS):
    import gale_key
    return wav_of(os.path.join(scratch, "tone.wav"), gale_key.make_tone(hz, seconds, dbfs))


def sweep_wav(scratch, f0, f1, seconds, dbfs):
    import gale_key
    return wav_of(os.path.join(scratch, "sweep.wav"), gale_key.make_sweep(f0, f1, seconds, dbfs))


def stairs_wav(scratch, s=STAIRS):
    import gale_key
    return wav_of(os.path.join(scratch, "stairs.wav"),
                  gale_key.make_stairs(s["tone"], s["from_dbfs"], s["to_dbfs"], s["step"], s["stair_s"]))


def modem_bin(binary):
    """The first executable `binary` in MODEM_BIN_DIRS, or None."""
    for d in MODEM_BIN_DIRS:
        p = os.path.join(d, binary)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def gale_tx_wav(scratch, mode, payload, service, run=subprocess.run, waveform="110a"):
    """gale_tx.py's 110A burst of payload in mode, file only, at -6 dBFS: its path (8 kHz)."""
    src = os.path.join(scratch, f"payload-{mode}.bin")
    out = os.path.join(scratch, f"burst-{mode}.wav")
    with open(src, "wb") as f:
        f.write(payload)
    env = dict(os.environ)
    for var, binary in TX_ENV:
        if var not in env:
            found = modem_bin(binary)
            if found:
                env[var] = found
    p = run([sys.executable, "-I", os.path.join(HERE, "gale_tx.py"), "--waveform", waveform, "--mode", mode,
             "--level-dbfs=-6", "--service", service, "--in", src, "--out", out],
            capture_output=True, text=True, timeout=120, env=env)
    if p.returncode != 0 or not os.path.isfile(out):
        raise Driver(f"gale_tx.py did not build the {mode} burst (exit {p.returncode})")
    return out


def wav_seconds(path):
    import wave
    with wave.open(path, "rb") as w:
        return w.getnframes() / w.getframerate()


# ---- the key, as a child ---------------------------------------------------------------------------

class Key:
    """eng_gates.key() in a child process (`eng_direct.py key`): its own main thread for eng_gates' signal
    handlers; cut() sends SIGTERM, and eng_gates unkeys and reads both lines low."""

    def __init__(self, session, wav, label, scratch, popen=subprocess.Popen):
        self.session, self.wav, self.label, self.scratch, self.popen = session, wav, label, scratch, popen
        self.proc, self.lines, self.cut_why = None, [], None

    def argv(self):
        return [sys.executable, "-I", SELF, "key", "--wav", self.wav, "--label", self.label, "--scratch",
                self.scratch]

    def start(self):
        self.proc = self.popen(self.argv(), cwd=REPO, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                               pass_fds=session_fds(self.session))
        t = threading.Thread(target=self._read, daemon=True)
        t.start()
        self._reader = t
        return self

    def _read(self):
        for ln in self.proc.stdout:
            self.lines.append(ln)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def cut(self, why):
        self.cut_why = self.cut_why or why
        if self.alive():
            self.proc.send_signal(signal.SIGTERM)

    def wait(self):
        """(exit code, the child's result {"code", "why", "last"})."""
        rc = wait_beating(self.proc, self.session)
        self._reader.join(5)
        info = {}
        for ln in reversed(self.lines):
            try:
                info = json.loads(ln)
                break
            except ValueError:
                continue
        return rc, info


def key_once(session, wav, label, scratch, monitor=None, key_cls=None):
    key_cls = key_cls or Key
    k = key_cls(session, wav, label, scratch).start()
    if monitor is not None:
        monitor(k)
    rc, info = k.wait()
    return rc, info, k


def keyed_capture(session, scratch, conf, label, dial_hz, wav, monitor=None, recorder_cls=None,
                  key_cls=None, station=None):
    """Every gate checked, then the capture, LEAD_S unkeyed, one key of wav, the capture's end.
    (recorder, the key's result). Raises Refused (nothing keyed), PttUnconfirmed, or Failed (a cut key)."""
    st = station or make_station(session, conf)
    code, why = eng_gates.check(st, wav, label)
    if code != eng_gates.EXIT_OK:
        raise Refused(why)
    rec = (recorder_cls or Recorder)(scratch, dial_hz, LEAD_S + wav_seconds(wav) + TAIL_S + KEY_SLACK_S)
    rec.start(session)
    try:
        sleep_beating(session, LEAD_S)
        rc, info, k = key_once(session, wav, label, scratch, monitor, key_cls)
    except BaseException:
        rec.stop()
        raise
    if rc == EXIT_PTT:
        rec.stop()
        remove(rec.files())
        raise PttUnconfirmed(info.get("why") or "PTT off not confirmed")
    if rc in (eng_gates.EXIT_REFUSED, eng_gates.EXIT_INTERLOCK, eng_gates.EXIT_LOCKED):
        rec.stop()
        remove(rec.files())
        raise Refused(info.get("why") or f"the key was refused (exit {rc})")
    if rc != EXIT_OK:
        rec.stop()
        remove(rec.files())
        raise Failed((k.cut_why or info.get("why") or f"the key ended with exit {rc}") + "; PTT off confirmed")
    rec.wait(session)
    return rec, info


def make_station(session, conf=None):
    """eng_gates' station for this session: Gangleri on the guard's held port, Har through its unit."""
    import gale_rx
    import radio_identify
    if session.station not in ("gangleri", "har"):
        raise Refused(f"no station {session.station!r}")
    if conf is None:
        conf = radio_identify.station_conf()
    tables = {"services_dir": conf.get("services-dir") or None,
              "channels_dir": conf.get("channels-dir") or None,
              "owner_uid": gale_rx.table_owner_uid()}
    if session.station == "gangleri":
        return eng_gates.Gangleri(session, **tables)
    unit = draws_unit(conf)
    return eng_gates.Har(session, unit, **tables)


def cmd_key(a, env=None):
    """The child: one eng_gates.key; the last stdout line is {"code", "why", "last"}."""
    s = need_session(env)
    st = make_station(s)
    code, why = eng_gates.key(st, a.wav, a.label, a.scratch)
    say(json.dumps({"code": code, "why": why, "last": st.last}))
    return code


# ---- the choices ----------------------------------------------------------------------------------

def py(tool, *args):
    return [sys.executable, "-I", os.path.join(HERE, tool), *args]


def stops_own_sender(station):
    """True when the take-over stops this station's own RTP sender (the stream sound_card_ppm reads)."""
    return any(u.startswith("gale-rtp-send") for _, u in eng_takeover.PLAN.get(station, ()))


E1 = "e1 PC checks"


def c_e1(s, a):
    """m4_measure.sh --pc --out the job's scratch: step0-pc.json and step0-pc.txt kept there with result.json, and
    one record in the step's results file, whatever the exit. The script's exit stands; a run that wrote no report
    is exit 3. A scratch that cannot be made is main's refusal (exit 2, recorded there)."""
    scratch = job_scratch()
    code = run_tool(s, [os.path.join(REPO, "scripts", "m4_measure.sh"), "--pc", "--out", scratch,
                        *(["--own-sender"] if stops_own_sender(s.station) else [])])
    report = os.path.join(scratch, "step0-pc.json")
    rec = {"choice": E1, "station": s.station}
    try:
        with open(report, encoding="utf-8") as f:
            rep = json.load(f)
        rows = rep.get("rows") or {}
        rec.update(report=report, overall=rep.get("overall"), sound_card=rows.get("sound_card"))
        reason = f"Step 0 PC: {rep.get('overall')}"
    except (OSError, ValueError) as e:
        reason = f"no step0-pc.json in the job's scratch ({getattr(e, 'strerror', None) or e})"
        code = code or EXIT_DRIVER
    rec.update(exit=code, reason=reason)
    try:
        write_record(scratch, rec)
    except OSError as e:
        say(f"{E1}: the result could not be written ({e.strerror})")
    say(f"{E1}: exit {code}: {reason}; kept in {scratch}")
    return code


def c_e2(s, a):
    return run_tool(s, py("radio_identify.py", "--cat"))


def c_e4(s, a):
    return run_tool(s, py("rx_passband.py", *(["--since", a.since] if a.since else [])))


def c_e5(s, a):
    return run_tool(s, py("radio_frontend.py", "--cat", "--raw"))


def c_e6(s, a):
    code = run_tool(s, py("ldg_tuner_walk.py", "--take-over"))
    if code != 0:
        return code
    # the tuner primitive (#111) through the LDG, unkeyed, into the dummy load: it runs after the read-only walk has
    # confirmed ANT1 and RF off
    return run_tool(s, py("tuner_primitive.py", "live", "--take-over"))


def c_e13(s, a):
    return run_tool(s, py("ldg_tune_walk.py", "--take-over"))


class Run:
    """One measuring choice: its scratch, the radio's channel, the result record, the captures' removal."""

    def __init__(self, s, what, recorder_cls=None, key_cls=None):
        self.s, self.what = s, what
        self.recorder_cls, self.key_cls = recorder_cls or Recorder, key_cls or Key
        self.scratch = job_scratch()
        self.rec = {"choice": what, "station": s.station}
        self.trash = []
        self.keep = []   # forensic files left in the record dir, made 0600 at the finish
        self.final = []  # callables(rec) run before the record is written, each guarded

    def channel(self):
        self.conf, _radios, _name, self.row = station_cat()
        self.label, self.dial_hz = channel_at(self.conf, read_dial(self.conf, self.row))
        return self.label, self.dial_hz

    def key(self, wav, monitor=None):
        self.trash.append(wav)
        r, info = keyed_capture(self.s, self.scratch, self.conf, self.label, self.dial_hz, wav, monitor,
                                self.recorder_cls, self.key_cls)
        self.trash.extend(r.files())
        self.rec.setdefault("keys", []).append({"code": 0, "last": info.get("last")})
        return r, info

    def finish(self, code, reason):
        self.rec.update(exit=code, reason=reason)
        for fn in self.final:
            try:
                fn(self.rec)
            except Exception as e:  # noqa: BLE001 - the forensic summary never decides the run
                self.rec.setdefault("forensic_error", type(e).__name__)
        keep_private(self.keep)
        try:
            write_record(self.scratch, self.rec)
        except OSError as e:
            say(f"{self.what}: the result could not be written ({e.strerror})")
            if self.rec.get("choice")=="e17" and code==EXIT_OK:
                code=EXIT_DRIVER
        if code == EXIT_DRIVER and any(p.endswith(".cs16") and os.path.exists(p) for p in self.trash):
            kept = [p for p in self.trash if p.endswith(".cs16")]
            say(f"{self.what}: the capture is kept, not analysed: {', '.join(kept)}")
            self.trash = [p for p in self.trash if not p.endswith((".cs16", ".json", ".log"))]
        remove(self.trash)
        say(f"{self.what}: exit {code}: {reason}")
        return code


def measured(what, s, body, **kw):
    """Run body(run) -> (code, reason); every exception mapped to its exit, every outcome recorded."""
    try:
        r = Run(s, what, **kw)
    except Refused as e:
        record_refusal(what, s.station, f"refused: {e}")
        say(f"{what}: exit 2: refused: {e}")
        return EXIT_REFUSED
    import step0_keyed as s0
    try:
        try:
            code, reason = body(r)
        except s0.Refused as e:
            raise Refused(str(e))
        except s0.Failed as e:
            raise Failed(str(e))
        except s0.Driver as e:
            raise Driver(str(e))
    except Refused as e:
        code, reason = EXIT_REFUSED, f"refused: {e}"
    except PttUnconfirmed as e:
        code, reason = EXIT_PTT, f"{e}; PTT OFF NOT CONFIRMED: switch the radio off"
    except Failed as e:
        code, reason = EXIT_FAIL, f"failed: {e}"
    except Driver as e:
        code, reason = EXIT_DRIVER, f"driver: {e}"
    except Exception as e:  # noqa: BLE001 - a defect: recorded, the capture kept, one line
        code, reason = EXIT_DRIVER, f"driver: {type(e).__name__}: {e}"[:300]
    return r.finish(code, reason)


def c_e3(s, a, **kw):
    if not has_own_sdr():
        say("e3 SDR clips: PASS n/a: the station has no SDR of its own")
        return EXIT_OK

    def body(r):
        conf, _x, _n, row = station_cat()
        rec = r.recorder_cls(r.scratch, read_dial(conf, row), E3_S, antenna=getattr(a, "input", None))
        r.rec.update(input=rec.antenna or "default", input_from="--input" if getattr(a, "input", None) else "radio table")
        rec.start(s)
        r.trash.extend(rec.files())
        rec.wait(s)
        side = rec.sidecar()
        n, clipped = clip_count(rec.cs16)
        r.rec.update(samples=n, clipped=clipped, overloads=side.get("overloads"), seconds=side.get("seconds"))
        if clipped or side.get("overloads"):
            return EXIT_FAIL, f"FAIL {clipped} of {n} samples at full scale, {side.get('overloads')} SDR overloads"
        return EXIT_OK, f"PASS no sample at full scale in {side.get('seconds')} s; SDR overloads 0"
    return measured("e3 SDR clips", s, body, **kw)


def c_e7(s, a, **kw):
    import numpy as np
    import step0_keyed as s0
    import tx_passband

    def body(r):
        need_own_sdr(s)
        r.channel()
        mode = a.mode or E7_MODE
        facts = s0.station_facts(services_dir=r.conf.get("services-dir") or None)
        if mode not in facts["payload_modes"]:
            raise Refused(f"the {facts['service']} table lists no payload mode {mode}")
        wav = gale_tx_wav(r.scratch, mode, np.random.default_rng(tx_passband.REF_SEED).integers(
            0, 256, tx_passband.REF_BYTES, dtype=np.uint8).tobytes(), facts["service"])
        rate_ref, ref = s0.read_wav(wav)
        live = np.flatnonzero(np.abs(ref) > 1e-4)
        ref = ref[live[0]:live[-1] + 1]
        rec, _info = r.key(wav)
        x, rate, _t0, _side = capture_audio(rec, s)
        try:
            a_, b, na, nb = tx_passband.burst_bounds(x, rate)
            t = tx_passband.transfer(x[a_:b], x[na:nb], ref, rate)
        except s0.Failed as e:
            raise Failed(str(e))
        r.rec.update(mode=mode, **t)
        say(f"MEASURED transfer {mode}: upper -3 dB {t['upper_3db_hz']} Hz, -6 dB {t['upper_6db_hz']} Hz; lower "
            f"-3 dB {t['lower_3db_hz']} Hz, -6 dB {t['lower_6db_hz']} Hz; 2600-3100 vs 1300-2300 Hz: transfer "
            f"{t['top_transfer_db']} dB, received {t['top_received_db']} dB, sent {t['top_sent_db']} dB; burst "
            f"{t['snr_db']} dB over the noise")
        return EXIT_OK, f"measured: upper -6 dB at {t['upper_6db_hz']} Hz, top-edge loss {t['top_transfer_db']} dB"
    return measured("e7 TX passband", s, body, **kw)


def leak_report(rec, f0, f1, seconds, info, out_json, start_unix=None):
    """iq_leak on the capture, its window round the key's start when its times are known. Its exit."""
    import iq_leak
    argv = [rec.cs16, f"--f0={f0:g}", f"--f1={f1:g}", f"--seconds={seconds:g}", "--json", out_json]
    last = (info or {}).get("last") or {}
    if start_unix is not None and last.get("t_on"):
        t = float(last["t_on"]) - start_unix
        # --window takes two values, so no --opt=value: .3f never writes an exponent, and argparse reads a
        # plain negative number (-1.234) as a value
        argv += ["--window", f"{max(0.0, t - 2):.3f}", f"{t + 3:.3f}"]
    return iq_leak.main(argv)


def c_e8(s, a, **kw):
    import step0_keyed as s0
    import tx_passband
    f0, f1, secs, lvl = SWEEP["f0"], SWEEP["f1"], SWEEP["seconds"], SWEEP["level"]

    def body(r):
        need_own_sdr(s)
        r.channel()
        rec, info = r.key(sweep_wav(r.scratch, f0, f1, secs, lvl))
        x, rate, t0, _side = capture_audio(rec, s)
        try:
            sent, level, fit = tx_passband.sweep_levels(x, rate, f0, f1, secs)
        except s0.Failed as e:
            raise Failed(str(e))
        rows = tx_passband.sweep_edges(sent, level)
        for row in rows:
            say(f"MEASURED {row['level_db']:>3} dB: {row['from_hz']} Hz to {row['to_hz']} Hz")
        loss, top_hz = tx_passband.sweep_top_loss(sent, level)
        say(tx_passband.top_loss_line(loss, top_hz))
        leak_json = os.path.join(r.scratch, "iq_leak.json")
        lc = leak_report(rec, f0, f1, secs, info, leak_json, t0)
        r.rec.update(sweep={"f0_hz": f0, "f1_hz": f1, "s": secs, "level_dbfs": lvl}, edges=rows, top_loss_db=loss,
                     fit_k_ratio=s0.round_or_none(fit["k"] / fit["k_sent"], 4), iq_leak_exit=lc)
        six = next(x_ for x_ in rows if x_["level_db"] == -6)
        return EXIT_OK, (f"measured: -6 dB from {six['from_hz']} Hz to {six['to_hz']} Hz; top-edge loss {loss} dB; "
                         f"iq_leak {'reported' if lc == 0 else 'could not measure'}")
    return measured("e8 TX passband sweep", s, body, **kw)


def c_e14(s, a, **kw):
    f0, f1, secs = SWEEP["f0"], SWEEP["f1"], SWEEP["seconds"]

    def body(r):
        need_own_sdr(s)
        r.channel()
        rec, info = r.key(sweep_wav(r.scratch, f0, f1, secs, E14_LEVEL))
        side = rec.sidecar()
        lc = leak_report(rec, f0, f1, secs, info, os.path.join(r.scratch, "iq_leak.json"),
                         float(side.get("start_unix") or 0) or None)
        r.rec.update(issue=132, level_dbfs=E14_LEVEL, iq_leak_exit=lc)
        if lc != 0:
            raise Failed("iq_leak could not measure the capture")
        return EXIT_OK, "reported (#132, report only)"
    return measured("e14 sweep leak (#132)", s, body, **kw)


def follows_drive(levels_db, rx_db, need=FOLLOW_MIN):
    """The received level's slope against the drive over the given points, dB per dB; Failed under need: the
    SDR's level does not follow the transmitter's (a gain that moves, or a receiver pinned while keyed)."""
    import numpy as np
    pts = [(lv, r) for lv, r in zip(levels_db, rx_db) if r is not None]
    if len(pts) < 2:
        raise Failed("under two levels were read: the received level cannot be checked against the drive")
    lv, rx = np.array(pts, dtype=float).T
    slope = float(np.polyfit(lv, rx, 1)[0])
    if slope < need:
        raise Failed(f"the received level does not follow the drive ({slope:.2f} dB per dB over "
                     f"{lv.min():g} to {lv.max():g} dBFS, under {need:g}): the SDR's gain is not fixed, or it is "
                     "pinned while keyed; no reading is reported")
    return slope


def keyed_lift(x, rate, start_unix, info):
    """The transmitter's noise keyed over unkeyed at the SDR, dB (ptt_timing's RF band, the tone taken out), from
    the key's own times on this host's clock; None when they are not known."""
    import numpy as np
    import ptt_timing
    last = (info or {}).get("last") or {}
    if not last.get("t_on") or not last.get("t_off"):
        return None
    on, off = (float(last["t_on"]) - start_unix) * rate, (float(last["t_off"]) - start_unix) * rate
    rf = ptt_timing.envelope_db(x, rate, (300, 3300), ptt_timing.RF_SMOOTH_MS,
                                stop=(ptt_timing.TONE_HZ - 200, ptt_timing.TONE_HZ + 200))
    un = rf[:max(0, int(on - 0.5 * rate))]
    keyed = rf[int(on + 0.5 * rate):max(int(on + 0.5 * rate), int(off - 0.5 * rate))]
    if len(un) < rate // 10 or len(keyed) < rate // 10:
        return None
    return float(np.median(keyed) - np.median(un))


def c_e9(s, a, **kw):
    import step0_keyed as s0
    import ptt_timing

    def body(r):
        need_own_sdr(s)
        r.channel()
        rec, info = r.key(tone_wav(r.scratch))
        x, rate, t0, _side = capture_audio(rec, s)
        lift = keyed_lift(x, rate, t0, info)
        if lift is not None and lift <= 0:
            raise Failed(f"keying lowers the SDR's noise ({lift:.1f} dB): its level does not follow the transmitter "
                         "(a gain that moves, or a receiver pinned while keyed); no reading is reported")
        try:
            m = ptt_timing.reading(x, rate)
        except s0.Failed as e:
            raise Failed(str(e))
        keyed_s = ((info or {}).get("last") or {}).get("keyed_s")
        say("MEASURED " + ptt_timing.shown(m, keyed_s))
        r.rec.update(keyed_s=keyed_s, **{k: s0.round_or_none(v, 3) for k, v in m.items()})
        return EXIT_OK, (f"measured: key-up lead {m['key_up_lead_ms']:.1f} ms, key-down tail "
                         f"{m['key_down_tail_ms']:.1f} ms")
    return measured("e9 PTT timing", s, body, **kw)


class Meter:
    """drive_level.Meter's io on the CAT port, opened here: tx_meter() is radio_drivers' read_tx_meter."""

    def __init__(self, drv):
        self.drv = drv

    def tx_meter(self):
        import radio_drivers
        try:
            return dict(self.drv.read_tx_meter(), ok=True)
        except (radio_drivers.CatError, radio_drivers.Refused) as e:
            return {"ok": False, "reason": str(e)}

    @staticmethod
    def now():
        return time.time()


def meter_monitor(meter, poll_s):
    """While the key runs: the meter at poll_s; HI SWR while transmitting cuts the key."""
    import step0_keyed as s0

    def run(k):
        while k.alive():
            beat(k.session)
            try:
                meter.tick(time.time())
            except s0.Failed as e:
                k.cut(str(e))
                return
            time.sleep(poll_s)
    return run


def c_e10(s, a, **kw):
    import step0_keyed as s0
    import drive_level

    def body(r):
        need_own_sdr(s)
        r.channel()
        o = types.SimpleNamespace(tone=STAIRS["tone"], from_dbfs=STAIRS["from_dbfs"], to_dbfs=STAIRS["to_dbfs"],
                                  step=STAIRS["step"], stair_s=STAIRS["stair_s"])
        item = drive_level.stairs_item(o)
        drv = None
        meter = drive_level.Meter(None, why="the radio offers no TX meter over CAT")
        if not is_unit(r.row):
            drv = open_cat(r.conf, r.row)
            if getattr(drv, "offers_tx_meter", False):
                meter = drive_level.Meter(Meter(drv))
                meter.before()
        try:
            rec, _info = r.key(stairs_wav(r.scratch), None if meter.why else meter_monitor(meter, drive_level.POLL_S))
            meter.after()
        finally:
            if drv is not None:
                drv.close()
        x, rate, t0, _side = capture_audio(rec, s)
        try:
            stairs, _floor = drive_level.stairs_reading(x, rate, t0, item)
        except s0.Failed as e:
            raise Failed(str(e))
        low = [st for st in stairs if st["snr_db"] is not None and st["snr_db"] >= drive_level.MIN_SNR_DB]
        slope = follows_drive([st["level_dbfs"] for st in low[:FOLLOW_STAIRS]],
                              [st["rx_db"] for st in low[:FOLLOW_STAIRS]])
        try:
            sdr = drive_level.sdr_onset(stairs)
        except s0.Failed as e:
            raise Failed(str(e))
        cat = None if meter.why else meter.per_stair(stairs)
        for st in stairs:
            m = "" if meter.why else f"; meter ALC {st.get('alc')}, PO {st.get('po')}, MOD {st.get('mod')}"
            rx = "not read" if st["snr_db"] is None else f"{st['snr_db']:.1f} dB over the floor"
            say(f"STAIR {st['level_dbfs']:g} dBFS: received {rx}, compression {st.get('compression_db')} dB{m}")
        say(f"MEASURED ALC onset: SDR {drive_level.shown(sdr)}; meter "
            f"{drive_level.shown(cat) if not meter.why else 'not read: ' + meter.why}; the received level follows "
            f"the drive at {slope:.2f} dB per dB over the lowest stairs")
        r.rec.update(sdr_onset_dbfs=sdr, meter_onset_dbfs=cat, meter_why=meter.why, follow_db_per_db=round(slope, 3),
                     stairs=[{"level_dbfs": st["level_dbfs"], "snr_db": s0.round_or_none(st["snr_db"]),
                              "compression_db": st.get("compression_db"), "alc": st.get("alc"), "po": st.get("po")}
                             for st in stairs])
        if sdr is None:
            return EXIT_FAIL, f"failed: the SDR reads no ALC onset at or below {stairs[-1]['level_dbfs']:g} dBFS"
        return EXIT_OK, f"measured: ALC starts at {sdr:g} dBFS by the SDR"
    return measured("e10 drive level", s, body, **kw)


def payload_of(mode):
    return E11_BODY.format(mode=mode).encode("ascii")


def decoded(res, payload):
    """(verdict, the message) of m110a_check's result: PASS only for a message whose bytes are the payload sent
    (hex, LSB first as m110a_rx prints them, as gale-tx sent them) with eom; its quality only below the
    decoder's ceiling."""
    want = payload.hex().upper()
    best = None
    for m in res.get("messages") or []:
        got = (m.get("hex") or "").replace(" ", "").upper()
        if m.get("success") and got == want:
            return ("PASS" if m.get("eom") else "FAIL"), m
        best = best or (m if m.get("success") else None)
    return "FAIL", best


def quality_text(m):
    q = (m or {}).get("quality_db")
    if q is None:
        return "quality not measured by the decoder"
    if q >= QUALITY_CEIL_DB - 0.01:
        return f"quality at the decoder's {QUALITY_CEIL_DB:g} dB ceiling (no errors counted): not a measurement"
    return f"quality {q:.1f} dB"


def c_e11(s, a, **kw):
    import step0_keyed as s0
    import tempfile
    import m110a_check

    def body(r):
        need_own_sdr(s)
        r.channel()
        facts = s0.station_facts(services_dir=r.conf.get("services-dir") or None)
        modes = [m for m in facts["payload_modes"] if not a.mode or m in a.mode]
        if not modes:
            raise Refused(f"the {facts['service']} table lists no payload mode to send")
        rx = modem_bin("m110a_rx")
        if rx is None:
            raise Refused("m110a_rx is not installed for the station user (neither rx-sched/bin nor build/rx-bin has it)")
        rows = []
        for mode in modes:
            payload = payload_of(mode)
            wav = gale_tx_wav(r.scratch, mode, payload, facts["service"])
            try:
                rec, _info = r.key(wav)
            except Refused as e:
                if rows:
                    raise Failed(f"after {len(rows)} mode(s) ran: {e}")
                raise
            x, rate, _t0, _side = capture_audio(rec, s)
            audio = os.path.join(r.scratch, f"rx-{mode}.wav")
            write_audio(audio, x, rate)
            r.trash += [audio, audio[:-4] + ".m110a.json"]
            old = tempfile.tempdir
            tempfile.tempdir = r.scratch  # m110a_check's cf32 goes in the job's scratch, never /tmp
            try:
                beat(s)
                res = m110a_check.check(rx, audio)
            finally:
                tempfile.tempdir = old
            remove(rec.files())
            verdict, m = decoded(res, payload)
            match = m is not None and (m.get("hex") or "").replace(" ", "").upper() == payload.hex().upper()
            row = {"mode": mode, "verdict": verdict, "decoded": m is not None, "eom": (m or {}).get("eom"),
                   "payload_match": match,
                   "quality_db": (m or {}).get("quality_db") if (m or {}).get("quality_db") is not None
                   and m["quality_db"] < QUALITY_CEIL_DB - 0.01 else None}
            rows.append(row)
            if m is None:
                say(f"FAIL {mode}: keyed; the capture decoded no {mode} message")
            elif not row["payload_match"]:
                say(f"FAIL {mode}: decoded, but the payload is not the payload sent; {quality_text(m)}")
            else:
                say(f"{verdict} {mode}: the payload sent, eom {m.get('eom')}; {quality_text(m)}")
        r.rec.update(modes=rows, left_out="2400V (no file builder), 3G ALE (two-station RLSU step only)")
        bad = [x_["mode"] for x_ in rows if x_["verdict"] != "PASS"]
        tail = "; 2400V and 3G ALE not run"
        if bad:
            return EXIT_FAIL, f"failed: {', '.join(bad)} did not decode to the payload sent{tail}"
        return EXIT_OK, f"passed: {', '.join(x_['mode'] for x_ in rows)} decoded to the payload sent{tail}"
    return measured("e11 TX chain", s, body, **kw)


# ---- the tuner walks' station, in the take-over (ldg_tuner_walk.py and ldg_tune_walk.py --take-over) ----

class DirectGaleKey:
    """gale-key's status and unkey as the tuner walks ask them, answered from the guard's held PTT port: keyed
    while a key child runs or a line reads high. EMCON reads off: the take-over refuses entry with EMCON on,
    and the core that sets it is stopped while it lasts. unkey() cuts the key child and clears both lines on
    the held port."""

    status_socket = None

    def __init__(self, session, port=None):
        self.session = session
        self.port = port if port is not None else session.ptt_port()
        self.key = None  # the running Key, set by DirectSession

    def status(self, timeout=None):
        self.session.beat()
        if self.port is None:
            return None
        try:
            lines = self.port.lines()
        except OSError:
            return None
        keyed = bool(lines.get("rts") or lines.get("dtr")) or (self.key is not None and self.key.alive())
        return {"ok": True, "keyed": keyed, "ptt_port": "held", "emcon": False,
                "lines": {"rts": bool(lines.get("rts")), "dtr": bool(lines.get("dtr"))},
                "by": "the take-over guard's held port"}

    def unkey(self, timeout=2.0):
        if self.key is not None:
            self.key.cut("the walk's abort")
        try:
            if self.port is not None:
                self.port.clear_all()
        except OSError:
            return None
        return {"ok": True}


class DirectSession:
    """The core's bench step as the tune walk drives it (prepare, confirm, cancel, close), made here: prepare
    builds the bench tone and asks every eng_gates gate (nothing keyed); confirm keys it as a Key child and
    answers when it ends, as step_confirm does. No capture: the walk reads the tuner and the meter, and a
    recording nothing analyses is not taken."""

    def __init__(self, core):
        self.core, self.wav, self.n = core, None, 0

    def prepare(self, step, service):
        c = self.core
        if step != "bench":
            return {"ok": False, "error": "only the bench step is supported"}
        try:
            if service != bench_service(c.station.services_dir, c.station.owner_uid):
                return {"ok": False, "error": "the requested service is not the opted-in Step 0 service"}
            c.ensure_channel()
            self.wav = tone_wav(c.scratch, TONE_HZ, c.tone_s, TONE_DBFS)
            code, why = eng_gates.check(c.station, self.wav, c.label)
            if code != eng_gates.EXIT_OK:
                return {"ok": False, "error": why}
        except (Refused, Driver, Failed) as e:
            return {"ok": False, "error": str(e)}
        self.n += 1
        return {"ok": True, "prepare_id": f"eng-{self.n}",
                "confirm": {"kind": "bench", "step": "bench", "service": service, "tone_hz": int(TONE_HZ),
                            "tone_s": c.tone_s, "phrase": "y"}}

    def confirm(self, prepare_id, answer):
        c = self.core
        k = c.key_cls(c.eng, self.wav, c.label, c.scratch)
        c.gk.key = k.start()
        rc, info = k.wait()
        last = (info or {}).get("last") or {}
        return {"ok": rc == 0, "exit": rc, "keyed_s": last.get("keyed_s"),
                "unkey": "sent" if rc in (0, 4) else ("FAILED" if rc == EXIT_PTT else None)}

    def cancel(self, prepare_id):
        self.close()
        return {"ok": True}

    def close(self):
        remove([self.wav])


class DirectCore:
    """The core's steps and step session for the tune walk in the take-over: DUMMY LOAD is eng_gates' own
    dummy-load gate (gale-key's interlock file, read only)."""

    def __init__(self, session, gk, tone_s=TONE_S, station=None, key_cls=None):
        self.eng, self.gk, self.tone_s = session, gk, tone_s
        self.station = station or make_station(session)
        self.key_cls = key_cls or Key
        self.scratch = job_scratch()
        self.label, self.dial_hz = None, None

    def ensure_channel(self):
        if self.label is None:
            conf, _r, _n, row = station_cat()
            self.label, self.dial_hz = channel_at(conf, read_dial(conf, row))

    def steps(self):
        self.eng.beat()
        try:
            self.station.dummy_load()
            ok = True
        except eng_gates.Refused:
            ok = False
        return {"ok": True, "steps": {"dummy_load": {"ok": ok}}}

    def session(self):
        return DirectSession(self)


def walk_session():
    """The take-over session for a tuner walk: (session, its DirectGaleKey). Refused outside a take-over."""
    s = need_session()
    return s, DirectGaleKey(s)


# ---- #133: the sweep's leak. One station when the keying station has its own SDR (e15), else Har keys and
# Gangleri records (e15-send, e15-record) ---------------------------------------------------------------

E15_OWN = "e15 own leak (#133)"


def e15_seconds(st, label):
    eng_gates.bench_gate(label, st.services_dir, st.channels_dir, st.owner_uid)
    return SWEEP["seconds"]


def e15_sweep(scratch, secs):
    """The #133 sweep in the job's scratch, 300-3000 Hz at SWEEP's level for secs: its path. At 8 kHz, the rate the
    Pi plays (as gale-tx writes it); gale-key's station takes it too (eng_gates.Gangleri.samples)."""
    import gale_key
    wav = os.path.join(scratch, "sweep.wav")
    import numpy as np
    x = gale_key.make_sweep(SWEEP["f0"], SWEEP["f1"], secs, SWEEP["level"])
    from scipy.signal import resample_poly
    y = np.clip(np.round(resample_poly(x.astype(float), 1, 6)), -32768, 32767).astype(np.int16)
    wav_of(wav, y, 8000)
    return wav


def key_on_unix(last):
    """The key's on time (unix) from its result: the Pi's play start or PTT on (draws-send's tx line), else
    gale-key's t_on; None when it gives none."""
    last = last or {}
    tx = last.get("tx") or {}
    on = parse_pi_utc(tx.get("play_start") or tx.get("ptt_on"))
    if on is None and isinstance(last.get("t_on"), (int, float)):
        on = float(last["t_on"])
    return on


def e15_leak(cs16, f0, f1, seconds, on, start, out_json):
    """iq_leak on the capture, searching 3 s either side of the key's on time when both times are known. Its exit."""
    argv = [cs16, f"--f0={f0:g}", f"--f1={f1:g}", f"--seconds={seconds:g}", "--json", out_json]
    if on is not None and start:
        argv += ["--window", f"{max(0.0, on - start - 3):.3f}", f"{on - start + 3:.3f}"]
    import iq_leak
    return iq_leak.main(argv)


def c_e15(s, a, **kw):
    """#133 on one station: its own SDR records, LEAD_S unkeyed, then the sweep keyed once through eng_gates (every
    gate: the dummy load, the one keyer, PTT read back), the capture's end; iq_leak round the key."""
    def body(r):
        need_own_sdr(s)
        r.channel()
        st = make_station(s, r.conf)
        secs = e15_seconds(st, r.label)
        wav = e15_sweep(r.scratch, secs)
        rec, info = r.key(wav)
        side = rec.sidecar()
        last = info.get("last") or {}
        on = key_on_unix(last)
        lc = e15_leak(rec.cs16, SWEEP["f0"], SWEEP["f1"], secs, on, float(side.get("start_unix") or 0),
                      os.path.join(r.scratch, "iq_leak.json"))
        r.rec.update(issue=133, iq_leak_exit=lc, pi_tx=last.get("tx") or {}, window_from_ptt=on is not None,
                     sweep_s=secs)
        if lc != 0:
            raise Failed("iq_leak could not find or measure the sweep in the capture")
        return EXIT_OK, "reported (#133, report only)"
    return measured(E15_OWN, s, body, **kw)


def read_line(stream, session, timeout, clock=time.monotonic):
    """One line from stream (the ssh pipe from tools/eng_pair.py), beating; None at EOF or timeout."""
    import select
    end = clock() + timeout
    held = hasattr(stream, "carry")  # the held session's input: bytes read past a line wait for the next
    buf = stream.carry if held else b""
    fd = stream.fileno()

    def line_of(buf):
        head, rest = buf.split(b"\n", 1)
        if held:
            stream.carry = rest
        return head.decode("utf-8", "replace")
    if b"\n" in buf:
        return line_of(buf)
    while clock() < end:
        beat(session)
        r, _, _ = select.select([fd], [], [], min(BEAT_S, max(0.0, end - clock())))
        if not r:
            continue
        c = os.read(fd, 4096)
        if not c:
            return None
        buf += c
        if b"\n" in buf:
            return line_of(buf)
    if held:
        stream.carry = buf
    return None


class HeldInput:
    """The held session's standard input: read_line keeps what it read past a line (the next command)."""

    def __init__(self, stream):
        self.stream, self.carry = stream, b""

    def fileno(self):
        return self.stream.fileno()


E15_KEYERS = ("har", "gangleri")


def air_mode(mode, conf):
    import gale_tx
    try:
        table = services.step0_service(conf.get("services-dir") or None, 0)
    except services.ServiceError as exc:
        raise Refused("no engineering service") from exc
    if mode not in table.get("radio", {}).get("payload_modes", []):
        raise Refused("mode not enabled by service")
    for modes, wave, binary in ((gale_tx.STANDARD, "110a", "m110a_rx"),
                                (gale_tx.APPC_MODES, "110b-appc", "appc_rx"),
                                (gale_tx.APPD_MODES, "110d", "m110d_rx")):
        if mode in modes:
            return table["service"], wave, modem_bin(binary) or os.path.join(MODEM_BIN_DIRS[0], binary)
    raise Refused("unsupported data mode")


def air_payload(a):
    return f"MODEM TEST {a.payload} {a.token}".encode("ascii")


def air_meter(conf, row, scratch, tx, dial=None):
    """Use the driver's read-only operations. No fallback to raw serial frames."""
    import radio_head
    if not tx and read_dial(conf,row) != dial:
        raise Refused("receiver dial differs from the SDR channel")
    if is_unit(row):
        drv = draws_unit(conf)
        if conf.get("draws-ssh-hold") == "yes":
            drv.hold = radio_head.Hold(radio_head.hold_path(os.environ.get("XDG_RUNTIME_DIR"),
                                       scratch, "e17-meter.ssh"), int(conf.get("draws-ssh-persist",900)))
        if tx and drv.check_tx_meter():
            raise Refused("no approved held TX meter")
    else:
        drv = open_cat(conf, row)
    return drv


def meter_sample(drv, tx):
    at = time.time()
    if tx:
        raw = drv.read_tx_meter()
        values = {k:raw.get(k) for k in ("ptt_tx","hi_swr","po","pwr","alc","swr","mod","hex","sample_at")}
    else:
        b = drv.read_smeter() if hasattr(drv,"read_smeter") else drv.read_rx_status()
        values = dict(e7=b, s_meter=b & 15, squelch_closed=bool(b & 128))
    return dict(start_unix=at,end_unix=time.time(),**values)


class AirMeter:
    """Sampling cannot beat the takeover watchdog or control the key."""
    def __init__(self, record, conf, row, scratch, tx, dial=None):
        self.stop = threading.Event()
        self.tx = tx
        self.drv = None
        self.data = record["cat"] = dict(samples=[],status="unavailable",failures=0)
        try:
            self.drv = air_meter(conf,row,scratch,tx,dial)
            self.data["before"] = meter_sample(self.drv,tx)
            if tx and self.data["before"]["ptt_tx"] is not False:
                self.data["reason"] = "PTT polarity not verified"
                return
            self.data["status"] = "ready"
        except Exception as exc:
            self.data["reason"] = type(exc).__name__
            if isinstance(exc,Refused):
                self.data["reason"] = "meter unavailable or channel not matched"

    def sample(self):
        while not self.stop.is_set():
            try:
                row = meter_sample(self.drv,self.tx)
                self.data["samples"].append(row)
            except Exception as exc:
                self.data["failures"] += 1
                self.data["reason"] = type(exc).__name__
                break
            self.stop.wait(0.5)

    def __enter__(self):
        self.reader = None
        if self.data["status"]=="ready":
            self.reader = threading.Thread(target=self.sample,daemon=True)
            self.reader.start()
        return self

    def __exit__(self,*args):
        self.stop.set()
        if self.reader:
            self.reader.join()
            valid = [v for v in self.data["samples"] if not self.tx or v["ptt_tx"] is True]
            self.data["status"] = "observed" if valid else "no active sample"
            if self.data["failures"]:
                self.data["status"] = "partial" if valid else "unavailable"
        if self.drv and hasattr(self.drv,"close") and not hasattr(self.drv,"read_smeter"):
            try:
                self.drv.close()
            except Exception:
                self.data["close_failed"] = True


def air_send(s, a, conf, row, st, wav, label, scratch, telemetry):
    import burst_meta
    import numpy as np
    rate, x = st.samples(*eng_gates.read_audio(wav))
    telemetry.update(audio_s=len(x)/rate,rate=rate,requested_dbfs=-6,
                     source_peak_dbfs=burst_meta.wav_peak(wav),
                     rms_dbfs=burst_meta.dbfs(float(np.mean((x.astype(float)/32768)**2))),
                     drive_dbfs=eng_gates.gale_key.peak_dbfs(x))
    beat(s)
    with AirMeter(telemetry,conf,row,scratch,True):
        beat(s)
        code, why = eng_gates.key(st,wav,label,scratch)
    last = st.last or {}
    tx = last.get("tx") or {}
    on, off = parse_pi_utc(tx.get("ptt_on")), parse_pi_utc(tx.get("ptt_off"))
    keyed = off-on if off and on and off>=on else last.get("keyed_s")
    samples = telemetry["cat"]["samples"]
    telemetry.update(burst_meta.transmit(samples,telemetry["drive_dbfs"],keyed))
    telemetry.update(timing=last,exit=code,payload_bytes=len(air_payload(a)) if a else None)
    for field in ("mod","pwr","po","swr","alc"):
        active = [v[field] for v in samples if v["ptt_tx"] and v.get(field) is not None]
        telemetry[field+"_peak"] = max(active, default=None)
    if code==0 and any(x.get("hi_swr") for x in samples):
        code, why = EXIT_FAIL, "high SWR observed"
        telemetry["exit"] = code
    try:
        air_forensics(telemetry, getattr(s, "station", None), "tx", telemetry.get("dial_hz"), label, None, on, off)
    except Exception as e:  # noqa: BLE001 - the forensic summary never decides the burst
        telemetry["forensic_error"] = type(e).__name__
    try:
        write_record(scratch,telemetry)
    except OSError:
        if not code:
            return EXIT_DRIVER,"measurement write failed"
    return code,why


# ---- e17 forensic metadata: stage 8 fields, radio sensors, the modem's structured output ---------------------

# HF band edges, Hz (a table by wavelength name; the record's dial picks the name). No key or receive rule reads it.
BANDS = ((1800000, 2000000, "160m"), (3500000, 4000000, "80m"), (5250000, 5450000, "60m"),
         (7000000, 7300000, "40m"), (10100000, 10150000, "30m"), (14000000, 14350000, "20m"),
         (18068000, 18168000, "17m"), (21000000, 21450000, "15m"), (24890000, 24990000, "12m"),
         (28000000, 29700000, "10m"), (50000000, 54000000, "6m"))
TX_SENSORS = ("alc", "pwr", "po", "swr", "mod")
NO_CONDITIONS = "the station keeps no band-conditions source (no solar, noise or propagation feed)"
# Decoder output keys that carry the payload or name a file: never kept.
MODEM_STRIP = {"text", "hex", "payload", "data", "message", "bits", "file", "files", "path", "voice",
               "melpe_audio", "m110a_rx", "bin", "out", "output"}


def band_of(hz):
    """The HF band name of a dial in Hz, else None."""
    try:
        hz = int(hz)
    except (TypeError, ValueError):
        return None
    return next((name for lo, hi, name in BANDS if lo <= hz <= hi), None)


def strip_modem(obj):
    """A decoder's structured output without payload bytes, text, hex or file names, whatever the nesting."""
    if isinstance(obj, dict):
        return {k: strip_modem(v) for k, v in obj.items()
                if str(k).lower() not in MODEM_STRIP and not str(k).lower().endswith(("_hex", "_text"))}
    if isinstance(obj, (list, tuple)):
        return [strip_modem(v) for v in obj]
    return obj


def keep_modem(r, binary, waveform, output):
    """modem.json in the record dir (0600): the decoder's whole structured output, payload stripped."""
    private_write(os.path.join(r.scratch, "modem.json"),
                  {"decoder": os.path.basename(binary), "waveform": waveform, "output": strip_modem(output)})
    r.rec["modem_file"] = "modem.json"


def unavailable(why):
    return {"status": "unavailable", "reason": why}


def sensor_summary(values, why):
    """One sensor over a burst: its samples' count, min, median and max, or unavailable with the reason."""
    if not values:
        return unavailable(why)
    import statistics
    return {"status": "observed", "samples": len(values), "min": min(values), "median": statistics.median(values),
            "max": max(values), "all_zero": all(v == 0 for v in values)}


def radio_summary(rec, tx):
    """Per-sensor radio readings over the burst, from the AirMeter's samples: TX alc, pwr, po, swr, mod (keyed
    samples only, plus the high-SWR flag); RX sig (the S-meter) and snr. A sensor that was not read is
    unavailable with the reason, never 0."""
    cat = rec.get("cat") or {}
    samples = cat.get("samples") or []
    base = cat.get("reason") or cat.get("status") or "no meter reading"
    out = {}
    if tx:
        keyed = [v for v in samples if v.get("ptt_tx") is True]
        why = base if not keyed else "the radio's meter reply carried no value while keyed"
        for k in TX_SENSORS:
            vals = [v[k] for v in keyed if isinstance(v.get(k), (int, float)) and not isinstance(v.get(k), bool)]
            out[k] = sensor_summary(vals, why)
        flags = [v.get("hi_swr") for v in keyed if v.get("hi_swr") is not None]
        out["hi_swr"] = ({"status": "observed", "samples": len(flags), "any": any(flags)} if flags
                         else unavailable(base))
        out["samples"] = len(keyed)
    else:
        sig = [v["s_meter"] for v in samples if isinstance(v.get("s_meter"), int)]
        out["sig"] = sensor_summary(sig, base)
        snr, src = rec.get("snr_db"), "decoder"
        if snr is None:
            snr, src = rec.get("estimated_snr_db"), "capture estimate"
        out["snr"] = ({"status": "observed", "db": snr, "source": src} if isinstance(snr, (int, float))
                      else unavailable("the decoder gave no SNR and the capture gave no estimate"))
        out["samples"] = len(samples)
    return out


def air_forensics(rec, station, direction, dial, label, keyer=None, on=None, off=None):
    """The stage 8 fields and the radio summary into the burst's record (private: the dial is real)."""
    import burst_meta
    if direction == "rx":
        tx_timing = rec.get("tx_timing") or {}
        on = on or key_on_unix(tx_timing)
        off = off or tx_timing.get("t_off") or parse_pi_utc((tx_timing.get("tx") or {}).get("ptt_off"))
        sdr = rec.get("sdr") or {}
        if not on and isinstance(sdr.get("start_unix"), (int, float)):
            on = sdr["start_unix"]
            if not off and isinstance(sdr.get("seconds"), (int, float)):
                off = on + sdr["seconds"]
        sender, receiver = keyer or "unavailable", station
    else:
        other = [k for k in E15_KEYERS if k != station]
        sender, receiver = station, (other[0] if station in E15_KEYERS and other else "unavailable")
    t = lambda v: burst_meta.utc(v) if isinstance(v, (int, float)) else "unavailable"  # noqa: E731
    band = band_of(dial)
    rec["stage8"] = {
        "band": band or "unavailable",
        "band_reason": None if band else "the dial is in no band of the HF band table",
        "channel": label, "dial_hz": dial,
        "utc_start": t(on), "utc_end": t(off),
        "path": {"sender": sender, "receiver": receiver, "direction": direction},
        "conditions": unavailable(NO_CONDITIONS),
    }
    rec["radio"] = {direction: radio_summary(rec, direction == "tx")}


def air_metrics(rec, data):
    """Only known numeric decoder fields. Never include text, file names or payloads."""
    import burst_meta
    import math
    keys = ("snr_db","quality_db","sinad_db","eq_snr_db","freq_offset_hz","clock_ppm",
            "evm_db","probe_quality","reencode_agree","acq_metric","detect_metric",
            "block_snr_db","block_raw_ber","block_soft_ber","block_erased","reencode_errors",
            "reencode_compared","probe_sign_errors","slips","frames","bytes","blocks","eom",
            "start_s","end_s","acq_time_s","superframes","bits_per_symbol")
    def number(v):
        try:
            return float(v) if math.isfinite(float(v)) else None
        except (ValueError,TypeError):
            return None
    metrics = {}
    for k in keys:
        if k in data:
            v = data[k]
            metrics[k] = list(map(number,v)) if isinstance(v,list) else number(v)
    rec["decoder"] = metrics
    rec["snr_db"] = burst_meta.receive(metrics,False)["snr_db"]


def air_110a_detail(res, msg):
    """What m110a_rx printed, kept whether or not the decode passed: how many preambles it found and decoded,
    and the fields of the message it reported (the good one, else the first, rejected one). No text, hex or
    payload. Wraps m110a_check's result; no decision here."""
    import math
    out = {}
    for k in ("preambles", "decoded", "exit"):
        if isinstance(res.get(k), (int, float)):
            out[k] = int(res[k])
    m = msg or next(iter(res.get("messages") or []), None) or {}
    for k in ("success", "bytes", "eom"):
        if isinstance(m.get(k), (int, float)):
            out[k] = int(m[k])
    for k in ("start_s", "end_s", "snr_db", "quality_db"):
        if isinstance(m.get(k), (int, float)) and math.isfinite(m[k]):
            out[k] = float(m[k])
    for k in ("mode", "err"):
        if m.get(k):
            out[k] = str(m[k])
    return out


def air_decode(s, r, rec, a, binary):
    import tempfile
    import m110a_check
    from pathlib import Path
    import burst_meta
    import numpy as np
    side = rec.sidecar()
    r.rec["sdr"] = {k:side.get(k) for k in ("start_unix","rate","gain","bw_khz","samples","seconds",
                    "requested_seconds","lost_samples","unsized_gaps","overloads","complete","reason")}
    _, r.rec["sdr"]["clip_count"] = clip_count(rec.cs16)
    beat(s)
    x, rate, _, _ = capture_audio(rec, s, need_complete=False)  # e15 deliberately stops after the tail
    # Measure before write_audio normalizes to -3 dBFS.
    r.rec["floor_dbfs"] = burst_meta.dbfs(float(np.mean(x[:rate]**2))) if len(x)>=rate else None
    r.rec["window_dbfs"] = burst_meta.dbfs(float(np.mean(x**2))) if len(x) else None
    r.rec["peak_dbfs"] = burst_meta.dbfs(float(np.max(x**2))) if len(x) else None
    # Align to the independently reported key using UTC. Keep the raw clock offsets.
    last = r.rec.get("tx_timing") or {}
    start = key_on_unix(last)
    off = last.get("t_off") or parse_pi_utc((last.get("tx") or {}).get("ptt_off"))
    r.rec["level_dbfs"] = None
    if start and off and side.get("start_unix"):
        lo, hi = [round((v-side["start_unix"])*rate) for v in (start,off)]
        if 0 <= lo < hi <= len(x):
            power = float(np.mean(x[lo:hi]**2))
            r.rec["level_dbfs"] = burst_meta.dbfs(power)
            noise = float(np.mean(x[:rate]**2))
            r.rec["estimated_snr_db"] = burst_meta.dbfs(power/noise-1) if noise and power>noise else None
    audio = os.path.join(r.scratch, "air.wav")
    write_audio(audio, x, rate)
    r.trash.extend([audio, audio[:-4]+".m110a.json"])
    payload, mode = air_payload(a), a.payload
    r.rec.update(payload_bytes=len(payload), decoder_name=os.path.basename(binary))
    def compare(got, synced, terminated):
        r.rec.update(sync=bool(synced), terminated=bool(terminated), received_bytes=len(got))
        if synced and terminated and len(got)==len(payload):
            r.rec["bit_errors"] = sum(bin(i^j).count("1") for i,j in zip(payload,got))
            r.rec["byte_errors"] = sum(i!=j for i,j in zip(payload,got))
            r.rec["ber"] = r.rec["bit_errors"]/(len(payload)*8)
        return bool(synced and terminated and got==payload)

    beat(s)
    with tempfile.TemporaryDirectory(dir=r.scratch) as tmp:
        if mode.startswith("C"):
            p = subprocess.run([binary, "--out-dir", tmp, audio], capture_output=True,
                               text=True, timeout=90, check=True)
            rows = [json.loads(line) for line in p.stdout.splitlines()]
            hits = [b for b in rows if b.get("type") == "burst"]
            keep_modem(r, binary, "110b-appc", rows)
            air_metrics(r.rec,hits[0] if len(hits)==1 else {})
            files = list(Path(tmp).glob("*.bin"))
            return compare(files[0].read_bytes() if len(files)==1 else b"",
                           len(hits)==1 and hits[0]["mode"]==mode[1:],len(hits)==1 and hits[0]["eom"])
        if mode.startswith("D"):
            p = subprocess.run([binary, audio], capture_output=True, text=True, timeout=90, check=True)
            d = dict(line.split("=",1) for line in p.stdout.splitlines() if "=" in line)
            keep_modem(r, binary, "110d", d)
            air_metrics(r.rec,d)
            il = {"U":"ultra-short","S":"short","M":"medium","L":"long"}
            import re
            got = re.sub(rb"\\x([0-9a-f]{2})",lambda m:bytes([int(m[1],16)]),d.get("text","").encode())
            sync = (d.get("acquired")=="1" and d.get("wid_checksum")=="ok"
                    and d.get("wid")==mode[1:-1] and d.get("interleaver")==il[mode[-1]])
            return compare(got,sync,d.get("eom")=="1")
        old = tempfile.tempdir
        try:
            tempfile.tempdir = tmp
            res = m110a_check.check(binary, audio)
            keep_modem(r, binary, "110a", res)
            verdict, msg = decoded(res, payload)
            air_metrics(r.rec,msg or {})
            r.rec["decoder"].update(air_110a_detail(res, msg))
            msg = msg or {}
            exact = compare(bytes.fromhex(msg.get("hex") or ""),msg.get("mode")==mode,msg.get("eom"))
            return verdict=="PASS" and exact
        finally:
            tempfile.tempdir = old


def c_e15_send(s, a, stdin=None, station=None):
    """The keyer (Har, or Gangleri for the cross-station coupling): ready (the label, the sweep,
    the clock), wait for "go", key the sweep through eng_gates (Har: draws-send; Gangleri: its held port), report
    its result."""
    stdin = stdin or sys.stdin
    try:
        if s.station not in E15_KEYERS:
            raise Refused("e15-send runs on Har or Gangleri")
        conf, _r, _n, row = station_cat()
        label, _dial = channel_at(conf, read_dial(conf, row))
        st = station or make_station(s, conf)
        scratch = job_scratch()
        if getattr(a, "payload", None):
            service, waveform, _ = air_mode(a.payload, conf)
            wav = gale_tx_wav(scratch, a.payload, air_payload(a), service, waveform=waveform)
            secs = wav_seconds(wav)
        else:
            secs = e15_seconds(st, label)
            wav = e15_sweep(scratch, secs)
        code, why = eng_gates.check(st, wav, label)
        if code != eng_gates.EXIT_OK:
            raise Refused(why)
    except Refused as e:
        record_refusal("e15 send (#133)", s.station, f"refused: {e}")
        say(json.dumps({"event": "refused", "why": str(e)}))
        return EXIT_REFUSED
    say(json.dumps({"event": "ready", "label": label, "seconds": secs, "f0": SWEEP["f0"], "f1": SWEEP["f1"],
                    "clock_s": chrony_offset()}))
    ln = read_line(stdin, s, 600)
    if (ln or "").strip() != "go":
        say(json.dumps({"event": "not-sent", "why": "no go came: nothing was keyed"}))
        record_refusal("e15 send (#133)", s.station, "refused: no go came: nothing was keyed", scratch)
        remove([wav])
        return EXIT_REFUSED
    if getattr(a,"payload",None):
        telemetry = dict(choice="e17",direction="tx",burst=a.token,mode=a.payload,
                         station=s.station,clock_s=chrony_offset(),dial_hz=_dial)
        code, why = air_send(s,a,conf,row,st,wav,label,scratch,telemetry)
    else:
        code, why = eng_gates.key(st, wav, label, scratch)
    remove([wav])
    say(json.dumps({"event": "sent", "code": code, "why": why, "last": st.last}))
    return code


def parse_pi_utc(v):
    import datetime
    try:
        return datetime.datetime.strptime(v, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def c_e15_record(s, a, stdin=None, recorder_cls=None):
    """The recording station (Gangleri, or Har when Gangleri keys): its SDR on the shared label from LEAD_S before
    the keyer's order to the sweep length + 5 s after it; then iq_leak, searching round the key's on time (the Pi's
    PTT times, else gale-key's t_on)."""
    recorder_cls = recorder_cls or Recorder
    stdin = stdin or sys.stdin
    keyer = getattr(a, "keyer", None) or "har"
    name = keyer.capitalize()

    def body(r):
        if keyer == s.station:
            raise Refused(f"e15-record records the other station's key: {name} cannot record its own here")
        need_own_sdr(s)
        conf, _x, _n, _row = station_cat()
        dial = label_dial(conf, a.label)
        if getattr(a, "payload", None):
            _, _, binary = air_mode(a.payload, conf)
            if not os.access(binary, os.X_OK):
                raise Refused(f"decoder unavailable: {os.path.basename(binary)}")
        rec = recorder_cls(r.scratch, dial, LEAD_S + a.seconds + 5 + 30)
        rec.start(s)
        if getattr(a, "payload", None):
            r.trash.append(rec.cs16)  # the capture may go; the recorder's sidecar and log are the stream's metadata
            r.keep.extend([rec.json, rec.log])
            r.rec["stream_files"] = [os.path.basename(rec.json), os.path.basename(rec.log)]
            r.final.append(lambda x: air_forensics(x, s.station, "rx", dial, a.label, keyer))
        else:
            r.trash.extend(rec.files())
        sleep_beating(s, LEAD_S)
        if getattr(a,"payload",None):
            r.rec.update(choice="e17",direction="rx",burst=a.token,mode=a.payload,keyer=keyer,
                         clock_s=chrony_offset(),keyer_clock_s=a.har_clock_s)
            try:
                with AirMeter(r.rec,conf,_row,r.scratch,False,dial):
                    if rec.proc.poll() is not None:
                        raise Refused("SDR stopped before recording handshake")
                    say(json.dumps({"event":"recording"}))
                    ln = read_line(stdin,s,a.seconds+40)
            except BaseException:
                rec.stop()
                raise
        else:
            say(json.dumps({"event": "recording", "clock_s": chrony_offset()}))
            ln = read_line(stdin, s, a.seconds + 40)
        try:
            sent = json.loads(ln) if ln else {}
        except ValueError:
            sent = {}
        if sent.get("code") == 0:
            sleep_beating(s, 5.0)  # to the order's end plus 5 s
        rec.stop()
        if getattr(a,"payload",None):
            r.rec["tx_exit"] = sent.get("code")
            r.rec["tx_timing"] = sent.get("last")
        if sent.get("code") != 0:
            raise Failed(f"{name} did not send the sweep ({sent.get('why') or 'no result came'}): nothing to read")
        side = rec.sidecar()
        if getattr(a, "payload", None):
            started = time.monotonic()
            exact = air_decode(s, r, rec, a, binary)
            r.rec["analysis_s"] = time.monotonic()-started
            r.rec.update(mode=a.payload, exact=exact, verdict="PASS" if exact else "FAIL")
            say(json.dumps({"event":"decoded", "exact":exact}))
            return EXIT_OK, "payload measured"
        start = float(side.get("start_unix") or 0)
        tx = ((sent.get("last") or {}).get("tx") or {})
        on = key_on_unix(sent.get("last"))
        lc = e15_leak(rec.cs16, a.f0, a.f1, a.seconds, on, start, os.path.join(r.scratch, "iq_leak.json"))
        r.rec.update(issue=133, iq_leak_exit=lc, pi_tx=tx, window_from_ptt=on is not None,
                     **{f"{s.station}_clock_s": chrony_offset(), f"{keyer}_clock_s": a.har_clock_s})
        if keyer != "har":
            r.rec.update(keyer=keyer)
        if lc != 0:
            raise Failed(f"iq_leak could not find or measure {name}'s sweep in the capture")
        return EXIT_OK, "reported (#133, report only)"
    return measured(f"e15 {name}'s leak (#133)", s, body, recorder_cls=recorder_cls)


HOLD_IDLE_S = 1800.0           # the held session waits this long for the next command, beating
HOLD_CHOICES = ("e15-send", "e15-record")


def c_e17_hold(s, stdin=None, send=None, record=None):
    """The e17 held session (tools/eng_pair.py): ONE take-over for the whole soak. Each stdin line is one
    burst's half, in the argument form the per-burst command took: `e15-send --payload M --token T` or
    `e15-record --label L --seconds=N ... --payload M --token T`. It runs c_e15_send or c_e15_record as they are
    (every gate per burst, a fresh token, the same private result.json), the same events on stdout, then
    {"event": "done", "code": N}. A code other than 0 ends the session with it (a refusal, a driver fault, 5 for
    PTT off not confirmed): the run stops and the guard leaves. It says {"event": "held"} first. EOF, a blank line, "quit" or no command for
    HOLD_IDLE_S ends it with 0."""
    import shlex
    stdin = stdin or HeldInput(sys.stdin)
    send, record = send or c_e15_send, record or c_e15_record
    say(json.dumps({"event": "held"}))  # the take-over is made: tools/eng_pair.py's soak starts its bursts
    while True:
        ln = read_line(stdin, s, HOLD_IDLE_S)
        if ln is None or ln.strip() in ("", "quit"):
            say(json.dumps({"event": "hold-end", "why": "no more commands"}))
            return EXIT_OK
        try:
            a = parse_args(shlex.split(ln))
        except SystemExit:
            a = None
        if a is None or a.choice not in HOLD_CHOICES or not a.payload or not a.token:
            say(json.dumps({"event": "refused", "why": "not an e17 burst command"}))
            code = EXIT_REFUSED
        else:
            try:
                code = (send if a.choice == "e15-send" else record)(s, a, stdin=stdin)
            except Refused as e:
                record_refusal(a.choice, s.station, f"refused: {e}")
                say(f"{a.choice}: exit 2: refused: {e}")
                code = EXIT_REFUSED
            except Failed as e:
                say(f"{a.choice}: exit 1: failed: {e}")
                code = EXIT_FAIL
            except Exception as e:  # noqa: BLE001 - a defect: one line, the run stops
                say(f"{a.choice}: exit 3: driver: {type(e).__name__}: {e}"[:300])
                code = EXIT_DRIVER
        say(json.dumps({"event": "done", "code": code}))
        if code != EXIT_OK:
            return code


# ---- e18: the RSP's leakage into the radio's receive audio, receive only ----------------------------
# Alex, 2026-12-26: the RF leakage between the RSP and the FT radios is tested by the engineering kiosk. Report only:
# a pass limit is the owner's decision. No key is asked for. The audio stays in memory: no sample is written.

E18_AUDIO_S = 5.0           # each of the three readings
E18_SETTLE_S = 1.0          # after a tune, and after the scanner stops
E18_RATE = 48000            # gale_rx.RATE, the rate recorder_argv records
E18_NFFT = 8192             # 5.9 Hz bins
E18_LO_HZ, E18_HI_HZ = 300.0, 2700.0
E18_NEAR_BINS = 2           # a tone is looked for this far either side of a frequency
E18_AGREE_LEVEL_DB = 3.0    # the two "off" readings agree within these, or the channel is not decided
E18_AGREE_TONE_DB = 6.0
E18_START_S = 60.0          # the scanner's start to its window held and streaming
E18_HOLD_S = 900            # ale-scan's longest hold
USB_DEVICES = "/sys/bus/usb/devices"


def e18_has_rsp(usb=None):
    """An SDRplay receiver (USB vendor 1df7, as scripts/station_scan.sh reads it), or the radio table's own SDR."""
    usb = usb or os.environ.get("MARSCOM_SYSFS_USB") or USB_DEVICES
    try:
        for d in os.listdir(usb):
            try:
                with open(os.path.join(usb, d, "idVendor"), encoding="ascii") as f:
                    if f.read().strip() == "1df7":
                        return True
            except OSError:
                continue
    except OSError:
        pass
    return has_own_sdr()


def e18_sdr_input():
    """The input the station's scanner listens on: the radio table's; on a station installed with no /etc table,
    local/sdr-table.json's, as scripts/install_receiver.sh gives it to the ale-scan unit."""
    import sdr_input
    import step0_keyed as s0
    path = s0.RADIOS
    if not os.path.exists(path):
        path = os.path.join(REPO, "local", "sdr-table.json")
    try:
        return sdr_input.sdr_input(path)
    except sdr_input.Refused as e:
        raise Refused(str(e))


def e18_parse_plan(path):
    """[(name, dial_hz, window)] of the plan's automatic-control channels, in plan order; window is 1-based.
    name is the channel's label, else its place W<window>C<channel> (as ale-scan names it). Never a frequency."""
    windows, chans = [], []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                t = ln.split()
                if not t or t[0].startswith("#"):
                    continue
                if t[0] == "window":
                    windows.append([int(round(float(x))) for x in t[2:]])
                elif t[0] == "chan" and len(t) >= 4:
                    chans.append((int(round(float(t[1]))), t[2], "auto" in t[4:]))
    except (OSError, ValueError):
        raise Failed("the scan plan cannot be read")
    out = []
    for hz, label, auto in chans:
        if not auto:
            continue
        for w, dials in enumerate(windows, 1):
            if hz in dials:
                out.append((label if label != "-" else f"W{w}C{dials.index(hz) + 1}", hz, w))
                break
    return out


def e18_plan(run=subprocess.run):
    """(plan path, services) of the scan set now, built as the scanner's launcher builds it (tools/scan_set.py)."""
    p = run([*py("scan_set.py"), "build", "--station-dir", REPO], capture_output=True, text=True, timeout=20,
            stdin=subprocess.DEVNULL)
    words = dict(w.split("=", 1) for w in p.stdout.split() if "=" in w)
    if p.returncode != 0 or not words.get("plan") or not words.get("scanned"):
        raise Refused(f"the scan set cannot be built (exit {p.returncode})")
    return words["plan"], words["scanned"]


def e18_ask(path, line):
    import scan_driver
    return scan_driver.ask_line(path, line)[0]


class E18Scanner:
    """build/ale-scan as the session's own child, on the station's plan and input, with its control socket. Its
    words go nowhere; its log stays in the scratch and is removed (it may name a frequency)."""

    def __init__(self, scratch, plan, services, antenna, exe=None, popen=subprocess.Popen):
        self.exe = exe or os.path.join(REPO, "build", "ale-scan")
        self.sock = os.path.join(scratch, "scan.sock")
        self.log = os.path.join(scratch, "scan.log")
        self.popen, self.proc = popen, None
        self.argv = [self.exe, "--plan", plan, "--services", services, "--default-service", services.split(",")[0],
                     "--no-wwv", "--wwv-dir", os.path.join(scratch, "wwv"), "--control", self.sock] + (
                         ["--antenna", antenna] if antenna else [])

    def start(self, session, window, clock=time.monotonic):
        """Start, order the hold, and wait until the window is held and samples arrive."""
        if not os.access(self.exe, os.X_OK):
            raise Refused("ale-scan is not built in this checkout (build/ale-scan)")
        with open(self.log, "wb") as lf:
            self.proc = self.popen(self.argv, cwd=REPO, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=lf)
        end, ordered, first = clock() + E18_START_S, False, None
        while True:
            beat(session)
            if self.proc.poll() is not None:
                raise Failed(f"the RSP did not start: ale-scan ended (exit {self.proc.returncode})")
            if not ordered:
                rep = e18_ask(self.sock, f"hold {window} {E18_HOLD_S}")
                ordered = bool(rep and rep.get("ok"))
            else:
                at = self.held(window)
                if at is not None:
                    if first is None:
                        first = at
                    elif at > first:
                        return
            if clock() > end:
                raise Failed(f"the RSP did not start: no held window with samples within {E18_START_S:g} s")
            time.sleep(0.5)

    def held(self, window):
        """The stream time when ale-scan says this window is held, else None."""
        st = e18_ask(self.sock, "status")
        if not st or not st.get("ok") or st.get("window") != window or (st.get("hold") or {}).get("window") != window:
            return None
        at = st.get("stream_unix")
        return at if isinstance(at, (int, float)) else None

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=10)  # well inside the guard's heartbeat
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None


def e18_audio(session, conf, scratch, seconds=None, popen=subprocess.Popen):
    """The radio's receive audio, `seconds` of it as int16 mono, recorded as gale-rx records it (the card, or the
    stream audio-source names). Failed when none comes, when it is short, or when it is digital silence."""
    import numpy as np
    import gale_rx
    seconds = E18_AUDIO_S if seconds is None else seconds
    source = conf.get("audio-source", "")
    try:
        channels = 1 if source else int(conf.get("channels") or 1)
        argv = gale_rx.recorder_argv(conf.get("audio-card", ""), channels, source)
    except (gale_rx.Refused, ValueError) as e:
        raise Refused(f"the radio's receive audio: {e}")
    want = int(seconds * E18_RATE) * 2 * channels
    buf = bytearray()
    with open(os.path.join(scratch, "arecord.log"), "wb") as lf:
        p = popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=lf)
        try:
            end = time.monotonic() + seconds + 15
            while len(buf) < want and time.monotonic() < end:
                beat(session)
                if not select.select([p.stdout], [], [], 0.5)[0]:
                    continue
                d = os.read(p.stdout.fileno(), min(65536, want - len(buf)))
                if not d:
                    break
                buf += d
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
    if len(buf) < want:
        raise Failed(f"no audio: {len(buf) // (2 * channels)} of {want // (2 * channels)} samples came")
    x = np.frombuffer(bytes(buf), dtype="<i2")[::channels]
    if not x.any():
        raise Failed("digital silence: every sample is zero")
    return x


def e18_spectrum(x):
    """(level dBFS, power per bin over E18_LO_HZ..E18_HI_HZ as a ratio to the band's median, bin frequencies)."""
    import numpy as np
    v = x.astype(np.float64) / 32768.0
    v = v - v.mean()
    level = 10 * np.log10(max(float(np.mean(v * v)), 1e-20))
    win = np.hanning(E18_NFFT)
    acc = np.zeros(E18_NFFT // 2 + 1)
    for i in range(0, v.size - E18_NFFT + 1, E18_NFFT // 2):
        acc += np.abs(np.fft.rfft(v[i:i + E18_NFFT] * win)) ** 2
    hz = np.fft.rfftfreq(E18_NFFT, 1 / E18_RATE)
    band = (hz >= E18_LO_HZ) & (hz <= E18_HI_HZ)
    p = acc[band]
    return float(level), p / max(float(np.median(p)), 1e-30), hz[band]


def e18_reading(x):
    import numpy as np
    level, ratio, hz = e18_spectrum(x)
    k = int(np.argmax(ratio))
    return {"level_dbfs": level, "tone_hz": float(hz[k]), "tone_db": float(10 * np.log10(max(ratio[k], 1e-20))),
            "bin": k, "ratio": ratio}


def e18_at(reading, k):
    """The reading's tone, dB over the median, within E18_NEAR_BINS of bin k."""
    import numpy as np
    part = reading["ratio"][max(0, k - E18_NEAR_BINS):k + E18_NEAR_BINS + 1]
    return float(10 * np.log10(max(float(part.max()), 1e-20)))


def e18_compare(off1, on, off2):
    """What the RSP makes: {"decided", "level_db", "tone_hz", "tone_db", "why"}. The tone difference is at the
    frequency of the strongest tone with the RSP on. Not decided when the two "off" readings differ."""
    k = on["bin"]
    a, b = e18_at(off1, k), e18_at(off2, k)
    why = []
    if abs(off1["level_dbfs"] - off2["level_dbfs"]) > E18_AGREE_LEVEL_DB:
        why.append("the level differs")
    if abs(a - b) > E18_AGREE_TONE_DB:
        why.append("the tone differs")
    return {"decided": not why, "why": " and ".join(why),
            "level_db": on["level_dbfs"] - (off1["level_dbfs"] + off2["level_dbfs"]) / 2,
            "tone_hz": on["tone_hz"], "tone_db": on["tone_db"] - (a + b) / 2}


def e18_words(r):
    return f"level {r['level_dbfs']:.1f} dBFS, tone {r['tone_hz']:.0f} Hz {r['tone_db']:.1f} dB"


class E18Radio:
    """The station's radio in receive: tune, with the dial and mode read back. Gangleri: CAT; a radio head: the
    unit, which refuses a dial that is not on its authorised list."""

    def __init__(self, conf, row):
        self.conf, self.row = conf, row
        self.unit = is_unit(row)
        self.drv = None if self.unit else open_cat(conf, row)
        self.handle = draws_unit(conf) if self.unit else self.drv

    def read(self):
        import radio_drivers
        try:
            if self.unit:
                got = self.handle.identify()
                return int(got["hz"]), got["mode"]
            return self.handle.read()
        except (radio_drivers.CatError, radio_drivers.Refused) as e:
            raise Failed(f"the dial was not read: {e}")

    def tune(self, hz):
        import radio_drivers
        import radio_mode
        try:
            got = self.handle.tune(hz, radio_mode.DIG)
        except (radio_drivers.CatError, radio_drivers.Refused) as e:
            raise Failed(f"the dial was not set: {e}")
        if tuple(got) != (hz, radio_mode.DIG):
            raise Failed("the dial read back differs from the channel")

    def close(self):
        if self.drv is not None:
            self.drv.close()


def c_e18(s, a, **kw):
    if not e18_has_rsp():
        record_refusal("e18 RSP leakage", s.station, "refused: no RSP or SDR on this station")
        say("e18 RSP leakage: exit 2: this station has no RSP (SDRplay receiver): nothing was measured, not a pass")
        return EXIT_REFUSED

    def body(r):
        conf, _radios, _name, row = station_cat()
        plan, services_scanned = e18_plan()
        channels = e18_parse_plan(plan)
        if not channels:
            raise Refused("the scan plan has no automatic-control channel")
        antenna = e18_sdr_input()
        scanner = E18Scanner(r.scratch, plan, services_scanned, antenna)
        r.trash.extend([scanner.log, os.path.join(r.scratch, "arecord.log"), scanner.sock])
        radio = E18Radio(conf, row)
        results, entry = [], None
        r.rec.update(input=antenna or "default", channels=results)
        try:
            entry = radio.read()
            for name, hz, window in channels:
                try:
                    radio.tune(hz)
                    sleep_beating(s, E18_SETTLE_S)
                    off1 = e18_reading(e18_audio(s, conf, r.scratch))
                    scanner.start(s, window)
                    try:
                        on = e18_reading(e18_audio(s, conf, r.scratch))
                        if scanner.held(window) is None:
                            raise Failed("the scanner left the window during the reading")
                    finally:
                        scanner.stop()
                    sleep_beating(s, E18_SETTLE_S)
                    off2 = e18_reading(e18_audio(s, conf, r.scratch))
                except Failed as e:
                    results.append({"channel": name, "measured": False, "why": str(e)})
                    say(f"e18 channel {name}: not measured: {e}")
                    if str(e).startswith("the RSP did not start"):
                        break
                    continue
                d = e18_compare(off1, on, off2)
                out = {"channel": name, "measured": True}
                for key, reading in (("off_before", off1), ("on", on), ("off_after", off2)):
                    out[key] = {k: round(reading[k], 1) for k in ("level_dbfs", "tone_hz", "tone_db")}
                out["difference"] = {k: round(v, 1) if isinstance(v, float) else v for k, v in d.items()}
                results.append(out)
                made = (f"the RSP makes level {d['level_db']:+.1f} dB, tone at {d['tone_hz']:.0f} Hz "
                        f"{d['tone_db']:+.1f} dB") if d["decided"] else \
                    f"not decided: with the RSP off {d['why']} between the two readings"
                say(f"e18 channel {name}: RSP off: {e18_words(off1)}; on: {e18_words(on)}; off: {e18_words(off2)}; "
                    f"{made}")
        finally:
            scanner.stop()
            try:
                if entry is not None:
                    radio.tune(entry[0])
            except Failed as e:
                say(f"e18: the dial was not set back: {e}")
            finally:
                radio.close()
        done = [c for c in results if c["measured"]]
        undecided = sum(not c["difference"]["decided"] for c in done)
        text = f"{len(done)} of {len(channels)} channels measured, {undecided} not decided"
        if len(done) < len(channels):
            return EXIT_FAIL, f"could not measure: {text}"
        return EXIT_OK, f"report only, no pass limit: {text}"
    return measured("e18 RSP leakage", s, body, **kw)


# ---- e19: the JITC ALE scan test, rate phase (tools/jitc_scan.py), receive only ---------------------

E19 = "e19 JITC ALE scan"


def c_e19(s, a, **kw):
    import jitc_scan
    if not e18_has_rsp():
        record_refusal(E19, s.station, "refused: no RSP or SDR on this station")
        say(f"{E19}: this station has no RSP (SDRplay receiver): nothing was measured, not a pass")
        say("e19 RESULT: NOT MEASURED")
        return EXIT_REFUSED

    def body(r):
        plan, _services = e18_plan()
        antenna = e18_sdr_input()

        def stop(sig, frame):  # the take-over's guard ends a session with SIGTERM
            raise KeyboardInterrupt

        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
        try:
            result, record, trash = jitc_scan.rate_test(r.scratch, plan, jitc_scan.installed_channels(REPO),
                                                        antenna, lambda: beat(s), say)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        r.trash.extend(trash)
        r.rec.update(input=antenna or "default", result=result, **record)
        say(f"e19 RESULT: {result}")
        return jitc_scan.EXIT[result], f"rate phase: {result}"
    return measured(E19, s, body, **kw)


# ---- main -----------------------------------------------------------------------------------------

CHOICES = {"e1": c_e1, "e2": c_e2, "e3": c_e3, "e4": c_e4, "e5": c_e5, "e6": c_e6, "e7": c_e7, "e8": c_e8,
           "e9": c_e9, "e10": c_e10, "e11": c_e11, "e13": c_e13, "e14": c_e14, "e15": c_e15, "e18": c_e18, "e19": c_e19}


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="eng_direct.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="choice", required=True)
    for c in CHOICES:
        p = sub.add_parser(c)
        if c == "e4":
            p.add_argument("--since")
        if c == "e3":
            p.add_argument("--input", choices=E3_INPUTS)
        if c in ("e7", "e11"):
            p.add_argument("--mode", nargs="+" if c == "e11" else None)
    k = sub.add_parser("key")
    k.add_argument("--wav", required=True)
    k.add_argument("--label", required=True)
    k.add_argument("--scratch", required=True)
    sender = sub.add_parser("e15-send")
    sub.add_parser("own-sdr")
    sub.add_parser("e17-hold")
    r = sub.add_parser("e15-record")
    r.add_argument("--label", required=True)
    r.add_argument("--seconds", type=float, required=True)
    r.add_argument("--f0", type=float, default=SWEEP["f0"])
    r.add_argument("--f1", type=float, default=SWEEP["f1"])
    r.add_argument("--keyer", choices=E15_KEYERS, default="har")
    r.add_argument("--har-clock-s", "--keyer-clock-s", dest="har_clock_s", type=float)
    for role in (sender, r):
        role.add_argument("--payload")
        role.add_argument("--token")
    a = ap.parse_args(argv)
    if getattr(a, "payload", None) is not None or getattr(a, "token", None) is not None:
        import re
        if not re.fullmatch("[CD]?[0-9]{1,5}[A-Z]{1,2}", a.payload or "") or not re.fullmatch(
                "[a-f0-9]{16}", a.token or ""):
            ap.error("invalid engineering payload")
    if a.choice == "e7" and isinstance(a.mode, list):
        a.mode = a.mode[0]
    return a


TOOL_CHOICES = ("e2", "e4", "e5", "e6", "e13")  # run a tool; its refusal is recorded here (e1 records its own)


def main(argv=None, env=None):
    a = parse_args(argv)
    station = (env if env is not None else os.environ).get("GREYBEARD_ENG_STATION")
    if a.choice == "own-sdr":  # read only, outside a take-over: tools/eng_pair.py's first question
        say(json.dumps({"own_sdr": has_own_sdr()}))
        return EXIT_OK
    try:
        if a.choice == "key":
            return cmd_key(a, env)
        s = need_session(env)
        station = s.station
        if a.choice == "e17-hold":
            return c_e17_hold(s)
        if a.choice == "e15-send":
            return c_e15_send(s, a)
        if a.choice == "e15-record":
            return c_e15_record(s, a)
        rc = CHOICES[a.choice](s, a)
        if rc == EXIT_REFUSED and a.choice in TOOL_CHOICES:
            record_refusal(a.choice, station, "refused: the tool refused (exit 2); its own lines say why")
        return rc
    except Refused as e:
        record_refusal(a.choice, station, f"refused: {e}")
        say(f"{a.choice}: exit 2: refused: {e}")
        return EXIT_REFUSED
    except Failed as e:
        say(f"{a.choice}: exit 1: failed: {e}")
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
