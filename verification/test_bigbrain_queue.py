# SPDX-License-Identifier: GPL-3.0-or-later
"""Isolated ownership and publication faults. All worker processes run on this host."""
import errno
import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bigbrain_queue as bq


def race(args, name, barrier, answers):
    q = bq.Queue(*args, clock=lambda: 100)
    try:
        barrier.wait(timeout=10)
        lease = q.claim(name)
        answers.send(lease)
        if lease:
            signal.pause()
    finally:
        q.close()


class Ownership(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root, self.archive = self.home / "ledger", self.home / "store"
        for path in (self.root, self.archive):
            path.mkdir(mode=0o700)
        self.now = 100
        self.identity = "9" * 64
        (self.archive / ".store-id").write_text(self.identity + "\n")
        self.profile = {"name": "bigbrain-v3", "test": True}
        self.args = (self.root, self.archive, self.identity, bq.digest(self.profile))
        self.open(create=True)
        self.source = self.home / "original.wav"
        with wave.open(str(self.source), "wb") as f:
            f.setparams((1, 2, 8000, 0, "NONE", ""))
            f.writeframes(bytes(16000))
        self.original = self.source.read_bytes()
        self.ctx = dict(ale_offset_hz=0, overruns=[], live=[])
        self.job = dict(site="test", radio="r1", start_utc="2026-01-01T00:00:00Z", format="wav",
                        input_bytes=len(self.original), input_sha256=hashlib.sha256(self.original).hexdigest(),
                        profile="bigbrain-v3", profile_sha256=bq.digest(self.profile), context_sha256=bq.digest(self.ctx))
        self.key = self.submit()
        self.incoming = self.home / "incoming"
        self.incoming.mkdir(mode=0o700)
        self.manifest = dict(schema="bigbrain-result/1", job=self.job, job_id=self.key, context=self.ctx,
                             profile=self.profile, archive_only=True, outcome="no-decodes", verdicts=[], live_only=[],
                             pcm_wav_sha256=self.job["input_sha256"], samples_8k=8000, artifacts=[],
                             passes=dict(m110a=0, appc=0, m110d=0, hard=0, soft=0))
        details = dict(m110a=dict(decoded=0, checks_failed=0), appc=dict(received=0, ok=True),
                       m110d=dict(acquired=0, exit=0), ale={k: dict(exit=0, words=0) for k in ("hard", "soft")})
        for name in sorted(bq.REPORTS):
            data = bq.canonical(details) if name.endswith(".json") else b""
            (self.incoming / name).write_bytes(data)
            self.manifest["artifacts"].append(dict(file=name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
        self.save(self.manifest)

    def open(self, create=False):
        self.q = bq.Queue(*self.args, create=create, clock=lambda: self.now)
        self.addCleanup(self.q.close)

    def submit(self):
        return self.q.submit(self.job, self.ctx, self.source, closed=True)

    def save(self, m):
        (self.incoming / "result.json").write_bytes(bq.canonical(m) + b"\n")

    def refresh_artifacts(self):
        for a in self.manifest["artifacts"]:
            data = (self.incoming / a["file"]).read_bytes()
            a.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.save(self.manifest)

    def durable(self):
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual((self.root / "inputs" / self.job["input_sha256"]).read_bytes(), self.original)
        self.assertEqual({p.name for p in self.archive.iterdir()}, {".store-id", self.key})
        self.assertEqual(self.q.metrics()["done"], 1)

    def test_two_processes_death_expiry_and_lost_ack(self):
        self.assertEqual(self.submit(), self.key)
        ctx = mp.get_context("spawn")
        barrier = ctx.Barrier(2)
        racers = {}
        for name in ("first", "second"):
            recv, send = ctx.Pipe(duplex=False)
            p = ctx.Process(target=race, args=(self.args, name, barrier, send))
            p.start()
            send.close()
            racers[name] = p, recv
        try:
            leases = []
            for proc, recv in racers.values():
                self.assertTrue(recv.poll(15))
                leases.append(recv.recv())
            self.assertEqual(leases.count(None), 1)
            old = next(x for x in leases if x)
            p = racers[old.worker][0]
            p.terminate()  # worker dies after a durable claim, before handing in any result
            p.join(5)
            self.assertFalse(p.is_alive())
        finally:
            for p, recv in racers.values():
                if p.is_alive():
                    p.terminate()
                p.join(5)
                if p.is_alive():
                    p.kill()
                    p.join()
                recv.close()
        self.q.close()
        self.open()
        self.assertIsNone(self.q.claim("other"))
        self.now = old.expires
        self.assertEqual(self.q.metrics()["expired"], 1)
        winner = self.q.claim("other")
        self.assertNotEqual(winner.token, old.token)
        with self.assertRaises(bq.Stale):
            self.q.publish(old, self.incoming)
        self.q.publish(winner, self.incoming)  # reply lost
        self.q.close()
        self.open()
        path = self.archive / self.key / "result.json"
        inode = path.stat().st_ino
        receipt = self.q.publish(winner, self.incoming)
        self.assertEqual(receipt, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(inode, path.stat().st_ino)
        self.assertIsNone(self.q.claim("extra"))
        with self.assertRaises(bq.Stale):
            self.q.publish(old, self.incoming)
        self.assertEqual(self.q.metrics()["attempts"], 2)
        self.durable()

    def test_stop_fence_and_retry_limit(self):
        old = self.q.claim("one")
        self.q.pause(fence=True)
        self.assertIsNone(self.q.claim("two"))
        self.assertTrue(self.q.metrics()["paused"])
        with self.assertRaises(bq.Stale):
            self.q.publish(old, self.incoming)
        self.q.pause(False)
        self.q.fail(self.q.claim("two"))
        self.now = self.q.claim("three").expires
        self.assertIsNone(self.q.claim("four"))
        self.assertEqual(self.q.metrics()["failed"], 1)
        self.assertEqual(self.submit(), self.key)
        self.assertIsNone(self.q.claim("retry"))
        self.assertEqual((self.root / "inputs" / self.job["input_sha256"]).read_bytes(), self.original)

    def test_full_disk_and_unmounted_store(self):
        lease = self.q.claim("one")
        with patch.object(bq, "write", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError) as failure:
                self.q.publish(lease, self.incoming)
            self.assertEqual(failure.exception.errno, errno.ENOSPC)
        self.assertEqual(self.q.metrics()["done"], 0)
        off = self.home / "detached"
        self.archive.rename(off)
        self.archive.mkdir(mode=0o700)
        with self.assertRaises(FileNotFoundError):
            self.q.publish(lease, self.incoming)
        self.assertEqual(list(self.archive.iterdir()), [])
        (self.archive / ".store-id").write_text("0" * 64 + "\n")
        with self.assertRaisesRegex(ValueError, "wrong result store"):
            self.q.claim("other")
        (self.archive / ".store-id").unlink()
        self.archive.rmdir()
        off.rename(self.archive)
        self.q.publish(lease, self.incoming)
        self.durable()

    def test_recover_intent_before_rename(self):
        lease = self.q.claim("one")
        with patch.object(self.q, "finish", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.q.publish(lease, self.incoming)
        self.assertFalse((self.archive / self.key).exists())
        self.restart(lease)

    def test_recover_after_rename_before_database_commit(self):
        lease = self.q.claim("one")
        sync = bq.sync_dir

        def interrupt(path):
            if (self.archive / self.key).exists():
                raise InterruptedError
            sync(path)

        with patch.object(bq, "sync_dir", interrupt), self.assertRaises(InterruptedError):
            self.q.publish(lease, self.incoming)
        self.assertTrue((self.archive / self.key).exists())
        self.restart(lease)

    def restart(self, lease):
        self.q.close()
        self.open()
        self.now = lease.expires + 100
        self.assertEqual(self.q.metrics()["publishing"], 1)
        self.assertIsNone(self.q.claim("two"))
        self.q.recover()
        self.q.recover()
        self.durable()

    def test_wrong_identity_traversal_corruption_and_conflicting_result(self):
        lease = self.q.claim("worker")
        for changes in (dict(archive_only=False), dict(job_id="0" * 64), dict(profile={}), dict(passes={}),
                        dict(artifacts=[dict(file="../x", bytes=1, sha256="a" * 64)])):
            self.save(dict(self.manifest, **changes))
            with self.assertRaises(ValueError):
                self.q.publish(lease, self.incoming)
        self.save(self.manifest)
        report = self.incoming / "audio.ale-soft.jsonl"
        report.write_bytes(b"x")
        with self.assertRaises(ValueError):
            self.q.publish(lease, self.incoming)
        report.unlink()
        report.symlink_to(self.source)
        with self.assertRaises(OSError):
            self.q.publish(lease, self.incoming)
        report.unlink()
        report.write_bytes(b"")
        self.q.publish(lease, self.incoming)
        self.save(dict(self.manifest, samples_8k=8123))
        with self.assertRaises(ValueError):
            self.q.publish(lease, self.incoming)
        self.assertEqual((self.archive / self.key / "audio.ale-soft.jsonl").read_bytes(), b"")
        self.durable()

    def test_reject_false_empties_and_inconsistent_reports(self):
        lease = self.q.claim("worker")
        self.save(dict(self.manifest, passes={**self.manifest["passes"], "hard": 1}, outcome="decoded"))
        with self.assertRaisesRegex(ValueError, "inconsistent ALE"):
            self.q.publish(lease, self.incoming)
        for file in bq.REPORTS:
            (self.incoming / file).unlink()
        self.save(dict(self.manifest, outcome="empty-audio", samples_8k=0, passes={}, artifacts=[]))
        with self.assertRaisesRegex(ValueError, "false empty"):
            self.q.publish(lease, self.incoming)
        self.assertEqual(self.q.metrics()["done"], 0)

    def test_payload_success_requires_evidence(self):
        lease = self.q.claim("worker")
        for record in (dict(success=1, waveform="110A"), dict(success=1, withheld=True),
                       dict(success=1, waveform="110D", withheld={"payload_bytes": 8})):
            with self.subTest(record=record):
                self.save(dict(self.manifest, verdicts=[record]))
                with self.assertRaisesRegex(ValueError, "payload"):
                    self.q.publish(lease, self.incoming)
                self.assertFalse((self.archive / self.key).exists())
        self.assertEqual(self.q.metrics()["leased"], 1)
        withheld = dict(success=1, waveform="110A", result="content wrong",
                        withheld={"payload_bytes": 8, "why": "content check failed"})
        self.manifest["verdicts"] = [withheld]
        self.save(self.manifest)
        with self.assertRaisesRegex(ValueError, "modem count"):
            self.q.publish(lease, self.incoming)
        self.manifest["passes"]["m110a"] = 1
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        details["m110a"]["decoded"] = 1
        report.write_bytes(bq.canonical(details))
        self.refresh_artifacts()
        self.q.publish(lease, self.incoming)
        self.durable()

    def test_payload_must_belong_to_its_pass(self):
        lease = self.q.claim("worker")
        filename = "audio.appc.1.bin"
        data = b"example"
        (self.incoming / filename).write_bytes(data)
        self.manifest["artifacts"].append(dict(file=filename))
        self.manifest.update(outcome="decoded")
        record = dict(success=1, waveform="110B-AppC", payload_file=filename,
                      payload_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.manifest["verdicts"] = [record]
        self.refresh_artifacts()
        with self.assertRaisesRegex(ValueError, "modem count"):
            self.q.publish(lease, self.incoming)
        self.manifest["passes"]["appc"] = 1
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        details["appc"]["received"] = 1
        report.write_bytes(bq.canonical(details))
        self.refresh_artifacts()
        for diff in (dict(waveform="110D"), dict(waveform="unknown"), dict(result="content wrong")):
            self.save(dict(self.manifest, verdicts=[dict(record, **diff)]))
            with self.subTest(diff=diff), self.assertRaisesRegex(ValueError, "payload"):
                self.q.publish(lease, self.incoming)
            self.assertFalse((self.archive / self.key).exists())
        self.save(self.manifest)
        self.q.publish(lease, self.incoming)
        self.durable()

    def test_declared_word_lines_must_be_valid(self):
        lease = self.q.claim("worker")
        details = json.loads((self.incoming / "audio.results.json").read_bytes())
        details["ale"]["hard"].update(words=1, types={"TO": 1})
        (self.incoming / "audio.results.json").write_bytes(bq.canonical(details))
        self.manifest.update(outcome="decoded")
        self.manifest["passes"]["hard"] = 1
        word = dict(type="TO", word="5266d4", t=.75, sample=6000)
        for row in ({}, dict(word, t=.4), dict(word, sample=9000, t=1.125), dict(word, word="??"), word):
            (self.incoming / "audio.ale-hard.jsonl").write_bytes(bq.canonical(row) + b"\n")
            self.refresh_artifacts()
            if row == word:
                self.q.publish(lease, self.incoming)
            else:
                with self.subTest(row=row), self.assertRaisesRegex(ValueError, "word"):
                    self.q.publish(lease, self.incoming)
                self.assertFalse((self.archive / self.key).exists())
        self.durable()

    def test_expiry_during_copy_is_fenced(self):
        old = self.q.claim("one")
        real = bq.bundle

        def expire(*args):
            got = real(*args)
            self.now = old.expires
            return got

        with patch.object(bq, "bundle", expire), self.assertRaises(bq.Stale):
            self.q.publish(old, self.incoming)
        self.assertEqual({p.name for p in self.archive.iterdir()}, {".store-id"})
        self.q.publish(self.q.claim("two"), self.incoming)
        self.durable()

    def test_only_approved_closed_inputs(self):
        with self.assertRaises(ValueError):
            self.q.submit(self.job, self.ctx, self.source, closed=False)
        for diff in (dict(profile="old"), dict(input_sha256="0" * 64), dict(radio="../file"), dict(format="live"),
                     dict(site="other", profile_sha256="4" * 64), dict(context_sha256="2" * 64)):
            with self.assertRaises(ValueError):
                self.q.submit(dict(self.job, **diff), self.ctx, self.source, closed=True)
        self.assertEqual(self.q.metrics()["queued"], 1)

    @unittest.skipUnless(os.environ.get("BIGBRAIN_RUNTIME") and os.environ.get("BIGBRAIN_BIN"),
                         "requires the Station #46 runtime and reviewed offline binaries")
    def test_real_worker_bundle(self):
        tools = Path(os.environ["BIGBRAIN_RUNTIME"]).resolve() / "tools"
        sys.path.insert(0, str(tools))
        import bigbrain as bb
        binaries = Path(os.environ["BIGBRAIN_BIN"]).resolve()
        src = self.home / "test.wav"
        subprocess.run([binaries / "m110d_tx", "--wid", "3", "--interleaver", "s", "--rate", "8000",
                        "--lead", ".4", "--tail", ".6", "--text", "LOCAL D3S FIXTURE", "-o", src],
                       check=True, capture_output=True, timeout=30)
        recorded = dict(closed=True, radio="r2", start_utc=self.job["start_utc"],
                        decode_pending=hashlib.sha256(src.read_bytes()).hexdigest())
        job, spec, context = bb.plan(src, recorded, "test", binaries)
        ledger = self.home / "real"
        ledger.mkdir(mode=0o700)
        q = bq.Queue(ledger, self.archive, self.identity, bq.digest(spec), create=True)
        self.addCleanup(q.close)
        key = q.submit(job, context, src, closed=recorded["closed"])
        lease = q.claim("bench")
        _, path = q.export(lease, self.home / "package")
        results = self.home / "attempt"
        results.mkdir(mode=0o700)
        subprocess.run([sys.executable, "-IB", tools / "bigbrain.py", path, "--site", "test",
                        "--bin-dir", binaries, "--out", results / "result"], check=True, timeout=120)
        q.publish(lease, results / "result")
        result = json.loads((self.archive / key / "result.json").read_text())
        self.assertEqual(result["job"], job)
        self.assertEqual((self.archive / key / result["verdicts"][0]["payload_file"]).read_bytes(),
                         b"LOCAL D3S FIXTURE")


if __name__ == "__main__":
    unittest.main()
