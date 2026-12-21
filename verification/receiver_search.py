#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Signed 2G acquisition diagnostics for the off-air replay. See docs/receiver-replay.md."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receiver_replay as rr  # noqa: E402

GRIDS = {"default": None, "three": "0,-60,60", "nine": rr.GRID}


def score(rows, sent):
    # Keep late words visible in this diagnostic. Never count them as on-time
    # or relax the ordinary replay's 35 ms gate. Half a word is ambiguous.
    slots, errors = [], []
    for word, end, _, _ in rows:
        slot = min(range(len(sent)), key=lambda i: abs(end - sent[i][0]))
        delta = round(1000 * (end - sent[slot][0]), 3)
        rr.check(abs(delta) < 196 and sent[slot][1] == word, "wrong or ambiguous word")
        rr.check(not slots or slot + 1 > slots[-1], "repeated or reversed word")
        slots.append(slot + 1)
        errors.append(delta)
    late = [slot for slot, error in zip(slots, errors) if abs(error) > 35]
    return dict(slots=slots, end_error_ms=errors, outside_35ms=late)


def compare(args, work, case, offset):
    iq, truth = rr.fixture(args, work, case)
    sent = truth[rr.DIAL]
    rate, words = rr.wavfile.read(work / "words.wav")
    rr.check(rate == 8000, "wrong generator rate")
    signal = rr.usb(words, rr.DIAL + offset, scale=.125)
    samples = np.zeros(5 * rr.RATE, dtype=complex)
    samples[:len(signal)] = signal
    rr.write_iq(iq, samples)
    result = dict(iq_sha256=rr.sha(iq), grids={})
    for name, grid in GRIDS.items():
        pcm, delay, link = rr.reference(args, iq, work, rr.DIAL, grid)
        radio = work / "radio.raw"
        rr.audio48(np.fromfile(pcm, "<i2")).tofile(radio)
        link48 = rr.link48(args, rr.DIAL, radio, delay, grid)
        options = ["--offsets", grid] if grid is not None else []
        scan, cues = rr.scan(args, work, iq, "local", *options)
        rr.check(all(r["khz"] * 1000 == rr.DIAL for r in scan), "unexpected channel")
        rows = [(r["word"], r["unix"] - rr.T0, r["offset_hz"], r["fec"]) for r in scan]
        result["grids"][name] = dict(link=score(link, sent), link48=score(link48, sent),
                                     local=score(rows, sent), cues=cues)
        if offset == 0 and case == "clean" and name == "default" and args.timing_audio:
            args.timing_audio.mkdir()
            (args.timing_audio / "channel.raw").write_bytes(pcm.read_bytes())
            (args.timing_audio / "radio.raw").write_bytes(radio.read_bytes())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--timing-audio", type=Path, help="new folder for the clean 8 and 48 kHz timing inputs")
    args = parser.parse_args()
    args.bin, args.probe = args.bin.resolve(), args.probe.resolve()
    for case in ("clean", "weak"):
        for offset in (0, -60, 60, -125, 125):
            with tempfile.TemporaryDirectory() as tmp:
                result = compare(args, Path(tmp).resolve(), case, offset)
            print(json.dumps(dict(case=case, shift_hz=offset, **result), sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
