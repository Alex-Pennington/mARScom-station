#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A visit's audio reaches the engine's capture in full when ale-scan stops while its
engine lags far behind real time. Off-air, no radio.

On air the engine host was loaded and trailed by about 30 s; when ale-scan was restarted
(SIGTERM from systemd) the net capture lost its last 32 s, words with it. A replay of
four handshake transmissions (22 words each) runs through ale-scan in real time as one
held, recorded visit (a net slot), decoding on an ale-engine on 127.0.0.1 slowed with
--pace 0.5 (decodes at half real time: 30 s behind after 60 s). ale-scan is stopped at
60 s of the replay:

  SIGTERM   a service stop or restart, as systemd sends it
  stop-at   --stop-at, as the schedule launcher ends a slot

In both, ale-scan must end the visit, wait for the engine to finish it and exit 0. The
engine's net capture must hold every audio sample ale-scan sent in the visit (its count,
from ale-scan's log), every word of a local-only run of the same audio up to the stop
must come out once, from the engine, and no word besides. Test-only frequencies.

  engine_tail_test.py [BUILD_DIR] [VECTORS_DIR]     (default build/, the wave-owl vectors)

Exit 0 when every check passes, 1 otherwise. About two and a half minutes (the two cases
run side by side, each 60 s of real-time replay and about 60 s of the engine catching up).
"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE, CENTER_KHZ, DIAL_KHZ, SECS = 80000, 5000, 5010, 70
STARTS = [1, 16, 31, 46]  # handshake.wav is 12.3 s: the last ends at 58.3 s
STOP_S = 60               # into the replay
PACE = 0.5
T0 = 1700000000


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def words(text):
    return [json.loads(l) for l in text.splitlines() if l.startswith("{")]


def compare(ref, got):
    """Missing reference words, and words beyond them (doubles or extras)."""
    left = list(got)
    missing = []
    for r in ref:
        k = next((i for i, g in enumerate(left) if g["khz"] == r["khz"] and g["word"] == r["word"]
                  and abs(g["unix"] - r["unix"]) < 0.1), None)
        if k is None:
            missing.append(r)
        else:
            left.pop(k)
    return missing, left


def run_case(build, iq, plan, caps, how):
    """how: "sigterm" or "stop-at". Returns the scanner's words, log, exit code, stop->exit seconds."""
    port = free_port()
    engine = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "1",
                               "--captures", str(caps), "--pace", str(PACE)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    elines = []
    et = threading.Thread(target=lambda: elines.extend(engine.stderr), daemon=True)
    et.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.05)
    extra = ["--stop-at", str(T0 + STOP_S)] if how == "stop-at" else []
    t_start = time.monotonic()
    scan = subprocess.Popen([build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}",
                             "--t0", str(T0), "--replay-realtime", "--cycles", "0", "--offsets", "0",
                             "--threads", "2", "--max-hold-secs", "3600", "--engine", f"127.0.0.1:{port}", *extra],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out = {}
    readers = [threading.Thread(target=lambda k, f: out.__setitem__(k, f.read()), args=(k, f), daemon=True)
               for k, f in (("stdout", scan.stdout), ("stderr", scan.stderr))]
    for r in readers:
        r.start()
    t_stop = t_start + STOP_S
    time.sleep(max(0.0, t_stop - time.monotonic()))
    if how == "sigterm":
        scan.send_signal(signal.SIGTERM)
    try:
        rc = scan.wait(timeout=240)
    except subprocess.TimeoutExpired:
        scan.kill()
        rc = scan.wait()
    took = time.monotonic() - t_stop
    for r in readers:
        r.join()
    # The engine is stopped only once it has seen the front end go (the probe connection is
    # the first), so what it does with a backlog is its own doing.
    by = time.monotonic() + 150
    while time.monotonic() < by and sum("front end disconnected" in l for l in elines) < 2:
        time.sleep(0.2)
    engine.send_signal(signal.SIGTERM)
    engine.wait(timeout=30)
    et.join()
    return words(out["stdout"]), out["stderr"], rc, took, "".join(elines)


def main():
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    vdir = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "sources" / "external" / "wave-owl__ale-core" / "vectors"
    if not vdir.exists() and not (ROOT / "sources").exists():  # the public tree has no sources/
        print("engine_tail_test: NOT RUN: sources/ not present (the wave-owl vectors are under it)")
        return 2
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory() as d:
        iq, plan = os.path.join(d, "x.cs16"), os.path.join(d, "x.plan")
        sig = [f"{vdir / 'handshake.wav'}:{DIAL_KHZ}:-30:{s}" for s in STARTS]
        subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), iq, "--rate", str(RATE),
                        "--center-khz", str(CENTER_KHZ), "--secs", str(SECS), *sig],
                       capture_output=True, text=True, check=True)
        # One held visit for the whole replay, recorded (a net slot).
        Path(plan).write_text(f"rate {RATE}\nbw_khz 60\ndwell {SECS + 10}\nrecord {DIAL_KHZ * 1000}:NET\n"
                              f"window {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        r = subprocess.run([build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}",
                            "--t0", str(T0), "--cycles", "0", "--offsets", "0", "--threads", "2",
                            "--max-hold-secs", "3600"], capture_output=True, text=True)
        ref_all = words(r.stdout)
        check(f"local-only reference run: {len(ref_all)} of {22 * len(STARTS)} words", len(ref_all) == 22 * len(STARTS))

        results = {}
        threads = []
        for how in ("sigterm", "stop-at"):
            caps = Path(d) / f"caps-{how}"
            caps.mkdir()
            t = threading.Thread(target=lambda h, c: results.__setitem__(h, (c, run_case(build, iq, plan, c, h))),
                                 args=(how, caps))
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

        for how in ("sigterm", "stop-at"):
            caps, (got, log, rc, took, elog) = results[how]
            name = f"{how}: stopped at {STOP_S} s, engine at half real time"
            m = re.findall(r"engine finished visit (\d+): (\d+) audio samples per channel sent", log)
            sent = int(m[-1][1]) if m else None
            nets = []
            for j in sorted(caps.glob("*.json")):
                c = json.loads(j.read_text())
                if c.get("trigger") == "net":
                    with wave.open(str(j.with_suffix(".wav"))) as w:
                        nets.append((c["utc_start_unix"] - T0, w.getnframes()))
            frames = nets[0][1] if len(nets) == 1 else None
            print(f"     {name}: exit {rc} {took:.1f} s after the stop; samples sent {sent}; "
                  f"net captures (start s, samples): {nets}")
            check(f"{name}: ale-scan exits 0", rc == 0)
            check(f"{name}: ale-scan said the engine finished the visit and how much it sent", sent is not None)
            check(f"{name}: ale-scan waited for the engine to catch up (about 30 s behind; took {took:.0f} s)",
                  took >= 20)
            check(f"{name}: one net capture", len(nets) == 1)
            check(f"{name}: the capture reaches the stop ({(frames or 0) / 8000:.1f} s of {STOP_S} s)",
                  frames is not None and frames / 8000 >= STOP_S - 2)
            check(f"{name}: the capture holds every sample sent ({frames} of {sent})",
                  frames is not None and sent is not None and frames == sent)
            ref = [w for w in ref_all if w["unix"] - T0 < STOP_S - 1]
            missing, extra = compare(ref, got)
            print(f"     {name}: {len(got)} words, {sum(g['engine'] == 'remote' for g in got)} from the engine")
            check(f"{name}: every reference word up to the stop delivered (missing {len(missing)} of {len(ref)})",
                  not missing)
            check(f"{name}: no word doubled or extra ({len(extra)})", not extra)
            check(f"{name}: every word from the engine", got and all(g["engine"] == "remote" for g in got))
            for g in missing + extra:
                print(f"       {'missing' if g in missing else 'extra  '} {g['unix'] - T0:7.3f} {g['word']} {g['engine']}")
            print("\n".join("       | " + l for l in log.splitlines() if "engine" in l or "visit" in l or "signal" in l))
            print("\n".join("       e " + l for l in elog.splitlines()))
    print("engine_tail_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
