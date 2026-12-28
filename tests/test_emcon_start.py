#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/emcon_start.py against a core with the two-step release of appliance/docs/api.md. Synthetic values only."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import emcon_start as es  # noqa: E402

START = 1_000 * 10**9


class Core:
    """The emcon and status calls; every start is in EMCON."""
    station = "gangleri"

    def __init__(self, cause="restart", waiting=2, modes=("machine",)):
        self.emcon, self.cause = bool(cause), cause
        self.sent, self.waiting, self.modes = 5, waiting, list(modes)
        self.n, self.change, self.reqs, self.grants = 0, 0, [], []
        self.one_step = self.leak = False

    def ask_again(self, **extra):
        self.n += 1
        return dict({"ok": True, "emcon": True, "emcon_cause": self.cause, "released": False, "prepare_id": f"p{self.n}",
                     "confirm": {"waiting": self.waiting, "queued": self.waiting, "written": 0, "answers": 0, "timed": 0,
                                 "automatic": [{"mode": m, "source": "setting", "service": ""} for m in self.modes]}},
                    **extra)

    def api(self, req):
        self.reqs.append(req)
        if req["cmd"] == "status":
            if self.leak:
                self.sent, self.waiting = self.sent + 1, self.waiting - 1
            return {"ok": True, "emcon": self.emcon, "emcon_cause": self.cause, "sent": self.sent, "queued": self.waiting,
                    "written": 0, "sending": "", "keying": {"grants": self.grants, "standing": []}}
        assert req["cmd"] == "emcon" and req["on"] == "N"
        if not self.emcon or self.one_step:
            self.emcon, self.cause = False, ""
            return {"ok": True, "emcon": False, "emcon_cause": ""}
        if req.get("confirm") != "Y":
            return self.ask_again()
        if self.change or req.get("prepare_id") != f"p{self.n}":
            self.change -= 1
            self.waiting += 1
            return self.ask_again(changed=True)
        self.emcon, self.cause = False, ""
        return {"ok": True, "emcon": False, "emcon_cause": ""}

    def f11_y(self):
        r = self.api({"cmd": "emcon", "on": "N"})
        self.api({"cmd": "emcon", "on": "N", "prepare_id": r["prepare_id"], "confirm": "Y"})
        return "F11, y"


def rec(**kw):
    return dict({"core_start_ns": START, "fitted": True, "ok": True, "keyed": False, "last_key_ns": START - 1,
                 "grants": []}, **kw)


def go(core, r=None, since=999, walk=None):
    lines, t = [], [0.0]

    def sleep(s):
        t[0] += s
    rc = es.ready(core, lambda: r if r is not None else rec(), walk or core.f11_y, since, lines.append, sleep,
                  lambda: t[0])
    return rc, "\n".join(lines)


class Release(unittest.TestCase):
    def test_two_calls_and_the_log_names_the_count_and_the_modes(self):
        c, log = Core(), []
        es.release(c.api, log.append, "A")
        self.assertFalse(c.emcon)
        self.assertEqual([r.get("confirm") for r in c.reqs], [None, "Y"])
        self.assertIn("2 message(s) wait", log[0])
        self.assertIn("machine", log[0])

    def test_changed_facts_are_logged_and_accepted_again(self):
        c, log = Core(), []
        c.change = 1
        es.release(c.api, log.append, "A")
        self.assertFalse(c.emcon)
        self.assertIn("3 message(s) wait", log[1])

    def test_facts_that_never_settle_are_not_released(self):
        c = Core()
        c.change = 99
        with self.assertRaises(es.NotReleased):
            es.release(c.api, lambda _s: None, "A")
        self.assertTrue(c.emcon)

    def test_a_question_without_its_facts_gets_no_y(self):
        for reply in ({"ok": True, "emcon": True, "prepare_id": "p"}, {"ok": True, "emcon": True}, {"ok": False}):
            asked = []
            with self.assertRaises(es.NotReleased):
                es.release(lambda r, a=asked, x=reply: a.append(r) or x, lambda _s: None, "A")
            self.assertEqual(len(asked), 1)


class AfterRestart(unittest.TestCase):
    def test_on_after_the_restart_then_released_on_the_screen(self):
        c = Core()
        rc, said = go(c)
        self.assertEqual((rc, c.emcon), (0, False), said)
        for w in ("EMCON is on after the restart", "2 message(s) wait", "EMCON READY gangleri"):
            self.assertIn(w, said)

    def test_a_radio_head_is_proved_by_the_core_s_counts(self):
        rc, said = go(Core(), rec(fitted=False))
        self.assertEqual(rc, 0, said)
        self.assertIn("radio head", said)

    def test_what_breaks_the_rule_fails_and_releases_nothing(self):
        for name, r in (("key", rec(last_key_ns=START)), ("keyed", rec(keyed=True)), ("grant", rec(grants=[{"mode": "ale"}])),
                        ("no gale-key", rec(ok=False))):
            c = Core()
            rc, said = go(c, r)
            self.assertEqual((rc, c.emcon), (1, True), name + said)
        c = Core()
        c.leak = True
        self.assertEqual(go(c)[0], 1)
        self.assertTrue(c.emcon)
        c = Core()
        c.grants = [{"service": "amateur", "mode": "ale"}]
        self.assertEqual(go(c)[0], 1)
        c = Core()
        c.cause = ""      # a core that does not say why
        self.assertEqual(go(c)[0], 1)

    def test_a_core_that_releases_with_one_call_fails(self):
        c = Core()
        c.one_step = True
        rc, said = go(c)
        self.assertEqual(rc, 1)
        self.assertIn("did not ask", said)

    def test_off_is_accepted_only_from_a_core_older_than_the_run(self):
        self.assertEqual(go(Core(cause=""), since=1001)[0], 0)
        rc, said = go(Core(cause=""), since=1000)
        self.assertEqual(rc, 1)
        self.assertNotIn("READY", said)

    def test_the_operator_s_emcon_is_not_released(self):
        c = Core(cause="operator")
        with self.assertRaises(es.Refused):
            go(c)
        self.assertTrue(c.emcon)

    def test_a_walk_that_does_not_release_fails(self):
        self.assertEqual(go(Core(), walk=lambda: "nothing")[0], 1)


class End(unittest.TestCase):
    def end(self, core, own):
        lines = []
        return es.end(core.api, own, lines.append), lines[0]

    def test_each_state_at_the_end_of_a_run(self):
        for cause, own, rc, word, on in (("", True, 0, "EMCON OFF", False), ("restart", False, 0, "EMCON ON", True),
                                         ("restart", True, 1, "started again", True), ("operator", False, 0, "left on", True),
                                         ("operator", True, 0, "EMCON OFF", False)):
            c = Core(cause=cause)
            got, line = self.end(c, own)
            self.assertEqual((got, c.emcon), (rc, on), (cause, own, line))
            self.assertIn(word, line)


if __name__ == "__main__":
    unittest.main()
