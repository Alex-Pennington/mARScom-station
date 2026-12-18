#!/usr/bin/env python3
"""T1's inputs, found or made before any test runs (tools/agent_walk.py t1; docs/gale-web-walk.md).

T1 needs five things, and makes each one itself when it is not given:

    gale-web dependencies  apps/gale-web/node_modules: npm ci when it is not there
    Playwright browser     the browser the installed Playwright drives (chromium-headless-shell), under
                           PLAYWRIGHT_BROWSERS_PATH (default .t/pw): installed there when it is not; or
                           GALE_CHROME, a browser binary given instead. Its program goes in the env as
                           GALE_T1_BROWSER: the stand's own pages launch it (agent_walk.stand_chrome)
    appliance-core binary  --core PATH or GALE_CORE_BIN; else built from phoenix_nest_mars at CORE_REF,
                           the ref tests/ci.sh tests (fetched first), and kept in .t/t1/core/<commit>
    services fixtures      --services-from DIR or GALE_CORE_SERVICES; else the same core commit's
                           src/appliance-core/tests/fixtures/services, kept beside its binary
    modem programs         m110_lan, m110a_tx_file and ale-link: --modem-bin DIR or GALE_MODEM_BIN (DIR holds
                           them, or DIR/bin does, as `tests/rt_stand.py build DIR` makes it); else built
                           from this tree's modem sources and kept in .t/t1/modem/<key>/bin

A kept input is used while its key holds: the core commit CORE_REF names now, and the modem key, a
hash of the modem sources as they are in this tree (committed and not) and of rt_stand's build
recipe. A new key is built once, and the kept inputs of other keys are removed after it is.

Every input is checked or made first. When any cannot be made, resolve raises InputsMissing once,
naming every one and why (a tool not on PATH, or a -dev package cmake did not find, by its apt
package), and nothing runs. agent_walk exits 2 on it.
"""
import contextlib
import glob
import hashlib
import inspect
import os
import re
import shutil
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(REPO, 'tests')
GALE_WEB = os.path.join(REPO, 'apps', 'gale-web')
CACHE = os.path.join(REPO, '.t', 't1')         # .t/ is this repo's local scratch (git info/exclude)
PW_DEFAULT = os.path.join(REPO, '.t', 'pw')
# The modem programs, ale-link (ALE link control under the stand's controllers), and the 5066 node and its simulated
# channel (the stand's ARQ air), from this tree.
MODEM_SOURCES = ('third_party/m110-modem', 'tools/m110a_tx/m110a_tx_file.cpp', 'third_party/openALE', 'src/ale_link.cpp',
                 'src/ale_link.h', 'src/ale_aqc.h', 'src/ale_receiver.h', 'src/s5066_node.cpp', 'src/s5066_channel.cpp',
                 'src/s5066_dts.h', 'src/s5066_arq.h', 'src/s5066_appa.h', 'src/s5066_cas.h', 'src/s5066_sis.h',
                 'CMakeLists.txt')
MODEM_PROGRAMS = ('m110_lan', 'm110a_tx_file', 'ale-link', 's5066-node', 's5066-channel')
# m110d_tx, m110d_chan, m110d_rx: T1's 110D WID 0 Poor gate (tests/test_m110d_wid0_poor.py, #23).
BUILT_MODEM_PROGRAMS = MODEM_PROGRAMS + ('ale3g-gen', 'ale3g-decode', 'm110d_tx', 'm110d_chan', 'm110d_rx')
CORE_NAME = 'appliance-core'
BROWSER = 'chromium-headless-shell'           # what Playwright's headless Chromium launches
BROWSER_EXE = 'chrome-headless-shell'         # BROWSER's program, inside its install directory
# The env name resolve gives the program of the browser it found or made: the T1 stand's own pages launch that one
# (agent_walk.stand_chrome), the same browser the Playwright legs launch.
T1_BROWSER_ENV = 'GALE_T1_BROWSER'

# The names agent_walk prints for each input, in the order they are resolved.
N_DEPS = 'gale-web dependencies (apps/gale-web/node_modules)'
N_BROWSER = 'Playwright browser'
N_CORE = 'appliance-core binary'
N_SERVICES = 'services fixtures'
N_MODEM = 'modem programs (m110_lan, m110a_tx_file, ale-link, s5066-node, s5066-channel)'

# The tools each made input needs, and the apt package that gives each.
TOOL_PACKAGES = {'git': 'git', 'cmake': 'cmake', 'g++': 'g++', 'make': 'make', 'npm': 'npm', 'node': 'nodejs'}
# A find_package name the core's or the modem's CMakeLists asks for, and the apt package that gives it.
CMAKE_PACKAGES = {'SQLite3': 'libsqlite3-dev', 'OpenSSL': 'libssl-dev', 'ZLIB': 'zlib1g-dev',
                  'EXPAT': 'libexpat1-dev', 'Threads': 'build-essential', 'PkgConfig': 'pkg-config'}


class InputsMissing(Exception):
    """Every input T1 could not find or make, each (name, why), in one message."""

    def __init__(self, missing):
        super().__init__(missing)
        self.missing = list(missing)

    def __str__(self):
        n = len(self.missing)
        return (f'{n} input{"s" if n != 1 else ""} could not be found or made, so nothing ran:\n'
                + '\n'.join(f'  - {name}: {why}' for name, why in self.missing))


def cmake_why(text, log):
    """One line naming why a cmake configure or build failed, with the apt package for a find_package
    cmake did not find."""
    m = re.search(r'Could NOT find (\w+)', text) or re.search(r'Could not find a package configuration file provided by "(\w+)"', text)
    if m:
        pkg = CMAKE_PACKAGES.get(m.group(1))
        return (f'cmake finds no {m.group(1)}' + (f': apt install {pkg}' if pkg else '') + f' (log: {log})')
    m = re.search(r'No CMAKE_CXX_COMPILER could be found', text)
    if m:
        return f'cmake finds no C++ compiler: apt install g++ (log: {log})'
    err = re.findall(r'^.*(?:error:|Error:|CMake Error).*$', text, re.M)
    line = (err[0] if err else next((x for x in reversed(text.splitlines()) if x.strip()), '(no output)')).strip()
    return f'{line[:200]} (log: {log})'


def _read(path):
    try:
        with open(path, 'rb') as f:
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def _tests_on_path():
    if TESTS not in sys.path:
        sys.path.insert(0, TESTS)


def _executable(p):
    return bool(p) and os.path.isfile(p) and os.access(p, os.X_OK)


def browser_exe(dirs):
    """BROWSER's program (BROWSER_EXE) in its install directories (Ops.browser_dirs), or ''."""
    for d in dirs:
        for dp, dns, fns in os.walk(d):
            dns.sort()
            if BROWSER_EXE in fns and _executable(os.path.join(dp, BROWSER_EXE)):
                return os.path.join(dp, BROWSER_EXE)
    return ''


def modem_dir(d, programs=MODEM_PROGRAMS):
    """The directory of the requested modem programs, given DIR or DIR/bin; else None."""
    for c in (d, os.path.join(d, 'bin')):
        if all(_executable(os.path.join(c, n)) for n in programs):
            return c
    return None


class Ops:
    """What resolve does to the world: fetch, check out, build, install. The tests fake it."""

    def __init__(self, out=print, *, guard_core=False):
        self.out = out
        self.guard_core = guard_core

    def _ci(self):
        _tests_on_path()
        import ci
        return ci

    def which(self, tool):
        return shutil.which(tool)

    def npm_ci(self, logdir):
        """None, or why npm ci failed."""
        log = os.path.join(logdir, 'inputs-npm-ci.log')
        with open(log, 'wb') as f:
            rc = subprocess.run(['npm', 'ci', '--no-audit', '--no-fund'], cwd=GALE_WEB, stdout=f,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
        return None if rc == 0 else f'npm ci exit {rc} (log: {log})'

    def _playwright(self, args, pw, log):
        env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=pw)
        with open(log, 'wb') as f:
            r = subprocess.run([os.path.join(GALE_WEB, 'node_modules', '.bin', 'playwright')] + args, cwd=GALE_WEB,
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            f.write(r.stdout)
        return r.returncode, r.stdout.decode('utf-8', 'replace')

    def browser_dirs(self, pw, logdir):
        """(every directory the browser installs into, None) or (None, why)."""
        log = os.path.join(logdir, 'inputs-playwright-dry-run.log')
        rc, text = self._playwright(['install', '--dry-run', BROWSER], pw, log)
        dirs = re.findall(r'Install location:\s+(\S+)', text)
        if rc or not dirs:
            return None, f'playwright install --dry-run exit {rc}, no install location (log: {log})'
        return dirs, None

    def browser_install(self, pw, logdir):
        log = os.path.join(logdir, 'inputs-playwright-install.log')
        rc, _ = self._playwright(['install', BROWSER], pw, log)
        return None if rc == 0 else f'playwright install {BROWSER} exit {rc} (log: {log})'

    def core_commit(self, ref, logdir):
        return self._ci().core_commit(ref, logdir)

    def core_checkout(self, sha, src, logdir):
        """None, or why the core's worktree at sha could not be made."""
        _, bad, _ = self._ci().core_checkout(sha, logdir, src=src)
        return bad

    def core_build(self, src, build, logdir):
        """(the binary, None) or (None, why)."""
        ci = self._ci()
        jobs = max(1, os.cpu_count() or 1)
        budget = contextlib.nullcontext(jobs)
        if self.guard_core:  # Choice 6 resolves station tables outside the test slot.
            from load_guard import guarded_build
            budget = guarded_build(os.environ, REPO, CORE_NAME, jobs, self.out)
        with budget as cap:
            p, build = ci.core_build(logdir, cap, dict(os.environ), src=src, build=build, target=CORE_NAME)
        log = os.path.join(logdir, 'core-build.log')
        if p['fail']:
            return None, cmake_why(_read(log), log)
        binp = os.path.join(build, CORE_NAME)
        return (binp, None) if _executable(binp) else (None, f'no {CORE_NAME} after the build (log: {log})')

    def modem_key(self):
        """A hash of the modem sources as this tree holds them and of rt_stand's build recipe."""
        h = hashlib.sha256()
        sources = MODEM_SOURCES + tuple(sorted(glob.glob('src/ale3g*', root_dir=REPO)))
        r = subprocess.run(['git', '-C', REPO, 'rev-parse'] + [f'HEAD:{p}' for p in sources],
                           capture_output=True)
        h.update(r.stdout)
        if r.returncode:              # not a git tree: hash the files themselves
            for p in sources:
                full = os.path.join(REPO, p)
                files = [full] if os.path.isfile(full) else sorted(
                    os.path.join(dp, f) for dp, _, fs in os.walk(full) for f in fs)
                for f in files:
                    h.update(f.encode())
                    h.update(_read(f).encode())
        else:                         # and what is not committed of them
            h.update(subprocess.run(['git', '-C', REPO, 'diff', 'HEAD', '--'] + list(sources),
                                    capture_output=True).stdout)
        _tests_on_path()
        import rt_stand
        h.update(inspect.getsource(rt_stand.build_modem).encode())
        return h.hexdigest()[:16]

    def build_modem(self, out_dir):
        """(the bin directory, None) or (None, why)."""
        _tests_on_path()
        import rt_stand
        try:
            return rt_stand.build_modem(out_dir, jobs=max(1, os.cpu_count() or 1)), None
        except rt_stand.StandError as e:
            log = os.path.join(out_dir, 'modem-build.log')
            return None, cmake_why(_read(log), log) if os.path.exists(log) else str(e)


def _keep_only(parent, keep):
    """Remove every kept input under parent but keep (another key's)."""
    try:
        names = os.listdir(parent)
    except OSError:
        return
    for n in names:
        if n != keep:
            shutil.rmtree(os.path.join(parent, n), ignore_errors=True)


def _copy_dir(src, dst):
    """src's files into dst, whole or not at all."""
    tmp = dst + '.part'
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(src, tmp)
    os.replace(tmp, dst)


def _copy_file(src, dst):
    tmp = dst + '.part'
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def resolve(core_bin=None, services_from=None, modem_bin=None, use_running=False, env=None, logdir='.',
            core_ref=None, ops=None, cache=None, web=None, out=print, modem_only=False, core_only=False):
    """Every input T1 needs, given, kept or made. Returns a dict: core_bin, services_from, modem_bin,
    core_commit, env (what the Playwright steps need in their environment) and steps (one per input:
    label, how, seconds). Raises InputsMissing naming every input that cannot be had. modem_only: the modem
    programs alone (T1's Appendix A and 110D WID 0 cases need no browser, no core and no gale-web)."""
    env = os.environ if env is None else env
    ops = ops or Ops(out)
    cache, web = cache or CACHE, web or GALE_WEB
    os.makedirs(logdir, exist_ok=True)
    missing, steps = [], []
    got = {'core_bin': None, 'services_from': None, 'modem_bin': None, 'core_commit': None, 'env': {}, 'steps': steps}

    def step(name, how, t0):
        steps.append({'label': name, 'how': how, 'seconds': round(time.time() - t0, 1)})
        out(f't1 input: {name}: {how}')

    def no_tools(*tools):
        gone = [t for t in tools if not ops.which(t)]
        return (f'{", ".join(gone)} not on PATH: apt install '
                + ' '.join(sorted({TOOL_PACKAGES[t] for t in gone}))) if gone else None

    if core_only:   # the core alone (T1's station tables case: no browser, no gale-web, no modem programs)
        _resolve_core(core_bin, services_from, env, logdir, core_ref, ops, cache, missing, got, step, no_tools)
        if missing:
            raise InputsMissing(missing)
        return got

    if modem_only:
        _resolve_modem(modem_bin, env, ops, cache, missing, got, step, no_tools)
        if missing:
            raise InputsMissing(missing)
        return got

    # The gale-web dependencies: every Playwright step and the build need them.
    t0 = time.time()
    node_modules = os.path.join(web, 'node_modules')
    deps = os.path.isdir(node_modules)
    if deps:
        step(N_DEPS, 'there', t0)
    else:
        why = no_tools('npm', 'node') or ops.npm_ci(logdir)
        deps = not why and os.path.isdir(node_modules)
        if deps:
            step(N_DEPS, 'made: npm ci', t0)
        else:
            missing.append((N_DEPS, why or 'npm ci made no node_modules'))

    # The browser.
    t0 = time.time()
    chrome = env.get('GALE_CHROME')
    if chrome:
        if _executable(chrome):
            got['env'][T1_BROWSER_ENV] = chrome
            step(N_BROWSER, f'given: GALE_CHROME {chrome}', t0)
        else:
            missing.append((N_BROWSER, f'GALE_CHROME {chrome} is not an executable file'))
    elif not deps:
        missing.append((N_BROWSER, 'Playwright comes with the gale-web dependencies, which are missing (above)'))
    else:
        pw = env.get('PLAYWRIGHT_BROWSERS_PATH') or PW_DEFAULT
        got['env']['PLAYWRIGHT_BROWSERS_PATH'] = pw
        dirs, why = ops.browser_dirs(pw, logdir)

        def absent():
            return [d for d in dirs if not os.path.exists(os.path.join(d, 'INSTALLATION_COMPLETE'))]
        if why:
            missing.append((N_BROWSER, why))
        elif not absent() and browser_exe(dirs):
            got['env'][T1_BROWSER_ENV] = browser_exe(dirs)
            step(N_BROWSER, f'kept: {", ".join(os.path.basename(d) for d in dirs)} in {pw}', t0)
        else:
            why = ops.browser_install(pw, logdir)
            if why or absent():
                missing.append((N_BROWSER, why or f'installed, but {", ".join(absent())} is not complete'))
            elif not browser_exe(dirs):
                missing.append((N_BROWSER, f'installed, but {BROWSER_EXE} is not in {", ".join(dirs)}'))
            else:
                got['env'][T1_BROWSER_ENV] = browser_exe(dirs)
                step(N_BROWSER, f'made: playwright install {BROWSER} into {pw}', t0)

    if not use_running:
        _resolve_core(core_bin, services_from, env, logdir, core_ref, ops, cache, missing, got, step, no_tools)
        _resolve_modem(modem_bin, env, ops, cache, missing, got, step, no_tools)

    if missing:
        raise InputsMissing(missing)
    return got


def _resolve_core(core_bin, services_from, env, logdir, core_ref, ops, cache, missing, got, step, no_tools):
    t0 = time.time()
    core_bin = core_bin or env.get('GALE_CORE_BIN')
    services_from = services_from or env.get('GALE_CORE_SERVICES')
    if core_bin:
        if _executable(core_bin):
            got['core_bin'] = core_bin
            step(N_CORE, f'given: {core_bin}', t0)
        else:
            missing.append((N_CORE, f'{core_bin} (--core or GALE_CORE_BIN) is not an executable file'))
    if services_from:
        if os.path.isdir(services_from):
            got['services_from'] = services_from
            step(N_SERVICES, f'given: {services_from}', t0)
        else:
            missing.append((N_SERVICES, f'{services_from} (--services-from or GALE_CORE_SERVICES) is not a directory'))
    need_core, need_svc = not core_bin, not services_from
    if not (need_core or need_svc):
        return
    names = [n for n, need in ((N_CORE, need_core), (N_SERVICES, need_svc)) if need]
    why = no_tools('git')
    if why:
        missing.extend((n, why) for n in names)
        return
    ref = core_ref or default_core_ref()
    sha, why = ops.core_commit(ref, logdir)
    if why:
        missing.extend((n, why) for n in names)
        return
    got['core_commit'] = sha
    root = os.path.join(cache, 'core')
    d = os.path.join(root, sha)
    kept_bin, kept_svc = os.path.join(d, CORE_NAME), os.path.join(d, 'services')
    has_bin = _executable(kept_bin)
    has_svc = os.path.isdir(kept_svc)
    if need_core and has_bin:
        got['core_bin'] = kept_bin
        step(N_CORE, f'kept: {ref} at {sha[:9]}', t0)
    if need_svc and has_svc:
        got['services_from'] = kept_svc
        step(N_SERVICES, f'kept: {ref} at {sha[:9]}', t0)
    make_bin, make_svc = need_core and not has_bin, need_svc and not has_svc
    if make_bin or make_svc:
        names = [n for n, m in ((N_CORE, make_bin), (N_SERVICES, make_svc)) if m]
        why = no_tools(*(('cmake', 'g++', 'make') if make_bin else ()))
        if why:
            missing.extend((n, why) for n in names)
            return
        src = os.path.join(cache, 'core-src')
        why = ops.core_checkout(sha, src, logdir)
        if why:
            missing.extend((n, why) for n in names)
            return
        os.makedirs(d, exist_ok=True)
        if make_svc:
            fx = os.path.join(src, 'src', 'appliance-core', 'tests', 'fixtures', 'services')
            if os.path.isdir(fx):
                _copy_dir(fx, kept_svc)
                got['services_from'] = kept_svc
                step(N_SERVICES, f"made: {ref} at {sha[:9]}, the core's tests/fixtures/services", t0)
            else:
                missing.append((N_SERVICES, f'no src/appliance-core/tests/fixtures/services in the core at {sha[:9]}'))
        if make_bin:
            t1 = time.time()
            binp, why = ops.core_build(src, os.path.join(cache, 'core-build'), logdir)
            if why:
                missing.append((N_CORE, f'the build of {ref} at {sha[:9]} failed: {why}'))
            else:
                _copy_file(binp, kept_bin)
                got['core_bin'] = kept_bin
                step(N_CORE, f'made: built {ref} at {sha[:9]}', t1)
    if (not need_core or got['core_bin']) and (not need_svc or got['services_from']):
        _keep_only(root, sha)


def _resolve_modem(modem_bin, env, ops, cache, missing, got, step, no_tools):
    t0 = time.time()
    given = modem_bin or env.get('GALE_MODEM_BIN')
    if given:
        d = modem_dir(given)
        if d:
            got['modem_bin'] = d
            step(N_MODEM, f'given: {d}', t0)
        else:
            missing.append((N_MODEM, f'neither {given} nor {os.path.join(given, "bin")} (--modem-bin or GALE_MODEM_BIN) '
                                     f'holds all of {", ".join(MODEM_PROGRAMS)}'))
        return
    key = ops.modem_key()
    root = os.path.join(cache, 'modem')
    d = os.path.join(root, key)
    kept = modem_dir(d, BUILT_MODEM_PROGRAMS)
    if kept:
        got['modem_bin'] = kept
        step(N_MODEM, f'kept: modem key {key}', t0)
        return
    why = no_tools('cmake', 'g++', 'make')
    if why:
        missing.append((N_MODEM, why))
        return
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    binp, why = ops.build_modem(d)
    built = modem_dir(binp or d, BUILT_MODEM_PROGRAMS)
    if why or not built:
        missing.append((N_MODEM, why or f'the build made no {" and ".join(BUILT_MODEM_PROGRAMS)} in {d}'))
        return
    got['modem_bin'] = built
    step(N_MODEM, f'made: built from this tree, modem key {key}', t0)
    _keep_only(root, key)


def default_core_ref():
    """The core T1 runs: the ref tests/ci.sh tests by default (saga's feat/appliance-core)."""
    _tests_on_path()
    import ci
    return ci.DEFAULT_CORE_REF
