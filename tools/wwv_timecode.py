#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""wwv_timecode: decode WWV's 100 Hz time code from AM audio, and time the station's clock against it.

  python3 -I wwv_timecode.py --audio FILE --rate HZ --when FILE --out FILE [--first-lag-ms MS]

Standard library only: station_char's record rx copies this one file to a station (a Raspberry Pi with nothing but
the rtl-sdr package and the system python3) and runs it there, beside the audio, which never leaves the station.

--audio is rtl_fm's AM output: raw signed 16-bit little-endian mono at --rate (a multiple of 100). --when is one line
the capture command wrote: the station's UTC clock before rtl_fm started, rtl_fm's exit code, the clock after it
ended, and the clock when rtl_fm's first output bytes arrived (date -u +%s.%N, an integer, date -u +%s.%N, and
date -u +%s.%N or nothing). --first-lag-ms is the most the first sample can precede that last stamp: rtl_fm's first
buffer's fill time and the stamp's own delay. --out gets one JSON object (RESULT_KEYS); the exit code is 0 when it was
written, 2 on bad use or an unreadable input.

The format, from NIST SP 250-67, "NIST Time and Frequency Radio Stations: WWV, WWVH, and WWVB" (G. K. Nelson,
M. A. Lombardi, D. T. Okayama, January 2005), ch. 2, sections e) and f), Figures 2.5 to 2.7; filed in this repo at
docs/sources/nist-sp250-67.pdf, from https://nvlpubs.nist.gov/nistpubs/Legacy/SP/nistspecialpublication250-67.pdf:
  - one bit a second, sent as the length of a 100 Hz subcarrier pulse: 0 is 200 ms, 1 is 500 ms, a position marker
    800 ms, each less its first 30 ms (the protected zone around the second tick), so 170, 470 and 770 ms, starting
    30 ms after the second;
  - the position markers P1 to P5 at seconds 9, 19, 29, 39, 49 and P0 at second 59; second 0 carries no pulse, and
    that "hole" with P0 before it is the frame reference marker R, the start of the minute;
  - BCD, least significant bit first: year units 4-7, minutes 10-13 and 15-17, hours 20-23 and 25-26, day of year
    30-33, 35-38 and 40-41, DUT1 sign 50 (1 is positive), year tens 51-54, DUT1 in tenths of a second 56-58;
    DST bits 2 and 55 (both 0 standard time, both 1 daylight time; on the day DST begins bit 55 is set at 0000 UTC
    and bit 2 a day later, and on the day it ends bit 55 is cleared first); leap second warning bit 3; every unused
    bit 0. All of it is UTC at the start of the frame;
  - the second tick: 5 ms of 1000 Hz (WWV) or 1200 Hz (WWVH) starting on the second, in 10 ms of silence before and
    25 ms after; none at seconds 29 and 59, and second 0 starts the 800 ms minute tone.

A frame is refused, never guessed, when a second's pulse is unreadable, a marker or the hole is out of place, an
unused bit is set, a BCD digit is out of its range, or the date does not exist. When two frames decode they must be
one minute apart per 60 s of audio.

The clock: every tick's arrival is found to a fraction of a sample by a 5 ms matched filter, and a line through them
gives the sample where the decoded minute began and the audio's true sample rate. The first sample was taken between
the clock read before rtl_fm and the clock read after it, less the audio's length (the start-stop bracket, some tenths
of a second wide), and, when the first bytes were stamped, between that stamp less --first-lag-ms and the stamp (the
first-bytes bracket, some tens of ms). The narrower of the two that agrees with the other is used: its midpoint is the
estimate, its half-width the uncertainty, and the result names it. The difference is the station's clock minus WWV as received; WWV
arrives late by the path's propagation delay, so a clock that is exactly right reads that delay (a few to some tens of
ms) ahead.
"""
import argparse
import array
import datetime
import json
import math
import operator
import os
import sys

FORMAT_SOURCE = "NIST SP 250-67, ch. 2 f), Figure 2.7"
MARKERS = (9, 19, 29, 39, 49, 59)
DIGITS = {  # name: the bits of one BCD digit, weights 1, 2, 4, 8
    "year_units": (4, 5, 6, 7), "minute_units": (10, 11, 12, 13), "minute_tens": (15, 16, 17),
    "hour_units": (20, 21, 22, 23), "hour_tens": (25, 26), "day_units": (30, 31, 32, 33),
    "day_tens": (35, 36, 37, 38), "day_hundreds": (40, 41), "year_tens": (51, 52, 53, 54), "dut1": (56, 57, 58)}
FLAGS = {"dst_2": 2, "leap_warning": 3, "dut1_positive": 50, "dst_55": 55}
UNUSED = tuple(s for s in range(1, 59) if s not in MARKERS and s not in FLAGS.values()
               and not any(s in bits for bits in DIGITS.values()))
DST = {(0, 0): "standard time", (1, 1): "daylight time", (0, 1): "daylight time begins today",
       (1, 0): "daylight time ends today"}
NO_TICK = (0, 29, 59)            # seconds of the minute whose tick is missing or starts the minute tone
TICK_HZ = (1000.0, 1200.0)       # WWV, WWVH
TICK_S = 0.005
TICK_SEARCH_S = 0.025            # either side of where the code's edges put the second
TICK_MIN_RATIO = 3.0             # a tick's matched-filter peak over the median of its search window
TICK_MIN_COUNT = 20
MIN_CONTRAST_DB = 6.0            # the code's pulse over its gaps, in the 100 Hz bin
MIN_AUDIO_S = 61.0
# result "why" and "check" codes; station_char turns them into its own words
WHY = ("short", "weak", "no-frame", "format", "disagree", "ticks", "clock")
CHECKS = ("pulse", "hole", "marker", "unused", "bcd", "range", "date")
RESULT_KEYS = ("format", "audio_s", "contrast_db", "decoded", "why", "check", "frame", "frames_decoded", "ticks",
               "clock")


class FrameError(Exception):
    pass


def read_audio(path):
    a = array.array("h")
    with open(path, "rb") as f:
        data = f.read()
    a.frombytes(data[:len(data) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def code_amplitude(x, rate):
    """The 100 Hz subcarrier's amplitude in each 10 ms block: one whole cycle, so DC and every multiple of 100 Hz (the
    500 and 600 Hz tones, the 1000 and 1200 Hz ticks) fall out exactly."""
    n = rate // 100
    cos = [math.cos(2 * math.pi * k / n) for k in range(n)]
    sin = [math.sin(2 * math.pi * k / n) for k in range(n)]
    mul = operator.mul
    out = []
    for b in range(len(x) // n):
        seg = x[b * n:(b + 1) * n]
        out.append(math.hypot(sum(map(mul, seg, cos)), sum(map(mul, seg, sin))))
    return out


def mean(v):
    return sum(v) / len(v) if v else 0.0


def median(v):
    s = sorted(v)
    m = len(s) // 2
    return (s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2.0) if s else 0.0


def align(amp):
    """The block (0-99) where the seconds start: every pulse is on from 30 to 200 ms, and nothing is on from 800 ms
    to 30 ms after the next second."""
    fold = [mean(amp[k::100]) for k in range(100)]
    best, at = None, 0
    for o in range(100):
        score = mean([fold[(o + k) % 100] for k in range(4, 17)]) - mean([fold[(o + k) % 100] for k in range(-8, 3)])
        if best is None or score > best:
            best, at = score, o
    return at


def classify(amp, o):
    """(symbols of every whole second from block o, pulse level, gap level): 0, 1, P, - (no pulse) or ? (unreadable)."""
    secs = []
    j = 0
    while o + 100 * (j + 1) <= len(amp):
        b = o + 100 * j
        secs.append(tuple(mean(amp[b + lo:b + hi]) for lo, hi in ((5, 16), (25, 46), (55, 76), (85, 96))))
        j += 1
    if not secs:
        return [], 0.0, 0.0
    on, off = median([s[0] for s in secs]), median([s[3] for s in secs])
    mid = (on + off) / 2.0
    syms = []
    for s1, s2, s3, s4 in secs:
        a, b, c, d = s1 >= mid, s2 >= mid, s3 >= mid, s4 >= mid
        if d:
            syms.append("?")                 # nothing is on 850 to 950 ms into a second
        elif not a:
            syms.append("-" if not b and not c else "?")
        else:
            syms.append("P" if b and c else "1" if b else "?" if c else "0")
    return syms, on, off


def decode_frame(syms):
    """The 60 symbols of one minute, second 0 first, as a frame dict; FrameError(check) when any check fails."""
    if len(syms) != 60 or any(s == "?" for s in syms):
        raise FrameError("pulse")
    if syms[0] != "-":
        raise FrameError("hole")
    for s in range(1, 60):
        if (syms[s] == "P") != (s in MARKERS) or syms[s] == "-":
            raise FrameError("marker" if syms[s] in "P-" or s in MARKERS else "pulse")
    bit = [1 if s == "1" else 0 for s in syms]
    if any(bit[s] for s in UNUSED):
        raise FrameError("unused")
    d = {}
    for name, bits in DIGITS.items():
        d[name] = sum(bit[s] << i for i, s in enumerate(bits))
        if d[name] > 9:
            raise FrameError("bcd")
    if d["minute_tens"] > 5 or d["hour_tens"] > 2 or d["day_hundreds"] > 3:
        raise FrameError("range")
    year = 2000 + 10 * d["year_tens"] + d["year_units"]
    hour = 10 * d["hour_tens"] + d["hour_units"]
    minute = 10 * d["minute_tens"] + d["minute_units"]
    day = 100 * d["day_hundreds"] + 10 * d["day_tens"] + d["day_units"]
    if hour > 23:
        raise FrameError("range")
    days = 366 if year % 4 == 0 and (year % 100 or year % 400 == 0) else 365
    if not 1 <= day <= days:
        raise FrameError("date")
    if d["dut1"] > 7:
        raise FrameError("bcd")
    return {"year": year, "day": day, "hour": hour, "minute": minute,
            "dut1_tenths": d["dut1"] if bit[FLAGS["dut1_positive"]] else -d["dut1"],
            "dst": DST[(bit[FLAGS["dst_2"]], bit[FLAGS["dst_55"]])], "leap_second_warning": bool(bit[FLAGS["leap_warning"]])}


def frame_epoch(fr):
    t = datetime.datetime(fr["year"], 1, 1, fr["hour"], fr["minute"], tzinfo=datetime.timezone.utc)
    return (t + datetime.timedelta(days=fr["day"] - 1)).timestamp()


def find_frames(syms):
    """[(index of second 0, frame or FrameError)] for every whole minute that starts with the reference marker R:
    P0 in the second before it and the hole in second 0."""
    out = []
    for j in range(1, len(syms) - 59):
        if syms[j - 1] == "P" and syms[j] == "-":
            try:
                out.append((j, decode_frame(syms[j:j + 60])))
            except FrameError as e:
                out.append((j, e))
    return out


def tick_at(x, rate, centre, kernels, span):
    """(sample, peak over median) of the strongest tick in [centre - span, centre + span], or None."""
    n = len(kernels[0][0])
    lo, hi = int(centre) - span, int(centre) + span
    if lo < 0 or hi + n > len(x):
        return None
    mul = operator.mul
    mags = []
    for p in range(lo, hi + 1):
        seg = x[p:p + n]
        mags.append(max(math.hypot(sum(map(mul, seg, c)), sum(map(mul, seg, s))) for c, s in kernels))
    k = max(range(len(mags)), key=mags.__getitem__)
    med = median(mags)
    if med <= 0 or mags[k] / med < TICK_MIN_RATIO:
        return None
    frac = 0.0
    if 0 < k < len(mags) - 1:
        a, b, c = mags[k - 1], mags[k], mags[k + 1]
        den = a - 2 * b + c
        frac = 0.5 * (a - c) / den if den else 0.0
    return lo + k + frac, mags[k] / med


def line_fit(pts):
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    b = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx if sxx else 0.0
    return my - b * mx, b


def ticks(x, rate, o, nsec, j0):
    """(intercept, samples per second, ticks used) of the line through the second ticks, by second index from block o's
    second; None when too few are found."""
    n = int(round(TICK_S * rate))
    kernels = [([math.cos(2 * math.pi * f * k / rate) for k in range(n)],
                [math.sin(2 * math.pi * f * k / rate) for k in range(n)]) for f in TICK_HZ]
    span = int(round(TICK_SEARCH_S * rate))
    start = o * (rate // 100)
    pts = []
    for j in range(nsec):
        if (j - j0) % 60 in NO_TICK:
            continue
        got = tick_at(x, rate, start + j * rate, kernels, span)
        if got:
            pts.append((j, got[0]))
    for tol_s in (0.010, 0.002):
        if len(pts) < TICK_MIN_COUNT:
            return None
        if tol_s == 0.010:
            a = median([p - j * rate for j, p in pts])
            b = float(rate)
        else:
            a, b = line_fit(pts)
        pts = [(j, p) for j, p in pts if abs(p - (a + b * j)) <= tol_s * rate]
    if len(pts) < TICK_MIN_COUNT:
        return None
    a, b = line_fit(pts)
    return a, b, len(pts)


def first_sample_bracket(t_before, t_after, duration, t_first=None, first_lag_s=None):
    """(earliest, latest, which) the first sample can have been taken at by the station's clock: the start-stop
    bracket, or the first-bytes one inside it when that was stamped and lies within it."""
    lo, hi = t_before, max(t_before, t_after - duration)
    if t_first is not None and first_lag_s is not None and first_lag_s >= 0:
        flo, fhi = max(lo, t_first - first_lag_s), min(hi, t_first)
        if flo <= fhi:
            return flo, fhi, "first-bytes"
    return lo, hi, "start-stop"


def decode(x, rate, t_before=None, t_after=None, t_first=None, first_lag_s=None):
    """The result dict (RESULT_KEYS) for audio x at rate, with the station's clock bracket when given."""
    res = {"format": 1, "audio_s": round(len(x) / rate, 3), "contrast_db": None, "decoded": False, "why": None,
           "check": None, "frame": None, "frames_decoded": 0, "ticks": 0, "clock": None}
    if len(x) < MIN_AUDIO_S * rate:
        res["why"] = "short"
        return res
    amp = code_amplitude(x, rate)
    o = align(amp)
    syms, on, off = classify(amp, o)
    contrast = 20 * math.log10(on / off) if on > 0 and off > 0 else (99.0 if on > 0 else 0.0)
    res["contrast_db"] = round(min(contrast, 99.0), 2)
    if contrast < MIN_CONTRAST_DB:
        res["why"] = "weak"
        return res
    found = find_frames(syms)
    good = [(j, f) for j, f in found if not isinstance(f, FrameError)]
    if not good:
        bad = [f for _, f in found]
        res["why"], res["check"] = ("format", str(bad[0])) if bad else ("no-frame", None)
        return res
    j0, fr = good[0]
    for j, f in good[1:]:
        if frame_epoch(f) - frame_epoch(fr) != j - j0:
            res["why"] = "disagree"
            return res
    res.update(decoded=True, frame=fr, frames_decoded=len(good))
    t = ticks(x, rate, o, len(syms), j0)
    if t is None:
        res["why"] = "ticks"
        return res
    a, b, used = t
    res["ticks"] = used
    if t_before is None or t_after is None or not t_after >= t_before:
        res["why"] = "clock"
        return res
    lo, hi, which = first_sample_bracket(t_before, t_after, len(x) / b, t_first, first_lag_s)
    first = (lo + hi) / 2.0
    station = first + (a + b * j0) / b
    res["clock"] = {"station_minus_wwv_ms": round(1000.0 * (station - frame_epoch(fr)), 2),
                    "uncertainty_ms": round(1000.0 * (hi - lo) / 2.0, 2),
                    "rate_ppm": round(1e6 * (b / rate - 1.0), 2), "bracket": which}
    return res


def read_when(path):
    """(clock before, rtl_fm exit, clock after, clock at the first bytes) from the capture command's line; None for a
    field that is not there or not a number (all four when the first three are not)."""
    with open(path) as f:
        parts = f.read().split()
    if len(parts) not in (3, 4):
        return None, None, None, None
    try:
        got = float(parts[0]), int(parts[1]), float(parts[2])
    except ValueError:
        return None, None, None, None
    try:
        first = float(parts[3]) if len(parts) == 4 else None
    except ValueError:
        first = None
    return (*got, first)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Decode WWV's 100 Hz time code from rtl_fm AM audio (s16le mono).")
    ap.add_argument("--audio", required=True)
    ap.add_argument("--rate", type=int, required=True)
    ap.add_argument("--when", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--first-lag-ms", type=float, default=None)
    a = ap.parse_args(argv)
    if a.rate <= 0 or a.rate % 100:
        print("--rate must be a positive multiple of 100", file=sys.stderr)
        return 2
    try:
        x = read_audio(a.audio)
        before, _rc, after, first = read_when(a.when)
    except OSError as e:
        print(f"cannot read the input: {e.strerror}", file=sys.stderr)
        return 2
    lag = a.first_lag_ms / 1000.0 if a.first_lag_ms is not None and a.first_lag_ms >= 0 else None
    res = decode(x, a.rate, before, after, first, lag)
    tmp = a.out + ".part"
    with open(tmp, "w") as f:
        json.dump(res, f, sort_keys=True)
    os.replace(tmp, a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
