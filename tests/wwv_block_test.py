#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A WWV block keeps the clock first when the engine goes away, and a failed block retries soon. Off-air.

ale-scan replays /dev/zero in real time (500 kS/s) with a plan whose wwv line puts every
plan channel inside the WWV tuning span, so the block streams them to an ale-engine on
127.0.0.1 behind a stand-in for the ssh tunnel. wwv_live is a stand-in too
(--wwv-live this file, run as "--fake-wwv-live"): it reads the decimated stream and
records how far behind the wall clock the stream reached it, and prints a confirmed
CLOCK line on the run its --confirm-on argument names.

  A  stall: 8 s into a 40 s block the tunnel stops reading, as ssh does when the Wi-Fi
     drops (2026-11-23, Gangleri: the reader fell behind, the radio's queue skipped and
     the block ended at 325 s). The channels must be shed once, the block must run its
     full length, and the stream must never be more than LAG_MAX_S behind.
  B  drop and return: the engine is killed 6 s into the block and started again at 10 s.
     The channels are shed once and not taken back; the block runs its full length.
  C  retry: no engine; 2 s blocks that do not confirm, --wwv-retry-mins 0.05 (3 s), plan
     interval 45 s. The gaps between a failed block's end and the next start must be
     3, 6 and 12 s; the fourth block confirms, and the next one waits the plan's 45 s.

  wwv_block_test.py [BUILD_DIR] [stall|drop|retry ...]     (default build/, every case)

Exit 0 when every check passes, 1 otherwise. About three minutes. Test-only frequencies.
"""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE = 1000000  # a multiple of 8000 (channels) and of 500 kS/s (wwv_live)
WWV_RATE = 500000  # what ale-scan feeds wwv_live
CENTER = 4900000  # the window and the WWV tuning (band - 100 kHz)
BAND = 5000000
DIALS = [4850000 + 10000 * k for k in range(15)]  # 15 channels: the stalled send fills quickly
LAG_MAX_S = 1.5  # under the radio's 2 s of stored samples, far under its 10 s skip


def fake_wwv_live(argv):
    """Stand-in for wwv_live: read s16 I/Q from stdin, report the worst lag at EOF."""
    state, confirm_on = None, 0
    for i, a in enumerate(argv):
        if a == "--state":
            state = argv[i + 1]
        elif a == "--confirm-on":
            confirm_on = int(argv[i + 1])
    run = 1
    if state:
        try:
            run = int(Path(state).read_text()) + 1
        except (OSError, ValueError):
            run = 1
        Path(state).write_text(str(run))
    t_start, got, lag, said = None, 0, 0.0, False
    inp = sys.stdin.buffer
    while True:
        d = inp.read1(65536) if hasattr(inp, "read1") else inp.read(65536)
        if not d:
            break
        now = time.monotonic()
        if t_start is None:
            t_start = now - len(d) / 4 / WWV_RATE  # the first chunk's samples were due before it came
        got += len(d)
        lag = max(lag, (now - t_start) - got / 4 / WWV_RATE)
        if run == confirm_on and not said and got / 4 / WWV_RATE >= 1.0:
            said = True
            print('CLOCK {"confirmed":true,"utc_minus_anchor_s":0.000100,"sigma_ms":3.0,"band_khz":5000,'
                  '"t_unix":%.3f}' % time.time(), flush=True)
    if t_start is not None:  # a stream that stopped arriving was behind until its end
        lag = max(lag, (time.monotonic() - t_start) - got / 4 / WWV_RATE)
    print("FAKE_WWV run %d stream %.2f s max_lag %.3f s" % (run, got / 4 / WWV_RATE, lag), flush=True)
    return 0


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tunnel:
    """Passes each connection to the engine; stall() stops reading from the scanner, as ssh -L
    does once its window is full on a dead network."""

    def __init__(self, engine_port):
        self.engine_port = engine_port
        self.stalled = threading.Event()
        self.ls = socket.socket()
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)  # inherited by accepted sockets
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
            threading.Thread(target=self.pump, args=(c, e, True), daemon=True).start()
            threading.Thread(target=self.pump, args=(e, c, False), daemon=True).start()

    def pump(self, a, b, up):
        try:
            while True:
                if up and self.stalled.is_set():
                    time.sleep(0.1)  # hold the connection open and read nothing
                    continue
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        if up and self.stalled.is_set():
            return
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Run:
    """ale-scan with its stderr lines stamped as they arrive."""

    def __init__(self, build, work, plan, extra, secs):
        self.lines = []
        self.t0 = time.monotonic()
        t0_unix = time.time()
        cmd = [str(build / "ale-scan"), "--plan", str(plan), "--replay", f"{CENTER}=/dev/zero",
               "--replay-realtime", "--t0", "%.3f" % t0_unix, "--stop-at", "%.3f" % (t0_unix + secs),
               "--offsets", "0", "--threads", "2", "--wwv-live", str(Path(__file__).resolve()),
               "--wwv-dir", str(work / "wwv"), "--wwv-first-mins", "0", *extra]
        self.p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                  env=dict(os.environ, GALE_FAKE_WWV_LIVE="1"))
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.p.stderr:
            self.lines.append((time.monotonic() - self.t0, line.rstrip("\n")))

    def wait(self, timeout):
        try:
            self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.reader.join()
        return self.p.returncode

    def at(self, pat):
        return [t for t, l in self.lines if re.search(pat, l)]

    def has(self, pat):
        return [l for _, l in self.lines if re.search(pat, l)]


def write_plan(work, every_min, mins):
    plan = work / "test.plan"
    plan.write_text("service amateur\nrate %d\nbw_khz 800\ndwell 0.5\nwwv %d %g %g\nwindow %d %s\n"
                    % (RATE, BAND, every_min, mins, CENTER, " ".join(str(d) for d in DIALS)))
    return plan


def fake_lags(work):
    log = (work / "wwv" / "wwv_live.log").read_text() if (work / "wwv" / "wwv_live.log").exists() else ""
    return [(float(m.group(1)), float(m.group(2)))
            for m in re.finditer(r"FAKE_WWV run \d+ stream ([\d.]+) s max_lag ([\d.]+) s", log)]


def start_engine(build, port):
    e = subprocess.Popen([str(build / "ale-engine"), "--listen", f"127.0.0.1:{port}", "--threads", "1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return e
        except OSError:
            time.sleep(0.05)
    return e


def block_case(build, name, events, block_s=40):
    """events: (seconds after the block starts, action) with action stall, kill or up."""
    fails = []
    with tempfile.TemporaryDirectory(prefix="wwv_block_", dir=os.environ.get("TMPDIR")) as d:
        work = Path(d)
        plan = write_plan(work, 60, block_s / 60)
        eport = free_port()
        tun = Tunnel(eport)
        engine = [start_engine(build, eport)]
        run = Run(build, work, plan, ["--engine", f"127.0.0.1:{tun.port}"], block_s + 8)
        t_block = None
        for _ in range(200):
            starts = run.at(r"WWV block: .*ALE channel")
            if starts:
                t_block = starts[0]
                break
            time.sleep(0.05)
        if t_block is None:
            run.wait(5)
            return [f"{name}: the WWV block never started"] + [l for _, l in run.lines[-10:]]
        for at, what in events:
            time.sleep(max(0.0, t_block + at - (time.monotonic() - run.t0)))
            if what == "stall":
                tun.stalled.set()
            elif what == "kill":
                engine[0].kill()
                engine[0].wait()
            elif what == "up":
                engine[0] = start_engine(build, eport)
        rc = run.wait(block_s + 60)
        engine[0].kill()
        engine[0].wait()
        done = run.has(r"WWV block done")
        lags = fake_lags(work)
        print(f"{name}: rc {rc}; {done[0] if done else 'no block end'}; fake wwv_live {lags}")
        if not run.has(r"decoded alongside on the engine"):
            fails.append(f"{name}: the block did not start on the engine")
        shed = run.has(r"are shed")
        if len(shed) != 1:
            fails.append(f"{name}: {len(shed)} shed lines, want 1: {shed}")
        t_end = (run.at(r"WWV block done") or [1e9])[0]
        bad = [l for t, l in run.lines if t_block <= t <= t_end
               and re.search(r"engine back|reader .* behind|stream broken|decoding here from|decoding on engine", l)]
        if bad:
            fails.append(f"{name}: during the block: " + "; ".join(bad))
        m = re.search(r"\(5\.0 MHz, (\d+) s", done[0]) if done else None
        if not m or int(m.group(1)) < block_s - 1:
            fails.append(f"{name}: block did not run its {block_s} s: {done}")
        if len(lags) != 1 or lags[0][1] > LAG_MAX_S:
            fails.append(f"{name}: stream lag {lags}, want one run under {LAG_MAX_S} s")
        if rc != 0:
            fails.append(f"{name}: ale-scan exit {rc}")
    return fails


def retry_case(build):
    fails = []
    with tempfile.TemporaryDirectory(prefix="wwv_retry_", dir=os.environ.get("TMPDIR")) as d:
        work = Path(d)
        plan = write_plan(work, 0.75, 2 / 60)
        state = work / "runs"
        run = Run(build, work, plan, ["--wwv-retry-mins", "0.05",
                                      "--wwv-args", f"--state {state} --confirm-on 4"], 90)
        rc = run.wait(150)
        starts = run.at(r"WWV block: .*ALE channel")
        ends = run.at(r"WWV block done")
        results = run.has(r"WWV block done")
        print(f"retry: rc {rc}; starts {[round(t, 1) for t in starts]}; ends {[round(t, 1) for t in ends]}")
        for r in results:
            print("retry:  " + r)
        if len(starts) < 5 or len(ends) < 5:
            return [f"retry: want 5 blocks, got {len(starts)} starts, {len(ends)} ends"]
        conf = ["NOT confirmed" not in r for r in results]
        if conf[:5] != [False, False, False, True, False] and conf[:4] != [False, False, False, True]:
            fails.append(f"retry: confirmations {conf}, want the 4th only")
        gaps = [starts[k + 1] - ends[k] for k in range(4)]
        print(f"retry: gaps {[round(g, 1) for g in gaps]} s, want about 3, 6, 12, 45")
        for g, want in zip(gaps, [3, 6, 12, 45]):
            if not want - 0.5 <= g <= want + 2.0:
                fails.append(f"retry: gap {g:.1f} s, want {want} s")
        said = run.has(r"next try in")
        if [s.split("next try in ")[1] for s in said[:3]] != ["0.1 min", "0.1 min", "0.2 min"]:
            fails.append(f"retry: next-try lines {said}")
        if rc != 0:
            fails.append(f"retry: ale-scan exit {rc}")
    return fails


def main():
    if os.environ.get("GALE_FAKE_WWV_LIVE") == "1":
        return fake_wwv_live(sys.argv[1:])
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    only = set(sys.argv[2:])
    fails = []
    if not only or "stall" in only:
        fails += block_case(build, "stall", [(8, "stall")])
    if not only or "drop" in only:
        fails += block_case(build, "drop", [(6, "kill"), (10, "up")])
    if not only or "retry" in only:
        fails += retry_case(build)
    for f in fails:
        print("FAIL " + f)
    print("FAIL" if fails else "PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
