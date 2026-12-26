"""ROADMAP 4.1 rule 5. Audit Python harness wait budgets without starting a station.

Check configured limits in runners, stand fixtures, walks, station legs and
their Python helpers, including scripts sent over SSH. Process budgets cover entire builds or
tests. The 60 s rule applies to individual event waits inside them. This checks the source defaults
and call sites, not elapsed times on a live system.
"""
import ast
import inspect
import operator
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = """harness test_slot t1_inputs test_service bench_steps step0_keyed deploy_station
fresh_station link_quality prekey_check station_read station_tables wwv_hold""".split()


def sources():
    for name in SUPPORT:
        yield ROOT / "tools" / (name + ".py")
    for glob in ("tools/*_leg.py", "tools/*_walk.py", "tests/rt_*.py", "tests/wwv_clock_leg.py"):
        yield from ROOT.glob(glob)


# Exact seconds, keyed by module and constant or function. Single waits remain
# capped inside a longer build, measurement or multi-exchange test.
LONG = {
    "agent_walk": {
        "T0_E2E_TIMEOUT_S": 1200,  # entire browser suite including starting both web servers
        "STAND_PW_TIMEOUT_MS": 1800, "T3_PW_TIMEOUT_MS": 2700,  # real-time modem round trips
    },
    "ale_leg": {
        "LEG_KEEP_S": 130, "LEG_KEEP_DONE_S": 310,  # outlive the former 120 s claim, then finish traffic
        "LEG_SEND_TIMEOUT_MS": 1800, "LEG_SEND_CAP_S": 1200,  # real-time data, retries and return receipt
        "NPM_CI_S": 900,  # install browser build dependencies
        "COLLECTIVE_CALL_S": 180,  # a collective call and every member's slotted response
    },
    "idle_cpu_leg": {  # minute samples, including partial intervals and up to 80 min of batch decoding
        "SAMPLE_ALLOWANCE_S": 125, "QUIET_S": 120, "QUIET_WAIT_S": 5400, "REMOTE_CAP_S": 10800,
    },
    "fresh_station": {"T3_WALK_S": 3600, "T3_STOP_S": 360},  # the round trip and its RESTORE, as its unit had
    "harness": {"UNIT_TIMEOUT": 900},  # a whole test file can compile its own native fixtures
    "voice_leg": {"melpe_library": 600, "NPM_CI_S": 900, "PW_TIMEOUT_S": 1800},  # builds and real-time clips
    "standing_leg": {"NPM_CI_S": 900, "PW_TIMEOUT_S": 900},  # browser build and on-air receipt
    "payload_modes_leg": {"main": 1800},  # all modes on the real link
    "radio_walk": {  # preflight maxima: 60 s recording + 30, 10x decode + 60, 600 s scan + 90
        "RECORD_CAP_S": 90, "DECODE_CAP_S": 660, "SCAN_CAP_S": 690,
    },
    "rt_audio": {"PW_TIMEOUT_S": 600},  # whole browser audio walk
    "rt_services": {"PW_TIMEOUT_S": 900},  # multiple services and real-time sends
}
# Look-back windows, previous behaviour and unit lifetimes are not waits.
NON_WAITS = {"ale_leg.OLD_BOUND_S", "lqa_service_leg.FRESH_S", "word_label_leg.SINCE_S",
             "rt_stand.UNIT_MAX_S", "wwv_clock_leg.FIX_AGE_MAX_S"}
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv}
BUDGET = re.compile(r"(?:^|_)(?:timeout|wait|cap|deadline|sleep|poll)(?:_s|_ms)?$", re.I)


# Enclosing processes and sender threads must outlast the work and its cleanup.
WRAPPERS = {
    "station_read": {"PREKEY_TIMEOUT_S + 3"},  # timeout -k 1 and process cleanup
    "agent_walk": {"STAND_PW_TIMEOUT_MS / 1000 + 180"},
    "rt_audio": {"PW_TIMEOUT_S + 120"}, "rt_services": {"PW_TIMEOUT_S + 120"},
    "standing_leg": {"timeout_s + 120"}, "voice_leg": {"timeout_s + 120"},
}


def number(expr, constants):
    if isinstance(expr, ast.Constant) and type(expr.value) in (int, float):
        return expr.value
    if isinstance(expr, (ast.Name, ast.Attribute)):
        return constants.get(ast.unparse(expr))
    if isinstance(expr, ast.BinOp) and type(expr.op) in OPS:
        a, b = number(expr.left, constants), number(expr.right, constants)
        if a is not None and b is not None:
            return OPS[type(expr.op)](a, b)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr in ('get', 'pop'):
        if len(expr.args) == 2:
            return number(expr.args[1], constants)


def assignments(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and node.value:
            yield node.target, node.value
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    yield from zip(target.elts, node.value.elts)
                else:
                    yield target, node.value


# These remote commands run complete checks or multi-step scripts. Keep
# auditing the individual waits in their bodies, including embedded Python.
PROCESS_CALLS = {
    ('agent_walk', 'manifest', 'subprocess.run'),
    ('air_steps_leg', 'on_station', 'run'),
    ('key_order_leg', 'station_report', 'run'),
    ('tx_read_leg', 'station_report', 'run'),
    ('word_label_leg', 'on_station', 'run'),
    ('rlsu_leg', 'switch', 'run'),
    ('rlsu_leg', 'measure_noise', 'run'),
    ('test_service', 'station_op', 'subprocess.run'),
}
RUNNERS = {'_check', '_run_group'}


def budgets(module, tree, scope):
    runners = RUNNERS if module == 'agent_walk' else ()
    for target, value in assignments(tree):
        if isinstance(target, (ast.Name, ast.Attribute)):
            name = ast.unparse(target).split('.')[-1]
            if name.endswith(('_S', '_MS')) or BUDGET.search(name):
                yield name, value
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = n.args
            defaults = zip(reversed(a.posonlyargs + a.args), reversed(a.defaults))
            for arg, value in (*defaults, *zip(a.kwonlyargs, a.kw_defaults)):
                if n.name in runners and arg.arg == 'timeout':
                    continue
                if value and BUDGET.search(arg.arg):
                    yield arg.arg, value
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add) and isinstance(n.left, ast.Call):
            if ast.unparse(n.left.func) in ('time.time', 'time.monotonic', 'clock'):
                yield 'deadline', n.right
        if isinstance(n, ast.Dict):
            for key, value in zip(n.keys, n.values):
                if isinstance(key, ast.Constant) and key.value in ('wait', 'timeout', 'wait_s', 'timeout_s'):
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        if not value.value.isdecimal():  # e.g. the tuner error message keyed by "timeout"
                            continue
                        value = ast.copy_location(ast.Constant(int(value.value)), value)
                    yield key.value, value
        if not isinstance(n, ast.Call):
            continue
        callee = ast.unparse(n.func)
        for kw in n.keywords:
            if kw.arg == 'timeout' and (callee in runners or (module, scope(n), callee) in PROCESS_CALLS):
                continue
            if kw.arg and BUDGET.search(kw.arg):
                yield kw.arg, kw.value
        method = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, 'id', '')
        positions = {'create_connection': 1, 'wait_view': 2, 'wait_ready': 1,
                     'screen_until': 2, 'wait_scan': 1, 'scan_pick_wait': 1, 'kiosk_ready': 1,
                     'main_link_check': 5, 'main_link_walk': 5, 'line_call': 2, '_api_up': 1}
        if method in positions and len(n.args) > positions[method]:
            yield method, n.args[positions[method]]
        if method in ('sleep', 'settimeout', 'wait', 'wait_for', 'wait_done', '_wait_connect', '_wait_screen', 'join'):
            if method == 'join' and (not isinstance(n.func, ast.Attribute) or
                                     isinstance(n.func.value, ast.Constant) or ast.unparse(n.func) == 'os.path.join'):
                continue
            if n.args and isinstance(n.args[0], ast.Lambda) and method == 'wait':
                index = 2 if isinstance(n.func, ast.Attribute) else 1
                if len(n.args) > index:
                    yield method, n.args[index]
                continue
            index = {'wait_for': 1, '_wait_connect': 2, '_wait_screen': 2}.get(method, 0)
            if len(n.args) > index:
                yield method, n.args[index]
            elif not n.keywords:
                yield method, n
        if method == 'add_argument' and any(isinstance(a, ast.Constant) and isinstance(a.value, str)
                                            and BUDGET.search(a.value.replace('-', '_')) for a in n.args):
            for kw in n.keywords:
                if kw.arg == 'default':
                    yield 'default', kw.value


# Parameters passed through to the primitive. Check their definitions and call sites.
FORWARDED = {
    'timeout', 'cap_s', 'cap_s or ALE_CALL_S', 'self.core.confirm_timeout',
    'min(remaining, 0.25) if cancel is not None else remaining',
    'sleep', 'time.sleep', 'poll', 's', 'wait', 'rest', 'backoff_s * 2 ** (n - 1)',
    'min(o.poll_s, max(1.0, left))',
}


# These do not start an individual timed step. The supervisor owns the
# entire tier, and the CDP background reader dispatches separately timed calls.
SUPERVISION = {
    ('test_slot', 'run_command', 'process.wait()'),
    ('test_slot', 'stop_command', 'process.wait()'),
    ('harness', 'call', 'None'),
    # Runner.call polls for interrupts when the supervised process has no overall deadline.
    ('harness', 'call', 'timeout if timeout is not None else 0.2'),
    ('agent_walk', '__init__', 'None'),
    # T0's saga load guard (harness LoadGuard, Alex 2026-12-14 "just dont overload it") holds a check's start
    # while the load is high, with a progress line each minute; the harness's tier timeout owns T0.
    ('agent_walk', 't0_checks', 'cancel'), ('agent_walk', 'run_t0', 'settings.wait()'),
    # Optional overrides leave the socket or the call helper's own timeout in force.
    ('step0_keyed', 'call', 'None'), ('ldg_tune_walk', 'status', 'None'),
    ('agent_walk', 'ale_call_walk', 'None'),
}


def audit(module, tree, imports=None):
    constants = dict(imports or {})
    for target, expr in assignments(tree):
        if isinstance(target, ast.Name):
            value = number(expr, constants)
            if value is not None:
                constants[target.id] = value
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]

    def scope(node):
        return next((f.name for f in functions if f.lineno <= node.lineno <= f.end_lineno), '')

    for name, expr in budgets(module, tree, scope):
        source = ast.unparse(expr)
        if source in WRAPPERS.get(module, ()):
            continue
        value = number(expr, constants)
        if value is None:
            function = scope(expr)
            if (module, function, source) in SUPERVISION:
                continue
            if source == 'None' or source.endswith(('.wait()', '.join()')):
                yield f"{module}.py:{expr.lineno} unbounded {name}"
            elif name == 'wait' and isinstance(expr, ast.Name) and source not in FORWARDED:
                yield f"{module}.py:{expr.lineno} unresolved wait = {source}"
            elif name in ('timeout', 'timeout_s', 'wait_s', 'wait_for', 'cap_s', 'sleep', 'settimeout', 'wait_done'):
                if source not in FORWARDED:
                    yield f"{module}.py:{expr.lineno} unresolved {name} = {source}"
            continue
        seconds = value / 1000 if name.lower().endswith('_ms') else value
        if seconds <= 60 or f"{module}.{name}" in NON_WAITS:
            continue
        function = scope(expr)
        allowed = LONG.get(module, {})
        if seconds == allowed.get(name) or seconds == allowed.get(function):
            continue
        if isinstance(expr, ast.Name) and seconds == allowed.get(expr.id):
            continue
        yield f"{module}.py:{expr.lineno} {function} {name} = {ast.unparse(expr)} ({seconds:g} s)"


class Waits(unittest.TestCase):
    def test_issue_198(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import agent_walk
        import air_steps_leg

        for fn in (agent_walk._check, agent_walk._run_group):
            self.assertEqual(inspect.signature(fn).parameters['timeout'].default, 1800)

        def expired(argv, **kwargs):
            self.assertEqual(kwargs['timeout'], 600)
            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])

        lines = []
        self.assertEqual(air_steps_leg.on_station('fake', run=expired, out=lines.append), 3)
        self.assertIn('600 s', lines[-1])

        from unittest.mock import patch
        plan = [('runner tests: unit lifecycle', [], '.'), ('ordinary', [], '.')]
        with patch.object(agent_walk.os, 'getloadavg', return_value=(0, 0, 0)), \
                patch.object(agent_walk, '_check', side_effect=lambda *a, **kw: kw.get('timeout', 1800)):
            self.assertEqual(list(agent_walk.t0_checks(plan, '.')), [1800, 1800])

    def test_prekey_covers_sequential_walks(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import agent_walk
        import prekey_check
        import station_read

        walks = len(prekey_check.STATIONS) * agent_walk.HOST_SCRIPT_TIMEOUT_S
        self.assertGreater(station_read.PREKEY_TIMEOUT_S, prekey_check.ASK_S + walks)

    def test_harness_caps(self):
        errors = []
        trees = {path.stem: ast.parse(path.read_bytes()) for path in sources()}
        imports = {}
        for module, tree in trees.items():
            values = {}
            for target, expr in assignments(tree):
                if isinstance(target, ast.Name) and target.id.isupper():
                    values[target.id] = number(expr, values)
                    imports[module + '.' + target.id] = values[target.id]
        for alias, name in (('aw', 'agent_walk'), ('s0', 'step0_keyed')):
            imports.update({alias + key[len(name):]: value for key, value in imports.items()
                            if key.startswith(name + '.')})
        for module, tree in trees.items():
            for target, expr in assignments(tree):
                if (isinstance(target, ast.Name) and isinstance(expr, ast.Constant)
                        and (target.id.endswith('_PY') or target.id in ('REMOTE', 'REMOTE_PROBE', 'PROBE_RUNTIME'))):
                    script = ast.increment_lineno(ast.parse(expr.value), expr.lineno - 1)
                    errors.extend(audit(module, script, imports))
            errors.extend(audit(module, tree, imports))
        self.assertFalse(errors, '\n' + '\n'.join(errors))

    def test_process_polling(self):
        runner = """def call(cmd, timeout=None):
    p.communicate(timeout=timeout if timeout is not None else 0.2)
"""
        self.assertFalse(list(audit('harness', ast.parse(runner))))
        self.assertTrue(list(audit('harness', ast.parse(runner + '    event.wait(61)'))))

    def test_regressions(self):
        for snippet in ('def _check(*, timeout=1800): pass', '_check(label, argv, cwd, logs, timeout=900)',
                        '_run_group(args, cwd, env, 90)', 'event.wait(60)'):
            with self.subTest(snippet=snippet):
                self.assertFalse(list(audit('agent_walk', ast.parse(snippet))))
        for snippet in ('def _check(argv, timeout=1800): event.wait(61)', 'run(argv, timeout=600)',
                        'time.sleep(61)', 'T = 31\nevent.wait(2*T)', 'deadline = time.monotonic() + 61',
                        "do({'wait': 180})", 'event.wait(unknown)', 'wait(lambda: True, 90)', 'proc.wait()', 'run(argv, timeout=None)',
                        'run(argv, timeout=unknown)', 'def run_wwv_clock_phase(): event.wait(900)',
                        'wait_for(ready, 120)', 'STAND_WAIT_MS = 60001', 'CAP_S, STEP_S = 61, 1'):
            with self.subTest(snippet=snippet):
                self.assertTrue(list(audit('agent_walk', ast.parse(snippet))))


if __name__ == '__main__':
    unittest.main()
