#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/word_label_leg.py: choice 6's word label step. The station side reads day word logs written with the station
controller's own row maker (tools/gale_rx.py word_rows) and the scanner engine's row shape; the saga side judges the
reports, and runs the station side through a stand-in ssh.

  python3 -I tests/test_word_label_leg.py      (scratch under $TMPDIR, or the repo's .tmp)

Rows that carry their channel's label pass; a row with none, or with a label the service's channel table does not
hold, fails; a station with no row in the time read is not run, and none run fails. Made-up services, labels and
dials only.
"""
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import gale_rx  # noqa: E402
import word_label_leg as wl  # noqa: E402

TMP = os.environ.get("TMPDIR") or os.path.join(ROOT, ".tmp")
SVC_A, SVC_B = "svc-a", "svc-b"
LABELS = {SVC_A: {"N1", "SA1"}, SVC_B: {"SB1"}}


def controller_rows(start_unix, label="N1", service=SVC_A):
    """Two words of a park recording, as the station controller writes them (gale_rx.word_rows)."""
    side = {"start_utc": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(start_unix)), "khz": 7050.0,
            "service": service, "radio": "draws857", "designator": label}
    words = [{"t": 1.0, "type": "TO", "chars": "QQ9", "word": "a1"}, {"t": 1.4, "type": "TIS", "chars": "QQ9", "word": "b2"}]
    return gale_rx.word_rows(side, words)


def scanner_row(unix, label="SA1", service=SVC_A):
    """A word as the scanner's engine prints it (src/ale_engine.cpp tag_of: service and label beside khz)."""
    row = {"unix": unix, "khz": 7050.0, "window": 1, "clock": "wwv", "type": "TIS", "chars": "QQ9", "word": "c3",
           "engine": "station", "service": service}
    if label is not None:
        row["label"] = label
    return row


class StationSide(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="word_label_leg.", dir=TMP)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.now = time.time()
        self.folders = {SVC_A: os.path.join(self.d, "a", "words"), SVC_B: os.path.join(self.d, "b", "words")}
        for f in self.folders.values():
            os.makedirs(f)

    def put(self, svc, rows, day="20261207"):
        with open(os.path.join(self.folders[svc], f"words-{day}.jsonl"), "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def verdict(self):
        rep = wl.station_report(self.folders, LABELS, self.now - wl.SINCE_S)
        rep["since_s"] = wl.SINCE_S
        lines = []
        return wl.judge("gangleri", rep, lines.append), "\n".join(lines), rep

    def test_rows_with_their_channels_label_pass(self):
        self.put(SVC_A, controller_rows(self.now - 600) + [scanner_row(self.now - 300)])
        self.put(SVC_B, [scanner_row(self.now - 200, "SB1", SVC_B)])
        rc, out, rep = self.verdict()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"PASS gangleri: {SVC_A}: 3 word row(s) received in the last 3 h, each with its channel's label (N1, SA1)", out)
        self.assertIn(f"PASS gangleri: {SVC_B}: 1 word row(s) received in the last 3 h, each with its channel's label (SB1)", out)
        self.assertNotIn("7050", json.dumps(rep), "no dial leaves the station")

    def test_a_row_with_no_label_fails_by_engine(self):
        self.put(SVC_A, controller_rows(self.now - 600) + [scanner_row(self.now - 300, label=None)])
        rc, out, _ = self.verdict()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAIL gangleri: {SVC_A}: of 3 word row(s), no label: 1 by station", out)

    def test_a_label_its_service_s_table_does_not_hold_fails(self):
        self.put(SVC_B, [scanner_row(self.now - 300, "SA1", SVC_B)])
        rc, out, _ = self.verdict()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"a label {SVC_B}'s channel table does not hold: 1 by station", out)

    def test_rows_older_than_the_time_read_are_left_and_none_is_not_run(self):
        self.put(SVC_A, controller_rows(self.now - wl.SINCE_S - 600), day="20261206")
        rc, out, rep = self.verdict()
        self.assertEqual(rc, wl.NOT_RUN, out)
        self.assertIn("not run: no ALE word row received in the last 3 h", out)

    def test_only_the_newest_day_files_are_read(self):
        self.put(SVC_A, [scanner_row(self.now - 100, label=None)], day="20261201")
        self.put(SVC_A, [scanner_row(self.now - 100)], day="20261206")
        self.put(SVC_A, [scanner_row(self.now - 50)], day="20261207")
        rc, out, _ = self.verdict()
        self.assertEqual(rc, 0, out)
        self.assertIn("2 word row(s)", out)


class Saga(unittest.TestCase):
    def test_none_run_fails_and_a_bad_station_fails_the_step(self):
        empty = {"services": {SVC_A: wl.service_report([], SVC_A, LABELS[SVC_A])}, "no_folder": [], "since_s": 3600}
        lines = []
        self.assertEqual(wl.run(report=lambda st, since_s=None: empty, out=lines.append), 1)
        self.assertIn("the labels were checked on none", lines[-1])
        bad = {"services": {SVC_A: wl.service_report([scanner_row(1.0, label=None)], SVC_A, LABELS[SVC_A])}}
        lines = []
        self.assertEqual(wl.run(report=lambda st, since_s=None: bad if st == "har" else empty, out=lines.append), 1)
        self.assertIn("gangleri: not run: no ALE word row received in the last 1 h (svc-a read)", lines)

    def test_both_stations_are_required(self):
        """#203 item 3: one station with rows and one with none passed."""
        empty = {"services": {SVC_A: wl.service_report([], SVC_A, LABELS[SVC_A])}, "no_folder": [], "since_s": 3600}
        good = {"services": {SVC_A: wl.service_report([scanner_row(1.0)], SVC_A, LABELS[SVC_A])}, "no_folder": []}
        lines = []
        self.assertEqual(wl.run(report=lambda st, since_s=None: good if st == "har" else empty, out=lines.append), 1)
        self.assertIn("the step needs both stations", lines[-1])
        lines = []
        self.assertEqual(wl.run(report=lambda st, since_s=None: good, out=lines.append), 0)

    def test_each_station_is_read_for_the_window_given(self):
        """#203 item 3: the run's own age reaches each station's read (--since), not the fixed 3 h."""
        seen = []
        good = {"services": {SVC_A: wl.service_report([scanner_row(1.0)], SVC_A, LABELS[SVC_A])}, "no_folder": []}
        wl.run(report=lambda st, since_s=None: seen.append((st, since_s)) or good, out=lambda m: None, since_s=600)
        self.assertEqual(seen, [("gangleri", 600), ("har", 600)])
        seen.clear()
        argv = []
        keep = wl.run
        wl.run = lambda **kw: argv.append(kw) or 0
        try:
            wl.main(["--since", "900"])
        finally:
            wl.run = keep
        self.assertEqual(argv, [{"since_s": 900}])

    def test_on_station_runs_the_station_side_from_its_checkout_and_reads_its_last_line(self):
        seen = {}

        def fake(argv, **kw):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, stdout='noise\n{"services": {}, "no_folder": []}\n', stderr="")
        self.assertEqual(wl.on_station("har", run=fake), {"services": {}, "no_folder": []})
        self.assertEqual(seen["argv"][-1], f"cd {wl.CHECKOUT} && python3 -I tools/word_label_leg.py station "
                                           f"--since {wl.SINCE_S}")
        with self.assertRaises(wl.DriverError):
            wl.on_station("har", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 255, stdout="", stderr="x"))

    def test_run_reads_each_station_through_on_station_for_the_window_given(self):
        # choice 6 run 20261211T045944Z: run() handed since_s by position into on_station's run= slot (TypeError)
        calls = []

        def fake(argv, **kw):
            calls.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout='{"services": {}, "no_folder": []}\n', stderr="")
        wl.run(report=functools.partial(wl.on_station, run=fake), out=lambda m: None, since_s=600)
        self.assertEqual(len(calls), len(wl.PAIR))
        self.assertTrue(all(c.endswith("--since 600") for c in calls), calls)


class ThisBuildOnly(unittest.TestCase):
    """Rows an earlier scanner build wrote (before this run's deploy) are not read: the read starts at the scanner's
    first start on the build it runs now."""

    JOURNAL = ("1000.5 host systemd[1]: Started ale-scan.service - the scanner.\n"
               "1100.25 host systemd[1]: Stopping ale-scan.service - the scanner...\n"
               "1200.75 host systemd[1]: Started ale-scan.service - the scanner.\n")

    def test_journal_starts(self):
        self.assertEqual(wl.journal_starts(self.JOURNAL), [1000.5, 1200.75])
        self.assertEqual(wl.journal_starts("-- No entries --\n"), [])

    def test_the_first_start_on_the_current_build(self):
        self.assertEqual(wl.scanner_since(1100.0, [1000.5, 1200.75, 1300.0])[0], 1200.75)
        self.assertEqual(wl.scanner_since(1250.0, [1000.5, 1200.75])[0], 1250.0)
        self.assertEqual(wl.scanner_since(None, [1000.5]), (None, "no scanner build in the checkout"))

    def test_scanner_start_reads_the_build_and_the_user_journal(self):
        os.makedirs(TMP, exist_ok=True)
        d = tempfile.mkdtemp(prefix="wl_build.", dir=TMP)
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "build"))
        b = os.path.join(d, wl.SCANNER_BUILD)
        open(b, "w").close()
        os.utime(b, (1100.0, 1100.0))
        seen = {}

        def fake(argv, **kw):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, stdout=self.JOURNAL, stderr="")
        self.assertEqual(wl.scanner_start(d, run=fake)[0], 1200.75)
        self.assertEqual(seen["argv"][:4], ["journalctl", "--user", "-u", wl.SCANNER_UNIT])
        self.assertEqual(wl.scanner_start(d, run=lambda a, **k: subprocess.CompletedProcess(a, 1, "", ""))[0], 1100.0)
        self.assertIsNone(wl.scanner_start(os.path.join(d, "none"), run=fake)[0])

    def test_rows_before_the_build_are_not_read_and_the_report_says_from_when(self):
        now = time.time()
        old = [scanner_row(now - 3000, label=None)]
        new = [scanner_row(now - 60)]
        os.makedirs(TMP, exist_ok=True)
        folder = tempfile.mkdtemp(prefix="wl_rows.", dir=TMP)
        self.addCleanup(shutil.rmtree, folder, True)
        day = time.strftime("%Y%m%d", time.gmtime(now))
        with open(os.path.join(folder, f"words-{day}.jsonl"), "w") as f:
            for w in old + new:
                f.write(json.dumps(w) + "\n")
        whole = wl.station_report({SVC_A: folder}, LABELS, now - 3600)
        self.assertEqual(whole["services"][SVC_A]["unlabelled"], {"station": len(old)})
        cut = wl.station_report({SVC_A: folder}, LABELS, now - 600)
        self.assertEqual(cut["services"][SVC_A]["unlabelled"], {})
        cut.update(since_s=3600, read_s=600, read_from="the scanner's first start on its current build")
        lines = []
        self.assertEqual(wl.judge("gangleri", cut, lines.append), 0)
        self.assertIn("received since the scanner's first start on its current build, 10 min", lines[0])


if __name__ == "__main__":
    unittest.main()
