#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Move what the station wrote to its local fallback while the data store was down into the
store, so the core (which reads only the store) sees it. Run at a start where the store has
passed its checks (scripts/ale_scan_gangleri.sh for words and the spool,
scripts/ale_engine_station.sh for captures), before anything writes either side.

  store_catchup.py [--words FALLBACK_PREFIX STORE_PREFIX]
                   [--files FALLBACK_DIR STORE_DIR] ...

Only the fallback directories are read: local/fallback/ holds nothing but what a fallback
wrote, so nothing from before the store is touched.

  --files: every file in FALLBACK_DIR (a spool job's parts and its .words) is copied to
      STORE_DIR/.NAME.catchup, synced, checked against the original (size and sha256),
      linked in as STORE_DIR/NAME (never over a file there) and the directory synced; only
      then is the original deleted.
  --captures: as --files, for captures, each whole and only when it is finished: see
      move_captures below (sidecar written, no verdict pending, nothing open, settled; the
      .dupN choice kept in the store's .dupmap so a late verdict follows its capture). A NAME already in the store with the same
      contents is not copied again (an earlier run stopped after its rename): the original
      is just deleted. A NAME there with other contents goes in as STEM.dupN.REST, STEM being
      the capture's stem (its name up to its "kHz" tag, or up to its last dot), with the same
      N for every file of that capture, so its files still pair. Names starting with "." are
      left alone.
  --words: each FALLBACK_PREFIX-YYYYMMDD.jsonl is merged into STORE_PREFIX-YYYYMMDD.jsonl,
      each line once. A day file the scanner's day log may still write (today's and
      yesterday's) is never replaced: the missing lines are appended to it, under the
      flock(2) tools/daylog.py takes for each line, and synced. An older day file is
      rewritten in time order (the "unix" field; a line without one keeps its place after the
      line before it): a temporary file in the store, synced, renamed over it and the
      directory synced. Then the fallback file is deleted. A run stopped part-way merges
      again next time and drops the repeats.
  --skip-open: leave any fallback file some process has open (a capture being written, a
      day log still writing its fallback file) for a later pass: for the periodic catch-up,
      which runs beside the scanner and the station engine.
  Temporary files an interrupted run left in the store (.*.catchup) are removed first.

Prints one line: "catch-up: N file(s) moved (D repeat(s) dropped), W word line(s) merged from
F day file(s); K left" with why for anything left. Exit 0 when nothing is left, 1 otherwise.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fsync_dir(d):
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_synced(src, tmp):
    with open(src, "rb") as i, open(tmp, "wb") as o:
        for b in iter(lambda: i.read(1 << 20), b""):
            o.write(b)
        o.flush()
        os.fsync(o.fileno())


def clear_temps(d):
    if os.path.isdir(d):
        for n in os.listdir(d):
            if n.startswith(".") and n.endswith(".catchup"):
                os.unlink(os.path.join(d, n))


CAPTURE = re.compile(r"^(\d{8}T\d{6}Z_[^.]*?(?:\.\d+)?kHz(?:\.dup\d+(?=\.|$))?)(.*)$")


def split_stem(name):
    """(stem, rest): a capture's stem holds its dotted tag (src/decode_route.h split_stem)."""
    m = CAPTURE.match(name)
    if m:
        return m.group(1), m.group(2)
    stem, dot, ext = name.rpartition(".")
    return (stem, "." + ext) if dot and stem else (name, "")


def dup_name(d, name, k):
    stem, rest = split_stem(name)
    return os.path.join(d, f"{stem}.dup{k}{rest}")


def move_one(src_dir, dst_dir, name, dst, stats):
    """Copy, sync, check, then place NAME at DST without ever replacing a file there
    (link, which fails on an existing name), then delete the original. Returns True when
    DST holds it (moved now, or there already with the same contents)."""
    src = os.path.join(src_dir, name)
    want = sha256(src)
    if os.path.exists(dst):
        if sha256(dst) != want:
            return False
        stats["repeats"] += 1           # there already, the same: an earlier run got this far
    else:
        tmp = os.path.join(dst_dir, "." + name + ".catchup")
        copy_synced(src, tmp)
        if os.path.getsize(tmp) != os.path.getsize(src) or sha256(tmp) != want:
            os.unlink(tmp)
            raise OSError(0, "the copy did not match")
        try:
            os.link(tmp, dst)
        except FileExistsError:
            os.unlink(tmp)
            return False
        os.unlink(tmp)
        fsync_dir(dst_dir)
        stats["files"] += 1
    os.unlink(src)
    fsync_dir(src_dir)
    return True


def move_files(src_dir, dst_dir, stats, left, skip=frozenset()):
    """Plain files (the spool): each moved, never over a file of other contents (.dupN)."""
    if not os.path.isdir(src_dir):
        return
    os.makedirs(dst_dir, exist_ok=True)
    clear_temps(dst_dir)
    for name in sorted(os.listdir(src_dir)):
        src = os.path.join(src_dir, name)
        if name.startswith(".") or not os.path.isfile(src):
            continue
        if os.path.realpath(src) in skip:
            left.append(f"{name}: open (being written); a later pass")
            continue
        try:
            k = 1
            dst = os.path.join(dst_dir, name)
            while not move_one(src_dir, dst_dir, name, dst, stats):
                k += 1
                dst = dup_name(dst_dir, name, k)
        except OSError as e:
            left.append(f"{name}: {e.strerror or e}")


# ---- captures: whole, finished, and paired -------------------------------------------------
#
# A capture moves only when it is finished and nothing more is coming for it: its sidecar is
# written (STEM.json beside STEM.wav: the engine writes it as the capture closes), no verdict
# is pending (no .STEM.pending, which the engine's hook holds from queueing to verdict, nor
# a STEM.offload marker), no file of it is open by any process, checked right before it
# moves, and none changed in SETTLE_S (a file whose time is in the future, after a clock step
# back, counts as settled once it has not changed over SETTLE_S of monotonic time). Its audio
# goes first and its sidecar last. Files of a capture whose audio went before (a verdict that
# came late) follow it. A capture is (source, stem): --captures moves the station's own
# ("station"), --results the overflow engine's, returned while the store was down ("remote").
# Its STEM.dupN choice is kept in the store's .dupmap, the file the station's FileSink
# (src/decode_route.h DupMap) keeps, under the same lock (an flock on the directory) and rules.

SETTLE_S = 30
KEEP_S = 48 * 3600


def _read_dupmap(d):
    """The entries of D/.dupmap; a line that is not "SOURCE:STEM N TIME" is skipped, counted
    and dropped at the next write."""
    m, bad = {}, 0
    try:
        with open(os.path.join(d, ".dupmap")) as f:
            for line in f:
                p = line.split()
                try:
                    if len(p) != 3 or ":" not in p[0] or not p[0].split(":", 1)[1]:
                        raise ValueError
                    m[p[0]] = (int(p[1]), float(p[2]))
                except ValueError:
                    bad += 1
    except OSError:
        pass
    if bad:
        print(f"store_catchup: {d}/.dupmap: {bad} bad entr{'y' if bad == 1 else 'ies'} skipped", file=sys.stderr)
    return m


def _write_dupmap(d, m):
    now = time.time()
    m = {k: v for k, v in m.items() if now - v[1] <= KEEP_S}
    path = os.path.join(d, ".dupmap")
    if not m:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    tmp = f"{path}.tmp.{os.getpid()}"   # a tmp name of this writer's own
    with open(tmp, "w") as f:
        for k, (n, t) in sorted(m.items()):
            f.write(f"{k} {n} {t:.0f}\n")
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, path)


def dupmap_choose(d, source, stem, files=True):
    """N of STEM.dupN for the capture (SOURCE, STEM) in D (0: the plain stem), as DupMap::choose.
    FILES: a capture's audio or sidecar there holds its N too (off for files of the station's
    that come without their capture, a verdict: they join the station's capture, which has no
    entry when the station wrote it straight into the store)."""
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)   # the flock DupMap takes: on the directory itself
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        m = _read_dupmap(d)
        key = f"{source}:{stem}"
        if key in m:
            return m[key][0]           # a use does not refresh it

        def owned(k):
            # Another source's entry, or a capture's audio or sidecar there.
            if any(kk != key and kk.split(":", 1)[1] == stem and v[0] == k for kk, v in m.items()):
                return True
            if not files:
                return False
            st = f"{stem}.dup{k}" if k else stem
            return os.path.exists(os.path.join(d, st + ".wav")) or os.path.exists(os.path.join(d, st + ".json"))
        n = 0
        if owned(0):
            n = 2
            while owned(n):
                n += 1
        m[key] = (n, time.time())
        _write_dupmap(d, m)
        return n
    finally:
        os.close(fd)


def stem_busy(src_dir, stem, files, settle_s=SETTLE_S):
    """Why the capture STEM may not move now, "future" for a file dated ahead of the clock,
    or None."""
    if os.path.exists(os.path.join(src_dir, f".{stem}.pending")):
        return "its verdict is pending"
    for m in (".offload", ".offload.sent", ".offload.local"):
        if os.path.exists(os.path.join(src_dir, stem + m)):
            return "its verdict is with the overflow engine"
    if stem + ".wav" in files and stem + ".json" not in files:
        return "being recorded (no sidecar yet)"
    held = open_paths()   # checked now, right before it moves
    if any(os.path.realpath(os.path.join(src_dir, n)) in held for n in files):
        return "open (being written)"
    now = time.time()
    ages = [now - os.path.getmtime(os.path.join(src_dir, n)) for n in files]
    if settle_s and any(a < -1 for a in ages):
        return "future"
    if settle_s and any(a < settle_s for a in ages):
        return "changed just now"
    return None


def _state(src_dir, files):
    out = []
    for n in files:
        st = os.stat(os.path.join(src_dir, n))
        out.append((n, st.st_size, st.st_mtime_ns))
    return out


def move_captures(src_dir, dst_dir, stats, left, settle=True, source="station"):
    if not os.path.isdir(src_dir):
        return
    os.makedirs(dst_dir, exist_ok=True)
    clear_temps(dst_dir)
    stems = {}
    for name in sorted(os.listdir(src_dir)):
        if not name.startswith(".") and os.path.isfile(os.path.join(src_dir, name)):
            stems.setdefault(split_stem(name)[0], []).append(name)
    settle_s = SETTLE_S if settle else 0
    ready, future = [], []
    for stem, files in sorted(stems.items()):
        why = stem_busy(src_dir, stem, files, settle_s)
        if why == "future":
            future.append((stem, files, _state(src_dir, files)))
        elif why:
            left.append(f"{stem}: {why}; a later pass")
        else:
            ready.append((stem, files))
    if future:   # dated ahead of the clock: settled once unchanged over SETTLE_S of monotonic time
        t0 = time.monotonic()
        while time.monotonic() - t0 < settle_s:
            time.sleep(min(1.0, settle_s))
        for stem, files, before in future:
            try:
                same = _state(src_dir, files) == before
            except OSError:
                same = False
            why = stem_busy(src_dir, stem, files, 0)
            if same and not why:
                ready.append((stem, files))
            else:
                left.append(f"{stem}: {why or 'changed while it settled'}; a later pass")
    for stem, files in ready:
        # A capture's own audio or sidecar with it: a capture; without (a verdict that came
        # without it, its capture already in the store), the station's files join the
        # station's capture there, as the results writer does.
        whole = stem + ".wav" in files or stem + ".json" in files
        n = dupmap_choose(dst_dir, source, stem, files=whole or source != "station")
        try:
            # The audio first and the sidecar last: the sidecar marks a capture finished, so
            # a pass cut short never leaves audio without it looking like a capture still
            # being recorded (it would wait for good).
            for name in sorted(files, key=lambda x: (not x.endswith(".wav"), x == stem + ".json")):
                rest = split_stem(name)[1]
                dst = os.path.join(dst_dir, f"{stem}.dup{n}{rest}" if n else name)
                if not move_one(src_dir, dst_dir, name, dst, stats):
                    raise OSError(0, f"{os.path.basename(dst)} is there with other contents")
        except OSError as e:
            left.append(f"{stem}: {e.strerror or e}")


def line_time(line):
    try:
        v = json.loads(line).get("unix")
        return float(v) if v is not None else None
    except (ValueError, AttributeError, TypeError):
        return None


def open_paths():
    """Every regular file some process has open (/proc/*/fd), as real paths."""
    seen = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    seen.add(os.path.realpath(f"/proc/{pid}/fd/{fd}"))
                except OSError:
                    pass
        except OSError:
            pass
    return seen


def live_days():
    """Today's and yesterday's UTC day: their files may still be written by the day log."""
    now = time.time()
    return {time.strftime("%Y%m%d", time.gmtime(now)), time.strftime("%Y%m%d", time.gmtime(now - 86400))}


def append_locked(dst, lines):
    """Append the lines of LINES that DST lacks, under the day log's flock, synced."""
    with open(dst, "a+", encoding="utf-8", errors="surrogateescape") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.seek(0)
            text = f.read()
            have = set(text.splitlines())
            f.seek(0, os.SEEK_END)
            if text and not text.endswith("\n"):
                f.write("\n")
            new = [l for l in lines if l not in have]
            for l in new:
                f.write(l + "\n")
            f.flush()
            os.fsync(f.fileno())
            return len(new)
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def merge_words(fb_prefix, store_prefix, stats, left, skip=frozenset()):
    fb_dir, fb_base = os.path.split(fb_prefix)
    st_dir = os.path.dirname(store_prefix)
    if not os.path.isdir(fb_dir):
        return
    os.makedirs(st_dir, exist_ok=True)
    clear_temps(st_dir)
    pat = re.compile(re.escape(fb_base) + r"-(\d{8})\.jsonl$")
    for name in sorted(os.listdir(fb_dir)):
        m = pat.match(name)
        if not m:
            continue
        src = os.path.join(fb_dir, name)
        dst = f"{store_prefix}-{m.group(1)}.jsonl"
        if os.path.realpath(src) in skip:
            left.append(f"{name}: open (being written); a later pass")
            continue
        if m.group(1) in live_days():
            try:
                with open(src, encoding="utf-8", errors="surrogateescape") as f:
                    lines = [l.rstrip("\n") for l in f if l.strip()]
                stats["words"] += append_locked(dst, lines)
                stats["days"] += 1
                os.unlink(src)
                fsync_dir(fb_dir)
            except OSError as e:
                left.append(f"{name}: {e.strerror or e}")
            continue
        try:
            lines, before = [], 0
            for path in (dst, src):
                if os.path.exists(path):
                    with open(path, encoding="utf-8", errors="surrogateescape") as f:
                        lines += [l.rstrip("\n") for l in f if l.strip()]
                if path == dst:
                    before = len(set(lines))
            seen, keyed, t_prev = set(), [], float("-inf")
            for i, l in enumerate(lines):
                if l in seen:
                    continue
                seen.add(l)
                t = line_time(l)
                t_prev = t if t is not None else t_prev
                keyed.append((t_prev, i, l))
            keyed.sort()
            tmp = os.path.join(st_dir, "." + os.path.basename(dst) + ".catchup")
            with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as o:
                for _, _, l in keyed:
                    o.write(l + "\n")
                o.flush()
                os.fsync(o.fileno())
            os.rename(tmp, dst)
            fsync_dir(st_dir)
            os.unlink(src)
            fsync_dir(fb_dir)
            stats["words"] += max(0, len(keyed) - before)
            stats["days"] += 1
        except OSError as e:
            left.append(f"{name}: {e.strerror or e}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--words", nargs=2, metavar=("FALLBACK_PREFIX", "STORE_PREFIX"))
    ap.add_argument("--files", nargs=2, action="append", default=[], metavar=("FALLBACK_DIR", "STORE_DIR"))
    ap.add_argument("--captures", nargs=2, action="append", default=[], metavar=("FALLBACK_DIR", "STORE_DIR"),
                    help="the station's own captures: each moved whole, finished and paired (see move_captures)")
    ap.add_argument("--results", nargs=2, action="append", default=[], metavar=("FALLBACK_DIR", "STORE_DIR"),
                    help="the overflow engine's captures, returned while the store was down: as --captures")
    ap.add_argument("--no-settle", action="store_true", help="test: no wait for files to settle")
    ap.add_argument("--skip-open", action="store_true", help="leave files some process has open")
    a = ap.parse_args(argv)
    stats = dict(files=0, repeats=0, words=0, days=0)
    left = []
    skip = open_paths() if a.skip_open else frozenset()
    for src, dst in a.files:
        move_files(src, dst, stats, left, skip)
    for src, dst in a.captures:
        move_captures(src, dst, stats, left, settle=not a.no_settle, source="station")
    for src, dst in a.results:
        move_captures(src, dst, stats, left, settle=not a.no_settle, source="remote")
    if a.words:
        merge_words(a.words[0], a.words[1], stats, left, skip)
    msg = (f"catch-up: {stats['files']} file(s) moved ({stats['repeats']} repeat(s) dropped), "
           f"{stats['words']} word line(s) merged from {stats['days']} day file(s); {len(left)} left")
    if left:
        msg += " (" + "; ".join(left[:5]) + ("; ..." if len(left) > 5 else "") + ")"
    print(msg, flush=True)
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
