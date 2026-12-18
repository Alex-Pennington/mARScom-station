#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tuner-primitive (#111): one interface for an antenna tuner, a provider behind it, and the station
check that reads what the provider says it can do. Layer: Physical, under the link controller.

  tuner_primitive.py sim-walk [--dir D]      T1: the simulator provider, every operation, and the scan-plan check
                                             both ways. No core, no station, nothing keyed.
  tuner_primitive.py scan-check --plan F --tt-s S [--settle-s S] [--recall-max-s S] [--memories F]
                                             a scan plan against a simulated tuner (the check's own CLI)
  tuner_primitive.py live [--conf F] [--take-over]
                                             the LDG on the station, into the dummy load, RF off the whole time:
                                             select ANT1, bypass, read, idle, recall (timed), stop. Keys nothing.

The interface (TunerProvider, a TuneTarget with the primitive's names):

  describe()                the capabilities, static, no I/O
  select_port(n)            the port, read back; refused unless the read-back names port n
  bypass()                  relays to bypass
  tune(gate, budget_s)      one full tune, a transmit: only with the station's gate open (the walk's alias:
                            full_tune). Returns ok, or one reason (REASONS of the tune walk)
  recall(freq_hz)           a stored match applied: "applied", "none" (nothing stored, nothing moved) or "moving"
  read()                    forward W, reflected W, SWR, settled or moving
  idle()                    (bool, detail), built on idle_facts(): two reads below rf_on_w, settled, the
                            port read back equal to the port last selected
  stop()                    nothing moving, the gate shut
Every relay change is made with RF off (the tuner's rule 2). The primitive never keys: a tune is a call
with the gate the station opened, and the gate is the caller's.

Today's station (Alex, 2026-12-09, "Build for today's setup"): the LDG AT-200PC on ANT1, the dummy load,
and a simulator. Tuning on ANT2, the air antenna, is held until the station is reconfigured: describe()
lists ANT2 as held, and select_port(2) is refused. A tuner that needs a keyed tune on an untuned channel
cannot serve a scan plan, because no keyed tune is ever automatic today.

The scan-plan check (scan_check): a tuner serves a scanning plan for a transceiver when, for the service's
Maximum Tune Time Tt (the service table's column, MIL-STD-188-141B Annex B "maximum tune-up delay for
slowest tuner in system", reported as TT1-8, A.5.6.6.2.3):
  * the tuner's recall time is known (a tuner whose time is not measured fails the check closed), and
    recall max + the radio's tune order settle fits in Tt; and
  * every channel of the plan has a stored match. A recall that answers "none" would need a keyed full
    tune before the reply, which is never automatic, so the plan is refused for that radio and the
    radio runs the channel (or the plan) single-channel.
A service with no Maximum Tune Time refuses the check (it fails closed). The column is not in the
service table's schema yet (docs/services.md, "not in the table"); the caller supplies it.
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ldg_tuner as lt  # noqa: E402
import ldg_tune_target as ltt  # noqa: E402
from ldg_tune_walk import REASONS, TargetError, TargetRefused, TuneTarget  # noqa: E402

PRIMITIVE = "tuner/1"
KINDS = ("external-relay", "radio-internal", "external-stepper")
EXIT_OK, EXIT_FAIL, EXIT_REFUSED = 0, 1, 2


# ---- the capability description ---------------------------------------------------------------

def capabilities(kind, ports, ports_held, has_memories, recall_s, tune_s, needs_carrier, meters, rf_on_w,
                 verified=True):
    """The one shape every provider's describe() answers. recall_s and tune_s are {"typical", "max"} in
    seconds, each a number or None (not measured: the scan check fails closed on None)."""
    if kind not in KINDS:
        raise ValueError(f"kind is one of {KINDS}")
    if meters not in ("calibrated", "relative"):
        raise ValueError("meters is calibrated or relative")
    return {"interface": PRIMITIVE, "kind": kind, "ports": tuple(ports), "ports_held": tuple(ports_held),
            "has_memories": bool(has_memories), "recall_time_s": dict(recall_s), "tune_time_s": dict(tune_s),
            "needs_carrier": needs_carrier, "meters": meters, "rf_on_w": rf_on_w, "verified": bool(verified)}


class TunerProvider(TuneTarget):
    """TuneTarget with the primitive's names. preflight, open, begin, select_port, bypass, read_power,
    read_meters, full_tune, fail_detail and close are the walk's, unchanged."""

    def describe(self):
        raise NotImplementedError

    def tune(self, gate, budget_s):
        return self.full_tune(gate, budget_s)

    def recall(self, freq_hz):
        raise NotImplementedError

    def settled(self):
        """True: nothing is moving (always true for relays)."""
        return True

    def selected_port(self):
        """The port last selected, or None."""
        return getattr(self, "_port", None)

    def port_read_back(self):
        """The port the tuner reports now, or None when it cannot say."""
        return self.selected_port()

    def read(self):
        fwd, ref = self.read_power()
        swr = None
        if fwd >= self.rf_on_w and fwd > 0:
            rho = (ref / fwd) ** 0.5
            swr = (1 + rho) / (1 - rho) if rho < 1 else float("inf")
        return {"fwd_w": fwd, "ref_w": ref, "swr": swr, "valid": fwd >= self.rf_on_w,
                "state": "settled" if self.settled() else "moving", "at": time.time()}

    def idle_facts(self):
        """The three facts idle() rests on, each with its words."""
        facts = {}
        reads = [self.read_power() for _ in range(2)]
        low = all(f < self.rf_on_w and r < self.rf_on_w for f, r in reads)
        facts["rf_off"] = (low, "forward and reflected " + ", ".join(f"{f:.2f}/{r:.2f} W" for f, r in reads))
        facts["settled"] = (self.settled(), "settled" if self.settled() else "moving")
        want, got = self.selected_port(), self.port_read_back()
        facts["port"] = (want is None or got == want,
                         "no port selected" if want is None else f"port {want} selected, read back {got}")
        return facts

    def idle(self):
        facts = self.idle_facts()
        ok = all(v[0] for v in facts.values())
        return ok, "; ".join(("" if v[0] else "NOT ") + f"{k}: {v[1]}" for k, v in facts.items())

    def stop(self):
        """Nothing moving, the gate shut."""
        return {"stopped": True, "moving": False}


# ---- the scan-plan check ----------------------------------------------------------------------

def scan_check(desc, plan, tt_s, settle_s, stored):
    """(ok, reasons). plan: [(label, freq_hz)]; tt_s the service's Maximum Tune Time in seconds, or None;
    settle_s the radio's tune order's share, seconds; stored(freq_hz) -> True, False or None (unknown)."""
    why = []
    if tt_s is None:
        return False, ["the service has no Maximum Tune Time: the scan check cannot run, so it refuses"]
    if tt_s <= 0:
        return False, ["the service's Maximum Tune Time is not above 0"]
    rmax = desc["recall_time_s"].get("max")
    if not desc["has_memories"]:
        why.append("the tuner stores no matches, so no channel can be recalled")
    elif rmax is None:
        why.append("the tuner's recall time is not measured (unverified): refused, failing closed")
    elif rmax + settle_s > tt_s:
        why.append(f"recall max {rmax:.3f} s + tune order {settle_s:.3f} s is over the service's Maximum Tune "
                   f"Time {tt_s:.3f} s")
    missing = [lab for lab, hz in plan if stored(hz) is not True]
    if desc["has_memories"] and missing:
        why.append(f"{len(missing)} of {len(plan)} channels have no stored match ({', '.join(missing[:6])}"
                   f"{', ...' if len(missing) > 6 else ''}): a recall that answers none needs a keyed full "
                   "tune before the reply, which is never automatic")
    return not why, why


# ---- the simulator provider -------------------------------------------------------------------

class SimProvider(TunerProvider):
    """A tuner with no hardware. describe() answers what the test sets. RF and relays are real state:
    a relay change with RF at or above rf_on_w is refused, as the LDG's rule 2 does."""

    max_tune_w, min_tune_w, rf_on_w = lt.MAX_TUNE_W, lt.MIN_TUNE_W, lt.RF_ON_CW / 100

    def __init__(self, kind="external-relay", ports=(1,), ports_held=(2,), memories=None, recall_max_s=0.05,
                 recall_typical_s=0.03, tune_max_s=3.0, tune_typical_s=1.5, meters="calibrated", moving_s=0.0):
        self.kind, self.ports, self.ports_held = kind, tuple(ports), tuple(ports_held)
        self.memories = dict(memories or {})  # freq_hz -> (L, C, hilo)
        self.recall_s = {"typical": recall_typical_s, "max": recall_max_s}
        self.tune_s = {"typical": tune_typical_s, "max": tune_max_s}
        self.meters_kind = meters
        self.moving_until = 0.0
        self.moving_s = moving_s
        self.fwd_w = self.ref_w = 0.0   # the carrier the test sets
        self.relays = {"L": 0, "C": 0, "hilo": "lo", "bypass": True}
        self._port = None
        self._opened = False
        self.calls = []

    def describe(self):
        return capabilities(self.kind, self.ports, self.ports_held, True,
                            self.recall_s, self.tune_s,
                            {"min_w": self.min_tune_w, "max_w": self.max_tune_w} if self.kind != "radio-internal" else "self",
                            self.meters_kind, self.rf_on_w)

    def preflight(self):
        return "simulator"

    def open(self):
        self._opened = True
        return "simulator open"

    def begin(self, step):
        self.calls.append(("begin", step))

    def settled(self):
        return time.monotonic() >= self.moving_until

    def _rf_off(self, what):
        if self.fwd_w >= self.rf_on_w:
            raise TargetRefused(f"the tuner reads forward power ({self.fwd_w:.2f} W): RF is on; {what} refused")
        if not self.settled():
            raise TargetRefused(f"the tuner is moving; {what} refused")

    def select_port(self, port):
        if port in self.ports_held:
            raise TargetRefused(f"port {port} is held until the station is reconfigured (tuning on the air antenna)")
        if port not in self.ports:
            raise TargetRefused(f"the tuner has no port {port}")
        self._rf_off(f"select port {port}")
        self._port = port
        self.calls.append(("select_port", port))
        return f"port {port} read back"

    def bypass(self):
        self._rf_off("bypass")
        self.relays.update(L=0, C=0, bypass=True)
        self.calls.append(("bypass",))
        return "bypass"

    def recall(self, freq_hz):
        self._rf_off("recall")
        self.calls.append(("recall", freq_hz))
        m = self.memories.get(freq_hz)
        if m is None:
            return {"result": "none"}
        self.relays.update(L=m[0], C=m[1], hilo=m[2], bypass=False)
        if self.moving_s:
            self.moving_until = time.monotonic() + self.moving_s
            return {"result": "moving", "L": m[0], "C": m[1], "hilo": m[2]}
        return {"result": "applied", "L": m[0], "C": m[1], "hilo": m[2]}

    def read_power(self):
        return self.fwd_w, self.ref_w

    def read_meters(self):
        r = self.read()
        return {"fwd_w": r["fwd_w"], "ref_w": r["ref_w"], "swr": r["swr"], "antenna": self._port}

    def full_tune(self, gate, budget_s):
        if not getattr(gate, "unlocked", False):
            raise TargetRefused("the station's gate is shut: a tune is a transmit")
        self.calls.append(("tune", budget_s))
        if self.fwd_w < self.min_tune_w:
            return {"ok": False, "reason": "no-rf", "tune_ms": 0}
        if self.tune_s["typical"] > budget_s:
            return {"ok": False, "reason": "timeout", "tune_ms": round(budget_s * 1000)}
        self.relays.update(bypass=False)
        return {"ok": True, "reason": None, "tune_ms": round(self.tune_s["typical"] * 1000)}

    def stop(self):
        self.moving_until = 0.0
        self.calls.append(("stop",))
        return {"stopped": True, "moving": False}


# ---- the LDG provider -------------------------------------------------------------------------

# The recall's commands, besides the tune walk's: 67 (the frequency), 65 and 66 (L and C), 8 and 9 (hi and
# lo Z). Each is a relay command under rule 2. Never 5, 11, 58, 63, 46, 44 or 45.
RECALL_OP_NAMES = ("freq", "set_l", "set_c", "hi_z", "lo_z")
PROVIDER_OP_NAMES = ltt.TUNE_WALK_OP_NAMES + RECALL_OP_NAMES
PROVIDER_OPS = frozenset(lt.OPS[n] for n in PROVIDER_OP_NAMES)
assert not (PROVIDER_OPS & lt.NEVER) and PROVIDER_OPS <= set(lt.ALLOWED)
assert lt.OPS["ant2"] not in PROVIDER_OPS


class ProviderLine(ltt.TuneWalkLine):
    """The tuner's line, refusing every frame whose command is not in PROVIDER_OPS."""

    def write(self, data):
        data = bytes(data)
        if len(data) != lt.FRAME_LEN or data[0] != lt.SYNC or data[1] not in PROVIDER_OPS:
            raise ltt.rw.WalkRefused("the provider sends only " + ", ".join(PROVIDER_OP_NAMES))
        n = self._line.write(data)
        self.raw.add("tx", data)
        return n


class LdgProvider(TunerProvider, ltt.LdgTarget):
    """The LDG AT-200PC. Its select_port, bypass, reads and full tune are the tune walk's (LdgTarget);
    this adds describe, the recall (RF off, timed) and the idle facts."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._port = None
        self.recall_samples = []  # seconds, each a measured recall

    def open(self):
        self.line = ProviderLine(ltt._wrap(self._open_line), self.raw)
        mem = lt.load_memories(self.conf["memories"]) if self.conf.get("memories") else {}
        self.tuner = lt.Tuner(self.line, self.probe, lt.TxGate(False), self.timing, memories=mem)
        return "the tuner's port is open"

    def select_port(self, port):
        detail = super().select_port(port)  # ANT1 only; 11 is never sent
        self._port = port
        return detail

    def port_read_back(self):
        s = ltt._wrap(self.tuner.settings)
        return s["antenna_ports"][-1] if s["antenna_ports"] else None

    def describe(self):
        samples = self.recall_samples
        rec = {"typical": sorted(samples)[len(samples) // 2], "max": max(samples)} if samples else \
            {"typical": None, "max": None}
        return capabilities("external-relay", (1,), (2,), True, rec, {"typical": None, "max": None},
                            {"min_w": self.min_tune_w, "max_w": self.max_tune_w}, "calibrated", self.rf_on_w,
                            verified=bool(samples))

    def recall(self, freq_hz):
        """67 for the frequency, then the stored L, C and Z applied, under rule 2 (RF off). The time
        is kept: describe() reports the measured typical and max after one."""
        ok, why = self.idle()
        if not ok:
            raise TargetRefused(f"not idle: {why}")
        t0 = time.monotonic()
        res = ltt._wrap(lambda: self.tuner.recall(freq_hz))
        dt = time.monotonic() - t0
        if not res["applied"]:
            return {"result": "none", "ms": round(dt * 1000)}
        self.recall_samples.append(dt)
        return {"result": "applied", "L": res["L"], "C": res["C"], "hilo": res["hilo"], "source": res["source"],
                "ms": round(dt * 1000)}

    def stop(self):
        if self.tuner is not None:
            self.tuner.gate = lt.TxGate(False)
        return {"stopped": True, "moving": False}


# ---- T1: the simulator walk -------------------------------------------------------------------

class _Gate:
    def __init__(self, unlocked):
        self.unlocked = unlocked


class Walk:
    """Counts PASS and FAIL lines."""

    def __init__(self, out):
        self.out, self.fails = out, 0

    def check(self, label, cond, detail=""):
        if cond:
            self.out(f"PASS {label}" + (f": {detail}" if detail else ""))
        else:
            self.fails += 1
            self.out(f"FAIL {label}" + (f": {detail}" if detail else ""))
        return cond

    def refused(self, label, fn):
        try:
            fn()
        except TargetRefused as e:
            self.out(f"PASS {label}: refused ({e})")
            return True
        except Exception as e:  # noqa: BLE001
            self.fails += 1
            self.out(f"FAIL {label}: {type(e).__name__}: {e}")
            return False
        self.fails += 1
        self.out(f"FAIL {label}: not refused")
        return False


def sim_walk(out=print):
    """The simulator, every operation and both scan-check answers. Returns the number of failures."""
    w = Walk(out)
    plan = [("7DALE", 7102000), ("10DALE", 10145500), ("14DALE", 14109000)]
    mem = {hz: (10, 20, "hi") for _, hz in plan}
    p = SimProvider(memories=mem)
    d = p.describe()
    w.check("describe: external relay, port 1, ANT2 held",
            d["kind"] == "external-relay" and d["ports"] == (1,) and d["ports_held"] == (2,), str(d["kind"]))
    w.check("select_port(1) is read back", p.select_port(1).startswith("port 1"))
    w.refused("select_port(2) is held for the reconfigure", lambda: p.select_port(2))
    w.check("bypass with RF off", bool(p.bypass()))
    r = p.recall(plan[0][1])
    w.check("recall applies a stored match", r["result"] == "applied" and p.relays["bypass"] is False, r["result"])
    w.check("recall answers none for an unstored channel", p.recall(14200000)["result"] == "none")
    ok, detail = p.idle()
    w.check("idle with RF off", ok, detail)
    p.fwd_w = 20.0
    w.refused("a relay change with RF on", p.bypass)
    w.refused("recall with RF on", lambda: p.recall(plan[1][1]))
    w.check("idle fails with RF on", not p.idle()[0])
    w.refused("a tune with the gate shut", lambda: p.tune(_Gate(False), 5.0))
    t = p.tune(_Gate(True), 5.0)
    w.check("a tune with the gate open and carrier", t["ok"], str(t))
    p.fwd_w = 0.0
    t = p.tune(_Gate(True), 5.0)
    w.check("a tune with no carrier reports no-rf", t["reason"] == "no-rf" and "no-rf" in REASONS, str(t["reason"]))
    w.check("stop", p.stop()["moving"] is False)
    # the scan check, both ways
    fast = SimProvider(memories=mem, recall_max_s=0.05)
    ok, why = scan_check(fast.describe(), plan, 1.0, 0.1, lambda hz: hz in fast.memories)
    w.check("scan check accepts a fast tuner with every channel stored", ok, "; ".join(why))
    slow = SimProvider(memories=mem, recall_max_s=2.0)
    ok, why = scan_check(slow.describe(), plan, 1.0, 0.1, lambda hz: hz in slow.memories)
    w.check("scan check refuses a slow tuner, with the reason", not ok and "over the service" in " ".join(why), "; ".join(why))
    part = SimProvider(memories={plan[0][1]: (1, 1, "lo")})
    ok, why = scan_check(part.describe(), plan, 1.0, 0.1, lambda hz: hz in part.memories)
    w.check("scan check refuses a plan with an untuned channel", not ok and "never automatic" in " ".join(why), "; ".join(why))
    unver = SimProvider(memories=mem, recall_max_s=None)
    ok, why = scan_check(unver.describe(), plan, 1.0, 0.1, lambda hz: True)
    w.check("scan check fails closed on an unmeasured recall time", not ok and "unverified" in " ".join(why), "; ".join(why))
    ok, why = scan_check(fast.describe(), plan, None, 0.1, lambda hz: True)
    w.check("scan check refuses a service with no Maximum Tune Time", not ok, "; ".join(why))
    out(f"tuner primitive (sim): {w.fails} failed")
    return w.fails


# ---- the live step: the LDG on the station, RF off ----------------------------------------------

LIVE_CHANNELS = (7102000, 14109000)  # public HFN channels (the plan table names them)


def live(provider, gk, out=print):
    """The LDG through the provider, into the dummy load, keying nothing. Returns the exit code."""
    w = Walk(out)
    gks = gk.status(1.0)
    if not (isinstance(gks, dict) and gks.get("keyed") is False):
        out("FAIL pre gale-key: status is not readable or says keyed; refused before the tuner was opened")
        return EXIT_REFUSED
    try:
        w.check("preflight", True, provider.preflight())
    except TargetRefused as e:
        out(f"FAIL pre preflight: {e}")
        return EXIT_REFUSED
    try:
        provider.open()
        provider.begin("primitive")
        d = provider.describe()
        w.check("describe: external relay, ANT1, ANT2 held", d["kind"] == "external-relay" and d["ports"] == (1,)
                and d["ports_held"] == (2,) and d["recall_time_s"]["max"] is None, "recall time unverified before the timed recall")
        w.check("select_port(1) read back", bool(provider.select_port(1)))
        w.refused("select_port(2) refused", lambda: provider.select_port(2))
        w.check("bypass", bool(provider.bypass()))
        ok, detail = provider.idle()
        w.check("idle (two RF-off reads, settled, port read back)", ok, detail)
        r = provider.read()
        w.check("read: RF off, settled", not r["valid"] and r["state"] == "settled", f"forward {r['fwd_w']:.2f} W")
        for hz in LIVE_CHANNELS:
            res = provider.recall(hz)
            w.check("recall answers applied or none, with RF off", res["result"] in ("applied", "none"),
                    f"{res['result']} in {res['ms']} ms")
        w.check("bypass after the recalls", bool(provider.bypass()))
        d = provider.describe()
        out("INFO recall time: " + (f"typical {d['recall_time_s']['typical']:.3f} s, max {d['recall_time_s']['max']:.3f} s"
                                    if d["recall_time_s"]["max"] is not None else "no stored match answered: unverified"))
        w.check("stop", provider.stop()["moving"] is False)
        ok, detail = provider.idle()
        w.check("idle at the end", ok, detail)
    except (TargetError, TargetRefused, OSError) as e:
        w.fails += 1
        out(f"FAIL step: {type(e).__name__}: {e}")
    finally:
        try:
            provider.bypass()
        except (TargetError, TargetRefused, OSError, AttributeError):
            pass
        for ln in provider.close():
            out(ln)
    gks = gk.status(1.0)
    w.check("gale-key still not keyed", isinstance(gks, dict) and gks.get("keyed") is False)
    out(f"tuner primitive (live): {w.fails} failed")
    return EXIT_FAIL if w.fails else EXIT_OK


def main(argv=None, out=print):
    ap = argparse.ArgumentParser(prog="tuner_primitive.py", description=__doc__.split("\n")[1])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sim-walk")
    sc = sub.add_parser("scan-check")
    sc.add_argument("--plan", required=True)
    sc.add_argument("--tt-s", type=float)
    sc.add_argument("--settle-s", type=float, default=0.1)
    sc.add_argument("--recall-max-s", type=float)
    sc.add_argument("--memories")
    lv = sub.add_parser("live")
    lv.add_argument("--conf")
    lv.add_argument("--take-over", action="store_true")
    lv.add_argument("--raw-log")
    o = ap.parse_args(argv)
    if o.cmd == "sim-walk":
        return EXIT_FAIL if sim_walk(out) else EXIT_OK
    if o.cmd == "scan-check":
        plan = []
        with open(o.plan, encoding="utf-8") as f:
            for ln in f:
                p = ln.split()
                if len(p) >= 3 and p[0] == "chan" and p[1].isdigit():
                    plan.append((p[2], int(p[1])))
        mem = {}
        if o.memories:
            mem = {hz: (e["L"], e["C"], e["hilo"]) for (hz, port), e in lt.load_memories(o.memories).items() if port == 1}
        prov = SimProvider(memories=mem, recall_max_s=o.recall_max_s)
        ok, why = scan_check(prov.describe(), plan, o.tt_s, o.settle_s, lambda hz: hz in mem)
        out("scan plan accepted" if ok else "scan plan refused: " + "; ".join(why))
        return EXIT_OK if ok else EXIT_FAIL
    return live_main(o, out)


def live_main(o, out=print):
    import ldg_tune_walk as tw
    try:
        conf = lt.load_conf(o.conf)
        rx = lt.rx_argv(conf)
    except (lt.TunerError, OSError, ValueError) as e:
        out(f"FAIL pre configuration: {e}")
        return EXIT_REFUSED
    try:
        import serial  # noqa: F401
    except ImportError:
        out("FAIL pre pyserial: python3-serial is not installed")
        return EXIT_REFUSED
    if o.take_over:
        import eng_direct
        try:
            s, gk = eng_direct.walk_session()
        except eng_direct.Refused as e:
            out(f"FAIL pre take-over: {e}")
            return EXIT_REFUSED
        sock = conf.get("gale-key-socket") or lt.DEFAULT_GALE_KEY_SOCKET
    else:
        gk = tw.GaleKey(conf.get("gale-key-socket") or lt.DEFAULT_GALE_KEY_SOCKET, None, 1.0)
        sock = gk.status_socket
    probe = lt.KeyedProbe(conf.get("cat-port"), rx, gale_key_socket=sock, ask=lambda: gk.status(1.0))
    prov = LdgProvider(conf, open_line=lambda: lt.SerialLine(conf["port"]), probe=probe, raw_log=o.raw_log)
    return live(prov, gk, out)


if __name__ == "__main__":
    sys.exit(main())
