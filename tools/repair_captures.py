#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Finish captures the engine never closed (it was stopped mid-recording).

Such a capture is a .wav with an empty 44-byte header and no .json sidecar, so anything
that takes only closed pairs, and the health check, leave it lying. For every *.wav in DIR with
no sidecar and not written for --idle-mins: write the RIFF header for the samples that
are there, and a sidecar with the start time from the file name. Both keep the WAV's
last-write time, so a repaired capture is as old as its last sample.

Only regular files are repaired. A symlink is never followed or touched (a symlinked .wav,
dangling or live, is counted as skipped), and a name starting with "." is ignored. A file
that fails is reported on its own line and the rest are still repaired; the exit status
stays 0, so one bad entry never aborts the caller's run. The count line is printed first,
then a line with the symlinks skipped and the failures.

The station image runs this from gale-repair-captures.service on its captures folder.

  repair_captures.py DIR [--idle-mins 10] [--dry-run]
"""
import argparse
import calendar
import json
import os
import stat
import struct
import time

RATE = 8000


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--idle-mins", type=float, default=10)
    ap.add_argument("--dry-run", action="store_true", help="list what would be repaired; change nothing")
    a = ap.parse_args()
    done = skipped = failed = 0
    for name in sorted(os.listdir(a.dir)):
        if not name.endswith(".wav") or name.startswith("."):
            continue
        try:
            r = repair(a, name)
        except Exception as e:  # one bad entry is reported, never fatal to the run
            print(f"failed {name}: {type(e).__name__}")
            failed += 1
            continue
        if r == "symlink":
            skipped += 1
        elif r:
            done += 1
    print(f"{'would repair' if a.dry_run else 'repaired'} {done} unclosed capture(s)")
    print(f"skipped {skipped} symlink(s), {failed} failed")


def repair(a, name):
    """Repair one .wav. Returns "symlink" for a symlink, True when repaired (or, under
    --dry-run, would be), and False when there is nothing to do."""
    wav = os.path.join(a.dir, name)
    side = wav[:-4] + ".json"
    st = os.lstat(wav)
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISREG(st.st_mode):
        return False
    if os.path.lexists(side) or time.time() - st.st_mtime < a.idle_mins * 60:
        return False
    data = st.st_size - 44
    if data <= 0:
        return False
    data -= data % 2
    if a.dry_run:
        print(f"would repair {name}: {data / 2 / RATE:.1f} s")
        return True
    mtime = st.st_mtime
    start = calendar.timegm(time.strptime(name[:16], "%Y%m%dT%H%M%SZ"))
    fd = os.open(wav, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + data) + b"WAVEfmt " +
                struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16) + b"data" + struct.pack("<I", data))
    fd = os.open(side, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    with os.fdopen(fd, "w") as j:
        json.dump({"utc_start_unix": float(start), "seconds": round(data / 2 / RATE, 2), "trigger": "unclosed",
                   "rate": RATE, "repaired": True}, j)
        j.write("\n")
    os.utime(wav, (mtime, mtime), follow_symlinks=False)
    os.utime(side, (mtime, mtime), follow_symlinks=False)
    return True


if __name__ == "__main__":
    main()
