#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_walk: the radio walk of a tester station (issue #169), run on the station by station_char's
`record LABEL walk --ssh`, which copies this tool, the tools it imports and the radio's data file into a scratch
dir in the station's home, and removes them afterwards.

  python3 -I tools/radio_walk.py --data-file radios/FILE.json  < job.json

The job comes on stdin, one JSON object, never on the command line: the two HF frequencies (Hz) and the station's
ports and audio device, from its private profile. In order:

  preflight  pyserial (radio_drivers opens the port with it), numpy (the tone) and aplay are on the station; the
             data file parses; both frequencies are HF and differ; the CAT port is a by-id link to a serial tty
             (gale_rx.check_row_cat_port), the PTT port passes gale_key.check_ptt_port; the tone passes
             eng_gates.level_gate. Any refusal: exit 2, nothing opened.
  identify   the radio answers CAT at the data file's address, and its frequency and mode read back
             (radio_identify.check_cat, on the family driver radio_drivers opens). The dial and mode are saved.
  dig        DIG set and read back on each frequency in turn (radio_drivers' tune; the read back compared here).
  key        a tone keyed into the dummy load on the second frequency: eng_gates.Gangleri.send, the engineering
             kiosk's key (the watchdog, PTT on the profile's line, aplay, PTT off and both lines read back low),
             on the PTT port gale_key.PttPort.open holds here. Not eng_gates.key: a tester station has no take-over,
             no gale-key marker and no root-owned tables, so its take-over, dummy-load marker, and bench channel gates have nothing to read. The caller checks the service table's segments and the
             profile's dummy load and grant before it starts the walk.
  restore    always, once anything was set: the saved dial in DIG (the controller sets DIG only, so a saved mode
             other than DIG is not set, and the result says so), read back and compared.

Every frame passes radio_drivers' guard and allow-list: no 1C, no 0xBE, HF only. One JSON line out: each step's
status and reason, and no frequency. Exit: 0 every step passed; 1 a step failed; 2 refused before anything
opened; 5 PTT off not confirmed (eng_gates EXIT_UNKEY). --test-fakes (tests only): the CAT port may be a pty and
the PTT port a gale-key fake file.

The receive-only walk (issue #172): a job with "receive_only": true, which station_char sends when the radio's
family is set-only (radio_drivers.is_set_only) or the station does not transmit (ptt.method none). Nothing keys.
In order:

  preflight  pyserial, numpy and scipy import; arecord is on the station and ale-rx is beside this tool (station_char
             copies it); the data file parses as a receive-only row's; both frequencies are HF, differ and can be
             set; the CAT port is a by-id link to a serial tty; the audio device is an ALSA name. Any refusal: exit 2.
  identify   a set-only radio (IcomPCR.identify), from either auto update state: G300 (auto update off) with its answer
             read from the radio's status stream, the line drained until quiet, then H101, G300, G0? and J4100 (squelch
             fully open, so the audio carries the band), each answered G000. Any other: the dial and mode read back
             (radio_identify.check_cat) and saved.
  set        each frequency set: a set-only radio by one K0 frame confirmed by G000 (IcomPCR.set); any other by DIG
             set and read back.
  audio      a short arecord on the profile's sound_card.device, resampled 1:6 to the decoders' rate and
             decoded by ale-rx. FAILS when the recording is effectively silent: its RMS level under AUDIO_FLOOR_DBFS
             (a closed squelch, as found on the radio, or no audio path), so a walk never passes on silence. Then
             passes on ale-rx's exit 0. The level, the words decoded and the peak are recorded; the words are counted,
             never a pass condition.
  measure    over the job's tunes, alternating between the two frequencies: the CAT time (a set-only radio: from
             the K0 write to G000; any other: the tune and its read back) and the audio settle time. arecord streams
             throughout; the stream failing AUDIO_FLOOR_DBFS fails the step as the audio step does. The settle time is
             our own measure, not a standard's. Each dwell after a set is cut into 10 ms windows and each window's
             power taken in dB. The reference is the median of the dwell's second half. A dwell is DISTURBED when any
             window of its own second half is more than SETTLE_DB from that reference: the band faded or a signal came
             or went while the radio was already settled, so the dwell says nothing about the radio. Disturbed dwells
             are left out of the settle figures and counted. On a clean dwell the settle time is the end of the last
             window more than SETTLE_DB from the reference (0 when there is none). The step records the CAT time as
             p50, p95 and max in ms over every tune, and the settle time as p50, p95 and max in ms over the clean
             dwells, with the clean and disturbed counts. It fails when fewer than SETTLE_MIN_CLEAN_SHARE of the
             dwells the stream covers are clean (and fewer than 2): too few to stand for the radio.
  scan       scan_step, the route's hook. Without "route" in the job: not run. Route (b) (issue #172; station_char's
             record LABEL walk --ssh --route b): ale-scan --source cat-audio, copied beside this tool with
             radio_cat.py and the station's plan made an audio receiver's (walk-scan.plan, tools/merge_plan.py
             --audio-receiver), runs for the job's scan_s on the radio and the audio device, with the walk's
             driver closed first (the helper opens the port, which takes one holder). When measure passed, its CAT
             p95 and audio settle p95 (over the clean dwells) go to ale-scan (--cat-p95-ms, --settle-ms) over the data file's values, so
             the walk never waits for a commit of them; otherwise ale-scan takes the data file's. Passes on ale-scan's exit 0;
             the words decoded, the visits and the short visits (under one word after CAT and settle) are counted,
             never a pass condition. ROUTE (b) TEST PATH: ale-scan is a second CAT writer (docs/cat-hamlib.md).
  restore    a set-only radio: "not run: set-only, no saved dial", never faked. Any other: the saved dial in DIG,
             read back and compared, as the keyed walk does it.

The exit code is the only gate: 0 no step failed, 1 a step failed, 2 refused before anything opened. Each step
carries "values", [label, value] pairs of counts and times, never a frequency or a decoded word.
"""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_UNKEY = 0, 1, 2, 5
STEPS = ("identify", "dig", "key", "restore")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_:=,.-]{1,64}$")  # an ALSA device name, as aplay -D takes it
JOB_KEYS = {"cat_port", "ptt_port", "ptt_line", "audio_device", "hz", "tone_hz", "tone_s", "tone_dbfs"}
RX_STEPS = ("identify", "set", "audio", "measure", "scan", "restore")
RX_JOB_KEYS = {"receive_only", "cat_port", "audio_device", "hz", "audio_s", "tunes", "dwell_s"}
ROUTE_KEYS = {"route", "scan_s"}  # a route's scan step: route "b" and its seconds (issue #172)
ROUTE_B_SCANNER, ROUTE_B_HELPER, ROUTE_B_PLAN = "ale-scan", "radio_cat.py", "walk-scan.plan"  # beside this tool
ALE_RX = "ale-rx"  # beside this tool on the station: station_char copies the station's build into tools/
CAPTURE_RATE = 48000  # arecord's rate; resampled 1:6 for ale-rx
DECODE_RATE = 8000
SETTLE_WINDOW_S = 0.01
SETTLE_DB = 3.0
SETTLE_MIN_CLEAN_SHARE = 0.5  # the share of covered dwells that must be clean (undisturbed) for the settle figures
# The silence floor: captured audio whose RMS level is under this is effectively silent and fails the walk. Chosen from
# the radio on 2026-12-08: a closed squelch gave -61 dBFS RMS (peak 102 of 32767), the open squelch's band noise
# -28 dBFS. -50 dBFS sits between them, 11 dB above the silence and 22 dB below the night's band noise.
AUDIO_FLOOR_DBFS = -50.0
AUDIO_S_MAX = 60
SCAN_S_MAX = 600
RECORD_CAP_S = AUDIO_S_MAX + 30
DECODE_CAP_S = AUDIO_S_MAX * 10 + 60
SCAN_CAP_S = SCAN_S_MAX + 90
DWELL_CAP_S = 5
STREAM_STOP_S = 5
STREAM_TAIL_S = 0.5  # the stream runs this long past the last dwell
RESTORE_SET_ONLY = "not run: set-only, no saved dial"


class Refused(Exception):
    pass


class _Session:
    """What eng_gates.Gangleri asks of a take-over session, for a station with none: the walk is the one keyer
    while it runs, and nothing on the station can end it but the watchdog and the playback deadline."""

    def heartbeat(self):
        pass

    def marker_ok(self):
        return True


def private(text, job):
    """text with the job's port and device names taken out: they are private (the profile's)."""
    for k in ("cat_port", "ptt_port", "audio_device"):
        v = job.get(k)
        if isinstance(v, str) and v:
            text = text.replace(v, f"the {k.replace('_', ' ')}")
    return text


def preflight(job, data_file, fakes):
    """(spec, wav samples) when the walk may start; Refused naming the first thing that does not hold."""
    try:
        import serial  # noqa: F401  radio_drivers.open_serial
    except ImportError:
        raise Refused("pyserial is not installed on the station (python3 -c 'import serial' fails); nothing opened")
    try:
        import numpy  # noqa: F401  gale_key.make_tone
    except ImportError:
        raise Refused("numpy is not installed on the station; nothing opened")
    import eng_gates
    import gale_key
    import gale_rx
    import radio_drivers
    gale_rx.FAKES = gale_key.FAKES = fakes
    if not isinstance(job, dict) or set(job) != JOB_KEYS:
        raise Refused("the job is not the walk's")
    if not (gale_key.player_path() or "").strip():
        raise Refused("aplay is not on the station")
    try:
        with open(data_file, "rb") as f:
            spec = radio_drivers.parse_radio_file(f.read(), os.path.basename(data_file), transmit=True)  # it keys
    except OSError as e:
        raise Refused(f"the data file: {e.strerror}")
    hz = job["hz"]
    if not isinstance(hz, list) or len(hz) != 2 or hz[0] == hz[1]:
        raise Refused("the walk takes two different frequencies")
    for h in hz:
        radio_drivers.check_hz(h)
        why = radio_drivers.settable(spec, h, "DIG")
        if why:
            raise Refused(f"DIG cannot be set there: {why}")
    if job["ptt_line"] not in gale_key.PTT_LINES:
        raise Refused("the PTT line is rts or dtr")
    if not isinstance(job["audio_device"], str) or not DEVICE_RE.match(job["audio_device"]):
        raise Refused("the audio device is not an ALSA device name")
    if not isinstance(job["cat_port"], str) or not isinstance(job["ptt_port"], str) or job["cat_port"] == job["ptt_port"]:
        raise Refused("the CAT and PTT ports are two ports")
    gale_rx.check_row_cat_port(job["cat_port"])
    gale_key.check_ptt_port(job["ptt_port"])
    x = gale_key.make_tone(float(job["tone_hz"]), float(job["tone_s"]), float(job["tone_dbfs"]))
    try:
        eng_gates.level_gate(x)
    except eng_gates.Refused as e:
        raise Refused(str(e))
    return spec, x


def key(job, x, scratch):
    """eng_gates.Gangleri.send of the tone, on the PTT port held here: (exit code, reason)."""
    import eng_gates
    import gale_key
    try:
        port = gale_key.PttPort.open(job["ptt_port"])
    except (gale_key.Refused, gale_key.Failed) as e:
        return EXIT_FAIL, f"the PTT port was not held: {e}"
    try:
        hc = types.SimpleNamespace(state_dir=scratch, audio_card=None)
        station = eng_gates.Gangleri(_Session(), hc=hc, port=port, line=job["ptt_line"], device=job["audio_device"],
                                     interlock=lambda: None)
        try:
            path = eng_gates.scratch_file(scratch, x, gale_key.OUT_RATE)
        except eng_gates.Refused as e:
            return EXIT_FAIL, str(e)
        code, why = station.send(types.SimpleNamespace(service="walk", label="walk", path=path,
                                                       seconds=x.size / gale_key.OUT_RATE, playback_s=x.size / gale_key.OUT_RATE + gale_key.KEY_MARGIN_S,
                                                       peak=gale_key.peak_dbfs(x)))
        return {eng_gates.EXIT_OK: EXIT_OK, eng_gates.EXIT_UNKEY: EXIT_UNKEY}.get(code, EXIT_FAIL), why
    finally:
        port.close()


def walk(job, data_file, fakes=False, opener=None):
    """(exit code, {step: {"status", "why"}}, refusal or None). opener(spec, port) opens the family driver (tests)."""
    steps = {s: {"status": "not run", "why": ""} for s in STEPS}
    try:
        spec, x = preflight(job, data_file, fakes)
    except Exception as e:  # noqa: BLE001  Refused, the drivers' and gale-key's refusals: nothing opened
        return EXIT_REFUSED, steps, private(str(e), job)
    import radio_drivers
    import radio_identify
    opener = opener or (lambda s, p: radio_drivers.open_driver(s, p))
    code, saved, touched, drv = EXIT_FAIL, None, False, None
    scratch = tempfile.mkdtemp(prefix="walk-", dir=os.path.dirname(os.path.dirname(os.path.abspath(data_file))))
    try:
        drv = opener(spec, job["cat_port"])
        saved = drv.read()
        row = {"spec": spec, "freq_range_hz": list(radio_drivers.FREQ_RANGE_HZ),
               "driver_file": os.path.basename(data_file)}
        steps["identify"] = {"status": "pass", "why": radio_identify.check_cat("the radio", row, drv)[len("PASS "):]}
        for n, hz in enumerate(job["hz"], 1):
            touched = True
            got = drv.tune(hz, "DIG")
            if got != (hz, "DIG"):
                raise radio_drivers.CatError(f"frequency {n}: " + ("the dial read back differs" if got[0] != hz
                                                                    else f"the mode read back {got[1]}"))
        steps["dig"] = {"status": "pass", "why": "DIG set and read back on both frequencies"}
        code, why = key(job, x, scratch)
        steps["key"] = {"status": "pass" if code == EXIT_OK else "fail", "why": private(why, job)}
    except (radio_identify.Fail, radio_drivers.CatError, radio_drivers.Refused) as e:
        failed = "identify" if steps["identify"]["status"] == "not run" else "dig"
        steps[failed] = {"status": "fail", "why": private(str(e), job)}
        code = EXIT_FAIL
    finally:
        if drv is not None and touched:
            steps["restore"], ok = restore(drv, saved)
            if not ok and code == EXIT_OK:
                code = EXIT_FAIL
        if drv is not None:
            drv.close()
        shutil.rmtree(scratch, ignore_errors=True)
    return code, steps, None


def restore(drv, saved):
    """The saved dial set again in DIG and read back: ({"status", "why"}, ok)."""
    import radio_drivers
    hz, mode = saved
    try:
        got = drv.tune(hz, "DIG")
    except (radio_drivers.CatError, radio_drivers.Refused) as e:
        return {"status": "fail", "why": f"the saved dial was not set again: {e}"}, False
    if got[0] != hz:
        return {"status": "fail", "why": "the saved dial did not read back"}, False
    if mode != "DIG":
        return {"status": "pass", "why": f"the saved dial is back, in DIG: the saved mode {mode} is not set, the "
                                         "controller sets DIG only"}, True
    return {"status": "pass", "why": "the saved dial and mode are back"}, True


# ---------------------------------------------------------------- the receive-only walk (issue #172)

def rx_preflight(job, data_file, fakes):
    """The spec when the receive-only walk may start; Refused naming the first thing that does not hold."""
    for mod, why in (("serial", "pyserial is not installed on the station (python3 -c 'import serial' fails)"),
                     ("numpy", "numpy is not installed on the station"),
                     ("scipy", "scipy is not installed on the station")):
        try:
            __import__(mod)
        except ImportError:
            raise Refused(f"{why}; nothing opened")
    import gale_rx
    import radio_drivers
    gale_rx.FAKES = fakes
    if not isinstance(job, dict) or set(job) not in (RX_JOB_KEYS, RX_JOB_KEYS | ROUTE_KEYS) \
            or job["receive_only"] is not True:
        raise Refused("the job is not the receive-only walk's")
    if "route" in job:
        if job["route"] != "b":
            raise Refused("the only route with a scan step is b")
        if not isinstance(job["scan_s"], int) or isinstance(job["scan_s"], bool) or not 5 <= job["scan_s"] <= SCAN_S_MAX:
            raise Refused(f"scan_s is not a whole number from 5 to {SCAN_S_MAX}")
        for f in (ROUTE_B_SCANNER, ROUTE_B_HELPER, ROUTE_B_PLAN):
            if not os.path.isfile(os.path.join(HERE, f)):
                raise Refused(f"route b: {f} is not beside the walk on the station")
    if not shutil.which("arecord"):
        raise Refused("arecord is not on the station")
    if not os.access(os.path.join(HERE, ALE_RX), os.X_OK):
        raise Refused("ale-rx is not beside the walk on the station")
    try:
        with open(data_file, "rb") as f:
            spec = radio_drivers.parse_radio_file(f.read(), os.path.basename(data_file), transmit=False)
    except OSError as e:
        raise Refused(f"the data file: {e.strerror}")
    hz = job["hz"]
    if not isinstance(hz, list) or len(hz) != 2 or hz[0] == hz[1]:
        raise Refused("the walk takes two different frequencies")
    for h in hz:
        radio_drivers.check_hz(h)
        why = radio_drivers.settable(spec, h, "DIG")
        if why:
            raise Refused(f"DIG cannot be set there: {why}")
    if not isinstance(job["audio_device"], str) or not DEVICE_RE.match(job["audio_device"]):
        raise Refused("the audio device is not an ALSA device name")
    if not isinstance(job["cat_port"], str):
        raise Refused("the CAT port is not a path")
    gale_rx.check_row_cat_port(job["cat_port"])
    for k, lo, hi in (("audio_s", 1, AUDIO_S_MAX), ("tunes", 2, 200)):
        if not isinstance(job[k], int) or isinstance(job[k], bool) or not lo <= job[k] <= hi:
            raise Refused(f"{k} is not a whole number from {lo} to {hi}")
    if not isinstance(job["dwell_s"], (int, float)) or isinstance(job["dwell_s"], bool) \
            or not 0.1 <= job["dwell_s"] <= DWELL_CAP_S:
        raise Refused("dwell_s is not 0.1 to 5 s")
    return spec


def step(status, why="", values=()):
    return {"status": status, "why": why, "values": [[str(a), str(b)] for a, b in values]}


def percentiles_ms(xs):
    """[(p50, ms), (p95, ms), (max, ms)] by nearest rank, whole ms."""
    v = sorted(xs)
    rank = lambda q: v[max(0, math.ceil(q * len(v)) - 1)]  # noqa: E731
    return [("p50 ms", round(rank(0.50) * 1000)), ("p95 ms", round(rank(0.95) * 1000)), ("max ms", round(v[-1] * 1000))]


def level_dbfs(x):
    """(RMS level in dBFS, peak in 16-bit counts) of samples x (16-bit scale, as floats). An empty x is -inf."""
    import numpy as np
    if x.size == 0:
        return float("-inf"), 0
    rms = float(np.sqrt(np.mean(np.square(x, dtype=float))))
    return (20 * math.log10(rms / 32768) if rms > 0 else float("-inf")), int(np.max(np.abs(x)))


def silent(x):
    """(why it is silent or None, values): the level check of AUDIO_FLOOR_DBFS on samples x."""
    db, peak = level_dbfs(x)
    values = [("level dBFS", "-inf" if db == float("-inf") else round(db, 1)), ("peak", peak)]
    if db < AUDIO_FLOOR_DBFS:
        return (f"the audio is effectively silent: {values[0][1]} dBFS RMS, under the floor of {AUDIO_FLOOR_DBFS:g} "
                "dBFS (a closed squelch, or no audio path)"), values
    return None, values


def arecord_argv(device, *tail):
    return ["arecord", "-q", "-D", device, "-f", "S16_LE", "-c", "1", "-r", str(CAPTURE_RATE), *tail]


def run_timed(argv, s, *, cap_s, **kwargs):
    s = min(s, cap_s)
    return subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=s, **kwargs)


def audio(job, scratch):
    """arecord for audio_s, resampled 1:6, decoded by ale-rx: a step. Passes on ale-rx's exit 0; the words it
    decoded (uncorrectable ones left out) are counted, never read out."""
    import numpy as np
    from scipy.io import wavfile
    from scipy.signal import resample_poly
    raw = os.path.join(scratch, "audio.wav")
    try:
        p = run_timed(arecord_argv(job["audio_device"], "-t", "wav", "-d", str(job["audio_s"]), raw),
                      job["audio_s"] + 30, cap_s=RECORD_CAP_S, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return step("fail", f"arecord did not run: {type(e).__name__}")
    if p.returncode != 0:
        return step("fail", f"arecord exited {p.returncode}")
    try:
        sr, x = wavfile.read(raw)
    except (OSError, ValueError) as e:
        return step("fail", f"arecord's recording does not read: {type(e).__name__}")
    if sr != CAPTURE_RATE or x.size == 0:
        return step("fail", "arecord's recording is not the rate asked for, or empty")
    x = x.astype(float).reshape(len(x), -1).mean(axis=1)
    quiet, level = silent(x)
    if quiet:
        return step("fail", quiet, [("seconds", job["audio_s"])] + level)
    y = np.clip(np.round(resample_poly(x, 1, CAPTURE_RATE // DECODE_RATE)), -32768, 32767).astype("<i2")
    wav8 = os.path.join(scratch, "audio.8k.wav")
    wavfile.write(wav8, DECODE_RATE, y)
    try:
        d = run_timed([os.path.join(HERE, ALE_RX), wav8], job["audio_s"] * 10 + 60, cap_s=DECODE_CAP_S,
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        return step("fail", f"ale-rx did not run: {type(e).__name__}")
    words = 0
    for line in d.stdout.splitlines():
        try:
            w = json.loads(line)
        except ValueError:
            continue
        if isinstance(w, dict) and w.get("uncorrectable") is False:
            words += 1
    values = [("seconds", job["audio_s"])] + level + [("words decoded", words)]
    if d.returncode != 0:
        return step("fail", f"ale-rx exited {d.returncode}", values)
    return step("pass", "recorded, resampled and decoded by ale-rx (exit 0); the words are counted, not required",
                values)


class Stream:
    """arecord's raw stream on stdout, read in a thread: each chunk with the monotonic time it arrived."""

    def __init__(self, device):
        self.chunks, self.p = [], subprocess.Popen(arecord_argv(device, "-t", "raw"), stdin=subprocess.DEVNULL,
                                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while True:
            b = self.p.stdout.read1(9600) if hasattr(self.p.stdout, "read1") else self.p.stdout.read(9600)
            if not b:
                return
            self.chunks.append((time.monotonic(), b))

    def stop(self):
        if self.p.poll() is None:
            self.p.terminate()
        try:
            self.p.wait(STREAM_STOP_S)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait(STREAM_STOP_S)
        finally:
            self.t.join(STREAM_STOP_S)

    def samples(self):
        """(the monotonic time of sample 0, the samples as floats): sample 0's time is the first chunk's arrival
        less that chunk's length, so a sample's time is its arrival less the capture buffer's delay."""
        import numpy as np
        if not self.chunks:
            return None, np.zeros(0)
        data = b"".join(b for _, b in self.chunks)
        x = np.frombuffer(data[:len(data) // 2 * 2], dtype="<i2").astype(float)
        t0 = self.chunks[0][0] - (len(self.chunks[0][1]) // 2) / CAPTURE_RATE
        return t0, x


def settle_s(x, t0, start, dwell):
    """The audio settle time after a set confirmed at `start` (monotonic): the first 10 ms window from which every
    window to the dwell's end is within SETTLE_DB of the median of the dwell's second half. None when the stream
    does not cover the dwell."""
    got = dwell_settle(x, t0, start, dwell)
    return None if got is None else got[0]


def dwell_settle(x, t0, start, dwell):
    """(settle seconds, disturbed) for the dwell after a set confirmed at `start` (monotonic), as the module's
    docstring states the method: disturbed when a window of the dwell's own second half is more than SETTLE_DB from
    that half's median. None when the stream does not cover the dwell."""
    import numpy as np
    n = int(SETTLE_WINDOW_S * CAPTURE_RATE)
    a, b = int((start - t0) * CAPTURE_RATE), int((start + dwell - t0) * CAPTURE_RATE)
    if a < 0 or b > len(x) or b - a < 4 * n:
        return None
    seg = x[a:a + (b - a) // n * n].reshape(-1, n)
    db = 10 * np.log10(np.mean(seg * seg, axis=1) + 1e-9)
    ref = float(np.median(db[len(db) // 2:]))
    out = np.abs(db - ref) > SETTLE_DB
    bad = np.nonzero(out)[0]
    disturbed = bool(out[len(db) // 2:].any())
    return (0.0 if bad.size == 0 else (int(bad[-1]) + 1) * SETTLE_WINDOW_S), disturbed


def settle_stats(dwells):
    """(why the settle figures fail or None, values) from dwell_settle's results for the covered dwells: p50, p95 and
    max over the clean ones, the clean count and the disturbed count left out."""
    clean = [s for s, d in dwells if not d]
    values = [("audio settle tunes", len(clean)), ("audio settle disturbed left out", len(dwells) - len(clean))]
    need = max(2, math.ceil(SETTLE_MIN_CLEAN_SHARE * len(dwells)))
    if len(clean) < need:
        return (f"too few clean dwells for the settle time: {len(clean)} of {len(dwells)}, {need} needed (the band "
                f"was too active: {len(dwells) - len(clean)} disturbed)"), values
    return None, [(f"audio settle {k}", v) for k, v in percentiles_ms(clean)] + values


def sleep_dwell(s, *, cap_s):
    s = min(s, cap_s)
    time.sleep(s)


def measure(drv, job, set_once):
    """Over job["tunes"] sets alternating between the two frequencies: the CAT time and the audio settle time, as
    p50, p95 and max in ms. set_once(hz) sets one frequency and returns the CAT seconds."""
    import radio_drivers
    try:
        stream = Stream(job["audio_device"])
    except OSError as e:
        return step("fail", f"arecord did not start: {type(e).__name__}")
    cat, done = [], []
    failed = None
    try:
        sleep_dwell(job["dwell_s"], cap_s=0.5)  # the stream is running before the first set
        for i in range(job["tunes"]):
            try:
                cat.append(set_once(job["hz"][i % 2]))
            except (radio_drivers.CatError, radio_drivers.Refused) as e:
                failed = f"set {i + 1} of {job['tunes']}: {e}"
                break
            done.append(time.monotonic())
            sleep_dwell(job["dwell_s"], cap_s=DWELL_CAP_S)
        time.sleep(STREAM_TAIL_S)  # the capture buffer's delay: the last dwell reaches the stream too
    finally:
        try:
            stream.stop()
        except subprocess.TimeoutExpired:
            failed = failed or "arecord did not exit after kill"
    if failed:
        return step("fail", failed, [("tunes", len(cat))])
    t0, x = stream.samples()
    dwells = [] if t0 is None else [d for d in (dwell_settle(x, t0, t, job["dwell_s"]) for t in done) if d is not None]
    values = [("tunes", len(cat))] + [(f"CAT {k}", v) for k, v in percentiles_ms(cat)]
    if not dwells:
        return step("fail", "arecord's stream did not cover the sets: no audio settle time", values)
    quiet, level = silent(x)
    values += [(f"stream {k}", v) for k, v in level]
    if quiet:
        return step("fail", f"the stream: {quiet}", values)
    why, settle = settle_stats(dwells)
    values += settle
    if why:
        return step("fail", why, values)
    return step("pass", "CAT times over the tunes, audio settle times over the clean dwells (disturbed ones left "
                        "out)", values)


def scan_step(drv, spec, job, scratch):
    """ROUTE HOOK (issue #172): the route-specific scan step of the receive-only walk, run after measure and
    before restore. drv: the open family driver (a set-only one has set(hz, mode) and confirm(), never read()); spec:
    the parsed data file; job: the walk's job (its two frequencies in job["hz"], never printed); scratch: a
    private directory removed after the walk. Returns step(status, why, values): status "pass", "fail" or "not run";
    a "fail" makes the walk exit 1. Words decoded go in values as counts, never as a pass condition. A job with no
    route runs no scan (the shared base's "not run"); route "b" runs scan_route_b."""
    if job.get("route") == "b":
        return scan_route_b(spec, job, scratch)
    return step("not run", "no scan step on the shared base: a route fills radio_walk.scan_step")


def measured_ms(measure_step):
    """{"cat_p95_ms", "settle_ms"} from a passed measure step's values, else None."""
    if measure_step.get("status") != "pass":
        return None
    v = dict(measure_step.get("values", []))
    try:
        return {"cat_p95_ms": int(v["CAT p95 ms"]), "settle_ms": int(v["audio settle p95 ms"])}
    except (KeyError, ValueError):
        return None


def scan_route_b(spec, job, scratch):
    """Route (b): ale-scan --source cat-audio on the station's plan, made an audio receiver's, for scan_s. The walk's
    driver is closed before (rx_walk). job["measured"], when there: the walk's own CAT p95 and settle p95, given to
    ale-scan over the data file's. Passes on exit 0; words, visits and short visits counted."""
    data = os.path.join(scratch, "radio.json")
    with open(data, "w", encoding="utf-8") as f:
        json.dump(spec, f)
    argv = [os.path.join(HERE, ROUTE_B_SCANNER), "--plan", os.path.join(HERE, ROUTE_B_PLAN), "--source", "cat-audio",
            "--data-file", data, "--cat-port", job["cat_port"], "--audio-device", job["audio_device"],
            "--cat-helper", os.path.join(HERE, ROUTE_B_HELPER), "--stop-at", f"{time.time() + job['scan_s']:.3f}"]
    got = job.get("measured")
    if got:
        argv += ["--cat-p95-ms", str(got["cat_p95_ms"]), "--settle-ms", str(got["settle_ms"])]
    try:
        p = run_timed(argv, job["scan_s"] + 90, cap_s=SCAN_CAP_S, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      text=True, cwd=scratch)
    except (OSError, subprocess.TimeoutExpired) as e:
        return step("fail", f"ale-scan did not run: {type(e).__name__}")
    words = 0
    for line in p.stdout.splitlines():
        try:
            w = json.loads(line)
        except ValueError:
            continue
        if isinstance(w, dict) and "word" in w:
            words += 1
    visits = short = None
    said = [ln for ln in p.stderr.splitlines() if ln.startswith("ale-scan: ")]
    for ln in said:
        m = re.match(r"^ale-scan: cat-audio: (\d+) short visits of (\d+) ", ln)
        if m:
            short, visits = int(m.group(1)), int(m.group(2))
    values = [("seconds", job["scan_s"]),
              ("timing from", "the walk's measure" if got else "the data file"),
              ("visits", visits if visits is not None else "none"),
              ("short visits", short if short is not None else "none"), ("words decoded", words)]
    if p.returncode != 0:
        why = next((ln for ln in reversed(said) if "refused" in ln or "cat-audio:" in ln), said[-1] if said else "")
        return step("fail", f"ale-scan exited {p.returncode}" + (f": {why[len('ale-scan: '):]}" if why else ""), values)
    return step("pass", "ale-scan --source cat-audio scanned the station's plan (exit 0); the words are counted, not "
                        "required, and a short visit is heard and counted", values)


def rx_walk(job, data_file, fakes=False, opener=None):
    """The receive-only walk: (exit code, {step: {"status", "why", "values"}}, refusal or None)."""
    steps = {s: step("not run") for s in RX_STEPS}
    try:
        spec = rx_preflight(job, data_file, fakes)
    except Exception as e:  # noqa: BLE001  Refused, the drivers' and gale-rx's refusals: nothing opened
        return EXIT_REFUSED, steps, private(str(e), job)
    import radio_drivers
    import radio_identify
    set_only = radio_drivers.is_set_only(spec)
    opener = opener or (lambda s, p: radio_drivers.open_driver(s, p))
    saved, touched, drv = None, False, None
    scratch = tempfile.mkdtemp(prefix="walk-", dir=os.path.dirname(os.path.dirname(os.path.abspath(data_file))))

    def set_once(hz):
        if set_only:
            return drv.set(hz, "DIG")
        t = time.monotonic()
        got = drv.tune(hz, "DIG")
        took = time.monotonic() - t
        if got != (hz, "DIG"):
            raise radio_drivers.CatError("the dial read back differs" if got[0] != hz else f"the mode read back {got[1]}")
        return took

    try:
        try:
            drv = opener(spec, job["cat_port"])
            if set_only:
                drv.identify()
                steps["identify"] = step(
                    "pass", f"{spec['model']} ({spec['family']}): G300, H101, G300, G0? and J4100 (squelch open) "
                            "answered G000",
                    [("status frames skipped", drv.unsolicited), ("bytes resynced", drv.resynced)])
            else:
                saved = drv.read()
                row = {"spec": spec, "freq_range_hz": list(radio_drivers.FREQ_RANGE_HZ),
                       "driver_file": os.path.basename(data_file)}
                steps["identify"] = step("pass", radio_identify.check_cat("the radio", row, drv)[len("PASS "):])
            for n, hz in enumerate(job["hz"], 1):
                touched = True
                try:
                    set_once(hz)
                except radio_drivers.CatError as e:
                    raise radio_drivers.CatError(f"frequency {n}: {e}")
            steps["set"] = step("pass", "K0 set on both frequencies, each confirmed by G000" if set_only
                                else "DIG set and read back on both frequencies")
        except (radio_identify.Fail, radio_drivers.CatError, radio_drivers.Refused) as e:
            failed = "identify" if steps["identify"]["status"] == "not run" else "set"
            steps[failed] = step("fail", private(str(e), job))
        if steps["set"]["status"] == "pass":
            steps["audio"] = audio(job, scratch)
            steps["measure"] = measure(drv, job, set_once)
            route_b = job.get("route") == "b"
            if route_b:  # ale-scan's CAT helper opens the port itself: the walk lets go of it first
                drv.close()
            scan_job = dict(job, measured=measured_ms(steps["measure"])) if route_b else job
            try:
                steps["scan"] = scan_step(drv, spec, scan_job, scratch)
            except Exception as e:  # noqa: BLE001  a route's hook that raises is a failed scan, not a lost walk
                steps["scan"] = step("fail", f"{type(e).__name__}: {e}")
            if route_b and not set_only:  # the restore below needs the port again
                drv = opener(spec, job["cat_port"])
            for s in ("audio", "measure", "scan"):
                steps[s]["why"] = private(steps[s]["why"], job)
    finally:
        if set_only:
            steps["restore"] = step("not run", RESTORE_SET_ONLY)
        elif drv is not None and touched:
            r, _ = restore(drv, saved)
            steps["restore"] = step(r["status"], private(r["why"], job))
        if drv is not None:
            drv.close()
        shutil.rmtree(scratch, ignore_errors=True)
    code = EXIT_FAIL if any(st["status"] == "fail" for st in steps.values()) else EXIT_OK
    return code, steps, None


def main(argv=None, stdin=None, out=None):
    ap = argparse.ArgumentParser(prog="radio_walk.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--data-file", required=True)
    ap.add_argument("--test-fakes", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    out = out or sys.stdout
    try:
        job = json.loads((stdin or sys.stdin).read(4096))
    except ValueError:
        job = None
    job = job if isinstance(job, dict) else {}
    rx = job.get("receive_only") is True
    try:
        code, steps, refused = (rx_walk if rx else walk)(job, a.data_file, fakes=a.test_fakes)
    except Exception as e:  # noqa: BLE001  one line, exit 1
        code = EXIT_FAIL
        steps = {s: step("not run") for s in RX_STEPS} if rx else {s: {"status": "not run", "why": ""} for s in STEPS}
        refused = None
        steps["identify"]["why"] = private(f"{type(e).__name__}: {e}", job)
    doc = {"exit": code, "refused": refused, "steps": steps}
    if rx:
        doc["receive_only"] = True
    out.write(json.dumps(doc) + "\n")
    out.flush()
    return code


if __name__ == "__main__":
    sys.exit(main())
