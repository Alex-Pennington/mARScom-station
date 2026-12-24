#!/usr/bin/env python3
"""One entry point for every test target (docs/harness.md). The targets and what each needs are in
tools/harness_targets.json; nothing here names a test.

    harness.py check-path-map              find tracked paths missing from the map
    harness.py list                        every target, component and system
    harness.py plan NAME... [--chain] [--stations] [--remote]
    harness.py plan [--remote] [--stations] (--base REF [--head REF] | --paths FILE...)
    harness.py preflight NAME... [--chain] [--stations] [--slot gate|worker|choice6] [--remote]
    harness.py run NAME... [--unit-workers N] [--no-reuse] [--no-table] [--chain] [--stations] [--slot gate|worker|choice6] [--remote]
    harness.py select (--base REF [--head REF] | --paths FILE...) [--stations]
    harness.py gate [--unit-workers N] [--no-reuse] (--base REF [--head REF] | --paths FILE...) [--stations] [--slot gate|worker|choice6] [--remote]

A NAME is a target (t0:build, unit:ale, t1:pair, st:ale, t0, t1), a component (ale, modem, ...) or a system
(roundtrip, ale-to-5066, choice6, daily). Run alone, a name runs just its own targets; --chain runs what
each one needs first, in order (st:ale --chain: scan cleanup, both fresh, T2, front end, then the ALE leg).
Station targets (st:...) run on Gangleri and Har through scripts/test-menu.sh steps, so they run only with
--stations: without it a component or system runs the rest and names them, and naming one is refused.

Each target ends PASS, FAIL, HARNESS (the harness broke, not the product), REFUSED (could not start: inputs
missing, a station busy) or NOT RUN (a target it needs did not pass, or the run stopped). Bench HARNESS targets
run once more. Independent targets continue. Exit: 1 when any target failed, else 5 when any ended
HARNESS, else 2 when any was refused or not run, else 0. The exit code is the only gate.

With --remote, T0, units and T1 run on a fresh host except for station tables, which run locally alongside it.
Both parts must pass for t1 to pass. One test slot (tools/test_slot.py) is held for
the local run when any local bench target needs it. Station targets never take the test slot: scripts/test-menu.sh steps holds the
station lock for them. The summary is local/test-results/harness/last.json and last.txt.

select maps each changed path to the targets that test it (a target's paths in the manifest, and the files it
runs). A run_everything match runs t0, t1 and all unit targets. Unmapped paths add t0 and t1.
Both include choice6 with --stations.
"""
from concurrent.futures import ThreadPoolExecutor
import ast
from collections import deque
import contextlib
import hashlib
import fnmatch
import itertools
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)
sys.path.insert(0, TOOLS)
from harness_paths import MANIFEST, glob_re, load, run_files, target_paths  # noqa: E402,F401
import harness_preflight as preflight  # noqa: E402
import station_read  # noqa: E402
import test_slot  # noqa: E402

FIRST_SEND_NOTE = ("first-send-live is never an unattended queue step. Reboot needs a person at the host "
                   "to enter the disk passphrase on encrypted stations.")
SUMMARY_DIR = os.path.join(REPO, 'local', 'test-results', 'harness')
T0_ONLY_SUMMARY = os.path.join(REPO, 'local', 'test-results', 'T0-only', 'last.json')
PASS, FAIL, HARNESS, REFUSED, NOT_RUN = 'PASS', 'FAIL', 'HARNESS', 'REFUSED', 'NOT RUN'
UNIT_TIMEOUT = 900
UNIT_WORKERS = 3


from load_guard import UsageError, unit_workers, load_limit, LoadGuard, guarded_build  # noqa: E402,F401 (shared with T0)


def local_scratch(env):
    job = env.get('CLAUDE_JOB_DIR')
    path = (Path(job) if job else Path(REPO) / '.t') / 'tmp'
    try:
        path = path.resolve()
        if any(path.is_relative_to(root) for root in ('/tmp', '/var/tmp', '/dev/shm')):
            raise preflight.Refusal('harness', f'unsafe TMPDIR {path}', 'use worktree or job scratch')
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not os.access(path, os.W_OK | os.X_OK):
            raise PermissionError(f'{path} is not writable')
    except (OSError, RuntimeError) as exc:
        raise preflight.Refusal('harness', f'cannot prepare TMPDIR: {exc}', 'check scratch permissions') from exc
    return str(path)


def names(m):
    return list(m['by_id']) + list(m['components']) + list(m['systems'])


def leaves_of(m, name):
    if name in m['by_id']:
        return [name]
    if name in m['components']:
        return list(m['components'][name])
    if name in m['systems']:
        out = []
        for n in m['systems'][name]:
            out += [x for x in leaves_of(m, n) if x not in out]
        return out
    raise UsageError(f'no target, component or system {name}: harness.py list names them')


def expand(m, wanted, chain=False):
    """The targets wanted names, in order; with chain, each one's needs first (depth first, each once)."""
    out = []

    def visit(tid, path=()):
        if tid in path:
            raise UsageError(f'needs loop: {" -> ".join(path + (tid,))}')
        if chain:
            for n in m['by_id'][tid]['needs']:
                visit(n, path + (tid,))
        if tid not in out:
            out.append(tid)
    for name in wanted:
        for tid in leaves_of(m, name):
            visit(tid)
    return out


def is_station(m, tid):
    return m['by_id'][tid]['kind'] == 'station'


# --- path map ---------------------------------------------------------------------------------------------------

def select(m, changed, stations=False):
    """Return targets and unmapped paths. run_everything selects t0, t1 and every unit.
    Whole tiers cover their parts. A broad check alone leaves a path unmapped."""
    pats = {tid: [glob_re(p) for p in target_paths(t)] for tid, t in m['by_id'].items()}
    quiet = [glob_re(p) for p in m.get('no_tests', [])]
    every_paths = [glob_re(p) for p in m.get('run_everything', [])]
    picked, unmapped, intentional = set(), [], False
    for path in changed:
        hit = {tid for tid, ps in pats.items() if any(p.match(path) for p in ps)}
        picked |= hit
        if any(p.match(path) for p in every_paths):
            intentional = True
            continue
        mapped = any(not m['by_id'][t].get('broad') for t in hit)
        if not mapped and not any(q.match(path) for q in quiet):
            unmapped.append(path)
    if unmapped or intentional:
        # Keep units together for the parallel runner. Whole tiers cover all t0/t1 parts.
        every = [tid for tid, t in m['by_id'].items() if t['kind'] == 'local' and tid in picked]
        every.append('t0')
        every.extend(tid for tid, t in m['by_id'].items() if t['kind'] == 'unit' and (intentional or tid in picked))
        every.append('t1')
        if stations:
            every.extend(leaves_of(m, 'choice6'))
            every.extend(tid for tid in m['by_id'] if tid in picked and is_station(m, tid) and tid not in every)
        return every, unmapped
    if 't1' in picked:
        picked = {tid for tid in picked if m['by_id'][tid]['kind'] != 't1'}
    return sorted(picked, key=m['order'].get), []


def walk_t1_nodes(tree):
    """Follow references from run_t1, leaving out T0's command tables and the station walks."""
    definitions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    for n in tree.body:
        if isinstance(n, ast.Assign):
            definitions.update({t.id: n for t in n.targets if isinstance(t, ast.Name)})
    pending = ['run_t1']
    while pending:
        node = definitions.pop(pending.pop(), None)
        if node:
            for child in ast.walk(node):
                yield child
                if isinstance(child, ast.Name) and child.id in definitions:
                    pending.append(child.id)


def t1_nodes(path, tree, launched):
    """Scan stand code and test programs in full. Imported test fixtures only run their top level."""
    if path.startswith('tests/rt_') or path == 'tools/t1_inputs.py' or (launched and path.startswith('tests/')):
        yield from ast.walk(tree)
        return
    for stmt in tree.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.ClassDef)):
            for node in ast.walk(stmt):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    yield node
    if path == 'tools/agent_walk.py':
        yield from walk_t1_nodes(tree)
    elif path.startswith('tools/'):
        # Controller helpers start sibling programs with os.path.join(HERE, ...).
        for call in ast.walk(tree):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == 'join'
                    and call.args and isinstance(call.args[0], ast.Name) and call.args[0].id in ('HERE', 'TOOLS', 'REPO')):
                yield from call.args[1:]


def t1_sources(tracked):
    """Trace T1's local imports and argv literals without executing any of the programs."""
    modules = {p[:-3].replace('/', '.'): p for p in tracked if p.endswith('.py')}
    modules.update({Path(p).stem: p for p in tracked if re.fullmatch(r'(tools|tests)/[^/]+[.]py', p)})
    # The stand passes CMake target names to the build and starts the resulting binaries.
    binaries = {}
    for base in ('', 'third_party/m110-modem/'):
        if base + 'CMakeLists.txt' in tracked:
            cmake = (Path(REPO) / base / 'CMakeLists.txt').read_text()
            for name, source in re.findall(r'add_executable[(](\S+)\s+(\S+[.]cpp)', cmake):
                binaries[name] = base + source
    pending = {'tools/agent_walk.py', 'tests/rt_stand.py'} & tracked
    launched = set()
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        if not path.endswith('.py'):
            continue
        tree = ast.parse((Path(REPO) / path).read_bytes(), filename=path)
        directories = set()
        for node in t1_nodes(path, tree, path in launched):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'join':
                # A directory component can also be a CMake target name (m110a_tx).
                directories.update(node.args[:-1])
            elif isinstance(node, ast.Import):
                pending.update(modules[a.name] for a in node.names if a.name in modules)
            elif isinstance(node, ast.ImportFrom):
                if node.module in modules:
                    pending.add(modules[node.module])
                for alias in node.names:
                    module = f'{node.module}.{alias.name}'
                    if module in modules:
                        pending.add(modules[module])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in directories:
                # Both repo-relative literals and filenames joined to TOOLS, HERE or GALE_WEB.
                name = node.value
                # The walk also builds multiple targets in a single shell command.
                for word in name.split() if '--target ' in name else (name,):
                    if binaries.get(word) in tracked:
                        pending.add(binaries[word])
                if name.endswith(('.py', '.sh', '.cpp', '.config.ts')) or name.startswith(('tools/', 'tests/', 'scripts/')):
                    programs = {name, 'tools/' + name, 'tests/' + name, 'scripts/' + name,
                                'apps/gale-web/' + name} & tracked
                    # A fixture may also be launched separately as a test program.
                    seen.difference_update(programs - launched)
                    launched.update(programs)
                    pending.update(programs)
    return seen


def vendored_test_trees(tracked):
    """Top-level vendor directories with C++ tests or CMake test registrations."""
    trees = set()
    for path in tracked:
        if not path.startswith('third_party/'):
            continue
        root = '/'.join(path.split('/')[:2]) + '/'
        if root in trees:
            continue
        if re.search(r'/(?:tests?/.*|test_[^/]+|[^/]+_test)[.](?:cpp|cc|cxx)$', path):
            trees.add(root)
        elif path == root + 'CMakeLists.txt' and re.search(
                r'(?im)^\s*add_test\s*[(]', (Path(REPO) / path).read_text()):
            trees.add(root)
    return tuple(trees)


def check_path_map(m, out=print):
    """Check general coverage, vendored unit coverage, and T1 dependencies."""
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=REPO)
    tracked = os.fsdecode(tracked).split('\0')
    paths = [p for t in m['targets'] if not t.get('broad') for p in target_paths(t)]
    covered = [glob_re(p) for p in paths + m.get('no_tests', []) + m.get('run_everything', [])]
    missing = [p for p in tracked if p and not any(pattern.match(p) for pattern in covered)]
    for path in missing:
        out(f'unmapped: {path}')
    t1 = [glob_re(p) for t in m['targets'] if t['kind'] == 't1' or t['id'] == 't1' for p in target_paths(t)]
    unit = [glob_re(p) for t in m['targets'] if t['kind'] == 'unit' and not t.get('broad')
            for p in target_paths(t)]
    trees = vendored_test_trees(tracked)
    unit_gaps = [p for p in tracked if p.startswith(trees) and any(pattern.match(p) for pattern in t1)
                 and not any(pattern.match(p) for pattern in unit)]
    for path in unit_gaps:
        out(f'unmapped in unit: {path}')
    t1.extend(glob_re(p) for p in m.get('run_everything', []))
    gaps = [p for p in sorted(t1_sources(set(tracked))) if not any(pattern.match(p) for pattern in t1)]
    for path in gaps:
        out(f'unmapped in t1: {path}')
    return int(bool(missing or unit_gaps or gaps))


def changed_paths(base, head=None):
    rng = f'{base}...{head}' if head else base
    out = subprocess.run(['git', 'diff', '--name-only', rng], cwd=REPO, capture_output=True, text=True)
    if out.returncode:
        raise UsageError(f'git diff {rng}: {out.stderr.strip()}')
    return [p for p in out.stdout.splitlines() if p]


# --- running ----------------------------------------------------------------------------------------------------

def batches(m, plan):
    """Consecutive T0 parts run as one agent_walk t0 --only call, consecutive station steps as one test-menu
    steps call. Independent consecutive units share one bounded pool."""
    out = []
    for tid in plan:
        kind = m['by_id'][tid]['kind']
        if out and kind in ('t0', 'unit', 'station') and out[-1][0] == kind:
            previous = out[-1][1]
            if kind != 'unit' or not any(need in previous for need in m['by_id'][tid]['needs']):
                previous.append(tid)
                continue
        out.append((kind, [tid]))
    for kind, tids in out:
        if kind == 'unit':
            tids.sort(key=m['order'].__getitem__)
    return out


def check_bare_plans():
    import fresh_station as fresh

    root = Path(fresh.DEFAULT_BARE)
    if not root.is_dir():
        return NOT_RUN, f'no local station bare set at {root}'
    plans = Path(REPO) / 'plans'
    folders = ('channels', 'services')
    problems = []
    for folder in folders:
        for path in sorted((plans / folder).rglob('*')):
            if not path.is_file():
                continue
            rel = path.relative_to(plans).as_posix()
            master = path.read_bytes()
            for station in fresh.STATIONS:
                bare = fresh.local_bare_file(root / station, rel)
                problem = fresh.one_master_problem(rel, 'greybeard-ale', f'plans/{rel}', master, bare)
                if problem:
                    problems.append(f'{station}: {problem}')
    if not problems:
        return PASS, ''
    destinations = shlex.join([str(root / station) for station in fresh.STATIONS])
    sources = shlex.join([f'plans/{folder}' for folder in folders])
    command = f'for d in {destinations}; do mkdir -p "$d" && cp -R --remove-destination {sources} "$d/"; done'
    return FAIL, '\n'.join([*problems, f'From the checkout run: {command}'])


class Runner:
    def __init__(self, m, slot_kind='worker', out=print, env=None):
        self.m, self.slot_kind, self.out = m, slot_kind, out
        self.env = dict(os.environ if env is None else env)
        self.fds = ()
        self.interrupted = False

    def check_interrupt(self):
        if self.interrupted:
            raise KeyboardInterrupt

    def relay_waits(self, data):
        """Show complete progress lines from captured child output. Return bytes consumed."""
        end = data.rfind(b'\n') + 1
        for line in data[:end].splitlines():
            if (line.startswith(b'waiting: load ') or
                    (line.startswith(b'waiting for ') and line.endswith(b's elapsed)'))):
                self.out(line.decode(errors='replace'))
        return end

    def call(self, cmd, timeout=None, cwd=REPO):
        started = time.monotonic()
        p = test_slot.start_command(cmd, cwd=cwd, env=self.env, pass_fds=self.fds,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            # In a remote gate the main thread receives signals. Give the
            # local worker a chance to unwind through stop_command too.
            reported = 0
            while True:
                self.check_interrupt()
                try:
                    stdout, stderr = p.communicate(timeout=timeout if timeout is not None else 0.2)
                    break
                except subprocess.TimeoutExpired as exc:
                    if timeout is not None:
                        raise
                    # Relay lock waits while communicate buffers the menu or walk.
                    if exc.stdout:
                        reported += self.relay_waits(exc.stdout[reported:])
            rc, text = p.returncode, stdout + stderr
        except KeyboardInterrupt:
            if any(os.path.basename(arg) == 'test-menu.sh' for arg in cmd[:2]):
                # Drain the pipes through cleanup and preserve the supervisor's
                # verdict even though the interrupted run has no step summary.
                p.terminate()
                _, errors = p.communicate()
                for line in errors.splitlines():
                    if line.startswith(('STOP UNCONFIRMED:', 'stopped:')):
                        self.out(line)
            raise
        except subprocess.TimeoutExpired as e:
            rc, text = None, f'timed out after {timeout} s\n{e.stdout or ""}'
        finally:
            test_slot.stop_command(p)
            p.stdout.close()
            p.stderr.close()
        return rc, text, round(time.monotonic() - started, 1)

    def walk(self, tier, *args):
        slot = self.slot_kind
        if slot == 'choice6' and '--station-tables' not in args:
            slot = 'gate'
        return [sys.executable, '-I', os.path.join(TOOLS, 'agent_walk.py'), tier, '--slot', slot, *args]

    # Each returns {tid: (result, seconds, note)}.
    def run_unit(self, tids):
        tids = sorted(tids, key=self.m['order'].__getitem__)
        files = [(tid, f) for tid in tids for f in self.m['by_id'][tid]['run']]
        completed = self.unit_files(files)
        res = {}
        for tid in tids:
            bad, starts, ends, notes = [], [], [], []
            for f in self.m['by_id'][tid]['run']:
                rc, text, start, end = completed[tid, f]
                starts.append(start)
                ends.append(end)
                if rc is None:
                    bad.append(HARNESS)
                    notes.append(f'{f} timed out')
                elif rc:
                    bad.append(FAIL)
                    last = '\n'.join(text.splitlines()[-40:])
                    notes.append(f'{f} exit {rc}: {last}')
            result = FAIL if FAIL in bad else HARNESS if bad else PASS
            res[tid] = (result, round(max(ends) - min(starts), 1), '; '.join(notes))
        return res

    def unit_files(self, files):
        """Keep a bounded pool of independent test processes, with no launcher threads."""
        pending = deque(files)
        active, completed = {}, {}
        offsets = {}
        next_poll = 0
        cores = os.cpu_count() or 1
        capacity = min(unit_workers(self.env.get('GALE_UNIT_WORKERS', UNIT_WORKERS)), cores)
        guard = LoadGuard(self.env, self.out)
        retry_at = 0
        # Guarded fixtures reject system temp even through the short alias below.
        scratch = local_scratch(self.env)
        with contextlib.ExitStack() as stack:
            directory = os.open(scratch, os.O_DIRECTORY)
            stack.callback(os.close, directory)
            # Linux Unix sockets have a 108-byte address limit. A short
            # alias keeps nested fixture sockets usable in deep worktrees.
            alias = f'/proc/{os.getpid()}/fd/{directory}'
            scratch = min((scratch, alias), key=lambda path: len(os.fsencode(path)))
            # Batch-owned scratch survives until the last unit process exits.
            shared = stack.enter_context(tempfile.TemporaryDirectory(prefix='batch-', dir=scratch))
            while pending or active:
                self.check_interrupt()
                while pending and len(active) < capacity and time.monotonic() >= retry_at:
                    self.check_interrupt()
                    if not guard.ready():
                        retry_at = time.monotonic() + 1
                        break
                    key = pending.popleft()
                    resources = contextlib.ExitStack()
                    with resources:
                        tmp = resources.enter_context(tempfile.TemporaryDirectory(prefix='u', dir=scratch))
                        logs = self.env.get('GALE_UNIT_LOGS')
                        if logs:
                            # Keep partial output even when a unit or its parent is interrupted.
                            prefix = f'{key[0]}-{Path(key[1]).name}-'
                            stdout, stderr = (resources.enter_context(tempfile.NamedTemporaryFile(
                                mode='w+t', dir=logs, prefix=prefix, suffix=suffix, delete=False))
                                for suffix in ('.stdout.log', '.stderr.log'))
                        else:
                            stdout = resources.enter_context(tempfile.TemporaryFile(mode='w+t', dir=tmp))
                            stderr = resources.enter_context(tempfile.TemporaryFile(mode='w+t', dir=tmp))
                        started = time.monotonic()
                        classes = self.m['by_id'][key[0]].get('classes', [])
                        env = dict(self.env, TMPDIR=tmp, TMP=tmp, TEMP=tmp, HARNESS_UNIT_DIR=shared)
                        if key[1] == 'tests/test_s5066_6a.py':
                            # gale_tx defaults to an installed backend. Use the unit build on a fresh host.
                            build = env.get('GALE_REHEARSE_BUILD') or Path.home() / '.cache/greybeard-ale/rehearse'
                            env.setdefault('GALE_M110A_TX_FILE', str(Path(build) / 'm110a_tx_file'))
                        elif key[1] == 'tests/test_m110d_stream.py':
                            # Its loopback cases skip unless this names the unit build's programs.
                            env.setdefault('M110D_BIN', os.path.join(REPO, 'local', 'modem-build', 'bin'))
                        elif key[1] == 'tests/test_reencode_serial.py':
                            # Its defaults are the modem repo's own build directories.
                            for name in ('m110d_rx', 'm110d_tx'):
                                env.setdefault(name.upper(), os.path.join(REPO, 'local', 'modem-build', 'bin', name))
                            for name in ('appc_rx', 'appc_tx'):
                                env.setdefault(name.upper(), os.path.join(
                                    env.get('GALE_TEST_BUILD') or os.path.join(REPO, 'build'), name))
                        p = test_slot.start_command([sys.executable, '-I', key[1], *classes], cwd=REPO,
                                                    env=dict(env, GALE_UNIT_WORKERS=str(capacity), GALE_LOAD_LIMIT=str(guard.limit)),
                                                    pass_fds=self.fds,
                                                    stdout=stdout, stderr=stderr)
                        resources.callback(test_slot.stop_command, p)
                        owned = stack.enter_context(resources.pop_all())
                        active[key] = (p, started, stdout, stderr, owned)
                if not active:
                    time.sleep(1)
                    continue
                while True:
                    self.check_interrupt()
                    count = len(active)
                    # Read progress without moving the file offset shared with the unit.
                    now = time.monotonic()
                    if now >= next_poll:
                        next_poll = now + 1
                        for key, (_, _, stdout, _, _) in active.items():
                            offset = offsets.get(key, 0)
                            data = os.pread(stdout.fileno(), 65536, offset)
                            consumed = self.relay_waits(data)
                            offsets[key] = offset + (consumed or (65536 if len(data) == 65536 else 0))
                    for key, (p, started, stdout, stderr, owned) in list(active.items()):
                        rc = p.poll()
                        ended = time.monotonic()
                        if rc is None and ended - started < UNIT_TIMEOUT:
                            continue
                        try:
                            stdout.seek(0)
                            stderr.seek(0)
                            output = stdout.read() + stderr.read() if rc is not None else ''
                            completed[key] = (rc, output, started, ended)
                        finally:
                            owned.close()
                        del active[key]
                    # Keep polling active units for output and timeouts during load waits.
                    if len(active) < count or (pending and count < capacity and now >= retry_at):
                        break
                    time.sleep(0.02)
        return completed

    def run_t0(self, tids):
        ids = [self.m['by_id'][t]['run'] for t in tids]
        with contextlib.suppress(OSError):
            os.remove(T0_ONLY_SUMMARY)
        rc, text, secs = self.call(self.walk('t0', '--only', ','.join(ids)))
        steps = {}
        try:
            import agent_walk
            with open(T0_ONLY_SUMMARY) as f:
                for ph in json.load(f)['phases']:
                    for st in ph['steps']:
                        steps[agent_walk.t0_check_id(st['label'])] = st
        except (OSError, ValueError, KeyError):
            pass
        res = {}
        for tid, cid in zip(tids, ids):
            st = steps.get(cid)
            if st:
                res[tid] = (PASS if st['result'] == 'pass' else FAIL, st.get('seconds', 0),
                            '' if st['result'] == 'pass' else (st.get('evidence') or [''])[-1])
            else:
                res[tid] = (REFUSED if rc == 2 else HARNESS if rc in (None, 3, 5) else NOT_RUN, secs,
                            tail(text))
        return res

    def run_whole(self, tid, tier):
        rc, text, secs = self.call(self.walk(tier))
        return {tid: (rc_result(rc), secs, '' if rc == 0 else tail(text))}

    def run_t1(self, tid):
        cmd = self.walk('t1', self.m['by_id'][tid]['run'])
        if tid == 't1:110d-full':
            cmd = [*FULL_CHANNEL_PRIORITY, *cmd]
        rc, text, secs = self.call(cmd)
        return {tid: (rc_result(rc), secs, '' if rc == 0 else tail(text))}

    def run_station(self, tids):
        steps = [self.m['by_id'][t]['run'] for t in tids]
        rc, text, secs = self.call(['bash', os.path.join(REPO, 'scripts', 'test-menu.sh'), 'steps', *steps])
        got = parse_steps(text)
        res = {}
        for tid, s in zip(tids, steps):
            if s not in got:     # no steps list: the call never started its steps; a list without it: not reached
                res[tid] = ((NOT_RUN if got else REFUSED if rc == 2 else HARNESS), secs, tail(text))
                continue
            code, outcome = got[s]
            if code == '-' or outcome.startswith('not run'):
                r = NOT_RUN
            else:
                r = {'0': PASS, '5': HARNESS, '2': REFUSED}.get(code, FAIL)
            res[tid] = (r, None, outcome)
        return res

    def run_batch(self, kind, tids):
        if kind == 'local':
            start = time.monotonic()
            try:
                result, note = check_bare_plans()
            except OSError as exc:
                result, note = HARNESS, str(exc)
            return {tids[0]: (result, round(time.monotonic() - start, 2), note)}
        if kind == 'unit':
            return self.run_unit(tids)
        if kind == 't0':
            return self.run_t0(tids)
        if kind == 't1':
            return self.run_t1(tids[0])
        if kind == 'station':
            return self.run_station(tids)
        if kind == 'tier':
            return self.run_whole(tids[0], self.m['by_id'][tids[0]]['run'])
        raise UsageError(f'{tids[0]}: no kind {kind}')

    def run(self, plan, deferred=()):
        results = {}
        # A non-station target splits menu calls. Carry the T2 gate across
        # that boundary even when the plan omits intermediate dependencies.
        gates = ('st:prekey', 'st:fresh-gangleri', 'st:fresh-har', 'st:t2-both', 'st:frontend')
        for kind, tids in batches(self.m, plan):
            todo = []
            failed = next((g for g in gates if g in results and results[g][0] != PASS), None)
            for t in tids:
                if kind == 'station' and failed and not (failed.startswith('st:fresh-') and t.startswith('st:fresh-')):
                    results[t] = (NOT_RUN, 0, f'T2 gate stopped at {failed}: {results[failed][0]}')
                    continue
                held = [n for n in self.m['by_id'][t]['needs'] if n in results and results[n][0] != PASS]
                if held:
                    results[t] = (NOT_RUN, 0, f'needs {", ".join(held)}, which did not pass')
                else:
                    todo.append(t)
            for part in (batches(self.m, todo) if todo else []):
                self.check_interrupt()
                got = self.run_batch(*part)
                self.check_interrupt()
                again = [t for t in part[1] if got[t][0] == HARNESS]
                if again and kind != 'station':
                    self.out(f'harness fault on {", ".join(again)}: running once more')
                    for k2, t2 in batches(self.m, again):
                        self.check_interrupt()
                        got.update(self.run_batch(k2, t2))
                for t in part[1]:
                    results[t] = got[t]
                    if t not in deferred:
                        self.report(t, got[t])
        return results

    def report(self, t, result):
        r, secs, note = result
        self.out(f'{r:8} {t}' + (f' ({secs:g} s)' if secs is not None else '') + (f': {note}' if note else ''))


def tail(text, n=3):
    lines = [x for x in (text or '').strip().splitlines() if x.strip()]
    return ' | '.join(lines[-n:])[:300]


def rc_result(rc):
    return {0: PASS, 1: FAIL, 2: REFUSED}.get(rc, HARNESS)


def parse_steps(text):
    """test-menu.sh steps' list: after '== steps', 'name: exit code (or -): outcome' lines."""
    got, on = {}, False
    for line in text.splitlines():
        if line.startswith('== steps'):
            on = True
            continue
        if on:
            if not line.strip() or line.startswith('== '):
                break    # a blank line or the next section ends the list
            mt = re.match(r'([a-z0-9-]+): (-|\d+): ?(.*)$', line)
            if mt:       # other lines inside the list (a step's own result lines, the teardown) are not steps
                got[mt.group(1)] = (mt.group(2), mt.group(3))
    return got


def exit_code(results):
    rs = {r for r, _, _ in results.values()}
    if FAIL in rs:
        return 1
    if HARNESS in rs:
        return 5
    if rs & {REFUSED, NOT_RUN}:
        return 2
    return 0


def reusable_targets(m, plan):
    return [tid for tid in plan if m['by_id'][tid]['kind'] in ('tier', 'unit')]


def target_passes(tid):
    """Whole walk results and harness rows, including passing tiers and units in a failed gate."""
    directory = Path(SUMMARY_DIR)
    paths = [directory.parent / tid.upper() / 'last.json', directory / 'last.json',
             directory / 'remote' / 'last.json', directory / 'remote' / tid / 'last.json']
    for path in paths:
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        result = test_slot.tier_pass(doc, tid)
        if result:
            yield result


def reusable_tiers(m, plan, head):
    tree = test_slot.commit_tree(REPO, head)
    reused = {}
    if not tree:
        return reused
    for tid in reusable_targets(m, plan):
        shared = test_slot.shared_pass(tid, tree)
        if shared:
            stamp, source = shared
            reused[tid] = (source, test_slot.tree_reuse_note(head, stamp, source))
            continue
        # Older local summaries have no tree key. Only trust the exact commit.
        for _, source in target_passes(tid):
            if source['tested_commit'] == head:
                reused[tid] = (source, f"reused gate pass from {head} ({source['run_id']})")
                break
    return reused


def write_summary(m, plan, results, wanted, seconds, out_dir=None, *, commit=None, reused=None, remote_t1=False):
    out_dir = out_dir or SUMMARY_DIR
    os.makedirs(out_dir, exist_ok=True)
    rows = [{'target': t, 'result': results[t][0], 'seconds': results[t][1], 'note': results[t][2]}
            for _, tids in batches(m, plan) for t in tids]
    rc = exit_code(results)
    doc = {'wanted': wanted, 'exit': rc, 'seconds': round(seconds, 1), 'targets': rows,
           'ended': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    if 'GALE_DEPLOY_COMMIT' in os.environ:
        doc['pinned_commit'] = os.environ['GALE_DEPLOY_COMMIT']
    elif commit and test_slot.clean_commit(REPO) == commit:
        doc.update(tested_commit=commit, run_id=time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(time.time() - seconds)))
    for row in rows:
        if reused and row['target'] in reused:
            row.update(reused[row['target']][0])
        elif row['target'] == 't1' and not remote_t1 and os.environ.get('GALE_T1_RLSU') == '1':
            # This environment switch limits the local walk to one case.
            row['partial'] = True
    if 'tested_commit' in doc:
        for tid in reusable_targets(m, plan):
            if tid not in (reused or {}):
                test_slot.publish_pass(REPO, tid, doc)
    if remote_t1:
        # Keep the combined verdict alongside the remote walk, which skipped station tables.
        remote_dir = Path(out_dir) / 'remote'
        remote_dir.mkdir(exist_ok=True)
        (remote_dir / 'last.json').write_text(json.dumps(doc, indent=1))
    with open(os.path.join(out_dir, 'last.json'), 'w') as f:
        json.dump(doc, f, indent=1)
    with open(os.path.join(out_dir, 'last.txt'), 'w') as f:
        for r in rows:
            f.write(f'{r["result"]:8} {r["target"]}' + (f' ({r["seconds"]:g} s)' if r['seconds'] is not None else '')
                    + (f': {r["note"]}' if r['note'] else '') + '\n')
        f.write(f'exit {rc} in {seconds:.0f} s\n')
    return rc


class RemoteT1(Runner):
    """One host per plan, with a stable job name for recovery in this worktree."""
    # Keep the original job tag so an interrupted T1-only run can still be recovered.
    job = 'greybeard-ale T1 gate ' + hashlib.sha256(os.fsencode(REPO)).hexdigest()[:10]

    @contextlib.contextmanager
    def progress(self, label):
        started = time.monotonic()
        done = threading.Event()

        def report():
            while not done.wait(60):
                self.out(f'remote: waiting for {label} ({time.monotonic() - started:.0f}s elapsed)')

        thread = threading.Thread(target=report, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(1)

    def compute(self, *args, check=True, probe=False):
        if probe:
            return subprocess.run(['do-compute', *args], cwd=REPO, capture_output=True,
                                  text=True, check=check, timeout=6)
        label = {'up': 'host start', 'down': 'host shutdown'}.get(args[0], args[0])
        if args[0] == 'run':
            label = 'setup and build' if args[2].startswith('bash /scratch/setup.sh') else 'test run'
        with self.progress(' '.join([label, *args[1:2]])):
            return subprocess.run(['do-compute', *args], cwd=REPO, capture_output=True,
                                  text=True, check=check)

    def hosts(self, probe=False):
        hosts = {name: None for name in re.findall(r'^\s*(ondemand-[1-8])\s',
                                                   self.compute('list', probe=probe).stdout, re.MULTILINE)}
        # list has no job column. report includes past uses of each number
        # and replaces spaces in the job name with underscores.
        # Unknown owners stay busy. Only a complete report can prove a
        # leftover is ours, but even a partial one can identify another job.
        if hosts:
            report = self.compute('report', check=False, probe=probe)
            for line in report.stdout.splitlines():
                fields = line.split()
                if (len(fields) >= 8 and fields[0] in hosts and fields[-1] in ('running', 'starting')
                        and fields[-4] != 'not_recorded'):
                    if fields[-4] != self.job.replace(' ', '_'):
                        hosts[fields[0]] = False
                    elif not report.returncode and hosts[fields[0]] is None:
                        hosts[fields[0]] = True
        return hosts

    def collect_logs(self, name):
        # Keep each host separate, including retries of an interrupted gate.
        parent = Path(SUMMARY_DIR) / 'remote'
        parent.mkdir(parents=True, exist_ok=True)
        dest = tempfile.mkdtemp(prefix=name + '-', dir=parent)
        self.out(f'remote: saving logs to {dest}')
        try:
            self.compute('run', name, """set -e
cd /scratch
mkdir -p results/stands
if [ -d walks ]; then
    # Ground Zero stores generated station state beside the walk diagnostics.
    rsync -a --exclude='groundzero/' --exclude='profile/' walks/ results/
fi
if [ -d ale/local/test-results ]; then
    cp -aT ale/local/test-results results/bench
fi
for d in ale/.t/tmp/rs.*/logs; do
    [ -d "$d" ] || continue
    cp -aT "$d" "results/stands/$(basename "$(dirname "$d")")"
done
for f in *.log; do
    if [ -f "$f" ]; then cp "$f" results/; fi
done""")
        finally:
            # A staging error must not strand the logs already in results.
            self.compute('pull', name, '/scratch/results/', dest + '/')

    def down(self, name):
        # Defer further interrupts until the delete command has finished.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM))
        try:
            try:
                self.collect_logs(name)
            finally:
                self.out(f'remote: taking down {name}')
                self.compute('down', name)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)

    @contextlib.contextmanager
    def host(self):
        os.makedirs(SUMMARY_DIR, exist_ok=True)
        with open(os.path.join(SUMMARY_DIR, 'remote.lock'), 'a') as lock:
            # Never reap a concurrent run in this worktree.
            test_slot.wait_lock(lock.fileno(), 'remote host lock', self.out)
            hosts = self.hosts()
            for name, ours in hosts.items():
                if ours:
                    self.out(f'remote: found leftover {name} for {self.job}')
                    self.down(name)
            self.name = self.free_host(hosts)
            if not self.name:
                raise OSError('no free ondemand host')
            self.out(f'remote: starting {self.name} for {self.job}')
            # A process signal can reach the local worker thread even if
            # masked here. Defer the Python handler until up has returned.
            pending = []
            previous = {sig: signal.signal(sig, lambda signum, frame: pending.append(signum))
                        for sig in (signal.SIGINT, signal.SIGTERM)}
            try:
                try:
                    self.compute('up', self.name, '--size', 'c-8', '--job', self.job,
                                 '--ttl', '3h', '--by', 'greybeard-ale')
                finally:
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)
                    if pending:
                        signal.raise_signal(pending[0])
                yield
            finally:
                # This number was free before up. Its tag may still be missing.
                hosts = self.hosts()
                if self.name in hosts and hosts[self.name] is not False:
                    self.down(self.name)

    branch = 'feat/appliance-core'

    def preflight(self):
        import deploy_station as ds
        try:
            self.archive = ds.setting(ds.station_config(REPO), 'core_archive')
            subprocess.run(['git', 'ls-remote', '--exit-code', self.archive, 'refs/heads/' + self.branch],
                           cwd=REPO, timeout=6, capture_output=True, check=True, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
        except ds.MapError as ex:
            raise preflight.Refusal('remote', str(ex), 'check the station files') from ex
        except (OSError, subprocess.SubprocessError):
            raise preflight.Refusal('remote', f'cannot read {self.branch}', 'check core_archive and its branch')
        try:
            hosts = self.hosts(probe=True)
        except (OSError, subprocess.SubprocessError):
            raise preflight.Refusal('remote', 'do-compute unreachable', 'check do-compute list and report')
        if not self.free_host(hosts):
            raise preflight.Refusal('remote', 'no free ondemand host', 'retry when a host is free')

    @staticmethod
    def free_host(hosts):
        for i in range(1, 9):
            name = f'ondemand-{i}'
            if name not in hosts or hosts[name]:
                return name

    def core_pack(self, tmp):
        """Send only appliance-core objects, preserving Git ids for T0's pinned UI audits."""
        from ui_audit import coreref

        def git(*args, **kwargs):
            return subprocess.run(['git', *args], cwd=tmp, check=True, stderr=subprocess.PIPE,
                                  **kwargs)

        git('init', '-q', '--bare')
        git('fetch', '-q', '--no-tags', self.archive, 'refs/heads/' + self.branch)
        head = git('rev-parse', 'FETCH_HEAD', stdout=subprocess.PIPE).stdout.decode().strip()
        refs = {head}
        if self.ui_audit:
            refs.update(coreref.default_ref(Path(REPO) / 'docs/ui-review' / (name + '.json'))
                        for name in ('editable', 'keymap'))
        # Treat each requested snapshot as a root, excluding unrelated history and files.
        Path(tmp, 'shallow').write_text(''.join(ref + '\n' for ref in refs))
        # git archive walks sibling trees while resolving a pathspec. Include the
        # directory metadata but restrict file contents to the core subtree.
        listing = ('rev-list', '--objects', '--no-object-names')
        objects = git(*listing, '--filter=blob:none', *refs, stdout=subprocess.PIPE).stdout
        objects += git(*listing, *refs, '--', 'src/appliance-core', stdout=subprocess.PIPE).stdout
        with open(Path(tmp, 'core.pack'), 'wb') as pack:
            git('pack-objects', '--stdout', input=objects, stdout=pack)
        Path(tmp, 'core.head').write_text(head + '\n')

    def prepare(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.progress(f'Git snapshots for {self.name}'):
                # Unit fixtures compare tracked files with historical commits.
                subprocess.run(['git', 'bundle', 'create', os.path.join(tmp, 'ale.bundle'), 'HEAD'],
                               cwd=REPO, check=True)
                self.core_pack(tmp)
            for name in ('ale.bundle', 'core.pack', 'core.head'):
                self.compute('push', self.name, os.path.join(tmp, name), '/scratch/' + name)
        # HEAD already includes tracked MELPe sources. Include any local supplement too.
        melpe = os.path.join(REPO, 'third_party', 'melpe')
        if os.path.isdir(melpe):
            self.compute('push', self.name, melpe + '/', '/scratch/melpe/')
        self.compute('push', self.name, os.path.join(TOOLS, 'remote_t1_host.sh'), '/scratch/setup.sh')
        self.out(f'remote: setting up {self.name}')
        firmware = ' firmware' if self.firmware else ''
        self.compute('run', self.name, 'bash /scratch/setup.sh ' + self.setup_kind + firmware)

    def run_batch(self, kind, tids):
        tid, = tids
        args = [self.m['by_id'][tid]['run']] if kind == 't1' else []
        directory = '/scratch/walks/' + tid.replace(':', '-')
        cmd = ['python3', '-I', 'tools/agent_walk.py', 't1', '--skip-station-tables', *args,
               '--core', '/scratch/build/appliance-core',
               '--services-from', '/scratch/src/appliance-core/tests/fixtures/services',
               '--summary-dir', directory]
        started = time.monotonic()
        self.out(f'remote: running {tid} on {self.name}')
        try:
            provenance = ('/scratch/as-bench env GALE_ALE_COMMIT=$(/scratch/as-bench git rev-parse HEAD) '
                          'GALE_CORE_COMMIT=$(cat ../core.head) GALE_REMOTE_MODE_ROWS=1 ')
            p = self.compute('run', self.name, 'cd /scratch/ale && ' + provenance + shlex.join(cmd), check=False)
            result = rc_result(p.returncode)
            note = '' if result == PASS else tail(p.stdout + p.stderr)
            if result in (PASS, FAIL):
                dest = os.path.join(SUMMARY_DIR, 'remote', tid)
                os.makedirs(dest, exist_ok=True)
                for ext in ('json', 'txt'):
                    self.compute('pull', self.name, f'{directory}/last.{ext}', dest + '/')
                with open(os.path.join(dest, 'last.json')) as f:
                    summary = json.load(f)
                    if summary['result'] != result.lower():
                        raise ValueError('inconsistent remote T1 summary')
                if tid == 't1:110d-channel':
                    report = Path(dest, 'result.md')
                    report.write_text(summary['channel_report'])
                    self.out(f'110D results in {report}')
                if summary.get('mode_rows'):
                    import agent_walk
                    import mode_table
                    with mode_table.recording(agent_walk.mask, env=self.env, kind="t1", tier=summary) as run:
                        for row in summary['mode_rows']:
                            if isinstance(row.get('cause'), str) and row['cause']:
                                row['cause'] = run.public_cause(row['cause'])
                            run.rows.append(row)
        except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as e:
            result, note = HARNESS, str(e)
        return {tid: (result, round(time.monotonic() - started, 1), note)}

    def bench(self, tids):
        """The host harness owns preflight, builds, slot, batching and the one retry."""
        cmd = ['python3', '-I', 'tools/harness.py', 'run', '--no-reuse', '--slot', self.slot_kind]
        if self.env.get('GALE_NO_TABLE') == '1':
            cmd.append('--no-table')
        self.out(f'remote: running {" ".join(tids)} on {self.name}')
        root = '/scratch/ale/local/test-results'
        p = self.compute('run', self.name, 'cd /scratch/ale && '
                         'rm -f local/test-results/harness/last.json && '
                         '/scratch/as-bench env GALE_UNIT_LOGS=/scratch/results/units '
                         + shlex.join(cmd + tids), check=False)
        if p.returncode == 2 and any(line.startswith('REFUSED:') for line in p.stdout.splitlines()):
            return {t: (REFUSED, 0, tail(p.stdout)) for t in tids}
        with tempfile.TemporaryDirectory() as tmp:
            self.compute('pull', self.name, root + '/harness/last.json', tmp + '/')
            doc = json.loads(Path(tmp, 'last.json').read_text())
            rows = doc['targets']
            got = {r['target']: (r['result'], r['seconds'], r['note']) for r in rows}
            if (len(rows) != len(tids) or set(got) != set(tids)
                    or any(status not in (PASS, FAIL, HARNESS, REFUSED, NOT_RUN)
                           or (secs is not None and not isinstance(secs, (float, int)))
                           or not isinstance(note, str) for status, secs, note in got.values())
                    or doc['exit'] != p.returncode or exit_code(got) != p.returncode):
                raise ValueError('inconsistent remote harness summary')
            folders = {'T0' if t == 't0' else 'T0-only' for t in tids
                       if (t == 't0' or t.startswith('t0:')) and got[t][0] in (PASS, FAIL)}
            for folder in sorted(folders):
                dest = Path(SUMMARY_DIR).parent / folder
                dest.mkdir(parents=True, exist_ok=True)
                for name in ('last.json', 'last.txt'):
                    self.compute('pull', self.name, f'{root}/{folder}/{name}', tmp + '/')
                walk = json.loads(Path(tmp, 'last.json').read_text())
                if walk['tier'] != 'T0' or walk['result'] not in ('pass', 'fail'):
                    raise ValueError('invalid remote T0 summary')
                if folder == 'T0' and walk['result'] != got['t0'][0].lower():
                    raise ValueError('inconsistent remote T0 summary')
                for name in ('last.json', 'last.txt'):
                    (dest / name).write_bytes(Path(tmp, name).read_bytes())
        return got

    def execute(self, plan):
        def is_t1(t):
            return t == 't1' or self.m['by_id'][t]['kind'] == 't1'

        web = any(t == 't0' or (t.startswith('t0:') and self.m['by_id'][t]['run'] not in preflight.NO_WEB)
                  for t in plan)
        self.setup_kind = 't1' if any(map(is_t1, plan)) else 'web' if web else 'bench'
        self.firmware = 'unit:scan-clock' in plan
        self.ui_audit = any(t == 't0' or t.startswith('t0:ui-audit') for t in plan)
        try:
            with self.host():
                self.prepare()
                results = {}
                for walk, group in itertools.groupby(plan, is_t1):
                    tids = list(group)
                    if walk:
                        results.update(self.run(tids, deferred=('t1',)))
                    else:
                        try:
                            got = self.bench(tids)
                        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
                            got = {t: (HARNESS, 0, str(exc)) for t in tids}
                        for t in tids:
                            self.report(t, got[t])
                        results.update(got)
            return results
        except (OSError, subprocess.SubprocessError) as e:
            self.out(f'remote: {e}')
            return {t: (HARNESS if i == 0 else NOT_RUN, 0, str(e)) for i, t in enumerate(plan)}


@contextlib.contextmanager
def run_signals(runner):
    def interrupt(signum, frame):
        if not runner.interrupted:
            runner.interrupted = True
            terminate(signum, frame)

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def needs_slot(m, plan, slot_kind):
    # Choice 6's local half of remote T1 only needs the table loader.
    if slot_kind == 'choice6' and plan == ['t1:station-tables']:
        return False
    return any(m['by_id'][t].get('slot') and not is_station(m, t) for t in plan)


def run_local(m, plan, wanted, slot_kind, out, runner):
    with contextlib.ExitStack() as hold:
        if needs_slot(m, plan, slot_kind):
            fd = hold.enter_context(test_slot.acquire(slot_kind, f'harness {" ".join(wanted)}', out=out,
                                                      check_interrupt=runner.check_interrupt))
            runner.env[test_slot.SLOT_FD] = str(fd)
            runner.fds = (fd,)
        return runner.run(plan)


FULL_CHANNEL_PRIORITY = ('nice', '-n', '19', 'ionice', '-c3')


def split_plan(m, plan, remote):
    if remote and 't1:110d-full' in plan:
        raise UsageError('t1:110d-full runs locally only. Omit --remote')
    tables = 't1:station-tables'
    distant = [t for t in plan if remote and t != tables
               and m['by_id'][t]['kind'] in ('tier', 't0', 'unit', 't1')]
    local = [t for t in plan if t not in distant]
    if 't1' in distant and tables not in local:
        local.insert(0, tables)
    return local, distant


def show_plan(m, plan, remote, out, workers=UNIT_WORKERS):
    local, distant = split_plan(m, plan, remote)
    if distant:
        out('remote (alongside local)' if local else 'remote in order')
        show_plan(m, distant, False, out)
        if local:
            out('local in order')
    for kind, tids in batches(m, local):
        if kind == 'unit':
            out(f'unit batch (up to {workers} processes)')
        for tid in tids:
            if tid == 't1:110d-full':
                out(f'{tid} (local, {shlex.join(FULL_CHANNEL_PRIORITY)}, up to 4 parallel decodes)')
            else:
                out(tid)


def plan_preflight(m, local, cloud):
    programs = []
    checks = [m['by_id'][t]['run'] for t in local if m['by_id'][t]['kind'] == 't0']
    if 't0' in local or checks:
        preflight.t0(None if 't0' in local else checks)
    for t in local:
        if t == 't1' or t.startswith('t1:'):
            preflight.t1(None if t == 't1' else m['by_id'][t]['run'].removeprefix('--'))
        elif m['by_id'][t]['kind'] == 'unit':
            programs.extend(preflight.unit(t, m['by_id'][t]['run']))
        elif t == 'bare-plans':
            import fresh_station
            if not Path(fresh_station.DEFAULT_BARE).is_dir():
                raise preflight.Refusal(t, 'station bare set missing', 'restore the local bare files on Saga')
    if any(group for _, _, group in programs):
        preflight.tools('unit build', *preflight.BUILD_TOOLS)
    for tier, exe, group in programs:
        if group == 'rehearsal' and exe.name == 'appliance-core':
            preflight.local_core(tier)
            break
    if cloud:
        cloud.preflight()
    return programs


def build_units(programs, env, out=print):
    """One incremental build per source tree, shared across all selected units."""
    groups = {}
    for tier, exe, group in programs:
        if group:
            groups.setdefault(group, {})[exe.name] = tier
    if not groups:
        return
    root = preflight.ROOT
    directory = Path(SUMMARY_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    jobs = env.get('GALE_JOBS')
    with tempfile.NamedTemporaryFile(dir=directory, prefix='unit-build-', suffix='.log',
                                     mode='w+', errors='replace', delete=False) as log:
        def run(*args, build_env=env):
            subprocess.run(args, cwd=root, env=build_env, stdout=log, stderr=subprocess.STDOUT, check=True)

        group = None
        try:
            with (directory / 'unit-build.lock').open('a') as lock:
                test_slot.wait_lock(lock.fileno(), 'unit build')
                for group, targets in groups.items():
                    if group == 'rehearsal':
                        ci = preflight.inputs.Ops()._ci()
                        for name in targets:
                            with guarded_build(env, root, name, jobs or 2, out) as cap:
                                run('scripts/rehearse_sis.sh', f'--build-only={name}', '--core-repo', ci.CORE_REPO,
                                    '--core-ref', ci.DEFAULT_CORE_REF, build_env=dict(env, GALE_JOBS=str(cap)))
                        continue
                    modem = root / 'local/modem-build'
                    src, obj = (root, root / 'build') if group == 'repo' else (
                        root / 'third_party/m110-modem', modem / 'obj')
                    with guarded_build(env, root, ' '.join(sorted(targets)), jobs or 8, out) as cap:
                        run('cmake', '-S', src, '-B', obj)
                        run('cmake', '--build', obj, '--target', *sorted(targets), f'-j{cap}')
                    if group == 'modem':
                        for name, tier in targets.items():
                            source = obj / 'bin' / name
                            preflight.binary(tier, source)
                            run('install', '-D', '-m', '755', source, modem / 'bin' / name)
        except (OSError, subprocess.CalledProcessError) as exc:
            log.seek(0)
            lines = log.read().strip().splitlines() or [str(exc)]
            return group, f'unit build ({log.name}): {lines[0]} ... {lines[-1]}'


def do_run(m, plan, wanted, slot_kind, out=print, runner=None, remote=False, reuse=True, notices=(),
           check_only=False, no_table=False, workers=None):
    steps = [m['by_id'][t]['run'] for t in plan if is_station(m, t)]
    if steps and station_read.ready(steps, out, check_prekey=True):
        return 2
    runner = runner or Runner(m, slot_kind, out)
    if workers is not None:
        runner.env['GALE_UNIT_WORKERS'] = str(workers)
    if no_table:
        runner.env['GALE_NO_TABLE'] = '1'
    started = time.time()
    head = test_slot.clean_commit(REPO) if reusable_targets(m, plan) else None
    reused = reusable_tiers(m, plan, head) if head and reuse else {}
    passed = {tid: (PASS, 0, note) for tid, (_, note) in reused.items()}
    full_plan = plan
    plan = [t for t in plan if t not in reused]
    tables = 't1:station-tables'
    local, distant = split_plan(m, plan, remote)
    cloud_runner = RemoteT1(m, slot_kind, out, env=runner.env) if distant else None
    try:
        programs = plan_preflight(m, local, cloud_runner)
        if needs_slot(m, local, slot_kind):
            preflight.slot('harness')
        if programs and not check_only:
            failure = build_units(programs, runner.env, out)
            if failure:
                failed_group, note = failure
                out(f'FAIL: {note}')
                results = {t: (NOT_RUN, None, '') for t in plan}
                for tier, _, group in programs:
                    if group and failed_group in (None, group):
                        results[tier] = (FAIL, None, note)
                return write_summary(m, full_plan, {**passed, **results}, wanted, time.time() - started)
            for tier, exe, _ in programs:
                preflight.binary(tier, exe)
    except preflight.Refusal as exc:
        out(str(exc))
        return 2
    if check_only:
        return 0
    for message in notices:
        out(message)
    for tid, result in passed.items():
        runner.report(tid, result)
    if tables in local and tables not in plan:
        full_plan = [tables, *full_plan]
    if distant:
        with run_signals(runner), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_local, m, local, wanted, slot_kind, out, runner)
            results = cloud_runner.execute(distant)
            results.update(future.result())
        if 't1' in distant:
            # Match exit_code precedence, retaining the station phase's own row and diagnostics.
            cloud, local_tables = results['t1'], results[tables]
            priority = (FAIL, HARNESS, REFUSED, NOT_RUN, PASS)
            status = min((cloud[0], local_tables[0]), key=priority.index)
            notes = [cloud[2]]
            if local_tables[0] != PASS:
                notes.append(f'{tables} {local_tables[0]}')
            seconds = max((s for s in (cloud[1], local_tables[1]) if s is not None), default=None)
            results['t1'] = (status, seconds, ' | '.join(filter(None, notes)))
            runner.report('t1', results['t1'])
    else:
        with run_signals(runner):
            results = run_local(m, local, wanted, slot_kind, out, runner)
    results.update(passed)
    rc = write_summary(m, full_plan, results, wanted, time.time() - started, commit=head,
                       reused=reused, remote_t1='t1' in distant)
    out(f'harness: exit {rc} in {time.time() - started:.0f} s ({os.path.join(SUMMARY_DIR, "last.txt")})')
    return rc


def parse(argv):
    if not argv:
        raise UsageError(__doc__.strip().split('\n\n')[1])
    cmd, rest = argv[0], argv[1:]
    opt = {'chain': False, 'stations': False, 'slot': 'worker', 'base': None, 'head': None, 'paths': None,
           'names': [], 'json': False}
    opt['workers'] = None
    opt['no_table'] = cmd == 'gate'
    opt['no_reuse'] = False
    opt['remote'] = '--remote' in rest
    if opt['remote']:
        if cmd not in ('plan', 'run', 'gate', 'preflight'):
            raise UsageError('--remote requires plan, preflight, run or gate')
        rest.remove('--remote')
    while rest:
        a = rest.pop(0)
        if a == '--chain':
            opt['chain'] = True
        elif a == '--no-table' and cmd in ('run', 'gate'):
            opt['no_table'] = True
        elif a == '--no-reuse' and cmd in ('run', 'gate'):
            opt['no_reuse'] = True
        elif a == '--unit-workers' and cmd in ('plan', 'run', 'gate', 'preflight'):
            if not rest:
                raise UsageError('--unit-workers takes a value')
            opt['workers'] = unit_workers(rest.pop(0))
        elif a == '--stations':
            opt['stations'] = True
        elif a == '--json':
            opt['json'] = True
        elif a in ('--slot', '--base', '--head'):
            if not rest:
                raise UsageError(f'{a} takes a value')
            opt[a[2:]] = rest.pop(0)
        elif a == '--paths':
            opt['paths'], rest = rest, []
        elif a.startswith('-'):
            raise UsageError(f'no option {a}')
        else:
            opt['names'].append(a)
    if cmd in ('plan', 'run', 'gate', 'preflight'):
        opt['workers'] = opt['workers'] or unit_workers(os.environ.get('GALE_UNIT_WORKERS', UNIT_WORKERS))
        load_limit(os.environ, os.cpu_count() or 1)
    if opt['slot'] not in test_slot.PRIORITY:
        raise UsageError(f'--slot is one of {", ".join(test_slot.PRIORITY)}')
    return cmd, opt


def main(argv=None, out=None):
    out = out or (lambda line: print(line, flush=True))
    previous = {}
    old_tempdir = tempfile.tempdir
    try:
        cmd, opt = parse(sys.argv[1:] if argv is None else argv)
        if 'GALE_DEPLOY_COMMIT' in os.environ and cmd in ('gate', 'run', 'preflight'):
            if (cmd == 'gate' or opt['slot'] != 'worker' or opt['remote'] or not opt['stations']
                    or not opt['names'] or not all(name.startswith('st:') for name in opt['names'])):
                raise UsageError('GALE_DEPLOY_COMMIT is only for explicit station steps, never daily, choice6 or gate')
            try:
                subprocess.run(['git', 'fetch', '-q', '--no-tags', 'saga', '+refs/heads/main:refs/remotes/saga/main'],
                               cwd=REPO, timeout=8, check=True, capture_output=True)
                pin = station_read.deploy_pin(os.environ['GALE_DEPLOY_COMMIT'])
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                raise UsageError(f'pin preflight: {exc}') from None
            out(f'PINNED {pin}')
            opt['no_table'] = opt['no_reuse'] = True
            previous['GALE_DEPLOY_COMMIT'] = os.environ['GALE_DEPLOY_COMMIT']
            os.environ['GALE_DEPLOY_COMMIT'] = pin
        if cmd in ('gate', 'run', 'preflight'):
            scratch = local_scratch(os.environ)
            previous.update({key: os.environ.get(key) for key in ('TMPDIR', 'TMP', 'TEMP')})
            os.environ.update(dict.fromkeys(previous, scratch))
            tempfile.tempdir = scratch
        m = load()
        if cmd == 'check-path-map':
            return check_path_map(m, out)
        if cmd == 'list':
            if opt['json']:
                out(json.dumps({'targets': [{k: t[k] for k in ('id', 'kind', 'needs')} for t in m['targets']],
                                'components': m['components'], 'systems': m['systems']}, indent=1))
                return 0
            for t in m['targets']:
                out(f'{t["id"]:30} {t["kind"]:8}' + (f' needs {", ".join(t["needs"])}' if t['needs'] else ''))
            for kind in ('components', 'systems'):
                for k, v in m[kind].items():
                    out(f'{k:30} {kind[:-1]:8} {" ".join(v)}')
            return 0
        gate_plan = cmd == 'plan' and (opt['paths'] is not None or opt['base'])
        if gate_plan and opt['names']:
            raise UsageError('plan takes names or changed paths')
        if cmd in ('plan', 'run', 'preflight') and not gate_plan:
            notices = []
            if not opt['names']:
                raise UsageError(f'{cmd}: name a target, component or system')
            plan = expand(m, opt['names'], opt['chain'])
            if 'st:first-send-live' in plan:
                raise UsageError(FIRST_SEND_NOTE + ' Use scripts/test-menu.sh first-send-live --station gangleri|har')
            if {'daily', 'choice6'}.intersection(opt['names']):
                (out if cmd == 'plan' else notices.append)('SKIP: ' + FIRST_SEND_NOTE)
            st = [t for t in plan if is_station(m, t)]
            if 'GALE_DEPLOY_COMMIT' in previous and st != plan:
                raise UsageError('GALE_DEPLOY_COMMIT cannot run bench dependencies')
            if st and not opt['stations']:
                if len(st) == len(plan) or any(n in m['by_id'] and is_station(m, n) for n in opt['names']):
                    raise UsageError(f'{", ".join(st)} run on the stations: give --stations (station runs are '
                                     f'Alex\'s and Tyr\'s)')
                (out if cmd == 'plan' else notices.append)(f'station targets left for the stations (--stations): {" ".join(st)}')
                plan = [t for t in plan if t not in st]
            if cmd == 'plan':
                show_plan(m, plan, opt['remote'], out, opt['workers'])
                return 0
            return do_run(m, plan, opt['names'], opt['slot'], out, remote=opt['remote'], reuse=not opt['no_reuse'],
                          notices=notices, check_only=cmd == 'preflight', no_table=opt['no_table'], workers=opt['workers'])
        if cmd in ('select', 'gate') or gate_plan:
            if opt['paths'] is not None:
                changed = opt['paths']
            elif opt['base']:
                changed = changed_paths(opt['base'], opt['head'])
            else:
                raise UsageError(f'{cmd}: give --base REF or --paths FILE...')
            picked, unmapped = select(m, changed, opt['stations'])
            notices = []
            announce = notices.append if cmd == 'gate' and picked else out
            every_paths = [glob_re(p) for p in m.get('run_everything', [])]
            for p in changed:
                if any(pattern.match(p) for pattern in every_paths):
                    announce(f'run_everything: {p} (runs everything)')
            for p in unmapped:
                announce(f'unmapped: {p} (adds t0 and t1)')
            if 'st:first-send-live' in picked:
                announce('SKIP: ' + FIRST_SEND_NOTE)
                picked.remove('st:first-send-live')
            left = [t for t in picked if is_station(m, t) and not opt['stations']]
            picked = [t for t in picked if t not in left]
            if left:
                announce(f'station targets left for the stations (--stations): {" ".join(left)}')
            if cmd == 'select':
                for t in picked:
                    out(t)
                return 0
            if not picked:
                out('harness: no target tests these paths; exit 0')
                return 0
            plan = expand(m, picked, opt['stations'])
            if gate_plan:
                show_plan(m, plan, opt['remote'], out, opt['workers'])
                return 0
            return do_run(m, plan, picked, opt['slot'], out, remote=opt['remote'],
                          reuse=not opt['no_reuse'] and opt['head'] in (None, 'HEAD'), notices=notices,
                          no_table=opt['no_table'], workers=opt['workers'])
        raise UsageError(f'no command {cmd}: list, plan, preflight, run, select, gate, check-path-map')
    except KeyboardInterrupt as e:
        out('harness: interrupted')
        return 128 + (e.args[0] if e.args else signal.SIGINT)
    except preflight.Refusal as exc:
        out(str(exc))
        return 2
    except UsageError as e:
        out(f'REFUSED: harness: {e}: check arguments with harness.py list')
        return 2

    finally:
        tempfile.tempdir = old_tempdir
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def terminate(signum, frame):
    raise KeyboardInterrupt(signum)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    sys.exit(main())
