#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T3's ALE leg, a walk on the stations' kiosks into the dummy loads (docs/test-procedure.md, 4a). scripts/test-menu.sh
runs it in choice 6 after T3, and alone as choice 9; the menu turns ALE answers off on both stations when its run
ends, pass or fail.

  python3 -I tools/ale_leg.py [--caller gangleri] [--called har] [--scanning] [--bare-from DIR]

--scanning: the called station scans on its wideband receiver (Alex, 2026-12-01: Har calls, Gangleri scans on its
RSP2), so the caller's call opens with a scanning call and the called station's scanner hears it. The caller calls on
a channel of the called station's scan plan that is not its transceiver's park (2b; Alex, 2026-12-01: "BOOK picks
the channel"), so the cue must move the transceiver. After the end the leg reads the called station's MAIN, its
Incoming state (a call to this station heard on the scanner, the core's scanner_status view), and its station
controller's status.scan_cue (4c). Each station's controller status is read, never asked to act (Alex, 2026-12-01:
station reads are allowed).

Alex, 2026-11-30: "The ALE leg is a walk, the same way --fresh walks SETTINGS > STEPS > DUMMY LOAD: the walk drives
the gale-web kiosk keys to grant ALE ANSWER in STEPS, place the ALE call from the screen, and read the result from
the screen text. No direct API or socket calls for the act under test; API reads only where a walk step checks what
the screen showed." So every act here is a key on a kiosk, through its walk relay (agent_walk.py on_kiosk, as T3
keys them), and every result is read from the screen's text; the core's `steps` and `ale_calls` are read only to
confirm what a screen showed, and its `status` only for the call each frame shows (the traffic's first check).
gale-rx's control socket is read (status, scan_status), and asked one thing: 6c sets the called station's test drop
and always clears it (arq_test_drop; Alex, 2026-12-01: only choice 6 sets it). No question is asked (ROADMAP 4.1 rule
13). In order:
  1. Each station's kiosk, SETTINGS: its "ALE answers" line. Where a kiosk shows none and the core's steps confirms
     the ALE ANSWER row does not apply, "not run: <station>: <the row's reason>" for each such station: exit 4.
  2. The called station's ALE ANSWER, granted in STEPS as --fresh walks DUMMY LOAD: its kiosk, SETTINGS > STEPS,
     the ALE ANSWER row, Enter, the controller's question, the typed answer ALE ANSWER, Enter, then y. Where step 1
     read ALE answers ON (--fresh granted it), nothing is pressed. For the reverse --reply-windows call, grant
     the caller as well (--arq-only does this in arq_matrix_case).
  2b. With --scanning, the called station's controller, read only: its scan plan's automatic-control channels and
     its transceiver's park; the channel to call on is the first of those that is not the park.
  3. The caller's kiosk places the ALE call to the called station's address: SETTINGS > BOOK, the called station's
     row, l, the pick of channel (BOOK picks the channel: the row of 2b's channel, else the first row, the radio's
     channel as now; Enter), the question, then y; BOOK's line for the call is read until it is linked (pass) or failed (fail, with
     the screen's why). The linked line shows where the called station's reply started, beside Twr (docs/ale-link.md,
     "The reply's start"): it passes only when the start, less the late terms the line shows measured, plus the most
     it can read early, is within Twr, and a line that shows none fails, naming what is missing. A term not measured
     is never taken off. ale_calls is read only to confirm the value the screen showed. Each measured term is printed
     as a MEASURED line.
  3t. The traffic (Alex, 2026-12-01: "once linked, send traffic over the link (a short message), then end it. That's
     what a real MARS link does, and the traffic keeps Twa reset"): the caller's kiosk sends one message to the
     called station from MSG-COMPOSE, and the called station's kiosk shows it in MSG-INBOX, opens it and sends its
     receipt, which the caller's MSG-OUTBOX shows: the round trip T1 and T3 walk (e2e-roundtrip/roundtrip.ts), one
     way, both kiosks through their relays, env as t3_env builds it (roundtrip.spec.ts, "ALE leg: ..."). Its runner
     starts before the call and touches no relay until the leg writes its go, after the time-limited step 4 checks; the
     leg touches no kiosk until it ends. Each of its steps is a PASS or FAIL line.
  4. MAIN on both kiosks, read only, shows the link up (docs/ale-link.md, "MAIN's link line"; MIL-STD-188-141B
     A.5.5.3.4, the operator alerted on the link at both ends): the caller's "ALE link up: <called> (this station
     called)", the called station's "ALE link up: <caller> (it called this station)", each with its channel and
     service, which ale_calls confirms. Then the called station's kiosk, BOOK, read only: it shows the link to the
     caller ("it called this station"), and the line for the call it answered shows the answer phase by phase
     (docs/ale-link.md, "The answer's timing"), printed as MEASURED lines. They never gate.
  5. The caller's kiosk ends the link: BOOK, r, the question, then y (its TWAS). Where the link has already ended
     on Twa (30 s with no traffic; MIL-STD-188-141B A.5.5.3.5.2), that is a valid 141B end (Alex, 2026-12-01): BOOK
     says nothing to end, and the caller's ale_calls reads the call ended, why "no activity for Twa" (or ended by
     the called station's TWAS, whose own ale_calls reads its end as Twa's). Anything else fails.
  6. MAIN on both kiosks, read only, shows the link ended (A.5.5.3.5), with when and why; ale_calls confirms it. The
     called station's end waits up to Twa past the TWAS, in case it missed the TWAS.
  6b. The link past the old bound (Alex, 2026-12-01: "A link should stay up as long as traffic is flowing, and end
     only on Twa idle or an end key, per 141B"): the caller's kiosk places a call the same way, and once BOOK shows it
     linked, the caller sends a short message and the called station receipts it, strictly alternating as an ARQ
     exchange: the next message once the receipt is in at the caller, the exchange is known lost, or 25 s after the
     message went out, for LEG_KEEP_S (roundtrip.spec.ts, "ALE leg: traffic keeps the link up past the old bound"). At
     once after the last exchange that test lets the kiosks go, and the caller's ale_calls, read only, must read the
     call still linked, at least OLD_BOUND_S after BOOK showed it (the controller cut a link 10 s before its claim's
     120 s). The caller waits up to ARQ_RELEASE_WAIT_S for both nodes before BOOK r, y (its TWAS).
     A link that Twa ended first fails here: traffic was to keep it. Then the traffic's lines, and a MEASURED line per station: the longest gap between frames there,
     as its core reported them, from the link up to r (the on-air gap: to the link's end, if its controller stamped
     that before r), against Twa. MAIN on both then shows it ended, as 6. Then, at
     each station, no ARQ key started after its own link's end (issue #95): status.arq's key starts (key_at) against
     the first link end it stamped after the link up (ale_ends); a key started before the end and keying across it
     is let finish and passes.
  6c. A message by STANAG 5066 ARQ on the link (Alex, 2026-12-01: ARQ goes through Appendix A in both directions,
     and the resend is proven deterministically): both controllers' status.arq must show the node ready on the radio;
     the called station's test drop is set to data3 (it drops the 3rd data frame of the first message after demod,
     before 5066) and read back; the caller's kiosk places a call the same way, and once BOOK shows it linked, sends
     from MSG-COMPOSE a message of at least 3 data frames at 600S, and its MSG-VIEW (EVENTS) shows it goes with ARQ;
     the called station's MSG-INBOX shows it and its MSG-VIEW (TEXT) holds the text whole and in order; the caller's
     MSG-VIEW (EVENTS) shows the node's confirm of the link transfer (not delivery); the called station receipts it (K, y), and
     its MSG-VIEW (EVENTS) shows the same confirm for the receipt, and the receipt is the proof of delivery; the caller's MSG-OUTBOX shows the receipt
     (roundtrip.spec.ts, "ALE leg: a message by ARQ on the link"). BOOK r, y ends the link. Then Alex's resend gate,
     from both controllers' status.arq, read only: at least 3 data frames keyed; exactly one dropped, the 3rd; the
     caller's node resent it; the called station dropped it and took it on the second try; every data frame reached
     the called station's node; the caller's request confirmed (state delivered: the node's confirm of the transfer), and the receipt's too. MEASURED
     lines: CAS-1's set-up broken down burst by burst (each burst's build, key order, PTT lead, silence, preamble,
     blocks and end of burst, and each rx_guard), each station's turnarounds against the ACK wait (9 s), the resend's
     wait, each confirm's latency and the keys used. MAIN on both shows the end. Then 6b's gate: no ARQ key at either
     station started after its link's end (issue #95), with the frames cancelled at it counted. The drop is cleared
     at the end whatever happened, and read back cleared; a drop left set fails the leg.
  7. The end key on its own, outside any timed window (Alex, 2026-12-01: "Test the kiosk end key on its own"): the
     caller's kiosk places one more call the same way (on the same channel), and the moment BOOK shows it linked,
     ends it from BOOK with r, y. No read comes between the two, so the end never waits on a screen read; a
     link that is not up to end fails.
  After the end, every check runs, whatever came before:
  8a. With --scanning: the called station's kiosk, MAIN, read only: it shows Incoming, the call heard on its scanner
     (it holds 60 s, so this read comes first, after the end key's call).
  8b. MAIN on both kiosks shows the end key's link ended, as 6.
  8c. With --scanning: the called station's controller's status.scan_cue shows the call heard on the picked channel
     and followed, and its answer went out on that channel (the transceiver moved from its park); MEASURED lines
     for the cue's latency (the first word heard to the retune ordered) and the tune's finish against Tsc.
  8d. With --scanning: each station's controller, read only (status.ale.rx_level): how far over its noise floor each
     ALE frame from the other read in this leg, a MEASURED line per station; a frame under the busy threshold fails,
     named as that station keying over the other's bursts (MIL-STD-188-141B A.5.4.7; docs/ale-link.md, "Listen before
     transmit and the floor").
  8e. Each station's controller, read only: the PTT lead of every key in the leg that told it (status.arq.tx and
     status.ale.key_leads), the audio's start less PTT on; a MEASURED line per station, and a FAIL when its median lies
     more than LEAD_TOLERANCE_MS (8 ms, one 141B tone period) off the lead its keyer is set to, when the keys do not
     report one setting, or when none told its lead (docs/test-procedure.md, "The PTT lead").
  JITC's 141B conformance test procedure checks 4 to 6 in Subtest 35, Protocols (Table C-35.1 steps 5 and 6).
It prints steps, states and reasons only; every call and address is masked.

Every check after the call runs and prints its PASS or FAIL line; a failure ends none of them. Steps 1 to 2b, which
come before anything goes on the air, end the leg at their first failure. MEASURED lines report; they never change
the exit code.

Exit 0 pass, 1 fail (any check), 2 refused before anything was asked of a station, 4 not run (a row does not apply).
"""
import argparse
import copy
import datetime
import json
import math
import os
import signal
import subprocess
import time
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from test_service import LEG_SCAN_PY  # noqa: E402
import mode_table  # noqa: E402

import agent_walk as aw  # noqa: E402
import link_quality as lq  # noqa: E402

EXIT_NOT_RUN = 4
# A harness fault (choice 6, finding 5): the step's fixture failed, not what it tests (the LQA step's gale-rx.conf
# opt-in or its undo). "HARNESS FAULT <station>: <what>" and this exit; scripts/test-menu.sh goes on when the stations
# read as a known state (tools/station_read.py). A failure of what is tested outranks it.
EXIT_HARNESS = 5

# The link quality rule (tools/link_quality.py, #190). main() sets WATCH to link_quality.Watch; with None (the tests', T1's)
# no miss is link quality and every one fails as before. A call placed from a station's BOOK is retried by the standard
# inside the core (141B), so a BOOK that ends not linked is the miss after those retries: it is link quality only when the
# caller keyed and the called station's controller logged no call (the called side's outcome in status.ale.last).
WATCH = None


def watch_call(caller, called):
    """The Watch for a call about to be placed from caller's BOOK, begun now; None with no rule set."""
    return WATCH(caller, called).begin() if WATCH else None


def call_miss(w, caller, called, what):
    """The LINK QUALITY line for a call that did not link, or None (the step fails)."""
    return w.judge(what, expected=1, kind="ale") if w else None
FAILURES = (aw.DriverError, aw.NoKeyPath, RuntimeError, TimeoutError, OSError, ValueError)
# ale-link's whys for a link it ended on Twa (src/ale_link.h, UNLINKED: the end, then its courtesy TWAS after Twa),
# which the controller's status.ale.last and the core's ale_calls carry as the end's why (api_ale.cpp write_state:
# result released reads state ended).
TWA_WHY = "no activity for Twa"
TWA_WHYS = (TWA_WHY, "TWAS sent after Twa")
PEER_TWAS_WHY = "terminated by peer (TWAS)"
# The traffic: roundtrip.spec.ts's test by name, its result file under GALE_RT_OUT, and its caps.
LEG_SEND_TEST = "ALE leg: the caller sends to the called station on the link"
LEG_SEND_RESULT = "leg-send"
# 6b, the link past the old bound (Alex, 2026-12-01: "Remove the hard limit that cuts an ALE link at about 110 s. A link
# should stay up as long as traffic is flowing, and end only on Twa idle or an end key, per 141B."): roundtrip.spec.ts's
# test in which the caller sends a short message and the called station receipts it, strictly alternating, for
# LEG_KEEP_S after the go (roundtrip.ts keepLink); its result file;
# and the old bound the link must outlive: the controller released a link claim 10 s before its hold_s (120 s).
LEG_KEEP_TEST = "ALE leg: traffic keeps the link up past the old bound"
LEG_KEEP_RESULT = "leg-keep"
LEG_KEEP_S = 130
# Two observed resend intervals (~13.6 s each) plus time for the returning ACK and status reads.
ARQ_RELEASE_WAIT_S = 35
ARQ_RELEASE_POLL_S = 0.25
LEG_KEEP_DONE_S = LEG_KEEP_S + 180  # the leg's wait for the traffic to end and the kiosks to be let go
OLD_BOUND_S = 120
# 6c, a message by STANAG 5066 ARQ on the link (Alex, 2026-12-01: ARQ through Appendix A in both directions, and the
# resend proven deterministically: the receiver drops the 3rd data frame of the first message after demod and before
# 5066, set only by choice 6): roundtrip.spec.ts's test, its result file, the drop the called station is given and
# the node's ACK wait each turnaround is held against (arq_ctl NODE_DEFAULTS ack_wait_ms).
LEG_ARQ_TEST = "ALE leg: a message by ARQ on the link"
LEG_ARQ_RESULT = "leg-arq"
# Stage 4 item 5, read from the kiosk: an ARQ send ends Delivered on the confirm, and a non-ARQ send ends Sent and is
# never shown Delivered; an ARQ send with the ALE link gone fails, never falling back to a plain frame (#108). The
# names of roundtrip.ts's arqTrip steps that assert them (SIS_STEP_DELIVERED, SIS_STEP_SENT, SIS_STEP_LINK_GONE): a
# walk asked for one must have run it and passed it, so a spec that skips it fails the leg.
SIS_STEP_DELIVERED = "A and B see ARQ delivery confirmed for the message and its receipt"
SIS_STEP_SENT = "A sees Sent for the non-ARQ transmission"
SIS_STEP_LINK_GONE = "A sees that the ARQ send failed because the ALE link is gone"
ARQ_DROP = "data3"
ARQ_DROP_WHY = "dropped: the test drop (arq-test-drop)"
# The PTT lead (docs/test-procedure.md, "The PTT lead"): a station's median lead, the audio's start less PTT on over
# its keys in the leg, must lie within LEAD_TOLERANCE_MS of the lead it is set to: one 141B tone period (Ttone, Table
# A-XV), the tightest of the budgets the lead eats into (the arithmetic is in the procedure).
LEAD_TOLERANCE_MS = 8
# CAS-1's set-up broken down (6c, MEASURED): an Appendix A transmission's audio is TX_LEAD_S of silence, the mode's
# preamble, whole interleaver blocks and the modem's filter tail, then TX_TAIL_S of silence (tools/appa_tx.py TX_LEAD_S,
# TX_TAIL_S; MIL-STD-188-110A: 600S, 3 preamble frames of 0.2 s, 0.6 s blocks); a receiver hands a burst to its node
# at NO CARRIER, m110_lan's --rx-gap after the burst's end (its default, 0.5 s, on both stations).
TX_LEAD_S, TX_TAIL_S = 0.2, 0.2
PREAMBLE_600S_S = 0.6
RX_GAP_MS = 500
CAS_SETUP = (('caller', 'PHYSICAL LINK REQUEST', 'PLR'), ('called', 'PHYSICAL LINK ACCEPTED', 'PLA'),
             ('caller', 'FULL RESET CMD', 'FRC'), ('called', 'FULL RESET ACK', 'FRA'))
TWA_S = 30  # ale-link's Twa (Table A-XV): the longest gap between frames the link survives
# Reserve half of Twa for relay handoff, compose and the first transmission.
LINK_READ_S = TWA_S / 2
now = time.time  # 6b's clock: how long the link has been up (the tests give their own)
LEG_GO_MS = 60 * 1000          # the test's wait for the leg's go: the call is placed and links inside it
LEG_SEND_TIMEOUT_MS = 30 * 60 * 1000  # the test's cap: the go and the round trip
LEG_SEND_CAP_S = 20 * 60            # the leg's wait for the test once it wrote its go
COLLECTIVE_CALL_S = 180            # a collective call's walk, placed to linked or failed: the slotted
                                   # responses of every member follow the call (141B App. A)
NPM_CI_S = 15 * 60



def why(e):
    """A failure's reason: its exception and message (a tunnel's carries ssh's last stderr line)."""
    return aw.mask(str(e)) if isinstance(e, (aw.DriverError, aw.NoKeyPath)) else f"{type(e).__name__}: {aw.mask(str(e))}"


def screen_note(io, what, e):
    """Where a failed step's screen went: the text the walk last read (e.screen, agent_walk.keep_screen), masked,
    written to the station's run dir (local/ale-leg/<run>/<station>/, never a repo file); ' (screen: PATH)', or ''
    when the walk read no screen or the station has no run dir."""
    text = getattr(e, 'screen', None)
    if text is None or not getattr(io, 'logdir', None):
        return ''
    path = os.path.join(io.logdir, f"screen-{re.sub(r'[^a-z0-9]+', '-', what.lower()).strip('-')}.txt")
    try:
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(aw.mask(text) + '\n')
    except OSError:
        return ''
    return f' (screen: {path})'


def main_reads(caller, called, ios, addrs, state, on_kiosk, out):
    """MAIN on the caller's kiosk, then the called station's, read only (agent_walk.main_link_check): each one's link
    to the other reads `state`; ale_calls confirms it. 0 when both do, else 1."""
    rc = 0
    for st, peer, role in ((caller, addrs[called], 'this station called'), (called, addrs[caller], 'it called this station')):
        cap = aw.MAIN_END_S if state != 'up' and st == called else aw.MAIN_LINK_S
        if state == 'up':
            cap = min(cap, 3)  # MAIN polls every 2 s. Leave time for the other kiosk and BOOK.
        try:
            ok, said = on_kiosk(ios[st], lambda d, st=st, peer=peer, role=role, cap=cap: aw.main_link_check(ios[st], d, state, peer, role, cap))
        except FAILURES as e:
            out(f"FAIL {st}: {why(e)}{screen_note(ios[st], f'main {state}', e)}")
            rc = 1
            continue
        out(f"{'PASS' if ok else 'FAIL'} {st}: {aw.mask(said)}")
        if not ok:
            rc = 1
    return rc


INCOMING = "Incoming"  # the state word's data-state while a call to this station heard on the scanner is fresh (radio-state.ts StateWord)


def scan_heard_walk(io, drv):
    """The called station's MAIN, read only, home first (go_home presses Escape, F10 and F8 only): (its text, the keys
    pressed). It shows Incoming for 60 s after a call to this station is heard on the scanner (frame/radio-state.ts)."""
    keys = aw.go_home(drv)
    return drv.do({'op': 'text', 'wait': 1})['text'], keys


def utc_s(text):
    """The controller's UTC to the millisecond as Unix seconds, or None."""
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def scan_plan(io):
    """Automatic-control channels across all windows in plan order, park, service and refusal reason."""
    st = io.ctl_status()
    ss = aw.line_call(io.ctl, {"cmd": "scan_status"})
    rx = ((ss or {}).get("receivers") or [{}])[0]
    sc = rx.get("scanner") or {}
    svcs = rx.get("services") or []
    if not svcs:
        return None, None, None, "its scanner scans no service now"
    svc = svcs[0]
    park = next((r.get("radioChannel") for r in st.get("radios") or [] if r.get("transmit")), None)
    # A scanner not scanning hears nothing on the picked channel (choice 6, 2026-12-01: Gangleri's scanner was in a
    # WWV block, state "wwv", through Har's call): no call is placed. --fresh makes sure of it first; this is the second
    # guard, one read, no wait.
    if sc.get("state") != "scan":
        return None, park, svc, f"its scanner reads state {sc.get('state')}, not scan, so it would hear no call"
    # The scanner's status as it gives it (src/ale_scan.cpp status_json; scan_driver.py passes it on): trim_channels,
    # the labels of the plan's automatic-control channels across every window; channel_labels holds only the window
    # it is on now; service_channels and service_auto_channels are counts, not labels.
    auto = [c for c in sc.get("trim_channels") or [] if isinstance(c, str) and c]
    return auto, park, svc, "" if auto else f"its scanner names no automatic-control {svc} channel"


def scan_pick(io):
    """The channel the caller calls the scanning station on (Alex, 2026-12-01: "BOOK picks the channel"): one of
    its scan plan's automatic-control channels that is not the channel its transceiver is parked on, read from its
    station controller (status and scan_status, read only). (channel, park, service, why): channel None with why."""
    auto, park, svc, refusal = scan_plan(io)
    if auto is None:
        return None, park, svc, refusal
    # The next automatic-control channel after the park, in the plan's order (wrapping), so a park on a higher band
    # puts the call on the next band up (Alex, 2026-12-11: "lets setup on some higher frews and see if that helps")
    at = auto.index(park) if park in auto else -1
    pick = next((c for c in auto[at + 1:] + auto[:at + 1] if c != park), None)
    return pick, park, svc, "" if pick else (
        f"its scanner names no automatic-control {svc} channel but its park (trim_channels: {len(auto)})")


SCAN_WAIT_S = 60   # ROADMAP 4.1 rule 5; the restart that leads here skips the opening WWV block (lqa_conf_script)


def scan_pick_wait(io, wait_s=SCAN_WAIT_S, sleep=time.sleep, clock=time.time, *, full_plan=False):
    """Wait for scanning after the LQA restart. Return the entire plan for the sweep or one payload probe.
    Any refusal other than the scanner not yet scanning comes back at once."""
    t0 = clock()
    while True:
        got = scan_plan(io) if full_plan else scan_pick(io)
        if got[0] or "not scan," not in got[3] or clock() - t0 >= wait_s:
            return got
        sleep(5)


def scan_checks(caller_io, called_io, pick, out):
    """After the link (read only, the called station's controller): status.scan_cue shows the call heard on the
    picked channel and followed, and the answer went out there; MEASURED lines for the cue's latency (the word
    heard to the retune ordered) and the tune's finish against Tsc (the caller's scanning call). 0 or 1."""
    st = called_io.ctl_status()
    cues = [e for e in (st.get("scan_cue") or {}).get("last") or [] if e.get("channel") == pick]
    followed = next((e for e in cues if e.get("result") == "followed"), None)
    ended = next((e for e in cues if e.get("result") == "ended"), None)
    answered = next((e for e in (st.get("ale") or {}).get("last") or []
                     if e.get("role") == "called" and e.get("channel") == pick and e.get("result") in ("linked", "released")), None)
    rc = 0
    if followed and answered:
        out(f"PASS {called_io.station}: status.scan_cue: the call heard on {pick} was followed, and the answer went out "
            f"on {pick}: the transceiver moved there from its park")
    else:
        out(f"FAIL {called_io.station}: status.scan_cue: " + (
            f"no cue followed on {pick}" if not followed else f"no answer on {pick}") + " (the transceiver did not move "
            "to the called channel)")
        rc = 1
    e = ended or followed or {}
    heard, fol, tuned = (utc_s(e.get(k)) for k in ("heard_at", "followed_at", "tuned_at"))
    if heard is not None and fol is not None:
        out(f"MEASURED {called_io.station}: the cue: the first scanning-call word heard to the retune ordered: "
            f"{(fol - heard) * 1000:.0f} ms")
    if heard is not None and tuned is not None:
        tsc = next((x.get("scan_call_ms") for x in ((caller_io.ctl_status().get("ale") or {}).get("last") or [])
                    if x.get("role") == "caller" and isinstance(x.get("scan_call_ms"), (int, float))), None)
        took = (tuned - heard) * 1000
        out(f"MEASURED {called_io.station}: the tune: finished {took:.0f} ms after the first word heard" +
            (f", against Tsc {tsc:.0f} ms ({tsc - took:.0f} ms of Tsc left at most, since the call began before "
             f"its first word was heard)" if tsc else ", Tsc not read"))
    return rc


def grant_answer(called, ios, on_kiosk, out, seen):
    """The called station's ALE ANSWER, granted in STEPS from its kiosk (the leg's step 2), given what its SETTINGS
    ALE answers line read (seen: 'ON' or 'off'). 0 when granted or already on, 1 on a failure, EXIT_NOT_RUN where the
    row does not apply. A station whose answers are off answers no call: its controller refuses the scanner's cue."""
    if seen == "ON":
        out(f"PASS {called}: ALE answers already ON (--fresh); steps confirms it")
        return 0
    try:
        got, keys = on_kiosk(ios[called], lambda d: aw.ale_steps_walk(ios[called], d))
    except aw.NotApplicable as e:
        out(f"not run: {called}: {e}")
        return EXIT_NOT_RUN
    except FAILURES as e:
        out(f"FAIL {called}: {why(e)}{screen_note(ios[called], 'steps', e)}")
        return 1
    out(f"PASS {called}: STEPS {'granted' if got == 'granted' else 'reads'} ALE ANSWER; steps confirms it "
        f"(pressed {' '.join(keys)})")
    return 0


def answers_read(st, ios, on_kiosk, out):
    """The station's ALE answers line, read from its kiosk's SETTINGS (the leg's step 1, one station): ('ON' or
    'off', 0), or (None, the exit: 1 on a failure, EXIT_NOT_RUN where the row does not apply)."""
    try:
        seen, keys = on_kiosk(ios[st], lambda d, io=ios[st]: aw.ale_answers_walk(io, d))
    except aw.NotApplicable as e:
        out(f"not run: {st}: {e}")
        return None, EXIT_NOT_RUN
    except FAILURES as e:
        out(f"FAIL {st}: SETTINGS: {why(e)}{screen_note(ios[st], 'settings', e)}")
        return None, 1
    out(f"PASS {st}: SETTINGS reads ALE answers {seen} (pressed {' '.join(keys) or 'nothing'})")
    return seen, 0


def leg(caller, called, ios, addrs, on_kiosk=aw.on_kiosk, out=print, scanning=False, traffic=None, keep=None, arq=None, reply_windows=False, sis_delivery=False,
        arq_mode=None, arq_only=False):
    """The walk; its exit code. ios: {station: StationIO}; addrs: {station: its address in the run's service};
    on_kiosk(io, fn) runs fn(driver) on that station's kiosk. traffic, keep and arq: the runners of 3t, 6b and 6c."""
    if not arq_only and not mode_table.selected("ale", caller):
        caller, called = called, caller
    # 1. each kiosk's ALE answers line, read from SETTINGS
    seen, na = {}, []
    for st in (caller, called):
        try:
            seen[st], keys = on_kiosk(ios[st], lambda d, io=ios[st]: aw.ale_answers_walk(io, d))
        except aw.NotApplicable as e:
            na.append((st, str(e)))
            continue
        except FAILURES as e:
            out(f"FAIL {st}: SETTINGS: {why(e)}{screen_note(ios[st], 'settings', e)}")
            return 1
        out(f"PASS {st}: SETTINGS reads ALE answers {seen[st]} (pressed {' '.join(keys) or 'nothing'})")
    if na:
        for st, reason in na:
            out(f"not run: {st}: {reason}")
        return EXIT_NOT_RUN
    # 2. the called station's ALE ANSWER, granted in STEPS from its kiosk
    rc = grant_answer(called, ios, on_kiosk, out, seen[called])
    if rc:
        return rc
    if reply_windows and not arq_only:
        rc = grant_answer(caller, ios, on_kiosk, out, seen[caller])
        if rc:
            return rc
    # 2b. a scanning called station: the caller picks a channel in its scan plan other than its park, so its cue
    # must move its transceiver (Alex, 2026-12-01: "BOOK picks the channel")
    pick = None
    if scanning:
        try:
            pick, park, svc, nowhy = scan_pick(ios[called])
        except FAILURES as e:
            out(f"FAIL {called}: its station controller's scan plan and park could not be read: {why(e)}")
            return 1
        if not pick:
            out(f"FAIL {called}: no channel to call it on: {nowhy}")
            return 1
        out(f"PASS {called}: scans {svc}; parked on {park}; {caller} calls it on {pick}, in its scan plan and not its park")
    if arq_only:
        return arq_matrix_case(caller, called, ios, addrs, on_kiosk, out, seen, pick, arq_mode, reply_windows)
    mode_arg = {"arq_mode": arq_mode} if arq_mode else {}
    # 3t. the traffic's runner, ready before the call: it touches no relay until the go (LinkSend)
    if traffic is None:
        traffic = LinkSend.for_leg(ios, caller, called, addrs)
    if keep is None:
        keep = LinkSend.for_leg(ios, caller, called, addrs, keep=True)
    if arq is None:
        arq = LinkSend.for_leg(ios, caller, called, addrs, arq=True)
        arq.sis_delivery = sis_delivery
    try:
        rc = after_grant(caller, called, ios, addrs, on_kiosk, out, scanning, pick, traffic, keep, arq,
                         reply_windows=reply_windows, **mode_arg)
        if rc or not reply_windows or not mode_table.selected("ale", called):
            return rc
        # The configured scanning leg already exercised one direction. Key the
        # reverse call on the partner's park, with the same gate: the message by
        # ARQ, its receipt back by ARQ and confirmed, A's outbox showing it, and
        # the reply windows of both.
        reverse_dir = arq.rundir + "-reverse"
        os.makedirs(reverse_dir, exist_ok=True)
        back = LinkSend(ios, called, caller, addrs, reverse_dir, arq=True, sis_delivery=sis_delivery)
        try:
            rc = arq_link(called, caller, ios, addrs, None, on_kiosk, out, back, reply_windows=True, **mode_arg)
        finally:
            back.close()
        if rc or not sis_delivery:
            return rc
        for source, target in ((caller, called), (called, caller)):
            run_dir = arq.rundir + "-non-arq-" + source
            os.makedirs(run_dir, exist_ok=True)
            plain = LinkSend(ios, source, target, addrs, run_dir, arq=True, non_arq=True)
            try:
                if not traffic_ready(plain, source, out, what="SIS non-ARQ transmission"):
                    return 1
                watch = WATCH(source, target).begin() if WATCH else None
                plain.go()
                res, code, log = plain.result()
                verdict = mode_table.Verdict(out)
                result = arq_steps(res, code, log, source, target, plain.t_go, verdict, non_arq=True,
                                   require=SIS_STEP_SENT, watch=watch)
                verdict.save("600S", source, result)
                if result:
                    return 1
            finally:
                plain.close()
        return 0
    finally:
        traffic.close()
        keep.close()
        arq.close()


def arq_matrix_case(caller, called, ios, addrs, on_kiosk, out, seen, pick, mode, reply_windows):
    """Run just 6c in both call directions, with the same SIS checks as choice 6."""
    rc = 0
    for src, dst, channel in ((caller, called, pick), (called, caller, None)):
        if not mode_table.selected("ARQ " + mode, src):
            continue
        if dst == caller:
            grant = grant_answer(dst, ios, on_kiosk, out, seen[dst])
            if grant:
                return rc or grant
        rundir = os.path.join(os.path.dirname(ios[src].logdir), f"traffic-arq-{src}")
        os.makedirs(rundir, exist_ok=True)
        runner = LinkSend(ios, src, dst, addrs, rundir, arq=True, sis_delivery=True)
        try:
            result = arq_link(src, dst, ios, addrs, channel, on_kiosk, out, runner,
                              reply_windows=reply_windows, arq_mode=mode)
            rc = rc or result
        finally:
            runner.close()
    return rc


LEVEL_FLOOR_RISE_DB_S = 0.5  # ale-link's floor rises this fast, during a burst too (src/ale_link.h, Level)


def level_checks(ios, addrs, since, out):
    """8d. Each station's view of the other's frames on the air (docs/ale-link.md, "Listen before transmit and the
    floor"), read only from its controller's status.ale.rx_level: how far over this station's noise floor each ALE
    frame from the other read, as its busy test compares them, at the radio's settings as they are now. A far station
    under busy_db reads clear here, so this station's modem gets HELD and keys over it (MIL-STD-188-141B A.5.4.7): FAIL,
    named as that, never left to show as a lost message. A MEASURED line per station. 0 or 1."""
    rc = 0
    stations = list(ios)
    for st in stations:
        other = next(x for x in stations if x != st)
        try:
            got = ((ios[st].ctl_status().get("ale") or {}).get("rx_level"))
        except FAILURES as e:
            out(f"FAIL {st}: the level of {other}'s frames here: its controller's status could not be read: {why(e)}")
            rc = 1
            continue
        if got is None:
            out(f"FAIL {st}: the level of {other}'s frames here: its controller's status.ale has no rx_level (an older "
                f"gale-rx or ale-link is running)")
            rc = 1
            continue
        fr = [x for x in got if x.get("from") == addrs[other] and isinstance(x.get("over_db"), (int, float))
              and isinstance(x.get("at"), (int, float)) and x["at"] >= since]
        if not fr:
            out(f"FAIL {st}: the level of {other}'s frames here: none of {other}'s frames measured since the leg began "
                f"({len(got)} in status.ale.rx_level)")
            rc = 1
            continue
        overs = sorted(x["over_db"] for x in fr)
        low = min(fr, key=lambda x: x["over_db"])
        busy = float(low.get("busy_db") or 0)
        med = overs[len(overs) // 2]
        out(f"MEASURED {st}: {other}'s frames over this station's noise floor: least {low['over_db']:.1f} dB, median "
            f"{med:.1f} dB, of {len(fr)} (busy at {busy:.1f} dB over the floor; the least read {low.get('level_db')} dB "
            f"over a floor of {low.get('floor_db')} dB), as its ale-link's level detector read them at the radio's "
            f"settings now; at the least, a burst reads clear after about "
            f"{max(0.0, (low['over_db'] - busy) / LEVEL_FLOOR_RISE_DB_S):.0f} s of it (the floor's rise)")
        if low["over_db"] < busy:
            out(f"FAIL {st}: {other}'s frames read under the busy threshold here ({low['over_db']:.1f} dB over the floor, "
                f"busy at {busy:.1f} dB): this station reads the channel clear under {other}'s bursts, so its modem can "
                f"key over them (MIL-STD-188-141B A.5.4.7)")
            rc = 1
        else:
            out(f"PASS {st}: {other}'s frames read busy here: all {len(fr)} at least {low['over_db']:.1f} dB over the "
                f"floor (busy at {busy:.1f} dB)")
    return rc


def lead_checks(ios, since, out):
    """The PTT lead (docs/test-procedure.md, "The PTT lead"): at each station, read only from its controller's status,
    every key in the leg that told its lead, its ARQ transmissions (status.arq.tx) and its ALE frames
    (status.ale.key_leads): the audio's start less PTT on. FAIL when its median lies more than LEAD_TOLERANCE_MS off
    the lead the keyer was set to, when the keys disagree on that setting or do not report it, or when no key told its
    lead. A MEASURED line per station. 0 or 1."""
    rc = 0
    for st in ios:
        try:
            s = ctl(ios[st], {'cmd': 'status', 'arq': 'history'})
        except FAILURES as e:
            out(f"FAIL {st}: the PTT lead: its controller's status could not be read: {why(e)}")
            rc = 1
            continue
        keys = []
        for e in (s.get('arq') or {}).get('tx') or []:
            if isinstance(e.get('lead_ms'), (int, float)) and (epoch(e.get('ptt_on')) or 0) >= since:
                keys.append({'what': 'arq', 'lead_ms': e['lead_ms'], 'lead_set_ms': e.get('lead_set_ms'),
                             'stamp': e.get('lead_stamp')})
        for e in (s.get('ale') or {}).get('key_leads') or []:
            if isinstance(e.get('lead_ms'), (int, float)) and isinstance(e.get('ptt_on'), (int, float)) \
                    and e['ptt_on'] >= since:
                keys.append(e)
        if not keys:
            out(f"FAIL {st}: the PTT lead: no key in this leg told its lead (status.arq.tx, status.ale.key_leads)")
            rc = 1
            continue
        leads = sorted(k['lead_ms'] for k in keys)
        med = leads[len(leads) // 2]
        sets = {k.get('lead_set_ms') for k in keys}
        early = sum(1 for k in keys if k.get('stamp') == 'before_ptt')
        set_ms = next(iter(sets)) if len(sets) == 1 else None
        out(f"MEASURED {st}: the PTT lead, PTT on to the audio's start: {len(leads)} keys "
            f"({sum(1 for k in keys if k.get('what') == 'arq')} ARQ, {sum(1 for k in keys if k.get('what') != 'arq')} "
            f"ALE), least {leads[0]} ms, median {med} ms, most {leads[-1]} ms, set to "
            f"{set_ms if set_ms is not None else 'not one value: ' + ', '.join(map(str, sorted(sets, key=str)))} ms"
            + (f"; {early} stamped before PTT was asked on (a draws-txwav before ptt_order)" if early else ''))
        if not isinstance(set_ms, (int, float)):
            out(f"FAIL {st}: the PTT lead: its keys do not report the one lead they were set to "
                f"({', '.join(map(str, sorted(sets, key=str)))})")
            rc = 1
        elif abs(med - set_ms) > LEAD_TOLERANCE_MS:
            out(f"FAIL {st}: the PTT lead: median {med} ms, {med - set_ms:+.1f} ms off its setting {set_ms} ms, past "
                f"{LEAD_TOLERANCE_MS} ms (one 141B tone period)")
            rc = 1
        else:
            out(f"PASS {st}: the PTT lead: median {med} ms, {med - set_ms:+.1f} ms off its setting {set_ms} ms, within "
                f"{LEAD_TOLERANCE_MS} ms (one 141B tone period)")
    return rc


class LiveReadTimeout(Exception):
    """Escape all per-screen retries while still unwinding the relay owners."""


def live_read_timeout(signum, frame):
    raise LiveReadTimeout()


def after_grant(caller, called, ios, addrs, on_kiosk, out, scanning, pick, traffic, keep, arq, reply_windows=False,
                arq_mode=None):
    """Steps 3 to 8 (the module's docstring): every check runs and prints its line; the exit code."""
    rc = 0
    t_leg = time.time() - 5  # the frames measured in this leg (8d), on the wall clock the stations stamp them by
    t_keys = now() - 5  # the keys in this leg (8e), on the leg's clock, as 6c reads status.arq's stamps
    ready = traffic_ready(traffic, caller, out)
    # 3. the caller places the ALE call from its kiosk, and BOOK shows it linked
    w = watch_call(caller, called)
    try:
        (state, line), keys = on_kiosk(ios[caller], lambda d: aw.ale_call_walk(ios[caller], d, addrs[called], channel=pick))
    except aw.NotApplicable as e:
        traffic.stop()
        out(f"not run: {caller}: {e}")
        return EXIT_NOT_RUN
    except FAILURES as e:
        state, line = None, f"{why(e)}{screen_note(ios[caller], 'book call', e)}"
    linked = state == "linked"
    if not linked:
        traffic.stop()
    t_up = now()
    miss = call_miss(w, caller, called, "the ALE call did not link and the called station logged no call") \
        if state is not None and not linked else None
    mode_table.record("ale", caller, linked, line, miss)
    if miss:   # nothing after the call can run without the link: logged, not failed (#190)
        out(miss)
        return 0
    if state is None:
        out(f"FAIL {caller}: {line}")
        rc = 1
    elif not linked:
        out(f"FAIL {caller}: BOOK: {aw.mask(line)}")
        rc = 1
    else:
        out(f"PASS {caller}: BOOK: {aw.mask(line)} (pressed {' '.join(keys)})")
        # The CLI owns the real-time timer. A stalled relay must fail the
        # proof without spending the whole idle interval before the first send.
        previous = signal.signal(signal.SIGALRM, live_read_timeout)
        t_reads = now()
        try:
            signal.setitimer(signal.ITIMER_REAL, max(0.001, LINK_READ_S - (t_reads - t_up)))
            if reply_windows:
                rc = read_ale_reply_window(caller, called, ios, addrs, t_leg, out) or rc
            else:
                rc = reply_checks(caller, called, ios, addrs, line, out) or rc
            # 4. the link up on MAIN at both ends, and the called station's BOOK
            rc = main_reads(caller, called, ios, addrs, 'up', on_kiosk, out) or rc
            rc = called_book_read(caller, called, ios, addrs, on_kiosk, out) or rc
        except LiveReadTimeout:
            out(f"FAIL {caller}: live link checks timed out before traffic ({LINK_READ_S:g} s budget)")
            rc = 1
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        out(f"MEASURED {caller}: the link-up reads took {now() - t_reads:.0f} s, ending "
            f"{now() - t_up:.0f} s after BOOK showed the link")
        # The runner owns both kiosks until it returns. Its receipt wait can outlast Twa.
        traffic.go()
    # 3t. the message on the link, and its receipt, from the screens
    rc = traffic_checks(traffic, ready, linked, caller, called, t_up, out) or rc
    if linked:
        # 5. the caller ends it with r, or Twa ended it first (a valid 141B end)
        rc = end_or_twa(caller, called, ios, addrs, on_kiosk, out) or rc
        # 6. MAIN at both ends shows the end (and the called station is free for the next call)
        rc = main_reads(caller, called, ios, addrs, 'ended', on_kiosk, out) or rc
    else:
        out(f"FAIL {caller}: the link-up reads, its end and MAIN's end: not made, the call did not link")
        rc = 1
    # 6b. the link past the old bound: traffic keeps it up past 120 s, then r ends it
    rc = outlive_link(caller, called, ios, addrs, pick, on_kiosk, out, keep) or rc
    # 6c. a message by ARQ on the link, the called station's drop set and always cleared, then r ends it
    mode_arg = {"arq_mode": arq_mode} if arq_mode else {}
    rc = arq_link(caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows=reply_windows, **mode_arg) or rc
    # 7. the end key on its own: one more call, ended with r the moment BOOK shows it linked; first, nothing refused
    # since 6c's r
    rc = refused_after_r(ios, "the end key", out) or rc
    rc2, linked2 = end_key_link(caller, called, ios, addrs, pick, on_kiosk, out)
    rc = rc2 or rc
    # 8. after the end, every check: Incoming first (it holds 60 s), MAIN's end at both, then scan_cue
    if scanning:
        rc = incoming_read(caller, called, ios, addrs, on_kiosk, out) or rc
    if linked2:
        rc = main_reads(caller, called, ios, addrs, 'ended', on_kiosk, out) or rc
    if scanning:
        try:
            rc = scan_checks(ios[caller], ios[called], pick, out) or rc
        except FAILURES as e:
            out(f"FAIL {called}: status.scan_cue could not be read: {why(e)}")
            rc = 1
        # 8d. each station reads the other's frames over its floor (its controller, read only)
        rc = level_checks({caller: ios[caller], called: ios[called]}, addrs, t_leg, out) or rc
    # 8e. each station's PTT lead over its keys in the leg, against its setting (its controller, read only)
    rc = lead_checks({caller: ios[caller], called: ios[called]}, t_keys, out) or rc
    return rc


def reply_checks(caller, called, ios, addrs, line, out):
    """3a. The reply window, read from the caller's BOOK line, confirmed by ale_calls; MEASURED late terms. 0 or 1."""
    ok, said = aw.reply_verdict(line)
    try:
        differs = aw.reply_confirmed(ios[caller], addrs[called], line)
    except FAILURES as e:
        differs = f"ale_calls could not confirm it: {why(e)}"
    if differs:
        ok, said = False, differs
    out(f"{'PASS' if ok else 'FAIL'} {caller}: BOOK: {aw.mask(said)}")
    shown = aw.reply_start(line) or {}
    for term, ms in (shown.get('measured') or {}).items():
        out(f"MEASURED {caller}: BOOK: {aw.MEASURED_WORDS[term]}, late by {ms:.1f} ms (taken off the reply start)")
    return 0 if ok else 1


def called_book_read(caller, called, ios, addrs, on_kiosk, out):
    """4. The called station's BOOK, read only: the link to the caller, and its answer phase by phase (MEASURED)."""
    try:
        lines, _ = on_kiosk(ios[called], lambda d: aw.ale_book_read(ios[called], d, caller=addrs[caller]))
    except FAILURES as e:
        out(f"FAIL {called}: BOOK: {why(e)}{screen_note(ios[called], 'book read', e)}")
        return 1
    rc = 0
    link = aw.book_links(lines, to=addrs[caller], role="called", io=ios[called])   # book-ale-link: the caller called this station
    if link:
        out(f"PASS {called}: BOOK: {aw.mask(link[0])}")
    else:
        out(f"FAIL {called}: BOOK shows no link to the caller: {aw.mask('; '.join(lines)) or 'no ALE line'}")
        rc = 1
    answered = next(iter(aw.book_answers(lines, addrs[caller], ("linked", "failed"))), '')
    for x in aw.answer_measure_lines(answered):
        out(f"MEASURED {called}: BOOK: {aw.mask(x)}")
    return rc


def twa_end(caller, called, ios, addrs):
    """Whether the caller's link to the called station ended on Twa (MIL-STD-188-141B A.5.5.3.5.2), read only from
    ale_calls: (True, words) when the caller's newest call to it reads ended, why "no activity for Twa" (or its
    courtesy TWAS after Twa), or ended by the called station's TWAS while the called station's own newest answer of
    the caller reads its end as Twa's;
    else (False, what ale_calls reads)."""
    row = next((c for c in aw.ale_calls_read(ios[caller]).get('calls') or [] if c.get('to') == addrs[called]), {})
    st, w = row.get('state'), row.get('why') or ''
    if st == 'ended' and w in TWA_WHYS:
        return True, f"its ale_calls reads the call ended: {w}"
    if st == 'ended' and w == PEER_TWAS_WHY:
        far = next((a for a in aw.ale_calls_read(ios[called]).get('answers') or [] if a.get('from') == addrs[caller]), {})
        if far.get('result') == 'released' and far.get('why') in TWA_WHYS:
            return True, (f"its ale_calls reads the call ended: {PEER_TWAS_WHY}, and {called}'s reads its end of the "
                          f"link: {far['why']}")
        return False, (f"its ale_calls reads the call ended: {PEER_TWAS_WHY}, and {called}'s reads its end "
                       f"{far.get('result')}: {far.get('why') or 'no why'}")
    return False, f"its ale_calls reads the call {st or 'not at all'}{': ' + w if w else ''}"


def end_or_twa(caller, called, ios, addrs, on_kiosk, out):
    """5. The caller's BOOK, r, y: the link ended. Where the screen says it could not (nothing to end, or not
    ended), and ale_calls reads the link ended on Twa, that is a valid 141B end (Alex, 2026-12-01). 0 or 1."""
    try:
        said, keys = on_kiosk(ios[caller], lambda d: aw.ale_end_walk(ios[caller], d, addrs[called]))
        out(f"PASS {caller}: BOOK: {aw.mask(said)} (pressed {' '.join(keys)})")
        return 0
    except FAILURES as e:
        shown = why(e)
        note = screen_note(ios[caller], 'book end', e)
    try:
        ok, read = twa_end(caller, called, ios, addrs)
    except FAILURES as e:
        ok, read = False, f"ale_calls could not be read: {why(e)}"
    if ok:
        out(f"PASS {caller}: the link ended on Twa before r, a valid 141B end (MIL-STD-188-141B A.5.5.3.5.2): BOOK r: "
            f"{aw.mask(shown)}; {aw.mask(read)}")
        return 0
    out(f"FAIL {caller}: ending the link: {aw.mask(shown)}{note}; {aw.mask(read)}")
    return 1


def frame_gaps(res, station_key, t_up, t_end):
    """The gaps between frames on the link at one station (keepLink's frames: A the caller, B the called station),
    each frame at when its core reported it, from the link up (BOOK linked) to r: (the longest gap in s, own frames,
    received frames, between what), or None when the result has no frames."""
    fr = [f for f in (res or {}).get('frames') or [] if f.get('station') == station_key
          and isinstance(f.get('at_ms'), (int, float)) and not isinstance(f.get('at_ms'), bool)
          and t_up <= f['at_ms'] / 1000.0 <= t_end]
    if not fr:
        return None
    marks = [(t_up, 'the link up')] + sorted((f['at_ms'] / 1000.0, f.get('what') or 'a frame') for f in fr) + [(t_end, 'r')]
    worst = max(zip(marks, marks[1:]), key=lambda p: p[1][0] - p[0][0])
    return (worst[1][0] - worst[0][0], sum(1 for f in fr if f.get('own')), sum(1 for f in fr if not f.get('own')),
            f"{worst[0][1]} and {worst[1][1]}")


def utc(t):
    """The leg's epoch time t as status.arq's stamps read (UTC, ms), to compare with them (the hosts keep chrony)."""
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def epoch(text):
    """A status.arq stamp (UTC, ms) as epoch seconds, or None."""
    try:
        return datetime.datetime.strptime(str(text)[:23], "%Y-%m-%dT%H:%M:%S.%f").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def link_end(st, t_up):
    """The first ALE link end a station's controller stamped after the link up (status.arq.ale_ends), epoch seconds,
    or None."""
    ends = sorted(x for x in (epoch(e.get("at")) for e in st.get("ale_ends") or []) if x is not None and x > t_up)
    return ends[0] if ends else None


def air_gap(st, t_up, t_end):
    """The longest time with nothing on the air at a station, from the link up to r (issue #92), or to the link's end
    when its controller stamped that first (status.arq.ale_ends; issue #94: the quiet after Twa has ended the link is
    not the link's), from its controller's status.arq: its own keys (each transmission keyed, from its key's end less
    its air time to its end) and each burst it heard (its carrier, by sample time, to its hand-over). (seconds,
    between what, own keys, bursts heard), or None with nothing read."""
    ended = link_end(st, t_up)
    stop = 'r'
    if ended is not None and ended < t_end:
        t_end, stop = ended, "the link's end"
    spans = []
    for e in st.get('tx') or []:
        end = epoch(e.get('done_at')) if e.get('result') == 'sent' else None
        if end is not None:
            spans.append((end - float(e.get('air_s') or 0), end, 'its own key'))
    for b in st.get('bursts') or []:
        end = epoch(b.get('at'))
        if end is not None:
            spans.append((epoch(b.get('carrier_at')) or end, end, 'a burst heard'))
    spans = sorted(x for x in spans if x[1] >= t_up and x[0] <= t_end)
    if not spans:
        return None
    own = sum(1 for x in spans if x[2] == 'its own key')  # this window's alone: status.arq keeps earlier links' too
    worst, at, last, what = 0.0, f'the link up and {stop}', t_up, 'the link up'
    for a, b, kind in spans + [(t_end, t_end, stop)]:
        if a - last > worst:
            worst, at = a - last, f"{what} and {kind}"
        if b > last:
            last, what = b, kind
    return worst, at, own, len(spans) - own


def gap_lines(res, caller, called, t_up, t_end, out, ios=None):
    """6b's lines. Per station, the longest time with nothing on the air from the link up to r, from its controller's
    status.arq (air_gap), against Twa: reaching it while the link held FAILs (a 141B A.5.5.3.5.2 check the link's
    holding alone does not make). Then, apart and named as what they are, the core's message states' longest gap
    (each core read each second; an ARQ message reads sent when its node confirms delivery, so this is never air
    time). 0 or 1."""
    rc = 0
    for st, key in ((caller, 'A'), (called, 'B')):
        g, err, upto = None, "its controller was not read", 'r'
        if ios:
            try:
                s = arq_status(ios[st])
                g, err = air_gap(s, t_up, t_end), "no transmission or burst in its status.arq"
                end = link_end(s, t_up)
                upto = 'its end, before r' if end is not None and end < t_end else 'r'
            except FAILURES as e:
                g, err = None, f"its controller could not be read: {why(e)}"
        if g is None:
            out(f"FAIL {st}: on the link past the old bound: the air at {st} not measured ({err})")
            rc = 1
        else:
            out(f"MEASURED {st}: on the link past the old bound, the longest time with nothing on the air at {st} was "
                f"{g[0]:.1f} s (Twa {TWA_S} s), between {g[1]}; {g[2]} of its own keys and {g[3]} bursts heard, from "
                f"its controller's status.arq, from the link up to {upto}")
            ok = g[0] < TWA_S
            out(f"{'PASS' if ok else 'FAIL'} {st}: on the link past the old bound, the air never went quiet for Twa "
                f"while the link held ({g[0]:.1f} s at most, Twa {TWA_S} s)")
            rc = rc or (0 if ok else 1)
        c = frame_gaps(res, key, t_up, t_end)
        if c is not None:
            out(f"MEASURED {st}: the core's message states on that link (each core read each second; a message with ARQ "
                f"reads sent when its node confirms delivery, so not air time): the longest between them {c[0]:.0f} s, "
                f"between {c[3]}; {c[1]} of its own and {c[2]} received")
    return rc


def arq_late_keys(st, t_up):
    """Issue #95, from one station's status.arq: (its link's end, the keys on the link, those that started after the
    end, the frames cancelled at it). The end: the first ALE end stamped from t_up on (ale_ends), epoch seconds, or
    None. A key: a transmission sent, from its start (key_at, else its end less its air time) at or after t_up, as
    (start, entry). A key that started before the end and keyed across it is let finish (docs/station-controller.md,
    "A frame held at the link's end") and is not late."""
    end = link_end(st, t_up)
    keys = []
    for e in st.get('tx') or []:
        if e.get('result') != 'sent':
            continue
        k = epoch(e.get('key_at'))
        if k is None and epoch(e.get('done_at')) is not None:
            k = epoch(e['done_at']) - float(e.get('air_s') or 0)
        if k is not None and k >= t_up:
            keys.append((k, e))
    late = [(k, e) for k, e in keys if end is not None and k > end]
    cancelled = [e for e in st.get('tx') or [] if e.get('result') == 'cancelled'
                 and (epoch(e.get('cancelled_at')) or 0) >= t_up]
    return end, keys, late, cancelled


def arq_link_end_gate(ios, stations, t_up, what, out):
    """6b and 6c (issue #95): at each station, no ARQ key started after its own link's end, read from its controller's
    status.arq once MAIN shows the end on both. A key with no end stamped fails too: the gate cannot be read. 0 or 1."""
    rc = 0
    for st in stations:
        try:
            end, keys, late, cancelled = arq_late_keys(arq_status(ios[st]), t_up)
        except FAILURES as e:
            out(f"FAIL {st}: {what}: no ARQ key started after the link's end: its controller could not be read: {why(e)}")
            rc = 1
            continue
        tail = (f"; {len(cancelled)} frame{'s' if len(cancelled) != 1 else ''} cancelled at the end"
                if cancelled else "")
        if keys and end is None:
            out(f"FAIL {st}: {what}: no ARQ key started after the link's end: {len(keys)} keys on the link and no "
                f"end stamped in status.arq.ale_ends")
            rc = 1
        elif late:
            out(f"FAIL {st}: {what}: no ARQ key started after the link's end: {len(late)} did, "
                f"{', '.join(f'{k - end:.1f} s after it' for k, _ in late[:3])} "
                f"({[f.get('type') for _, e in late[:3] for f in e.get('frames') or []][:6]}){tail}")
            rc = 1
        else:
            at = utc(end)[11:23] if end is not None else "none stamped"
            out(f"PASS {st}: {what}: no ARQ key started after the link's end (its end {at}; {len(keys)} keys on the "
                f"link){tail}")
    return rc


REFUSED_AFTER_R = {}  # station: the stamp of an r, until the next call's check (refused_after_r)


def mark_r(ios, stations):
    """An r ended a link: status.arq.refused must not grow from here to the next call (issue #90)."""
    for st in stations:
        REFUSED_AFTER_R[st] = utc(now())


def refused_after_r(ios, what, out):
    """Before the next call: a PASS or FAIL line per station marked by mark_r, for each refusal of its controller since
    that r (a BREAK, or any frame of the old link, refused once the ALE link was gone: issue #90). 0 or 1."""
    rc = 0
    for st, mark in list(REFUSED_AFTER_R.items()):
        del REFUSED_AFTER_R[st]
        try:
            got = [e for e in arq_status(ios[st]).get('refused') or [] if str(e.get('at') or '') > mark]
        except FAILURES as e:
            out(f"FAIL {st}: {what}: nothing refused after the r before it: its controller could not be read: {why(e)}")
            rc = 1
            continue
        ok = not got
        out(f"{'PASS' if ok else 'FAIL'} {st}: {what}: nothing refused after the r before it, up to this call"
            + ('' if ok else f": {len(got)}, {[(e.get('frames'), aw.mask(str(e.get('why')))) for e in got[:3]]}"))
        rc = rc or (0 if ok else 1)
    return rc


def wait_arq_release(ios, stations, t_up, out):
    """6b. A sent key can still await confirmation. Check submissions and active keys on this link."""
    since = utc(t_up)
    deadline = time.monotonic() + ARQ_RELEASE_WAIT_S
    while True:
        pending = []
        for st in stations:
            try:
                status = arq_status(ios[st])
                if not all(isinstance(status.get(k), list) for k in ("requests", "tx")):
                    raise aw.DriverError("missing status.arq request or transmission history")
            except FAILURES as e:
                out(f"FAIL {st}: before r on the link past the old bound: {why(e)}")
                return 1
            for req in status["requests"]:
                if req.get("submitted_at", "") >= since and req.get("state") == "with the node":
                    pending.append(f"{st} {req['kind']} request ({req['state']})")
            for tx in status["tx"]:
                if tx.get("at", "") >= since and tx.get("result") == "taken":
                    kinds = ", ".join(f["type"] for f in tx["frames"])
                    pending.append(f"{st} {kinds} ({tx.get('state') or tx['result']})")
        if not pending:
            return 0
        left = deadline - time.monotonic()
        if left <= 0:
            out(f"FAIL before r on the link past the old bound: ARQ still unconfirmed or in flight after "
                f"{ARQ_RELEASE_WAIT_S} s: " + ", ".join(pending))
            return 1
        poll = min(ARQ_RELEASE_POLL_S, left)
        time.sleep(poll)


def outlive_link(caller, called, ios, addrs, pick, on_kiosk, out, keep):
    """6b. A call the same way; once BOOK shows it linked, the caller's messages and the called station's receipts,
    strictly alternating, on the link for LEG_KEEP_S (keep). Once keep has let the kiosks go, the
    caller's ale_calls reads it still linked at least OLD_BOUND_S after BOOK showed it, then both stations finish ARQ before BOOK r, y;
    then keep's lines, the longest gap at each station up to r, and MAIN on both showing the end. 0 or 1."""
    ready = traffic_ready(keep, caller, out, what="the link past the old bound")
    try:
        (state, line), keys = on_kiosk(ios[caller], lambda d: aw.ale_call_walk(ios[caller], d, addrs[called], channel=pick))
    except (aw.NotApplicable,) + FAILURES as e:
        keep.stop()
        out(f"FAIL {caller}: the link past the old bound: the call: {why(e)}{screen_note(ios[caller], 'book call keep', e)}")
        return 1
    mode_table.record("ale", caller, state == "linked", line)
    if state != "linked":
        keep.stop()
        out(f"FAIL {caller}: the link past the old bound: the call: BOOK: {aw.mask(line)}")
        return 1
    keep.go()
    t_up = now()
    out(f"PASS {caller}: the link past the old bound: the call: BOOK: {aw.mask(line)} (pressed {' '.join(keys)})")
    rc = 0
    if ready and not keep.wait_done(LEG_KEEP_DONE_S):
        out(f"FAIL {caller}: the link past the old bound: the traffic did not end and let the kiosks go within "
            f"{LEG_KEEP_DONE_S} s")
        rc = 1
    try:
        row = next((c for c in aw.ale_calls_read(ios[caller]).get('calls') or [] if c.get('to') == addrs[called]), {})
    except FAILURES as e:
        row = {'state': None, 'why': f"ale_calls could not be read: {why(e)}"}
    lived = now() - t_up
    if row.get('state') == 'linked' and lived >= OLD_BOUND_S:
        out(f"PASS {caller}: the link outlived the old bound ({OLD_BOUND_S} s) while traffic flowed: ale_calls reads it "
            f"linked {lived:.0f} s after BOOK showed it")
    else:
        out(f"FAIL {caller}: the link past the old bound: ale_calls reads the call {row.get('state') or 'not at all'}"
            f"{': ' + row['why'] if row.get('why') else ''}, {lived:.0f} s after BOOK showed it linked "
            f"(it must read linked past {OLD_BOUND_S} s)")
        rc = 1
    rc = wait_arq_release(ios, (caller, called), t_up, out) or rc
    try:
        said, keys = on_kiosk(ios[caller], lambda d: aw.ale_end_walk(ios[caller], d, addrs[called]))
        t_end = now()
        out(f"PASS {caller}: the link past the old bound: ended with r: BOOK: {aw.mask(said)} (pressed {' '.join(keys)}), "
            f"{t_end - t_up:.0f} s after BOOK showed the link")
    except FAILURES as e:
        t_end = now()
        out(f"FAIL {caller}: the link past the old bound: BOOK r did not end it: {why(e)}"
            f"{screen_note(ios[caller], 'book end keep', e)}")
        rc = 1
    mark_r(ios, (caller, called))
    keep.end()
    rc = traffic_checks(keep, ready, True, caller, called, t_up, out, what="past the old bound") or rc
    rc = gap_lines(keep.last[0] if ready else None, caller, called, t_up, t_end, out, ios) or rc
    rc = main_reads(caller, called, ios, addrs, 'ended', on_kiosk, out) or rc
    return arq_link_end_gate(ios, (caller, called), t_up, "the link past the old bound", out) or rc


# ---- 6c. a message by ARQ on the link --------------------------------------------------------------------------------
def ctl(io, req):
    """gale-rx's control socket at a station: a reply, or DriverError when the leg opened it with none."""
    io.open()
    if not getattr(io, 'ctl', None):
        raise aw.DriverError(f'{io.station}: opened with no control socket (ctl=False)')
    return aw.line_call(io.ctl, req)


def arq_status(io):
    """status.arq of the station's controller (read only) with its records (arq history: the plain status leaves
    them out), or {} when it has none."""
    return ctl(io, {'cmd': 'status', 'arq': 'history'}).get('arq') or {}


ARQ_STAMPS = (('tx', 'at'), ('rx', 'at'), ('resent', 'again_at'), ('refused', 'at'), ('turnarounds', 'at'),
              ('requests', 'submitted_at'))


def arq_mark(st):
    """The last stamp in status.arq, its own clock (UTC text, arq_ctl now_text): entries after it are this case's. Its
    lists keep only their last few, so they are read by stamp, never by index."""
    stamps = [str(e.get(k) or '') for lst, k in ARQ_STAMPS for e in st.get(lst) or []]
    stamps += [str(e.get('at') or '') for e in (st.get('test_drop') or {}).get('dropped') or []]
    return max(stamps, default='')


def arq_since(st, lst, mark, key='at'):
    return [e for e in st.get(lst) or [] if str(e.get(key) or '') > mark]


def arq_drop(io, spec):
    """The called station's test drop set (spec) or cleared (''), and read back: (ok, what its status says)."""
    r = ctl(io, {'cmd': 'arq_test_drop', 'spec': spec})
    got = (arq_status(io).get('test_drop') or {}).get('setting')
    return r.get('ok') is True and (got or '') == spec, f"{r.get('error') or 'ok'}; status.arq.test_drop reads {got or 'none'}"


def arq_tx_mode(io, mode):
    """Set or clear the request override and verify the controller's readback."""
    reply = ctl(io, {"cmd": "arq_tx_mode", "mode": mode})
    got = arq_status(io).get("tx_mode") or {}
    if mode:
        matches = got.get("from") == "request" and got.get("setting") == mode
    else:
        matches = bool(got) and got.get("from") in (None, "conf")
    return reply.get("ok") is True and matches, (
        f"{reply.get('reason') or 'ok'}; status.arq.tx_mode reads {got.get('setting') or 'none'}"
        f" ({got.get('from') or 'no override'})")


def arq_ready_line(caller, called, ios, out):
    """Both controllers run their 5066 node with the radio as its air (s5066-air radio, the Appendix A transmitter):
    a PASS or FAIL line; True when they do."""
    seen, ok = [], True
    for st in (caller, called):
        a = arq_status(ios[st])
        air = a.get('air') or {}
        good = bool(a.get('ready')) and air.get('kind') == 'radio' and bool(air.get('ready'))
        ok = ok and good
        seen.append(f"{st}: node {'ready' if a.get('ready') else 'not ready'}, air {air.get('kind') or 'none'}"
                    f"{' ready' if air.get('ready') else ' not ready'}{'' if good else f" ({a.get('why') or air})"}")
    out(f"{'PASS' if ok else 'FAIL'} {called}: the message by ARQ: both stations run their 5066 node on the radio: "
        f"{'; '.join(seen)}")
    return ok


def arq_gate(caller, called, before, after, out, data_miss=None, receipt_skipped=False, confirm_loss=None,
             observed=None):
    """Alex's resend gate, from the two controllers' status.arq (read only): the called station dropped the 3rd data
    frame once, the caller's node resent it, the called station took it on the second try, every data frame of the
    message reached the called station's node, the caller's node confirmed it whole (the caller's request
    delivered), and the receipt went back by ARQ and was confirmed (the called station's request delivered). Each a
    PASS or FAIL line; 0 or 1."""
    ca, cb = after[called], after[caller]
    mc, mb = before[called], before[caller]
    rc = 0
    dropped = [x for x in (ca.get('test_drop') or {}).get('dropped') or [] if str(x.get('at') or '') > mc]
    fsn = dropped[0].get('fsn') if dropped else None
    sent = [e for e in arq_since(cb, 'tx', mb) if e.get('result') == 'sent']
    fsns = []
    for e in sent:
        for f in e.get('frames') or []:
            if f.get('type') in ('DATA-ONLY', 'DATA-ACK') and f.get('kind') == 'operator data' and f.get('fsn') not in fsns:
                fsns.append(f.get('fsn'))
    third = fsns[2] if len(fsns) >= 3 else None
    ok = len(fsns) >= 3
    out(f"{'PASS' if ok else 'FAIL'} {caller}: the message by ARQ: {len(fsns)} data frames keyed (at least 3)")
    rc = rc or (0 if ok else 1)
    ok = len(dropped) == 1 and fsn is not None and fsn == third
    out(f"{'PASS' if ok else 'FAIL'} {called}: the message by ARQ: the test drop took {len(dropped)} data frame(s)"
        f"{f', sequence {fsn}' if dropped else ''} (it must take one, the message's 3rd"
        f"{f', sequence {third}' if third is not None else ''})")
    rc = rc or (0 if ok else 1)
    if data_miss:
        out(f"not run: {caller} to {called}: link lost: resend, second try, all frames received, "
            "transfer confirmation and receipt confirmation")
        return rc
    resent = [x for x in arq_since(cb, 'resent', mb, 'again_at') if fsn is not None and x.get('fsn') == fsn]
    ok = bool(resent)
    out(f"{'PASS' if ok else 'FAIL'} {caller}: the message by ARQ: its node resent the dropped frame"
        + (f" (sequence {fsn}, {resent[0].get('wait_s')} s after the first)" if resent else
           f": no resend of sequence {fsn} in status.arq.resent" if fsn is not None else ": nothing was dropped to resend"))
    rc = rc or (0 if ok else 1)
    heard = [e.get('result') for e in arq_since(ca, 'rx', mc) if fsn is not None and e.get('fsn') == fsn
             and str(e.get('type') or '').startswith('DATA')]
    ok = heard[:2] == [ARQ_DROP_WHY, 'to the node']
    out(f"{'PASS' if ok else 'FAIL'} {called}: the message by ARQ: the dropped frame taken on the second try "
        f"(heard: {heard or 'never'})")
    rc = rc or (0 if ok else 1)
    # The node puts them in order (a frame after the dropped one arrives first, as ARQ allows); the text whole and in
    # order is read on the called station's MSG-VIEW (the walk's step).
    taken = []
    for e in arq_since(ca, 'rx', mc):
        if e.get('result') == 'to the node' and str(e.get('type') or '').startswith('DATA') and e.get('fsn') in fsns \
                and e.get('fsn') not in taken:
            taken.append(e.get('fsn'))
    ok = bool(fsns) and sorted(taken) == sorted(fsns)
    out(f"{'PASS' if ok else 'FAIL'} {called}: the message by ARQ: every data frame reached its node "
        f"(sent {fsns}, taken in the order {taken})")
    rc = rc or (0 if ok else 1)
    if observed == caller:
        out(f"not run: {caller}: message confirmation: observation timeout")
        out(f"not run: {called}: receipt confirmation: the walk stopped at the message's observation timeout")
        return rc
    elif confirm_loss == caller:
        out(f"not run: {caller}: message confirmation lost to link quality")
    else:
        done = [r for r in arq_since(cb, 'requests', mb, 'submitted_at') if r.get('kind') == 'operator']
        whole = [r for r in done if r.get('state') == 'delivered']
        ok = bool(whole)
        out(f"{'PASS' if ok else 'FAIL'} {caller}: the message by ARQ: its node confirmed the transfer to the next hop (the "
            f"far station's receipt proves delivery): {', '.join(str(r.get('state')) for r in done) or 'no request'}")
        rc = rc or (0 if ok else 1)
    if observed == called:
        out(f"not run: {called}: receipt confirmation: observation timeout")
        return rc
    if confirm_loss == called:
        out(f"not run: {called}: receipt confirmation lost to link quality")
        return rc
    if receipt_skipped:
        out(f"not run: {called}: receipt confirmation: inbox timed out before the receipt step")
        return rc
    back = [r for r in arq_since(ca, 'requests', mc, 'submitted_at') if r.get('kind') == 'operator']
    ok = any(r.get('state') == 'delivered' for r in back)
    out(f"{'PASS' if ok else 'FAIL'} {called}: the message by ARQ: the receipt went back by ARQ and was confirmed "
        f"delivered: {', '.join(str(r.get('state')) for r in back) or 'no request'}")
    rc = rc or (0 if ok else 1)
    return rc


def key_end(t):
    """A turnaround's key end, as epoch seconds: key_end_at, else its stamp less delivered_ms."""
    e = epoch(t.get('key_end_at'))
    if e is None and epoch(t.get('at')) is not None and isinstance(t.get('delivered_ms'), (int, float)):
        e = epoch(t.get('at')) - t['delivered_ms'] / 1000
    return e


def in_window(t, window):
    k = key_end(t)
    return k is not None and window[0] <= k <= window[1]


def ale_reply_window(caller, called, caller_addr, called_addr, since):
    """Both endpoints must report the same live exchange since the caller began."""
    tx = next((e for e in caller.get("last", []) if e.get("to") == called_addr
               and e.get("role") == "caller" and e.get("result") == "linked"
               and (epoch(e.get("at")) or 0) >= since), {})
    rx = next((e for e in called.get("call_handoffs", []) if e.get("from") == caller_addr
               and e.get("to") == called_addr and e.get("controller_utc", 0) >= since), {})
    fields = tuple(tx.get(k) for k in ("reply_ms", "reply_early_ms", "twr_ms", "tune_ms"))
    fields += (tx.get("call_audio_end_utc"), rx.get("controller_utc"))
    if not all(type(v) in (float, int) for v in fields):
        return False, ["missing linked reply bounds, configured tune time or called controller handoff"]
    start, early, twr, tune, end, handoff = fields
    start -= (tx.get("reply_tx_start_ms") or 0) + (tx.get("reply_rx_path_ms") or 0)
    window = twr + tune
    margin = window - start - early
    elapsed = (handoff - end) * 1000
    return start >= 0 and margin >= 0, [
        f"ALE reply start {start:.1f} ms, early bound {early:.1f} ms, "
        f"{'Twrt' if tune else 'Twr'} {window:.1f} ms, margin {margin:.1f} ms",
        f"ALE burst end to controller handoff {elapsed:.1f} ms",
    ]


def read_ale_reply_window(caller, called, ios, addrs, since, out):
    try:
        states = [ctl(ios[st], {"cmd": "status"}).get("ale") or {} for st in (caller, called)]
        ok, evidence = ale_reply_window(*states, addrs[caller], addrs[called], since)
    except FAILURES as e:
        ok, evidence = False, [why(e)]
    out(f"{'PASS' if ok else 'FAIL'} {caller} to {called}: " + "; ".join(evidence))
    return 0 if ok else 1


def arq_acknowledges(frame, fsn):
    lwe = frame.get("rx_lwe")
    if lwe is None:
        return False
    if 0 < (lwe - fsn) % 256 <= 128:
        return True
    bit = (fsn - lwe - 1) % 256
    acks = bytes.fromhex(frame.get("acks") or "")
    return bit < len(acks) * 8 and bool(acks[bit // 8] & (1 << (bit % 8)))


def arq_ack_miss(watch, src, dst, dst_status, since, evidence):
    """The LINK QUALITY line when the timing check's one failure is an unexpected data ACK timeout at src and src's
    110A decoder delivered fewer of dst's bursts than dst keyed in the window (#190; choice 6 run 20261211T101150Z:
    gangleri's ACK reached har at 2.1 dB, below the gate), else None (the step fails as before)."""
    if list(evidence) != ["unexpected data ACK timeout"]:
        return None
    what = f"the message by ARQ: {src}'s node waited out a data ACK from {dst}"
    sent = [e for e in dst_status.get("tx", []) if e.get("result") == "sent" and e.get("at", "") >= since]
    reasons = []
    if watch is None:
        reasons.append("missing #190 link quality watch")
    elif not sent:
        reasons.append(f"no sent bursts recorded by {dst} in the window")
    else:
        keys = [(epoch(e["at"]), epoch(e.get("key_at")), epoch(e.get("done_at"))) for e in sent]
        miss = watch.judge(what, expected=len(sent), reasons=reasons, arq_keys=keys)
        if miss:
            return miss
    evidence.extend([what, *reasons])
    return None


def arq_reply_windows(sender, receiver, since, mode=None):
    """Correlate transmitted data, the live D_PDU handoff, and the peer's first positive ACK."""
    import appa_tx
    limit, rate = sender.get("ack_wait_ms"), sender.get("data_rate")
    preamble = PREAMBLE_600S_S
    if mode:
        rate, _ = appa_tx.MODES[mode]
        preamble = 4.8 if mode.endswith("L") else PREAMBLE_600S_S
    if type(limit) is not int or limit <= 0 or (not mode and rate != appa_tx.MODES["600S"][0]):
        return False, ["missing configured ACK timer or unsupported data rate for the Appendix A timing check"]
    tx = [e for e in sender.get("tx", []) if e.get("result") == "sent" and e.get("at", "") >= since]
    replies = [e for e in receiver.get("tx", []) if e.get("result") == "sent" and e.get("at", "") >= since]
    heard = [e for e in receiver.get("rx", []) if e.get("source") == "live-110a" and e.get("at", "") >= since]
    heard_acks = [e for e in sender.get("rx", []) if e.get("source") == "live-110a"
                  and e.get("result") == "to the node" and e.get("at", "") >= since]
    drops = [e for e in receiver.get("test_drop", {}).get("dropped", []) if e.get("at", "") >= since]
    timeouts = sender.get("ack_timeouts")
    if not isinstance(timeouts, list):
        return False, ["node ACK timeout evidence is missing"]
    expired = [fsn for e in timeouts if e.get("at", "") >= since for fsn in e["fsns"]]
    allowed = {d["fsn"] for d in drops}
    if len(drops) > 1 or any(fsn not in allowed for fsn in expired) or len(expired) > len(drops):
        return False, ["unexpected data ACK timeout"]
    margins, eot_margins, decodes = [], [], []
    for burst in tx:
        offset = 0
        for frame in burst.get("frames", []):
            elapsed_bytes, offset = offset, offset + frame["bytes"]
            if frame["type"] not in ("DATA-ONLY", "DATA-ACK") or frame["kind"] != "operator data":
                continue
            start = epoch(burst.get("audio_start"))
            end = epoch(burst.get("done_at"))
            if start is None or end is None:
                return False, ["data burst is missing its audio start or node transmit-complete timestamp"]
            received = next((e for e in heard if e.get("sha256") == frame["sha256"]
                             and e.get("controller_utc", 0) >= start), {})
            if received:
                heard.remove(received)
            if received.get("result") == "dropped: the test drop (arq-test-drop)":
                continue
            handoff, duration = received.get("controller_utc"), burst.get("air_s")
            if (received.get("result") != "to the node" or type(handoff) not in (int, float)
                    or type(duration) not in (int, float)):
                return False, ["data D_PDU has no live audio handoff with a burst end"]
            sample_end = start + duration - appa_tx.TX_TAIL_S
            # Annex C EOT begins at the D_PDU's sync, after the preamble and preceding bytes.
            data_start = start + appa_tx.TX_LEAD_S + preamble
            eot = data_start + elapsed_bytes * 8 / rate + frame["eot"] * 0.5
            ack = None
            for reply in replies:
                reply_start = epoch(reply.get("audio_start"))
                if reply_start is None or reply_start < handoff:
                    continue
                frames = {f["sha256"] for f in reply.get("frames", []) if arq_acknowledges(f, frame["fsn"])}
                if any(e.get("sha256") in frames and e.get("controller_utc", 0) >= reply_start for e in heard_acks):
                    ack = reply_start + appa_tx.TX_LEAD_S
                    break
            if ack is None:
                return False, ["live data D_PDU has no matching live ACK with an audio start"]
            eot_margins.append((ack - eot) * 1000)
            margins.append(limit + burst.get("ack_extra_ms", 0) - (ack - end) * 1000)
            decodes.append((handoff - sample_end) * 1000)
    if not margins:
        return False, ["no live operator ARQ data with matching ACK timing"]
    return min(margins) >= 0 and min(eot_margins) > 0, [
        f"5066 configured ACK wait {limit} ms base, least margin {min(margins):.1f} ms",
        f"5066 least ACK-start margin after advertised EOT {min(eot_margins):.1f} ms",
        f"5066 burst end to controller handoff {min(decodes):.1f}–{max(decodes):.1f} ms",
    ]


def arq_turnaround_gate(caller, called, after, t_up, t_r, out, cas=None):
    """6c (issue #91): each turnaround whose key ended on this link, from its up to r, inside the ACK wait. A real one
    past it is a real fault (the far answer came after the node gave up waiting). 0 or 1."""
    rc = 0
    for st in (caller, called):
        ts = [t for t in after[st].get('turnarounds') or [] if isinstance(t.get('ms'), (int, float))
              and in_window(t, (t_up, t_r))]
        limit = after[st].get("ack_wait_ms")
        if type(limit) is not int or limit <= 0:
            out(f"FAIL {st}: the configured ACK wait is missing")
            rc = 1
            continue
        if cas and not ts:
            out(f"not run: {st}: CAS-1 incomplete: turnaround against the ACK wait")
            continue
        over = [t['ms'] for t in ts if t['ms'] > limit + t.get("ack_extra_ms", 0)]
        allowance = " base plus per-burst allowance" if any(t.get("ack_extra_ms") for t in ts) else ""
        ok = bool(ts) and not over
        out(f"{'PASS' if ok else 'FAIL'} {st}: the message by ARQ: every turnaround on this link inside the ACK wait "
            f"({limit} ms{allowance}): {len(ts)} measured" + (f", {len(over)} over it: {over[:3]} ms" if over else '')
            + ('' if ts else ', none measured'))
        rc = rc or (0 if ok else 1)
    return rc


OBSERVE_MARGIN_MS = 30_000  # runner policy: screen refresh and polling slack on top of the node's own timers


def arq_observe_ms(status):
    """The runner's observation timeout for a confirm wait: runner policy, not protocol. The node's own timers
    bound a request: link_timeout_ms (C.7.5.2.1) for the link, then confirm_wait_ms (A.2.1.7) once its D_PDUs are
    acknowledged, plus OBSERVE_MARGIN_MS for the screens' refresh. Older controllers expose no confirm_wait_ms, so
    the node default stands in."""
    from arq_ctl import NODE_DEFAULTS

    return sum((status.get(k) or NODE_DEFAULTS[k]) for k in ("link_timeout_ms", "confirm_wait_ms")) + OBSERVE_MARGIN_MS


def failed_inbox_step(steps, code):
    """The walk failed only at the receiving core's inbox step."""
    return (code == 1 and bool(steps) and not steps[-1].get('ok')
            and steps[-1].get('name') == "B's inbox shows it"
            and all(step.get('ok') for step in steps[:-1]))


CORE_INBOX_TIMEOUT = re.compile(r"the core has .+ in: not within [0-9]+ ms")


def confirm_timeout(steps, code, caller, called):
    """Only the runner's observation timeout on the final EVENTS poll, never navigation or a final-state error."""
    if code != 1 or not steps or steps[-1].get("ok") or not all(s.get("ok") for s in steps[:-1]):
        return None
    if not re.search(r"""MSG-VIEW's EVENTS on \S+ shows "5066 ARQ confirmed the link transfer": observation timeout""",
                     steps[-1].get("error") or ""):
        return None
    return {"A's MSG-VIEW: ARQ confirmed the link transfer": caller,
            "B's MSG-VIEW: ARQ confirmed the receipt's link transfer": called}.get(steps[-1].get("name"))


def arq_transfer_miss(caller, called, after, window, watch, what=None, ack_watch=None):
    """Count operator bursts including retries. A confirm can also be lost on the ACK path."""
    if not watch:
        return None
    up, end = window
    keys = []
    for tx in after[caller].get("tx") or []:
        at = epoch(tx.get("at"))
        if tx.get("result") != "sent" or at is None or not up <= at <= end:
            continue
        if any(f.get("type") in ("DATA-ONLY", "DATA-ACK") and f.get("kind") == "operator data"
               for f in tx.get("frames") or []):
            keys.append((at, epoch(tx.get("key_at")), epoch(tx.get("done_at"))))
    if not keys:
        return None

    def judge(direction, bursts):
        scoped = copy.copy(direction)
        scoped.t0 = min(at for at, _, _ in bursts)
        return scoped.judge(what, expected=len(bursts), kind="arq-data", t1=end, arq_keys=bursts)

    what = what or f"the message by ARQ: {called}'s inbox timed out waiting for data from {caller}"
    miss = judge(watch, keys)
    if miss or not ack_watch:
        return miss
    first = min(at for at, _, _ in keys)
    replies = []
    for tx in after[called].get("tx") or []:
        at = epoch(tx.get("at"))
        if tx.get("result") != "sent" or at is None or not first <= at <= end:
            continue
        if any(f.get("type") in ("ACK-ONLY", "DATA-ACK") for f in tx.get("frames") or []):
            replies.append((at, epoch(tx.get("key_at")), epoch(tx.get("done_at"))))
    return judge(ack_watch, replies) if replies else None


def arq_confirm_miss(src, dst, before, after, window, watches):
    """A delivered request with silent EVENTS is a UI failure even on a lossy link."""
    requests = [r for r in arq_since(after[src], "requests", before[src], "submitted_at")
                if r.get("kind") == "operator"]
    if len(requests) != 1 or requests[0].get("state") == "delivered":
        return None
    start, end = window
    submitted = epoch(requests[0].get("submitted_at"))
    if submitted is None:
        return None
    start = max(start, submitted)
    what = f"the message by ARQ: {src}'s MSG-VIEW timed out waiting for confirmation"
    return arq_transfer_miss(src, dst, after, (start, end), watches.get((src, dst)), what, watches.get((dst, src)))


def arq_observation(src, before, after):
    """The runner's observation timeout on src's confirm wait, when the node has not answered the request yet:
    a line naming the node's own request state, never a FAIL and never link loss. None when the node answered
    (delivered with silent EVENTS is a UI failure, a reject is judged as ever, #190 first)."""
    requests = [r for r in arq_since(after[src], "requests", before[src], "submitted_at") if r.get("kind") == "operator"]
    if len(requests) != 1 or requests[0].get("state") in ("delivered", "not delivered"):
        return None
    r = requests[0]
    return (f"observation timeout {src}: the message by ARQ: the runner's observation timeout (runner policy, not "
            f"protocol) ended before the node answered; last request state: {r.get('phase') or r.get('state')}")


def arq_data_miss(caller, called, after, window, watch, mode, error):
    """A keyed data exchange lost to a far decode miss, independent of the deliberate data3 drop."""
    if not watch or not re.search(
            r"ARQ delivery failed: (?:not delivered: )?the far station's node did not respond(?:\)|$)", error):
        return None
    up, end = window
    far = after[called]
    end = min(end, link_end(far, up) or end)
    sends = [epoch(tx.get("at")) for tx in after[caller].get("tx") or []
             if tx.get("result") == "sent" and any(f.get("type") in ("DATA-ONLY", "DATA-ACK")
                                                   for f in tx.get("frames") or [])]
    first = min((t for t in sends if t and up <= t <= end), default=None)
    if first is None:
        return None
    events = watch.probe.arq_events(called, up, end) or []
    misses = []
    previous = None
    for event in events:
        if event["event"] == "arq-frame-done":
            continue
        a, b = previous, event
        previous = event
        if not a or not 0 <= b["at"] - a["at"] <= 1:
            continue
        # heard_burst logs arq-withheld before live_burst logs its explicit "withheld" result.
        if a["event"] == "arq-withheld" and b["to"] == "withheld":
            a, b = b, a
        if (a["event"] == "live-burst" and a["ok"] is False and b["event"] == "arq-withheld"
                and a["at"] >= first and a["bytes"] == b["bytes"]
                and (a["to"] == "withheld" or str(a["why"]).startswith("live modem did not verify the burst"))):
            misses.append(a["t"])
            previous = None
    if not misses:
        return None
    decoded = sum(e["event"] == "live-burst" and e["ok"] is True for e in events)
    return lq.line(f"{caller} to {called}", f"ARQ mode {mode}, far node did not respond",
                   f"{caller} keyed data, {called} bursts: {decoded} decoded, {len(misses)} missed, "
                   f"intended drop {ARQ_DROP}, first miss {misses[0]} live-burst ok=False, arq-withheld")


def cas_miss(caller, called, after, window, watches, mode, inbox_error):
    """Only a missing CAS handoff, with no data phase and proof for every attempt at that handoff."""
    up, end = window
    for st in (caller, called):
        if not isinstance(after[st].get('rx'), list):
            return None, f"missing {st}'s node handoff history"
        for tx in after[st].get('tx') or []:
            if up <= (epoch(tx.get('at')) or 0) <= end and any(
                    f.get('type') in ('DATA-ONLY', 'DATA-ACK') for f in tx.get('frames') or []):
                return None, None
    missing = []
    _, reason = cas_breakdown(caller, called, after, up, missing)
    if not missing:
        return None, reason
    sender, receiver, typ, attempts = missing[0]
    # roundtrip.ts can end the inbox wait on the node's final state before the timer expires.
    if not (CORE_INBOX_TIMEOUT.search(inbox_error)
            or "is failed (ARQ delivery failed: not delivered: the far station's node did not respond)" in inbox_error):
        return None, f"{reason}: no inbox timeout or ARQ node non-response reported"
    watch = watches.get((sender, receiver))
    if watch is None:
        return None, f"{reason}: missing #190 link quality watch"
    what = f"CAS-1 set-up for ARQ {mode} {caller} to {called}: {reason}"
    for i, tx in enumerate(attempts):
        start, air = epoch(tx.get('audio_start')), tx.get('air_s')
        if tx.get('result') != 'sent':
            return None, f"{reason}: no proof {sender} keyed {typ} at {tx['at']}"
        if tx.get('mode') != mode or not start or type(air) not in (float, int) or air <= 0 or start < up:
            return None, f"{reason}: missing {mode} send window at {tx['at']}"
        # The decoder logs the burst at NO CARRIER. Never borrow a later attempt's decode.
        stop = min(end, start + air + lq.SLACK_AFTER_S)
        if i + 1 < len(attempts):
            stop = min(stop, epoch(attempts[i + 1]['at']))
        if stop <= start:
            return None, f"{reason}: missing send window at {tx['at']}"
        miss, why_not = lq.judge_keyed(sender, receiver, what, f"status.arq sent {typ} at {tx['at']}",
                                       start, stop, watch.probe, mode)
        if not miss:
            return None, f"{reason} at {tx['at']}: {why_not}"
    return f"{miss} ({len(attempts)} attempt(s) checked)", None


def cas_breakdown(caller, called, after, since, missing_handoff=None):
    """CAS-1's set-up, burst by burst, from both stations' status.arq: (legs, None) or (None, why not). Each leg is one
    of CAS_SETUP's transmissions, from the far station's delivery of the one before (the first: from its hand to the
    air) to its own delivery to the far node, in ms: guard (the far delivery to this one passed to the air: the node's
    rx_guard), order (built and checked, to the order to the PTT owner), to_ptt (the order to PTT on), lead (PTT on to
    the audio's start), silence (TX_LEAD_S), signal (the mode preamble, the blocks and the filter tail), end (the
    signal's end to the far node's delivery: the receiver's --rx-gap and the hand-over). The legs sum, by their
    stamps, to the first's hand to the air to the last's delivery. Cross-station terms carry the two clocks' offset."""
    from appa_tx import MODES
    sts = {'caller': caller, 'called': called}
    legs, prev = [], None
    t0 = since
    for who, typ, short in CAS_SETUP:
        st = sts[who]
        far = called if st == caller else caller
        attempts = [e for e in after[st].get('tx') or [] if (epoch(e.get('at')) or 0) >= t0
                    and any(f.get('type') == typ for f in e.get('frames') or [])]
        txs = [e for e in attempts if e.get('result') == 'sent']
        if not txs:
            return None, f"{st} keyed no {typ} after the one before"
        tx = min(txs, key=lambda e: epoch(e['at']))
        t_tx = epoch(tx['at'])
        rxs = [e for e in after[far].get('rx') or [] if e.get('type') == typ and e.get('result') == 'to the node'
               and (epoch(e.get('at')) or 0) >= t_tx]
        if not rxs:
            if missing_handoff is not None:
                missing_handoff.append((st, far, typ, sorted(attempts, key=lambda e: e['at'])))
            return None, f"{far}'s node was handed no {typ} after {st} keyed it"
        rx = min(rxs, key=lambda e: epoch(e['at']))
        t = {k: epoch(tx.get(k)) for k in ('ordered_at', 'ptt_on', 'audio_start')}
        air = tx.get('air_s')
        missing = [k for k, v in t.items() if v is None] + ([] if isinstance(air, (int, float)) else ['air_s'])
        if missing:
            return None, f"{st}'s {typ} carries no {', '.join(missing)} (a gale-rx before the set-up's stamps)"
        mode = tx.get('mode', '600S')
        if mode not in MODES or (legs and mode != legs[0]['mode']):
            return None, f"{st}'s {typ} uses an unknown or changed mode {mode}"
        rate, bits = MODES[mode]
        span = bits / rate  # 110A preamble and interleaver block have the same duration
        signal = air - TX_LEAD_S - TX_TAIL_S
        blocks = max(0, int((signal - span) / span + 1e-6))
        t_rx = epoch(rx['at'])
        legs.append({'from': st, 'short': short, 'mode': mode, 'blocks': blocks,
                     'guard': None if prev is None else round((t_tx - prev) * 1000),
                     'order': round((t['ordered_at'] - t_tx) * 1000), 'to_ptt': round((t['ptt_on'] - t['ordered_at']) * 1000),
                     'lead': round((t['audio_start'] - t['ptt_on']) * 1000), 'silence': round(TX_LEAD_S * 1000),
                     'preamble': round(span * 1000), 'block_ms': round(blocks * span * 1000),
                     'tail': round((signal - (blocks + 1) * span) * 1000),
                     'end': round((t_rx - (t['audio_start'] + TX_LEAD_S + signal)) * 1000),
                     'ms': round((t_rx - (t_tx if prev is None else prev)) * 1000)})
        prev = t0 = t_rx
    return legs, None


def cas_line(caller, setup, legs):
    """6c's MEASURED line for CAS-1's set-up, broken down (cas_breakdown)."""
    def total(k):
        return sum(x[k] or 0 for x in legs)
    span = sum(x['ms'] for x in legs)
    air = total('preamble') + total('block_ms') + total('tail')
    key = total('to_ptt') + total('lead')
    guards = [x['guard'] for x in legs if x['guard'] is not None]
    return (f"MEASURED {caller}: CAS-1 set-up (PHYSICAL LINK REQUEST to its FULL RESET ACK): "
            f"{setup if isinstance(setup, (int, float)) else span} ms, accounted, {span} ms by the bursts' stamps: "
            f"{len(legs)} bursts, none sent again ({', '.join(x['short'] + ' from ' + x['from'] for x in legs)}); on "
            f"the air {air} ms ({legs[0]['mode']} preambles {len(legs)} x {legs[0]['preamble']}, interleaver blocks "
            f"{'+'.join(str(x['blocks']) for x in legs)} x {legs[0]['preamble']}, filter tails {total('tail')}); "
            f"lead silence {len(legs)} x {round(TX_LEAD_S * 1000)}; rx_guard {'+'.join(map(str, guards))} "
            f"({sum(guards)}); the receivers' end of burst and hand-over to the node {total('end')} (--rx-gap "
            f"{RX_GAP_MS} each); key order to audio {key} (order to PTT on {total('to_ptt')}, PTT on to audio "
            f"{total('lead')}); build and checks to the order {total('order')}")


def arq_measured(caller, called, before, after, setup, out, window=None):
    """6c's MEASURED lines, from status.arq at both stations: CAS-1's set-up, broken down burst by burst
    (cas_breakdown), each turnaround against the ACK wait, the resend's wait, the confirm's latency and the keys used.
    They never gate. window: (link up, r) as epoch seconds: the turnarounds by their key's end, and the keys by their
    stamp, only from this link."""
    legs, nowhy = cas_breakdown(caller, called, after, window[0] if window else 0)
    if legs:
        out(cas_line(caller, setup, legs))
        for x in legs:
            out(f"MEASURED {x['from']}: CAS-1 set-up, its {x['short']}: {x['ms']} ms: "
                + (f"rx_guard {x['guard']}, " if x['guard'] is not None else '')
                + f"build and checks {x['order']}, order to PTT on {x['to_ptt']}, PTT on to audio {x['lead']}, "
                  f"silence {x['silence']}, preamble {x['preamble']}, {x['blocks']} block(s) {x['block_ms']}, "
                  f"tail {x['tail']}, end of burst to the far node {x['end']}")
    else:
        out(f"MEASURED {caller}: CAS-1 set-up (PHYSICAL LINK REQUEST to its FULL RESET ACK): "
            f"{f'{setup} ms' if isinstance(setup, (int, float)) else 'not measured'}; not broken down: {nowhy}")
    for st in (caller, called):
        ts = [t for t in arq_since(after[st], 'turnarounds', before[st]) if isinstance(t.get('ms'), (int, float))
              and (window is None or in_window(t, window))]
        limit = after[st].get("ack_wait_ms")
        if ts and type(limit) is int:
            ms = sorted(t['ms'] for t in ts)
            margin = min(limit + t.get("ack_extra_ms", 0) - t["ms"] for t in ts)
            detail = (f"base plus per-burst allowance ({margin} ms least margin)" if any(t.get("ack_extra_ms") for t in ts)
                      else f"({margin} ms to spare at the most)")
            out(f"MEASURED {st}: turnarounds, its key's end to the far burst's carrier: {len(ms)}, least {ms[0]} ms, "
                f"median {ms[len(ms) // 2]} ms, most {ms[-1]} ms, against the ACK wait {limit} ms "
                f"{detail}")
        else:
            out(f"MEASURED {st}: turnarounds: none measured")
    rs = arq_since(after[caller], 'resent', before[caller], 'again_at')
    out(f"MEASURED {caller}: resends: {len(rs)}" + (
        f", the first {rs[0].get('wait_s')} s after the frame was first handed to the air, "
        f"{rs[0].get('after_key_end_s')} s after that key's end" if rs else ''))
    for st in (caller, called):
        rq = [r for r in arq_since(after[st], 'requests', before[st], 'submitted_at') if r.get('state') == 'delivered']
        out(f"MEASURED {st}: confirm latency, submitted to the node's confirm: "
            + (', '.join(f"{r.get('seconds')} s ({r.get('bytes')} bytes)" for r in rq) or 'none confirmed'))
        tx = arq_since(after[st], 'tx', before[st])
        if window is not None:  # only this link's, from its up to its r (issue #90: not the link before's)
            tx = [e for e in tx if epoch(e.get('at')) is not None and window[0] <= epoch(e['at']) <= window[1]]
        keyed = [e for e in tx if e.get('result') == 'sent']
        out(f"MEASURED {st}: keys used for ARQ on this link, from its up to r: {len(keyed)} transmissions keyed of "
            f"{len(tx)} from its node" + (f", {len(tx) - len(keyed)} not keyed" if len(tx) != len(keyed) else ''))


def arq_link(caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows=False, arq_mode=None):
    """6c. The called station's test drop set (data3); a call the same way; once BOOK shows it linked, the caller sends
    one message of at least 3 data frames from MSG-COMPOSE, which goes by ARQ, and the called station receipts it by
    ARQ, each read from MSG-VIEW's EVENTS (arq); then Alex's resend gate from both controllers' status.arq, the
    MEASURED lines, BOOK r, y to end the link and MAIN on both showing the end. The drop is cleared whatever happens,
    and read back cleared. Every check runs; 0 or 1."""
    if arq_mode is None:
        return arq_with_drop(caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows)

    misses = []

    def emit(line):
        if lq.is_line(line):
            misses.append(line)
        elif line.startswith(("PASS ", "FAIL ", "MEASURED ", "not run:")):
            line += f" [ARQ mode {arq_mode}]"
        out(line)

    def set_mode(st, mode):
        try:
            ok, said = arq_tx_mode(ios[st], mode)
        except FAILURES as e:
            ok, said = False, why(e)
        emit(f"{'PASS' if ok else 'FAIL'} {st}: ARQ transmit override {'set' if mode else 'cleared'}: {said}")
        return ok

    rc = 1
    try:
        armed = [set_mode(st, arq_mode) for st in (caller, called)]
        if all(armed):
            rc = arq_with_drop(caller, called, ios, addrs, pick, on_kiosk, emit, arq, reply_windows, arq_mode)
    finally:
        cleared = [set_mode(st, "") for st in (caller, called)]
    rc = rc if all(cleared) else 1
    verdict = "FAIL" if rc else "LINK QUALITY (#190)" if misses else "PASS"
    out(f"ARQ {arq_mode} {caller} to {called}: {verdict}")
    return rc


def arq_with_drop(caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows, arq_mode=None):
    mode_arg = {"arq_mode": arq_mode} if arq_mode else {}
    try:
        rc = arq_case(caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows=reply_windows, **mode_arg)
    finally:
        try:
            off, said = arq_drop(ios[called], '')
        except FAILURES as e:
            off, said = False, why(e)
        out(f"{'PASS' if off else 'FAIL'} {called}: the message by ARQ: its test drop cleared (arq_test_drop: {said})")
        if not off:
            out(f"FAIL {called}: ITS TEST DROP MAY STILL BE SET: restart its gale-rx, or send arq_test_drop with an "
                f"empty spec; T2 fails while it is")
    return rc if off else 1


def arq_case(caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows=False, arq_mode=None):
    """arq_link's case, before its drop is cleared. 0 or 1."""
    out = mode_table.Verdict(out)
    rc = refused_after_r(ios, "the message by ARQ", out)
    if arq_mode:
        arq.arq_mode = arq_mode
    try:
        initial = {st: arq_status(ios[st]) for st in (caller, called)}
        before = {st: arq_mark(status) for st, status in initial.items()}
        # The walk follows each request to the node's confirm or reject. Only an observation timeout bounds it.
        arq.confirm_ms = (arq_observe_ms(initial[caller]), arq_observe_ms(initial[called]))
        ready = traffic_ready(arq, caller, out, what="the message by ARQ")
        if not arq_ready_line(caller, called, ios, out):
            rc = 1
        armed, said = arq_drop(ios[called], ARQ_DROP)
    except FAILURES as e:
        arq.stop()
        out(f"FAIL {called}: the message by ARQ: its controller could not be read or its test drop set: {why(e)}")
        return 1
    out(f"{'PASS' if armed else 'FAIL'} {called}: the message by ARQ: its test drop set to {ARQ_DROP} "
        f"(arq_test_drop: {said})")
    if not armed:
        arq.stop()
        return 1
    call_started = time.time()
    w = watch_call(caller, called)
    try:
        (state, line), keys = on_kiosk(ios[caller], lambda d: aw.ale_call_walk(ios[caller], d, addrs[called], channel=pick))
    except (aw.NotApplicable,) + FAILURES as e:
        arq.stop()
        out(f"FAIL {caller}: the message by ARQ: the call: {why(e)}{screen_note(ios[caller], 'book call arq', e)}")
        return 1
    if state != "linked":
        arq.stop()
        miss = call_miss(w, caller, called, "the call for the message by ARQ did not link and the called station logged no call")
        mode_table.record("ale", caller, False, line, miss)
        if miss:
            out(miss)
            return rc
        out(f"FAIL {caller}: the message by ARQ: the call: BOOK: {aw.mask(line)}")
        return 1
    mode_table.record("ale", caller, True)
    if reply_windows:
        rc = read_ale_reply_window(caller, called, ios, addrs, call_started, out) or rc
    window_since = utc(now())
    # Each direction's bursts for CAS-1 or an unexpected ACK timeout (#190): (keyer, hearer)
    arq_watches = {(a, b): WATCH(a, b).begin() for a, b in ((caller, called), (called, caller))} if WATCH else {}
    arq.go()
    t_up = now()
    out(f"PASS {caller}: the message by ARQ: the call: BOOK: {aw.mask(line)} (pressed {' '.join(keys)})")
    if ready:
        res, code, log = arq.result()
    else:
        res, code, log = None, None, arq.log
        rc = 1
    delivery_end = now()
    setup = None
    try:
        setup = (arq_status(ios[caller]).get('link') or {}).get('setup_ms')  # while the link is up
    except FAILURES:
        pass
    steps = (res or {}).get('steps') or []
    inbox_failed = ready and failed_inbox_step(steps, code)
    confirm_src = confirm_timeout(steps, code, caller, called) if ready else None
    require = SIS_STEP_DELIVERED if getattr(arq, 'sis_delivery', False) else None
    pending = []

    def step_line(line):
        # Only the failed inbox or confirm step and the consequent absent SIS step await the link quality verdict.
        if (inbox_failed or confirm_src) and line.startswith("FAIL "):
            pending.append(line)
        else:
            out(line)

    if ready:
        step_rc = arq_steps(res, code, log, caller, called, t_up, step_line, require=require)
        if not pending:
            rc = step_rc or rc
    try:
        said, keys = on_kiosk(ios[caller], lambda d: aw.ale_end_walk(ios[caller], d, addrs[called]))
        t_r = now()
        mark_r(ios, (caller, called))
        out(f"PASS {caller}: the message by ARQ: ended with r: BOOK: {aw.mask(said)} (pressed {' '.join(keys)}), "
            f"{now() - t_up:.0f} s after BOOK showed the link")
    except FAILURES as e:
        t_r = now()
        out(f"FAIL {caller}: the message by ARQ: BOOK r did not end the link: {why(e)}"
            f"{screen_note(ios[caller], 'book end arq', e)}")
        rc = 1
    after = {}
    try:
        after = {st: arq_status(ios[st]) for st in (caller, called)}
        cas = data_miss = late = None
        receipt_skipped = False
        if inbox_failed:
            error = steps[-1].get('error') or ''
            data_miss = arq_data_miss(caller, called, after, (t_up, delivery_end), arq_watches.get((caller, called)),
                                      arq_mode or "600S", error)
            if CORE_INBOX_TIMEOUT.search(error):
                late = arq_transfer_miss(caller, called, after, (t_up, delivery_end), arq_watches.get((caller, called)))
            if setup is None and not (data_miss or late):
                cas, reason = cas_miss(caller, called, after, (t_up, t_r), arq_watches, arq_mode or "600S", error)
                if reason:
                    out(f"FAIL {caller}: CAS-1 set-up: {reason}")
        confirm_loss = observed = None
        if confirm_src:
            dst = called if confirm_src == caller else caller
            watching = arq_observation(confirm_src, before, after)
            if watching:
                observed = confirm_src
                rc = 1  # the step did not complete: never green, though not a FAIL line
                out(watching)
                if require:
                    out(f"not run: {caller}: {require}: observation timeout")
            miss = None if watching else arq_confirm_miss(confirm_src, dst, before, after, (t_up, delivery_end), arq_watches)
            if miss:
                confirm_loss = confirm_src
                out(miss)
                if require:
                    out(f"not run: {caller}: {require}: confirmation timed out")
        if cas or data_miss:
            out(cas or data_miss)
            cause = "CAS-1 incomplete" if cas else "link lost after decode miss"
            out(f"not run: {called}: B's inbox shows it: {cause}")
            if require:
                out(f"not run: {caller}: {require}: {cause}")
            if cas:
                out(f"not run: {caller} to {called}: CAS-1 incomplete: data frame count, third-frame drop, resend, "
                    "second try, all frames received, transfer confirmation and receipt confirmation")
            if reply_windows:
                for src, dst in ((caller, called), (called, caller)):
                    out(f"not run: {src} to {dst}: {cause}: ARQ data and ACK timing")
        elif late:
            out(late)
            receipt_skipped = not any(r.get("kind") == "operator"
                                      for r in arq_since(after[called], "requests", before[called], "submitted_at"))
            if require:
                out(f"not run: {caller}: {require}: B's inbox timed out")
        elif not (confirm_loss or observed):
            for line in pending:
                out(line)
            if pending:
                rc = 1
        if not cas:
            rc = arq_gate(caller, called, before, after, out, data_miss, receipt_skipped, confirm_loss, observed) or rc
        if reply_windows and not (cas or data_miss):
            # the message's data and its ACKs, then the receipt's data and its ACKs
            for src, dst in ((caller, called), (called, caller)):
                mode_arg = {"mode": arq_mode} if arq_mode else {}
                ok, evidence = arq_reply_windows(after[src], after[dst], window_since, **mode_arg)
                if confirm_loss == src and evidence == ["unexpected data ACK timeout"]:
                    out(f"{src} to {dst}: unexpected data ACK timeout during confirmation loss")
                    continue
                if late and src == caller and evidence == ["unexpected data ACK timeout"]:
                    out(f"{src} to {dst}: unexpected data ACK timeout after missed data")
                    continue
                if receipt_skipped and src == called and evidence == ["no live operator ARQ data with matching ACK timing"]:
                    out(f"not run: {src} to {dst}: receipt ACK timing: B's inbox timed out")
                    continue
                miss = None if ok else arq_ack_miss(arq_watches.get((dst, src)), src, dst, after[dst], window_since,
                                                    evidence)
                if miss:
                    out(miss)
                    continue
                out(f"{'PASS' if ok else 'FAIL'} {src} to {dst}: " + "; ".join(evidence))
                rc = (0 if ok else 1) or rc
        elif not reply_windows:
            rc = arq_turnaround_gate(caller, called, after, t_up, t_r, out, cas) or rc
        arq_measured(caller, called, before, after, setup, out, (t_up, t_r))
    except FAILURES as e:
        out(f"FAIL {called}: the message by ARQ: the resend gate: the controllers' status could not be read: {why(e)}")
        rc = 1
    rc = main_reads(caller, called, ios, addrs, 'ended', on_kiosk, out) or rc
    rc = arq_link_end_gate(ios, (caller, called), t_up, "the message by ARQ", out) or rc
    if ready:
        modes = {e["mode"] for e in arq_since(after.get(caller, {}), "tx", before[caller]) if e.get("mode")}
        for mode in modes or {arq_mode or "600S"}:
            out.save("ARQ " + mode, caller, rc)
    return rc


def arq_steps(res, code, log, caller, called, t_up, out, non_arq=False, require=None, watch=None):
    """The ARQ walk's steps (roundtrip.ts ARQ_STEPS, A the caller, B the called station), each a PASS or FAIL line,
    and a MEASURED line for how long they took. require: a step name (SIS_STEP_*) the walk must have run and passed,
    or the result fails however ok it says it is. 0 or 1."""
    what = "SIS non-ARQ transmission" if non_arq else "the message by ARQ"
    if res is None:
        out(f"FAIL {caller}: {what}: the walk gave no result "
            f"({'it did not end in time' if code is None else f'exit {code}'}; log: {log})")
        return 1
    steps = res.get('steps') or []
    miss, reasons = None, []
    if non_arq and failed_inbox_step(steps, code) and CORE_INBOX_TIMEOUT.search(steps[-1].get('error') or ''):
        if watch is None:
            reasons.append("missing #190 link quality watch")
        else:
            miss = watch.judge(what, reasons=reasons)
    for s in steps:
        name = str(s.get('name', ''))
        who = called if name.startswith('B') else caller
        words = f"{name}{': ' + s['note'] if s.get('note') else ''}{': ' + s['error'] if s.get('error') else ''}"
        if not s.get('ok'):
            if miss:
                out(miss)
                continue
            if reasons:
                words += f": {reasons[0]}"
        out(f"{'PASS' if s.get('ok') else 'FAIL'} {who}: {what}: {aw.mask(words)}")
    took = sum(float(s.get('ms') or 0) for s in steps) / 1000
    if non_arq:
        out(f"MEASURED {caller}: {what} took {took:.0f} s of steps")
    else:
        out(f"MEASURED {caller}: {what} and its receipt took {took:.0f} s of steps, ending "
            f"{now() - t_up:.0f} s after BOOK showed the link")
    if miss:
        # roundtrip.ts stops at the inbox timeout, before it can check Sent.
        if require:
            out(f"not run: {caller}: {require}: B's inbox timed out")
        return 0
    if require and not any(str(s.get('name', '')) == require and s.get('ok') for s in steps):
        out(f"FAIL {caller}: {what}: the walk did not pass its step \"{require}\" (it ran "
            f"{'it, and it failed' if any(str(s.get('name', '')) == require for s in steps) else 'no such step'})")
        return 1
    if res.get('ok') is True and code == 0:
        return 0
    if res.get('ok') is True:
        out(f"FAIL {caller}: {what}: every step passed, and the run exited "
            f"{'late' if code is None else code} (log: {log})")
    return 1


def end_key_link(caller, called, ios, addrs, pick, on_kiosk, out):
    """7. The end key on its own: one more call from the caller's BOOK, on the same channel, and the moment BOOK
    shows it linked, BOOK r, y, with no read between them. (0 or 1, whether it linked: False; None when the call did not
    link and that is link quality, logged as such, #190)."""
    w = watch_call(caller, called)
    try:
        (state, line), keys = on_kiosk(ios[caller], lambda d: aw.ale_call_walk(ios[caller], d, addrs[called], channel=pick))
    except (aw.NotApplicable,) + FAILURES as e:
        out(f"FAIL {caller}: the end key: its call: {why(e)}{screen_note(ios[caller], 'book call end key', e)}")
        return 1, False
    if state != "linked":
        miss = call_miss(w, caller, called, "the end key's call did not link and the called station logged no call")
        mode_table.record("ale", caller, False, line, miss)
        if miss:
            out(miss)
            return 0, None
        out(f"FAIL {caller}: the end key: its call: BOOK: {aw.mask(line)}")
        return 1, False
    t = time.time()
    out(f"PASS {caller}: the end key: its call: BOOK: {aw.mask(line)} (pressed {' '.join(keys)})")
    try:
        said, keys = on_kiosk(ios[caller], lambda d: aw.ale_end_walk(ios[caller], d, addrs[called]))
    except FAILURES as e:
        mode_table.record("ale", caller, False, why(e))
        out(f"FAIL {caller}: the end key: BOOK r did not end its link: {why(e)}"
            f"{screen_note(ios[caller], 'book end end key', e)}")
        return 1, True
    mode_table.record("ale", caller, True)
    out(f"PASS {caller}: the end key: BOOK: {aw.mask(said)} (pressed {' '.join(keys)}), "
        f"{time.time() - t:.0f} s after BOOK showed the link")
    return 0, True


def incoming_read(caller, called, ios, addrs, on_kiosk, out):
    """8a. The called station's MAIN shows Incoming, the call heard on its scanner (it holds 60 s). 0 or 1."""
    try:
        text, keys = on_kiosk(ios[called], lambda d: scan_heard_walk(ios[called], d))
    except FAILURES as e:
        out(f"FAIL {called}: MAIN: {why(e)}{screen_note(ios[called], 'main incoming', e)}")
        return 1
    if any(e["st"] == INCOMING for e in aw.tagged(text, "state-word")):
        said = "MAIN: Incoming, the call heard on its scanner" + (" from the caller" if addrs[caller] in text else "")
        out(f"PASS {called}: {said} (pressed {' '.join(keys) or 'nothing'})")
        return 0
    out(f"FAIL {called}: MAIN shows no Incoming: the call was not heard on its scanner")
    return 1


# ---- 3t. the traffic: roundtrip.spec.ts's "ALE leg" test, one way, both kiosks through their relays ----------------
class LinkSend:
    """The message on the link (step 3t): roundtrip.spec.ts's LEG_SEND_TEST, the round trip T1 and T3 walk (COMPOSE,
    Ctrl+Enter, y; MSG-INBOX; MSG-VIEW, K, y; MSG-OUTBOX), the sender (A) to the receiver (B), both kiosks through
    their relays, with the env t3_env builds. prepare: gale-web's node_modules (npm ci where a checkout has none,
    as T0 does). start: the test runs, and waits for the go file before it touches a relay. go or stop: the go
    file's word, once BOOK shows the call linked or not. result: the round trip's result (roundtrip.ts
    RoundTripResult) and the run's exit code. close: the run stopped if it still runs, its files masked."""

    def __init__(self, ios, sender, receiver, addrs, rundir, web=aw.GALE_WEB, keep=False, arq=False, sis_delivery=False,
                 non_arq=False):
        self.ios, self.sender, self.receiver, self.addrs = ios, sender, receiver, addrs
        self.rundir, self.web = rundir, web
        # keep: 6b's runner, the round trip again and again for LEG_KEEP_S (LEG_KEEP_TEST); arq: 6c's, one message by
        # ARQ and its receipt (LEG_ARQ_TEST); else 3t's, once
        self.test, self.result_name = (LEG_KEEP_TEST, LEG_KEEP_RESULT) if keep else \
            (LEG_ARQ_TEST, LEG_ARQ_RESULT) if arq else (LEG_SEND_TEST, LEG_SEND_RESULT)
        self.go_var = 'GALE_RT_LEG_KEEP_GO' if keep else 'GALE_RT_LEG_ARQ_GO' if arq else 'GALE_RT_LEG_GO'
        self.keep = keep
        self.arq_mode = None
        self.confirm_ms = None
        self.sis_delivery, self.non_arq = sis_delivery, non_arq
        self.go_path = os.path.join(rundir, 'leg-go')
        self.done_path = os.path.join(rundir, 'leg-done')  # 6b's test: the traffic is over, the kiosks let go
        self.end_path = os.path.join(rundir, 'leg-end')    # the leg: r pressed, so the frames' window ends
        self.out_dir = os.path.join(rundir, 'roundtrip')
        self.log = os.path.join(rundir, f'playwright-{self.result_name}.log')
        self.proc, self.fh, self.t_go = None, None, None
        self.last = (None, None, self.log)  # result()'s last answer

    @classmethod
    def for_leg(cls, ios, sender, receiver, addrs, keep=False, arq=False):
        """Its run dir beside the stations' (local/ale-leg/<run>/traffic, traffic-keep for 6b's, traffic-arq for 6c's):
        no socket in it, so it can be masked whole."""
        base = os.path.dirname(ios[sender].logdir) if getattr(ios[sender], 'logdir', None) else \
            os.path.join(aw.REPO, 'local', 'ale-leg', datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        d = os.path.join(base, 'traffic-keep' if keep else 'traffic-arq' if arq else 'traffic')
        os.makedirs(d, exist_ok=True)
        return cls(ios, sender, receiver, addrs, d, keep=keep, arq=arq)

    def prepare(self):
        """None when gale-web has its node_modules (npm ci first where it has none), else why not."""
        if os.path.isdir(os.path.join(self.web, 'node_modules')):
            return None
        try:
            code, text = aw._run_group(aw.T0_NPM_CI[1], self.web, timeout=NPM_CI_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            code, text = -1, f'{type(e).__name__}: {e}'
        path = os.path.join(self.rundir, 'npm-ci.log')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(aw.mask(text))
        return None if code == 0 else f"gale-web has no node_modules, and npm ci exited {code} (log: {path})"

    def env(self):
        """t3_env's env with the sender as A and the receiver as B: each one's call as its core's status gives it
        (the frame shows it), and the leg's go file."""
        names = {}
        for st in (self.sender, self.receiver):
            names[st] = str(self.ios[st].api({'cmd': 'status'}).get('station') or '')
            if not names[st]:
                raise aw.DriverError(f"{st}: the core's status names no station call (the frame's name)")
        env = aw.t3_env(self.ios, names, '', self.rundir, self.addrs, pair=(self.sender, self.receiver))
        env.update({self.go_var: self.go_path, 'GALE_RT_LEG_GO_MS': str(LEG_GO_MS)})
        if self.arq_mode:
            from appa_tx import MODES
            # The first inbox wait starts before CAS-1. Allow one ordinary
            # wait for setup so the end key cannot consume the data retry window.
            env['GALE_RT_ARQ_SETUP_MS'] = str(aw.STAND_WAIT_MS)
            # Relative to 600S, bound both payload airtime and preamble/block
            # duration. Only the walk's over-air waits grow, never the node timers.
            rate, bits = MODES[self.arq_mode]
            base, block = MODES["600S"]
            env['GALE_RT_ARQ_AIR_FACTOR'] = str(max(1, base // rate, bits * base // (rate * block)))
        if self.confirm_ms:
            env['GALE_RT_ARQ_MESSAGE_OBSERVE_MS'], env['GALE_RT_ARQ_RECEIPT_OBSERVE_MS'] = map(str, self.confirm_ms)
        if self.sis_delivery:
            env['GALE_RT_SIS_DELIVERY'] = '1'
        if self.non_arq:
            env['GALE_RT_NON_ARQ'] = '1'
        if self.keep:
            env['GALE_RT_LEG_KEEP_S'] = str(LEG_KEEP_S)
            env['GALE_RT_LEG_KEEP_DONE'] = self.done_path
            env['GALE_RT_LEG_KEEP_END'] = self.end_path
        return env

    def start(self):
        for st in (self.sender, self.receiver):
            self.ios[st].open()
        env = self.env()
        argv = ['npx', 'playwright', 'test', '-c', 'playwright.roundtrip.config.ts', '--grep', self.test,
                '--timeout', str(LEG_SEND_TIMEOUT_MS)]
        self.fh = open(self.log, 'w', encoding='utf-8')
        self.proc = subprocess.Popen(argv, cwd=self.web, env=env, stdin=subprocess.DEVNULL, stdout=self.fh,
                                     stderr=subprocess.STDOUT, start_new_session=True)

    def _word(self, word):
        with open(self.go_path + '.part', 'w', encoding='utf-8') as f:
            f.write(word + '\n')
        os.replace(self.go_path + '.part', self.go_path)  # the test reads it whole or not at all

    def go(self):
        if self.proc is not None:
            self.t_go = time.time()
            self._word('go')

    def stop(self):
        if self.proc is not None:
            self._word('stop')

    def wait_done(self, cap_s):
        """6b: True once the test says its traffic is over and it has let the kiosks go (its done file), or it ended;
        False when neither within cap_s."""
        end = time.time() + cap_s
        while time.time() < end:
            if os.path.exists(self.done_path) or self.proc is None or self.proc.poll() is not None:
                return True
            time.sleep(0.25)
        return False

    def end(self):
        """6b: r is pressed, so the test reads the cores no more and saves its result."""
        if self.proc is not None:
            with open(self.end_path + '.part', 'w', encoding='utf-8') as f:
                f.write('r\n')
            os.replace(self.end_path + '.part', self.end_path)

    def result(self, cap_s=LEG_SEND_CAP_S):
        """(the round trip's result or None, the run's exit code or None when it did not end in cap_s, its log)."""
        code = None
        if self.proc is not None:
            try:
                code = self.proc.wait(cap_s)
            except subprocess.TimeoutExpired:
                self._kill()
        try:
            with open(os.path.join(self.out_dir, f'{self.result_name}.json'), encoding='utf-8') as f:
                res = json.load(f)
        except (OSError, ValueError):
            res = None
        self.last = (res, code, self.log)
        return self.last

    def _kill(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                break
            try:
                self.proc.wait(5)
                break
            except subprocess.TimeoutExpired:
                continue

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self._kill()
        if self.fh is not None:
            self.fh.close()
            self.fh = None
        if os.path.isdir(self.rundir):
            aw.mask_tree(self.rundir)


def traffic_ready(traffic, caller, out, what="the message on the link"):
    """The traffic's runner prepared and started before the call; False, with a FAIL line, when it could not be."""
    try:
        bad = traffic.prepare()
        if bad is None:
            traffic.start()
            return True
    except FAILURES as e:
        bad = why(e)
    out(f"FAIL {caller}: {what}: its runner could not start: {aw.mask(str(bad))}")
    return False


def traffic_checks(traffic, ready, linked, caller, called, t_up, out, what=None):
    """3t (and 6b's rounds, what given). The round trip on the link, each of its steps a PASS or FAIL line
    (roundtrip.ts STEPS: A is the caller, B the called station; 6b's named by round), with a MEASURED line for how
    long it took. 0 or 1."""
    where = f"on the link {what}" if what else "on the link"
    if not ready:
        return 1
    if not linked:
        traffic.result(60)
        out(f"FAIL {caller}: the message on the link: not sent, the call did not link")
        return 1
    res, code, log = traffic.result()
    if res and res.get("steps"):
        error = next((s.get("error") or s.get("name") for s in res["steps"] if not s.get("ok")), None)
        mode_table.record("600S", caller, res.get("ok") and code == 0, error or f"exit {code}")
    if res is None:
        out(f"FAIL {caller}: the message {where}: the round trip gave no result "
            f"({'it did not end in time' if code is None else f'exit {code}'}; log: {log})")
        return 1
    steps = res.get('steps') or []
    for s in steps:
        name = str(s.get('name', ''))
        who = called if name.startswith('B') else caller
        words = f"{name}{': ' + s['note'] if s.get('note') else ''}{': ' + s['error'] if s.get('error') else ''}"
        if what and s.get('ok'):
            continue  # 6b: one line for all that passed, below
        out(f"{'PASS' if s.get('ok') else 'FAIL'} {who}: {where}: {aw.mask(words)}")
    if what and steps and all(s.get('ok') for s in steps):
        sends = sum(1 for s in steps if str(s.get('name', '')).startswith('A sends'))
        rcpts = sum(1 for s in steps if str(s.get('name', '')).startswith('B receipts'))
        out(f"PASS {caller}: {where}: {sends} messages sent, each once the receipt for the one before was in, and "
            f"{rcpts} receipted by {called}; every step passed")
    elif what and steps:
        # One message lost does not hide the rest: which came and were receipted, and which did not.
        sends = sum(1 for s in steps if str(s.get('name', '')).startswith('A sends'))
        got = [str(s['name']).rsplit(' ', 1)[-1] for s in steps if str(s.get('name', '')).startswith('B receipts') and s.get('ok')]
        lost = [str(s['name']).rsplit(' ', 1)[-1] for s in steps if str(s.get('name', '')).startswith('B receipts')
                and not s.get('ok')]
        out(f"INFO {called}: {where}: receipt step counts for {sends} sends, {len(got)} receipted by {called} "
            f"({', '.join(got) or 'none'}), {len(lost)} not ({', '.join(lost) or 'none'})")
    took = sum(float(s.get('ms') or 0) for s in steps) / 1000
    out(f"MEASURED {caller}: the message{'s' if what else ''} and {'their receipts' if what else 'its receipt'} "
        f"{where} took {took:.0f} s of steps, ending {now() - t_up:.0f} s after BOOK showed the link")
    if res.get('ok') is True and code == 0:
        return 0
    if res.get('ok') is True:
        out(f"FAIL {caller}: the message {where}: every step passed, and the run exited "
            f"{'late' if code is None else code} (log: {log})")
    return 1


# ---- LQA: polling across the scan channels, and the channel picked by it -------------------------------------------
# #147; MIL-STD-188-141B A.5.6.3.4 (the individual LQA poll; optional, so the stations opt in) and A.5.4.5 (the channel
# chosen from what the stations measured). The same walk as tools/agent_walk.py run_lqa_case, on the real stations.
LQA_CONF = "$HOME/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
LQA_CONF_KEYS = (("ale-lqa-poll", "yes"), ("ale-lqa-max-age-s", "3600"))
LQA_RESTART_S = 60
SAVED_SUFFIX = ".lqa-saved"   # beside gale-rx.conf: the LQA lines it held before the step set its own


def lqa_conf_script(on):
    """bash for the station: the two LQA lines in gale-rx.conf put there (on) or put back as they were, then gale-rx
    restarted (the core keeps running). Nothing else in the file is touched. The lines the file held are kept beside it
    (SAVED_SUFFIX) when they are first replaced, and the undo writes those back: a station that held its own values keeps
    them, and one that held none has none again. An undo with nothing saved changes nothing and exits 4."""
    lines = [f'f="{LQA_CONF}"', 'test -f "$f" || { echo "no gale-rx.conf"; exit 3; }', f's="$f{SAVED_SUFFIX}"']
    pat = "|".join(k for k, _ in LQA_CONF_KEYS)
    if on:
        lines.append(f'[ -e "$s" ] || {{ grep -E \'^({pat})[ =]\' "$f" > "$s"; [ -e "$s" ] || exit 5; }}')
    else:
        lines.append('[ -e "$s" ] || { echo "no saved LQA lines to put back"; exit 4; }')
    for key, val in LQA_CONF_KEYS:
        lines.append(f"sed -i '/^{key}[ =]/d' \"$f\"")
        if on:
            lines.append(f'echo "{key} = {val}" >> "$f"')
    if not on:
        lines.append('cat "$s" >> "$f" || exit 6; rm -f "$s"')
    lines.extend(["python3 -I - <<'PYSCAN' || exit 7", LEG_SCAN_PY,
                  'raise SystemExit(leg_scan(os.path.expanduser("~/greybeard-ale/local/scan")) or 0)', "PYSCAN"])
    # reset-failed first: the run's earlier restarts of gale-rx must not trip its start limit (#202); the unit's limits stay
    lines.append("sudo -n systemctl reset-failed gale-rx.service")
    lines.append("sudo -n systemctl restart gale-rx.service")
    return "\n".join(lines) + "\n"


def lqa_conf(io, on, out):
    """Run lqa_conf_script on io's station and wait for its core and controller to answer again. True when done."""
    argv = ["bash", "-s"] if io.local else ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", io.station, "bash", "-s"]
    try:
        p = subprocess.run(argv, input=lqa_conf_script(on), capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        out(f"FAIL {io.station}: gale-rx.conf's LQA lines were not set within 60 s")
        return False
    if p.returncode:
        out(f"FAIL {io.station}: gale-rx.conf's LQA lines were not {'set' if on else 'taken out'}: exit {p.returncode} "
            f"{(p.stdout + p.stderr).strip()[-200:]}")
        return False
    t0 = time.time()
    while time.time() - t0 < LQA_RESTART_S:
        time.sleep(3)
        try:
            io.close()
            ctl(io, {"cmd": "status"})
            return True
        except FAILURES:
            continue
    out(f"FAIL {io.station}: its controller did not answer within {LQA_RESTART_S} s of the restart")
    return False


def lqa_store(io, svc, to, channel):
    """The controller's LQA store entry (status.ale.lqa) for `to` on `channel` in `svc`, or None."""
    for e in (ctl(io, {"cmd": "status"}).get("ale") or {}).get("lqa") or []:
        if e.get("service") == svc and e.get("to") == to and e.get("channel") == channel:
            return e
    return None


class LqaReuseRefused(ValueError):
    """The requested reuse interval exceeds the verified station limit."""


def lqa_reusable(caller, called, ios, addrs, svc, channels, limit, out):
    """Check both controllers' current LQA memory. Validate both limits even on a cache miss."""
    snapshots = []
    for station, peer in ((caller, called), (called, caller)):
        started = time.monotonic()
        status = ctl(ios[station], {"cmd": "status"}).get("ale") or {}
        maximum = status.get("lqa_max_age_s")
        if not isinstance(maximum, (float, int)) or not math.isfinite(maximum) or limit > maximum:
            raise LqaReuseRefused("GALE_LQA_REUSE_S requires ale-lqa-max-age-s at least as large on both stations")
        entries = {e.get("channel"): e for e in status.get("lqa") or []
                   if e.get("service") == svc and e.get("to") == addrs[peer]}
        snapshots.append((started, entries))

    # Include time spent reading both stations. The store reports ages, not wall-clock timestamps.
    now = time.monotonic()
    oldest = -1
    for ordinal, channel in enumerate(channels, 1):
        for started, entries in snapshots:
            entry = entries.get(channel)
            age = (entry or {}).get("age_s")
            if not isinstance(age, (int, float)) or not 0 <= age < limit or not aw.lqa_measured(entry):
                return False
            age += now - started
            # lqa_view rounds to tenths. Poll if the actual age could reach the limit.
            if age + 0.05 >= limit:
                return False
            if age > oldest:
                oldest, oldest_channel = age, ordinal
    stamp = datetime.datetime.fromtimestamp(time.time() - oldest, datetime.timezone.utc)
    out(f"REUSE LQA poll {stamp:%Y-%m-%dT%H:%M:%SZ} (oldest channel {oldest_channel}, age {oldest:.1f} s)")
    return True


def lqa_undo(io, out, was):
    """Put the station's gale-rx.conf back (lqa_conf_script(False)) and read its core again. True only when the undo ran
    and the core advertises LQA polling and choice by LQA as it did before the step (`was`, a (poll, select) pair)."""
    if not lqa_conf(io, False, out):
        return False
    try:
        have = (aw.ale_calls_read(io).get("ale") or {})
    except FAILURES as e:
        out(f"FAIL {io.station}: after the undo, ale_calls: {why(e)}")
        return False
    now_ = (have.get("lqa_poll"), have.get("lqa_select"))
    if now_ != was:
        out(f"FAIL {io.station}: the LQA lines were not put back: its core advertises (lqa_poll, lqa_select) {now_}, "
            f"it did {was} before the step")
        return False
    return True


def lqa_leg(caller, called, ios, addrs, on_kiosk=None, out=print, *, selection=None):
    """With a selection dict, return the ranked label by service for a plain
    payload walk. The standalone step also tests linking on the ranked channel."""
    undo_failed = []
    rc = _lqa_walk(caller, called, ios, addrs, on_kiosk or aw.on_kiosk, out, undo_failed, selection=selection)
    if undo_failed:
        out(f"HARNESS FAULT {', '.join(undo_failed)}: gale-rx.conf's LQA lines were not put back as they were "
            f"(the step's fixture, not what it tests)")
        return EXIT_HARNESS if selection is not None or rc in (0, EXIT_NOT_RUN, EXIT_HARNESS) else rc
    return rc


def _lqa_walk(caller, called, ios, addrs, on_kiosk, out, undo_failed, *, selection=None):
    """The LQA step (docs/test-procedure.md, "Choice 6: LQA polling"; 0, 1, or EXIT_NOT_RUN). The called station scans;
    the caller polls every automatic-control channel in plan order. Payload selection retains its single probe.
      1. Both stations opt in to LQA polling and keeping measurements (gale-rx.conf, a step the leg walks: the lines
         put there when the core does not advertise them, gale-rx restarted, and taken out again at the end).
      2. ALE ANSWER on the called station, from its kiosk (as the ALE leg grants it).
      3. The caller's BOOK, l, each channel's poll, y: the question says it measures and ends, BOOK's line
         is the poll's with the measurement both ways (rx BER and SINAD heard here, tx BER and SINAD heard there), and
         it equals the caller's controller's stored LQA for the called station on that channel, ale_calls reads it
         polled there, and the called station's store holds the caller there, measured both ways.
      4. The caller's BOOK, l, the pick's best channel by LQA, y: the question names the stored best channel, the
         call links on it, and its rx=/tx= values (ale_calls) are both measured. Then BOOK r, y ends it.
    Every line printed is the walk's own; rx/tx print as BER/SINAD codes (Table A-XIII), never an address or frequency."""
    bad = [False]

    def chk(ok, text):
        out(("PASS " if ok else "FAIL ") + text)
        if not ok:
            bad[0] = True
        return ok

    reuse = os.getenv("GALE_LQA_REUSE_S")
    if reuse is not None:
        try:
            reuse = float(reuse)
            if not math.isfinite(reuse) or reuse <= 0:
                raise ValueError
        except ValueError:
            out("refused: GALE_LQA_REUSE_S must be a positive number of seconds")
            return 2

    changed = []
    was = {}
    seen = {}
    try:
        # 1. the opt-in
        for st in (caller, called):
            try:
                have = (aw.ale_calls_read(ios[st]).get("ale") or {})
            except FAILURES as e:
                out(f"FAIL {st}: ale_calls: {why(e)}")
                return 1
            if have.get("lqa_poll") is True and have.get("lqa_select") is True:
                out(f"PASS {st}: its core advertises LQA polling and choice by LQA")
                continue
            if not have.get("radio"):
                out(f"not run: {st}: no ALE link control there ({have.get('why') or 'no reason given'})")
                return EXIT_NOT_RUN
            changed.append(st)   # from the edit's start: an edit that fails half way is undone too
            was[st] = (have.get("lqa_poll"), have.get("lqa_select"))
            if not lqa_conf(ios[st], True, out):
                out(f"HARNESS FAULT {st}: the opt-in to LQA polling in gale-rx.conf did not take (the step's fixture, "
                    f"not what it tests)")
                return EXIT_HARNESS
            have = (aw.ale_calls_read(ios[st]).get("ale") or {})
            if not chk(have.get("lqa_poll") is True and have.get("lqa_select") is True,
                       f"{st}: LQA polling and choice by LQA set in gale-rx.conf: its core advertises both "
                       f"(lqa_poll {have.get('lqa_poll')}, lqa_select {have.get('lqa_select')})"):
                return 1
        # 2. ALE ANSWER on the called station
        for st in (caller, called):
            try:
                seen[st], _ = on_kiosk(ios[st], lambda d, io=ios[st]: aw.ale_answers_walk(io, d))
            except aw.NotApplicable as e:
                out(f"not run: {st}: {e}")
                return EXIT_NOT_RUN
            except FAILURES as e:
                out(f"FAIL {st}: SETTINGS: {why(e)}{screen_note(ios[st], 'settings', e)}")
                return 1
        rc = grant_answer(called, ios, on_kiosk, out, seen[called])
        if rc:
            return rc
        try:
            if selection is None or reuse is not None:
                channels, _, svc, nowhy = scan_pick_wait(ios[called], full_plan=True)
            else:
                probe, _, svc, nowhy = scan_pick_wait(ios[called])
                channels = [probe] if probe else []
        except FAILURES as e:
            out(f"FAIL {called}: cannot read the scan plan ({type(e).__name__})")
            return 1
        if not channels:
            out(f"FAIL {called}: no channel to poll it on: {nowhy}")
            return 1

        # 3. BOOK performs the complete individual exchange, including its retries, for each channel.
        answered = {}
        if reuse is not None:
            try:
                if lqa_reusable(caller, called, ios, addrs, svc, channels, reuse, out):
                    answered = {channel: i for i, channel in enumerate(channels, 1)}
            except LqaReuseRefused as exc:
                out(f"refused: {exc}")
                return 2
            except FAILURES as exc:
                out(f"FAIL GALE_LQA_REUSE_S cannot verify controller status ({type(exc).__name__})")
                return 1
        to_poll = [] if answered else channels
        for ordinal, pick in enumerate(to_poll, 1):
            label = f"LQA channel {ordinal}"
            asked = []
            w = watch_call(caller, called)
            try:
                ((state, line), _) = on_kiosk(ios[caller], lambda d: aw.ale_call_walk(
                    ios[caller], d, addrs[called], channel="poll:" + pick, asked=asked, polled=True))
            except aw.NotApplicable:
                out(f"not run: {caller}: {label} poll unavailable")
                return EXIT_NOT_RUN
            except FAILURES as e:
                out(f"FAIL {caller}: {label} poll ({type(e).__name__})")
                return 1
            call = next((c for c in aw.ale_calls_read(ios[caller]).get("calls") or []
                         if c.get("to") == addrs[called]), {})
            if state != "polled":
                miss = call_miss(w, caller, called, f"{label}: no answer")
                if miss or (state == "failed" and call.get("channel") == pick
                            and (call.get("why") or "").startswith("no response")):
                    out(f"{label}: no answer")
                    continue
                if selection is None:
                    mode_table.record("ale", caller, False, f"{label}: poll failed")
                out(f"FAIL {label}: poll failed")
                return 1

            shown = aw.book_lqa(line.slots.get("lqa"))
            kept = lqa_store(ios[caller], svc, addrs[called], pick)
            theirs = lqa_store(ios[called], svc, addrs[caller], pick)
            if not (aw.lines_show(asked, "ale.confirm-poll") is not None
                    and line.slots.get("_id") == "ale.call-polled"
                    and call.get("state") == "polled" and call.get("channel") == pick
                    and shown and aw.lqa_measured(kept) and aw.lqa_measured(theirs)
                    and shown["rx"] == kept["rx"] and shown["tx"] == kept["tx"]):
                chk(False, f"{label}: BOOK, ale_calls and both LQA stores did not confirm the poll")
                continue
            answered[pick] = ordinal
            out(f"PASS {label}: {aw.lqa_text(kept)}")
        if bad[0]:
            if selection is None:
                mode_table.record("ale", caller, False, "LQA poll verification failed")
            return 1
        if not answered:
            miss = lq.line(f"{caller} to {called}", "no answer to any LQA poll",
                           f"{len(channels)} channels polled")
            if selection is None:
                mode_table.record("ale", caller, False, miss=miss)
            out(miss)
            return 0

        # Resolve the controller's ranking before undo can restart it. Never accept the park fallback.
        ranked = ctl(ios[caller], {"cmd": "ale_lqa_channel", "service": svc, "to": addrs[called]})
        pick = ranked.get("channel")
        if ranked.get("ok") is not True or ranked.get("ranked") is not True or not pick:
            out(f"FAIL {caller}: no stored LQA ranking")
            return 1
        if selection is not None:
            selection[svc] = pick
            return 0
        if pick not in answered:
            out(f"FAIL {caller}: the stored best did not answer this sweep")
            return 1
        label = f"LQA channel {answered[pick]}"
        # 4. the call on the channel its stored LQA ranks best
        asked = []
        t_call = time.time()
        w = watch_call(caller, called)
        try:
            ((state, _), _) = on_kiosk(ios[caller], lambda d: aw.ale_call_walk(
                ios[caller], d, addrs[called], channel="lqa-ranked", asked=asked))
        except FAILURES as e:
            out(f"FAIL {caller}: the call by LQA ({type(e).__name__})")
            return 1
        miss = call_miss(w, caller, called, "the call on the LQA-ranked channel did not link and the called station "
                                            "logged no call") if state != "linked" else None
        if miss:   # the stored measurement of a call that never linked is not read
            mode_table.record("ale", caller, False, miss=miss)
            out(miss)
            return 0
        picked = (aw.lines_show(asked, "ale.confirm-line") or {}).get("channel")
        chk(aw.lines_show(asked, "ale.confirm-ranked") is not None and picked == pick,
            f"{caller}: BOOK confirms the stored best, {label}")
        chk(state == "linked", f"{caller}: ranked call linked")
        # The core's calls entry carries a measurement for a poll only (api_ale.cpp write_state: lqa is null for any other
        # state). A call that links measures the channel too (ale-link's LINKED rx=/tx=, ale_ctl.on_linked): the caller's
        # controller stores it, in the entry for the called station on this channel, measured both ways and newer than
        # the call, so it is this call's reading and not the poll's.
        call = next((c for c in aw.ale_calls_read(ios[caller]).get("calls") or [] if c.get("to") == addrs[called]), {})
        kept = lqa_store(ios[caller], svc, addrs[called], pick)
        age = (kept or {}).get("age_s")
        fresh = isinstance(age, (int, float)) and age <= time.time() - t_call + 2
        chk(call.get("channel") == pick and aw.lqa_measured(kept) and fresh,
            f"{caller}: ale_calls and a fresh two-way measurement confirm the link on {label}")
        if state == "linked":
            try:
                on_kiosk(ios[caller], lambda d: aw.ale_end_walk(ios[caller], d, addrs[called]))
                out(f"PASS {caller}: BOOK ended the ranked link")
            except FAILURES as e:
                chk(False, f"{caller}: BOOK r did not end its link ({type(e).__name__})")
        mode_table.record("ale", caller, not bad[0], "ranked call verification failed" if bad[0] else None)
        return 1 if bad[0] else 0
    finally:
        for st in changed:
            if not lqa_undo(ios[st], out, was[st]):
                undo_failed.append(st)


def collective_judge(kind, source, destination, state, sent, received, answers):
    """Check fresh status.ale.last rows and the change in keyed response count."""
    target = {"group": source + "," + destination, "anycall": "@@?", "allcall": "@?@"}[kind]
    placed = next((e for e in sent if e.get("role") == "caller" and e.get("to") == target
                   and e.get("call") == kind), {})
    heard = next((e for e in received if e.get("role") == "called" and e.get("to") == source
                  and e.get("call") == kind), {})
    if kind == "allcall":
        return (state == "ended" and placed.get("result") == "released" and heard.get("result") == "received"
                and answers == 0 and not heard.get("slot"))
    if kind == "anycall" and 2 * ((len(source) + 2) // 3) + (len(destination) + 2) // 3 > 5:
        return (state == "failed" and placed.get("why") == "no slotted response"
                and heard.get("result") == "silent" and answers == 0)
    slot = heard.get("slot")
    return (state == "linked" and placed.get("result") == heard.get("result") == "linked" and answers == 1
            and heard.get("in_slot") is True and type(slot) is int and 1 <= slot <= (1 if kind == "group" else 16)
            and (heard.get("addresses") == target or (kind == "group" and heard.get("addresses") == destination)))


def collective_end(io, drv, destination, kind, view, out, *, target):
    """Use the controller's link start, including the time spent leaving the call walk."""
    link = aw.collective_link(io, destination, view)
    linked_at = epoch(link.get("since"))
    if linked_at is None:
        raise aw.DriverError("BOOK: no controller timestamp for the collective link")
    margin = 5  # allow time for the question, arming and y
    stamps = {"r": "-", "question": "-"}

    def mark(event):
        at = time.time()
        age = at - linked_at
        if event == "r" and age >= TWA_S - margin:
            raise aw.DriverError(f"BOOK r too late at +{age:.2f} s (Twa {TWA_S} s minus {margin} s margin)")
        stamps[event] = utc(at)
        if event == "question" and age + aw.ARM_S >= TWA_S:
            raise aw.DriverError("BOOK question too late to confirm before Twa")
        return min(TWA_S, TWA_S - age)

    # BOOK names the collective target confirmed by ale_call_walk. The panel lists the responder.
    try:
        aw.ale_end_walk(io, drv, target, link_to=link["to"], mark=mark, call_view=view)
    finally:
        out(f"{kind} BOOK linked-at={utc(linked_at)} r-pressed-at={stamps['r']} question-at={stamps['question']}")


def collective_leg(caller, called, ios, addrs, on_kiosk=aw.on_kiosk, out=print, scanning=False):
    """Use only the two stations' identities. Last member answers first. AllCall leaves a receive-only Twa."""
    source, destination = addrs[caller], addrs[called]
    if source == destination or len(source) > 6:
        out("FAIL collective calls require distinct addresses and an AnyCall caller of at most two words")
        return 1
    seen, rc = answers_read(called, ios, on_kiosk, out)
    rc = rc or grant_answer(called, ios, on_kiosk, out, seen)
    if rc:
        return rc

    def read(st):
        status = ios[st].ctl_status()
        ale = status.get("ale") or {}
        if not status.get("ok") or type(ale.get("answer_keys")) is not int or not isinstance(ale.get("last"), list):
            raise aw.DriverError("no ALE outcome or response count")
        return ale

    failed = False
    for kind, to in (("group", source + "," + destination), ("anycall", "@@?"), ("allcall", "@?@")):
        linked = False
        ok, miss = False, None
        reason = "unexpected Appendix A outcome"
        try:
            channel = None
            if scanning:
                # A collective need not cue an individual-address scanner. Call on its actual park.
                auto, channel, _, _ = scan_plan(ios[called])
                if not channel or channel not in (auto or []):
                    raise aw.DriverError("park is not an automatic-control channel in the scan plan")
            before = {st: read(st) for st in (caller, called)}
            watch = watch_call(caller, called)

            def place_and_end(drv):
                io = ios[caller]
                view = {}
                (state, _), _ = aw.ale_call_walk(io, drv, to, channel=channel, book_address=destination,
                                                 cap_s=COLLECTIVE_CALL_S, call_view=view)
                if state == "linked":
                    collective_end(io, drv, destination, kind, view, out, target=to)
                return state

            state = on_kiosk(ios[caller], place_and_end)
            linked = state == "linked"
            # The caller may report its ACK before the called station finishes decoding.
            until = time.monotonic() + 6
            while True:
                after = {st: read(st) for st in (caller, called)}
                fresh = {st: [e for e in after[st]["last"] if e not in before[st]["last"]] for st in after}
                answers = after[called]["answer_keys"] - before[called]["answer_keys"]
                if linked:
                    # last is newest first. The end now precedes our read of the link evidence.
                    released = next((e for e in fresh[caller] if e.get("role") == "caller" and e.get("to") == to
                                     and e.get("result") == "released"), {})
                    if released and released.get("why") != "released":
                        raise aw.DriverError("BOOK r/y did not release the link (Twa or another end)")
                    for st in fresh:
                        fresh[st] = [e for e in fresh[st] if e.get("result") != "released"]
                ok = collective_judge(kind, source, destination, state, fresh[caller], fresh[called], answers)
                if linked and not released:
                    ok = False
                    reason = "no operator release after BOOK r/y"
                if ok or time.monotonic() >= until:
                    break
                time.sleep(.25)
            if not ok and not linked and not fresh[called] and answers == 0:
                miss = call_miss(watch, caller, called, f"{kind} not decoded")
        except FAILURES as e:
            reason = why(e)
        mode_table.record("ale", caller, ok, None if ok else f"{kind}: {reason}", miss)
        out(miss or (f"PASS {kind} Appendix A" if ok else f"FAIL {kind}: {reason}"))
        failed |= not ok and not miss
    return int(failed)


def main(argv=None):
    import station_read
    import fresh_station
    ap = argparse.ArgumentParser(prog="ale_leg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--caller", default="gangleri")
    ap.add_argument("--called", default="har")
    ap.add_argument("--scanning", action="store_true", help="the called station scans: its MAIN must show the call")
    ap.add_argument("--reply-windows", action="store_true", help="require live ALE and 5066 timing in both directions")
    ap.add_argument("--sis-delivery", action="store_true", help="require SIS delivery and local send states both ways")
    ap.add_argument("--collective", action="store_true", help="group, AnyCall and AllCall exchange checks")
    ap.add_argument("--lqa", action="store_true", help="the LQA step: a poll across the scan channels, then the call on the best")
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    ap.add_argument("--arq-mode", help="fixed 5066 transmit mode for step 6c")
    ap.add_argument("--arq-only", action="store_true", help="run step 6c in both directions for the mode matrix")
    a = ap.parse_args(argv)
    if a.arq_mode is not None:
        from appa_tx import MODES
        if a.arq_mode not in MODES:
            ap.error(f"--arq-mode must be one of {', '.join(MODES)}")
    if a.arq_only and not a.arq_mode:
        ap.error("--arq-only requires --arq-mode")
    if a.lqa and a.arq_mode:
        ap.error("--arq-mode applies to the ARQ step")
    try:
        sets = fresh_station.read_bare(a.bare_from)
        env = fresh_station.t2_env(sets)
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    addrs = {st: env.get(f"GALE_RT_{st.upper()}_ADDR") for st in (a.caller, a.called)}
    if not all(addrs.values()):
        print(f"refused: no address for {', '.join(st for st, v in addrs.items() if not v)} in the bare files' T2 env")
        return 2
    # the stations' addresses are masked in every line, as T2's and T3's are
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    ios = {}
    for st in (a.caller, a.called):
        d = os.path.join(REPO, "local", "ale-leg", utc, st)
        os.makedirs(d, exist_ok=True)
        # Each station's controller: its status read (Alex, 2026-12-01, station reads are allowed): with --scanning the
        # called station's scan plan, park and status.scan_cue; in 6c both stations' status.arq. Its one act: 6c sets
        # the called station's test drop and always clears it (arq_test_drop; Alex, 2026-12-01: only choice 6 sets it).
        ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
        peer = a.called if st == a.caller else a.caller
        ios[st].peer_addresses = {svc: addresses for svc, (_, addresses) in fresh_station.identities(sets[peer])[0].items()
                                  if addrs[peer] in addresses}
        for addresses in ios[st].peer_addresses.values():
            aw.learn_values(addresses)
    print(f"== the ALE leg: {a.caller} calls {a.called}{', which scans' if a.scanning else ''}, walked on both kiosks")
    global WATCH
    WATCH = lq.Watch
    try:
        if a.collective:
            return collective_leg(a.caller, a.called, ios, addrs, scanning=a.scanning, out=lambda s: print(aw.mask(str(s))))
        if a.lqa:
            return lqa_leg(a.caller, a.called, ios, addrs, out=lambda s: print(aw.mask(str(s))))
        return leg(a.caller, a.called, ios, addrs, out=lambda s: print(aw.mask(str(s))), scanning=a.scanning,
                   reply_windows=a.reply_windows, sis_delivery=a.sis_delivery, arq_mode=a.arq_mode, arq_only=a.arq_only)
    finally:
        for io in ios.values():
            io.close()


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    with mode_table.recording(aw.mask):
        sys.exit(main())
