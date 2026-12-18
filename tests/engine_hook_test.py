#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-engine --on-capture: the hook runs on a closed capture without touching the word
log, the engine's sockets or its open files, and is killed (with what it started) after
--on-capture-timeout. Off-air, no radio.

A stand-in front end (tests/engine_stop_test.py's frames) opens a visit, forces a
recording, sends 3 s of audio and ends the visit, so the capture closes and the hook runs.
The hook prints to stdout, records its pid and its child's, and sleeps past the timeout.

  engine_hook_test.py [ALE_ENGINE]        (default: build/ale-engine)

Exit 0 when every check passes, 1 otherwise.
"""
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from engine_stop_test import AUDIO, HELLO, RECORD, VISIT, RATE, frame, free_port, recv_frame  # noqa: E402

END = 4
HOOK = """#!/bin/sh
echo "HOOK-STDOUT $1"
sleep 60 &
echo "$$ $!" > "$1.pids"
ls -l /proc/$$/fd > "$1.fds" 2>&1
wait
"""


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ")[1][0] != "Z"
    except OSError:
        return False


def main():
    engine = sys.argv[1] if len(sys.argv) > 1 else str(HERE.parent / "build" / "ale-engine")
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        caps = d / "captures"
        caps.mkdir()
        (d / "hook.sh").write_text(HOOK)
        port = free_port()
        words, log = open(d / "words.jsonl", "w"), open(d / "engine.log", "w")
        p = subprocess.Popen([engine, "--listen", f"127.0.0.1:{port}", "--threads", "1", "--captures", caps,
                              "--on-capture", f"/bin/sh {d / 'hook.sh'}", "--on-capture-timeout", "3"],
                             stdin=subprocess.DEVNULL, stdout=words, stderr=log)
        try:
            s = None
            for _ in range(100):
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=5)
                    break
                except OSError:
                    time.sleep(0.05)
            if s is None:
                print("FAIL engine did not listen")
                return 1
            s.sendall(frame(HELLO, struct.pack("<IIId", 1, 3, 1, 0.0)))
            visit = struct.pack("<IIddBBdddI", 1, 1, 2e6, time.time(), 0, 0, 0.0, 0.0, 0.0, 1)
            s.sendall(frame(VISIT, visit + struct.pack("<dId", 5.0e6, 250, 0.0)))
            s.sendall(frame(RECORD, struct.pack("<IIIB", 1, 1, 0, 4) + b"hook"))
            for k in range(3):
                blk = [int(3000 * math.sin(2 * math.pi * 1000 * (k * RATE + i) / RATE)) for i in range(RATE)]
                s.sendall(frame(AUDIO, struct.pack("<IIB", 1, RATE, 0) + struct.pack(f"<{RATE}h", *blk)))
                recv_frame(s)
            s.sendall(frame(END, struct.pack("<I", 1)))
            recv_frame(s)
            pids = None
            for _ in range(100):
                got = list(caps.glob("*.pids"))
                if got and got[0].read_text().strip():
                    pids = [int(x) for x in got[0].read_text().split()]
                    break
                time.sleep(0.05)
            check("the hook ran on the closed capture", pids is not None)
            if pids:
                time.sleep(0.3)
                fds = next(caps.glob("*.fds")).read_text()
                check("the hook holds no socket of the engine's (listen or connection)", "socket:" not in fds)
                check("the hook holds no capture file open", not any(l.endswith(".wav") for l in fds.splitlines()))
                check("the hook's stdin is /dev/null", "0 -> /dev/null" in fds)
                check("the hook is alive before its timeout", alive(pids[0]))
                t = time.time()
                while time.time() - t < 8 and (alive(pids[0]) or alive(pids[1])):
                    time.sleep(0.1)
                check(f"hook and its child killed at the timeout ({time.time() - t:.1f} s after the check)",
                      not alive(pids[0]) and not alive(pids[1]))
                t = time.time()
                while time.time() - t < 3 and "--on-capture killed" not in (d / "engine.log").read_text():
                    time.sleep(0.05)
            s.close()
        finally:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            words.close()
            log.close()
        wl, el = (d / "words.jsonl").read_text(), (d / "engine.log").read_text()
        check("the word log holds no hook output", "HOOK-STDOUT" not in wl)
        check("the hook's stdout went to the engine's stderr", "HOOK-STDOUT" in el)
        check("the engine logged the kill", "--on-capture killed after 3 s" in el)
        if fails:
            print(el)
            for f in caps.glob("*.fds"):
                print(f.read_text())
    print("engine_hook_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
