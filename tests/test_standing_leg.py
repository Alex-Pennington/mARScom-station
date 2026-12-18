"""tools/standing_leg.py: stage 5's station step, its verdicts, and its restore on every path.

  python3 -I tests/test_standing_leg.py

No station: each direction runs against fake cores (the line API) and a fake kiosk walk; the spec is a stand-in.
"""
import os
import sys
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import standing_leg as sl  # noqa: E402
import gale_sheet  # noqa: E402

W = gale_sheet.words   # the stand-in kiosk draws the default profile's words, as a kiosk does

SVC = "amateur"


class Core:
    """A core's line API as the step reads and acts on it: bbs settings, standing modes and the link format."""

    def __init__(self, station, modes=("machine", "auto_qsl", "ale"), machine=False, ack="auto", fmt="pna1",
                 stuck=(), fitted=True, busy=None):
        self.station = station
        # busy(): what status adds now, {"keying": {...}, top-level fields}; None: idle
        self.busy = busy
        self.modes, self.machine, self.ack, self.fmt, self.stuck = list(modes), machine, ack, fmt, set(stuck)
        self.fitted = fitted
        self.on, self.asked = set(), []
        self.rows = []     # out rows: {"id", "state", "body"}, in the core's queue order

    def open(self):
        pass

    def api(self, req):
        cmd = req["cmd"]
        self.asked.append(cmd if cmd not in ("standing_off", "bbs_set", "link_format") else
                          f"{cmd} {req.get('mode') or req.get('format') or ','.join(k for k in req if k != 'cmd')}")
        if cmd == "services_list":
            return {"ok": True, "services": [{"service": SVC, "automatic_modes": self.modes}]}
        if cmd == "bbs_get":
            return {"ok": True, "machine_mode": self.machine, "ack": self.ack}
        if cmd == "status":
            k = {"standing": sorted(self.on), "grants": [{"mode": m, "service": SVC} for m in sorted(self.on)],
                 "gale_key_fitted": self.fitted}
            if not self.fitted:  # Har's core, read 2026-12-04: its radios are keyed by the station controller
                k.update(gale_key="none", gale_key_why="no gale-key: the station controller keys this station's radios")
            extra = dict(self.busy() or {}) if self.busy else {}
            k.update(extra.pop("keying", {}))
            return {"ok": True, "station": self.station.upper(), "keying": k, **extra}
        if cmd == "queue":  # the core's queue: queued, then written (api_server.cpp "queue")
            return {"ok": True, "messages": [dict(m, direction="out") for st in ("queued", "written")
                                             for m in self.rows if m["state"] == st]}
        if cmd == "get":
            return {"ok": True, "messages": [dict(m) for m in self.rows if m["id"] == req["id"]]}
        if cmd == "standing_off":
            if req["mode"] not in self.stuck:
                self.on.discard(req["mode"])
            return {"ok": True, "on": req["mode"] in self.on}
        if cmd == "bbs_set":
            if "machine_mode" in req:
                self.machine = req["machine_mode"]
            if "ack" in req:
                self.ack = req["ack"]
            return {"ok": True}
        if cmd == "link_format":
            if req.get("format"):
                self.fmt = req["format"]
            return {"ok": True, "format": self.fmt}
        raise AssertionError(cmd)

    def walk(self, fn):
        """The stand's kiosk: the grant walk is faked by turning the grants on as the kiosk would."""
        return fn(None)


class Verdicts(unittest.TestCase):
    def test_the_table_must_list_both_modes(self):
        self.assertEqual(sl.table_refusal(Core("har").api({"cmd": "services_list"}), SVC), "")
        self.assertEqual(sl.table_refusal(Core("har", modes=("machine",)).api({"cmd": "services_list"}), SVC),
                         "its amateur table's automatic_modes lists no auto_qsl")
        self.assertEqual(sl.table_refusal({"services": []}, SVC), "no service amateur in its services_list")

    def test_the_grants_line_must_name_each_mode_in_its_service(self):
        """The standing grants line is read from its element (bbs-standing), after its entry's words; the modes it
        names are the sheet's keying.grant words for each, in one profile."""
        import agent_walk as aw
        line = standing_line({"machine", "auto_qsl"})
        text = "x\n" + line + "\ny\n" + aw.tags_text([{"tid": "bbs-standing", "id": "bbs-standing", "text": line}])
        self.assertTrue(sl.wants_line(sl.grants_line(text), SVC))
        self.assertFalse(sl.wants_line(W("keying.grant", {"mode": W("mode.machine"), "service": SVC}), SVC))
        self.assertFalse(sl.wants_line(sl.grants_line(text.replace(f"({SVC})", "(mars)")), SVC))
        self.assertIsNone(sl.grants_line("no such line\n" + aw.tags_text([])))
        self.assertTrue(sl.none_line(sl.grants_line(aw.tags_text([{"tid": "bbs-standing", "text": standing_line(set())}]))))
        # The line as it would read had the words been typed here, not drawn on the screen: not read.
        self.assertIsNone(sl.grants_line(line))

    def test_restore_problems_name_each_thing_not_back(self):
        before = {"machine_mode": False, "ack": "auto"}
        self.assertEqual(sl.restore_problems(before, dict(before), {}), [])
        bad = sl.restore_problems(before, {"machine_mode": True, "ack": "off"}, {"auto_qsl": SVC})
        self.assertEqual(bad, ["auto-QSL still granted", "machine_mode reads True, not False as before",
                               "ack reads 'off', not 'auto' as before"])

    def test_the_report_folds_the_spec_s_steps(self):
        lines = []
        res = {"ok": True, "receipt_ms": 4200, "steps": [{"name": "s1", "ok": True, "note": "n"}]}
        self.assertEqual(sl.report(res, 0, "log", "gangleri", "har", lines.append), 0)
        self.assertEqual(lines, ["PASS gangleri to har: s1: n",
                                 "MEASURED gangleri to har: y on the send question to the receipt at the sender: 4200 ms"])
        self.assertEqual(sl.report(None, None, "log", "gangleri", "har", lines.append), 1)
        self.assertEqual(sl.report(res, 1, "log", "gangleri", "har", lines.append), 1, "an exit that is not 0 fails")
        bad = {"ok": False, "steps": [{"name": "s1", "ok": False, "error": "e"}]}
        self.assertEqual(sl.report(bad, 1, "log", "gangleri", "har", lines.append), 1)
        self.assertIn("FAIL gangleri to har: s1: e", lines)

    def test_the_acknowledge_off_choice_is_read_by_its_entry(self):
        """The Acknowledge row's off choice is read by the entry its value cell names (bbs-field.ack.off,
        screens/bbs/fields.ts valueTag), whatever words a profile draws for it: OFF in new, off in classic."""
        import gale_sheet
        self.assertEqual((sl.ACK_AUTO, sl.ACK_OFF), ("bbs-field.ack.auto", "bbs-field.ack.off"))
        self.assertEqual(gale_sheet.words("bbs-field.ack.off", profile="new"), "OFF")
        self.assertEqual(gale_sheet.words("bbs-field.ack.off", profile="classic"), "off")

    def test_the_step_lines(self):
        self.assertEqual([sl.step_line(x) for x in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


class Direction(unittest.TestCase):
    """direction(): the grants, the sender's format, the spec, and the restore on every path."""

    def setUp(self):
        self.grant = sl.bbs_grant_walk
        self.addCleanup(setattr, sl, "bbs_grant_walk", self.grant)
        self.lines = []

    def run_(self, rx, tx, spec_ok=True, grant_fails=False):
        def fake_grant(io, drv, service):
            if grant_fails:
                raise RuntimeError("the question never opened")
            io.on |= {"machine", "auto_qsl"}
            io.machine, io.ack = True, "auto"
            return ["machine mode ON (y)", "Acknowledge auto QSL (y)"], ["F8", "F10", "b"]
        sl.bbs_grant_walk = fake_grant
        seen = {}

        def spec(sender, receiver):
            seen["fmt"], seen["on"] = tx.fmt, set(rx.on)
            return ({"ok": spec_ok, "steps": [{"name": "s", "ok": spec_ok}]}, 0 if spec_ok else 1, "log")
        ios = {"gangleri": tx, "har": rx}
        rc = sl.direction("gangleri", "har", ios, {"gangleri": "A1", "har": "B2"}, SVC, spec, self.lines.append)
        return rc, seen

    def test_pass_grants_before_the_send_and_restores_after(self):
        rx, tx = Core("har", ack="off"), Core("gangleri")
        rc, seen = self.run_(rx, tx)
        self.assertEqual(rc, 0, self.lines)
        self.assertEqual(seen, {"fmt": "plain", "on": {"machine", "auto_qsl"}}, "granted and plain while the spec runs")
        self.assertEqual((rx.on, rx.machine, rx.ack, tx.fmt), (set(), False, "off", "pna1"))
        self.assertIn("PASS har: machine mode and auto-QSL grants off, read back; machine mode OFF and Acknowledge off "
                      "as before", self.lines)
        self.assertIn("PASS gangleri: its link format to har back to pna1", self.lines)

    def test_a_failed_spec_or_grant_still_restores(self):
        for kw in ({"spec_ok": False}, {"grant_fails": True}):
            self.lines.clear()
            rx, tx = Core("har"), Core("gangleri")
            rc, _ = self.run_(rx, tx, **kw)
            self.assertEqual(rc, 1, kw)
            self.assertEqual((rx.on, rx.machine, rx.ack, tx.fmt), (set(), False, "auto", "pna1"), kw)
            self.assertTrue(any(x.startswith("PASS har: machine mode and auto-QSL grants off") for x in self.lines), kw)

    def test_a_grant_that_will_not_go_off_fails_the_step(self):
        rx, tx = Core("har", stuck=("auto_qsl",)), Core("gangleri")
        rc, _ = self.run_(rx, tx)
        self.assertEqual(rc, 1)
        self.assertTrue(any(x.startswith("FAIL har: the standing grants and BBS settings not restored: auto-QSL still "
                                         "granted") for x in self.lines), self.lines)

    def test_a_table_without_the_modes_fails_before_any_grant(self):
        rx, tx = Core("har", modes=("ale",)), Core("gangleri")
        rc, seen = self.run_(rx, tx)
        self.assertEqual(rc, 1)
        self.assertEqual(seen, {})
        self.assertEqual(rx.asked, ["services_list"])

    def test_a_radio_head_runs_the_same_grant_walk(self):
        rx, tx = Core("har", fitted=False), Core("gangleri")
        rc, seen = self.run_(rx, tx)
        self.assertEqual(rc, 0, self.lines)
        self.assertEqual(seen, {"fmt": "plain", "on": {"machine", "auto_qsl"}})
        self.assertEqual(rx.on, set())

    def test_a_radio_head_grant_refusal_fails_the_direction(self):
        rx, tx = Core("har", fitted=False), Core("gangleri")
        rc, seen = self.run_(rx, tx, grant_fails=True)
        self.assertEqual(rc, 1, self.lines)
        self.assertEqual(seen, {})
        self.assertEqual(rx.on, set())
        self.assertIn("FAIL har: BBS-SETUP: RuntimeError: the question never opened", self.lines)

    def test_a_plain_format_already_is_left_as_it_is(self):
        rx, tx = Core("har"), Core("gangleri", fmt="plain")
        rc, _ = self.run_(rx, tx)
        self.assertEqual(rc, 0, self.lines)
        self.assertNotIn("link_format plain", tx.asked)


class Clock:
    """time for the step: sleep moves it on, nothing waits."""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Idle(unittest.TestCase):
    """Step 4b: both stations idle before the sender composes (choice 6, 2026-12-04: the grant released the far
    station's held receipts, and the sender's core, receiving them, wrote the send 16 s after it was queued)."""

    def setUp(self):
        self.clock = Clock()
        self.addCleanup(setattr, sl, "time", sl.time)
        sl.time = self.clock
        self.grant = sl.bbs_grant_walk
        self.addCleanup(setattr, sl, "bbs_grant_walk", self.grant)
        self.lines = []

    def run_(self, rx, tx):
        def fake_grant(io, drv, service):
            io.on |= {"machine", "auto_qsl"}
            return ["machine mode ON (y)"], ["F8"]
        sl.bbs_grant_walk = fake_grant
        seen = {}

        def spec(sender, receiver):
            seen["at"] = self.clock.t
            return ({"ok": True, "steps": [{"name": "s", "ok": True}]}, 0, "log")
        rc = sl.direction("gangleri", "har", {"gangleri": tx, "har": rx}, {"gangleri": "A1", "har": "B2"}, SVC, spec,
                          self.lines.append)
        return rc, seen

    def keyed_until(self, s):
        end = self.clock.t + s
        return lambda: {"keying": {"gale_key": "busy"}} if self.clock.t < end else {}

    def test_busy_why_reads_each_busy_state_and_none_on_an_idle_core(self):
        # Har's and Gangleri's cores, read idle on 2026-12-04 (Har holds a send written for a y that never came).
        har = {"modem_busy": False, "queued": 0, "sending": "", "written": 1, "acks_waiting": 0, "held": 0,
               "keying": {"controller": "answering", "gale_key": "none", "held": 0, "standing": [],
                          "standing_waiting": []}}
        self.assertEqual(sl.busy_why(har), [])
        self.assertEqual(sl.busy_why({"keying": {"controller": "answering", "gale_key": "answering"}}), [])
        self.assertEqual(sl.busy_why({"written": 1, "keying": {"standing": ["ale"]}}), [], "ale keys no written message")
        busy = {"modem_busy": True, "sending": "QQ9AAA-3", "queued": 2, "acks_waiting": 1, "written": 3,
                "keying": {"gale_key": "busy", "controller": "busy", "held": 1, "standing": ["machine", "ale"],
                           "standing_waiting": ["auto_qsl"], "answers_written": 4}}
        self.assertEqual(sl.busy_why(busy), [
            "gale-key busy (keyed)", "the station controller busy (keyed)", "the modem busy", "sending QQ9AAA-3",
            "1 y dialog held", "standing grants waiting: auto_qsl", "2 queued", "1 acks waiting",
            "4 ACK bursts written, keyed without a y under machine mode"])

    def test_the_held_acks_a_machine_grant_releases_are_busy_between_their_keys(self):
        # Har's core at step 4b, choice 6, 2026-12-04 11:07:43Z: the machine grant had handed its 10 held ACK
        # bursts to the station controller (SAP 14), which keyed one about every 4 s until 11:08:03. Between two
        # keys the controller reads answering and nothing is queued or sending: only keying.answers_written (ACK
        # bursts with no result yet, core docs/api.md) shows the backlog.
        har = {"modem_busy": False, "queued": 0, "sending": "", "written": 0, "acks_waiting": 0,
               "keying": {"controller": "answering", "gale_key": "none", "held": 0, "standing": ["machine", "auto_qsl"],
                          "standing_waiting": [], "answers_written": 7}}
        self.assertEqual(sl.busy_why(har), ["7 ACK bursts written, keyed without a y under machine mode"])
        har["keying"]["answers_written"] = 1
        self.assertEqual(sl.busy_why(har), ["1 ACK burst written, keyed without a y under machine mode"])
        har["keying"]["standing"] = ["auto_qsl", "ale"]
        self.assertEqual(sl.busy_why(har), [], "with no machine grant an ACK burst is never keyed: nothing to wait on")

    def test_an_operator_s_written_send_is_not_a_key_queue_under_any_grant(self):
        # Gangleri's core at step 4b, choice 6, 2026-12-04 11:08:45Z: a send the operator wrote whose y never came
        # (the compose of the direction before). A standing grant keys only what was written under that mode (core
        # key_automatic, store written_automatic); the operator's own stays written until his y, so the wait never
        # ended. status.written counts both, so it is not read.
        gangleri = {"modem_busy": False, "queued": 0, "sending": "", "written": 1, "acks_waiting": 0,
                    "keying": {"controller": "answering", "gale_key": "answering", "held": 0,
                               "standing": ["ale", "auto_qsl", "machine"], "standing_waiting": [],
                               "answers_written": 0}}
        self.assertEqual(sl.busy_why(gangleri), [])

    def test_the_sender_composes_only_once_the_released_acks_are_keyed(self):
        # The far core reads answering between keys; its ACK bursts go one a key, every 4 s.
        rx, tx = Core("har"), Core("gangleri")
        t0 = self.clock.t
        rx.busy = lambda: {"keying": {"answers_written": max(0, 3 - int((self.clock.t - t0) // 4))}}
        rc, seen = self.run_(rx, tx)
        self.assertEqual(rc, 0, self.lines)
        self.assertGreaterEqual(seen["at"] - t0, 12, "the spec ran only once har's ACK bursts were all keyed")
        self.assertIn("MEASURED both stations idle before gangleri composes: 12.0 s (waited on har: 3 ACK bursts "
                      "written, keyed without a y under machine mode)", self.lines)

    def test_the_sender_composes_only_once_the_far_core_is_no_longer_keyed(self):
        rx, tx = Core("har"), Core("gangleri")
        rx.busy = self.keyed_until(7)
        start = self.clock.t
        rc, seen = self.run_(rx, tx)
        self.assertEqual(rc, 0, self.lines)
        self.assertGreaterEqual(seen["at"] - start, 7, "the spec ran only once har was idle")
        self.assertIn("MEASURED both stations idle before gangleri composes: 7.0 s (waited on har: gale-key busy "
                      "(keyed))", self.lines)

    def test_idle_at_once_is_measured_at_zero(self):
        rc, seen = self.run_(Core("har"), Core("gangleri"))
        self.assertEqual(rc, 0, self.lines)
        self.assertIn("MEASURED both stations idle before gangleri composes: 0.0 s", self.lines)

    def test_a_station_busy_past_the_bound_fails_naming_it_and_still_restores(self):
        rx, tx = Core("har"), Core("gangleri")
        rx.busy = self.keyed_until(sl.IDLE_S + 60)
        tx.busy = lambda: {"acks_waiting": 0}
        rc, seen = self.run_(rx, tx)
        self.assertEqual(rc, 1)
        self.assertEqual(seen, {}, "no compose")
        self.assertIn(f"FAIL both stations idle before gangleri composes: not within {sl.IDLE_S} s: har still "
                      "gale-key busy (keyed)", self.lines)
        self.assertEqual((rx.on, tx.fmt), (set(), "pna1"), "the grants off and the format back")


def body(subject="STANDING STEP 465264", remarks="Station runs itself check"):
    """A GENADMIN body as the core holds a COMPOSE send (Gangleri's -11, read 2026-12-04, its calls made up)."""
    return ("VZCZC\r\r\nRR QQ9BBB DE QQ9AAA #0004 3381107\r\r\nFM QQ9AAA\r\r\nTO QQ9BBB\r\r\nBT\r\r\nUNCLAS\r\r\n"
            f"MSGID/GENADMIN/QQ9AAA/4//\r\r\nSUBJ/{subject}//\r\r\nGENTEXT/REMARKS/{remarks}//\r\r\nBT\r\r\n"
            "[DIGEST:64D7]\r\r\n\n\nNNNN")


class TestMessages(unittest.TestCase):
    """The step never leaves its own test message waiting to go (choice 6, 2026-12-04: Gangleri's -11 stayed written
    for a y that never came, and emcon_leg's idle wait reads any written row as busy)."""

    def setUp(self):
        self.cancel = sl.outbox_cancel_walk
        self.addCleanup(setattr, sl, "outbox_cancel_walk", self.cancel)
        self.grant = sl.bbs_grant_walk
        self.addCleanup(setattr, sl, "bbs_grant_walk", self.grant)
        self.walked = []

        def fake_cancel(io, drv, mid, final=("cancelled",)):   # the kiosk's x and y: the core cancels it
            self.walked.append((io.station, mid))
            next(m for m in io.rows if m["id"] == mid)["state"] = "cancelled"
            return f"{mid} cancelled from MSG-OUTBOX (x, y); the core reads cancelled", ["F5", "x", "y"]
        sl.outbox_cancel_walk = fake_cancel

        def fake_grant(io, drv, service):
            io.on |= {"machine", "auto_qsl"}
            return ["machine mode ON (y)"], ["F8"]
        sl.bbs_grant_walk = fake_grant
        self.lines = []

    def test_the_marker_is_both_lines_the_spec_composes_whole(self):
        src = open(os.path.join(ROOT, "apps", "gale-web", "e2e-roundtrip", "standing.ts"), encoding="utf-8").read()
        self.assertIn("`STANDING STEP ${Date.now() % 1_000_000}`", src, "standing.ts still composes this subject")
        self.assertIn("'Station runs itself check'", src, "standing.ts still composes these remarks")
        self.assertTrue(sl.is_test_message(body()))
        self.assertTrue(sl.is_test_message(body("STANDING STEP 7")))
        self.assertFalse(sl.is_test_message(body(remarks="Station runs itself check, from the operator")))
        self.assertFalse(sl.is_test_message(body("STANDING STEP 465264 AGAIN")))
        self.assertFalse(sl.is_test_message(body("STANDING STEP")))
        self.assertFalse(sl.is_test_message(body("ROUTINE", "STANDING STEP 1 Station runs itself check")))
        self.assertFalse(sl.is_test_message(""))
        self.assertFalse(sl.is_test_message(None))

    def test_a_failed_direction_cancels_its_own_message_through_the_kiosk(self):
        rx, tx = Core("har"), Core("gangleri")
        tx.rows = [{"id": "QQ9AAA-3", "state": "written", "body": body("ROUTINE", "an operator's own")}]

        def spec(sender, receiver):   # COMPOSE queued it, and the core wrote it after the screen gave up
            tx.rows.append({"id": "QQ9AAA-11", "state": "written", "body": body()})
            return ({"ok": False, "steps": [{"name": "s", "ok": False, "error": "no question came"}]}, 1, "log")
        rc = sl.direction("gangleri", "har", {"gangleri": tx, "har": rx}, {"gangleri": "A1", "har": "B2"}, SVC, spec,
                          self.lines.append)
        self.assertEqual(rc, 1)
        self.assertEqual(self.walked, [("gangleri", "QQ9AAA-11")])
        self.assertEqual([m["state"] for m in tx.rows], ["written", "cancelled"], "the operator's own row untouched")
        self.assertIn("PASS gangleri: this run's test message left waiting to go: QQ9AAA-11: QQ9AAA-11 cancelled from "
                      "MSG-OUTBOX (x, y); the core reads cancelled (pressed F5 x y)", self.lines)
        self.assertEqual(rx.on, set(), "the grants still off")

    def test_a_direction_cancels_only_the_message_it_composed(self):
        rx, tx = Core("har"), Core("gangleri")
        tx.rows = [{"id": "QQ9AAA-7", "state": "written", "body": body("STANDING STEP 12")}]

        def spec(sender, receiver):
            tx.rows.append({"id": "QQ9AAA-12", "state": "queued", "body": body("STANDING STEP 99")})
            return (None, 1, "log")
        sl.direction("gangleri", "har", {"gangleri": tx, "har": rx}, {"gangleri": "A1", "har": "B2"}, SVC, spec,
                     self.lines.append)
        self.assertEqual(self.walked, [("gangleri", "QQ9AAA-12")], "the row there before its compose is not this run's")

    def test_only_the_far_qsl_named_by_the_spec_is_cancelled_and_read_back(self):
        for initial in ("queued", "written", "sent", "sent, waiting for ack", "held", "unacked", "failed"):
            with self.subTest(initial=initial):
                self.check_qsl_cleanup(initial, "cancelled")

    def test_ack_during_cancel_also_settles_the_reply(self):
        self.check_qsl_cleanup("sent", "acked")

    def test_unconfirmed_cancel_fails_even_if_the_kiosk_accepted_y(self):
        with patch.object(sl, "GRANT_S", -1):
            self.check_qsl_cleanup("sent", "sent", expected_rc=1)

    def check_qsl_cleanup(self, initial, final, expected_rc=0):
        self.lines.clear()
        import agent_walk as aw

        rx, tx = Core("har"), Core("gangleri")
        events = []
        api = rx.api

        def read(req):
            reply = api(req)
            if req["cmd"] == "get":
                events.append((req["id"], reply["messages"][0]["state"]))
            elif req["cmd"] == "standing_off":
                events.append("revoke")
            return reply

        def spec(sender, receiver):
            tx.rows.append({"id": "sent", "state": "acked", "body": body()})
            rx.rows.extend([{"id": mid, "state": "written", "body": "QSL"} for mid in ("other", "reply")])
            rx.rows[1]["state"] = initial
            return {"ok": True, "id": "sent", "qsl": "reply", "steps": [{"name": "s", "ok": True}]}, 0, "log"

        def confirm(drv, press, question):
            self.assertEqual(question, sl.CANCEL_ASKS)
            rx.rows[1]["state"] = final

        sl.outbox_cancel_walk = self.cancel
        rx.api = read
        with patch.object(aw, "_walk", lambda drv, steps: (steps(lambda key: None), [])), \
                patch.object(aw, "_wait_screen"), patch.object(aw, "_select_where") as select, \
                patch.object(aw, "_answer_y", confirm):
            rc = sl.direction("gangleri", "har", {"gangleri": tx, "har": rx}, {"har": "B2"}, SVC, spec,
                              self.lines.append)
        self.assertEqual(rc, expected_rc)
        self.assertEqual([call.args[-1] for call in select.call_args_list], ["reply"])
        self.assertEqual(events[:2], [("reply", initial), ("reply", final)])
        self.assertEqual(events[2 if not expected_rc else 3], "revoke")
        self.assertTrue(any("auto-QSL reply" in line and initial in line and final in line for line in self.lines))
        self.assertEqual(rx.rows[0]["state"], "written")

    def test_a_passing_direction_with_a_settled_qsl_cancels_nothing(self):
        rx, tx = Core("har"), Core("gangleri")

        def spec(sender, receiver):
            tx.rows.append({"id": "QQ9AAA-13", "state": "acked", "body": body()})
            rx.rows.append({"id": "reply", "state": "acked", "body": "QSL"})
            return ({"ok": True, "qsl": "reply", "steps": [{"name": "s", "ok": True}]}, 0, "log")
        rc = sl.direction("gangleri", "har", {"gangleri": tx, "har": rx}, {"gangleri": "A1", "har": "B2"}, SVC, spec,
                          self.lines.append)
        self.assertEqual((rc, self.walked), (0, []))

    def test_a_cancel_that_fails_fails_the_direction_naming_the_id(self):
        rx, tx = Core("har"), Core("gangleri")

        def refuse(io, drv, mid):
            raise RuntimeError("the question never opened")
        sl.outbox_cancel_walk = refuse

        def spec(sender, receiver):
            tx.rows.append({"id": "QQ9AAA-14", "state": "written", "body": body()})
            return ({"ok": True, "steps": [{"name": "s", "ok": True}]}, 0, "log")
        rc = sl.direction("gangleri", "har", {"gangleri": tx, "har": rx}, {"gangleri": "A1", "har": "B2"}, SVC, spec,
                          self.lines.append)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: this run's test message left waiting to go: QQ9AAA-14: not cancelled: "
                      "RuntimeError: the question never opened", self.lines)

    def test_an_earlier_run_s_leftover_is_cancelled_before_any_grant_and_nothing_else_is_touched(self):
        g, h = Core("gangleri"), Core("har")
        g.rows = [{"id": "QQ9AAA-11", "state": "written", "body": body()},
                  {"id": "QQ9AAA-20", "state": "written", "body": body("ROUTINE", "an operator's own")}]
        h.rows = [{"id": "QQ9BBB-4", "state": "queued", "body": "STANDING STEP 5 Station runs itself check"}]
        seen = []
        direction = sl.direction
        self.addCleanup(setattr, sl, "direction", direction)

        def fake_direction(sender, receiver, ios, addrs, service, spec, out, watch=None):
            seen.append((sender, list(self.walked), sorted(g.on | h.on)))
            return 0
        sl.direction = fake_direction
        rc = sl.walk({"gangleri": g, "har": h}, {"gangleri": "A1", "har": "B2"}, SVC, "/nonexistent",
                     out=self.lines.append, web="/nonexistent")
        self.assertEqual(rc, 0, self.lines)
        self.assertEqual(seen[0], ("gangleri", [("gangleri", "QQ9AAA-11")], []), "cancelled before the first grant")
        self.assertEqual([m["state"] for m in g.rows], ["cancelled", "written"])
        self.assertEqual(h.rows[0]["state"], "queued", "a row without both lines whole is never touched")
        self.assertIn("PASS gangleri: an earlier run's test message left waiting to go: QQ9AAA-11: QQ9AAA-11 cancelled "
                      "from MSG-OUTBOX (x, y); the core reads cancelled (pressed F5 x y)", self.lines)

    def test_only_rows_waiting_to_go_are_leftovers(self):
        g = Core("gangleri")
        g.rows = [{"id": f"QQ9AAA-{i}", "state": st, "body": body()}
                  for i, st in enumerate(("queued", "written", "held", "sent", "acked", "cancelled", "failed"))]
        self.assertEqual(sl.test_rows_left(g), ["QQ9AAA-0", "QQ9AAA-1"])


class Kiosk:
    """BBS-SETUP on a far kiosk, as the walk drives and reads it (gale-web screens/bbs, confirm/controller.ts): F8, F10,
    b; Home and ArrowDown pick a row ([selected]); Enter flips machine mode (OFF at once while it is ON, direct.ts)
    or moves Acknowledge on; s asks one question, or puts the confirmer's refusal on the help line; y saves. A
    standing grant asked while gale-key keys is refused "busy: keyed" (tools/gale_key.py one()): `backlog` is how
    many such refusals a machine mode grant brings (the held receipts it releases, keyed one after another)."""
    ROWS = ("machine_mode", "accept", "ack")   # each row's key: bbs-row-<key>, its label bbs-field.<key>
    BUSY = "gale-key did not prepare the standing grant: the controller refused: busy: keyed"

    def __init__(self, core, backlog=0, refuse=None):
        self.core, self.backlog, self.refuse = core, backlog, refuse
        self.screen, self.layer, self.sel, self.note, self.question = "MAIN", "Operate", None, "", None
        self.busy, self.draft, self.keys, self.busy_refused = 0, {}, [], 0

    def held(self):
        return {"machine_mode": self.core.machine, "accept": "calls", "ack": self.core.ack}

    def do(self, req):
        if req["op"] == "keys":
            for k in req["keys"]:
                self.key(k)
            return {"ok": True}
        return {"text": self.text()}

    def refusal(self, refused, standing):
        """The confirmer's refusal on the help line (confirm.refused, its {refused} the act's entry)."""
        if self.refuse:
            self.note = (W("confirm.refused", {"refused": W(refused), "why": self.refuse}), "confirm.refused")
        elif standing and self.busy:
            self.busy -= 1
            self.busy_refused += 1
            self.note = (W("confirm.refused", {"refused": W(refused), "why": self.BUSY}), "confirm.refused")
        else:
            return False
        return True

    def key(self, k):
        self.keys.append(k)
        if self.question:
            q, self.question = self.question, None
            if k == "y":
                self.save(q[1])
            return
        self.note = ""
        if k == "F8":
            self.layer = "Operate" if self.layer == "Station setup" else "Station setup"
        elif k in ("F10", "Escape"):
            self.screen = "MAIN"
        elif k == "b" and self.screen == "MAIN" and self.layer == "Station setup":
            self.screen, self.sel, self.draft = "BBS-SETUP", None, self.held()
        elif self.screen != "BBS-SETUP":
            return
        elif k == "Home":
            self.sel = 0
        elif k == "ArrowDown":
            self.sel = min((self.sel or 0) + 1, len(self.ROWS) - 1)
        elif k == "Enter":
            key = self.ROWS[self.sel]
            if key == "machine_mode" and self.core.machine:
                self.core.machine = False
                self.core.on.discard("machine")
                self.draft = self.held()
            elif key == "machine_mode":
                self.draft["machine_mode"] = not self.draft["machine_mode"]
            elif key == "ack":
                self.draft["ack"] = "off" if self.draft["ack"] == "auto" else "auto"
        elif k == "s":
            ch = {x: v for x, v in self.draft.items() if v != self.held()[x]}
            if not ch:
                self.note = (W("bbs-acts.nothing-changed"), "bbs-acts.nothing-changed")
            elif ch.get("machine_mode") is True:
                if not self.refusal("bbs-acts.mm-refused", True):
                    self.question = ("bbs-acts.mm-question", ch)
            elif not self.refusal("bbs-acts.save-refused", ch.get("ack") == "auto"):
                self.question = ("bbs-acts.save-question", ch)

    def save(self, ch):
        if ch.get("machine_mode") is True:
            self.core.machine = True
            self.core.on.add("machine")
            self.busy = self.backlog
        if "ack" in ch:
            self.core.ack = ch["ack"]
            if ch["ack"] == "auto":
                self.core.on.add("auto_qsl")
        self.draft = self.held()

    def mark(self, key):
        return W("bbs-setup.changed-mark") if self.draft[key] != self.held()[key] else ""

    def value(self, key):
        """The value cell's entry (fields.ts valueTag), or None for a row whose value names none."""
        v = self.draft[key]
        if key == "machine_mode":
            return "bbs-value.on" if v else "bbs-value.off"
        return {"auto": "bbs-field.ack.auto", "off": "bbs-field.ack.off"}.get(v) if key == "ack" else None

    def text(self):
        """The screen drawn from the sheet, with its tags (BbsSetup.tsx, ConfirmPanel.tsx, frame/parts.tsx)."""
        import agent_walk as aw
        layer = "layer.operate" if self.layer == "Operate" else "layer.station"
        els = [{"tid": "screen-id", "text": self.screen}, {"tid": "layer", "id": layer, "text": W(layer)}]
        body = [self.screen, W(layer)]
        if self.screen == "MAIN":
            body.append("Send a message")
        else:
            line = standing_line(self.core.on)
            body += [W("bbs-title"), line]
            els.append({"tid": "bbs-standing", "id": "bbs-standing", "text": line})
            for n, key in enumerate(self.ROWS):
                tag = self.value(key)
                shown = W(tag) if tag else str(self.draft[key])
                label = W(f"bbs-field.{key}") if key != "accept" else "Accept from"
                body.append(f"{label}\t\t{shown}")
                row = f"bbs-row-{key}"
                els += [{"tid": row, "row": row, "sel": self.sel == n, "text": body[-1]},
                        {"tid": "bbs-field-changed", "row": row, "text": self.mark(key)},
                        {"tid": "bbs-field-label", "in": row, "row": row, "sel": self.sel == n, "text": label},
                        {"tid": f"bbs-val-{key}", "id": tag or "", "in": row, "row": row, "sel": self.sel == n, "text": shown}]
            if self.question:
                q = W(self.question[0])
                body += [q, "Y Yes", "N No (default)"]
                els += [{"tid": "confirm-question", "id": self.question[0], "in": "confirm", "text": q},
                        {"tid": "confirm-no", "in": "confirm", "text": "N No (default)"}]
            if self.sel is not None:
                body += ["[selected]", "  " + body[4 + self.sel].replace("\t\t", " ")]
        if self.note and not self.question:
            body.append(self.note[0])
            els.append({"tid": "help-line", "id": self.note[1], "text": self.note[0]})
        return "\n".join(body) + "\n" + aw.tags_text(els)


def standing_line(on):
    """BBS-SETUP's standing grants line (bbs-standing: its words, then standingByServiceText's)."""
    names = ", ".join(W("keying.grant", {"mode": W(f"mode.{m}"), "service": SVC}) for m in ("machine", "auto_qsl") if m in on)
    return W("bbs-standing") + (names or W("keying.none"))


class GrantWalk(unittest.TestCase):
    """bbs_grant_walk() on a fake BBS-SETUP: the keys, the questions, and what the screen says when s asks nothing."""

    def setUp(self):
        import agent_walk as aw
        self.aw = aw
        for mod, name, value in ((aw, "ARM_S", 0), (aw, "ALE_STEP_S", 1), (sl, "BUSY_PAUSE_S", 0)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, value)

    def test_the_station_s_settings_grant_both_modes(self):
        core = Core("gangleri", ack="off")
        done, _keys = sl.bbs_grant_walk(core, Kiosk(core), SVC)
        self.assertEqual(done[:2], ["machine mode ON (y)", "Acknowledge auto QSL (y)"])
        self.assertEqual((core.on, core.machine, core.ack), ({"machine", "auto_qsl"}, True, "auto"))

    def test_each_save_waits_for_the_row_to_lose_its_change_mark(self):
        class SlowKiosk(Kiosk):
            pending = None

            def save(self, ch):
                super().save(ch)
                self.pending = next(iter(ch))
                self.reads = 0

            def mark(self, key):
                if key == self.pending:
                    self.reads += 1
                    if self.reads == 1:  # the draft already shows the saved value
                        return W("bbs-setup.changed-mark")
                    self.pending = None
                    cleared.append((key, self.draft[key]))
                return super().mark(key)

            def key(self, k):
                if self.pending:
                    raise AssertionError(f"{k} before {self.pending} cleared")
                super().key(k)

        cleared = []
        core = Core("gangleri", ack="auto")
        sl.bbs_grant_walk(core, SlowKiosk(core), SVC)
        self.assertEqual(cleared, [("machine_mode", True), ("ack", "off"), ("ack", "auto")])

    def test_a_grant_that_sets_the_radio_keying_is_asked_again_once_gale_key_is_free(self):
        """Gangleri (choice 6, 2026-12-04 01:45Z): Acknowledge read auto with no grant; machine mode's grant released
        ten held receipts that keyed 01:45:22 to 01:45:50, and the auto-QSL save, asked meanwhile, was refused
        "busy: keyed" before "Save them?" opened. The walk waited 60 s for it and failed."""
        core = Core("gangleri", ack="auto")
        kiosk = Kiosk(core, backlog=3)
        done, _keys = sl.bbs_grant_walk(core, kiosk, SVC)
        self.assertEqual(kiosk.busy_refused, 3)
        self.assertEqual(done[:3], ["machine mode ON (y)", "Acknowledge was auto QSL with no grant: saved off first",
                                    "Acknowledge auto QSL (y), s asked again after gale-key answered busy: keyed 3 "
                                    "times"])
        self.assertEqual((core.on, core.machine, core.ack), ({"machine", "auto_qsl"}, True, "auto"))

    def test_a_refusal_that_is_not_busy_fails_at_once_with_the_screen_s_words(self):
        core = Core("har")
        why = "gale-key did not prepare the standing grant: the controller refused: mode is a standing mode or all"
        kiosk = Kiosk(core, refuse=why)
        with self.assertRaises(self.aw.DriverError) as e:
            sl.bbs_grant_walk(core, kiosk, SVC)
        self.assertEqual(str(e.exception), f'har: s asked no "{W("bbs-acts.mm-question")}": the screen says: '
                                           f'{W("bbs-acts.mm-refused")}: {why}')
        self.assertEqual(kiosk.keys.count("s"), 1, "asked once")
        self.assertEqual(core.on, set())


if __name__ == "__main__":
    unittest.main()


class LinkQuality(unittest.TestCase):
    """report(): a wait for the far station's decode, or its QSL's, that the stations' records show is link quality (#190)
    is logged and passes; every other failure fails."""

    class Watch:
        def __init__(self, line):
            self.line, self.asked = line, []

        def judge(self, what, expected=1, **kw):
            self.asked.append((what, expected))
            return self.line

    MISS = ("LINK QUALITY (to test on air, #190): gangleri to har: the message did not reach the far core: gangleri keyed "
            "(gale-key's last key timestamp rose 5 to 6); har: its 110A decoder logged burst 4 (600 bps) synced and delivered no bytes")

    def steps(self, bad, error="har: the core has the message in: not within 60000 ms"):
        names = [sl.HEARD_STEP, "the far core keys its own QSL for it under its auto-QSL grant", sl.RECEIPT_STEP]
        return {"ok": False, "steps": [{"name": n, "ok": n != bad, **({"error": error} if n == bad else {})} for n in names]}

    def report(self, result, code=1, line=None, watches=True):
        lines = []
        w = (self.Watch(line), self.Watch(line)) if watches else None
        rc = sl.report(result, code, "log", "gangleri", "har", lines.append, w)
        return rc, lines, w

    def test_the_message_that_did_not_arrive_with_evidence_passes_as_link_quality(self):
        rc, lines, w = self.report(self.steps(sl.HEARD_STEP), line=self.MISS)
        self.assertEqual(rc, 0, lines)
        self.assertIn(self.MISS, lines)
        self.assertFalse(any(x.startswith("FAIL") for x in lines), lines)
        self.assertEqual(w[0].asked, [("the message did not reach the far core", 1)])
        self.assertEqual(w[1].asked, [])

    def test_the_receipt_asks_the_far_station_to_sender_watch(self):
        rc, lines, w = self.report(self.steps(sl.RECEIPT_STEP), line=self.MISS)
        self.assertEqual(rc, 0, lines)
        self.assertEqual((w[0].asked, len(w[1].asked)), ([], 1))

    def test_without_evidence_or_watch_the_miss_fails(self):
        for kw in ({"line": None}, {"watches": False}):
            rc, lines, _ = self.report(self.steps(sl.HEARD_STEP), **kw)
            self.assertEqual(rc, 1, lines)
            self.assertTrue(any(x.startswith("FAIL gangleri to har: the far core has it in") for x in lines), lines)

    def test_a_step_that_is_not_an_air_wait_fails_even_with_evidence(self):
        qsl = "the far core keys its own QSL for it under its auto-QSL grant"
        for result in (self.steps(qsl), self.steps(sl.HEARD_STEP, error="har: the core has no row")):
            rc, lines, w = self.report(result, line=self.MISS)
            self.assertEqual(rc, 1, lines)
            self.assertNotIn(self.MISS, lines)
            self.assertEqual(w[0].asked + w[1].asked, [])
