#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/frames_record.py, kiosk_shot.py, frames_gate.mjs and capture_events.py: frames with no walk attached, a walk always
first, and every gap in the record with its reason, which tools/t6_video.py reads.

  python3 -I tests/test_frames_record.py

The kiosk is a fake relay on a Unix socket that serves one client, as gale-kiosk-walk-relay does. kiosk_shot.py runs as it does
over ssh (python3 -I -c SOURCE), with no ssh. No station, no real relay and no network is used."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(REPO, 'tools')
sys.path.insert(0, TOOLS)
import capture_events as ce  # noqa: E402
import frames_record as fr  # noqa: E402
import kiosk_shot as ks  # noqa: E402
import t6_video  # noqa: E402

JPEG = 'iVBORw0KGgo='


def wait_for(what, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return True
        time.sleep(0.02)
    return False


class FakeRelay:
    """One client at a time; a second is closed at once."""

    def __init__(self, path, silent=()):
        self.path, self.silent = path, silent
        self.busy = self.turned_away = 0
        self.seen = []
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(path)
        self.srv.listen(2)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            if self.busy:
                self.turned_away += 1
                c.close()
                continue
            self.busy = 1
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf = b''
        try:
            while d := c.recv(65536):
                buf += d
                while b'\0' in buf:
                    raw, buf = buf.split(b'\0', 1)
                    m = json.loads(raw)
                    self.seen.append(m)
                    if m['method'] in self.silent:
                        continue
                    res = {'Target.getTargets': {'targetInfos': [{'type': 'page', 'targetId': 'w', 'url': 'file:///wait.html'},
                                                                 {'type': 'page', 'targetId': 't', 'url': ks.ORIGIN + 'main'}]},
                           'Target.attachToTarget': {'sessionId': 'S1'},
                           'Page.captureScreenshot': {'data': JPEG}}[m['method']]
                    c.sendall(json.dumps({'id': m['id'], 'result': res}).encode() + b'\0')
        except OSError:
            pass
        finally:
            c.close()
            self.busy = 0

    def close(self):
        self.srv.shutdown(socket.SHUT_RDWR)
        self.srv.close()
        os.unlink(self.path)


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(t.cleanup)
        self.d = t.name
        self.out = os.path.join(self.d, 'frames')
        # a Unix socket's path has 107 bytes: reach it by the directory's descriptor, as TMPDIR may be deep
        fd = os.open(self.d, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        self.sock = f'/proc/{os.getpid()}/fd/{fd}/walk.sock'

    def rows(self, name=fr.EVENTS):
        p = os.path.join(self.out, name)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def frames(self, st='har'):
        return [r for r in self.rows('frames.jsonl') if r['station'] == st and 'file' in r]

    def argv(self, station):
        with open(os.path.join(TOOLS, 'kiosk_shot.py')) as f:
            return [sys.executable, '-I', '-c', f.read(), self.sock]

    def start(self, stations=('har',), link=None, walks=set, gap_s=0.6):
        rec = fr.Recorder(self.out, list(stations), link=link or (lambda st: fr.Link(st, self.argv, retry_s=0.2)),
                          walks=walks, interval_s=0.1, gap_s=gap_s)
        t = threading.Thread(target=rec.run, daemon=True)
        t.start()

        def stop():
            rec.stopping.set()
            t.join(10)
            self.assertFalse(t.is_alive())
        self.addCleanup(stop)
        return rec, stop


class Record(Case):
    def test_a_leg_with_no_walk_attached_is_captured(self):
        relay = FakeRelay(self.sock)
        self.addCleanup(relay.close)
        _, stop = self.start(gap_s=5)
        self.assertTrue(wait_for(lambda: len(self.frames()) >= 5))
        stop()
        f = self.frames()[0]
        self.assertEqual(set(f), {'station', 'at', 'req', 'done', 'file'})      # the format of the walks' taps
        with open(os.path.join(self.out, f['file']), 'rb') as h:
            self.assertEqual(h.read(), b'\x89PNG\r\n\x1a\n')
        self.assertEqual([(r['event'], r['source'], r['reason']) for r in self.rows()],
                         [('start', 'frames:har', 'captured by the recorder'), ('stop', 'frames:har', ce.ENDED)])
        self.assertTrue(all(set(r) == {'event', 'source', 'start', 'end', 'reason'} for r in self.rows()))
        attach = next(m for m in relay.seen if m['method'] == 'Target.attachToTarget')
        self.assertEqual(attach['params']['targetId'], 't')                     # gale-web, not the first page
        self.assertEqual({m['method'] for m in relay.seen},
                         {'Target.getTargets', 'Target.attachToTarget', 'Page.captureScreenshot'})
        self.assertFalse(os.listdir(os.path.join(self.out, 'hold')))

    def test_a_capture_that_stops_and_restarts_is_one_gap_with_its_reason(self):
        relay = FakeRelay(self.sock)
        self.start()
        self.assertTrue(wait_for(lambda: self.frames()))
        relay.close()                                                           # --fresh restarts the kiosk
        self.assertTrue(wait_for(lambda: any(r['event'] == 'stop' for r in self.rows())))   # written while it lasts
        relay = FakeRelay(self.sock)
        self.addCleanup(relay.close)
        self.assertTrue(wait_for(lambda: len(self.rows()) >= 4))
        first, stopped, gap, again = self.rows()[:4]
        self.assertEqual([r['event'] for r in (first, stopped, gap, again)], ['start', 'stop', 'gap', 'start'])
        self.assertIn('the kiosk is not running', gap['reason'])
        self.assertEqual(stopped['start'], gap['start'])
        self.assertEqual(gap['end'], again['start'])
        ats = [f['at'] / 1000 for f in self.frames()]
        self.assertIn(gap['start'], ats)
        self.assertIn(gap['end'], ats)
        self.assertFalse([a for a in ats if gap['start'] < a < gap['end']])

    def test_a_lost_link_is_a_reason_and_is_opened_again(self):
        relay = FakeRelay(self.sock)
        self.addCleanup(relay.close)
        rec, _ = self.start(link=lambda st: fr.Link(st, self.argv, retry_s=1.0))
        self.assertTrue(wait_for(lambda: self.frames()))
        rec.links['har'].proc.kill()
        self.assertTrue(wait_for(lambda: [r for r in self.rows() if r['event'] == 'gap']))
        self.assertIn('the link to har ended', [r for r in self.rows() if r['event'] == 'gap'][0]['reason'])

    def test_a_walk_with_a_tap_is_no_gap_and_one_without_is(self):
        relay = FakeRelay(self.sock)
        self.addCleanup(relay.close)
        rec, _ = self.start()
        self.assertTrue(wait_for(lambda: self.frames()))
        walk = socket.socket(socket.AF_UNIX)
        self.addCleanup(walk.close)
        while True:                       # as a Python walk does: turned away, it tries again
            walk.connect(self.sock)
            time.sleep(0.05)
            walk.setblocking(False)
            try:
                if walk.recv(1) == b'':
                    walk.close()
                    walk = socket.socket(socket.AF_UNIX)
                    continue
            except BlockingIOError:
                break
        time.sleep(0.3)
        before = len(relay.seen)
        w = fr.frames_tap.FrameWriter(self.out, 'har')
        for _ in range(12):               # the walk's own tap: 1.2 s, twice the gap
            w.frame(w.ms(), w.ms(), JPEG)
            time.sleep(0.1)
        self.assertEqual([r['event'] for r in self.rows()], ['start'])
        w.error('TimeoutError: no answer in 15 s')
        self.assertTrue(wait_for(lambda: len(self.rows()) >= 2))
        self.assertEqual(len(relay.seen), before)     # the walk's connection had the relay to itself
        self.assertEqual(self.rows()[1]['event'], 'stop')
        walk.close()
        self.assertTrue(wait_for(lambda: len(self.rows()) >= 4))
        self.assertIn('a walk has', self.rows()[2]['reason'])
        self.assertIn("a walk's tap: TimeoutError", self.rows()[2]['reason'])

    def test_t3s_unit_on_one_station_leaves_both_alone(self):
        class FakeLink:
            unit = False
            asked = {'gangleri': 0, 'har': 0}

            def __init__(self, st):
                self.st = st

            def ask(self):
                self.asked[self.st] += 1
                if self.st == 'gangleri' and self.unit:
                    return {'why': 'gale-roundtrip.service runs', 'roundtrip': True, 'held': 0.0}
                return {'data': JPEG, 'held': 0.0}

            def close(self):
                pass
        self.start(('gangleri', 'har'), link=FakeLink)
        self.assertTrue(wait_for(lambda: self.frames('har') and self.frames('gangleri')))
        FakeLink.unit = True
        self.assertTrue(wait_for(lambda: [r for r in self.rows() if r['event'] == 'stop' and r['source'] == 'frames:har']))
        n = FakeLink.asked['har']
        time.sleep(0.5)
        self.assertEqual(FakeLink.asked['har'], n)
        FakeLink.unit = False
        self.assertTrue(wait_for(lambda: len([r for r in self.rows() if r['event'] == 'gap']) == 2))
        for r in self.rows():
            if r['event'] == 'gap':
                self.assertIn('gale-roundtrip.service runs', r['reason'])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_a_node_walk_starts_only_when_the_recorder_has_let_go(self):
        relay = FakeRelay(self.sock)
        self.addCleanup(relay.close)
        rec, _ = self.start(walks=fr.node_walks)
        self.assertTrue(wait_for(lambda: self.frames()))
        script = ("const fs=require('fs');const held=fs.existsSync(process.env.GALE_FRAMES_DIR+'/hold/har');"
                  "console.log(JSON.stringify([held,Date.now()]));setTimeout(()=>console.log(Date.now()),900)")
        env = dict(os.environ, GALE_FRAMES_DIR=self.out, GALE_B_RELAY='/x/har-kiosk.sock',
                   NODE_OPTIONS=f"--import {os.path.join(TOOLS, 'frames_gate.mjs')}")
        r = subprocess.run(['node', '-e', script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        (held, a), b = (json.loads(x) for x in r.stdout.split('\n')[:2])
        self.assertTrue(held)
        self.assertTrue(wait_for(lambda: [r for r in self.rows() if r['event'] == 'gap']))
        self.assertFalse([f for f in self.frames() if a <= f['done'] <= b])
        self.assertIn('a node walk runs', [r for r in self.rows() if r['event'] == 'gap'][0]['reason'])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_gate_lets_a_walk_go_when_no_recorder_lives(self):
        os.makedirs(os.path.join(self.out, 'hold'))
        dead = subprocess.Popen(['true'])
        dead.wait()
        for pid in (None, dead.pid):
            if pid:
                with open(os.path.join(self.out, 'hold', 'pid'), 'w') as f:
                    f.write(str(pid))
            env = dict(os.environ, GALE_FRAMES_DIR=self.out, GALE_A_RELAY='/x/har-kiosk.sock',
                       NODE_OPTIONS=f"--import {os.path.join(TOOLS, 'frames_gate.mjs')}")
            t0 = time.monotonic()
            self.assertEqual(subprocess.run(['node', '-e', '0'], env=env, timeout=30).returncode, 0)
            self.assertLess(time.monotonic() - t0, 10)

    def test_the_command_ends_its_record_on_sigterm(self):
        bin = os.path.join(self.d, 'bin')
        os.mkdir(bin)
        with open(os.path.join(bin, 'ssh'), 'w') as f:       # a station that cannot be reached
            f.write('#!/bin/sh\nexit 255\n')
        os.chmod(f.name, 0o755)
        p = subprocess.Popen([sys.executable, '-I', os.path.join(TOOLS, 'frames_record.py'), self.out, 'har'],
                             env=dict(os.environ, PATH=bin + ':' + os.environ['PATH']))
        self.addCleanup(p.kill)
        self.assertTrue(wait_for(lambda: self.rows()))       # over GAP_S: the stop is there before the end
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(10), 0)
        self.assertEqual([r['event'] for r in self.rows()], ['stop', 'gap', 'stop'])
        self.assertIn('the link to har ended', self.rows()[1]['reason'])
        self.assertTrue(ce.ended(self.rows(), 'frames:har'))


class Script(Case):
    def test_t6_record_captures_both_stations_through_legs_with_no_walk(self):
        """The whole script, with an ssh that reaches nothing and a menu that attaches no walk."""
        bin, menu, run = (os.path.join(self.d, x) for x in ('bin', 'menu', 'run'))
        for p in (bin, os.path.join(menu, 'scripts'), os.path.join(menu, 'apps', 'gale-web', 'node_modules')):
            os.makedirs(p)
        with open(os.path.join(bin, 'ssh'), 'w') as f:
            f.write('#!/bin/bash\ncase "${@: -1}" in\n  date*) date +%s.%N ;;\n'
                    f"  'python3 -I -c '*) while read -r _; do echo '{{\"data\":\"{JPEG}\",\"held\":0.0}}'; done ;;\n"
                    '  *) exec sleep 60 ;;\nesac\n')
        os.chmod(f.name, 0o755)
        with open(os.path.join(menu, 'scripts', 'test-menu.sh'), 'w') as f:
            f.write('echo "== T2 on both stations"; sleep 2; echo "== the bench key"; sleep 1\n')
        for c in (['init', '-q'], ['-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 't']):
            subprocess.run(['git', '-C', menu, *c], check=True)
        r = subprocess.run(['bash', os.path.join(TOOLS, 't6_record.sh'), '--menu-checkout', menu, run], capture_output=True, text=True,
                           timeout=60, env=dict(os.environ, PATH=bin + ':' + os.environ['PATH']))
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(run, 'meta.json')) as f:
            meta = json.load(f)
        self.assertEqual(meta['taps_ended_before_the_run_did'], [])
        self.assertEqual(meta['tap_exit']['frames-record'], 0)
        self.out = os.path.join(run, 'frames')
        for st in t6_video.STATIONS:
            self.assertGreaterEqual(len([x for x in self.frames(st) if meta['start'] <= x['at'] / 1000 <= meta['end']]), 2)
            self.assertTrue(ce.ended(self.rows(), f'frames:{st}'))
        self.assertEqual(t6_video.recorded_gaps(run, meta, meta['end'] - meta['start'] + 3.0), {'gangleri': [], 'har': []})


class Shot(Case):
    def test_a_silent_kiosk_is_let_go_in_time_and_its_ids_are_never_used_again(self):
        relay = FakeRelay(self.sock, silent=('Page.captureScreenshot',))
        self.addCleanup(relay.close)
        for _ in range(2):
            t0 = time.monotonic()
            with self.assertRaisesRegex(ks.NoPicture, 'no picture in 0.3 s'):
                ks.picture(self.sock, hold_s=0.3)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertTrue(wait_for(lambda: not relay.busy))
        ids = [m['id'] for m in relay.seen]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(fr.frames_tap.FIRST_ID * 1.5 <= i < 1 << 30 for i in ids))

    def test_the_roundtrip_unit_and_a_held_relay_are_seen_without_connecting(self):
        ev = os.path.join(self.d, 'cgroup.events')
        with open(ev, 'w') as f:
            f.write('populated 1\nfrozen 0\n')
        self.assertTrue(ks.answer('/nowhere', unit=ev, table='/dev/null')['roundtrip'])
        table = os.path.join(self.d, 'unix')
        head = 'Num       RefCount Protocol Flags    Type St Inode Path\n'
        listening = '0000000000000000: 00000002 00000000 00010000 0001 01 1 /r/walk.sock\n'
        with open(table, 'w') as f:
            f.write(head + listening)
        self.assertFalse(ks.relay_held('/r/walk.sock', table))
        with open(table, 'a') as f:
            f.write('0000000000000000: 00000003 00000000 00000000 0001 03 2 /r/walk.sock\n')
        self.assertEqual(ks.answer('/r/walk.sock', unit='/none', table=table)['why'], 'a walk has the kiosk relay')


class Builder(Case):
    META = {'start': 1000.0, 'end': 1097.0, 'clock_before': {}, 'clock_after': {}}

    def run_dir(self):
        """Har's frames are 1 s apart but for t+20 to t+50; Gangleri's go on throughout."""
        from PIL import Image
        for st in t6_video.STATIONS:
            os.makedirs(os.path.join(self.out, st))
        with open(os.path.join(self.d, 'meta.json'), 'w') as f:
            json.dump(self.META, f)
        with open(os.path.join(self.d, 'leg.log'), 'w') as f:
            f.write('1001.000 == T2 on both stations\n')
        with open(os.path.join(self.out, 'frames.jsonl'), 'w') as f:
            for st in t6_video.STATIONS:
                Image.new('RGB', (64, 40)).save(os.path.join(self.out, st, 'a.jpg'))
                for t in range(0, 101, 4):
                    if st == 'gangleri' or not 20 < t < 50:
                        f.write(json.dumps({'station': st, 'at': (1000 + t) * 1000, 'file': f'{st}/a.jpg'}) + '\n')

    def test_gaps_are_the_records_not_the_frames(self):
        self.run_dir()
        log = ce.EventLog(os.path.join(self.out, fr.EVENTS))
        g = ce.Continuity(log, 'frames:gangleri', 998.0, 5)
        g.captured(998.5)
        g.note('the kiosk is not running (no walk relay)')
        g.captured(1030.0)                       # its frames alone show no gap
        g.note('short')
        g.captured(1037.0)                       # recorded, too short for the transcript
        for t in range(1038, 1101):
            g.captured(float(t))
        g.finish(1100.0)
        h = ce.Continuity(log, 'frames:har', 998.0, 5)
        for t in range(999, 1101):
            h.captured(float(t))                 # the record has none where the frames do
        h.finish(1100.0)
        out = os.path.join(self.d, 'out')
        os.makedirs(out)
        plan = t6_video.frame_plan(self.d, out, 100.0)
        self.assertEqual(plan['gangleri']['gaps'], [(0.0, 30.0, 'the kiosk is not running (no walk relay)')])
        self.assertEqual(plan['har']['gaps'], [])
        self.assertEqual(plan['har']['gaps_from'], 'record')
        _, lines = t6_video.subs(self.d, out)
        self.assertEqual(lines, [])
        with open(os.path.join(out, 't6-capture-notices.jsonl')) as f:
            notices = [json.loads(x) for x in f]
        self.assertEqual([(n['t'], n['station'], n['kind'], n['reason']) for n in notices],
                         [(0.0, 'gangleri', 'no picture yet', 'the kiosk is not running (no walk relay)'),
                          (30.0, 'gangleri', 'pictures again', 'the kiosk is not running (no walk relay)')])

    def test_a_run_with_no_record_is_inferred_and_says_so(self):
        self.run_dir()
        out = os.path.join(self.d, 'out')
        os.makedirs(out)
        plan = t6_video.frame_plan(self.d, out, 100.0)
        self.assertEqual([g[:2] for g in plan['har']['gaps']], [(30.0, 52.0)])
        self.assertEqual(plan['har']['gaps_from'], 'inferred')
        self.assertIn('inferred', plan['har']['gaps'][0][2])

    def test_a_record_cut_off_in_a_gap_leaves_it_open(self):
        p = os.path.join(self.out, fr.EVENTS)
        c = ce.Continuity(ce.EventLog(p), 'audio:har', 0.0, 5)
        c.captured(1.0)
        c.note('the device was lost')
        c.tick(10.0)
        with open(p, 'a') as f:
            f.write('{"event":"ga')
        rows = ce.read(p)
        self.assertEqual(ce.gaps(rows, 'audio:har', 60.0), [(1.0, 60.0, 'the device was lost')])
        self.assertEqual(ce.gaps(rows, 'frames:har', 60.0), [])
        self.assertFalse(ce.ended(rows, 'audio:har'))


if __name__ == '__main__':
    unittest.main()
