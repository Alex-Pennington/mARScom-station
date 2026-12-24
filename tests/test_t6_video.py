#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/t6_video.py: a stage heading falls at its leg's true start, and a panel is the station the recorder tagged.

  python3 -I tests/test_t6_video.py

The fixtures are one real choice 6 run's timing and nothing else: leg-stamps.log is its leg.log with every line's
text dropped but the menu's "== " headers (the stamps are the menu's print times), event-times.json is the
seconds at which either station reported a state, and LEG_DIRS below are the start times the menu's own per-leg
folders (local/<leg>/<UTC stamp>) carry, which are written when the leg begins.
"""
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import t6_video  # noqa: E402

FIX = os.path.join(HERE, "fixtures", "t6_video")

# (the leftover-service header and "--fresh gangleri" are one burst of output: the first is that step's report, the second
# is echoed at its leg's start, so two headings 0.8 s apart.)
# (heading pattern, which of the headings that match, the leg folder's UTC stamp)
LEG_DIRS = [
    (r"^Setup: leftover test service", 0, "20261218T124542Z"),
    (r"^Setup: Har is updated", 0, "20261218T125030Z"),
    (r"^Setup: both stations check themselves", 0, "20261218T125501Z"),
    (r"^ALE call: Har calls Gangleri", 0, "20261218T125625Z"),
    (r"^Stage 5", 0, "20261218T130846Z"),
    (r"^EMCON: radio silence", 0, "20261218T131132Z"),
    (r"^Stage 6", 0, "20261218T131448Z"),
    (r"^Stage 7", 0, "20261218T132401Z"),
    (r"^Services leave and rejoin", 0, "20261218T132451Z"),
    (r"^Payload modes", 0, "20261218T132640Z"),
    (r"^ALE call: Har calls Gangleri", 1, "20261218T132953Z"),
    (r"^ALE call: Har calls Gangleri", 2, "20261218T133312Z"),
    (r"^End of run: link quality", 0, "20261218T134107Z"),
]


def epoch(stamp):
    return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


class Timeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(FIX, "meta.json")) as f:
            cls.meta = json.load(f)
        cls.log = os.path.join(FIX, "leg-stamps.log")
        cls.stages = t6_video.stage_timeline(FIX, cls.meta, cls.log)
        with open(os.path.join(FIX, "event-times.json")) as f:
            cls.events = json.load(f)

    def heading(self, pat, n):
        hits = [t for t, h in self.stages if re.search(pat, h)]
        self.assertGreater(len(hits), n, pat)
        return hits[n]

    def test_each_heading_is_at_or_before_its_legs_first_event(self):
        for pat, n, stamp in LEG_DIRS:
            with self.subTest(pat=pat, leg=stamp):
                t = self.heading(pat, n)
                start = epoch(stamp) - self.meta["start"]
                first = min(e for e in self.events if e >= start - 1.0)
                self.assertLessEqual(t, first)
                # the folder name is truncated to the second: the heading is at the leg's start, not a leg late
                self.assertLessEqual(t, start + 1.0)
                self.assertGreaterEqual(t, start - 9.0)

    def test_stage_6_does_not_follow_its_own_calls(self):
        # Har's fixed-channel link began about 1984 s into the run; Stage 6 was printed at 2104 s
        self.assertLess(self.heading(r"^Stage 6", 0), 1984.0)

    def test_the_payload_leg_is_not_one_instant(self):
        spans = t6_video.stage_spans(FIX, self.meta, 3480.0, self.log)
        for pat in (r"^Payload modes", r"^Stage 5", r"^EMCON", r"^Stage 6", r"^Stage 7"):
            a, b, _ = next(s for s in spans if re.search(pat, s[2]))
            self.assertGreater(b - a, 30.0, pat)

    def test_headings_are_in_order_and_spans_meet(self):
        spans = t6_video.stage_spans(FIX, self.meta, 3480.0, self.log)
        for (a, b, _), (c, _, _) in zip(spans, spans[1:]):
            self.assertLessEqual(a, b)
            self.assertEqual(b, c)


class Panels(unittest.TestCase):
    def make_run(self, d):
        from PIL import Image
        os.makedirs(os.path.join(d, "frames", "gangleri"))
        os.makedirs(os.path.join(d, "frames", "har"))
        json.dump({"start": 1000.0, "end": 1010.0, "clock_before": {}, "clock_after": {}}, open(os.path.join(d, "meta.json"), "w"))
        rows = []
        # the tag says gangleri on a frame at Har's display size: the tag decides, the size is only counted
        for st, size, name in (("gangleri", (1280, 1024), "a"), ("gangleri", (1920, 1080), "b"), ("har", (1920, 1080), "c")):
            rel = f"{st}/{name}.jpg"
            Image.new("RGB", size).save(os.path.join(d, "frames", rel))
            rows.append({"station": st, "at": (1001 + len(rows)) * 1000, "file": rel})
        rows.append({"station": "har", "at": 1005000, "error": "no frame"})
        open(os.path.join(d, "frames", "frames.jsonl"), "w").write("\n".join(json.dumps(r) for r in rows) + "\n")

    def test_station_is_the_tag_and_size_is_only_a_check(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            self.make_run(d)
            out = os.path.join(d, "out")
            os.makedirs(out)
            plan = t6_video.frame_plan(d, out, 10.0)
            self.assertEqual(plan["gangleri"]["captured"], 2)
            self.assertEqual(plan["har"]["captured"], 1)
            self.assertEqual(plan["gangleri"]["size_mismatch"], 1)
            self.assertEqual(plan["har"]["size_mismatch"], 0)

    def test_black_lead_in_matches_the_panels_first_picture(self):
        from PIL import Image
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            self.make_run(d)
            out = os.path.join(d, "out")
            os.makedirs(out)
            plan = t6_video.frame_plan(d, out, 10.0)
            for st in t6_video.STATIONS:
                first = open(plan[st]["concat"]).read().split("'")[1]
                self.assertEqual(Image.open(first).size, plan[st]["panel_size"])
                real = [m for m in re.findall(r"file '([^']+)'", open(plan[st]["concat"]).read()) if "black-" not in m][0]
                self.assertEqual(Image.open(real).size, plan[st]["panel_size"])


class Notices(unittest.TestCase):
    """Capture notices are in their own event file, never in the editorial transcript or on the strip."""

    def test_notices_go_to_the_event_file_only(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            write_run(d, {"start": 1000.0, "end": 1097.0}, ["1001.000 == T2 on both stations"])
            with open(os.path.join(d, "state-har.jsonl"), "w") as f:
                f.write(json.dumps({"t": 1005.0, "src": "ale_call", "state": "calling"}) + "\n")
            t6_video.subs(d, d, gaps={"gangleri": [(20.0, 50.0, "synthetic reason")], "har": [(0.0, 10.0, "another")]})
            for name in ("t6-transcript.vtt", "video.ass"):
                with open(os.path.join(d, name)) as f:
                    text = f.read()
                self.assertIn("ALE: calling", text)
                for word in ("kiosk", "synthetic reason", "another", "pictures again"):
                    self.assertNotIn(word, text, name)
            with open(os.path.join(d, "t6-capture-notices.jsonl")) as f:
                got = [json.loads(x) for x in f]
            self.assertEqual([(n["t"], n["utc"], n["station"], n["kind"]) for n in got],
                             [(0.0, "1970-01-01T00:16:40Z", "har", "no picture yet"),
                              (10.0, "1970-01-01T00:16:50Z", "har", "pictures again"),
                              (20.0, "1970-01-01T00:17:00Z", "gangleri", "no new picture"),
                              (50.0, "1970-01-01T00:17:30Z", "gangleri", "pictures again")])


class PrefixedStages(unittest.TestCase):
    """A station's own header is a stage when its text has plain words; both stations' at one instant are one stage."""

    def test_prefixed_headers_and_the_ranked_call(self):
        leg = ["1001.000 == the ALE leg: har calls gangleri, which scans, walked on both kiosks",
               "1001.000 PASS synthetic",
               "1009.000 the ALE leg: exit 0",
               "1010.000 == gangleri: the bench key, the PTT line and the first on-air step",
               "1010.000 == har: the bench key, the PTT line and the first on-air step",
               "1010.000 PASS synthetic",
               "1020.000 == gangleri: a setup detail with no plain words",
               "1020.000 PASS synthetic",
               "1030.000 == the ALE leg: har calls gangleri, walked on both kiosks",
               "1030.000 PASS synthetic"]
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            write_run(d, {"start": 1000.0, "end": 1040.0}, leg)
            got = t6_video.stage_timeline(d, {"start": 1000.0})
        self.assertEqual([h for _, h in got],
                         ["ALE call: Har calls Gangleri, which is scanning",
                          "Check: bench key, PTT line and first on-air step, into the dummy load",
                          "ALE call: Har calls Gangleri on the channel link quality ranks best"])
        self.assertEqual([t for t, _ in got], [1.0, 9.0, 20.0])


class EchoedHeaders(unittest.TestCase):
    """A header echoed at its leg's start takes its own stamp; one printed with its report takes the previous burst's."""

    def test_echoed_and_end_printed_headers(self):
        leg = ["1000.000 == --fresh har",
               "1000.150 synthetic",
               "1008.000 the fresh step: exit 0",
               "1016.500 WWV hold har: done",
               "1016.500 == T2 on both stations",
               "1016.577 synthetic",
               "1032.000 T2 on both stations: exit 0",
               "1060.000 == Stage 5, the station runs itself",
               "1060.000 == gangleri sends, har receipts by itself",
               "1060.000 PASS synthetic"]
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            write_run(d, {"start": 1000.0, "end": 1070.0}, leg)
            spans = t6_video.stage_spans(d, {"start": 1000.0}, 70.0)
        # the WWV hold step (8 s to 16.5 s) is part of Setup: it stays under the --fresh heading
        self.assertEqual([(round(a, 3), round(b, 3), h.split(":")[0]) for a, b, h in spans],
                         [(0.0, 16.5, "Setup"), (16.5, 32.0, "Setup"), (32.0, 70.0, "Stage 5")])


class HeldPicture(unittest.TestCase):
    """A picture held GAP_S or longer is marked on its panel, with its age, redrawn each second."""

    def test_states_age_and_threshold(self):
        # one picture from 2 s held to 80 s, with no capture from 40 s to 60 s; the next is replaced after 9 s
        got = t6_video.held_marks([(2.0, "a"), (80.0, "b"), (89.0, "c")], [(40.0, 60.0, "synthetic")], 95.0)
        self.assertEqual(got[0][:3], (12.0, 13.0, "HELD  picture 00:10 old  picture from t + 00:02"))
        self.assertEqual([m[0] for m in got], [float(x) for x in range(12, 80)])   # none under 10 s, none after it is replaced
        text = {m[0]: m[2] for m in got}
        self.assertTrue(text[39.0].startswith("HELD  picture 00:37 old"))
        self.assertTrue(text[40.0].startswith("NO CAPTURE  last picture 00:38 old"))
        self.assertTrue(text[59.0].startswith("NO CAPTURE"))
        self.assertTrue(text[60.0].startswith("HELD  picture 00:58 old"))
        self.assertEqual({m[3] for m in got}, {t6_video.HELD_COL, t6_video.NONE_COL})
        self.assertEqual(t6_video.age_text(3725), "1:02:05")

    def test_the_marks_are_on_each_panels_header(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            write_run(d, {"start": 1000.0, "end": 1017.0}, ["1001.000 == T2 on both stations"])
            t6_video.subs(d, d, gaps={"gangleri": [], "har": [(10.0, 20.0, "synthetic")]},
                          pictures={"gangleri": [(0.0, "a")], "har": [(0.0, "b")]})
            with open(os.path.join(d, "video.ass")) as f:
                marks = [x.split(",", 9) for x in f.read().splitlines() if x.startswith("Dialogue: 3,")]
            with open(os.path.join(d, "t6-transcript.vtt")) as f:
                self.assertNotIn("NO CAPTURE", f.read())
        right = {int(m[6]) for m in marks}
        self.assertEqual(right, {t6_video.CANVAS_W - t6_video.PANEL_G_W + 24, t6_video.CLOCK_W + 24})
        self.assertEqual(len(marks), 20)    # 10 s to 20 s, both panels
        self.assertEqual(sum("NO CAPTURE" in m[9] for m in marks), 10)


def write_run(d, meta, leg):
    """A synthetic run folder: meta.json and leg.log."""
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump(meta, f)
    with open(os.path.join(d, "leg.log"), "w") as f:
        f.write("".join(line + "\n" for line in leg))


if __name__ == "__main__":
    unittest.main()
