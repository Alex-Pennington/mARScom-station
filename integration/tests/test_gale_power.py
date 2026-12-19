#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""No host actions. Exercise the installed policy against sim and a loopback NUT stub."""
import json
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'tools'))
import gale_power as gp
import gale_key
import gale_rx
import radio_head


class Power(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 0
        self.sim = gp.SimProvider(self.root / 'sim')
        self.key = Mock()
        self.key.idle.return_value = False
        self.stop = Mock()
        self.service = gp.PowerService(self.sim, self.key, self.root, self.stop, clock=lambda: self.now)

    def poll(self, source='battery', **fields):
        self.sim.write(self.sim.path, source=source, **fields)
        self.service.tick()
        return json.loads(self.service.status.read_text())

    def test_thresholds_restore_and_latch(self):
        self.assertEqual(self.poll(runtime_s=300)['state'], 'on-battery')
        self.now = 119
        self.assertEqual(self.poll()['state'], 'on-battery')
        self.assertEqual(self.poll('mains')['state'], 'mains')
        self.now = 120
        self.assertEqual(self.poll()['state'], 'on-battery')
        self.now = 240
        self.assertEqual(self.poll()['reason'], 'on-battery delay')
        self.assertTrue(self.service.marker.exists())
        self.now += 20
        self.assertEqual(self.poll('mains')['line'], 'POWER: SHUTDOWN IN 1:40, NO NEW KEY')
        self.stop.assert_not_called()
        self.now += 100
        with self.assertLogs(level='WARNING'):
            self.poll('mains')
        self.stop.assert_called_once()
        self.poll()
        self.stop.assert_called_once()

    def test_low_flag_waits_for_idle_and_arms_first(self):
        self.assertEqual(self.poll(low_battery=True, runtime_s=600)['reason'], 'low battery')
        self.key.unkey.assert_not_called()
        self.stop.assert_not_called()
        self.key.idle.return_value = True
        self.stop.side_effect = lambda: self.assertEqual(json.loads((self.root / 'sim.restart').read_text()),
                                                         {'delay_s': gp.RESTART_S})
        self.poll('mains')
        self.stop.assert_called_once()

    def test_low_runtime_immediate_unkey_bounded(self):
        self.assertEqual(self.poll(runtime_s=299)['reason'], 'low runtime')
        self.key.unkey.assert_called_once()
        self.now += 2
        with self.assertLogs(level='WARNING'):
            self.poll(runtime_s=297)
        self.key.unkey.assert_called_once()
        self.stop.assert_called_once()

    def test_unknown_and_stale_readings_never_trigger(self):
        self.poll()
        self.now = 180
        self.sim.path.unlink()
        for state in ['on-battery', 'on-battery', 'unknown']:
            self.service.tick()
            self.assertEqual(json.loads(self.service.status.read_text())['state'], state)
            self.assertFalse(self.service.marker.exists())
        self.assertEqual(self.poll('unknown', low_battery=True, runtime_s=0)['state'], 'unknown')
        self.assertEqual(self.poll()['state'], 'on-battery')
        gp.PowerService(gp.NoneProvider(), self.key, self.root, self.stop).tick()
        self.assertEqual(json.loads(self.service.status.read_text())['state'], 'no-ups')
        self.stop.assert_not_called()

    def test_missing_key_and_failed_restart_continue(self):
        self.key.idle.side_effect = OSError
        self.key.unkey.side_effect = OSError
        self.sim.arm_restart = Mock(side_effect=gp.PowerReadError())
        with self.assertLogs(level='WARNING'):
            self.poll(runtime_s=1)
            self.now = 3
            self.poll()
        self.stop.assert_called_once()

    def test_har_stop_and_refusal(self):
        rx = Mock(conf={'terminal': 'har'})
        with patch.object(gale_rx, 'POWER_DIR', str(self.root)):
            gale_rx.Runner.stop_head(rx)
            rx.unit_driver.assert_not_called()
            self.poll(low_battery=True)
            self.assertEqual(gale_rx.Runner.unit_key_refusal(rx, {}, 1), 'the station is shutting down')
            gale_rx.Runner.stop_head(rx)
            rx.unit_driver.return_value.power_down.assert_called_once()
            rx.conf['terminal'] = 'gangleri'
            gale_rx.Runner.stop_head(rx)
            rx.unit_driver.assert_called_once()
        with patch.object(radio_head.subprocess, 'run') as run:
            radio_head.DrawsUnit.power_down(Mock())
            self.assertEqual(run.call_args.args[0][-1], 'sudo -n /usr/bin/systemctl poweroff')
            self.assertLess(run.call_args.kwargs['timeout'], 30)

    def test_installer_preserves_keyer_order_and_permissions(self):
        units = self.root / 'etc/systemd/system'
        units.mkdir(parents=True)
        key = units / 'gale-key.service'
        key.write_text('[Unit]\nAfter=local-fs.target gale-rx.service\n')
        override = units / 'gale-key.service.d/70-gale-power.conf'
        rules = self.root / 'etc/polkit-1/rules.d/49-gale-power.rules'
        for old in (override, rules):
            old.parent.mkdir(parents=True)
            old.touch()
        subprocess.run([str(ROOT / 'scripts/install_gale_power.sh'), '--root', str(self.root), '1000'], check=True)
        unit = (units / 'gale-power.service').read_text()
        self.assertIn('User=root\n', unit)
        self.assertIn('RuntimeDirectoryPreserve=yes', unit)
        self.assertEqual(key.read_text(), '[Unit]\nAfter=local-fs.target gale-rx.service\n')
        self.assertFalse(override.exists())
        self.assertFalse(rules.exists())
        for path in units.rglob('*'):
            if path.is_file() and path.name != 'gale-power.service':
                self.assertNotIn('gale-key.service', path.read_text())
        for name in ('scan', 'writers'):
            helper = (units / f'gale-power-{name}.service').read_text()
            self.assertIn('User=1000', helper)
            self.assertIn('ExecStop=-/usr/bin/systemctl --user stop', helper)

    def test_sim_stops_keyer_last_even_after_timeout(self):
        from power_station import EXPECTED_STOPS
        self.service = gp.PowerService(self.sim, self.key, self.root, clock=lambda: self.now)
        with patch.object(gp.subprocess, 'run') as run:
            self.poll(low_battery=True, runtime_s=600)
            run.assert_not_called()
            self.key.idle.return_value = True
            run.side_effect = [subprocess.TimeoutExpired('stop', 10)] + [None] * 5
            with self.assertLogs(level='WARNING'):
                self.poll('mains')
            self.assertEqual([tuple(c.args[0][2:]) for c in run.call_args_list],
                             EXPECTED_STOPS + [('poweroff',)])
            self.assertEqual([c.kwargs['timeout'] for c in run.call_args_list], [10, 90, 30, 30, 15, 10])

    def test_rehearsal_refuses_encrypted_or_unknown_root_before_simulation(self):
        for disk in ('encrypted', ''):
            with (patch.object(sys, 'argv', ['power', '--station-rehearsal']),
                  patch.object(gp.subprocess, 'check_output', return_value=disk),
                  patch.object(gp, 'PowerService') as service, self.assertRaises(SystemExit) as error):
                gp.main()
            self.assertEqual(error.exception.code, 2)
            service.assert_not_called()

    def test_rehearsal_runs_sim_and_reboots_only(self):
        with (patch.object(gp.subprocess, 'check_output', return_value='plain'),
              patch.object(gp, 'RUN', self.root), patch.object(gp.os, 'geteuid', return_value=0),
              patch.object(gp, 'Keyer', return_value=self.key), patch.object(gp.time, 'sleep') as sleep,
              patch.object(gp.subprocess, 'run') as run, patch.object(sys, 'argv', ['power', '--station-rehearsal'])):
            self.key.idle.return_value = True
            gp.main()
            self.assertEqual(sleep.call_args_list, [unittest.mock.call(2)] * 4)
            self.assertEqual(run.call_args.args[0], ['/usr/bin/systemctl', '--no-ask-password', 'reboot'])
            self.assertEqual(json.loads(self.service.status.read_text())['reason'], 'low battery')

    def test_resume_but_none_never_acts(self):
        self.service.marker.touch()
        self.key.idle.return_value = True
        gp.PowerService(gp.NoneProvider(), self.key, self.root, self.stop).tick()
        self.stop.assert_not_called()
        self.assertEqual(self.poll('mains')['reason'], 'shutdown resumed')
        self.stop.assert_called_once()

    def test_keyer_unkey_socket_and_checks(self):
        conf = self.root / 'host'
        path = str(self.root / 'u.sock')
        conf.write_text('unkey-socket = ' + path)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen()
            server.settimeout(1)
            gp.Keyer(conf).unkey()
            server.accept()[0].close()
        self.service.marker.touch()
        with (patch.object(gale_key, 'FAKES', True),
              patch.dict(gp.os.environ, GALE_KEY_TEST_SHUTDOWN=str(self.service.marker))):
            with self.assertRaisesRegex(gale_key.Refused, 'station is shutting down'):
                gale_key.Service.emcon_check(Mock())
            self.assertEqual(gale_key.Service.recheck(Mock(), {}), 'the station is shutting down')

    def test_nut_unknown_does_not_imply_battery(self):
        provider = gp.NutProvider('test', self.root / 'unread')
        for flags, source in [('OL', 'mains'), ('OL OB', 'unknown'), ('LB', 'unknown'), ('OB', 'battery')]:
            with patch.object(provider, '_exchange', return_value={'ups.status': flags}):
                reading = provider.read()
                self.assertEqual(reading.source, source)
                self.assertIsNone(reading.runtime_s)
        with patch.object(provider, '_exchange', return_value={'ups.status': 'OB', 'battery.runtime': 'nan'}):
            with self.assertRaises(gp.PowerReadError):
                provider.read()

    def test_nut_loopback(self):
        operations = []
        class Server(socketserver.StreamRequestHandler):
            def handle(self):
                for line in self.rfile:
                    command = line.decode().split()
                    operations.append(command[0])
                    answer = 'OK'
                    if command[0] == 'GET':
                        value = {'ups.status': 'OB LB RB OVER', 'battery.runtime': '240',
                                 'battery.charge': '75'}[command[-1]]
                        answer = 'VAR test ' + command[-1] + ' "' + value + '"'
                    elif command[0] == 'SET' and command[1:] != ['VAR', 'test', 'ups.delay.shutdown', '"220"']:
                        answer = 'ERR INVALID'
                    elif command[0] == 'INSTCMD' and command[1:] != ['test', 'shutdown.return']:
                        answer = 'ERR INVALID'
                    self.wfile.write((answer + '\n').encode())
        with socketserver.TCPServer(('127.0.0.1', 0), Server) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                provider = gp.NutProvider('test', self.root / 'unread', port=server.server_address[1])
                r = provider.read()
                self.assertEqual((r.source, r.low_battery, r.runtime_s, r.charge_pct), ('battery', True, 240, 75))
                self.assertEqual(r.faults, ['overload', 'battery replace'])
                with patch('builtins.open', unittest.mock.mock_open(read_data='stub\nstub')):
                    provider.arm_restart(220)
                self.assertEqual(operations, ['GET'] * 3 + ['USERNAME', 'PASSWORD', 'SET', 'INSTCMD'])
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    unittest.main()
