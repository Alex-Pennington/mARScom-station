# SPDX-License-Identifier: GPL-3.0-or-later
"""The record of when a capture ran, when it did not, and why: one JSON object per line, for any capture (kiosk frames,
receive audio).

  {"event": "start", "source": S, "start": T, "end": null, "reason": R}   captures of S began, or began again, at T
  {"event": "stop",  "source": S, "start": T, "end": null, "reason": R}   the last capture of S before it stopped was at T
  {"event": "gap",   "source": S, "start": T, "end": U,    "reason": R}   nothing was captured from T to U: written when it ends

Times are epoch seconds on the clock of the host that writes the record. A source is "<kind>:<name>", as "frames:har".
A stop is written as soon as it is seen, so a recorder that dies in a gap still leaves the gap's start and first reason. The
gap row that follows is the whole of it, with every reason seen. A stop with no gap after it is still open; the
recorder's own end is a stop whose reason is ENDED.
"""
import json
import os
import threading

ENDED = 'the recorder was stopped'
NO_REASON = 'the recorder was given no reason'
REASONS_MAX = 5


class EventLog:
    """The one writer of a record."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def write(self, event, source, reason, start, end=None):
        row = {'event': event, 'source': source, 'start': round(start, 3), 'end': None if end is None else round(end, 3),
               'reason': str(reason)[:600]}
        with self.lock, open(self.path, 'a') as f:
            f.write(json.dumps(row, separators=(',', ':')) + '\n')


class Continuity:
    """One source's continuity. captured(t) for each capture, note(why) for each reason there was none, tick(now) at any
    pace, finish(now) once. More than gap_s without a capture is a gap, from the last capture (or from begin) to the next."""

    def __init__(self, log, source, begin, gap_s):
        self.log, self.source, self.gap_s = log, source, gap_s
        self.last = begin
        self.reasons = []
        self.started = self.stopped = False

    def why(self):
        return '; then '.join(self.reasons) or NO_REASON

    def note(self, reason):
        reason = str(reason)[:200]
        if reason not in self.reasons and len(self.reasons) < REASONS_MAX:
            self.reasons.append(reason)

    def tick(self, now):
        if not self.stopped and now - self.last > self.gap_s:
            self.stopped = True
            self.log.write('stop', self.source, self.why(), self.last)

    def captured(self, t, by='the recorder'):
        if t < self.last:      # two writers can finish out of order
            return
        self.tick(t)
        if self.stopped:
            self.log.write('gap', self.source, self.why(), self.last, t)
        if self.stopped or not self.started:
            self.log.write('start', self.source, f'captured by {by}', t)
        self.started, self.stopped = True, False
        self.last = t
        self.reasons = []

    def finish(self, now, reason=ENDED):
        self.tick(now)
        if self.stopped:
            self.log.write('gap', self.source, self.why(), self.last, now)
        self.log.write('stop', self.source, reason, now if self.stopped else self.last)


def read(path):
    """The record's rows, or None when there is no record. A line cut short by a crash is left out."""
    if not os.path.exists(path):
        return None
    rows = []
    with open(path, errors='replace') as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and {'event', 'source', 'start', 'reason'} <= set(r):
                rows.append(r)
    return rows


def gaps(rows, source, end):
    """[(start, end, reason)] for one source, in time order: each gap row, and a last stop that nothing closed, up to end."""
    out, still = [], None
    for r in rows:
        if r['source'] != source:
            continue
        still = r if r['event'] == 'stop' else None
        if r['event'] == 'gap':
            out.append((r['start'], r['end'], r['reason']))
    if still and still['start'] < end:
        out.append((still['start'], end, still['reason']))
    return sorted(out)


def ended(rows, source):
    """True when the recorder closed this source's record itself (it did not die before the run did)."""
    mine = [r for r in rows if r['source'] == source]
    return bool(mine) and mine[-1]['event'] == 'stop' and mine[-1]['reason'] == ENDED
