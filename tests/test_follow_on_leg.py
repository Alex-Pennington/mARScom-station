"""The live follow-on step with fake stations only."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import follow_on_leg as leg
from link_quality import Watch

SERVICE = "amateur"
ORIGINAL, TEMP, CALLING, TRAFFIC = leg.fixture(SERVICE)


class Station:
    def __init__(self, name):
        self.k = self.station = name
        self.addr = name.upper()
        self.s = {"api": name}
        self.data = ORIGINAL
        self.grants = set()
        self.claim = None
        self.tx = []
        self.last = []

    def ctl_call(self, req):
        if req == {"cmd": "status", "arq": "history"}:
            return dict(self.ctl_status(), arq={"tx": self.tx.copy()})
        return {"ok": True, "receivers": [{"driver": "ale-scan", "reachable": True,
                                           "scanner": {"services": [SERVICE], "state": "scan"}}]}

    def ctl_status(self):
        on = self.data == TEMP
        choices = [{"service": SERVICE, "role": "data", "channel": CALLING}] if on else []
        linked = [{"service": SERVICE, "channel": TRAFFIC, "claim": self.claim, "aqc_resource": 1,
                   "to": self.peer.addr}] if self.claim else []
        return {"grants": [{"service": SERVICE, "mode": m} for m in self.grants],
                "ale": {"running": True, "radio": "r", "follow_on": choices,
                        "last": [{"result": "moving", "claim": self.claim, "channel": CALLING}]},
                "sis": {"sockets": [SERVICE]}, "linked": linked, "last": self.last.copy(),
                "radios": [{"radio": "r", "service": SERVICE, "radioMode": "DIG",
                            "claim": {"claim": self.claim} if self.claim else None,
                            "radioChannel": TRAFFIC if self.claim else CALLING}]}

    def api(self, req):
        if req["cmd"] == "services_list":
            return {"ok": True, "services": [{"service": SERVICE, "worked": True, "transmit": True}]}
        if req["cmd"] == "standing_off":
            self.grants.discard(req["mode"])
        return {"ok": True, "keying": {"controller": "answering"}}


class FollowOn(unittest.TestCase):
    def setUp(self):
        self.ios = {k: Station(k) for k in leg.PAIR}
        self.a, self.b = self.ios.values()
        self.a.peer, self.b.peer = self.b, self.a
        self.a.grants.add("ale")
        self.events = []
        self.rows = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mock(leg, "remote", self.remote)
        self.mock(leg.scan, "wait_ready", lambda *args: "")
        self.mock(leg.aw._AqcCase, "wait_for", staticmethod(lambda fn, cap: bool(fn())))
        self.mock(leg.lq, "Watch").return_value.begin.return_value.judge.return_value = None
        self.mock(leg.ale_leg, "traffic_ready", lambda *args: True)
        self.mock(leg.LinkSend, "close", lambda _: None)
        self.mock(leg.LinkSend, "go", lambda _: self.send())
        self.mock(leg.LinkSend, "result", lambda _: ({"ok": True}, 0, None))
        self.released = self.mock(leg.emcon_start, "station_released")   # each install restarts the core
        self.released.return_value = 0
        import rt_stand
        self.mock(rt_stand.time, "sleep", lambda _: None)
        self.mock(rt_stand, "Line", self.line)
        self.mock(rt_stand, "api_call", self.release)

    def mock(self, *args):
        p = patch.object(*args)
        self.addCleanup(p.stop)
        return p.start()

    def remote(self, io, argv, data=None):
        if argv[0] == "cat":
            return io.data
        if data is not None:
            self.assertEqual(argv[-5], "/etc/greybeard-ale/services/amateur.json")
            io.data = data
            self.events.append((io.k, "on" if data == TEMP else "off"))
        elif "restart" in argv:
            self.events.append((io.k, argv[-1]))
            io.grants.clear()

    def line(self, k):
        io = self.ios[k]
        pending = {}

        def ask(**req):
            cmd = req["cmd"]
            if cmd.endswith("_prepare"):
                self.assertEqual(req["service"], SERVICE)
                pending.update(req)
                return {"ok": True, "prepare_id": "id", "confirm": {"phrase": "grant"}}
            self.assertEqual(req["confirm"], "Y")
            self.assertEqual(req["prepare_id"], "id")
            if cmd == "ale_call_confirm":
                self.assertEqual(pending["follow_on"], "data")
                self.assertEqual(pending["to"], io.peer.addr)
                self.assertEqual(io.peer.grants, {"ale", "ale_follow_on"})
                self.assertEqual(io.data, TEMP)
                self.assertEqual(io.peer.data, TEMP)
                self.events.append((k, "call"))
                io.claim = io.peer.claim = "link"
                return {"ok": True, "claim": "link", "channel": CALLING}
            mode = pending.get("mode", "ale")
            self.events.append((k, mode))
            io.grants.add(mode)
            return {"ok": True}
        ask.close = lambda: None
        return ask

    def send(self):
        for io in self.ios.values():
            self.assertEqual(io.claim, "link")
            io.last.insert(0, {"service": SERVICE, "channel": TRAFFIC, "result": "keyed", "send": len(io.last) + 1})

    def release(self, k, req):
        self.events.append((k, "release"))
        self.a.claim = self.b.claim = None
        return {"ok": True}

    def walk(self):
        return leg.walk(self.ios, SERVICE, Path(self.tmp.name), self.rows.append)

    def restored(self):
        for io in self.ios.values():
            self.assertEqual(io.data, ORIGINAL)
            self.assertEqual(self.events.count((io.k, "gale-rx.service")), 2)
        self.assertEqual(self.a.grants, {"ale"})
        self.assertFalse(self.b.grants)

    def run_selection(self, second):
        for station in self.ios.values():
            addresses = {SERVICE: ["ABCDEFG", "ALT"] if station is self.a else ["XYZ"]}
            if second:
                addresses["trial"] = ["ABCDEF" if station is self.a else second]
            self.mock(station, "api", lambda req, a=addresses: {
                "services_list": {"ok": True, "services": [
                    {"service": sv, "worked": True, "transmit": True} for sv in a]},
                "status": {"station": "PRIVATE"},
                "identity_get": {"ok": True, "identities": [
                    {"service": sv, "addresses": values} for sv, values in a.items()]},
            }[req["cmd"]])
            station.port = 1
            station.close = lambda: None
        self.mock(leg.aw, "StationIO", lambda k, path: self.ios[k])
        import station_read
        self.mock(station_read, "install_of", lambda aw, k: {})
        self.mock(leg, "HERE", Path(self.tmp.name) / "tools")
        self.mock(leg.signal, "signal")
        self.mock(sys, "argv", ["follow_on_leg.py"])
        walk = self.mock(leg, "walk")
        walk.return_value = 0
        with redirect_stdout(StringIO()) as output, patch.dict(leg.os.environ, GALE_RT_SERVICE=SERVICE):
            rc = leg.main()
        return rc, output.getvalue().splitlines(), walk

    def test_selects_shared_service_with_fitting_send_addresses(self):
        rc, lines, walk = self.run_selection("Z")
        self.assertEqual(rc, 0)
        self.assertEqual(walk.call_args.args[1], "trial")
        self.assertEqual((self.a.addr, self.b.addr), ("ABCDEF", "Z"))
        self.assertIn("trial", lines[0])
        self.assertIn("AQC-ALE", lines[0])
        self.assertNotIn("ABCDEF", lines[0])

    def test_walk_matches_the_other_service_address_after_the_move(self):
        def identities(api):
            short = api.__self__.addr[:3]
            return {SERVICE: (short, [short * 2], True)}, short * 2

        self.mock(leg.aw, "resolve_addresses", identities)
        self.assertTrue(leg.choose_service(self.ios, lambda *_: None) == SERVICE)
        for station in self.ios.values():
            status = station.ctl_status
            def mapped(status=status):
                result = status()
                for link in result["linked"]:
                    link["to"] *= 2
                return result
            self.mock(station, "ctl_status", mapped)
        self.assertTrue(self.walk() == 0)

    def test_no_fit_refuses_before_walk_with_lengths_only(self):
        rc, lines, walk = self.run_selection(None)
        self.assertEqual(rc, 2)
        walk.assert_not_called()
        self.assertEqual(lines, [f"REFUSED: follow-on: no service address fits AQC-ALE "
                                 f"(gangleri: {SERVICE} address is 7 characters, limit 6 per "
                                 "MIL-STD-188-141B §A.5.8.1.3.1)"])

    def test_second_station_must_fit_too(self):
        rc, lines, walk = self.run_selection("AB-CD")
        self.assertEqual(rc, 2)
        walk.assert_not_called()
        self.assertNotIn("AB-CD", str(lines))

    def test_both_ways_grants_move_send_release_and_restore(self):
        table = json.loads(TEMP)
        self.assertIn("aqc-ale", table["radio"]["waveforms"])
        self.assertIn("ale_follow_on", table["messages"]["automatic_modes"])
        self.assertEqual((CALLING, TRAFFIC), ("14BALE", "14ALE-DATA"))
        self.assertEqual(self.walk(), 0, self.rows)
        self.assertEqual([e for e in self.events if e[1] in ("call", "release")],
                         [(k, op) for k in leg.PAIR for op in ("call", "release")])
        self.restored()

    def test_send_failure_reports_stage_only(self):
        step = {"name": "A sends to B", "ok": False, "error": "COMPOSE queued the message and no question came: PRIVATE"}
        self.mock(leg.LinkSend, "result", lambda _: ({"ok": False, "steps": [step]}, 1, None))
        self.send = lambda: None
        self.assertEqual(self.walk(), 1)
        self.assertIn("A sends to B (queued without confirmation question)", str(self.rows))
        self.assertNotIn("PRIVATE", str(self.rows))
        self.restored()

    def test_station_mode_rows(self):
        run = leg.mode_table.Run(str)
        self.mock(leg.mode_table, "active", run)
        self.assertEqual(self.walk(), 0, self.rows)
        self.assertEqual([(r["mode"], r["direction"], r["result"], r["radio_pair"]) for r in run.rows],
                         [(mode, way, "PASS", leg.mode_table.RADIOS)
                          for way in ("A>B", "B>A") for mode in ("600S", "ale_follow_on")])

    def test_failed_dial_keeps_public_row_and_citation(self):
        mt = leg.mode_table
        root = Path(self.tmp.name)
        table = root / "table.jsonl"
        mt.update([], table, sync=True)
        self.mock(leg.LiveCase, "dial_on", lambda case, station, label: label != TRAFFIC)
        self.mock(leg.lq, "run_on").return_value = {"ale": "a"*40, "core": "b"*40}
        with mt.recording(leg.aw.mask, table=table, directory=root / "modes", env={}):
            self.assertEqual(self.walk(), 1)
        row = mt.read(table)["ale_follow_on", "A>B"]
        self.assertEqual(row["result"], "FAIL")
        self.assertNotIn(TRAFFIC, row["cause"])
        mt.check_public(row)
        path, line = row["log"].rsplit(":", 1)
        self.assertEqual(json.loads((root / path).read_text().splitlines()[int(line)-1]), row)

    def offer_timeout(self, keyed=True, why="follow-on channel offer failed: no reply"):
        run = leg.mode_table.Run(str)
        self.mock(leg.mode_table, "active", run)
        self.mock(leg.mode_table, "selected", lambda mode, sender: sender == self.a.k)
        self.mock(leg.aw.time, "time", lambda: 110.)
        probe = unittest.mock.Mock()
        before = dict(ale=True, key_used=1)
        probe.mark.side_effect = [before] * 4 + [dict(before, key_used=2 if keyed else 1), before]
        leg.lq.Watch.side_effect = lambda a, b: Watch(a, b, probe=probe, clock=lambda: 100.)
        status = self.a.ctl_status

        def timeout():
            if not self.a.claim and (self.a.k, "call") not in self.events:
                return status()
            self.a.claim = self.b.claim = None
            st = status()
            st["ale"]["last"] = [
                dict(claim="link", role="caller", result="failed", channel=CALLING, why=why, at="1970-01-01T00:01:48.000Z"),
                dict(claim="link", role="caller", result="moving", channel=CALLING, at="1970-01-01T00:01:42.000Z")]
            return st

        far = self.b.ctl_status

        def replies():
            st = far()
            st["ale"]["key_leads"] = [dict(what="channel-reply", ptt_on=t) for t in (101, 103, 106, 108, 109)]
            st["ale"]["key_leads"].append(dict(what="responding", ptt_on=104))
            return st

        self.a.ctl_status = timeout
        self.b.ctl_status = replies
        rc = self.walk()
        self.restored()
        return rc, run.rows[0]

    def test_offer_timeout_counts_only_far_replies_before_deadline(self):
        rc, row = self.offer_timeout()
        self.assertEqual((rc, row["result"]), (0, "LINK QUALITY"))
        miss, = [line for line in self.rows if leg.lq.is_line(line)]
        self.assertIn(f"{self.b.k} to {self.a.k}", miss)
        self.assertIn("2 keyed ALE channel-reply", miss)

    def test_offer_timeout_without_watch_proof_fails(self):
        rc, row = self.offer_timeout(keyed=False)
        self.assertEqual((rc, row["result"]), (1, "FAIL"))

    def test_offer_rejection_still_fails(self):
        rc, row = self.offer_timeout(why="follow-on channel offer failed: rejected")
        self.assertEqual((rc, row["result"]), (1, "FAIL"))

    def test_unanswered_call_counts_only_keyed_responses(self):
        window = unittest.mock.Mock(t0=100.)
        caller = dict(last=[dict(role="caller", claim="link", result="failed", why="no response (2 calls)",
                                 at="1970-01-01T00:01:48.000Z")])
        called = dict(key_leads=[dict(what="responding", ptt_on=t) for t in (99, 102, 105, 109)])
        leg.aw.follow_on_reply_miss(window, caller, called, "link", False, 110.)
        self.assertEqual(window.judge.call_args.kwargs, dict(kind="ale", expected=2, t1=108.))

    def test_late_reply_or_far_rejection_cannot_prove_a_miss(self):
        window = unittest.mock.Mock(t0=100.)
        caller = dict(last=[
            dict(claim="link", role="caller", result="failed", channel=CALLING,
                 why="follow-on channel offer failed: no reply", at="1970-01-01T00:01:48.000Z"),
            dict(claim="link", role="caller", result="moving", channel=CALLING, at="1970-01-01T00:01:42.000Z")])
        called = dict(key_leads=[dict(what="channel-reply", ptt_on=109)])
        self.assertIsNone(leg.aw.follow_on_reply_miss(window, caller, called, "link", True, 110.))
        called["key_leads"][0]["ptt_on"] = 105
        called["last"] = [dict(role="called", result="failed", why="follow-on channel offer failed: rejection sent",
                               at="1970-01-01T00:01:46.000Z")]
        self.assertIsNone(leg.aw.follow_on_reply_miss(window, caller, called, "link", True, 110.))
        window.judge.assert_not_called()

    def test_air_miss_is_link_quality_in_both_modes(self):
        run = leg.mode_table.Run(str)
        self.mock(leg.mode_table, "active", run)
        self.mock(leg.LinkSend, "result", lambda _: ({"ok": False}, 1, None))
        self.mock(leg, "air_miss", lambda result, pair: "no decode")
        self.assertEqual(self.walk(), 0, self.rows)
        self.assertEqual([(r["result"], r["cause"]) for r in run.rows], [("LINK QUALITY", "no decode")] * 4)

    def test_arq_bursts_on_the_moved_claim(self):
        def send():
            for io in self.ios.values():
                io.last[:0] = [{"arq": True, "send": None, "result": result}
                               for result in ("delivered", "unknown")]
                io.tx.append({"service": SERVICE, "channel": TRAFFIC, "claim": io.claim,
                              "result": "sent", "key_at": "2026-12-14T14:00:00Z"})
        self.send = send
        self.assertEqual(self.walk(), 0, self.rows)
        self.restored()

    def trailing_ack(self, completes):
        plain = self.send

        def send():
            plain()
            self.b.tx.append(dict(service=SERVICE, channel=TRAFFIC, claim=self.b.claim,
                                  frames=[{"type": "ACK-ONLY"}], result="taken", state="ordered"))

        def wait(fn, cap):
            if fn():
                return True
            self.assertEqual(cap, leg.ARQ_FINISH_S)
            if completes:
                self.b.tx[-1] = dict(self.b.tx[-1], result="sent", state=None, key_at="now")
            return fn()

        self.send = send
        self.mock(leg.LiveCase, "wait_for", staticmethod(wait))
        return self.walk()

    def test_trailing_ack_finishes_after_kiosk(self):
        self.assertEqual(self.trailing_ack(True), 0, self.rows)
        self.assertEqual(self.b.tx[-1]["result"], "sent")
        self.restored()

    def test_trailing_ack_still_taken_at_timeout(self):
        self.assertEqual(self.trailing_ack(False), 1, self.rows)
        self.assertTrue(any("ACK-ONLY result=taken state=ordered" in row and "1 unverified" in row
                            for row in self.rows))
        self.restored()

    def test_sis_outcomes_alone_and_rolled_history_do_not_prove_a_key(self):
        before = {"last": [], "linked": [], "arq": {"tx": []}}
        after = {"last": [{"arq": True, "result": "delivered"}], "arq": {"tx": []}}
        self.assertEqual(leg.bursts(before, after, SERVICE, TRAFFIC), (0, 0, 1))
        before["arq"]["tx"].append({"result": "sent"})
        after["last"] = []
        self.assertEqual(leg.bursts(before, after, SERVICE, TRAFFIC), (0, 0, 1))

    def test_arq_wrong_channel_stale_claim_or_no_key_fails_even_with_plain_send(self):
        plain = self.send
        for change in ({"channel": CALLING}, {"claim": "old"}, {"result": "taken"}):
            def send():
                plain()
                tx = dict(service=SERVICE, channel=TRAFFIC, claim=self.a.claim, result="sent", key_at="now")
                self.a.tx.append(dict(tx, **change))
            self.send = send
            with self.subTest(change=change), tempfile.TemporaryDirectory() as base:
                self.assertEqual(leg.walk(self.ios, SERVICE, Path(base), self.rows.append), 1, self.rows)

    def test_wrong_channel_despite_delivery_fails(self):
        send = self.send
        def wrong():
            send()
            self.a.last[0]["channel"] = CALLING
        self.send = wrong
        run = leg.mode_table.Run(leg.aw.mask)
        self.mock(leg.mode_table, "active", run)
        self.assertEqual(self.walk(), 1)
        failed = [row for row in run.rows if row["result"] == "FAIL"]
        self.assertEqual([row["mode"] for row in failed], ["600S", "ale_follow_on"] * 2)
        for row in failed:
            self.assertNotIn(TRAFFIC, row["cause"])
            leg.mode_table.check_public(row)
        self.restored()

    def test_interrupt_during_send(self):
        self.mock(leg.LinkSend, "go", lambda _: self.interrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.walk()
        self.assertIsNone(self.a.claim)
        self.restored()

    def interrupt(self):
        raise KeyboardInterrupt

    def test_term_during_restore_finishes_both_restarts(self):
        def stop(sig, frame):
            raise SystemExit(128 + sig)

        previous = signal.signal(signal.SIGTERM, stop)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        install = leg.install

        def interrupted(io, path, data):
            if io is self.b and data == ORIGINAL:
                signal.raise_signal(signal.SIGTERM)
            install(io, path, data)

        self.mock(leg, "install", interrupted)
        with self.assertRaises(SystemExit) as stopped:
            self.walk()
        self.assertEqual(stopped.exception.code, 143)
        self.restored()

    def test_stale_moving_record_cannot_authorize_traffic(self):
        status = self.a.ctl_status

        def stale():
            st = status()
            st["ale"]["last"][0]["claim"] = "previous"
            return st

        self.a.ctl_status = stale
        self.assertEqual(self.walk(), 1)
        self.assertEqual(len(self.a.last), 1)  # the reverse direction only
        self.restored()

    def test_aqc_still_advertised_after_restore_fails(self):
        status = self.a.ctl_status

        def stale():
            st = status()
            st["ale"]["follow_on"] = [{"service": SERVICE, "role": "data", "channel": CALLING}]
            return st

        self.a.ctl_status = stale
        self.assertEqual(self.walk(), 1)
        self.assertTrue(any("AQC off and calling channel not verified" in row for row in self.rows))
        self.restored()

    def test_second_install_lost_reply(self):
        install = leg.install
        def lost(io, path, data):
            install(io, path, data)
            if io is self.b and data == TEMP:
                raise OSError
        self.mock(leg, "install", lost)
        with self.assertRaises(OSError):
            self.walk()
        self.restored()

    def test_leftover_refuses_before_first_write(self):
        self.b.data += b" "
        with self.assertRaisesRegex(leg.Refused, "har: /etc/greybeard-ale/services/amateur.json"):
            self.walk()
        self.assertFalse(self.events)

    def test_restore_readback_failure_does_not_skip_other_station(self):
        def read(io, path):
            return b"" if io is self.b and (io.k, "off") in self.events else io.data
        self.mock(leg, "read_table", read)
        self.assertEqual(self.walk(), 1)
        self.restored()

    def test_only_arrival_timeout_can_be_link_quality(self):
        step = {"name": "B's inbox shows it", "error": "B: the core has id in: not within 100 ms", "end_ms": 999}
        judge = self.mock(leg.lq, "judge_send")
        judge.return_value = ("miss", None)
        result = {"steps": [step]}
        self.assertEqual(leg.air_miss(result, leg.PAIR), "miss")
        step["error"] = "B: MSG-INBOX row id shows the core's state: not within 100 ms"
        self.assertIsNone(leg.air_miss(result, leg.PAIR))
        judge.assert_called_once()


class StandEmcon(unittest.TestCase):
    def test_a_stand_releases_only_a_core_that_started_in_emcon(self):
        import types
        import rt_stand
        for first, ok in (({"emcon": True, "emcon_cause": "restart"}, True), ({"emcon": False, "emcon_cause": ""}, False)):
            asked, said = [], []

            def api(**req):
                asked.append(req)
                if req["cmd"] == "status":
                    return dict({"ok": True}, **first)
                if req.get("confirm") == "Y":
                    return {"ok": True, "emcon": False}
                return {"ok": True, "emcon": True, "prepare_id": "p", "confirm": {
                    "waiting": 0, "queued": 0, "written": 0, "answers": 0, "timed": 0, "automatic": []}}
            stand = types.SimpleNamespace(out=said.append, participants=lambda: [types.SimpleNamespace(call="A", api=api)])
            if ok:
                rt_stand.Stand.release_emcon(stand)
                self.assertEqual(len(asked), 3)
                self.assertIn("0 message(s) wait", said[0])
            else:
                with self.assertRaises(rt_stand.StandError):
                    rt_stand.Stand.release_emcon(stand)
                self.assertEqual(len(asked), 1)


if __name__ == "__main__":
    unittest.main()
