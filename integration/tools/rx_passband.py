#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Receive passband and noise floor, from the noise in the station's own recordings.

  rx_passband.py [--recordings DIR] [--count N] [--since UTC] [--json PATH|-] [thresholds]

Run on the station. Nothing is keyed, nothing is asked, and nothing in the store is written: the
recordings are opened read only. The recordings folder comes from the station's own files, the
way gale-rx finds it (tools/gale_rx.py): gale-rx.conf in the private directory (store, terminal),
then the radio table's row for the radio gale-rx drives (its recordings_dir), so the folder is
STORE/greybeard-ale/TERMINAL/RADIODIR/rec. --recordings DIR names a rec folder instead.

The newest --count closed recordings (FLAC, with a closed sidecar) are read. --since UTC (ISO 8601,
e.g. 2026-12-04T16:35Z; no zone is UTC) reads only recordings whose sidecar start_utc is at or after
it, so a measurement after a change to the radio holds no recording from before it; a recording
whose sidecar gives no start is not read then. With fewer than --min-recordings usable after it, it
exits 2 "not enough recordings since UTC". Each is cut into
blocks of K Hann-windowed FFT frames, and each block's periodograms are averaged. A block whose
noise in the reference band does not stand above the out-of-band noise by --gate-db is dropped:
that is audio with no receiver noise in it (the receiver muted while the station keys). Each
bin's floor is the median over the blocks kept, corrected to the mean with tools/iq_floor.py's
Gamma(K) factor, so bursts in a minority of blocks do not move it (the method of iq_floor.py,
on the receiver's audio instead of the SDR's I/Q).

From that noise spectrum, per recording:
  edges     lower and upper -3 dB and -6 dB points, relative to the median level over the
            reference band REF_BAND_HZ (the band issue #131's hand measurement used), found
            outward from the band's centre;
  floor     the noise density over the reference band, dBFS/Hz, and the noise in the modem band,
            dBFS (0 dBFS is a full-scale sine);
  contrast  the reference band's noise density over the out-of-band density, dB: the receiver's
            noise above the sound card's own floor;
  clipping  the share of samples at full scale;
  peak SNR  the 95th-percentile block's modem-band power over the noise in that band, dB, for
            information only (no threshold).
The result is the median over the recordings, with the spread.

Verdict: FAIL when the median -6 dB edges do not reach MODEM_BAND_HZ, the contrast is under
--min-contrast-db, or the clipped share in a recording is over --max-clip. The noise levels are
reported, not judged. Exit 0 PASS, 1 FAIL, 2 when it cannot measure (no station files, too few usable
recordings). The last stdout line is the verdict with a one-line reason.

No call, frequency or recording file name is printed or written: recordings are labelled r01,
r02, ... newest first, with their day and length.
"""
import argparse
import datetime
import json
import math
import os
import re
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

try:
    import numpy as np
except ImportError:
    np = None

import iq_floor  # noqa: E402  (median_to_mean)

# MIL-STD-188-110A serial tone and 3G ALE are both 8-PSK at 2400 symbols/s on an 1800 Hz carrier
# (docs/ale3g.md:109), so they fill about 600-3000 Hz (docs/m8-dummy-load.md:196).
MODEM_BAND_HZ = (600.0, 3000.0)
# The reference band of issue #131's hand measurement (levels relative to the 1300-2300 Hz average).
REF_BAND_HZ = (1300.0, 2300.0)
# Out of band: above any SSB receiver's audio filter, below the anti-alias edge.
OOB_BAND_HZ = (6000.0, 12000.0)
BIN_HZ = 12.0              # FFT resolution, about
BLOCK_FRAMES = 8           # K frames averaged per block
SMOOTH_HZ = 60.0           # edges are read from the spectrum smoothed over this width
EDGE_SEARCH_HZ = (50.0, 6000.0)
MIN_BLOCKS = 8             # a recording with fewer usable blocks is skipped
FULL_SCALE = 32767

DEFAULTS = {"count": 40, "min_recordings": 5, "gate_db": 6.0, "min_contrast_db": 10.0,
            "max_clip": 1e-3, "min_secs": 5.0}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.flac$")


class CannotMeasure(Exception):
    pass


def parse_utc(text):
    """An ISO 8601 time as an aware UTC datetime; no zone is UTC. ValueError when it is not one."""
    t = text.strip()
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    d = datetime.datetime.fromisoformat(t)
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.astimezone(datetime.timezone.utc)


def utc_iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def side_start(side):
    """The sidecar's start_utc (gale-rx's utc_text) as an aware datetime, or None."""
    v = side.get("start_utc")
    if not isinstance(v, str):
        return None
    try:
        return parse_utc(v)
    except ValueError:
        return None


def station_rec_dir():
    """The rec folder from the station's files, as gale-rx reads them."""
    import gale_rx as rx
    conf = rx.load_conf(rx.private_dir())
    try:
        _radio, folder = rx.recordings_radio(conf)
        terminal = rx.terminal_of(conf)
    except rx.Refused as e:
        raise CannotMeasure(str(e))
    return os.path.join(rx.store_root(conf), "greybeard-ale", terminal, folder, "rec")


def pick_recordings(rec_dir, count, min_secs, since=None):
    """[(path, sidecar)] newest first: closed recordings of at least min_secs, read only. since: an
    aware datetime; only recordings whose sidecar start is at or after it."""
    if not os.path.isdir(rec_dir):
        raise CannotMeasure("the recordings folder is not there")
    out = []
    for day in sorted(os.listdir(rec_dir), reverse=True):
        d = os.path.join(rec_dir, day)
        if not DAY_RE.match(day) or os.path.islink(d) or not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d), reverse=True):
            p = os.path.join(d, name)
            if not NAME_RE.match(name) or os.path.islink(p) or not os.path.isfile(p):
                continue
            try:
                with open(p[:-5] + ".json", encoding="utf-8") as f:
                    side = json.load(f)
            except (OSError, ValueError):
                continue
            if side.get("closed") is not True:
                continue
            secs = side.get("seconds")
            if isinstance(secs, (int, float)) and secs < min_secs:
                continue
            if since is not None:
                start = side_start(side)
                if start is None or start < since:
                    continue
            out.append((p, side))
            if len(out) >= count:
                return out
    return out


def read_audio(path):
    import gale_flac
    rate, x = gale_flac.read_flac(path)
    return rate, x[:, 0]


def band(freqs, lo, hi):
    return (freqs >= lo) & (freqs <= hi)


def block_spectra(x, rate):
    """(freqs, blocks x bins one-sided PSD in FS^2/Hz, K). A full-scale sine has power 0.5 FS^2."""
    nfft = 1 << max(8, round(math.log2(rate / BIN_HZ)))
    win = np.hanning(nfft)
    norm = 2.0 / (rate * float(np.sum(win ** 2)))
    frames = len(x) // nfft
    blocks = frames // BLOCK_FRAMES
    if blocks == 0:
        return np.fft.rfftfreq(nfft, 1 / rate), np.zeros((0, nfft // 2 + 1)), BLOCK_FRAMES
    y = x[:blocks * BLOCK_FRAMES * nfft].astype(np.float64) / (FULL_SCALE + 1)
    f = y.reshape(blocks * BLOCK_FRAMES, nfft) * win
    p = np.abs(np.fft.rfft(f, axis=1)) ** 2 * norm
    p = p.reshape(blocks, BLOCK_FRAMES, -1).mean(axis=1)
    return np.fft.rfftfreq(nfft, 1 / rate), p, BLOCK_FRAMES


def db(v):
    return 10 * math.log10(max(float(v), 1e-30))


def dbfs(power):
    """Power in FS^2 as dBFS, 0 dBFS a full-scale sine (power 0.5)."""
    return db(power / 0.5)


def find_edge(freqs, level_db, start_hz, drop_db, upward):
    """The first frequency from start_hz outward where level_db falls below -drop_db, interpolated.
    None when it never does inside EDGE_SEARCH_HZ."""
    idx = np.nonzero(band(freqs, *EDGE_SEARCH_HZ))[0]
    i0 = int(np.searchsorted(freqs, start_hz))
    order = [i for i in idx if i >= i0] if upward else [i for i in idx[::-1] if i <= i0]
    prev = None
    for i in order:
        if level_db[i] < -drop_db:
            if prev is None:
                return float(freqs[i])
            a, b = level_db[prev], level_db[i]
            t = (a + drop_db) / (a - b) if a != b else 0.0
            return float(freqs[prev] + t * (freqs[i] - freqs[prev]))
        prev = i
    return None


def measure(x, rate, gate_db):
    """One recording's noise spectrum and figures, or None when it has too few usable blocks."""
    freqs, p, k = block_spectra(x, rate)
    if p.shape[0] == 0:
        return None
    ref = band(freqs, *REF_BAND_HZ)
    modem = band(freqs, *MODEM_BAND_HZ)
    oob = band(freqs, OOB_BAND_HZ[0], min(OOB_BAND_HZ[1], 0.45 * rate))
    if not oob.any():
        raise CannotMeasure("the recording rate leaves no out-of-band region")
    ref_d, oob_d = p[:, ref].mean(axis=1), p[:, oob].mean(axis=1)
    keep = ref_d > oob_d * 10 ** (gate_db / 10)
    if int(keep.sum()) < MIN_BLOCKS:
        return None
    noise = np.median(p[keep], axis=0) / iq_floor.median_to_mean(k)
    df = freqs[1] - freqs[0]
    w = max(1, int(round(SMOOTH_HZ / df)))
    smooth = np.convolve(noise, np.ones(w) / w, mode="same")
    level = 10 * np.log10(np.maximum(smooth, 1e-30))
    level = level - float(np.median(level[ref]))
    ref_density = float(np.mean(noise[ref]))
    modem_noise = float(np.sum(noise[modem]) * df)
    modem_blocks = p[keep][:, modem].sum(axis=1) * df
    peak = float(np.percentile(modem_blocks, 95))
    clip = float(np.mean(np.abs(x.astype(np.int32)) >= FULL_SCALE))
    edges = {}
    centre = sum(REF_BAND_HZ) / 2   # outward from the centre: an edge may lie inside the band
    for drop in (3, 6):
        edges[f"lower_{drop}db_hz"] = find_edge(freqs, level, centre, drop, upward=False)
        edges[f"upper_{drop}db_hz"] = find_edge(freqs, level, centre, drop, upward=True)
    return dict(edges,
                floor_dbfs_per_hz=round(dbfs(ref_density), 2),
                noise_in_modem_band_dbfs=round(dbfs(modem_noise), 2),
                contrast_db=round(db(ref_density / float(np.mean(noise[oob]))), 2),
                clip_fraction=clip,
                peak_snr_db=round(db(peak / modem_noise), 2),
                blocks=int(p.shape[0]), blocks_kept=int(keep.sum()),
                seconds=round(len(x) / rate, 1), rate=int(rate))


def med(vals):
    v = [x for x in vals if x is not None]
    return round(statistics.median(v), 1) if v else None


def summarise(rows, a):
    keys = ("lower_3db_hz", "lower_6db_hz", "upper_3db_hz", "upper_6db_hz", "floor_dbfs_per_hz",
            "noise_in_modem_band_dbfs", "contrast_db", "peak_snr_db")
    out = {}
    for key in keys:
        v = [r[key] for r in rows if r[key] is not None]
        out[key] = {"median": med(v), "min": round(min(v), 1) if v else None,
                    "max": round(max(v), 1) if v else None, "n": len(v)}
    out["clip_fraction"] = {"max": max(r["clip_fraction"] for r in rows)}
    return out


def verdict(s, a):
    """(PASS|FAIL, [reasons], checks)."""
    lo6, hi6 = s["lower_6db_hz"]["median"], s["upper_6db_hz"]["median"]
    checks = [
        ("contrast", s["contrast_db"]["median"] >= a.min_contrast_db,
         f"the receiver noise stands {s['contrast_db']['median']} dB over the sound card's own floor, "
         f"under {a.min_contrast_db} dB"),
        ("clipping", s["clip_fraction"]["max"] <= a.max_clip,
         f"{s['clip_fraction']['max']:.2%} of samples clip in one recording, over {a.max_clip:.2%}"),
        ("lower_edge", lo6 is None or lo6 <= MODEM_BAND_HZ[0],
         f"the -6 dB lower edge is {lo6} Hz, above the modem band's {MODEM_BAND_HZ[0]:.0f} Hz"),
        ("upper_edge", hi6 is None or hi6 >= MODEM_BAND_HZ[1],
         f"the -6 dB upper edge is {hi6} Hz, below the modem band's {MODEM_BAND_HZ[1]:.0f} Hz"),
    ]
    reasons = [why for _name, ok, why in checks if not ok]
    return ("PASS" if not reasons else "FAIL"), reasons, {n: ok for n, ok, _ in checks}


def run(a):
    if np is None:
        raise CannotMeasure("numpy is not installed")
    rec_dir = a.recordings or station_rec_dir()
    since = None
    if a.since:
        try:
            since = parse_utc(a.since)
        except ValueError:
            raise CannotMeasure(f"--since is not an ISO 8601 time ({a.since!r})")
    picked = pick_recordings(rec_dir, a.count, a.min_secs, since)
    rows, skipped = [], 0
    for i, (path, side) in enumerate(picked, 1):
        try:
            rate, x = read_audio(path)
        except OSError:
            skipped += 1
            continue
        r = measure(x, rate, a.gate_db)
        if r is None:
            skipped += 1
            continue
        start = side.get("start_utc")
        r.update(label=f"r{i:02d}", day=start[:10] if isinstance(start, str) else None)
        rows.append(r)
    if since is not None and len(rows) < a.min_recordings:
        raise CannotMeasure(f"not enough recordings since {utc_iso(since)}: {len(rows)} usable of "
                            f"{len(picked)} read, under the {a.min_recordings} needed")
    if len(rows) < a.min_recordings:
        raise CannotMeasure(f"{len(rows)} usable recordings of {len(picked)} read, "
                            f"under the {a.min_recordings} needed")
    s = summarise(rows, a)
    v, reasons, checks = verdict(s, a)
    return {"verdict": v, "reasons": reasons, "checks": checks, "summary": s,
            "since_utc": utc_iso(since) if since else None,
            "recordings_read": len(picked), "recordings_used": len(rows), "recordings_skipped": skipped,
            "bands_hz": {"modem": MODEM_BAND_HZ, "reference": REF_BAND_HZ, "out_of_band": OOB_BAND_HZ},
            "thresholds": {"min_contrast_db": a.min_contrast_db, "max_clip": a.max_clip, "gate_db": a.gate_db},
            "recordings": rows}


def line(res):
    s = res["summary"]
    edges = (f"-3 dB {s['lower_3db_hz']['median']}-{s['upper_3db_hz']['median']} Hz, "
             f"-6 dB {s['lower_6db_hz']['median']}-{s['upper_6db_hz']['median']} Hz, "
             f"floor {s['floor_dbfs_per_hz']['median']} dBFS/Hz, "
             f"over {res['recordings_used']} recordings")
    if res["verdict"] == "PASS":
        return f"PASS: {edges}"
    more = f" (+{len(res['reasons']) - 1} more)" if len(res["reasons"]) > 1 else ""
    return f"FAIL: {res['reasons'][0]}{more}; {edges}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--recordings", help="a rec folder (default: from the station's files)")
    ap.add_argument("--count", type=int, default=DEFAULTS["count"], help="newest recordings read")
    ap.add_argument("--since", metavar="UTC",
                    help="only recordings that started at or after this UTC time (ISO 8601)")
    ap.add_argument("--min-recordings", type=int, default=DEFAULTS["min_recordings"])
    ap.add_argument("--min-secs", type=float, default=DEFAULTS["min_secs"])
    ap.add_argument("--gate-db", type=float, default=DEFAULTS["gate_db"])
    ap.add_argument("--min-contrast-db", type=float, default=DEFAULTS["min_contrast_db"])
    ap.add_argument("--max-clip", type=float, default=DEFAULTS["max_clip"])
    ap.add_argument("--json", help="write the result here as JSON ('-' for stdout)")
    a = ap.parse_args(argv)
    try:
        res = run(a)
    except CannotMeasure as e:
        print(f"CANNOT MEASURE: {e}")
        return 2
    if a.json == "-":
        print(json.dumps(res, indent=1))
    elif a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1)
    print(line(res))
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
