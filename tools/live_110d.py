#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live Appendix D from the station RTP group to gale-rx's live socket."""
import argparse
import base64
from collections import deque
import json
import math
import os
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time

import numpy as np
from scipy.signal import resample_poly

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from modem_payload import unescape_110d, write_bytes_private
from live_110a import Feed, RATE, Stream, open_rtp

# m110d_rx reads a zero-length data chunk to EOF.
HEADER = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 0, b"WAVE", b"fmt ", 16,
                     1, 1, 8000, 16000, 2, 16, b"data", 0)


class Audio:
    """gale_rx.to_8k_mono in 100 ms pieces. Keep both halves of the 121-tap
    resample_poly filter across cuts, aligned to the same 1:6 sample grid."""
    def __init__(self):
        self.buf = bytes(60 * 2)

    def push(self, pcm):
        self.buf += pcm
        while len(self.buf) >= (4800 + 120) * 2:
            x = np.frombuffer(self.buf, "<i2", 4800 + 120).astype(float)
            y = resample_poly(x, 1, 6)[10:-10]
            yield np.clip(np.round(y), -32768, 32767).astype("<i2").tobytes()
            self.buf = self.buf[4800 * 2:]


# Keep the final decode attempts even after hours of idle search.
MODEM_LINES = 32
MAX_LINE = 512
FREQUENCY = re.compile(rb"hz|freq|carrier|tune|channel|dial|\bbin\b|\b(?:rf|fo|f)\s*[:=]", re.I)


class ModemOutput:
    """StreamRx writes diagnostics before each flushed message=N ... blank
    block. Use one pipe to preserve that ordering across back-to-back bursts."""
    def __init__(self):
        self.partial = b""
        self.report = None
        self.lines = deque(maxlen=MODEM_LINES)
        self.skipped = 0

    def read(self, chunk):
        parts = chunk.split(b"\n")
        parts[0] = self.partial + parts[0]
        self.partial = parts.pop()
        for line in parts:
            if self.report is not None:
                if not line:
                    yield self.report, self.lines, self.skipped
                    self.report = None
                    self.lines = deque(maxlen=MODEM_LINES)
                    self.skipped = 0
                elif b"=" in line:
                    key, value = line.decode("ascii").split("=", 1)
                    self.report[key] = value
            elif line.startswith(b"message="):
                self.report = {"message": line[8:].decode("ascii")}
            elif line.startswith(b"failed_burst="):
                # Separate namespace from the modem's successful message count.
                self.report = {"message": "-" + line[13:].decode("ascii")}
            elif line:
                if len(self.lines) == MODEM_LINES:
                    self.skipped += 1
                if len(line) > MAX_LINE or FREQUENCY.search(line):
                    self.lines.append("[redacted]")
                else:
                    self.lines.append(line.decode("ascii", "replace"))
        # Bound unterminated diagnostics, but never truncate a payload.
        if self.report is None:
            self.partial = self.partial[:MAX_LINE + 1]


def journal(fields, skipped):
    def measurement(name):
        value = float(fields[name]) if name in fields else None
        return value if value is not None and math.isfinite(value) else None

    # Only the receiver's numeric deviation can cross the frequency filter.
    # Search bins plus phase refinements are within +/-300 Hz.
    offset = measurement("freq_offset_hz")
    evm = measurement("evm_db")
    snr = measurement("eq_snr_db")
    eom = fields.get("eom") == "1"
    reason = fields.get("end_reason", "eom" if eom else "no-eom")
    if reason not in {"eom", "cut", "input-ended", "lost-sync", "wrong-wid",
                      "no-preamble", "no-eom", "unsupported-mode", "bad-count"}:
        reason = "unknown"
    return {"event": "burst", "burst": int(fields["message"]),
            "wid": int(fields["wid"]) if "wid" in fields else None,
            "interleaver": fields.get("interleaver"), "eom": eom, "complete": eom,
            "bytes": int(fields.get("bytes", 0)), "modem_lines_skipped": skipped,
            "quality_db": evm if evm is not None else snr, "evm_db": evm, "snr_db": snr,
            "carrier_offset_hz": offset if offset is not None and abs(offset) <= 300 else None,
            "input_level_dbfs": measurement("input_level_dbfs"), "end_reason": reason}


def burst(fields, stream, origin):
    if fields.get("dcd") != "1" or not fields.get("text"):
        return None
    data = unescape_110d(fields["text"])
    if len(data) != int(fields["bytes"]):
        raise ValueError("m110d_rx payload length mismatch")
    il = fields["interleaver"][0].upper()
    complete = fields["eom"] == "1"
    first = stream.utc(origin + round(float(fields["stream_start_s"]) * RATE))
    end = stream.utc(origin + round(float(fields["stream_end_s"]) * RATE))
    return {"burst": int(fields["message"]), "waveform": "110D", "mode": "D" + fields["wid"] + il,
            "interleave": il, "rate": int(fields["rate"]), "bf": int(fields["bf"]),
            "complete": complete, "modem_verdict": "accepted" if complete else "no-eom",
            # Feed quality drives ARQ rate control. Keep EVM diagnostic only.
            "quality_db": None, "data_b64": base64.b64encode(data).decode(),
            "carrier_sample_utc": first, "last_data_sample_utc": end,
            "no_carrier_sample_utc": end, "no_carrier_wall": time.time()}


def run(a, modem):
    # Feed replies asynchronously (including immediate queue-full errors).
    pending_events = {}
    journal_lock = threading.Lock()

    def event(rec):
        if rec["event"] == "feed":
            rec.update(pending_events.pop(rec["burst"]))
        with journal_lock:
            print(json.dumps(rec), flush=True)

    feed = Feed(a.feed, a.radio, event)
    metadata = Feed(a.feed, a.radio, lambda rec: None)
    rtp, rtcp = open_rtp(a.group, a.port, a.iface)
    stream = Stream()
    audio = Audio()
    origin = None
    frames = 0
    pending = bytearray(HEADER)
    output = ModemOutput()
    os.set_blocking(modem.stdin.fileno(), False)
    next_status = 0
    while True:
        if modem.poll() is not None:
            raise RuntimeError(f"m110d_rx exited with status {modem.returncode}")
        if a.status and time.monotonic() >= next_status:
            write_bytes_private(a.status, json.dumps(dict(stream.c, modem_pid=modem.pid)).encode())
            next_status = time.monotonic() + 5
        ready, writable, _ = select.select([rtp, rtcp, modem.stdout], [modem.stdin] if pending else [], [], .05)
        if modem.stdout in ready:
            chunk = os.read(modem.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError(f"m110d_rx exited with status {modem.wait()}")
            for fields, lines, skipped in output.read(chunk):
                number = int(fields["message"])
                for line in lines:
                    event({"event": "m110d_rx", "burst": number, "line": line})
                measures = journal(fields, skipped)
                event(measures)
                msg = burst(fields, stream, origin)
                if not msg and "stream_start_s" in fields and "stream_end_s" in fields and origin is not None:
                    msg = dict(burst=number, waveform="110D", metadata_only=True,
                               mode="D" + fields["wid"] if fields.get("wid") else "110D",
                               carrier_sample_utc=stream.utc(origin + round(float(fields["stream_start_s"]) * RATE)),
                               no_carrier_sample_utc=stream.utc(origin + round(float(fields["stream_end_s"]) * RATE)))
                if msg:
                    msg.update({k: measures[k] for k in ("input_level_dbfs", "snr_db", "evm_db", "wid",
                                                         "modem_lines_skipped")})
                    if msg.get("metadata_only"):
                        metadata.put(msg)
                        continue
                    pending_events[number] = {
                        "wid": int(fields["wid"]), "interleaver": fields["interleaver"],
                        "eom": msg["complete"], "bytes": int(fields["bytes"]),
                        "modem_lines_skipped": skipped,
                    }
                    feed.put(msg)
        if rtcp in ready:
            stream.on_rtcp(rtcp.recv(2048))
        if rtp in ready:
            stream.on_rtp(rtp.recv(2048))
            for ext, pcm in stream.take():
                origin = ext - frames
                frames += len(pcm) // 2
                for piece in audio.push(pcm):
                    pending.extend(piece)
                if len(pending) > 20 * 16000:
                    raise RuntimeError("m110d_rx input stalled")
        if writable:
            try:
                del pending[:os.write(modem.stdin.fileno(), pending)]
            except BrokenPipeError:
                raise RuntimeError(f"m110d_rx exited with status {modem.wait()}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--modem", required=True)
    ap.add_argument("--group", default="239.192.85.7")
    ap.add_argument("--port", type=int, default=5004)
    ap.add_argument("--iface", default="")
    ap.add_argument("--feed", required=True)
    ap.add_argument("--radio", required=True)
    ap.add_argument("--status")
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        with subprocess.Popen([a.modem, "--stream", "-v"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as modem:
            try:
                run(a, modem)
            finally:
                modem.terminate()
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as e:
        print(f"ERROR live-110d: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
