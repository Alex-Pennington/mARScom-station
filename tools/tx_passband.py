#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tx-passband: the transmit chain's audio passband, keyed into the dummy load and measured through
the station's own SDR by the leakage (greybeard-ale #131). Step 0, "The radio keyed into the dummy
load". The engineering kiosk keys the burst and the sweep and takes these readings
(tools/eng_direct.py, test-menu e7 and e8); this script keys nothing.

  python3 -I tools/tx_passband.py sweep WAV [--f0 300] [--f1 3000] [--seconds 20]

The transfer (burst_bounds, transfer): the reference is gale-tx's burst of the mode from REF_BYTES of
a fixed pseudo-random payload (REF_SEED). The burst's spectrum, less the noise before it, over the
reference's, relative to its 1300-2300 Hz average: the -3 and -6 dB upper and lower points, and
2600-3100 Hz against 1300-2300 Hz for the transfer, the received burst and the sent waveform (#131's
columns). No reading when the burst stands under 10 dB above the noise, or no upper point falls
inside the reference's band. The 110A burst fills about 600-3000 Hz, so the reading covers that band
only. The SDR's own channel filter passes 300-3300 Hz (src/channelizer.h), inside it.

sweep analyses a recording that holds an exponential sweep (sox's `synth SECONDS sine F0-F1`), by
docs/har-dev-host.md step 16's method: 512-point Hann frames, 64-sample hop, 30-3950 Hz; each
frame's peak fitted to F0*exp(k(t - t0)) + offset; tone power is the in-band power less the key-up
floor (the median after the sweep ends, while keyed); the level at each sent frequency is the
median over +-1 %; levels relative to the 500-1500 Hz median; edges at -1, -3, -6, -10 and -20 dB.
Exit 0 when fitted, 1 when not, 3 when the file cannot be read.
"""
import argparse
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import step0_keyed as s0  # noqa: E402

NAME = "tx-passband"
REF_BYTES = 256
REF_SEED = 131
MIN_SNR_DB = 10.0
REF_VALID_DB = -20.0  # the reference's bins within this of its peak carry a reading
NORM_BAND = (1300.0, 2300.0)
TOP_BAND = (2600.0, 3100.0)
SWEEP_POINTS = (-1, -3, -6, -10, -20)
SWEEP_DEFAULTS = {"f0": 300.0, "f1": 3000.0, "seconds": 20.0}
BURST_DROP_DB = 6.0  # the burst stands within this of the window's 90th percentile of band power
MIN_NOISE_S = 0.5    # the noise before the burst, at least


# ---- the 110A transfer ----------------------------------------------------------------------------

def burst_bounds(x, rate, guard_s=0.2):
    """(burst start, burst end, noise start, noise end) in samples: the longest run where the
    900-2700 Hz band stands 10 dB over its 10th percentile and within BURST_DROP_DB of its 90th (the
    receiver's AGC pulls the floor down after a key, so the 10th percentile alone can sit under the
    floor), trimmed by guard_s; the noise is the audio before it, less guard_s. Raises Failed when
    there is no burst of 1 s or more, or under MIN_NOISE_S of noise before it."""
    hop = 64
    t, p = s0.band_track(x, rate, 900, 2700, nfft=256, hop=hop)
    if len(p) == 0:
        raise s0.Failed("the capture is empty")
    run = s0.longest_run(p > max(np.percentile(p, 10) + 10.0, np.percentile(p, 90) - BURST_DROP_DB))
    g = int(guard_s * rate)
    if run is None:
        raise s0.Failed("no burst in the capture")
    a, b = run[0] * hop + g, run[1] * hop + 256 - g
    if b - a < rate:
        raise s0.Failed("no burst of 1 s or more in the capture")
    nb = max(0, run[0] * hop - g)
    if nb < MIN_NOISE_S * rate:
        raise s0.Failed(f"under {MIN_NOISE_S:g} s of noise before the burst")
    return a, b, 0, nb


def transfer(rx, noise, ref, rate):
    """The transfer of the received burst over the sent reference. Returns the readings (Hz and dB).
    Raises Failed when the burst is under MIN_SNR_DB over the noise or no upper point is found."""
    f, prx = s0.welch(rx, rate)
    pn = s0.welch(noise, rate)[1] if len(noise) >= 512 else np.zeros_like(prx)
    fr, pref = s0.welch(ref, rate)
    if len(fr) != len(f):
        raise s0.Failed("the reference and the capture are not at one rate")
    band = (f >= NORM_BAND[0]) & (f <= NORM_BAND[1])
    top = (f >= TOP_BAND[0]) & (f <= TOP_BAND[1])
    sig = np.maximum(prx - pn, 1e-30)
    snr = float(s0.db(sig[band].mean() / max(pn[band].mean(), 1e-30))) if pn.any() else None
    if snr is not None and snr < MIN_SNR_DB:
        raise s0.Failed(f"the burst stands {snr:.1f} dB over the noise, under {MIN_SNR_DB:g} dB")
    valid = s0.db(pref) >= s0.db(pref.max()) + REF_VALID_DB
    h = sig / np.maximum(pref, 1e-30)
    norm = h[band].mean()
    hdb = s0.db(h / norm)
    fv, hv = f[valid], hdb[valid]
    up3, up6 = s0.crossing_up(fv, hv, NORM_BAND[1], -3), s0.crossing_up(fv, hv, NORM_BAND[1], -6)
    if up6 is None:
        raise s0.Failed("the transfer does not fall 6 dB inside the reference's band")
    return {"upper_3db_hz": s0.round_or_none(up3, 0), "upper_6db_hz": s0.round_or_none(up6, 0),
            "lower_3db_hz": s0.round_or_none(s0.crossing_down(fv, hv, NORM_BAND[0], -3), 0),
            "lower_6db_hz": s0.round_or_none(s0.crossing_down(fv, hv, NORM_BAND[0], -6), 0),
            "band_hz": [s0.round_or_none(fv[0], 0), s0.round_or_none(fv[-1], 0)],
            "top_transfer_db": s0.round_or_none(s0.db(h[top].mean() / norm)),
            "top_received_db": s0.round_or_none(s0.db(sig[top].mean() / sig[band].mean())),
            "top_sent_db": s0.round_or_none(s0.db(pref[top].mean() / pref[band].mean())),
            "snr_db": s0.round_or_none(snr)}


# ---- the swept tone (Har step 16's method) -------------------------------------------------------

def fit_sweep(t, fpk, f0, k0):
    """Robust fit of fpk(t) = f0*exp(k(t - t0)) + off. Returns (k, t0, off, inliers)."""
    from scipy.optimize import least_squares
    ok = (fpk > f0 * 0.8)
    t0s = t[ok] - np.log(np.maximum(fpk[ok], 1e-9) / f0) / k0
    t0 = float(np.median(t0s))
    x0 = np.array([k0, t0, 0.0])

    def resid(p, tt, ff):
        return (f0 * np.exp(p[0] * (tt - p[1])) + p[2] - ff) / np.maximum(ff, 1.0)

    keep = ok.copy()
    p = x0
    for _ in range(3):
        sol = least_squares(resid, p, args=(t[keep], fpk[keep]), loss="soft_l1", f_scale=0.01)
        p = sol.x
        rel = np.abs(resid(p, t, fpk))
        keep = ok & (rel < 0.03)
        if keep.sum() < 20:
            raise s0.Failed("too few frames follow the sweep")
    return float(p[0]), float(p[1]), float(p[2]), keep


def sweep_levels(x, rate, f0, f1, seconds):
    """Har step 16's reading of one exponential sweep: (sent freqs, levels dB re the 500-1500 Hz
    median, fit). Raises Failed."""
    t, f, p = s0.stft_power(x, rate, 512, 64)
    inband = (f >= 30) & (f <= 3950)
    pin = p[:, inband]
    power = pin.sum(axis=1)
    pdb = s0.db(power)
    lo_db, hi_db = np.percentile(pdb, 1), np.percentile(pdb, 99)
    if hi_db - lo_db < 10.0:
        raise s0.Failed("no tone stands 10 dB over the recording's floor")
    loud = pdb > lo_db + 0.5 * (hi_db - lo_db)
    fpk = f[inband][pin.argmax(axis=1)]
    k0 = np.log(f1 / f0) / seconds
    k, t0, off, keep = fit_sweep(t[loud], fpk[loud], f0, k0)
    t_end = t0 + np.log(f1 / f0) / k
    after = (t > t_end + 0.03) & (t < t_end + 0.12)
    if after.sum() < 3:
        raise s0.Failed("no key-up floor after the sweep's end")
    floor = float(np.median(power[after]))
    on = (t >= t0) & (t <= t_end)
    sent = f0 * np.exp(k * (t[on] - t0))
    tone = s0.db(np.maximum(power[on] - floor, 1e-30))
    order = np.argsort(sent)
    sent, tone = sent[order], tone[order]
    lo, hi = np.searchsorted(sent, sent * 0.99), np.searchsorted(sent, sent * 1.01, side="right")
    level = np.array([np.median(tone[a:b]) for a, b in zip(lo, hi)])
    ref = (sent >= 500) & (sent <= 1500)
    if not ref.any():
        raise s0.Failed("the sweep does not cover 500-1500 Hz")
    level = level - np.median(level[ref])
    return sent, level, {"k": k, "k_sent": k0, "t0_s": t0, "offset_hz": off,
                         "median_residual_hz": float(np.median(np.abs(f0 * np.exp(k * (t[loud][keep] - t0))
                                                                      + off - fpk[loud][keep])))}


def sweep_edges(sent, level):
    rows = []
    for pt in SWEEP_POINTS:
        lo = s0.crossing_down(sent, level, 500.0, pt)
        up = s0.crossing_up(sent, level, 1500.0, pt)
        rows.append({"level_db": pt, "from_hz": s0.round_or_none(lo if lo is not None else sent[0], 0),
                     "from_is_sweep_start": lo is None, "to_hz": s0.round_or_none(up if up is not None else sent[-1], 0),
                     "to_is_sweep_end": up is None})
    return rows


def sweep_top_loss(sent, level):
    """The sweep's top-edge loss, #131's column for the sweep: the median level over TOP_BAND (as far as the
    sweep reaches into it) less the median over NORM_BAND, dB. (loss, the top of the band it covers in Hz), or
    (None, None) when the sweep holds no frequency in TOP_BAND."""
    top = (sent >= TOP_BAND[0]) & (sent <= TOP_BAND[1])
    norm = (sent >= NORM_BAND[0]) & (sent <= NORM_BAND[1])
    if not top.any() or not norm.any():
        return None, None
    return (s0.round_or_none(float(np.median(level[top])) - float(np.median(level[norm]))),
            s0.round_or_none(float(sent[top].max()), 0))


def top_loss_line(loss, top_hz):
    if loss is None:
        return f"MEASURED top-edge loss: not read (the sweep holds nothing in {TOP_BAND[0]:g}-{TOP_BAND[1]:g} Hz)"
    return (f"MEASURED top-edge loss: {loss} dB ({TOP_BAND[0]:g}-{top_hz:g} Hz against {NORM_BAND[0]:g}-"
            f"{NORM_BAND[1]:g} Hz)")


def run_sweep(o, out=print):
    try:
        rate, x = s0.read_wav(o.wav)
        sent, level, fit = sweep_levels(x, rate, o.f0, o.f1, o.seconds)
    except s0.Failed as e:
        return s0.finish(NAME, s0.EXIT_FAIL, f"failed: {e}", out)
    except s0.Driver as e:
        return s0.finish(NAME, s0.EXIT_DRIVER, f"driver: {e}", out)
    out(f"fit: k {fit['k']:.5f}/s against {fit['k_sent']:.5f}/s sent; offset {fit['offset_hz']:.1f} Hz; "
        f"median residual {fit['median_residual_hz']:.1f} Hz")
    rows = sweep_edges(sent, level)
    for r in rows:
        out(f"MEASURED {r['level_db']:>3} dB: {r['from_hz']} Hz{' (the sweep start)' if r['from_is_sweep_start'] else ''}"
            f" to {r['to_hz']} Hz{' (the sweep end)' if r['to_is_sweep_end'] else ''}")
    loss, top_hz = sweep_top_loss(sent, level)
    out(top_loss_line(loss, top_hz))
    six = next(r for r in rows if r["level_db"] == -6)
    return s0.finish(NAME, s0.EXIT_OK, f"fitted: -6 dB from {six['from_hz']} Hz to {six['to_hz']} Hz; top-edge loss "
                     f"{loss} dB", out)


def main(argv=None, **kw):
    ap = argparse.ArgumentParser(prog="tx_passband.py", description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("sweep")
    w.add_argument("wav")
    w.add_argument("--f0", type=float, default=SWEEP_DEFAULTS["f0"])
    w.add_argument("--f1", type=float, default=SWEEP_DEFAULTS["f1"])
    w.add_argument("--seconds", type=float, default=SWEEP_DEFAULTS["seconds"])
    return run_sweep(ap.parse_args(argv), kw.get("out", print))


if __name__ == "__main__":
    sys.exit(main())
