#!/usr/bin/env python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""A read-only tap on a station's receive audio (RTP L16, 48 kHz mono), for the T6 video (tools/t6_record.sh).

    python3 -I - GROUP PORT IFACE [SECONDS]  < tools/rtp_tap.py        (run on the station, over ssh; it writes no file there)

It joins the multicast group as one more listener, the way gale-rx and the live decoders do, and writes to stdout one
record per RTP packet: ">dIHH" = this host's clock (epoch seconds) at arrival, the RTP timestamp, the sequence number
and the payload length, then the payload as it came (big-endian S16). It stops at SECONDS (default: never) or when
stdout closes. Nothing is sent and nothing on the station changes: gale-rx still gets every packet.
tools/t6_video.py puts the packets back on a timeline.
"""
import fcntl
import socket
import struct
import sys
import time


def iface_addr(name):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack('256s', name.encode()[:15]))[20:24])  # SIOCGIFADDR
    finally:
        s.close()


def main(argv):
    group, port, iface = argv[1], int(argv[2]), argv[3]
    seconds = float(argv[4]) if len(argv) > 4 else None
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except (AttributeError, OSError):
        pass
    s.bind(('', port))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(group) + socket.inet_aton(iface_addr(iface)))
    s.settimeout(1.0)
    out = sys.stdout.buffer
    end = None if seconds is None else time.time() + seconds
    while end is None or time.time() < end:
        try:
            pkt, _ = s.recvfrom(4096)
        except socket.timeout:
            continue
        now = time.time()
        if len(pkt) < 12 or pkt[0] >> 6 != 2:
            continue
        cc = pkt[0] & 0x0F
        off = 12 + 4 * cc
        if pkt[0] & 0x10:   # an extension header
            off += 4 + 4 * struct.unpack('>H', pkt[off + 2:off + 4])[0]
        seq, ts = struct.unpack('>HI', pkt[2:8])
        pay = pkt[off:]
        try:
            out.write(struct.pack('>dIHH', now, ts, seq, len(pay)) + pay)
            out.flush()
        except (BrokenPipeError, ValueError):
            return 0
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv if sys.argv[0] != '-' else ['-'] + sys.argv[1:]))
