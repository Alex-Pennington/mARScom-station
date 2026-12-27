#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Engineering choice e19, the call phase (docs/test-procedure.md, "e19"): stop on a call, and scan again.

scripts/test-menu.sh runs it from saga after the rate phase (tools/jitc_scan.py), only with --with-call har; it is
never run by hand. Both stations are in normal operation and every interlock holds: the call is the station
controller's normal ALE call, placed from the caller's kiosk by tools/ale_leg.py's walk. This module makes no key of
its own. It is apart from jitc_scan.py so that the engineering kiosk's tools do not import the kiosk walk.
"""
import argparse
import datetime
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from jitc_scan import EXIT, FAIL, NM, PASS, TWA_S, overall, scrub, verdict  # noqa: E402

RESUME_WAIT_S = 60.0   # how long the scanner is watched to scan again: the time of this test, not a limit
HOLD_WAIT_S = 15.0



def scanner_now(aw, io):
    """The called station's scanner as its controller reads it: (state, visit number)."""
    reply = aw.line_call(io.ctl, {"cmd": "scan_status"})
    sc = (((reply or {}).get("receivers") or [{}])[0].get("scanner")) or {}
    return sc.get("state"), sc.get("visit")


def held_read(al, io, sleep=time.sleep, clock=time.monotonic):
    """True when the scanner reads held and its visit number stands still."""
    end, prev = clock() + HOLD_WAIT_S, None
    while True:
        state, visit = scanner_now(al.aw, io)
        if state in ("held", "recording") and prev == visit:
            return True
        prev = visit if state in ("held", "recording") else None
        if clock() > end:
            return False
        sleep(2)


def resume_read(al, io, sleep=time.sleep, clock=time.monotonic):
    """Seconds until the scanner reads scan and its visit number moves on, or None within RESUME_WAIT_S."""
    t0, prev = clock(), None
    while clock() - t0 <= RESUME_WAIT_S:
        state, visit = scanner_now(al.aw, io)
        if state == "scan" and prev is not None and visit != prev:
            return clock() - t0
        prev = visit if state == "scan" else None
        sleep(1)
    return None


def call_test(al, ios, caller, called, addrs, out, on_kiosk=None, sleep=time.sleep, clock=time.monotonic):
    """Two calls, one ended by the end key and one left to Twa. al is tools/ale_leg.py. The verdict."""
    on_kiosk = on_kiosk or al.aw.on_kiosk
    names = (f"the scanner stops on a call to this station (A.5.5.3.2)",
             f"the scanner scans again after the link ends by the end key (A.5.5.3.5.1)",
             f"the link ends after Twa {TWA_S:.0f} s with no traffic and the scanner scans again (A.5.5.3.5.2, Table A-XV)")
    done = {}
    linked = [False]

    def mark(i, v, why=""):
        done[i] = verdict(out, v, names[i], why)

    def detail(line):
        out(scrub("  detail: " + al.aw.mask(str(line))))

    def place(pick):
        (state, _line), _keys = on_kiosk(ios[caller],
                                         lambda d: al.aw.ale_call_walk(ios[caller], d, addrs[called], channel=pick))
        linked[0] = state == "linked"
        return linked[0]

    def stopped():
        cues = (ios[called].ctl_status().get("scan_cue") or {}).get("last") or []
        followed = any(e.get("result") == "followed" for e in cues)
        return followed and held_read(al, ios[called], sleep, clock)

    try:
        for st in (caller, called):
            seen, rc = al.answers_read(st, ios, on_kiosk, detail)
            if rc:
                raise al.aw.DriverError(f"{st}: ALE answers could not be read")
            if st == called and al.grant_answer(called, ios, on_kiosk, detail, seen):
                raise al.aw.DriverError(f"{called}: ALE answers could not be turned on")
        pick, _park, _svc, nowhy = al.scan_pick_wait(ios[called], wait_s=600)
        if not pick:
            raise al.aw.DriverError(f"{called}: no channel to call it on: {nowhy}")
        # The first call: ended by the end key.
        if not place(pick):
            raise al.aw.DriverError("the call did not link")
        mark(0, PASS if stopped() else FAIL, "the call linked; scan_cue and scan_status read")
        if al.end_or_twa(caller, called, ios, addrs, on_kiosk, detail):
            mark(1, NM, "the link was not ended by the end key")
        else:
            linked[0] = False
            after = resume_read(al, ios[called], sleep, clock)
            mark(1, PASS if after is not None else FAIL,
                 f"scanning again {after:.0f} s after the end" if after is not None else
                 f"not scanning {RESUME_WAIT_S:.0f} s after the end")
        # The second call: no traffic, no end key.
        if not place(pick):
            raise al.aw.DriverError("the second call did not link")
        t_up, ended, read = clock(), False, ""
        if not stopped():
            mark(0, FAIL, "on the second call the scanner did not hold")
        while clock() - t_up <= TWA_S * 2:
            ended, read = al.twa_end(caller, called, ios, addrs)
            if ended:
                break
            sleep(2)
        if not ended:
            mark(2, FAIL, f"no end on Twa {TWA_S * 2:.0f} s after the link: {al.aw.mask(read)}")
        else:
            linked[0] = False
            took = clock() - t_up
            after = resume_read(al, ios[called], sleep, clock)
            mark(2, PASS if after is not None else FAIL,
                 f"the link ended on Twa, read {took:.0f} s after it linked (the standard gives no tolerance); " +
                 (f"scanning again {after:.0f} s later" if after is not None else
                  f"not scanning {RESUME_WAIT_S:.0f} s later"))
    except KeyboardInterrupt:
        detail("interrupted")
    except al.FAILURES as e:
        detail(al.why(e))
    finally:
        if linked[0]:
            try:  # a link this test made is not left up
                on_kiosk(ios[caller], lambda d: al.aw.ale_end_walk(ios[caller], d, addrs[called]))
            except al.FAILURES as e:
                detail(f"the link was not ended ({al.why(e)}); Twa ends it")
        for i in range(len(names)):
            if i not in done:
                mark(i, NM, "not reached")
    return overall(list(done.values()))


def call_main(a):
    import ale_leg as al
    import fresh_station
    import station_read
    aw = al.aw
    try:
        sets = fresh_station.read_bare(a.bare_from or fresh_station.DEFAULT_BARE)
        env = fresh_station.t2_env(sets)
    except fresh_station.Refused as e:
        print(f"NOT MEASURED: the call phase: refused: {scrub(e)}")
        return EXIT[NM]
    addrs = {st: env.get(f"GALE_RT_{st.upper()}_ADDR") for st in (a.caller, a.called)}
    if not all(addrs.values()):
        print("NOT MEASURED: the call phase: a station has no address in the bare files' T2 environment")
        return EXIT[NM]
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    ios = {}
    try:
        for st in (a.caller, a.called):
            d = os.path.join(REPO, "local", "jitc-scan", "call-" + utc, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
            peer = a.called if st == a.caller else a.caller
            ios[st].peer_addresses = {
                svc: addresses for svc, (_, addresses) in fresh_station.identities(sets[peer])[0].items()
                if addrs[peer] in addresses}
            for addresses in ios[st].peer_addresses.values():
                aw.learn_values(addresses)
        result = call_test(al, ios, a.caller, a.called, addrs, lambda s: print(aw.mask(str(s)), flush=True))
    finally:
        for io in ios.values():
            io.close()
    print(f"e19 call RESULT: {result}")
    return EXIT[result]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="jitc_call.py", description=__doc__.split("\n")[0])
    ap.add_argument("--caller", choices=("har",), default="har")
    ap.add_argument("--called", choices=("gangleri",), default="gangleri")
    ap.add_argument("--bare-from")
    return call_main(ap.parse_args(argv))


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
