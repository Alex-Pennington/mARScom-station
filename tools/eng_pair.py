#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""eng_pair: issue #133 from saga (scripts/test-menu.sh e15): Har keys a 300-3000 Hz sweep into the dummy load and
an SDR records its leak.

First, read only and outside any take-over, Har is asked whether its radio table has an SDR of its own
(`eng_direct.py own-sdr`). When it has, one session does it all on Har: `eng_direct.py e15` in Har's take-over keys
the sweep through eng_gates and records it on Har's own SDR (one host, every gate as for any key), and Gangleri is
not touched. When it has not, both stations take part, each in the take-over (tools/eng_takeover.py enter), each
running its half of tools/eng_direct.py over its own ssh pipe:

  1. Har: `eng_direct.py e15-send` takes Har over, reads its dial's configured bench channel, and
     its clock, builds the sweep, checks every eng_gates gate, and says ready (nothing keyed).
  2. Gangleri: `eng_direct.py e15-record --label L ...` takes Gangleri over (its PTT port held clear), starts
     rsp2-record on the channel table's dial for L, and says recording after LEAD_S unkeyed.
  3. "go" to Har: it keys the sweep once through eng_gates.key (draws-send; the Pi holds its own gates) and says
     sent, with draws-send's tx line (the Pi's PTT times).
  4. That line to Gangleri: it records 5 s more, then iq_leak searches the capture round those times; report
     only. The capture is deleted after.

Cross-station coupling (`eng_pair.py --cross KEYER`, the menu's `e15 --cross har|gangleri`): the two-station path
above whatever the keying station has, with KEYER keying through `e15-send` and the other station recording through
`e15-record --keyer KEYER`. It measures how strongly one station's transmitter reaches the other station's SDR
(the scanner's input) through the dummy loads, either way round. No own-SDR question is asked.

e17 (`--payload`, the soak): ONE take-over per station for the whole run. Both stations enter once, at the start,
each running `eng_direct.py e17-hold` as the session (`eng_takeover.py enter --stdin --ceiling-s N`), and every
burst, every mode, both directions, every round, runs inside them: this tool writes each burst's half
(`e15-send ...` or `e15-record ...`, a fresh token each) as one line on that station's pipe, and the session
runs it with every per-burst gate and prints the same events, then {"event": "done", "code": N}. Both leave once,
at the end (the pipes close; the take-over's leave verifies the hand-back). A refusal, a lost handshake, a driver
fault, an unconfirmed unkey (exit 5), SIGINT or SIGTERM stops the run, and both stations still leave. The 60 min
ceiling is lifted for this held session only (Alex, 2026-12-19: "Lift it for e17"): N is the soak's own budget
(--count bursts or --seconds) plus a fixed cleanup margin, at most eng_takeover's CEILING_MAX_S.

Anything short of a "ready" or a "recording" closes the keyer's pipe before "go": it keys nothing and exits 2.
Each side's own lines are printed prefixed with the station. Exit: 5 when either side says PTT off not
confirmed; else Har's code when it is not 0; else Gangleri's. No line here carries a frequency or a call.
"""
import argparse
import json
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
import secrets

SSH = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30")
ENTER = "cd ~/greybeard-ale && sudo -n python3 -I tools/eng_takeover.py enter --stdin -- python3 -I tools/eng_direct.py "
ENTER_HELD = ("cd ~/greybeard-ale && sudo -n python3 -I tools/eng_takeover.py enter --stdin --ceiling-s {ceiling} -- "
              "python3 -I tools/eng_direct.py ")
HOLD = "e17-hold"
BURST_BUDGET_S = 900.0   # one burst's most, for the held session's ceiling (the ready wait, READY_S)
CLEANUP_S = 900.0        # the fixed margin past the soak's own budget: the last burst's end and the leave
CEILING_FLOOR_S, CEILING_MAX_S = 3600.0, 7 * 86400.0   # eng_takeover's CEILING_S and CEILING_MAX_S
LEAVE_S = 900.0          # a held session's wait for its own end and verified leave, before ssh is ended
OWN_SDR = "cd ~/greybeard-ale && python3 -I tools/eng_direct.py own-sdr"
KEYER, RECORDER = "har", "gangleri"
READY_S = 900.0   # the take-over's entry may wait for ale-catchup (eng_takeover WAIT_S 600 s)
OWN_S = 1800.0    # e15 on one station: the take-over's entry, the sweep's key and the capture, with room
SENT_MARGIN_S = 180.0
EXIT_REFUSED, EXIT_PTT = 2, 5


class Side:
    """One station's session: its ssh, its lines read on a thread and printed with the station's name."""

    def __init__(self, host, args, popen=subprocess.Popen, ssh=SSH, out=print, ceiling_s=None):
        self.host, self.out = host, out
        self.q = queue.Queue()
        enter = ENTER if ceiling_s is None else ENTER_HELD.format(ceiling=f"{ceiling_s:g}")
        # a held session has its own session id: a terminal's SIGINT reaches this tool, which leaves in order
        extra = {} if ceiling_s is None else {"start_new_session": True}
        self.p = popen([*ssh, host, enter + args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, bufsize=1, **extra)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for ln in self.p.stdout:
            self.out(f"{self.host}: {ln.rstrip()}")
            self.q.put(ln)
        self.q.put(None)

    def event(self, timeout):
        """The next JSON line that carries an "event", or None (EOF or timeout)."""
        while True:
            try:
                ln = self.q.get(timeout=timeout)
            except queue.Empty:
                return None
            if ln is None:
                return None
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            if isinstance(d, dict) and "event" in d:
                return d

    def send(self, line):
        try:
            self.p.stdin.write(line + "\n")
            self.p.stdin.flush()
        except (OSError, ValueError):
            pass

    def close(self):
        try:
            self.p.stdin.close()
        except (OSError, ValueError):
            pass

    def wait(self, timeout=None):
        self.close()
        try:
            return self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.p.terminate()
            return self.p.wait()


class HeldHalf:
    """One burst's half in a held session: the command line written at once; the events and the "done" code."""

    def __init__(self, side, line):
        self.side, self.done = side, None
        side.send(line)

    def event(self, timeout):
        d = self.side.event(timeout)
        if d is not None and d.get("event") == "done":
            self.done = d
        return d

    def send(self, line):
        self.side.send(line)

    def close(self):
        """No "go" and no result: the session's half ends its burst (a line that is not "go", not a result)."""
        self.side.send("abort")

    def wait(self, timeout=None):
        """The half's exit code: its "done" line's, EXIT_FAIL when the session ended without one."""
        end = None if timeout is None else time.monotonic() + timeout
        while self.done is None:
            d = self.event(None if end is None else max(0.0, end - time.monotonic()))
            if d is None:
                return EXIT_FAIL
        code = self.done.get("code")
        return code if isinstance(code, int) and not isinstance(code, bool) else EXIT_FAIL


class Held:
    """Both stations' held sessions: entered once, left once."""

    def __init__(self, sides):
        self.sides = sides

    @classmethod
    def open(cls, ceiling_s, side=Side, popen=subprocess.Popen, out=lambda *a: None):
        """Both stations enter at once; each says "held" when its take-over is made. None (both left again) when
        either does not."""
        sides = {}
        try:
            for st in STATIONS:
                sides[st] = side(st, HOLD, popen=popen, out=out, ceiling_s=ceiling_s)
            ok = True
            for st in STATIONS:
                ev = sides[st].event(READY_S)
                ok = ok and bool(ev) and ev.get("event") == "held"
        except BaseException:
            cls(sides).leave()
            raise
        if not ok:
            cls(sides).leave()
            return None
        return cls(sides)

    def half(self, station, args):
        return HeldHalf(self.sides[station], args)

    def leave(self, timeout=LEAVE_S):
        """Close every pipe (the session ends, the guard leaves, the take-over verifies); each one's exit code."""
        for s in self.sides.values():
            s.close()
        return [s.wait(timeout) for s in self.sides.values()]


def held_ceiling(count, seconds, per_round):
    """The held session's ceiling: the soak's own budget plus the fixed cleanup margin, in eng_takeover's range."""
    if seconds:
        budget = seconds + BURST_BUDGET_S
    else:
        budget = count * per_round * BURST_BUDGET_S
    return min(CEILING_MAX_S, max(CEILING_FLOOR_S, budget + CLEANUP_S))


STATIONS = ("har", "gangleri")
EXIT_FAIL = 1


def other(station):
    return STATIONS[1 - STATIONS.index(station)]


def record_args(ready, keyer=KEYER):
    """The recording station's e15-record command line from the keyer's ready line. Every number goes as
    --opt=value: a small negative offset formats as -1.08e-07, which argparse takes for an option flag when it
    stands alone. Har keying: the line it has always been; another keyer is named with --keyer."""
    nums = [("--seconds", ready["seconds"]), ("--f0", ready["f0"]),
            ("--f1", ready["f1"])]
    if isinstance(ready.get("clock_s"), (int, float)):
        nums.append(("--har-clock-s" if keyer == KEYER else "--keyer-clock-s", ready["clock_s"]))
    head = [f"e15-record --label {shlex.quote(str(ready['label']))}"]
    if keyer != KEYER:
        head.append(f"--keyer {shlex.quote(keyer)}")
    return " ".join([*head, *(f"{k}={float(v):g}" for k, v in nums)])


def own_sdr(host, run=subprocess.run, ssh=SSH):
    """True or False: the host's radio table has a receive-only ale-scan row (eng_direct.py own-sdr over ssh, read
    only, no take-over); None when it cannot be asked."""
    try:
        p = run([*ssh, host, OWN_SDR], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for ln in reversed((p.stdout or "").splitlines()) if p.returncode == 0 else ():
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("own_sdr"), bool):
            return d["own_sdr"]
    return None


def run(popen=subprocess.Popen, out=print, side=Side, ask=own_sdr, keyer=KEYER, cross=False, payload=None, deadline=None, results=None, token=None, held=None):
    """#133: KEYER keys the sweep. Without cross, on its own SDR when it has one (one host), else the other station
    records. With cross, always the other station records (cross-station coupling)."""
    name, rname = keyer.capitalize(), other(keyer).capitalize()
    if not cross:
        own = ask(keyer)
        if own is None:
            out(f"e15: {name} could not be asked whether it has an SDR of its own: nothing was run")
            return EXIT_REFUSED
        if own:
            one = side(keyer, "e15", popen=popen, out=out)
            rc = one.wait(OWN_S)
            out(f"e15: {name} keyed and recorded on its own SDR: exit {rc}")
            return rc
    suffix = ""
    if payload:
        import re
        if not cross or not re.fullmatch("[CD]?[0-9]{1,5}[A-Z]{1,2}",payload):
            return EXIT_REFUSED
        token = token or secrets.token_hex(8)
        if not re.fullmatch("[a-f0-9]{16}",token):
            return EXIT_REFUSED
        suffix = f" --payload {payload} --token {token}"
    def start(station, args):
        return held.half(station, args) if held else side(station, args, popen=popen, out=out)
    key = start(keyer, "e15-send"+suffix)
    ready = key.event(READY_S)
    if not ready or ready.get("event") != "ready":
        rc = key.wait(60)
        out(f"e15: {name} is not ready ({(ready or {}).get('why') or 'no answer'}): nothing was keyed")
        return rc if rc == EXIT_PTT else EXIT_REFUSED
    args = record_args(ready, keyer)+suffix
    rec_side = start(other(keyer), args)
    rec = rec_side.event(READY_S)
    if not rec or rec.get("event") != "recording":
        key.close()  # no "go": the keyer keys nothing
        rc_k, rc_r = key.wait(120), rec_side.wait(120)
        out(f"e15: {rname} is not recording: {name} keyed nothing")
        return EXIT_PTT if EXIT_PTT in (rc_k, rc_r) else EXIT_REFUSED
    if deadline is not None and time.monotonic()+float(ready["seconds"]) > deadline:
        key.close()
        rc_k, rc_r = key.wait(120), rec_side.wait(120)
        return EXIT_PTT if EXIT_PTT in (rc_k,rc_r) else EXIT_REFUSED
    key.send("go")
    sent = key.event(float(ready["seconds"]) + SENT_MARGIN_S)
    rec_side.send(json.dumps(sent or {"code": None, "why": f"{name} gave no result"}))
    if payload:
        result = rec_side.event(float(ready["seconds"])+600) or {}
        if result.get("event")=="decoded" and type(result.get("exact")) is bool:
            results.append(result["exact"])
    rc_r = rec_side.wait(float(ready["seconds"]) + 600)
    rc_k = key.wait(120)
    out(f"e15: {name} exit {rc_k}, {rname} exit {rc_r}")
    if EXIT_PTT in (rc_k, rc_r):
        return EXIT_PTT
    if payload and (not sent or sent.get("event")!="sent" or sent.get("code")!=0 or not results):
        return rc_k or rc_r or EXIT_REFUSED
    return rc_k if rc_k else rc_r


def soak(modes, count, seconds, keyers, ask=own_sdr, invoke=run, emit=print, hold=None):
    """The e17 soak in two held take-overs: entered once, every burst inside them, left once, whatever ends it."""
    import re
    if not modes or not all(re.fullmatch("[CD]?[0-9]{1,5}[A-Z]{1,2}",m) for m in modes):
        return EXIT_REFUSED
    if not (1 <= (count if count is not None else seconds) <= 86400):
        return EXIT_REFUSED
    if any(ask(other(k)) is not True for k in keyers):
        emit("REFUSED: receiving station needs its own SDR")
        return EXIT_REFUSED
    deadline = time.monotonic()+seconds if seconds else None
    ceiling = held_ceiling(count, seconds, len(modes)*len(keyers))
    caught = []
    on_main = threading.current_thread() is threading.main_thread()

    def catch(sig, frame):
        caught.append(sig)
        raise KeyboardInterrupt

    def ignore(sig, frame):
        caught.append(sig)
    old = {sg: signal.signal(sg, catch) for sg in (signal.SIGINT, signal.SIGTERM)} if on_main else {}
    held, rc, lefts = None, EXIT_REFUSED, []
    try:
        held = (hold or Held.open)(ceiling)
        if held is None:
            emit("REFUSED: a station did not enter the take-over; both left")
        else:
            rc = bursts(held, modes, count, deadline, keyers, invoke, emit)
    except KeyboardInterrupt:
        rc = 128 + (caught[-1] if caught else signal.SIGINT)
    finally:
        for sg in old:
            signal.signal(sg, ignore)   # the leave is not interrupted
        if held is not None:
            lefts = held.leave()
        for sg, h in old.items():
            signal.signal(sg, h)
    if EXIT_PTT in (rc, *lefts):
        return EXIT_PTT
    return rc or next((c for c in lefts if c), 0)


def bursts(held, modes, count, deadline, keyers, invoke, emit):
    failed = False
    n = 0
    while count is None or n < count:
        for mode in modes:
            for k in keyers:
                if deadline and time.monotonic()>=deadline:
                    return int(failed) if n else EXIT_REFUSED
                results = []
                token = secrets.token_hex(8)
                rc = invoke(token=token,keyer=k,cross=True,payload=mode,deadline=deadline,results=results,
                            out=lambda *a: None, held=held)
                exact = results[0] if results and not rc else None
                emit(json.dumps(dict(burst=token,mode=mode,direction=k+"->"+other(k),exact=exact,exit=rc)))
                if rc or exact is None:
                    return rc or EXIT_REFUSED
                failed |= not exact
        n += 1
    return int(failed)


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="eng_pair.py", description=__doc__.split("\n")[0])
    ap.add_argument("--cross", choices=STATIONS, metavar="KEYER",
                    help="cross-station coupling: KEYER keys, the other station's SDR records")
    ap.add_argument("--payload", nargs="+")
    duration = ap.add_mutually_exclusive_group()
    duration.add_argument("--count", type=int)
    duration.add_argument("--seconds", type=int)
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    if a.payload:
        if a.count is None and a.seconds is None:
            return EXIT_REFUSED
        return soak(a.payload,a.count,a.seconds,[a.cross] if a.cross else STATIONS)
    if a.count is not None or a.seconds is not None:
        return EXIT_REFUSED
    if a.cross:
        return run(keyer=a.cross, cross=True)
    return run()


if __name__ == "__main__":
    sys.exit(main())
