#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1's audio case on the controller stand (issues #122 and #123; tools/agent_walk.py t1 runs it, last, beside the
multi-service case). Station A's controller reads the stand's /proc/asound and the stand's amixer, the core carries
audio_status and audio_set, and RADIO draws them. Every result is a PASS or FAIL line:

  1. audio_status on A: its radio is on the card CODEC (the one USB sound card with capture and playback, the card
     gale-rx.conf names), both levels read, and the RSP2 is a row with no sound card and the reason; on B (the radio
     head) the row is the head's, which the stand's fake Pi cannot read: it says so and does not crash the call;
  2. the refusals pass through the core: a percent over 100, a direction that is neither, a radio of no table;
  3. audio_set capture 20: the card reads back 20, audio_status shows it held, the controller keeps it in its
     private directory (audio-levels.json, mode 0600);
  4. the card forgets (the stand's amixer is put back to what it started with), A's controller restarts, and the
     level is 20 again on the card, set by the controller's start;
  5. RADIO's screen shows the card and both levels, and ] and [ move the picked level by 5 at once (audio.spec.ts);
  6. the levels found are put back on the card, and the controller keeps them.
"""
import json
import os
import subprocess
import time

import rt_stand

SPEC = "e2e-roundtrip/audio.spec.ts"
SCREEN_TEST = "T1 audio: RADIO shows the sound card"
PW_TIMEOUT_S = 10 * 60
WAIT_S = 60


def wait(cond, cap_s=WAIT_S):
    end = time.monotonic() + cap_s
    while time.monotonic() < end:
        try:
            if cond():
                return True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(0.3)
    return False


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def row(rep, radio):
    return next((r for r in rep.get("radios") or [] if r.get("radio") == radio), {})


def run_spec(env, web, rundir):
    log = os.path.join(rundir, "playwright-audio.log")
    argv = ["npx", "playwright", "test", "-c", "playwright.roundtrip.config.ts", SPEC, "--grep", SCREEN_TEST,
            "--workers", "1", "--timeout", str(PW_TIMEOUT_S * 1000)]
    with open(log, "w", encoding="utf-8") as fh:
        try:
            code = subprocess.run(argv, cwd=web, env=env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                  timeout=PW_TIMEOUT_S + 120).returncode
        except subprocess.TimeoutExpired:
            code = None
    return code, log


def run_case(stand, env, rundir, web, line):
    """The case on an up stand; every result a PASS or FAIL line. Returns 0 when every line passed, else 1."""
    a, b = stand.st
    failed = []

    def check(ok, text, why=""):
        line(f"{'PASS' if ok else 'FAIL'} {text}{'' if ok else f': {why}'}")
        if not ok:
            failed.append(text)
        return ok
    state = a.p("amixer.json")
    start = read_json(state) or {"Speaker": 49, "Mic": 47}
    radio = rt_stand.RADIO
    # 1. the read
    rep = a.api(cmd="audio_status")
    r = row(rep, radio)
    cap, play = r.get("capture") or {}, r.get("playback") or {}
    if not check(rep.get("ok") is True and r.get("kind") == "card" and r.get("card") == "CODEC" and r.get("ok") is True
                 and cap.get("control") == "Mic" and play.get("control") == "Speaker"
                 and cap.get("percent") == start["Mic"] and play.get("percent") == start["Speaker"]
                 and r.get("differs") is False,
                 "station A's radio is on the sound card CODEC, with its receive and transmit levels read from the card",
                 str(rep)[:300]):
        return 1
    scan = row(rep, "rsp2")
    check(scan.get("kind") == "none" and scan.get("card") is None and bool(scan.get("why")),
          "the RSP2 is a row with no sound card, and says why", str(scan))
    head = row(b.api(cmd="audio_status"), rt_stand.HEAD_RADIO)
    check(head.get("kind") == "head" and head.get("where") == "head" and head.get("capture") is None,
          "station B's radio is the radio head's own card, which the stand's fake Pi cannot read: a row, not a failure",
          str(head))
    # 2. refusals, through the core
    for what, req in (("a percent over 100", dict(radio=radio, direction="capture", percent="101")),
                      ("a direction that is neither", dict(radio=radio, direction="up", percent="5")),
                      ("a radio of no table", dict(radio="nope", direction="capture", percent="5")),
                      ("the RSP2, which has no sound card", dict(radio="rsp2", direction="capture", percent="5"))):
        rep = a.api(cmd="audio_set", **req)
        check(rep.get("ok") is False and bool(rep.get("error")), f"audio_set refuses {what}", str(rep)[:200])
    check((read_json(state) or start) == start, "the refusals changed nothing on the card", str(read_json(state)))
    # 3. a set
    rep = a.api(cmd="audio_set", radio=radio, direction="capture", percent="20")
    check(rep.get("ok") is True and rep.get("percent") == 20 and rep.get("card") == "CODEC",
          "audio_set capture 20 is taken, and the card reads back 20", str(rep)[:200])
    check((read_json(state) or {}).get("Mic") == 20, "the card holds 20 in the receive control", str(read_json(state)))
    cap = row(a.api(cmd="audio_status"), radio).get("capture") or {}
    check(cap.get("percent") == 20 and cap.get("held") == 20, "audio_status shows the level, kept", str(cap))
    kept = read_json(a.p("priv", "audio-levels.json")) or {}
    check(((kept.get("levels") or {}).get(radio) or {}).get("capture", {}).get("percent") == 20
          and oct(os.stat(a.p("priv", "audio-levels.json")).st_mode & 0o777) == "0o600",
          "the controller keeps it in its private directory, mode 0600", str(kept))
    # 4. a restart of the controller
    with open(state, "w", encoding="utf-8") as f:
        json.dump(start, f)  # the card forgets
    try:
        a.units.restart(a.kind("rx"))
        a.ready("rx")
    except (rt_stand.StandError, OSError) as e:
        check(False, "station A's controller restarts", str(e)[:300])
        return 1
    check(wait(lambda: (read_json(state) or {}).get("Mic") == 20),
          "the controller's start sets the kept level on the card again", str(read_json(state)))
    cap = row(a.api(cmd="audio_status"), radio).get("capture") or {}
    check(cap.get("percent") == 20 and cap.get("held") == 20, "and audio_status shows it after the restart", str(cap))
    # put the receive level back before the screen reads it
    rep = a.api(cmd="audio_set", radio=radio, direction="capture", percent=str(start["Mic"]))
    check(rep.get("ok") is True and (read_json(state) or {}).get("Mic") == start["Mic"],
          "the receive level is put back", str(rep)[:200])
    # 5. the screen
    out = os.path.join(rundir, "audio")
    code, log = run_spec(dict(env, GALE_A=a.call, GALE_RT_OUT=out, GALE_RT_CASE_STEP="audio", GALE_FAKE_AMIXER_STATE=state),
                         web, rundir)
    result = read_json(os.path.join(out, "audio.json")) or {}
    check(code == 0 and result.get("ok") is True,
          "RADIO shows the card and both levels, and ] and [ move the picked level by 5 on the card",
          f"exit {code}; {result.get('error') or 'no result'}; see {log}")
    # 6. the levels found are on the card
    now = read_json(state) or {}
    if now != start:
        for direction, name in (("capture", "Mic"), ("playback", "Speaker")):
            if now.get(name) != start[name]:
                a.api(cmd="audio_set", radio=radio, direction=direction, percent=str(start[name]))
    check((read_json(state) or {}) == start, "the levels found are on the card again", str(read_json(state)))
    return 1 if failed else 0
