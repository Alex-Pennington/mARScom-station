# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline #236 checks, including the legs' actual report paths."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import agent_walk
import appa_tx
import gale_tx
import link_quality
import mode_table as mt
import payload_modes_leg as payload
import voice_leg


class ModeTable(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.table = self.directory / "table.jsonl"
        mt.update([], self.table, sync=True)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-I", ROOT / "tools/mode_table.py", "--table", self.table, *args],
                              capture_output=True, text=True)

    def test_pin_never_stages_or_publishes_rows(self):
        before = self.table.read_bytes()
        with mock.patch.dict(mt.os.environ, GALE_DEPLOY_COMMIT="b" * 40):
            run = mt.Run(str, self.table, self.directory)
            run.commit = "b" * 40
            run.record("75S", "self", "PASS", pair="modem loopback")
            run.finish()
            self.assertFalse((self.directory / "pending").exists())
            self.assertEqual(before, self.table.read_bytes())
            with self.assertRaisesRegex(ValueError, "REFUSED: pinned"):
                mt.publish()

    def test_tsv_and_markdown(self):
        seed = self.directory / "fixture.tsv"
        seed.write_text(
            "family\tmode\tdirection\tresult\tlog_written_utc\tcommit\tservice\tevidence\tcause_as_recorded\tcore_commit\tcore_evidence\tradio_pair\n"
            "payload\tD1S\thar>gangleri\tFAIL\t2026-12-01T12:00:00Z\tabcdef1234\tx\tx.log:7\tbad | link\t123456789\tfresh:4\tpair\n"
            "ARQ\t75S\tgangleri>har\tPASS\t2026-12-01T12:01:00Z\tabcdef1234\tx\tx.log:8\t-\t123456789\tfresh:4\tpair\n"
            "voice\tCodec2 700C\thar>gangleri\tPASS\t2026-12-01T12:02Z\tabcdef1234\tx\tx.log:9\tstep order\t123456789\tfresh:4\tpair\n"
            "payload\tD7S\tgangleri>har\tNOT RUN\t2026-12-01T12:03Z\tabcdef1234\tx\tx.log:10\tharness fault\t123456789\tfresh:4\tpair\n"
            "voice\tmelpe-600\t-\tNEVER SENT\t-\t-\t-\t-\t-\t-\t-\t-\n")
        result = self.cli("import", seed)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = mt.read(self.table)
        self.assertEqual(rows["D1S BW3kHz", "B>A"]["core_evidence"], "fresh:4")
        self.assertEqual(rows["ARQ 75S", "A>B"]["result"], "PASS")
        voice = rows["codec2-700c", "B>A"]
        self.assertEqual((voice["utc"], voice["cause"]), ("2026-12-01T12:02:00Z", None))
        skipped = rows["D7S BW3kHz", "A>B"]
        self.assertEqual((skipped["result"], skipped["cause"], skipped["log"]), ("NOT RUN", "harness fault", "x.log:10"))
        for way in mt.WAYS:
            self.assertEqual(rows["melpe-600", way], dict(mt.blank(("melpe-600", way)), cause=mt.NEVER_SENT))
        md = self.table.with_suffix(".md")
        self.assertIn(r"| abcdef12 | 12345678 | pair | x.log:7 | bad \| link |", md.read_text())
        self.assertEqual(self.cli("check").returncode, 0)
        md.write_text(md.read_text() + "\n")
        self.assertIn("stale Markdown", self.cli("check").stderr)

    def test_long_cause_round_trip(self):
        cause = "decoder lost sync, " * 40 + "delivery ends after 0 bytes"
        with self.fake():
            mt.record("75S", "self", False, cause, pair="modem loopback")
        self.assertEqual(mt.read(self.table)["75S", "self"]["cause"], cause)

        seed = self.directory / "long.tsv"
        seed.write_text(
            "family\tmode\tdirection\tresult\tlog_written_utc\tcommit\tservice\tevidence\tcause_as_recorded\tcore_commit\tcore_evidence\tradio_pair\n"
            f"payload\t75S\thar>gangleri\tFAIL\t2026-12-01T12:00Z\tabcdef1234\tx\tx.log:7\t{cause}\t123456789\tfresh:4\tpair\n")
        result = self.cli("import", seed)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(mt.read(self.table)["75S", "B>A"]["cause"], cause)
        self.assertEqual(self.table.with_suffix(".md").read_text().count(cause), 2)

    def test_run_withholds_only_unsafe_causes(self):
        raw = "move failed on channel private"
        with self.assertRaisesRegex(ValueError, "unsafe frequency or channel in cause"):
            mt.check_public({"cause": raw})
        with mt.recording(agent_walk.mask, table=self.table, directory=self.directory, env={}) as run:
            run.commit, run.core = "aaaaaaa", "bbbbbbb"
            mt.record("ale", "a", False, raw)
            mt.record("rlsu", "b", False, "timeout")
        rows = mt.read(self.table)
        self.assertEqual(rows["ale", "A>B"]["cause"], "cause withheld, see log")
        self.assertEqual(rows["rlsu", "B>A"]["cause"], "timeout")

    def test_leg_causes_use_run_mask(self):
        mask = mock.Mock(wraps=agent_walk.mask)
        with mt.recording(mask, table=self.table, directory=self.directory, env={}) as run:
            run.commit, run.core = "aaaaaaa", "bbbbbbb"
            error = "failed at " + str(10**7)
            mt.record("ale", "a", False, error)
            mt.record("rlsu", "b", False, error)
            mt.record(mt.payload("75S"), "a", False, error)
            mt.voice({"profile": "melpe-600", "from": "b"}, voice_leg.PROFILES, False, error)
        self.assertGreaterEqual(len(run.rows), 4)
        for row in run.rows:
            self.assertEqual(row["cause"], "failed at <freq>")
        mask.assert_called_with(error)

    def test_public_fields(self):
        row = dict(mt.blank(("75S", "A>B")), result="FAIL", utc="2026-12-01T00:00:00Z",
                   greybeard_ale="abc123de", phoenix_nest_mars="12345678", log="run.log:1",
                   radio_pair="FT-897D (SCU-17) / FT-857D (857Draws unit)",
                   cause="DEC-eb5276f4e449 burst 14109 (16000 bps) quality 7.0 dB, commit abc123de")
        mt.update([row], self.table)
        self.assertEqual(self.cli("check").returncode, 0)
        before = self.table.read_bytes()
        for token in ("Q9ZZZ/P", "qq0qq", "9Q1ABC", "QZA77", "QXQ1234", "QQQQ12QQ", "9QQ123", "9QZ12QZ",
                      "QQM901", "QQM9QZ", "QQMAA1", "QQRBB2", "QQ9AAA1",
                      "7074500 Hz", "7074.5kHz", "7 MHz", "7.0745", "14109.0",
                      "channel 7", "chan=blue", "CH#4", "ch12", "P1", "n1"):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "unsafe"):
                mt.update([dict(row, cause=f"heard ({token})")], self.table)
        self.assertEqual(self.table.read_bytes(), before)
        for field in (*mt.FIELDS, "core_evidence", "measurement"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "unsafe"):
                mt.validate(dict(row, **{field: "run_QQMAA1.log:1"}))

    def test_generated_citations_exclude_scratch_names(self):
        for name in ("tmpa1234xyz", "tmp1234", "tmpab12cd", "tmp_p1", "pytest-7/tmpq1abc"):
            with self.subTest(name=name):
                root = self.directory / name
                run = mt.Run(str, table=root / "table.jsonl", directory=root / "modes", env={})
                run.commit, run.core = "aaaaaaa", "bbbbbbb"
                run.record("75S", "a", "PASS")
                root.mkdir(parents=True)
                run.table.write_bytes(self.table.read_bytes())
                run.finish()
                citation = mt.read(run.table)["75S", "A>B"]["log"]
                self.assertRegex(citation, r"^modes/[0-9a-f]{32}\.jsonl:1$")

    def test_caller_citations_and_cause_still_checked(self):
        for field in ("log", "core_evidence", "cause"):
            for token in ("Q9ZZZ", "tmpa1234xyz", "P1", "7.0745"):
                with self.subTest(field=field, token=token), self.assertRaisesRegex(ValueError, "unsafe"):
                    mt.check_public({field: f"local/test-results/modes/{token}/{'a'*32}.jsonl:1"})

    def test_public_import_check_and_publish(self):
        seed = self.directory / "seed.tsv"
        seed.write_text("family\tmode\tdirection\tresult\tcause_as_recorded\n"
                        "payload\t75S\tgangleri>har\tPASS\tQQMAA1\n")
        self.assertIn("unsafe", self.cli("import", seed).stderr)
        rows = mt.read(self.table)
        rows["75S", "A>B"].update(result="FAIL", utc="2026-12-01T00:00:00Z", greybeard_ale="a"*40,
                                  phoenix_nest_mars="b"*40, radio_pair="pair", log="log:1",
                                  cause="decode", core_evidence="fresh/P1.log")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            mt.write_table(self.table, rows)
        self.table.write_text("".join(json.dumps(row) + "\n" for row in rows.values()))
        self.table.with_suffix(".md").write_text(mt.markdown(rows))
        self.assertIn("unsafe", self.cli("check").stderr)
        with mock.patch.object(mt, "TABLE", self.table), mock.patch.object(subprocess, "check_output") as git:
            with self.assertRaisesRegex(ValueError, "unsafe"):
                mt.publish()
            git.assert_not_called()

    def test_checked_in_table_is_public(self):
        rows = mt.read(mt.TABLE)
        self.assertEqual(mt.TABLE.with_suffix(".md").read_bytes(), mt.markdown(rows).encode())

    def test_merge_results(self):
        key = ("75S", "A>B")
        passed = dict(mt.blank(key), result="PASS", utc="2026-12-01T00:00:00Z", log="log:1",
                      greybeard_ale="a"*40, phoenix_nest_mars="b"*40, radio_pair="pair")
        newer = dict(passed, utc="2026-12-02T00:00:00Z", log="log:2", greybeard_ale="c"*40)
        miss = dict(newer, result="LINK QUALITY", cause="no decode")
        failed = dict(newer, result="FAIL", cause="decode")
        skipped = dict(newer, result="NOT RUN", cause="skipped")
        wip = dict(passed, wip={k: failed[k] for k in mt.FIELDS[2:]})
        later = dict(newer, utc="2026-12-03T00:00:00Z")
        quality = dict(miss, utc=later["utc"], phoenix_nest_mars="d"*40)
        deferred_row = dict(passed, wip={k: quality[k] for k in mt.WIP_FIELDS})
        mt.validate(deferred_row)
        self.assertIn("WIP: LINK QUALITY at ccccccc", mt.markdown({key: deferred_row}))
        deferred = json.loads((ROOT / "docs/mode-table-deferred.json").read_text())
        self.assertEqual(mt.pick({key: deferred_row}, lambda row: True, deferred), ([], [], []))
        retry = dict(failed, utc="2026-12-04T00:00:00Z")
        for old, incoming, expected in [
                (passed, miss, passed), (miss, passed, passed),
                (passed, newer, newer), (newer, passed, newer),
                (passed, failed, wip), (passed, skipped, skipped),
                (wip, later, later), (wip, miss, wip),
                (wip, quality, deferred_row), (deferred_row, failed, deferred_row),
                (deferred_row, retry, dict(passed, wip={k: retry[k] for k in mt.WIP_FIELDS})),
                (passed, wip, wip), (wip, passed, wip),
                (dict(failed, utc=passed["utc"]), failed, failed),
                (dict(miss, utc=passed["utc"]), failed, failed),
                (dict(skipped, utc=passed["utc"]), failed, failed),
                (mt.blank(key), failed, failed),
                (dict(miss, utc=passed["utc"]), newer, newer)]:
            with self.subTest(old=old["result"], incoming=incoming["result"], utc=incoming["utc"]):
                rows = {key: old.copy()}
                self.assertEqual(mt.merge_rows(rows, {key: incoming}), int(expected != old))
                self.assertEqual(rows[key], expected)

    def test_stand_pairs_and_updates(self):
        key = ("600S", "A>B")
        station = dict(mt.blank(key), result="PASS", utc="2026-12-15T00:00:00Z", log="air:1",
                       greybeard_ale="a"*40, phoenix_nest_mars="b"*40, radio_pair=mt.RADIOS)
        self.assertFalse(mt.is_stand(station))
        self.assertFalse(mt.is_stand(dict(station, radio_pair="tx FT-897D (SCU-17) -> rx FT-857D (857Draws unit)")))
        for pair in ("T1 stand A/B", "T1 self-receive", "modem loopback"):
            with self.subTest(pair=pair):
                stand = dict(station, radio_pair=pair, utc="2026-12-16T00:00:00Z", log="stand:1")
                failed = dict(stand, result="FAIL", cause="decode", utc="2026-12-16T00:01:00Z", log="stand:2")
                wip = {field: failed[field] for field in mt.WIP_FIELDS}
                self.assertTrue(mt.is_stand(stand))
                self.assertEqual(mt.merge_row(mt.blank(key), stand), stand)
                self.assertEqual(mt.merge_row(stand, failed), dict(stand, wip=wip))
                self.assertEqual(mt.merge_row(station, failed), station)
                self.assertEqual(mt.merge_row(station, dict(station, wip=wip)), station)
                self.assertEqual(mt.merge_row(dict(station, result="FAIL", cause="decode"), stand),
                                 dict(station, result="FAIL", cause="decode"))

    def test_merge_driver_preserves_station_evidence(self):
        base, ours, theirs = [self.directory / p for p in ("base", "ours", "theirs")]
        stations, stands = {}, {}
        for mode in ("600S", "ARQ 600S", "ale"):
            for way in mt.WAYS:
                key = (mode, way)
                passed = dict(mt.blank(key), result="PASS", utc="2026-12-15T00:00:00Z", log="air:1",
                              greybeard_ale="a"*40, phoenix_nest_mars="b"*40, radio_pair=mt.RADIOS)
                failed = dict(passed, result="FAIL", cause="decode", utc="2026-12-15T01:00:00Z", log="air:2")
                stands[key] = dict(passed, radio_pair="T1 stand A/B", utc="2026-12-16T00:00:00Z",
                                   greybeard_ale="c"*40, phoenix_nest_mars="d"*40, log="stand:1")
                if mode == "600S" or key == ("ARQ 600S", "B>A"):
                    passed["wip"] = {field: failed[field] for field in mt.WIP_FIELDS}
                stations[key] = passed
        key = ("75S", "A>B")
        stations[key] = dict(stations["ale", "A>B"], mode="75S", result="FAIL", cause="decode")
        stands[key] = dict(stands["600S", "A>B"], mode="75S", utc="2026-12-14T00:00:00Z")
        mt.write_table(base, {key: mt.blank(key)}, render=False)
        for left, right in ((stations, stands), (stands, stations)):
            mt.write_table(ours, left, render=False)
            mt.write_table(theirs, right, render=False)
            result = self.cli("merge", base, ours, theirs)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(mt.load_rows(ours), stations)

    def test_wip_evidence_and_stop(self):
        key = ("75S", "A>B")
        passed = dict(mt.blank(key), result="PASS", utc="2026-12-01T00:00:00Z", log="log:1",
                      greybeard_ale="a"*40, phoenix_nest_mars="b"*40, radio_pair="pair",
                      core_evidence="fresh:1")
        failed = dict(mt.blank(key), result="FAIL", utc="2026-12-03T00:00:00Z", log="log:3",
                      greybeard_ale="c"*40, phoenix_nest_mars="d"*40, radio_pair="other", cause="decode")
        earlier = dict(failed, utc="2026-12-02T00:00:00Z", log="log:2")
        mt.update([passed, earlier, failed, earlier], self.table)
        row = mt.read(self.table)[key]
        self.assertEqual(row, dict(passed, wip={k: failed[k] for k in mt.FIELDS[2:]}))
        md = self.table.with_suffix(".md").read_text()
        self.assertIn("PASS: 1 · FAIL: 0", md)
        self.assertIn("WIP: 1", md.splitlines())
        self.assertIn("WIP: fails at ccccccc 2026-12-03T00:00:00Z", md)
        for changes in (dict(result="PASS"), dict(utc=passed["utc"]), dict(cause="QQMAA1")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                mt.validate(dict(row, wip=dict(row["wip"], **changes)))
        result = self.cli("stop-wip", *key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(mt.read(self.table)[key], failed)
        self.assertEqual(self.cli("check").returncode, 0)
        result = self.cli("stop-wip", *key)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no wip", result.stderr)

    def test_merge_and_sync_drop_unoffered_placeholders(self):
        expected = self.table.read_bytes()
        base, theirs = self.directory / "base", self.directory / "theirs"
        stale = [mt.blank((mode, way)) for mode in gale_tx.HARRIS + gale_tx.DIGITAL_VOICE
                 for way in mt.WAYS]
        stale.append(dict(mt.blank(("ARQ 75S", "self")), result=""))
        stale.append(dict(mt.blank(("ARQ 150S", "self")), result=None))
        old = expected + b"".join((json.dumps(row) + "\n").encode() for row in stale)
        base.write_bytes(old)
        theirs.write_bytes(old)
        result = self.cli("merge", base, self.table, theirs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.table.read_bytes(), expected)

        self.table.write_bytes(old)
        result = self.cli("sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.table.read_bytes(), expected)

    def test_unoffered_pass_survives_merge_and_sync_for_review(self):
        key = ("600H", "A>B")
        passed = dict(mt.blank(key), result="PASS", utc="2026-12-01T00:00:00Z", greybeard_ale="a"*40,
                      phoenix_nest_mars="b"*40, radio_pair="pair", log="log:1")
        skipped = dict(passed, result="NOT RUN", cause="skipped", utc="2026-12-02T00:00:00Z")
        base, theirs = self.directory / "base", self.directory / "theirs"
        mt.write_table(base, {key: passed}, render=False)
        mt.write_table(theirs, {key: skipped}, render=False)
        for args in [("merge", base, self.table, theirs), ("sync",)]:
            result = self.cli(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(mt.load_rows(self.table)[key], passed)
        result = self.cli("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unoffered", result.stderr)
        self.assertIn(str(key), result.stderr)

    def test_merge_driver(self):
        base, ours, theirs = [self.directory / p for p in ("base", "ours", "theirs")]
        key = ("75S", "A>B")
        event = dict(mt.blank(key), result="PASS", utc="2026-12-01T00:00:00Z", greybeard_ale="a"*40,
                     phoenix_nest_mars="b"*40, radio_pair="pair", log="log:1")
        newer = dict(event, utc="2026-12-01T00:00:00.1Z")
        mt.write_table(ours, {key: event}, render=False)
        mt.write_table(theirs, {key: newer}, render=False)
        other = ("75S", "B>A")
        mt.write_table(base, {other: mt.blank(other)}, render=False)
        result = self.cli("merge", base, ours, theirs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(mt.load_rows(ours), {key: newer, other: mt.blank(other)})

        miss = dict(newer, result="LINK QUALITY", cause="no decode", log="log:2")
        failed = dict(event, result="FAIL", cause="decode", utc="2026-12-01T00:00:00.05Z")
        wip = dict(event, wip={k: failed[k] for k in mt.FIELDS[2:]})
        quality = dict(event, wip={k: miss[k] for k in mt.WIP_FIELDS})
        for left, right, expected in [(event, miss, event), (miss, event, event),
                                      (miss, failed, quality), (failed, miss, quality),
                                      (quality, wip, quality), (wip, quality, quality),
                                      (quality, miss, miss), (miss, quality, miss),
                                      (event, wip, wip), (wip, newer, newer),
                                      (wip, failed, failed), (failed, wip, failed)]:
            with self.subTest(ours=left["result"], theirs=right["result"]):
                ancestor = {"LINK QUALITY": quality, "FAIL": wip}.get(expected["result"], event)
                for path, row in [(base, ancestor), (ours, left), (theirs, right)]:
                    mt.write_table(path, {key: row}, render=False)
                result = self.cli("merge", base, ours, theirs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(mt.load_rows(ours), {key: expected})

    def test_pick_changed_builds(self):
        import harness
        ci = harness.preflight.inputs.Ops()._ci()
        ale, core = (self.directory / name for name in ("ale", "core"))

        def commit(repo, path):
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
            if not repo.exists():
                repo.mkdir()
                git("init", "-q", "-b", "fixture")
                git("config", "user.name", "Test")
                git("config", "user.email", "test@example.invalid")
            (repo / path).parent.mkdir(exist_ok=True, parents=True)
            (repo / path).touch()
            git("add", "--", path)
            git("commit", "-qm", "fixture")
            if repo == core:
                git("update-ref", "refs/remotes/" + ci.DEFAULT_CORE_REF, "HEAD")
            return git("rev-parse", "HEAD")

        base, pinned = commit(ale, "base"), commit(core, "base")
        deferred = json.loads((ROOT / "docs/mode-table-deferred.json").read_text())
        self.enterContext(mock.patch.object(mt, "ROOT", ale))
        self.enterContext(mock.patch.object(ci, "CORE_REPO", core))
        keys = [(mt.payload("D10L"), "A>B"), ("rlsu", "B>A")]
        rows = {key: dict(mt.blank(key), result="FAIL", greybeard_ale=base, phoenix_nest_mars=pinned)
                for key in keys}
        rows[keys[1]] = dict(rows[keys[1]], result="PASS", wip={k: rows[keys[1]][k] for k in mt.WIP_FIELDS})
        commit(ale, "docs/change.md")
        commit(core, "docs/rlsu.md")
        commit(core, "src/appliance-core/src/locale.cpp")
        self.assertEqual(mt.pick(rows, mt.changed_components(), deferred), ([], [], []))
        arq = ("ARQ 2400S", "B>A")
        voice = ("codec2-1200", "A>B")
        receipt_rows = dict(rows)
        for key in (arq, voice):
            receipt_rows[key] = dict(rows[keys[0]], mode=key[0], direction=key[1])
        self.assertEqual(mt.pick(receipt_rows, mt.changed_components(), deferred), ([], [], []))
        for path in ("src/appliance-core/src/core.cpp", "src/appliance-core/src/api_inbox.cpp"):
            pinned = commit(core, path)
            self.assertEqual(mt.pick(receipt_rows, mt.changed_components(), deferred),
                             (sorted(keys + [arq]), [], []))
            for row in receipt_rows.values():
                row.get("wip", row)["phoenix_nest_mars"] = pinned

        commit(ale, "third_party/m110-modem/src/m110d/appd_rx.h")
        self.assertEqual(mt.pick(rows, mt.changed_components(), deferred)[0], keys[:1])
        commit(core, "src/appliance-core/rlsu.cpp")
        self.assertEqual(mt.pick(rows, mt.changed_components(), deferred)[0], keys)

    def test_gate_later_deferred_and_soak(self):
        deferred = json.loads((ROOT / "docs/mode-table-deferred.json").read_text())
        fresh, passed, later = ("4800S", "self"), ("75S", "A>B"), ("codec2-1200", "B>A")
        rows = {passed: dict(mt.blank(passed), result="PASS")}
        for way in mt.WAYS:
            for mode, result in (("D8M", "FAIL"), ("D9U", "PASS"), ("600S", "LINK QUALITY")):
                key = mt.payload(mode), way
                rows[key] = dict(mt.blank(key), result=result)
        self.assertEqual(mt.pick(rows, lambda _: True, deferred), ([], [], [passed]))
        rows[later] = mt.blank(later)
        rows[fresh] = mt.blank(fresh)
        self.assertEqual(mt.pick(rows, lambda _: True, deferred), ([fresh], [later], []))
        keys = [fresh] + [(mode, way) for mode in ("aqc-ale", "codec2-1200") for way in mt.WAYS]
        mt.write_table(self.table, {key: mt.blank(key) for key in keys})
        preview = self.cli("pick")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        t1 = "python3 -I tools/agent_walk.py t1"
        self.assertIn(f"4800S\tself\t{t1} --payload-modes --skip-station-tables", preview.stdout)
        for way in mt.WAYS:
            self.assertIn(f"aqc-ale\t{way}\t{t1} --aqc", preview.stdout)
            self.assertIn(f"codec2-1200\t{way}\tno service table offers codec2-1200", preview.stdout)
        for group in ("steps", "matrix"):
            plan = self.cli("pick", group)
            self.assertEqual(plan.returncode, 0, plan.stderr)
            self.assertEqual(plan.stdout, "")
            self.assertIn(t1, plan.stderr)

    def test_soak_plan_reaches_only_selected_direction(self):
        key = ("75S", "B>A")
        row = dict(mt.blank(key), result="PASS", utc=mt.utc(), radio_pair="pair",
                   log="log:1", greybeard_ale="a"*40, phoenix_nest_mars="b"*40)
        mt.write_table(self.table, {key: row})
        plan = self.cli("pick", "matrix")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        label, keys, steps, modes, arq, directions = plan.stdout.strip().split("|")
        self.assertEqual((label, steps, modes, arq, directions), ("soak", "", "75S", "", "Payload:75S:har"))
        with (mock.patch.dict(mt.os.environ, GALE_MODE_KEYS=keys),
              mock.patch.object(payload, "opted_in", return_value=("service", dict.fromkeys(mt.PAIR, ["75S"]))),
              mock.patch.object(payload, "payload_modes", return_value=["75S"]),
              mock.patch.object(payload, "direction", return_value=(0, 1, False)) as direction):
            payload.run(dict.fromkeys(mt.PAIR, mock.Mock()), {}, mock.Mock(), selected=("75S",), out=lambda _: None)
            direction.assert_called_once()
            self.assertEqual(direction.call_args.args[:2], mt.PAIR[::-1])

    def test_menu_publish_and_soak(self):
        git, remote, _ = self.prepare_publish()
        before = git("status", "--short")
        for soak in (True, False):
            run_id = mt.uuid.uuid4().hex
            menu = run_id + "-mode-matrix"
            start = mt.utc()
            # The gate sets GALE_NO_TABLE=1. This fixture publishes to its own bare repo.
            env = dict(GALE_NO_TABLE="0", GALE_MENU_RUN=menu, GALE_MODE_LABEL="soak" if soak else "pick",
                       GALE_MODE_KEYS=json.dumps([["75S", "A>B"]]))
            with mock.patch.dict(mt.os.environ, env):
                with mt.recording(str, table=mt.TABLE, directory=mt.LOCAL) as run:
                    run.commit, run.core = "c"*40, "b"*40
                    # Match the fixture's station pair without querying station versions.
                    run.record("75S", "a", "FAIL", "decode", pair="pair")
                    run.record("75S", "b", "PASS")
                mt.publish((menu, start, 1))
            branch = "results/" + run_id
            path = "docs/runs/" + run_id + ".json"
            self.assertEqual(git("--git-dir", remote, "rev-parse", branch), git("rev-parse", branch))
            self.assertEqual(git("--git-dir", remote, "rev-parse", "main"), git("rev-parse", "HEAD"))
            tables = ["docs/mode-table.jsonl", "docs/mode-table.md"]
            self.assertEqual(git("diff", "--name-only", "HEAD", branch).splitlines(),
                             [path] if soak else [*tables, path])
            summary = json.loads(git("show", branch + ":" + path))
            self.assertEqual(summary["log"], "local/test-menu/" + menu + ".log")
            self.assertEqual(summary["results"]["FAIL"], [["75S", "A>B"]])
            self.assertEqual(summary["results"]["PASS"], [])
            if soak:
                self.assertEqual(summary["kind"], "soak")
                self.assertEqual(summary["changed"], [["75S", "A>B"]])
                self.assertTrue(json.loads(next((mt.LOCAL / run_id).glob("*.jsonl")).read_text())["soak"])
            self.assertEqual(git("status", "--short"), before)

    def prepare_publish(self):
        root = self.directory / "caller"
        table = root / "docs/mode-table.jsonl"
        table.parent.mkdir(parents=True)
        remote = self.directory / "saga.git"

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

        git("init", "-q", "-b", "runner")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        git("init", "-q", "--bare", remote)
        git("remote", "add", "saga", remote)
        key = ("75S", "A>B")
        event = dict(mt.blank(key), result="PASS", utc="2026-12-01T00:00:00Z", greybeard_ale="a"*40,
                     phoenix_nest_mars="b"*40, radio_pair="pair", log="log:1")
        mt.update([event], table, sync=True)
        git("add", "docs")
        git("commit", "-qm", "base")
        git("push", "-q", "saga", "HEAD:main")
        (root / "unrelated").touch()
        git("add", "unrelated")
        self.enterContext(mock.patch.object(mt, "ROOT", root))
        local = root / "local/test-results/modes"
        self.enterContext(mock.patch.object(mt, "LOCAL", local))
        with mt.recording(str, table=table, directory=local, env={}, kind="payload_modes_leg") as run:
            run.commit, run.core = "c"*40, "b"*40
            run.record("75S", "b", "PASS")
            run.record("75S", "a", "LINK QUALITY", "missed")
            run.record("ARQ 75S", "a", "FAIL", "failed")
            run.record("codec2-700c", "b", "NOT RUN", "skipped")
            run.record("ale", "a", "PASS")
        rows = mt.read(table)
        rows[key]["utc"] = "2025-01-01T00:00:00Z"
        mt.write_table(table, rows)
        git("add", "--", "docs/mode-table.jsonl")
        self.enterContext(mock.patch.object(mt, "TABLE", table))
        rows[key] = event
        return git, remote, rows

    def test_publish_stand_over_remote_pass(self):
        git, remote, rows = self.prepare_publish()
        key = ("75S", "A>B")
        passed = rows[key]
        stand = dict(passed, utc="2026-12-16T00:00:00Z", radio_pair="T1 stand A/B", log="stand:1")
        mt.write_table(mt.TABLE, {**rows, key: stand})
        with mock.patch("builtins.print"):
            mt.publish()
        branch = git("for-each-ref", "--format=%(refname:short)", "refs/heads/table/")
        published = git("show", branch + ":docs/mode-table.jsonl")
        self.assertIn(passed, [json.loads(line) for line in published.splitlines()])

    def test_publish_failure_over_remote_pass(self):
        git, remote, rows = self.prepare_publish()
        key = ("75S", "A>B")
        passed = rows[key]
        failed = dict(passed, utc="2026-12-02T00:00:00Z", greybeard_ale="d"*40,
                      log="log:2", result="FAIL", cause="decode")
        mt.write_table(mt.TABLE, {**rows, key: failed})
        with mock.patch("builtins.print"):
            mt.publish()
        branch = git("for-each-ref", "--format=%(refname:short)", "refs/heads/table/")
        published = git("show", branch + ":docs/mode-table.jsonl")
        self.assertIn(dict(passed, wip={k: failed[k] for k in mt.FIELDS[2:]}),
                      [json.loads(line) for line in published.splitlines()])

    def test_publish(self):
        git, remote, rows = self.prepare_publish()
        incoming = mt.load_rows(mt.TABLE)
        stale = ("1200V", "B>A")
        incoming[stale] = mt.blank(stale)
        mt.write_table(mt.TABLE, incoming)
        with mock.patch("builtins.print") as out:
            mt.publish()
        branch, commit = git("for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/table/").split()
        out.assert_called_once_with(f"published 4 rows to {branch} {commit}; checkout table restored")
        self.assertEqual(git("status", "--short", "--", "docs/mode-table.*"), "")
        self.assertEqual(git("--git-dir", remote, "rev-parse", branch), commit)
        run_id = Path(rows["75S", "B>A"]["log"].split(":")[0]).stem
        summary_path = f"docs/runs/{run_id}.json"
        self.assertEqual(git("diff", "--name-only", "HEAD", commit).splitlines(),
                         ["docs/mode-table.jsonl", "docs/mode-table.md", summary_path])
        summary = json.loads(git("show", commit + ":" + summary_path))
        self.assertEqual(summary["run_id"], run_id)
        self.assertEqual(summary["commits"], ["c"*40])
        self.assertEqual(summary["kind"], "payload_modes_leg")
        self.assertLessEqual(mt.instant(summary["start_utc"]), mt.instant(summary["end_utc"]))
        self.assertEqual(summary["results"], {
            "PASS": [["75S", "B>A"], ["ale", "A>B"]], "FAIL": [["ARQ 75S", "A>B"]],
            "LINK QUALITY": [["75S", "A>B"]], "NOT RUN": [["codec2-700c", "B>A"]],
            "NOT APPLICABLE": []})
        totals = summary["counts"]
        self.assertEqual(totals["Payload"]["A>B"]["LINK QUALITY"], 1)
        self.assertEqual(totals["Payload"]["A>B"]["PASS"], 0)
        self.assertEqual(totals["Payload"]["B>A"]["PASS"], 1)
        self.assertEqual(totals["Link setup"]["A>B"]["PASS"], 1)
        self.assertEqual(totals["ARQ"]["A>B"]["FAIL"], 1)
        self.assertEqual(totals["Voice"]["B>A"]["NOT RUN"], 1)
        self.assertFalse(list((mt.LOCAL / "pending").iterdir()))
        published = git("show", commit + ":docs/mode-table.jsonl")
        self.assertEqual([json.loads(line) for line in published.splitlines()], [rows[k] for k in sorted(rows)])
        self.assertEqual(git("show", commit + ":docs/mode-table.md"), mt.markdown(rows).strip())
        self.assertEqual(git("branch", "--show-current"), "runner")
        self.assertEqual(git("diff", "--cached", "--name-only"), "unrelated")

    def test_duplicate_run_id(self):
        git, remote, _ = self.prepare_publish()
        pending = next((mt.LOCAL / "pending").glob("*.json"))
        existing = mt.ROOT / "docs/runs" / pending.name
        existing.parent.mkdir()
        existing.write_text("original")
        with self.assertRaisesRegex(ValueError, "duplicate run id"):
            mt.publish()
        self.assertEqual(existing.read_text(), "original")
        self.assertTrue(pending.exists())
        self.assertFalse(git("--git-dir", remote, "branch", "--list", "table/*"))
        with self.assertRaises(FileExistsError):
            mt.write_summary(existing, mt.read_summary(pending))

    def test_remote_summary_uses_tier_times(self):
        local = self.directory / "modes"
        tier = {"started": "20261210T122030Z", "ended": "20261210T122045Z"}
        with mt.recording(str, table=self.table, directory=local, env={}, kind="t1", tier=tier) as run:
            run.commit = "a"*40
            run.record("75S", "self", "PASS", pair="modem loopback")
        summary = mt.read_summary(next((local / "pending").glob("*.json")))
        self.assertEqual(summary["start_utc"], "2026-12-10T12:20:30Z")
        self.assertEqual(summary["end_utc"], "2026-12-10T12:20:45Z")
        self.assertEqual(summary["counts"]["Payload"]["self"]["PASS"], 1)

    def test_summary_check(self):
        run_id = "a"*32
        path = self.directory / "runs" / (run_id + ".json")
        events = [dict(mt.blank((mt.WIDE, "A>B")), greybeard_ale="a"*40)]
        summary = mt.run_summary(run_id, "t1", mt.utc(), mt.utc(), events)
        mt.write_summary(path, summary)
        self.assertEqual(self.cli("check").returncode, 0)
        for bad in (dict(summary, extra="unexpected"), dict(summary, counts=dict(summary["counts"], extra=0)),
                    dict(summary, kind="7.0745"), dict(summary, commits=["192.0.2.1"]),
                    dict(summary, results=dict(summary["results"], PASS=[["Q9ZZZ", "A>B"]]))):
            path.write_text(json.dumps(bad))
            self.assertNotEqual(self.cli("check").returncode, 0)

    def test_failed_push_preserves_table(self):
        git, remote, _ = self.prepare_publish()
        git("remote", "set-url", "--push", "saga", self.directory / "missing.git")
        files = (mt.TABLE, mt.TABLE.with_suffix(".md"))
        before = [path.read_bytes() for path in files]
        status = git("status", "--short")
        with mock.patch.object(sys, "argv", ["mode_table.py", "publish"]), self.assertRaises(SystemExit) as error:
            mt.main()
        self.assertEqual(error.exception.code, 1)
        self.assertTrue(git("branch", "--list", "table/*"))
        self.assertFalse(git("--git-dir", remote, "branch", "--list", "table/*"))
        self.assertEqual([path.read_bytes() for path in files], before)
        self.assertEqual(git("status", "--short"), status)
        self.assertEqual(len(list((mt.LOCAL / "pending").glob("*.json"))), 1)

    def test_derived(self):
        keys = mt.offered()
        for way in mt.WAYS:
            for m in gale_tx.APPD_MODES | gale_tx.APPC_MODES | set(gale_tx.STANDARD):
                self.assertIn((mt.payload(m), way), keys)
            for m in gale_tx.HARRIS + gale_tx.DIGITAL_VOICE:
                self.assertNotIn((m, way), keys)
                self.assertNotIn((m, way), mt.read(mt.TABLE))
            for m in appa_tx.MODES:
                self.assertIn(("ARQ " + m, way), keys)
            for m in voice_leg.PROFILES:
                self.assertIn((m, way), keys)
        # Remote T1 returns the rows inside its masked summary.
        for mode, way in keys:
            if mode != mt.WIDE:
                self.assertEqual(agent_walk.mask_deep(mode), mode)
        with mock.patch.dict(appa_tx.MODES, {"999S": (999, 99)}):
            with self.assertRaisesRegex(ValueError, "999S"):
                mt.read(self.table)

    def test_missing_and_uncited(self):
        lines = self.table.read_text().splitlines()
        self.table.write_text("\n".join(lines[1:]))
        result = self.cli("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing mode", result.stderr)
        self.assertEqual(self.cli("sync").returncode, 0)
        self.table.write_text(self.table.read_text().replace("#131", ""))
        self.assertEqual(self.cli("check").returncode, 1)

    def fake(self):
        return mt.recording(str, table=self.table, directory=self.directory / "modes", env={})

    def test_local_rows_append_without_changing_table(self):
        paths = (self.table, self.table.with_suffix(".md"))
        before = [path.read_bytes() for path in paths]
        with mock.patch.dict("os.environ", GALE_NO_TABLE="1", GALE_ALE_COMMIT="a"*40):
            for ok in (True, False):
                with mt.recording(str, table=self.table, directory=self.directory / "modes"):
                    mt.record("75S", "self", ok, "decode", pair="modem loopback")
        self.assertEqual([path.read_bytes() for path in paths], before)
        rows = (self.directory / "modes" / "rows.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["result"] for line in rows], ["PASS", "FAIL"])

    @mock.patch.object(link_quality, "run_on", return_value={"ale": "a"*40, "core": "b"*40})
    def test_payload_and_seed(self, _):
        before = mt.read(self.table)
        steps = [{"mode": "75L", "ok": True}, {"mode": "75S", "ok": False, "error": "bad bytes"},
                 {"mode": "600S", "ok": False, "error": payload.NOT_RUN}]
        with self.fake():
            payload.report({"steps": steps}, 1, "log", *mt.PAIR, lambda _: None)
        rows = mt.read(self.table)
        key = ("75S", "A>B")
        self.assertEqual({k for k in rows if rows[k] != before[k]}, {key, ("75L", "A>B")})
        row = rows[key]
        self.assertEqual((row["result"], row["cause"]), ("FAIL", "bad bytes"))
        path, line = row["log"].rsplit(":", 1)
        self.assertEqual(json.loads((self.table.parent / path).read_text().splitlines()[int(line)-1]), row)
        seed = self.directory / "seed.json"
        new = dict(row, utc="2099-01-01T00:00:00Z", result="PASS", cause=None, log="seed.log:7")
        seed.write_text(json.dumps([new, row, dict(new, log="equal.log:1")]))
        self.assertEqual(self.cli("import", seed).returncode, 0)
        rows[key] = new
        self.assertEqual(mt.read(self.table), rows)
        seed.write_text(json.dumps([dict(new, greybeard_ale="main")]))
        self.assertEqual(self.cli("import", seed).returncode, 1)

    @mock.patch.object(link_quality, "run_on", return_value={"ale": "abcdeff", "core": "1234567"})
    def test_link_and_voice(self, _):
        miss = link_quality.line("har to gangleri", "no decode", "keyed")
        c = {"from": "har", "to": "gangleri", "direction": 1, "profile": "melpe-600"}
        with self.fake(), mock.patch.object(payload, "air_miss", return_value=miss):
            payload.report({"steps": [{"mode": "D1S", "ok": False}]}, 1, "log", "har", "gangleri", lambda _: None)
            voice_leg.report([c], {"cases": [dict(c, ok=True, ready_ms=1)]},
                             lambda _: (False, ["wrong speech"]), lambda _: None)
        rows = mt.read(self.table)
        self.assertEqual(rows["D1S BW3kHz", "B>A"]["result"], "LINK QUALITY")
        self.assertEqual(rows["melpe-600", "B>A"]["cause"], "wrong speech")
        self.assertNotIn(("600V", "B>A"), rows)

    @mock.patch.object(link_quality, "run_on", return_value={"ale": "abcdeff", "core": "1234567"})
    def test_only_newer_fake_run_replaces_the_direction(self, _):
        for second, ok, wip in [(1, True, False), (3, False, True), (2, True, True), (4, True, False)]:
            with self.fake(), mock.patch.object(mt, "utc", return_value=f"2026-12-13T00:00:0{second}Z"):
                payload.report({"steps": [{"mode": "75S", "ok": ok, "error": None if ok else "decode"}]},
                               int(not ok), "log", *mt.PAIR, lambda _: None)
            rows = mt.read(self.table)
            row = rows["75S", "A>B"]
            self.assertEqual(row["result"], "PASS")
            self.assertEqual("wip" in row, wip)
            if not ok:
                summary = Path(row["wip"]["log"].rsplit(":", 1)[0]).stem
                data = mt.read_summary(self.directory / "modes/pending" / (summary + ".json"))
                self.assertEqual(data["results"]["FAIL"], [["75S", "A>B"]])
            self.assertEqual(rows["75S", "B>A"]["result"], "NOT RUN")

    def station_versions(self, home):
        # The station script on a scratch HOME, with the deploy manifest path pointed inside it.
        script = link_quality.STATION_PY.replace("/var/lib/greybeard-ale/deploy-manifest.json",
                                                 str(home / "deploy.json"))
        return subprocess.run([sys.executable, "-I", "-", "versions"], input=script, text=True, capture_output=True,
                              env=dict(mt.os.environ, HOME=str(home)))

    def deploy_manifest(self, home):
        (home / "deploy.json").write_text(json.dumps({"checkouts": {
            "greybeard-ale": {"commit": "a"*40}, "phoenix_nest_mars": {"commit": "b"*40}}}))

    def installed_station(self):
        home = self.directory / "home"
        record = home / ".local/state/marscom-install/installed.record"
        index = home / ".local/share/marscom-install/src/mARScom"
        record.parent.mkdir(parents=True)
        index.mkdir(parents=True)
        pins = f"mARScom-station {'1'*40}\nmARScom-link {'2'*40}\n"
        (index / "station-pins.txt").write_text(pins)
        (index / "station-candidate.json").write_text(json.dumps({
            "station-pins.txt": hashlib.sha256(pins.encode()).hexdigest(),
            "commit": "c"*40, "core_commit": "d"*40}))
        record.write_text(f"pin mARScom-link {'2'*40}\nfile {'3'*64}  ~/x\nunit gale-rx.service enabled\n")
        return home, record, index

    def test_deployed_versions(self):
        self.deploy_manifest(self.directory)
        got = self.station_versions(self.directory)
        self.assertEqual(json.loads(got.stdout), {"ale": "a"*40, "core": "b"*40})

    def test_installed_versions(self):
        home = self.installed_station()[0]
        got = self.station_versions(home)
        self.assertEqual(json.loads(got.stdout), {"ale": "c"*40, "core": "d"*40})

    def test_installed_versions_ignore_a_leftover_manifest(self):
        home = self.installed_station()[0]
        self.deploy_manifest(home)
        got = self.station_versions(home)
        self.assertEqual(json.loads(got.stdout), {"ale": "c"*40, "core": "d"*40})

    def check_no_versions(self, home):
        self.deploy_manifest(home)  # never the fallback on an installed station
        got = self.station_versions(home)
        self.assertNotEqual(got.returncode, 0)
        self.assertEqual(got.stdout, "")
        self.assertIn("installed.record", got.stderr)

    def test_installed_record_disagrees_with_the_pins(self):
        home, record, _ = self.installed_station()
        record.write_text(f"pin mARScom-link {'9'*40}\n")
        self.check_no_versions(home)

    def test_installed_record_names_no_pin(self):
        home, record, _ = self.installed_station()
        record.write_text("unit gale-rx.service enabled\n")
        self.check_no_versions(home)

    def test_installed_pins_changed(self):
        home, _, index = self.installed_station()
        with (index / "station-pins.txt").open("a") as f:
            f.write(f"mARScom-web {'4'*40}\n")
        self.check_no_versions(home)

    def test_installed_without_receipt(self):
        home, _, index = self.installed_station()
        (index / "station-candidate.json").unlink()
        self.check_no_versions(home)

    def test_no_versions_is_a_harness_fault(self):
        with mock.patch.object(link_quality, "run_on", return_value=None):
            with self.assertRaisesRegex(ValueError, "missing commit.*installed.record"):
                with mt.recording(str, table=self.table, directory=self.directory / "modes"):
                    mt.record("75S", "a", True)

    @mock.patch.object(link_quality, "run_on", return_value={"ale": "abcdeff", "core": "1234567"})
    def test_t3_reverse_miss(self, _):
        with self.fake():
            mt.roundtrip([{"label": "leg 1: A sends to B", "result": "pass"},
                          {"label": "leg 2: A sends to B", "result": "pass"},
                          {"label": "leg 2: B inbox (LINK QUALITY, #190)", "result": "pass"}],
                         station=True, miss="no decode")
        rows = mt.read(self.table)
        self.assertEqual(rows["600S", "A>B"]["result"], "PASS")
        self.assertEqual(rows["600S", "B>A"]["result"], "LINK QUALITY")

    def test_aqc_cases_are_independent(self):
        a, b = mock.Mock(k="a"), mock.Mock(k="b")
        summary = {"phases": [], "first_failure": None}
        # Normal setup, baseline links and releases, then AQC fails at the call.
        case = agent_walk._AqcCase
        with (self.fake() as run, mock.patch.dict(sys.modules, rt_stand=mock.Mock()),
              mock.patch.object(case, "grant_ale", return_value=(True, "ok")),
              mock.patch.object(case, "radio", return_value={}),
              mock.patch.object(case, "addr", return_value="peer"),
              mock.patch.object(case, "call", side_effect=[("claim", "ok"), (None, "timeout")]),
              mock.patch.object(case, "links", side_effect=[[{"role": "caller"}], [{"role": "called"}]]),
              mock.patch.object(case, "status", return_value={}),
              mock.patch.object(case, "wait_for", return_value=True),
              mock.patch.object(case, "release", return_value="ok"),
              mock.patch.object(case, "rest_text", return_value="ok")):
            run.commit, run.core = "aaaaaaa", "bbbbbbb"
            agent_walk.run_aqc_case(summary, self.directory, mock.Mock(st=[a, b]), lambda _: None)
        rows = mt.read(self.table)
        self.assertEqual(rows["ale", "A>B"]["result"], "PASS")
        self.assertEqual(rows["aqc-ale", "A>B"]["result"], "FAIL")
        self.assertIn("timeout", rows["aqc-ale", "A>B"]["cause"])

    def test_aqc_reverse_checks_resource(self):
        self.check_aqc_reverse(1, "PASS")

    def test_aqc_reverse_rejects_mismatch(self):
        self.check_aqc_reverse(2, "FAIL")

    def check_aqc_reverse(self, reverse_resource, expected):
        a, b = mock.Mock(k="a"), mock.Mock(k="b")
        summary = {"phases": [], "first_failure": None}
        links = [[{"role": role, "aqc_resource": resource}]
                 for pair in ((None, None), (1, 1), (1, reverse_resource))
                 for role, resource in zip(("caller", "called"), pair)]
        case = agent_walk._AqcCase
        with (self.fake() as run, mock.patch.dict(sys.modules, rt_stand=mock.Mock()),
              mock.patch.object(case, "grant_ale", return_value=(True, "ok")) as grant,
              mock.patch.object(case, "radio", return_value={}),
              mock.patch.object(case, "addr", side_effect=id),
              mock.patch.object(case, "call", return_value=("claim", "ok")) as call,
              mock.patch.object(case, "links", side_effect=links),
              mock.patch.object(case, "status", return_value={}),
              mock.patch.object(case, "wait_for", return_value=True),
              mock.patch.object(case, "release", return_value="ok"),
              mock.patch.object(case, "rest_text", return_value="ok")):
            run.commit, run.core = "aaaaaaa", "bbbbbbb"
            agent_walk.run_aqc_case(summary, self.directory, mock.Mock(st=[a, b]), lambda _: None)
        self.assertEqual(grant.call_args_list, [mock.call(b), mock.call(a)])
        self.assertEqual(call.call_args_list, [mock.call(a, id(b))] * 2 + [mock.call(b, id(a))])
        rows = mt.read(self.table)
        self.assertEqual(rows["aqc-ale", "A>B"]["result"], "PASS")
        self.assertEqual(rows["aqc-ale", "B>A"]["result"], expected)

    def test_t1(self):
        with self.fake() as run:
            run.commit, run.core = "aaaaaaa", "bbbbbbb"
            mt.phase("ale_follow_on", "b", [{"result": "fail", "label": "move", "evidence": ["timeout"]}])
            mt.phase("aqc-ale", "a", [{"result": "pass"}])
            report = self.directory / "report.json"
            report.write_text(json.dumps({"suites": [{"specs": [{"tests": [{"results": [
                {"steps": [{"title": "75S"}, {"title": "4800S"},
                           {"title": "75L", "error": {"message": "decode"}}]}]}]}]}]}))
            mt.compose_report(report)
        rows = mt.read(self.table)
        self.assertEqual(rows["ale_follow_on", "B>A"]["cause"], "move: timeout")
        self.assertEqual(rows["aqc-ale", "A>B"]["result"], "PASS")
        self.assertEqual(rows["75L", "self"]["result"], "FAIL")
        self.assertEqual(rows["75S", "self"]["result"], "PASS")
        self.assertEqual(rows["4800S", "self"]["result"], "PASS")
        self.assertEqual(rows["4800S", "A>B"]["result"], "NOT RUN")


if __name__ == "__main__":
    unittest.main()
