#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Hold a station's WWV blocks off for one test run, then give them back (choice 6, scripts/test-menu.sh).

  wwv_hold.py hold      write local/scan/wwv-off in this checkout and restart the scanner, so it scans ALE with no
                        WWV block until the hold is released
  wwv_hold.py status    read only: who holds WWV off (no file, this tool's hold, another file) and the scanner's
                        state; tools/station_read.py reads it on each station
  wwv_hold.py release   take that file away when this tool wrote it, and restart the scanner past its opening WWV
                        block (local/scan/wwv-defer-once, as --fresh does), so WWV blocks run again on their schedule

WWV is on at both stations (ROADMAP landing order item 9: --fresh removes local/scan/wwv-off). A WWV block takes the
scanner off the ALE channels for up to 25 min, and a test step that needs the scanner to hear a call (the ALE leg)
finds it reading state wwv, not scan. The scanner's own off switch is the one that holds here: its launcher
(scripts/ale_scan_gangleri.sh) gives ale-scan --no-wwv on every start while local/scan/wwv-off is there, so a restart
by any step keeps the hold. A file with other text is an operator's, or --fresh's own from an earlier time: it is left
alone, and the line says WWV was off already.

The hold's text is HOLD_TEXT. --fresh (tools/fresh_station.py, wwv_on) takes away a file with that text as it does its
own, so a run that was killed before its release leaves nothing that keeps WWV off past the next --fresh.

One line out, and exit 0 when the scanner reads state scan after the restart, 1 when it did not, 2 for bad arguments.
Every exit 0 follows a read of the scanner: a hold that finds an operator's file reads state scan too, and a release
with nothing of this tool's to release reads the scanner and says its state.
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time

WWV_OFF = os.path.join("local", "scan", "wwv-off")
WWV_DEFER_ONCE = os.path.join("local", "scan", "wwv-defer-once")
WWV_DEFER_MINS = 30
HOLD_TEXT = "WWV held off for one test run: tools/wwv_hold.py (choice 6); its release takes this file away\n"
UNIT = "ale-scan.service"
SCAN_STATE = "scan"
WAIT_S = 60


def checkout_of_tool():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def scanner_state(sock_path):
    """The scanner's status state ("scan", "wwv", ...), or None when it cannot be read."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(3)
            c.connect(sock_path)
            c.sendall(b"status\n")
            buf = b""
            while b"\n" not in buf and len(buf) < 1 << 20:
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
    except (OSError, ValueError):
        return None
    return r.get("state") if isinstance(r, dict) and r.get("ok") is True else None


def restart(systemctl):
    r = subprocess.run([*systemctl, "--user", "restart", UNIT], capture_output=True, text=True, timeout=60)
    return "" if r.returncode == 0 else (r.stderr.strip() or f"exit {r.returncode}")


def wait_scan(sock_path, wait_s):
    state = None
    end = time.monotonic() + wait_s
    while True:
        state = scanner_state(sock_path)
        if state == SCAN_STATE:
            return state
        if time.monotonic() >= end:
            return state
        time.sleep(1)


def read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def status(checkout, sock_path):
    """(0, line) read only: the off switch (none, held: this tool's hold, other: an operator's or --fresh's file), the
    one-shot skip file, and the scanner's state; (1, line) when the scanner cannot be read."""
    text = read(os.path.join(checkout, WWV_OFF))
    switch = "none" if text is None else "held" if text == HOLD_TEXT else "other"
    once = "yes" if read(os.path.join(checkout, WWV_DEFER_ONCE)) is not None else "no"
    state = scanner_state(sock_path)
    return (0 if state else 1), "wwv-off %s; defer-once %s; scanner %s" % (switch, once, state or "unreadable")


def run(verb, checkout, systemctl, sock_path, wait_s):
    path = os.path.join(checkout, WWV_OFF)
    if verb == "status":
        return status(checkout, sock_path)
    text = read(path)
    if verb == "hold":
        if text is not None and text != HOLD_TEXT:
            state = wait_scan(sock_path, wait_s)   # no restart here: the scanner is read as it runs
            if state != SCAN_STATE:
                return 1, ("WWV off already (%s is not this tool's file; left as found) but the scanner reads state %s, "
                           "not %s" % (WWV_OFF, state, SCAN_STATE))
            return 0, ("WWV off already: %s is not this tool's file; left as found, and release leaves it; the scanner "
                       "reads state %s" % (WWV_OFF, state))
        if text is None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(HOLD_TEXT)
        why = restart(systemctl)
        if why:
            return 1, "WWV hold written but %s did not restart: %s" % (UNIT, why)
        state = wait_scan(sock_path, wait_s)
        if state != SCAN_STATE:
            return 1, "WWV held off (%s written) but the scanner reads state %s, not %s, %d s after its restart" % (
                WWV_OFF, state, SCAN_STATE, wait_s)
        return 0, "WWV held off for this run (%s written, scanner restarted, state %s)" % (WWV_OFF, state)
    # release
    if text != HOLD_TEXT:
        state = scanner_state(sock_path)   # nothing was released here: say what the scanner reads, and fail if it is silent
        said = "WWV hold not ours or already released: %s %s; left as found" % (
            WWV_OFF, "is another file" if text is not None else "is not there")
        if state is None:
            return 1, "%s, but the scanner cannot be read" % said
        return 0, "%s; the scanner reads state %s" % (said, state)
    try:
        os.unlink(path)
    except OSError as ex:
        return 1, "WWV hold not released: %s: %s" % (path, ex.strerror)
    try:
        once = os.path.join(checkout, WWV_DEFER_ONCE)
        with open(once, "w", encoding="utf-8") as fh:
            fh.write("%d\n" % WWV_DEFER_MINS)
    except OSError:
        pass  # the restart then opens with a WWV block: only a later scan of ALE channels waits
    why = restart(systemctl)
    if why:
        return 1, "WWV hold released (%s removed) but %s did not restart: %s" % (WWV_OFF, UNIT, why)
    state = wait_scan(sock_path, wait_s)
    if state != SCAN_STATE:
        return 1, "WWV hold released but the scanner reads state %s, not %s, %d s after its restart" % (
            state, SCAN_STATE, wait_s)
    return 0, "WWV on again (%s removed, scanner restarted past its opening block, state %s)" % (WWV_OFF, state)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("verb", choices=("hold", "release", "status"))
    ap.add_argument("--checkout", default=checkout_of_tool())
    ap.add_argument("--systemctl", default="systemctl", help="the program to run for systemctl (tests)")
    ap.add_argument("--socket", default=os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid(),
                                                      "ale-scan.sock"))
    ap.add_argument("--wait", type=int, default=WAIT_S)
    a = ap.parse_args(argv)
    rc, line = run(a.verb, a.checkout, a.systemctl.split(), a.socket, a.wait)
    print(line)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
