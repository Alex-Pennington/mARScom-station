#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Drain the scanner's output into bounded active and previous logs.

Marking (the station's logs say CUI, Alex 2026-12-08): when the first line run.sh sends is the banner, "CUI" on its
own, marking is on. The banner is then the first line of ale-scan.log and of ale-scan.log.1: written at the top of an
empty or new log, put at the top of an existing log that lacks it (the log is rewritten beside itself and renamed over
it), and written first in every log a rotation starts. A banner already at the top is not written again. With no
banner from run.sh nothing is marked and the logs are as before."""

import os
import re
import shutil
import sys

LIMIT = 50 * 1024 * 1024
CHUNK = 64 * 1024
BANNER = b"CUI\n"  # tools/tester_scan.py MARKING, as run.sh writes it
RUNNER_LINE = re.compile(rb"^\S+ run\.sh: (ale-scan starting|ale-scan exited -?\d+; restarting in 30 s|stopped)\r?\n$")
# ale-scan's source line and its minute line (issue #177): view.py judges from them whether the scanner is listening.
SOURCE_LINE = re.compile(rb"^ale-scan: source \S.*\r?\n$")
MINUTE_LINE = re.compile(rb"^ale-scan: cat-audio: last \d+ s to \S+Z: .*\r?\n$")


def mark(path, banner=BANNER):
    """banner at the top of path: written to an empty or missing file; put before the content of a file that does not
    start with it, by a copy beside it renamed over it. A file already marked is left as it is."""
    try:
        with open(path, "rb") as f:
            if f.read(len(banner)) == banner:
                return
            f.seek(0)
            tmp = path + ".mark.tmp"
            with open(tmp, "wb") as o:
                o.write(banner)
                shutil.copyfileobj(f, o, CHUNK)
        os.replace(tmp, path)
    except FileNotFoundError:
        with open(path, "ab") as o:
            o.write(banner)


def drain(source, path, limit=LIMIT):
    # The newest runner, source and minute lines, written at the head of a new log in that order. A new run's start
    # drops the source line, which is the old run's; the minute line stays: it is the last time the scanner heard.
    markers = {"runner": b"", "source": b"", "minute": b""}
    lines = iter(lambda: source.readline(min(CHUNK, limit)), b"")
    first = next(lines, b"")
    banner = b""
    if first.rstrip(b"\r\n") == BANNER.rstrip(b"\n"):
        banner, first = BANNER, b""
        mark(path)
        if os.path.exists(path + ".1"):
            mark(path + ".1")
    log = open(path, "ab", buffering=0)
    try:
        size = log.tell()
        for chunk in _chain(first, lines):
            kind = ("runner" if RUNNER_LINE.fullmatch(chunk) else "source" if SOURCE_LINE.fullmatch(chunk)
                    else "minute" if MINUTE_LINE.fullmatch(chunk) else None)
            if size and size + len(chunk) > limit:
                log.close()
                os.replace(path, path + ".1")
                log = open(path, "ab", buffering=0)
                size = 0
                if banner:  # a marked log starts with the banner, before anything else
                    log.write(banner)
                    size += len(banner)
                # The local page can still recover the scanner state from the new log.
                for k in ("runner", "source", "minute"):
                    m = markers[k]
                    if m and k != kind and size + len(m) + len(chunk) <= limit:
                        log.write(m)
                        size += len(m)
            log.write(chunk)
            size += len(chunk)
            if kind:
                markers[kind] = chunk
                if kind == "runner" and b"ale-scan starting" in chunk:
                    markers["source"] = b""
    finally:
        log.close()


def _chain(first, rest):
    if first:
        yield first
    yield from rest


if __name__ == "__main__":
    drain(sys.stdin.buffer, "ale-scan.log")
