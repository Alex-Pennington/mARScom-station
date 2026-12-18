#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""UPS providers and status records for gale-power (#129).

The standalone walk exercises readings only. agent_walk t1 --power also runs the service.
"""
import json
import math
import os
import re
import shlex
import socket
import sys
import tempfile
import time

# Run locally for a reboot rehearsal or over station_read for first-send.
# Follow the root device through LVM and other mappings to the backing disk.
ROOT_DISK = """root=$(findmnt -nro MAJ:MIN /) || exit 1
test -n "$root" || exit 1
types=$(lsblk -snro TYPE "/dev/block/$root") || exit 1
test -n "$types" || exit 1
case "$types" in
  *crypt*) echo encrypted ;;
  *) echo plain ;;
esac"""

SOURCES = ('mains', 'battery', 'unknown')
STATES = ('mains', 'on-battery', 'low-battery', 'unknown', 'no-ups')
FAIL_READS_TO_UNKNOWN = 3      # consecutive failed reads before the state is unknown (the proposal's rule)


class PowerReadError(Exception):
    """A provider could not be read."""


class Reading:
    """One reading of the UPS. charge_pct and runtime_s are None when the UPS does not say."""
    __slots__ = ('source', 'charge_pct', 'runtime_s', 'low_battery', 'faults', 'at')

    def __init__(self, source, charge_pct=None, runtime_s=None, low_battery=False, faults=(), at=None):
        if source not in SOURCES:
            raise PowerReadError(f'source {source!r} is not one of {", ".join(SOURCES)}')
        for name, v, hi in (('charge_pct', charge_pct, 100), ('runtime_s', runtime_s, None)):
            if v is None:
                continue
            if (isinstance(v, bool) or not isinstance(v, (int, float)) or
                    (isinstance(v, float) and not math.isfinite(v)) or v < 0 or (hi is not None and v > hi)):
                raise PowerReadError(f'{name} {v!r} is not a number in range')
        if not isinstance(low_battery, bool):
            raise PowerReadError('low_battery is not true or false')
        if not isinstance(faults, (list, tuple)) or not all(isinstance(x, str) for x in faults):
            raise PowerReadError('faults is not a list of words')
        self.source, self.charge_pct, self.runtime_s = source, charge_pct, runtime_s
        self.low_battery, self.faults = low_battery, list(faults)
        self.at = time.time() if at is None else at

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}


class PowerProvider:
    """The interface. A provider answers read() and describe(); it holds no policy."""
    name = 'provider'

    def read(self):
        raise NotImplementedError

    def describe(self):
        raise NotImplementedError

    def arm_restart(self, delay_s):
        raise NotImplementedError


class NoneProvider(PowerProvider):
    """No UPS fitted: the source is unknown, and the station's power line says no UPS."""
    name = 'none'

    def __init__(self, clock=time.time):
        self._clock = clock

    def read(self):
        return Reading('unknown', at=self._clock())

    def describe(self):
        return 'no UPS fitted'

    def arm_restart(self, delay_s):
        pass


class SimProvider(PowerProvider):
    """A simulated UPS: a JSON file the test writes (source, charge_pct, runtime_s, low_battery, faults)."""
    name = 'sim'

    def __init__(self, path, clock=time.time):
        self.path = path
        self._clock = clock

    @staticmethod
    def write(path, **fields):
        """Write the simulated UPS state, whole or not at all (a rename)."""
        d = os.path.dirname(os.path.abspath(path))
        fd, tmp = tempfile.mkstemp(prefix='.sim-', dir=d)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(fields, f)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def read(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                d = json.load(f)
        except (OSError, ValueError) as e:
            raise PowerReadError(f'simulated UPS file unreadable ({type(e).__name__})') from None
        if not isinstance(d, dict):
            raise PowerReadError('simulated UPS file is not an object')
        extra = set(d) - {'source', 'charge_pct', 'runtime_s', 'low_battery', 'faults'}
        if extra:
            raise PowerReadError(f'simulated UPS file has unknown keys: {", ".join(sorted(extra))}')
        return Reading(d.get('source', 'unknown'), d.get('charge_pct'), d.get('runtime_s'),
                       d.get('low_battery', False), d.get('faults', []), at=self._clock())

    def describe(self):
        return 'simulated UPS'

    def arm_restart(self, delay_s):
        self.write(os.fspath(self.path) + '.restart', delay_s=delay_s)


class NutProvider(PowerProvider):
    """Local upsd only. Never request a serial or propagate server replies into logs."""
    name = 'nut'

    def __init__(self, ups, credentials, port=3493):
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+', ups):
            raise ValueError('invalid UPS name')
        self.ups, self.credentials, self.port = ups, credentials, port

    def describe(self):
        return 'Network UPS Tools (NUT)'

    def _exchange(self, commands, budget):
        deadline = time.monotonic() + budget
        try:
            with socket.create_connection(('127.0.0.1', self.port), timeout=budget) as sock:
                result = {}
                for command, var in commands:
                    sock.settimeout(max(0.001, deadline - time.monotonic()))
                    sock.sendall((command + '\n').encode())
                    line = bytearray()
                    while not line.endswith(b'\n'):
                        left = deadline - time.monotonic()
                        if left <= 0 or len(line) >= 4096:
                            raise PowerReadError('NUT response limit')
                        sock.settimeout(left)
                        part = sock.recv(4096)
                        if not part:
                            raise PowerReadError('NUT disconnected')
                        line.extend(part)
                    fields = shlex.split(line.decode())
                    if var is None:
                        if fields[:1] != ['OK']:
                            raise PowerReadError('NUT restart refused')
                    elif fields == ['ERR', 'VAR-NOT-SUPPORTED'] and var != 'ups.status':
                        continue
                    elif len(fields) == 4 and fields[:3] == ['VAR', self.ups, var]:
                        result[var] = fields[3]
                    else:
                        raise PowerReadError('NUT read failed')
                return result
        except (OSError, ValueError):
            raise PowerReadError('NUT communication failed') from None

    def read(self):
        data = self._exchange([(f'GET VAR {self.ups} {var}', var)
                               for var in ('ups.status', 'battery.charge', 'battery.runtime')], 1.8)
        flags = set(data['ups.status'].split())
        supply = flags & {'OL', 'OB'}
        source = 'mains' if supply == {'OL'} else 'battery' if supply == {'OB'} else 'unknown'
        faults = [word for code, word in [('OVER', 'overload'), ('RB', 'battery replace'),
                                          ('ALARM', 'alarm'), ('OFF', 'output off')] if code in flags]
        try:
            charge, runtime = [float(data[k]) if k in data else None for k in ('battery.charge', 'battery.runtime')]
        except ValueError:
            raise PowerReadError('invalid NUT measurement') from None
        return Reading(source, charge, runtime, 'LB' in flags, faults)

    def arm_restart(self, delay_s):
        try:
            with open(self.credentials, encoding='utf-8') as stream:
                user, password = stream.read().splitlines()
            if not user or not password:
                raise ValueError
        except (ValueError, OSError):
            raise PowerReadError('NUT credentials unavailable') from None
        self._exchange([(command, None) for command in (
            'USERNAME ' + json.dumps(user), 'PASSWORD ' + json.dumps(password),
            f'SET VAR {self.ups} ups.delay.shutdown "{int(delay_s)}"',
            f'INSTCMD {self.ups} shutdown.return')], 5)


def _minutes(runtime_s):
    return None if runtime_s is None else int(runtime_s // 60)


def _line(state, r):
    """The one power line, in words (the proposal's wording). Never a model or a serial."""
    if state == 'no-ups':
        return 'POWER: NO UPS'
    if state == 'unknown':
        return 'POWER: UNKNOWN'
    if state == 'mains':
        return 'POWER: MAINS'
    parts = []
    if r.charge_pct is not None:
        parts.append(f'{int(round(r.charge_pct))} %')
    if r.runtime_s is not None:
        parts.append(f'{_minutes(r.runtime_s)} MIN')
    left = ', '.join(parts)
    head = 'POWER: BATTERY LOW' if state == 'low-battery' else 'POWER: BATTERY'
    return f'{head} {left}'.rstrip()


class PowerMonitor:
    """Reads a provider and keeps the station's power state. It never acts on the state: no shutdown.

    low_runtime_s: a runtime floor below which on-battery becomes low-battery; None sets no floor, so only
    the UPS's own low flag does. The service supplies the configured floor.
    """

    def __init__(self, provider, low_runtime_s=None, clock=time.time):
        self.provider = provider
        self.low_runtime_s = low_runtime_s
        self._clock = clock
        self._fails = 0
        self._last = None
        self._last_error = None

    @property
    def fresh(self):
        return self._fails == 0

    def poll(self):
        """One read, then the status block. A failed read keeps the last good one until the third in a row."""
        if isinstance(self.provider, NoneProvider):
            r = self.provider.read()
            return self._block('no-ups', r, None)
        try:
            r = self.provider.read()
        except PowerReadError as e:
            self._fails += 1
            self._last_error = str(e)
            if self._fails >= FAIL_READS_TO_UNKNOWN or self._last is None:
                return self._block('unknown', Reading('unknown', at=self._clock()),
                                   f'{self._fails} failed read(s): {self._last_error}')
            return self._block(self._state(self._last), self._last, None)
        self._fails = 0
        self._last = r
        return self._block(self._state(r), r, None)

    def _state(self, r):
        if r.source == 'mains':
            return 'mains'
        if r.source == 'battery':
            low = r.low_battery or (self.low_runtime_s is not None and r.runtime_s is not None
                                    and r.runtime_s < self.low_runtime_s)
            return 'low-battery' if low else 'on-battery'
        return 'unknown'

    def _block(self, state, r, problem):
        assert state in STATES
        faults = list(r.faults)
        if problem:
            faults.append('communication lost')
        return {'state': state, 'provider': self.provider.name, 'source': r.source, 'charge_pct': r.charge_pct,
                'runtime_s': r.runtime_s, 'minutes_left': _minutes(r.runtime_s), 'low_battery': r.low_battery, 'faults': faults,
                'at': r.at, 'line': _line(state, r)}


def write_status(path, block):
    """The status file the station's status reads: whole or not at all."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.power-', dir=d)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(block, f, sort_keys=True)
            os.fchmod(f.fileno(), 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_status(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def walk(workdir, out=print):
    """T1 reading checks: mains, battery, low, mains, through the simulator, the monitor and the status file.
    Returns the list of failed checks (empty on a pass)."""
    sim = os.path.join(workdir, 'sim-ups.json')
    status = os.path.join(workdir, 'power-status.json')
    clock = iter(range(1000, 2000)).__next__
    mon = PowerMonitor(SimProvider(sim, clock=lambda: float(clock())))
    fails = []

    def step(label, fields, state, line, **want):
        SimProvider.write(sim, **fields)
        b = mon.poll()
        write_status(status, b)
        got = read_status(status)              # what the station's status reads
        bad = []
        if got != b:
            bad.append('status file differs from the block')
        if got['state'] != state:
            bad.append(f'state {got["state"]!r}, want {state!r}')
        if got['line'] != line:
            bad.append(f'line {got["line"]!r}, want {line!r}')
        for k, v in want.items():
            if got.get(k) != v:
                bad.append(f'{k} {got.get(k)!r}, want {v!r}')
        out(f'{"FAIL" if bad else "PASS"} {label}: {got["line"]}')
        fails.extend(f'{label}: {x}' for x in bad)
        return got

    t = []
    t.append(step('mains', {'source': 'mains', 'charge_pct': 100, 'runtime_s': 2400}, 'mains', 'POWER: MAINS',
                  source='mains', charge_pct=100, minutes_left=40)['at'])
    t.append(step('battery', {'source': 'battery', 'charge_pct': 84, 'runtime_s': 1380}, 'on-battery',
                  'POWER: BATTERY 84 %, 23 MIN', source='battery', charge_pct=84, minutes_left=23)['at'])
    t.append(step('low', {'source': 'battery', 'charge_pct': 12, 'runtime_s': 240, 'low_battery': True,
                          'faults': ['battery replace']}, 'low-battery', 'POWER: BATTERY LOW 12 %, 4 MIN',
                  low_battery=True, faults=['battery replace'])['at'])
    t.append(step('mains again', {'source': 'mains', 'charge_pct': 15, 'runtime_s': 300}, 'mains', 'POWER: MAINS',
                  low_battery=False, faults=[])['at'])
    if t != sorted(t) or len(set(t)) != len(t):
        fails.append(f'time read does not advance: {t}')
    return fails


def main(argv):
    if argv[:1] == ['walk']:
        d = None
        if argv[1:2] == ['--dir'] and len(argv) == 3:
            d = argv[2]
        elif len(argv) != 1:
            print(__doc__)
            return 2
        if d:
            os.makedirs(d, exist_ok=True)
            fails = walk(d)
        else:
            with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as td:
                fails = walk(td)
        for x in fails:
            print(f'FAIL {x}')
        return 1 if fails else 0
    if argv[:1] == ['status'] and len(argv) in (2, 3):
        if argv[1:] == ['--none']:
            prov = NoneProvider()
        elif argv[1] == '--sim' and len(argv) == 3:
            prov = SimProvider(argv[2])
        else:
            print(__doc__)
            return 2
        print(json.dumps(PowerMonitor(prov).poll(), sort_keys=True))
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
