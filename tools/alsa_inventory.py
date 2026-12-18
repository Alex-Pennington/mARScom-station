#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read ALSA PCM capabilities without opening audio devices, and read and set a card's mixer levels.

  alsa_inventory.py                              the PCM endpoints, as JSON
  alsa_inventory.py levels CARD                  the card's playback and capture level controls
  alsa_inventory.py set CARD CONTROL DIRECTION PERCENT
                                                 set one control (DIRECTION playback or capture),
                                                 then read it back

CARD is the ALSA card id (CODEC), never an index. This file is stdlib only: the 857Draws unit's Pi
runs it as it is (deploy/stations/har.map), so the radio head's levels are read and set by the
same code as the station's own. Only amixer is run; no sound device is opened to play or record.
"""

import json
import os
import re
import subprocess
import sys

AMIXER_TIMEOUT_S = 5
CARD_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")


def audio_inventory(proc="/proc"):
    """Read local PCM capabilities without opening a sound device."""
    asound = os.path.join(proc, "asound")
    try:
        entries = os.listdir(asound)
    except FileNotFoundError:
        return []

    endpoints = {}
    for entry in entries:
        if not re.fullmatch(r"card[0-9]+", entry):
            continue
        directory = os.path.join(asound, entry)
        try:
            with open(os.path.join(directory, "id"), encoding="ascii", errors="replace") as ident:
                card = ident.read().strip()
        except FileNotFoundError:
            continue
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", card):
            continue
        if os.path.realpath(os.path.join(asound, card)) != directory:
            continue
        try:
            streams = os.listdir(directory)
        except FileNotFoundError:
            continue
        for stream in streams:
            match = re.fullmatch(r"pcm([0-9]+)([cp])", stream)
            if not match or not os.path.isdir(os.path.join(directory, stream)):
                continue
            device = int(match[1])
            endpoint = endpoints.setdefault((card, device), {
                "card": card, "device": device, "capture": False, "playback": False,
            })
            endpoint["capture" if match[2] == "c" else "playback"] = True
    return [endpoints[key] for key in sorted(endpoints)]


_HEAD = re.compile(r"Simple mixer control '([^']{1,64})',(\d+)")
_CHAN = re.compile(r"^\s+([A-Za-z][A-Za-z0-9 ]*): (Playback|Capture) (-?\d+)(?: \[(\d+)%\])?(?: \[(-?[0-9.]+)dB\])?(?: \[(on|off)\])?")


def parse_scontents(text):
    """amixer scontents as a list of level controls: {"name", "index", "direction", "percent", "balanced",
    "muted"}; one row per direction a control has a volume for. percent is the first channel's; balanced is
    False when the channels differ. Controls with no volume (a switch only) are left out."""
    rows, cur = [], None
    for line in text.splitlines():
        m = _HEAD.match(line)
        if m:
            cur = {"name": m[1], "index": int(m[2]), "caps": "", "ch": {"playback": [], "capture": []}}
            rows.append(cur)
            continue
        if cur is None:
            continue
        stripped = line.strip()
        if stripped.startswith("Capabilities:"):
            cur["caps"] = stripped[len("Capabilities:"):]
            continue
        c = _CHAN.match(line)
        if c and c[4] is not None:
            cur["ch"]["playback" if c[2] == "Playback" else "capture"].append((int(c[4]), c[6]))
    out = []
    for r in rows:
        for direction, cap in (("playback", "pvolume"), ("capture", "cvolume")):
            vals = r["ch"][direction]
            if cap in r["caps"].split() and vals:
                out.append({"name": r["name"], "index": r["index"], "direction": direction,
                            "percent": vals[0][0], "balanced": len({v[0] for v in vals}) == 1,
                            "muted": any(v[1] == "off" for v in vals)})
    return out


def card_number(card, proc="/proc"):
    """The card's index from its id, through /proc/asound/ID; None when no card has the id."""
    if not CARD_ID.fullmatch(card or ""):
        return None
    link = os.path.join(proc, "asound", card)
    if not os.path.lexists(link):
        return None
    m = re.fullmatch(r"card([0-9]+)", os.path.basename(os.path.realpath(link)))
    return int(m[1]) if m else None


def run_amixer(argv):
    """(returncode, stdout) of amixer. Never raises."""
    try:
        p = subprocess.run(["amixer", *argv], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=AMIXER_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return p.returncode, p.stdout


def mixer_levels(card, run=run_amixer, proc="/proc"):
    """{"card", "ok", "controls": [...], "why"} for one card. Opens no PCM device."""
    n = card_number(card, proc)
    if n is None:
        return {"card": card, "ok": False, "controls": [], "why": "no sound card has that id"}
    code, out = run(["-c", str(n), "scontents"])
    if code != 0:
        return {"card": card, "ok": False, "controls": [], "why": "the card's mixer cannot be read"}
    controls = parse_scontents(out)
    why = "" if controls else "the card has no level control"
    return {"card": card, "ok": bool(controls), "controls": controls, "why": why}


def set_level(card, control, direction, percent, run=run_amixer, proc="/proc"):
    """Set one control to percent (0 to 100) and read it back. Only a control the card shows, in the
    direction it has a volume for, is set. Returns {"ok", "why", ...mixer_levels}."""
    if direction not in ("playback", "capture"):
        return {"ok": False, "why": "direction is playback or capture", "controls": []}
    if type(percent) is not int or not 0 <= percent <= 100:
        return {"ok": False, "why": "percent is a whole number from 0 to 100", "controls": []}
    before = mixer_levels(card, run, proc)
    if not before["ok"]:
        return {**before, "ok": False, "why": before["why"]}
    row = next((c for c in before["controls"] if c["name"] == control and c["direction"] == direction), None)
    if row is None:
        return {**before, "ok": False, "why": f"the card has no {direction} level control {control!r}"}
    code, _ = run(["-c", str(card_number(card, proc)), "sset", f"{row['name']},{row['index']}", f"{percent}%",
                   "playback" if direction == "playback" else "capture"])
    after = mixer_levels(card, run, proc)
    now = next((c for c in after["controls"] if c["name"] == control and c["direction"] == direction), None)
    ok = code == 0 and now is not None and abs(now["percent"] - percent) <= 3  # a step of the card's own scale
    return {**after, "ok": ok, "why": "" if ok else "the card did not read back the level set"}


def main(argv):
    if not argv:
        print(json.dumps({"audio": audio_inventory()}))
        return 0
    if argv[0] == "levels" and len(argv) == 2:
        out = mixer_levels(argv[1])
    elif argv[0] == "set" and len(argv) == 5 and argv[4].isdigit():
        out = set_level(argv[1], argv[2], argv[3], int(argv[4]))
    else:
        print("usage: alsa_inventory.py [levels CARD | set CARD CONTROL DIRECTION PERCENT]", file=sys.stderr)
        return 2
    print(json.dumps(out))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
