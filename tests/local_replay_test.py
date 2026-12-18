#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A file replayed as fast as it reads, decoded here, finds every word in it. Off-air.

Local decoding runs on a thread of its own, behind the loop that reads the source. On a
radio that loop must never wait for it, and decoding that falls LOCAL_MAX_BEHIND_S behind
sheds audio. A file has no radio to hold up: read as fast as it goes, the reader ran far
ahead of the decoders, and past 300 s of backlog every later visit was shed (a19405b: a
10-minute file gave 233 of 440 words). The reader of a file now keeps the decoders in step,
waiting for each block: with a lead of up to 30 s instead, a visit ended up to 30 s past
the decoders' quiet point, mid-call, and a word was split at 7 visit ends (432 of 440).

Here: a SECS-second file (longer than that 300 s), one window of 11 channels, a handshake
transmission (22 words) every 30 s on one of them, ale-scan --replay without
--replay-realtime and without an engine.

Checks: every transmission gives all 22 of its words, nothing is shed.

  local_replay_test.py [BUILD_DIR]      (default build/)

Exit 0 when every check passes, 1 otherwise. A few minutes. Test-only frequencies.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE, CENTER_KHZ, SIG_KHZ, SECS = 80000, 5000, 5010, 600
DIALS_KHZ = [4975, 4980, 4985, 4990, 4995, 5000, 5005, 5010, 5015, 5020, 5025]
T0 = 1700000000
WORDS_PER_CALL = 22  # handshake.wav


def main():
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    vdir = ROOT / "sources" / "external" / "wave-owl__ale-core" / "vectors"
    if not vdir.exists() and not (ROOT / "sources").exists():  # the public tree has no sources/
        print("local_replay_test: NOT RUN: sources/ not present (the wave-owl vectors are under it)")
        return 2
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory() as d:
        iq, plan = os.path.join(d, "x.cs16"), os.path.join(d, "x.plan")
        starts = list(range(10, SECS - 15, 30))
        sig = [f"{vdir / 'handshake.wav'}:{SIG_KHZ}:-30:{s}" for s in starts]
        subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), iq, "--rate", str(RATE),
                        "--center-khz", str(CENTER_KHZ), "--secs", str(SECS), *sig],
                       capture_output=True, text=True, check=True)
        Path(plan).write_text(f"rate {RATE}\nbw_khz 60\ndwell 2\n"
                              f"window {CENTER_KHZ * 1000} {' '.join(str(k * 1000) for k in DIALS_KHZ)}\n")
        r = subprocess.run([build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}",
                            "--t0", str(T0), "--cycles", "0", "--offsets", "0", "--threads", "2"],
                           capture_output=True, text=True, timeout=1800)
        got = [json.loads(l) for l in r.stdout.splitlines() if l.startswith("{")]
        per = [sum(1 for g in got if s <= g["unix"] - T0 < s + 13) for s in starts]
        short = [(s, n) for s, n in zip(starts, per) if n < WORDS_PER_CALL]
        print(f"     {len(got)} words; {len(starts)} transmissions; short: {short[:8]}{' ...' if len(short) > 8 else ''}")
        check(f"ale-scan exit 0 ({r.returncode})", r.returncode == 0)
        check(f"every transmission gives its {WORDS_PER_CALL} words ({len(starts) - len(short)} of {len(starts)})",
              not short)
        check(f"all {WORDS_PER_CALL * len(starts)} words ({len(got)})", len(got) == WORDS_PER_CALL * len(starts))
        shed = [l for l in r.stderr.splitlines() if "not decoded" in l]
        check(f"nothing shed ({len(shed)} shed lines)", not shed)
    print("local_replay_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
