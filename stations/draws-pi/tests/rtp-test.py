#!/usr/bin/python3 -I
"""Tests of bin/draws-rtp with no Pi, no card and no LAN: packets over 127.0.0.1.

    TMPDIR=<scratch> python3 -I -B tests/rtp-test.py

- the packet format: RTP version 2, payload type 96, 480 L16 samples (big-endian) of the
  port's channel, sequence +1 and timestamp +480 per packet, one SSRC, the marker on the first;
  RTCP sender report and SDES (CNAME, NOTE time=...);
- the receiver against a sink driven by hand: reordering, duplicates, a late packet, a gap
  played as silence, sequence and timestamp wrap;
- the round trip, sender -> UDP -> receiver -> simulated sink: bit for bit, then with every
  25th packet dropped (each lost packet is exactly 480 frames of silence, everything else
  exact), then with the sink's clock 800 ppm fast (still bit for bit; the loopback clock is
  steered, never the samples).
All audio here is synthetic noise made by the test. Every file goes under $TMPDIR.
"""

import importlib.machinery
import importlib.util
import json
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin", "draws-rtp")
loader = importlib.machinery.SourceFileLoader("draws_rtp", BIN)
spec = importlib.util.spec_from_loader("draws_rtp", loader)
rtp = importlib.util.module_from_spec(spec)
loader.exec_module(rtp)

FR = rtp.FRAMES


def free_port_pair():
    while True:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        if p % 2 == 0 and p < 65000:
            try:
                a = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                a.bind(("127.0.0.1", p + 1))
                a.close()
                return p
            except OSError:
                continue


class Scratch(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rtp-test.")

    def tearDown(self):
        for f in os.listdir(self.d):
            os.unlink(os.path.join(self.d, f))
        os.rmdir(self.d)

    def env_files(self, port, draws_port="left"):
        rtp_env = os.path.join(self.d, "rtp.env")
        with open(rtp_env, "w") as f:
            f.write(f"RTP_DEST=127.0.0.1\nRTP_PORT={port}\nRTCP_INTERVAL_S=1\nRTP_TARGET_MS=80\n"
                    f"RTP_STATUS={self.d}/status.json\n")
        st = os.path.join(self.d, "station.env")
        with open(st, "w") as f:
            f.write(f"DRAWS_PORT={draws_port}\nRX_PCM=none\n")
        return rtp_env, st

    def stereo(self, seconds, seed=1):
        """Random stereo S16_LE with no all-zero block, and the left channel as LE mono."""
        rnd = random.Random(seed)
        n = int(seconds * rtp.RATE)
        raw = bytearray(rnd.getrandbits(8) for _ in range(4 * n))
        for i in range(0, n, FR):            # no 480-frame block of the left channel is silent
            raw[4 * i] |= 1
        path = os.path.join(self.d, "in.raw")
        with open(path, "wb") as f:
            f.write(raw)
        left = bytearray(2 * n)
        left[0::2] = raw[0::4]
        left[1::2] = raw[1::4]
        return path, bytes(left)

    def sender(self, rtp_env, st, inp, **extra):
        env = dict(os.environ, DRAWS_RTP_ENV=rtp_env, DRAWS_ENV=st, DRAWS_RTP_INPUT=inp, **extra)
        return subprocess.Popen([sys.executable, "-I", BIN, "send"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def receiver(self, rtp_env, out, run_s, **extra):
        env = dict(os.environ, DRAWS_RTP_ENV=rtp_env, DRAWS_RTP_OUTPUT=out,
                   DRAWS_RTP_RUN_S=str(run_s), **extra)
        return subprocess.Popen([sys.executable, "-I", BIN, "recv"], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class PacketFormat(Scratch):
    def test_rtp_and_rtcp_on_the_wire(self):
        port = free_port_pair()
        rtp_env, st = self.env_files(port, "right")
        inp, _ = self.stereo(2.5)
        with open(inp, "rb") as f:
            raw = f.read()
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.bind(("127.0.0.1", port))
        sc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sc.bind(("127.0.0.1", port + 1))
        sk.settimeout(3)
        sc.settimeout(3)
        p = self.sender(rtp_env, st, inp)
        pkts, arrivals = [], []
        try:
            while True:
                pkts.append(sk.recv(2048))
                arrivals.append(time.time())
        except socket.timeout:
            pass
        _, p_err = p.communicate(timeout=10)
        rtcp = sc.recv(2048)
        sk.close()
        sc.close()
        self.assertEqual(p.returncode, 0, p_err)
        self.assertEqual(len(pkts), len(raw) // (4 * FR))
        first = rtp.rtp_unpack(pkts[0])
        for i, pk in enumerate(pkts):
            self.assertEqual(len(pk), 12 + 2 * FR)
            b0, b1 = pk[0], pk[1]
            self.assertEqual(b0, 0x80)                       # V=2, no padding, extension or CSRC
            self.assertEqual(b1 & 0x7F, 96)
            self.assertEqual(bool(b1 & 0x80), i == 0)        # marker on the first only
            seq, ts, ssrc, _, payload = rtp.rtp_unpack(pk)
            self.assertEqual(seq, (first[0] + i) & 0xFFFF)
            self.assertEqual(ts, (first[1] + i * FR) & 0xFFFFFFFF)
            self.assertEqual(ssrc, first[2])
            # The right port is channel 2, sent big-endian.
            blk = raw[4 * FR * i:4 * FR * (i + 1)]
            want = bytearray(2 * FR)
            want[0::2] = blk[3::4]
            want[1::2] = blk[2::4]
            self.assertEqual(payload, bytes(want))
        items = rtp.rtcp_parse(rtcp)
        kinds = [x[0] for x in items]
        self.assertEqual(kinds, ["sr", "sdes"])
        sr, sdes = items
        self.assertEqual(sr[1], first[2])
        self.assertLess(abs(sr[2] - time.time()), 5)
        self.assertTrue(sdes[2][1].startswith("draws@"))
        self.assertIn(sdes[2][7], ("time=PPS", "time=NTP", "time=none"))
        # The SR maps RTP time to the sender's clock: the file capture's first packet leaves
        # 10 ms after its start, so the SR's (time, timestamp) pair agrees with the first
        # packet's arrival to within a few milliseconds.
        sr_after_first = ((sr[3] - first[1]) & 0xFFFFFFFF) / rtp.RATE
        self.assertLess(abs((sr[2] - arrivals[0] + FR / rtp.RATE) - sr_after_first), 0.02)

    def test_unpack_refuses_what_is_not_ours(self):
        good = rtp.rtp_pack(1, 2, 3, b"\0\1" * FR)
        self.assertIsNotNone(rtp.rtp_unpack(good))
        self.assertIsNone(rtp.rtp_unpack(good[:11]))
        self.assertIsNone(rtp.rtp_unpack(bytes([0x40]) + good[1:]))           # version 1
        self.assertIsNone(rtp.rtp_unpack(good[:1] + bytes([97]) + good[2:]))   # other PT
        self.assertIsNone(rtp.rtp_unpack(good + b"\0"))                        # odd payload


class HandSink:
    """A sink that plays only when told to: delay is what was written and not consumed."""

    def __init__(self):
        self.data = bytearray()
        self.queued = 0
        self.shift = None
        self.error = 0                         # negative: an xrun, kept until recover(), as ALSA does
        self.recovered = 0

    def avail(self):
        return self.error or 100000

    def recover(self, rc):
        self.recovered += 1
        self.error = 0
        self.queued = 0

    def delay(self):
        return self.queued

    def write(self, data):
        self.data += data
        self.queued += len(data) // 2
        return len(data) // 2, False

    def consume(self, n):
        self.queued = max(0, self.queued - n)

    def set_shift(self, ppm):
        self.shift = ppm


class ReceiverByHand(unittest.TestCase):
    def setUp(self):
        s = dict(rtp.DEFAULTS, RTP_TARGET_MS="40")        # 1920 frames: 4 packets
        self.sink = HandSink()
        self.t = [1000.0]
        self.rx = rtp.Receiver(s, self.sink, now=lambda: self.t[0])
        self.rnd = random.Random(7)

    def block(self):
        b = bytes(self.rnd.getrandbits(8) for _ in range(2 * FR))
        return bytes([b[0] | 1]) + b[1:]                  # never all zero

    def feed(self, seq, ts, payload, ssrc=0x1234):
        self.rx.on_rtp(rtp.rtp_pack(seq, ts, 0x1234 if ssrc is None else ssrc, payload),
                       ("127.0.0.1", 1), self.t[0])

    def played(self):
        """The output after the leading silence, in 480-frame blocks, LE."""
        d = bytes(self.sink.data)
        i = 0
        while i < len(d) and d[i:i + 2 * FR] == b"\0" * (2 * FR):
            i += 2 * FR
        return [d[j:j + 2 * FR] for j in range(i, len(d), 2 * FR)]

    def run_stream(self, order, seq0=100, ts0=5000, drop=(), dup=()):
        blocks = [self.block() for _ in range(len(order))]
        for k in order:
            if k in drop:
                continue
            self.feed((seq0 + k) & 0xFFFF, (ts0 + k * FR) & 0xFFFFFFFF, blocks[k])
            if k in dup:
                self.feed((seq0 + k) & 0xFFFF, (ts0 + k * FR) & 0xFFFFFFFF, blocks[k])
            self.rx.pump()
            self.sink.consume(FR)
            self.t[0] += 0.01
        for _ in range(12):                                # drain
            self.rx.pump()
            self.sink.consume(FR)
            self.t[0] += 0.01
        return blocks

    def le(self, b):
        return rtp.swap16(b)

    def test_in_order_is_bit_for_bit(self):
        blocks = self.run_stream(list(range(20)))
        got = self.played()[:20]
        self.assertEqual(got, [self.le(b) for b in blocks])
        self.assertEqual(self.rx.c["lost_frames"], 0)

    def test_reordered_and_duplicate_packets(self):
        order = [0, 1, 3, 2, 4, 6, 5, 7, 8, 9, 10, 11]
        blocks = self.run_stream(order, dup={4, 9})
        self.assertEqual(self.played()[:12], [self.le(b) for b in blocks])
        self.assertEqual(self.rx.c["reordered"], 2)
        self.assertEqual(self.rx.c["duplicates"], 2)
        self.assertEqual(self.rx.c["lost_frames"], 0)

    def test_a_lost_packet_is_silence_of_its_length(self):
        blocks = self.run_stream(list(range(16)), drop={6})
        got = self.played()[:16]
        want = [self.le(b) for b in blocks]
        want[6] = b"\0" * (2 * FR)
        self.assertEqual(got, want)
        self.assertEqual(self.rx.c["lost_frames"], FR)
        self.assertEqual(self.rx.status()["lost_this_stream"], 1)

    def test_a_packet_after_its_slot_is_dropped(self):
        blocks = [self.block() for _ in range(14)]
        for k in range(14):
            if k == 3:
                continue
            self.feed(100 + k, 5000 + k * FR, blocks[k])
            self.rx.pump()
            self.sink.consume(FR)
            self.t[0] += 0.01
        for _ in range(6):
            self.rx.pump()
            self.sink.consume(FR)
        self.feed(103, 5000 + 3 * FR, blocks[3])           # far too late
        self.assertEqual(self.rx.c["late"], 1)
        self.assertEqual(self.played()[3], b"\0" * (2 * FR))

    def test_sequence_and_timestamp_wrap(self):
        blocks = self.run_stream(list(range(20)), seq0=0xFFF8, ts0=0xFFFFFFFF - 4 * FR + 1)
        self.assertEqual(self.played()[:20], [self.le(b) for b in blocks])
        self.assertEqual(self.rx.c["lost_frames"], 0)
        self.assertEqual(self.rx.c["resyncs"], 0)
        self.assertEqual(self.rx.status()["expected_this_stream"], 20)

    def test_an_underrun_is_recovered_and_playing_goes_on(self):
        # Har 2026-11-29: after one loopback underrun the sink's avail read negative, the
        # receiver took that as no room, never wrote again, and queued 395 s.
        blocks = [self.block() for _ in range(30)]
        for k in range(30):
            if k == 10:
                self.sink.error = -32                  # -EPIPE
            self.feed(100 + k, 5000 + k * FR, blocks[k])
            self.rx.pump()
            self.sink.consume(FR)
            self.t[0] += 0.01
        self.assertEqual(self.sink.recovered, 1)
        self.assertEqual(self.rx.c["sink_xruns"], 1)
        self.assertLess(self.rx.queued_frames(), 8 * FR)
        for _ in range(12):                                # drain
            self.rx.pump()
            self.sink.consume(FR)
        # Audio from after the underrun reached the sink (by bytes: silence written for the
        # recovery need not be a whole packet long).
        self.assertIn(self.le(blocks[25]), bytes(self.sink.data))

    def test_a_late_packet_before_any_later_one_still_plays(self):
        # The sink runs low while packet 10 is late: silence keeps the loopback running, the
        # timeline waits, and packet 10 plays when it comes. Nothing is lost.
        blocks = [self.block() for _ in range(30)]
        k = 0
        for step in range(40):
            if not 10 <= step < 16 or step == 15:
                if k < 30:
                    self.feed(100 + k, 5000 + k * FR, blocks[k])
                    k += 1
            self.rx.pump()
            self.sink.consume(FR)
            self.t[0] += 0.01
        data = bytes(self.sink.data)
        for b in blocks[:k]:
            self.assertIn(self.le(b), data)
        self.assertEqual(self.rx.c["lost_frames"], 0)
        self.assertEqual(self.rx.c["late"], 0)

    def test_a_queue_past_the_limit_is_cut_to_the_newest(self):
        for k in range(300):                           # 3 s arrive, nothing played
            self.feed(100 + k, 5000 + k * FR, self.block())
        self.rx.next_ts, self.rx.playing = 5000, True
        self.rx.pump()
        self.assertEqual(self.rx.c["resyncs"], 1)
        self.assertLessEqual(self.rx.queued_frames(), rtp.MAX_QUEUED)

    def test_a_backlog_is_trimmed_back_to_the_target(self):
        # Har after a boot, 2026-11-29: the sender caught up a 0.4 s backlog at once, and the
        # steering would have drained it at 1 ms a second. Fed 0.5 s at once, then steady.
        blocks = [self.block() for _ in range(200)]
        for k in range(50):
            self.feed(100 + k, 5000 + k * FR, blocks[k])
        for k in range(50, 200):
            self.feed(100 + k, 5000 + k * FR, blocks[k])
            for _ in range(2):
                self.rx.pump()
                self.sink.consume(FR // 2)
                self.rx.t_ctl -= 0.6                    # make control() act each pass
                self.rx.control()
                self.t[0] += 0.005
        self.assertGreater(self.rx.c["trimmed_frames"], 0)
        self.assertEqual(self.rx.c["trimmed_frames"] % FR, 0)
        fill_ms = (self.sink.delay() + self.rx.queued_frames()) * 1000 / rtp.RATE
        self.assertLess(fill_ms, 40 + rtp.TRIM_MS)

    def test_a_clock_step_resets_the_epoch(self):
        e = rtp.Epoch()
        for i in range(100):
            e.add(1000.0 + i * 0.01, 500.0 + (i % 3) * 1e-4)
        self.assertAlmostEqual(e.value(), 500.0)
        e.add(1001.5, 500.0 + 165062.47)                  # chrony steps the clock
        self.assertEqual(e.steps, 1)
        self.assertAlmostEqual(e.value(), 500.0 + 165062.47)

    def test_a_new_ssrc_is_a_new_stream(self):
        self.run_stream(list(range(8)))
        self.feed(9, 999999, self.block(), ssrc=0x9999)
        self.assertEqual(self.rx.ssrc, 0x9999)
        self.assertEqual(self.rx.c["new_streams"], 1)

    def test_sender_report_maps_rtp_time_to_utc(self):
        sr = rtp.rtcp_sr(0x1234, 1700000000.25, 5000, 10, 9600, "draws@x", "time=PPS")
        self.feed(100, 5000, self.block())
        self.rx.on_rtcp(sr, ("127.0.0.1", 1))
        self.assertEqual(self.rx.time_note, "time=PPS")
        self.assertEqual(self.rx.sr[2], 5000)
        self.assertAlmostEqual(self.rx.sr[1], 1700000000.25, places=6)


class RoundTrip(Scratch):
    def round_trip(self, seconds, **send_extra):
        port = free_port_pair()
        rtp_env, st = self.env_files(port)
        inp, want = self.stereo(seconds, seed=int(seconds * 10))
        out = os.path.join(self.d, "out.raw")
        recv_extra = {k: send_extra.pop(k) for k in list(send_extra) if k == "DRAWS_RTP_SKEW_PPM"}
        r = self.receiver(rtp_env, out, seconds + 2.5, **recv_extra)
        time.sleep(0.5)
        s = self.sender(rtp_env, st, inp, **send_extra)
        _, s_err = s.communicate(timeout=seconds + 10)
        r_out, r_err = r.communicate(timeout=20)
        self.assertEqual(s.returncode, 0, s_err)
        self.assertEqual(r.returncode, 0, r_err)
        logs = [json.loads(x) for x in r_out.splitlines() if x.startswith("{")]
        with open(out, "rb") as f:
            got = f.read()
        # Align on the first of the stream's packets found whole in the output (with packets
        # dropped on purpose, the first may be one of them).
        for k in range(0, 50):
            i = got.find(want[2 * FR * k:2 * FR * (k + 1)])
            if i >= 0 and i % 2 == 0:
                i -= 2 * FR * k
                break
        else:
            self.fail("none of the stream's first packets is in the output")
        self.assertGreaterEqual(i, 0)
        seg = got[i:i + len(want)]
        return seg + b"\0" * (len(want) - len(seg)), want, logs

    def test_bit_for_bit(self):
        got, want, logs = self.round_trip(4)
        self.assertEqual(len(got), len(want))
        self.assertTrue(got == want, "the round trip changed samples")
        last = logs[-1]
        self.assertEqual(last["lost_frames"], 0)
        self.assertEqual(last["late"], 0)
        # The file capture's clock is the sender's clock, so network latency is small.
        self.assertIsNotNone(last["latency_net_ms"])
        self.assertLess(abs(last["latency_net_ms"]["median"]), 20)

    def test_loss_is_exact_silence_and_the_rest_is_exact(self):
        got, want, logs = self.round_trip(4, DRAWS_RTP_DROP="25")
        self.assertEqual(len(got), len(want))
        zero = b"\0" * (2 * FR)
        lost = 0
        for j in range(0, len(want), 2 * FR):
            g, w = got[j:j + 2 * FR], want[j:j + 2 * FR]
            if g != w:
                self.assertEqual(g, zero, "a block is neither exact nor silence")
                lost += 1
        n = len(want) // (2 * FR)
        self.assertIn(lost, (n // 25 - 1, n // 25, n // 25 + 1))
        self.assertGreater(lost, 0)
        # A dropped first or last packet is outside what the receiver saw of the stream: no
        # packet before or after it says it was lost, so it is silence and not counted.
        edges = (got[:2 * FR] != want[:2 * FR]) + (got[-2 * FR:] != want[-2 * FR:])
        self.assertEqual(logs[-1]["lost_frames"], (lost - edges) * FR)
        self.assertEqual(logs[-1]["lost_this_stream"], lost - edges)

    def test_sink_clock_fast_is_steered_not_resampled(self):
        got, want, logs = self.round_trip(20, DRAWS_RTP_SKEW_PPM="800")
        self.assertTrue(got == want, "samples changed under a clock difference")
        self.assertEqual(logs[-1]["lost_frames"], 0)
        self.assertLess(logs[-1]["rate_shift_ppm"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
