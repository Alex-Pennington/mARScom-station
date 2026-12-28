#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The records and the proof of scripts/install.sh --fresh (scripts/fresh_records.py), on invented files."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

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

    def test_a_published_table_that_got_its_module_is_held(self):
        old = '{\n  "messages": {\n    "encryption": false,\n    "acks": "none"\n  }\n}\n'
        named = old.replace('false,\n', 'false,\n    "module": "ars",\n')
        repo = self.path("repo")
        row = f"{hashlib.sha256(old.encode()).hexdigest()} amateur.json ars\n"
        write(os.path.join(repo, "plans", "services-before-module.txt"), "# comment\n" + row)
        table = self.path("etc/services/amateur.json")
        with mock.patch.object(fr.station_values, "REPO", repo):
            for noted, values in ((old, "other\n"), ("other\n", old)):  # the noted table, or the station's
                write(table, noted)
                write(os.path.join(self.values, "services/amateur.json"), values)
                self.assertEqual(quiet(fr.take, self.home, self.note)[0], 0)
                write(table, named)
                rc, out = self.compare()
                self.assertEqual(rc, 0, out)
                for other in (named.replace("ars", "mars"), named.replace("none", "some")):
                    write(table, other)
                    self.assertEqual(self.compare()[0], 1, other)

    def test_a_killed_runs_note_still_counts(self):
        os.unlink(self.marked)
        quiet(fr.take, self.home, self.note)
        self.assertEqual(self.compare()[0], 1)


class Recordings(Base):
    """A recording is held by its name, size and time of change; its content is never opened."""
    OLD = 10**9  # seconds of the epoch: long before any note

    def setUp(self):
        super().setUp()
        self.recs = [self.path(p) for p in ("store/a/x.flac", "store/a/wwv.CS16",
                                            "home/.local/share/marscom-install/captures/c.wav",
                                            "home/greybeard-ale/local/d.flac")]
        for p in self.recs:
            self.put(p, "SQLite format 3\0 samples", self.OLD)
        self.live = self.put(self.path("store/a/live.flac"), "first", time.time() - 10)
        self.side = self.put(self.path("store/a/x.json"), "record\n", self.OLD)
        self.note = self.path("baseline")
        self.assertEqual(self.unopened(fr.take, self.home, self.note)[0], 0)

    def put(self, path, text, mtime):
        write(path, text)
        os.utime(path, (mtime, mtime))
        return path

    def unopened(self, *args):
        """quiet(*args), and no recording was opened."""
        real, opened = open, []

        def counting(file, *a, **k):
            opened.append(str(file))
            return real(file, *a, **k)

        with mock.patch("builtins.open", counting):
            out = quiet(*args)
        self.assertEqual([p for p in opened if fr.is_recording(p)], [])
        self.assertIn(self.note if args[0] is fr.compare else self.side, opened)  # the counter does count
        return out

    def compare(self):
        return self.unopened(fr.compare, self.home, self.note, self.path("values"))

    def breach(self, kind, word):
        rc, out = self.compare()
        self.assertEqual(rc, 1, out)
        self.assertEqual(out.splitlines()[0], f"RECORDS BREACH: {kind}: 1 file(s) {word}")

    def test_the_note_holds_no_hash(self):
        note = json.loads(read(self.note))
        for p in self.recs + [self.live]:
            kind = "store" if p.startswith(fr.STORE) else "recordings"
            self.assertIsNone(note[kind][p][1])
            self.assertEqual(note[kind][p][3], p == self.live)
        self.assertEqual(len(note["store"][self.side][1]), 64)
        rc, out = self.compare()
        self.assertEqual(rc, 0, out)

    def test_lost_shorter_touched_or_grown_long_after(self):
        for p in self.recs:
            kind = "store" if p.startswith(fr.STORE) else "recordings"
            data = read(p).decode()
            for text, mtime, word in ((data[:-1], self.OLD, "shrank"), (data, self.OLD + 1, "changed time"),
                                      (data + "more", self.OLD + 9, "grew"), (data + "more", self.OLD, "grew")):
                self.put(p, text, mtime)
                self.breach(kind, word)
            os.unlink(p)
            self.breach(kind, "gone")
            self.put(p, data, self.OLD)
        rc, out = self.compare()
        self.assertEqual(rc, 0, out)

    def test_a_recording_being_written_may_grow(self):
        for text in ("first", "first and more"):  # closed: the header alone, or more sound
            self.put(self.live, text, time.time())
            rc, out = self.compare()
            self.assertEqual(rc, 0, out)
        self.put(self.live, "fir", time.time())
        self.breach("store", "shrank")
        os.unlink(self.live)
        self.breach("store", "gone")

    def test_a_json_file_beside_it_is_still_hashed(self):
        self.put(self.side, "RECORD\n", self.OLD)
        self.breach("store", "rewritten")

    def test_a_note_of_an_older_version(self):
        note = {"store": {p: fr.entry(p) for p in (self.recs[0], self.live, self.side)}}
        write(self.note, json.dumps(note))
        self.put(self.live, "first and more", time.time())
        rc, out = self.compare()
        self.assertEqual(rc, 0, out)
        self.put(self.recs[0], "SQLite format 3\0 samples and more", self.OLD + 1)
        self.breach("store", "grew")
        # A killed run's note: take keeps its entries, and what it knew of the recording that was being written.
        self.assertEqual(self.unopened(fr.take, self.home, self.note)[0], 0)
        kept = json.loads(read(self.note))["store"]
        self.assertEqual([kept[p][1::2] for p in (self.recs[0], self.live)], [[None, False], [None, True]])
        self.breach("store", "grew")


class LiveDatabase(Base):
    """An SQLite database of the store is held by its rows."""
    SCHEMA = """
        CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE words (unix REAL, word TEXT, world TEXT);
        CREATE TABLE transmissions (id INTEGER PRIMARY KEY, caller TEXT, world TEXT);
        CREATE TABLE lqa_reports (tx INT, sender TEXT, world TEXT);
        INSERT INTO meta VALUES ('offset', '1'), ('offset:w', '2'), ('inode:w', '3'), ('days_done', 'w'),
                                ('other', 'kept');
        INSERT INTO words VALUES (1.0, 'twice', NULL), (1.0, 'twice', NULL), (2.0, 'tagged', 'svc');
        INSERT INTO transmissions VALUES (1, 'a', NULL);
        INSERT INTO lqa_reports VALUES (1, 'a', 'svc');
    """

    def make(self, name="lqa.sqlite", pragma=""):
        self.db = self.path(f"store/s/lqa/{name}")
        os.makedirs(os.path.dirname(self.db), exist_ok=True)
        self.run_sql(pragma + self.SCHEMA)
        self.note = self.path("baseline")
        if os.path.exists(self.note):
            os.unlink(self.note)  # a note that is there counts too (a killed run)

    def run_sql(self, script):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.executescript(script)
            db.commit()

    def take(self):
        rc, out = quiet(fr.take, self.home, self.note)
        self.assertEqual(rc, 0, out)

    def compare(self):
        return quiet(fr.compare, self.home, self.note, self.path("values"))

    def held(self):
        rc, out = self.compare()
        self.assertEqual(rc, 0, out)

    def breach(self, word):
        rc, out = self.compare()
        self.assertEqual(rc, 1, word)
        self.assertEqual(out.splitlines()[0], f"RECORDS BREACH: store: 1 file(s) {word}")

    def beside(self):
        return sorted(os.listdir(os.path.dirname(self.db)))

    def restored(self, change, word=None):
        data = read(self.db)
        change()
        self.breach(word) if word else self.held()
        with open(self.db, "wb") as f:
            f.write(data)

    def test_a_growing_database_is_held(self):
        for name, pragma in (("lqa.sqlite", ""), ("other.db", "PRAGMA page_size = 1024;"),
                             ("wal.db", "PRAGMA journal_mode = WAL;")):
            self.make(name, pragma)
            self.take()
            self.run_sql("INSERT INTO words VALUES (3.0, 'new', NULL); CREATE TABLE more (x);"
                         "ALTER TABLE transmissions ADD COLUMN message TEXT;")
            self.held()
            self.assertEqual(self.beside(), [name])
            os.unlink(self.db)

    def test_each_loss_has_its_word(self):
        self.make()
        self.take()
        for sql, word in (("DELETE FROM words WHERE word = 'tagged'", "lost a row"),
                          ("DELETE FROM words WHERE rowid = 1", "lost a row"),  # one of two identical rows
                          ("UPDATE words SET word = 'other' WHERE rowid = 3", "lost a row"),
                          ("DROP TABLE lqa_reports", "lost a table"),
                          ("ALTER TABLE lqa_reports DROP COLUMN sender", "lost a column")):
            self.restored(lambda: self.run_sql(sql), word)
        self.held()

    def test_a_damaged_truncated_or_replaced_file(self):
        self.make()
        self.run_sql("CREATE TABLE big (x); WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n "
                     "WHERE i < 2000) INSERT INTO big SELECT printf('row %d', i) FROM n;")
        self.take()
        size = os.path.getsize(self.db)

        def overwrite(at, data):
            with open(self.db, "r+b") as f:
                f.seek(at)
                f.write(data)

        def cut(n):
            os.truncate(self.db, n)

        def other():
            os.unlink(self.db)
            self.run_sql(self.SCHEMA)

        self.restored(lambda: overwrite(size - 4096, b"\xff" * 4096), "damaged")
        self.restored(lambda: cut(size // 2), "damaged")
        self.restored(lambda: cut(8), "not a database")
        self.restored(lambda: write(self.db, "text in its place\n" * 1000), "not a database")
        self.restored(other, "lost a table")
        os.unlink(self.db)
        self.breach("gone")

    def test_the_lqa_exception_and_nothing_beyond_it(self):
        self.make()
        self.take()
        self.restored(lambda: self.run_sql(
            "INSERT OR REPLACE INTO meta VALUES ('offset', '9'), ('offset:w', '9'), ('inode:w', '9'),"
            "('days_done', 'z'); UPDATE words SET world = 'svc' WHERE world IS NULL;"
            "UPDATE transmissions SET world = 'svc'"))
        for sql in ("UPDATE meta SET v = 'changed' WHERE k = 'other'",
                    "DELETE FROM meta WHERE k = 'offset'",
                    "UPDATE meta SET k = 'offset:x' WHERE k = 'offset:w'",
                    "UPDATE words SET world = 'else' WHERE word = 'tagged'",
                    "UPDATE words SET world = NULL WHERE word = 'tagged'",
                    "UPDATE lqa_reports SET world = 'else'",
                    "UPDATE words SET world = 'svc', word = 'other' WHERE rowid = 1",
                    "DELETE FROM words WHERE rowid = 1; UPDATE words SET world = 'svc'"):
            self.restored(lambda: self.run_sql(sql), "lost a row")

    def test_another_database_has_no_exception(self):
        self.make("other.sqlite")
        self.take()
        for sql in ("UPDATE meta SET v = '9' WHERE k = 'offset'", "UPDATE words SET world = 'svc'"):
            self.restored(lambda: self.run_sql(sql), "lost a row")

    def test_an_open_writer_is_not_disturbed(self):
        for name, pragma in (("lqa.sqlite", ""), ("wal.db", "PRAGMA journal_mode = WAL;")):
            self.make(name, pragma)
            with contextlib.closing(sqlite3.connect(self.db, timeout=0)) as writer:
                writer.execute("INSERT INTO words VALUES (3.0, 'committed', NULL)")
                writer.commit()
                writer.execute("INSERT INTO words VALUES (4.0, 'open', NULL)")  # a transaction stays open
                before = self.beside()
                self.take()
                self.assertEqual(self.beside(), before)
                writer.commit()
                writer.execute("INSERT INTO words VALUES (5.0, 'later', NULL)")
                self.held()
                writer.commit()
                writer.execute("DELETE FROM words WHERE word = 'committed'")
                writer.commit()
                self.breach("lost a row")
                with contextlib.closing(sqlite3.connect(self.db)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            os.unlink(self.db)

    def test_a_database_that_cannot_be_read_fails_the_take(self):
        self.make()
        os.truncate(self.db, 100)
        note = self.path("baseline")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fr.main(["take", self.home, note]), 1)
        self.assertIn("the take step of --fresh failed", out.getvalue())
        self.assertFalse(os.path.exists(note))

    def test_a_plain_file_keeps_the_old_rule(self):
        path = write(self.path("store/plain.sqlite"), "record\n")
        side = write(self.path("store/plain.sqlite-journal"), "record\n")
        self.note = self.path("baseline")
        self.take()
        write(path, "record\nmore\n")
        self.held()
        write(path, "RECORD\n")
        self.breach("rewritten")
        write(path, "record\n")
        os.unlink(side)
        self.breach("gone")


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
