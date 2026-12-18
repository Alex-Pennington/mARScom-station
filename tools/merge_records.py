#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Merge munin's records into the station's data store, on Gangleri: the second half of
scripts/migrate_munin_records.sh, which copies them here first (everything stays on
Gangleri; munin is only extra compute, Alex 2026-11-26).

  merge_records.py --staging DIR --store G [--skip-words-before YYYY-MM-DD] [--summary]

DIR holds the copies: words.jsonl (munin's), also-words/*.jsonl (other word logs of the same
days, uror's archive), lqa.sqlite, captures/, and MANIFEST.sha256 (sha256sum's format, paths
relative to DIR) when the migration wrote one. G is the station's directory on the store
(/srv/greybeard-store/greybeard-ale/gangleri).

  manifest  every file it lists is checked against its sha256 first; a mismatch fails the run.
  words     the union of words.jsonl and also-words/*.jsonl, each line once (the same text is the
            same line). A line goes to the UTC day of its "unix" (a line without one goes with the
            line before it in its file), the day the scanner's day log (tools/daylog.py, by the
            UTC time it writes) would have filed it under. --skip-words-before: lines of an
            earlier day are left out, and counted. A line is not added when the store has the
            same word, in that day's file or the days either side: same channel ("khz"), start
            ("unix") within half a word (0.196 s), as ale-scan's ledger has it; a line without
            both is the same only when it is the same text. A past day's file is rewritten in
            time order (temporary file, synced, renamed, directory synced); today's is only
            appended to, in time order, since the scanner's day log may be writing it.
  lqa       G/lqa/lqa.sqlite gets the rows it lacks (tools/lqa_db.py --merge-from), once.
  captures  into G/captures as tools/store_catchup.py moves captures (copied, synced, checked by
            size and sha256, linked in, the staged copy then deleted). A capture of which a file
            is already there under its own name with the same sha256 (an earlier run) has its
            files placed under their own names only, never as a .dupN copy.

Then it checks: every line of the union is in the store's day files, every LQA word and
transmission of munin's is in the station's database, and every capture's sha256 matches.
Prints one JSON object of counts and "ok" (no names: capture names carry frequencies), then
with --summary one "summary:" line per kind; exit 0 only when every check passed. The staged
word logs and lqa.sqlite are removed only then.
"""
import argparse
import fcntl
import bisect
import hashlib
import importlib.util
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sc = load("store_catchup")
lqa = load("lqa_db")


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def day_of(t):
    return time.strftime("%Y%m%d", time.gmtime(t))


SLOT_S = 0.196


def word_key(line):
    try:
        w = json.loads(line)
        return float(w["khz"]), float(w["unix"])
    except (ValueError, KeyError, TypeError):
        return None


class Seen:
    """Words already filed: per channel, their start times sorted (a lookup is a bisection);
    other lines by their text."""

    def __init__(self):
        self.by, self.text = {}, set()

    def add(self, line):
        k = word_key(line)
        if k is None:
            self.text.add(line)
        else:
            bisect.insort(self.by.setdefault(round(k[0] * 1000), []), k[1])

    def has(self, line):
        k = word_key(line)
        if k is None:
            return line in self.text
        v = self.by.get(round(k[0] * 1000), [])
        i = bisect.bisect_left(v, k[1] - SLOT_S)
        return i < len(v) and v[i] < k[1] + SLOT_S


def day_shift(day, n):
    t = time.mktime(time.strptime(day, "%Y%m%d")) + n * 86400 + 43200
    return time.strftime("%Y%m%d", time.localtime(t))


def read_words(src):
    """[(day, line)] of a word log: a line without a time goes with the line before it."""
    with open(src, encoding="utf-8", errors="surrogateescape") as f:
        lines = [l.rstrip("\n") for l in f if l.strip()]
    out, last = [], None
    for l in lines:
        t = sc.line_time(l)
        d = day_of(t) if t is not None else last
        if d is None:
            d = day_of(os.path.getmtime(src))
        last = d
        out.append((d, l))
    return out


def time_order(lines):
    """LINES in time order; a line without a time stays after the line before it."""
    keyed, t_prev = [], float("-inf")
    for i, l in enumerate(lines):
        t = sc.line_time(l)
        t_prev = t if t is not None else t_prev
        keyed.append((t_prev, i, l))
    keyed.sort()
    return [l for _, _, l in keyed]


def merge_words(sources, prefix, today, skip_before=None):
    """Merge the union of the word logs SOURCES into the day files PREFIX-YYYYMMDD.jsonl."""
    n = dict(sources=len(sources), lines=0, skipped_old=0, union=0, same_word_in_union=0,
             already=0, added=0, present=0, days=0)
    by_day, exact = {}, set()
    for src in sources:
        for d, l in read_words(src):
            n["lines"] += 1
            if skip_before and d < skip_before:
                n["skipped_old"] += 1
                continue
            if l in exact:
                continue
            exact.add(l)
            by_day.setdefault(d, []).append(l)
    n["union"] = len(exact)
    n["days"] = len(by_day)
    d_dir = os.path.dirname(prefix)
    os.makedirs(d_dir, exist_ok=True)

    def read(path):
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            return [l.rstrip("\n") for l in f if l.strip()]

    for day, new in sorted(by_day.items()):
        path = f"{prefix}-{day}.jsonl"
        have = read(path)
        seen = Seen()
        for l in have:
            seen.add(l)
        for other in (day_shift(day, -1), day_shift(day, 1)):  # a word filed either side of midnight
            for l in read(f"{prefix}-{other}.jsonl"):
                seen.add(l)
        ours = Seen()   # the union's own lines: distinct text, so kept, but counted
        extra = []
        for l in new:
            if ours.has(l):
                n["same_word_in_union"] += 1
            ours.add(l)
            if seen.has(l):
                n["already"] += 1
            else:
                extra.append(l)
        if not extra:
            continue
        n["added"] += len(extra)
        if day >= today:
            # The scanner's day log may have this file open for appending: append only.
            with open(path, "a", encoding="utf-8", errors="surrogateescape") as o:
                fcntl.flock(o.fileno(), fcntl.LOCK_EX)   # the lock daylog.py takes for each line
                try:
                    for l in time_order(extra):
                        o.write(l + "\n")
                    o.flush()
                    os.fsync(o.fileno())
                finally:
                    fcntl.flock(o.fileno(), fcntl.LOCK_UN)
            continue
        tmp = os.path.join(d_dir, "." + os.path.basename(path) + ".catchup")
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as o:
            for l in time_order(have + extra):
                o.write(l + "\n")
            o.flush()
            os.fsync(o.fileno())
        os.rename(tmp, path)
        sc.fsync_dir(d_dir)
    # Check: every line of the union is in a day file (its day or the days either side).
    for day, new in by_day.items():
        seen = Seen()
        for dd in (day_shift(day, -1), day, day_shift(day, 1)):
            for l in read(f"{prefix}-{dd}.jsonl"):
                seen.add(l)
        n["present"] += sum(1 for l in new if seen.has(l))
    return n


def check_manifest(staging):
    """{kind: {files, bytes, verified}} from DIR/MANIFEST.sha256, each file's sha256 checked
    now; None when there is no manifest."""
    path = os.path.join(staging, "MANIFEST.sha256")
    if not os.path.exists(path):
        return None
    kinds = {}
    with open(path) as f:
        for line in f:
            want, _, rel = line.rstrip("\n").partition("  ")
            if not rel:
                continue
            kind = ("captures" if rel.startswith("captures/") else
                    "lqa" if rel == "lqa.sqlite" else "words")
            k = kinds.setdefault(kind, dict(files=0, bytes=0, verified=0))
            k["files"] += 1
            p = os.path.join(staging, rel)
            if os.path.isfile(p):
                k["bytes"] += os.path.getsize(p)
                k["verified"] += sha256(p) == want
    return kinds


def move_captures_once(caps, dest, stats, left):
    """Captures into DEST. A stem of which a file is there already under its own name with the
    same sha256 (an earlier run) goes in under its own names only: never a .dupN copy of it."""
    os.makedirs(dest, exist_ok=True)
    stems = {}
    for name in sorted(os.listdir(caps)):
        if not name.startswith(".") and os.path.isfile(os.path.join(caps, name)):
            stems.setdefault(sc.split_stem(name)[0], []).append(name)
    for stem, files in stems.items():
        if not any(os.path.isfile(os.path.join(dest, x)) and sha256(os.path.join(dest, x)) == sha256(os.path.join(caps, x))
                   for x in files):
            continue
        for name in sorted(files, key=lambda x: (not x.endswith(".wav"), x == stem + ".json")):
            try:
                if not sc.move_one(caps, dest, name, os.path.join(dest, name), stats):
                    left.append(stem)
                    break
            except OSError:
                left.append(stem)
                break
    if left:
        return   # the rest would go in as .dupN beside a capture that did not check out: a failed run
    sc.move_captures(caps, dest, stats, left, settle=False)


def summary(out, skip_before=None):
    """One line per kind: files, bytes, verified, and what the merge did with them."""
    m = out.get("manifest") or {}

    def head(kind, what):
        k = m.get(kind)
        if k is None:
            return f"summary: {what}: (no manifest)"
        return f"summary: {what}: {k['files']} file(s), {k['bytes']} bytes, {k['verified']} verified"
    lines = []
    w = out.get("words")
    if w is not None:
        before = f" before {skip_before}" if skip_before else ""
        lines.append(head("words", "words") +
                     f"; {w['lines']} line(s) read from {w['sources']} log(s), {w['skipped_old']}{before} skipped,"
                     f" {w['union']} in the union ({w['same_word_in_union']} the same word as another, kept),"
                     f" {w['added']} added, {w['already']} already filed, {w['present']}/{w['union']} present"
                     f" over {w['days']} day(s)")
    q = out.get("lqa")
    if q is not None:
        lines.append(head("lqa", "lqa rows") +
                     f"; added {q['transmissions']} transmission(s), {q['words']} word(s), {q['lqa_reports']}"
                     f" report(s); {q['skipped']} transmission(s) already there; {q['missing']} missing")
    c = out.get("captures")
    if c is not None:
        lines.append(head("captures", "captures") +
                     f"; {c['verified']}/{c['files']} on the store by sha256 ({c['moved']} placed now,"
                     f" {c['repeats']} already there), {c['left']} left")
    lines.append(f"summary: ok={str(out['ok']).lower()}")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--staging", required=True)
    ap.add_argument("--store", required=True)
    ap.add_argument("--today", help="test: today's UTC day, YYYYMMDD")
    ap.add_argument("--skip-words-before", metavar="YYYY-MM-DD",
                    help="leave out word lines of a UTC day before this one (counted)")
    ap.add_argument("--summary", action="store_true", help='after the JSON, one "summary:" line per kind')
    ap.add_argument("--lock", default=os.path.join(os.path.dirname(HERE), "local", ".catchup-words.lock"),
                    help="the words catch-up lock, held while the day files are merged (default %(default)s)")
    a = ap.parse_args(argv)
    skip = None
    if a.skip_words_before:
        try:
            skip = time.strftime("%Y%m%d", time.strptime(a.skip_words_before, "%Y-%m-%d"))
        except ValueError:
            ap.error("--skip-words-before takes YYYY-MM-DD")
    today = a.today or day_of(time.time())
    out, ok = {}, True
    man = check_manifest(a.staging)
    if man is not None:
        out["manifest"] = man
        ok = all(k["verified"] == k["files"] for k in man.values())
    if not ok:
        out["ok"] = False
        print(json.dumps(out))
        if a.summary:
            print("\n".join(summary(out, a.skip_words_before)))
        return 1
    w = os.path.join(a.staging, "words.jsonl")
    also = os.path.join(a.staging, "also-words")
    sources = [w] if os.path.exists(w) else []
    if os.path.isdir(also):
        sources += [os.path.join(also, n) for n in sorted(os.listdir(also))
                    if n.endswith(".jsonl") and not n.startswith(".")]
    if sources:
        # The catch-up's lock (tools/store_catchup.py runs under it): never both on the day files.
        os.makedirs(os.path.dirname(a.lock) or ".", exist_ok=True)
        with open(a.lock, "a") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            out["words"] = merge_words(sources, os.path.join(a.store, "words", "words"), today, skip)
        ok = ok and out["words"]["present"] == out["words"]["union"]
    db = os.path.join(a.staging, "lqa.sqlite")
    if os.path.exists(db):
        os.makedirs(os.path.join(a.store, "lqa"), exist_ok=True)
        out["lqa"] = lqa.merge_from(os.path.join(a.store, "lqa", "lqa.sqlite"), db)
        ok = ok and out["lqa"]["missing"] == 0
    caps = os.path.join(a.staging, "captures")
    if os.path.isdir(caps):
        want = {n: sha256(os.path.join(caps, n)) for n in os.listdir(caps)
                if not n.startswith(".") and os.path.isfile(os.path.join(caps, n))}
        dest = os.path.join(a.store, "captures")
        stats, left = dict(files=0, repeats=0, words=0, days=0), []
        if want:
            move_captures_once(caps, dest, stats, left)
        on_store = {}
        for n in os.listdir(dest) if os.path.isdir(dest) else []:
            if not n.startswith(".") and os.path.isfile(os.path.join(dest, n)):
                on_store.setdefault(sha256(os.path.join(dest, n)), n)
        verified = sum(1 for h in want.values() if h in on_store)
        # Counts only: a capture's name carries its channel frequency.
        out["captures"] = {"files": len(want), "verified": verified, "moved": stats["files"],
                           "repeats": stats["repeats"], "left": len(left)}
        ok = ok and verified == len(want) and not left
    out["ok"] = ok
    if ok:
        for p in sources + [db]:
            if os.path.exists(p):
                os.unlink(p)
    print(json.dumps(out))
    if a.summary:
        print("\n".join(summary(out, a.skip_words_before)))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
