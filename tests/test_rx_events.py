#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/rx_events.py, the modem RX event log (docs/rx-events.md).

  python3 -I tests/test_rx_events.py

Every file goes under a fresh directory in $TMPDIR. The store is a directory there; whether it
counts as a mount point is set per test (os.path.ismount is patched for that path alone), so no
real store is touched. No frequency, callsign or message text appears here.
"""
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOL = os.path.join(REPO, "tools", "rx_events.py")
sys.path.insert(0, os.path.join(REPO, "tools"))
import rx_events  # noqa: E402

EV = {"stream": "rsp2:scan:3", "src": "capture", "event": "decoded", "waveform": "110A", "mode": "300L",
      "quality_db": 12.5, "eom": False, "bytes": 540, "sha256": "0123456789abcdef", "result": "UNVERIFIED",
      "why": "modem quality only", "ref": "20261123T010100Z#110A.1", "decoder": "m110a_rx@abc1234"}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rx-events-test-")
        self.store = os.path.join(self.d, "store")
        self.fb = os.path.join(self.d, "fallback")
        os.makedirs(self.store)
        self.mounted = {self.store}
        real = os.path.ismount
        p = mock.patch("os.path.ismount", side_effect=lambda x: x in self.mounted or real(x))
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        for root, dirs, _ in os.walk(self.d):
            for x in dirs:
                os.chmod(os.path.join(root, x), 0o700)
        shutil.rmtree(self.d, ignore_errors=True)

    def day(self):
        return time.strftime("%Y%m%d", time.gmtime())

    def store_file(self, term="gangleri"):
        return os.path.join(self.store, "greybeard-ale", term, "modem-rx", f"rx-{self.day()}.jsonl")

    def lines(self, path):
        with open(path) as f:
            return [json.loads(x) for x in f]


class Append(Base):
    def test_capture_unknown_interleaver_keeps_following_verdict(self):
        from pathlib import Path
        import modem_verdict as mv
        log = rx_events.RxEvents(self.store, "gangleri", self.fb)
        self.addCleanup(log.close)
        verdicts = mv.verdicts_110d(dict(acquired="1", wid="-1", interleaver="?"), 0, 1)
        verdicts += mv.verdicts_110d(dict(acquired="1", wid="3", interleaver="long"), 0, 1)
        out = {"programs": {"m110d_rx": self.d + "/m110d_rx"}, "verdicts": verdicts}
        mv.log_events(log, Path(self.d, "capture.wav"), out, self.d + "/m110a_rx", None)
        rows = self.lines(self.store_file())
        self.assertEqual([r.get("mode") for r in rows], [None, "WID3 long"])
        self.assertEqual([r["event"] for r in rows], ["failed", "failed"])

    def test_one_line_per_event_appended_and_fsynced(self):
        synced = []
        real = os.fsync
        with mock.patch("os.fsync", side_effect=lambda fd: (synced.append(fd), real(fd))):
            log = rx_events.RxEvents(self.store, "gangleri", self.fb)
            log.emit(**EV)
            log.emit(**dict(EV, event="checked", result="real", why="content check verified every byte"))
            log.close()
            log = rx_events.RxEvents(self.store, "gangleri", self.fb)  # a second writer appends
            log.emit(**dict(EV, event="failed", result="no decode", why="preamble found, not decoded"))
            log.close()
        rows = self.lines(self.store_file())
        self.assertEqual([r["event"] for r in rows], ["decoded", "checked", "failed"])
        self.assertEqual(len(synced), 3, "every line fsynced")
        self.assertFalse(os.path.exists(self.fb))
        for r in rows:
            rx_events.validate(r)
            self.assertRegex(r["t"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(list(rows[0]), [k for k in rx_events.FIELDS if k in rows[0]], "fields in schema order")

    def test_line_cut_short_is_ended_before_the_next(self):
        path = self.store_file()
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write('{"t":"cut')
        log = rx_events.RxEvents(self.store, "gangleri", self.fb)
        log.emit(**EV)
        log.close()
        with open(path) as f:
            text = f.read().splitlines()
        self.assertEqual(text[0], '{"t":"cut')
        self.assertEqual(json.loads(text[1])["event"], "decoded")

    def test_terminal_and_store_from_the_environment(self):
        with mock.patch.dict(os.environ, GALE_STORE=self.store + "/", GALE_TERMINAL="other"):
            log = rx_events.RxEvents(fallback=self.fb)
            self.assertEqual(log.path(), self.store_file("other"))
            log.emit(**EV)
            log.close()
        self.assertEqual(len(self.lines(self.store_file("other"))), 1)


class Fallback(Base):
    def emit_to_fallback(self, log):
        err = io.StringIO()
        with redirect_stderr(err):
            log.emit(**EV)
            log.emit(**EV)
        log.close()
        return err.getvalue()

    def test_store_not_mounted(self):
        self.mounted.clear()
        err = self.emit_to_fallback(rx_events.RxEvents(self.store, "gangleri", self.fb))
        self.assertEqual(err.count("\n"), 1, "said once")
        self.assertIn("is not mounted", err)
        self.assertEqual(len(self.lines(os.path.join(self.fb, f"rx-{self.day()}.jsonl"))), 2)
        self.assertEqual(os.listdir(self.store), [], "nothing made under an unmounted store")

    def test_store_mounted_read_only(self):
        st = os.statvfs(self.store)
        ro = os.statvfs_result(tuple(st[:8]) + (st.f_flag | os.ST_RDONLY,) + tuple(st[9:]))
        real = os.statvfs
        with mock.patch("os.statvfs", side_effect=lambda p: ro if p == self.store else real(p)):
            err = self.emit_to_fallback(rx_events.RxEvents(self.store, "gangleri", self.fb))
        self.assertIn("is mounted read-only", err)
        self.assertEqual(len(self.lines(os.path.join(self.fb, f"rx-{self.day()}.jsonl"))), 2)

    def test_store_directory_not_writable(self):
        if os.geteuid() == 0:
            self.skipTest("root writes through mode 500")
        d = os.path.dirname(self.store_file())
        os.makedirs(d)
        os.chmod(d, 0o500)
        err = self.emit_to_fallback(rx_events.RxEvents(self.store, "gangleri", self.fb))
        self.assertIn("cannot write", err)
        self.assertEqual(len(self.lines(os.path.join(self.fb, f"rx-{self.day()}.jsonl"))), 2)

    def test_store_failing_mid_run_moves_for_good(self):
        log = rx_events.RxEvents(self.store, "gangleri", self.fb)
        log.emit(**EV)
        real = os.fsync
        calls = []

        def fsync(fd):
            calls.append(fd)
            if len(calls) == 1:
                raise OSError(5, "Input/output error")
            real(fd)
        err = io.StringIO()
        with mock.patch("os.fsync", side_effect=fsync), redirect_stderr(err):
            log.emit(**dict(EV, event="checked", result="real", why="x"))
            log.emit(**dict(EV, event="failed", result="no decode", why="y"))
        log.close()
        self.assertIn("Input/output error", err.getvalue())
        fb = self.lines(os.path.join(self.fb, f"rx-{self.day()}.jsonl"))
        self.assertEqual([r["event"] for r in fb], ["checked", "failed"], "the line in hand, then the rest")
        self.assertEqual(len(calls), 3, "the fallback is fsynced too")

    def test_no_fallback_raises(self):
        self.mounted.clear()
        with redirect_stderr(io.StringIO()), self.assertRaises(OSError):
            rx_events.RxEvents(self.store, "gangleri", "").emit(**EV)

    def test_fallback_failing_too_raises(self):
        self.mounted.clear()
        with open(self.fb, "w"):
            pass  # a file where the directory would be
        with redirect_stderr(io.StringIO()), self.assertRaises(OSError):
            rx_events.RxEvents(self.store, "gangleri", self.fb).emit(**EV)


class Schema(unittest.TestCase):
    def bad(self, label, **kw):
        ev = dict(EV, t="2026-11-23T01:01:00.000Z")
        ev.update(kw)
        ev = {k: v for k, v in ev.items() if v is not None}
        with self.assertRaises(rx_events.SchemaError, msg=label):
            rx_events.validate(ev)

    def test_good_event(self):
        rx_events.validate(dict(EV, t="2026-11-23T01:01:00.000Z"))
        rx_events.validate({"t": "2026-11-23T01:01:00.000Z", "stream": "ft897:net", "src": "live", "event": "heard"})
        rx_events.validate(dict(EV, t="2026-11-23T01:01:00.000Z", mode="WID3 L", waveform="110D"))

    def test_refused(self):
        self.bad("required", stream=None)
        self.bad("required", event=None)
        self.bad("event", event="seen")
        self.bad("src", src="radio")
        self.bad("result", result="ok")
        self.bad("stream", stream="SDR:scan")
        self.bad("stream", stream="rsp2")
        self.bad("t", t="2026-11-23 01:01:00")
        self.bad("sha", sha256="XYZ")
        self.bad("bytes", bytes=-1)
        self.bad("bytes", bytes=True)
        self.bad("quality", quality_db="12")
        self.bad("eom", eom=1)
        self.bad("unknown field", payload="00ff")
        self.bad("two lines", why="a\nb")
        self.bad("long", why="x" * 201)

    def test_no_frequency_in_any_field(self):
        self.bad("ref with a dial", ref="20261123T010100Z_0.0kHz#110A.1")
        self.bad("why with a frequency", why="tuned 0 Hz up")
        self.bad("stream with one", stream="rsp2:0MHz")
        self.assertEqual(rx_events.plain("off by 12 Hz\nthen"), "off by (frequency removed) then")
        self.assertNotRegex(rx_events.plain("at 0.0 kHz"), r"[kK]?Hz")

    def test_result_words_are_the_content_checks(self):
        import content_check
        self.assertEqual(rx_events.RESULTS, ("real", "UNVERIFIED", "content wrong", "no decode", "not checked"))
        self.assertIs(rx_events.RESULTS, content_check.RESULTS)

    def test_docs_list_every_field_and_word(self):
        with open(os.path.join(REPO, "docs", "rx-events.md")) as f:
            doc = f.read()
        for w in rx_events.FIELDS + rx_events.EVENTS + rx_events.SRCS + rx_events.RESULTS:
            self.assertIn(f"`{w}`", doc)


class Cli(Base):
    def run_cli(self, *args, env=None):
        e = dict(os.environ, GALE_TERMINAL="gangleri", **(env or {}))
        return subprocess.run([sys.executable, "-I", TOOL, "--store", self.store, "--fallback", self.fb, *args],
                              capture_output=True, text=True, env=e, timeout=60)

    def test_emit_from_shell(self):
        # The subprocess sees no patched ismount: the store is not a mount point, so the fallback.
        p = self.run_cli("emit", "stream=rsp2:scan:3", "src=live", "event=heard", "why=capture opened on traffic",
                         "bytes=0", "eom=false", "quality_db=3.5")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("is not mounted", p.stderr)
        rows = self.lines(os.path.join(self.fb, f"rx-{self.day()}.jsonl"))
        self.assertEqual((rows[0]["event"], rows[0]["bytes"], rows[0]["eom"], rows[0]["quality_db"]),
                         ("heard", 0, False, 3.5))
        p = self.run_cli("emit", "--json", json.dumps({"stream": "ft897:net", "src": "recording", "event": "cue"}))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.lines(os.path.join(self.fb, f"rx-{self.day()}.jsonl"))), 2)

    def test_refused_is_exit_2_and_writes_nothing(self):
        p = self.run_cli("emit", "stream=rsp2:scan", "src=live", "event=heard", "ref=x_0.0kHz")
        self.assertEqual(p.returncode, 2)
        self.assertIn("frequency", p.stderr)
        self.assertFalse(os.path.exists(self.fb))

    def test_not_written_is_exit_1(self):
        p = self.run_cli("--fallback", "", "emit", "stream=rsp2:scan", "src=live", "event=heard")
        self.assertEqual(p.returncode, 1)

    def test_validate(self):
        f = os.path.join(self.d, "x.jsonl")
        with open(f, "w") as fh:
            fh.write(json.dumps(dict(EV, t="2026-11-23T01:01:00.000Z")) + "\n" + '{"event": "heard"}\n')
        p = subprocess.run([sys.executable, "-I", TOOL, "validate", f], capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout.count("\n"), 1)
        self.assertIn("x.jsonl:2:", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
