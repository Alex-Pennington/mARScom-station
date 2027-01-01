#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The station controller's part of a 2G call that goes on to the next channel (mARScom-link#29): the list before the
operator's y, the claim that carries it, and no key for a frame that waits when the round is stopped.

  python3 -I tests/test_ale_round_claim.py

Run in the assembled station tree: tools/ale_ctl.py comes from mARScom-link. No radio; every label, address and dial
is made up."""
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_gale_rx as g  # noqa: E402

gale_rx, SVC_A = g.gale_rx, g.SVC_A
READY = gale_rx.ale_ctl is not None and hasattr(gale_rx.ale_ctl.Manager, "round_begin")
NO_LINK = "tools/ale_ctl.py has no round: the link part of mARScom-link#29 is not in this tree"
STOPPED = "the operator stopped the call"


class Waits(unittest.TestCase):
    """A frame ordered under a round's claim that waits for the tuner, gale-key or the Pi when the round is stopped."""

    def runner(self, stop=None, frames=None):
        r = types.SimpleNamespace(done=[], lock=threading.Lock(), sends={}, conf={}, gk_socket=lambda: "gk",
                                  log=lambda *a, **k: None, emcon_ended=frozenset(), metadata=None)
        r.stop_why = stop
        r.ale = types.SimpleNamespace(frames=frames or {"7": {"claim": "C-1", "state": "calling"}},
                                      round_stopped=lambda cid: r.stop_why if cid == "C-1" else None)
        for name in ("emcon_ended_why", "round_stopped", "round_order_stopped", "round_frame_stopped"):
            setattr(r, name, types.MethodType(getattr(gale_rx.Runner, name), r))
        return r

    def order(self, r, n="7", cid="C-1", while_waiting=None):
        sent = []
        req = {"cmd": "key", "claim": cid, "service": SVC_A, "channel": "N1"}

        def before(tuner):
            if while_waiting:
                while_waiting()
            return None
        with unittest.mock.patch.object(gale_rx, "ask_socket", lambda path, q, t: (sent.append(q), (True, {"ok": True}, None))[1]), \
                unittest.mock.patch.object(gale_rx.TunerKey, "before", before), \
                unittest.mock.patch.object(gale_rx, "tuner_socket_path", lambda conf: None):
            gale_rx.Runner.ask_thread(r, "ale", n, req, 1)
        self.assertEqual(len(r.done), 1)
        return sent, r.done[0][3]

    def test_a_running_round_keys(self):
        self.assertEqual(len(self.order(self.runner())[0]), 1)

    def test_a_stop_while_the_order_waits_for_the_tuner_keys_nothing(self):
        r = self.runner()
        sent, rep = self.order(r, while_waiting=lambda: setattr(r, "stop_why", STOPPED))
        self.assertEqual(sent, [])
        self.assertEqual((rep["keyed"], rep["reason"]), (False, STOPPED))

    def test_emcon_while_the_order_waits_for_the_tuner_keys_nothing(self):
        r = self.runner()
        sent, rep = self.order(r, while_waiting=lambda: setattr(r, "emcon_ended", frozenset({"C-1"})))
        self.assertEqual((sent, rep["keyed"], rep["reason"]), ([], False, gale_rx.EMCON_ON_WHY))

    def test_the_twas_and_a_claim_without_a_round_are_not_held_back(self):
        r = self.runner(STOPPED, {"7": {"claim": "C-1", "state": "terminating"}})
        self.assertEqual(len(self.order(r)[0]), 1)
        r = self.runner(STOPPED, {"8": {"claim": "C-2", "state": "calling"}})
        self.assertEqual(len(self.order(r, "8", "C-2")[0]), 1)

    def test_a_link_control_without_rounds_is_as_before(self):
        r = self.runner(STOPPED)
        del r.ale.round_stopped
        self.assertEqual(len(self.order(r)[0]), 1)

    def test_gale_keys_last_question_names_no_claim_after_a_stop(self):
        r = self.runner()
        r.unit, r.cat_radio, r.cat_stopped = lambda: False, lambda: "ft897d", False
        r.cat = types.SimpleNamespace(read=lambda: (g.NET_HZ, "DIG"))
        r.claims, r.at = {"ft897d": {"claim": "C-1"}}, {"channel": "N1", "service": SVC_A}
        ask = lambda: gale_rx.Runner.req_radio(r, {"cmd": "radio"})["claim"]  # noqa: E731
        self.assertEqual(ask(), "C-1")
        r.stop_why = STOPPED
        self.assertIsNone(ask())
        r.ale.frames["7"]["state"] = "terminating"
        self.assertEqual(ask(), "C-1")
        r.ale.frames.clear()
        self.assertEqual(ask(), "C-1", "nothing is held: the claim is still named")


class RadioHead(g.UnitAleGrant):
    """The same on a radio head, where draws-send keys: the go file of a round's frame."""

    def setUp(self):
        super().setUp()
        self.stop_why, self.sent, self.hold = None, [], threading.Event()
        self.hold.set()
        outer = self

        class Drv(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False):
                outer.sent.append({"go": go, "there": bool(go) and os.path.exists(go), "ale_answer": ale_answer,
                                   "go_wait": go_wait})
                outer.hold.wait(5)
                if go and not os.path.exists(go):  # draws-send: the Pi's go? answered stop
                    return gale_rx.radio_head.Outcome(False, 4, "no go before PTT on")
                return gale_rx.radio_head.Outcome(True, 0, "")

            def hold_refusal(self):
                return None

            def hold_check(self):
                return None
        self.r.cat = Drv()
        self.r.ale.round_stopped = lambda cid: self.stop_why if cid == "C-1" else None
        self.c = dict(self.call_claim(), claim="C-1", round={"channels": ["N1", "A"]})
        self.r.claim_by_id = lambda cid: self.c if cid == "C-1" else None
        for name in ("round_stopped", "round_order_stopped", "round_go_sweep", "round_go_drop", "emcon_ended_why"):
            setattr(self.r, name, types.MethodType(getattr(gale_rx.Runner, name), self.r))

    def start(self, state="calling", claim=None):
        f = self.frame()
        self.r.ale.frames = {7: {"state": state, "claim": "C-1"}}
        self.call("unit_ale_order", 7, claim or self.c, self.call_order(f) | {"claim": "C-1", "channel": "N1"})
        return f

    def finish(self):
        end = time.monotonic() + 5
        while not self.r.done and time.monotonic() < end:
            time.sleep(0.01)
        return self.r.done[0][3]

    def test_a_round_frame_has_a_go_file_and_its_end_removes_it(self):
        f = self.start()
        self.assertTrue(self.finish().keyed)
        self.assertEqual(self.sent, [{"go": f + ".go", "there": True, "ale_answer": True, "go_wait": False}])
        self.call("round_go_drop", 7)
        self.assertFalse(os.path.exists(f + ".go"))

    def test_a_stop_while_the_copy_runs_removes_the_go_file(self):
        for how in ("stop", "claim gone"):
            with self.subTest(how=how):
                self.r.done, self.stop_why = [], None
                self.hold.clear()
                f = self.start()
                if how == "stop":
                    self.stop_why = STOPPED
                else:
                    self.r.claim_by_id = lambda cid: None
                self.call("round_go_sweep")
                self.assertFalse(os.path.exists(f + ".go"))
                self.hold.set()
                self.assertIs(self.finish().keyed, False)

    # draws-send as the radio head's order runs it: one process, its question just before PTT on (go?), the burst.
    FAKE_SEND = """#!/bin/sh
D="$FAKE_DIR"; until [ -e "$D/ask" ]; do sleep 0.02; done
[ -z "$DRAWS_SEND_GO" ] || [ -e "$DRAWS_SEND_GO" ] || { echo stop > "$D/said"; exit 4; }
echo keyed > "$D/said"; until [ -e "$D/end" ]; do sleep 0.02; done
echo full > "$D/said"; exit 0
"""

    def real_send(self):
        """The real DrawsUnit.send over a fake draws-send. Returns touch(name) and said()."""
        d = tempfile.mkdtemp(dir=self.d)
        g.write(os.path.join(d, "draws-send"), self.FAKE_SEND, 0o755)
        drv = self.r.cat
        drv.send_bin = os.path.join(d, "draws-send")
        drv.child_env = lambda dry=False: dict(os.environ, FAKE_DIR=d)
        drv.send = types.MethodType(gale_rx.radio_head.DrawsUnit.send, drv)
        self.addCleanup(lambda: [g.write(os.path.join(d, n), "") for n in ("ask", "end")])

        def said(want=None):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                try:
                    got = pathlib.Path(d, "said").read_text().strip()
                    if got and want in (None, got):
                        return got
                except OSError:
                    pass
                time.sleep(0.01)
            return None
        return (lambda name: g.write(os.path.join(d, name), "")), said

    def stop_now(self, how):
        if how == "stop":
            self.stop_why = STOPPED
            self.call("round_go_sweep")
            return
        # EMCON as the controller's loop ends a call at it (emcon_end_link), with ale_ctl's round_stopped seeing it
        self.r.emcon_ended = frozenset()
        self.r.ale.round_stopped = lambda cid: gale_rx.EMCON_ON_WHY if cid in self.r.emcon_ended else None
        self.r.ale.release = lambda c, why: False
        self.r.ale.note = lambda *a: None
        self.call("emcon_end_link", self.c)

    def test_a_stop_before_the_pi_asks_go_keys_nothing(self):
        for how in ("stop", "emcon"):
            with self.subTest(how=how):
                self.r.done, self.stop_why, self.c["ale"] = [], None, "linking"
                touch, said = self.real_send()
                self.start()
                self.stop_now(how)
                touch("ask")
                self.assertEqual(said(), "stop")
                out = self.finish()
                self.assertEqual((out.keyed, out.code), (False, 4))
                self.r.emcon_ended = frozenset()

    def test_a_stop_after_go_does_not_touch_the_frame_on_the_air(self):
        """What it does today, stated here and not changed (mARScom-station#178)."""
        for how in ("stop", "emcon"):
            with self.subTest(how=how):
                self.r.done, self.stop_why, self.c["ale"] = [], None, "linking"
                touch, said = self.real_send()
                self.start()
                touch("ask")
                self.assertEqual(said("keyed"), "keyed")
                self.stop_now(how)
                time.sleep(0.3)
                self.assertEqual((said(), self.r.done), ("keyed", []), "the burst goes on")
                touch("end")
                self.assertEqual(said("full"), "full")
                self.assertIs(self.finish().keyed, True)
                self.r.emcon_ended = frozenset()

    def test_a_stop_before_the_order_sends_nothing(self):
        self.stop_why = STOPPED
        self.start()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.done_calls[0][1]["reason"], STOPPED)

    def test_no_go_file_without_a_round_and_for_the_twas(self):
        self.start(claim={k: v for k, v in self.c.items() if k != "round"})
        self.finish()
        self.r.done = []
        self.stop_why = STOPPED
        self.start(state="terminating")
        self.finish()
        self.assertEqual([x["go"] for x in self.sent], [None, None])


@unittest.skipUnless(READY, NO_LINK)
class AleRound(g.AleLinkBase):
    """The controller itself, a fake ale-link and a fake gale-key: list, claim, round."""

    def setUp(self):
        super().setUp()
        # LINK n gets no answer until the call number of FAKE_ALE_ANSWER
        src = g.FAKE_ALE_LINK.replace('elif mode == "noanswer":',
                                      'elif mode == "noanswer" or calls[0] < int(os.environ.get("FAKE_ALE_ANSWER", "1")):')
        src = src.replace('    if w[0] == "LINK":\n', '    if w[0] == "LINK":\n        calls[0] += 1\n')
        src = src.replace("def note(d):", "calls = [0]\ndef note(d):", 1)
        g.write(self.fake, "#!" + sys.executable + "\n" + src, 0o755)
        self.station = os.path.join(self.d, "station")
        g.write(os.path.join(self.station, "plans", "a.plan"),
                f"service {SVC_A}\nrate 8000000\nbw_khz 7000\ndwell 1.0\nscan_rate 2\n"
                f"window {g.NET2_HZ + 50000} {g.NET2_HZ} {g.NET2_HZ + 1000} {g.NET_HZ}\nchan {g.NET2_HZ} A {SVC_A}\n"
                f"chan {g.NET2_HZ + 1000} B {SVC_A}\nchan {g.NET_HZ} N1 {SVC_A}\n")
        t = json.loads(pathlib.Path(self.services, SVC_A + ".json").read_text())
        t["receive"]["scan_plan"] = "plans/a.plan"
        self.ale_table(t)
        self.emcon = False
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        self.addCleanup(srv.close)

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                    with c:
                        c.recv(4096)
                        c.sendall(json.dumps({"ok": True, "emcon": self.emcon}).encode() + b"\n")
                except OSError:
                    return
        threading.Thread(target=serve, daemon=True).start()
        with open(self.host_conf, "a", encoding="utf-8") as f:
            f.write(f"core-api = 127.0.0.1:{srv.getsockname()[1]}\n")

    def go(self, **conf):
        super().go(**{"ale-lqa-max-age-s": "3600", **conf})

    def list(self, **more):
        return self.ask({"cmd": "ale_lqa_channel", "service": SVC_A, "to": self.PEER, "list": True, **more})

    def place(self, **more):
        got = self.list()
        self.assertTrue(got["ok"], got)
        labels = [e["channel"] for e in got["channels"]]
        req = {"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "operator", "to": self.PEER, "confirmed": True,
               "channel": labels[0], "channels": labels, "round_max_s": got["max_s"], **more}
        return req, self.ask(req), labels

    def round(self):
        return self.status()["ale"]["rounds"][0]

    def ended(self):
        self.wait(lambda: self.round()["state"] == "ended", "the round's end")
        return self.round()

    def called(self):
        return [o["channel"] for o in self.keys()]

    def test_the_list_holds_the_scan_set_and_moves_nothing(self):
        self.go()
        at = self.ask({"cmd": "radio"})["channel"]
        got = self.list()
        self.assertEqual({e["channel"] for e in got["channels"]}, {"A", "B", "N1"}, "never P1: not in the scan plan")
        self.assertTrue(1 <= got["max_s"] <= 300)
        self.assertNotIn(str(g.NET_HZ), json.dumps(got), "labels only")
        self.assertEqual(self.ask({"cmd": "radio"})["channel"], at)
        for bad in ({"to": "TEST1,TEST2"}, {"amd_chars": 91}, {"amd_chars": "3"}, {"amd_chars": True}):
            self.assertFalse(self.list(**bad)["ok"], bad)
        old = self.ask({"cmd": "ale_lqa_channel", "service": SVC_A, "to": self.PEER})
        self.assertEqual(set(old), {"ok", "channel", "ranked"}, "the question of today has the answer of today")

    def core_list(self, amd_chars):
        """The core's own request (mARScom-apps, api_ale.cpp), and what it checks in the answer."""
        got = self.ask({"cmd": "ale_lqa_channel", "service": SVC_A, "to": self.PEER, "list": True,
                        "amd_chars": amd_chars})
        self.assertIs(got["ok"], True, got)
        self.assertIsInstance(got["channels"], list)
        self.assertIn(got["channel"], ("A", "B", "N1", "N2", "P1"))
        self.assertEqual((got["calls_per_channel"], type(got["max_s"])), (1, int))
        self.assertTrue(1 <= got["max_s"] <= 300)
        self.assertEqual(len({e["channel"] for e in got["channels"]}), len(got["channels"]))
        return got

    def test_the_requests_of_the_core(self):
        self.env["FAKE_ALE_MODE"] = "noanswer"
        self.go()
        for amd in (None, "TEST 123"):
            with self.subTest(amd=amd):
                got = self.core_list(len(amd or ""))
                labels = [e["channel"] for e in got["channels"]]
                self.assertEqual(got["channel"], labels[0])
                keyed = len(self.keys())
                req = {"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "operator", "to": self.PEER,
                       "channel": labels[0], "confirmed": True, "channels": labels, "round_max_s": got["max_s"]}
                rep = self.ask(req | ({"amd": amd} if amd else {}))
                self.assertTrue(rep["ok"], rep)
                self.wait(lambda: self.round()["claim"] == rep["claim"] and self.round()["state"] == "ended", "its end")
                self.assertEqual(self.called()[keyed:], labels)
                self.wait(lambda: self.ft897()["claim"] is None, "the claim ends")
                self.assertEqual([" AMD " + amd in x for x in self.ale_lines() if x.startswith("LINK")][-3:] if amd else [], [True] * 3 if amd else [])

    def test_no_channel_for_a_round_still_names_the_channel_of_a_call(self):
        t = json.loads(pathlib.Path(self.services, SVC_A + ".json").read_text())
        plan = pathlib.Path(self.station, "plans", "a.plan")
        plan.write_text(plan.read_text().replace("scan_rate 2\n", ""))  # the network does not scan
        self.ale_table(t)
        self.go()
        got = self.core_list(0)
        self.assertEqual((got["channels"], got["channel"], got["ranked"]), ([], "N1", False))

    def test_link_on_the_second_channel_and_no_more_calls(self):
        self.env["FAKE_ALE_ANSWER"] = "2"
        self.go()
        _, rep, labels = self.place()
        self.assertTrue(rep.get("granted"), rep)
        self.wait(lambda: self.status()["linked"], "the link")
        self.assertEqual(self.status()["linked"][0]["channel"], labels[1])
        got = self.ended()
        self.assertEqual((got["end"], [e["result"] for e in got["channels"]]), ("linked", ["no_answer", "answered", "not_tried"]))
        self.assertEqual(self.called(), [labels[0], labels[1], labels[1]], "call, call, acknowledgment")
        self.ask({"cmd": "release", "claim": rep["claim"]})
        self.wait(lambda: self.ft897()["claim"] is None, "release")
        self.assertEqual(self.called()[3:], [labels[1]], "the TWAS still keys")

    def test_no_answer_uses_the_list_once_in_its_order(self):
        self.env["FAKE_ALE_MODE"] = "noanswer"
        self.go()
        _, rep, labels = self.place()
        self.assertEqual(self.ended()["end"], "no_answer")
        self.assertEqual(self.called(), labels)
        self.wait(lambda: self.ft897()["claim"] is None, "the claim ends")
        self.assertEqual(len([e for e in self.status()["ale"]["last"] if e["claim"] == rep["claim"]]), 1)

    def test_a_wrong_list_is_refused_and_nothing_is_keyed(self):
        self.go()
        good, rep, labels = None, None, [e["channel"] for e in self.list()["channels"]]
        good = {"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "operator", "to": self.PEER, "confirmed": True,
                "channel": labels[0], "channels": labels, "round_max_s": 200}
        for bad in ({"channels": labels + ["P1"]}, {"channels": [labels[0], labels[0]]}, {"channels": [labels[0], "NONE"]},
                    {"channels": labels[:1]}, {"channels": []}, {"channels": ",".join(labels)}, {"channels": [labels[0], 4]},
                    {"channel": labels[1]}, {"channel": None}, {"round_max_s": 301}, {"round_max_s": 0},
                    {"round_max_s": True}, {"round_max_s": None}, {"confirmed": False}, {"kind": "automatic"},
                    {"lqa_poll": True}, {"follow_on": "data"}, {"to": "TEST2,TEST3"}, {"to": None}):
            self.assertFalse(self.ask({**good, **bad}).get("ok"), bad)
        alone = {k: v for k, v in good.items() if k != "channels"}
        self.assertFalse(self.ask(alone).get("ok"), "round_max_s without channels")
        time.sleep(1)
        self.assertEqual((self.keys(), self.ft897()["claim"]), ([], None))

    def test_the_order_shown_is_kept(self):
        self.env["FAKE_ALE_MODE"] = "noanswer"
        self.go()
        labels = [e["channel"] for e in self.list()["channels"]][::-1]
        rep = self.ask({"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "operator", "to": self.PEER,
                        "confirmed": True, "channel": labels[0], "channels": labels, "round_max_s": 200})
        self.assertTrue(rep["ok"], rep)
        self.ended()
        self.assertEqual(self.called(), labels)

    def stop_case(self, how):
        """Stops a round while gale-key holds the first call, before PTT on: nothing more keys."""
        self.env["FAKE_ALE_MODE"] = "noanswer"
        self.go()
        held, answer = threading.Event(), self.keyer.answer
        seen = []

        def slow(req):
            if req.get("cmd") != "key":
                return answer(req)
            held.set()
            time.sleep(3)
            claim = self.ask({"cmd": "radio"})["claim"]  # gale-key's check before PTT on
            seen.append(claim)
            if claim != req["claim"]:
                return {"ok": False, "exit": 2, "keyed": False, "reason": "the radio changed since the order"}
            return answer(req)
        self.keyer.answer = slow
        _, rep, _ = self.place()
        self.assertTrue(held.wait(20), "the first order")
        if how == "emcon":
            self.emcon = True
        else:
            self.assertTrue(self.ask({"cmd": "release", "claim": rep["claim"]})["ok"])
        got = self.ended()
        self.emcon = False
        time.sleep(5)
        self.assertEqual(seen, [None], "one order, and it was not keyed")
        self.assertEqual(len(self.keyer.orders("key")), 1)
        self.assertEqual(self.keyer.play_start, [])
        self.assertEqual(got["end"], "emcon" if how == "emcon" else "stopped")

    def test_the_stop_key_between_the_tune_and_the_key(self):
        self.stop_case("release")

    def test_emcon_between_the_tune_and_the_key(self):
        self.stop_case("emcon")

    def test_a_stop_while_the_claim_waits_in_line(self):
        self.go()
        first = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator"})
        _, rep, _ = self.place()
        self.assertFalse(rep["granted"], rep)
        self.assertTrue(self.ask({"cmd": "release", "claim": rep["claim"]})["ok"])
        self.ask({"cmd": "release", "claim": first["claim"]})
        time.sleep(2)
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.ended()["end"], "stopped")

    def test_a_list_from_before_a_change_of_the_channel_table_is_refused_whole(self):
        # While a claim is held the table of record is not read again (req_channels_reload), so it changes between the
        # list and the claim: here over a start of the controller. Same labels, one on another dial.
        self.go()
        got = self.list()
        labels = [e["channel"] for e in got["channels"]]
        self.stop()
        rows = [(n, hz + 500 if n == labels[1] else hz, svc) for n, hz, svc in g.BASE_ROWS]
        g.write(self.core_plan, g.plan_rows(rows))
        self.go()
        self.assertNotIn(labels[1], [e["channel"] for e in self.list()["channels"]])
        rep = self.ask({"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "operator", "to": self.PEER,
                        "confirmed": True, "channel": labels[0], "channels": labels, "round_max_s": got["max_s"]})
        self.assertFalse(rep["ok"], rep)
        self.assertIn("ask again", rep["reason"])
        time.sleep(1)
        self.assertEqual((self.keys(), self.ft897()["claim"]), ([], None))


for _base, _class in ((g.UnitAleGrant, RadioHead), (g.AleLinkBase, AleRound)):
    for _name in dir(_base):  # the base's own tests run in test_gale_rx.py
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _base, _class  # else unittest finds the base class by this name


if __name__ == "__main__":
    unittest.main()
