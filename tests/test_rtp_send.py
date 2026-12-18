# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/rtp_send.py: the stream it sends (RTP L16 PT 96, 480 frames, RTCP sender reports with
the SDES NOTE), a capture overrun sent as a timestamp jump with the marker bit, and that gap
reaching gale-rx's capture child (tools/live_110a.py cat) as silence and one overrun line.

  python3 -I tests/test_rtp_send.py

The input is a file at real-time pace (--input); the stream is a private multicast group sent
with TTL 0, so it stays on this host. No sound card is opened.
"""
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "..", "tools")
sys.path.insert(0, TOOLS)
import live_110a as L  # noqa: E402
import rtp_send as S  # noqa: E402
from m4_measure import free_base  # noqa: E402

GROUP = "239.192.85.252"


def join(port):
    socks = []
    for p in (port, port + 1):
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sk.bind((GROUP, p))
        sk.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                      struct.pack("=4s4si", socket.inet_aton(GROUP), b"\0" * 4, 0))
        sk.setblocking(False)
        socks.append(sk)
    return socks


class Codec(unittest.TestCase):
    def test_packet_and_report(self):
        pkt = S.rtp_pack(7, 1000, 0xABCD, S.le_to_be(struct.pack("<2h", 1, -2)), marker=True)
        self.assertEqual(L.rtp_unpack(pkt), (7, 1000, 0xABCD, struct.pack(">2h", 1, -2)))
        self.assertEqual(pkt[1], 0x80 | 96)
        sr = S.rtcp_sr(0xABCD, 1000.25, 48000, 3, 2880, "rtp-send@x", "time=NTP")
        self.assertEqual(L.rtcp_srs(sr), [(0xABCD, 1000.25, 48000)])
        self.assertIn(b"time=NTP", sr)
        self.assertEqual(len(sr) % 4, 0)


class Send(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = scratch.name
        self.raw = os.path.join(self.work, "in.raw")
        self.n = 48000 * 2                      # 2 s of audio, sample i = i % 1000
        with open(self.raw, "wb") as f:
            f.write(struct.pack("<%dh" % self.n, *[i % 1000 for i in range(self.n)]))

    def test_stream_overrun_and_the_capture_child(self):
        port = free_base(2, socket.SOCK_DGRAM)
        rtp, rtcp = join(port)
        cat = subprocess.Popen([sys.executable, "-I", os.path.join(TOOLS, "live_110a.py"), "cat", "--group", GROUP,
                                "--port", str(port), "--silence-s", "2"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pkts, srs, done = [], [], []

        def drain():  # read as it comes: the socket buffer holds less than the 2 s
            while not done:
                for sk in select.select([rtp, rtcp], [], [], 0.05)[0]:
                    (pkts if sk is rtp else srs).append(sk.recv(2048))

        reader = threading.Thread(target=drain)
        reader.start()
        time.sleep(0.4)
        snd = subprocess.run([sys.executable, "-I", os.path.join(TOOLS, "rtp_send.py"), "--input", self.raw,
                              "--group", GROUP, "--port", str(port), "--test-xrun-at", "50",
                              "--test-xrun-frames", "4800", "--status", os.path.join(self.work, "st.json")],
                             capture_output=True, text=True, timeout=30)
        out, err = cat.communicate(timeout=10)
        self.assertEqual(snd.returncode, 0, snd.stderr)
        self.assertIn('"event": "rtp-send-xrun"', snd.stderr)
        self.assertIn('"lost_frames": 4800', snd.stderr)
        time.sleep(0.2)
        done.append(1)
        reader.join()
        heads = [struct.unpack("!BBHII", p[:12]) for p in pkts]
        self.assertEqual(len(pkts), (self.n - 4800) // 480)
        self.assertTrue(all(len(p) == 12 + 960 and h[1] & 0x7F == 96 for p, h in zip(pkts, heads)))
        markers = [i for i, h in enumerate(heads) if h[1] & 0x80]
        self.assertEqual(markers, [0, 49], "the first packet and the one after the overrun")
        steps = [(heads[i + 1][3] - heads[i][3]) & 0xFFFFFFFF for i in range(len(heads) - 1)]
        self.assertEqual(sorted(set(steps)), [480, 480 + 4800])
        self.assertEqual([(heads[i + 1][2] - heads[i][2]) & 0xFFFF for i in range(len(heads) - 1)],
                         [1] * (len(heads) - 1), "no sequence number skipped: the gap is in time only")
        self.assertGreaterEqual(len(srs), 1)
        self.assertTrue(any(b"time=" in x for x in srs))
        # The capture child: the gap as 100 ms of silence and one overrun line, the rest in order.
        self.assertEqual([x for x in err.decode().splitlines() if "overrun" in x],
                         ["rtp overrun: 100.0 ms lost, filled with silence at source frame 23520, 4800 frames"])
        got = struct.unpack("<%dh" % (len(out) // 2), out)
        cut = 49 * 480
        self.assertEqual(list(got[:cut]), [i % 1000 for i in range(cut)])
        self.assertEqual(set(got[cut:cut + 4800]), {0})
        self.assertEqual(got[cut + 4800], (cut + 4800) % 1000, "the audio after the gap is where it was in time")
        for sk in (rtp, rtcp):
            sk.close()


class ReadFailures(unittest.TestCase):
    def test_a_capture_that_never_starts_ends_the_sender(self):
        # Gangleri, 2026-11-30: with the whole-buffer start threshold every read failed and nothing
        # was sent or said. Now the failures are logged, nothing is sent, and the sender exits 4.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        work = scratch.name
        raw = os.path.join(work, "in.raw")
        with open(raw, "wb") as f:
            f.write(bytes(96000))
        st = os.path.join(work, "st.json")
        p = subprocess.run([sys.executable, "-I", os.path.join(TOOLS, "rtp_send.py"), "--input", raw, "--group", GROUP,
                            "--port", str(free_base(2, socket.SOCK_DGRAM)), "--test-fail-reads", "--status", st],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 4, p.stderr)
        self.assertIn('"event": "rtp-send-read-failed"', p.stderr)
        self.assertIn('"in_a_row": %d' % S.READ_FAIL_MAX, p.stderr)
        with open(st) as f:
            self.assertEqual(json.load(f)["packets"], 0)


if __name__ == "__main__":
    unittest.main()
