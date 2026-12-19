#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/health_export.py on fixture health logs and event lists.

  python3 -I tests/test_health_export.py
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import health_export as he  # noqa: E402


def sample(t, cpu, procs, units, ncpu=4, first=False):
    r = {"t": t, "ncpu": ncpu, "load": [1.0, 1.0, 1.0], "temps": {"coretemp/Package id 0": 50.0, "x/temp1": 1.0}}
    if first:
        r["first"] = True
        return r
    r.update(interval_s=60.0, cpu=cpu, procs=procs, units=units)
    return r


def proc(name, s, unit="u.service"):
    return {"pid": 4242, "name": name, "unit": unit, "cpu_s": s, "rss_mib": 1}


def unit(name, s, gone=0.0):
    return {"unit": name, "cpu_s": s, "gone_s": gone, "mem_mib": 1}


class Export(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("TMPDIR") or HERE
        self.d = tempfile.mkdtemp(dir=base)
        self.addCleanup(shutil.rmtree, self.d)

    def w(self, name, text):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def run_export(self):
        h1 = [sample("2026-12-04T10:00:00Z", 0, 0, 0, first=True),
              sample("2026-12-04T10:01:00Z", 1.0, [proc("ale-rx", 30.0), proc("python3:import io,sys\nx", 5.0),
                                                  proc("tiny", 0.01), proc("kworker/u24:9-events", 0.5)],
                     [unit("session-8605.scope", 5.0), unit("gale-rx-decode.service", 20.0, 0.5)]),
              sample("2026-12-04T10:02:00Z", 0.5, [proc("ale-rx", 15.0)], [unit("session-9999.scope", 1.0)])]
        h2 = [sample("2026-12-04T10:01:00Z", 0.2, [proc("ale-rx", 6.0), proc("kworker/u8:1-x", 1.0)],
                     [unit("session-1.scope", 2.0)], ncpu=8)]
        files = {}
        for n, h in (("h1", h1), ("h2", h2)):
            files[n] = self.w(n, "Fri Dec 4\n" + "\n".join(json.dumps(r) for r in h) + "\n")
        e1 = self.w("e1", "2026-12-04T10:00:30.000Z decode-start\n2026-12-04T10:00:50.000Z decode-done\n"
                          "2026-12-04T10:01:05.000Z send-ordered\n2026-12-04T10:01:10.500Z send-done\n")
        e2 = self.w("e2", "2026-12-04T10:00:10.000Z buffer-flush-start\n2026-12-04T10:00:11.000Z buffer-flush-ended\n")
        k2 = self.w("k2", "2026-12-04T10:00:40.000Z\n2026-12-04T10:00:50.000Z\n2026-12-04T10:00:55.000Z\n")
        out = os.path.join(self.d, "out")
        rc = he.main(["--out", out, "--s1-health", files["h1"], "--s1-events", e1,
                      "--s2-health", files["h2"], "--s2-events", e2, "--s2-keys", k2])
        self.assertEqual(rc, 0)
        rd = lambda n: [json.loads(x) for x in open(os.path.join(out, n)) if x.strip()]
        return rd("station-1.jsonl"), rd("station-2.jsonl"), json.load(open(os.path.join(out, "intervals.json")))

    def test_rows_and_ids(self):
        s1, s2, iv = self.run_export()
        roles = json.load(open(os.path.join(self.d, "out", "roles.json")))
        rows1 = s1
        self.assertEqual(len(rows1), 2)  # the first sample has no deltas
        r = rows1[0]
        self.assertEqual((r["dur_s"], r["ncpu"], r["cpu_s"], r["cpu_pct"], r["pkg_temp_c"]), (60.0, 4, 60.0, 25.0, 50.0))
        ids = {p["id"] for p in r["procs"]}
        self.assertEqual(len(r["procs"]), 3)  # the 0.01 s process is dropped
        self.assertTrue(all(i.startswith("p") for i in ids))
        # the same name has the same id on both stations; the stdin script folds to one id
        ale = [p["id"] for p in r["procs"] if roles["procs"][p["id"]] == "receive"]
        self.assertEqual(ale, [p["id"] for p in s2[0]["procs"] if roles["procs"][p["id"]] == "receive"])
        # the sessions fold to one unit id, with a role; the decode unit is a batch-decode
        self.assertEqual({roles["units"][u["id"]] for u in r["units"]}, {"other", "batch-decode"})
        self.assertEqual(rows1[1]["units"][0]["id"], [u for u in r["units"] if roles["units"][u["id"]] == "other"][0]["id"])
        self.assertEqual(len(s2[0]["procs"]), 2)

    def test_no_names_leak(self):
        self.run_export()
        for fn in ("station-1.jsonl", "station-2.jsonl", "intervals.json"):
            text = open(os.path.join(self.d, "out", fn)).read()
            for bad in ("ale-rx", "session", "import", "4242", "kworker", "gale"):
                self.assertNotIn(bad, text)

    def test_intervals_and_overlap(self):
        s1, s2, iv = self.run_export()
        kinds1 = [(x["kind"], x["start_utc"], x["end_utc"]) for x in iv["station-1"]]
        self.assertIn(("batch_decode", "2026-12-04T10:00:30.000Z", "2026-12-04T10:00:50.000Z"), kinds1)
        self.assertIn(("send", "2026-12-04T10:01:05.000Z", "2026-12-04T10:01:10.500Z"), kinds1)
        self.assertEqual(s1[0]["overlap"], ["batch_decode"])         # 10:00:00-10:01:00
        self.assertEqual(s1[1]["overlap"], ["send"])                 # 10:01:00-10:02:00
        keys = [x for x in iv["station-2"] if x["kind"] == "send"]
        self.assertEqual(len(keys), 1)                               # three keys within the gap: one interval
        self.assertEqual(keys[0]["count"], 3)
        self.assertEqual(s2[0]["overlap"], ["recording_move", "send"])
        self.assertEqual([x["kind"] for x in iv["station-2"] if x["kind"] != "send"], ["recording_move"])

    def test_idle_when_nothing_overlaps(self):
        evs = he.pair([(100.0, "decode-start"), (130.0, "decode-done")], "decode-start", "decode-done", "batch_decode", 600)
        self.assertEqual(evs, [{"kind": "batch_decode", "s": 100.0, "e": 130.0}])
        st = {"health": [sample("2026-12-04T10:00:00Z", 0.1, [], [])], "events": [], "keys": None}
        rows, ivs, _ = he.build([st, st], [])
        self.assertEqual(rows[0][0]["overlap"], [])
        self.assertEqual(ivs[0], [])

    def test_unclosed_decode_ends_at_next_start(self):
        ev = [(0.0, "decode-start"), (50.0, "decode-start"), (60.0, "decode-done")]
        out = he.pair(ev, "decode-start", "decode-done", "batch_decode", 600)
        self.assertEqual([(x["s"], x["e"]) for x in out], [(0.0, 50.0), (50.0, 60.0)])

    def test_run_windows(self):
        p = os.path.join(self.d, "20261204T100000Z-6.log")
        open(p, "w").close()
        os.utime(p, (1796378400 + 600, 1796378400 + 600))  # 2026-12-04T10:00:00Z + 10 min
        w = he.run_windows(self.d)
        self.assertEqual([(x["s"], x["e"]) for x in w], [(1796378400.0, 1796379000.0)])


if __name__ == "__main__":
    unittest.main()
