#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""UPS monitor and sole owner of station shutdown. See docs/gale-power.md."""
import argparse
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from power_primitive import ROOT_DISK, NoneProvider, NutProvider, PowerMonitor, PowerReadError, SimProvider, write_status

RUN = Path('/run/gale-power')
# Wait for each group before issuing the next stop. Keep the keyer up through
# the receiver and user-service stops, regardless of boot ordering.
STOP_GROUPS = (
    (10, ('gale-kiosk.service',)),
    (90, ('appliance-core.service',)),
    (30, ('gale-rx.service', 'ale-scan.service', 'gale-power-scan.service')),
    (30, ('ale-lqa.service', 'gale-rx-mover.service', 'gale-power-writers.service')),
    (15, ('gale-key.service',)),
)
STOP_S = sum(seconds for seconds, _ in STOP_GROUPS) + 30  # mount and host overhead
RESTART_S = STOP_S + 15
POLL_S = 2


class Keyer:
    def __init__(self, conf):
        settings = {}
        if conf.exists():
            for line in conf.read_text().splitlines():
                name, _, value = line.partition('#')[0].partition('=')
                settings[name.strip().lower()] = value.strip()
        self.path = settings.get('socket', '/run/gale-key/key.sock')
        self.unkey_path = settings.get('unkey-socket', '/run/gale-key/unkey.sock')

    def unkey(self):
        # gale-key accepts the connection itself as the request.
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(0.5)
            sock.connect(self.unkey_path)

    def idle(self, timeout):
        deadline = time.monotonic() + timeout
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(timeout)
            sock.connect(self.path)
            sock.sendall(b'{"cmd":"status"}\n')
            buf = bytearray()
            while b'\n' not in buf and len(buf) < 65536:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                sock.settimeout(left)
                part = sock.recv(8192)
                if not part:
                    return False
                buf.extend(part)
            reply = json.loads(buf)
            return isinstance(reply, dict) and reply.get('ok') is True and reply.get('keyed') is False


def systemctl(*args, timeout):
    subprocess.run(['/usr/bin/systemctl', '--no-ask-password', *args], check=True, timeout=timeout)


def system_stop(action):
    for seconds, units in STOP_GROUPS:
        try:
            systemctl('stop', *units, timeout=seconds)
        except (subprocess.SubprocessError, OSError):
            logging.warning('stop failed or timed out for %s, continuing', ' '.join(units))
    systemctl(action, timeout=10)


class PowerService:
    def __init__(self, provider, keyer, directory, stop=None, delay=120, floor=300, clock=time.monotonic):
        self.monitor = PowerMonitor(provider, low_runtime_s=floor)
        self.keyer, self.delay, self.clock = keyer, delay, clock
        self.stop = stop or (lambda: system_stop('poweroff'))
        self.marker = directory / 'shutdown'
        self.status = directory / 'public' / 'status.json'
        self.status.parent.mkdir(parents=True, exist_ok=True)
        self.since = None
        self.reason = None
        self.deadline = None
        self.sent_unkey = False
        self.armed = False
        self.finished = False

    def tick(self):
        if self.finished:
            return
        b = self.monitor.poll()
        now = self.clock()
        if self.reason is None:
            if b['state'] != 'no-ups' and self.marker.exists():
                self.reason = 'shutdown resumed'
            elif b['state'] in ('unknown', 'no-ups', 'mains'):
                self.since = None
            elif self.monitor.fresh:
                if self.since is None:
                    self.since = now
                if b['low_battery']:
                    self.reason = 'low battery'
                elif b['state'] == 'low-battery':
                    self.reason = 'low runtime'
                elif now - self.since >= self.delay:
                    self.reason = 'on-battery delay'
        b['reason'] = self.reason
        if self.reason:
            if self.deadline is None:
                logging.warning('station shutting down: %s', self.reason)
                self.deadline = now + 120  # UPS shutdown grace, independent of keyer settings
            try:
                if not self.marker.exists():
                    self.marker.touch(exist_ok=False)
            except OSError:
                logging.error('cannot write shutdown marker')
            runtime = b['runtime_s']
            if (b['source'] == 'battery' and not self.sent_unkey and runtime is not None
                    and runtime < self.deadline - now + STOP_S):
                self.sent_unkey = True
                self.deadline = min(self.deadline, now + 2)
                try:
                    self.keyer.unkey()
                except OSError:
                    logging.error('immediate unkey failed')
            left = max(0, math.ceil(self.deadline - now))
            b.update(state='shutting-down', shutdown_in_s=left,
                     line=f'POWER: SHUTDOWN IN {left // 60}:{left % 60:02}, NO NEW KEY')
        try:
            write_status(self.status, b)
        except OSError:
            logging.error('cannot publish power status')
        if not self.reason:
            return
        remaining = self.deadline - self.clock()
        if self.armed:
            self.request_stop()
            return
        if remaining > 0:
            try:
                if not self.keyer.idle(min(0.8, remaining)):
                    return
            except (OSError, ValueError):
                return
        else:
            logging.warning('key wait expired')
        try:
            self.monitor.provider.arm_restart(RESTART_S)
        except (PowerReadError, OSError):
            logging.error('UPS restart could not be armed')
        self.armed = True
        self.request_stop()

    def request_stop(self):
        try:
            self.stop()
            self.finished = True
        except (subprocess.SubprocessError, OSError):
            logging.error('system stop failed, retrying')

    def run(self):
        while not self.finished:
            start = self.clock()
            self.tick()
            wait = start + POLL_S - self.clock()
            if self.deadline is not None and not self.armed:
                wait = min(wait, self.deadline - self.clock())
            if not self.finished and wait > 0:
                time.sleep(wait)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--nut', metavar='UPS')
    group.add_argument('--station-rehearsal', action='store_true', help='root only, REBOOTS this terminal')
    parser.add_argument('--delay', type=int, default=120)
    parser.add_argument('--floor', type=int, default=300)
    args = parser.parse_args()
    if min(args.delay, args.floor) <= 0:
        parser.error('thresholds must be positive')
    if args.station_rehearsal:
        try:
            disk = subprocess.check_output(['sh', '-c', ROOT_DISK], text=True, timeout=10).strip()
        except (OSError, subprocess.SubprocessError):
            parser.error('cannot verify root disk before rehearsal reboot')
        if disk == 'encrypted':
            parser.error('encrypted root: reboot needs a person at the host to enter the disk passphrase')
        if disk != 'plain':
            parser.error('cannot verify root disk before rehearsal reboot')
    # Lock the directory itself so a rehearsal and the monitor cannot own shutdown together.
    lock = os.open(RUN, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.error('another power monitor is running')
    provider = NoneProvider()
    if args.nut:
        provider = NutProvider(args.nut, Path(os.environ['CREDENTIALS_DIRECTORY']) / 'nut')
    elif args.station_rehearsal:
        if os.geteuid() != 0 or (RUN / 'shutdown').exists():
            parser.error('rehearsal requires root and an idle station')
        provider = SimProvider(RUN / 'rehearsal.json')
    if not args.station_rehearsal and not (RUN / 'shutdown').exists():
        (RUN / 'rehearsal.json').unlink(missing_ok=True)
    service = PowerService(provider, Keyer(Path('/etc/greybeard-ale/gale-key.conf')), RUN,
                           stop=(lambda: system_stop('reboot')) if args.station_rehearsal else None,
                           delay=args.delay, floor=args.floor)
    if args.station_rehearsal:
        for source in ('mains', 'battery', 'mains', 'battery'):
            provider.write(provider.path, source=source, runtime_s=900, charge_pct=84)
            service.tick()
            time.sleep(POLL_S)
        provider.write(provider.path, source='battery', runtime_s=240, low_battery=True)
    service.run()
    os.close(lock)


if __name__ == '__main__':
    main()
