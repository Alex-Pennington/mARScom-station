#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1 power. The real message core and keyer; a simulated radio, sound and UPS; a recorded stop.

appliance-core comes from GALE_REHEARSE_CORE, else GALE_CORE_BIN. Without it the step fails."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'tools')]
import gale_key
import gale_power as gp
import test_gale_key


EXPECTED_STOPS = [
    ('stop', 'gale-kiosk.service'),
    ('stop', 'appliance-core.service'),
    ('stop', 'gale-rx.service', 'ale-scan.service', 'gale-power-scan.service'),
    ('stop', 'ale-lqa.service', 'gale-rx-mover.service', 'gale-power-writers.service'),
    ('stop', 'gale-key.service'),
]


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class Station(test_gale_key.Fixture):
    """The keyer as a process under the device guard, with the real message core."""

    def setUp(self):
        core = os.environ.get('GALE_REHEARSE_CORE') or os.environ.get('GALE_CORE_BIN')
        if not core or not os.access(core, os.X_OK):
            self.fail('the real message core (appliance-core) is not given: set GALE_REHEARSE_CORE or '
                      f'GALE_CORE_BIN to its program. Got: {core!r}')
        super().setUp()
        self.fake_rx = test_gale_key.FakeRx(self)  # the station controller, not the core
        self.addCleanup(self.fake_rx.close)
        self.start_core(os.path.abspath(core))

    def start_core(self, core):
        tmp = tempfile.TemporaryDirectory(prefix='core.')
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        services = d / 'services'
        shutil.copytree(HERE / 'fixtures' / 'test-services' / 'plans' / 'services', services)
        services.chmod(0o755)
        for table in services.iterdir():
            table.chmod(0o644)
        own = d / 'own-address'
        own.write_text(test_gale_key.CALL + '\n')
        self.core_port = free_port()
        run = Path(self.sock).parent  # short enough for a Unix socket
        argv = [core, '--db-dir', str(d / 'db'), '--captures', str(d / 'caps'), '--outbox', str(d / 'db' / 'outbox'),
                '--api-port', str(self.core_port), '--web-port', str(free_port()), '--link', 'controller',
                '--controller-socket', str(run / 'no-controller.sock'), '--controller-sis-dir', str(run),
                '--station', test_gale_key.CALL, '--services-dir', str(services), '--services-unlocked',
                '--amars-own-address', str(own), '--ars-own-address', str(own), '--gale-dir', str(d)]
        log = d / 'core.log'
        with log.open('w') as out:
            proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, cwd=d,
                                    env=dict(os.environ, HOME=str(d)))

        def stop():
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)
        self.addCleanup(stop)
        end = time.monotonic() + 20
        conn = None
        while conn is None:
            try:
                conn = socket.create_connection(('127.0.0.1', self.core_port), timeout=10)
            except OSError:
                self.assertIsNone(proc.poll(), log.read_text()[-2000:])
                self.assertLess(time.monotonic(), end, 'the core does not answer: ' + log.read_text()[-2000:])
                time.sleep(0.1)
        self.addCleanup(conn.close)
        replies = conn.makefile()
        self.addCleanup(replies.close)

        def api(**req):  # the release is taken only on the connection that asked
            conn.sendall(json.dumps(req).encode() + b'\n')
            reply = json.loads(replies.readline())
            self.assertTrue(reply.get('ok'), reply)
            return reply
        self.core_api = api
        self.write_conf()

    def release_emcon(self):
        """The core starts in radio silence. The operator's release: the question, then the y to it."""
        question = self.core_api(cmd='emcon', on='N')
        self.assertIs(question['emcon'], True)
        self.core_api(cmd='emcon', on='N', prepare_id=question['prepare_id'], confirm='Y')
        self.assertIs(self.core_api(cmd='status')['emcon'], False)

    def start(self, **env):
        self.radio = test_gale_key.FakeFT897()
        self.write_conf()
        e = dict(os.environ, GALE_KEY_APLAY=self.aplay, GALE_KEY_ASOUND=self.asound, FAKE_APLAY_LOG=self.aplay_log,
                 TEST_FAKE_HOSTNAME=test_gale_key.HOST, GALE_KEY_TEST_CONFIRM_MIN_S='0', GUARD_WATCH=self.radio.path)
        e.update({k: str(v) for k, v in env.items()})
        self.svc = subprocess.Popen([sys.executable, '-I', self.guard, self.guard_log, test_gale_key.TOOL, '--serve',
                                     '--conf', self.conf, '--test-fakes'], env=e, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        end = time.monotonic() + 15
        while time.monotonic() < end and not os.path.exists(self.sock):
            self.assertIsNone(self.svc.poll(), self.svc.stderr.read().decode() if self.svc.poll() is not None else '')
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.sock))

    def ctl(self, req, timeout=30):
        """A request on the key socket, as the station controller sends it."""
        if req.get('channel'):
            self.rx_channel = req['channel']
        return gale_key.ask(self.sock, req, timeout)

    def key(self):
        """The command-line key order with the operator's y."""
        self.rx_channel = 'TEST1A'
        r = subprocess.run([sys.executable, '-I', self.guard, self.guard_log, test_gale_key.TOOL, '--socket', self.sock,
                            '--unkey-socket', self.usock, '--conf', self.conf, '--test-fakes', '--wav', self.wav,
                            '--service', 'amateur', '--channel', 'TEST1A', '--claim', test_gale_key.CLAIM],
                           input='y\n', capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, TEST_FAKE_HOSTNAME=test_gale_key.HOST))
        lines = r.stdout.strip().splitlines()
        return r.returncode, (json.loads(lines[-1]) if lines else None), r.stderr

    def assert_lines_low(self):
        last = self.ptt_log()[-1]
        self.assertEqual((last['rts'], last['dtr']), (0, 0), self.ptt_log()[-4:])

    def power(self):
        root = Path(self.d)
        sim = gp.SimProvider(root / 'sim.json')
        recorded = []
        def recorder(*args, timeout):
            self.assertTrue(Path(str(sim.path) + '.restart').exists())
            recorded.append(args)
        service = gp.PowerService(sim, gp.Keyer(Path(self.conf)), root)
        self.enable_air()
        self.release_emcon()
        self.start(FAKE_APLAY_SLEEP=10, GALE_KEY_TEST_SHUTDOWN=service.marker)
        def step(source, state, runtime=1380, low=False):
            sim.write(sim.path, source=source, runtime_s=runtime, charge_pct=84, low_battery=low)
            service.tick()
            block = json.loads(service.status.read_text())
            self.assertEqual(block['state'], state)
            print(block['line'])
        with patch.object(gp, 'systemctl', recorder):
            step('mains', 'mains')
            step('battery', 'on-battery')
            step('mains', 'mains')
            self.assertFalse(service.marker.exists())
            step('battery', 'on-battery')
            result = []
            thread = threading.Thread(target=lambda: result.append(self.key()))
            thread.start()
            end = time.monotonic() + 10
            while time.monotonic() < end and 'key-up' not in self.events():
                time.sleep(0.02)
            self.assertIn('key-up', self.events())
            step('battery', 'shutting-down', 240, True)
            thread.join(10)
            self.assertEqual(result[0][0], 4)
            self.assertIn('shutting down', result[0][1]['reason'])
            self.assert_lines_low()
            self.assertIs(self.ctl({'cmd': 'status'})['keyed'], False)
            reply = self.ctl({'cmd': 'prepare', 'kind': 'air', 'wav': self.wav,
                              'service': 'amateur', 'channel': 'TEST1A'})
            self.assertFalse(reply['ok'])
            self.assertEqual(reply['reason'], 'the station is shutting down')
            step('mains', 'shutting-down')
            self.assertEqual(recorded, EXPECTED_STOPS + [('poweroff',)])
            print('PASS unkey, prepare refused, restart armed, poweroff recorded, unit stop order')


if __name__ == '__main__':
    sys.exit(not unittest.TextTestRunner().run(Station('power')).wasSuccessful())
