# SPDX-License-Identifier: GPL-3.0-or-later
"""Opt in to real paired fixtures with BIGBRAIN_BIN. No radio, store or service needed."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly

root = Path(sys.argv.pop(1)) if len(sys.argv) > 1 and Path(sys.argv[1]).is_dir() else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "tools"))
import bigbrain as bb
import gale_flac


class Bench(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.out = self.home / "private"
        self.out.mkdir(mode=0o700)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.audio = self.home / "bench.wav"
        wavfile.write(self.audio, 8000, np.zeros(8000, dtype="<i2"))
        for name in bb.PROGRAMS:
            self.stub(name, "exit 0")
        self.stub("m110a_rx", "echo 'm110a_rx: 0 preamble(s) found, 0 decoded with success' >&2\nexit 1")
        self.stub("appc_rx", """echo '{"type":"summary","bursts":0}'""")

    def stub(self, name, script):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o700)

    def side(self, path=None, **extra):
        return {**dict(closed=True, radio="r1", start_utc="2026-12-01T01:02:03Z",
                       decode_pending=bb.rx.sha256_file(path or self.audio)[0]), **extra}

    def run_one(self, name="bundle", **extra):
        return bb.replay(self.audio, self.side(**extra), "bench", self.bin, self.out / name)

    def test_empty_and_silence_and_replay(self):
        old = self.audio.with_suffix(".modems.json")
        old.write_text('{"profile":"wide-110a-v1"}')
        silent = self.run_one()
        self.assertEqual(silent["outcome"], "no-decodes")
        self.assertEqual(silent["passes"], dict(m110a=0, m110d=0, appc=0, hard=0, soft=0))
        self.assertTrue(silent["archive_only"])
        with self.assertRaises(FileExistsError):
            self.run_one()
        self.assertEqual(old.read_text(), '{"profile":"wide-110a-v1"}')
        self.assertEqual(self.run_one("again"), silent)
        self.audio.write_bytes(b"")
        empty = self.run_one("empty")
        self.assertEqual((empty["outcome"], empty["passes"], empty["artifacts"]), ("empty-audio", {}, []))
        wavfile.write(self.audio, 8000, np.zeros(0, dtype="<i2"))
        self.assertEqual(self.run_one("zero-frames")["outcome"], "empty-audio")

    def test_input_and_build_identity(self):
        def job(**extra):
            return bb.plan(self.audio, self.side(**extra), "bench", self.bin)[0]
        first = job()
        for other in (job(ale_offset_hz=45), job(radio="other"), job(start_utc="2026-12-01T02:00:00Z")):
            self.assertNotEqual(bb.digest(first), bb.digest(other))
        self.stub("ale-rx", "# changed build\nexit 0")
        self.assertNotEqual(first["profile_sha256"], job()["profile_sha256"])
        for bad in (dict(closed=False), dict(decode_pending="0" * 64), dict(ale_offset_hz=float("inf"))):
            with self.assertRaises(ValueError):
                self.run_one(**bad)
        self.assertFalse(list(self.out.iterdir()))

    def test_closed_scanner_metadata_and_measured_offset(self):
        scanner = self.side(utc_start_unix=1796086923.0, lost=[[0.50, 0.125]], ale_offset_hz=50)
        del scanner["start_utc"]
        x = np.rint(500 * np.cos(np.arange(8000) * 2 * np.pi * 1050 / 8000)).astype("<i2")
        wavfile.write(self.audio, 8000, x)
        scanner["decode_pending"] = bb.rx.sha256_file(self.audio)[0]
        got = bb.replay(self.audio, scanner, "bench", self.bin, self.out / "offset")
        self.assertEqual(got["context"]["overruns"][0]["window_s"], [0.5, 0.625])
        expected = self.home / "expected.wav"
        wavfile.write(expected, 8000, bb.modem_verdict.shift_audio(x, -50))
        self.assertEqual(got["pcm_wav_sha256"], bb.rx.sha256_file(expected)[0])

    def test_ale_loss_looks_back_from_word_end(self):
        # 3136 samples ending at 6000 cover [0.358, 0.750) seconds.
        self.stub("ale-rx", """echo '{"type":"TO","word":"5266d4","sample":6000,"t":0.75}'""")
        for name, side, expected in [
            ("inside", dict(lost=[[0.40, 0.02]]), 1),
            ("before", dict(overruns=[{"s": .34, "window_s": [.34, .358]}]), 0),
            ("after", dict(lost=[[.75, .02]]), 0),
            ("window", dict(overruns=[{"window_s": [.61, .62]}]), 1),
        ]:
            with self.subTest(name=name):
                result = self.run_one(name, **side)
                report = json.loads((self.out / name / "audio.results.json").read_text())
                for tag in ("hard", "soft"):
                    self.assertEqual(result["passes"][tag], 1)
                    self.assertEqual(report["ale"][tag]["words_in_overrun"], expected)

    def test_reject_malformed_gaps_and_partial_ale_words(self):
        for fields in (dict(lost=[[.1, 0]]), dict(lost=[[True, .5]]), dict(overruns=[{}]),
                       dict(overruns=[{"window_s": [.6, .4]}]), dict(overruns=[{"s": -1}])):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.run_one(**fields)
        for entry in ({"type": "TO"}, {"word": "5266d4", "type": "TO", "t": .5, "sample": 6000}):
            self.stub("ale-rx", "echo '" + json.dumps(entry) + "'")
            with self.subTest(entry=entry), self.assertRaises(RuntimeError):
                self.run_one()
        self.assertFalse(list(self.out.iterdir()))

    def test_each_dependency_is_required(self):
        for name in bb.PROGRAMS:
            program = self.bin / name
            program.rename(self.bin / "absent")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                self.run_one()
            (self.bin / "absent").rename(program)
        (self.bin / "m110d_rx").chmod(0o600)
        with self.assertRaisesRegex(ValueError, "m110d_rx"):
            self.run_one()
        self.assertFalse(list(self.out.iterdir()))

    def test_failed_passes_do_not_publish(self):
        self.stub("m110d_rx", 'test "$2" = --phase-retry && exit 2')
        with self.assertRaises(bb.worker.DecoderFailed):
            self.run_one()
        self.stub("m110d_rx", "exit 0")
        for name, script in (("appc_rx", "exit 0"), ("m110a_rx", "exit 0"), ("ale-rx", "echo invalid")):
            path = self.bin / name
            before = path.read_text()
            self.stub(name, script)
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.run_one()
            path.write_text(before)
        self.stub("appc_rx", "exec sleep 15")
        with patch.object(bb.worker, "JOB_SECONDS", 0.25), self.assertRaises(TimeoutError):
            self.run_one()
        self.assertFalse(list(self.out.iterdir()))

    def test_reencode_crash_is_not_an_unverified_success(self):
        self.stub("m110a_rx", """echo 'msg=1 start_s=0.1 end_s=0.8 mode=600S success=1 bytes=2 eom=1'
echo '  hex=abcd'
echo 'm110a_rx: 1 preamble(s) found, 1 decoded with success' >&2""")
        (self.bin / "reencode_check.py").write_text("raise SystemExit(2)")
        with self.assertRaisesRegex(ValueError, "check failed"):
            self.run_one()
        self.assertFalse(list(self.out.iterdir()))

    def test_check_failure_and_bad_audio(self):
        res = {"m110a": {"checks_failed": 1}, "m110d": {}, "appc": {}}
        with self.assertRaisesRegex(ValueError, "check failed"):
            bb.check_passes(res)
        wavfile.write(self.audio, 48000, np.zeros(48000, dtype="<i2"))
        with self.assertRaises(RuntimeError):
            self.run_one()
        self.assertFalse(list(self.out.iterdir()))

    def test_live_same_modes_and_repeats(self):
        for wf, on_disk, on_air in (("110D", "WID7 short", "D7S"), ("110B-AppC", "3200S", "C3200S"),
                                   ("110A", "600S", "600S")):
            same = dict(waveform=wf, sha256="5" * 64)
            obs = [dict(same, mode=on_air, sample_utc=i) for i in (1, 2)]
            obs.append(dict(obs[0], mode="other"))
            rows = [dict(same, mode=on_disk) for _ in range(3)]
            self.assertEqual(bb.join_live(rows, obs), obs[-1:])
            self.assertEqual([r.get("live") for r in rows], [obs[0], obs[1], None])
            self.assertEqual(len(obs), 3)

    @unittest.skipUnless(os.environ.get("BIGBRAIN_BIN"), "requires real offline receivers and fixture renderers")
    def test_equivalent_formats(self):
        self.bin = Path(os.environ["BIGBRAIN_BIN"]).resolve()
        payload = b"MODEM REPLAY BENCH 123 ABCDEFGHIJKL 0123456789"
        data = self.home / "in.bin"
        data.write_bytes(payload)
        for mode, cmd in [
            ("600S", ["modem_tx_wav", "--mode", "600S", "--lead", ".4", "--tail", ".6", data]),
            ("C3200S", ["appc_tx", "--mode", "3200S", "--out-rate", "8000", "--in", data, "--out"]),
            ("D3S", ["m110d_tx", "--wid", "3", "--interleaver", "s", "--rate", "8000", "--lead", ".4",
                     "--tail", ".6", "--text", payload.decode(), "-o"]),
        ]:
            subprocess.run([self.bin / cmd[0], *cmd[1:], self.audio], capture_output=True, check=True, timeout=30)
            rate, x = wavfile.read(self.audio)
            if rate == 8000:
                x = np.clip(np.round(resample_poly(x.astype(float), 6, 1)), -32768, 32767).astype("<i2")
            flac = self.home / (mode + ".flac")
            writer = gale_flac.FlacWriter(flac, 48000, 1)
            try:
                writer.write(x.tobytes())
            finally:
                writer.close()
            bb.rx.to_8k_mono(str(flac), str(self.audio))
            live = dict(waveform={"600S": "110A", "C3200S": "110B-AppC", "D3S": "110D"}[mode],
                        mode=mode, sample_utc="2026-12-01T01:02:03.300Z", sha256=hashlib.sha256(payload).hexdigest(),
                        bytes=len(payload))
            pair = []
            for path in (self.audio, flac):
                side = self.side(path, fallback_live=[live])
                dest = self.out / (mode + path.suffix)
                result = bb.replay(path, side, "bench", self.bin, dest)
                self.assertEqual(result, json.loads((dest / "result.json").read_text()))
                self.assertEqual(result["live_only"], [])
                self.assertEqual(result["outcome"], "decoded")
                good = [v for v in result["verdicts"] if v["success"]]
                self.assertEqual(len(good), 1, good)
                self.assertEqual(good[0]["sources"], ["archive", "live"])
                self.assertEqual((dest / good[0]["payload_file"]).read_bytes(), payload)
                self.assertEqual(good[0]["result"], "real" if mode == "600S" else "UNVERIFIED")
                for a in result["artifacts"]:
                    self.assertEqual(bb.rx.sha256_file(dest / a["file"]), (a["sha256"], a["bytes"]))
                pair.append((result["pcm_wav_sha256"], result["passes"], result["verdicts"]))
            self.assertEqual(*pair)


if __name__ == "__main__":
    unittest.main()
