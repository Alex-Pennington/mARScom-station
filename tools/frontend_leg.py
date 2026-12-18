#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's front-end step: each station's radio is read, set by BC to the front end the station sets (IPO, ATT, NB,
AGC on: tools/frontend_set.py FRONT_END, the same for both radios), and read again (issue #116; Alex, 2026-12-03:
"Read, and set by BC"; docs/test-procedure.md, "Choice 6: the radio front end").

  python3 -I tools/frontend_leg.py                  on saga: each station in turn, over ssh, from its own checkout
  python3 -I tools/frontend_leg.py station [--check]  on a station: gale-rx's {"cmd":"frontend"}, one JSON line

On a station the step asks gale-rx's control socket for `frontend`, which reads the radio's EEPROM, writes with BC only
the pairs whose front-end bits differ (the neighbour byte kept; BE refused in every form) and reads each written pair
again. --check reads and reports what it would write, and writes nothing (T2 reads only: tools/agent_walk.py, the
`frontend` check). It keys nothing and tunes nothing. The report names addresses and counts, never a dial.

Exit 0 pass (the front end is as the station sets it, after the writes it needed), 1 fail (a pair still differs after its
write, so the radio did not take it), 2 refused (a read failed, the radio is in memory mode or keyed, or gale-rx did not
answer: nothing was written), 3 driver error (a station that cannot be reached). It asks nothing (ROADMAP 4.1 rule 13).
"""
import argparse
import json
import socket
import subprocess
import sys

HERE = __import__("os").path.dirname(__import__("os").path.abspath(__file__))
sys.path.insert(0, HERE)

PAIR = ("gangleri", "har")
STEP_TITLE = "the front end step"
CHECKOUT = "~/greybeard-ale"
CONTROL_SOCKET = "/run/gale-rx/control.sock"
ASK_TIMEOUT_S = 60.0   # gale-rx reads up to 15 pairs and writes at most as many, at 4800 baud; a unit goes over ssh


class DriverError(Exception):
    """A station that could not be asked (exit 3)."""


def ask(path, req, timeout=ASK_TIMEOUT_S):
    """One request to gale-rx's control socket: its one-line JSON answer."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(json.dumps(req, separators=(",", ":")).encode() + b"\n")
        buf = b""
        while b"\n" not in buf and len(buf) < 1 << 20:
            d = s.recv(65536)
            if not d:
                break
            buf += d
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        s.close()


def station_side(check=False, path=CONTROL_SOCKET, asker=ask):
    """On a station: gale-rx's answer, printed as one line. 0 when it answered, 3 when it did not; the verdict is saga's."""
    try:
        rep = asker(path, {"cmd": "frontend", **({"check": True} if check else {})})
    except (OSError, ValueError, UnicodeDecodeError) as e:
        rep = {"ok": False, "code": "driver", "reason": f"gale-rx's control socket did not answer ({type(e).__name__})"}
    print(json.dumps(rep))
    return 0 if rep.get("code") != "driver" else 3


def on_station(station, check=False, run=subprocess.run):
    """The station side's report, over ssh from the station's own checkout."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station,
            f"cd {CHECKOUT} && python3 -I tools/frontend_leg.py station" + (" --check" if check else "")]
    try:
        p = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=ASK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise DriverError(f"{station}: the station side did not answer within {ASK_TIMEOUT_S:.0f} s") from None
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        tail = ((p.stderr or "").strip().splitlines() or ["no output"])[-1]
        raise DriverError(f"{station}: the station side gave no report (exit {p.returncode}: {tail[:200]})") from None


def judge(station, rep, out, check=False):
    """One station's verdict from gale-rx's answer: 0 pass, 1 fail (not applied, or, with check, a pair differs), 2 refused."""
    if rep.get("ok"):
        for w in rep.get("blocked") or []:
            out(f"{station}: {w}")
        w = rep.get("written") or []
        if check and w:
            out(f"FAIL {station}: the front end differs on {len(w)} pair(s): {', '.join(x['addr'] + ' ' + x['what'] for x in w)} "
                "(gale-rx sets them at its start)")
            return 1
        out(f"PASS {station}: VFO {rep.get('vfo')}, {rep.get('checked')} pairs read, "
            + (f"{len(w)} written ({', '.join(x['addr'] + ' ' + x['before'] + ' to ' + x['after'] for x in w)}) and read again"
               if w else "none needed writing"))
        return 0
    why = rep.get("reason") or "no reason given"
    if rep.get("code") == "not-applied":
        out(f"FAIL {station}: a pair still differs after its write: {why}")
        return 1
    out(f"refused: {station}: the front end was not read or set: {why}")
    return 2


def run(stations=PAIR, report=on_station, out=print, check=False):
    rc = 0
    for st in stations:
        out(f"== {st}: the radio front end {'read' if check else 'read, set by BC and read again'}")
        r = judge(st, report(st, check), out, check)
        rc = max(rc, r)
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="frontend_leg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("where", nargs="?", choices=("station",), help="this station's report, on the station")
    ap.add_argument("--check", action="store_true", help="read and report; write nothing")
    ap.add_argument("--control-socket", default=CONTROL_SOCKET)
    a = ap.parse_args(argv)
    if a.where == "station":
        return station_side(a.check, a.control_socket)
    try:
        rc = run(check=a.check)
    except DriverError as e:
        print(f"driver error: {e}")
        rc = 3
    print(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
