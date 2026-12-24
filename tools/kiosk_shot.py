#!/usr/bin/env python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""The station's side of tools/frames_record.py: one kiosk picture for each line read on stdin. It runs on the station,
sent over ssh as `python3 -I -c SOURCE`; it writes no file there and presses no key.

For each line it prints one JSON line: {"data": the JPEG in base64, "held": s} or {"why": why there is no picture, "held": s},
and "roundtrip": true while T3's unit runs here. held is how long it held the kiosk's walk relay.

The relay (gale-kiosk-walk-relay) serves one client and turns a second away, so this never keeps it: it connects, takes one
picture and hangs up, within HOLD_MAX_S. The relay itself detaches the session when a client goes. It does not connect:
  - while a client is on the relay (/proc/net/unix): a walk has it;
  - while gale-roundtrip.service runs: its node walk starts on this station, out of the recorder's sight, and does not try
    again when the relay turns it away.
It ends when stdin does.
"""
import itertools
import json
import os
import socket
import sys
import time

SOCK = '/run/gale-kiosk-walk/walk.sock'
ORIGIN = 'http://127.0.0.1:4101/'
UNIT_EVENTS = '/sys/fs/cgroup/system.slice/gale-roundtrip.service/cgroup.events'
UNIX_TABLE = '/proc/net/unix'
HOLD_MAX_S = 1.5
CONNECTED = '03'
# Never used twice in a process, and far from a walk's ids (1 up), the frames taps' (400 million up) and the relay's own
# (2^30 up): chromium can answer a picture after we have gone, and that answer must match no call of the next walk.
IDS = itertools.count(600_000_000 + int(time.time()) % 1_000_000 * 100)


class NoPicture(Exception):
    pass


def roundtrip_runs(path=UNIT_EVENTS):
    try:
        with open(path) as f:
            return 'populated 1' in f.read()
    except OSError:
        return False


def relay_held(sock, table=UNIX_TABLE):
    """A client is on the relay: an accepted connection carries the listening socket's path, in state CONNECTED."""
    try:
        with open(table) as f:
            rows = [x.split() for x in f]
    except OSError:
        return False
    return any(len(r) >= 8 and r[7] == sock and r[5] == CONNECTED for r in rows)


def picture(sock, hold_s=HOLD_MAX_S, origin=ORIGIN):
    """One JPEG in base64. NoPicture says why not."""
    end = time.monotonic() + hold_s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    buf = bytearray()

    def left():
        t = end - time.monotonic()
        if t <= 0:
            raise socket.timeout()
        return t

    def call(method, params, session=None):
        nonlocal buf
        mid = next(IDS)
        m = {'id': mid, 'method': method, 'params': params}
        if session:
            m['sessionId'] = session
        s.settimeout(left())
        s.sendall(json.dumps(m).encode() + b'\0')
        while True:
            while b'\0' in buf:
                raw, _, buf = buf.partition(b'\0')
                r = json.loads(raw)
                if r.get('id') != mid:
                    continue
                if 'error' in r:
                    e = r['error']
                    raise NoPicture(f"{method}: {e.get('message', 'error') if isinstance(e, dict) else e}")
                return r.get('result') or {}
            s.settimeout(left())
            d = s.recv(1 << 18)
            if not d:
                raise NoPicture('the kiosk relay turned the recorder away: a walk has it')
            buf += d

    try:
        s.settimeout(left())
        s.connect(sock)
        pages = [t for t in call('Target.getTargets', {}).get('targetInfos', []) if t.get('type') == 'page']
        if not pages:
            raise NoPicture('the kiosk shows no page')
        # gale-web when it is there; else what the operator sees, as the wait page
        page = next((p for p in pages if str(p.get('url', '')).startswith(origin)), pages[0])
        ses = call('Target.attachToTarget', {'targetId': page['targetId'], 'flatten': True}).get('sessionId')
        data = call('Page.captureScreenshot', {'format': 'jpeg', 'quality': 60}, ses).get('data')
        if not isinstance(data, str):
            raise NoPicture('Page.captureScreenshot gave no image')
        return data
    except (FileNotFoundError, ConnectionRefusedError):
        raise NoPicture('the kiosk is not running (no walk relay)') from None
    except PermissionError:
        raise NoPicture('this account may not use the kiosk relay') from None
    except socket.timeout:
        raise NoPicture(f'the kiosk gave no picture in {hold_s:g} s') from None
    except (BrokenPipeError, ConnectionResetError):
        raise NoPicture('the kiosk relay turned the recorder away: a walk has it') from None
    except (OSError, ValueError, KeyError) as e:
        raise NoPicture(f'{type(e).__name__}: {e}') from None
    finally:
        s.close()


def answer(sock, unit=UNIT_EVENTS, table=UNIX_TABLE):
    out = {'held': 0.0}
    if roundtrip_runs(unit):
        out.update(roundtrip=True, why='gale-roundtrip.service runs: the relay is left to its walks')
    elif relay_held(sock, table):
        out['why'] = 'a walk has the kiosk relay'
    else:
        t0 = time.monotonic()
        try:
            out['data'] = picture(sock)
        except NoPicture as e:
            out['why'] = str(e)
        out['held'] = round(time.monotonic() - t0, 3)
    return out


def main(argv):
    sock = argv[0] if argv else SOCK
    for _ in sys.stdin:
        sys.stdout.write(json.dumps(answer(sock), separators=(',', ':')) + '\n')
        sys.stdout.flush()
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except (BrokenPipeError, KeyboardInterrupt):
        os._exit(0)
