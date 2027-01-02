#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The real tools/prekey_check.py on the STANAG 5066 transmitter program (issue #121).

  python3 -I tests/test_prekey_check.py
"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import prekey_check  # noqa: E402


class PreKeyTransmitter(unittest.TestCase):
    """Issue #121: the real prekey_check.py says that the STANAG 5066 transmitter program does not run. Only the way to
    the station is simulated: an ssh that runs the command here, with a home folder of its own. No core runs, and the
    check says so in its own row."""

    def rows(self, air):
        with socket.socket() as s:   # a port where nothing listens
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as home:
            conf = Path(home, '.local/share/greybeard-ale/private/rx-sched/gale-rx.conf')
            conf.parent.mkdir(parents=True)
            conf.write_text(f'{air}\nappa-tx = 127.0.0.1:{port}\n')
            ssh = Path(home, 'ssh')
            ssh.write_text('#!/bin/bash\nexec bash -c "${@: -1}"\n')
            ssh.chmod(0o755)
            p = subprocess.run([sys.executable, '-I', prekey_check.__file__, '--quick', '--station', prekey_check.STATIONS[0],
                                '--core-port', str(port)], env={**os.environ, 'HOME': home, 'PATH': f"{home}:{os.environ['PATH']}"},
                               capture_output=True, text=True, timeout=60)
        lines = p.stdout.splitlines()
        return p, [ln for ln in lines if ' arq-transmitter: ' in ln], lines[-1:], port

    def test_says_that_the_transmitter_program_does_not_run(self):
        p, rows, last, port = self.rows('s5066-air = radio')
        st = prekey_check.STATIONS[0]
        self.assertEqual(rows, [
            f'FAIL {st} arq-transmitter: the STANAG 5066 transmitter program of this station does not run (nothing listens on '
            f'127.0.0.1:{port}). No message can go by ARQ. Start the gale-appa-tx service on this station'], p.stderr)
        self.assertEqual(p.returncode, 1)
        self.assertIn(f'{st} arq-transmitter', last[0])

    def test_a_station_without_arq_on_the_radio_passes(self):
        p, rows, last, _ = self.rows('s5066-air =')
        st = prekey_check.STATIONS[0]
        self.assertEqual(rows, [f'PASS {st} arq-transmitter: not used: s5066-air is not radio on this station'], p.stderr)
        self.assertNotIn('arq-transmitter', last[0])


if __name__ == '__main__':
    unittest.main()
