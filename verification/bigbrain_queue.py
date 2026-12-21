# SPDX-License-Identifier: GPL-3.0-or-later
"""Controller-side ownership prototype. No network, fleet commands or station integration."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
import wave

SHA = re.compile("[0-9a-f]{64}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
PAYLOAD = re.compile(r"audio\.(m110a|m110d|appc)\.[1-9][0-9]*\.bin")
RECEIVER = {"110A": "m110a", "110B-AppC": "appc", "110D": "m110d"}
REPORTS = {"audio.results.json", "audio.ale-hard.jsonl", "audio.ale-soft.jsonl"}
JOB_FIELDS = {"site", "radio", "start_utc", "format", "input_sha256", "input_bytes", "profile",
              "profile_sha256", "context_sha256"}
MAX_MANIFEST = 16 << 20
MAX_BUNDLE = 1 << 30


class Stale(Exception):
    """The lease expired, was fenced, or belongs to another attempt."""


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def private(path):
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700,
            "expected an owner-only directory")


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def regular(path, limit=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and (limit is None or st.st_size <= limit), "invalid input file")
        yield stream


def read(path, limit):
    with regular(path, limit) as f:
        b = f.read(limit + 1)
    require(len(b) <= limit, "file grew during read")
    return b


def write(path, data):
    with path.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def verify(src, size, sha, dst=None):
    """Bound reads by the admitted size. Never link a worker inode into the archive."""
    require(type(size) is int and size >= 0 and SHA.fullmatch(sha), "bad artifact description")
    h = hashlib.sha256()
    with regular(src, size) as f:
        tmp = dst.open("xb") if dst else None
        try:
            if tmp:
                os.fchmod(tmp.fileno(), 0o600)
            remaining = size
            while block := f.read(min(1 << 20, remaining + 1)):
                remaining -= len(block)
                require(remaining >= 0, "oversized file")
                h.update(block)
                if tmp:
                    tmp.write(block)
            require(remaining == 0 and h.hexdigest() == sha, "artifact size or digest mismatch")
            if tmp:
                tmp.flush()
                os.fsync(tmp.fileno())
        finally:
            if tmp:
                tmp.close()


def validate_job(job, context, approved):
    require(set(job) == JOB_FIELDS and job["profile"] == "bigbrain-v3" and job["profile_sha256"] == approved,
            "unapproved job or profile")
    require(job["format"] in ("wav", "flac") and LABEL.fullmatch(job["radio"]) and LABEL.fullmatch(job["site"]),
            "bad input description")
    require(job["start_utc"].endswith("Z") and datetime.fromisoformat(job["start_utc"]).tzinfo, "need UTC")
    require(type(job["input_bytes"]) is int and job["input_bytes"] >= 0 and SHA.fullmatch(job["input_sha256"]),
            "invalid source identity")
    fields = {"ale_offset_hz", "overruns", "live"}
    require(set(context) in (fields, fields | {"source_frames"}) and digest(context) == job["context_sha256"],
            "different observation set")
    if "source_frames" in context:
        n = context["source_frames"]
        require(type(n) is int and n >= 0 and (job["input_bytes"] or n == 0), "invalid source frame count")


def check_words(path, count, samples):
    """Read back the declared ALE events, bounding memory even on malformed output."""
    seen = 0
    with regular(path, MAX_BUNDLE) as stream:
        while line := stream.readline(4097):
            require(len(line) <= 4096 and line.endswith(b"\n"), "invalid word line")
            word = json.loads(line)
            require(isinstance(word, dict), "invalid ALE word")
            sample, end = word.get("sample"), word.get("t")
            require(type(sample) is int and 0 <= sample <= samples
                    and type(end) in (int, float) and abs(end - sample / 8000) <= .000501
                    and isinstance(word.get("word"), str) and re.fullmatch("[0-9a-fA-F]{6}", word["word"])
                    and isinstance(word.get("type"), str) and word["type"] not in ("", "?"),
                    "invalid or inconsistent ALE word")
            seen += 1
    require(seen == count, "inconsistent word file")


def check_modem_reports(report, manifest, directory):
    """Do not promote a cut, missing check or unaccounted success to a complete result."""
    a, d, c = (report[k] for k in ("m110a", "m110d", "appc"))
    limit = manifest["profile"].get("flags", {}).get("m110d-max-message-s")
    require(type(limit) is int and limit > 0 and d.get("max_message_s") == limit
            and type(d.get("cuts")) is int and d["cuts"] == 0
            and all(row.get("stream_note") != "cut" for row in d["messages"]), "incomplete Appendix D stream")
    require(sum(row.get("acquired") == "1" for row in d["messages"]) == d["acquired"],
            "inconsistent Appendix D acquisitions")
    require(all(row.get("payload_file") or row.get("payload") != "decoded" or row.get("eom") != "1"
                for row in d["messages"]), "missing Appendix D payload")
    require(all(row.get("clean") is row.get("received") and type(row.get("clean")) is bool
                and (not row["clean"] or row.get("eom") is True) for row in c["bursts"]),
            "inconsistent Appendix C evidence")
    successful = [row for row in a["messages"] if row.get("success") == 1]
    acquired = [row for row in d["messages"] if row.get("payload_file")]
    received = [row for row in c["bursts"] if row.get("received")]
    require(len(successful) == a["decoded"] and len(received) == c["received"],
            "inconsistent modem count")
    for name, rows in (("m110a", successful), ("m110d", acquired), ("appc", received)):
        verdicts = [v for v in manifest["verdicts"] if v["success"] and RECEIVER[v["waveform"]] == name]
        require(len(rows) == len(verdicts), "unaccounted modem success")
        for row, verdict in zip(rows, verdicts):
            size = row.get("payload_bytes")
            require(type(size) is int and size > 0, "missing modem byte count")
            if "withheld" in verdict:
                require(size == verdict["withheld"]["payload_bytes"], "inconsistent withheld size")
            else:
                require(row.get("payload_file") == verdict["payload_file"] and size == verdict["payload_bytes"]
                        and row.get("payload_sha256") == verdict["sha256"][:16], "mismatched modem payload")
            if name != "m110a":
                require(verdict.get("result") == "UNVERIFIED", "unsupported modem assurance")
                continue
            check = row.get("content", {})
            n, prefix = check.get("report_bytes"), check.get("report_sha256_prefix")
            require(check.get("exit") == 0 and type(n) is int and 0 < n <= size
                    and isinstance(prefix, str) and re.fullmatch("[0-9a-f]{12}", prefix),
                    "missing 110A checker evidence")
            if "withheld" in verdict:
                require(check.get("verdict") == "content wrong", "inconsistent withheld evidence")
                continue
            require(check.get("verdict") != "content wrong", "unwithheld wrong payload")
            if n == size:
                actual = verdict["sha256"]
            else:
                with regular(directory / verdict["payload_file"], MAX_BUNDLE) as stream:
                    actual = prefix_hash(stream, n)
            require(actual.startswith(prefix), "mismatched 110A checker digest")
            verified = check.get("verdict") == "content ok"
            if verified:
                blocks = len(check.get("blocks", [])) + len(check.get("tail_blocks", []))
                windows = check.get("window_verdicts")
                require(n == size and type(check.get("verified_bytes")) is int
                        and check["verified_bytes"] == check.get("payload_bytes") == size and blocks > 0
                        and windows == {str(i + 1): "real" for i in range(blocks)},
                        "incomplete 110A verification")
            require(verdict.get("result") == ("real" if verified else "UNVERIFIED"), "invalid 110A assurance")


def prefix_hash(stream, n):
    h = hashlib.sha256()
    while n:
        block = stream.read(min(n, 1 << 20))
        require(block, "short checked payload")
        h.update(block)
        n -= len(block)
    return h.hexdigest()


def bundle(directory, job, target=None):
    """Validate the v3 whitelist. Copy only regular, declared and verified files."""
    private(directory)
    raw = read(directory / "result.json", MAX_MANIFEST)
    m = json.loads(raw)
    require(raw == canonical(m) + b"\n", "noncanonical manifest")
    require(m["schema"] == "bigbrain-result/1" and m["archive_only"] is True, "not archive evidence")
    require(m["job"] == job and m["job_id"] == digest(job) and digest(m["profile"]) == job["profile_sha256"]
            and digest(m["context"]) == job["context_sha256"], "result belongs to a different job")
    files = {}
    total = len(raw)
    for a in m["artifacts"]:
        name = a["file"]
        require((name in REPORTS or PAYLOAD.fullmatch(name)) and name not in files, "unknown or duplicate artifact")
        require(type(a["bytes"]) is int and a["bytes"] >= 0, "invalid size")
        total += a["bytes"]
        require(total <= MAX_BUNDLE, "bundle too large")
        files[name] = (a["bytes"], a["sha256"])
    require({p.name for p in directory.iterdir()} == set(files) | {"result.json"}, "unexpected bundle contents")
    payloads = {}
    successes = dict.fromkeys(RECEIVER.values(), 0)
    for v in m["verdicts"]:
        require(type(v.get("success")) is int and v["success"] in (0, 1), "invalid payload outcome")
        receiver = RECEIVER.get(v.get("waveform"))
        require(receiver and (v["success"] or "withheld" not in v), "invalid payload verdict")
        successes[receiver] += v["success"]
        if v["success"] and "payload_file" not in v:
            withheld = v.get("withheld")
            require(v.get("waveform") == "110A" and v.get("result") == "content wrong"
                    and isinstance(withheld, dict) and type(withheld.get("payload_bytes")) is int
                    and withheld["payload_bytes"] > 0 and isinstance(withheld.get("why"), str)
                    and withheld["why"].strip(), "missing payload evidence")
        if "payload_file" in v:
            name = v["payload_file"]
            match = PAYLOAD.fullmatch(name)
            require(match and match[1] == receiver and v["success"] == 1 and "withheld" not in v
                    and v.get("result") != "content wrong" and name not in payloads
                    and type(v.get("payload_bytes")) is int and v["payload_bytes"] > 0,
                    "invalid payload reference")
            payloads[name] = (v["payload_bytes"], v["sha256"])
    require(payloads == {k: a for k, a in files.items() if k not in REPORTS}, "unbound payload")
    counts = m["passes"]
    samples = m["samples_8k"]
    require(type(samples) is int and samples >= 0, "bad sample count")
    if "source_frames" in m["context"]:
        frames = m["context"]["source_frames"]
        require(samples == (frames if job["format"] == "wav" else (frames + 5) // 6),
                "inconsistent source frame count")
    if m["outcome"] == "empty-audio":
        require(not counts and not files and not m["verdicts"] and m["samples_8k"] == 0, "invalid empty result")
    else:
        require(set(counts) == {"m110a", "appc", "m110d", "hard", "soft"} and REPORTS <= files.keys()
                and all(type(n) is int and n >= 0 for n in counts.values()), "missing pass or report")
        require(m["samples_8k"] >= 8000 and SHA.fullmatch(m["pcm_wav_sha256"]), "missing PCM evidence")
        expected = "decoded" if payloads or counts["hard"] or counts["soft"] else "no-decodes"
        require(m["outcome"] == expected, "inconsistent result")
    for name, (size, sha) in files.items():
        verify(directory / name, size, sha, target / name if target else None)
    if counts:
        report = json.loads(read((target or directory) / "audio.results.json", MAX_MANIFEST))
        require(report["m110a"]["checks_failed"] == 0 and report["m110d"]["exit"] == 0
                and report["appc"]["ok"] is True, "unsuccessful receiver pass")
        for name, counter in (("m110a", "decoded"), ("m110d", "acquired"), ("appc", "received")):
            # Acquisitions (D) can include an incomplete burst. Never allow
            # more successful verdicts than the corresponding receiver saw.
            require(type(report[name][counter]) is int and report[name][counter] == counts[name]
                    and successes[name] <= counts[name], "inconsistent modem count")
        check_modem_reports(report, m, target or directory)
        for tag in ("hard", "soft"):
            p = report["ale"][tag]
            require(p["exit"] == 0 and p["words"] == counts[tag], "inconsistent ALE pass")
            check_words((target or directory) / f"audio.ale-{tag}.jsonl", counts[tag], m["samples_8k"])
    if target:
        write(target / "result.json", raw)
        sync_dir(target)
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Lease:
    job_id: str
    worker: str
    token: str
    expires: float


class Queue:
    """Use one connection per controller process, on its local disk only."""

    def __init__(self, root, archive, store_id, approved, *, create=False, clock=time.time):
        private(root)
        require(SHA.fullmatch(store_id) and SHA.fullmatch(approved), "expected provisioned identities")
        self.root, self.archive, self.store_id, self.approved = root, archive, store_id, approved
        self.clock = clock
        db = root / "jobs.sqlite"
        if create:
            with self.store():
                pass
            (root / "inputs").mkdir(mode=0o700)
            write(db, b"")
        private(root / "inputs")
        require(stat.S_ISREG(db.lstat().st_mode), "no local ledger")
        self.db = sqlite3.connect(db, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        if create:
            with self.transaction() as c:
                c.execute("CREATE TABLE settings (store TEXT, profile TEXT, paused INTEGER)")
                c.execute("INSERT INTO settings VALUES (?, ?, 0)", (store_id, approved))
                c.execute("""CREATE TABLE jobs (
                    id TEXT PRIMARY KEY, job BLOB NOT NULL, context BLOB NOT NULL, submitted REAL,
                    state TEXT, attempts INTEGER DEFAULT 0, worker TEXT, token TEXT, until REAL,
                    temp TEXT, receipt TEXT)""")
            sync_dir(root)
        if tuple(self.db.execute("SELECT store, profile FROM settings").fetchone()) != (store_id, approved):
            self.close()
            raise ValueError("wrong archive or profile for this queue")

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @contextmanager
    def store(self):
        # Pin the directory before checking its independently provisioned ID.
        # Unmounting must never redirect writes into the local mount point.
        fd = os.open(self.archive, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            base = Path(f"/proc/self/fd/{fd}")
            st = os.fstat(fd)
            require(st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700, "invalid archive owner or mode")
            require(read(base / ".store-id", 65) == (self.store_id + "\n").encode(), "wrong result store")
            yield base
        finally:
            os.close(fd)

    def submit(self, job, context, source, *, closed):
        require(closed is True, "open input")
        validate_job(job, context, self.approved)
        key = digest(job)
        inputs = self.root / "inputs"
        saved = inputs / job["input_sha256"]
        if saved.exists():
            verify(source, job["input_bytes"], saved.name)
        else:
            with tempfile.TemporaryDirectory(dir=inputs) as tmp:
                copy = Path(tmp) / "source"
                verify(source, job["input_bytes"], saved.name, copy)
                try:
                    os.link(copy, saved)  # never replace an earlier submitter's bytes
                except FileExistsError:
                    pass
                sync_dir(inputs)
        verify(saved, job["input_bytes"], saved.name)
        with self.transaction() as c:
            c.execute("""INSERT OR IGNORE INTO jobs(id, job, context, submitted, state)
                         VALUES (?, ?, ?, ?, 'queued')""", (key, canonical(job), canonical(context), self.clock()))
        return key

    def claim(self, worker):
        require(LABEL.fullmatch(worker), "bad worker label")
        with self.store(), self.transaction() as c:
            if c.execute("SELECT paused FROM settings").fetchone()[0]:
                return None
            now = self.clock()
            c.execute("""UPDATE jobs SET state=CASE WHEN attempts >= 3 THEN 'failed' ELSE 'queued' END
                         WHERE state='leased' AND until <= ?""", (now,))
            row = c.execute("SELECT id FROM jobs WHERE state='queued' ORDER BY submitted, id LIMIT 1").fetchone()
            if row is None:
                return None
            lease = Lease(row[0], worker, secrets.token_hex(32), now + 4500)
            c.execute("""UPDATE jobs SET state='leased', attempts=attempts+1, worker=?, token=?, until=?
                         WHERE id=?""", (worker, lease.token, lease.expires, lease.job_id))
            return lease

    def owner(self, lease, retry=False):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (lease.job_id,)).fetchone()
        if not row or (row["token"], row["worker"]) != (lease.token, lease.worker):
            raise Stale
        if retry and row["state"] in ("publishing", "done"):
            return row
        if row["state"] != "leased" or row["until"] <= self.clock():
            raise Stale
        return row

    def export(self, lease, destination):
        """Build the one private attempt package for the controller's trusted transport."""
        row = self.owner(lease)
        job, ctx = json.loads(row["job"]), json.loads(row["context"])
        destination.mkdir(mode=0o700)
        source = destination / ("audio." + job["format"])
        verify(self.root / "inputs" / job["input_sha256"], job["input_bytes"], job["input_sha256"], source)
        side = dict(closed=True, decode_pending=job["input_sha256"], start_utc=job["start_utc"],
                    radio=job["radio"], ale_offset_hz=ctx["ale_offset_hz"], overruns=ctx["overruns"],
                    fallback_live=ctx["live"])
        if "source_frames" in ctx:
            side["frames"] = ctx["source_frames"]
        write(destination / "audio.json", canonical(side))
        return job, source

    def fail(self, lease):
        with self.transaction() as c:
            row = self.owner(lease)
            c.execute("UPDATE jobs SET state=? WHERE id=?",
                      ("failed" if row["attempts"] >= 3 else "queued", lease.job_id))

    def pause(self, paused=True, fence=False):
        with self.transaction() as c:
            c.execute("UPDATE settings SET paused=?", (int(paused),))
            if paused and fence:
                c.execute("""UPDATE jobs SET state=CASE WHEN attempts >= 3 THEN 'failed' ELSE 'queued' END
                             WHERE state='leased'""")

    def publish(self, lease, incoming):
        row = self.owner(lease, retry=True)
        job = json.loads(row["job"])
        if row["state"] != "leased":
            # Retry after a lost reply. Do not accept different bytes, even from the winner.
            require(bundle(incoming, job) == row["receipt"], "different result for committed job")
            return self.finish(lease.job_id)
        saved = self.root / "inputs" / job["input_sha256"]
        verify(saved, job["input_bytes"], saved.name)
        with self.store() as base:
            stage = Path(tempfile.mkdtemp(prefix=".incoming-", dir=base))
            try:
                receipt = bundle(incoming, job, stage)
                require(bundle(stage, job) == receipt, "stage failed readback")
                result = json.loads(read(stage / "result.json", MAX_MANIFEST))
                outcome = result["outcome"]
                if job["input_bytes"] == 0:
                    require(outcome == "empty-audio", "nonempty result for empty input")
                elif job["format"] == "wav":
                    with wave.open(str(saved)) as f:
                        frames = f.getnframes()
                        require((f.getnchannels(), f.getframerate(), f.getsampwidth()) == (1, 8000, 2),
                                "invalid scanner format")
                    require(frames == result["samples_8k"], "false empty or inconsistent WAV sample count")
                    if not frames:
                        # DataCapture writes a canonical 44-byte empty PCM WAV.
                        require(job["input_bytes"] == 44, "unexpected bytes in empty scanner recording")
                else:
                    require(outcome != "empty-audio", "unexpected empty recording")
                    with regular(saved) as f:
                        header = f.read(26)
                    require(len(header) == 26 and header[:4] == b"fLaC", "invalid FLAC header")
                    total = int.from_bytes(header[18:26], "big") & ((1 << 36) - 1)
                    expected = result["context"].get("source_frames", total)
                    require(expected > 0 and (not total or total == expected)
                            and (expected + 5) // 6 == result["samples_8k"], "inconsistent FLAC sample count")
                sync_dir(base)
                with self.transaction() as c:
                    self.owner(lease)  # recheck after all copying, under the writer lock
                    c.execute("UPDATE jobs SET state='publishing', temp=?, receipt=? WHERE id=?",
                              (stage.name, receipt, lease.job_id))
            except BaseException:
                # Never remove a directory referenced by a durable publish intent.
                if not self.db.execute("SELECT 1 FROM jobs WHERE temp=?", (stage.name,)).fetchone():
                    shutil.rmtree(stage)
                raise
        return self.finish(lease.job_id)

    def finish(self, key):
        """Resume on either side of the one directory rename. No other writer may replace a result."""
        with self.store() as base, self.transaction() as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            require(row and row["state"] in ("publishing", "done"), "no publish intent")
            job = json.loads(row["job"])
            final = base / key
            if row["state"] == "publishing" and not os.path.lexists(final):
                stage = base / row["temp"]
                require(bundle(stage, job) == row["receipt"], "unverified stage")
                os.rename(stage, final)
            require(bundle(final, job) == row["receipt"], "published digest mismatch")
            sync_dir(base)
            c.execute("UPDATE jobs SET state='done', temp=NULL WHERE id=?", (key,))
            return row["receipt"]

    def recover(self):
        keys = self.db.execute("SELECT id FROM jobs WHERE state='publishing'").fetchall()
        for row in keys:
            self.finish(row["id"])

    def metrics(self):
        counts = dict.fromkeys(("queued", "leased", "publishing", "done", "failed"), 0)
        counts.update(dict(self.db.execute("SELECT state, count(*) FROM jobs GROUP BY state")))
        now = self.clock()
        row = self.db.execute("""SELECT COALESCE(sum(attempts),0),
            COALESCE(sum(state='leased' AND until <= ?),0),
            min(CASE WHEN state NOT IN ('done','failed') THEN submitted END) FROM jobs""", (now,)).fetchone()
        counts.update(attempts=row[0], expired=row[1], oldest_s=0 if row[2] is None else max(0, now - row[2]),
                      paused=bool(self.db.execute("SELECT paused FROM settings").fetchone()[0]))
        return counts
