#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The records and the proof of scripts/install.sh --fresh (docs/install-from-scratch.md, "A fresh run").

  fresh_records.py take HOME OUT            what must be held, to OUT (root: reads every record)
  fresh_records.py compare HOME OUT VALUES  compare with OUT; one "RECORDS BREACH: ..." line for each kind that is not
                                            held (the file names go to OUT.breach, never to the screen); exit 1
  fresh_records.py database HOME           the core's database folder
  fresh_records.py aside DB UTC CONF        the core's database: copy, verify, move into core-backups/<UTC>-fresh
  fresh_records.py state-aside STATE        the value state of the old database is set aside
  fresh_records.py state-merge STATE        and merged back where the new run set nothing
  fresh_records.py programs DOC START HOME SRC STATION OUT TUNER [MELPE]
                                            each program of DOC (docs/install-programs.md) was built in this run;
                                            the MELPe library only when MELPE is 1 (--melpe-source was given)

A file of the store is noted by its first bytes: it may grow, and it may not be rewritten. An SQLite database of the
store (by its header) is noted by its rows instead, because SQLite rewrites its first page at each commit: every noted
row must be there, and new rows and tables are fine.

A recording (a sound or raw sample name, RECORDING_NAMES) of the store or of the recordings kind is noted by its size
and time of change only, and its content is never opened, not at the note and not at the comparison. It is held when it
is there with the same size and time. One exception: a recording that was still being written when it was noted (its
time of change was at most LIVE_S before the note looked at it) may have grown, and its time may have changed; it may
not be shorter. A note of an older version does not say which recording that was. There it is one whose time of change
is at most OLD_NOTE_S before the time of the note file, because that version read every record between the two.
Damage that leaves size and time the same is not found.

No value of the operator is printed."""
import collections
import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I leaves it out
import station_values  # noqa: E402

STORE = "/srv/greybeard-store"
ETC = "/etc/greybeard-ale"
KEY_STATE = "/var/lib/gale-key"
MARKERS = ("DUMMY_LOAD_CONFIRMED", "PTT_CONFIRMED", "ON_AIR_ENABLED")
MELPE, MELPE_LIB = "gale_melpe_stream", "libgale_melpe_stream.so"
SQLITE = b"SQLite format 3\0"
SIDECARS = ("-journal", "-wal", "-shm")  # SQLite's own files beside a database: the database's rows are what is held

RECORDING_NAMES = (".flac", ".wav", ".cs16", ".cu8", ".cs8", ".cf32", ".s16", ".iq", ".raw", ".pcm")
LIVE_S = 300  # tools/gale_rx.py FLUSH_SETTLE_S: a recording written within this is still being written
OLD_NOTE_S = 3600

# What a program changes in place in a row that must survive. Only the database of this name has an exception: it is
# the LQA database of tools/lqa_db.py (mARScom-link). The line numbers are those of that file.
LQA_DB = "lqa.sqlite"
# meta.v of the read positions only: INSERT OR REPLACE at lines 442-443 (offset:FILE, inode:FILE), line 445
# (days_done) and lines 536 and 543 (offset). The row, by its k, must survive.
LQA_POSITION = ("meta", "k", "v", re.compile(rb"offset(:.*)?|inode:.*|days_done", re.S))
# world, from NULL to a service only: line 385 (UPDATE ... SET world) on the rows that line 379 selects
# (WHERE world IS NULL), in these tables. A world that was set may not change.
LQA_TAGGED = (("words", "transmissions", "lqa_reports"), "world")


def sha(path, size=None):
    """sha256 of the file, or of its first size bytes."""
    h, left = hashlib.sha256(), size
    with open(path, "rb") as f:
        while left is None or left > 0:
            block = f.read(1 << 20 if left is None else min(1 << 20, left))
            if not block:
                break
            h.update(block)
            left = None if left is None else left - len(block)
    return h.hexdigest()


def files_under(top, keep=lambda n: True):
    if os.path.isfile(top) and not os.path.islink(top):
        yield top
        return
    for dp, dns, fns in os.walk(top):
        dns[:] = [d for d in dns if d != "__pycache__"]
        for n in fns:
            p = os.path.join(dp, n)
            if keep(n) and os.path.isfile(p) and not os.path.islink(p):
                yield p


def entry(path):
    st = os.stat(path)
    return [st.st_size, sha(path, st.st_size), st.st_mtime_ns]


def is_recording(path):
    return path.lower().endswith(RECORDING_NAMES)


def recording_entry(path):
    """[size, None (no hash), time of change, was it still being written]. The content is not opened."""
    st = os.stat(path)
    return [st.st_size, None, st.st_mtime_ns, time.time_ns() - st.st_mtime_ns <= LIVE_S * 10**9]


def recording_noted(was, noted_ns):
    """The entry of a recording from a note that was written at noted_ns, also one of an older version, which held
    [size, hash, time of change]."""
    if len(was) > 3:
        return was
    size, _, mtime = was
    return [size, None, mtime, noted_ns - mtime <= OLD_NOTE_S * 10**9]


def recording_held(path, was):
    size, _, mtime, live = was
    st = os.stat(path)
    if st.st_size < size:
        return "shrank"
    if live or (st.st_size, st.st_mtime_ns) == (size, mtime):
        return None
    return "grew" if st.st_size > size else "changed time"


def read_note(path):
    """{kind: {path: what is held}} of the note file."""
    noted_ns = os.stat(path).st_mtime_ns
    with open(path, encoding="utf-8") as f:
        note = json.load(f)
    for kind in ("store", "recordings"):
        for p, was in note.get(kind, {}).items():
            if is_recording(p) and isinstance(was, list):
                note[kind][p] = recording_noted(was, noted_ns)
    return note


def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(len(SQLITE)) == SQLITE
    except (FileNotFoundError, NotADirectoryError):
        return False


def is_sidecar(path):
    return any(path.endswith(s) and not is_recording(path[:-len(s)]) and is_sqlite(path[:-len(s)])
               for s in SIDECARS)


@contextlib.contextmanager
def snapshot(path):
    """A consistent, read-only view of the database that creates no file beside it. With a rollback journal it is a
    copy in memory, so that a writer waits for the copy only; a WAL reader makes no writer wait."""
    with open(path, "rb") as f:
        wal = 2 in f.read(20)[18:20]
    uri = pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro"
    if wal:
        if not os.path.exists(path + "-wal"):
            uri += "&immutable=1"  # nobody has it open; a plain read would make the -wal and -shm files
        elif not os.path.exists(path + "-shm"):
            raise sqlite3.OperationalError("a read would make the -shm file")
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=60, isolation_level=None)) as db:
        db.execute("BEGIN")
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        if wal:
            yield db
            return
        with contextlib.closing(sqlite3.connect(":memory:", isolation_level=None)) as copy:
            copy.execute(f"PRAGMA page_size = {int(db.execute('PRAGMA page_size').fetchone()[0])}")
            db.backup(copy)
            db.execute("COMMIT")
            yield copy


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def table_names(db):
    return [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not r[0].startswith("sqlite_")]


def columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({quoted(table)})")]


def row_hash(row):
    return hashlib.sha256(repr(row).encode()).hexdigest()[:32]


def row_hashes(db, name, table, cols):
    """For each row: (hash of the row, hash without the column that may be set from NULL or None, is it NULL)."""
    position = tagged = None
    if name == LQA_DB:
        t, key, value, keys = LQA_POSITION
        if table == t and key in cols and value in cols:
            position = cols.index(key), cols.index(value), keys
        tables, column = LQA_TAGGED
        if table in tables and column in cols:
            tagged = cols.index(column)
    db.text_factory = lambda b: ("text", b)  # text is never equal to a blob, and need not be UTF-8
    try:
        for row in db.execute(f"SELECT {', '.join(map(quoted, cols))} FROM {quoted(table)}"):
            row = list(row)
            if position:
                k = row[position[0]]
                if isinstance(k, tuple) and position[2].fullmatch(k[1]):
                    row[position[1]] = ...
            if tagged is None:
                yield row_hash(row), None, False
            else:
                yield row_hash(row), row_hash(row[:tagged] + row[tagged + 1:]), row[tagged] is None
    finally:
        db.text_factory = str


def database_entry(path):
    """{table: {"columns": [...], "rows": [hash], "untagged": [hash without the column that was NULL]}}."""
    out = {}
    with snapshot(path) as db:
        for table in table_names(db):
            cols = columns(db, table)
            noted = out[table] = {"columns": cols, "rows": [], "untagged": []}
            for full, without, null in row_hashes(db, os.path.basename(path), table, cols):
                noted["untagged" if null else "rows"].append(without if null else full)
    return {"sqlite": out}


def database_held(path, was):
    """None when every noted row is there, else the word for what happened."""
    if not is_sqlite(path):
        return "not a database"
    try:
        with snapshot(path) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                return "damaged"
            there = table_names(db)
            for table, noted in was.items():
                if table not in there:
                    return "lost a table"
                if not set(noted["columns"]) <= set(columns(db, table)):
                    return "lost a column"
                now, without = collections.Counter(), {}
                for full, part, _ in row_hashes(db, os.path.basename(path), table, noted["columns"]):
                    now[full] += 1
                    without[full] = part
                rows = collections.Counter(noted["rows"])
                if rows - now:
                    return "lost a row"
                left = collections.Counter()
                for full, n in (now - rows).items():
                    left[without[full]] += n
                if collections.Counter(noted["untagged"]) - left:
                    return "lost a row"
    except sqlite3.OperationalError:
        return "not readable"
    except sqlite3.DatabaseError:
        return "damaged"
    return None


def line_hashes(path):
    with open(path, "rb") as f:
        return sorted({hashlib.sha256(ln.strip()).hexdigest() for ln in f.read().splitlines() if ln.strip()})


def db_dir(home):
    """The core's database folder, read as the core reads it (appliance/src/config.cpp): the last db-dir line, in
    double quotes or not; a leading ~/ is the home folder, and the unit starts there."""
    conf = os.path.join(home, ".config/phoenix-nest-mars/appliance.conf")
    found = ""
    if os.path.isfile(conf):
        with open(conf, encoding="utf-8", errors="replace") as f:
            for ln in f:
                m = re.match(r'\s*db-dir\s*=\s*(?:"([^"]*)"|([^#]*))', ln)
                found = (m.group(1) if m.group(1) is not None else m.group(2).strip()) if m else found
    if found == "~" or found.startswith("~/"):
        found = home + found[1:]
    return os.path.normpath(os.path.join(home, found or ".local/share/phoenix-nest-mars"))


def database(home):
    print(db_dir(home))
    return 0


def records(home):
    """{kind: {path: what is held}}."""
    j = lambda *p: os.path.join(home, *p)  # noqa: E731
    finished = lambda n: not n.endswith((".tmp", ".part"))  # noqa: E731
    sound = lambda n: n.endswith((".wav", ".flac"))  # noqa: E731
    address = lambda n: re.fullmatch(r"(own|peer)_[A-Za-z0-9_]*address(es)?\.txt", n)  # noqa: E731
    out = {k: {} for k in ("store", "recordings", "backups", "tables", "settings", "keys", "gale-key")}
    for p in files_under(STORE, finished):
        if is_recording(p):
            out["store"][p] = recording_entry(p)
        elif not is_sidecar(p):
            out["store"][p] = database_entry(p) if is_sqlite(p) else entry(p)
    for top, keep in ((j(".local/share/marscom-install/captures"), finished), (j("greybeard-ale/local"), sound)):
        for p in files_under(top, keep):
            out["recordings"][p] = recording_entry(p) if is_recording(p) else entry(p)
    for p in files_under(os.path.join(os.path.dirname(os.path.normpath(db_dir(home))), "core-backups")):
        out["backups"][p] = entry(p)
    tables = [*files_under(ETC), *files_under(j(".local/share/greybeard-ale"), address),
              *files_under(j("greybeard-ale/local"), address), *files_under(j(".config/greybeard-ale/idle-cpu.json")),
              *files_under(j(".config/greybeard-ale/ldg-tuner.conf"))]
    for p in tables:
        out["tables"][p] = entry(p)
    for p in (j(".config/phoenix-nest-mars/appliance.conf"),
              j(".local/share/greybeard-ale/private/rx-sched/gale-rx.conf")):
        if os.path.isfile(p):
            out["settings"][p] = line_hashes(p)
    for p in (j(".ssh/id_ed25519"), j(".ssh/id_ed25519.pub")):
        if os.path.isfile(p):
            out["keys"][p] = entry(p)
    for p in files_under(KEY_STATE):
        out["gale-key"][p] = entry(p)
    return out


def held(kind, path, was, station_files):
    """None when the record is held, else the word for what happened to it."""
    if not os.path.isfile(path):
        return "gone"
    if kind in ("store", "recordings") and is_recording(path) and isinstance(was, list):
        return recording_held(path, was)
    if isinstance(was, dict):
        return database_held(path, was["sqlite"])
    if kind == "settings":
        return None if set(was) <= set(line_hashes(path)) else "lost a line"
    size, digest, mtime = was
    st = os.stat(path)
    if kind == "tables":
        now = sha(path)
        if now == digest or now in station_files:
            return None
        # A published table that the run gave its messages.module: the one noted, or the station's.
        with open(path, "rb") as f:
            old = station_values.before_naming(f.read(), os.path.basename(path))
        held_as = old is not None and hashlib.sha256(old).hexdigest() in station_files | {digest}
        return None if held_as else "rewritten"
    if kind == "keys":
        return None if sha(path) == digest else "rewritten"
    if st.st_size < size:
        return "shrank"
    if kind == "gale-key":  # as tools/fresh_station.py state_breaches, and a step marker is never rewritten
        if os.path.basename(path) in MARKERS or st.st_mtime_ns == mtime:
            return None if sha(path) == digest else "rewritten"
        return None
    return None if sha(path, size) == digest else "rewritten"


def compare(home, baseline, values):
    was = read_note(baseline)
    station_files = {sha(p) for p in files_under(values)}
    names, rc = [], 0
    for kind, items in was.items():
        count = {}
        for path, what in sorted(items.items()):
            found = held(kind, path, what, station_files)
            if found:
                count[found] = count.get(found, 0) + 1
                names.append(f"{kind}: {found}: {path}")
        if count:
            rc = 1
            print(f"RECORDS BREACH: {kind}: {', '.join(f'{n} file(s) {w}' for w, n in sorted(count.items()))}")
    with open(baseline + ".breach", "w", encoding="utf-8") as f:
        f.write("".join(n + "\n" for n in names))
    if rc:
        print(f"  The names are in {baseline}.breach".replace(home, "~"))
    else:
        print(f"  records held: {sum(len(v) for v in was.values())} file(s) compared")
    return rc


def take(home, out):
    now = records(home)
    if os.path.isfile(out):  # a run that was killed: what it found stays held
        for kind, items in read_note(out).items():
            now.setdefault(kind, {}).update(items)
    fd = os.open(out + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(now, f)
    os.replace(out + ".new", out)
    print(f"  records: {sum(len(v) for v in now.values())} file(s) noted")
    return 0


def tree_sums(top):
    out = {}
    for dp, dns, fns in os.walk(top):
        for n in dns + fns:
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, top)
            if os.path.islink(p):
                out[rel] = os.readlink(p)
            elif os.path.isfile(p):
                out[rel] = sha(p)
    return out


def not_copyable(folder, names):
    """Sockets and pipes, and files this user cannot read: copytree stops at them."""
    out = []
    for n in names:
        p = os.path.join(folder, n)
        if not os.path.islink(p) and not os.path.isdir(p) and not (os.path.isfile(p) and os.access(p, os.R_OK)):
            out.append(n)
    return out


def aside(db, utc, conf):
    """The old --fresh's way with the core's database: a verified copy and the moved folder, never deleted."""
    db = os.path.normpath(db)
    if not os.path.isdir(db) or not os.listdir(db):
        print("  core database: none yet")
        return 0
    if os.path.islink(db):
        print("  core database: its folder is a link; nothing was moved")
        return 1
    bk = os.path.join(os.path.dirname(db), "core-backups", f"{utc}-fresh")
    os.makedirs(os.path.join(bk, "setup"), mode=0o700)
    if os.path.isdir(ETC):
        shutil.copytree(ETC, os.path.join(bk, "setup", "etc"), symlinks=True, ignore=not_copyable)
    if os.path.isfile(conf):
        shutil.copy2(conf, os.path.join(bk, "setup", "appliance.conf"))
    want = tree_sums(db)
    copy = os.path.join(bk, "db-dir.copy")
    shutil.copytree(db, copy, symlinks=True, copy_function=shutil.copy2, ignore=not_copyable)
    if tree_sums(copy) != want:
        print("  core database: the copy does not verify; the database was not moved")
        return 1
    mode = os.stat(db).st_mode & 0o7777
    moved = os.path.join(bk, "db-dir")
    os.rename(db, moved)
    if tree_sums(moved) != want:
        print("  core database: the moved folder does not match its copy")
        return 1
    os.mkdir(db)
    os.chmod(db, mode)
    print(f"  core database: {len(want)} file(s) moved into core-backups/{utc}-fresh, a verified copy beside them")
    return 0


def state_aside(state):
    path = os.path.join(state, "values.json")
    if os.path.isfile(path + ".before"):  # a run that was killed
        state_merge(state)
    if os.path.isfile(path):
        os.replace(path, path + ".before")
    return 0


def state_merge(state):
    path = os.path.join(state, "values.json")
    merged = {}
    for p in (path + ".before", path):
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                merged.update(json.load(f))
    if merged:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(merged, f, sort_keys=True)
    if os.path.isfile(path + ".before"):
        os.unlink(path + ".before")
    return 0


def listed_programs(doc):
    """The program names of the first table of docs/install-programs.md that the installer builds."""
    names, inside = [], False
    with open(doc, encoding="utf-8") as f:
        for ln in f:
            if ln.startswith("## "):
                inside = ln.strip() == "## Programs"
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if not inside or not ln.startswith("|") or len(cells) < 2 or cells[0] == "Old deploy built" \
                    or set(cells[0]) <= set("- "):
                continue
            # A program that only --melpe-source builds is not in the list of every run: programs() adds it.
            if cells[1].startswith(("not installed", "Private")) or "--melpe-source" in cells[1]:
                continue
            names += [n.strip(" ()").removeprefix("and ") for n in re.split(r",|\(and ", cells[0])]
    return names


def program_places(home, src, station, tuner, melpe=False):
    """{name: (path, [source folders])}."""
    j = lambda *p: os.path.join(home, *p)  # noqa: E731
    repo = lambda r: os.path.join(src, f"mARScom-{r}")  # noqa: E731
    tree = j(".local/share/marscom-install/station")
    lib = j(".local/lib/greybeard-ale")
    core = [repo("apps"), repo("network"), repo("contracts")]
    out = {n: (j(".local/bin", n), core) for n in ("appliance-core", "appliance-cli")}
    out["web screen"] = (j(".local/share/marscom-install/web"), [repo("web")])
    for n in ("m110a_rx", "m110d_rx", "m110d_tx", "modem_tx_wav", "m110_lan", "m110a_tx_file", "appc_rx", "appc_tx"):
        out[n] = (os.path.join(lib, "rx-sched/bin", n), [repo("modem")])
    out["m110a_tx"] = (os.path.join(lib, "m110a-build/bin/m110a_tx"), [repo("modem")])
    for n in ("ale-rx", "ale-link", "s5066-node", "ale3g-gen", "ale3g-decode"):
        out[n] = (os.path.join(lib, "rx-sched/bin", n), [repo("link"), repo("modem")])
    for n in ("ale-engine", "ale-scan"):
        out[n] = (j("greybeard-ale/build", n), [station, repo("modem"), repo("link")])
    out["controller tree"] = (tree, [station, repo("modem"), repo("link"), repo("web")])
    if tuner:
        out["tuner"] = (os.path.join(tree, "tools/ldg_tuner.py"), [station])
    if melpe:  # built from the operator's own source, which is not named here
        out[MELPE] = (os.path.join(lib, "rx-sched", MELPE_LIB), [])
    return out


def commit(folder):
    p = subprocess.run(["git", "-C", folder, "rev-parse", "HEAD"], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else "unversioned"


def programs(doc, start, home, src, station, out, tuner, melpe=""):
    places = program_places(home, src, station, tuner == "1", melpe == "1")
    names = listed_programs(doc) + ["controller tree"] + (["tuner"] if tuner == "1" else [])
    if melpe == "1":
        names.append(MELPE)
    else:
        there = os.path.isfile(os.path.join(home, ".local/lib/greybeard-ale/rx-sched", MELPE_LIB))
        print(f"  NOT BUILT by this run: {MELPE} (no --melpe-source): "
              + ("the library of an earlier build is kept" if there else "there is no library"))
    rows, bad = [], []
    for name in names:
        if name not in places:
            bad.append(f"{name}: the installer does not know this program of the list")
            continue
        path, sources = places[name]
        found = sorted(files_under(path, lambda n: not n.endswith(".pyc")))
        if not found:
            bad.append(f"{name}: missing")
            continue
        times = [os.stat(p).st_mtime for p in found]
        if min(times) < float(start):
            bad.append(f"{name}: older than this run's start")
        digest = sha(found[0]) if os.path.isfile(path) else hashlib.sha256(
            "".join(f"{sha(p)}  {os.path.relpath(p, path)}\n" for p in found).encode()).hexdigest()
        rows.append(f"{name}\t{'+'.join(commit(s) for s in sources) or 'own source'}\t{digest}\t"
                    f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(max(times)))}")
    if len(names) < 3:
        bad.append("the list of programs cannot be read")
    with open(out, "w", encoding="utf-8") as f:
        f.write("program\tsource commit\tsha256\tbuilt\n" + "".join(r + "\n" for r in rows))
    for b in bad:
        print(f"  PROGRAM NOT PROVEN: {b}")
    print(f"  programs: {len(rows)} of {len(names)} recorded")
    return 1 if bad else 0


def main(argv):
    todo = {"take": take, "compare": compare, "database": database, "aside": aside, "state-aside": state_aside,
            "state-merge": state_merge, "programs": programs}
    if not argv or argv[0] not in todo:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        return todo[argv[0]](*argv[1:])
    except Exception as e:  # noqa: BLE001  never the message: it can hold a value
        print(f"  the {argv[0]} step of --fresh failed: {type(e).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
