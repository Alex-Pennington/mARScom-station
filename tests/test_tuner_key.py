# SPDX-License-Identifier: GPL-3.0-or-later
"""The tuner around every key the station controller orders (docs/ldg-tuner.md 5.7;
docs/station-controller.md, "The tuner"): the real controller against the real tuner daemon over the
simulated AT-200PC and a fake gale-key. No radio, no port, nothing keys."""
import datetime
import json
import os
import socket
import sys
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gale_rx as rx  # noqa: E402

gale_rx = rx.gale_rx
import ldg_tuner  # noqa: E402
import ldg_tuner_sim  # noqa: E402

Q_HZ = rx.NET2_HZ + 3000  # a made-up dial, svc-b's own channel


class Stand:
    """The tuner daemon over the simulator, on a socket of its own, with a timeline of what it was
    asked and what gale-key keyed. It reads "keyed" from the fake gale-key, as the probe does."""

    def __init__(self, path, keyed=lambda: False):
        self.timeline, self.delay, self.block, self.keyed = [], {}, {}, keyed
        self.hold, self.held = {}, threading.Event()  # a command held until its Event is set
        self.local = threading.local()
        self.line = ldg_tuner_sim.SimLine()
        self.daemon = ldg_tuner.Daemon({"memories": os.devnull}, lambda: self.line, self,
                                       lambda *a, **k: None, simulate=True)
        assert self.daemon.connect()
        real = self.daemon.dispatch

        def dispatch(cmd, a):
            time.sleep(self.delay.get(cmd, 0))
            if cmd in self.hold:
                self.held.set()
                self.hold[cmd].wait(30)
            self.local.force = self.block.get(cmd, 0) > 0
            if self.local.force:
                self.block[cmd] -= 1
            try:
                out = real(cmd, a)
            except ldg_tuner.TunerError as e:
                self.timeline.append((cmd, e.code))
                raise
            finally:
                self.local.force = False
            self.timeline.append((cmd, "ok"))
            return out
        self.daemon.dispatch = dispatch
        self.srv = ldg_tuner.serve_socket(self.daemon, path)
        threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True).start()

    def check(self):
        if getattr(self.local, "force", False) or self.keyed():
            return True, "simulated: keyed"
        return False, "simulated: not keyed"

    def antenna(self):
        return self.daemon.tuner.state["relays"]["antenna"]

    def seen(self):
        """The key sequence: tuner_pre_tx, the key with its port, tuner_post_tx."""
        return [e for e in self.timeline if e[0] in ("tuner_pre_tx", "key", "tuner_post_tx")]

    def switches(self):
        return len([c for c in self.line.tuner.commands
                    if c["cmd"] in (ldg_tuner.OPS["ant1"], ldg_tuner.OPS["ant2"])])

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Keyer(rx.FakeKeyer):
    stand = None
    cut = False

    def answer(self, req):
        if req.get("cmd") != "key":
            return super().answer(req)
        if self.stand is not None:
            self.stand.timeline.append(("key", self.stand.antenna()))
        rep = super().answer(req)
        if self.cut:  # cut by the unkey socket while keyed
            return {"ok": False, "exit": 4, "keyed": True, "reason": "cut on the unkey socket"}
        return rep


ONCE = [("tuner_pre_tx", "ok"), ("key", 2), ("tuner_post_tx", "ok")]


class TunerSends(rx.Controller):
    def setUp(self):
        super().setUp()
        self.keyer.close()
        os.unlink(self.keyer_sock)
        self.keyer = Keyer(self.keyer_sock, key_s=1.0, radio_sock=self.sock)
        self.tsock = os.path.join(self.d, "tuner.sock")
        self.cdir = os.path.join(self.d, "channels")
        os.makedirs(self.cdir)
        os.chmod(self.cdir, 0o755)

    def channels(self, rx_port=1, tx_port=2):
        """svc-a's channels with rx_port and tx_port; svc-b's Q1 the other way round."""
        a = [{"label": n, "dial_hz": hz, "mode": "USB", "ant_rx": rx_port, "ant_tx": tx_port}
             for n, hz, svc in rx.BASE_ROWS]
        b = [{"label": "Q1", "dial_hz": Q_HZ, "mode": "USB", "ant_rx": tx_port, "ant_tx": rx_port}]
        for svc, rows in ((rx.SVC_A, a), (rx.SVC_B, b)):
            rx.write(os.path.join(self.cdir, svc + ".json"),
                     json.dumps({"version": 1, "service": svc, "channels": rows}), 0o644)
        self.table(rx.SVC_B, park_channel="Q1")

    def stand(self):
        s = Stand(self.tsock, lambda: self.keyer.keyed)
        self.addCleanup(s.close)
        self.keyer.stand = s
        return s

    def run_station(self, ports=(1, 2), tuner=True):
        self.channels(*ports)
        s = self.stand() if tuner else None
        self.start(until=lambda: self.radio.freq == rx.NET_HZ,
                   **{"tuner-socket": self.tsock, "channels-dir": self.cdir})
        if s:
            self.wait(lambda: ("tuner_channel", "ok") in s.timeline and s.antenna() == ports[0],
                      "the schedule's channel told")
        return s

    def run_fallback(self, ports, tuner=True):
        """No table of record: the core's plan, its rows naming ports."""
        rx.write(self.core_plan, rx.plan_rows(rx.BASE_ROWS, ports=ports))
        s = self.stand() if tuner else None
        self.start(until=lambda: self.radio.freq == rx.NET_HZ,
                   **{"tuner-socket": self.tsock, "channels-dir": os.path.join(self.d, "no-channels")})
        if s:
            self.wait(lambda: ("tuner_channel", "ok") in s.timeline and s.antenna() == 1, "the schedule's channel told")
        return s

    def keys_on_port_1(self, ports):
        s = self.run_fallback(ports)
        done = self.send()
        self.assertTrue(done["ok"], done)
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), [("tuner_pre_tx", "ok"), ("key", 1), ("tuner_post_tx", "ok")])
        self.assertTrue(self.events("CHANNEL-TABLE-FROM-CORE-PLAN"))

    def test_fallback_port_1_keys_on_1(self):
        self.keys_on_port_1((1, 1))

    def test_fallback_ports_left_out_key_on_1(self):
        self.keys_on_port_1(("", ""))

    def test_fallback_a_two_port_row_is_not_keyed(self):
        s = self.run_fallback((1, 2))
        done = self.send()
        self.assertFalse(done["ok"], done)
        self.assertIn("give the station its channel table of record with this channel's ports: not keyed", done["why"])
        self.assertEqual(self.keyer.orders("key"), [])
        self.assertEqual((s.seen(), s.antenna()), ([], 1), "the tuner was not asked")

    def test_fallback_a_two_port_row_with_no_tuner_keys(self):
        self.run_fallback((1, 2), tuner=False)
        self.assertTrue(self.send()["ok"])

    def send(self, service=rx.SVC_A, updu=b"hi"):
        """One message, and its send-done log line."""
        saps = self.__dict__.setdefault("saps", {})
        if service not in saps:
            saps[service] = self.client(13, service)
        n = len(self.events("send-done"))
        saps[service].send(updu)
        self.wait(lambda: len(self.events("send-done")) > n, "the send over")
        return self.events("send-done")[-1]

    def events(self, name):
        return [e for e in self.log_events() if e["event"] == name]

    def test_ports_differ_key_on_ant_tx_and_back(self):
        s = self.run_station()
        done = self.send()
        self.assertTrue(done["ok"], done)
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), ONCE)
        self.assertEqual(s.antenna(), 1)
        print("\ntiming, ports differ: pre_tx ms", [e.get("ms") for e in self.events("tuner-pre-tx")],
              "post_tx ms", [e.get("ms") for e in self.events("tuner-post-tx")])

    def test_ports_same_asks_and_moves_nothing(self):
        s = self.run_station(ports=(1, 1))
        n = s.switches()
        self.assertTrue(self.send()["ok"])
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), [("tuner_pre_tx", "ok"), ("key", 1), ("tuner_post_tx", "ok")])
        self.assertEqual(s.switches(), n)
        print("\ntiming, ports same: pre_tx ms", [e.get("ms") for e in self.events("tuner-pre-tx")],
              "post_tx ms", [e.get("ms") for e in self.events("tuner-post-tx")])

    def test_a_tuner_is_asked_once_its_socket_is_there(self):
        self.run_station(tuner=False)
        self.assertTrue(self.send()["ok"], "no tuner fitted: keys as before")
        self.assertEqual(self.events("tuner-pre-tx"), [])
        s = self.stand()
        self.assertTrue(self.send(updu=b"again")["ok"])
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), ONCE)

    def test_a_refusal_keys_nothing_and_says_why(self):
        s = self.run_station()
        s.block["tuner_pre_tx"] = 1
        done = self.send()
        self.assertFalse(done["ok"], done)
        self.assertIn("tuner_pre_tx: refused-keyed: simulated: keyed", done["why"])
        self.assertIn("not keyed", done["why"])
        self.assertEqual(self.keyer.orders("key"), [])
        self.wait(lambda: ("tuner_post_tx", "ok") in s.timeline, "the return attempted")
        self.assert_no_frequency([("log", Path(self.priv, "gale-rx.log").read_text())])

    def no_answer(self, ports):
        s = self.run_station(ports=ports)
        s.close()  # the socket stays; nothing listens
        done = self.send()
        self.assertFalse(done["ok"], done)
        self.assertIn("tuner-down", done["why"])
        self.assertEqual(self.keyer.orders("key"), [])

    def test_no_answer_with_ports_that_differ(self):
        self.no_answer((1, 2))

    def test_no_answer_with_one_port_for_both(self):
        self.no_answer((1, 1))  # docs/ldg-tuner.md 5.7 step 1: do not key unless it answers ok

    def test_a_late_answer_holds_the_key_and_not_the_loop(self):
        s = self.run_station()
        s.delay["tuner_pre_tx"] = 4
        c = self.client(13)
        t0 = time.monotonic()
        c.send()
        self.wait(lambda: self.events("send-ordered"), "the order taken")
        time.sleep(1)
        t1 = time.monotonic()
        self.status()
        self.assertLess(time.monotonic() - t1, 1.0, "the loop answers while the key waits")
        self.assertEqual(self.keyer.orders("key"), [])
        self.wait(lambda: self.keyer.orders("key"), "the order")
        self.assertGreater(time.monotonic() - t0, 4.0)
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), ONCE)

    def test_a_pending_tuner_channel_is_waited_for(self):
        s = self.run_station()
        s.delay["tuner_channel"] = 3
        n = len(s.timeline)
        self.assertTrue(self.send(rx.SVC_B)["ok"])  # Q1: receive on 2, transmit on 1
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        order = [e for e in s.timeline[n:] if e[0] != "tuner_status"]
        self.assertLess(order.index(("tuner_channel", "ok")), order.index(("tuner_pre_tx", "ok")))
        self.assertEqual(s.seen(), [("tuner_pre_tx", "ok"), ("key", 1), ("tuner_post_tx", "ok")])

    def test_two_sends_in_turn_on_different_channels(self):
        s = self.run_station()
        self.assertTrue(self.send(rx.SVC_A)["ok"])
        self.assertTrue(self.send(rx.SVC_B, b"two")["ok"])
        self.wait(lambda: len(s.seen()) >= 6, "both returns")
        self.assertEqual(s.seen(), ONCE + [("tuner_pre_tx", "ok"), ("key", 1), ("tuner_post_tx", "ok")])

    def test_a_key_cut_on_the_air_still_returns(self):
        s = self.run_station()
        self.keyer.cut = True
        self.assertFalse(self.send()["ok"])
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual((s.seen(), s.antenna()), (ONCE, 1))

    def test_a_stop_during_the_key_waits_and_returns(self):
        s = self.run_station()
        self.keyer.key_s = 3.0
        self.client(13).send()
        self.wait(lambda: ("key", 2) in s.timeline, "the key")
        self.stop()
        self.assertEqual((s.seen(), s.antenna()), (ONCE, 1))

    def test_a_return_refused_is_retried(self):
        s = self.run_station()
        s.block["tuner_post_tx"] = 2
        self.assertTrue(self.send()["ok"])
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), ONCE[:2] + [("tuner_post_tx", "refused-keyed")] * 2 + ONCE[2:])
        self.assertEqual(s.antenna(), 1)
        self.assertNotIn("tuner", self.status())

    def test_a_return_that_fails_is_shown_and_asked_again(self):
        s = self.run_station()
        s.block["tuner_post_tx"] = 1000
        self.assertTrue(self.send()["ok"])
        self.wait(lambda: "tuner" in self.status(), "the owed return shown")
        shown = self.status()["tuner"]
        self.assertEqual(shown["why_code"], "refused-keyed")
        self.assertIn("still be on the transmit antenna", shown["why"])
        tries = [e for e in s.timeline if e[0] == "tuner_post_tx"]
        self.assertEqual(len(tries), gale_rx.TUNER_POST_TRIES, "bounded")
        self.assertTrue([e for e in self.events("tuner-post-tx") if not e["ok"]])
        s.block["tuner_post_tx"] = 0
        self.wait(lambda: "tuner" not in self.status(), "asked again, and returned")
        self.assertEqual(s.antenna(), 1)

    def test_bench_keys_on_the_receive_port_first_on_air_on_ant_tx(self):
        s = self.run_station()
        for step, phrase in (("bench", "y"), ("first_on_air", "ON AIR")):
            told = s.timeline.count(("tuner_channel", "ok"))
            r = self.ask({"cmd": "step_prepare", "step": step, "service": rx.SVC_A, "channel": "P1"})
            self.assertTrue(r["ok"], r)
            # a person answers later than the tuner: an act while tuner_channel runs is refused
            self.wait(lambda: s.timeline.count(("tuner_channel", "ok")) > told, "the step's channel told")
            time.sleep(1)  # the tuner-channel child reaped
            r = rx.ask_unix(self.sock, {"cmd": "step", "step": step, "token": r["token"], "phrase": phrase},
                            timeout=30)
            self.assertTrue(r["ok"], r)
            self.wait(lambda: self.ft897()["claim"] is None, "the step over")
        self.wait(lambda: s.seen()[-1:] == [("tuner_post_tx", "ok")], "the return")
        self.assertEqual(s.seen(), [("key", 1)] + ONCE)


    def test_a_stop_while_the_key_waits_keys_nothing(self):
        s = self.run_station()
        s.hold["tuner_pre_tx"] = hold = threading.Event()
        self.client(13).send()
        self.assertTrue(s.held.wait(20), "tuner_pre_tx asked")
        threading.Timer(1.5, hold.set).start()  # after the SIGTERM, within the stop's wait
        self.stop()
        self.assertEqual(self.keyer.orders("key"), [])
        self.assertEqual(s.antenna(), 1)


for _n in [n for n in vars(rx.Controller) if n.startswith("test_")]:
    setattr(TunerSends, _n, None)  # the controller's own tests run once, in Controller


class OtherKeyPaths(unittest.TestCase):
    """The 5066 node's and ALE's frames, and a radio head's send, on a Runner with no loop."""

    def setUp(self):
        import shutil
        import tempfile
        self.d = tempfile.mkdtemp(prefix="gale-tuner-")
        self.addCleanup(shutil.rmtree, self.d)
        self.keyer = Keyer(os.path.join(self.d, "gk.sock"), key_s=0.2)
        self.addCleanup(self.keyer.close)
        self.stand = self.keyer.stand = Stand(os.path.join(self.d, "t.sock"), lambda: self.keyer.keyed)
        self.addCleanup(self.stand.close)
        row = {"label": "C1", "dial_hz": rx.NET_HZ, "service": rx.SVC_A, "mode": "DIG", "ant_rx": 1, "ant_tx": 2}
        r = self.r = object.__new__(gale_rx.Runner)
        r.conf = {"tuner-socket": os.path.join(self.d, "t.sock"), "gale-key-socket": os.path.join(self.d, "gk.sock"),
                  "draws-dry-run": "no"}
        r.pdir = self.d
        r.chans = r.chans_record = {"C1": [row]}
        r.lock, r.done, r.sends, r.events = threading.Lock(), [], {}, []
        r.cat, r.cat_stopped = None, False
        r.log = lambda ev, **kw: r.events.append((ev, kw))
        r.unit = lambda: False
        r.order_timeout = lambda: 10
        r.clock = types.SimpleNamespace(now=lambda: datetime.datetime.now(datetime.timezone.utc))
        r.alc = gale_rx.AlcFeedback(r)
        self.claim = {"claim": "C9", "radio": "ft897d", "service": rx.SVC_A, "ale_channel": "C1", "kind": "operator",
                      "granted": True}
        r.claims = {"ft897d": self.claim}
        r.claim_by_id = lambda cid: self.claim if cid == "C9" else None

        class Ale:
            proc = types.SimpleNamespace(address="TEST1")

            def frame_refusal(self, c, path):
                return None

            def key(self, c, on, audio_start=None):
                c["keyed"] = on
        r.ale = Ale()
        gale_rx.Runner.tuner_told = None

    def core(self):
        """The core's local API with EMCON off, at gale-key's host file's core-api: what the controller asks before it
        orders a frame. Returns the list of the requests."""
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        self.addCleanup(srv.close)
        asked = []

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                    with c:
                        asked.append(json.loads(c.recv(4096))["cmd"])
                        c.sendall(b'{"ok": true, "emcon": false}\n')
                except OSError:
                    return
        threading.Thread(target=serve, daemon=True).start()
        self.r.host = {"core-api": f"127.0.0.1:{srv.getsockname()[1]}"}
        return asked

    def answered(self, n):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            if len(self.r.done) >= n and self.stand.seen()[-1:] == [("tuner_post_tx", "ok")]:
                return
            time.sleep(0.05)
        self.fail(f"no answer {n}: {self.r.done} {self.stand.seen()}")

    def test_an_arq_exchange_and_an_ale_frame(self):
        wav = os.path.join(self.d, "a.wav")
        rx.write(wav, "RIFF", 0o600)
        asked = self.core()
        # ARQ data, the peer's answer (heard on ant_rx), ARQ again
        for n in (1, 2):
            self.assertIsNone(self.r.arq_order(n, self.claim, wav, "ab" * 32, 1.0, "local", None, "TEST2"))
            self.answered(n)
            self.assertEqual(self.stand.antenna(), 1, "receiving between bursts")
        order = {"cmd": "key", "kind": "air", "wav": wav, "service": rx.SVC_A, "channel": "C1", "claim": "C9"}
        self.r.ask_thread("ale", 7, order, 10)
        self.assertEqual(self.stand.seen(), ONCE * 3)
        self.assertEqual([d[0] for d in self.r.done], ["arq", "arq", "ale"])
        self.assertEqual(asked, ["emcon", "emcon"], "each ARQ frame asks the core for EMCON before its order")

    def test_a_radio_head_send_on_a_fallback_row_naming_another_port_keys_nothing(self):
        path = os.path.join(self.d, "P.channels")
        for ports in ((2, 1), (2, 2), (1, 3)):
            rx.write(path, rx.plan_rows([("C1", rx.NET_HZ, rx.SVC_A)], ports=ports))
            self.r.chans, self.r.chans_record = gale_rx.radio_mode.read_channel_table(path), None
            keyed = []

            class Draws:
                def send(_, wav, timeout_s, **kw):
                    keyed.append(wav)
                    return gale_rx.radio_head.Outcome(True, 0, "")

                def hold_refusal(_):
                    return None

                def hold_check(_):
                    pass
            self.r.unit_thread(1, Draws(), os.path.join(self.d, "a.wav"), False, "600S", "C1", rx.SVC_A, "C9")
            self.assertEqual((keyed, self.stand.seen()), ([], []), ports)
            self.assertEqual(self.r.done[-1][3].why, gale_rx.TUNER_NO_PORT, ports)

    def via_core(self, table_port, core_port):
        """tuner-via-core: the core has told the daemon core_port, the table in force says table_port."""
        self.r.conf["tuner-via-core"] = "yes"
        row = dict(self.r.chans["C1"][0], ant_tx=table_port)
        self.r.chans = self.r.chans_record = {"C1": [row]}
        ok = gale_rx.tuner_request(self.r.conf["tuner-socket"], "tuner_channel",
                                   {"freq_hz": rx.NET_HZ, "ant_rx": 1, "ant_tx": core_port}, 30)[0]
        self.assertTrue(ok)
        keyed = []

        class Draws:
            def send(_, wav, timeout_s, **kw):
                keyed.append(self.stand.antenna())
                return gale_rx.radio_head.Outcome(True, 0, "")

            def hold_refusal(_):
                return None

            def hold_check(_):
                pass
        del self.stand.timeline[:]
        self.r.unit_thread(1, Draws(), os.path.join(self.d, "a.wav"), False, "600S", "C1", rx.SVC_A, "C9")
        self.assertNotIn("tuner_channel", [e[0] for e in self.stand.timeline], "nothing new is sent")
        return keyed

    def test_via_core_another_port_than_the_table_s_keys_nothing(self):
        self.assertEqual(self.via_core(table_port=1, core_port=2), [])
        self.assertIn("wrong-antenna", self.r.done[-1][3].why)
        self.assertEqual(self.stand.seen(), [("tuner_pre_tx", "ok"), ("tuner_post_tx", "ok")])
        self.assertEqual(self.stand.antenna(), 1, "back to receive")

    def test_via_core_the_table_s_port_keys(self):
        self.assertEqual(self.via_core(table_port=2, core_port=2), [2])
        self.assertEqual(self.stand.antenna(), 1)

    def test_a_radio_head_send(self):
        keyed = []

        class Draws:
            def send(_, wav, timeout_s, **kw):
                keyed.append(self.stand.antenna())
                return gale_rx.radio_head.Outcome(True, 0, "")

            def hold_refusal(_):
                return None

            def hold_check(_):
                pass
        self.r.unit_thread(1, Draws(), os.path.join(self.d, "a.wav"), False, "600S", "C1", rx.SVC_A, "C9")
        self.assertEqual((keyed, self.stand.antenna()), ([2], 1))
        self.stand.block["tuner_pre_tx"] = 1
        self.r.unit_thread(1, Draws(), os.path.join(self.d, "a.wav"), False, "600S", "C1", rx.SVC_A, "C9")
        self.assertEqual(keyed, [2], "a refusal sends nothing to the unit")
        self.assertIn("refused-keyed", self.r.done[-1][3].why)


class RadioHeadGatesAgain(rx.UnitAleGrant):
    """A radio head has no gale-key to check its keys: whatever changes while tuner_pre_tx is held
    must still stop the key, on a message (unit_order), a 5066 frame (arq_order) and an ALE answer
    (unit_ale_order)."""

    def setUp(self):
        super().setUp()
        r, test = self.r, self
        self.stand = Stand(os.path.join(self.d, "t.sock"))
        self.addCleanup(self.stand.close)
        self.keyed, self.ale_why = [], None
        row = {"label": "C1", "dial_hz": rx.NET_HZ, "service": rx.SVC_A, "mode": "DIG", "ant_rx": 1, "ant_tx": 2}
        r.chans = r.chans_record = {"C1": [row]}
        r.conf.update({"tuner-socket": os.path.join(self.d, "t.sock"), "draws-dry-run": "no"})
        r.stop, r.sends = False, {}
        r.clock = types.SimpleNamespace(now=lambda: datetime.datetime.now(datetime.timezone.utc))
        r.alc = types.SimpleNamespace(unit_start=lambda *a: None, active=None)
        self.held_claim = {"claim": "C9", "radio": "draws857", "service": rx.SVC_A, "ale_channel": "C1",
                           "kind": "automatic", "granted": True}
        r.claims, r.line = {"draws857": self.held_claim}, []
        r.tables[rx.SVC_A]["messages"]["automatic_modes"].append("machine")
        r.grants = {rx.SVC_A: {"ale", "machine"}}

        class Draws(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, **kw):
                test.keyed.append(wav)
                return gale_rx.radio_head.Outcome(True, 0, "")

            def hold_refusal(self):
                return None

            def hold_check(self):
                return True
        r.cat = Draws()

        def key(c, on, audio_start=None):
            c["keyed"] = on
        r.ale = types.SimpleNamespace(
            proc=types.SimpleNamespace(address=self.OWN), links={}, key=key,
            frames={7: {"state": "responding", "peer": "TESTCALL1"}},
            frame_refusal=lambda c, path, arq_held_ok=False, state=None: test.ale_why,
            answer_refusal=lambda c, state, peer: None,
            order_done=lambda n, sent, rep, why, unit_times=None: self.done_calls.append((n, rep)))
        gale_rx.Runner.tuner_told = None

    def message(self):
        r, wav = self.r, self.frame()
        r.finish, r.after_send = unittest.mock.Mock(), unittest.mock.Mock()
        r.start_payload_copy, r.note_last, r.key_on = (unittest.mock.Mock() for _ in range(3))
        self.s = r.sends["K1"] = {
            "send": "K1", "claim": "C9", "wav": wav, "wav_sha256": gale_rx.sha256_file(wav)[0], "wav_s": 1.0,
            "payload_mode": "600S", "req": {"sha256": "ab" * 32}, "ttd": self.ttd,
            "c": {"service": rx.SVC_A, "channel": "C1", "control": "automatic", "kind": "automatic",
                  "standing": "machine"}}
        r.unit_order(self.s, self.held_claim)

    def arq(self):
        wav = self.frame()
        self.assertIsNone(self.r.arq_order(1, self.held_claim, wav, gale_rx.sha256_file(wav)[0], 1.0,
                                           "automatic", "ale", "TESTCALL1"))

    def ale(self):
        order = dict(self.order(self.frame()), channel="C1")  # as ale_ctl's order_frame names it
        self.r.unit_ale_order(7, self.held_claim, order)

    ttd = None

    def held(self, path, change):
        """The key of `path`, with `change` made while tuner_pre_tx is held: the Outcome."""
        self.stand.hold["tuner_pre_tx"] = hold = threading.Event()
        getattr(self, path)()
        self.assertTrue(self.stand.held.wait(20), ("tuner_pre_tx asked", self.done_calls))
        change()
        hold.set()
        end = time.monotonic() + 20
        while not (self.r.done and ("tuner_post_tx", "ok") in self.stand.timeline):
            self.assertLess(time.monotonic(), end, (self.r.done, self.stand.timeline))
            time.sleep(0.02)
        out = self.r.done[0][3]
        return out[0] if path == "arq" else out

    def refused(self, path, change, why):
        out = self.held(path, change)
        self.assertEqual(self.keyed, [], "nothing keyed")
        self.assertIn(why, out.why)
        self.assertEqual(self.stand.antenna(), 1)

    def test_nothing_changed_keys_all_three(self):
        for n, path in enumerate(("message", "arq", "ale"), 1):
            self.stand.held.clear()
            self.r.done.clear()
            self.stand.timeline.clear()
            self.held(path, lambda: None)
            self.assertEqual(len(self.keyed), n, (path, self.r.done))

    def emcon_on(self):
        self.emcon = "EMCON is on: nothing is sent"

    def revoke(self):
        self.r.unit_revoke("turned off", None, rx.SVC_A)

    def stopping(self):
        self.r.stop = True

    def release(self):
        self.held_claim["release_after_key"] = "released"

    def test_ttl_runs_out_on_a_message(self):
        self.ttd = time.monotonic() + 1.0
        self.refused("message", lambda: time.sleep(1.2), "the time to live ran out")
        self.assertTrue(self.s["ttl_refused"])

    def test_the_interlock_cleared_before_a_message(self):
        self.refused("message", lambda: setattr(self, "attest", "the file is gone"),
                     "the dummy-load interlock does not hold")

    def test_a_withdrawn_arq_frame(self):
        self.refused("arq", lambda: self.r.arq_cancel_go(1), "withdrawn before the key")

    def test_the_ale_frame_s_own_refusal(self):
        self.refused("ale", lambda: setattr(self, "ale_why", "the radio is not on the claim's channel"),
                     "not on the claim's channel")


def _held_case(path, change, why):
    return lambda self: self.refused(path, getattr(self, change), why)


for _n in [n for n in vars(rx.UnitAleGrant) if n.startswith("test_")]:
    setattr(RadioHeadGatesAgain, _n, None)  # the grant's own tests run once, in UnitAleGrant
for _path, _grant in (("message", "machine"), ("arq", "ale"), ("ale", "ale")):
    for _change, _why in (("emcon_on", "EMCON is on"), ("revoke", "no standing grant for " + _grant),
                          ("stopping", "stopped before the key"), ("release", "claim was released")):
        setattr(RadioHeadGatesAgain, f"test_{_change}_holds_back_the_{_path}", _held_case(_path, _change, _why))


if __name__ == "__main__":
    unittest.main(verbosity=2)
