import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'tools'))
import first_send_live as live

ACTIVE = 'ActiveState=active\nActiveEnterTimestampMonotonic=3100000\n'
# GALE_FIRST_SEND_EVIDENCE captured by the unmodified keyboard flow against the stub.
STUB = json.loads((HERE / 'fixtures/first-send.json').read_text())


class FirstSend(unittest.TestCase):
    def attempt(self, probe=ACTIVE * 2 + '42.5', audit=STUB, status=0):
        output = []
        with tempfile.TemporaryDirectory() as scratch, patch.object(live.station_read, 'on', return_value=(0, 'plain\n' + probe)), \
                patch.object(live, 'browser', return_value=(status, audit)) as browser:
            rc = live.run('har', Path(scratch), output.append)
            path, = Path(scratch).glob('*.json')
            row = json.loads(path.read_text())
        self.assertEqual(row['result'], 'FAIL' if rc else 'PASS')
        self.assertEqual(browser.called, probe == ACTIVE * 2 + '42.5')
        return rc, row, output[0]

    def test_root_clock_on_both_hosts(self):
        # Run the actual remote shell with a fake LVM stack and systemd.
        fake = """
findmnt() { echo 253:1; }
lsblk() { test "$3" = /dev/block/253:1 || exit 1; printf '%s\\n' lvm DISK part disk; }
systemctl() {
  case "$*" in
    *-.mount) echo MOUNT ;;
    *) echo ActiveState=active; echo ActiveEnterTimestampMonotonic=550000000 ;;
  esac
}
cut() { echo 600; }
"""
        for station in live.LABELS:
            for disk, mount, age in [('crypt', 500, 100), ('crypt', 200, 400), ('crypt', 300, 300),
                                     ('part', 500, 600), ('crypt', 0, None), ('crypt', 601, None)]:
                def remote(host, command):
                    self.assertEqual(host, station)
                    script = fake.replace('DISK', disk).replace('MOUNT', str(mount * 1000000))
                    result = subprocess.run(['sh', '-c', script + command], capture_output=True, text=True)
                    return result.returncode, result.stdout

                with self.subTest(station=station, disk=disk, mount=mount), \
                        patch.object(live.station_read, 'on', side_effect=remote):
                    with tempfile.TemporaryDirectory() as scratch, \
                            patch.object(live, 'browser', return_value=(0, STUB)) as browser:
                        rc = live.run(station, Path(scratch), out=lambda _: None)
                        row = json.loads(next(Path(scratch).glob('*.json')).read_text())
                    self.assertEqual(row['boot_age_s'], age)
                    self.assertEqual(rc, 0 if age == 100 else 2)
                    self.assertEqual(browser.called, age == 100)

    def test_disk_check_fails_closed(self):
        for reply in [(1, ''), (0, 'unknown')]:
            with patch.object(live.station_read, 'on', return_value=reply):
                self.assertEqual(live.check_disk('gangleri'), 2)

    def test_recent_boot_required(self):
        for raw, reason in [('300', 'uptime'), ('nan', 'uptime')]:
            rc, row, msg = self.attempt(ACTIVE * 2 + raw)
            self.assertEqual(rc, 2)
            self.assertIn(reason, msg)
            self.assertEqual(row['keystrokes'], 0)
        for bad in ('inactive', '0', '999999999'):
            unit = ACTIVE.replace('active', bad) if bad == 'inactive' else ACTIVE.replace('3100000', bad)
            self.assertEqual(self.attempt(ACTIVE + unit + '42.5')[0], 2)

    def test_cold_screen_required_even_on_zero_exit(self):
        rc, _, msg = self.attempt(audit=dict(STUB, cold=False))
        self.assertEqual(rc, 2)
        self.assertIn('cold MAIN', msg)

    def test_confirmation_and_bound_required(self):
        for audit in (dict(STUB, confirmed=False), dict(STUB, keydowns=[1] * 10), {}, dict(STUB, keydowns=True)):
            self.assertNotEqual(self.attempt(audit=audit)[0], 0)
        self.assertNotEqual(self.attempt(status=1)[0], 0)

    def test_live_replays_stub_audit_through_walk(self):
        def replay(argv, cwd, env, timeout):
            self.assertIn('--project=first-send-live', argv)
            self.assertEqual(env['GALE_WEB_URL'], f'http://127.0.0.1:{live.walk.WEB_PORT}/')
            self.assertEqual(env['GALE_API'], '12345')
            Path(env['GALE_FIRST_SEND_EVIDENCE']).write_text(json.dumps(STUB))
            return 0, 'private browser diagnostic'

        with patch.object(live.walk, '_free_port', return_value=12345), patch.object(live.walk, 'open_tunnel') as tunnel, \
                patch.object(live.walk, '_run_group', side_effect=replay), patch.object(live.walk, '_stop') as stop:
            self.assertEqual(live.browser('har'), (0, STUB))
            self.assertEqual(tunnel.call_args.args[:4], ('har', True, 12345, None))
            stop.assert_called_once_with(tunnel.return_value)
        rc, row, _ = self.attempt(audit=dict(STUB, private='discard'))
        self.assertEqual(rc, 0)
        self.assertRegex(row.pop('commit'), r'^[a-f0-9]{40}$')
        self.assertTrue(row.pop('utc').endswith('+00:00'))
        self.assertEqual(row, dict(mode='first-send', station='B', boot_age_s=42.5, keystrokes=9, result='PASS'))


if __name__ == '__main__':
    unittest.main()
