#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-scan rides through a refused retune. Off-air, no radio.

On air at Har (2026-12-05 and 2026-12-09) one USB write in the RSP2's gain programming failed
during a retune, sdrplay_api_Update gave sdrplay_api_HwError, and ale-scan exited 1 on that one
refusal: its launcher then stopped sdrplay.service and systemd restarted both. ale-scan now tries
a refused retune again after 0.25, 0.5, 1, 2 and 4 s, and exits 1 only when the last try is
refused too.

The refusal is made here with --replay: its source opens a window's file at each retune, so a
file that cannot be read refuses that retune, as the radio did. Two windows, the second's file
unreadable at the start:

  A  the file is made readable again after the first refusal: ale-scan takes the retune on a
     later try, finishes its cycles and exits 0, with the second window scanned
  B  the file stays unreadable: ale-scan tries every wait (at least 7.75 s) and then exits 1
  C  the file stays unreadable and a stop (SIGTERM) arrives during the waits: ale-scan ends as
     on any stop, at once and not with 1

  scan_retune_test.py [ALE_SCAN]        (default: build/ale-scan)

Exit 0 when every check passes, 1 otherwise. About 15 s.
"""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE, DWELL, CYCLES = 80000, 1, 3
WIN_A, WIN_B = 5_000_000, 7_000_000
WAITS_S = 0.25 + 0.5 + 1 + 2 + 4


def run(scan, d, case, check):
    fa, fb = os.path.join(d, "a.cs16"), os.path.join(d, "b.cs16")
    samples = RATE * DWELL * 2 * (CYCLES + 2)  # the timeline is shared: every visit moves it on
    for f in (fa, fb):
        Path(f).write_bytes(bytes(samples * 4))
    plan = os.path.join(d, "x.plan")
    Path(plan).write_text(f"service amateur\nrate {RATE}\nbw_khz 60\ndwell {DWELL}\n"
                          f"window {WIN_A} {WIN_A + 10000}\nwindow {WIN_B} {WIN_B + 10000}\n")
    os.chmod(fb, 0)
    p = subprocess.Popen([scan, "--plan", plan, "--replay", f"{WIN_A}={fa}", "--replay", f"{WIN_B}={fb}",
                          "--cycles", str(CYCLES), "--offsets", "0", "--threads", "1", "-v"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    lines, first = [], [None]

    def read():
        for ln in p.stderr:
            lines.append(ln)
            if "cannot open" in ln and first[0] is None:
                first[0] = time.monotonic()
                if case == "A":
                    os.chmod(fb, 0o600)
                elif case == "C":
                    p.send_signal(signal.SIGTERM)

    t = threading.Thread(target=read, daemon=True)
    t.start()
    try:
        rc = p.wait(timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()
        rc = p.wait()
    t.join(5)
    ended = time.monotonic()
    os.chmod(fb, 0o600)
    log = "".join(lines)
    check(f"{case}: the second window's retune was refused", first[0] is not None)
    if case == "A":
        check(f"A: exit 0 (got {rc})", rc == 0)
        check("A: the retune was taken on a later try", "taken on the next try" in log)
        check("A: the second window was scanned", f"({WIN_B / 1e6:.3f} MHz)" in log)
    elif case == "B":
        check(f"B: exit 1 once every try was refused (got {rc})", rc == 1)
        waited = ended - first[0] if first[0] else 0
        check(f"B: it tried for every wait ({waited:.1f} s, at least {WAITS_S - 0.5:.2f})", waited >= WAITS_S - 0.5)
        check("B: each wait was said", log.count("trying again in") == 5)
    else:
        check(f"C: a stop during the waits ends it, not with 1 (got {rc})", rc != 1 and rc >= 0)
        waited = ended - first[0] if first[0] else 99
        check(f"C: at once ({waited:.1f} s)", waited < 3)
    if fails_here(log, rc, case):
        sys.stdout.write("---- ale-scan's stderr, last 15 lines\n" + "".join(lines[-15:]))


def fails_here(log, rc, case):
    return (case == "A" and rc != 0) or (case == "B" and rc != 1) or (case == "C" and rc == 1)


def main():
    scan = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "build" / "ale-scan")
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    if os.geteuid() == 0:
        print("scan_retune_test: SKIP: root reads a file of mode 0")
        return 0
    base = os.environ.get("TMPDIR") or None
    for case in ("A", "B", "C"):
        with tempfile.TemporaryDirectory(dir=base) as d:
            run(scan, d, case, check)
    print("scan_retune_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
