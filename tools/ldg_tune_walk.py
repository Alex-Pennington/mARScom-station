#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ldg-tune-walk: one full tune of the station's tuner into the dummy load, on the bench step's
carrier. One command; it ends. docs/ldg-tuner.md section 1, "The tune walk" (Alex approved the
design 2026-12-03).

  python3 -I tools/ldg_tune_walk.py [--conf FILE] [--core-api HOST:PORT] [--unkey-socket PATH]
                                    [--status-timeout S] [--raw-log FILE]

This module is the station's side of the walk, and knows no tuner. It holds the preconditions,
the one function that opens the TX gate (open_tx_gate), the carrier by the bench step, the abort
order, the logging and the exit codes. It drives the tuner only through TuneTarget (below), the
small interface the walk needs of any tuner. tools/ldg_tune_target.py fills it for the LDG
AT-200PC; main() wires that in, and nothing else here names the LDG.

  preconditions (exit 2, before anything keys)
    pre tuner port      the target's preflight (for the LDG: as the read-only walk's)
    pre dummy load      the core's steps: dummy_load.ok
    pre gale-key        gale-key's status: "keyed": false, ok, PTT port held, EMCON off, lines low
    pre ANT1            the target selects port 1 and confirms it; then bypass
    pre idle            forward and reflected below the target's RF-on limit (1.00 W)
    pre bench prepare   the core's step_prepare of bench for the station's Step 0 service (the one
                        table with keying.step0_bench, services.step0_service): its confirm names
                        the bench step, the service and the tone, 1000 Hz for 5 s. The TX gate opens
                        here (open_tx_gate), with DUMMY LOAD confirmed again in steps.
  the carrier: step_confirm "y" from a worker thread, after the 0.5 s arming time. The controller
    orders gale-key's key (1000 Hz, 5 s, -10 dBFS). The walk keys nothing itself.
  1 carrier   forward and reflected about every 0.12 s: up on two consecutive forward reads at
              or above MIN_TUNE_W (5 W), within 3 s of the confirm; each at most MAX_TUNE_W (25 W),
              and with the carrier up the SWR from forward and reflected at most 1.5 (in bypass)
  2 tune      a full tune through the target, which waits for its result for
              min(6.0 s, tone end - 0.3 s)
  3 result    ok, or the reason (no RF, RF lost, above threshold, no reply)
  4 tuned     with 0.6 s of carrier left: forward, reflected, SWR and the relays (else SKIP)
  5 tone end  the step's reply: exit 0 and unkey sent; gale-key "keyed": false; forward below 1 W
  6 bypass    under the target's own rule (for the LDG, rule 2). Nothing is stored.

Abort (any trigger after the confirm: forward above 25 W, no carrier, SWR above 1.5, no reply,
a failed tune, a gale-key fault, any exception, SIGTERM, SIGINT or SIGHUP): the
unkey on gale-key's unkey socket first, always; then up to 3 s for gale-key "keyed": false and
forward below 1 W; then bypass. If RF does not drop, cannot be read, or gale-key reports exit 5:
no bypass, "PTT OFF COULD NOT BE CONFIRMED: switch the radio off", exit 5.

Exit: 0 pass; 1 failed, PTT-off confirmed; 2 refused before keying; 5 PTT-off not confirmed.
No CAT power check (Alex's ruling 1): power is the tuner's forward reading under the carrier.
No hand-set flag opens anything: the configuration's tx-unlocked is not read here.
Nothing printed or logged carries a frequency, a call, a serial or a port path.
"""
import argparse
import json
import os
import signal
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# TxGate is rule 3's gate object, the one the driver checks; load_conf, Log, gale_key_status and
# swr_from_fwd_ref are not LDG-specific.
import ldg_tuner as lt  # noqa: E402
import services  # noqa: E402  (the one loader of the service tables)

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_PTT = 0, 1, 2, 5
STEP = "bench"
TONE_HZ = 1000
GALE_KEY_EXIT_UNKEY = 5  # gale-key's EXIT_UNKEY: PTT off not confirmed (tools/gale_key.py)
DEFAULT_CORE_API = "127.0.0.1:4100"  # the core's local API (gale-key's core-api default)
DEFAULT_UNKEY_SOCKET = "/run/gale-key/unkey.sock"  # gale-key's DEFAULT_UNKEY_SOCKET
PTT_UNCONFIRMED = "PTT OFF COULD NOT BE CONFIRMED: switch the radio off"
REASONS = {"no-rf": "reply 10, reason 0: no RF", "rf-lost": "reply 10, reason 1: RF lost",
           "above-threshold": "reply 10, reason 2: SWR above the threshold",
           "timeout": "no reply to the tune", "malformed-reply": "a malformed reply to the tune"}


class Limits:
    """Every limit and wait of the walk, in seconds, watts and ratios. Tests shorten the times."""

    def __init__(self, **kw):
        self.tone_s = 5.0  # the bench step's tone, as the prepare must say
        self.arm_s = 0.6  # past the core's 0.5 s arming time
        self.carrier_wait_s = 3.0  # carrier up within this of the confirm
        self.poll_s = 0.12
        self.carrier_reads = 2  # consecutive forward reads at or above min_tune_w
        self.max_swr = 1.5  # in bypass, under the carrier
        self.tune_max_s = 6.0
        self.tone_margin_s = 0.3  # the tune's reply is awaited until tone end less this
        self.after_min_s = 0.6  # carrier left for the step 4 reads
        self.abort_wait_s = 3.0  # after the unkey: keyed false and RF off within this
        self.status_timeout_s = 1.0  # one gale-key status ask while waiting for PTT off
        for k, v in kw.items():
            if not hasattr(self, k):
                raise ValueError(f"no limit {k}")
            setattr(self, k, v)


# ---- the tuner interface ---------------------------------------------------------------------

class TargetError(Exception):
    """The tuner could not do what was asked (no reply, a malformed reply, an I/O error)."""


class TargetRefused(TargetError):
    """The tuner side refused, and sent nothing that changes anything."""


class TuneTarget:
    """What the walk needs of a tuner, and nothing more. A tuner's adapter fills every method.

      max_tune_w, min_tune_w, rf_on_w   W: the tune's ceiling, the least carrier a tune runs on,
                                        and the reading at or above which RF counts as on
      preflight()        the tuner can be reached, and nothing else holds it. Opens nothing.
                         Returns a detail; raises TargetRefused.
      open()             opens the tuner; raises TargetError
      begin(step)        the walk's step name, for the adapter's own logs
      select_port(n)     selects antenna port n and confirms the tuner reports it. Returns a detail;
                         raises TargetRefused when it is not confirmed
      bypass()           relays to bypass, under the adapter's own RF-off rule. Returns a detail
      read_power()       (forward W, reflected W) now
      read_meters()      {"fwd_w", "ref_w", "swr", ...}: everything the adapter can read after a tune
      full_tune(gate, budget_s)
                         one full tune with the TX gate given, waiting at most budget_s for its
                         result. Returns {"ok": bool, "reason": None or one of REASONS' keys,
                         "tune_ms": int}. The gate is shut again when it returns.
      fail_detail(step)  text for a FAIL line (the LDG adapter: the bytes received), or ""
      close()            closes the tuner; returns lines to print (a log's path)
    idle() is built on read_power."""

    max_tune_w = min_tune_w = rf_on_w = None  # each adapter gives its own

    def preflight(self):
        raise NotImplementedError

    def open(self):
        raise NotImplementedError

    def begin(self, step):
        pass

    def select_port(self, port):
        raise NotImplementedError

    def bypass(self):
        raise NotImplementedError

    def read_power(self):
        raise NotImplementedError

    def read_meters(self):
        raise NotImplementedError

    def full_tune(self, gate, budget_s):
        raise NotImplementedError

    def fail_detail(self, step):
        return ""

    def close(self):
        return []

    def idle(self):
        fwd, ref = self.read_power()
        return fwd < self.rf_on_w and ref < self.rf_on_w, f"forward {fwd:.2f} W, reflected {ref:.2f} W"


# ---- the station: the core's steps and gale-key ------------------------------------------------

def _lines_call(f, req):
    f.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
    f.flush()
    raw = f.readline()
    if not raw:
        raise OSError("the connection closed with no answer")
    rep = json.loads(raw)
    if not isinstance(rep, dict):
        raise ValueError("the answer is not one JSON object")
    return rep


class CoreSteps:
    """The core's local API (core docs/api.md, "Steps"): steps, and a step session."""

    def __init__(self, addr=DEFAULT_CORE_API, timeout=45.0, confirm_timeout=60.0):
        host, _, port = addr.rpartition(":")
        self.addr = (host or "127.0.0.1", int(port))
        self.timeout, self.confirm_timeout = timeout, confirm_timeout

    def _connect(self, timeout):
        s = socket.create_connection(self.addr, timeout=timeout)
        s.settimeout(timeout)
        return s

    def steps(self):
        s = self._connect(self.timeout)
        try:
            with s.makefile("rwb") as f:
                return _lines_call(f, {"cmd": "steps"})
        finally:
            s.close()

    def session(self):
        return StepSession(self)


class StepSession:
    """One connection: the core binds a step's token to the connection that prepared it."""

    def __init__(self, core):
        self.core = core
        self.sock = core._connect(core.timeout)
        self.f = self.sock.makefile("rwb")

    def prepare(self, step, service):
        return _lines_call(self.f, {"cmd": "step_prepare", "step": step, "service": service})

    def confirm(self, prepare_id, answer):
        self.sock.settimeout(self.core.confirm_timeout)  # a step that keys answers when its key ends
        return _lines_call(self.f, {"cmd": "step_confirm", "prepare_id": prepare_id, "answer": answer,
                                    "confirm": "Y"})

    def cancel(self, prepare_id):
        return _lines_call(self.f, {"cmd": "step_cancel", "prepare_id": prepare_id})

    def close(self):
        for x in (self.f, self.sock):
            try:
                x.close()
            except OSError:
                pass


class GaleKey:
    """gale-key's status (its service socket) and unkey (its unkey socket, answered while keyed)."""

    def __init__(self, status_socket=lt.DEFAULT_GALE_KEY_SOCKET, unkey_socket=DEFAULT_UNKEY_SOCKET,
                 status_timeout=5.0):
        self.status_socket, self.unkey_socket, self.status_timeout = status_socket, unkey_socket, status_timeout

    def status(self, timeout=None):
        return lt.gale_key_status(self.status_socket, timeout or self.status_timeout)

    def unkey(self, timeout=2.0):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.unkey_socket)
            s.sendall(b'{"cmd":"unkey"}\n')
            buf = b""
            while b"\n" not in buf and len(buf) < 65536:
                d = s.recv(4096)
                if not d:
                    break
                buf += d
            rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            return rep if isinstance(rep, dict) else None
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        finally:
            s.close()


def gale_key_healthy(st):
    """(ok, detail) of gale-key's status before anything keys."""
    if not isinstance(st, dict):
        return False, "gale-key's status could not be read (no answer, or not one JSON object)"
    if st.get("keyed") is not False:
        return False, "gale-key says it is keyed" if st.get("keyed") is True else \
            'gale-key\'s status does not say "keyed": false'
    if st.get("ok") is not True:
        return False, "gale-key's status is not ok"
    if st.get("ptt_port") != "held":
        return False, "gale-key does not hold its PTT port"
    if st.get("emcon") is not False:
        return False, "EMCON is on, or gale-key cannot read it"
    lines = st.get("lines")
    if lines is not None and (not isinstance(lines, dict) or lines.get("rts") or lines.get("dtr")):
        return False, "a PTT line reads high, or the lines cannot be read"
    return True, 'gale-key says "keyed": false; PTT port held, lines low, EMCON off'


# ---- the TX gate: the one place it opens on hardware --------------------------------------------

class GateRefused(Exception):
    pass


def bench_service(services_dir=None, owner_uid=0):
    """The service the bench step keys in: the station's one table with keying.step0_bench
    (services.step0_service). Raises services.ServiceError when there is not exactly one."""
    return services.step0_service(services_dir, owner_uid)["service"]


def open_tx_gate(prep, steps_reply, tone_s=5.0, *, service):
    """Rule 3's gate, opened from the station's own gates (Alex's ruling 2, 2026-12-03): the
    core's bench step_prepare passed for the expected service with the bench tone, and the core's
    steps reads the dummy load as confirmed. The only place a TxGate opens on hardware. Returns
    the open gate; raises GateRefused with why."""
    if not isinstance(prep, dict) or prep.get("ok") is not True:
        raise GateRefused("the bench step's prepare was refused: " +
                          str((prep or {}).get("error") or (prep or {}).get("reason") or "no answer"))
    c = prep.get("confirm")
    if not isinstance(c, dict) or not prep.get("prepare_id") or not c.get("phrase"):
        raise GateRefused("the bench step's prepare carries no prepare_id, confirm or typed answer")
    bench = c.get("kind") == STEP or (c.get("kind") == "step" and c.get("step") == STEP)
    if not bench:
        raise GateRefused("the prepare is not the bench step's")
    if c.get("service") != service:
        raise GateRefused(f"the prepare is not for the {service} service")
    if c.get("tone_hz") != TONE_HZ or c.get("tone_s") != tone_s:
        raise GateRefused(f"the prepare's tone is not {TONE_HZ} Hz for {tone_s:g} s")
    dl = ((steps_reply or {}).get("steps") or {}).get("dummy_load") if isinstance(steps_reply, dict) else None
    if not (isinstance(dl, dict) and dl.get("ok") is True):
        raise GateRefused("the core's steps does not read the dummy load as confirmed")
    return lt.TxGate(True)


# ---- the walk -------------------------------------------------------------------------------------

class Report:
    def __init__(self, out):
        self.out = out
        self.results = []

    def __call__(self, verdict, step, what, detail):
        self.results.append((step, verdict))
        print(f"{verdict:<4} {step} {what}: {detail}", file=self.out, flush=True)

    def failed(self):
        return any(v == "FAIL" for _, v in self.results)


class WalkSignal(BaseException):
    """A signal while the walk runs: the abort path runs."""


class Confirmer(threading.Thread):
    """step_confirm, from a worker thread: it answers when the key ends."""

    def __init__(self, session, prepare_id, answer):
        super().__init__(daemon=True, name="tune-walk-confirm")
        self.session, self.prepare_id, self.answer = session, prepare_id, answer
        self.reply, self.error = None, None
        self.done = threading.Event()

    def run(self):
        try:
            self.reply = self.session.confirm(self.prepare_id, self.answer)
        except Exception as e:  # noqa: BLE001 - the walk reads it as a gale-key fault
            self.error = type(e).__name__
        finally:
            self.done.set()


def _meters(fwd, ref, swr=None, **more):
    m = {"fwd_w": round(fwd, 2), "ref_w": round(ref, 2),
         "swr": swr if swr is not None else lt.swr_from_fwd_ref(int(round(fwd * 100)), int(round(ref * 100)))}
    m.update(more)
    return m


def _step_reply(r):
    if not isinstance(r, dict):
        return None
    return {"exit": r.get("exit"), "keyed_s": r.get("keyed_s"), "unkey": r.get("unkey"), "ok": r.get("ok")}


class Walk:
    def __init__(self, target, core, gale_key, out=sys.stdout, limits=None, log=None,
                 clock=time.monotonic, sleep=time.sleep, install_signals=True, services_dir=None, owner_uid=0):
        self.target, self.core, self.gk, self.out = target, core, gale_key, out
        self.services_dir, self.owner_uid = services_dir, owner_uid  # the service tables (bench_service)
        self.lim = limits or Limits()
        self.log = log or (lambda event, **kw: None)
        self.clock, self.sleep = clock, sleep
        self.install_signals = install_signals
        self.rep = Report(out)
        self.events = []  # what the walk did, in order: ("unkey"), ("bypass"), ("tune"), ...
        self.rec = {"kind": "full", "reason": None, "tune_ms": None, "carrier_ms": None,
                    "meters": {}, "step": None, "cut": False, "bypass": None, "result": None}
        self.confirmer = None
        self.session = None
        self.aborting = False
        self._signalled = []

    # -- signals
    def _on_signal(self, signo, frame_):
        self._signalled.append(signo)
        if not self.aborting:
            raise WalkSignal(signal.Signals(signo).name)

    def _install(self):
        old = {}
        if self.install_signals and threading.current_thread() is threading.main_thread():
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                old[s] = signal.signal(s, self._on_signal)
        return old

    # -- run
    def run(self):
        old = self._install()
        code = None
        try:
            code = self._run()
        finally:
            for s, h in old.items():
                signal.signal(s, h)
            if self.session is not None:
                self.session.close()
            try:
                for ln in self.target.close() or []:
                    print(f"walk: {ln}", file=self.out)
            except Exception as e:  # noqa: BLE001
                print(f"walk: the tuner did not close cleanly ({type(e).__name__})", file=self.out)
            self.rec["result"] = code
            self.log("tune_walk", **self.rec)
        return code

    def _run(self):
        try:
            gate, prep = self._preconditions()
        except WalkSignal as e:
            self.rep("FAIL", "pre", "signal", f"{e}: stopped before anything keyed")
            gate = None
        except Exception as e:  # noqa: BLE001 - a defect before the key: nothing has keyed
            self.rep("FAIL", "pre", "error", f"{type(e).__name__}: stopped before anything keyed")
            gate = None
        if gate is None:
            self._cancel()
            print("walk: refused before keying; nothing was keyed", file=self.out)
            return EXIT_REFUSED
        try:
            code = self._keyed(gate, prep)
        except WalkSignal as e:
            code = self._abort(f"signal {e}")
        except Exception as e:  # noqa: BLE001 - any exception runs the abort path
            code = self._abort(f"an exception ({type(e).__name__}: {e})")
        verdict = {EXIT_OK: "PASS", EXIT_FAIL: "FAIL; PTT off confirmed",
                   EXIT_PTT: "FAIL; " + PTT_UNCONFIRMED}.get(code, "FAIL")
        print(f"walk: {verdict}", file=self.out)
        return code

    def _cancel(self):
        if self.session is not None and getattr(self, "_prepare_id", None):
            try:
                self.session.cancel(self._prepare_id)
                self.events.append("step_cancel")
            except (OSError, ValueError):
                pass

    def _pre(self, what, fn):
        """One precondition: PASS, or FAIL and False."""
        self.target.begin("pre")
        try:
            ok, detail = fn()
        except TargetError as e:
            ok, detail = False, str(e)
        if ok:
            self.rep("PASS", "pre", what, detail)
            return True
        extra = self.target.fail_detail("pre")
        self.rep("FAIL", "pre", what, detail + (f"; {extra}" if extra else ""))
        return False

    def _preconditions(self):
        t, lim = self.target, self.lim

        def port():
            return True, t.preflight()

        def dummy():
            r = self.core.steps()
            dl = ((r or {}).get("steps") or {}).get("dummy_load")
            if isinstance(dl, dict) and dl.get("ok") is True:
                return True, "the core's steps reads DUMMY LOAD confirmed"
            return False, "the core's steps does not read DUMMY LOAD confirmed: " + \
                str((dl or {}).get("why") or (r or {}).get("error") or "no dummy_load row")

        def gk():
            return gale_key_healthy(self.gk.status())

        def ant1():
            d = t.select_port(1)
            self.events.append("select_port")
            b = t.bypass()
            self.events.append("bypass")
            return True, f"{d}; {b}"

        def idle():
            ok, d = t.idle()
            self.rec["meters"]["idle"] = _meters(*t.read_power())
            return ok, d + (": idle" if ok else ": not idle, RF is on before the key")

        if not self._pre("tuner port", port):
            return None, None
        if not self._pre("dummy load", self._guard(dummy)):
            return None, None
        if not self._pre("gale-key", gk):
            return None, None
        try:
            t.open()
        except TargetError as e:
            self.rep("FAIL", "pre", "ANT1", f"the tuner did not open: {e}")
            return None, None
        for what, fn in (("ANT1", ant1), ("idle", idle)):
            if not self._pre(what, fn):
                return None, None
        try:
            service = bench_service(self.services_dir, self.owner_uid)
        except services.ServiceError as e:
            self.rep("FAIL", "pre", "bench prepare", f"the service tables: {e}")
            return None, None
        try:
            self.session = self.core.session()
            prep = self.session.prepare(STEP, service)
        except (OSError, ValueError) as e:
            self.rep("FAIL", "pre", "bench prepare", f"the core did not answer ({type(e).__name__})")
            return None, None
        self._prepare_at = self.clock()
        self._prepare_id = (prep or {}).get("prepare_id")
        self.events.append("step_prepare")
        try:
            steps_now = self.core.steps()
        except (OSError, ValueError):
            steps_now = None
        try:
            gate = open_tx_gate(prep, steps_now, lim.tone_s, service=service)
        except GateRefused as e:
            self.rep("FAIL", "pre", "bench prepare", str(e))
            return None, None
        self.events.append("gate_open")
        self.rep("PASS", "pre", "bench prepare", f"the bench step for {service}, {TONE_HZ} Hz for "
                 f"{lim.tone_s:g} s, DUMMY LOAD confirmed: the TX gate is open for this tune only")
        return gate, prep

    @staticmethod
    def _guard(fn):
        def g():
            try:
                return fn()
            except (OSError, ValueError) as e:
                return False, f"the core did not answer ({type(e).__name__})"
        return g

    # -- the keyed phase
    def _keyed(self, gate, prep):
        t, lim = self.target, self.lim
        wait = self._prepare_at + lim.arm_s - self.clock()
        if wait > 0:
            self.sleep(wait)
        self.confirmer = Confirmer(self.session, prep["prepare_id"], prep["confirm"]["phrase"])
        t_confirm = self.clock()
        self.events.append("confirm")
        self.confirmer.start()

        # 1. the carrier
        t.begin("1")
        up, last_low, first_up, last = 0, t_confirm, None, None
        while True:
            if self.confirmer.done.is_set():
                return self._abort("gale-key fault: the bench key ended before the carrier was seen " +
                                   self._reply_text())
            t_read = self.clock()
            fwd, ref = t.read_power()
            last = (fwd, ref)
            if fwd > t.max_tune_w:
                return self._abort(f"forward {fwd:.2f} W, above {t.max_tune_w} W")
            if fwd >= t.min_tune_w:
                swr = lt.swr_from_fwd_ref(int(round(fwd * 100)), int(round(ref * 100)))
                if swr is None or swr > lim.max_swr:
                    return self._abort(f"SWR {swr if swr is not None else 'infinite'} in bypass "
                                       f"(forward {fwd:.2f} W, reflected {ref:.2f} W), above {lim.max_swr}")
                up += 1
                if up == 1:
                    first_up = t_read
                if up >= lim.carrier_reads:
                    if t_read - t_confirm > lim.carrier_wait_s:
                        return self._abort(f"no carrier within {lim.carrier_wait_s:g} s; full tune not sent")
                    break
            else:
                up, last_low = 0, t_read
            if self.clock() - t_confirm > lim.carrier_wait_s:
                return self._abort(f"no carrier (at least {t.min_tune_w} W) within {lim.carrier_wait_s:g} s: "
                                   f"forward {fwd:.2f} W; full tune not sent")
            rest = t_read + lim.poll_s - self.clock()
            if rest > 0:
                self.sleep(rest)
        self.rec["carrier_ms"] = round((first_up - t_confirm) * 1000)
        self.rec["meters"]["carrier"] = _meters(*last)
        tone_end = last_low + lim.tone_s  # the carrier started after the last low read: the earliest end
        self.rep("PASS", "1", "carrier", f"forward {last[0]:.2f} W, reflected {last[1]:.2f} W, SWR "
                 f"{self.rec['meters']['carrier']['swr']} in bypass; up {self.rec['carrier_ms']} ms after the confirm")

        # 2-3. the tune
        t.begin("2")
        budget = min(lim.tune_max_s, tone_end - lim.tone_margin_s - self.clock())
        if budget <= 0:
            return self._abort("no carrier time left for the tune; full tune not sent")
        self.events.append("tune")
        try:
            res = t.full_tune(gate, budget)
        except TargetRefused as e:
            return self._abort(f"the tune was refused: {e}")
        self.rec["reason"], self.rec["tune_ms"] = res.get("reason"), res.get("tune_ms")
        if not res.get("ok"):
            self.rep("FAIL", "2", "full tune", f"{REASONS.get(res.get('reason'), res.get('reason'))} "
                     f"after {res.get('tune_ms')} ms (waited at most {budget:.2f} s)")
            return self._abort(REASONS.get(res.get("reason"), str(res.get("reason"))), reported=True)
        self.rep("PASS", "2", "full tune", f"reply 9 (tune OK) in {res.get('tune_ms')} ms")

        # 4. after the tune
        t.begin("4")
        if tone_end - self.clock() >= lim.after_min_s:
            m = t.read_meters()
            self.rec["meters"]["tuned"] = m
            if m["fwd_w"] > t.max_tune_w:
                return self._abort(f"forward {m['fwd_w']:.2f} W after the tune, above {t.max_tune_w} W")
            self.rep("PASS", "4", "tuned", f"forward {m['fwd_w']:.2f} W, reflected {m['ref_w']:.2f} W, "
                     f"SWR {m.get('swr')} (the tuner's reply)" +
                     "".join(f", {k} {v}" for k, v in m.items() if k not in ("fwd_w", "ref_w", "swr")))
        else:
            self.rep("SKIP", "4", "tuned", f"less than {lim.after_min_s:g} s of carrier left")

        # 5. the tone's end
        t.begin("5")
        if not self.confirmer.done.wait(max(0.0, first_up + lim.tone_s + lim.abort_wait_s - self.clock())):
            return self._abort("the bench key has not ended after the tone")
        r = self.confirmer.reply
        self.rec["step"] = _step_reply(r)
        ok_off, why = self._wait_off(self.lim.abort_wait_s)  # gale-key's exit 5 fails it at once
        if not ok_off:
            return self._abort(f"after the tone: {why}")
        self.rec["meters"]["end"] = self._end_meters
        clean = isinstance(r, dict) and r.get("exit") == 0 and r.get("unkey") == "sent"
        if clean:
            self.rep("PASS", "5", "tone end", f"the step's reply: exit 0, keyed {r.get('keyed_s')} s, unkey sent; "
                     f"{why}")
        else:
            self.rep("FAIL", "5", "tone end", f"the step's reply is not clean ({self._reply_text()}); {why}")

        # 6. bypass
        self._bypass("6")
        return EXIT_FAIL if self.rep.failed() else EXIT_OK

    def _reply_text(self):
        c = self.confirmer
        if c is None or not c.done.is_set():
            return "(no reply yet)"
        if c.error:
            return f"(no answer from the core: {c.error})"
        r = c.reply if isinstance(c.reply, dict) else {}
        return f"(exit {r.get('exit')}, ok {r.get('ok')}, keyed_s {r.get('keyed_s')}, unkey {r.get('unkey')})"

    def _wait_off(self, within):
        """(True, detail) once gale-key says "keyed": false and forward reads below rf_on_w, within
        `within` s; (False, why) otherwise, or at once when gale-key reports exit 5."""
        t = self.target
        deadline = self.clock() + within
        why = "not checked"
        while True:
            c = self.confirmer
            if c is not None and c.done.is_set() and isinstance(c.reply, dict) \
                    and c.reply.get("exit") == GALE_KEY_EXIT_UNKEY:
                self.rec["step"] = _step_reply(c.reply)
                return False, f"gale-key reports exit {GALE_KEY_EXIT_UNKEY}"
            st = self.gk.status(self.lim.status_timeout_s)
            try:
                fwd, ref = t.read_power()
            except TargetError as e:
                fwd, ref = None, None
                why = f"forward power not read ({e})"
            keyed = st.get("keyed") if isinstance(st, dict) else None
            if keyed is False and fwd is not None and fwd < t.rf_on_w:
                self._end_meters = _meters(fwd, ref)
                return True, f'gale-key says "keyed": false; forward {fwd:.2f} W'
            if fwd is not None:
                why = ('gale-key does not say "keyed": false' if keyed is not False else "") + \
                      ("; " if keyed is not False and fwd >= t.rf_on_w else "") + \
                      (f"forward {fwd:.2f} W" if fwd >= t.rf_on_w else "")
            if self.clock() >= deadline:
                return False, why
            self.sleep(0.1)

    def _abort(self, why, reported=False):
        """PTT drops first, always: the unkey, then PTT-off confirmed, then bypass."""
        if self.aborting:
            return EXIT_PTT
        self.aborting = True
        if not reported:
            self.rep("FAIL", "abort", "stop", why)
        self.rec["reason"] = self.rec["reason"] or why
        self.events.append("unkey")
        r = self.gk.unkey()
        self.rec["cut"] = True
        self.rep("PASS" if isinstance(r, dict) and r.get("ok") else "FAIL", "abort", "unkey",
                 "sent on gale-key's unkey socket" + ("" if isinstance(r, dict) else ": no answer"))
        try:
            ok_off, detail = self._wait_off(self.lim.abort_wait_s)
        except BaseException as e:  # noqa: BLE001 - nothing may skip the verdict
            ok_off, detail = False, f"{type(e).__name__}"
        if self.confirmer is not None and self.confirmer.done.is_set():
            self.rec["step"] = _step_reply(self.confirmer.reply)
        if not ok_off:
            return self._ptt_unconfirmed(detail)
        self.rec["meters"]["end"] = self._end_meters
        self.rep("PASS", "abort", "PTT off", detail)
        self._bypass("abort")
        return EXIT_FAIL

    def _ptt_unconfirmed(self, why):
        self.aborting = True
        self.rec["bypass"] = "not sent: PTT off not confirmed"
        self.rep("FAIL", "abort", "PTT off", f"{why}. {PTT_UNCONFIRMED}")
        return EXIT_PTT

    def _bypass(self, step):
        self.target.begin(step)
        self.events.append("bypass")
        try:
            d = self.target.bypass()
            self.rec["bypass"] = "sent"
            self.rep("PASS", step, "bypass", d)
        except TargetError as e:
            self.rec["bypass"] = f"refused: {e}"
            extra = self.target.fail_detail(step)
            self.rep("FAIL", step, "bypass", f"{e}" + (f"; {extra}" if extra else ""))


def walk(target, core, gale_key, out=sys.stdout, **kw):
    """The walk. Returns the exit code."""
    return Walk(target, core, gale_key, out, **kw).run()


# ---- command line ----------------------------------------------------------------------------------

def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conf", default=os.path.join(lt.REPO, "local", "tuner", "ldg-tuner.conf"),
                    help="the ldg-tuner configuration (docs/ldg-tuner.md section 6)")
    ap.add_argument("--core-api", default=DEFAULT_CORE_API, help="the core's local API (default %(default)s)")
    ap.add_argument("--unkey-socket", default=DEFAULT_UNKEY_SOCKET,
                    help="gale-key's unkey socket (default %(default)s)")
    ap.add_argument("--status-timeout", type=float, default=5.0,
                    help="seconds to wait for gale-key's status before the key (default %(default)s)")
    ap.add_argument("--raw-log", default=None,
                    help="the raw byte log (default: ldg-tune-walk-raw-<UTC>.log beside the configuration's log)")
    ap.add_argument("--take-over", action="store_true",
                    help="inside the engineering take-over (tools/eng_takeover.py): the carrier is keyed here through "
                         "eng_gates (eng_direct.DirectCore), and gale-key's status and unkey are the guard's held port")
    return ap.parse_args(argv)


def main(argv=None, out=sys.stdout):
    o = parse_args(argv)
    try:
        conf = lt.load_conf(o.conf)
        rx = lt.rx_argv(conf)
    except (lt.TunerError, OSError, ValueError) as e:
        print(f"FAIL pre configuration: {e}", file=out)
        print("walk: refused before keying; nothing was keyed", file=out)
        return EXIT_REFUSED
    try:
        import serial  # noqa: F401 - pyserial, for the tuner's line
    except ImportError:
        print("FAIL pre pyserial: python3-serial is not installed", file=out)
        print("walk: refused before keying; nothing was keyed", file=out)
        return EXIT_REFUSED
    import ldg_tune_target
    if o.take_over:
        import eng_direct
        try:
            s, gk = eng_direct.walk_session()
            core = eng_direct.DirectCore(s, gk)
        except eng_direct.Refused as e:
            print(f"FAIL pre take-over: {e}", file=out)
            print("walk: refused before keying; nothing was keyed", file=out)
            return EXIT_REFUSED
        sock = conf.get("gale-key-socket") or lt.DEFAULT_GALE_KEY_SOCKET
    else:
        gk = GaleKey(conf.get("gale-key-socket") or lt.DEFAULT_GALE_KEY_SOCKET, o.unkey_socket, o.status_timeout)
        core = CoreSteps(o.core_api)
        sock = gk.status_socket
    probe = lt.KeyedProbe(conf.get("cat-port"), rx, gale_key_socket=sock, ask=lambda: gk.status(1.0))
    target = ldg_tune_target.LdgTarget(conf, open_line=lambda: lt.SerialLine(conf["port"]), probe=probe,
                                       raw_log=o.raw_log)
    return walk(target, core, gk, out, log=lt.Log(conf.get("log"), quiet=True))


if __name__ == "__main__":
    sys.exit(main())
