#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/ldg_tune_walk.py (the tune walk) and tools/ldg_tune_target.py (its LDG target).

  TMPDIR=.t python3 -I tests/test_ldg_tune_walk.py

Off air, one script, no prompts. Nothing opens a serial port or keys anything. The tuner is the
simulator (tools/ldg_tuner_sim.py). The walk's run against a message core (the scenarios of the
design) is not tested here: no test stands a hand-written core in for the real one (Alex, 2027-01-02).
What stays is the tool's own logic: the TX gate's source rules, the LDG target's read of the
simulator, the allow-list of tune commands and the take-over guard.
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

# ---- the station logic, through the interface ------------------------------------------------------------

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
