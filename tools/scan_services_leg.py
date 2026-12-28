#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's scan step: a service turned off on the station's kiosk leaves the scan the scanner reports, and turned
back on rejoins it; the station ends as it began (docs/test-procedure.md, "Choice 6: services leave and rejoin the
scan").

  python3 -I tools/scan_services_leg.py [--bare-from DIR]

T3's SETUP turns services off and never back on, and checks the park, not the scan. docs/station-controller.md,
"Services on and off": the operator's list belongs to the core, which gives it to the controller (services_on); the
controller rebuilds the scanner's plan without a service that is off, and with it again when it is on, and "off and on
again gives back the same plan". On each station in turn, Gangleri then Har:
  1. Read only: the station controller's scan_status. A station with no scanner (no receiver driven by ale-scan) is
     not run, and said so. The scanner must answer and read state scan (read every second up to READY_S), the core's
     services worked are read (SETTINGS' services row), and the scanner's report is kept: the plan it runs, the
     services it scans and each one's channels (service_channels, where the scanner gives them).
  0. First, on each station: a test service an earlier run left installed (a run killed past its restore; the step's
     folder, local/scan-services-test, is its marker) is taken out as in 6, before anything else. The menu runs the
     same as choice 6's first step (--cleanup), before the deploys.
  2. The service to move: a scanned service other than the run's where there is one. With two or more services
     worked, it is turned off and then on again. With only one worked and another the tables allow, the other is
     turned on and then off again. With only one worked and no other table (Alex, 2026-12-07: "All services are
     templates with different values; tests needing several services use AMARS, AFMARS, ARS"), a test service is
     brought in: the first of the template's fixtures (tests/fixtures/test-services) the station has no table of, made
     receive and scan only (test_table: transmit false, no automatic mode, no Step 0, no identity, no park channel,
     its plan and data under the step's folder in the station's local/, never the store). Through the station's
     table path, as the deploy installs a table: its table and channel table by sudo -n install root:root 0644 into
     the services and channel table directories, checked by the station's loader and the core's --check-services,
     then gale-rx and the core restarted (gale-key is not: it has no table for the service, and the table refuses every
     key as receive only). The scanner is not restarted: a scanner started without the service takes it in when it is
     turned on at the kiosk, through the controller (tools/scan_driver.py restarts it), and that is part of what is
     checked. It is then turned on and off again as in 3 and 4, and taken out (6).
  6. A test service, whatever happened: turned off on the kiosk if it is on, its files taken out, gale-rx, the core
     and the scanner restarted, the scanner back on its plan and services, and the station's service tables, channel
     tables and scan folder compared file by file (sha256) with the snapshot taken before the install; only then is
     the step's folder removed. TERM, HUP and INT end the run through these restores.
  3. Off, from the kiosk (SETTINGS, s, the services editor, its row, Ctrl+Enter, y, as T3's SETUP turns services off):
     within SETTLE_S the scanner's report must no longer name the service, its channels must be gone from
     service_channels, and every other service scanned before must still be scanned. A MEASURED line gives the time.
  4. On again, the same way: the scanner's report must name the service, with as many channels as before, and run the
     plan it ran before the off (the same list builds the same plan). A MEASURED line gives the time.
  5. Whatever happened: the services worked back to what step 1 read, from the kiosk where they differ, and the scanner
     on the plan it ran in step 1, read back. Anything not back fails the step.
Nothing keys: the scanner only receives.

Exit 0 pass, 1 fail (any check, anything not restored, or no station had a scanner to check), 2 refused before
anything was asked, 3 driver error. It asks nothing (ROADMAP 4.1 rule 13), and prints no call, address or frequency.
"""
import argparse
import datetime
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

PAIR = ("gangleri", "har")
STEP_TITLE = "the scan services step"
CLEANUP_TITLE = "the scan services step's cleanup"
SCAN_DRIVER = "ale-scan"   # tools/scan_driver.py SCAN_DRIVER: the radio table's driver name for the scanner
SCAN_STATE = "scan"        # the scanner's state while it scans (fresh_station.py SCAN_STATE)
WWV_STATE = "wwv"          # the scanner's state inside a WWV block
READY_S = 60               # the scanner to read state scan before anything is asked (ROADMAP 4.1 rule 5)
SETTLE_S = 60              # the scanner's report to follow a change (the controller polls it every 2 s; it swaps
                           # plans between visits, one cycle at most)
PAUSE_S = 1
NOT_FITTED = 4             # a station with no scanner: not run
# A harness fault (choice 6, finding 5: legs stand alone): the step's fixture, not what it tests, failed: the test
# service's install or removal (test_service.py), or a test service an earlier run left that could not be taken out.
# The step prints "HARNESS FAULT <station>: <what>" and exits HARNESS; scripts/test-menu.sh marks the step known broken,
# reads the stations (tools/station_read.py) and goes on when they are in a known state. A failure of what the step
# tests (FAIL, exit 1) outranks it (merge).
HARNESS = 5


def harness(out, station, what):
    """Say a harness fault and return HARNESS."""
    out(f"HARNESS FAULT {station}: {what} (the step's fixture, not what it tests)")
    return HARNESS


def merge(a, b):
    """Two exit codes as one: a failure of what is tested (any code but 0 and HARNESS) outranks a harness fault, which
    outranks a pass."""
    for rc in (a, b):
        if rc and rc != HARNESS:
            return rc
    return a or b
from test_service import RESTART_S  # noqa: E402  (the core and the controller back after a restart)
# The test service's machinery on the station (its folder, the table install, the snapshot and the restore) is
# tools/test_service.py's, shared with the LQA step (tools/lqa_service_leg.py).
from test_service import (  # noqa: E402,F401  (names the step and its tests use)
    CHANNELS_DIR, FIXTURES, RESTART_UNITS, SCANNER_UNITS, SERVICES_DIR, TEST_DIR, TESTSVC_PY, answer, keys_off,
    station_script, test_args, test_candidates, test_table)
import test_service  # noqa: E402


class Refused(Exception):
    """Refused before anything was asked of a station (exit 2)."""


# ---- reads -------------------------------------------------------------------------------------------------------

def scan_view(reply):
    """The scanner's report from the controller's scan_status: {"plan", "state", "services" (sorted), "channels"
    ({service: count}, or None where the scanner gives no service_channels), "reachable", "why"}; None when no
    receiver on the station is driven by ale-scan. Raises RuntimeError when scan_status did not answer ok."""
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise RuntimeError(f"scan_status did not answer ok ({(reply or {}).get('reason') or (reply or {}).get('error')})")
    rx = next((r for r in reply.get("receivers") or [] if isinstance(r, dict) and r.get("driver") == SCAN_DRIVER), None)
    if rx is None:
        return None
    sc = rx.get("scanner") if isinstance(rx.get("scanner"), dict) else {}
    chans = sc.get("service_channels")
    if isinstance(chans, dict):
        chans = {k: v for k, v in chans.items() if isinstance(v, int) and not isinstance(v, bool)}
    else:
        chans = None
    svcs = sc.get("services") if isinstance(sc.get("services"), list) else []
    return {"plan": sc.get("plan") or "", "state": sc.get("state") or "", "reachable": rx.get("reachable") is True,
            "why": rx.get("why") or "", "services": sorted(s for s in svcs if isinstance(s, str)), "channels": chans,
            "worked": {k: (v or {}).get("worked") is True for k, v in (reply.get("services") or {}).items()}}


def channels_of(view, service):
    """The scanner's count of service's channels in its plan: an int, 0 when it names none, or None when the scanner
    gives no service_channels."""
    if view["channels"] is None:
        return None
    return view["channels"].get(service, 0)


def left(view, service, before):
    """Words naming why service has not left the scan, [] when it has: the scanner does not name it, it counts none
    of its channels, and every other service scanned before is still scanned."""
    why = []
    if service in view["services"]:
        why.append(f"the scanner still names {service}")
    n = channels_of(view, service)
    if n:
        why.append(f"the scanner still counts {n} {service} channel(s)")
    gone = [s for s in before["services"] if s != service and s not in view["services"]]
    if gone:
        why.append(f"{', '.join(gone)} left the scan too")
    return why


def joined(view, service, want_n, want_plan=None):
    """Words naming why service has not rejoined the scan, [] when it has: the scanner names it, with want_n channels
    (when known), on want_plan (when given)."""
    why = []
    if service not in view["services"]:
        why.append(f"the scanner does not name {service}")
    n = channels_of(view, service)
    if want_n is not None and n != want_n:
        why.append(f"the scanner counts {n} {service} channel(s), not {want_n}")
    elif want_n is None and n == 0:
        why.append(f"the scanner counts no {service} channel")
    if want_plan is not None and view["plan"] != want_plan:
        why.append(f"the scanner runs {view['plan'] or 'no plan'}, not {want_plan} as before")
    return why


def pick(view, worked, run_service, only=None):
    """(the service to move, "off-on" or "on-off") or (None, why). only: that service and no other (the test
    service, once it is installed)."""
    if only is not None:
        if only not in view["worked"] or not view["worked"][only]:
            return None, f"the controller has no worked table for the test service {only}"
        return only, ("off-on" if only in worked and len(worked) >= 2 else "on-off")
    scanned = [s for s in view["services"] if s in worked]
    if len(worked) >= 2 and scanned:
        others = [s for s in scanned if s != run_service]
        return (others or scanned)[-1], "off-on"
    can = sorted(s for s, w in view["worked"].items() if w and s not in worked)
    if len(worked) == 1 and can:
        return ([s for s in can if s != run_service] or can)[0], "on-off"
    if len(worked) >= 2:
        return None, "the scanner scans none of the services worked"
    return None, "one service is worked and no other service's table allows it to be worked: none can leave the scan"


# ---- one station -------------------------------------------------------------------------------------------------

def wait_view(io, test, cap_s, sleep, clock):
    """The scanner's report read every PAUSE_S until test(view) is [] or cap_s: (view, why, seconds)."""
    t0 = clock()
    while True:
        v = scan_view(io.scan_status())
        why = test(v)
        if not why or clock() - t0 >= cap_s:
            return v, why, clock() - t0
        sleep(PAUSE_S)


def restore(io, before_worked, before, out, sleep, clock):
    """The services worked back, and the scanner on the plan it ran before. 0 or 1."""
    said = []
    try:
        if io.worked() != before_worked:
            said.append(f"the kiosk set the services back (pressed {' '.join(io.pick(before_worked))})")
        v, why, _ = wait_view(io, lambda v: ([] if v["plan"] == before["plan"] else
                                             [f"the scanner runs {v['plan'] or 'no plan'}, not {before['plan']}"])
                              + ([] if v["services"] == before["services"] else
                                 [f"the scanner scans {', '.join(v['services']) or 'nothing'}, not "
                                  f"{', '.join(before['services'])}"]), SETTLE_S, sleep, clock)
        now = io.worked()
        if now != before_worked:
            why.append(f"the services worked read {' '.join(sorted(now))}, not {' '.join(sorted(before_worked))}")
    except Exception as e:  # noqa: BLE001 - reported as not restored
        why = [f"could not be read back: {type(e).__name__}: {e}"]
    if why:
        out(f"FAIL {io.station}: not restored: {'; '.join(why)}"
            f"{' (' + '; '.join(said) + ')' if said else ''}: set the services on its kiosk (SETTINGS, s)")
        return 1
    out(f"PASS {io.station}: restored: services worked {', '.join(sorted(before_worked))}, the scanner on "
        f"{before['plan']}{' (' + '; '.join(said) + ')' if said else ''}")
    return 0


def station_check(io, run_service, out, sleep=time.sleep, clock=time.monotonic, only=None):
    """One station: 0 pass, 1 fail, NOT_FITTED when it has no scanner. With one service worked and no other table
    allowing another, the check runs on a test service installed for it (with_test_service). only: move that
    service and no other."""
    v0, why, waited = wait_view(io, lambda v: [] if v is None or (v["reachable"] and v["state"] == SCAN_STATE)
                                else [f"the scanner reads state {v['state'] or 'none'}"
                                      f"{'' if v['reachable'] else ' (' + (v['why'] or 'not reachable') + ')'}"],
                                READY_S, sleep, clock)
    if v0 is None:
        out(f"{io.station}: not run: no receiver there is driven by {SCAN_DRIVER}")
        return NOT_FITTED
    if why:
        out(f"FAIL {io.station}: the scanner is not scanning within {READY_S} s: {'; '.join(why)}")
        return 1
    before_worked = io.worked()
    svc, how = pick(v0, before_worked, run_service, only)
    if svc is None and only is None and len(before_worked) == 1 and hasattr(io, "test_service"):
        out(f"{io.station}: one service is worked and no other service's table allows another: a test service is "
            f"installed for the check")
        return with_test_service(io, run_service, v0, before_worked, out, sleep, clock)
    if svc is None:
        out(f"{'FAIL ' if only else ''}{io.station}: not run: {how}")
        return 1 if only else NOT_FITTED
    n0 = channels_of(v0, svc)
    out(f"{io.station}: before: services worked {', '.join(sorted(before_worked))}; the scanner on {v0['plan']}, "
        f"scanning {', '.join(v0['services'])}"
        + (f" ({', '.join(f'{s} {n}' for s, n in sorted((v0['channels'] or {}).items()))} channels)"
           if v0["channels"] is not None else "") + f" (state {SCAN_STATE} after {waited:.1f} s)")
    rc = 0
    try:
        if how == "off-on":
            steps = (("off", before_worked - {svc}, lambda v: left(v, svc, v0)),
                     ("on", before_worked, lambda v: joined(v, svc, n0, v0["plan"])))
        else:
            steps = (("on", before_worked | {svc}, lambda v: joined(v, svc, None)),
                     ("off", before_worked, lambda v: left(v, svc, v0) + (
                         [] if v["plan"] == v0["plan"] else
                         [f"the scanner runs {v['plan'] or 'no plan'}, not {v0['plan']} as before"])))
        for word, want, test in steps:
            try:
                keys = io.pick(want)
            except Exception as e:  # noqa: BLE001 - a kiosk walk that fails fails the station; the restore still runs
                out(f"FAIL {io.station}: turning {svc} {word} on the kiosk: {type(e).__name__}: {e}")
                return 1
            v, why, secs = wait_view(io, test, SETTLE_S, sleep, clock)
            out(f"MEASURED {io.station}: {svc} {word} on the kiosk to the scanner's report: {secs:.1f} s")
            if why:
                out(f"FAIL {io.station}: {svc} turned {word} on the kiosk (pressed {' '.join(keys)}), and within "
                    f"{SETTLE_S} s: {'; '.join(why)}")
                rc = 1
                break
            if word == "off":
                out(f"PASS {io.station}: {svc} turned off on the kiosk (pressed {' '.join(keys)}): it left the scan: "
                    f"the scanner runs {v['plan']}, scanning {', '.join(v['services']) or 'nothing'}"
                    + (f", no {svc} channel" if v["channels"] is not None else ""))
            else:
                n = channels_of(v, svc)
                out(f"PASS {io.station}: {svc} turned on on the kiosk (pressed {' '.join(keys)}): it rejoined the "
                    f"scan: the scanner runs {v['plan']}, scanning {', '.join(v['services'])}"
                    + (f", {n} {svc} channel(s)" if n is not None else ""))
    finally:
        rc = restore(io, before_worked, v0, out, sleep, clock) or rc
    return rc


# ---- the test service: brought in for the check, taken out again ----------------------------------------------------

def wait_ready(io, cap_s, sleep, clock):
    """After a restart of the core, the controller and the scanner: the core answers its services row, the kiosk is
    home, and the scanner reads state scan. A scanner reading state wwv is inside a scheduled WWV block (the scanner
    takes it on its own schedule). Alex, 2026-12-10: "waiting 33 min for wwv is not ok unless we needed to test wwv", and
    "Skip it": a block is never waited out. The step's own restarts start past the opening block (test_service's
    one-shot wwv-defer-once); a scanner still found inside a block gets one more restart past it (the station
    script's "unblock"), and the ordinary cap_s starts afresh. "" or why not."""
    t0, why, in_wwv, unblocked = clock(), "", False, False
    while True:
        try:
            io.worked()
            break
        except Exception as e:  # noqa: BLE001 - not up yet: read again until cap_s
            why = f"the core does not answer: {type(e).__name__}: {e}"
        if clock() - t0 >= cap_s:
            return why
        sleep(PAUSE_S)
    try:
        io.home()
    except Exception as e:  # noqa: BLE001 - reported
        return f"the kiosk did not come home: {type(e).__name__}: {e}"
    while True:
        try:
            v = scan_view(io.scan_status())
            if v is None or (v["reachable"] and v["state"] == SCAN_STATE):
                return ""
            why = f"the scanner reads state {v['state'] or 'none'}{'' if v['reachable'] else ' (not reachable)'}"
            in_wwv = v["reachable"] and v["state"] == WWV_STATE
        except Exception as e:  # noqa: BLE001 - not up yet: read again until cap_s
            why, in_wwv = f"the scanner's report: {type(e).__name__}: {e}", False
        if in_wwv and not unblocked:
            unblocked = True
            r = io.test_service("unblock")
            if not r.get("ok"):
                return f"{why}; its restart past the block failed: {r.get('why')}"
            t0 = clock()   # the restart starts the ordinary cap afresh
            continue
        if clock() - t0 >= cap_s:
            return why
        sleep(PAUSE_S)


def with_test_service(io, run_service, v0, before_worked, out, sleep, clock):
    """The check on a test service: installed through the station's table path (sudo -n install into the services
    and channel table directories, the core's own --check-services, then the controller and the core restarted, as
    the deploy does), checked as any other service (station_check, only it), then taken out and the station read
    back as it was, whatever happened. 0 or 1."""
    try:
        cands = test_candidates()
    except (OSError, ValueError, KeyError) as e:
        return harness(out, io.station, f"no test service to install: {e}")
    r = io.test_service("install", candidates=cands)
    if not r.get("ok"):
        rc = harness(out, io.station, f"the test service was not installed: {r.get('why')}")
        if r.get("touched") and not r.get("undone"):
            return merge(remove_test(io, r.get("service"), v0, before_worked, out, sleep, clock), rc)
        return rc
    svc = r["service"]
    out(f"{io.station}: test service {svc} installed, receive and scan only ({r.get('why')})")
    rc = 1
    try:
        why = wait_ready(io, RESTART_S, sleep, clock)
        if why:
            rc = harness(out, io.station, f"after the test service's install: {why}")
        else:
            rc = station_check(io, run_service, out, sleep, clock, only=svc)
    finally:
        rc = merge(rc, remove_test(io, svc, v0, before_worked, out, sleep, clock))
    return rc


def remove_test(io, svc, v0, before_worked, out, sleep, clock, release=True):
    """The test service out, and the station read back as the step found it: the services worked (turned back on its
    kiosk first, while the core still lists the service), the scanner on the plan and services it ran (when known),
    and the station's service tables, channel tables and scan folder byte for byte as before (the station compares
    each file's sha256 with the snapshot it kept before the install). 0 or 1. release False: the station stays in the
    EMCON that the restart of its core set."""
    said, why = [], []
    try:
        now = io.worked()
        want = set(before_worked) if before_worked is not None else now - {svc}
        if svc in now or now != want:
            said.append(f"the kiosk set the services back (pressed {' '.join(io.pick(want))})")
    except Exception as e:  # noqa: BLE001 - reported; the table still comes out
        why.append(f"the services could not be set back first: {type(e).__name__}: {e}")   # a failure, not a note
    r = io.test_service("remove")
    if not r.get("ok"):
        why.append(f"the remove: {r.get('why')}")
    if r.get("removed") is False:
        out(f"PASS {io.station}: no test service was installed ({r.get('why') or 'nothing to remove'})")
        return 0 if not why else harness(out, io.station, f"the test service's removal: {'; '.join(why)}")
    w = wait_ready(io, RESTART_S, sleep, clock)
    if w:
        why.append(w)

    def back(v):
        if v is None:
            return ["no scanner report"]
        if v0 is None:
            return [f"the scanner still names {svc}"] if svc in v["services"] else []
        return (([] if v["plan"] == v0["plan"] else [f"the scanner runs {v['plan'] or 'no plan'}, not {v0['plan']}"])
                + ([] if v["services"] == v0["services"] else
                   [f"the scanner scans {', '.join(v['services']) or 'nothing'}, not {', '.join(v0['services'])}"]))
    try:
        _, w, _ = wait_view(io, back, SETTLE_S, sleep, clock)
        why += w
        now = io.worked()
        if before_worked is not None and now != set(before_worked):
            why.append(f"the services worked read {' '.join(sorted(now))}, not {' '.join(sorted(before_worked))}")
    except Exception as e:  # noqa: BLE001 - reported as not restored
        why.append(f"could not be read back: {type(e).__name__}: {e}")
    s = io.test_service("settle")
    if not s.get("ok"):
        why.append(f"the station's tables and scan folder are not as before: {s.get('why')}")
    # The core restarted, so the station is in EMCON. The next step transmits.
    if release and io.emcon_released(out):
        why.append("EMCON after the restart is not proved and released")
    extra = f" ({'; '.join(said)})" if said else ""
    if why:
        out(f"FAIL {io.station}: test service {svc} not cleanly removed: {'; '.join(why)}{extra}; the step removes "
            f"it again first next run")
        return harness(out, io.station, f"test service {svc} not cleanly removed")
    out(f"PASS {io.station}: test service {svc} removed: {s.get('why')}{extra}")
    return 0


def cleanup(ios, out=print, sleep=time.sleep, clock=time.monotonic, release=True):
    """A test service an earlier run left installed (a run killed past its restore) taken out first, on each station.
    {station: 0 or 1} for each station that had one."""
    done = {}
    for st in PAIR:
        io = ios[st]
        if not hasattr(io, "test_service"):
            continue
        r = io.test_service("probe")
        if not r.get("ok"):
            done[st] = harness(out, st, f"whether a test service is left from an earlier run cannot be read: "
                                        f"{r.get('why')}")
            continue
        if r.get("marker") is None:
            continue
        svc = r.get("service") or "(none installed)"
        out(f"{st}: a test service from an earlier run is left ({svc}): removed first")
        done[st] = remove_test(io, svc, None, None, out, sleep, clock, release)
    return done


def run(ios, run_service, out=print, sleep=time.sleep, clock=time.monotonic):
    """Each station in turn, after any test service an earlier run left is taken out; the exit code. None checked
    fails."""
    rc, ran = 0, []
    left = cleanup(ios, out, sleep, clock)
    for st in PAIR:
        if left.get(st):
            out(f"{st}: not run: a test service from an earlier run could not be removed")
            rc = merge(rc, HARNESS)
            continue
        out(f"== {st}: a service off and on again, and the scan follows")
        r = station_check(ios[st], run_service, out, sleep, clock)
        if r == NOT_FITTED:
            continue
        ran.append(st)
        rc = merge(rc, r)
    if not ran and rc != HARNESS:
        out("FAIL no station had a scanner and two services to move: the scan was checked on none")
        return 1
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)",
            HARNESS: "harness fault (exit 5)"}.get(value, f"exit {value}")


# ---- the test service on the station -----------------------------------------------------------------------------

# ---- the stations ------------------------------------------------------------------------------------------------

class StationScan:
    """A station's reads and its kiosk walk: the controller's scan_status (read only), the core's services worked
    (read only), and the services editor on its kiosk (agent_walk.kiosk_pick, through its relay)."""

    def __init__(self, io):
        self.io, self.station = io, io.station

    def scan_status(self):
        import agent_walk as aw
        self.io.open()
        return aw.line_call(self.io.ctl, {"cmd": "scan_status"})

    def emcon_released(self, out):
        """After the step's own restart of the core: EMCON proved on, then released on the screen. 0 or 1."""
        import emcon_start
        return emcon_start.station_released(self.io, out)

    def worked(self):
        import agent_walk as aw
        return set((aw.services_now(self.io) or "").split())

    def pick(self, want):
        import agent_walk as aw
        return aw.kiosk_pick(self.io, set(want), out=lambda s: None)

    def home(self):
        import agent_walk as aw
        return aw.kiosk_home(self.io, out=lambda s: None)

    def test_service(self, op, **extra):
        """The station script (test_service.TESTSVC_PY) for op, over ssh (on the station itself, without); its JSON
        answer."""
        return test_service.station_op(self.station, op, local=getattr(self.io, "local", False), **extra)


def main(argv=None):
    import station_read
    import agent_walk as aw
    import fresh_station
    ap = argparse.ArgumentParser(prog="scan_services_leg", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    ap.add_argument("--cleanup", action="store_true",
                    help="only take out a test service an earlier run left on a station (the menu runs it first)")
    a = ap.parse_args(argv)
    try:
        env = fresh_station.t2_env(fresh_station.read_bare(a.bare_from))
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    out = lambda s: print(aw.mask(str(s)), flush=True)  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(REPO, "local", "scan-services-leg", utc)
    os.makedirs(base, exist_ok=True)
    ios, rc = {}, 3
    title = CLEANUP_TITLE if a.cleanup else STEP_TITLE
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
        scans = {st: StationScan(io) for st, io in ios.items()}
        if a.cleanup:
            out(f"== a test service left by an earlier scan step: {PAIR[0]}, then {PAIR[1]}")
            left = cleanup(scans, out=out, release=False)   # before the deploys: nothing transmits
            if not left:
                out("no station had a test service left")
            rc = 1 if any(left.values()) else 0
        else:
            service = env.get("GALE_RT_SERVICE") or aw.rt_service(ios, {})
            out(f"== services leave and rejoin the scan: {PAIR[0]}, then {PAIR[1]} (the run's service: {service})")
            rc = run(scans, service, out=out)
    except Refused as e:
        out(f"refused: {e}")
        rc = 2
    except aw._NoService as e:
        out(f"refused: {e}")
        rc = 2
    except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        out(f"driver error: {type(e).__name__}: {e}")
        rc = 3
    except KeyboardInterrupt as e:
        out(f"FAIL stopped ({e}): every restore that was due has run; a test service it could not take out is taken "
            f"out first next run")
        rc = 1
    finally:
        for io in ios.values():
            io.close()
    out(f"{title}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
