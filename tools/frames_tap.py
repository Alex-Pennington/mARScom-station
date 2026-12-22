# SPDX-License-Identifier: GPL-3.0-or-later
"""Kiosk frames from inside a Python walk: the Python side of apps/gale-web/e2e-roundtrip/frames-tap.mjs.

The kiosk's walk relay serves one client, and the harness's Python walks (tools/agent_walk.py: --fresh, T2, the payload,
Group/AnyCall/AllCall and LQA legs) hold it while they run, so no second client can take pictures then. KioskCDP.open
calls attach() once its page session is up. With GALE_FRAMES_DIR set, a thread takes Page.captureScreenshot on that same
connection and session, at a steady pace, until KioskCDP.close calls stop(). With it unset, attach() returns None and
nothing else runs: this module is not even imported (agent_walk.py checks the variable first).

The tap is passive. It sends only Page.captureScreenshot, with ids from FIRST_ID up (far from the walk's own, as in the
Node tap). Their answers go to the tap's own wait slots in the walk's `waiting` table, so the walk's handlers never see
them, and the walk's own ids, timing and verdicts are untouched. Any tap failure is a line in frames.jsonl, never the walk's.

Between walks, and in a leg with none, tools/frames_record.py takes the frames, and it alone writes the record of gaps
(capture-events.jsonl, tools/capture_events.py), from the rows of every writer.

The format is the Node recorder's (frames.mjs FrameRecorder), one writer's worth of it, so tools/t6_video.py reads both:
  GALE_FRAMES_DIR/frames.jsonl           one JSON line per frame: {station, at, req, done, file}, or {station, at, error}
  GALE_FRAMES_DIR/<station>/<at>.jpg     the frame; at is epoch ms, the middle of the request and its answer
  GALE_FRAMES_NAMES station names for A and B when the socket's name has none ("gangleri,har"), GALE_FRAMES_MS the pace (1000)
"""
import base64
import json
import os
import re
import socket
import threading
import time

FIRST_ID = 400_000_000
STOP_WAIT_S = 2.0


class FrameWriter:
    """The one writer of the frame format: a JPEG named by its capture time and a line in frames.jsonl."""

    def __init__(self, dir, station, now=time.time):
        self.station = station
        self.dir = os.path.join(dir, station)
        self.log = os.path.join(dir, 'frames.jsonl')
        self.now = now
        os.makedirs(self.dir, exist_ok=True)

    def ms(self):
        return int(self.now() * 1000)

    def _line(self, row):
        with open(self.log, 'a') as f:   # one write per line: appended whole, as the Node writer's appendFileSync
            f.write(json.dumps(row, separators=(',', ':')) + '\n')

    def frame(self, req, done, data_b64):
        at = round((req + done) / 2)   # the page was drawn somewhere between the request and the answer
        with open(os.path.join(self.dir, f'{at}.jpg'), 'wb') as f:
            f.write(base64.b64decode(data_b64))
        self._line({'station': self.station, 'at': at, 'req': req, 'done': done, 'file': f'{self.station}/{at}.jpg'})

    def error(self, why):
        self._line({'station': self.station, 'at': self.ms(), 'error': str(why)[:200]})


def station_of(path, env=os.environ):
    """The station a relay socket belongs to: <station>-kiosk.sock (agent_walk's forward), else the station this host is
    (the walk run on the station itself uses the relay's own socket)."""
    m = re.search(r'(gangleri|har)-kiosk\.sock$', str(path or ''))
    if m:
        return m.group(1)
    here = socket.gethostname().split('.')[0]
    names = env.get('GALE_FRAMES_NAMES', 'gangleri,har').split(',')
    return here if here in names else None


class FrameTap:
    def __init__(self, cdp, writer, interval_s=1.0, wait_s=15.0):
        self.cdp, self.writer = cdp, writer
        self.interval_s, self.wait_s = interval_s, wait_s
        self.nid = FIRST_ID
        self.running = False
        self.thread = None

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        t = self.thread
        if t and t is not threading.current_thread():
            t.join(STOP_WAIT_S)

    def _shot(self):
        c = self.cdp
        self.nid += 1
        mid = self.nid
        slot = [threading.Event(), None]
        c.waiting[mid] = slot   # the walk's reader hands the answer here, not to its handlers
        try:
            msg = {'id': mid, 'method': 'Page.captureScreenshot', 'params': {'format': 'jpeg', 'quality': 60},
                   'sessionId': c.session}
            c._send(json.dumps(msg).encode() + b'\0')
            if not slot[0].wait(self.wait_s):
                raise TimeoutError('no answer in 15 s')
        finally:
            c.waiting.pop(mid, None)
        r = slot[1]
        if 'error' in r:
            raise RuntimeError(str((r['error'] or {}).get('message', 'error')) if isinstance(r['error'], dict) else r['error'])
        data = r.get('result', {}).get('data')
        if not isinstance(data, str):
            raise RuntimeError('Page.captureScreenshot gave no image')
        return data

    def _run(self):
        w = self.writer
        while self.running and not getattr(self.cdp, 'closed', False):
            t0 = w.ms()
            try:
                data = self._shot()
                w.frame(t0, w.ms(), data)
            except Exception as e:
                try:
                    w.error(f'{type(e).__name__}: {e}')
                except Exception:
                    pass
            wait = self.interval_s - (w.ms() - t0) / 1000.0
            end = time.monotonic() + max(wait, 0)
            while self.running and time.monotonic() < end:
                time.sleep(min(0.05, max(end - time.monotonic(), 0)))


def attach(cdp, path, env=os.environ):
    """A started FrameTap on cdp (a KioskCDP with its session), or None when GALE_FRAMES_DIR is unset or the socket is no station's."""
    d = env.get('GALE_FRAMES_DIR')
    if not d:
        return None
    try:
        st = station_of(path, env)
        if not st:
            return None
        ms = float(env.get('GALE_FRAMES_MS') or 1000)
        tap = FrameTap(cdp, FrameWriter(d, st), interval_s=ms / 1000.0)
        tap.start()
        return tap
    except Exception:
        return None
