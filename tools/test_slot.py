#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Host-wide test slot for saga's bench tiers (T0, T1), and the station lock for station legs (Alex, 2026-12-11: a bench
run never holds up air time). Use 'status' to show the holder and queue."""
import argparse
import contextlib
import ctypes
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

PRIORITY = {'choice6': 1, 'gate': 2, 'worker': 3}
SLOT_FD = 'GALE_TEST_SLOT_FD'
STATION_FD = 'GALE_STATION_LOCK_FD'


# A parent-death signal reaches only the immediate child. A supervisor
# receives it and kills the separate process group owned by the command.
_PR_SET_PDEATHSIG = 1
_PR_SET_CHILD_SUBREAPER = 36
_prctl = ctypes.CDLL(None, use_errno=True).prctl


def kill_group(pid):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


def start_command(command, *, pass_fds=(), **kwargs):
    parent = os.getpid()

    def arm_parent_death():
        if _prctl(_PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0):
            os._exit(125)
        if os.getppid() != parent:
            os._exit(125)

    fds = ','.join(map(str, pass_fds))
    return subprocess.Popen([sys.executable, '-I', os.path.abspath(__file__), '_supervise',
                             str(parent), fds, *command], start_new_session=True,
                            pass_fds=pass_fds, preexec_fn=arm_parent_death, **kwargs)


def reap_descendants():
    # A descendant can start a separate session (agent_walk does this).
    # Once its parent dies, the subreaper adopts it regardless of session.
    pid = os.getpid()
    children = Path(f'/proc/{pid}/task/{pid}/children')
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG) != (0, 0):
                continue
        except ChildProcessError:
            return
        try:
            adopted = children.read_text().split()
        except FileNotFoundError:
            # Kernels without CONFIG_CHECKPOINT_RESTORE omit task/children.
            # This single-threaded subreaper alone waits on its children.
            # Their PIDs cannot be recycled before our next waitpid.
            adopted = []
            for status in Path('/proc').glob('[0-9]*/status'):
                try:
                    fields = status.read_bytes().splitlines()
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
                if any(line.split() == [b'PPid:', str(pid).encode()] for line in fields):
                    adopted.append(status.parent.name)
        for descendant in adopted:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(descendant), signal.SIGKILL)
        time.sleep(0.01)


def supervise(parent, fds, command):
    child = None
    stopping = False
    t1 = len(command) >= 4 and Path(command[2]).name == 'agent_walk.py' and command[3] == 't1'
    menu = any(Path(arg).name == 'test-menu.sh' for arg in command[:2])

    def stop_child():
        if t1 or menu:
            # Only the leader. Let agent_walk finish its systemd transaction
            # and Stand.close(), or the menu unkey, reap legs and verify PTT.
            signal.alarm(150)  # longest stand transaction is a 120 s try-restart
            with contextlib.suppress(ProcessLookupError):
                os.kill(child.pid, signal.SIGTERM)
        else:
            kill_group(child.pid)

    def stop(signum, frame):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        if child is not None:
            stop_child()

    if t1 or menu:
        signal.signal(signal.SIGALRM, lambda *_: kill_group(child.pid))
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, stop)
    # If the parent died before the handlers were installed, there is no
    # command to clean up yet.
    if os.getppid() != parent:
        return 125
    if _prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "could not become a child subreaper")
    child = subprocess.Popen(command, process_group=0,
                             pass_fds=tuple(int(fd) for fd in fds.split(',') if fd))
    try:
        if stopping:
            stop_child()
        # Reap adopted exits while the command runs. Otherwise they show
        # up as zombies to test cases that check whether a process is gone.
        while True:
            pid, status = os.waitpid(-1, 0)
            if pid == child.pid:
                rc = child.returncode = os.waitstatus_to_exitcode(status)
                break
    finally:
        if t1 or menu:
            signal.alarm(0)
        kill_group(child.pid)
        reap_descendants()
    if t1 and rc < 0:
        stop_dead_rt_units(owner=child.pid)
    if rc < 0:
        if -rc not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-rc, signal.SIG_DFL)
        os.kill(os.getpid(), -rc)
    return rc


def stop_command(process):
    process.terminate()
    process.wait()


def run_command(command, fd, fd_var):
    env = dict(os.environ, **{fd_var: str(fd)})
    process = start_command(command, env=env, pass_fds=(fd,))
    try:
        rc = process.wait()
        return rc if rc >= 0 else 128 - rc
    finally:
        stop_command(process)


def lock_holders(fd):
    stat = os.fstat(fd)
    device = (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino)

    def matches(fields):
        try:
            return fields[0] == 'FLOCK' and tuple(
                int(part, base) for part, base in zip(fields[4].split(':'), (16, 16, 10))
            ) == device
        except (IndexError, ValueError):
            return False

    holders = set()
    for line in Path('/proc/locks').read_text().splitlines():
        fields = line.split()[1:]
        if matches(fields) and int(fields[3]) > 0:
            pid = int(fields[3])
            if pid_alive(pid):
                holders.add(pid)
    # /proc/locks records the original locker. Inherited copies of the
    # same locked file description are visible in each process's fdinfo.
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        with contextlib.suppress(OSError):
            for info in (proc / 'fdinfo').iterdir():
                with contextlib.suppress(OSError):
                    if any(matches(line.split()[2:]) for line in info.read_text().splitlines()
                           if line.startswith('lock:')):
                        holders.add(int(proc.name))
                        break
    return sorted(holders)


def pid_alive(pid):
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
        return state not in ('Z', 'X')
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


def active_rt_units(prefix='gale-rt-'):
    """The names of this user's active (or activating) units whose name starts with prefix."""
    r = subprocess.run(["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--type=service",
                        f"{prefix}*"], capture_output=True, text=True, timeout=60)
    out = []
    for line in r.stdout.splitlines():
        f = line.split()
        if len(f) >= 3 and f[0].startswith(prefix) and f[2] in ("active", "activating", "reloading", "deactivating"):
            out.append(f[0])
    return out


def stop_dead_rt_units(out=print, owner=None):
    """Only numeric stand tags belong to T1. A reused pid also counts as live."""
    try:
        names = active_rt_units('gale-rt-' if owner is None else f'gale-rt-{owner}-')
    except (OSError, subprocess.TimeoutExpired):
        return
    for name in names:
        match = re.fullmatch(r'gale-rt-([1-9][0-9]*)-[0-9]+-.+\.service', name)
        if not match or pid_alive(int(match[1])):
            continue
        out(f'Stopping leftover {name} (owner pid {match[1]} is dead)')
        try:
            subprocess.run(['systemctl', '--user', 'stop', name], capture_output=True, timeout=60, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            out(f'Could not stop {name}: {exc}')


def slot_path():
    return Path.home() / '.local/state/greybeard-ale/test-slot.lock'


def station_path():
    """The station lock: every station leg (st:*, choice 6, test-menu steps) holds it, and never the test slot."""
    return Path(os.environ.get('GALE_STATION_LOCK') or Path.home() / 't9-station.lock')


def lock_available(path, *, queue=False):
    """Check access without creating a ticket or waiting for a current holder."""
    parent = path.parent
    if queue:
        directory = path.with_suffix('.queue')
        if directory.exists() and (not directory.is_dir() or not os.access(directory, os.R_OK | os.W_OK | os.X_OK)):
            return False
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        return False
    return not path.exists() or (path.is_file() and os.access(path, os.W_OK | (os.R_OK if queue else 0)))


def try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def wait_lock(fd, label, out=print):
    """Wait on a lock without losing progress in a redirected walk or unit log."""
    start = next_report = time.monotonic()
    while not try_lock(fd):
        now = time.monotonic()
        if now >= next_report:
            out(f'waiting for {label} ({now - start:.0f}s elapsed)')
            if out is print:
                sys.stdout.flush()
            next_report = now + 60
        time.sleep(0.1)


@contextlib.contextmanager
def locked_queue(path, out=print):
    queue = path.with_suffix('.queue')
    queue.mkdir(parents=True, exist_ok=True)
    fd = os.open(queue, os.O_RDONLY | os.O_DIRECTORY)
    try:
        wait_lock(fd, f"test slot queue lock {queue}", out)
        yield queue
    finally:
        os.close(fd)


@contextlib.contextmanager
def building(root, target):
    """Publish under the queue lock without joining the queue or opening the slot."""
    path = slot_path()
    with contextlib.ExitStack() as cleanup:
        with locked_queue(path) as queue:
            record = queue / f'{os.getpid()}-{time.monotonic_ns()}.build'
            entry = cleanup.enter_context(record.open('x'))
            wait_lock(entry.fileno(), 'build record')
            entry.write(f'{root} {target}')
            entry.flush()
        try:
            yield
        finally:
            with locked_queue(path):
                record.unlink(missing_ok=True)


def live_records(queue, pattern):
    """Called under the queue lock. An unlocked record belongs to a dead process."""
    live = []
    for ticket in sorted(queue.glob(pattern)):
        with ticket.open() as entry:
            if try_lock(entry.fileno()):
                ticket.unlink()
            else:
                live.append(ticket)
    return live


def describe(kind, label):
    since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    return f'{label} ({kind}, pid {os.getpid()}, checkout {os.getcwd()}) since {since}'


def holder(slot):
    slot.seek(0)
    return slot.read()


def inherited_slot():
    try:
        fd = int(os.environ[SLOT_FD])
        if os.path.samestat(os.fstat(fd), slot_path().stat()) and try_lock(fd):
            return fd
    except (KeyError, ValueError, OSError, OverflowError):
        pass
    return None


def inherited_station():
    try:
        fd = int(os.environ[STATION_FD])
        if os.path.samestat(os.fstat(fd), station_path().stat()) and try_lock(fd):
            return fd
    except (KeyError, ValueError, OSError, OverflowError):
        pass
    return None


@contextlib.contextmanager
def acquire_station(label, out=print):
    """Hold the station lock (waiting for it), or reuse one this process inherited."""
    inherited = inherited_station()
    if inherited is not None:
        yield inherited
        return
    path = station_path()
    with path.open('a') as lock:
        wait_lock(lock.fileno(), f'the station lock {path} ({label})', out)
        yield lock.fileno()


@contextlib.contextmanager
def acquire(kind, label, out=print, *, check_interrupt=None):
    inherited = inherited_slot()
    if inherited is not None:
        yield inherited
        return

    path = slot_path()
    waiting = describe(kind, label)
    with contextlib.ExitStack() as cleanup:
        with locked_queue(path, out) as queue:
            slot = cleanup.enter_context(path.open('a+'))
            ticket = queue / f'{PRIORITY[kind]}-{time.monotonic_ns():020d}-{os.getpid()}.ticket'
            entry = cleanup.enter_context(ticket.open('x'))
            wait_lock(entry.fileno(), 'test slot ticket lock', out)
            entry.write(waiting)
            entry.flush()

        previous = None
        start = next_report = time.monotonic()
        while True:
            if check_interrupt is not None:
                check_interrupt()
            with locked_queue(path, out) as queue:
                head = live_records(queue, '*.ticket')[0]
                if head == ticket:
                    if try_lock(slot.fileno()):
                        slot.seek(0)
                        slot.truncate()
                        slot.write(describe(kind, label))
                        slot.flush()
                        ticket.unlink()
                        break
                    blocker = f'holder {holder(slot)}'
                else:
                    blocker = f'queued {head.read_text()}'
            now = time.monotonic()
            if blocker != previous or now >= next_report:
                out(f'{label} waiting for test slot: {blocker} ({now - start:.0f}s elapsed)')
                next_report = now + 60
                previous = blocker
            time.sleep(0.1)
        yield slot.fileno()


def status():
    stop_dead_rt_units()
    path = slot_path()
    with locked_queue(path) as queue, path.open('a+') as slot:
        builds = [r.read_text() for r in live_records(queue, '*.build')]
        suffix = '; building: ' + ', '.join(builds) if builds else ''
        if try_lock(slot.fileno()):
            print('Free' + suffix)
        else:
            recorded = holder(slot)
            print(f'Holding: {recorded}{suffix}')
            match = re.search(r', pid (\d+), checkout ', recorded)
            if match and not pid_alive(int(match[1])):
                pids = ', '.join(map(str, lock_holders(slot.fileno()))) or 'unknown'
                print(f'holder pid {match[1]} is dead; the slot is held by an orphan: {pids}')
        for ticket in live_records(queue, '*.ticket'):
            print(f'Waiting: {ticket.read_text()}')


def clean_commit(repo):
    try:
        head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True,
                                       stderr=subprocess.DEVNULL).strip()
        dirty = subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no',
                                         '--ignore-submodules=none'], cwd=repo, text=True,
                                        stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None
    return None if dirty else head


def tier_pass(doc, tier):
    """Extract a whole tier from a walk or combined harness summary."""
    if not isinstance(doc, dict):
        return None
    if 'targets' in doc:
        rows = doc['targets']
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            return None
        matches = [r for r in rows if r.get('target') == tier]
        if len(matches) != 1 or matches[0].get('result') != 'PASS':
            return None
        if tier == 't1' and any(r.get('target') == 't1:station-tables' and r.get('result') != 'PASS'
                                for r in rows):
            return None
        row = matches[0]
    else:
        if doc.get('tier') != tier.upper() or doc.get('result') != 'pass':
            return None
        row = {}
    if any(doc.get(k) or row.get(k) for k in ('skip_station_tables', 'partial', 'only')):
        return None
    doc = {**doc, **row}
    commit, run, ended = (doc.get(k) for k in ('tested_commit', 'run_id', 'ended'))
    if not all(isinstance(x, str) and x for x in (commit, run, ended)):
        return None
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit):
        return None
    try:
        stamp = datetime.fromisoformat(ended).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return stamp, {'tested_commit': commit, 'run_id': run, 'ended': ended}


def pass_dir(tier):
    state = os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state'
    return Path(state) / 'greybeard-ale/passes' / tier.upper()


def commit_tree(repo, commit):
    try:
        return subprocess.check_output(['git', 'rev-parse', '--verify', commit + '^{tree}'],
                                       cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def suite_core(repo):
    """The tree of the core a suite's tiers build, station-core/P beside the checkout. None: no such core (the older
    layout). False: it is there and is not a clean checkout, so no pass can name it."""
    core = Path(repo).resolve().parent / 'station-core/P'
    if not core.exists():
        return None
    commit = clean_commit(core)
    return commit and commit_tree(core, commit) or False


def publish_pass(repo, tier, doc):
    """Call after verifying the same clean commit at both ends of the run."""
    result = tier_pass(doc, tier)
    if not result:
        return
    _, source = result
    tree = commit_tree(repo, source['tested_commit'])
    if not tree:
        return
    record = dict(source, tested_tree=tree, tier=tier.upper(), checkout=str(repo), result='pass')
    core = suite_core(repo)
    if core is False:
        return
    if core:
        record['core_tree'] = core
    directory = pass_dir(tier)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(dir=directory, mode='w', delete=False)
        try:
            with tmp:
                json.dump(record, tmp)
            os.replace(tmp.name, directory / (tree + '.json'))
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    except OSError as exc:
        print(f'warning: could not share {tier} pass: {exc}', file=sys.stderr)


def shared_pass(tier, tree, core=None):
    """The recorded pass of this station tree. core: suite_core of the checkout that asks; a pass counts only for the
    same core, so a caller that names none never gets the pass of a suite."""
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', tree):
        return None
    try:
        doc = json.loads((pass_dir(tier) / (tree + '.json')).read_text())
    except (OSError, ValueError):
        return None
    result = tier_pass(doc, tier)
    if not result or 'targets' in doc or doc.get('tested_tree') != tree:
        return None
    if not isinstance(doc.get('checkout'), str) or not doc['checkout'] or doc.get('core_tree') != core:
        return None
    stamp, source = result
    return stamp, dict(source, tested_tree=tree, checkout=doc['checkout'])


def tree_reuse_note(commit, stamp, source):
    age = max(0, int(time.time() - stamp))
    return (f"reused gate pass from {source['tested_commit']} ({source['run_id']}) on tree {source['tested_tree']} "
            f"in checkout {source['checkout']}, run {source['run_id']}, age {age}s (HEAD {commit})")


def reusable_result(repo, tier, gate_dir):
    commit = clean_commit(repo)
    if not commit:
        return None
    tree = commit_tree(repo, commit)
    core = suite_core(repo)
    if core is False:
        return None
    shared = shared_pass(tier.lower(), tree, core) if tree else None
    if shared:
        return f"{tier} PASS {tree_reuse_note(commit, *shared)}"
    if core:   # the results below do not name their core
        return None
    roots = [Path(repo) / 'local/test-results']
    if gate_dir:
        roots.append(Path(gate_dir))
    matches = []
    for root in roots:
        path = root / tier / 'last.json'
        try:
            result = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(result, dict) and result.get('tier') == tier and result.get('tested_commit') == commit:
            matches.append((path, result))
    if matches:
        path, result = max(matches, key=lambda item: (str(item[1].get('ended') or ''),
                                                       item[1].get('result') != 'pass'))
        if result.get('result') == 'pass' and not any(result.get(k) for k in ('partial', 'only', 'skip_station_tables')):
            return f'{tier} reused {path} (run {result.get("run_id")}, commit {commit})'
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('status')
    commands.add_parser('held')
    commands.add_parser('station-held')
    srun = commands.add_parser('station-run')
    srun.add_argument('label')
    srun.add_argument('command', nargs=argparse.REMAINDER)
    run = commands.add_parser('run')
    run.add_argument('kind', choices=PRIORITY)
    run.add_argument('label')
    run.add_argument('command', nargs=argparse.REMAINDER)
    reuse = commands.add_parser('reuse')
    reuse.add_argument('repo')
    reuse.add_argument('tier', choices=('T0', 'T1'))
    args = parser.parse_args()
    if args.action == 'status':
        status()
    elif args.action == 'held':
        return 0 if inherited_slot() is not None else 1
    elif args.action == 'station-held':
        return 0 if inherited_station() is not None else 1
    elif args.action == 'station-run':
        if not args.command:
            srun.error('a command is required')
        with acquire_station(args.label, out=lambda line: print(line, flush=True)) as fd:
            return run_command(args.command, fd, STATION_FD)
    elif args.action == 'reuse':
        message = reusable_result(args.repo, args.tier, os.environ.get('GALE_GATE_SUMMARY_DIR'))
        if not message:
            return 1
        print(message)
    else:
        if not args.command:
            run.error('a command is required')
        with acquire(args.kind, args.label, out=lambda line: print(line, flush=True)) as fd:
            return run_command(args.command, fd, SLOT_FD)
    return 0


if __name__ == '__main__':
    if sys.argv[1:2] == ['_supervise']:
        raise SystemExit(supervise(int(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    raise SystemExit(main())
