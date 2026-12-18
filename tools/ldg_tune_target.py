#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ldg-tune-target: the LDG AT-200PC behind the tune walk's TuneTarget interface
(tools/ldg_tune_walk.py). docs/ldg-tuner.md section 1, "The tune walk".

Every byte to the tuner goes through ldg_tuner.Tuner._send (its one encoding, its allow-list, rule 2
before every relay command, 6 only from Tuner.tune with the gate open), on a line wrapped in
TuneWalkLine. That line refuses any frame whose command is not in TUNE_WALK_OPS: the read-only
walk's set (ldg_tuner_walk.WALK_OP_NAMES), plus full tune (6) and the settings read (40). It never
sends 5, 11, 58, 63, 46, 65, 66, 67, 44 or 45. The raw byte log is the read-only walk's
(ldg_tuner_walk.RawLog: frequency replies masked).

The tuner's own TxGate is shut (TxGate(False)) except for the length of one full_tune call. Then it
is the gate the walk's open_tx_gate opened, and it is shut again when the call returns."""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_walk as rw  # noqa: E402
from ldg_tune_walk import TargetError, TargetRefused, TuneTarget  # noqa: E402

OPS = lt.OPS
TUNE_WALK_OP_NAMES = rw.WALK_OP_NAMES + ("full_tune", "settings")
TUNE_WALK_OPS = frozenset(OPS[n] for n in TUNE_WALK_OP_NAMES)


class TuneWalkLine(rw.WalkLine):
    """The tuner's line, refusing every frame whose command is not in TUNE_WALK_OPS."""

    def write(self, data):
        data = bytes(data)
        if len(data) != lt.FRAME_LEN or data[0] != lt.SYNC or data[1] not in TUNE_WALK_OPS:
            raise rw.WalkRefused("the tune walk sends only " + ", ".join(TUNE_WALK_OP_NAMES))
        n = self._line.write(data)
        self.raw.add("tx", data)
        return n


def raw_log_path(conf, now=None):
    if not conf.get("log"):
        return None
    now = now or time.gmtime()
    return os.path.join(os.path.dirname(conf["log"]), time.strftime("ldg-tune-walk-raw-%Y%m%dT%H%M%SZ.log", now))


def _wrap(fn):
    """A driver error as the interface's: a refusal as TargetRefused, anything else TargetError."""
    try:
        return fn()
    except lt.Refused as e:
        raise TargetRefused(f"{e} ({e.code})")
    except lt.TunerError as e:
        raise TargetError(f"{e} ({e.code})")


class LdgTarget(TuneTarget):
    max_tune_w = lt.MAX_TUNE_W
    min_tune_w = lt.MIN_TUNE_W
    rf_on_w = lt.RF_ON_CW / 100

    def __init__(self, conf, *, open_line, probe, port_check=None, holders_of=None,
                 daemon_up=rw.daemon_answers, timing=None, raw_log=None):
        self.conf = conf
        self._open_line = open_line
        self.probe = probe
        self.port_check = port_check or (lambda c: lt.check_tuner_port(
            c.get("port"), c.get("usb-vendor"), c.get("usb-product"), c.get("usb-serial")))
        self.holders_of = holders_of or rw.port_holders
        self.daemon_up = daemon_up
        self.timing = timing or lt.Timing()
        self.raw = rw.RawLog()
        self.raw_log = raw_log
        self.line = self.tuner = None

    def preflight(self):
        if self.daemon_up(self.conf.get("socket")):
            raise TargetRefused("an ldg-tuner daemon answers its control socket and holds the tuner's port; "
                                "the walk does not fight it for the port. Stop the daemon, then run the walk")
        try:
            self.port_check(self.conf)
        except lt.TunerError as e:
            raise TargetRefused(str(e))
        held, unreadable = self.holders_of(os.path.realpath(self.conf["port"]))
        if held:
            who = ", ".join(f"{comm} (pid {pid})" for pid, comm in held)
            raise TargetRefused(f"the tuner's port is held by {who}; the walk does not fight it for the port")
        note = f"; {unreadable} processes not readable, the open's exclusive lock covers them" if unreadable else ""
        return "the configured tuner adapter, not held by any process" + note

    def open(self):
        self.line = TuneWalkLine(_wrap(self._open_line), self.raw)
        self.tuner = lt.Tuner(self.line, self.probe, lt.TxGate(False), self.timing)
        return "the tuner's port is open"

    def begin(self, step):
        self.raw.begin(step)

    def select_port(self, port):
        """59, 64, then 10 under rule 2, confirmed by reply 4 with p1 0; then 40, whose antenna
        replies must all say port 1 too. Only port 1 (ANT1, the dummy load): 11 is never sent."""
        if port != 1:
            raise TargetRefused("the tune walk selects ANT1 (the dummy load) only")
        t = self.tuner

        def go():
            t._send(OPS["auto_off"])
            t._send(OPS["live_off"])
            t._collect(t.t.quiet)
            t._send(OPS["ant1"])  # a relay command: rule 2 runs immediately before it
            ports = [lt.ANTENNA_PORT[p1] for typ, p1, _ in t._collect(t.t.quiet) if typ == lt.REPLY["antenna"]]
            if not ports:
                raise TargetRefused("sent ANT1 (10); the tuner sent no antenna reply (4), so ANT1 (the dummy "
                                    "load) is not confirmed")
            if any(p != 1 for p in ports):
                raise TargetRefused(f"sent ANT1 (10); the tuner reports antenna {ports[-1]}, not 1")
            s = t.settings()
            if any(p != 1 for p in s["antenna_ports"]):
                raise TargetRefused(f"the settings read (40) reports antenna {s['antenna_ports'][-1]}, not 1")
            return ("auto tune off (59), live off (64); ANT1 (10) confirmed by the tuner's antenna reply "
                    f"(port 1); settings read (40): antenna replies {s['antenna_ports'] or 'none'}")
        return _wrap(go)

    def bypass(self):
        _wrap(self.tuner.bypass)
        return "bypass (57) after rule 2's checks passed"

    def read_power(self):
        t = self.tuner
        return _wrap(lambda: (t._read_value(OPS["fwd"], lt.REPLY["fwd"]) / 100,
                              t._read_value(OPS["ref"], lt.REPLY["ref"]) / 100))

    def read_meters(self):
        t = self.tuner

        def go():
            m = t.poll()
            s = t.settings()
            return {"fwd_w": m["fwd_w"], "ref_w": m["ref_w"], "swr": m["swr"], "swr_raw": m["swr_raw"],
                    "L": s["L"], "C": s["C"], "hilo": s["hilo"],
                    "antenna": s["antenna_ports"][-1] if s["antenna_ports"] else None}
        return _wrap(go)

    def full_tune(self, gate, budget_s):
        """6 through Tuner.tune("full", bypass_on_fail=False), its reply awaited budget_s (the
        carrier's budget, as Timing.full_tune). The gate is the tuner's only for this call."""
        t = self.tuner
        t.t.full_tune = budget_s
        t.gate = gate
        t0 = time.monotonic()
        try:
            res = _wrap(lambda: t.tune("full", bypass_on_fail=False))
        finally:
            t.gate = lt.TxGate(False)
        return {"ok": res["ok"], "reason": res["reason"], "tune_ms": round((time.monotonic() - t0) * 1000)}

    def fail_detail(self, step):
        return self.raw.summary(step) if self.line is not None else ""

    def close(self):
        if self.tuner is not None:
            self.tuner.close()
        elif self.line is not None:
            self.line.close()
        if self.line is None:
            return []
        path = self.raw_log or raw_log_path(self.conf)
        if not path:
            return []
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("# ldg-tune-walk raw log: step, ms from the last wake (RTS rising edge) to the write "
                        "or read, kind, bytes in hex\n")
                for ln in self.raw.lines():
                    f.write(ln + "\n")
        except OSError as e:
            return [f"the raw log was not written: {type(e).__name__}"]
        return [f"raw log {path}"]
