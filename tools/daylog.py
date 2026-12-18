#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Append stdin lines to PREFIX-YYYYMMDD.jsonl, switching file at UTC midnight.

Each line goes to the file for the UTC day it arrives, flushed at once, so a
day's log is closed once the day is over and can be archived and deleted.
(tee -a kept writing to the day it started in, and lost lines when that file
was archived away.)

  ale-scan ... | daylog.py local/words
  ale-scan ... | daylog.py /srv/greybeard-store/.../words --fsync --fallback local/words

--fallback FALLBACK: when opening, writing, flushing or syncing a PREFIX file
fails (OSError: a read-only or dropped store), say so once on stderr and write
to FALLBACK-YYYYMMDD.jsonl from then on, starting with the line in hand. PREFIX
is not tried again in this run. Without --fallback, or when the fallback fails
too, it says so on stderr and exits 1.

--fsync: fsync each PREFIX line after its flush, so a line is on the disk, not
in the page cache, before the next is taken (the store's word rate is low). The
fallback is flushed only.

A file opened for append that does not end in a newline (a line cut short by a
failed write) gets one first, so the next line starts on a line of its own.

--service S PREFIX2: a line that starts {"service":"S" (ale-scan puts each word's service first;
{"world":"S" is read the same for one release) goes to PREFIX2-YYYYMMDD.jsonl instead, never to
PREFIX: no word of one service in another's log. --service-fallback S FALLBACK2 and
--service-fsync S are --fallback and --fsync for it (--world, --world-fallback and --world-fsync
are the same options, one release). --base-service S: PREFIX is service S's, and a line of any
other service, or of none, is dropped and counted on stderr, never written to PREFIX. Without
--base-service, a line of any other service, or with none, goes to PREFIX.

Each line is written under an exclusive flock(2) on the day file, the lock the store
catch-up (tools/store_catchup.py) takes to append lines to a live day file; and a day file
replaced under it (renamed over) is opened again, so no line goes to a file no longer there.
"""
import fcntl
import argparse
import os
import stat
import sys
import time


def say(msg):
    print(f"[daylog] {msg}", file=sys.stderr, flush=True)


def fresh_line(f, path):
    """Start F (open for append at PATH) on a new line if it ends in a fragment."""
    st = os.fstat(f.fileno())
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        return
    with open(path, "rb") as r:
        r.seek(-1, os.SEEK_END)
        if r.read(1) != b"\n":
            f.write("\n")


class DayFile:
    def __init__(self, prefix, fsync=False):
        self.prefix, self.fsync, self.day, self.f = prefix, fsync, None, None

    def write(self, line):
        d = time.strftime("%Y%m%d", time.gmtime())
        if d == self.day and self.f:
            try:
                if os.stat(self.path()).st_ino != os.fstat(self.f.fileno()).st_ino:
                    self.close()   # replaced under us: open the file that is there now
            except FileNotFoundError:
                self.close()
        if d != self.day:
            self.close()
            path = f"{self.prefix}-{d}.jsonl"
            f = open(path, "a")
            try:
                fresh_line(f, path)
            except OSError:
                f.close()
                raise
            self.f, self.day = f, d
        fcntl.flock(self.f.fileno(), fcntl.LOCK_EX)
        try:
            self.f.write(line)
            self.f.flush()
            if self.fsync:
                os.fsync(self.f.fileno())
        finally:
            fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)

    def path(self):
        return f"{self.prefix}-{self.day or time.strftime('%Y%m%d', time.gmtime())}.jsonl"

    def close(self):
        f, self.f, self.day = self.f, None, None
        if f:
            try:
                f.close()
            except OSError:
                pass    # the data that failed to flush is written again elsewhere


class Log:
    """One day log and its fallback."""

    def __init__(self, prefix, fallback, fsync):
        self.out, self.fallback = DayFile(prefix, fsync), fallback

    def write(self, line):
        """False when the line could not be written anywhere."""
        try:
            self.out.write(line)
            return True
        except OSError as e:
            failed = self.out.path()
            self.out.close()
            if not self.fallback:
                say(f"cannot write {failed}: {e.strerror or e}; nothing to fall back to, stopping")
                return False
            say(f"cannot write {failed}: {e.strerror or e}; writing to fallback "
                f"{self.fallback}-YYYYMMDD.jsonl from now on")
            self.out, self.fallback = DayFile(self.fallback), None
        try:
            self.out.write(line)
            return True
        except OSError as e:
            say(f"cannot write fallback {self.out.path()}: {e.strerror or e}; stopping")
            return False

    def close(self):
        self.out.close()


def main():
    ap = argparse.ArgumentParser(description="Append stdin lines to PREFIX-YYYYMMDD.jsonl.")
    ap.add_argument("prefix")
    ap.add_argument("--fallback", metavar="FALLBACK",
                    help="prefix to write to once PREFIX stops taking writes")
    ap.add_argument("--fsync", action="store_true", help="fsync each PREFIX line")
    ap.add_argument("--service", "--world", dest="service", nargs=2, action="append", default=[],
                    metavar=("SERVICE", "PREFIX2"), help="lines of this service go to PREFIX2 instead")
    ap.add_argument("--service-fallback", "--world-fallback", dest="service_fallback", nargs=2, action="append",
                    default=[], metavar=("SERVICE", "FALLBACK2"))
    ap.add_argument("--service-fsync", "--world-fsync", dest="service_fsync", action="append", default=[],
                    metavar="SERVICE")
    ap.add_argument("--base-service", metavar="SERVICE", help="PREFIX is this service's; other lines are dropped")
    a = ap.parse_args()
    fbs = dict(a.service_fallback)
    for w in list(fbs) + a.service_fsync:
        if w not in dict(a.service):
            ap.error(f"--service-fallback/--service-fsync {w} without --service {w}")
    if a.base_service and a.base_service in dict(a.service):
        ap.error(f"--base-service {a.base_service} is also a --service")
    main_log = Log(a.prefix, a.fallback, a.fsync)
    routes = []
    for w, p in a.service:
        lg = Log(p, fbs.get(w), w in a.service_fsync)
        routes += [('{"service":"%s"' % w, lg), ('{"world":"%s"' % w, lg)]
    base = ('{"service":"%s"' % a.base_service, '{"world":"%s"' % a.base_service) if a.base_service else None
    dropped = 0
    for line in sys.stdin:
        log = next((lg for tag, lg in routes if line.startswith(tag)), None)
        if log is None:
            if base is not None and not line.startswith(base):
                dropped += 1
                if dropped in (1, 10, 100) or dropped % 1000 == 0:
                    say(f"{dropped} line(s) of a service with no log here dropped, never written to another's")
                continue
            log = main_log
        if not log.write(line):
            return 1
    main_log.close()
    for lg in {id(lg): lg for _, lg in routes}.values():
        lg.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
