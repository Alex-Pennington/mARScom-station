"""tools/standing_leg.py: stage 5's station step, its verdicts, and its restore on every path.

  python3 -I tests/test_standing_leg.py

No station: what is read without a core (the verdicts, the marker of the step's own test message, the link quality read). Walks on a real core are judged by a run.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import standing_leg as sl  # noqa: E402
import gale_sheet  # noqa: E402

W = gale_sheet.words   # the stand-in kiosk draws the default profile's words, as a kiosk does

SVC = "amateur"


class Verdicts(unittest.TestCase):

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
        screens/bbs/fields.ts valueTag), whatever words the sheet draws for it."""
        import gale_sheet
        self.assertEqual((sl.ACK_AUTO, sl.ACK_OFF), ("bbs-field.ack.auto", "bbs-field.ack.off"))
        self.assertEqual(gale_sheet.words("bbs-field.ack.off", profile="new"), "OFF")

    def test_the_step_lines(self):
        self.assertEqual([sl.step_line(x) for x in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


class Idle(unittest.TestCase):
    """Step 4b: both stations idle before the sender composes (choice 6, 2026-12-04: the grant released the far
    station's held receipts, and the sender's core, receiving them, wrote the send 16 s after it was queued)."""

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


def body(subject="STANDING STEP 465264", remarks="Station runs itself check"):
    """A GENADMIN body as the core holds a COMPOSE send (Gangleri's -11, read 2026-12-04, its calls made up)."""
    return ("VZCZC\r\r\nRR QQ9BBB DE QQ9AAA #0004 3381107\r\r\nFM QQ9AAA\r\r\nTO QQ9BBB\r\r\nBT\r\r\nUNCLAS\r\r\n"
            f"MSGID/GENADMIN/QQ9AAA/4//\r\r\nSUBJ/{subject}//\r\r\nGENTEXT/REMARKS/{remarks}//\r\r\nBT\r\r\n"
            "[DIGEST:64D7]\r\r\n\n\nNNNN")


def free_body(subject="STANDING STEP 465264", remarks="STATION RUNS ITSELF CHECK"):
    """A free text body in the amateur service's ACP 127 plaindress, as the core makes it (its calls made up)."""
    return ("VZCZC     UU\r\r\nRR QQ9BBB\r\r\nDE QQ9AAA #0004 3261200\r\r\nZNR UUUUU\r\r\nR 221200Z NOV 2026\r\r\n"
            f"FM QQ9AAA\r\r\nTO QQ9BBB\r\r\nBT\r\r\nUNCLAS\r\r\n{subject}\r\r\n{remarks}\r\r\nBT\r\r\n"
            "[DIGEST:BEC109ECF2523E5B3B4418127D5D7808]\r\r\n\n\n\nNNNN")


class TestMessages(unittest.TestCase):
    """The step never leaves its own test message waiting to go (choice 6, 2026-12-04: Gangleri's -11 stayed written
    for a y that never came, and emcon_leg's idle wait reads any written row as busy)."""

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

    def test_the_marker_in_free_text_is_both_whole_lines_one_after_the_other(self):
        self.assertTrue(sl.is_test_message(free_body()))
        self.assertTrue(sl.is_test_message(free_body("STANDING STEP 7")))
        for near in (free_body(remarks="STATION RUNS ITSELF CHECK, FROM THE OPERATOR"),
                     free_body(remarks="Station runs itself check"),
                     free_body("STANDING STEP 465264 AGAIN"),
                     free_body("STANDING STEP"),
                     free_body("STANDING STEP 1234567"),
                     free_body("ROUTINE", "STATION RUNS ITSELF CHECK"),
                     free_body("STANDING STEP 1", "ROUTINE"),
                     free_body("STANDING STEP 1 STATION RUNS ITSELF CHECK", "ROUTINE"),
                     free_body(remarks="ROUTINE\r\r\nSTATION RUNS ITSELF CHECK"),
                     free_body("STATION RUNS ITSELF CHECK", "STANDING STEP 1"),
                     # A line of one form with a line of the other is neither.
                     free_body("SUBJ/STANDING STEP 1//", "STATION RUNS ITSELF CHECK"),
                     free_body("STANDING STEP 1", "GENTEXT/REMARKS/Station runs itself check//")):
            self.assertFalse(sl.is_test_message(near), near)


def standing_line(on):
    """BBS-SETUP's standing grants line (bbs-standing: its words, then standingByServiceText's)."""
    names = ", ".join(W("keying.grant", {"mode": W(f"mode.{m}"), "service": SVC}) for m in ("machine", "auto_qsl") if m in on)
    return W("bbs-standing") + (names or W("keying.none"))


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
