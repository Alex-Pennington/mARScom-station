#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""rt-air: the air between T1's two stand stations, the one thing on the stand that is not a module
of the station (ROADMAP 4.1 rule 2: the harness drives the real modules and fakes only the boundary
the station crosses, the core's line API and the air).

  rt_air.py --spool DIR --group G --port P [--status FILE] [--dial-file FILE]

A station's PTT gate (tools/gale_key.py) plays each burst it keys with aplay; on the stand that
aplay is the fake of tests/rt_stand.py, which drops a copy of the WAV in this station's air spool.
This process is what the far station's antenna hears: one continuous RTP L16 stream, 48 kHz mono,
of quiet noise with each spooled burst in it, in the order keyed, at real-time pace. It is sent by
tools/rtp_send.py's own sender (send(): RTP and RTCP, the 857Draws unit's wire), with only its
capture swapped for this one: the sound card is what the air fakes. The far station's live decoder
(tools/live_110a.py) is on that group, as on a station.

Each burst is removed from the spool once read. Nothing here keys, opens a device or leaves the
host (TTL 0).

The air is channel-aware (--dial-file): a burst's name carries the dial its sender's radio was on when it
keyed ("<n>-<dial>.wav", written by the stand's aplay and its fake draws-send), and the far station hears it
only while its own radio is on that dial (the file holds the far radio's dial, kept by the stand). A burst
on another dial is dropped and logged, never played: the far station hears only quiet then. A burst whose
name carries no dial, or a far station whose dial is not known, is heard as before.

A channel may be noisy (--noise-file): the file, when it is there, maps a dial to the peak of uniform noise
added to every burst keyed on that dial, read again at each burst (T1's LQA case writes it, and removes it). A
burst on any other dial is heard as before.
"""
import argparse
import array
import json
import os
import random
import sys
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import rtp_send  # noqa: E402

RATE = rtp_send.RATE
NOISE = 24  # peak of the quiet between bursts, in 16-bit units


def load_burst(path):
    """A WAV as 48 kHz mono S16 samples: the first channel; another rate resampled linearly."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"{path}: {8 * w.getsampwidth()}-bit, not 16-bit")
        ch, rate, raw = w.getnchannels(), w.getframerate(), w.readframes(w.getnframes())
    s = array.array("h")
    s.frombytes(raw)
    if sys.byteorder == "big":
        s.byteswap()
    if ch > 1:
        s = s[::ch]
    if rate != RATE:
        n = int(len(s) * RATE / rate)
        out = array.array("h", bytes(2 * n))
        for i in range(n):
            x = i * rate / RATE
            j = int(x)
            f = x - j
            a = s[j] if j < len(s) else 0
            b = s[j + 1] if j + 1 < len(s) else a
            out[i] = int(a + (b - a) * f)
        s = out
    return s


def burst_dial(name):
    """The sender's dial a spooled burst's name carries ("<n>-<dial>.wav"), or None."""
    stem = name[:-4] if name.endswith(".wav") else name
    part = stem.rsplit("-", 1)
    return int(part[1]) if len(part) == 2 and part[1].isdigit() else None


def far_dial(path):
    """The far radio's dial from its dial file, or None when there is none or it cannot be read."""
    if not path:
        return None
    try:
        t = open(path, encoding="ascii").read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return int(t) if t.isdigit() else None


DIAL_FILE = None  # --dial-file: the far station's radio's dial (main sets it)
NOISE_FILE = None  # --noise-file: {dial: noise peak} for the channels made noisy (main sets it)


def burst_noise(dial, path=None):
    """The peak of the noise added to a burst keyed on dial (--noise-file), or 0."""
    path = NOISE_FILE if path is None else path
    if not path or dial is None:
        return 0
    try:
        with open(path, encoding="ascii") as f:
            peak = json.load(f).get(str(dial), 0)
    except (OSError, ValueError, UnicodeDecodeError, AttributeError):
        return 0
    return int(peak) if isinstance(peak, int) and 0 < peak < 32768 else 0


def add_noise(s, peak):
    """Uniform noise of that peak added to samples s, in place, clipped to 16 bits."""
    r, span = random.random, 2 * peak
    for i in range(len(s)):
        s[i] = max(-32768, min(32767, s[i] + int(r() * span) - peak))


class AirCapture:
    """rtp_send's capture, made of the air: quiet noise, and each spooled burst in turn, when the far
    radio is on the burst's dial. Paced at real time from its own start, as rtp_send's FileCapture is."""

    def __init__(self, spool, *_):
        self.spool = spool
        self.t0 = time.time()
        self.n = 0
        self.buf = array.array("h")
        self.played = 0

    def _next(self):
        try:
            names = sorted(x for x in os.listdir(self.spool) if x.endswith(".wav") and not x.startswith("."))
        except OSError:
            return
        if not names:
            return
        while names:  # a burst on another dial than the far radio's is dropped, and the next one looked at
            sent, far = burst_dial(names[0]), far_dial(DIAL_FILE)
            if sent is None or far is None or sent == far:
                break
            rtp_send.log({"event": "rt-air-burst", "file": names[0], "heard": False,
                          "why": "the far radio is on another dial"})
            os.unlink(os.path.join(self.spool, names.pop(0)))
        if not names:
            return
        p = os.path.join(self.spool, names[0])
        try:
            os.unlink(os.path.join(self.spool, ".drop-next"))
        except FileNotFoundError:
            pass
        else:
            os.unlink(p)
            rtp_send.log({"event": "rt-air-burst", "file": names[0], "heard": False,
                          "why": "intentional bench loss"})
            return
        try:
            self.buf = load_burst(p)
            noise = burst_noise(burst_dial(names[0]))
            if noise:
                add_noise(self.buf, noise)
            self.played += 1
            rtp_send.log({"event": "rt-air-burst", "file": names[0], "samples": len(self.buf),
                          "seconds": round(len(self.buf) / RATE, 2), "played": self.played, "noise": noise})
        except (OSError, ValueError, EOFError, wave.Error) as e:
            rtp_send.log({"event": "rt-air-burst", "file": names[0], "ok": False, "error": str(e)})
        os.unlink(p)

    def read(self, frames):
        if not self.buf:
            self._next()
        take = self.buf[:frames]
        del self.buf[:frames]
        if len(take) < frames:
            take.extend(random.randint(-NOISE, NOISE) for _ in range(frames - len(take)))
        if sys.byteorder == "big":
            take.byteswap()
        self.n += frames
        wait = self.t0 + self.n / RATE - time.time()
        if wait > 0:
            time.sleep(wait)
        return frames, take.tobytes()

    def recover(self, rc):
        return 0

    def capture_point(self):
        return 0, self.t0 + self.n / RATE

    def close(self):
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rt-air", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spool", required=True, help="the keying station's air spool (its aplay drops each burst here)")
    ap.add_argument("--group", required=True, help="the far station's RTP group")
    ap.add_argument("--port", type=int, required=True, help="its RTP port; RTCP on port + 1")
    ap.add_argument("--status", default="")
    ap.add_argument("--dial-file", default="", help="the far radio's dial, kept by the stand: a burst on another dial is not heard")
    ap.add_argument("--noise-file", default="", help="{dial: noise peak}: a burst keyed on that dial is heard with that noise")
    a = ap.parse_args(argv)
    global DIAL_FILE, NOISE_FILE
    DIAL_FILE = a.dial_file or None
    NOISE_FILE = a.noise_file or None
    os.makedirs(a.spool, exist_ok=True)
    rtp_send.FileCapture = AirCapture  # send() builds its capture from --input: here, the air
    s = argparse.Namespace(card="", group=a.group, port=a.port, iface="", ttl=0, status=a.status, input=a.spool,
                           run_s=0.0, test_xrun_at=0, test_xrun_frames=0, test_fail_reads=False)
    return rtp_send.send(s)


if __name__ == "__main__":
    sys.exit(main())
