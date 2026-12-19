#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/station_logs_compare.py: the window, the station-side reader, the matching and the states.

  python3 -I tests/test_station_logs_compare.py [-v]

No station and no real log: every word is synthetic (made-up addresses and channels). The stores and tester homes
are scratch dirs under this checkout's .t/. The ssh fetch is tested with a stand-in for subprocess.run that runs the
command's remote part here, with this file's reader sent on stdin as it is to a station.
"""
import calendar
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
import station_logs_compare as slc  # noqa: E402

SCRATCH = os.path.join(REPO, ".t")
T0 = float(calendar.timegm((2026, 11, 29, 1, 33, 20)))   # a fixed synthetic time, 01:33:20Z


def word(t, khz, sinad=5.0, typ="TIS", chars="TESTA", hexw=None, service="amateur"):
    return {"service": service, "unix": t, "khz": khz, "sinad": sinad, "type": typ, "chars": chars,
            "word": hexw or f"{typ}-{chars}"}


def row(t, khz, sinad=5.0, typ="TIS", chars="TESTA", hexw=None):
    return [t, khz, sinad, typ, chars, hexw or f"{typ}-{chars}", "amateur"]


def doc(words, state="active"):
    return {"state": state, "error": None, "logs": [], "words": words}


class Window(unittest.TestCase):
    def test_parse_delta(self):
        self.assertEqual(slc.parse_delta("6h"), 6 * 3600)
        self.assertEqual(slc.parse_delta("90m"), 90 * 60)
        self.assertEqual(slc.parse_delta("1.5d"), 1.5 * 86400)
        for bad in ("", "6", "6x", "-1h", "0h", "h", "6 h s"):
            with self.assertRaises(ValueError, msg=bad):
                slc.parse_delta(bad)

    def test_window_and_days(self):
        since, until = slc.window(3600, T0)
        self.assertEqual((since, until), (T0 - 3600, T0))
        # T0 is 01:33Z: one hour back is the same day, two hours back crosses midnight
        self.assertEqual(slc.days(T0 - 3600, T0), ["20261129"])
        self.assertEqual(slc.days(T0 - 7200, T0), ["20261128", "20261129"])
        self.assertEqual(slc.days(T0 - 3 * 86400, T0), ["20261126", "20261127", "20261128", "20261129"])

    def test_in_window(self):
        since, until = T0 - 100, T0
        ok = json.dumps(word(T0 - 50, 1000.0))
        self.assertEqual(slc.in_window(ok, since, until)[:5], [T0 - 50, 1000.0, 5.0, "TIS", "TESTA"])
        self.assertIsNotNone(slc.in_window(json.dumps(word(since, 1000.0)), since, until))   # bounds are inside
        self.assertIsNotNone(slc.in_window(json.dumps(word(until, 1000.0)), since, until))
        self.assertIsNone(slc.in_window(json.dumps(word(since - 0.001, 1000.0)), since, until))
        self.assertIsNone(slc.in_window(json.dumps(word(until + 0.001, 1000.0)), since, until))
        self.assertIsNone(slc.in_window("ale-scan: a scanner line", since, until))
        self.assertIsNone(slc.in_window("{not json", since, until))
        self.assertIsNone(slc.in_window(json.dumps({"unix": T0 - 1, "khz": 1000.0}), since, until))  # no type
        self.assertIsNone(slc.in_window(json.dumps({"type": "TIS", "khz": 1000.0}), since, until))   # no time
        w = word(T0 - 1, 1000.0)
        del w["sinad"]
        self.assertIsNone(slc.in_window(json.dumps(w), since, until)[2])


class Reader(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="slc-", dir=SCRATCH)

    def tearDown(self):
        shutil.rmtree(self.d)

    def write(self, path, lines, mtime):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for l in lines:
                f.write((l if isinstance(l, str) else json.dumps(l)) + "\n")
        os.utime(path, (mtime, mtime))

    def table(self, name, worked, word_log):
        p = os.path.join(self.d, "services", name + ".json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump({"service": name, "worked": worked, "data": {"word_log": word_log}}, f)

    def test_dev_store(self):
        store = os.path.join(self.d, "store")
        self.table("amateur", True, "<terminal>/amateur/words")
        self.table("other", False, "<terminal>/other/words")        # not worked: not read
        self.table("rel", True, "words")                            # relative: named, not read
        with open(os.path.join(self.d, "services", "amateur.json.bak-x"), "w") as f:
            f.write("{}")                                           # a backup beside the tables: not a table
        folder = os.path.join(store, "greybeard-ale", "stationx", "amateur", "words")
        since, until = T0 - 7200, T0                                # crosses midnight
        self.write(os.path.join(folder, "words-20261128.jsonl"),
                   [word(since - 10, 1000.0), word(since + 10, 1000.0)], since + 11)
        self.write(os.path.join(folder, "words-20261129.jsonl"),
                   ["ale-scan: not a word", word(T0 - 5, 2000.0), word(T0 + 5, 2000.0)], T0)
        self.write(os.path.join(folder, "words-20261127.jsonl"), [word(since + 1, 1000.0)], since + 1)  # not a day read
        got = slc.reader({"kind": "dev", "since": since, "until": until, "terminal": "stationx", "store": store,
                          "services_dir": os.path.join(self.d, "services")})
        self.assertEqual(sorted(w[0] for w in got["words"]), [since + 10, T0 - 5])
        logs = {l["log"]: l for l in got["logs"]}
        self.assertEqual(sorted(logs), ["amateur", "rel"])
        self.assertEqual(logs["amateur"]["files"], 2)
        self.assertIn("relative", logs["rel"]["note"])
        self.assertEqual(slc.classify(got, since)["state"], "active")

    def test_dev_old_file_skipped_and_idle(self):
        store = os.path.join(self.d, "store")
        self.table("amateur", True, "<terminal>/amateur/words")
        folder = os.path.join(store, "greybeard-ale", "stationx", "amateur", "words")
        since = T0 - 600
        # a word stamped inside the window in a file last written before it cannot be: the file is not read
        self.write(os.path.join(folder, "words-20261129.jsonl"), [word(T0 - 100, 1000.0)], since - 1)
        got = slc.reader({"kind": "dev", "since": since, "until": T0, "terminal": "stationx", "store": store,
                          "services_dir": os.path.join(self.d, "services")})
        self.assertEqual(got["words"], [])
        self.assertEqual(got["logs"][0]["lines"], 0)
        self.assertEqual(slc.classify(got, since)["state"], "idle")

    def test_tester_log(self):
        home = os.path.join(self.d, "home")
        since = T0 - 600
        self.write(os.path.join(home, "ale-scan", "ale-scan.log.1"),
                   [word(since - 5, 1000.0), word(since + 5, 1000.0)], since + 6)
        self.write(os.path.join(home, "ale-scan", "ale-scan.log"),
                   ["2026-11-29T01:30:00Z run.sh: ale-scan starting", "Found Rafael Micro R820T tuner",
                    word(T0 - 1, 1000.0, chars="TESTB")], T0)
        got = slc.reader({"kind": "tester", "since": since, "until": T0, "home": home})
        self.assertEqual([w[0] for w in got["words"]], [since + 5, T0 - 1])
        self.assertEqual(got["logs"][0]["files"], 2)

    def test_tester_quiet_and_missing(self):
        home = os.path.join(self.d, "home")
        since = T0 - 600
        self.write(os.path.join(home, "ale-scan", "ale-scan.log"), ["ale-scan: running, no word"], T0)
        got = slc.reader({"kind": "tester", "since": since, "until": T0, "home": home})
        self.assertEqual(slc.classify(got, since)["state"], "quiet")
        got = slc.reader({"kind": "tester", "since": since, "until": T0, "home": os.path.join(self.d, "nobody")})
        self.assertEqual(got["logs"][0]["note"], "no ale-scan.log")
        self.assertEqual(slc.classify(got, since)["state"], "idle")


class Matching(unittest.TestCase):
    def test_same_word_within_half_a_word(self):
        res = {"a": doc([row(T0, 1000.0, 10.0)]),
               "b": doc([row(T0 + 0.195, 1000.0, 4.0)]),
               "c": doc([row(T0 + 0.197, 1000.0, 7.0)])}          # past the tolerance: its own word
        c = slc.compare(res)
        self.assertEqual(c["shared_words"], 1)
        s = c["shared"][0]
        self.assertEqual(sorted(s["stations"]), ["a", "b"])
        self.assertEqual(s["stations"]["a"]["sinad"], 10.0)
        self.assertEqual(s["stations"]["b"]["sinad"], 4.0)
        self.assertEqual(s["stations"]["b"]["dt_s"], 0.195)
        self.assertTrue(s["same_decode"])
        self.assertEqual(c["pairs"], [{"a": "a", "b": "b", "words": 1, "sinad_diff_median_db": 6.0}])
        self.assertEqual(c["stations"]["c"]["only_here_words"], 1)
        self.assertEqual(c["stations"]["a"]["shared_words"], 1)

    def test_anchor_is_the_first_word(self):
        # b is within tolerance of a, c within tolerance of b but not of a: c starts its own group
        res = {"a": doc([row(T0, 1000.0)]), "b": doc([row(T0 + 0.15, 1000.0)]), "c": doc([row(T0 + 0.25, 1000.0)])}
        c = slc.compare(res)
        self.assertEqual([sorted(s["stations"]) for s in c["shared"]], [["a", "b"]])
        self.assertEqual(c["stations"]["c"]["only_here_words"], 1)

    def test_other_channel_never_matches(self):
        res = {"a": doc([row(T0, 1000.0)]), "b": doc([row(T0, 1000.001)])}   # one Hz apart
        c = slc.compare(res)
        self.assertEqual(c["shared_words"], 0)
        self.assertEqual(c["stations"]["a"]["only_here_words"], 1)
        self.assertEqual(c["stations"]["b"]["only_here_words"], 1)
        # the same channel written with float noise is the same channel
        self.assertEqual(slc.compare({"a": doc([row(T0, 1000.0)]), "b": doc([row(T0, 1000.0000004)])})["shared_words"], 1)

    def test_repeat_of_one_station_joins_the_group(self):
        res = {"a": doc([row(T0, 1000.0, 3.0), row(T0 + 0.05, 1000.0, 9.0)]), "b": doc([row(T0 + 0.1, 1000.0, 1.0)])}
        c = slc.compare(res)
        self.assertEqual(c["shared_words"], 1)
        self.assertEqual(c["shared"][0]["repeats"], 1)
        self.assertEqual(c["shared"][0]["stations"]["a"]["sinad"], 3.0)   # the first word of a stands
        self.assertEqual(c["stations"]["a"]["only_here_words"], 0)
        self.assertEqual((c["stations"]["a"]["repeats"], c["stations"]["b"]["repeats"]), (1, 0))

    def test_decodes_differ(self):
        res = {"a": doc([row(T0, 1000.0, chars="TESTA")]), "b": doc([row(T0 + 0.01, 1000.0, chars="TESTX")])}
        c = slc.compare(res)
        self.assertFalse(c["shared"][0]["same_decode"])
        self.assertEqual(c["shared_differ"], 1)

    def test_words_in_order_of_station_and_time_do_not_matter(self):
        a = [row(T0 + 10, 1000.0), row(T0, 1000.0), row(T0 + 5, 2000.0)]
        b = [row(T0 + 5.1, 2000.0), row(T0 + 0.1, 1000.0)]
        c1 = slc.compare({"a": doc(a), "b": doc(b)})
        c2 = slc.compare({"b": doc(list(reversed(b))), "a": doc(list(reversed(a)))})
        self.assertEqual(c1["shared_words"], 2)
        self.assertEqual(c1["shared"], c2["shared"])

    def test_per_station_counts_and_only_here_addresses(self):
        res = {"a": doc([row(T0, 1000.0, 2.0, chars="TESTA"), row(T0 + 1, 2000.0, 8.0, chars="TESTB"),
                         row(T0 + 2, 2000.0, 5.0, typ="TO", chars="TESTC")]),
               "b": doc([row(T0 + 0.1, 1000.0, 1.0, chars="TESTA"), row(T0 + 9, 1000.0, None, typ="TWAS", chars="TESTD")]),
               "q": doc([], state="quiet"),
               "u": {"state": "unreachable", "error": "ssh: x", "logs": [], "words": [row(T0, 1000.0)]}}
        c = slc.compare(res)
        self.assertEqual(c["stations"]["a"], {"words": 3, "channels": 2, "heard": 2, "sinad_db": [2.0, 5.0, 8.0],
                                              "only_here_words": 2, "shared_words": 1, "repeats": 0})
        self.assertEqual(c["stations"]["b"]["sinad_db"], [1.0, 1.0, 1.0])
        self.assertEqual(c["stations"]["q"]["words"], 0)
        self.assertNotIn("u", c["stations"])                    # an unreachable station is never compared
        self.assertEqual(c["only_here_addresses"], {"a": ["TESTB"], "b": ["TESTD"], "q": []})


class Fetch(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="slc-", dir=SCRATCH)

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_unreachable_and_failed(self):
        st = {"name": "x", "kind": "tester", "host": "tester-example", "error": None}

        def r255(argv, **kw):
            return subprocess.CompletedProcess(argv, 255, b"", b"ssh: connect to host: No route to host\n")

        def rbad(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, b"", b"Traceback\nboom\n")

        def rslow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 1)
        self.assertEqual(slc.fetch(st, T0 - 1, T0, run=r255)["state"], "unreachable")
        self.assertEqual(slc.fetch(st, T0 - 1, T0, run=rslow)["state"], "unreachable")
        got = slc.fetch(st, T0 - 1, T0, run=rbad)
        self.assertEqual((got["state"], got["error"]), ("failed", "reader exit 1: boom"))
        got = slc.fetch(dict(st, error="profile refused: x"), T0 - 1, T0, run=r255)
        self.assertEqual(got["state"], "failed")

    def test_reader_sent_on_stdin(self):
        """The ssh command's remote part, run here with this file on stdin, as on a station."""
        home = os.path.join(self.d, "home")
        os.makedirs(os.path.join(home, "ale-scan"))
        with open(os.path.join(home, "ale-scan", "ale-scan.log"), "w") as f:
            f.write("ale-scan: a line\n" + json.dumps(word(T0 - 1, 1000.0)) + "\n")
        seen = {}

        def local(argv, input=None, **kw):
            seen["argv"] = argv
            self.assertEqual(argv[0], "ssh")
            self.assertIn("BatchMode=yes", argv)
            self.assertEqual(argv[-2], "tester-example")
            env = dict(os.environ, HOME=home)
            return subprocess.run(shlex.split(argv[-1]), input=input, env=env, **kw)
        st = {"name": "x", "kind": "tester", "host": "tester-example", "error": None}
        got = slc.fetch(st, T0 - 60, T0, run=local)
        self.assertEqual(got["state"], "active", got.get("error"))
        self.assertEqual(len(got["words"]), 1)
        self.assertTrue(seen["argv"][-1].startswith("python3 -I - reader "))


class Run(unittest.TestCase):
    class A:
        since, tolerance, station, testers_root = "1h", slc.SLOT_S, None, None

    def test_exit_codes(self):
        sts = [{"name": "a", "kind": "dev", "host": "a", "error": None},
               {"name": "b", "kind": "tester", "host": "b", "error": None}]
        down = lambda s, since, until: {"state": "unreachable", "error": "ssh: x", "words": [], "logs": []}
        rc, d = slc.run(self.A, now=T0, fetcher=down, station_list=sts)
        self.assertEqual(rc, 1)
        self.assertEqual([s["state"] for s in d["stations"]], ["unreachable", "unreachable"])

        def one_up(s, since, until):
            self.assertEqual((since, until), (T0 - 3600, T0))
            if s["name"] == "a":
                return slc.classify({"ok": True, "logs": [{"log": "amateur", "newest": T0, "note": ""}],
                                     "words": [row(T0 - 1, 1000.0)]}, since)
            return down(s, since, until)
        rc, d = slc.run(self.A, now=T0, fetcher=one_up, station_list=sts)
        self.assertEqual(rc, 0)
        self.assertEqual(d["compare"]["stations"]["a"]["words"], 1)
        text = slc.text_report(d)
        self.assertIn("unreachable", text)
        self.assertIn("Shared words (heard by two or more stations): 0", text)

    def test_bad_use(self):
        self.assertEqual(slc.main(["--since", "6x"]), 2)
        self.assertEqual(slc.main(["--tolerance", "0"]), 2)


if __name__ == "__main__":
    unittest.main()
