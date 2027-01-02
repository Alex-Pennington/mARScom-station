#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""EMCON switched on ends an ALE link, a 5066 (ARQ) link and an ALE call that waits for the tuner: the real message
core, station controller, gale-key, ale-link and s5066-node on the two stations of the T1 stand (tests/rt_stand.py),
station A the one with gale-key. The rule is docs/station-controller.md, "EMCON (#160, #168)". Simulated: the air, the
radios, the PTT port, the sound devices and, in the third case, the tuner's hardware (ldg_tuner.py serve --simulate).

  python3 -I tests/test_emcon_ends_links.py       (in the assembled station tree)

It runs only with GALE_CHAIN_MODEM and GALE_CHAIN_WEB set, as CutChain of tests/test_setup_never_keys.py does."""
import os
import pathlib
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(REPO, "tools"), os.path.join(REPO, "scripts")]

import test_setup_never_keys as SNK  # noqa: E402  imported as a module: its tests are not collected a second time
import ale_ctl  # noqa: E402
import gale_rx  # noqa: E402
import joint_web11 as JW  # noqa: E402  the operator's acts on a link: the book, ALE ANSWER, the call


@unittest.skipUnless(os.environ.get("GALE_CHAIN_MODEM") and os.environ.get("GALE_CHAIN_WEB"),
                     "the chain of real programs needs GALE_CHAIN_MODEM (rt_stand.build_modem's bin directory), "
                     "GALE_CHAIN_WEB (the built gale-web) and appliance-core")
class EmconEndsLinks(SNK.NoKey):
    Chain = SNK.CutChain  # named here and not in the module: unittest would run its tests in this file too
    PROGS, LONG_TEXT, ALLOW_S, CUT_WITHIN_S = Chain.PROGS, Chain.LONG_TEXT, Chain.ALLOW_S, Chain.CUT_WITHIN_S
    (api, ok, count, mark, end, up, y, key_status, ptt_time, state_of, released_station) = (
        Chain.api, Chain.ok, Chain.count, Chain.mark, Chain.end, Chain.up, Chain.y, Chain.key_status, Chain.ptt_time,
        Chain.state_of, Chain.released_station)

    # The controller asks every 1 s and at once at the core's revoke (the same section; ARQ_EMCON_EVERY_S). The rest
    # is the way to ale-link and back.
    ENDS_WITHIN_S = 1.0 + 2.0
    QUIET_EMCON_S = 5  # under EMCON gale-key refuses every key: the proof is the time after the release
    # ale-link's own end of an idle link keys a TWAS this long after its last activity (src/ale_link.h next_deadline:
    # last_activity + twa_ms; Twa, MIL-STD-188-141B A.5.5.3.5.2).
    TWA_S = 30
    # Nothing keys after the release, watched this long. It is over every time after which one of the programs
    # acts by itself: the ALE wait Twa 30 s (MIL-STD-188-141B A.5.5.3.5.2, ale-link) and the TWAS wait after it,
    # 10 s (tools/ale_ctl.py TWAS_WAIT_S); the node's link time limit on the stand, 60 s (tests/rt_stand.py
    # S5066_STAND); the wait of the controller's tuner child, 40 s (tools/gale_rx.py CORE_TIMEOUT_S).
    WATCH_S = 75

    @classmethod
    def setUpClass(cls):
        import agent_walk
        import rt_stand
        cls.rt = rt_stand
        cls.enterClassContext(agent_walk.t1_ports_lock())
        cls.stand = rt_stand.Stand(SNK.core_binary(), os.environ["GALE_CHAIN_MODEM"], os.environ["GALE_CHAIN_WEB"],
                                   arq_audio=True)  # a 5066 frame goes as audio through gale-key
        cls.addClassCleanup(cls.stand.close)
        cls.stand.up()
        cls.a, cls.b = cls.stand.st
        # Never this computer's own tuner daemon: the default socket is the user's runtime folder.
        cls.a.rx_conf["tuner-socket"] = os.path.join(cls.a.run_dir, "no-tuner.sock")
        cls.a.write_rx_conf()
        cls.j = JW.Joint(cls.stand, rt_stand)
        cls.x = cls.j.xaddr
        cls.j.book()
        cls.j.answer_grant()  # station B answers calls; it is not restarted, so this stays

    def setUp(self):
        self.assertEqual((gale_rx.ARQ_EMCON_EVERY_S, ale_ctl.TWAS_WAIT_S, gale_rx.CORE_TIMEOUT_S,
                          self.rt.S5066_STAND["s5066-link-timeout-ms"]), (1.0, 10.0, 40.0, "60000"))
        self.released_station()
        self.a.wait(lambda: self.status()["ale"]["running"], "ale-link")
        self.a.wait(lambda: self.status()["arq"].get("ready") and self.status()["arq"]["air"]["ready"], "the 5066 node")

    # -- what is there
    def status(self, **more):
        return self.a.ctl(dict({"cmd": "status"}, **more))

    def linked(self):
        return [e for e in self.status()["linked"] if e.get("to") == self.x]

    def claimed(self):
        """The claims on station A's radios for a link or call to station B."""
        return [r["claim"] for r in self.status()["radios"] if (r.get("claim") or {}).get("to") == self.x]

    def made(self):
        links = self.status()["arq"].get("physical") or []
        return [p for p in links if p.get("state") == "made" and not p.get("ended")]

    def controller_log(self):
        return pathlib.Path(self.a.p("priv/gale-rx.log")).read_text().splitlines()

    def idle(self):
        """No key down, and none for 2 s."""
        quiet_from = None
        end = time.monotonic() + 60
        while time.monotonic() < end:
            if self.key_status().get("keyed"):
                quiet_from = None
            else:
                quiet_from = quiet_from or time.monotonic()
                if time.monotonic() - quiet_from >= 2:
                    return
            time.sleep(0.2)
        self.fail("station A stays keyed")

    def link(self):
        """The operator's call to station B with its y, on the park channel; up when both ends say so."""
        r = self.j.call_x()
        self.assertTrue(r.get("ok"), r)
        self.a.wait(self.linked, "the ALE link", timeout=90)
        self.idle()

    def emcon_on(self):
        t0, self.log_at = time.time(), len(self.controller_log())
        self.ok(cmd="emcon", on="Y")
        return t0

    def judged_wait(self, gone, what):
        """The wait that the case judges: that the link or call does not go is a failure, not a fault of the stand."""
        try:
            self.a.wait(gone, what, timeout=30)
        except self.rt.StandError as e:
            self.fail(f"the link or call was not ended by EMCON: {e}")

    def ended(self, case, t0):
        """The link or call and its claim are gone within the limit."""
        self.judged_wait(lambda: not self.linked() and not self.claimed() and not self.made(), "the end at EMCON")
        took = time.time() - t0
        print(f"{case}: EMCON on to link and claim gone: {took:.2f} s", flush=True)
        self.assertLessEqual(took, self.ENDS_WITHIN_S)

    def reason_logged(self, case, why):
        said = [line for line in self.controller_log()[self.log_at:] if why in line]
        print(f"{case}: the controller's log: {said[:3]}", flush=True)
        self.assertTrue(said, why)

    def nothing_keys(self, case, seconds, when):
        """No key order since mark(), watched for `seconds`; the link does not come back."""
        time.sleep(seconds)
        keys = self.count().seen
        print(f"{case}: {when}: {len(keys)} key orders in {seconds} s", flush=True)
        self.assertEqual(keys, [], when)
        self.assertEqual((self.linked(), self.claimed(), self.made()), ([], [], []), when)

    def release_and_watch(self, case, t0, then=lambda: None):
        """EMCON released by the two calls, then then(), then WATCH_S of nothing."""
        self.mark()
        SNK.Practice.release(self)
        print(f"{case}: EMCON on to its release: {time.time() - t0:.2f} s", flush=True)
        then()
        self.nothing_keys(case, self.WATCH_S, "after EMCON is released")

    # -- the cases
    def test_link_1_ale(self):
        """"An ALE link or call this station started is released in the same way when it has no 5066 link on it." """
        # NOT proved here: "Its TWAS is not keyed, also when EMCON is off again by then". The release of the link
        # makes ale-link key its TWAS at once (src/ale_link.h release, start_next: TxFrame{w, now}), so that order
        # is refused while EMCON is still on, before this case can release it.
        # Control: the link stays up, and its own end (Twa) keys a TWAS.
        self.link()
        self.mark()
        time.sleep(8)
        self.assertTrue(self.linked() and self.claimed(), "the link did not stay up")
        self.a.wait(lambda: self.count().seen, "the TWAS of the link's end without EMCON", timeout=45)
        print(f"link 1: control: without EMCON the link's end keys: {self.count().seen}", flush=True)
        self.a.wait(lambda: not self.linked() and not self.claimed(), "the end of the control's link", timeout=45)
        self.idle()
        # EMCON
        self.link()
        up_at = time.time()
        time.sleep(5)
        self.assertTrue(self.linked() and self.claimed(), "no link in progress")
        self.assertEqual(self.made(), [], "a 5066 link is on it: not this case")
        self.mark()
        t0 = self.emcon_on()
        self.ended("link 1", t0)
        self.reason_logged("link 1", gale_rx.EMCON_LINK_WHY)
        self.nothing_keys("link 1", self.QUIET_EMCON_S, "under EMCON")
        # The release comes before the link's own end would key a TWAS: a link that was only kept silent would key it.
        self.assertLess(time.time() - up_at, self.TWA_S, "too late for this proof")
        self.release_and_watch("link 1", t0)

    def message(self):
        return self.ok(cmd="compose_send", template="FREE_FORM", service=self.rt.SERVICE, routing=self.x, to=self.x,
                       text=self.LONG_TEXT)["id"]

    def send(self):
        """A message with the operator's y, and the time of its first PTT on."""
        msg = self.message()
        self.mark()
        r = self.y(msg)
        self.assertTrue(r.get("ok"), r)
        return msg, self.ptt_time(True, 90)

    def requests(self):
        return self.status(arq="history")["arq"]["requests"]

    def test_link_2_5066(self):
        """"Under a link this station started: the node's requests are rejected with EMCON as the reason, the node is
        stopped and starts again with nothing queued, and the ALE link is released." """
        self.link()
        msg, _ = self.send()
        self.a.wait(lambda: self.state_of(msg) == "delivered", "the first message delivered: the 5066 link",
                    timeout=180)
        self.assertTrue(self.made(), "no 5066 link")
        self.idle()
        # Control: the same send goes on after its first key and is delivered.
        msg, _ = self.send()
        self.a.wait(lambda: self.state_of(msg) == "delivered", "the control's message delivered", timeout=180)
        control = len(self.count().seen)
        print(f"link 2: control: delivered, {control} key orders", flush=True)
        self.assertGreaterEqual(control, 2, "one key only: nothing would key after EMCON in any case")
        self.idle()
        self.assertTrue(self.linked() and self.made(), "the link did not stay up")
        # EMCON, in the first frame of the message
        msg, on = self.send()
        time.sleep(max(0.0, on + 1.0 - time.time()))
        t0 = self.emcon_on()
        off = self.ptt_time(False, 60)
        print(f"link 2: EMCON on to ptt off: {(off - t0) * 1000:.0f} ms", flush=True)
        self.assertLessEqual(off - t0, self.CUT_WITHIN_S)
        self.ended("link 2", t0)
        self.reason_logged("link 2", gale_rx.EMCON_LINK_WHY)
        time.sleep(self.QUIET_EMCON_S)
        self.assertEqual(len(self.count().seen), 1, self.count().seen)  # the frame that was on the air, and no more
        self.assertEqual((self.linked(), self.claimed(), self.made()), ([], [], []), "under EMCON")
        state = self.state_of(msg)
        row = self.ok(cmd="get", id=msg)["messages"][0]
        rejected = self.requests()[-1]
        print(f"link 2: the message: {state}, {row.get('last_error')!r}; the node's request: {rejected.get('state')}, "
              f"{rejected.get('why')!r}", flush=True)
        self.assertNotIn(state, ("sent", "delivered", "acked"))
        self.assertEqual(rejected.get("state"), "not delivered")
        self.assertIn("EMCON is on", rejected.get("why") or "")
        self.release_and_watch("link 2", t0)
        self.assertEqual(self.state_of(msg), state, "the message's state changed by itself")

    # -- the tuner
    def tuner(self):
        """The real tuner daemon over its simulator, and station A's controller told its socket."""
        sock, conf = os.path.join(self.a.run_dir, "tuner.sock"), self.a.p("priv/ldg-tuner.conf")
        pathlib.Path(conf).write_text(f"log = {self.a.p('priv/ldg-tuner.jsonl')}\n"
                                      f"memories = {self.a.p('priv/tuner-memories.json')}\n")
        self.a.units.start("a-tuner", [sys.executable, "-I", os.path.join(REPO, "tools", "ldg_tuner.py"), "--conf",
                                       conf, "serve", "--simulate", "--socket", sock], self.a.d, self.a.env)
        unit = self.a.units.name("a-tuner")
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", unit], capture_output=True, timeout=60)
        self.a.wait(lambda: os.path.exists(sock), "the tuner daemon")
        before = self.a.rx_conf["tuner-socket"]

        def restore():
            self.a.rx_conf["tuner-socket"] = before
            self.a.write_rx_conf()
        self.addCleanup(restore)
        self.a.rx_conf["tuner-socket"] = sock
        self.a.write_rx_conf()
        self.released_station()
        self.a.wait(lambda: self.status()["ale"]["running"], "ale-link")

        def signal(name, check=True):
            subprocess.run(["systemctl", "--user", "kill", f"--signal={name}", unit], check=check,
                           capture_output=True, timeout=60)
        self.addCleanup(signal, "SIGCONT", False)  # runs first: no stopped process is left, whatever fails
        return signal

    def telling_the_tuner(self):
        """The controller's child that tells the tuner the channel runs."""
        mine = os.fsencode(self.a.d)
        for d in os.listdir("/proc"):
            try:
                argv = pathlib.Path("/proc", d, "cmdline").read_bytes() if d.isdigit() else b""
            except OSError:
                continue
            if b"tuner-channel" in argv.split(b"\0") and mine in argv:
                return True
        return False

    def waiting_call(self, signal):
        """The operator's call on a channel that the radio is not on, with the tuner daemon stopped: the call waits
        for the tuner."""
        label = next(n for n in self.rt.channel_labels(self.rt.SERVICE) if n != self.rt.park_channel())
        self.a.wait(lambda: not self.telling_the_tuner(), "no tuner child", timeout=60)
        signal("SIGSTOP")
        self.log_at = len(self.controller_log())
        self.mark()
        line = self.rt.Line(self.a.s["api"])
        try:
            p = line(cmd="ale_call_prepare", to=self.x, service=self.rt.SERVICE, channel=label)
            self.assertTrue(p.get("ok"), p)
            time.sleep(1)
            r = line(cmd="ale_call_confirm", prepare_id=p["prepare_id"], confirm="Y")
        finally:
            line.close()
        self.assertTrue(r.get("ok"), r)
        self.a.wait(lambda: self.claimed() and self.telling_the_tuner(), "the call waiting for the tuner")
        time.sleep(5)
        self.assertTrue(self.claimed() and self.telling_the_tuner(), "the call does not wait")
        self.assertEqual(self.count().seen, [])
        self.assertEqual([x for x in self.controller_log()[self.log_at:] if "ale-link-asked" in x], [])

    def test_link_3_call_waiting_for_the_tuner(self):
        """"A call that waits for the radio, the tuner or `ale-link` ends at once, and `status.ale.last` says that
        EMCON is on." """
        signal = self.tuner()
        # Control: the tuner answers, and the call goes on and keys.
        self.waiting_call(signal)
        signal("SIGCONT")
        self.a.wait(lambda: self.count().seen, "the call keyed without EMCON", timeout=60)
        print(f"link 3: control: without EMCON the call keys: {self.count().seen}", flush=True)
        self.released_station()
        self.a.wait(lambda: self.status()["ale"]["running"], "ale-link")
        # EMCON, with the daemon still stopped: "at once" does not wait for the tuner
        self.waiting_call(signal)
        t0 = time.time()
        self.ok(cmd="emcon", on="Y")
        self.judged_wait(lambda: not self.claimed(), "the end of the waiting call")
        took = time.time() - t0
        last = (self.status()["ale"]["last"] or [{}])[0]  # no entry: nothing says why the call ended
        print(f"link 3: EMCON on to claim gone: {took:.2f} s; status.ale.last: {last.get('result')}, "
              f"{last.get('why')!r}", flush=True)
        self.assertLessEqual(took, self.ENDS_WITHIN_S)
        self.assertEqual((last.get("result"), last.get("why")), ("failed", gale_rx.EMCON_CALL_WHY))
        self.nothing_keys("link 3", self.QUIET_EMCON_S, "under EMCON")

        def answer():  # the tuner answers only now: a call that was held, and not ended, would go out
            self.assertTrue(self.telling_the_tuner(), "the tuner's wait is over already: this proves less")
            signal("SIGCONT")
        self.release_and_watch("link 3", t0, answer)
        self.assertEqual([x for x in self.controller_log()[self.log_at:] if "ale-link-asked" in x], [])


if __name__ == "__main__":
    unittest.main()
