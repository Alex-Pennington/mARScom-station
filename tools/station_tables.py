#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1 loads each station's installed service tables through the core's own loader (issue #229).

  station_tables.py --core PATH [--cache DIR]

The stand's own tables (tests/rt_stand.py) are built from the repo and edited, so a table a station actually runs
never met the loader on the bench (2026-12-11: a 110D table took Gangleri's core down and passed T1). This reads
each station's /etc/greybeard-ale/services/*.json over ssh, read only, and runs `PATH --check-services DIR` on a
copy, with --services-unlocked (the core's flag for a test stand: a copy here is not root's; the station's own ownership
and mode are checked on the station by prekey_check.py's check-services). A table the core refuses fails, naming the
station and the file.

Each successful read refreshes a copy under CACHE (default ~/.local/share/greybeard-ale/station-tables/STATION,
mode 0700: the tables are station data and never go in the repo). A station that cannot be read is checked from its
last copy, and the result says so; with neither, it fails. Exit 0 all tables accepted; 1 a table refused or a
station with no tables at all.
"""
import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

STATIONS = ("gangleri", "har")
SERVICES_DIR = "/etc/greybeard-ale/services"
CACHE = os.path.expanduser("~/.local/share/greybeard-ale/station-tables")
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.json")   # a table; never a .bak or a path
MAX_BYTES = 1 << 20


def fetch(station, dest):
    """Read the station's *.json tables into dest (a directory). Raises OSError with the reason."""
    r = subprocess.run(SSH + [station, f"cd {SERVICES_DIR} && tar -cf - *.json"], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60)
    if r.returncode != 0:
        raise OSError(f"{station}: tables not read (exit {r.returncode}: {r.stderr.decode(errors='replace').strip()[-120:]})")
    n = 0
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tf:
        for m in tf.getmembers():
            name = os.path.basename(m.name)
            if not (m.isreg() and name == m.name and NAME_RE.fullmatch(name) and m.size <= MAX_BYTES):
                continue
            path = os.path.join(dest, name)
            with open(path, "wb") as fh:
                fh.write(tf.extractfile(m).read())
            os.chmod(path, 0o644)   # the loader refuses a table writable by others than its owner, whatever the umask
            n += 1
    if not n:
        raise OSError(f"{station}: no *.json service table in {SERVICES_DIR}")


def keep(station, src, cache):
    """Refresh the copy of the station's tables under cache from src (a directory of what was just read)."""
    root = os.path.join(cache, station)
    new = root + ".new"
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(cache, mode=0o700, exist_ok=True)
    shutil.copytree(src, new)
    os.chmod(new, 0o700)
    shutil.rmtree(root, ignore_errors=True)
    os.rename(new, root)


def refused_files(text, names):
    """The table files a refusal's text names (the core prints the file it could not load)."""
    return sorted({n for n in names if n in text})


def check_station(core, station, scratch, cache=CACHE, fetcher=fetch, timeout=30):
    """(ok, evidence lines) for one station: read its tables, or take its last copy, then the core's --check-services."""
    d = os.path.join(scratch, station)
    os.makedirs(d, exist_ok=True)
    how = "read from the station"
    try:
        fetcher(station, d)
        keep(station, d, cache)
    except (OSError, subprocess.TimeoutExpired) as ex:
        copy = os.path.join(cache, station)
        shutil.rmtree(d, ignore_errors=True)
        if not os.path.isdir(copy) or not os.listdir(copy):
            return False, [f"FAIL {station}: its tables could not be read ({ex}) and no earlier copy is kept"]
        age = int((time.time() - os.path.getmtime(copy)) // 3600)
        shutil.copytree(copy, d)
        how = f"the station could not be read ({type(ex).__name__}); checked its last copy, kept {age} h ago"
    names = sorted(os.listdir(d))
    r = subprocess.run([core, "--check-services", d, "--services-unlocked"], capture_output=True, text=True, timeout=timeout)
    if r.returncode == 0:
        return True, [f"{station}: the core accepts {len(names)} installed service table(s) ({how}): {', '.join(names)}"]
    text = (r.stderr + r.stdout).strip()
    files = refused_files(text, names)
    tail = [l for l in text.splitlines() if l.strip()][-3:]
    return False, [f"FAIL {station}: the core's --check-services refused the installed tables (exit {r.returncode}) "
                   f"in {', '.join(files) or 'a file it did not name (' + ', '.join(names) + ')'}",
                   *[f"  {l[:200]}" for l in tail], f"  tables: {how}"]


def walk(core, scratch, out=print, **kw):
    """Check every station; the list of failures (empty: all accepted). out gets every evidence line."""
    fails = []
    for st in STATIONS:
        ok, lines = check_station(core, st, scratch, **kw)
        for l in lines:
            out(l)
        if not ok:
            fails.append(lines[0])
    return fails


def main(argv=None):
    ap = argparse.ArgumentParser(prog="station_tables.py")
    ap.add_argument("--core", required=True)
    ap.add_argument("--cache", default=CACHE)
    a = ap.parse_args(argv)
    here = os.path.dirname(os.path.abspath(__file__))
    base = os.environ.get("TMPDIR") or os.path.join(os.path.dirname(here), ".tmp")
    os.makedirs(base, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="station-tables.", dir=base)
    try:
        return 1 if walk(a.core, scratch, cache=a.cache) else 0
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
