#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare the RTP reader against an ideal timestamp bridge and an ALSA file/null PCM.

Run as a separate process with a replay build's runtime directory. The ALSA
configuration contains only two virtual PCMs. No network or device is opened.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

import numpy as np
from scipy.signal import correlate

RATE, STEP = 48000, 480


def metrics(direct, loop):
    x, y = (np.frombuffer(b, "<i2").astype(float) for b in (direct, loop))
    lag = int(np.argmax(correlate(y, x, method="fft"))) - len(x) + 1

    def level(v):
        return round(float(20 * np.log10(np.sqrt(np.mean(v ** 2)) / 32768)), 6)

    return dict(direct_samples=len(x), loop_samples=len(y), lag_samples=lag, lag_ms=lag * 1000 / RATE,
                direct_dbfs=level(x), loop_dbfs=level(y), identical=direct == loop,
                pcm_sha256=hashlib.sha256(direct).hexdigest())


def virtual_capture(work, data, sender):
    path = work / "bridge.raw"
    path.write_bytes(data)
    alsa = sender.Alsa("fixture_rx")
    chunks = []
    try:
        for _ in range(len(data) // (STEP * 2)):
            frames, pcm = alsa.read(STEP)
            if frames != STEP:
                raise RuntimeError("short ALSA fixture read")
            chunks.append(pcm)
    finally:
        alsa.close()
    return b"".join(chunks)


def compare(work, sender, live, drop=None):
    rng = np.random.default_rng(15)
    x = rng.integers(-12000, 12001, 2 * RATE, dtype="<i2")
    t0, ts0, ssrc = 1767225600, 4096, 6
    stream = live.Stream()
    stream.on_rtcp(sender.rtcp_sr(ssrc, t0, ts0, 0, 0, "fixture", "time=NTP"))
    direct, gaps = [], set()
    # A time-indexed, initially silent bridge gives the virtual ALSA input
    # an independent reference. A skipped RTP packet remains zero here.
    reference = np.zeros_like(x)
    for i in range(0, len(x), STEP):
        if i == drop:
            continue
        packet = sender.rtp_pack(i // STEP, ts0 + i, ssrc, sender.le_to_be(x[i:i + STEP].tobytes()))
        reference[i:i + STEP] = np.frombuffer(packet[12:], dtype=">i2")
        stream.on_rtp(packet)
        direct.extend(stream.take(gaps))
    pcm = b"".join(b for _, b in direct)
    end = direct[-1][0] + len(direct[-1][1]) // 2
    report = metrics(pcm, virtual_capture(work, reference.tobytes(), sender))
    report.update(gaps=stream.c["gaps"], zero_frames=stream.c["zero_frames"],
                  gap_starts=sorted(g - ts0 for g in gaps), packet_count=stream.c["received"],
                  sample_span_s=stream.utc(end) - stream.utc(direct[0][0]))
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("runtime", type=Path)
    args = p.parse_args()
    sys.path.insert(0, str(args.runtime / "tools"))
    import rtp_send
    import live_110a
    with tempfile.TemporaryDirectory(prefix="rx-audio-") as tmp:
        work = Path(tmp)
        cfg = work / "asound.conf"
        cfg.write_text('pcm.null { type null }\n'
                       'pcm.fixture_rx { type file slave.pcm "null" file "/dev/null" '
                       f'infile "{work}/bridge.raw" format "raw" }}\n')
        os.environ["ALSA_CONFIG_PATH"] = str(cfg)
        results = {"clean": compare(work, rtp_send, live_110a),
                   "one_loss": compare(work, rtp_send, live_110a, drop=24000)}
    print(json.dumps(results, sort_keys=True, indent=2))
    for name, r in results.items():
        loss = int(name == "one_loss")
        if (not r["identical"] or r["lag_samples"] != 0 or r["direct_samples"] != 2 * RATE or
                r["sample_span_s"] != 2 or r["gaps"] != loss or r["zero_frames"] != loss * STEP or
                r["packet_count"] != 200 - loss or r["gap_starts"] != ([24000] if loss else [])):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
