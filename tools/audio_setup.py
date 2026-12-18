#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""audio_setup: which sound card carries each radio's receive and transmit audio, and the levels on
it (issues #122 and #123). The station controller (gale-rx) runs it; the kiosk reads and sets the
levels through the core (audio_status, audio_set).

Nothing is typed in. Everything is read from the live system:
  the cards       /proc/asound (tools/alsa_inventory.py), on the station, and on a radio head the Pi's
                  own, through the unit's ssh (radio_head.DrawsUnit.audio_run)
  the radios      the radio table the controller loaded, and its audio-card (gale-rx.conf), the card the
                  controller records from
  the levels      amixer's simple controls of the card (alsa_inventory.mixer_levels)

The assignment, for each radio of the table:
  a radio the controller drives by CAT     its card is audio-card when the card is present with both a
                                           capture and a playback endpoint. When it is not, the one USB
                                           sound card with both is named instead, flagged as not the
                                           configured one (the files are never rewritten here).
  a radio head (the 857Draws unit)         the Pi's card with both endpoints that is not an HDMI output
                                           carries the radio's audio, receive and transmit; the host sees
                                           the receive audio as audio-card (the ALSA loopback)
  a radio with no sound card (the RSP2)    named, with the reason: it hands its IQ to its own driver

Levels are per direction: capture is the receive level into the modems, playback is the transmit drive
into the radio. A level set here is kept in AUDIO_FILE in the controller's private directory and set
again when the controller starts, so it holds across a restart of the station. A set reads the card
back and reports what the card holds, never what was asked.
"""
import json
import os
import re
import threading

import alsa_inventory

AUDIO_FILE = "audio-levels.json"
# Control names tried first for each direction when a card has several; the others are listed and may be named.
PREFER = {"playback": ("Speaker", "PCM", "Master", "Headphone", "Line Out", "Digital"),
          "capture": ("Mic", "Capture", "Line", "ADC", "Digital")}
NOT_STATION_CARD = re.compile(r"^(vc4hdmi|HDMI|bcm2835)", re.I)
DIRECTIONS = ("capture", "playback")


class AudioError(Exception):
    pass


def usb_card(card, proc):
    """True when the card is a USB sound card (its /proc/asound/ID/usbid exists)."""
    return os.path.exists(os.path.join(proc, "asound", card, "usbid"))


def both(inventory):
    """{card: True} for each card with a capture and a playback endpoint."""
    caps = {}
    for e in inventory:
        c = caps.setdefault(e["card"], [False, False])
        c[0] = c[0] or e["capture"]
        c[1] = c[1] or e["playback"]
    return {card for card, (cap, play) in caps.items() if cap and play}


def pick(controls, direction, want=None):
    """The control to show for a direction: the one named, else the first of PREFER, else the first."""
    rows = [c for c in controls if c["direction"] == direction]
    if want:
        for c in rows:
            if c["name"] == want:
                return c
    for name in PREFER[direction]:
        for c in rows:
            if c["name"] == name:
                return c
    return rows[0] if rows else None


class AudioSetup:
    """The controller's audio setup. radios() gives the radio table rows ({name: row}); cat_radio() the
    name of the radio driven by CAT or the head; unit() says whether that is a radio head; head() gives a
    radio_head.DrawsUnit; keyed(radio) says whether the radio is keyed now. All are called when asked."""

    def __init__(self, pdir, conf, radios, cat_radio, unit, head, keyed, proc="/proc", amixer=None, log=None):
        self.pdir, self.conf = pdir, conf
        self.radios, self.cat_radio, self.unit, self.head, self.keyed = radios, cat_radio, unit, head, keyed
        self.proc = proc
        self.run = alsa_inventory.run_amixer if not amixer else self.fake_amixer(amixer)
        self.log = log or (lambda *a, **k: None)
        self.lock = threading.Lock()

    @staticmethod
    def fake_amixer(path):
        """A test stand's amixer: the program at path takes amixer's arguments (a stand has no mixer)."""
        import subprocess

        def run(argv):
            p = subprocess.run([path, *argv], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            return p.returncode, p.stdout
        return run

    # -- the held levels
    def path(self):
        return os.path.join(self.pdir, AUDIO_FILE)

    def held(self):
        try:
            with open(self.path(), encoding="utf-8") as f:
                d = json.load(f)
            lv = d["levels"]
            if not isinstance(lv, dict):
                raise ValueError
            return lv
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def keep(self, radio, direction, card, control, percent):
        """Rewrite the held levels whole, mode 0600, through a temporary file beside it."""
        lv = self.held()
        lv.setdefault(radio, {})[direction] = {"card": card, "control": control, "percent": percent}
        tmp = self.path() + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "levels": lv}, f, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self.path())

    # -- the cards, here and on the head
    def local_inventory(self):
        return alsa_inventory.audio_inventory(self.proc)

    def where_levels(self, where, card):
        if where == "head":
            return self.head().audio_run(["levels", card])
        return alsa_inventory.mixer_levels(card, self.run, self.proc)

    def where_set(self, where, card, control, direction, percent):
        if where == "head":
            return self.head().audio_run(["set", card, control, direction, str(percent)])
        return alsa_inventory.set_level(card, control, direction, percent, self.run, self.proc)

    # -- the assignment
    def assign(self):
        """One row per radio of the table: {"radio", "kind", "where", "card", "source", "stream", "ok", "why",
        "differs"}. kind is card, head or none."""
        rows = []
        local = None
        conf_card = (self.conf.get("audio-card") or "").strip()
        for name, r in sorted(self.radios().items()):
            row = {"radio": name, "kind": "none", "where": None, "card": None, "source": None, "stream": None,
                   "ok": False, "why": "", "differs": False}
            if r.get("driver") != "gale-rx" and r.get("driver") != "draws-unit":
                row["why"] = f"driven by {r.get('driver')}: it hands its samples to its own driver, not to a sound card"
                row["ok"] = True
            elif name != self.cat_radio():
                row["why"] = "no sound card is configured for this radio"
            elif self.unit():
                row.update(kind="head", where="head", source="the radio head's own card",
                           stream=f"receive audio reaches this host through {conf_card or 'the loopback'}")
                try:
                    inv = self.head().audio_inventory()
                except Exception as e:  # noqa: BLE001  the head not answering is a row's reason, never a crash
                    row["why"] = f"the radio head's cards cannot be read ({type(e).__name__})"
                else:
                    cands = sorted(c for c in both(inv) if not NOT_STATION_CARD.match(c))
                    if len(cands) == 1:
                        row.update(card=cands[0], ok=True)
                    else:
                        row["why"] = ("the radio head has no sound card with capture and playback"
                                      if not cands else "the radio head has more than one such sound card")
            else:
                if local is None:
                    local = self.local_inventory()
                have = both(local)
                row.update(kind="card", where="local", source="audio-card")
                if conf_card and conf_card in have:
                    row.update(card=conf_card, ok=True)
                else:
                    usb = sorted(c for c in have if usb_card(c, self.proc))
                    if len(usb) == 1:
                        row.update(card=usb[0], source="the one USB sound card found", ok=True,
                                   differs=bool(conf_card), why=(f"audio-card {conf_card} is not present"
                                                                 if conf_card else "audio-card is not set"))
                    else:
                        row["why"] = (f"audio-card {conf_card} is not present, and no one USB sound card can stand in"
                                      if conf_card else "audio-card is not set, and no one USB sound card can stand in")
            rows.append(row)
        return rows

    # -- the read, the set and the restore
    def status(self):
        held = self.held()
        out = []
        for a in self.assign():
            row = dict(a, capture=None, playback=None)
            if a["card"]:
                try:
                    lv = self.where_levels(a["where"], a["card"])
                except Exception as e:  # noqa: BLE001
                    lv = {"ok": False, "controls": [], "why": f"the levels cannot be read ({type(e).__name__})"}
                if not lv.get("ok"):
                    row["why"] = row["why"] or lv.get("why", "")
                for d in DIRECTIONS:
                    mine = held.get(a["radio"], {}).get(d) or {}
                    c = pick(lv.get("controls", []), d, mine.get("control") if mine.get("card") == a["card"] else None)
                    if c is None:
                        continue
                    row[d] = {"control": c["name"], "percent": c["percent"], "muted": c["muted"],
                              "balanced": c["balanced"],
                              "controls": [x["name"] for x in lv["controls"] if x["direction"] == d],
                              "held": mine.get("percent") if mine.get("control") == c["name"] and mine.get("card") == a["card"] else None}
                if lv.get("ok") and not row["why"]:
                    gone = [word for d, word in (("capture", "receive level"), ("playback", "transmit drive")) if row[d] is None]
                    if gone:  # a card may have one control only: a USB codec with a speaker volume and no microphone gain
                        row["why"] = "the card has no " + " and no ".join(gone) + " control"
            out.append(row)
        return {"ok": True, "radios": out}

    def set(self, req):
        """audio_set: {"radio", "direction", "percent", "control" (optional)}. Reads the card back, keeps the level."""
        def no(why):
            return {"ok": False, "reason": why, "error": why}
        radio, direction, percent = req.get("radio"), req.get("direction"), req.get("percent")
        if not isinstance(radio, str) or radio not in self.radios():
            return no("radio is a radio of the radio table")
        if direction not in DIRECTIONS:
            return no("direction is capture (the receive level) or playback (the transmit drive)")
        if type(percent) is not int or not 0 <= percent <= 100:
            return no("percent is a whole number from 0 to 100")
        control = req.get("control")
        if control is not None and (not isinstance(control, str) or not 0 < len(control) <= 64):
            return no("control is a control name the card shows")
        if self.keyed(radio):
            return no("the radio is keyed: its audio levels are not changed during a transmission")
        with self.lock:
            a = next((x for x in self.assign() if x["radio"] == radio), None)
            if a is None or not a["card"]:
                return no((a or {}).get("why") or "the radio has no sound card")
            lv = self.where_levels(a["where"], a["card"])
            if not lv.get("ok"):
                return no(lv.get("why", "the card's levels cannot be read"))
            c = pick(lv["controls"], direction, control)
            if c is None or (control and c["name"] != control):
                return no(f"the card has no {direction} level control" + (f" named {control!r}" if control else ""))
            res = self.where_set(a["where"], a["card"], c["name"], direction, percent)
            if not res.get("ok"):
                return no(res.get("why", "the card did not take the level"))
            now = pick(res["controls"], direction, c["name"])
            self.keep(radio, direction, a["card"], c["name"], now["percent"])
            self.log("AUDIO-LEVEL", radio=radio, direction=direction, control=c["name"], percent=now["percent"])
        return {"ok": True, "radio": radio, "direction": direction, "control": c["name"], "percent": now["percent"],
                "card": a["card"]}

    def restore(self):
        """At start: set each held level again, when the card shows another. A level that cannot be set is
        logged and left; nothing keys or tunes."""
        for radio, dirs in sorted(self.held().items()):
            for direction, h in sorted(dirs.items()):
                try:
                    a = next((x for x in self.assign() if x["radio"] == radio), None)
                    if a is None or a["card"] != h["card"] or direction not in DIRECTIONS:
                        self.log("AUDIO-RESTORE-SKIPPED", radio=radio, direction=direction,
                                 why="the radio's card is not the one the level was kept for")
                        continue
                    lv = self.where_levels(a["where"], a["card"])
                    now = pick(lv.get("controls", []), direction, h["control"])
                    if now is None or now["name"] != h["control"]:
                        self.log("AUDIO-RESTORE-SKIPPED", radio=radio, direction=direction, why="the control is not on the card")
                        continue
                    if now["percent"] == h["percent"]:
                        continue
                    res = self.where_set(a["where"], a["card"], h["control"], direction, int(h["percent"]))
                    self.log("AUDIO-RESTORE", radio=radio, direction=direction, control=h["control"],
                             percent=h["percent"], ok=bool(res.get("ok")))
                except Exception as e:  # noqa: BLE001  a level that cannot be restored never stops the controller
                    self.log("AUDIO-RESTORE-FAILED", radio=radio, direction=direction, error=type(e).__name__)
