#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated UNO R4 GPS PPS timer on a pty, for testing tools/gps_pps.py.

Speaks the firmware's USB protocol (see firmware/gps_pps_r4/gps_pps_r4.ino).
True UTC is defined as (this host's clock - host_offset_ms), so the offset the
host tool should find is known exactly. The device counter runs at
(1 + ppm/1e6) times true rate. Each request and each reply is held for a
random USB delay before it is seen.

  python3 -I tests/sim_gps_pps_device.py --host-offset-ms 23.456 --ppm 3000
  (prints the pty path, then serves until killed)
"""
import argparse
import os
import random
import select
import sys
import threading
import time


def now_ns():
    return time.clock_gettime_ns(time.CLOCK_REALTIME)


class SimDevice:
    def __init__(self, host_offset_ms=0.0, ppm=0.0, delay_min_ms=0.2,
                 delay_max_ms=1.2, spike_prob=0.1, spike_ms=4.0,
                 asym_ms=0.0, gps=True, sats=9, nmea_delay_s=0.3,
                 pps=True, nmea_latency_ms=None, nmea_jitter_ms=2.0,
                 junk_at_start=True, seed=1):
        self.host_offset_ns = int(host_offset_ms * 1e6)
        self.rate = 1.0 + ppm / 1e6
        self.dmin = delay_min_ms / 1e3
        self.dmax = delay_max_ms / 1e3
        self.spike_prob = spike_prob
        self.spike = spike_ms / 1e3
        self.asym = asym_ms / 1e3
        self.gps = gps
        self.pps = pps
        # NMEA burst marks (N lines): start bit at edge + latency + jitter.
        self.nmea_latency = None if nmea_latency_ms is None else nmea_latency_ms / 1e3
        self.nmea_jitter = nmea_jitter_ms / 1e3
        self.sats = sats
        self.nmea_delay = nmea_delay_s
        self.junk = junk_at_start
        self.rng = random.Random(seed)
        self.t0 = self.true_ns()
        self.master, self.slave = os.openpty()
        self.path = os.ttyname(self.slave)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.queue = []   # (due_true_ns, bytes)

    def true_ns(self):
        return now_ns() - self.host_offset_ns

    def dev_us(self, true_ns):
        return int((true_ns - self.t0) / 1000 * self.rate) + 1_000_000

    def usb_delay(self):
        d = self.rng.uniform(self.dmin, self.dmax)
        if self.rng.random() < self.spike_prob:
            d += self.rng.uniform(0, self.spike)
        return d

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def send_later(self, delay_s, data):
        self.queue.append((self.true_ns() + int(delay_s * 1e9), data))

    def serve(self):
        buf = b""
        if self.junk:
            # What a ModemManager probe or a stale buffer might leave.
            os.write(self.master, b"\x00\xffAT\r\ngarbage line\nR 1 2\n")
        next_status = (self.true_ns() // 1_000_000_000 + 1) * 1_000_000_000
        pending_in = []  # (due_true_ns, line) requests in flight to the device
        while not self.stop.is_set():
            t = self.true_ns()
            # PPS: one P line per true second, nmea_delay after the edge.
            if t >= next_status:
                edge = next_status
                next_status += 1_000_000_000
                if self.gps and self.nmea_latency is not None:
                    mark = edge + int((self.nmea_latency + self.rng.uniform(
                        -self.nmea_jitter, self.nmea_jitter)) * 1e9)
                    n = "N %d %d %d 1 %d\n" % (
                        edge // 1_000_000_000, self.dev_us(mark),
                        self.dev_us(mark + 1_042_000), self.sats)
                    self.queue.append((mark + 80_000_000, n.encode()))
                    if (edge // 1_000_000_000) % 5 == 0:
                        self.queue.append((mark + 600_000_000,
                                           b"O 512 530000 GPRMC GPVTG GPGGA GPGSA GPGSV GPGLL\n"))
                if self.gps and self.pps:
                    p = "P %d %d 1 %d %d\n" % (
                        edge // 1_000_000_000, self.dev_us(edge), self.sats,
                        int(1e6 * self.rate))
                    self.queue.append((edge + int(self.nmea_delay * 1e9), p.encode()))
                s = "S %d %d %d %d 0 0 0 0 %d %d 40\n" % (
                    self.dev_us(edge), 1 if self.gps else 0,
                    self.sats if self.gps else -1, 200 if self.gps else -1,
                    1 if self.gps and self.pps else 0,
                    10 if self.gps and self.pps else 0)
                self.queue.append((edge + 1_000_000, s.encode()))
                if self.junk and (edge // 1_000_000_000) % 4 == 0:
                    # A probe arriving mid-run, as ModemManager might send.
                    self.queue.append((edge + 500_000_000, b"AT\r\n\x7e\x00junk\n"))
            # Requests reach the device after a USB delay.
            for item in [i for i in pending_in if i[0] <= t]:
                pending_in.remove(item)
                line = item[1]
                rx = self.dev_us(item[0])
                parts = line.split()
                if len(parts) == 2 and parts[0] == "T" and parts[1].isdigit():
                    tx_true = item[0] + 20_000          # 20 us in the firmware
                    reply = "R %s %d %d\n" % (parts[1], rx, self.dev_us(tx_true))
                    back = self.usb_delay() + self.asym
                    self.queue.append((tx_true + int(back * 1e9), reply.encode()))
                elif line == "V":
                    self.queue.append((item[0] + 1_000_000, b"I gps_pps_r4 sim tick_hz=48000000\n"))
                # anything else is ignored, as in the firmware
            # Deliver due output.
            self.queue.sort()
            while self.queue and self.queue[0][0] <= t:
                _, data = self.queue.pop(0)
                try:
                    os.write(self.master, data)
                except OSError:
                    return
            # Read host requests.
            # Sleep until the next due event so replies leave on time; a late
            # reply would add a one-sided delay the real device does not have.
            due = [q[0] for q in self.queue] + [i[0] for i in pending_in] + [next_status]
            wait = max(0.0, min(0.005, (min(due) - self.true_ns()) / 1e9))
            r, _, _ = select.select([self.master], [], [], wait)
            if r:
                t_seen = self.true_ns()
                try:
                    chunk = os.read(self.master, 4096)
                except OSError:
                    return
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    s = ln.decode("ascii", "replace").strip()
                    if s:
                        pending_in.append((t_seen + int(self.usb_delay() * 1e9), s))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host-offset-ms", type=float, default=23.456)
    ap.add_argument("--ppm", type=float, default=3000.0)
    ap.add_argument("--no-gps", action="store_true")
    a = ap.parse_args()
    d = SimDevice(a.host_offset_ms, a.ppm, gps=not a.no_gps).start()
    print(d.path, flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        d.close()


if __name__ == "__main__":
    sys.exit(main())
