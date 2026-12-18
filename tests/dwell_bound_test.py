#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""An engine behind real time does not stretch the scan, and every word still comes out. Off-air.

On Gangleri, 2026-11-25 (07:55-09:18Z), munin's engine fell behind real time under load
from other work. The scanner ends a visit when the engine's ACKs show the dwell done and
quiet, so each visit lasted the dwell plus the engine's backlog: windows that took 2 s
took 26 s on average, then up to 114 s. The same rule ran before; the load was heavier.

Here: a replay delivered in real time (--replay-realtime), one window of 11 channels
(Gangleri's scan plan has 11), a handshake transmission every 30 s on one of them, and
an ale-engine that decodes no faster than PACE x real time (--pace), standing in for a
loaded engine host. One window, so a visit ending early leaves no air unheard: the next
visit is the same window.

Checks:
  - every visit that does not overlap a transmission (a call holds its window, rightly)
    ends within DWELL + cap + SLACK_S seconds of the radio's time (by the scanner's own -v
    window lines), and the mean of those stays under DWELL + cap + 0.5 s;
  - no word comes out twice or that a local-only run of the same replay did not find, and
    every word comes from the engine: it decodes all it was sent, however far behind.
  It prints, and does not fail on, the reference words missing: while the engine is behind,
  the scanner cannot see a call in the audio the engine has not reached, so a visit ended on
  the radio's time can split one (the engine's decoders start fresh at each visit). That is
  the price of a bounded dwell; an unbounded one, on 28e8653, lost words too.

  dwell_bound_test.py [BUILD_DIR] [--minutes M]     (default build/, 5 minutes)

Exit 0 when every check passes, 1 otherwise. Takes M minutes plus the engine's catch-up.
Test-only frequencies.
"""
import argparse
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine_reconnect_test import compare, free_port, words  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RATE, CENTER_KHZ = 80000, 5000
DIALS_KHZ = [4975, 4980, 4985, 4990, 4995, 5000, 5005, 5010, 5015, 5020, 5025]
SIG_KHZ = 5010
T0 = 1700000000
DWELL, HOLD = 2.0, 1.0
ENGINE_LAG_CAP = 5.0   # ale-scan's --engine-lag-cap default
SLACK_S = 1.5          # a hold on reported activity, and block granularity
PACE = 0.9


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("build", nargs="?", default=str(ROOT / "build"))
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--pace", type=float, default=PACE, help="the engine's pace (x real time)")
    ap.add_argument("--cap", type=float, help="pass --engine-lag-cap S to ale-scan (default: its own)")
    ap.add_argument("--no-dwell-check", action="store_true", help="measure only (a build without the cap)")
    a = ap.parse_args()
    build = Path(a.build)
    secs = int(a.minutes * 60)
    vdir = ROOT / "sources" / "external" / "wave-owl__ale-core" / "vectors"
    if not vdir.exists() and not (ROOT / "sources").exists():  # the public tree has no sources/
        print("dwell_bound_test: NOT RUN: sources/ not present (the wave-owl vectors are under it)")
        return 2
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory() as d:
        iq, plan = os.path.join(d, "x.cs16"), os.path.join(d, "x.plan")
        starts = list(range(10, secs - 15, 30))
        sig = [f"{vdir / 'handshake.wav'}:{SIG_KHZ}:-30:{s}" for s in starts]
        subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), iq, "--rate", str(RATE),
                        "--center-khz", str(CENTER_KHZ), "--secs", str(secs), *sig],
                       capture_output=True, text=True, check=True)
        Path(plan).write_text(f"rate {RATE}\nbw_khz 60\ndwell {DWELL}\n"
                              f"window {CENTER_KHZ * 1000} {' '.join(str(k * 1000) for k in DIALS_KHZ)}\n")
        base = [build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}", "--cycles", "0",
                "--offsets", "0", "--threads", "2", "--hold-secs", str(HOLD)]
        ref = words(subprocess.run(base, capture_output=True, text=True).stdout)
        check(f"local-only reference run: {len(ref)} words", len(ref) >= 22 * len(sig) * 0.9)

        port = free_port()
        engine = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "2",
                                   "--pace", str(a.pace)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.05)
        t_start = time.monotonic()
        cap = ENGINE_LAG_CAP if a.cap is None else a.cap
        scan = subprocess.run(base + ["--replay-realtime", "-v", "--engine", f"127.0.0.1:{port}"]
                              + ([] if a.cap is None else ["--engine-lag-cap", str(a.cap)]),
                              capture_output=True, text=True, timeout=secs * 3 + 300)
        took = time.monotonic() - t_start
        engine.terminate()
        engine.wait(timeout=30)
        got = words(scan.stdout)
        vis = [float(m[1]) for l in scan.stderr.splitlines()
               for m in [re.match(r"ale-scan: window \d+ \([^)]*\) ([\d.]+) s", l)] if m]
        last = vis[:-1]  # the last visit ends at the end of input
        # Visit lengths by minute of the run, and the visits clear of any transmission
        # (handshake.wav is 12.3 s; HOLD after it).
        by_min, t, quiet = {}, 0.0, []
        for v in last:
            by_min.setdefault(int(t // 60), []).append(v)
            if not any(t < s0 + 12.3 + HOLD and s0 < t + v for s0 in starts):
                quiet.append(v)
            t += v
        print(f"     {len(vis)} visits in {took:.0f} s; longest by minute: "
              f"{[round(max(v), 1) for _, v in sorted(by_min.items())]}")
        limit = DWELL + cap + SLACK_S
        mean = sum(last) / len(last) if last else 0
        qmean = sum(quiet) / len(quiet) if quiet else 0
        print(f"     MEASURE pace {a.pace} cap {cap}: visits {len(vis)}, mean {mean:.2f} s, longest {max(last or [0]):.1f} s; "
              f"clear of transmissions: {len(quiet)}, mean {qmean:.2f} s, longest {max(quiet or [0]):.1f} s")
        if not a.no_dwell_check:
            check(f"every visit clear of a transmission within {limit:.1f} s (longest {max(quiet or [0]):.1f} s)",
                  quiet and max(quiet) <= limit)
            check(f"their mean under {DWELL + cap + 0.5:.1f} s ({qmean:.2f} s)", quiet and qmean < DWELL + cap + 0.5)
        missing, extra = compare(ref, got)
        print(f"     MEASURE reference words missing: {len(missing)} of {len(ref)} (not a check: see the docstring)")
        check(f"no word doubled or extra ({len(extra)})", not extra)
        check("every word from the engine", got and all(g["engine"] == "remote" for g in got))
        if fails:
            print("\n".join("       | " + l for l in scan.stderr.splitlines()
                            if "engine" in l and "window" not in l)[:3000])
    print("dwell_bound_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
