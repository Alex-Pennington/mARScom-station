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

No value of the operator is printed."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

STORE = "/srv/greybeard-store"
ETC = "/etc/greybeard-ale"
KEY_STATE = "/var/lib/gale-key"
MARKERS = ("DUMMY_LOAD_CONFIRMED", "PTT_CONFIRMED", "ON_AIR_ENABLED")
MELPE, MELPE_LIB = "gale_melpe_stream", "libgale_melpe_stream.so"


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
        out["store"][p] = entry(p)
    for top, keep in ((j(".local/share/marscom-install/captures"), finished), (j("greybeard-ale/local"), sound)):
        for p in files_under(top, keep):
            out["recordings"][p] = entry(p)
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
    if kind == "settings":
        return None if set(was) <= set(line_hashes(path)) else "lost a line"
    size, digest, mtime = was
    st = os.stat(path)
    if kind == "tables":
        now = sha(path)
        return None if now == digest or now in station_files else "rewritten"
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
    with open(baseline, encoding="utf-8") as f:
        was = json.load(f)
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
        with open(out, encoding="utf-8") as f:
            for kind, items in json.load(f).items():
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
