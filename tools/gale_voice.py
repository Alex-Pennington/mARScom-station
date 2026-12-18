#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""gale-voice: Codec2 voice as a 110A payload, and back (M7, the Codec2 part).

Codec2 (David Rowe, LGPL-2.1) is the voice coder for our own end-to-end tests until a
MELPe coder exists (docs/terminal-plan.md, Q4). It is not MELPe and nothing else on the
air decodes it. gale-voice runs the Codec2 command-line coders c2enc and c2dec and
nothing else: it keys no radio and opens no audio device.

  gale-voice encode SPEECH.wav VOICE.c2              speech -> Codec2 1200 bits
  gale-voice decode VOICE.c2 SPEECH.wav              Codec2 bits -> 8 kHz speech
  gale-voice info VOICE.c2                           one JSON line: mode, frames, seconds
  gale-voice send --in SPEECH.wav --mode MODE --payload BASE.bin --out BASE.wav [--gale-tx PATH]
                 [--level-dbfs D] [--service S]
                                                     encode, then gale-tx writes the 110A WAV
                                                     (--level-dbfs goes to gale-tx; without it,
                                                     gale-tx's own default level; --service goes
                                                     to gale-tx, which tags the burst with it;
                                                     --world is read as --service for one release)

The payload is a Codec2 file as c2enc writes it for a name ending in .c2: a 7-byte
header (magic C0 DE C2, version major and minor, mode, flags), then the frames, each
packed into whole bytes. The header lets the receiving end tell voice from other data and
decode it in the right mode. Codec2 1200: 48 bits per 40 ms frame, 6 bytes, 150 bytes a
second, the rate of 110A 1200 bps (MODES below).

SPEECH.wav: 16-bit PCM, mono or stereo (mixed to mono), at most MAX_SECONDS. Any rate
other than 8000 Hz is resampled to 8000 Hz (needs numpy and scipy). decode writes 8000 Hz
mono 16-bit PCM.

send prints one JSON line on success, gale-tx's own line with a "codec2" entry added,
so tools/gale_ctl.py's poll_send() finishes it as it finishes a typed message. It never
plays the WAV.

Exit 0 on success; 2 for a refused request (bad input, a payload gale-tx refuses); 1 when
c2enc, c2dec or gale-tx is missing or fails. On failure nothing is left at the output path.

Where the coders are: GALE_C2ENC and GALE_C2DEC, else GALE_CODEC2_ROOT/usr/bin (a root
that Ubuntu's codec2 and libcodec2-1.2 packages were unpacked into; its library directory
then goes on LD_LIBRARY_PATH), else c2enc and c2dec on PATH (Ubuntu noble: apt install
codec2). The module's top level is standard library only, so gale-term imports it.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

MAGIC = b"\xc0\xde\xc2"
HEADER_BYTES = 7
RATE = 8000
MAX_SECONDS = 120.0
TIMEOUT_S = 60.0
# Codec2 mode numbers in the .c2 header (codec2.h CODEC2_MODE_*): bits per frame, frame s.
CODEC2 = {0: ("3200", 64, 0.020), 1: ("2400", 48, 0.020), 2: ("1600", 64, 0.040), 3: ("1400", 56, 0.040),
          4: ("1300", 52, 0.040), 5: ("1200", 48, 0.040), 8: ("700C", 28, 0.040)}
CODEC2_MODE = "1200"  # the legacy default
ENCODE_MODES = (CODEC2_MODE, "700C")
MODES = ("1200S", "1200L", "2400S")  # the 110A modes voice goes out in
LIB_ARCH = "usr/lib/x86_64-linux-gnu"


class Refused(Exception):
    """A request gale-voice will not carry out (exit 2)."""


class Failed(Exception):
    """A coder or gale-tx missing or failing (exit 1)."""


# ---- the payload: a Codec2 file with its header --------------------------------------

def parse_header(data):
    """The .c2 header of data as a dict (mode, bits, frame_s, frame_bytes, version), or
    None when data does not start with a Codec2 header of a known mode."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < HEADER_BYTES or data[:3] != MAGIC:
        return None
    m = CODEC2.get(data[5])
    if m is None:
        return None
    name, bits, frame_s = m
    return {"mode": name, "mode_id": data[5], "bits": bits, "frame_s": frame_s, "frame_bytes": (bits + 7) // 8,
            "version": f"{data[3]}.{data[4]}", "flags": data[6]}


def info(data):
    """{codec2 mode, frames, seconds, bytes} of a Codec2 payload, or None."""
    h = parse_header(data)
    if h is None:
        return None
    frames = (len(data) - HEADER_BYTES) // h["frame_bytes"]
    return {"codec2": h["mode"], "frames": frames, "seconds": round(frames * h["frame_s"], 2), "bytes": len(data),
            "version": h["version"]}


MELPE_MAGIC = b"MELP\x01"
MELPE_PROFILES = ((600, 7, 720), (1200, 11, 540), (2400, 7, 180))


def melpe_mode_profile(mode):
    for rate, _, _ in MELPE_PROFILES:
        if mode == f"{rate}V":
            return f"melpe-{rate}"
    return None


def melpe_clip(data):
    """Voice profile, bit rate and frame count of one complete appliance clip."""
    if len(data) < 6 or not data.startswith(MELPE_MAGIC) or data[5] >= len(MELPE_PROFILES):
        return None
    rate, size, samples = MELPE_PROFILES[data[5]]
    frames, remainder = divmod(len(data) - 6, size)
    if not frames or remainder or frames * samples > MAX_SECONDS * RATE:
        return None
    return f"melpe-{rate}", rate, frames * samples


def melpe_library():
    return Path(os.environ.get("GALE_MELPE_STREAM", Path(__file__).with_name("libgale_melpe_stream.so")))


def decoder_problem(profile):
    if profile == "codec2-700c":
        return None if coder("c2dec")[0] else "c2dec not found"
    if any(profile == f"melpe-{rate}" for rate, _, _ in MELPE_PROFILES):
        library = melpe_library()
        return None if library.is_file() and os.access(library, os.R_OK) else "MELPe streaming library not found or unreadable"
    return "unknown voice profile"


def run_melpe(role, rate, chunk, data):
    library = melpe_library()
    worker = Path(__file__).with_name("gale_melpe.py")
    try:
        result = subprocess.run([sys.executable, "-I", str(worker), library, role, str(rate), str(chunk)],
                                input=data, capture_output=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise Failed(f"MELPe streaming {role} timed out") from e
    if result.returncode != 0:
        raise Failed(f"MELPe streaming {role} failed")
    return result.stdout


def encode_melpe(speech_wav, output, rate):
    number = next(i for i, (bps, _, _) in enumerate(MELPE_PROFILES) if bps == rate)
    _, size, frame = MELPE_PROFILES[number]
    pcm = read_speech(speech_wav)
    frames = (len(pcm) + 2 * frame - 1) // (2 * frame)
    if frames * frame > MAX_SECONDS * RATE or 6 + frames * size > 8192:
        raise Refused("the MELPe clip exceeds the single-burst size limit")
    pcm += bytes(2 * frame * frames - len(pcm))
    encoded = run_melpe("encoder", rate, 73, pcm)
    if len(encoded) != frames * size:
        raise Failed("MELPe streaming encoder produced an unexpected number of frames")
    with tempfile.TemporaryDirectory(prefix=".gale-voice.", dir=Path(output).resolve().parent) as work:
        tmp = Path(work) / "clip.melpe"
        tmp.write_bytes(MELPE_MAGIC + bytes((number,)) + encoded)
        os.replace(tmp, output)
    return {"profile": f"melpe-{rate}", "seconds": frames * frame / RATE, "bytes": 6 + len(encoded)}


def decode_live(payload, output):
    clip = melpe_clip(payload)
    if clip is None:
        decode(payload, output)
        return
    _, rate, samples = clip
    decoded = run_melpe("decoder", rate, 32, payload[6:])
    if len(decoded) != 2 * samples:
        raise Failed("MELPe streaming decoder returned an unexpected number of samples")
    with wave.open(output, "wb") as speech:
        speech.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        speech.writeframes(decoded)


def live_profile(data, waveform, mode, allowed):
    """Describe a complete, service-authorized voice payload in its observed modem mode."""
    clip = melpe_clip(data)
    if clip is not None:
        profile, rate, samples = clip
        # The application container identifies the clip. Older modems report the carrier's S label.
        modes = (f"{rate}S", f"{rate}H") if rate in (600, 1200) else ("2400S",)
        if profile in allowed and waveform == "110A" and mode in modes:
            return {"profile": profile, "seconds": round(samples / RATE, 3)}
        return None
    if "codec2-700c" not in allowed or (waveform, mode) != ("110A", "1200S"):
        return None
    header = parse_header(data)
    if not header or header["mode"] != "700C" or header["flags"] != 0:
        return None
    frames, partial = divmod(len(data) - HEADER_BYTES, header["frame_bytes"])
    seconds = round(frames * header["frame_s"], 2)
    if not frames or partial or seconds > MAX_SECONDS:
        return None
    return {"profile": "codec2-700c", "seconds": seconds}


def describe(data):
    """One line for a screen: "voice Codec2 1200, 6.0 s", or None when data is not Codec2."""
    i = info(data)
    return None if i is None else f"voice Codec2 {i['codec2']}, {i['seconds']:.1f} s"


# ---- the coders ------------------------------------------------------------------------

def coder(name):
    """(path, env) for c2enc or c2dec; path None when it is not found."""
    env = dict(os.environ)
    given = os.environ.get("GALE_" + name.upper())
    root = os.environ.get("GALE_CODEC2_ROOT")
    if given:
        path = given
    elif root:
        path = os.path.join(root, "usr", "bin", name)
    else:
        path = shutil.which(name)
    if root:
        lib = os.path.join(root, LIB_ARCH)
        env["LD_LIBRARY_PATH"] = lib + (os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None, env
    return path, env


def found():
    """True when both coders can be run."""
    return coder("c2enc")[0] is not None and coder("c2dec")[0] is not None


def run_coder(name, args):
    path, env = coder(name)
    if path is None:
        raise Failed(f"{name} not found (apt install codec2, or GALE_CODEC2_ROOT / GALE_{name.upper()})")
    p = subprocess.run([path, *args], capture_output=True, text=True, env=env, timeout=TIMEOUT_S)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or ["(no output)"]
        raise Failed(f"{name} exited {p.returncode}: {tail[0]}")


def read_speech(path):
    """16-bit PCM WAV -> 8 kHz mono int16 sample bytes."""
    try:
        with wave.open(path, "rb") as w:
            ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            if width != 2 or ch not in (1, 2):
                raise Refused(f"{path}: 16-bit PCM, mono or stereo only (it is {8 * width}-bit, {ch} channels)")
            if n / rate > MAX_SECONDS:
                raise Refused(f"{path}: {n / rate:.1f} s, at most {MAX_SECONDS:g} s")
            raw = w.readframes(n)
    except (OSError, EOFError, wave.Error) as e:
        raise Refused(f"cannot read {path}: {e}")
    if not raw:
        raise Refused(f"{path}: no samples")
    if ch == 1 and rate == RATE:
        return raw if sys.byteorder == "little" else _swap16(raw)
    try:
        import numpy as np
        from scipy.signal import resample_poly
    except ImportError:
        raise Refused(f"{path}: {rate} Hz, {ch} channels; only 8000 Hz mono is read without numpy and scipy")
    x = np.frombuffer(raw, dtype="<i2").astype(float).reshape(-1, ch).mean(axis=1)
    if rate != RATE:
        from math import gcd
        g = gcd(RATE, rate)
        x = resample_poly(x, RATE // g, rate // g)
    return np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes()


def _swap16(b):
    a = bytearray(b)
    a[0::2], a[1::2] = b[1::2], b[0::2]
    return bytes(a)


def encode(speech_wav, out_c2, codec2_mode=CODEC2_MODE):
    """SPEECH.wav -> Codec2 file (header and frames) at out_c2; returns info()."""
    if codec2_mode not in ENCODE_MODES:
        raise Refused(f"Codec2 mode {codec2_mode}: one of {' '.join(ENCODE_MODES)}")
    pcm = read_speech(speech_wav)
    d = os.path.dirname(os.path.abspath(out_c2))
    with tempfile.TemporaryDirectory(prefix=".gale-voice.", dir=d) as work:
        raw, c2 = os.path.join(work, "in.raw"), os.path.join(work, "out.c2")  # .c2: c2enc writes the header
        with open(raw, "wb") as f:
            f.write(pcm)
        run_coder("c2enc", [codec2_mode, raw, c2])
        with open(c2, "rb") as f:
            data = f.read()
        i = info(data)
        if i is None or i["codec2"] != codec2_mode or i["frames"] < 1:
            raise Failed("c2enc wrote no Codec2 frames")
        os.replace(c2, out_c2)
    return i


def decode(data, out_wav):
    """Codec2 payload bytes -> 8 kHz mono WAV at out_wav; returns info(). Trailing bytes
    short of a whole frame are dropped."""
    i = info(data)
    if i is None:
        raise Refused("not a Codec2 payload (no C0 DE C2 header of a known mode)")
    if i["frames"] < 1:
        raise Refused("a Codec2 header with no frames")
    h = parse_header(data)
    d = os.path.dirname(os.path.abspath(out_wav))
    with tempfile.TemporaryDirectory(prefix=".gale-voice.", dir=d) as work:
        c2, raw, tmp = (os.path.join(work, n) for n in ("in.c2", "out.raw", "out.wav"))
        with open(c2, "wb") as f:
            f.write(data[:HEADER_BYTES + i["frames"] * h["frame_bytes"]])
        run_coder("c2dec", [h["mode"], c2, raw])
        with open(raw, "rb") as f:
            pcm = f.read()
        if not pcm:
            raise Failed("c2dec wrote no samples")
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm if sys.byteorder == "little" else _swap16(pcm))
        os.replace(tmp, out_wav)
    return i


def gale_tx_path(given=None):
    """--gale-tx as given, else gale-tx on PATH, else ~/.local/bin/gale-tx, else the one
    beside this file."""
    if given:
        return given
    for p in (shutil.which("gale-tx"), os.path.expanduser("~/.local/bin/gale-tx")):
        if p and os.access(p, os.X_OK):
            return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "gale_tx.py")


def send(speech_wav, mode, payload, out, gale_tx=None, level_dbfs=None, service=None, codec2_mode=CODEC2_MODE):
    """Encode SPEECH.wav to payload (Codec2 file), then gale-tx writes the 110A WAV at out,
    at a level_dbfs peak when given (else gale-tx's default). service goes to gale-tx as
    --service: a send carries its own service (#18 section 2). Returns gale-tx's summary
    with "codec2" added. On failure neither file is left."""
    if mode not in MODES:
        raise Refused(f"mode {mode}: one of {' '.join(MODES)}")
    if codec2_mode == "700C" and mode != "1200S":
        raise Refused("the Codec2 700C bench profile uses 1200S")
    tx = gale_tx_path(gale_tx)
    if not os.access(tx, os.X_OK):
        raise Failed(f"gale-tx not found at {tx}")
    try:
        i = encode(speech_wav, payload, codec2_mode)
        cmd = [tx, "--waveform", "110a", "--mode", mode, "--in", payload, "--out", out]
        if level_dbfs is not None:
            cmd += ["--level-dbfs", f"{level_dbfs:g}"]
        if service is not None:
            cmd += ["--service", service]
        if tx.endswith(".py"):
            cmd = [sys.executable, "-I"] + cmd
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or ["(no output)"]
            raise (Refused if p.returncode == 2 else Failed)(tail[0])
        summary = json.loads(p.stdout.strip().splitlines()[-1])
    except BaseException:
        for f in (payload, out):
            try:
                os.remove(f)
            except OSError:
                pass
        raise
    summary["codec2"] = i
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gale-voice", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("encode")
    e.add_argument("speech")
    e.add_argument("out")
    e.add_argument("--codec2-mode", choices=ENCODE_MODES, default=CODEC2_MODE)
    m = sub.add_parser("encode-melpe")
    m.add_argument("speech")
    m.add_argument("out")
    m.add_argument("--rate", type=int, choices=(600, 1200, 2400), required=True)
    d = sub.add_parser("decode")
    d.add_argument("c2")
    d.add_argument("out")
    n = sub.add_parser("info")
    n.add_argument("c2")
    s = sub.add_parser("send")
    s.add_argument("--in", dest="inp", required=True, metavar="SPEECH.wav")
    s.add_argument("--mode", required=True, help=" ".join(MODES))
    s.add_argument("--payload", required=True, metavar="BASE.bin")
    s.add_argument("--out", required=True, metavar="BASE.wav")
    s.add_argument("--gale-tx")
    s.add_argument("--codec2-mode", choices=ENCODE_MODES, default=CODEC2_MODE)
    s.add_argument("--level-dbfs", type=float, help="peak level for gale-tx (default: gale-tx's own)")
    s.add_argument("--service", "--world", dest="service", metavar="S",
                   help="the item's service, for gale-tx's tag (--world: the same, for one release)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "encode":
            res = encode(a.speech, a.out, a.codec2_mode)
        elif a.cmd == "encode-melpe":
            res = encode_melpe(a.speech, a.out, a.rate)
        elif a.cmd in ("decode", "info"):
            try:
                with open(a.c2, "rb") as f:
                    data = f.read()
            except OSError as ex:
                raise Refused(f"cannot read {a.c2}: {ex.strerror}")
            res = decode(data, a.out) if a.cmd == "decode" else info(data)
            if res is None:
                raise Refused(f"{a.c2}: not a Codec2 file")
        else:
            res = send(a.inp, a.mode.upper(), a.payload, a.out, a.gale_tx, a.level_dbfs, a.service, a.codec2_mode)
    except Refused as ex:
        print(f"gale-voice: {ex}", file=sys.stderr)
        return 2
    except (Failed, OSError, ValueError, subprocess.TimeoutExpired) as ex:
        print(f"gale-voice: {ex}", file=sys.stderr)
        return 1
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
