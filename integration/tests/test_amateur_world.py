#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the amateur world (design section 7, docs/amateur-world.md).

  python3 -I tests/test_amateur_world.py [-v]

Every MARS channel and schedule here is made up (dials no MARS plan uses, rows of no real
net); the amateur channels are HFLINK's public HFN list. Scratch goes under $TMPDIR (the
repo's .tmp/ when unset) and is left for inspection.

  - the plan: tools/qrg_plan.py --hflink makes plans/amateur/hfn, hfn-auto and hfn-rtlsdr exactly as
    committed, from plans/amateur/hflink-2019-hfn.txt; nine USA-column HFN channels with
    HFLINK labels, the NET+ mark, and the US automatic-control flag (01B, on 160 m, has
    none); the same set as openALE's nets/USA.ale NET:HFN when sources/ is there; a
    malformed source row is refused
  - tools/merge_plan.py: MARS and amateur in one plan of world both; MARS's record and wwv
    lines kept, the amateur chan lines carried, --auto-only, an amateur channel on a MARS
    dial left out, refusals, mode 0600, nothing printed carries a frequency
  - tools/daylog.py --world: amateur words to the amateur log, never MARS's, each with its
    own fallback
  - the launcher (scripts/ale_scan_gangleri.sh, fake ale-scan): the world from GALE_WORLD,
    local/world or the default; the amateur world writes only under local/amateur and the
    amateur store, reads no MARS setting, plan, identity or key, and refuses each; world
    both merges a plain plan and a schedule's scan slots (never a net slot) and splits the
    words by world
  - the station engine and the catch-up in the amateur world: amateur captures and
    fallback only
  - ale-scan itself (build/ale-scan, when built; numpy and scipy for the I/Q): the HFN plan
    through --replay, words tagged amateur; a merged plan, each word tagged with its
    channel's world; the control socket: plan "hfn", world, labels and no frequency in
    status, cycle and trim fields, the identity re-read on reload-identity and SIGHUP
    without a restart, an empty identity is LISTEN ONLY, and a plan of another world refused
"""
import datetime
import glob
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
sys.path.insert(0, os.path.join(REPO, "tools"))
import lqa_db  # noqa: E402
import merge_plan  # noqa: E402
import qrg_plan  # noqa: E402
import scan_set  # noqa: E402

SOURCE = os.path.join(REPO, "plans", "amateur", "hflink-2019-hfn.txt")
HFN = os.path.join(REPO, "plans", "amateur", "hfn")
HFN_AUTO = os.path.join(REPO, "plans", "amateur", "hfn-auto")
HFN_RTLSDR = os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr")
OPENALE_USA = os.path.join(REPO, "sources", "forks", "dl3hc__openALE", "nets", "USA.ale")
ALE_SCAN = os.path.join(REPO, "build", "ale-scan")
ALE_ENGINE = os.path.join(REPO, "build", "ale-engine")
VECTOR = os.path.join(REPO, "sources", "external", "wave-owl__ale-core", "vectors", "ack_dl1abc.wav")
# The public tree has no sources/: the tests that read it skip on its absence alone.
HAVE_SOURCES = os.path.exists(os.path.join(REPO, "sources"))
NO_SOURCES = "sources/ not present"
HFN_LABELS = ["01BALE", "03DALE", "07DALE", "10DALE", "14BALE", "18AALE", "21BALE", "24BALE", "28BALE"]
# Made-up MARS plans: test-only dials.
FAKE_MARS = """# fake MARS plan for tests
rate 8000000
bw_khz 7000
dwell 2.0
wwv auto 240.0 25.0
window 4120000 4100000 4111000
window 9120000 9100000
record 4111000:FAKE-NET
"""


def scratch(prefix):
    os.makedirs(TMP, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=TMP)


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    if mode is not None:
        os.chmod(path, mode)


def plan_lines(path):
    with open(path) as f:
        return [l.strip() for l in f if l.strip() and not l.startswith("#")]


def chan_labels(path):
    """{dial Hz: the chan line's label} of a plan, None where the line gives "-"."""
    out = {}
    for l in plan_lines(path):
        w = l.split()
        if w[0] == "chan":
            out[int(float(w[1]))] = None if w[2] == "-" else w[2]
    return out


class Plan(unittest.TestCase):
    def make(self, *extra):
        d = scratch("hfn_plan.")
        out = os.path.join(d, "plan")
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "qrg_plan.py"), "--hflink",
                        "plans/amateur/hflink-2019-hfn.txt", "--net", "HFN", "--wwv-khz", "auto",
                        "--service-table", "plans/services/amateur.json",
                        "--wwv-every-min", "240", "--wwv-mins", "25", "--scan-rate", "2", "-o", out, *extra],
                       cwd=REPO, check=True, capture_output=True)
        with open(out) as f:
            return f.read()

    def test_committed_plans_are_the_builders_output(self):
        with open(HFN) as f:
            self.assertEqual(self.make(), f.read())
        with open(HFN_AUTO) as f:
            self.assertEqual(self.make("--auto-only"), f.read())
        with open(HFN_RTLSDR) as f:  # an RTL-SDR's plan: 2 MS/s (WWV blocks divide it), 1600 kHz
            self.assertEqual(self.make("--rate", "2000000", "--bw-khz", "1600"), f.read())

    def test_source_rows(self):
        segments = qrg_plan.read_service_table(os.path.join(REPO, "plans", "services", "amateur.json"))[1]
        header, chans = qrg_plan.parse_hflink(SOURCE, "HFN", "USA", segments)
        self.assertEqual([c["label"] for c in chans], HFN_LABELS)
        self.assertTrue(any("V2019MAY09D" in h for h in header))
        self.assertTrue(any("https://hflink.com/channels/" in h for h in header))
        self.assertEqual([c["label"] for c in chans if not c["auto"]], ["01BALE"])   # 160 m: no automatic control
        self.assertEqual([c["label"] for c in chans if not c["plus"]], ["01BALE", "21BALE", "24BALE"])
        # The EUR column's HFN set has no 160 m channel (01B is HFL+ there).
        self.assertEqual(len(qrg_plan.parse_hflink(SOURCE, "HFN", "EUR")[1]), 8)

    def test_plan_parses_as_ale_scan_reads_it(self):
        lines = plan_lines(HFN)
        self.assertIn("service amateur", lines)
        dials = [int(x) for l in lines if l.startswith("window ") for x in l.split()[2:]]
        chans = [l.split() for l in lines if l.startswith("chan ")]
        self.assertEqual(sorted(dials), sorted(int(c[1]) for c in chans))
        self.assertEqual([c[2] for c in chans], HFN_LABELS)
        self.assertTrue(all(c[3] == "amateur" for c in chans))
        rate = int(next(l.split()[1] for l in lines if l.startswith("rate ")))
        half = min(7000 * 1000, rate) / 2 - qrg_plan.EDGE_GUARD_HZ
        for l in lines:
            if l.startswith("window "):
                c, ds = int(l.split()[1]), [int(x) for x in l.split()[2:]]
                for d in ds:   # inside the window, and clear of the LO
                    self.assertGreaterEqual(d, c - half)
                    self.assertLessEqual(d + qrg_plan.AUDIO_HZ, c + half)
                    self.assertGreater(abs(d + qrg_plan.AUDIO_HZ // 2 - c), qrg_plan.DC_GUARD_HZ)
        auto = plan_lines(HFN_AUTO)
        self.assertNotIn("01BALE", " ".join(auto))
        self.assertEqual(sum(1 for l in auto if l.startswith("chan ")), 8)

    @unittest.skipUnless(HAVE_SOURCES, NO_SOURCES)
    @unittest.skipUnless(os.path.exists(OPENALE_USA), "sources/ not here")
    def test_matches_openale(self):
        ids, net = {}, None
        with open(OPENALE_USA) as f:
            for line in f:
                if line.startswith("ID:"):
                    p = line.split()
                    ids[p[0][3:]] = int(p[1])
                elif line.startswith("NET:HFN "):
                    net = line.split()[1].split(",")
        want = sorted(ids[i] for i in net)
        got = sorted(c["hz"] for c in qrg_plan.parse_hflink(SOURCE, "HFN", "USA")[1])
        self.assertEqual(got, want)

    def test_the_service_and_its_segments_come_from_its_table(self):
        """No service's name or rule is in qrg_plan: --hflink needs the service's table, and a
        table the loader refuses stops it, naming the file."""
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "qrg_plan.py"), "--hflink", SOURCE,
                            "--net", "HFN"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--service-table", r.stderr)
        d = scratch("hfn_table.")
        bad = os.path.join(d, "test-svc.json")
        with open(bad, "w") as f:
            f.write('{"version": 9}')
        with self.assertRaises(SystemExit) as e:
            qrg_plan.read_service_table(bad)
        self.assertIn("refused", str(e.exception))
        # Another service's segments mark other channels: none here.
        _, chans = qrg_plan.parse_hflink(SOURCE, "HFN", "USA", [])
        self.assertFalse(any(c["auto"] for c in chans))

    def test_malformed_row_refused(self):
        d = scratch("hfn_bad.")
        bad = os.path.join(d, "bad.txt")
        write(bad, "01843.0 USB ALE 01B 01BALE HFN\n")
        with self.assertRaises(SystemExit):
            qrg_plan.parse_hflink(bad, "HFN")
        write(bad, "01843.0 LSB ALE 01B 01BALE HFN HFL+ HFL+ - HFL+ HFL+ HFL HFL 15.0\n")
        with self.assertRaises(SystemExit):
            qrg_plan.parse_hflink(bad, "HFN")


class Merge(unittest.TestCase):
    def setUp(self):
        self.d = scratch("merge_plan.")
        self.mars = os.path.join(self.d, "fake.plan")
        write(self.mars, FAKE_MARS)

    def run_merge(self, *extra, mars=None, ham=HFN):
        out = os.path.join(self.d, "merged.plan")
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "merge_plan.py"), "--plan", "mars",
                            mars or self.mars, "--plan", "amateur", ham, "-o", out, *extra], capture_output=True, text=True)
        return r, out

    def test_merged(self):
        r, out = self.run_merge()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
        lines = plan_lines(out)
        self.assertIn("services mars amateur", lines)
        self.assertIn("record 4111000:FAKE-NET", lines)
        self.assertIn("wwv auto 240.0 25.0", lines)
        dials = sorted(int(x) for l in lines if l.startswith("window ") for x in l.split()[2:])
        hfn = [int(x) for l in plan_lines(HFN) if l.startswith("window ") for x in l.split()[2:]]
        self.assertEqual(dials, sorted([4100000, 4111000, 9100000] + hfn))
        chans = [l.split() for l in lines if l.startswith("chan ")]
        self.assertEqual(sorted(c[2] for c in chans if c[3] == "amateur"), sorted(HFN_LABELS))
        self.assertEqual([c[2] for c in chans if c[3] == "mars"], ["-", "-", "-"])   # named by place
        self.assertIn("12 channels in", r.stderr)
        self.assertIn("(mars 3, amateur 9)", r.stderr)
        ham = {int(c[1]) for c in chans if c[3] == "amateur"}
        for l in lines:
            if l.startswith("window "):   # each window holds one world only (v1.9)
                ds = {int(x) for x in l.split()[2:]}
                self.assertTrue(ds <= ham or not ds & ham, l)
        self.assertNotRegex(r.stderr, r"\d{4,}")      # nothing printed carries a frequency

    def test_auto_only(self):
        r, out = self.run_merge("--auto-only", "amateur")
        self.assertEqual(r.returncode, 0, r.stderr)
        labels = [l.split()[2] for l in plan_lines(out) if l.startswith("chan ") and l.split()[3] == "amateur"]
        self.assertEqual(len(labels), 8)
        self.assertNotIn("01BALE", labels)
        self.assertNotIn(1843000, [int(x) for l in plan_lines(out) if l.startswith("window ") for x in l.split()[2:]])

    def test_clash_left_to_mars(self):
        write(self.mars, FAKE_MARS.replace("window 9120000 9100000", "window 7120000 7102000"))
        r, out = self.run_merge()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("07DALE", " ".join(plan_lines(out)))
        self.assertIn("1 channel(s) on another service's dial left out", r.stderr)

    def test_scan_rate_makes_the_dwell(self):
        """MIL-STD-188-141B A.4.2.1 and Table A-XV: with a scan_rate line the merged dwell makes one cycle
        Ts = C / rate over the merged windows, whatever dwell each plan says."""
        lines = plan_lines(HFN)
        self.assertIn("scan_rate 2", lines)
        self.assertIn("dwell 1.125", lines)       # 9 channels, 4 windows: Ts = 4.5 s at 2 channels per second
        self.assertIn("dwell 1.0", plan_lines(HFN_AUTO))   # 8 channels, 4 windows: 4.0 s
        r, out = self.run_merge()
        self.assertEqual(r.returncode, 0, r.stderr)
        merged = plan_lines(out)
        windows = [l for l in merged if l.startswith("window ")]
        chans = [l for l in merged if l.startswith("chan ")]
        dwell = float(next(l.split()[1] for l in merged if l.startswith("dwell ")))
        self.assertIn("scan_rate 2", merged)
        self.assertAlmostEqual(len(windows) * dwell, len(chans) / 2, places=2)
        self.assertGreaterEqual(dwell, 0.5)          # Td(2) min, 500 ms: every channel watched a whole dwell
        self.assertIn("(2 channels per second)", r.stderr)
        r, out = self.run_merge("--auto-only", "amateur")
        merged = plan_lines(out)
        dwell = float(next(l.split()[1] for l in merged if l.startswith("dwell ")))
        n_w = len([l for l in merged if l.startswith("window ")])
        n_c = len([l for l in merged if l.startswith("chan ")])
        self.assertAlmostEqual(n_w * dwell, n_c / 2, places=2)
        bad = os.path.join(self.d, "bad.plan")
        write(bad, open(HFN).read().replace("scan_rate 2", "scan_rate 0"))
        r = self.run_merge(ham=bad)[0]
        self.assertEqual(r.returncode, 2)
        self.assertIn("scan_rate is above 0", r.stderr)

    def test_refusals(self):
        nohfn = os.path.join(self.d, "hfn-norate.plan")
        write(nohfn, open(HFN).read().replace("scan_rate 2\n", "").replace("dwell 1.125", "dwell 2.0"))
        write(self.mars, FAKE_MARS.replace("dwell 2.0", "dwell 3.0"))
        self.assertNotEqual(self.run_merge(ham=nohfn)[0].returncode, 0)   # no scan rate: dwells must agree
        self.assertEqual(self.run_merge()[0].returncode, 0)               # a scan rate makes the dwell
        write(self.mars, "world amateur\n" + FAKE_MARS)
        r = self.run_merge()[0]
        self.assertEqual(r.returncode, 2)
        self.assertIn("the plan says world amateur, not mars", r.stderr)
        write(self.mars, FAKE_MARS)
        self.assertEqual(self.run_merge(mars=HFN)[0].returncode, 2)         # HFN is amateur's, not mars's
        write(self.mars, "world both\n" + FAKE_MARS)
        self.assertEqual(self.run_merge()[0].returncode, 2)
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "merge_plan.py"), "--plan", "amateur", HFN,
                            "--plan", "amateur", HFN, "-o", os.path.join(self.d, "x")], capture_output=True, text=True)
        self.assertIn("two plans of one service", r.stderr)


class ScanCall(unittest.TestCase):
    """The scanning call a call to the network opens with (MIL-STD-188-141B A.5.5.3.1, Table A-XV):
    2 Trw for each channel of the service's scan plan, never under one scan period, at most Ts max."""

    def table(self, plan):
        t = json.load(open(os.path.join(REPO, "plans", "services", "amateur.json")))
        t["receive"]["scan_plan"] = plan
        return t

    def under_repo(self, name):
        """A plan path under the station directory (here the repo), as the table's scan_plan must be."""
        os.makedirs(os.path.join(REPO, ".tmp"), exist_ok=True)
        d = tempfile.mkdtemp(prefix="scan_call.", dir=os.path.join(REPO, ".tmp"))
        self.addCleanup(shutil.rmtree, d, True)
        return os.path.relpath(os.path.join(d, name), REPO)

    def test_tsc_from_the_scan_plan(self):
        ms, why = scan_set.scan_call_ms(self.table("plans/amateur/hfn"), REPO)
        self.assertIsNone(why)
        self.assertEqual(ms, 9 * 2 * 392.0)       # 9 channels: 7056 ms, over Ts = 4.5 s at 2 per second
        self.assertGreaterEqual(ms, 9 / 2 * 1000)
        self.assertEqual(scan_set.scan_call_ms(self.table("plans/amateur/hfn-auto"), REPO)[0], 8 * 2 * 392.0)

    def test_slow_rate_and_cap(self):
        rel = self.under_repo("slow.plan")
        write(os.path.join(REPO, rel), open(HFN).read().replace("scan_rate 2", "scan_rate 0.5"))
        self.assertEqual(scan_set.scan_call_ms(self.table(rel), REPO)[0], 9 / 0.5 * 1000)   # Tsc >= Ts = 18 s
        write(os.path.join(REPO, rel), open(HFN).read().replace("scan_rate 2", "scan_rate 0.1"))
        self.assertEqual(scan_set.scan_call_ms(self.table(rel), REPO)[0], 50000)            # Ts max

    def test_no_rate_is_a_single_channel_call(self):
        rel = self.under_repo("norate.plan")
        write(os.path.join(REPO, rel), open(HFN).read().replace("scan_rate 2\n", ""))
        ms, why = scan_set.scan_call_ms(self.table(rel), REPO)
        self.assertEqual(ms, 0)
        self.assertIn("no scan_rate", why)
        ms, why = scan_set.scan_call_ms(self.table("plans/amateur/none.txt"), REPO)
        self.assertEqual(ms, 0)
        self.assertIn("net schedule", why)


class DayLog(unittest.TestCase):
    def test_world_route(self):
        d = scratch("daylog_world.")
        mars, ham = os.path.join(d, "mars", "words"), os.path.join(d, "amateur", "words")
        os.makedirs(os.path.dirname(mars))
        os.makedirs(os.path.dirname(ham))
        lines = ['{"world":"mars","khz":1}', '{"world":"amateur","khz":2}', '{"khz":3}', '{"world":"amateurx"}']
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "daylog.py"), mars, "--world", "amateur", ham],
                       input="\n".join(lines) + "\n", text=True, check=True)
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        with open(f"{mars}-{day}.jsonl") as f:
            self.assertEqual(f.read().splitlines(), [lines[0], lines[2], lines[3]])
        with open(f"{ham}-{day}.jsonl") as f:
            self.assertEqual(f.read().splitlines(), [lines[1]])

    def test_world_fallback(self):
        d = scratch("daylog_world_fb.")
        mars = os.path.join(d, "mars", "words")
        os.makedirs(os.path.dirname(mars))
        ham = os.path.join(d, "gone", "words")          # no such directory: the write fails
        fb = os.path.join(d, "fb", "words")
        os.makedirs(os.path.dirname(fb))
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "daylog.py"), mars,
                            "--world", "amateur", ham, "--world-fallback", "amateur", fb],
                           input='{"world":"amateur","khz":2}\n', text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        self.assertTrue(os.path.exists(f"{fb}-{day}.jsonl"))
        self.assertEqual(glob.glob(os.path.join(d, "mars", "*")), [])


class Lqa(unittest.TestCase):
    """tools/lqa_db.py by service: every row tagged with its word's service (or none), every
    reader reads its own service only."""
    T0 = 1.8e9

    def setUp(self):
        self.d = scratch("lqa_world.")
        self.db = os.path.join(self.d, "lqa.sqlite")

    def words(self, path, specs):
        """specs: (khz, world or None, caller): one sounding (TIS) per spec, 10 s apart."""
        with open(path, "w") as f:
            for i, (khz, world, caller) in enumerate(specs):
                for j, (t, c) in enumerate((("TIS", caller[:3]), ("DATA", caller[3:6].ljust(3, "@")))):
                    w = {"unix": self.T0 + 10 * i + 0.4 * j, "khz": khz, "type": t, "chars": c, "word": f"{i:04x}{j:02x}",
                         "fec": 0, "votes": 48, "sinad": 20.0}
                    if world:
                        w["service"] = w["world"] = world
                    f.write(json.dumps(w) + "\n")

    def ingest(self, specs):
        log = os.path.join(self.d, "words.jsonl")
        self.words(log, specs)
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "lqa_db.py"), "--db", self.db, "--words", log],
                       check=True, capture_output=True)

    def rows(self, sql, *args):
        return sqlite3_rows(self.db, sql, args)

    def test_rows_tagged_and_never_crossed(self):
        self.ingest([(4100.0, "mars", "MARS01"), (3596.0, "amateur", "N0CALL"), (7102.0, None, "N0TEST"),
                     (4111.0, None, "MARS02")])
        # A word with no service is kept with none, never guessed by its dial.
        self.assertEqual(sorted(self.rows("select caller, world from transmissions"), key=lambda r: r[0]),
                         [("MARS01", "mars"), ("MARS02", None), ("N0CALL", "amateur"), ("N0TEST", None)])
        self.assertEqual({r[0] for r in self.rows("select world from words")}, {"mars", "amateur", None})
        # The view, and every reader, by world.
        self.assertEqual(sorted(r[0] for r in self.rows("select station from lqa where world = 'mars'")), ["MARS01"])
        self.assertEqual(sorted(r[0] for r in self.rows("select station from lqa where world = 'amateur'")), ["N0CALL"])
        for world, mine, other in (("mars", ("MARS01",), ("N0CALL", "N0TEST", "MARS02")),
                                   ("amateur", ("N0CALL",), ("MARS01", "MARS02", "N0TEST"))):
            r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "lqa_db.py"), "--db", self.db,
                                "--report", "--service", world, "--hours", "1e9"], capture_output=True, text=True, check=True)
            for c in mine:
                self.assertIn(c, r.stdout)
            for c in other:
                self.assertNotIn(c, r.stdout)
            # One service's callers, read by the service column: never another service's.
            self.assertEqual(sorted(r[0] for r in self.rows(SERVICE_CALLERS, world)), list(mine))

    def old_db(self):
        """A database from before worlds (no world column), two MARS rows and one HFN row."""
        import sqlite3
        db = sqlite3.connect(self.db)
        db.executescript(lqa_db.SCHEMA.replace(", world TEXT", "") + lqa_db.VIEW.replace("world, ", "")
                         .replace(" AND world IS NOT NULL", "").replace("GROUP BY world, ", "GROUP BY "))
        for i, (khz, caller) in enumerate(((4100.0, "MARS01"), (4111.0, "MARS02"), (14109.0, "N0CALL"))):
            db.execute("insert into transmissions (khz,start,end,caller,kind,words) values (?,?,?,?,?,?)",
                       (khz, self.T0 + i, self.T0 + i, caller, "sounding", 1))
            db.execute("insert into words (unix,khz,type,chars,word) values (?,?,?,?,?)",
                       (self.T0 + i, khz, "TIS", caller[:3], f"{i:06x}"))
        db.execute("insert into lqa_reports (tx,unix,khz,sender) values (3, ?, 14109.0, 'N0CALL')", (self.T0,))
        db.commit()
        db.close()

    def test_migration_counts_and_is_idempotent(self):
        self.old_db()
        # Unmigrated: no service column, so no reader can pick one service's rows from it.
        self.assertNotIn("world", {r[1] for r in self.rows("PRAGMA table_info(transmissions)")})
        station, svcs = self.tables()
        run = lambda: json.loads(subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "lqa_db.py"),
                                                 "--db", self.db, "--migrate-service", "--station-dir", station,
                                                 "--services-dir", svcs], capture_output=True, text=True, check=True,
                                                env=dict(os.environ, GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()))).stdout)
        first = run()
        copy = first.pop("copy")
        self.assertEqual(first, {"words": {"mars": 2, "amateur": 1, "left": 0},
                                 "transmissions": {"mars": 2, "amateur": 1, "left": 0},
                                 "lqa_reports": {"amateur": 1, "left": 0}})
        self.assertRegex(copy, r"lqa\.sqlite\.pre-service-\d{8}T\d{6}Z$")   # copied first, whole
        self.assertEqual(sqlite3_rows(copy, "select count(*) from transmissions where world is null", ()), [(3,)])
        self.assertEqual(run(), {"copy": None, "words": {"left": 0}, "transmissions": {"left": 0},
                                 "lqa_reports": {"left": 0}})
        self.assertEqual(self.rows("select caller from transmissions where world = 'amateur'"), [("N0CALL",)])
        self.assertEqual(sorted(self.rows("select station from lqa where world = 'mars'")), [("MARS01",), ("MARS02",)])

    def tables(self):
        """A station with two worked services whose scan plans hold the old database's dials."""
        station = os.path.join(self.d, "station")
        write(os.path.join(station, "plans", "m.plan"), "service mars\n" + FAKE_MARS)
        with open(HFN) as f:
            write(os.path.join(station, "plans", "hfn"), f.read())
        svcs = os.path.join(self.d, "services")
        os.makedirs(svcs)
        os.chmod(svcs, 0o755)
        with open(os.path.join(REPO, "plans", "services", "amateur.json")) as f:
            a = json.load(f)
        a["receive"]["scan_plan"] = "plans/hfn"
        m = json.loads(json.dumps(a))
        m.update(service="mars", display_name="MARS")
        m["receive"]["scan_plan"] = "plans/m.plan"
        for n, t in (("amateur", a), ("mars", m)):
            write(os.path.join(svcs, n + ".json"), json.dumps(t), 0o644)
        return station, svcs

    def test_merge_from_an_old_database_keeps_its_rows_untagged(self):
        self.old_db()
        dst = os.path.join(self.d, "store.sqlite")
        n = lqa_db.merge_from(dst, self.db)
        self.assertEqual(n["missing"], 0)
        self.assertEqual(sorted(sqlite3_rows(dst, "select caller, world from transmissions", ())),
                         [("MARS01", None), ("MARS02", None), ("N0CALL", None)])   # placed by --migrate-service
        self.assertEqual(sqlite3_rows(dst, "select count(*) from words where world is null", ()), [(3,)])

    def test_proofs_count_one_service_only(self):
        # tools/proofs_onair.py's LQA query for one service (--service), run against a database in a
        # made-up home: that service's rows only. A database from before services counts for none.
        import proofs_onair
        home = os.path.join(self.d, "home")
        os.makedirs(os.path.join(home, "greybeard-ale", "local"))
        for migrated in (False, True):
            self.old_db()
            if migrated:
                lqa_db.migrate_service(self.db, {4100000: {"mars"}, 4111000: {"mars"}, 14109000: {"amateur"}})
            shutil.copy(self.db, os.path.join(home, "greybeard-ale", "local", "lqa.sqlite"))
            os.remove(self.db)
            r = subprocess.run([sys.executable, "-I", "-c", proofs_onair.lqa_code("mars")],
                               env=dict(os.environ, HOME=home), capture_output=True, text=True, check=True)
            got = json.loads(r.stdout)
            want = (2, 2, 2, 0) if migrated else (0, 0, 0, 0)
            self.assertEqual((got["tx"], got["stations"], got["channels"], got["lqa"]), want, migrated)
        for bad in ("both", "Mars", "a b", None):
            with self.assertRaises(ValueError):
                proofs_onair.lqa_code(bad)


# One service's callers from transmissions (the service column is still named world).
SERVICE_CALLERS = ("SELECT caller FROM transmissions WHERE world = ? AND caller IS NOT NULL AND caller != '' "
                   "GROUP BY caller")


def sqlite3_rows(path, sql, args):
    import sqlite3
    db = sqlite3.connect(path)
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


# The fake ale-scan: logs its arguments and the GALE_ settings it was given, prints one word
# of each world, and exits FAKE_RC (default 0); with FAKE_RUNS=N it exits 3 on run N+1.
FAKE_SCAN = r"""#!/bin/bash
d=$(dirname "$0")/..
echo "$*" >> "$d/scan.args"
env | grep '^GALE_' | sort > "$d/scan.env"
n=$(( $(cat "$d/scan.runs" 2>/dev/null || echo 0) + 1 )); echo $n > "$d/scan.runs"
w=local/wwv
while [ $# -gt 0 ]; do [ "$1" = --wwv-dir ] && w=$2; shift; done
mkdir -p "$w"
echo '{"service":"mars","world":"mars","khz":1.0,"w":"m"}'
echo '{"service":"amateur","world":"amateur","khz":2.0,"w":"a"}'
[ -n "${FAKE_RUNS:-}" ] && [ "$n" -gt "$FAKE_RUNS" ] && exit 3
exit 0
"""
STUBS = {
    "sudo": '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n',
    "systemctl": ('#!/bin/sh\n[ "$1" = --user ] && { echo active; exit 0; }\n'
                  'case $1 in is-enabled) echo disabled ;; is-active) echo inactive ;; esac\nexit 0\n'),
    "pgrep": "#!/bin/sh\nexit 1\n",
    "mountpoint": "#!/bin/sh\nexit 0\n",
}


def tree(root):
    """Every file under ROOT, relative."""
    out = []
    for dp, _, fs in os.walk(root):
        out += [os.path.relpath(os.path.join(dp, f), root) for f in fs]
    return sorted(out)


class Services(unittest.TestCase):
    """The scanner's launchers with two services (docs/station-controller.md, "The scanner"): the
    public amateur table as it ships and a made-up MARS table, each with its own folders."""

    def setUp(self):
        self.base = os.path.realpath(scratch("scan_services."))
        self.repo = os.path.join(self.base, "repo")
        for d in ("scripts", "tools", "build", "plans"):
            os.makedirs(os.path.join(self.repo, d))
        for d in ("bin", "run"):
            os.makedirs(os.path.join(self.base, d))
        for n in ("ale_scan_gangleri.sh", "lib_store.sh", "ale_engine_station.sh", "ale_catchup_station.sh"):
            shutil.copy(os.path.join(EXAMPLE, "scripts", n), os.path.join(self.repo, "scripts"))
        for n in ("daylog.py", "store_catchup.py", "merge_plan.py", "qrg_plan.py", "ale_schedule.py", "services.py",
                  "scan_set.py", "channels.py", "sdr_input.py"):  # scan_set checks the plans against the channel table
            shutil.copy(os.path.join(REPO, "tools", n), os.path.join(self.repo, "tools"))
        shutil.copytree(os.path.join(REPO, "plans", "amateur"), os.path.join(self.repo, "plans", "amateur"))
        write(os.path.join(self.repo, "build", "ale-scan"), FAKE_SCAN, 0o755)
        write(os.path.join(self.repo, "build", "ale-engine"),
              '#!/bin/sh\necho "$*" >> "$(dirname "$0")/../engine.args"\n', 0o755)
        for n, t in STUBS.items():
            write(os.path.join(self.base, "bin", n), t, 0o755)
        self.store = os.path.join(self.base, "srv")
        self.g = os.path.join(self.store, "greybeard-ale", "gangleri")
        os.makedirs(self.g)
        write(os.path.join(self.repo, "local", "net_plans", "x.plan"), FAKE_MARS)
        self.services = os.path.join(self.base, "services")
        os.makedirs(self.services)
        os.chmod(self.services, 0o755)
        with open(os.path.join(REPO, "plans", "services", "amateur.json")) as f:
            self.table("amateur", json.load(f))
        with open(os.path.join(REPO, "tests", "fixtures", "services", "test-svc.json")) as f:
            m = json.load(f)
        m.update(service="mars", display_name="MARS")
        m["receive"].update(scan_plan="local/net_plans/x.plan", overflow_engine=True, trim=None)
        m["data"] = {"word_log": "<terminal>/words", "captures": "<terminal>/captures", "spool": "<terminal>/spool",
                     "store": "<terminal>", "fallback": "fallback"}
        m["keying"]["identity_file"] = None
        self.table("mars", m)

    def table(self, name, t):
        path = os.path.join(self.services, name + ".json")
        write(path, json.dumps(t), 0o644)
        self.tables = getattr(self, "tables", {})
        self.tables[name] = t

    def env(self, **more):
        e = {k: v for k, v in os.environ.items() if not k.startswith("GALE_")}
        e.update(PATH=os.path.join(self.base, "bin") + os.pathsep + e.get("PATH", "/usr/bin:/bin"),
                 HOME=self.base, XDG_RUNTIME_DIR=os.path.join(self.base, "run"),
                 WWV_LIVE=os.path.join(self.base, "no-wwv-live"), GALE_CONTROL="", GALE_STORE=self.store,
                 GALE_TERMINAL_DIR=self.g, GREYBEARD_SERVICES_DIR=self.services,
                 GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()))
        e.update(more)
        return e

    def launch(self, *argv, **more):
        return subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_scan_gangleri.sh"), *argv],
                              env=self.env(**more), capture_output=True, text=True, timeout=120)

    def args(self):
        with open(os.path.join(self.repo, "scan.args")) as f:
            return f.read().splitlines()[-1].split()

    def day(self):
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")

    def words(self, d):
        try:
            with open(os.path.join(d, f"words-{self.day()}.jsonl")) as f:
                return [json.loads(l)["w"] for l in f]
        except FileNotFoundError:
            return []

    def plan(self):
        a = self.args()
        return plan_lines(os.path.join(self.repo, a[a.index("--plan") + 1]))

    def test_each_service_scanned_into_its_own_folders(self):
        r = self.launch()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.words(f"{self.g}/words"), ["m"])
        self.assertEqual(self.words(f"{self.g}/amateur/words"), ["a"])
        a = self.args()
        self.assertEqual(a[a.index("--services") + 1], "amateur,mars")
        self.assertEqual(a[a.index("--default-service") + 1], "mars")      # the base: overflow allowed
        self.assertEqual(a[a.index("--plan-dir") + 1], "local/scan")
        self.assertEqual(a[a.index("--spool") + 1], f"{self.g}/spool")
        self.assertEqual(a[a.index("--results") + 1], f"{self.g}/captures")
        self.assertIn("--overflow-engine", a)
        self.assertEqual(a[a.index("--own") + 1], "local/amateur/own_address.txt")
        lines = self.plan()
        self.assertIn("services amateur mars", lines)
        self.assertIn("local-only amateur", lines)          # amateur's table: never the overflow engine
        self.assertIn("trimmable amateur", lines)
        self.assertNotIn("local-only mars", lines)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.repo, a[a.index("--plan") + 1])).st_mode), 0o600)
        self.assertNotRegex(r.stderr, r"(?<![0-9a-f])\d{6,}")  # no frequency said (the plan's name is a hash)

    def test_the_engine_port_is_a_setting(self):
        """GALE_ENGINE_PORT, default 7373 (set and empty too); anything but 1 to 65535 is refused
        and the scanner is never started."""
        for setting, port in ((None, "7373"), ("", "7373"), ("7400", "7400")):
            r = self.launch(**({} if setting is None else {"GALE_ENGINE_PORT": setting}))
            self.assertEqual(r.returncode, 0, r.stderr)
            a = self.args()
            self.assertEqual(a[a.index("--engine") + 1], f"127.0.0.1:{port}", setting)
        before = self.scan_runs()
        for bad in ("x", "0", "07373", "65536", "-1", "7373 "):
            r = self.launch(GALE_ENGINE_PORT=bad)
            self.assertEqual(r.returncode, 2, (bad, r.stderr))
            self.assertIn("GALE_ENGINE_PORT is a port, 1 to 65535", r.stderr)
        self.assertEqual(self.scan_runs(), before)

    def scan_runs(self):
        with open(os.path.join(self.repo, "scan.args")) as f:
            return len(f.read().splitlines())

    def test_a_service_turned_off_leaves_the_scan(self):
        write(os.path.join(self.repo, "local", "scan", "services-on"), "amateur\n")
        r = self.launch()
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.plan()
        self.assertIn("services amateur", lines)
        self.assertFalse([l for l in lines if l.startswith("chan ") and l.split()[3] == "mars"])
        a = self.args()
        self.assertEqual(a[a.index("--services") + 1], "amateur,mars")     # its folders stay ready
        self.assertEqual(self.words(f"{self.g}/amateur/words"), ["a"])
        write(os.path.join(self.repo, "local", "scan", "services-on"), "amateur\nmars\n")
        r = self.launch()
        self.assertIn("services amateur mars", self.plan())

    def test_a_word_of_no_service_here_is_dropped(self):
        t = dict(self.tables["amateur"], worked=False)
        self.table("amateur", t)
        r = self.launch()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.words(f"{self.g}/words"), ["m"])               # never amateur's word
        self.assertEqual(self.words(f"{self.g}/amateur/words"), [])
        self.assertIn("dropped, never written to another's", r.stderr)

    def schedule(self, mode):
        write(os.path.join(self.repo, "local", "net_schedule.txt"),
              "".join(f"{d} 0000 local/net_plans/x.plan {mode}\n" for d in ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")))
        m = json.loads(json.dumps(self.tables["mars"]))
        m["receive"]["scan_plan"] = "local/net_schedule.txt"
        self.table("mars", m)

    def test_schedule_net_slot_alone_free_slot_merged(self):
        self.schedule("net")
        r = self.launch(FAKE_RUNS="1")
        self.assertEqual(r.returncode, 3, r.stderr)        # the second slot's run ends the test
        lines = self.plan()
        self.assertIn("services mars", lines)
        self.assertIn("--no-wwv", self.args())
        self.schedule("scan")
        os.remove(os.path.join(self.repo, "scan.runs"))
        r = self.launch(FAKE_RUNS="1")
        self.assertIn("services amateur mars", self.plan())   # the free slot joins the others
        self.assertNotIn("--no-wwv", self.args())

    def test_two_schedules_and_a_plan_argument_refused(self):
        self.schedule("scan")
        a = json.loads(json.dumps(self.tables["amateur"]))
        a["receive"]["scan_plan"] = "local/net_schedule.txt"
        self.table("amateur", a)
        r = self.launch()
        self.assertEqual(r.returncode, 2)
        self.assertIn("two services have a net schedule: amateur, mars", r.stderr)
        r = self.launch("plans/amateur/hfn")
        self.assertEqual(r.returncode, 2)
        self.assertIn("a PLAN argument is retired", r.stderr)

    def test_engine_routes_captures_by_service(self):
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_engine_station.sh")], env=self.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.repo, "engine.args")) as f:
            a = f.read().split()
        self.assertEqual(a[a.index("--captures") + 1], f"{self.g}/captures")
        i = a.index("--service-plan")
        self.assertEqual(a[i + 1:i + 3], ["amateur", os.path.join(self.repo, "plans", "amateur", "hfn")])
        i = a.index("--service-captures")
        self.assertEqual(a[i + 1:i + 3], ["amateur", f"{self.g}/amateur/captures"])
        self.assertEqual(a[a.index("--local-only") + 1], "amateur")
        self.assertEqual(a.count("--local-only"), 1)

    def test_the_engine_listens_on_the_launchers_port_setting(self):
        """GALE_ENGINE_PORT, as the launcher takes it: default 7373 (set and empty too), 1 to 65535
        or refused before the engine starts."""
        engine = os.path.join(self.repo, "scripts", "ale_engine_station.sh")
        args = os.path.join(self.repo, "engine.args")

        def run(**more):
            return subprocess.run(["bash", engine], env=self.env(**more), capture_output=True, text=True, timeout=60)

        def runs():
            if not os.path.exists(args):
                return []
            with open(args) as f:
                return f.read().splitlines()
        for setting, port in ((None, "7373"), ("", "7373"), ("7400", "7400")):
            r = run(**({} if setting is None else {"GALE_ENGINE_PORT": setting}))
            self.assertEqual(r.returncode, 0, r.stderr)
            a = runs()[-1].split()
            self.assertEqual(a[a.index("--listen") + 1], f"127.0.0.1:{port}", setting)
        before = len(runs())
        for bad in ("x", "0", "07373", "65536", "-1", "7373 "):
            r = run(GALE_ENGINE_PORT=bad)
            self.assertEqual(r.returncode, 2, (bad, r.stderr))
            self.assertIn("GALE_ENGINE_PORT is a port, 1 to 65535", r.stderr)
        self.assertEqual(len(runs()), before)

    def test_catchup_each_service_to_its_own(self):
        for fb, w in (("local/fallback/words", "m"), ("local/amateur/fallback/words", "a")):
            write(os.path.join(self.repo, fb, f"words-{self.day()}.jsonl"), json.dumps({"unix": 1, "w": w}) + "\n")
        r = subprocess.run(["bash", os.path.join(self.repo, "scripts", "ale_catchup_station.sh")], env=self.env(),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.words(f"{self.g}/words"), ["m"])
        self.assertEqual(self.words(f"{self.g}/amateur/words"), ["a"])


class Install(unittest.TestCase):
    """The scanner's units from the tables (docs/station-controller.md, "The scanner"): no PLAN,
    no world, and the tables' <terminal> as GALE_TERMINAL_DIR."""
    INSTALL = os.path.join(EXAMPLE, "scripts", "install_scan_unit.sh")

    def render(self, *opts):
        out = scratch("install_services.")
        r = subprocess.run(["bash", self.INSTALL, *opts, "--render", out], capture_output=True, text=True, timeout=30)
        units = {}
        if r.returncode == 0:
            for n in os.listdir(out):
                with open(os.path.join(out, n)) as f:
                    units[n] = f.read()
        return r, units

    def env(self, unit):
        return [l for l in unit.splitlines() if l.startswith("Environment=")]

    def test_terminal_dir_in_the_scanner_engine_and_catchup(self):
        r, u = self.render("--terminal-dir", "/srv/greybeard-store/greybeard-ale/gangleri")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = 'Environment="GALE_TERMINAL_DIR=/srv/greybeard-store/greybeard-ale/gangleri"'
        for n in ("ale-scan.service", "ale-engine.service", "ale-catchup.service"):
            self.assertIn(line, self.env(u[n]), n)
        self.assertIn("ExecStart=%h/greybeard-ale/scripts/ale_scan_gangleri.sh\n", u["ale-scan.service"])
        self.assertFalse([n for n in u if n.startswith("ale-world")])
        self.assertFalse([l for x in u.values() for l in self.env(x) if "WORLD" in l or "AMATEUR" in l])

    def test_retired_options_refused(self):
        for opts in (["~/greybeard-ale/plans/amateur/hfn"], ["--world", "both"], ["--amateur-store", "/x/amateur"],
                     ["--own-call", "N0CALL"], ["--words", "/x"], ["--captures", "/x"], ["--spool", "/x"]):
            r, _ = self.render(*opts)
            self.assertEqual(r.returncode, 2, opts)
            self.assertIn("retired", r.stderr, opts)


def have_iq():
    try:
        import numpy  # noqa: F401
        import scipy  # noqa: F401
    except ImportError:
        return False
    return os.path.exists(VECTOR)


def windows(path):
    return [(int(l.split()[1]), [int(x) for x in l.split()[2:]]) for l in plan_lines(path) if l.startswith("window ")]


def sparse(path, secs, rate=8_000_000):
    with open(path, "wb") as f:
        f.truncate(int(secs * rate) * 4)


def ctl(sock, line, wait=10):
    end = time.time() + wait
    while True:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect(sock)
            break
        except OSError:
            s.close()
            if time.time() > end:
                raise
            time.sleep(0.1)
    with s:
        s.sendall((line + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            got = s.recv(65536)
            if not got:
                break
            buf += got
    return json.loads(buf)


@unittest.skipUnless(os.access(ALE_SCAN, os.X_OK), "build/ale-scan not built")
class Scanner(unittest.TestCase):
    def setUp(self):
        self.d = scratch("ale_scan_world.")

    def replay_args(self, plan, iq):
        out = []
        for c, _ in windows(plan):
            f = iq.get(c)
            if f is None:
                f = os.path.join(self.d, f"w{c}.cs16")
                sparse(f, 12)
            out += ["--replay", f"{c}={f}"]
        return out

    def make_iq(self, center, signals, secs=6):
        f = os.path.join(self.d, f"w{center}.cs16")
        cmd = [sys.executable, os.path.join(HERE, "make_iq.py"), f, "--rate", "8000000", "--center-khz",
               str(center / 1000), "--secs", str(secs)]
        cmd += [f"{VECTOR}:{hz / 1000}:-30:0.2" for hz in signals]
        subprocess.run(cmd, check=True, capture_output=True)
        with open(f, "r+b") as fh:          # zeros after the call, out to 12 s
            fh.truncate(12 * 8_000_000 * 4)
        return f

    @unittest.skipUnless(HAVE_SOURCES, NO_SOURCES)
    @unittest.skipUnless(have_iq(), "numpy, scipy or the ALE vectors not here")
    def test_hfn_replay_words_amateur(self):
        c, ds = windows(HFN)[0]
        iq = {c: self.make_iq(c, [7102000])}
        r = subprocess.run([ALE_SCAN, "--plan", HFN, *self.replay_args(HFN, iq), "--cycles", "1",
                            "--wwv-dir", os.path.join(self.d, "wwv")], capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        words = [json.loads(l) for l in r.stdout.splitlines()]
        self.assertGreater(len(words), 3, r.stderr)
        self.assertTrue(all(w["service"] == w["world"] == "amateur" and abs(w["khz"] - 7102) < 0.001 for w in words))
        # Each word names its channel by the chan line's label (docs/station-controller.md, "What a row holds").
        self.assertEqual({w.get("label") for w in words}, {chan_labels(HFN)[7102000]}, words)

    def both_plans(self, record_mars=False, record_ham=False):
        """Two world-both plans of one-world windows: the merged plan (MARS windows first, a
        made-up MARS channel at 4100 kHz in window 1) and the same channels with the amateur
        windows first (03D at 3596 kHz in window 1), so a replay puts each call in the first
        visit."""
        mars = os.path.join(self.d, "fake.plan")
        write(mars, FAKE_MARS.replace("record 4111000:FAKE-NET", "record 4100000:FAKE-NET" if record_mars else ""))
        merged = os.path.join(self.d, "merged.plan")
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "merge_plan.py"), "--plan", "mars", mars, "--plan", "amateur", HFN, "--trimmable", "amateur", "-o", merged],
                       check=True, capture_output=True)
        lines = plan_lines(merged)
        ham_first = os.path.join(self.d, "ham_first.plan")
        wins = [l for l in lines if l.startswith("window ")]
        ham = [l for l in wins if any(int(x) in {int(c[1]) for c in map(str.split, lines) if c[0] == "chan" and c[3] == "amateur"}
                                      for x in l.split()[2:])]
        rest = [l for l in lines if not l.startswith("window ")]
        write(ham_first, "\n".join(ham + [w for w in wins if w not in ham] + rest
                                    + (["record 3596000:HAM-TEST"] if record_ham else [])) + "\n")
        if record_ham:
            with open(merged, "a") as f:
                f.write("record 3596000:HAM-TEST\n")
        self.assertEqual(windows(merged)[0][1][0], 4100000)
        self.assertIn(3596000, windows(ham_first)[0][1])
        return merged, ham_first

    def replay(self, plan, dial, *more):
        c = windows(plan)[0][0]
        iq = {c: self.make_iq(c, [dial])}
        r = subprocess.run([ALE_SCAN, "--plan", plan, *self.replay_args(plan, iq), "--cycles", "1",
                            "--wwv-dir", os.path.join(self.d, "wwv"), *more], capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [json.loads(l) for l in r.stdout.splitlines()]

    @unittest.skipUnless(HAVE_SOURCES, NO_SOURCES)
    @unittest.skipUnless(have_iq(), "numpy, scipy or the ALE vectors not here")
    def test_merged_replay_words_by_world(self):
        merged, ham_first = self.both_plans()
        words = self.replay(merged, 4100000) + self.replay(ham_first, 3596000)
        self.assertTrue(all(w.get("service") in ("mars", "amateur") and w["world"] == w["service"] for w in words), words)
        by = {}
        for w in words:
            by.setdefault(round(w["khz"], 3), set()).add(w["service"])
        self.assertEqual(by.get(4100.0), {"mars"}, words)
        self.assertEqual(by.get(3596.0), {"amateur"}, words)
        # The label is the merged plan's chan line's, whichever service; a "-" line gives none.
        labels = chan_labels(merged)
        self.assertTrue(words)
        for w in words:
            self.assertEqual(w.get("label"), labels.get(round(w["khz"] * 1000)), w)
        self.assertIsNotNone(labels.get(3596000))

    def free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    @unittest.skipUnless(HAVE_SOURCES, NO_SOURCES)
    @unittest.skipUnless(have_iq() and os.access(ALE_ENGINE, os.X_OK), "ale-engine, numpy, scipy or vectors not here")
    def test_engine_captures_by_world(self):
        # World both, recording a made-up MARS channel and an amateur channel: each capture,
        # sidecar included, lands only in its own world's dir. "core" stands for the MARS
        # captures dir the core watches (.../gangleri/captures): no amateur file there.
        merged, ham_first = self.both_plans(record_mars=True, record_ham=True)
        dirs = {k: os.path.join(self.d, k) for k in ("core", "core_fb", "amateur", "amateur_fb")}
        port = self.free_port()
        eng = subprocess.Popen([ALE_ENGINE, "--listen", f"127.0.0.1:{port}", "--tag", "station", "--threads", "2",
                                "--captures", dirs["core"], "--captures-fallback", dirs["core_fb"],
                                "--service-plan", "amateur", HFN, "--service-captures", "amateur", dirs["amateur"],
                                "--service-captures-fallback", "amateur", dirs["amateur_fb"]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.5)
            words = (self.replay(merged, 4100000, "--engine", f"127.0.0.1:{port}")
                     + self.replay(ham_first, 3596000, "--engine", f"127.0.0.1:{port}"))
        finally:
            eng.terminate()
            _, err = eng.communicate(timeout=120)
        core = [f for f in tree(dirs["core"]) if not f.startswith(".") and not f.startswith("jobs")]
        ham_files = [f for f in tree(dirs["amateur"]) if not f.startswith(".")]
        self.assertTrue(any(f.endswith(".wav") for f in core), (core, err))
        self.assertTrue(any(f.endswith(".json") for f in ham_files), (ham_files, err))
        self.assertTrue(all("4100.0kHz" in f for f in core), core)          # no amateur file the core can see
        self.assertTrue(all("3596.0kHz" in f for f in ham_files), ham_files)
        self.assertEqual(tree(dirs["core_fb"]) + tree(dirs["amateur_fb"]), [])
        self.assertEqual({w["service"] for w in words if abs(w["khz"] - 4100) < 0.001}, {"mars"})
        self.assertEqual({w["service"] for w in words if abs(w["khz"] - 3596) < 0.001}, {"amateur"})

    @unittest.skipUnless(HAVE_SOURCES, NO_SOURCES)
    @unittest.skipUnless(have_iq() and os.access(ALE_ENGINE, os.X_OK), "ale-engine, numpy, scipy or vectors not here")
    def test_local_only_window_never_goes_to_the_overflow_engine(self):
        # The station engine is down and the overflow engine (munin's) is up: a MARS window goes
        # to the overflow engine, an amateur window is decoded here. Nothing amateur on munin.
        merged, ham_first = self.both_plans()
        for p in (merged, ham_first):            # amateur's table: overflow_engine false
            with open(p, "a") as f:
                f.write("local-only amateur\n")
        port, down = self.free_port(), self.free_port()
        caps = os.path.join(self.d, "munin-caps")
        eng = subprocess.Popen([ALE_ENGINE, "--listen", f"127.0.0.1:{port}", "--tag", "munin", "--threads", "2",
                                "--captures", caps], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        route = ["--engine", f"127.0.0.1:{down}", "--overflow-engine", f"127.0.0.1:{port}",
                 "--results", os.path.join(self.d, "results")]
        try:
            time.sleep(0.5)
            words = self.replay(merged, 4100000, *route) + self.replay(ham_first, 3596000, *route)
        finally:
            eng.terminate()
            _, err = eng.communicate(timeout=120)
        ham = [w for w in words if w["service"] == "amateur"]
        mars = [w for w in words if w["service"] == "mars"]
        self.assertTrue(ham and mars, words)
        self.assertEqual({w["engine"] for w in ham}, {"local"}, ham)
        self.assertIn("munin", {w["engine"] for w in mars}, (mars, err))
        self.assertFalse([f for f in tree(caps) if "3596.0kHz" in f])

    def test_mixed_window_refused(self):
        with open(HFN) as f:
            text = f.read().replace("service amateur", "services amateur mars").replace(
                "window 4474000 1843000", "window 4474000 4100000 1843000") + "chan 4100000 - mars\n"
        p = os.path.join(self.d, "mixed.plan")
        write(p, text)
        r = subprocess.run([ALE_SCAN, "--plan", p, "--replay", "1=/dev/null"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("mixes channels of two services", r.stderr)
        write(p, text.replace("services amateur mars", "world both"))
        r = subprocess.run([ALE_SCAN, "--plan", p, "--replay", "1=/dev/null"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn('"both" is retired', r.stderr)
        r = subprocess.run([ALE_SCAN, "--plan", HFN, "--services", "mars", "--replay", "1=/dev/null"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("service amateur is not one this scanner was started with", r.stderr)
        write(p, FAKE_MARS)
        r = subprocess.run([ALE_SCAN, "--plan", p, "--replay", "1=/dev/null"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("the plan names no service", r.stderr)

    def test_engine_service_captures_need_the_services_plan(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        r = subprocess.run([ALE_ENGINE, "--listen", f"127.0.0.1:{port}", "--captures", os.path.join(self.d, "m"),
                            "--service-captures", "amateur", os.path.join(self.d, "a")], capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 2)                  # a service's dir needs that service's plan
        self.assertIn("service amateur: --service-captures or --local-only needs its --service-plan", r.stderr)
        mars = os.path.join(self.d, "fake.plan")
        write(mars, "service mars\n" + FAKE_MARS)
        r = subprocess.run([ALE_ENGINE, "--listen", f"127.0.0.1:{port}", "--service-plan", "amateur", mars],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)                  # a plan of another service names none of amateur's
        self.assertIn("not a plan of service amateur", r.stderr)

    def test_control_identity_and_status(self):
        pd = os.path.join(self.d, "plans")
        os.makedirs(pd)
        with open(HFN) as f:
            write(os.path.join(pd, "hfn"), f.read() + "trimmable amateur\n")
        write(os.path.join(pd, "fake.plan"), "service mars\n" + FAKE_MARS)
        own = os.path.join(self.d, "own_address.txt")
        write(own, "# the amateur call\nN0CALL\n")
        sock = os.path.join(self.d, "ctl.sock")
        plan = os.path.join(pd, "hfn")
        p = subprocess.Popen([ALE_SCAN, "--plan", plan, *self.replay_args(plan, {}), "--replay-realtime",
                              "--control", sock, "--own", own, "--services", "amateur",
                              "--wwv-dir", os.path.join(self.d, "wwv")],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            st = ctl(sock, "status")
            self.assertEqual(st["plan"], "hfn")
            self.assertEqual((st["world"], st["services"]), ("amateur", ["amateur"]))
            self.assertEqual(st["own"], ["N0CALL"])
            self.assertFalse(st["listen_only"])
            dwell = next(float(line.split()[1]) for line in plan_lines(plan) if line.startswith("dwell "))
            self.assertAlmostEqual(st["cycle_s"], len(windows(plan)) * dwell, delta=0.05)
            self.assertFalse(st["cycle_long"])
            self.assertFalse(st["trim_available"])
            self.assertEqual(st["trimmable_channels"], 9)
            self.assertEqual(st["trimmable_auto_channels"], 8)
            # Per service, keyed by the plan's service names; the amateur_* aliases are gone.
            self.assertEqual((st["service_channels"], st["service_auto_channels"]), ({"amateur": 9}, {"amateur": 8}))
            self.assertNotIn("amateur_channels", st)
            self.assertNotIn("amateur_auto_channels", st)
            self.assertEqual(len(st["trim_channels"]), 8)
            # No frequency in status (appliance-core docs/api.md: channels_khz is gone).
            self.assertNotIn("khz", json.dumps(st))
            for _ in range(50):                            # a window in hand: its labels
                st = ctl(sock, "status")
                if st["window"]:
                    break
                time.sleep(0.1)
            self.assertTrue(all(l in HFN_LABELS for l in st["channel_labels"]), st)
            self.assertEqual(set(st["channel_worlds"]), {"amateur"})
            self.assertEqual(st["channel_services"], st["channel_worlds"])
            self.assertEqual(st["channel_count"], len(st["channel_labels"]))
            self.assertEqual(st["channels"], st["channel_labels"])   # every HFN channel has a label
            # The station has not asked yet / the call cleared: listen only.
            write(own, "")
            r = ctl(sock, "reload-identity")
            self.assertTrue(r["ok"])
            self.assertEqual(r["own"], [])
            self.assertTrue(r["listen_only"])
            # The kiosk writes a call and the unit reloads (SIGHUP): no restart.
            write(own, "n0test\n")
            p.send_signal(signal.SIGHUP)
            for _ in range(50):
                st = ctl(sock, "status")
                if st["own"] == ["N0TEST"]:
                    break
                time.sleep(0.1)
            self.assertEqual(st["own"], ["N0TEST"])
            self.assertIsNone(p.poll())                    # still scanning
            # A plan naming a service this scanner was not started with is refused.
            r = ctl(sock, "plan fake.plan")
            self.assertFalse(r["ok"])
            self.assertIn("service mars is not one this scanner was started with", r["error"])
            write(own, "bad!call\n")
            r = ctl(sock, "reload-identity")
            self.assertEqual(r["own"], [])
            self.assertTrue(r["listen_only"])
            self.assertIsNotNone(r["own_error"])
        finally:
            p.terminate()
            try:
                _, err = p.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                p.kill()
                _, err = p.communicate()
        self.assertIn("identity from", err)
        self.assertIn("no call set: LISTEN ONLY", err)

    def start(self, plan, sock, *more):
        p = subprocess.Popen([ALE_SCAN, "--plan", plan, *self.replay_args(plan, {}), "--replay-realtime",
                              "--control", sock, "--wwv-dir", os.path.join(self.d, "wwv"), *more],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.poll() is None and p.terminate(), p.communicate(timeout=120)))
        return p

    def wait_status(self, sock, cond, what):
        for _ in range(100):
            st = ctl(sock, "status")
            if cond(st):
                return st
            time.sleep(0.1)
        self.fail("timed out waiting for " + what + ": " + json.dumps(st))

    def test_trim_on_off_persists_and_spares_mars(self):
        mars = os.path.join(self.d, "fake.plan")
        write(mars, FAKE_MARS)
        merged = os.path.join(self.d, "merged.plan")
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "merge_plan.py"), "--plan", "mars", mars, "--plan", "amateur", HFN, "--trimmable", "amateur", "-o", merged],
                       check=True, capture_output=True)
        trim = os.path.join(self.d, "trim")
        sock = os.path.join(self.d, "t.sock")
        self.start(merged, sock, "--trim-file", trim)
        st = ctl(sock, "status")
        self.assertFalse(st["trim_active"])
        self.assertEqual(st["trimmable_channels"], 9)
        self.assertEqual(st["service_channels"], {"mars": 3, "amateur": 9})  # every service, trimmable or not
        self.assertEqual(st["service_auto_channels"], {"mars": 0, "amateur": 8})
        r = ctl(sock, "trim on")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["channels"], 3 + 8)           # every MARS channel stays; 01B goes
        with open(trim) as f:
            self.assertEqual(f.read(), "on\n")
        st = self.wait_status(sock, lambda s: not s["plan_pending"] and s["trimmable_channels"] == 8, "the trim")
        self.assertTrue(st["trim_active"])
        self.assertEqual(st["plan"], "merged.plan")
        self.assertEqual(st["service_channels"], {"mars": 3, "amateur": 8})
        self.assertFalse(st["trim_available"])
        r = ctl(sock, "trim off")
        self.assertEqual(r["channels"], 12)
        st = self.wait_status(sock, lambda s: not s["plan_pending"] and s["trimmable_channels"] == 9, "trim off")
        self.assertFalse(st["trim_active"])
        with open(trim) as f:
            self.assertEqual(f.read(), "off\n")
        self.assertFalse(ctl(sock, "trim maybe")["ok"])

    def test_trim_kept_across_a_restart(self):
        trim = os.path.join(self.d, "trim")
        write(trim, "on\n")
        sock = os.path.join(self.d, "t2.sock")
        plan = os.path.join(self.d, "hfn")
        with open(HFN) as f:
            write(plan, f.read() + "trimmable amateur\n")
        p = self.start(plan, sock, "--trim-file", trim)
        st = ctl(sock, "status")
        self.assertTrue(st["trim_active"])
        self.assertEqual(st["trimmable_channels"], 8)
        self.assertEqual(st["plan"], "hfn")

    def test_trim_refused_without_a_trim_file(self):
        mars = os.path.join(self.d, "fake.plan")
        write(mars, FAKE_MARS)
        sock = os.path.join(self.d, "t3.sock")
        self.start(mars, sock, "--default-service", "mars")
        r = ctl(sock, "trim on")
        self.assertFalse(r["ok"])
        self.assertIn("no --trim-file", r["error"])
        self.assertFalse(ctl(sock, "status")["trim_active"])

    def test_unlabelled_channel_named_by_place(self):
        # The core names a channel with no label W<window>C<channel> (appliance-core api.md,
        # scanner_status); ale-scan's status gives the same names, the labels and the count.
        p = os.path.join(self.d, "places.plan")
        write(p, "rate 8000000\nbw_khz 7000\ndwell 2.0\nwindow 4120000 4100000 4111000\n"
                 "record 4111000:FAKE-NET\n")
        sock = os.path.join(self.d, "ctl4.sock")
        self.start(p, sock, "--default-service", "mars")
        st = self.wait_status(sock, lambda s: s["window"] == 1, "window 1")
        self.assertEqual(st["channels"], ["W1C1", "FAKE-NET"])
        self.assertEqual(st["channel_labels"], [None, "FAKE-NET"])
        self.assertEqual(st["channel_count"], 2)
        self.assertEqual(st["channel_worlds"], ["mars", "mars"])
        self.assertNotIn("khz", json.dumps(st))

    def test_trim_reported_on_a_long_merged_cycle(self):
        # A plan of world both whose cycle runs over 15 s: the HFN windows at a 4 s dwell, and a
        # made-up MARS channel in a window of its own.
        with open(HFN) as f:
            text = f.read().replace("service amateur", "services amateur mars")
        text, dwell_lines = re.subn(r"^dwell[ \t]+[^\n]+", "dwell 4.0", text, flags=re.MULTILINE)
        self.assertEqual(dwell_lines, 1)
        merged = os.path.join(self.d, "long.plan")
        write(merged, text + "window 9120000 9100000\nchan 9100000 - mars\ntrimmable amateur\n")
        sock = os.path.join(self.d, "ctl2.sock")
        p = subprocess.Popen([ALE_SCAN, "--plan", merged, *self.replay_args(merged, {}), "--replay-realtime",
                              "--control", sock, "--wwv-dir", os.path.join(self.d, "wwv2")],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            st = ctl(sock, "status")
        finally:
            p.terminate()
            p.wait(timeout=120)
        self.assertEqual(st["world"], "both")
        self.assertGreater(st["cycle_s"], 15)
        self.assertTrue(st["cycle_long"])
        self.assertTrue(st["trim_available"])
        self.assertNotIn("01BALE", st["trim_channels"])
        self.assertNotIn("own", st)                        # no --own: no identity fields


if __name__ == "__main__":
    unittest.main()
