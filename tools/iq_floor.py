#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Noise floor of one quiet channel, from raw CS16 I/Q taken before any AGC.

  iq_floor.py floor  FILE.cs16 --dial-hz HZ [--rate HZ] [--center-hz HZ] [options]
  iq_floor.py compare OFF.cs16 ON.cs16 --dial-hz HZ [--rate HZ] [--center-hz HZ] [options]

The I/Q is raw interleaved int16 (CS16), as an RSP2 stream recorder writes it. The rate and the
tuner frequency come from PREFIX.json beside PREFIX.cs16 when it is there (the keys
`rate_readback` and `tuner_hz_readback`, which phoenix-wwv's rsp2_stream.py --record writes and
the modem repo's m110a_rx reads), else from --rate and --center-hz. The quiet channel is given by
its dial (--dial-hz): the band measured is dial + --lo-hz .. dial + --hi-hz (USB audio, default
300..3000 Hz), the same channel and width for both captures.

Method: Hann-windowed FFT frames of about --bin-hz resolution. Each bin's power is averaged over
the frames of a segment, and the segment's floor is the median of the bins inside the channel,
so a carrier or a burst in a few bins does not move it; the median is scaled to the mean for
white noise (a Gamma(K) median correction, K frames per segment). The capture is cut into --segments
segments (default 8). Reported per capture: the mean of the segment floors and their standard
deviation, as dBFS/Hz (0 dBFS is a full-scale complex tone, |I + jQ| = 32768) and as dBFS in the
channel's width.

compare: rise = ON - OFF, in dB. The verdict is PASS when the rise is no more than --max-rise-db,
or, with no --max-rise-db, no more than twice the standard error of the difference of the two
means (the captures' own segment-to-segment spread). That second rule is this tool's reading of
"no worse than" in docs/terminal-plan.md section 7 (M4): a rise the captures cannot tell from
their own spread is no rise.

No frequency is ever printed or written: the output names the channel as "<masked>" and carries
offsets and widths only. Exit 0 on PASS (or after floor), 1 on FAIL, 2 on bad input.
"""
import argparse
import json
import math
import os
import statistics
import sys

try:
    import numpy as np
except ImportError:  # the floor needs numpy; parse_sidecar and verdict do not
    np = None

MASK = "<masked>"


def parse_sidecar(path):
    """(rate, tuner_hz) from PREFIX.json beside PREFIX.cs16; None for each key missing."""
    base = path[:-5] if path.endswith(".cs16") else path
    side = base + ".json"
    if not os.path.exists(side):
        return None, None
    with open(side) as f:
        d = json.load(f)
    rate = d.get("rate_readback", d.get("rate"))
    tuner = d.get("tuner_hz_readback", d.get("center_hz"))
    return (float(rate) if rate is not None else None, float(tuner) if tuner is not None else None)


def channel_bins(nfft, rate, center_hz, dial_hz, lo_hz, hi_hz):
    """FFT bin indices (np.fft order) covering dial+lo .. dial+hi, relative to the tuner."""
    f_lo = dial_hz + lo_hz - center_hz
    f_hi = dial_hz + hi_hz - center_hz
    if f_lo <= -rate / 2 or f_hi >= rate / 2:
        raise ValueError("the channel is outside the capture's span")
    bin_hz = rate / nfft
    k0 = math.ceil(f_lo / bin_hz)
    k1 = math.floor(f_hi / bin_hz)
    if k1 < k0:
        raise ValueError("the channel is narrower than one bin: lower --bin-hz")
    return [k % nfft for k in range(k0, k1 + 1)]


def median_to_mean(k):
    """The median of a mean of K noise periodograms over its mean. That mean is Gamma(K)-distributed,
    whose median lies below its mean by (K - 1/3 + 8/(405 K)) / K; divide by this so a floor taken
    as a median reads the mean."""
    return (k - 1 / 3 + 8 / (405 * k)) / k


def segment_floors(path, rate, center_hz, dial_hz, lo_hz=300.0, hi_hz=3000.0, bin_hz=10.0,
                   segments=8, max_secs=None):
    """Per-segment floors, dBFS/Hz. Reads the file in frames; never holds it whole."""
    if np is None:
        raise RuntimeError("numpy is needed to compute a floor")
    nfft = 1 << max(8, math.ceil(math.log2(rate / bin_hz)))
    bins = np.array(channel_bins(nfft, rate, center_hz, dial_hz, lo_hz, hi_hz))
    total = os.path.getsize(path) // 4
    if max_secs:
        total = min(total, int(max_secs * rate))
    frames = total // nfft
    if frames < segments:
        raise ValueError(f"capture too short: {frames} frames of {nfft} for {segments} segments")
    win = np.hanning(nfft).astype(np.float32)
    # Power of one complex sample at full scale is 1; the Hann window's noise bandwidth in bins.
    enbw_bins = float(nfft * np.sum(win ** 2) / np.sum(win) ** 2)
    scale = 1.0 / float(np.sum(win)) ** 2   # a full-scale tone in one bin reads 1.0 (0 dBFS)
    per_seg = frames // segments
    out = []
    with open(path, "rb") as f:
        for s in range(segments):
            acc = np.zeros(len(bins))
            for _ in range(per_seg):
                raw = np.fromfile(f, dtype=np.int16, count=2 * nfft)
                x = (raw[0::2].astype(np.float32) + 1j * raw[1::2].astype(np.float32)) / 32768.0
                p = np.abs(np.fft.fft(x * win)) ** 2 * scale
                acc += p[bins]
            k = per_seg
            med = float(np.median(acc / k)) / median_to_mean(k)
            # per bin -> per Hz: divide by the window's noise bandwidth in Hz.
            out.append(10 * math.log10(max(med, 1e-30) / (enbw_bins * rate / nfft)))
    return out, {"nfft": nfft, "bin_hz": rate / nfft, "bins": int(len(bins)), "frames": frames}


def summarise(floors, width_hz):
    mean = statistics.fmean(floors)
    sd = statistics.stdev(floors) if len(floors) > 1 else 0.0
    return {"dbfs_per_hz": round(mean, 2), "sd_db": round(sd, 3), "segments": len(floors),
            "dbfs_in_channel": round(mean + 10 * math.log10(width_hz), 2)}


def verdict(off, on, max_rise_db=None):
    """off, on: summarise() dicts. Returns (PASS|FAIL, rise_db, limit_db, rule)."""
    rise = on["dbfs_per_hz"] - off["dbfs_per_hz"]
    if max_rise_db is not None:
        limit, rule = float(max_rise_db), "--max-rise-db"
    else:
        se = math.sqrt(off["sd_db"] ** 2 / max(off["segments"], 1) + on["sd_db"] ** 2 / max(on["segments"], 1))
        limit, rule = 2 * se, "2 x standard error of the difference"
    return ("PASS" if rise <= limit else "FAIL"), round(rise, 2), round(limit, 3), rule


def measure(path, a):
    rate, tuner = parse_sidecar(path)
    rate = a.rate or rate
    tuner = a.center_hz if a.center_hz is not None else tuner
    if not rate or tuner is None:
        raise ValueError(f"{os.path.basename(path)}: no rate or tuner frequency "
                         "(give --rate and --center-hz, or keep PREFIX.json beside it)")
    floors, info = segment_floors(path, rate, tuner, a.dial_hz, a.lo_hz, a.hi_hz, a.bin_hz,
                                  a.segments, a.max_secs)
    s = summarise(floors, a.hi_hz - a.lo_hz)
    s.update(info, file=os.path.basename(path), rate=rate, channel=MASK,
             band_hz=[a.lo_hz, a.hi_hz], segment_floors=[round(x, 2) for x in floors])
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["floor", "compare"])
    ap.add_argument("files", nargs="+")
    ap.add_argument("--dial-hz", type=float, required=True, help="the quiet channel's dial (never printed)")
    ap.add_argument("--rate", type=float, help="I/Q rate, S/s (default: PREFIX.json)")
    ap.add_argument("--center-hz", type=float, help="tuner frequency (default: PREFIX.json; never printed)")
    ap.add_argument("--lo-hz", type=float, default=300.0)
    ap.add_argument("--hi-hz", type=float, default=3000.0)
    ap.add_argument("--bin-hz", type=float, default=10.0)
    ap.add_argument("--segments", type=int, default=8)
    ap.add_argument("--max-secs", type=float)
    ap.add_argument("--max-rise-db", type=float)
    ap.add_argument("--json", help="write the result here as JSON")
    a = ap.parse_args(argv)
    want = 1 if a.cmd == "floor" else 2
    if len(a.files) != want:
        ap.error(f"{a.cmd} takes {want} file(s)")
    try:
        res = [measure(p, a) for p in a.files]
    except (OSError, ValueError, RuntimeError) as e:
        print(f"iq_floor: {e}", file=sys.stderr)
        return 2
    if a.cmd == "floor":
        out = {"floor": res[0]}
        print(f"floor  {res[0]['dbfs_per_hz']:.2f} dBFS/Hz  sd {res[0]['sd_db']:.2f} dB  "
              f"({res[0]['dbfs_in_channel']:.2f} dBFS in {a.hi_hz - a.lo_hz:.0f} Hz), channel {MASK}")
        rc = 0
    else:
        v, rise, limit, rule = verdict(res[0], res[1], a.max_rise_db)
        out = {"off": res[0], "on": res[1], "rise_db": rise, "limit_db": limit, "rule": rule, "verdict": v}
        print(f"off {res[0]['dbfs_per_hz']:.2f}  on {res[1]['dbfs_per_hz']:.2f} dBFS/Hz  rise {rise:+.2f} dB  "
              f"limit {limit:.2f} dB ({rule})  {v}, channel {MASK}")
        rc = 0 if v == "PASS" else 1
    if a.json:
        with open(a.json, "w") as f:
            json.dump(out, f, indent=1)
    return rc


if __name__ == "__main__":
    sys.exit(main())
