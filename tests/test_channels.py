#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/channels.py, the channel table of record (Data link; docs/station-controller.md, "The
channel table"), and the scan set's check of the scan plans against it (tools/scan_set.py).

  python3 -I tests/test_channels.py

Each test copies its tables into a fresh directory under $TMPDIR, owned by this uid, which the
loader is told to trust in place of root. The shipped amateur table is tested separately.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
import channels  # noqa: E402
import merge_plan  # noqa: E402
import scan_set  # noqa: E402

UID = os.getuid()
SVC = "test-svc"
ROWS = [{"label": "TEST1", "dial_hz": 4100000, "mode": "USB"}, {"label": "TEST2", "dial_hz": 4111000, "mode": "USB"}]


class Loader(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="channels.", dir=os.environ.get("TMPDIR"))
        os.chmod(self.d, 0o755)
        self.addCleanup(shutil.rmtree, self.d, True)

    def put(self, name, obj, mode=0o644):
        path = os.path.join(self.d, name)
        with open(path, "w") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
        os.chmod(path, mode)

    def table(self, rows=None, **kw):
        return dict({"version": 1, "service": SVC, "channels": ROWS if rows is None else rows}, **kw)

    def refused(self, name):
        t = channels.load_all(self.d, owner_uid=UID)
        return t, dict(channels.refused()).get(name)

    def test_loads_and_by_label(self):
        self.put(SVC + ".json", self.table())
        t, _ = self.refused(SVC + ".json")
        self.assertEqual([r["label"] for r in t[SVC]], ["TEST1", "TEST2"])
        self.assertEqual(channels.by_label(t)["TEST2"], [dict(ROWS[1], service=SVC)])
        self.assertEqual(channels.find(t, SVC, "TEST1", 4100030)["label"], "TEST1")   # within 50 Hz
        self.assertIsNone(channels.find(t, SVC, "TEST1", 4100050))

    def test_follow_on_requires_same_net_role_and_service_policy(self):
        calling = dict(ROWS[0], ale_net="bench", ale_role="calling")
        traffic = dict(ROWS[1], ale_net="bench", ale_role="data")
        another_net = dict(traffic, label="OTHER", ale_net="other")
        self.put(SVC + ".json", self.table([calling, traffic, another_net]))
        loaded, why = self.refused(SVC + ".json")
        self.assertIsNone(why)
        rows = loaded[SVC]
        lower, upper = traffic["dial_hz"] - 5000, traffic["dial_hz"] + 5000
        table = {"service": SVC, "transmit": True, "radio": {
            "default_mode": "USB", "passband_hz": 1000, "bands_hz": [[lower, upper]],
            "data_segments_hz": [[lower, upper]], "auto_segments_hz": [[lower, upper]],
        }}
        units = traffic["dial_hz"] // 100
        wire = (units, units, "USB", "USB")

        self.assertEqual(channels.follow_on(rows, table, "TEST1", "data", automatic=True), [rows[1]])
        self.assertEqual(channels.follow_on(rows, table, "TEST1", "data", automatic=True, wire=wire), [rows[1]])
        self.assertFalse(channels.follow_on(rows, table, "TEST1", "data", automatic=True,
                                           wire=(units, units + 1, "USB", "USB")))
        self.assertFalse(channels.follow_on(rows, table, "TEST2", "data", automatic=True))
        self.assertFalse(channels.follow_on(rows, table, "TEST1", "voice", automatic=False))
        self.assertFalse(channels.follow_on([*rows, dict(rows[1], label="DUP")], table,
                                           "TEST1", "data", automatic=True, wire=wire))

        duplicate_voice = dict(rows[1], label="VOICE", ale_role="voice")
        self.assertFalse(channels.follow_on([*rows, duplicate_voice], table,
                                           "TEST1", "data", automatic=True, wire=wire))

        rows[1]["ale_role"] = "voice"
        self.assertEqual(channels.follow_on(rows, table, "TEST1", "voice", automatic=False), [rows[1]])
        self.assertFalse(channels.follow_on(rows, table, "TEST1", "voice", automatic=True))
        rows[1]["ale_role"] = "data"
        table["radio"]["auto_segments_hz"] = []
        self.assertEqual(channels.follow_on(rows, table, "TEST1", "data", automatic=False), [rows[1]])
        self.assertFalse(channels.follow_on(rows, table, "TEST1", "data", automatic=True))

    def test_follow_on_finds_a_row_in_the_shipped_tables(self):
        """The tables as shipped (plans/, their radio's default_mode the radio's data mode, never a sideband) and
        the T1 stand's: with the park channel calling and one other row marked data, follow_on finds that row, for
        an operator's call and, in the stand's table, for the called station's automatic reply too (#154: a
        comparison of the row's sideband with default_mode found none in any of them)."""
        sys.path.insert(0, HERE)
        import rt_stand
        found = {}
        services_dir, channels_dir = os.path.join(REPO, "plans", "services"), os.path.join(REPO, "plans", "channels")
        for name in sorted(os.listdir(channels_dir)):
            if not name.endswith(".json") or not os.path.exists(os.path.join(services_dir, name)):
                continue
            with open(os.path.join(services_dir, name), encoding="utf-8") as f:
                table = json.load(f)
            with open(os.path.join(channels_dir, name), encoding="utf-8") as f:
                rows = json.load(f)["channels"]
            park = table["receive"]["park_channel"]
            for row in rows:
                if row["label"] == park:
                    continue
                marked = [dict(r, service=table["service"])
                          for r in rt_stand.follow_on_marked(rows, park, row["label"])]
                if [r["label"] for r in channels.follow_on(marked, table, park, "data", automatic=False)] == [row["label"]]:
                    found.setdefault(name, row["label"])
        self.assertTrue(found, "no shipped table has an eligible follow-on data row for its park channel")
        calling, traffic = rt_stand.follow_on_labels()          # the stand's table: operator and automatic both
        self.assertNotEqual(calling, traffic)

    def test_follow_on_columns_are_optional_but_require_a_pair(self):
        for extra in ({"ale_net": "bench"}, {"ale_role": "calling"},
                      {"ale_net": "bench", "ale_role": "unknown"}):
            with self.subTest(extra=extra):
                self.put(SVC + ".json", self.table([dict(ROWS[0], **extra)]))
                loaded, why = self.refused(SVC + ".json")
                self.assertEqual(loaded, {})
                self.assertIn("ALE follow-on", why)

    def test_optional_ale_generation_flags_are_independent_booleans(self):
        for flag in ("ale_2g", "ale_3g"):
            self.put(SVC + ".json", self.table([dict(ROWS[0], **{flag: False}), ROWS[1]]))
            rows, why = self.refused(SVC + ".json")
            self.assertIsNone(why)
            self.assertIs(rows[SVC][0][flag], False)
            self.assertNotIn(flag, rows[SVC][1])
            self.put(SVC + ".json", self.table([dict(ROWS[0], **{flag: 1})]))
            self.assertIn(flag, self.refused(SVC + ".json")[1])

    def test_use_and_ports_are_optional(self):
        """The core's label entry (use) and the tuner's ports (ant_rx, ant_tx) ride on the row of
        record (docs/station-controller.md, "The channel table")."""
        row = dict(ROWS[0], use="Calling", ant_rx=1, ant_tx=2)
        self.put(SVC + ".json", self.table([row, ROWS[1]]))
        t, why = self.refused(SVC + ".json")
        self.assertIsNone(why)
        self.assertEqual(t[SVC][0], dict(row, service=SVC))
        self.assertNotIn("use", t[SVC][1])

    def test_refusals_never_carry_a_frequency(self):
        cases = [
            (self.table(service="other"), "`service` does not equal the file name"),
            (self.table(version=2), "version must be 1"),
            (self.table(extra=1), 'unknown key "extra"'),
            (self.table([dict(ROWS[0], mode="DIG")]), "mode must be one of"),
            (self.table([dict(ROWS[0], dial_hz=100000)]), "dial_hz must be whole Hz within HF"),
            (self.table([dict(ROWS[0], dial_hz=4100000.5)]), "dial_hz must be whole Hz within HF"),
            (self.table([dict(ROWS[0], label="-x")]), "label must be"),
            (self.table([ROWS[0], ROWS[0]]), "label TEST1 is in the file twice"),
            (self.table([{"label": "TEST1", "dial_hz": 4100000}]), "must have label, dial_hz, mode"),
            (self.table([dict(ROWS[0], freq=1)]), "must have label, dial_hz, mode"),
            (self.table([dict(ROWS[0], use="net 7100")]), "use must be 0 to 40 printable characters"),
            (self.table([dict(ROWS[0], use=3)]), "use must be"),
            (self.table([dict(ROWS[0], ant_rx=3)]), "ant_rx must be 1 or 2"),
            (self.table([dict(ROWS[0], ant_tx=True)]), "ant_tx must be 1 or 2"),
            ("{", "not a JSON object"),
        ]
        for obj, why in cases:
            with self.subTest(why=why):
                self.put(SVC + ".json", obj)
                t, got = self.refused(SVC + ".json")
                self.assertNotIn(SVC, t)
                self.assertIn(why, got)
                self.assertNotRegex(got, r"\d{5,}")

    def test_owner_and_mode(self):
        self.put(SVC + ".json", self.table(), mode=0o664)
        self.assertEqual(self.refused(SVC + ".json")[1], "writable by group or others")
        self.put(SVC + ".json", self.table())
        t = channels.load_all(self.d, owner_uid=UID + 1)
        self.assertEqual(t, {})
        self.assertIn("not owned by uid", channels.refused()[0][1])

    def test_a_bad_file_leaves_the_others(self):
        self.put(SVC + ".json", self.table())
        self.put("b.json", self.table(service="b", version=9))
        self.put("Bad.json", self.table())
        t, _ = self.refused("b.json")
        self.assertEqual(list(t), [SVC])
        self.assertEqual(sorted(n for n, _ in channels.refused()), ["Bad.json", "b.json"])

    def test_the_amateur_master_is_the_hfn_plans(self):
        with open(os.path.join(REPO, "plans", "channels", "amateur.json")) as f:
            master = json.load(f)
        scan = channels.from_plan(os.path.join(REPO, "plans", "amateur", "hfn"), "amateur")
        scan_rows = [{k: v for k, v in row.items() if k not in ("ale_net", "ale_role")}
                     for row in master["channels"] if row.get("ale_role") not in ("voice", "data")]
        self.assertEqual(dict(master, channels=scan_rows), scan)

    def test_shipped_amateur_follow_on_rows_load_and_match(self):
        name = "amateur.json"
        shutil.copyfile(os.path.join(REPO, "plans", "channels", name), os.path.join(self.d, name))
        os.chmod(os.path.join(self.d, name), 0o644)
        tables, why = self.refused(name)
        self.assertIsNone(why)
        rows = tables["amateur"]
        with open(os.path.join(REPO, "plans", "services", name), encoding="utf-8") as f:
            service = json.load(f)
        calling = service["receive"]["park_channel"]
        for role, automatic in (("data", True), ("voice", False)):
            with self.subTest(role=role):
                candidates = channels.follow_on(rows, service, calling, role, automatic=False)
                self.assertEqual(len(candidates), 1)
                row = candidates[0]
                self.assertEqual(row["mode"], "USB")
                units = row["dial_hz"] // channels.ALE_DIAL_UNIT_HZ
                wire = (units, units, row["mode"], row["mode"])
                self.assertEqual(channels.follow_on(rows, service, calling, role, automatic=automatic, wire=wire),
                                 candidates)

    def test_draws_list_covers_follow_on_outside_the_calling_scan(self):
        with open(os.path.join(REPO, "plans", "channels", "amateur.json")) as f:
            rows = channels._check(json.load(f), "amateur")
        with open(os.path.join(REPO, "plans", "services", "amateur.json")) as f:
            service = json.load(f)
        scan = channels.from_plan(os.path.join(REPO, "plans", "amateur", "hfn"), "amateur")
        scanned = {r["dial_hz"] for r in scan["channels"]}
        text, _, _ = channels.draws_list({"amateur": rows}, {"amateur": service})
        allowed = {int(line.split()[0]) for line in text.splitlines() if not line.startswith("#")}
        for role in ("data", "voice"):
            with self.subTest(role=role):
                targets = channels.follow_on(rows, service, service["receive"]["park_channel"],
                                             role, automatic=False)
                self.assertTrue(targets)
                for row in targets:
                    self.assertTrue(row["dial_hz"] not in scanned)
                    self.assertTrue(row["dial_hz"] in allowed)

        # A voice marking alone cannot authorise a dial outside the data segments.
        voice = next(r for r in rows if r.get("ale_role") == "voice")
        voice["ale_net"] = "unrelated"
        text, _, _ = channels.draws_list({"amateur": rows}, {"amateur": service})
        self.assertFalse(any(line.startswith(str(voice["dial_hz"]) + " ") for line in text.splitlines()))

    def test_cli_prints_no_frequency(self):
        self.put(SVC + ".json", self.table())
        out = io.StringIO()
        self.assertEqual(channels.main(["check", self.d], owner_uid=UID, out=out), 0)
        self.assertEqual(out.getvalue(), "ok test-svc: 2 channels\n")
        out = io.StringIO()
        channels.main(["list", self.d], owner_uid=UID, out=out)
        self.assertEqual(out.getvalue(), "test-svc\n  TEST1 USB\n  TEST2 USB\n")

    def test_names_plan_is_the_cores_chan_lines_private(self):
        # Gangleri 2026-11-29: the labels-only core named every heard dial "unlisted". The interim
        # naming file is the table's USB rows as scan-plan chan lines, mode 0600, never echoed.
        rows = ROWS + [{"label": "TEST3", "dial_hz": 4122000, "mode": "LSB"},
                       {"label": "TEST 4", "dial_hz": 4133000, "mode": "USB"}]
        self.put(SVC + ".json", self.table(rows))
        path = os.path.join(self.d, "names.plan")
        out = io.StringIO()
        self.assertEqual(channels.main(["names-plan", "--out", path, self.d], owner_uid=UID, out=out), 0)
        self.assertEqual(out.getvalue(), "wrote 2 channel name(s), 1 label(s) with a space left out\n")
        self.assertNotRegex(out.getvalue(), r"\d{4}")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            lines = [ln.split() for ln in f if not ln.startswith("#")]
        self.assertEqual(lines, [["chan", "4100000", "TEST1", SVC], ["chan", "4111000", "TEST2", SVC]])
        self.assertEqual([n for n in os.listdir(self.d) if n.startswith(".")], [])
        # Written again over itself (the rename), and nothing written when no table loads.
        self.assertEqual(channels.main(["names-plan", "--out", path, self.d], owner_uid=UID, out=io.StringIO()), 0)
        os.unlink(os.path.join(self.d, SVC + ".json"))
        os.unlink(path)
        self.assertEqual(channels.main(["names-plan", "--out", path, self.d], owner_uid=UID, out=io.StringIO()), 1)
        self.assertFalse(os.path.exists(path))

    def test_draws_list_is_what_the_service_tables_let_key(self):
        """The 857Draws unit's authorised list: USB rows of a service with a table, inside that
        service's data segments, plus eligible follow-on targets, on a 10 Hz step, no spaces.
        The public amateur table and channels, plus made-up rows that must be left out."""
        sdir = tempfile.mkdtemp(prefix="services.", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, sdir, True)
        os.chmod(sdir, 0o755)
        shutil.copy(os.path.join(REPO, "plans", "services", "amateur.json"), sdir)
        os.chmod(os.path.join(sdir, "amateur.json"), 0o644)
        with open(os.path.join(REPO, "plans", "channels", "amateur.json")) as f:
            am = json.load(f)
        # The shipped voice target is outside the service's data segments.
        good = am["channels"]
        extra = [{"label": "OUTSIDE", "dial_hz": 2_000_000, "mode": "USB"},
                 {"label": "ODDSTEP", "dial_hz": good[0]["dial_hz"] + 5, "mode": "USB"},
                 {"label": "LOWER", "dial_hz": good[0]["dial_hz"], "mode": "LSB"},
                 {"label": "WITH SPACE", "dial_hz": good[0]["dial_hz"], "mode": "USB"}]
        self.put("amateur.json", dict(am, channels=am["channels"] + extra))
        self.put(SVC + ".json", self.table())                   # a service with no table
        path = os.path.join(self.d, "draws.list")
        out = io.StringIO()
        rc = channels.main(["draws-list", "--out", path, "--services", sdir, self.d], owner_uid=UID, out=out)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertNotRegex(out.getvalue(), r"\d{4}")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            lines = [ln.split() for ln in f if not ln.startswith("#")]
        self.assertTrue(lines == [[str(r["dial_hz"]), r["label"], "amateur"] for r in good])
        self.assertGreater(len(lines), 0)
        self.assertIn("left out", out.getvalue())
        # To stdout for draws-chanload -, with the counts on stderr.
        buf = io.StringIO()
        self.assertEqual(channels.main(["draws-list", "--out", "-", "--services", sdir, self.d],
                                       owner_uid=UID, out=buf), 0)
        self.assertEqual([ln.split() for ln in buf.getvalue().splitlines() if not ln.startswith("#")], lines)
        # No service table at all: nothing is authorised, nothing written.
        os.unlink(os.path.join(sdir, "amateur.json"))
        os.unlink(path)
        self.assertEqual(channels.main(["draws-list", "--out", path, "--services", sdir, self.d],
                                       owner_uid=UID, out=io.StringIO()), 1)
        self.assertFalse(os.path.exists(path))


class ScanSetCheck(unittest.TestCase):
    PLAN = ("service test-svc\nrate 8000000\nbw_khz 7000\ndwell 2.0\nwindow 4120000 4100000 4111000\n"
            "chan 4100000 TEST1 test-svc\nchan 4111000 - test-svc\n")

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="scan_check.", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.plan = os.path.join(self.d, "p.plan")
        with open(self.plan, "w") as f:
            f.write(self.PLAN)

    def check(self, rows):
        scan_set.check_channels([merge_plan.read_plan(self.plan, SVC)], {SVC: [dict(r, service=SVC) for r in rows]})

    def test_a_plan_of_the_tables_passes(self):
        self.check(ROWS)
        scan_set.check_channels([merge_plan.read_plan(self.plan, SVC)], {})   # no channel file: not checked

    def test_a_label_not_in_the_table_or_on_another_dial_is_refused(self):
        with self.assertRaises(scan_set.ScanError) as cm:
            self.check(ROWS[1:])
        self.assertEqual(str(cm.exception), "channel `TEST1` of test-svc's scan plan is not in the channel table")
        with self.assertRaises(scan_set.ScanError) as cm:
            self.check([dict(ROWS[0], dial_hz=4100100)])
        self.assertIn("has another dial than the channel table's", str(cm.exception))
        self.assertNotRegex(str(cm.exception), r"\d{5,}")


if __name__ == "__main__":
    unittest.main()
