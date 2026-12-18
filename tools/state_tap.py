#!/usr/bin/env python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""A read-only tap on one station's own records, for the T6 video's subtitles (tools/t6_record.sh).

    python3 -I - [SECONDS] < tools/state_tap.py        (run on the station, over ssh; it writes no file there)

Each second it asks the core's line API (127.0.0.1:4100) for ale_calls and list, four times a second it reads the
station controller's status (gale-rx's control socket, the {"cmd": "status"} read: radios[].radioKeyed), and it reads what
the key service has added to its key log when it may. It writes one JSON line to stdout for each change: {"t": this host's
clock, "src": "ale_call" | "msg" | "keylog" | "key" | "tap_error" | "tap", ...}.
  key        {"radio", "state": "keyed" | "unkeyed", "channel", "service"}: the controller's own keyed state, on both stations.
  tap_error  {"what", "error"}: a read that fails, once for each new error text; error "" says it reads again.
  tap        {"state": "alive", "ok", "last_error", "calls", "msgs", ...}: a heartbeat every 10 s, so a quiet station
             is told from a dead tap.
Only the read commands ale_calls, list and status are sent. It stops at SECONDS, when stdout closes, or when the ssh
session that started it is gone (its parent changes): it never outlives its run. Exception classes go to stderr.
"""
import json
import os
import socket
import sys
import time

API = ('127.0.0.1', 4100)
CTL = '/run/gale-rx/control.sock'
KEYLOG = '/var/lib/gale-key/keylog.jsonl'
TICK_S = 0.25
API_EVERY = 4          # ticks: the API once a second
HEARTBEAT_S = 10.0


def call(req):
    with socket.create_connection(API, 4) as s:
        s.sendall(json.dumps(req).encode() + b'\n')
        return json.loads(s.makefile().readline())


def ctl_status():
    """The station controller's status (the control socket, a Unix stream; the user's own socket, mode 0600)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(3)
        s.connect(CTL)
        s.sendall(b'{"cmd": "status"}\n')
        buf = b''
        while b'\n' not in buf and len(buf) < 4 << 20:
            d = s.recv(65536)
            if not d:
                break
            buf += d
    return json.loads(buf.split(b'\n', 1)[0])


def emit(**kw):
    sys.stdout.write(json.dumps({'t': time.time(), **kw}, separators=(',', ':')) + '\n')
    sys.stdout.flush()


class Tap:
    def __init__(self, api=call, ctl=ctl_status, keylog=KEYLOG, emit=emit, clock=time.time, err=None):
        self.api, self.ctl, self.keylog, self.emit, self.clock = api, ctl, keylog, emit, clock
        self.err = err or (lambda m: (sys.stderr.write(m + '\n'), sys.stderr.flush()))
        self.calls, self.msgs, self.keyed, self.pos = {}, {}, {}, None
        self.errors = {}        # what -> the error text now showing
        self.last_error = ''
        self.n_calls = self.n_msgs = 0
        self.next_beat = 0.0

    def fail(self, what, e):
        text = f'{type(e).__name__}: {e}'[:200]
        if what != 'keylog':     # the key log is optional (Har has none; Gangleri's is root's): its error is a row, not a failure
            self.last_error = type(e).__name__
        if self.errors.get(what) != text:
            self.errors[what] = text
            self.emit(src='tap_error', what=what, error=text)
            self.err(f'{what}: {text}')

    def good(self, what):
        if self.errors.pop(what, None):
            self.emit(src='tap_error', what=what, error='')

    def reply(self, what, r):
        """The reply's dict, or None with an error row when it is not an ok answer."""
        if not isinstance(r, dict) or r.get('ok') is False:
            self.fail(what, RuntimeError(f"not ok: {json.dumps(r)[:120] if r is not None else None}"))
            return None
        self.good(what)
        return r

    def poll_api(self):
        try:
            r = self.reply('ale_calls', self.api({'cmd': 'ale_calls'}))
            if r is not None:
                cs = r.get('calls') or []
                self.n_calls = len(cs)
                for c in cs:
                    k = (c.get('claim'), c.get('placed'))
                    sig = (c.get('state'), c.get('why'), c.get('channel'))
                    if self.calls.get(k) != sig:
                        self.calls[k] = sig
                        self.emit(src='ale_call', claim=c.get('claim'), state=c.get('state'), why=c.get('why'),
                                  service=c.get('service'), channel=c.get('channel'), placed=c.get('placed'), at=c.get('at'))
            r = self.reply('list', self.api({'cmd': 'list', 'limit': 50}))
            if r is not None:
                ms = r.get('messages') or []
                self.n_msgs = len(ms)
                for m in ms:
                    sig = (m.get('state'), m.get('sends'))
                    if self.msgs.get(m.get('id')) != sig:
                        self.msgs[m.get('id')] = sig
                        self.emit(src='msg', id=m.get('id'), dir=m.get('direction'), state=m.get('state'), sends=m.get('sends'),
                                  prec=m.get('prec'), body_len=len(m.get('body') or ''))
        except BrokenPipeError:
            raise
        except Exception as e:   # the poll goes on; the error shows as a row and on stderr
            self.fail('api', e)

    def poll_ctl(self):
        try:
            r = self.reply('status', self.ctl())
            if r is None:
                return
            for x in r.get('radios') or []:
                name, now = x.get('radio'), x.get('radioKeyed') is True
                before = self.keyed.get(name)
                self.keyed[name] = now
                if before is None and not now:
                    continue     # the first read: not keyed is the baseline
                if before != now:
                    self.emit(src='key', radio=name, state='keyed' if now else 'unkeyed',
                              channel=x.get('radioChannel'), service=x.get('service'))
        except BrokenPipeError:
            raise
        except Exception as e:
            self.fail('status', e)

    def poll_keylog(self):
        try:
            size = os.path.getsize(self.keylog)
            if self.pos is None:
                self.pos = size   # the records of earlier runs are not this run's
            elif size > self.pos:
                with open(self.keylog, 'rb') as f:
                    f.seek(self.pos)
                    data = f.read(size - self.pos)
                self.pos = size
                for line in data.decode(errors='replace').splitlines():
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    self.emit(src='keylog', event=r.get('event'), utc=r.get('utc'), seconds=r.get('seconds'), by=r.get('by'))
            self.good('keylog')
        except BrokenPipeError:
            raise
        except FileNotFoundError:
            pass                 # no key log on this station
        except Exception as e:
            self.fail('keylog', e)

    def beat(self):
        now = self.clock()
        if now >= self.next_beat:
            self.next_beat = now + HEARTBEAT_S
            self.emit(src='tap', state='alive', ok=not [w for w in self.errors if w != 'keylog'], last_error=self.last_error, errors=dict(self.errors),
                      calls=self.n_calls, msgs=self.n_msgs)

    def tick(self, n):
        if n % API_EVERY == 0:
            self.poll_api()
            self.poll_keylog()
        self.poll_ctl()
        self.beat()


def main(argv, sleep=time.sleep):
    end = time.time() + float(argv[1]) if len(argv) > 1 else None
    parent = os.getppid()
    tap, n = Tap(), 0
    while end is None or time.time() < end:
        if os.getppid() != parent:
            return 0       # the ssh session is gone
        try:
            tap.tick(n)
        except BrokenPipeError:
            return 0
        except Exception as e:   # never silent
            try:
                tap.fail('loop', e)
            except BrokenPipeError:
                return 0
        n += 1
        sleep(TICK_S)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(['-'] + sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)
