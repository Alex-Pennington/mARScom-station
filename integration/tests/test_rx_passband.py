#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/rx_passband.py on synthetic receiver noise written as FLAC.

  TMPDIR=<scratch> python3 -I tests/test_rx_passband.py [-v]

White noise is shaped by a known receive response (flat, with edges falling a set number of dB
per kHz), a sound card floor is added under it, and it is written as closed recordings in a rec
folder. The edges and the floor must read back; bursts in a minority of blocks must not move the
floor; muted stretches must be dropped. No recording is used: every fixture is generated here.
Scratch goes to a new directory under TMPDIR (default: beside this file) and is removed.
"""
import contextlib
import io
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import gale_flac  # noqa: E402
import rx_passband as rp  # noqa: E402

RATE = 48000
FLOOR_DBFS_HZ = -100.0      # in-band noise density written
CARD_BELOW_DB = 30.0        # the sound card's own floor, under the receiver noise (well above 16-bit quantization)
SECRET = "7123456_N0CALL"   # a made-up frequency and call in the file names: must never be printed


def response_db(f, lo_flat, hi_flat, lo_slope_db_per_khz, hi_slope_db_per_khz):
    """0 dB from lo_flat to hi_flat, falling linearly in dB outside, floored at -80 dB."""
    r = np.zeros_like(f)
    r = np.where(f > hi_flat, -(f - hi_flat) * hi_slope_db_per_khz / 1000, r)
    r = np.where(f < lo_flat, -(lo_flat - f) * lo_slope_db_per_khz / 1000, r)
    return np.maximum(r, -80.0)


def make_noise(secs, seed, shape=None, bursts=0.0, muted=0.0, clip=False):
    rng = np.random.default_rng(seed)
    n = int(secs * RATE)
    # One-sided density 2 sigma^2 / rate in FS^2/Hz; 0 dBFS is 0.5 FS^2.
    sigma = math.sqrt(0.5 * 10 ** (FLOOR_DBFS_HZ / 10) * RATE / 2)
    w = rng.normal(0, sigma, n)
    if shape is not None:
        spec = np.fft.rfft(w)
        f = np.fft.rfftfreq(n, 1 / RATE)
        spec *= 10 ** (response_db(f, *shape) / 20)
        w = np.fft.irfft(spec, n)
    card = rng.normal(0, sigma * 10 ** (-CARD_BELOW_DB / 20), n)
    x = w.copy()
    blk = 4096 * rp.BLOCK_FRAMES
    nblk = n // blk
    idx = rng.permutation(nblk)
    nb, nm = int(bursts * nblk), int(muted * nblk)
    t = np.arange(blk) / RATE
    for b in idx[:nb]:   # a loud wideband burst, 30 dB over the noise, in the modem band
        burst = sum(np.sin(2 * np.pi * fc * t + rng.uniform(0, 6.3)) for fc in range(700, 2900, 200))
        x[b * blk:(b + 1) * blk] += burst * sigma * 10 ** (30 / 20) / 3
    for b in idx[nb:nb + nm]:  # the receiver muted: only the sound card is left
        x[b * blk:(b + 1) * blk] = 0.0
    x = x + card
    if clip:
        x[: n // 50] = np.sign(rng.normal(size=n // 50)) * 2.0
    return np.clip(np.round(x * 32768), -32767, 32767).astype("<i2")


def expected_edge(lo_flat, hi_flat, lo_slope, hi_slope, drop):
    return lo_flat - drop / lo_slope * 1000, hi_flat + drop / hi_slope * 1000


class Fixture:
    def __init__(self):
        base = os.environ.get("TMPDIR") or HERE
        self.root = tempfile.mkdtemp(prefix="test_rx_passband.", dir=base)

    def write(self, rec, day, k, x, closed=True):
        d = os.path.join(self.root, rec, day)
        os.makedirs(d, exist_ok=True)
        stem = os.path.join(d, f"{day.replace('-', '')}T12{k:02d}00Z_{SECRET}")
        w = gale_flac.FlacWriter(stem + ".flac", RATE, 1)
        w.write(x.tobytes())
        w.close()
        with open(stem + ".json", "w") as f:
            json.dump({"closed": closed, "seconds": len(x) / RATE, "start_utc": f"{day}T12:{k:02d}:00Z",
                       "channel": SECRET}, f)
        return os.path.join(self.root, rec)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = rp.main(argv)
    return rc, out.getvalue()


OLD_RADIO = (400.0, 2200.0, 40.0, 20.0)     # -3/-6 dB: 325/250 Hz and 2350/2500 Hz
WIDE_RADIO = (250.0, 3100.0, 60.0, 60.0)    # -6 dB: 150 Hz and 3200 Hz


class Passband(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = Fixture()
        cls.old = None
        for k in range(6):
            cls.old = cls.fx.write("old", "2026-12-04", k, make_noise(12, k, OLD_RADIO, bursts=0.3, muted=0.2))
        cls.wide = None
        for k in range(6):
            cls.wide = cls.fx.write("wide", "2026-12-03", k, make_noise(12, 100 + k, WIDE_RADIO))

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def result(self, rec, *extra):
        js = os.path.join(self.fx.root, "out.json")
        rc, out = run(["--recordings", rec, "--json", js, *extra])
        with open(js) as f:
            return rc, out, json.load(f)

    def test_edges_read_back(self):
        rc, _out, res = self.result(self.old)
        s = res["summary"]
        for drop in (3, 6):
            lo, hi = expected_edge(*OLD_RADIO, drop)
            self.assertAlmostEqual(s[f"lower_{drop}db_hz"]["median"], lo, delta=40)
            self.assertAlmostEqual(s[f"upper_{drop}db_hz"]["median"], hi, delta=40)

    def test_floor_reads_back_through_bursts_and_mutes(self):
        _rc, _out, res = self.result(self.old)
        self.assertAlmostEqual(res["summary"]["floor_dbfs_per_hz"]["median"], FLOOR_DBFS_HZ, delta=0.7)
        r = res["recordings"][0]
        self.assertLess(r["blocks_kept"], r["blocks"])          # the muted blocks were dropped
        self.assertGreater(res["summary"]["peak_snr_db"]["median"], 10)  # the bursts were seen

    def test_contrast_is_the_card_gap(self):
        _rc, _out, res = self.result(self.wide)
        self.assertAlmostEqual(res["summary"]["contrast_db"]["median"], CARD_BELOW_DB, delta=1.5)

    def test_old_radio_fails_on_the_upper_edge(self):
        rc, out, res = self.result(self.old)
        self.assertEqual(rc, 1)
        self.assertEqual(res["checks"], {"contrast": True, "clipping": True,
                                         "lower_edge": True, "upper_edge": False})
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith("FAIL: the -6 dB upper edge is"), last)

    def test_wide_radio_passes(self):
        rc, out, res = self.result(self.wide)
        self.assertEqual(rc, 0, out)
        self.assertEqual(res["verdict"], "PASS")
        self.assertTrue(out.strip().splitlines()[-1].startswith("PASS: "))

    def test_edge_inside_the_reference_band(self):
        # Flat to 1900 Hz, falling 20 dB/kHz: the -3 dB point lies inside 1300-2300 Hz, and must
        # be found there, not pinned to the band's top bin.
        rec = None
        for k in range(5):
            rec = self.fx.write("inband", "2026-12-04", k, make_noise(8, 400 + k, (400.0, 1900.0, 40.0, 20.0)))
        _rc, _out, res = self.result(rec)
        up3, up6 = res["summary"]["upper_3db_hz"]["median"], res["summary"]["upper_6db_hz"]["median"]
        self.assertTrue(1900 < up3 < 2250, up3)
        self.assertAlmostEqual(up6 - up3, 150, delta=30)   # 3 dB more at 20 dB/kHz

    def test_count_takes_the_newest(self):
        both = os.path.join(self.fx.root, "both")
        for k in range(5):
            self.fx.write("both", "2026-12-01", k, make_noise(8, 200 + k, WIDE_RADIO))
            self.fx.write("both", "2026-12-02", k, make_noise(8, 300 + k, OLD_RADIO))
        _rc, _out, res = self.result(both, "--count", "5")
        self.assertEqual(res["recordings_used"], 5)
        self.assertEqual({r["day"] for r in res["recordings"]}, {"2026-12-02"})

    def test_nothing_names_a_file_call_or_frequency(self):
        js = os.path.join(self.fx.root, "out.json")
        _rc, out = run(["--recordings", self.old, "--json", js])
        with open(js) as f:
            text = f.read()
        for t in (out, text):
            self.assertNotIn("7123456", t)
            self.assertNotIn("N0CALL", t)
            self.assertNotIn(".flac", t)


class Refusals(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.cleanup()

    def test_too_few_recordings_cannot_measure(self):
        rec = None
        for k in range(3):
            rec = self.fx.write("few", "2026-12-04", k, make_noise(8, k, WIDE_RADIO))
        self.fx.write("few", "2026-12-04", 9, make_noise(8, 9, WIDE_RADIO), closed=False)
        rc, out = run(["--recordings", rec])
        self.assertEqual(rc, 2)
        self.assertEqual(out.strip(), "CANNOT MEASURE: 3 usable recordings of 3 read, under the 5 needed")

    def test_card_noise_only_fails_contrast(self):
        rec = None
        for k in range(5):  # no receiver noise shape: the in-band floor equals the out-of-band one
            rec = self.fx.write("flat", "2026-12-04", k, make_noise(8, k))
        rc, out = run(["--recordings", rec, "--gate-db", "-100"])
        self.assertEqual(rc, 1)
        self.assertIn("over the sound card's own floor", out)

    def test_clipping_fails(self):
        rec = None
        for k in range(5):
            rec = self.fx.write("clip", "2026-12-04", k, make_noise(8, k, WIDE_RADIO, clip=True))
        rc, out = run(["--recordings", rec])
        self.assertEqual(rc, 1)
        self.assertIn("of samples clip", out)

    def test_missing_folder_cannot_measure(self):
        rc, out = run(["--recordings", os.path.join(self.fx.root, "none")])
        self.assertEqual((rc, out.strip()), (2, "CANNOT MEASURE: the recordings folder is not there"))

    def test_since_reads_only_recordings_from_then_on(self):
        rec = None
        for k in range(3):  # before the change: the old radio
            rec = self.fx.write("since", "2026-12-04", k, make_noise(8, 400 + k, OLD_RADIO))
        for k in range(10, 15):  # at and after it: the wide radio
            self.fx.write("since", "2026-12-04", k, make_noise(8, 500 + k, WIDE_RADIO))
        js = os.path.join(self.fx.root, "out.json")
        rc, out = run(["--recordings", rec, "--since", "2026-12-04T12:10Z", "--json", js])
        with open(js) as f:
            res = json.load(f)
        self.assertEqual(rc, 0, out)
        self.assertEqual((res["recordings_read"], res["recordings_used"]), (5, 5))
        self.assertEqual(res["since_utc"], "2026-12-04T12:10:00Z")
        # The same time with an offset and with no zone (UTC) reads the same five.
        for t in ("2026-12-04T07:10:00-05:00", "2026-12-04T12:10:00"):
            rc, _out = run(["--recordings", rec, "--since", t, "--json", js])
            with open(js) as f:
                self.assertEqual(json.load(f)["recordings_read"], 5, t)

    def test_since_with_too_few_after_it_exits_2(self):
        rec = None
        for k in range(8):
            rec = self.fx.write("late", "2026-12-04", k, make_noise(8, 600 + k, WIDE_RADIO))
        rc, out = run(["--recordings", rec, "--since", "2026-12-04T12:05:30Z"])
        self.assertEqual(rc, 2)
        self.assertEqual(out.strip(), "CANNOT MEASURE: not enough recordings since 2026-12-04T12:05:30Z: "
                                      "2 usable of 2 read, under the 5 needed")

    def test_since_skips_a_sidecar_with_no_start(self):
        rec = None
        for k in range(10, 16):
            rec = self.fx.write("nostart", "2026-12-04", k, make_noise(8, 700 + k, WIDE_RADIO))
        side = os.path.join(rec, "2026-12-04", f"20261204T121500Z_{SECRET}.json")
        with open(side) as f:
            d = json.load(f)
        del d["start_utc"]
        with open(side, "w") as f:
            json.dump(d, f)
        js = os.path.join(self.fx.root, "out.json")
        rc, _out = run(["--recordings", rec, "--since", "2026-12-04T12:00Z", "--json", js])
        with open(js) as f:
            self.assertEqual(json.load(f)["recordings_read"], 5)
        rc, _out = run(["--recordings", rec, "--json", js])
        with open(js) as f:
            self.assertEqual(json.load(f)["recordings_read"], 6, "without --since it is read")

    def test_since_not_a_time_cannot_measure(self):
        rec = self.fx.write("bad", "2026-12-04", 0, make_noise(8, 0, WIDE_RADIO))
        rc, out = run(["--recordings", rec, "--since", "yesterday"])
        self.assertEqual((rc, out.strip()), (2, "CANNOT MEASURE: --since is not an ISO 8601 time ('yesterday')"))

    def test_station_files_give_the_rec_folder(self):
        import gale_rx as rx
        saved = (rx.load_conf, rx.recordings_radio, rx.terminal_of)
        try:
            rx.load_conf = lambda _p: {"store": "/srv/store/"}
            rx.recordings_radio = lambda _c: ("radio1", "rxdir")
            rx.terminal_of = lambda _c: "term1"
            self.assertEqual(rp.station_rec_dir(), "/srv/store/greybeard-ale/term1/rxdir/rec")

            def refused(_c):
                raise rx.Refused("the radio table is refused (x)")
            rx.recordings_radio = refused
            with self.assertRaises(rp.CannotMeasure):
                rp.station_rec_dir()
        finally:
            rx.load_conf, rx.recordings_radio, rx.terminal_of = saved


if __name__ == "__main__":
    unittest.main()
