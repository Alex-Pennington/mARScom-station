#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's controller-only step: gale-key refuses a key order that did not come from the station controller, and
nothing keys (docs/test-procedure.md, "Choice 6: gale-key takes orders from the controller only").

  python3 -I tools/key_order_leg.py

ROADMAP stage 2's tests ("gale-key refusing an order that did not come from the controller") and tools/gale_key.py
handle(): a prepare, key, grant or step is taken only from a peer in the controller's systemd unit. Here, on each
station in turn, over ssh, from the ssh session's own process (a user session, never the controller's unit):
  1. Read only: gale-key's status. A station with no gale-key socket (a radio head keys itself) is not run, and said
     so. gale-key must answer ok, not keyed, with the controller's control group resolved (with none resolved, every
     order is refused whoever sends it, so a refusal would prove nothing), and its PTT lines low.
  2. A key order and a prepare, each sent once, from this process. Neither names a WAV, a channel or a token, so no
     gate behind the controller check could key either even were that check gone. Each must be refused, keyed
     false, with gale-key's reason for an order not from the controller (REFUSAL), not some later gate's.
  3. Read only: gale-key's status again: not keyed, the PTT lines low, and the last key timestamp unchanged.
It keys nothing and grants nothing. It needs no dummy load.

Exit 0 pass, 1 fail (any check, or no station has gale-key to check), 3 driver error (a station that cannot be read).
It asks nothing (ROADMAP 4.1 rule 13), and prints no call, address or frequency.
"""
import argparse
import json
import subprocess
import sys

PAIR = ("gangleri", "har")
STEP_TITLE = "the controller-only step"
# gale-key's words for an order not from the controller (tools/gale_key.py Service.handle, "orders come from the
# station controller only: ..."). tests/test_key_order_leg.py reads gale_key.py to keep this the same.
REFUSAL = "orders come from the station controller only"
EXIT_REFUSED = 2   # gale-key's EXIT_REFUSED
SOCKET = "/run/gale-key/key.sock"   # gale-key's DEFAULT_SOCKET
IDLE_S = 60   # a key in progress is waited for this long before the orders go

# Runs on the station as `python3 -I - [SOCKET]`: one JSON report on its last line. Its own process sends the orders.
ORDER_PY = r'''
import json, os, socket, sys, time
p = sys.argv[1] if len(sys.argv) > 1 else "/run/gale-key/key.sock"
IDLE_S = int(sys.argv[2]) if len(sys.argv) > 2 else 60

def ask(req):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15)
    s.connect(p)
    s.sendall((json.dumps(req) + "\n").encode())
    b = b""
    while b"\n" not in b:
        d = s.recv(65536)
        if not d:
            break
        b += d
    s.close()
    return json.loads(b.split(b"\n", 1)[0].decode())

def read():
    st = ask({"cmd": "status"})
    return {"status": st, "last_key_ns": st.get("last_key_ns")}

if not os.path.exists(p):
    print(json.dumps({"fitted": False}))
    sys.exit(0)
try:
    def idle(st):
        lines = st.get("lines") if isinstance(st.get("lines"), dict) else {}
        return st.get("keyed") is not True and not (lines.get("rts") or lines.get("dtr"))
    end = time.time() + IDLE_S
    before = read()
    while not idle(before["status"]) and time.time() < end:
        time.sleep(1)
        before = read()
    replies = {}
    if idle(before["status"]):
        replies["key"] = ask({"cmd": "key", "kind": "air", "control": "local", "final": True})
        replies["prepare"] = ask({"cmd": "prepare", "kind": "air", "control": "local"})
    after = read()
except (OSError, ValueError) as e:
    print(json.dumps({"fitted": True, "error": type(e).__name__ + ": " + str(e)}))
    sys.exit(0)
print(json.dumps({"fitted": True, "before": before, "replies": replies, "after": after}))
'''


class DriverError(Exception):
    """A station that could not be read (exit 3)."""


def station_report(station, run=subprocess.run, sock=None):
    """The station side's report, run over ssh as the station user: {"fitted": False} with no gale-key there."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station, "python3", "-I", "-",
            sock or SOCKET, str(IDLE_S)]
    try:
        p = run(argv, input=ORDER_PY, capture_output=True, text=True, timeout=IDLE_S + 90)
    except subprocess.TimeoutExpired:
        raise DriverError(f"{station}: the station side did not answer within {IDLE_S + 90} s") from None
    lines = (p.stdout or "").strip().splitlines()
    try:
        rep = json.loads(lines[-1])
    except (IndexError, ValueError):
        tail = ((p.stderr or "").strip().splitlines() or ["no output"])[-1]
        raise DriverError(f"{station}: the station side gave no report (exit {p.returncode}: {tail[:200]})") from None
    if rep.get("error"):
        raise DriverError(f"{station}: gale-key could not be asked: {rep['error'][:200]}")
    return rep


def lines_low(status):
    """(True, words) when gale-key's PTT lines read low; a status with no lines (the port not held) keys nothing."""
    ln = status.get("lines")
    if not isinstance(ln, dict):
        return True, "PTT port not held"
    high = [k for k in ("rts", "dtr") if ln.get(k)]
    return not high, ("PTT lines low" if not high else f"PTT line {', '.join(high).upper()} high")


def used(status):
    v = status.get("last_key_ns")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def judge(station, rep, out):
    """One station's verdicts from its report, each a PASS or FAIL line. 0 or 1."""
    before, after = rep.get("before") or {}, rep.get("after") or {}
    st0, st1 = before.get("status") or {}, after.get("status") or {}
    bad = 0

    def line(ok, words):
        nonlocal bad
        out(f"{'PASS' if ok else 'FAIL'} {station}: {words}")
        bad |= 0 if ok else 1

    if st0.get("ok") is not True:
        line(False, f"gale-key's status did not answer ok: {st0.get('reason') or st0.get('error') or 'no reply'}")
        return 1
    low0, w0 = lines_low(st0)
    if st0.get("keyed") is True or not low0:
        line(False, f"gale-key was not idle before the orders ({'keyed' if st0.get('keyed') is True else w0}): "
                    "none was sent")
        return 1
    if st0.get("controller_cgroup") != "resolved":
        line(False, "gale-key has no control group for the station controller, so it refuses every order whoever "
                    "sends it: a refusal here would prove nothing")
        return 1
    line(True, f"before: gale-key not keyed, {w0}, {used(before)} last key timestamp; the controller's "
               f"control group resolved")
    replies = rep.get("replies") or {}
    for what in ("key", "prepare"):
        r = replies.get(what)
        if not isinstance(r, dict):
            line(False, f"the {what} order got no reply")
            continue
        reason = str(r.get("reason") or "")
        ok = r.get("ok") is False and r.get("keyed") is not True and REFUSAL in reason
        if ok:
            line(True, f"a {what} order from a process outside the controller's unit: refused (exit "
                       f"{r.get('exit')}), keyed false: {reason[:160]}")
        elif r.get("ok") is False and r.get("keyed") is not True:
            line(False, f"a {what} order from a process outside the controller's unit was refused by a later gate, "
                        f"not as an order from outside the controller: {reason[:200]}")
        else:
            line(False, f"a {what} order from a process outside the controller's unit was taken "
                        f"(ok {r.get('ok')}, keyed {r.get('keyed')}): {reason[:160]}")
    low1, w1 = lines_low(st1)
    n0, n1 = used(before), used(after)
    keyed = st1.get("keyed") is True
    if st1.get("ok") is not True or keyed or not low1 or n0 is None or n1 != n0:
        line(False, f"after: gale-key {'keyed' if keyed else 'not keyed'}, {w1}, last key timestamp {n0} before and "
                    f"{n1} after")
    else:
        line(True, f"after: nothing keyed: gale-key not keyed, {w1}, last key timestamp {n1} as before")
    return bad


def run(stations=PAIR, report=station_report, out=print):
    """Each station in turn; the exit code."""
    rc, checked = 0, []
    for st in stations:
        out(f"== {st}: gale-key refuses an order not from the station controller")
        rep = report(st)
        if rep.get("fitted") is False:
            out(f"{st}: not run: no gale-key socket there (a radio head keys itself, through its station controller)")
            continue
        checked.append(st)
        rc = judge(st, rep, out) or rc
    if not checked:
        out("FAIL no station has gale-key fitted: the controller-only check ran on none")
        return 1
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="key_order_leg", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.parse_args(argv)
    try:
        rc = run()
    except DriverError as e:
        print(f"driver error: {e}")
        rc = 3
    print(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import leg_stop
    leg_stop.install()
    sys.exit(main())
