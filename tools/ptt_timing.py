#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ptt-timing: the transmitter's key-up and key-down, read from the audio at the station's own SDR, by
the leakage from the dummy load. Step 0, "The radio keyed into the dummy load". The engineering kiosk
keys the tone and takes this reading (tools/eng_direct.py, test-menu e9); this script keys nothing.

  python3 -I tools/ptt_timing.py analyse WAV          the reading alone, on a recording

The reading (reading()), printed:
       tone on and off   where the 1000 Hz tone (an 80 Hz band) crosses 6 dB under its steady level;
                         its rise and fall, 10 % to 90 % of its amplitude (the band's own response
                         puts a floor of about 11 ms on both)
       RF on and off     going out from the tone's edges, where the transmitter's own noise
                         (300-3300 Hz, the tone taken out by an 8th-order band-stop over 800-1200 Hz,
                         its power averaged over 50 ms) falls half way between its unkeyed and keyed
                         levels; read only when keying lifts it 1.5 dB or more
       key-up lead       RF on to tone on: the transmitter up ahead of the audio
       key-down tail     tone off to RF off: the transmitter still up after the audio
       keyed at RF       RF on to RF off, beside the key's keyed_s (PTT on to PTT off) when the
                         caller gives it: their difference is the key-up delay less the key-down delay
Exit 0 when every one of these was read; 1 when one was not (the tone under 10 dB over the floor,
the transmitter's noise not lifted 1.5 dB); 3 when the file cannot be read.
"""
import argparse
import os
import sys

import numpy as np
from scipy.signal import butter, hilbert, sosfiltfilt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import step0_keyed as s0  # noqa: E402

walk = s0.walk
NAME = "ptt-timing"
TONE_HZ = walk.TONE_HZ
MIN_SNR_DB = 10.0
MIN_LIFT_DB = 1.5
RF_SMOOTH_MS = 50  # the transmitter's noise over 3 kHz, averaged this long, holds within about 0.4 dB


def envelope_db(x, rate, band, smooth_ms, stop=None):
    """The power envelope (dB) of x through a band-pass filter (band, Hz), with an 8th-order
    band-stop over stop (Hz) when given, both run forwards and backwards; smoothed over smooth_ms."""
    y = sosfiltfilt(butter(4, list(band), btype="band", fs=rate, output="sos"), x)
    if stop is not None:
        y = sosfiltfilt(butter(8, list(stop), btype="bandstop", fs=rate, output="sos"), y)
    n = max(1, int(rate * smooth_ms / 1000))
    return s0.db(np.convolve(np.abs(hilbert(y)) ** 2, np.ones(n) / n, mode="same"))


def first_cross(e, level, a, b, rising=True):
    """The first index in [a, b) where e crosses level, interpolated; None when it does not."""
    a, b = max(1, a), min(len(e), b)
    for i in range(a, b):
        if rising and e[i - 1] < level <= e[i]:
            return i - 1 + (level - e[i - 1]) / (e[i] - e[i - 1])
        if not rising and e[i - 1] >= level > e[i]:
            return i - 1 + (e[i - 1] - level) / (e[i - 1] - e[i])
    return None


def nearest_below(e, level, start, stop, step):
    """From start towards stop (step -1 or 1), the first crossing below level: the edge of the
    keyed stretch that holds start, interpolated; None when e stays above level."""
    lo, hi = 1, len(e) - 1
    i = min(max(start, lo), hi)
    stop = min(max(stop, lo), hi)
    while i != stop:
        j = i + step
        if e[j] < level <= e[i]:
            return i + step * (e[i] - level) / (e[i] - e[j])
        i = j
    return None


def last_cross(e, level, a, b):
    """The last falling crossing of level in [a, b), interpolated; None when none."""
    a, b = max(1, a), min(len(e), b)
    for i in range(b - 1, a - 1, -1):
        if e[i - 1] >= level > e[i]:
            return i - 1 + (e[i - 1] - level) / (e[i - 1] - e[i])
    return None


def reading(x, rate):
    """The tone's and the transmitter's edges in one capture, in seconds from its start, and the
    measures from them. Raises Failed when the tone or the transmitter's lift cannot be read."""
    tone = envelope_db(x, rate, (TONE_HZ - 40, TONE_HZ + 40), 2)
    lo, hi = np.percentile(tone, 5), np.percentile(tone, 99.5)
    run = s0.longest_run(tone > lo + 0.5 * (hi - lo))
    if run is None or run[1] - run[0] < rate:
        raise s0.Failed("no tone of 1 s or more in the capture")
    a, b = run
    mid = slice(a + int(0.5 * rate), max(a + int(0.5 * rate) + 1, b - int(0.5 * rate)))
    steady = float(np.median(tone[mid]))
    pre = tone[:max(0, a - int(0.3 * rate))]
    floor = float(np.median(pre)) if len(pre) > rate // 10 else float(lo)
    if steady - floor < MIN_SNR_DB:
        raise s0.Failed(f"the tone stands {steady - floor:.1f} dB over the floor, under {MIN_SNR_DB:g} dB")
    w = int(0.3 * rate)
    on = first_cross(tone, steady - 6, a - w, a + w)
    off = last_cross(tone, steady - 6, b - w, b + w)
    r10, r90 = first_cross(tone, steady - 20, a - w, a + w), first_cross(tone, steady - 0.92, a - w, a + w)
    f90, f10 = last_cross(tone, steady - 0.92, b - w, b + w), last_cross(tone, steady - 20, b - w, b + w)
    if None in (on, off):
        raise s0.Failed("the tone's edges cannot be read")
    rf = envelope_db(x, rate, (300, 3300), RF_SMOOTH_MS, stop=(TONE_HZ - 200, TONE_HZ + 200))
    un = rf[:max(0, int(on) - int(0.5 * rate))]
    keyed = rf[int(on) + int(0.2 * rate):int(off) - int(0.2 * rate)]
    if len(un) < rate // 10 or len(keyed) < rate // 10:
        raise s0.Failed("too little audio either side of the key to read the transmitter's lift")
    u, k = float(np.median(un)), float(np.median(keyed))
    lift = k - u
    out = {"tone_on_s": on / rate, "tone_off_s": off / rate, "tone_db_over_floor": steady - floor,
           "rise_ms": None if None in (r10, r90) else (r90 - r10) / rate * 1000,
           "fall_ms": None if None in (f90, f10) else (f10 - f90) / rate * 1000,
           "rf_lift_db": lift, "rf_on_s": None, "rf_off_s": None}
    if lift < MIN_LIFT_DB:
        raise s0.Failed(
            f"keying lifts the transmitter's noise {lift:.1f} dB at the SDR, under {MIN_LIFT_DB:g} dB: RF on and "
            "off cannot be read")
    half = u + lift / 2
    rf_on = nearest_below(rf, half, int(on), int(on) - int(0.5 * rate), -1)
    rf_off = nearest_below(rf, half, int(off), int(off) + int(0.5 * rate), 1)
    if rf_on is None or rf_off is None:
        raise s0.Failed("the transmitter's RF on or off cannot be read")
    out.update(rf_on_s=rf_on / rate, rf_off_s=rf_off / rate)
    out["key_up_lead_ms"] = (out["tone_on_s"] - out["rf_on_s"]) * 1000
    out["key_down_tail_ms"] = (out["rf_off_s"] - out["tone_off_s"]) * 1000
    out["rf_keyed_s"] = out["rf_off_s"] - out["rf_on_s"]
    return out


def shown(r, keyed_s=None):
    t = (f"key-up lead {r['key_up_lead_ms']:.1f} ms (RF on to tone on); key-down tail {r['key_down_tail_ms']:.1f} ms "
         f"(tone off to RF off); tone rise {s0.round_or_none(r['rise_ms'])} ms, fall {s0.round_or_none(r['fall_ms'])} ms; "
         f"keyed at RF {r['rf_keyed_s']:.3f} s")
    if keyed_s is not None:
        t += f", gale-key's PTT on to off {keyed_s:.3f} s (difference {(keyed_s - r['rf_keyed_s']) * 1000:.1f} ms)"
    return t + f"; tone {r['tone_db_over_floor']:.1f} dB over the floor, keying lifts the noise {r['rf_lift_db']:.1f} dB"


def run_analyse(o, out=print):
    try:
        rate, x = s0.read_wav(o.wav)
        r = reading(x, rate)
    except s0.Failed as e:
        return s0.finish(NAME, s0.EXIT_FAIL, f"failed: {e}", out)
    except s0.Driver as e:
        return s0.finish(NAME, s0.EXIT_DRIVER, f"driver: {e}", out)
    out("MEASURED " + shown(r))
    return s0.finish(NAME, s0.EXIT_OK, f"measured: key-up lead {r['key_up_lead_ms']:.1f} ms, key-down tail "
                     f"{r['key_down_tail_ms']:.1f} ms", out)


def main(argv=None, **kw):
    ap = argparse.ArgumentParser(prog="ptt_timing.py", description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("analyse").add_argument("wav")
    return run_analyse(ap.parse_args(argv), kw.get("out", print))


if __name__ == "__main__":
    sys.exit(main())
