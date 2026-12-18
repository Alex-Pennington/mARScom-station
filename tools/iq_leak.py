#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Carrier and opposite-sideband leakage of an SSB transmitter, from a raw CS16 I/Q capture of an
exponential audio sweep (issues #132 and #133). Report only: no pass limits yet.

  iq_leak.py CAPTURE.cs16 --f0 300 --f1 3000 --seconds 20 [--window START END] [options]

The capture is raw interleaved int16 (CS16), as src/rsp2_record.cpp writes it, with PREFIX.json
beside it: `rate` (read by tools/iq_floor.py's parse_sidecar) and `centre_offset_hz`, the tuner
relative to the radio's dial. --rate and --centre-offset-hz override them. No absolute frequency
is read, printed or written: every frequency here is an offset from the dial.

The sweep is gale_key.make_sweep's law: f(t) = f0*e^(kt), k = ln(f1/f0)/seconds, sent on the upper
sideband. It is found by search, never from clocks: an FFT frame every --frame-s (iq_floor's frames
and scaling, 0 dBFS a full-scale complex tone, with a 4-term Blackman-Harris window in place of
iq_floor's Hann: the leakage sits 40-60 dB under a tone a few hundred Hz away, where Hann's sidelobes
still stand over the noise), each bin whitened by its median over the capture, and the track dial + shift + f(t - start) scored for every start (inside --window
START END, seconds into the capture, when given) and every shift within --shift-search-hz (DIG SHIFT
moves the carrier and the sideband with it). The start and the shift are then refined by a straight
line fitted to the wanted tone's measured centre less f(t), against f(t): its intercept is the
shift and its slope the start's error.

Per frame wholly inside the sweep, the power is taken in three windows: the wanted sideband at
dial + shift + f(t), the opposite sideband at dial + shift - f(t), each as wide as the tone moves in
the frame plus the window's main lobe, and the carrier, the strongest stationary peak within
--carrier-search-hz of dial + shift, found in the sweep's mean spectrum less the noise, never within
--dc-guard-hz of the capture's centre (the RSP2's DC spur). The noise reference is the unkeyed lead:
the frames that end --lead-guard-s before the sweep starts (or --noise START END), as each bin's
median over them. Every window's power has the reference's power in the same bins taken off. A
window whose net power is under half its reference's, or under three standard deviations of the
noise as averaged over the band's frames and the lead, is reported as a bound ("<=").

Reported per --band-hz band of audio frequency across --lo-hz..--hi-hz (default 300..3000 Hz):
the passband (the wanted sideband in dB re its 500-1500 Hz median), the opposite sideband and the
carrier in dBc (re the wanted sideband in that band; suppression is the negative), and the frames
measured; then the passband's -3 and -6 dB edges, the median carrier dBc, the worst opposite dBc,
the shift and the carrier's offset from the dial. Frames holding the recorder's zero fill, and
windows that touch the DC guard, are left out and counted; a carrier window that overlaps a
sideband's window in a frame is not measured in that frame.

Exit 0 with the report (report only, no verdict). Exit 2 when it cannot measure: a missing rate or
offset, a capture too short, no unkeyed lead of --min-lead-s, or no sweep found (the wanted sideband
not --min-snr-db over the noise in half the sweep's frames).
"""
import argparse
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import iq_floor  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None


class CannotMeasure(Exception):
    pass


# ---- reading: iq_floor's frames, window and scale ---------------------------------------------

def read_sidecar(path):
    """(rate, centre_offset_hz) from PREFIX.json beside PREFIX.cs16 (None for each missing)."""
    rate, _ = iq_floor.parse_sidecar(path)
    base = path[:-5] if path.endswith(".cs16") else path
    off = None
    if os.path.exists(base + ".json"):
        with open(base + ".json") as f:
            d = json.load(f)
        if d.get("centre_offset_hz") is not None:
            off = float(d["centre_offset_hz"])
    return rate, off


def blackman_harris(n):
    """The 4-term Blackman-Harris window (sidelobes -92 dB, main lobe +-4 bins)."""
    x = 2 * np.pi * np.arange(n) / n
    return (0.35875 - 0.48829 * np.cos(x) + 0.14128 * np.cos(2 * x) - 0.01168 * np.cos(3 * x)).astype(np.float32)


MAIN_LOBE_BINS = 4.5  # half width of a tone's window, bins: the main lobe and a half-bin slack


def spectrogram(path, rate, nfft, keep_bins, fill_frac=0.01):
    """Power in keep_bins (np.fft order indices) of every whole nfft frame, as iq_floor scales it
    (a full-scale complex tone in one bin reads 1.0). Returns (P [frames, bins], fill mask, enbw)."""
    total = os.path.getsize(path) // 4
    frames = total // nfft
    win = blackman_harris(nfft)
    enbw_bins = float(nfft * np.sum(win ** 2) / np.sum(win) ** 2)
    scale = 1.0 / float(np.sum(win)) ** 2
    P = np.empty((frames, len(keep_bins)))
    fill = np.zeros(frames, dtype=bool)
    with open(path, "rb") as f:
        for i in range(frames):
            raw = np.fromfile(f, dtype=np.int16, count=2 * nfft)
            # The recorder zero fills lost samples: a frame holding fill is not data.
            zero = (raw[0::2] == 0) & (raw[1::2] == 0)
            fill[i] = zero.mean() > fill_frac
            x = (raw[0::2].astype(np.float32) + 1j * raw[1::2].astype(np.float32)) / 32768.0
            P[i] = (np.abs(np.fft.fft(x * win)) ** 2 * scale)[keep_bins]
    return P, fill, enbw_bins


# ---- the sweep's law -------------------------------------------------------------------------

def sweep_freq(t, f0, f1, seconds):
    """f(t) of gale_key.make_sweep: f0*e^(kt), k = ln(f1/f0)/seconds."""
    return f0 * np.exp(np.log(f1 / f0) / seconds * np.asarray(t, dtype=float))


def parabolic(ym, y0, yp):
    """Vertex offset (-0.5..0.5) of the parabola through three equally spaced points."""
    d = ym - 2 * y0 + yp
    return 0.0 if d >= 0 else float(np.clip(0.5 * (ym - yp) / d, -0.5, 0.5))


def find_sweep(W, rel, frame_s, f0, f1, seconds, shift_hz, start_range):
    """Best (start_s, shift_hz, score) of the track rel = shift + f(t - start) over whitened power
    W [frames, bins] at bin offsets rel (Hz from the dial, ascending, evenly spaced).
    start_range: (first, last) start frame searched."""
    bin_hz = rel[1] - rel[0]
    J = int(math.floor(seconds / frame_s))
    if J < 4:
        raise CannotMeasure("the sweep is shorter than four frames: lower --frame-s")
    tj = (np.arange(J) + 0.5) * frame_s
    bj = np.rint((sweep_freq(tj, f0, f1, seconds) - rel[0]) / bin_hz).astype(int)  # bin of f at shift 0
    D = int(math.ceil(shift_hz / bin_hz))
    frames, nb = W.shape
    s0, s1 = start_range
    n_tau = s1 - s0 + 1
    if n_tau < 1:
        raise CannotMeasure("no start frame to search")
    # Pad so a sweep that runs past the end (a cut-short capture) still scores what is there,
    # and so every shift indexes inside the array.
    Wp = np.zeros((max(frames, s1 + J + 1), nb + 2 * D + 2))
    Wp[:frames, D + 1:D + 1 + nb] = W
    score = np.zeros((n_tau, 2 * D + 1))
    for j in range(J):
        b = bj[j] + D + 1 - D  # first shift column for this j
        if b + 2 * D + 1 <= 0 or b >= Wp.shape[1]:
            continue
        score += Wp[s0 + j:s0 + j + n_tau, b:b + 2 * D + 1]
    it, idx = np.unravel_index(int(np.argmax(score)), score.shape)
    dt = parabolic(score[it - 1, idx], score[it, idx], score[it + 1, idx]) if 0 < it < n_tau - 1 else 0.0
    dd = parabolic(score[it, idx - 1], score[it, idx], score[it, idx + 1]) if 0 < idx < 2 * D else 0.0
    start_s = (s0 + it + dt) * frame_s
    shift = (idx - D + dd) * bin_hz
    return start_s, shift, float(score[it, idx])


def find_carrier(net_mean, noise, rel, shift, search_hz, dc_mask):
    """The carrier: the strongest bin of the sweep's mean spectrum less the noise (net_mean) within
    search_hz of the shift, outside the DC guard (dc_mask True). Returns (offset_hz, found): the
    offset is refined between bins; found is False when no bin there stands over half its noise,
    and the offset is then the shift."""
    sel = (np.abs(rel - shift) <= search_hz) & ~dc_mask
    if not sel.any():
        return shift, False
    idx = np.flatnonzero(sel)
    k = idx[int(np.argmax(net_mean[idx]))]
    if net_mean[k] < 0.5 * noise[k]:
        return shift, False
    bin_hz = rel[1] - rel[0]
    d = 0.0
    if 0 < k < len(rel) - 1:
        a, b, c = (math.log(max(v, 1e-30)) for v in net_mean[k - 1:k + 2])
        d = parabolic(a, b, c)
    return float(rel[k] + d * bin_hz), True


def refine(P, noise, rel, t_mid, frame_s, start_s, shift, f0, f1, seconds, good, rounds=3):
    """(start_s, shift) refined from the wanted tone's centre in each frame 10 dB over the noise: a
    line fitted to centre - f(t) against f(t). Intercept: the shift. Slope: -k times the start's
    error (f(t - e) ~ f(t)(1 - k e)). Unchanged when fewer than ten frames qualify."""
    bin_hz = rel[1] - rel[0]
    k = math.log(f1 / f0) / seconds
    for _ in range(rounds):
        ts = t_mid - start_s
        inside = good & (ts - frame_s / 2 >= 0) & (ts + frame_s / 2 <= seconds)
        fs, ys = [], []
        for i in np.flatnonzero(inside):
            f = float(sweep_freq(ts[i], f0, f1, seconds))
            travel = float(sweep_freq(ts[i] + frame_s / 2, f0, f1, seconds) - sweep_freq(ts[i] - frame_s / 2, f0, f1, seconds))
            sel = np.abs(rel - (shift + f)) <= travel / 2 + MAIN_LOBE_BINS * bin_hz
            w = np.maximum(P[i, sel] - noise[sel], 0.0)
            if w.sum() < 10 * noise[sel].sum():
                continue
            fs.append(f)
            ys.append(float(np.sum(w * rel[sel]) / w.sum()) - f)
        if len(fs) < 10:
            break
        fs, ys = np.array(fs), np.array(ys)
        keep = np.ones(len(fs), dtype=bool)
        for _ in range(3):
            slope, icpt = np.polyfit(fs[keep], ys[keep], 1)
            r = ys - (icpt + slope * fs)
            mad = float(np.median(np.abs(r[keep]))) or bin_hz / 10
            keep = np.abs(r) <= 4 * mad
            if keep.sum() < 10:
                break
        shift = float(icpt)
        start_s = start_s - float(slope) / k
    return start_s, shift


def track_snr_fraction(P, noise, rel, t_mid, frame_s, start_s, shift, a, good):
    """The share of the sweep's whole frames inside --lo-hz..--hi-hz whose wanted window stands
    --min-snr-db over the noise in the same bins."""
    bin_hz = rel[1] - rel[0]
    ts = t_mid - start_s
    inside = good & (ts - frame_s / 2 >= 0) & (ts + frame_s / 2 <= a.seconds)
    hits = total = 0
    for i in np.flatnonzero(inside):
        f = float(sweep_freq(ts[i], a.f0, a.f1, a.seconds))
        if f < a.lo_hz or f > a.hi_hz:
            continue
        sel = np.abs(rel - (shift + f)) <= MAIN_LOBE_BINS * bin_hz + 0.5 * f * math.log(a.f1 / a.f0) / a.seconds * frame_s
        total += 1
        hits += P[i, sel].sum() >= 10 ** (a.min_snr_db / 10) * noise[sel].sum()
    return hits / total if total else 0.0


def detect_threshold(enbw, frames, bins, lead_frames):
    """The least net power, as a share of the noise in a window, read as measured rather than a
    bound: half the noise, or three standard deviations of the noise's mean over the frames and
    of the reference's median over the lead (a median's variance ~ 1.6 x a mean's), bins counted
    as independent per window noise bandwidth."""
    m = max(bins / enbw, 1.0)
    sd = math.sqrt(1.0 / (max(frames, 1) * m) + 1.6 / (max(lead_frames, 1) * m))
    return max(0.5, 3.0 * sd)


def db(x):
    return 10 * math.log10(max(float(x), 1e-30))


def edges(centres, passband, level):
    """Lowest and highest band centre of the run around 500-1500 Hz still above level dB."""
    ok = [p is not None and p >= level for p in passband]
    ref = [i for i, c in enumerate(centres) if 500 <= c <= 1500 and ok[i]]
    if not ref:
        return None, None
    lo = hi = ref[0]
    while lo > 0 and ok[lo - 1]:
        lo -= 1
    hi = ref[-1]
    while hi < len(ok) - 1 and ok[hi + 1]:
        hi += 1
    return centres[lo], centres[hi]


def measure(path, a):
    if np is None:
        raise CannotMeasure("numpy is needed")
    if not os.path.exists(path):
        raise CannotMeasure(f"{os.path.basename(path)}: no such file")
    rate, off = read_sidecar(path)
    rate = a.rate or rate
    off = a.centre_offset_hz if a.centre_offset_hz is not None else off
    if not rate or off is None:
        raise CannotMeasure(f"{os.path.basename(path)}: no rate or centre offset "
                            "(give --rate and --centre-offset-hz, or keep PREFIX.json beside it)")
    if not (0 < a.f0 < a.f1) or a.seconds <= 0:
        raise CannotMeasure("the sweep law needs 0 < f0 < f1 and seconds > 0")
    if a.carrier_search_hz > a.lo_hz - 2 * MAIN_LOBE_BINS / a.frame_s:
        raise CannotMeasure("--carrier-search-hz must stay two main lobes inside --lo-hz, clear of the sweep's track")
    nfft = int(round(rate * a.frame_s))
    frame_s = nfft / rate
    bin_hz = rate / nfft
    # The bins kept: dial +- (top of the sweep + the shift searched + a margin).
    span = max(a.f1, a.hi_hz) + a.shift_search_hz + 10 * bin_hz
    dial_bb = -off  # the dial in the capture's baseband
    k0 = math.ceil((dial_bb - span) / bin_hz)
    k1 = math.floor((dial_bb + span) / bin_hz)
    if k0 * bin_hz <= -rate / 2 or k1 * bin_hz >= rate / 2:
        raise CannotMeasure("dial +- the sweep and shift lie outside the capture's span")
    ks = np.arange(k0, k1 + 1)
    bb = ks * bin_hz                 # baseband, Hz from the capture's centre
    rel = bb - dial_bb               # Hz from the dial
    dc_mask = np.abs(bb) <= a.dc_guard_hz
    P, fill, enbw = spectrogram(path, rate, nfft, ks % nfft)
    frames = P.shape[0]
    if frames < 8:
        raise CannotMeasure(f"capture too short: {frames} frames of {frame_s * 1e3:.0f} ms")

    # Search: each bin whitened by its median over the capture, in dB and floored at 0. In dB, a
    # burst in a few frames cannot outvote the track's many; no cap, so the track's own main lobe
    # peaks where it is centred (a cap the tone clears flattens the score into a tie).
    good = ~fill
    med = np.median(P[good], axis=0) if good.any() else np.median(P, axis=0)
    W = np.maximum(10 * np.log10(np.maximum(P, 1e-30) / np.maximum(med, 1e-30)), 0.0)
    W[fill] = 0.0
    W[:, dc_mask] = 0.0
    if a.window:
        s_lo = max(0, int(math.floor(a.window[0] / frame_s)))
        s_hi = min(frames - 1, int(math.ceil(a.window[1] / frame_s)))
    else:
        s_lo, s_hi = 0, frames - 1
    if s_hi < s_lo:
        raise CannotMeasure("--window lies outside the capture")
    start_s, shift, _ = find_sweep(W, rel, frame_s, a.f0, a.f1, a.seconds, a.shift_search_hz, (s_lo, s_hi))

    # Noise reference: the unkeyed lead, each bin's median (iq_floor's median-to-mean, K = 1).
    t_mid = (np.arange(frames) + 0.5) * frame_s
    if a.noise:
        lead = (t_mid - frame_s / 2 >= a.noise[0]) & (t_mid + frame_s / 2 <= a.noise[1])
    else:
        lead = t_mid + frame_s / 2 <= start_s - a.lead_guard_s
    lead &= good
    # Is there a sweep at all? Against each bin's median over the whole capture (the sweep holds
    # any one bin only briefly), before asking for a lead.
    rough = np.median(P[good], axis=0) / iq_floor.median_to_mean(1)
    if track_snr_fraction(P, rough, rel, t_mid, frame_s, start_s, shift, a, good) < 0.5:
        raise CannotMeasure(f"no sweep found: the wanted sideband is not {a.min_snr_db:g} dB over the noise "
                            f"in half the sweep's frames (best start {start_s:.2f} s, shift {shift:+.1f} Hz)")
    if lead.sum() * frame_s < a.min_lead_s:
        raise CannotMeasure(f"no unkeyed lead of {a.min_lead_s:g} s before the sweep "
                            f"(found {lead.sum() * frame_s:.2f} s; the sweep starts {start_s:.2f} s in)")
    noise = np.median(P[lead], axis=0) / iq_floor.median_to_mean(1)
    start_s, shift = refine(P, noise, rel, t_mid, frame_s, start_s, shift, a.f0, a.f1, a.seconds, good)

    # Frames wholly inside the sweep.
    ts = t_mid - start_s
    inside = (ts - frame_s / 2 >= 0) & (ts + frame_s / 2 <= a.seconds)
    use = inside & good
    if not use.any():
        raise CannotMeasure("no whole frame of the sweep in the capture")
    fc = sweep_freq(np.where(inside, ts, 0.0), a.f0, a.f1, a.seconds)
    f_a = sweep_freq(np.clip(ts - frame_s / 2, 0, a.seconds), a.f0, a.f1, a.seconds)
    f_b = sweep_freq(np.clip(ts + frame_s / 2, 0, a.seconds), a.f0, a.f1, a.seconds)
    half = (f_b - f_a) / 2 + MAIN_LOBE_BINS * bin_hz  # the tone's travel in the frame + the main lobe

    net_mean = P[use].mean(axis=0) - noise
    carrier_hz, carrier_found = find_carrier(net_mean, noise, rel, shift, a.carrier_search_hz, dc_mask)
    c_sel = np.abs(rel - carrier_hz) <= MAIN_LOBE_BINS * bin_hz

    # Per frame: (f, wanted, its noise, opposite, its noise, carrier, its noise, and the three
    # windows' bin counts). A window that
    # touches the DC guard, or a carrier window that touches a sideband's, is NaN: not measured.
    rows = []
    dc_skips = 0
    nan = float("nan")
    c_dc = bool((c_sel & dc_mask).any())
    for i in np.flatnonzero(use):
        f = fc[i]
        if f < a.lo_hz or f > a.hi_hz:
            continue
        w_sel = np.abs(rel - (shift + f)) <= half[i]
        o_sel = np.abs(rel - (shift - f)) <= half[i]
        if (w_sel & dc_mask).any():
            dc_skips += 1
            continue
        row = [f, P[i, w_sel].sum(), noise[w_sel].sum(), nan, nan, nan, nan,
               int(w_sel.sum()), int(o_sel.sum()), int(c_sel.sum())]
        if (o_sel & dc_mask).any():
            dc_skips += 1
        else:
            row[3:5] = P[i, o_sel].sum(), noise[o_sel].sum()
        if not c_dc and not (c_sel & (w_sel | o_sel)).any():
            row[5:7] = P[i, c_sel].sum(), noise[c_sel].sum()
        rows.append(row)
    if not rows:
        raise CannotMeasure("no frame of the sweep inside --lo-hz..--hi-hz could be measured")
    R = np.array(rows)
    snr = R[:, 1] / np.maximum(R[:, 2], 1e-30)
    if np.mean(snr >= 10 ** (a.min_snr_db / 10)) < 0.5:
        raise CannotMeasure(f"no sweep found: the wanted sideband is not {a.min_snr_db:g} dB over the noise "
                            f"in half the sweep's frames (best start {start_s:.2f} s, shift {shift:+.1f} Hz)")

    # Per band. Powers are means over the band's frames, less the reference; dBc re the wanted.
    nb = int(math.ceil((a.hi_hz - a.lo_hz) / a.band_hz - 1e-9))
    bands = []
    for b in range(nb):
        lo = a.lo_hz + b * a.band_hz
        hi = min(a.hi_hz, lo + a.band_hz)
        m = (R[:, 0] >= lo) & ((R[:, 0] < hi) if b < nb - 1 else (R[:, 0] <= hi))
        row = {"from_hz": round(lo, 1), "to_hz": round(hi, 1), "frames": int(m.sum()),
               "wanted_dbfs": None, "passband_db": None, "opposite_dbc": None, "opposite_bound": False,
               "carrier_dbc": None, "carrier_bound": False}
        if m.any():
            pw = R[m, 1].mean() - R[m, 2].mean()
            lead_n = int(lead.sum())
            if pw > detect_threshold(enbw, int(m.sum()), R[m, 7].mean(), lead_n) * R[m, 2].mean():
                row["wanted_dbfs"] = round(db(pw / enbw), 2)
                for key, pi, ni, ci in (("opposite", 3, 4, 8), ("carrier", 5, 6, 9)):
                    mk = m & ~np.isnan(R[:, pi])
                    if not mk.any():
                        continue
                    pwk = R[mk, 1].mean() - R[mk, 2].mean()  # the wanted over the same frames
                    n_ = R[mk, ni].mean()
                    net = R[mk, pi].mean() - n_
                    if pwk <= 0:
                        continue
                    thr = detect_threshold(enbw, int(mk.sum()), R[mk, ci].mean(), lead_n)
                    if net >= thr * n_:
                        row[key + "_dbc"] = round(db(net / pwk), 2)
                    else:
                        row[key + "_dbc"] = round(db(thr * n_ / pwk), 2)
                        row[key + "_bound"] = True
        bands.append(row)
    centres = [(r["from_hz"] + r["to_hz"]) / 2 for r in bands]
    ref = [r["wanted_dbfs"] for r, c in zip(bands, centres) if 500 <= c <= 1500 and r["wanted_dbfs"] is not None]
    if not ref:
        raise CannotMeasure("the sweep's 500-1500 Hz could not be measured: no passband reference")
    ref_db = float(np.median(ref))
    for r in bands:
        if r["wanted_dbfs"] is not None:
            r["passband_db"] = round(r["wanted_dbfs"] - ref_db, 2)
    pb = [r["passband_db"] for r in bands]
    e3 = edges(centres, pb, -3.0)
    e6 = edges(centres, pb, -6.0)
    carr = [r["carrier_dbc"] for r in bands if r["carrier_dbc"] is not None]
    carr_measured = [r["carrier_dbc"] for r in bands if r["carrier_dbc"] is not None and not r["carrier_bound"]]
    opp = [r for r in bands if r["opposite_dbc"] is not None]
    worst = max(opp, key=lambda r: r["opposite_dbc"]) if opp else None
    # The RSP2's own I/Q image of the wanted sideband sits at 2*offset - (shift + f) from the dial.
    # Where that runs within a window of the opposite sideband (shift - f), it reads as leakage.
    image_overlap = bool(abs(2 * off - 2 * shift) < 2 * float(half.max()))
    return {
        "report_only": True,
        "file": os.path.basename(path),
        "rate": rate,
        "centre_offset_hz": off,
        "frame_s": round(frame_s, 6), "bin_hz": round(bin_hz, 4),
        "sweep": {"f0_hz": a.f0, "f1_hz": a.f1, "seconds": a.seconds,
                  "start_s": round(start_s, 3), "shift_hz": round(shift, 2),
                  "window_s": list(a.window) if a.window else None},
        "carrier": {"offset_hz": round(carrier_hz, 2), "found": carrier_found,
                    "median_dbc": round(float(np.median(carr)), 2) if carr else None,
                    "bound": not carr_measured},
        "opposite": {"worst_dbc": worst["opposite_dbc"] if worst else None,
                     "worst_band_hz": [worst["from_hz"], worst["to_hz"]] if worst else None,
                     "worst_is_bound": worst["opposite_bound"] if worst else None},
        "passband": {"ref": "500-1500 Hz median", "minus3db_hz": list(e3), "minus6db_hz": list(e6)},
        "noise": {"lead_s": round(float(lead.sum() * frame_s), 2),
                  "dbfs_per_hz": round(db(float(np.median(noise[~dc_mask])) / (enbw * bin_hz)), 2)},
        "frames": {"measured": len(rows), "fill_skipped": int((inside & fill).sum()), "dc_skipped": dc_skips},
        "rsp2_image_overlaps_opposite": image_overlap,
        "bands": bands,
    }


def fmt_dbc(v, bound):
    if v is None:
        return "     -"
    return ("<=" if bound else "  ") + f"{v:6.1f}"


def report(r, out=print):
    s, c = r["sweep"], r["carrier"]
    out("iq_leak: report only (no pass limits). Offsets from the dial; no frequency is shown.")
    out(f"sweep {s['f0_hz']:g}-{s['f1_hz']:g} Hz over {s['seconds']:g} s found {s['start_s']:.3f} s into the "
        f"capture, shift {s['shift_hz']:+.1f} Hz; noise reference {r['noise']['lead_s']:.1f} s at "
        f"{r['noise']['dbfs_per_hz']:.1f} dBFS/Hz")
    out(f"carrier at {c['offset_hz']:+.1f} Hz{'' if c['found'] else ' (not found over the noise: bounds)'}; "
        f"frames measured {r['frames']['measured']}, fill skipped {r['frames']['fill_skipped']}, "
        f"DC skipped {r['frames']['dc_skipped']}")
    if r["rsp2_image_overlaps_opposite"]:
        out("warning: the RSP2's own image of the wanted sideband overlaps the opposite sideband; "
            "record with a larger centre offset")
    out("  band Hz       passband dB   opposite dBc   carrier dBc   frames")
    for b in r["bands"]:
        pb = "     -" if b["passband_db"] is None else f"{b['passband_db']:6.1f}"
        out(f"  {b['from_hz']:5.0f}-{b['to_hz']:<5.0f}     {pb}      {fmt_dbc(b['opposite_dbc'], b['opposite_bound'])}"
            f"       {fmt_dbc(b['carrier_dbc'], b['carrier_bound'])}     {b['frames']:4d}")
    p = r["passband"]
    o = r["opposite"]
    md = c["median_dbc"]
    out(f"passband -3 dB {p['minus3db_hz'][0]}-{p['minus3db_hz'][1]} Hz, -6 dB {p['minus6db_hz'][0]}-"
        f"{p['minus6db_hz'][1]} Hz (band centres, re the 500-1500 Hz median)")
    out(f"carrier median {'-' if md is None else ('<= ' if c['bound'] else '') + f'{md:.1f}'} dBc; opposite sideband "
        f"worst {'-' if o['worst_dbc'] is None else ('<= ' if o['worst_is_bound'] else '') + format(o['worst_dbc'], '.1f')}"
        f" dBc{'' if o['worst_band_hz'] is None else ' at %g-%g Hz' % tuple(o['worst_band_hz'])}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("capture")
    ap.add_argument("--f0", type=float, default=300.0, help="sweep start, Hz (default 300)")
    ap.add_argument("--f1", type=float, default=3000.0, help="sweep end, Hz (default 3000)")
    ap.add_argument("--seconds", type=float, required=True, help="sweep length, s")
    ap.add_argument("--window", type=float, nargs=2, metavar=("START", "END"),
                    help="search for the sweep's start only between these seconds into the capture")
    ap.add_argument("--noise", type=float, nargs=2, metavar=("START", "END"),
                    help="noise reference from these seconds (default: the lead before the sweep)")
    ap.add_argument("--rate", type=float, help="I/Q rate, S/s (default: PREFIX.json)")
    ap.add_argument("--centre-offset-hz", type=float, help="tuner minus dial, Hz (default: PREFIX.json)")
    ap.add_argument("--lo-hz", type=float, default=300.0)
    ap.add_argument("--hi-hz", type=float, default=3000.0)
    ap.add_argument("--band-hz", type=float, default=100.0)
    ap.add_argument("--frame-s", type=float, default=0.05)
    ap.add_argument("--shift-search-hz", type=float, default=3000.0)
    ap.add_argument("--carrier-search-hz", type=float, default=100.0)
    ap.add_argument("--dc-guard-hz", type=float, default=100.0)
    ap.add_argument("--lead-guard-s", type=float, default=0.5)
    ap.add_argument("--min-lead-s", type=float, default=1.0)
    ap.add_argument("--min-snr-db", type=float, default=10.0)
    ap.add_argument("--json", help="write the report here as JSON")
    a = ap.parse_args(argv)
    try:
        r = measure(a.capture, a)
    except (CannotMeasure, OSError, ValueError) as e:
        print(f"iq_leak: cannot measure: {e}", file=sys.stderr)
        return 2
    report(r)
    if a.json:
        with open(a.json, "w") as f:
            json.dump(r, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
