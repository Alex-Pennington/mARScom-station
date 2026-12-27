#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""One small result file for each run, sent to one git repository (docs/harness.md, "Run records").

    run_record.py show [N]     the newest N runs in the results repository (default 20)
        --json                 the full records, for a program
        --open                 only the runs that started and gave no result
        --suite COMMIT         only the runs of this suite commit
    run_record.py verify RUN   check a run of this checkout: the receipt, the pins and each file of its evidence
    run_record.py send         send the records that wait on this computer
    run_record.py where        the results repository that this computer uses

The runners write the records: tools/harness.py, and tools/leg_stop.py for a menu run. A record holds ids, exit codes
and times. It has no free text, so no call, frequency, address or failure reason can be in it: the log has those.

Results repository: MARSCOM_RESULTS (a path or a git address, or "off"), else mARScom-results.git in the folder of the
bare repositories (MARSCOM_BARE_REPOS, default /opt/repos) when it is there. With neither, records stay on this
computer.

MARSCOM_AGENT names who runs the test (for example "agent-2"). It is optional.

A run is sent when it starts, as STARTED, and again with its result. STARTED says only that a run began. The computer
can have stopped since, so it does not say that a test runs now, and it reserves nothing: only the station lock
decides who can use a station. No program reads the records to decide something.

Which release was tested: a record holds the ids of the paired release and the component pins, from the receipt that
prepare-suite.sh puts beside the station checkout. "tied" is true only when the checkout was exactly that release at
the start and at the end of the run, false when it was not, and null with no receipt.

The evidence stays on this computer, because a log can hold calls and frequencies: local/test-results/runs/RUN/ has
the record, a list of each result file and log that the run wrote, and a copy of the text files that the next run
replaces. The list has the sha256 of a text result only. Each other file, so each recording, is listed by size and time
and is never opened. The record has the sha256 of that list.

A record that cannot be written or sent prints a line. It never changes the result of a run.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

REPO = Path(__file__).resolve().parents[1]
SPOOL = REPO / 'local/test-results/runs'
PARENT = 'MARSCOM_RUN'      # the run that started this one. Only a run without a parent sends
SEND_S = 6                  # the most time that the send of a result can take
START_S = 3                 # and the send at the start, which the run waits for. Both together: 10 s or less
# The only files whose content is read for the evidence. A recording must never be hashed (Alex), also one that lies in
# a result folder by accident, so each other file is known by its name, size and time of change and is never opened.
TEXT = {'.log', '.txt', '.json', '.jsonl', '.md', '.out', '.err'}
# The folders in local/ that a run writes: the results, the menu logs and the folders of the T6 steps.
EVIDENCE = ('test-results', 'test-menu', 'fresh', 'prekey', '*-leg')
RESULTS = {0: 'PASS', 1: 'FAIL', 2: 'REFUSED', 3: 'UNKNOWN', 4: 'NOT APPLICABLE', 5: 'HARNESS', 130: 'STOPPED',
           129: 'STOPPED', 143: 'STOPPED'}
STEP_RESULTS = {'PASS', 'FAIL', 'REFUSED', 'UNKNOWN', 'NOT APPLICABLE', 'HARNESS', 'NOT RUN', 'STOPPED'}
RUN_ID = re.compile(r'[0-9a-f]{32}')
COMMIT = re.compile(r'[0-9a-f]{7,64}')      # a person can give the pinned commit in its short form
NAME = re.compile(r'[a-z0-9][a-z0-9:_.-]{0,79}')
FIELDS = {'version', 'run', 'parent', 'kind', 'started', 'ended', 'seconds', 'exit', 'result', 'suite', 'clean',
          'pinned', 'agent', 'steps', 'receipt', 'pins', 'tied', 'evidence'}
STEP_FIELDS = {'id', 'result', 'exit', 'seconds'}
RELEASE = ('commit', 'tree', 'base', 'core_commit', 'core_tree', 'core_base')
SHA1, SHA256 = re.compile(r'[0-9a-f]{40}'), re.compile(r'[0-9a-f]{64}')
# The forms of a call sign, a frequency and a network address. A step name read from a log can only be a fixed label,
# and this is the second guard on it. A value that matches is withheld; it never changes the run.
UNSAFE = re.compile(r'(?<![a-z0-9])(?:[a-z]{1,4}\d{1,4}[a-z]{1,4}|[a-z]{2,4}\d{2,4}|\d[a-z]{1,4}\d{1,4}[a-z]{0,4}|'
                    r'\d{4,}[.-]\d+|\d{1,3}\.\d{3,}|\d{6,}|\d+(?:\.\d+)?[ _-]*[mkg]?hz|'
                    r'\d{1,3}(?:[._-]\d{1,3}){3})(?![a-z0-9])|'
                    r'(?<![a-z0-9:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![a-z0-9:])')
# An agent name is free text of a person, so a mail or host address in it is withheld also.
HOST = re.compile(r'@|[a-z0-9-]+\.(?:[a-z0-9-]+\.)*[a-z]{2,}')


def utc():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def result_of(code):
    return RESULTS.get(code, 'HARNESS')


def git(*args, cwd=None, deadline=None):
    """The output of git. It asks nothing, and with a deadline its whole process group ends there."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_SSH_COMMAND=os.environ.get('GIT_SSH_COMMAND')
               or 'ssh -o BatchMode=yes -o ConnectTimeout=5')
    cmd = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', '-c', 'gc.auto=0', *map(str, args)]
    p = subprocess.Popen(cmd, cwd=cwd, env=env, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = p.communicate(timeout=None if deadline is None else max(.1, deadline - time.monotonic()))
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise
    if p.returncode:
        raise subprocess.CalledProcessError(p.returncode, cmd, out, err)
    return out.strip()


def started_at(pid):
    """The kernel's start time of a process, so that a reused process number is not taken for the run."""
    try:
        return Path(f'/proc/{pid}/stat').read_text().rpartition(')')[2].split()[19]
    except (OSError, IndexError):
        return None


def validate(doc):
    """Refuse a record with any other field, or with a value that is not an id, a code or a time."""
    def number(value):
        return value is None or (type(value) in (int, float) and value >= 0)

    def code(value):
        return value is None or (type(value) is int and 0 <= value <= 255)

    ok = (isinstance(doc, dict) and set(doc) == FIELDS and doc['version'] == 1
          and RUN_ID.fullmatch(doc['run']) and (doc['parent'] is None or RUN_ID.fullmatch(doc['parent']))
          and NAME.fullmatch(doc['kind']) and doc['result'] in STEP_RESULTS | {'STARTED'} and code(doc['exit'])
          and (doc['result'] == 'STARTED') == (doc['ended'] is None and doc['exit'] is None)
          and (doc['agent'] is None or NAME.fullmatch(doc['agent']))
          and number(doc['seconds']) and doc['clean'] in (True, False, None)
          and all(doc[k] is None or COMMIT.fullmatch(doc[k]) for k in ('suite', 'pinned'))
          and all(doc[k] is None or dt.datetime.strptime(doc[k], '%Y-%m-%dT%H:%M:%SZ') for k in ('started', 'ended'))
          and doc['started'] and (doc['steps'] is None or isinstance(doc['steps'], list)))
    ok = ok and all(isinstance(s, dict) and set(s) == STEP_FIELDS and NAME.fullmatch(s['id'])
                    and s['result'] in STEP_RESULTS and code(s['exit']) and number(s['seconds'])
                    for s in doc['steps'] or [])
    ok = ok and doc['tied'] in (True, False, None) and (doc['receipt'] is None) == (doc['pins'] is None)
    if ok and doc['receipt'] is not None:
        r, pins = doc['receipt'], doc['pins']
        ok = (set(r) == {*RELEASE, 'sha256', 'pins_sha256'} and all(SHA1.fullmatch(r[k]) for k in RELEASE)
              and SHA256.fullmatch(r['sha256']) and SHA256.fullmatch(r['pins_sha256'])
              and all(re.fullmatch('mARScom-[a-z]+', k) and SHA1.fullmatch(v) for k, v in pins.items()))
    if ok and doc['evidence'] is not None:
        e = doc['evidence']
        ok = (set(e) == {'files', 'bytes', 'sha256'} and SHA256.fullmatch(e['sha256'])
              and all(type(e[k]) is int and e[k] >= 0 for k in ('files', 'bytes')))
    if not ok:
        raise ValueError('invalid run record')
    return doc


def sha256(path):
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def stamp(path):
    """What the evidence keeps of a file that must not be opened."""
    st = path.stat()
    return f'stat:{st.st_size}:{st.st_mtime_ns}'


@contextlib.contextmanager
def interruptible():
    """A Ctrl-C, SIGTERM or SIGHUP ends the record work here, and not the program: the run has its result, and its exit
    code stays. The handlers of the caller come back."""
    def stop(sig, frame):
        raise KeyboardInterrupt(sig)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        with contextlib.suppress(KeyboardInterrupt):
            yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)


def receipt(repo):
    """(receipt, pins) of the paired release beside the station checkout; (None, None) when there is none."""
    at = Path(repo).parent
    try:
        raw, pins = (at / 'station-candidate.json').read_bytes(), (at / 'station-pins.txt').read_bytes()
    except FileNotFoundError:
        return None, None
    data = json.loads(raw)
    return (dict({k: data[k] for k in RELEASE}, sha256=hashlib.sha256(raw).hexdigest(),
                 pins_sha256=data['station-pins.txt']),
            dict(line.split() for line in pins.decode().splitlines()))


def is_release(repo, release):
    """The checkout and its core are clean and are exactly the commits, trees and parents of the receipt."""
    repo, deadline = Path(repo), time.monotonic() + 20
    if sha256(repo.parent / 'station-pins.txt') != release['pins_sha256']:
        return False
    for root, prefix in ((repo, ''), (repo.parent / 'station-core/P', 'core_')):
        def ask(*args):
            return git('--no-optional-locks', '--no-replace-objects', *args, cwd=root, deadline=deadline)
        if (ask('rev-list', '--parents', '-1', 'HEAD').split() != [release[prefix + 'commit'], release[prefix + 'base']]
                or ask('rev-parse', 'HEAD^{tree}') != release[prefix + 'tree']
                or ask('status', '--porcelain', '--untracked-files=normal')):
            return False
    return True


class Run:
    """One run. The file is written at the start and after each step, so a run that dies leaves what it did."""

    def __init__(self, kind, names=(), spool=None, env=None, repo=None, logs=None):
        self.repo, self.span = Path(repo or REPO).resolve(), [time.time(), None]
        self.logs = [Path(p).resolve() for p in logs] if logs else None
        env = os.environ if env is None else env
        self.names = [(re.compile(rf'(?<![a-z0-9]){re.escape(n.lower())}(?![a-z0-9])'), chr(ord('a') + i))
                      for i, n in enumerate(names)]
        self.lock = threading.Lock()
        self.began = time.monotonic()
        parent = env.get(PARENT) or None
        head = clean = None
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            deadline = time.monotonic() + 10
            head = git('rev-parse', 'HEAD', cwd=self.repo, deadline=deadline)
            clean = not git('status', '--porcelain', '--untracked-files=no', cwd=self.repo, deadline=deadline)
        release = pins = tied = None
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            release, pins = receipt(self.repo)
        pinned = (env.get('GALE_DEPLOY_COMMIT') or '').lower()
        self.doc = dict(version=1, run=uuid.uuid4().hex, parent=parent if parent and RUN_ID.fullmatch(parent) else None,
                        kind=self.name(kind), started=utc(), ended=None, seconds=None, exit=None, result='STARTED',
                        suite=head, clean=clean, pinned=pinned if COMMIT.fullmatch(pinned) else None,
                        agent=self.agent(env.get('MARSCOM_AGENT')), steps=[],
                        receipt=release, pins=pins, tied=tied, evidence=None)
        self.doc['tied'] = self.tied()
        self.path = Path(spool or SPOOL).resolve() / (self.doc['run'] + '.json')
        self.process = [os.getpid(), started_at(os.getpid())]
        self.write()

    @property
    def id(self):
        return self.doc['run']

    def name(self, text):
        """The id of a step or a kind: the station names given to this run become a, b, ..."""
        text = str(text).lower()
        for rx, letter in self.names:
            text = rx.sub(letter, text)
        text = re.sub(r'[^a-z0-9:_.-]+', '-', text).strip('-:_.')[:80]
        return text if NAME.fullmatch(text) else 'unnamed'

    def agent(self, text):
        if not text:
            return None
        name, raw = self.name(text), str(text).lower()
        return 'withheld' if UNSAFE.search(raw) or HOST.search(raw) or UNSAFE.search(name) else name

    def tied(self):
        if self.doc['receipt'] is None:
            return None
        try:
            return is_release(self.repo, self.doc['receipt'])
        except (OSError, subprocess.SubprocessError):
            return False

    def alone(self):
        """No other run of this checkout overlapped this one, so what was written since the start is of this run. The
        runs that this one started, and the run that started this one, are the same test."""
        docs = {}
        for path in [*self.path.parent.glob('*.json'), *self.path.parent.glob('*/run.json')]:
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                doc = json.loads(path.read_text())
                docs[doc['run']] = doc

        def root(run):
            seen = set()
            while run in docs and docs[run]['parent'] and run not in seen:
                seen.add(run)
                run = docs[run]['parent']
            return run

        def overlaps(doc):
            began, ended = doc['span']
            if ended is not None:
                return ended > self.span[0]
            pid, born = doc['process']
            return began > self.span[0] or (born is not None and started_at(pid) == born)
        mine = root(self.id)
        return not any(root(run) != mine and overlaps(doc) for run, doc in docs.items())

    def keep(self):
        """Keep the evidence of this run: the list of its files, and a copy of each last.* text file. A text result is
        listed with its sha256, each other file with its size and time of change, and is never opened."""
        if not self.alone():
            return None
        home = self.path.with_suffix('')
        home.mkdir(parents=True, exist_ok=True)
        lines, size = [], 0
        local = self.repo / 'local'
        for base in self.logs or [p for pattern in EVIDENCE for p in sorted(local.glob(pattern))]:
            for path in sorted(base.rglob('*')):
                if (self.path.parent in path.parents or path.is_symlink() or not path.is_file()
                        or path.stat().st_mtime < self.span[0] - .02 or path.suffix == '.lock'):
                    continue
                text = path.suffix.lower() in TEXT
                if text and path.name.startswith('last.'):      # the next run replaces it
                    copy = home / path.relative_to(base.parent)
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    path = Path(shutil.copy2(path, copy))
                size += path.stat().st_size
                lines.append(f'{sha256(path) if text else stamp(path)}  {os.path.relpath(path, self.repo)}\n')
        manifest = home / 'evidence.sha256'
        manifest.write_text(''.join(lines))
        return dict(files=len(lines), bytes=size, sha256=sha256(manifest))

    def write(self):
        validate(self.doc)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.new')
        tmp.write_text(json.dumps(dict(self.doc, process=self.process, span=self.span), indent=1) + '\n')
        os.replace(tmp, self.path)

    def step(self, name, result, seconds=None, code=None):
        """One step that ended. A second result of the same step replaces the first."""
        with self.lock:
            row = dict(id=self.name(name), result=result, exit=code, seconds=seconds)
            steps = self.doc['steps'] = [s for s in self.doc['steps'] or [] if s['id'] != row['id']]
            steps.append(row)
            self.write()

    def end(self, code, steps=None, known=True):
        """The run ended. steps replaces the list. known=False: the steps cannot be read, which is not "no steps"."""
        with interruptible(), self.lock:
            code = 128 - code if code < 0 else code
            self.span[1] = time.time()
            self.doc.update(ended=utc(), seconds=round(time.monotonic() - self.began, 1), exit=code,
                            result=result_of(code))
            if steps is not None:
                self.doc['steps'] = [dict(id=self.name(n), result=r, exit=c, seconds=s) for n, r, c, s in steps]
            elif not known:
                self.doc['steps'] = None
            self.write()        # first, so that a fault below cannot lose the result
            if self.doc['tied']:
                self.doc['tied'] = self.tied()
            self.doc['evidence'] = self.keep()
            self.write()
            home = self.path.with_suffix('')
            home.mkdir(parents=True, exist_ok=True)
            (home / 'run.json').write_text(json.dumps(dict(self.doc, span=self.span), indent=1) + '\n')


# Nothing is recorded until a runner is started as a program. A test that imports a runner writes and sends nothing.
enabled = False
started = False     # this process started a run or a gate, so it sends at its end


def note(line):
    """A line of the record. Never on stdout: a program reads that."""
    print(line, file=sys.stderr, flush=True)


@contextlib.contextmanager
def quiet(out):
    """A fault of the record is one line. It is never a fault of the run."""
    try:
        yield
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        detail = (getattr(exc, 'stderr', None) or '').strip().splitlines()
        out(f'run record: {type(exc).__name__}: {detail[-1] if detail else exc}; the result of the run does not change')


def start(kind, names=(), out=print):
    global started
    if enabled:
        started = True
        with quiet(out):
            run = Run(kind, names)
            send(out, running=True)
            return run
    return None


# --- a menu run --------------------------------------------------------------------------------------------------

OUTCOME = re.compile(r'(?:soak )?(?P<label>[^:].*?): (?:(?P<code>\d+|-): )?(?P<outcome>exit \d+|t\d exit \d+|not run|NOT RUN|'
                     r'refused|no hold attempted).*')


def menu_steps(text):
    """(name, result, exit, seconds) of each line of the last "== steps" list of a menu log; None with no list.

    Only the name and the code are read. The rest of the line can hold a reason, and is left in the log.
    """
    parts = re.split(r'(?m)^(?:soak )?== steps.*\n', text)
    if len(parts) < 2:
        return None
    rows, seen = [], {}
    for line in parts[-1].splitlines():
        m = OUTCOME.fullmatch(line.rstrip())
        if not m:
            continue
        label = re.split(r'[(,]', m['label'])[0].strip(' -')
        # "t0 exit 0, t1 exit 1" is one line of two codes: the first that is not 0 counts.
        said = line[m.start('outcome'):]
        codes = [int(c) for c in re.findall(r'\bexit (\d+)', said if said.startswith('t') else m['outcome'])]
        code = next((c for c in codes if c), codes[0] if codes else None)
        if m['code'] and m['code'] != '-':
            code = int(m['code'])
        if m['outcome'].startswith('refused') and code is None:
            code = 2
        if not label or UNSAFE.search(label.lower()):
            label = 'withheld'
        seen[label] = seen.get(label, 0) + 1     # one row for each line: a later PASS must not replace a FAIL
        if seen[label] > 1:
            label = f'{label} {seen[label]}'
        if m['outcome'] in ('not run', 'NOT RUN', 'no hold attempted'):
            rows.append((label, 'NOT RUN', None, None))
        else:
            rows.append((label, result_of(code), code if code is None or code <= 255 else 255, None))
    return rows


class Menu:
    """A menu run as its supervisor sees it (tools/leg_stop.py): the choice, the exit code and the menu's own log."""

    def __init__(self, command, names=(), out=print):
        self.logs = REPO / 'local/test-menu'
        self.out = out
        after = next((command[i + 1:] for i, a in enumerate(command) if a.endswith('test-menu.sh')), [])
        self.choice = after[0] if after and NAME.fullmatch(after[0]) else 'menu'
        self.before = self.listing()
        self.run = start('menu:' + self.choice, names, out)

    def listing(self):
        return set(self.logs.glob('*.log')) if self.logs.is_dir() else set()

    def env(self):
        return {PARENT: self.run.id} if self.run else {}

    def end(self, code):
        if not self.run:
            return code
        with quiet(self.out):
            new = [p for p in self.listing() - self.before]
            # Two new logs: another menu of this checkout ran, and a guess could give this run its steps.
            steps = menu_steps(new[0].read_text(errors='replace')) if len(new) == 1 else None
            self.run.end(code, steps, known=steps is not None)
        with interruptible():
            send(self.out)
        return code


# --- sending -----------------------------------------------------------------------------------------------------

def address(env=None):
    env = os.environ if env is None else env
    if env.get('MARSCOM_RESULTS'):
        return None if env['MARSCOM_RESULTS'] == 'off' else env['MARSCOM_RESULTS']
    bare = Path(env.get('MARSCOM_BARE_REPOS') or '/opt/repos') / 'mARScom-results.git'
    return str(bare) if bare.is_dir() else None


def waiting(spool, running=False):
    """{file: record} of the runs that ended, and with running also of the others. A run whose process is gone ended
    without a result: UNKNOWN, exit 3."""
    ready = {}
    for path in sorted(Path(spool).glob('*.json')):
        try:
            doc = json.loads(path.read_text())
            pid, born = doc.pop('process')
            doc.pop('span', None)     # the exact times are only for alone()
            if doc['ended'] is None:
                if born is None or started_at(pid) != born:
                    doc.update(exit=3, result='UNKNOWN')
                elif not running:
                    continue
            validate(doc)
            if path.stem != doc['run']:
                raise ValueError('wrong name')
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            with contextlib.suppress(OSError):
                path.rename(path.with_suffix('.bad'))    # kept for a person, and it cannot hold up the others
            continue
        ready[path] = doc
    return ready


def place(doc):
    return Path('runs') / doc['started'][:4] / doc['started'][5:7] / f'{doc["started"].replace(":", "")}-{doc["run"]}.json'


def tip(tree, where, deadline):
    """Fetch the results. False for a new repository with no main yet."""
    if not git('ls-remote', where, 'refs/heads/main', cwd=tree, deadline=deadline):
        return False
    git('fetch', '-q', '--no-tags', '--depth=1', where, 'refs/heads/main', cwd=tree, deadline=deadline)
    return True


def scratch(spool):
    """A folder for a git tree under the run spool, so that nothing is made in the temp folder."""
    Path(spool).mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix='run-record-', dir=spool)


def push(where, docs, deadline, spool):
    """Add the records in one commit on the tip of main. Each has its own name, so two computers never conflict."""
    with scratch(spool) as tree:
        git('init', '-q', tree, deadline=deadline)
        pause = .2
        while True:
            if tip(tree, where, deadline):
                git('checkout', '-q', '-f', '--detach', 'FETCH_HEAD', cwd=tree, deadline=deadline)
            else:
                git('checkout', '-q', '--orphan', 'first', cwd=tree, deadline=deadline)
            for doc in docs:
                path = Path(tree) / place(doc)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(validate(doc), indent=1) + '\n')
            git('add', '-A', '--', 'runs', cwd=tree, deadline=deadline)
            if not git('status', '--porcelain', cwd=tree, deadline=deadline):
                return      # an earlier send arrived and its answer was lost
            git('-c', 'user.name=mARScom harness', '-c', 'user.email=harness@localhost', 'commit', '-q', '-m',
                f'{len(docs)} run record{"s" if len(docs) != 1 else ""}', cwd=tree, deadline=deadline)
            try:
                git('push', '-q', where, 'HEAD:refs/heads/main', cwd=tree, deadline=deadline)
                return
            except subprocess.CalledProcessError as exc:
                # Another computer was first: take its tip and try again. Any other refusal is a fault to show.
                if not re.search(r'fetch first|non-fast-forward|cannot lock ref|incorrect old value|failed to update ref',
                                 exc.stderr or '') or time.monotonic() + pause >= deadline:
                    raise
            time.sleep(pause * random.uniform(.5, 1.5))     # so that computers do not try again together
            pause = min(pause * 1.5, 2)


def send(out=print, spool=None, env=None, running=False):
    """Send what waits, and drop each record only after it arrived. True when nothing is left to send. running: the
    send at the start of a run, in a short time and with no word when all is well."""
    env = os.environ if env is None else env
    spool = Path(spool or SPOOL)
    if env.get(PARENT) or not spool.is_dir():
        return True             # the run that started this one sends for both
    sent = False
    with quiet(out):
        with open(spool / 'send.lock', 'a') as lock:
            deadline = time.monotonic() + (START_S if running else SEND_S)
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('another send of this checkout is still busy') from None
                    time.sleep(.1)
            ready = waiting(spool, running)
            if not ready:
                return True
            where = address(env)
            if not where:
                if running:
                    return False        # said one time, at the end
                out(f'run record: {len(ready)} kept in {spool}: no results repository on this computer')
                return False
            push(where, list(ready.values()), deadline, spool.resolve())
            for path, doc in ready.items():
                if doc['result'] != 'STARTED':
                    path.unlink(missing_ok=True)
            sent = True
            if not running:
                out(f'run record: {len(ready)} sent')
    if not sent:
        out(f'run record: not sent, kept in {spool} for the next run')
    return sent


# --- reading -----------------------------------------------------------------------------------------------------

def read(where, out, spool=None):
    """(the records, newest first; False when a file could not be read)."""
    whole, docs = True, []
    with scratch(Path(spool or SPOOL).resolve()) as tree:
        deadline = time.monotonic() + 60
        git('init', '-q', tree, deadline=deadline)
        if tip(tree, where, deadline):
            git('checkout', '-q', '--detach', 'FETCH_HEAD', cwd=tree, deadline=deadline)
            for path in sorted(Path(tree).glob('runs/*/*/*.json'), key=lambda p: p.name, reverse=True):
                try:
                    docs.append(validate(json.loads(path.read_text())))
                except (OSError, ValueError, KeyError, TypeError):
                    out(f'run record: cannot read {path.name}')
                    whole = False
    return docs, whole


TIED = {True: 'exact release', False: 'NOT THE RELEASE', None: 'no receipt'}


def line_of(doc):
    steps = doc['steps']
    bad = [f'{s["id"]} {s["result"]}' for s in steps or [] if s['result'] != 'PASS']
    took = f'{doc["seconds"]:.0f} s, ' if doc['seconds'] is not None else ''
    if doc['result'] == 'STARTED':
        said = 'no result was sent; this does not say that it runs now'
    else:
        said = 'steps not known' if steps is None else f'{len(steps) - len(bad)}/{len(steps)} steps passed'
    return (f'{doc["started"]}  {doc["result"]:14} {doc["kind"]:18} {(doc["suite"] or "?")[:12]}  '
            f'{doc["agent"] or "-"}  {TIED[doc["tied"]]}, {took}{said}' + (f': {", ".join(bad)}' if bad else ''))


def show(count=20, as_json=False, unfinished=False, suite=None, out=print):
    """Faults go to stderr, so that the output of --json is always JSON."""
    def fault(line):
        print(line, file=sys.stderr)

    where = address()
    if not where:
        fault('run record: no results repository on this computer: set MARSCOM_RESULTS')
        return 2
    try:
        docs, whole = read(where, fault)
    except (OSError, subprocess.SubprocessError) as exc:
        fault(f'run record: cannot read the results: {(getattr(exc, "stderr", None) or str(exc)).strip()}')
        return 3
    docs = [d for d in docs if (not unfinished or d['result'] == 'STARTED')
            and (not suite or (d['suite'] or '').startswith(suite.lower()))][:count]
    if as_json:
        out(json.dumps(docs, indent=1))
    else:
        for doc in docs:
            out(line_of(doc))
        if not docs:
            out('no such run is recorded')
    return 0 if whole else 3


def verify(run, spool=None, repo=None, out=print):
    """0 when the run was of the exact release that is here now, its record is the one in the results repository, and
    its evidence is complete and not changed. 1 when one of these is not so."""
    repo, home = Path(repo or REPO), Path(spool or SPOOL) / run
    if not RUN_ID.fullmatch(run) or not (home / 'run.json').is_file():
        out('run record: no such run was done in this checkout')
        return 2
    rows = []
    try:
        doc = json.loads((home / 'run.json').read_text())
        doc.pop('span', None)
        validate(doc)
        where = address()
        sent = next((d for d in read(where, out, home.parent)[0] if d['run'] == run), None) if where else None
        rows.append(('record in the results repository', sent == doc))
        here, pins = receipt(repo)
        same = here is not None and (here, pins) == (doc['receipt'], doc['pins'])
        rows.append(('receipt and pins are the ones here', same))
        rows.append(('exact release during the run', doc['tied'] is True))
        rows.append(('exact release now', here is not None and is_release(repo, here)))
        kept = doc['evidence']
        rows.append(('list of the evidence', kept is not None and sha256(home / 'evidence.sha256') == kept['sha256']))
        bad = files = 0
        for line in (home / 'evidence.sha256').read_text().splitlines() if kept else ():
            digest, _, name = line.partition('  ')
            files += 1
            now = stamp if digest.startswith('stat:') else sha256      # a file that was not opened stays not opened
            if not (repo / name).is_file() or now(repo / name) != digest:
                out(f'missing or changed: {name}')
                bad += 1
        rows.append((f'{files - bad} of {files} evidence files', files > 0 and not bad))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        out(f'run record: cannot check: {(getattr(exc, "stderr", None) or str(exc)).strip()}')
        return 3
    for name, ok in rows:
        out(f'{"PASS" if ok else "FAIL"}  {name}')
    return 0 if all(ok for _, ok in rows) else 1


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('show')
    s.add_argument('count', nargs='?', type=int, default=20)
    s.add_argument('--json', action='store_true')
    s.add_argument('--open', action='store_true')
    s.add_argument('--suite', metavar='COMMIT')
    sub.add_parser('verify').add_argument('run')
    sub.add_parser('send')
    sub.add_parser('where')
    a = p.parse_args(argv)
    if a.cmd == 'send':
        return 0 if send() else 3
    if a.cmd == 'verify':
        return verify(a.run)
    if a.cmd == 'where':
        print(address() or 'none: records stay on this computer')
        return 0
    if a.count < 1:
        p.error('the count is 1 or more')
    return show(a.count, a.json, a.open, a.suite)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
