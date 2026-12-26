#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 5's station step, the station runs itself, a walk on the stations' kiosks into the dummy loads
(docs/test-procedure.md, "Choice 6: the station runs itself"). scripts/test-menu.sh runs it in choice 6 after the
station voice step.

  python3 -I tools/standing_leg.py [--bare-from DIR]

Alex, 2026-12-03, in the question dialog: stages 5 and 6 are scripted steps of choice 6 ("Script both"), in the
pattern of stage 7's voice step. ROADMAP stage 5's done-when on two stations: a message sent from one kiosk is
received and receipted by the far station with no operator act there, under its standing grants (machine mode and
auto-QSL, each granted with its own y), and the receipt reaches the sender's outbox as receipted. Each direction in
turn, Gangleri to Har, then Har to Gangleri:
  0. Once, before any grant: an earlier run's test message still waiting to go (queued or written) on either station
     is cancelled through that station's kiosk (MSG-OUTBOX, the row, x, y to "Cancel it?"), logged with its id, and
     read back cancelled. A test message is one whose body holds both lines standing.ts composes (is_test_message);
     a row without them is never touched.
  1. Read only, before anything is asked of a station: each station's address in the run's service from the bare files
     (as the ALE leg reads them); the far station's service table must list machine and auto_qsl in automatic_modes
     (services_list), else refused, exit 2, naming the station and the mode.
  2. Read the far station's BBS settings and standing modes (bbs_get, status.keying) for restoration.
  3. The far station's kiosk, BBS-SETUP (F8, F10, b): Machine mode, Enter, s, y to "Turn Machine mode ON and save?";
     then Acknowledge to auto QSL with its own save and y (where it already reads auto QSL with no grant, it is set
     off and saved first, so turning it on asks the grant). A grant can release held receipts that key at once; an s
     refused "busy: keyed" (gale-key while keyed) is pressed again until the key is down. Any other refusal fails at
     once, naming the screen's words. The kiosk's standing grants line must then name machine mode and auto-QSL in
     the service, and the core's status confirm both.
  4. The sender's link format to the far station set to plain (link_format; the kiosk has no screen for it), so the far
     core's auto-QSL answers it: the core sends an auto QSL only for plain traffic (core bbs.cpp).
  4b. Both stations idle before the sender composes, read from each core's status (busy_why): gale-key and the
     station controller not busy (keyed), no y dialog held, no standing grant waiting, the modem not busy, nothing
     sending, queued or with acks waiting, and under a machine grant no ACK burst written and not keyed yet
     (keying.answers_written). The grant just made releases the held ACK bursts, keyed one after another (core #27
     point 1), and a core hearing them holds its own write until the air has been quiet for its turnaround gap
     (tx_gap_s, 6 s), restarted by every burst heard: choice 6, 2026-12-04, Har wrote a stage-5 send 16 s after it
     was queued, and Gangleri 22 s, past the send screen's wait, while the controller read answering between keys.
     Read every IDLE_PAUSE_S
     up to IDLE_S; the wait is a MEASURED line, and a station still busy at the bound fails the direction, named
     with what it is busy with.
  5. e2e-roundtrip/standing.spec.ts's T3 standing test, the sending kiosk through its relay: MSG-COMPOSE, the far
     station's address, Ctrl+Enter, y; the far core has it in and keys its own QSL under auto_qsl, read from its line
     API only (the spec never touches its kiosk); the sender's core has the receipt, and its MSG-OUTBOX row
     shows it receipted. Screens are read as text.
  5b. Whatever happened after the compose: a test message of this run's still waiting to go on the sender (one not
     there before its compose) is cancelled the same way, logged with its id. If the far station's auto-QSL named
     by the spec is still outstanding (including sent awaiting ACK), settle it before revoking the grants.
  6. Whatever happened: the far station's machine and auto_qsl standing modes off (standing_off), its machine mode
     and Acknowledge back to what step 2 read (bbs_set; turning machine mode off or Acknowledge off grants nothing),
     the sender's link format back; each read back. A grant or setting not back fails the step.
Routing over a third station is not here: two stations cannot show a relay (the report names that gap).

Exit 0 pass, 1 fail (any check, or anything not restored), 2 refused before any grant, 3 driver error. It asks
nothing (ROADMAP 4.1 rule 13).
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import mode_table  # noqa: E402

import link_quality as lq  # noqa: E402

import gale_sheet  # noqa: E402
from gale_sheet import words  # noqa: E402

PAIR = ("gangleri", "har")
MODES = ("machine", "auto_qsl")               # the standing modes this step grants, and turns off
MODE_WORDS = {"machine": "machine mode", "auto_qsl": "auto-QSL"}  # this step's own words for them, in what it writes
MODE_TAGS = {"machine": "mode.machine", "auto_qsl": "mode.auto_qsl"}  # the screen's: gale-web core/scanner.ts modeWords
SPEC_T3 = "T3 standing: the sending kiosk through its relay"
SPEC_T1 = "T1 standing: the sending page through a stand-in relay"
RESULT_T3, RESULT_T1 = "standing-t3", "standing-t1"
PW_TIMEOUT_S = 15 * 60
NPM_CI_S = 15 * 60
# BBS-SETUP (gale-web screens/bbs/BbsSetup.tsx), read by tag (agent_walk's screen block): the screen by its id, each
# row by its key (bbs-row-<key>), its value by the entry the value cell names (bbs-val-<key>: fields.ts valueTag), the
# questions and the refusals by their entries, and the standing grants line by its entry's words (bbs-standing).
BBS_SCREEN = "BBS-SETUP"
ROW_MACHINE, ROW_ACK = "machine_mode", "ack"            # the rows' keys
MACHINE_ON, MACHINE_OFF = "bbs-value.on", "bbs-value.off"  # the Machine mode row's values
ACK_AUTO, ACK_OFF = "bbs-field.ack.auto", "bbs-field.ack.off"  # the Acknowledge row's choices
MACHINE_ASKS = ("bbs-acts.mm-question", {})
SAVE_ASKS = ("bbs-acts.save-question", {})
STANDING_TIDS = {"bbs-standing": "bbs-standing", "routes-standing": "routes-standing"}  # testid: its entry
# What s says on the help line when it asks nothing (screens/bbs/acts.ts askBbsSave: the confirmer's refusal with its
# `refused` words, "<refused>: <why>", and the screen's own bbs-acts.nothing-changed).
MACHINE_REFUSED, SAVE_REFUSED, NOTHING_CHANGED = "bbs-acts.mm-refused", "bbs-acts.save-refused", "bbs-acts.nothing-changed"
# gale-key's answer to every request but status while a key is in progress (tools/gale_key.py one(), busy_poll):
# a standing prepare asked then is refused with it, and asked again once the key is down.
BUSY_KEYED = "busy: keyed"
BUSY_S = 60           # how long s is pressed again while gale-key answers busy: keyed (a backlog of keys)
BUSY_PAUSE_S = 2       # between one busy refusal and the next s
GRANT_S = 60           # each wait for a grant or a setting to read back (ROADMAP 4.1 rule 5)
RESTORE_S = 15         # the restore's read back: each grant off and setting back within this
IDLE_S = 60           # step 4b: both stations idle before the sender composes, within this
IDLE_PAUSE_S = 1       # between one read of the two cores' status and the next
# The step's own test message, as e2e-roundtrip/standing.ts standingCase composes it: COMPOSE's subject
# `STANDING STEP <Date.now() % 1_000_000>` and remarks `Station runs itself check`, which the core's GENADMIN body
# carries as these two whole lines. A row is the step's own only when its body holds both.
TEST_SUBJ = re.compile(r"^SUBJ/STANDING STEP \d{1,6}//$")
TEST_REMARKS = "GENTEXT/REMARKS/Station runs itself check//"
LEFT_STATES = ("queued", "written")   # waiting to go: an operator's send stays written until his y, which never comes
QSL_FINAL = ("cancelled", "delivered", "acked")  # sent still has an ACK retry clock
# MSG-OUTBOX (gale-web screens.ts: F5; screens/msg/keys.ts OUTBOX_KEYS.cancel x; msg/acts.ts askCancel)
OUTBOX_SCREEN = "MSG-OUTBOX"
CANCEL_ASKS = ("ask-cancel.question", {})


class Refused(Exception):
    """Refused before any grant was asked (exit 2)."""


# ---- reads and the restore, on the core's line API --------------------------------------------------------------

def keying(io):
    """The core's standing modes on: {mode: service or ''} from status.keying (grants by service where given)."""
    k = (io.api({"cmd": "status"}) or {}).get("keying") or {}
    on = {m: "" for m in k.get("standing") or [] if isinstance(m, str)}
    for g in k.get("grants") or []:
        if isinstance(g, dict) and g.get("mode"):
            on[g["mode"]] = str(g.get("service") or "")
    return on


def busy_why(status):
    """What a station is busy with, from its core's status: [] when it is idle (step 4b). keying.gale_key and
    keying.controller read "busy" while a key is down (gale-key answers status with keyed while keyed: tools/gale_key.py
    busy_poll), and "answering" between two keys of a backlog. A machine grant hands every held ACK burst to the
    controller at once (core #27 point 1), and each stays in keying.answers_written until its result (core
    docs/api.md, keying): with machine on, that count is the backlog still to key, gaps between keys included. With
    no machine grant an ACK burst is never keyed, so it is nothing to wait on. status.written is not read: it counts
    the operator's own sends waiting for his y, which no grant keys (core key_automatic keys only what was written
    under its mode), with the automatic ones, and the core's status does not tell them apart."""
    s = status or {}
    k = s.get("keying") or {}
    why = [f"{name} busy (keyed)" for key, name in (("gale_key", "gale-key"), ("controller", "the station controller"))
           if str(k.get(key) or "") == "busy"]
    if s.get("modem_busy") is True:
        why.append("the modem busy")
    if s.get("sending"):
        why.append(f"sending {s['sending']}")
    count = lambda v: v if isinstance(v, int) and not isinstance(v, bool) else 0  # noqa: E731
    if count(k.get("held")):
        why.append(f"{k['held']} y dialog{'s' if k['held'] != 1 else ''} held")
    if k.get("standing_waiting"):
        why.append(f"standing grants waiting: {', '.join(map(str, k['standing_waiting']))}")
    for key, words in (("queued", "queued"), ("acks_waiting", "acks waiting")):
        if count(s.get(key)):
            why.append(f"{s[key]} {words}")
    n = count(k.get("answers_written"))
    if n and "machine" in (k.get("standing") or []):
        why.append(f"{n} ACK burst{'s' if n != 1 else ''} written, keyed without a y under {MODE_WORDS['machine']}")
    return why


def wait_idle(ios, stations, what, out):
    """Step 4b: every station's core idle (busy_why), read every IDLE_PAUSE_S up to IDLE_S. Says the wait as a
    MEASURED line; True when all were idle in time, else a FAIL line naming each station still busy and with what."""
    t0 = time.monotonic()
    waited = {}
    while True:
        busy = {st: w for st in stations if (w := busy_why(ios[st].api({"cmd": "status"})))}
        for st, w in busy.items():
            waited.setdefault(st, w)
        took = time.monotonic() - t0
        if not busy or took >= IDLE_S:
            break
        time.sleep(IDLE_PAUSE_S)
    on = "; ".join(f"{st}: {', '.join(w)}" for st, w in waited.items())
    out(f"MEASURED {what}: {took:.1f} s{f' (waited on {on})' if on else ''}")
    if busy:
        out(f"FAIL {what}: not within {IDLE_S} s: " + "; ".join(f"{st} still {', '.join(w)}" for st, w in busy.items()))
        return False
    return True


def bbs(io):
    r = io.api({"cmd": "bbs_get"})
    if r.get("ok") is not True:
        raise RuntimeError(f"{io.station}: bbs_get did not answer ok")
    return {"machine_mode": r.get("machine_mode") is True, "ack": str(r.get("ack") or "")}


def table_refusal(services_reply, service, modes=MODES):
    """Why the service's table cannot take these standing modes (services_list), or '' when it lists them all."""
    row = next((x for x in services_reply.get("services") or []
                if isinstance(x, dict) and (x.get("service") or x.get("world")) == service), None)
    if not row:
        return f"no service {service} in its services_list"
    have = row.get("automatic_modes") or []
    missing = [m for m in modes if m not in have]
    return f"its {service} table's automatic_modes lists no {', '.join(missing)}" if missing else ""


def restore_problems(before, now_bbs, now_on, modes=MODES):
    """What is not back after the restore: [] when every mode is off and the settings read as before."""
    bad = [f"{MODE_WORDS[m]} still granted" for m in modes if m in now_on]
    for k in ("machine_mode", "ack"):
        if now_bbs.get(k) != before.get(k):
            bad.append(f"{k} reads {now_bbs.get(k)!r}, not {before.get(k)!r} as before")
    return bad


def restore(io, before, out):
    """The far station's grants off and its BBS settings back to before, each read back. 0 or 1."""
    said = []
    for m in MODES:
        try:
            r = io.api({"cmd": "standing_off", "mode": m})
            said.append(f"{m}: {'off' if r.get('ok') is True and r.get('on') is False else r.get('error') or 'not off'}")
        except Exception as e:  # noqa: BLE001 - reported; the read back below decides
            said.append(f"{m}: {type(e).__name__}")
    try:
        cur = bbs(io)
        if cur["machine_mode"] and not before["machine_mode"]:
            io.api({"cmd": "bbs_set", "machine_mode": False})
        if cur["ack"] != before["ack"] and before["ack"]:
            io.api({"cmd": "bbs_set", "ack": before["ack"]})
        end = time.time() + RESTORE_S   # status.keying follows the core's grants: read until back or the cap
        while True:
            bad = restore_problems(before, bbs(io), keying(io))
            if not bad or time.time() >= end:
                break
            time.sleep(0.5)
    except Exception as e:  # noqa: BLE001
        bad = [f"could not be read back: {type(e).__name__}: {e}"]
    if bad:
        out(f"FAIL {io.station}: the standing grants and BBS settings not restored: {'; '.join(bad)} "
            f"(standing_off: {', '.join(said)}): turn them off on its kiosk (BBS-SETUP)")
        return 1
    out(f"PASS {io.station}: machine mode and auto-QSL grants off, read back; machine mode "
        f"{'ON' if before['machine_mode'] else 'OFF'} and Acknowledge {before['ack']} as before")
    return 0


def link_format(io, peer, fmt=None):
    req = {"cmd": "link_format", "station": peer}
    if fmt:
        req["format"] = fmt
    r = io.api(req)
    if r.get("ok") is not True:
        raise RuntimeError(f"{io.station}: link_format did not answer ok ({r.get('error')})")
    return str(r.get("format") or "")


# ---- the grant walk, on the far station's kiosk ------------------------------------------------------------------

def grants_line(text):
    """The standing grants a BBS screen's line names (bbs-standing, routes-standing): the words after its entry's,
    or None when the screen shows no such line."""
    import agent_walk as aw
    for e in aw.tagged(text, tuple(STANDING_TIDS)):
        line = e["text"].strip()
        for w in gale_sheet.words_all(STANDING_TIDS[e["tid"]]):
            if line.startswith(w.strip()):
                return line[len(w.strip()):].strip()
    return None


def wants_line(line, service, modes=MODES):
    """True when the kiosk's standing grants line names each mode in its service (keying.grant), in one profile's
    words."""
    if not line:
        return False
    return any(all(words("keying.grant", {"mode": words(MODE_TAGS[m], profile=p), "service": service}, profile=p) in line
                   for m in modes) for p in gale_sheet.profiles())


def none_line(line):
    """True when the standing grants line names none (keying.none)."""
    import agent_walk as aw
    return line is not None and aw.is_words(line, "keying.none")


def refusal_line(text, refused):
    """The help line's words when s asked nothing: the confirmer's refusal of an act whose refused words are entry
    `refused`, or NOTHING_CHANGED; None otherwise."""
    import agent_walk as aw
    h = aw.help_line(text)
    if h is not None and (aw.refused_by(h, refused) or aw.shows(h, NOTHING_CHANGED)):
        return h["text"].strip()
    return None


def save_y(drv, press, question, refused, station):
    """s on BBS-SETUP, then the keyboard y to question (an entry and its slots). The confirmer may refuse before the
    question opens; its line names why. gale-key busy keying (a grant just made can release a backlog of held receipts
    to key at once) is waited out: s again every BUSY_PAUSE_S, for up to BUSY_S. Any other refusal is a DriverError
    naming it at once. Returns how many times s was refused busy."""
    import agent_walk as aw
    end, busy = time.time() + BUSY_S, 0

    def asked(t):
        return aw.question_shows(t, question)
    while True:
        press("s")  # a key clears the help line's last note (App.tsx clearNote): what shows next is this s's
        text = aw._wait_screen(drv, lambda t: asked(t) or refusal_line(t, refused), aw.ALE_STEP_S,
                               aw.mask(f'the question "{words(*question)}"'))
        if asked(text):
            time.sleep(aw.ARM_S)
            press("y")
            return busy
        why = refusal_line(text, refused)
        if BUSY_KEYED in why and time.time() < end:   # gale-key's own words, as the core passes them on
            busy += 1
            time.sleep(BUSY_PAUSE_S)
            continue
        raise aw.DriverError(aw.mask(f'{station}: s asked no "{words(*question)}"'
                                     f'{f" (busy {busy} times first)" if busy else ""}: the screen says: {why}'))


def busy_words(n):
    return f", s asked again after gale-key answered busy: keyed {n} time{'s' if n != 1 else ''}" if n else ""


def bbs_grant_walk(io, drv, service):
    """BBS-SETUP on the far station's kiosk: machine mode ON and auto-QSL on, each with its own save and y, read back
    from the screen's standing grants line and the core's status. Returns (what was done, the keys pressed)."""
    import agent_walk as aw

    def wait_core(ok, what):
        end = time.time() + GRANT_S
        while time.time() < end:
            if ok():
                return
            time.sleep(0.5)
        raise aw.DriverError(f"{io.station}: {what}: not within {GRANT_S} s")

    def row(press, key):
        return aw._select_where(drv, press, lambda e: e["row"] == f"bbs-row-{key}", key)

    def value(t, key):
        """The entry a row's value cell names (bbs-val-<key>), or None."""
        cell = next(iter(aw.tagged(t, f"bbs-val-{key}")), None)
        return cell["id"] if cell else None

    def reads(key, value_tag, what):
        """The row shows value_tag: the draft is drawn (or the save's reload is done) before the next key."""
        aw._wait_screen(drv, lambda t: value(t, key) == value_tag, 15, what)

    def saved(key, value_tag):
        """The draft already shows the value before s. Wait for the row's change mark to clear too."""
        def settled(t):
            marks = aw.tagged(t, "bbs-field-changed", row=f"bbs-row-{key}")
            return value(t, key) == value_tag and marks and not marks[0]["text"].strip()
        aw._wait_screen(drv, settled, 15, f"the {key} row to show the saved value without a change mark")

    def change(press, key, value_tag, what):
        """Enter on the row until it reads value_tag (a reload that lands after the key redraws the held value)."""
        for _ in range(3):
            row(press, key)
            press("Enter")
            try:
                reads(key, value_tag, what)
                return
            except aw.DriverError:
                continue
        reads(key, value_tag, what)

    def steps(press):
        done = []
        to_bbs_setup(drv, press)
        aw._wait_screen(drv, lambda t: value(t, ROW_MACHINE) and value(t, ROW_ACK), 15, "the BBS-SETUP rows")
        # machine mode
        if "machine" not in keying(io):
            text = row(press, ROW_MACHINE)
            if value(text, ROW_MACHINE) == MACHINE_ON:   # ON with no grant: Enter turns it OFF at once (direct.ts)
                press("Enter")
                wait_core(lambda: not bbs(io)["machine_mode"], "machine mode to read OFF")
                reads(ROW_MACHINE, MACHINE_OFF, "the Machine mode row to read OFF")
                done.append("machine mode was ON with no grant: turned OFF first")
            change(press, ROW_MACHINE, MACHINE_ON, "the Machine mode row to read ON before s")
            busy = save_y(drv, press, MACHINE_ASKS, MACHINE_REFUSED, io.station)
            wait_core(lambda: "machine" in keying(io), "the core to hold the machine mode grant")
            saved(ROW_MACHINE, MACHINE_ON)
            done.append(f"machine mode ON (y){busy_words(busy)}")
        else:
            done.append("machine mode already granted")
        # auto-QSL
        if "auto_qsl" not in keying(io):
            text = row(press, ROW_ACK)
            if value(text, ROW_ACK) == ACK_AUTO:    # auto with no grant: off and saved first, so on asks the grant
                change(press, ROW_ACK, ACK_OFF, "the Acknowledge row to read off before s")
                save_y(drv, press, SAVE_ASKS, SAVE_REFUSED, io.station)
                wait_core(lambda: bbs(io)["ack"] == "off", "Acknowledge to read off")
                saved(ROW_ACK, ACK_OFF)
                done.append("Acknowledge was auto QSL with no grant: saved off first")
            change(press, ROW_ACK, ACK_AUTO, "the Acknowledge row to read auto QSL before s")
            busy = save_y(drv, press, SAVE_ASKS, SAVE_REFUSED, io.station)
            wait_core(lambda: "auto_qsl" in keying(io), "the core to hold the auto-QSL grant")
            saved(ROW_ACK, ACK_AUTO)
            done.append(f"Acknowledge auto QSL (y){busy_words(busy)}")
        else:
            done.append("auto-QSL already granted")
        text = aw._wait_screen(drv, lambda t: wants_line(grants_line(t), service), 15,
                               "the standing grants line to name machine mode and auto-QSL")
        done.append(f"standing grants: {grants_line(text)}")
        return done
    return aw._walk(drv, steps)


def to_bbs_setup(drv, press):
    """From MAIN, Operate to BBS-SETUP: F8 (Station setup), F10 (MAIN), b."""
    import agent_walk as aw
    aw._wait_screen(drv, aw.on_screen("MAIN", "Operate"), 20, "the kiosk on MAIN, Operate")
    for k, ok, what in (("F8", aw.in_layer("Station setup"), "Station setup"), ("F10", aw.on_screen("MAIN"), "MAIN"),
                        ("b", aw.on_screen(BBS_SCREEN), BBS_SCREEN)):
        press(k)
        aw._wait_screen(drv, ok, 10, what)


def walk_on(io, fn):
    """fn(driver) on the station's kiosk: a stand page (agent_walk.StandIO.walk) or the kiosk through its relay."""
    import agent_walk as aw
    return io.walk(fn) if hasattr(io, "walk") else aw.on_kiosk(io, fn)


# ---- the step's own test messages: never left waiting to go ---------------------------------------------------------

def is_test_message(body):
    """Whether a message body is the step's own test message: both lines standing.ts composes, whole."""
    lines = [x.strip("\r") for x in str(body or "").split("\n")]
    return any(TEST_SUBJ.match(x) for x in lines) and TEST_REMARKS in lines


def test_rows_left(io):
    """The ids of the step's own test messages waiting to go on this station (the core's queue: queued, then
    written), in its order. A row without the marker is never named."""
    r = io.api({"cmd": "queue", "limit": 1000}) or {}
    if r.get("ok") is not True:
        raise RuntimeError(f"{io.station}: the core's queue did not answer ok")
    return [str(m["id"]) for m in r.get("messages") or []
            if isinstance(m, dict) and m.get("id") and m.get("direction", "out") == "out"
            and str(m.get("state") or "").lower() in LEFT_STATES and is_test_message(m.get("body"))]


def state_of(io, mid):
    g = io.api({"cmd": "get", "id": mid}) or {}
    m = ((g.get("messages") or [{}])[0] or {}) if g.get("ok") else {}
    return str(m.get("core_state") or m.get("state") or "").lower()


def outbox_cancel_walk(io, drv, mid, final=("cancelled",)):
    """MSG-OUTBOX on the station's kiosk (F5 from MAIN, Operate): the row mid selected, x, and y to "Cancel it?";
    then verify cancellation or an accepted final state if an ACK won the race. Returns (what was done, the keys pressed)."""
    import agent_walk as aw

    def steps(press):
        aw._wait_screen(drv, aw.on_screen("MAIN", "Operate"), 20, "the kiosk on MAIN, Operate")
        press("F5")
        aw._wait_screen(drv, aw.on_screen(OUTBOX_SCREEN), 10, OUTBOX_SCREEN)
        aw._select_where(drv, press, lambda e: e["row"].startswith("outbox-row-") and e["rid"] == mid, mid)  # data-id
        press("x")
        aw._answer_y(drv, press, CANCEL_ASKS)
        end = time.time() + GRANT_S
        while (st := state_of(io, mid)) not in final:
            if time.time() > end:
                raise aw.DriverError(f"{io.station}: {mid} reads {st or 'nothing'} in the core, expected {final}, "
                                     f"{GRANT_S} s after the y")
            time.sleep(0.5)
        if st != "cancelled":
            return f"{mid} settled during cancellation; the core reads {st}"
        return f"{mid} cancelled from MSG-OUTBOX (x, y); the core reads cancelled"
    return aw._walk(drv, steps)


def settle_qsl(io, mid, out):
    """Only the spec's far reply. A final get rules out a later ACK timeout requeuing this id."""
    why = f"{io.station}: this run's auto-QSL {mid} before grant restore"
    try:
        # MSG-OUTBOX cannot cancel in the middle of transmission (core/outbox-states.ts).
        end = time.time() + GRANT_S
        while (state := state_of(io, mid)) == "sending":
            if time.time() >= end:
                raise RuntimeError(f"still sending after {GRANT_S} s")
            time.sleep(0.5)
        if not state:
            raise RuntimeError("the core returned no state")
        if state in QSL_FINAL:
            out(f"PASS {why}: already {state}")
            return 0
        why += f" ({state}, prevent an ACK retry)"
        try:
            done, keys = walk_on(io, lambda d: outbox_cancel_walk(io, d, mid, QSL_FINAL))
        except Exception:
            # An ACK can remove the cancel action before the kiosk even offers the question.
            if (now := state_of(io, mid)) not in QSL_FINAL:
                raise
            out(f"PASS {why}: the core reads {now} after the cancel walk failed")
        else:
            out(f"PASS {why}: {done} (pressed {' '.join(keys)})")
        return 0
    except Exception as e:  # noqa: BLE001 - fail the direction but still restore
        out(f"FAIL {why}: {type(e).__name__}: {e}")
        return 1


def cancel_test_rows(io, ids, why, out):
    """Each id cancelled through the station's kiosk, logged with its id. 0, or 1 when one is not cancelled."""
    rc = 0
    for mid in ids:
        try:
            done, keys = walk_on(io, lambda d, mid=mid: outbox_cancel_walk(io, d, mid))
            out(f"PASS {io.station}: {why} {mid}: {done} (pressed {' '.join(keys)})")
        except Exception as e:  # noqa: BLE001 - named, and the step fails
            out(f"FAIL {io.station}: {why} {mid}: not cancelled: {type(e).__name__}: {e}")
            rc = 1
    return rc


def clear_leftovers(ios, stations, out):
    """At the step's start, before any grant: an earlier run's test message still waiting to go on a station is
    cancelled through its kiosk. 0, or 1 when one is not cancelled."""
    rc = 0
    for st in stations:
        left = test_rows_left(ios[st])
        if left:
            rc = cancel_test_rows(ios[st], left, "an earlier run's test message left waiting to go:", out) or rc
    return rc


# ---- one direction ------------------------------------------------------------------------------------------------

# The two over-the-air waits of standing.ts (STANDING_STEPS): the message heard at the far station, and the far station's
# QSL heard at the sender. A miss at either is link quality only with tools/link_quality.py's evidence; the QSL the far
# core keys (its own step) and every other step fail as before.
HEARD_STEP = "the far core has it in, with no operator act there"
RECEIPT_STEP = "the sender's core has the receipt from the far station"


def air_miss(result, watches):
    """The LINK QUALITY line when the walk's one failed step is an over-the-air wait and the stations' records show the
    sender keyed and the receiver's decoder delivered nothing for it, else None. watches: (sender to far, far to sender)."""
    steps = [x for x in (result or {}).get("steps") or [] if isinstance(x, dict)]
    bad = [x for x in steps if not x.get("ok")]
    if watches is None or len(bad) != 1 or "not within" not in str(bad[0].get("error") or ""):
        return None
    if bad[0].get("name") == HEARD_STEP:
        return watches[0].judge("the message did not reach the far core", expected=1)
    if bad[0].get("name") == RECEIPT_STEP:
        return watches[1].judge("the far station's QSL did not reach the sender's core", expected=1)
    return None


def report(result, code, log, sender, receiver, out, watches=None):
    """The spec's steps as PASS and FAIL lines, and a MEASURED line for the receipt. 0 or 1."""
    if result is None:
        out(f"FAIL {sender} to {receiver}: the walk gave no result "
            f"({'it did not end in time' if code is None else f'exit {code}'}; log: {log})")
        return 1
    miss = air_miss(result, watches) if code == 1 and result.get("ok") is not True else None
    for s in result.get("steps") or []:
        words = f"{s.get('name')}{': ' + s['note'] if s.get('note') else ''}{': ' + s['error'] if s.get('error') else ''}"
        if miss and not s.get("ok"):
            out(miss)
            continue
        out(f"{'PASS' if s.get('ok') else 'FAIL'} {sender} to {receiver}: {words}")
    if result.get("receipt_ms") is not None:
        out(f"MEASURED {sender} to {receiver}: y on the send question to the receipt at the sender: "
            f"{result['receipt_ms']} ms")
    if miss:
        return 0
    if result.get("ok") is True and code == 0:
        return 0
    if result.get("ok") is True:
        out(f"FAIL {sender} to {receiver}: every step passed, and the run exited {code} (log: {log})")
    return 1


def direction(sender, receiver, ios, addrs, service, spec, out, watch=None):
    """One direction: the grants on the far kiosk, the sender's format, the spec, then the restore. 0 or 1.
    spec(sender, receiver): (the spec's result or None, its exit code or None, its log)."""
    rx, tx = ios[receiver], ios[sender]
    why = table_refusal(rx.api({"cmd": "services_list"}), service)
    if why:
        out(f"FAIL {receiver}: {why}")
        return 1
    before = bbs(rx)
    out(f"{receiver}: BBS settings before: machine mode {'ON' if before['machine_mode'] else 'OFF'}, Acknowledge "
        f"{before['ack']}; standing modes on: {', '.join(keying(rx)) or 'none'}")
    fmt0 = None
    prior = None    # the sender's test messages waiting to go before its compose: never this run's
    result = None
    rc = 0
    try:
        try:
            done, keys = walk_on(rx, lambda d: bbs_grant_walk(rx, d, service))
        except Exception as e:  # noqa: BLE001 - a failed grant fails the case; the restore still runs
            out(f"FAIL {receiver}: BBS-SETUP: {type(e).__name__}: {e}")
            return 1
        out(f"PASS {receiver}: BBS-SETUP: {'; '.join(done)} (pressed {' '.join(keys)})")
        fmt0 = link_format(tx, addrs[receiver])
        if fmt0 != "plain":
            link_format(tx, addrs[receiver], "plain")
        out(f"PASS {sender}: its link format to {receiver} reads plain (was {fmt0})")
        if not wait_idle(ios, (sender, receiver), f"both stations idle before {sender} composes", out):
            return 1
        prior = set(test_rows_left(tx))
        both = (watch(sender, receiver).begin(), watch(receiver, sender).begin()) if watch else None
        result, code, log = spec(sender, receiver)
        verdict = mode_table.Verdict(out)
        rc = report(result, code, log, sender, receiver, verdict, both)
        if result and result.get("steps"):
            verdict.save("600S", sender, rc)
    finally:
        if prior is not None:
            try:
                mine = [m for m in test_rows_left(tx) if m not in prior]
            except Exception as e:  # noqa: BLE001
                out(f"FAIL {sender}: its queue could not be read for this run's test message: {type(e).__name__}: {e}")
                mine, rc = [], 1
            rc = cancel_test_rows(tx, mine, "this run's test message left waiting to go:", out) or rc
            qsl = (result or {}).get("qsl")
            if qsl:
                rc = settle_qsl(rx, qsl, out) or rc
        rc = restore(rx, before, out) or rc
        if fmt0 is not None and fmt0 != "plain":
            try:
                back = link_format(tx, addrs[receiver], fmt0) == fmt0 and link_format(tx, addrs[receiver]) == fmt0
            except Exception:  # noqa: BLE001
                back = False
            out(f"{'PASS' if back else 'FAIL'} {sender}: its link format to {receiver} back to {fmt0}")
            rc = rc or (0 if back else 1)
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh c_standing reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


# ---- T3 ------------------------------------------------------------------------------------------------------------

def run_spec(env, web, rundir, grep, timeout_s=PW_TIMEOUT_S):
    """standing.spec.ts's test by name; (its exit code or None when it ran out of time, its log)."""
    import agent_walk as aw
    log = os.path.join(rundir, "playwright-standing.log")
    if not os.path.isdir(os.path.join(web, "node_modules")):
        code, text = aw._run_group(aw.T0_NPM_CI[1], web, timeout=NPM_CI_S)
        if code != 0:
            raise RuntimeError(f"gale-web has no node_modules, and npm ci exited {code}")
    argv = ["npx", "playwright", "test", "-c", "playwright.roundtrip.config.ts", "--grep", grep,
            "--timeout", str(timeout_s * 1000)]
    with open(log, "w", encoding="utf-8") as fh:
        try:
            code = subprocess.run(argv, cwd=web, env=env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                  timeout=timeout_s + 120).returncode
        except subprocess.TimeoutExpired:
            code = None
    return code, log


def read_result(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def walk(ios, addrs, service, base, out=print, web=None, watch=None):
    """Both directions on the stations; the exit code."""
    import agent_walk as aw
    web = web or aw.GALE_WEB
    names = {}
    for st in PAIR:
        ios[st].open()
        names[st] = str(ios[st].api({"cmd": "status"}).get("station") or "")
        if not names[st]:
            raise aw.DriverError(f"{st}: the core's status names no station call")

    def spec(sender, receiver):
        run = os.path.join(base, f"{sender}-to-{receiver}")
        os.makedirs(run, exist_ok=True)
        env = aw.t3_env(ios, names, service, run, addrs, pair=(sender, receiver))
        env.pop("GALE_B_RELAY", None)       # the spec never touches the far kiosk
        env["GALE_RT_STANDING_STEP"] = "1"
        try:
            code, log = run_spec(env, web, run, SPEC_T3)
        finally:
            try:
                aw.kiosk_home(ios[sender], out=lambda s: None)
            except Exception as e:  # noqa: BLE001
                out(f"{sender}: the kiosk did not go home: {type(e).__name__}")
        res = read_result(os.path.join(run, "roundtrip", f"{RESULT_T3}.json"))
        aw.mask_tree(run)
        return res, code, log

    for st in PAIR:   # both tables before any grant: a refusal is exit 2 only while nothing was asked
        why = table_refusal(ios[st].api({"cmd": "services_list"}), service)
        if why:
            raise Refused(f"{st}: {why}")
    rc = clear_leftovers(ios, PAIR, out)   # before any grant
    for sender, receiver in (PAIR, PAIR[::-1]):
        out(f"== {sender} sends, {receiver} receipts by itself")
        rc = direction(sender, receiver, ios, addrs, service, spec, out, watch) or rc
    return rc


def main(argv=None):
    import station_read
    import agent_walk as aw
    import fresh_station
    ap = argparse.ArgumentParser(prog="standing_leg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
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
    out = lambda s: print(aw.mask(str(s)))  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(REPO, "local", "standing-leg", utc)
    os.makedirs(base, exist_ok=True)
    ios, rc = {}, 3
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=False, **station_read.install_of(aw, st))
        service = env.get("GALE_RT_SERVICE") or aw.rt_service(ios, {})
        out(f"== Stage 5, the station runs itself: {PAIR[0]} to {PAIR[1]}, then back, in {service}")
        rc = walk(ios, addrs, service, base, out=out, watch=lq.Watch)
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
    out(f"the station runs itself step: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    import agent_walk
    with mode_table.recording(agent_walk.mask):
        sys.exit(main())
