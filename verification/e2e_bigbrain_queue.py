# SPDX-License-Identifier: GPL-3.0-or-later
"""The #13 worker with its D and C content check, end to end through this queue.

  BIGBRAIN_CHECKOUT  station checkout of the worker; its qualification script renders the fixtures
  BIGBRAIN_RUNTIME   that checkout's assembled runtime
  BIGBRAIN_BIN       receivers, checkers and make_ale_wav
  BIGBRAIN_MEASURE=1 run the 300 s measurements instead (sudo and a disposable machine)

All audio is synthetic. No radio, store or service is opened.
"""
import collections
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bigbrain_queue as bq  # this queue, before anything from the worker checkout

IDENTITY = "9" * 64
MEASURE = os.environ.get("BIGBRAIN_MEASURE") == "1"

# A receiver that decodes for real and then delivers one byte wrong.
WRONG = {
    "m110d_rx": r'''#!/usr/bin/python3 -I
import re, subprocess, sys
p = subprocess.run([sys.argv[0] + ".real", *sys.argv[1:]], capture_output=True)
sys.stdout.buffer.write(re.sub(rb"(?m)^(text=[^A-Za-z]*)([A-Za-z])",
                               lambda m: m[1] + (b"Y" if m[2] == b"X" else b"X"), p.stdout))
sys.stderr.buffer.write(p.stderr)
sys.exit(p.returncode)
''',
    "appc_rx": r'''#!/usr/bin/python3 -I
import pathlib, subprocess, sys
p = subprocess.run([sys.argv[0] + ".real", *sys.argv[1:]])
for f in pathlib.Path(sys.argv[sys.argv.index("--out-dir") + 1]).iterdir():
    data = bytearray(f.read_bytes())
    data[len(data) // 2] ^= 1
    f.write_bytes(data)
sys.exit(p.returncode)
''',
    "appc_rx all bytes": r'''#!/usr/bin/python3 -I
import pathlib, subprocess, sys
p = subprocess.run([sys.argv[0] + ".real", *sys.argv[1:]])
for f in pathlib.Path(sys.argv[sys.argv.index("--out-dir") + 1]).iterdir():
    f.write_bytes(bytes(b ^ 255 for b in f.read_bytes()))
sys.exit(p.returncode)
'''}


def setUpModule():
    global bb, qb, BINS, TOOLS
    if not os.environ.get("BIGBRAIN_CHECKOUT"):
        raise unittest.SkipTest("needs the worker checkout, its runtime and binaries")
    os.umask(0o077)
    TOOLS = Path(os.environ["BIGBRAIN_RUNTIME"]).resolve() / "tools"
    BINS = Path(os.environ["BIGBRAIN_BIN"]).resolve()
    sys.path.insert(0, str(TOOLS))
    import bigbrain
    bb = bigbrain
    script = Path(os.environ["BIGBRAIN_CHECKOUT"]).resolve() / "verification/qualify_bigbrain.py"
    spec = importlib.util.spec_from_file_location("qualify_bigbrain", script)
    qb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qb)


class Controller:
    """A fresh ledger and store approved for the receivers in one directory."""

    def __init__(self, home, bins):
        self.home, self.bins, self.serial = home, bins, 0
        self.spec = bb.profile(bins)
        ledger, self.archive = home / "ledger", home / "store"
        ledger.mkdir(mode=0o700)
        self.archive.mkdir(mode=0o700)
        (self.archive / ".store-id").write_text(IDENTITY + "\n")
        self.q = bq.Queue(ledger, self.archive, IDENTITY, bq.digest(self.spec), create=True)

    def claim(self, path, live, package):
        """Plan, submit, claim and export one closed input."""
        job, spec, context = bb.plan(path, qb.sidecar(bb, path, live), "test", self.bins)
        assert spec == self.spec
        key = self.q.submit(job, context, path, closed=True)
        lease = self.q.claim("bench")
        assert lease.job_id == key
        _job, audio = self.q.export(lease, package)
        return lease, audio

    def command(self, audio, out):
        return [sys.executable, "-IB", TOOLS / "bigbrain.py", audio, "--site", "test", "--bin-dir", self.bins,
                "--out", out]

    def publish(self, case, lease, result):
        """Publish, repeat the acknowledgement, and return what the store holds."""
        receipt = self.q.publish(lease, result)
        stored = self.archive / lease.job_id
        inode = (stored / "result.json").stat().st_ino
        case.assertEqual(self.q.publish(lease, result), receipt)
        case.assertEqual((stored / "result.json").stat().st_ino, inode)
        case.assertEqual(receipt, hashlib.sha256((stored / "result.json").read_bytes()).hexdigest())
        case.assertEqual(self.q.db.execute("SELECT state FROM jobs WHERE id=?", (lease.job_id,)).fetchone()[0],
                         "done")
        return stored, json.loads((stored / "result.json").read_bytes())

    def run(self, case, path, live):
        self.serial += 1
        lease, audio = self.claim(path, live, self.home / f"package{self.serial}")
        attempt = self.home / f"attempt{self.serial}"
        attempt.mkdir(mode=0o700)
        done = subprocess.run(self.command(audio, attempt / "result"), capture_output=True, text=True, timeout=900)
        case.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return self.publish(case, lease, attempt / "result")


def rows(stored):
    """The 110D and Appendix C report rows that carry a content record."""
    path = stored / "audio.results.json"
    if not path.exists():
        return []
    report = json.loads(path.read_bytes())
    return [r for r in report["m110d"]["messages"] + report["appc"]["bursts"] if "content" in r]


@unittest.skipIf(MEASURE or not os.environ.get("BIGBRAIN_CHECKOUT"), "end-to-end cases")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        fixtures = self.home / "fixtures"
        fixtures.mkdir(mode=0o700)
        self.made = qb.fixtures(bb, BINS, fixtures)

    def test_each_fixture_in_both_formats(self):
        controller = Controller(self.home, BINS)
        self.addCleanup(controller.q.close)
        for name, (flac, wav, want, live) in self.made.items():
            for path in (flac, wav):
                with self.subTest(case=name, format=path.suffix):
                    began = time.monotonic()
                    stored, result = controller.run(self, path, live)
                    good = [v for v in result["verdicts"] if v["success"]]
                    self.assertEqual(result["outcome"], want["outcome"])
                    self.assertEqual(sorted(hashlib.sha256((stored / v["payload_file"]).read_bytes()).hexdigest()
                                            for v in good), want["payloads"])
                    self.assertEqual([v["result"] for v in good], ["real"] * len(want["payloads"]))
                    if "passes" in want:
                        self.assertEqual(result["passes"], want["passes"])
                    if "live_only" in want:
                        self.assertEqual(len(result["live_only"]), len(want["live_only"]))
                    for tag in ("hard", "soft"):
                        log = stored / f"audio.ale-{tag}.jsonl"
                        words = [json.loads(x)["word"].lower() for x in log.read_text().splitlines()] \
                            if log.exists() else []
                        self.assertLessEqual(set(want.get("ale_words", ())), set(words))
                    print(f"CASE {name} {path.suffix[1:]} {time.monotonic() - began:.1f}s outcome="
                          f"{result['outcome']} results={[v['result'] for v in result['verdicts']]} checked="
                          f"{[(r['content']['verdict'], len(r['content'].get('blocks', []))) for r in rows(stored)]}",
                          flush=True)

    def altered(self, name, receiver, wrapper, path, live):
        """One run with the named receiver delivering altered bytes after a real decode."""
        home = self.home / f"{name}{path.suffix[1:]}{len(list(self.home.iterdir()))}"
        home.mkdir(mode=0o700)
        bins = home / "bin"
        shutil.copytree(BINS, bins)
        (bins / receiver).rename(bins / (receiver + ".real"))
        (bins / receiver).write_text(WRONG[wrapper])
        (bins / receiver).chmod(0o700)
        controller = Controller(home, bins)
        self.addCleanup(controller.q.close)
        began = time.monotonic()
        stored, result = controller.run(self, path, live)
        verdict, = [v for v in result["verdicts"] if v["success"]]
        row, = rows(stored)
        check = row["content"]
        print(f"CASE {name} {path.suffix[1:]} {wrapper} altered {time.monotonic() - began:.1f}s "
              f"result={verdict['result']} why={check['why']} blocks="
              f"{[(b['verdict'], b.get('far_data'), b.get('far_known')) for b in check['blocks']]}", flush=True)
        return stored, result, verdict, row

    def assert_withheld(self, live, stored, result, verdict, row):
        self.assertEqual(verdict["result"], "content wrong")
        self.assertIn("withheld", verdict)
        self.assertNotIn("payload_file", verdict)
        self.assertNotIn("sha256", verdict)
        self.assertEqual(list(stored.glob("*.bin")), [])
        self.assertEqual(result["outcome"], "no-decodes")
        # The live observation of the right bytes stays unmatched.
        self.assertEqual(len(result["live_only"]), len(live))
        self.assertEqual((row["content"]["verdict"], row["real"]), ("content wrong", False))

    def test_wrong_bytes_are_withheld_by_the_real_checker(self):
        for name, receiver, wrapper in (("110D-D3S", "m110d_rx", "m110d_rx"),
                                        ("AppC-C3200S", "appc_rx", "appc_rx all bytes")):
            flac, wav, _want, live = self.made[name]
            for path in (flac, wav):
                with self.subTest(case=name, format=path.suffix):
                    self.assert_withheld(live, *self.altered(name, receiver, wrapper, path, live))

    def test_one_wrong_appendix_c_byte_is_never_real(self):
        flac, wav, _want, live = self.made["AppC-C3200S"]
        for path in (flac, wav):
            with self.subTest(format=path.suffix):
                stored, result, verdict, row = self.altered("AppC-C3200S", "appc_rx", "appc_rx", path, live)
                if verdict["result"] == "content wrong":
                    self.assert_withheld(live, stored, result, verdict, row)
                else:  # the checker cannot tell: the bytes stay listed, never as real
                    self.assertEqual((verdict["result"], row["real"]), ("UNVERIFIED", False))
                    self.assertEqual(len(list(stored.glob("*.bin"))), 1)

    def test_each_single_byte_error_against_the_checker(self):
        """How often one wrong byte is called wrong, and that it is never called right."""
        from scipy.io import wavfile
        conf = {"bin-dir": str(BINS)}
        controller = Controller(self.home, BINS)
        self.addCleanup(controller.q.close)
        for name in ("110D-D3S", "AppC-C3200S"):
            _flac, wav, _want, live = self.made[name]
            stored, result = controller.run(self, wav, live)
            row, = rows(stored)
            verdict, = [v for v in result["verdicts"] if v["success"]]
            payload = (stored / verdict["payload_file"]).read_bytes()
            if name == "110D-D3S":
                waveform = "110D"
                rec = dict(mode=f"WID{row['wid']} {row['interleaver']}", start_s=float(row["stream_start_s"]),
                           end_s=float(row["stream_end_s"]), offset_hz=float(row.get("freq_offset_hz") or 0),
                           eom=int(row["eom"]))
            else:
                waveform = bb.rx.APPC_WAVEFORM
                rec = dict(row, offset_hz=row.get("freq_offset_hz"))
            x = wavfile.read(wav)[1]
            self.assertEqual(bb.rx.serial_check(conf, x, waveform, rec, payload)["verdict"], "content ok")
            seen = collections.Counter()
            began = time.monotonic()
            positions = [round(i * (len(payload) - 1) / 9) for i in range(10)]
            for i in positions:
                wrong = bytearray(payload)
                wrong[i] ^= 1
                seen[bb.rx.serial_check(conf, x, waveform, rec, bytes(wrong))["verdict"]] += 1
            print(f"SWEEP {name} single byte altered at {positions} of {len(payload)} {time.monotonic() - began:.0f}s "
                  f"{json.dumps(seen, sort_keys=True)}", flush=True)
            self.assertLessEqual(set(seen), {"content wrong", "content not verifiable"})


@unittest.skipUnless(MEASURE, "300 s measurements")
class Measure(unittest.TestCase):
    """One 300 s input each, under the worker document's unit limits, scratch on tmpfs."""

    def setUp(self):
        self.home = Path("/srv/bbq-measure")
        subprocess.run(["sudo", "-n", "install", "-d", self.home], check=True)
        subprocess.run(["sudo", "-n", "mount", "-t", "tmpfs", "-o",
                        f"size=2g,mode=0700,uid={os.getuid()},gid={os.getgid()}", "tmpfs", self.home], check=True)
        self.addCleanup(subprocess.run, ["sudo", "-n", "umount", "-l", self.home], check=True)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.disk = Path(tmp.name)  # controller and fixtures: outside the measured scratch

    def burst(self, tool, *args):
        from scipy.io import wavfile
        out = self.disk / "burst.wav"
        out.unlink(missing_ok=True)
        subprocess.run([BINS / tool, *args, out], check=True, capture_output=True, timeout=120)
        rate, x = wavfile.read(out)
        self.assertEqual(rate, 8000)
        return x.astype(float)

    def unit(self, command, cap, peaks):
        import threading
        name = f"bbq-measure-{time.monotonic_ns()}"
        script = ('"$@"; rc=$?; g=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup); '
                  f'echo "$(cat $g/memory.peak) $(cat $g/pids.peak)" > {peaks}; exit $rc')
        argv = ["sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect", f"--unit={name}",
                f"--uid={os.getuid()}", f"--gid={os.getgid()}", "-p", "CPUQuota=200%", "-p", f"MemoryMax={cap}",
                "-p", "MemorySwapMax=0", "-p", "TasksMax=64", "-p", "Nice=19", "-p", "RuntimeMaxSec=3600",
                "-E", "OMP_NUM_THREADS=1", "-E", "OPENBLAS_NUM_THREADS=1",
                "-E", "LD_LIBRARY_PATH=" + os.environ.get("LD_LIBRARY_PATH", ""),
                "/bin/sh", "-c", script, "sh", *map(str, command)]
        base, high, stop = os.statvfs(self.home), [0], threading.Event()

        def watch():
            while not stop.wait(.02):
                now = os.statvfs(self.home)
                high[0] = max(high[0], (base.f_bfree - now.f_bfree) * now.f_frsize)
        thread = threading.Thread(target=watch)
        thread.start()
        began = time.monotonic()
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=3700)
        finally:
            stop.set()
            thread.join()
        used = peaks.read_text().split() if peaks.exists() else []
        text = done.stdout + done.stderr
        if done.returncode:
            text += subprocess.run(["sudo", "-n", "journalctl", "-u", name, "--no-pager", "-o", "cat"],
                                   capture_output=True, text=True).stdout[-600:]
        return done.returncode, text, dict(
            cap=cap, exit=done.returncode, wall_s=round(time.monotonic() - began, 1), scratch_high_bytes=high[0],
            memory_peak_bytes=int(used[0]) if used else None, tasks_peak=int(used[1]) if used else None)

    def test_300_seconds(self):
        import numpy as np
        from scipy.io import wavfile
        from scipy.signal import resample_poly
        import gale_flac
        short, long = self.disk / "short.bin", self.disk / "long.bin"
        short.write_bytes(b"MODEM REPLAY BENCH 123 ABCDEFGHIJKL 0123456789")
        long.write_bytes((b"BIGBRAIN LONG BURST 0123456789 " * 49)[:1500])
        d = ["m110d_tx", "--rate", "8000", "--lead", ".4", "--tail", ".6"]
        d3s = self.burst(*d, "--wid", "3", "--interleaver", "s", "--in", short, "-o")
        d0l = self.burst(*d, "--wid", "0", "--interleaver", "l", "--in", long, "-o")
        c = self.burst("appc_tx", "--mode", "3200S", "--out-rate", "8000", "--in", short, "--out")
        inputs = {"D3S": [d3s], "C3200S": [c], "D3S+C3200S": [d3s, c], "D0L-1500-bytes": [d0l]}
        measured = []
        for n, (name, bursts) in enumerate(inputs.items()):
            x = np.concatenate(bursts)
            noise = np.random.default_rng(n).normal(0, 100, max(0, 300 * 8000 - len(x)))
            x = np.concatenate([x, noise]).clip(-32768, 32767).astype("<i2")
            wav, flac = self.disk / f"m{n}.wav", self.disk / f"m{n}.flac"
            wavfile.write(wav, 8000, x)
            writer = gale_flac.FlacWriter(flac, 48000, 1)
            try:
                writer.write(np.clip(np.round(resample_poly(x.astype(float), 6, 1)), -32768, 32767)
                             .astype("<i2").tobytes())
            finally:
                writer.close()
            for path in (wav, flac):
                with self.subTest(case=name, format=path.suffix):
                    home = self.disk / f"m{n}{path.suffix[1:]}"
                    home.mkdir(mode=0o700)
                    controller = Controller(home, BINS)
                    self.addCleanup(controller.q.close)
                    lease, audio = controller.claim(path, [], home / "package")
                    for cap in ("2G", "8G"):
                        work = self.home / f"m{n}{path.suffix[1:]}{cap}"
                        work.mkdir(mode=0o700)
                        shutil.copytree(audio.parent, work / "package")
                        (work / "out").mkdir(mode=0o700)
                        command = controller.command(work / "package" / audio.name, work / "out/result")
                        rc, text, numbers = self.unit(command, cap, work / "out/peaks")
                        row = dict(numbers, case=name, format=path.suffix[1:], audio_s=len(x) / 8000,
                                   burst_s=round(sum(map(len, bursts)) / 8000, 1))
                        print("MEASURE " + json.dumps(row, sort_keys=True), flush=True)
                        measured.append(row)
                        if rc == 0:
                            stored, result = controller.publish(self, lease, work / "out/result")
                            self.assertEqual([v["result"] for v in result["verdicts"] if v["success"]],
                                             ["real"] * len(bursts))
                            shutil.rmtree(work)
                            break
                        print(f"CAP {name} {cap} failed: {text[-900:]}", flush=True)
                        shutil.rmtree(work)
                    else:
                        self.fail("did not fit in 8 GiB")
        if os.environ.get("BBQ_OUT"):
            Path(os.environ["BBQ_OUT"]).write_text(json.dumps(measured, indent=1) + "\n")


if __name__ == "__main__":
    unittest.main()
