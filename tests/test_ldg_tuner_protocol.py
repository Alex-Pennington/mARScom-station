#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/ldg_tuner_protocol.py (the RF path protocol, docs/ldg-tuner.md section 1).

  TMPDIR=.t python3 -I tests/test_ldg_tuner_protocol.py

Off air, one script, no prompts. Nothing opens a serial port or keys anything. The tuner is the
simulator (tools/ldg_tuner_sim.py) on a SimLine, its forward and reflected power following the fake
carrier. The core's step port and gale-key's status and unkey sockets are the tune walk's fakes
(tests/test_ldg_tune_walk.py). gale-rx's control socket is FakeGaleRx here: channels, claim, tune,
release, rx_status (an S-meter that follows the simulator's antenna port) and status (an ale-link
floor). Every exit path is a test: refused, baseline too high, unconfirmed switch,
ANT1 not confirmed at the end, high SWR, the tuner hanging after the unpolled carrier,
PTT off not confirmed, and a full pass.
"""
import ast
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOLS = os.path.join(REPO, "tools")
sys.path.insert(0, TOOLS)
sys.path.insert(0, HERE)

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_sim as sim  # noqa: E402
import ldg_tuner_walk as rw  # noqa: E402
import ldg_tune_walk as tw  # noqa: E402
import ldg_tuner_protocol as tp  # noqa: E402
import test_ldg_tune_walk as twt  # noqa: E402 - the tune walk's fakes of the core and gale-key

OPS = lt.OPS
CH = ("03DALE", "14BALE")
SECRET_CALL = twt.SECRET_CALL  # an ale-link LEVEL line's "from": never printed or recorded
QUIET = {1: 1, 2: 6}  # S-meter nibble by antenna port: the dummy load, and the antenna


def limits(**kw):
    return tp.Limits(**dict(dict(baseline_s=0.3, window_s=0.25, read_every_s=0.05, claim_wait_s=1.0,
                                 ant1_retry_s=0.5, tone_s=twt.TONE_S, read_at_s=(0.45, 1.0),
                                 abort_wait_s=0.8, status_timeout_s=0.3), **kw))


class FakeCore(twt.FakeCore):
    """The tune walk's fake core, with the bench step's channel echoed in the prepare's confirm, a
    carrier per channel (forward, reflected), and a hook after each key."""

    def __init__(self, *a, per_ch=None, after_key=None, echo_channel=True, **kw):
        super().__init__(*a, **kw)
        self.per_ch, self.after_key, self.echo_channel = per_ch or {}, after_key, echo_channel
        self.base = (self.fwd_w, self.ref_w)
        self.current, self.confirms, self.prepared = None, 0, []

    def handle(self, req):
        cmd = req.get("cmd")
        if cmd == "step_prepare":
            self.ev.add("core", cmd)
            self.prepared_at = time.monotonic()
            self.current = req.get("channel")
            self.prepared.append(self.current)
            p = json.loads(json.dumps(self.prep))
            p["confirm"]["channel"] = self.current if self.echo_channel else "HFN-3"
            return p
        if cmd == "step_confirm":
            self.fwd_w, self.ref_w = self.per_ch.get(self.current, self.base)
            rep = super().handle(req)
            self.confirms += 1
            if self.after_key:
                self.after_key(self.confirms)
            return rep
        return super().handle(req)


class FakeGaleRx:
    """gale-rx's control socket, one request per connection. The S-meter follows the simulator's
    antenna port: smeter(channel, antenna, the number of ANT2 commands the tuner has taken)."""

    def __init__(self, ev, d, line, smeter=None, old=False):
        self.ev, self.line, self.old = ev, line, old
        self.frontend = None  # the answer to {"cmd":"frontend"} (issue #116); None: set, nothing written
        self.smeter = smeter or (lambda ch, ant, n2: QUIET[ant])
        self.path = os.path.join(d, "ctl.sock")
        self.channel, self.held, self.seq = None, set(), 0
        self.reads = []  # (antenna, claim held)
        self.intervals = []  # [start, end] of each claim
        self._stop = False
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(16)
        self.srv.settimeout(0.1)
        threading.Thread(target=self._serve, daemon=True).start()

    def n_ant2(self):
        return sum(1 for c in self.line.tuner.commands if c["accepted"] and c["cmd"] == OPS["ant2"])

    def handle(self, req):
        cmd = req.get("cmd")
        self.ev.add("ctl", cmd)
        if cmd == "channels":
            return {"ok": True, "record": "table of record", "channels": [
                {"label": "03DALE", "service": "amateur", "mode": "USB"},
                {"label": "14BALE", "service": "amateur", "mode": "USB"},
                {"label": "HFN-3", "service": "mars", "mode": "USB"}]}
        if cmd == "frontend":
            return self.frontend or {"ok": True, "radio": "ft897d", "written": [], "vfo": "A"}
        if cmd == "rx_status":
            if self.old:
                return {"ok": False, "reason": "unknown request", "error": "unknown request"}
            ant = self.line.tuner.antenna
            self.reads.append((ant, bool(self.held)))
            return {"ok": True, "radio": "ft897d", "smeter": self.smeter(self.channel, ant, self.n_ant2()),
                    "squelch_open": False, "at": lt.utc_text()}
        if cmd == "status":
            return {"ok": True, "ale": {"rx_level": [{"from": SECRET_CALL, "over_db": 9.0, "level_db": -22.0,
                                                      "floor_db": -31.5, "busy_db": 4.0, "blocks": 3,
                                                      "at": time.time()}]}}
        if cmd == "claim":
            self.seq += 1
            c = f"C-{self.seq}"
            self.held.add(c)
            self.intervals.append([time.monotonic(), None])
            return {"ok": True, "claim": c, "granted": True, "radio": "ft897d", "linked": []}
        if cmd == "tune":
            if req.get("claim") not in self.held:
                return {"ok": False, "reason": "tune needs a claim"}
            self.channel = req.get("channel")
            return {"ok": True, "channel": self.channel, "service": req.get("service")}
        if cmd == "release":
            if req.get("claim") in self.held:
                self.held.discard(req.get("claim"))
                self.intervals[-1][1] = time.monotonic()
            return {"ok": True, "released": True}
        return {"ok": False, "reason": "unknown request", "error": "unknown request"}

    def _serve(self):
        while not self._stop:
            try:
                c, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            try:
                c.settimeout(2)
                buf = b""
                while b"\n" not in buf:
                    d = c.recv(4096)
                    if not d:
                        break
                    buf += d
                c.sendall(json.dumps(self.handle(json.loads(buf.split(b"\n", 1)[0]))).encode() + b"\n")
            except (OSError, ValueError):
                pass
            finally:
                c.close()

    def close(self):
        self._stop = True
        self.srv.close()


def _scratch_base():
    """The worktree's .t/tmp (or $TMPDIR when set), never the system temp folder."""
    base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t", "tmp")
    os.makedirs(base, exist_ok=True)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="tp-", dir=_scratch_base())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.ev = twt.Events()
        self.carrier = sim.Carrier()
        self.addCleanup(self.carrier.release)
        self.line = sim.SimLine(echo_sets=True)
        self.line.tuner.rf = self.carrier
        self.rec_path = os.path.join(self.d, "tuner", "ldg-tuner-protocol-test.jsonl")

    def station(self, gk=None, smeter=None, old=False, **core):
        self.gk = twt.FakeGaleKey(self.ev, self.carrier, self.d, **(gk or {}))
        self.addCleanup(self.gk.close)
        self.core = FakeCore(self.ev, self.carrier, self.gk, **core)
        self.addCleanup(self.core.close)
        self.rx = FakeGaleRx(self.ev, self.d, self.line, smeter, old)
        self.addCleanup(self.rx.close)

    def run_protocol(self, lim=None):
        out = io.StringIO()
        probe = twt.GkProbe(self.carrier)
        timing = lt.Timing(**twt.FAST)
        conf = {"port": "/dev/serial/by-id/x", "socket": None, "log": os.path.join(self.d, "tuner", "l.jsonl")}
        self.walks = 0

        def walk_fn(buf):
            self.walks += 1
            return rw.walk(conf, buf, ask=lambda: lt.gale_key_status(self.gk.status_path, 1.0),
                           open_line=lambda: self.line, probe=probe, port_check=lambda c: None,
                           holders_of=lambda p: ([], 0), daemon_up=lambda p: False, timing=timing,
                           raw_log=os.path.join(self.d, f"walk{self.walks}.log"))
        core = tw.CoreSteps(self.core.addr, timeout=5, confirm_timeout=30)
        core.session = lambda: tp.PrepSession(core)
        code = tp.protocol(channels=CH, tuner=tp.TunerSide(lambda: self.line, probe, timing),
                           ctl=tp.GaleRx(self.rx.path, 2.0),
                           core=core, gale_key=tw.GaleKey(self.gk.status_path, self.gk.unkey_path, 1.0),
                           walk_fn=walk_fn, out=out, limits=lim or limits(), record=tp.Record(self.rec_path),
                           services_dir=twt.shipped_services(self.d), owner_uid=os.getuid())
        self.out = out.getvalue()
        return code

    def sent(self):
        return [c["cmd"] for c in self.line.tuner.commands if c["accepted"]]

    def records(self):
        with open(self.rec_path) as f:
            return [json.loads(ln) for ln in f]

    def result(self):
        recs = [r for r in self.records() if r["event"] == "result"]
        self.assertEqual(len(recs), 1)
        return recs[0]

    def assert_clean_output(self):
        text = self.out
        if os.path.exists(self.rec_path):
            with open(self.rec_path) as f:
                text += f.read()
        self.assertNotIn(twt.SECRET_HZ, text)
        self.assertNotIn(SECRET_CALL, text)
        self.assertNotIn("HFN-3", text)
        self.assertIsNone(re.search(r"\b\d{7,8}\b", text), text)
        self.assertNotIn(self.d, text)

    def assert_never_tuned(self):
        self.assertFalse({OPS["full_tune"], OPS["memory_tune"], OPS["store"]} & set(self.sent()))
        self.assertTrue(set(self.sent()) <= tp.PROTOCOL_OPS, self.sent())

    def assert_ant2_only_under_a_claim(self):
        for c in self.line.tuner.commands:
            if c["accepted"] and c["cmd"] == OPS["ant2"]:
                self.assertTrue(any(a <= c["t"] and (b is None or c["t"] <= b) for a, b in self.rx.intervals),
                                "11 went out with no claim of gale-rx's held")
        ants = [c for c in self.line.tuner.commands if c["accepted"] and c["cmd"] in (OPS["ant1"], OPS["ant2"])]
        prep = self.ev.first("core", "step_prepare")
        if prep is not None:
            before = [c for c in ants if c["t"] < prep]
            self.assertEqual(before[-1]["cmd"], OPS["ant1"], "every key comes after ANT1")
        self.assertFalse(any(a == 2 and not held for a, held in self.rx.reads), "an ANT2 read with no claim")

    def assert_ends_on_ant1(self):
        ants = [c["cmd"] for c in self.line.tuner.commands if c["accepted"] and c["cmd"] in (OPS["ant1"], OPS["ant2"])]
        self.assertEqual(ants[-1], OPS["ant1"])
        self.assertEqual(self.line.tuner.antenna, 1)


class Exits(Base):
    def test_full_pass(self):
        self.station()
        code = self.run_protocol()
        self.assertEqual(code, tp.EXIT_OK, self.out)
        for ln in ("PASS pre channels", "PASS pre S-meter", "PASS pre walk pre", "PASS pre gale-key",
                   "PASS pre dummy load", "PASS 1 baseline 03DALE", "PASS 1 baseline 14BALE",
                   "PASS 2 A-B-A-B-A", "PASS 2 end on ANT1", "PASS 3 SWR", "protocol: PASS; exit 0"):
            self.assertIn(ln, self.out)
        self.assertNotIn("FAIL", self.out)
        self.assertIn("SKIP pre RSP2", self.out)
        self.assertEqual(self.sent().count(OPS["ant2"]), 2, "ANT2 twice: A-B-A-B-A")
        self.assert_never_tuned()
        self.assert_ant2_only_under_a_claim()
        self.assert_ends_on_ant1()
        self.assertEqual(self.core.prepared, [CH[0], CH[1], CH[0]])
        self.assertEqual(self.core.confirms, 3)
        self.assertIsNone(self.ev.first("gale-key", "unkey"), "a clean pass sends no unkey")
        self.assertEqual(self.walks, 7, "the precondition walk, and one before and one after each carrier")
        res = self.result()
        self.assertEqual(res["exit"], 0)
        self.assertEqual([w["antenna"] for w in res["abab"]], [1, 2, 1, 2, 1])
        self.assertEqual(res["abab_diff_s"], 5.0)
        self.assertEqual([c["polled"] for c in res["carriers"]], [True, True, False])
        for c in res["carriers"][:2]:
            self.assertEqual(len(c["reads"]), 2, "two reads per polled carrier")
            self.assertLessEqual(c["swr_max"], 1.3)
        self.assertEqual(res["carriers"][2]["reads"], [])
        self.assertEqual(res["baseline"]["03DALE"]["floor_db"][0], -31.5, "the ale-link floor, where it is")
        self.assertTrue(self.rx.held == set(), "every claim released")
        self.assert_clean_output()

    def test_the_unpolled_carrier_sends_nothing_to_the_tuner(self):
        self.station()
        self.assertEqual(self.run_protocol(), tp.EXIT_OK, self.out)
        keyed = [t for t, who, what in self.ev.items if who == "core" and what == "keyed"]
        self.assertEqual(len(keyed), 3)
        end = self.carrier.until()
        during = [c for c in self.line.tuner.commands if keyed[2] <= c["t"] <= end]
        self.assertEqual(during, [], "no tuner traffic under the unpolled carrier")
        during1 = [c["cmd"] for c in self.line.tuner.commands if keyed[0] <= c["t"] <= keyed[1]]
        self.assertTrue({OPS["fwd"], OPS["ref"], OPS["swr"]} <= set(during1))

    def test_preconditions_refused_by_an_older_gale_rx(self):
        self.station(old=True)
        self.assertEqual(self.run_protocol(), tp.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre S-meter: gale-rx's rx_status: this gale-rx has no rx_status request", self.out)
        self.assertEqual(self.sent(), [], "nothing reached the tuner")
        self.assertNotIn("step_prepare", self.ev.what("core"))
        self.assertIn("protocol: refused before keying; exit 2", self.out)
        self.assert_clean_output()

    def test_the_front_end_is_set_first_and_a_failure_stops_before_anything_keys(self):
        """Issue #116: {"cmd":"frontend"} before the preconditions. A read that fails refuses (exit 2), a pair that still
        differs after its write fails (exit 1); neither reaches the tuner, a claim or a key."""
        for name, rep, code, text in (
                ("read", {"ok": False, "code": "read", "reason": "no usable answer at 0148"}, tp.EXIT_REFUSED,
                 "FAIL pre front end: no usable answer at 0148"),
                ("refused", {"ok": False, "code": "refused", "reason": "the radio is in memory mode"}, tp.EXIT_REFUSED,
                 "FAIL pre front end: the radio is in memory mode"),
                ("not-applied", {"ok": False, "code": "not-applied", "reason": "0148 IPO/ATT: read 20"}, tp.EXIT_FAIL,
                 "FAIL pre front end: 0148 IPO/ATT: read 20")):
            with self.subTest(name):
                self.setUp()
                self.station()
                self.rx.frontend = rep
                self.assertEqual(self.run_protocol(), code, self.out)
                self.assertIn(text, self.out)
                self.assertEqual(self.sent(), [], "nothing reached the tuner")
                self.assertNotIn("claim", self.ev.what("ctl"))
                self.assertNotIn("step_prepare", self.ev.what("core"))
                self.assertIsNone(self.carrier.start)

    def test_the_front_end_pairs_written_are_reported_on_a_pass(self):
        self.station()
        self.rx.frontend = {"ok": True, "radio": "ft897d", "vfo": "A", "written": [{"addr": "0148"}, {"addr": "006A"}]}
        self.assertEqual(self.run_protocol(), tp.EXIT_OK, self.out)
        self.assertIn("PASS pre front end: read, 2 pair(s) written (0148, 006A), read again", self.out)

    def test_preconditions_refused(self):
        for name, kw, text in (("dummy load", dict(dummy_ok=False), "FAIL pre dummy load"),
                               ("gale-key", dict(gk={"keyed_before": True}), "FAIL pre"),
                               ("emcon", dict(gk={"unhealthy": {"emcon": True}}), "FAIL pre gale-key"),
                               ("tuner silent", dict(), "FAIL pre walk pre")):
            with self.subTest(name):
                self.setUp()
                if name == "tuner silent":
                    self.line.tuner.b["reply_mode"] = "silent"
                self.station(**kw)
                self.assertEqual(self.run_protocol(), tp.EXIT_REFUSED, self.out)
                self.assertIn(text, self.out)
                self.assertNotIn(OPS["ant2"], self.sent())
                self.assertNotIn("step_prepare", self.ev.what("core"))
                self.assertIsNone(self.carrier.start)

    def test_a_channel_not_in_the_table_is_refused(self):
        self.station()
        out = io.StringIO()
        self.assertEqual(tp.main(["--channels", "03DALE"], out=out), tp.EXIT_REFUSED)
        p = tp.Protocol(channels=("03DALE", "07XALE"), tuner=None, ctl=tp.GaleRx(self.rx.path), core=None,
                        gale_key=None, walk_fn=None, out=io.StringIO(), limits=limits(),
                        services_dir=twt.shipped_services(self.d), owner_uid=os.getuid())
        with self.assertRaises(tp.Stop) as e:
            p._preconditions()
        self.assertEqual(e.exception.code, tp.EXIT_REFUSED)
        self.assertIn("07XALE is not an amateur USB channel", p.out.getvalue())

    def test_no_service_opted_in_is_refused_before_the_channels(self):
        """The channels' service is the one table with keying.step0_bench: with none, the protocol
        refuses before it asks gale-rx anything."""
        self.station()
        empty = os.path.join(self.d, "no-tables")
        os.makedirs(empty)
        os.chmod(empty, 0o755)
        p = tp.Protocol(channels=("03DALE", "14BALE"), tuner=None, ctl=tp.GaleRx(self.rx.path), core=None,
                        gale_key=None, walk_fn=None, out=io.StringIO(), limits=limits(),
                        services_dir=empty, owner_uid=os.getuid())
        with self.assertRaises(tp.Stop) as e:
            p._preconditions()
        self.assertEqual(e.exception.code, tp.EXIT_REFUSED)
        self.assertIn("FAIL pre channels: the service tables", p.out.getvalue())
        self.assertNotIn("channels", self.ev.what("ctl"))

    def test_baseline_too_high(self):
        self.station(smeter=lambda ch, ant, n2: 4 if ant == 1 else 8)
        self.assertEqual(self.run_protocol(), tp.EXIT_FAIL, self.out)
        self.assertIn("FAIL 1 baseline 03DALE: 03DALE on ANT1: median S4", self.out)
        self.assertIn("the receiver is hearing an antenna", self.out)
        self.assertNotIn(OPS["ant2"], self.sent(), "no ANT2 after a failed baseline")
        self.assertNotIn("step_prepare", self.ev.what("core"))
        self.assertIn("protocol: FAIL; PTT off confirmed; exit 1", self.out)
        self.assert_clean_output()

    def test_confirmed_switches_pass_with_nonrepeating_readings(self):
        self.station(smeter=lambda ch, ant, n2: QUIET[1] if ant == 1 else (8 if n2 < 2 else 5))
        self.assertEqual(self.run_protocol(), tp.EXIT_OK, self.out)
        self.assertIn("PASS 2 A-B-A-B-A", self.out)
        self.assertIn("ANT2 reads 8, 5", self.out)
        self.assert_ends_on_ant1()
        self.assert_ant2_only_under_a_claim()

    def test_confirmed_switches_pass_with_equal_readings(self):
        self.station(smeter=lambda ch, ant, n2: 1)
        self.assertEqual(self.run_protocol(), tp.EXIT_OK, self.out)
        self.assertIn("PASS 2 A-B-A-B-A", self.out)
        self.assertIn("ANT1 reads 1, 1, 1; ANT2 reads 1, 1", self.out)
        self.assertEqual(self.result()["abab_diff_s"], 0)
        windows = [r for r in self.records() if r["event"] == "smeter" and r["step"] == "2"]
        self.assertEqual([w["antenna"] for w in windows], [1, 2, 1, 2, 1])
        for w in windows:
            self.assertGreater(w["reads"], 0)
            self.assertEqual(w["smeter"], [1] * w["reads"])
        self.assert_ends_on_ant1()

    def test_ant2_switch_not_confirmed(self):
        self.station()
        self.line.tuner._ant = lambda settings=False: sim.ANT_REPLY[1]
        self.assertEqual(self.run_protocol(), tp.EXIT_FAIL, self.out)
        self.assertIn("FAIL 2 switch 2 ANT2", self.out)
        self.assertIn("PASS 2 end on ANT1", self.out)
        self.assert_ends_on_ant1()
        self.assertNotIn("step_prepare", self.ev.what("core"))

    def test_ant1_not_confirmed_at_the_end(self):
        self.station()
        handle = self.line.tuner.handle

        def stuck(cmd, p1, p2):
            out = handle(cmd, p1, p2)
            if cmd == OPS["ant1"] and self.rx.n_ant2() >= 2:
                self.line.tuner.b["antenna_report"] = "port2"  # every antenna reply says port 2 from now
            return out
        self.line.tuner.handle = stuck
        self.assertEqual(self.run_protocol(), tp.EXIT_PTT, self.out)
        self.assertIn("PASS 2 switch 5 ANT1", self.out)
        self.assertIn("FAIL 2 end on ANT1", self.out)
        self.assertIn(tp.ANT1_UNCONFIRMED, self.out)
        self.assertIn("protocol: FAIL; PTT off (or ANT1) not confirmed; exit 5", self.out)
        self.assertNotIn("step_prepare", self.ev.what("core"))
        self.assertEqual(len(self.rx.held), 1, "the claim is left to lapse, never released with ANT1 unknown")

    def test_keyed_during_an_ant2_read_returns_to_ant1(self):
        self.station()
        handle = self.line.tuner.handle

        def keyed_on_ant2(cmd, p1, p2):
            if cmd in (OPS["ant1"], OPS["ant2"]):
                self.gk.keyed = cmd == OPS["ant2"]  # gale-key reads keyed while the tuner is on ANT2
            return handle(cmd, p1, p2)
        self.line.tuner.handle = keyed_on_ant2
        self.assertEqual(self.run_protocol(), tp.EXIT_FAIL, self.out)
        self.assertIn("keying was not held off", self.out)
        self.assert_ends_on_ant1()

    def test_high_swr(self):
        self.station(per_ch={CH[1]: (18.0, 2.0)})  # SWR 2.0 on the second channel
        self.assertEqual(self.run_protocol(), tp.EXIT_FAIL, self.out)
        self.assertIn("SWR above 1.5", self.out)
        self.assertIsNotNone(self.ev.first("gale-key", "unkey"), "PTT drops first: the unkey")
        self.assertIn("PASS abort PTT off", self.out)
        self.assertEqual(self.core.confirms, 2, "no carrier after the abort")
        self.assertIn("PASS 4 walk after the polled carrier on 14BALE", self.out, "the hang check still runs")
        self.assertLess(self.ev.first("gale-key", "unkey"), self.carrier.end + 0.01)
        self.assert_never_tuned()
        self.assert_clean_output()

    def test_swr_over_1_3_fails_without_an_abort(self):
        self.station(per_ch={CH[0]: (20.0, 0.5), CH[1]: (20.0, 0.5)})  # SWR about 1.36
        self.assertEqual(self.run_protocol(), tp.EXIT_FAIL, self.out)
        self.assertIn("FAIL 3 SWR", self.out)
        self.assertIsNone(self.ev.first("gale-key", "unkey"))

    def test_30_w_aborts(self):
        self.station(fwd_w=30.0)
        self.assertEqual(self.run_protocol(), tp.EXIT_FAIL, self.out)
        self.assertIn("forward above 25 W", self.out)
        self.assertIsNotNone(self.ev.first("gale-key", "unkey"))
        self.assertEqual(self.core.confirms, 1)

    def test_tuner_hangs_after_the_unpolled_carrier(self):
        def hang(n):
            if n == 3:
                self.line.tuner.b["reply_mode"] = "silent"
        self.station(after_key=hang)
        self.assertEqual(self.run_protocol(), tp.EXIT_HUNG, self.out)
        self.assertIn("TUNER HUNG after the unpolled carrier on 03DALE", self.out)
        self.assertEqual(self.result()["hung_after"], "unpolled carrier on 03DALE")
        walks = [r for r in self.records() if r["event"] == "walk"]
        self.assertEqual((walks[-1]["verdict"], walks[-1]["after"]), ("hung", "unpolled carrier on 03DALE"))
        self.assertIn("protocol: FAIL; the tuner hung; exit 3", self.out)

    def test_tuner_hangs_after_a_polled_carrier(self):
        def hang(n):
            if n == 1:
                self.line.tuner.b["reply_mode"] = "silent"
        self.station(after_key=hang)
        self.assertEqual(self.run_protocol(), tp.EXIT_HUNG, self.out)
        self.assertIn("TUNER HUNG after the polled carrier on 03DALE", self.out)
        self.assertEqual(self.core.confirms, 1, "the run stops")

    def test_ptt_off_not_confirmed(self):
        self.station(exit5=True)
        self.assertEqual(self.run_protocol(), tp.EXIT_PTT, self.out)
        self.assertIn(tw.PTT_UNCONFIRMED, self.out)
        self.assertIn("gale-key reports exit 5", self.out)
        self.assertIsNotNone(self.ev.first("gale-key", "unkey"), "the unkey goes out")
        self.assertEqual(self.core.confirms, 1)

    def test_prepare_for_another_channel_is_refused(self):
        self.station(echo_channel=False)
        self.assertEqual(self.run_protocol(), tp.EXIT_REFUSED, self.out)
        self.assertIn("the prepare is not for 03DALE", self.out)
        self.assertIn("step_cancel", self.ev.what("core"))
        self.assertNotIn("step_confirm", self.ev.what("core"))


class Line(unittest.TestCase):
    """ANT2 (11) only in the receive-only step's switch; nothing that tunes, stores or keys."""

    def test_protocol_ops(self):
        self.assertEqual(tp.PROTOCOL_OPS, rw.WALK_OPS | {11})
        self.assertEqual(rw.WALK_OPS, {59, 64, 10, 57, 41, 60, 61, 62}, "the read-only walk is unchanged")
        self.assertFalse(tp.PROTOCOL_OPS & {5, 6, 46, 58, 63, 65, 66, 67, 44, 45, 40})

    def test_line_refuses_11_outside_the_switch_and_everything_else(self):
        for op in range(256):
            line = sim.SimLine()
            pl = tp.ProtocolLine(line)
            frame = bytes([lt.SYNC, op, 0, 0])
            if op in tp.PROTOCOL_OPS and op != 11:
                self.assertEqual(pl.write(frame), 4)
                continue
            with self.assertRaises(rw.WalkRefused, msg=op):
                pl.write(frame)
            self.assertEqual(line.tuner.commands, [], op)
        pl = tp.ProtocolLine(sim.SimLine())
        pl.ant2_open = True
        self.assertEqual(pl.write(bytes([lt.SYNC, 11, 0, 0])), 4)

    def test_select_2_closes_the_line_again(self):
        line = sim.SimLine(echo_sets=True)
        t = tp.TunerSide(lambda: line, twt.GkProbe(sim.Carrier()), lt.Timing(**twt.FAST))
        self.assertIn("ANT2 (11) confirmed", t.select(2))
        self.assertFalse(t.line.ant2_open)
        with self.assertRaises(lt.TunerError):
            t.tuner.antenna(2)  # the driver's own path: refused by the line
        self.assertIn("ANT1 (10) confirmed", t.select(1))
        silent = tp.TunerSide(lambda: sim.SimLine(), twt.GkProbe(sim.Carrier()), lt.Timing(**twt.FAST))
        with self.assertRaises(lt.TunerError):
            silent.select(1)  # no echo: not confirmed

    def test_source_sends_11_in_one_place_and_never_tunes(self):
        with open(os.path.join(TOOLS, "ldg_tuner_protocol.py"), encoding="utf-8") as f:
            src = f.read()
        code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
        self.assertEqual(len(re.findall(r'OPS\["ant2"\]', code)), 2, "PROTOCOL_OPS' name list and select only")
        for bad in ("full_tune", "memory_tune", "TxGate(True)", "tuner.tune(", "t.tune(", "Tuner.tune", "tx-unlocked", "input(", "scu17",
                    "SerialLine(conf[\"cat"):
            self.assertNotIn(bad, code, bad)
        tree = ast.parse(src)
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "TxGate":
                self.assertIsInstance(n.args[0], ast.Constant)
                self.assertIs(n.args[0].value, False)

    def test_walk_verdict(self):
        self.assertEqual(tp.walk_verdict(0, ""), "pass")
        self.assertEqual(tp.walk_verdict(2, "FAIL pre port free: x"), "refused")
        self.assertEqual(tp.walk_verdict(1, "FAIL 2 tuner safe state: RF state unknown (forward power not read: "
                                            "no reply); ant1 refused (refused-keyed); rx: nothing"), "hung")
        self.assertEqual(tp.walk_verdict(1, "FAIL 3 firmware version: no reply (timeout); rx: nothing"), "hung")
        self.assertEqual(tp.walk_verdict(1, "FAIL 4 SWR idle: forward 3.00 W: not idle, the tuner reads RF"),
                         "rf_on")
        self.assertEqual(tp.walk_verdict(1, "FAIL 1 radio unkeyed: gale-key says it is keyed"), "fail")
        self.assertEqual(tp.walk_verdict(1, "FAIL 2 tuner safe state: the tuner reports antenna 2"), "fail")

    def test_s_units(self):
        self.assertEqual([tp.s_units(n) for n in (0, 3, 9)], [0.0, 3.0, 9.0])
        self.assertAlmostEqual(tp.s_units(10), 9 + 10 / 6)
        self.assertEqual((tp.s_text(5), tp.s_text(11)), ("S5", "S9+20"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
