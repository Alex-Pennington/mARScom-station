# SPDX-License-Identifier: GPL-3.0-or-later
"""Scanner and recorder regression. Set M110D_BIN to exercise real offline TX/RX."""
import hashlib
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
import gale_flac
import gale_rx as rx
import modem_verdict as mv


def report(n, data=b' "a=\\\x00" ', **changes):
    escaped = "".join(chr(b) if 32 <= b < 127 and b != 92 else "\\x%02x" % b for b in data)
    fields = dict(message=n, acquired=1, wid_checksum="ok", dcd=1, wid=3, interleaver="short",
                  payload="decoded", eom=1, bytes=len(data), text=escaped, freq_offset_hz=-2.5,
                  stream_start_s=n, stream_end_s=n + 0.5, eq_snr_db=19.5)
    fields.update(changes)
    return "".join(f"{k}={v}\n" for k, v in fields.items()) + "\n"


class Reports(unittest.TestCase):
    def test_legacy_unescape_import_is_still_available(self):
        # The assembled live-110d regression imports this helper from gale_rx.
        self.assertEqual(rx.unescape_110d(r"\x00A\xff\\xzz"), b"\x00A\xff\\\\xzz")

    def test_preserve_binary_whitespace_and_delimiters(self):
        data = bytes(range(256)) + b'"\\xFF"  '
        a, b = rx.m110d_reports(report(1, data) + report(2))
        v, = mv.verdicts_110d(a, 15, 12)
        self.assertEqual(v["_payload"][0], data)
        self.assertEqual((v["start_s"], v["end_s"], v["offset_hz"], v["quality_db"]), (1, 1.5, 12.5, 19.5))
        self.assertEqual(rx.m110d_payload(b), (b' "a=\\\x00" ', None))

    def test_invalid_burst_does_not_poison_next(self):
        for change in (dict(eom=0), dict(wid_checksum="bad"), dict(dcd=0), dict(payload="skipped"),
                       dict(bytes=3), dict(text=r"\xq0", bytes=4), dict(text="", bytes=0)):
            with self.subTest(change=change):
                a, b = rx.m110d_reports(report(1, **change) + report(2))
                v, = mv.verdicts_110d(a, 0, 10)
                self.assertEqual(v["success"], 0)
                self.assertIsNone(v["_payload"])
                self.assertEqual(mv.verdicts_110d(b, 0, 10)[0]["success"], 1)

    def test_missing_identity_or_bad_timing_never_admits_data(self):
        broken = [report(1).replace(f + "\n", "") for f in
                  ("wid=3", "interleaver=short", "stream_start_s=1")]
        broken.extend(report(1, **fields) for fields in (
            dict(wid=-1), dict(wid=14), dict(interleaver="?"), dict(wid=0, interleaver="ultra-short"),
            dict(stream_start_s=-1), dict(stream_start_s=1.5), dict(stream_end_s=1),
            dict(stream_start_s="inf"), dict(stream_end_s="nan")))
        for first in broken:
            with self.subTest(first=first):
                a, b = rx.m110d_reports(first + report(2))
                self.assertIsNone(rx.m110d_payload(a)[0])
                v, = mv.verdicts_110d(a, 0, 10)
                self.assertEqual(v["success"], 0)
                self.assertIsNone(v["_payload"])
                json.dumps(v, allow_nan=False)
                self.assertEqual(mv.verdicts_110d(b, 0, 10)[0]["success"], 1)

    def test_same_interval_once_but_retransmission_survives(self):
        same = report(2, stream_start_s=1.0, stream_end_s=1.5)
        msgs = rx.m110d_reports(report(1) + same + report(3))
        self.assertEqual([bool(rx.m110d_payload(m)[0]) for m in msgs], [True, False, True])
        self.assertIn("duplicate", rx.m110d_payload(msgs[1])[1])
        msgs = rx.m110d_reports(report(1, eom=0) + same)
        self.assertEqual([bool(rx.m110d_payload(m)[0]) for m in msgs], [False, True])

    def test_process_error_does_not_publish_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "bad.wav"
            wavfile.write(wav, 8000, np.zeros(8000, dtype="<i2"))
            exe = Path(tmp) / "m110d_rx"
            exe.write_text("#!/bin/sh\ncat <<'END'\n" + report(1) + "END\nexit 2\n")
            exe.chmod(0o700)
            out = mv.verdict(wav, "", str(exe), appc="")
            self.assertIn("exited 2", out["m110d"]["error"])
            self.assertEqual(out["verdicts"], [])
            self.assertFalse(list(Path(tmp).glob("*.bin")))

    def test_cut_or_negative_count_cannot_hide_the_next_burst(self):
        import contextlib
        import io
        from unittest.mock import Mock
        raw = report(1, stream_note="cut") + report(2, bytes=-3) + report(3, b"last")
        messages = rx.m110d_reports(raw)
        self.assertIn("cut", rx.m110d_payload(messages[0])[1])
        self.assertIsNone(messages[1]["bytes"])
        verdicts = [mv.verdicts_110d(m, 0, 6)[0] for m in messages]
        self.assertEqual([v["success"] for v in verdicts], [0, 0, 1])
        self.assertEqual(verdicts[2]["_payload"][0], b"last")
        self.assertGreaterEqual(verdicts[1]["bytes"], 0)
        log = Mock(stream_label="test")
        log.emit.side_effect = [ValueError("bad event"), None, None]
        with contextlib.redirect_stderr(io.StringIO()):
            mv.log_events(log, Path("20240101T000000Z.wav"),
                          {"verdicts": verdicts, "programs": {"m110d_rx": "missing"}}, "", "")
        self.assertEqual(log.emit.call_count, 3)
        self.assertEqual(log.emit.call_args.kwargs["event"], "decoded")

    def test_no_partial_or_duplicate_reports(self):
        self.assertEqual(rx.m110d_reports(""), [])
        for bad in (report(1)[:-1], report(1) + report(1), "file=-\nacquired=0\n",
                    report(1).replace("text=", "text=a\ntext="), "message=1\nacquired=1\n\n"):
            with self.assertRaises(ValueError):
                rx.m110d_reports(bad)


@unittest.skipUnless(os.environ.get("M110D_BIN"), "set M110D_BIN to a directory with m110d_tx and m110d_rx")
class Loopback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.bin = Path(os.environ["M110D_BIN"]).resolve()
        (self.work / "m110d_rx").symlink_to(self.bin / "m110d_rx")

    def tx(self, wid, text, *flags):
        p = self.work / "tx.wav"
        subprocess.run([self.bin / "m110d_tx", "--wid", str(wid), "--interleaver", "s", "--rate", "8000",
                        "--lead", ".4", "--tail", ".6", "--text", text, *flags, "-o", p],
                       check=True, capture_output=True, timeout=30)
        return wavfile.read(p)[1]

    def compare(self, name, x, expected, offset=0):
        wav = self.work / (name + ".wav")
        wavfile.write(wav, 8000, mv.shift_audio(x, offset))
        wav.with_suffix(".json").write_text('{"ale_offset_hz": %d}' % offset)
        scan = mv.verdict(wav, "", str(self.bin / "m110d_rx"), appc="")
        self.assertEqual(scan["m110d"]["exit"], 0, scan)
        self.assertNotIn('"text"', wav.with_suffix(".modems.json").read_text())
        flac = self.work / (name + "-radio.flac")
        writer = gale_flac.FlacWriter(flac, 48000, 1)
        try:
            writer.write(np.rint(resample_poly(x.astype(float), 6, 1)).clip(-32768, 32767).astype("<i2").tobytes())
        finally:
            writer.close()
        res = rx._decode(str(flac), str(self.work / "in.wav"), {**rx.DEFAULTS, "bin-dir": str(self.work)})
        for source, bursts in (("scan", scan["verdicts"]), ("radio", rx.recording_bursts(res))):
            with self.subTest(source=source, case=name):
                good = [b for b in bursts if b["success"]]
                self.assertEqual([b["mode"] for b in good], [f"WID{w} short" for w, _ in expected], bursts)
                for b, (_, text) in zip(good, expected):
                    self.assertEqual(b["eom"], 1)
                    self.assertLess(b["start_s"], b["end_s"])
                    self.assertEqual((self.work / b["payload_file"]).read_bytes(), text.encode())
                    if source == "scan":
                        self.assertEqual(b["sha256"], hashlib.sha256(text.encode()).hexdigest())
                for b in bursts:
                    if not b["success"]:
                        self.assertNotIn("payload_file", b)
                if len(good) == 2:
                    self.assertLess(good[0]["end_s"], good[1]["start_s"])

    def test_long_then_short(self):
        # The stream decoder's default 120 seconds cut this WID0 after
        # 1200 bytes. Both offline paths must recover all 1500 and WID7.
        long, short = (0, "A" * 1500), (7, "second")
        data = self.tx(*long)
        self.assertGreater(len(data), 120 * 8000)
        self.compare("long-pair", np.concatenate([data, self.tx(*short)]), [long, short])

    def test_offline(self):
        first, second = (3, "first"), (7, "second")
        a, b = self.tx(*first), self.tx(*second)
        self.compare("pair", np.concatenate([a, b]), [first, second])
        self.compare("silence", np.zeros(16000, dtype="<i2"), [])
        self.compare("single", b, [second])
        self.compare("shift", a, [first], 75)
        faded = (b * np.linspace(1, 0.4, len(b))).astype("<i2")
        self.compare("fade", faded, [second])
        self.compare("short", a[:len(a) // 2], [])
        self.compare("no-eom", self.tx(*second, "--no-eom"), [])


if __name__ == "__main__":
    unittest.main()
