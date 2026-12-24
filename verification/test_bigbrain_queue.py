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
        self.profile = {"name": "bigbrain-v3", "test": True, "flags": {"m110d-max-message-s": 610}}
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
        details = dict(m110a=dict(decoded=0, checks_failed=0, messages=[]), appc=dict(received=0, ok=True, bursts=[]),
                       m110d=dict(acquired=0, exit=0, cuts=0, max_message_s=610, messages=[]),
                       ale={k: dict(exit=0, words=0, types={}, words_in_overrun=0) for k in ("hard", "soft")})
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

    def test_recover_tries_every_intent(self):
        intents = []  # (key, lease, receipt), oldest first
        for i in range(3):
            if i:
                self.now = 100 + i
                self.job = dict(self.job, radio=f"r{i + 1}")
                self.manifest.update(job=self.job, job_id=self.submit())
                self.save(self.manifest)
            lease = self.q.claim("one")
            expected = hashlib.sha256((self.incoming / "result.json").read_bytes()).hexdigest()
            with patch.object(self.q, "finish", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                self.q.publish(lease, self.incoming)
            intents.append((lease.job_id, lease, expected))

        def rows():
            return [tuple(r) for r in self.q.db.execute("SELECT * FROM jobs ORDER BY submitted")]

        broken = intents[0][0]
        stage = self.q.db.execute("SELECT temp FROM jobs WHERE id=?", (broken,)).fetchone()[0]
        (self.archive / stage).rename(self.home / "lost-stage")
        before = rows()
        away = self.home / "detached"
        self.archive.rename(away)  # an absent store fails at once and changes nothing
        with self.assertRaises(FileNotFoundError):
            self.q.recover()
        self.assertEqual(rows(), before)
        away.rename(self.archive)
        with self.assertRaisesRegex(ValueError, broken):
            self.q.recover()
        self.assertEqual(rows()[0], before[0], "the damaged intent must not change")
        for key, _lease, receipt in intents[1:]:
            path = self.archive / key / "result.json"
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), receipt)
        self.assertEqual((self.q.metrics()["done"], self.q.metrics()["publishing"]), (2, 1))
        self.assertFalse((self.archive / broken).exists())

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

    def test_claimed_frame_count_cannot_hide_a_bad_container(self):
        self.q.claim("earlier")
        wav = self.original

        def info(rate):
            audio = (rate << 44) | (15 << 36) | 48000
            return b"fLaC\x80\0\0\x22" + bytes(10) + audio.to_bytes(8, "big") + bytes(16)

        # All headers claim exactly 8000 normalized samples. Bind each
        # changed input to its actual digest, as a fresh submitter would.
        for fmt, data in (("wav", wav[:-1200]), ("wav", wav[:4] + (36).to_bytes(4, "little") + wav[8:]),
                          ("wav", wav[:40] + (16001).to_bytes(4, "little") + wav[44:]),
                          ("flac", info(8000) + b"\xff\xf8" + bytes(32)), ("flac", info(48000))):
            self.source.write_bytes(data)
            self.job.update(format=fmt, input_bytes=len(data), input_sha256=hashlib.sha256(data).hexdigest())
            self.manifest["job_id"] = self.submit()
            self.save(self.manifest)
            lease = self.q.claim("worker")
            with self.subTest(fmt=fmt, size=len(data)), self.assertRaises(ValueError):
                self.q.publish(lease, self.incoming)
            self.assertFalse((self.archive / lease.job_id).exists())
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
        withheld = dict(success=1, waveform="110A", result="content wrong", sources=["archive"],
                        withheld={"payload_bytes": 8, "why": "content check failed"})
        self.manifest["verdicts"] = [withheld]
        self.save(self.manifest)
        with self.assertRaisesRegex(ValueError, "modem count"):
            self.q.publish(lease, self.incoming)
        self.manifest["passes"]["m110a"] = 1
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        details["m110a"].update(decoded=1, messages=[dict(success=1, payload_bytes=8,
                                           content=dict(exit=0, report_bytes=8, report_sha256_prefix="a"*12,
                                                        verdict="content wrong"))])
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
        record = dict(success=1, waveform="110B-AppC", mode="3200S", bytes=len(data),
                      payload_file=filename, result="UNVERIFIED",
                      eom=True, sources=["archive"],
                      payload_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.manifest["verdicts"] = [record]
        self.refresh_artifacts()
        with self.assertRaisesRegex(ValueError, "modem count"):
            self.q.publish(lease, self.incoming)
        self.manifest["passes"]["appc"] = 1
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        details["appc"].update(received=1, bursts=[dict(clean=True, received=True, mode="3200S", eom=True,
                                      payload_file=filename,
                                      payload_bytes=len(data), payload_sha256=record["sha256"][:16])])
        report.write_bytes(bq.canonical(details))
        self.refresh_artifacts()
        for diff in (dict(waveform="110D"), dict(waveform="unknown"), dict(result="content wrong"),
                     dict(bytes=3), dict(mode="1200S")):
            self.save(dict(self.manifest, verdicts=[dict(record, **diff)]))
            with self.subTest(diff=diff), self.assertRaisesRegex(ValueError, "payload"):
                self.q.publish(lease, self.incoming)
            self.assertFalse((self.archive / self.key).exists())
        self.save(self.manifest)
        self.q.publish(lease, self.incoming)
        self.durable()

    def test_source_frames_follow_the_job(self):
        for frames in (False, -1, "8000"):
            ctx = dict(self.ctx, source_frames=frames)
            job = dict(self.job, context_sha256=bq.digest(ctx))
            with self.subTest(frames=frames), self.assertRaisesRegex(ValueError, "frame count"):
                self.q.submit(job, ctx, self.source, closed=True)
        frames = 8000
        ctx = dict(self.ctx, source_frames=frames)
        job = dict(self.job, context_sha256=bq.digest(ctx))
        self.assertNotEqual(self.key, self.q.submit(job, ctx, self.source, closed=True))
        leases = [self.q.claim("local"), self.q.claim("local")]
        lease, = [x for x in leases if x.job_id == bq.digest(job)]
        exported, path = self.q.export(lease, self.home / "pkg")
        self.assertEqual(json.loads(path.with_suffix(".json").read_bytes())["frames"], frames)
        self.manifest.update(job=exported, job_id=lease.job_id, context=ctx, samples_8k=8001)
        self.save(self.manifest)
        with self.assertRaisesRegex(ValueError, "source frame count"):
            self.q.publish(lease, self.incoming)
        self.manifest.update(samples_8k=frames)
        self.save(self.manifest)
        self.q.publish(lease, self.incoming)
        self.assertEqual(self.q.metrics()["done"], 1)

    def test_cut_and_inconsistent_bursts_never_publish(self):
        lease = self.q.claim("local")
        f = self.incoming / "audio.results.json"
        original = f.read_bytes()
        for field, change in (("m110d", dict(cuts=1)), ("m110d", dict(max_message_s=120)),
                              ("m110d", dict(messages=[dict(stream_note="cut")])),
                              ("appc", dict(bursts=[dict(clean=True, received=False, eom=True)])),
                              ("m110a", dict(messages=[dict(success=1)]))):
            details = json.loads(original)
            details[field].update(**change)
            f.write_bytes(bq.canonical(details))
            self.refresh_artifacts()
            with self.subTest(field=field, change=change), self.assertRaises(ValueError):
                self.q.publish(lease, self.incoming)
        self.assertEqual(self.q.metrics()["leased"], 1)
        self.assertFalse((self.archive / self.key).exists())

    def test_d_requires_complete_consistent_receiver_evidence(self):
        lease = self.q.claim("local")
        payload = b"same bytes"
        name = "audio.m110d.1.bin"
        sha = hashlib.sha256(payload).hexdigest()
        (self.incoming / name).write_bytes(payload)
        self.manifest["artifacts"].append(dict(file=name))
        record = dict(success=1, waveform="110D", mode="WID3 short", result="UNVERIFIED",
                      payload_file=name, payload_bytes=len(payload), sha256=sha, eom=1, sources=["archive"])
        self.manifest.update(outcome="decoded", verdicts=[record])
        self.manifest["passes"]["m110d"] = 1
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        row = dict(acquired="1", payload="decoded", eom="1", dcd="1", wid_checksum="ok",
                   wid="3", interleaver="short", bytes=str(len(payload)), stream_start_s="0.2",
                   stream_end_s="0.8", payload_file=name, payload_bytes=len(payload), payload_sha256=sha[:16])
        for changes in (dict(eom="0"), dict(dcd="0"), dict(wid_checksum="bad"), dict(bytes="1"),
                        dict(payload="failed"), dict(wid="14"), dict(wid="0", interleaver="ultra-short"),
                        dict(stream_end_s="0.2"), dict(stream_start_s="nan"), dict(wid="4"), {}):
            details["m110d"].update(acquired=1, messages=[dict(row, **changes)])
            report.write_bytes(bq.canonical(details))
            self.refresh_artifacts()
            if changes:
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    self.q.publish(lease, self.incoming)
            else:
                self.q.publish(lease, self.incoming)
        self.durable()

    def serial(self, waveform, required=False):
        """One fresh claimed job whose decoded 110D or Appendix C burst carries a re-encode record."""
        if required:  # a profile whose worker has the check installed
            self.profile = dict(self.profile, programs={"reencode_serial.py": "0" * 64})
            ledger = self.home / "required"
            ledger.mkdir(mode=0o700)
            self.args = (ledger, self.archive, self.identity, bq.digest(self.profile))
            self.open(create=True)
        self.job = dict(self.job, radio="c" + waveform[-1], profile_sha256=bq.digest(self.profile))
        key = self.submit()
        lease = self.q.claim("local")
        while lease.job_id != key:
            lease = self.q.claim("local")
        payload = b"checked bytes"
        sha = hashlib.sha256(payload).hexdigest()
        tag = "m110d" if waveform == "110D" else "appc"
        name = f"audio.{tag}.1.bin"
        (self.incoming / name).write_bytes(payload)
        record = dict(success=1, waveform=waveform, result="UNVERIFIED", payload_file=name,
                      payload_bytes=len(payload), sha256=sha, sources=["archive"])
        row = dict(payload_file=name, payload_bytes=len(payload), payload_sha256=sha[:16])
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        if waveform == "110D":
            record.update(mode="WID3 short", eom=1)
            row.update(acquired="1", payload="decoded", eom="1", dcd="1", wid_checksum="ok", wid="3",
                       interleaver="short", bytes=str(len(payload)), stream_start_s="0.2", stream_end_s="0.8")
            details["m110d"].update(acquired=1, messages=[row])
        else:
            record.update(mode="3200S", eom=True)
            row.update(clean=True, received=True, mode="3200S", eom=True)
            details["appc"].update(received=1, bursts=[row])
        self.manifest.update(job=self.job, job_id=key, profile=self.profile, outcome="decoded", verdicts=[record])
        self.manifest["artifacts"] = [a for a in self.manifest["artifacts"] if a["file"] in bq.REPORTS]
        self.manifest["artifacts"].append(dict(file=name))
        self.manifest["passes"][tag] = 1
        check = dict(verdict="content ok", why="every block fits", exit=0, report_bytes=len(payload),
                     report_sha256_prefix=sha[:12], payload_bytes=len(payload), verified_bytes=len(payload),
                     blocks=[dict(block=1, verdict="real"), dict(block=2, verdict="real")])

        def hand_in(content, result, real=None, withheld=False):
            verdict = dict(record, result=result)
            entry = dict(row)
            if content is not None:
                entry.update(content=content, real=content.get("verdict") == "content ok" if real is None else real)
            if withheld:
                verdict["withheld"] = {"payload_bytes": verdict.pop("payload_bytes"), "why": "content wrong"}
                del verdict["payload_file"], verdict["sha256"]
                (self.incoming / name).unlink(missing_ok=True)
            else:
                (self.incoming / name).write_bytes(payload)
            details["m110d" if tag == "m110d" else "appc"]["messages" if tag == "m110d" else "bursts"] = [entry]
            report.write_bytes(bq.canonical(details))
            # As bigbrain.py writes it: no listed payload and no ALE word is "no-decodes".
            self.manifest.update(verdicts=[verdict], outcome="no-decodes" if withheld else "decoded")
            self.manifest["artifacts"] = [a for a in self.manifest["artifacts"]
                                          if a["file"] in bq.REPORTS or not withheld]
            self.refresh_artifacts()
            return self.q.publish(lease, self.incoming)

        return key, check, hand_in

    def accept(self, content, result, withheld=False, required=False):
        for waveform in ("110D", "110B-AppC"):
            with self.subTest(waveform=waveform):
                if waveform == "110B-AppC":
                    self.doCleanups()
                    self.setUp()
                key, check, hand_in = self.serial(waveform, required)
                record = None if content is None else dict(check, **content)
                receipt = hand_in(record, result, withheld=withheld)
                stored = self.archive / key
                self.assertEqual(receipt, hashlib.sha256((stored / "result.json").read_bytes()).hexdigest())
                self.assertEqual(any(stored.glob("*.bin")), not withheld)

    def test_serial_without_a_record_is_unverified_under_an_older_profile(self):
        self.accept(None, "UNVERIFIED")

    def test_serial_verified_bytes_are_real(self):
        self.accept({}, "real", required=True)

    def test_serial_unverifiable_stays_unverified(self):
        self.accept(dict(verdict="content not verifiable", verified_bytes=0,
                         blocks=[dict(block=1, verdict="NOT VERIFIABLE")]), "UNVERIFIED", required=True)

    def test_serial_wrong_content_is_withheld(self):
        self.accept(dict(verdict="content wrong", verified_bytes=0, blocks=[dict(block=1, verdict="NOT REAL")]),
                    "content wrong", withheld=True, required=True)

    def test_serial_refusals(self):
        good = dict(block=1, verdict="real")
        wrong = dict(verdict="content wrong", verified_bytes=0, blocks=[dict(block=1, verdict="NOT REAL")])
        full = "incomplete re-encode verification"
        evidence = "missing or mismatched re-encode evidence"
        unknown = "failed or unknown re-encode check"
        withholding = "inconsistent re-encode withholding"
        # name: changes to a passing record (None: no record), claimed result, hand-in options, reason
        cases = [
            ("no record", None, "UNVERIFIED", {}, "lacks the required check"),
            ("not checked", "bare", "UNVERIFIED", {}, evidence),
            ("exit", dict(exit=1), "real", {}, evidence),
            ("length", dict(report_bytes=12), "real", {}, evidence),
            ("wrong prefix", dict(report_sha256_prefix="0" * 12), "UNVERIFIED", {}, evidence),
            ("short prefix", "short", "real", {}, evidence),
            ("unknown verdict", dict(verdict="content ok on a prefix"), "UNVERIFIED", {}, unknown),
            ("failed", dict(verdict="content not verifiable", why="check failed: x"), "UNVERIFIED", {}, unknown),
            ("bad block", dict(blocks=[good, dict(block=2, verdict="NOT REAL")]), "real", {}, full),
            ("no blocks", dict(blocks=[]), "real", {}, full),
            ("block gap", dict(blocks=[good, dict(block=3, verdict="real")]), "real", {}, full),
            ("too few verified", dict(verified_bytes=12), "real", {}, full),
            ("short payload count", dict(payload_bytes=12), "real", {}, full),
            ("row flag", {}, "real", dict(real=False), "inconsistent re-encode assurance flag"),
            ("real from unverifiable", dict(verdict="content not verifiable"), "real", {},
             "invalid re-encode assurance"),
            ("unwithheld wrong", wrong, "UNVERIFIED", {}, withholding),
            ("withheld good", {}, "content wrong", dict(withheld=True), withholding),
        ]
        for waveform in ("110D", "110B-AppC"):
            for name, change, result, extra, reason in cases:
                self.doCleanups()
                self.setUp()
                key, check, hand_in = self.serial(waveform, required=True)
                if change == "bare":
                    content = dict(verdict="not checked", why="re-encode check not installed")
                elif change == "short":
                    content = dict(check, report_sha256_prefix=check["report_sha256_prefix"][:4])
                else:
                    content = None if change is None else dict(check, **change)
                with self.subTest(waveform=waveform, case=name):
                    with self.assertRaisesRegex(ValueError, reason):
                        hand_in(content, result, **extra)
                    self.assertFalse((self.archive / key).exists())

    def test_no_success_from_missing_receiver_or_failed_verdict(self):
        lease = self.q.claim("local")
        failure = dict(success=0, waveform="110D", result="real", sources=["archive"])
        self.save(dict(self.manifest, verdicts=[failure]))
        with self.assertRaises(ValueError):
            self.q.publish(lease, self.incoming)
        path = self.incoming / "audio.results.json"
        details = json.loads(path.read_bytes())
        details["m110a"]["missing"] = True
        path.write_bytes(bq.canonical(details))
        self.refresh_artifacts()
        with self.assertRaises(ValueError):
            self.q.publish(lease, self.incoming)
        self.assertFalse((self.archive / self.key).exists())

    def test_live_observations_must_be_conserved(self):
        lease = self.q.claim("worker")
        event = dict(waveform="110D", mode="D3S", sample_utc=self.job["start_utc"], sha256="a"*64, bytes=10)
        self.save(dict(self.manifest, live_only=[event]))
        with self.assertRaises(ValueError):
            self.q.publish(lease, self.incoming)
        self.assertFalse((self.archive / self.key).exists())
        # The first matching observation belongs to the payload. Retain
        # a genuine later reception and a conflicting byte count separately.
        repeat = dict(event, sample_utc="2026-01-01T00:00:01Z")
        conflict = dict(event, bytes=11)
        row = dict(waveform="110D", mode="WID3 short", sha256=event["sha256"],
                   payload_bytes=10, live=event, sources=["archive", "live"])
        good = dict(context=dict(live=[conflict, event, repeat]), live_only=[conflict, repeat], verdicts=[row])
        bq.check_live(good)
        for change in (dict(live_only=[]), dict(live_only=[event, repeat]), dict(verdicts=[row, row]),
                       dict(verdicts=[dict(row, live=repeat)]), dict(verdicts=[dict(row, mode="WID7 short")]),
                       dict(verdicts=[dict(row, sources=["archive"])])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                bq.check_live(dict(good, **change))

    def test_ale_counts_follow_word_windows_and_types(self):
        lease = self.q.claim("local")
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        self.manifest.update(outcome="decoded")
        self.manifest["passes"]["hard"] = 1
        word = dict(type="TO", word="5266d4", t=.75, sample=6000)
        path = self.incoming / "audio.ale-hard.jsonl"
        path.write_bytes(bq.canonical(word) + b"\n")
        for types, lost in (({"TO": 1}, 1), ({"TIS": 1}, 0), ({"TO": 1}, 0)):
            details["ale"]["hard"].update(words=1, types=types, words_in_overrun=lost)
            report.write_bytes(bq.canonical(details))
            self.refresh_artifacts()
            if lost or "TIS" in types:
                with self.subTest(types=types, lost=lost), self.assertRaises(ValueError):
                    self.q.publish(lease, self.incoming)
            else:
                self.q.publish(lease, self.incoming)
        self.durable()

    def test_check_report_must_match_payload_and_claim(self):
        lease = self.q.claim("local")
        filename = "audio.m110a.1.bin"
        payload = b"short message"
        sha = hashlib.sha256(payload).hexdigest()
        (self.incoming / filename).write_bytes(payload)
        self.manifest["artifacts"].append(dict(file=filename))
        record = dict(success=1, waveform="110A", payload_file=filename, payload_bytes=len(payload),
                      sources=["archive"],
                      sha256=sha, result="UNVERIFIED")
        self.manifest.update(outcome="decoded", verdicts=[record])
        self.manifest["passes"]["m110a"] = 1
        report = self.incoming / "audio.results.json"
        details = json.loads(report.read_bytes())
        check = dict(exit=0, report_bytes=5, report_sha256_prefix=hashlib.sha256(payload[:5]).hexdigest()[:12],
                     verdict="content ok on a prefix")
        msg = dict(success=1, payload_bytes=len(payload), payload_file=filename, payload_sha256=sha[:16])
        details["m110a"].update(decoded=1, messages=[msg])
        for change in (dict(exit=2), dict(report_bytes=0), dict(report_sha256_prefix="1"),
                       dict(report_sha256_prefix=sha[:12]), dict(verdict="content wrong"),
                       dict(verdict="unknown"), dict(verdict="not checked", why="check failed: missing")):
            msg["content"] = dict(check, **change)
            report.write_bytes(bq.canonical(details))
            self.refresh_artifacts()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.q.publish(lease, self.incoming)
        record["result"] = "real"
        msg["content"] = dict(check, verdict="content ok", report_bytes=len(payload), report_sha256_prefix=sha[:12],
                              payload_bytes=len(payload), verified_bytes=len(payload), blocks=[{}])
        report.write_bytes(bq.canonical(details))
        self.refresh_artifacts()
        with self.assertRaisesRegex(ValueError, "incomplete 110A verification"):
            self.q.publish(lease, self.incoming)
        msg["content"] = check
        report.write_bytes(bq.canonical(details))
        self.refresh_artifacts()
        with self.assertRaisesRegex(ValueError, "assurance"):
            self.q.publish(lease, self.incoming)
        record["result"] = "UNVERIFIED"
        self.refresh_artifacts()
        self.q.publish(lease, self.incoming)
        self.durable()

    def test_receiver_cannot_drop_a_tail_block_and_its_verdict(self):
        # One 45-byte block covers the payload but cannot also contain
        # the EOM. Acknowledging an unchecked tail is valid in this case.
        whole = dict(checked_blocks=1, checked_bytes=45, window_verdicts={"1": "real"},
                     blocks=[dict(probe_agreement=1., data_agreement=1.)])
        bq.check_verified_blocks(dict(whole, tail="not checked"), "600S", 45)
        with self.assertRaises(ValueError):
            bq.check_verified_blocks(dict(whole, tail="covered by the blocks"), "600S", 45)
        # A real 26-byte 600S message needs two tail blocks once the
        # 32-bit EOM and 144-bit coder flush are included.
        payload = b"a" * 26
        sha = hashlib.sha256(payload).hexdigest()
        name = "audio.m110a.1.bin"
        (self.incoming / name).write_bytes(payload)
        self.manifest["artifacts"].append(dict(file=name))
        verdict = dict(success=1, waveform="110A", mode="600S", bytes=26, payload_bytes=26,
                       payload_file=name, sha256=sha, result="real", sources=["archive"])
        self.manifest.update(outcome="decoded", verdicts=[verdict])
        self.manifest["passes"]["m110a"] = 1
        path = self.incoming / "audio.results.json"
        details = json.loads(path.read_bytes())
        row = dict(success=1, mode="600S", eom=1, bytes=26, payload_bytes=26, payload_file=name,
                   payload_sha256=sha[:16], real=True)
        details["m110a"].update(decoded=1, messages=[row])
        blocks = [dict(block=i, probe_agreement=1., data_agreement=1.) for i in (1, 2)]
        check = dict(exit=0, verdict="content ok", report_bytes=26, report_sha256_prefix=sha[:12],
                     verified_bytes=26, payload_bytes=26, checked_bytes=26, checked_blocks=0,
                     blocks=[], tail="checked", tail_blocks=blocks, window_verdicts={"1": "real", "2": "real"})
        lease = self.q.claim("local")
        for changes in (dict(tail_blocks=blocks[:1], window_verdicts={"1": "real"}),
                        dict(tail_blocks=[dict(blocks[0], block=4), blocks[1]]),
                        dict(tail_blocks=[dict(blocks[0], probe_agreement=42.), blocks[1]]),
                        dict(checked_bytes=1), dict(tail=None), {}):
            row["content"] = dict(check, **changes)
            path.write_bytes(bq.canonical(details))
            self.refresh_artifacts()
            if changes:
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    self.q.publish(lease, self.incoming)
            else:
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
        with wave.open(str(src)) as f:
            recorded["seconds"] = f.getnframes() / 8000
        self.roundtrip(bb, tools, binaries, src, recorded, b"LOCAL D3S FIXTURE", "UNVERIFIED")

    @unittest.skipUnless(os.environ.get("BIGBRAIN_RUNTIME") and os.environ.get("BIGBRAIN_BIN"),
                         "requires the Station #46 runtime and reviewed offline binaries")
    def test_real_flac_and_strict_check(self):
        tools = Path(os.environ["BIGBRAIN_RUNTIME"]).resolve() / "tools"
        sys.path.insert(0, str(tools))
        import bigbrain as bb
        import gale_flac
        from scipy.io import wavfile
        from scipy.signal import resample_poly
        import numpy as np
        binaries = Path(os.environ["BIGBRAIN_BIN"]).resolve()
        data, audio = self.home / "input.bin", self.home / "fixture.wav"
        data.write_bytes(b"MODEM REPLAY BENCH 123 ABCDEFGHIJKL 0123456789")
        subprocess.run([binaries / "modem_tx_wav", "--mode", "600S", "--lead", ".4", "--tail", ".6", data, audio],
                       capture_output=True, check=True, timeout=30)
        rate, x = wavfile.read(audio)
        if rate == 8000:
            x = np.clip(np.rint(resample_poly(x.astype(float), 6, 1)), -32768, 32767).astype("<i2")
        else:
            self.assertEqual(rate, 48000)
        src = self.home / "radio.flac"
        writer = gale_flac.FlacWriter(src, 48000, 1)
        try:
            writer.write(x.tobytes())
        finally:
            writer.close()
        recorded = dict(closed=True, radio="r1", start_utc=self.job["start_utc"], frames=len(x),
                        decode_pending=hashlib.sha256(src.read_bytes()).hexdigest())
        self.roundtrip(bb, tools, binaries, src, recorded, data.read_bytes(), "real")

    @unittest.skipUnless(os.environ.get("BIGBRAIN_SERIAL_CHECK"),
                         "requires the 110D and Appendix C check (Station #63, Modem #78)")
    def test_real_serial_check(self):
        tools = Path(os.environ["BIGBRAIN_RUNTIME"]).resolve() / "tools"
        sys.path.insert(0, str(tools))
        import bigbrain as bb
        binaries = Path(os.environ["BIGBRAIN_BIN"]).resolve()
        data = self.home / "input.bin"
        for waveform, payload in (("110D", b"LOCAL D3S FIXTURE"), ("110B-AppC", b"LOCAL C3200S FIXTURE")):
            if waveform == "110B-AppC":
                self.doCleanups()
                self.setUp()
                data = self.home / "input.bin"
            data.write_bytes(payload)
            src = self.home / "test.wav"
            command = (["m110d_tx", "--wid", "3", "--interleaver", "s", "--rate", "8000", "--lead", ".4",
                        "--tail", ".6", "--text", payload.decode(), "-o"] if waveform == "110D" else
                       ["appc_tx", "--mode", "3200S", "--out-rate", "8000", "--in", data, "--out"])
            subprocess.run([binaries / command[0], *command[1:], src], check=True, capture_output=True, timeout=60)
            recorded = dict(closed=True, radio="r2", start_utc=self.job["start_utc"],
                            decode_pending=hashlib.sha256(src.read_bytes()).hexdigest())
            with wave.open(str(src)) as f:
                recorded["seconds"] = f.getnframes() / 8000
            with self.subTest(waveform=waveform):
                self.roundtrip(bb, tools, binaries, src, recorded, payload, "real")
                stored, = [p for p in self.archive.iterdir() if p.is_dir()]
                report = json.loads((stored / "audio.results.json").read_bytes())
                row, = (report["m110d"]["messages"] if waveform == "110D" else report["appc"]["bursts"])
                print("\nSERIAL", waveform, json.dumps(row["content"], sort_keys=True), flush=True)
                self.assertEqual((row["content"]["verdict"], row["real"]), ("content ok", True))

    def roundtrip(self, bb, tools, binaries, src, recorded, expected, assurance):
        job, spec, context = bb.plan(src, recorded, "test", binaries)
        self.assertGreater(context["source_frames"], 0)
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
        receipt = q.publish(lease, results / "result")
        self.assertEqual(q.publish(lease, results / "result"), receipt)
        result = json.loads((self.archive / key / "result.json").read_text())
        self.assertEqual(result["job"], job)
        good, = [v for v in result["verdicts"] if v["success"]]
        self.assertEqual(good["result"], assurance)
        self.assertEqual((self.archive / key / good["payload_file"]).read_bytes(), expected)


if __name__ == "__main__":
    unittest.main()
