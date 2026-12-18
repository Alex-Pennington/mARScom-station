# SPDX-License-Identifier: GPL-3.0-or-later
"""frames-tap.mjs: a walk's own relay connection also takes frames, and the walk never sees them.

A fake relay (a Unix socket, the relay's \\0-ended JSON) answers a walk's attach and Page.captureScreenshot. A node
client connects as the walk does and calls Runtime.evaluate while the tap, loaded by --import, takes frames."""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TAP = os.path.join(REPO, 'apps', 'gale-web', 'e2e-roundtrip', 'frames-tap.mjs')
JPEG = 'iVBORw0KGgo='   # any base64: the recorder writes the bytes it is given

CLIENT = r"""
import net from 'node:net';
const s = net.connect(process.env.GALE_A_RELAY);
let buf = ''; const got = [];
s.on('data', (d) => { buf += d.toString(); for (let i = buf.indexOf('\0'); i >= 0; i = buf.indexOf('\0')) { got.push(JSON.parse(buf.slice(0, i))); buf = buf.slice(i + 1); } });
const say = (m) => s.write(JSON.stringify(m) + '\0');
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
await new Promise((r) => s.once('connect', r));
say({ id: 1, method: 'Target.attachToTarget', params: { targetId: 't', flatten: true } });
await wait(150);
say({ id: 2, method: 'Runtime.evaluate', params: { expression: '1' }, sessionId: 'S1' });
await wait(1800);
say({ id: 3, method: 'Target.detachFromTarget', params: { sessionId: 'S1' } });
await wait(300);
s.end();
console.log(JSON.stringify(got.filter((m) => m.id < 1e8).map((m) => m.id)));   // as KioskRelay does: an id it did not send is dropped
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class FramesTap(unittest.TestCase):
    def test_frames_ride_the_walks_connection(self):
        self.ride('har-kiosk.sock', {}, 'har')   # A is Har here: the name decides, not GALE_FRAMES_NAMES

    def test_a_leg_on_a_station_names_its_frames_by_the_host(self):
        # the bare walk.sock is this station's own kiosk, whichever of A and B it is: a swapped pair is named right
        here = socket.gethostname().split('.')[0]
        self.ride('walk.sock', {'GALE_FRAMES_NAMES': f'other,{here}'}, here)

    def ride(self, sockname, extra_env, want_station):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            sock = os.path.join(d, sockname)
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(sock)
            srv.listen(1)
            seen = []

            def serve():
                c, _ = srv.accept()
                buf = b''
                while True:
                    chunk = c.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                    while b'\0' in buf:
                        raw, buf = buf.split(b'\0', 1)
                        m = json.loads(raw)
                        seen.append((m['method'], m.get('sessionId')))
                        res = {'sessionId': 'S1'} if m['method'] == 'Target.attachToTarget' else {}
                        if m['method'] == 'Page.captureScreenshot':
                            res = {'data': JPEG}
                        c.sendall(json.dumps({'id': m['id'], 'result': res}).encode() + b'\0')
            t = threading.Thread(target=serve, daemon=True)
            t.start()
            client = os.path.join(d, 'client.mjs')
            with open(client, 'w') as f:
                f.write(CLIENT)
            out = os.path.join(d, 'frames')
            env = dict(os.environ, GALE_FRAMES_DIR=out, GALE_A_RELAY=sock, GALE_FRAMES_MS='300',
                       NODE_OPTIONS=f'--import {TAP}', **extra_env)
            t0 = time.time()
            r = subprocess.run(['node', client], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertLess(time.time() - t0, 20)
            # the walk's own ids are answered, as before
            self.assertEqual(json.loads(r.stdout), [1, 2, 3])
            shots = [s for s in seen if s[0] == 'Page.captureScreenshot']
            self.assertGreaterEqual(len(shots), 3)
            self.assertTrue(all(s[1] == 'S1' for s in shots))
            with open(os.path.join(out, 'frames.jsonl')) as f:
                rows = [json.loads(x) for x in f]
            self.assertTrue(rows and all(r['station'] == want_station and 'file' in r for r in rows), rows)
            self.assertTrue(os.path.exists(os.path.join(out, rows[0]['file'])))
            self.assertIn(f'frames-tap: {want_station} attached on {sock}', r.stderr)
            # no frame after the walk's detach
            n = len(shots)
            time.sleep(0.8)
            self.assertEqual(n, len([s for s in seen if s[0] == 'Page.captureScreenshot']))


if __name__ == '__main__':
    unittest.main()
