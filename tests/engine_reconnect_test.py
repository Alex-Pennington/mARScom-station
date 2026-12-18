#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-scan keeps every word, once, when its engine goes away and comes back. Off-air.

A replay of five handshake transmissions (22 words each, 110 in all) runs through ale-scan
in real time, decoding on an ale-engine on 127.0.0.1 behind a stand-in for the ssh tunnel:
a listener that is always there and closes a connection when the engine is not, as
`ssh -L` does. The engine is stopped and started again during the run:

  A  engine up at start; SIGTERM (a service restart) at 20 s, started again at 28 s
  B  engine down at start, started at 8 s; SIGKILL (a crash) at 50 s, started at 53 s
  C  replay as fast as it reads, through a tunnel that carries audio at twice real time:
     at end of input the engine trails by about half a minute, and ale-scan must wait
     for its last words (it gave up after 10 s once)
  D  one held visit for the whole replay (a net slot: long dwell, --max-hold-secs 3600)
     recording the channel; SIGKILL at 20 s, started again at 28 s. The visit must go back
     to the engine within the backoff, in the middle of the visit, and the restarted engine
     must record the rest of it (it stayed local to the visit's end once, 2026-11-23), from
     before the crash: the scanner sends the audio held since the engine's last
     acknowledgement as backfill, so the capture has no hole at the loss

Every word of a local-only run of the same replay must come out exactly once (same
channel, same word, within 0.1 s), with no word besides: before the loss, during it and
after it. A and B must also show engine words after the restart (the scanner went back)
and local words while the engine was down; C, every word from the engine. Both sides decode with --offsets 0, so they
find the same words. Test-only frequencies.

  engine_reconnect_test.py [BUILD_DIR] [VECTORS_DIR]     (default build/, the wave-owl vectors)

Exit 0 when every check passes, 1 otherwise. About five minutes (three real-time runs).
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE, CENTER_KHZ, DIAL_KHZ, SECS = 80000, 5000, 5010, 77
STARTS = [1, 16, 31, 46, 61]  # handshake.wav is 12.3 s
T0 = 1700000000


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tunnel:
    """Always listening; each connection is passed to the engine, or closed when it is down."""

    def __init__(self, engine_port, rate=0):
        self.engine_port = engine_port
        self.rate = rate  # bytes/s towards the engine (0: as fast as it goes)
        self.ls = socket.socket()
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(4)
        self.port = self.ls.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            try:
                e = socket.create_connection(("127.0.0.1", self.engine_port), timeout=2)
                e.settimeout(None)
            except OSError:
                c.close()
                continue
            if self.rate:
                threading.Thread(target=self.pump_slow, args=(c, e, self.rate), daemon=True).start()
            else:
                threading.Thread(target=self.pump, args=(c, e), daemon=True).start()
            threading.Thread(target=self.pump, args=(e, c), daemon=True).start()

    @staticmethod
    def pump(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


    @staticmethod
    def pump_slow(a, b, rate):
        """Take everything a sends at once (as a long network queue would), pass it on at rate."""
        q, cv, done = [], threading.Condition(), [False]

        def take():
            try:
                while True:
                    d = a.recv(65536)
                    if not d:
                        break
                    with cv:
                        q.append(d)
                        cv.notify()
            except OSError:
                pass
            with cv:
                done[0] = True
                cv.notify()

        threading.Thread(target=take, daemon=True).start()
        try:
            while True:
                with cv:
                    while not q and not done[0]:
                        cv.wait()
                    if not q:
                        break
                    d = q.pop(0)
                for k in range(0, len(d), 4096):
                    b.sendall(d[k:k + 4096])
                    time.sleep(len(d[k:k + 4096]) / rate)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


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


def run_case(build, iq, plan, events, realtime=True, rate=0, scan_args=(), captures=None):
    eport = free_port()
    tun = Tunnel(eport, rate)
    engine = [None]
    starts = [0]

    def start_engine():
        cap = []
        if captures:  # one directory per engine start: captures/1, captures/2, ...
            starts[0] += 1
            d = Path(captures) / str(starts[0])
            d.mkdir(parents=True)
            cap = ["--captures", str(d)]
        engine[0] = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{eport}", "--threads", "1", *cap],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", eport), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)

    def stop_engine(sig):
        engine[0].send_signal(sig)
        engine[0].wait(timeout=20)

    if events and events[0] == (0, "up"):
        start_engine()
        events = events[1:]
    t_start = time.monotonic()
    scan = subprocess.Popen([build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}",
                             *(["--replay-realtime"] if realtime else []), "--cycles", "0", "--offsets", "0", "--threads", "2",
                             "--engine", f"127.0.0.1:{tun.port}", *scan_args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out = {}
    readers = [threading.Thread(target=lambda k, f: out.__setitem__(k, f.read()), args=(k, f), daemon=True)
               for k, f in (("stdout", scan.stdout), ("stderr", scan.stderr))]
    for r in readers:
        r.start()
    for at, what in events:
        time.sleep(max(0.0, at - (time.monotonic() - t_start)))
        if what == "up":
            start_engine()
        else:
            stop_engine(what)
    try:
        scan.wait(timeout=SECS + 120)
    except subprocess.TimeoutExpired:
        scan.kill()
        scan.wait()
    for r in readers:
        r.join()
    if engine[0] and engine[0].poll() is None:
        stop_engine(signal.SIGTERM)
    tun.ls.close()
    got = words(out["stdout"])
    log = out["stderr"]
    return got, log


def main():
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    vdir = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "sources" / "external" / "wave-owl__ale-core" / "vectors"
    if not vdir.exists() and not (ROOT / "sources").exists():  # the public tree has no sources/
        print("engine_reconnect_test: NOT RUN: sources/ not present (the wave-owl vectors are under it)")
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
        Path(plan).write_text(f"rate {RATE}\nbw_khz 60\ndwell 3\nwindow {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        r = subprocess.run([build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}",
                            "--cycles", "0", "--offsets", "0", "--threads", "2"], capture_output=True, text=True)
        ref = words(r.stdout)
        check(f"local-only reference run: {len(ref)} of {22 * len(STARTS)} words", len(ref) == 22 * len(STARTS))

        # C: one channel of audio is 16 kB/s; the tunnel carries 32 kB/s.
        got, log = run_case(build, iq, plan, [(0, "up")], realtime=False, rate=32000)
        missing, extra = compare(ref, got)
        name = "C: fast replay, engine 35 s behind at the end"
        print(f"     {name}: {len(got)} words, {sum(g['engine'] == 'remote' for g in got)} from the engine")
        check(f"{name}: every reference word delivered (missing {len(missing)})", not missing)
        check(f"{name}: no word doubled or extra ({len(extra)})", not extra)
        check(f"{name}: every word from the engine", got and all(g["engine"] == "remote" for g in got))
        for g in missing + extra:
            print(f"       {'missing' if g in missing else 'extra  '} {g['unix'] - T0:7.3f} {g['word']} {g['engine']}")
        print("\n".join("       | " + l for l in log.splitlines() if "engine" in l or "visit" in l))

        cases = [
            ("A: restart at 20 s", [(0, "up"), (20, signal.SIGTERM), (28, "up")]),
            ("B: down at start, up at 8 s, crash at 50 s", [(8, "up"), (50, signal.SIGKILL), (53, "up")]),
        ]
        for name, events in cases:
            got, log = run_case(build, iq, plan, events)
            missing, extra = compare(ref, got)
            by = lambda lo, hi, e: sum(1 for g in got if lo <= g["unix"] - T0 < hi and g["engine"] == e)  # noqa: E731
            last = events[-1][0]
            print(f"     {name}: {len(got)} words, {sum(g['engine'] == 'remote' for g in got)} from the engine, "
                  f"{sum(g['engine'] == 'local' for g in got)} decoded here")
            check(f"{name}: every reference word delivered (missing {len(missing)})", not missing)
            check(f"{name}: no word doubled or extra ({len(extra)})", not extra)
            check(f"{name}: words decoded here while the engine was down", by(0, last + 5, "local") > 0)
            check(f"{name}: engine words after the restart ({by(last + 10, SECS, 'remote')})",
                  by(last + 10, SECS, "remote") > 0)
            check(f"{name}: the scanner said it went back to the engine", "decoding on engine" in log and " again" in log)
            check(f"{name}: a visit in progress was taken over from the engine", "decoding here from" in log)
            for g in missing + extra:
                print(f"       {'missing' if g in missing else 'extra  '} {g['unix'] - T0:7.3f} {g['word']} {g['engine']}")
            print("\n".join("       | " + l for l in log.splitlines() if "engine" in l or "visit" in l))

        # D: a net slot. One visit holds the window for the whole replay.
        hplan = os.path.join(d, "held.plan")
        Path(hplan).write_text(f"rate {RATE}\nbw_khz 60\ndwell {SECS + 10}\nrecord {DIAL_KHZ * 1000}:NET\n"
                               f"window {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        name = "D: held visit, crash at 20 s, up at 28 s"
        down, up = 20, 28
        caps = os.path.join(d, "caps")
        got, log = run_case(build, iq, hplan, [(0, "up"), (down, signal.SIGKILL), (up, "up")],
                            scan_args=["--max-hold-secs", "3600"], captures=caps)
        missing, extra = compare(ref, got)
        by = lambda lo, hi, e: sum(1 for g in got if lo <= g["unix"] - T0 < hi and g["engine"] == e)  # noqa: E731
        print(f"     {name}: {len(got)} words, {sum(g['engine'] == 'remote' for g in got)} from the engine, "
              f"{sum(g['engine'] == 'local' for g in got)} decoded here")
        check(f"{name}: every reference word delivered (missing {len(missing)})", not missing)
        check(f"{name}: no word doubled or extra ({len(extra)})", not extra)
        check(f"{name}: the visit in progress was taken over at the loss", log.count("decoding here from") == 1)
        check(f"{name}: words decoded here while the engine was down", by(down, up + 5, "local") > 0)
        back = [float(l.split(" back on the engine at ")[1].split()[0]) for l in log.splitlines()
                if " back on the engine at " in l]
        # Lost at `down`; tries at +5 and then +10 (doubling): the engine is up from `up`, so
        # the visit is back on it by the try after that, at most 20 s later. Its decoders get
        # the 6 s before that (the lead-in); its capture, the audio held since the crashed
        # engine's last acknowledgement (a few seconds before `down`), as backfill.
        check(f"{name}: the visit went back to the engine mid-visit within the backoff ({back})",
              len(back) == 1 and up - 3 <= back[0] <= up + 20)
        after = back[0] + 3 if back else SECS
        check(f"{name}: every word after the return from the engine "
              f"({by(after, SECS, 'remote')} remote, {by(after, SECS, 'local')} local)",
              by(after, SECS, "remote") > 0 and by(after, SECS, "local") == 0)
        nets = []
        for j in sorted(Path(caps).glob("2/*.json")):
            c = json.loads(j.read_text())
            if c.get("trigger") == "net":
                nets.append((c["utc_start_unix"] - T0, c["seconds"]))
        print(f"     {name}: net captures by the restarted engine (start s, seconds): {nets}")
        check(f"{name}: the restarted engine recorded the rest of the visit, from before the crash",
              len(nets) == 1 and back and down - 10 <= nets[0][0] <= down and nets[0][0] + nets[0][1] >= SECS - 2)
        for g in missing + extra:
            print(f"       {'missing' if g in missing else 'extra  '} {g['unix'] - T0:7.3f} {g['word']} {g['engine']}")
        print("\n".join("       | " + l for l in log.splitlines() if "engine" in l or "visit" in l))
    print("engine_reconnect_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
