#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T0, the offline gate every merge passes (ROADMAP 2026-11-30 09:11Z, the MARS appliance test
protocol). Run it through tests/ci.sh; docs/ci.md says how to read what it writes.

Phases, in order, each under a hard time limit:
  python unittest   every tests/test_*.py except the walk tests, one process per file, in parallel
  gale-web build    apps/gale-web, vite build (vitest's offline check reads dist/)
  gale-web vitest   apps/gale-web, vitest run
  gale-web tsc -b   apps/gale-web, the type check
  walk tests        tests for tools/agent_walk.py, one file at a time (the end-to-end class binds
                    vite's port and drives a real Chromium)
  core table        the core's amateur fixture matches the shipped service table
  core build        phoenix_nest_mars at --core-ref, built in .t/core from its own git worktree
  core ctest        the core's suite, --core-runs times, each run reported on its own

Summary: .t/ci/last.json, .t/ci/last.txt (at most 40 lines) and .t/ci/prev.json (the run before).
Logs: .t/ci/runs/<run_id>/. Exit 0 only when every phase passes; 1 on a failure; 2 on bad usage.
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T = os.path.join(REPO, ".t")
CI = os.path.join(T, "ci")
WEB = os.path.join(REPO, "apps", "gale-web")
CORE_REPO = os.path.join(os.path.dirname(REPO), "station-core", "P")
CORE_SUB = "src/appliance-core"
DEFAULT_CORE_REF = "marscom-release"  # generated from the published Apps and Network pins
# The tests for tools/agent_walk.py: run in their own phase, not with the unittest files.
WALK_TESTS = ("test_agent_walk_mask.py", "test_agent_walk_run.py", "test_kiosk_walk.py")

# Hard limits, in seconds.
LIM_PY_FILE = 900
LIM_VITEST = 300
LIM_TSC = 300
LIM_WALK_FILE = 600
LIM_SETUP = 600
LIM_CORE_BUILD = 1200
LIM_CORE_RUN = 900
LIM_CORE_TEST = 300  # ctest --timeout, per test


def now():
    return time.monotonic()


def utc():
    return dt.datetime.now(dt.timezone.utc)


def one_line(s, n=200):
    s = str(s).replace(os.path.join(T, "core", "src", CORE_SUB) + "/", "core:").replace(REPO + "/", "")
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 3] + "..."


def rel(p):
    return os.path.relpath(p, REPO)


LIVE = set()  # process groups of the phases running now, killed when the gate is stopped


def stop(signum, _frame):
    for pg in list(LIVE):
        try:
            os.killpg(pg, signal.SIGKILL)
        except ProcessLookupError:
            pass
    sys.stderr.write(f"ci: stopped by signal {signum}; no summary written\n")
    os._exit(128 + signum)


def run(cmd, log, limit, cwd=None, env=None):
    """Run cmd with output to log, killing its whole process group at the limit.
    Returns (exit status or None on timeout, seconds)."""
    t0 = now()
    with open(log, "wb") as f:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        LIVE.add(p.pid)
        try:
            rc = p.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    p.wait(timeout=10)
                    break
                except subprocess.TimeoutExpired:
                    continue
            rc = None
            f.write(f"\nci: killed at the {limit} s limit\n".encode())
        finally:
            try:  # whatever the phase left running in its group goes with it
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            LIVE.discard(p.pid)
    return rc, round(now() - t0, 1)


def text(log):
    with open(log, "rb") as f:
        return f.read().decode("utf-8", "replace")


def last_line(txt):
    lines = [x for x in txt.splitlines() if x.strip()]
    return lines[-1] if lines else "(no output)"


# --- unittest ------------------------------------------------------------------------

UT_HEAD = re.compile(r"^(FAIL|ERROR|UNEXPECTED SUCCESS): (\S+) \(([^)]*)\)", re.M)
# A file whose last run took longer than this runs one process per TestCase class.
SPLIT_S = 60
# A class whose last run took longer than this runs one process per test method.
SPLIT_CLASS_S = 90


def exception_line(tb):
    """The exception that ended a traceback: its first line, and the first line after a
    "stderr:" in its message when there is one (the install tests' ok() puts it there)."""
    lines = tb.splitlines()
    frames = [i for i, x in enumerate(lines) if x.startswith("  File ")]
    i = frames[-1] + 1 if frames else 0
    while i < len(lines) and (lines[i].startswith(" ") or not lines[i].strip()):
        i += 1
    if i >= len(lines):
        return last_line(tb)
    out = lines[i]
    rest = lines[i + 1:]
    for k, x in enumerate(rest):
        if x.strip() == "stderr:" or x.startswith("stderr:"):
            after = [y for y in ([x[7:]] + rest[k + 1:]) if y.strip()]
            if after:
                out = f"{out.split(' : ')[0]} ... stderr: {after[0]}"
            break
    return out


def unittest_result(name, log, rc, secs, limit):
    """Counts and failures from one unittest process."""
    txt = text(log)
    r = {"file": name, "seconds": secs, "log": rel(log), "pass": 0, "fail": 0, "skip": 0, "failures": []}
    ran = re.findall(r"^Ran (\d+) tests? in", txt, re.M)
    tail = re.findall(r"^(OK|FAILED)(?: \(([^)]*)\))?\s*$", txt, re.M)
    if rc is None or not ran or not tail:
        why = f"timed out after {limit} s" if rc is None \
            else f"no unittest result (exit {rc}): {one_line(last_line(txt))}"
        r["fail"] = 1
        r["failures"].append({"test": name, "reason": why})
        return r
    n = int(ran[-1])
    counts = dict((k, int(v)) for k, v in re.findall(r"(\w+(?: \w+)?)=(\d+)", tail[-1][1] or ""))
    bad = counts.get("failures", 0) + counts.get("errors", 0) + counts.get("unexpected successes", 0)
    r["skip"] = counts.get("skipped", 0)
    r["fail"] = bad
    r["pass"] = n - bad - r["skip"]
    if tail[-1][0] == "FAILED" and bad == 0:
        r["fail"] = 1
    if rc != 0 and r["fail"] == 0:
        r["fail"] = 1
        r["failures"].append({"test": name, "reason": f"exit {rc} after {tail[-1][0]}"})
    # Each failure block: a ===== line, the head, a ----- line, then the traceback.
    for b in re.split(r"^={50,}\n", txt, flags=re.M):
        m = UT_HEAD.match(b)
        if not m:
            continue
        body = re.split(r"^-{50,}\n", b, maxsplit=1, flags=re.M)
        tb = body[1] if len(body) > 1 else b
        tb = re.split(r"^(?:-{50,}|Ran \d+ tests?)", tb, maxsplit=1, flags=re.M)[0]
        reason = exception_line(tb) if m.group(1) != "UNEXPECTED SUCCESS" else "unexpected success"
        test = m.group(3)
        if "." not in test or test.startswith("unittest."):
            test = f"{name}: {m.group(2)}"
        r["failures"].append({"test": test, "reason": one_line(reason)})
    if r["fail"] and not r["failures"]:
        r["failures"].append({"test": name, "reason": one_line(last_line(txt))})
    return r


LIST_TESTS = """
import sys, unittest
def walk(s):
    for t in s:
        if isinstance(t, unittest.TestSuite):
            yield from walk(t)
        else:
            yield t
for t in walk(unittest.defaultTestLoader.discover(sys.argv[1], pattern=sys.argv[2])):
    print(type(t).__module__ + "." + type(t).__qualname__ + " " + getattr(t, "_testMethodName", "?"))
"""


def tests_of(f, env):
    """{module.Class: [method, ...]} for one file, or {} to run the file whole (it fails to load,
    or holds one class)."""
    r = subprocess.run([sys.executable, "-I", "-c", LIST_TESTS, os.path.join(REPO, "tests"), f], cwd=REPO,
                       env=env, capture_output=True, text=True, timeout=120)
    out = {}
    for line in r.stdout.splitlines():
        c, _, m = line.partition(" ")
        out.setdefault(c, []).append(m)
    if r.returncode or any(c.startswith("unittest.") for c in out):
        return {}
    return out


def state_dir():
    """Kept between runs, and shared by every worktree of this repo: the git common dir's ci/."""
    r = git("-C", REPO, "rev-parse", "--path-format=absolute", "--git-common-dir")
    d = os.path.join(r.stdout.strip(), "ci") if r.returncode == 0 and r.stdout.strip() else CI
    os.makedirs(d, exist_ok=True)
    return d


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    with open(path + f".{os.getpid()}", "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
    os.replace(path + f".{os.getpid()}", path)


def unittest_files(files, logdir, limit, jobs, env):
    """Run each file as its own unittest process, in parallel, longest first by the last run's
    times. A file slower than SPLIT_S last time (or over 2500 lines, first time) runs one process
    per TestCase class, and a class slower than SPLIT_CLASS_S one process per test method. The
    counts add up to the file's."""
    os.makedirs(logdir, exist_ok=True)
    dpath = os.path.join(state_dir(), "durations.json")
    times = load_json(dpath, {})
    units = []  # (file, -k pattern or None, label or None)
    for f in files:
        known = times.get(f)
        if known is None:
            with open(os.path.join(REPO, "tests", f), "rb") as fh:
                big = fh.read().count(b"\n") > 2500
        else:
            big = known > SPLIT_S
        found = tests_of(f, env) if big else {}
        if not found:
            units.append((f, None, None))
            continue
        for c, methods in found.items():
            cn = c.split(".")[-1]
            ct = times.get(f"{f}::{cn}", times.get(f, 0) if len(found) == 1 else 0)
            if ct > SPLIT_CLASS_S and len(methods) > 1:
                units += [(f, f"*{c}.{m}", f"{cn}.{m}") for m in methods]
            else:
                units.append((f, f"{c}.*", cn))
    key = lambda u: f"{u[0]}::{u[2]}" if u[2] else u[0]
    order = sorted(units, key=lambda u: -times.get(key(u), times.get(f"{u[0]}::{(u[2] or '').split('.')[0]}",
                                                                     times.get(u[0], 1e9))))

    def one(u):
        f, pat, label = u
        stem = f[:-3] + (f".{label}" if label else "")
        log = os.path.join(logdir, stem + ".log")
        cmd = [sys.executable, "-I", "-m", "unittest", "discover", "-s", os.path.join(REPO, "tests"), "-p", f]
        if pat:
            cmd += ["-k", pat]
        rc, secs = run(cmd, log, limit, cwd=REPO, env=env)
        r = unittest_result(stem if label else f, log, rc, secs, limit)
        r["unit"] = key(u)
        r["file"] = f
        return r

    with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
        parts = list(ex.map(one, order))
    times = load_json(dpath, {})
    file_s, class_s = {}, {}
    for r in parts:
        times[r["unit"]] = r["seconds"]
        file_s[r["file"]] = file_s.get(r["file"], 0) + r["seconds"]
        if r["unit"].count(".") >= 2:  # file.py::Class.method
            ck = r["unit"].rsplit(".", 1)[0]
            class_s[ck] = class_s.get(ck, 0) + r["seconds"]
    times.update({k: round(v, 1) for k, v in file_s.items()})
    times.update({k: round(v, 1) for k, v in class_s.items()})
    save_json(dpath, times)
    by = {}
    for r in parts:
        m = by.setdefault(r["file"], {"file": r["file"], "seconds": 0, "log": r["log"], "pass": 0, "fail": 0,
                                      "skip": 0, "failures": [], "processes": 0})
        m["processes"] += 1
        m["seconds"] = round(m["seconds"] + r["seconds"], 1)
        for k in ("pass", "fail", "skip"):
            m[k] += r[k]
        m["failures"] += [dict(x, log=r["log"]) for x in r["failures"]]
        if m["processes"] > 1:
            m["log"] = rel(os.path.join(logdir, r["file"][:-3] + ".*.log"))
    return [by[f] for f in sorted(by)]


def phase_from_files(name, results, secs, logdir):
    p = {"phase": name, "pass": 0, "fail": 0, "skip": 0, "seconds": secs, "log": rel(logdir), "failures": [],
         "files": len(results)}
    for r in results:
        for k in ("pass", "fail", "skip"):
            p[k] += r[k]
        for x in r["failures"]:
            p["failures"].append({"test": x["test"], "reason": x["reason"], "log": x.get("log", r["log"])})
    # CPU-side seconds per file (a split file's processes added up), the three largest.
    p["slowest"] = [[r["file"], r["seconds"]] for r in sorted(results, key=lambda r: -r["seconds"])[:3]]
    return p


# --- gale-web ------------------------------------------------------------------------

def vite_build_phase(logdir, env):
    """vite build into dist/: vitest's offline check reads the built dist/ (scripts/check-offline.test.mjs)."""
    log = os.path.join(logdir, "vite-build.log")
    rc, secs = run([os.path.join(WEB, "node_modules", ".bin", "vite"), "build"], log, LIM_VITEST, cwd=WEB, env=env)
    p = {"phase": "gale-web vite build", "pass": 0, "fail": 0, "skip": 0, "seconds": secs, "log": rel(log),
         "failures": []}
    if rc == 0:
        p["pass"] = 1
    else:
        txt = text(log)
        errs = re.findall(r"^.*(?:error|Error).*$", txt, re.M)
        why = f"timed out after {LIM_VITEST} s" if rc is None else one_line(errs[0] if errs else last_line(txt))
        p["fail"] = 1
        p["failures"].append({"test": "vite build", "reason": why, "log": rel(log)})
    return p


def vitest_phase(logdir, env):
    log = os.path.join(logdir, "vitest.log")
    js = os.path.join(logdir, "vitest.json")
    cmd = [os.path.join(WEB, "node_modules", ".bin", "vitest"), "run", "--reporter=default", "--reporter=json",
           f"--outputFile.json={js}"]
    rc, secs = run(cmd, log, LIM_VITEST, cwd=WEB, env=env)
    p = {"phase": "gale-web vitest", "pass": 0, "fail": 0, "skip": 0, "seconds": secs, "log": rel(log),
         "failures": []}
    try:
        with open(js) as f:
            j = json.load(f)
    except (OSError, ValueError):
        j = None
    if j is None:
        p["fail"] = 1
        why = f"timed out after {LIM_VITEST} s" if rc is None else f"no result (exit {rc}): {one_line(last_line(text(log)))}"
        p["failures"].append({"test": "vitest", "reason": why, "log": rel(log)})
        return p
    p["pass"] = j.get("numPassedTests", 0)
    p["fail"] = j.get("numFailedTests", 0)
    p["skip"] = j.get("numPendingTests", 0) + j.get("numTodoTests", 0)
    for tr in j.get("testResults", []):
        f = os.path.relpath(tr.get("name", ""), WEB)
        for a in tr.get("assertionResults", []):
            if a.get("status") == "failed":
                msg = (a.get("failureMessages") or ["failed"])[0].splitlines()[0]
                p["failures"].append({"test": f"{f} > {a.get('fullName')}", "reason": one_line(msg), "log": rel(log)})
        if tr.get("status") == "failed" and not tr.get("assertionResults"):
            p["fail"] += 1
            p["failures"].append({"test": f, "reason": one_line(tr.get("message") or "suite failed"), "log": rel(log)})
    if (rc != 0 or not j.get("success", False)) and p["fail"] == 0:
        p["fail"] = 1
        p["failures"].append({"test": "vitest", "reason": f"exit {rc}: {one_line(last_line(text(log)))}",
                              "log": rel(log)})
    return p


def tsc_phase(logdir, env):
    log = os.path.join(logdir, "tsc.log")
    rc, secs = run([os.path.join(WEB, "node_modules", ".bin", "tsc"), "-b", "--pretty", "false"], log, LIM_TSC,
                   cwd=WEB, env=env)
    p = {"phase": "gale-web tsc -b", "pass": 0, "fail": 0, "skip": 0, "seconds": secs, "log": rel(log),
         "failures": []}
    errs = re.findall(r"^(.*?)\(\d+,\d+\): error (TS\d+: .*)$", text(log), re.M)
    if rc == 0 and not errs:
        p["pass"] = 1
        return p
    p["fail"] = max(1, len(errs))
    if errs:
        for f, e in errs[:10]:
            p["failures"].append({"test": f, "reason": one_line(e), "log": rel(log)})
    else:
        why = f"timed out after {LIM_TSC} s" if rc is None else f"exit {rc}: {one_line(last_line(text(log)))}"
        p["failures"].append({"test": "tsc -b", "reason": why, "log": rel(log)})
    return p


def web_setup(logdir, env, notes):
    """node_modules from package-lock.json (npm ci, when the lock changed), and a Chromium for the
    walk's end-to-end class under .t/pw unless WALK_CHROME names one."""
    lock = os.path.join(WEB, "package-lock.json")
    stamp = os.path.join(WEB, "node_modules", ".ci-lock")
    want = open(lock, "rb").read()
    have = open(stamp, "rb").read() if os.path.exists(stamp) else None
    if want != have:
        log = os.path.join(logdir, "npm-ci.log")
        rc, secs = run(["npm", "ci", "--no-audit", "--no-fund"], log, LIM_SETUP, cwd=WEB, env=env)
        if rc != 0:
            return f"npm ci failed (exit {rc}), {rel(log)}"
        with open(stamp, "wb") as f:
            f.write(want)
        notes.append(f"npm ci ran ({secs} s)")
    if env.get("WALK_CHROME"):
        return None
    pw = os.path.join(T, "pw")
    found = sorted(glob.glob(os.path.join(pw, "chromium-*", "chrome-linux64", "chrome")))
    if not found and not env.get("CI_NO_BROWSER"):
        log = os.path.join(logdir, "playwright-install.log")
        e = dict(env, PLAYWRIGHT_BROWSERS_PATH=pw)
        rc, secs = run([os.path.join(WEB, "node_modules", ".bin", "playwright"), "install", "chromium"], log,
                       LIM_SETUP, cwd=WEB, env=e)
        found = sorted(glob.glob(os.path.join(pw, "chromium-*", "chrome-linux64", "chrome")))
        notes.append(f"Chromium installed under .t/pw ({secs} s)" if found else
                     f"Chromium install failed (exit {rc}): the walk's end-to-end class skips")
    if found:
        env["WALK_CHROME"] = found[-1]
        env.setdefault("WALK_NO_SANDBOX", "1")
    else:
        notes.append("no browser: the walk's end-to-end class skips")
    return None


# --- the core ------------------------------------------------------------------------

def git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)


def core_commit(ref, logdir):
    """(the commit ref names, None) or (None, why not). A ref of the form remote/branch is fetched from
    that remote first; a failed fetch is a why: never a core that may be stale."""
    remotes = git("-C", CORE_REPO, "remote").stdout.split()
    head = ref.split("/", 1)[0]
    if "/" in ref and head in remotes:
        flog = os.path.join(logdir, "core-fetch.log")
        rc, _ = run(["git", "-C", CORE_REPO, "fetch", "--quiet", head, ref.split("/", 1)[1]], flog, 120)
        if rc != 0:
            why = "timed out after 120 s" if rc is None else f"exit {rc}: {one_line(last_line(text(flog)))}"
            return None, f"fetch of {ref} failed ({why}); not testing a core that may be stale"
    r = git("-C", CORE_REPO, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if r.returncode:
        return None, f"core ref {ref} not found in {CORE_REPO}"
    return r.stdout.strip(), None


def core_checkout(ref, logdir, src=None):
    """A detached worktree of phoenix_nest_mars at ref, under .t/core/src (or src). Never the shared
    checkout. A ref of the form remote/branch is fetched from that remote first, so the gate tests what
    the remote holds now. A failed fetch fails the core with its reason: the gate never tests a core
    that may be stale. tools/t1_inputs.py checks out T1's core with it, into its own src."""
    note = None
    sha, bad = core_commit(ref, logdir)
    if bad:
        return sha, bad, note
    src = src or os.path.join(T, "core", "src")
    log = os.path.join(logdir, "core-checkout.log")
    if not os.path.exists(os.path.join(src, ".git")):
        os.makedirs(os.path.dirname(src), exist_ok=True)
        rc, _ = run(["git", "-C", CORE_REPO, "worktree", "add", "--detach", src, sha], log, 300)
    else:
        rc, _ = run(["git", "-C", src, "checkout", "--detach", "--quiet", sha], log, 300)
    if rc != 0:
        return sha, f"core worktree at {sha[:7]} failed, {rel(log)}", note
    head = git("-C", src, "rev-parse", "HEAD").stdout.strip()
    if head != sha:
        return sha, f"core worktree is at {head[:7]}, wanted {sha[:7]}", note
    return sha, None, note


def core_table_check(logdir, src):
    """Compare the core's public amateur fixture with the shipped table."""
    shipped = os.path.join(REPO, "plans", "services", "amateur.json")
    fixture = os.path.join(src, CORE_SUB, "tests", "fixtures", "services", "amateur.json")
    log = os.path.join(logdir, "core-amateur-table.log")
    rc, seconds = run(["cmp", "-s", shipped, fixture], log, 10)
    why = {1: "the core amateur fixture differs from plans/services/amateur.json"}.get(
        rc, "could not compare the shipped amateur table and core fixture")
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"{shipped}\n{fixture}\n" + ("tables match" if rc == 0 else why) + "\n")
    return {"phase": "core table parity", "pass": int(rc == 0), "fail": int(rc != 0), "skip": 0,
            "seconds": seconds, "log": rel(log), "failures": [] if rc == 0 else [
                {"test": "amateur fixture", "reason": why, "log": rel(log)}]}


def core_build(logdir, jobs, env, src=None, build=None, target=None):
    """cmake and build of the core at .t/core/src (or the checkout src) into .t/core/build (or build);
    every target, or target alone. Returns (the phase, the build directory)."""
    src = os.path.join(src or os.path.join(T, "core", "src"), CORE_SUB)
    build = build or os.path.join(T, "core", "build")
    log = os.path.join(logdir, "core-build.log")
    t0 = now()
    p = {"phase": "core build", "pass": 0, "fail": 0, "skip": 0, "seconds": 0, "log": rel(log), "failures": []}
    rc, _ = run(["cmake", "-S", src, "-B", build, "-DCMAKE_BUILD_TYPE=Release"], log, 300, env=env)
    if rc == 0:
        log2 = os.path.join(logdir, "core-build-make.log")
        rc, _ = run(["cmake", "--build", build, f"-j{jobs}"] + (["--target", target] if target else []), log2,
                    LIM_CORE_BUILD, env=env)
        with open(log, "ab") as f, open(log2, "rb") as g:
            f.write(g.read())
        os.remove(log2)
    p["seconds"] = round(now() - t0, 1)
    if rc == 0:
        p["pass"] = 1
    else:
        txt = text(log)
        errs = re.findall(r"^.*(?:error:|Error:|Could NOT find|CMake Error).*$", txt, re.M)
        why = f"timed out after {LIM_CORE_BUILD} s" if rc is None else one_line(errs[0] if errs else last_line(txt))
        p["fail"] = 1
        p["failures"].append({"test": "build", "reason": why, "log": rel(log)})
    return p, build


def core_ctest(build, k, n, logdir, jobs, env):
    log = os.path.join(logdir, f"core-ctest-{k}.log")
    xml = os.path.join(logdir, f"core-ctest-{k}.xml")
    rc, secs = run(["ctest", "--test-dir", build, f"-j{jobs}", "--timeout", str(LIM_CORE_TEST),
                    "--output-on-failure", "--output-junit", xml], log, LIM_CORE_RUN, env=env)
    p = {"phase": f"core ctest run {k}/{n}", "pass": 0, "fail": 0, "skip": 0, "seconds": secs, "log": rel(log),
         "failures": []}
    try:
        root = ET.parse(xml).getroot()
        cases = root.iter("testcase")
    except (OSError, ET.ParseError):
        root, cases = None, []
    for c in cases:
        st = c.get("status", "")
        if c.find("skipped") is not None or st in ("notrun", "disabled"):
            p["skip"] += 1
        elif c.find("failure") is not None or c.find("error") is not None or st == "fail":
            p["fail"] += 1
            out = c.findtext("system-out") or ""
            fails = [x for x in out.splitlines() if re.search(r"\bFAIL|fail(ed)?:|Timeout|timed out", x)]
            reason = fails[0] if fails else last_line(out)
            fe = c.find("failure")
            if fe is not None and fe.get("message") and not fails:
                reason = f"{fe.get('message')}: {reason}"
            p["failures"].append({"test": c.get("name"), "reason": one_line(reason), "log": rel(log)})
        else:
            p["pass"] += 1
    if root is None:
        p["fail"] = max(p["fail"], 1)
        why = f"timed out after {LIM_CORE_RUN} s" if rc is None else f"no ctest result (exit {rc}): {one_line(last_line(text(log)))}"
        p["failures"].append({"test": "ctest", "reason": why, "log": rel(log)})
    elif rc != 0 and p["fail"] == 0:
        p["fail"] = 1
        p["failures"].append({"test": "ctest", "reason": f"exit {rc}: {one_line(last_line(text(log)))}",
                              "log": rel(log)})
    if p["pass"] + p["fail"] + p["skip"] == 0:
        p["fail"] = 1
        p["failures"].append({"test": "ctest", "reason": "no tests ran", "log": rel(log)})
    return p


# --- the summary ---------------------------------------------------------------------

def txt_summary(s):
    L = []
    t = s["timings"]
    L.append(f"T0 tests/ci.sh  run {s['run_id']}  result {s['result'].upper()}  {t['total_s']:.0f} s")
    v = s["versions"]
    L.append(f"greybeard-ale {v['greybeard_ale'][:9]}{' +dirty' if v.get('greybeard_ale_dirty') else ''}"
             f" ({v.get('greybeard_ale_branch') or 'detached'})   "
             f"core {(v.get('core') or 'none')[:9]} ({v.get('core_ref')}), runs {s['core_runs']}")
    ff = s.get("first_failure")
    if ff:
        L.append(f"first failure: {ff['suite']} | {ff['test']}")
        L.append(f"  {ff['reason']}")
    L.append(f"{'phase':<24}{'pass':>6}{'fail':>6}{'skip':>6}{'s':>8}")
    for p in s["phases"]:
        L.append(f"{p['phase']:<24}{p['pass']:>6}{p['fail']:>6}{p['skip']:>6}{p['seconds']:>8.0f}")
    for n in s.get("notes", []):
        L.append(f"note: {n}")
    # Failures, grouped: one line per class (or file) and reason, with how many more share them.
    fails = []
    for p in s["phases"]:
        groups = {}
        for f in p["failures"]:
            t = f["test"]
            cls = t.rsplit(".", 1)[0] if t.count(".") >= 2 and " " not in t else t
            why = re.sub(r"\S*\.(?:tmp|incoming)\S*|\d+", "#", f["reason"])[:80]
            groups.setdefault((cls, why), []).append(f)
        fails += [(p["phase"], g[0], len(g)) for g in groups.values()]
    room = 40 - len(L) - 2
    if fails:
        L.append("failures:")
        show = fails if len(fails) <= room - 1 else fails[: max(room - 2, 0)]
        for ph, f, n in show:
            more = f" (+{n - 1} like it)" if n > 1 else ""
            L.append(f"  {ph} | {f['test']}{more}: {f['reason']}"[:240])
        if len(show) < len(fails):
            L.append(f"  ... {len(fails) - len(show)} more groups in last.json")
    L.append(f"logs: {s['logs']['dir']}/")
    return "\n".join(L[:40]) + "\n"


def write_summary(s):
    last = os.path.join(CI, "last.json")
    if os.path.exists(last):
        os.replace(last, os.path.join(CI, "prev.json"))
    with open(last + ".new", "w") as f:
        json.dump(s, f, indent=1)
        f.write("\n")
    os.replace(last + ".new", last)
    with open(os.path.join(CI, "last.txt"), "w") as f:
        f.write(txt_summary(s))


def main():
    ap = argparse.ArgumentParser(prog="tests/ci.sh", description=__doc__.split("\n\n")[0])
    ap.add_argument("--core-ref", default=DEFAULT_CORE_REF,
                    help=f"phoenix_nest_mars ref to build and test (default {DEFAULT_CORE_REF})")
    ap.add_argument("--core-runs", type=int, default=None,
                    help="core suite runs (default 1, or 3 when the core commit is not the last green one)")
    ap.add_argument("--jobs", type=int, default=2 * max(1, os.cpu_count() or 1),
                    help="unittest processes at once (default: twice the core count; most of them wait)")
    a = ap.parse_args()
    if a.core_runs is not None and a.core_runs < 1:
        ap.error("--core-runs must be 1 or more")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    t_start = now()
    started = utc()
    run_id = started.strftime("%Y%m%dT%H%M%SZ")
    logdir = os.path.join(CI, "runs", run_id)
    os.makedirs(logdir, exist_ok=True)
    # TMPDIR is short and holds no digits of its own: the tests make Unix sockets under it (a
    # socket path is at most 107 bytes), and their masking checks fail on a run of 6 digits in
    # output that names a path. Emptied before and after the run.
    tmp = os.path.join(T, "ct")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    env = dict(os.environ, TMPDIR=tmp, CI="1")
    env.pop("PYTHONPATH", None)
    notes = []
    phases = []
    if len(tmp) > 64 or re.search(r"\d{6,}", tmp):
        notes.append(f"TMPDIR {tmp} is long or holds 6 digits: socket and masking tests may fail for it")

    def stamp(msg):
        print(f"ci: {msg}", file=sys.stderr, flush=True)

    versions = {
        "greybeard_ale": git("-C", REPO, "rev-parse", "HEAD").stdout.strip(),
        "greybeard_ale_branch": git("-C", REPO, "branch", "--show-current").stdout.strip() or None,
        "greybeard_ale_dirty": bool(git("-C", REPO, "status", "--porcelain", "--untracked-files=no").stdout.strip()),
        "core_ref": a.core_ref,
        "core": None,
    }

    # 1. Python unittest, every file but the walk tests.
    files = sorted(os.path.basename(f) for f in glob.glob(os.path.join(REPO, "tests", "test_*.py")))
    py = [f for f in files if f not in WALK_TESTS]
    stamp(f"python unittest: {len(py)} files, {a.jobs} at a time")
    t0 = now()
    res = unittest_files(py, os.path.join(logdir, "py"), LIM_PY_FILE, a.jobs, env)
    phases.append(phase_from_files("python unittest", res, round(now() - t0, 1), os.path.join(logdir, "py")))

    # 2. gale-web.
    stamp("gale-web setup, vitest, tsc -b")
    t0 = now()
    bad = web_setup(logdir, env, notes)
    setup_s = round(now() - t0, 1)
    if bad:
        for name in ("gale-web vite build", "gale-web vitest", "gale-web tsc -b"):
            phases.append({"phase": name, "pass": 0, "fail": 1, "skip": 0, "seconds": 0, "log": rel(logdir),
                           "failures": [{"test": "setup", "reason": bad, "log": rel(logdir)}]})
    else:
        phases.append(vite_build_phase(logdir, env))
        phases.append(vitest_phase(logdir, env))
        phases.append(tsc_phase(logdir, env))

    # 3. The walk tests, one file at a time.
    stamp("walk tests")
    t0 = now()
    res = unittest_files([f for f in WALK_TESTS if f in files], os.path.join(logdir, "walk"), LIM_WALK_FILE, 1, env)
    phases.append(phase_from_files("walk tests", res, round(now() - t0, 1), os.path.join(logdir, "walk")))

    # 4. The core.
    stamp(f"core at {a.core_ref}")
    green_file = os.path.join(state_dir(), "core-green")
    green = open(green_file).read().strip() if os.path.exists(green_file) else None
    sha, bad, note = core_checkout(a.core_ref, logdir)
    if note:
        notes.append(note)
    versions["core"] = sha
    runs = a.core_runs if a.core_runs is not None else (1 if sha and sha == green else 3)
    if a.core_runs is None and runs == 3:
        notes.append(f"core {(sha or '?')[:9]} is not the last green core ({(green or 'none')[:9]}): 3 runs")
    if bad:
        phases.append({"phase": "core build", "pass": 0, "fail": 1, "skip": 0, "seconds": 0, "log": rel(logdir),
                       "failures": [{"test": "fetch" if bad.startswith("fetch") else "checkout",
                                     "reason": bad, "log": rel(logdir)}]})
    else:
        parity = core_table_check(logdir, os.path.join(T, "core", "src"))
        phases.append(parity)
        if parity["pass"]:
            bp, build = core_build(logdir, max(1, os.cpu_count() or 1), env)
            phases.append(bp)
        if parity["pass"] and bp["fail"] == 0:
            ctest_jobs = min(os.cpu_count() or 1, 4)
            for k in range(1, runs + 1):
                stamp(f"core ctest run {k}/{runs}")
                phases.append(core_ctest(build, k, runs, logdir, ctest_jobs, env))
            if all(p["fail"] == 0 for p in phases if p["phase"].startswith("core ctest")):
                with open(green_file, "w") as f:
                    f.write(sha + "\n")

    shutil.rmtree(tmp, ignore_errors=True)
    result = "pass" if all(p["fail"] == 0 for p in phases) else "fail"
    first = None
    for p in phases:
        if p["fail"]:
            f = p["failures"][0] if p["failures"] else {"test": "?", "reason": "failed", "log": p["log"]}
            first = {"suite": p["phase"], "test": f["test"], "reason": f["reason"], "log": f.get("log")}
            break
    total = round(now() - t_start, 1)
    s = {
        "run_id": run_id,
        "tier": "T0",
        "result": result,
        "first_failure": first,
        "versions": versions,
        "core_runs": runs,
        "phases": phases,
        "timings": {
            "started": started.isoformat(timespec="seconds"),
            "ended": utc().isoformat(timespec="seconds"),
            "total_s": total,
            "web_setup_s": setup_s,
            "by_phase_s": {p["phase"]: p["seconds"] for p in phases},
        },
        "notes": notes,
        "logs": {
            "dir": rel(logdir),
            "by_phase": {p["phase"]: p["log"] for p in phases},
        },
    }
    write_summary(s)
    sys.stdout.write(txt_summary(s))
    return 0 if result == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
