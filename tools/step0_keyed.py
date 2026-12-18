#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""step0_keyed: what the step 0 scripts share: the station's files, the preconditions and the abort
path of tools/bench_steps.py (the engineering kiosk's BENCH and PTT LINE, test-menu e12), and the
readings and results file that tools/eng_direct.py takes from tools/tx_passband.py,
tools/ptt_timing.py and tools/drive_level.py. Not run by itself.

bench_steps runs on the station, from its checkout, as the station user. Everything it reads is the
station's own: the radio table and the service table under /etc/greybeard-ale, the core's local API
(127.0.0.1:4100), gale-key's status socket. Nothing here keys. The bench key is made only through the core's step_prepare and
step_confirm, which hand it to the station controller and gale-key, and every gate they keep (the
dummy-load interlock, EMCON, the service's table) applies to it.

The preconditions (preconditions(), exit 2 before anything keys):
  service      exactly one station service table opts in and transmits
  transmitter  the radio table's transmitting row is keyed by gale-key (a radio head is keyed by its
               unit, and its only receiver is the transmitting radio)
  own SDR      the radio table has a receive-only row driven by the scanner (ale-scan): the station's
               own SDR, which hears the transmitter by its leakage from the dummy load
  dummy load   the core's steps: dummy_load.ok
  gale-key     status ok, "keyed": false, PTT port held, lines low, EMCON off
               (ldg_tune_walk.gale_key_healthy), and its interlock.dummy_load.ok

Exit codes, shared: 0 pass; 1 failed (the key ran; the measurement did not pass); 2 refused before
anything keyed; 3 driver error (a socket, a file, a tool); 5 PTT off not confirmed.
No output, log or file names a call, an address, a frequency or a serial.
"""
import json
import math
import os
import signal
import socket
import subprocess
import sys
import time
import wave

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import services  # noqa: E402
import ldg_tune_walk as walk  # noqa: E402

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_DRIVER, EXIT_PTT = 0, 1, 2, 3, 5
CORE_API = "127.0.0.1:4100"
ETC = "/etc/greybeard-ale"
RADIOS = os.path.join(ETC, "radios.json")
SCANNER_DRIVER = "ale-scan"
KEYER = "gale-key"
PTT_UNCONFIRMED = walk.PTT_UNCONFIRMED
ARM_S = 0.6  # past the core's 0.5 s arming time between a prepare and its y
RESULTS = os.path.expanduser("~/.local/share/greybeard-ale/step0")


class Refused(Exception):
    """A precondition does not hold: nothing keyed (exit 2)."""


class Failed(Exception):
    """The key ran; what it was for did not pass (exit 1)."""


class Driver(Exception):
    """A socket, a file or a tool did not answer as it should (exit 3)."""


class PttUnconfirmed(Exception):
    """PTT off could not be confirmed after an abort (exit 5)."""


# ---- station files ------------------------------------------------------------------------------

def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise Refused(f"{what} cannot be read ({type(e).__name__})") from None


def station_facts(radios=RADIOS, services_dir=None, service=None, need_sdr=True, owner_uid=0):
    """The station's transmitter row, its own SDR row and the service's table, from the station's
    files. Raises Refused when the station is not one these scripts can work. need_sdr False: a
    station with no SDR of its own is worked too (sdr None), for a step that measures nothing
    (tools/bench_steps.py)."""
    table = read_json(radios, "the radio table")
    rows = table.get("radios") if isinstance(table, dict) else None
    if not isinstance(rows, list):
        raise Refused("the radio table has no radios list")
    tx = [r for r in rows if isinstance(r, dict) and r.get("transmit") is True]
    if len(tx) != 1:
        raise Refused(f"the radio table has {len(tx)} transmitting rows, not one")
    tx = tx[0]
    if tx.get("ptt") != KEYER:
        raise Refused("the transmitter is not keyed by gale-key (a radio head is keyed by its own unit, "
                      "and its only receiver is the transmitting radio)")
    sdr = [r for r in rows if isinstance(r, dict) and r.get("transmit") is False and r.get("receive") is True
           and r.get("driver") == SCANNER_DRIVER]
    if not sdr and need_sdr:
        raise Refused("the radio table has no receive-only SDR row (driver ale-scan): the station has no "
                      "receiver of its own apart from the transmitter")
    try:
        svc = services.step0_service(services_dir, owner_uid)
    except services.ServiceError as e:
        raise Refused(str(e)) from e
    if service is not None and service != svc["service"]:
        raise Refused("the requested service is not the opted-in Step 0 service")
    service = svc["service"]
    radio = svc.get("radio") if isinstance(svc.get("radio"), dict) else {}
    return {"transmitter": tx, "sdr": sdr[0] if sdr else None, "service": service,
            "payload_modes": [m for m in radio.get("payload_modes") or [] if isinstance(m, str)],
            "voice_modes": [m for m in radio.get("voice_modes") or [] if isinstance(m, str)]}


# ---- the station's sockets --------------------------------------------------------------------

class CoreConn:
    """One connection to the core's local API: one JSON object a line each way. A prepare and its
    y must go on the same connection (core docs/api.md, key_prepare)."""

    def __init__(self, addr=CORE_API, timeout=45.0):
        host, _, port = addr.rpartition(":")
        try:
            self.sock = socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout)
        except OSError as e:
            raise Driver(f"the core's API does not answer ({type(e).__name__})") from None
        self.sock.settimeout(timeout)
        self.f = self.sock.makefile("rwb")

    def call(self, req, timeout=None):
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            return walk._lines_call(self.f, req)
        except (OSError, ValueError) as e:
            raise Driver(f"the core's {req.get('cmd')} did not answer ({type(e).__name__})") from None

    def close(self):
        for x in (self.f, self.sock):
            try:
                x.close()
            except OSError:
                pass


class StationIO:
    """The station as the scripts reach it. Tests give a fake with the same methods."""

    def __init__(self, core_addr=CORE_API, gale_key_socket=walk.lt.DEFAULT_GALE_KEY_SOCKET,
                 unkey_socket=walk.DEFAULT_UNKEY_SOCKET, run=subprocess.run):
        self.core_addr = core_addr
        self.gk = walk.GaleKey(gale_key_socket, unkey_socket)
        self.run = run

    def core(self):
        return CoreConn(self.core_addr)

    def steps(self):
        c = self.core()
        try:
            return c.call({"cmd": "steps"})
        finally:
            c.close()

    def bench_session(self):
        return walk.CoreSteps(self.core_addr).session()

    def gale_key_status(self):
        return self.gk.status()

    def unkey(self):
        return self.gk.unkey()

    @staticmethod
    def now():
        return time.time()

    @staticmethod
    def sleep(s):
        time.sleep(s)


# ---- preconditions ------------------------------------------------------------------------------

def preconditions(io, facts, out=print):
    """Every precondition, in order; one PASS line each. Raises Refused at the first that fails."""
    out(f"PASS pre service: {facts['service']}, transmits on this station")
    out("PASS pre transmitter: keyed by gale-key")
    if facts.get("sdr") is not None:
        out("PASS pre own SDR: a receive-only SDR row in the radio table")
    try:
        steps = io.steps()
    except Driver as e:
        raise Refused(str(e)) from None
    dl = ((steps or {}).get("steps") or {}).get("dummy_load") if isinstance(steps, dict) else None
    if not (isinstance(dl, dict) and dl.get("ok") is True):
        raise Refused("the core's steps does not read DUMMY LOAD as confirmed")
    out("PASS pre dummy load: the core's steps reads DUMMY LOAD confirmed")
    st = io.gale_key_status()
    ok, detail = walk.gale_key_healthy(st)
    if not ok:
        raise Refused(detail)
    il = (st.get("interlock") or {}).get("dummy_load") if isinstance(st.get("interlock"), dict) else None
    if not (isinstance(il, dict) and il.get("ok") is True):
        raise Refused("gale-key's dummy-load interlock does not hold")
    out(f"PASS pre gale-key: {detail}; its dummy-load interlock holds")


# ---- the abort path ---------------------------------------------------------------------------

class Interrupted(BaseException):
    pass


class Signals:
    """While a key may run: SIGINT, SIGTERM and SIGHUP raise Interrupted, so the abort path runs."""

    def __enter__(self):
        self.old = {}
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.old[s] = signal.signal(s, self._raise)
        return self

    @staticmethod
    def _raise(signum, _frame):
        raise Interrupted(signal.Signals(signum).name)

    def __exit__(self, *exc):
        for s, h in self.old.items():
            signal.signal(s, h)
        return False


def abort(io, out=print, wait_s=3.0):
    """The unkey on gale-key's unkey socket, then up to wait_s for "keyed": false. Raises
    PttUnconfirmed when it does not come."""
    io.unkey()
    end = io.now() + wait_s
    while True:
        st = io.gale_key_status()
        if isinstance(st, dict) and st.get("keyed") is False:
            out('abort: unkey sent; gale-key says "keyed": false')
            return
        if io.now() >= end:
            raise PttUnconfirmed(PTT_UNCONFIRMED)
        io.sleep(0.2)


# ---- the stairs' levels -------------------------------------------------------------------------

def stairs_levels(item):
    """The stairs' levels as gale_key.make_stairs makes them (tools/gale_key.py stairs_levels), from
    tools/drive_level.py stairs_item's fields."""
    lo, hi, step = float(item["item_from_dbfs"]), float(item["item_to_dbfs"]), float(item["item_step_db"])
    n = int(math.floor((hi - lo) / step + 1e-9)) + 1
    return [round(lo + i * step, 6) for i in range(n)]


def read_wav(path):
    """(rate, mono float samples in -1..1) of a 16-bit PCM WAV, read into memory only."""
    try:
        with wave.open(path, "rb") as w:
            if w.getsampwidth() != 2:
                raise Driver("the capture is not 16-bit PCM")
            rate, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
            x = np.frombuffer(w.readframes(n), dtype="<i2").astype(float) / 32768.0
    except (OSError, wave.Error, EOFError) as e:
        raise Driver(f"the capture cannot be read ({type(e).__name__})") from None
    if ch > 1:
        x = x.reshape(-1, ch)[:, 0]
    return rate, x


# ---- analysis: spectra and bands --------------------------------------------------------------

def db(x):
    return 10.0 * np.log10(np.maximum(np.asarray(x, dtype=float), 1e-30))


def stft_power(x, rate, nfft=512, hop=64):
    """(times of frame centres in s, freqs, power [frames, bins]) with a Hann window."""
    w = np.hanning(nfft)
    n = 1 + max(0, (len(x) - nfft) // hop)
    idx = np.arange(nfft)[None, :] + hop * np.arange(n)[:, None]
    frames = x[idx] * w
    p = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    return (np.arange(n) * hop + nfft / 2) / rate, np.fft.rfftfreq(nfft, 1 / rate), p


def band_track(x, rate, lo, hi, nfft=256, hop=None):
    """(times, band power dB) over lo..hi Hz, frames of nfft with hop (default nfft/4)."""
    t, f, p = stft_power(x, rate, nfft, hop or nfft // 4)
    sel = (f >= lo) & (f <= hi)
    return t, db(p[:, sel].sum(axis=1))


def longest_run(mask):
    """(start, end) indices of the longest run of True in mask, end exclusive; None when none."""
    best, start = None, None
    for i, m in enumerate(list(mask) + [False]):
        if m and start is None:
            start = i
        elif not m and start is not None:
            if best is None or i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    return best


def welch(x, rate, nperseg=512):
    """(freqs, mean power per bin) over Hann segments with half overlap."""
    hop = nperseg // 2
    if len(x) < nperseg:
        raise Failed("too little audio for a spectrum")
    t, f, p = stft_power(x, rate, nperseg, hop)
    return f, p.mean(axis=0)


def crossing_up(freqs, level, ref_hi, point):
    """Going up from ref_hi, the first frequency where level falls below point (dB), interpolated
    between bins; None when it never does."""
    prev = None
    for i in range(len(freqs)):
        if freqs[i] < ref_hi:
            continue
        if level[i] < point:
            if prev is None:
                return float(freqs[i])
            a, b = level[prev], level[i]
            return float(freqs[prev] + (freqs[i] - freqs[prev]) * (a - point) / (a - b))
        prev = i
    return None


def crossing_down(freqs, level, ref_lo, point):
    """Going down from ref_lo, the first frequency where level falls below point; None when never."""
    prev = None
    for i in range(len(freqs) - 1, -1, -1):
        if freqs[i] > ref_lo:
            continue
        if level[i] < point:
            if prev is None:
                return float(freqs[i])
            a, b = level[prev], level[i]
            return float(freqs[prev] - (freqs[prev] - freqs[i]) * (a - point) / (a - b))
        prev = i
    return None


def write_result(name, rec, results_dir=RESULTS):
    """One JSON line in the step's results file (mode 600, its directory 700). No station value."""
    os.makedirs(results_dir, mode=0o700, exist_ok=True)
    path = os.path.join(results_dir, name + ".jsonl")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return path


def utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def finish(name, code, reason, out=print):
    """The last line: the script, its exit and the one-line reason."""
    out(f"{name}: exit {code}: {reason}")
    return code


def round_or_none(v, n=1):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(float(v), n)
