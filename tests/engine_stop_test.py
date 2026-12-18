#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-engine closes an open capture when it is stopped (issue #6). Off-air, no radio.

A stand-in front end connects to ale-engine on 127.0.0.1, opens a visit with one channel,
forces a recording on it (RECORD, as a scheduled net does), sends 5 s of audio and then
stops the engine with SIGTERM while the recording is open, as systemd does on a redeploy.
The capture must be a WAV that plays (a full RIFF header over every sample sent, the
samples themselves unchanged) and must have its JSON sidecar.

  engine_stop_test.py [ALE_ENGINE]        (default: build/ale-engine)

Exit 0 when every check passes, 1 otherwise.
"""
import json
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAGIC, HELLO, VISIT, AUDIO, RECORD, ACK = 0x464C4147, 1, 2, 3, 6, 10
RATE = 8000


def frame(t, payload):
    return struct.pack("<III", MAGIC, t, len(payload)) + payload


def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError
        b += c
    return b


def recv_frame(s):
    magic, t, n = struct.unpack("<III", recv_exact(s, 12))
    if magic != MAGIC:
        raise ValueError("bad magic")
    return t, recv_exact(s, n)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    engine = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "build" / "ale-engine")
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    for with_plan in (False, True):
        run_once(engine, check, with_plan)
    print("engine_stop_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


def run_once(engine, check, with_plan):
    """with_plan: the engine is given a service plan whose chan line names the recorded dial, so
    the sidecar carries that channel's service and label, and the order's label as record_label
    (docs/station-controller.md, "Captures carry their channel")."""
    print(f"-- {'with' if with_plan else 'without'} a service plan")
    with tempfile.TemporaryDirectory() as d:
        caps = Path(d) / "captures"
        caps.mkdir()
        port = free_port()
        argv = [engine, "--listen", f"127.0.0.1:{port}", "--threads", "1", "--captures", str(caps)]
        if with_plan:
            plan = Path(d) / "svc.plan"
            plan.write_text("service test-svc\nchan 5000000 STOP1 test-svc\n")
            caps = Path(d) / "svc-captures"
            caps.mkdir()
            argv += ["--service-plan", "test-svc", str(plan), "--service-captures", "test-svc", str(caps)]
        p = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            s = None
            for _ in range(100):
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=5)
                    break
                except OSError:
                    time.sleep(0.05)
            if s is None:
                check("engine listens", False)
                return
            s.sendall(frame(HELLO, struct.pack("<IIId", 1, 3, 1, 0.0)))
            visit = struct.pack("<IIddBBdddI", 1, 1, 2e6, time.time(), 0, 0, 0.0, 0.0, 0.0, 1)
            visit += struct.pack("<dId", 5.0e6, 250, 0.0)
            s.sendall(frame(VISIT, visit))
            label = b"stop-test"
            s.sendall(frame(RECORD, struct.pack("<IIIB", 1, 1, 0, len(label)) + label))
            sent = []
            for k in range(5):  # 5 s of a 1 kHz tone, one AUDIO frame per second
                blk = [int(3000 * math.sin(2 * math.pi * 1000 * (k * RATE + i) / RATE)) for i in range(RATE)]
                sent += blk
                s.sendall(frame(AUDIO, struct.pack("<IIB", 1, RATE, 0) + struct.pack(f"<{RATE}h", *blk)))
                t, _ = recv_frame(s)
                check(f"ack for block {k + 1}", t == ACK)
            wavs = sorted(caps.glob("*.wav"))
            check("a capture is open before the stop", len(wavs) == 1 and not list(caps.glob("*.json")))
            if wavs:
                with open(wavs[0], "rb") as f:
                    check("its header is still empty (written at close)", f.read(4) == b"\0\0\0\0")
            p.send_signal(signal.SIGTERM)
            try:
                rc = p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                rc = p.wait()
            check(f"engine exits 0 on SIGTERM (got {rc})", rc == 0)
            s.close()
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        wavs = sorted(caps.glob("*.wav"))
        check("one capture WAV", len(wavs) == 1)
        if wavs:
            w = wavs[0]
            try:
                with wave.open(str(w)) as r:
                    got = list(struct.unpack(f"<{r.getnframes()}h", r.readframes(r.getnframes())))
                    fmt = (r.getnchannels(), r.getsampwidth(), r.getframerate())
                check(f"WAV plays: mono, 16-bit, 8 kHz (got {fmt})", fmt == (1, 2, RATE))
                check(f"WAV holds every sample sent ({len(got)} of {len(sent)})", got == sent)
            except (wave.Error, EOFError, struct.error) as e:
                check(f"WAV plays ({e})", False)
            side = w.with_suffix(".json")
            check("sidecar written", side.exists())
            if side.exists():
                j = json.loads(side.read_text())
                label, service = ("STOP1", "test-svc") if with_plan else ("stop-test", None)
                check(f"sidecar: trigger net, label {label}, service {service}, record_label stop-test, "
                      f"{j.get('seconds')} s",
                      j.get("trigger") == "net" and j.get("label") == label and j.get("service") == service
                      and j.get("record_label") == "stop-test" and abs(j.get("seconds", 0) - 5) < 0.01)


if __name__ == "__main__":
    sys.exit(main())
