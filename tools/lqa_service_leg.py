#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's LQA step: each station's link quality is kept and reported per service, and a transmission heard in one
service never enters another's scores (docs/test-procedure.md, "Choice 6: LQA by service").

  python3 -I tools/lqa_service_leg.py [--bare-from DIR]

docs/station-controller.md, "Link quality": the scanner's words carry their service, the LQA database keeps each row
under it (tools/lqa_db.py), and every reader asks for one service's rows. The core's heard_stations reads one service
with "service" (the LQA rows tagged with it), and every service without (each row says its own). Choice 6 runs it
last, after the transmit-path steps. First, a test service an earlier run left on a station is taken out (the scan
step's cleanup). Then on each station in turn, through its core:
  1. The services with a table (services_list). Each service's heard_stations, and the one with no service. A station
     where no service's read comes from the LQA database (source "lqa") is not run, with the core's why.
  2. Each service's own read must say that service, and every station heard in it must be scored in that service:
     a row of another service in it fails (the read is not one service's).
  3. Every row of the read with no service must be in its own service's read, heard at the same time: a row the
     station keeps under a service that service's read does not give fails. A row scored in a service with no table
     now is history (a service the station no longer has) and is counted, unless it was heard within FRESH_S: that
     fails.
  4. No station is heard at the same moment (within SAME_S) in two services' reads: one transmission scored in two
     services fails.
  5. The far station, by its address in the run's service (from the bare files, as the ALE leg reads it): heard in the
     run's service, and in no other service's read, since the transmission the step reads (within FRESH_S, or since
     the call of 6).
  6. A station whose core lists one service with a table (the dev stations work one; Alex, 2026-12-07: "tests needing
     several services use AMARS, AFMARS, ARS"; "if the test harness needs to change setup files for a new service
     that's fine") has nothing to keep apart. On the run's scanning station (CALLED, which the ALE leg's scanning call
     calls), the step makes the second service, the smallest real setup in which a transmission in the run's service
     could enter another's scores (Tyr, 2026-12-08):
       a. read only: the scanner scanning, the services worked, and the channel the caller calls on, as the ALE leg
          picks it (ale_leg.scan_pick: an automatic-control channel of the scan that is not the transceiver's park);
       b. a test service (tools/test_service.py, the scan step's machinery: the template's first fixture whose name
          sorts before the run's service, made receive and scan only, never keying) installed through the station's
          table path, on LEND_N channels of the run's service's own channel table on the station, taken at run time,
          never the call's channel or the park. The merged plan gives a dial two services hold to the first by name,
          so while the test service is on it holds those dials and the run's service keeps the rest, the call's
          channel with them. The station snapshots its service tables, channel tables and scan folder (sha256) first.
          gale-rx, the core and the LQA writer (ale-lqa, so the test service's own LQA database is kept) restart;
       c. the test service turned on from the kiosk, if the core did not turn it on at its start; the scanner must name
          it with the lent channels, and the call's channel must still be one of the run's service's;
       d. CALLED's ALE ANSWER granted from its kiosk as the ALE leg grants it (ale_leg.grant_answer): a station with
          answers off answers no call, its controller refusing the scanner's cue. Then the caller keys one ALE call
          to CALLED in the run's service, into the dummy loads, on that channel, from its kiosk, and ends it the
          moment BOOK shows it linked (ale_leg.end_key_link, the ALE leg's own walk). ALE answers go back off after
          the reads when they were off before. The test service keys nothing;
       e. once CALLED's core reads the far station in the run's service since the call (within HEARD_WAIT_S), 1 to 5
          on CALLED, the test service's read among them, with 5 since the call;
       f. whatever happened: the services worked set back from the kiosk, the test service taken out, the readers, the
          scanner and the LQA writer restarted, the scanner back on its plan and services, and the station's tables,
          channel tables and scan folder compared file by file (sha256) with the snapshot. The lent dials go back to
          the run's service with them. TERM, HUP and INT end the run through these restores.
     The other station, working one service too, is not run and says so: the test service and the call are walked on
     CALLED only.
No address, call or frequency is printed: counts, services and channel labels only.

Exit 0 pass, 1 fail (any check, anything not restored, or no station could be checked), 2 refused, 3 driver error. It
asks nothing (ROADMAP 4.1 rule 13).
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
# The ALE leg's scanning call: Har calls, Gangleri scans (scripts/test-menu.sh: ale_leg.py --caller har --called
# gangleri --scanning). The LQA step's call is the same one, on the same pair.
CALLER, CALLED = "har", "gangleri"
STEP_TITLE = "the LQA by service step"
LIMIT = 1000          # heard_stations' most rows (the core's limit)
SAME_S = 1.0          # two services' rows of one station this close are one transmission scored twice
FRESH_S = 3 * 3600    # the run's service heard within this: choice 6's ALE leg keyed a call in it this run
NOT_RUN = 4
ONE_SERVICE = 6       # station_check: the core lists fewer than two services with a table
LEND_N = 2            # the run's service's channels the test service holds while it is on
LQA_UNITS = ("ale-lqa.service",)   # the LQA writer: it follows each worked service's word log from its start
HEARD_WAIT_S = 60    # the far station's call in CALLED's core (the LQA writer closes a transmission 5 s after it)
CALL_SLACK_S = 5      # the call's rows read from this long before it was placed (clocks of saga and the station)
PAUSE_S = 2


def heard_rows(reply):
    """The rows of a heard_stations reply that were heard (last_heard a number): favourites not heard are left out."""
    return [x for x in reply.get("stations") or [] if isinstance(x, dict) and isinstance(x.get("last_heard"), (int, float))
            and not isinstance(x.get("last_heard"), bool) and isinstance(x.get("address"), str)]


def service_names(reply):
    if reply.get("ok") is not True:
        raise RuntimeError("services_list did not answer ok")
    return sorted({x.get("service") for x in reply.get("services") or []
                   if isinstance(x, dict) and isinstance(x.get("service"), str)})


def station_check(io, run_service, peer_addr, out, now=None, since=None):
    """One station's reads; 0 pass, 1 fail, NOT_RUN, ONE_SERVICE (fewer than two services: nothing said). peer_addr:
    the far station's address in run_service. since: the far station's transmissions read from then (the step's own
    call), else within FRESH_S."""
    now = time.time() if now is None else now
    services = service_names(io.api({"cmd": "services_list"}))
    if len(services) < 2:
        return ONE_SERVICE
    per = {}
    for s in services:
        r = io.api({"cmd": "heard_stations", "limit": LIMIT, "service": s})
        if r.get("ok") is not True:
            out(f"FAIL {io.station}: heard_stations in {s} did not answer ok: {r.get('error') or 'no reason'}")
            return 1
        per[s] = r
    from_lqa = [s for s in services if per[s].get("available") is not False and per[s].get("source") == "lqa"]
    if not from_lqa:
        why = "; ".join(f"{s}: {per[s].get('why') or per[s].get('source') or 'not available'}" for s in services)
        out(f"{io.station}: not run: no service's heard stations come from the LQA database ({why})")
        return NOT_RUN
    rc = 0

    def line(ok, words):
        nonlocal rc
        out(f"{'PASS' if ok else 'FAIL'} {io.station}: {words}")
        rc = rc or (0 if ok else 1)

    # 2. each service's own read is that service's only
    for s in services:
        r, rows = per[s], heard_rows(per[s])
        said = r.get("service")
        foreign = [x for x in rows if x.get("service") != s]
        if said != s:
            line(False, f"heard_stations in {s} says service {said!r}: it is not {s}'s read")
        elif foreign:
            others = sorted({str(x.get('service')) for x in foreign})
            line(False, f"{len(foreign)} of the {len(rows)} station(s) in {s}'s own read are scored in "
                        f"{', '.join(others)}: {s}'s read is not {s}'s alone")
        else:
            line(True, f"{s}: {len(rows)} station(s) heard, each scored in {s} only (source {r.get('source')})")
    # 3. every row of the whole read is in its own service's read
    whole = io.api({"cmd": "heard_stations", "limit": LIMIT})
    if whole.get("ok") is not True:
        line(False, f"heard_stations with no service did not answer ok: {whole.get('error') or 'no reason'}")
        return rc
    rows = heard_rows(whole)
    untagged = [x for x in rows if x.get("service") is None]
    gone = [x for x in rows if x.get("service") is not None and x.get("service") not in per]
    unknown = [x for x in gone if x["last_heard"] >= now - FRESH_S]   # history is older: a service no longer here
    lost = [x for x in rows if x.get("service") in per and not any(
        y["address"] == x["address"] and abs(y["last_heard"] - x["last_heard"]) <= SAME_S
        for y in heard_rows(per[x["service"]]))]
    if unknown:
        line(False, f"{len(unknown)} station(s) of the whole read are scored in a service with no table "
                    f"({', '.join(sorted({str(x['service']) for x in unknown}))})")
    if lost:
        line(False, f"{len(lost)} station(s) the whole read scores in "
                    f"{', '.join(sorted({x['service'] for x in lost}))} are not in that service's own read")
    if not unknown and not lost:
        old = len(gone)
        line(True, f"the whole read's {len(rows) - len(untagged) - old} station(s) scored in a service are each in "
                   f"that service's own read{f'; {len(untagged)} from before services carry none' if untagged else ''}"
                   + (f"; {old} last heard over {FRESH_S // 3600} h ago in a service with no table now "
                      f"({', '.join(sorted({str(x['service']) for x in gone}))}), history" if old else ""))
    # 4. no transmission scored in two services
    twice = []
    for i, s1 in enumerate(services):
        for s2 in services[i + 1:]:
            n = sum(1 for x in heard_rows(per[s1]) for y in heard_rows(per[s2])
                    if x["address"] == y["address"] and abs(x["last_heard"] - y["last_heard"]) <= SAME_S)
            if n:
                twice.append(f"{s1} and {s2}: {n}")
    if twice:
        line(False, f"station(s) heard at the same moment in two services, one transmission scored twice: "
                    f"{'; '.join(twice)}")
    else:
        line(True, f"no station is heard at the same moment in two services ({', '.join(services)})")
    # 5. the far station's run-service transmissions: heard in the run's service, and in no other
    start = now - FRESH_S if since is None else since
    when = f"within {FRESH_S // 3600} h" if since is None else "since the step's call"
    if run_service in from_lqa:
        seen = [x["last_heard"] for x in heard_rows(per[run_service]) if x["address"] == peer_addr]
        age = now - max(seen) if seen else None
        if age is None or max(seen) < start:
            line(False, f"the far station is {'not heard' if age is None else f'last heard {age / 3600:.1f} h ago'} "
                        f"in {run_service}: nothing {when}, though "
                        + (f"choice 6's ALE leg keyed its {run_service} call this run" if since is None else
                           f"its {run_service} call was keyed then"))
        else:
            line(True, f"the far station is heard in {run_service}, {max(age, 0):.0f} s before this read")
            out(f"MEASURED {io.station}: the far station last heard in {run_service}: {max(age, 0):.0f} s before "
                f"this read")
        crossed = sorted(s for s in services if s != run_service and any(
            x["address"] == peer_addr and x["last_heard"] >= start for x in heard_rows(per[s])))
        if crossed:
            line(False, f"the far station's {run_service} address is heard in {', '.join(crossed)} {when}: its "
                        f"{run_service} transmissions entered {', '.join(crossed)}'s scores")
        else:
            line(True, f"the far station's {run_service} address is in no other service's scores "
                       f"({', '.join(s for s in services if s != run_service)})")
    else:
        out(f"{io.station}: {run_service}'s heard stations are not from the LQA database here "
            f"(source {per[run_service].get('source') if run_service in per else 'none'}): the far station not read")
    return rc


def run(ios, run_service, addrs, out=print, now=None, scans=None, call=None, sleep=time.sleep, clock=time.monotonic,
        answers=None):
    """Each station in turn; the exit code. None checked fails. addrs: each station's address in run_service. scans
    ({station: scan_services_leg.StationScan}) and call (CALLER keys its call: (rc, linked)): the lent test service
    of 6 on CALLED, when its core lists one service; without them it is not made."""
    import scan_services_leg as ssl
    rc, ran = 0, []
    if scans:
        left = ssl.cleanup(scans, out, sleep, clock)
        if any(left.values()):
            return ssl.harness(out, ", ".join(st for st, v in left.items() if v),
                               "a test service from an earlier run could not be removed: the step is not run")
    for st in PAIR:
        out(f"== {st}: LQA kept and reported per service")
        peer = next(p for p in PAIR if p != st)
        r = station_check(ios[st], run_service, addrs[peer], out, now)
        if r == ONE_SERVICE:
            if st == CALLED and scans and call is not None:
                out(f"{st}: its core lists one service with a table: a test service is lent channels of "
                    f"{run_service} for the step, and {CALLER} keys one {run_service} call")
                r = with_lent_service(ios[st], scans[st], run_service, addrs[peer], out, call, sleep, clock, answers=answers)
            else:
                out(f"{st}: not run: its core lists one service with a table: nothing to keep apart"
                    + (f" (the test service and the call are walked on {CALLED}, the run's scanning station)"
                       if st != CALLED else ""))
                r = NOT_RUN
        if r == NOT_RUN:
            continue
        ran.append(st)
        rc = ssl.merge(rc, r)
    if not ran and rc != ssl.HARNESS:
        out("FAIL no station's core reads an LQA database of two or more services: LQA by service was checked on none")
        return 1
    return rc


# ---- 6. the lent test service and the call --------------------------------------------------------------------

def auto_labels(view_reply):
    """The labels of the scan's automatic-control channels (the scanner's trim_channels), from scan_status."""
    rx = next((r for r in (view_reply or {}).get("receivers") or [] if isinstance(r, dict)
               and r.get("driver") == "ale-scan"), {})
    sc = rx.get("scanner") if isinstance(rx.get("scanner"), dict) else {}
    return [c for c in sc.get("trim_channels") or [] if isinstance(c, str) and c]


def far_heard(io, run_service, peer_addr, since):
    """The far station's newest last_heard in run_service's read, when at or after since; else None."""
    r = io.api({"cmd": "heard_stations", "limit": LIMIT, "service": run_service})
    seen = [x["last_heard"] for x in heard_rows(r) if x["address"] == peer_addr] if r.get("ok") is True else []
    return max(seen) if seen and max(seen) >= since else None


def with_lent_service(io, sc, run_service, peer_addr, out, call, sleep=time.sleep, clock=time.monotonic,
                      wall=time.time, pick_fn=None, answers=None):
    """6 on CALLED: the test service lent channels of run_service, turned on, one call in run_service from CALLER, the
    reads, and the station back as it was, whatever happened. io: the station's StationIO (its core and controller),
    sc: its scan_services_leg.StationScan. answers: the station's ALE ANSWER (KioskAnswers), granted for the call and
    turned off after it when it was off before. 0 or 1."""
    import ale_leg
    import scan_services_leg as ssl
    import test_service as ts
    st = io.station
    v0, why, _ = ssl.wait_view(sc, lambda v: [] if v is None or (v["reachable"] and v["state"] == ssl.SCAN_STATE)
                               else [f"the scanner reads state {v['state'] or 'none'}"], ssl.READY_S, sleep, clock)
    if v0 is None:
        out(f"FAIL {st}: no receiver there is driven by {ssl.SCAN_DRIVER}: no scanner to lend channels to")
        return 1
    if why:
        out(f"FAIL {st}: the scanner is not scanning within {ssl.READY_S} s: {'; '.join(why)}")
        return 1
    before_worked = sc.worked()
    try:
        pick, park, _svc, nowhy = (pick_fn or ale_leg.scan_pick)(io)
    except Exception as e:  # noqa: BLE001 - a read that fails fails the station; nothing was changed
        out(f"FAIL {st}: the channel to call on could not be read: {type(e).__name__}: {e}")
        return 1
    if not pick:
        out(f"FAIL {st}: no channel to call it on: {nowhy}")
        return 1
    keep = [pick] + ([park] if park and park != pick else [])
    out(f"{st}: before: services worked {', '.join(sorted(before_worked))}; {CALLER} calls on {pick}"
        + (f", the transceiver parked on {park}" if park else "") + f": both stay {run_service}'s")
    try:
        cands = ts.test_candidates()
    except (OSError, ValueError, KeyError) as e:
        return ssl.harness(out, st, f"no test service to install: {e}")
    r = sc.test_service("install", candidates=cands, take_from={"service": run_service, "exclude": keep, "n": LEND_N},
                        install_user_units=list(LQA_UNITS))
    if not r.get("ok"):
        rc = ssl.harness(out, st, f"the test service was not installed: {r.get('why')}")
        if r.get("touched") and not r.get("undone"):
            return ssl.merge(ssl.remove_test(sc, r.get("service"), v0, before_worked, out, sleep, clock), rc)
        return rc
    svc, lent = r["service"], list(r.get("lent") or [])
    out(f"{st}: test service {svc} installed, receive and scan only, lent {len(lent)} {run_service} channel(s) "
        f"({', '.join(lent)}) ({r.get('why')})")
    rc = 1
    try:
        rc = lent_check(io, sc, run_service, peer_addr, svc, lent, pick, before_worked, out, call, sleep, clock, wall,
                        answers)
    finally:
        rc = ssl.merge(rc, ssl.remove_test(sc, svc, v0, before_worked, out, sleep, clock))
    return rc


def lent_check(io, sc, run_service, peer_addr, svc, lent, pick, before_worked, out, call, sleep, clock, wall,
               answers=None):
    """c to e of 6, with the test service installed. 0 or 1."""
    import scan_services_leg as ssl
    st = io.station
    why = ssl.wait_ready(sc, ssl.RESTART_S, sleep, clock)
    if why:
        out(f"FAIL {st}: after the test service's install: {why}")
        return 1
    want = set(before_worked) | {svc}
    if sc.worked() != want:
        try:
            keys = sc.pick(want)
        except Exception as e:  # noqa: BLE001 - a kiosk walk that fails fails the station; the restore still runs
            out(f"FAIL {st}: turning {svc} on on the kiosk: {type(e).__name__}: {e}")
            return 1
        said = f"turned on on the kiosk (pressed {' '.join(keys)})"
    else:
        said = "on since the core's start"

    def ready(v):
        bad = ssl.joined(v, svc, len(lent))
        if run_service not in v["services"]:
            bad.append(f"the scanner does not name {run_service}")
        return bad
    v, why, secs = ssl.wait_view(sc, ready, ssl.SETTLE_S, sleep, clock)
    if why:
        out(f"FAIL {st}: {svc} {said}, and within {ssl.SETTLE_S} s: {'; '.join(why)}")
        return 1
    autos = auto_labels(sc.scan_status())
    if pick not in autos:
        out(f"FAIL {st}: with {svc} on, {pick} is no longer one of the scan's automatic-control channels: the call "
            f"would not be on a {run_service} channel")
        return 1
    out(f"PASS {st}: {svc} {said}: the scanner runs {v['plan']}, scanning {', '.join(v['services'])}"
        + (f", {ssl.channels_of(v, svc)} {svc} channel(s)" if ssl.channels_of(v, svc) is not None else "")
        + f"; {pick} is still {run_service}'s")
    out(f"MEASURED {st}: {svc} on to the scanner's report: {secs:.1f} s")
    # The call is answered only under the ale grant: without it the controller refuses the scanner's cue ("no
    # standing grant for ale"). Granted after the restarts above, since a radio head keeps it in memory only.
    if answers is None:
        out(f"FAIL {st}: no way to grant its ALE ANSWER: the call would not be answered")
        return 1
    if sc.emcon_released(out):   # the core restarted for the service: no grant is possible in EMCON
        return 1
    was_on, grc = answers.grant()
    if grc:
        out(f"FAIL {st}: ALE ANSWER not granted: the {run_service} call would not be answered")
        return 1
    rc = 1
    try:
        rc = call_and_read(io, run_service, peer_addr, pick, out, call, sleep, clock, wall)
    finally:
        if not was_on:
            ok, words = answers.off()
            out(f"{'PASS' if ok else 'FAIL'} {st}: ALE answers back off, as the step found them: {words}")
            rc = rc if ok else 1
    return rc


def call_and_read(io, run_service, peer_addr, pick, out, call, sleep, clock, wall):
    """d and e of 6: the call, then the reads. 0 or 1."""
    st = io.station
    t_call = wall()
    try:
        crc, linked = call(pick)
    except Exception as e:  # noqa: BLE001 - the call's walk failed; the restore still runs
        out(f"FAIL {CALLER}: the {run_service} call to {st}: {type(e).__name__}: {e}")
        return 1
    if linked is None:   # the call did not link and that is link quality: the step logged it (#190); nothing to read
        return crc
    if not linked:
        out(f"FAIL {CALLER}: the {run_service} call to {st} did not link: nothing to read")
        return 1
    since = t_call - CALL_SLACK_S
    t0 = clock()
    heard = far_heard(io, run_service, peer_addr, since)
    while heard is None and clock() - t0 < HEARD_WAIT_S:
        sleep(PAUSE_S)
        heard = far_heard(io, run_service, peer_addr, since)
    if heard is None:
        out(f"FAIL {st}: its core does not read the far station in {run_service} within {HEARD_WAIT_S} s of the "
            f"call")
    else:
        out(f"MEASURED {st}: the call placed to the far station read in {run_service}'s LQA: {heard - t_call:.0f} s "
            f"after the call was placed (its last transmission's end)")
    rc = station_check(io, run_service, peer_addr, out, now=wall(), since=since)
    if rc == ONE_SERVICE:
        out(f"FAIL {st}: its core still lists one service with the test service installed")
        rc = 1
    elif rc == NOT_RUN:
        rc = 1
    return rc or crc or (1 if heard is None else 0)


class KioskAnswers:
    """CALLED's ALE ANSWER, as the ALE leg grants it: SETTINGS read, then STEPS from its kiosk where it reads off
    (ale_leg.answers_read, grant_answer); off again through the core, read back (rlsu_leg.ale_off_verify)."""

    def __init__(self, st, ios, on_kiosk, out):
        self.st, self.ios, self.on_kiosk, self.out = st, ios, on_kiosk, out

    def grant(self):
        """(whether it read ON before, 0) once granted; (None, the exit) when not."""
        import ale_leg
        seen, rc = ale_leg.answers_read(self.st, self.ios, self.on_kiosk, self.out)
        if rc:
            return None, rc
        return seen == "ON", ale_leg.grant_answer(self.st, self.ios, self.on_kiosk, self.out, seen)

    def off(self):
        """(ok, words): ALE answers off through the core, read back from steps."""
        import rlsu_leg
        return rlsu_leg.ale_off_verify(self.ios[self.st])


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)",
            5: "harness fault (exit 5)"}.get(value, f"exit {value}")


def main(argv=None):
    import station_read
    import agent_walk as aw
    import fresh_station
    ap = argparse.ArgumentParser(prog="lqa_service_leg", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    a = ap.parse_args(argv)
    try:
        env = fresh_station.t2_env(fresh_station.read_bare(a.bare_from))
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    addrs = {st: env.get(f"GALE_RT_{st.upper()}_ADDR") for st in PAIR}
    if not all(addrs.values()):
        print(f"refused: no address for {', '.join(st for st, v in addrs.items() if not v)} in the bare files' T2 env")
        return 2
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    out = lambda s: print(aw.mask(str(s)), flush=True)  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(REPO, "local", "lqa-service-leg", utc)
    os.makedirs(base, exist_ok=True)
    import ale_leg
    import scan_services_leg as ssl
    ios, rc = {}, 3
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
        import link_quality as lq
        ale_leg.WATCH = lq.Watch
        scans = {st: ssl.StationScan(io) for st, io in ios.items()}
        service = env.get("GALE_RT_SERVICE") or aw.rt_service(ios, {})

        def call(pick):
            return ale_leg.end_key_link(CALLER, CALLED, ios, addrs, pick, aw.on_kiosk, out)
        out(f"== LQA by service: {PAIR[0]}, then {PAIR[1]} (the run's service: {service})")
        rc = run(ios, service, addrs, out=out, scans=scans, call=call,
                 answers=KioskAnswers(CALLED, ios, aw.on_kiosk, out))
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
    out(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
