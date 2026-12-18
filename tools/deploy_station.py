#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""deploy_station: copy a station's running files from its checkouts, record their hashes, and verify them.

    deploy_station.py deploy  --map FILE [--manifest FILE] [--home DIR] [--dry-run] [--no-host-check]
    deploy_station.py verify  --map FILE [--manifest FILE] [--home DIR] [--no-host-check]
    deploy_station.py parse   --map FILE [--home DIR]

scripts/deploy_station.sh is the way in; docs/deploy-station.md is the manual. The map
(deploy/stations/<station>.map) names every file the station's services execute or load, and
where in a checkout each comes from. deploy copies each copied file from the checkout at HEAD to
its running path (sudo -n where the owner needs it), keeps a .bak-deploy-<UTC> of what it
replaces, and writes the manifest. It never restarts anything. verify is read-only: it compares
every running file to the manifest and to the checkout, prints one DIFF line per difference and
exits 1 when there is any. A check against the checkout alone never passes: with no manifest,
verify fails.

Exit: 0 clean, 1 differences or a refused deploy, 2 bad arguments or an unreadable map.
"""

import argparse
import contextlib
import base64
import datetime
import glob
import grp
import hashlib
import io
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import time
import sys
import urllib.error
import urllib.request

MANIFEST = "/var/lib/greybeard-ale/deploy-manifest.json"
ENG_MARKER = "/run/greybeard-eng/active"  # the engineering take-over (tools/eng_takeover.py): no deploy while it exists
ENG_REFUSAL = "the engineering take-over is active (/run/greybeard-eng/active): leave it first (tools/eng_takeover.py leave)"

FORMAT = 1
KINDS = ("copy", "run", "build", "tree", "local")
RECIPES = ("npm", "cmake")


TMPFILES_DIR = "/etc/tmpfiles.d"  # a deploy that changes a file here runs systemd-tmpfiles --create on it


def path_triggers(unit_file):
    """The paths a path unit's PathExists= and PathExistsGlob= lines watch, read from its unit file."""
    out = []
    try:
        text = read_bytes(unit_file).decode(errors="replace")
    except OSError:
        return out
    for ln in text.splitlines():
        k, sep, v = ln.strip().partition("=")
        if sep and k in ("PathExists", "PathExistsGlob") and v.strip():
            out.append((k, v.strip()))
    return out


def UNIT_DIRS(home):
    """Where unit files live, by scope: a deploy that changes a file there runs daemon-reload."""
    return [("system", "/etc/systemd/system"), ("user", os.path.join(home, ".config/systemd/user"))]
# The station scripts print this checkout's DEPLOYED_COMMIT at start (scripts/ale_engine_station.sh,
# scripts/ale_scan_gangleri.sh); every deploy writes it, and verify checks it (#37).
DEPLOYED_COMMIT_REPO = "greybeard-ale"


# The one key --fresh may set in a remote station-only file (Alex, 2026-12-01: the Pi's PTT lead, docs/deploy-station.md,
# "The DRAWS Pi"): KEY: (the file's name, the least and the most whole-number value). The file is a `present` line on
# that remote; its content never leaves the remote, and every other line of it is left as it is (KEY_PY).
REMOTE_KEYS = {"PTT_LEAD_MS": ("station.env", 50, 500)}


class MapError(Exception):
    pass


# ---- the map --------------------------------------------------------------------------------

if "station_files" not in sys.modules:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import station_files as sf

CONFIG = sf.CONFIG


def setting(config, key):
    if not isinstance(config, dict) or not isinstance(config.get(key), str) or not config[key]:
        raise MapError(f"{CONFIG} needs {key}")
    return config[key]


def station_config(repo):
    try:
        return json.loads(sf.resolve(CONFIG, repo).read_bytes())
    except (OSError, ValueError) as ex:
        raise MapError(f"cannot load {CONFIG}: {ex}") from ex


def render(text, config):
    """Only named station fields are substituted. Leave shell and systemd syntax alone."""
    return re.sub(r"{{([a-z_]+)}}", lambda match: setting(config, match[1]), text)


def load_map(path, config=None):
    """Resolve before parsing, hashing or sending the map to a standalone helper."""
    file = sf.Path(path).absolute()
    if file.parent.parts[-2:] == ("deploy", "stations"):
        file = sf.resolve("deploy/stations/" + file.name, file.parents[2])
    text = file.read_text()
    # Older maps predate the helper imported by both deploy entry points.
    if (re.search(r"(?m)^run\s+greybeard-ale:tools/deploy_station.py$", text)
            and "greybeard-ale:tools/station_files.py" not in text):
        text += "\nrun greybeard-ale:tools/station_files.py\n"
    if "{{" not in text:
        return text
    if config is None:
        config = station_config(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return render(text, config)


def expand(path, home):
    if path == "~" or path.startswith("~/"):
        return os.path.join(home, path[2:]) if path != "~" else home
    return path


def parse_map(text, home, name="map"):
    """Parse a station map. Returns {"station", "repos": {name: path}, "entries": [...]}.

    Each entry: kind, run (absolute running path), repo, src (repo-relative), owner, group, mode
    (int or None), line. A run entry's running path is the checkout path itself; so is a build or
    tree entry's whose running path is "=" (it runs in place, from the checkout's build output).
    """
    if "{{" in text:
        raise MapError(f"{name}: unresolved map, load it with {CONFIG}")
    station, repos, entries, seen, makes, retired, units, present = None, {}, [], {}, [], [], [], []
    clears = []
    keys = []
    remote_keys = []
    enabled = []
    remotes = {}
    node_lines = []
    service_checks = []
    packages = []

    def running(tok, where, remote_ok=False):
        """A running path: absolute, ~/, or NAME:/ABS on a declared remote (when remote_ok)."""
        mt = re.fullmatch(r"([A-Za-z0-9_-]+):(/.*)", tok)
        if mt and mt.group(1) in remotes:
            if not remote_ok:
                raise MapError(f"{where}: {tok}: this line cannot name a file on remote {mt.group(1)}")
            return f"{mt.group(1)}:{os.path.normpath(mt.group(2))}"
        path = os.path.normpath(expand(tok, home))
        if not os.path.isabs(path):
            raise MapError(f"{where}: running path must be absolute or start with ~/: {path}")
        return path

    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        f = line.split()
        where = f"{name}:{n}"
        word = f[0]
        when = None
        if word == "when":
            # when REPO:DIR make ... | when REPO:DIR build ...: the line applies only while DIR is in the checkout
            # (third_party/melpe, which MARS members side-load; Alex, 2026-12-05). applicable() drops it otherwise.
            if len(f) < 3 or f[2] not in ("make", "build") or ":" not in f[1]:
                raise MapError(f"{where}: 'when REPO:DIR make ...' or 'when REPO:DIR build ...'")
            r, d = f[1].split(":", 1)
            if r not in repos:
                raise MapError(f"{where}: repo {r} is not declared above")
            if not d or d.startswith("/") or ".." in d.split("/"):
                raise MapError(f"{where}: DIR must be relative to the repo: {d}")
            when = (r, os.path.normpath(d))
            f = f[2:]
            word = f[0]
        if word == "station":
            if len(f) != 2 or station is not None:
                raise MapError(f"{where}: one 'station NAME' line")
            station = f[1]
            continue
        if word == "repo":
            if len(f) != 3:
                raise MapError(f"{where}: 'repo NAME PATH'")
            p = expand(f[2], home)
            if not os.path.isabs(p):
                raise MapError(f"{where}: repo path must be absolute or start with ~/")
            if f[1] in repos:
                raise MapError(f"{where}: repo {f[1]} named twice")
            repos[f[1]] = os.path.normpath(p)
            continue
        if word == "remote":
            # remote NAME ENVFILE HOST-VAR OPTS-VAR: a host the deploy reaches over ssh, as the
            # station's own helpers do: ENVFILE is sourced, HOST-VAR names the login and OPTS-VAR the
            # extra ssh options. The map holds no address.
            if len(f) != 5 or not re.fullmatch(r"[A-Za-z0-9_-]+", f[1]) or \
                    not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v) for v in f[3:]):
                raise MapError(f"{where}: 'remote NAME ENVFILE HOST-VAR OPTS-VAR'")
            if f[1] in remotes or f[1] in repos:
                raise MapError(f"{where}: {f[1]} is already a repo or a remote")
            env = os.path.normpath(expand(f[2], home))
            if not os.path.isabs(env):
                raise MapError(f"{where}: ENVFILE must be absolute or start with ~/")
            remotes[f[1]] = {"name": f[1], "env": env, "host_var": f[3], "opts_var": f[4]}
            continue
        if word == "runtime":
            # runtime NAME DIR REPO:PIN: a runtime the deploy supplies, unpacked into DIR/<stem>, keyed by
            # the version the pin file names (docs/deploy-station.md, "The deploy-owned runtime")
            if len(f) != 4 or not re.fullmatch(r"[a-z][a-z0-9-]*", f[1]) or ":" not in f[3]:
                raise MapError(f"{where}: 'runtime NAME DIR REPO:PIN'")
            r, s = f[3].split(":", 1)
            if r not in repos:
                raise MapError(f"{where}: repo {r} is not declared above")
            if not s or s.startswith("/") or ".." in s.split("/"):
                raise MapError(f"{where}: the pin must be a path relative to the repo: {s}")
            if any(x.get("name") == f[1] for x in entries if x["kind"] == "runtime"):
                raise MapError(f"{where}: runtime {f[1]} named twice")
            d = running(f[2], where)
            if d in seen:
                raise MapError(f"{where}: {d} is mapped twice (first at {seen[d]})")
            seen[d] = where
            entries.append({"kind": "runtime", "name": f[1], "run": d, "dir_token": f[2], "repo": r, "src": s,
                            "owner": None, "group": None, "mode": None, "line": where})
            continue
        if word == "node":
            # node REPO:DIR PACKAGE...: a unit runs these packages from DIR's node_modules with the
            # runtime's node; deploy and verify check them (node_problems)
            if len(f) < 3 or ":" not in f[1] or \
                    not all(re.fullmatch(r"(@[a-z0-9._-]+/)?[a-z0-9._-]+", x) for x in f[2:]):
                raise MapError(f"{where}: 'node REPO:DIR PACKAGE...'")
            r, s = f[1].split(":", 1)
            if r not in repos:
                raise MapError(f"{where}: repo {r} is not declared above")
            if not s or s.startswith("/") or ".." in s.split("/"):
                raise MapError(f"{where}: DIR must be relative to the repo: {s}")
            node_lines.append({"repo": r, "dir": os.path.normpath(s), "packages": f[2:], "line": where})
            continue
        if word == "check-services":
            if len(f) != 3 or ":" not in f[1]:
                raise MapError(f"{where}: 'check-services REPO:BUILD SERVICES-DIR'")
            repo, src = f[1].split(":", 1)
            service_checks.append((repo, src, running(f[2], where), where))
            continue
        if word == "make":
            # make REPO npm DIR | make REPO cmake SRC BUILD TARGET...: a known recipe, run in the
            # checkout by deploy before it copies (docs/deploy-station.md, "Build steps")
            if len(f) < 4 or f[1] not in repos or f[2] not in RECIPES:
                raise MapError(f"{where}: 'make REPO npm DIR' or 'make REPO cmake SRC BUILD TARGET...'"
                               " with REPO declared above")
            args = f[3:]
            if f[2] == "npm" and len(args) != 1 or f[2] == "cmake" and len(args) < 3:
                raise MapError(f"{where}: 'make REPO npm DIR' or 'make REPO cmake SRC BUILD TARGET...'")
            for d in args[:1 if f[2] == "npm" else 2]:
                if d.startswith("/") or ".." in d.split("/"):
                    raise MapError(f"{where}: make paths must be relative to the repo: {d}")
            makes.append({"repo": f[1], "recipe": f[2], "args": args, "line": where})
            if when:
                makes[-1]["when"] = when
            continue
        if word == "enable":
            # enable user|system UNIT: a unit the deploy enables and starts (systemctl enable --now).
            # For a path unit that starts its watch, never its service, and a deploy refuses to start
            # one whose PathExists= target is already there: that would start the service at once.
            if len(f) != 3 or f[1] not in ("user", "system") or not re.fullmatch(r"[A-Za-z0-9@_.:-]+", f[2]):
                raise MapError(f"{where}: 'enable user|system UNIT'")
            enabled.append({"scope": f[1], "unit": f[2], "line": where})
            continue
        if word == "retire":
            # retire user|system UNIT: a unit that main no longer has; deploy disables it
            if len(f) != 3 or f[1] not in ("user", "system") or not re.fullmatch(r"[A-Za-z0-9@_.:-]+", f[2]):
                raise MapError(f"{where}: 'retire user|system UNIT'")
            retired.append({"scope": f[1], "unit": f[2], "line": where})
            continue
        if word == "present":
            # present RUNNING USER:GROUP MODE: a station-only file (a secret, an env file) that must
            # exist with that owner and mode. Verify stats it; nothing reads, hashes, copies or records it.
            # With "optional" last, an absent file passes (the Pi's tx-enabled is absent but while the
            # dummy load is confirmed); one that is there must have that owner and mode.
            optional = len(f) == 5 and f[4] == "optional"
            if len(f) not in (4, 5) or len(f) == 5 and not optional or ":" not in f[2]:
                raise MapError(f"{where}: 'present RUNNING-PATH USER:GROUP MODE [optional]'")
            try:
                mode = int(f[3], 8)
            except ValueError:
                raise MapError(f"{where}: mode must be octal, got {f[3]}") from None
            path = running(f[1], where, remote_ok=True)
            owner, group = f[2].split(":", 1)
            present.append({"run": path, "owner": owner, "group": group, "mode": mode, "optional": optional,
                            "line": where})
            continue
        if word == "bare":
            # bare RUNNING BARE-PATH USER:GROUP MODE: a station-value file from the station's bare file set
            # (ROADMAP 4.1 rule 12; docs/deploy-station.md, "A fresh station"). Only --fresh writes it, from
            # BARE-PATH in that set. Deploy and verify never read it: verify checks it is there with that
            # owner and mode, and the manifest records it by name only, never by content (a hash would
            # fingerprint the values).
            if len(f) != 5 or ":" not in f[3]:
                raise MapError(f"{where}: 'bare RUNNING-PATH BARE-PATH USER:GROUP MODE'")
            b = f[2]
            if b.startswith("/") or ".." in b.split("/") or b.startswith("db-dir/"):
                raise MapError(f"{where}: BARE-PATH must be relative to the station's bare files, not db-dir/ "
                               f"(--fresh places those itself): {b}")
            if b == "core.argv" and not f[1].endswith(".service"):
                raise MapError(f"{where}: core.argv lands only in a unit file (its ExecStart): {f[1]}")
            try:
                mode = int(f[4], 8)
            except ValueError:
                raise MapError(f"{where}: mode must be octal, got {f[4]}") from None
            # a bare file may land on a declared remote (the Pi's chrony allow file): --fresh writes it through the
            # remote's sudo -n route, and verify stats it there, never reading it
            path = running(f[1], where, remote_ok=True)
            if b == "core.argv" and ":" in path.split("/", 1)[0]:
                raise MapError(f"{where}: core.argv lands only on this host")
            if path in seen:
                raise MapError(f"{where}: {path} is mapped twice (first at {seen[path]})")
            if any(x["kind"] == "bare" and x["src"] == b for x in entries):
                raise MapError(f"{where}: bare file {b} is placed twice")
            seen[path] = where
            owner, group = f[3].split(":", 1)
            entries.append({"kind": "bare", "run": path, "repo": None, "src": b, "owner": owner, "group": group,
                            "mode": mode, "line": where})
            continue
        if word == "package":
            # package NAME: a Debian package the station's units need that the station may not have yet (chrony, for
            # the station's time from the Pi). --fresh installs it with apt-get when it is missing; deploy and verify
            # never install anything (a unit line for its service makes verify name a station without it).
            if len(f) != 2 or not re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", f[1]):
                raise MapError(f"{where}: 'package NAME' (a Debian package name)")
            if f[1] in packages:
                raise MapError(f"{where}: package {f[1]} is named twice")
            packages.append(f[1])
            continue
        if word == "clear":
            # clear GLOB: a setup slot. --fresh moves aside every file there that no copy or bare line names
            # (it is renamed beside itself, a verified copy kept in the store's backup); verify names one.
            if len(f) != 2:
                raise MapError(f"{where}: 'clear GLOB'")
            g = os.path.normpath(expand(f[1], home))
            if not os.path.isabs(g):
                raise MapError(f"{where}: GLOB must be absolute or start with ~/: {g}")
            clears.append({"glob": g, "line": where})
            continue
        if word == "key" and len(f) == 4 and re.fullmatch(r"([A-Za-z0-9_-]+):(/.*)", f[1]) and \
                f[1].split(":", 1)[0] in remotes:
            # key REMOTE:PATH KEY VALUE: the one allow-listed key (REMOTE_KEYS) in a remote station-only file,
            # edited on the remote by --fresh (Remote.key); the file must be a present line there.
            path = running(f[1], where, remote_ok=True)
            allowed = REMOTE_KEYS.get(f[2])
            if allowed is None or os.path.basename(path.split(":", 1)[1]) != allowed[0]:
                raise MapError(f"{where}: a key line on a remote sets only "
                               f"{', '.join(f'{k} in {v[0]}' for k, v in REMOTE_KEYS.items())}")
            if not re.fullmatch(r"[0-9]{1,6}", f[3]) or not allowed[1] <= int(f[3]) <= allowed[2]:
                raise MapError(f"{where}: {f[2]} is a whole number of ms from {allowed[1]} to {allowed[2]}")
            if any(k["run"] == path and k["key"] == f[2] for k in remote_keys):
                raise MapError(f"{where}: {f[2]} in {path} is set twice")
            remote_keys.append({"run": path, "key": f[2], "value": str(int(f[3])), "line": where})
            continue
        if word == "key":
            # key RUNNING KEY VALUE: one `KEY = VALUE` setting --fresh makes in a station's own key = value file
            # (a local line's, such as gale-rx.conf), so a fresh station has it without a hand edit. VALUE is a
            # path (~/ is the station user's home, %t/ the station user's runtime directory, which --fresh fills in) or a word, never a station value: a station value is a bare
            # file. Only --fresh writes it, keeping the old file; deploy and verify never read it (the manifest
            # records the local file's hash after the write).
            if len(f) != 4 or not re.fullmatch(r"[a-z][a-z0-9-]*", f[2]) or \
                    not re.fullmatch(r"(%t/)?[A-Za-z0-9_./:@~-]+", f[3]) or "=" in f[3]:
                raise MapError(f"{where}: 'key RUNNING-PATH KEY VALUE' (KEY lower case; VALUE one word or path)")
            path = running(f[1], where)
            value = os.path.normpath(expand(f[3], home)) if f[3].startswith("~/") else f[3]
            if any(k["run"] == path and k["key"] == f[2] for k in keys):
                raise MapError(f"{where}: {f[2]} in {path} is set twice")
            keys.append({"run": path, "key": f[2], "value": value, "line": where})
            continue
        if word == "unit":
            # unit user|system UNIT FILE...: a long-running unit and the mapped files it runs from.
            # FILE is a running path (absolute or ~/) or REPO:PATH for a file run in the checkout.
            # Several lines may name the same unit; their files add up. Checked after the map is read.
            if len(f) < 4 or f[1] not in ("user", "system") or not re.fullmatch(r"[A-Za-z0-9@_.:-]+", f[2]):
                raise MapError(f"{where}: 'unit user|system UNIT FILE...'")
            units.append({"scope": f[1], "unit": f[2], "tokens": f[3:], "line": where, "job": False})
            continue
        if word == "job":
            # job user|system UNIT FILE...: a unit that runs on demand (a oneshot such as the round
            # trip) and the mapped files it runs from. While it is not running there is nothing to
            # check: it reads its files when it starts. While it runs, each must be older than its
            # start. Files as on a unit line; a job runs on this host.
            if len(f) < 4 or f[1] not in ("user", "system") or not re.fullmatch(r"[A-Za-z0-9@_.-]+", f[2]):
                raise MapError(f"{where}: 'job user|system UNIT FILE...' (a unit on this host)")
            units.append({"scope": f[1], "unit": f[2], "tokens": f[3:], "line": where, "job": True})
            continue
        if word not in KINDS:
            raise MapError(f"{where}: unknown line '{word}' (station, repo, make, retire, unit, package, {', '.join(KINDS)})")
        e = {"kind": word, "repo": None, "src": None, "owner": None, "group": None, "mode": None,
             "line": where}
        if when:
            e["when"] = when

        def source(tok):
            if ":" not in tok:
                raise MapError(f"{where}: source must be REPO:PATH, got {tok}")
            r, s = tok.split(":", 1)
            if r not in repos:
                raise MapError(f"{where}: repo {r} is not declared above")
            if not s or s.startswith("/") or ".." in s.split("/"):
                raise MapError(f"{where}: source path must be relative to the repo: {s}")
            return r, s.rstrip("/")

        def owner_mode(a, b):
            if ":" not in a:
                raise MapError(f"{where}: owner must be USER:GROUP, got {a}")
            e["owner"], e["group"] = a.split(":", 1)
            try:
                e["mode"] = int(b, 8)
            except ValueError:
                raise MapError(f"{where}: mode must be octal, got {b}") from None

        if word == "run":
            if len(f) != 2:
                raise MapError(f"{where}: 'run REPO:PATH'")
            e["repo"], e["src"] = source(f[1])
            e["run"] = os.path.join(repos[e["repo"]], e["src"])
        elif word == "local":
            if len(f) != 2:
                raise MapError(f"{where}: 'local RUNNING-PATH'")
            e["run"] = running(f[1], where, remote_ok=True)
        elif word == "build":
            if len(f) not in (3, 5):
                raise MapError(f"{where}: 'build RUNNING-PATH|= REPO:PATH [USER:GROUP MODE]'")
            e["repo"], e["src"] = source(f[2])
            if f[1] == "=":
                if len(f) == 5:
                    raise MapError(f"{where}: an in-place build takes no owner or mode")
                e["run"] = os.path.join(repos[e["repo"]], e["src"])
            else:
                if len(f) != 5:
                    raise MapError(f"{where}: a copied build needs USER:GROUP MODE")
                e["run"] = expand(f[1], home)
                owner_mode(f[3], f[4])
        elif word == "tree" and len(f) == 3 and f[1] == "=":
            e["repo"], e["src"] = source(f[2])
            e["run"] = os.path.join(repos[e["repo"]], e["src"])
        else:  # copy, tree
            if len(f) != 5:
                raise MapError(f"{where}: '{word} RUNNING-PATH REPO:PATH USER:GROUP MODE'")
            e["run"] = running(f[1], where, remote_ok=(word == "copy"))
            e["repo"], e["src"] = source(f[2])
            owner_mode(f[3], f[4])
        e["run"] = running(e["run"], where, remote_ok=word in ("copy", "local"))
        if e["run"] in seen:
            raise MapError(f"{where}: {e['run']} is mapped twice (first at {seen[e['run']]})")
        seen[e["run"]] = where
        entries.append(e)
    builds = {(e["repo"], e["src"]) for e in entries if e["kind"] == "build"}
    for repo, src, _, where in service_checks:
        if (repo, src) not in builds:
            raise MapError(f"{where}: service check needs a mapped build output: {repo}:{src}")
    if station is None:
        raise MapError(f"{name}: no 'station NAME' line")
    if not entries:
        raise MapError(f"{name}: maps no files")
    # a runtime node line: every npm step builds with it, and each node line checks one npm step's dir
    rts = {e["name"]: e for e in entries if e["kind"] == "runtime"}
    for mk in makes:
        if mk["recipe"] == "npm" and "node" in rts:
            mk["runtime"] = rts["node"]
    for nd in node_lines:
        mk = next((x for x in makes if x["recipe"] == "npm" and x["repo"] == nd["repo"]
                   and os.path.normpath(x["args"][0]) == nd["dir"]), None)
        if mk is None:
            raise MapError(f"{nd['line']}: no 'make {nd['repo']} npm {nd['dir']}' line installs its node_modules")
        if "node" not in rts:
            raise MapError(f"{nd['line']}: a node line needs a 'runtime node' line: the node it checks")
        mk["node"] = nd
    mapped = {e["run"] for e in entries} | {pr["run"] for pr in present}
    merged = {}
    for u in units:
        key = (u["scope"], u["unit"])
        m = merged.setdefault(key, {"scope": u["scope"], "unit": u["unit"], "files": [], "job": u["job"]})
        if m["job"] != u["job"]:
            raise MapError(f"{u['line']}: {u['unit']} is named both on a unit line and on a job line")
        mt = re.fullmatch(r"([A-Za-z0-9_-]+):(.+)", u["unit"])
        on = mt.group(1) if mt and mt.group(1) in remotes else None
        if mt and not on:
            raise MapError(f"{u['line']}: {mt.group(1)} is not a declared remote")
        if on and u["scope"] != "system":
            raise MapError(f"{u['line']}: a unit on remote {on} is a system unit")
        for tok in u["tokens"]:
            rm = re.fullmatch(r"([A-Za-z0-9_-]+):(/.*)", tok)
            if rm and rm.group(1) in remotes:
                path = running(tok, u["line"], remote_ok=True)
                if rm.group(1) != on:
                    raise MapError(f"{u['line']}: {tok} is not on the unit's host")
            elif on:
                raise MapError(f"{u['line']}: {tok} is not on remote {on}")
            elif ":" in tok and not tok.startswith(("/", "~")):
                r, sp = tok.split(":", 1)
                if r not in repos:
                    raise MapError(f"{u['line']}: repo {r} is not declared")
                path = os.path.normpath(os.path.join(repos[r], sp))
            else:
                path = os.path.normpath(expand(tok, home))
            if path not in mapped:
                raise MapError(f"{u['line']}: {tok} is not a mapped running file")
            if path not in m["files"]:
                m["files"].append(path)
    for pr in present:
        if pr["run"] in {e["run"] for e in entries}:
            raise MapError(f"{pr['line']}: {pr['run']} is mapped twice")
    for en in enabled:
        if any(r["unit"] == en["unit"] and r["scope"] == en["scope"] for r in retired):
            raise MapError(f"{en['line']}: {en['unit']} is both enabled and retired")
    local_files = {e["run"] for e in entries if e["kind"] == "local"}
    for k in keys:
        if k["run"] not in local_files:
            raise MapError(f"{k['line']}: {k['run']} is not a local line's file: a key line sets a key in the "
                           f"station's own file")
    present_runs = {pr["run"] for pr in present}
    for k in remote_keys:
        if k["run"] not in present_runs:
            raise MapError(f"{k['line']}: {k['run']} is not a present line's file: a remote key is set only in a "
                           f"station-only file")
    return {"station": station, "repos": repos, "entries": entries, "makes": makes, "retired": retired,
            "enabled": enabled, "keys": keys, "remote_keys": remote_keys,
            "units": list(merged.values()), "present": present, "remotes": remotes, "clears": clears,
            "packages": packages, "service_checks": service_checks, "home": home}


# ---- remote hosts ---------------------------------------------------------------------------

class RemoteError(Exception):
    pass


# Runs on the remote, from its argv: stats every file named, hashes only those named for hashing
# (a present-only file is stat'ed, never opened), and reads each unit's state and start.
PROBE_PY = r"""
import base64, grp, hashlib, json, os, pwd, stat, subprocess, sys, time
q = json.loads(base64.b64decode(sys.argv[1]))
out = {"files": {}, "units": {}}
for p in q["stat"] + q["hash"]:
    try:
        st = os.stat(p)
    except OSError:
        out["files"][p] = None
        continue
    try:
        o = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        o = str(st.st_uid)
    try:
        g = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        g = str(st.st_gid)
    d = {"owner": o, "group": g, "mode": stat.S_IMODE(st.st_mode), "mtime": st.st_mtime, "sha256": None}
    if p in q["hash"] and stat.S_ISREG(st.st_mode):
        try:
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            d["sha256"] = h.hexdigest()
        except OSError:
            pass
    out["files"][p] = d
for u in q["units"]:
    try:
        r = subprocess.run(["systemctl", "show", "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic", u],
                           capture_output=True, text=True)
    except OSError:
        out["units"][u] = None
        continue
    kv = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
    mono = kv.get("ActiveEnterTimestampMonotonic", "0")
    start = int(time.time() - (time.monotonic() - int(mono) / 1e6)) if mono.isdigit() and int(mono) else None
    out["units"][u] = None if r.returncode or "ActiveState" not in kv else [kv["ActiveState"], start]
print(json.dumps(out))
"""


class Remote:
    """A host the deploy reaches over ssh as the station's helpers do (the map's remote line). It
    reads in one probe per run and writes through sudo -n."""

    sudo = ["sudo", "-n"]

    def __init__(self, name, env, host_var, opts_var):
        self.name, self.env, self.host_var, self.opts_var = name, env, host_var, opts_var
        self.argv = None  # the command that runs one shell command string there (set on first use)
        self.hash_paths, self.stat_paths, self.units = set(), set(), set()
        self.cache = None

    def login(self):
        if self.argv is None:
            r = subprocess.run(["bash", "-c", 'source "$1" >/dev/null || exit 2; printf "%s\\0%s" "${!2:-}" "${!3:-}"',
                                "_", self.env, self.host_var, self.opts_var], capture_output=True, text=True)
            host, _, opts = r.stdout.partition("\0")
            if r.returncode != 0 or not host:
                raise RemoteError(f"remote {self.name}: {self.host_var} is not set in {self.env}")
            # as draws-send builds it: its options, then the settings file's, split on spaces
            self.argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *opts.split(), host]
        return self.argv

    def run(self, words, data=None):
        return subprocess.run(self.login() + [" ".join(shlex.quote(w) for w in words)], input=data,
                              capture_output=True)

    def probe(self):
        if self.cache is None:
            q = base64.b64encode(json.dumps({"hash": sorted(self.hash_paths), "stat": sorted(self.stat_paths),
                                             "units": sorted(self.units)}).encode()).decode()
            try:
                r = self.run(["python3", "-I", "-c", PROBE_PY, q])
                if r.returncode != 0:
                    raise RemoteError(f"remote {self.name}: the probe failed: "
                                      f"{r.stderr.decode(errors='replace').strip()[-300:]}")
                self.cache = json.loads(r.stdout)
            except (RemoteError, ValueError) as ex:
                self.cache = {"error": str(ex), "files": {}, "units": {}}
        return self.cache

    def file(self, path):
        return self.probe()["files"].get(path)

    def sha256(self, path):
        if path not in self.hash_paths:
            raise RemoteError(f"remote {self.name}: {path} is not mapped to be hashed")
        f = self.file(path)
        return f and f["sha256"]

    def stat(self, path):
        f = self.file(path)
        return (f["owner"], f["group"], f["mode"]) if f else None

    def mtime(self, path):
        f = self.file(path)
        return f["mtime"] if f else None

    def unit_start(self, unit):
        u = self.probe()["units"].get(unit)
        return tuple(u) if u else None

    def install(self, path, data, owner, group, mode, bak):
        r = self.run(self.sudo + ["python3", "-I", "-c", INSTALL_PY, path, owner or "-", group or "-",
                                  f"{mode:o}", bak or "-"], data)
        self.cache = None
        if r.returncode != 0:
            raise RuntimeError(f"remote {self.name}: writing {path}: {r.stderr.decode(errors='replace').strip()}")

    def key(self, op, path, key, value=None, bak=None):
        """The one allow-listed key (REMOTE_KEYS) in a station-only file there, through sudo -n, as a write is: op
        check reads it, set writes it (VALUE), keeping BAK beside the file with its owner and mode, and reads it back.
        The file's content never leaves the remote: {"old", "new", "sha_before", "sha_after"} comes back, the values
        whole numbers. RemoteError when sudo -n is refused, the file is not there, or it has not exactly one KEY=
        line."""
        r = self.run(self.sudo + ["python3", "-I", "-c", KEY_PY, op, path, key, value or "-", bak or "-"])
        if op == "set":
            self.cache = None
        try:
            out = json.loads(r.stdout)
        except ValueError:
            out = None
        if r.returncode != 0 or not isinstance(out, dict) or "error" in out:
            why = (out or {}).get("error") if isinstance(out, dict) else None
            raise RemoteError(f"remote {self.name}: {key} in {path}: "
                              f"{why or r.stderr.decode(errors='replace').strip()[-300:] or 'no answer'}")
        return {k: out.get(k) for k in ("old", "new", "sha_before", "sha_after")}

    def sha256_root(self, path):
        """sha256 of a file there, read through sudo -n, for --fresh's same-or-write check of a bare file; None when
        it is not there or cannot be read. The hash is compared there and then, never recorded."""
        r = self.run(self.sudo + ["sha256sum", "--", path])
        out = r.stdout.decode(errors="replace").split()
        return out[0] if r.returncode == 0 and out else None

    def restart(self, unit):
        """Restart a unit there (deploy_station.sh --fresh restarts what verify would name)."""
        r = self.run(self.sudo + ["systemctl", "restart", unit])
        self.cache = None
        if r.returncode != 0:
            raise RuntimeError(f"remote {self.name}: restart {unit}: {r.stderr.decode(errors='replace').strip()[-300:]}")

    def daemon_reload(self):
        r = self.run(self.sudo + ["systemctl", "daemon-reload"])
        if r.returncode != 0:
            raise RuntimeError(f"remote {self.name}: daemon-reload: {r.stderr.decode(errors='replace').strip()}")


REMOTES = {}
REMOTE_UNIT_DIR = "/etc/systemd/system/"  # a deploy that changes a file here on a remote reloads its systemd


def open_remotes(m):
    """Make the map's remotes, and tell each which of its files to hash, which only to stat, and
    which units to read."""
    REMOTES.clear()
    for r in m.get("remotes", {}).values():
        REMOTES[r["name"]] = Remote(r["name"], r["env"], r["host_var"], r["opts_var"])
    for e in m["entries"]:
        rem, p = on_remote(e["run"])
        if rem:
            # a bare file is stat'ed only: never hashed, as here (its hash would fingerprint its values)
            (rem.stat_paths if e["kind"] == "bare" else rem.hash_paths).add(p)
    for pr in m.get("present", []):
        rem, p = on_remote(pr["run"])
        if rem:
            rem.stat_paths.add(p)
    for u in m.get("units", []):
        rem, unit = on_remote(u["unit"])
        if rem:
            rem.units.add(unit)
    return REMOTES


def on_remote(name):
    """(the Remote, the path or unit on it) for NAME:REST on a known remote, else (None, name)."""
    head, sep, rest = name.partition(":")
    if sep and head in REMOTES:
        return REMOTES[head], rest
    return None, name


# ---- reading files --------------------------------------------------------------------------

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    """sha256 of a file, by sudo -n when this user cannot read it. None when it cannot be read."""
    rem, rp = on_remote(path)
    if rem:
        return rem.sha256(rp)
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except PermissionError:
        r = subprocess.run(["sudo", "-n", "sha256sum", "--", path], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout:
            return r.stdout.split()[0]
        return None
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def file_mtime(path):
    rem, rp = on_remote(path)
    if rem:
        return rem.mtime(rp)
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def file_stat(path):
    """(owner, group, mode) of a file, or None. Symlinks are followed, as a service's exec is."""
    rem, rp = on_remote(path)
    if rem:
        return rem.stat(rp)
    try:
        st = os.stat(path)
    except OSError:
        return None
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        owner = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return owner, group, stat.S_IMODE(st.st_mode)


def git(repo, *args, binary=False):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if r.returncode != 0:
        return None
    return r.stdout if binary else r.stdout.decode().strip()


class Checkout:
    """One repo's checkout: its HEAD and HEAD's blobs. rev: another commit to read instead of HEAD (--fresh
    checks a deploy against the commit it is about to move the checkout to; tools/fresh_station.py)."""

    def __init__(self, path, rev="HEAD"):
        self.path = path
        self.head = git(path, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
        # base: the commit the working tree is at. It differs from head only when a deploy is checked against a
        # commit the checkout has not moved to yet; the working tree's files are then base's, not head's.
        self.base = self.head if rev == "HEAD" else git(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        self.station_files = {}
        self.preserved_dirs = set()
        self._tree = None
        self._base_tree = None

    def tree(self):
        """{relpath: blob sha1} of HEAD, regular files and symlinks."""
        if self._tree is None:
            self._tree = {}
            out = git(self.path, "ls-tree", "-r", "-z", self.head, binary=True) if self.head else None
            for rec in (out or b"").split(b"\0"):
                if not rec:
                    continue
                meta, p = rec.split(b"\t", 1)
                mode, typ, obj = meta.split()
                if typ == b"blob":
                    self._tree[p.decode()] = obj.decode()
        return self._tree

    def blob(self, src):
        """Station input bytes or a source from the target commit, if tracked."""
        obj = self.tree().get(src)
        if src in self.station_files:
            data = self.station_files[src]
        elif src in sf.FILES:
            try:
                source = sf.resolve(src, self.path)
            except FileNotFoundError:
                if not obj:
                    raise
                source = None  # only present in the incoming Git commit
            if obj and (source is None or source == sf.Path(self.path, src)):
                data = git(self.path, "cat-file", "blob", obj, binary=True)
            else:
                data = source.read_bytes()
        elif obj is None:
            return None
        else:
            data = git(self.path, "cat-file", "blob", obj, binary=True)
        # Deploy and verify must hash exactly the bytes installed. During --fresh the
        # target commit (including its config) may only exist in the incoming bundle.
        if src.startswith("deploy/units/") and data and b"{{" in data:
            config = self.blob(CONFIG)
            if not config:
                raise MapError(f"{src} needs {CONFIG} at {self.head}")
            return render(data.decode(), json.loads(config)).encode()
        return data

    def blob_sha256(self, src):
        b = self.blob(src)
        return None if b is None else sha256_bytes(b)

    def working_sha256(self, src):
        """The sha256 the working tree's src must have to be clean: its blob at base (None: base does not
        track it, so the working tree must not hold it either)."""
        if self.base == self.head:
            return self.blob_sha256(src)
        if self._base_tree is None:
            self._base_tree = Checkout(self.path, self.base).tree() if self.base else {}
        obj = self._base_tree.get(src)
        return None if obj is None else sha256_bytes(git(self.path, "cat-file", "blob", obj, binary=True))

    def holds_dir(self, d):
        """A target directory, an untracked side-load, or a directory restored by the public switch."""
        pre = d.rstrip("/") + "/"
        if any(p.startswith(pre) for p in self.tree()):
            return True
        if not os.path.isdir(os.path.join(self.path, d)):
            return False
        if self.base == self.head or d in self.preserved_dirs:
            return True
        if self._base_tree is None:
            self._base_tree = Checkout(self.path, self.base).tree() if self.base else {}
        return not any(p.startswith(pre) for p in self._base_tree)


def applicable(m, checkouts, out=None):
    """The map without its `when REPO:DIR` lines whose DIR is not in the checkout, each named on out."""
    def there(x):
        return "when" not in x or checkouts[x["when"][0]].holds_dir(x["when"][1])
    gone = [x for x in m.get("makes", []) + m["entries"] if not there(x)]
    if not gone:
        return m
    for x in gone:
        what = f"make {make_label(x)}" if "recipe" in x else f"build {x['run']}"
        print(f"SKIPPED {what}: {':'.join(x['when'])} is not in the checkout ({x['line']})", file=out)
    return dict(m, makes=[x for x in m.get("makes", []) if there(x)], entries=[x for x in m["entries"] if there(x)])


def walk_files(root):
    """Every regular file under root, as relative paths, sorted."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs.sort()
        for f in files:
            p = os.path.join(d, f)
            if os.path.isfile(p):
                out.append(os.path.relpath(p, root))
    return sorted(out)


# ---- a runtime the deploy supplies (docs/deploy-station.md, "The deploy-owned runtime") -------
#
# runtime NAME DIR REPO:PIN: the pin file names one release tarball (version, file, sha256, url).
# The station never downloads it. A deploy from saga (deploy_station.sh --ssh) fetches it into
# saga's cache, checks it against the pin and sends it on the ssh stdin after the helper; the
# station checks it against its own checkout's pin and unpacks it into DIR/<the file's stem>,
# keyed by version, with RUNTIME_MARK beside it. An installed version is not sent again, and an
# older one is never removed.

RUNTIME_MARK = ".deploy-runtime.json"
RUNTIME_SUFFIXES = (".tar.xz", ".tar.gz")
# the search path of a systemd unit that sets no PATH (systemd-path search-binaries-default, systemd 255)
SYSTEMD_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"


class PinError(Exception):
    pass


def read_pin(text, where="pin"):
    """{version, file, sha256, url, stem} from a pin file: one 'KEY VALUE' line each, # comments."""
    keys = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        f = line.split()
        if len(f) != 2 or f[0] not in ("version", "file", "sha256", "url") or f[0] in keys:
            raise PinError(f"{where}:{n}: 'version V', 'file F', 'sha256 HEX' and 'url URL', once each")
        keys[f[0]] = f[1]
    missing = [k for k in ("version", "file", "sha256", "url") if k not in keys]
    if missing:
        raise PinError(f"{where}: no {', '.join(missing)}")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", keys["version"]):
        raise PinError(f"{where}: version must be vMAJOR.MINOR.PATCH, got {keys['version']}")
    if not re.fullmatch(r"[0-9a-f]{64}", keys["sha256"]):
        raise PinError(f"{where}: sha256 must be 64 lower-case hex")
    if "/" in keys["file"] or not keys["file"].endswith(RUNTIME_SUFFIXES):
        raise PinError(f"{where}: file must be a bare {' or '.join(RUNTIME_SUFFIXES)} name")
    if not keys["url"].startswith("https://") or not keys["url"].endswith("/" + keys["file"]):
        raise PinError(f"{where}: url must be https and end in /{keys['file']}")
    keys["stem"] = keys["file"][:-len(".tar.xz")]
    if keys["version"] not in keys["stem"].split("-"):
        raise PinError(f"{where}: file {keys['file']} does not name version {keys['version']}")
    return keys


def runtime_pin(e, checkouts):
    """(pin, None) for a runtime line, read from its checkout at HEAD, or (None, why not)."""
    co = checkouts.get(e["repo"])
    data = co.blob(e["src"]) if co is not None and co.head else None
    if data is None:
        return None, f"pin {e['repo']}:{e['src']} is not tracked at HEAD"
    try:
        return read_pin(data.decode(), f"{e['repo']}:{e['src']}"), None
    except (PinError, UnicodeDecodeError) as ex:
        return None, str(ex)


def runtime_dir(e, pin):
    return os.path.join(e["run"], pin["stem"])


def runtime_bin(e, pin):
    """The runtime's own program: DIR/<stem>/bin/NAME (bin/node)."""
    return os.path.join(runtime_dir(e, pin), "bin", e["name"])


def runtime_mark(e, pin):
    try:
        d = json.loads(read_bytes(os.path.join(runtime_dir(e, pin), RUNTIME_MARK)))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def runtime_state(e, pin):
    """None when DIR/<stem> holds the pin's tarball as a deploy unpacked it; otherwise why not."""
    mk = runtime_mark(e, pin)
    if mk is None:
        return (f"{e['name']} {pin['version']} is not installed at {runtime_dir(e, pin)}: a deploy from saga "
                f"(deploy_station.sh --ssh) sends it; the station never downloads it")
    if mk.get("sha256") != pin["sha256"]:
        return (f"{runtime_dir(e, pin)} was unpacked from a tarball with sha256 {short(mk.get('sha256'))}, "
                f"the pin says {short(pin['sha256'])}")
    return None


def install_runtime(e, pin, data, stamp):
    """Unpack the pin's tarball (checked again here) into DIR/<stem>: staged beside it, marked, then
    renamed into place. Anything already at DIR/<stem> is kept as .bak-deploy-<UTC>."""
    have = sha256_bytes(data)
    if have != pin["sha256"]:
        raise RuntimeError(f"{pin['file']}: sha256 {have}, the pin says {pin['sha256']}")
    final = runtime_dir(e, pin)
    stage = f"{final}.deploy-new-{stamp}"
    os.makedirs(stage)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        for x in tf.getmembers():
            if x.name != pin["stem"] and not x.name.startswith(pin["stem"] + "/"):
                raise RuntimeError(f"{pin['file']}: {x.name} is outside {pin['stem']}/; nothing installed")
        tf.extractall(stage, filter="data")
    prog = os.path.join(stage, pin["stem"], "bin", e["name"])
    if not os.path.isfile(prog):
        raise RuntimeError(f"{pin['file']}: no bin/{e['name']} in it; nothing installed (staged at {stage})")
    mark = {"name": e["name"], "version": pin["version"], "file": pin["file"], "sha256": pin["sha256"],
            "url": pin["url"], "bin_sha256": sha256_file(prog),
            "installed_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with open(os.path.join(stage, pin["stem"], RUNTIME_MARK), "w") as fh:
        fh.write(json.dumps(mark, indent=1) + "\n")
    if os.path.lexists(final):
        os.rename(final, f"{final}.bak-deploy-{stamp}")
    os.rename(os.path.join(stage, pin["stem"]), final)
    os.rmdir(stage)
    return final


# ---- the node line: what a unit runs with the runtime's node ----------------------------------

def _parts(v):
    """[major, minor, patch] as far as given ('20' -> [20], '1.x' -> [1]); None when unreadable."""
    mt = re.fullmatch(r"v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?(?:-[0-9A-Za-z.-]+)?", v)
    if not mt:
        return None
    out = []
    for g in mt.groups():
        if g is None or not g.isdigit():
            break
        out.append(int(g))
    return out


def satisfies(version, rng):
    """Whether version (v22.23.5) meets an npm engines range: || alternatives of space-separated
    comparators (>=, >, <=, <, =, ^, ~, X, X.Y, X.x, *). None when the range cannot be read."""
    have = _parts(version)
    if have is None or len(have) != 3:
        return None
    for alt in rng.split("||"):
        alt = alt.strip()
        if alt in ("", "*", "x", "X"):
            return True
        toks = re.findall(r"\s*(>=|<=|>|<|=|\^|~)?\s*([^\s<>=^~]+)", alt)
        if re.sub(r"\s*(>=|<=|>|<|=|\^|~)?\s*([^\s<>=^~]+)", "", alt).strip():
            return None
        ok = True
        for op, v in toks:
            p = _parts(v)
            if p is None:
                return None
            k, lo = len(p), p + [0] * (3 - len(p))
            if op == ">=":
                good = have >= lo
            elif op == ">":
                good = have[:k] > p
            elif op == "<":
                good = have < lo
            elif op == "<=":
                good = have[:k] <= p
            elif op == "^":
                i = next((j for j, x in enumerate(lo[:max(k, 1)]) if x), max(k, 1) - 1)
                hi = lo[:i] + [lo[i] + 1] + [0] * (2 - i)
                good = lo <= have < hi
            elif op == "~":
                hi = [lo[0], lo[1] + 1, 0] if k >= 2 else [lo[0] + 1, 0, 0]
                good = lo <= have < hi
            else:  # = or a bare (partial) version
                good = have[:k] == p
            ok = ok and good
        if ok and toks:
            return True
    return False


def lock_closure(lock, names):
    """{lockfile key: entry} for the named packages and every package they depend on, resolved as
    npm resolves: KEY/node_modules/DEP, then each enclosing node_modules. Optional dependencies
    (a platform's own builds) are not followed."""
    pk = lock.get("packages") or {}
    out, todo = {}, [f"node_modules/{n}" for n in names]
    while todo:
        k = todo.pop()
        if k in out or k not in pk:
            continue
        out[k] = pk[k]
        for dep in pk[k].get("dependencies") or {}:
            base = k
            while True:
                cand = f"{base}/node_modules/{dep}" if base else f"node_modules/{dep}"
                if cand in pk:
                    todo.append(cand)
                    break
                if not base:
                    break
                i = base.rfind("/node_modules/")
                base = base[:i] if i >= 0 else ""
    return out


def node_version(prog):
    """What `prog --version` prints (v22.23.5), or None when it does not run."""
    try:
        r = subprocess.run([prog, "--version"], capture_output=True, text=True, timeout=60,
                           env={"PATH": f"{os.path.dirname(prog)}:{SYSTEMD_PATH}"})
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def node_problems(mk, checkouts, live=True):
    """(path, reason) for each way a node line's npm directory cannot run under the runtime's node:
    the pin's version against every engines.node in the named packages' closure (package-lock.json);
    with live, also the installed node and npx, and every installed package against the lockfile."""
    nd, rt = mk["node"], mk["runtime"]
    src = make_dirs(mk, checkouts)[0]
    lockp = os.path.join(src, "package-lock.json")
    pin, why = runtime_pin(rt, checkouts)
    if pin is None:
        return [(rt["run"], why)]
    try:
        lock = json.loads(read_bytes(lockp))
    except (OSError, ValueError) as ex:
        return [(lockp, f"cannot be read: {ex}")]
    pk, out = lock.get("packages") or {}, []
    for n in nd["packages"]:
        if f"node_modules/{n}" not in pk:
            out.append((lockp, f"has no {n} ({nd['line']} names it)"))
    need = lock_closure(lock, nd["packages"])
    for k, ent in sorted(need.items()):
        eng = ent.get("engines")
        rng = eng.get("node") if isinstance(eng, dict) else None
        if not rng:
            continue
        ok = satisfies(pin["version"], rng)
        if ok is None:
            out.append((lockp, f"{k}: engines.node '{rng}' cannot be read"))
        elif not ok:
            out.append((runtime_dir(rt, pin), f"{rt['name']} {pin['version']} does not meet "
                                              f"{k[len('node_modules/'):]}'s engines.node '{rng}'"))
    if not live:
        return out
    prog = runtime_bin(rt, pin)
    v = node_version(prog)
    if v is None:
        out.append((prog, f"does not run ({os.path.basename(prog)} --version)"))
    elif v != pin["version"]:
        out.append((prog, f"reports {v}, the pin says {pin['version']}"))
    for tool in ("npm", "npx"):
        p = os.path.join(os.path.dirname(prog), tool)
        if not os.access(p, os.X_OK):
            out.append((p, "missing or not executable"))
    for k, ent in sorted(pk.items()):
        if not k.startswith("node_modules/") or ent.get("link"):
            continue
        d = os.path.join(src, k)
        try:
            have = json.loads(read_bytes(os.path.join(d, "package.json"))).get("version")
        except FileNotFoundError:
            have = None
        except (OSError, ValueError, AttributeError):
            have = "unreadable"
        if have is None:
            if k in need:
                out.append((d, "not installed (npm ci from package-lock.json has not run here)"))
        elif have != ent.get("version"):
            out.append((d, f"installed {have}, package-lock.json says {ent.get('version')}"))
    return out


# ---- a deploy from saga over ssh: the helper, then the runtimes, on one stdin ------------------

# Runs on the station as `python3 -I -c BOOT ARGS`: reads the helper's length and the helper, and runs
# it; the helper (--runtime-stdin) then reads the runtimes from the rest of stdin (read_payloads).
BOOT = ("import sys;f=sys.stdin.buffer;n=int(f.readline());s=f.read(n);"
        "assert len(s)==n,'deploy_station: the helper arrived short';sys.argv[0]='deploy_station.py';"
        "exec(compile(s,'deploy_station.py','exec'),{'__name__':'__main__','__file__':'deploy_station.py'})")

# Runs on the station: the sha256 recorded beside an installed runtime version, or null.
PROBE_RUNTIME = r"""
import json, os, sys
base, stem, home = sys.argv[1], sys.argv[2], sys.argv[3] or os.path.expanduser("~")
if base == "~" or base.startswith("~/"):
    base = os.path.join(home, base[2:])
try:
    with open(os.path.join(base, stem, ".deploy-runtime.json")) as fh:
        d = json.load(fh)
except (OSError, ValueError):
    d = None
print(json.dumps(d.get("sha256") if isinstance(d, dict) else None))
"""


def frame_stream(helper, payloads):
    """What a deploy over ssh writes to the station's stdin: the helper's length and bytes, one JSON
    line naming each payload (name, sha256, size), then the payloads in that order."""
    head = {"payloads": [{"name": n, "sha256": sha256_bytes(b), "size": len(b)} for n, b in payloads]}
    return (b"%d\n" % len(helper) + helper + json.dumps(head).encode() + b"\n"
            + b"".join(b for _, b in payloads))


def read_payloads(fh):
    """{name: bytes} from the stream after the helper. Refuses a short payload, one whose sha256 is
    not its header's, and bytes after the last one."""
    try:
        head = json.loads(fh.readline() or b"null")
        items = head["payloads"]
    except (ValueError, TypeError, KeyError):
        raise ValueError("no payload header after the helper") from None
    out = {}
    for p in items:
        b = fh.read(p["size"])
        if len(b) != p["size"]:
            raise ValueError(f"payload {p['name']}: {len(b)} of {p['size']} bytes arrived")
        if sha256_bytes(b) != p["sha256"]:
            raise ValueError(f"payload {p['name']}: sha256 {sha256_bytes(b)}, its header says {p['sha256']}")
        out[p["name"]] = b
    if fh.read(1):
        raise ValueError("bytes after the last payload")
    return out


def ssh_argv(host, command):
    """ssh to the station as deploy_station.sh --ssh does, running command there."""
    return ["ssh", "-o", "BatchMode=yes", host, command]


def fetch_runtime(pin, cache, out, url=None, dry=False):
    """The pin's tarball in cache, fetched when absent, and its sha256 checked against the pin before
    anything uses it. A cached file that does not match refuses (it is left as it is); a fetched one
    that does not match is kept as FILE.bad-<UTC> and refuses. Returns its path, or None on a dry
    run that would fetch."""
    path = os.path.join(cache, pin["file"])
    if os.path.exists(path):
        have = sha256_file(path)
        if have != pin["sha256"]:
            raise RuntimeError(f"cached {path} has sha256 {have}, the pin says {pin['sha256']}: nothing "
                               f"was sent; move it aside and deploy again to fetch it")
        return path
    if dry:
        print(f"WOULD FETCH {url or pin['url']} into {cache}", file=out)
        return None
    os.makedirs(cache, exist_ok=True)
    part = f"{path}.part-{os.getpid()}"
    with urllib.request.urlopen(url or pin["url"], timeout=60) as r, open(part, "wb") as fh:
        shutil.copyfileobj(r, fh)
    have = sha256_file(part)
    if have != pin["sha256"]:
        bad = f"{path}.bad-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        os.rename(part, bad)
        raise RuntimeError(f"fetched {url or pin['url']} has sha256 {have}, the pin says {pin['sha256']}: "
                           f"kept as {bad}; nothing was sent")
    os.rename(part, path)
    print(f"FETCHED {pin['file']} (sha256 {have}, the pin's)", file=out)
    return path


def saga_runtimes(m, source):
    """[(runtime entry, pin)] for the map's runtime lines, each pin read at HEAD of source: the
    checkout deploy_station.sh runs from."""
    co, out = Checkout(source), []
    for e in m["entries"]:
        if e["kind"] == "runtime":
            pin, why = runtime_pin(e, {e["repo"]: co})
            if pin is None:
                raise RuntimeError(f"{e['line']}: {why} in {source}")
            out.append((e, pin))
    return out


def ssh_deploy(map_text, map_name, host, dry, extra, cache, source, out=sys.stdout):
    """A deploy run on host over ssh, from here. Each runtime the station does not have at the pin's
    sha256 is fetched into cache, checked, and sent on the ssh stdin after the helper; the
    station's own deploy then checks it against its checkout's pin and unpacks it."""
    m = parse_map(map_text, "/nonexistent-home", map_name)  # only runtime lines are read here
    home = extra[extra.index("--home") + 1] if "--home" in extra else ""
    payloads = []
    try:
        for e, pin in saga_runtimes(m, source):
            r = subprocess.run(ssh_argv(host, shlex.join(["python3", "-I", "-c", PROBE_RUNTIME, e["dir_token"],
                                                           pin["stem"], home])),
                               capture_output=True, text=True, stdin=subprocess.DEVNULL)
            try:
                there = json.loads(r.stdout) if r.returncode == 0 else ValueError
            except ValueError:
                there = ValueError
            if there is ValueError:
                raise RuntimeError(f"cannot read {e['name']}'s directory on {host}: {r.stderr.strip()[-300:]}")
            if there == pin["sha256"]:
                print(f"RUNTIME {e['name']} {pin['version']}: already on {host}, not sent", file=out)
                continue
            path = fetch_runtime(pin, cache, out, dry=dry)
            if dry:
                print(f"WOULD SEND {pin['file']} to {host}", file=out)
                continue
            data = read_bytes(path)
            if sha256_bytes(data) != pin["sha256"]:  # the cache changed under us: nothing unverified goes
                raise RuntimeError(f"{path} changed after its check; nothing was sent")
            payloads.append((e["name"], data))
            print(f"SENDING {pin['file']} ({len(data)} bytes, sha256 {short(pin['sha256'])}) to {host}", file=out)
    except (RuntimeError, OSError, urllib.error.URLError) as ex:
        print(f"REFUSED {ex}", file=out)
        print(f"deploy {m['station']}: refused on saga, nothing was sent", file=out)
        return 1
    helper = sf.bundled_helper()
    cmd = ["python3", "-I", "-c", BOOT, "deploy", "--map-b64", base64.b64encode(map_text.encode()).decode(),
           "--map-name", map_name, "--runtime-stdin"] + (["--dry-run"] if dry else []) + list(extra)
    out.flush()
    r = subprocess.run(ssh_argv(host, shlex.join(cmd)), input=frame_stream(helper, payloads))
    return r.returncode


# ---- the expected state ---------------------------------------------------------------------

def plan(m, checkouts):
    """Expand the map into one row per running file: kind, run, repo, src, source_path,
    want_sha (the checkout's sha256 or None for local), owner, group, mode, and a problem
    string when the checkout cannot supply the file."""
    rows = []
    copies = {e["run"] for e in m["entries"] if e["kind"] == "copy"}
    for e in m["entries"]:
        co = checkouts.get(e["repo"]) if e["repo"] else None
        base = {"kind": e["kind"], "repo": e["repo"], "owner": e["owner"], "group": e["group"],
                "mode": e["mode"], "entry": e}
        if e["kind"] == "local":
            rows.append(dict(base, run=e["run"], src=None, source_path=None, want=None, problem=None))
        elif e["kind"] == "bare":  # never read: by name, owner and mode only
            rows.append(dict(base, run=e["run"], src=e["src"], source_path=None, want=None, problem=None))
        elif e["kind"] in ("copy", "run"):
            sp = os.path.join(co.path, e["src"])
            want = co.blob_sha256(e["src"]) if co.head else None
            prob = None if want else (f"not tracked at {e['repo']} HEAD" if co.head
                                      else f"{co.path} is not a git checkout")
            rows.append(dict(base, run=e["run"], src=e["src"], source_path=sp, want=want, problem=prob))
        elif e["kind"] == "build":
            sp = os.path.join(co.path, e["src"])
            want = sha256_file(sp)
            rows.append(dict(base, run=e["run"], src=e["src"], source_path=sp, want=want,
                             problem=None if want else f"no build output at {sp}"))
        elif e["kind"] == "runtime":
            # one row: the runtime's program, as the deploy unpacked it (its sha256 in RUNTIME_MARK)
            pin, why = runtime_pin(e, checkouts)
            if pin is None:
                rows.append(dict(base, run=os.path.join(e["run"], e["name"]), src=e["src"], source_path=None,
                                 want=None, problem=why))
                continue
            state = runtime_state(e, pin)
            rows.append(dict(base, run=runtime_bin(e, pin), src=e["src"], source_path=None,
                             want=None if state else runtime_mark(e, pin).get("bin_sha256"), problem=state))
        else:  # tree
            sdir = os.path.join(co.path, e["src"])
            if not os.path.isdir(sdir):
                rows.append(dict(base, run=e["run"], src=e["src"], source_path=sdir, want=None,
                                 problem=f"no build output directory at {sdir}", tree_root=e["run"]))
                continue
            for rel in walk_files(sdir):
                if os.path.join(e["run"], rel) in copies:  # in-place tree with a separately mapped file
                    continue
                rows.append(dict(base, run=os.path.join(e["run"], rel), src=os.path.join(e["src"], rel),
                                 source_path=os.path.join(sdir, rel),
                                 want=sha256_file(os.path.join(sdir, rel)), problem=None,
                                 tree_root=e["run"]))
    return rows


def open_checkouts(m):
    return {name: Checkout(path) for name, path in m["repos"].items()}


def host_check(m, skip):
    if skip:
        return None
    me = socket.gethostname().split(".")[0]
    if me != m["station"]:
        return f"this host is {me}, the map is for {m['station']}"
    return None


def map_sha(text):
    return sha256_bytes(text.encode())


def manifest_id(files):
    """sha256 of the sorted file list with hashes: one "SHA256  RUNNING-PATH\n" line per file,
    sorted by running path, UTF-8. The same running files at the same hashes give the same id."""
    rows = sorted((f["running_path"], f["sha256"] or "-") for f in files)  # "-": a bare file, by name only
    return sha256_bytes("".join(f"{h}  {p}\n" for p, h in rows).encode())


# ---- verify ---------------------------------------------------------------------------------

PROC = "/proc"
ENABLED = {"enabled", "enabled-runtime", "linked", "linked-runtime", "alias"}
ACTIVE = {"active", "activating", "reloading", "deactivating"}


def running_exes(paths):
    """{running path: [(pid, sha256 of what the process runs, replaced)]} for every process whose
    executable is one of paths. A process keeps the binary it started with: replaced is True when
    the kernel marks the file " (deleted)", and the sha256 is read through PROC/PID/exe, so it is
    the old build's. Another user's process is read by sudo -n; one whose link cannot be read is left out.
    A process that exits between reading its link and hashing it is left out (#106): a short-lived
    decoder is not a stale build. A live process whose exe cannot be hashed keeps a sha256 of None,
    so verify still names it."""
    out, targets, denied = {}, {}, []
    for pid in os.listdir(PROC):
        if not pid.isdigit():
            continue
        link = os.path.join(PROC, pid, "exe")
        try:
            targets[pid] = os.readlink(link)
        except PermissionError:
            denied.append(link)
        except OSError:
            continue
    if denied:  # one sudo call for every process this user cannot read; one that exits meanwhile is skipped
        r = subprocess.run(["sudo", "-n", "stat", "-c", "%N", "--", *denied], capture_output=True, text=True)
        for ln in r.stdout.splitlines():
            mt = re.fullmatch(r"'(.*?)/(\d+)/exe' -> '(.*)'", ln)
            if mt:
                targets[mt.group(2)] = mt.group(3)
    for pid, target in targets.items():
        link = os.path.join(PROC, pid, "exe")
        replaced = target.endswith(" (deleted)")
        base = target[:-len(" (deleted)")] if replaced else target
        if base in paths:
            sha = sha256_file(link)
            if sha is None and process_gone(pid):
                continue
            out.setdefault(base, []).append((int(pid), sha, replaced))
    return out


def process_gone(pid):
    """True when process pid has exited: no PROC/PID/stat, or its state is Z (a zombie not yet
    reaped) or X (dead). The stat file is world-readable, so another user's process needs no sudo."""
    try:
        with open(os.path.join(PROC, str(pid), "stat"), "rb") as fh:
            stat_line = fh.read()
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    fields = stat_line.rpartition(b")")[2].split()
    return bool(fields) and fields[0] in (b"Z", b"X")


def unit_start(scope, unit):
    """(ActiveState, start as unix seconds or None) of a unit, or None when systemd cannot be asked.

    The start comes from ActiveEnterTimestampMonotonic, as now less the time since then. The
    wall-clock ActiveEnterTimestamp is the clock systemd had at the start, and a host with no RTC
    (the DRAWS Pi) starts its units before chrony sets the clock: those stamps are days off."""
    rem, ru = on_remote(unit)
    if rem:
        return rem.unit_start(ru)
    cmd = ["systemctl"] + (["--user"] if scope == "user" else []) + [
        "show", "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic", unit]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=user_env() if scope == "user" else None)
    except OSError:
        return None
    if r.returncode != 0:
        return None
    kv = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
    if "ActiveState" not in kv:
        return None
    mono = kv.get("ActiveEnterTimestampMonotonic", "0")
    start = int(time.time() - (time.monotonic() - int(mono) / 1e6)) if mono.isdigit() and int(mono) else None
    return kv["ActiveState"], start


RUNNING = {"activating", "active", "reloading", "deactivating"}


def job_start(scope, unit):
    """(ActiveState, when it last left inactive, as unix seconds, or None) of an on-demand unit, or
    None when systemd cannot be asked. A oneshot that is running is 'activating' and has no
    ActiveEnterTimestamp yet: InactiveExitTimestampMonotonic is its start."""
    cmd = ["systemctl"] + (["--user"] if scope == "user" else []) + [
        "show", "-p", "ActiveState", "-p", "InactiveExitTimestampMonotonic", unit]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=user_env() if scope == "user" else None)
    except OSError:
        return None
    if r.returncode != 0:
        return None
    kv = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
    if "ActiveState" not in kv:
        return None
    mono = kv.get("InactiveExitTimestampMonotonic", "0")
    start = int(time.time() - (time.monotonic() - int(mono) / 1e6)) if mono.isdigit() and int(mono) else None
    return kv["ActiveState"], start


def unit_check(u, start_of=None):
    """verify's check of one unit or job line of the map: (what, state, start, changed). what is
    'unasked' (systemd cannot be asked), 'idle' (a job not running: it reads its files when it
    starts), 'down' (a unit not running) or 'running'; changed lists (file, mtime) for each file it
    runs from that changed after it started, so it runs the old one until it restarts. start_of
    (scope, unit, job) gives (ActiveState, start); --fresh (tools/fresh_station.py) passes its own."""
    if start_of is None:
        st = (job_start if u.get("job") else unit_start)(u["scope"], u["unit"])
    else:
        st = start_of(u["scope"], u["unit"], bool(u.get("job")))
    if st is None:
        return "unasked", None, None, []
    state, start = st
    if u.get("job") and (state not in RUNNING or start is None):
        return "idle", state, start, []
    if not u.get("job") and (state != "active" or start is None):
        return "down", state, start, []
    changed = []
    for f in u["files"]:
        mt = file_mtime(f)
        if mt is not None and mt >= start + 1:  # a missing file is named elsewhere
            changed.append((f, mt))
    return "running", state, start, changed


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unit_state(scope, unit):
    """(is-enabled, is-active) of a unit as systemctl answers them, or None when it cannot answer."""
    cmd = ["systemctl"] + (["--user"] if scope == "user" else [])
    env = user_env() if scope == "user" else None
    try:
        en = subprocess.run(cmd + ["is-enabled", unit], capture_output=True, text=True, env=env)
        ac = subprocess.run(cmd + ["is-active", unit], capture_output=True, text=True, env=env)
    except OSError:
        return None
    e, a = en.stdout.strip(), ac.stdout.strip()
    if not e and not a:
        return None
    return e or "unknown", a or "unknown"

def load_manifest(path):
    try:
        with open(path) as fh:
            return json.load(fh), None
    except FileNotFoundError:
        return None, f"no manifest at {path}: nothing was deployed by deploy_station, so no running file is recorded"
    except PermissionError:
        r = subprocess.run(["sudo", "-n", "cat", "--", path], capture_output=True, text=True)
        if r.returncode == 0:
            try:
                return json.loads(r.stdout), None
            except ValueError as ex:
                return None, f"manifest {path} is not JSON: {ex}"
        return None, f"manifest {path} cannot be read"
    except ValueError as ex:
        return None, f"manifest {path} is not JSON: {ex}"


def verify(m, map_text, manifest_path, checkouts):
    """Every difference, as (path, reason). Empty means the station runs what was deployed."""
    diffs = []
    m = applicable(m, checkouts, io.StringIO())
    for name, rem in sorted(REMOTES.items()):
        if "error" in rem.probe():
            diffs.append((f"{name}:", rem.probe()["error"]))
    man, why = load_manifest(manifest_path)
    if man is None:
        diffs.append((manifest_path, why))
        recorded = {}
    else:
        if man.get("format") != FORMAT:
            diffs.append((manifest_path, f"manifest format {man.get('format')}, expected {FORMAT}"))
        if man.get("station") != m["station"]:
            diffs.append((manifest_path, f"manifest is for station {man.get('station')}, map is for {m['station']}"))
        if man.get("map_sha256") != map_sha(map_text):
            diffs.append((manifest_path, "the map changed since the deploy"))
        for name, co in checkouts.items():
            rec = (man.get("checkouts") or {}).get(name)
            if rec is None:
                diffs.append((co.path, f"checkout {name} is not in the manifest"))
            elif rec.get("commit") != co.head:
                diffs.append((co.path, f"checkout {name} is at {short(co.head)}, the deploy recorded {short(rec.get('commit'))}"))
        recorded = {f["running_path"]: f for f in man.get("files", [])}
        if man.get("manifest_id") != manifest_id(man.get("files", [])):
            diffs.append((manifest_path, "manifest_id does not match its file list"))

    rows = plan(m, checkouts)
    mapped = set()
    for r in rows:
        run = r["run"]
        mapped.add(run)
        if r["problem"]:
            diffs.append((run, r["problem"]))
            if r["kind"] in ("tree", "runtime"):
                continue
        if r["kind"] == "bare":
            diffs.extend(bare_diffs(r, recorded if man is not None else None))
            continue
        have = sha256_file(run)
        st = file_stat(run)
        if have is None:
            diffs.append((run, "missing or unreadable"))
        elif r["want"] and have != r["want"]:
            what = {"copy": f"differs from {r['repo']}:{r['src']} at HEAD",
                    "run": f"differs from HEAD (an uncommitted edit runs)",
                    "build": f"differs from the build output {r['source_path']}",
                    "tree": f"differs from the build output {r['source_path']}",
                    "runtime": f"differs from what the deploy unpacked ({RUNTIME_MARK})"}[r["kind"]]
            diffs.append((run, what))
        if r["owner"] and st and st != (r["owner"], r["group"], r["mode"]):
            diffs.append((run, f"owner or mode {st[0]}:{st[1]} {st[2]:04o}, the map says "
                               f"{r['owner']}:{r['group']} {r['mode']:04o}"))
        if man is not None:
            rec = recorded.get(run)
            if rec is None:
                diffs.append((run, "not in the manifest"))
            elif have is not None:
                if rec.get("sha256") != have:
                    diffs.append((run, "differs from the manifest's sha256"))
                if st and (rec.get("owner"), rec.get("group"), rec.get("mode")) != (st[0], st[1], f"{st[2]:04o}"):
                    diffs.append((run, f"owner or mode {st[0]}:{st[1]} {st[2]:04o}, the manifest recorded "
                                       f"{rec.get('owner')}:{rec.get('group')} {rec.get('mode')}"))
    # a running process may hold a build that was replaced on disk since it started
    disk = {r["run"]: sha256_file(r["run"]) for r in rows if not r["problem"] and r["kind"] != "bare"}
    for path, procs in sorted(running_exes(set(disk)).items()):
        for pid, sha, replaced in procs:
            if sha is None and not replaced:
                diffs.append((path, f"process {pid} is running and its /proc exe cannot be read: "
                                    f"which build it runs is unknown"))
            elif replaced or sha != disk[path]:
                diffs.append((path, f"process {pid} runs an older build than the file on disk "
                                    f"({'replaced since it started' if replaced else 'its /proc exe differs'}): restart it"))
    # a long-running unit must run what is on disk: a file it runs from that changed after it
    # started (a python module, a script, a table, its unit file) means it runs the old one (#35)
    for u in m.get("units", []):
        what, state, start, changed = unit_check(u)
        if what == "unasked":
            diffs.append((u["unit"], f"{u['scope']} unit: systemd cannot be asked when it started"))
        elif what == "down":
            diffs.append((u["unit"], f"{u['scope']} unit is {state}, not running"))
        for f, mt in changed:
            diffs.append((f, f"changed {iso(mt)}, after {u['unit']} started {iso(start)}: restart {u['unit']}"))
    # the commit the station scripts report (#37)
    co = checkouts.get(DEPLOYED_COMMIT_REPO)
    if co is not None and co.head:
        dc = os.path.join(co.path, "DEPLOYED_COMMIT")
        try:
            have_dc = read_bytes(dc).decode(errors="replace").strip()
        except OSError:
            have_dc = None
        if have_dc != co.head:
            diffs.append((dc, f"says {short(have_dc)}, the checkout is at {short(co.head)}"))
    # what a unit runs with the runtime's node: the node, npx, and node_modules against the lockfile
    for mk in m.get("makes", []):
        if mk.get("node"):
            diffs.extend(node_problems(mk, checkouts))
    # a station-only file: there, with its owner and mode; never read
    for pr in m.get("present", []):
        st = file_stat(pr["run"])
        if st is None:
            if not pr.get("optional"):
                diffs.append((pr["run"], "missing (a station-only file: it is never deployed)"))
        elif st != (pr["owner"], pr["group"], pr["mode"]):
            diffs.append((pr["run"], f"owner or mode {st[0]}:{st[1]} {st[2]:04o}, the map says "
                                     f"{pr['owner']}:{pr['group']} {pr['mode']:04o}"))
    # a cleared setup slot holds only what the map names (--fresh moves anything else aside)
    for path in cleared(m):
        diffs.append((path, "in a cleared setup slot, and no copy or bare line names it: "
                            "deploy_station.sh --fresh moves it aside"))
    # a unit the map enables must be enabled and running
    for u in m.get("enabled", []):
        st = unit_state(u["scope"], u["unit"])
        if st is None:
            diffs.append((u["unit"], f"enabled {u['scope']} unit: systemd cannot be asked"))
        elif st[0] not in ENABLED or st[1] not in ACTIVE:
            diffs.append((u["unit"], f"{u['scope']} unit is {st[0]}, {st[1]}: the map enables it"))
    # a retired unit must be off
    for u in m.get("retired", []):
        st = unit_state(u["scope"], u["unit"])
        if st is None:
            diffs.append((u["unit"], f"retired {u['scope']} unit: systemd cannot be asked"))
        elif st[0] in ENABLED or st[1] in ACTIVE:
            diffs.append((u["unit"], f"retired {u['scope']} unit is {st[0]}, {st[1]}: deploy disables it"))
    # a tree's running directory may hold files its build output does not
    for e in m["entries"]:
        if e["kind"] == "tree" and os.path.isdir(e["run"]) and \
                os.path.isdir(os.path.join(checkouts[e["repo"]].path, e["src"])):
            for rel in walk_files(e["run"]):
                p = os.path.join(e["run"], rel)
                if p not in mapped:
                    diffs.append((p, f"in {e['run']} but not in the build output {e['repo']}:{e['src']}"))
                    mapped.add(p)
    if man is not None:
        for run in sorted(set(recorded) - mapped):
            diffs.append((run, "in the manifest, not in the map"))
    return diffs


def short(c):
    return c[:12] if c else "none"


def bare_diffs(r, recorded):
    """A bare file: there, with the map's owner and mode, and in the manifest by name. Never read."""
    run, st, out = r["run"], file_stat(r["run"]), []
    if st is None:
        return [(run, "missing (a bare file: deploy_station.sh --fresh writes it from the station's bare files)")]
    if st != (r["owner"], r["group"], r["mode"]):
        out.append((run, f"owner or mode {st[0]}:{st[1]} {st[2]:04o}, the map says "
                         f"{r['owner']}:{r['group']} {r['mode']:04o}"))
    if recorded is not None:
        rec = recorded.get(run)
        if rec is None:
            out.append((run, "not in the manifest"))
        elif rec.get("sha256") is not None:
            out.append((run, "the manifest records a bare file's content hash; it records bare files by name only"))
    return out


def cleared(m):
    """Every file in a cleared setup slot (a clear line's glob) that no copy or bare line names, sorted."""
    named = {e["run"] for e in m["entries"]}
    out = set()
    for c in m.get("clears", []):
        for p in glob.glob(c["glob"]):
            if os.path.isfile(p) and not os.path.islink(p) and p not in named:
                out.add(p)
            elif os.path.islink(p) and p not in named:
                out.add(p)
    return sorted(out)


# ---- deploy ---------------------------------------------------------------------------------

def user_env():
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


def run_cmd(cmd, data=None, env=None):
    r = subprocess.run(cmd, input=data, capture_output=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}...: {r.stderr.decode(errors='replace').strip()}")
    return r


INSTALL_PY = r"""
import os, shutil, sys
path, owner, group, mode, bak = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4], 8), sys.argv[5]
data = sys.stdin.buffer.read()
d = os.path.dirname(path)
os.makedirs(d, exist_ok=True)
if bak != "-" and os.path.lexists(path):
    shutil.copy2(path, bak, follow_symlinks=False)
tmp = path + ".deploy-new"
with open(tmp, "wb") as fh:
    fh.write(data)
if owner != "-":
    shutil.chown(tmp, owner, group)
os.chmod(tmp, mode)
os.replace(tmp, path)
"""


KEY_PY = r"""
import hashlib, json, os, re, shutil, sys
op, path, key, value, bak = sys.argv[1:6]
def done(d, code=0):
    print(json.dumps(d))
    sys.exit(code)
try:
    data = open(path, "rb").read()
except OSError as ex:
    done({"error": f"cannot read it ({type(ex).__name__})"}, 3)
pat = re.compile(rb"^" + re.escape(key.encode()) + rb"=(.*?)\r?$")
lines = data.split(b"\n")
hits = [i for i, ln in enumerate(lines) if pat.match(ln)]
if len(hits) != 1:
    done({"error": f"{len(hits)} {key}= lines, not one"}, 3)
def val(ln):
    v = pat.match(ln).group(1).decode("ascii", "replace").strip()
    return v if re.fullmatch(r"[0-9]{1,6}", v) else "not a whole number"
out = {"old": val(lines[hits[0]]), "sha_before": hashlib.sha256(data).hexdigest()}
if op == "set" and out["old"] != value:
    old = lines[hits[0]]
    lines[hits[0]] = key.encode() + b"=" + value.encode() + (b"\r" if old.endswith(b"\r") else b"")
    st = os.stat(path)
    if bak != "-":
        shutil.copy2(path, bak)
        os.chown(bak, st.st_uid, st.st_gid)
    tmp = path + ".deploy-new"
    with open(tmp, "wb") as fh:
        fh.write(b"\n".join(lines))
        fh.flush()
        os.fsync(fh.fileno())
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.replace(tmp, path)
got = open(path, "rb").read()
gl = [ln for ln in got.split(b"\n") if pat.match(ln)]
out["new"] = val(gl[0]) if len(gl) == 1 else "not one line"
out["sha_after"] = hashlib.sha256(got).hexdigest()
done(out)
"""


def needs_sudo(path, owner, group):
    me = pwd.getpwuid(os.getuid()).pw_name
    if os.getuid() == 0:
        return False
    if owner != me:
        return True
    try:
        mygroups = {grp.getgrgid(g).gr_name for g in os.getgroups()}
    except KeyError:
        mygroups = set()
    if group not in mygroups and group != grp.getgrgid(os.getgid()).gr_name:
        return True
    d = os.path.dirname(path)
    while not os.path.isdir(d):
        d = os.path.dirname(d)
    if not os.access(d, os.W_OK):
        return True
    return os.path.exists(path) and not os.access(path, os.W_OK)


def install_bytes(path, data, owner, group, mode, bak):
    """Write data to path as owner:group mode, atomically, keeping bak first. sudo -n when needed."""
    rem, rp = on_remote(path)
    if rem:
        rb = on_remote(bak)[1] if bak else None
        return rem.install(rp, data, owner, group, mode, rb)
    args = [path, owner or "-", group or "-", f"{mode:o}", bak or "-"]
    if owner and needs_sudo(path, owner, group):
        run_cmd(["sudo", "-n", sys.executable, "-I", "-c", INSTALL_PY, *args], data)
    else:
        run_cmd([sys.executable, "-I", "-c", INSTALL_PY, *args], data)


def make_dirs(mk, checkouts):
    """(the source directory a make step reads, the directory its outputs land in)."""
    root = checkouts[mk["repo"]].path
    if mk["recipe"] == "npm":
        d = os.path.normpath(os.path.join(root, mk["args"][0]))
        return d, os.path.join(d, "dist")
    return (os.path.normpath(os.path.join(root, mk["args"][0])),
            os.path.normpath(os.path.join(root, mk["args"][1])))


def make_cmds(mk, checkouts):
    """The commands of a make step, each as (argv, cwd). Every one runs at nice 19."""
    src, outdir = make_dirs(mk, checkouts)
    nice = ["nice", "-n", "19"]
    if mk["recipe"] == "npm" and mk.get("runtime"):
        # the runtime's npm, and its node first on PATH for what npm runs (tsc, vite: #!/usr/bin/env node)
        rt = mk["runtime"]
        pin, why = runtime_pin(rt, checkouts)
        if pin is None:
            raise RuntimeError(why)
        b = os.path.dirname(runtime_bin(rt, pin))
        env = ["env", f"PATH={b}:{os.environ.get('PATH') or SYSTEMD_PATH}"]
        return [(nice + env + [os.path.join(b, "npm"), "ci", "--no-audit", "--no-fund"], src),
                (nice + env + [os.path.join(b, "npm"), "run", "build"], src)]
    if mk["recipe"] == "npm":
        return [(nice + ["npm", "ci", "--no-audit", "--no-fund"], src), (nice + ["npm", "run", "build"], src)]
    jobs = os.environ.get("GALE_DEPLOY_JOBS", "2")
    flags = ["-DCMAKE_BUILD_TYPE=Release"]
    if mk["repo"] == "greybeard-ale" and mk["args"][0] == ".":
        flags.append("-DGALE_RTLSDR=OFF")
    return [(nice + ["cmake", "-S", src, "-B", outdir, *flags], src),
            (nice + ["cmake", "--build", outdir, "-j", jobs, "--target", *mk["args"][2:]], src)]


def make_label(mk):
    return f"{mk['repo']} {mk['recipe']} {' '.join(mk['args'])}"


def dirty(co, path):
    """Tracked files under path that differ from HEAD (untracked files are not counted)."""
    out = git(co.path, "status", "--porcelain", "-z", "--untracked-files=no", "--", path, binary=True)
    recs = (out or b"").split(b"\0")
    files, i = [], 0
    while i < len(recs):
        rec = recs[i].decode(errors="replace")
        i += 1
        if len(rec) > 3:
            files.append(rec[3:])
            if rec[0] in "RC":
                i += 1  # a rename's or copy's old path follows
    return files


def untracked(co, path):
    """Files under path that git neither tracks nor ignores."""
    out = git(co.path, "status", "--porcelain", "-z", "--untracked-files=all", "--", path, binary=True)
    return [r.decode(errors="replace")[3:] for r in (out or b"").split(b"\0") if r.startswith(b"?? ")]


# What an npm build reads (gale-web: tsc -b over tsconfig.app.json's src and tsconfig.node.json's
# configs and e2e trees, vite from index.html and public/, check-offline from scripts/): an untracked
# file there is built in. A backup directory or a script beside them is not.
NPM_INPUT_DIRS = ("src", "e2e", "e2e-real", "public", "scripts")
NPM_INPUT_FILES = re.compile(r"index\.html|package(-lock)?\.json|tsconfig[^/]*\.json|vite\.config\.[^/]+|"
                             r"playwright[^/]*\.config\.[^/]+")


def npm_inputs(files, root, src):
    """The repo-relative files that lie in what an npm build in src reads."""
    out = []
    for f in files:
        rel = os.path.relpath(os.path.join(root, f), src).split(os.sep)
        if rel[0] in NPM_INPUT_DIRS and len(rel) > 1 or len(rel) == 1 and NPM_INPUT_FILES.fullmatch(rel[0]):
            out.append(f)
    return out


PRIVATE_DIRS = (".local/share/greybeard-ale/private",
                ".local/share/greybeard-ale/private/rx-sched",
                ".local/share/greybeard-ale/private/stations")


def tighten_private(home, dry, out):
    """The station user's private data folders (the ones install_rx_sched.sh, gale_rx.py and station_char.py create
    owner-only when new) end 0700 when they exist looser: a folder made before those fixes stays open otherwise
    (issue #134). Only the folders' own mode changes, by chmod: no file or folder inside is touched, none is
    created, moved or deleted, and a symlink is left alone. Returns the folders it changed (or would)."""
    done = []
    for rel in PRIVATE_DIRS:
        d = os.path.join(home, rel)
        try:
            st = os.lstat(d)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) == 0o700:
            continue
        done.append(d)
        print(f"{'WOULD TIGHTEN' if dry else 'TIGHTENED'} {d} from {stat.S_IMODE(st.st_mode):04o} to 0700", file=out)
        if not dry:
            os.chmod(d, 0o700)
    return done


@contextlib.contextmanager
def fresh_builds(m, checkouts, dry):
    """Build target commits off the live paths. Keep each stage on the checkout's filesystem."""
    if dry:
        yield checkouts
        return
    builds = dict(checkouts)
    with contextlib.ExitStack() as stack:
        for mk in applicable(m, checkouts).get("makes", []):
            name = mk["repo"]
            co = checkouts[name]
            if builds[name] is co:
                root = stack.enter_context(tempfile.TemporaryDirectory(
                    prefix=".fresh-build-", dir=os.path.dirname(co.path)))
                path = os.path.join(root, "checkout")
                run_cmd(["git", "clone", "--quiet", "--shared", "--no-checkout", co.path, path])
                run_cmd(["git", "-C", path, "checkout", "--quiet", "--detach", co.head])
                builds[name] = Checkout(path)
                builds[name].station_files = co.station_files
            # A conditional build can use a side-loaded source directory absent from Git.
            if "when" in mk:
                _, rel = mk["when"]
                dest = os.path.join(builds[name].path, rel)
                if not os.path.exists(dest):
                    shutil.copytree(os.path.join(co.path, rel), dest, symlinks=True)
        yield builds


def publish_builds(m, checkouts, builds):
    """Keep mapped outputs and npm dependencies at their normal paths for run-in-place and verify."""
    outputs = {(e["repo"], e["src"]) for e in m["entries"] if e["kind"] in ("build", "tree")}
    for mk in m.get("makes", []):
        if mk["recipe"] == "npm":
            outputs.add((mk["repo"], os.path.join(mk["args"][0], "node_modules")))
    for name, rel in sorted(outputs):
        if builds[name] is checkouts[name]:
            continue
        src = os.path.join(builds[name].path, rel)
        dst = os.path.join(checkouts[name].path, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # unit_check uses mtime to detect stale processes. Rebuilding in a
        # fresh checkout alone must not interrupt the scanner or its engine.
        if (rel in ("build/ale-scan", "build/ale-engine") and os.path.isfile(dst)
                and not os.path.islink(dst) and os.stat(src).st_mode == os.stat(dst).st_mode
                and (digest := sha256_file(src)) and digest == sha256_file(dst)):
            continue
        if os.path.isdir(src) and os.path.lexists(dst):
            old = os.path.join(os.path.dirname(builds[name].path), "old", rel)
            os.makedirs(os.path.dirname(old), exist_ok=True)
            os.rename(dst, old)
            try:
                os.rename(src, dst)
            except OSError:
                os.rename(old, dst)
                raise
        else:
            os.replace(src, dst)


def deploy(m, map_text, map_name, manifest_path, checkouts, dry, out, payloads=None, *,
           before_copy=None, after_copy=None, builds=None):
    builds = builds or checkouts
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    refused = []
    m = applicable(m, checkouts, out)
    if os.path.lexists(ENG_MARKER):  # a dry run too: --fresh's first check is the deploy's dry run
        refused.append(ENG_REFUSAL)
    for name, co in checkouts.items():
        if not co.head:
            refused.append(f"{co.path}: not a git checkout (repo {name})")
    if not refused:
        # 1. nothing is built or copied from a checkout with uncommitted edits in what runs or builds
        for e in m["entries"]:
            if e["kind"] == "run":
                co = checkouts[e["repo"]]
                want = co.blob_sha256(e["src"])
                if want is None:
                    refused.append(f"{e['run']}: not tracked at {e['repo']} HEAD")
                elif e["src"] in co.station_files:
                    continue  # --fresh places the checked bytes at activation
                elif co.base != co.head:
                    # checked against a commit the checkout moves to (--fresh): the working tree is base's; a
                    # clean file there is the target's after the fast-forward
                    if sha256_file(e["run"]) != co.working_sha256(e["src"]):
                        refused.append(f"{e['run']}: the checkout's file differs from its commit "
                                       f"{(co.base or '?')[:12]}; commit or restore it first")
                elif sha256_file(e["run"]) != want:
                    refused.append(f"{e['run']}: the checkout's file differs from HEAD; commit or restore it first")
        for mk in m.get("makes", []):
            src, _ = make_dirs(mk, checkouts)
            for f in dirty(checkouts[mk["repo"]], src):
                refused.append(f"{os.path.join(checkouts[mk['repo']].path, f)}: uncommitted edit in "
                               f"the source of 'make {make_label(mk)}'; commit or restore it first")
            if mk["recipe"] == "npm":  # tsc and vite read every file in what they build, tracked or not
                for f in npm_inputs(untracked(checkouts[mk["repo"]], src), checkouts[mk["repo"]].path, src):
                    refused.append(f"{os.path.join(checkouts[mk['repo']].path, f)}: untracked file in the "
                                   f"source of 'make {make_label(mk)}'; it would be built in; move it out")
    if refused:
        for x in refused:
            print(f"REFUSED {x}", file=out)
        print(f"deploy {m['station']}: refused, nothing was changed", file=out)
        return 1

    # 1b. each runtime: there at its pin, or sent by saga (ssh_deploy) and checked against this
    # checkout's pin; and the pin's version against the engines of what a node line runs
    installs = []
    for e in m["entries"]:
        if e["kind"] != "runtime":
            continue
        pin, why = runtime_pin(e, checkouts)
        if pin is None:
            refused.append(f"{e['run']}: {why}")
            continue
        state = runtime_state(e, pin)
        data = (payloads or {}).get(e["name"])
        if state is None:
            continue
        if data is None:
            if dry:
                print(f"WOULD INSTALL {e['name']} {pin['version']} at {runtime_dir(e, pin)} (from saga)", file=out)
            else:
                refused.append(f"{runtime_dir(e, pin)}: {state}")
        elif sha256_bytes(data) != pin["sha256"]:
            refused.append(f"{runtime_dir(e, pin)}: the tarball sent has sha256 {sha256_bytes(data)}, this "
                           f"checkout's pin {e['repo']}:{e['src']} says {pin['sha256']}")
        elif dry:
            print(f"WOULD INSTALL {e['name']} {pin['version']} at {runtime_dir(e, pin)}", file=out)
        else:
            installs.append((e, pin, data))
    for mk in m.get("makes", []):
        if mk.get("node"):
            for p, why in node_problems(mk, builds, live=False):
                refused.append(f"{p}: {why}")
    if refused:
        for x in refused:
            print(f"REFUSED {x}", file=out)
        print(f"deploy {m['station']}: refused, nothing was changed", file=out)
        return 1
    for e, pin, data in installs:
        try:
            d = install_runtime(e, pin, data, stamp)
        except (RuntimeError, OSError, tarfile.TarError) as ex:
            print(f"REFUSED {runtime_dir(e, pin)}: {ex}", file=out)
            print(f"deploy {m['station']}: refused at the runtime; nothing was built or copied", file=out)
            return 1
        print(f"INSTALLED {e['name']} {pin['version']} at {d}", file=out)

    # 2. the build steps, in the checkout, before anything is copied
    made = []
    for mk in m.get("makes", []):
        made.append(make_dirs(mk, builds)[1])
        if dry:
            print(f"WOULD BUILD {make_label(mk)}", file=out)
            continue
        for argv, cwd in make_cmds(mk, builds):
            r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
            if r.returncode != 0:
                tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-15:])
                print(f"REFUSED build failed: {' '.join(argv[3:])} (in {cwd})\n{tail}", file=out)
                print(f"deploy {m['station']}: refused at the build; nothing was copied", file=out)
                return 1
        print(f"BUILT {make_label(mk)}", file=out)
    if not dry:  # what a node line runs, as built: refused before anything is copied
        for mk in m.get("makes", []):
            if mk["recipe"] == "npm" and builds is not checkouts:
                modules = os.path.join(make_dirs(mk, builds)[0], "node_modules")
                if not os.path.isdir(modules):
                    refused.append(f"{modules}: missing after npm build")
            if mk.get("node"):
                for p, why in node_problems(mk, builds):
                    refused.append(f"{p}: {why}")

    rows = plan(m, builds)
    for r in rows:
        if r["problem"] and dry and r["kind"] == "runtime":
            continue  # named above: WOULD INSTALL
        if r["problem"]:
            if dry and r["source_path"] and any(
                    r["source_path"] == d or r["source_path"].startswith(d + "/") for d in made):
                print(f"WOULD COPY {r['run']} (after the build: {r['problem']} now)", file=out)
                continue
            refused.append(f"{r['run']}: {r['problem']}")
    if refused:
        for x in refused:
            print(f"REFUSED {x}", file=out)
        print(f"deploy {m['station']}: refused, nothing was copied", file=out)
        return 1
    rows = [r for r in rows if not r["problem"]]

    for repo, src, directory, _ in m.get("service_checks", []):
        if dry:
            print(f"WOULD CHECK service tables with {repo}:{src}", file=out)
            continue
        binary = os.path.join(builds[repo].path, src)
        try:
            with tempfile.TemporaryDirectory(prefix="deploy-services-") as staged:
                for row in rows:
                    if (row["kind"] not in ("copy", "build", "tree")
                            or os.path.dirname(row["run"]) != directory):
                        continue
                    data = (checkouts[row["repo"]].blob(row["src"]) if row["kind"] == "copy"
                            else read_bytes(row["source_path"]))
                    if sha256_bytes(data) != row["want"]:
                        print(f"REFUSED {row['run']}: the source changed while deploying", file=out)
                        return 1
                    install_bytes(os.path.join(staged, os.path.basename(row["run"])), data,
                                  row["owner"], row["group"], row["mode"], None)
                r = subprocess.run([binary, "--check-services", staged], cwd=builds[repo].path,
                                   capture_output=True, text=True, timeout=30)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as ex:
            print(f"REFUSED service table check could not finish ({type(ex).__name__}); nothing was copied",
                  file=out)
            return 1
        if r.returncode != 0:
            print(f"REFUSED service table check failed (exit {r.returncode}); nothing was copied", file=out)
            for line in r.stderr.splitlines()[-15:]:
                print(f"  {line}", file=out)
            return 1
        print(f"CHECKED service tables with {repo}:{src}", file=out)

    # --fresh fast-forwards the checkouts and stops the core only after every build and check passed.
    if not dry and before_copy:
        before_copy()
        if builds is not checkouts:
            publish_builds(m, checkouts, builds)
            for row in rows:
                if row["kind"] in ("build", "tree"):
                    row["source_path"] = os.path.join(checkouts[row["repo"]].path, row["src"])

    # trees go whole: staged beside the running directory, then swapped in
    trees = {}
    for r in rows:
        if r["kind"] == "tree" and r["entry"]["run"] != os.path.join(checkouts[r["repo"]].path, r["entry"]["src"]):
            trees.setdefault(r["entry"]["run"], []).append(r)
    changed = []
    for r in rows:
        if r["kind"] not in ("copy", "build") or r["run"] == r["source_path"]:
            continue
        # A copy inside a replaced tree must travel with the swap.
        root = next((d for d in trees if r["run"].startswith(d + "/")), None)
        if root and r["kind"] == "copy":
            trees[root].append(r)
            continue
        have = sha256_file(r["run"])
        st = file_stat(r["run"])
        if have == r["want"] and st == (r["owner"], r["group"], r["mode"]):
            continue
        changed.append(r["run"])
        if dry:
            continue
        data = (checkouts[r["repo"]].blob(r["src"]) if r["kind"] == "copy"
                else read_bytes(r["source_path"]))
        if sha256_bytes(data) != r["want"]:
            print(f"REFUSED {r['run']}: the source changed while deploying", file=out)
            return 1
        bak = f"{r['run']}.bak-deploy-{stamp}" if have is not None else None
        install_bytes(r["run"], data, r["owner"], r["group"], r["mode"], bak)
    for root, trows in trees.items():
        e = trows[0]["entry"]
        current = set(walk_files(root)) if os.path.isdir(root) else set()
        wanted = {os.path.relpath(r["run"], root) for r in trows}
        same = current == wanted and all(
            sha256_file(r["run"]) == r["want"] and file_stat(r["run"]) == (r["owner"], r["group"], r["mode"])
            for r in trows)
        if same:
            continue
        changed.append(root + "/")
        if dry:
            continue
        new = f"{root}.deploy-new-{stamp}"
        for r in trows:
            data = (checkouts[r["repo"]].blob(r["src"]) if r["kind"] == "copy"
                    else read_bytes(r["source_path"]))
            install_bytes(os.path.join(new, os.path.relpath(r["run"], root)),
                          data, r["owner"], r["group"], r["mode"], None)
        sudo = ["sudo", "-n"] if needs_sudo(new, e["owner"], e["group"]) or not os.access(os.path.dirname(root), os.W_OK) else []
        dmode = f"{e['mode'] | ((e['mode'] & 0o444) >> 2):o}"  # directories searchable where readable
        run_cmd(sudo + ["find", new, "-type", "d", "-exec", "chmod", dmode, "{}", "+"])
        run_cmd(sudo + ["find", new, "-type", "d", "-exec", "chown", f"{e['owner']}:{e['group']}", "{}", "+"])
        if os.path.isdir(root):
            run_cmd(sudo + ["mv", "-T", root, f"{root}.bak-deploy-{stamp}"])
        run_cmd(sudo + ["mv", "-T", new, root])

    # --fresh installs bare files after the binaries, before units can start or the manifest reads their metadata.
    if not dry and after_copy:
        after_copy()

    # the private data folders, owner-only (0700), when they exist looser
    tighten_private(m["home"], dry, out)

    # unit files that changed: systemd reads them again (it never starts or enables anything here)
    reload = sorted({scope for c in changed for scope, d in UNIT_DIRS(os.path.expanduser("~"))
                     if c.startswith(d + "/")}
                    | {on_remote(c)[0].name for c in changed
                       if on_remote(c)[0] and on_remote(c)[1].startswith(REMOTE_UNIT_DIR)})
    if not dry:
        for scope in reload:
            if scope in REMOTES:
                REMOTES[scope].daemon_reload()
                continue
            cmd = ["systemctl", "--user"] if scope == "user" else ["sudo", "-n", "systemctl"]
            run_cmd(cmd + ["daemon-reload"], env=user_env() if scope == "user" else None)

    # After --fresh installs the station tables, even if no mapped file changed.
    if any(pr["run"] == "pi:/etc/draws-station/channels" for pr in m["present"]):
        if not dry:
            script = os.path.join(checkouts[DEPLOYED_COMMIT_REPO].path, "tools/channels.py")
            run_cmd([sys.executable, "-I", script, "draws-install"])
        print(("WOULD REFRESH" if dry else "REFRESHED") + " the unit's authorised channel list", file=out)

    # files systemd-tmpfiles makes from: made now, not at the next boot
    tmpfiles = sorted(c for c in changed if c.startswith(TMPFILES_DIR + "/"))
    if not dry:
        for t in tmpfiles:
            run_cmd(["sudo", "-n", "systemd-tmpfiles", "--create", t])

    # 3. retired units go off
    disabled = []
    for u in m.get("retired", []):
        st = unit_state(u["scope"], u["unit"])
        if st is not None and st[0] not in ENABLED and st[1] not in ACTIVE:
            continue
        disabled.append(u["unit"])
        if dry:
            continue
        cmd = (["systemctl", "--user"] if u["scope"] == "user" else ["sudo", "-n", "systemctl"])
        run_cmd(cmd + ["disable", "--now", u["unit"]], env=user_env() if u["scope"] == "user" else None)

    # 4. units the map enables: enabled and started, unless a path unit's trigger is already there
    to_enable, held = [], []
    for u in m.get("enabled", []):
        st = unit_state(u["scope"], u["unit"])
        if st is not None and st[0] in ENABLED and st[1] in ACTIVE:
            continue
        if u["unit"].endswith(".path"):
            udir = dict(UNIT_DIRS(os.path.expanduser("~")))[u["scope"]]
            there = [v for k, v in path_triggers(os.path.join(udir, u["unit"]))
                     if (glob.glob(v) if k == "PathExistsGlob" else os.path.lexists(v))]
            if there:
                held.append((u["unit"], there))
                continue
        to_enable.append(u["unit"])
        if dry:
            continue
        cmd = (["systemctl", "--user"] if u["scope"] == "user" else ["sudo", "-n", "systemctl"])
        run_cmd(cmd + ["enable", "--now", u["unit"]], env=user_env() if u["scope"] == "user" else None)

    if dry:
        for c in changed:
            print(f"WOULD COPY {c}", file=out)
        for t in tmpfiles:
            print(f"WOULD CREATE from {t}", file=out)
        for u in to_enable:
            print(f"WOULD ENABLE {u}", file=out)
        for u, there in held:
            print(f"WOULD HOLD {u}: its trigger {', '.join(there)} is there; it would start its service", file=out)
        for u in disabled:
            print(f"WOULD DISABLE {u}", file=out)
        for scope in reload:
            print(f"WOULD RELOAD systemd ({scope})", file=out)
        print(f"deploy {m['station']}: dry run, {len(m.get('makes', []))} to build, {len(changed)} to copy, "
              f"{len(disabled)} to disable; nothing was changed", file=out)
        return 0

    files = []
    for r in plan(m, checkouts):
        if r["kind"] == "bare":  # by name only: never read, never hashed
            st = file_stat(r["run"])
            if st is None:
                print(f"REFUSED {r['run']}: a bare file is missing (deploy_station.sh --fresh writes it from the "
                      f"station's bare files); no manifest written", file=out)
                return 1
            files.append({"running_path": r["run"], "kind": "bare", "repo": None, "source": r["src"],
                          "source_path": None, "sha256": None, "owner": st[0], "group": st[1], "mode": f"{st[2]:04o}"})
            continue
        have = sha256_file(r["run"])
        st = file_stat(r["run"])
        if have is None or st is None:
            print(f"REFUSED {r['run']}: missing after the deploy; no manifest written", file=out)
            return 1
        files.append({"running_path": r["run"], "kind": r["kind"],
                      "repo": r["repo"], "source": r["src"], "source_path": r["source_path"],
                      "sha256": have, "owner": st[0], "group": st[1], "mode": f"{st[2]:04o}"})
    units = []
    for u in m.get("units", []):
        st = (job_start if u.get("job") else unit_start)(u["scope"], u["unit"])
        units.append({"scope": u["scope"], "unit": u["unit"], "job": bool(u.get("job")),
                      "active_state": st[0] if st else None,
                      "started": iso(st[1]) if st and st[1] else None,
                      "started_unix": st[1] if st else None,
                      "files": u["files"]})
    gco = checkouts.get("greybeard-ale")
    manifest = {
        "format": FORMAT,
        "station": m["station"],
        "commit": gco.head if gco else None,
        "deployed_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "deployed_by": pwd.getpwuid(os.getuid()).pw_name,
        "map": map_name,
        "map_sha256": map_sha(map_text),
        "checkouts": {n: {"path": co.path, "commit": co.head} for n, co in checkouts.items()},
        "manifest_id": manifest_id(files),
        "units": units,
        "files": files,
    }
    data = (json.dumps(manifest, indent=1, sort_keys=False) + "\n").encode()
    mo = file_stat(manifest_path)
    bak = f"{manifest_path}.bak-deploy-{stamp}" if mo else None
    me = pwd.getpwuid(os.getuid()).pw_name
    mine = os.access(os.path.dirname(manifest_path), os.W_OK) and (mo is None or mo[0] == me)
    owner = me if mine else "root"
    group = grp.getgrgid(pwd.getpwnam(owner).pw_gid).gr_name
    install_bytes(manifest_path, data, owner, group, 0o644, bak)
    dco = checkouts.get(DEPLOYED_COMMIT_REPO)
    if dco is not None:
        me = pwd.getpwuid(os.getuid()).pw_name
        install_bytes(os.path.join(dco.path, "DEPLOYED_COMMIT"), (dco.head + "\n").encode(), me,
                      grp.getgrgid(os.getgid()).gr_name, 0o644, None)
    for c in changed:
        print(f"COPIED {c}", file=out)
    for u in disabled:
        print(f"DISABLED {u}", file=out)
    for scope in reload:
        print(f"RELOADED systemd ({scope})", file=out)
    for t in tmpfiles:
        print(f"CREATED from {t}", file=out)
    for u in to_enable:
        print(f"ENABLED {u}", file=out)
    for u, there in held:
        print(f"REFUSED enable {u}: its trigger {', '.join(there)} is there, and starting it would start "
              f"its service; remove the trigger, then deploy again", file=out)
    print(f"deploy {m['station']}: {len(changed)} copied, {len(files)} recorded in {manifest_path}, "
          f"manifest_id {manifest['manifest_id']}; nothing was restarted", file=out)
    return 1 if held else 0


# ---- main -----------------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(prog="deploy_station.py", description=(__doc__ or "Deploy station files").split("\n")[0])
    ap.add_argument("action", choices=("deploy", "verify", "parse", "ssh-deploy", "fetch", "map-b64"))
    ap.add_argument("--map", help="the station map file")
    ap.add_argument("--map-b64", help="the map's text, base64 (for a run over ssh)")
    ap.add_argument("--map-name", help="the map's name to record (default: --map)")
    ap.add_argument("--manifest", default=MANIFEST)
    ap.add_argument("--home", default=os.path.expanduser("~"), help="what ~ means in the map")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-host-check", action="store_true", help="for tests: skip the hostname check")
    ap.add_argument("--ssh", help="ssh-deploy: the host the deploy runs on")
    ap.add_argument("--cache", help="ssh-deploy, fetch: where saga keeps fetched runtimes "
                                    "(default local/runtimes in this checkout)")
    ap.add_argument("--runtime-stdin", action="store_true",
                    help="deploy: read the runtimes saga sends from stdin, after the helper (ssh-deploy)")
    a = ap.parse_args(argv)
    if bool(a.map) == bool(a.map_b64):
        ap.error("give one of --map or --map-b64")
    try:
        text = load_map(a.map) if a.map else base64.b64decode(a.map_b64).decode()
    except (MapError, OSError, ValueError) as ex:
        print(f"deploy_station: cannot read the map: {ex}", file=sys.stderr)
        return 2
    if a.action == "map-b64":
        print(base64.b64encode(text.encode()).decode())
        return 0
    name = a.map_name or a.map or "map"
    try:
        m = parse_map(text, a.home, name)
    except MapError as ex:
        print(f"deploy_station: {ex}", file=sys.stderr)
        return 2
    if a.action in ("fetch", "ssh-deploy"):  # on saga: this checkout, and its runtime cache
        source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cache = a.cache or os.path.join(source, "local", "runtimes")
    if a.action == "fetch":  # here only: fetch each runtime the map names and check it against its pin
        try:
            for e, pin in saga_runtimes(m, source):
                print(f"OK {fetch_runtime(pin, cache, sys.stdout)} (sha256 {pin['sha256']}, {pin['version']})")
        except (RuntimeError, OSError, urllib.error.URLError) as ex:
            print(f"REFUSED {ex}")
            return 1
        return 0
    if a.action == "ssh-deploy":
        if not a.ssh:
            ap.error("ssh-deploy needs --ssh HOST")
        extra = [x for k in ("manifest", "home") if getattr(a, k) != ap.get_default(k)
                 for x in (f"--{k}", getattr(a, k))] + (["--no-host-check"] if a.no_host_check else [])
        return ssh_deploy(text, name, a.ssh, a.dry_run, extra, cache, source)
    if a.action == "parse":
        for e in m["entries"]:
            src = f"{e['repo']}:{e['src']}" if e["repo"] else "-"
            print(f"{e['kind']}\t{e['run']}\t{src}")
        return 0
    bad = host_check(m, a.no_host_check)
    if bad:
        print(f"deploy_station: refused: {bad}", file=sys.stderr)
        return 2
    open_remotes(m)
    checkouts = open_checkouts(m)
    if a.action == "verify":
        diffs = verify(m, text, a.manifest, checkouts)
        man, _ = load_manifest(a.manifest)
        mid = (man or {}).get("manifest_id") or "none"
        heads = ", ".join(f"{n} {short(co.head)}" for n, co in checkouts.items())
        for p, why in diffs:
            print(f"DIFF {p}: {why}")
        if diffs:
            print(f"verify {m['station']}: {len(diffs)} differences (checkouts: {heads}; manifest_id {mid})")
            return 1
        print(f"verify {m['station']}: ok, every mapped file matches the manifest and the checkout "
              f"({heads}; manifest_id {mid})")
        return 0
    if os.path.lexists(ENG_MARKER):
        print(f"deploy_station: refused: {ENG_REFUSAL}; nothing was changed", file=sys.stderr)
        return 2
    payloads = None
    if a.runtime_stdin:
        try:
            payloads = read_payloads(sys.stdin.buffer)
        except ValueError as ex:
            print(f"deploy_station: refused: what saga sent: {ex}", file=sys.stderr)
            return 2
    return deploy(m, text, name, a.manifest, checkouts, a.dry_run, sys.stdout, payloads)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (MapError, OSError) as ex:
        sys.exit(f"deploy_station: {ex}")
