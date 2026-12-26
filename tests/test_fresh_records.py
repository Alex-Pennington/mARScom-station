#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The records and the proof of scripts/install.sh --fresh (scripts/fresh_records.py), on invented files."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import fresh_records as fr  # noqa: E402


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def read(path):
    with open(path, "rb") as f:
        return f.read()


def quiet(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(*args)
    return rc, out.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.top = tempfile.mkdtemp(prefix="fresh-records-", dir=os.environ.get("TMPDIR", HERE))
        self.addCleanup(shutil.rmtree, self.top)
        self.home = os.path.join(self.top, "home")
        old = fr.STORE, fr.ETC, fr.KEY_STATE
        self.addCleanup(lambda: (setattr(fr, "STORE", old[0]), setattr(fr, "ETC", old[1]),
                                 setattr(fr, "KEY_STATE", old[2])))
        fr.STORE, fr.ETC, fr.KEY_STATE = (os.path.join(self.top, n) for n in ("store", "etc", "key"))

    def path(self, rel):
        return os.path.join(self.top, rel)


class Records(Base):
    def setUp(self):
        super().setUp()
        self.marked = write(self.path("store/a/marked"), "record\n")
        self.table = write(self.path("etc/channels/x.json"), "old\n")
        self.conf = write(self.path("home/.config/phoenix-nest-mars/appliance.conf"), "# mine\nlink = controller\n")
        self.marker = write(self.path("key/DUMMY_LOAD_CONFIRMED"), "yes\n")
        self.values = self.path("values")
        write(os.path.join(self.values, "channels/x.json"), "from the station\n")
        self.note = self.path("baseline")
        self.assertEqual(quiet(fr.take, self.home, self.note)[0], 0)

    def compare(self):
        return quiet(fr.compare, self.home, self.note, self.values)

    def test_unchanged_grown_and_from_the_station_files_are_held(self):
        with open(self.marked, "a", encoding="utf-8") as f:
            f.write("more\n")
        write(self.table, "from the station\n")
        write(self.conf, "link = controller\nhealth-file = x\n# mine\n")
        rc, out = self.compare()
        self.assertEqual(rc, 0, out)

    def test_each_kind_of_loss_is_a_breach(self):
        for change, kind in ((lambda: os.unlink(self.marked), "store: 1 file(s) gone"),
                             (lambda: write(self.marked, "RECORD\n"), "store: 1 file(s) rewritten"),
                             (lambda: write(self.marked, "r"), "store: 1 file(s) shrank"),
                             (lambda: write(self.table, "other\n"), "tables: 1 file(s) rewritten"),
                             (lambda: write(self.conf, "link = controller\n"), "settings: 1 file(s) lost a line"),
                             (lambda: write(self.marker, "other\n"), "gale-key: 1 file(s) rewritten")):
            before = {p: read(p) for p in (self.marked, self.table, self.conf, self.marker)}
            change()
            rc, out = self.compare()
            self.assertEqual(rc, 1, kind)
            self.assertIn(f"RECORDS BREACH: {kind}", out)
            self.assertNotIn("marked", out)  # names go to the file, never to the screen
            for p, data in before.items():
                with open(p, "wb") as f:
                    f.write(data)
            os.utime(self.marker, ns=(0, json.loads(read(self.note))["gale-key"][self.marker][2]))

    def test_a_killed_runs_note_still_counts(self):
        os.unlink(self.marked)
        quiet(fr.take, self.home, self.note)
        self.assertEqual(self.compare()[0], 1)


class Database(Base):
    def test_copied_verified_moved_and_never_deleted(self):
        db = self.path("share/db")
        write(os.path.join(db, "TEST.db"), "data")
        self.assertEqual(quiet(fr.aside, db, "20260101T000000Z", self.path("none"))[0], 0)
        bk = self.path("share/core-backups/20260101T000000Z-fresh")
        for n in ("db-dir", "db-dir.copy"):
            with open(os.path.join(bk, n, "TEST.db"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "data")
        self.assertEqual(os.listdir(db), [])

    def test_an_empty_database_is_left(self):
        db = self.path("share/db")
        os.makedirs(db)
        self.assertEqual(quiet(fr.aside, db, "20260101T000000Z", self.path("none"))[0], 0)
        self.assertFalse(os.path.exists(self.path("share/core-backups")))


class DatabaseFolder(Base):
    def test_read_as_the_core_reads_it(self):
        conf = os.path.join(self.home, ".config/phoenix-nest-mars/appliance.conf")
        default = os.path.join(self.home, ".local/share/phoenix-nest-mars")
        self.assertEqual(fr.db_dir(self.home), default)
        for line, want in (("db-dir = ~/.local/share/phoenix-nest-mars", default),
                           ('db-dir = "~/a folder"  # mine', os.path.join(self.home, "a folder")),
                           ("db-dir = /srv/db", "/srv/db"), ("db-dir = data", os.path.join(self.home, "data")),
                           ("db-dir =", default)):
            write(conf, line + "\n")
            self.assertEqual(fr.db_dir(self.home), want, line)


class ValueState(Base):
    def test_what_the_new_run_does_not_set_is_kept(self):
        path = write(self.path("values.json"), json.dumps({"table": 1, "core": 2}))
        fr.state_aside(self.top)
        self.assertFalse(os.path.exists(path))
        write(path, json.dumps({"core": 3}))
        fr.state_merge(self.top)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"table": 1, "core": 3})


class Programs(Base):
    DOC = os.path.join(HERE, "..", "docs", "install-programs.md")

    def test_the_list_of_the_document_is_known(self):
        names = fr.listed_programs(self.DOC)
        places = fr.program_places("/h", "/s", "/st", False)
        self.assertEqual([n for n in names if n not in places], [])
        for n in ("appliance-core", "appliance-cli", "web screen", "ale3g-decode", "ale-scan", "m110a_tx_file"):
            self.assertIn(n, names)
        for n in ("rsp2-record", "gale_melpe_stream"):
            self.assertNotIn(n, names)

    def test_the_melpe_library_is_proven_only_with_its_source(self):
        for path, _ in fr.program_places(self.home, self.path("src"), self.top, False).values():
            folder = path.endswith(("/web", "/station"))
            write(os.path.join(path, "f") if folder else path, "x")
        args = (self.DOC, str(time.time() - 60), self.home, self.path("src"), self.top, self.path("record"), "0")
        rc, out = quiet(fr.programs, *args)
        self.assertEqual(rc, 0, out)
        self.assertIn("NOT BUILT by this run: gale_melpe_stream", out)
        rc, out = quiet(fr.programs, *args, "1")
        self.assertEqual(rc, 1)
        self.assertIn("gale_melpe_stream: missing", out)
        library = fr.program_places(self.home, self.path("src"), self.top, False, True)["gale_melpe_stream"][0]
        write(library, "x")
        rc, out = quiet(fr.programs, *args, "1")
        self.assertEqual(rc, 0, out)
        os.utime(library, (0, 0))
        rc, out = quiet(fr.programs, *args, "1")
        self.assertIn("gale_melpe_stream: older than this run's start", out)

    def test_a_missing_or_old_program_fails(self):
        places = fr.program_places(self.home, self.path("src"), self.top, False)
        for path, _ in places.values():
            folder = path.endswith(("/web", "/station"))
            write(os.path.join(path, "f") if folder else path, "x")
        record = self.path("record")
        args = (self.DOC, str(time.time() - 60), self.home, self.path("src"), self.top, record, "0")
        rc, out = quiet(fr.programs, *args)
        self.assertEqual(rc, 0, out)
        with open(record, encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), len(places) + 1)
        os.utime(places["ale-link"][0], (0, 0))
        os.unlink(places["ale-scan"][0])
        rc, out = quiet(fr.programs, *args)
        self.assertEqual(rc, 1)
        self.assertIn("ale-link: older than this run's start", out)
        self.assertIn("ale-scan: missing", out)


if __name__ == "__main__":
    unittest.main()
