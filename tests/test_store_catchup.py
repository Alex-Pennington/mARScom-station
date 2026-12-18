#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/store_catchup.py: fallback data into the store, with no loss and no duplicate,
including a run that dies at each step of a move and is run again.

  python3 -I tests/test_store_catchup.py      (scratch under $TMPDIR, or the repo's .tmp)
"""
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
spec = importlib.util.spec_from_file_location("store_catchup", os.path.join(REPO, "tools", "store_catchup.py"))
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)


class Crash(Exception):
    pass


def digest(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def word(t, w="X"):
    return json.dumps({"unix": t, "khz": 7000.0, "word": w}, separators=(",", ":"))


class CatchUp(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="store_catchup.", dir=TMP)
        self.fb = os.path.join(self.d, "local", "fallback")
        self.st = os.path.join(self.d, "store", "greybeard-ale", "gangleri")
        self.fcap, self.scap = os.path.join(self.fb, "captures"), os.path.join(self.st, "captures")
        self.fwords, self.swords = os.path.join(self.fb, "words"), os.path.join(self.st, "words")
        os.makedirs(self.fcap)
        os.makedirs(self.fwords)
        # Something from before the store: never touched.
        self.old = os.path.join(self.d, "local", "words-20261101.jsonl")
        with open(self.old, "w") as f:
            f.write(word(1.0) + "\n")

    def put(self, d, name, data):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "wb") as f:
            f.write(data)

    def args(self):
        return ["--captures", self.fcap, self.scap, "--no-settle", "--words", os.path.join(self.fwords, "words"),
                os.path.join(self.swords, "words")]

    def test_files_moved_checked_and_removed(self):
        self.put(self.fcap, "a_7000.0kHz.wav", os.urandom(50000))
        self.put(self.fcap, "a_7000.0kHz.json", b"{}")
        want = {n: digest(os.path.join(self.fcap, n)) for n in os.listdir(self.fcap)}
        self.assertEqual(sc.main(self.args()), 0)
        self.assertEqual(os.listdir(self.fcap), [])
        self.assertEqual({n: digest(os.path.join(self.scap, n)) for n in os.listdir(self.scap) if not n.startswith(".")}, want)
        self.assertTrue(os.path.exists(self.old))

    def test_name_clash_with_other_contents_kept_both(self):
        self.put(self.scap, "a.json", b'{"store":1}')
        self.put(self.fcap, "a.json", b'{"fallback":1}')
        self.assertEqual(sc.main(self.args()), 0)
        self.assertEqual(sorted(n for n in os.listdir(self.scap) if not n.startswith(".")), ["a.dup2.json", "a.json"])

    def test_a_capture_clash_keeps_its_files_paired(self):
        st = "20231114T221401Z_5010.0kHz"
        fres = os.path.join(self.fb, "results")
        for ext in (".wav", ".json", ".modems.json"):
            self.put(self.scap, st + ext, b"store")
            self.put(fres, st + ext, b"fallback")
        self.assertEqual(sc.main(self.results_args(fres)), 0)
        self.assertEqual(sorted(n for n in os.listdir(self.scap) if not n.startswith(".")),
                         sorted(st + x for x in (".wav", ".json", ".modems.json", ".dup2.wav", ".dup2.json",
                                                 ".dup2.modems.json")))

    def test_dup_stem_is_its_own(self):
        self.assertEqual(sc.split_stem("20231114T221401Z_5010.0kHz.dup2.modems.json"),
                         ("20231114T221401Z_5010.0kHz.dup2", ".modems.json"))
        self.assertEqual(sc.split_stem("20231114T221401Z_5010.0kHz.wav"), ("20231114T221401Z_5010.0kHz", ".wav"))

    ST = "20231114T221401Z_5010.0kHz"

    def test_a_capture_opened_after_the_pass_began_is_left(self):
        # Blocker: open files were listed once, at the start; a capture opened after that was
        # moved while still being written. Now each capture is checked right before it moves.
        a, b = "20231114T221401Z_5010.0kHz", "20231114T221415Z_5010.0kHz"
        for st in (a, b):
            self.put(self.fcap, st + ".wav", b"w" * 1000)
            self.put(self.fcap, st + ".json", b"{}")
        held = []
        real = sc.open_paths

        def opens():
            if not held:   # the engine opens b's audio again just after the pass began
                held.append(open(os.path.join(self.fcap, b + ".wav"), "ab"))
            return real()

        with mock.patch.object(sc, "open_paths", opens):
            sc.main(self.args())
        held[0].close()
        self.assertTrue(os.path.exists(os.path.join(self.scap, a + ".wav")))
        self.assertEqual(sorted(os.listdir(self.fcap)), [b + ".json", b + ".wav"])
        self.assertFalse(os.path.exists(os.path.join(self.scap, b + ".wav")))

    def test_a_capture_still_recording_is_left(self):
        self.put(self.fcap, self.ST + ".wav", b"w" * 1000)   # no sidecar yet: recording
        sc.main(self.args())
        self.assertEqual(os.listdir(self.fcap), [self.ST + ".wav"])

    def test_a_capture_with_its_verdict_pending_is_left(self):
        for marker in ("." + self.ST + ".pending", self.ST + ".offload", self.ST + ".offload.sent"):
            with self.subTest(marker=marker):
                self.setUp()
                self.put(self.fcap, self.ST + ".wav", b"w")
                self.put(self.fcap, self.ST + ".json", b"{}")
                self.put(self.fcap, marker, b"")
                sc.main(self.args())
                self.assertTrue(os.path.exists(os.path.join(self.fcap, self.ST + ".wav")))
                self.assertFalse(os.path.exists(os.path.join(self.scap, self.ST + ".wav")))

    def test_settling(self):
        self.put(self.fcap, self.ST + ".wav", b"w")
        self.put(self.fcap, self.ST + ".json", b"{}")
        args = [a for a in self.args() if a != "--no-settle"]
        sc.main(args)   # written just now: not yet
        self.assertTrue(os.path.exists(os.path.join(self.fcap, self.ST + ".wav")))
        old = __import__("time").time() - 120
        for n in os.listdir(self.fcap):
            os.utime(os.path.join(self.fcap, n), (old, old))
        self.assertEqual(sc.main(args), 0)
        self.assertEqual(os.listdir(self.fcap), [])

    def test_a_late_verdict_follows_its_capture_across_passes(self):
        # The store has the station's capture ST; the fallback, munin's capture ST (returned
        # while the store was down). Pass 1 moves it in as ST.dup2.*; its verdict, in the
        # fallback later, goes in beside it on pass 2, not beside the station's.
        fres = os.path.join(self.fb, "results")
        for ext in (".wav", ".json"):
            self.put(self.scap, self.ST + ext, b"station" + ext.encode())
            self.put(fres, self.ST + ext, b"munin" + ext.encode())
        self.assertEqual(sc.main(self.results_args(fres)), 0)
        self.put(fres, self.ST + ".modems.json", b'{"by":"munin"}')
        self.assertEqual(sc.main(self.results_args(fres)), 0)
        with open(os.path.join(self.scap, self.ST + ".dup2.modems.json"), "rb") as f:
            self.assertEqual(f.read(), b'{"by":"munin"}')
        self.assertFalse(os.path.exists(os.path.join(self.scap, self.ST + ".modems.json")))
        # And with no clash: a capture moved in plain, its late verdict goes in plain.
        st2 = "20231114T221500Z_5010.0kHz"
        self.put(self.fcap, st2 + ".wav", b"x")
        self.put(self.fcap, st2 + ".json", b"{}")
        sc.main(self.args())
        self.put(self.fcap, st2 + ".modems.json", b"{}")
        sc.main(self.args())
        self.assertTrue(os.path.exists(os.path.join(self.scap, st2 + ".modems.json")))

    def results_args(self, fres):
        return ["--results", fres, self.scap, "--no-settle"]

    def test_r1_overflow_capture_first_then_the_station_s(self):
        # munin's ST came back first and took the plain stem; the station's own ST, from the
        # fallback, goes in as ST.dup2, not stranded.
        st = self.ST
        for ext in (".wav", ".json"):
            self.put(self.scap, st + ext, b"munin" + ext.encode())
        os.makedirs(self.scap, exist_ok=True)
        with open(os.path.join(self.scap, ".dupmap"), "w") as f:
            f.write(f"remote:{st} 0 {__import__('time').time():.0f}\n")
        for ext in (".wav", ".json", ".modems.json"):
            self.put(self.fcap, st + ext, b"station" + ext.encode())
        self.assertEqual(sc.main(self.args()), 0)
        for ext in (".wav", ".json", ".modems.json"):
            with open(os.path.join(self.scap, st + ".dup2" + ext), "rb") as f:
                self.assertEqual(f.read(), b"station" + ext.encode())
        self.assertEqual(os.listdir(self.fcap), [])

    def test_r2_station_first_then_the_overflow_capture_and_its_late_verdict(self):
        st = self.ST
        for ext in (".wav", ".json"):
            self.put(self.scap, st + ext, b"station" + ext.encode())
        fres = os.path.join(self.fb, "results")
        for ext in (".wav", ".json"):
            self.put(fres, st + ext, b"munin" + ext.encode())
        self.assertEqual(sc.main(self.results_args(fres)), 0)
        self.put(fres, st + ".modems.json", b"munin verdict")
        self.assertEqual(sc.main(self.results_args(fres)), 0)
        with open(os.path.join(self.scap, st + ".dup2.modems.json"), "rb") as f:
            self.assertEqual(f.read(), b"munin verdict")
        self.assertFalse(os.path.exists(os.path.join(self.scap, st + ".modems.json")))

    def test_r4_a_pass_cut_between_audio_and_sidecar_then_an_overflow_capture(self):
        st = self.ST
        for ext in (".wav", ".json"):
            self.put(self.fcap, st + ext, b"station" + ext.encode())
        real, n = os.unlink, [0]

        def boom(p, *a, **k):
            if p.endswith(st + ".wav") and self.fcap in p:
                n[0] += 1
                real(p, *a, **k)
                raise Crash("after the audio")
            return real(p, *a, **k)

        with mock.patch.object(sc.os, "unlink", boom):
            try:
                sc.main(self.args())
            except Crash:
                pass
        fres = os.path.join(self.fb, "results")
        for ext in (".wav", ".json"):
            self.put(fres, st + ext, b"munin" + ext.encode())
        self.assertEqual(sc.main(self.results_args(fres)), 0)
        self.assertEqual(sc.main(self.args()), 0)   # the station's sidecar follows its audio
        for ext in (".wav", ".json"):
            with open(os.path.join(self.scap, st + ext), "rb") as f:
                self.assertEqual(f.read(), b"station" + ext.encode())
            with open(os.path.join(self.scap, st + ".dup2" + ext), "rb") as f:
                self.assertEqual(f.read(), b"munin" + ext.encode())

    def test_a_choice_is_not_refreshed_by_use(self):
        import time as _t
        st = self.ST
        old = _t.time() - 100
        os.makedirs(self.scap, exist_ok=True)
        with open(os.path.join(self.scap, ".dupmap"), "w") as f:
            f.write(f"remote:{st} 3 {old:.0f}\n")
        self.assertEqual(sc.dupmap_choose(self.scap, "remote", st), 3)
        with open(os.path.join(self.scap, ".dupmap")) as f:
            self.assertEqual(f.read().split()[2], f"{old:.0f}")

    def test_a_file_dated_ahead_of_the_clock_settles_on_monotonic_time(self):
        st = self.ST
        for ext in (".wav", ".json"):
            self.put(self.fcap, st + ext, b"x")
        fut = __import__("time").time() + 3600   # the clock stepped back an hour
        for n in os.listdir(self.fcap):
            os.utime(os.path.join(self.fcap, n), (fut, fut))
        with mock.patch.object(sc, "SETTLE_S", 1):
            self.assertEqual(sc.main([a for a in self.args() if a != "--no-settle"]), 0)
        self.assertEqual(os.listdir(self.fcap), [])

    def test_the_dupmap_waits_for_the_other_writer(self):
        # FileSink (ale-scan) and the catch-up both hold an flock on the store directory for a
        # .dupmap choice: one waits for the other.
        import fcntl
        import threading
        os.makedirs(self.scap, exist_ok=True)
        fd = os.open(self.scap, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        out = []
        t = threading.Thread(target=lambda: out.append(sc.dupmap_choose(self.scap, "remote", self.ST)))
        t.start()
        t.join(1.0)
        self.assertEqual(out, [])
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        t.join(10)
        self.assertEqual(out, [0])

    def test_a_station_verdict_without_its_capture_joins_it_in_the_store(self):
        # The station's capture went straight into the store (no entry); munin's of that stem
        # came back as STEM.dup2; the verdict job's result landed in the fallback during an
        # outage: it goes beside the station's capture, not as STEM.dup2.
        st = self.ST
        for ext in (".wav", ".json"):
            self.put(self.scap, st + ext, b"station" + ext.encode())
            self.put(self.scap, st + ".dup2" + ext, b"munin" + ext.encode())
        with open(os.path.join(self.scap, ".dupmap"), "w") as f:
            f.write(f"remote:{st} 2 {__import__('time').time():.0f}\n")
        self.put(self.fcap, st + ".modems.json", b"station verdict")
        self.assertEqual(sc.main(self.args()), 0)
        with open(os.path.join(self.scap, st + ".modems.json"), "rb") as f:
            self.assertEqual(f.read(), b"station verdict")
        self.assertFalse(os.path.exists(os.path.join(self.scap, st + ".dup3.modems.json")))
        self.assertFalse(os.path.exists(os.path.join(self.scap, st + ".dup2.modems.json")))

    def test_a_station_verdict_without_its_capture_no_entries(self):
        st = self.ST
        for ext in (".wav", ".json"):
            self.put(self.scap, st + ext, b"station" + ext.encode())
        self.put(self.fcap, st + ".modems.json", b"station verdict")
        self.assertEqual(sc.main(self.args()), 0)
        with open(os.path.join(self.scap, st + ".modems.json"), "rb") as f:
            self.assertEqual(f.read(), b"station verdict")

    def test_a_bad_dupmap_line_is_skipped(self):
        st = self.ST
        os.makedirs(self.scap, exist_ok=True)
        with open(os.path.join(self.scap, ".dupmap"), "w") as f:
            f.write(f"{st} 2 1\nremote: 1 1\nnot a line\nremote:{st} x 1\n")
        for ext in (".wav", ".json"):
            self.put(self.fcap, st + ext, b"station")
        self.assertEqual(sc.main(self.args()), 0)
        self.assertTrue(os.path.exists(os.path.join(self.scap, st + ".wav")))
        self.assertEqual(os.listdir(self.fcap), [])

    def test_never_over_a_file_of_other_contents(self):
        st = self.ST
        self.put(self.fcap, st + ".modems.json", b"fallback")
        self.put(self.scap, st + ".modems.json", b"store")
        sc.main(self.args())
        with open(os.path.join(self.scap, st + ".modems.json"), "rb") as f:
            self.assertEqual(f.read(), b"store")

    def test_words_merged_in_order_once(self):
        self.put(self.swords, "words-20261101.jsonl", (word(10) + "\n" + word(30) + "\n").encode())
        self.put(self.fwords, "words-20261101.jsonl", (word(20) + "\n" + word(30) + "\n" + "not json\n").encode())
        self.assertEqual(sc.main(self.args()), 0)
        with open(os.path.join(self.swords, "words-20261101.jsonl")) as f:
            got = f.read().splitlines()
        self.assertEqual(got, [word(10), word(20), "not json", word(30)])
        self.assertEqual(os.listdir(self.fwords), [])

    def test_live_day_file_appended_not_replaced(self):
        # Today's day file may be open in the scanner's day log: its inode stays, the missing
        # lines are appended after its own, under the day log's lock.
        import fcntl
        import time as _t
        today = _t.strftime("%Y%m%d", _t.gmtime())
        dst = os.path.join(self.swords, f"words-{today}.jsonl")
        self.put(self.swords, f"words-{today}.jsonl", (word(30) + "\n").encode())
        self.put(self.fwords, f"words-{today}.jsonl", (word(20) + "\n" + word(30) + "\n").encode())
        ino = os.stat(dst).st_ino
        writer = open(dst, "a")       # the day log, holding the file
        self.assertEqual(sc.main(self.args()), 0)
        writer.write(word(40) + "\n")  # a line it writes after: kept
        writer.close()
        self.assertEqual(os.stat(dst).st_ino, ino)
        with open(dst) as f:
            self.assertEqual(f.read().splitlines(), [word(30), word(20), word(40)])
        # And it waits for the day log's lock.
        self.put(self.fwords, f"words-{today}.jsonl", (word(50) + "\n").encode())
        lock = open(dst, "a")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        import threading
        done = []
        t = threading.Thread(target=lambda: done.append(sc.main(self.args())))
        t.start()
        t.join(1.0)
        self.assertFalse(done)         # blocked on the lock
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
        t.join(10)
        self.assertEqual(done, [0])

    def test_open_files_left_for_a_later_pass(self):
        self.put(self.fcap, "busy.wav", b"x" * 100)
        self.put(self.fcap, "busy.json", b"{}")
        self.put(self.fcap, "done.json", b"{}")
        held = open(os.path.join(self.fcap, "busy.wav"), "ab")
        self.assertEqual(sc.main(self.args() + ["--skip-open"]), 1)
        held.close()
        self.assertEqual(sorted(os.listdir(self.fcap)), ["busy.json", "busy.wav"])
        self.assertEqual(sc.main(self.args() + ["--skip-open"]), 0)
        self.assertEqual(os.listdir(self.fcap), [])

    def test_words_new_day_file(self):
        self.put(self.fwords, "words-20261127.jsonl", (word(5) + "\n").encode())
        self.assertEqual(sc.main(self.args()), 0)
        with open(os.path.join(self.swords, "words-20261127.jsonl")) as f:
            self.assertEqual(f.read(), word(5) + "\n")

    def crash_then_rerun(self, target, after_calls=1):
        """Make `target` (an os function, as the tool calls it) raise on its n-th call, run
        the tool (it dies), then run it again whole. Returns the second run's exit."""
        real = getattr(os, target)
        n = [0]

        def boom(*a, **k):
            n[0] += 1
            if n[0] == after_calls:
                raise Crash(target)
            return real(*a, **k)

        with mock.patch.object(sc.os, target, boom):
            with self.assertRaises(Crash):
                sc.main(self.args())
        return sc.main(self.args())

    def check_whole(self, files, lines):
        self.assertEqual({n: digest(os.path.join(self.scap, n)) for n in os.listdir(self.scap) if not n.startswith(".")}, files)
        self.assertEqual(os.listdir(self.fcap), [])
        with open(os.path.join(self.swords, "words-20261101.jsonl")) as f:
            self.assertEqual(f.read().splitlines(), lines)
        self.assertEqual(os.listdir(self.fwords), [])
        for d in (self.scap, self.swords):
            self.assertEqual([n for n in os.listdir(d) if n.endswith(".catchup") or n.endswith(".tmp")], [])

    def setup_both(self):
        self.put(self.fcap, "b.wav", os.urandom(30000))
        self.put(self.fcap, "b.json", b"{}")
        self.put(self.swords, "words-20261101.jsonl", (word(10) + "\n").encode())
        self.put(self.fwords, "words-20261101.jsonl", (word(20) + "\n").encode())
        return {n: digest(os.path.join(self.fcap, n)) for n in os.listdir(self.fcap)}, [word(10), word(20)]

    def test_crash_after_copy_before_rename(self):
        files, lines = self.setup_both()
        self.assertEqual(self.crash_then_rerun("rename"), 0)
        self.check_whole(files, lines)

    def test_crash_after_rename_before_delete(self):
        files, lines = self.setup_both()
        self.assertEqual(self.crash_then_rerun("unlink"), 0)
        self.check_whole(files, lines)

    def test_crash_in_the_word_merge_after_rename(self):
        files, lines = self.setup_both()
        # unlink calls: b.json, b.wav (files), then the words fallback: crash there.
        self.assertEqual(self.crash_then_rerun("unlink", after_calls=3), 0)
        self.check_whole(files, lines)

    def test_crash_at_every_step(self):
        for target in ("rename", "unlink", "fsync"):
            for k in range(1, 6):
                with self.subTest(target=target, call=k):
                    self.setUp()
                    files, lines = self.setup_both()
                    real = getattr(os, target)
                    n = [0]

                    def boom(*a, **kw):
                        n[0] += 1
                        if n[0] == k:
                            raise Crash(target)
                        return real(*a, **kw)

                    with mock.patch.object(sc.os, target, boom):
                        try:
                            sc.main(self.args())
                        except Crash:
                            pass
                    self.assertEqual(sc.main(self.args()), 0)
                    self.check_whole(files, lines)

    def test_nothing_to_do(self):
        self.assertEqual(sc.main(self.args()), 0)
        self.assertTrue(os.path.exists(self.old))


if __name__ == "__main__":
    unittest.main()
