#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/migrate_munin_records.sh and tools/merge_records.py: munin's words, LQA database
and captures, and uror's word logs of the same days, copied onto Gangleri's store, each once,
checked; munin's copies kept unless --delete-source.

munin, Gangleri and uror's share are directories here: stub ssh and scp map "HOST:PATH" and
"ssh HOST CMD" onto them (HOME set to the host's directory), a stub smbclient serves
//SERVER/SHARE from FAKE/smb/SERVER/SHARE, and stub systemctl and mountpoint answer from
files. No host is reached. Every word is synthetic.

  python3 -I tests/test_migrate_munin.py      (scratch under $TMPDIR, or the repo's .tmp)
"""
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
DAY1, DAY2 = 1795564800, 1795651200   # 2026-11-25 and 2026-11-26 00:00 UTC
D22, D23 = DAY1 - 3 * 86400, DAY1 - 2 * 86400   # 2026-11-22 and 2026-11-23
OLD = 1699920000   # 2023-11-14 00:00 UTC
URDIR = "greybeard-ale/gangleri/words"

SSH = """#!/bin/bash
# ssh [-o X]... HOST CMD...: run CMD with HOME at $FAKE/HOST
while [ "$1" = -o ]; do shift 2; done
h=$1; shift
export HOME=$FAKE/$h PATH=$FAKE/bin-$h:$PATH
cd "$HOME" && exec bash -c "$*"
"""
SCP = """#!/bin/bash
# scp [-q] [-o X]... SRC DST, one of them HOST:PATH (PATH relative to that host's home).
# FAKE_SCP_GONE=NAME: a source named NAME has gone (scp fails, as for a file removed).
while [ "${1#-}" != "$1" ]; do [ "$1" = -o ] && shift; shift; done
[ -n "${FAKE_SCP_GONE:-}" ] && [ "$(basename "$1")" = "$FAKE_SCP_GONE" ] && { echo "scp: no such file" >&2; exit 1; }
map() { case $1 in *:*) h=${1%%:*}; p=${1#*:}; case $p in /*) echo "$p" ;; *) echo "$FAKE/$h/$p" ;; esac ;; *) echo "$1" ;; esac; }
exec cp "$(map "$1")" "$(map "$2")"
"""
# smbclient //SERVER/SHARE -A CRED -c 'cd "DIR"; ls' or -c 'cd "DIR"; get "NAME" "LOCAL"'.
# FAKE_SMB_GROW=1: the file grows after each get (a log still being written).
SMBCLIENT = r"""#!PYTHON
import os, shlex, shutil, sys
a = sys.argv[1:]
root = os.path.join(os.environ["FAKE"], "smb", *a[0].lstrip("/").split("/"))
cwd = root
for cmd in a[a.index("-c") + 1].split(";"):
    w = shlex.split(cmd)
    if not w:
        continue
    if w[0] == "cd":
        cwd = os.path.join(root, w[1])
        if not os.path.isdir(cwd):
            print("cd: NT_STATUS_OBJECT_NAME_NOT_FOUND")
            sys.exit(1)
    elif w[0] == "ls":
        print("  .                                   D        0  Wed Nov 25 00:10:02 2026")
        for n in sorted(os.listdir(cwd)):
            print("  %-35s %5s %8d  Wed Nov 25 00:10:02 2026" % (n, "A", os.path.getsize(os.path.join(cwd, n))))
        print("")
        print("\t\t7744514048 blocks of size 1024. 1 blocks available")
    elif w[0] == "get":
        shutil.copyfile(os.path.join(cwd, w[1]), w[2])
        if os.environ.get("FAKE_SMB_GROW"):
            with open(os.path.join(cwd, w[1]), "a") as f:
                f.write("x\n")
""".replace("PYTHON", sys.executable)


def word(t, w="AAAAAA", khz=7000.0):
    return json.dumps({"unix": t, "khz": khz, "word": w, "type": "TO", "chars": "ABC", "fec": 0, "votes": 3,
                       "sinad": 10.0, "engine": "remote"}, separators=(",", ":"))


def old_word(t, w="TEST00"):
    """The old 13-key format of munin's first lines (2023 test data)."""
    return json.dumps({"unix": t, "khz": 7000.0, "word": w, "type": "TO", "chars": "ABC", "fec": 0, "votes": 3,
                       "sinad": 10.0, "clock": "x", "offset_hz": 0.0, "window": 1, "engine": "old", "tx": 0},
                      separators=(",", ":"))


def write_exec(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


def sha(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class Migrate(unittest.TestCase):
    def setUp(self):
        os.makedirs(TMP, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="migrate_munin.", dir=TMP)
        self.fake = os.path.join(self.d, "hosts")
        self.munin = os.path.join(self.fake, "worker.example.invalid")
        self.gang = os.path.join(self.fake, "gangleri")
        self.mlocal = os.path.join(self.munin, "greybeard-ale", "local")
        self.root = os.path.join(self.d, "srv-store")
        self.g = os.path.join(self.root, "greybeard-ale", "gangleri")
        self.uror = os.path.join(self.fake, "smb", "uror.test", "uror", URDIR)
        os.makedirs(os.path.join(self.mlocal, "captures"))
        os.makedirs(os.path.join(self.munin, ".config", "systemd", "user"))
        os.makedirs(os.path.join(self.g, "words"))
        os.makedirs(self.uror)
        shutil.copytree(os.path.join(REPO, "tools"), os.path.join(self.gang, "greybeard-ale", "tools"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.bin = os.path.join(self.d, "bin")
        for b in (self.bin, os.path.join(self.fake, "bin-worker.example.invalid"), os.path.join(self.fake, "bin-gangleri")):
            os.makedirs(b, exist_ok=True)
        write_exec(os.path.join(self.bin, "ssh"), SSH)
        write_exec(os.path.join(self.bin, "scp"), SCP)
        write_exec(os.path.join(self.bin, "smbclient"), SMBCLIENT)
        for h in ("worker.example.invalid", "gangleri"):
            write_exec(os.path.join(self.fake, "bin-" + h, "systemctl"),
                       '#!/bin/sh\n[ "$2" = is-active ] && { cat "$HOME/.active-$3" 2>/dev/null || echo inactive; }\n'
                       '[ "$2" = is-enabled ] && { cat "$HOME/.enabled-$3" 2>/dev/null || echo disabled; }\n'
                       'echo "$*" >> "$HOME/.systemctl.calls"\nexit 0\n')
        write_exec(os.path.join(self.fake, "bin-gangleri", "mountpoint"),
                   '#!/bin/sh\n[ -f "$HOME/.mounted" ]\n')
        open(os.path.join(self.gang, ".mounted"), "w").close()
        # munin's engine is stopped and disabled, its unit file as it was: still naming words.jsonl.
        with open(os.path.join(self.munin, ".config", "systemd", "user", "ale-engine.service"), "w") as f:
            f.write("ExecStart=... >> words.jsonl\n")
        # munin: words over two days, one also in the station's log; an LQA database from them;
        # two captures. Gangleri: day 1's file holds one of munin's lines and one of its own.
        self.mwords = [word(DAY1 + 100), word(DAY1 + 200, "BBBBBB"), word(DAY2 + 50, "CCCCCC"), "not json"]
        with open(os.path.join(self.mlocal, "words.jsonl"), "w") as f:
            f.write("\n".join(self.mwords) + "\n")
        self.lqa_from(os.path.join(self.mlocal, "words.jsonl"), os.path.join(self.mlocal, "lqa.sqlite"))
        for n, data in (("a_7000.0kHz.wav", os.urandom(20000)), ("a_7000.0kHz.json", b"{}")):
            with open(os.path.join(self.mlocal, "captures", n), "wb") as f:
                f.write(data)
        self.caps = {n: sha(os.path.join(self.mlocal, "captures", n)) for n in os.listdir(os.path.join(self.mlocal, "captures"))}
        with open(os.path.join(self.g, "words", "words-20261125.jsonl"), "w") as f:
            f.write(word(DAY1 + 100) + "\n" + word(DAY1 + 150, "ZZZZZZ") + "\n")
        os.makedirs(os.path.join(self.g, "lqa"))
        self.lqa_from(os.path.join(self.g, "words", "words-20261125.jsonl"), os.path.join(self.g, "lqa", "lqa.sqlite"))

    def lqa_from(self, words, db):
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "lqa_db.py"), "--db", db, "--words", words],
                       check=True, capture_output=True)

    def run_it(self, *extra, **envx):
        env = dict(os.environ, FAKE=self.fake, PATH=self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
                   **envx)
        return subprocess.run(["bash", os.path.join(EXAMPLE, "scripts", "migrate_munin_records.sh"), "--munin", "worker.example.invalid", "--store", self.g,
                               "--scratch", os.path.join(self.d, "scratch"), *extra],
                              env=env, capture_output=True, text=True, timeout=120)

    def merge(self, stage, *extra):
        return subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "merge_records.py"), "--staging", stage,
                               "--store", self.g, "--today", "20261201", "--lock", os.path.join(self.d, "words.lock"),
                               *extra], capture_output=True, text=True, timeout=600)

    def lines(self, day):
        with open(os.path.join(self.g, "words", f"words-{day}.jsonl")) as f:
            return f.read().splitlines()

    def munin_state(self):
        out = {}
        for dp, _, fs in os.walk(self.mlocal):
            for n in fs:
                p = os.path.join(dp, n)
                out[os.path.relpath(p, self.mlocal)] = sha(p)
        return out

    def store_state(self):
        """sha256 of every file on the store but the LQA database and the captures' .dupmap
        (its entries carry their time), which count by their rows."""
        out = {}
        for dp, _, fs in os.walk(self.g):
            for n in fs:
                p = os.path.join(dp, n)
                rel = os.path.relpath(p, self.g)
                if not rel.startswith("lqa/") and n != ".dupmap":
                    out[rel] = sha(p)
        db = sqlite3.connect(os.path.join(self.g, "lqa", "lqa.sqlite"))
        for t in ("words", "transmissions", "lqa_reports"):
            out["lqa:" + t] = db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return out

    def summary(self, out):
        """{kind: line} of the "summary: KIND: ..." lines."""
        return {l.split(":")[1].strip(): l for l in out.splitlines() if l.startswith("summary:")}

    def also(self):
        return ("--also-words", "//uror.test/uror/" + URDIR, "words-2026112[1-5].jsonl",
                "--smb-cred", os.path.join(self.d, "cred"))

    def uror_days(self):
        """munin and uror as the audit found them, in small: 11-22 munin has 3 lines uror lacks;
        11-23 uror has 38 lines (00:03 to 14:05) munin lacks; 11-25 the same in both. Union:
        5 + 3 + 4 + 38 + munin's 4 = 54 lines."""
        shared22 = [word(D22 + 10 * i, "S22%03d" % i) for i in range(5)]
        munin22 = [word(D22 + 1000 + i, "M22%03d" % i) for i in range(3)]
        shared23 = [word(D23 + 60000 + 10 * i, "S23%03d" % i) for i in range(4)]
        uror23 = [word(D23 + 200 + 1300 * i, "U23%03d" % i) for i in range(38)]
        with open(os.path.join(self.mlocal, "words.jsonl"), "w") as f:
            f.write("\n".join(shared22 + munin22 + shared23 + self.mwords) + "\n")
        with open(os.path.join(self.uror, "words-20261122.jsonl"), "w") as f:
            f.write("\n".join(shared22) + "\n")
        with open(os.path.join(self.uror, "words-20261123.jsonl"), "w") as f:
            f.write("\n".join(uror23 + shared23) + "\n")
        with open(os.path.join(self.uror, "words-20261125.jsonl"), "w") as f:
            f.write("\n".join(self.mwords[:2]) + "\n")
        with open(os.path.join(self.uror, "words-20261120.jsonl"), "w") as f:   # outside the glob
            f.write(word(D22 - 2 * 86400, "OUT000") + "\n")
        return shared22, munin22, shared23, uror23

    # Copy only.

    def test_copies_everything_once_and_keeps_munin(self):
        before = self.munin_state()
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.rstrip().splitlines()[-1].startswith("migrate: OK"), r.stdout)
        self.assertEqual(self.lines("20261125"), [word(DAY1 + 100), word(DAY1 + 150, "ZZZZZZ"), word(DAY1 + 200, "BBBBBB")])
        # A line with no time goes with the line before it.
        self.assertEqual(self.lines("20261126"), [word(DAY2 + 50, "CCCCCC"), "not json"])
        db = sqlite3.connect(os.path.join(self.g, "lqa", "lqa.sqlite"))
        self.assertEqual({r[0] for r in db.execute("SELECT word FROM words")}, {"AAAAAA", "BBBBBB", "CCCCCC", "ZZZZZZ"})
        starts = [r[0] for r in db.execute("SELECT start FROM transmissions")]
        self.assertEqual(len(starts), len(set(starts)))
        got = {n: sha(os.path.join(self.g, "captures", n)) for n in os.listdir(os.path.join(self.g, "captures"))
               if not n.startswith(".")}
        self.assertEqual(got, self.caps)
        # --keep-source is the default: every file of munin's is there, unchanged.
        self.assertEqual(self.munin_state(), before)
        self.assertIn("munin's copies kept", r.stderr)
        self.assertEqual([n for n in os.listdir(self.g) if n.startswith("migrate-munin")], [])
        self.assertFalse(os.path.exists(os.path.join(self.d, "scratch")))
        # munin/captures on the store is not this script's.
        self.assertFalse(os.path.exists(os.path.join(self.root, "greybeard-ale", "munin")))

    def test_keep_source_explicit(self):
        before = self.munin_state()
        r = self.run_it("--keep-source")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.munin_state(), before)

    def test_delete_source_removes_munin_copies(self):
        r = self.run_it("--delete-source")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(os.path.join(self.mlocal, "captures")), [])
        self.assertFalse(os.path.exists(os.path.join(self.mlocal, "words.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(self.mlocal, "lqa.sqlite")))

    def test_delete_source_never_touches_uror(self):
        self.uror_days()
        before = {n: sha(os.path.join(self.uror, n)) for n in os.listdir(self.uror)}
        r = self.run_it("--delete-source", *self.also())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual({n: sha(os.path.join(self.uror, n)) for n in os.listdir(self.uror)}, before)

    # Idempotence.

    def test_run_again_changes_nothing(self):
        self.uror_days()
        args = (*self.also(), "--skip-words-before", "2026-01-01")
        r1 = self.run_it(*args)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        before = self.store_state()
        # The store's .dupmap entries last 48 h: a run after that must still not file
        # munin's captures again as .dupN.
        os.unlink(os.path.join(self.g, "captures", ".dupmap"))
        r = self.run_it(*args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.store_state(), before)
        sm = self.summary(r.stdout)
        self.assertIn(" 0 added,", sm["words"])
        self.assertIn("54/54 present", sm["words"])
        self.assertIn("added 0 transmission(s), 0 word(s), 0 report(s)", sm["lqa rows"])
        self.assertIn("2/2 on the store by sha256 (0 placed now, 2 already there), 0 left", sm["captures"])

    def test_merge_twice_no_duplicate(self):
        # A merge interrupted after its words and run again: nothing doubled.
        stage = os.path.join(self.d, "stage")
        shutil.copytree(self.mlocal, stage)
        shutil.copytree(stage, stage + "2")
        self.assertEqual(self.merge(stage).returncode, 0)
        r = self.merge(stage + "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["words"]["added"], 0)
        self.assertEqual(len(self.lines("20261125")), 3)
        db = sqlite3.connect(os.path.join(self.g, "lqa", "lqa.sqlite"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM words").fetchone()[0], 4)

    # The union with uror's word logs.

    def test_uror_union(self):
        shared22, munin22, shared23, uror23 = self.uror_days()
        r = self.run_it(*self.also())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # 11-22: munin's 3 that uror lacks are there, in time order.
        self.assertEqual(self.lines("20261122"), shared22 + munin22)
        # 11-23: uror's 38 that munin lacks are there, before munin's later lines.
        self.assertEqual(self.lines("20261123"), uror23 + shared23)
        self.assertEqual(len(self.lines("20261123")), 38 + 4)
        # 11-25, the same lines in both: once each.
        self.assertEqual(self.lines("20261125"), [word(DAY1 + 100), word(DAY1 + 150, "ZZZZZZ"), word(DAY1 + 200, "BBBBBB")])
        self.assertFalse(os.path.exists(os.path.join(self.g, "words", "words-20261120.jsonl")))   # not in the glob
        self.assertIn("3 word log(s) matching", r.stderr)
        sm = self.summary(r.stdout)
        self.assertRegex(sm["words"], r"^summary: words: 4 file\(s\), \d+ bytes, 4 verified;")
        self.assertIn(" 54 in the union", sm["words"])
        self.assertIn("54/54 present", sm["words"])

    def test_uror_union_by_ssh(self):
        shared22, munin22, shared23, uror23 = self.uror_days()
        shutil.copytree(self.uror, os.path.join(self.fake, "uror", "w"))
        r = self.run_it("--also-words", "uror:w", "words-2026112[1-5].jsonl")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.lines("20261122"), shared22 + munin22)
        self.assertEqual(self.lines("20261123"), uror23 + shared23)

    def test_uror_file_changing_fails(self):
        self.uror_days()
        r = self.run_it(*self.also(), FAKE_SMB_GROW="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("migrate: FAILED", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.g, "words", "words-20261123.jsonl")))

    def test_no_uror_file_matching_fails(self):
        r = self.run_it(*self.also())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no file matching", r.stdout)

    # The 2023 test lines.

    def test_old_test_lines_skipped(self):
        olds = [old_word(OLD + i % 3, "TEST%02d" % (i % 3)) for i in range(9)]   # with repeats
        with open(os.path.join(self.mlocal, "words.jsonl"), "w") as f:
            f.write("\n".join(olds + self.mwords) + "\n")
        r = self.run_it("--skip-words-before", "2026-01-01")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([n for n in os.listdir(os.path.join(self.g, "words")) if "2023" in n], [])
        sm = self.summary(r.stdout)
        self.assertIn("13 line(s) read from 1 log(s), 9 before 2026-01-01 skipped, 4 in the union", sm["words"])
        self.assertIn("4/4 present", sm["words"])
        self.assertEqual(self.lines("20261126"), [word(DAY2 + 50, "CCCCCC"), "not json"])

    def test_without_skip_old_lines_filed(self):
        with open(os.path.join(self.mlocal, "words.jsonl"), "a") as f:
            f.write(old_word(OLD) + "\n")
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.g, "words", "words-20231114.jsonl")))

    def test_bad_skip_date_refused(self):
        r = self.run_it("--skip-words-before", "2026-1-1")
        self.assertEqual(r.returncode, 2)

    # The summary.

    def test_summary_per_kind(self):
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sm = self.summary(r.stdout)
        wb = os.path.getsize(os.path.join(self.mlocal, "words.jsonl"))
        lb = os.path.getsize(os.path.join(self.mlocal, "lqa.sqlite"))
        cb = sum(os.path.getsize(os.path.join(self.mlocal, "captures", n)) for n in self.caps)
        self.assertTrue(sm["words"].startswith(f"summary: words: 1 file(s), {wb} bytes, 1 verified;"), sm["words"])
        self.assertTrue(sm["lqa rows"].startswith(f"summary: lqa rows: 1 file(s), {lb} bytes, 1 verified;"), sm["lqa rows"])
        self.assertTrue(sm["captures"].startswith(f"summary: captures: 2 file(s), {cb} bytes, 2 verified;"), sm["captures"])
        self.assertIn("0 missing", sm["lqa rows"])
        self.assertIn("summary: ok=true", r.stdout)
        # Counts only: no word, and no capture name (it carries the channel frequency).
        for n in list(self.caps) + ["AAAAAA", "BBBBBB", "7000"]:
            self.assertNotIn(n, r.stdout + r.stderr)

    # Preconditions: munin's engine and LQA follower stopped and disabled.

    def test_refused_while_munin_lqa_runs(self):
        with open(os.path.join(self.munin, ".active-ale-lqa.service"), "w") as f:
            f.write("active\n")
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ale-lqa runs on", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.d, "scratch")))

    def test_refused_while_munin_engine_runs(self):
        with open(os.path.join(self.munin, ".active-ale-engine.service"), "w") as f:
            f.write("active\n")
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ale-engine runs on", r.stdout)

    def test_refused_while_munin_engine_enabled(self):
        with open(os.path.join(self.munin, ".enabled-ale-engine.service"), "w") as f:
            f.write("enabled\n")
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("ale-engine is enabled", r.stdout)

    def test_refused_without_the_store(self):
        os.unlink(os.path.join(self.gang, ".mounted"))
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("not mounted", r.stdout)

    # Failures keep everything.

    def test_failed_merge_keeps_munin_copies(self):
        with open(os.path.join(self.g, "captures"), "w") as f:   # a file where the directory goes
            f.write("x")
        r = self.run_it("--delete-source")
        self.assertEqual(r.returncode, 1, r.stdout)
        for n in ("words.jsonl", "lqa.sqlite"):
            self.assertTrue(os.path.exists(os.path.join(self.mlocal, n)))
        self.assertEqual(sorted(os.listdir(os.path.join(self.mlocal, "captures"))), sorted(self.caps))

    def test_a_file_gone_since_listed_fails_cleanly(self):
        r = self.run_it(FAKE_SCP_GONE="lqa.sqlite")
        self.assertEqual(r.returncode, 1)
        self.assertIn("migrate: FAILED (lqa.sqlite: cannot copy it", r.stdout)
        for n in ("words.jsonl", "lqa.sqlite"):
            self.assertTrue(os.path.exists(os.path.join(self.mlocal, n)))
        self.assertFalse(os.path.exists(os.path.join(self.g, "captures")))

    def test_manifest_mismatch_fails_before_merging(self):
        stage = os.path.join(self.d, "stage")
        shutil.copytree(self.mlocal, stage)
        with open(os.path.join(stage, "MANIFEST.sha256"), "w") as f:
            f.write("0" * 64 + "  words.jsonl\n")
        r = self.merge(stage)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.lines("20261125"), [word(DAY1 + 100), word(DAY1 + 150, "ZZZZZZ")])
        self.assertTrue(os.path.exists(os.path.join(stage, "words.jsonl")))

    # The dry run.

    def test_dry_run_changes_nothing(self):
        self.uror_days()
        m0, s0 = self.munin_state(), self.store_state()
        u0 = {n: sha(os.path.join(self.uror, n)) for n in os.listdir(self.uror)}
        r = self.run_it("--dry-run", *self.also(), "--skip-words-before", "2026-01-01")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dry run", r.stdout)
        self.assertEqual(self.munin_state(), m0)
        self.assertEqual(self.store_state(), s0)
        self.assertEqual({n: sha(os.path.join(self.uror, n)) for n in os.listdir(self.uror)}, u0)
        self.assertFalse(os.path.exists(os.path.join(self.g, "captures")))
        self.assertFalse(os.path.exists(os.path.join(self.d, "scratch")))
        self.assertEqual(sorted(n for n in os.listdir(self.g) if n.startswith("migrate")), [])
        sm = self.summary(r.stdout)
        self.assertIn("54/54 present", sm["words"])
        self.assertIn("2/2 on the store by sha256", sm["captures"])
        self.assertIn("0 missing", sm["lqa rows"])

    # merge_records on its own.

    def test_same_word_other_text_once(self):
        # The station logged a word munin also has, with another engine tag, field order and a
        # start 0.1 s off (the same word, as the ledger has it), and one just after midnight in
        # the next day's file: neither is added again.
        stage = os.path.join(self.d, "stage")
        os.makedirs(stage)
        w1 = json.dumps({"word": "AAAAAA", "khz": 7000.0, "unix": DAY1 + 100.1, "engine": "station"})
        late = json.dumps({"unix": DAY2 - 0.05, "khz": 7000.0, "word": "LATE00"})
        with open(os.path.join(self.g, "words", "words-20261125.jsonl"), "w") as f:
            f.write(w1 + "\n")
        with open(os.path.join(self.g, "words", "words-20261126.jsonl"), "w") as f:
            f.write(json.dumps({"unix": DAY2 - 0.02, "khz": 7000.0, "word": "LATE00", "engine": "station"}) + "\n")
        with open(os.path.join(stage, "words.jsonl"), "w") as f:
            f.write(word(DAY1 + 100) + "\n" + late + "\n" + word(DAY1 + 300, "NEW000") + "\n")
        r = self.merge(stage)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)["words"]
        self.assertEqual((out["added"], out["already"]), (1, 2))
        self.assertEqual(self.lines("20261125"), [w1, word(DAY1 + 300, "NEW000")])

    def test_union_lines_of_other_text_both_kept(self):
        # Two sources with the same word in other text: the union is by exact line, so both.
        stage = os.path.join(self.d, "stage")
        os.makedirs(os.path.join(stage, "also-words"))
        a = word(DAY1 + 500, "DDDDDD")
        b = json.dumps({"unix": DAY1 + 500.05, "khz": 7000.0, "word": "DDDDDD", "engine": "station"})
        with open(os.path.join(stage, "words.jsonl"), "w") as f:
            f.write(a + "\n")
        with open(os.path.join(stage, "also-words", "words-20261125.jsonl"), "w") as f:
            f.write(b + "\n" + a + "\n")
        r = self.merge(stage)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)["words"]
        self.assertEqual((out["union"], out["same_word_in_union"], out["added"]), (2, 1, 2))
        self.assertEqual(self.lines("20261125")[-2:], [a, b])

    def test_many_words_merge_quickly(self):
        # 20000 words against 20000 the station has: an index, not a scan per word.
        import time as _t
        stage = os.path.join(self.d, "stage")
        os.makedirs(stage)
        with open(os.path.join(self.g, "words", "words-20261125.jsonl"), "w") as f:
            for i in range(20000):
                f.write(word(DAY1 + i * 0.5 + 0.1, "S%05d" % i) + "\n")
        with open(os.path.join(stage, "words.jsonl"), "w") as f:
            for i in range(20000):
                f.write(word(DAY1 + i * 0.5, "M%05d" % i) + "\n")
        t0 = _t.monotonic()
        r = self.merge(stage)
        took = _t.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["words"]["added"], 0)   # each within 0.1 s of one there
        self.assertLess(took, 20)

    def test_waits_for_the_catch_up_lock(self):
        # merge_records rewrites past day files: never while the words catch-up holds its lock.
        import fcntl
        import threading
        stage = os.path.join(self.d, "stage")
        shutil.copytree(self.mlocal, stage)
        lockp = os.path.join(self.d, "words.lock")
        lk = open(lockp, "w")
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        out = []
        t = threading.Thread(target=lambda: out.append(self.merge(stage)))
        t.start()
        t.join(2.0)
        self.assertFalse(out)   # waiting
        with open(os.path.join(self.g, "words", "words-20261125.jsonl")) as f:
            self.assertNotIn("BBBBBB", f.read())
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
        lk.close()
        t.join(60)
        self.assertEqual(out[0].returncode, 0, out[0].stderr)

    def test_today_appended_not_rewritten(self):
        stage = os.path.join(self.d, "stage")
        shutil.copytree(self.mlocal, stage)
        today = os.path.join(self.g, "words", "words-20261126.jsonl")
        with open(today, "w") as f:
            f.write(word(DAY2 + 900, "LATER1") + "\n")
        ino = os.stat(today).st_ino
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "merge_records.py"), "--staging", stage,
                            "--store", self.g, "--today", "20261126", "--lock", os.path.join(self.d, "words.lock")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.stat(today).st_ino, ino)   # the open day log's file is the same file
        self.assertEqual(self.lines("20261126"), [word(DAY2 + 900, "LATER1"), word(DAY2 + 50, "CCCCCC"), "not json"])


if __name__ == "__main__":
    unittest.main()
