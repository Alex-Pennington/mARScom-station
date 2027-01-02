#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/ale_leg.py, T3's ALE leg as a walk (Alex, 2026-11-30: "The ALE leg is a walk"): the parts of it that are read
without a core. The walk itself is judged by a run on a real core; no test here answers in place of one.

  python3 -I tests/test_ale_leg.py
"""
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import agent_walk as aw  # noqa: E402
import ale_leg  # noqa: E402
import gale_sheet  # noqa: E402

W = gale_sheet.words   # the stub kiosk draws the default profile's words from the sheet, with their tags

aw.ALE_LINE_S = aw.STEPS_ROWS_S = 0.3   # SETTINGS's ALE line and STEPS' rows, waited for this long here
aw.ALE_STEP_S = aw.ALE_CALL_S = 2       # each question and each call, here
aw.BOOK_READ_S = 0
aw.MAIN_LINK_S = aw.MAIN_END_S = 0.5   # MAIN's ALE link line, waited for this long here
aw.ARM_S = 0
ADDR = {"gangleri": "TESTGA1", "har": "TESTHA1"}
CALL = {"gangleri": "TESTGC", "har": "TESTHC"}   # each station's call, the frame's name (made up)
# One AleAnswer row's fields (core-api.json AleAnswer; api_ale.cpp calls_reply), the timings a radio head gives.
# The operator kiosk's STEPS rows (gale-web core/steps.ts OPERATOR_STEPS): bench and the PTT line are the engineering
# kiosk's (Alex, 2026-12-04), not rows of the screen.
# A radio head's answer as its BOOK shows it (core/ale.ts answerTiming; docs/ale-link.md, "The answer's timing").


def types_ns(**k):
    return type("NS", (), k)()


def kiosk(io, fn):
    """on_kiosk's stand-in: fn(driver) on the station's stub kiosk."""
    return fn(io)


ROUNDTRIP_TS = os.path.join(os.path.dirname(HERE), "apps", "gale-web", "e2e-roundtrip", "roundtrip.ts")


def roundtrip_steps(name="STEPS"):
    """roundtrip.ts STEPS (or ARQ_STEPS), read from its source: the names the round trip's result carries."""
    with open(ROUNDTRIP_TS, encoding="utf-8") as fh:
        body = re.search(rf"export const {name} = \[(.*?)\] as const;", fh.read(), re.S).group(1)
    return [m.group(2).replace("\\'", "'") for m in re.finditer(r"""(['"])((?:\\.|(?!\1).)*)\1""", body)]


KEEP_T0 = 1_000_000.0  # Clock's start: the link up, as BOOK showed it


def keep_result(a, b, n=13, fail_at=None):
    """6b's result as roundtrip.ts keepLink writes it: A's message k and B's receipt of it, steps in that order, then
    the step that every frame went out; frames at each station as its core reported them, A's message k out at
    KEEP_T0 + 10k - 4 s, in at B 1 s later, B's receipt out at 10k + 1 s and in at A 1 s later. fail_at: the step
    name that failed (the sending stops there)."""
    steps, frames = [], []
    for k in range(1, n + 1):
        for name, note in ((f"A sends message {k} to B", f"sent from MSG-COMPOSE as {CALL[a]}-{k}"),
                           (f"B receipts message {k}", f"{CALL[a]}-{k} in; its receipt queued from MSG-VIEW (K, y) as "
                                                       f"{CALL[b]}-{k}")):
            if name == fail_at:
                steps.append({"name": name, "ok": False, "ms": 60012,
                              "error": f"{CALL[b]}: the core has {CALL[a]}-{k} in: not within 60000 ms"})
                if name.startswith("B receipts"):
                    continue  # a message lost on the air: B goes on to the next (keepLink)
                return {"ok": False, "a": CALL[a], "b": CALL[b], "adapters": {"a": "relay", "b": "relay"},
                        "id": f"{CALL[a]}-1", "steps": steps, "calls": [], "frames": frames}
            steps.append({"name": name, "ok": True, "ms": 1500, "note": note})
        t = KEEP_T0 + 10 * k
        frames += [{"station": "A", "own": True, "what": f"message {k} went out", "at_ms": (t - 4) * 1000},
                   {"station": "B", "own": False, "what": f"message {k} came in", "at_ms": (t - 3) * 1000},
                   {"station": "B", "own": True, "what": f"the receipt for message {k} went out", "at_ms": (t + 1) * 1000},
                   {"station": "A", "own": False, "what": f"the receipt for message {k} came in", "at_ms": (t + 2) * 1000}]
    steps.append({"name": "every message of A's and every receipt of B's went out", "ok": True, "ms": 900,
                  "note": f"{n} messages and {n} receipts"})
    return {"ok": not any(not x["ok"] for x in steps), "a": CALL[a], "b": CALL[b],
            "adapters": {"a": "relay", "b": "relay"}, "id": f"{CALL[a]}-1", "steps": steps, "calls": [], "frames": frames}


def at(lines, rx):
    """The index of the first line matching rx."""
    return next(i for i, x in enumerate(lines) if re.search(rx, x))


class ArqTransmitMode(unittest.TestCase):


    def test_reply_window_uses_the_selected_long_preamble_and_rate(self):
        at = "2026-12-11T10:26:00.000Z"
        ack = "2026-12-11T10:26:07.000Z"
        sender = {
            "ack_wait_ms": 1000, "data_rate": 600, "ack_timeouts": [],
            "tx": [{"result": "sent", "at": at, "audio_start": at, "done_at": "2026-12-11T10:26:06.500Z",
                    "air_s": 6, "frames": [{"type": "ACK-ONLY", "bytes": 60},
                                           {"type": "DATA-ONLY", "kind": "operator data", "bytes": 60,
                                            "eot": 5, "fsn": 1, "sha256": "data"}]}],
            "rx": [{"source": "live-110a", "result": "to the node", "at": ack, "sha256": "ack",
                    "controller_utc": ale_leg.epoch(ack)}],
        }
        receiver = {
            "tx": [{"result": "sent", "at": ack, "audio_start": ack,
                    "frames": [{"rx_lwe": 2, "sha256": "ack"}]}],
            "rx": [{"source": "live-110a", "result": "to the node", "at": at, "sha256": "data",
                    "controller_utc": ale_leg.epoch(at) + 6.5}],
        }
        self.assertTrue(ale_leg.arq_reply_windows(sender, receiver, at)[0])
        ok, evidence = ale_leg.arq_reply_windows(sender, receiver, at, mode="150L")
        self.assertFalse(ok)
        self.assertIn("5066 least ACK-start margin after advertised EOT -3500.0 ms", evidence)

    def test_turnaround_uses_only_its_own_data_allowance(self):
        turns = [{"ms": 9405, "ack_extra_ms": 31113, "key_end_at": ale_leg.utc(10)},
                 {"ms": 6319, "key_end_at": ale_leg.utc(20)}]
        after = {name: {"ack_wait_ms": 9000, "turnarounds": turns} for name in ("a", "b")}
        self.assertEqual(ale_leg.arq_turnaround_gate("a", "b", after, 0, 30, lambda _: None), 0)
        turns[1]["ms"] = 9405
        self.assertEqual(ale_leg.arq_turnaround_gate("a", "b", after, 0, 30, lambda _: None), 1)


class ArqAckTimeoutIsLinkQuality(unittest.TestCase):
    """choice 6 run 20261211T101150Z: gangleri's data ACK reached har below the 110A gate (2.1 dB), har's node waited
    it out and resent; the timing check's unexpected ACK timeout is link quality (#190) when har's decoder delivered
    fewer of gangleri's bursts than gangleri keyed."""

    class W:
        def __init__(self, answer):
            self.answer, self.asked = answer, []

        def judge(self, what, expected=1, kind="110a", **kw):
            self.asked.append((what, expected, kind))
            return self.answer

    GANGLERI = {"tx": [{"result": "sent", "at": "2026-12-11T10:26:00Z"}, {"result": "sent", "at": "2026-12-11T10:26:30Z"},
                       {"result": "sent", "at": "2026-12-11T10:20:00Z"}, {"result": "refused", "at": "2026-12-11T10:26:40Z"}]}

    def test_observation_timeout_comes_from_the_nodes_own_timers(self):
        node = dict(ack_wait_ms=9000, link_timeout_ms=120000, confirm_wait_ms=60000, max_segment=200)
        self.assertEqual(ale_leg.arq_observe_ms(node), 120000 + 60000 + ale_leg.OBSERVE_MARGIN_MS)
        self.assertEqual(ale_leg.arq_observe_ms(dict(node, confirm_wait_ms=1000, link_timeout_ms=2000)),
                         3000 + ale_leg.OBSERVE_MARGIN_MS)
        self.assertEqual(ale_leg.arq_observe_ms({}), 180000 + ale_leg.OBSERVE_MARGIN_MS)  # node defaults
        # no size, segment or attempt arithmetic and no cap: the payload does not enter it
        self.assertFalse(hasattr(ale_leg, "arq_confirm_ms"))


    def test_the_mode_table_never_records_an_observation_timeout_as_a_pass(self):
        seen = []
        verdict = ale_leg.mode_table.Verdict(seen.append)
        verdict("observation timeout gangleri: the message by ARQ: last request state: awaiting ACK")
        self.assertTrue(verdict.failure.startswith("observation timeout "))
        with patch.object(ale_leg.mode_table, "record") as record:
            verdict.save("ARQ 600S", "gangleri", 1)
        self.assertFalse(record.call_args.args[2])


    def test_arq_rejection_uses_snr_from_same_undecoded_carrier(self):
        with tempfile.TemporaryDirectory() as home:
            root = os.path.join(home, "greybeard-ale")
            logs = os.path.join(root, "local", "live-110a", "fake")
            os.makedirs(logs)
            with open(os.path.join(logs, "events.jsonl"), "w") as f:
                print(json.dumps(dict(event="burst", burst=17, mode="600S", wall=105, carrier_sample_utc=100,
                                      modem_verdict="quality-rejected", bytes=0)), file=f)
            os.makedirs(os.path.join(root, "tools"))
            with open(os.path.join(root, "tools", "gale_rx.py"), "w") as f:
                f.write("def private_dir(): return None\ndef load_conf(path): return {}\n")
            with open(os.path.join(root, "tools", "burst_meta.py"), "w") as f:
                f.write("""import sqlite3
def utc(sample): return sample
def database(rx, conf, read):
    assert read
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE bursts(utc, source, direction, decoded, mode, snr_db)')
    db.executemany("INSERT INTO bursts VALUES (?, 'live', 'rx', ?, '600S', ?)",
                   [(99, 0, 8), (100, 1, 9), (100, 0, 4.6)])
    return db
""")
            result = subprocess.run([sys.executable, "-I", "-", "arq-data", "90", "110"],
                                    input=ale_leg.lq.STATION_PY, env=dict(os.environ, HOME=home),
                                    text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)["bursts"][0]["snr_db"], 4.6)


    def test_75l_ack_keyed_with_flat_key_count(self):
        def stamp(t):
            return "2026-12-14T15:" + t + "Z"

        since = stamp("35:00.000")
        tx = [{"at": stamp(order), "result": "sent", "key_at": stamp(key), "done_at": stamp(done)}
              for order, key, done in [("35:10.632", "35:10.800", "35:25.928"),
                                       ("36:00.834", "36:01.000", "36:16.557")]]
        probe = unittest.mock.Mock()
        probe.mark.return_value = {"key_used": 44}
        probe.window.return_value = {"bursts": [{"bytes": 24}]}

        def judge():
            ticks = iter([ale_leg.epoch(since), ale_leg.epoch(stamp("36:39.898"))])
            watch = ale_leg.lq.Watch("gangleri", "har", probe, clock=lambda: next(ticks)).begin()
            return ale_leg.arq_ack_miss(watch, "har", "gangleri", {"tx": tx}, since,
                                        ["unexpected data ACK timeout"])

        miss = judge()
        self.assertTrue(miss and ale_leg.lq.is_line(miss), miss)
        self.assertIn("gangleri keyed", miss)
        probe.window.return_value["bursts"].append({"bytes": 24})
        self.assertIsNone(judge(), "both ACKs decoded")
        probe.window.return_value["bursts"].pop()
        saved = probe.window.return_value
        probe.window.return_value = None
        self.assertIsNone(judge(), "missing decoder evidence")
        probe.window.return_value = saved
        for burst in tx:
            del burst["key_at"]
        events = [{"at": ale_leg.epoch(b["done_at"]), "event": "arq-frame-done", "ok": True} for b in tx]
        probe.arq_events.return_value = events
        self.assertIn("arq-frame-done", judge())
        events[-1]["ok"] = False
        self.assertIsNone(judge(), "the earlier key cannot prove the second send")

    def test_an_unexpected_ack_timeout_asks_the_rule_for_every_ack_burst_the_far_station_keyed(self):
        w = self.W("LINK QUALITY (to test on air, #190): x")
        got = ale_leg.arq_ack_miss(w, "har", "gangleri", self.GANGLERI, "2026-12-11T10:25:00Z", ["unexpected data ACK timeout"])
        self.assertEqual(got, "LINK QUALITY (to test on air, #190): x")
        self.assertEqual(w.asked, [("the message by ARQ: har's node waited out a data ACK from gangleri", 2, "110a")])

    def test_any_other_timing_failure_or_no_rule_or_no_send_still_fails(self):
        w = self.W("LINK QUALITY (to test on air, #190): x")
        self.assertIsNone(ale_leg.arq_ack_miss(w, "har", "gangleri", self.GANGLERI, "2026-12-11T10:25:00Z",
                                               ["node ACK timeout evidence is missing"]))
        self.assertIsNone(ale_leg.arq_ack_miss(None, "har", "gangleri", self.GANGLERI, "2026-12-11T10:25:00Z",
                                               ["unexpected data ACK timeout"]))
        self.assertIsNone(ale_leg.arq_ack_miss(w, "har", "gangleri", {"tx": []}, "2026-12-11T10:25:00Z",
                                               ["unexpected data ACK timeout"]))
        self.assertEqual(w.asked, [])


class ScanPickFollowsThePark(unittest.TestCase):
    """The call goes on the next automatic-control channel after the park, in the plan's order (Alex, 2026-12-11:
    "lets setup on some higher frews"), skipping 18AALE (Alex, 2026-12-26: "use a different ale channel"): a park
    on 14BALE calls on 21BALE, not on the plan's first channel."""
    AUTO = ["03DALE", "07DALE", "10DALE", "14BALE", "18AALE", "21BALE", "24BALE", "28BALE"]

    def pick(self, park, auto=None):
        return self.result(park, auto)[0]

    def result(self, park, auto=None, full_plan=False):
        auto = self.AUTO if auto is None else auto
        io = type("IO", (), {"ctl": None, "ctl_status": lambda self: {
            "radios": [{"transmit": True, "radioChannel": park}]}})()
        keep = aw.line_call
        aw.line_call = lambda addr, req, timeout=20: {"receivers": [{"services": ["svc"], "scanner": {
            "state": "scan", "trim_channels": auto}}]}
        try:
            return (ale_leg.scan_plan if full_plan else ale_leg.scan_pick)(io)
        finally:
            aw.line_call = keep

    def test_a_park_on_14bale_skips_18aale_to_21bale(self):
        self.assertEqual(self.pick("14BALE"), "21BALE")

    def test_a_park_on_the_skipped_channel_still_calls_the_next(self):
        self.assertEqual(self.pick("18AALE"), "21BALE")

    def test_the_wrap_skips_18aale(self):
        self.assertEqual(self.pick("28BALE", ["18AALE", "21BALE", "28BALE"]), "21BALE")

    def test_only_the_skipped_channel_left_gives_no_channel_and_names_it(self):
        pick, park, svc, why = self.result("14BALE", ["14BALE", "18AALE"])
        self.assertEqual((pick, park, svc), (None, "14BALE", "svc"))
        self.assertIn("18AALE, which the pick skips", why)

    def test_the_full_sweep_still_holds_18aale(self):
        self.assertEqual(self.result("14BALE", full_plan=True)[0], self.AUTO)

    def test_the_low_park_still_calls_on_07dale(self):
        self.assertEqual(self.pick("03DALE"), "07DALE")

    def test_the_last_channel_wraps_to_the_first(self):
        self.assertEqual(self.pick("28BALE"), "03DALE")


class Walk(unittest.TestCase):

    # ---- 6c: a message by ARQ on the link (Alex, 2026-12-01: the resend proven by the called station's test drop)


    def test_arq_keys_against_the_link_s_end(self):
        """Issue #95: from status.arq, each key's start (key_at, else its end less its air time) against the first ALE
        end stamped from the link up on (ale_ends). A key starting after it is late; one before it, keying across it,
        is not. Keys and ends from before the link up are not this link's."""
        t0, u = KEEP_T0, ale_leg.utc
        st = {"ale_ends": [{"at": u(t0 - 50), "to": "X"}, {"at": u(t0 + 40), "to": "X"}],
              "tx": [{"result": "sent", "key_at": u(t0 - 60)},                       # the link before
                     {"result": "sent", "key_at": u(t0 + 10)},
                     {"result": "sent", "key_at": u(t0 + 38), "link_end_at": u(t0 + 40)},  # keying across the end
                     {"result": "sent", "done_at": u(t0 + 30), "air_s": 2.0},          # no key_at: end less air time
                     {"result": "refused", "at": u(t0 + 45)},
                     {"result": "cancelled", "at": u(t0 + 39), "cancelled_at": u(t0 + 40)}]}
        end, keys, late, cancelled = ale_leg.arq_late_keys(st, t0)
        self.assertEqual((end, len(keys), late, len(cancelled)), (t0 + 40, 3, [], 1))
        st["tx"].append({"result": "sent", "key_at": u(t0 + 41.5)})
        end, keys, late, cancelled = ale_leg.arq_late_keys(st, t0)
        self.assertEqual([round(k - t0, 1) for k, _ in late], [41.5])
        self.assertEqual(ale_leg.arq_late_keys({"tx": [{"result": "sent", "key_at": u(t0 + 5)}]}, t0)[0], None)


    # ---- 6b: the link past the old bound (Alex, 2026-12-01: a link ends only on Twa, the end key or the peer's TWAS)


    def test_the_gap_at_each_station_is_its_own_frames_and_those_it_received(self):
        """A receipt A never got (lost on the air) leaves A only its own messages: its longest gap is from one of
        them to the next, 10 s; B's frames are unchanged."""
        res = keep_result("gangleri", "har")
        res["frames"] = [f for f in res["frames"] if not (f["station"] == "A" and not f["own"] and "message 7" in f["what"])]
        g = ale_leg.frame_gaps(res, "A", KEEP_T0, KEEP_T0 + 135)
        self.assertEqual((round(g[0]), g[1], g[2], g[3]), (10, 13, 12, "message 7 went out and message 8 went out"))
        g = ale_leg.frame_gaps(res, "B", KEEP_T0, KEEP_T0 + 135)
        self.assertEqual((round(g[0]), g[1], g[2]), (7, 13, 13))
        self.assertIsNone(ale_leg.frame_gaps({"frames": []}, "A", KEEP_T0, KEEP_T0 + 135))
        lines = []
        self.assertEqual(ale_leg.gap_lines(None, "har", "gangleri", KEEP_T0, KEEP_T0 + 1, lines.append), 1)
        self.assertEqual(lines, [f"FAIL {st}: on the link past the old bound: the air at {st} not measured (its "
                                 f"controller was not read)" for st in ("har", "gangleri")])

    def test_6b_the_gap_is_measured_on_the_air_and_fails_at_twa(self):
        """Issue #92: the longest time with nothing on the air, from each controller's status.arq (its own keys, and
        the bursts it heard, carrier to hand-over), not the core's message states; reaching Twa with the link held
        fails. An ARQ message's 'sent' at its node's confirm is never read as air."""
        t0, u = KEEP_T0, ale_leg.utc
        busy = {"tx": [{"result": "sent", "done_at": u(t0 + 8), "air_s": 2.0},
                       {"result": "refused", "done_at": u(t0 + 20), "air_s": 9.0},
                       {"result": "sent", "done_at": u(t0 + 30), "air_s": 15.0}],
                "bursts": [{"carrier_at": u(t0 + 10), "at": u(t0 + 12.5)}, {"carrier_at": None, "at": u(t0 + 50)}]}
        quiet = {"tx": [{"result": "sent", "done_at": u(t0 + 5), "air_s": 2.0}],
                 "bursts": [{"carrier_at": u(t0 + 40), "at": u(t0 + 42)}]}
        self.assertEqual(ale_leg.air_gap(busy, t0, t0 + 55), (20.0, "its own key and a burst heard", 2, 2))
        self.assertEqual(ale_leg.air_gap(quiet, t0, t0 + 55), (35.0, "its own key and a burst heard", 1, 1))
        self.assertIsNone(ale_leg.air_gap({"tx": [], "bursts": []}, t0, t0 + 55))
        # choice 6b, 2026-12-02: status.arq keeps earlier links' keys and bursts too; the counts are of this window's
        # alone (it read "14 of its own keys and 0 bursts heard" with 8 keys and 6 bursts on the link)
        earlier = {"tx": [{"result": "sent", "done_at": u(t0 - 100 + i), "air_s": 0.5} for i in range(6)] + busy["tx"],
                   "bursts": [{"carrier_at": u(t0 - 90), "at": u(t0 - 89)}] + busy["bursts"]}
        self.assertEqual(ale_leg.air_gap(earlier, t0, t0 + 55), (20.0, "its own key and a burst heard", 2, 2))
        saved = ale_leg.arq_status
        ale_leg.arq_status = lambda io: io
        try:
            lines = []
            rc = ale_leg.gap_lines(None, "gangleri", "har", t0, t0 + 55, lines.append, {"gangleri": busy, "har": quiet})
        finally:
            ale_leg.arq_status = saved
        self.assertEqual(rc, 1)
        self.assertIn("PASS gangleri: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(20.0 s at most, Twa 30 s)", lines)
        self.assertIn("FAIL har: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(35.0 s at most, Twa 30 s)", lines)

    def test_6b_the_gap_window_ends_at_the_link_s_end_if_that_comes_before_r(self):
        """Issue #94: the window runs from the link up to its end (the first end stamped in status.arq.ale_ends after
        the link up) or r, whichever comes first: the quiet after Twa has ended the link is not counted. An end stamped
        before the link up (an earlier link's) or after r leaves r as the window's end. The gate stays: 30 s of quiet
        while the link held still fails."""
        t0, u = KEEP_T0, ale_leg.utc
        keys = [{"result": "sent", "done_at": u(t0 + 6), "air_s": 2.0}]
        heard = [{"carrier_at": u(t0 + 10), "at": u(t0 + 12)}]
        ended = {"tx": keys, "bursts": heard, "ale_ends": [{"at": u(t0 - 50), "to": "X"}, {"at": u(t0 + 40), "to": "X"}]}
        self.assertEqual(ale_leg.air_gap(ended, t0, t0 + 100), (28.0, "a burst heard and the link's end", 1, 1))
        late = dict(ended, ale_ends=[{"at": u(t0 + 120), "to": "X"}])
        self.assertEqual(ale_leg.air_gap(late, t0, t0 + 35), (23.0, "a burst heard and r", 1, 1))
        held = dict(ended, ale_ends=[{"at": u(t0 + 50), "to": "X"}])
        self.assertEqual(ale_leg.air_gap(held, t0, t0 + 100), (38.0, "a burst heard and the link's end", 1, 1))
        saved = ale_leg.arq_status
        ale_leg.arq_status = lambda io: io
        try:
            lines = []
            rc = ale_leg.gap_lines(None, "gangleri", "har", t0, t0 + 100, lines.append, {"gangleri": ended, "har": held})
        finally:
            ale_leg.arq_status = saved
        self.assertEqual(rc, 1)
        self.assertIn("PASS gangleri: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(28.0 s at most, Twa 30 s)", lines)
        self.assertIn("FAIL har: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(38.0 s at most, Twa 30 s)", lines)
        self.assertTrue(any(x.startswith("MEASURED gangleri: ") and x.endswith("from the link up to its end, before r")
                            for x in lines), lines)


# A fake npx (and npm): records its arguments, cwd and the env the leg gave it, then plays roundtrip.spec.ts's "ALE leg"
# test: it waits for the go file, and on "go" writes the round trip's result where save() writes it.


class SisDelivery(unittest.TestCase):
    """Stage 4 item 5 from the kiosk: an ARQ send ends Delivered on the confirm, a non-ARQ send ends Sent and is never
    shown Delivered, and an ARQ send with the link gone fails (#108). Each is a step of roundtrip.ts arqTrip, and the
    leg (ale_leg.arq_steps require) and T1 (agent_walk._roundtrip_step) fail a walk that did not pass it."""

    NON_ARQ_STEPS = None

    @classmethod
    def setUpClass(cls):
        arq = roundtrip_steps("ARQ_STEPS")
        cls.NON_ARQ_STEPS = [arq[0], arq[1], arq[3], arq[4], ale_leg.SIS_STEP_SENT]

    @staticmethod
    def result(names, failed=()):
        steps = [{"name": n, "ok": n not in failed, "ms": 1000} for n in names]
        return {"ok": not failed, "a": CALL["gangleri"], "b": CALL["har"], "steps": steps}

    def test_the_step_names_are_roundtrip_ts_s_own(self):
        with open(ROUNDTRIP_TS, encoding="utf-8") as fh:
            src = fh.read()
        for name in ("SIS_STEP_DELIVERED", "SIS_STEP_SENT", "SIS_STEP_LINK_GONE"):
            m = re.search(rf"export const {name} = '([^']*)';", src)
            self.assertIsNotNone(m, name)
            self.assertEqual(m.group(1), getattr(ale_leg, name), name)

    def test_the_non_arq_step_checks_the_row_for_delivered_not_only_for_sent(self):
        """(b) is an absence: the core's row and the OUTBOX row are read for any claim of delivery after Sent."""
        with open(ROUNDTRIP_TS, encoding="utf-8") as fh:
            src = fh.read()
        body = src[src.index("[locallySent]: async () => {"):src.index("[linkGone]: async () => {")]
        # Sent, as the row draws it: the sheet's out-state words for SENT (Task 0.4: the round trip reads its words
        # from the sheet, db916883), not a copy of them.
        self.assertIn("expectState(a, id!, 'sent', words('out-state', { word: words('out-state-sent'), state: 'SENT' }))", body)
        self.assertIn("rowState(m) === 'delivered' || m.delivered === true", body)
        self.assertIn("shown.state === 'delivered' || /delivered/i.test(shown.text)", body)
        self.assertIn("NON_ARQ_DWELL_MS", body)

    def test_an_arq_walk_without_its_delivered_step_fails_however_ok_it_says_it_is(self):
        lines = []
        rc = ale_leg.arq_steps(self.result(roundtrip_steps("ARQ_STEPS")), 0, "/x/log", "gangleri", "har", 0,
                               lines.append, require=ale_leg.SIS_STEP_DELIVERED)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], f'FAIL gangleri: the message by ARQ: the walk did not pass its step '
                                    f'"{ale_leg.SIS_STEP_DELIVERED}" (it ran no such step)')

    def test_an_arq_walk_whose_delivered_step_failed_fails(self):
        names = roundtrip_steps("ARQ_STEPS") + [ale_leg.SIS_STEP_DELIVERED]
        lines = []
        rc = ale_leg.arq_steps(self.result(names, failed=(ale_leg.SIS_STEP_DELIVERED,)), 1, "/x/log", "gangleri",
                               "har", 0, lines.append, require=ale_leg.SIS_STEP_DELIVERED)
        self.assertEqual(rc, 1)
        self.assertIn(f"FAIL gangleri: the message by ARQ: {ale_leg.SIS_STEP_DELIVERED}", lines)
        self.assertIn("(it ran it, and it failed)", lines[-1])

    def test_an_arq_walk_that_passed_delivered_passes(self):
        names = roundtrip_steps("ARQ_STEPS") + [ale_leg.SIS_STEP_DELIVERED]
        lines = []
        self.assertEqual(ale_leg.arq_steps(self.result(names), 0, "/x/log", "gangleri", "har", 0, lines.append,
                                           require=ale_leg.SIS_STEP_DELIVERED), 0, lines)

    def test_a_non_arq_walk_that_ran_the_arq_walk_instead_fails(self):
        """A spec that ignored GALE_RT_NON_ARQ sends by ARQ and passes every ARQ step: the non-ARQ check still fails."""
        lines = []
        rc = ale_leg.arq_steps(self.result(roundtrip_steps("ARQ_STEPS")), 0, "/x/log", "gangleri", "har", 0,
                               lines.append, non_arq=True, require=ale_leg.SIS_STEP_SENT)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], f'FAIL gangleri: SIS non-ARQ transmission: the walk did not pass its step '
                                    f'"{ale_leg.SIS_STEP_SENT}" (it ran no such step)')

    def test_a_non_arq_walk_that_showed_delivered_fails(self):
        lines = []
        rc = ale_leg.arq_steps(self.result(self.NON_ARQ_STEPS, failed=(ale_leg.SIS_STEP_SENT,)), 1, "/x/log",
                               "gangleri", "har", 0, lines.append, non_arq=True, require=ale_leg.SIS_STEP_SENT)
        self.assertEqual(rc, 1)
        self.assertIn(f"FAIL gangleri: SIS non-ARQ transmission: {ale_leg.SIS_STEP_SENT}", lines)


    def test_t1_reads_a_step_from_the_walk_s_result_file(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, tmp, True)
        step = ale_leg.SIS_STEP_SENT
        self.assertFalse(aw._roundtrip_step(tmp, ale_leg.LEG_ARQ_RESULT, step), "no result file")
        for names, failed, want in ((self.NON_ARQ_STEPS, (), True), (self.NON_ARQ_STEPS, (step,), False),
                                    (roundtrip_steps("ARQ_STEPS"), (), False)):
            with open(os.path.join(tmp, f"{ale_leg.LEG_ARQ_RESULT}.json"), "w", encoding="utf-8") as fh:
                json.dump(self.result(names, failed), fh)
            self.assertEqual(aw._roundtrip_step(tmp, ale_leg.LEG_ARQ_RESULT, step), want, (names, failed))
        with open(os.path.join(tmp, f"{ale_leg.LEG_ARQ_RESULT}.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertFalse(aw._roundtrip_step(tmp, ale_leg.LEG_ARQ_RESULT, step))

    def test_t1_requires_each_step_by_name_in_the_reply_windows_stand(self):
        src = inspect.getsource(aw.run_arq_case)
        for name in ("SIS_STEP_LINK_GONE", "SIS_STEP_SENT", "SIS_STEP_DELIVERED"):
            self.assertRegex(src, rf"_roundtrip_step\(d, LEG_ARQ_RESULT, {name}\)", name)


# A fake ssh: records its arguments, says why on stderr and exits 255, as ssh does when it cannot get in.
FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
sys.stderr.write("Warning: Permanently added the host key.\n" + os.environ["FAKE_SSH_FAIL"] + "\n")
sys.exit(255)
'''


class Remote(unittest.TestCase):
    """The leg through the real StationIO and on_kiosk, over a fake ssh that cannot get in."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ale-leg.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bin_ = os.path.join(self.tmp, "bin")
        os.makedirs(bin_)
        ssh = os.path.join(bin_, "ssh")
        with open(ssh, "w") as fh:
            fh.write(FAKE_SSH)
        os.chmod(ssh, os.stat(ssh).st_mode | stat.S_IXUSR)
        self.log = os.path.join(self.tmp, "ssh.argv")
        env = {"PATH": bin_ + os.pathsep + os.environ.get("PATH", ""), "FAKE_SSH_LOG": self.log,
               "FAKE_SSH_FAIL": "user@station.example.invalid: Permission denied (publickey)."}
        saved = {k: os.environ.get(k) for k in env}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        os.environ.update(env)

    def test_a_remote_failure_carries_ssh_s_stderr_line_and_no_control_socket_is_forwarded(self):
        ios = {}
        for st in ("gangleri", "har"):
            os.makedirs(os.path.join(self.tmp, st))
            ios[st] = aw.StationIO(st, os.path.join(self.tmp, st), ctl=False)
            ios[st].local = False
            self.addCleanup(ios[st].close)
        lines = []
        rc = ale_leg.leg("gangleri", "har", ios, ADDR, out=lines.append)
        self.assertEqual(rc, 1)
        self.assertEqual(lines, ["FAIL gangleri: SETTINGS: the ssh tunnel to gangleri failed: "
                                 "user@station.example.invalid: Permission denied (publickey)."])
        with open(self.log) as fh:
            argv = json.load(fh)
        forwards = [argv[i + 1] for i, x in enumerate(argv) if x == "-L"]
        self.assertEqual(len(forwards), 2, forwards)                    # the core's port and the kiosk's relay
        self.assertTrue(any(re.fullmatch(r"\d+:127\.0\.0\.1:4100", f) for f in forwards), forwards)
        self.assertTrue(any(f.endswith(":" + aw.KIOSK_SOCK) for f in forwards), forwards)
        self.assertNotIn(aw.CTL_SOCK, json.dumps(argv))

    def test_a_deep_run_dir_still_gives_a_socket_path_under_the_limit(self):
        # the run dir as choice 6 made it from a deep worktree: REPO/local/ale-leg/<UTC>/<station>, the socket 108 bytes
        utc = "20261204T120000Z"
        stem = os.path.join("local", "ale-leg", utc, "har")
        base_path = os.path.join(self.tmp, "r", stem, "har-kiosk.sock")
        pad = aw.SOCKET_PATH_MAX + 1 - len(os.fsencode(base_path))
        run = os.path.join(self.tmp, "r" + "d" * max(pad, 0), stem)
        os.makedirs(run)
        self.assertGreater(len(os.fsencode(os.path.join(run, "har-kiosk.sock"))), aw.SOCKET_PATH_MAX)
        io = aw.StationIO("har", run, ctl=True)
        io.local = False
        self.addCleanup(io.close)
        with self.assertRaises(aw.DriverError) as e:
            io.open()
        self.assertIn("Permission denied", str(e.exception), "ssh was called; no length refusal")
        with open(self.log) as fh:
            argv = json.load(fh)
        forwards = [argv[i + 1] for i, x in enumerate(argv) if x == "-L"]
        socks = [f.split(":")[0] for f in forwards if f.endswith(".sock")]
        self.assertEqual(len(socks), 2, forwards)
        for p in socks:
            self.assertLessEqual(len(os.fsencode(p)), aw.SOCKET_PATH_MAX, p)
            self.assertFalse(p.startswith(run), "the sockets are not in the run dir")
            self.assertEqual(os.path.dirname(p), io.sockdir)
        self.assertEqual(stat.S_IMODE(os.stat(io.sockdir).st_mode), 0o700)
        self.assertTrue(os.path.isfile(os.path.join(run, "ssh.log")), "the log stays in the run dir")
        sockdir = io.sockdir
        io.close()
        self.assertFalse(os.path.exists(sockdir), "the socket directory is removed when the run closes")


class TunnelSockets(unittest.TestCase):
    """The ssh -L local sockets: a short private directory, and a path over the limit refused before ssh."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sock.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_tunnel_dir_skips_the_refused_and_the_too_deep_roots(self):
        deep = os.path.join(self.tmp, "d" * 100)
        os.makedirs(deep)
        d = aw.tunnel_dir(["/tmp", deep] + aw.tunnel_roots())
        self.addCleanup(os.rmdir, d)
        parent = os.path.dirname(d)
        self.assertNotEqual(parent, os.path.realpath(deep))
        self.assertIn(parent, [os.path.realpath(r) for r in aw.tunnel_roots()])
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)

    def test_tunnel_dir_with_no_root_that_fits_is_a_driver_error(self):
        deep = os.path.join(self.tmp, "d" * 100)
        os.makedirs(deep)
        with self.assertRaises(aw.DriverError) as e:
            aw.tunnel_dir(["/tmp", "/var/tmp", "/dev/shm", deep, os.path.join(self.tmp, "missing")])
        self.assertIn("107 bytes", str(e.exception))

    def test_the_default_roots_give_a_path_under_the_limit(self):
        d = aw.tunnel_dir()
        self.addCleanup(os.rmdir, d)
        for real in ("/tmp", "/var/tmp", "/dev/shm"):
            self.assertFalse(d == real or d.startswith(real + "/"), d)
        p = os.path.join(d, "x" * (aw.TUNNEL_SOCK_NAME_MAX - len("-kiosk.sock")) + "-kiosk.sock")
        self.assertLessEqual(len(os.fsencode(p)), aw.SOCKET_PATH_MAX)

    def test_a_socket_path_over_the_limit_is_refused_before_ssh(self):
        called = []
        keep = aw.subprocess.Popen
        aw.subprocess.Popen = lambda *a, **k: called.append(a) or keep(["true"])
        try:
            long_ = os.path.join(self.tmp, "x" * aw.SOCKET_PATH_MAX, "har-kiosk.sock")
            with self.assertRaises(aw.DriverError) as e:
                aw.open_tunnel("har", False, 4999, None, self.tmp, long_)
        finally:
            aw.subprocess.Popen = keep
        self.assertEqual(called, [], "ssh was not called")
        self.assertIn("over the 107-byte limit", str(e.exception))
        self.assertEqual(aw.check_sock_path("/run/user/1/gws-x/har-kiosk.sock"), "/run/user/1/gws-x/har-kiosk.sock")
        with self.assertRaises(aw.DriverError):
            aw.check_sock_path("/" + "a" * aw.SOCKET_PATH_MAX)


class Lead(unittest.TestCase):
    """8e, the PTT lead (docs/test-procedure.md, "The PTT lead"): each station's median lead over its keys in the leg,
    against its setting, within LEAD_TOLERANCE_MS (one 141B tone period)."""

    def setUp(self):
        self.saved = ale_leg.ctl
        # each "io" here is its controller's status, its node's records (status.arq.tx) only when asked for them
        ale_leg.ctl = lambda io, req: io if req.get("arq") == "history" else dict(io, arq={})

    def tearDown(self):
        ale_leg.ctl = self.saved

    @staticmethod
    def arq(leads, set_ms, at=KEEP_T0 + 10, stamp="ptt_up"):
        return {"tx": [{"result": "sent", "ptt_on": ale_leg.utc(at + i), "lead_ms": x, "lead_set_ms": set_ms,
                        "lead_stamp": stamp} for i, x in enumerate(leads)]}

    def check(self, statuses, since=KEEP_T0):
        lines = []
        return ale_leg.lead_checks(statuses, since, lines.append), lines

    def test_a_lead_on_its_setting_passes_and_the_pi_s_old_stamp_fails_by_draws_ptt_s_run(self):
        # choice 6, 2026-12-02: the Pi stamped PTT on before draws-ptt ran (113 to 115 ms against 100); gale-key 52
        gangleri = {"arq": self.arq([52.4, 52.1, 52.6], 50),
                    "ale": {"key_leads": [{"what": "responding", "ptt_on": KEEP_T0 + 5, "lead_ms": 52.3,
                                           "lead_set_ms": 50, "stamp": "ptt_up"}]}}
        har = {"arq": self.arq([114.0, 113.0, 115.0, 114.0], 100, stamp="before_ptt")}
        rc, lines = self.check({"gangleri": gangleri, "har": har})
        self.assertEqual(rc, 1)
        self.assertEqual(lines, [
            "MEASURED gangleri: the PTT lead, PTT on to the audio's start: 4 keys (3 ARQ, 1 ALE), least 52.1 ms, median "
            "52.4 ms, most 52.6 ms, set to 50 ms",
            "PASS gangleri: the PTT lead: median 52.4 ms, +2.4 ms off its setting 50 ms, within 8 ms (one 141B tone "
            "period)",
            "MEASURED har: the PTT lead, PTT on to the audio's start: 4 keys (4 ARQ, 0 ALE), least 113.0 ms, median 114.0 "
            "ms, most 115.0 ms, set to 100 ms; 4 stamped before PTT was asked on (a draws-txwav before ptt_order)",
            "FAIL har: the PTT lead: median 114.0 ms, +14.0 ms off its setting 100 ms, past 8 ms (one 141B tone period)"])

    def test_the_tolerance_is_both_ways_and_8_ms_passes(self):
        for leads, ok in (([108.0], True), ([108.1], False), ([92.0], True), ([91.9], False)):
            rc, lines = self.check({"har": {"arq": self.arq(leads, 100)}})
            self.assertEqual(rc, 0 if ok else 1, lines)

    def test_no_key_no_one_setting_or_a_key_from_before_the_leg_fails(self):
        rc, lines = self.check({"har": {"arq": {"tx": []}, "ale": {}}})
        self.assertEqual((rc, lines), (1, ["FAIL har: the PTT lead: no key in this leg told its lead (status.arq.tx, "
                                           "status.ale.key_leads)"]))
        rc, lines = self.check({"har": {"arq": self.arq([101.0], 100, at=KEEP_T0 - 60)}})
        self.assertEqual(rc, 1, "a key before the leg is not this leg's")
        old = {"arq": {"tx": self.arq([101.0], None)["tx"] + self.arq([102.0], 100, at=KEEP_T0 + 20)["tx"]}}
        rc, lines = self.check({"har": old})
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: the PTT lead: its keys do not report the one lead they were set to (100, None)", lines)


class CasBreakdown(unittest.TestCase):
    """6c's MEASURED line for CAS-1's set-up, broken down from both controllers' status.arq: choice 6's records of
    2026-12-02 (PHYSICAL LINK REQUEST to FULL RESET ACK, 15378 ms), Har calling, Gangleri called."""

    @staticmethod
    def tx(typ, at, ordered, ptt, audio, air):
        u = "2026-12-02T04:13:"
        return {"at": u + at, "result": "sent", "frames": [{"type": typ}], "air_s": air, "ordered_at": u + ordered,
                "ptt_on": u + ptt, "audio_start": u + audio}

    def after(self):
        u = "2026-12-02T04:13:"
        har = {"tx": [self.tx("PHYSICAL LINK REQUEST", "16.004", "16.222", "16.454", "16.567", 2.205),
                      self.tx("FULL RESET CMD", "25.035", "25.249", "25.480", "25.594", 1.605)],
               "rx": [{"at": u + "23.533", "type": "PHYSICAL LINK ACCEPTED", "result": "to the node"},
                      {"at": u + "31.382", "type": "FULL RESET ACK", "result": "to the node"}]}
        gangleri = {"tx": [self.tx("PHYSICAL LINK ACCEPTED", "20.628", "20.724", "20.955", "21.010", 2.205),
                           self.tx("FULL RESET ACK", "29.057", "29.124", "29.381", "29.436", 1.605)],
                    "rx": [{"at": u + "19.126", "type": "PHYSICAL LINK REQUEST", "result": "to the node"},
                           {"at": u + "27.555", "type": "FULL RESET CMD", "result": "to the node"}]}
        return {"har": har, "gangleri": gangleri}

    def test_the_set_up_is_accounted_burst_by_burst(self):
        since = ale_leg.epoch("2026-12-02T04:13:10.000Z")
        legs, why = ale_leg.cas_breakdown("har", "gangleri", self.after(), since)
        self.assertIsNone(why)
        self.assertEqual(sum(x["ms"] for x in legs), 15378, "the legs sum to the set-up")
        for x in legs:
            parts = (x["guard"] or 0) + x["order"] + x["to_ptt"] + x["lead"] + x["silence"] + x["preamble"] + \
                x["block_ms"] + x["tail"] + x["end"]
            self.assertLessEqual(abs(parts - x["ms"]), 2, x)  # each stamp rounded to the ms
        self.assertEqual([(x["short"], x["from"], x["blocks"], x["guard"]) for x in legs],
                         [("PLR", "har", 2, None), ("PLA", "gangleri", 2, 1502), ("FRC", "har", 1, 1502),
                          ("FRA", "gangleri", 1, 1502)])
        self.assertEqual(ale_leg.cas_line("har", 15378, legs),
                         "MEASURED har: CAS-1 set-up (PHYSICAL LINK REQUEST to its FULL RESET ACK): 15378 ms, accounted, "
                         "15378 ms by the bursts' stamps: 4 bursts, none sent again (PLR from har, PLA from gangleri, FRC "
                         "from har, FRA from gangleri); on the air 6020 ms (600S preambles 4 x 600, interleaver blocks "
                         "2+2+1+1 x 600, filter tails 20); lead silence 4 x 200; rx_guard 1502+1502+1502 (4506); the "
                         "receivers' end of burst and hand-over to the node 2169 (--rx-gap 500 each); key order to audio "
                         "1288 (order to PTT on 951, PTT on to audio 337); build and checks to the order 595")
        # 6020 + 4 x 200 + 4506 + 2169 + 1288 + 595 = 15378: nothing left unexplained

    def test_fixed_mode_setup_uses_the_modem_block_span(self):
        for mode, span in (("75S", 600), ("150S", 600), ("75L", 4800)):
            after = self.after()
            for st in after.values():
                for tx in st["tx"]:
                    tx.update(mode=mode, air_s=0.405 + 2 * span / 1000)
            legs, why = ale_leg.cas_breakdown("har", "gangleri", after, 0)
            self.assertIsNone(why)
            self.assertEqual([(x["preamble"], x["blocks"], x["tail"]) for x in legs], [(span, 1, 5)] * 4)
            self.assertIn(f"{mode} preambles 4 x {span}", ale_leg.cas_line("har", None, legs))

    def test_a_burst_with_no_stamps_or_never_handed_over_is_not_broken_down(self):
        after = self.after()
        del after["gangleri"]["tx"][0]["ordered_at"]
        self.assertEqual(ale_leg.cas_breakdown("har", "gangleri", after, 0)[1],
                         "gangleri's PHYSICAL LINK ACCEPTED carries no ordered_at (a gale-rx before the set-up's stamps)")
        after = self.after()
        after["har"]["rx"].pop()
        self.assertEqual(ale_leg.cas_breakdown("har", "gangleri", after, 0)[1],
                         "har's node was handed no FULL RESET ACK after gangleri keyed it")


class ScanPickWait(unittest.TestCase):
    """The LQA step restarts gale-rx, so its scanner starts in a WWV block: the pick waits for it to scan (choice 6,
    2026-12-09: "its scanner reads state wwv, not scan")."""

    def run_wait(self, answers, wait_s=60):
        seq = iter(answers)
        clock = [0.0]
        keep = ale_leg.scan_pick
        ale_leg.scan_pick = lambda io: next(seq)
        self.addCleanup(setattr, ale_leg, "scan_pick", keep)
        slept = []

        def sleep(n):
            slept.append(n)
            clock[0] += n
        return ale_leg.scan_pick_wait(None, wait_s, sleep, lambda: clock[0]), slept

    WWV = (None, "14BALE", "amateur", "its scanner reads state wwv, not scan, so it would hear no call")

    def test_waits_through_the_wwv_block_and_returns_the_pick(self):
        got, slept = self.run_wait([self.WWV, self.WWV, ("03DALE", "14BALE", "amateur", "")])
        self.assertEqual(got[0], "03DALE")
        self.assertEqual(len(slept), 2)

    def test_gives_up_after_the_wait(self):
        got, slept = self.run_wait([self.WWV] * 50, wait_s=20)
        self.assertIsNone(got[0])
        self.assertIn("not scan", got[3])
        self.assertLessEqual(sum(slept), 25)

    def test_another_refusal_comes_back_at_once(self):
        other = (None, "14BALE", "amateur", "its scanner names no automatic-control amateur channel but its park (trim_channels: 1)")
        got, slept = self.run_wait([other])
        self.assertEqual(got, other)
        self.assertEqual(slept, [])


class LqaSweep(unittest.TestCase):
    plan = ["ZULU", "ALPHA", "BRAVO"]
    quality = [(4, 25), (1, 20), (1, 10)]

    def sweep(self, silent=(), *, reuse=None, seed=False, defect=None, payload=False, expected=0):
        scanner = dict(state="scan", trim_channels=self.plan, channel_labels=self.plan[:1])
        scan = {"receivers": [dict(services=["svc"], scanner=scanner)]}
        status = {"radios": [dict(transmit=True, radioChannel=self.plan[1])]}
        ios = {st: SimpleNamespace(station=st, ctl=True, ctl_status=lambda: status) for st in ADDR}
        calls = dict(ale=dict(lqa_poll=True, lqa_select=True))
        stores = {st: {} for st in ADDR}
        if seed:
            for st, peer in (("har", "gangleri"), ("gangleri", "har")):
                for pick, (ber, sinad) in zip(self.plan, self.quality):
                    age = 12 if st == "gangleri" and pick == "BRAVO" else 5
                    stores[st][pick] = dict(service="svc", to=ADDR[peer], channel=pick, age_s=age,
                                            rx=dict(ber=ber, sinad=sinad), tx=dict(ber=ber, sinad=sinad))
            if defect:
                st, change = defect
                stores[st]["BRAVO"].update(change)
        self.events, self.lines = [], []

        def control(io, req):
            store = stores[io.station]
            if req["cmd"] == "status":
                return {"ale": {"lqa": list(store.values()), "lqa_max_age_s": 60 if io.station == "gangleri" else 90}}
            self.assertEqual(req, dict(cmd="ale_lqa_channel", service="svc", to=ADDR["gangleri"]))
            self.events.append("rank")
            return dict(ok=True, ranked=True, channel=min(store, key=lambda ch: aw.lqa_score(store[ch])))

        def walk(io, drv, to, channel, asked, polled=False):
            if polled:
                self.assertTrue(channel.startswith("poll:"))
                pick = channel[5:]
                self.events.append(pick)
                asked.append(("ale.confirm-poll", {}))
                state = "failed" if pick in silent else "polled"
                if state == "polled":
                    ber, sinad = self.quality[self.plan.index(pick)]
                    for st, peer in (("har", "gangleri"), ("gangleri", "har")):
                        stores[st][pick] = dict(service="svc", to=ADDR[peer], channel=pick, age_s=0,
                                                rx=dict(ber=ber, sinad=sinad), tx=dict(ber=ber, sinad=sinad))
            else:
                self.assertEqual(channel, "lqa-ranked")
                pick = min(stores["har"], key=lambda ch: aw.lqa_score(stores["har"][ch]))
                stores["har"][pick]["age_s"] = 0
                self.events.append(("call", pick))
                asked.extend([("ale.confirm-ranked", {}), ("ale.confirm-line", {"channel": pick})])
                state = "linked"
            calls["calls"] = [dict(to=to, state=state, channel=pick,
                                   why="no response (2 calls)" if state == "failed" else "")]
            line = SimpleNamespace(slots={"_id": "ale.call-" + state, "lqa": stores["har"].get(pick)},
                                   text=f"{pick} ID-991 7100000 Hz")
            return (state, line), [pick]

        with (patch.object(aw, "line_call", return_value=scan),
              patch.object(aw, "ale_calls_read", return_value=calls),
              patch.object(aw, "ale_answers_walk", return_value=("ON", [])),
              patch.object(aw, "ale_call_walk", side_effect=walk),
              patch.object(aw, "ale_end_walk", return_value=("ALPHA 7100000 Hz", [])),
              patch.object(aw, "book_lqa", side_effect=lambda x: x),
              patch.object(aw, "lines_show", side_effect=lambda lines, tag: dict(lines).get(tag)),
              patch.object(ale_leg, "ctl", side_effect=control),
              patch.object(ale_leg.mode_table, "record") as record):
            with patch.dict(os.environ, GALE_ALE_CALLER="har", GALE_ALE_CALLED="gangleri"):
                os.environ.pop("GALE_LQA_REUSE_S", None)
                if reuse is not None:
                    os.environ["GALE_LQA_REUSE_S"] = reuse
                if payload:
                    import payload_modes_leg
                    with (patch.object(aw, "on_kiosk", side_effect=lambda io, fn: fn(None)),
                          patch("builtins.print", side_effect=self.lines.append)):
                        if expected == 2:
                            with self.assertRaisesRegex(payload_modes_leg.Refused, "GALE_LQA_REUSE_S"):
                                payload_modes_leg.poll_channel(ios, ADDR, "svc")
                        else:
                            self.assertEqual(payload_modes_leg.poll_channel(ios, ADDR, "svc"), "ALPHA")
                else:
                    rc = ale_leg.lqa_leg("har", "gangleri", ios, ADDR, lambda io, fn: fn(None), self.lines.append)
                    self.assertEqual(rc, expected, self.lines)
        self.record = record
        for private in self.plan + ["ID-991", "7100000"]:
            self.assertNotIn(private, str(self.lines) + str(record.call_args_list))

    def test_reuse_calls_stored_best_and_payload_selects_it(self):
        for payload in (False, True):
            with self.subTest(payload=payload):
                with patch.object(ale_leg.time, "monotonic", return_value=100), patch.object(ale_leg.time, "time", return_value=112):
                    self.sweep(seed=True, reuse="60", payload=payload)
                self.assertEqual(self.events, ["rank"] if payload else ["rank", ("call", "ALPHA")])
                lines = [line for line in self.lines if line.startswith("REUSE")]
                self.assertEqual(len(lines), 1)
                self.assertEqual(lines[0], "REUSE LQA poll 1970-01-01T00:01:40Z (oldest channel 3, age 12.0 s)")

    def test_reuse_requires_the_whole_plan_on_both_stations(self):
        for station in ADDR:
            for change in (dict(age_s=60), dict(to="other"), dict(tx={}), dict(failed=True)):
                for payload in (False, True):
                    with self.subTest(station=station, change=change, payload=payload):
                        self.sweep(seed=True, reuse="60", defect=(station, change), payload=payload)
                        self.assertEqual(self.events, self.plan + ["rank"] + ([] if payload else [("call", "ALPHA")]))
                        self.assertFalse(any(line.startswith("REUSE") for line in self.lines))

    def test_reuse_refuses_invalid_or_excessive_age(self):
        for value in ("61", "0", "-1", "nan", ""):
            with self.subTest(value=value):
                self.sweep(seed=True, reuse=value, expected=2)
                self.assertEqual(self.events, [])
                self.assertIn("GALE_LQA_REUSE_S", self.lines[-1])
                self.sweep(seed=True, reuse=value, payload=True, expected=2)
                self.assertEqual(self.events, [])

    def test_plan_order_and_stored_best(self):
        self.sweep(seed=True)
        self.assertEqual(self.events, self.plan + ["rank", ("call", "ALPHA")])
        self.assertEqual([line for line in self.lines if "BER" in line], [
            f"PASS LQA channel {i}: rx BER {ber} SINAD {sinad}, tx BER {ber} SINAD {sinad}, 0 s old"
            for i, (ber, sinad) in enumerate(self.quality, 1)])

    def test_silent_channel_does_not_stop_sweep(self):
        self.sweep(["ALPHA"])
        self.assertIn("LQA channel 2: no answer", self.lines)
        self.assertEqual(self.events, self.plan + ["rank", ("call", "BRAVO")])
        self.assertFalse(any(line.startswith(("FAIL", "LINK QUALITY")) for line in self.lines))

    def test_all_silent_is_link_quality_without_ranked_call(self):
        self.sweep(self.plan)
        self.assertEqual(self.events, self.plan)
        for i in range(1, 4):
            self.assertIn(f"LQA channel {i}: no answer", self.lines)
        self.assertTrue(ale_leg.lq.is_line(self.lines[-1]))
        self.assertFalse(any(line.startswith("FAIL") for line in self.lines))
        self.record.assert_called_once_with("ale", "har", False, miss=self.lines[-1])


class LqaConfScript(unittest.TestCase):
    def test_the_restart_skips_the_scanners_opening_wwv_block(self):
        for on in (True, False):
            script = ale_leg.lqa_conf_script(on)
            self.assertIn(ale_leg.LEG_SCAN_PY, script)
            self.assertLess(script.index("raise SystemExit(leg_scan("), script.index("systemctl restart gale-rx"))

    def test_the_restart_is_preceded_by_a_reset_failed_so_it_cannot_trip_the_start_limit(self):
        """#202: choice 6 restarted gale-rx past StartLimitBurst=5 in 10 min; the harness resets the unit first."""
        for on in (True, False):
            lines = ale_leg.lqa_conf_script(on).splitlines()
            reset = next(i for i, x in enumerate(lines) if "systemctl reset-failed gale-rx" in x)
            restart = next(i for i, x in enumerate(lines) if "systemctl restart gale-rx" in x)
            self.assertEqual(reset + 1, restart)

    def test_the_wait_for_a_scanning_scanner_is_the_ordinary_60_s_cap(self):
        """#203 item 7: SCAN_WAIT_S was 420 s, to outlast a WWV block the restart now skips (ROADMAP 4.1 rule 5)."""
        self.assertLessEqual(ale_leg.SCAN_WAIT_S, 60)


import subprocess  # noqa: E402


class LqaUndo(unittest.TestCase):
    """#203 item 2: the LQA poll's gale-rx.conf edit is undone as it was, and an undo that fails fails the step."""

    def script(self, tmp, conf_text, *steps):
        home = os.path.join(tmp, "home")
        d = os.path.join(home, ".local/share/greybeard-ale/private/rx-sched")
        os.makedirs(d)
        conf = os.path.join(d, "gale-rx.conf")
        with open(conf, "w") as f:
            f.write(conf_text)
        bin_ = os.path.join(tmp, "bin")
        os.makedirs(bin_)
        with open(os.path.join(bin_, "sudo"), "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(bin_, "sudo"), 0o755)
        env = dict(os.environ, HOME=home, PATH=bin_ + os.pathsep + os.environ["PATH"])
        rcs = [subprocess.run(["bash", "-s"], input=ale_leg.lqa_conf_script(on), env=env, capture_output=True,
                              text=True).returncode for on in steps]
        with open(conf) as f:
            return rcs, f.read()

    def test_the_undo_restores_the_values_the_file_held(self):
        import tempfile
        mine = "a = 1\nale-lqa-poll = no\nale-lqa-max-age-s = 60\nb = 2\n"
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None) as tmp:
            rcs, text = self.script(tmp, mine, True, False)
        self.assertEqual(rcs, [0, 0])
        self.assertEqual(sorted(text.splitlines()), sorted(mine.splitlines()), text)

    def test_a_file_with_no_lqa_lines_has_none_again(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None) as tmp:
            rcs, text = self.script(tmp, "a = 1\n", True, False)
        self.assertEqual((rcs, text), ([0, 0], "a = 1\n"))

    def test_an_undo_with_nothing_saved_changes_nothing_and_says_so(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None) as tmp:
            rcs, text = self.script(tmp, "ale-lqa-poll = no\n", False)
        self.assertEqual((rcs, text), ([4], "ale-lqa-poll = no\n"))




class CollectiveCalls(unittest.TestCase):
    @staticmethod
    def link_row(to="BOOKDEF", role="caller", service="svc"):
        return dict(to=to, role=role, service=service, channel="", since=ale_leg.utc(100))

    def test_collective_link_selects_responder_after_unrelated_rows(self):
        io = types_ns(peer_addresses={"svc": ["DEF", "BOOKDEF"]})
        for name in ("DEF", "BOOKDEF"):
            with self.subTest(name=name):
                match = self.link_row(name)
                view = {"linked": [self.link_row(role="called"), self.link_row("OTHER"), match]}
                self.assertIs(aw.collective_link(io, "DEF", view), match)

    def test_collective_link_requires_live_caller_to_responder(self):
        io = types_ns(peer_addresses={"svc": ["DEF", "BOOKDEF"]})
        for rows in ([], [self.link_row(role="called")], [self.link_row("OTHER")],
                     [self.link_row(service="other")]):
            with self.subTest(rows=rows), self.assertRaisesRegex(
                    aw.DriverError, "BOOK: no live caller link to the collective responder"):
                aw.collective_link(io, "DEF", {"linked": rows})

    def run_collective(self, end_reason):
        events, lines = [], []
        statuses = {st: dict(last=[], answer_keys=0) for st in ("a", "b")}
        ios = {st: types_ns(ctl_status=lambda self, st=st: dict(ok=True, ale=dict(statuses[st]))) for st in statuses}
        def call(io, driver, to, **kwargs):
            events.append(to)
            kwargs["call_view"].update(linked=[self.link_row()])
            self.assertEqual(kwargs["book_address"], "DEF")
            kind = {"ABC,DEF": "group", "@@?": "anycall", "@?@": "allcall"}[to]
            silent = kind == "allcall"
            state = "ended" if silent else "linked"
            statuses["a"].update(last=[dict(role="caller", to=to, result="released" if silent else state, call=kind)])
            if kind == "anycall":
                return ("failed", ""), []
            statuses["b"].update(last=[dict(role="called", to="ABC", result="received" if silent else state,
                                            call=kind, slot=None if silent else 1, in_slot=True, addresses=to)])
            statuses["b"]["answer_keys"] += int(not silent)
            return (state, ""), []

        def end(io, driver, to, *, mark, **kwargs):
            events.append(("end", to, kwargs.get("link_to")))
            mark("r")
            mark("question")
            for st in statuses.values():
                row = st["last"][0]
                st["last"].insert(0, dict(row, result="released", why=end_reason))

        ios["a"].peer_addresses = {"svc": ["DEF", "BOOKDEF"]}
        with (patch.object(ale_leg, "answers_read", return_value=("ON", 0)),
              patch.object(aw, "ale_call_walk", side_effect=call), patch.object(aw, "ale_end_walk", side_effect=end),
              patch.object(aw, "ale_book_read", side_effect=AssertionError("extra BOOK walk")),
              patch.object(ale_leg, "watch_call") as watch,
              patch.object(ale_leg.time, "time", return_value=110),
              patch.object(ale_leg.time, "monotonic", side_effect=[0, 0, 7, 7]),
              patch.object(ale_leg.mode_table, "record") as record):
            watch.return_value.judge.return_value = "LINK QUALITY"
            rc = ale_leg.collective_leg("a", "b", ios, {"a": "ABC", "b": "DEF"}, kiosk, lines.append)
            self.assertEqual(events, ["ABC,DEF", ("end", "ABC,DEF", "BOOKDEF"), "@@?", "@?@"])
            self.assertEqual(record.call_args_list[1].args[-1], "LINK QUALITY")
            return rc, lines, [r.args[2] for r in record.call_args_list]

    def test_kiosk_walk_records_fresh_outcomes_and_link_quality(self):
        rc, lines, passed = self.run_collective("released")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(passed, [True, False, True])
        self.assertIn(f"group BOOK linked-at={ale_leg.utc(100)} r-pressed-at={ale_leg.utc(110)} "
                      f"question-at={ale_leg.utc(110)}", lines)

    def test_twa_after_apparent_book_success_fails(self):
        rc, lines, passed = self.run_collective(ale_leg.TWA_WHY)
        self.assertEqual(rc, 1, lines)
        self.assertFalse(passed[0])
        self.assertTrue(any("FAIL group" in line and "Twa" in line for line in lines))


    def test_appendix_a_outcomes(self):
        for kind, target, slot in (("group", "ABC,DEF", 1), ("anycall", "@@?", 16), ("allcall", "@?@", None)):
            silent = kind == "allcall"
            sent = dict(role="caller", call=kind, to=target, result="released" if silent else "linked")
            received = dict(role="called", call=kind, to="ABC", result="received" if silent else "linked",
                            slot=slot, in_slot=not silent, addresses=target)
            def judge(keys, **changes):
                return ale_leg.collective_judge(kind, "ABC", "DEF", "ended" if silent else "linked",
                                                [sent], [dict(received, **changes)], keys)
            self.assertTrue(judge(int(not silent)))
            self.assertFalse(judge(int(silent)))
            self.assertFalse(judge(int(not silent), to="XYZ"))
            self.assertFalse(judge(int(not silent), slot=2 if kind == "group" else 17))
            if not silent:
                self.assertFalse(judge(1, in_slot=False))
                self.assertFalse(judge(1, result="refused"))

    def test_anycall_over_five_words_requires_proven_silence(self):
        sent = [dict(role="caller", call="anycall", to="@@?", result="failed", why="no slotted response")]
        heard = [dict(role="called", call="anycall", to="ABCD", result="silent")]
        args = ("anycall", "ABCD", "EFGH", "failed", sent)
        self.assertTrue(ale_leg.collective_judge(*args, heard, 0))
        self.assertFalse(ale_leg.collective_judge(*args, [], 0))
        self.assertFalse(ale_leg.collective_judge(*args, heard, 1))


class StationIOReopens(unittest.TestCase):
    def test_a_closed_station_opens_again(self):
        """lqa_conf closes the station's links across a gale-rx restart and reads its controller again: close() must
        leave open() free to make the tunnel anew (it once left the port set, so the second open did nothing and the
        read failed for the whole wait: choice 6's LQA step on Har, 2026-12-09)."""
        here = aw.socket.gethostname().split(".")[0]
        io = aw.StationIO(here)
        io.open()
        self.assertEqual(io.port, aw.CORE_PORT)
        io.close()
        self.assertIsNone(io.port)
        io.open()
        self.assertEqual((io.port, io.ctl), (aw.CORE_PORT, aw.CTL_SOCK))
        io.close()
        remote = aw.StationIO("nowhere", ctl=True)
        remote.local = False
        remote.port = 4321
        remote.close()
        self.assertFalse(getattr(remote, "port", None), "a remote station's port is cleared with its tunnel")


class StationIONoCtl(unittest.TestCase):
    def test_ctl_false_drops_the_control_socket_alone(self):
        here = aw.socket.gethostname().split(".")[0]
        io = aw.StationIO(here, ctl=False)
        io.open()
        self.assertEqual((io.port, io.ctl, io.kiosk), (aw.CORE_PORT, None, aw.KIOSK_SOCK))
        with self.assertRaises(aw.DriverError):
            io.ctl_status()
        io = aw.StationIO(here)
        io.open()
        self.assertEqual((io.ctl, io.kiosk), (aw.CTL_SOCK, aw.KIOSK_SOCK), "T2 and T3 as before")


if __name__ == "__main__":
    unittest.main()
