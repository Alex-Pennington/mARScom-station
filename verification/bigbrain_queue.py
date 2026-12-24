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
import struct
import tempfile
import time

SHA = re.compile("[0-9a-f]{64}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
PAYLOAD = re.compile(r"audio\.(m110a|m110d|appc)\.[1-9][0-9]*\.bin")
RECEIVER = {"110A": "m110a", "110B-AppC": "appc", "110D": "m110d"}
REPORTS = {"audio.results.json", "audio.ale-hard.jsonl", "audio.ale-soft.jsonl"}
CHECKED_MODE = re.compile(r"(150|300|600|1200|2400)[SL]")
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


def source_samples(saved, job, context):
    """Check the retained container independently of the worker's sample count.

    Read only headers here. Decoding all FLAC frames and checking their
    stream checksum remain the paired receiver's responsibility.
    """
    size = job["input_bytes"]
    if not size:
        return 0
    with regular(saved, size) as f:
        if job["format"] == "wav":
            head = f.read(12)
            require(head[:4] == b"RIFF" and head[8:] == b"WAVE"
                    and int.from_bytes(head[4:8], "little") + 8 == size, "invalid WAV extent")
            fmt, frames = False, None
            while f.tell() < size:
                chunk = f.read(8)
                require(len(chunk) == 8, "truncated WAV header")
                tag, length = struct.unpack("<4sI", chunk)
                end = f.tell() + length + (length & 1)
                require(end <= size, "truncated WAV chunk")
                if tag == b"fmt ":
                    require(not fmt and length >= 16 and f.read(16) == struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16),
                            "invalid scanner format")
                    fmt = True
                elif tag == b"data":
                    require(fmt and frames is None and length % 2 == 0, "invalid scanner data")
                    frames = length // 2
                f.seek(end)
            require(frames is not None and (frames or size == 44), "missing or invalid empty WAV data")
            return frames

        head = f.read(42)
        require(len(head) == 42 and head[:4] == b"fLaC" and head[4] & 127 == 0
                and int.from_bytes(head[5:8], "big") == 34, "invalid FLAC STREAMINFO")
        info = int.from_bytes(head[18:26], "big")
        require(info >> 44 == 48000 and (info >> 36) & 31 == 15, "invalid radio recording format")
        total = info & ((1 << 36) - 1)
        expected = context.get("source_frames", total)
        require(expected > 0 and (not total or total == expected), "inconsistent FLAC sample count")
        # Skip all optional metadata. A STREAMINFO total alone cannot
        # establish that even one compressed frame is present.
        last = head[4] & 128
        while not last:
            meta = f.read(4)
            require(len(meta) == 4 and 0 < (meta[0] & 127) < 127, "invalid FLAC metadata")
            last = meta[0] & 128
            f.seek(int.from_bytes(meta[1:4], "big"), os.SEEK_CUR)
        require(f.read(2) in (b"\xff\xf8", b"\xff\xf9"), "missing first FLAC frame")
        return (expected + 5) // 6


def check_words(path, count, samples, stats, gaps):
    """Read back the declared ALE events, bounding memory even on malformed output."""
    seen, hit, types = 0, 0, {}
    # Same half-open window as gale_rx.overlapping. Legacy timestamps
    # with no explicit loss interval carry a second of slack on each side.
    windows = [gap.get("window_s") or (gap["s"] - 1, gap["s"] + 1 + (gap.get("ms") or 0) / 1000)
               for gap in gaps]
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
            types[word["type"]] = types.get(word["type"], 0) + 1
            start, stop = (sample - 3136) / 8000, sample / 8000
            hit += any(lo < stop and start < hi for lo, hi in windows)
    require(seen == count and stats.get("types") == types and stats.get("words_in_overrun") == hit,
            "inconsistent ALE word count, types or loss attribution")


def check_live(manifest):
    """Repeat v3's first-match join. A second hearing must remain separately accounted for."""
    def mode(record):
        name = record.get("mode") or ""
        if record["waveform"] == "110D":
            m = re.fullmatch(r"WID(\d+) ([A-Za-z])[a-z -]*", name)
            if m:
                return "D" + m[1] + m[2].upper()
        return name.removeprefix("C") if record["waveform"] == "110B-AppC" else name

    remaining = list(manifest["context"]["live"])
    for record in manifest["verdicts"]:
        event = None
        if record.get("sha256"):
            for i, item in enumerate(remaining):
                if (item["sha256"] == record["sha256"] and item["waveform"] == record["waveform"]
                        and item.get("bytes") in (None, record.get("payload_bytes"))
                        and mode(item) == mode(record)):
                    event = remaining.pop(i)
                    break
        require(record.get("sources") == (["archive", "live"] if event else ["archive"])
                and record.get("live") == event, "inconsistent live attribution")
    require(manifest.get("live_only") == remaining, "unaccounted or unexpected live observation")


def check_d_payload(row, verdict, size):
    """Recheck the station's D stream admission metadata after transport."""
    wid, interleaver = row.get("wid", ""), row.get("interleaver")
    try:
        start, end = float(row["stream_start_s"]), float(row["stream_end_s"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("missing Appendix D interval") from None
    require(row.get("acquired") == "1" and row.get("payload") == "decoded" and row.get("eom") == "1"
            and row.get("dcd") == "1" and row.get("wid_checksum") == "ok" and row.get("bytes") == str(size)
            and 0 <= start < end < float("inf") and isinstance(wid, str) and re.fullmatch(r"[0-9]|1[0-3]", wid)
            and interleaver in ("ultra-short", "short", "medium", "long")
            and (wid, interleaver) != ("0", "ultra-short")
            and verdict.get("mode") == f"WID{wid} {interleaver}" and verdict.get("eom") == 1,
            "inconsistent Appendix D payload")


def check_verified_blocks(check, mode, size):
    """A real 110A claim needs every expected row, even if a whole row/verdict pair vanished."""
    require(isinstance(mode, str) and CHECKED_MODE.fullmatch(mode),
            "incomplete 110A verification mode")
    bits = int(mode[:-1]) * (48 if mode.endswith("L") else 6) // 10
    # The helper counts whole blocks in bytes, then accounts for EOM
    # (32 bits) and coder flush (144 bits) using exact interleaver bits.
    whole, remainder = divmod(size, bits // 8)
    total = (size * 8 + 32 + 144 + bits - 1) // bits
    blocks, tails = check.get("blocks"), check.get("tail_blocks", [])
    require(isinstance(blocks, list) and isinstance(tails, list) and len(blocks) == whole
            and check.get("checked_blocks") == whole and check.get("checked_bytes") == size,
            "incomplete 110A verification length")
    if tails:
        require(check.get("tail") == "checked" and whole + len(tails) == total
                and [b.get("block") for b in tails] == list(range(whole + 1, total + 1)),
                "incomplete 110A verification tail")
    else:
        if check.get("tail") == "covered by the blocks":
            require(total <= whole, "incomplete 110A verification coverage")
        else:
            require(check.get("tail") in (None, "not checked") and not remainder,
                    "incomplete 110A verification coverage")
    rows = blocks + tails
    require(rows and all(type(b.get(k)) in (int, float) and 0 <= b[k] <= 1
                         for b in rows for k in ("probe_agreement", "data_agreement"))
            and check.get("window_verdicts") == {str(i + 1): "real" for i in range(len(rows))},
            "incomplete 110A verification windows")


def check_serial_content(row, verdict, size, required):
    """110D and Appendix C: judge the re-encode record as strictly as 110A's.

    A profile that carries the check requires a record on every decoded burst. A bundle from an
    older profile has none and can only be UNVERIFIED.
    """
    if "content" not in row:
        require(not required, "decoded burst lacks the required check")
        require(verdict.get("result") == "UNVERIFIED" and "withheld" not in verdict, "unsupported modem assurance")
        return
    check = row["content"]
    require(isinstance(check, dict), "missing or mismatched re-encode evidence")
    prefix = check.get("report_sha256_prefix")
    # The row digest is the payload's. For a listed payload it was matched to the file above.
    require(type(check.get("exit")) is int and check["exit"] == 0
            and type(check.get("report_bytes")) is int and check["report_bytes"] == size
            and isinstance(prefix, str) and re.fullmatch("[0-9a-f]{12}", prefix)
            and str(row.get("payload_sha256")).startswith(prefix), "missing or mismatched re-encode evidence")
    require(check.get("verdict") in ("content ok", "content wrong", "content not verifiable")
            and not str(check.get("why", "")).startswith("check failed"), "failed or unknown re-encode check")
    verified, wrong = check["verdict"] == "content ok", check["verdict"] == "content wrong"
    require(row.get("real") is verified, "inconsistent re-encode assurance flag")
    if verified:
        blocks = check.get("blocks")
        require(type(check.get("verified_bytes")) is int and check["verified_bytes"] == check.get("payload_bytes") == size
                and isinstance(blocks, list) and blocks
                and all(isinstance(b, dict) and type(b.get("block")) is int and b.get("verdict") == "real"
                        for b in blocks)
                and [b["block"] for b in blocks] == list(range(1, len(blocks) + 1)),
                "incomplete re-encode verification")
    require(("withheld" in verdict) is wrong, "inconsistent re-encode withholding")
    require(verdict.get("result") == ("content wrong" if wrong else "real" if verified else "UNVERIFIED"),
            "invalid re-encode assurance")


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
            require(verdict.get("bytes", size) == size and
                    (name == "m110d" or row.get("mode") == verdict.get("mode")),
                    "inconsistent payload size or mode")
            if "withheld" in verdict:
                require(size == verdict["withheld"]["payload_bytes"], "inconsistent withheld size")
            else:
                require(row.get("payload_file") == verdict["payload_file"] and size == verdict["payload_bytes"]
                        and row.get("payload_sha256") == verdict["sha256"][:16], "mismatched modem payload")
            if name != "m110a":
                if name == "m110d":
                    check_d_payload(row, verdict, size)
                else:
                    require(verdict.get("eom") is True, "inconsistent Appendix C completion")
                check_serial_content(row, verdict, size,
                                     "reencode_serial.py" in manifest["profile"].get("programs", {}))
                continue
            check = row.get("content", {})
            n, prefix = check.get("report_bytes"), check.get("report_sha256_prefix")
            require(check.get("exit") == 0 and type(n) is int and 0 < n <= size
                    and isinstance(prefix, str) and re.fullmatch("[0-9a-f]{12}", prefix),
                    "missing 110A checker evidence")
            require(check.get("verdict") in {"content wrong", "content ok", "content ok on a prefix",
                    "content ok on the whole blocks only", "content not verifiable", "not checked"}
                    and not str(check.get("why", "")).startswith("check failed"),
                    "failed or unknown 110A check")
            if (n == size and row.get("eom") == 1
                    and CHECKED_MODE.fullmatch(row.get("mode") or "")):
                require(check.get("tail") in ("checked", "covered by the blocks", "not checked"),
                        "missing 110A EOM tail report")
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
            require(row.get("real", verified) is verified, "inconsistent 110A assurance flag")
            if verified:
                require(n == size and type(check.get("verified_bytes")) is int
                        and check["verified_bytes"] == check.get("payload_bytes") == size,
                        "incomplete 110A verification")
                check_verified_blocks(check, row.get("mode"), size)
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
        require(v["success"] or (v.get("result") == "no decode" and "sha256" not in v),
                "invalid failed payload verdict")
        if "content" in v:
            require(v["content"].get("verdict") == v.get("result"), "inconsistent payload result")
        successes[receiver] += v["success"]
        if v["success"] and "payload_file" not in v:
            withheld = v.get("withheld")
            require(v.get("result") == "content wrong"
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
        require(not any(report[name].get("missing") for name in RECEIVER.values())
                and report["m110a"]["checks_failed"] == 0 and report["m110d"]["exit"] == 0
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
            check_words((target or directory) / f"audio.ale-{tag}.jsonl", counts[tag], samples,
                        p, m["context"]["overruns"])
    check_live(m)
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
                require(source_samples(saved, job, result["context"]) == result["samples_8k"],
                        "false empty or inconsistent source sample count")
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
            # A lazy unmount leaves the pinned descriptor on the detached filesystem. Commit only
            # while the configured path still names the directory that holds the publication.
            require(os.path.samefile(base, self.archive), "result store moved during publication")
            c.execute("UPDATE jobs SET state='done', temp=NULL WHERE id=?", (key,))
            return row["receipt"]

    def recover(self):
        keys = self.db.execute("SELECT id FROM jobs WHERE state='publishing' ORDER BY submitted, id").fetchall()
        failed = []
        for row in keys:
            with self.store():  # an absent or wrong store stops the whole pass
                pass
            try:
                self.finish(row["id"])
            except Exception as error:  # that job stays publishing, for investigation
                failed.append(f"{row['id']}: {type(error).__name__}: {error}")
        require(not failed, "unfinished publications: " + "; ".join(failed))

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
