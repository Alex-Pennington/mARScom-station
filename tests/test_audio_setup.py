#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/audio_setup.py and the mixer half of tools/alsa_inventory.py (#122, #123).

  PYTHONDONTWRITEBYTECODE=1 python3 -I tests/test_audio_setup.py

No sound card, no ssh and no radio are reached: a fake /proc/asound tree, a fake amixer that keeps its
levels in memory, and a fake radio head.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import alsa_inventory as ai  # noqa: E402
import audio_setup as au  # noqa: E402

# What `amixer scontents` prints for a USB codec: a playback volume, a capture volume and an AGC switch.
CODEC = """Simple mixer control 'Speaker',0
  Capabilities: pvolume pswitch pswitch-joined
  Playback channels: Front Left - Front Right
  Limits: Playback 0 - 37
  Mono:
  Front Left: Playback 18 [49%] [-9.00dB] [on]
  Front Right: Playback 18 [49%] [-9.00dB] [on]
Simple mixer control 'Mic',0
  Capabilities: cvolume cswitch cswitch-joined
  Capture channels: Mono
  Limits: Capture 0 - 15
  Mono: Capture 7 [47%] [12.00dB] [on]
Simple mixer control 'Auto Gain Control',0
  Capabilities: pswitch pswitch-joined
  Playback channels: Mono
  Mono: Playback [off]
"""


class FakeMixer:
    """amixer for the cards of a fake tree: the levels of every control, in percent."""

    def __init__(self, cards):
        self.levels = {c: {("Speaker", "playback"): 49, ("Mic", "capture"): 47} for c in cards}
        self.number = {c: i for i, c in enumerate(sorted(cards))}
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        card = next(c for c, n in self.number.items() if str(n) == argv[1])
        if argv[2] == "scontents":
            lv = self.levels[card]
            text = CODEC.replace("Playback 18 [49%]", f"Playback 18 [{lv[('Speaker', 'playback')]}%]") \
                        .replace("Capture 7 [47%]", f"Capture 7 [{lv[('Mic', 'capture')]}%]")
            return 0, text
        if argv[2] == "sset":
            name = argv[3].split(",")[0]
            self.levels[card][(name, argv[5])] = int(argv[4].rstrip("%"))
            return 0, ""
        return 1, ""


class Head:
    def __init__(self, cards, mixer):
        self.cards, self.mixer = cards, mixer

    def audio_inventory(self):
        return [{"card": c, "device": 0, "capture": cap, "playback": True} for c, cap in self.cards.items()]

    def audio_run(self, args):
        if args[0] == "levels":
            return ai.mixer_levels(args[1], self.mixer, self.mixer.proc)
        return ai.set_level(args[1], args[2], args[3], int(args[4]), self.mixer, self.mixer.proc)


def tree(root, cards, usb=()):
    for n, (card, streams) in enumerate(sorted(cards.items())):
        d = os.path.join(root, "asound", f"card{n}")
        os.makedirs(d)
        with open(os.path.join(d, "id"), "w") as f:
            f.write(card + "\n")
        for s in streams:
            os.makedirs(os.path.join(d, s))
        os.symlink(f"card{n}", os.path.join(root, "asound", card))
        if card in usb:
            open(os.path.join(d, "usbid"), "w").close()


class Parse(unittest.TestCase):
    def test_volumes_only(self):
        rows = ai.parse_scontents(CODEC)
        self.assertEqual([(r["name"], r["direction"], r["percent"]) for r in rows],
                         [("Speaker", "playback", 49), ("Mic", "capture", 47)])
        self.assertTrue(all(r["balanced"] and not r["muted"] for r in rows))

    def test_unbalanced_and_muted(self):
        text = CODEC.replace("Front Right: Playback 18 [49%] [-9.00dB] [on]", "Front Right: Playback 30 [81%] [off]")
        row = ai.parse_scontents(text)[0]
        self.assertEqual((row["percent"], row["balanced"], row["muted"]), (49, False, True))


class Setup(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="t9-audio-", dir=os.path.dirname(HERE))
        self.addCleanup(shutil.rmtree, self.d)
        self.proc = os.path.join(self.d, "proc")
        tree(self.proc, {"CODEC": ("pcm0c", "pcm0p"), "PCH": ("pcm0c", "pcm0p")}, usb=("CODEC",))
        self.mixer = FakeMixer(["CODEC", "PCH"])
        self.mixer.proc = self.proc
        self.keyed = False
        self.radios = {"ft897d": {"driver": "gale-rx", "transmit": True},
                       "rsp2": {"driver": "ale-scan", "transmit": False}}
        self.conf = {"audio-card": "CODEC"}
        self.a = self.make()

    def make(self):
        return self._make(False, None)

    def _make(self, unit, head):
        a = au.AudioSetup(self.d, self.conf, radios=lambda: self.radios, cat_radio=lambda: next(iter(self.radios)),
                          unit=lambda: unit, head=lambda: head, keyed=lambda r: self.keyed, proc=self.proc,
                          log=lambda *a, **k: None)
        a.run = self.mixer
        return a

    def test_assignment_reads_the_configured_card_and_names_the_sdr(self):
        rows = {r["radio"]: r for r in self.a.assign()}
        self.assertEqual((rows["ft897d"]["card"], rows["ft897d"]["ok"], rows["ft897d"]["differs"]), ("CODEC", True, False))
        self.assertEqual((rows["rsp2"]["kind"], rows["rsp2"]["card"], rows["rsp2"]["ok"]), ("none", None, True))
        self.assertIn("own driver", rows["rsp2"]["why"])

    def test_a_missing_configured_card_names_the_one_usb_card(self):
        self.conf["audio-card"] = "GONE"
        row = self.a.assign()[0]
        self.assertEqual((row["card"], row["ok"], row["differs"]), ("CODEC", True, True))
        self.assertIn("GONE is not present", row["why"])

    def test_no_card_when_none_can_stand_in(self):
        self.conf["audio-card"] = "GONE"
        shutil.rmtree(os.path.join(self.proc, "asound", "card0", "pcm0c"))  # CODEC loses its capture
        row = self.a.assign()[0]
        self.assertEqual((row["card"], row["ok"]), (None, False))

    def test_status_shows_both_levels(self):
        row = self.a.status()["radios"][0]
        self.assertEqual((row["capture"]["control"], row["capture"]["percent"]), ("Mic", 47))
        self.assertEqual((row["playback"]["control"], row["playback"]["percent"]), ("Speaker", 49))
        self.assertIsNone(row["playback"]["held"])

    def test_a_card_with_one_control_says_which_is_missing(self):
        self.mixer.number = {c: n for c, n in self.mixer.number.items()}
        orig = self.mixer.__call__

        def speaker_only(argv):
            code, out = orig(argv)
            return code, out.split("Simple mixer control 'Mic'")[0] if argv[2] == "scontents" else out
        self.a.run = speaker_only
        row = self.a.status()["radios"][0]
        self.assertIsNone(row["capture"])
        self.assertEqual(row["playback"]["control"], "Speaker")
        self.assertEqual(row["why"], "the card has no receive level control")
        r = self.a.set({"radio": "ft897d", "direction": "capture", "percent": 5})
        self.assertFalse(r["ok"])
        self.assertIn("no capture level control", r["reason"])

    def test_set_reads_back_keeps_and_restores(self):
        r = self.a.set({"radio": "ft897d", "direction": "capture", "percent": 20})
        self.assertEqual((r["ok"], r["percent"], r["control"]), (True, 20, "Mic"))
        self.assertEqual(self.mixer.levels["CODEC"][("Mic", "capture")], 20)
        self.assertEqual(self.a.status()["radios"][0]["capture"]["held"], 20)
        with open(os.path.join(self.d, au.AUDIO_FILE)) as f:
            self.assertEqual(json.load(f)["levels"]["ft897d"]["capture"]["percent"], 20)
        self.assertEqual(oct(os.stat(os.path.join(self.d, au.AUDIO_FILE)).st_mode & 0o777), "0o600")
        # the card forgets it (a reboot): the controller's start sets it again
        self.mixer.levels["CODEC"][("Mic", "capture")] = 47
        self._make(False, None).restore()
        self.assertEqual(self.mixer.levels["CODEC"][("Mic", "capture")], 20)

    def test_restore_leaves_a_card_that_already_holds_it(self):
        self.a.set({"radio": "ft897d", "direction": "playback", "percent": 30})
        n = len(self.mixer.calls)
        b = self._make(False, None)
        b.restore()
        self.assertFalse([c for c in self.mixer.calls[n:] if c[2] == "sset"])

    def test_set_refusals(self):
        for req, word in (({"radio": "x", "direction": "capture", "percent": 5}, "radio of the radio table"),
                          ({"radio": "ft897d", "direction": "up", "percent": 5}, "direction"),
                          ({"radio": "ft897d", "direction": "capture", "percent": 101}, "0 to 100"),
                          ({"radio": "ft897d", "direction": "capture", "percent": "5"}, "0 to 100"),
                          ({"radio": "ft897d", "direction": "capture", "percent": 5, "control": "Speaker"}, "no capture level control"),
                          ({"radio": "rsp2", "direction": "capture", "percent": 5}, "own driver")):
            r = self.a.set(req)
            self.assertFalse(r["ok"], req)
            self.assertIn(word, r["reason"])
        self.assertEqual(self.mixer.levels["CODEC"][("Mic", "capture")], 47)

    def test_a_keyed_radio_is_not_changed(self):
        self.keyed = True
        r = self.a.set({"radio": "ft897d", "direction": "playback", "percent": 5})
        self.assertFalse(r["ok"])
        self.assertIn("keyed", r["reason"])
        self.assertEqual(self.mixer.levels["CODEC"][("Speaker", "playback")], 49)

    def test_radio_head_levels_are_the_pis(self):
        head_mixer = FakeMixer(["udrc"])
        head_mixer.proc = self.proc
        tree_dir = os.path.join(self.d, "head")
        tree(tree_dir, {"udrc": ("pcm0c", "pcm0p")})
        head_mixer.proc = tree_dir
        head = Head({"udrc": True, "vc4hdmi0": False}, head_mixer)
        a = self._make(True, head)
        row = a.assign()[0]
        self.assertEqual((row["kind"], row["card"], row["where"], row["ok"]), ("head", "udrc", "head", True))
        r = a.set({"radio": "ft897d", "direction": "playback", "percent": 10})
        self.assertEqual((r["ok"], r["card"], r["percent"]), (True, "udrc", 10))
        self.assertEqual(head_mixer.levels["udrc"][("Speaker", "playback")], 10)
        self.assertEqual(self.mixer.levels["CODEC"][("Speaker", "playback")], 49)


class Cli(unittest.TestCase):
    def test_set_level_refuses_what_the_card_does_not_show(self):
        d = tempfile.mkdtemp(prefix="t9-audio-", dir=os.path.dirname(HERE))
        self.addCleanup(shutil.rmtree, d)
        tree(d, {"CODEC": ("pcm0c", "pcm0p")})
        m = FakeMixer(["CODEC"])
        r = ai.set_level("CODEC", "Nope", "playback", 5, m, d)
        self.assertFalse(r["ok"])
        self.assertEqual([c for c in m.calls if c[2] == "sset"], [])
        self.assertFalse(ai.mixer_levels("../etc", m, d)["ok"])


if __name__ == "__main__":
    unittest.main()
