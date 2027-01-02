"""tools/emcon_leg.py: the parts of choice 6's EMCON step that read no core: the words and tags it reads, and its step line.

  python3 -I tests/test_emcon_leg.py

The step's verdicts and its restore are judged by a run on a real core; no test here answers in place of one.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import emcon_leg as el  # noqa: E402
import gale_sheet  # noqa: E402

SVC = "amateur"


class Reads(unittest.TestCase):
    def test_grant_modes_reads_both_shapes_and_none_when_unreadable(self):
        self.assertEqual(el.grant_modes([{"service": SVC, "mode": "ale"}, "routing"]), {"ale", "routing"})
        self.assertIsNone(el.grant_modes(None))

    def test_busy_names_what_waits(self):
        self.assertEqual(el.busy_why({"written": 2, "keying": {"gale_key": "busy"}}), ["gale-key busy (keyed)", "2 written"])
        self.assertEqual(el.busy_why({"written": 0, "queued": 0, "keying": {}}), [])


class ScreenWords(unittest.TestCase):
    def test_the_settings_lines_read_by_the_entry_their_word_draws(self):
        """SETTINGS' radio silence and ALE answers lines are read by the entry their state word names (settings-emcon,
        settings-ale: .on or .off), whatever words each profile draws (Task 1.8: OFF in new, off in classic), and each
        reads back as "ON" or "off"; one line's word is never read as the other's."""
        import agent_walk as aw
        import gale_sheet
        for p in gale_sheet.profiles():
            for read, tag, other in ((el.emcon_line, "settings-emcon", aw.ale_line), (aw.ale_line, "settings-ale", el.emcon_line)):
                for state, want in (("on", "ON"), ("off", "off")):
                    word = gale_sheet.words(f"{tag}.{state}", profile=p)
                    line = gale_sheet.words(f"{tag}.before", profile=p) + word + gale_sheet.words(f"{tag}.after.on", profile=p)
                    text = "SETTINGS\n" + line + "\n" + aw.tags_text(
                        [{"tid": tag, "text": line}, {"id": f"{tag}.{state}", "in": tag, "text": word}])
                    self.assertEqual(read(text), want, (p, line))
                    self.assertIsNone(other(text), (p, line))
                    self.assertIsNone(read("SETTINGS\n" + line + "\n" + aw.tags_text([])), "words with no tag: not read")

    def test_the_routing_value_reads_by_its_entry(self):
        """BBS-ROUTES' routing value (routes-routing) reads by the entry it names: bbs-value.on or .off; unknown
        (bbs-routes.unknown) or no such element reads None."""
        import agent_walk as aw
        import gale_sheet
        for p in gale_sheet.profiles():
            for tag, want in (("bbs-value.on", "ON"), ("bbs-value.off", "OFF"), ("bbs-routes.unknown", None)):
                text = aw.tags_text([{"tid": "routes-routing", "id": tag, "in": "routes-top-routing",
                                      "text": gale_sheet.words(tag, profile=p)}])
                self.assertEqual(el.routing_shown(text), want, (p, tag))
        self.assertIsNone(el.routing_shown(aw.tags_text([])))


class Run(unittest.TestCase):
    def test_step_line(self):
        self.assertEqual([el.step_line(x) for x in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


if __name__ == "__main__":
    unittest.main()
