#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ldg-tuner-walk: the read-only LDG AT-200PC walk on a station. One command, five steps, then it ends.

  python3 -I tools/ldg_tuner_walk.py [--conf FILE] [--status-timeout S] [--raw-log FILE]

  preflight  the configuration (tools/ldg_tuner.py load_conf), the tuner port's identity
             (check_tuner_port: a /dev/serial/by-id link, or a /dev/serial/by-path link for an
             adapter with no USB serial; never the SCU-17), and that nothing holds
             the port: no ldg-tuner daemon answers its control socket, no process has the tty open,
             no lock on it. Opens nothing.
  step 1     gale-key's {"cmd": "status"} on its socket says "keyed": false. Keyed, or no readable
             status: FAIL, and the walk stops before the tuner's port is opened.
  step 2     the tuner to its safe state: 59 (auto tune off), 64 (live updates off), then 10
             (ANT1, the dummy load) under ldg_tuner's rule 2 check (60 reads no forward power,
             and the keyed probe says unkeyed, immediately before it). PASS only when the tuner
             answers with an antenna reply (4) saying port 1 (parameter 0, manual p. 17); anything
             else FAILs and the walk stops. Then 57 (relays to bypass), under the same rule 2 check.
  step 3     41: the tuner's firmware version.
  step 4     60, 61, 62: forward, reflected, SWR. With no carrier both powers read idle (below
             ldg_tuner.RF_ON_CW, 1.00 W).
  step 5     gale-key's status again: still "keyed": false. Runs whenever step 1 passed.

Each step prints PASS, FAIL or SKIP. Exit 0: every step passed. 1: a step failed. 2: the preflight
refused, and nothing was opened or asked. Command and reply numbers are decimal, as the manual lists
them (ldg_tuner.OPS, REPLY).

The raw log: every byte the walk sends and every byte it receives in steps 2 to 4, in hex, with the
milliseconds from the last wake (the RTS rising edge) to the moment the driver wrote or read them
(the read time, not the arrival time: pyserial gives none), goes to --raw-log FILE,
or by default to ldg-tuner-walk-raw-<UTC>.log beside the configuration's log. Bytes the driver drops
before a command (its input reset) are read and logged first, marked "drop". Each FAIL line in
steps 2 to 4 ends with that step's received bytes in hex. The parameters of a frequency reply (7)
are masked as "xx" in both, so neither carries a frequency.

The tuner's ports on the station: ANT1 is the dummy load, ANT2 the on-air antenna. The walk selects
ANT1 and never sends ant2 (11); WALK_OPS does not hold it.

What this walk never does, by construction rather than by flag: no tune, no carrier, no PTT, no key,
no ANT2.
  * Every byte to the tuner goes through ldg_tuner.Tuner._send (its one encoding and its allow-list),
    on a line wrapped in WalkLine, which refuses any frame whose command is not in WALK_OPS.
  * The TX gate is TxGate(False), fixed here: the configuration's tx-unlocked is not read.
  * The only request to gale-key is ldg_tuner.gale_key_status, which sends {"cmd": "status"}.
  * The SCU-17 (the radio's CAT and PTT ports) is never opened: check_tuner_port refuses it, and the
    keyed probe reads /proc and sysfs only.
tests/test_ldg_tuner_walk.py fails if any of that changes.

Nothing here prints the port's path (it carries the adapter's serial), a frequency or a call.
"""
import argparse
import os
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ldg_tuner as lt  # noqa: E402

OPS = lt.OPS
# Every command the walk may send, by name. Nothing outside this set reaches the tuner's line.
WALK_OP_NAMES = ("auto_off", "live_off", "ant1", "bypass", "version", "fwd", "ref", "swr")
WALK_OPS = frozenset(OPS[n] for n in WALK_OP_NAMES)
# The frequency reply's type (manual p. 17, "Tuned frequency, Response code 07"; ldg_tuner.REPLY), by
# number: the raw log masks its two parameters.
FREQ_REPLY = 7
STATUS_TIMEOUT_S = 5.0  # gale-key's status asks the core for EMCON: give it longer than the daemon's 1 s

EXIT_OK, EXIT_FAIL, EXIT_PREFLIGHT = 0, 1, 2


class WalkRefused(lt.TunerError):
    code = "refused-walk"


class RawLog:
    """Every byte on the tuner's line during steps 2 to 4: (step, ms since the last wake, kind, hex).
    kind: "wake" (RTS rising edge), "tx" (a frame sent), "rx" (bytes read), "drop" (bytes the driver
    would have thrown away at an input reset, read and logged before it). The received bytes are one
    stream: the two parameter bytes after A5 07 (a frequency reply) are kept as "xx", however the
    reads split the frame."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.records = []
        self.step = None
        self._wake_at = None
        self._prev = None  # the last byte received
        self._hide = 0  # received bytes still to mask

    def begin(self, step):
        self.step = step

    def _tokens(self, data, received):
        out = []
        for b in data:
            if received and self._hide:
                out.append("xx")
                self._hide -= 1
            else:
                out.append(f"{b:02x}")
                if received and self._prev == lt.SYNC and b == FREQ_REPLY:
                    self._hide = 2
            if received:
                self._prev = b
        return out

    def add(self, kind, data=b""):
        now = self.clock()
        if kind == "wake":
            self._wake_at = now
        ms = None if self._wake_at is None else (now - self._wake_at) * 1000
        self.records.append((self.step, ms, kind, self._tokens(bytes(data), kind in ("rx", "drop"))))

    def received(self, step):
        """Every byte read in step, in order (rx and drop), as hex tokens."""
        return [t for s, _, k, toks in self.records if s == step and k in ("rx", "drop") for t in toks]

    def summary(self, step, cap=48):
        toks = self.received(step)
        if not toks:
            return "rx: nothing"
        more = f" ... ({len(toks)} bytes)" if len(toks) > cap else ""
        return f"rx {len(toks)} bytes: {' '.join(toks[:cap])}{more}"

    def lines(self):
        for s, ms, k, toks in self.records:
            at = "        -" if ms is None else f"{ms:9.3f}"
            yield f"step {s} {at} ms {k:<4} {' '.join(toks)}".rstrip()


class WalkLine:
    """The tuner's line, refusing every frame whose command is not in WALK_OPS. A second gate
    behind ldg_tuner's allow-list; it encodes nothing itself. Every byte through it goes to raw."""

    def __init__(self, line, raw=None):
        self._line = line
        self.raw = raw or RawLog()

    def set_rts(self, level):
        self._line.set_rts(level)
        if level:
            self.raw.add("wake")

    def write(self, data):
        data = bytes(data)
        if len(data) != lt.FRAME_LEN or data[0] != lt.SYNC or data[1] not in WALK_OPS:
            raise WalkRefused("the walk sends only " + ", ".join(WALK_OP_NAMES))
        n = self._line.write(data)
        self.raw.add("tx", data)
        return n

    def read(self, n, timeout):
        data = self._line.read(n, timeout)
        if data:
            self.raw.add("rx", data)
        return data

    def reset_input(self):
        # Read what is waiting first, so the raw log shows what the reset throws away.
        data = self._line.read(4096, 0)
        if data:
            self.raw.add("drop", data)
        self._line.reset_input()

    def close(self):
        self._line.close()


# ---- preflight: who holds the tuner's port ---------------------------------------------------------

def daemon_answers(path):
    """True when something accepts a connection on the ldg-tuner daemon's control socket."""
    if not path or not os.path.exists(path):
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def port_holders(tty, proc="/proc"):
    """(holders, unreadable) for the tty /dev/<name>. holders: [(pid, comm)] of every process whose
    open descriptors, or whose lock in /proc/locks, name it. unreadable: processes whose
    descriptors could not be listed (another user's). Reads /proc only; opens nothing on the tty."""
    holders, unreadable = {}, 0
    try:
        st = os.stat(tty)
        inode = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    except OSError:
        inode = None
    try:
        pids = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        return [], 1
    own = os.getpid()
    for n in pids:
        if int(n) == own:
            continue
        fd_dir = os.path.join(proc, n, "fd")
        try:
            fds = os.listdir(fd_dir)
        except FileNotFoundError:
            continue
        except OSError:
            unreadable += 1
            continue
        for fd in fds:
            try:
                if os.readlink(os.path.join(fd_dir, fd)) == tty:
                    holders[int(n)] = _comm(proc, n)
                    break
            except OSError:
                continue
    if inode is not None:
        try:
            with open(os.path.join(proc, "locks"), encoding="ascii") as f:
                for ln in f:
                    tok = ln.split()
                    for i, t in enumerate(tok):
                        parts = t.split(":")
                        if len(parts) == 3 and i > 0:
                            try:
                                if (int(parts[0], 16), int(parts[1], 16), int(parts[2])) == inode:
                                    pid = int(tok[i - 1])
                                    holders.setdefault(pid, _comm(proc, str(pid)))
                            except ValueError:
                                pass
        except (OSError, UnicodeDecodeError):
            unreadable += 1
    return sorted(holders.items()), unreadable


def _comm(proc, n):
    try:
        with open(os.path.join(proc, n, "comm"), encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return "?"


# ---- the walk ----------------------------------------------------------------------------------------

class Report:
    def __init__(self, out):
        self.out = out
        self.results = []

    def __call__(self, verdict, step, what, detail):
        self.results.append((step, verdict))
        print(f"{verdict:<4} {step} {what}: {detail}", file=self.out, flush=True)

    def failed(self):
        return any(v == "FAIL" for _, v in self.results)


def unkeyed(ask, rep, step, what):
    """A step that asks gale-key's status: PASS only on "keyed": false."""
    st = ask()
    if not isinstance(st, dict):
        rep("FAIL", step, what, "gale-key's status could not be read (no answer, or not one JSON object)")
        return False
    if st.get("keyed") is False:
        rep("PASS", step, what, 'gale-key says "keyed": false')
        return True
    rep("FAIL", step, what, "gale-key says it is keyed" if st.get("keyed") is True
        else 'gale-key\'s status does not say "keyed": false')
    return False


def preflight(conf, rep, *, port_check, holders_of, daemon_up):
    """None when the walk may proceed; else the refusal already printed."""
    if daemon_up(conf.get("socket")):
        rep("FAIL", "pre", "port free", "an ldg-tuner daemon answers its control socket and holds the "
            "tuner's port; the walk does not fight it for the port. Stop the daemon, then run the walk")
        return False
    try:
        port_check(conf)
    except lt.TunerError as e:
        rep("FAIL", "pre", "tuner port", str(e))
        return False
    held, unreadable = holders_of(os.path.realpath(conf["port"]))
    if held:
        who = ", ".join(f"{comm} (pid {pid})" for pid, comm in held)
        rep("FAIL", "pre", "port free", f"the tuner's port is held by {who}; the walk does not fight it "
            "for the port. Stop that holder, or go through it")
        return False
    note = f"; {unreadable} processes not readable (another user's), the open's exclusive lock covers them" \
        if unreadable else ""
    rep("PASS", "pre", "port free", "the configured tuner adapter, not held by any process" + note)
    return True


def raw_log_path(conf, now=None):
    """The default raw log: ldg-tuner-walk-raw-<UTC>.log beside the configuration's log. None when
    the configuration names no log."""
    if not conf.get("log"):
        return None
    now = now or time.gmtime()
    return os.path.join(os.path.dirname(conf["log"]), time.strftime("ldg-tuner-walk-raw-%Y%m%dT%H%M%SZ.log", now))


def write_raw_log(path, raw, out):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("# ldg-tuner-walk raw log: step, ms from the last wake (RTS rising edge) to the write "
                    "or read, kind, bytes in hex\n")
            for ln in raw.lines():
                f.write(ln + "\n")
    except OSError as e:
        print(f"walk: the raw log was not written: {type(e).__name__}", file=out)
        return
    print(f"walk: raw log {path}", file=out)


def walk(conf, out=sys.stdout, *, ask, open_line, probe, port_check=None, holders_of=None,
         daemon_up=daemon_answers, timing=None, raw_log=None):
    """The five steps. Returns the exit code. open_line() returns the tuner's raw line. raw_log: the
    raw log's path (default raw_log_path(conf)); it is written when the tuner's port was opened."""
    rep = Report(out)
    raw = RawLog()
    port_check = port_check or (lambda c: lt.check_tuner_port(c.get("port"), c.get("usb-vendor"),
                                                              c.get("usb-product"), c.get("usb-serial")))
    holders_of = holders_of or port_holders
    if not preflight(conf, rep, port_check=port_check, holders_of=holders_of, daemon_up=daemon_up):
        print("walk: preflight refused; nothing was opened and gale-key was not asked", file=out)
        return EXIT_PREFLIGHT

    if not unkeyed(ask, rep, "1", "radio unkeyed"):
        print("walk: FAIL; stopped before the tuner's port was opened", file=out)
        return EXIT_FAIL

    line = tuner = None
    try:
        try:
            line = WalkLine(open_line(), raw)
        except lt.TunerError as e:
            rep("FAIL", "2", "tuner safe state", f"the tuner's port did not open: {e}")
            rep("SKIP", "3", "firmware version", "the port did not open")
            rep("SKIP", "4", "SWR idle", "the port did not open")
        if line is not None:
            tuner = lt.Tuner(line, probe, lt.TxGate(False), timing or lt.Timing())
            ok = _step(rep, "2", "tuner safe state", lambda: _safe_state(tuner), raw)
            ok = ok and _step(rep, "3", "firmware version", lambda: _version(tuner), raw)
            ok = ok and _step(rep, "4", "SWR idle", lambda: _meters(tuner), raw)
            done = {s for s, _ in rep.results}
            for n, what in (("3", "firmware version"), ("4", "SWR idle")):
                if n not in done:
                    rep("SKIP", n, what, "an earlier step failed")
    finally:
        if tuner is not None:
            tuner.close()
        elif line is not None:
            line.close()
        if line is not None:
            path = raw_log or raw_log_path(conf)
            if path:
                write_raw_log(path, raw, out)
    unkeyed(ask, rep, "5", "radio still unkeyed")
    code = EXIT_FAIL if rep.failed() else EXIT_OK
    print(f"walk: {'PASS' if code == EXIT_OK else 'FAIL'}; the tuner's port is closed. "
          "No tune, carrier or key was sent.", file=out)
    return code


def _step(rep, n, what, fn, raw):
    """One tuner step. A FAIL line ends with the bytes received in the step, in hex."""
    raw.begin(n)
    try:
        detail = fn()
    except lt.TunerError as e:
        rep("FAIL", n, what, f"{e} ({e.code}); {raw.summary(n)}")
        return False
    if isinstance(detail, tuple):  # (passed, detail)
        rep("PASS" if detail[0] else "FAIL", n, what, detail[1] if detail[0] else f"{detail[1]}; {raw.summary(n)}")
        return detail[0]
    rep("PASS", n, what, detail)
    return True


def _safe_state(t):
    """59 and 64 through the driver's one write, the quiet window read as at its start, then 10
    (ANT1, the dummy load) under rule 2, confirmed by the tuner's antenna reply (4, parameter 0 for
    port 1, manual p. 17), then 57 under rule 2. No antenna reply saying port 1: FAIL, and 57 is not
    sent. An antenna reply with any other parameter is malformed (ldg_tuner.parse_reply): FAIL.
    Whether the tuner acknowledges a set at all is UNVERIFIED (docs/ldg-tuner.md 9)."""
    t._send(OPS["auto_off"])
    t._send(OPS["live_off"])
    t._collect(t.t.quiet)
    t._send(OPS["ant1"])  # a relay command: _send runs rule 2's checks immediately before it
    ports = [lt.ANTENNA_PORT[p1] for typ, p1, _ in t._collect(t.t.quiet) if typ == lt.REPLY["antenna"]]
    if not ports:
        return False, ("sent ANT1 (10) after rule 2's checks passed; the tuner sent no antenna reply "
                       "(4), so ANT1 (the dummy load) is not confirmed. Stopped")
    if any(p != 1 for p in ports):
        return False, (f"sent ANT1 (10); the tuner reports antenna {ports[-1]}, not 1, so ANT1 "
                       "(the dummy load) is not confirmed. Stopped")
    t.bypass()
    return True, ("sent auto tune off (59), live updates off (64); ANT1 (10) confirmed by the "
                  "tuner's antenna reply (port 1); bypass (57) after rule 2's checks passed. 59, "
                  "64 and 57 are not acknowledged by the protocol (UNVERIFIED)")


def _version(t):
    v = t.version()
    return f"version reply {v[0]} {v[1]} (raw p1 p2)"


def _meters(t):
    m = t.poll()
    idle = m["fwd_w"] * 100 < lt.RF_ON_CW and m["ref_w"] * 100 < lt.RF_ON_CW
    detail = (f"forward {m['fwd_w']:.2f} W, reflected {m['ref_w']:.2f} W, SWR raw {m['swr_raw'][0]} "
              f"{m['swr_raw'][1]} (formula UNVERIFIED)")
    return (True, detail + ": idle") if idle else \
        (False, detail + ": not idle, the tuner reads RF while gale-key says unkeyed")


# ---- command line --------------------------------------------------------------------------------

def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conf", default=os.path.join(lt.REPO, "local", "tuner", "ldg-tuner.conf"),
                    help="the ldg-tuner configuration (docs/ldg-tuner.md section 6)")
    ap.add_argument("--status-timeout", type=float, default=STATUS_TIMEOUT_S,
                    help="seconds to wait for gale-key's status (default %(default)s)")
    ap.add_argument("--raw-log", default=None,
                    help="the raw byte log (default: ldg-tuner-walk-raw-<UTC>.log beside the configuration's log)")
    ap.add_argument("--take-over", action="store_true",
                    help="inside the engineering take-over (tools/eng_takeover.py): gale-key is stopped, so steps 1 "
                         "and 5 and the keyed probe read the guard's held PTT port (eng_direct.DirectGaleKey)")
    return ap.parse_args(argv)


def main(argv=None, out=sys.stdout):
    o = parse_args(argv)
    try:
        conf = lt.load_conf(o.conf)
        rx = lt.rx_argv(conf)
    except (lt.TunerError, OSError, ValueError) as e:
        print(f"FAIL pre configuration: {e}", file=out)
        print("walk: preflight refused; nothing was opened and gale-key was not asked", file=out)
        return EXIT_PREFLIGHT
    sock = conf.get("gale-key-socket") or lt.DEFAULT_GALE_KEY_SOCKET

    def ask():
        return lt.gale_key_status(sock, o.status_timeout)

    if o.take_over:
        import eng_direct
        try:
            _s, gk = eng_direct.walk_session()
        except eng_direct.Refused as e:
            print(f"FAIL pre take-over: {e}", file=out)
            print("walk: preflight refused; nothing was opened and gale-key was not asked", file=out)
            return EXIT_PREFLIGHT

        def ask():  # noqa: F811 - the take-over's answer in place of gale-key's
            return gk.status()

    try:
        import serial  # noqa: F401 - pyserial, for SerialLine; checked before anything is asked
    except ImportError:
        print("FAIL pre pyserial: python3-serial is not installed", file=out)
        print("walk: preflight refused; nothing was opened and gale-key was not asked", file=out)
        return EXIT_PREFLIGHT
    probe = lt.KeyedProbe(conf.get("cat-port"), rx, gale_key_socket=sock, ask=ask)
    return walk(conf, out, ask=ask, open_line=lambda: lt.SerialLine(conf["port"]), probe=probe,
                raw_log=o.raw_log)


if __name__ == "__main__":
    sys.exit(main())
