#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ldg-tuner-protocol: where the station's RF goes through the LDG AT-200PC, and whether the tuner
behaves, before any further keyed run through it. One command; the exit code is the gate.
docs/ldg-tuner.md section 1, "The RF path protocol".

  python3 -I tools/ldg_tuner_protocol.py [--conf FILE] [--channels A,B] [--core-api HOST:PORT]
                                         [--control-socket PATH] [--unkey-socket PATH] [--rsp2]

The tuner's ports on Gangleri: ANT1 the dummy load, ANT2 the MFJ-1708SDR and then the fan dipole.

  0 preconditions (exit 2, before anything switches or keys)
      the channels      both are USB channels in the station's channel table (gale-rx's channels
                        reply) of the station's Step 0 service (the one table with
                        keying.step0_bench, services.step0_service); named by label only, never by dial
      the S-meter       gale-rx answers rx_status (a fresh E7 read on its own loop); an older
                        gale-rx without it is refused here
      the read-only walk  tools/ldg_tuner_walk.py passes: 59, 64, ANT1 (10) confirmed by reply 4
                        with p1 0, 57, version (41), forward and reflected idle under 1.00 W
      gale-key          unkeyed, PTT port held, lines low, EMCON off
      DUMMY LOAD        the core's steps reads it confirmed
  1 baseline        on ANT1, unkeyed, each channel in turn under an operator claim of gale-rx's
                    (the claim keeps the controller's sends off the radio): the S-meter for
                    baseline_s (60 s) through gale-rx's rx_status, and the ale-link floor where
                    gale-rx's status has one. A median of S3 or more is a FAIL: the receiver hears
                    an antenna on the dummy-load port.
  2 receive-only A-B-A-B-A on the first channel, under gale-rx's claim, with gale-key read unkeyed
                    at every S-meter read: ANT1, ANT2, ANT1, ANT2, ANT1, each switch confirmed by
                    the tuner's antenna reply (4), window_s (30 s) of S-meter on each. ANT2 (11)
                    is sent here and nowhere else (Alex, 2026-12-03). Pass requires every switch confirmed
                    and a final confirmed return to ANT1 (exit 5 if that return fails). S-meter
                    readings are recorded and reported only.
  3 keyed, ANT1, bypass, no tune: the bench step's carrier (1000 Hz, 5 s, the radio's 20 W panel
                    setting) through the core, as tools/ldg_tune_walk.py keys it, on each channel,
                    with forward, reflected and SWR (60, 61, 62) read at about 1.5 s and 3.5 s.
                    Then one more carrier on the first channel with no tuner traffic at all
                    (issue #114: polling under RF, or RF itself). Abort at once, unkey first, on
                    SWR above 1.5 or forward above 25 W. Pass: SWR at most 1.3 on both channels,
                    the two within 0.2, forward at most 25 W.
  4 the #114 hang checks: the read-only walk before each carrier and at once after it (within
                    10 s). A tuner that does not answer then is exit 3, naming the carrier
                    (polled or unpolled) that preceded it.

Exit: 0 pass; 1 fail, PTT off confirmed; 2 refused before keying; 3 tuner hung; 5 PTT off not
confirmed (or ANT1 not confirmed after ANT2 was selected).

Never sent: 6 (full tune), 5 (memory tune), 46, 58, 63, 65, 66, 67, 44, 45. The tuner's line
refuses everything outside the read-only walk's set plus 11, and 11 only inside step 2's switch.
No TX gate reaches the tuner: it stays TxGate(False). The key is the bench step's, through the core
and gale-key; the protocol itself keys nothing, and cuts the key on gale-key's unkey socket.
The SCU-17 is never opened here: the S-meter comes from gale-rx, which holds the CAT port.
Nothing printed or recorded carries a frequency, a call, a serial or a port path. Channels are
named by their labels.
"""
import argparse
import io
import json
import os
import re
import signal
import socket
import statistics
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ldg_tuner as lt  # noqa: E402
import ldg_tuner_walk as rw  # noqa: E402
import ldg_tune_walk as tw  # noqa: E402
import services  # noqa: E402  (the one loader of the service tables)

OPS = lt.OPS
EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_HUNG, EXIT_PTT = 0, 1, 2, 3, 5
STEP = "bench"
DEFAULT_CHANNELS = ("03DALE", "14BALE")
DEFAULT_CONTROL_SOCKET = "/run/gale-rx/control.sock"
# The protocol's line: the read-only walk's commands, plus ANT2 (11) for step 2's switch alone.
PROTOCOL_OP_NAMES = rw.WALK_OP_NAMES + ("ant2",)
PROTOCOL_OPS = frozenset(OPS[n] for n in PROTOCOL_OP_NAMES)
ANT1_UNCONFIRMED = "ANT1 COULD NOT BE CONFIRMED: the receiver may be on the antenna; switch the radio off"


class Limits:
    """Every limit and wait, in seconds, watts, S-units and ratios. Tests shorten the times."""

    def __init__(self, **kw):
        self.baseline_s = 60.0  # step 1, per channel
        self.window_s = 30.0  # step 2, per antenna read
        self.read_every_s = 1.0  # one rx_status (and one gale-key status) per this
        self.baseline_max_s = 3.0  # S3: a median at or above it on ANT1 fails step 1
        self.claim_hold_s = 120.0  # gale-rx's claim-max-s
        self.claim_wait_s = 60.0  # a claim not granted by then: refused
        self.ctl_timeout_s = 5.0
        self.tune_timeout_s = 60.0  # gale-rx answers a tune once the tuner daemon has (none here)
        self.ant1_retry_s = 10.0  # returning to ANT1 while rule 2 refuses
        self.tone_s = 5.0  # the bench step's tone, as the prepare must say
        self.arm_s = 0.6  # past the core's 0.5 s arming time
        self.read_at_s = (1.5, 3.5)  # the meter reads of a polled carrier, after the confirm
        self.abort_wait_s = 3.0  # after the unkey or the key's end: gale-key unkeyed within this
        self.status_timeout_s = 1.0
        self.hang_check_s = 10.0  # the read-only walk starts within this of the key's end
        self.max_fwd_w = float(lt.MAX_TUNE_W)  # 25 W
        self.min_fwd_w = float(lt.MIN_TUNE_W)  # below it a read finds no carrier
        self.swr_abort = 1.5
        self.swr_pass = 1.3
        self.swr_match = 0.2
        for k, v in kw.items():
            if not hasattr(self, k):
                raise ValueError(f"no limit {k}")
            setattr(self, k, v)


def s_units(n):
    """The FT-897D's E7 S-meter nibble (0-15) in S-units: 0-9 are S0-S9; above S9 each step is
    10 dB, and an S-unit is 6 dB, so 10 reads 9 + 10/6. (The radio's scale, Hamlib's reading of
    the nibble; the comparisons are in S-units.)"""
    return float(n) if n <= 9 else 9 + (n - 9) * 10 / 6


def s_text(n):
    return f"S{n}" if n <= 9 else f"S9+{(n - 9) * 10}"


# ---- the tuner's line and the tuner, for this protocol --------------------------------------------

class ProtocolLine(rw.WalkLine):
    """The tuner's line: the read-only walk's commands always, ANT2 (11) only while ant2_open is set,
    which only Protocol._select(2) does, inside step 2."""

    def __init__(self, line, raw=None):
        super().__init__(line, raw)
        self.ant2_open = False

    def write(self, data):
        data = bytes(data)
        ok = len(data) == lt.FRAME_LEN and data[0] == lt.SYNC and data[1] in PROTOCOL_OPS
        if ok and data[1] == OPS["ant2"] and not self.ant2_open:
            raise rw.WalkRefused("ANT2 (11) is sent only in the protocol's receive-only step")
        if not ok:
            raise rw.WalkRefused("the protocol sends only " + ", ".join(PROTOCOL_OP_NAMES))
        n = self._line.write(data)
        self.raw.add("tx", data)
        return n

    def rts_low(self):
        try:
            self._line.set_rts(False)
        except Exception:  # noqa: BLE001 - closing anyway
            pass


class TunerSide:
    """The tuner, opened for one stretch of the protocol and closed before each read-only walk."""

    def __init__(self, open_line, probe, timing=None):
        self._open_line, self.probe = open_line, probe
        self.timing = timing or lt.Timing()
        self.raw = rw.RawLog()
        self.line = self.tuner = None

    def open(self):
        if self.tuner is None:
            self.line = ProtocolLine(self._open_line(), self.raw)
            self.tuner = lt.Tuner(self.line, self.probe, lt.TxGate(False), self.timing)
        return self.tuner

    def close(self):
        if self.line is not None:
            self.line.ant2_open = False
            self.line.rts_low()
        if self.tuner is not None:
            self.tuner.close()
        elif self.line is not None:
            self.line.close()
        self.line = self.tuner = None

    def safe_state(self):
        """The read-only walk's step 2: 59, 64, ANT1 (10) confirmed by reply 4, 57."""
        return rw._safe_state(self.open())

    def select(self, port):
        """10 or 11 under rule 2, confirmed by the tuner's antenna reply (4). Returns the detail;
        raises TunerError (refused, no reply, or another port reported)."""
        t = self.open()
        op = OPS["ant1"] if port == 1 else OPS["ant2"]
        if port == 2:
            self.line.ant2_open = True
        try:
            t._send(op)
        finally:
            self.line.ant2_open = False
        ports = [lt.ANTENNA_PORT[p1] for typ, p1, _ in t._collect(t.t.quiet) if typ == lt.REPLY["antenna"]]
        if not ports:
            raise lt.TunerError(f"sent ANT{port} ({op}); the tuner sent no antenna reply (4)", "unconfirmed")
        if any(p != port for p in ports):
            raise lt.TunerError(f"sent ANT{port} ({op}); the tuner reports antenna {ports[-1]}", "unconfirmed")
        t.state["relays"].update(antenna=port, source="set", port_by="operator")
        return f"ANT{port} ({op}) confirmed by the tuner's antenna reply (port {port})"

    def power(self):
        t = self.open()
        return (t._read_value(OPS["fwd"], lt.REPLY["fwd"]) / 100, t._read_value(OPS["ref"], lt.REPLY["ref"]) / 100)

    def meters(self):
        return self.open().poll()


# ---- the station: gale-rx's control socket ----------------------------------------------------------

class CtlError(Exception):
    pass


class GaleRx:
    """gale-rx's control socket: one JSON request per connection (docs/station-controller.md)."""

    def __init__(self, path=DEFAULT_CONTROL_SOCKET, timeout=5.0):
        self.path, self.timeout = path, timeout

    def ask(self, req, timeout=None):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout or self.timeout)
        try:
            s.connect(self.path)
            s.sendall(json.dumps(req, separators=(",", ":")).encode() + b"\n")
            buf = b""
            while b"\n" not in buf and len(buf) < 1 << 20:
                d = s.recv(65536)
                if not d:
                    break
                buf += d
            rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as e:
            raise CtlError(f"gale-rx's control socket did not answer ({type(e).__name__})")
        finally:
            s.close()
        if not isinstance(rep, dict):
            raise CtlError("gale-rx's answer is not one JSON object")
        return rep

    def channels(self):
        return self.ask({"cmd": "channels"})

    def rx_status(self):
        return self.ask({"cmd": "rx_status"})

    def status(self):
        return self.ask({"cmd": "status"})

    def claim(self, channel, hold_s, service):
        return self.ask({"cmd": "claim", "service": service, "channel": channel, "kind": "operator",
                         "hold_s": hold_s, "owner": "tuner-protocol"})

    def tune(self, claim, channel, timeout, service):
        return self.ask({"cmd": "tune", "claim": claim, "service": service, "channel": channel}, timeout)

    def release(self, claim):
        return self.ask({"cmd": "release", "claim": claim})


class PrepSession(tw.StepSession):
    """The core's step session, with the bench step's channel named (docs/station-controller.md,
    "Local requests: the steps": step_prepare's optional channel)."""

    def prepare_on(self, channel, service):
        return tw._lines_call(self.f, {"cmd": "step_prepare", "step": STEP, "service": service, "channel": channel})


# ---- the record -------------------------------------------------------------------------------------

class Record:
    """JSON lines, one per event, under the configuration's local/tuner directory. Never a dial or a
    call: the callers give it labels, S-meter nibbles, watts, ratios and verdicts only."""

    def __init__(self, path):
        self.path = path
        self.ok = True
        self._lock = threading.Lock()

    def __call__(self, event, **kw):
        if not self.path:
            return
        line = json.dumps({"utc": lt.utc_text(), "event": event, **kw})
        with self._lock:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                self.ok = False


def record_path(conf, now=None):
    base = os.path.dirname(conf.get("log") or os.path.join(lt.REPO, "local", "tuner", "ldg-tuner.jsonl"))
    now = now or time.gmtime()
    return os.path.join(base, time.strftime("ldg-tuner-protocol-%Y%m%dT%H%M%SZ.jsonl", now))


# ---- the read-only walk as the hang check --------------------------------------------------------------

HUNG_MARKS = ("(timeout)", "(malformed)", "rx: nothing", "forward power not read")


def walk_verdict(code, text):
    """The read-only walk's result as one of pass, refused, rf_on, hung, fail. A FAIL in its tuner
    steps (2 to 4) that is a tuner not answering is hung; reading RF while gale-key says unkeyed is
    rf_on."""
    if code == rw.EXIT_OK:
        return "pass"
    if code == rw.EXIT_PREFLIGHT:
        return "refused"
    tuner = [ln for ln in text.splitlines() if re.match(r"FAIL +[234] ", ln)]
    if any("not idle" in ln for ln in tuner):
        return "rf_on"
    if any(m in ln for ln in tuner for m in HUNG_MARKS):
        return "hung"
    return "fail"


# ---- the protocol -------------------------------------------------------------------------------------

class ProtocolSignal(BaseException):
    """A signal while the protocol runs: the clean-up path runs."""


class Stop(Exception):
    """A verdict reached: the protocol stops with code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Protocol:
    def __init__(self, *, channels, tuner, ctl, core, gale_key, walk_fn, out=sys.stdout, limits=None,
                 record=None, rsp2=None, clock=time.monotonic, sleep=time.sleep, install_signals=True,
                 services_dir=None, owner_uid=0):
        self.channels = list(channels)
        self.services_dir, self.owner_uid = services_dir, owner_uid  # the service tables (tw.bench_service)
        self.service = None  # the station's Step 0 service, read from its table in the preconditions
        self.tn, self.ctl, self.core, self.gk = tuner, ctl, core, gale_key
        self.walk_fn = walk_fn
        self.out = out
        self.lim = limits or Limits()
        self.rec = record or (lambda event, **kw: None)
        self.rsp2 = rsp2
        self.clock, self.sleep = clock, sleep
        self.install_signals = install_signals
        self.rep = tw.Report(out)
        self.claims = []  # gale-rx claims held, to release
        self.ant2_sent = False  # 11 has gone out and ANT1 has not been confirmed since
        self.keyed = False  # a confirm went out and PTT off is not yet confirmed
        self.session = None
        self.confirmer = None
        self.keys = 0  # carriers confirmed
        self.last_carrier = None
        self.results = {"baseline": {}, "abab": [], "carriers": []}
        self.cleaning = False

    # -- signals
    def _on_signal(self, signo, frame_):
        if not self.cleaning:
            raise ProtocolSignal(signal.Signals(signo).name)

    def _install(self):
        old = {}
        if self.install_signals and threading.current_thread() is threading.main_thread():
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                old[s] = signal.signal(s, self._on_signal)
        return old

    # -- run
    def run(self):
        old = self._install()
        code = EXIT_FAIL
        try:
            try:
                code = self._run()
            except Stop as e:
                code = e.code
            except ProtocolSignal as e:
                self.rep("FAIL", "stop", "signal", f"{e}")
                code = EXIT_REFUSED if self.keys == 0 and not self.ant2_sent else EXIT_FAIL
            except Exception as e:  # noqa: BLE001 - any defect runs the clean-up path
                self.rep("FAIL", "stop", "error", f"{type(e).__name__}")
                code = EXIT_REFUSED if self.keys == 0 and not self.ant2_sent else EXIT_FAIL
        finally:
            code = self._clean_up(code)
            for s, h in old.items():
                signal.signal(s, h)
        verdict = {EXIT_OK: "PASS", EXIT_FAIL: "FAIL; PTT off confirmed", EXIT_REFUSED: "refused before keying",
                   EXIT_HUNG: "FAIL; the tuner hung", EXIT_PTT: "FAIL; PTT off (or ANT1) not confirmed"}[code]
        self.rec("result", exit=code, verdict=verdict, **self.results)
        print(f"protocol: {verdict}; exit {code}", file=self.out, flush=True)
        return code

    def _clean_up(self, code):
        """PTT drops first, always; then ANT1 if ANT2 was ever left selected; then the claims and the
        tuner's port (RTS low). A clean-up that cannot confirm PTT off or ANT1 is exit 5."""
        self.cleaning = True
        try:
            if self.keyed:
                ok, why = self._cut(f"stopped with the key under way (exit {code})")
                self.keyed = False
                self.rep("PASS" if ok else "FAIL", "abort", "PTT off", why if ok else f"{why}. {tw.PTT_UNCONFIRMED}")
                code = code if ok else EXIT_PTT
            if self.ant2_sent:
                if not self._end_on_ant1("clean-up"):
                    code = EXIT_PTT
        except BaseException as e:  # noqa: BLE001 - nothing may skip the verdict
            self.rep("FAIL", "clean-up", "error", type(e).__name__)
            code = EXIT_PTT
        finally:
            for c in list(self.claims):
                self._release(c)
            if self.session is not None:
                self.session.close()
                self.session = None
            self.tn.close()
        return code

    def _run(self):
        self._frontend()
        self._preconditions()
        self._baseline()
        self._abab()
        self.tn.close()
        self._keyed_steps()
        return EXIT_FAIL if self.rep.failed() else EXIT_OK

    def _frontend(self):
        """Issue #116: the radio's front end (IPO, ATT, NB, AGC on) is read and set by BC, and read again, before
        anything else: a read that fails refuses the protocol (exit 2, nothing keyed), a pair that still differs
        after its write fails it (exit 1, nothing keyed). Alex, 2026-12-03: "Read, and set by BC"."""
        try:
            r = self.ctl.ask({"cmd": "frontend"}, 60.0)
        except CtlError as e:
            self._refuse("front end", str(e))
        if r.get("ok"):
            w = r.get("written") or []
            self.rep("PASS", "pre", "front end",
                     f"read, {len(w)} pair(s) written{' (' + ', '.join(x['addr'] for x in w) + ')' if w else ''}, read again")
            self.rec("frontend", written=[x["addr"] for x in w])
            return
        why = r.get("reason") or "no reason given"
        if r.get("code") == "not-applied":
            self.rep("FAIL", "pre", "front end", why)
            self.rec("failed", what="front end", why=why)
            raise Stop(EXIT_FAIL)
        self._refuse("front end", why)

    # -- helpers
    def _refuse(self, what, why):
        self.rep("FAIL", "pre", what, why)
        self.rec("refused", what=what, why=why)
        raise Stop(EXIT_REFUSED)

    def _status_keyed(self):
        st = self.gk.status(self.lim.status_timeout_s)
        return st.get("keyed") if isinstance(st, dict) else None

    def _claim(self, channel):
        """An operator claim of gale-rx's on the FT-897D, granted, then the tune to channel. Returns
        (claim, radio). A claim not granted within claim_wait_s, or a tune refused, refuses the
        protocol: nothing has keyed."""
        deadline = self.clock() + self.lim.claim_wait_s
        while True:
            try:
                r = self.ctl.claim(channel, self.lim.claim_hold_s, self.service)
            except CtlError as e:
                self._refuse("claim", str(e))
            if not r.get("ok"):
                self._refuse("claim", f"gale-rx refused the claim on {channel}: {r.get('reason')}")
            if r.get("granted"):
                break
            self._release(r.get("claim"), keep=False)
            if self.clock() >= deadline:
                self._refuse("claim", f"the radio is not free for {self.lim.claim_wait_s:g} s ({r.get('waiting')})")
            self.sleep(min(2.0, self.lim.read_every_s * 2))
        c = r["claim"]
        self.claims.append(c)
        try:
            t = self.ctl.tune(c, channel, self.lim.tune_timeout_s, self.service)
        except CtlError as e:
            self._refuse("tune", str(e))
        if not t.get("ok"):
            self._refuse("tune", f"gale-rx did not tune {channel}: {t.get('reason')}")
        return c, r.get("radio")

    def _release(self, claim, keep=True):
        if claim is None:
            return
        try:
            self.ctl.release(claim)
        except CtlError:
            pass
        if keep and claim in self.claims:
            self.claims.remove(claim)

    def _levels(self):
        try:
            got = ((self.ctl.status().get("ale") or {}).get("rx_level"))
        except CtlError:
            return None
        return got if isinstance(got, list) else None

    def _window(self, step, channel, antenna, seconds, radio):
        """seconds of S-meter through gale-rx's rx_status, one read per read_every_s, with gale-key
        read unkeyed at each. Returns the summary. A keyed gale-key raises Stop after the caller's
        clean-up path (the caller handles ANT2)."""
        before = self._levels()
        seen = {(x.get("from"), x.get("at")) for x in before or []}
        reads, end = [], self.clock() + seconds
        while True:
            k = self._status_keyed()
            if k is not False:
                raise KeyedDuringReceive("gale-key says it is keyed" if k else "gale-key's status could not be read")
            try:
                s = self.ctl.rx_status()
            except CtlError as e:
                raise ReadFailed(str(e))
            if not s.get("ok") or not isinstance(s.get("smeter"), int) or not 0 <= s["smeter"] <= 15:
                raise ReadFailed(f"gale-rx's rx_status: {s.get('reason') or 'no S-meter in the answer'}")
            if radio and s.get("radio") and s["radio"] != radio:
                raise ReadFailed("the S-meter is not the claimed radio's")
            reads.append(s["smeter"])
            if self.clock() >= end:
                break
            self.sleep(max(0.0, min(self.lim.read_every_s, end - self.clock())))
        after = self._levels()
        floor = None if after is None else [x.get("floor_db") for x in after
                                            if (x.get("from"), x.get("at")) not in seen
                                            and isinstance(x.get("floor_db"), (int, float))]
        med = statistics.median(s_units(n) for n in reads)
        w = {"channel": channel, "antenna": antenna, "reads": len(reads), "smeter": reads,
             "median_s": round(med, 2), "min": min(reads), "max": max(reads),
             "floor_db": floor if floor else None}
        if self.rsp2 is not None:
            w["rsp2"] = self.rsp2(channel, antenna, seconds)
        fl = f"; ale-link floor {statistics.median(floor):.1f} dB ({len(floor)} frames)" if floor else \
            "; no ale-link floor in the window"
        w["text"] = (f"{channel} on ANT{antenna}: median {s_text(round(statistics.median(reads)))} "
                     f"({w['median_s']:g} S-units), {s_text(w['min'])} to {s_text(w['max'])}, {len(reads)} reads{fl}")
        self.rec("smeter", step=step, **{k: v for k, v in w.items() if k != "text"})
        return w

    # -- 0. preconditions
    def _preconditions(self):
        try:
            self.service = tw.bench_service(self.services_dir, self.owner_uid)
        except services.ServiceError as e:
            self._refuse("channels", f"the service tables: {e}")
        try:
            ch = self.ctl.channels()
        except CtlError as e:
            self._refuse("channels", str(e))
        rows = ch.get("channels") if isinstance(ch.get("channels"), list) else []
        for label in self.channels:
            row = next((r for r in rows if r.get("label") == label), None)
            if row is None or row.get("service") != self.service or row.get("mode") != "USB":
                self._refuse("channels", f"{label} is not an {self.service} USB channel in the station's channel table")
        self.rep("PASS", "pre", "channels", f"{', '.join(self.channels)}: {self.service} USB channels in the "
                 "station's channel table")
        try:
            s = self.ctl.rx_status()
        except CtlError as e:
            self._refuse("S-meter", str(e))
        if not s.get("ok"):
            why = s.get("reason") or s.get("error") or "refused"
            if "unknown request" in str(why):
                why = "this gale-rx has no rx_status request (an older gale-rx): the S-meter cannot be read"
            self._refuse("S-meter", f"gale-rx's rx_status: {why}")
        if not isinstance(s.get("smeter"), int) or not 0 <= s["smeter"] <= 15:
            self._refuse("S-meter", "gale-rx's rx_status carries no S-meter")
        self.rep("PASS", "pre", "S-meter", f"gale-rx's rx_status answers ({s_text(s['smeter'])} now)")
        if self.rsp2 is None:
            self.rep("SKIP", "pre", "RSP2", "the RSP2 leg is off (the RSP2 is not connected to the 1708SDR)")
        self._walk("pre", first=True)
        ok, why = tw.gale_key_healthy(self.gk.status())
        if not ok:
            self._refuse("gale-key", why)
        self.rep("PASS", "pre", "gale-key", why)
        try:
            r = self.core.steps()
        except (OSError, ValueError) as e:
            self._refuse("dummy load", f"the core did not answer ({type(e).__name__})")
        dl = ((r or {}).get("steps") or {}).get("dummy_load") if isinstance(r, dict) else None
        if not (isinstance(dl, dict) and dl.get("ok") is True):
            self._refuse("dummy load", "the core's steps does not read DUMMY LOAD confirmed")
        self.rep("PASS", "pre", "dummy load", "the core's steps reads DUMMY LOAD confirmed")

    # -- the read-only walk
    def _walk(self, label, first=False, after_key_at=None):
        """The read-only walk, with the tuner's port closed for it. Before anything keyed, any
        failure refuses (exit 2). After a carrier: hung is exit 3, RF on is exit 5, any other
        failure exit 1."""
        self.tn.close()
        if after_key_at is not None:
            late = self.clock() - after_key_at
            if late > self.lim.hang_check_s:
                self.rep("FAIL", "4", f"walk {label}", f"started {late:.1f} s after the key's end, past "
                         f"{self.lim.hang_check_s:g} s")
        buf = io.StringIO()
        code = self.walk_fn(buf)
        v = walk_verdict(code, buf.getvalue())
        fails = [ln.strip() for ln in buf.getvalue().splitlines() if ln.startswith("FAIL")]
        self.rec("walk", label=label, exit=code, verdict=v, after=self.last_carrier and self._carrier_name(),
                 fails=fails)
        step = "pre" if first else "4"
        if v == "pass":
            self.rep("PASS", step, f"walk {label}", "the read-only walk passes: version, 59, 64, ANT1 confirmed, "
                     "57, idle")
            return
        detail = "; ".join(fails) or f"exit {code}"
        if self.keys == 0:
            self._refuse(f"walk {label}", f"the read-only walk did not pass ({v}): {detail}")
        if v == "hung":
            self.rep("FAIL", step, f"walk {label}", f"TUNER HUNG after the {self._carrier_name()}: {detail}")
            self.results["hung_after"] = self._carrier_name()
            raise Stop(EXIT_HUNG)
        if v == "rf_on":
            self.rep("FAIL", step, f"walk {label}", f"the tuner reads RF with gale-key unkeyed: {detail}")
            r = self.gk.unkey()
            self.rep("PASS" if isinstance(r, dict) and r.get("ok") else "FAIL", "abort", "unkey",
                     "sent on gale-key's unkey socket")
            self.rep("FAIL", "abort", "PTT off", tw.PTT_UNCONFIRMED)
            raise Stop(EXIT_PTT)
        self.rep("FAIL", step, f"walk {label}", f"the read-only walk did not pass ({v}): {detail}")
        raise Stop(EXIT_FAIL)

    def _carrier_name(self):
        ch, polled = self.last_carrier
        return f"{'polled' if polled else 'unpolled'} carrier on {ch}"

    # -- 1. baseline
    def _baseline(self):
        ok, d = self._tuner_step("1", "ANT1", self.tn.safe_state)
        if not ok:
            raise Stop(EXIT_FAIL)
        for ch in self.channels:
            c, radio = self._claim(ch)
            try:
                w = self._receive_window("1", ch, 1, self.lim.baseline_s, radio)
            finally:
                self._release(c)
            self.results["baseline"][ch] = {k: w[k] for k in ("median_s", "min", "max", "reads", "floor_db")}
            if w["median_s"] >= self.lim.baseline_max_s:
                self.rep("FAIL", "1", f"baseline {ch}", f"{w['text']}: S{self.lim.baseline_max_s:g} or more on the "
                         "dummy-load port, so the receiver is hearing an antenna")
                raise Stop(EXIT_FAIL)
            self.rep("PASS", "1", f"baseline {ch}", w["text"])

    def _tuner_step(self, step, what, fn):
        self.tn.raw.begin(step)
        try:
            res = fn()
        except lt.TunerError as e:
            self.rep("FAIL", step, what, f"{e} ({e.code}); {self.tn.raw.summary(step)}")
            return False, str(e)
        ok, d = res if isinstance(res, tuple) else (True, res)
        self.rep("PASS" if ok else "FAIL", step, what, d)
        return ok, d

    def _receive_window(self, step, ch, antenna, seconds, radio):
        try:
            return self._window(step, ch, antenna, seconds, radio)
        except KeyedDuringReceive as e:
            self.rep("FAIL", step, f"read {ch} ANT{antenna}", f"{e} during a receive-only read: keying was not "
                     "held off")
            raise Stop(EXIT_FAIL)
        except ReadFailed as e:
            self.rep("FAIL", step, f"read {ch} ANT{antenna}", str(e))
            raise Stop(EXIT_FAIL)

    # -- 2. A-B-A-B-A
    def _abab(self):
        ok, why = tw.gale_key_healthy(self.gk.status())
        if not ok:
            self.rep("FAIL", "2", "gale-key", why)
            raise Stop(EXIT_FAIL)
        ch = self.channels[0]
        plan = [1, 2, 1, 2, 1]
        groups = ([0, 1], [2, 3, 4])  # each inside one claim, under claim-max-s; ANT1 between them
        for g in groups:
            c, radio = self._claim(ch)
            try:
                for i in g:
                    port = plan[i]
                    if port == 2:
                        self.ant2_sent = True
                    if not self._tuner_step("2", f"switch {i + 1} ANT{port}", lambda: self.tn.select(port))[0]:
                        raise Stop(EXIT_FAIL)
                    if port == 1:
                        self.ant2_sent = False
                    w = self._receive_window("2", ch, port, self.lim.window_s, radio)
                    self.results["abab"].append({"antenna": port, "median_s": w["median_s"],
                                                 "min": w["min"], "max": w["max"]})
                    self.rep("PASS", "2", f"read {i + 1} ANT{port}", w["text"])
            finally:
                # Back on ANT1 while the claim still keeps the controller's sends off the radio. Not
                # confirmed: the claim is left to lapse at its hold_s, never released early.
                if (self.ant2_sent or g is groups[-1]) and not self._end_on_ant1("2"):
                    self.claims.remove(c)
                    self.rec("claim_left", why="ANT1 not confirmed: the claim lapses at its hold_s")
                    raise Stop(EXIT_PTT)
                self._release(c)
        a = [w["median_s"] for w in self.results["abab"] if w["antenna"] == 1]
        b = [w["median_s"] for w in self.results["abab"] if w["antenna"] == 2]
        diff = statistics.mean(b) - statistics.mean(a)
        self.results["abab_diff_s"] = round(diff, 2)
        text = (f"ANT2 {diff:+.2f} S-units over ANT1 (ANT1 reads {', '.join(f'{x:g}' for x in a)}; "
                f"ANT2 reads {', '.join(f'{x:g}' for x in b)})")
        self.rep("PASS", "2", "A-B-A-B-A", f"all switches confirmed, ended on ANT1 confirmed; {text}")

    def _end_on_ant1(self, step):
        """ANT1 (10) under rule 2, confirmed by the antenna reply, retried while rule 2 refuses (RF
        on, or keyed) for up to ant1_retry_s. True when confirmed."""
        deadline = self.clock() + self.lim.ant1_retry_s
        why = None
        while True:
            self.tn.raw.begin(step)
            try:
                d = self.tn.select(1)
                self.ant2_sent = False
                self.rep("PASS", step, "end on ANT1", d)
                return True
            except lt.TunerError as e:
                why = f"{e} ({e.code})"
            except Exception as e:  # noqa: BLE001 - the port itself failed
                why = type(e).__name__
            if self.clock() >= deadline:
                break
            self.sleep(0.25)
        self.rep("FAIL", step, "end on ANT1", f"{why}; {self.tn.raw.summary(step)}. {ANT1_UNCONFIRMED}")
        self.rec("ant1_unconfirmed", why=why)
        return False

    # -- 3 and 4. the keyed steps
    def _keyed_steps(self):
        plan = [(self.channels[0], True), (self.channels[1], True), (self.channels[0], False)]
        for ch, polled in plan:
            self._walk(f"before the {'polled' if polled else 'unpolled'} carrier on {ch}")
            code, key_end = self._carrier(ch, polled)
            if code == EXIT_PTT:
                raise Stop(EXIT_PTT)
            self.last_carrier = (ch, polled)
            self._walk(f"after the {'polled' if polled else 'unpolled'} carrier on {ch}", after_key_at=key_end)
            if code is not None:
                raise Stop(code)
        polled = [c for c in self.results["carriers"] if c["polled"]]
        swrs = {c["channel"]: c["swr_max"] for c in polled}
        fwd = max(c["fwd_max"] for c in polled)
        a, b = (swrs[self.channels[0]], swrs[self.channels[1]])
        text = (f"SWR {a} on {self.channels[0]}, {b} on {self.channels[1]}; forward at most {fwd:.2f} W "
                "(the tuner's 62 and 60 replies, in bypass on ANT1)")
        if a > self.lim.swr_pass or b > self.lim.swr_pass:
            self.rep("FAIL", "3", "SWR", f"{text}: above {self.lim.swr_pass}")
        elif abs(a - b) > self.lim.swr_match:
            self.rep("FAIL", "3", "SWR", f"{text}: the two differ by more than {self.lim.swr_match}")
        elif fwd > self.lim.max_fwd_w:
            self.rep("FAIL", "3", "forward", f"{text}: above {self.lim.max_fwd_w:g} W")
        else:
            self.rep("PASS", "3", "SWR", f"{text}: at most {self.lim.swr_pass} on both, within {self.lim.swr_match}")

    def _carrier(self, ch, polled):
        """One bench carrier on ch, ANT1, bypass, no tune. Returns (None or an exit code, the key's
        end): None goes on; EXIT_FAIL stops after the hang check; EXIT_PTT stops at once."""
        name = f"{'polled' if polled else 'unpolled'} carrier on {ch}"
        step = "3"
        refuse = EXIT_REFUSED if self.keys == 0 else EXIT_FAIL
        lim = self.lim

        def stop_before(what, why):
            self.rep("FAIL", step, f"{name}: {what}", f"{why}; nothing keyed")
            self._cancel()
            raise Stop(refuse)
        try:
            r = self.core.steps()
        except (OSError, ValueError) as e:
            stop_before("dummy load", f"the core did not answer ({type(e).__name__})")
        dl = ((r or {}).get("steps") or {}).get("dummy_load") if isinstance(r, dict) else None
        if not (isinstance(dl, dict) and dl.get("ok") is True):
            stop_before("dummy load", "the core's steps does not read DUMMY LOAD confirmed")
        ok, why = tw.gale_key_healthy(self.gk.status())
        if not ok:
            stop_before("gale-key", why)
        if not self._tuner_step(step, f"{name}: ANT1, bypass", self.tn.safe_state)[0]:
            stop_before("ANT1", "ANT1 not confirmed")
        try:
            fwd, ref = self.tn.power()
        except lt.TunerError as e:
            stop_before("idle", f"forward power not read ({e})")
        if fwd * 100 >= lt.RF_ON_CW or ref * 100 >= lt.RF_ON_CW:
            stop_before("idle", f"forward {fwd:.2f} W, reflected {ref:.2f} W: RF is on before the key")
        try:
            self.session = self.core.session()
            prep = self.session.prepare_on(ch, self.service)
        except (OSError, ValueError) as e:
            stop_before("bench prepare", f"the core did not answer ({type(e).__name__})")
        self._prepare_id = (prep or {}).get("prepare_id") if isinstance(prep, dict) else None
        prepared_at = self.clock()
        try:
            steps_now = self.core.steps()
        except (OSError, ValueError):
            steps_now = None
        try:
            tw.open_tx_gate(prep, steps_now, lim.tone_s, service=self.service)  # Option A's gate; no gate reaches the tuner
        except tw.GateRefused as e:
            stop_before("bench prepare", str(e))
        if prep["confirm"].get("channel") != ch:
            stop_before("bench prepare", f"the prepare is not for {ch}")
        self.rep("PASS", step, f"{name}: bench prepare", f"the bench step for {self.service} on {ch}, 1000 Hz for "
                 f"{lim.tone_s:g} s at the panel's power, DUMMY LOAD confirmed")
        wait = prepared_at + lim.arm_s - self.clock()
        if wait > 0:
            self.sleep(wait)
        rec = {"channel": ch, "polled": polled, "reads": []}
        self.results["carriers"].append(rec)
        self.keyed = True
        self.keys += 1
        self.confirmer = tw.Confirmer(self.session, prep["prepare_id"], prep["confirm"]["phrase"])
        t0 = self.clock()
        self.confirmer.start()
        if polled:
            for at in lim.read_at_s:
                rest = t0 + at - self.clock()
                if rest > 0:
                    self.sleep(rest)
                if self.confirmer.done.is_set():
                    return self._abort(name, f"the bench key ended before the read at {at:g} s "
                                       f"{self._reply_text()}"), self.clock()
                self.tn.raw.begin(step)
                try:
                    m = self.tn.meters()
                except lt.TunerError as e:
                    return self._abort(name, f"the meters were not read at {at:g} s ({e})"), self.clock()
                swr = m["swr"]
                read = {"at_s": at, "fwd_w": m["fwd_w"], "ref_w": m["ref_w"], "swr": swr,
                        "swr_from_fwd_ref": m["swr_from_fwd_ref"]}
                rec["reads"].append(read)
                d = (f"at {at:g} s: forward {m['fwd_w']:.2f} W, reflected {m['ref_w']:.2f} W, SWR "
                     f"{swr if swr is not None else 'infinite'}")
                if m["fwd_w"] > lim.max_fwd_w:
                    return self._abort(name, f"{d}: forward above {lim.max_fwd_w:g} W"), self.clock()
                if m["fwd_w"] < lim.min_fwd_w:
                    return self._abort(name, f"{d}: no carrier (under {lim.min_fwd_w:g} W)"), self.clock()
                if swr is None or swr > lim.swr_abort:
                    return self._abort(name, f"{d}: SWR above {lim.swr_abort}"), self.clock()
                self.rep("PASS", step, f"{name}: meters", d)
            rec["swr_max"] = max(r["swr"] for r in rec["reads"])
            rec["fwd_max"] = max(r["fwd_w"] for r in rec["reads"])
        if not self.confirmer.done.wait(max(0.0, t0 + lim.tone_s + lim.abort_wait_s - self.clock())):
            return self._abort(name, "the bench key has not ended after the tone"), self.clock()
        key_end = self.clock()
        r = self.confirmer.reply
        rec["step"] = tw._step_reply(r)
        if isinstance(r, dict) and r.get("exit") == tw.GALE_KEY_EXIT_UNKEY:
            self._cut_and_report(name, f"gale-key reports exit {tw.GALE_KEY_EXIT_UNKEY}", confirmed=False)
            return EXIT_PTT, key_end
        ok, why = self._wait_unkeyed()
        if not ok:
            self._cut_and_report(name, f"after the tone: {why}", confirmed=False)
            return EXIT_PTT, key_end
        self.keyed = False
        self._release_session()
        if not (isinstance(r, dict) and r.get("exit") == 0 and r.get("unkey") == "sent"):
            self.rep("FAIL", step, f"{name}: tone end", f"the step's reply is not clean {self._reply_text()}; {why}")
            return EXIT_FAIL, key_end
        self.rep("PASS", step, f"{name}: tone end", f"exit 0, keyed {r.get('keyed_s')} s, unkey sent; {why}" +
                 ("" if polled else "; no tuner traffic during the carrier"))
        return None, key_end

    def _reply_text(self):
        c = self.confirmer
        if c is None or not c.done.is_set():
            return "(no reply yet)"
        if c.error:
            return f"(no answer from the core: {c.error})"
        r = c.reply if isinstance(c.reply, dict) else {}
        return f"(exit {r.get('exit')}, ok {r.get('ok')}, keyed_s {r.get('keyed_s')}, unkey {r.get('unkey')})"

    def _cancel(self):
        if self.session is not None and getattr(self, "_prepare_id", None):
            try:
                self.session.cancel(self._prepare_id)
            except (OSError, ValueError):
                pass
        self._release_session()

    def _release_session(self):
        if self.session is not None:
            self.session.close()
            self.session = None

    def _wait_unkeyed(self, within=None):
        """gale-key says "keyed": false within the time: (True, detail), else (False, why)."""
        deadline = self.clock() + (self.lim.abort_wait_s if within is None else within)
        while True:
            k = self._status_keyed()
            if k is False:
                return True, 'gale-key says "keyed": false'
            if self.clock() >= deadline:
                return False, 'gale-key does not say "keyed": false' if k is not None else \
                    "gale-key's status could not be read"
            self.sleep(0.1)

    def _cut(self, why):
        """The unkey on gale-key's unkey socket, then PTT off confirmed: gale-key unkeyed, and the
        tuner (when its port is open) reading forward under 1.00 W. (ok, detail)."""
        r = self.gk.unkey()
        self.rep("PASS" if isinstance(r, dict) and r.get("ok") else "FAIL", "abort", "unkey",
                 f"{why}: sent on gale-key's unkey socket" + ("" if isinstance(r, dict) else ": no answer"))
        c = self.confirmer
        if c is not None:
            c.done.wait(self.lim.abort_wait_s)
            if c.done.is_set() and isinstance(c.reply, dict) and c.reply.get("exit") == tw.GALE_KEY_EXIT_UNKEY:
                return False, f"gale-key reports exit {tw.GALE_KEY_EXIT_UNKEY}"
        ok, d = self._wait_unkeyed()
        if not ok:
            return False, d
        if self.tn.tuner is not None:
            deadline = self.clock() + self.lim.abort_wait_s
            while True:
                try:
                    fwd, _ = self.tn.power()
                except lt.TunerError as e:
                    return False, f"{d}; forward power not read ({e})"
                if fwd * 100 < lt.RF_ON_CW:
                    d += f"; forward {fwd:.2f} W"
                    break
                if self.clock() >= deadline:
                    return False, f"{d}; forward {fwd:.2f} W"
                self.sleep(0.1)
        self.keyed = False
        return True, d

    def _cut_and_report(self, name, why, confirmed=True):
        """The unkey, PTT off checked, and the verdict: exit 1 when confirmed (and confirmed is
        True), else exit 5."""
        self.rep("FAIL", "abort", name, why)
        ok, d = self._cut(why)
        self.keyed = False  # cut once; the verdict below carries what is known
        self._release_session()
        if ok and confirmed:
            self.rep("PASS", "abort", "PTT off", d)
            return EXIT_FAIL
        self.rep("FAIL", "abort", "PTT off", f"{d}. {tw.PTT_UNCONFIRMED}")
        return EXIT_PTT

    def _abort(self, name, why):
        """An abort under the carrier: the unkey first, always; PTT off confirmed is exit 1."""
        self.rec("abort", carrier=name, why=why)
        return self._cut_and_report(name, why)


class KeyedDuringReceive(Exception):
    pass


class ReadFailed(Exception):
    pass


def protocol(**kw):
    return Protocol(**kw).run()


# ---- command line ------------------------------------------------------------------------------------

def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conf", default=os.path.join(lt.REPO, "local", "tuner", "ldg-tuner.conf"),
                    help="the ldg-tuner configuration (docs/ldg-tuner.md section 6)")
    ap.add_argument("--channels", default=",".join(DEFAULT_CHANNELS),
                    help="two channel labels of the station's Step 0 service from its channel table (default %(default)s)")
    ap.add_argument("--core-api", default=tw.DEFAULT_CORE_API, help="the core's local API (default %(default)s)")
    ap.add_argument("--control-socket", default=DEFAULT_CONTROL_SOCKET,
                    help="gale-rx's control socket (default %(default)s)")
    ap.add_argument("--unkey-socket", default=tw.DEFAULT_UNKEY_SOCKET,
                    help="gale-key's unkey socket (default %(default)s)")
    ap.add_argument("--status-timeout", type=float, default=5.0,
                    help="seconds to wait for gale-key's status (default %(default)s)")
    ap.add_argument("--rsp2", action="store_true",
                    help="the RSP2 leg (off by default: the RSP2 is not connected to the 1708SDR)")
    return ap.parse_args(argv)


def main(argv=None, out=sys.stdout):
    o = parse_args(argv)
    chans = [c.strip() for c in o.channels.split(",") if c.strip()]
    if len(chans) != 2 or chans[0] == chans[1]:
        print("FAIL pre channels: two different channel labels", file=out)
        return EXIT_REFUSED
    if o.rsp2:
        print("FAIL pre RSP2: no RSP2 reader is wired here, and the RSP2 is not connected to the 1708SDR "
              "(Alex, 2026-12-03)", file=out)
        return EXIT_REFUSED
    try:
        conf = lt.load_conf(o.conf)
        rx = lt.rx_argv(conf)
    except (lt.TunerError, OSError, ValueError) as e:
        print(f"FAIL pre configuration: {e}", file=out)
        return EXIT_REFUSED
    try:
        import serial  # noqa: F401 - pyserial, for the tuner's line
    except ImportError:
        print("FAIL pre pyserial: python3-serial is not installed", file=out)
        return EXIT_REFUSED
    gk = tw.GaleKey(conf.get("gale-key-socket") or lt.DEFAULT_GALE_KEY_SOCKET, o.unkey_socket, o.status_timeout)
    probe = lt.KeyedProbe(conf.get("cat-port"), rx, gale_key_socket=gk.status_socket, ask=lambda: gk.status(1.0))
    rec_path = record_path(conf)
    stem = rec_path[:-len(".jsonl")]
    n = [0]

    def walk_fn(buf):
        n[0] += 1
        return rw.walk(conf, buf, ask=lambda: gk.status(o.status_timeout),
                       open_line=lambda: lt.SerialLine(conf["port"]), probe=probe,
                       raw_log=f"{stem}-walk{n[0]}-raw.log")

    tuner = TunerSide(lambda: lt.SerialLine(conf["port"]), probe)
    core = tw.CoreSteps(o.core_api)
    core.session = lambda: PrepSession(core)
    print("protocol: record " + os.path.basename(rec_path), file=out)
    return protocol(channels=chans, tuner=tuner, ctl=GaleRx(o.control_socket), core=core, gale_key=gk,
                    walk_fn=walk_fn, out=out, record=Record(rec_path))


if __name__ == "__main__":
    sys.exit(main())
