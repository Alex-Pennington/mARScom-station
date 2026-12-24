# SPDX-License-Identifier: GPL-3.0-or-later
"""Opt in to real paired fixtures with BIGBRAIN_BIN. No radio, store or service needed."""
import hashlib
import json
import os
import shlex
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
        self.stub("appc_rx", """echo '{"type":"summary","bursts":0,"clean":0}'""")

    def stub(self, name, script):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o700)

    def serial(self, verdict):
        """A stand-in reencode_serial.py that reports verdict on the bytes it was given."""
        (self.bin / "reencode_serial.py").write_text(f"""import hashlib, json, sys
data = open(sys.argv[sys.argv.index("--bytes") + 1], "rb").read()
print(json.dumps(dict(verdict={verdict!r}, why="stand-in", blocks=[], exit=0, report_bytes=len(data),
                      report_sha256_prefix=hashlib.sha256(data).hexdigest()[:12])))
""")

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
            ("sample-edge", dict(lost=[[.000375, .357625]]), 0),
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

    def test_wave_container_and_frame_count(self):
        original = self.audio.read_bytes()
        for pos, width, value in ((4, 4, 0), (34, 2, 12), (32, 2, 1), (28, 4, 8000),
                                  (40, 4, 15999), (40, 4, 0), (40, 4, 16002)):
            changed = bytearray(original)
            changed[pos:pos + width] = value.to_bytes(width, "little")
            self.audio.write_bytes(changed)
            with self.subTest(pos=pos, value=value), self.assertRaises(RuntimeError):
                self.run_one()
        self.audio.write_bytes(original)
        for fields in (dict(frames=False), dict(frames=-1), dict(frames=7999), dict(seconds=1.01),
                       dict(frames=8001, seconds=1)):
            with self.subTest(fields=fields), self.assertRaises((ValueError, RuntimeError)):
                self.run_one(**fields)
        self.audio.write_bytes(b"")
        with self.assertRaises(ValueError):
            self.run_one(frames=1)
        self.assertFalse(list(self.out.iterdir()))
        self.audio.write_bytes(original)
        self.assertEqual(self.run_one(frames=8000, seconds=1)["context"]["source_frames"], 8000)

    def test_flac_must_decode_the_committed_recording(self):
        self.audio = self.home / "bench.flac"
        x = np.random.default_rng(3).integers(-8000, 8000, 144000, dtype="<i2")
        w = gale_flac.FlacWriter(str(self.audio), 48000, 1)
        try:
            w.write(x.tobytes())
        finally:
            w.close()
        original = self.audio.read_bytes()
        # Recompute the file digest after every change, just like a copy of
        # a recording truncated before the source owner marked it closed.
        for fraction in (.9, .01):
            self.audio.write_bytes(original[:int(fraction * len(original))])
            for fields in (dict(frames=len(x)), {}):
                with self.subTest(fraction=fraction, fields=fields), self.assertRaises(RuntimeError):
                    self.run_one(**fields)
        damaged = bytearray(original)
        damaged[26] ^= 1
        self.audio.write_bytes(damaged)
        with self.assertRaises(RuntimeError):
            self.run_one()
        self.audio.write_bytes(original)
        with self.assertRaises(RuntimeError):
            self.run_one(frames=len(x) - 1)
        self.assertFalse(list(self.out.iterdir()))
        self.assertEqual(self.run_one(frames=len(x))["samples_8k"], 24000)

    def test_event_partition_uses_utc(self):
        live = dict(src="live", event="decoded", stream="r1:live", eom=True,
                    sample_utc="2026-12-01T23:01:01Z", waveform="110A", payload_sha256="a"*64, bytes=1)
        (self.home / "rx-20261201.jsonl").write_text(json.dumps(live) + "\n")
        side = self.side(start_utc="2026-12-02T00:01:00+01:00", end_utc="2026-12-02T00:02:00+01:00")
        same = self.side(start_utc="2026-12-01T23:01:00Z", end_utc="2026-12-01T23:02:00Z")
        job = bb.plan(self.audio, side, "bench", self.bin, self.home)
        self.assertEqual(job, bb.plan(self.audio, same, "bench", self.bin, self.home))
        self.assertEqual(job[2]["live"][0]["sample_utc"], live["sample_utc"])
        row = job[2]["live"][0]
        stale = [dict(row, sample_utc=t) for t in ("2020-12-01T23:01:01Z", same["end_utc"])]
        context = bb.context_for(dict(side, fallback_live=stale + [row]), self.home)
        self.assertEqual(context["live"], [row])
        v = dict(waveform=row["waveform"], mode=row["mode"], sha256=row["sha256"], payload_bytes=1)
        wrong = dict(row, bytes=999)
        self.assertEqual(bb.join_live([v], [wrong, row]), [wrong])
        self.assertEqual(v["live"], row)
        for bad in ("?", "2026-12-01T23:02:00", "2026-12-01T23:00:59Z", "2026-12-02T23:01:01Z"):
            with self.subTest(end=bad), self.assertRaises(ValueError):
                bb.plan(self.audio, dict(side, end_utc=bad), "bench", self.bin, self.home)

    def test_appc_counts_before_piece_selection(self):
        payload = self.home / "received.bin"
        payload.write_bytes(b"abc")
        good = dict(type="burst", clean=True, eom=True, bytes=3, payload_file=str(payload), start_s=.8, end_s=1.)
        summary = dict(type="summary", bursts=1, clean=1)

        def run(burst, counts, until=None):
            log = "\n".join(json.dumps(x) for x in [burst, counts] if x is not None)
            return bb.rx.appc_lines(log, self.home, 0., [], until=until, require_summary=True)

        self.assertEqual(run(good, summary)[0][0]["_data"], b"abc")
        self.assertEqual(run(good, summary, .5)[0], [])
        for change in (dict(bytes="999"), dict(bytes=2), dict(bytes=True), dict(clean=1),
                       dict(eom=False), dict(payload_file=""), dict(bytes=None)):
            burst = dict(good, **change)
            if burst["bytes"] is None:
                del burst["bytes"]
            for until in (None, .5):
                with self.subTest(change=change, until=until), self.assertRaises(ValueError):
                    run(burst, summary, until)
        for counts in (dict(summary, clean=0), dict(summary, clean=True), dict(summary, bursts=2),
                       dict(type="summary", bursts=1)):
            with self.subTest(counts=counts), self.assertRaises(ValueError):
                run(good, counts, .5)
        with self.assertRaises(ValueError):
            run(None, dict(summary, bursts=0, clean=2))

    def test_a_report_counts_and_checker_evidence(self):
        msg = dict(start_s=.1, success=1, hex="ab", bytes=1)
        good = "m110a_rx: 1 preamble(s) found, 1 decoded with success\n"
        bb.rx.check_110a_report(good, [msg])
        bb.rx.check_110a_report(good.replace("1 preamble", "2 preamble"), [msg])
        bb.rx.check_110a_report(good.replace("1 decoded", "0 decoded"), [])
        for bad in (good.replace("1 preamble", "0 preamble"), good.replace("1 decoded", "0 decoded")):
            with self.assertRaises(ValueError):
                bb.rx.check_110a_report(bad, [msg])
        for change in (dict(success=True), dict(bytes=True), dict(bytes=2)):
            with self.assertRaises(ValueError):
                bb.rx.check_110a_report(good, [dict(msg, **change)])
        self.stub("m110a_rx", """echo 'msg=1 start_s=0.1 end_s=0.8 mode=600S success=1 bytes=2 eom=1'
echo '  hex=abcd'
echo 'm110a_rx: 1 preamble(s) found, 1 decoded with success' >&2""")
        for text in ("", "garbage", "cut.wav: 600S start 0.1 s success=0 bytes=2 sha256 1: not checked (short)"):
            (self.bin / "reencode_check.py").write_text("print(" + repr(text) + ")\n")
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "check failed"):
                self.run_one()
        self.assertFalse(list(self.out.iterdir()))

    def test_d_cut_is_incomplete_and_loss_is_reported(self):
        fields = dict(message=1, acquired=1, wid=3, wid_checksum="ok", dcd=1, interleaver="short",
                      payload="decoded", eom=1, bytes=3, text="abc", stream_start_s=.4, stream_end_s=.8)

        def report(**changes):
            lines = "".join(f"{k}={v}\n" for k, v in dict(fields, **changes).items())
            self.stub("m110d_rx", "printf '%s\\n' " + shlex.quote(lines))

        for bad in (dict(stream_note="cut", eom=0), dict(stream_note="cut"), dict(bytes=2)):
            report(**bad)
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Appendix D"):
                self.run_one()
        self.assertFalse(list(self.out.iterdir()))
        report()
        self.serial("real")
        result = self.run_one(lost=[[.6, .001]])
        self.assertIn("overrun", result["verdicts"][0]["why"])
        self.assertEqual(result["profile"]["flags"]["m110d-max-message-s"], 610)
        self.assertIn("m110d_rx --stream --phase-retry --max-message 610", result["profile"]["passes"])
        self.assertNotIn("overrun", self.run_one("edge", lost=[[.8, .001]])["verdicts"][0]["why"])

    @unittest.skipUnless(os.environ.get("BIGBRAIN_BIN"), "requires real 600S fixture tools")
    def test_nested_receiver_failure_after_successful_output(self):
        real = Path(os.environ["BIGBRAIN_BIN"]).resolve()
        payload = self.home / "in.bin"
        payload.write_bytes(b"MODEM REPLAY BENCH 123 ABCDEFGHIJKL 0123456789")
        subprocess.run([real / "modem_tx_wav", "--mode", "600S", "--lead", ".4", "--tail", ".6",
                        payload, self.audio], capture_output=True, check=True, timeout=30)
        sr, x = wavfile.read(self.audio)
        if sr == 48000:
            x = np.clip(np.round(resample_poly(x.astype(float), 1, 6)), -32768, 32767).astype("<i2")
            wavfile.write(self.audio, 8000, x)
        for name in bb.PROGRAMS:
            if name != "m110a_rx":
                (self.bin / name).unlink()
                (self.bin / name).symlink_to(real / name)
        flag = self.home / "nested.exit"
        self.stub("m110a_rx", f"""{shlex.quote(str(real / 'm110a_rx'))} "$@"
rc=$?
case " $* " in
  *" --dump-audio "*) echo "$rc" > {shlex.quote(str(flag))}; exit 2;;
  *) exit "$rc";;
esac""")
        with self.assertRaisesRegex(ValueError, "check failed"):
            self.run_one()
        self.assertEqual(flag.read_text().strip(), "0")
        self.assertFalse(list(self.out.iterdir()))

        # The second acquisition lacks a full decode window. Its preamble
        # may count in AUTO's summary without any corresponding msg= row.
        trailing = np.concatenate((x, np.zeros(8000, dtype="<i2"), x[:5200]))
        wavfile.write(self.audio, 8000, trailing)
        self.bin = real
        completed = self.run_one()
        self.assertEqual(completed["passes"]["m110a"], 1)
        good, = [v for v in completed["verdicts"] if v["waveform"] == "110A" and v["success"]]
        self.assertEqual(good["result"], "real")
        self.assertEqual((self.out / "bundle" / good["payload_file"]).read_bytes(), payload.read_bytes())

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

    def test_content_check_programs_are_required_and_digested(self):
        first = bb.plan(self.audio, self.side(), "bench", self.bin)[0]["profile_sha256"]
        for name in ("reencode_serial.py", "m110d_tx", "appc_tx"):
            program = self.bin / name
            original = program.read_text() if program.exists() else None
            self.stub(name, "# another build")
            with self.subTest(name=name):
                self.assertNotEqual(bb.plan(self.audio, self.side(), "bench", self.bin)[0]["profile_sha256"], first)
                program.unlink()
                with self.assertRaisesRegex(ValueError, name):
                    self.run_one()
            if original is None:
                self.stub(name, "exit 0")
            else:
                program.write_text(original)
                program.chmod(0o700)

    def test_d_and_c_payloads_need_a_finished_content_check(self):
        good = dict(verdict="content ok", exit=0, report_bytes=3, report_sha256_prefix="ba7816bf8f01")
        row = dict(payload_file="x.bin", payload_bytes=3, payload_sha256="ba7816bf8f01cfea", received=True,
                   clean=True, eom=True)

        def results(waveform, content):
            burst = dict(row) if content is None else dict(row, content=content)
            res = {"m110a": dict(checks_failed=0, messages=[]),
                   "m110d": dict(exit=0, max_message_s=bb.rx.M110D_OFFLINE_MAX_S, cuts=0, messages=[]),
                   "appc": dict(ok=True, bursts=[]), "ale": {t: dict(exit=0, types={}) for t in ("hard", "soft")}}
            res[waveform]["messages" if waveform == "m110d" else "bursts"].append(burst)
            return res

        for waveform in ("m110d", "appc"):
            for verdict in ("content ok", "content wrong", "content not verifiable"):
                with self.subTest(waveform=waveform, verdict=verdict):
                    bb.check_passes(results(waveform, dict(good, verdict=verdict)))
            for why, bad in (("missing", None),
                             ("not checked", dict(verdict="not checked", why="re-encode check not installed")),
                             ("failed", dict(good, why="check failed: the check exited 2")),
                             ("verdict", dict(good, verdict="content ok on a prefix")),
                             ("exit", dict(good, exit=1)), ("no exit", {k: v for k, v in good.items() if k != "exit"}),
                             ("short", dict(good, report_bytes=2)),
                             ("digest", dict(good, report_sha256_prefix="0" * 12)),
                             ("prefix", dict(good, report_sha256_prefix="ba78"))):
                with self.subTest(waveform=waveform, why=why), self.assertRaisesRegex(ValueError, "content check"):
                    bb.check_passes(results(waveform, bad))

    def test_d_and_c_verdicts_reach_the_bundle(self):
        fields = dict(message=1, acquired=1, wid=3, wid_checksum="ok", dcd=1, interleaver="short",
                      payload="decoded", eom=1, bytes=3, text="abc", stream_start_s=.4, stream_end_s=.8)
        d = "printf '%s\\n' " + shlex.quote("".join(f"{k}={v}\n" for k, v in fields.items()))
        c = """printf abc > "$2/1.bin"
echo '{"type":"burst","mode":"3200S","clean":true,"eom":true,"bytes":3,"start_s":0.4,"end_s":0.8,"payload_file":"'"$2"'/1.bin"}'
echo '{"type":"summary","bursts":1,"clean":1}'"""
        quiet_c = """echo '{"type":"summary","bursts":0,"clean":0}'"""
        for waveform, scripts in (("110D", (d, quiet_c)), ("110B-AppC", ("exit 0", c))):
            self.stub("m110d_rx", scripts[0])
            self.stub("appc_rx", scripts[1])
            for said, result in (("real", "real"), ("NOT VERIFIABLE", "UNVERIFIED"), ("NOT REAL", "content wrong")):
                with self.subTest(waveform=waveform, said=said):
                    self.serial(said)
                    name = waveform + said
                    bundle = self.run_one(name)
                    verdict, = bundle["verdicts"]
                    self.assertEqual((verdict["waveform"], verdict["result"]), (waveform, result))
                    kept = [a for a in bundle["artifacts"] if a["file"].endswith(".bin")]
                    if result == "content wrong":
                        self.assertIn("withheld", verdict)
                        self.assertEqual((kept, bundle["outcome"]), ([], "no-decodes"))
                    else:
                        self.assertEqual((len(kept), bundle["outcome"]), (1, "decoded"))
            (self.bin / "reencode_serial.py").write_text("raise SystemExit(2)\n")
            with self.subTest(waveform=waveform, said="failed"), self.assertRaisesRegex(ValueError, "content check"):
                self.run_one(waveform + "failed")
            self.assertFalse((self.out / (waveform + "failed")).exists())

    def qualification(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "verification"))
        import qualify_bigbrain
        return qualify_bigbrain

    def test_qualification_rejects_unrepeatable_or_unequal_runs(self):
        judge = self.qualification().judge
        run = dict(outcome="decoded", payloads=["a" * 64], ale_words=dict(hard=["5266d4"], soft=["5266d4"]),
                   live_only=[], pcm_wav_sha256="b" * 64, result_sha256="c" * 64)
        want = dict(outcome="decoded", payloads=["a" * 64], ale_words=["5266d4"], live_only=[])
        wav = dict(run, result_sha256="d" * 64)
        good = dict(flac=[run, run], wav=[wav, wav])
        self.assertEqual(judge(want, good), [])
        for why, bad in (
                ("repeat", dict(good, flac=[run, dict(run, result_sha256="e" * 64)])),
                ("once", dict(good, flac=[run])),
                ("missing format", dict(flac=[run, run])),
                ("formats", dict(good, wav=[dict(wav, pcm_wav_sha256="f" * 64)] * 2))):
            with self.subTest(why=why):
                self.assertTrue(judge(want, bad))
        for field, value in (("outcome", "no-decodes"), ("payloads", []), ("live_only", [{}]),
                             ("ale_words", dict(hard=["5266d4"], soft=[]))):
            changed = {tag: [dict(r, **{field: value}) for r in runs] for tag, runs in good.items()}
            with self.subTest(field=field):
                self.assertTrue(judge(want, changed))
        for results, fails in ((["UNVERIFIED"], False), (["content wrong"], False), (["real"], True), ([], True)):
            limit = {tag: [dict(r, results=results) for r in runs] for tag, runs in good.items()}
            with self.subTest(never=results):
                self.assertEqual(bool(judge(dict(never="real"), limit)), fails)
        refused = dict(flac=[dict(error="TimeoutError")] * 2, wav=[dict(error="TimeoutError")] * 2)
        self.assertEqual(judge(dict(error="TimeoutError"), refused), [])
        self.assertTrue(judge(dict(error="ValueError"), refused))
        self.assertTrue(judge(dict(error="TimeoutError"), good))

    def test_qualification_names_differences_between_architectures(self):
        compare = self.qualification().compare_reports
        run = dict(outcome="decoded", payloads=["a" * 64], ale_words=dict(hard=[], soft=[]), pcm_wav_sha256="b" * 64)

        def report(arch, **change):
            return dict(architecture=arch, profile=dict(sha256=arch), station_commit="1", modem_commit="2",
                        link_commit="3", cases=dict(one=dict(inputs=dict(wav="c"), runs=dict(wav=[dict(run, **change)]))))

        same = compare(report("x86_64"), report("aarch64"))
        self.assertEqual((same["decoded_differences"], same["other_differences"]), ([], []))
        self.assertEqual(same["profile_sha256"], dict(x86_64="x86_64", aarch64="aarch64"))
        self.assertTrue(compare(report("x86_64"), report("aarch64", payloads=[]))["decoded_differences"])
        other = compare(report("x86_64"), report("aarch64", pcm_wav_sha256="d" * 64))
        self.assertEqual(other["decoded_differences"], [])
        self.assertTrue(other["other_differences"])
        missing = report("aarch64")
        missing["cases"] = {}
        self.assertTrue(compare(report("x86_64"), missing)["decoded_differences"])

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
                self.assertEqual(good[0]["result"], "real")
                for a in result["artifacts"]:
                    self.assertEqual(bb.rx.sha256_file(dest / a["file"]), (a["sha256"], a["bytes"]))
                pair.append((result["pcm_wav_sha256"], result["passes"], result["verdicts"]))
            self.assertEqual(*pair)


if __name__ == "__main__":
    unittest.main()
