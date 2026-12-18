#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A verdict job and the engine's own capture of the same stem, forced to meet on a real
ale-engine (--return-files) fed by a real ale-scan replay, in both orders. Off-air,
test-only frequencies.

The replay is a quiet channel on a net plan (every visit recorded), so the engine makes a
capture of known name per visit. A stand-in front end sends a verdict job (FILE_JOB) for the
first capture's stem:
  J  before the replay starts (the job's files are there when the capture opens)
  C  while the capture is open
The stand-in verdict hook writes the sha256 of the WAV it was run on into STEM.modems.json.
Each case checks, in the station's results directory (ale-scan --results):
  - the job's verdict came back, computed from the job's own WAV
  - every capture of the engine's own came back whole: its WAV with a verdict computed from
    that WAV (not from a WAV the other one cut or overwrote), its sidecar beside it
  - nothing is left on the engine

  engine_collision_test.py [BUILD_DIR]

Prints one line per check and "engine_collision_test: PASS"; exit 0 when every check passes.
"""
import glob
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE, CENTER_KHZ, DIAL_KHZ, SECS, T0 = 80000, 5000, 5010, 30, 1700000000
MAGIC, HELLO, END, ACK, FILE, FILE_ACK = 0x464C4147, 1, 4, 10, 12, 13
HOOK = """import hashlib, json, sys
w = sys.argv[-1]
open(w[:-4] + ".modems.json", "w").write(json.dumps({"sha": hashlib.sha256(open(w, "rb").read()).hexdigest()}))
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sha(b):
    return hashlib.sha256(b).hexdigest()


def frame(t, p):
    return struct.pack("<III", MAGIC, t, len(p)) + p


def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError
        b += c
    return b


def send_job(port, stem, files):
    """A stand-in front end (no FEAT_FILES: results go to ale-scan) sends a verdict job."""
    s = socket.create_connection(("127.0.0.1", port), timeout=30)
    s.sendall(frame(HELLO, struct.pack("<III", 1, 3, 1) + struct.pack("<d", 0.0)) + frame(END, struct.pack("<I", 0)))
    while True:
        _, t, n = struct.unpack("<III", recv_exact(s, 12))
        recv_exact(s, n)
        if t == ACK:
            break
    ok = True
    for ext in (".json", ".wav"):
        name, data = (stem + ext).encode(), files[ext]
        s.sendall(frame(FILE, bytes([1]) + struct.pack("<H", len(name)) + name + struct.pack("<QQ", len(data), 0)
                        + bytes([1]) + sha(data).encode() + data))
        while True:
            _, t, n = struct.unpack("<III", recv_exact(s, 12))
            p = recv_exact(s, n)
            if t == FILE_ACK:
                ok = ok and p[-1] == 1
                break
    s.close()
    return ok


def main():
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}", flush=True)
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
        d = Path(d)
        iq, plan = d / "q.cs16", d / "net.plan"
        subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), str(iq), "--rate", str(RATE),
                        "--center-khz", str(CENTER_KHZ), "--secs", str(SECS)], check=True, capture_output=True)
        plan.write_text(f"rate {RATE}\nbw_khz 60\ndwell 12\nrecord {DIAL_KHZ * 1000}:NET\n"
                        f"window {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        hook = d / "hook.py"
        hook.write_text(HOOK)

        def engine(caps, ret=True):
            port = free_port()
            args = [build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "1", "--captures", str(caps),
                    "--on-capture", f"{sys.executable} -I {hook}"] + (["--return-files"] if ret else [])
            p = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.05)
            return p, port

        def scan(port, results, realtime):
            return subprocess.Popen([build / "ale-scan", "--plan", plan, "--wwv-dir", Path(plan).parent / "wwv", "--replay", f"{CENTER_KHZ * 1000}={iq}",
                                     *(["--replay-realtime", "--engine-lag-cap", "1000"] if realtime else []),
                                     "--cycles", "0", "--offsets", "0", "--threads", "2",
                                     # The engine as the overflow engine (no station engine there),
                                     # so ale-scan waits for its results at the end of input.
                                     "--engine", f"127.0.0.1:{free_port()}", "--overflow-engine", f"127.0.0.1:{port}",
                                     "--results", str(results), "--max-hold-secs", "14"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # The names the captures get (a run without the job).
        caps0 = d / "c0"
        p, port = engine(caps0, ret=False)
        sp = scan(port, d / "r0", False)
        sp.wait(timeout=300)
        p.terminate()
        p.wait(timeout=30)
        stems = sorted(Path(w).name[:-4] for w in glob.glob(str(caps0 / "*.wav")))
        check(f"the replay makes captures ({len(stems)})", len(stems) >= 2)
        if not stems:
            print("engine_collision_test: FAIL")
            return 1
        stem = stems[0]
        job = {".json": b'{"station":1}', ".wav": os.urandom(48044)}

        for case in ("J", "C"):
            caps, res = d / f"c{case}", d / f"r{case}"
            p, port = engine(caps)
            if case == "J":
                check(f"{case}: the job taken before the replay", send_job(port, stem, job))
                sp = scan(port, res, False)
            else:
                sp = scan(port, res, True)
                time.sleep(5)  # the first visit's capture is open now
                check(f"{case}: the job taken while the capture is open", send_job(port, stem, job))
            sp.wait(timeout=400)
            time.sleep(2)
            p.terminate()
            p.wait(timeout=30)
            verdicts = {}
            for v in res.glob("*.modems.json"):
                verdicts[v.name[:-len(".modems.json")]] = json.loads(v.read_text())["sha"]
            job_back = [s for s, h in verdicts.items() if h == sha(job[".wav"])]
            check(f"{case}: the job's verdict came back, from the job's own audio", len(job_back) == 1)
            own = [w for w in res.glob("*.wav")]
            paired = all(verdicts.get(w.name[:-4]) == sha(w.read_bytes()) and (res / (w.name[:-4] + ".json")).exists()
                         for w in own)
            check(f"{case}: every capture of the engine's own came back whole, its verdict from its own audio "
                  f"({len(own)} of {len(stems)})", len(own) == len(stems) and paired)
            check(f"{case}: no capture's audio is the job's", all(sha(w.read_bytes()) != sha(job[".wav"]) for w in own))
            left = sorted(str(x.relative_to(caps)) for x in caps.rglob("*") if x.is_file())
            check(f"{case}: nothing left on the engine ({left})", left == [])

    print("engine_collision_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
