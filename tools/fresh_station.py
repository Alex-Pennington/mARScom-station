#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A fresh station: set it up from blank, from its bare files, then T2 (ROADMAP 4.1 rule 12).

  fresh_station.py run --host STATION [--bare-from DIR|HOST:DIR] [--dry-run]
                   [--station-files DIR] [--screen monitor|none]
      on a station installed by scripts/install.sh: the route of "A fresh installed station", below.
      on a deployed station, as scripts/deploy_station.sh --fresh: read the station's bare files, refuse when they are
      incomplete, set the station up over ssh, then run T2 (agent_walk.py t2 --station STATION) from here: that
      station's checks alone. It verifies the published mARScom station and core together. Auxiliary checkouts keep their existing policy.
      --dry-run validates the plan on Saga, reading station service state and Git HEADs only.
      It sends no payload and cannot check station-side build or file conflicts.
  fresh_station.py t2 [--bare-from DIR|HOST:DIR]
      T2 on both stations, with the addresses from the bare files: once both stations are fresh,
      before T3 (scripts/test-menu.sh choice 6). Log local/fresh/both-<UTC>.log, summary both-<UTC>-t2/last.txt.

  fresh_station.py saga-main [--ref REF]
      the check every deploy path makes first (issue #230): exit 0 when REF (default HEAD) is on saga's main, else
      exit 2 with the reason, changing nothing. scripts/deploy_*.sh call it; --fresh makes it as its first step.

A fresh installed station (docs/test-procedure.md, "Installed stations"): the old deploy is never sent to
it. From saga over ssh: the published index pins are checked; the station's ~/mARScom-station checkout is moved to
the index's mARScom-station pin (refused on tracked edits); the operator's station files (DIR/STATION, from
--station-files, else GALE_INSTALL_STATION_FILES, else ~/.local/share/greybeard-ale/install-station-files) travel on
ssh stdin to a private directory that is removed on every path, with the 5066 peer map built from the station files
of both stations (never typed); scripts/install.sh --fresh runs there with no terminal; installed.record and
station_read.install_state are checked; then the installed peer maps, the guide runner, the controller and keyers, WWV, the scanner, DUMMY LOAD, ALE ANSWER, the untouched units, and T2 on that station alone.

The station side is this file, sent over ssh on stdin with deploy_station.py (BOOT). docs/deploy-station.md,
"A fresh station", says each step. The bare files hold the station's values (its call and addresses): they
travel on the ssh stdin and in this process's environment only, and nothing here prints, logs or records one.
Every line of the log goes through the mask, which names each value by its role.

Exit: 0 pass; 1 a step failed, the station records were breached, or T2 failed (T2's own exit code when it is
2 or 3); 2 refused before anything changed (the bare files, the station, or the arguments). A records breach is a
RECORDS BREACH line in the log, and it fails the run: the station records are the one thing protected, so the run
does not go on to T2 over one.
"""
import argparse
import calendar
import base64
import csv
import datetime
import fcntl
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
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
if "station_files" not in sys.modules:
    sys.path.insert(0, HERE)
import station_files as sf
DEFAULT_BARE = os.path.expanduser("~/.local/share/greybeard-ale/station-bare-files")
INSTALL_FILES_ENV = "GALE_INSTALL_STATION_FILES"   # an installed station's files for install.sh: a folder per station
DEFAULT_INSTALL_FILES = "~/.local/share/greybeard-ale/install-station-files"
STATIONS = ("gangleri", "har")
STORE_ROOT = "/srv/greybeard-store"
CORE_UNIT = "appliance-core.service"
CONTROLLER_UNIT = "gale-rx.service"
# The controller's recorded decode runs in its own transient user unit (gale_rx.py: decode-unit, default gale-rx-decode)
# that outlives a controller restart and is adopted by the new one. A decode started before the deploy copied a decoder
# (m110d_rx since #23) keeps the replaced build until it ends, so verify names it (2026-12-09: choice 6 stopped at T2).
DECODE_UNIT = "gale-rx-decode.service"
# Left alone by --fresh, and measured so: each one's state, main pid and start are the same after (the
# scanners: ale-scan and the RSP2's sdrplay).
UNTOUCHED_UNITS = (("user", "ale-scan.service"), ("system", "sdrplay.service"))
# Alex, 2026-12-01: "--fresh restarts it". A scanner whose build changed is restarted after the deploy, by the same
# route as the other stale units, so it runs the build the deploy made (ROADMAP 4.1 rule 12, as amended). Its build
# is the file of its unit line that ends in one of these paths. Any other changed file of it is left as before: the
# scanner keeps running and verify names it (a WARNING).
SCANNER_BUILDS = {"ale-scan.service": ("build/ale-scan",)}
# Alex, 2026-12-03: --fresh restarts the scanner when its launcher changed, as it does when its build changed (it
# extends "--fresh restarts it"; 2026-12-03: a deploy installed a new scripts/ale_scan_gangleri.sh, the scanner kept
# the old one, and T2's verify named it). Its launcher is the file of its unit line that ends in one of these paths
# (the map's `run` file); a scanner whose build or launcher changed is restarted the same way, with the same
# one-shot WWV skip. Any other changed file of it is still a WARNING.
SCANNER_LAUNCHERS = {"ale-scan.service": ("scripts/ale_scan_gangleri.sh",)}
# Alex, 2026-12-01: "Skip WWV on --fresh restart". A scanner restarted for a new build starts with no opening
# WWV block, so it scans ALE at once: --fresh leaves this one-shot file (minutes) in the checkout's local/scan/,
# and the scanner's launcher takes it at that start and removes it (ale-scan --wwv-defer-mins). Its scheduled
# blocks are unchanged, and nothing carries to a later start.
WWV_DEFER_ONCE = os.path.join("local", "scan", "wwv-defer-once")
WWV_DEFER_MINS = 30
# WWV is on (ROADMAP.md, landing order item 9: the WWV clock wired into the whole appliance). Alex, 2026-12-01, had
# --fresh leave this file in the scanner's checkout (the launcher gives ale-scan --no-wwv on every start while it is
# there): "The wwv needs to be disabled while we proof the rest of the system. It is just for engineering, development,
# debug and as a feature for the user added after the current road map items." --fresh now takes away the file it wrote
# (its text is WWV_OFF_TEXT) and restarts the scanner, so the plan's WWV blocks run. A file with any other text is an
# operator's own: it stays, and WWV stays off with it.
WWV_OFF = os.path.join("local", "scan", "wwv-off")
WWV_OFF_TEXT = "WWV off: set by --fresh (Alex, 2026-12-01: \"The wwv needs to be disabled while we proof the rest of the system\")\n"
# choice 6 holds WWV off for its run with the same file, its own text (tools/wwv_hold.py, HOLD_TEXT; a test keeps the two
# equal): --fresh takes that file away too, so a run killed before its release leaves nothing that keeps WWV off.
WWV_HOLD_TEXT = "WWV held off for one test run: tools/wwv_hold.py (choice 6); its release takes this file away\n"
# The program the scanner's launcher runs for the clock (scripts/ale_scan_gangleri.sh, WWV_LIVE): absent, the scanner
# runs without a WWV block and word times come from the host's clock.
WWV_LIVE = "~/bin/wwv_live"  # fallback for a payload without the clock path
# Alex, 2026-12-01: "scanning should be part of the settings fresh, right? ... Make sure scanning's turned on." The
# scanner's radio source, started where it is not running; then the scanner started, or restarted where it does not
# read scanning; then the controller's scan_status read back until it reads SCAN_STATE (at most SCAN_WAIT_S), or the
# run fails naming the state it read.
SCAN_SOURCE = ("system", "sdrplay.service")
SCAN_STATE = "scan"
SCAN_WAIT_S = 60
CTL_SOCK = "/run/gale-rx/control.sock"   # the station controller's control socket (scan_status, read only)
# Restarted after the controller, where the station has them (Gangleri), so they run the code the deploy
# just installed, and the DUMMY LOAD step (step 10) is written by that code: gale-key resolves the
# controller's control group only at its start, so after gale-rx. Their state directory is never touched.
KEYER_UNITS = ("gale-key-approver.service", "gale-key.service")
# After those, every other running unit the map lists (its unit lines, verify's data) that runs from a file
# changed after its start is restarted, so it runs what the deploy installed and verify names none (2026-11-30:
# T2 named ale-lqa for tools/services.py). Never a job (an on-demand unit reads its files when it starts), never
# a unit that is not running, and never UNTOUCHED_UNITS but a scanner whose build or launcher changed (SCANNER_BUILDS,
# SCANNER_LAUNCHERS): any other change to one of those is a WARNING, and verify names it.
# A round trip drives both stations' cores and keys: --fresh changes nothing while one runs (2026-11-30: a
# --fresh during T3 stopped Gangleri's core mid-test).
ROUNDTRIP_UNITS = ("gale-roundtrip.service", "gale-roundtrip-preflight.service")
T3_WALK_S, T3_STOP_S = 3600, 360     # T3 from saga, as gale-roundtrip.service: TimeoutStartSec, TimeoutStopSec
BUSY_STATES = ("active", "activating", "deactivating", "reloading")
GALE_KEY_STATE = "/var/lib/gale-key"          # gale-key's markers, the DUMMY LOAD marker among them
PI_GATE = "/etc/draws-station/tx-enabled"     # the 857Draws unit's DUMMY LOAD gate (har.map, remote pi)
NOTE_SUFFIXES = (".orig", ".MISSING")         # a bare file that is a note to its reader, never installed
CALL_RE = re.compile(r"[A-Z0-9-]{1,16}")
BOOK_COLUMNS = ("name", "kind", "call", "ri", "ale", "members", "note", "service")  # core docs/api.md, book_import
# core-channels.csv: what channel_put takes (core docs/api.md at ebb2e76, "The channel plan's other calls"); no frequency
CHANNEL_COLUMNS = ("name", "label", "service", "ant_rx", "ant_tx")
# core-settings.conf: the core settings --fresh sets through settings_set (core docs/api.md at ebb2e76, "settings_set")
CORE_SETTINGS = {"ptt-line": ("RTS", "DTR")}
DUMMY_STEP = "dummy_load"  # the kiosk's SETTINGS > STEPS > DUMMY LOAD: step_prepare, then step_confirm
# SETTINGS > STEPS > ALE ANSWER: grants ale (the called station's answer to an ALE call) as DUMMY LOAD is
# confirmed (Alex, 2026-11-30: "it should grant ale like we grant dummy load"; docs/station-controller.md,
# "Local requests: the steps"), for each service whose table lists it, where the station's radio keys ALE.
ALE_STEP, ALE_MODE = "ale_answer", "ale"
# The map's key line for gale-rx.conf's ale-link (docs/station-controller.md, "ALE link control"), and the start
# of the reason the controller gives while it reads none (tools/ale_ctl.py, Manager.radio): after --fresh set it,
# that reason is a failure, never a not-applicable row.
ALE_LINK_KEY, ALE_LINK_UNSET = "ale-link", "ale-link is not set in gale-rx.conf"
TABLE_DIR = "/etc/greybeard-ale"             # services/, channels/, radios.json, radios/: README's table
# Outgoing audio in RAM (issue #98; Alex, 2026-12-02: "Outgoing audio only"; docs/gale-tx.md, "Outgoing audio in
# RAM"): the tmpfs every outgoing burst is written and read in. Its mount unit is the bare file TX_MOUNT_BARE, which
# the map places at /etc/systemd/system/TX_MOUNT_UNIT. Its size is a station value with a memory ceiling. Recordings are never in it.
TX_DIR = "/run/greybeard/tx"
TX_MOUNT_UNIT = "run-greybeard-tx.mount"
TX_MOUNT_BARE = "ram/run-greybeard-tx.mount"
TX_RAM_MIN_MB, TX_RAM_MAX_MB = 16, 256
TX_MOUNT_FLAGS = ("nosuid", "nodev", "noexec")
SYSTEM_UNIT_DIR = "/etc/systemd/system/"      # a bare file written here makes step 6 reload systemd
# The idle CPU notice (docs/idle-cpu-notice.md): where the map places the sampler's settings (IDLE_CPU_BARE), the core
# reads the sampler's output through core.argv's --idle-cpu-file, and that must be the file the greybeard-health unit
# (HEALTH_UNIT, in DEPLOY_REPO) writes: its --idle-cpu-output, with %h the station user's home.
IDLE_CPU_BARE = "health/idle-cpu.json"
IDLE_CPU_FLAG = "--idle-cpu-file"
HEALTH_UNIT = "deploy/units/greybeard-health.service"
# The commit --fresh deploys is this checkout's HEAD on saga. The station's own checkout of DEPLOY_REPO is moved to it
# (fast-forward except for the private-to-public switch) from a git bundle saga sends, since the station cannot fetch saga (#32); the deploy's checks run
# against that commit first. Tracked deploy helpers must match HEAD. Station inputs come from the operator mirror.
DEPLOY_REPO = "greybeard-ale"
SENT_FILES = ("tools/station_files.py", "tools/deploy_station.py", "tools/fresh_station.py", "station_private/config.json")
# The core --fresh deploys is what is merged: saga's CORE_BRANCH head, in saga's own repository. The station's checkout
# of CORE_REPO moves to it as greybeard-ale's does (a bundle, fast-forward only, clean, just before the deploy), the
# deploy builds it by the map's make line, and the core is restarted on that build.
CORE_REPO = "phoenix_nest_mars"
CORE_BRANCH = "feat/appliance-core"
CORE_SAGA = os.environ.get("GALE_CORE_SAGA_REPO")
# The 857Draws unit's scripts (docs/deploy-station.md, "The DRAWS Pi"): the map's DRAWS_REPO checkout (Har's
# ~/draws-pi-src, a detached worktree of the station's core checkout) moves to the same saga branch head, the same
# way: a bundle, clean, still at the commit saga read, fast-forward only, never forced. The deploy copies the Pi's
# scripts from it.
DRAWS_REPO = "draws"
GUIDE_REPO = "greybeard-guide-agent"
SUITE_REPO = "mars-suite"
# Both are read directly by the runner. It discovers new directories only at startup.
EXTRA_CHECKOUTS = {
    GUIDE_REPO: {"clone": False, "restart_on_update": True},
    SUITE_REPO: {"clone": True, "restart_on_update": False},
}
GUIDE_UNIT = "greybeard-guide-runner.service"


def git_run(path, *args, data=None):
    """git -C path ARGS: (exit code, stdout as text stripped, stderr as text stripped)."""
    r = subprocess.run(["git", "-C", path, *args], input=data, capture_output=True)
    return r.returncode, r.stdout.decode(errors="replace").strip(), r.stderr.decode(errors="replace").strip()


# mARScom#4: the index assembles each published pair as a new single-parent commit on the recorded base (mARScom
# station-tree.py: identity mARScom <build@localhost>, one fixed subject per repository), so a station on one pair
# is never behind the next. No MIL-STD or STANAG section governs deploy ancestry.
ASSEMBLY_IDENT = ("mARScom", "build@localhost")
ASSEMBLY_SUBJECT = {"station": "Assemble mARScom station and test harness", "core": "Assemble mARScom appliance core"}
FACT_FORMAT = "%P%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s"


def commit_facts(path, sha):
    """Parents, identities and subject of commit sha in the repository at path, or None when it cannot be read."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        return None
    r = subprocess.run(["git", "--no-replace-objects", "-C", path, "log", "-1", f"--format={FACT_FORMAT}", sha, "--"],
                       capture_output=True)
    return parse_facts(r.stdout.decode(errors="replace")) if r.returncode == 0 else None


def parse_facts(text):
    parts = text.rstrip("\n").split("\x1f")
    if len(parts) != 6:
        return None
    return {"parents": parts[0].split(), "author": (parts[1], parts[2]), "committer": (parts[3], parts[4]),
            "subject": parts[5]}


def is_assembly(facts, repo, base):
    """True when facts are a generated pair assembly of repo: one parent, the recorded base."""
    kind = "station" if repo == DEPLOY_REPO else "core"
    return bool(facts and facts["parents"] == [base] and facts["author"] == ASSEMBLY_IDENT
                and facts["committer"] == ASSEMBLY_IDENT and facts["subject"] == ASSEMBLY_SUBJECT[kind])


def sibling_refusal(repo, base, station_facts, target_facts):
    """None when the station head and the target are two assemblies on the same recorded base (mARScom#4), else why not."""
    if not re.fullmatch(r"[0-9a-f]{40}", base or ""):
        return "the release records no base to compare the pairs on"
    if not is_assembly(station_facts, repo, base):
        return f"the station's {repo} head is not a mARScom assembly on the recorded base {base[:12]}"
    if not is_assembly(target_facts, repo, base):
        return f"the {repo} commit being deployed is not a mARScom assembly on the recorded base {base[:12]}"
    return None


def sibling_plan(repo, station_head, target_facts, sibling):
    """sibling: {"base": recorded base, "facts": callable(sha) -> facts of the station's head (default: local)}.
    True (and sibling["moved"] set) when the station head may be replaced by the target without a merge."""
    if not sibling or not sibling.get("base"):
        return False
    facts = sibling["facts"](station_head) if sibling.get("facts") else None
    if sibling_refusal(repo, sibling["base"], facts, target_facts):
        return False
    sibling["moved"] = True
    return True


def deploy_commit(repo, station_head, map_name, *, pin=None, dev_head=None, private_saga=None, sibling=None):
    """Return target, bundle (if needed), and whether this is the private-to-public switch."""
    rc, head, _ = git_run(repo, "rev-parse", "--verify", "HEAD^{commit}")
    if rc:
        raise Refused(f"{repo}: no HEAD commit to deploy")
    rc, dirty, _ = git_run(repo, "status", "--porcelain", "--untracked-files=no", "--", map_name, *SENT_FILES)
    if rc or dirty:
        raise Refused(f"{map_name} or the tools --fresh sends differ from HEAD here ({head[:12]}): commit them first; "
                      "--fresh deploys a commit")
    if not re.fullmatch(r"[0-9a-f]{40}", station_head or ""):
        raise Refused(f"the station's {DEPLOY_REPO} checkout has no HEAD commit to move from")
    if pin:
        if head != pin or (station_head != dev_head and
                           git_run(repo, "merge-base", "--is-ancestor", station_head, "refs/remotes/saga/main")[0]):
            raise Refused("pinned checkout moved or station HEAD is not on saga/main")
        if not git_run(repo, "merge-base", "--is-ancestor", head, station_head)[0]:
            return head, None, False  # Already in the station's history.
    if station_head == head:
        return head, None, False
    switch = False
    if not pin and git_run(repo, "merge-base", "--is-ancestor", station_head, head)[0] and \
            sibling_plan(DEPLOY_REPO, station_head, commit_facts(repo, head), sibling):
        r = subprocess.run(["git", "-C", repo, "bundle", "create", "-", "HEAD"], capture_output=True)
        if r.returncode or not r.stdout:
            raise Refused(f"git bundle {head[:12]} failed: {r.stderr.decode(errors='replace').strip()}")
        return head, r.stdout, False
    if not pin and git_run(repo, "merge-base", "--is-ancestor", station_head, head)[0]:
        # Unknown to this clone is never proof of private history. Require the
        # old bare main to vouch for it, then check disjointness after fetch.
        if not private_saga or git_run(private_saga, "merge-base", "--is-ancestor", station_head, SAGA_MAIN)[0]:
            raise Refused(f"the station's {DEPLOY_REPO} checkout is at {station_head[:12]}, which is not behind "
                          f"{head[:12]} here or on private saga main (move it by hand)")
        switch = True
    revisions = ["HEAD"] if switch else ["HEAD", f"^{station_head}"]
    r = subprocess.run(["git", "-C", repo, "bundle", "create", "-", *revisions], capture_output=True)
    if r.returncode or not r.stdout:
        raise Refused(f"git bundle {head[:12]} failed: {r.stderr.decode(errors='replace').strip()}")
    return head, r.stdout, switch


SAGA_MAIN = "refs/heads/main"


def saga_main_refusal(repo, ref="HEAD", saga=None, *, comparison=False):
    """Saga side: None when ref (default HEAD) of repo is the commit of, or an ancestor of, saga's main, else why not
    (issue #230: a deploy ships only what is merged). Reads saga's bare repository directly, so it needs no fetch and
    a stale saga/main ref cannot fool it. saga: GALE_SAGA_REPO, else the URL of repo's `saga` remote."""
    rc, sha, _ = git_run(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if rc or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return f"{repo}: {ref} is not a commit here to deploy"
    if not saga:
        saga = os.environ.get("GALE_SAGA_REPO")
    if not saga:
        rc, saga, _ = git_run(repo, "remote", "get-url", "saga")
        if rc:
            saga = None
    if not saga:
        return "no saga remote or GALE_SAGA_REPO to read main from: cannot tell that the commit is merged"
    rc, main, err = git_run(saga, "rev-parse", "--verify", "--quiet", f"{SAGA_MAIN}^{{commit}}")
    if rc or not re.fullmatch(r"[0-9a-f]{40}", main):
        return f"saga's main cannot be read from {saga}: cannot tell that {sha[:12]} is merged {err}".rstrip()
    if comparison:
        import station_read
        rc, tip, _ = git_run(saga, "rev-parse", "--verify", "refs/heads/" + station_read.DEV_BRANCH)
        if rc or tip != station_read.DEV_PIN or sha != tip or git_run(
                saga, "merge-base", "--is-ancestor", station_read.DEV_BASE, main)[0]:
            return "saga comparison branch or base changed"
        return None
    if git_run(saga, "cat-file", "-e", f"{sha}^{{commit}}")[0] or git_run(saga, "merge-base", "--is-ancestor", sha, main)[0]:
        return (f"{sha[:12]} is not on saga main ({main[:12]}): merge it into saga main first; "
                "a deploy ships only what is merged")
    return None


def core_commit(saga_git, station_head, branch=CORE_BRANCH, repo=CORE_REPO, sibling=None):
    """Check ancestry against Saga's branch and bundle the target when the checkout needs it."""
    ref = f"refs/heads/{branch}"
    what = {CORE_REPO: "the core", DRAWS_REPO: "the 857Draws unit's scripts", GUIDE_REPO: "the guide agent"}.get(repo, repo)
    source = CORE_REPO if repo == DRAWS_REPO else repo
    rc, sha, err = git_run(saga_git, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if rc or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Refused(f"saga's {source} ({saga_git}) has no {branch} branch to deploy {what} from {err}".rstrip())
    # Only an explicitly absent, cloneable checkout gets a full bundle.
    revisions = [ref]
    first_clone = station_head is None and EXTRA_CHECKOUTS.get(repo, {}).get("clone")
    if not first_clone:
        if not re.fullmatch(r"[0-9a-f]{40}", station_head or ""):
            raise Refused(f"the station's {repo} checkout has no HEAD commit to move from")
        if station_head == sha:
            return sha, None, ref
        if (git_run(saga_git, "cat-file", "-e", f"{station_head}^{{commit}}")[0] or
                git_run(saga_git, "merge-base", "--is-ancestor", station_head, sha)[0]):
            if sibling_plan(CORE_REPO, station_head, commit_facts(saga_git, sha), sibling):
                revisions = [ref]  # a full bundle: the target is not a fast-forward of the station's head
                r = subprocess.run(["git", "-C", saga_git, "bundle", "create", "-", *revisions], capture_output=True)
                if r.returncode or not r.stdout:
                    raise Refused(f"git bundle {branch} failed: {r.stderr.decode(errors='replace').strip()}")
                return sha, r.stdout, ref
            raise Refused(f"the station's {repo} checkout is at {station_head[:12]}, which is not behind saga's {branch} "
                          f"({sha[:12]}): it cannot be moved forward to {what} being deployed (move it by hand)")
        revisions.append(f"^{station_head}")
    r = subprocess.run(["git", "-C", saga_git, "bundle", "create", "-", *revisions], capture_output=True)
    if r.returncode or not r.stdout:
        raise Refused(f"git bundle {branch} failed: {r.stderr.decode(errors='replace').strip()}")
    return sha, r.stdout, ref


def refresh_saga_main(repo, saga_git, github, dry, log):
    """Saga only. Fetch privately and guard the fast-forward against concurrent writers."""
    if dry:
        log(f"PLAN saga: fast-forward {repo} main from GitHub main ({github}); preview uses current saga main")
        return None
    tmp = f"refs/fresh/{uuid.uuid4().hex}"
    rc, _, _ = git_run(saga_git, "fetch", "--no-tags", "--no-write-fetch-head", github, f"{SAGA_MAIN}:{tmp}")
    if rc:
        raise Refused(f"{repo}: saga could not fetch GitHub main")
    try:
        rc, new, _ = git_run(saga_git, "rev-parse", "--verify", f"{tmp}^{{commit}}")
        if rc:
            raise Refused(f"{repo}: cannot read fetched GitHub main")
        rc, old, _ = git_run(saga_git, "rev-parse", "--verify", f"{SAGA_MAIN}^{{commit}}")
        if rc:
            raise Refused(f"{repo}: cannot read saga main")
        if git_run(saga_git, "merge-base", "--is-ancestor", old, new)[0]:
            raise Refused(f"{repo}: cannot fast-forward saga main {old[:12]} to GitHub main {new[:12]}")
        if git_run(saga_git, "update-ref", SAGA_MAIN, new, old)[0]:
            raise Refused(f"{repo}: saga main changed or could not be updated")
        log(f"CHECKED {repo}: saga main {old[:12]} -> GitHub main {new[:12]}")
        return new
    finally:
        if git_run(saga_git, "update-ref", "-d", tmp)[0]:
            log(f"WARNING {repo}: could not remove temporary saga ref {tmp}")


def extra_commit(station, repo, head, saga_git=None):
    if not saga_git:
        import deploy_station as ds
        saga_git = os.path.join(ds.setting(ds.station_config(REPO), "repo_dir"), repo + ".git")
    sha, data, ref = core_commit(saga_git, head, "main", repo)
    return {"repo": repo, "from": head, "sha": sha, "ref": ref,
            "bundle": base64.b64encode(data).decode() if data else None}


def needs_runner_restart(c):
    return c["from"] is None or (c["from"] != c["sha"] and EXTRA_CHECKOUTS[c["repo"]]["restart_on_update"])


def clone_extra(path, c):
    """Verify the pinned main in a sibling directory before exposing it to the runner."""
    with tempfile.TemporaryDirectory(dir=os.path.dirname(store_write(path)), prefix=".fresh-") as tmp:
        source = os.path.join(tmp, "main.bundle")
        with open(store_write(source), "wb") as fh:
            fh.write(base64.b64decode(c["bundle"]))
        stage = os.path.join(tmp, "checkout")
        rc, _, _ = git_run(tmp, "clone", "--quiet", "--single-branch", "--branch", "main", source, stage)
        if rc or git_run(stage, "rev-parse", "HEAD")[1] != c["sha"]:
            raise Refused(f"could not clone the planned {c['repo']} commit")
        if git_run(stage, "remote", "remove", "origin")[0]:
            raise Refused(f"could not remove temporary bundle remote for {c['repo']}")
        if os.path.lexists(path):
            raise Refused(f"{path} appeared before clone")
        os.rename(store_write(stage), store_write(path))


def check_mode_results(path):
    """The publisher needs both the tracked rows and the ignored run summaries."""
    table = "docs/mode-table.jsonl"
    rc, dirty, _ = git_run(path, "status", "--porcelain", "--untracked-files=no", "--",
                           table, "docs/mode-table.md")
    if rc:
        raise Refused("cannot check for unpublished mode results")
    rows = set()
    pending = os.path.join(path, "local/test-results/modes/pending")
    try:
        runs = sorted(name for name in os.listdir(pending) if name.endswith(".json"))
    except FileNotFoundError:
        runs = []
    except OSError as exc:
        raise Refused("cannot read pending mode results") from exc
    if not dirty and not runs:
        return
    if dirty:
        # Identify changed rows without printing whole records or logs.
        _, diff, _ = git_run(path, "diff", "--no-ext-diff", "-U0", "HEAD", "--", table)
        for line in diff.splitlines():
            if line.startswith("+{"):
                try:
                    row = json.loads(line[1:])
                    rows.add(f"{row['mode']} {row['direction']}")
                except (ValueError, KeyError, TypeError):
                    pass  # Still refuse with the filename for malformed data.
    for name in runs:
        try:
            with open(os.path.join(pending, name), encoding="utf-8") as source:
                for group in json.load(source)["results"].values():
                    rows.update(f"{mode} {way}" for mode, way in group)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # An unreadable summary still blocks the move.
    details = ", ".join(sorted(rows) + runs + dirty.splitlines())
    raise Refused(f"unpublished mode results in {path} ({details}). Preserve both table files and "
                  "pending summaries. Run python3 -I tools/mode_table.py publish before moving the checkout")


MELPE = "third_party/melpe"
PRIVATE_BRANCH = "pre-public-main"


def station_path(root, rel):
    dest = sf.Path(root, rel)
    if rel not in sf.FILES or dest.resolve() != sf.Path(root).resolve() / rel:
        raise Refused(f"unsafe station file {rel}")
    return store_write(dest)


def private_files(path, commit):
    """Only tracked files disappearing at the switch need restoring."""
    rc, files, _ = git_run(path, "ls-files", "--", *sf.FILES)
    if rc:
        raise Refused("cannot inventory private station files")
    for rel in files.splitlines():
        src = station_path(path, rel)
        if not src.is_file():
            raise Refused(f"missing private station file {rel}")
        for part in (sf.Path(rel), *sf.Path(rel).parents):
            if str(part) == ".":
                continue
            rc, entry, _ = git_run(path, "ls-tree", commit["sha"], str(part))
            if rc or (entry and (str(part) == rel or not entry.startswith("040000 tree "))):
                raise Refused(f"public target cannot host untracked {rel}")
        yield rel


def check_public_switch(path, commit, say=None):
    old, new = commit["from"], commit["sha"]
    if (commit["repo"] != DEPLOY_REPO or commit.get("pinned") or
            git_run(path, "rev-parse", "--is-shallow-repository")[:2] != (0, "false") or
            git_run(path, "merge-base", old, new)[0] != 1):
        raise Refused("public switch requires unrelated greybeard-ale histories")
    if git_run(path, "show-ref", "--verify", "--quiet", "refs/heads/" + PRIVATE_BRANCH)[0] != 1:
        raise Refused(f"cannot switch twice: check {PRIVATE_BRANCH}")
    rc, main, _ = git_run(path, "rev-parse", "--verify", "--quiet", SAGA_MAIN)
    if rc not in (0, 1) or (rc == 0 and git_run(path, "merge-base", "--is-ancestor", main, old)[0]):
        raise Refused("public switch would overwrite a different local main")
    if say and rc == 0 and main != old:
        say(f"PLAN preserve local main {main[:12]} as an ancestor of {PRIVATE_BRANCH} ({old[:12]})")
    # Refuse a target that tracks the side-load or redirects its parent.
    rc, parent, _ = git_run(path, "ls-tree", new, "third_party")
    if (rc or (parent and not parent.startswith("040000 tree ")) or
            git_run(path, "ls-tree", new, MELPE)[:2] != (0, "")):
        raise Refused("public target cannot host untracked MELPe")
    src = os.path.join(path, MELPE)
    if os.path.islink(os.path.dirname(src)) or os.path.islink(src) or (os.path.exists(src) and not os.path.isdir(src)):
        raise Refused("unsafe MELPe directory")
    # No exclude rules here: ignored files need the same protection. Keep raw
    # NUL-separated names so whitespace and non-UTF-8 paths compare exactly.
    def names(*args):
        result = subprocess.run(["git", "-C", path, *args], capture_output=True)
        if result.returncode:
            raise Refused("cannot check untracked paths for public switch")
        return set(result.stdout.split(b"\0")) - {b""}

    others = names("ls-files", "--others", "-z", "--", ".", f":(exclude){MELPE}")
    targets = names("ls-tree", "-r", "-z", "--name-only", new)
    # A local file (including a symlink) can also block a target directory.
    for target in targets:
        part = target
        while part:
            if part in others:
                raise Refused("public switch would overwrite an untracked or ignored path")
            part = os.path.dirname(part)
        # Git does not list empty directories among untracked files.
        local = os.path.join(path, os.fsdecode(target))
        if not os.path.islink(local) and os.path.isdir(local):
            raise Refused("public switch would overwrite a local directory")
    return len(others)


def switch_public(path, commit, say):
    """Called after the staged build and the final clean checkout check."""
    src = store_write(os.path.realpath(os.path.join(path, MELPE)))
    backup = None
    files = list(private_files(path, commit))
    if files or os.path.isdir(src):
        rc, gd, _ = git_run(path, "rev-parse", "--absolute-git-dir")
        if rc:
            raise Failed("cannot locate git directory for MELPe backup")
        root = tempfile.mkdtemp(prefix="private-", dir=store_write(os.path.realpath(gd)))
        saved = {}
        for rel in files:
            original = station_path(path, rel)
            copy = sf.Path(root, rel)
            copy.parent.mkdir(parents=True, exist_ok=True)
            saved[rel] = sha_file(original)
            shutil.copy2(original, store_write(copy))
            if sha_file(copy) != saved[rel]:
                raise Failed(f"station file backup failed SHA256 verification: {rel}")
    if os.path.isdir(src):
        backup = os.path.join(root, "melpe")
        say(f"Saving MELPe at {backup}")
        sums = tree_sums(src)
        shutil.copytree(src, store_write(backup), symlinks=True)
        if tree_sums(backup) != sums:
            raise Failed("MELPe backup failed SHA256 verification")
    if git_run(path, "branch", PRIVATE_BRANCH, commit["from"])[0]:
        raise Failed(f"cannot save private HEAD as {PRIVATE_BRANCH}")
    rc, _, err = git_run(path, "checkout", "--quiet", "--no-overwrite-ignore", "-B", "main", commit["sha"])
    if rc:
        raise Failed(f"public checkout failed: {err}")
    for rel in files:
        dest = station_path(path, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(sf.Path(root, rel), store_write(dest))
        if sha_file(dest) != saved[rel]:
            raise Failed(f"station file restore failed SHA256 verification: {rel}, backup at {root}")
        say(f"RESTORED untracked {rel} (SHA256 verified)")
    if backup:
        # Ignored build outputs and other untracked files can survive checkout.
        def survivors(directory, names):
            dest = os.path.join(src, os.path.relpath(directory, backup))
            return [name for name in names if os.path.lexists(os.path.join(dest, name))
                    and (os.path.islink(os.path.join(dest, name)) or not os.path.isdir(os.path.join(dest, name)))]

        shutil.copytree(backup, store_write(src), symlinks=True, dirs_exist_ok=True, ignore=survivors)
        if tree_sums(src) != sums:
            raise Failed(f"MELPe restore failed SHA256 verification; backup retained at {backup}")
        say("RESTORED untracked MELPe (SHA256 verified)")
    if git_run(path, "status", "--porcelain", "--untracked-files=no", "--", ".", f":(exclude){MELPE}")[:2] != (0, ""):
        raise Failed("public checkout has changes outside the MELPe side-load")
    say(f"SWITCHED {DEPLOY_REPO} to public main {commit['sha'][:12]}, saved private HEAD as {PRIVATE_BRANCH}")


def take_commit(path, commit, bundle_dir_name=None, *, say=None):
    """Check the starting HEAD, cleanliness and permitted move. Only the initial
    fetch gets a bundle name and changes the object store and FETCH_HEAD."""
    repo = commit.get("repo", DEPLOY_REPO)
    rc, head, _ = git_run(path, "rev-parse", "--verify", "HEAD^{commit}")
    if rc or head != commit["from"]:
        raise Refused(f"the {repo} checkout is at {head[:12] or 'no commit'}, not {commit['from'][:12]} as read "
                      "from saga a moment ago; nothing was changed")
    if repo == DEPLOY_REPO and head != commit["sha"]:
        check_mode_results(path)
    untracked = "normal" if repo in EXTRA_CHECKOUTS else "no"
    rc, dirty, _ = git_run(path, "status", "--porcelain", f"--untracked-files={untracked}")
    if rc or dirty:
        if repo in EXTRA_CHECKOUTS:
            raise Refused(f"the {repo} checkout has local changes or cannot be checked")
        raise Refused(f"the {repo} checkout has changes to tracked files: it is moved to the commit being "
                      "deployed only when clean; nothing was changed")
    if bundle_dir_name and commit.get("bundle"):
        rc, gd, err = git_run(path, "rev-parse", "--absolute-git-dir")
        if rc:
            raise Refused(f"the {repo} checkout's git directory cannot be found: {err}")
        bpath = os.path.join(gd, bundle_dir_name)
        with open(store_write(bpath, []), "wb") as fh:
            fh.write(base64.b64decode(commit["bundle"]))
        try:
            rc, _, err = git_run(path, "fetch", "--quiet", "--no-tags", bpath, commit.get("ref") or "HEAD")
        finally:
            os.remove(store_write(bpath, []))
        if rc:
            raise Refused(f"the commit being deployed could not be fetched from saga's bundle: {err}")
        if git_run(path, "rev-parse", "FETCH_HEAD")[1] != commit["sha"]:
            raise Refused("saga's bundle does not carry the commit being deployed")
    kept = None
    if commit.get("public_switch"):
        kept = check_public_switch(path, commit, say)
    elif not commit.get("pinned") and git_run(path, "merge-base", "--is-ancestor", head, commit["sha"])[0]:
        why = sibling_refusal(repo, commit.get("sibling"), commit_facts(path, head), commit_facts(path, commit["sha"])) \
            if commit.get("sibling") else "not a sibling pair"
        if why:
            raise Refused(f"{commit['sha'][:12]} is not ahead of the checkout's {head[:12]}; nothing was changed"
                          + ("" if not commit.get("sibling") else f" ({why})"))
    rc, added, _ = git_run(path, "diff", "--name-only", "--no-renames", "--diff-filter=A", head, commit["sha"])
    there = [f for f in added.splitlines() if os.path.lexists(os.path.join(path, f))]
    if rc or there:
        raise Refused(f"the {repo} checkout holds untracked files the commit being deployed adds "
                      f"({', '.join(there[:5]) or 'unreadable'}): the fast-forward would refuse; nothing was changed")
    return kept


def move_checkout(path, sha, repo=DEPLOY_REPO, *, pinned=False, sibling=False):
    """Station side: fast-forward the checkout at path to sha. Raises Failed. sibling: the target is another pair on
    the same base (take_commit verified it); reset --keep moves HEAD and refuses over any local change."""
    if sibling:
        rc, _, err = git_run(path, "reset", "--keep", "--quiet", sha)
    elif pinned:
        rc, _, err = git_run(path, "checkout", "--quiet", "--detach", "--no-overwrite-ignore", sha)
    else:
        rc, _, err = git_run(path, "merge", "--ff-only", "--quiet", sha)
    if rc or git_run(path, "rev-parse", "HEAD")[1] != sha:
        raise Failed(f"the {repo} checkout did not move to {sha[:12]}: {err}")


def move_sibling(path, c, say):
    """Station side of mARScom#4: replace the pair at c["from"] with the pair c["sha"] on the same base c["sibling"]."""
    move_checkout(path, c["sha"], c["repo"], sibling=True)
    say(f"moved from sibling pair {c['from'][:12]} to {c['sha'][:12]} (same base {c['sibling'][:12]})")


def payload_commits(p):
    """The commits a payload moves checkouts to: p["commits"], or the one p["commit"] of a payload before the core's."""
    return list(p.get("commits") or ([p["commit"]] if p.get("commit") else []))
T2_ENV = "test/gale-roundtrip.env"
API_WAIT_S = 60                              # a first start makes the station's keys
UNIT_WAIT_S = 60


class Refused(Exception):
    """Refused before anything changed (exit 2)."""


class Failed(Exception):
    """A step failed after a change (exit 1). The message names it; nothing is undone or deleted."""


# ---- the mask --------------------------------------------------------------------------------

class Mask:
    """Every value the bare files carry, replaced by its role, longest first."""

    def __init__(self, pairs=()):
        self.pairs = []
        for v, role in pairs:
            self.add(v, role)

    def add(self, value, role):
        if value and len(value) >= 3 and all(value != v for v, _ in self.pairs):
            self.pairs.append((value, role))
            self.pairs.sort(key=lambda p: -len(p[0]))

    def __call__(self, text):
        for v, role in self.pairs:
            text = re.sub(r"(?<![A-Za-z0-9])" + re.escape(v) + r"(?![A-Za-z0-9])", role, text, flags=re.I)
        return text


# ---- the bare files --------------------------------------------------------------------------

def local_bare_file(root, rel):
    path = os.path.join(root, rel)
    if os.path.isfile(path) and not os.path.islink(path):
        with open(path, "rb") as fh:
            return fh.read()
    return None


def read_bare(source, stations=STATIONS):
    """{station: {relative path: bytes}} from a local DIR or HOST:DIR (one ssh tar, read in memory; nothing
    is written here). Only each station's own folder is read."""
    out = {st: {} for st in stations}
    if re.fullmatch(r"[A-Za-z0-9_.-]+:.+", source) and not os.path.isdir(source):
        host, d = source.split(":", 1)
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                            "tar -C " + shlex.quote(d) + " -cf - " + " ".join(shlex.quote(s) for s in stations)],
                           capture_output=True, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise Refused(f"the bare files cannot be read from {host}: {r.stderr.decode(errors='replace').strip()[-200:]}")
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tf:
            for mem in tf.getmembers():
                parts = mem.name.lstrip("./").split("/", 1)
                if mem.isfile() and len(parts) == 2 and parts[0] in out:
                    out[parts[0]][parts[1]] = tf.extractfile(mem).read()
        return out
    for st in stations:
        root = os.path.join(source, st)
        if not os.path.isdir(root):
            continue
        for dp, dns, fns in os.walk(root):
            dns.sort()
            for fn in fns:
                rel = os.path.relpath(os.path.join(dp, fn), root)
                data = local_bare_file(root, rel)
                if data is not None:
                    out[st][rel] = data
    return out


def identity_addresses(data):
    """Valid calls in order in an own-address file, as the core reads it (core.cpp:278-293): one per
    line, # starts a comment, the first word upper-cased with @ dropped."""
    for ln in data.decode(errors="replace").splitlines():
        w = ln.split("#", 1)[0].split()
        if w:
            a = w[0].upper().replace("@", "")
            if CALL_RE.fullmatch(a) and a != "ALL":
                yield a


def parse_argv(data):
    """core.argv: the core's command line, as a shell would split it (backslash-newlines joined)."""
    return shlex.split(data.decode().replace("\\\n", " "))


def argv_flag(argv, flag):
    vals = [argv[i + 1] for i, t in enumerate(argv[:-1]) if t == flag]
    vals += [t.split("=", 1)[1] for t in argv if t.startswith(flag + "=")]
    return vals


def conf_station(data):
    """The last non-blank `station =` in an appliance.conf, as config.cpp reads it, or None."""
    v = None
    for ln in data.decode(errors="replace").splitlines():
        ln = ln.split("#", 1)[0]
        mt = re.match(r"\s*station\s*=\s*(.*?)\s*$", ln)
        if mt:
            x = mt.group(1)
            if len(x) >= 2 and x[0] == x[-1] == '"':
                x = x[1:-1]
            if x:
                v = x
    return v


def env_values(data):
    out = {}
    for ln in data.decode(errors="replace").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def runtime_value(value):
    """A map key line's VALUE with a leading %t/ made the station user's runtime directory (systemd's %t, as the
    scanner's drop-in reads it: XDG_RUNTIME_DIR, else /run/user/UID). --fresh runs as the station user."""
    if value.startswith("%t/"):
        return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", value[3:])
    return value


def conf_keys(text):
    """A key = value file's settings as gale-rx reads them (radio_mode.read_kv): # starts a comment, keys are
    lower-cased, and the last line that sets a key wins."""
    out = {}
    for ln in text.splitlines():
        k, sep, v = ln.split("#", 1)[0].partition("=")
        if sep:
            out[k.strip().lower()] = v.strip()
    return out


def with_keys(text, keys):
    """text, a key = value file, with each of keys ({key: value}) set, as the map's key lines say: the first line
    that sets a key takes the value and any later line that sets it goes; a key no line sets is added at the end.
    Every other line is kept as it is."""
    out, done = [], set()
    for ln in text.splitlines():
        k, sep, _ = ln.split("#", 1)[0].partition("=")
        key = k.strip().lower()
        if sep and key in keys:
            if key not in done:
                done.add(key)
                out.append(f"{key} = {keys[key]}")
            continue
        out.append(ln)
    missing = [k for k in keys if k not in done]
    if missing:
        out.append("# set by --fresh, from the station map's key lines (docs/deploy-station.md, \"The map\")")
        out += [f"{k} = {keys[k]}" for k in missing]
    return "\n".join(out) + "\n"


def table_target(rel):
    """Where README's table puts a services/, channels/ or radios bare file, or None."""
    if re.fullmatch(r"services/[a-z0-9_-]+\.json|channels/[a-z0-9_-]+\.json|radios\.json|radios/[A-Za-z0-9_.-]+\.json", rel):
        return os.path.join(TABLE_DIR, rel)
    return None


def one_master_problem(rel, repo, src, master, bare):
    """Check a bare table against the bytes the deploy map copies from the repository."""
    if bare is None:
        return f"{rel} is missing (expected {repo}:{src})"
    if master != bare:
        tgt = table_target(rel)
        placement = f", which the map copies to {tgt}" if tgt else ""
        return f"{rel} differs from {repo}:{src}{placement}: one master; make them the same"
    return None


def identities(files):
    """{service: (identity file relative to gale-dir, its addresses in file order)} for each worked table
    that names an identity file; and the list of table problems."""
    out, probs = {}, []
    for rel, data in sorted(files.items()):
        mt = re.fullmatch(r"services/([a-z0-9_-]+)\.json", rel)
        if not mt:
            continue
        try:
            t = json.loads(data)
        except ValueError as ex:
            probs.append(f"{rel} is not JSON: {ex}")
            continue
        if t.get("service") != mt.group(1):
            probs.append(f"{rel}: its service is not its file's stem")
            continue
        idf = (t.get("keying") or {}).get("identity_file")
        if t.get("worked") is True and idf:
            data = files.get(os.path.join("identity", idf))
            out[mt.group(1)] = (idf, list(identity_addresses(data or b"")))
    return out, probs


# ---- the 5066 node address (docs/deploy-station.md, "The 5066 node address") -------------------------------
# One value per station per service, set in the bare files only: identity/<service>/own_5066_address.txt, beside
# own_address.txt. STANAG 5066 node addresses are 28 bits (Annex A, A.2.2.28.1); 0 and 0x0FFFFFFF (all stations)
# are not a node's. The peer map is never typed: --fresh builds peer/<service>/peer_5066_addresses.txt for each
# station from the other station's identity address and 5066 address in that service. No value is ever printed.
S5066_OWN = "own_5066_address.txt"
S5066_PEERS = "peer_5066_addresses.txt"
GALE_LOCAL = "greybeard-ale/local"  # under HOME: where the controller reads identity/ and peer/ (station_values.py)
S5066_RE = re.compile(r"0x[0-9A-Fa-f]{1,7}")
S5066_MAX = 0x0FFFFFFE


def s5066_value(data):
    """(the address as an int, None), (None, None) for a file with no value, or (None, why) for one that does not
    parse. One value line; # starts a comment."""
    vals = [ln.split("#", 1)[0].strip() for ln in data.decode(errors="replace").splitlines()]
    vals = [v for v in vals if v]
    if not vals:
        return None, None
    if len(vals) > 1 or not S5066_RE.fullmatch(vals[0]):
        return None, "it is not one value, 0x and 1 to 7 hex digits (28 bits, STANAG 5066 Annex A)"
    a = int(vals[0], 16)
    if not 1 <= a <= S5066_MAX:
        return None, "0 and 0x0FFFFFFF (all stations) are not a node's address"
    return a, None


def arq_services(files):
    """The services a station runs ARQ in: each worked table that transmits and lists the ale waveform (the 5066
    node rides an ALE link, docs/station-controller.md, "The 5066 node")."""
    out = []
    for rel, data in sorted(files.items()):
        mt = re.fullmatch(r"services/([a-z0-9_-]+)\.json", rel)
        if not mt:
            continue
        try:
            t = json.loads(data)
        except ValueError:
            continue
        if t.get("worked") is True and t.get("transmit") is True and ALE_MODE in ((t.get("radio") or {}).get("waveforms") or []):
            out.append(mt.group(1))
    return out


def s5066_own(files, svc):
    """(address or None, why or None) of a station's own 5066 node address in svc; why says what is missing."""
    data = files.get(os.path.join("identity", svc, S5066_OWN))
    if data is None:
        return None, f"identity/{svc}/{S5066_OWN} is missing"
    a, why = s5066_value(data)
    if a is None:
        return None, f"identity/{svc}/{S5066_OWN} " + (why or "holds no value")
    return a, None


def add_peer_files(sets):
    """Each station's peer/<service>/peer_5066_addresses.txt, built from the other stations' identity address and
    5066 address in each service it runs ARQ in: one line per self address (141B A.4.3.2), book call first.
    A peer with either missing is left out (T2 names it). Refused when the bare files hold a peer/ file of their own,
    as it is generated here."""
    for st, files in sets.items():
        if any(r.startswith("peer/") for r in files):
            raise Refused(f"{st}'s bare files hold a peer/ file: --fresh builds the peer map, it is never typed")
    for st, files in sets.items():
        try:
            book = list(csv.DictReader(io.StringIO(files.get("book.csv", b"").decode())))
        except (UnicodeDecodeError, csv.Error):
            raise Refused(f"{st}'s book.csv does not parse") from None
        for svc in arq_services(files):
            lines = []
            for o, ofiles in sorted(sets.items()):
                if o == st:
                    continue
                addresses = identities(ofiles)[0].get(svc, (None, []))[1]
                a, _ = s5066_own(ofiles, svc)
                if addresses and a is not None:
                    # Only identity data establishes membership. The book chooses the display label.
                    call = next((r["call"] for r in book if r.get("service") == svc
                                 and r.get("call") in addresses), addresses[0])
                    lines.extend(f"{addr} 0x{a:07X}" for addr in dict.fromkeys([call, *addresses]))
            files[os.path.join("peer", svc, S5066_PEERS)] = (
                "# built by --fresh from the other station's bare files: ALE-ADDRESS 5066-ADDRESS\n"
                + "".join(x + "\n" for x in lines)).encode()
    return sets


def with_shipped_tables(files, shipped):
    """files with each service table of shipped (a plans/services directory) that files does not replace: the tables
    that an installed station runs."""
    out = dict(files)
    for fn in sorted(os.listdir(shipped)) if os.path.isdir(shipped) else ():
        if fn.endswith(".json"):
            with open(os.path.join(shipped, fn), "rb") as fh:
                out.setdefault(f"services/{fn}", fh.read())
    return out


def peer_lines(data):
    """The 'ALE-ADDRESS 5066-ADDRESS' lines of a peer map that the controller takes."""
    out = []
    for ln in data.decode(errors="replace").splitlines():
        w = ln.split("#", 1)[0].split()
        if len(w) == 2 and S5066_RE.fullmatch(w[1]) and 1 <= int(w[1], 16) <= S5066_MAX:
            out.append(w)
    return out


def install_peer_files(files_root, station, files, shipped):
    """The peer maps of an installed station, {relative path: bytes}, built from the station files of all STATIONS
    under files_root. Refused when a folder holds a peer/ file, or when a service that the station runs ARQ in gets no
    peer: the reason names stations, services and files, never a value."""
    sets = {station: files}
    for st in STATIONS:
        if st != station and os.path.isdir(os.path.join(files_root, st)):
            sets[st] = read_install_files(files_root, st)
    for st, f in sorted(sets.items()):
        if any(r.startswith("peer/") for r in f):
            raise Refused(f"{st}'s station-files folder holds a peer/ file: --fresh builds the peer map, it is never "
                          "typed")
    sets = {st: with_shipped_tables(f, shipped) for st, f in sets.items()}
    maps = {r: d for r, d in add_peer_files(sets)[station].items() if r.startswith("peer/")}
    for svc in arq_services(sets[station]):
        if peer_lines(maps[os.path.join("peer", svc, S5066_PEERS)]):
            continue
        why = []
        for o in STATIONS:
            if o == station:
                continue
            if o not in sets:
                why.append(f"there is no station-files folder for {o}")
                continue
            if not identities(sets[o])[0].get(svc, (None, []))[1]:
                why.append(f"{o} has no identity address in {svc}")
            missing = s5066_own(sets[o], svc)[1]
            if missing:
                why.append(f"{o}: {missing}")
        raise Refused(f"{station} {svc}: the 5066 peer map would hold no peer: " + "; ".join(why))
    return maps


def s5066_t2(sets, stations=STATIONS):
    """T2's 5066 node address check, from the bare files on saga: every service a station runs ARQ in has a value,
    and no two stations share one (compared across all the stations' bare files, whatever `stations` names). Each
    FAIL names the station and the service only, never a value."""
    fails, seen = [], {}
    for st, files in sorted(sets.items()):
        for svc in arq_services(files):
            a, why = s5066_own(files, svc)
            if a is None:
                if st in stations:
                    fails.append(f"FAIL {st} {svc}: no 5066 node address: {why} (STANAG 5066 ARQ runs in {svc})")
                continue
            seen.setdefault(a, []).append((st, svc))
    for a, who in seen.items():
        if len({st for st, _ in who}) > 1 and any(st in stations for st, _ in who):
            fails.append("FAIL " + " and ".join(f"{st} {svc}" for st, svc in who) + ": the same 5066 node address "
                         "(each station's must be its own)")
    return fails


def tx_mount_problems(data):
    """Why the bare mount unit for the RAM outbox is refused ([] when it is not): a tmpfs at TX_DIR, size TX_RAM_MIN_MB
    to TX_RAM_MAX_MB (size=NM, or NK/NG), mode 0700 owned by a numeric uid and gid (the station user's: the kernel's
    tmpfs takes no name), nosuid, nodev, noexec, and installed for multi-user.target. The values are never echoed."""
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return [f"{TX_MOUNT_BARE} is not text"]
    sec, kv = None, {}
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln[0] in "#;":
            continue
        if ln.startswith("[") and ln.endswith("]"):
            sec = ln[1:-1]
            continue
        k, sep, v = ln.partition("=")
        if sep and sec:
            kv[(sec, k.strip())] = v.strip()
    out = []
    for key, want in ((("Mount", "What"), "tmpfs"), (("Mount", "Type"), "tmpfs"), (("Mount", "Where"), TX_DIR),
                      (("Install", "WantedBy"), "multi-user.target")):
        if kv.get(key) != want:
            out.append(f"{TX_MOUNT_BARE}: [{key[0]}] {key[1]} must be {want}")
    opts = {}
    for o in (kv.get(("Mount", "Options")) or "").split(","):
        k, _, v = o.strip().partition("=")
        if k:
            opts[k] = v
    mt = re.fullmatch(r"([0-9]{1,7})([kKmMgG])", opts.get("size", ""))
    mb = None if not mt else int(mt.group(1)) * {"k": 1 / 1024, "m": 1, "g": 1024}[mt.group(2).lower()]
    if mb is None:
        out.append(f"{TX_MOUNT_BARE}: Options must give size=N with K, M or G (the RAM outbox is capped)")
    elif not TX_RAM_MIN_MB <= mb <= TX_RAM_MAX_MB:
        out.append(f"{TX_MOUNT_BARE}: size must be {TX_RAM_MIN_MB}M to {TX_RAM_MAX_MB}M (the RAM outbox's cap)")
    if opts.get("mode") != "0700":
        out.append(f"{TX_MOUNT_BARE}: Options must give mode=0700 (the station user's own)")
    if not (re.fullmatch(r"[0-9]{1,9}", opts.get("uid", "")) and re.fullmatch(r"[0-9]{1,9}", opts.get("gid", ""))):
        out.append(f"{TX_MOUNT_BARE}: Options must give the station user's uid= and gid= as numbers")
    elif opts["uid"] == "0":
        out.append(f"{TX_MOUNT_BARE}: the RAM outbox belongs to the station user, not root")
    missing = [f for f in TX_MOUNT_FLAGS if f not in opts]
    if missing:
        out.append(f"{TX_MOUNT_BARE}: Options must give {', '.join(missing)}")
    return out


def gale_key_tx_problems(data):
    """gale-key.conf, where the map places one: its outbox is the RAM outbox and its keyed-dir lies in it, so a key
    reads and writes no disk (issue #98)."""
    kv = conf_keys(data.decode(errors="replace"))
    out = []
    if kv.get("outbox") != TX_DIR:
        out.append(f"gale-key.conf's outbox must be the RAM outbox {TX_DIR}")
    kd = kv.get("keyed-dir") or ""
    if not kd.startswith(TX_DIR + "/") or ".." in kd.split("/"):
        out.append(f"gale-key.conf's keyed-dir must lie in the RAM outbox {TX_DIR}")
    return out


def idle_cpu_argv_problems(m, argv, blob):
    """core.argv's --idle-cpu-file, where the map places IDLE_CPU_BARE: given once, and the file HEALTH_UNIT writes
    (its --idle-cpu-output, %h the station user's home). The home is where core.argv's program sits: the map's
    CORE_REPO checkout is ~/<path>, so the program's path up to /<path>/ is the home. Returns the causes."""
    if not any(e["kind"] == "bare" and e["src"] == IDLE_CPU_BARE for e in m["entries"]):
        return []
    unit = blob(DEPLOY_REPO, HEALTH_UNIT) or b""
    try:
        words = shlex.split(" ".join(ln for ln in unit.decode(errors="replace").splitlines()
                                     if ln.startswith("ExecStart=")))
    except ValueError:
        words = []
    out_ = argv_flag(words, "--idle-cpu-output")
    if len(out_) != 1 or not out_[0].startswith("%h/"):
        return [f"{DEPLOY_REPO}:{HEALTH_UNIT} gives no --idle-cpu-output under %h, so --fresh cannot tell the file "
                f"core.argv's {IDLE_CPU_FLAG} must name"]
    co = (m.get("repos") or {}).get(CORE_REPO)
    rel = os.path.relpath(co, "/nonexistent-home") if co else ".."
    prog = argv[0] if argv else ""
    mark = "/" + rel + "/"
    at = prog.find(mark, 1) if prog.startswith("/") and not rel.startswith("..") else -1
    home = prog[:at] if at > 0 else None
    if home is None:
        return [f"core.argv's program is not in the map's {CORE_REPO} checkout (~/...), so --fresh cannot tell the "
                f"station user's home for {IDLE_CPU_FLAG}"]
    want = os.path.normpath(home + "/" + out_[0][len("%h/"):])
    got = argv_flag(argv, IDLE_CPU_FLAG)
    if not got:
        return [f"core.argv gives no {IDLE_CPU_FLAG}, and the map places {IDLE_CPU_BARE} (the idle CPU notice): "
                f"add `{IDLE_CPU_FLAG} {want}` to core.argv, the file {HEALTH_UNIT} writes"]
    if len(got) != 1 or os.path.normpath(got[0]) != want:
        return [f"core.argv's {IDLE_CPU_FLAG} is not {want}, the file {HEALTH_UNIT} writes: give "
                f"`{IDLE_CPU_FLAG} {want}` once in core.argv"]
    return []


ROLES = ("calling", "data", "voice")


def add_role_rows(svc, table, planned, chan_rows, causes):
    """The calling, data and voice rows of a service's channel table ({LABEL: channel}) that planned, {(service, NAME):
    row}, lacks, added to both; each row of the plan that the table gives a role gets it. A row already there wins."""
    # channels.follow_on selects traffic by ale_role. Keep the role local for readback.
    for name, channel in table.items():
        role = channel.get("ale_role")
        if role not in ROLES:
            continue
        if not CALL_RE.fullmatch(name):
            causes.append(f"the {svc} {role} channel is not a designator")
            continue
        if (svc, name) not in planned:
            row = {"name": channel["label"], "service": svc}
            planned[svc, name] = row
            chan_rows.append(row)
        planned[svc, name]["ale_role"] = role


def worked_channel_tables(files, plans):
    """{service: {LABEL: channel}} of each service that an installed station works: the station files' tables over
    those shipped in plans (the checkout's plans directory)."""
    out = {}
    for rel, data in sorted(with_shipped_tables(files, os.path.join(plans, "services")).items()):
        mt = re.fullmatch(r"services/([a-z0-9_-]+)\.json", rel)
        if not mt:
            continue
        svc = mt.group(1)
        try:
            table = json.loads(data)
        except ValueError:
            continue  # install.sh refuses it
        if not isinstance(table, dict) or table.get("worked") is not True:
            continue
        channels = files.get(f"channels/{svc}.json")
        if channels is None:
            path = os.path.join(plans, "channels", f"{svc}.json")
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                channels = fh.read()
        try:
            out[svc] = {c["label"].upper(): c for c in json.loads(channels)["channels"]}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Refused(f"channels/{svc}.json has no readable channel list") from None
    return out


def install_channel_plan(files, plans):
    """(core-channels.csv of an installed station, rows added): the operator's file as typed, then the calling, data and
    voice rows of each worked service that it lacks. With nothing to add, the operator's file as it is (or None)."""
    data = files.get("core-channels.csv")
    text, head, typed = "", ["name", "service"], []
    if data is not None:
        try:
            text = data.decode()
            reader = csv.DictReader(io.StringIO(text), strict=True)
            head, typed = reader.fieldnames or [], list(reader)
        except (UnicodeDecodeError, csv.Error):
            raise Refused("core-channels.csv does not parse") from None
        if not {"name", "service"} <= set(head):
            raise Refused("core-channels.csv must have the columns name and service")
    planned = {(r.get("service"), (r.get("name") or "").strip().upper()): {} for r in typed}
    added, causes = [], []
    for svc, table in worked_channel_tables(files, plans).items():
        add_role_rows(svc, table, planned, added, causes)
    if causes:
        raise Refused("; ".join(causes))
    if not added:
        return data, 0
    buf = io.StringIO(text or "name,service\n")
    buf.seek(0, io.SEEK_END)
    if text and not text.endswith("\n"):
        buf.write("\n")
    csv.DictWriter(buf, fieldnames=head, lineterminator="\n", extrasaction="ignore").writerows(added)
    return buf.getvalue().encode(), len(added)


def validate(station, m, sets, blob):
    """Check a station's bare files against the map and the other station's. Returns the facts the
    station side needs; raises Refused naming every cause. blob(repo, src) is the checkout's file at HEAD."""
    files = sets.get(station) or {}
    other = [s for s in sets if s != station]
    causes, notes = [], []
    if not files:
        raise Refused(f"no bare files for {station}")
    real = {r: d for r, d in files.items() if not r.endswith(NOTE_SUFFIXES)}
    notes = sorted(r for r in files if r.endswith(NOTE_SUFFIXES))
    # the core's command line and the call
    argv = None
    if "core.argv" not in real:
        causes.append("core.argv is missing (the core's command line)")
    else:
        try:
            argv = parse_argv(real["core.argv"])
        except ValueError as ex:
            causes.append(f"core.argv does not parse: {ex}")
    call = db_dir = port = None
    if argv:
        st = argv_flag(argv, "--station")
        if len(st) != 1:
            causes.append(f"core.argv gives --station {len(st)} times; it must give the station call once")
        elif not CALL_RE.fullmatch(st[0]) or st[0] == "ALL":
            causes.append("core.argv's --station is not a call (A-Z, 0-9 and -, at most 16; frame.cpp:72-78)")
        else:
            call = st[0]
        dd = argv_flag(argv, "--db-dir")
        want_parent = os.path.join(STORE_ROOT, "greybeard-ale", station)
        if len(dd) != 1 or os.path.dirname(os.path.normpath(dd[0])) != want_parent:
            causes.append(f"core.argv's --db-dir must be one directory in {want_parent} (the station's store)")
        else:
            db_dir = os.path.normpath(dd[0])
        pp = argv_flag(argv, "--api-port")
        if len(pp) != 1 or not pp[0].isdigit():
            causes.append("core.argv gives no --api-port")
        else:
            port = int(pp[0])
        causes += idle_cpu_argv_problems(m, argv, blob)
    # Every worked service's identity includes the station call (rule 12).
    ids, probs = identities(real)
    causes += probs
    if not any(re.fullmatch(r"services/[a-z0-9_-]+\.json", r) for r in real):
        causes.append("no services/<service>.json: the station would work no service")
    # ALE ANSWER: every worked table that sends and offers the ale waveform lists ale in automatic_modes, or
    # --fresh refuses before it changes anything (the step would have nothing to grant)
    service_tables = {}
    for rel in sorted(r for r in real if re.fullmatch(r"services/[a-z0-9_-]+\.json", r)):
        try:
            t = json.loads(real[rel])
        except ValueError:
            continue
        service_tables[os.path.splitext(os.path.basename(rel))[0]] = t
        if t.get("worked") is True and t.get("transmit") is True and ALE_MODE in ((t.get("radio") or {}).get("waveforms") or []) \
                and ALE_MODE not in ((t.get("messages") or {}).get("automatic_modes") or []):
            causes.append(f"{rel}: automatic_modes has no {ALE_MODE}: --fresh grants ALE ANSWER through the steps, "
                          "as DUMMY LOAD (Alex, 2026-11-30)")
    # the 5066 node address: a value that does not parse refuses; an empty file is allowed here and fails T2
    for svc in arq_services(real):
        data = real.get(os.path.join("identity", svc, S5066_OWN))
        if data is not None and s5066_value(data)[1]:
            causes.append(f"identity/{svc}/{S5066_OWN}: {s5066_value(data)[1]}")
    for svc, (idf, addresses) in sorted(ids.items()):
        if not addresses:
            causes.append(f"the {svc} table names identity file {idf}, and identity/{idf} is missing or holds no address")
        elif call and call not in addresses:
            causes.append(f"the {svc} identity file does not include the station call (rule 12)")
    if "appliance.conf" in real and call:
        cs = conf_station(real["appliance.conf"])
        if cs is not None and cs != call:
            causes.append("appliance.conf's station is not core.argv's --station")
    # every file has one place, and every bare line has its file
    bare_lines = {e["src"]: e for e in m["entries"] if e["kind"] == "bare"}
    copies = {e["run"]: e for e in m["entries"] if e["kind"] == "copy"}
    for rel in sorted(real):
        if rel in ("core.argv", "book.csv", "core-channels.csv", "core-settings.conf") or rel.startswith("db-dir/") or rel in bare_lines:
            if rel.startswith("db-dir/") and "/" in rel[len("db-dir/"):]:
                causes.append("a db-dir bare file is in a subfolder; the core's db-dir files are flat")
            continue
        tgt = table_target(rel)
        if tgt and tgt in copies:
            e = copies[tgt]
            problem = one_master_problem(rel, e["repo"], e["src"], blob(e["repo"], e["src"]), real[rel])
            if problem:
                causes.append(problem)
            continue
        causes.append(f"{rel} has no place: no bare line in the map names it")
    for src, e in sorted(bare_lines.items()):
        if src not in real:
            causes.append(f"{src} is missing (the map's {e['line']} places it at {e['run']})")
    # the book: the other station's address, from its own identity file
    book_rows = []
    if "book.csv" in real:
        try:
            rows = list(csv.DictReader(io.StringIO(real["book.csv"].decode())))
            head = tuple(csv.reader(io.StringIO(real["book.csv"].decode())).__next__())
        except (ValueError, StopIteration, UnicodeDecodeError) as ex:
            rows, head = [], ()
            causes.append(f"book.csv does not parse: {ex}")
        if head and not set(head) <= set(BOOK_COLUMNS):
            causes.append(f"book.csv has a column book_import drops: {sorted(set(head) - set(BOOK_COLUMNS))}")
        known = {}
        for o in other:
            for svc, (_, addresses) in identities(sets[o])[0].items():
                known.setdefault(svc, set()).update(addresses)
        for r in rows:
            svc, addr = r.get("service"), r.get("call") or r.get("name")
            addresses = known.get(svc, set())
            if svc not in ids and not any(f"services/{svc}.json" == x for x in real):
                causes.append("a book.csv row names a service this station does not have")
            elif addr not in addresses or (r.get("ale") and r["ale"] not in addresses):
                causes.append("a book.csv row is not the other station's address in its service "
                              "(from the other station's identity file)")
            else:
                book_rows.append((svc, addr))
        if not rows:
            causes.append("book.csv holds no row")
    else:
        causes.append("book.csv is missing (the other station's address, for the book)")
    # Start with the operator's rows. The controller's table can be bare or a map copy.
    chan_rows = []
    if "core-channels.csv" in real:
        tables = {}
        for svc in service_tables:
            path = f"channels/{svc}.json"
            data = real.get(path)
            entry = copies.get(table_target(path))
            if data is None and entry:
                data = blob(entry["repo"], entry["src"])
                if data is None:
                    causes.append(f"cannot read the mapped {path}")
            if data is not None:
                try:
                    tables[svc] = {c["label"].upper(): c for c in json.loads(data)["channels"]}
                except (ValueError, KeyError, TypeError, AttributeError):
                    causes.append(f"{path} has no readable channel list")
        try:
            text = real["core-channels.csv"].decode()
            head = tuple(next(csv.reader(io.StringIO(text))))
            rows = list(csv.DictReader(io.StringIO(text)))
        except (ValueError, StopIteration, UnicodeDecodeError) as ex:
            head, rows = (), []
            causes.append(f"core-channels.csv does not parse: {ex}")
        if head and (head[0] != "name" or not set(head) <= set(CHANNEL_COLUMNS) or "service" not in head):
            causes.append(f"core-channels.csv's columns must be name and service, with any of {', '.join(CHANNEL_COLUMNS)}")
        for r in rows:
            svc, name = r.get("service"), (r.get("name") or "").strip()
            if f"services/{svc}.json" not in real:
                causes.append("a core-channels.csv row names a service this station has no table for")
            elif not CALL_RE.fullmatch(name.upper()):
                causes.append("a core-channels.csv row's name is not a designator")
            elif svc in tables and name.upper() not in tables[svc]:
                causes.append(f"a core-channels.csv row is not in channels/{svc}.json (the controller's table)")
            else:
                chan_rows.append({k: name if k == "name" else r[k] for k in CHANNEL_COLUMNS if r.get(k) is not None})
        planned = {(c["service"], c["name"].upper()): c for c in chan_rows}
        for svc, t in service_tables.items():
            if t.get("worked") is not True:
                continue
            add_role_rows(svc, tables.get(svc, {}), planned, chan_rows, causes)
            park = (t.get("receive") or {}).get("park_channel")
            if t.get("transmit") is True and park and (svc, park.upper()) not in planned:
                causes.append(f"the plan lacks the {svc} park channel: every send would be refused")
    else:
        causes.append("core-channels.csv is missing (the core's channel plan: an empty plan refuses every send)")
    # the core's settings: only the keys --fresh knows, and the PTT line the same as gale-key's
    settings = {}
    if "core-settings.conf" in real:
        for ln in real["core-settings.conf"].decode(errors="replace").splitlines():
            ln = ln.split("#", 1)[0].strip()
            if not ln:
                continue
            k, _, val = ln.partition("=")
            k, val = k.strip(), val.strip().strip('"')
            if k not in CORE_SETTINGS:
                causes.append(f"core-settings.conf sets {k}; --fresh sets only {', '.join(CORE_SETTINGS)}")
            elif val not in CORE_SETTINGS[k]:
                causes.append(f"core-settings.conf's {k} is not one of {', '.join(CORE_SETTINGS[k])}")
            else:
                settings[k] = val
    gk = None
    for ln in (real.get("gale-key.conf") or b"").decode(errors="replace").splitlines():
        ln = ln.split("#", 1)[0]
        if "=" in ln and ln.split("=", 1)[0].strip() == "ptt-line":
            gk = ln.split("=", 1)[1].strip()
    if gk and (settings.get("ptt-line") or "").upper() != gk.upper():
        causes.append("gale-key.conf names a PTT line, and core-settings.conf's ptt-line is not the same: the core and "
                      "kiosk would read another line than gale-key keys")
    # outgoing audio in RAM (issue #98): the mount unit's form and cap, and gale-key's outbox in it
    if TX_MOUNT_BARE in bare_lines and TX_MOUNT_BARE in real:
        causes += tx_mount_problems(real[TX_MOUNT_BARE])
    if "gale-key.conf" in bare_lines and "gale-key.conf" in real:
        causes += gale_key_tx_problems(real["gale-key.conf"])
    if causes:
        raise Refused("; ".join(causes))
    return {"call": call, "argv": argv, "db_dir": db_dir, "port": port, "ids": ids, "notes": notes,
            "book_rows": book_rows, "channels": chan_rows, "settings": settings}


def t2_env(sets):
    """GALE_RT_* for T2, from the bare test/gale-roundtrip.env; each address must be its station's
    identity address (else T2 would check the wrong address)."""
    src = [s for s in sets if T2_ENV in sets[s]]
    if len(src) != 1:
        raise Refused(f"{T2_ENV} must be in exactly one station's bare files (found in {len(src)})")
    env = env_values(sets[src[0]][T2_ENV])
    for st in STATIONS:
        k = f"GALE_RT_{st.upper()}_ADDR"
        addrs = {a for _, addresses in identities(sets.get(st) or {})[0].values() for a in addresses}
        if env.get(k) not in addrs:
            raise Refused(f"{T2_ENV}: {k} is not {st}'s identity address")
    return {k: v for k, v in env.items() if k.startswith("GALE_RT_")}


def mask_pairs(sets, station):
    pairs = []
    for st, files in sets.items():
        for svc, (_, addresses) in identities(files)[0].items():
            for a in addresses:
                pairs.append((a, f"<{st} {svc} address>"))
        for svc in arq_services(files):
            n, _ = s5066_own(files, svc)
            if n is not None:  # every spelling a log could carry
                for v in {f"0x{n:07X}", f"0x{n:07x}", f"0x{n:X}", f"0x{n:x}"}:
                    pairs.append((v, f"<{st} {svc} 5066 address>"))
        if "core.argv" in files:
            for v in argv_flag(parse_argv(files["core.argv"]), "--station"):
                pairs.append((v, f"<{st} call>"))
    return pairs


# ---- the station side ------------------------------------------------------------------------

class Sys:
    """What the station side asks of its host. The tests replace it with a fake host."""
    sudo = ["sudo", "-n"]
    store_root = STORE_ROOT

    def run(self, argv, data=None, check=True, env=None):
        r = subprocess.run(argv, input=data, capture_output=True, env=env)
        if check and r.returncode != 0:
            raise Failed(f"{' '.join(argv[:5])}: exit {r.returncode}: {r.stderr.decode(errors='replace').strip()[-300:]}")
        return r

    def hostname(self):
        return socket.gethostname().split(".")[0]

    def can_sudo(self):
        return self.run(self.sudo + ["true"], check=False).returncode == 0

    def store_mounted(self):
        return self.run(["mountpoint", "-q", self.store_root], check=False).returncode == 0

    def systemctl(self, scope, *args, check=True):
        pre = ["systemctl", "--user"] if scope == "user" else self.sudo + ["systemctl"]
        env = None
        if scope == "user":
            env = dict(os.environ, XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        return self.run(pre + list(args), check=check, env=env)

    def unit_start(self, ds, scope, unit, job=False):
        """(ActiveState, start as unix seconds) of a map's unit as verify reads it, or None (deploy_station.py
        unit_start and job_start; a Pi's unit from the remote's probe)."""
        return (ds.job_start if job else ds.unit_start)(scope, unit)

    def show(self, scope, unit, *props):
        r = self.systemctl(scope, "show", unit, *[x for p in props for x in ("-p", p)], check=False)
        return dict(ln.split("=", 1) for ln in r.stdout.decode(errors="replace").splitlines() if "=" in ln)

    def read_root(self, path):
        """A file's bytes, through sudo when this user cannot read it; None when it is not there."""
        if not os.path.lexists(path):
            return None
        if os.access(path, os.R_OK):
            with open(path, "rb") as fh:
                return fh.read()
        r = self.run(self.sudo + ["cat", "--", path], check=False)
        return r.stdout if r.returncode == 0 else None

    def package_installed(self, name):
        """True when dpkg has the Debian package installed (dpkg-query's Status ends "installed")."""
        r = self.run(["dpkg-query", "-W", "-f=${Status}", name], check=False)
        return r.returncode == 0 and r.stdout.decode(errors="replace").strip().endswith(" installed")

    def install_package(self, name):
        """apt-get install -y NAME through sudo -n, with no question asked (DEBIAN_FRONTEND=noninteractive): the
        map's package line (chrony; installing it removes systemd-timesyncd). Failed, naming apt-get's exit and its
        last words, when it fails."""
        r = self.run(self.sudo + ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-q", name],
                     check=False)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or b"").decode(errors="replace").strip()[-300:]
            raise Failed(f"{name}: apt-get install failed: exit {r.returncode}: {tail}")

    def move_aside(self, path, to):
        """Rename a file beside itself (never deleted): sudo when its directory is not this user's."""
        pre = [] if os.access(os.path.dirname(path), os.W_OK) else self.sudo
        self.run(pre + ["mv", "-n", "-T", "--", path, to])
        if os.path.lexists(path) or not os.path.lexists(to):
            raise Failed(f"{path} was not moved aside to {to}")

    def check_services(self, binary, cwd, directory):
        """(exit code, stderr and stdout) of `binary --check-services directory` in cwd: the core's own loader on the
        tables the station has installed."""
        try:
            r = subprocess.run([binary, "--check-services", directory], cwd=cwd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as ex:
            return 1, f"the check could not run ({type(ex).__name__})"
        return r.returncode, r.stderr + r.stdout

    def decoder_replaced(self):
        """True when a process in the recorded-decode unit's cgroup runs a program the deploy replaced on disk (the
        kernel marks its /proc exe " (deleted)")."""
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cgroup") as fh:
                    if f"/{DECODE_UNIT}" not in fh.read():
                        continue
                if os.readlink(f"/proc/{pid}/exe").endswith(" (deleted)"):
                    return True
            except OSError:
                continue
        return False

    def core_cmdlines(self):
        """The command line of every appliance-core process in the core unit's cgroup."""
        out = []
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cgroup") as fh:
                    if f"/{CORE_UNIT}" not in fh.read():
                        continue
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    a = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
            except OSError:
                continue
            if a and os.path.basename(a[0]) == "appliance-core":
                out.append(a)
        return out

    def holders(self, d):
        """Pids with a file open under d (sudo, so other users' processes count)."""
        r = self.run(self.sudo + ["find", "/proc", "-maxdepth", "3", "-path", "/proc/[0-9]*/fd/*",
                                  "-lname", d.rstrip("/") + "/*"], check=False)
        return sorted({ln.split("/")[2] for ln in r.stdout.decode(errors="replace").splitlines() if ln.startswith("/proc/")})

    def api(self, port, req, timeout=20):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(("127.0.0.1", port))
            s.sendall(json.dumps(req, separators=(",", ":")).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        return json.loads(buf)

    def ctl(self, req, timeout=20):
        """One read of the station controller's control socket (CTL_SOCK): its JSON answer."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(CTL_SOCK)
            s.sendall(json.dumps(req, separators=(",", ":")).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        return json.loads(buf)

    def step(self, port, step, wait=1.0, **fields):
        """A step as the kiosk takes it (SETTINGS > STEPS): step_prepare (with fields, as service), then
        step_confirm with the typed answer the controller's question gives and confirm Y, on one connection,
        past the arming time."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(60)
        f = None
        try:
            s.connect(("127.0.0.1", port))
            f = s.makefile("rwb")

            def call(req):
                f.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
                f.flush()
                return json.loads(f.readline())
            prep = call(dict({"cmd": "step_prepare", "step": step}, **fields))
            if not prep.get("ok") or not prep.get("prepare_id") or not (prep.get("confirm") or {}).get("phrase"):
                return prep, None
            time.sleep(wait)
            done = call({"cmd": "step_confirm", "prepare_id": prep["prepare_id"],
                         "answer": prep["confirm"]["phrase"], "confirm": "Y"})
            return prep, done
        finally:
            if f is not None:
                f.close()
            s.close()

    def sleep(self, s):
        time.sleep(s)

    def clock(self):
        """Seconds on a clock that only goes forward: what a wait measures its cap by."""
        return time.monotonic()


def utc_unix(text):
    """A controller's UTC time to the second ("2026-12-01T14:49:33Z") as Unix seconds, or None."""
    try:
        return calendar.timegm(time.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def sha_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_sums(root):
    """{relative path: (kind, sha256 or link target, mode)} of every entry under root: what a copy and a
    move must keep."""
    out = {}
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, root)
            st = os.lstat(p)
            if os.path.islink(p):
                out[rel] = ("link", os.readlink(p), 0)
            elif os.path.isdir(p):
                out[rel] = ("dir", "", st.st_mode & 0o7777)
            else:
                out[rel] = ("file", sha_file(p), st.st_mode & 0o7777)
    return out


def earlier_backups(parent, current_backup):
    """Find the earlier --fresh backup directories beside the core's db-dir."""
    if os.path.islink(parent) or not os.path.isdir(parent):
        return []
    with os.scandir(parent) as entries:
        return sorted(entry.path for entry in entries
                      if entry.path != current_backup and re.fullmatch(r"\d{8}T\d{6}Z-fresh", entry.name)
                      and entry.is_dir(follow_symlinks=False))


def station_records(db):
    """STATION_RECORDS: the record roots under the store for a station whose core keeps its db-dir at db: the db-dir
    and the core-backups folder beside it."""
    db = os.path.normpath(db)
    return [db, os.path.join(os.path.dirname(db), "core-backups")]


def store_allowed(db, bk):
    """The records --fresh may write: the db-dir it replaces and this run's backup. Nothing else that is a record."""
    return [os.path.normpath(p) for p in (db, bk) if p]


def _under(path, root):
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def store_write(path, allowed=(), records=None, root=STORE_ROOT):
    """path, when a write there is allowed: not in a record (records: station_records; None, before the db-dir is known:
    the whole store counts), or under one of allowed (store_allowed). A write into another record raises Failed before
    anything is written."""
    p = os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))
    recs = [root] if records is None else records
    if any(_under(p, r) for r in recs) and not any(_under(p, a) for a in allowed):
        raise Failed(f"refused: a write to {p}, a station record, outside what --fresh may write "
                     f"({', '.join(allowed) or 'nothing yet'}); nothing was written there")
    return path


def measure_records(root):
    """Record file metadata by relative path, without opening files or following symlinks."""
    out = {}
    if os.path.islink(root):
        return out
    for dp, _, fns in os.walk(root):
        for name in fns:
            path = os.path.join(dp, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                out[os.path.relpath(path, root)] = (st.st_ino, st.st_size, st.st_mtime_ns)
    return out


def record_breaches(before, root, *, live_db=False):
    """Compare existing records. The live database may still be written before the core stops."""
    after = measure_records(root)
    out = []
    for name, (ino, size, mtime) in sorted(before.items()):
        path = os.path.join(root, name)
        current = after.get(name)
        if current is None:
            out.append(f"gone: {path}")
        elif current[0] != ino:
            out.append(f"replaced (another inode): {path}")
        elif current[1] < size:
            out.append(f"shrank: {path}")
        elif not live_db and current[1:] != (size, mtime):
            out.append(f"changed: {path}")
    return out


def unit_marks(sysx, units):
    out = {}
    for scope, unit in units:
        kv = sysx.show(scope, unit, "LoadState", "ActiveState", "MainPID", "ActiveEnterTimestampMonotonic")
        if kv.get("LoadState") == "loaded":
            out[f"{scope} {unit}"] = (kv.get("ActiveState"), kv.get("MainPID"), kv.get("ActiveEnterTimestampMonotonic"))
    return out


def state_marks(sysx, d):
    """gale-key's state directory, read through sudo: {path: (size, mtime, sha256)}; {} when it is not there."""
    r = sysx.run(sysx.sudo + ["find", d, "-type", "f", "-printf", "%s %T@ %p\\n"], check=False)
    if r.returncode != 0:
        return {}
    out = {}
    for ln in r.stdout.decode(errors="replace").splitlines():
        size, mt, p = ln.split(" ", 2)
        data = sysx.read_root(p)
        out[p] = (int(size), mt, sha_bytes(data) if data is not None else None)
    return out


def state_breaches(before, after):
    out = []
    for p, (size, mt, h) in sorted(before.items()):
        a = after.get(p)
        if a is None:
            out.append(f"gone: {p}")
        elif a[0] < size:
            out.append(f"shrank: {p}")
        elif a[1] == mt and a[2] != h:
            out.append(f"changed with its mtime unchanged: {p}")
    return out


def launcher_vars(text):
    """L= and LIB= of the core's launcher (scripts/install_core.sh writes them), and whether its
    identity guard is on (ID_GUARD=1 and the new-station permit)."""
    v = {}
    for k in ("L", "LIB", "ID_GUARD"):
        mt = re.search(rf"(?m)^{k}=(\S*)$", text)
        v[k] = mt.group(1) if mt else None
    v["guard"] = bool(v["ID_GUARD"]) and '"$L/new-station"' in text
    return v


def same_but_station(have, want):
    """Two core command lines are the same but for --station's value (the launcher takes the call itself)."""
    return len(have) == len(want) and all(
        a == b or (i and have[i - 1] == "--station") for i, (a, b) in enumerate(zip(have, want)))


LAUNCHER_RADIO = re.compile(rb"(?m)^RADIO=\((.*)\)$")


def launcher_core_update(text, running, argv):
    """The launcher scripts/install_core.sh writes (core_launch), with the options core.argv gives and the running
    core lacks added to the end of its RADIO=(...) line, where install_core.sh itself adds them (--idle-cpu-file).
    Every other byte, and every guard of the launcher, is kept. Returns (new text, the flags added), or (None, [])
    when the running core already gives core.argv. Raises Refused, naming why, when the launcher is not that shape
    or core.argv differs from the running core's line in any other way (a changed, dropped or moved option)."""
    if same_but_station(running, argv):
        return None, []
    lines = LAUNCHER_RADIO.findall(text)
    if len(lines) != 1 or text.count(b'"${RADIO[@]}"') != 1:
        raise Refused("core.argv differs from the running core's command line, and the core's launcher is not the "
                      "shape --fresh updates (one RADIO=(...) line, used once in FIXED: scripts/install_core.sh "
                      "core_launch)")
    try:
        radio = shlex.split(lines[0].decode()) if b"$'" not in lines[0] else None
    except ValueError:
        radio = None
    at = [i for i in range(1, len(running) - len(radio) + 1) if running[i:i + len(radio)] == radio] if radio else []
    if len(at) != 1:
        raise Refused("core.argv differs from the running core's command line, and --fresh cannot find the "
                      "launcher's RADIO options in it once")
    end = at[0] + len(radio)
    have = {t for t in running if t.startswith("--")}
    add, j = [], 1
    while j < len(argv):
        if argv[j].startswith("--") and argv[j] not in have:
            take = 2 if j + 1 < len(argv) and not argv[j + 1].startswith("--") else 1
            add += argv[j:j + take]
            j += take
        else:
            j += 1
    if not add or not same_but_station(running[:end] + add + running[end:], argv):
        raise Refused("core.argv differs from the running core's command line beyond options to add after the "
                      "launcher's RADIO options; --fresh adds options to the launcher, and changes, drops or "
                      "moves none")
    line = b"RADIO=(" + lines[0] + b" " + " ".join(shlex.quote(t) for t in add).encode() + b")"
    new = LAUNCHER_RADIO.sub(lambda _m: line, text, count=1)
    return new, [t for t in add if t.startswith("--")]


def launcher_call(conf, own, station_call):
    """The call the launcher gives as --station (its station_of): appliance.conf's station, else the
    first address in L/own_address.txt, else DB/station-call."""
    if conf is not None and conf_station(conf):
        return conf_station(conf)
    if own is not None:
        for ln in own.decode(errors="replace").splitlines():
            w = ln.split("#", 1)[0].split()
            if w:
                return w[0].upper()
    if station_call is not None:
        s = station_call.decode(errors="replace").splitlines()[0].rstrip("\r ") if station_call.strip() else ""
        if CALL_RE.fullmatch(s) and s != "ALL":
            return s
    return None


def unit_with_argv(text, argv):
    """The unit file's text with its ExecStart (and its continuation lines) set to argv."""
    lines, out, i, done = text.splitlines(), [], 0, False
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("ExecStart=") and not done:
            while lines[i].endswith("\\") and i + 1 < len(lines):
                i += 1
            parts, j = [shlex.quote(argv[0])], 1
            while j < len(argv):
                if argv[j].startswith("--") and j + 1 < len(argv) and not argv[j + 1].startswith("--"):
                    parts.append(f"{argv[j]} {shlex.quote(argv[j + 1])}")
                    j += 2
                else:
                    parts.append(shlex.quote(argv[j]))
                    j += 1
            out.append("ExecStart=" + " \\\n  ".join(parts))
            done = True
        else:
            out.append(ln)
        i += 1
    if not done:
        raise Failed("the core's unit file has no ExecStart line")
    return "\n".join(out) + "\n"


def unit_argv(sysx, unit):
    kv = sysx.show("system", unit, "ExecStart")
    mt = re.search(r"argv\[\]=(.*?) ;", kv.get("ExecStart", ""))
    return mt.group(1).split() if mt else None


def wait_active(sx, scope, unit, want=("active",)):
    for _ in range(UNIT_WAIT_S * 2):
        st = sx.show(scope, unit, "ActiveState").get("ActiveState")
        if st in want:
            return st
        sx.sleep(0.5)
    raise Failed(f"{unit} is {st}, not {' or '.join(want)}, after {UNIT_WAIT_S} s")


def restart_unit(sx, scope, unit, say, ds=None):
    """Record failures before reset-failed erases the evidence and clears systemd's start limit (#202)."""
    rem, name = ds.on_remote(unit) if ds else (None, unit)
    props = ("ActiveState", "Result", "NRestarts")
    if rem:
        cmd = rem.sudo + ["systemctl"]
        r = rem.run(cmd + ["show", name, "-p", ",".join(props)])
        prior = dict(ln.split("=", 1) for ln in r.stdout.decode(errors="replace").splitlines() if "=" in ln)
    else:
        prior = sx.show(scope, unit, *props)
    if prior.get("ActiveState") == "failed" or prior.get("Result") not in (None, "", "success"):
        say(f"WARNING {unit} before reset-failed: Result={prior.get('Result', 'unknown')} "
            f"NRestarts={prior.get('NRestarts', 'unknown')}")
    if rem:
        if rem.run(cmd + ["reset-failed", name]).returncode:
            raise Failed(f"reset-failed {unit} failed")
    else:
        sx.systemctl(scope, "reset-failed", unit)
    say(f"reset-failed {unit}")
    if rem:
        rem.restart(name)
    else:
        sx.systemctl(scope, "restart", unit)


def restart_controller(sx, port, say):
    """Restart gale-rx and wait for both systemd and the core to see it ready."""
    restart_unit(sx, "system", CONTROLLER_UNIT, say)
    wait_active(sx, "system", CONTROLLER_UNIT)
    say(f"restarted {CONTROLLER_UNIT.split('.')[0]}")
    for _ in range(UNIT_WAIT_S):  # T2's core check reads the controller as answering
        try:
            if (sx.api(port, {"cmd": "status"}).get("keying") or {}).get("controller") == "answering":
                break
        except (OSError, ValueError):
            pass
        sx.sleep(1)
    else:
        raise Failed(f"the core does not read the controller as answering {UNIT_WAIT_S} s after its restart")
    say("the core reads the controller as answering")


class Station:
    """The station side of --fresh (docs/deploy-station.md, "A fresh station")."""

    def __init__(self, p, ds, sysx=None, out=None, manifest=None):
        self.p, self.ds, self.sys = p, ds, sysx or Sys()
        self.restarted_untouched = set()  # "scope unit" of a scanner restarted because its build or launcher changed
        self.utc = p["utc"]
        self.mask = Mask(p.get("mask") or [])
        self.out = out or sys.stdout
        self.lines = []
        self.warnings = []
        self.manifest = manifest or ds.MANIFEST
        self.files = {r: base64.b64decode(b) for r, b in p["files"].items()}
        self.started = False  # True from the first change on: the records are then measured

    def say(self, s):
        s = self.mask(s)
        self.lines.append(s)
        print(s, file=self.out, flush=True)

    def warn(self, s):
        self.warnings.append(self.mask(s))
        self.say(f"WARNING {s}")

    def last_known_argv(self):
        """The command line of the core as the newest earlier --fresh backed it up (argv.nul), else core.argv."""
        found = sorted(glob.glob(os.path.join(os.path.dirname(self.db), "core-backups", "*-fresh", "argv.nul")))
        for path in reversed(found):
            try:
                with open(path, "rb") as fh:
                    a = [x.decode(errors="replace") for x in fh.read().split(b"\0") if x]
            except OSError:
                continue
            if a:
                return a
        return list(self.p["argv"])

    def plan_table_repairs(self):
        """Read only. For a core that is down: the tables the installed core's own loader refuses (the map's
        check-services lines), each with its earlier deploy copies, newest first. Raises Refused, changing nothing, for a
        refused table with no copy to put back."""
        out = []
        for repo, src, directory, _ in self.m.get("service_checks", []):
            cwd = self.m["repos"].get(repo)
            binary = os.path.join(cwd, src) if cwd else None
            if not binary or not os.path.exists(binary):
                continue
            rc, text = self.sys.check_services(binary, cwd, directory)
            if rc == 0:
                continue
            names = sorted(set(re.findall(r"services: (\S+\.json) refused", text)))
            if not names:
                raise Refused(f"the installed core refuses the service tables in {directory} and names no table "
                              f"(exit {rc}: {text.strip()[-200:]}); put a table back by hand")
            for name in names:
                path = os.path.join(directory, name)
                copies = sorted(glob.glob(f"{glob.escape(path)}.bak-deploy-*"), reverse=True)
                if not copies:
                    raise Refused(f"{path} is refused by the installed core and no {name}.bak-deploy-* earlier copy is "
                                  f"there to put back; put a table back by hand")
                out.append((binary, cwd, directory, name, copies))
                self.say(f"PLAN repair {path}: the installed core refuses it; an earlier deploy copy that the core "
                         f"accepts is put back first, the refused file kept beside it")
        return out

    def repair_tables(self):
        """The core is stopped: put back, for each table the installed core refused, the newest earlier deploy copy it
        accepts. The refused file and every copy tried are kept beside it, never deleted. Raises Failed (the refused file
        back in place) when no copy is accepted."""
        sx, ds = self.sys, self.ds
        for binary, cwd, directory, name, copies in self.repairs:
            path = os.path.join(directory, name)
            aside = f"{path}.refused-fresh-{self.utc}"
            owner, group, mode = ds.file_stat(path)
            sx.move_aside(self.w(path), aside)
            for i, copy in enumerate(copies):
                ds.install_bytes(self.w(path), sx.read_root(copy), owner, group, mode, None)
                rc, text = sx.check_services(binary, cwd, directory)
                if rc == 0:
                    self.say(f"REPAIRED {path}: the installed core refused it; {os.path.basename(copy)} put back and "
                             f"accepted, the refused file kept as {os.path.basename(aside)}")
                    break
                sx.move_aside(self.w(path), f"{path}.tried-fresh-{self.utc}-{i}")
            else:
                sx.move_aside(self.w(aside), path)
                raise Failed(f"no earlier deploy copy of {path} is accepted by the installed core; the refused file is "
                             f"back in place")

    # -- the plan: read only
    def prepare(self):
        p, ds, sx = self.p, self.ds, self.sys
        if sx.hostname() != p["station"]:
            raise Refused(f"this host is {sx.hostname()}, not {p['station']}")
        if not sx.can_sudo():
            raise Refused("sudo -n is refused on the station")
        if not sx.store_mounted():
            raise Refused(f"the store {sx.store_root} is not mounted")
        self.home = os.path.expanduser("~")
        self.m = ds.parse_map(p["map_text"], self.home, p["map_name"])
        ds.open_remotes(self.m)
        self.db = p["db_dir"]
        if not os.path.isdir(self.db) or os.path.islink(self.db):
            raise Refused(f"the core's db-dir {self.db} is not a directory")
        if p.get("pin"):
            # The live core and database stay together. No launcher locks,
            # setup repairs, backup, core build or schema downgrade.
            if sx.core_cmdlines() != [p["argv"]]:
                raise Refused("pinned deploy requires the current running core and store configuration")
            self.m["makes"] = [mk for mk in self.m["makes"] if mk["repo"] == DEPLOY_REPO]
            for path in [self.manifest, *self.m["repos"].values(), *(e["run"] for e in self.m["entries"])]:
                real = os.path.realpath(path)
                if any(_under(real, root) for root in (sx.store_root, os.path.realpath(self.db))):
                    raise Refused("pinned deploy destination overlaps the station store")
            self.say(f"PINNED {p['pin'][:12]}: keep running core, store and bare setup unchanged")
            return
        self.bk = os.path.join(os.path.dirname(self.db), "core-backups", f"{self.utc}-fresh")
        if os.path.lexists(self.bk):
            raise Refused(f"{self.bk} is already there")
        unit = sx.show("system", CORE_UNIT, "LoadState", "ActiveState", "FragmentPath", "ExecStart", "StatusText")
        if unit.get("LoadState") != "loaded":
            raise Refused(f"{CORE_UNIT} is not loaded")
        running = sx.core_cmdlines()
        # #226: a core that will not start (no process, the unit failed, stopped or between restarts) is what --fresh
        # repairs: it stops the core first anyway. Its command line is the last one --fresh backed up (argv.nul), else
        # core.argv; the tables the installed core refuses are put back from their last deploy copy (see repair_tables).
        # The launcher can keep the unit active by sleeping after a settings error.
        self.down = not running
        if self.down:
            running = [self.last_known_argv()]
            self.say(f"PLAN {CORE_UNIT} is {unit.get('ActiveState')} with no core process: --fresh repairs it "
                     f"(its last known command line is used where the running one is read); "
                     f"Status: {unit.get('StatusText') or '(none)'}")
        elif len(running) != 1:
            raise Refused(f"{len(running)} appliance-core processes run in {CORE_UNIT}; --fresh needs exactly one")
        self.running = running[0]
        for v in argv_flag(self.running, "--station"):
            self.mask.add(v, "<previous call>")
        for fn in os.listdir(self.db):
            if fn.endswith(".id"):
                self.mask.add(fn[:-3], "<previous call>")
        argv = p["argv"]
        # how core.argv reaches the core: a unit file's ExecStart (a bare line names it) or the launcher
        argv_lines = [e for e in self.m["entries"] if e["kind"] == "bare" and e["src"] == "core.argv"]
        self.unit_file = argv_lines[0]["run"] if argv_lines else None
        self.launcher_write = None  # the launcher's new text, when core.argv adds options (launcher_core_update)
        if self.unit_file:
            if unit.get("FragmentPath") != self.unit_file:
                raise Refused(f"the map puts core.argv in {self.unit_file}, but {CORE_UNIT} is {unit.get('FragmentPath')}")
            have = unit_argv(sx, CORE_UNIT)
            self.rewrite_unit = have != argv
            self.launcher = None
            self.say(f"PLAN core.argv: the unit's ExecStart {'is rewritten' if self.rewrite_unit else 'already says it'}")
        else:
            self.rewrite_unit = False
            exe = re.search(r"path=(\S+)", unit.get("ExecStart", ""))
            if not exe:
                raise Refused(f"{CORE_UNIT} has no ExecStart")
            with open(exe.group(1), "rb") as fh:
                ltext = fh.read()
            self.launcher = launcher_vars(ltext.decode(errors="replace"))
            if not (self.launcher["L"] and self.launcher["LIB"]):
                raise Refused("the core's launcher has no L= and LIB= lines: not a launcher --fresh knows")
            # core.argv's options the running core lacks are added to the launcher's RADIO line; any other
            # difference refuses (launcher_core_update), and every guard of the launcher is kept
            new, added = launcher_core_update(ltext, self.running, argv)
            if new is not None:
                st_ = os.stat(exe.group(1))
                self.launcher_write = {"path": exe.group(1), "old": ltext, "new": new,
                                       "owner": pwd.getpwuid(st_.st_uid).pw_name, "group": grp.getgrgid(st_.st_gid).gr_name,
                                       "mode": st_.st_mode & 0o7777}
                self.say(f"PLAN launcher: core arguments updated ({', '.join('+' + f for f in added)})")
            if self.launcher["guard"]:
                lk = os.path.join(self.launcher["LIB"], "switch.lock")
                fd = os.open(self.w(lk), os.O_RDWR | os.O_CREAT, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    raise Refused(f"{lk} is held: an install's switch runs") from None
                finally:
                    os.close(fd)
            self.say(f"PLAN core.argv: the launcher builds it (identity guard {'on' if self.launcher['guard'] else 'off'}); "
                     f"the running core's line is checked against it after the start")
        self.repairs = self.plan_table_repairs() if self.down else []
        # the bare lines: write what differs (bytes, owner or mode), leave what is the same
        self.writes, self.same = [], []
        for e in self.m["entries"]:
            if e["kind"] != "bare" or e["src"] == "core.argv":
                continue
            data = self.files[e["src"]]
            rem, rp = ds.on_remote(e["run"])
            if rem:  # on the remote (the Pi): compared by its hash there, read through sudo -n, never brought back
                try:
                    same = rem.sha256_root(rp) == sha_bytes(data)
                except OSError as ex:
                    raise Refused(f"{e['run']}: the remote cannot be read ({type(ex).__name__})") from None
            else:
                same = sx.read_root(e["run"]) == data
            st = ds.file_stat(e["run"])
            if same and st == (e["owner"], e["group"], e["mode"]):
                self.same.append(e)
            else:
                self.writes.append(e)
        self.clears = ds.cleared(self.m)
        # the map's package lines (chrony): installed in step 0 when missing, before anything else changes
        self.packages = [(n, sx.package_installed(n)) for n in self.m.get("packages", [])]
        for n, have in self.packages:
            self.say(f"PLAN {n}: {'present' if have else 'install it with apt-get (sudo -n), before the backup'}")
        # the key lines: settings in the station's own files (gale-rx.conf's ale-link), written where one differs
        self.keyed = []
        by_file = {}
        for k in self.m.get("keys", []):
            by_file.setdefault(k["run"], {})[k["key"]] = runtime_value(k["value"])
        for path, keys in by_file.items():
            have = sx.read_root(path)
            if have is None:
                raise Refused(f"{path} is not there: --fresh sets {', '.join(keys)} in the station's own file and "
                              f"never makes it")
            text = have.decode(errors="replace")
            if all(conf_keys(text).get(k) == v for k, v in keys.items()):
                self.say(f"PLAN keys {', '.join(keys)} in {path}: already set")
                continue
            self.keyed.append((path, with_keys(text, keys).encode(), keys))
            self.say(f"PLAN set {', '.join(keys)} in {path} (the old file kept beside it and in the backup)")
        # the remote key lines: the one allow-listed key in a remote station-only file (the Pi's PTT_LEAD_MS, Alex
        # 2026-12-01), checked now through the deploy's own route to the remote (sudo -n), edited there in step 4
        self.pi_keyed = []
        for k in self.m.get("remote_keys", []):
            rem, rp = self.ds.on_remote(k["run"])
            if rem is None:
                raise Refused(f"{k['line']}: {k['run']} is on no remote the map declares")
            try:
                got = rem.key("check", rp, k["key"])
            except self.ds.RemoteError as ex:
                raise Refused(f"{k['key']} in {k['run']} cannot be set: {ex} (the deploy writes there through "
                              f"sudo -n over ssh, and asks no one)") from None
            if got["old"] == k["value"]:
                self.say(f"PLAN {k['key']} in {k['run']}: already {k['value']}")
                continue
            self.pi_keyed.append(k)
            self.say(f"PLAN set {k['key']} in {k['run']} from {got['old']} to {k['value']}, on the remote (the old file "
                     f"kept beside it there; its hashes and the two values in the backup)")
        # the call the core will run as
        if self.launcher:
            L = self.launcher["L"]
            conf_e = next((e for e in self.m["entries"] if e["kind"] == "bare" and e["run"] == os.path.join(L, "appliance.conf")), None)
            conf = self.files[conf_e["src"]] if conf_e else sx.read_root(os.path.join(L, "appliance.conf"))
            own_path = os.path.join(L, "own_address.txt")
            own = None if own_path in self.clears else sx.read_root(own_path)
            sc = self.files.get("db-dir/station-call")
            self.write_station_call = False
            got = launcher_call(conf, own, sc)
            if got is None:
                self.write_station_call = True
                got = p["call"]
            if got != p["call"]:
                raise Refused("the launcher would start the core under another call than core.argv's --station "
                              "(appliance.conf's station or L/own_address.txt comes first)")
        self.db_files = {r[len("db-dir/"):]: d for r, d in self.files.items() if r.startswith("db-dir/")}
        for fn in self.db_files:
            if fn.endswith(".channels") and fn != f"{p['call']}.channels":
                self.warn("the bare channel plan is named for a call other than the station call; the core will not "
                          "load it (DB_DIR/<CALL>.channels)")
        self.say("PLAN build and check the deploy, stop the core, install the build, then set up the bare files")
        self.say(f"PLAN bare files: {len(self.writes)} to write, {len(self.same)} already the same")
        for e in self.writes:
            self.say(f"PLAN write {e['run']} (from bare {e['src']}; the old one kept beside it and in the backup)")
        for e in self.mount_writes():
            unit = os.path.basename(e["run"])
            st = sx.show("system", unit, "ActiveState").get("ActiveState")
            self.say(f"PLAN {unit}: reload systemd, then " + ("remount it at the new size (systemctl reload; the "
                     "bursts in it stay)" if st == "active" else "enable and start it (the RAM outbox, before the "
                     "units that write it restart)"))
        for c in self.clears:
            self.say(f"PLAN move aside {c} (a cleared setup slot; renamed .bak-fresh-{self.utc}, a copy in the backup)")
        self.say(f"PLAN the core's db-dir: copied to {self.bk}/db-dir.copy, verified by sha256, then moved to "
                 f"{self.bk}/db-dir; a new empty db-dir {'with ' + str(len(self.db_files)) + ' bare file(s)' if self.db_files else ''}"
                 f"{' and station-call' if self.launcher and self.write_station_call else ''}")
        self.say(f"PLAN start the deployed core under the station call; book_import {len(p['book_rows'])} row(s); "
                 f"channel_put {len(p['channels'])} row(s); settings_set {len(p.get('settings') or {})}; "
                 f"the DUMMY LOAD step; "
                 f"restart {CONTROLLER_UNIT}, then {' and '.join(KEYER_UNITS)} where loaded, then every "
                 f"other running unit of the map that runs from a file changed after its start; T2")
        # what must not change
        self.units_before = unit_marks(sx, UNTOUCHED_UNITS)
        self.state_before = state_marks(sx, GALE_KEY_STATE)
        self.pi_before = self.pi_gate()
        t0 = time.monotonic()
        db, backup_parent = station_records(self.db)
        self.db_before = measure_records(db)
        self.db_after = self.db
        self.backups_before = {root: measure_records(root) for root in earlier_backups(backup_parent, self.bk)}
        count = len(self.db_before) + sum(len(files) for files in self.backups_before.values())
        self.say(f"MEASURED station records only: {count} files in {time.monotonic() - t0:.1f} s; "
                 f"{len(self.units_before)} untouched units; gale-key state {len(self.state_before)} files; "
                 f"Pi gate {'measured' if self.pi_before != 'none' else 'not on this station'}")

    def pi_gate(self):
        rem = self.ds.REMOTES.get("pi")
        if rem is None:
            return "none"
        try:
            return (rem.stat(PI_GATE), rem.mtime(PI_GATE))
        except Exception as ex:  # an unreachable Pi is named, not guessed
            return f"unreadable: {type(ex).__name__}"

    def deploy(self, dry, *, before_copy=None, after_copy=None):
        buf = io.StringIO()
        # First clones supply no build inputs. Add them to the manifest after activation.
        clones = {c["repo"] for c in payload_commits(self.p) if c["from"] is None}
        existing = {k: v for k, v in self.m["repos"].items() if k not in clones}
        checkouts = self.ds.open_checkouts(dict(self.m, repos=existing))
        for c in payload_commits(self.p):
            if checkouts.get(c["repo"]) is not None and checkouts[c["repo"]].head != c["sha"]:
                # not moved yet: the deploy's checks read the commit it will be moved to
                checkouts[c["repo"]] = self.ds.Checkout(self.m["repos"][c["repo"]], rev=c["sha"])
                if c.get("public_switch"):
                    # switch_public restores even the files tracked by the private HEAD.
                    checkouts[c["repo"]].preserved_dirs.add(MELPE)

        if getattr(self, "station_files", None):
            checkouts[DEPLOY_REPO].station_files = self.station_files

        def report():
            for ln in buf.getvalue().splitlines():
                self.say(f"  deploy| {ln}")
            buf.seek(0)
            buf.truncate()

        def checked():
            report()
            before_copy()
            for repo in clones:
                checkouts[repo] = self.ds.Checkout(self.m["repos"][repo])

        try:
            with self.ds.fresh_builds(self.m, checkouts, dry) as builds:
                return self.ds.deploy(self.m, self.p["map_text"], self.p["map_name"], self.manifest, checkouts,
                                      dry, buf, before_copy=checked if before_copy else None,
                                      after_copy=after_copy, builds=builds)
        finally:
            report()

    def w(self, path):
        """path, when the station side may write it (store_write against store_allowed); Failed when not."""
        root = getattr(self.sys, "store_root", STORE_ROOT)
        if getattr(self, "p", {}).get("pin"):
            return store_write(os.path.realpath(path), root=root)
        db = getattr(self, "db", None)
        return store_write(path, store_allowed(db, getattr(self, "bk", None)), station_records(db) if db else None, root)

    # -- the changes
    def backup_setup(self, path):
        data = self.sys.read_root(path)
        if data is None:
            return
        dst = os.path.join(self.bk, "setup", path.lstrip("/"))
        os.makedirs(self.w(os.path.dirname(dst)), mode=0o700, exist_ok=True)
        with open(self.w(dst), "wb") as fh:
            fh.write(data)
        os.chmod(self.w(dst), 0o600)
        if sha_file(dst) != sha_bytes(self.sys.read_root(path)):
            raise Failed(f"the backup copy of {path} does not verify; nothing else was changed")

    def wait_active(self, scope, unit, want=("active",)):
        return wait_active(self.sys, scope, unit, want)

    def stale(self):
        """The failed kiosk and running units (not jobs) with files changed after their start, as
        verify reads them (deploy_station.py unit_check): [(unit record, [changed file, ...])], in map order."""
        out = []
        for rem in self.ds.REMOTES.values():
            rem.cache = None  # the Pi's files and units read afresh, once
        for u in self.m.get("units", []):
            if u.get("job") or (self.p.get("pin") and u["unit"] == CORE_UNIT):
                continue
            what, state, _, changed = self.ds.unit_check(
                u, lambda scope, unit, job: self.sys.unit_start(self.ds, scope, unit, job))
            if u["unit"] == "gale-kiosk.service" and state == "failed":
                out.append((u, []))  # already failed before stale detection, so there is no running start time
            elif what == "running" and changed:
                out.append((u, [f for f, _ in changed]))
        return out

    def scanner_restart_files(self, u, files):
        """The changed files that are the scanner's build or launcher (SCANNER_BUILDS, SCANNER_LAUNCHERS), for an
        untouched unit; [] otherwise."""
        paths = SCANNER_BUILDS.get(u["unit"], ()) + SCANNER_LAUNCHERS.get(u["unit"], ())
        return [f for f in files if any(f == b or f.endswith(os.sep + b) for b in paths) or self.scanner_dropin(u, f)]

    @staticmethod
    def scanner_dropin(u, f):
        """True when f is a file of the scanner's own drop-in directory (UNIT.d/): the deploy copied it after the
        scanner started (the scan-lag drop-in, #10), and only a restart makes the scanner read it."""
        return u["unit"] in SCANNER_BUILDS and os.path.basename(os.path.dirname(f)) == u["unit"] + ".d"

    def wwv_defer_once(self, changed, new_build=False):
        """The one-shot file that has the scanner's next start skip its opening WWV block, written in the checkout
        its changed build or launcher came from (build/ale-scan's checkout); its path, or None when it could not be
        written."""
        for f in changed:
            for b in sum(SCANNER_BUILDS.values(), ()) + sum(SCANNER_LAUNCHERS.values(), ()):
                if f.endswith(os.sep + b):
                    path = os.path.join(f[:-len(b)], WWV_DEFER_ONCE)
                    try:
                        os.makedirs(self.w(os.path.dirname(path)), exist_ok=True)
                        with open(self.w(path), "w") as fh:
                            fh.write(f"{WWV_DEFER_MINS}" + (" fresh" if new_build else "") + "\n")
                    except OSError as ex:
                        self.warn(f"the scanner's one-shot WWV skip could not be written ({ex.strerror}): it may "
                                  f"start with a WWV block")
                        return None
                    return path
        return None

    def scanner_unit(self):
        """The map's scanner unit line (SCANNER_BUILDS) and the checkout its build is in: (unit record, checkout), or
        (None, None) on a station with no scanner."""
        for u in self.m.get("units", []):
            if u["unit"] in SCANNER_BUILDS and not u.get("job"):
                for f in u["files"]:
                    for b in SCANNER_BUILDS[u["unit"]]:
                        if f.endswith(os.sep + b):
                            return u, f[:-len(b)]
                return u, None
        return None, None

    def wwv_on(self):
        """Take WWV_OFF away from the scanner's checkout when --fresh wrote it: True when this run removed it, False
        when WWV was on already (no file) or an operator's own file keeps it off (left as found, with a warning);
        None on a station with no scanner. A file that cannot be removed fails."""
        u, checkout = self.scanner_unit()
        if u is None:
            return None
        if checkout is None:
            raise Failed(f"{u['unit']}: its unit line names no build ({', '.join(SCANNER_BUILDS[u['unit']])}), so "
                         f"--fresh cannot find the checkout to turn WWV on in")
        path = os.path.join(checkout, WWV_OFF)
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except FileNotFoundError:
            self.say(f"scanner {u['unit']}: WWV on already (no {path})")
            return False
        except OSError as ex:
            raise Failed(f"WWV could not be turned on for {u['unit']}: {path}: {ex.strerror}") from None
        if text not in (WWV_OFF_TEXT, WWV_HOLD_TEXT):
            self.warn(f"scanner {u['unit']}: WWV stays off: {path} was not written by --fresh; remove it to turn WWV on")
            return False
        try:
            os.unlink(self.w(path))
        except OSError as ex:
            raise Failed(f"WWV could not be turned on for {u['unit']}: {path}: {ex.strerror}") from None
        self.say(f"scanner {u['unit']}: WWV turned on ({path} removed; ROADMAP landing order item 9)")
        return True

    def scan_read(self):
        """The controller's scan_status, read only: (state, plan, services, polled_at) of the first receiver with a
        scanner; state None with why in plan when it cannot be read."""
        try:
            r = self.sys.ctl({"cmd": "scan_status"})
        except (OSError, ValueError) as ex:
            return None, f"scan_status could not be read: {ex}", [], None
        for rx in r.get("receivers") or []:
            sc = rx.get("scanner") or {}
            if sc:
                self.scan_seen = sc
                return sc.get("state"), sc.get("plan"), list(sc.get("services") or rx.get("services") or []), \
                    rx.get("polled_at")
        return None, "scan_status names no receiver with a scanner", [], None

    def scanner_restarted(self, u):
        """A scanner started or restarted on purpose (8c, 8d): it and its radio source are no records breach. Its
        launcher stops sdrplay when it stops and starts it when it starts (scripts/ale_scan_gangleri.sh stop_sdrplay),
        so the scanner's restart is sdrplay's too (2026-12-01: a RECORDS BREACH on sdrplay.service after 8d)."""
        self.restarted_untouched.add(f"{u['scope']} {u['unit']}")
        self.restarted_untouched.add(f"{SCAN_SOURCE[0]} {SCAN_SOURCE[1]}")

    def ensure_scanning(self, wwv_changed):
        """Step 8d (Alex, 2026-12-01: "Make sure scanning's turned on"): the scanner's radio source running, the
        scanner running and scanning, read back from the controller, and what the clock reads (WWV on, the clock
        source, the WWV blocks run). A scanner that is not running is started; one whose WWV setting this run changed,
        or that does not read scanning, is restarted (unless 8c just restarted it for its build or launcher); a start
        or restart from here skips the opening WWV block (WWV_DEFER_ONCE), as 8c's does, so it reads scanning at once.
        Then scan_status must read SCAN_STATE within SCAN_WAIT_S, or the run fails naming the state it read."""
        u, checkout = self.scanner_unit()
        if u is None:
            return
        sx, unit = self.sys, u["unit"]
        src_scope, src = SCAN_SOURCE
        if sx.show(src_scope, src, "LoadState").get("LoadState") == "loaded" \
                and sx.show(src_scope, src, "ActiveState").get("ActiveState") != "active":
            sx.systemctl(src_scope, "start", src)
            self.wait_active(src_scope, src)
            self.restarted_untouched.add(f"{src_scope} {src}")
            self.say(f"started {src} (the scanner's radio source was not running)")
        restarted = f"{u['scope']} {unit}" in self.restarted_untouched
        running = sx.show(u["scope"], unit, "ActiveState").get("ActiveState") == "active"
        verb = why = None
        if not running:
            verb, why = "start", "it was not running"
        elif wwv_changed and not restarted:
            verb, why = "restart", "WWV turned on"
        elif not restarted:
            state = self.scan_read()[0]
            if state is None:
                # gale-rx opens control before scan_driver publishes its first poll.
                # Give it one poll interval before interrupting a running scanner.
                sx.sleep(2)
                state = self.scan_read()[0]
            if state != SCAN_STATE:
                verb, why = "restart", f"it was not scanning (state {state})"
        t0 = time.time()
        if verb:
            if checkout and self.wwv_defer_once([os.path.join(checkout, SCANNER_BUILDS[unit][0])]):
                self.say(f"scanner {unit}: this start skips its opening WWV block ({WWV_DEFER_MINS} min)")
            if verb == "restart":
                restart_unit(sx, u["scope"], unit, self.say)
            else:
                sx.systemctl(u["scope"], verb, unit)
            self.wait_unit(u)
            self.scanner_restarted(u)
            self.say(f"scanner {unit}: {verb}ed: {why}")
        elif not restarted:
            self.say(f"scanner {unit}: left running: already scanning")
            stale = getattr(self, "scanner_stale", {}).get(unit)
            if stale:  # 8c's files other than its build and launcher: no restart took them, so verify names them
                self.warn(f"{unit} runs from {', '.join(stale)}, changed after its start; its build and launcher did "
                          f"not change and it reads scanning, so --fresh leaves it alone, and verify names it until it is restarted")
        fresh = bool(verb) or restarted
        state = plan = None
        end = sx.clock() + SCAN_WAIT_S   # measured time: a read that takes seconds does not stretch the cap
        while True:
            state, plan, svcs, polled = self.scan_read()
            newer = not fresh or (utc_unix(polled) or 0) >= int(t0)
            if state == SCAN_STATE and newer and svcs:
                sc = getattr(self, "scan_seen", {})
                off = checkout and os.path.exists(os.path.join(checkout, WWV_OFF))
                clock_path = self.p.get("wwv", WWV_LIVE)
                live = os.access(os.path.expanduser(clock_path), os.X_OK)
                if not off and not live:
                    self.warn(f"scanner {unit}: WWV is on but there is no wwv_live at {clock_path}: no block runs, "
                              f"and word times come from the host's clock")
                self.say(f"PASS scanner {unit}: scan_status reads state {state}, plan {plan} ({', '.join(svcs)}), "
                         f"WWV {'off' if off else 'on' if live else 'on, no wwv_live'}, clock {sc.get('clock', '?')}, "
                         f"{sc.get('wwv_blocks', '?')} WWV blocks run")
                return
            if sx.clock() >= end:
                break
            sx.sleep(1)
        raise Failed(f"scanner {unit}: scan_status reads state {state} ({plan}), not {SCAN_STATE}, {SCAN_WAIT_S} s "
                     f"after --fresh made sure of it")

    def restart_stale(self):
        """Step 8c: restart every stale running unit but the untouched ones, and a scanner whose build or launcher
        changed (Alex, 2026-12-01: "--fresh restarts it"; the launcher, Alex 2026-12-03); a restart that fails stops the run. Each scanner gets one line:
        restarted, or left running."""
        untouched = {u for _, u in UNTOUCHED_UNITS}
        done, scanners = [], {}
        self.scanner_stale = {}
        for u, files in self.stale():
            if u["unit"] in untouched:
                build = self.scanner_restart_files(u, files)
                if not build:
                    if u["unit"] in SCANNER_BUILDS:
                        # 8d restarts it (WWV turned on, or not scanning), or warns that it is left running: 8c says
                        # only what its build and launcher did, so no warning here goes stale (2026-12-01)
                        scanners[u["unit"]] = ("not restarted for its build or launcher: its build and launcher did "
                                               "not change")
                        self.scanner_stale[u["unit"]] = files
                        continue
                    self.warn(f"{u['unit']} runs from {', '.join(files)}, changed after its start; its build and "
                              f"launcher did not change, so --fresh leaves it alone, and verify names it until it is "
                              f"restarted")
                    continue
                once = self.wwv_defer_once(build, new_build=any(not self.scanner_dropin(u, f) for f in build))
                try:
                    restart_unit(self.sys, u["scope"], u["unit"], self.say, self.ds)
                except (Failed, RuntimeError, OSError) as ex:
                    if once:
                        try:
                            os.unlink(self.w(once))  # never carried to a later, ordinary start
                        except OSError:
                            pass
                    raise Failed(f"{u['unit']} did not restart: {ex}") from None
                self.wait_unit(u)
                done.append(u["unit"])
                self.scanner_restarted(u)
                if once:
                    self.say(f"scanner {u['unit']}: this start skips its opening WWV block ({WWV_DEFER_MINS} min; "
                             f"Alex, 2026-12-01: \"Skip WWV on --fresh restart\")")
                what = "build or launcher" if any(not self.scanner_dropin(u, f) for f in build) else "drop-in"
                scanners[u["unit"]] = f"restarted: its {what} changed ({', '.join(build)})"
                continue
            try:
                restart_unit(self.sys, u["scope"], u["unit"], self.say, self.ds)
            except (Failed, RuntimeError, OSError) as ex:
                raise Failed(f"{u['unit']} did not restart: {ex}") from None
            self.wait_unit(u)
            done.append(u["unit"])
            why = f"it runs from {', '.join(files)}, changed after its start" if files else "it had failed"
            self.say(f"restarted {u['unit']} ({why})")
        for unit in SCANNER_BUILDS:
            if any(u["unit"] == unit for u in self.m.get("units", [])):
                self.say(f"scanner {unit}: "
                         f"{scanners.get(unit, 'not restarted: its build and launcher did not change while it ran')}")
        left = [u["unit"] for u, files in self.stale()
                if u["unit"] not in untouched or self.scanner_restart_files(u, files)]
        if left:
            raise Failed(f"{', '.join(left)} still run(s) from a file changed after the restart")
        return done

    def wait_unit(self, u):
        st = None
        rem, _ = self.ds.on_remote(u["unit"])
        for _ in range(UNIT_WAIT_S * 2):
            if rem:
                rem.cache = None
            st = self.sys.unit_start(self.ds, u["scope"], u["unit"])
            if st and st[0] == "active":
                return
            self.sys.sleep(0.5)
        raise Failed(f"{u['unit']} did not restart: it is {st[0] if st else 'unreadable'}, not active, "
                     f"after {UNIT_WAIT_S} s")

    def wait_api(self, port):
        last = None
        for _ in range(API_WAIT_S):
            try:
                r = self.sys.api(port, {"cmd": "status"})
                if r.get("ok") is True:
                    return r
                last = r.get("error")
            except (OSError, ValueError) as ex:
                last = type(ex).__name__
            self.sys.sleep(1)
        raise Failed(f"the core did not answer status ok within {API_WAIT_S} s (last: {last})")

    def mount_writes(self):
        """The bare mount units this run writes (the RAM outbox's, run-greybeard-tx.mount)."""
        return [e for e in self.writes if e["run"].startswith(SYSTEM_UNIT_DIR) and e["run"].endswith(".mount")]

    def start_mounts(self, sx):
        """Step 6, right after the bare files: when a bare unit file was written, systemd reads them again; a mount
        written that is already mounted is remounted at its new options (systemctl reload: a tmpfs keeps what it
        holds), else it is enabled and started now, before anything that writes in it restarts (issue #98). It must
        then read active."""
        if any(e["run"].startswith(SYSTEM_UNIT_DIR) for e in self.writes):
            sx.systemctl("system", "daemon-reload")
        enabled = {u["unit"] for u in self.m.get("enabled", []) if u["scope"] == "system"}
        for e in self.mount_writes():
            unit = os.path.basename(e["run"])
            if sx.show("system", unit, "ActiveState").get("ActiveState") == "active":
                sx.systemctl("system", "reload", unit)
                how = "remounted at its new options"
            else:
                sx.systemctl("system", *(("enable", "--now") if unit in enabled else ("start",)), unit)
                how = "enabled and started" if unit in enabled else "started"
            if sx.show("system", unit, "ActiveState").get("ActiveState") != "active":
                raise Failed(f"{unit} does not read active after it was {how}")
            self.say(f"MOUNT {unit}: {how}, active")

    def stop_core(self):
        ds, sx = self.ds, self.sys
        # 1. the backup of every setup file this run replaces or moves aside
        self.started = True
        os.makedirs(self.w(os.path.join(self.bk, "setup")), mode=0o700)
        with open(self.w(os.path.join(self.bk, "argv.nul")), "wb") as fh:
            fh.write(b"\0".join(a.encode() for a in self.running))
        for e in self.writes:
            if not ds.on_remote(e["run"])[0]:  # a remote's old file is kept beside it there (step 4)
                self.backup_setup(e["run"])
        for c in self.clears:
            self.backup_setup(c)
        for path, _, _ in self.keyed:
            self.backup_setup(path)
        if self.unit_file:
            self.backup_setup(self.unit_file)
        if self.launcher and self.launcher["guard"]:
            self.backup_setup(os.path.join(self.launcher["LIB"], "switch.run"))
        if self.launcher_write:
            self.backup_setup(self.launcher_write["path"])
        self.say(f"BACKED UP {len(self.writes) + len(self.clears) + len(self.keyed) + bool(self.unit_file) + bool(self.launcher_write)} "
                 f"setup file(s) to "
                 f"{self.bk}/setup, each verified by sha256")
        # 2. the core stops
        sx.systemctl("system", "stop", CORE_UNIT)
        self.wait_active("system", CORE_UNIT, ("inactive", "failed"))
        held = sx.holders(self.db)
        if held:
            raise Failed(f"{len(held)} process(es) still hold files in the db-dir after the core stopped; nothing was moved")
        # SQLite can remove its sidecars on close. Keep checking every file that survives shutdown.
        for name in tuple(self.db_before):
            if name.endswith((".db-wal", ".db-shm", ".db-journal")) and not os.path.lexists(os.path.join(self.db, name)):
                del self.db_before[name]
        self.say(f"STOPPED {CORE_UNIT}")
        self.repair_tables()

    def install_setup(self):
        p, ds, sx = self.p, self.ds, self.sys
        # 3. the db-dir: copy, verify, then move; never deleted
        src = tree_sums(self.db)
        cp = os.path.join(self.bk, "db-dir.copy")
        shutil.copytree(self.db, self.w(cp), symlinks=True, copy_function=shutil.copy2)
        if tree_sums(cp) != src:
            sx.systemctl("system", "start", CORE_UNIT)
            raise Failed("the db-dir's copy does not verify by sha256; the db-dir was not moved and the old core was "
                         "started again")
        self.say(f"COPIED the db-dir: {sum(1 for v in src.values() if v[0] == 'file')} files, each verified by sha256")
        mode = os.stat(self.db).st_mode & 0o7777
        moved = os.path.join(self.bk, "db-dir")
        os.rename(self.w(self.db), self.w(moved))
        if tree_sums(moved) != src:
            raise Failed(f"the moved db-dir does not match what was copied ({moved})")
        self.db_after = moved
        os.mkdir(self.w(self.db))
        os.chmod(self.w(self.db), mode)
        for fn, data in sorted(self.db_files.items()):
            path = os.path.join(self.db, fn)
            with open(self.w(path), "wb") as fh:
                fh.write(data)
            os.chmod(self.w(path), 0o644 if fn == "station-call" else 0o600)
        if self.launcher and self.write_station_call and "station-call" not in self.db_files:
            with open(self.w(os.path.join(self.db, "station-call")), "w") as fh:
                fh.write(p["call"] + "\n")
        self.say(f"MOVED the db-dir into the backup; a new db-dir with {len(os.listdir(self.db))} file(s)")
        # 4. the setup files
        for e in self.writes:
            # on a remote, INSTALL_PY there keeps the old file beside it only when there is one
            bak = f"{e['run']}.bak-fresh-{self.utc}" if ds.on_remote(e["run"])[0] or os.path.lexists(e["run"]) else None
            ds.install_bytes(self.w(e["run"]), self.files[e["src"]], e["owner"], e["group"], e["mode"], bak)
            self.say(f"WROTE {e['run']}")
        for c in self.clears:
            sx.move_aside(self.w(c), f"{c}.bak-fresh-{self.utc}")
            self.say(f"MOVED ASIDE {c}")
        self.start_mounts(sx)
        for path, data, keys in self.keyed:
            owner, group, fmode = ds.file_stat(path)  # the station's own file keeps its owner and mode
            ds.install_bytes(self.w(path), data, owner, group, fmode, f"{path}.bak-fresh-{self.utc}")
            got = conf_keys((sx.read_root(path) or b"").decode(errors="replace"))
            wrong = [k for k, v in keys.items() if got.get(k) != v]
            if wrong:
                raise Failed(f"{path} does not read back {', '.join(wrong)} as the map's key lines set it")
            self.say(f"SET {', '.join(keys)} in {path}, read back")
        for k in self.pi_keyed:
            rem, rp = self.ds.on_remote(k["run"])
            try:
                got = rem.key("set", rp, k["key"], k["value"], f"{rp}.bak-fresh-{self.utc}")
            except self.ds.RemoteError as ex:
                raise Failed(str(ex)) from None
            rec = dict(got, file=k["run"], key=k["key"], bak=f"{rp}.bak-fresh-{self.utc}")
            with open(self.w(os.path.join(self.bk, "setup", f"remote-key-{k['key']}.json")), "w") as fh:
                json.dump(rec, fh, sort_keys=True)
            if got["new"] != k["value"]:
                raise Failed(f"{k['run']} does not read back {k['key']} as {k['value']} ({got['new']})")
            self.say(f"SET {k['key']} = {k['value']} in {k['run']} (was {got['old']}), read back; the old file kept "
                     f"beside it there")
        if self.unit_file and self.rewrite_unit:
            text = sx.read_root(self.unit_file).decode()
            ds.install_bytes(self.w(self.unit_file), unit_with_argv(text, p["argv"]).encode(), "root", "root", 0o644,
                             f"{self.unit_file}.bak-fresh-{self.utc}")
            sx.systemctl("system", "daemon-reload")
            if unit_argv(sx, CORE_UNIT) != p["argv"]:
                raise Failed("the core's unit does not give core.argv after its rewrite")
            self.say(f"WROTE {self.unit_file} (ExecStart from core.argv) and reloaded systemd")
        if self.launcher_write:
            lw = self.launcher_write
            if sx.read_root(lw["path"]) != lw["old"]:
                raise Failed("the core's launcher changed since --fresh read it; it was not written")
            ds.install_bytes(self.w(lw["path"]), lw["new"], lw["owner"], lw["group"], lw["mode"],
                             f"{lw['path']}.bak-fresh-{self.utc}")
            if sx.read_root(lw["path"]) != lw["new"]:
                raise Failed("the core's launcher does not read back as written")
            self.say(f"WROTE {lw['path']} (core arguments from core.argv; the old file kept beside it)")

    def run(self, dry):
        p, sx = self.p, self.sys
        self.prepare()
        commits = payload_commits(p)
        pin = p.get("pin")
        if pin:
            if len(commits) != 1 or commits[0]["repo"] != DEPLOY_REPO or commits[0]["sha"] != pin:
                raise Refused("pinned deploy must move only the requested greybeard-ale commit")
            commits[0]["pinned"] = True
        extras = {c["repo"]: c for c in commits if c["repo"] in EXTRA_CHECKOUTS}
        clones, moving, checked = [], [], []
        for repo in EXTRA_CHECKOUTS:
            if not pin and repo in self.m["repos"] and repo not in extras:
                raise Refused(f"no {repo} commit supplied")
        for c in commits:
            repo = c["repo"]
            if repo not in self.m["repos"]:
                raise Refused(f"the map names no {repo} repo to move")
            path = self.m["repos"][repo]
            if c["from"] is None:
                if not EXTRA_CHECKOUTS.get(repo, {}).get("clone") or os.path.lexists(path):
                    raise Refused(f"cannot clone {repo} at {path}")
                clones.append(c)
                self.say(f"PLAN clone {repo} at {c['sha'][:12]} after build and checks")
                continue
            if repo in extras:
                if not os.path.exists(os.path.join(path, ".git")):
                    raise Refused(f"missing {repo} checkout at {path}")
                self.say(f"PLAN {repo} at {c['sha'][:12]} after build and checks")
            if c["sha"] != c["from"]:
                moving.append(c)
            elif not pin and repo not in extras:
                continue
            checked.append(c)
            kept = take_commit(path, c, f"fresh-{self.utc}-{repo}.bundle", say=self.say)
            if c.get("public_switch"):
                for rel in private_files(path, c):
                    self.say(f"PLAN save and restore untracked {rel} (SHA256 verified)")
                self.say(f"PLAN kept untracked: {kept} paths")
                self.say(f"PLAN switch {repo} to public main {c['sha'][:12]}, save {c['from'][:12]} "
                         f"as {PRIVATE_BRANCH} and preserve {MELPE} if present")
            self.say(f"CHECKED the {repo} checkout is clean at {c['from'][:12]}; target {c['sha'][:12]}")
        self.station_files = {}
        switching = any(c.get("public_switch") for c in moving)
        for rel, encoded in self.p.get("station_files", {}).items():
            dest = station_path(self.m["repos"][DEPLOY_REPO], rel)
            if dest.exists() and not dest.is_file():
                raise Refused(f"station file path is not a regular file: {rel}")
            if switching and dest.is_file():
                self.station_files[rel] = dest.read_bytes()
                self.say(f"PLAN keep existing {rel} through public switch")
            else:
                self.station_files[rel] = base64.b64decode(encoded, validate=True)
                self.say(f"PLAN place station file {rel}")
        restart = any(needs_runner_restart(c) for c in extras.values())
        if restart:
            self.say(f"PLAN systemctl --user restart {GUIDE_UNIT} and check active")
        rc = self.deploy(dry=True)
        if rc != 0:
            raise Refused("the deploy's own checks refuse (its lines above); nothing was changed")
        if dry and pin:
            return 0
        if dry:
            t0 = time.time()
            br = self.store_record_breaches()
            self.say(f"PILOT the station records measured again after {time.time() - t0:.0f} s: "
                     f"{'no breach' if not br else str(len(br)) + ' breach(es)'}")
            for b in br[:20]:
                self.say(f"  PILOT {b}")
            self.say("DRY RUN: nothing was changed")
            return 0
        busy = [u for u in ROUNDTRIP_UNITS if sx.show("system", u, "ActiveState").get("ActiveState") in BUSY_STATES]
        if busy:
            raise Refused(f"a round trip is running here ({', '.join(busy)}): --fresh changes nothing while it runs")
        # 0. the map's packages: apt-get install each one missing (chrony; Tyr, 2026-12-01, for Alex's time sync). A
        # failed install stops the run here, before the backup and with the core untouched.
        for n, have in ([] if pin else self.packages):
            if not have:
                sx.install_package(n)
                if not sx.package_installed(n):
                    raise Failed(f"{n}: apt-get install exited 0, and dpkg does not read it installed")
            self.say(f"{n}: {'present' if have else 'installed'}")

        def activate():
            # Builds can take minutes. Recheck every checkout before the first fast-forward.
            for c in checked:
                take_commit(self.m["repos"][c["repo"]], c)
            for c in clones:
                clone_extra(self.m["repos"][c["repo"]], c)
                self.say(f"CLONED {c['repo']} at {c['sha'][:12]}")
            for c in moving:
                if pin:
                    move_checkout(self.m["repos"][c["repo"]], pin, pinned=True)
                    self.say(f"PINNED {pin[:12]} detached")
                    continue
                if c.get("public_switch"):
                    switch_public(self.m["repos"][c["repo"]], c, self.say)
                    continue
                if c.get("sibling"):
                    move_sibling(self.m["repos"][c["repo"]], c, self.say)
                    continue
                move_checkout(self.m["repos"][c["repo"]], c["sha"], c["repo"])
                self.say(f"MOVED the {c['repo']} checkout {c['from'][:12]} to {c['sha'][:12]} (fast-forward)")
            for rel, data in self.station_files.items():
                dest = station_path(self.m["repos"][DEPLOY_REPO], rel)
                if dest.is_file() and dest.read_bytes() == data:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
                    tmp.write(data)
                    os.fchmod(tmp.fileno(), 0o755 if rel.endswith(".sh") else
                              0o600 if rel == sf.CONFIG else 0o644)
                os.replace(self.w(tmp.name), self.w(dest))
                if sha_file(dest) != sha_bytes(data):
                    raise Failed(f"station file SHA256 mismatch: {rel}")
            if not pin:
                self.stop_core()

        if pin:
            if self.deploy(dry=False, before_copy=activate) != 0:
                raise Failed("pinned deploy failed")
            restart_controller(sx, p["port"], self.say)
            self.restart_stale()
            return self.confirm_steps()

        if self.deploy(dry=False, before_copy=activate, after_copy=self.install_setup) != 0:
            raise Failed("the deploy failed (its lines above)")
        built_core = any(c["repo"] == CORE_REPO for c in moving) or any(
            mk["repo"] == CORE_REPO for mk in self.m.get("makes", []))
        # 5. the core starts on the empty store
        lock_fd = None
        try:
            if self.launcher and self.launcher["guard"]:
                lib, L = self.launcher["LIB"], self.launcher["L"]
                lock_fd = os.open(self.w(os.path.join(lib, "switch.lock")), os.O_RDWR | os.O_CREAT, 0o644)
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                run_id = f"{self.utc}-fresh-{os.getpid()}"
                with open(self.w(os.path.join(lib, "switch.run")), "w") as fh:
                    fh.write(run_id + "\n")
                with open(self.w(os.path.join(L, "new-station")), "w") as fh:
                    fh.write(f"run={run_id}\n")
                self.say("PERMIT a new station's one start may make its identity (the installer's --new-station handshake)")
            if built_core:
                restart_unit(sx, "system", CORE_UNIT, self.say)
            else:
                sx.systemctl("system", "start", CORE_UNIT)
            self.wait_active("system", CORE_UNIT)
            self.wait_api(p["port"])
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
        if self.launcher and self.launcher["guard"] and os.path.lexists(os.path.join(self.launcher["L"], "new-station")):
            raise Failed("the core's start did not take the new-station permit")
        ids = sorted(f for f in os.listdir(self.db) if f.endswith(".id"))
        if ids != [f"{p['call']}.id"] or not os.path.exists(os.path.join(self.db, f"{p['call']}.db")):
            raise Failed("the new core made no single station identity, with its .db, for the station call")
        now = sx.core_cmdlines()
        if now != [p["argv"]]:
            raise Failed("the running core's command line is not core.argv")
        if built_core:
            head = git_run(self.m["repos"][CORE_REPO], "rev-parse", "HEAD")[1] if CORE_REPO in self.m["repos"] else ""
            action = f"RESTARTED the core on the build the deploy made ({CORE_REPO} {head[:12] or 'unread'})"
        else:
            action = "STARTED the core"
        self.say(f"{action} on the empty store, under the station call; its command line is core.argv")
        if restart:
            restart_unit(sx, "user", GUIDE_UNIT, self.say)
            self.wait_active("user", GUIDE_UNIT)
            self.say(f"RESTARTED {GUIDE_UNIT} and checked active")
        # 6. the book, over the core's API
        rows = p["book_rows"]
        r = sx.api(p["port"], {"cmd": "book_import", "csv": p["book_csv"], "source": "fresh"})
        if not r.get("ok") or r.get("imported") != len(rows) or r.get("errors"):
            raise Failed(f"book_import took {r.get('imported')} of {len(rows)} row(s) "
                         f"({len(r.get('errors') or [])} error(s); ok {r.get('ok')})")
        entries = sx.api(p["port"], {"cmd": "book_list"}).get("entries") or []
        for svc, addr in rows:
            if not [e for e in entries if addr in (e.get("call"), e.get("ale")) and e.get("service") == svc]:
                raise Failed("book_list does not hold a row book_import took")
        self.say(f"BOOK {len(rows)} row(s) imported and read back: the other station's address")
        # 6b. the channel plan, through the core's own call (channel_put, core docs/api.md at ebb2e76)
        for c in p["channels"]:
            req = {"cmd": "channel_put", "name": c["name"], "service": c["service"]}
            if c.get("label") not in (None, ""):  # no tuner port: the station's channel table alone sets it
                req["label"] = c["label"]
            r = sx.api(p["port"], req)
            if not r.get("ok") or r.get("result") not in ("added", "replaced", "same"):
                raise Failed(f"channel_put refused a {c.get('ale_role', 'calling')} channel")
        plan = sx.api(p["port"], {"cmd": "channels_list"}).get("channels") or []
        held = {((x.get("name") or "").upper(), x.get("service")) for x in plan if x.get("held") is not False}
        missing = sorted({c.get("ale_role", "calling") for c in p["channels"]
                          if (c["name"].upper(), c["service"]) not in held})
        if missing:
            raise Failed(f"channels_list does not hold every {', '.join(missing)} channel after channel_put")
        self.say(f"CHANNELS {len(p['channels'])} row(s) put in the core's plan (channel_put) and read back (channels_list)")
        # 7a. a recorded decode started before the deploy copied its decoders runs the replaced build and outlives the
        # controller's restart (the new one adopts it): stop it, and the controller queues the recording again to run
        # the new build (decode_ended). Every copy has landed, so a decode started from here on runs the new one.
        if sx.decoder_replaced():
            sx.systemctl("user", "stop", DECODE_UNIT)
            self.say(f"stopped {DECODE_UNIT.split('.')[0]}: it ran a decoder the deploy replaced; the controller "
                     f"queues its recording again on the new build")
        # 8. the controller reads the replaced tables
        restart_controller(sx, p["port"], self.say)
        # 8b. gale-key and its approver, where this station has them, run the code just deployed
        self.restart_keyers()
        # 8c. every other running unit the map lists that runs from a file the deploy changed (verify's data); WWV on
        # first, so a scanner restarted for its build or launcher starts with it
        wwv_changed = self.wwv_on()
        self.restart_stale()
        # 8d. the scanner scanning, WWV on, read back (Alex, 2026-12-01: "Make sure scanning's turned on")
        self.ensure_scanning(wwv_changed)
        # 9. the core's keying settings (core-settings.conf), through settings_set; the core writes keying.json
        for k, val in sorted((p.get("settings") or {}).items()):
            r = sx.api(p["port"], {"cmd": "settings_set", "key": k, "value": val})
            if not r.get("ok"):
                raise Failed(f"settings_set {k} was refused: {r.get('error')}")
        if (p.get("settings") or {}).get("ptt-line"):
            kk = (sx.api(p["port"], {"cmd": "keying_settings"}).get("keying") or {}).get("ptt_line")
            if (kk or "").upper() != p["settings"]["ptt-line"].upper():
                raise Failed("the core's keying settings do not give the PTT line core-settings.conf sets")
            self.say("PTT the core's ptt-line set (settings_set) and read back (keying_settings), as gale-key's")
        return self.confirm_steps()

    def restart_keyers(self):
        p, sx = self.p, self.sys
        keyers = [u for u in KEYER_UNITS if sx.show("system", u, "LoadState").get("LoadState") == "loaded"]
        for u in keyers:
            restart_unit(sx, "system", u, self.say)
            self.wait_active("system", u)
        if keyers:
            self.say(f"restarted {' and '.join(u.split('.')[0] for u in keyers)} (the deployed code; state untouched)")
            for _ in range(UNIT_WAIT_S):  # the DUMMY LOAD step goes through gale-key: wait until it answers steps
                try:
                    r = sx.api(p["port"], {"cmd": "steps"})
                    if r.get("ok") is True and isinstance((r.get("steps") or {}).get("dummy_load"), dict):
                        break
                except (OSError, ValueError):
                    pass
                sx.sleep(1)
            else:
                raise Failed(f"the core's steps has no DUMMY LOAD row {UNIT_WAIT_S} s after gale-key's restart")

    def confirm_steps(self):
        p, sx = self.p, self.sys
        # 10. the DUMMY LOAD confirmation, set as the kiosk sets it (Alex, 2026-11-30, for --fresh only): the
        # core's step_prepare and step_confirm; the controller writes it as root (gale-key's approver,
        # tools/gale_key.py approve; on a radio head, gale-rx's unit_step_act writes the Pi's gate)
        prep, done = sx.step(p["port"], DUMMY_STEP)
        if done is None or not done.get("ok"):
            why = (done or prep or {}).get("error") or (done or prep or {}).get("reason")
            raise Failed(f"the DUMMY LOAD step was refused: {why}")
        dl = ((sx.api(p["port"], {"cmd": "steps"}).get("steps") or {}).get("dummy_load") or {})
        if dl.get("ok") is not True:
            raise Failed(f"steps does not read the DUMMY LOAD as confirmed after its step: {dl.get('why')}")
        self.say(f"DUMMY LOAD confirmed through the core's step (attested {dl.get('attested')}); steps reads it ok")
        # 11. ALE ANSWER, walked as DUMMY LOAD (Alex, 2026-11-30): the core's step for each service the row
        # names and has not granted; read back from steps. Where the radio keys no ALE, the row says so.
        row = ((sx.api(p["port"], {"cmd": "steps"}).get("steps") or {}).get(ALE_STEP)) or {}
        if row.get("applies") is False:
            if any(k["key"] == ALE_LINK_KEY for k in self.m.get("keys", [])) and ALE_LINK_UNSET in (row.get("why") or ""):
                raise Failed(f"the map sets {ALE_LINK_KEY} in gale-rx.conf, and the controller still reads it unset "
                             f"after its restart: {row.get('why')}")
            self.say(f"ALE ANSWER {row.get('why') or 'not applicable'}")
            return 0
        if not row:
            raise Failed("the core's steps has no ALE ANSWER row: the controller or the core is older than the step")
        for svc in row.get("services") or []:
            if svc in (row.get("granted") or []):
                continue
            prep, done = sx.step(p["port"], ALE_STEP, service=svc)
            if done is None or not done.get("ok"):
                why = (done or prep or {}).get("error") or (done or prep or {}).get("reason")
                raise Failed(f"the ALE ANSWER step for {svc} was refused: {why}")
        row = ((sx.api(p["port"], {"cmd": "steps"}).get("steps") or {}).get(ALE_STEP)) or {}
        if row.get("ok") is not True:
            raise Failed(f"steps does not read ALE ANSWER as granted after its step: {row.get('why')}")
        self.say(f"ALE ANSWER granted through the core's step ({', '.join(row.get('granted') or [])}); steps reads it ok")
        return 0

    def store_record_breaches(self):
        out = record_breaches(self.db_before, self.db_after, live_db=True)
        for root, before in self.backups_before.items():
            out.extend(record_breaches(before, root))
        return out

    def check_records(self):
        """The records rule, measured: the backup against its source, the db-dir and earlier backups, the units
        and state left alone. Returns the breaches."""
        sx, out = self.sys, []
        bk_copy, bk_moved = os.path.join(self.bk, "db-dir.copy"), os.path.join(self.bk, "db-dir")
        if os.path.isdir(bk_copy) and os.path.isdir(bk_moved) and tree_sums(bk_copy) != tree_sums(bk_moved):
            out.append("the db-dir's copy and the moved db-dir differ")
        out += [f"store: {b}" for b in self.store_record_breaches()]
        after = unit_marks(sx, UNTOUCHED_UNITS)
        for k, v in sorted(self.units_before.items()):
            if k in self.restarted_untouched:
                continue  # a scanner (and its radio source) started or restarted on purpose (8c, 8d)
            if after.get(k) != v:
                out.append(f"{k} changed (state, main pid or start): it was to be left alone")
        # the DUMMY LOAD marker and the key log are the step's own writes (step 10); the rest of gale-key's
        # state must be as it was
        keep = {k: v for k, v in self.state_before.items()
                if os.path.basename(k) not in ("DUMMY_LOAD_CONFIRMED", "keylog.jsonl")}
        out += [f"gale-key state: {b}" for b in state_breaches(keep, state_marks(sx, GALE_KEY_STATE))]
        return out


# ---- a fresh installed station: the station side -------------------------------------------------------------
STATION_GIT = "https://github.com/Alex-Pennington/mARScom-station.git"
STATION_CHECKOUT = "mARScom-station"   # under the station user's home
INSTALL_RECORD = os.path.join(".local", "state", "marscom-install", "installed.record")
RECEIVER_ROOT = "greybeard-ale"        # scripts/install.sh's RECV: the receiver's sources and build
RECEIVER_DRIVER = "ale-scan"
KIOSK_UNIT = "gale-kiosk.service"
SCANNER_UNIT = "ale-scan.service"
INSTALLED_API_PORT = 4100              # the core's line API on an installed station
BREACH = "RECORDS BREACH:"
MARKS = "MARKS "                       # the station side's untouched-unit marks, for its second half
STATION_GIT_DIR = os.path.join(".local", "share", "marscom-git")  # the sources saga sends; --fresh never removes it
PUBLIC_GIT = "https://github.com/Alex-Pennington/"
DRAWS_SOURCE = "phoenix_nest_mars"     # the repository of install.sh's DRAWS_PIN


class InstalledStation(Station):
    """The station side of a fresh setup of a station that scripts/install.sh installs: two calls, "install" (checkout,
    station files, install.sh --fresh) and "post" (what a --fresh does after its deploy)."""

    def __init__(self, p, ds, sysx=None, out=None):
        super().__init__(p, ds, sysx, out)
        self.home = os.path.expanduser("~")
        self.checkout = os.path.join(self.home, STATION_CHECKOUT)
        self.m = {"units": [], "keys": [{"key": ALE_LINK_KEY}]}  # an unset ale-link fails ALE ANSWER

    def install(self):
        p, sx = self.p, self.sys
        if sx.hostname() != p["station"]:
            raise Refused(f"this host is {sx.hostname()}, not {p['station']}")
        if not sx.can_sudo():
            raise Refused("sudo -n is refused on the station: install.sh runs with no terminal")
        busy = [u for u in ROUNDTRIP_UNITS if sx.show("system", u, "ActiveState").get("ActiveState") in BUSY_STATES]
        if busy:
            raise Refused(f"a round trip is running here ({', '.join(busy)})")
        if p.get("index"):
            self.drop_redirects()
        screen = p.get("screen")
        if not screen and sx.show("system", KIOSK_UNIT, "UnitFileState").get("UnitFileState") == "enabled":
            screen = "monitor"  # the station had its screen on a monitor: the fresh setup keeps it
        back = self.move_station()
        before = unit_marks(sx, UNTOUCHED_UNITS)
        t0 = time.time()
        rc, breaches = self.run_install(screen)
        if rc == 2 and not breaches:
            self.restore_checkout(back)
            raise Refused("install.sh --fresh refused before any change (exit 2); the checkout is as it was")
        for b in breaches:
            self.say(f"FAILED records: {b}")
        if rc or breaches:
            raise Failed(f"install.sh --fresh exit {rc}" + (f", {len(breaches)} records breach(es)" if breaches else ""))
        record = os.path.join(self.home, INSTALL_RECORD)
        if not os.path.isfile(record):
            raise Failed("install.sh --fresh passed and left no installed.record")
        if os.path.getmtime(record) < t0 - 1:
            raise Failed("install.sh --fresh passed and left the installed.record of an earlier install")
        self.say("installed.record written by this run")
        print(MARKS + json.dumps({"before": before, "t0": t0}), file=self.out, flush=True)

    def git_base(self):
        """Where this station holds the sources saga sent."""
        return "file://" + os.path.join(self.home, STATION_GIT_DIR)

    def drop_redirects(self):
        """Removes the global git lines url.<a folder of STATION_GIT_DIR>.insteadOf <our GitHub repository>, and only
        those: the source of this run is named to git directly. A ~/.gitconfig left empty goes too."""
        r = subprocess.run(["git", "config", "--global", "--null", "--get-regexp", r"^url\..*\.insteadof$"],
                           capture_output=True, text=True)
        dropped = 0
        for item in r.stdout.split("\0"):
            key, _, value = item.partition("\n")
            repo = value[len(PUBLIC_GIT):-len(".git")]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", repo) or value != f"{PUBLIC_GIT}{repo}.git" \
                    or key != f"url.{self.git_base()}/{repo}.git.insteadof":
                continue
            r = subprocess.run(["git", "config", "--global", "--fixed-value", "--unset-all", key, value],
                               capture_output=True, text=True)
            if r.returncode:
                raise Refused(f"the global git line of {repo}.insteadOf cannot be removed: {r.stderr.strip()}")
            dropped += 1
        if not dropped:
            return
        self.say(f"REMOVED {dropped} insteadOf line(s) of {STATION_GIT_DIR} from the global git settings")
        conf = os.path.join(self.home, ".gitconfig")
        if os.path.isfile(conf) and not os.path.islink(conf):
            with open(conf, "rb") as fh:
                empty = not fh.read().strip()
            if empty:
                os.remove(self.w(conf))

    def move_station(self):
        """The station's checkout at the index's mARScom-station pin. Returns what to check out to put it back."""
        p, co, pin = self.p, self.checkout, self.p["pin"]
        rc, head, _ = git_run(co, "rev-parse", "--verify", "HEAD^{commit}")
        if rc:
            raise Refused(f"no {STATION_CHECKOUT} checkout in the station user's home")
        rc, dirty, _ = git_run(co, "status", "--porcelain", "--untracked-files=no")
        if rc or dirty:
            raise Refused(f"the {STATION_CHECKOUT} checkout has changes to tracked files or cannot be checked")
        branch = git_run(co, "symbolic-ref", "--quiet", "--short", "HEAD")[1]  # empty when detached
        if git_run(co, "cat-file", "-e", pin + "^{commit}")[0]:
            url = f"{self.git_base()}/mARScom-station.git" if p.get("index") else p["url"]
            git_run(co, "fetch", "--quiet", "--no-tags", url, pin)
            if git_run(co, "cat-file", "-e", pin + "^{commit}")[0]:
                raise Refused(f"the {STATION_CHECKOUT} checkout cannot fetch the index pin {pin[:12]}")
        rc, script, _ = git_run(co, "show", f"{pin}:scripts/install.sh")
        if rc or "--fresh)" not in script:
            raise Refused(f"scripts/install.sh at the index pin {pin[:12]} has no --fresh")
        if head != pin:
            rc, _, err = git_run(co, "checkout", "--quiet", "--no-overwrite-ignore", "--detach", pin)
            if rc or git_run(co, "rev-parse", "HEAD")[1] != pin:
                raise Refused(f"the {STATION_CHECKOUT} checkout did not move to {pin[:12]}: {err}")
        self.say(f"CHECKED the {STATION_CHECKOUT} checkout: {head[:12]} -> index pin {pin[:12]}")
        return branch or head

    def restore_checkout(self, back):
        if git_run(self.checkout, "checkout", "--quiet", "--no-overwrite-ignore", back)[0]:
            self.warn(f"the {STATION_CHECKOUT} checkout stays at the index pin")

    def run_install(self, screen):
        """scripts/install.sh --fresh on the operator's station files, which are in a private directory (mode 700)
        for this run alone: (exit code, its RECORDS BREACH lines)."""
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        private = tempfile.mkdtemp(prefix="marscom-station-files-",
                                   dir=self.w(runtime if runtime and os.path.isdir(runtime) else self.home))
        # removes the directory also when this process is killed: it sees the pipe close
        keeper = subprocess.Popen(["sh", "-c", 'cat >/dev/null; rm -rf -- "$1"', "sh", private],
                                  stdin=subprocess.PIPE, start_new_session=True)
        proc, breaches = None, []
        try:
            for rel, data in sorted(self.files.items()):
                if os.path.isabs(rel) or ".." in rel.split("/"):
                    raise Refused("an unsafe station file name")
                path = os.path.join(private, rel)
                os.makedirs(self.w(os.path.dirname(path)), mode=0o700, exist_ok=True)
                with os.fdopen(os.open(self.w(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
                    fh.write(data)
            argv = ["bash", os.path.join(self.checkout, "scripts", "install.sh"), "--fresh", "--station-files", private]
            if screen:
                argv += ["--screen", screen]
            self.say(f"RUN scripts/install.sh --fresh --station-files (private directory)"
                     f"{' --screen ' + screen if screen else ''}")
            env = None
            if self.p.get("index"):  # the sources and the version list saga sent
                env = dict(os.environ, MARSCOM_GIT_BASE=self.git_base(), MARSCOM_INDEX_REF=self.p["index"])
            proc = subprocess.Popen(argv, cwd=self.home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
            for ln in proc.stdout:
                text = ln.decode(errors="replace").rstrip().replace(private, "<station files>")
                self.say(text)
                if BREACH in text:
                    breaches.append(text.strip())
            try:
                return proc.wait(timeout=60), breaches
            except subprocess.TimeoutExpired:
                proc.kill()
                raise Failed("scripts/install.sh did not exit within 60 s after its last output") from None
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
            shutil.rmtree(self.w(private), ignore_errors=True)
            keeper.stdin.close()
            keeper.wait(10)
            if os.path.lexists(private):
                raise Failed("the private station-files directory could not be removed")

    def scanner_files(self):
        root = os.path.join(self.home, RECEIVER_ROOT)
        return [os.path.join(root, "build", "ale-scan"), os.path.join(root, "scripts", "station_scan.sh"),
                os.path.join(root, "scripts", "ale_scan_alpha.sh"),
                os.path.join(self.home, ".config", "systemd", "user", SCANNER_UNIT)]

    def wants_receiver(self):
        try:
            rows = json.loads(self.files.get("radios.json") or b"{}").get("radios") or []
        except (ValueError, AttributeError):
            return False
        return any(isinstance(r, dict) and r.get("driver") == RECEIVER_DRIVER for r in rows)

    def check_peer_maps(self):
        """Each service that this station runs ARQ in has a peer map, with a peer, where the controller reads it."""
        for svc in arq_services(with_shipped_tables(self.files, os.path.join(self.checkout, "plans", "services"))):
            data = local_bare_file(os.path.join(self.home, GALE_LOCAL, svc), S5066_PEERS)
            if data is None:
                raise Failed(f"service {svc}: no 5066 peer map is installed where the controller reads it")
            if not peer_lines(data):
                raise Failed(f"service {svc}: the installed 5066 peer map holds no peer")
            self.say(f"PASS 5066 peer map {svc}")

    def check_channel_plan(self, port):
        """The core's plan holds the calling, data and voice rows of each service that this station works: a send on a
        channel that the plan lacks is refused."""
        reply = self.sys.api(port, {"cmd": "channels_list"})
        held = {((x.get("name") or "").upper(), x.get("service")) for x in reply.get("channels") or []
                if x.get("held") is not False}
        missing = []
        for svc, table in worked_channel_tables(self.files, os.path.join(self.checkout, "plans")).items():
            roles = {c.get("ale_role") for c in table.values()}
            lacks = {c.get("ale_role") for name, c in table.items() if (name, svc) not in held}
            missing += [f"service {svc} {role}" for role in ROLES if role in lacks]
            if roles & set(ROLES) and not lacks & set(ROLES):
                self.say(f"PASS channel plan {svc}: {', '.join(r for r in ROLES if r in roles)}")
        if missing:
            raise Failed(f"the core's channel plan (channels_list) lacks a channel: {', '.join(missing)}")

    def post(self):
        """What --fresh does after its deploy: the guide runner, the controller and keyers, WWV and the scanner, DUMMY
        LOAD, ALE ANSWER; then the untouched units against the marks from before install.sh."""
        sx, port, marks = self.sys, self.p["port"], self.p["marks"]
        self.check_peer_maps()
        self.wait_api(port)
        self.check_channel_plan(port)
        if sx.show("user", GUIDE_UNIT, "LoadState").get("LoadState") == "loaded":
            restart_unit(sx, "user", GUIDE_UNIT, self.say)
            self.wait_active("user", GUIDE_UNIT)
            self.say(f"RESTARTED {GUIDE_UNIT} and checked active")
        else:
            self.say(f"{GUIDE_UNIT}: not on this station")
        if sx.decoder_replaced():
            sx.systemctl("user", "stop", DECODE_UNIT)
            self.say(f"stopped {DECODE_UNIT.split('.')[0]}: it ran a decoder the install replaced")
        restart_controller(sx, port, self.say)
        self.restart_keyers()
        if sx.show("user", SCANNER_UNIT, "LoadState").get("LoadState") == "loaded":
            build = os.path.join(self.home, RECEIVER_ROOT, SCANNER_BUILDS[SCANNER_UNIT][0])
            self.m["units"] = [{"unit": SCANNER_UNIT, "scope": "user", "files": [build]}]
        elif self.wants_receiver():
            raise Failed(f"the station files name a receiver and {SCANNER_UNIT} is not installed")
        self.ensure_scanning(self.wwv_on())
        rc = self.confirm_steps()
        self.check_untouched(marks["before"], marks["t0"])
        return rc

    def check_untouched(self, before, t0):
        """UNTOUCHED_UNITS as they were: the same state, main pid and start, unless this run restarted the scanner on
        purpose, or install.sh replaced its build, launcher or unit (its restart, and sdrplay's with it)."""
        def replaced(path):
            try:
                return os.stat(path).st_ctime >= t0 - 1
            except OSError:
                return False

        rebuilt = any(replaced(f) for f in self.scanner_files())
        after = unit_marks(self.sys, UNTOUCHED_UNITS)
        changed = []
        for unit, was in sorted(before.items()):
            now = after.get(unit)
            if was[0] != "active" or unit in self.restarted_untouched or (now and list(now) == list(was)):
                continue
            if now and now[0] == "active" and rebuilt:
                continue
            changed.append(unit)
        if changed:
            raise Failed(f"{', '.join(changed)} changed (state, main pid or start): it was to be left alone")
        self.say(f"untouched units held ({len(before)})")


def installed_main(p, out, ds, sysx=None):
    st = InstalledStation(p, ds, sysx, out)

    def stopped(signum, frame):
        raise Failed(f"signal {signum}")

    old = {s: signal.signal(s, stopped) for s in (signal.SIGHUP, signal.SIGTERM)}
    try:
        return (st.install() or 0) if p["phase"] == "install" else st.post()
    except Refused as ex:
        st.say(f"REFUSED {ex}")
        return 2
    except (Failed, OSError, RuntimeError, ValueError, KeyError) as ex:
        st.say(f"FAILED {'step' if isinstance(ex, Failed) else type(ex).__name__}: {ex}")
        return 1
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def station_main(stream, out=sys.stdout, ds=None, sysx=None, manifest=None):
    """The station side: the payload is one JSON line on stream. Exit as the module docstring says."""
    if ds is None:
        ds = sys.modules["deploy_station"]
    p = json.loads(stream.readline())
    if p.get("phase"):
        return installed_main(p, out, ds, sysx)
    st = Station(p, ds, sysx, out, manifest)
    rc = 0
    try:
        try:
            rc = st.run(p.get("dry", False))
        except OSError as ex:
            if st.started:
                raise
            raise Refused(f"{type(ex).__name__}: {ex}") from None
    except Refused as ex:
        st.say(f"REFUSED {ex}")
        st.say("fresh: refused; nothing was changed")
        return 2
    except (Failed, OSError, RuntimeError) as ex:
        st.say(f"FAILED {type(ex).__name__ if not isinstance(ex, Failed) else 'step'}: {ex}")
        st.say(f"fresh: stopped; nothing was undone or deleted; the backup is {st.bk if st.started else 'not made'}")
        rc = 1
    if st.started:
        br = st.check_records()
        for b in br:
            st.say(f"RECORDS BREACH {b}")
        st.say(f"RECORDS {'held' if not br else 'BREACHED'}: the db-dir copy verified before the move, nothing "
               f"deleted, the db-dir and earlier backups, the scanners (but one restarted because its build or launcher "
               f"changed) and gale-key's state (but the DUMMY LOAD marker its step writes) {'unchanged' if not br else 'see above'}")
        if br and rc == 0:   # the station records are the one protected thing: a breach fails the run
            st.say(f"FAILED records: {len(br)} breach(es) of the station records during the run (RECORDS BREACH "
                   f"above); nothing was undone or deleted; the backup is {st.bk if st.started else 'not made'}")
            rc = 1
        try:
            with open(st.w(os.path.join(st.bk, "fresh.log")), "w") as fh:
                fh.write("\n".join(st.lines) + "\n")
        except OSError:
            pass
    for w in st.warnings:
        print(f"SUMMARY WARNING {w}", file=out)
    return rc


# BOOT: the station runs `python3 -I -c BOOT`; stdin is deploy_station.py (including the resolver) and this file, each after its
# length, then the payload line.
BOOT = ("import io,sys,types\nf=sys.stdin.buffer\n"
        "def m(name):\n"
        " n=int(f.readline());s=f.read(n);assert len(s)==n,name+': arrived short'\n"
        " mod=types.ModuleType(name);mod.__file__=name+'.py';sys.modules[name]=mod\n"
        " exec(compile(s,name+'.py','exec'),mod.__dict__);return mod\n"
        "m('deploy_station');fs=m('fresh_station')\n"
        "sys.exit(fs.station_main(io.TextIOWrapper(f)))\n")


# ---- saga ------------------------------------------------------------------------------------

def roundtrip_busy(text):
    """The round-trip units `systemctl is-active` reads as running, from its output (one state per line, in
    ROUNDTRIP_UNITS' order)."""
    states = text.split()
    return [u for u, st in zip(ROUNDTRIP_UNITS, states) if st in BUSY_STATES]


def checkout_head(m, repo_name, host):
    """The station's checkout of repo_name at its HEAD commit, read over ssh (None if absent for extras, "" if unreadable)."""
    co = m["repos"][repo_name]
    rel = os.path.relpath(co, "/nonexistent-home")
    where = ('"$HOME"/' + shlex.quote(rel)) if not rel.startswith("..") else shlex.quote(co)
    command = f"git -C {where} rev-parse --verify HEAD^{{commit}}"
    if repo_name in EXTRA_CHECKOUTS:
        command = f"if [ ! -e {where} ] && [ ! -L {where} ]; then echo absent; else {command}; fi"
    rc_, txt = ssh_out(host, command)
    if not rc_ and txt.strip() == "absent":
        return None
    return txt.strip() if rc_ == 0 else ""


def station_facts(m, repo_name, host, sha):
    """Facts (commit_facts) of commit sha in the station's checkout of repo_name, read over ssh, or None."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        return None
    co = m["repos"][repo_name]
    rel = os.path.relpath(co, "/nonexistent-home")
    where = ('"$HOME"/' + shlex.quote(rel)) if not rel.startswith("..") else shlex.quote(co)
    rc_, txt = ssh_out(host, f"git --no-replace-objects -C {where} log -1 --format={FACT_FORMAT} {sha} --")
    return parse_facts(txt) if rc_ == 0 else None


def ssh_out(host, command):
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def git_blob(repo_path):
    def blob(_repo, src):
        if _repo == DEPLOY_REPO and src in sf.FILES:
            return sf.resolve(src, repo_path).read_bytes()
        r = subprocess.run(["git", "-C", repo_path, "show", f"HEAD:{src}"], capture_output=True)
        return r.stdout if r.returncode == 0 else None
    return blob


class Log:
    def __init__(self, path, mask):
        self.path, self.mask = path, mask
        os.makedirs(store_write(os.path.dirname(path), []), exist_ok=True)
        self.fh = open(store_write(path, []), "a")

    def __call__(self, s):
        s = self.mask(s)
        print(s, flush=True)
        self.fh.write(s + "\n")
        self.fh.flush()


def payload(station, v, sets, m_text, map_name, dry, utc, pairs):
    files = sets[station]
    keep = {r: base64.b64encode(d).decode() for r, d in files.items()
            if not r.endswith(NOTE_SUFFIXES) and r not in ("book.csv", "core-channels.csv", "core-settings.conf")}
    return {"station": station, "dry": dry, "utc": utc, "call": v["call"], "argv": v["argv"], "db_dir": v["db_dir"],
            "port": v["port"], "files": keep, "book_csv": files["book.csv"].decode(),
            "book_rows": v["book_rows"], "channels": v["channels"], "settings": v["settings"], "map_text": m_text, "map_name": map_name, "mask": pairs}


def suite_checkout(repo):
    return os.path.realpath(repo) == os.path.realpath(REPO) or os.path.isfile(os.path.join(repo, "tools", "suite_release.py"))


def send_station(log, station, p, repo, ssh_host=None):
    """Run the station side on station with payload p, its lines into the log: (exit code 0, 1 or 2, or None when ssh
    did not end; the marks the station side reported, or None)."""
    helper = sf.bundled_helper()
    me = open(os.path.join(repo, "tools", "fresh_station.py"), "rb").read()
    stream = (b"%d\n" % len(helper) + helper + b"%d\n" % len(me) + me + json.dumps(p).encode() + b"\n")
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_host or station, "python3 -I -c " + shlex.quote(BOOT)]
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    proc.stdin.write(stream)
    proc.stdin.close()
    marks = None
    for ln in proc.stdout:
        line = ln.decode(errors="replace").rstrip()
        if line.startswith(MARKS):
            marks = json.loads(line[len(MARKS):])
            continue
        log(f"[{station}] {line}")
    try:
        rc = proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        log("FAILED station ssh did not exit within 60 s after its last output")
        return None, marks
    if rc not in (0, 1, 2):
        log(f"FAILED the station side ended with exit {rc}")
        rc = 1
    return rc, marks


def read_install_files(root, station):
    """{relative path: bytes} of the operator's station-files folder of one station, for scripts/install.sh. Nothing of
    it is printed."""
    folder = os.path.join(root, station)
    if not os.path.isdir(folder):
        raise Refused(f"no station-files folder for {station}: name the directory with --station-files or "
                      f"{INSTALL_FILES_ENV}")
    files = {}
    for dp, dns, fns in os.walk(folder):
        if any(os.path.islink(os.path.join(dp, n)) for n in dns + fns):
            raise Refused(f"{station}'s station-files folder holds a link")
        for fn in fns:
            path = os.path.join(dp, fn)
            data = local_bare_file(dp, fn)
            if data is None:
                raise Refused(f"{station}'s station-files folder holds something that is no plain file")
            files[os.path.relpath(path, folder)] = data
    if not files:
        raise Refused(f"{station}'s station-files folder is empty")
    return files


def install_mask_pairs(files, station):
    """Every value of the station files that a log line could carry, by its role."""
    pairs, services = [], set()
    for rel in files:
        mt = re.match(r"(?:services|channels|identity|peer)/([^/.]+)", rel)
        if mt:
            services.add(mt.group(1).lower())

    def add(value, role):
        value = str(value).strip().strip('"')
        if value and value.lower() not in services and value.upper() not in ("RTS", "DTR", "TRUE", "FALSE", "AUTO"):
            pairs.append((value, f"<{station} {role}>"))

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k).lower())
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif re.search(r"freq|hz|serial|call|address|host", key) or (key == "name"):
            add(node, "value")

    for rel, data in sorted(files.items()):
        text = data.decode(errors="replace")
        if rel == "appliance.conf" and conf_station(data):
            add(conf_station(data), "station call")
        elif rel in ("book.csv", "core-channels.csv"):
            for row in csv.DictReader(io.StringIO(text)):
                for k in ("name", "label", "call", "ri", "ale", "members"):
                    for v in re.split(r"[\s;,]+", row.get(k) or ""):
                        add(v, "book or channel value")
        elif rel.endswith("own_address.txt"):
            for a in identity_addresses(data):
                add(a, "own address")
        elif rel.endswith(S5066_OWN) or rel.startswith("peer/"):
            for ln in text.splitlines():
                for v in ln.split("#", 1)[0].split():
                    add(v, "address")
                    if S5066_RE.fullmatch(v):
                        n = int(v, 16)
                        for form in (f"0x{n:07X}", f"0x{n:07x}", f"0x{n:X}", f"0x{n:x}"):
                            add(form, "5066 address")
        elif rel.endswith(".json"):
            try:
                walk(json.loads(data))
            except ValueError:
                pass
        elif rel.startswith("chrony/"):
            for v in re.findall(r"(?m)^\s*server\s+(\S+)", text):
                add(v, "time server")
        elif rel.endswith((".conf", ".env")):
            for k, v in env_values(data).items():
                if k not in ("ptt-line", "poll-s") and not k.endswith("-MS"):
                    add(v, "station value")
    return pairs


def bare_sources(bare, index, pins):
    """What a station needs from saga's bare repositories under bare for the version list of index commit index (pins:
    repository -> commit): [(repository, commit)]. Refused when a repository does not hold a commit, or when the pinned
    install.sh cannot take another source."""
    def held(repo, sha):
        if git_run(os.path.join(bare, repo + ".git"), "cat-file", "-e", sha + "^{commit}")[0]:
            raise Refused(f"{repo}: the bare repository {os.path.join(bare, repo + '.git')} does not hold the pinned "
                          f"commit {sha}")

    for repo, sha in sorted(pins.items()):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", repo) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise Refused("the version list has a line that is not a repository and a commit")
        held(repo, sha)
    held("mARScom", index)
    station = pins["mARScom-station"]
    rc, script, _ = git_run(os.path.join(bare, "mARScom-station.git"), "show", f"{station}:scripts/install.sh")
    repos = re.search(r"(?m)^REPOS=\(([^)]*)\)", script)
    draws = re.search(r"(?m)^DRAWS_PIN=([0-9a-f]{40})$", script)
    if rc or "MARSCOM_GIT_BASE" not in script or not repos or not draws:
        raise Refused(f"mARScom-station: scripts/install.sh at the pinned commit {station} cannot take saga's sources")
    held(DRAWS_SOURCE, draws[1])
    missing = [r for r in repos[1].split() if r not in pins]
    if missing:
        raise Refused(f"the version list pins no commit of {', '.join(missing)}")
    return ([("mARScom", index), ("mARScom-station", station)]
            + [(r, pins[r]) for r in repos[1].split() if r != "mARScom-station"] + [(DRAWS_SOURCE, draws[1])])


def send_sources(log, host, bare, sources):
    """Puts each (repository, commit) of sources into the station's folder STATION_GIT_DIR over ssh, from saga's bare
    repositories. The station needs no login to saga."""
    for repo, sha in sources:
        there = f"{STATION_GIT_DIR}/{repo}.git"
        rc, txt = ssh_out(host, f"git init -q --bare {shlex.quote(there)} && "
                                f"git -C {shlex.quote(there)} config uploadpack.allowAnySHA1InWant true")
        if rc:
            raise Refused(f"{repo}: the station's folder {there} cannot be made: {txt.strip()[-200:]}")
        rc, _, err = git_run(os.path.join(bare, repo + ".git"), "push", "--quiet", f"{host}:{there}",
                             f"{sha}:refs/pins/{sha}")
        if rc:
            raise Refused(f"{repo}: commit {sha} cannot be sent to the station: {err[-200:]}")
        log(f"SENT {repo} {sha[:12]} to the station's {STATION_GIT_DIR}")


def run_installed(station, files_root, source, dry, screen=None, ssh_host=None, repo=REPO, t2=None, out_dir=None,
                  read=None):
    """A fresh setup of an installed station, from saga: (exit code 0/1/2/3, log path). read(host, command) is
    station_read.on."""
    import station_read
    read = read or station_read.on
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_dir or os.path.join(repo, "local", "fresh")
    logpath = os.path.join(out_dir, f"{station}-{utc}{'-dry' if dry else ''}.log")
    mask = Mask()
    log = Log(logpath, mask)
    host = ssh_host or station

    def refused(why):
        log(f"REFUSED {why}")
        log(f"fresh {station}: refused on saga; nothing was sent or changed; exit 2")
        return 2, logpath

    log(f"fresh {station}: an installed station, by scripts/install.sh --fresh{' (dry run)' if dry else ''}; "
        f"log {logpath}")
    if os.getenv("GALE_DEPLOY_COMMIT"):
        return refused("a pinned deploy cannot apply to a station installed by scripts/install.sh")
    try:
        pins = station_read.index_release()[1]
        pin = pins["mARScom-station"]
        if not re.fullmatch(r"[0-9a-f]{40}", pin):
            raise ValueError("the index's mARScom-station pin is not a commit")
        bare = station_read.bare_source()  # (saga's bare repositories, index commit), or None
        sources = bare_sources(*bare, pins) if bare else []
        files = read_install_files(files_root, station)
        sets = add_peer_files(read_bare(source))
        peers = install_peer_files(files_root, station, files, os.path.join(repo, "plans", "services"))
        files.update(peers)
        typed = len(files) - len(peers)
        plan, added = install_channel_plan(files, os.path.join(repo, "plans"))
        if plan is not None:
            files["core-channels.csv"] = plan
        for v, role in mask_pairs(sets, station) + install_mask_pairs(files, station):
            mask.add(v, role)
        env = t2_env(sets)
    except (Refused, OSError, ValueError, KeyError, csv.Error) as ex:
        return refused(f"{type(ex).__name__}: {ex}" if isinstance(ex, KeyError) else str(ex))
    log(f"CHECKED the published index pins: mARScom-station {pin[:12]}; {typed} station file(s)")
    if bare:
        log(f"CHECKED the version list and {len(sources)} source commit(s) are those of the bare repositories in "
            f"{bare[0]} (index {bare[1][:12]})")
    else:
        log("CHECKED the version list is GitHub's; the station takes its sources from GitHub")
    log(f"BUILT {len(peers)} 5066 peer map(s) from the station files")
    log(f"BUILT {added} core channel row(s) from the service channel tables, after the operator's")
    for st in STATIONS:
        rc_, txt = ssh_out(st, "systemctl is-active " + " ".join(ROUNDTRIP_UNITS) + "; true")
        if rc_ != 0:
            return refused(f"cannot ask {st} whether a round trip runs: {txt.strip()[-200:]}")
        if roundtrip_busy(txt):
            return refused(f"a round trip is running on {st}")
    log("CHECKED no round trip runs on either station")
    if dry:
        rc_, out = read(host, f'git -C "$HOME/{STATION_CHECKOUT}" rev-parse HEAD && git -C "$HOME/{STATION_CHECKOUT}" '
                              "--no-optional-locks status --porcelain --untracked-files=no")
        lines = out.splitlines()
        if rc_ != 0 or not lines:
            return refused(f"{station}'s {STATION_CHECKOUT} checkout cannot be read")
        if len(lines) > 1:
            return refused(f"{station}'s {STATION_CHECKOUT} checkout has changes to tracked files")
        log(f"PLAN {station}: checkout {lines[0][:12]} to index pin {pin[:12]}, then scripts/install.sh --fresh, the "
            "checks and T2. No file sent; nothing was changed.")
        return 0, logpath
    p = {"station": station, "phase": "install", "utc": utc, "port": INSTALLED_API_PORT, "pin": pin,
         "url": STATION_GIT, "screen": screen, "mask": mask.pairs,
         "files": {r: base64.b64encode(d).decode() for r, d in files.items()}}
    if bare:
        try:
            send_sources(log, host, bare[0], sources)
        except (Refused, OSError) as ex:
            log(f"REFUSED {ex}")
            log(f"fresh {station}: refused on saga; the station's installation is unchanged; exit 2")
            return 2, logpath
        p["index"] = bare[1]
    rc, marks = send_station(log, station, p, repo, ssh_host)
    if rc == 0 and marks is None:
        log("FAILED the station side reported no untouched-unit marks")
        rc = 1
    if rc != 0:
        rc = 1 if rc is None else rc
        log(f"fresh {station}: FAIL; T2 not run; exit {rc}")
        return rc, logpath
    state = station_read.install_state(host, read)
    log(f"{station} install_state: {state['reason']}")
    if not state["ok"]:
        log(f"fresh {station}: FAIL; the station is not as installed; T2 not run; exit 1")
        return 1, logpath
    post = dict(p, phase="post", marks=marks)
    rc, _ = send_station(log, station, post, repo, ssh_host)
    if rc != 0:
        rc = 1 if rc is None else rc
        log(f"fresh {station}: FAIL; T2 not run; exit {rc}")
        return rc, logpath
    t2dir = os.path.join(out_dir, f"{station}-{utc}-t2")
    rc = run_t2(log, env, t2dir, station, repo, t2, sets=sets)
    log(f"fresh {station}: {'PASS' if rc == 0 else 'FAIL'}; T2 on {station} exit {rc} ({os.path.join(t2dir, 'last.txt')}); "
        f"exit {rc}")
    return rc, logpath


def run(station, source, dry, ssh_host=None, repo=REPO, t2=None, out_dir=None, core_saga=None):
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_dir or os.path.join(repo, "local", "fresh")
    logpath = os.path.join(out_dir, f"{station}-{utc}{'-dry' if dry else ''}.log")
    mask = Mask()
    log = Log(logpath, mask)
    sys.path.insert(0, os.path.join(repo, "tools"))
    pin = os.getenv("GALE_DEPLOY_COMMIT")
    source_repo = repo
    dev_head = None
    if pin is not None:
        import station_read
        source_repo = os.getenv("GALE_PIN_TREE")
        try:
            if not source_repo or station_read.deploy_pin(pin, repo) != pin or git_run(source_repo, "rev-parse", "HEAD")[1] != pin:
                raise ValueError("use test-menu.sh steps for pinned deploys")
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            log(f"REFUSED: {exc}")
            return 2, logpath
        if os.getenv("GALE_DEV_BRANCH") == station_read.DEV_BRANCH:
            dev_head = station_read.DEV_PIN
        log(f"PINNED {pin}")
    import deploy_station as ds
    map_name = f"deploy/stations/{station}.map"
    try:
        config = ds.station_config(repo)
        m_text = ds.load_map(os.path.join(repo, map_name), config)
        repo_dir = ds.setting(config, "repo_dir")
        suite_url = ds.setting(config, "suite_url")
        clock_path = ds.setting(config, "wwv")
        core_saga = core_saga or CORE_SAGA or os.path.join(repo_dir, CORE_REPO + ".git")
        m = ds.parse_map(m_text, "/nonexistent-home", map_name)
        sources = {e["src"] for e in m["entries"] if e["repo"] == DEPLOY_REPO
                   and e["kind"] in ("copy", "run") and e["src"] in sf.FILES}
        sources.update((map_name, sf.CONFIG))
        # a unit verifies the other station too (T3 on gangleri checks har): ship the peer's map
        sources.update(f"deploy/stations/{st}.map" for st in STATIONS if st != station)
        station_files = {rel: base64.b64encode(sf.resolve(rel, repo).read_bytes()).decode()
                         for rel in sorted(sources)}
        log(f"fresh {station}: bare files from {source if source != DEFAULT_BARE else 'the master on saga'}"
            f"{' (dry run)' if dry else ''}; log {logpath}")
        suite = None
        branch = CORE_BRANCH
        if suite_checkout(repo):
            try:
                import suite_release
                suite = suite_release.published()
                core_saga = str(suite_release.check(repo, suite))
                branch = suite_release.BRANCH
                log(f"CHECKED the version list is that of {suite_release.source()}")
            except (ImportError, KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
                raise Refused(f"mARScom pair: {exc}") from exc
            if CORE_REPO not in m["repos"] or pin:
                raise Refused("mARScom needs the paired core and no comparison pin")
            log(f"CHECKED mARScom {suite['commit']} core {suite['core_commit']}")
            why = None
        else:
            why = None if dry else saga_main_refusal(source_repo, comparison=bool(dev_head and pin == dev_head))
        if why:
            raise Refused(why)
        sets = add_peer_files(read_bare(source))
        for v, role in mask_pairs(sets, station):
            mask.add(v, role)
        v = validate(station, m, sets, git_blob(source_repo))
        env = t2_env(sets)
    except (Refused, ds.MapError, OSError, ValueError) as ex:
        log(f"REFUSED {ex}")
        log(f"fresh {station}: refused on saga; nothing was sent or changed; exit 2")
        return 2, logpath
    # no round trip runs on either station: --fresh stops a core and restarts the controller
    for st in STATIONS:
        rc_, txt = ssh_out(st, "systemctl is-active " + " ".join(ROUNDTRIP_UNITS) + "; true")
        if rc_ != 0:
            log(f"REFUSED cannot ask {st} whether a round trip runs: {txt.strip()[-200:]}")
            log(f"fresh {station}: refused on saga; nothing was sent or changed; exit 2")
            return 2, logpath
        busy = roundtrip_busy(txt)
        if busy:
            log(f"REFUSED a round trip is running on {st} ({', '.join(busy)}): --fresh changes nothing while it runs")
            log(f"fresh {station}: refused on saga; nothing was sent or changed; exit 2")
            return 2, logpath
    log("CHECKED no round trip runs on either station")
    # Pin each target before sending the payload.
    commits = []
    try:
        if DEPLOY_REPO not in m["repos"]:
            raise Refused(f"{map_name} names no {DEPLOY_REPO} repo")
        station_head = checkout_head(m, DEPLOY_REPO, ssh_host or station)
        sib = {"base": suite["base"], "facts": lambda h: station_facts(m, DEPLOY_REPO, ssh_host or station, h)} if suite else None
        sha, bundle, switch = deploy_commit(
            source_repo, station_head, map_name, pin=pin, dev_head=dev_head,
            private_saga=None if suite else os.path.join(repo_dir, DEPLOY_REPO + ".git"), sibling=sib)
        log(f"CHECKED the commit being deployed is {sha[:12]}; {station}'s {DEPLOY_REPO} checkout is at "
            f"{station_head[:12]}" + ("" if bundle is None else f"; a bundle of {len(bundle)} bytes carries it there"))
        commits.append({"repo": DEPLOY_REPO, "public_switch": switch, "sha": sha, "from": station_head, "ref": "HEAD",
                        "bundle": None if bundle is None else base64.b64encode(bundle).decode()})
        if sib and sib.get("moved"):
            commits[-1]["sibling"] = sib["base"]
            log(f"CHECKED {DEPLOY_REPO} head {station_head[:12]} and {sha[:12]} are mARScom pairs on the same base {sib['base'][:12]}")
        label = branch if suite else "saga's " + branch
        if not pin and CORE_REPO in m["repos"]:
            core_head = checkout_head(m, CORE_REPO, ssh_host or station)
            csib = {"base": suite["core_base"], "facts": lambda h: station_facts(m, CORE_REPO, ssh_host or station, h)} if suite else None
            csha, cbundle, cref = core_commit(core_saga, core_head, branch, sibling=csib) if suite else core_commit(core_saga, core_head)
            log(f"CHECKED the core being deployed is {label}, {csha[:12]}; {station}'s {CORE_REPO} "
                f"checkout is at {core_head[:12]}"
                + ("" if cbundle is None else f"; a bundle of {len(cbundle)} bytes carries it there"))
            commits.append({"repo": CORE_REPO, "sha": csha, "from": core_head, "ref": cref,
                            "bundle": None if cbundle is None else base64.b64encode(cbundle).decode()})
            if csib and csib.get("moved"):
                commits[-1]["sibling"] = csib["base"]
        if not pin and DRAWS_REPO in m["repos"]:
            draws_head = checkout_head(m, DRAWS_REPO, ssh_host or station)
            dsib = {"base": suite["core_base"], "facts": lambda h: station_facts(m, DRAWS_REPO, ssh_host or station, h)} if suite else None
            dsha, dbundle, dref = core_commit(core_saga, draws_head, branch, repo=DRAWS_REPO, sibling=dsib) if suite else core_commit(core_saga, draws_head, repo=DRAWS_REPO)
            log(f"CHECKED the 857Draws unit's scripts being deployed are {label}, {dsha[:12]}; {station}'s "
                f"{DRAWS_REPO} checkout is at {draws_head[:12]}"
                + ("" if dbundle is None else f"; a bundle of {len(dbundle)} bytes carries it there"))
            commits.append({"repo": DRAWS_REPO, "sha": dsha, "from": draws_head, "ref": dref,
                            "bundle": None if dbundle is None else base64.b64encode(dbundle).decode()})
            if dsib and dsib.get("moved"):
                commits[-1]["sibling"] = dsib["base"]
        if suite:
            try:
                suite_release.validate_plan(suite, commits)
            except ValueError as exc:
                raise Refused(str(exc)) from exc
        for name, policy in EXTRA_CHECKOUTS.items():
            if pin or name not in m["repos"]:
                continue
            head = checkout_head(m, name, ssh_host or station)
            if head == "" or (head is None and not policy["clone"]):
                log(f"PLAN {station}: missing or unreadable {name} checkout")
                raise Refused(f"{station} needs an existing {name} checkout")
            saga_git = policy.get("saga", os.path.join(repo_dir, name + ".git"))
            expected = None
            if name == SUITE_REPO:
                expected = refresh_saga_main(name, saga_git, policy.get("github", suite_url), dry, log)
            extra = extra_commit(station, name, head, saga_git)
            if expected and extra["sha"] != expected:
                raise Refused(f"{name}: saga main changed after checking GitHub main")
            how = "already current" if head == extra["sha"] else "bundle"
            action = f"clone {name} from" if head is None else f"{name} {head[:12]} to"
            log(f"PLAN {station}: {action} saga main {extra['sha'][:12]} ({how})")
            commits.append(extra)
    except Refused as ex:
        log(f"REFUSED {ex}")
        log(f"fresh {station}: refused on saga; nothing was sent to the station; exit 2")
        return 2, logpath
    for n in v["notes"]:
        log(f"NOTE {n} is a note, not installed")
    log(f"VALID {len(sets[station])} bare file(s); the station call is every worked service's address; "
        f"the book names the other station's address")
    p = payload(station, v, sets, m_text, map_name, dry, utc, mask.pairs)
    p["station_files"] = station_files
    p["wwv"] = clock_path
    p["commits"] = commits
    if pin:
        p["pin"] = pin
    if dry:
        # Keep bundle planning and bare-file checks on the controller. The normal
        # station bootstrap calls take_commit, which can fetch even in a preview.
        log(f"PLAN {station}: controller checks complete. No payload sent, no station fetch or T2. "
            "Station preflight, build, file conflicts and promotion remain unverified.")
        return 0, logpath
    if suite:
        try:
            suite_release.check(repo, suite)
            suite_release.validate_plan(suite, commits)
        except (ImportError, KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
            log(f"REFUSED mARScom pair before dispatch: {exc}")
            return 2, logpath
    rc, _ = send_station(log, station, p, repo, ssh_host)
    if rc is None:
        return 1, logpath
    if rc != 0 or dry:
        log(f"fresh {station}: {'dry run done' if dry and rc == 0 else 'FAIL'}; T2 {'not run (dry run)' if dry else 'not run'}; exit {rc}")
        return rc, logpath
    # T2 on this station alone (Alex, 2026-11-30: "The T2 after --fresh on one station must check only that
    # station"), from here, with the run's addresses in this process's environment only
    t2dir = os.path.join(out_dir, f"{station}-{utc}-t2")
    rc = run_t2(log, env, t2dir, station, repo, t2, sets=sets)
    log(f"fresh {station}: {'PASS' if rc == 0 else 'FAIL'}; T2 on {station} exit {rc} ({os.path.join(t2dir, 'last.txt')}); "
        f"exit {rc}")
    return rc, logpath


def run_t2(log, env, t2dir, station=None, repo=REPO, t2=None, sets=None):
    """agent_walk.py t2 into t2dir: on station alone, or on both stations (None), then, with sets, T2's 5066 node
    address check from the bare files (s5066_t2). Its exit code: 1 when that check fails and agent_walk passed."""
    t2argv = t2 or [sys.executable, "-I", os.path.join(repo, "tools", "agent_walk.py"), "t2", "--summary-dir", t2dir]
    if station is not None:
        t2argv = t2argv + ["--station", station]
    r = subprocess.run(t2argv, capture_output=True, text=True, env=dict(os.environ, **env), stdin=subprocess.DEVNULL)
    for ln in (r.stdout + r.stderr).splitlines():
        log(f"[T2] {ln}")
    rc = r.returncode
    if sets is not None:
        fails = s5066_t2(sets, STATIONS if station is None else (station,))
        for ln in fails:
            log(f"[T2] {ln}")
        if not fails:
            log("[T2] PASS 5066 node addresses: one in each service that runs ARQ, and no two the same (bare files on saga)")
        elif rc == 0:
            rc = 1
    return rc


def both_t2(source, repo=REPO, t2=None, out_dir=None):
    """T2 on both stations, once both are fresh and before T3 (scripts/test-menu.sh choice 6): the addresses from the
    bare files, as each --fresh reads them. Changes nothing. (exit code, log path)."""
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_dir or os.path.join(repo, "local", "fresh")
    logpath = os.path.join(out_dir, f"both-{utc}.log")
    mask = Mask()
    log = Log(logpath, mask)
    try:
        log(f"T2 on both stations: addresses from {source if source != DEFAULT_BARE else 'the master on saga'}; "
            f"log {logpath}")
        sets = add_peer_files(read_bare(source))
        for st in STATIONS:
            for v, role in mask_pairs(sets, st):
                mask.add(v, role)
        env = t2_env(sets)
    except (Refused, OSError, ValueError) as ex:
        log(f"REFUSED {ex}")
        log("T2 on both stations: refused on saga; nothing was run; exit 2")
        return 2, logpath
    t2dir = os.path.join(out_dir, f"both-{utc}-t2")
    rc = run_t2(log, env, t2dir, None, repo, t2, sets=sets)
    log(f"T2 on both stations: {'PASS' if rc == 0 else 'FAIL'}; exit {rc} ({os.path.join(t2dir, 'last.txt')})")
    return rc, logpath


def t3_from_saga(source, summary_dir, repo=REPO, start=subprocess.Popen):
    """T3 on two installed stations, walked from here (agent_walk.py t3 --from-saga), with T2's values from the bare
    files. agent_walk masks what it prints. The limits of the round trip's unit hold here: T3_WALK_S for the walk, then
    SIGTERM, which agent_walk answers with RESTORE, T3_STOP_S for that, then SIGKILL. Its exit code; 1 when the walk
    reached its limit, whatever it answered to the stop; 3 when this run was stopped; 2 when the bare files give no
    values."""
    try:
        env = t2_env(add_peer_files(read_bare(source)))
    except (Refused, OSError, ValueError) as ex:
        print(f"REFUSED: T3: the bare files give no values: {ex}; nothing was run")
        return 2
    argv = [sys.executable, "-I", os.path.join(repo, "tools", "agent_walk.py"), "t3", "--from-saga",
            "--summary-dir", summary_dir]
    stopped, late = [], False
    previous = {s: signal.signal(s, lambda n, _f: stopped.append(n))
                for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    proc = None
    try:
        # a process group of its own, so that the kill takes the walk's children with it
        proc = start(argv, env=dict(os.environ, **env), stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + T3_WALK_S
        while proc.poll() is None and not stopped and not late:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                late = time.monotonic() >= deadline
        if proc.poll() is None:
            proc.terminate()  # the walk alone: RESTORE still needs what it started
            try:
                proc.wait(timeout=T3_STOP_S)
            except subprocess.TimeoutExpired:
                print(f"T3: the walk did not end within {T3_STOP_S:g} s of the stop: killed", flush=True)
    finally:
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        for s, handler in previous.items():
            signal.signal(s, handler)
    if late:
        print(f"T3 FAILED: the walk reached its limit of {T3_WALK_S:g} s", flush=True)
        return 1
    if stopped:
        print(f"T3 FAILED: stopped by signal {stopped[0]}", flush=True)
        return 3
    return proc.returncode if proc.returncode >= 0 else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fresh_station.py")
    ap.add_argument("action", choices=("run", "t2", "t3", "saga-main", "check-mode-results"))
    ap.add_argument("--ref", default="HEAD", help="saga-main: the commit to check (default HEAD)")
    ap.add_argument("--host", choices=STATIONS)
    ap.add_argument("--bare-from", default=DEFAULT_BARE)
    ap.add_argument("--ssh", help="the ssh host (default: the station's name)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--summary-dir", help="t3: where the walk writes its summary")
    ap.add_argument("--station-files", help="run, installed station: the directory with one folder per station")
    ap.add_argument("--screen", choices=("monitor", "none"), help="run, installed station: passed to install.sh")
    a = ap.parse_args(argv)
    if a.action == "t3":
        if a.host or a.ssh or a.dry_run or not a.summary_dir:
            ap.error("t3 walks both stations: --summary-dir, and no --host, --ssh or --dry-run")
        return t3_from_saga(a.bare_from, a.summary_dir)
    if a.action == "check-mode-results":
        try:
            check_mode_results(REPO)
        except Refused as exc:
            print(exc)
            return 2
        return 0
    if a.action == "saga-main":
        # the guard scripts/deploy_*.sh call before they change anything (#230); exit 2 when REF is not on saga main
        why = saga_main_refusal(REPO, a.ref)
        if why:
            print(f"REFUSED {why}; nothing was changed", file=sys.stderr)
            return 2
        return 0
    if a.action == "t2":
        if a.host or a.ssh or a.dry_run:
            ap.error("t2 checks both stations: no --host, --ssh or --dry-run")
        rc, _ = both_t2(a.bare_from)
        return rc
    if not a.host:
        ap.error("run needs --host")
    import station_read   # before anything is written, on saga or on the station
    installed = station_read.record_state(a.ssh or a.host)
    if installed is None:
        print(f"REFUSED: {a.ssh or a.host}: cannot be asked whether it was installed by scripts/install.sh; nothing "
              "was changed", file=sys.stderr)
        return 2
    if installed:  # never the old deploy payload: install.sh sets it up
        root = a.station_files or os.environ.get(INSTALL_FILES_ENV) or os.path.expanduser(DEFAULT_INSTALL_FILES)
        rc, _ = run_installed(a.host, root, a.bare_from, a.dry_run, a.screen, ssh_host=a.ssh)
        return rc
    if a.station_files or a.screen:
        print("REFUSED: --station-files and --screen are for a station installed by scripts/install.sh", file=sys.stderr)
        return 2
    rc, _ = run(a.host, a.bare_from, a.dry_run, ssh_host=a.ssh)
    return rc


if __name__ == "__main__":
    sys.exit(main())
