#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1 power. Only fake devices, a staged systemd tree and a recorded stop."""
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'tools')]
import gale_power as gp
import test_gale_key


EXPECTED_STOPS = [
    ('stop', 'gale-kiosk.service'),
    ('stop', 'appliance-core.service'),
    ('stop', 'gale-rx.service', 'ale-scan.service', 'gale-power-scan.service'),
    ('stop', 'ale-lqa.service', 'gale-rx-mover.service', 'gale-power-writers.service'),
    ('stop', 'gale-key.service'),
]


class Station(test_gale_key.Service):
    def power(self):
        root = Path(self.d)
        sim = gp.SimProvider(root / 'sim.json')
        recorded = []
        def recorder(*args, timeout):
            self.assertTrue(Path(str(sim.path) + '.restart').exists())
            recorded.append(args)
        service = gp.PowerService(sim, gp.Keyer(Path(self.conf)), root)
        self.enable_air()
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
