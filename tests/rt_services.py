#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1's multi-service case, on the controller stand (tests/rt_stand.py: both stations work the three test services,
SERVICE, SECOND and THIRD, each from an address of its own). tools/agent_walk.py t1 runs it last on that stand, as one
phase (run_multi_service_case). No service is named here: each comes from the stand by its role.

In order, each a PASS or FAIL line:
  1. each station's address in every service, read from its core, is the one the stand gave it, and no two are alike;
  2. the books: A holds B's address in every service, B holds A's in SECOND and THIRD, each in its own service;
  3. the crossing (services.spec.ts, crossingRefused): A's COMPOSE refuses a To line naming B's SERVICE and SECOND
     addresses, before any question, and A's core queues nothing (the core's route refuses a crossing too; the
     screen's refusal comes first, compose/service.ts addressService);
  4. both stations' operators turn the services worked to SECOND alone (SETTINGS, the core's settings_set `services`),
     as a station with no scanner works the service it is parked in: each controller parks on SECOND's park channel,
     and its SECOND send channel is there;
  5. A sends to B in SECOND from the screens, B receipts it from its screens (services.spec.ts, roundTrip one way);
  6. SECOND's own records: A's core holds the message in SECOND from A's SECOND address to B's, receipted by B's
     SECOND address; B's core holds it in SECOND, and its receipt out in SECOND; A's gale-key keyed it in SECOND on
     SECOND's park channel, and nothing in another service; B's controller heard it in SECOND on that channel and gave
     it to the core; A's controller heard the receipt the same way;
  7. THIRD, the cheap check: both stations turned to THIRD alone and parked there, A sends to B in THIRD from the
     screens, B receipts it, and both cores hold the message and its receipt in THIRD, from and to the THIRD addresses;
  8. the services worked put back to all three on each station, read back, and each controller back on SERVICE's park
     with ale-link and the 5066 node up again.
"""
import json
import os
import subprocess
import time

import rt_stand
import mode_table

SPEC = "e2e-roundtrip/services.spec.ts"
CROSSING_TEST = "T1 services: a To line naming two services"
SEND_TEST = "T1 services: A sends to B in the run's service"
PW_TIMEOUT_S = 15 * 60
WAIT_S = 60                 # each wait's cap (ROADMAP 4.1 rule 5)


def log_events(path, skip=0):
    """The JSON-line events of a log after its first skip lines ([] when it cannot be read)."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines[skip:]:
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def log_len(path):
    try:
        with open(path, encoding="utf-8") as f:
            return len(f.read().splitlines())
    except OSError:
        return 0


def heard_in(events, service, channel):
    """The live-burst events of a controller log that went to the core in service on channel."""
    return [e for e in events if e.get("event") == "live-burst" and e.get("ok") is True and e.get("service") == service
            and e.get("channel") == channel and e.get("delivered")]


def keyed_in(events, service):
    """gale-key's key-up records in service."""
    return [e for e in events if e.get("event") == "key-up" and e.get("service") == service]


def message_problems(sent, got, rx_receipt, a_addr, b_addr, service):
    """What differs from a message sent in service from a_addr to b_addr and receipted: sent is A's core's get of it
    (get's messages[0]), got B's core's, rx_receipt B's core's of its receipt out. [] when it is all there."""
    bad = []
    for who, m, d in (("A", sent, "out"), ("B", got, "in")):
        if not m:
            bad.append(f"{who}'s core has no {d} row for it")
            continue
        if m.get("service") != service:
            bad.append(f"{who}'s core holds it in service {m.get('service')!r}, not {service}")
    if sent:
        if sent.get("to") != b_addr:
            bad.append(f"A's core sent it to {sent.get('to')!r}, not {b_addr}")
        if sent.get("from") != a_addr:
            bad.append(f"A's core sent it from {sent.get('from')!r}, not {a_addr}")
        back = sent.get("receipt") or {}
        if sent.get("receipted") is not True or back.get("by") != b_addr:
            bad.append(f"A's core has it receipted {sent.get('receipted')!r} by {back.get('by')!r}, not by {b_addr}")
    if got and got.get("from") != a_addr:
        bad.append(f"B's core has it from {got.get('from')!r}, not {a_addr}")
    if not rx_receipt or rx_receipt.get("service") != service:
        bad.append(f"B's receipt out is in service {(rx_receipt or {}).get('service')!r}, not {service}")
    return bad


def _row(x, id_):
    """get's message (its messages[0]) on station x's core, or None."""
    rep = x.api(cmd="get", id=id_)
    rows = rep.get("messages") if rep.get("ok") else None
    return rows[0] if rows else None


def _list_row(x, direction, id_):
    """The core's list row of id_ in direction on station x (list carries an in row's receipt_id), or None."""
    rep = x.api(cmd="list", dir=direction, include_processed="Y", limit="200")
    return next((m for m in rep.get("messages") or [] if m.get("id") == id_), None)


def run_spec(env, web, rundir, grep, tag):
    """services.spec.ts's test by name: (its exit code or None when it ran out of time, its log)."""
    log = os.path.join(rundir, f"playwright-services-{tag}.log")
    argv = ["npx", "playwright", "test", "-c", "playwright.roundtrip.config.ts", SPEC, "--grep", grep,
            "--workers", "1", "--timeout", str(PW_TIMEOUT_S * 1000)]
    with open(log, "w", encoding="utf-8") as fh:
        try:
            code = subprocess.run(argv, cwd=web, env=env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                  timeout=PW_TIMEOUT_S + 120).returncode
        except subprocess.TimeoutExpired:
            code = None
    return code, log


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def set_services(x, names):
    """The operator's services worked on station x (SETTINGS: settings_set `services`); None or why it failed."""
    rep = x.api(cmd="settings_set", key="services", value=" ".join(names))
    return None if rep.get("ok") else str(rep.get("error") or rep.get("reason") or rep)


def parked_in(x, service):
    """True once x's controller is on service's park channel and its send channel in service is that channel."""
    st = x.ctl({"cmd": "status"})
    park = rt_stand.park_channel(service)
    radio = rt_stand.HEAD_RADIO if x.head else rt_stand.RADIO
    at = next((r for r in st.get("radios") or [] if r.get("radio") == radio), {})
    return (at.get("service") == service and at.get("radioChannel") == park
            and (st.get("send_channel") or {}).get(service) == park)


def wait(cond, cap_s=WAIT_S):
    """True once cond() holds, within cap_s; an exception in cond counts as not yet."""
    end = time.monotonic() + cap_s
    while time.monotonic() < end:
        try:
            if cond():
                return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(0.3)
    return False


def run_case(stand, env, rundir, web, line, address_of):
    """The case on an up stand; every result a PASS or FAIL line. address_of(x, service): (the address x's core
    sends from in service, or None). Returns 0 when every line passed, else 1."""
    a, b = stand.st
    first, second, third = rt_stand.SERVICE, rt_stand.SECOND, rt_stand.THIRD
    name = {sv: rt_stand.display_name(sv) for sv in rt_stand.SERVICES}
    failed = []

    def check(ok, text, why=""):
        line(f"{'PASS' if ok else 'FAIL'} {text}{'' if ok else f': {why}'}")
        if not ok:
            failed.append(text)
        return ok
    addr = {(x.k, sv): rt_stand.address(x.s, sv) for x in (a, b) for sv in rt_stand.SERVICES}
    # 1. the addresses, read back from each core
    for x in (a, b):
        got = {sv: address_of(x, sv) for sv in rt_stand.SERVICES}
        want = {sv: addr[(x.k, sv)] for sv in rt_stand.SERVICES}
        if not check(got == want and len(set(want.values())) == len(want),
                     f"station {x.k.upper()} sends from its own address in each of {', '.join(name[sv] for sv in want)}",
                     f"its core sends from {got}, not {want}"):
            return 1
    # 2. the books
    puts = (*((a, addr[("b", sv)], sv) for sv in rt_stand.SERVICES), *((b, addr[("a", sv)], sv) for sv in (second, third)))
    for x, who, sv in puts:
        rep = x.api(cmd="book_put", name=who, call=who, kind="station", service=sv)
        if not check(rep.get("ok") is True, f"station {x.k.upper()}'s book holds a {name[sv]} station", str(rep.get("error"))):
            return 1
    out = os.path.join(rundir, "services")
    base = dict(env, GALE_A=a.call, GALE_B=b.call, GALE_RT_OUT=out)
    for k in ("GALE_A_RELAY", "GALE_B_RELAY"):
        base.pop(k, None)

    def in_service(sv):
        """The spec's env for a send in sv: each station's address there."""
        return dict(base, GALE_A_ADDR=addr[("a", sv)], GALE_B_ADDR=addr[("b", sv)], GALE_RT_SERVICE=sv)

    def alone(sv):
        """Both stations turned to sv alone, each controller parked on sv's park channel; False when either fails."""
        for x in (a, b):
            why = set_services(x, (sv,))
            if not check(why is None and wait(lambda x=x: parked_in(x, sv)),
                         f"station {x.k.upper()} works {name[sv]} alone: its controller parked on {name[sv]}'s park "
                         f"channel, its {name[sv]} send channel there", why or f"the controller did not park in {name[sv]}"):
                return False
        return True

    def trip(sv):
        """A sends to B in sv from the screens, B receipts it: the message's id, or None."""
        code, log = run_spec(dict(in_service(sv), GALE_RT_CASE_STEP="send"), web, rundir, SEND_TEST, sv)
        r = read_json(os.path.join(out, f"{sv}.json")) or {}
        for s in r.get("steps") or []:
            check(s.get("ok") is True, f"{name[sv]} round trip: {s.get('name')}{': ' + s['note'] if s.get('note') else ''}",
                  s.get("error", ""))
        if r.get("steps"):
            error = next((s.get("error") or s["name"] for s in r["steps"] if not s.get("ok")), None)
            mode_table.record("600S", a.k, code == 0 and r.get("ok") and r.get("id"), error or f"exit {code}")
        if not check(code == 0 and r.get("ok") is True and r.get("id"), f"A sends to B in {name[sv]}, B receipts it",
                     f"playwright exited {code} ({log})"):
            return None
        return r["id"]

    def rows_in(sv, mid):
        """Both cores hold mid and its receipt in sv, from and to sv's addresses."""
        sent, got = _row(a, mid), _row(b, mid)
        rid = (_list_row(b, "in", mid) or {}).get("receipt_id")
        rx_receipt = _row(b, rid) if rid else None
        bad = message_problems(sent, got, rx_receipt, addr[("a", sv)], addr[("b", sv)], sv)
        check(not bad, f"both cores hold {mid} and its receipt in {name[sv]}, from and to the {name[sv]} addresses",
              "; ".join(bad))

    # 3. the crossing, with every service worked
    code, log = run_spec(dict(in_service(second), GALE_RT_CASE_STEP="crossing",
                              GALE_RT_CROSSING_TO=f"{addr[('b', first)]} {addr[('b', second)]}"),
                         web, rundir, CROSSING_TEST, "crossing")
    r = read_json(os.path.join(out, "crossing.json")) or {}
    if not check(code == 0 and r.get("ok") is True, f"A's COMPOSE refuses a To line naming B's {name[first]} and "
                 f"{name[second]} addresses: {r.get('note', '')}", r.get("error") or f"playwright exited {code} ({log})"):
        return 1
    try:
        # 4. SECOND alone worked on both, each controller parked in it
        if not alone(second):
            return 1
        # 5. the send and the receipt, from the screens
        logs = {x.k: {"rx": x.p("priv", "gale-rx.log"), "key": x.p("gk", "state", rt_stand.gale_key.LOG_NAME)}
                for x in (a, b)}
        skip = {(k, n): log_len(p) for k, d in logs.items() for n, p in d.items()}
        mid = trip(second)
        if not mid:
            return 1
        # 6. SECOND's own records
        rows_in(second, mid)
        park = rt_stand.park_channel(second)
        ev = {(k, n): log_events(p, skip[(k, n)]) for k, d in logs.items() for n, p in d.items()}
        keyed = keyed_in(ev[("a", "key")], second)
        check(keyed and all(e.get("channel") == park for e in keyed),
              f"A's gale-key keyed {len(keyed)} time(s) in {name[second]}, each on {name[second]}'s park channel",
              f"{name[second]} key-ups: {[(e.get('channel')) for e in keyed]}")
        other = [e for e in ev[("a", "key")] if e.get("event") == "key-up" and e.get("service") != second]
        check(not other, f"A's gale-key keyed nothing outside {name[second]} during its send",
              f"{len(other)} key-up(s) in {sorted({str(e.get('service')) for e in other})}")
        for k, what in (("b", "the message"), ("a", "the receipt")):
            heard = heard_in(ev[(k, "rx")], second, park)
            check(bool(heard), f"{k.upper()}'s controller heard {what} in {name[second]} on its park channel and gave it "
                  "to the core", f"no live-burst in {name[second]} delivered to the core")
        # 7. THIRD, the cheap check: one message and its receipt, matched in the cores
        if not alone(third):
            return 1
        mid = trip(third)
        if mid:
            rows_in(third, mid)
    finally:
        # 8. every service worked again, read back, each controller back on SERVICE's park with ALE and the node up
        for x in (a, b):
            why = set_services(x, x.s["services"])
            ok = why is None and wait(lambda x=x: parked_in(x, first)
                                      and x.ctl({"cmd": "status"})["ale"]["running"]
                                      and (x.ctl({"cmd": "status"}).get("arq") or {}).get("ready"))
            check(ok, f"station {x.k.upper()} works every service again: parked on the {name[first]} park, ale-link and "
                      "the 5066 node up", why or f"the controller did not come back to the {name[first]} park with ALE "
                      "and the node")
    return 1 if failed else 0
