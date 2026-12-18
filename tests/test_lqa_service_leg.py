#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/lqa_service_leg.py: choice 6's LQA by service step, against a stand-in core whose heard_stations reads a real
LQA database that tools/lqa_db.py built from service-tagged word lines (the scanner's), as the core reads it: one
service's rows by the database's world column, or every row with its own service.

  python3 -I tests/test_lqa_service_leg.py      (scratch under $TMPDIR, or the repo's .tmp)

A database that keeps each word under its own service passes. One that loses the service, or a core that does not
read one service's rows only, fails: so does a far station's run-service sounding scored in another service. Made-up
addresses (QQ9...) and dials only.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)

import lqa_service_leg as ll  # noqa: E402

TMP = os.path.realpath(os.environ.get("TMPDIR") or os.path.join(ROOT, ".tmp"))
LQA = os.path.join(ROOT, "tools", "lqa_db.py")
RUN, OTHER = "svc-a", "svc-b"      # made-up services; the run's is RUN
FAR = "QQ9AAA"                     # the far station's address in RUN
B_STATION = "QQ9BBB"               # a station heard in OTHER


def words(t, service, khz, seq):
    """One transmission's word lines: seq is [(type, chars)], 0.4 s apart."""
    return [json.dumps({"unix": t + 0.4 * i, "khz": khz, "type": typ, "chars": c, "word": f"{typ}{c}{i}", "fec": 0,
                        "votes": 3, "sinad": 12.0, "engine": "station", "service": service})
            for i, (typ, c) in enumerate(seq)]


def sounding(addr):
    return [("TIS", addr[:3]), ("DATA", addr[3:])]


class Core:
    """A stand-in core: services_list, and heard_stations read from the LQA database as the core reads it."""

    def __init__(self, db, services=(RUN, OTHER), source="lqa", filtered=True):
        self.db, self.services, self.source, self.filtered, self.station = db, services, source, filtered, "gangleri"

    def api(self, req):
        if req["cmd"] == "services_list":
            return {"ok": True, "services": [{"service": s} for s in self.services]}
        assert req["cmd"] == "heard_stations", req
        svc = req.get("service")
        db = sqlite3.connect(self.db)
        if svc and self.filtered:
            rows = db.execute("SELECT caller, MAX(end), world FROM transmissions WHERE world = ? AND caller != '' "
                              "GROUP BY caller", (svc,)).fetchall()
        else:   # every service: one row per station, with the service of its newest transmission
            rows = db.execute("SELECT caller, MAX(end), world FROM transmissions WHERE caller != '' "
                              "GROUP BY caller").fetchall()
        db.close()
        return {"ok": True, "available": True, "source": self.source, "service": svc,
                "stations": [{"address": a, "last_heard": t, "service": w} for a, t, w in rows]}


class Leg(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="lqa_service_leg.", dir=TMP)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.db = os.path.join(self.d, "lqa.sqlite")
        self.now = time.time()

    def ingest(self, *lines):
        path = os.path.join(self.d, "words.jsonl")
        with open(path, "w") as f:
            f.write("".join(ln + "\n" for ln in lines))
        subprocess.run([sys.executable, "-I", LQA, "--db", self.db, "--words", path], check=True, capture_output=True)

    def heard_both(self):
        """The far station's RUN sounding this run, and another station in OTHER earlier."""
        self.ingest(*words(self.now - 3600, OTHER, 9050.0, sounding(B_STATION)),
                    *words(self.now - 600, RUN, 7050.0, sounding(FAR)))

    def check(self, core):
        lines = []
        rc = ll.station_check(core, RUN, FAR, lines.append, now=self.now)
        return rc, "\n".join(lines)

    def test_each_service_s_rows_kept_apart_passes(self):
        self.heard_both()
        rc, out = self.check(Core(self.db))
        self.assertEqual(rc, 0, out)
        self.assertIn(f"PASS gangleri: {RUN}: 1 station(s) heard, each scored in {RUN} only (source lqa)", out)
        self.assertIn(f"PASS gangleri: {OTHER}: 1 station(s) heard, each scored in {OTHER} only", out)
        self.assertIn(f"PASS gangleri: the far station is heard in {RUN}", out)
        self.assertIn(f"PASS gangleri: the far station's {RUN} address is in no other service's scores", out)
        self.assertIn("MEASURED gangleri: the far station last heard", out)
        self.assertNotIn(FAR, out)
        self.assertNotIn(B_STATION, out)

    def test_a_core_that_reads_every_service_for_one_fails(self):
        self.heard_both()
        rc, out = self.check(Core(self.db, filtered=False))
        self.assertEqual(rc, 1, out)
        self.assertIn(f"in {OTHER}'s own read are scored in {RUN}", out)
        self.assertIn(f"its {RUN} transmissions entered {OTHER}'s scores", out)

    def test_the_far_station_s_sounding_scored_in_another_service_fails(self):
        """The same sounding under both services (a word log that copies a service's words into another's)."""
        self.ingest(*words(self.now - 600, RUN, 7050.0, sounding(FAR)),
                    *words(self.now - 600, OTHER, 9050.0, sounding(FAR)))
        rc, out = self.check(Core(self.db))
        self.assertEqual(rc, 1, out)
        self.assertIn("one transmission scored twice", out)
        self.assertIn(f"entered {OTHER}'s scores", out)

    def test_words_with_no_service_leave_the_far_station_unheard_and_fail(self):
        self.ingest(*[json.dumps({k: v for k, v in json.loads(ln).items() if k != "service"})
                      for ln in words(self.now - 600, RUN, 7050.0, sounding(FAR))])
        rc, out = self.check(Core(self.db))
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAIL gangleri: the far station is not heard in {RUN}", out)

    def test_a_far_station_not_heard_this_run_fails(self):
        self.ingest(*words(self.now - 5 * 3600, RUN, 7050.0, sounding(FAR)))
        rc, out = self.check(Core(self.db))
        self.assertEqual(rc, 1, out)
        self.assertIn("last heard 5.0 h ago", out)

    def test_a_station_with_one_service_or_no_lqa_database_is_not_run(self):
        self.heard_both()
        rc, out = self.check(Core(self.db, services=(RUN,)))
        self.assertEqual(rc, ll.ONE_SERVICE, out)
        lines = []
        self.assertEqual(ll.run({st: Core(self.db, services=(RUN,)) for st in ll.PAIR}, RUN,
                                {st: FAR for st in ll.PAIR}, out=lines.append, now=self.now), 1)
        self.assertIn("gangleri: not run: its core lists one service with a table: nothing to keep apart", lines)
        rc, out = self.check(Core(self.db, source="word log"))
        self.assertEqual(rc, ll.NOT_RUN, out)
        self.assertIn("no service's heard stations come from the LQA database", out)

    def test_rows_of_a_service_with_no_table_now_are_history_unless_heard_this_run(self):
        """A station that once worked another service keeps its rows: older than FRESH_S they are counted, not failed;
        heard within it, a service with no table scored them this run, and that fails."""
        self.ingest(*words(self.now - 5 * 3600, "svc-gone", 9050.0, sounding(B_STATION)),
                    *words(self.now - 3600, OTHER, 9060.0, sounding("QQ9CCC")),
                    *words(self.now - 600, RUN, 7050.0, sounding(FAR)))
        rc, out = self.check(Core(self.db))
        self.assertEqual(rc, 0, out)
        self.assertIn("1 last heard over 3 h ago in a service with no table now (svc-gone), history", out)
        self.ingest(*words(self.now - 300, "svc-gone", 9050.0, sounding(B_STATION)))
        rc, out = self.check(Core(self.db))
        self.assertEqual(rc, 1, out)
        self.assertIn("scored in a service with no table (svc-gone)", out)

    def test_no_station_checked_fails(self):
        self.heard_both()
        lines = []
        rc = ll.run({st: Core(self.db, services=(RUN,)) for st in ll.PAIR}, RUN, {st: FAR for st in ll.PAIR},
                    out=lines.append, now=self.now)
        self.assertEqual(rc, 1, lines)
        self.assertIn("LQA by service was checked on none", lines[-1])



# ---- 6. the lent test service, on a stand-in station that runs the step's own station script ----------------------

import test_scan_services_leg as tsl  # noqa: E402  (its FakeStation: the station script, scan_set and the kiosk)


class LentStation(tsl.FakeStation):
    """The scan step's fake station (one service, qbase, named after the fixtures) with a core that reads an LQA
    database as the core does, a scanner that reports its automatic-control labels, and a far station whose call the
    scanner tags with the service the merged plan gives its channel (ale-scan's with_service). tag: the service the
    scanner tags it with instead (a scanner that crosses services)."""

    def __init__(self, home, db, tag=None):
        super().__init__(home)
        self.db, self.tag, self.calls, self.installs = db, tag, [], []
        # ALE answers: off, as choice 6 leaves them after the RLSU step (rlsu_leg turns them off); grants and offs
        # record (the test service's services at the time, whether answering after).
        self.answering, self.answer_ops = False, []
        # The station's own service on three channels with automatic control (the AFMARS fixture's plan and channel
        # table under its name), so the call has a channel and two are left to lend.
        with open(os.path.join(tsl.FIXTURES, "afmars", "plan")) as f:
            plan = f.read().replace("afmars", tsl.BASE)
        with open(os.path.join(self.station_dir, "plans", tsl.BASE, "plan"), "w") as f:
            f.write(plan)
        with open(os.path.join(tsl.FIXTURES, "channels", "afmars.json")) as f:
            c = json.load(f)
        c["service"] = tsl.BASE
        with open(os.path.join(self.cdir, tsl.BASE + ".json"), "w") as f:
            json.dump(c, f, indent=1)
        self.build()

    def merged(self):
        """{label: (dial, service, auto)} of the plan the scanner runs."""
        out = {}
        with open(os.path.join(self.station_dir, "local", "scan", self.plan)) as f:
            for ln in f:
                w = ln.split()
                if w[:1] == ["chan"]:
                    out[w[2]] = (int(w[1]), w[3], "auto" in w[4:])
        return out

    def scan_status(self):
        r = super().scan_status()
        r["receivers"][0]["scanner"]["trim_channels"] = [lb for lb, (_, _, a) in self.merged().items() if a]
        return r

    def api(self, req):
        if req["cmd"] == "services_list":
            return {"ok": True, "services": [{"service": s} for s in sorted(self.tables)]}
        return Core(self.db, services=sorted(self.tables)).api(req)

    def test_service(self, op, **extra):
        if op == "install":
            self.installs.append(extra)
        return super().test_service(op, **extra)

    def pick_fn(self, io):
        autos = self.scan_status()["receivers"][0]["scanner"]["trim_channels"]
        return (autos[0] if autos else None), None, tsl.BASE, "" if autos else "no automatic-control channel"

    # The station's ALE ANSWER (lqa_service_leg.KioskAnswers): gale-rx follows a scanner's cue only under the ale grant.
    def grant(self):
        was = self.answering
        self.answering = True
        self.answer_ops.append(("grant", tuple(sorted(self.on))))
        return was, 0

    def off(self):
        self.answering = False
        self.answer_ops.append(("off", tuple(sorted(self.on))))
        return True, "ALE answers OFF"

    def call(self, pick):
        dial, svc, _ = self.merged()[pick]
        self.calls.append((pick, svc))
        if not self.answering:  # the controller refuses the cue: "no standing grant for ale": no response
            return 1, False
        path = os.path.join(self.root, "call.jsonl")
        with open(path, "w") as f:
            f.write("".join(ln + "\n" for ln in words(time.time(), self.tag or svc, dial / 1000, sounding(FAR))))
        subprocess.run([sys.executable, "-I", LQA, "--db", self.db, "--words", path], check=True, capture_output=True)
        return 0, True


class Lent(unittest.TestCase):
    """6: a station whose core lists one service gets a test service lent channels of it, one call is keyed in the
    run's service on a channel it keeps, the reads run on two services, and the station ends as it began."""

    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="lqa_lent.", dir=TMP)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.db = os.path.join(self.d, "lqa.sqlite")
        self.home = os.path.join(self.d, "station")
        os.makedirs(self.home)

    def lent(self, io):
        lines = []
        rc = ll.with_lent_service(io, io, tsl.BASE, FAR, lines.append, io.call, sleep=lambda s: None,
                                  clock=tsl.Ticks(), pick_fn=io.pick_fn, answers=io)
        return rc, "\n".join(lines)

    def test_the_lent_service_holds_its_channels_the_call_stays_and_the_station_ends_byte_identical(self):
        io = LentStation(self.home, self.db)
        before, plan0 = io.snapshot(), io.plan
        pick = io.pick_fn(io)[0]
        rc, out = self.lent(io)
        self.assertEqual(rc, 0, out)
        svc = sorted(f[:-5] for f in os.listdir(os.path.join(tsl.FIXTURES, "services")))[0]
        self.assertLess(svc, tsl.BASE)
        (extra,) = io.installs
        self.assertEqual(extra["take_from"], {"service": tsl.BASE, "exclude": [pick], "n": ll.LEND_N})
        self.assertEqual(extra["install_user_units"], ["ale-lqa.service"], "the LQA writer follows the test service")
        self.assertIn(f"test service {svc} installed, receive and scan only, lent {ll.LEND_N} {tsl.BASE} channel(s)",
                      out)
        self.assertEqual(io.calls, [(pick, tsl.BASE)], "the call on a channel the run's service kept")
        on_with_test = tuple(sorted({tsl.BASE, svc}))
        self.assertEqual(io.answer_ops, [("grant", on_with_test), ("off", on_with_test)],
                         "ALE ANSWER granted for the call with the test service on, and off again before it is out")
        self.assertFalse(io.answering, "ALE answers left as the step found them")
        self.assertIn("PASS gangleri: ALE answers back off, as the step found them", out)
        self.assertIn(f"PASS gangleri: {svc} on since the core's start", out)
        self.assertIn(f"{pick} is still {tsl.BASE}'s", out)
        self.assertIn(f"PASS gangleri: {svc}: 0 station(s) heard, each scored in {svc} only", out)
        self.assertIn(f"PASS gangleri: the far station is heard in {tsl.BASE}", out)
        self.assertIn(f"PASS gangleri: the far station's {tsl.BASE} address is in no other service's scores ({svc})",
                      out)
        self.assertIn("byte for byte as before", out)
        self.assertEqual(io.ops, ["install", "remove", "settle"])
        self.assertEqual(io.snapshot(), before, "the lent dials back with the run's service: tables, channel tables "
                                                "and local/ byte for byte as before")
        self.assertEqual((io.plan, io.on), (plan0, {tsl.BASE}))
        self.assertNotIn(FAR, out)

    def test_answers_already_on_are_left_on(self):
        io = LentStation(self.home, self.db)
        io.answering = True
        before = io.snapshot()
        rc, out = self.lent(io)
        self.assertEqual(rc, 0, out)
        self.assertEqual([op for op, _ in io.answer_ops], ["grant"])
        self.assertTrue(io.answering)
        self.assertEqual(io.snapshot(), before)

    def test_answers_that_cannot_be_granted_fail_with_no_call_and_still_restore(self):
        io = LentStation(self.home, self.db)
        before = io.snapshot()
        io.grant = lambda: (None, 1)
        rc, out = self.lent(io)
        self.assertEqual(rc, 1, out)
        self.assertIn("ALE ANSWER not granted", out)
        self.assertEqual(io.calls, [])
        self.assertEqual(io.snapshot(), before)
        self.assertEqual(io.ops, ["install", "remove", "settle"])

    def test_the_lent_channels_are_the_run_service_s_own_rows_and_never_the_call_s(self):
        io = LentStation(self.home, self.db)
        pick = io.pick_fn(io)[0]
        seen = {}
        build = io.build

        def watch():
            build()
            for s in io.scanned:
                if s != tsl.BASE:
                    seen[s] = {lb: v for lb, v in io.merged().items() if v[1] == s}
        io.build = watch
        rc, out = self.lent(io)
        self.assertEqual(rc, 0, out)
        (svc, chans), = seen.items()
        with open(os.path.join(io.cdir, tsl.BASE + ".json")) as f:
            own = {r["label"]: r["dial_hz"] for r in json.load(f)["channels"]}
        self.assertEqual(len(chans), ll.LEND_N)
        for lb, (dial, _, auto) in chans.items():
            self.assertTrue(lb.startswith("Q") and lb[1:] in own and own[lb[1:]] == dial, lb)
            self.assertNotEqual(lb[1:], pick)
            self.assertFalse(auto)

    def test_a_scanner_that_scores_the_call_in_the_test_service_fails_and_still_restores(self):
        svc = sorted(f[:-5] for f in os.listdir(os.path.join(tsl.FIXTURES, "services")))[0]
        io = LentStation(self.home, self.db, tag=svc)
        before = io.snapshot()
        rc, out = self.lent(io)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAIL gangleri: its core does not read the far station in {tsl.BASE}", out)
        self.assertIn(f"its {tsl.BASE} transmissions entered {svc}'s scores", out)
        self.assertEqual(io.snapshot(), before, out)

    def test_a_call_that_does_not_link_fails_and_restores(self):
        io = LentStation(self.home, self.db)
        io.call = lambda pick: (1, False)
        before = io.snapshot()
        rc, out = self.lent(io)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"did not link: nothing to read", out)
        self.assertEqual(io.snapshot(), before, out)

    def test_a_call_that_did_not_link_and_is_link_quality_passes_and_restores(self):
        """end_key_link logged the miss (#190) and returned None for linked: nothing to read, nothing failed."""
        io = LentStation(self.home, self.db)
        io.call = lambda pick: (0, None)
        before = io.snapshot()
        rc, out = self.lent(io)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertEqual(io.snapshot(), before, out)

    def test_no_test_service_sorts_before_the_run_s_refuses_the_install_and_touches_nothing(self):
        io = LentStation(self.home, self.db)
        before = io.snapshot()
        lines = []
        rc = ll.with_lent_service(io, io, "aaa-first", FAR, lines.append, io.call, sleep=lambda s: None,
                                  clock=tsl.Ticks(), pick_fn=io.pick_fn)
        out = "\n".join(lines)
        self.assertEqual(rc, 5, out)   # the install is the step's fixture: a harness fault (finding 5)
        self.assertIn("HARNESS FAULT gangleri: the test service was not installed", out)
        self.assertEqual(io.calls, [], "nothing keyed")
        self.assertEqual(io.snapshot(), before, out)

    def test_the_lent_service_is_made_on_the_station_s_called_station_only(self):
        lines = []
        calls = []
        cores = {st: Core(self.db, services=(RUN,)) for st in ll.PAIR}
        ll.run(cores, RUN, {st: FAR for st in ll.PAIR}, out=lines.append,
               scans={st: tsl.Run.NoScanner() for st in ll.PAIR}, call=lambda p: calls.append(p) or (0, True))
        self.assertIn(f"{ll.CALLER}: not run: its core lists one service with a table: nothing to keep apart (the "
                      f"test service and the call are walked on {ll.CALLED}, the run's scanning station)", lines)


def load_tests(loader, tests, pattern):
    """This file's own cases only (the scan step's are run by its own file)."""
    suite = unittest.TestSuite()
    for cls in (Leg, Lent):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    return suite


if __name__ == "__main__":
    unittest.main()
