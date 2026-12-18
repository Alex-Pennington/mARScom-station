#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""rtp-send: a local radio's receive audio as an RTP L16 stream (Physical layer, the patch).

  rtp_send.py --card CODEC --group 239.192.85.9 --port 5008 [--iface eno1] [--ttl 0]
              [--status FILE] [--input RAW --run-s S]

Fan-out F2 of docs/live-receive-plan.md 4.3: every radio is an RTP L16 source, as the 857Draws
unit already is. This reads one ALSA card's capture side, mono S16_LE 48 kHz (the form gale-rx
records), and multicasts it. gale-rx's recorder (audio-source = rtp:GROUP:PORT, through
`live_110a.py cat`) and live-110a both read the stream.

The wire is the 857Draws unit's (phoenix_nest_mars stations/draws-pi/bin/draws-rtp, the model
for this file): RTP (RFC 3550) over UDP, L16 (RFC 3551 4.5.11) payload type 96, 48 kHz mono, 480
samples (10 ms) per packet; RTCP sender reports every 5 s on port + 1 pairing the host's clock
with the RTP timestamp, and an SDES NOTE "time=NTP" when systemd-timesyncd says the clock is
synchronized, "time=none" otherwise.

Sample time: alsa-lib's status timestamp of the capture (snd_pcm_htimestamp, CLOCK_REALTIME) when
the device gives a real one, else the read time less the frames still buffered; the smallest
offset over 10 s is kept (Epoch), as draws-rtp does.

A capture overrun (xrun) at the card: the frames lost are measured from the capture times, the
RTP timestamp jumps by them and the marker bit is set. Every receiver then sees the gap: `live_110a
cat` fills it with silence and reports it on stderr as an overrun, which gale-rx writes into the
recording's sidecar. The sender logs it too ("rtp-send-xrun").

TTL 0 (the default) keeps the stream on this host. Capture only: nothing here opens a playback
device, keys or talks CAT. Logs are JSON lines on stderr.

For tests: --input RAW reads raw S16_LE 48 kHz mono from a file at real-time pace instead of
ALSA; --test-xrun-at N makes the Nth read an overrun that loses --test-xrun-frames frames;
--test-fail-reads makes every read fail as a capture that never starts.
"""
import argparse
import collections
import ctypes
import ctypes.util
import json
import os
import random
import signal
import socket
import struct
import subprocess
import sys
import time

RATE = 48000
FRAMES = 480
PT = 96
NTP_UNIX = 2208988800
RTCP_INTERVAL_S = 5.0
STEP_S = 0.5                 # a capture-time jump this large is a clock step, not lateness
EPIPE = 32
READ_FAIL_MAX = 20           # reads in a row that fail, not overruns: the capture is not running


def log(rec):
    rec["utc"] = round(time.time(), 3)
    sys.stderr.write(json.dumps(rec, sort_keys=True) + "\n")
    sys.stderr.flush()


def rtp_pack(seq, ts, ssrc, payload, marker=False):
    return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | PT, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + payload


def rtcp_sr(ssrc, t, rts, packets, octets, cname, note):
    """A compound RTCP packet: SR (RFC 3550 6.4.1) and SDES with CNAME and NOTE (6.5)."""
    sec = int(t)
    sr = struct.pack("!BBHIIIIII", 0x80, 200, 6, ssrc, sec + NTP_UNIX, int((t - sec) * (1 << 32)) & 0xFFFFFFFF,
                     rts & 0xFFFFFFFF, packets & 0xFFFFFFFF, octets & 0xFFFFFFFF)
    items = b""
    for kind, text in ((1, cname), (7, note)):
        v = text.encode("ascii")[:255]
        items += bytes((kind, len(v))) + v
    items += b"\0"
    items += b"\0" * (-(4 + len(items)) % 4)
    return sr + struct.pack("!BBHI", 0x81, 202, (4 + len(items)) // 4 - 1, ssrc) + items


def le_to_be(b):
    a = bytearray(b)
    a[0::2], a[1::2] = b[1::2], b[0::2]
    return bytes(a)


def time_source():
    """NTP when systemd-timesyncd (or any NTP client systemd knows) says the clock is synchronized."""
    try:
        p = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True,
                           text=True, timeout=5)
        return "NTP" if p.returncode == 0 and p.stdout.strip() == "yes" else "none"
    except (OSError, subprocess.TimeoutExpired):
        return "none"


class Alsa:
    """One capture PCM through alsa-lib: mono S16_LE 48 kHz, no resampling."""

    class Timespec(ctypes.Structure):
        _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

    def __init__(self, name, latency_us=200000):
        lib = ctypes.CDLL(ctypes.util.find_library("asound") or "libasound.so.2", use_errno=True)
        lib.snd_pcm_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        lib.snd_pcm_set_params.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                                           ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
        lib.snd_pcm_readi.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        lib.snd_pcm_readi.restype = ctypes.c_long
        lib.snd_pcm_avail.argtypes = [ctypes.c_void_p]
        lib.snd_pcm_avail.restype = ctypes.c_long
        lib.snd_pcm_htimestamp.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
                                           ctypes.POINTER(self.Timespec)]
        lib.snd_pcm_recover.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        lib.snd_pcm_close.argtypes = [ctypes.c_void_p]
        lib.snd_strerror.argtypes = [ctypes.c_int]
        lib.snd_strerror.restype = ctypes.c_char_p
        lib.snd_pcm_sw_params_sizeof.restype = ctypes.c_size_t
        for f in ("snd_pcm_sw_params_current", "snd_pcm_sw_params"):
            getattr(lib, f).argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.snd_pcm_sw_params_set_tstamp_mode.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        lib.snd_pcm_sw_params_set_start_threshold.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        self.lib, self.h = lib, ctypes.c_void_p()
        # SND_PCM_STREAM_CAPTURE = 1: capture only.
        self.err("open " + name, lib.snd_pcm_open(ctypes.byref(self.h), name.encode(), 1, 0))
        # SND_PCM_FORMAT_S16_LE = 2, SND_PCM_ACCESS_RW_INTERLEAVED = 3, 1 channel, no resampling.
        self.err("set params", lib.snd_pcm_set_params(self.h, 2, 3, 1, RATE, 0, latency_us))
        sw = ctypes.create_string_buffer(lib.snd_pcm_sw_params_sizeof())
        self.err("sw params", lib.snd_pcm_sw_params_current(self.h, sw))
        self.err("tstamp", lib.snd_pcm_sw_params_set_tstamp_mode(self.h, sw, 1))
        # snd_pcm_set_params sets the start threshold to the whole buffer for capture too. On a hw:
        # device a read of one packet is then never enough to start the capture, and every read
        # fails (measured on Gangleri, 2026-11-30: threshold 9600, each 480-frame read -EIO). One
        # frame starts it at the first read. (On the Pi, dsnoop starts its slave itself.)
        self.err("start threshold", lib.snd_pcm_sw_params_set_start_threshold(self.h, sw, 1))
        self.err("sw params", lib.snd_pcm_sw_params(self.h, sw))

    def err(self, what, rc):
        if rc < 0:
            raise OSError(-rc, f"ALSA {what}: {self.lib.snd_strerror(rc).decode()}")
        return rc

    def read(self, frames):
        buf = ctypes.create_string_buffer(frames * 2)
        rc = self.lib.snd_pcm_readi(self.h, buf, frames)
        return (rc, b"") if rc < 0 else (rc, buf.raw[:rc * 2])

    def recover(self, rc):
        return self.lib.snd_pcm_recover(self.h, rc, 1)

    def capture_point(self):
        """(frames still to read, the time they had been captured by)."""
        av, ts = ctypes.c_ulong(), self.Timespec()
        if self.lib.snd_pcm_htimestamp(self.h, ctypes.byref(av), ctypes.byref(ts)) == 0:
            t = ts.tv_sec + ts.tv_nsec / 1e9
            if abs(time.time() - t) <= 1.0:
                return av.value, t
        return max(0, self.lib.snd_pcm_avail(self.h)), time.time()

    def close(self):
        self.lib.snd_pcm_close(self.h)


class FileCapture:
    """Test input: raw S16_LE 48 kHz mono at real-time pace; an optional overrun at one read."""

    def __init__(self, path, xrun_at=0, xrun_frames=0, fail=False):
        self.fail = fail
        self.f = open(path, "rb")
        self.t0 = time.time()
        self.n = 0              # frames of the file's timeline passed, read or lost
        self.reads = 0
        self.xrun_at, self.xrun_frames = xrun_at, xrun_frames

    def read(self, frames):
        self.reads += 1
        if self.fail:
            time.sleep(0.01)
            return -5, b""          # -EIO: a capture that never starts
        if self.xrun_at and self.reads == self.xrun_at:
            self.f.read(self.xrun_frames * 2)
            self.n += self.xrun_frames
            return -EPIPE, b""
        data = self.f.read(frames * 2)
        if len(data) < frames * 2:
            return 0, b""
        self.n += frames
        wait = self.t0 + self.n / RATE - time.time()
        if wait > 0:
            time.sleep(wait)
        return frames, data

    def recover(self, rc):
        return 0

    def capture_point(self):
        return 0, self.t0 + self.n / RATE

    def close(self):
        self.f.close()


class Epoch:
    """The UTC of frame 0 at the nominal rate: the smallest value over a sliding window, so a late
    read never makes the stream look older than it is (draws-rtp's Epoch)."""

    def __init__(self, window_s=10.0):
        self.window = window_s
        self.q = collections.deque()
        self.steps = 0

    def add(self, t, e):
        if self.q and abs(e - self.q[0][1]) > STEP_S:
            self.q.clear()
            self.steps += 1
        while self.q and self.q[-1][1] >= e:
            self.q.pop()
        self.q.append((t, e))
        while self.q[0][0] < t - self.window:
            self.q.popleft()

    def value(self):
        return self.q[0][1] if self.q else None

    def reset(self):
        self.q.clear()


def open_socks(iface, ttl):
    socks = []
    for _ in range(2):
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
        sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        if iface:
            sk.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                          struct.pack("=4s4si", b"\0" * 4, b"\0" * 4, socket.if_nametoindex(iface)))
        socks.append(sk)
    return socks


def main():
    ap = argparse.ArgumentParser(prog="rtp-send")
    ap.add_argument("--card", default="", help="the ALSA card by name: hw:CARD=NAME,DEV=0 is captured")
    ap.add_argument("--group", required=True)
    ap.add_argument("--port", type=int, required=True, help="RTP port; RTCP on port + 1")
    ap.add_argument("--iface", default="", help="the interface multicast leaves by")
    ap.add_argument("--ttl", type=int, default=0, help="multicast TTL; 0 keeps the stream on this host")
    ap.add_argument("--status", default="", help="a JSON status file rewritten every 5 s")
    ap.add_argument("--input", default="", help="tests: raw S16_LE 48 kHz mono from this file")
    ap.add_argument("--run-s", type=float, default=0.0)
    ap.add_argument("--test-xrun-at", type=int, default=0)
    ap.add_argument("--test-xrun-frames", type=int, default=4800)
    ap.add_argument("--test-fail-reads", action="store_true")
    a = ap.parse_args()
    if not a.input and not a.card:
        ap.error("--card or --input")
    return send(a)


def send(a):
    rtp, rtcp = open_socks(a.iface, a.ttl)
    try:
        cap = (FileCapture(a.input, a.test_xrun_at, a.test_xrun_frames, a.test_fail_reads) if a.input
               else Alsa(f"hw:CARD={a.card},DEV=0"))
    except OSError as e:
        log({"event": "rtp-send-start", "ok": False, "error": str(e)})
        return 1
    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(1))
    ssrc, seq, ts0 = random.getrandbits(32), random.getrandbits(16), random.getrandbits(32)
    frames = gap = 0              # frames read; frames lost to overruns, added to the timestamp
    packets = octets = xruns = send_errors = 0
    epoch = Epoch()
    marker = True
    tsrc = time_source()
    t0 = t_tsrc = t_status = time.time()
    t_rtcp = 0.0
    cname = f"rtp-send@{socket.gethostname()}"
    log({"event": "rtp-send-start", "ok": True, "group": a.group, "port": a.port, "ttl": a.ttl,
         "iface": a.iface or None, "ssrc": ssrc, "time": tsrc})

    def status():
        if not a.status:
            return
        rec = {"utc": round(time.time(), 3), "ssrc": ssrc, "packets": packets, "xruns": xruns,
               "lost_frames": gap, "send_errors": send_errors, "time": tsrc, "clock_steps": epoch.steps}
        tmp = a.status + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rec, f, sort_keys=True)
        os.replace(tmp, a.status)

    fails = 0
    while not stop:
        if a.run_s and time.time() - t0 >= a.run_s:
            break
        if time.time() - t_status >= 5:
            t_status = time.time()
            status()
        n, data = cap.read(FRAMES)
        if n < 0 and n != -EPIPE:
            # Not an overrun: the capture is not delivering. Logged, never sent as a gap; after
            # READ_FAIL_MAX in a row the sender exits, so systemd restarts it and gale-rx's capture
            # child sees the stream stop.
            fails += 1
            cap.recover(n)
            if fails == 1 or fails == READ_FAIL_MAX:
                log({"event": "rtp-send-read-failed", "errno": -n, "in_a_row": fails})
            if fails >= READ_FAIL_MAX:
                status()
                cap.close()
                return 4
            continue
        fails = 0
        if n < 0:
            # Overrun: recover, then measure the frames lost from the next capture timestamps.
            xruns += 1
            before = epoch.value()
            cap.recover(n)
            epoch.reset()
            n, data = cap.read(FRAMES)
            if n <= 0:
                continue
            av, t = cap.capture_point()
            e_new = t - (frames + n + av) / RATE
            lost = 0
            if before is not None and 0 < e_new - before < STEP_S:
                lost = int(round((e_new - before) * RATE))
                gap += lost
            epoch.add(time.time(), e_new)
            marker = True
            log({"event": "rtp-send-xrun", "lost_frames": lost, "lost_ms": round(lost * 1000 / RATE, 1),
                 "xruns": xruns})
        elif n == 0:
            break
        if n != FRAMES:
            continue
        frames += n
        av, t = cap.capture_point()
        now = time.time()
        epoch.add(now, t - (frames + av) / RATE)
        seq = (seq + 1) & 0xFFFF
        pkt = rtp_pack(seq, ts0 + frames - n + gap, ssrc, le_to_be(data), marker)
        marker = False
        try:
            rtp.sendto(pkt, (a.group, a.port))
            packets += 1
            octets += len(pkt) - 12
        except OSError:
            send_errors += 1
        if now - t_tsrc >= 60:
            tsrc, t_tsrc = time_source(), now
        if now - t_rtcp >= RTCP_INTERVAL_S and epoch.value() is not None:
            t_rtcp = now
            rts = ts0 + gap + int(round((now - epoch.value()) * RATE))
            try:
                rtcp.sendto(rtcp_sr(ssrc, now, rts, packets, octets, cname, f"time={tsrc}"), (a.group, a.port + 1))
            except OSError:
                send_errors += 1
    status()
    cap.close()
    log({"event": "rtp-send-end", "packets": packets, "xruns": xruns, "lost_frames": gap,
         "send_errors": send_errors})
    return 0


if __name__ == "__main__":
    sys.exit(main())
