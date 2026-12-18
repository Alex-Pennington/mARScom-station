#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/ldg_tune_walk.py (the tune walk) and tools/ldg_tune_target.py (its LDG target).

  TMPDIR=.t python3 -I tests/test_ldg_tune_walk.py

Off air, one script, no prompts. Nothing opens a serial port or keys anything. The station is
faked: the core's step port is a TCP server on 127.0.0.1 (steps, step_prepare, step_confirm,
step_cancel), and gale-key's status and unkey sockets are Unix sockets made under $TMPDIR. The
carrier is ldg_tuner_sim.Carrier, a fake PTT timeline. The fake core's step_confirm keys it, and an
unkey on the fake unkey socket ends it.

The walk's station logic is tested through its TuneTarget interface, with FakeTarget (classes
Scenarios, Gate, Order). The LDG AT-200PC target is tested against the simulator (classes LdgTarget,
TuneCommandSet). Every scenario Alex's design lists is a test: pass, no carrier, 30 W, SWR 2.0,
reply 10 with each reason, a silent tuner, a tune longer than the carrier, port 2 reported, gale-key
keyed before step 1, gale-key exit 5, an unkey ignored, SIGTERM under the carrier.
"""
import ast
import io
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOLS = os.path.join(REPO, "tools")
sys.path.insert(0, TOOLS)

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_sim as sim  # noqa: E402
import ldg_tuner_walk as rw  # noqa: E402
import ldg_tune_walk as tw  # noqa: E402
import ldg_tune_target as tt  # noqa: E402

OPS = lt.OPS
TONE_S = 1.5  # the tests' bench tone: the walk's Limits match it
FAST = dict(reply=0.2, quiet=0.03, after_quiet=0.02, resync=0.01, read_tries=2, settle=0.005, settings=0.05)
# Strings that must never reach the walk's output or log: the fake station's frequency and call.
SECRET_HZ, SECRET_CALL = "7102000", "N0CALL"
# The core's step_prepare reply for the bench step (core docs/api.md, "step_prepare"), with members the
# real core strips (a dial, a call): the walk must never repeat them.
BENCH_PREP = {"ok": True, "prepare_id": "SP-0123456789abcdef", "expires_s": 120,
              "confirm": {"kind": "step", "step": "bench", "question": "...", "phrase": "y",
                          "service": "amateur", "channel": "HFN-3", "ptt": "rts", "tone_hz": 1000, "tone_s": TONE_S},
              "dial_hz": int(SECRET_HZ), "call": SECRET_CALL}


def shipped_services(d):
    """The shipped service tables (plans/services), installed under d as the loader requires (owned by
    this uid, writable by no one else). The walk reads its bench service from them (tw.bench_service)."""
    out = os.path.join(d, "services")
    os.makedirs(out, exist_ok=True)
    os.chmod(out, 0o755)
    shipped = os.path.join(REPO, "plans", "services")
    for name in sorted(os.listdir(shipped)):
        if name.endswith(".json"):
            shutil.copyfile(os.path.join(shipped, name), os.path.join(out, name))
            os.chmod(os.path.join(out, name), 0o644)
    return out


def limits(**kw):
    return tw.Limits(**dict(dict(tone_s=TONE_S, carrier_wait_s=0.9, abort_wait_s=0.8,
                                 status_timeout_s=0.3), **kw))


class Events:
    """Everything the fakes saw, in order: (monotonic s, who, what)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.items = []

    def add(self, who, what):
        with self._lock:
            self.items.append((time.monotonic(), who, what))

    def what(self, who=None):
        with self._lock:
            return [w for _, o, w in self.items if who is None or o == who]

    def first(self, who, what):
        with self._lock:
            return next((t for t, o, w in self.items if o == who and w == what), None)

    def last(self, who, what):
        with self._lock:
            return next((t for t, o, w in reversed(self.items) if o == who and w == what), None)


# ---- the fake station -------------------------------------------------------------------------------

class FakeGaleKey:
    """gale-key's status socket and unkey socket, under $TMPDIR. keyed follows the fake key; an unkey
    ends the carrier (unless the carrier is stuck)."""

    def __init__(self, ev, carrier, d, keyed_before=False, unhealthy=None):
        self.ev, self.carrier = ev, carrier
        self.keyed = keyed_before
        self.unhealthy = unhealthy or {}
        self.status_path = os.path.join(d, "gk.sock")
        self.unkey_path = os.path.join(d, "gk-unkey.sock")
        self.requests = []
        self._stop = False
        self.servers = []
        for path, fn in ((self.status_path, self._status), (self.unkey_path, self._unkey)):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(path)
            s.listen(16)
            s.settimeout(0.1)
            self.servers.append(s)
            threading.Thread(target=self._serve, args=(s, fn), daemon=True).start()

    def is_keyed(self):
        return self.keyed or self.carrier.on()

    def _status(self, req):
        st = {"ok": True, "service": "gale-key", "keyed": self.is_keyed(), "ptt_port": "held",
              "emcon": False, "lines": {"rts": self.is_keyed(), "dtr": False}}
        st.update(self.unhealthy)
        return st

    def _unkey(self, req):
        self.ev.add("gale-key", "unkey")
        self.carrier.unkey()
        return {"ok": True, "exit": 0, "lines_low": True, "cut": True}

    def _serve(self, srv, fn):
        while not self._stop:
            try:
                c, _ = srv.accept()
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
                req = json.loads(buf.split(b"\n", 1)[0])
                self.requests.append(req)
                c.sendall(json.dumps(fn(req)).encode() + b"\n")
            except (OSError, ValueError):
                pass
            finally:
                c.close()

    def close(self):
        self._stop = True
        for s in self.servers:
            s.close()


class FakeCore:
    """The core's local API: steps and the step calls, as core docs/api.md, "Steps", gives them.
    step_confirm keys the fake carrier and answers when the key ends."""

    def __init__(self, ev, carrier, gk, dummy_ok=True, prep=None, fwd_w=20.0, ref_w=0.2, delay_s=0.15,
                 key_fault=False, exit5=False, hang_s=0.0, tuned_ref_w=0.05):
        self.ev, self.carrier, self.gk = ev, carrier, gk
        self.dummy_ok, self.fwd_w, self.ref_w, self.delay_s = dummy_ok, fwd_w, ref_w, delay_s
        self.key_fault, self.exit5, self.hang_s, self.tuned_ref_w = key_fault, exit5, hang_s, tuned_ref_w
        self.prep = prep or json.loads(json.dumps(BENCH_PREP))
        self.prepared_at = None
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                while True:
                    raw = self.rfile.readline()
                    if not raw:
                        return
                    rep = outer.handle(json.loads(raw))
                    self.wfile.write(json.dumps(rep).encode() + b"\n")
                    self.wfile.flush()

        class S(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.srv = S(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addr = f"127.0.0.1:{self.srv.server_address[1]}"

    def handle(self, req):
        cmd = req.get("cmd")
        self.ev.add("core", cmd)
        if cmd == "steps":
            return {"ok": True, "steps": {"ok": True, "dummy_load": {"ok": self.dummy_ok, "why": "" if self.dummy_ok
                                                                       else "not confirmed"},
                                          "bench": {"ok": True, "channel": SECRET_HZ}}}
        if cmd == "step_prepare":
            self.prepared_at = time.monotonic()
            return self.prep
        if cmd == "step_cancel":
            return {"ok": True, "prepare_id": req.get("prepare_id"), "dropped": True, "released": True}
        if cmd == "step_confirm":
            if req.get("confirm") != "Y" or req.get("answer") != "y" \
                    or req.get("prepare_id") != self.prep.get("prepare_id"):
                return {"ok": False, "error": "the station controller: wrong answer"}
            if time.monotonic() - self.prepared_at < 0.5:
                return {"ok": False, "error": "sooner than 0.5 s after the prepare"}
            if self.key_fault:
                return {"ok": False, "error": "the station controller: refused", "exit": 3, "keyed": False,
                        "keyed_s": 0, "unkey": None}
            t0 = time.monotonic()
            self.carrier.key(self.fwd_w, self.ref_w, TONE_S, self.delay_s, self.tuned_ref_w)
            self.ev.add("core", "keyed")
            while self.carrier.on() or time.monotonic() < t0 + self.delay_s:
                time.sleep(0.01)
            if self.hang_s:
                time.sleep(self.hang_s)
            keyed_s = round(time.monotonic() - t0, 1)
            cut = self.carrier.unkeyed_at is not None
            if self.exit5:
                return {"ok": False, "error": "the station controller: PTT off not confirmed", "exit": 5,
                        "keyed": True, "keyed_s": keyed_s, "unkey": "FAILED"}
            if cut:
                return {"ok": False, "error": "the station controller: cut", "exit": 4, "keyed": True,
                        "keyed_s": keyed_s, "unkey": "sent"}
            return {"ok": True, "step": "bench", "exit": 0, "reason": "", "keyed": True, "keyed_s": keyed_s,
                    "unkey": "sent"}
        return {"ok": False, "error": "unknown"}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeTarget(tw.TuneTarget):
    """A tuner that fills the walk's interface from the fake carrier, and records what it was asked."""

    max_tune_w, min_tune_w, rf_on_w = 25, 5, 1.0

    def __init__(self, ev, carrier, port=1, tune="ok", tune_s=0.1, silent=False, silent_under_carrier=False):
        self.ev, self.c = ev, carrier
        self.port, self.tune, self.tune_s = port, tune, tune_s
        self.silent, self.silent_under_carrier = silent, silent_under_carrier
        self.gates = []

    def _check(self):
        if self.silent or (self.silent_under_carrier and self.c.start is not None):
            time.sleep(0.05)
            raise tw.TargetError("no reply (timeout)")

    def preflight(self):
        return "fake tuner"

    def open(self):
        self.ev.add("tuner", "open")
        return "open"

    def select_port(self, port):
        self._check()
        self.ev.add("tuner", f"select {port}")
        if self.port != port:
            raise tw.TargetRefused(f"the tuner reports antenna {self.port}, not {port}")
        return f"port {port} confirmed"

    def bypass(self):
        self.ev.add("tuner", "bypass asked")
        self._check()
        f, _ = self.c.power_cw()
        if f >= lt.RF_ON_CW:
            raise tw.TargetRefused("RF is on; bypass refused")
        self.ev.add("tuner", "bypass")
        return "bypass"

    def read_power(self):
        self._check()
        f, r = self.c.power_cw()
        return f / 100, r / 100

    def read_meters(self):
        f, r = self.read_power()
        return {"fwd_w": f, "ref_w": r, "swr": lt.swr_from_fwd_ref(int(f * 100), int(r * 100))}

    def full_tune(self, gate, budget_s):
        self.gates.append(gate.unlocked)
        if not gate.unlocked:
            raise tw.TargetRefused("TX is locked")
        self.ev.add("tuner", "tune")
        t0 = time.monotonic()
        if self.tune_s > budget_s:
            time.sleep(budget_s)
            return {"ok": False, "reason": "timeout", "tune_ms": round((time.monotonic() - t0) * 1000)}
        time.sleep(self.tune_s)
        if self.tune != "ok":
            return {"ok": False, "reason": self.tune, "tune_ms": round((time.monotonic() - t0) * 1000)}
        self.c.tuned = True
        return {"ok": True, "reason": None, "tune_ms": round((time.monotonic() - t0) * 1000)}


def _scratch_base():
    """The worktree's .t/tmp (or $TMPDIR when set), never the system temp folder."""
    base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t", "tmp")
    os.makedirs(base, exist_ok=True)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="tw-", dir=_scratch_base())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.ev = Events()
        self.carrier = sim.Carrier()
        self.addCleanup(self.carrier.release)
        self.log_path = os.path.join(self.d, "log.jsonl")

    def station(self, gk=None, **core):
        self.gk = FakeGaleKey(self.ev, self.carrier, self.d, **(gk or {}))
        self.addCleanup(self.gk.close)
        self.core = FakeCore(self.ev, self.carrier, self.gk, **core)
        self.addCleanup(self.core.close)

    def run_walk(self, target, lim=None, **kw):
        out = io.StringIO()
        gk = tw.GaleKey(self.gk.status_path, self.gk.unkey_path, 1.0)
        kw.setdefault("services_dir", shipped_services(self.d))
        code = tw.walk(target, tw.CoreSteps(self.core.addr, timeout=5, confirm_timeout=30), gk, out,
                       limits=lim or limits(), log=lt.Log(self.log_path, quiet=True), owner_uid=os.getuid(), **kw)
        self.out = out.getvalue()
        return code

    def logged(self):
        with open(self.log_path) as f:
            recs = [json.loads(ln) for ln in f]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["event"], "tune_walk")
        return recs[0]

    def assert_unkey_before_bypass(self):
        """Every abort: the unkey went out before any bypass that followed the key."""
        keyed = self.ev.first("core", "keyed") or self.ev.first("core", "step_confirm")
        unkey = self.ev.first("gale-key", "unkey")
        self.assertIsNotNone(unkey, self.out)
        for t, who, what in self.ev.items:
            if who == "tuner" and what in ("bypass", "bypass asked") and keyed is not None and t > keyed:
                self.assertLess(unkey, t, self.out)

    def assert_clean_output(self):
        text = "\n".join(ln for ln in self.out.splitlines() if not ln.startswith("walk: raw log "))
        if os.path.exists(self.log_path):
            with open(self.log_path) as f:
                text += f.read()
        self.assertNotIn(SECRET_HZ, text)
        self.assertNotIn(SECRET_CALL, text)
        self.assertNotIn("HFN-3", text)  # not even the channel's label
        self.assertIsNone(re.search(r"\b\d{7,8}\b", text), text)  # nothing that reads as a dial in Hz
        self.assertNotIn(self.d, text)  # no socket or port path (the raw log's own path is printed once)


# ---- the station logic, through the interface ------------------------------------------------------------

class Scenarios(Base):
    def test_pass(self):
        self.station()
        t = FakeTarget(self.ev, self.carrier)
        code = self.run_walk(t)
        self.assertEqual(code, tw.EXIT_OK, self.out)
        for ln in ("PASS pre tuner port", "PASS pre dummy load", "PASS pre gale-key", "PASS pre ANT1",
                   "PASS pre idle", "PASS pre bench prepare", "PASS 1 carrier", "PASS 2 full tune",
                   "PASS 4 tuned", "PASS 5 tone end", "PASS 6 bypass"):
            self.assertIn(ln, self.out)
        self.assertNotIn("FAIL", self.out)
        self.assertIsNone(self.ev.first("gale-key", "unkey"), "a clean pass sends no unkey")
        self.assertEqual(t.gates, [True])
        tuner = [x for x in self.ev.what("tuner") if x != "bypass asked"]
        self.assertEqual(tuner[-2:], ["tune", "bypass"])
        self.assertGreater(self.ev.last("tuner", "bypass"), self.ev.last("tuner", "tune"))
        rec = self.logged()
        self.assertEqual((rec["kind"], rec["reason"], rec["cut"], rec["bypass"], rec["result"]),
                         ("full", None, False, "sent", 0))
        self.assertEqual(rec["step"]["exit"], 0)
        self.assertEqual(rec["step"]["unkey"], "sent")
        for k in ("idle", "carrier", "tuned", "end"):
            self.assertIn(k, rec["meters"])
        self.assertGreater(rec["meters"]["carrier"]["fwd_w"], 5)
        self.assertLess(rec["meters"]["end"]["fwd_w"], 1)
        self.assertIsInstance(rec["tune_ms"], int)
        self.assertIsInstance(rec["carrier_ms"], int)
        self.assertIn("utc", rec)
        self.assert_clean_output()

    def abort_case(self, target, code=tw.EXIT_FAIL, tune_sent=False, lim=None, **core):
        self.station(**core)
        rc = self.run_walk(target, lim)
        self.assertEqual(rc, code, self.out)
        self.assertEqual("tune" in self.ev.what("tuner"), tune_sent, self.out)
        self.assert_unkey_before_bypass()
        self.assertTrue(self.logged()["cut"])
        self.assert_clean_output()
        return rc

    def test_no_carrier(self):
        self.abort_case(FakeTarget(self.ev, self.carrier), fwd_w=0.0)
        self.assertIn("no carrier", self.out)
        self.assertIn("full tune not sent", self.out)
        self.assertIn("PASS abort bypass", self.out)

    def test_late_carrier(self):
        self.abort_case(FakeTarget(self.ev, self.carrier), delay_s=1.2)
        self.assertIn("no carrier", self.out)

    def test_30_w(self):
        self.abort_case(FakeTarget(self.ev, self.carrier), fwd_w=30.0)
        self.assertIn("forward 30.00 W, above 25 W", self.out)

    def test_25_w_passes(self):
        self.station(fwd_w=25.0)
        self.assertEqual(self.run_walk(FakeTarget(self.ev, self.carrier)), tw.EXIT_OK, self.out)

    def test_swr_2(self):
        # SWR 2.0: rho 1/3, reflected = forward / 9
        self.abort_case(FakeTarget(self.ev, self.carrier), fwd_w=18.0, ref_w=2.0)
        self.assertIn("SWR 2.0 in bypass", self.out)

    def test_reply_10_each_reason(self):
        for reason, text in (("no-rf", "reason 0: no RF"), ("rf-lost", "reason 1: RF lost"),
                             ("above-threshold", "reason 2: SWR above the threshold")):
            with self.subTest(reason=reason):
                self.setUp()
                self.abort_case(FakeTarget(self.ev, self.carrier, tune=reason), tune_sent=True)
                self.assertIn(f"FAIL 2 full tune: reply 10, {text}", self.out)
                self.assertEqual(self.logged()["reason"], reason)

    def test_silent_tuner_from_the_start_refuses_before_the_prepare(self):
        self.station()
        code = self.run_walk(FakeTarget(self.ev, self.carrier, silent=True))
        self.assertEqual(code, tw.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre ANT1", self.out)
        self.assertNotIn("step_prepare", self.ev.what("core"))
        self.assertIsNone(self.carrier.start)

    def test_no_service_opted_in_refuses_before_the_prepare(self):
        """The bench service is the one table with keying.step0_bench: none, or a table that cannot
        be read, refuses before the prepare and nothing keys."""
        self.station()
        empty = os.path.join(self.d, "no-tables")
        os.makedirs(empty)
        os.chmod(empty, 0o755)
        code = self.run_walk(FakeTarget(self.ev, self.carrier), services_dir=empty)
        self.assertEqual(code, tw.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre bench prepare: the service tables", self.out)
        self.assertNotIn("step_prepare", self.ev.what("core"))
        self.assertIsNone(self.carrier.start)

    def test_tuner_silent_under_the_carrier_cannot_confirm_ptt_off(self):
        self.station()
        code = self.run_walk(FakeTarget(self.ev, self.carrier, silent_under_carrier=True))
        self.assertEqual(code, tw.EXIT_PTT, self.out)
        self.assertIn(tw.PTT_UNCONFIRMED, self.out)
        self.assertIsNotNone(self.ev.first("gale-key", "unkey"))
        self.assertEqual(self.ev.what("tuner").count("bypass"), 1, "only the precondition's 57")

    def test_tune_longer_than_the_carrier(self):
        self.abort_case(FakeTarget(self.ev, self.carrier, tune_s=5.0), tune_sent=True)
        self.assertIn("no reply to the tune", self.out)

    def test_port_2_reported_stops_before_the_prepare(self):
        self.station()
        code = self.run_walk(FakeTarget(self.ev, self.carrier, port=2))
        self.assertEqual(code, tw.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre ANT1", self.out)
        self.assertNotIn("step_prepare", self.ev.what("core"))
        self.assertNotIn("bypass", self.ev.what("tuner"))

    def test_gale_key_keyed_before_step_1(self):
        self.station(gk={"keyed_before": True})
        code = self.run_walk(FakeTarget(self.ev, self.carrier))
        self.assertEqual(code, tw.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre gale-key: gale-key says it is keyed", self.out)
        self.assertEqual(self.ev.what("tuner"), [])
        self.assertNotIn("step_prepare", self.ev.what("core"))

    def test_gale_key_unhealthy(self):
        for bad in ({"ptt_port": "not held"}, {"emcon": True}, {"ok": False}, {"lines": {"rts": True, "dtr": False}}):
            with self.subTest(bad=bad):
                self.setUp()
                self.station(gk={"unhealthy": bad})
                self.assertEqual(self.run_walk(FakeTarget(self.ev, self.carrier)), tw.EXIT_REFUSED, self.out)
                self.assertIn("FAIL pre gale-key", self.out)

    def test_dummy_load_not_confirmed(self):
        self.station(dummy_ok=False)
        self.assertEqual(self.run_walk(FakeTarget(self.ev, self.carrier)), tw.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre dummy load", self.out)
        self.assertNotIn("step_prepare", self.ev.what("core"))

    def test_gale_key_exit_5(self):
        self.station(exit5=True)
        code = self.run_walk(FakeTarget(self.ev, self.carrier))
        self.assertEqual(code, tw.EXIT_PTT, self.out)
        self.assertIn("gale-key reports exit 5", self.out)
        self.assertIn(tw.PTT_UNCONFIRMED, self.out)
        self.assertIsNotNone(self.ev.first("gale-key", "unkey"), "PTT drops first, always: the unkey goes out")
        tuner = self.ev.what("tuner")
        self.assertEqual(tuner.count("bypass"), 1, "only the precondition's 57: none after the key")

    def test_unkey_ignored(self):
        self.carrier.stuck = True
        self.station(fwd_w=30.0)
        code = self.run_walk(FakeTarget(self.ev, self.carrier))
        self.assertEqual(code, tw.EXIT_PTT, self.out)
        self.assertIsNotNone(self.ev.first("gale-key", "unkey"))
        self.assertIn(tw.PTT_UNCONFIRMED, self.out)
        self.assertEqual(self.ev.what("tuner").count("bypass"), 1, "no 57 after the unkey")
        self.assertEqual(self.logged()["bypass"], "not sent: PTT off not confirmed")

    def test_sigterm_under_the_carrier(self):
        self.station()
        t = FakeTarget(self.ev, self.carrier)

        def fire():
            while not self.carrier.on():
                time.sleep(0.01)
            time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=fire, daemon=True).start()
        old = signal.getsignal(signal.SIGTERM)
        code = self.run_walk(t)
        self.assertIs(signal.getsignal(signal.SIGTERM), old, "the walk restores the handler")
        self.assertEqual(code, tw.EXIT_FAIL, self.out)
        self.assertIn("signal SIGTERM", self.out)
        self.assert_unkey_before_bypass()
        self.assertIn("PASS abort bypass", self.out)

    def test_gale_key_fault_before_the_carrier(self):
        self.abort_case(FakeTarget(self.ev, self.carrier), key_fault=True)
        self.assertIn("gale-key fault", self.out)

    def test_short_carrier_left_skips_step_4(self):
        self.station()
        code = self.run_walk(FakeTarget(self.ev, self.carrier, tune_s=0.75))
        self.assertEqual(code, tw.EXIT_OK, self.out)
        self.assertIn("SKIP 4 tuned", self.out)

    def test_wrong_prepares_are_cancelled_and_refused(self):
        base = BENCH_PREP
        for change in ({"service": "mars"}, {"tone_hz": 1500}, {"tone_s": 10}, {"kind": "step", "step": "first_on_air"},
                       {"phrase": ""}):
            with self.subTest(change=change):
                self.setUp()
                prep = json.loads(json.dumps(base))
                prep["confirm"].update(change)
                self.station(prep=prep)
                self.assertEqual(self.run_walk(FakeTarget(self.ev, self.carrier)), tw.EXIT_REFUSED, self.out)
                self.assertIn("FAIL pre bench prepare", self.out)
                self.assertIn("step_cancel", self.ev.what("core"))
                self.assertNotIn("step_confirm", self.ev.what("core"))
        self.setUp()
        self.station(prep={"ok": False, "error": "the station controller: a step is under way"})
        self.assertEqual(self.run_walk(FakeTarget(self.ev, self.carrier)), tw.EXIT_REFUSED)
        self.assertIn("a step is under way", self.out)


class Gate(Base):
    """Ruling 2: the TX gate opens only in open_tx_gate, after the bench prepare passes with
    DUMMY LOAD confirmed; nothing hand-set opens it."""

    PREP = {"ok": True, "prepare_id": "SP-1", "confirm": {"kind": "bench", "phrase": "y", "service": "amateur",
                                                           "tone_hz": 1000, "tone_s": 5}}
    STEPS = {"ok": True, "steps": {"dummy_load": {"ok": True}}}

    def test_open_tx_gate(self):
        svc = tw.bench_service(shipped_services(self.d), os.getuid())  # the shipped Step 0 service
        self.assertTrue(tw.open_tx_gate(self.PREP, self.STEPS, service=svc).unlocked)
        core_shape = json.loads(json.dumps(self.PREP))
        core_shape["confirm"].update(kind="step", step="bench")
        self.assertTrue(tw.open_tx_gate(core_shape, self.STEPS, service=svc).unlocked)
        bad_steps = ({"ok": True, "steps": {"dummy_load": {"ok": False}}}, {"ok": False}, None, {},
                     {"steps": {"dummy_load": {"ok": "yes"}}})
        for s in bad_steps:
            with self.assertRaises(tw.GateRefused, msg=s):
                tw.open_tx_gate(self.PREP, s, service=svc)
        for change in ({"kind": "first"}, {"service": "mars"}, {"tone_hz": 999}, {"tone_s": 4},
                       {"phrase": None}):
            p = json.loads(json.dumps(self.PREP))
            p["confirm"].update(change)
            with self.assertRaises(tw.GateRefused, msg=change):
                tw.open_tx_gate(p, self.STEPS, service=svc)
        for p in (None, {"ok": False}, dict(self.PREP, prepare_id=None), dict(self.PREP, ok="true")):
            with self.assertRaises(tw.GateRefused):
                tw.open_tx_gate(p, self.STEPS, service=svc)

    def test_gate_opens_in_one_function_only(self):
        """Every TxGate built in tools/ outside a test: TxGate(False), or the daemon's
        simulator-only expression, or open_tx_gate's TxGate(True). Nothing else."""
        opened = []
        for name in sorted(os.listdir(TOOLS)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(TOOLS, name), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            funcs = {}
            for fn in ast.walk(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for n in ast.walk(fn):
                        funcs.setdefault(id(n), fn.name)
            for n in ast.walk(tree):
                if isinstance(n, ast.Call) and (getattr(n.func, "attr", None) == "TxGate"
                                                or getattr(n.func, "id", None) == "TxGate"):
                    a = n.args[0] if n.args else None
                    if isinstance(a, ast.Constant) and a.value is False:
                        continue
                    opened.append((name, funcs.get(id(n)), ast.unparse(a) if a else ""))
        self.assertEqual(sorted(opened), [
            ("ldg_tune_walk.py", "open_tx_gate", "True"),
            ("ldg_tuner.py", "__init__", "simulate is True and conf.get('tx-unlocked') == 'yes'"),
        ])

    def test_the_walk_reads_no_hand_set_flag(self):
        for path in ("ldg_tune_walk.py", "ldg_tune_target.py"):
            with open(os.path.join(TOOLS, path), encoding="utf-8") as f:
                src = f.read()
            code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
            tree = ast.parse(src)
            strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            self.assertFalse([s for s in strings if s == "tx-unlocked"], path)
            self.assertNotIn("--force", code)
            self.assertNotIn("input(", code)  # no prompt: the exit code is the only gate

    def test_gate_is_the_tuners_only_for_the_tune(self):
        self.station()
        line = sim.SimLine(echo_sets=True)
        line.tuner.rf = self.carrier
        t = tt.LdgTarget({"log": self.log_path}, open_line=lambda: line, probe=GkProbe(self.carrier),
                         timing=lt.Timing(**FAST), raw_log=os.path.join(self.d, "raw.log"))
        seen = []
        orig = lt.Tuner.tune

        def spy(tuner, kind, bypass_on_fail=True):
            seen.append(tuner.gate.unlocked)
            return orig(tuner, kind, bypass_on_fail)
        lt.Tuner.tune = spy
        self.addCleanup(setattr, lt.Tuner, "tune", orig)
        t.preflight = lambda: "sim"
        code = self.run_walk(t)
        self.assertEqual(code, tw.EXIT_OK, self.out)
        self.assertEqual(seen, [True])
        self.assertFalse(t.tuner.gate.unlocked)


class Order(Base):
    def test_the_gate_opens_after_the_prepare_and_before_the_confirm(self):
        self.station()
        w = tw.Walk(FakeTarget(self.ev, self.carrier), tw.CoreSteps(self.core.addr, timeout=5, confirm_timeout=30),
                    tw.GaleKey(self.gk.status_path, self.gk.unkey_path, 1.0), io.StringIO(), limits=limits(),
                    services_dir=shipped_services(self.d), owner_uid=os.getuid())
        self.assertEqual(w.run(), tw.EXIT_OK)
        e = w.events
        self.assertLess(e.index("step_prepare"), e.index("gate_open"))
        self.assertLess(e.index("gate_open"), e.index("confirm"))
        self.assertLess(e.index("confirm"), e.index("tune"))
        self.assertEqual(e.count("gate_open"), 1)
        self.assertNotIn("unkey", e)


# ---- the LDG target, against the simulator ---------------------------------------------------------------

class GkProbe:
    """Rule 2's keyed probe, from the fake carrier."""

    def __init__(self, carrier):
        self.c = carrier

    def check(self):
        return (True, "test: keyed") if self.c.on() else (False, "test: not keyed")


class LdgTarget(Base):
    def target(self, **beh):
        self.line = sim.SimLine(**dict(dict(echo_sets=True), **beh))
        self.line.tuner.rf = self.carrier
        t = tt.LdgTarget({"log": self.log_path, "port": "/dev/serial/by-id/x", "socket": None},
                         open_line=lambda: self.line, probe=GkProbe(self.carrier), timing=lt.Timing(**FAST),
                         raw_log=os.path.join(self.d, "raw.log"), port_check=lambda c: None,
                         holders_of=lambda p: ([], 0), daemon_up=lambda p: False)
        return t

    def sent(self):
        return [c["cmd"] for c in self.line.tuner.commands if c["accepted"]]

    def test_pass_through_the_simulator(self):
        self.station()
        code = self.run_walk(self.target())
        self.assertEqual(code, tw.EXIT_OK, self.out)
        s = self.sent()
        self.assertEqual(s.count(OPS["full_tune"]), 1)
        self.assertLess(s.index(OPS["ant1"]), s.index(OPS["settings"]))
        self.assertLess(s.index(OPS["settings"]), s.index(OPS["bypass"]))
        self.assertEqual(s[-1], OPS["bypass"])
        self.assertTrue(set(s) <= tt.TUNE_WALK_OPS, s)
        self.assertIn("SWR", self.out)
        with open(os.path.join(self.d, "raw.log")) as f:
            self.assertIn("step 2", f.read())
        self.assert_clean_output()

    def test_port_2_reported_by_ant1s_echo(self):
        self.station()
        self.assertEqual(self.run_walk(self.target(antenna_report="port2")), tw.EXIT_REFUSED, self.out)
        self.assertIn("reports antenna 2", self.out)
        self.assertNotIn(OPS["bypass"], self.sent())
        self.assertNotIn("step_prepare", self.ev.what("core"))

    def test_port_2_reported_by_the_settings_read(self):
        self.station()
        self.assertEqual(self.run_walk(self.target(antenna_report="port2_on_settings")), tw.EXIT_REFUSED, self.out)
        self.assertIn("settings read (40) reports antenna 2", self.out)
        self.assertNotIn(OPS["bypass"], self.sent())

    def test_silent_tuner(self):
        self.station()
        self.assertEqual(self.run_walk(self.target(reply_mode="silent")), tw.EXIT_REFUSED, self.out)
        self.assertIn("FAIL pre ANT1", self.out)
        self.assertIn("rx: nothing", self.out)
        self.assertNotIn("step_prepare", self.ev.what("core"))

    def test_reply_10_through_the_simulator(self):
        for res, reason in (("no_rf", "no-rf"), ("rf_lost", "rf-lost"), ("above", "above-threshold")):
            with self.subTest(res=res):
                self.setUp()
                self.station()
                self.assertEqual(self.run_walk(self.target(tune_result=res)), tw.EXIT_FAIL, self.out)
                self.assertEqual(self.logged()["reason"], reason)
                s = self.sent()
                self.assertEqual(s[-1], OPS["bypass"])
                unkey = self.ev.first("gale-key", "unkey")
                last57 = [c["t"] for c in self.line.tuner.commands if c["accepted"] and c["cmd"] == OPS["bypass"]][-1]
                self.assertLess(unkey, last57)

    def test_tune_longer_than_the_carrier_through_the_simulator(self):
        self.station()
        self.assertEqual(self.run_walk(self.target(tune_delay_s=3.0)), tw.EXIT_FAIL, self.out)
        self.assertEqual(self.logged()["reason"], "timeout")
        self.assert_unkey_before_bypass()

    def test_30_w_through_the_simulator(self):
        self.station(fwd_w=30.0)
        self.assertEqual(self.run_walk(self.target()), tw.EXIT_FAIL, self.out)
        self.assertNotIn(OPS["full_tune"], self.sent())
        unkey = self.ev.first("gale-key", "unkey")
        after = [c for c in self.line.tuner.commands if c["accepted"] and c["t"] > (self.ev.first("core", "keyed"))]
        b = [c["t"] for c in after if c["cmd"] == OPS["bypass"]]
        self.assertTrue(b and all(unkey < x for x in b))

    def test_swr_reply_formula_is_reported(self):
        t = self.target()
        t.open()
        self.carrier.key(20.0, ref_w=2.2222, tone_s=1.0)
        m = t.read_meters()
        self.assertAlmostEqual(m["swr"], 2.0, delta=0.03)  # p2 is a whole number: 28 for rho^2 1/9
        self.assertEqual(m["antenna"], 1)
        t.close()


class TuneCommandSet(unittest.TestCase):
    """The tune walk's allow-list: the read-only walk's, plus 6 and 40. Never 5, 11, 58, 63, 46, 65,
    66, 67, 44 or 45, and no key or PTT frame to the tuner."""

    NEVER = {5, 11, 58, 63, 46, 65, 66, 67, 44, 45}

    def test_tune_walk_ops(self):
        self.assertEqual(tt.TUNE_WALK_OPS, rw.WALK_OPS | {6, 40})
        self.assertEqual(tt.TUNE_WALK_OPS, {59, 64, 10, 57, 41, 60, 61, 62, 6, 40})
        self.assertFalse(tt.TUNE_WALK_OPS & self.NEVER)
        self.assertTrue(tt.TUNE_WALK_OPS <= set(lt.ALLOWED))
        self.assertEqual(rw.WALK_OPS, {59, 64, 10, 57, 41, 60, 61, 62}, "the read-only walk is unchanged")

    def test_line_refuses_every_other_command(self):
        for op in range(256):
            line = sim.SimLine()
            wl = tt.TuneWalkLine(line)
            frame = bytes([lt.SYNC, op, 0, 0])
            if op in tt.TUNE_WALK_OPS:
                self.assertEqual(wl.write(frame), 4)
            else:
                with self.assertRaises(rw.WalkRefused, msg=op):
                    wl.write(frame)
                self.assertEqual(line.tuner.commands, [], op)

    def test_6_leaves_send_only_through_tune(self):
        line = sim.SimLine()
        t = lt.Tuner(tt.TuneWalkLine(line), GkProbe(sim.Carrier()), lt.TxGate(True), lt.Timing(**FAST))
        with self.assertRaises(lt.Refused):
            t._send(OPS["full_tune"])
        with self.assertRaises(lt.TunerError):
            t.tune("memory")  # 5 is not on the line
        self.assertNotIn(OPS["memory_tune"], line.sent())
        self.assertNotIn(OPS["full_tune"], line.sent())

    def test_ant2_is_refused(self):
        t = tt.LdgTarget({}, open_line=sim.SimLine, probe=GkProbe(sim.Carrier()), timing=lt.Timing(**FAST))
        t.open()
        with self.assertRaises(tw.TargetRefused):
            t.select_port(2)
        with self.assertRaises(lt.TunerError):
            t.tuner.antenna(2)
        self.assertNotIn(OPS["ant2"], t.line._line.sent())

    def test_station_logic_names_no_ldg_specifics(self):
        """The walk's station logic drives the tuner only through TuneTarget: it never names the
        driver's opcodes, frames, Tuner, the line or the LDG target, except in main()'s wiring."""
        with open(os.path.join(TOOLS, "ldg_tune_walk.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        inside_main = {id(n) for n in ast.walk(main)}
        used = set()
        for n in ast.walk(tree):
            if id(n) in inside_main:
                continue
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "lt":
                used.add(n.attr)
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    self.assertNotIn(a.name, ("ldg_tune_target", "ldg_tuner_walk", "serial"))
        self.assertEqual(used, {"TxGate", "swr_from_fwd_ref", "DEFAULT_GALE_KEY_SOCKET", "gale_key_status", "REPO"})

    def test_no_key_or_ptt_to_the_tuner_and_gale_key_asks(self):
        for path in ("ldg_tune_walk.py", "ldg_tune_target.py"):
            with open(os.path.join(TOOLS, path), encoding="utf-8") as f:
                code = "\n".join(ln.split("#", 1)[0] for ln in f.read().splitlines())
            for bad in ("scu17-ptt", "ptt-port", "cat-ptt", "set_ptt", '"key"', "tx_meter", "radio_drivers",
                        "gale_rx", "SerialLine(conf[\"cat", "memory_tune", "store()", "recall("):
                self.assertNotIn(bad, code, (path, bad))
        # gale-key: status and unkey only
        with open(os.path.join(TOOLS, "ldg_tune_walk.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(sorted(set(re.findall(r'\{"cmd":\s*"(\w+)"', src))),
                         ["step_cancel", "step_confirm", "step_prepare", "steps", "unkey"])


class TakeOver(unittest.TestCase):
    """--take-over: inside the engineering take-over the carrier goes through eng_direct (eng_gates), and gale-key's
    status is the guard's held port; outside one the walk refuses before anything is keyed."""

    def setUp(self):
        base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t")
        os.makedirs(base, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="tune-walk-to.", dir=base)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.conf = os.path.join(self.tmp, "ldg-tuner.conf")
        with open(self.conf, "w") as f:
            f.write(f"log = {os.path.join(self.tmp, 'log.jsonl')}\n")

    def test_outside_a_take_over_it_refuses(self):
        import unittest.mock
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(tw.main(["--conf", self.conf, "--take-over"], out), tw.EXIT_REFUSED)
        self.assertIn("FAIL pre take-over", out.getvalue())
        self.assertIn("nothing was keyed", out.getvalue())

    def test_inside_the_core_and_gale_key_are_the_take_over_s(self):
        import unittest.mock
        import eng_direct
        asked, got = [], {}
        gk = type("GK", (), {"status": lambda self, timeout=None: asked.append(timeout) or {"keyed": False}})()
        core = object()

        def walk(target, c, g, out, log=None):
            got.update(target=target, core=c, gk=g)
            target.probe.ask()
            return 0
        with unittest.mock.patch.object(eng_direct, "walk_session", lambda: ("S", gk)), \
                unittest.mock.patch.object(eng_direct, "DirectCore", lambda s, g: core if (s, g) == ("S", gk) else None), \
                unittest.mock.patch.object(tw, "walk", walk):
            self.assertEqual(tw.main(["--conf", self.conf, "--take-over"], io.StringIO()), 0)
        self.assertIs(got["core"], core)
        self.assertIs(got["gk"], gk)
        self.assertEqual(asked, [1.0])


if __name__ == "__main__":
    unittest.main(verbosity=1)
