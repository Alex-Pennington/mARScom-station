#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Plan or replay ONE closed radio FLAC or scanner WAV in a private offline directory."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import struct
import sys
import tempfile
import wave

import numpy as np
import scipy
from scipy.io import wavfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gale_rx as rx
import modem_verdict
import recorded_decode as worker
from rx_events import live_recording_observations

PROFILE = "bigbrain-v3"
PROGRAMS = ("m110a_rx", "modem_tx_wav", "reencode_check.py", "appc_rx", "m110d_rx", "ale-rx",
            "reencode_serial.py", "m110d_tx", "appc_tx")  # the last three: the D and C content check
DRIVERS = ("bigbrain", "recorded_decode", "gale_rx", "gale_flac", "modem_verdict", "m110a_check",
           "content_check", "rx_events")
ALE_OFFSETS = "0,-125,125,-250,250,-375,375,-500,500"
FLAGS = {"m110a-offsets": ",".join(map(str, worker.OFFSETS)), "m110a-offset-jobs": 1,
         "m110a-max-message-s": "300", "m110d-phase-retry": True, "ale-offsets-net": ALE_OFFSETS,
         "ale-offsets-park": ALE_OFFSETS, "appc-piece-s": "1800", "appc-overlap-s": "600",
         "m110d-max-message-s": rx.M110D_OFFLINE_MAX_S,
         "strict-decoders": True, "require-pass-reports": True}


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(canonical(data)).hexdigest()


def profile(binaries):
    programs = {}
    for name in PROGRAMS:
        path = binaries / name
        if not path.is_file() or not os.access(path, os.R_OK if name.endswith(".py") else os.X_OK):
            raise ValueError("required receiver or check missing: " + name)
        programs[name] = rx.sha256_file(path)[0]
    return {"name": PROFILE, "flags": FLAGS, "programs": programs,
            "passes": ["m110a_rx AUTO + reencode", " ".join(rx.m110d_offline_args("m110d_rx", "--phase-retry")),
                       "appc_rx --out-dir", "ale-rx", "ale-rx --soft"],
            "drivers": {n: rx.sha256_file(HERE / (n + ".py"))[0] for n in DRIVERS},
            "python": sys.version.split()[0], "numpy": np.__version__, "scipy": scipy.__version__}


def utc(value):
    t = datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def context_for(side, events=None):
    offset = side.get("ale_offset_hz", 0)
    if type(offset) not in (int, float) or not math.isfinite(offset) or abs(offset) >= 4000:
        raise ValueError("invalid measured offset")
    first_utc = datetime.fromisoformat(utc(side["start_utc"]))
    last_utc = None
    if "end_utc" in side:
        last_utc = datetime.fromisoformat(utc(side["end_utc"]))
        if not timedelta(0) <= last_utc - first_utc <= timedelta(days=1):
            raise ValueError("invalid recording time interval")
        side = dict(side, start_utc=first_utc.isoformat(), end_utc=last_utc.isoformat())
    seen = {}
    live = list(side.get("fallback_live", []))
    if events is not None:
        if not events.is_dir() or "end_utc" not in side:
            raise ValueError("event lookup needs a directory and a recording end time")
        live.extend(live_recording_observations(events, side))
    for ev in live:
        if not re.fullmatch("[0-9a-f]{64}", ev["sha256"]):
            raise ValueError("invalid live digest")
        obs = {k: ev.get(k) for k in ("waveform", "mode", "sha256", "bytes")}
        obs["sample_utc"] = utc(ev["sample_utc"])
        sample = datetime.fromisoformat(obs["sample_utc"])
        if sample < first_utc or (last_utc is not None and sample >= last_utc):
            continue
        if obs["bytes"] is not None and (type(obs["bytes"]) is not int or obs["bytes"] < 0):
            raise ValueError("invalid live byte count")
        key = tuple(obs[k] for k in ("sample_utc", "waveform", "mode", "sha256"))
        seen[key] = obs

    def elapsed(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    gaps = []
    for gap in side.get("overruns", []):
        item = {k: gap[k] for k in ("s", "ms", "window_s") if k in gap}
        if "window_s" in item:
            window = item["window_s"]
            if not (isinstance(window, list) and len(window) == 2 and all(map(elapsed, window))
                    and window[0] < window[1]):
                raise ValueError("invalid recording gap window")
            # gale_rx reads gaps carrying an offset, including exact RTP windows.
            item.setdefault("s", window[0])
        if not elapsed(item.get("s")) or (item.get("ms") is not None and not elapsed(item["ms"])):
            raise ValueError("invalid recording gap")
        gaps.append(item)
    for start, duration in side.get("lost", []):  # scanner data_capture.h, seconds
        if not elapsed(start) or not elapsed(duration) or duration == 0:
            raise ValueError("invalid scanner loss interval")
        # DataCapture serializes each count separately in seconds. Sum
        # integer samples so two adjacent windows never intersect by an ulp.
        first, count = round(start * 8000), round(duration * 8000)
        if count < 1:
            raise ValueError("scanner loss shorter than one sample")
        gaps.append({"s": first / 8000, "ms": count / 8, "window_s": [first / 8000, (first + count) / 8000]})
    return {"ale_offset_hz": float(offset) if offset else 0, "overruns": gaps,
            "live": sorted(seen.values(), key=lambda ev: (datetime.fromisoformat(ev["sample_utc"]), canonical(ev)))}


def plan(source, side, site, binaries, events=None):
    if side.get("closed") is not True or source.is_symlink() or not source.is_file():
        raise ValueError("need a closed regular input")
    if source.suffix not in (".wav", ".flac"):
        raise ValueError("expected a scanner .wav or radio .flac")
    for value in (site, side["radio"]):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
            raise ValueError("invalid site or radio")
    sha, size = rx.sha256_file(source)
    if sha != side.get("decode_pending"):
        raise ValueError("source does not match its committed digest")
    if "start_utc" not in side and source.suffix == ".wav":
        stamp = datetime.fromtimestamp(side["utc_start_unix"], tz=timezone.utc)
        side = dict(side, start_utc=stamp.isoformat())
    context = context_for(side, events)
    if "frames" in side:
        if type(side["frames"]) is not int or side["frames"] < 0:
            raise ValueError("invalid source frame count")
        context["source_frames"] = side["frames"]
    if source.suffix == ".wav" and "seconds" in side:
        # DataCapture writes exact duration to six places at 8 kHz.
        seconds = side["seconds"]
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("invalid scanner duration")
        n = round(seconds * 8000)
        if context.setdefault("source_frames", n) != n:
            raise ValueError("scanner duration and frame count disagree")
    if not size and context.get("source_frames"):
        raise ValueError("empty file for non-empty recording")
    spec = profile(binaries)
    job = {"site": site, "radio": side["radio"], "start_utc": utc(side["start_utc"]),
           "format": source.suffix[1:], "input_sha256": sha, "input_bytes": size,
           "profile": PROFILE, "profile_sha256": digest(spec), "context_sha256": digest(context)}
    return job, spec, context


def scanner_pcm(source, expected_frames):
    """Validate the RIFF container as well as its PCM before any pass runs."""
    size = source.stat().st_size
    with source.open("rb") as f:
        header = f.read(12)
        if (len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE"
                or int.from_bytes(header[4:8], "little") + 8 != size):
            raise ValueError("invalid scanner RIFF size or format")
        fmt, count = False, None
        while f.tell() < size:
            chunk = f.read(8)
            if len(chunk) != 8:
                raise ValueError("truncated WAV chunk header")
            tag, length = struct.unpack("<4sI", chunk)
            end = f.tell() + length + (length & 1)
            if end > size:
                raise ValueError("truncated WAV chunk")
            if tag == b"fmt ":
                if (fmt or length < 16 or struct.unpack("<HHIIHH", f.read(16)) !=
                        (1, 1, 8000, 16000, 2, 16)):
                    raise ValueError("need an 8 kHz mono S16 PCM scanner capture")
                fmt = True
            elif tag == b"data":
                if not fmt or count is not None or length % 2 or (length == 0 and end != size):
                    raise ValueError("invalid WAV data chunk")
                count = length // 2
                data = f.read(length)
                if len(data) != length:
                    raise ValueError("truncated WAV data")
            f.seek(end)
    if count is None or (expected_frames is not None and count != expected_frames):
        raise ValueError("missing or inconsistent WAV frame count")
    return np.frombuffer(data, dtype="<i2")


def run_passes(source, conf, offset, expected_frames=None):
    wav = str(source.parent / "decode.wav")
    if source.suffix == ".flac":
        x = rx.to_8k_mono(str(source), wav, strict=True, expected_frames=expected_frames)
    else:
        x = scanner_pcm(source, expected_frames)
    if len(x) == 0:
        rx.write_json(str(source.with_suffix(".results.json")), {"empty": True})
        return
    if len(x) < 8000:
        raise ValueError("shorter than the 110A preamble search minimum")
    x = modem_verdict.shift_audio(x, -offset)
    wavfile.write(wav, 8000, x)
    rx.decode_audio(str(source), wav, conf, x)


def check_content(row):
    """The D or C re-encode check ran to a verdict on exactly the bytes of this burst."""
    check = row.get("content", {})
    n, prefix = check.get("report_bytes"), check.get("report_sha256_prefix")
    if (check.get("verdict") not in ("content ok", "content wrong", rx.CONTENT_UNVERIFIABLE)
            or str(check.get("why", "")).startswith(rx.CHECK_FAILED)
            or type(check.get("exit")) is not int or check["exit"] != 0
            or type(n) is not int or n != row.get("payload_bytes")
            or not isinstance(prefix, str) or not re.fullmatch("[0-9a-f]{12}", prefix)
            or not row.get("payload_sha256", "").startswith(prefix)):
        raise ValueError("Appendix D or C content check failed or unavailable")


def check_passes(res):
    a, d, c = (res[key] for key in ("m110a", "m110d", "appc"))
    if a.get("missing") or a.get("checks_failed") != 0:
        raise ValueError("110A scan or content check failed")
    for m in a["messages"]:
        if not rx.modem_success(m):
            continue
        check = m.get("content", {})
        n, prefix = check.get("report_bytes"), check.get("report_sha256_prefix")
        if (not m.get("payload_file") or check.get("exit") != 0 or type(n) is not int
                or not 0 < n <= m["payload_bytes"] or not isinstance(prefix, str)
                or not re.fullmatch("[0-9a-f]{12}", prefix)
                or (n == m["payload_bytes"] and not m["payload_sha256"].startswith(prefix))):
            raise ValueError("110A payload or matching check unavailable")
    if d.get("exit") != 0 or c.get("ok") is not True:
        raise ValueError("incomplete Appendix D or C pass")
    if d.get("max_message_s") != rx.M110D_OFFLINE_MAX_S or d.get("cuts") != 0:
        raise ValueError("incomplete Appendix D stream")
    for m in d["messages"]:
        if m.get("stream_note") == "cut" or (m.get("payload") == "decoded" and m.get("eom") == "1"
                                               and not m.get("payload_file")):
            raise ValueError("inconsistent Appendix D payload")
        if m.get("payload_file"):
            check_content(m)
    for b in c["bursts"]:
        if b.get("clean") and (b.get("eom") is not True or not b.get("payload_file")):
            raise ValueError("inconsistent clean Appendix C burst")
        if b.get("received"):
            check_content(b)
    for tag in ("hard", "soft"):
        words = res["ale"][tag]
        if words.get("exit") != 0 or "?" in words["types"]:
            raise ValueError("missing or malformed ALE " + tag + " pass")


def mode_key(b):
    mode = b.get("mode") or ""
    if b["waveform"] == "110D":
        m = re.fullmatch(r"WID(\d+) ([A-Za-z])[a-z -]*", mode)
        if m:
            return "D" + m[1] + m[2].upper()
    if b["waveform"] == rx.APPC_WAVEFORM:
        return mode.removeprefix("C")
    return mode


def join_live(verdicts, live):
    """One observation per successful payload, preserving repeats and unmatched observations."""
    unmatched = list(live)
    for v in verdicts:
        v["sources"] = ["archive"]
        if not v.get("sha256"):
            continue
        for index, event in enumerate(unmatched):
            if event.get("bytes") is not None and event["bytes"] != v.get("payload_bytes", v.get("bytes")):
                continue
            if (v["waveform"], mode_key(v), v["sha256"]) == (event["waveform"], mode_key(event), event["sha256"]):
                v["sources"].append("live")
                v["live"] = unmatched.pop(index)
                break
    return unmatched


def replay(source, side, site, binaries, output, events=None):
    """Return a complete, immutable bundle in a NEW directory. Never write beside the input."""
    job, spec, context = plan(source, side, site, binaries, events)
    output = output.absolute()
    parent = output.parent
    st = parent.stat()
    if (st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700 or
            source.resolve().is_relative_to(parent.resolve()) or parent.is_symlink()):
        raise ValueError("need a separate private output parent (owner, mode 0700)")
    if output.exists() or output.is_symlink():
        raise FileExistsError("choose a new replay directory")
    conf = {**rx.DEFAULTS, **FLAGS, "bin-dir": str(binaries.resolve())}
    radio = job["radio"]
    with tempfile.TemporaryDirectory(prefix=".replay-", dir=parent) as tmp:
        work = Path(tmp)
        private = work / ("audio" + source.suffix)
        dev = work.stat().st_dev
        if rx.copy_verified(str(source), str(private), dev) != (job["input_sha256"], job["input_bytes"]):
            raise ValueError("input changed before decode")
        stage = work / "bundle"
        stage.mkdir(mode=0o700)
        closed = {"radio": radio, "start_utc": job["start_utc"], "closed": True, "overruns": context["overruns"]}
        rx.write_json(str(work / "audio.json"), closed)
        if job["input_bytes"]:
            worker.run_bounded(work, run_passes, private, conf, context["ale_offset_hz"],
                               context.get("source_frames"))
            with (work / "audio.results.json").open() as stream:
                result = json.load(stream)
        else:
            result = {"empty": True}
        manifest = {"schema": "bigbrain-result/1", "archive_only": True, "job": job, "job_id": digest(job),
                    "profile": spec, "context": context, "verdicts": [], "outcome": "empty-audio",
                    "artifacts": [], "passes": {}, "samples_8k": 0}
        if not result.get("empty"):
            check_passes(result)
            with wave.open(str(work / "decode.wav")) as f:
                manifest["samples_8k"] = f.getnframes()
            manifest["pcm_wav_sha256"] = rx.sha256_file(work / "decode.wav")[0]
            listing = rx.capture_listing(str(work / "audio"), result, closed, conf, str(stage), "audio",
                                         radio, job["start_utc"][:10], dev, stream_radio=radio)
            verdicts = listing["verdicts"]
            for v in verdicts:
                if v.get("success") and not (v.get("payload_file") or v.get("withheld")):
                    raise ValueError("missing payload artifact")
            counts = {k: result[k][counter] for k, counter in (("m110a", "decoded"), ("m110d", "acquired"),
                                                               ("appc", "received"))}
            counts.update({tag: result["ale"][tag]["words"] for tag in ("hard", "soft")})
            manifest.update(passes=counts, verdicts=verdicts, outcome="decoded" if (
                counts["hard"] or counts["soft"] or any(v.get("payload_file") for v in verdicts)) else "no-decodes")
            # Host wall time and the installation's optional BUILD.json are
            # not replay evidence. The bundle has exact per-program digests.
            result.pop("decoded_utc", None)
            result.pop("build", None)
            rx.write_verified(str(stage / "audio.results.json"), canonical(result) + b"\n", dev)
            for name in ("audio.ale-hard.jsonl", "audio.ale-soft.jsonl"):
                rx.copy_verified(str(work / name), str(stage / name), dev)
        manifest["live_only"] = join_live(manifest["verdicts"], context["live"])
        for path in sorted(stage.iterdir()):
            sha, size = rx.sha256_file(path)
            manifest["artifacts"].append({"file": path.name, "sha256": sha, "bytes": size})
        if profile(binaries) != spec or rx.sha256_file(source) != (job["input_sha256"], job["input_bytes"]):
            raise ValueError("input or decoder identity changed during replay")
        rx.write_verified(str(stage / "result.json"), canonical(manifest) + b"\n", dev)
        os.rename(stage, output)
        rx.fsync_dir(parent)
        return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--sidecar", type=Path, help="closed manifest (default SOURCE with extension .json)")
    parser.add_argument("--site", required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--events", type=Path, help="optional snapshot of the radio's modem-rx directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="new private offline bundle")
    mode.add_argument("--plan", action="store_true", help="print the immutable job description only")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        side = json.loads((args.sidecar or args.source.with_suffix(".json")).read_text())
        if args.plan:
            job = plan(args.source, side, args.site, args.bin_dir, args.events)[0]
            print(canonical(job).decode())
        else:
            signal.signal(signal.SIGTERM, worker.stop)
            os.nice(19)
            result = replay(args.source, side, args.site, args.bin_dir, args.out, args.events)
            print(result["job_id"], result["outcome"])
        return 0
    except (ValueError, OSError, KeyError, TypeError, OverflowError, RuntimeError, worker.DecoderFailed) as error:
        print(f"BIGBRAIN job incomplete ({type(error).__name__}): {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
