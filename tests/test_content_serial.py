#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""modem_verdict's 110D and Appendix C content check. No radio.

  python3 -I tests/test_content_serial.py [ROOT]

ROOT holds tools/ with the modem's content_check.py beside the station's (the assembled runtime).
With M110D_BIN and APPC_BIN (directories of built programs, each with reencode_serial.py beside
them) the real transmitters, receivers and check run over a synthetic capture.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly

root = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and Path(sys.argv[1]).is_dir() else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "tools"))
import content_check  # noqa: E402
import modem_verdict as mv  # noqa: E402

KV = {"acquired": "1", "wid": "6", "interleaver": "short", "wid_checksum": "ok", "dcd": "1", "payload": "decoded",
      "eom": "1", "bytes": "5", "text": "hello", "freq_offset_hz": "1.5", "stream_start_s": "0.5",
      "stream_end_s": "1.5"}


class Verdicts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.x = np.zeros(8000 * 3, dtype="<i2")

    def install(self, verdict):
        (self.d / "reencode_serial.py").write_text(
            "import hashlib, json, sys\nd = open(sys.argv[sys.argv.index('--bytes') + 1], 'rb').read()\n"
        "print(json.dumps({'exit': 0, 'verdict': %r, 'why': 'stand-in', 'blocks': [], 'report_bytes': len(d), "
        "'report_sha256_prefix': hashlib.sha256(d).hexdigest()[:12]}))\n" % verdict)
        for name in ("m110d_tx", "appc_tx"):
            (self.d / name).write_text("#!/bin/sh\nexit 1\n")
            (self.d / name).chmod(0o700)

    def both(self):
        d, = mv.verdicts_110d(dict(KV), 0.0, 3.0, self.x, str(self.d / "m110d_rx"))
        wav = self.d / "cap.wav"
        (self.d / "cap.appc.1.bin").write_bytes(b"hello")
        burst = {"mode": "3200S", "start_s": 0.5, "end_s": 1.5, "received": True, "clean": True, "eom": True,
                 "payload_file": "cap.appc.1.bin", "payload_bytes": 5, "sha256": "0" * 64, "payload_kind": "user data"}
        a, = mv.verdicts_appc({"bursts": [burst]}, 0.0, wav, self.x, str(self.d / "appc_rx"))
        for v in (d, a):
            mv.mark(v)
        mv.write_payloads(wav, [d])
        return d, a

    def test_appc_offset_is_appc_rx_s_alone(self):
        burst = {"mode": "3200S", "received": False, "freq_offset_hz": 4.0}
        v, = mv.verdicts_appc({"bursts": [burst]}, 15.0)
        self.assertEqual(v["offset_hz"], 4.0)

    def test_real(self):
        self.install("real")
        for v in self.both():
            self.assertEqual((v["result"], v["real"]), ("real", True), v)
            self.assertIn("payload_file", v)
            c = v["content"]["check"]
            self.assertEqual((c["verified_bytes"], c["exit"], c["report_bytes"], len(c["report_sha256_prefix"])),
                             (5, 0, 5, 12))

    def test_content_wrong_is_withheld_and_kept(self):
        self.install("NOT REAL")
        for v in self.both():
            self.assertEqual(v["result"], "content wrong", v)
            self.assertNotIn("payload_file", v)
            self.assertNotIn("sha256", v)
            self.assertIn("never sent on", v["withheld"]["why"])
        self.assertTrue((self.d / "cap.appc.1.bin").exists())
        self.assertTrue((self.d / "cap.m110d.1.bin").exists())

    def test_weak_evidence_is_unverified(self):
        self.install("NOT VERIFIABLE")
        for v in self.both():
            self.assertEqual(v["result"], "UNVERIFIED", v)
            self.assertIn("payload_file", v)

    def test_a_missing_helper_is_unverified(self):
        for v in self.both():
            self.assertEqual(v["result"], "UNVERIFIED", v)
            self.assertIn("not installed", v["why"])
            self.assertIn("payload_file", v)

    def test_a_crashing_helper_is_unverified(self):
        self.install("real")
        (self.d / "reencode_serial.py").write_text("raise SystemExit(2)\n")
        for v in self.both():
            self.assertEqual(v["result"], "UNVERIFIED", v)
            self.assertIn(content_check.CHECK_FAILED, v["why"])


@unittest.skipUnless(os.environ.get("M110D_BIN") and os.environ.get("APPC_BIN"), "no built modem programs")
class RealPrograms(unittest.TestCase):
    def capture(self, d, args):
        """An 8 kHz capture of one transmission, with noise 40 dB down and silence around it."""
        tx = d / "tx.wav"
        subprocess.run([*args, str(tx)], check=True, capture_output=True)
        sr, x = wavfile.read(tx)
        y = np.concatenate([np.zeros(4000), resample_poly(x.astype(float), 8000, sr), np.zeros(16000)])
        y += np.random.default_rng(1).standard_normal(len(y)) * np.std(x) / 100
        wav = d / "20261101T000000Z.wav"
        wavfile.write(wav, 8000, np.round(y).astype("<i2"))
        return wav

    def run_verdict(self, args):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            payload = np.random.default_rng(2).integers(0, 256, 120, dtype=np.uint8).tobytes()
            (d / "in.bin").write_bytes(payload)
            wav = self.capture(d, args(d / "in.bin"))
            out = mv.verdict(wav, m110a=str(d / "absent"), m110d=str(Path(os.environ["M110D_BIN"]) / "m110d_rx"),
                             appc=str(Path(os.environ["APPC_BIN"]) / "appc_rx"))
            got = [v for v in out["verdicts"] if v["success"]]
            self.assertEqual(len(got), 1, out)
            v, = got
            self.assertEqual(v["result"], "real", v)
            self.assertEqual((d / v["payload_file"]).read_bytes(), payload)

    def test_110d(self):
        tx = str(Path(os.environ["M110D_BIN"]) / "m110d_tx")
        self.run_verdict(lambda b: [tx, "--wid", "6", "--interleaver", "short", "--in", str(b), "--rate", "9600", "-o"])

    def test_appc(self):
        tx = str(Path(os.environ["APPC_BIN"]) / "appc_tx")
        self.run_verdict(lambda b: [tx, "--mode", "3200S", "--in", str(b), "--out"])


if __name__ == "__main__":
    unittest.main()
