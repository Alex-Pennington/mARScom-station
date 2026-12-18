#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's TX read step: on each station whose radio is an FT-857 or FT-897 on the controller's CAT port, the
control socket's tx_read (issue #88) reads opcodes 10, F7 and BD on receive, read only, and the replies hold their
documented form. Nothing keys (docs/test-procedure.md, "Choice 6: the radio's TX state and meters on receive").

  python3 -I tools/tx_read_leg.py

On each station in turn, over ssh, from the ssh session's own process, one {"cmd": "tx_read"} to gale-rx's control
socket (the only CAT writer; this process opens no serial port). A station with no gale-rx socket, or whose radio
offers no TX read (a radio head: the 857Draws unit's rigctld holds its port), is not run, and said so. Where the
radio answers, with the station idle:
  1. the reply is ok and names the three reads, each as hex;
  2. F7 answers one byte with its PTT bit reading not transmitting, BD answers one byte (the radio's receive
     answer), and 10 is silent or reads 00 (never F0: the FT-897D does not answer it, docs/yaesu-cat-undocumented.md);
  3. gale-key reads not keyed (the controller was asked nothing that keys).
A keyed station (a key from another step in progress) is waited for up to IDLE_S s: the receive form is what is
checked here, and the keyed form is recorded in docs/yaesu-cat-undocumented.md.

Exit 0 pass, 1 fail (any check, or no station could be read), 3 driver error. It asks nothing (ROADMAP 4.1 rule 13),
and prints no call, address or frequency.
"""
import argparse
import json
import re
import subprocess
import sys

PAIR = ("gangleri", "har")
STEP_TITLE = "the TX read step"
SOCKET = "/run/gale-rx/control.sock"   # gale-rx's control socket (RuntimeDirectory=gale-rx)
IDLE_S = 30
HEX2 = re.compile(r"^[0-9a-f]{2}$")

# Runs on the station as `python3 -I - SOCKET IDLE_S`: one JSON report on its last line.
READ_PY = r'''
import json, os, socket, sys, time
p = sys.argv[1]
IDLE_S = int(sys.argv[2])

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

if not os.path.exists(p):
    print(json.dumps({"fitted": False}))
    sys.exit(0)
try:
    end = time.time() + IDLE_S
    rep = ask({"cmd": "tx_read"})
    while rep.get("ok") and (rep.get("f7") or {}).get("ptt_tx") and time.time() < end:
        time.sleep(1)
        rep = ask({"cmd": "tx_read"})
except (OSError, ValueError) as e:
    print(json.dumps({"fitted": True, "error": type(e).__name__ + ": " + str(e)}))
    sys.exit(0)
print(json.dumps({"fitted": True, "reply": rep}))
'''


class DriverError(Exception):
    """A station that could not be read (exit 3)."""


def station_report(station, run=subprocess.run, sock=None):
    """The station side's report, run over ssh as the station user: {"fitted": False} with no gale-rx socket there."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station, "python3", "-I", "-",
            sock or SOCKET, str(IDLE_S)]
    try:
        p = run(argv, input=READ_PY, capture_output=True, text=True, timeout=IDLE_S + 60)
    except subprocess.TimeoutExpired:
        raise DriverError(f"{station}: the station side did not answer within {IDLE_S + 60} s") from None
    lines = (p.stdout or "").strip().splitlines()
    try:
        rep = json.loads(lines[-1])
    except (IndexError, ValueError):
        tail = ((p.stderr or "").strip().splitlines() or ["no output"])[-1]
        raise DriverError(f"{station}: the station side gave no report (exit {p.returncode}: {tail[:200]})") from None
    if rep.get("error"):
        raise DriverError(f"{station}: gale-rx could not be asked: {rep['error'][:200]}")
    return rep


def judge(station, rep, out):
    """One station's verdicts from its reply: (bad, read). bad is 0 or 1; read is False when the radio offers no
    TX read (not run)."""
    r = rep.get("reply")
    if not isinstance(r, dict):
        out(f"FAIL {station}: gale-rx gave no reply to tx_read")
        return 1, True
    if r.get("ok") is not True:
        why = str(r.get("reason") or r.get("error") or "no reason")
        if "offers no TX read" in why:
            out(f"{station}: not run: {why}")
            return 0, False
        out(f"FAIL {station}: tx_read refused: {why[:200]}")
        return 1, True
    f7, bd = r.get("f7") or {}, r.get("bd") or {}
    bad = 0

    def line(ok, words):
        nonlocal bad
        out(f"{'PASS' if ok else 'FAIL'} {station}: {words}")
        bad |= 0 if ok else 1

    k = r.get("keyed_hex")
    line(isinstance(f7.get("hex"), str) and bool(HEX2.match(f7["hex"])), f"F7 answered one byte ({f7.get('hex')})")
    line(f7.get("ptt_tx") is False, f"F7's PTT bit reads not transmitting ({f7.get('hex')})")
    line(k in ("", "00") and r.get("keyed") is not True,
         "opcode 10 " + ("is not answered (recorded: the FT-897D is silent to it)" if k == "" else "reads unkeyed: 00"))
    line(isinstance(bd.get("hex"), str) and bool(HEX2.match(bd["hex"])),
         f"BD answered the one-byte receive reply ({bd.get('hex')})")
    return bad, True


def run(stations=PAIR, report=station_report, out=print):
    """Each station in turn; the exit code."""
    rc, read = 0, []
    for st in stations:
        out(f"== {st}: opcodes 10, F7 and BD on receive, through gale-rx's tx_read")
        rep = report(st)
        if rep.get("fitted") is False:
            out(f"{st}: not run: no gale-rx control socket there")
            continue
        bad, did = judge(st, rep, out)
        rc = bad or rc
        if did:
            read.append(st)
    if not read:
        out("FAIL no station's radio answered a TX read: the step ran on none")
        return 1
    return rc


def step_line(value):
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tx_read_leg", description=__doc__,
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
