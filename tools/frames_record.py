#!/usr/bin/env python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""Kiosk frames through a whole run, walk or no walk, and the record of every gap (tools/t6_record.sh starts it).

    frames_record.py FRAMES_DIR [STATION...]        until SIGTERM or SIGINT; STATION is an ssh host (gangleri har)

The walks' own taps (tools/frames_tap.py, apps/gale-web/e2e-roundtrip/frames-tap.mjs) take frames only while a walk is
attached. This takes one a second (GALE_FRAMES_MS) for each station at every other time, through tools/kiosk_shot.py on the
station, in the same format (FrameWriter: frames.jsonl, <station>/<ms>.jpg).

The kiosk's walk relay serves one client, so a walk always comes first:
  - a picture holds the relay for a moment only, and after one that was held long the next waits HELD_REST times as long.
    A Python walk turned away in that moment tries again by itself (agent_walk.py kiosk_connect, kiosk_check_open); the
    pace is uneven on purpose, so its tries at whole seconds do not keep meeting ours.
  - a node walk does not try again. Each has GALE_A_RELAY or GALE_B_RELAY in its environment, naming <station>-kiosk.sock.
    While a process like that is alive the station is left alone, and FRAMES_DIR/hold/<station> says so. The walk itself waits for
    that file before it runs (tools/frames_gate.mjs), so no picture is under way when it connects.
  - T3 runs on Gangleri as gale-roundtrip.service, where neither can be seen: both stations are left alone while it runs.

FRAMES_DIR/capture-events.jsonl (tools/capture_events.py) has the starts, stops and gaps of "frames:<station>". It is made
from frames.jsonl, so a frame from any writer counts, and a time when a walk held the relay and its own tap took frames is
no gap. The reasons are what each refused picture, and each error row of a walk's tap, said.
"""
import json
import os
import queue
import random
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import capture_events  # noqa: E402
import frames_tap  # noqa: E402

EVENTS = 'capture-events.jsonl'
GAP_S = 5.0            # no frame for this long is a gap in the record
ANSWER_S = 10.0        # a station that does not answer in this is asked again on a new link
RETRY_S = 5.0          # between links
HELD_REST = 3.0
JITTER = 0.15
TICK_S = 0.25
WALK_ENV = re.compile(rb'(?:^|\0)GALE_[AB]_RELAY=[^\0]*?([A-Za-z0-9_]+)-kiosk\.sock(?=\0|$)')


def ssh_argv(station):
    with open(os.path.join(HERE, 'kiosk_shot.py')) as f:
        src = f.read()
    return ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15', station,
            shlex.join(['python3', '-I', '-c', src])]


def node_walks(proc='/proc'):
    """The stations whose relay some live process was given in GALE_A_RELAY or GALE_B_RELAY."""
    out = set()
    for pid in os.listdir(proc):
        if pid.isdigit():
            try:
                with open(os.path.join(proc, pid, 'environ'), 'rb') as f:
                    out.update(m.decode() for m in WALK_ENV.findall(f.read()))
            except OSError:
                pass       # gone, or another account's
    return out


class Link:
    """A station's kiosk_shot.py: ask() gives its answer to one line, or {"why"} when there is none."""

    def __init__(self, station, argv=ssh_argv, answer_s=ANSWER_S, retry_s=RETRY_S):
        self.station, self.argv, self.answer_s, self.retry_s = station, argv, answer_s, retry_s
        self.proc = self.lines = None
        self.next_try = 0.0
        self.lost = ''
        self.closed = False

    def _open(self):
        self.proc = subprocess.Popen(self.argv(self.station), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.lines = queue.Queue()

        def read(out, lines):
            with out:
                for line in out:
                    lines.put(line)
            lines.put(None)
        threading.Thread(target=read, args=(self.proc.stdout, self.lines), daemon=True).start()

    def _drop(self, why):
        self._kill()
        self.next_try = time.monotonic() + self.retry_s
        self.lost = why
        return {'why': why}

    def ask(self):
        if self.proc is None:
            if self.closed or time.monotonic() < self.next_try:
                return {'why': self.lost}
            self._open()
        proc, lines = self.proc, self.lines
        try:
            proc.stdin.write('shot\n')
            proc.stdin.flush()
            line = lines.get(timeout=self.answer_s)
            if line is not None:
                return json.loads(line)
        except queue.Empty:
            return self._drop(f'{self.station} did not answer in {self.answer_s:g} s')
        except (OSError, ValueError):
            pass
        return self._drop(f'the link to {self.station} ended')

    def close(self):
        self.closed = True
        self._kill()

    def _kill(self):
        p, self.proc = self.proc, None
        if p:
            p.kill()
            p.wait()
            try:
                p.stdin.close()
            except OSError:
                pass


class Recorder:
    def __init__(self, dir, stations, link=Link, walks=node_walks, interval_s=1.0, gap_s=GAP_S, now=time.time):
        self.dir, self.stations, self.walks, self.now = dir, stations, walks, now
        self.interval_s = interval_s
        self.stopping = threading.Event()
        self.lock = threading.Lock()       # the continuity of every station
        self.roundtrip = set()             # stations whose last answer said T3's unit runs there
        self.log = os.path.join(dir, 'frames.jsonl')
        self.pos = 0
        os.makedirs(os.path.join(dir, 'hold'), exist_ok=True)
        with open(os.path.join(dir, 'hold', 'pid'), 'w') as f:
            f.write(str(os.getpid()))
        events = capture_events.EventLog(os.path.join(dir, EVENTS))
        begin = now()
        self.track = {st: capture_events.Continuity(events, f'frames:{st}', begin, gap_s) for st in stations}
        self.own = {st: set() for st in stations}      # our frames' files, to tell them from a walk's
        self.links = {st: link(st) for st in stations}
        self.writers = {st: frames_tap.FrameWriter(dir, st, now) for st in stations}

    def note(self, st, why):
        with self.lock:
            if not self.stopping.is_set():      # the end of our own links is no reason for a gap
                self.track[st].note(why)

    def left_to_a_walk(self, st):
        """Why this station is left alone now, or None. The hold file goes before the look and comes back after it, so a
        node walk that starts after the look finds no file and waits for the next one."""
        hold = os.path.join(self.dir, 'hold', st)
        try:
            os.unlink(hold)
        except FileNotFoundError:
            pass
        if st in self.walks():
            with open(hold, 'w'):
                pass
            return 'a node walk runs: the relay is left to it'
        if self.roundtrip - {st}:
            return 'gale-roundtrip.service runs: the relay is left to its walks'
        return None

    def shot(self, st):
        """One try at a picture; the seconds the relay was held for it."""
        why = self.left_to_a_walk(st)
        if why:
            self.note(st, why)
            return 0.0
        w = self.writers[st]
        req = w.ms()
        r = self.links[st].ask()
        done = w.ms()
        if 'held' in r:                    # the station itself answered: a lost link does not end T3
            (self.roundtrip.add if r.get('roundtrip') else self.roundtrip.discard)(st)
        if 'data' in r:
            at = round((req + done) / 2)
            with self.lock:
                self.own[st].add(f'{st}/{at}.jpg')
            w.frame(req, done, r['data'])
        else:
            self.note(st, r.get('why') or 'the station gave no picture and no reason')
        return float(r.get('held') or 0.0)

    def station_loop(self, st):
        while not self.stopping.is_set():
            t0 = time.monotonic()
            try:
                held = self.shot(st)
            except Exception as e:         # never silent, never the end of the capture
                self.note(st, f'recorder: {type(e).__name__}: {e}')
                held = 0.0
            pace = self.interval_s * random.uniform(1 - JITTER, 1 + JITTER)
            self.stopping.wait(max(pace - (time.monotonic() - t0), HELD_REST * held, 0.02))

    def follow(self):
        """The rows any writer has added to frames.jsonl, into the stations' continuity."""
        try:
            with open(self.log, 'rb') as f:
                f.seek(self.pos)
                new = f.read()
        except FileNotFoundError:
            return
        whole = new[:new.rfind(b'\n') + 1]
        self.pos += len(whole)
        rows = []
        for line in whole.splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get('station') in self.track and isinstance(r.get('at'), (int, float)):
                rows.append(r)
        with self.lock:
            for r in sorted(rows, key=lambda r: r['at']):
                st = r['station']
                if 'file' in r:
                    mine = r['file'] in self.own[st]
                    self.own[st].discard(r['file'])
                    self.track[st].captured(r['at'] / 1000.0, 'the recorder' if mine else "a walk's tap")
                else:
                    self.track[st].note(f"a walk's tap: {r.get('error')}")

    def run(self):
        ts = [threading.Thread(target=self.station_loop, args=(st,), daemon=True) for st in self.stations]
        for t in ts:
            t.start()
        while not self.stopping.wait(TICK_S):
            self.follow()
            with self.lock:
                for c in self.track.values():
                    c.tick(self.now())
        for ln in self.links.values():     # ends a wait for an answer
            ln.close()
        for t in ts:
            t.join(2)
        self.follow()
        with self.lock:
            for c in self.track.values():
                c.finish(self.now())
        for name in ['pid', *self.stations]:
            try:
                os.unlink(os.path.join(self.dir, 'hold', name))
            except FileNotFoundError:
                pass


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    rec = Recorder(argv[0], argv[1:] or ['gangleri', 'har'], interval_s=float(os.environ.get('GALE_FRAMES_MS') or 1000) / 1000)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: rec.stopping.set())
    rec.run()
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
