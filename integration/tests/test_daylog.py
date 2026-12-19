#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/daylog.py keeps every word when its file stops taking writes.

  python3 -I tests/test_daylog.py [-v]

daylog.py runs as a subprocess with its stdin fed line by line. Scratch directories go
under $TMPDIR, or the repo's .tmp/ when TMPDIR is unset. No device is touched: a failed
write is made with /dev/full (every write fails with ENOSPC) or with RLIMIT_FSIZE (writes
past the limit fail with EFBIG; Python ignores SIGXFSZ), a failed fsync with /dev/null
(fsync fails with EINVAL, the write does not), and a failed open with a directory that
does not exist.

  - open fails: the first word goes to the --fallback prefix, one line on stderr
  - write fails at once (/dev/full): every word lands in the fallback, exit 0
  - write fails mid-stream (file size limit): the words before the failure are in the
    first file, the word in hand and every later one land in the fallback
    (exactly: the first file keeps the cut-short part of the word in hand)
  - a file opened for append that ends in a cut-short line gets a newline first, both
    the store file on the next run and a fallback file
  - --fsync: a failed fsync moves to the fallback like a failed write; without --fsync
    the same file takes the words
  - no --fallback: a write failure exits nonzero with a message, never silently
"""
import datetime
import glob
import os
import resource
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
DAYLOG = os.path.join(REPO, "tools", "daylog.py")


def days():
    """Today's and tomorrow's UTC day stamps, so a run across midnight still matches."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return [d.strftime("%Y%m%d") for d in (now, now + datetime.timedelta(days=1))]


def lines(n, width=40):
    return ['{"w":%d,"pad":"%s"}\n' % (i, "x" * (width - 16 - len(str(i)))) for i in range(n)]


def read_all(prefix):
    out = ""
    for p in sorted(glob.glob(prefix + "-[0-9]*.jsonl")):
        with open(p) as f:
            out += f.read()
    return out


class DayLog(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.base = tempfile.mkdtemp(prefix="daylog.", dir=TMP)
        self.fallback = os.path.join(self.base, "local", "words")
        os.makedirs(os.path.dirname(self.fallback))

    def run_daylog(self, prefix, text, fallback=True, fsize=None, fsync=False):
        args = ["python3", "-I", DAYLOG, prefix]
        if fsync:
            args += ["--fsync"]
        if fallback:
            args += ["--fallback", self.fallback]
        pre = None
        if fsize is not None:
            def pre():
                resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        return subprocess.run(args, input=text, capture_output=True, text=True, timeout=30,
                              preexec_fn=pre)

    def assert_one_switch(self, r):
        said = [l for l in r.stderr.splitlines() if "fallback" in l.lower()]
        self.assertEqual(len(said), 1, r.stderr)
        self.assertIn(self.fallback, said[0])

    def test_open_fails(self):
        prefix = os.path.join(self.base, "no-such-store", "words")
        text = "".join(lines(3))
        r = self.run_daylog(prefix, text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read_all(self.fallback), text)
        self.assert_one_switch(r)

    def test_write_fails_at_once(self):
        store = os.path.join(self.base, "store")
        os.makedirs(store)
        for d in days():
            os.symlink("/dev/full", os.path.join(store, "words-%s.jsonl" % d))
        text = "".join(lines(5))
        r = self.run_daylog(os.path.join(store, "words"), text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read_all(self.fallback), text)
        self.assert_one_switch(r)

    def test_write_fails_mid_stream(self):
        # Every line is 40 bytes and files may not pass 100: two lines fit in the store
        # file, the third fails part-way, and it and the rest must land in the fallback,
        # which starts empty and takes three more (80 bytes).
        store = os.path.join(self.base, "store")
        os.makedirs(store)
        ls = lines(4)
        self.assertEqual({len(l) for l in ls}, {40})
        r = self.run_daylog(os.path.join(store, "words"), "".join(ls), fsize=100)
        self.assertEqual(r.returncode, 0, r.stderr)
        first = read_all(os.path.join(store, "words"))
        self.assertEqual(first, ls[0] + ls[1] + ls[2][:20])
        self.assertEqual(read_all(self.fallback), "".join(ls[2:]))
        self.assert_one_switch(r)
        # The next run appends to the same store file: its first word starts a new line.
        more = lines(6)[5]
        r = self.run_daylog(os.path.join(store, "words"), more)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read_all(os.path.join(store, "words")), ls[0] + ls[1] + ls[2][:20] + "\n" + more)

    def test_fallback_file_with_cut_line(self):
        # The fallback day file already ends in a cut-short line (an earlier failure).
        for d in days():
            with open("%s-%s.jsonl" % (self.fallback, d), "w") as f:
                f.write('{"cut":')
        prefix = os.path.join(self.base, "no-such-store", "words")
        text = "".join(lines(2))
        r = self.run_daylog(prefix, text)
        self.assertEqual(r.returncode, 0, r.stderr)
        today = "%s-%s.jsonl" % (self.fallback, days()[0])
        with open(today) as f:
            self.assertEqual(f.read(), '{"cut":\n' + text)

    def test_fsync_failure_falls_back(self):
        store = os.path.join(self.base, "store")
        os.makedirs(store)
        for d in days():
            os.symlink("/dev/null", os.path.join(store, "words-%s.jsonl" % d))
        text = "".join(lines(3))
        r = self.run_daylog(os.path.join(store, "words"), text, fsync=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read_all(self.fallback), text)
        self.assert_one_switch(r)
        r = self.run_daylog(os.path.join(store, "words"), text)    # no --fsync
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertEqual(read_all(self.fallback), text)             # nothing more there

    def test_no_fallback_is_not_silent(self):
        store = os.path.join(self.base, "store")
        os.makedirs(store)
        for d in days():
            os.symlink("/dev/full", os.path.join(store, "words-%s.jsonl" % d))
        r = self.run_daylog(os.path.join(store, "words"), "".join(lines(2)), fallback=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("[daylog]", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_plain_unchanged(self):
        prefix = os.path.join(self.base, "w", "words")
        os.makedirs(os.path.dirname(prefix))
        text = "".join(lines(3))
        r = self.run_daylog(prefix, text, fallback=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertEqual(read_all(prefix), text)

    def test_replaced_day_file_is_opened_again(self):
        # A day file renamed over under the day log (an old catch-up): the next line goes to
        # the file that is there now, not to the one gone.
        import time as _t
        prefix = os.path.join(self.base, "w", "words")
        os.makedirs(os.path.dirname(prefix))
        p = subprocess.Popen(["python3", "-I", DAYLOG, prefix], stdin=subprocess.PIPE, text=True)
        p.stdin.write("one\n")
        p.stdin.flush()
        _t.sleep(0.5)
        day = glob.glob(prefix + "-[0-9]*.jsonl")[0]
        tmp = day + ".new"
        with open(tmp, "w") as f:
            f.write("one\nmerged\n")
        os.rename(tmp, day)
        p.stdin.write("two\n")
        p.stdin.close()
        p.wait(timeout=10)
        with open(day) as f:
            self.assertEqual(f.read(), "one\nmerged\ntwo\n")

    def test_each_line_under_the_lock(self):
        # A holder of the day file's flock (the catch-up appending) holds the line back.
        import fcntl
        import time as _t
        prefix = os.path.join(self.base, "w", "words")
        os.makedirs(os.path.dirname(prefix))
        day = "%s-%s.jsonl" % (prefix, days()[0])
        open(day, "w").close()
        lock = open(day, "a")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        p = subprocess.Popen(["python3", "-I", DAYLOG, prefix], stdin=subprocess.PIPE, text=True)
        p.stdin.write("held\n")
        p.stdin.flush()
        _t.sleep(1.0)
        with open(day) as f:
            self.assertEqual(f.read(), "")
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
        p.stdin.close()
        p.wait(timeout=10)
        with open(day) as f:
            self.assertEqual(f.read(), "held\n")


if __name__ == "__main__":
    unittest.main()
