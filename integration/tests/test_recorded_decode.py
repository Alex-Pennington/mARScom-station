# SPDX-License-Identifier: GPL-3.0-or-later
"""T1 recorded decode over a bench data store and RTP simulated air."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import numpy as np
from scipy.io import wavfile
from scipy.signal import hilbert, resample_poly

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))
from gale_flac import FlacWriter
from gale_rx import prepare_recorded_decode, recorded_live_evidence
from live_110a import mode_of
from recorded_decode import FORBIDDEN_SCRATCH
from t1_inputs import modem_dir
from rx_events import RxEvents, utc_ms
from test_live_110a import rtp, sr


def port(socktype):
    with socket.socket(socket.AF_INET, socktype) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def live_decode(bench, modem, audio):
    out = bench / "live"
    udp = port(socket.SOCK_DGRAM)
    proc = subprocess.Popen([sys.executable, "-I", ROOT / "tools" / "live_110a.py", "run",
                             "--modem", modem / "m110_lan", "--out-dir", out, "--group", "127.0.0.1",
                             "--port", str(udp), "--modem-port", str(port(socket.SOCK_STREAM))],
                            stdout=subprocess.DEVNULL)
    try:
        time.sleep(1.5)
        started = time.time()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as air:
            for i in range(0, len(audio), 480):
                due = started + i / 48000
                time.sleep(max(0, due - time.time()))
                if proc.poll() is not None:
                    raise RuntimeError("live decoder exited while receiving simulated air")
                timestamp = 1000 + i
                if i % 48000 == 0:
                    air.sendto(sr(17, due, timestamp), ("127.0.0.1", udp + 1))
                chunk = audio[i:i + 480].astype(">i2").tobytes()
                air.sendto(rtp(i // 480, timestamp, chunk, 17), ("127.0.0.1", udp))
        events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
        return started, [row for row in events if row["event"] == "burst" and row["last_flag"]]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


class DecoderExitTest(unittest.TestCase):
    def test_option_refusal_and_runtime_failure_leave_recording_pending(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("RECORDED_DECODE_WORK") or ROOT) as tmp:
            bench = Path(tmp)
            scratch = bench / "scratch"
            scratch.mkdir(mode=0o700)
            store = bench / "radio"
            day = store / "rec" / "2000-01-01"
            day.mkdir(parents=True)
            command = [sys.executable, "-I", ROOT / "tools/recorded_decode.py", "--bin-dir", bench,
                       "--recordings", store, "--scratch", scratch]
            m110a = bench / "m110a_rx"
            m110a.write_text("#!/bin/sh\necho 'm110a_rx: 0 preamble(s) found, 0 decoded with success' >&2\nexit 1\n")
            m110a.chmod(0o700)
            receiver = bench / "m110d_rx"
            receiver.write_text("""#!/bin/sh
if [ "$2" = --phase-retry ]; then
    echo 'unknown --phase-retry' >&2
    echo 'usage details' >&2
    exit 2
fi
""")
            receiver.chmod(0o700)

            def refused(code, reason):
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                errors = [line for line in result.stderr.splitlines() if "ERROR" in line]
                self.assertEqual(len(errors), 1, result.stderr)
                for detail in (str(receiver), f"exit {code}", reason, "scripts/deploy_recorded_decode.sh"):
                    self.assertIn(detail, errors[0])
                self.assertNotIn("usage details", result.stderr)
                self.assertFalse(list((store / "captures").glob("*.json")))
                self.assertEqual(list(scratch.iterdir()), [])

            refused(2, "unknown --phase-retry")  # startup, even with an empty queue
            recording = day / "bench.flac"
            writer = FlacWriter(recording, 48000, 1)
            try:
                writer.write(bytes(2 * 48000 * 2))
            finally:
                writer.close()
            recording.with_suffix(".json").write_text(json.dumps({
                "closed": True, "decode_pending": hashlib.sha256(recording.read_bytes()).hexdigest(),
            }))
            refused(2, "unknown --phase-retry")
            receiver.write_text("""#!/bin/sh
if [ "$(wc -c)" -gt 20000 ]; then
    echo 'stream failed' >&2
    exit 1
fi
""")
            refused(1, "stream failed")
            receiver.write_text("""#!/bin/sh
[ "$*" = "--stream --phase-retry --max-message 610" ] || exit 2
cat >/dev/null
printf 'message=1\nacquired=1\nwid=10\ninterleaver=short\nstream_start_s=0.2\nwid_checksum=ok\ndcd=1\npayload=decoded\neom=1\nbytes=5\ntext=bench\nstream_end_s=1.4\n\n'
""")
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            captures = store / "captures"
            listing = json.loads((captures / "bench.modems.json").read_text())
            verdict, = listing["verdicts"]
            self.assertEqual(verdict["waveform"], "110D")
            self.assertEqual((captures / verdict["payload_file"]).read_bytes(), b"bench")

    def test_other_configured_decoders_are_checked_before_queue_scan(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("RECORDED_DECODE_WORK") or ROOT) as tmp:
            bench = Path(tmp)
            scratch = bench / "scratch"
            scratch.mkdir(mode=0o700)
            store = bench / "radio"
            store.mkdir()
            for name, option in (("ale-rx", "--soft"), ("appc_rx", "--out-dir"), ("m110a_rx", "--format")):
                with self.subTest(program=name):
                    binary = bench / name
                    binary.write_text(f'#!/bin/sh\n[ "$1" = "{option}" ] || exit 0\necho refused >&2\nexit 1\n')
                    binary.chmod(0o700)
                    result = subprocess.run(
                        [sys.executable, "-I", ROOT / "tools/recorded_decode.py", "--bin-dir", bench,
                         "--recordings", store, "--scratch", scratch], capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"ERROR {name} ({binary}) exit 1: refused", result.stderr)
                    binary.unlink()


class RecordedDecodeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = os.environ.get("RECORDED_DECODE_WORK")
        if not parent:
            parent = Path(tempfile.gettempdir()).resolve()
            if any(parent == root or root in parent.parents for root in FORBIDDEN_SCRATCH):
                parent = ROOT / ".t"
                parent.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=parent)
        cls.addClassCleanup(work.cleanup)
        cls.work = Path(work.name)
        targets = ["m110a_rx", "modem_tx_wav", "m110_lan"]
        if os.environ.get("RECORDED_WID10_VECTORS"):
            targets.extend(["m110d_rx", "m110d_chan"])

        # T1's normal stand build lacks m110a_rx and modem_tx_wav.
        override = os.environ.get("RECORDED_DECODE_BIN")
        candidates = [override] if override else [os.environ.get("GALE_MODEM_BIN"), ROOT / "build"]
        for candidate in candidates:
            found = modem_dir(candidate, targets) if candidate else None
            if found and (Path(found) / "reencode_check.py").is_file():
                cls.modem = Path(found).resolve()
                return

        failure = "No recorded decoder could be found or built"
        if override:
            raise AssertionError(f"{failure}: incomplete RECORDED_DECODE_BIN ({override})")
        source = ROOT / "third_party/m110-modem"
        build = cls.work / "modem"
        try:
            from load_guard import guarded_build
            jobs = os.getenv("GALE_JOBS", "2")
            with guarded_build(os.environ, ROOT, " ".join(targets), jobs, unit=True) as cap:
                subprocess.run(["cmake", "-S", source, "-B", build, "-DCMAKE_BUILD_TYPE=Release"],
                               check=True, stdout=subprocess.DEVNULL)
                subprocess.run(["cmake", "--build", build, "--target", *targets, "-j", str(cap)],
                               check=True, stdout=subprocess.DEVNULL)
            cls.modem = build / "bin"
            shutil.copy2(source / "test/rx/reencode_check.py", cls.modem)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise AssertionError(f"{failure}: {exc}") from exc
        if not modem_dir(cls.modem, targets):
            raise AssertionError(f"{failure}: incomplete build in {cls.modem}")

    def test_live_and_recording_merge_and_recording_recovers_a_miss(self):
        modem = self.modem
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            bench = Path(tmp)
            scratch = bench / "scratch"
            scratch.mkdir(mode=0o700)
            terminal = bench / "store"
            store = terminal / "radio"
            directory = store / "rec" / "2000-01-01"
            directory.mkdir(parents=True)
            source = b"ZCZC TEST 0001\r\nRecorded decode fixture %d.\r\nNNNN\r\n"
            payloads = [source % i for i in (1, 2)]
            message, wave = bench / "message.bin", bench / "source.wav"
            clips = [np.zeros(3 * 48000)]
            for payload, offset in zip(payloads, (0, 175)):
                message.write_bytes(payload)
                subprocess.run([modem / "modem_tx_wav", "--mode", "600S", "--lead", "0", "--tail", "0",
                                message, wave], check=True, capture_output=True)
                rate, audio = wavfile.read(wave)
                if offset:
                    audio = (hilbert(audio.astype(float))
                             * np.exp(2j * np.pi * offset * np.arange(len(audio)) / rate)).real
                clip = resample_poly(audio.astype(float), 48000 // rate, 1)
                clips.extend([clip, np.zeros(4 * 48000)])
            pcm = np.clip(np.round(np.concatenate(clips)), -32768, 32767).astype("<i2")
            message.unlink()
            wave.unlink()
            started, live = live_decode(bench, modem, pcm)
            digests = [hashlib.sha256(payload).hexdigest() for payload in payloads]
            self.assertEqual([row["sha256"] for row in live], [digests[0]])
            fallback = bench / "station-private" / "modem-rx"
            writer = RxEvents(store=str(bench / "unmounted"), fallback=str(fallback))
            try:
                for row in live:
                    row.update(waveform="110A", mode=mode_of(row["rate"], row["bf"])[0])
                    writer.emit(**recorded_live_evidence("bench", row, row["bytes"], row["sha256"]))
            finally:
                writer.close()
            recording = directory / "bench.flac"
            flac = FlacWriter(recording, 48000, 1)
            try:
                flac.write(pcm.tobytes())
            finally:
                flac.close()
            digest = hashlib.sha256(recording.read_bytes()).hexdigest()
            prepare_recorded_decode(str(recording.with_suffix("")), {
                "closed": True, "radio": "bench", "start_utc": utc_ms(started),
                "end_utc": utc_ms(started + len(pcm) / 48000),
            }, fallback)
            self.assertFalse((terminal / "modem-rx").exists())
            # Exercise the single-CPU worker explicitly since the default changed in 593983b5.
            program = [sys.executable, "-I", ROOT / "tools" / "recorded_decode.py", "--bin-dir", modem, "--cpus", "1"]
            command = [*program, "--recordings", store, "--scratch", scratch]
            with subprocess.Popen(command, stderr=subprocess.PIPE, text=True) as worker:
                try:
                    deadline = time.monotonic() + 15
                    while not any(scratch.glob("decode-*/decode.wav")):
                        self.assertIsNone(worker.poll(), "worker exited before opening its scratch WAV")
                        self.assertLess(time.monotonic(), deadline, "worker did not open its scratch WAV")
                        time.sleep(0.01)
                    self.assertEqual(os.getpriority(os.PRIO_PROCESS, worker.pid), 19)
                    self.assertEqual(len(os.sched_getaffinity(worker.pid)), 1)
                    other_scratch = bench / "other-scratch"
                    other_scratch.mkdir(mode=0o700)
                    other_store = terminal / "other-radio"
                    other_store.mkdir()
                    # Another store's worker runs beside it, each store's queue on its own CPU (Alex, 2026-12-11:
                    # "Parallel, more cores"); a second worker on the same store is still refused.
                    concurrent = subprocess.run(
                        [*program, "--recordings", other_store, "--scratch", other_scratch],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(concurrent.returncode, 0, concurrent.stderr)
                    self.assertNotIn("another recorded-decode worker is running", concurrent.stderr)
                    same = subprocess.run(
                        [*program, "--recordings", store, "--scratch", other_scratch],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(same.returncode, 1, same.stderr)
                    self.assertIn("another recorded-decode worker is running", same.stderr)
                    self.assertEqual(list(other_scratch.iterdir()), [])
                    worker.terminate()
                    _, error = worker.communicate(timeout=10)
                    self.assertEqual(worker.returncode, 1, error)
                    self.assertIn("Worker stopped (InterruptedError)", error)
                finally:
                    if worker.poll() is None:
                        worker.kill()
            self.assertEqual(list(scratch.iterdir()), [])
            self.assertEqual(list((store / "captures").glob("*.modems.json")), [])
            for _ in range(2):
                result = subprocess.run(command, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(list(scratch.iterdir()), [])
            listings = list((store / "captures").glob("*.modems.json"))
            self.assertEqual(len(listings), 1)
            listing = json.loads(listings[0].read_text())
            self.assertEqual(listing["recording_sha256"], digest)
            self.assertEqual(listing["live_only"], [])
            verdicts = [row for row in listing["verdicts"] if row.get("payload_file")]
            self.assertEqual([row["sha256"] for row in verdicts], digests)
            self.assertEqual([row["sources"] for row in verdicts], [["recording", "live"], ["recording"]])
            self.assertEqual([(listings[0].parent / row["payload_file"]).read_bytes() for row in verdicts], payloads)
            self.assertEqual(hashlib.sha256(recording.read_bytes()).hexdigest(), digest)
            self.assertEqual([row["result"] for row in verdicts], ["real", "real"])
            corrupted = directory / "wrong-hash.flac"
            corrupted.write_bytes(recording.read_bytes())
            corrupted.with_suffix(".json").write_text(json.dumps({"closed": True, "decode_pending": "0" * 64}))
            unreadable = directory / "invalid-audio.flac"
            invalid_audio = b"not a FLAC stream"
            unreadable.write_bytes(invalid_audio)
            unreadable.with_suffix(".json").write_text(json.dumps({
                "closed": True, "decode_pending": hashlib.sha256(invalid_audio).hexdigest(),
            }))
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("Recording deferred (ValueError)", result.stderr)
            self.assertIn("Recording decoder failed", result.stderr)
            self.assertEqual(list((store / "captures").glob("*.modems.json")), listings)
            self.assertEqual(list(scratch.iterdir()), [])

    @unittest.skipUnless(os.environ.get("RECORDED_WID10_VECTORS"), "needs the independent 110D vectors")
    def test_wid10_phase_retry_recovers_the_recorded_payload(self):
        sys.path.insert(0, str(ROOT / "third_party/m110-modem/test/110d"))
        from score import parse_readme, unescape

        vectors = Path(os.environ["RECORDED_WID10_VECTORS"])
        fixture = next(row for row in parse_readme(vectors / "README.md") if row["num"] == 41)
        modem = self.modem
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            bench = Path(tmp)
            scratch = bench / "scratch"
            scratch.mkdir(mode=0o700)
            store = bench / "store"
            rec = store / "rec" / "2000-01-01"
            rec.mkdir(parents=True)
            # Table D-LXIV Poor and the two D.6.4 Doppler directions.
            cases = ((31, 0, 12), (31, 0, 22), (30, 75, 12), (30, 75, 22), (30, -75, 22))
            for index, (snr, offset, seed) in enumerate(cases):
                wav = bench / "impaired.wav"
                subprocess.run([modem / "m110d_chan", "--preset", "poor", "--snr", str(snr),
                                "--foff", str(offset), "--seed", str(seed), vectors / fixture["file"], wav],
                               check=True, capture_output=True, timeout=60)
                if snr == 31 and offset == 0:
                    with wav.open("rb") as stream:
                        live = subprocess.run([modem / "m110d_rx", "--stream"], stdin=stream,
                                              check=True, capture_output=True, text=True, timeout=60)
                    payloads = [unescape(line[5:]) for line in live.stdout.splitlines()
                                if line.startswith("text=")]
                    self.assertIn(fixture["text"], payloads, f"live seed {seed}")
                rate, audio = wavfile.read(wav)
                flac = rec / f"fixture-{index}.flac"
                writer = FlacWriter(flac, rate, 1)
                try:
                    writer.write(audio.astype("<i2", copy=False).tobytes())
                finally:
                    writer.close()
                flac.with_suffix(".json").write_text(json.dumps({"closed": True, "radio": "bench",
                    "decode_pending": hashlib.sha256(flac.read_bytes()).hexdigest()}))
            subprocess.run([sys.executable, "-I", ROOT / "tools/recorded_decode.py", "--recordings", store,
                            "--scratch", scratch, "--bin-dir", modem], check=True, timeout=60)
            captures = store / "captures"
            for listing in sorted(captures.glob("*.modems.json")):
                result = json.loads(listing.read_text())
                payloads = [(captures / v["payload_file"]).read_bytes() for v in result["verdicts"]
                            if v["waveform"] == "110D" and v.get("payload_file")]
                self.assertIn(fixture["text"].encode(), payloads, listing.name)
            self.assertEqual(len(list(captures.glob("*.modems.json"))), len(cases))
            self.assertEqual(list(scratch.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
