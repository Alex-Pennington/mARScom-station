#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's EMCON step: radio silence revokes every standing grant, on each station, walked on its own kiosk
(docs/test-procedure.md, "Choice 6: EMCON revokes every grant"). scripts/test-menu.sh runs it after stage 5's step.

  python3 -I tools/emcon_leg.py [--bare-from DIR]

Alex, 2026-12-04 (ROADMAP stage 5's done-when): "EMCON on revokes every grant, checked by a step of choice 6 that is
proved on T1 first". tools/agent_walk.py t1 runs the same station_check on its stand's pages first (--emcon). For each
station in turn, Gangleri then Har:
  1. Read only: EMCON off (status.emcon); the station idle (nothing queued, written, sending or held, no key down), read
     every IDLE_PAUSE_S up to IDLE_S, so no grant made here releases a key; the modes to grant, the run's service
     table's automatic_modes among machine, auto_qsl, routing and ale. A station with no gale-key (a radio head: its
     station controller grants machine, auto_qsl and ale, never routing) has routing named as not granted there.
  2. The grants, each with its own y on the station's kiosk, as an operator gives them: machine mode and auto-QSL in
     BBS-SETUP (tools/standing_leg.py bbs_grant_walk), routing in BBS-ROUTES (o), ALE answers in SETTINGS > STEPS >
     ALE ANSWER (tools/agent_walk.py ale_steps_walk, as --fresh grants it). Read back: the core's own modes
     (status.keying.standing), the station controller's grants as the core reads them from it (status.keying.grants)
     and, where fitted, gale-key's own status.
  3. F11 on the current screen. Every grant must go: none left in the core's status.keying, at
     the station controller or at gale-key, read every 0.5 s up to REVOKE_S (a MEASURED line); on screen, SETTINGS
     reads radio silence ON and ALE answers off, and BBS-SETUP's standing grants line reads none.
     An ALE call prepare must be refused for EMCON, with gale-key idle and its last key timestamp unchanged where fitted.
  4. F11 again must ask to turn EMCON off, still on until y. After y, status.emcon reads false, and still no grant anywhere: EMCON
     off grants nothing back; SETTINGS reads radio silence off and BBS-SETUP's standing grants line none.
     Check SETTINGS e once each way: ON at once with no question, off after y.
  5. Whatever happened: EMCON off through the core if it is still on, every mode off (standing_off), the BBS settings
     (machine mode, Acknowledge, routing) back to what step 1 read; each read back. Anything not back fails the step.
No key goes on the air here: nothing is sent, and a grant is made only on an idle station.

Exit 0 pass, 1 fail (any check, or anything not restored), 2 refused before anything was asked, 3 driver error. It
asks nothing (ROADMAP 4.1 rule 13). No call or address is printed.
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

PAIR = ("gangleri", "har")
ORDER = ("machine", "auto_qsl", "routing", "ale")   # the standing modes, in the order they are granted
MODE_WORDS = {"machine": "machine mode", "auto_qsl": "auto-QSL", "routing": "routing", "ale": "ALE answers"}
HEAD_NEVER = {"routing": "a radio head's station controller grants machine, auto_qsl and ale only"}
CORE_HELD = ("machine", "auto_qsl", "routing")     # modes the core holds; ale granted in STEPS is the controller's
IDLE_S, IDLE_PAUSE_S = 60, 1
REVOKE_S = 30        # gale-key revokes on EMCON every 2 s; the station controller reads gale-key's grants every 5 s
GRANT_S = 60
RESTORE_S = 15
# The kiosk's screens, read by tag (agent_walk's screen block): SETTINGS' radio silence and ALE answers lines by the
# entry their state word draws (parity/Settings.tsx settings-emcon, settings-ale: .on or .off), read back as "ON" or
# "off"; EMCON's questions by their entries (screens/settings/acts.ts askEmcon); BBS-ROUTES by its screen id, its
# routing value by the entry it names (BbsRoutes.tsx routes-routing: bbs-value.on or .off), and its question.
EMCON_OFF_ASKS = ("act.emcon.off.ask", {})
ROUTES_SCREEN = "BBS-ROUTES"
ROUTING_ASKS = ("bbs-acts.ron-question", {})
STEP_TITLE = "the EMCON step"


def emcon_line(text):
    """SETTINGS' radio silence line: "ON", "off", or None when the screen shows none."""
    import agent_walk as aw
    for e in aw.tagged(text, inside="settings-emcon"):
        for tag, got in (("settings-emcon.on", "ON"), ("settings-emcon.off", "off")):
            if e["id"] == tag:
                return got
    return None


def routing_shown(text):
    """BBS-ROUTES' routing value: "ON", "OFF", or None when it shows neither (unknown, or not drawn)."""
    import agent_walk as aw
    e = next(iter(aw.tagged(text, "routes-routing")), None)
    return {"bbs-value.on": "ON", "bbs-value.off": "OFF"}.get(e["id"]) if e else None


class Refused(Exception):
    """Refused before anything was asked of a station (exit 2)."""


# ---- reads -------------------------------------------------------------------------------------------------------

def core_grants(status):
    """{mode: ''} the core holds on: status.keying.standing (the core's own modes, api.md "standing_prepare")."""
    k = (status or {}).get("keying") or {}
    return {m: "" for m in k.get("standing") or [] if isinstance(m, str)}


def grant_modes(entries):
    """The modes of a controller's grants list: entries {"service", "mode"} (gale-rx, gale-key) or bare mode names
    (the core's key_status station.grants as api.md shows it). None when it is not a list (unreadable)."""
    if not isinstance(entries, list):
        return None
    out = set()
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("mode"), str):
            out.add(e["mode"])
        elif isinstance(e, str):
            out.add(e)
    return out


def controller_grants(io):
    """The station controller's grants, as the core reads them from the controller's own status: status.keying.grants,
    [{"service", "mode"}], there only when the core knows them (core api_key.cpp write_keying, grants_known). A set,
    or None when the core gives none (not read). Not key_status station.grants: the core keeps only string entries
    there, and gale-rx's status gives objects, so it reads empty whatever the controller holds."""
    r = io.api({"cmd": "status"})
    return grant_modes(((r.get("keying") or {}) if r.get("ok") is True else {}).get("grants"))


def busy_why(status):
    """What keeps a station from being idle for a grant, from its core's status: [] when idle. A grant on a station
    with traffic written, queued or held would let that traffic key."""
    s = status or {}
    k = s.get("keying") or {}
    why = [f"{n} busy (keyed)" for key, n in (("gale_key", "gale-key"), ("controller", "the station controller"))
           if str(k.get(key) or "") == "busy"]
    if s.get("sending"):
        why.append("sending")
    for key in ("queued", "written", "acks_waiting"):
        v = s.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v:
            why.append(f"{v} {key.replace('_', ' ')}")
    if isinstance(k.get("held"), int) and k["held"]:
        why.append(f"{k['held']} y dialog(s) held")
    return why


def wanted(services_reply, service, status):
    """(the modes to grant, in ORDER; [(mode, why not granted here)]) from the service's automatic_modes."""
    row = next((x for x in services_reply.get("services") or []
                if isinstance(x, dict) and (x.get("service") or x.get("world")) == service), None)
    if not row:
        raise Refused(f"no service {service} in its services_list")
    have = row.get("automatic_modes") or []
    head = ((status or {}).get("keying") or {}).get("gale_key_fitted") is False
    modes, skipped = [], []
    for m in ORDER:
        if m not in have:
            continue
        if head and m in HEAD_NEVER:
            skipped.append((m, HEAD_NEVER[m]))
            continue
        modes.append(m)
    if ("machine" in modes) != ("auto_qsl" in modes):
        raise Refused(f"its {service} table lists one of machine and auto_qsl: BBS-SETUP grants them together")
    if not modes:
        raise Refused(f"its {service} table lists no standing mode")
    return modes, skipped


def left_on(core, ctl, gk, modes=ORDER):
    """Words naming each grant still on: core {mode: service}, ctl and gk sets or None (None: not read)."""
    left = [f"the core: {MODE_WORDS.get(m, m)}" for m in core if m in modes]
    if ctl is None:
        left.append("the station controller: grants not read")
    else:
        left += [f"the station controller: {MODE_WORDS.get(m, m)}" for m in sorted(ctl)]
    if gk is not None:
        if gk is False:
            left.append("gale-key: grants not read")
        else:
            left += [f"gale-key: {MODE_WORDS.get(m, m)}" for m in sorted(gk)]
    return left


def missing_on(modes, core, ctl, gk):
    """Words naming each wanted grant not on where it must be (after the grant walks)."""
    miss = [f"the core: {MODE_WORDS[m]}" for m in modes if m in CORE_HELD and m not in core]
    if ctl is None:
        miss.append("the station controller: grants not read")
    else:
        miss += [f"the station controller: {MODE_WORDS[m]}" for m in modes if m not in ctl]
    if gk is False:
        miss.append("gale-key: grants not read")
    elif gk is not None:
        miss += [f"gale-key: {MODE_WORDS[m]}" for m in modes if m not in gk]
    return miss


def read_bbs(io):
    r = io.api({"cmd": "bbs_get"})
    if r.get("ok") is not True:
        raise RuntimeError(f"{io.station}: bbs_get did not answer ok")
    return {"machine_mode": r.get("machine_mode") is True, "ack": str(r.get("ack") or ""),
            "routing": r.get("routing") is True}


# ---- gale-key's own status, where it is fitted ------------------------------------------------------------------

GK_READ_PY = r'''
import json, os, socket, sys, time
p = "/run/gale-key/key.sock"
if not os.path.exists(p):
    print(json.dumps({"fitted": False})); sys.exit(0)
for _ in range(5):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5); s.connect(p)
        s.sendall(b'{"cmd":"status"}\n'); b = b""
        while b"\n" not in b:
            d = s.recv(65536)
            if not d: break
            b += d
        r = json.loads(b.split(b"\n", 1)[0].decode())
        if r.get("ok") is True:
            print(json.dumps({"fitted": True, "ok": True, "grants": r.get("grants"),
                              "keyed": r.get("keyed"), "last_key_ns": r.get("last_key_ns")})); sys.exit(0)
    except (OSError, ValueError):
        pass
    time.sleep(1)
print(json.dumps({"fitted": True, "grants": None}))
'''


def ssh_gale_key(station, run=subprocess.run):
    """Read gale-key status over ssh, None when absent, False on error."""
    def read():
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station, "python3", "-I", "-"]
        try:
            p = run(argv, input=GK_READ_PY, capture_output=True, text=True, timeout=60)
            rep = json.loads((p.stdout or "").strip().splitlines()[-1])
        except (subprocess.TimeoutExpired, ValueError, IndexError):
            return False
        if rep.get("fitted") is False:
            return None
        return rep
    return read


def key_timestamp(gk):
    """Last key timestamp, only with a positive read of idle from gale-key itself."""
    st = gk() if gk else None
    if not st or st.get("ok") is not True or st.get("keyed") is not False:
        raise RuntimeError("gale-key did not report keyed false")
    n = st.get("last_key_ns")
    if type(n) is not int or n < 0:
        raise RuntimeError("gale-key last key timestamp not read")
    return n


def refused_call(io, service, peer, gk):
    """Only prepare the operator's ALE call. Never confirm it, even on unexpected success."""
    before = key_timestamp(gk) if gk else None
    if io.api({"cmd": "status"}).get("emcon") is not True:
        raise RuntimeError("EMCON not on before the call")
    r = io.api({"cmd": "ale_call_prepare", "service": service, "to": peer})
    after = key_timestamp(gk) if gk else None
    if before != after:
        raise RuntimeError(f"gale-key last key timestamp changed from {before} to {after}")
    if r.get("ok") is not False or "EMCON is on" not in str(r.get("error")) or r.get("keyed"):
        raise RuntimeError("ALE call prepare was not refused for EMCON on")
    return "ALE call prepare refused for EMCON" + (f"; gale-key not keyed, last key timestamp still {after}" if gk else "")


# ---- the walks on the kiosk --------------------------------------------------------------------------------------

class KioskWalks:
    """Each act on the station's kiosk, through its relay (T3) or the stand's page (T1). Each returns its words."""

    def __init__(self, io, service):
        self.io, self.service = io, service

    def _on(self, fn):
        import standing_leg
        return standing_leg.walk_on(self.io, fn)

    def grant_bbs(self):
        import standing_leg
        done, keys = self._on(lambda d: standing_leg.bbs_grant_walk(self.io, d, self.service))
        return f"BBS-SETUP: {'; '.join(done)} (pressed {' '.join(keys)})"

    def grant_ale(self):
        import agent_walk as aw
        got, keys = self._on(lambda d: aw.ale_steps_walk(self.io, d))
        return f"STEPS: ALE ANSWER {got} (pressed {' '.join(keys)})"

    def grant_routing(self):
        import agent_walk as aw
        io = self.io

        def fn(d):
            def steps(press):
                aw._wait_screen(d, aw.on_screen("MAIN", "Operate"), 20, "the kiosk on MAIN, Operate")
                for k, ok, what in (("F8", aw.in_layer("Station setup"), "Station setup"), ("F10", aw.on_screen("MAIN"), "MAIN"),
                                    ("u", aw.on_screen(ROUTES_SCREEN), ROUTES_SCREEN)):
                    press(k)
                    aw._wait_screen(d, ok, 10, what)
                text = aw._wait_screen(d, routing_shown, 15, "BBS-ROUTES' routing line")
                said = []
                if routing_shown(text) == "ON":   # ON with no grant: o turns it OFF at once
                    press("o")
                    aw._wait_screen(d, lambda t: routing_shown(t) == "OFF", 15, "routing to read OFF")
                    said.append("routing was ON with no grant: turned OFF first")
                press("o")
                aw._answer_y(d, press, ROUTING_ASKS)
                end = time.time() + GRANT_S
                while "routing" not in core_grants(io.api({"cmd": "status"})):
                    if time.time() > end:
                        raise aw.DriverError(f"{io.station}: the core to hold the routing grant: not within {GRANT_S} s")
                    time.sleep(0.5)
                aw._wait_screen(d, lambda t: routing_shown(t) == "ON", 15, "routing to read ON")
                said.append("routing ON (y)")
                return said
            return aw._walk(d, steps)
        said, keys = self._on(fn)
        return f"BBS-ROUTES: {'; '.join(said)} (pressed {' '.join(keys)})"

    def emcon(self, on):
        """F11 on the current screen. Only leaving EMCON requires y."""
        import agent_walk as aw

        def fn(d):
            def press(key):
                d.do({"op": "keys", "keys": [key]})

            def confirm(key):
                if self.io.api({"cmd": "status"}).get("emcon") is not True:
                    raise aw.DriverError("EMCON not on before answering the second F11")
                press(key)

            before = not on
            if self.io.api({"cmd": "status"}).get("emcon") is not before:
                raise aw.DriverError("unexpected EMCON state before F11")
            press("F11")
            if on:
                if aw.question_open(d.do({"op": "text", "wait": 1})["text"]):
                    raise aw.DriverError("F11 opened a question")
                return "pressed F11, no question"
            aw._answer_y(d, confirm, EMCON_OFF_ASKS)
            aw._wait_screen(d, lambda t: not aw.question_open(t), 15, "the off question to close")
            return f"second F11: EMCON still on, y to {EMCON_OFF_ASKS[0]}"
        return self._on(fn)

    def settings_emcon(self, on):
        """SETTINGS e; the SETTINGS line read back. ON goes at once, as F11; off asks and needs y. Returns words."""
        import agent_walk as aw
        want = "ON" if on else "off"

        def fn(d):
            def steps(press):
                aw._to_settings(d, press)
                text = aw._wait_screen(d, emcon_line, 15, "SETTINGS' radio silence line")
                if emcon_line(text) == want:
                    raise aw.DriverError(f"SETTINGS reads radio silence {want} before e was pressed")
                press("e")
                if on:
                    if aw.question_open(d.do({"op": "text", "wait": 1})["text"]):
                        raise aw.DriverError("SETTINGS e opened a question")
                else:
                    aw._answer_y(d, press, EMCON_OFF_ASKS)
                aw._wait_screen(d, lambda t: emcon_line(t) == want, 15, f"SETTINGS to read radio silence {want}")
                how = "no question" if on else f"y to {EMCON_OFF_ASKS[0]}"
                return f"SETTINGS e, {how}: radio silence {want}"
            return aw._walk(d, steps)
        said, keys = self._on(fn)
        return f"{said} (pressed {' '.join(keys)})"

    def screen(self, cap_s):
        """The screen's own words, read on SETTINGS and BBS-SETUP within cap_s: {"emcon": "ON"|"off", "ale":
        "ON"|"off"|None (no line: not offered), "grants": BBS-SETUP's standing grants line, "none" when it names none
        (keying.none)}."""
        import agent_walk as aw
        import standing_leg

        def fn(d):
            def steps(press):
                aw._to_settings(d, press)
                text = aw._wait_screen(d, emcon_line, 15, "SETTINGS' radio silence line")
                end = time.time() + aw.ALE_LINE_S
                while not aw.ale_line(text) and time.time() < end:
                    text = d.do({"op": "text", "wait": 1})["text"]
                got = {"emcon": emcon_line(text), "ale": aw.ale_line(text)}
                aw.go_home(d)
                standing_leg.to_bbs_setup(d, press)
                text = aw._wait_screen(d, lambda t: standing_leg.grants_line(t) is not None, cap_s,
                                       "BBS-SETUP's standing grants line")
                line = standing_leg.grants_line(text)
                got["grants"] = "none" if standing_leg.none_line(line) else line   # keying.none: no grant
                return got
            return aw._walk(d, steps)
        got, _keys = self._on(fn)
        return got


# ---- one station -------------------------------------------------------------------------------------------------

def screen_until(walks, ok, cap_s, sleep=time.sleep, clock=time.monotonic):
    """The screen read until ok(it) or cap_s: (the last read, True when ok)."""
    end = clock() + cap_s
    while True:
        got = walks.screen(15)
        if ok(got) or clock() >= end:
            return got, ok(got)
        sleep(1)


def restore(io, before, modes, out, gk=None, sleep=time.sleep, clock=time.monotonic):
    """EMCON off, every mode off, the BBS settings back; each read back. 0 or 1."""
    said = []
    try:
        if io.api({"cmd": "status"}).get("emcon") is not False:
            import emcon_start
            try:
                emcon_start.release(io.api, said.append, "through the core")
            except emcon_start.NotReleased as e:
                said.append(f"EMCON not released: {e}")
        for m in ORDER:
            r = io.api({"cmd": "standing_off", "mode": m})
            if not (r.get("ok") is True and r.get("on") is False):
                said.append(f"standing_off {m}: {r.get('error') or 'not off'}")
        cur = read_bbs(io)
        fix = {k: before[k] for k in ("machine_mode", "routing") if cur[k] != before[k] and not before[k]}
        if before["ack"] and cur["ack"] != before["ack"]:
            fix["ack"] = before["ack"]
        if fix:
            io.api(dict({"cmd": "bbs_set"}, **fix))
        end = clock() + RESTORE_S
        while True:
            st = io.api({"cmd": "status"})
            now = read_bbs(io)
            bad = [] if st.get("emcon") is False else ["EMCON still on"]
            bad += left_on(core_grants(st), controller_grants(io), gk() if gk else None)
            bad += [f"{k} reads {now[k]!r}, not {before[k]!r} as before" for k in before if now[k] != before[k]]
            if not bad or clock() >= end:
                break
            sleep(0.5)
    except Exception as e:  # noqa: BLE001 - reported as not restored
        bad = [f"could not be read back: {type(e).__name__}: {e}"]
    if bad:
        out(f"FAIL {io.station}: not restored: {'; '.join(bad)}{f' ({chr(59).join(said)})' if said else ''}: "
            f"turn radio silence off on its kiosk (SETTINGS e) and the grants off (BBS-SETUP, BBS-ROUTES, SETTINGS a)")
        return 1
    out(f"PASS {io.station}: restored: EMCON off, no standing grant, machine mode "
        f"{'ON' if before['machine_mode'] else 'OFF'}, Acknowledge {before['ack']}, routing "
        f"{'ON' if before['routing'] else 'OFF'} as before")
    return 0


def station_check(io, service, out, peer, walks=None, gk=None, sleep=time.sleep, clock=time.monotonic):
    """One station: the grants, EMCON on revokes every one, EMCON off grants none back, the restore. 0 or 1.
    Raises Refused (before anything was asked) for exit 2. gk: a reader of gale-key's status (None: not fitted)."""
    walks = walks or KioskWalks(io, service)
    st = io.api({"cmd": "status"})
    if st.get("ok") is not True:
        raise Refused(f"{io.station}: the core's status did not answer ok")
    if st.get("emcon") is not False:
        raise Refused(f"{io.station}: EMCON is on already: the grants cannot be given to be revoked")
    if not peer:
        raise Refused(f"{io.station}: no peer address for the ALE call")
    modes, skipped = wanted(io.api({"cmd": "services_list"}), service, st)
    head = (st.get("keying") or {}).get("gale_key_fitted") is False
    read_key = None if head else gk

    def grants():
        if head:
            return None
        r = read_key() if read_key else None
        modes = grant_modes(r.get("grants")) if r and r.get("ok") is True else None
        return False if modes is None else modes

    if grants() is False:
        raise Refused(f"{io.station}: gale-key grants not read")
    for m, why in skipped:
        out(f"{io.station}: {MODE_WORDS[m]} not granted here: {why}")
    t0 = clock()
    while True:
        why = busy_why(io.api({"cmd": "status"}))
        if not why or clock() - t0 >= IDLE_S:
            break
        sleep(IDLE_PAUSE_S)
    out(f"MEASURED {io.station}: idle before the grants: {clock() - t0:.1f} s")
    if why:
        out(f"FAIL {io.station}: not idle within {IDLE_S} s: {', '.join(why)}: a grant could key what is waiting")
        return 1
    before = read_bbs(io)
    out(f"{io.station}: before: machine mode {'ON' if before['machine_mode'] else 'OFF'}, Acknowledge {before['ack']}, "
        f"routing {'ON' if before['routing'] else 'OFF'}; {'a radio head (no gale-key)' if head else 'gale-key fitted'}")
    rc = 0
    try:
        # 2. the grants, each with its own y
        try:
            if "machine" in modes:
                out(f"PASS {io.station}: {walks.grant_bbs()}")
            if "routing" in modes:
                out(f"PASS {io.station}: {walks.grant_routing()}")
            if "ale" in modes:
                out(f"PASS {io.station}: {walks.grant_ale()}")
        except Exception as e:  # noqa: BLE001 - a grant that fails fails the station; the restore still runs
            out(f"FAIL {io.station}: a grant: {type(e).__name__}: {e}")
            return 1
        end = clock() + GRANT_S
        while True:   # the controller's copy of gale-key's grants follows within its 5 s read
            miss = missing_on(modes, core_grants(io.api({"cmd": "status"})), controller_grants(io), grants())
            if not miss or clock() >= end:
                break
            sleep(0.5)
        if miss:
            out(f"FAIL {io.station}: granted on the kiosk and not held: {'; '.join(miss)}")
            return 1
        words = ", ".join(MODE_WORDS[m] for m in modes)
        out(f"PASS {io.station}: held in the core, at the station controller{' and at gale-key' if not head else ''}: {words}")
        # 3. EMCON on, from the current screen
        try:
            out(f"PASS {io.station}: {walks.emcon(True)}")
        except Exception as e:  # noqa: BLE001
            out(f"FAIL {io.station}: EMCON on: {type(e).__name__}: {e}")
            return 1
        t1 = clock()
        while True:
            s = io.api({"cmd": "status"})
            left = ([] if s.get("emcon") is True else ["the core: status.emcon not true"]) + \
                left_on(core_grants(s), controller_grants(io), grants())
            if not left or clock() - t1 >= REVOKE_S:
                break
            sleep(0.5)
        out(f"MEASURED {io.station}: EMCON on to every grant revoked: {clock() - t1:.1f} s")
        if left:
            out(f"FAIL {io.station}: EMCON on did not revoke every grant within {REVOKE_S} s: {'; '.join(left)}")
            rc = 1
        else:
            out(f"PASS {io.station}: EMCON on revoked every grant: none in the core, at the station controller"
                f"{' or at gale-key' if not head else ''} ({words} were on)")
        got, ok = screen_until(walks, lambda g: g["emcon"] == "ON" and g["grants"] == "none"
                               and g["ale"] in (None, "off"), REVOKE_S, sleep, clock)
        out(f"{'PASS' if ok else 'FAIL'} {io.station}: the screen with EMCON on: radio silence {got['emcon']}, "
            f"ALE answers {got['ale'] or 'not offered'}, standing grants {got['grants']}")
        rc = rc or (0 if ok else 1)
        if "ale" in modes and got["ale"] is None:
            out(f"FAIL {io.station}: SETTINGS shows no ALE answers line, and ALE answers were granted")
            rc = 1
        if not rc:
            try:
                out(f"PASS {io.station}: {refused_call(io, service, peer, read_key)}")
            except Exception as e:  # noqa: BLE001
                out(f"FAIL {io.station}: under EMCON: {type(e).__name__}: {e}")
                rc = 1
        # 4. EMCON off, from F11: nothing comes back
        try:
            out(f"PASS {io.station}: {walks.emcon(False)}")
        except Exception as e:  # noqa: BLE001
            out(f"FAIL {io.station}: EMCON off: {type(e).__name__}: {e}")
            return 1
        # The question closes before the core applies y. Never retry away a grant.
        deadline = clock() + REVOKE_S
        left = []
        while True:
            s = io.api({"cmd": "status"})
            for problem in left_on(core_grants(s), controller_grants(io), grants()):
                if problem not in left:
                    left.append(problem)
            if s.get("emcon") is False:
                break
            if clock() >= deadline:
                left.insert(0, f"the core: status.emcon not false after {REVOKE_S} s (last value {s.get('emcon')!r})")
                break
            sleep(0.5)
        got, ok = screen_until(walks, lambda g: g["emcon"] == "off" and g["grants"] == "none"
                               and g["ale"] in (None, "off"), 15, sleep, clock)
        if left or not ok:
            out(f"FAIL {io.station}: EMCON off: {'; '.join(left) or 'the core reads it off, no grant'}; the screen: "
                f"radio silence {got['emcon']}, ALE answers {got['ale'] or 'not offered'}, standing grants {got['grants']}")
            rc = 1
        else:
            out(f"PASS {io.station}: EMCON off granted nothing back: none in the core, at the station controller"
                f"{' or at gale-key' if not head else ''}; the screen reads radio silence off, "
                f"standing grants none")
        if not rc:
            try:
                for on in (True, False):
                    said = walks.settings_emcon(on)
                    if io.api({"cmd": "status"}).get("emcon") is not on:
                        raise RuntimeError(f"status.emcon did not read {on} after SETTINGS e")
                    out(f"PASS {io.station}: {said}")
            except Exception as e:  # noqa: BLE001
                out(f"FAIL {io.station}: SETTINGS EMCON: {type(e).__name__}: {e}")
                rc = 1
    finally:
        rc = restore(io, before, modes, out, grants, sleep, clock) or rc
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh c_emcon reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def run(ios, service, out=print, gks=None):
    """Each station in turn; the exit code. A refusal on a station before any act there is exit 2 only when nothing
    was asked of any station yet."""
    import agent_walk as aw
    addresses = {}
    for st in PAIR:   # every refusal that needs no act, before any grant: both stations' EMCON and tables
        s = ios[st].api({"cmd": "status"})
        if s.get("emcon") is not False:
            raise Refused(f"{st}: EMCON is on already (or status gives none)")
        wanted(ios[st].api({"cmd": "services_list"}), service, s)
        addresses[st] = aw.service_address(ios[st].api, service)[0]
        if not addresses[st]:
            raise Refused(f"{st}: no address for the ALE call in {service}")
    rc = 0
    for st, other in zip(PAIR, reversed(PAIR)):
        out(f"== {st}: EMCON revokes every grant")
        try:
            rc = station_check(ios[st], service, out, peer=addresses[other], gk=(gks or {}).get(st)) or rc
        except Refused as e:
            out(f"FAIL {st}: {e}")
            rc = 1
    return rc


def main(argv=None):
    import station_read
    import agent_walk as aw
    import fresh_station
    ap = argparse.ArgumentParser(prog="emcon_leg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    a = ap.parse_args(argv)
    try:
        env = fresh_station.t2_env(fresh_station.read_bare(a.bare_from))
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    out = lambda s: print(aw.mask(str(s)))  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(REPO, "local", "emcon-leg", utc)
    os.makedirs(base, exist_ok=True)
    ios, rc = {}, 3
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=False, **station_read.install_of(aw, st))
        service = env.get("GALE_RT_SERVICE") or aw.rt_service(ios, {})
        out(f"== EMCON revokes every grant: {PAIR[0]}, then {PAIR[1]}, in {service}")
        rc = run(ios, service, out=out, gks={st: ssh_gale_key(st) for st in PAIR})
    except Refused as e:
        out(f"refused: {e}")
        rc = 2
    except aw._NoService as e:
        out(f"refused: {e}")
        rc = 2
    except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        out(f"driver error: {type(e).__name__}: {e}")
        rc = 3
    finally:
        for io in ios.values():
            io.close()
    out(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
