# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/frames_tap.py: a Python walk's kiosk connection also takes frames, in the Node tap's format, and the walk never sees them.

A fake relay (a Unix socket, \\0-ended JSON) answers a KioskCDP's open and Page.captureScreenshot. With GALE_FRAMES_DIR set the
walk's connection yields frames.jsonl and <station>/<ms>.jpg; unset, no file is made and the relay is sent nothing extra."""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'tools'))
import agent_walk as aw  # noqa: E402
import frames_tap  # noqa: E402

JPEG = 'iVBORw0KGgo='


def fake_relay(path, seen):
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(1)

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
                seen.append(m)
                res = {}
                if m['method'] == 'Target.getTargets':
                    res = {'targetInfos': [{'type': 'page', 'targetId': 't', 'url': aw.KIOSK_ORIGIN}]}
                elif m['method'] == 'Target.attachToTarget':
                    res = {'sessionId': 'S1'}
                elif m['method'] == 'Page.captureScreenshot':
                    res = {'data': JPEG}
                c.sendall(json.dumps({'id': m['id'], 'result': res}).encode() + b'\0')
    threading.Thread(target=serve, daemon=True).start()
    return srv


class PythonFramesTap(unittest.TestCase):
    def walk(self, env):
        old = {k: os.environ.get(k) for k in ('GALE_FRAMES_DIR', 'GALE_FRAMES_MS', 'GALE_FRAMES_NAMES')}
        for k in old:
            os.environ.pop(k, None)
        os.environ.update(env)
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
                sock = os.path.join(d, 'har-kiosk.sock')
                seen = []
                srv = fake_relay(sock, seen)
                c = aw.KioskCDP(sock)
                c.open()
                walk_answer = c.call('Runtime.evaluate', {'expression': '1'})
                time.sleep(1.3)
                c.close(let_go_s=0)
                srv.close()
                return d, seen, walk_answer, c
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_frames_in_the_shared_format(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as out:
            _, seen, ans, c = self.walk({'GALE_FRAMES_DIR': out, 'GALE_FRAMES_MS': '300'})
            shots = [m for m in seen if m['method'] == 'Page.captureScreenshot']
            self.assertGreaterEqual(len(shots), 3)
            self.assertTrue(all(m['sessionId'] == 'S1' and m['id'] >= frames_tap.FIRST_ID for m in shots))
            rows = [json.loads(x) for x in open(os.path.join(out, 'frames.jsonl'))]
            self.assertTrue(rows and all(r['station'] == 'har' and set(r) == {'station', 'at', 'req', 'done', 'file'} for r in rows), rows)
            self.assertEqual(rows[0]['file'], f"har/{rows[0]['at']}.jpg")
            self.assertEqual(rows[0]['at'], round((rows[0]['req'] + rows[0]['done']) / 2))
            self.assertEqual(open(os.path.join(out, rows[0]['file']), 'rb').read(), b'\x89PNG\r\n\x1a\n')
            self.assertEqual(ans, {})
            # none after close
            n = len([m for m in seen if m['method'] == 'Page.captureScreenshot'])
            time.sleep(0.8)
            self.assertEqual(n, len([m for m in seen if m['method'] == 'Page.captureScreenshot']))
            self.assertEqual(c.waiting, {})

    def test_off_means_no_files_and_nothing_extra_sent(self):
        d, seen, ans, c = self.walk({})
        self.assertEqual([m['method'] for m in seen],
                         ['Target.getTargets', 'Target.attachToTarget', 'Page.enable', 'Runtime.enable', 'Network.enable',
                          'Runtime.evaluate', 'Target.detachFromTarget'])
        self.assertEqual([m['id'] for m in seen], [1, 2, 3, 4, 5, 6, 7])
        self.assertIsNone(c.frames)

    def test_concurrent_sends_arrive_whole(self):
        # the walk and the tap send from two threads through KioskCDP._send: every message is whole at the relay
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            sock = os.path.join(d, 'har-kiosk.sock')
            seen = []
            srv = fake_relay(sock, seen)
            c = aw.KioskCDP(sock)
            c.open()
            big = 'x' * 200_000   # larger than a socket buffer: sendall writes it in pieces
            n = 300

            def walk():
                for i in range(n):
                    c.call('Runtime.evaluate', {'expression': big if i % 3 == 0 else '1'}, timeout=30)

            def tap():
                for i in range(n):
                    c._send(json.dumps({'id': frames_tap.FIRST_ID + 1 + i, 'method': 'Page.captureScreenshot', 'params': {},
                                        'sessionId': c.session}).encode() + b'\0')

            ts = [threading.Thread(target=walk), threading.Thread(target=tap)]
            [t.start() for t in ts]
            [t.join(60) for t in ts]
            time.sleep(0.5)
            c.close(let_go_s=0)
            srv.close()
            self.assertEqual(len([m for m in seen if m['method'] == 'Runtime.evaluate']), n)
            self.assertEqual(len([m for m in seen if m['method'] == 'Page.captureScreenshot']), n)

    def test_station_of(self):
        self.assertEqual(frames_tap.station_of('/x/gangleri-kiosk.sock'), 'gangleri')
        here = socket.gethostname().split('.')[0]   # a leg on a station: its own bare walk.sock, named by the host, never by position
        self.assertEqual(frames_tap.station_of('/run/gale-kiosk-walk/walk.sock', {'GALE_FRAMES_NAMES': f'other,{here}'}), here)
        self.assertIsNone(frames_tap.station_of('/run/gale-kiosk-walk/walk.sock', {'GALE_FRAMES_NAMES': 'nobody'}))


if __name__ == '__main__':
    unittest.main()
