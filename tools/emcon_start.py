#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Each start of the core is in EMCON (radio silence): the proof on a station, and the release by a test.

Alex, 2026-12-28: each restart starts the station in EMCON, and it never goes back to automatic transmission by itself.
A release first tells how many messages wait and which automatic modes are on, and needs a yes (appliance/docs/api.md,
"emcon"). This file has no switch that skips the rule. It is for the stations' own test steps and the test stands. No
installer uses it.

  python3 -I tools/emcon_start.py [--since EPOCH] [--bare-from DIR]
      scripts/test-menu.sh, before the first step that transmits. For each station,
      Gangleri then Har:
      - EMCON on, cause "restart": no standing grant, no key since the core started (gale-key's last key time), and
        nothing sent and no waiting message gone in HOLD_S. The question's facts are logged. Then F11 and y on the
        station's screen, as the operator does it, and status.emcon must read false.
      - EMCON off: accepted only when the core started before --since. A core that started after it and is not in EMCON
        is a FAIL: something released it.
      - EMCON on, cause "operator": refused. A person turned it on, and a test does not turn it off.
      "EMCON READY STATION" is printed for each station that may transmit.
  python3 -I - emcon PORT own|left < tools/emcon_start.py
      The end of a run, on the station itself (test-menu.sh emcon_off). "own": this run had EMCON off, so an EMCON that
      its own EMCON step left on is released by the two calls of the API. "left": this run did not release it, so it
      stays as it is. An EMCON of a restart is never released here.

A step that restarts the core itself (scan services, LQA by service, follow-on) calls station_released() after it.
Test stands with no screen import release(). Exit 0 pass, 1 fail, 2 refused, 3 driver error.
"""
import json
import subprocess
import sys
import time

PAIR = ("gangleri", "har")
HOLD_S = 10       # EMCON holds the queue: nothing may leave in this time
RELEASE_S = 30    # the question closes before the core applies the y
ASKS = 3          # the core asks again when a count or a mode changed
F11_WORDS = "to release it: F11 on the station's screen, read the question, then y"


class NotReleased(RuntimeError):
    """The core did not release EMCON; its words."""


class Refused(RuntimeError):
    """Not a state that a test may change."""


def facts(confirm):
    """The question's facts in words. NotReleased when the core did not give them: never a yes to an unread question."""
    n = {k: (confirm or {}).get(k) for k in ("waiting", "queued", "written", "answers", "timed")}
    modes = (confirm or {}).get("automatic")
    if any(type(v) is not int or v < 0 for v in n.values()) or not isinstance(modes, list) \
            or any(not isinstance(m, dict) or not m.get("mode") for m in modes):
        raise NotReleased("the release question did not give the count and the modes")
    on = ", ".join(str(m["mode"]) + (" (grant)" if m.get("source") == "grant" else "") for m in modes) or "none"
    return (f"{n['waiting']} message(s) wait ({n['queued']} queued, {n['written']} written), {n['answers']} answer(s), "
            f"{n['timed']} timed; automatic modes on: {on}")


def question(ask):
    """The first call: it changes nothing. The reply, with its facts checked, or None when EMCON is off."""
    r = ask({"cmd": "emcon", "on": "N"})
    if r.get("ok") is not True:
        raise NotReleased(f"the core refused: {r.get('error')}")
    if r.get("emcon") is False:
        return None
    if not r.get("prepare_id"):
        raise NotReleased("the release question has no prepare_id")
    facts(r.get("confirm"))
    return r


def release(ask, log, who):
    """The two API calls of a release, for a stand with no screen. Logs the count and the modes that it accepts.
    ask(request) gives the core's reply. NotReleased when EMCON is not off at the end."""
    r = question(ask)
    if r is None:
        log(f"{who}: EMCON is off already")
        return
    for _ in range(ASKS):
        log(f"{who}: EMCON release accepted: {facts(r.get('confirm'))}")
        r = ask({"cmd": "emcon", "on": "N", "prepare_id": r["prepare_id"], "confirm": "Y"})
        if r.get("ok") is not True:
            raise NotReleased(f"the core refused the y: {r.get('error')}")
        if r.get("emcon") is False:
            return
        if r.get("changed") is not True or not r.get("prepare_id"):
            raise NotReleased("the core kept EMCON on after the y")
    raise NotReleased(f"the facts changed {ASKS} times: EMCON is still on")


# ---- the station's own record of its keys ------------------------------------------------------------------------

READ_PY = r'''
import json, os, socket, subprocess, time
out = {"core_start_ns": None, "fitted": os.path.exists("/run/gale-key/key.sock")}
p = subprocess.run(["pgrep", "-x", "-o", "appliance-core"], capture_output=True, text=True).stdout.strip()
if p:
    with open("/proc/%s/stat" % p) as f:
        ticks = int(f.read().rsplit(")", 1)[1].split()[19])
    up = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - ticks * 1000000000 // os.sysconf("SC_CLK_TCK")
    out["core_start_ns"] = time.time_ns() - up
if out["fitted"]:
    s = socket.socket(socket.AF_UNIX); s.settimeout(10); s.connect("/run/gale-key/key.sock")
    s.sendall(b'{"cmd":"status"}\n')
    r = json.loads(s.makefile("r").readline())
    out.update({k: r.get(k) for k in ("ok", "keyed", "last_key_ns", "grants")})
print(json.dumps(out))
'''


def ssh_read(station, run=subprocess.run):
    """A reader of the station's core start and gale-key's status: a dict, or None when it cannot be read."""
    def read():
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station, "python3", "-I", "-"]
        try:
            p = run(argv, input=READ_PY, capture_output=True, text=True, timeout=60)
            r = json.loads((p.stdout or "").strip().splitlines()[-1])
        except (subprocess.TimeoutExpired, ValueError, IndexError):
            return None
        return r if type(r.get("core_start_ns")) is int else None
    return read


def key_problems(rec):
    """Why the station's record does not prove that nothing was keyed since the core started; [] when it does."""
    if rec is None:
        return ["the core's start time or gale-key's status cannot be read"]
    if not rec.get("fitted"):
        return []   # a radio head: the core's own counts are the proof
    n = rec.get("last_key_ns")
    bad = []
    if rec.get("ok") is not True or rec.get("keyed") is not False or type(n) is not int:
        bad.append("gale-key did not report keyed false and its last key time")
    elif n >= rec["core_start_ns"]:
        bad.append("gale-key keyed after the core started")
    if rec.get("grants") != []:
        bad.append("gale-key holds a grant, or its grants are not read")
    return bad


def counts(status):
    """(sent, waiting) of the core's status. RuntimeError when they are not there."""
    v = [status.get(k) for k in ("sent", "queued", "written")]
    if any(type(x) is not int for x in v):
        raise RuntimeError("the core's status has no sent, queued and written counts")
    return v[0], v[1] + v[2]


def prove(io, read, out, sleep=time.sleep):
    """EMCON is on after the restart and nothing was keyed. 0 or 1. It releases nothing."""
    import emcon_leg
    st = io.api({"cmd": "status"})
    bad = [] if st.get("emcon") is True and st.get("emcon_cause") == "restart" else ["EMCON is not on by the restart"]
    bad += key_problems(read())
    bad += emcon_leg.left_on(emcon_leg.core_grants(st), emcon_leg.controller_grants(io), None)
    sent, waiting = counts(st)
    sleep(HOLD_S)
    now = io.api({"cmd": "status"})
    sent2, waiting2 = counts(now)
    if now.get("emcon") is not True:
        bad.append("EMCON went off by itself")
    if now.get("sending") or sent2 != sent or waiting2 < waiting:
        bad.append(f"a message left under EMCON: sent {sent} then {sent2}, waiting {waiting} then {waiting2}")
    rec = read()
    bad += [w for w in key_problems(rec) if w not in bad]
    if bad:
        out(f"FAIL {io.station}: after the restart: {'; '.join(bad)}")
        return 1
    how = "gale-key has no key since the core started" if rec.get("fitted") else \
        "a radio head has no gale-key: the core sent nothing"
    out(f"PASS {io.station}: EMCON is on after the restart, no standing grant, {waiting2} message(s) held for "
        f"{HOLD_S} s; {how}")
    return 0


def after_restart(io, read, walk, out, sleep=time.sleep, clock=time.monotonic):
    """A core that a test restarted, before the test may transmit: the proof, then the release on the station's screen.
    walk() presses F11 and answers y (emcon_leg.KioskWalks.emcon) and returns its words. 0 or 1."""
    if prove(io, read, out, sleep):
        return 1
    asked = question(io.api)
    if asked is None:
        out(f"FAIL {io.station}: one call released EMCON: the core did not ask")
        return 1
    if io.api({"cmd": "status"}).get("emcon") is not True:
        out(f"FAIL {io.station}: the question released EMCON before the y")
        return 1
    out(f"{io.station}: the release question: {facts(asked['confirm'])}")
    said = walk()
    end = clock() + RELEASE_S
    while io.api({"cmd": "status"}).get("emcon") is not False:
        if clock() >= end:
            out(f"FAIL {io.station}: EMCON still on {RELEASE_S} s after F11 and y")
            return 1
        sleep(0.5)
    out(f"PASS {io.station}: released on the screen: {said}")
    return 0


def station_released(io, out):
    """after_restart for a step that restarted the core of a real station itself. 0 or 1; a walk that fails is a FAIL."""
    import emcon_leg
    try:
        return after_restart(io, ssh_read(io.station), lambda: emcon_leg.KioskWalks(io, None).emcon(False), out)
    except Exception as e:  # noqa: BLE001 - reported: the step's own restore still runs
        out(f"FAIL {io.station}: EMCON after the restart: {type(e).__name__}: {e}")
        return 1


def ready(io, read, walk, since, out, sleep=time.sleep, clock=time.monotonic):
    """One station ready to transmit. 0 or 1. Refused when a person turned EMCON on."""
    st = io.api({"cmd": "status"})
    if st.get("ok") is not True or type(st.get("emcon")) is not bool:
        raise Refused(f"{io.station}: the core's status gives no EMCON state")
    if st["emcon"] is False:
        rec = read()
        if rec is None or rec["core_start_ns"] >= since * 1_000_000_000:
            out(f"FAIL {io.station}: EMCON is off, and " + ("the core's start time cannot be read" if rec is None else
                "the core started during this run: each start must be in EMCON until the operator releases it"))
            return 1
        out(f"{io.station}: EMCON is off since before this step")
    elif st.get("emcon_cause") == "operator":
        raise Refused(f"{io.station}: the operator turned EMCON on: a test does not turn it off; {F11_WORDS}")
    elif after_restart(io, read, walk, out, sleep, clock):
        return 1
    out(f"EMCON READY {io.station}")
    return 0


# ---- the end of a run, on the station itself ---------------------------------------------------------------------

def end(ask, own, out):
    """The exit code of the run's end step on one station, with one line out."""
    s = ask({"cmd": "status"})
    if s.get("ok") is not True or type(s.get("emcon")) is not bool:
        out("not read: status did not give EMCON")
        return 1
    if s["emcon"] is False:
        out("EMCON OFF")
        return 0
    cause = s.get("emcon_cause")
    if not own:
        out(f"EMCON ON ({'since the station started' if cause == 'restart' else 'not by this run'}), left on; {F11_WORDS}")
        return 0
    if cause != "operator":
        out(f"EMCON ON: the core started again after this run released it; left on; {F11_WORDS}")
        return 1
    said = []
    try:
        release(ask, said.append, "the run's own EMCON")
    except NotReleased as e:
        out(f"not turned off: {e}")
        return 1
    if ask({"cmd": "status"}).get("emcon") is not False:
        out("EMCON still on after the release")
        return 2
    out("EMCON OFF; " + "; ".join(said))
    return 0


def line_ask(port):
    import socket

    def ask(req):
        with socket.create_connection(("127.0.0.1", port), 15) as s:
            f = s.makefile("rwb")
            f.write(json.dumps(req).encode() + b"\n")
            f.flush()
            line = f.readline()
        return json.loads(line) if line else {"ok": False, "error": "the core closed the connection"}
    return ask


def main(argv=None):
    import argparse
    import datetime
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    import agent_walk as aw
    import emcon_leg
    import fresh_station
    import station_read
    ap = argparse.ArgumentParser(prog="emcon_start", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", type=int, default=0, help="a core started at or after this epoch second must be in EMCON")
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    a = ap.parse_args(argv)
    since = a.since or int(time.time())
    try:
        env = fresh_station.t2_env(fresh_station.read_bare(a.bare_from))
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    out = lambda s: print(aw.mask(str(s)))  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out("== EMCON after a restart: the proof, then the operator's release")
    rc = 0
    for st in PAIR:
        io = None
        try:
            d = os.path.join(os.path.dirname(here), "local", "emcon-start", utc, st)
            os.makedirs(d, exist_ok=True)
            io = aw.StationIO(st, d, ctl=False, **station_read.install_of(aw, st))
            walks = emcon_leg.KioskWalks(io, None)
            one = ready(io, ssh_read(st), lambda w=walks: w.emcon(False), since, out)
        except Refused as e:
            out(f"refused: {e}")
            one = 2
        except NotReleased as e:
            out(f"FAIL {st}: {e}")
            one = 1
        except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            out(f"driver error: {st}: {type(e).__name__}: {e}")
            one = 3
        finally:
            if io is not None:
                io.close()
        rc = rc or one
    return rc


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "emcon" and sys.argv[3] in ("own", "left"):
        try:
            sys.exit(end(line_ask(int(sys.argv[2])), sys.argv[3] == "own", print))
        except (OSError, ValueError) as e:
            print(f"not read: {type(e).__name__}")
            sys.exit(1)
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import leg_stop
    leg_stop.install()
    sys.exit(main())
