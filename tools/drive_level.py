#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""drive-level: the transmit audio stepped up into the dummy load to find where the radio's ALC
starts, read two ways side by side: by the station's own SDR, from the leakage, and by the radio's
own meter over CAT where the radio offers one. Step 0, "The radio keyed into the dummy load". The
engineering kiosk keys the stairs (gale_key.make_stairs), reads the meter on the CAT port and takes
these readings (tools/eng_direct.py, test-menu e10); this script keys nothing.

  python3 -I tools/drive_level.py onset FILE.jsonl     the reading alone, on recorded steps

The readings:
  stairs   stairs_reading: the stairs are found from their end, the loudest stair's fall, and each
           stair's received tone (an 80 Hz band) is the median over the middle half of the stair. A
           stair counts when it stands 10 dB over the floor.
  SDR      sdr_onset: the received tone stops rising as expected from the lowest stairs' slope.
           The onset is the first step with a shortfall above COMPRESS_DB that holds through
           the louder stairs. A stair out of line with its neighbours invalidates the run.
  meter    Meter.per_stair: the median ALC bar per stair (samples in the middle half of each stair,
           on the SDR's stair times), the lowest level whose ALC stands above the lowest stair's.
           Meter reads its io's tx_meter at 2 Hz while keyed: F7's PTT bit must read not
           transmitting before the key and transmitting within PTT_PROOF_S of the y, or the meter is
           not read (its polarity is not proven); HI SWR counts only while F7 says transmitting.

onset reads recorded steps, one JSON object a line, {"level_dbfs": L, "alc": A} (A the meter's own
units), and prints the lowest level whose ALC reading stands above the reading at the lowest level:
where ALC starts. Exit 0 when found, 1 when ALC never moves or there are under two steps, 3 when the
file cannot be read.

The meter is the FT-857/897 family's alone: F7 (documented) and BD (undocumented)
(docs/yaesu-cat-undocumented.md, "The TX meters"; radio_drivers.Yaesu5.read_tx_meter).
"""
import argparse
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import step0_keyed as s0  # noqa: E402

NAME = "drive-level"
POLL_S = 0.5  # the meter's reads while keyed: 2 Hz
PTT_PROOF_S = 3.0  # F7's PTT bit must read transmitting this soon after the y
MIN_SNR_DB = 10.0
COMPRESS_DB = 1.0  # a stair rising this much less than the drive's step counts as under ALC
REF_STAIRS = 3  # the lowest counted stairs: the received tone's level against the drive, before ALC


def alc_onset(points, threshold=0.0, hold=False):
    """The lowest level_dbfs whose reading stands more than threshold above the reading at the
    lowest level, or None. With hold, every louder level's reading must stand above it too.
    points: [(level_dbfs, reading)]."""
    pts = sorted((float(lv), float(a)) for lv, a in points)
    if len(pts) < 2:
        return None
    quiet = pts[0][1]
    for i, (level, a) in enumerate(pts[1:], 1):
        if a > quiet + threshold and (not hold or all(b > quiet + threshold for _, b in pts[i:])):
            return level
    return None


# ---- the SDR's reading ----------------------------------------------------------------------------

def stairs_item(o):
    return {"item_shape": "stairs", "item_tone_hz": o.tone, "item_from_dbfs": o.from_dbfs,
            "item_to_dbfs": o.to_dbfs, "item_step_db": o.step, "item_stair_s": o.stair_s}


def stairs_reading(x, rate, start, item):
    """Each stair in one capture: {"level_dbfs", "a", "b" (its span on the host's clock), "rx_db"
    (the received tone, the median over its middle half), "snr_db"}, with the floor. start: the cut's
    first sample on the host's clock. Raises Failed when the stairs' end cannot be found."""
    hz, stair_s = float(item["item_tone_hz"]), float(item["item_stair_s"])
    levels = s0.stairs_levels(item)
    t, p = s0.band_track(x, rate, hz - 40, hz + 40, nfft=512, hop=64)
    if len(p) < 10:
        raise s0.Failed("the capture is too short")
    floor = float(np.percentile(p, 5))
    hi = float(np.percentile(p, 99.5))
    if hi - floor < MIN_SNR_DB:
        raise s0.Failed(f"the tone stands {hi - floor:.1f} dB over the floor, under {MIN_SNR_DB:g} dB")
    run = s0.longest_run(p > floor + 0.5 * (hi - floor))
    if run is None or t[run[1] - 1] - t[run[0]] < 0.5 * stair_s:
        raise s0.Failed("no loud stair in the capture")
    b = run[1] - 1
    last = (t >= t[b] - 0.75 * stair_s) & (t <= t[b] - 0.25 * stair_s)
    steady = float(np.median(p[last])) if last.any() else float(p[b])
    after = np.flatnonzero((t > t[b] - 0.25 * stair_s) & (p < steady - 6.0))
    if not len(after):
        raise s0.Failed("the stairs' end cannot be read")
    end = float(t[after[0]])
    n = len(levels)
    out = []
    for i, lv in enumerate(levels):
        a, z = end - (n - i) * stair_s, end - (n - i - 1) * stair_s
        mid = (t >= a + stair_s / 4) & (t <= z - stair_s / 4)
        rx = float(np.median(p[mid])) if mid.any() else None
        out.append({"level_dbfs": lv, "a": start + a, "b": start + z, "rx_db": rx,
                    "snr_db": None if rx is None else rx - floor})
    if out[0]["a"] < start:
        raise s0.Failed("the capture does not hold the first stair")
    return out, floor


def sdr_onset(stairs):
    """Find the first sustained shortfall against the measured low-stair slope."""
    def audible(stair):
        return stair["snr_db"] is not None and stair["snr_db"] >= MIN_SNR_DB

    for left, stair, right in zip(stairs, stairs[1:], stairs[2:]):
        if not (audible(left) and audible(right)):
            continue
        rx = stair["rx_db"]
        lo, hi = sorted((left["rx_db"], right["rx_db"]))
        if rx is None or rx < lo - COMPRESS_DB or rx > hi + COMPRESS_DB:
            raise s0.Failed(f"the {stair['level_dbfs']:g} dBFS stair is out of line with its neighbours")

    ok = [s for s in stairs if audible(s)]
    if len(ok) < 2:
        raise s0.Failed(f"under two stairs stand {MIN_SNR_DB:g} dB over the floor")
    low = ok[:REF_STAIRS]
    slope = float(np.median([(b["rx_db"] - a["rx_db"]) / (b["level_dbfs"] - a["level_dbfs"])
                             for a, b in zip(low, low[1:])]))
    ref = float(np.median([slope * s["level_dbfs"] - s["rx_db"] for s in low]))
    compression = [slope * s["level_dbfs"] - s["rx_db"] - ref for s in ok]
    for s, deficit in zip(ok, compression):
        s["compression_db"] = round(deficit, 2)
    for i, before in enumerate(compression[:-1], 1):
        if all(after - before > COMPRESS_DB for after in compression[i:]):
            return ok[i]["level_dbfs"]
    return None


# ---- the meter's cross-check ----------------------------------------------------------------------

class Meter:
    """The radio's own TX meter, read through io.tx_meter (eng_direct.Meter: radio_drivers' read_tx_meter on
    the CAT port): its polarity proven on this radio
    (F7's PTT bit reads not transmitting before the key and transmitting early in it), HI SWR acted on
    only while it reads transmitting. why says why it is not read (None while it is)."""

    def __init__(self, io, why=None):
        self.io, self.why = io, why
        self.samples, self.failed = [], 0
        self.t_y, self.proven = None, False

    def before(self):
        if self.why:
            return
        r = self.io.tx_meter()
        if not isinstance(r, dict) or r.get("ok") is not True:
            self.why = f"the TX meter read: {(r or {}).get('reason') or 'no answer'}"
        elif r.get("ptt_tx") is not False:
            self.why = ("F7's PTT bit reads transmitting before the key: its polarity is not FT-857D Note 4's on this "
                        "radio, so the meter is not read")

    def tick(self, now):
        if self.why:
            return
        if self.t_y is None:
            self.t_y = now
        r = self.io.tx_meter()
        at = self.io.now()
        if not isinstance(r, dict) or r.get("ok") is not True:
            self.failed += 1
        else:
            if r.get("ptt_tx") is True:
                self.proven = True
                if r.get("hi_swr") is True:
                    raise s0.Failed("the radio reads HI SWR while it transmits into the dummy load")
            self.samples.append((at, r))
        if not self.proven and now - self.t_y > PTT_PROOF_S:
            self.why = (f"F7's PTT bit did not read transmitting within {PTT_PROOF_S:g} s of the y: its polarity is "
                        "not proven on this radio, so the meter is not read")

    def after(self):
        if self.why:
            return
        r = self.io.tx_meter()
        if isinstance(r, dict) and r.get("ok") is True and r.get("ptt_tx") is not False:
            self.why = "F7's PTT bit still reads transmitting after the key ended: the meter's reads are not taken"

    def per_stair(self, stairs):
        """Each stair's median ALC, PO and MOD over the samples in its middle half that read
        transmitting with BD, on the SDR's stair times. Returns the meter's onset, or None."""
        pts = []
        for s in stairs:
            q = (s["b"] - s["a"]) / 4
            got = [r for at, r in self.samples if s["a"] + q <= at <= s["b"] - q and r.get("ptt_tx") is True
                   and isinstance(r.get("alc"), int)]
            for k in ("alc", "po", "mod"):
                s[k] = float(np.median([r[k] for r in got])) if got and all(isinstance(r.get(k), int) for r in got) \
                    else None
            if s["alc"] is not None:
                pts.append((s["level_dbfs"], s["alc"]))
        if len(pts) < 2:
            self.why = "under two stairs hold a meter read that says transmitting"
            return None
        return alc_onset(pts)


# ---- the run ------------------------------------------------------------------------------------

def shown(v):
    return "none at or below the top stair" if v is None else f"{v:g} dBFS"


def run_onset(o, out=print):
    try:
        with open(o.file, encoding="utf-8") as f:
            pts = [(r["level_dbfs"], r["alc"]) for r in (json.loads(ln) for ln in f if ln.strip())]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return s0.finish(NAME, s0.EXIT_DRIVER, f"driver: the steps cannot be read ({type(e).__name__})", out)
    level = alc_onset(pts)
    if level is None:
        return s0.finish(NAME, s0.EXIT_FAIL, "failed: ALC does not move over the steps", out)
    return s0.finish(NAME, s0.EXIT_OK, f"measured: ALC starts at {level:g} dBFS", out)


def main(argv=None, **kw):
    ap = argparse.ArgumentParser(prog="drive_level.py", description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("onset").add_argument("file")
    return run_onset(ap.parse_args(argv), kw.get("out", print))


if __name__ == "__main__":
    sys.exit(main())
