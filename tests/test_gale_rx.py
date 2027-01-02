#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/gale_rx.py, the receive-only scheduler and recorder.

  python3 -I tests/test_gale_rx.py

No radio and no sound card are touched. The radio is FakeFT897, a pty pair that records every
byte written to it and answers 03 and E7 as the FT-897D Operating Manual p.65 gives them. The
recorder is a fake arecord that writes generated S16 audio and can fail on cue. scp and the
decoders are fakes too. /proc/asound, /dev/serial/by-id and /sys are fixture directories,
honoured only under gale-rx's --test-fakes. Every run of the tool goes through a runner with
a Python audit hook that refuses and records any open of /dev/tty*, /dev/snd/* or
/dev/serial/*, and every run asserts that list is empty.

The frequencies are made-up test values (the manual's own 14.23456 MHz example among them),
not anyone's channel. Fixtures live in a fresh directory under $TMPDIR.
"""
import argparse
import ast
import base64
import datetime
import hashlib
import json
import os
import pathlib
import random
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import types
import time
import tty
import unittest
import unittest.mock

# socketserver.shutdown() waits for the serve_forever poll even when the
# fixture is idle. Its default 0.5 s is paid each time a test replaces or
# closes a server, without exercising any receive or radio timing.
SERVER_POLL_S = 0.02

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOL = os.path.join(REPO, "tools", "gale_rx.py")
sys.path.insert(0, os.path.join(REPO, "tools"))

import gale_rx  # noqa: E402
from m4_measure import free_base  # noqa: E402
import radio_drivers  # noqa: E402
import sis  # noqa: E402
sys.path.insert(0, HERE)
from ft897_fake import band_change, band_stack_model, shifted  # noqa: E402
from station_fixture import CONFIG, example_tree  # noqa: E402
EXAMPLE = example_tree()

RADIO_FILES = os.path.join(REPO, "plans", "radios")
FT897D = radio_drivers.parse_radio_file(pathlib.Path(RADIO_FILES, "ft897d.json").read_bytes(), "ft897d.json")


def copy_radio_files(table_dir):
    """The radios' data files beside a test's radio table, as the installer puts them."""
    d = os.path.join(table_dir, gale_rx.RADIO_FILES)
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o755)
    for n in sorted(os.listdir(RADIO_FILES)):
        shutil.copyfile(os.path.join(RADIO_FILES, n), os.path.join(d, n))
        os.chmod(os.path.join(d, n), 0o644)


NET_HZ = 14_234_560  # OM p.65 example
NET2_HZ = 7_123_450
PARK_HZ = 5_432_100
BAD_08_HZ = 10_850_000  # packed BCD 01 08 50 00: carries byte 08
FREQS = (NET_HZ, NET2_HZ, PARK_HZ, BAD_08_HZ)
UTC = datetime.timezone.utc


def freq_patterns(hz):
    """Every way a frequency could be written: Hz, kHz, MHz, with and without trailing zeros."""
    out = {str(hz), f"{hz / 1000:g}", f"{hz / 1e6:g}", f"{hz / 1000:.3f}", f"{hz / 1e6:.6f}",
           f"{hz / 1e6:.5f}", f"{hz / 1e6:.4f}", f"{hz / 1000:.2f}", f"{hz / 1000:.1f}", str(hz // 10)}
    return {p for p in out if len(p.replace(".", "")) >= 4}


GUARD = r'''
import json, runpy, sys
LOG, TOOL = sys.argv[1], sys.argv[2]
BAD = ("/dev/tty", "/dev/snd", "/dev/serial", "/dev/scu17")
def hook(ev, args):
    if ev == "open" and args:
        p = args[0]
        if isinstance(p, bytes):
            p = p.decode("utf-8", "replace")
        if isinstance(p, str) and p.startswith(BAD):
            with open(LOG, "a") as f:
                f.write(json.dumps({"open": p}) + "\n")
            raise PermissionError("test guard: no real device may be opened: " + p)
sys.addaudithook(hook)
sys.argv = [TOOL] + sys.argv[3:]
sys.exit(runpy.run_path(TOOL, run_name="__main__") and 0)
'''

FAKE_ARECORD = r'''#!/usr/bin/env python3
import json, math, os, struct, sys, time
st = os.environ["FAKE_ARECORD_STATE"]
n = 0
if os.path.exists(st):
    n = int(open(st).read() or 0)
n += 1
open(st, "w").write(str(n))
with open(os.environ["FAKE_ARECORD_LOG"], "a") as f:
    f.write(json.dumps({"run": n, "argv": sys.argv[1:]}) + "\n")
plan = os.environ.get("FAKE_ARECORD_PLAN", "ok").split(",")
mode = plan[n - 1] if n <= len(plan) else plan[-1]
if mode == "busy":
    sys.stderr.write("arecord: main:830: audio open error: Device or resource busy\n")
    sys.exit(1)
ch = int(sys.argv[sys.argv.index("-c") + 1])
rate = 48000
block = rate // 10
t0 = time.monotonic()
k = 0
limit = float(mode[4:]) if mode.startswith("die@") else None
# FAKE_ARECORD_BURSTS="a-b,c-d": a 1800 Hz tone only in those seconds, quiet noise elsewhere.
# FAKE_ARECORD_OVERRUN_AT=S: report an overrun after S seconds of audio (default 0.5 s).
spans = [tuple(float(v) for v in p.split("-")) for p in os.environ.get("FAKE_ARECORD_BURSTS", "").split(",") if p]
over_at = round(float(os.environ.get("FAKE_ARECORD_OVERRUN_AT", "0.5")) * 10)
import random
rnd = random.Random(k)
def sample(n):
    t = n / rate
    if spans and not any(a <= t < b for a, b in spans):
        return int(rnd.gauss(0, 30))
    return int(3000 * math.sin(2 * math.pi * (1800 if spans else 1000) * t))
while True:
    frame = b"".join(struct.pack("<h", sample(k * block + i)) * ch for i in range(block))
    try:
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        sys.exit(0)
    k += 1
    if os.environ.get("FAKE_ARECORD_OVERRUN") and k == over_at:
        sys.stderr.write("overrun!!! (at least 12.345 ms long)\n")
        sys.stderr.flush()
    if limit is not None and k * 0.1 >= limit:
        sys.stderr.write("arecord: pcm_read:2221: read error: Input/output error\n")
        sys.exit(1)
    time.sleep(max(0, t0 + k * 0.1 - time.monotonic()))
'''

FAKE_SCP = r'''#!/usr/bin/env python3
import glob, os, shutil, sys
src_root = os.environ["FAKE_SCP_ROOT"]
args = [a for a in sys.argv[1:] if not a.startswith("-")]
args = [a for i, a in enumerate(args) if not (i > 0 and sys.argv[sys.argv.index(a) - 1] == "-o")]
src, dst = args[-2], args[-1]
host, _, path = src.partition(":")
if host != "gangleri":
    sys.exit(1)
files = glob.glob(os.path.join(src_root, path))
if not files:
    sys.exit(1)
for f in files:
    shutil.copy(f, dst)
'''

FAKE_M110A = r'''#!/usr/bin/env python3
import json, os, sys
path = sys.argv[-1]
secs = os.path.getsize(path) / 8 / 96000
with open(os.environ["FAKE_M110A_LOG"], "a") as f:
    f.write(json.dumps({"secs": secs, "argv": sys.argv[1:-1]}) + "\n")
lo, hi = (float(v) for v in os.environ["FAKE_M110A_WINDOW"].split(","))
if lo <= secs <= hi and os.environ.get("FAKE_110A_MSG"):  # "MODE,N": N bytes of a fixed pattern
    mode, n = os.environ["FAKE_110A_MSG"].split(",")
    data = (bytes(range(1, 256)) * 9)[:int(n)]
    print(f"msg=1 start_s=0.100 end_s=2.000 mode={mode} preamble_hits=3 acq_metric=9.1 success=1 bytes={len(data)} snr_db=12.5 eom=1")
    print("  hex=" + data.hex())
elif lo <= secs <= hi:  # like AUTO: decodes only when the preamble is within 0.2 s of the start
    print("msg=1 start_s=0.100 end_s=2.000 mode=600S preamble_hits=3 acq_metric=9.1 success=1 bytes=5 snr_db=12.5 eom=1")
    print('  text="HELLO"')
    print("  hex=48454c4c4f")
'''

FAKE_M110A_SLOW = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
t0 = time.time()
io = subprocess.run(["ionice", "-p", str(os.getpid())], capture_output=True, text=True).stdout.strip()
time.sleep(0.6)
with open(os.environ["FAKE_M110A_LOG"], "a") as f:
    f.write(json.dumps({"start": t0, "end": time.time(), "ppid": os.getppid(),
                        "nice": os.getpriority(os.PRIO_PROCESS, 0), "ionice": io}) + "\n")
'''

FAKE_M110A_CUT = r'''#!/usr/bin/env python3
# A message that decodes whole only from a copy of at least FAKE_CUT_NEED s. A shorter copy that
# starts on it gives FAKE_CUT_SHORT: "truncated" (success, no EOM, ends at the copy's edge) or
# "nosuccess" (the preamble, no success). A copy that does not start on it gives nothing.
import json, os, sys
import numpy as np
path = sys.argv[-1]
secs = os.path.getsize(path) / 8 / 96000
z = np.fromfile(path, dtype="<f4", count=2 * 28800)
with open(os.environ["FAKE_M110A_LOG"], "a") as f:
    f.write(json.dumps({"secs": secs, "argv": sys.argv[1:-1]}) + "\n")
if not len(z) or float(np.mean(z ** 2)) < 1e-4:
    sys.exit(0)
if secs >= float(os.environ["FAKE_CUT_NEED"]):
    print("msg=1 start_s=0.100 end_s=50.000 mode=600S success=1 bytes=5 snr_db=12.5 eom=1")
    print("  hex=48454c4c4f")
elif os.environ["FAKE_CUT_SHORT"] == "truncated":
    print(f"msg=1 start_s=0.100 end_s={secs - 0.2:.3f} mode=600S success=1 bytes=2 snr_db=12.5 eom=0")
    print("  hex=4845")
else:
    print(f"msg=1 start_s=0.100 end_s={secs - 0.2:.3f} mode=600S success=0 bytes=0 snr_db=2.0 eom=0")
'''

FAKE_M110A_UNIT = r'''#!/usr/bin/env python3
# Slow enough for gale-rx to be stopped and started again while it runs; records where it ran.
import json, os, subprocess, sys, time
t0 = time.time()
open(os.environ["FAKE_M110A_LOG"] + ".started", "a").close()  # the decode is past its lock
io = subprocess.run(["ionice", "-p", str(os.getpid())], capture_output=True, text=True).stdout.strip()
time.sleep(float(os.environ.get("FAKE_M110A_SLEEP", "0")))
with open(os.environ["FAKE_M110A_LOG"], "a") as f:
    cg = open("/proc/self/cgroup").read().strip()
    lim = {}
    for k in ("memory.max", "memory.high", "cpu.idle"):
        try:
            lim[k] = open("/sys/fs/cgroup" + cg.split(":", 2)[2] + "/" + k).read().strip()
        except OSError:
            lim[k] = None
    f.write(json.dumps({"start": t0, "end": time.time(), "nice": os.getpriority(os.PRIO_PROCESS, 0),
                        "ionice": io, "cgroup": cg, "limits": lim,
                        "oom": open("/proc/self/oom_score_adj").read().strip()}) + "\n")
'''

FAKE_SYSTEMD = r'''#!/usr/bin/env python3
# systemd-run or systemctl for the decode-unit fallbacks: logs each call; FAKE_SYSTEMD_<NAME> says
# what to do: "fail" exits 1; "error" exits 1 for show; "inactive" prints inactive.
import json, os, sys
name = os.path.basename(sys.argv[0])
with open(os.environ["FAKE_SYSTEMD_LOG"], "a") as f:
    f.write(json.dumps([name] + sys.argv[1:4]) + "\n")
mode = os.environ.get("FAKE_SYSTEMD_" + name.upper().replace("-", "_"), "")
if name == "systemctl" and "show" in sys.argv:
    if mode == "error":
        sys.exit(1)
    print("inactive")
    sys.exit(0)
sys.exit(1 if mode == "fail" else 0)
'''

FAKE_RC = r'''#!/usr/bin/env python3
# The output format of the modem's test/rx/reencode_check.py (72a898d), with chosen agreements, for
# the message FAKE_M110A decodes (FAKE_110A_MSG "MODE,N", else 5 B HELLO in 600S, no whole block). Where the
# bytes fill its whole blocks it prints the "last bits check" line (FAKE_RC_LAST: the verdict, else real).
import hashlib, json, os, sys, wave
cut = sys.argv[1]
w = wave.open(cut)
with open(os.environ["FAKE_RC_LOG"], "a") as f:
    f.write(json.dumps({"secs": w.getnframes() / w.getframerate(), "argv": sys.argv[2:]}) + "\n")
mode = os.environ.get("FAKE_RC", "ok")
m110a_mode, data = "600S", b"HELLO"
if os.environ.get("FAKE_110A_MSG"):
    m110a_mode, n = os.environ["FAKE_110A_MSG"].split(",")
    data = (bytes(range(1, 256)) * 9)[:int(n)]
sha = os.environ.get("FAKE_RC_SHA") or hashlib.sha256(data).hexdigest()[:12]
head = f"{cut}: {m110a_mode} start 0.100 s success=1 bytes={len(data)} sha256 {sha}"
if mode == "noblock":
    print(f"{head}: not checked (no whole block)")
    sys.exit(0)
print(f"{head}: data start 0.7000 s (probe coherence 0.91), grid steps none")
rows = {"ok": [(0.930, 0.905), (0.950, 0.990)], "wrong": [(0.930, 0.920), (0.930, 0.850)]}[mode]
for i, (pa, da) in enumerate(rows):
    v = "fit the signal" if da >= pa - 0.03 else "DO NOT FIT the signal (bit errors)"
    print(f"  block {i + 1}: probe agreement {pa:.3f}, data agreement {da:.3f}, random-bytes control 0.600 "
          f"(chance 0.500): the bytes {v}")
if len(data) == len(rows) * {"300L": 180, "300S": 22.5, "600S": 45}[m110a_mode]:
    print(f"  last bits check (block {len(rows)}): odds of another ending of the bytes 1e-8.7 (real at 1e-06 or "
          f"under); verdict {os.environ.get('FAKE_RC_LAST', 'real')}")
'''

FAKE_M110A_LEAD = r'''#!/usr/bin/env python3
# A 300L message without EOM whose length depends on where the copy starts, as m110a_rx's does:
# it ends a message without EOM where the signal drops, against a level it sets from the audio
# before the preamble. With 0.5 s or more of audio before the preamble the fade in the third block
# stays above it and 540 B (3 blocks) decode; with less, the message ends at the fade, 360 B.
# The preamble is where the copy's power first passes 0.005 (the key-up before it stays under).
import json, os, sys
import numpy as np
path = sys.argv[-1]
z = np.fromfile(path, dtype="<f4")[0::2]
secs = len(z) / 96000
with open(os.environ["FAKE_M110A_LOG"], "a") as f:
    f.write(json.dumps({"secs": secs, "argv": sys.argv[1:-1]}) + "\n")
# FAKE_M110A_NEED: the --offset (Hz) at which alone the messages decode, as for a station off the dial
need = os.environ.get("FAKE_M110A_NEED")
if need and sys.argv[sys.argv.index("--offset") + 1] != need:
    sys.exit(0)
H = 4800
p = np.array([np.mean(z[i:i + H] ** 2) for i in range(0, len(z) - H + 1, H)])
hot = list(np.flatnonzero(p > 0.005))
segs = []  # each message: a run of hot windows, a gap of over 1 s between messages
for i in hot:
    if segs and i - segs[-1][1] <= 20:
        segs[-1][1] = i
    else:
        segs.append([i, i])
for k, (a, b) in enumerate(segs):
    pre, last = a * 0.05, (b + 1) * 0.05
    n = int(os.environ.get("FAKE_M110A_BYTES", "540")) if pre >= 0.5 else 360
    data = bytes((j + 97 * k) % 255 + 1 for j in range(n))
    print(f"msg={k + 1} start_s={pre:.3f} end_s={min(secs, last + 0.5):.3f} mode=300L success=1 bytes={n} snr_db=12.5 eom=0")
    print("  hex=" + data.hex())
'''

FAKE_RC_RX = r'''#!/usr/bin/env python3
# The modem's test/rx/reencode_check.py in outline: decode the cut with the --rx it is given, then
# print each message's head, one block row per whole block and, where the bytes fill them and no tail block
# follows, the "last bits check" line (FAKE_RC_LAST: its verdict, else real; "omit" leaves the line out, as a
# check before 72a898d does). FAKE_RC_TRUNC keeps that many of
# the decoded bytes, FAKE_RC_FLIP flips the byte at that index, FAKE_RC_EXTEND adds bytes, and
# FAKE_RC_ROWS ("probe,data;...") gives the block rows, for message FAKE_RC_ROWS_MSG (default all).
# FAKE_RC_CRASH=K raises TypeError at message K (1-based) before printing it, as the real check
# does when no data start fits a whole block; FAKE_RC_GARBLE=K prints message K one row short.
import hashlib, json, os, re, subprocess, sys, wave
import numpy as np
cut = sys.argv[1]
a = dict(zip(sys.argv[2::2], sys.argv[3::2]))
w = wave.open(cut)
x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(float) / 32768
with open(os.environ["FAKE_RC_LOG"], "a") as f:
    f.write(json.dumps({"secs": w.getnframes() / w.getframerate(), "argv": sys.argv[2:]}) + "\n")
iq = os.path.join(a["--work"], "in.cf32")
z = np.repeat(x, 96000 // w.getframerate())
np.stack([z, np.zeros_like(z)], 1).astype("<f4").tofile(iq)
off = f"{10000 + float(a.get('--offset-hz', '0')):.1f}"
out = subprocess.run([a["--rx"], "--format", "cf32", "--rate", "96000", "--offset", off, "--dial", "0", iq],
                     capture_output=True, text=True).stdout
os.remove(iq)
BB = {"300L": 180, "600S": 45}


def last_bits(nb, pl, kv):
    word = os.environ.get("FAKE_RC_LAST", "real")
    if nb and len(pl) == nb * BB[kv["mode"]] and not os.environ.get("FAKE_RC_TAIL", "").isdigit() and word != "omit":
        print(f"  last bits check (block {nb}): odds of another ending of the bytes 1e-8.7 (real at 1e-06 or "
              f"under); verdict {word}")


for k, (head, hx) in enumerate(re.findall(r"^msg=\d+ (.*)\n  hex=(\S*)", out, re.M), 1):
    if os.environ.get("FAKE_RC_CRASH") == str(k):
        raise TypeError("cannot unpack non-iterable NoneType object")
    kv = dict(re.findall(r"(\w+)=(\S+)", head))
    pl = bytearray(bytes.fromhex(hx))
    if os.environ.get("FAKE_RC_TRUNC"):
        pl = pl[:int(os.environ["FAKE_RC_TRUNC"])]
    if os.environ.get("FAKE_RC_FLIP"):
        pl[int(os.environ["FAKE_RC_FLIP"])] ^= 1
    pl += b"\x55" * int(os.environ.get("FAKE_RC_EXTEND", "0"))
    print(f"{cut}: {kv['mode']} start {kv['start_s']} s success={kv['success']} bytes={len(pl)} "
          f"sha256 {hashlib.sha256(bytes(pl)).hexdigest()[:12]}: data start 5.0000 s (probe coherence 0.91), grid steps none")
    rows = [tuple(map(float, r.split(","))) for r in os.environ.get("FAKE_RC_ROWS", "").split(";") if r]
    if os.environ.get("FAKE_RC_ROWS_MSG", str(k)) != str(k):
        rows = []
    nb = len(pl) // BB[kv["mode"]] - (os.environ.get("FAKE_RC_GARBLE") == str(k))
    for i in range(nb):
        pa, da = rows[i] if i < len(rows) else (0.968, 0.982)
        print(f"  block {i + 1}: probe agreement {pa:.3f}, data agreement {da:.3f}, random-bytes control 0.600 "
              f"(chance 0.500): the bytes fit the signal")
        window(i + 1, k)
    tail(nb, k)
    last_bits(nb, pl, kv)
'''

# The window check of the modem's fix/reencode-check-fade, in the format it prints: after each block
# line, window rows and a "block N window check" verdict (FAKE_RC_WINDOW: ";"-separated verdicts per
# block, whole blocks then tail blocks, "real" where not given, for message FAKE_RC_ROWS_MSG (default
# all); FAKE_RC_WINDOW_SKIP: a block number
# whose verdict line is left out); with eom=1 (FAKE_RC_TAIL=N) N tail blocks after the whole blocks,
# under one whole block after a "tail check" line; FAKE_RC_TAIL=none prints "tail not checked";
# FAKE_RC_TAIL_ROW ("probe,data") the agreements every tail block prints.
FAKE_RC_WINDOWED = FAKE_RC_RX.replace('''BB = {"300L": 180, "600S": 45}''', '''BB = {"300L": 180, "600S": 45}
VERDICTS = [v for v in os.environ.get("FAKE_RC_WINDOW", "").split(";")]


def window(n, k):
    if os.environ.get("FAKE_RC_WINDOW_SKIP") == str(n):
        return
    mine = os.environ.get("FAKE_RC_ROWS_MSG", str(k)) == str(k)
    v = VERDICTS[n - 1] if mine and n <= len(VERDICTS) and VERDICTS[n - 1] else "real"
    print(f"    block {n} window 1 frames 1-8: probes 0.975 (156/160 right), data 0.981 (157/160 agree), "
          f"far off 0 probes, {0 if v == 'real' else 9} data")
    print(f"  block {n} window check: far off (over 15 noise powers) 0/1840 probes, {0 if v == 'real' else 9}/1840 "
          f"data, expected for right bytes 0.00, p {1 if v == 'real' else 1e-9:.2g} (not real under 1e-06); verdict {v}")


def tail(nb, k):
    t = os.environ.get("FAKE_RC_TAIL")
    if not t:
        return
    if t == "none":
        print("  tail not checked (the signal ends before the last block does)")
        return
    if nb == 0:
        print(f"  tail check (eom=1, {t} block{'s' if t != '1' else ''}): data start 5.0000 s (probe coherence 0.91), "
              "grid steps none")
    for i in range(nb + 1, nb + 1 + int(t)):
        tp, td = os.environ.get("FAKE_RC_TAIL_ROW", "0.970,0.985").split(",")
        print(f"  tail block {i} (data end, EOM, flush, zero padding): probe agreement {tp}, data agreement {td}, "
              f"random-bytes control 0.600 (chance 0.500): the bytes fit the signal")
        window(i, k)


def suffix(pl, kv):
    if not len(pl) // BB[kv["mode"]] and os.environ.get("FAKE_RC_TAIL"):
        return ": not checked (no whole block)"
    return ": data start 5.0000 s (probe coherence 0.91), grid steps none"''').replace(
    ''': data start 5.0000 s (probe coherence 0.91), grid steps none")''', '''" + suffix(pl, kv))''')
FAKE_RC_RX = FAKE_RC_RX.replace("        window(i + 1, k)\n    tail(nb, k)\n", "")

FAKE_ALE = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_ALE_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:-1]) + "\n")
print('{"t":1.000,"sample":8000,"type":"TO","chars":"ABC","word":"000000","offset_hz":0,"fec":0,"votes":3,"sinad":10.0,"uncorrectable":false}')
'''

FAKE_M110D = r'''#!/usr/bin/env python3
import sys
sys.stdin.buffer.read()
print("message=1")
print("acquired=1")
print("wid=3")
print("interleaver=short")
print("stream_start_s=10.0")
print("bytes=5")
print("wid_checksum=ok")
print("dcd=1")
print("payload=decoded")
print("eom=1")
print("text=WORLD")
print("stream_end_s=12.0")
print()
'''


# appc_rx as gale-rx runs it: appc_rx --out-dir DIR WAV. Prints nothing unless FAKE_APPC is set.
# FAKE_APPC=two: one clean burst (EOM, payload APPC-CLEAN-PAYLOAD) and one that is not clean (a
# best-effort payload, JUNK-NOT-CLEAN). FAKE_APPC=outside: a clean burst whose payload_file names a
# file outside --out-dir. FAKE_APPC=garbage: a line that is not JSON, then exit 2.
# FAKE_APPC=at: a burst at each of FAKE_APPC_AT's recording times ("T", "T:dirty", or "T:dirty0"
# for not clean only in the piece at 0 s; comma separated) that falls inside this WAV, which starts
# at the N of a piece's .appc-N.wav name (else 0); a piece after the first reports it
# FAKE_APPC_JITTER s later, and misses one starting under 0.1 s into it (no lead-in to acquire on). FAKE_APPC=nowrite: a clean burst whose payload appc_rx could not write
# (payload_file ""). FAKE_APPC=empty: a clean burst with a 0-byte payload. FAKE_APPC=badline: a
# line that is not JSON, then a clean burst, exit 0. FAKE_APPC=cap: a summary that says appc_rx
# reached its burst cap.
# FAKE_APPC=sleep: no output for 30 s. FAKE_APPC_FAIL=kill or exit2: after its lines, killed by
# SIGKILL or exit 2, in every run or only the piece starting at FAKE_APPC_FAIL_AT s.
FAKE_APPC = r"""#!/usr/bin/env python3
import json, os, re, signal, sys, time
a = sys.argv[1:]
out = a[a.index("--out-dir") + 1]
wav = a[-1]
assert os.path.isdir(out) and os.path.isfile(wav)
mode = os.environ.get("FAKE_APPC", "")
m = re.search(r"\.appc-(\d+)\.wav$", wav)
off = int(m.group(1)) if m else 0
dur = (os.path.getsize(wav) - 44) / 16000.0
def burst(i, clean, data, where=None, start=None):
    p = where if where is not None else os.path.join(out, f"x_b{i:03d}_3200L.bin")
    if p:
        with open(p, "wb") as f:
            f.write(data)
    t = 7.3 + i if start is None else start
    print(json.dumps({"type": "burst", "index": i, "waveform": "110B-AppC", "mode": "3200L", "start_s": t,
                      "end_s": t + 4.4, "freq_offset_hz": -1.9, "detect_metric": 0.9, "frames": 36,
                      "probe_sign_errors": 0, "block_snr_db": [24.0 if clean else 6.0],
                      "block_raw_ber": [0.0 if clean else 0.08], "block_soft_ber": [0.0 if clean else 0.02],
                      "bytes": len(data), "eom": clean, "end_reason": "eom" if clean else "signal_lost",
                      "variant": 0, "variant_name": "scram=fibo-right,punct=111001,T1-first", "clean": clean,
                      "slips": 0 if clean else 2, "block_erased": [False] if clean else [True],
                      "variant_settled": clean,
                      "payload_file": p}))
n = 0
if mode == "two":
    burst(0, True, b"APPC-CLEAN-PAYLOAD")
    burst(1, False, b"JUNK-NOT-CLEAN")
elif mode == "outside":
    burst(0, True, b"OUTSIDE-PAYLOAD", where=os.path.join(os.path.dirname(out), "elsewhere.bin"))
elif mode == "pieces":  # in every piece: a clean burst at 1 s, one that is not clean at 6 s
    burst(0, True, b"PIECE-PAYLOAD", start=1.0)
    burst(1, False, b"JUNK", start=6.0)
elif mode == "at":
    jitter = float(os.environ.get("FAKE_APPC_JITTER", "0"))
    for i, spec in enumerate(os.environ["FAKE_APPC_AT"].split(",")):
        t, _, how = spec.partition(":")
        t = float(t)
        if off <= t < off + dur and not (off > 0 and t - off < 0.1):  # no lead-in: not acquired
            clean = how == "" or (how == "dirty0" and off > 0)
            burst(i, clean, b"AT-PAYLOAD-%d" % i, start=t - off + (jitter if off > 0 else 0.0))
elif mode == "nowrite":
    burst(0, True, b"NEVER-WRITTEN", where="")
elif mode == "empty":
    burst(0, True, b"")
elif mode == "badline":
    print("not json")
    burst(0, True, b"AFTER-BAD-LINE")
elif mode == "cap":
    burst(0, True, b"CAPPED-PAYLOAD")
    n = 1000
elif mode == "sleep":
    time.sleep(30)
elif mode == "garbage":
    print("not json")
    sys.exit(2)
print(json.dumps({"type": "summary", "bursts": n or (2 if mode == "two" else 0)}))
fail, at = os.environ.get("FAKE_APPC_FAIL"), os.environ.get("FAKE_APPC_FAIL_AT")
if fail and (at is None or int(at) == off):
    sys.stdout.flush()
    if fail == "kill":
        os.kill(os.getpid(), signal.SIGKILL)
    sys.exit(2)
"""


class FakeFT897:
    """The FT-897D's CAT side on a pty: every byte received is kept in .wire."""

    def __init__(self, freq=PARK_HZ, mode=0x01, mute=False, fault=None, ack=True, ack_delay=0.02, mode_flag=0,
                 dig_shift=0, band_stack=None, eeprom=None, eeprom_stuck=False):
        """The reply shape seen on munin's live start: each set command (01, 07) is answered with one
        00 byte, ack_delay after it arrives, and frames are handled in order, so a reply always
        follows the acknowledgements before it. mode_flag is ORed into the 03 reply's mode byte.
        fault: None; "wrong-readback" (03 after a set answers another frequency);
        "mute-after-park" (answers the first 03 only, then nothing at all);
        "wrong-mode-readback" (03 after a set-mode answers USB, whatever was set).
        dig_shift: how far a mode change into or out of DIG moves the frequency it reports, as
        munin's FT-897D did with menu 038 not at USER-U (ft897_fake.shifted).
        band_stack: None, no band stack; {Hz: mode byte}, a set frequency onto another band loads
        that band's stored mode (ft897_fake.band_change).
        eeprom: None, the radio answers no Read EEPROM (BB); a dict {address: byte} over an all-zero 8 KB image,
        BB answers the pair and BC (the EEPROM write) stores its two bytes; eeprom_stuck: BC is taken from the
        wire and stores nothing (a radio that does not take the write)."""
        self.dig_shift = dig_shift
        self.eeprom = None
        if eeprom is not None:
            self.eeprom = bytearray(0x2000)
            for a, v in eeprom.items():
                self.eeprom[a] = v
        self.eeprom_stuck = eeprom_stuck
        self.eeprom_silent = False  # BB is not answered (a read that fails)
        self.stack = band_stack_model(band_stack)
        self.ack, self.ack_delay, self.mode_flag = ack, ack_delay, mode_flag
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.freq, self.mode, self.mute, self.fault = freq, mode, mute, fault
        self.times = []  # time.monotonic() at each frame
        self.wire = bytearray()
        self.frames = []
        self._buf = b""
        self._stop = False
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while not self._stop:
            try:
                r, _, _ = select.select([self.master], [], [], 0.05)
                if not r:
                    continue
                b = os.read(self.master, 256)
            except OSError:
                time.sleep(0.05)
                continue
            self.wire += b
            self._buf += b
            while len(self._buf) >= 5:
                f, self._buf = self._buf[:5], self._buf[5:]
                self.frames.append(f)
                self.times.append(time.monotonic())
                self._handle(f)

    def _handle(self, f):
        op = f[4]
        if op == 0x01:
            hz = gale_rx.bcd_freq(f[:4])
            self.mode = band_change(self.freq, hz, self.mode, self.stack)
            self.freq = hz
        elif op == 0x07:
            self.freq = shifted(self.freq, self.mode, f[0], self.dig_shift)
            self.mode = f[0]
        if op in (0x01, 0x07) and self.ack and not self.mute:
            time.sleep(self.ack_delay)
            os.write(self.master, b"\x00")
        elif op == 0x03 and not self.mute:
            hz = self.freq
            if self.fault == "wrong-readback" and 0x01 in self.ops():
                hz += 1000
            mode = 0x01 if self.fault == "wrong-mode-readback" and 0x07 in self.ops() else self.mode
            os.write(self.master, gale_rx.freq_bcd(hz) + bytes([mode | self.mode_flag]))
            if self.fault == "mute-after-park":
                self.mute = True
        elif op == 0xF7 and not self.mute:
            os.write(self.master, bytes([0x80]))  # no simulated TX proof
        elif op == 0xE7 and not self.mute:
            os.write(self.master, bytes([0x05]))
        elif op == 0xBB and self.eeprom is not None and not self.mute and not self.eeprom_silent:
            a = f[0] << 8 | f[1]
            os.write(self.master, bytes(self.eeprom[a:a + 2]))
        elif op == 0xBC and self.eeprom is not None and not self.eeprom_stuck:
            a = f[0] << 8 | f[1]
            self.eeprom[a], self.eeprom[a + 1] = f[2], f[3]

    def ops(self):
        return [f[4] for f in self.frames]

    def set_modes(self):
        """Every mode byte a set-mode frame (07) carried: gale-rx sets DIG (0A) only."""
        return {f[0] for f in self.frames if f[4] == 0x07}

    def close(self):
        self._stop = True
        self.t.join(1)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


def schedule_text():
    # Sunday 23:01 scanning until Monday 00:01, then a net. Wednesday a net with an override.
    return ("# DAY HHMM(Zulu) PLAN MODE -- test fixture\n"
            "SUN 2301 local/net_plans/pscan.plan scan  # A/B + FREE\n"
            "MON 0001 local/net_plans/pnet.plan net  # A/B + N1\n"
            "MON 0201 local/net_plans/pscan.plan scan  # A/B + FREE\n"
            "WED 1601 local/net_plans/pnet2.plan net  # A/B + N9/N2\n"
            "WED 1701 local/net_plans/pscan.plan scan  # A/B + FREE\n"
            "FRI 2001 local/net_plans/pnet3.plan net  # A/B + NX\n"
            "FRI 2101 local/net_plans/pscan.plan scan  # A/B + FREE\n")


PLANS = {
    "pscan.plan": "# scan plan\nrate 8000000\nbw_khz 7000\ndwell 30\nwindow 7000000 7100000 7200000\n",
    "pnet.plan": f"# net plan\nrate 8000000\nrecord {NET2_HZ}:A {NET2_HZ + 1000}:B {NET_HZ}:N1\nwindow 1 2\n",
    "pnet2.plan": f"rate 8000000\nrecord {NET2_HZ}:A {BAD_08_HZ}:N2\nwindow 1 2\n",
    "pnet3.plan": f"rate 8000000\nrecord {NET_HZ}:A {NET2_HZ}:B\nwindow 1 2\n",
}


def write(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def t(iso):
    return datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


SVC_A, SVC_B = "svc-a", "svc-b"  # made-up services, as the tables name them; no code names a service
BASE_ROWS = (("A", NET2_HZ, SVC_A), ("B", NET2_HZ + 1000, SVC_A), ("N1", NET_HZ, SVC_A), ("N2", BAD_08_HZ, SVC_A),
             ("P1", PARK_HZ, SVC_A))
# Priorities (docs/station-controller.md, "Priority"): svc-a's schedule slot below its sends; svc-b's
# slot above svc-a's operator send.
SERVICES = {SVC_A: {"radio": 30, "operator": 70, "automatic": 40},
            SVC_B: {"radio": 80, "operator": 50, "automatic": 20}}


def plan_rows(rows, mode="USB", ports=(1, 1)):
    """The core's channel plan: name|hz|mode|use|source|ant_rx|ant_tx|service|label."""
    return "PNA CHANNEL PLAN 1\n" + "".join(
        f"{n}|{hz}|{mode}|net|test|{ports[0]}|{ports[1]}|{svc}|\n" for n, hz, svc in rows)


def service_table(name, listen_only=False, **priority):
    """A service table from the loader's fixture (tests/fixtures/services/test-svc.json), with no
    band rule, no station ID, keying without a call unless listen_only, and the given priorities.
    It names a schedule source, as a station with a receive schedule does (a table whose
    schedule_source is null is a station with none: Controller.test_a_station_with_no_schedule_*)."""
    t = json.loads(pathlib.Path(REPO, "tests", "fixtures", "services", "test-svc.json").read_text())
    t["receive"]["schedule_source"] = "test-schedule"
    t["service"] = t["display_name"] = name
    t["radio"].update(bands_hz=None, data_segments_hz=None, auto_segments_hz=None)
    t["keying"]["station_id"] = None
    t["keying"]["listen_only_without_call"] = listen_only
    t["priority"] = priority
    return t


class FakeKeyer:
    """gale-key's socket for one test. {"cmd":"status"} -> {"ok":true,"service":"gale-key",
    "keyed":KEYED}; silent: accepts and never answers. As the PTT gate under the controller
    (docs/station-controller.md, step 6): prepare answers a token; key asks the controller's radio
    (control-socket, when radio_sock is set), "keys" for key_s, writes the burst's result file as
    gale-key does, and answers when the key is over; grant and revoke answer ok. Requests are kept;
    radio_answers holds what the controller's radio request said just before "PTT"."""

    def __init__(self, path, keyed=False, silent=False, key_s=0.5, radio_sock=None):
        import socketserver
        self.path, self.keyed, self.silent, self.requests = path, keyed, silent, []
        self.key_s, self.radio_sock, self.radio_answers = key_s, radio_sock, []
        self.activity = []  # cpu_activity's tx block while each key was on
        self.silent_key = False  # a key order taken and given no usable answer
        self.refuse = None
        self.refuse_prepare = None  # a step's prepare refused with this reason (the steps on the screen)
        self.key_end = []  # time.monotonic() as each key ends, before the answer
        self.play_start = []  # time.time() as each WAV begins
        self.grants = set()  # (service, mode), as gale-key keeps them
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                outer.requests.append(line)
                if outer.silent:
                    time.sleep(3)
                    return
                try:
                    req = json.loads(line)
                except ValueError:
                    req = {}
                self.wfile.write(json.dumps(outer.answer(req)).encode() + b"\n")

        self.srv = socketserver.ThreadingUnixStreamServer(path, H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, args=(SERVER_POLL_S,), daemon=True).start()

    def orders(self, cmd):
        out = []
        for ln in self.requests:
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("cmd") == cmd:
                out.append(r)
        return out

    def answer(self, req):
        cmd = req.get("cmd")
        kind = req.get("kind") or ""
        if cmd == "prepare" and (kind in ("bench", "first") or kind.startswith("step:")):
            if self.refuse_prepare:
                return {"ok": False, "exit": 3, "reason": self.refuse_prepare}
            if kind.startswith("step:"):
                step = kind.split(":", 1)[1]
                return {"ok": True, "exit": 0, "token": "T-" + step, "expires_s": 120,
                        "confirm": {"kind": "step", "step": step, "question": "Q " + step,
                                    "phrase": {"dummy_load": "DUMMY LOAD", "dummy_load_clear": "CLEAR",
                                               "ptt_line": "IT KEYED", "ptt_line_clear": "CLEAR"}[step]}}
            return {"ok": True, "exit": 0, "token": "T-" + kind, "expires_s": 120,
                    "confirm": {"kind": kind, "service": req.get("service"), "channel": req.get("channel"),
                                "control": "local", "id": False, "ptt": "rts", "question": "Q " + kind,
                                "phrase": "y" if kind == "bench" else "ON AIR", "tone_hz": req.get("tone"),
                                "tone_s": req.get("tone_s")}}
        if cmd == "step":
            return {"ok": True, "exit": 0, "step": req.get("step"), "marker": {"name": "X", "written": "now"}}
        if cmd == "steps":
            return {"ok": True, "exit": 0, "ptt": "rts", "next": "bench"}
        if cmd == "prepare":
            return {"ok": True, "exit": 0, "token": "T-1", "expires_s": 120,
                    "confirm": {"kind": req.get("kind"), "service": req.get("service"), "channel": req.get("channel")}}
        if cmd == "key" and self.refuse:  # refused before keying, with no result file written
            return {"ok": False, "exit": 2, "reason": self.refuse, "keyed": False}
        if cmd == "key":
            if self.radio_sock:
                self.radio_answers.append(ask_unix(self.radio_sock, {"cmd": "radio"}))
            if self.radio_sock:
                self.activity.append(ask_unix(self.radio_sock, {"cmd": "cpu_activity"}).get("tx"))
            if self.silent_key:
                return None
            self.keyed = True
            played = time.time()
            self.play_start.append(played)
            time.sleep(self.key_s)
            self.keyed = False
            self.key_end.append(time.monotonic())
            wav = req.get("wav")
            if wav is None:  # a step's tone: no burst, no result file
                return {"ok": True, "exit": 0, "keyed": True, "kind": req.get("kind"), "unkey": "sent"}
            try:  # the test may have ended and removed its outbox mid-key
                with open(wav[:-4] + ".key.json", "w") as f:
                    f.write(json.dumps({"version": 1, "burst": os.path.basename(wav), "result": "keyed", "why": ""})
                            + "\n")
            except OSError:
                pass
            return {"ok": True, "exit": 0, "keyed": True, "played_end": round(played + self.key_s, 3), "start_up_s": 0.0123}
        if cmd == "grant":
            self.grants.add((req.get("service"), req.get("mode")))
            return {"ok": True, "exit": 0, "mode": req.get("mode"), "service": req.get("service")}
        if cmd == "revoke":
            self.grants = {(s, m) for s, m in self.grants if not ((req.get("mode") in ("all", m))
                                                                 and req.get("service") in (None, s))}
            return {"ok": True, "exit": 0, "grants": [{"service": s, "mode": m} for s, m in sorted(self.grants)]}
        return {"ok": True, "service": "gale-key", "keyed": self.keyed,
                "grants": [{"service": s, "mode": m} for s, m in sorted(self.grants)]}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def ask_unix(path, obj, timeout=5.0):
    import socket as so
    with so.socket(so.AF_UNIX, so.SOCK_STREAM) as c:
        c.settimeout(timeout)
        c.connect(path)
        c.sendall(json.dumps(obj).encode() + b"\n")
        return json.loads(c.makefile().readline())


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gale-rx-test-")
        self.priv = os.path.join(self.d, "private")
        os.makedirs(self.priv, mode=0o700)
        self.remote = os.path.join(self.d, "gangleri")
        write(os.path.join(self.remote, "greybeard-ale/local/net_schedule.txt"), schedule_text())
        for n, txt in PLANS.items():
            write(os.path.join(self.remote, "greybeard-ale/local/net_plans", n), txt)
        bins = os.path.join(self.d, "bin")
        os.makedirs(bins)
        self.fakes = {}
        for name, src in (("arecord", FAKE_ARECORD), ("scp", FAKE_SCP), ("m110a_rx", FAKE_M110A),
                          ("ale-rx", FAKE_ALE), ("m110d_rx", FAKE_M110D), ("reencode_check.py", FAKE_RC),
                          ("appc_rx", FAKE_APPC),
                          ("modem_tx_wav", "#!/bin/sh\nexit 1\n")):
            p = os.path.join(bins, name)
            write(p, src, 0o755)
            self.fakes[name] = p
        asound = os.path.join(self.d, "asound")
        write(os.path.join(asound, "CODEC", "id"), "CODEC\n", 0o644)
        # gale-key's host file and the channel table, the core's channel plan (tools/radio_mode.py):
        # each test plan's labels as USB channels of service SVC_A, and the park dial as its channel
        # P1 (made-up test values). The service tables and the radio table, as the controller reads
        # them (docs/station-controller.md).
        self.core_plan = os.path.join(self.d, "core", "TEST.channels")
        write(self.core_plan, plan_rows(BASE_ROWS))
        self.outbox = os.path.join(self.d, "outbox")
        os.makedirs(self.outbox)
        self.host_conf = os.path.join(self.d, "etc", "gale-key.conf")
        write(self.host_conf, f"channel-plan = {self.core_plan}\noutbox = {self.outbox}\n"
                              f"station-dir = {self.d}/station\n", 0o644)
        self.services = os.path.join(self.d, "services")
        os.makedirs(self.services)
        os.chmod(self.services, 0o755)
        for name, kw in SERVICES.items():
            write(os.path.join(self.services, name + ".json"), json.dumps(service_table(name, **kw)), 0o644)
        self.radio_table = os.path.join(self.d, "radios.json")
        write(self.radio_table, pathlib.Path(EXAMPLE, "plans", "radios.json").read_text(), 0o644)
        copy_radio_files(self.d)
        self.guard = os.path.join(self.d, "guard.py")
        write(self.guard, GUARD, 0o644)
        self.guard_log = os.path.join(self.d, "guard.jsonl")
        self.env = dict(os.environ, GALE_RX_ASOUND=asound, GALE_RX_ARECORD=self.fakes["arecord"],
                        GALE_RX_SCP=self.fakes["scp"], FAKE_SCP_ROOT=self.remote,
                        GALE_RX_BYID=os.path.join(self.d, "by-id") + "/", GALE_RX_SYSFS=os.path.join(self.d, "sys"),
                        FAKE_ARECORD_STATE=os.path.join(self.d, "arecord.state"),
                        FAKE_ARECORD_LOG=os.path.join(self.d, "arecord.jsonl"),
                        FAKE_M110A_LOG=os.path.join(self.d, "m110a.jsonl"),
                        FAKE_ALE_LOG=os.path.join(self.d, "ale.jsonl"),
                        FAKE_RC_LOG=os.path.join(self.d, "rc.jsonl"),
                        GALE_RX_WORK=os.path.join(self.d, "work"), TMPDIR=self.d,
                        GALE_RX_TEST_APPC_MIN_STEP_S="1")  # 20 s recordings cut into pieces
        self.env.pop("GALE_RX_TEST_CLOCK", None)
        self.radio = None
        self.keyer_sock = os.path.join(self.d, "gk.sock")
        self.keyer = FakeKeyer(self.keyer_sock)

    def tearDown(self):
        self.keyer.close()
        if self.radio:
            self.radio.close()
        gale_rx.FAKES = False
        shutil.rmtree(self.d, ignore_errors=True)

    def conf(self, **kw):
        c = {"cat-baud": "4800", "scu17-serial": "TEST", "audio-card": "CODEC", "decode": "no", "health-every-s": "1",
             "rx-status-every-s": "1", "disk-check-s": "1",
             "cat-retry-s": "1", "frontend-set": "no", "min-free-gb": "0", "schedule-refresh-h": "1000",
             "bin-dir": os.path.dirname(self.fakes["m110a_rx"]),
             "decode-unit": "none",  # the decode unit is tested on its own (Recorder.test_decode_unit_*)
             "mover-unit": "no",  # and the mover unit on its own (MoverHold.test_*mover_unit*)
             # The data store is a scratch folder, unusable unless GALE_RX_TEST_STORE_USABLE=1; the
             # terminal is fixed, so no test depends on this host's name.
             "store": os.path.join(self.d, "store"), "terminal": "testterm", "host-conf": self.host_conf,
             "gale-key-socket": self.keyer_sock, "services-dir": self.services, "radio-table": self.radio_table,
             # No test reaches a tuner daemon of this host's: a socket that is not there, unless set.
             "tuner-socket": os.path.join(self.d, "no-tuner.sock")}
        if self.radio:
            c["cat-port"] = self.radio.path
        c.update(kw)
        write(os.path.join(self.priv, "gale-rx.conf"), "".join(f"{k} = {v}\n" for k, v in c.items()))

    def run_tool(self, *args, timeout=60, env=None):
        p = subprocess.run([sys.executable, "-I", self.guard, self.guard_log, TOOL, "--private", self.priv,
                            "--test-fakes", *args], capture_output=True, text=True, timeout=timeout,
                           env=env or self.env)
        self.assertEqual(self.bad_opens(), [])
        return p

    def start_tool(self, *args, env=None):
        return subprocess.Popen([sys.executable, "-I", self.guard, self.guard_log, TOOL, "--private", self.priv,
                                 "--test-fakes", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=env or self.env)

    def bad_opens(self):
        if not os.path.exists(self.guard_log):
            return []
        with open(self.guard_log) as f:
            return [json.loads(x) for x in f if x.strip()]

    def private_files(self):
        out = []
        for root, _, files in os.walk(self.priv):
            out += [os.path.join(root, f) for f in files]
        return out

    def log_events(self):
        p = os.path.join(self.priv, "gale-rx.log")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def sidecars(self):
        out = []
        for p in sorted(self.private_files()):
            if p.endswith(".json") and "/rec/" in p and not p.endswith(".results.json"):
                with open(p) as f:
                    out.append((p, json.load(f)))
        return out

    def assert_no_frequency(self, texts_and_names):
        for label, text in texts_and_names:
            # UTC timestamps can contain the same digits as a decimal MHz value.
            text = re.sub(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\b", "<timestamp>", text)
            for hz in FREQS:
                for pat in freq_patterns(hz):
                    self.assertNotIn(pat, text, f"a test frequency appears in {label}")


class AmateurIdentity(unittest.TestCase):
    def test_station_address_need_not_be_a_call(self):
        import ale_ctl
        with open(os.path.join(HERE, "fixtures", "services", "amateur.json")) as f:
            table = json.load(f)
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root, table["keying"]["identity_file"])
            path.parent.mkdir()
            for text, want in (("n0call@", None), ("beacon", "BEACON"), ("K9ZZ12", "K9ZZ12")):
                path.write_text(text)
                self.assertEqual(gale_rx.identity_refusal(table, root) is None, want is not None, text)
                self.assertEqual(ale_ctl.address_of(table, root)[0], want, text)


class FrequencyGuard(unittest.TestCase):
    def test_timestamp_digits_do_not_count_as_a_leaked_frequency(self):
        seconds = BAD_08_HZ / 1e6
        log = json.dumps({"t": f"2000-01-01T00:00:{seconds:06.3f}Z", "event": "channel-reload"})
        Base.assert_no_frequency(self, [("log", log)])
        with self.assertRaisesRegex(AssertionError, "a test frequency appears"):
            Base.assert_no_frequency(self, [("log", log + f" dial={seconds:g}")])


# ---- 1. the opcode allow-list, and 08 by every route ---------------------------------------------

class RecordingPort:
    """A port stub that answers like the radio: 00 after 01 and 07, five bytes after 03, one after E7."""

    def __init__(self):
        self.written = bytearray()
        self.pending = bytearray()
        self.timeout = None

    def write(self, b):
        self.written += b
        op = b[4]
        self.pending += {0x01: b"\x00", 0x07: b"\x00", 0x03: gale_rx.freq_bcd(NET_HZ) + b"\x01",
                         0xE7: b"\x05"}.get(op, b"")
        return len(b)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.pending.clear()

    def read(self, n):
        r, self.pending = bytes(self.pending[:n]), self.pending[n:]
        return r

    def close(self):
        pass


def bare_cat():
    """The FT-897D's driver (its data file) on RecordingPort: the identity check and open are
    skipped, the write path is the real one."""
    port = RecordingPort()
    c = radio_drivers.open_driver(FT897D, port=port)
    c._idle_until = 0.0
    return c, port


class AllowList(unittest.TestCase):
    def test_allowed_frames(self):
        self.assertEqual(gale_rx.frame_set_freq(NET_HZ), bytes.fromhex("0142345601"))  # OM p.65 example
        self.assertEqual(gale_rx.frame_set_mode("DIG"), bytes.fromhex("0A00000007"))  # DIG: P1 0A (p.65)
        for f in (gale_rx.frame_set_freq(NET_HZ), gale_rx.frame_set_mode("DIG"), gale_rx.FRAME_READ_FREQ_MODE,
                  gale_rx.FRAME_READ_RX_STATUS):
            self.assertEqual(gale_rx.check_frame(f), f)

    def test_every_other_opcode_refused(self):
        for op in range(256):
            f = bytes([0, 0, 0, 0, op])
            if op in (0x03, 0xE7):
                gale_rx.check_frame(f)
                continue
            if op in (0x01, 0x07):
                continue  # need parameters; covered below
            with self.assertRaises(gale_rx.Refused, msg=f"opcode {op:02X}"):
                gale_rx.check_frame(f)

    def test_ptt_on_refused_in_every_position_and_with_any_params(self):
        for op in (0x08, 0x01, 0x07, 0x03, 0xE7):
            for pos in range(5):
                f = bytearray([0, 0, 0, 0, op])
                f[pos] = 0x08
                with self.assertRaises(gale_rx.Refused):
                    gale_rx.check_frame(bytes(f))
        for params in (b"\x00\x00\x00\x00", b"\x01\x42\x34\x56", b"\xff\xff\xff\xff"):
            with self.assertRaises(gale_rx.Refused):
                gale_rx.check_frame(params + b"\x08")

    def test_dig_only_never_ssb(self):
        """gale-rx sets DIG (0A) and nothing else: never USB or LSB, which gale-key refuses to key in."""
        self.assertEqual(gale_rx.MODES, {"DIG": 0x0A})
        self.assertEqual(gale_rx.MODES["DIG"], gale_rx.radio_mode.MODES["DIG"])  # gale-key's byte
        for m in ("USB", "LSB", "CW", "AM", "FM", "PKT", "CWR", "FMN", "PKTUSB", "PKTLSB"):
            with self.assertRaises(gale_rx.Refused, msg=m):
                gale_rx.frame_set_mode(m)
        for p1 in (0x00, 0x01, 0x02, 0x03, 0x04, 0x06, 0x08, 0x0C, 0x88):
            with self.assertRaises(gale_rx.Refused, msg=hex(p1)):
                gale_rx.check_frame(bytes([p1, 0, 0, 0, 0x07]))
        gale_rx.check_frame(gale_rx.frame_set_mode("DIG"))

    def test_resync_idle_after_timeout(self):
        c, port = bare_cat()
        port.read = lambda n: b""  # the radio does not answer
        with self.assertRaises(gale_rx.CatError):
            c.read_rx_status()
        t0 = time.monotonic()
        c.set_mode("DIG")
        self.assertGreaterEqual(time.monotonic() - t0, 0.29)

    def test_fm_and_08_frequencies_refused(self):
        with self.assertRaises(gale_rx.Refused):
            gale_rx.frame_set_mode("FM")
        with self.assertRaises(gale_rx.Refused):
            gale_rx.check_frame(gale_rx.frame_set_freq(BAD_08_HZ))
        self.assertIsNotNone(gale_rx.settable(BAD_08_HZ, "DIG"))
        self.assertIsNotNone(gale_rx.settable(NET_HZ, "FM"))
        self.assertIsNotNone(gale_rx.settable(NET_HZ, "USB"))
        self.assertIsNone(gale_rx.settable(NET_HZ, "DIG"))

    def test_shapes_refused(self):
        for f in (b"", b"\x00" * 4, b"\x00" * 6, b"\x00" * 10, "00000003", [0, 0, 0, 0, 3], None,
                  b"\x01\x00\x00\x00\x03", b"\x01\x02\x00\x00\x07", b"\x0f\x00\x00\x00\x07",
                  b"\x1a\x00\x00\x00\x01"):
            with self.assertRaises(gale_rx.Refused):
                gale_rx.check_frame(f)

    def test_catport_routes_never_write_08(self):
        c, port = bare_cat()
        routes = [lambda: c._write_frame(b"\x00\x00\x00\x00\x08"),
                  lambda: c._write_frame(bytearray(b"\x00\x00\x00\x00\x08")),
                  lambda: c._write_frame(b"\x00\x00\x00\x00\x08" * 2),
                  lambda: c._write_frame(b"\x08\x00\x00\x00\x03"),
                  lambda: c._write_frame(b"\x00\x00\x00\x00\x88"),
                  lambda: c.set_freq(BAD_08_HZ),
                  lambda: c.set_mode("FM"),
                  lambda: c.set_mode("USB"),
                  lambda: c.set_mode("LSB"),
                  lambda: c.set_mode("PTT"),
                  lambda: c.set_freq(80_000_000 + 5)]
        for r in routes:
            with self.assertRaises(gale_rx.Refused):
                r()
        self.assertEqual(bytes(port.written), b"")
        c.set_freq(NET_HZ)
        c.set_mode("DIG")
        c.read_freq_mode()
        c.read_rx_status()
        self.assertNotIn(0x08, port.written)
        self.assertEqual([port.written[i + 4] for i in range(0, len(port.written), 5)], [0x01, 0x07, 0x03, 0xE7])

    def test_fuzz_no_08_ever_reaches_the_port(self):
        rnd = random.Random(897)
        c, port = bare_cat()
        for _ in range(20000):
            hz = rnd.randrange(0, 600_000_000) // 10 * 10
            mode = rnd.choice(list(gale_rx.MODES) + ["FM", "X"])
            for call in (lambda: c.set_freq(hz), lambda: c.set_mode(mode)):
                try:
                    call()
                except gale_rx.Refused:
                    pass
            raw = bytes(rnd.randrange(256) for _ in range(5))
            try:
                c._write_frame(raw)
            except gale_rx.Refused:
                pass
        self.assertNotIn(0x08, port.written)
        self.assertEqual(len(port.written) % 5, 0)
        self.assertTrue(set(port.written[4::5]) <= {0x01, 0x07, 0x03, 0xE7})

    def test_source_has_one_port_write_and_no_keying_path(self):
        src = pathlib.Path(TOOL).read_text()
        tree = ast.parse(src)
        writes = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "write":
                base = ast.unparse(node.func.value)
                if "port" in base.lower() or "serial" in base.lower() or base.endswith("__port"):
                    writes.append(node.lineno)
        self.assertEqual(writes, [], "gale-rx writes to no port itself: the drivers do (tools/radio_drivers.py)")
        drv = ast.parse(pathlib.Path(REPO, "tools", "radio_drivers.py").read_text())
        writes = []
        for node in ast.walk(drv):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "write":
                base = ast.unparse(node.func.value)
                if "port" in base.lower() or "serial" in base.lower() or base.endswith("__port"):
                    writes.append(node.lineno)
        self.assertEqual(len(writes), 1, "exactly one write to any radio's port")
        fns = [n for n in ast.walk(drv) if isinstance(n, ast.FunctionDef) and n.name == "_write_frame"]
        self.assertEqual(len(fns), 1, "one _write_frame: the base driver's, for every family")
        fn = fns[0]
        self.assertTrue(fn.lineno < writes[0] <= fn.end_lineno)
        first = fn.body[1] if isinstance(fn.body[0], ast.Expr) else fn.body[0]
        self.assertIn("check_frame(guard(frame))", ast.unparse(first),
                      "the 0xBE guard and the allow-list are applied before the write")
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module or "")
        self.assertFalse({i for i in imports if "gale_key" in i}, "gale_key is never imported")
        self.assertNotIn("gale_key", src.replace("never imports gale_key", ""))
        self.assertNotIn("aplay", src.replace('"aplay"', ""), "no player")
        for name in ("PTT_OFF", "OP_PTT", "0x88, 0, 0, 0"):
            self.assertNotIn(name, src)

    def test_cli_has_no_raw_send(self):
        ap_cmds = {"run", "check", "now", "refresh-schedule", "decode"}
        for bad in (["send", "08"], ["ptt"], ["--frame", "0000000008"], ["run", "--frame", "0000000008"]):
            with self.assertRaises(SystemExit):
                gale_rx.parse_args(bad)
        for c in ap_cmds - {"decode"}:
            self.assertEqual(gale_rx.parse_args([c]).cmd, c)


# ---- 2. the port: interface 00 only ---------------------------------------------------------------

class Ports(Base):
    def fixture_port(self, iface_in_name, iface_in_sysfs, tty="ttyUSB57", vid="10c4", serial="TEST",
                     sys_serial="TEST"):
        byid = self.env["GALE_RX_BYID"]
        os.makedirs(byid, exist_ok=True)
        name = f"usb-Silicon_Labs_CP2105_Dual_USB_to_UART_Bridge_Controller_{serial}-if{iface_in_name}-port0"
        link = os.path.join(byid, name)
        if not os.path.lexists(link):
            os.symlink(f"/dev/{tty}", link)
        sys_root = self.env["GALE_RX_SYSFS"]
        dev = os.path.join(sys_root, "devices", "usb1", "1-1", f"1-1:1.{int(iface_in_sysfs)}", tty)
        os.makedirs(dev, exist_ok=True)
        write(os.path.join(sys_root, "devices", "usb1", "1-1", "idVendor"), vid + "\n")
        write(os.path.join(sys_root, "devices", "usb1", "1-1", "idProduct"), "ea70\n")
        write(os.path.join(sys_root, "devices", "usb1", "1-1", "serial"), sys_serial + "\n")
        write(os.path.join(os.path.dirname(dev), "bInterfaceNumber"), f"{iface_in_sysfs}\n")
        cls = os.path.join(sys_root, "class", "tty", tty)
        os.makedirs(cls, exist_ok=True)
        if not os.path.lexists(os.path.join(cls, "device")):
            os.symlink(dev, os.path.join(cls, "device"))
        return link

    def set_env(self):
        gale_rx.FAKES = True
        for k in ("GALE_RX_BYID", "GALE_RX_SYSFS"):
            os.environ[k] = self.env[k]
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("GALE_RX_BYID", "GALE_RX_SYSFS")])

    def test_if01_refused_by_name(self):
        self.set_env()
        link = self.fixture_port("01", "01", tty="ttyUSB58")
        with self.assertRaisesRegex(gale_rx.Refused, "interface 01"):
            gale_rx.check_cat_port(link, "TEST")

    def test_if00_name_but_sysfs_interface_01_refused(self):
        self.set_env()
        link = self.fixture_port("00", "01", tty="ttyUSB59")
        with self.assertRaisesRegex(gale_rx.Refused, "interface 01, not"):
            gale_rx.check_cat_port(link, "TEST")

    def test_wrong_vendor_refused(self):
        self.set_env()
        link = self.fixture_port("00", "00", tty="ttyUSB60", vid="0403")
        with self.assertRaisesRegex(gale_rx.Refused, "0403"):
            gale_rx.check_cat_port(link, "TEST")

    def test_if00_passes_identity_then_fake_guard(self):
        self.set_env()
        link = self.fixture_port("00", "00", tty="ttyUSB61")
        self.assertEqual(gale_rx.usb_identity("ttyUSB61", self.env["GALE_RX_SYSFS"]), ("10c4", "ea70", "00", "TEST"))
        # Identity holds; under --test-fakes a /dev/ttyUSB target is still never opened.
        with self.assertRaisesRegex(gale_rx.Refused, "pty"):
            gale_rx.check_cat_port(link, "TEST")

    def test_raw_tty_and_pty_without_fakes_refused(self):
        for p in ("/dev/ttyUSB0", "/dev/ttyUSB1", "/dev/ttyS0", "/dev/pts/3"):
            with self.assertRaises(gale_rx.Refused):
                gale_rx.check_cat_port(p)

    def test_discovery_ignores_if01(self):
        self.set_env()
        self.fixture_port("01", "01", tty="ttyUSB62")
        with self.assertRaises(gale_rx.Refused):
            gale_rx.find_cat_port("TEST")  # only an if01 link: nothing found
        self.fixture_port("00", "00", tty="ttyUSB63")
        self.assertIn("-if00-", gale_rx.find_cat_port("TEST"))
        with self.assertRaises(gale_rx.Refused):
            gale_rx.find_cat_port("OTHER")  # another SCU-17's serial number: not ours

    def test_serial_pinned(self):
        self.set_env()
        link = self.fixture_port("00", "00", tty="ttyUSB65", serial="OTHER1", sys_serial="OTHER1")
        with self.assertRaisesRegex(gale_rx.Refused, "pinned SCU-17 serial"):
            gale_rx.check_cat_port(link, "TEST")
        link = self.fixture_port("00", "00", tty="ttyUSB66", serial="TEST2", sys_serial="OTHER2")
        with self.assertRaisesRegex(gale_rx.Refused, "another USB serial"):
            gale_rx.check_cat_port(link, "TEST2")
        for bad in (None, "", "a b", "x" * 40):
            with self.assertRaisesRegex(gale_rx.Refused, "scu17-serial"):
                gale_rx.check_cat_port(link, bad)

    def test_baud_other_than_4800_refused(self):
        for b in ("9600", "38400", "4801", ""):
            self.conf(**{"cat-baud": b, "cat-port": "/dev/pts/0"})
            p = self.run_tool("run", timeout=30)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]))
            self.assertIn("cat-baud must be 4800", p.stderr)

    def test_run_with_if01_port_exits_2_and_opens_nothing(self):
        link = self.fixture_port("01", "01", tty="ttyUSB64")
        self.conf(**{"cat-port": link})
        p = self.run_tool("run", timeout=30)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]))


# ---- 3. schedule: day boundary, week wrap, park, the channel rule -------------------------------

class Slots(Base):
    def sched(self, overrides=None):
        d = os.path.join(self.priv, "schedule")
        write(os.path.join(d, "net_schedule.txt"), schedule_text())
        for n, txt in PLANS.items():
            write(os.path.join(d, "net_plans", n), txt)
        if overrides:
            write(os.path.join(self.priv, "slot-channels.txt"), overrides)
        return gale_rx.load_schedule(self.priv)

    PARK = (PARK_HZ, "USB", "cat-03-first-start")

    def test_day_boundary(self):
        s = self.sched()
        # 2026-11-22 is a Sunday. Sunday 23:01 runs to Monday 00:01.
        tg = s.target(t("2026-11-23T00:00:30Z"), self.PARK)
        self.assertEqual((tg["kind"], tg["slot"]), ("park", "SUN2301Z"))
        self.assertEqual(tg["end"], t("2026-11-23T00:01:00Z"))
        tg = s.target(t("2026-11-23T00:01:00Z"), self.PARK)
        self.assertEqual((tg["kind"], tg["slot"], tg["index"]), ("net", "MON0001Z", 2))
        self.assertEqual(tg["start"], t("2026-11-23T00:01:00Z"))
        self.assertEqual(tg["end"], t("2026-11-23T02:01:00Z"))

    def test_week_wrap(self):
        s = self.sched()
        # Before the week's first slot (Monday 00:01), the last slot (Sunday 23:01) still runs.
        tg = s.target(t("2026-11-23T00:00:00Z"), self.PARK)
        self.assertEqual(tg["slot"], "SUN2301Z")
        self.assertEqual(tg["start"], t("2026-11-22T23:01:00Z"))
        # Friday 21:01 runs through Saturday to Sunday 23:01.
        tg = s.target(t("2026-11-28T12:00:00Z"), self.PARK)
        self.assertEqual(tg["slot"], "FRI2101Z")
        self.assertEqual(tg["end"], t("2026-11-29T23:01:00Z"))
        # A schedule whose first slot is Wednesday: Monday belongs to the previous week's last slot.
        slots = gale_rx.parse_schedule("WED 1200 a.plan net\nFRI 0600 b.plan scan\n")
        sl, start, end = gale_rx.current_slot(slots, t("2026-11-23T08:00:00Z"))
        self.assertEqual(sl.label, "FRI0600Z")
        self.assertEqual(start, t("2026-11-20T06:00:00Z"))
        self.assertEqual(end, t("2026-11-25T12:00:00Z"))
        # One slot: it runs the whole week.
        sl, start, end = gale_rx.current_slot(gale_rx.parse_schedule("TUE 0300 a.plan net\n"),
                                              t("2026-11-23T08:00:00Z"))
        self.assertEqual((start, end), (t("2026-11-17T03:00:00Z"), t("2026-11-24T03:00:00Z")))

    def test_park_between_slots(self):
        s = self.sched()
        for iso in ("2026-11-23T02:01:00Z", "2026-11-24T12:00:00Z", "2026-11-25T17:30:00Z"):
            tg = s.target(t(iso), self.PARK)
            self.assertEqual(tg["kind"], "park")
            self.assertEqual((tg["hz"], tg["mode"]), (PARK_HZ, "DIG"))  # read in USB, parked in DIG
        tg = s.target(t("2026-11-24T12:00:00Z"), None)
        self.assertEqual(tg["kind"], "park")
        self.assertIsNone(tg["hz"])  # park not read yet: nothing to set

    def test_channel_rule(self):
        s = self.sched()
        tg = s.target(t("2026-11-23T01:00:00Z"), self.PARK)
        self.assertEqual((tg["index"], tg["rule"], tg["hz"], tg["mode"]), (2, "first net named in the slot", NET_HZ,
                                                                           "DIG"))
        self.assertEqual(tg["designator"], "N1")
        tg = s.target(t("2026-11-27T20:30:00Z"), self.PARK)  # Friday; NX is not in the plan
        self.assertEqual((tg["index"], tg["rule"]), (0, "plan's first channel"))

    def test_overrides(self):
        s = self.sched("MON 0001 1 DIG\nFRI 2001 park\nWED 1601 7\n")
        tg = s.target(t("2026-11-23T01:00:00Z"), self.PARK)
        self.assertEqual((tg["index"], tg["mode"], tg["rule"]), (1, "DIG", "override"))
        self.assertEqual(s.target(t("2026-11-27T20:30:00Z"), self.PARK)["kind"], "park")
        tg = s.target(t("2026-11-25T16:30:00Z"), self.PARK)
        self.assertEqual((tg["kind"], tg["why"]), ("park", "override index outside the plan"))

    def test_override_modes_and_values_refused_without_the_value(self):
        for line, field in (("MON 0001 1 USB\n", "MODE"), ("MON 0001 1 LSB\n", "MODE"),
                            ("MON 0001 1 PKT\n", "MODE"), ("MON 0001 1 CW\n", "MODE"),
                            (f"MON 0001 {NET_HZ} USB\n", "INDEX"), (f"MON {NET_HZ} 1\n", "HHMM")):
            write(os.path.join(self.priv, "slot-channels.txt"), line)
            with self.assertRaises(gale_rx.ParseError) as cm:
                self.sched()
            self.assertIn(field, str(cm.exception))
            self.assert_no_frequency([("error", str(cm.exception))])

    def test_08_channel_parks_not_previous(self):
        s = self.sched()
        tg = s.target(t("2026-11-25T16:30:00Z"), self.PARK)  # N2 holds the 08 frequency
        self.assertEqual(tg["kind"], "park")
        self.assertEqual((tg["hz"], tg["mode"]), (PARK_HZ, "DIG"))
        self.assertIn("08", tg["why"])
        self.assertEqual(gale_rx.unsettable_net_slots(s), 1)

    def test_unsettable_park_means_nothing_is_tuned(self):
        s = self.sched()
        for iso in ("2026-11-23T01:00:00Z", "2026-11-24T12:00:00Z", "2026-11-27T20:30:00Z"):
            tg = s.target(t(iso), (BAD_08_HZ, "USB", "x"))
            self.assertEqual(tg["kind"], "park")
            self.assertIsNone(tg["hz"], "no frequency to set: the radio stays where it was")

    def test_park_in_any_mode_read_is_parked_in_dig(self):
        """The mode the radio was read in at first start (FM, DIG, PKT, anything) is not restored:
        the park frequency is set in DIG, as every tune is. Never SSB."""
        s = self.sched()
        for mode in ("USB", "LSB", "FM", "RAW7F", "DIG", "PKT"):
            tg = s.target(t("2026-11-24T12:00:00Z"), (PARK_HZ, mode, "x"))
            self.assertEqual((tg["kind"], tg["hz"], tg["mode"]), ("park", PARK_HZ, "DIG"), mode)


# ---- 4-6. the recorder against the fakes ----------------------------------------------------------

class PrivateParent(unittest.TestCase):
    def test_default_private_parent_permissions(self):
        for existing_mode in (None, 0o750):
            with self.subTest(existing_mode=existing_mode), tempfile.TemporaryDirectory() as home:
                parent = pathlib.Path(home, ".local/share/greybeard-ale/private")
                if existing_mode is not None:
                    parent.mkdir(parents=True, mode=existing_mode)
                    # mkdir applies the caller umask. This case needs a known pre-existing mode.
                    parent.chmod(existing_mode)
                result = subprocess.run([sys.executable, TOOL, "now"],
                                        env=dict(os.environ, HOME=home), umask=0o022,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(parent.stat().st_mode & 0o777, existing_mode or 0o700)


class Recorder(Base):
    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()

    def run_for(self, seconds, clock="2026-11-22T23:59:50Z,10", until=None, timeout=120, after=1.0,
                refresh=True, **conf):
        """Run gale-rx; stop it when until() holds (polled; then `after` seconds more), or after
        `seconds` when there is no condition. Conditions read the log and the fake radio, not
        the wall clock, so a loaded host only makes the test slower."""
        self.conf(**conf)
        if refresh:
            self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        env = dict(self.env, GALE_RX_TEST_CLOCK=clock)
        p = self.start_tool("run", env=env)
        self.proc = p
        if until is None:
            time.sleep(seconds)
        else:
            end = time.monotonic() + timeout
            while not until() and time.monotonic() < end and p.poll() is None:
                time.sleep(0.2)
            time.sleep(after)
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err[-2000:])
        self.assertEqual(self.bad_opens(), [])
        return out, err

    def test_run_park_first_then_net_across_midnight(self):
        out, err = self.run_for(0, channels="2", after=2.5,
                                until=lambda: self.radio.freq == NET_HZ and any(
                                    e["event"] == "segment-open" and e.get("kind") == "net" for e in self.log_events()))
        ops = self.radio.ops()
        # The park is read first, before anything is set.
        self.assertEqual(ops[0], 0x03, ops)
        self.assertNotIn(0x08, self.radio.wire)
        self.assertTrue(set(ops) <= {0x01, 0x07, 0x03, 0xE7}, ops)
        with open(os.path.join(self.priv, "park.txt")) as f:
            self.assertIn(f"hz = {PARK_HZ}", f.read())
        self.assertEqual(os.stat(os.path.join(self.priv, "park.txt")).st_mode & 0o777, 0o600)
        self.assertEqual(self.radio.freq, NET_HZ, "tuned to the net after the slot boundary")
        sides = self.sidecars()
        kinds = [(m["kind"], m["slot"]) for _, m in sides]
        self.assertEqual(kinds[0], ("park", "SUN2301Z"))
        self.assertIn(("net", "MON0001Z"), kinds)
        self.assertTrue(any("/rec/2026-11-22/" in p for p, _ in sides))
        self.assertTrue(any("/rec/2026-11-23/" in p for p, _ in sides))
        net = [m for _, m in sides if m["kind"] == "net"][0]
        self.assertEqual((net["plan"], net["channel_index"], net["mode"]), ("pnet", 2, "DIG"))
        self.assertEqual(self.radio.set_modes(), {0x0A}, "every tune sets DIG, never SSB")
        self.assertTrue(net["tune"]["set"] and net["tune"]["readback_ok"])
        self.assertTrue(all(m["closed"] for _, m in sides))
        self.assertTrue(any(m["rx_status"] for _, m in sides))
        for p, m in sides:
            self.assertTrue(os.path.exists(p[:-5] + ".flac"))
            self.assertGreater(m["frames"], 0)
        # FLAC is readable and lossless S16 stereo at 48 kHz.
        import gale_flac
        sr, x = gale_flac.read_flac(sides[0][0][:-5] + ".flac")
        self.assertEqual((sr, x.shape[1]), (48000, 2))
        self.assertEqual(len(x), sides[0][1]["frames"])
        # arecord was asked for capture from the CODEC by name, 48 kHz stereo S16.
        with open(self.env["FAKE_ARECORD_LOG"]) as f:
            argv = json.loads(f.readline())["argv"]
        self.assertEqual(argv, ["-D", "hw:CARD=CODEC,DEV=0", "-f", "S16_LE", "-r", "48000", "-c", "2", "--buffer-time=2000000", "-t", "raw"])
        # 5. No frequency in any file name, log, JSON or output.
        texts = [("stdout", out), ("stderr", err)]
        allowed = ("park.txt", "gale-rx.conf", ".flac")
        for p in self.private_files():
            texts.append(("name " + p, os.path.relpath(p, self.d)))
            if "/schedule.d/" in p or "/schedule/" in p or p.endswith(allowed):
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                texts.append((p, f.read()))
        self.assert_no_frequency(texts)

    def test_recorder_on_a_stream_keeps_its_file_and_sidecar_and_shows_the_gap(self):
        # audio-source rtp: the capture child (tools/live_110a.py cat) on a private group sent with
        # TTL 0 by tools/rtp_send.py from a file, with one overrun of 100 ms at the source.
        import gale_flac
        self.run_for(0, until=lambda: any(e["event"] == "segment-open" for e in self.log_events()), after=0.5)
        ref = sorted(self.sidecars()[0][1])  # the same recorder on the fake arecord: the keys to keep
        for f, _ in self.sidecars():
            os.unlink(f)
            os.unlink(f[:-5] + ".flac")
        os.unlink(self.env["FAKE_ARECORD_LOG"])
        group, port = "239.192.85.254", free_base(2, socket.SOCK_DGRAM)
        raw = os.path.join(self.d, "stream.raw")
        n = 48000 * 8
        with open(raw, "wb") as f:
            f.write(struct.pack("<%dh" % n, *[(i % 200) - 100 for i in range(n)]))
        snd = subprocess.Popen([sys.executable, "-I", os.path.join(REPO, "tools", "rtp_send.py"), "--input", raw, "--group",
                                group, "--port", str(port), "--test-xrun-at", "300", "--test-xrun-frames", "4800"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.run_for(0, until=lambda: any(e["event"] == "overrun" for e in self.log_events()), after=1.0,
                         **{"audio-source": f"rtp:{group}:{port}"})
        finally:
            snd.kill()
            snd.wait()
        self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]), "arecord never ran")
        starts = [e for e in self.log_events() if e["event"] == "arecord-start"]
        self.assertTrue(starts and starts[-1]["ok"], "the event names are kept for log readers")
        sides = self.sidecars()
        self.assertEqual(len(sides), 1)
        f, side = sides[0]
        self.assertEqual(sorted(side), ref, "the sidecar's schema is the arecord recorder's")
        self.assertEqual((side["rate"], side["channels"], side["format"]), (48000, 1, "FLAC 16-bit"))
        self.assertEqual([o["ms"] for o in side["overruns"]], [100.0], "the gap at the source, in the sidecar")
        self.assertEqual(side["overrun_count"], 1)
        sr, x = gale_flac.read_flac(f[:-5] + ".flac")
        self.assertEqual((sr, x.shape[1], len(x)), (48000, 1, side["frames"]))
        self.assertGreater(len(x), 48000)
        self.assertTrue(any(int(v) != 0 for v in x[:4800, 0]), "the stream's audio, not silence")
        gap, = side["overruns"]
        offset = gap["sample_frame"]
        self.assertEqual(gap["filled_frames"], 4800)
        self.assertEqual(gap["s"], round(offset / side["rate"], 3))
        self.assertTrue((x[offset:offset + 4800, 0] == 0).all())
        self.assertNotEqual(int(x[offset - 1, 0]), 0)
        self.assertNotEqual(int(x[offset + 4800, 0]), 0)
        wall_s = (datetime.datetime.fromisoformat(side["end_utc"])
                  - datetime.datetime.fromisoformat(side["start_utc"])).total_seconds()
        self.assertAlmostEqual(side["wall_seconds"], wall_s, places=3)
        self.assertAlmostEqual(side["wall_minus_audio_seconds"], wall_s - len(x) / sr, places=3)

    def test_mono_is_the_default(self):
        self.run_for(3)
        with open(self.env["FAKE_ARECORD_LOG"]) as f:
            argv = json.loads(f.readline())["argv"]
        self.assertEqual(argv[argv.index("-c") + 1], "1")
        import gale_flac
        p = self.sidecars()[0][0][:-5] + ".flac"
        self.assertEqual(gale_flac.read_flac(p)[1].shape[1], 1)

    def test_arecord_failure_recovery_and_overrun(self):
        self.env["FAKE_ARECORD_PLAN"] = "busy,die@1.5,ok"
        self.env["FAKE_ARECORD_OVERRUN"] = "1"
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=2.0,
                     until=lambda: [e["event"] for e in self.log_events()].count("arecord-start") >= 3)
        ev = [e["event"] for e in self.log_events()]
        self.assertGreaterEqual(ev.count("arecord-start"), 3)
        self.assertIn("arecord-retry", ev)
        self.assertIn("overrun", ev)
        sides = [m for _, m in self.sidecars()]
        self.assertGreaterEqual(len(sides), 2)
        self.assertIn("arecord ended", [m["end_reason"] for m in sides])
        self.assertGreater(sides[-1]["frames"], 48000, "recording resumed after the failure")
        self.assertTrue(any(m["overruns"] for m in sides))
        o = next(m for m in sides if m["overruns"])
        self.assertEqual(o["overrun_count"], len(o["overruns"]))
        self.assertRegex(o["overruns"][0]["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(o["overruns"][0]["ms"], 12.345)
        with open(self.env["FAKE_ARECORD_STATE"]) as f:
            self.assertGreaterEqual(int(f.read()), 3)

    def test_one_decoder_at_a_time_low_priority(self):
        # Four closed recordings wait at start, so the queue holds several at once.
        import numpy as np
        import gale_flac
        write(self.fakes["m110a_rx"], FAKE_M110A_SLOW, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        for i in range(4):
            flac = os.path.join(d, f"20261124T0{i}0000Z_park.flac")
            w = gale_flac.FlacWriter(flac, 48000, 1)
            w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
            w.close()
            write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        self.env["FAKE_ARECORD_PLAN"] = "busy"
        done = lambda: [e["event"] for e in self.log_events()].count("decode-done") >= 4  # noqa: E731
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="yes", until=done, timeout=180, after=0,
                     **{"m110a-offsets": "0"})
        ev = [e["event"] for e in self.log_events() if e["event"] in ("decode-start", "decode-done", "decode-queue")]
        self.assertEqual(ev.count("decode-done"), 4)
        self.assertIn("decode-queue", ev, "recordings waited in the queue")
        running = 0
        for e in ev:  # the log is written in order by the one scheduler process
            running += {"decode-start": 1, "decode-done": -1}.get(e, 0)
            self.assertIn(running, (0, 1), "two decoders ran at once")
        with open(self.env["FAKE_M110A_LOG"]) as f:
            runs = [json.loads(x) for x in f]
        self.assertTrue(all(r["nice"] == 19 for r in runs), runs)
        self.assertTrue(all(r["ionice"].startswith("idle") for r in runs), runs)

    def user_systemd(self):
        if not shutil.which("systemd-run") or subprocess.run(["systemctl", "--user", "show-environment"],
                                                             capture_output=True).returncode != 0:
            self.skipTest("no systemd user manager")
        unit = f"gale-rx-test-{os.getpid()}-{random.randrange(1 << 32):08x}"
        # The test's own unit, by its exact name, if it is still running at the end.
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", f"{unit}.service"], capture_output=True)
        return unit

    def test_decode_unit_survives_a_restart_and_is_not_started_twice(self):
        import numpy as np
        import gale_flac
        unit = self.user_systemd()
        write(self.fakes["m110a_rx"], FAKE_M110A_UNIT, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        flac = os.path.join(d, "20261124T110000Z_park.flac")
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        self.env.update(FAKE_ARECORD_PLAN="busy", FAKE_M110A_SLEEP="25")
        conf = {"decode": "yes", "decode-unit": unit, "m110a-offsets": "0"}
        # 1. gale-rx starts the decode in the unit, then is stopped while the decode runs.
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0, timeout=60,
                     until=lambda: "decode-start" in [e["event"] for e in self.log_events()], **conf)
        st = next(e for e in self.log_events() if e["event"] == "decode-start")
        self.assertIs(st["unit"], True)
        self.assertEqual(subprocess.run(["systemctl", "--user", "is-active", "--quiet", f"{unit}.service"]).returncode,
                         0, "the decode outlived gale-rx")
        self.assertFalse(os.path.exists(flac[:-5] + ".results.json"))
        # 2. A second decoder on the same store is refused while the first runs (once it is past
        # its lock: at CPUWeight=idle on a loaded host it may take a while to get there).
        end = time.monotonic() + 60
        while not os.path.exists(self.env["FAKE_M110A_LOG"] + ".started") and time.monotonic() < end:
            time.sleep(0.2)
        p = self.run_tool("decode", flac, timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn("decode-refused-busy", [e["event"] for e in self.log_events()])
        # 3. The restarted gale-rx waits for that decode and does not start the file again.
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0, timeout=120, refresh=False,
                     until=lambda: "decode-skip-done" in [e["event"] for e in self.log_events()], **conf)
        names = [e["event"] for e in self.log_events()]
        self.assertEqual(names.count("decode-start"), 1, names)
        self.assertIn("decode-adopted", names)
        self.assertIn("decode-ok", names)
        self.assertTrue(os.path.exists(flac[:-5] + ".results.json"))
        with open(self.env["FAKE_M110A_LOG"]) as f:
            runs = [json.loads(x) for x in f]
        self.assertEqual(len(runs), 1, "the file was decoded once")
        self.assertEqual(runs[0]["nice"], 19)
        self.assertTrue(runs[0]["ionice"].startswith("idle"), runs)
        self.assertIn(f"/{unit}.service", runs[0]["cgroup"], "it ran in the decode unit, not gale-rx's cgroup")
        # Below the capture for CPU, capped for memory, and the OOM killer's first choice.
        self.assertEqual(runs[0]["limits"], {"memory.max": str(6 << 30), "memory.high": str(4 << 30), "cpu.idle": "1"})
        self.assertEqual(runs[0]["oom"], "500")

    def test_queue_moves_on_after_an_adopted_decode(self):
        """Issue #27: gale-rx restarted while the decode unit ran a recording, with another waiting.
        The restarted gale-rx adopts the running decode, skips its file once its results exist, and
        then decodes the one that waited."""
        import numpy as np
        import gale_flac
        unit = self.user_systemd()
        write(self.fakes["m110a_rx"], FAKE_M110A_UNIT, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        first, second = (os.path.join(d, f"20261124T{h}0000Z_park.flac") for h in ("10", "11"))
        for flac in (first, second):
            w = gale_flac.FlacWriter(flac, 48000, 1)
            w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
            w.close()
            write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        self.env.update(FAKE_ARECORD_PLAN="busy", FAKE_M110A_SLEEP="15")
        conf = {"decode": "yes", "decode-unit": unit, "m110a-offsets": "0"}
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0, timeout=60,
                     until=lambda: "decode-start" in [e["event"] for e in self.log_events()], **conf)
        self.assertEqual(next(e for e in self.log_events() if e["event"] == "decode-start")["file"],
                         os.path.basename(first))
        self.assertFalse(os.path.exists(first[:-5] + ".results.json"), "stopped while the decode ran")
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0, timeout=150, refresh=False,
                     until=lambda: os.path.exists(second[:-5] + ".results.json"), **conf)
        ev = self.log_events()
        names = [e["event"] for e in ev]
        self.assertIn("decode-adopted", names)
        self.assertIn({"event": "decode-skip-done", "file": os.path.basename(first)},
                      [{k: e[k] for k in ("event", "file")} for e in ev if e["event"] == "decode-skip-done"])
        starts = [e["file"] for e in ev if e["event"] == "decode-start"]
        self.assertEqual(starts, [os.path.basename(first), os.path.basename(second)], "each decoded once, in order")
        self.assertTrue(os.path.exists(first[:-5] + ".results.json"))

    def test_failed_decode_requeued_and_unit_name_free_again(self):
        import numpy as np
        import gale_flac
        unit = self.user_systemd()
        write(self.fakes["m110a_rx"], FAKE_M110A_UNIT, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        bad = os.path.join(d, "20261124T100000Z_park.flac")
        write(bad, "not a flac")  # the decode fails, so the unit ends failed
        write(bad[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        good = os.path.join(d, "20261124T110000Z_park.flac")
        w = gale_flac.FlacWriter(good, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(good[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        self.env.update(FAKE_ARECORD_PLAN="busy")
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0, timeout=120,
                     until=lambda: os.path.exists(good[:-5] + ".results.json")
                     and "decode-requeued" in [e["event"] for e in self.log_events()],
                     **{"decode": "yes", "decode-unit": unit, "m110a-offsets": "0"})
        names = [e["event"] for e in self.log_events()]
        self.assertIn("decode-failed", names)
        req = next(e for e in self.log_events() if e["event"] == "decode-requeued")
        self.assertEqual((req["file"], req["tries"]), (os.path.basename(bad), 1), "queued again without a restart")
        # --collect: the failed unit did not hold the name, so the next decode started first time.
        self.assertNotIn("decode-unit-reset", names)
        self.assertNotIn("decode-unit-failed", names)
        self.assertEqual(sum(1 for e in self.log_events() if e["event"] == "decode-start"), 2)

    def fake_systemd(self, **modes):
        bins = os.path.join(self.d, "systemd-bin")
        for n in ("systemd-run", "systemctl"):
            write(os.path.join(bins, n), FAKE_SYSTEMD, 0o755)
        self.env.update(GALE_RX_SYSTEMD_RUN=os.path.join(bins, "systemd-run"),
                        GALE_RX_SYSTEMCTL=os.path.join(bins, "systemctl"),
                        FAKE_SYSTEMD_LOG=os.path.join(self.d, "systemd.jsonl"), **modes)

    def systemd_calls(self):
        p = self.env["FAKE_SYSTEMD_LOG"]
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]

    def test_systemd_run_failing_resets_once_then_backs_off(self):
        self.fake_systemd(FAKE_SYSTEMD_SYSTEMD_RUN="fail")
        flac = self.park_recording_for_run()
        self.run_for(6, clock="2026-11-24T12:00:00Z,1", **{"decode": "yes", "decode-unit": "gale-rx-decode-x"})
        calls = self.systemd_calls()
        runs = [c for c in calls if c[0] == "systemd-run"]
        self.assertEqual(len(runs), 2, "one start, one retry after reset-failed, then the back-off")
        self.assertEqual([c for c in calls if "reset-failed" in c], [["systemctl", "--user", "reset-failed",
                                                                      "gale-rx-decode-x.service"]])
        names = [e["event"] for e in self.log_events()]
        self.assertIn("decode-unit-failed", names)
        self.assertNotIn("decode-start", names)
        self.assertFalse(os.path.exists(flac[:-5] + ".results.json"))

    def test_station_keeps_decode_queued_on_systemctl_error(self):
        self.fake_systemd(FAKE_SYSTEMD_SYSTEMCTL="error", GALE_RX_BACKGROUND_UNITS="yes")
        self.park_recording_for_run()
        self.run_for(3, clock="2026-11-24T12:00:00Z,1", **{"decode": "yes", "decode-unit": "gale-rx-decode"})
        names = [e["event"] for e in self.log_events()]
        self.assertIn("DECODE-UNIT-UNREADABLE", names)
        self.assertNotIn("decode-start", names)

    def test_systemctl_error_falls_back_to_a_child_decoder(self):
        self.fake_systemd(FAKE_SYSTEMD_SYSTEMD_RUN="fail", FAKE_SYSTEMD_SYSTEMCTL="error")
        flac = self.park_recording_for_run()
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0, timeout=60,
                     until=lambda: os.path.exists(flac[:-5] + ".results.json"),
                     **{"decode": "yes", "decode-unit": "gale-rx-decode-x"})
        ev = self.log_events()
        names = [e["event"] for e in ev]
        self.assertEqual(names.count("DECODE-UNIT-UNREADABLE"), 1)
        self.assertIs(next(e for e in ev if e["event"] == "decode-start")["unit"], False)

    def test_decode_unit_argv_hides_the_file_and_collects(self):
        a = gale_rx.unit_argv("gale-rx-decode", ["python3", "decode", "/p/rec/x_net-MON0001Z.flac"], {})
        head = a[:a.index("--")]
        self.assertIn("--collect", head)
        self.assertIn("--description=gale-rx decode", head)
        for prop in ("StandardOutput=null", "StandardError=null", "CPUWeight=idle", "OOMScoreAdjust=500",
                     "MemoryMax=6G", "MemoryHigh=4G", "Nice=19", "IOSchedulingClass=idle"):
            self.assertIn(prop, head)
        self.assertFalse(any("net-" in x for x in head), "no file name before the command")

    def test_decode_unit_memory_from_the_conf(self):
        conf = dict(gale_rx.DEFAULTS, **{"decode-memory-high": "3G", "decode-memory-max": "5120M"})
        a = gale_rx.unit_argv("gale-rx-decode", ["python3", "decode", "x.flac"], {}, conf)
        head = a[:a.index("--")]
        self.assertIn("MemoryHigh=3G", head)
        self.assertIn("MemoryMax=5120M", head)
        self.assertFalse([x for x in head if x in ("MemoryHigh=4G", "MemoryMax=6G")])
        self.assertEqual(sum(x.startswith("Memory") for x in head), 2)

    def test_decode_memory_parse_is_strict(self):
        base = {"decode-memory-high": "4G", "decode-memory-max": "6G"}
        for high, mx in (("4G", "6G"), ("4096M", "6G"), ("1G", "1G"), ("1073741824", "2T"), ("6G", "6G")):
            gale_rx.check_decode_memory(dict(base, **{"decode-memory-high": high, "decode-memory-max": mx}))
        for high, mx in (("", "6G"), ("4G", ""), ("4g", "6G"), ("4.5G", "6G"), ("-1G", "6G"), ("0G", "6G"),
                         ("04G", "6G"), ("4 G", "6G"), ("4GB", "6G"), ("infinity", "6G"), ("4G", "50%"),
                         ("512M", "6G"), ("4G", "1023M"), ("6G", "4G"), ("4G", "6P")):
            with self.assertRaisesRegex(gale_rx.Refused, "decode-memory-high and decode-memory-max", msg=(high, mx)):
                gale_rx.check_decode_memory(dict(base, **{"decode-memory-high": high, "decode-memory-max": mx}))

    def test_run_refuses_a_bad_decode_memory(self):
        self.conf(**{"cat-port": "/dev/pts/0", "decode-memory-high": "8G", "decode-memory-max": "6G"})
        p = self.run_tool("run", timeout=30)
        self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, p.stderr)
        self.assertIn("decode-memory-high no more than decode-memory-max", p.stderr)
        self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]))

    def park_recording_for_run(self):
        import numpy as np
        import gale_flac
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d, exist_ok=True)
        flac = os.path.join(d, "20261124T110000Z_park.flac")
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        self.env.update(FAKE_ARECORD_PLAN="busy")
        return flac

    def test_decode_unit_name_checked(self):
        self.conf(**{"decode-unit": "x;rm"})
        p = self.run_tool("run", timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("decode-unit", " ".join(e.get("error", "") for e in self.log_events()))

    def test_mute_radio_no_tuning_until_park_read(self):
        self.radio.mute = True
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", until=lambda: self.radio.ops() and any(
            e["event"] == "segment-open" for e in self.log_events()))
        self.assertEqual(set(self.radio.ops()), {0x03}, "nothing is set before park is read")
        self.assertFalse(os.path.exists(os.path.join(self.priv, "park.txt")))
        sides = [m for _, m in self.sidecars()]
        self.assertTrue(sides and all(m["frames"] > 0 for m in sides), "recording goes on without CAT")

    def test_fm_park_is_parked_in_dig(self):
        # Alex left it in FM. The park's frequency is kept, its mode is not: every tune sets DIG,
        # and nothing ever sets SSB (or FM).
        self.radio.mode = 0x08
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        self.assertNotIn(0x08, self.radio.wire)
        self.assertEqual(self.radio.mode, 0x0A)
        self.assertEqual(self.radio.set_modes(), {0x0A})
        with open(os.path.join(self.priv, "park.txt")) as f:
            self.assertIn("mode = FM", f.read(), "the mode it was read in is recorded, not restored")

    def test_disk_guard_pauses_and_tuning_follows_the_schedule(self):
        # Paused from the start; the slot boundary at Monday 00:01 still retunes the radio.
        self.run_for(0, **{"min-free-gb": "1e9"}, until=lambda: self.radio.freq == NET_HZ, timeout=60)
        ev = [e["event"] for e in self.log_events()]
        self.assertIn("DISK-LOW-RECORDING-PAUSED", ev)
        self.assertEqual([p for p in self.private_files() if p.endswith(".flac")], [])
        self.assertEqual(self.radio.freq, NET_HZ)

    def test_disk_full_write_error_pauses_then_resumes(self):
        self.env["GALE_RX_TEST_WRITE_FAIL_AFTER"] = "5"
        ev = lambda: [e["event"] for e in self.log_events()]  # noqa: E731
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=2.0,
                     until=lambda: "recording-resumed" in ev() and ev().count("segment-open") >= 2)
        rec = [e for e in self.log_events() if e["event"] == "RECORDER-WRITE-ERROR-PAUSED"]
        self.assertEqual([e["error"] for e in rec], ["ENOSPC"])
        sides = [m for _, m in self.sidecars()]
        self.assertEqual(sides[0]["end_reason"], "write error")
        self.assertGreater(sides[-1]["frames"], 0, "recording resumed")

    def test_readback_mismatch_stops_cat_and_keeps_recording(self):
        self.radio.fault = "wrong-readback"
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=3.0,
                     until=lambda: any(e["event"].startswith("CAT-DESYNC") for e in self.log_events()))
        ops = self.radio.ops()
        self.assertEqual(ops, [0x03, 0x01, 0x07, 0x01, 0x03], "no CAT at all after CAT-DESYNC")
        ev = [e for e in self.log_events() if e["event"].startswith("CAT-DESYNC")]
        self.assertEqual(ev[0]["why_code"], "readback mismatch")
        tune = [e for e in self.log_events() if e["event"] == "tune"][0]
        self.assertEqual((tune["freq_ok"], tune["mode_ok"]), (False, True), "the log says which field differed")
        self.assertTrue(all(m["frames"] > 0 for _, m in self.sidecars()), "recording goes on")

    def test_two_tune_failures_stop_cat(self):
        self.radio.fault = "mute-after-park"
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=3.0,
                     until=lambda: any(e["event"].startswith("CAT-DESYNC") for e in self.log_events()))
        ev = [e for e in self.log_events() if e["event"].startswith("CAT-DESYNC")]
        self.assertEqual(ev[0]["why_code"], "two consecutive tune failures")
        n = len(self.radio.frames)
        self.assertEqual(self.radio.ops(), [0x03] + [0x01, 0x07, 0x01, 0x03] * 2)
        # Every block after a timeout started at least 0.3 s after the unanswered one.
        self.assertGreaterEqual(self.radio.times[5] - self.radio.times[4], 0.29)
        self.assertEqual(n, 9)
        self.assertTrue(all(m["frames"] > 0 for _, m in self.sidecars()))

    def test_late_ack_ahead_of_the_reply(self):
        # munin's first live start: 01 and 07 each draw a 00 byte that arrives late. Writing the
        # sets without reading those bytes (what gale-rx did) leaves one ahead of the 03 reply:
        # the reply is shifted by a byte. That is now caught as misaligned, never read as a value.
        gale_rx.FAKES = True
        c = gale_rx.open_cat_port({}, self.radio.path, None, FT897D)
        c._write_frame(gale_rx.frame_set_freq(NET_HZ))
        c._write_frame(gale_rx.frame_set_mode("DIG"))
        with self.assertRaisesRegex(gale_rx.CatError, "misaligned"):
            c.read_freq_mode()
        # The set methods read each acknowledgement, so the reply lines up.
        time.sleep(0.4)
        c.set_freq(NET2_HZ)
        c.set_mode("DIG")
        self.assertEqual(c.read_freq_mode(), (NET2_HZ, 0x0A))
        self.assertEqual(c.acks, 2)
        self.assertEqual(c.read_rx_status(), 0x05)
        c.close()

    def test_tune_reads_back_with_acks_and_mode_flag(self):
        self.radio.mode_flag = 0x80  # bit 7 of the mode byte set, as Hamlib masks it
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        tune = [e for e in self.log_events() if e["event"] == "tune"]
        self.assertTrue(tune[0]["ok"], tune)
        self.assertEqual((tune[0]["freq_ok"], tune[0]["mode_ok"], tune[0]["mode_flag_bit7"], tune[0]["acks"]),
                         (True, True, True, 3))
        self.assertFalse(any(e["event"].startswith("CAT-DESYNC") for e in self.log_events()))
        self.assertEqual(self.radio.freq, NET_HZ)
        with open(os.path.join(self.priv, "park.txt")) as f:
            self.assertIn("mode = USB", f.read(), "the park mode is named from the low 7 bits")

    def test_tune_sets_frequency_mode_frequency(self):
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        ops = self.radio.ops()
        self.assertEqual(ops[:5], [0x03, 0x01, 0x07, 0x01, 0x03],
                         "park read, then frequency, mode, frequency again, read-back")

    def test_restart_with_the_radio_left_in_ssb(self):
        # Left in USB (Alex at the panel). With 038 not at USER-U the dial moves when the mode
        # changes into DIG (2120 Hz low on munin, 2026-11-23), so frequency then mode alone would
        # read back low and stop CAT. gale-rx restarts with the park already stored.
        self.radio.close()
        self.radio = FakeFT897(freq=NET2_HZ, mode=0x01, dig_shift=2120)
        gale_rx.store_park(self.priv, PARK_HZ, "USB")
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        tune = [e for e in self.log_events() if e["event"] == "tune"]
        self.assertTrue(tune[0]["ok"], tune)
        self.assertFalse(any(e["event"].startswith("CAT-DESYNC") for e in self.log_events()))
        self.assertEqual((self.radio.freq, self.radio.mode), (NET_HZ, 0x0A))
        self.assertEqual(self.radio.ops()[:4], [0x01, 0x07, 0x01, 0x03])
        self.assertEqual(self.radio.set_modes(), {0x0A})

    def test_band_change_onto_a_band_that_holds_ssb(self):
        # A band holding USB (left from the panel). A set frequency onto it loads USB (inference,
        # 6a run 4), so DIG is set after the frequency. Mode then frequency alone reads back USB.
        gale_rx.store_park(self.priv, PARK_HZ, "USB")
        self.radio.close()
        self.radio = FakeFT897(freq=PARK_HZ, mode=0x0A, band_stack={NET_HZ: 0x01})
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        tune = [e for e in self.log_events() if e["event"] == "tune"]
        self.assertTrue(tune[0]["ok"], tune)
        self.assertFalse(any(e["event"].startswith("CAT-DESYNC") for e in self.log_events()))
        self.assertEqual((self.radio.freq, self.radio.mode), (NET_HZ, 0x0A))

    def test_band_change_and_dial_move(self):
        # Both at once: the band change loads USB, the change into DIG moves the dial. Each old
        # order fails here (mode then frequency reads back USB, frequency then mode 2120 Hz low).
        gale_rx.store_park(self.priv, PARK_HZ, "USB")
        self.radio.close()
        self.radio = FakeFT897(freq=PARK_HZ, mode=0x0A, dig_shift=2120, band_stack={NET_HZ: 0x01})
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        tune = [e for e in self.log_events() if e["event"] == "tune"]
        self.assertTrue(tune[0]["ok"], tune)
        self.assertFalse(any(e["event"].startswith("CAT-DESYNC") for e in self.log_events()))
        self.assertEqual((self.radio.freq, self.radio.mode), (NET_HZ, 0x0A))
        self.assertEqual(self.radio.ops()[:4], [0x01, 0x07, 0x01, 0x03])

    def test_the_fake_loads_the_band_stack_like_the_radio(self):
        # Pins the fake to 6a run 4: mode then frequency onto another band reads back the mode
        # that band holds.
        self.radio.close()
        self.radio = FakeFT897(freq=PARK_HZ, mode=0x0A, band_stack={NET_HZ: 0x01})
        gale_rx.FAKES = True
        c = gale_rx.open_cat_port({}, self.radio.path, None, FT897D)
        c.set_mode("DIG")
        c.set_freq(NET_HZ)
        self.assertEqual(c.read_freq_mode(), (NET_HZ, 0x01), "mode first: the band's mode loaded")
        c.close()

    def test_the_fake_moves_its_dial_like_the_radio(self):
        # Pins the fake to what munin's FT-897D did, and shows the old order failing against it.
        self.radio.close()
        self.radio = FakeFT897(freq=NET2_HZ, mode=0x01, dig_shift=2120)
        gale_rx.FAKES = True
        c = gale_rx.open_cat_port({}, self.radio.path, None, FT897D)
        c.set_freq(NET_HZ)
        c.set_mode("DIG")
        self.assertEqual(c.read_freq_mode(), (NET_HZ - 2120, 0x0A), "frequency first: the dial moved")
        c.set_mode("DIG")
        c.set_freq(NET_HZ)
        self.assertEqual(c.read_freq_mode(), (NET_HZ, 0x0A), "no mode change: reads back exactly")
        c.close()

    def test_radio_without_acks(self):
        self.radio.ack = False
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0,
                     until=lambda: any(e["event"] == "tune" for e in self.log_events()))
        tune = [e for e in self.log_events() if e["event"] == "tune"]
        self.assertTrue(tune[0]["ok"])
        self.assertEqual(tune[0]["acks"], 0)

    def test_overrun_mid_burst_marks_the_burst_unreliable(self):
        # Two bursts in one 8 s recording; arecord reports an overrun 2.0 s in, inside the first.
        self.env.update(FAKE_ARECORD_PLAN="die@8", FAKE_ARECORD_BURSTS="1.0-3.0,5.0-7.0",
                        FAKE_ARECORD_OVERRUN="1", FAKE_ARECORD_OVERRUN_AT="2.0", FAKE_M110A_WINDOW="0,1e9",
                        FAKE_110A_MSG="300L,360")
        done = lambda: any(p.endswith(".results.json") for p in self.private_files())  # noqa: E731
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="yes", until=done, timeout=120, after=0,
                     **{"m110a-offsets": "0"})
        side = [m for _, m in self.sidecars()][0]
        self.assertEqual(side["overrun_count"], 1)
        o = side["overruns"][0]
        self.assertAlmostEqual(o["s"], 2.0, delta=0.4, msg="the overrun's place: audio written plus the pipe")
        self.assertAlmostEqual(o["window_s"][1] - o["window_s"][0], 2.0 + 0.012345, delta=0.002)
        res = json.loads(pathlib.Path([p for p in self.private_files() if p.endswith(".results.json")][0]).read_text())
        self.assertEqual(res["overruns"], 1)
        msgs = res["m110a"]["messages"]
        first = [m for m in msgs if m["start_s"] < 4]
        second = [m for m in msgs if m["start_s"] >= 4.5]
        self.assertTrue(first and second, msgs)
        for m in first:
            self.assertEqual(m["unreliable"], "overrun")
            self.assertEqual(m["content"]["verdict"], "content ok")
            self.assertIs(m["real"], True, "the content check decides real; the overrun mark stands beside it")
            self.assertEqual(m["overruns"], [{"offset_s": o["s"], "ms": 12.345}])
        for m in second:
            self.assertNotIn("unreliable", m, "a burst clear of the overrun stays reliable")
        cands = res["m110a"]["candidates"]
        self.assertTrue(any(c.get("unreliable") == "overrun" and c["t_s"] < 4 for c in cands), cands)
        self.assertTrue(any("unreliable" not in c and c["t_s"] >= 4.5 for c in cands))
        self.assertGreaterEqual(res["unreliable"], 2)
        self.assertIn("words_in_overrun", res["ale"]["hard"])

    def test_decode_no_decodes_nothing(self):
        import numpy as np
        import gale_flac
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        flac = os.path.join(d, "20261124T110000Z_park.flac")
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        self.env["FAKE_ARECORD_PLAN"] = "die@1.5"
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="no", after=1.0,
                     until=lambda: [e["event"] for e in self.log_events()].count("segment-closed") >= 1)
        ev = [e["event"] for e in self.log_events()]
        self.assertNotIn("decode-start", ev)
        self.assertFalse(os.path.exists(flac[:-5] + ".results.json"))

    def test_health_line_counts_overruns_in_the_last_hour(self):
        self.env.update(FAKE_ARECORD_OVERRUN="1", FAKE_ARECORD_OVERRUN_AT="0.5")
        ev = lambda: [e for e in self.log_events() if e["event"] == "health-hourly"]  # noqa: E731
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", after=0,
                     until=lambda: any(e["overruns_1h"] == 1 for e in ev()), timeout=60)
        h = [e for e in ev() if e["overruns_1h"] == 1][0]
        self.assertEqual((h["count"], h["recording"], h["paused"], h["cat"]), (1, True, False, "open"))
        self.assertIn("queue", h)
        self.assertIn("free_gb", h)

    def test_unit_runs_capture_at_nice_0_and_decoders_at_19(self):
        src = pathlib.Path(EXAMPLE, "scripts", "install_rx_sched.sh").read_text()
        self.assertIn("\nNice=0\n", src)
        self.assertEqual(gale_rx.LOW_NICE, 19)
        self.assertEqual(gale_rx.background_argv(["x"])[:2], [shutil.which("ionice"), "-c3"])

    def test_first_block_waits_after_open(self):
        gale_rx.FAKES = True
        t0 = time.monotonic()
        c = gale_rx.open_cat_port({}, self.radio.path, None, FT897D)
        c.read_rx_status()
        c.close()
        self.assertGreaterEqual(self.radio.times[0] - t0, 0.29)

    def test_sighup_rereads_overrides(self):
        def hup_then_net2():
            if not getattr(self, "_hup", False) and self.radio.freq == NET_HZ:
                write(os.path.join(self.priv, "slot-channels.txt"), "MON 0001 0\n")
                os.kill(self.proc.pid, signal.SIGHUP)
                self._hup = True
            return self.radio.freq == NET2_HZ
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", until=hup_then_net2, timeout=60)
        self.assertEqual(self.radio.freq, NET2_HZ)

    def test_park_file_values_never_logged(self):
        write(os.path.join(self.priv, "park.txt"), "hz = 14234.56x\nmode = USB\n")
        out, err = self.run_for(3, clock="2026-11-23T01:00:00Z,1")
        p = self.run_tool("check")
        self.assertIn("field hz", p.stdout)
        texts = [("stdout", out), ("stderr", err), ("check", p.stdout + p.stderr),
                 ("log", pathlib.Path(self.priv, "gale-rx.log").read_text())]
        self.assert_no_frequency(texts)
        self.assertNotIn("14234.56x", "".join(t for _, t in texts))
        self.assertEqual(set(self.radio.ops()) - {0xE7}, set(), "nothing is read or set while park is refused")

    def test_unclosed_sidecar_requeued_with_note(self):
        import numpy as np
        import gale_flac
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        flac = os.path.join(d, "20261124T110000Z_park.flac")
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": False, "kind": "park"}))
        self.env["FAKE_ARECORD_PLAN"] = "busy"
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="yes", after=0,
                     until=lambda: os.path.exists(flac[:-5] + ".results.json"), timeout=60)
        self.assertIn("requeued-unclosed", [e["event"] for e in self.log_events()])
        with open(flac[:-5] + ".results.json") as f:
            self.assertIn("not closed cleanly", json.load(f)["note"])

    def test_queued_recording_archived_meanwhile_is_skipped_not_decoded(self):
        """The 2026-11-23 22:06Z sequence: two recordings queued at start; while the first decodes,
        the second is decoded elsewhere and the archive takes its whole set. gale-rx skips it with
        one line, and neither starts a decode on it nor logs decode-failed."""
        import numpy as np
        import gale_flac
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        flacs = []
        for stamp in ("20261124T100000Z", "20261124T110000Z"):
            flac = os.path.join(d, f"{stamp}_park.flac")
            w = gale_flac.FlacWriter(flac, 48000, 1)
            w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
            w.close()
            write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
            flacs.append(flac)
        first, gone = flacs
        write(self.fakes["m110a_rx"], FAKE_M110A_UNIT, 0o755)
        self.env.update(FAKE_ARECORD_PLAN="busy", FAKE_M110A_SLEEP="3")
        started = self.env["FAKE_M110A_LOG"] + ".started"

        def archive_second_while_first_decodes():
            if os.path.exists(started) and os.path.exists(gone):
                for ext in (".flac", ".json"):  # FLAC first, as the archive deletes a set
                    os.unlink(gone[:-5] + ext)
            names = [e["event"] for e in self.log_events()]
            return "decode-failed" in names or ("decode-skip-gone" in names and "decode-done" in names)

        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="yes", after=0.5, timeout=120,
                     until=archive_second_while_first_decodes, **{"m110a-offsets": "0"})
        ev = self.log_events()
        names = [e["event"] for e in ev]
        self.assertNotIn("decode-failed", names)
        self.assertNotIn("decode-requeued", names)
        self.assertEqual([e["file"] for e in ev if e["event"] == "decode-start"], [os.path.basename(first)])
        self.assertEqual([e["file"] for e in ev if e["event"] == "decode-skip-gone"], [os.path.basename(gone)])
        self.assertTrue(os.path.exists(first[:-5] + ".results.json"))
        self.assertFalse(os.path.exists(gone[:-5] + ".results.json"), "no orphan results")


# ---- schedule copy -----------------------------------------------------------------------------

class Refresh(Base):
    def test_refresh_copies_whole_and_keeps_old_on_failure(self):
        self.conf()
        p = self.run_tool("refresh-schedule")
        self.assertEqual(p.returncode, 0, p.stderr)
        link = os.path.join(self.priv, "schedule")
        self.assertTrue(os.path.islink(link))
        with open(os.path.join(link, "net_schedule.txt")) as f:
            self.assertEqual(f.read(), schedule_text())
        for n, txt in PLANS.items():
            with open(os.path.join(link, "net_plans", n)) as f:
                self.assertEqual(f.read(), txt)
            self.assertEqual(os.stat(os.path.join(link, "net_plans", n)).st_mode & 0o777, 0o600)
        first = os.path.realpath(link)
        p = self.run_tool("refresh-schedule")
        self.assertEqual(os.path.realpath(link), first, "unchanged copy: link not moved")
        self.assertIn('"changed": false', pathlib.Path(self.priv, "gale-rx.log").read_text())
        write(os.path.join(self.remote, "greybeard-ale/local/net_schedule.txt"), "MON 0001 nosuch.plan net\n")
        p = self.run_tool("refresh-schedule")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(os.path.realpath(link), first, "a broken copy never replaces the good one")
        self.assert_no_frequency([("stderr", p.stderr), ("log", pathlib.Path(self.priv, "gale-rx.log").read_text())])


# ---- decoding ------------------------------------------------------------------------------------

class DecodeCut(unittest.TestCase):
    def test_parallel_offset_sweep_matches_serial(self):
        import m110a_check as mc
        import numpy as np
        from recorded_decode import OFFSETS

        audio = np.zeros(32, dtype=np.int16)
        message = "msg=1 start_s=0 end_s=0.001 success=0\n"
        success = message.replace("success=0", "success=1")
        for outputs, winner in (({0: message, -25: success + message, 25: success}, -25),
                                ({0: message, -25: message}, 0), ({}, None)):
            with self.subTest(outputs=outputs):
                def decode(jobs):
                    calls = []
                    finished = threading.Event()
                    paths = {}
                    main = threading.current_thread()

                    def fake_run(argv, **kwargs):
                        off = float(argv[argv.index("--offset") + 1]) - mc.OFFSET
                        path = pathlib.Path(argv[-1])
                        self.assertGreater(path.stat().st_size, 0)
                        calls.append(off)
                        paths[off] = path
                        if jobs == 1:
                            self.assertIs(threading.current_thread(), main)
                        elif off in (0, -25):
                            self.assertTrue(finished.wait(3), "later offset did not run concurrently")
                        elif off == 25:
                            finished.set()
                        return subprocess.CompletedProcess(argv, 1, outputs.get(off, ""), "")

                    with unittest.mock.patch.object(mc.subprocess, "run", side_effect=fake_run):
                        result = gale_rx.decode_cut(mc, "fake-m110a", audio, 8000, 0.001, 0.003,
                                                    OFFSETS, offset_jobs=jobs)
                    self.assertEqual(len(set(paths.values())), len(calls))
                    self.assertTrue(all(not path.exists() for path in paths.values()))
                    return result, calls

                serial, calls = decode(1)
                self.assertEqual(calls, OFFSETS[:2] if winner == -25 else OFFSETS)
                expected = None if winner is None else [
                    {"start_s": 0.001, "end_s": 0.002, "success": int(winner == -25), "offset_hz": winner}
                ]
                self.assertEqual(serial, expected)
                parallel, _ = decode(3)
                self.assertEqual(parallel, serial)


class Decode(Base):
    def burst_recording_decoded(self, keep_conf=False, **env_extra):
        """A 20 s recording with a burst at 7.3 s, decoded with the fakes; (results, results text, dir).
        keep_conf: use the configuration the test wrote, not the default one."""
        import numpy as np
        import gale_flac
        if not keep_conf:
            self.conf(decode="yes")
        d = os.path.join(self.priv, "rec", "2026-11-23")
        os.makedirs(d, exist_ok=True)
        rate, secs, onset = 48000, 20.0, 7.3
        n = int(rate * secs)
        rng = np.random.default_rng(1)
        x = rng.normal(0, 30, n)
        k = np.arange(int(rate * onset), int(rate * (onset + 4)))
        x[k] += 8000 * np.sin(2 * np.pi * 1800 * k / rate)
        st = np.repeat(np.round(x).astype("<i2")[:, None], 2, axis=1)
        flac = os.path.join(d, "20261123T010100Z_net-MON0001Z.flac")
        if not os.path.exists(flac):  # a second call decodes the same recording again
            w = gale_flac.FlacWriter(flac, rate, 2)
            w.write(st.tobytes())
            w.close()
            write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "net"}))
        env = dict(self.env, FAKE_M110A_WINDOW=f"{secs - onset - 0.01},{secs - onset + 0.2}", **env_extra)
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        text = pathlib.Path(flac[:-5] + ".results.json").read_text()
        return json.loads(text), text, d

    def test_content_ok_is_real(self):
        res, text, _ = self.burst_recording_decoded(FAKE_110A_MSG="300L,360")
        m = res["m110a"]["messages"][0]
        self.assertEqual(m["content"]["verdict"], "content ok")
        self.assertEqual(m["content"]["data_minus_probe"], -0.025)
        self.assertEqual([b["probe_agreement"] for b in m["content"]["blocks"]], [0.93, 0.95])
        c = m["content"]
        self.assertEqual((c["checked_bytes"], c["payload_bytes"], c["checked_blocks"], c["payload_blocks"]),
                         (360, 360, 2, 2))
        self.assertNotIn("partial_last_block_bytes", c)
        self.assertIs(m["real"], True)
        self.assertNotIn((bytes(range(1, 256)) * 2)[:32].hex(), text)
        self.assertEqual((res["m110a"]["real"], res["m110a"]["content_verdicts"]), (1, {"content ok": 1}))
        with open(self.env["FAKE_RC_LOG"]) as f:
            runs = [json.loads(x) for x in f]
        self.assertEqual(len(runs), 1)
        # The check gets the very copy m110a_rx decoded the message from, and the same receiver.
        with open(self.env["FAKE_M110A_LOG"]) as f:
            copies = [json.loads(x)["secs"] for x in f]
        lo, hi = 20.0 - 7.3 - 0.01, 20.0 - 7.3 + 0.2
        self.assertEqual(runs[0]["secs"], [c for c in copies if lo <= c <= hi][0])
        self.assertEqual(m["content"]["cut_s"][0], round(m["start_s"] - 0.1, 3))
        self.assertEqual(runs[0]["argv"][:2], ["--rx", os.path.join(os.path.dirname(self.fakes["m110a_rx"]), "m110a_rx")])
        self.assertNotIn("HELLO", text)
        self.assertEqual([f for f in os.listdir(self.env["GALE_RX_WORK"])], [], "the check's files are removed")

    def test_content_wrong_is_never_real(self):
        res, _, _ = self.burst_recording_decoded(FAKE_RC="wrong", FAKE_110A_MSG="300L,360")
        m = res["m110a"]["messages"][0]
        self.assertEqual((m["success"], m["content"]["verdict"], m["real"]), (1, "content wrong", False))
        self.assertEqual(m["content"]["data_minus_probe"], -0.08)

    def test_unchecked_is_never_real(self):
        for env, why in (({"FAKE_RC": "noblock"}, "no block"), ({"FAKE_RC_SHA": "0123456789ab", "FAKE_110A_MSG": "300L,360"}, "other bytes")):
            shutil.rmtree(os.path.join(self.priv, "rec"), ignore_errors=True)  # the test's own fixture
            res, _, _ = self.burst_recording_decoded(**env)
            m = res["m110a"]["messages"][0]
            self.assertEqual((m["content"]["verdict"], m["real"]), ("not checked", False))
            self.assertIn(why, m["content"]["why"])
        shutil.rmtree(os.path.join(self.priv, "rec"), ignore_errors=True)
        os.unlink(self.fakes["reencode_check.py"])
        res, _, _ = self.burst_recording_decoded()
        m = res["m110a"]["messages"][0]
        self.assertEqual((m["content"]["verdict"], m["real"]), ("not checked", False))
        self.assertIn("not installed", m["content"]["why"])

    def keyup_message_decoded(self, windowed=False, **env_extra):
        res, ms, runs = self.keyup_decoded(windowed=windowed, **env_extra)
        self.assertEqual([(m["bytes"], m["eom"]) for m in ms], [(int(env_extra.get("FAKE_M110A_BYTES", 540)), 0)],
                         "gale-rx's copy decodes 3 blocks")
        return res, ms[0], runs

    def keyup_decoded(self, two=False, offsets="0", windowed=False, **env_extra):
        """A 20 s recording: a key-up from 7.3 s, under the preamble's level, then a 300L message from
        8.0 to 12.0 s that FAKE_M110A_LEAD decodes whole (540 B) only from a copy that starts 0.5 s
        or more before the preamble, as gale-rx's copy from the burst's onset does. two: a second
        message from 14.0 to 18.0 s, in the same copy. The check is FAKE_RC_RX, which decodes with
        the same receiver. (results, the messages, check runs)."""
        import numpy as np
        import gale_flac
        self.conf(decode="yes", **{"m110a-offsets": offsets})
        write(self.fakes["m110a_rx"], FAKE_M110A_LEAD, 0o755)
        write(self.fakes["reencode_check.py"], FAKE_RC_WINDOWED if windowed else FAKE_RC_RX, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-23")
        shutil.rmtree(os.path.join(self.priv, "rec"), ignore_errors=True)  # the test's own fixture
        os.makedirs(d)
        for f in ("FAKE_RC_LOG", "FAKE_M110A_LOG"):
            if os.path.exists(self.env[f]):
                os.unlink(self.env[f])
        rate = 48000
        x = np.random.default_rng(1).normal(0, 30, 20 * rate)
        for a, b, amp in ((7.3, 8.0, 1500), (8.0, 12.0, 8000)) + (((14.0, 18.0, 8000),) if two else ()):
            k = np.arange(int(rate * a), int(rate * b))
            x[k] += amp * np.sin(2 * np.pi * 1800 * k / rate)
        st = np.repeat(np.round(x).astype("<i2")[:, None], 2, axis=1)
        flac = os.path.join(d, "20261123T010100Z_net-MON0001Z.flac")
        w = gale_flac.FlacWriter(flac, rate, 2)
        w.write(st.tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "net"}))
        p = self.run_tool("decode", flac, timeout=300, env=dict(self.env, **env_extra))
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(pathlib.Path(flac[:-5] + ".results.json").read_text())
        with open(self.env["FAKE_RC_LOG"]) as f:
            runs = [json.loads(x) for x in f]
        return res, res["m110a"]["messages"], runs

    def test_content_check_decodes_gale_rx_copy(self):
        # The defect: the check cut its own copy from 0.1 s before the message, its m110a_rx ended the
        # no-EOM message at the fade, and 360 B (a prefix of gale-rx's 540 B) read as "other bytes".
        res, m, runs = self.keyup_message_decoded()
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"]), ("content ok", True), c)
        self.assertEqual(len(c["blocks"]), 3)
        self.assertEqual((c["checked_bytes"], c["payload_bytes"], c["checked_blocks"], c["payload_blocks"]),
                         (540, 540, 3, 3))
        self.assertNotIn("partial_last_block_bytes", c)
        self.assertEqual(len(runs), 1, "one check run per copy")
        self.assertLessEqual(c["cut_s"][0], m["start_s"] - 0.5, "the check's copy starts where gale-rx's did")
        self.assertAlmostEqual(runs[0]["secs"], c["cut_s"][1] - c["cut_s"][0], delta=0.01)
        self.assertEqual((res["m110a"]["real"], res["m110a"]["content_verdicts"]), (1, {"content ok": 1}))

    def test_content_ok_on_a_prefix_is_not_real(self):
        res, m, _ = self.keyup_message_decoded(FAKE_RC_TRUNC="360")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"]), ("content ok on a prefix", False), c)
        self.assertEqual((c["checked_bytes"], c["payload_bytes"], c["checked_blocks"], c["payload_blocks"]),
                         (360, 540, 2, 3))
        self.assertEqual(c["data_minus_probe"], 0.014)
        self.assertNotIn("why", c)
        self.assertEqual((res["m110a"]["real"], res["m110a"]["content_verdicts"]), (0, {"content ok on a prefix": 1}))

    def test_content_prefix_with_a_failing_block_is_wrong(self):
        _, m, _ = self.keyup_message_decoded(FAKE_RC_TRUNC="360", FAKE_RC_ROWS="0.968,0.982;0.930,0.850")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["checked_bytes"]), ("content wrong", False, 360), c)

    def test_content_other_bytes_stay_a_mismatch(self):
        for env in ({"FAKE_RC_FLIP": "100"}, {"FAKE_RC_TRUNC": "360", "FAKE_RC_FLIP": "10"},
                    {"FAKE_RC_TRUNC": "360", "FAKE_RC_FLIP": "359"}, {"FAKE_RC_EXTEND": "180"}):
            _, m, _ = self.keyup_message_decoded(**env)
            c = m["content"]
            self.assertEqual((c["verdict"], c["why"], m["real"]),
                             ("not checked", "the check decoded other bytes than gale-rx did", False), env)
            self.assertNotIn("checked_bytes", c)

    def test_content_partial_last_block_is_not_real(self):
        # 450 B of 300L: two whole blocks of 180 B are compared, the last 90 B never are. Real means
        # every byte verified, so the message is not real; the first 359 B are (see
        # test_verified_bytes_by_verdict: byte 360 is also coded into the third block).
        res, m, _ = self.keyup_message_decoded(FAKE_M110A_BYTES="450")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"]), ("content ok on the whole blocks only", False), c)
        self.assertEqual((c["checked_bytes"], c["payload_bytes"], c["checked_blocks"], c["payload_blocks"],
                          c["partial_last_block_bytes"], c["verified_bytes"]), (360, 450, 2, 3, 90, 359))
        self.assertEqual((res["m110a"]["real"], res["m110a"]["content_verdicts"]),
                         (0, {"content ok on the whole blocks only": 1}))

    def test_content_unchecked_tail_with_wrong_bytes_is_not_real(self):
        # The reviewer's case A (candidate modem 59818c2, 300L, 15 dB, a -15 dB fade): 300 B, the one
        # whole block of 180 B fits, and the bytes from 185 on are wrong, all in the unchecked tail.
        # The check cannot see them, so the message must not be real.
        res, m, _ = self.keyup_message_decoded(FAKE_M110A_BYTES="300", FAKE_RC_ROWS="0.997,1.000")
        c = m["content"]
        self.assertEqual((m["real"], res["m110a"]["real"]), (False, 0), c)
        self.assertEqual((c["verdict"], c["checked_bytes"], c["payload_bytes"], c.get("verified_bytes")),
                         ("content ok on the whole blocks only", 180, 300, 179), c)

    # verified_bytes where not every block was judged: a byte counts only if all its coded bits are in
    # judged blocks. The K=7 code carries a data bit into the coded bits of its own step and the next 6,
    # so the last byte of a block is also coded into the next block. A 300L block holds 180 B, so k
    # judged blocks from the first verify 180 k - 1 B (none for k = 0), while checked_bytes is 180 k.
    def test_verified_bytes_by_verdict(self):
        _, m, _ = self.keyup_message_decoded()
        self.assertEqual((m["content"]["verified_bytes"], m["real"]), (540, True))
        _, m, _ = self.keyup_message_decoded(FAKE_RC_TRUNC="360")
        self.assertEqual((m["content"]["verified_bytes"], m["real"]), (359, False))
        _, m, _ = self.keyup_message_decoded(FAKE_RC_ROWS="0.968,0.982;0.930,0.850")
        self.assertEqual((m["content"]["verdict"], m["content"]["verified_bytes"], m["real"]), ("content wrong", 0, False))

    # The window check (modem fix/reencode-check-fade): new lines after the block lines.

    def test_window_check_real_with_tail_makes_every_byte_verified(self):
        # 450 B of 300L with eom=1: two whole blocks and one tail block, every one real.
        res, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="450", FAKE_RC_TAIL="1")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["checked_bytes"], c["verified_bytes"], c["tail"]),
                         ("content ok", True, 450, 450, "checked"), c)
        self.assertEqual([b["block"] for b in c["tail_blocks"]], [3])
        self.assertEqual(c["window_verdicts"], {"1": "real", "2": "real", "3": "real"})
        self.assertEqual(len(c["blocks"]), 2, "the tail is not counted among the whole blocks")

    def test_window_check_not_real_in_a_whole_block_is_wrong(self):
        # The block averages fit (data above probes); the window check finds far-off data symbols.
        _, m, _ = self.keyup_message_decoded(
            windowed=True, FAKE_RC_WINDOW=";NOT REAL: data symbols far off where the probes are not (bit errors)")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["verified_bytes"]), ("content wrong", False, 0), c)
        self.assertEqual(c["why"], "window check NOT REAL in block 2")
        self.assertEqual(c["data_minus_probe"], 0.014, "the block lines alone fit")

    def test_window_check_not_real_in_the_tail_is_wrong(self):
        _, m, _ = self.keyup_message_decoded(
            windowed=True, FAKE_M110A_BYTES="450", FAKE_RC_TAIL="1",
            FAKE_RC_WINDOW=";;NOT REAL: data symbols far off where the probes are not (bit errors)")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["why"]), ("content wrong", False, "window check NOT REAL in block 3"), c)

    def test_tail_not_checked_keeps_whole_blocks_only(self):
        res, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="450", FAKE_RC_TAIL="none")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["checked_bytes"], c["verified_bytes"], c["tail"]),
                         ("content ok on the whole blocks only", False, 360, 359, "not checked"), c)

    def test_tail_under_one_block_makes_it_real(self):
        # 100 B of 300L with eom=1: no whole block; the old "not checked (no whole block)" head, then the
        # tail check's own line and its one tail block.
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="100", FAKE_RC_TAIL="1")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["checked_bytes"], c["verified_bytes"], c["checked_blocks"]),
                         ("content ok", True, 100, 100, 0), c)
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="100", FAKE_RC_TAIL="none")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"]), ("not checked", False), c)
        self.assertTrue(c["why"].startswith("no block checked"), c["why"])

    NV = "NOT VERIFIABLE: a one-byte error would not show at this block's SNR"
    NR = "NOT REAL: data symbols far off where the probes are not (bit errors)"

    def test_not_verifiable_is_neither_real_nor_wrong(self):
        # 540 B, three whole blocks: real, NOT VERIFIABLE, real. The first block's first 179 B are verified.
        res, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_WINDOW=f"real;{self.NV};real")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["why"], c["verified_bytes"]),
                         ("content not verifiable", False, "window check NOT VERIFIABLE in block 2", 179), c)
        self.assertEqual(res["m110a"]["content_verdicts"], {"content not verifiable": 1})
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_WINDOW=f"{self.NV};real;{self.NV}")
        c = m["content"]
        self.assertEqual((c["verdict"], c["why"], c["verified_bytes"]),
                         ("content not verifiable", "window check NOT VERIFIABLE in block 1, 3", 0), c)

    def test_not_verifiable_in_the_tail_verifies_the_whole_blocks(self):
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="450", FAKE_RC_TAIL="1",
                                             FAKE_RC_WINDOW=f";;{self.NV}")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["why"], c["verified_bytes"]),
                         ("content not verifiable", False, "window check NOT VERIFIABLE in block 3", 359), c)

    def test_not_real_wins_over_not_verifiable(self):
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_WINDOW=f"{self.NV};{self.NR};real")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["why"], c["verified_bytes"]),
                         ("content wrong", False, "window check NOT REAL in block 2", 0), c)
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="450", FAKE_RC_TAIL="1",
                                             FAKE_RC_WINDOW=f"{self.NV};real;{self.NR}")
        self.assertEqual((m["content"]["verdict"], m["content"]["why"]), ("content wrong", "window check NOT REAL in block 3"))

    # Where the check prints window verdicts, they decide; the flat CONTENT_FIT rule (data agreement
    # 0.08 under the probes' in block 2 here) judges only a check with no window lines. The defect:
    # right bytes at high SNR, every window real, came out "content wrong" with no why.
    FLAT_FAIL = "0.968,0.982;0.930,0.850"

    def test_window_real_overrides_the_flat_fit(self):
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_ROWS=self.FLAT_FAIL)
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["verified_bytes"], c["data_minus_probe"]),
                         ("content ok", True, 540, -0.08), c)
        self.assertNotIn("why", c)
        # The same rows from a check with no window lines stay wrong.
        _, m, _ = self.keyup_message_decoded(FAKE_RC_ROWS=self.FLAT_FAIL)
        self.assertEqual((m["content"]["verdict"], m["real"]), ("content wrong", False))

    def test_window_real_with_flat_fail_on_a_prefix_or_whole_blocks_only(self):
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_ROWS=self.FLAT_FAIL, FAKE_RC_TRUNC="360")
        self.assertEqual((m["content"]["verdict"], m["real"], m["content"]["verified_bytes"]),
                         ("content ok on a prefix", False, 359), m["content"])
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_ROWS=self.FLAT_FAIL,
                                             FAKE_M110A_BYTES="450", FAKE_RC_TAIL="none")
        self.assertEqual((m["content"]["verdict"], m["real"], m["content"]["verified_bytes"]),
                         ("content ok on the whole blocks only", False, 359), m["content"])

    def test_window_real_overrides_the_flat_fit_in_the_tail(self):
        # The tail block's own rows fail the flat rule (0.08 under); its window verdict is real.
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="450", FAKE_RC_TAIL="1",
                                             FAKE_RC_TAIL_ROW="0.970,0.890")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["verified_bytes"], c["data_minus_probe"]),
                         ("content ok", True, 450, -0.08), c)
        # Block lines that cover the tail, failing the flat rule, every window real.
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_M110A_BYTES="100", FAKE_RC_TAIL="1",
                                             FAKE_RC_TAIL_ROW="0.970,0.890")
        self.assertEqual((m["content"]["verdict"], m["real"]), ("content ok", True), m["content"])

    def test_window_not_verifiable_overrides_the_flat_fit(self):
        # The 34-byte-wrong 2400S decode in the review: the flat rule alone called it wrong, its one
        # block's window verdict NOT VERIFIABLE. It is content not verifiable, and never real.
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_ROWS=self.FLAT_FAIL,
                                             FAKE_RC_WINDOW=f"real;{self.NV};real")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c.get("why"), c["verified_bytes"]),
                         ("content not verifiable", False, "window check NOT VERIFIABLE in block 2", 179), c)

    def test_window_not_real_with_flat_fail_is_wrong(self):
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_ROWS=self.FLAT_FAIL,
                                             FAKE_RC_WINDOW=f"real;{self.NR};{self.NV}")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"], c["why"], c["verified_bytes"]),
                         ("content wrong", False, "window check NOT REAL in block 2", 0), c)

    def test_unknown_window_verdict_fails_that_message(self):
        # Fail safe: a verdict word gale-rx does not know is never read as real, even on the only block.
        for env in ({"FAKE_RC_WINDOW": "real;MAYBE;real"}, {"FAKE_M110A_BYTES": "180", "FAKE_RC_WINDOW": "maybe real"},
                    {"FAKE_RC_WINDOW": "real;NOT VERIFIABLE;real"}, {"FAKE_RC_WINDOW": "NOT REAL"}):
            _, m, _ = self.keyup_message_decoded(windowed=True, **env)
            c = m["content"]
            self.assertEqual((c["verdict"], m["real"], c["why"]),
                             ("not checked", False, "check failed: its output for this message does not add up"), env)

    def test_the_last_bits_verdict_reaches_the_mark(self):
        """540 B are three whole 300L blocks, all "real": the last data bits decide, in the checker's words."""
        for word, verdict, why, verified, result, state in (
                ("NOT REAL: another ending fits the signal better (bit errors in the last data bits)",
                 "content wrong", "last bits check NOT REAL", 0, "content wrong", "wrong"),
                ("NOT VERIFIABLE: the last 12 data bits: another ending fits the signal nearly as well",
                 "content not verifiable", "last bits check NOT VERIFIABLE in the last 12 data bits", 538,
                 "UNVERIFIED", "part")):
            with self.subTest(word[:14]):
                _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_LAST=word)
                c = m["content"]
                self.assertEqual((c["verdict"], c.get("why"), c["verified_bytes"], c["last_bits_verdict"], m["real"]),
                                 (verdict, why, verified, word, False), c)
                got = gale_rx._cc.burst_result(1, c)[0]
                self.assertEqual((got, gale_rx.heard_check(got, c)["state"]), (result, state), c)
        # A check that says nothing about the last bits (an older script beside this gale-rx) verifies nothing.
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_LAST="omit")
        self.assertEqual((m["content"]["verdict"], m["real"]), ("not checked", False), m["content"])
        self.assertIn(gale_rx.CHECK_FAILED, m["content"]["why"])

    def test_blocks_that_hold_part_of_a_byte_are_counted_in_bits(self):
        """A 300S block holds 22.5 bytes: 45 B are two whole blocks, and 50 B are two and 5 B more."""
        for n, want in ((45, ("content ok", 45, 2, 2, None, 45)),
                        (50, ("content ok on the whole blocks only", 45, 2, 3, 5, 44))):
            with self.subTest(n):
                res, _, _ = self.burst_recording_decoded(FAKE_110A_MSG=f"300S,{n}")
                c = res["m110a"]["messages"][0]["content"]
                self.assertEqual((c["verdict"], c.get("checked_bytes"), c.get("checked_blocks"),
                                  c.get("payload_blocks"), c.get("partial_last_block_bytes"), c.get("verified_bytes")),
                                 want, c)

    def test_window_check_lines_that_do_not_add_up_fail_that_message(self):
        _, m, _ = self.keyup_message_decoded(windowed=True, FAKE_RC_WINDOW_SKIP="2")
        c = m["content"]
        self.assertEqual((c["verdict"], m["real"]), ("not checked", False), c)
        self.assertEqual(c["why"], "check failed: its output for this message does not add up")

    def test_window_check_per_message_in_one_copy(self):
        # The second message's NOT REAL does not touch the first.
        _, ms, _ = self.keyup_decoded(two=True, windowed=True, FAKE_RC_ROWS_MSG="2",
                                      FAKE_RC_WINDOW="NOT REAL: data below the probes over the block (bit errors)")
        self.assertEqual([(m["content"]["verdict"], m["real"]) for m in ms], [("content ok", True), ("content wrong", False)])
        _, ms, _ = self.keyup_decoded(two=True, windowed=True)
        self.assertEqual([(m["content"]["verdict"], m["real"]) for m in ms], [("content ok", True)] * 2)

    def test_content_check_after_a_recut_gets_the_full_copy(self):
        self.env["FAKE_RC"] = "noblock"
        res, cuts = self.long_message_decoded("truncated")
        with open(self.env["FAKE_RC_LOG"]) as f:
            runs = [json.loads(x) for x in f]
        m = [m for m in res["m110a"]["messages"] if m.get("success")][0]
        self.assertEqual([round(r["secs"], 1) for r in runs], [112.8], "the full copy, not the short one first tried")
        self.assertAlmostEqual(m["content"]["cut_s"][1] - m["content"]["cut_s"][0], 112.8, delta=0.05)
        self.assertIn("no block", m["content"]["why"])

    def test_content_check_at_the_decode_offset(self):
        # The station is 50 Hz off the dial: m110a_rx decodes only at offset 50, and so must the check.
        _, ms, runs = self.keyup_decoded(offsets="0,50", FAKE_M110A_NEED="10050.0")
        self.assertEqual([(m["bytes"], m["offset_hz"]) for m in ms], [(540, 50.0)])
        self.assertEqual((ms[0]["content"]["verdict"], ms[0]["real"]), ("content ok", True), ms[0]["content"])
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["argv"][runs[0]["argv"].index("--offset-hz") + 1], "50.0")

    def test_content_two_messages_in_one_copy(self):
        res, ms, runs = self.keyup_decoded(two=True)
        self.assertEqual([m["bytes"] for m in ms], [540, 540])
        self.assertNotEqual(ms[0]["payload_sha256"], ms[1]["payload_sha256"])
        self.assertEqual(len(runs), 1, "one check run for the copy, shared by its messages")
        self.assertEqual([(m["content"]["verdict"], m["real"]) for m in ms], [("content ok", True)] * 2)
        # each message gets its own rows: a failing block in the second one does not touch the first
        _, ms, _ = self.keyup_decoded(two=True, FAKE_RC_ROWS="0.968,0.982;0.930,0.850", FAKE_RC_ROWS_MSG="2")
        self.assertEqual([m["content"]["verdict"] for m in ms], ["content ok", "content wrong"])
        self.assertEqual([m["content"]["data_minus_probe"] for m in ms], [0.014, -0.08])

    def test_content_check_crash_fails_per_message(self):
        # The real check raises TypeError when no data start fits a whole block. Messages it printed
        # before the crash keep their verdict; the rest are "check failed", never "no message".
        _, ms, _ = self.keyup_decoded(two=True, FAKE_RC_CRASH="2")
        self.assertEqual((ms[0]["content"]["verdict"], ms[0]["real"]), ("content ok", True), ms[0]["content"])
        c = ms[1]["content"]
        self.assertEqual((c["verdict"], ms[1]["real"], c["exit"]), ("not checked", False, 1), c)
        self.assertTrue(c["why"].startswith("check failed: the check exited 1"), c["why"])
        _, ms, _ = self.keyup_decoded(two=True, FAKE_RC_CRASH="1")
        self.assertEqual([m["content"]["why"][:12] for m in ms], ["check failed"] * 2)
        self.assertEqual([m["real"] for m in ms], [False, False])

    def test_content_check_garbled_output_fails_that_message(self):
        _, ms, _ = self.keyup_decoded(two=True, FAKE_RC_GARBLE="1")
        c = ms[0]["content"]
        self.assertEqual((c["verdict"], ms[0]["real"]), ("not checked", False), c)
        self.assertEqual(c["why"], "check failed: its output for this message does not add up")
        self.assertEqual((ms[1]["content"]["verdict"], ms[1]["real"]), ("content ok", True))

    def long_message_decoded(self, short):
        """A 120 s recording with a 4 s burst at 7.3 s, the start of a message that the fake decodes
        whole only from a copy of 60 s or more; (results, m110a_rx copy lengths)."""
        import numpy as np
        import gale_flac
        self.conf(decode="yes")
        write(self.fakes["m110a_rx"], FAKE_M110A_CUT, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-23")
        os.makedirs(d, exist_ok=True)
        rate, secs, onset = 48000, 120.0, 7.3
        x = np.random.default_rng(1).normal(0, 30, int(rate * secs))
        k = np.arange(int(rate * onset), int(rate * (onset + 4)))
        x[k] += 8000 * np.sin(2 * np.pi * 1800 * k / rate)
        flac = os.path.join(d, "20261123T010100Z_net-MON0001Z.flac")
        w = gale_flac.FlacWriter(flac, rate, 1)
        w.write(np.round(x).astype("<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "net"}))
        env = dict(self.env, FAKE_CUT_NEED="60", FAKE_CUT_SHORT=short)
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(self.env["FAKE_M110A_LOG"]) as f:
            cuts = [round(json.loads(x)["secs"], 1) for x in f]
        return json.loads(pathlib.Path(flac[:-5] + ".results.json").read_text()), cuts

    def test_short_copy_with_a_truncated_success_is_decoded_again_whole(self):
        res, cuts = self.long_message_decoded("truncated")
        good = [m for m in res["m110a"]["messages"] if m.get("success")]
        self.assertEqual(len(good), 1)
        self.assertEqual((good[0]["payload_bytes"], good[0]["eom"]), (5, 1), "the full copy's decode, not the cut-short one")
        self.assertEqual(good[0]["payload_sha256"], __import__("hashlib").sha256(b"HELLO").hexdigest()[:16])
        c = next(c for c in res["m110a"]["candidates"] if c["decoded"])
        self.assertIs(c.get("recut"), True)
        self.assertIn(20.1, cuts, "the burst's copy was tried first")
        self.assertIn(112.8, cuts, "then the full copy, to the end of the recording")

    def test_candidates_inside_a_silent_copy_are_not_decoded_again(self):
        """Issue #27: a bursty band with no 110A. 29 bursts of 2 s every 5 s chain into one span; the
        first burst's copy runs past them all and m110a_rx sees nothing in it, so the 28 after it are
        skipped. A burst after a gap, too near that copy's end, gets its own copy."""
        import numpy as np
        import gale_flac
        self.conf(decode="yes")
        d = os.path.join(self.priv, "rec", "2026-11-23")
        os.makedirs(d, exist_ok=True)
        rate, secs = 48000, 200.0
        x = np.random.default_rng(3).normal(0, 30, int(rate * secs))
        for onset in [10.0 + 5 * k for k in range(29)] + [185.0]:
            k = np.arange(int(rate * onset), int(rate * (onset + 2)))
            x[k] += 8000 * np.sin(2 * np.pi * 1800 * k / rate)
        flac = os.path.join(d, "20261123T020000Z_park.flac")
        w = gale_flac.FlacWriter(flac, rate, 1)
        w.write(np.round(x).astype("<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        env = dict(self.env, FAKE_M110A_WINDOW="-1,-1")  # m110a_rx reports nothing in any copy
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(pathlib.Path(flac[:-5] + ".results.json").read_text())
        a = res["m110a"]
        self.assertEqual(a["skipped_in_silent_copy"], 28, a)
        self.assertEqual([round(c["t_s"]) for c in a["candidates"]], [10, 185], a["candidates"])
        with open(self.env["FAKE_M110A_LOG"]) as f:
            runs = [round(json.loads(x)["secs"], 1) for x in f]
        # The chunk pass (one 200 s chunk), then 5 offsets on each of the two copies.
        self.assertEqual(len(runs), 1 + 2 * 5, runs)

    def test_a_copy_that_shows_110a_skips_nothing(self):
        # The same bursts, with m110a_rx reporting a message in every copy: none is silent, so every
        # burst is decoded from its own copy, as before.
        import numpy as np
        import gale_flac
        self.conf(decode="yes", **{"m110a-offsets": "0"})
        write(self.fakes["m110a_rx"], FAKE_M110A_CUT, 0o755)
        d = os.path.join(self.priv, "rec", "2026-11-23")
        os.makedirs(d, exist_ok=True)
        rate, secs = 48000, 60.0
        x = np.random.default_rng(4).normal(0, 30, int(rate * secs))
        for onset in (10.0, 15.0, 20.0):
            k = np.arange(int(rate * onset), int(rate * (onset + 2)))
            x[k] += 8000 * np.sin(2 * np.pi * 1800 * k / rate)
        flac = os.path.join(d, "20261123T030000Z_park.flac")
        w = gale_flac.FlacWriter(flac, rate, 1)
        w.write(np.round(x).astype("<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        env = dict(self.env, FAKE_CUT_NEED="1000", FAKE_CUT_SHORT="nosuccess")
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        a = json.loads(pathlib.Path(flac[:-5] + ".results.json").read_text())["m110a"]
        self.assertEqual(a["skipped_in_silent_copy"], 0, a)
        self.assertEqual([round(c["t_s"]) for c in a["candidates"]], [10, 15, 20], a["candidates"])

    def test_short_copy_with_a_preamble_and_no_success_is_decoded_again_whole(self):
        # A busy net: the burst finder's floor sits at the signal, the copy is short, m110a_rx sees
        # the preamble but cannot finish the message.
        res, cuts = self.long_message_decoded("nosuccess")
        good = [m for m in res["m110a"]["messages"] if m.get("success")]
        self.assertEqual([(m["payload_bytes"], m["eom"]) for m in good], [(5, 1)])
        self.assertIn(112.8, cuts)

    def test_cut_before_preamble_payload_by_hash_only(self):
        import numpy as np
        import gale_flac
        self.conf(decode="yes")
        d = os.path.join(self.priv, "rec", "2026-11-23")
        os.makedirs(d)
        rate, secs, onset = 48000, 20.0, 7.3
        n = int(rate * secs)
        rng = np.random.default_rng(1)
        x = rng.normal(0, 30, n)
        k = np.arange(int(rate * onset), int(rate * (onset + 4)))
        x[k] += 8000 * np.sin(2 * np.pi * 1800 * k / rate)
        st = np.repeat(np.round(x).astype("<i2")[:, None], 2, axis=1)
        flac = os.path.join(d, "20261123T010100Z_net-MON0001Z.flac")
        w = gale_flac.FlacWriter(flac, rate, 2)
        w.write(st.tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "net"}))
        env = dict(self.env, FAKE_M110A_WINDOW=f"{secs - onset - 0.01},{secs - onset + 0.2}")
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(flac[:-5] + ".results.json") as f:
            text = f.read()
        res = json.loads(text)
        # A copy cut 0.1 s before the burst was decoded.
        with open(self.env["FAKE_M110A_LOG"]) as f:
            calls = [json.loads(x)["secs"] for x in f]
        self.assertTrue(any(abs(c - (secs - (onset - 0.1))) < 0.15 for c in calls), calls)
        m = res["m110a"]["messages"][0]
        self.assertEqual((m["mode"], m["success"], m["payload_bytes"]), ("600S", 1, 5))
        self.assertEqual(m["payload_sha256"], __import__("hashlib").sha256(b"HELLO").hexdigest()[:16])
        self.assertAlmostEqual(m["start_s"], onset, delta=0.15)
        self.assertNotIn("HELLO", text)
        self.assertNotIn("48454c4c4f", text)
        self.assertNotIn("WORLD", text)
        self.assertEqual(res["m110d"]["messages"][0]["payload_bytes"], 5)
        self.assertEqual(res["ale"]["hard"]["words"], 1)
        with open(self.env["FAKE_ALE_LOG"]) as f:
            # Hard and soft run at once, so in either order.
            self.assertEqual(sorted(json.loads(x) for x in f), [[], ["--soft"]], "net: ale-rx's own offset search")
        bins = sorted(f for f in os.listdir(d) if f.endswith(".bin"))
        self.assertEqual(len(bins), 2)
        for b in bins:
            self.assertEqual(os.stat(os.path.join(d, b)).st_mode & 0o777, 0o600)
        # The temporary 8 kHz WAV was removed by its exact path; nothing else is left in the work dir.
        self.assertEqual([f for f in os.listdir(self.env["GALE_RX_WORK"]) if f.endswith(".wav")], [])

    def park_recording(self, stamp, age_h):
        import numpy as np
        import gale_flac
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d, exist_ok=True)
        flac = os.path.join(d, f"{stamp}_park.flac")
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        old = time.time() - age_h * 3600
        os.utime(flac, (old, old))
        return flac

    def test_whole_file_passes_run_at_once_and_leave_nothing(self):
        slow = ('#!/usr/bin/env python3\nimport json, os, sys, time\nt0 = time.time()\ntime.sleep(1.5)\n'
                'open(os.environ["FAKE_ALE_LOG"], "a").write(json.dumps([t0, time.time()]) + "\\n")\n')
        write(self.fakes["ale-rx"], slow, 0o755)
        write(self.fakes["m110d_rx"], slow.replace("time.sleep(1.5)", "sys.stdin.buffer.read(); time.sleep(1.5)"), 0o755)
        self.conf()
        flac = self.park_recording("20261124T100000Z", 0)
        self.assertEqual(self.run_tool("decode", flac, timeout=120).returncode, 0)
        with open(self.env["FAKE_ALE_LOG"]) as f:
            spans = [json.loads(x) for x in f]
        self.assertEqual(len(spans), 3, "ALE hard, ALE soft and 110D")
        self.assertLess(max(a for a, _ in spans), min(b for _, b in spans), "the three passes overlapped")
        res = json.loads(pathlib.Path(flac[:-5] + ".results.json").read_text())
        self.assertEqual((res["ale"]["hard"]["exit"], res["ale"]["soft"]["exit"], res["m110d"]["exit"]), (0, 0, 0))
        self.assertEqual(os.listdir(self.env["GALE_RX_WORK"]), [], "pass outputs and the WAV removed")

    def test_park_gets_offset_0(self):
        self.conf()
        flac = self.park_recording("20261124T100000Z", 0)
        self.assertEqual(self.run_tool("decode", flac, timeout=120).returncode, 0)
        with open(self.env["FAKE_ALE_LOG"]) as f:
            self.assertEqual(sorted(json.loads(x) for x in f), [["--offsets", "0"], ["--soft", "--offsets", "0"]])

    def test_backlog_over_12h_skips_ale_on_park(self):
        self.radio = FakeFT897()
        self.conf(decode="yes")
        for i, age in enumerate((13, 1)):
            self.park_recording(f"20261124T0{i}0000Z", age)
        env = dict(self.env, GALE_RX_TEST_CLOCK="2026-11-24T12:00:00Z,1", FAKE_ARECORD_PLAN="busy")
        p = self.start_tool("run", env=env)
        end = time.monotonic() + 120
        while time.monotonic() < end and [e["event"] for e in self.log_events()].count("decode-done") < 2:
            time.sleep(0.2)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=30)
        ev = self.log_events()
        names = [e["event"] for e in ev]
        self.assertIn("decode-queue-status", names)
        st = next(e for e in ev if e["event"] == "decode-queue-status")
        self.assertEqual(st["count"], 2)
        self.assertGreater(st["oldest_h"], 12.9)
        self.assertIn("DECODE-BACKLOG-ALE-SKIPPED-ON-PARK", names)
        self.assertIn("decode-backlog-drained", names)
        self.assertFalse(os.path.exists(self.env["FAKE_ALE_LOG"]), "no ALE run during the backlog")
        res = [json.loads(pathlib.Path(x).read_text()) for x in self.private_files() if x.endswith(".results.json")]
        self.assertEqual(len(res), 2)
        self.assertTrue(all("skipped" in r["ale"]["hard"] for r in res))

    def test_decode_refuses_outside_private(self):
        self.conf()
        other = os.path.join(self.d, "x.flac")
        write(other, "")
        self.assertEqual(self.run_tool("decode", other).returncode, 2)

    def test_decode_of_a_recording_already_gone_is_one_skip_line(self):
        self.conf(decode="yes")
        d = os.path.join(self.priv, "rec", "2026-11-23")
        os.makedirs(d)
        p = self.run_tool("decode", os.path.join(d, "20261123T010100Z_park.flac"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([e["event"] for e in self.log_events()], ["decode-skip-gone"])
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(os.listdir(d), [])

    def test_recording_gone_during_its_decode_is_skipped_and_leaves_no_results(self):
        rm = os.path.join(self.d, "rm_flac.py")
        write(rm, "#!/usr/bin/env python3\nimport os\np = os.environ['FAKE_RM_FLAC']\n"
                  "if os.path.exists(p):\n    os.unlink(p)\n", 0o755)
        write(self.fakes["m110a_rx"], f"#!/bin/sh\nexec {sys.executable} -I {rm}\n", 0o755)
        flac = os.path.join(self.priv, "rec", "2026-11-23", "20261123T010100Z_net-MON0001Z.flac")
        self.conf(decode="yes")
        import numpy as np
        import gale_flac
        os.makedirs(os.path.dirname(flac))
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 4, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "net"}))
        p = self.run_tool("decode", flac, timeout=300, env=dict(self.env, FAKE_RM_FLAC=flac))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(flac))
        names = [e["event"] for e in self.log_events()]
        self.assertEqual(names, ["decode-skip-gone"])
        self.assertNotIn("Traceback", p.stderr)
        self.assertFalse(os.path.exists(flac[:-5] + ".results.json"), "no results for a FLAC that has gone")


class AppendixC(Base):
    """110B Appendix C: appc_rx in gale-rx's decode chain (the fake above; the real receiver is
    tested by its own appc_test and by tests/run_all.py's T8 row)."""

    burst_recording_decoded = Decode.burst_recording_decoded

    def test_only_a_clean_burst_is_received_and_kept(self):
        res, text, d = self.burst_recording_decoded(FAKE_APPC="two")
        a = res["appc"]
        self.assertEqual((a["exit"], a["detected"], a["received"]), (0, 2, 1))
        clean, junk = a["bursts"]
        self.assertEqual((clean["clean"], clean["mode"], clean["eom"], clean["block_snr_db"], clean["variant"]),
                         (True, "3200L", True, [24.0], 0))
        self.assertEqual(clean["payload_bytes"], len(b"APPC-CLEAN-PAYLOAD"))
        self.assertRegex(clean["payload_file"], r"\.appc\.\d+\.bin$")
        p = os.path.join(d, clean["payload_file"])
        with open(p, "rb") as f:
            self.assertEqual(f.read(), b"APPC-CLEAN-PAYLOAD")
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        # a burst that is not clean is reported, never kept, never received
        self.assertEqual((junk["clean"], junk["end_reason"]), (False, "signal_lost"))
        self.assertNotIn("payload_file", junk)
        self.assertFalse([f for f in os.listdir(d) if f.endswith(".bin") and "appc" in f and f != clean["payload_file"]])
        # results name no payload byte, and appc_rx's own files are gone from the work dir
        self.assertNotIn("APPC-CLEAN", text)
        self.assertNotIn("JUNK", text)
        self.assertNotIn("payload_file\": \"/", text)
        self.assertEqual(os.listdir(self.env["GALE_RX_WORK"]), [])

    def test_payload_outside_its_directory_is_not_read(self):
        res, text, d = self.burst_recording_decoded(FAKE_APPC="outside")
        b = res["appc"]["bursts"][0]
        self.assertEqual((b["clean"], res["appc"]["received"]), (True, 1))
        self.assertNotIn("payload_file", b)
        self.assertEqual(b.get("payload_note"), "payload file not in appc_rx's directory: not read")
        self.assertNotIn("OUTSIDE", text)

    def test_receiver_failure_is_reported_not_received(self):
        res, _, _ = self.burst_recording_decoded(FAKE_APPC="garbage")
        notes = res["appc"].pop("notes")
        self.assertEqual(res["appc"], {"exit": 2, "exits": [2], "ok": False, "not_covered_s": [[0.0, 20.0]],
                                       "bursts": [], "duplicates_dropped": 0, "lines_not_json": 1,
                                       "detected": 0, "received": 0})
        self.assertEqual(len(notes), 2)
        self.assertIn("did not exit 0", notes[0])
        self.assertEqual(notes[1], "1 appc_rx output line(s) not JSON: counted, not read")
        self.assertEqual(os.listdir(self.env["GALE_RX_WORK"]), [])

    # --- B1: a piece or a whole-file run that fails is never a full pass ---------------------------

    def pieces_decoded(self, piece="8", overlap="3", **env):
        self.conf(decode="yes", **{"appc-piece-s": piece, "appc-overlap-s": overlap})
        return self.burst_recording_decoded(keep_conf=True, **env)

    def test_piece_killed_by_a_signal_is_not_ok(self):
        res, _, _ = self.pieces_decoded(FAKE_APPC="pieces", FAKE_APPC_FAIL="kill", FAKE_APPC_FAIL_AT="5")
        a = res["appc"]
        self.assertEqual((a["exits"], a["exit"], a["ok"]), ([0, -9, 0, 0], -9, False))
        self.assertEqual(a["not_covered_s"], [[5.0, 13.0]])
        self.assertIn("did not exit 0", a["notes"][0])
        self.assertEqual(os.listdir(self.env["GALE_RX_WORK"]), [])

    def test_piece_that_exits_2_is_not_ok(self):
        res, _, _ = self.pieces_decoded(FAKE_APPC="pieces", FAKE_APPC_FAIL="exit2", FAKE_APPC_FAIL_AT="10")
        a = res["appc"]
        self.assertEqual((a["exits"], a["exit"], a["ok"]), ([0, 0, 2, 0], 2, False))
        self.assertEqual(a["not_covered_s"], [[10.0, 18.0]])
        self.assertEqual(os.listdir(self.env["GALE_RX_WORK"]), [])

    def test_whole_file_killed_by_a_signal_is_not_ok(self):
        res, _, _ = self.burst_recording_decoded(FAKE_APPC="two", FAKE_APPC_FAIL="kill")
        a = res["appc"]
        self.assertEqual((a["exits"], a["exit"], a["ok"], a["not_covered_s"]), ([-9], -9, False, [[0.0, 20.0]]))
        self.assertEqual((a["detected"], a["received"]), (2, 1), "what it printed before it died is still read")
        self.assertNotIn("pieces", a)

    def test_full_pass_is_ok(self):
        res, _, _ = self.pieces_decoded(FAKE_APPC="pieces")
        a = res["appc"]
        self.assertEqual((a["exits"], a["exit"], a["ok"], a["not_covered_s"], a["notes"]),
                         ([0, 0, 0, 0], 0, True, [], []))

    # --- a gap gets ONE automatic re-decode, never a loop ------------------------------------------

    def gap_events(self):
        return [(e["event"], e.get("spans")) for e in self.log_events()
                if e["event"] in ("decode-gap-kept", "decode-gap-requeued")]

    def test_gap_asks_for_one_redecode_then_is_kept(self):
        kill = dict(FAKE_APPC="pieces", FAKE_APPC_FAIL="kill", FAKE_APPC_FAIL_AT="5")
        res, _, d = self.pieces_decoded(**kill)
        self.assertEqual((res["appc"]["not_covered_s"], res["gap_redecode"]), ([[5.0, 13.0]], "pending"))
        flac = os.path.join(d, "20261123T010100Z_net-MON0001Z.flac")
        self.assertEqual(gale_rx.results_state(flac), "gap")
        self.assertEqual(self.gap_events(), [])
        # the re-decode leaves the same gap: kept, logged once with the spans, and settled
        res, _, _ = self.pieces_decoded(**kill)
        self.assertEqual(res["gap_redecode"], "done")
        self.assertEqual(gale_rx.results_state(flac), "done")
        self.assertEqual(self.gap_events(), [("decode-gap-kept", [[5.0, 13.0]])])
        # any later decode (by hand) stays done: never pending again
        res, _, _ = self.pieces_decoded(**kill)
        self.assertEqual(res["gap_redecode"], "done")
        self.assertEqual(len(self.gap_events()), 2)

    def test_gap_filled_by_the_redecode(self):
        res, _, d = self.pieces_decoded(FAKE_APPC="pieces", FAKE_APPC_FAIL="exit2", FAKE_APPC_FAIL_AT="10")
        self.assertEqual(res["gap_redecode"], "pending")
        res, _, _ = self.pieces_decoded(FAKE_APPC="pieces")
        self.assertEqual((res["appc"]["ok"], res["gap_redecode"]), (True, "done"))
        self.assertEqual(self.gap_events(), [], "no gap left: nothing to keep")

    def test_no_gap_no_redecode(self):
        res, _, d = self.pieces_decoded(FAKE_APPC="pieces")
        self.assertNotIn("gap_redecode", res)
        self.assertEqual(gale_rx.results_state(os.path.join(d, "20261123T010100Z_net-MON0001Z.flac")), "done")

    def test_worst_exit_by_severity(self):
        def run(rc):
            return (0.0, 1.0, rc, [], 0, False)
        for exits, worst in (([0, -9, 0], -9), ([0, 2, 0], 2), ([2, -15, 1], -15), ([0, 0], 0), ([1, 3], 3)):
            r = gale_rx.appc_result([run(rc) for rc in exits], None)
            self.assertEqual((r["exit"], r["ok"]), (worst, worst == 0), exits)

    # --- pieces: the step, the boundary and duplicates ------------------------------------------

    def test_file_exactly_piece_s_long_is_one_run(self):
        res, _, _ = self.pieces_decoded(piece="20", overlap="3", FAKE_APPC="two")
        self.assertNotIn("pieces", res["appc"])
        self.assertEqual(res["appc"]["exits"], [0])
        shutil.rmtree(os.path.join(self.priv, "rec"))
        res, _, _ = self.pieces_decoded(piece="19", overlap="3", FAKE_APPC="two")
        self.assertEqual(res["appc"]["pieces"], 2)

    def test_burst_on_a_piece_boundary_is_kept_once(self):
        # 8 s pieces overlapping by 3: piece 0 ends its share at 5 s, piece 5 starts there.
        for t in ("4.99", "5.0", "5.01", "5.6"):
            shutil.rmtree(os.path.join(self.priv, "rec"), ignore_errors=True)
            res, _, d = self.pieces_decoded(FAKE_APPC="at", FAKE_APPC_AT=t)
            a = res["appc"]
            self.assertEqual([b["start_s"] for b in a["bursts"]], [float(t)], t)
            self.assertEqual((a["detected"], a["received"]), (1, 1), t)
            self.assertEqual(len([f for f in os.listdir(d) if ".appc." in f and f.endswith(".bin")]), 1, t)

    def test_duplicate_across_pieces_keeps_the_better(self):
        # piece 0 sees it cut short at 5.2 s; piece 5 sees it whole, 0.3 s later
        res, _, d = self.pieces_decoded(FAKE_APPC="at", FAKE_APPC_AT="5.2:dirty0", FAKE_APPC_JITTER="0.3")
        a = res["appc"]
        self.assertEqual([(b["start_s"], b["clean"]) for b in a["bursts"]], [(5.5, True)])
        self.assertEqual((a["duplicates_dropped"], a["detected"], a["received"]), (1, 1, 1))
        self.assertEqual(len([f for f in os.listdir(d) if ".appc." in f and f.endswith(".bin")]), 1)

    def test_dedup_keeps_clean_over_dirty_either_order(self):
        clean = {"start_s": 3.0, "clean": True, "received": True, "eom": True, "_run": 0}
        dirty = {"start_s": 3.4, "clean": False, "received": False, "eom": False, "_run": 1}
        far = {"start_s": 4.5, "clean": False, "received": False, "_run": 1}
        for recs in ([clean, dirty, far], [dirty, clean, far]):
            kept, dropped = gale_rx.appc_dedup(recs)
            self.assertEqual((kept, dropped), ([clean, far], 1))
        dirty0 = dict(dirty, start_s=2.7, _run=0)
        kept, dropped = gale_rx.appc_dedup([clean | {"_run": 1}, dirty0])
        self.assertEqual((kept, dropped), ([clean | {"_run": 1}], 1), "the better one, from the later run")

    def test_dedup_never_within_one_run(self):
        a = {"start_s": 3.0, "clean": True, "received": True, "_run": 0}
        b = {"start_s": 3.5, "clean": False, "received": False, "_run": 0}
        self.assertEqual(gale_rx.appc_dedup([a, b]), ([a, b], 0))
        # the other run's copy of b still merges with one of them, never both
        c = {"start_s": 3.6, "clean": False, "received": False, "_run": 1}
        kept, dropped = gale_rx.appc_dedup([a, b, c])
        self.assertEqual((len(kept), dropped), (2, 1))

    def test_dedup_anchor_never_moves(self):
        # run 1's copy at 3.9 replaces run 0's at 3.0, but the group stays anchored at 3.0: run 2's
        # burst at 4.6 is 1.6 s from it, so it is a burst of its own (0.7 s from 3.9 would merge it).
        r0 = {"start_s": 3.0, "clean": False, "received": False, "_run": 0}
        r1 = {"start_s": 3.9, "clean": True, "received": True, "_run": 1}
        r2 = {"start_s": 4.6, "clean": True, "received": True, "_run": 2}
        self.assertEqual(gale_rx.appc_dedup([r0, r1, r2]), ([r1, r2], 1))

    # --- the pass never strands the work dir ----------------------------------------------------

    def in_process_pieces(self, t0):
        import numpy as np
        wd = os.path.join(self.d, "work")
        os.makedirs(wd)
        wav8 = os.path.join(wd, "gale-rx-abcdefgh.8k.wav")
        x = np.zeros(20 * 8000, dtype="<i2")
        return wd, lambda: gale_rx.appc_in_pieces(self.fakes["appc_rx"], wav8, x, [], t0, 8.0, 3.0)

    def test_piece_timeout_leaves_the_work_dir_empty(self):
        from unittest import mock
        wd, go = self.in_process_pieces(time.monotonic() - gale_rx.PASS_TIMEOUT_S)  # a 1 s wait
        with mock.patch.dict(os.environ, FAKE_APPC="sleep"):
            with self.assertRaises(subprocess.TimeoutExpired):
                go()
        self.assertEqual(os.listdir(wd), [])

    def test_piece_exception_leaves_the_work_dir_empty(self):
        from unittest import mock
        wd, go = self.in_process_pieces(time.monotonic())
        with mock.patch.dict(os.environ, FAKE_APPC="two"), \
                mock.patch.object(gale_rx, "appc_lines", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                go()
        self.assertEqual(os.listdir(wd), [])

    # --- notes ------------------------------------------------------------------------------------

    def test_payload_write_failed_is_not_received(self):
        res, _, d = self.burst_recording_decoded(FAKE_APPC="nowrite")
        a = res["appc"]
        b = a["bursts"][0]
        self.assertEqual((b["clean"], b["received"], b["payload_note"]), (True, False, "payload write failed"))
        self.assertEqual((a["detected"], a["received"]), (1, 0))
        self.assertIn("1 clean burst(s) whose payload write failed: not counted as received", a["notes"])
        self.assertEqual((a["exits"], a["ok"]), ([0], False))
        self.assertFalse([f for f in os.listdir(d) if ".appc." in f])

    def test_empty_payload_is_not_received(self):
        res, _, d = self.burst_recording_decoded(FAKE_APPC="empty")
        b = res["appc"]["bursts"][0]
        self.assertEqual((b["clean"], b["received"], b["payload_note"]), (True, False, "payload empty"))
        self.assertEqual(res["appc"]["received"], 0)
        self.assertFalse([f for f in os.listdir(d) if ".appc." in f])

    def test_line_not_json_is_not_ok(self):
        res, _, _ = self.burst_recording_decoded(FAKE_APPC="badline")
        a = res["appc"]
        self.assertEqual((a["exits"], a["ok"], a["lines_not_json"], a["received"]), ([0], False, 1, 1))

    def test_burst_cap_is_noted(self):
        res, _, _ = self.burst_recording_decoded(FAKE_APPC="cap")
        self.assertTrue([n for n in res["appc"]["notes"] if "cap of 1000 bursts over 0.0-20.0 s" in n])
        self.assertEqual((res["appc"]["exits"], res["appc"]["ok"]), ([0], False))
        res = gale_rx.appc_result([(0.0, 1.0, 0, [], 0, False)], None)
        self.assertEqual(res["notes"], [])

    # --- configuration ------------------------------------------------------------------------------

    def test_piece_and_overlap_refused_without_the_value(self):
        d = os.path.join(self.priv, "rec", "2026-11-23")
        flac = os.path.join(d, "20261123T010100Z_park.flac")
        write(flac, "not audio")
        env = dict(self.env)
        env.pop("GALE_RX_TEST_APPC_MIN_STEP_S")  # the real minimum step, 60 s
        why = "appc-overlap-s over 0 and appc-piece-s at least 60 s more than appc-overlap-s"
        for piece, overlap in (("555", "555"), ("555", "777"), ("555", "0"), ("555", "-3"), ("555", "nan"),
                               ("inf", "3"), ("555", "abc"), ("0", "-1"), ("8", "3"), ("1859", "1800"),
                               ("1799.5", "1740")):
            self.conf(decode="yes", **{"appc-piece-s": piece, "appc-overlap-s": overlap})
            p = self.run_tool("decode", flac, timeout=60, env=env)
            self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, (piece, overlap))
            ev = [e for e in self.log_events() if e["event"] == "refused"][-1]
            self.assertIn(why, ev["error"])
            for v in (piece, overlap):
                self.assertNotIn(v, ev["error"].replace(why, ""))
            p = self.run_tool("run", timeout=30, env=env)
            self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, (piece, overlap))
            self.assertIn(why, p.stderr)
        self.assertFalse(os.path.exists(flac[:-5] + ".results.json"))
        for piece, overlap in (("1800", "600"), ("1860", "1800"), ("61", "1")):  # the defaults; a 60 s step
            gale_rx.check_appc({"appc-piece-s": piece, "appc-overlap-s": overlap})

    # --- leftovers of a decoder killed hard ---------------------------------------------------------

    def test_dead_decoders_leftovers_swept_and_nothing_else(self):
        wd = self.env["GALE_RX_WORK"]
        os.makedirs(wd)
        dead = "gale-rx-dead_123.8k.wav"
        mine = [dead, f"{dead}.hard.out", f"{dead}.appc.out", f"{dead}.appc-1800.wav", f"{dead}.appc-1800.wav.out"]
        for n in mine:
            write(os.path.join(wd, n), "x")
        for dd in (f"{dead}.appc.d", f"{dead}.appc-1800.wav.appc.d"):
            write(os.path.join(wd, dd, "x_b000_3200L.bin"), "x")
        others = ["cut_1.wav", "gale-rx-dead_123.8k.wav.bak", "other.appc.d/keep.bin", "tmpab12.cf32"]
        for n in others:
            write(os.path.join(wd, n), "x")
        self.burst_recording_decoded(FAKE_APPC="two")
        left = sorted(os.path.relpath(os.path.join(r, f), wd) for r, _, fs in os.walk(wd) for f in fs)
        self.assertEqual(left, sorted(others))

    def test_sweep_never_follows_a_symlink(self):
        wd = os.path.join(self.d, "work")
        os.makedirs(wd)
        target = os.path.join(self.d, "elsewhere")
        write(os.path.join(target, "keep.bin"), "kept")
        flac = os.path.join(self.d, "rec.flac")
        write(flac, "FLAC")
        os.symlink(target, os.path.join(wd, "gale-rx-aaaaaaaa.8k.wav.appc.d"))
        os.symlink(flac, os.path.join(wd, "gale-rx-bbbbbbbb.8k.wav"))
        os.symlink(target, os.path.join(wd, "gale-rx-cccccccc.8k.wav.appc-60.wav"))
        gale_rx.sweep_work(wd)
        self.assertEqual(os.listdir(wd), [], "the links go")
        self.assertEqual(pathlib.Path(target, "keep.bin").read_text(), "kept")
        self.assertEqual(pathlib.Path(flac).read_text(), "FLAC")

    def test_sweep_never_recurses(self):
        wd = os.path.join(self.d, "work")
        pd = os.path.join(wd, "gale-rx-aaaaaaaa.8k.wav.appc.d")
        write(os.path.join(pd, "x_b000_3200L.bin"), "x")
        write(os.path.join(pd, "sub", "inner.bin"), "inner")
        outside = os.path.join(self.d, "outside")
        write(os.path.join(outside, "o.bin"), "o")
        os.symlink(outside, os.path.join(pd, "link"))
        gale_rx.sweep_work(wd)
        self.assertEqual(sorted(os.listdir(pd)), ["sub"], "its files and the link go; the directory in it stays")
        self.assertEqual(pathlib.Path(pd, "sub", "inner.bin").read_text(), "inner")
        self.assertEqual(pathlib.Path(outside, "o.bin").read_text(), "o")

    def test_sweep_skips_what_it_cannot_remove_and_never_raises(self):
        from unittest import mock
        wd = os.path.join(self.d, "work")
        for n in ("gale-rx-aaaaaaaa.8k.wav", "gale-rx-bbbbbbbb.8k.wav"):
            write(os.path.join(wd, n), "x")
        real, events = os.unlink, []

        def unlink(p, *a, **k):
            if p.endswith("aaaaaaaa.8k.wav"):
                raise PermissionError(13, "denied", p)
            return real(p, *a, **k)
        with mock.patch.object(gale_rx.os, "unlink", side_effect=unlink):
            gale_rx.sweep_work(wd, lambda ev, **kw: events.append((ev, kw)))
        self.assertEqual(os.listdir(wd), ["gale-rx-aaaaaaaa.8k.wav"])
        self.assertEqual(events, [("work-sweep-skipped", {"what": "decoder file", "error": "PermissionError"})])
        gale_rx.sweep_work(os.path.join(self.d, "no-such-dir"), lambda ev, **kw: events.append(ev))
        self.assertEqual(events[-1], "work-sweep-skipped")

    def test_stale_payloads_cleared_before_a_retry(self):
        d = os.path.join(self.priv, "rec", "2026-11-23")
        stem = "20261123T010100Z_net-MON0001Z"
        for n in (".appc.7.bin", ".m110a.9.bin", ".m110d.4.bin"):
            write(os.path.join(d, stem + n), "stale")
        write(os.path.join(d, stem + "-2.appc.7.bin"), "another set")
        write(os.path.join(d, stem + ".appc.notanumber.bin"), "not ours")
        write(os.path.join(d, stem + ".appc.1.bin.x"), "decoy")
        res, _, _ = self.burst_recording_decoded(FAKE_APPC="two")
        named = gale_rx.referenced_payloads(res)
        bins = {f for f in os.listdir(d) if f.startswith(stem + ".") and f.endswith(".bin")}
        self.assertEqual(bins, named | {stem + ".appc.notanumber.bin"})
        self.assertEqual(pathlib.Path(d, stem + ".appc.1.bin.x").read_text(), "decoy")
        self.assertTrue(os.path.exists(os.path.join(d, stem + "-2.appc.7.bin")))

    def test_redecode_keeps_the_payloads_the_current_results_name(self):
        # A decode by hand over a recording that has results: the payloads those results name
        # survive byte for byte (numbers this decode does not reach); one they do not name goes.
        d = os.path.join(self.priv, "rec", "2026-11-23")
        stem = "20261123T010100Z_net-MON0001Z"
        old = {stem + ".appc.7.bin": b"OLD-APPC", stem + ".m110a.9.bin": b"OLD-110A"}
        for n, data in old.items():
            os.makedirs(d, exist_ok=True)
            pathlib.Path(d, n).write_bytes(data)
        pathlib.Path(d, stem + ".m110d.8.bin").write_bytes(b"STALE")
        write(os.path.join(d, stem + ".results.json"), json.dumps(
            {"m110a": {"messages": [{"payload_file": stem + ".m110a.9.bin"}]},
             "appc": {"bursts": [{"payload_file": stem + ".appc.7.bin"}]}}))
        res, _, _ = self.burst_recording_decoded(FAKE_APPC="two")
        for n, data in old.items():
            self.assertEqual(pathlib.Path(d, n).read_bytes(), data, n)
        self.assertFalse(os.path.exists(os.path.join(d, stem + ".m110d.8.bin")), "the pre-clear ran")
        for n in gale_rx.referenced_payloads(res):
            self.assertTrue(os.path.exists(os.path.join(d, n)), n)

    def test_unreadable_results_clear_nothing(self):
        d = os.path.join(self.priv, "rec", "2026-11-23")
        stem = "20261123T010100Z_net-MON0001Z"
        os.makedirs(d, exist_ok=True)
        pathlib.Path(d, stem + ".appc.7.bin").write_bytes(b"MAYBE-NAMED")
        write(os.path.join(d, stem + ".results.json"), "{not json")
        self.burst_recording_decoded(FAKE_APPC="two")
        self.assertEqual(pathlib.Path(d, stem + ".appc.7.bin").read_bytes(), b"MAYBE-NAMED")
        ev = [e for e in self.log_events() if e["event"] == "payload-clear-skipped"]
        self.assertEqual([(e["file"], e["why"]) for e in ev], [(stem + ".flac", "results unreadable")])
        self.assertEqual(gale_rx.current_payloads(os.path.join(d, "no-such-recording")), set(), "missing: none named")

    def test_post_clear_removes_only_this_decodes_dropped_payloads(self):
        d = os.path.join(self.d, "set")
        os.makedirs(d)
        mine = [os.path.join(d, n) for n in ("S.m110a.1.bin", "S.m110a.2.bin")]
        for p in mine + [os.path.join(d, "S.appc.5.bin")]:
            write(p, "x")
        gale_rx.drop_unnamed(mine, {"m110a": {"messages": [{"payload_file": "S.m110a.1.bin"}]}})
        self.assertEqual(sorted(os.listdir(d)), ["S.appc.5.bin", "S.m110a.1.bin"])

    def test_payloads_the_current_results_name_are_kept_at_start(self):
        d = os.path.join(self.d, "set")
        os.makedirs(d)
        base = os.path.join(d, "S")
        for n in ("S.appc.1.bin", "S.appc.2.bin", "S.m110a.3.bin"):
            write(os.path.join(d, n), "x")
        current = gale_rx.referenced_payloads({"m110a": {"messages": [{"payload_file": "S.m110a.3.bin"}]},
                                               "appc": {"bursts": [{"payload_file": "S.appc.1.bin"}]}})
        gale_rx.clear_payloads(base, current)
        self.assertEqual(sorted(os.listdir(d)), ["S.appc.1.bin", "S.m110a.3.bin"])

    def test_long_recording_in_pieces(self):
        # 20 s with 8 s pieces overlapping by 3: pieces at 0, 5, 10 and 15 s. A burst starting in a
        # piece's overlap (6 s into it) is left to the next piece; the last piece keeps everything.
        self.conf(decode="yes", **{"appc-piece-s": "8", "appc-overlap-s": "3"})
        res, text, d = self.burst_recording_decoded(FAKE_APPC="pieces", keep_conf=True)
        a = res["appc"]
        self.assertEqual((a["pieces"], a["piece_s"], a["overlap_s"], a["exits"], a["ok"]), (4, 8.0, 3.0, [0, 0, 0, 0], True))
        self.assertEqual([(b["start_s"], b["clean"]) for b in a["bursts"]],
                         [(1.0, True), (6.0, True), (11.0, True), (16.0, True), (21.0, False)])
        self.assertEqual((a["detected"], a["received"]), (5, 4))
        kept = sorted(f for f in os.listdir(d) if ".appc." in f and f.endswith(".bin"))
        self.assertEqual(len(kept), 4)
        self.assertNotIn("PIECE-PAYLOAD", text)
        self.assertEqual(os.listdir(self.env["GALE_RX_WORK"]), [])

    def test_no_receiver_no_pass(self):
        os.unlink(self.fakes["appc_rx"])
        res, _, _ = self.burst_recording_decoded()
        self.assertEqual(res["appc"], {"missing": True})

    def test_check_lists_the_receiver(self):
        self.conf()
        p = self.run_tool("check")
        out = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIs(out["decoders"]["appc_rx"], True)

    def check_radio_mode(self, **kw):
        self.conf(**kw)
        out = json.loads(self.run_tool("check").stdout.strip().splitlines()[-1])
        return out["radio_mode"]

    def test_check_counts_the_table_of_record_when_it_is_in_force(self):
        """The retired channel-plan names one row count and the table of record another: check
        counts the controller's (the table of record) and says so."""
        cdir = os.path.join(self.d, "channels")
        os.makedirs(cdir)
        os.chmod(cdir, 0o755)
        rows = [{"label": n, "dial_hz": hz, "mode": "USB"} for n, hz, svc in BASE_ROWS if svc == SVC_A][:2]
        write(os.path.join(cdir, SVC_A + ".json"), json.dumps({"version": 1, "service": SVC_A, "channels": rows}), 0o644)
        rm = self.check_radio_mode(**{"channels-dir": cdir})
        self.assertEqual(rm["channel_table_rows"], 2)
        self.assertEqual(rm["usb_rows_with_a_table"], 2)
        self.assertEqual(rm["channel_table_counted"], "channel table of record")
        self.assertNotEqual(rm["channel_table_rows"], len(BASE_ROWS))

    def test_check_counts_the_fallback_only_without_the_table_of_record(self):
        rm = self.check_radio_mode(**{"channels-dir": os.path.join(self.d, "none")})
        self.assertEqual(rm["channel_table_rows"], len(BASE_ROWS))
        self.assertEqual(rm["channel_table_counted"], "retired channel-plan fallback")
        write(self.host_conf, f"outbox = {self.outbox}\n", 0o644)
        rm = self.check_radio_mode(**{"channels-dir": os.path.join(self.d, "none")})
        self.assertEqual(rm["channel_table_rows"], 0)
        self.assertTrue(rm["channel_table_counted"].startswith("none"))


# ---- v0.2 phase 1: the data store, CAPTURE.modems.json, the RX event log -------------------------

import hashlib  # noqa: E402
import content_check  # noqa: E402
import rx_events  # noqa: E402

FREQ_UNIT = re.compile(r"\d\s*[kKmM]?Hz", re.I)  # a value with a frequency unit (rx_events.FREQ_RE)
STEM = "20261123T010100Z_net-MON0001Z"


def core_takes(listing, d):
    """What the core's reader takes from a CAPTURE.modems.json (phoenix_nest_mars
    src/appliance-core/src/greybeard_modem.cpp, GreybeardModem::handle_listing, at 0fb6c5b): from
    "verdicts", every entry with a payload file, unless its payload_kind holds "harris"; the file
    must sit beside the listing under a plain name, at its payload_bytes and sha256. Returns
    [(waveform, bytes)] it would hand on, and the reasons it would skip any."""
    taken, skipped = [], []
    entries = [e for e in listing.get("verdicts", []) if isinstance(e, dict)]
    for e in entries:
        f = next((e[k] for k in ("payload_file", "file", "name", "path", "bin") if k in e), None)
        if e.get("waveform") and f is None:
            continue
        if "harris" in str(e.get("payload_kind", "")):
            continue
        if not isinstance(f, str) or "/" in f or f in (".", ".."):
            skipped.append("no plain file name")
            continue
        try:
            data = open(os.path.join(d, f), "rb").read()
        except OSError:
            skipped.append("missing")
            continue
        n = next((e[k] for k in ("payload_bytes", "bytes", "size", "byte_count", "length") if k in e), None)
        h = next((e[k] for k in ("sha256", "sha_256", "digest") if k in e), None)
        if (isinstance(n, (int, float)) and len(data) != n) or (isinstance(h, str) and hashlib.sha256(data).hexdigest() != h):
            skipped.append("wrong size or digest")
            continue
        taken.append((str(e.get("waveform", "")).upper(), data))
    return taken, skipped


class Store(Base):
    """Recording local-first: every recording, sidecar, result and payload is written in the
    buffer, decoded there, and moved to the data store by the mover (flush-buffer, a child) once
    closed, decoded and settled, sha256-verified on the store's pinned st_dev; then its
    CAPTURE.modems.json is published from the store copy. The recorder's loop never touches the
    store: it probes it in a child and writes live event lines through a child. Events are on
    (events = yes) in every test here."""

    run_for = Recorder.run_for

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()
        self.store = os.path.join(self.d, "store")
        # The store's TERMINAL folder is the station's (gale-rx never makes a folder above rx897).
        os.makedirs(os.path.join(self.store, "greybeard-ale", "testterm"))
        self.rx897 = os.path.join(self.store, "greybeard-ale", "testterm", "rx897")
        self.env["GALE_RX_TEST_STORE_USABLE"] = "1"
        self.addCleanup(self.kill_test_children)

    def kill_test_children(self):
        """This test's own stuck children (probes, movers), by their exact private path."""
        for cmd in ("store-probe", "flush-buffer"):
            p = subprocess.run(["pkill", "-KILL", "-f", "--", f"--private {self.priv} --test-fakes {cmd}"],
                               capture_output=True)
            self.assertIn(p.returncode, (0, 1))

    def conf(self, **kw):
        kw.setdefault("events", "yes")
        super().conf(**kw)

    # -- helpers
    def events(self, where=None):
        out = []
        for root in [where] if where else [os.path.join(self.store, "greybeard-ale", "testterm", "modem-rx"),
                                           os.path.join(self.priv, "modem-rx")]:
            if os.path.isdir(root):
                for n in sorted(os.listdir(root)):
                    with open(os.path.join(root, n)) as f:
                        out += [json.loads(x) for x in f if x.strip()]
        return out

    def store_files(self):
        out = []
        for root, _, files in os.walk(self.store):
            out += [os.path.join(root, f) for f in files]
        return out

    def make_recording(self, d, stem=STEM, kind="net", secs=20.0, onset=7.3, closed=True):
        import numpy as np
        import gale_flac
        os.makedirs(d, exist_ok=True)
        rate = 48000
        x = np.random.default_rng(1).normal(0, 30, int(rate * secs))
        k = np.arange(int(rate * onset), int(rate * min(secs, onset + 4)))
        x[k] += 8000 * np.sin(2 * np.pi * 1800 * k / rate)
        flac = os.path.join(d, stem + ".flac")
        w = gale_flac.FlacWriter(flac, rate, 1)
        w.write(np.round(x).astype("<i2").tobytes())
        w.close()
        side = {"closed": closed, "kind": kind, "file": stem + ".flac", "seconds": secs,
                "start_utc": "2026-11-23T01:01:00.000Z"}
        if kind == "net":
            side.update(plan="pnet", channel_index=2)
        write(flac[:-5] + ".json", json.dumps(side))
        return flac

    def age(self, d, secs=3600):
        for n in os.listdir(d):
            os.utime(os.path.join(d, n), (time.time() - secs,) * 2)

    def decode(self, flac, **env_extra):
        self.conf(decode="yes", **{"m110a-offsets": "0"})
        env = dict(self.env, FAKE_M110A_WINDOW=f"{20.0 - 7.3 - 0.01},{20.0 - 7.3 + 0.2}", **env_extra)
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(pathlib.Path(flac[:-5] + ".results.json").read_text())

    def assert_private(self, top):
        for root, dirs, files in os.walk(top):
            self.assertEqual(os.stat(root).st_mode & 0o777, 0o700, root)
            for f in files:
                self.assertEqual(os.stat(os.path.join(root, f)).st_mode & 0o777, 0o600, f)
                self.assertEqual(os.stat(os.path.join(root, f)).st_uid, os.getuid())

    def assert_no_frequency_written(self, extra=()):
        """No file gale-rx writes (the store, the buffer, the private log and event fallback) holds a
        value with Hz, kHz or MHz or a test frequency; no event names a recording file."""
        texts = list(extra)
        for p in self.store_files() + self.private_files():
            if "/schedule" in p or p.endswith((".flac", ".bin", "park.txt", "gale-rx.conf")):
                continue
            if os.path.basename(p).startswith("words-") and p.endswith(".jsonl"):
                continue  # a service's word log: its rows carry khz, as the scanner's do (the core reads it)
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read()
            self.assertIsNone(FREQ_UNIT.search(text), f"a frequency unit in {os.path.relpath(p, self.d)}")
            texts.append((p, text))
        self.assert_no_frequency(texts)
        for ev in self.events():
            rx_events.validate(ev)
            line = json.dumps(ev)
            self.assertNotRegex(line, r"\.(flac|wav|bin|json)\b", "an event names a file")
            self.assertNotIn("_net-", line)
            self.assertNotIn("_park", line)

    def wait(self, cond, timeout=60):
        end = time.monotonic() + timeout
        while not cond() and time.monotonic() < end:
            time.sleep(0.2)
        return cond()

    def in_process(self, **conf):
        gale_rx.FAKES = True
        c = dict(gale_rx.DEFAULTS, store=self.store, terminal="testterm", **{"min-free-gb": "0"})
        c.update(conf)
        return c

    def mounted(self):
        """The mount-point test only (GALE_RX_TEST_STORE_USABLE) for an in-process call; st_dev,
        folders and files are real."""
        os.environ["GALE_RX_TEST_STORE_USABLE"] = "1"
        self.addCleanup(os.environ.pop, "GALE_RX_TEST_STORE_USABLE", None)

    def buffered_set(self, day="2026-11-20", stem="20261120T010100Z_park", results=True, closed=True, age=3600):
        d = os.path.join(self.priv, "rec", day)
        flac = self.make_recording(d, stem, kind="park", secs=3.0, onset=1.0, closed=closed)
        files = {stem + ".flac": None, stem + ".json": None}
        if results:
            write(os.path.join(d, stem + ".results.json"), json.dumps({"file": stem + ".flac", "m110a": {"messages": []}}))
            write(os.path.join(d, stem + ".ale-hard.jsonl"), "")
            files.update({stem + ".results.json": None, stem + ".ale-hard.jsonl": None})
        for n in files:
            files[n] = hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest()
            t = time.time() - age  # written this long ago (a FLAC under FLUSH_SETTLE_S stays)
            os.utime(os.path.join(d, n), (t, t))
        return d, flac, files

    def decoded_and_moved(self, **env):
        """A net recording in the buffer, decoded there, then moved by flush-buffer: (results, the
        store's listing, captures/)."""
        d = os.path.join(self.priv, "rec", "2026-11-23")
        flac = self.make_recording(d)
        res = self.decode(flac, FAKE_APPC="two", **env)
        self.assertFalse(os.path.exists(os.path.join(self.rx897, "captures")), "nothing published by the decode")
        self.age(d)
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(flac), "moved")
        cap = os.path.join(self.rx897, "captures")
        listing = json.loads(pathlib.Path(cap, STEM + ".modems.json").read_text())
        return res, listing, cap

    # -- local first, end to end
    def test_record_local_decode_move_publish_end_to_end(self):
        """Through the recorder: recordings are written in the buffer only; a closed net recording
        is decoded there, moved once settled, and its listing is published from the store copy.
        follow goes to the store's event log, written by a child."""
        self.env["GALE_RX_TEST_FLUSH_SETTLE_S"] = "0"
        cap = os.path.join(self.rx897, "captures")
        self.run_for(0, until=lambda: os.path.isdir(cap) and any(n.endswith(".modems.json") for n in os.listdir(cap)),
                     timeout=180, after=0.5, decode="yes", **{"store-check-s": "1", "m110a-offsets": "0"})
        flacs = [p for p in self.store_files() if p.endswith(".flac")]
        self.assertTrue(flacs, "a decoded recording landed on the store")
        for p in flacs:
            self.assertTrue(os.path.exists(p[:-5] + ".results.json"), "only decoded sets move")
        log = self.log_events()
        opens = [e for e in log if e["event"] == "segment-open"]
        self.assertTrue(opens and all("store" not in e for e in opens))
        self.assertIn("store-usable", [e["event"] for e in log])
        self.assert_private(self.rx897)
        listing = [n for n in os.listdir(cap) if n.endswith(".modems.json")][0]
        self.assertIn(json.loads(pathlib.Path(cap, listing).read_text())["capture"],
                      [os.path.basename(p) for p in flacs])
        f = [e for e in self.events(os.path.join(self.store, "greybeard-ale", "testterm", "modem-rx"))
             if e["event"] == "follow"]
        self.assertEqual([(e["stream"], e["src"]) for e in f], [("ft897d:pnet:2", "live")])
        self.assert_no_frequency_written()

    def test_store_unusable_waits_in_the_buffer(self):
        self.env["GALE_RX_TEST_STORE_USABLE"] = "0"
        self.run_for(0, until=lambda: any(e["event"] == "follow" for e in self.events(os.path.join(self.priv, "modem-rx"))),
                     after=0.5)
        self.assertFalse(self.store_files() and [p for p in self.store_files() if p.endswith(".flac")])
        self.assertTrue([p for p in self.private_files() if "/rec/" in p and p.endswith(".flac")])
        self.assertIn("STORE-UNUSABLE", [e["event"] for e in self.log_events()])
        self.assertEqual([e["event"] for e in self.events(os.path.join(self.priv, "modem-rx"))], ["follow"])

    def test_lost_when_the_audio_fails_during_a_net(self):
        self.env["FAKE_ARECORD_PLAN"] = "die@2,ok"
        self.run_for(0, clock="2026-11-23T00:10:00Z,1", until=lambda: any(e["event"] == "lost" for e in self.events()),
                     after=0.5)
        ev = [(e["event"], e["stream"]) for e in self.events()]
        self.assertEqual(ev[:2], [("follow", "ft897d:pnet:2"), ("lost", "ft897d:pnet:2")])
        lost = [e for e in self.events() if e["event"] == "lost"][0]
        self.assertIn("audio capture ended", lost["why"])
        self.assert_no_frequency_written()

    # -- the mover
    def test_buffer_moves_to_the_store_verified_and_unlinked(self):
        self.conf()
        d, flac, files = self.buffered_set()
        keep_d, keep_flac, keep_files = self.buffered_set(stem="20261120T020100Z_park")
        p = self.run_tool("flush-buffer", "--keep", keep_flac)
        self.assertEqual(p.returncode, 0, p.stderr)
        dst = os.path.join(self.rx897, "rec", "2026-11-20")
        for n, sha in files.items():
            self.assertFalse(os.path.lexists(os.path.join(d, n)), "unlinked in the buffer")
            self.assertEqual(hashlib.sha256(open(os.path.join(dst, n), "rb").read()).hexdigest(), sha)
        for n in keep_files:
            self.assertTrue(os.path.exists(os.path.join(keep_d, n)), "a kept recording stays")
            self.assertFalse(os.path.exists(os.path.join(dst, n)))
        self.assert_private(self.rx897)
        log = self.log_events()
        self.assertEqual(sum(e["event"] == "buffer-copy-verified" for e in log), len(files))
        self.assertEqual([e["count"] for e in log if e["event"] == "buffer-set-moved"], [len(files)])
        for e in log:
            if e["event"].startswith("buffer-"):
                self.assertNotIn("201001Z", json.dumps(e), "a move is logged without file names")
        self.assertTrue(os.path.exists(os.path.join(self.rx897, "captures", "20261120T010100Z_park.modems.json")))

    def table_with(self, source, **row_edit):
        """The test's radio table: plans/radios.json or plans/radios-har.json, its first row edited
        (a key set to None is dropped)."""
        t = json.loads(pathlib.Path(EXAMPLE, "plans", source).read_text())
        for k, v in row_edit.items():
            if v is None:
                t["radios"][0].pop(k, None)
            else:
                t["radios"][0][k] = v
        write(self.radio_table, json.dumps(t), 0o644)

    def moved_into(self, folder):
        """Buffer a set, run the mover, and say which folders of the terminal hold it."""
        d, flac, files = self.buffered_set()
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, 0, p.stderr)
        term = os.path.join(self.store, "greybeard-ale", "testterm")
        on = sorted(n for n in os.listdir(term) if os.path.isdir(os.path.join(term, n, "rec", "2026-11-20")))
        for n in files:
            self.assertEqual(os.path.exists(os.path.join(term, folder, "rec", "2026-11-20", n)), True, n)
        self.assert_private(os.path.join(term, folder))
        return on

    def test_the_ft897d_row_keeps_rx897(self):
        """Gangleri's row names rx897 as data: its recordings land where its records already are."""
        self.assertEqual(json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())["radios"][0]["recordings_dir"], "rx897")
        self.table_with("radios.json")
        self.conf()
        self.assertEqual(self.moved_into("rx897"), ["rx897"])
        self.assertTrue(os.path.exists(os.path.join(self.rx897, "captures", "20261120T010100Z_park.modems.json")))

    def test_the_draws857_row_gets_a_folder_of_its_own(self):
        """Har's row names rx857draws: nothing lands under rx897, listings go beside the recordings."""
        self.table_with("radios-har.json")
        self.conf()
        self.assertEqual(self.moved_into("rx857draws"), ["rx857draws"])
        term = os.path.join(self.store, "greybeard-ale", "testterm")
        self.assertFalse(os.path.exists(os.path.join(term, "rx897")))
        self.assertTrue(os.path.exists(os.path.join(term, "rx857draws", "captures", "20261120T010100Z_park.modems.json")))

    def test_the_listing_names_the_radio_of_its_row(self):
        self.table_with("radios-har.json")
        self.conf()
        self.rx897 = os.path.join(self.store, "greybeard-ale", "testterm", "rx857draws")  # this station's folder
        res, listing, cap = self.decoded_and_moved()
        self.assertEqual(listing["source"], "draws857")
        # The stream is headed by the radio's row, never another radio's name (the core keys receivers[] by radio).
        self.assertEqual(listing["stream"], "draws857:pnet:2")
        self.assertFalse(os.path.exists(os.path.join(self.store, "greybeard-ale", "testterm", "rx897")))

    def test_stream_of_names_the_radio_of_the_row(self):
        for src, head in (("radios.json", "ft897d"), ("radios-har.json", "draws857")):
            self.table_with(src)
            conf = {"radio-table": self.radio_table}
            with unittest.mock.patch.object(gale_rx, "table_owner_uid", return_value=os.getuid()):
                self.assertEqual(gale_rx.stream_of(conf, "net", "pnet", 2), f"{head}:pnet:2")
                self.assertEqual(gale_rx.stream_of(conf, "park"), f"{head}:park")
        self.assertEqual(gale_rx.stream_of({"radio-table": os.path.join(self.d, "no-such-table.json")}, "park"), "ft897:park")

    def test_a_refused_radio_table_buffers_locally_and_says_why(self):
        self.table_with("radios.json", recordings_dir="Bad Name")
        self.conf()
        d, flac, files = self.buffered_set()
        p = self.run_tool("store-probe")
        pr = json.loads(p.stdout)
        self.assertFalse(pr["ok"])
        self.assertIn("radio table is refused", pr["why"])
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, p.stderr)
        for n in files:
            self.assertTrue(os.path.exists(os.path.join(d, n)), "still in the buffer")
        term = os.path.join(self.store, "greybeard-ale", "testterm")
        self.assertEqual(os.listdir(term), [], "nothing made on the store")
        self.assertIn("radio table is refused", json.dumps(self.log_events()))

    def test_no_radio_table_at_all_keeps_the_legacy_folder(self):
        os.unlink(self.radio_table)
        self.conf()
        self.assertEqual(self.moved_into("rx897"), ["rx897"])

    # -- the words of a recording, in its service's word log (docs/station-controller.md, "The
    # words the controller hears"). Made-up calls and dials: the words are test fixtures.
    WORDS = [{"t": 1.0, "sample": 8000, "type": "TO", "chars": "AAA", "word": "000001", "offset_hz": 0, "fec": 0,
              "votes": 3, "sinad": 10.0, "uncorrectable": False},
             {"t": 1.4, "sample": 11200, "type": "TIS", "chars": "BBB", "word": "000002", "offset_hz": 0, "fec": 0,
              "votes": 3, "sinad": 11.0, "signal_sinad_score": 0, "signal_sinad_valid": True, "uncorrectable": False},
             {"t": 2.0, "sample": 16000, "type": "?", "chars": "???", "word": "000003", "offset_hz": 0, "fec": 0,
              "votes": 1, "sinad": 1.0, "uncorrectable": True}]

    def word_set(self, service=SVC_A, stem="20261120T010100Z_park"):
        d, flac, files = self.buffered_set(stem=stem)
        side = os.path.join(d, stem + ".json")
        meta = json.loads(pathlib.Path(side).read_text())
        meta.update(start_utc="2026-11-20T01:01:00.000Z")
        if service:
            meta.update(radio="draws857", service=service, designator="N1")
        write(side, json.dumps(meta))
        write(os.path.join(d, stem + ".ale-hard.jsonl"), "".join(json.dumps(w) + "\n" for w in self.WORDS))
        for n in os.listdir(d):  # settled
            t = time.time() - 3600
            os.utime(os.path.join(d, n), (t, t))
        return os.path.join(self.store, "greybeard-ale", "testterm", "test-svc", "words", "words-20261120.jsonl")

    def test_the_words_of_a_recording_reach_its_services_word_log(self):
        self.table_with("radios-har.json")
        self.conf()
        log = self.word_set()
        pre = json.dumps({"unix": 1.0, "khz": 1.0, "sinad": 1.0, "type": "TO", "chars": "ZZZ", "word": "ff",
                          "engine": "remote"})
        os.makedirs(os.path.dirname(log))
        write(log, pre)  # the scanner's line, with no newline at the end
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = pathlib.Path(log).read_text().splitlines()
        self.assertEqual(lines[0], pre)
        rows = [json.loads(x) for x in lines[1:]]
        self.assertEqual([(r["chars"], r["type"]) for r in rows], [("AAA", "TO"), ("BBB", "TIS")],
                         "the uncorrectable word is left out")
        r = rows[0]
        self.assertEqual((r["service"], r["radio"], r["engine"], r["khz"], r["window"], r["clock"]),
                         (SVC_A, "draws857", "gale-rx", NET_HZ / 1000.0, 0, "host"))
        self.assertEqual(r["unix"], datetime.datetime(2026, 11, 20, 1, 1, 1, tzinfo=UTC).timestamp())
        self.assertEqual(r["utc"], "2026-11-20T01:01:01.000Z")
        self.assertEqual((r["signal_sinad_score"], r["signal_sinad_valid"]), (31, False))
        self.assertEqual((rows[1]["signal_sinad_score"], rows[1]["signal_sinad_valid"]), (0, True))
        for k in ("sinad", "word", "offset_hz", "fec", "votes"):  # what the core's parse_word needs
            self.assertIn(k, r)

    def test_a_park_recordings_words_carry_the_park_channels_label(self):
        # Har, 2026-11-29 (#29): words from a park recording were named "unlisted" by the core,
        # since the row held only the dial. Each row now carries the channel table's label, and
        # still no key but khz with a dial in it.
        self.table_with("radios-har.json")
        self.conf()
        log = self.word_set()
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        rows = [json.loads(x) for x in pathlib.Path(log).read_text().splitlines()]
        self.assertEqual([r["label"] for r in rows], ["N1", "N1"])
        for r in rows:
            self.assertEqual([k for k in r if any(t in k.lower() for t in ("hz", "freq", "dial"))],
                             ["khz", "offset_hz"])

    def test_the_same_recording_never_writes_its_words_twice(self):
        self.table_with("radios-har.json")
        self.conf()
        log = self.word_set()
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        self.assertEqual(oct(os.stat(log).st_mode & 0o777), "0o644")
        gale_rx.FAKES = True
        base = os.path.join(self.rx897_of_row(), "rec", "2026-11-20", "20261120T010100Z_park")
        conf = {"store": self.store, "terminal": "testterm", "services-dir": self.services, "host-conf": self.host_conf}
        self.assertEqual(gale_rx.publish_words(base, conf, os.stat(self.store).st_dev), 0)
        self.assertEqual(len(pathlib.Path(log).read_text().splitlines()), 2)

    def rx897_of_row(self):
        return os.path.join(self.store, "greybeard-ale", "testterm", "rx857draws")

    def test_a_recording_with_no_service_writes_no_words(self):
        self.table_with("radios-har.json")
        self.conf()
        log = self.word_set(service=None)
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        self.assertFalse(os.path.exists(log))
        self.assertFalse(os.path.exists(os.path.dirname(log)))

    def test_a_row_with_no_recordings_dir_keeps_the_legacy_folder(self):
        self.table_with("radios.json", recordings_dir=None)
        self.conf()
        self.assertEqual(self.moved_into("rx897"), ["rx897"])

    def test_a_changed_row_leaves_the_recordings_already_on_the_store(self):
        """A new folder applies to what is moved next; the old tree is not touched."""
        self.table_with("radios.json")
        self.conf()
        self.moved_into("rx897")
        before = hashlib.sha256(open(os.path.join(self.rx897, "rec", "2026-11-20", "20261120T010100Z_park.flac"), "rb").read()).hexdigest()
        self.table_with("radios.json", recordings_dir="rx-next")
        d, flac, files = self.buffered_set(stem="20261120T030100Z_park")
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        term = os.path.join(self.store, "greybeard-ale", "testterm")
        self.assertTrue(os.path.exists(os.path.join(term, "rx-next", "rec", "2026-11-20", "20261120T030100Z_park.flac")))
        self.assertFalse(os.path.exists(os.path.join(self.rx897, "rec", "2026-11-20", "20261120T030100Z_park.flac")))
        self.assertEqual(hashlib.sha256(open(os.path.join(self.rx897, "rec", "2026-11-20", "20261120T010100Z_park.flac"), "rb").read()).hexdigest(), before)

    def test_the_loader_refuses_a_bad_or_shared_recordings_dir(self):
        for edit, why in (({"recordings_dir": "../rx"}, "recordings_dir is not valid"),
                          ({"recordings_dir": "Rx 1"}, "recordings_dir is not valid"),
                          ({"recordings_dir": ""}, "recordings_dir is not valid")):
            self.table_with("radios.json", **edit)
            with self.assertRaises(gale_rx.Refused) as c:
                gale_rx.load_radio_table(self.radio_table, os.getuid())
            self.assertIn(why, str(c.exception))
        t = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        t["radios"][1]["recordings_dir"] = "rx897"
        write(self.radio_table, json.dumps(t), 0o644)
        with self.assertRaises(gale_rx.Refused) as c:
            gale_rx.load_radio_table(self.radio_table, os.getuid())
        self.assertIn("the same recordings_dir", str(c.exception))

    def test_the_sdr_input_column_is_one_letter_on_the_scanner_s_row_only(self):
        t = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        for letter in ("H", "A", "B", "C"):
            t["radios"][1]["sdrInput"] = letter
            write(self.radio_table, json.dumps(t), 0o644)
            self.assertEqual(gale_rx.load_radio_table(self.radio_table, os.getuid())["rsp2"]["sdrInput"], letter)
        for row, v, why in ((1, "D", "sdrInput is not valid"), (1, "a", "sdrInput is not valid"),
                            (0, "A", "sdrInput is for the receive-only ale-scan row only")):
            t = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
            t["radios"][row]["sdrInput"] = v
            write(self.radio_table, json.dumps(t), 0o644)
            with self.assertRaises(gale_rx.Refused) as c:
                gale_rx.load_radio_table(self.radio_table, os.getuid())
            self.assertIn(why, str(c.exception))

    def test_a_set_that_cannot_move_whole_stays_whole(self):
        self.conf()
        d, flac, files = self.buffered_set()
        dst = os.path.join(self.rx897, "rec", "2026-11-20")
        os.makedirs(dst)
        for x in (self.rx897, os.path.dirname(dst), dst):
            os.chmod(x, 0o700)
        write(os.path.join(dst, "20261120T010100Z_park.results.json"), "another file")  # a name clash
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, 0, p.stderr)
        for n, sha in files.items():
            self.assertEqual(hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest(), sha, "buffer untouched")
        self.assertEqual(sorted(os.listdir(dst)), ["20261120T010100Z_park.results.json"], "this run's copies removed")
        self.assertIn("buffer-set-kept", [e["event"] for e in self.log_events()])

    def test_a_copy_that_does_not_verify_unlinks_nothing(self):
        d, flac, files = self.buffered_set()
        conf = self.in_process()
        self.mounted()
        real = gale_rx.sha256_file

        def lying(path):
            h, n = real(path)
            return (("0" * 64, n) if os.path.basename(path).startswith(".") else (h, n))  # the copy reads back wrong
        gale_rx.sha256_file = lying
        try:
            moved = gale_rx.flush_buffer(self.priv, conf)
        finally:
            gale_rx.sha256_file = real
        self.assertEqual(moved, 0)
        for n in files:
            self.assertTrue(os.path.exists(os.path.join(d, n)))
        dst = os.path.join(self.rx897, "rec", "2026-11-20")
        self.assertEqual(os.listdir(dst), [], "no copy, and no temporary file, is left on the store")

    def test_a_set_cut_between_its_unlinks_is_finished(self):
        """A mover killed between two unlinks leaves part of a set in the buffer, every file of it
        verified on the store (its sidecar may be gone already). The next pass verifies them and
        unlinks the rest."""
        d, flac, files = self.buffered_set()
        conf = self.in_process()
        self.mounted()
        real = os.unlink
        n = [0]

        def killed_after_two(p, *a, **k):
            if os.path.dirname(os.path.abspath(p)) == d:
                n[0] += 1
                if n[0] > 2:
                    raise KeyboardInterrupt("killed between unlinks")
            return real(p, *a, **k)
        os.unlink = killed_after_two
        try:
            with self.assertRaises(KeyboardInterrupt):
                gale_rx.flush_buffer(self.priv, conf)
        finally:
            os.unlink = real
        left = sorted(os.listdir(d))
        self.assertTrue(left and len(left) < len(files), left)
        self.assertNotIn("20261120T010100Z_park.json", left, "the sidecar went first: the rest is no closed set")
        self.assertEqual(gale_rx.flush_buffer(self.priv, conf), len(left))
        self.assertFalse(os.path.exists(d) and os.listdir(d))
        dst = os.path.join(self.rx897, "rec", "2026-11-20")
        for name, sha in files.items():
            self.assertEqual(hashlib.sha256(open(os.path.join(dst, name), "rb").read()).hexdigest(), sha)

    def test_flush_does_nothing_while_the_store_is_unusable(self):
        self.conf()
        d, flac, files = self.buffered_set()
        p = self.run_tool("flush-buffer", env=dict(self.env, GALE_RX_TEST_STORE_USABLE="0"))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(sorted(os.listdir(d)), sorted(files))
        self.assertFalse(os.path.exists(self.rx897))

    def test_runner_moves_the_buffer_once_the_store_is_back(self):
        d, flac, files = self.buffered_set()
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", until=lambda: any(
            e["event"] == "buffer-set-moved" for e in self.log_events()), after=0.5, **{"store-check-s": "1"})
        self.assertFalse(os.path.exists(flac))
        self.assertTrue(os.path.exists(os.path.join(self.rx897, "rec", "2026-11-20", os.path.basename(flac))))

    def test_only_closed_decoded_settled_sets_move(self):
        self.conf(decode="yes")
        opened = self.buffered_set(stem="20261120T010100Z_park", closed=False)
        recent = self.buffered_set(stem="20261120T020100Z_park", age=10)
        undecoded = self.buffered_set(stem="20261120T030100Z_park", results=False)
        stale = self.buffered_set(stem="20261120T040100Z_park", results=False, age=4 * 86400)
        ready = self.buffered_set(stem="20261120T050100Z_park")
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        for s, stays in ((opened, True), (recent, True), (undecoded, True), (stale, False), (ready, False)):
            self.assertEqual(os.path.exists(s[1]), stays, s[1])
        done = [e for e in self.log_events() if e["event"] == "buffer-flush-done"][-1]
        self.assertEqual((done["left_open"], done["left_recent"], done["left_undecoded"]), (1, 1, 1))

    def test_worker_handoff_only_moves_closed_set_from_opted_in_service(self):
        self.conf(decode="yes", **{"recorded-decode-worker": "yes"})
        for service, allowed in ((SVC_A, True), (SVC_B, False)):
            table = service_table(service, **SERVICES[service])
            table["receive"]["overflow_engine"] = allowed
            write(os.path.join(self.services, service + ".json"), json.dumps(table), 0o644)
        sample = datetime.datetime(2026, 11, 20, 0, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
        digest = hashlib.sha256(b"fallback observation fixture").hexdigest()
        fallback = pathlib.Path(self.priv, "modem-rx")
        fallback.mkdir(exist_ok=True)
        event = gale_rx.recorded_live_evidence(
            "bench", {"waveform": "110A", "mode": "600S", "carrier_sample_utc": sample}, 28, digest)
        event.update(t=rx_events.utc_ms(sample))
        other = dict(event, stream="other:live")
        (fallback / "rx-20261120.jsonl").write_text(
            "\n".join(map(json.dumps, (event, other, event))) + "\n")
        cases = ((SVC_A, True, 3600, True), (SVC_B, True, 3600, False),
                 (SVC_A, False, 3600, False), (SVC_A, True, 10, False))
        for index, (service, closed, age, moved) in enumerate(cases):
            day = "2026-11-20"
            stem = f"20261120T0{index}0100Z_park"
            _, flac, files = self.buffered_set(day=day, stem=stem, results=False, closed=closed, age=age)
            side = pathlib.Path(flac).with_suffix(".json")
            meta = json.loads(side.read_text())
            side.write_text(json.dumps(dict(meta, service=service, radio="bench",
                                           start_utc=rx_events.utc_ms(sample - 1),
                                           end_utc=rx_events.utc_ms(sample + 2))))
            proc = self.run_tool("flush-buffer")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(os.path.exists(flac), not moved)
            if moved:
                recorded = pathlib.Path(self.rx897, "rec", day, stem + ".flac")
                self.assertEqual(hashlib.sha256(recorded.read_bytes()).hexdigest(), files[stem + ".flac"])
                meta = json.loads(recorded.with_suffix(".json").read_text())
                self.assertEqual(meta["decode_pending"], files[stem + ".flac"])
                self.assertEqual(meta["fallback_live"], [{
                    "sample_utc": event["sample_utc"], "waveform": "110A", "mode": "600S",
                    "sha256": digest, "bytes": event["bytes"],
                }])
                self.assertFalse(recorded.with_suffix(".results.json").exists())

    def test_worker_handoff_follows_recorded_decode_services_beside_the_table(self):
        """A service whose table keeps its scan windows local (overflow_engine false) still reaches the worker when
        the station names it in recorded-decode-services; a service not named and not allowed by its table stays."""
        self.conf(decode="yes", **{"recorded-decode-worker": "yes", "recorded-decode-services": SVC_B})
        for service in (SVC_A, SVC_B):
            table = service_table(service, **SERVICES[service])
            table["receive"]["overflow_engine"] = False
            write(os.path.join(self.services, service + ".json"), json.dumps(table), 0o644)
        sample = datetime.datetime(2026, 11, 20, 0, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
        for index, (service, moved) in enumerate(((SVC_A, False), (SVC_B, True))):
            stem = f"20261120T0{index}0100Z_park"
            _, flac, files = self.buffered_set(day="2026-11-20", stem=stem, results=False, age=3600)
            side = pathlib.Path(flac).with_suffix(".json")
            side.write_text(json.dumps(dict(json.loads(side.read_text()), service=service, radio="bench",
                                           start_utc=rx_events.utc_ms(sample - 1), end_utc=rx_events.utc_ms(sample + 2))))
            proc = self.run_tool("flush-buffer")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(os.path.exists(flac), not moved)
            if moved:
                meta = json.loads(pathlib.Path(self.rx897, "rec", "2026-11-20", stem + ".json").read_text())
                self.assertEqual(meta["decode_pending"], files[stem + ".flac"])

    def test_recorded_decode_services_refuses_what_is_not_a_service_name(self):
        for bad in ("Svc A", "a/b", "x;y"):
            self.conf(**{"recorded-decode-services": bad})
            self.assertEqual(self.run_tool("flush-buffer").returncode, 2, bad)
        self.conf(**{"recorded-decode-services": "svc-a, svc-b"})
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)

    def test_only_the_set_in_decode_waits(self):
        """A decoder holding decode.lock holds back only the recording it decodes (decoding.json);
        without that file every set waits."""
        self.conf()
        busy = self.buffered_set(stem="20261120T010100Z_park")
        ready = self.buffered_set(stem="20261120T020100Z_park")
        import fcntl
        lk = os.open(os.path.join(self.priv, "decode.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
            self.assertTrue(os.path.exists(busy[1]) and os.path.exists(ready[1]), "no marker: every set waits")
            write(os.path.join(self.priv, "decoding.json"), json.dumps({"path": busy[1]}))
            self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)
            os.close(lk)
        self.assertTrue(os.path.exists(busy[1]), "the set in decode stays")
        self.assertFalse(os.path.exists(ready[1]), "the others move")
        self.assertEqual([e for e in self.log_events() if e["event"] == "buffer-flush-done"][-1]["left_decoding"], 1)

    def test_the_open_recording_stays_end_to_end(self):
        """Through the recorder: the store comes back while a recording is open in the buffer;
        the flush moves an older set and leaves the open recording, and its day folder, alone."""
        flag = os.path.join(self.d, "store-mounted")
        self.env["GALE_RX_TEST_STORE_USABLE"] = "file:" + flag
        old = self.buffered_set()
        self.conf(**{"store-check-s": "1"})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        p = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK="2026-11-24T12:00:00Z,1"))
        try:
            self.wait(lambda: any(e["event"] == "segment-open" for e in self.log_events()))
            open_flac = [x for x in self.private_files() if x.endswith(".flac") and "2026-11-24" in x]
            self.assertEqual(len(open_flac), 1)
            write(flag, "")
            self.wait(lambda: any(e["event"] == "buffer-flush-done" for e in self.log_events()))
        finally:
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=30)
        self.assertTrue(any(e["event"] == "buffer-flush-done" for e in self.log_events()))
        self.assertFalse(os.path.exists(old[1]), "the older set moved")
        self.assertTrue(os.path.exists(open_flac[0]), "the open recording stayed in the buffer")

    def test_a_leftover_open_recording_is_recovered_and_moved(self):
        """A recording left open (gale-rx killed) is decoded at the next start, closed with
        closed_by "recovered", and moved. One that already has results is closed at start."""
        self.env["GALE_RX_TEST_FLUSH_SETTLE_S"] = "0"
        d = os.path.join(self.priv, "rec", "2026-11-24")
        left = self.make_recording(d, "20261124T110000Z_park", kind="park", secs=3.0, onset=1.0, closed=False)
        done = self.make_recording(d, "20261124T100000Z_park", kind="park", secs=3.0, onset=1.0, closed=False)
        write(done[:-5] + ".results.json", json.dumps({"file": os.path.basename(done), "m110a": {"messages": []}}))
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="yes", timeout=180, after=0.5,
                     until=lambda: not os.path.exists(left) and not os.path.exists(done),
                     **{"store-check-s": "1", "m110a-offsets": "0"})
        dst = os.path.join(self.rx897, "rec", "2026-11-24")
        for f in (left, done):
            side = json.loads(pathlib.Path(dst, os.path.basename(f)[:-5] + ".json").read_text())
            self.assertEqual((side["closed"], side["closed_by"]), (True, "recovered"))
        self.assertTrue(os.path.exists(os.path.join(dst, "20261124T110000Z_park.results.json")))
        self.assertIn("recording-recovered", [e["event"] for e in self.log_events()])

    # -- publishing, from the store copy
    def test_modems_json_in_the_core_format_with_content(self):
        res, listing, cap = self.decoded_and_moved(FAKE_110A_MSG="300L,360")
        self.assertEqual((listing["capture"], listing["source"], listing["stream"], listing["recorded_utc"]),
                         (STEM + ".flac", "ft897d", "ft897d:pnet:2", "2026-11-23T01:01:00.000Z"))
        v = listing["verdicts"]
        self.assertEqual([x["waveform"] for x in v], ["110A", "110D", "110B-AppC", "110B-AppC"])
        for x in v:
            self.assertIn(x["content"]["verdict"], content_check.RESULTS)
            self.assertEqual(x["content"], {"verdict": x["result"], "why": x["why"]})
        self.assertEqual([x["content"]["verdict"] for x in v], ["real", "UNVERIFIED", "UNVERIFIED", "no decode"])
        taken, skipped = core_takes(listing, cap)
        self.assertEqual(skipped, [])
        self.assertEqual(sorted((w, len(b)) for w, b in taken),
                         sorted([("110A", 360), ("110D", 5), ("110B-APPC", len(b"APPC-CLEAN-PAYLOAD"))]))
        self.assertNotIn("offset_hz", json.dumps(listing))
        self.assert_private(self.rx897)
        self.assertEqual(listing["programs"]["110A"], "m110a_rx@unknown")
        self.assert_no_frequency_written()

    def test_content_wrong_is_marked_and_never_sent_on(self):
        res, listing, cap = self.decoded_and_moved(FAKE_110A_MSG="300L,360", FAKE_RC="wrong")
        a = listing["verdicts"][0]
        self.assertEqual((a["result"], a["content"]["verdict"]), ("content wrong", "content wrong"))
        self.assertNotIn("payload_file", a)
        self.assertIn("never sent on", a["withheld"]["why"])
        taken, _ = core_takes(listing, cap)
        self.assertNotIn("110A", [w for w, _ in taken], "the core is never handed a wrong decode")
        self.assertFalse([n for n in os.listdir(cap) if ".m110a." in n])
        pf = res["m110a"]["messages"][0]["payload_file"]
        self.assertTrue(os.path.exists(os.path.join(self.rx897, "rec", "2026-11-23", pf)))
        checked = [e for e in self.events() if e["event"] == "checked"]
        self.assertEqual([e["result"] for e in checked], ["content wrong"])
        self.assertNotIn("sha256", checked[0])

    def serial_fakes(self, verdict):
        """A stand-in reencode_serial.py with this verdict, and the transmitters it looks for."""
        d = os.path.dirname(self.fakes["m110a_rx"])
        write(os.path.join(d, "reencode_serial.py"),
              "import hashlib, json, sys\nd = open(sys.argv[sys.argv.index('--bytes') + 1], 'rb').read()\n"
              "print(json.dumps({'exit': 0, 'verdict': %r, 'why': 'stand-in', 'blocks': [], 'report_bytes': len(d), "
              "'report_sha256_prefix': hashlib.sha256(d).hexdigest()[:12]}))\n" % verdict, 0o755)
        for name in ("m110d_tx", "appc_tx"):
            write(os.path.join(d, name), "#!/bin/sh\nexit 1\n", 0o755)

    def test_110d_and_appc_content_real_is_sent_as_real(self):
        self.serial_fakes("real")
        res, listing, cap = self.decoded_and_moved(FAKE_110A_MSG="300L,360")
        self.assertEqual([x["result"] for x in listing["verdicts"]], ["real", "real", "real", "no decode"])
        self.assertEqual(len(core_takes(listing, cap)[0]), 3)
        self.assertEqual([(e["event"], e["waveform"], e["result"]) for e in self.events() if e["src"] == "recording"],
                         [("decoded", "110A", "UNVERIFIED"), ("checked", "110A", "real"),
                          ("decoded", "110D", "UNVERIFIED"), ("checked", "110D", "real"),
                          ("decoded", "110B-AppC", "UNVERIFIED"), ("checked", "110B-AppC", "real"),
                          ("failed", "110B-AppC", "no decode")])

    def test_110d_and_appc_content_wrong_is_never_sent_on(self):
        self.serial_fakes("NOT REAL")
        res, listing, cap = self.decoded_and_moved(FAKE_110A_MSG="300L,360")
        v = listing["verdicts"]
        self.assertEqual([x["result"] for x in v], ["real", "content wrong", "content wrong", "no decode"])
        for x in v[1:3]:
            self.assertNotIn("payload_file", x)
            self.assertIn("never sent on", x["withheld"]["why"])
        self.assertEqual([w for w, _ in core_takes(listing, cap)[0]], ["110A"])
        for m in (res["m110d"]["messages"][0], res["appc"]["bursts"][0]):
            self.assertTrue(os.path.exists(os.path.join(self.rx897, "rec", "2026-11-23", m["payload_file"])))

    def test_recording_events_per_burst(self):
        self.decoded_and_moved(FAKE_110A_MSG="300L,360")
        ev = [e for e in self.events() if e["src"] == "recording"]
        self.assertEqual([(e["event"], e["waveform"], e["result"]) for e in ev], [
            ("decoded", "110A", "UNVERIFIED"), ("checked", "110A", "real"),
            ("decoded", "110D", "UNVERIFIED"),
            ("decoded", "110B-AppC", "UNVERIFIED"), ("failed", "110B-AppC", "no decode")])
        self.assertEqual([e["ref"] for e in ev], ["20261123T010100Z#110A.1"] * 2 + ["20261123T010100Z#110D.1",
                                                  "20261123T010100Z#110B-AppC.1", "20261123T010100Z#110B-AppC.2"])
        self.assertTrue(all(e["stream"] == "ft897d:pnet:2" for e in ev))
        self.assertEqual({e["decoder"] for e in ev}, {"m110a_rx@unknown", "m110d_rx@unknown", "appc_rx@unknown"})
        self.assertEqual((ev[0]["mode"], ev[2]["mode"]), ("300L", "WID3 short"))
        self.assert_no_frequency_written()

    def test_a_failed_publish_is_retried_by_the_next_pass(self):
        y = datetime.datetime.now(UTC) - datetime.timedelta(days=1)  # within PUBLISH_RETRY_DAYS
        stem = y.strftime("%Y%m%dT010100Z_park")
        d, flac, files = self.buffered_set(day=y.strftime("%Y-%m-%d"), stem=stem)
        conf = self.in_process()
        self.mounted()
        real = gale_rx.publish_capture

        def fails(*a, **k):
            raise OSError(5, "Input/output error")
        gale_rx.publish_capture = fails
        try:
            self.assertEqual(gale_rx.flush_buffer(self.priv, conf), len(files))
        finally:
            gale_rx.publish_capture = real
        cap = os.path.join(self.rx897, "captures")
        self.assertFalse(os.path.exists(cap) and os.listdir(cap), "moved, not published")
        gale_rx.flush_buffer(self.priv, conf)
        self.assertEqual(os.listdir(cap), [stem + ".modems.json"])
        gale_rx.flush_buffer(self.priv, conf)
        self.assertEqual(os.listdir(cap), [stem + ".modems.json"], "published once")

    def test_a_second_publish_gets_a_fresh_listing(self):
        res, first, cap = self.decoded_and_moved(FAKE_110A_MSG="300L,360")
        before = {n: open(os.path.join(cap, n), "rb").read() for n in os.listdir(cap)}
        conf = self.in_process()
        self.mounted()
        gale_rx.publish_capture(os.path.join(self.rx897, "rec", "2026-11-23", STEM), conf,
                                dev=os.stat(self.store).st_dev)
        self.assertIn(STEM + ".r2.modems.json", os.listdir(cap))
        for n, b in before.items():
            self.assertEqual(open(os.path.join(cap, n), "rb").read(), b, "the first listing and its payloads stay")
        second = json.loads(pathlib.Path(cap, STEM + ".r2.modems.json").read_text())
        files = [v["payload_file"] for v in second["verdicts"] if "payload_file" in v]
        self.assertTrue(files and all(f.startswith(STEM + ".r2.") for f in files), files)
        self.assertEqual(core_takes(second, cap)[1], [])
        self.assertEqual(second["recorded_utc"], first["recorded_utc"])

    def test_publish_refuses_another_file_system(self):
        res, listing, cap = self.decoded_and_moved()
        conf = self.in_process()
        self.mounted()
        with self.assertRaises(gale_rx.StoreGone):
            gale_rx.publish_capture(os.path.join(self.rx897, "rec", "2026-11-23", STEM), conf,
                                    dev=os.stat(self.store).st_dev + 1)

    def test_a_failed_event_write_never_fails_a_decode(self):
        write(os.path.join(self.d, "not-a-dir"), "x")
        flac = self.make_recording(os.path.join(self.priv, "rec", "2026-11-23"))
        self.conf(decode="yes", **{"m110a-offsets": "0", "events-fallback": os.path.join(self.d, "not-a-dir", "x")})
        env = dict(self.env, GALE_RX_TEST_STORE_USABLE="0", FAKE_APPC="two",
                   FAKE_M110A_WINDOW=f"{20.0 - 7.3 - 0.01},{20.0 - 7.3 + 0.2}")
        p = self.run_tool("decode", flac, timeout=300, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.exists(flac[:-5] + ".results.json"))
        ev = [e["event"] for e in self.log_events()]
        self.assertIn("rx-event-not-written", ev)
        self.assertIn("decode-ok", ev)

    def test_a_failed_decode_of_a_net_recording_is_lost(self):
        d = os.path.join(self.priv, "rec", "2026-11-23")
        write(os.path.join(d, STEM + ".flac"), "not a FLAC")
        write(os.path.join(d, STEM + ".json"), json.dumps({"closed": True, "kind": "net", "plan": "pnet",
                                                           "channel_index": 2}))
        self.conf(decode="yes")
        p = self.run_tool("decode", os.path.join(d, STEM + ".flac"), env=dict(self.env, GALE_RX_TEST_STORE_USABLE="0"))
        self.assertEqual(p.returncode, 1)
        lost = self.events(os.path.join(self.priv, "modem-rx"))
        self.assertEqual([(e["event"], e["src"], e["stream"], e["ref"]) for e in lost],
                         [("lost", "live", "ft897d:pnet:2", "20261123T010100Z")])
        self.assertIn("decode failed", lost[0]["why"])

    def test_appc_keeps_slips_erasures_and_variant_settled(self):
        flac = self.make_recording(os.path.join(self.priv, "rec", "2026-11-23"))
        res = self.decode(flac, FAKE_APPC="two", GALE_RX_TEST_STORE_USABLE="0")
        b = res["appc"]["bursts"]
        self.assertEqual([(x["slips"], x["block_erased"], x["variant_settled"]) for x in b],
                         [(0, [False], True), (2, [True], False)])

    def test_decode_refuses_a_recording_on_the_store(self):
        res, listing, cap = self.decoded_and_moved()
        p = self.run_tool("decode", os.path.join(self.rx897, "rec", "2026-11-23", STEM + ".flac"))
        self.assertEqual(p.returncode, 2)

    # -- B1: the store unmounted under gale-rx
    def tmpfs_dir(self):
        """A folder on another file system than the job dir: the user's runtime tmpfs (never
        /tmp, /var/tmp or /dev/shm). Removed at the end."""
        run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if not os.path.isdir(run) or os.stat(run).st_dev == os.stat(self.d).st_dev:
            self.skipTest("no second file system for a real st_dev mismatch")
        t = tempfile.mkdtemp(prefix="gale-rx-test-dev-", dir=run)
        self.addCleanup(shutil.rmtree, t, True)
        return t

    def test_store_gone_mid_flush_unlinks_nothing(self):
        """The store found usable is one file system; mid-flush its path leads to another (as an
        unmount leaves an empty mount point on the root file system, with folders made there).
        Every copy there is refused by its st_dev, and the buffer keeps both sets whole."""
        t = self.tmpfs_dir()
        on_store = os.path.join(t, "store")
        os.makedirs(os.path.join(on_store, "greybeard-ale", "testterm"))
        gone = os.path.join(self.d, "mountpoint-after-unmount")
        os.makedirs(os.path.join(gone, "greybeard-ale", "testterm", "rx897", "rec", "2026-11-20"))
        link = os.path.join(self.d, "store-path")
        os.symlink(on_store, link)
        sets = [self.buffered_set(), self.buffered_set(stem="20261120T020100Z_park")]
        conf = self.in_process(store=link)
        self.mounted()
        real = gale_rx.copy_verified
        swapped = []

        def unmount_then_copy(src, dst, dev=None):
            if not swapped:
                os.unlink(link)
                os.symlink(gone, link)  # the "unmount": the same path, now on the root file system
                swapped.append(True)
            return real(src, dst, dev)
        gale_rx.copy_verified = unmount_then_copy
        log = []
        try:
            moved = gale_rx.flush_buffer(self.priv, conf, log=lambda e, **k: log.append((e, k)))
        finally:
            gale_rx.copy_verified = real
        self.assertEqual(moved, 0)
        for d, _, files in sets:
            for n, sha in files.items():
                self.assertEqual(hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest(), sha)
        self.assertEqual(os.listdir(os.path.join(gone, "greybeard-ale", "testterm", "rx897", "rec", "2026-11-20")), [],
                         "no copy is left on the root file system")
        events = [e for e, _ in log]
        self.assertIn("buffer-set-kept", events)
        self.assertIn("buffer-flush-stopped", events)

    def test_store_gone_before_the_unlink_phase(self):
        d, flac, files = self.buffered_set()
        conf = self.in_process()
        self.mounted()
        real = gale_rx.store_same
        calls = []

        def gone_at_the_end(c, dev):
            calls.append(1)
            return len(calls) < 2  # usable when the set starts, gone when its copies are done
        gale_rx.store_same = gone_at_the_end
        try:
            self.assertEqual(gale_rx.flush_buffer(self.priv, conf), 0)
        finally:
            gale_rx.store_same = real
        self.assertEqual(sorted(os.listdir(d)), sorted(files))
        self.assertEqual(os.listdir(os.path.join(self.rx897, "rec", "2026-11-20")), [])

    def test_no_folder_made_above_rx897_events_on(self):
        """A mounted store without its greybeard-ale/TERMINAL folder (an empty mount point) is not
        usable. Nothing is made there: not by the flush, the recorder, its live event lines
        (events = yes: the event writer gets the store only when gale-rx's probe found it usable)
        or a decoder's event lines."""
        shutil.rmtree(os.path.join(self.store, "greybeard-ale"))
        self.conf()
        d, flac, files = self.buffered_set()
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, 1)
        self.assertIn("no greybeard-ale/TERMINAL folder", [e for e in self.log_events()
                                                           if e["event"] == "buffer-flush-skipped"][0]["why"])
        conf = self.in_process()
        with self.assertRaises(OSError):
            gale_rx.store_dir(conf, "rec/2026-11-20", os.stat(self.store).st_dev)
        self.run_for(0, until=lambda: any(e["event"] == "follow" for e in self.events(os.path.join(self.priv, "modem-rx"))),
                     after=0.5)
        rec = self.make_recording(os.path.join(self.priv, "rec", "2026-11-23"))
        self.decode(rec, FAKE_APPC="two")
        self.assertEqual(os.listdir(self.store), [], "nothing made on the store")
        self.assertTrue([e for e in self.events(os.path.join(self.priv, "modem-rx")) if e["src"] == "recording"])

    def test_terminal_on_another_file_system_is_refused(self):
        t = self.tmpfs_dir()
        shutil.rmtree(os.path.join(self.store, "greybeard-ale", "testterm"))
        os.makedirs(os.path.join(t, "testterm"))
        os.symlink(os.path.join(t, "testterm"), os.path.join(self.store, "greybeard-ale", "testterm"))
        conf = self.in_process()
        self.mounted()
        st = gale_rx.probe_store(conf)
        self.assertFalse(st["ok"])
        self.assertIn("not on the store's file system", st["why"])
        with self.assertRaises(gale_rx.StoreGone):
            gale_rx.store_dir(conf, "captures", os.stat(self.store).st_dev)
        self.conf()
        d, flac, files = self.buffered_set()
        self.assertEqual(self.run_tool("flush-buffer").returncode, 1)
        self.assertEqual(os.listdir(os.path.join(t, "testterm")), [], "nothing written off the store")

    def test_real_mount_check_refuses_a_plain_folder(self):
        env = dict(self.env)
        env.pop("GALE_RX_TEST_STORE_USABLE")
        self.env = env
        self.conf()
        d, flac, files = self.buffered_set()
        p = self.run_tool("flush-buffer")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(sorted(os.listdir(d)), sorted(files))
        self.assertIn("not a mount point", [e for e in self.log_events()
                                            if e["event"] == "buffer-flush-skipped"][0]["why"])

    # -- B2: a buffer on the store
    def test_buffer_overlapping_the_store_is_refused(self):
        for kw in ({"buffer-dir": os.path.join(self.store, "greybeard-ale", "testterm", "rx897")},
                   {"buffer-dir": self.d},
                   {"events-fallback": os.path.join(self.store, "x")}):
            self.conf(**kw)
            for cmd in ("run", "flush-buffer"):
                p = self.run_tool(cmd)
                self.assertEqual(p.returncode, 2, (kw, cmd))
                self.assertIn("must not lie inside the store or hold it",
                              [e for e in self.log_events() if e["event"] == "refused"][-1]["error"])

    def test_move_set_refuses_the_same_file(self):
        d, flac, files = self.buffered_set()
        same = os.path.join(self.d, "same")
        os.symlink(d, same)  # the store's folder and the buffer's are one folder
        self.assertEqual(gale_rx.move_set(d, list(files), same), 0)
        self.assertEqual(sorted(os.listdir(d)), sorted(files), "the only copy is never unlinked")

    # -- temporaries
    def test_temporaries_never_move_and_stale_ones_are_swept(self):
        self.conf()
        d, flac, files = self.buffered_set()
        write(os.path.join(d, "20261120T010100Z_park.results.json.tmp4242"), "half")
        buf_stale = os.path.join(d, "20261120T090000Z_park.json.tmp77")
        dd = os.path.join(self.rx897, "rec", "2026-11-20")
        cap = os.path.join(self.rx897, "captures")
        for x in (dd, cap):
            os.makedirs(x, exist_ok=True)
        for x in (self.rx897, os.path.dirname(dd), dd, cap):
            os.chmod(x, 0o700)
        old = time.time() - 2 * 3600
        stale = [os.path.join(dd, ".x.flac.tmp1"), os.path.join(cap, ".y.modems.json.tmp2"), buf_stale]
        fresh = os.path.join(dd, ".z.flac.tmp3")
        held = os.path.join(cap, ".w.m110a.1.bin.tmp4")
        for x in stale + [fresh, held]:
            write(x, "t")
        for x in stale + [held]:
            os.utime(x, (old, old))
        keep_open = open(held)
        try:
            self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        finally:
            keep_open.close()
        self.assertTrue(os.path.exists(os.path.join(d, "20261120T010100Z_park.results.json.tmp4242")),
                        "a temporary is never part of a set")
        self.assertFalse(os.path.exists(os.path.join(dd, "20261120T010100Z_park.results.json.tmp4242")))
        self.assertFalse(os.path.exists(flac), "its set moved without it")
        for x in stale:
            self.assertFalse(os.path.exists(x), x)
        self.assertTrue(os.path.exists(fresh), "a temporary under an hour old stays")
        self.assertTrue(os.path.exists(held), "a temporary held open stays")

    # -- the buffer: full, and the store probed in a child
    def test_full_store_waits_without_pausing(self):
        self.env["GALE_RX_TEST_STORE_FREE_GB"] = "1"
        d, flac, files = self.buffered_set()
        self.run_for(0, until=lambda: any(e["event"] == "segment-open" for e in self.log_events()), after=2.0,
                     **{"min-free-gb": "2", "store-check-s": "1"})
        ev = [e for e in self.log_events()]
        self.assertNotIn("DISK-LOW-RECORDING-PAUSED", [e["event"] for e in ev])
        self.assertIn("store below min-free-gb", [e.get("why", "") for e in ev if e["event"] == "STORE-UNUSABLE"][0])
        self.assertTrue(os.path.exists(flac), "nothing moves to a full store")

    def test_a_low_buffer_pauses_the_recorder(self):
        self.run_for(0, until=lambda: any(e["event"] == "DISK-LOW-RECORDING-PAUSED" for e in self.log_events()),
                     after=0.5, **{"min-free-gb": "100000"})
        self.assertIn("DISK-LOW-RECORDING-PAUSED", [e["event"] for e in self.log_events()])

    def test_a_hung_store_never_stalls_the_recorder(self):
        """A store path that hangs (a FIFO where the mover reads a store copy back) holds the mover
        in open(); the recorder keeps reading audio all the while, the probe keeps answering, and
        when the probe then finds the store unusable the mover is stopped and reaped."""
        flag = os.path.join(self.d, "store-mounted")
        write(flag, "")
        self.env["GALE_RX_TEST_STORE_USABLE"] = "file:" + flag
        d, flac, files = self.buffered_set()
        dd = os.path.join(self.rx897, "rec", "2026-11-20")
        os.makedirs(dd)
        for x in (self.rx897, os.path.dirname(dd), dd):
            os.chmod(x, 0o700)
        os.mkfifo(os.path.join(dd, os.path.basename(flac)))  # reading it back blocks for ever
        self.conf(**{"store-check-s": "1"})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        p = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK="2026-11-24T12:00:00Z,1"))
        try:
            self.assertTrue(self.wait(lambda: any(e["event"] == "buffer-flush-start" for e in self.log_events())))
            seg = lambda: [x for x in self.private_files() if x.endswith(".flac") and "2026-11-24" in x]  # noqa: E731
            self.assertTrue(self.wait(lambda: seg()))
            sizes = []
            for _ in range(8):
                time.sleep(1.0)
                sizes.append(os.path.getsize(seg()[0]))
            self.assertTrue(all(b > a for a, b in zip(sizes, sizes[1:])), f"the recording grew every second: {sizes}")
            self.assertFalse(any(e["event"] in ("buffer-flush-ended", "buffer-flush-stopped") for e in self.log_events()),
                             "the mover is still held by the store")
            os.unlink(flag)  # the store goes: the probe says so, and the mover is stopped
            self.assertTrue(self.wait(lambda: any(e["event"] == "buffer-flush-stopped" for e in self.log_events())))
            time.sleep(2.0)

            def zombies():
                out = set()
                for pid in os.listdir("/proc"):
                    try:
                        with open(f"/proc/{pid}/stat") as f:
                            fields = f.read().rsplit(")", 1)[1].split()
                        if fields[0] == "Z" and int(fields[1]) == p.pid:
                            out.add(pid)
                    except (OSError, ValueError, IndexError):
                        pass
                return out
            # A child that has just ended is a zombie until the next pass polls it (a probe ends
            # every second here); one left unreaped is a zombie in every sample.
            seen = zombies()
            for _ in range(5):
                time.sleep(0.5)
                seen &= zombies()
            self.assertEqual(seen, set(), "every child the recorder stopped is reaped")
        finally:
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=30)
        self.assertNotIn("overrun", [e["event"] for e in self.log_events()])
        for n, sha in files.items():
            if not n.endswith(".flac"):
                continue
            self.assertEqual(hashlib.sha256(open(os.path.join(d, n), "rb").read()).hexdigest(), sha)

    def test_a_hung_store_probe_is_never_run_twice(self):
        self.env["GALE_RX_TEST_PROBE_SLEEP"] = "60"
        self.env["GALE_RX_TEST_PROBE_LOG"] = os.path.join(self.d, "probes")
        t0 = time.monotonic()
        self.run_for(0, clock="2026-11-24T12:00:00Z,1", until=lambda: time.monotonic() - t0 > 18 and any(
            e["event"] == "segment-open" for e in self.log_events()), timeout=60, after=0, **{"store-check-s": "1"})
        why = [e["why"] for e in self.log_events() if e["event"] == "STORE-UNUSABLE"]
        self.assertTrue(why and "not answering" in why[0], why)
        self.assertTrue([p for p in self.private_files() if p.endswith(".flac")], "recording went on")
        with open(self.env["GALE_RX_TEST_PROBE_LOG"]) as f:
            self.assertEqual(len(f.read().split()), 1, "no second probe while the first is stuck")

    # -- settings
    def test_new_settings_refused_when_bad(self):
        for kw, word in (({"terminal": "bad/name"}, "terminal"), ({"store-check-s": "0"}, "store-check-s"),
                         ({"events": "maybe"}, "events")):
            self.conf(**kw)
            p = self.run_tool("run")
            self.assertEqual(p.returncode, 2, kw)
            self.assertIn(word, [e for e in self.log_events() if e["event"] == "refused"][-1]["error"])

    def test_bad_store_settings_refused(self):
        for kw in ({"store-check-s": "inf"}, {"store-check-s": "nan"}, {"store-check-s": "-1"},
                   {"store": "relative/store"}, {"store": "/"}, {"buffer-dir": "rel"}, {"events-fallback": "rel"}):
            self.conf(**kw)
            self.assertEqual(self.run_tool("run").returncode, 2, kw)

    def test_a_configured_buffer_dir_is_never_chmoded(self):
        b = os.path.join(self.d, "shared-buffer")
        os.makedirs(b)
        os.chmod(b, 0o755)
        self.run_for(0, until=lambda: any(e["event"] == "segment-open" for e in self.log_events()), after=0.5,
                     **{"buffer-dir": b})
        self.assertEqual(os.stat(b).st_mode & 0o777, 0o755)
        days = [x for x in os.listdir(b)]
        self.assertTrue(days)
        self.assertTrue(all(os.stat(os.path.join(b, x)).st_mode & 0o777 == 0o700 for x in days))

    def test_defaults(self):
        self.assertEqual(gale_rx.DEFAULTS["store"], "/srv/greybeard-store")
        self.assertEqual((gale_rx.DEFAULTS["terminal"], gale_rx.DEFAULTS["buffer-dir"]), ("", ""))
        self.assertEqual(gale_rx.buffer_root(self.priv, gale_rx.DEFAULTS), os.path.join(self.priv, "rec"))
        import socket
        self.assertEqual(gale_rx.terminal_of(gale_rx.DEFAULTS), socket.gethostname().split(".")[0])
        conf = dict(gale_rx.DEFAULTS, store=self.store, terminal="t1")
        self.assertEqual(gale_rx.recordings_dir(conf, "rec"), os.path.join(self.store, "greybeard-ale", "t1", "rx897", "rec"))

    # -- nits
    def test_todays_buffer_folder_is_kept(self):
        self.conf()
        today = datetime.datetime.now(UTC).strftime("%Y-%m-%d")
        d, flac, files = self.buffered_set(day=today, stem=today.replace("-", "") + "T000100Z_park")
        self.assertEqual(self.run_tool("flush-buffer").returncode, 0)
        self.assertFalse(os.path.exists(flac))
        self.assertTrue(os.path.isdir(d), "today's buffer folder is never removed")

    def test_buffered_copies_are_unlinked_never_renamed(self):
        d, flac, files = self.buffered_set()
        conf = self.in_process()
        self.mounted()
        unlinked, renamed = [], []
        real_unlink, real_replace, real_rename = os.unlink, os.replace, os.rename

        def unlink(p, *a, **k):
            unlinked.append(os.path.abspath(p))
            return real_unlink(p, *a, **k)

        def replace(a, b, *x, **k):
            renamed.append(os.path.abspath(a))
            return real_replace(a, b, *x, **k)

        def rename(a, b, *x, **k):
            renamed.append(os.path.abspath(a))
            return real_rename(a, b, *x, **k)
        os.unlink, os.replace, os.rename = unlink, replace, rename
        try:
            moved = gale_rx.flush_buffer(self.priv, conf)
        finally:
            os.unlink, os.replace, os.rename = real_unlink, real_replace, real_rename
        self.assertEqual(moved, len(files))
        buffered = {os.path.join(d, n) for n in files}
        self.assertEqual(buffered & set(unlinked), buffered)
        self.assertFalse(buffered & set(renamed), "a buffered file was renamed, not unlinked")
        self.assertFalse(any(os.path.dirname(r) == d for r in renamed))

    def test_no_host_names_or_host_paths_in_the_store_code_or_docs(self):
        src = open(TOOL).read()
        parts = [src.split("# ---- the data store")[1].split("# ---- schedule")[0],
                 src.split("# ---- results to the station")[1].split("def decode(")[0],
                 src.split("    def child_argv(self")[1].split("    def close_segment(")[0]]
        doc = pathlib.Path(REPO, "docs", "rx-scheduler.md").read_text()
        parts.append(doc.split("## 7a.")[1].split("\n## 8.")[0])
        parts.append(json.dumps({k: gale_rx.DEFAULTS[k] for k in ("store", "terminal", "buffer-dir", "events-fallback")}))
        accounts = [CONFIG["gangleri_user"], CONFIG["har_user"]]
        for text in parts:
            for word in ("munin", "saga", "voror", "uror", "/home/", ".internal"):
                self.assertNotIn(word, text.lower(), word)
            for account in accounts:
                self.assertFalse(account.lower() in text.lower(), "station account in store code or docs")


class Settled(unittest.TestCase):
    """Runner.drop_settled and decode_ended on a queue whose files changed on disk under it."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gale-rx-settled-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.r = type("R", (), {})()
        self.r.decode_q, self.r.tries, self.r.retry_at, self.r.events = [], {}, {}, []
        self.r.gap_requeued = set()
        self.r.tables = {}
        self.r.decoding = None
        self.r.recover, self.r.recover_leftovers = set(), lambda: None
        self.r.log = lambda event, **kw: self.r.events.append((event, kw.get("file")))
        self.r.enqueue = lambda path, kind: gale_rx.Runner.enqueue(self.r, path, kind)

    def rec(self, stem, results=False):
        p = os.path.join(self.d, stem + ".flac")
        write(p, "F")
        if results:
            write(p[:-5] + ".results.json", "{}")
        return p

    def test_decoded_and_gone_dropped_the_rest_kept(self):
        done, gone, todo = self.rec("a", results=True), os.path.join(self.d, "b.flac"), self.rec("c")
        self.r.decode_q = [(1, done), (1, gone), (1, todo)]
        self.r.tries[gone], self.r.retry_at[gone] = 1, 0.0
        gale_rx.Runner.drop_settled(self.r)
        self.assertEqual(self.r.decode_q, [(1, todo)])
        self.assertEqual(self.r.events, [("decode-skip-done", "a.flac"), ("decode-skip-gone", "b.flac")])
        self.assertNotIn(gone, self.r.tries)
        self.assertNotIn(gone, self.r.retry_at)

    def test_decode_ended_on_a_gone_recording_is_not_queued_again(self):
        gone = os.path.join(self.d, "b.flac")
        self.r.decoding = (1, gone)
        gale_rx.Runner.decode_ended(self.r)
        self.assertEqual(self.r.decode_q, [])
        self.assertEqual(self.r.events, [], "the decoder logged decode-skip-gone itself")
        self.assertIsNone(self.r.decoding)

    def test_decode_ended_without_results_still_queued_again(self):
        todo = self.rec("c")
        self.r.decoding = (1, todo)
        gale_rx.Runner.decode_ended(self.r)
        self.assertEqual(self.r.decode_q, [(1, todo)])
        self.assertEqual(self.r.events[0], ("decode-requeued", "c.flac"))

    def gap_rec(self, stem, state="pending"):
        p = self.rec(stem)
        write(p[:-5] + ".results.json", json.dumps({"gap_redecode": state, "appc": {"not_covered_s": [[5.0, 13.0]]}}))
        return p

    def test_gap_pending_is_not_settled_done_is(self):
        gap, done = self.gap_rec("g"), self.gap_rec("h", "done")
        self.r.decode_q = [(0, gap), (0, done)]
        gale_rx.Runner.drop_settled(self.r)
        self.assertEqual(self.r.decode_q, [(0, gap)])
        self.assertEqual(self.r.events, [("decode-skip-done", "h.flac")])

    def test_gap_requeued_once_then_counted_as_a_try(self):
        gap = self.gap_rec("g")
        self.r.decoding = (0, gap)
        gale_rx.Runner.decode_ended(self.r)
        self.assertEqual(self.r.decode_q, [(0, gap)])
        self.assertEqual(self.r.events, [("decode-gap-requeued", "g.flac")])
        self.assertNotIn(gap, self.r.tries)
        self.assertNotIn(gap, self.r.retry_at, "the re-decode is not delayed")
        # the re-decode ended and the results still ask (it was killed before writing): a try, bounded
        self.r.decode_q = []
        for n in range(1, gale_rx.DECODE_TRIES + 1):
            self.r.decoding = (0, gap)
            gale_rx.Runner.decode_ended(self.r)
            self.assertEqual(self.r.tries[gap], n)
        self.assertEqual([e for e, _ in self.r.events].count("decode-gap-requeued"), 1)
        self.assertEqual(self.r.events[-1], ("decode-gave-up", "g.flac"))
        # the re-decode wrote its results (done): settled, not queued again
        self.r.decode_q = []
        write(gap[:-5] + ".results.json", json.dumps({"gap_redecode": "done"}))
        self.r.decoding = (0, gap)
        gale_rx.Runner.decode_ended(self.r)
        self.assertEqual(self.r.decode_q, [])
        self.assertNotIn(gap, self.r.tries)

    def test_unreadable_results_are_settled(self):
        p = self.rec("u")
        write(p[:-5] + ".results.json", "{not json")
        self.assertEqual(gale_rx.results_state(p), "done")
        self.r.decoding = (1, p)
        gale_rx.Runner.decode_ended(self.r)
        self.assertEqual((self.r.decode_q, self.r.events), ([], []))

    def test_start_queues_a_pending_gap_and_skips_done(self):
        day = datetime.datetime(2026, 11, 24, 12, 0, tzinfo=datetime.timezone.utc)
        d = os.path.join(self.d, "2026-11-24")
        os.makedirs(d)
        self.r.rec_root, self.r.conf = self.d, {"decode": "yes"}
        self.r.buffer_root, self.r.store_rec, self.r.store_ok = self.d, None, lambda: False
        self.r.clock = type("C", (), {"now": staticmethod(lambda: day)})()
        files = {}
        for stem, state in (("a_net", "pending"), ("b_net", "done"), ("c_net", None)):
            p = files[stem] = os.path.join(d, stem + ".flac")
            write(p, "F")
            write(p[:-5] + ".json", json.dumps({"closed": True, "kind": "net"}))
            if state:
                write(p[:-5] + ".results.json", json.dumps({"gap_redecode": state}))
        gale_rx.Runner.queue_undecoded(self.r)
        self.assertEqual(sorted(p for _, p in self.r.decode_q), [files["a_net"], files["c_net"]])
        self.assertEqual(self.r.gap_requeued, {files["a_net"]})
        self.assertEqual([e for e in self.r.events if e[0] != "decode-queue"], [("decode-gap-requeued", "a_net.flac")])
        # killed again after the start queued it: a try, not a second free re-decode
        self.r.decode_q, self.r.decoding = [], (0, files["a_net"])
        gale_rx.Runner.decode_ended(self.r)
        self.assertEqual(self.r.tries[files["a_net"]], 1)


    def test_start_queues_from_the_buffer_only(self):
        """Recordings are decoded where they were recorded, in the buffer; the store holds decoded
        sets only, so the start-up requeue never looks there."""
        day = datetime.datetime(2026, 11, 24, 12, 0, tzinfo=datetime.timezone.utc)
        buf = os.path.join(self.d, "buf")
        self.r.conf = {"decode": "yes"}
        self.r.buffer_root = buf
        self.r.clock = type("C", (), {"now": staticmethod(lambda: day)})()
        p = os.path.join(buf, "2026-11-24", "x_net.flac")
        write(p, "F")
        write(p[:-5] + ".json", json.dumps({"closed": False, "kind": "net"}))
        gale_rx.Runner.queue_undecoded(self.r)
        self.assertEqual([q for _, q in self.r.decode_q], [p])
        self.assertEqual(self.r.recover, {p}, "a leftover left open is decoded with --recover")
        src = open(TOOL).read().split("    def queue_undecoded(self):")[1].split("\n    def ")[0]
        self.assertNotIn("store", src.replace("the store holds decoded sets", ""))


class MoverHold(unittest.TestCase):
    """The mover never lands on a key (issue #98): Runner.mover_hold, poll_store and key_on on a runner with only
    the store and claim state, and a sleeping child standing in for flush-buffer."""

    class R(gale_rx.Runner):
        def __init__(self, t):
            self.t = t
            self.conf = {"store-check-s": "60", "mover-unit": "no"}  # a sleeping child, never systemd-run
            self.mover_in_unit, self.mover_unit_wait = False, 0.0
            self.store, self.store_logged, self.store_next = {"ok": True}, None, 0.0
            self.probe, self.stuck, self.event_writers = None, [], []
            self.recorded_evidence = gale_rx.deque(maxlen=gale_rx.HEARD_MAX)
            self.mover = None
            self.mover_reset()
            self.claims = {}
            self.decode_q, self.decoding, self.seg = [], None, None
            self.events = []

        def log(self, event, **kw):
            self.events.append((event, kw))

        def start_probe(self, mono):
            pass

        def buffer_files(self):
            return True

        def child_argv(self, *cmd):
            return [sys.executable, "-I", "-c", "import time; time.sleep(60)"]

    def setUp(self):
        self.r = self.R(self)
        self.c = {"radio": "ft897d", "keyed": False}
        self.r.claims = {"ft897d": self.c}
        self.addCleanup(self.kill)
        self.T = time.monotonic()  # the runner's clock is time.monotonic(), as key_on's mover_hold reads it

    def kill(self):
        for p in [self.r.mover] + self.r.stuck:
            if p is not None and p.poll() is None:
                p.send_signal(signal.SIGCONT)
                p.kill()
                p.wait(5)

    def state(self):
        """The mover's process state letter: T while stopped."""
        for _ in range(100):
            with open(f"/proc/{self.r.mover.pid}/stat") as f:
                st = f.read().rsplit(")", 1)[1].split()[0]
            if st in "TSR":
                return "T" if st == "T" else "run"
            time.sleep(0.01)
        return st

    def wait_state(self, want):
        for _ in range(200):
            if self.state() == want:
                return True
            time.sleep(0.01)
        return False

    def events(self):
        return [e for e, _ in self.r.events]

    def started(self, mono=None):
        self.r.poll_store(self.T if mono is None else mono)
        self.assertIsNotNone(self.r.mover, self.r.events)
        self.assertIn("buffer-flush-start", self.events())
        self.assertTrue(self.wait_state("run"))

    def test_station_mover_runs_in_its_own_user_service(self):
        with unittest.mock.patch.dict(os.environ, GALE_RX_BACKGROUND_UNITS="yes"), \
                unittest.mock.patch.object(gale_rx, "FlushProcess") as proc:
            self.r.poll_store(self.T)
            self.r.mover = None
        argv = proc.call_args.args[0]
        self.assertEqual(os.path.basename(argv[0]), "systemd-run")
        for arg in ("--user", "--unit=gale-rx-mover", "Nice=19", "IOSchedulingClass=idle", "CPUQuota=50%"):
            self.assertIn(arg, argv[:argv.index("--")])

    # -- the mover unit (issue #14): by default the mover runs outside the live receiver's cgroup
    def start_with(self, sr="/usr/bin/systemd-run", mono=None, **env):
        """One mover start with systemd-run at sr (None: not found) and FlushProcess a mock; its argv and kwargs."""
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(gale_rx, "systemd_bin", lambda name: sr), \
                unittest.mock.patch.object(gale_rx, "FlushProcess") as proc:
            self.r.poll_store(self.T if mono is None else mono)
            self.r.mover = None
        if not proc.call_args:
            return None, None
        return proc.call_args.args[0], proc.call_args.kwargs

    def assert_unit(self, argv):
        self.assertEqual(argv[0], "/usr/bin/systemd-run")
        head = argv[:argv.index("--")]
        for arg in ("--user", "--pipe", "--wait", "--unit=gale-rx-mover", "Nice=19", "IOSchedulingClass=idle",
                    "CPUQuota=50%", "--setenv=GALE_RX_MOVER_PIPE=yes"):
            self.assertIn(arg, head)
        self.assertEqual(argv[argv.index("--") + 1:], self.r.child_argv("flush-buffer"))

    def assert_child(self, argv, kw):
        self.assertNotIn("/usr/bin/systemd-run", argv)
        self.assertEqual(argv[-len(self.r.child_argv("flush-buffer")):], self.r.child_argv("flush-buffer"))
        self.assertIs(kw["preexec_fn"], gale_rx.background_preexec)

    def test_mover_unit_is_the_default(self):
        self.assertEqual(gale_rx.DEFAULTS["mover-unit"], "yes")
        del self.r.conf["mover-unit"]  # nothing set: the default
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("GALE_RX_BACKGROUND_UNITS", None)
            argv, _ = self.start_with()
        self.assert_unit(argv)
        self.assertTrue(self.r.mover_in_unit)
        self.assertIn(("buffer-flush-start", {"count": 0, "unit": True}), self.r.events)

    def test_mover_unit_no_runs_the_mover_as_a_child(self):
        argv, kw = self.start_with()  # the class's conf: mover-unit = no
        self.assert_child(argv, kw)
        self.assertFalse(self.r.mover_in_unit)
        self.assertIn(("buffer-flush-start", {"count": 0, "unit": False}), self.r.events)

    def test_station_units_ignore_mover_unit_no(self):
        argv, _ = self.start_with(GALE_RX_BACKGROUND_UNITS="yes")
        self.assert_unit(argv)

    def test_without_systemd_run_the_default_mover_falls_back_to_a_child(self):
        self.r.conf["mover-unit"] = "yes"
        argv, kw = self.start_with(sr=None)
        self.assert_child(argv, kw)
        self.assertIn("mover-unit-unavailable", self.events())

    def test_station_units_defer_the_mover_without_systemd_run(self):
        argv, _ = self.start_with(sr=None, GALE_RX_BACKGROUND_UNITS="yes")
        self.assertIsNone(argv)
        self.assertIn(("buffer-flush-deferred", {"why": "no systemd-run"}), self.r.events)

    def test_a_mover_unit_that_fails_to_start_backs_off_to_a_child(self):
        self.r.conf["mover-unit"] = "yes"
        failed = unittest.mock.Mock(returncode=1, worker_pid=None)
        failed.poll.return_value = 1
        self.r.mover, self.r.mover_in_unit = failed, True
        argv, kw = self.start_with(mono=self.T)  # reaps the failed run, then starts the next one as a child
        self.assertIn(("mover-unit-failed", {"exit": 1, "retry_s": gale_rx.UNIT_RETRY_S}), self.r.events)
        self.assert_child(argv, kw)
        self.r.store_next = 0.0
        argv, _ = self.start_with(mono=self.T + gale_rx.UNIT_RETRY_S + 1)  # after the back-off: the unit again
        self.assert_unit(argv)

    def test_a_mover_that_ran_in_its_unit_and_failed_is_no_unit_failure(self):
        self.r.conf["mover-unit"] = "yes"
        failed = unittest.mock.Mock(returncode=1, worker_pid=4242)  # the worker reported: flush-buffer failed
        failed.poll.return_value = 1
        self.r.mover, self.r.mover_in_unit = failed, True
        argv, _ = self.start_with()
        self.assertNotIn("mover-unit-failed", self.events())
        self.assert_unit(argv)

    def test_mover_unit_settings(self):
        """mover-unit is a host setting (GALE_RX_MOVER_UNIT wins over gale-rx.conf), forced on by the station
        units, and refused unless yes or no."""
        self.assertEqual(gale_rx.HOST_ENV["mover-unit"], "GALE_RX_MOVER_UNIT")
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, d, True)
        write(os.path.join(d, "gale-rx.conf"), "mover-unit = no\n")
        env = {k: v for k, v in os.environ.items() if k not in ("GALE_RX_MOVER_UNIT", "GALE_RX_BACKGROUND_UNITS")}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(gale_rx.load_conf(d)["mover-unit"], "no")
            os.environ["GALE_RX_MOVER_UNIT"] = "yes"
            self.assertEqual(gale_rx.load_conf(d)["mover-unit"], "yes")
            os.environ["GALE_RX_MOVER_UNIT"] = "no"
            os.environ["GALE_RX_BACKGROUND_UNITS"] = "yes"
            self.assertEqual(gale_rx.load_conf(d)["mover-unit"], "yes")
        with open(TOOL) as f:
            self.assertIn('raise Refused("mover-unit must be yes or no")', f.read())

    def test_a_running_mover_stops_at_the_order_and_goes_on_after_the_key(self):
        self.started()
        self.r.key_on(self.c)  # the order: the mover stops at once, before the order reaches the PTT owner
        self.assertTrue(self.r.mover_paused)
        self.assertTrue(self.wait_state("T"))
        self.assertIn("buffer-flush-paused", self.events())
        self.r.poll_store(self.T + 1)  # still keyed: still stopped
        self.assertEqual(self.state(), "T")
        self.r.key_off(self.c)
        self.r.poll_store(self.T + 2)
        self.assertFalse(self.r.mover_paused)
        self.assertTrue(self.wait_state("run"))
        held = [kw for e, kw in self.r.events if e == "buffer-flush-resumed"]
        self.assertEqual(len(held), 1)
        self.assertGreaterEqual(held[0]["held_s"], 0.0)

    def test_an_arq_frame_held_for_the_ptt_owner_holds_the_mover(self):
        self.started()
        self.c["arq_held"] = 3
        self.r.poll_store(self.T + 1)
        self.assertTrue(self.wait_state("T"))
        del self.c["arq_held"]
        self.r.poll_store(self.T + 2)
        self.assertTrue(self.wait_state("run"))

    def test_a_due_mover_waits_for_the_key_then_starts(self):
        self.c["keyed"] = True
        self.r.poll_store(self.T)
        self.assertIsNone(self.r.mover)
        self.assertTrue(self.r.mover_due)
        self.assertIn("buffer-flush-deferred", self.events())
        self.r.poll_store(self.T + 1)  # inside store-check-s, still keyed: nothing starts
        self.assertIsNone(self.r.mover)
        self.c["keyed"] = False
        self.r.poll_store(self.T + 2)  # the key is over: the due run starts at once, not at the next store check
        self.assertIsNotNone(self.r.mover)
        self.assertFalse(self.r.mover_due)

    def test_the_hold_is_bounded(self):
        self.c["keyed"] = True
        self.r.poll_store(self.T)  # due, deferred
        self.assertIsNone(self.r.mover)
        half = gale_rx.MOVER_HOLD_MAX_S / 2
        self.c["keyed"] = False
        self.r.poll_store(self.T + half)  # held half the bound before its start
        self.assertIsNotNone(self.r.mover)
        self.assertTrue(self.wait_state("run"))
        self.c["keyed"] = True
        self.r.poll_store(self.T + half + 1)
        self.assertTrue(self.wait_state("T"))
        self.r.poll_store(self.T + gale_rx.MOVER_HOLD_MAX_S + 2)  # past the bound in all: it goes on, keyed or not
        self.assertTrue(self.wait_state("run"))
        self.assertIn("buffer-flush-hold-bound", self.events())
        self.r.poll_store(self.T + gale_rx.MOVER_HOLD_MAX_S + 3)
        self.r.key_on(self.c)  # a later order in the same run: not held again
        self.assertEqual(self.state(), "run")
        # the run ends: the next run is held again
        self.r.mover.kill()
        self.r.mover.wait(5)
        self.r.poll_store(self.T + 1000)
        self.assertFalse(self.r.mover_unbound)
        self.assertIsNone(self.r.mover)  # still keyed: the next due run waits
        self.assertTrue(self.r.mover_due)

    def test_a_stopped_mover_takes_its_term_when_the_store_goes(self):
        self.started()
        self.r.key_on(self.c)
        self.assertTrue(self.wait_state("T"))
        p = self.r.mover
        self.r.set_store({"ok": False, "why": "store is not mounted (test)"})
        self.assertIsNone(self.r.mover)
        self.assertFalse(self.r.mover_paused)
        self.assertEqual(p.wait(5), -signal.SIGTERM)

    def test_no_frame_no_hold(self):
        self.started()
        self.r.poll_store(self.T + 1)
        self.assertEqual(self.state(), "run")
        self.assertNotIn("buffer-flush-paused", self.events())


class Overlap(unittest.TestCase):
    def test_overlap_rules(self):
        ov = [{"s": 10.0, "ms": 15.0, "window_s": [9.0, 11.015]}, {"s": 30.0, "ms": None}]
        self.assertEqual(gale_rx.overlapping(5, 8.99, ov), [])
        self.assertEqual(gale_rx.overlapping(5, 9.0, ov), [{"offset_s": 10.0, "ms": 15.0}])
        self.assertEqual(gale_rx.overlapping(11.0, 12, ov), [{"offset_s": 10.0, "ms": 15.0}])
        self.assertEqual(gale_rx.overlapping(11.02, 28.9, ov), [])
        self.assertEqual(gale_rx.overlapping(28.95, 29.5, ov), [{"offset_s": 30.0, "ms": None}])  # no window: 1 s slack
        r = {}
        gale_rx.mark_overruns(r, 0, 100, ov)
        self.assertEqual((r["unreliable"], len(r["overruns"])), ("overrun", 2))
        r = {}
        gale_rx.mark_overruns(r, 50, 60, ov)
        self.assertEqual(r, {})


class CutEnd(unittest.TestCase):
    def test_cut_covers_the_whole_span_through_fades(self):
        ce, pad, lo = gale_rx.cut_end, gale_rx.CUT_PAD_S, gale_rx.CUT_MIN_S
        # A short burst: at least CUT_MIN_S.
        self.assertEqual(ce(100.0, [(100.0, 102.0)], 300, 3600), 100.0 + lo)
        # A minutes-long message the burst finder splits at fades of 1, 3 and 6 s: one span.
        parts = [(100.0, 130.0), (131.0, 160.0), (163.0, 190.0), (196.0, 240.0)]
        self.assertEqual(ce(100.0, parts + [(400.0, 402.0)], 300, 3600), 240.0 + pad)
        # A candidate inside the span (a later preamble) is cut at the same end.
        self.assertEqual(ce(131.2, parts, 300, 3600), 240.0 + pad)
        # A gap longer than CUT_PAD_S ends the span.
        self.assertEqual(ce(100.0, [(100.0, 130.0), (130.0 + pad + 1, 200.0)], 300, 3600), 130.0 + pad)
        # Never past m110a-max-message-s or the recording.
        self.assertEqual(ce(100.0, [(100.0, 500.0)], 300, 3600), 400.0)
        self.assertEqual(ce(100.0, [(100.0, 105.0)], 300, 110.0), 110.0)
        # A preamble the burst finder did not see keeps the full cut.
        self.assertEqual(ce(50.0, [(100.0, 105.0)], 300, 3600), 350.0)

    def test_in_silent_copy(self):
        inside, g = gale_rx.in_silent_copy, gale_rx.SILENT_GUARD_S
        silent = [(9.9, 162.0)]
        self.assertTrue(inside(15.0, 14.9, silent))
        self.assertTrue(inside(162.0 - g, 162.0 - g - 0.1, silent), "the guard's own edge is inside")
        self.assertFalse(inside(162.0 - g + 0.1, 162.0 - g, silent), "a preamble may run past the copy")
        self.assertFalse(inside(9.9, 9.8, silent), "the copy would start before the silent one")
        self.assertFalse(inside(15.0, 14.9, []))


class Udev(unittest.TestCase):
    """The SCU-17's udev rules. munin's 99-greybeard-scu17-cat.rules (an ACL for a local user on munin's
    serial) is retired: the ports rule is gale-key's 99-greybeard-scu17-ports.rules (/dev/scu17-cat
    on interface 00, /dev/scu17-ptt on interface 01, root:gale-ptt 0660), and gale-rx adds the
    CODEC's rule, 71-greybeard-scu17-audio.rules."""
    UDEV = os.path.join(REPO, "tools", "udev")
    PORTS = os.path.join(UDEV, "99-greybeard-scu17-ports.rules")
    AUDIO = os.path.join(UDEV, "71-greybeard-scu17-audio.rules")

    def rule_lines(self, path):
        return [ln for ln in pathlib.Path(path).read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]

    def test_old_cat_rule_retired(self):
        self.assertFalse(os.path.exists(os.path.join(self.UDEV, "99-greybeard-scu17-cat.rules")))
        for doc in ("rx-scheduler.md", "ldg-tuner.md"):
            self.assertNotIn("99-greybeard-scu17-cat.rules", pathlib.Path(REPO, "docs", doc).read_text(), doc)

    def test_ports_rule_names_interface_00_cat_and_01_ptt(self):
        """The ports rule as scripts/install_gale_key.sh installs it: @SERIAL_MATCH@ becomes the
        ID_SERIAL_SHORT match, ahead of both names, and @STATION_USER@ the station user."""
        src = pathlib.Path(self.PORTS).read_text()
        inst = pathlib.Path(EXAMPLE, "scripts", "install_gale_key.sh").read_text()
        self.assertIn('MATCH="ENV{ID_SERIAL_SHORT}!=\\"$SERIAL\\", GOTO=\\"greybeard_scu17_ports_end\\""', inst)
        self.assertIn('s|^# @SERIAL_MATCH@\\$|$MATCH|', inst)
        match = 'ENV{ID_SERIAL_SHORT}!="TEST0000", GOTO="greybeard_scu17_ports_end"'
        rendered = re.sub(r"^# @SERIAL_MATCH@$", match, src, flags=re.M).replace("@STATION_USER@", "user")
        lines = [ln for ln in rendered.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        self.assertNotRegex("\n".join(lines), r"@[A-Z_]+@")
        cat = [k for k, ln in enumerate(lines) if 'SYMLINK+="scu17-cat"' in ln]
        ptt = [k for k, ln in enumerate(lines) if 'SYMLINK+="scu17-ptt"' in ln]
        self.assertEqual((len(cat), len(ptt)), (1, 1), lines)
        self.assertLess(lines.index(match), min(cat[0], ptt[0]), "the serial is matched before either name")
        c, t = lines[cat[0]], lines[ptt[0]]
        self.assertIn('ENV{ID_USB_INTERFACE_NUM}=="00"', c)
        self.assertIn("setfacl -m u:user:rw", c)
        self.assertIn('ENV{ID_USB_INTERFACE_NUM}=="01"', t)
        for need in ('OWNER:="root"', 'GROUP:="gale-ptt"', 'MODE:="0660"'):
            self.assertIn(need, t)
        self.assertNotIn("dialout", t, "interface 01 must not be the dialout group user is in")
        self.assertNotIn("uaccess", "\n".join(lines))

    def test_audio_rule(self):
        name = os.path.basename(self.AUDIO)
        # After 70-uaccess (which tags the node) and before 73-seat-late (which applies the ACL).
        self.assertTrue("70-uaccess.rules" < name < "73-seat-late.rules", name)
        lines = self.rule_lines(self.AUDIO)
        grant = [ln for ln in lines if "OWNER" in ln or "MODE" in ln or "TAG" in ln]
        self.assertEqual(len(grant), 1, lines)
        g = grant[0]
        for need in ('ATTRS{idVendor}=="08bb"', 'ATTRS{idProduct}=="29b3"', 'TAG-="uaccess"', 'OWNER="root"',
                     'MODE="0660"', 'GROUP="scu17-audio"'):
            self.assertIn(need, g)
        self.assertNotIn("SYMLINK", g)
        self.assertNotIn("10c4", g, "the audio rule touches no serial port")
        self.assertIn('SUBSYSTEM!="sound", GOTO=', "\n".join(lines))
        self.assertNotRegex("\n".join(lines), r"RUN|trigger")


class Scripts(unittest.TestCase):
    def test_bash_n(self):
        for s in ("install_rx_sched.sh", "install_rx_root_gangleri.sh"):
            p = subprocess.run(["bash", "-n", os.path.join(EXAMPLE, "scripts", s)], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)

    def test_installed_set_imports_rx_events(self):
        """The Python files install_rx_sched.sh installs are enough for gale_rx.py to load the RX
        event writer (rx_events.py, which needs daylog.py and content_check.py)."""
        src = pathlib.Path(EXAMPLE, "scripts", "install_rx_sched.sh").read_text().replace("\\\n", " ")
        line = next(ln for ln in src.splitlines() if ln.startswith("install -m 644") and "gale_rx.py" in ln)
        names = re.findall(r'"\$SRC/tools/([a-z0-9_]+\.py)"', line)
        for n in ("gale_rx.py", "rx_events.py", "daylog.py", "content_check.py"):
            self.assertIn(n, names)
        d = tempfile.mkdtemp(prefix="gale-rx-install-")
        self.addCleanup(shutil.rmtree, d, True)
        for n in names:
            shutil.copy(os.path.join(REPO, "tools", n), d)
        p = subprocess.run([sys.executable, "-I", "-c",
                            "import sys; sys.path.insert(0, sys.argv[1]); import gale_rx; "
                            "assert gale_rx.rx_events is not None; print(gale_rx.rx_events.__file__)", d],
                           capture_output=True, text=True, cwd=d)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.path.dirname(p.stdout.strip()), d, "loaded from the installed set")

    def test_install_never_enables_or_starts(self):
        src = pathlib.Path(EXAMPLE, "scripts", "install_rx_sched.sh").read_text()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#") and "say " not in ln)
        self.assertNotRegex(code, r"systemctl[^\n]*\b(enable|start|restart)\b")
        self.assertIn("Restart=on-failure", src)
        # The live unit outlives the installing session: its work dir never defaults to a job dir.
        self.assertIn("WORK=${GALE_RX_WORK:-}\n", src)
        self.assertNotIn("rx-sched-work", src)
        self.assertIn("Nice=0", src)
        self.assertNotIn("Nice=5", src)


# ---- Gangleri: the SCU-17 by its udev names, the unit, the defer ---------------------------------

INSTALL = os.path.join(EXAMPLE, "scripts", "install_rx_sched.sh")


class UdevNames(Base):
    """/dev/scu17-cat, the udev rule's name for interface 00, gets the by-id link's checks."""
    fixture_port = Ports.fixture_port
    set_env = Ports.set_env

    def udev_link(self, name, tty):
        dd = os.path.join(self.d, "dev")
        os.makedirs(dd, exist_ok=True)
        os.environ["GALE_RX_DEVDIR"] = dd + "/"
        self.addCleanup(os.environ.pop, "GALE_RX_DEVDIR", None)
        link = os.path.join(dd, name)
        os.symlink(f"/dev/{tty}", link)
        return link

    def test_scu17_cat_passes_identity_then_fake_guard(self):
        self.set_env()
        self.fixture_port("00", "00", tty="ttyUSB70")
        link = self.udev_link("scu17-cat", "ttyUSB70")
        # Identity holds; under --test-fakes a /dev/ttyUSB target is still never opened.
        with self.assertRaisesRegex(gale_rx.Refused, "pty"):
            gale_rx.check_cat_port(link, "TEST")

    def test_scu17_cat_on_interface_01_refused_by_sysfs(self):
        self.set_env()
        self.fixture_port("01", "01", tty="ttyUSB71")
        link = self.udev_link("scu17-cat", "ttyUSB71")
        with self.assertRaisesRegex(gale_rx.Refused, "interface 01, not"):
            gale_rx.check_cat_port(link, "TEST")

    def test_scu17_cat_serial_pinned(self):
        self.set_env()
        self.fixture_port("00", "00", tty="ttyUSB72", serial="OTHER", sys_serial="OTHER")
        link = self.udev_link("scu17-cat", "ttyUSB72")
        with self.assertRaisesRegex(gale_rx.Refused, "another USB serial"):
            gale_rx.check_cat_port(link, "TEST")
        with self.assertRaisesRegex(gale_rx.Refused, "scu17-serial"):
            gale_rx.check_cat_port(link, "")

    def test_scu17_ptt_refused_even_on_interface_00(self):
        self.set_env()
        self.fixture_port("00", "00", tty="ttyUSB73")
        for name in ("scu17-ptt", "scu17-cat2", "SCU17-cat", "scu17"):
            link = self.udev_link(name, "ttyUSB73")
            with self.assertRaisesRegex(gale_rx.Refused, "never opened", msg=name):
                gale_rx.check_cat_port(link, "TEST")
        for p in ("/dev/scu17-ptt", "/dev/scu17-cat", "/tmp/scu17-cat"):  # not the fixture's /dev
            with self.assertRaisesRegex(gale_rx.Refused, "never opened", msg=p):
                gale_rx.check_cat_port(p, "TEST")

    def test_scu17_cat_must_be_a_symlink(self):
        self.set_env()
        dd = os.path.join(self.d, "dev")
        write(os.path.join(dd, "scu17-cat"), "")
        os.environ["GALE_RX_DEVDIR"] = dd + "/"
        self.addCleanup(os.environ.pop, "GALE_RX_DEVDIR", None)
        with self.assertRaisesRegex(gale_rx.Refused, "symlink"):
            gale_rx.check_cat_port(os.path.join(dd, "scu17-cat"), "TEST")

    def test_without_fakes_the_real_names(self):
        gale_rx.FAKES = False
        self.assertEqual(gale_rx.dev_dir(), "/dev/")
        for p in ("/dev/scu17-ptt", "/dev/ttyUSB0", "/dev/serial/by-id/usb-Silicon_Labs_CP2105_x_TEST-if01-port0"):
            with self.assertRaises(gale_rx.Refused, msg=p):
                gale_rx.check_cat_port(p, "TEST")


class InstallRender(unittest.TestCase):
    """install_rx_sched.sh --render: the unit names the devices by their fixed names only."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gale-rx-render-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        os.makedirs(self.home)

    def render(self, *args):
        out = os.path.join(self.d, "out")
        shutil.rmtree(out, ignore_errors=True)
        env = dict(os.environ, HOME=self.home, GALE_RX_BUILD=os.path.join(self.d, "build"))
        env.pop("GALE_RX_WORK", None)
        p = subprocess.run(["bash", INSTALL, *args, "--render", out], capture_output=True, text=True, env=env)
        files = {}
        if os.path.isdir(out):
            for n in os.listdir(out):
                files[n] = pathlib.Path(out, n).read_text()
        return p, files

    def test_gangleri_profile(self):
        p, f = self.render("--profile", "gangleri")
        self.assertEqual(p.returncode, 0, p.stderr)
        unit = f["gale-rx.service"]
        lib = f"{self.home}/.local/lib/greybeard-ale/rx-sched"
        import grp
        import pwd
        me = pwd.getpwuid(os.getuid()).pw_name
        for need in ("Environment=GALE_RX_CAT_PORT=/dev/scu17-cat", "Environment=GALE_RX_AUDIO_CARD=CODEC",
                     "Environment=GALE_RX_PREFLIGHT=yes", "Environment=GALE_RX_CORE_PORT=4100",
                     f"User={me}\n", f"Group={grp.getgrgid(os.getgid()).gr_name}\n",
                     "SupplementaryGroups=scu17-audio\n", f"Environment=XDG_RUNTIME_DIR=/run/user/{os.getuid()}",
                     "WantedBy=multi-user.target",
                     f"ExecStart=/usr/bin/python3 -I {lib}/gale_rx.py run",
                     "Environment=GALE_RX_TERMINAL=gangleri", "Environment=GALE_RX_SCHEDULE_HOST=local",
                     "Environment=GALE_RX_SCHEDULE_PATH=greybeard-ale/local",
                     "Environment=GALE_RX_DECODE_CPU_QUOTA=150%", "Environment=GALE_RX_DEFER_LOAD=5.5",
                     "Nice=0", "RestartPreventExitStatus=2", "gale_rx.py run"):
            self.assertIn(need, unit)
        self.assertNotIn("CPUQuota=", unit)
        self.assertNotIn("gale-ptt", unit)
        self.assertNotIn("dialout", unit)
        self.assert_fixed_names(f)
        # Rendering touches no home directory: no unit, no WirePlumber file, no build.
        self.assertEqual(os.listdir(self.home), [])
        self.assertFalse(os.path.exists(os.path.join(self.d, "build")))
        self.assertEqual(f["51-greybeard-scu17-off.lua"],
                         pathlib.Path(REPO, "tools", "wireplumber", "51-greybeard-scu17-off.lua").read_text())
        self.assertNotIn("51-greybeard-scu17-off.conf", f)
        # The preflight runs in gale-rx's main process (GALE_RX_PREFLIGHT=yes), not as an
        # ExecStartPre=: systemd ignores RestartPreventExitStatus= for ExecStartPre=, so a refusing
        # preflight there was restarted until the start limit (install_rx_sched.sh; b21c293).
        self.assertNotIn("ExecStartPre=", unit)

    def test_real_values_override_the_profile(self):
        p, f = self.render("--profile", "gangleri", "--audio-card", "Scu17Codec",
                           "--unit-cpu-quota", "75%", "--defer-lag-s", "20", "--scanner-lag-file", "/run/user/1001/ale-scan.lag.json")
        self.assertEqual(p.returncode, 0, p.stderr)
        unit = f["gale-rx.service"]
        self.assertIn("Environment=GALE_RX_AUDIO_CARD=Scu17Codec", unit)
        self.assertIn("\nCPUQuota=75%\n", unit)
        self.assertNotIn("AUDIO_CARD=CODEC", unit)
        self.assertIn("Environment=GALE_RX_DEFER_LAG_S=20", unit)
        self.assertIn("Environment=GALE_RX_SCANNER_LAG_FILE=/run/user/1001/ale-scan.lag.json", unit)
        self.assert_fixed_names(f)

    def test_without_options_the_old_unit(self):
        p, f = self.render()
        self.assertEqual(p.returncode, 0, p.stderr)
        # Every install names all three transmit backends (f77c81ec, 533b3d7d), with no host settings.
        libdir = "%h/.local/lib/greybeard-ale/rx-sched"
        bindir = f"{libdir}/bin"
        self.assertEqual([ln for ln in f["gale-rx.service"].splitlines() if ln.startswith("Environment=")],
                         [f"Environment=GALE_M110A_TX_FILE={bindir}/m110a_tx_file",
                          f"Environment=GALE_APPC_TX={bindir}/appc_tx",
                          f"Environment=GALE_M110D_TX={bindir}/m110d_tx"])
        self.assertNotIn("CPUQuota", f["gale-rx.service"])
        self.assertNotIn("ExecStartPre", f["gale-rx.service"])
        self.assertNotIn("User=", f["gale-rx.service"])
        self.assertIn("ExecStart=/usr/bin/python3 -I %h/.local/lib/greybeard-ale/rx-sched/gale_rx.py run",
                      f["gale-rx.service"])
        self.assertIn("WantedBy=default.target", f["gale-rx.service"])
        self.assertEqual(sorted(f), ["gale-rx.service"])

    def test_numbers_and_ptt_refused(self):
        for args in (("--cat-port", "/dev/ttyUSB0"), ("--cat-port", "/dev/ttyUSB1"), ("--cat-port", "/dev/scu17-ptt"),
                     ("--cat-port", "/dev/ttyS0"), ("--cat-port", "/dev/ttyACM0"), ("--cat-port", "/dev/scu17-PTT"),
                     ("--cat-port", "/dev/serial/by-id/usb-Silicon_Labs_CP2105_X_TEST0000-if01-port0"),
                     ("--cat-port", "/dev/scu17"), ("--cat-port", "scu17-cat"),
                     ("--audio-card", "0"), ("--audio-card", "1"), ("--audio-card", "hw:1"),
                     ("--audio-card", "hw:CARD=1,DEV=0"), ("--audio-card", "CODEC,DEV=0"),
                     ("--decode-cpu-quota", "150"), ("--decode-cpu-quota", "0%"), ("--unit-cpu-quota", "x%"),
                     ("--defer-load", "0"), ("--defer-load", "-1"), ("--defer-load", "a"),
                     ("--scanner-lag-file", "rel/path"), ("--wireplumber-off", "8bb:2902"),
                     ("--terminal", "../x"), ("--schedule-local", "../etc"), ("--profile", "munin"),
                     ("--system-unit", "gale-ptt"), ("--system-unit", "dialout"), ("--system-unit", "Bad Group"),
                     ("--core-port", "0"), ("--core-port", "70000"), ("--core-port", "x")):
            p, f = self.render("--profile", "gangleri", *args)
            self.assertEqual(p.returncode, 2, (args, p.stderr))
            self.assertEqual(f, {}, args)

    def test_by_id_if00_accepted(self):
        p, f = self.render("--cat-port", "/dev/serial/by-id/usb-Silicon_Labs_CP2105_Dual_X_TEST0000-if00-port0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_fixed_names(f)

    def assert_fixed_names(self, files):
        for name, text in files.items():
            self.assertNotRegex(text, r"ttyUSB|ttyS[0-9]|ttyACM", name)
            self.assertNotRegex(text, r"hw:[0-9]|CARD=[0-9]|plughw:[0-9]|card[0-9]", name)
            self.assertNotRegex(text.lower(), r"ptt|if01|dialout", name)

    def test_installer_source_names_no_number(self):
        src = pathlib.Path(INSTALL).read_text()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        self.assertNotRegex(code, r"/dev/ttyUSB[0-9]|hw:[0-9]|CARD=[0-9]")
        self.assertNotIn("gale_key", src)


class HostSettings(Base):
    def test_unit_environment_wins_over_the_conf(self):
        self.conf(**{"audio-card": "CODEC", "terminal": "munin", "cat-port": "/dev/serial/by-id/x"})
        env = {"GALE_RX_CAT_PORT": "/dev/scu17-cat", "GALE_RX_AUDIO_CARD": "SCU17", "GALE_RX_TERMINAL": "gangleri",
               "GALE_RX_DECODE_CPU_QUOTA": "150%", "GALE_RX_DEFER_LOAD": "5.0"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            c = gale_rx.load_conf(self.priv)
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual((c["cat-port"], c["audio-card"], c["terminal"]), ("/dev/scu17-cat", "SCU17", "gangleri"))
        # The store folder for the recordings and listings: STORE/greybeard-ale/gangleri/rx897, the
        # folder of the radio table's row (e3854cd). The table is the test user's, as on a station it
        # is root's (table_owner_uid), so it is believed, as in test_stream_of_names_the_radio_of_the_row.
        with unittest.mock.patch.object(gale_rx, "table_owner_uid", return_value=os.getuid()):
            self.assertEqual(gale_rx.recordings_dir(c), os.path.join(self.d, "store", "greybeard-ale", "gangleri", "rx897"))
            self.assertEqual(gale_rx.recordings_dir(c, "captures"),
                             os.path.join(self.d, "store", "greybeard-ale", "gangleri", "rx897", "captures"))
            self.assertNotIn("amateur", gale_rx.recordings_dir(c))
        self.assertIn("CPUQuota=150%", gale_rx.decode_unit_props(c))

    def test_decode_unit_gets_the_host_environment(self):
        gale_rx.FAKES = False
        r = object.__new__(gale_rx.Runner)
        old = os.environ.get("GALE_RX_AUDIO_CARD")
        os.environ["GALE_RX_AUDIO_CARD"] = "SCU17"
        try:
            self.assertEqual(r.unit_env().get("GALE_RX_AUDIO_CARD"), "SCU17")
        finally:
            os.environ.pop("GALE_RX_AUDIO_CARD") if old is None else os.environ.__setitem__("GALE_RX_AUDIO_CARD", old)

    def test_card_by_id_from_the_unit(self):
        write(os.path.join(self.d, "asound", "SCU17", "id"), "SCU17\n", 0o644)
        env = dict(self.env, GALE_RX_AUDIO_CARD="SCU17")
        self.conf(**{"audio-card": "CODEC"})
        p = self.run_tool("check", env=env)
        out = json.loads(p.stdout)
        self.assertEqual(out["audio"], "hw:CARD=SCU17,DEV=0")
        self.assertEqual(out["store"]["terminal"], "testterm")
        env["GALE_RX_TERMINAL"] = "gangleri"
        out = json.loads(self.run_tool("check", env=env).stdout)
        self.assertEqual(out["store"]["terminal"], "gangleri")

    def test_store_fallback_on_gangleri(self):
        """The store probe for greybeard-ale/gangleri: unusable while the store is not mounted or the
        terminal folder is missing, and recordings stay in the buffer (never on the bare mount point)."""
        c = dict(gale_rx.DEFAULTS, store=os.path.join(self.d, "store"), terminal="gangleri")
        gale_rx.FAKES = True
        old = os.environ.get("GALE_RX_TEST_STORE_USABLE")
        try:
            os.environ["GALE_RX_TEST_STORE_USABLE"] = "0"
            self.assertFalse(gale_rx.probe_store(c)["ok"])
            os.environ["GALE_RX_TEST_STORE_USABLE"] = "1"
            os.makedirs(os.path.join(self.d, "store"))
            st = gale_rx.probe_store(c)
            self.assertFalse(st["ok"], st)  # mounted, but no greybeard-ale/gangleri folder: never made
            self.assertFalse(os.path.exists(os.path.join(self.d, "store", "greybeard-ale")))
            os.makedirs(os.path.join(self.d, "store", "greybeard-ale", "gangleri"))
            c["min-free-gb"] = "0"
            self.assertTrue(gale_rx.probe_store(c)["ok"])
        finally:
            os.environ.pop("GALE_RX_TEST_STORE_USABLE") if old is None \
                else os.environ.__setitem__("GALE_RX_TEST_STORE_USABLE", old)
        self.assertEqual(gale_rx.buffer_root(self.priv, c), os.path.join(self.priv, "rec"))

    def test_local_schedule_copy(self):
        local = os.path.join(self.remote, "greybeard-ale", "local")
        self.conf(**{"schedule-host": "local", "schedule-path": local})
        env = dict(self.env, GALE_RX_SCP="/bin/false")  # scp is never run for a local copy
        p = self.run_tool("refresh-schedule", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        link = os.path.join(self.priv, "schedule")
        self.assertEqual(pathlib.Path(link, "net_schedule.txt").read_text(), schedule_text())
        for n, txt in PLANS.items():
            self.assertEqual(pathlib.Path(link, "net_plans", n).read_text(), txt)
            self.assertEqual(os.stat(os.path.join(link, "net_plans", n)).st_mode & 0o777, 0o600)
        first = os.path.realpath(link)
        self.assertEqual(pathlib.Path(local, "net_schedule.txt").read_text(), schedule_text(), "the source unchanged")
        self.conf(**{"schedule-host": "local", "schedule-path": os.path.join(self.d, "nowhere")})
        p = self.run_tool("refresh-schedule", env=env)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(os.path.realpath(link), first, "a failed copy keeps the old one")
        log = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assertIn("local: FileNotFoundError", log)
        self.assert_no_frequency([("stderr", p.stderr), ("log", log)])

    def test_decode_limits_refused(self):
        base = dict(gale_rx.DEFAULTS)
        gale_rx.check_decode_limits(base)
        gale_rx.check_decode_limits(dict(base, **{"decode-cpu-quota": "150%", "defer-load": "5.0", "defer-lag-s": "30",
                                                  "scanner-lag-file": "/run/x.json", "defer-check-s": "60"}))
        for k, v in (("decode-cpu-quota", "150"), ("decode-cpu-quota", "0%"), ("decode-cpu-quota", "10000%"),
                     ("defer-load", "0"), ("defer-load", "-2"), ("defer-load", "nan"), ("defer-load", "inf"),
                     ("defer-lag-s", "x"), ("scanner-lag-file", "rel.json"), ("defer-check-s", "0"),
                     ("defer-check-s", "abc")):
            with self.assertRaises(gale_rx.Refused, msg=(k, v)):
                gale_rx.check_decode_limits(dict(base, **{k: v}))
        self.conf(**{"defer-load": "-1"})
        p = self.run_tool("run", timeout=30)
        self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, p.stderr)
        self.assertIn("defer-load", p.stderr)
        self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]))


class DeferLogic(unittest.TestCase):
    """defer_reason against a fake /proc/loadavg and a fake scanner lag file."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gale-rx-defer-")
        self.addCleanup(shutil.rmtree, self.d, True)
        gale_rx.FAKES = True
        self.addCleanup(setattr, gale_rx, "FAKES", False)
        self.load = os.path.join(self.d, "loadavg")
        os.environ["GALE_RX_LOADAVG"] = self.load
        self.addCleanup(os.environ.pop, "GALE_RX_LOADAVG", None)
        self.lag = os.path.join(self.d, "lag.json")
        self.conf = dict(gale_rx.DEFAULTS, **{"defer-load": "5.0", "defer-lag-s": "30", "scanner-lag-file": self.lag})

    def set_load(self, l1):
        write(self.load, f"{l1:.2f} 1.00 1.00 3/900 12345\n")

    def set_lag(self, lag, age=0.0):
        write(self.lag, json.dumps({"t": time.time() - age, "lag_s": lag}))

    def test_load(self):
        self.set_lag(0)
        self.set_load(4.99)
        self.assertEqual(gale_rx.defer_reason(self.conf)[0], None)
        self.set_load(5.0)
        self.assertEqual(gale_rx.defer_reason(self.conf)[0], None, "at the limit: not over it")
        self.set_load(5.01)
        why, detail = gale_rx.defer_reason(self.conf)
        self.assertEqual(why, "load")
        self.assertEqual(detail["load"], 5.01)

    def test_lag(self):
        self.set_load(1.0)
        self.set_lag(29.9)
        self.assertEqual(gale_rx.defer_reason(self.conf)[0], None)
        self.set_lag(30.5)
        self.assertEqual(gale_rx.defer_reason(self.conf)[0], "scanner-lag")

    def test_lag_that_cannot_be_read_holds_nothing(self):
        self.set_load(1.0)
        why, detail = gale_rx.defer_reason(self.conf)
        self.assertEqual((why, detail["lag"]), (None, "missing"))
        self.set_lag(500, age=gale_rx.LAG_MAX_AGE_S + 5)
        self.assertEqual(gale_rx.defer_reason(self.conf), (None, {"load": 1.0, "lag_s": None, "lag": "stale"}))
        for bad in ("{", "[]", '{"t": 1}', '{"t": "x", "lag_s": 3}', '{"t": NaN, "lag_s": 900}'):
            write(self.lag, bad)
            why, detail = gale_rx.defer_reason(self.conf)
            self.assertEqual(why, None, bad)
            self.assertIn(detail["lag"], ("unreadable", "stale"), bad)

    def test_load_unreadable_and_off(self):
        self.set_lag(0)
        self.assertEqual(gale_rx.defer_reason(self.conf)[0], None)  # no loadavg file
        self.set_load(50)
        self.set_lag(900)
        off = dict(self.conf, **{"defer-load": "", "defer-lag-s": ""})
        self.assertEqual(gale_rx.defer_reason(off), (None, {}))
        self.assertEqual(gale_rx.defer_reason(dict(self.conf, **{"defer-load": ""}))[0], "scanner-lag")
        self.assertEqual(gale_rx.defer_reason(dict(self.conf, **{"defer-lag-s": ""}))[0], "load")
        self.assertEqual(gale_rx.defer_reason(dict(self.conf, **{"scanner-lag-file": "", "defer-load": ""}))[0], None)

    def test_without_fakes_the_real_loadavg(self):
        gale_rx.FAKES = False
        self.assertEqual(gale_rx.loadavg_path(), "/proc/loadavg")


class DeferRun(Base):
    """A decode waits while the fake load is over defer-load, and starts once it drops."""
    run_for = Recorder.run_for

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()

    def test_decode_waits_for_the_load(self):
        import numpy as np
        import gale_flac
        d = os.path.join(self.priv, "rec", "2026-11-24")
        os.makedirs(d)
        flac = os.path.join(d, "20261124T110000Z_park.flac")
        w = gale_flac.FlacWriter(flac, 48000, 1)
        w.write(np.zeros(48000 * 2, dtype="<i2").tobytes())
        w.close()
        write(flac[:-5] + ".json", json.dumps({"closed": True, "kind": "park"}))
        load = os.path.join(self.d, "loadavg")
        write(load, "9.50 9.00 8.00 7/900 1\n")
        self.env.update(FAKE_ARECORD_PLAN="busy", GALE_RX_LOADAVG=load)
        lowered = []

        def until():
            ev = [e["event"] for e in self.log_events()]
            if "decode-deferred" in ev and not lowered:
                self.assertNotIn("decode-start", ev)
                time.sleep(2)  # held: still no decode
                self.assertNotIn("decode-start", [e["event"] for e in self.log_events()])
                write(load, "0.50 1.00 1.00 1/900 1\n")
                lowered.append(1)
            return "decode-done" in ev

        self.run_for(0, clock="2026-11-24T12:00:00Z,1", decode="yes", until=until, timeout=120, after=0,
                     **{"m110a-offsets": "0", "defer-load": "5.0", "defer-check-s": "1"})
        ev = [e for e in self.log_events() if e["event"] in ("decode-deferred", "decode-resumed", "decode-start")]
        self.assertEqual([e["event"] for e in ev], ["decode-deferred", "decode-resumed", "decode-start"], ev)
        self.assertEqual(ev[0]["why_code"], "load")
        self.assertEqual(ev[0]["load"], 9.5)


class ReceiveOnlyGangleri(unittest.TestCase):
    def test_source_opens_scu17_ptt_nowhere(self):
        src = pathlib.Path(TOOL).read_text()
        tree = ast.parse(src)
        # scu17-ptt is named only as the constant and in the refusal text, never as a path opened.
        docs = {ast.get_docstring(n, clean=False) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))}
        lits = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                and "scu17-ptt" in n.value.lower() and "never opened" not in n.value and n.value not in docs]
        self.assertEqual(lits, ["scu17-ptt"])  # UDEV_PTT, used in the refusal text only
        uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "UDEV_PTT"]
        texts = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)
                 and any(isinstance(v, ast.FormattedValue) and getattr(v.value, "id", "") == "UDEV_PTT"
                         for v in n.values)]
        # Its definition, refusal texts (the CAT port check and the preflight's ptt check), and the
        # preflight's os.access check of /dev/scu17-ptt, which opens nothing.
        pre = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "preflight")
        in_pre = [n for n in ast.walk(pre) if isinstance(n, ast.Name) and n.id == "UDEV_PTT"]
        in_texts = [n for t in texts for n in ast.walk(t) if isinstance(n, ast.Name) and n.id == "UDEV_PTT"]
        self.assertEqual(len(uses), 1 + len(set(map(id, in_pre)) | set(map(id, in_texts))),
                         "UDEV_PTT is used only in refusal texts and the preflight's check")
        calls = {ast.unparse(n.func) for n in ast.walk(pre) if isinstance(n, ast.Call)}
        self.assertFalse({c for c in calls if c in ("open", "os.open", "io.open") or c.endswith("Serial")}, calls)
        self.assertIn("os.access", calls)
        self.assertEqual(len(texts), 2)
        for t in texts:
            u = ast.unparse(t)
            self.assertTrue("never opened" in u or "REFUSED" in u, u)
        self.assertNotIn("gale_key", src.replace("never imports gale_key", ""))

    def test_decode_unit_props_only_add_the_quota(self):
        c = dict(gale_rx.DEFAULTS, **{"decode-cpu-quota": "150%"})
        props = gale_rx.decode_unit_props(c)
        self.assertEqual(props[:len(gale_rx.DECODE_UNIT_PROPS)], gale_rx.DECODE_UNIT_PROPS)
        self.assertEqual(props[-1], "CPUQuota=150%")
        self.assertNotIn("CPUQuota", " ".join(gale_rx.decode_unit_props(gale_rx.DEFAULTS)))
        for p in ("Nice=19", "IOSchedulingClass=idle", "CPUWeight=idle"):
            self.assertIn(p, props)



class RootSteps(unittest.TestCase):
    SCRIPT = os.path.join(EXAMPLE, "scripts", "install_rx_root_gangleri.sh")

    def test_dry_run_lists_the_steps_and_runs_none(self):
        d = tempfile.mkdtemp(prefix="gale-rx-root-")
        self.addCleanup(shutil.rmtree, d, True)
        sudo = os.path.join(d, "sudo")
        write(sudo, f"#!/bin/sh\necho ran >> {d}/sudo.log\n", 0o755)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}")
        p = subprocess.run(["bash", self.SCRIPT, "--dry-run"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "sudo.log")), "a dry run runs nothing")
        self.assertIn("sudo udevadm control --reload", p.stderr)
        self.assertRegex(p.stderr, r"sudo groupadd --system scu17-audio|group scu17-audio already there")
        self.assertIn("no staged unit", p.stderr)
        self.assertRegex(p.stderr, r"sudo install -m 644 \S+/tools/udev/71-greybeard-scu17-audio.rules /etc/udev/rules.d/"
                         r"|71-greybeard-scu17-audio.rules already current")
        self.assertRegex(p.stderr, r"sudo apt-get install -y python3-serial|pyserial already importable")
        self.assertEqual(subprocess.run(["bash", self.SCRIPT, "--now"], capture_output=True).returncode, 2)

    def test_never_triggers(self):
        src = pathlib.Path(self.SCRIPT).read_text()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#") and "say " not in ln)
        self.assertNotIn("trigger", code)
        # Step 5 enables gale-rx.service by name, to start at boot, never --now, and asks first
        # whether it is enabled (7fcd84e; tests/test_install_rx_root.py Enable): those two lines
        # alone, and nothing else starts, enables or masks a unit.
        step5 = ['elif systemctl is-enabled --quiet gale-rx.service 2>/dev/null; then',
                 'step "5. gale-rx enabled, to start at boot (not started now)" sudo systemctl enable gale-rx.service']
        lines = [ln.strip() for ln in code.splitlines()]
        for ln in step5:
            self.assertEqual(lines.count(ln), 1, ln)
        self.assertNotIn("--now", code)
        rest = "\n".join(ln for ln in lines if ln not in step5)
        self.assertNotRegex(rest, r"systemctl[^\n]*(\bstart\b|enable|mask)")
        restarts = re.findall(r"systemctl[^\n]*restart[^\n]*", code)
        # The tables step (roadmap #18 stage 1 item 7) restarts the programs that read the tables,
        # one at a time and only those running now: the one try-restart is in the branch a unit
        # reaches after is-active said it runs. A unit that is not running is never started
        # (tests/test_install_rx_root.py runs the step: its order, its waits and its checks).
        tables = [r for r in restarts if "try-restart" in r]
        self.assertEqual(tables, ['systemctl try-restart "$u"; then'], restarts)
        self.assertIn('    if ! systemctl is-active --quiet "$u" 2>/dev/null; then\n'
                      '    elif [ ${#problems[@]} != 0 ]; then\n'
                      '      left+=("$u")\n'
                      '    elif ! step "10. $u, which reads the tables" $SUDO systemctl try-restart "$u"; then\n', code)
        restarts = [r for r in restarts if r not in tables]
        self.assertEqual(len(restarts), 2, restarts)
        self.assertTrue(all(r.rstrip().endswith("restart wireplumber") for r in restarts), restarts)
        self.assertIn('if [ -n "$RESTART_WP" ]; then', code)
        self.assertNotIn("usermod", code)
        self.assertNotIn("gpasswd", code)
        self.assertNotRegex(code, r"groupadd[^\n]*gale-ptt")

    def test_staged_unit_checked_before_install(self):
        d = tempfile.mkdtemp(prefix="gale-rx-root-")
        self.addCleanup(shutil.rmtree, d, True)
        write(os.path.join(d, "sudo"), f"#!/bin/sh\necho \"$@\" >> {d}/sudo.log\n", 0o755)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", HOME=os.path.join(d, "home"))
        os.makedirs(env["HOME"])
        r = subprocess.run(["bash", INSTALL, "--profile", "gangleri", "--render", os.path.join(d, "r")],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        good = pathlib.Path(d, "r", "gale-rx.service").read_text()
        staged = os.path.join(d, "staged.service")
        env["GALE_RX_STAGED_UNIT"] = staged
        for bad in (good.replace("SupplementaryGroups=scu17-audio", "SupplementaryGroups=scu17-audio gale-ptt"),
                    good.replace("SupplementaryGroups=scu17-audio\n", ""),
                    good.replace("gale_rx.py run", "gale_key.py key")):
            write(staged, bad)
            p = subprocess.run(["bash", self.SCRIPT, "--dry-run"], capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 2, p.stderr)
        write(staged, good)
        p = subprocess.run(["bash", self.SCRIPT, "--dry-run"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"sudo install -m 644 {staged} /etc/systemd/system/gale-rx.service", p.stderr)
        self.assertIn("sudo systemctl daemon-reload", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "sudo.log")))


# gale_rx.py with its /dev/serial/by-id/ prefix in a folder of the test: a link there leads to a pty.
BYID_MAIN = """import sys
sys.path.insert(0, {tools!r})
import gale_rx
gale_rx.BY_ID = {byid!r}
sys.exit(gale_rx.main(sys.argv[1:]))
"""


class RowCatPort(Base):
    """A radio table row that names its cat_port needs no scu17-serial: its adapter need not have a serial number."""

    def setUp(self):
        super().setUp()
        self.byid = os.path.join(self.d, "by-id") + "/"
        os.makedirs(self.byid)
        self.link = self.byid + "usb-Test_Adapter-if00-port0"
        self.pty = FakeFT897()
        self.addCleanup(self.pty.close)
        os.symlink(self.pty.path, self.link)
        self.proc = None
        self.addCleanup(self.stop)
        self.main = os.path.join(self.d, "byid_main.py")
        write(self.main, BYID_MAIN.format(tools=os.path.join(REPO, "tools"), byid=self.byid), 0o644)

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.communicate(timeout=30)

    def row(self, **cols):
        table = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        next(r for r in table["radios"] if r["transmit"]).update(cols)
        write(self.radio_table, json.dumps(table), 0o644)
        self.conf(**{"scu17-serial": ""})

    def tool(self, cmd, env=None):
        return [sys.executable, "-I", self.guard, self.guard_log, self.main, "--private", self.priv, "--test-fakes",
                cmd], env or self.env

    def test_the_controller_starts_and_tunes_with_no_serial_number(self):
        self.row(cat_port=self.link)
        argv, env = self.tool("refresh-schedule")
        self.assertEqual(subprocess.run(argv, env=env, capture_output=True, timeout=60).returncode, 0)
        argv, env = self.tool("check")
        out = json.loads(subprocess.run(argv, env=env, capture_output=True, text=True,
                                        timeout=60).stdout.strip().splitlines()[-1])
        self.assertEqual(out["cat_port"], "the radio table's cat_port")
        argv, env = self.tool("run", dict(self.env, GALE_RX_TEST_CLOCK="2026-11-23T01:00:00Z,1"))
        self.proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        end = time.monotonic() + 40
        while self.pty.freq != NET_HZ and self.proc.poll() is None and time.monotonic() < end:
            time.sleep(0.2)
        self.assertEqual((self.proc.poll(), self.pty.freq), (None, NET_HZ), self.log_events()[-5:])
        self.stop()
        self.assertEqual((self.proc.returncode, self.bad_opens()), (0, []))


class Preflight(Base):
    """gale_rx.py preflight, against fake sysfs, /dev, systemctl and udevadm."""
    fixture_port = Ports.fixture_port

    def setUp(self):
        super().setUp()
        self.dev = os.path.join(self.d, "dev")
        os.makedirs(self.dev)
        self.env["GALE_RX_DEVDIR"] = self.dev + "/"
        # interface 00 and 01 of one SCU-17 (serial TEST): two ports under one USB device
        self.fixture_port("00", "00", tty="ttyUSB80")
        sys_root = self.env["GALE_RX_SYSFS"]
        dev01 = os.path.join(sys_root, "devices", "usb1", "1-1", "1-1:1.1", "ttyUSB81")
        os.makedirs(dev01)
        write(os.path.join(os.path.dirname(dev01), "bInterfaceNumber"), "01\n")
        os.makedirs(os.path.join(sys_root, "class", "tty", "ttyUSB81"))
        os.symlink(dev01, os.path.join(sys_root, "class", "tty", "ttyUSB81", "device"))
        write(os.path.join(self.dev, "ttyUSB80"), "", 0o600)
        write(os.path.join(self.dev, "ttyUSB81"), "", 0o000)  # root:gale-ptt 0660, user not in gale-ptt
        os.symlink("/dev/ttyUSB80", os.path.join(self.dev, "scu17-cat"))
        os.symlink("ttyUSB81", os.path.join(self.dev, "scu17-ptt"))
        self.fake_systemctl("masked")
        self.fake_udevadm(ignore=False)
        # /proc/asound/CODEC -> card1, as on Gangleri; the capture node /dev/snd/pcmC1D0c
        asound = self.env["GALE_RX_ASOUND"]
        shutil.rmtree(os.path.join(asound, "CODEC"))
        write(os.path.join(asound, "card1", "id"), "CODEC\n", 0o644)
        os.symlink("card1", os.path.join(asound, "CODEC"))
        for n in ("controlC1", "pcmC1D0c", "pcmC1D0p"):
            write(os.path.join(self.dev, "snd", n), "", 0o660)
        write(os.path.join(self.dev, "snd", "controlC0"), "", 0o600)  # another card: not looked at
        import grp
        self.env["GALE_RX_TEST_AUDIO_GROUP"] = grp.getgrgid(os.getgid()).gr_name
        self.env["GALE_RX_TEST_ROOT_UID"] = str(os.getuid())
        self.wp_rule = os.path.join(self.d, "etc", "wireplumber", "main.lua.d", "51-greybeard-scu17-off.lua")
        write(self.wp_rule, pathlib.Path(REPO, "tools", "wireplumber", "51-greybeard-scu17-off.lua").read_text(), 0o644)
        self.env["GALE_RX_TEST_WP_RULE"] = self.wp_rule
        self.proc = os.path.join(self.d, "proc")
        os.makedirs(self.proc)
        self.env["GALE_RX_PROC"] = self.proc

    def fake_systemctl(self, state):
        p = os.path.join(self.d, "bin", "systemctl")
        write(p, f"#!/bin/sh\n[ \"$1\" = is-enabled ] && {{ echo {state}; exit 0; }}\nexit 1\n", 0o755)
        self.env["GALE_RX_SYSTEMCTL"] = p

    def fake_udevadm(self, ignore):
        p = os.path.join(self.d, "bin", "udevadm")
        body = "echo ID_MM_DEVICE_IGNORE=1" if ignore else "echo ID_VENDOR_ID=10c4"
        write(p, f"#!/bin/sh\n{body}\n", 0o755)
        self.env["GALE_RX_UDEVADM"] = p

    def preflight(self, **conf):
        conf.setdefault("cat-port", os.path.join(self.dev, "scu17-cat"))
        self.conf(**conf)
        p = self.run_tool("preflight")
        return p.returncode, json.loads(p.stdout)

    def test_all_checks_pass(self):
        rc, out = self.preflight()
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["ok"])
        self.assertTrue(out["modemmanager"].startswith("ok: masked"))
        self.assertTrue(out["ptt"].startswith("ok"))
        self.assertTrue(out["cat_port"].startswith("ok"))
        self.assertTrue(out["groups"].startswith("ok"))
        self.assertTrue(out["audio"].startswith("ok"))
        self.assertTrue(out["codec_sessions"].startswith("ok"), out)
        self.assertNotRegex(json.dumps(out), r"ttyUSB[0-9]|card[0-9]|pcmC[0-9]")

    def in_process(self, **conf):
        """preflight() in this process, with the fixtures' environment (for what a subprocess
        cannot be given: the process's own groups)."""
        keys = [k for k in self.env if k.startswith("GALE_RX_")]
        old = {k: os.environ.get(k) for k in keys}
        os.environ.update({k: self.env[k] for k in keys})
        gale_rx.FAKES = True
        try:
            c = dict(gale_rx.DEFAULTS, **{"scu17-serial": "TEST", "audio-card": "CODEC",
                                          "cat-port": os.path.join(self.dev, "scu17-cat"), **conf})
            return gale_rx.preflight(c)
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_a_row_with_its_own_ports_needs_no_serial_number(self):
        byid = os.path.join(self.d, "row-by-id") + "/"
        os.makedirs(byid)
        ports = {"cat_port": byid + "usb-Test_A-if00-port0", "ptt_port": byid + "usb-Test_B-if00-port0"}
        os.symlink(os.path.join(self.dev, "ttyUSB80"), ports["cat_port"])
        os.symlink(os.path.join(self.dev, "ttyUSB81"), ports["ptt_port"])
        table = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        next(r for r in table["radios"] if r["transmit"]).update(ports)
        write(self.radio_table, json.dumps(table), 0o644)
        with unittest.mock.patch.object(gale_rx, "BY_ID", byid):
            ok, res = self.in_process(**{"scu17-serial": "", "radio-table": self.radio_table})
            self.assertEqual((ok, res["cat_port"]), (True, "ok: the radio table's cat_port"), res)
            os.chmod(os.path.join(self.dev, "ttyUSB81"), 0o600)
            ok, res = self.in_process(**{"scu17-serial": "", "radio-table": self.radio_table})
            self.assertEqual((ok, res["ptt"]), (False, "REFUSED: this user can open the PTT port (2 name(s))"), res)

    def test_holding_the_ptt_group_refused(self):
        import grp
        ok, res = self.in_process()
        self.assertTrue(ok, res)
        orig = gale_rx.PTT_GROUP
        gale_rx.PTT_GROUP = grp.getgrgid(os.getgid()).gr_name  # a group this process does hold
        try:
            ok, res = self.in_process()
        finally:
            gale_rx.PTT_GROUP = orig
        self.assertFalse(ok)
        self.assertIn("REFUSED", res["groups"])
        self.assertEqual(gale_rx.PTT_GROUP, "gale-ptt")

    def holder(self, pid, comm, node):
        d = os.path.join(self.proc, str(pid))
        write(os.path.join(d, "comm"), comm + "\n")
        os.makedirs(os.path.join(d, "fd"))
        os.symlink(os.path.join(self.dev, "snd", node), os.path.join(d, "fd", "7"))

    def test_codec_held_by_a_session_refused(self):
        """No seat or session process may hold the CODEC (Alex: the default route to it was a design
        flaw): WirePlumber, PipeWire, PulseAudio or a browser holding a node refuses the start."""
        self.holder(4100, "arecord", "pcmC1D0c")  # gale-rx's own capture is not a session's
        self.holder(4101, "wireplumber", "controlC0")  # another card: fine
        rc, out = self.preflight()
        self.assertEqual(rc, 0, out)
        for pid, comm in ((4200, "wireplumber"), (4201, "pipewire"), (4202, "pulseaudio"), (4203, "chromium")):
            self.holder(pid, comm, "controlC1")
            rc, out = self.preflight()
            self.assertEqual(rc, 2, comm)
            self.assertIn(f"REFUSED: a session process holds the CODEC ({comm})", out["codec_sessions"])
            shutil.rmtree(os.path.join(self.proc, str(pid)))
        self.assertNotRegex(json.dumps(out), r"card[0-9]|pcmC|controlC")

    def test_codec_nodes_must_be_the_groups_alone(self):
        for mode in (0o666, 0o664, 0o600, 0o640):
            os.chmod(os.path.join(self.dev, "snd", "pcmC1D0p"), mode)
            rc, out = self.preflight()
            self.assertEqual(rc, 2, oct(mode))
            self.assertIn("not root:", out["codec_sessions"])
        os.chmod(os.path.join(self.dev, "snd", "pcmC1D0p"), 0o660)
        self.env["GALE_RX_TEST_AUDIO_GROUP"] = "root"  # nodes not in the CODEC's group
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("not root:", out["codec_sessions"])

    def test_codec_node_with_a_seat_acl_refused(self):
        """A uaccess ACL (gale-kiosk's, as on Gangleri before the 71- rule) refuses the start."""
        node = os.path.join(self.dev, "snd", "controlC1")
        import struct
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, perm, i) for tag, perm, i in (
            (0x01, 6, 0xFFFFFFFF), (0x02, 6, os.getuid()), (0x04, 6, 0xFFFFFFFF), (0x10, 6, 0xFFFFFFFF),
            (0x20, 0, 0xFFFFFFFF)))
        try:
            os.setxattr(node, "system.posix_acl_access", acl)
        except OSError as e:
            self.skipTest(f"this file system takes no ACL ({e.strerror})")
        self.assertTrue(gale_rx.has_acl(node))
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("ACL", out["codec_sessions"])

    def test_wireplumber_rule_must_be_installed(self):
        os.unlink(self.wp_rule)
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("not installed", out["codec_sessions"])
        write(self.wp_rule, "-- an empty rule\n", 0o644)
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("does not disable", out["codec_sessions"])

    def test_capture_node_unreadable_refused(self):
        os.chmod(os.path.join(self.dev, "snd", "pcmC1D0c"), 0o000)
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED", out["audio"])
        self.assertNotRegex(out["audio"], r"card[0-9]|pcmC")
        rc, out = self.preflight(**{"audio-card": "0"})
        self.assertEqual(rc, 2)
        self.assertIn("never by index", out["audio"])

    def test_modemmanager(self):
        self.fake_systemctl("enabled")
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED", out["modemmanager"])
        self.fake_udevadm(ignore=True)  # the 99-greybeard-scu17.rules ignore, on every SCU-17 tty
        rc, out = self.preflight()
        self.assertEqual(rc, 0, out)
        self.assertIn("ID_MM_DEVICE_IGNORE=1", out["modemmanager"])

    def test_ptt_openable_refused(self):
        os.chmod(os.path.join(self.dev, "ttyUSB81"), 0o660)  # as dialout would give user today
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED", out["ptt"])
        self.assertTrue(out["modemmanager"].startswith("ok"), "the other checks still run and say so")

    def test_scu17_ptt_link_openable_refused(self):
        os.unlink(os.path.join(self.dev, "scu17-ptt"))
        write(os.path.join(self.dev, "other"), "", 0o600)
        os.symlink("other", os.path.join(self.dev, "scu17-ptt"))
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED", out["ptt"])

    def test_cat_port_on_interface_01_refused(self):
        for port in (os.path.join(self.dev, "scu17-ptt"), "/dev/ttyUSB81", "/dev/scu17-ptt"):
            rc, out = self.preflight(**{"cat-port": port})
            self.assertEqual(rc, 2, port)
            self.assertIn("REFUSED", out["cat_port"], port)

    def test_not_plugged_in_refused(self):
        shutil.rmtree(os.path.join(self.env["GALE_RX_SYSFS"], "class", "tty", "ttyUSB81"))
        rc, out = self.preflight()
        self.assertEqual(rc, 2)
        self.assertIn("not plugged in", out["scu17"])

    def test_run_refuses_when_preflight_fails(self):
        os.chmod(os.path.join(self.dev, "ttyUSB81"), 0o660)
        self.conf(**{"cat-port": os.path.join(self.dev, "scu17-cat"), "preflight": "yes"})
        p = self.run_tool("run", timeout=30)
        self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, p.stderr)
        self.assertIn("preflight", p.stderr)
        self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]), "nothing recorded, nothing opened")
        self.conf(**{"cat-port": os.path.join(self.dev, "scu17-cat"), "preflight": "maybe"})
        self.assertEqual(self.run_tool("run", timeout=30).returncode, gale_rx.EXIT_REFUSED)



class FakeCore:
    """The message core's API port for one test: one JSON line in, one out, each request kept."""

    def __init__(self, reply=None, hold_s=0.0):
        import socketserver
        self.requests, self.reply, self.hold_s = [], reply or {"ok": True, "channel": "N1", "store_mode": "real"}, hold_s
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                outer.requests.append(line)
                time.sleep(outer.hold_s)
                self.wfile.write(json.dumps(outer.reply).encode() + b"\n")

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(SERVER_POLL_S,), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeTuner:
    """The LDG tuner daemon's socket for one test (docs/ldg-tuner.md section 5): one JSON line in,
    one ldg-tuner/1 line out, each request kept. reply: the result's ok and error."""

    def __init__(self, path, ok=True, code=None, protocol="ldg-tuner/1", hold_s=0.0):
        import socketserver
        self.path, self.requests = path, []
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                outer.requests.append(json.loads(line))
                time.sleep(hold_s)
                r = {"protocol": protocol, "id": outer.requests[-1].get("id"), "ok": ok, "cmd": "tuner_channel",
                     "tuner": {"contract_rev": 3, "channel": None}}
                if ok:
                    r["result"] = {"antenna": 1, "role": "ant_rx", "switched": False, "recall": None}
                else:
                    r["error"] = {"code": code or "busy", "reason": "a made-up refusal"}
                self.wfile.write(json.dumps(r).encode() + b"\n")

        self.srv = socketserver.ThreadingUnixStreamServer(path, H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, args=(SERVER_POLL_S,), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class DirectTuner(Base):
    """gale-rx tells the tuner daemon itself, on its socket, with the dial and ports from its own
    channel table (docs/station-controller.md, "The tuner"; #18 section 2: "told the channel by
    the controller's sequence"). The core is not asked."""

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()
        self.sock = os.path.join(self.d, "tuner.sock")

    def net_open(self):
        return self.radio.freq == NET_HZ and any(
            e["event"] == "segment-open" and e.get("kind") == "net" for e in self.log_events())

    def test_tune_tells_the_tuner_and_not_the_core(self):
        tuner, core = FakeTuner(self.sock), FakeCore()
        self.addCleanup(tuner.close)
        self.addCleanup(core.close)
        Recorder.run_for(self, 0, after=2.0, until=lambda: self.net_open() and len(tuner.requests) >= 2,
                         **{"tuner-socket": self.sock, "core-port": str(core.port)})
        self.assertEqual([r["cmd"] for r in tuner.requests[:2]], ["tuner_channel", "tuner_channel"])
        self.assertEqual([r["args"] for r in tuner.requests[:2]],
                         [{"freq_hz": PARK_HZ, "ant_rx": 1, "ant_tx": 1}, {"freq_hz": NET_HZ, "ant_rx": 1, "ant_tx": 1}])
        self.assertEqual(core.requests, [], "the core is not asked")
        ev = [e for e in self.log_events() if e["event"] == "tuner-channel"]
        self.assertTrue(ev and all(e["ok"] is True and e.get("to") == "tuner" for e in ev), ev)
        self.assert_no_frequency([("log", pathlib.Path(self.priv, "gale-rx.log").read_text())])

    def test_no_daemon_nothing_sent_nothing_waits(self):
        Recorder.run_for(self, 0, after=0.5, until=self.net_open, **{"tuner-socket": self.sock})
        self.assertFalse([e for e in self.log_events() if e["event"].startswith("tuner-channel")])

    def test_a_refusal_is_logged_by_its_code_and_the_tune_stands(self):
        tuner = FakeTuner(self.sock, ok=False, code="refused-keyed")
        self.addCleanup(tuner.close)
        Recorder.run_for(self, 0, after=2.0, until=lambda: self.net_open() and len(tuner.requests) >= 2,
                         **{"tuner-socket": self.sock})
        ev = [e for e in self.log_events() if e["event"] == "tuner-channel"]
        self.assertIn((False, "refused-keyed"), [(e["ok"], e.get("why_code")) for e in ev])
        self.assertTrue(self.net_open(), "tuned and recording")

    def test_tuner_via_core_must_be_yes_or_no(self):
        self.conf(**{"tuner-via-core": "maybe"})
        p = self.run_tool("run", timeout=30)
        self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, p.stderr)


class DirectTunerCall(unittest.TestCase):
    """tuner_daemon_channel and the ports, without a run."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gale-rx-tuner-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.sock = os.path.join(self.d, "t.sock")

    def test_request_and_answers(self):
        args = {"freq_hz": NET_HZ, "ant_rx": 2, "ant_tx": 1}
        t = FakeTuner(self.sock)
        self.assertEqual(gale_rx.tuner_daemon_channel(self.sock, args, timeout=5), (True, None))
        self.assertEqual(t.requests, [{"id": 1, "cmd": "tuner_channel", "args": args}])
        t.close()
        os.unlink(self.sock)
        self.assertEqual(gale_rx.tuner_daemon_channel(self.sock, args, timeout=5), (False, "tuner-down"))
        t = FakeTuner(self.sock, protocol="other/2")
        self.addCleanup(t.close)
        self.assertEqual(gale_rx.tuner_daemon_channel(self.sock, args, timeout=5), (False, "tuner-bad-reply"))

    def test_a_bad_channel_is_never_sent(self):
        t = FakeTuner(self.sock)
        self.addCleanup(t.close)
        for bad in ({"freq_hz": 1_000_000, "ant_rx": 1, "ant_tx": 1}, {"freq_hz": NET_HZ, "ant_rx": 3, "ant_tx": 1},
                    {"freq_hz": NET_HZ, "ant_rx": True, "ant_tx": 1}, {"freq_hz": NET_HZ, "ant_rx": 1},
                    {"freq_hz": NET_HZ, "ant_rx": 1, "ant_tx": 1, "extra": 1}, None):
            self.assertEqual(gale_rx.tuner_daemon_channel(self.sock, bad, timeout=5), (False, "bad-channel"), bad)
        self.assertEqual(t.requests, [])
        self.assertEqual(gale_rx.tuner_daemon_channel("", {"freq_hz": NET_HZ, "ant_rx": 1, "ant_tx": 1}),
                         (False, "no-tuner-socket"))

    def test_the_socket_is_the_daemons_default(self):
        self.assertEqual(gale_rx.tuner_socket_path({"tuner-socket": "/x/t.sock"}), "/x/t.sock")
        old = os.environ.get("XDG_RUNTIME_DIR")
        self.addCleanup(lambda: os.environ.__setitem__("XDG_RUNTIME_DIR", old) if old is not None
                        else os.environ.pop("XDG_RUNTIME_DIR", None))
        os.environ["XDG_RUNTIME_DIR"] = "/run/user/4242"
        self.assertEqual(gale_rx.tuner_socket_path({}), "/run/user/4242/ldg-tuner/control.sock")
        os.environ.pop("XDG_RUNTIME_DIR")
        self.assertEqual(gale_rx.tuner_socket_path({}), "")

    def test_ports_from_the_channel_table_row(self):
        me = types.SimpleNamespace(chans_record={
            "T1": [{"label": "T1", "dial_hz": NET_HZ, "service": "svc-a", "ant_rx": 2, "ant_tx": 1},
                   {"label": "T1", "dial_hz": NET_HZ, "service": "svc-b", "ant_rx": 1, "ant_tx": 2}],
            "T2": [{"label": "T2", "dial_hz": PARK_HZ, "service": "svc-a"}]})
        ports = gale_rx.Runner.tuner_ports
        self.assertEqual(ports(me, {"designator": "T1", "service": "svc-b", "hz": NET_HZ}), (1, 2))
        self.assertEqual(ports(me, {"designator": "T1", "service": "svc-a", "hz": NET_HZ}), (2, 1))
        self.assertEqual(ports(me, {"designator": "T2", "service": "svc-a", "hz": PARK_HZ}), (1, 1), "none given")
        self.assertEqual(ports(me, {"designator": "T1", "service": "svc-a", "hz": PARK_HZ}), (1, 1), "another dial")
        self.assertEqual(ports(me, {"hz": NET_HZ}), (1, 1), "no channel named")


def closed_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class CoreTunerChannel(unittest.TestCase):
    def test_request_names_the_channel_never_a_frequency(self):
        core = FakeCore()
        self.addCleanup(core.close)
        self.assertEqual(gale_rx.core_tuner_channel(core.port, "N1", timeout=5), (True, None))
        self.assertEqual(json.loads(core.requests[0]), {"cmd": "tuner_channel", "channel": "N1"})
        self.assertNotRegex(core.requests[0].decode(), r"freq|hz|[0-9]{4}")

    def test_refusals_and_a_core_that_is_down(self):
        core = FakeCore({"ok": False, "code": "refused-range", "error": "outside the tuner's range"})
        self.addCleanup(core.close)
        self.assertEqual(gale_rx.core_tuner_channel(core.port, "N1", timeout=5), (False, "refused-range"))
        self.assertEqual(gale_rx.core_tuner_channel(closed_port(), "N1", timeout=5), (False, "core-down"))
        for bad in ("", "a b", "x" * 40, "N1\n", "-x", None):
            self.assertEqual(gale_rx.core_tuner_channel(core.port, bad, timeout=5), (False, "bad-designator"))
        self.assertEqual(len(core.requests), 1, "a bad designator is never sent")

    def test_a_core_that_does_not_answer_times_out(self):
        core = FakeCore(hold_s=3)
        self.addCleanup(core.close)
        t0 = time.monotonic()
        self.assertEqual(gale_rx.core_tuner_channel(core.port, "N1", timeout=0.5), (False, "core-unreachable"))
        self.assertLess(time.monotonic() - t0, 2.5)


class CoreTunerRun(Base):
    """In a run, with tuner-via-core = yes (the forward through the core, one release): each tune
    onto a net channel tells the core; a core that is down never holds up the tune or the recording."""

    def run_for(self, *a, **kw):
        kw.setdefault("tuner-via-core", "yes")
        return Recorder.run_for(self, *a, **kw)

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()

    def net_open(self):
        return self.radio.freq == NET_HZ and any(
            e["event"] == "segment-open" and e.get("kind") == "net" for e in self.log_events())

    def test_tune_tells_the_core(self):
        core = FakeCore()
        self.addCleanup(core.close)
        net_request = {"cmd": "tuner_channel", "channel": "N1"}
        self.run_for(0, after=2.0, until=lambda: self.net_open() and net_request in map(json.loads, core.requests),
                     **{"core-port": str(core.port)})
        reqs = [json.loads(r) for r in core.requests]
        self.assertTrue(reqs, "the core was told")
        # The park, a channel of its own service (P1), then pnet.plan's N1 (NET_HZ).
        self.assertEqual(reqs[:2], [{"cmd": "tuner_channel", "channel": "P1"}, net_request])
        ev = [e for e in self.log_events() if e["event"].startswith("tuner-channel")]
        self.assertIn({"ok": True}, [{k: e[k] for k in ("ok",) if k in e} for e in ev if e["event"] == "tuner-channel"])
        self.assertFalse(any(e["event"] == "tuner-channel-skipped" for e in ev), ev)
        text = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assertNotIn('"N1"', text, "the designator is never logged")
        self.assertNotIn('"P1"', text)
        self.assert_no_frequency([("log", text)])

    def test_refusal_logs_reason_without_designator(self):
        why = "no such channel in the plan"
        core = FakeCore({"ok": False, "code": "refused-args", "why": why})
        self.addCleanup(core.close)
        self.run_for(0, after=2.0, until=lambda: any(
            e["event"] == "tuner-channel" for e in self.log_events()), **{"core-port": str(core.port)})
        event = next(e for e in self.log_events() if e["event"] == "tuner-channel")
        self.assertEqual((event["ok"], event["why_code"], event["why"]),
                         (False, "refused-args", why))
        self.assertNotIn("channel", event)

    def test_park_naming_no_channel_is_not_tuned(self):
        # No back door: a park dial that names no channel of a service with a table is never set.
        write(self.core_plan, plan_rows(BASE_ROWS[:4]))
        core = FakeCore()
        self.addCleanup(core.close)
        self.run_for(0, after=2.0, until=lambda: self.net_open() and core.requests, **{"core-port": str(core.port)})
        sets = [gale_rx.bcd_freq(f[:4]) for f in self.radio.frames if f[4] == 0x01]
        self.assertTrue(sets and all(hz == NET_HZ for hz in sets), "only the net channel is set, never the park")
        self.assertEqual([json.loads(r) for r in core.requests][0], {"cmd": "tuner_channel", "channel": "N1"})

    def test_park_designator(self):
        tables = {SVC_A: {}, SVC_B: {}}
        chans = {"P1": [{"label": "P1", "dial_hz": PARK_HZ, "service": SVC_A}],
                 "H1": [{"label": "H1", "dial_hz": NET_HZ, "service": "no-table"}],
                 "D1": [{"label": "D1", "dial_hz": NET2_HZ, "service": SVC_A}],
                 "D2": [{"label": "D2", "dial_hz": NET2_HZ, "service": SVC_B}]}
        self.assertEqual(gale_rx.park_designator({"hz": PARK_HZ}, chans, tables)["label"], "P1")
        self.assertIsNone(gale_rx.park_designator({"hz": NET_HZ}, chans, tables), "a service with no table: none")
        self.assertIsNone(gale_rx.park_designator({"hz": NET2_HZ}, chans, tables), "two channels on one dial: none")
        self.assertIsNone(gale_rx.park_designator({"hz": None}, chans, tables))

    def test_core_down_never_blocks(self):
        port = closed_port()
        self.run_for(0, after=2.0, until=lambda: self.net_open() and any(
            e["event"] == "tuner-channel" for e in self.log_events()), **{"core-port": str(port)})
        ev = [e for e in self.log_events() if e["event"] == "tuner-channel"]
        self.assertTrue(ev)
        self.assertEqual((ev[0]["ok"], ev[0]["why_code"]), (False, "core-down"))
        self.assertTrue(self.net_open(), "tuned and recording")

    def test_core_that_hangs_never_blocks(self):
        core = FakeCore(hold_s=30)
        self.addCleanup(core.close)
        t0 = time.monotonic()
        self.run_for(0, after=1.0, until=lambda: self.net_open() and core.requests,
                     **{"core-port": str(core.port)})
        self.assertTrue(core.requests)
        self.assertLess(time.monotonic() - t0, 25, "the run did not wait for the core")
        segs = [e for e in self.log_events() if e["event"] == "segment-open" and e.get("kind") == "net"]
        self.assertTrue(segs, "recording went on while the core held the call")

    def test_core_port_off_and_checked(self):
        self.run_for(0, after=0.5, until=self.net_open)
        self.assertFalse([e for e in self.log_events() if e["event"].startswith("tuner-channel")])
        for bad in ("0", "70000", "x", "-1"):
            self.conf(**{"core-port": bad})
            p = self.run_tool("run", timeout=30)
            self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, bad)
            self.assertIn("core-port", p.stderr)


class NoBE(unittest.TestCase):
    """0xBE never reaches the CAT port, by any route (the terminal coordinator's guard; gale-key's
    check_frame in tools/cat_guard.py, the one source)."""

    def test_be_refused_in_every_position(self):
        for op in (0x01, 0x07, 0x03, 0xE7, 0xBE):
            for pos in range(5):
                f = bytearray([0, 0, 0, 0, op])
                f[pos] = 0xBE
                with self.assertRaises(gale_rx.Refused, msg=(op, pos)):
                    gale_rx.check_frame(bytes(f))

    def test_write_frame_refuses_be_and_writes_nothing(self):
        c, port = bare_cat()
        for f in (bytes([0xBE, 0, 0, 0, 0x03]), bytes([0, 0, 0, 0, 0xBE]), bytes([0x14, 0x23, 0x45, 0xBE, 0x01])):
            with self.assertRaises(gale_rx.Refused):
                c._write_frame(f)
        self.assertEqual(bytes(port.written), b"")

    def test_no_route_puts_be_on_the_wire(self):
        c, port = bare_cat()
        rng = random.Random(0xBE)
        for _ in range(20000):
            hz = rng.choice([rng.randrange(0, 600_000_000), rng.randrange(100_000, 470_000_000),
                             int.from_bytes(bytes([0xBE, 0xBE, 0xBE, 0xBE]), "big")])
            mode = rng.choice(list(gale_rx.MODES) + ["FM", "DIG", "PKT", "\xbe", "BE"])
            for call in (lambda: c.set_freq(hz), lambda: c.set_mode(mode)):
                try:
                    call()
                except (gale_rx.Refused, gale_rx.CatError, KeyError, ValueError, TypeError):
                    pass
            try:
                c._write_frame(bytes(rng.randrange(256) for _ in range(5)))
            except gale_rx.Refused:
                pass
        self.assertNotIn(0xBE, bytes(port.written))
        self.assertNotIn(0x08, bytes(port.written))

    def test_the_guard_is_cat_guards(self):
        """One source: gale-rx's check_frame calls tools/cat_guard.py's, and has no 0xBE rule of
        its own. A frame cat_guard refuses is never written."""
        import cat_guard
        self.assertIs(gale_rx.cat_guard, cat_guard)
        self.assertEqual(os.path.realpath(cat_guard.__file__), os.path.join(REPO, "tools", "cat_guard.py"))
        self.assertFalse(hasattr(gale_rx, "CAT_BE"))
        consts = [n.value for n in ast.walk(ast.parse(pathlib.Path(TOOL).read_text()))
                  if isinstance(n, ast.Constant) and n.value == 0xBE and not isinstance(n.value, bool)]
        self.assertEqual(consts, [], "no 0xBE value of gale-rx's own: the rule is cat_guard's")
        seen, orig = [], cat_guard.check_frame

        def spy(b):
            seen.append(bytes(b))
            return orig(b)
        cat_guard.check_frame = spy
        try:
            c, port = bare_cat()
            c.read_rx_status()
            self.assertEqual(seen, [gale_rx.FRAME_READ_RX_STATUS])
            with self.assertRaisesRegex(gale_rx.Refused, "cat_guard"):
                c._write_frame(bytes([0x14, 0x23, 0x45, 0xBE, 0x01]))
            self.assertNotIn(0xBE, bytes(port.written))
        finally:
            cat_guard.check_frame = orig

    def test_be_is_not_reachable_from_bcd(self):
        # A frequency's packed BCD holds digits 0-9 in each nibble: BE has an E and a B.
        for hz in (1_800_000, 3_234_560, 9_999_990, 29_999_990):
            self.assertNotIn(0xBE, gale_rx.freq_bcd(hz))
        with self.assertRaises(ValueError):
            gale_rx.bcd_freq(bytes([0xBE, 0, 0, 0]))



class Channels(unittest.TestCase):
    """A channel is tuned only as a USB channel of a service that has a table, from the channel
    table (the core's channel plan, tools/radio_mode.read_channel_table). No sideband is read: all
    digital traffic is USB (Alex, 2026-11-26, #18)."""

    TABLES = {SVC_A: {}, SVC_B: {}}

    def chans(self, text):
        d = tempfile.mkdtemp(prefix="gale-rx-plan-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "P.channels")
        write(path, text)
        import radio_mode
        return radio_mode.read_channel_table(path)

    def test_a_label_only_row_has_no_dial_in_the_fallback(self):
        """The core keeps labels only: a row it added since writes 0 where the frequency was. In the
        one-release fallback such a row is no channel, and only the table of record gives it a dial
        (docs/station-controller.md, "Stage 1 compatibility")."""
        c = self.chans("PNA CHANNEL PLAN 1\n"
                       f"N1|{NET_HZ}|USB|net|t|1|1|{SVC_A}|\n"
                       f"L2|0||net|by hand|1|1|{SVC_A}|L2\n")
        self.assertEqual(sorted(c), ["N1"])
        row, bad = gale_rx.channel_refusal({"designator": "L2", "hz": NET_HZ}, c, self.TABLES)
        self.assertIsNotNone(bad)

    def test_refusals(self):
        c = self.chans("PNA CHANNEL PLAN 1\n"
                       f"N1|{NET_HZ}|USB|net|t|1|1|{SVC_A}|\n"
                       f"L1|{NET_HZ}|LSB|net|t|1|1|{SVC_A}|\n"
                       f"X1|{NET_HZ}|USB|net|t|1|1|no-table|\n"
                       f"Y1|{NET_HZ}|USB|net|t|1|1\n"
                       f"Z1|{NET_HZ}|USB|net|t|1|1|{SVC_A}|\nZ1|{NET_HZ}|USB|net|t|1|1|{SVC_B}|\n")
        r = gale_rx.channel_refusal
        row, bad = r({"designator": "N1", "hz": NET_HZ}, c, self.TABLES)
        self.assertEqual((row["service"], row["mode"], bad), (SVC_A, "DIG", None))
        for name, code in (("L1", "not-usb"), ("X1", "no-table"), ("Y1", "no-table"), ("Z1", "no-table"),
                           ("NOPE", "no-channel"), (None, "no-channel")):
            row, bad = r({"designator": name, "hz": NET_HZ}, c, self.TABLES)
            self.assertEqual((row, bad[0]), (None, code), name)
            self.assertNotIn(str(name), bad[1])
        self.assertEqual(r({"designator": "N1", "hz": NET_HZ + 10}, c, self.TABLES)[1][0], "plan-mismatch")

    def test_channel_table(self):
        """name|hz|mode|use|source|ant_rx|ant_tx|service|label: service is the 8th field as written,
        "" without one; mode DIG only for a USB row."""
        c = self.chans("PNA CHANNEL PLAN 1\nM7|5000000|USB|net|t|1|1\nM9|5000000|LSB|net|t|1|1|x-y|L\n"
                       "A9|14104560|usb|net|t|1|1|svc-a|HFN-A9\nbad label!|1|USB|||\n")
        self.assertEqual(sorted(c), ["A9", "M7", "M9"])
        self.assertEqual(c["M7"], [{"label": "M7", "dial_hz": 5000000, "mode": "DIG", "service": ""}])
        self.assertEqual((c["M9"][0]["mode"], c["M9"][0]["service"]), (None, "x-y"))
        self.assertEqual((c["A9"][0]["mode"], c["A9"][0]["service"]), ("DIG", SVC_A))
        self.assertEqual(self.chans("NOT A PLAN\nX|1|USB|||\n"), {})

    def test_the_fallback_gives_no_tuner_port(self):
        """Only the station's channel table sets the port (Alex, 2026-12-25). A row of the plan that
        names another port than 1, or no port number at all, says so; a port left out does not."""
        rows = {"A1": "1|1", "A2": "|", "A3": "1|", "B1": "1|2", "B2": "2|1", "B3": "1|3", "B4": "x|1", "B5": "1| 1"}
        c = self.chans("PNA CHANNEL PLAN 1\n" + f"O1|{NET_HZ}|USB|net|t\n"
                       + "".join(f"{n}|{NET_HZ}|USB|net|t|{ports}|{SVC_A}|\n" for n, ports in rows.items()))
        self.assertEqual(sorted(k for k, v in c.items() if v[0].get("other_port")), ["B1", "B2", "B3", "B4", "B5"])
        self.assertEqual(sorted(c), sorted(["O1", *rows]))
        self.assertFalse([k for k, v in c.items() if "ant_rx" in v[0] or "ant_tx" in v[0]])

    def test_gale_key_holds_no_second_mapping(self):
        """gale-key reads no channel plan: it takes the channel's label, service, dial and mode from
        this controller's radio report (docs/station-controller.md, "What gale-key keeps"), so there
        is no second mapping of the plan to agree with. Its host file's channel-plan is retired."""
        import radio_mode
        self.assertIs(gale_rx.radio_mode, radio_mode)
        sys.path.insert(0, os.path.join(REPO, "tools"))
        import gale_key
        self.assertFalse(hasattr(gale_key, "channels"))
        self.assertIn("channel-plan", gale_key.HostConf.RETIRED)
        self.assertEqual(radio_mode.channel_mode("usb"), ("DIG", "usb"))

    def test_host_file(self):
        import radio_mode
        d = tempfile.mkdtemp(prefix="gale-rx-host-")
        self.addCleanup(shutil.rmtree, d, True)
        h = os.path.join(d, "gale-key.conf")
        self.assertEqual(radio_mode.host_dig_sideband(h)[0], None)  # no file: unknown
        write(h, "channel-plan = /x\n")
        self.assertEqual(radio_mode.host_dig_sideband(h), ("usb", None))  # the default, USER-U
        write(h, "dig-sideband = LSB\n")
        self.assertEqual(radio_mode.host_dig_sideband(h), ("lsb", None))
        write(h, "dig-sideband = upper\n")
        side, why = radio_mode.host_dig_sideband(h)
        self.assertIsNone(side)
        self.assertIn("usb or lsb", why)


class DigRun(Base):
    """Every tune path sets DIG and never SSB; a refused channel parks the radio, with one line."""
    run_for = Recorder.run_for

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()

    def net_tuned(self):
        return self.radio.freq == NET_HZ

    def test_park_then_net_then_override_all_dig(self):
        self.run_for(0, clock="2026-11-23T00:00:50Z,1", after=1.0, timeout=60,
                     until=lambda: self.net_tuned() and any(
                         e["event"] == "segment-open" and e.get("kind") == "net" for e in self.log_events()))
        self.assertEqual(self.radio.set_modes(), {0x0A})
        self.assertEqual(self.radio.mode & 0x7F, 0x0A)
        rm = [e for e in self.log_events() if e["event"] == "channel-table"]
        self.assertTrue(rm and rm[0]["ok"] and rm[0]["count"] == len(BASE_ROWS), rm)

    def refused(self, plan_text=None, host_text=None, code=None):
        if plan_text is not None:
            write(self.core_plan, plan_text)
        if host_text is not None:
            write(self.host_conf, host_text)
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.5, timeout=60,
                     until=lambda: any(e["event"] == "CHANNEL-REFUSED" for e in self.log_events()))
        ev = [e for e in self.log_events() if e["event"] == "CHANNEL-REFUSED"]
        self.assertEqual(len(ev), 1, "one line per slot")
        self.assertEqual(ev[0]["why_code"], code)
        self.assertNotEqual(self.radio.freq, NET_HZ, "the refused channel is never tuned")
        self.assertTrue(self.radio.set_modes() <= {0x0A}, "never SSB")
        text = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assertNotIn('"N1"', text)
        self.assert_no_frequency([("log", text)])
        segs = [e for e in self.log_events() if e["event"] == "segment-open"]
        self.assertTrue(segs and all(e.get("kind") == "park" for e in segs), "the slot parks and records")

    def test_channel_not_usb_refused(self):
        self.refused(plan_text=plan_rows([("N1", NET_HZ, SVC_A)], mode="AM"), code="not-usb")

    def test_lsb_channel_refused(self):
        # All digital traffic is USB: an LSB row is not a channel the controller tunes.
        self.refused(plan_text=plan_rows([("N1", NET_HZ, SVC_A)], mode="LSB"), code="not-usb")

    def test_channel_not_in_the_core_plan_refused(self):
        self.refused(plan_text=plan_rows([("A", NET2_HZ, SVC_A)]), code="no-channel")

    def test_unknown_service_refused(self):
        # A channel of a service with no table, or of none, is never tuned and never read as another.
        self.refused(plan_text=plan_rows([("N1", NET_HZ, "no-table")]), code="no-table")

    def test_channel_of_no_service_refused(self):
        self.refused(plan_text="PNA CHANNEL PLAN 1\nN1|%d|USB|net|test|1|1\n" % NET_HZ, code="no-table")

    def test_any_service_with_a_table_is_tuned(self):
        write(self.core_plan, plan_rows([("N1", NET_HZ, SVC_B)]))
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=0.5, timeout=60, until=self.net_tuned)
        self.assertEqual(self.radio.freq, NET_HZ)
        self.assertFalse([e for e in self.log_events() if e["event"] == "CHANNEL-REFUSED"])

    def test_hamlib_refused(self):
        for backend in ("hamlib", "rigctl"):
            self.conf(**{"cat-backend": backend, "cat-port": self.radio.path})
            p = self.run_tool("run", timeout=30)
            self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, backend)
            self.assertIn("cat-backend", p.stderr)
            out = json.loads(self.run_tool("check").stdout)
            self.assertTrue(out["cat_backend"].startswith("REFUSED"))
        self.assertEqual(self.radio.wire, bytearray())



class AudioRoute(unittest.TestCase):
    """Alex, 2026-11-26: the default audio route to the SCU-17's CODEC was a design flaw. The CODEC is
    no session's device: no uaccess, root:scu17-audio 0660, disabled in every WirePlumber session,
    the internal card the default sink. And it is never muted."""

    RULE = os.path.join(REPO, "tools", "wireplumber", "51-greybeard-scu17-off.lua")
    ROOT = os.path.join(EXAMPLE, "scripts", "install_rx_root_gangleri.sh")

    def test_wireplumber_rule(self):
        text = pathlib.Path(self.RULE).read_text()
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("--"))
        self.assertIn('{ { "device.name", "equals", "alsa_card.usb-Burr-Brown_from_TI_USB_Audio_CODEC-00" } }', code)
        self.assertIn('{ { "device.vendor.id", "equals", "0x08bb" }, { "device.product.id", "equals", "0x29b3" } }',
                      code)
        self.assertIn('apply_properties = { ["device.disabled"] = true }', code)
        self.assertIn('{ { "node.name", "matches", "alsa_output.pci-0000_00_1f.3.*" } }', code)
        self.assertIn('["priority.session"] = 2000', code)
        self.assertEqual(code.count("table.insert(alsa_monitor.rules"), 2)

    def test_never_muted(self):
        """No mute anywhere: not in the rule, the udev rule, the unit, the installers or the checks."""
        paths = [self.RULE, os.path.join(REPO, "tools", "udev", "71-greybeard-scu17-audio.rules"), self.ROOT,
                 os.path.join(EXAMPLE, "scripts", "install_rx_sched.sh")]
        for path in paths:
            self.assertNotIn("mute", pathlib.Path(path).read_text().lower(), path)
        src = pathlib.Path(TOOL).read_text().lower()
        self.assertNotRegex(src, r"set-mute|set_mute|\bmute\b")

    def test_root_script_installs_it_for_every_session_and_the_kiosk(self):
        src = pathlib.Path(self.ROOT).read_text()
        self.assertIn('sudo install -D -m 644 "$REPO/tools/wireplumber/$WP" "$WP_SYS/$WP"', src)
        self.assertIn("WP_SYS=/etc/wireplumber/main.lua.d", src)
        self.assertIn('sudo install -D -m 644 -o "$KIOSK" -g "$KIOSK"', src)
        self.assertIn("KIOSK=gale-kiosk", src)
        self.assertIn('KDIR=$KHOME/.config/wireplumber/main.lua.d', src)
        # The CODEC's nodes now: only after its USB ids are checked, then no ACL, root:scu17-audio 0660.
        self.assertIn('CARD=CODEC CODEC_USB=08bb:29b3', src)
        for cmd in ('sudo setfacl -b "${NODES[@]}"', 'sudo chown root:"$GROUP" "${NODES[@]}"',
                    'sudo chmod 0660 "${NODES[@]}"'):
            self.assertIn(cmd, src)
        self.assertLess(src.index('if [ "$IDS" != "$CODEC_USB" ]'), src.index("sudo setfacl -b"))

    def test_root_dry_run(self):
        d = tempfile.mkdtemp(prefix="gale-rx-root-")
        self.addCleanup(shutil.rmtree, d, True)
        write(os.path.join(d, "sudo"), f"#!/bin/sh\necho ran >> {d}/sudo.log\n", 0o755)
        env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}")
        p = subprocess.run(["bash", self.ROOT, "--dry-run", "--restart-wireplumber"], capture_output=True, text=True,
                           env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stderr, r"/etc/wireplumber/main\.lua\.d/51-greybeard-scu17-off\.lua")
        self.assertIn("systemctl --user restart wireplumber", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "sudo.log")))
        p = subprocess.run(["bash", self.ROOT, "--dry-run"], capture_output=True, text=True, env=env)
        self.assertIn("WirePlumber not restarted", p.stderr)
        self.assertNotIn("restart wireplumber\n", p.stderr.replace("(--restart-wireplumber)", ""))

    def test_udev_rule_takes_it_from_every_seat(self):
        lines = [ln for ln in pathlib.Path(REPO, "tools", "udev", "71-greybeard-scu17-audio.rules").read_text().splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")]
        g = [ln for ln in lines if "TAG-=" in ln]
        self.assertEqual(len(g), 1)
        for need in ('TAG-="uaccess"', 'GROUP="scu17-audio"', 'MODE="0660"', 'OWNER="root"',
                     'KERNEL=="controlC[0-9]*|pcmC[0-9]*|hwC[0-9]*"'):
            self.assertIn(need, g[0])
        self.assertNotIn("TAG+=", "\n".join(lines))



class Round5(Base):
    """Keyed guard, control socket, plan agreement, HF only, the crashed-check count, installer."""
    run_for = Recorder.run_for

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()

    def first_tune_or_defer(self):
        return any(e["event"] in ("tune", "tune-deferred") and e.get("kind") == "net" for e in self.log_events())

    def test_guard_defers_when_keyed(self):
        self.keyer.keyed = True
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=2.0, until=self.first_tune_or_defer)
        ev = [e for e in self.log_events() if e["event"] == "tune-deferred"]
        self.assertTrue(ev and ev[0]["why"] == "tune deferred: keyed", ev)
        self.assertEqual(len([e for e in ev if e["kind"] == "net"]), 1, "one question, no recheck loop")
        self.assertNotIn(0x07, self.radio.ops(), "nothing set while keyed")
        self.assertIn(b'{"cmd":"status"}\n', self.keyer.requests)

    def test_guard_defers_when_gale_key_is_missing_or_silent(self):
        self.keyer.close()
        os.unlink(self.keyer_sock)
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=0.5, until=self.first_tune_or_defer)
        ev = [e for e in self.log_events() if e["event"] == "tune-deferred"]
        self.assertTrue(ev and ev[0]["why"] == "gale-key not answering", ev)
        self.assertNotIn(0x07, self.radio.ops())
        self.keyer = FakeKeyer(self.keyer_sock, silent=True)
        t0 = time.monotonic()
        self.assertEqual(gale_rx.keyer_guard(self.keyer_sock), "gale-key not answering")
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_guard_silent_at_start_is_asked_again_and_the_park_is_tuned(self):
        """A gale-key that is restarting when the park tune is made (choice 6, 2026-12-10) leaves the radio untuned
        until it answers: the controller asks again, and the radio is on the park, with one tune-deferred logged."""
        self.keyer.close()
        os.unlink(self.keyer_sock)
        state = {"up": False}

        def until():
            if not state["up"] and any(e["event"] == "tune-deferred" for e in self.log_events()):
                self.keyer = FakeKeyer(self.keyer_sock)
                state["up"] = True
            return state["up"] and any(e["event"] == "tune" and e.get("ok") for e in self.log_events())
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=0.5, until=until, timeout=60)
        self.assertTrue(state["up"], "the first tune was deferred while gale-key was silent")
        ev = self.log_events()
        self.assertEqual(len([e for e in ev if e["event"] == "tune-deferred"]), 1, "logged once per silence")
        self.assertTrue(any(e["event"] == "tune" and e.get("ok") for e in ev), "tuned once gale-key answered")
        self.assertIn(0x07, self.radio.ops())

    def test_guard_lets_a_tune_through_when_not_keyed(self):
        self.assertIsNone(gale_rx.keyer_guard(self.keyer_sock))

    def test_control_socket_radio(self):
        sock = os.path.join(self.d, "ctl.sock")
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=0.5, until=lambda: os.path.exists(sock) and any(
            e["event"] == "tune" and e.get("ok") for e in self.log_events()), **{"control-socket": sock})
        # run_for stopped gale-rx: the socket is removed at stop. Ask while it runs instead.
        self.conf(**{"control-socket": sock})
        env = dict(self.env, GALE_RX_TEST_CLOCK="2026-11-23T01:00:00Z,1")
        p = self.start_tool("run", env=env)
        try:
            end = time.monotonic() + 30
            while not os.path.exists(sock) and time.monotonic() < end:
                time.sleep(0.1)
            self.assertEqual(os.stat(sock).st_mode & 0o777, 0o600)
            import socket as so

            def ask(line):
                with so.socket(so.AF_UNIX, so.SOCK_STREAM) as c:
                    c.settimeout(2)
                    c.connect(sock)
                    t0 = time.monotonic()
                    c.sendall(line)
                    r = c.makefile().readline()
                    self.assertLess(time.monotonic() - t0, 1.0)
                    return json.loads(r)
            end = time.monotonic() + 20
            r = ask(b'{"cmd":"radio"}\n')
            while not r.get("ok") and time.monotonic() < end:
                time.sleep(0.3)
                r = ask(b'{"cmd":"radio"}\n')
            self.assertEqual(r, {"ok": True, "dial_hz": self.radio.freq, "mode": "DIG", "radio": "ft897d",
                                 "channel": "N1", "service": SVC_A, "claim": None})
            n_e7 = self.radio.ops().count(0xE7)
            s = ask(b'{"cmd":"rx_status"}\n')
            self.assertEqual((s["ok"], s["smeter"], s["squelch_open"], s["radio"]), (True, 5, True, "ft897d"))
            self.assertNotIn("dial_hz", s)
            self.assertGreater(self.radio.ops().count(0xE7), n_e7, "a fresh E7 read on the wire")
            self.assertFalse(ask(b'{"cmd":"key"}\n')["ok"])
            self.assertFalse(ask(b'not json\n')["ok"])
        finally:
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=30)
        self.assertFalse(os.path.exists(sock), "removed at stop")
        self.assertNotIn(str(NET_HZ), pathlib.Path(self.priv, "gale-rx.log").read_text())

    def test_plans_must_agree_on_the_frequency(self):
        write(self.core_plan, "PNA CHANNEL PLAN 1\nN1|%d|USB|net|test|1|1\n" % (NET_HZ + 10))
        self.run_for(0, clock="2026-11-23T01:00:00Z,1", after=1.0, timeout=60,
                     until=lambda: any(e["event"] == "CHANNEL-REFUSED" for e in self.log_events()))
        ev = [e for e in self.log_events() if e["event"] == "CHANNEL-REFUSED"]
        self.assertEqual(ev[0]["why_code"], "plan-mismatch")
        self.assertNotEqual(self.radio.freq, NET_HZ)
        self.assertNotIn('"N1"', pathlib.Path(self.priv, "gale-rx.log").read_text())

    def test_hf_only(self):
        self.assertEqual(gale_rx.FREQ_RANGE_HZ, (1_800_000, 29_999_990))
        for hz in (1_799_990, 30_000_000, 50_100_000, 144_390_000):
            self.assertIsNotNone(gale_rx.settable(hz, "DIG"), hz)
        self.assertIsNone(gale_rx.settable(NET_HZ, "DIG"))

    def test_crashed_check_is_counted(self):
        res, ms, _ = Decode.keyup_decoded(self, two=True, FAKE_RC_CRASH="1")
        self.assertEqual(res["m110a"]["checks_failed"], 2)
        self.assertEqual([m["content"]["verdict"] for m in ms], ["not checked"] * 2)
        ok = [e for e in self.log_events() if e["event"] == "decode-ok"]
        self.assertTrue(ok and ok[-1]["checks_failed"] == 2, ok)

    def test_installer_refuses_root_and_builds_the_in_tree_modem(self):
        src = pathlib.Path(EXAMPLE, "scripts", "install_rx_sched.sh").read_text()
        # The modem is third_party/m110-modem of the tree being installed: nothing is fetched.
        self.assertIn('MSRC=$SRC/third_party/m110-modem', src)
        self.assertNotIn("github.com/Alex-Pennington", src)
        self.assertNotIn("git -C \"$MODEM\"", src)
        # A missing content check fails the install, before anything is built or installed.
        i = src.index('[ -f "$MSRC/test/rx/reencode_check.py" ]')
        self.assertIn("exit 1", src[i:i + 200])
        self.assertLess(i, src.index('cmake -S "$MSRC"'))
        self.assertLess(i, src.index('mkdir -p "$LIB/bin"'))
        for script in ("install_rx_sched.sh", "install_rx_root_gangleri.sh"):
            env = dict(os.environ, SUDO_USER="user", HOME=self.d)
            p = subprocess.run(["bash", os.path.join(EXAMPLE, "scripts", script), "--dry-run" if "root" in script else
                                "--no-build"], capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 2, script)
            self.assertIn("not as root or under sudo", p.stderr)
        p = subprocess.run(["bash", INSTALL, "--modem-commit", "9f73309", "--render", os.path.join(self.d, "r")],
                           capture_output=True, text=True, env=dict(os.environ, HOME=self.d))
        self.assertEqual(p.returncode, 2, "a short SHA is refused")

    def test_unit_has_the_control_socket(self):
        out = os.path.join(self.d, "r")
        subprocess.run(["bash", INSTALL, "--profile", "gangleri", "--render", out], check=True, capture_output=True,
                       env=dict(os.environ, HOME=self.d))
        unit = pathlib.Path(out, "gale-rx.service").read_text()
        for need in ("RuntimeDirectory=gale-rx\n", "RuntimeDirectoryMode=0700\n",
                     "Environment=GALE_RX_CONTROL_SOCKET=/run/gale-rx/control.sock\n"):
            self.assertIn(need, unit)



class RadioTable(unittest.TestCase):
    """The radio table (docs/station-controller.md): both radios are rows; root-owned, refused whole."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gale-rx-radios-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.obj = json.loads(pathlib.Path(EXAMPLE, "plans", "radios.json").read_text())
        copy_radio_files(self.d)

    def load(self, obj=None, mode=0o644):
        path = os.path.join(self.d, "radios.json")
        write(path, json.dumps(self.obj if obj is None else obj), mode)
        return gale_rx.load_radio_table(path, os.getuid())

    def test_the_master_has_both_radios(self):
        r = self.load()
        self.assertEqual(sorted(r), ["ft897d", "rsp2"])
        self.assertEqual((r["ft897d"]["transmit"], r["ft897d"]["driver"], r["ft897d"]["ptt"]), (True, "gale-rx", "gale-key"))
        self.assertEqual((r["rsp2"]["transmit"], r["rsp2"]["driver"]), (False, "ale-scan"))

    def test_refused_whole(self):
        with self.assertRaisesRegex(gale_rx.Refused, "writable by group or others"):
            self.load(mode=0o664)
        with self.assertRaisesRegex(gale_rx.Refused, "not owned by"):
            gale_rx.load_radio_table(os.path.join(EXAMPLE, "plans", "radios.json"), os.getuid() + 1)
        bad = []
        # A second transmitting gale-rx row, with a folder of its own: the one-transmitter rule. A copy
        # that keeps row 0's recordings_dir is refused earlier, for the shared folder (e3854cd).
        o = json.loads(json.dumps(self.obj)); o["radios"].append(dict(o["radios"][0], radio="ft897b", recordings_dir="rx897b"))
        bad.append((o, "more than one radio with driver gale-rx transmits"))
        o = json.loads(json.dumps(self.obj)); o["radios"].append(dict(o["radios"][0], radio="ft897b"))
        bad.append((o, "radios ft897d and ft897b name the same recordings_dir"))
        o = json.loads(json.dumps(self.obj)); o["radios"][1]["driver"] = "gale-rx"; bad.append((o, "driver_file"))
        o = json.loads(json.dumps(self.obj)); o["radios"][0]["driver_file"] = None; bad.append((o, "driver_file"))
        o = json.loads(json.dumps(self.obj)); o["radios"][0]["driver_file"] = "none.json"; bad.append((o, "data file"))
        o = json.loads(json.dumps(self.obj)); o["radios"][0]["modes"] = ["USB"]; bad.append((o, "not all in its data file"))
        o = json.loads(json.dumps(self.obj)); o["radios"].append(o["radios"][0]); bad.append((o, "twice"))
        o = json.loads(json.dumps(self.obj)); o["radios"][0]["radioActiveAntenna"] = 9; bad.append((o, "antennaTable"))
        o = json.loads(json.dumps(self.obj)); o["radios"][0]["extra"] = 1; bad.append((o, "exactly the columns"))
        o = json.loads(json.dumps(self.obj)); o["radios"][0]["ptt"] = None; bad.append((o, "names its ptt"))
        o = json.loads(json.dumps(self.obj)); o["version"] = 2; bad.append((o, "version 1"))
        for o, why in bad:
            with self.assertRaisesRegex(gale_rx.Refused, why):
                self.load(o)


class NoLoader(unittest.TestCase):
    def test_without_the_loader_every_service_is_refused(self):
        saved = gale_rx.services
        gale_rx.services = None
        try:
            r = object.__new__(gale_rx.Runner)
            with self.assertRaisesRegex(gale_rx.Refused, "services.py is not installed"):
                r.service_table({"service": SVC_A})
        finally:
            gale_rx.services = saved


FAKE_GALE_TX = r"""import json, os, sys
a = sys.argv[1:]
out, inp = a[a.index("--out") + 1], a[a.index("--in") + 1]
data = open(inp, "rb").read()
log = os.environ.get("FAKE_GALE_TX_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps({"argv": a, "bytes": len(data)}) + "\n")
if data.startswith(b"FAIL"):
    sys.stderr.write("gale-tx: refused: a test payload\n")
    sys.exit(2)
with open(out, "wb") as f:
    f.write(b"RIFF fake burst " + data[:16])
"""
CORE_UNIT = "core-test.service"
CORE_CGROUP = "/system.slice/" + CORE_UNIT  # the control group a system unit of that name runs in
USER_SLICE = "/user.slice/user-1000.slice/user@1000.service/app.slice"
# systemctl for the controller's question (tools/sis.py, unit_cgroup): each manager's LoadState and
# ControlGroup from a JSON file beside it, {"system": {...}, "user": {...}}.
FAKE_SYSTEMCTL_SHOW = """#!/usr/bin/env python3
import json, sys
a = sys.argv[1:]
m = json.load(open(__file__ + ".json"))["user" if "--user" in a else "system"]
for k in ("ControlGroup", "LoadState"):
    print(f"{k}={m.get(k, '')}")
"""


class SisClient:
    """The core's 5066 client, as the tests play it: one connection, one bound SAP."""

    def __init__(self, path):
        self.c = gale_rx.socket.socket(gale_rx.socket.AF_UNIX, gale_rx.socket.SOCK_STREAM)
        self.c.settimeout(5)
        self.c.connect(path)
        self.r = sis.FrameReader()

    def read(self, timeout=5.0):
        """The next primitive, or None when the connection closes or nothing comes in time."""
        end = time.monotonic() + timeout
        while True:
            body = self.r.next()
            if body is not None:
                return sis.decode(body)
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.c.settimeout(left)
            try:
                chunk = self.c.recv(65536)
            except (OSError, gale_rx.socket.timeout):
                return None
            if not chunk:
                return None
            self.r.feed(chunk)

    def bind(self, sap):
        try:
            self.c.sendall(sis.bind_request(sap, 0, {"tx_mode": 2}))
        except OSError:
            return None
        return self.read()

    def send(self, updu=b"hi", ttl=0, mode=2, priority=0):
        self.c.sendall(sis.unidata_request(priority, 0, 0, {"tx_mode": mode}, ttl, updu))

    def close(self):
        self.c.close()


class Controller(Base):
    """The station controller against the fake FT-897D, a fake gale-key and a fake gale-tx: SIS
    from the core (D11), the claim, priority, the send sequence, and no back door."""

    def setUp(self):
        super().setUp()
        self.radio = FakeFT897()
        self.sock = os.path.join(self.d, "ctl.sock")
        self.keyer.close()
        os.unlink(self.keyer_sock)
        self.keyer = FakeKeyer(self.keyer_sock, key_s=1.5, radio_sock=self.sock)
        self.proc = None
        self.gale_tx = os.path.join(self.d, "fake_gale_tx.py")
        write(self.gale_tx, FAKE_GALE_TX, 0o644)
        self.tx_log = os.path.join(self.d, "gale-tx.jsonl")
        # This process is the core: its cgroup, under the fake /proc, is core-unit's (core-cgroup).
        self.fake_proc = os.path.join(self.d, "proc")
        self.cgroup(CORE_UNIT)
        self.env.update(GALE_RX_PROC=self.fake_proc, FAKE_GALE_TX_LOG=self.tx_log)
        self.clients = []

    def cgroup(self, unit, parent="/system.slice"):
        write(os.path.join(self.fake_proc, str(os.getpid()), "cgroup"), f"0::{parent}/{unit}\n", 0o644)

    def tearDown(self):
        for c in self.clients:
            c.close()
        if self.proc is not None and self.proc.poll() is None:
            self.stop()
        super().tearDown()

    def table(self, svc, **receive):
        t = service_table(svc, **SERVICES[svc])
        t["receive"].update(receive)
        write(os.path.join(self.services, svc + ".json"), json.dumps(t), 0o644)

    def start(self, clock="2026-11-23T01:00:00Z,1", until=None, **conf):
        self.conf(**{"control-socket": self.sock, "core-unit": CORE_UNIT, "core-cgroup": CORE_CGROUP,
                     "gale-tx": self.gale_tx, **conf})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        previous = len(self.log_events())
        self.proc = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK=clock))
        # The socket is bound before startup I/O. The first segment opens just
        # before the loop starts servicing requests, after the probe and tune.
        self.wait(lambda: os.path.exists(self.sock)
                  and any(e["event"] == "segment-open" for e in self.log_events()[previous:])
                  and self.ask({"cmd": "radio"}).get("ok"), "the radio answers")
        if until is not None:
            self.wait(until, "the start condition")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        out, err = self.proc.communicate(timeout=30)
        self.assertEqual(self.proc.returncode, 0, err[-2000:])
        self.assertEqual(self.bad_opens(), [])
        return out, err

    def ask(self, obj):
        return ask_unix(self.sock, obj)

    def wait(self, cond, what, timeout=40):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.2)
        self.fail(f"timed out waiting for {what}")

    def client(self, sap=13, service=SVC_A):
        c = SisClient(os.path.join(self.d, f"sis-{service}.sock"))
        self.clients.append(c)
        self.assertEqual(c.bind(sap), {"type": sis.S_BIND_ACCEPTED, "sap": sap, "mtu": 2048})
        return c

    def grant(self, mode="routing", service=SVC_A):
        p = self.ask({"cmd": "prepare", "kind": "standing:" + mode, "service": service})
        self.assertTrue(p["ok"], p)
        g = self.ask({"cmd": "grant", "mode": mode, "service": service, "token": p["token"]})
        self.assertTrue(g["ok"], g)

    def status(self):
        return self.ask({"cmd": "status"})

    def ft897(self, st=None):
        return next(r for r in (st or self.status())["radios"] if r["radio"] == "ft897d")

    def spool(self):
        return sorted(os.listdir(self.outbox))

    def tx(self):
        """cpu_activity's tx block, as the core's tx_state reads it."""
        return self.ask({"cmd": "cpu_activity"})["tx"]

    def test_a_key_order_with_no_answer_leaves_the_tx_state_unknown(self):
        self.keyer.silent_key = True
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.client(13).send(b"no answer", ttl=30)
        self.wait(lambda: self.tx()["unknown"], "the unknown order")
        self.assertEqual(self.tx(), {"keyed": False, "unknown": True, "orders": 1})

    def test_codec_is_the_c_header_s(self):
        # tests/test_sis.py checks every vector; here, gale-rx imports the same module.
        self.assertIs(gale_rx.sis, sis)

    def live(self, path, msg):
        """One burst message to gale-rx's live socket, as tools/live_110a.py sends it; its answer."""
        with gale_rx.socket.socket(gale_rx.socket.AF_UNIX, gale_rx.socket.SOCK_SEQPACKET) as s:
            s.settimeout(5)
            s.connect(path)
            s.send(json.dumps(msg).encode())
            return json.loads(s.recv(65536))

    def test_live_burst_up_as_unidata_indication_on_the_channel_s_service(self):
        live = os.path.join(self.d, "live.sock")
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"live-socket": live})
        self.assertEqual(oct(os.stat(live).st_mode & 0o777), "0o600")
        burst = {"radio": "ft897d", "burst": 1, "waveform": "110A", "rate": 600, "bf": 360,
                 "no_carrier_sample_utc": time.time() - 0.5}
        data = b"ZCZC 1\r\nlive\r\nNNNN\r\n"
        # No client bound yet: not delivered, and said so.
        self.assertEqual(self.live(live, dict(burst, data_b64=base64.b64encode(data).decode())),
                         {"ok": False, "why": "the core is not bound on its SAP"})
        op, auto = self.client(13), self.client(14)
        self.assertEqual(self.live(live, dict(burst, data_b64=base64.b64encode(data).decode())), {"ok": True, "why": None})
        self.assertEqual(op.read(timeout=5), {"type": sis.S_UNIDATA_INDICATION, "priority": 0, "dest_sap": 13,
                                              "dest_addr": 0xFFFFFFFF, "tx_mode": sis.TX_NON_ARQ, "src_sap": 0,
                                              "src_addr": 0xE0000000, "updu": data})
        self.assertIsNone(auto.read(timeout=0.5), "SAP 14 gets none")
        heard = self.status()["heard"]
        self.assertEqual([(h["seq"], h["service"], h["channel"], h["radio"], h["delivered"], h["sha256"]) for h in heard],
                         [(2, SVC_A, "N1", "ft897d", 1, hashlib.sha256(data).hexdigest()),
                          (1, SVC_A, "N1", "ft897d", 0, hashlib.sha256(data).hexdigest())])
        self.assertEqual((heard[0]["mode"], heard[0]["rate_bps"], heard[0]["interleave"]), ("600S", 600, "S"))
        # The request MTU is independent of receive indication capacity.
        full = bytes(range(256)) * 8
        self.assertTrue(self.live(live, dict(burst, burst=2, data_b64=base64.b64encode(full).decode()))["ok"])
        self.assertEqual(op.read(timeout=5)["updu"], full)
        over = self.live(live, dict(burst, burst=3, data_b64=base64.b64encode(full + b"x").decode()))
        sizes = [len(data), len(full)]
        if hasattr(sis, "MAX_INDICATION_UPDU"):
            self.assertTrue(over["ok"], over)
            self.assertEqual(op.read(timeout=5)["updu"], full + b"x")
            sizes.append(2049)
        else:
            self.assertFalse(over["ok"], "old Link cannot deliver above 2048 bytes")
        self.assertIsNone(op.read(timeout=0.5), "nothing in pieces")
        # Refused: an unknown radio, no bytes, a message that is not one.
        self.assertEqual(self.live(live, dict(burst, radio="nope", data_b64="aGk="))["why"],
                         "no such radio in the radio table")
        self.assertEqual(self.live(live, dict(burst, data_b64=""))["why"], "the burst carries no bytes")
        self.assertFalse(self.live(live, ["x"])["ok"])
        self.stop()
        logged = [e for e in self.log_events() if e["event"] == "live-burst"]
        ok = [e for e in logged if e["ok"]]
        self.assertEqual([(e["service"], e["channel"], e["delivered"], e["bytes"]) for e in ok],
                         [(SVC_A, "N1", 1, n) for n in sizes])
        self.assertLess(ok[0]["lag_s"], 30)
        self.assertNotIn("data_b64", json.dumps(logged), "no payload in the log")
        self.assertFalse(os.path.exists(live), "removed at stop")

    def test_operator_send_confirmed_after_the_key_on_the_current_channel(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.assertEqual(self.status()["send_channel"], {SVC_A: "N1", SVC_B: None})
        c = self.client(13)
        self.assertEqual(self.tx(), {"keyed": False, "unknown": False, "orders": 0})
        c.send(b"one frame", ttl=30)
        r = c.read(timeout=30)
        t_answer = time.monotonic()
        self.assertEqual(r, {"type": sis.S_MANAGEMENT_MSG_INDICATION, "data": b"one frame"})
        order = self.keyer.orders("key")[0]
        self.assertEqual({k: order[k] for k in ("kind", "service", "channel", "control", "final")},
                         {"kind": "air", "service": SVC_A, "channel": "N1", "control": "local", "final": True})
        for k in ("token", "to", "standing", "world"):
            self.assertNotIn(k, order)
        self.assertGreaterEqual(t_answer, self.keyer.key_end[0], "local sent comes after the key ends")
        tx = [json.loads(x) for x in pathlib.Path(self.tx_log).read_text().splitlines()]
        argv = tx[0]["argv"]
        self.assertEqual((argv[argv.index("--waveform") + 1], argv[argv.index("--mode") + 1], tx[0]["bytes"]),
                         ("110a", "600S", 9))
        self.assertEqual(order["gain_db"], 0)
        self.assertEqual(self.status()["alc"]["110a"]["N1"], {"gain_db": 0, "last_alc": None})
        self.assertEqual(os.path.dirname(order["wav"]), self.outbox)
        self.assertEqual(order["wav_sha256"], hashlib.sha256(b"RIFF fake burst one frame").hexdigest(),
                         "the order carries the sha256 of the WAV gale-tx built")
        ra = self.keyer.radio_answers[0]
        self.assertEqual((ra["dial_hz"], ra["mode"], ra["channel"], ra["service"], ra["claim"]),
                         (NET_HZ, "DIG", "N1", SVC_A, order["claim"]))
        self.assertEqual(self.keyer.activity, [{"keyed": True, "unknown": False, "orders": 1}])
        # The key has ended: not keyed, and the count still tells of it (a key between two questions).
        self.assertEqual(self.tx(), {"keyed": False, "unknown": False, "orders": 1})
        last = self.status()["last"][0]
        self.assertEqual(last, {"send": last["send"], "sha256": hashlib.sha256(b"one frame").hexdigest(),
                                "service": SVC_A, "channel": "N1", "result": "keyed", "why": ""})
        self.wait(lambda: self.ft897()["claim"] is None, "the release")
        self.assertEqual(self.spool(), [], "the burst's files are gone once it is answered")
        self.assertEqual(self.radio.set_modes(), {0x0A}, "DIG by CAT on every tune")
        self.stop()
        text = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assert_no_frequency([("log", text)])
        self.assertFalse(os.path.exists(os.path.join(self.d, f"sis-{SVC_A}.sock")), "removed at stop")

    def test_park_channel_ttl_and_the_radio_not_free(self):
        # The radio rests on N1, an svc-b channel whose slot (80) outranks svc-a's sends (70, 40).
        write(self.core_plan, plan_rows([("A", NET2_HZ, SVC_A), ("N1", NET_HZ, SVC_B), ("P1", PARK_HZ, SVC_A)]))
        self.table(SVC_A, park_channel="P1")
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"send-wait-s": "6"})
        self.assertEqual(self.status()["send_channel"], {SVC_A: "P1", SVC_B: "N1"})
        c = self.client(13)
        c.send(b"ttl", ttl=1)  # 2 s (A.2.2.20: the TTL's LSB is 2 s)
        self.wait(lambda: self.status()["waiting"], "the send in line")
        w = self.status()["waiting"][0]
        self.assertEqual((w["channel"], w["priority"], w["why"]),
                         ("P1", 70, f"waiting for the {SVC_B} schedule slot to end (priority 80)"))
        t0 = time.monotonic()
        r = c.read(timeout=20)
        self.assertEqual((r["type"], r["reason"], r["data"]), (sis.S_UNIDATA_REQUEST_REJECTED, 1, b"ttl"))
        self.assertLess(time.monotonic() - t0, 4)
        self.assertEqual(self.status()["last"][0]["why"], "the time to live ran out before the key: not keyed")
        c.send(b"wait", ttl=0)
        r = c.read(timeout=20)
        self.assertEqual((r["type"], r["reason"]), (sis.S_UNIDATA_REQUEST_REJECTED, 0))
        last = self.status()["last"]
        self.assertEqual((last[0]["sha256"], last[0]["channel"], last[0]["why"]),
                         (hashlib.sha256(b"wait").hexdigest(), "P1", "the radio was not free"))
        self.assertEqual(self.keyer.orders("key"), [], "gale-key was never ordered")
        self.assertEqual(self.radio.freq, NET_HZ, "the slot kept the radio")
        # A message held when its client goes is dropped: never keyed.
        c.send(b"dropped")
        self.wait(lambda: self.status()["waiting"], "the third send in line")
        c.close()
        self.wait(lambda: not self.status()["waiting"], "the drop")
        self.assertTrue(any(e["event"] == "send-dropped" for e in self.log_events()))
        self.assertEqual(self.keyer.orders("key"), [])

    def test_no_channel_for_the_service(self):
        write(self.core_plan, plan_rows([("A", NET2_HZ, SVC_A), ("N1", NET_HZ, SVC_B), ("P1", PARK_HZ, SVC_A)]))
        self.table(SVC_A, park_channel=None)
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.assertIsNone(self.status()["send_channel"][SVC_A])
        c = self.client(13)
        c.send()
        r = c.read()
        self.assertEqual((r["type"], r["reason"]), (sis.S_UNIDATA_REQUEST_REJECTED, 0))
        self.assertEqual(self.status()["last"][0]["why"], f"no channel for service {SVC_A}")

    def test_automatic_send_needs_a_grant_and_is_control_automatic(self):
        t = service_table(SVC_A, **SERVICES[SVC_A])
        t["messages"]["automatic_modes"] = ["machine", "routing"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(t), 0o644)
        self.start(until=lambda: self.radio.freq == NET_HZ)
        c = self.client(14)
        payload = b"automatic bench message"
        metadata = {"cmd": "sis_payload_mode", "service": SVC_A, "sap": 14,
                    "sha256": hashlib.sha256(payload).hexdigest(), "payload_mode": "", "standing": "routing"}

        self.grant("machine")
        c.send(payload)
        self.assertEqual(c.read(timeout=20)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("metadata", self.status()["last"][0]["why"])
        self.assertTrue(self.ask(metadata)["ok"])
        c.send(payload)
        self.assertEqual(c.read(timeout=20)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("no standing grant for routing", self.status()["last"][0]["why"])
        self.assertEqual(self.keyer.orders("key"), [])

        self.grant("routing")
        self.assertTrue(self.ask(metadata)["ok"])
        c.send(payload)
        self.wait(lambda: (self.ft897()["claim"] or {}).get("keyed"), "the key")
        held = self.ft897()["claim"]
        self.assertEqual((held["kind"], held["priority"]), ("automatic", 40), "priority.automatic")
        self.assertEqual(c.read(timeout=20)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        order = self.keyer.orders("key")[0]
        self.assertEqual({k: order[k] for k in ("kind", "control", "standing", "final")},
                         {"kind": "air", "control": "automatic", "standing": "routing", "final": True})
        self.assertNotIn("token", order)
        c.send(payload)
        self.assertEqual(c.read(timeout=20)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("metadata", self.status()["last"][0]["why"])

    def test_automatic_send_outside_the_automatic_segments(self):
        t = service_table(SVC_A, **SERVICES[SVC_A])
        t["radio"]["auto_segments_hz"] = []
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(t), 0o644)
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.grant("routing")
        c = self.client(14)
        data = b"automatic bench message"
        self.assertTrue(self.ask({"cmd": "sis_payload_mode", "service": SVC_A, "sap": 14,
                                  "sha256": hashlib.sha256(data).hexdigest(),
                                  "payload_mode": "", "standing": "routing"})["ok"])
        c.send(data)
        self.assertEqual(c.read()["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertEqual(self.status()["last"][0]["why"],
                         f"refused: channel `N1`: passband outside the automatic-control segments of service {SVC_A}")
        self.client(13).send()  # the operator's send is not held to them
        self.wait(lambda: self.keyer.orders("key"), "the operator's key")

    def test_peer_sap_and_size(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.cgroup("some-other.service")
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(13), "a peer outside core-unit is refused")
        # `systemd-run --user --unit=<core-unit>`: a user cgroup whose last part is the unit's name.
        for parent in (USER_SLICE, CORE_CGROUP):
            self.cgroup(CORE_UNIT, parent)
            c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
            self.clients.append(c)
            self.assertIsNone(c.bind(13), "the whole path is the unit's, or the peer is refused")
        self.assertEqual(self.status()["sis"], {"sockets": [SVC_A, SVC_B], "why": ""})
        self.cgroup(CORE_UNIT)
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertEqual(c.bind(3), {"type": sis.S_BIND_REJECTED, "reason": 2})
        c = self.client(13)
        d = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(d)
        self.assertEqual(d.bind(13), {"type": sis.S_BIND_REJECTED, "reason": 3})
        c.send(bytes(2049))
        r = c.read()
        self.assertEqual((r["type"], r["reason"]), (sis.S_UNIDATA_REQUEST_REJECTED, 4))
        c.send(mode=1)
        self.assertEqual(c.read()["reason"], sis.UD_REJ_NODE_NOT_RESPONDING, "ARQ with no 5066 node")
        self.assertIn("runs no 5066 node", self.status()["last"][0]["why"])
        c.c.sendall(sis.keep_alive())
        self.assertEqual(c.read(), {"type": sis.S_KEEP_ALIVE})
        self.assertEqual(self.keyer.orders("key"), [])
        self.assertTrue(any(e["event"] == "sis-refused" for e in self.log_events()))

    def test_a_client_that_does_not_read_its_answers_is_dropped_and_the_loop_never_waits(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        c, good = self.client(13), self.client(14)
        big = sis.unidata_request(0, 0, 0, {"tx_mode": 2}, 0, bytes(2049))  # each answered with 2061 bytes
        slowest = 0.0
        try:
            for i in range(600):
                c.c.sendall(big)
                if i % 20 == 0:  # the controller answers others all the while
                    t0 = time.monotonic()
                    ask_unix(self.sock, {"cmd": "status"}, timeout=2.0)
                    slowest = max(slowest, time.monotonic() - t0)
        except OSError:
            pass  # dropped: the connection is closed under the flood
        self.wait(lambda: any(e["event"] == "sis-closed" for e in self.log_events()), "the drop")
        closed = [e["why"] for e in self.log_events() if e["event"] == "sis-closed"]
        self.assertEqual(closed, ["the client does not read its answers"])
        self.assertLess(slowest, 0.7, "status never waited behind a client that does not read")
        good.c.sendall(sis.keep_alive())
        self.assertEqual(good.read(), {"type": sis.S_KEEP_ALIVE}, "the other connection is served")
        self.assertEqual(self.keyer.orders("key"), [])

    def systemd(self, system, user):
        ctl = os.path.join(self.d, "systemctl")
        write(ctl, FAKE_SYSTEMCTL_SHOW, 0o755)
        write(ctl + ".json.new", json.dumps({"system": system, "user": user}), 0o644)
        os.replace(ctl + ".json.new", ctl + ".json")
        self.env.update(GALE_RX_SYSTEMCTL=ctl, GALE_RX_TEST_CORE_CGROUP_RETRY_S="0.5")

    def test_the_core_s_control_group_is_asked_of_systemd_until_the_core_runs(self):
        # The core's unit is installed and not started yet: no control group. Meanwhile a user unit
        # of the same name runs (`systemd-run --user --unit=`), and this process is in it.
        spoof = {"LoadState": "loaded", "ControlGroup": f"{USER_SLICE}/{CORE_UNIT}"}
        self.systemd({"LoadState": "loaded", "ControlGroup": ""}, spoof)
        self.cgroup(CORE_UNIT, USER_SLICE)
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"core-cgroup": ""})
        why = f"core-unit {CORE_UNIT} is not running: it has no control group yet"
        self.assertEqual(self.status()["sis"], {"sockets": [SVC_A, SVC_B], "why": why})
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(13), "every client is refused while the control group is not known")
        self.cgroup(CORE_UNIT)
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(13), "the right cgroup too: nothing is known to compare it with")
        refused = [e for e in self.log_events() if e["event"] == "sis-refused"]
        self.assertEqual({e["why"] for e in refused}, {why})
        # The core starts: systemd gives its control group, and the controller takes it up.
        self.systemd({"LoadState": "loaded", "ControlGroup": CORE_CGROUP}, spoof)
        self.wait(lambda: self.status()["sis"]["why"] == "", "the control group")
        self.client(13)
        self.cgroup(CORE_UNIT, USER_SLICE)
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(14), "the user unit of that name is still refused")
        # Found once, kept: what systemd says later changes nothing.
        self.systemd({"LoadState": "not-found"}, spoof)
        time.sleep(2)
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(14))
        self.assertEqual(self.status()["sis"]["why"], "")
        peers = [e for e in self.log_events() if e["event"] == "sis-peer"]
        self.assertEqual([(e["ok"], e.get("cgroup"), e.get("why")) for e in peers],
                         [(False, None, why), (True, CORE_CGROUP, None)], "logged when it changes, not each time asked")

    def test_no_core_unit_and_a_bad_core_cgroup_refuse_everyone(self):
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"core-unit": "", "core-cgroup": ""})
        self.assertEqual(self.status()["sis"]["why"], "no core-unit is set: every SIS client is refused")
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(13))
        self.stop()
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"core-cgroup": "system.slice/" + CORE_UNIT})
        self.assertEqual(self.status()["sis"]["why"],
                         "core-cgroup in gale-rx.conf is not a control group's path: every SIS client is refused")
        c = SisClient(os.path.join(self.d, f"sis-{SVC_A}.sock"))
        self.clients.append(c)
        self.assertIsNone(c.bind(13))

    def test_live_voice_requires_a_complete_frame_and_an_allowed_profile(self):
        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["voice_modes"] = ["codec2-700c"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        live = os.path.join(self.d, "live.sock")
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"live-socket": live})
        client = self.client(13)
        burst = {"radio": "ft897d", "burst": 1, "waveform": "110A",
                 "rate": 1200, "bf": 720, "complete": True}
        codec2 = bytes.fromhex("c0dec201020800") + bytes(4)
        cases = ((codec2[:-1], {}, False), (codec2, {"complete": False}, False),
                 (codec2, {"bf": 5760}, False), (codec2, {}, True))
        for payload, change, expected in cases:
            reply = self.live(live, dict(burst, data_b64=base64.b64encode(payload).decode(), **change))
            self.assertTrue(reply["ok"])
            self.assertEqual(client.read(timeout=5)["updu"], payload)
            voice = self.status()["heard"][0].get("voice")
            self.assertEqual(voice, {"profile": "codec2-700c", "seconds": 0.04} if expected else None)
        self.stop()
        table["radio"].pop("voice_modes")
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"live-socket": live})
        client = self.client(13)
        self.assertTrue(self.live(live, dict(burst, data_b64=base64.b64encode(codec2).decode()))["ok"])
        self.assertEqual(client.read(timeout=5)["updu"], codec2)
        self.assertIsNone(self.status()["heard"][0].get("voice"))

    def test_start_names_a_missing_codec2_decoder_for_an_enabled_profile(self):
        # issue #118: gale-rx says at start which enabled voice profile it cannot decode
        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["voice_modes"] = ["codec2-700c"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        self.env["GALE_C2DEC"] = os.path.join(self.d, "missing-c2dec")
        self.start(until=lambda: self.radio.freq == NET_HZ)
        events = [e for e in self.log_events() if e["event"] == "VOICE-DECODER-MISSING"]
        self.assertEqual([e["error"] for e in events], ["codec2-700c: c2dec not found"])

    def test_status_names_a_missing_codec2_decoder_for_an_enabled_profile(self):
        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["voice_modes"] = ["codec2-700c"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        self.env["GALE_C2DEC"] = os.path.join(self.d, "missing-c2dec")
        live = os.path.join(self.d, "live.sock")
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"live-socket": live})
        self.assertEqual(self.status()["voice_decoders"], {"codec2-700c": "c2dec not found"})
        client = self.client(13)
        payload = bytes.fromhex("c0dec201020800") + bytes(4)
        burst = {"radio": "ft897d", "burst": 1, "waveform": "110A", "rate": 1200, "bf": 720,
                 "complete": True, "data_b64": base64.b64encode(payload).decode()}
        self.assertTrue(self.live(live, burst)["ok"])
        self.assertEqual(client.read(timeout=5)["updu"], payload)
        heard = self.status()["heard"][0]
        reply = self.ask({"cmd": "voice_audio", "service": SVC_A, "boot": heard["boot"],
                          "seq": heard["seq"], "from_sample": 0, "max_samples": 200})
        self.assertEqual(reply, {"ok": False, "reason": "c2dec not found"})

    @unittest.skipUnless(os.environ.get("GALE_C2DEC"), "set GALE_C2DEC to the real Codec2 decoder")
    def test_live_voice_audio_is_returned_in_bounded_chunks(self):
        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["voice_modes"] = ["codec2-700c"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        live = os.path.join(self.d, "live.sock")
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"live-socket": live})
        client = self.client(13)
        payload = bytes.fromhex("c0dec201020800") + bytes(4)
        burst = {"radio": "ft897d", "burst": 1, "waveform": "110A", "rate": 1200,
                 "bf": 720, "complete": True, "data_b64": base64.b64encode(payload).decode()}
        self.assertTrue(self.live(live, burst)["ok"])
        self.assertEqual(client.read(timeout=5)["updu"], payload)
        heard = self.status()["heard"][0]
        request = {"cmd": "voice_audio", "service": SVC_A, "boot": heard["boot"],
                   "seq": heard["seq"], "from_sample": 0, "max_samples": 200}
        first = self.ask(request)
        self.assertTrue(first["ok"], first)
        self.assertEqual((first["rate"], first["channels"], first["next_sample"], first["done"]),
                         (8000, 1, 200, False))
        last = self.ask(dict(request, from_sample=first["next_sample"]))
        self.assertTrue(last["ok"], last)
        self.assertEqual((last["next_sample"], last["done"]), (320, True))
        whole = self.ask(dict(request, max_samples=320))
        self.assertEqual(base64.b64decode(whole["pcm"]),
                         base64.b64decode(first["pcm"]) + base64.b64decode(last["pcm"]))
        self.assertFalse(self.ask(dict(request, service=SVC_B))["ok"])
        self.assertFalse(self.ask(dict(request, max_samples=16001))["ok"])

    @unittest.skipUnless(os.environ.get("GALE_MELPE_STREAM"), "requires the source-built MELPe library")
    def test_live_melpe_clip_is_admitted_and_decoded(self):
        from melpe_stream_test import run

        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["voice_modes"] = ["melpe-600"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        live = os.path.join(self.d, "live.sock")
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"live-socket": live})
        client = self.client(13)
        library = pathlib.Path(os.environ["GALE_MELPE_STREAM"])
        bits = run(library, "encoder", 600, 73, b"\x00\x10" * 720)
        expected = run(library, "decoder", 600, 3, bits)
        clip = b"MELP\x01\x00" + bits
        burst = {"radio": "ft897d", "burst": 1, "waveform": "110A",
                 "rate": 600, "bf": 360, "complete": True}
        for body, extra, voice in ((clip, {"rate": 1200, "bf": 720}, None),
                                   (clip[:-1], {}, None),
                                   (clip, {}, {"profile": "melpe-600", "seconds": 0.09})):
            self.assertTrue(self.live(live, {**burst, **extra, "data_b64": base64.b64encode(body).decode()})["ok"])
            self.assertEqual(client.read(timeout=5)["updu"], body)
            self.assertEqual(self.status()["heard"][0].get("voice"), voice)
        heard = self.status()["heard"][0]
        reply = self.ask({"cmd": "voice_audio", "service": SVC_A, "boot": heard["boot"], "seq": heard["seq"],
                          "from_sample": 0, "max_samples": 720})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(base64.b64decode(reply["pcm"]), expected)

    def test_live_copy_is_marked_only_when_it_matches_a_confirmed_payload(self):
        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["payload_modes"] = ["75L"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        live = os.path.join(self.d, "live.sock")
        events = pathlib.Path(self.d, "events")
        self.start(until=lambda: self.radio.freq == NET_HZ,
                   **{"live-socket": live, "events-fallback": str(events)})
        client = self.client()
        data = b"synthetic payload"
        digest = hashlib.sha256(data).hexdigest()
        self.assertTrue(self.ask({"cmd": "sis_payload_mode", "service": SVC_A, "sap": 13,
                                  "sha256": digest, "payload_mode": "75L"})["ok"])
        client.send(data)
        self.assertEqual(client.read(timeout=20)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        played = self.keyer.play_start[0]
        burst = {"radio": "ft897d", "burst": 1, "waveform": "110A", "rate": 75, "bf": 360, "complete": True,
                 "carrier_sample_utc": played, "last_data_sample_utc": played + self.keyer.key_s / 2,
                 "no_carrier_sample_utc": time.time()}
        # RX LOG can mark a complete local copy, but neither copy belongs in SIS RX.
        for payload in (data + b" mismatch", data):
            answer = self.live(live, dict(burst, data_b64=base64.b64encode(payload).decode()))
            self.assertFalse(answer["ok"])
            self.assertIn("our own transmission", answer["why"])
        self.assertIsNone(client.read(timeout=0.2))

        def lines():
            return [json.loads(line) for path in events.glob("rx-*.jsonl")
                    for line in path.read_text().splitlines()]

        self.wait(lambda: any(e["event"] == "checked" for e in lines()), "the live content verdict", timeout=5)
        marked = [e for e in lines() if e["event"] == "checked" and e.get("result") == "real"]
        self.assertEqual([(e["mode"], e["sha256"]) for e in marked], [("75L", digest[:16])])

    def test_payload_mode_metadata_is_exact_and_single_use(self):
        table = service_table(SVC_A, **SERVICES[SVC_A])
        table["radio"]["payload_modes"] = ["75S", "75L", "600S"]
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(table), 0o644)
        self.start(until=lambda: self.radio.freq == NET_HZ)
        client = self.client(13)
        payload = b"synthetic payload"
        digest = hashlib.sha256(payload).hexdigest()
        metadata = {"cmd": "sis_payload_mode", "service": SVC_A, "sap": 13,
                    "sha256": digest, "payload_mode": "75L"}

        client.send(payload)
        self.assertEqual(client.read(timeout=5)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("metadata", self.status()["last"][0]["why"])
        self.assertEqual(self.keyer.orders("key"), [])

        self.assertTrue(self.ask(metadata)["ok"])
        client.send(payload + b" mismatch")
        self.assertEqual(client.read(timeout=5)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("match", self.status()["last"][0]["why"])
        client.send(payload)
        self.assertEqual(client.read(timeout=5)["type"], sis.S_UNIDATA_REQUEST_REJECTED)

        self.assertEqual(self.ask(dict(metadata, required_channel="P1")),
                         {"ok": True, "required_channel": "P1"})
        client.send(payload)
        self.assertEqual(client.read(timeout=5)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("requires channel", self.status()["last"][0]["why"])
        self.assertEqual(self.keyer.orders("key"), [])

        self.assertEqual(self.ask(dict(metadata, required_channel="N1")),
                         {"ok": True, "required_channel": "N1"})
        client.send(payload)
        self.assertEqual(client.read(timeout=20)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        tx = [json.loads(line) for line in pathlib.Path(self.tx_log).read_text().splitlines()]
        self.assertEqual([item["argv"][item["argv"].index("--mode") + 1] for item in tx], ["75L"])
        client.send(payload)
        self.assertEqual(client.read(timeout=5)["type"], sis.S_UNIDATA_REQUEST_REJECTED)

    def test_rejected_with_the_reason_from_gale_key_and_from_gale_tx(self):
        self.keyer.refuse = "busy: keyed"
        self.start(until=lambda: self.radio.freq == NET_HZ)
        c = self.client(13)
        c.send(b"frame")
        r = c.read(timeout=20)
        self.assertEqual((r["type"], r["reason"], r["data"]), (sis.S_UNIDATA_REQUEST_REJECTED, 0, b"frame"))
        self.assertEqual(self.keyer.orders("key")[0]["channel"], "N1")
        last = self.status()["last"][0]
        self.assertEqual((last["result"], last["why"], last["sha256"]),
                         ("refused", "busy: keyed", hashlib.sha256(b"frame").hexdigest()))
        c.send(b"FAIL")
        self.assertEqual(c.read(timeout=20)["reason"], 0)
        self.assertEqual(self.status()["last"][0]["why"],
                         "gale-tx could not build the burst (exit 2): gale-tx: refused: a test payload")
        self.assertEqual(len(self.keyer.orders("key")), 1, "no burst, no order")
        self.wait(lambda: self.spool() == [], "the spool emptied")

    def test_stop_rejects_what_waits(self):
        write(self.core_plan, plan_rows([("A", NET2_HZ, SVC_A), ("N1", NET_HZ, SVC_B), ("P1", PARK_HZ, SVC_A)]))
        self.table(SVC_A, park_channel="P1")
        self.start(until=lambda: self.radio.freq == NET_HZ)
        c = self.client(13)
        c.send(b"held")
        self.wait(lambda: self.status()["waiting"], "the send in line")
        self.stop()
        r = c.read()
        self.assertEqual((r["type"], r["reason"]), (sis.S_UNIDATA_REQUEST_REJECTED, 0))

    def test_old_spool_files_are_swept_at_start(self):
        old = os.path.join(self.outbox, "sis-0123456789abcdef-K-00aa.wav")
        other = os.path.join(self.outbox, "core-burst.wav")
        for p in (old, other):
            write(p, "RIFF")
            os.utime(p, (time.time() - 3600, time.time() - 3600))
        self.start(until=lambda: any(e["event"] == "spool-swept" for e in self.log_events()))
        self.assertEqual(self.spool(), ["core-burst.wav"], "only the controller's own files")

    def test_claims_in_priority_order_and_a_granted_claim_is_never_taken_back(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        a = self.ask({"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "automatic", "hold_s": 60})
        self.assertTrue(a["granted"], a)
        self.assertEqual((a["radio"], a["linked"]), ("ft897d", []))
        b = self.ask({"cmd": "claim", "owner": "core", "service": SVC_B, "kind": "automatic", "hold_s": 60})
        c = self.ask({"cmd": "claim", "owner": "core", "service": SVC_A, "kind": "operator", "hold_s": 60})
        self.assertFalse(b["granted"] or c["granted"], "never taken back for a higher one")
        self.assertEqual((b["position"], c["position"]), (1, 1), "c, at 70, goes ahead of b, at 20")
        self.assertEqual([w["claim"] for w in self.status()["waiting"]], [c["claim"], b["claim"]])
        self.assertEqual(c["waiting"], f"the radio is claimed by a {SVC_A} automatic claim (priority 40)")
        self.assertEqual(self.ft897()["claim"]["claim"], a["claim"])
        self.assertEqual(self.ask({"cmd": "release", "claim": a["claim"]}), {"ok": True, "released": True})
        st = self.status()
        self.assertEqual(self.ft897(st)["claim"]["claim"], c["claim"])
        self.assertEqual([w["claim"] for w in st["waiting"]], [b["claim"]])
        self.ask({"cmd": "release", "claim": c["claim"]})
        # The radio is free, and the svc-a slot (30) keeps it from b (20) until the slot ends.
        st = self.status()
        self.assertIsNone(self.ft897(st)["claim"])
        self.assertEqual((st["waiting"][0]["claim"], st["waiting"][0]["why"]),
                         (b["claim"], f"waiting for the {SVC_A} schedule slot to end (priority 30)"))
        # A claim held past hold_s is released.
        self.ask({"cmd": "release", "claim": b["claim"]})
        h = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 1})
        self.assertTrue(h["granted"])
        self.wait(lambda: self.ft897()["claim"] is None, "the hold to run out", timeout=10)
        self.assertTrue(any(e["event"] == "claim-released" and e["why"] == "held past hold_s" for e in self.log_events()))

    def test_refusals(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        for req, why in (({"cmd": "claim", "service": "nope"}, "no table for service `nope`"),
                         ({"cmd": "claim", "service": SVC_A, "hold_s": 0}, "hold_s is 1 to claim-max-s (120)"),
                         ({"cmd": "claim", "service": SVC_A, "hold_s": 121}, "hold_s is 1 to claim-max-s (120)"),
                         ({"cmd": "claim", "service": SVC_A, "channel": "NOPE"}, "channel `NOPE` is not in the channel table"),
                         ({"cmd": "claim", "service": SVC_B, "channel": "A"}, f"channel `A` is not an {SVC_B} channel"),
                         ({"cmd": "release", "claim": "C-0000"}, "claim C-0000 is not held"),
                         ({"cmd": "tune", "service": SVC_A, "channel": "A"}, "tune needs a claim"),
                         ({"cmd": "key", "service": SVC_A, "channel": "A"}, "unknown request"),
                         ({"cmd": "prepare", "kind": "air", "service": SVC_A, "channel": "A"},
                          "prepare is for a standing grant only (kind standing:MODE): messages go on SIS"),
                         ({"cmd": "nope"}, "unknown request")):
            r = self.ask(req)
            self.assertEqual((r["ok"], r["reason"]), (False, why), req)
        self.assertEqual(self.keyer.orders("key") + self.keyer.orders("prepare"), [])

    def test_standing_prepare_and_grant_go_to_gale_key(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        n = len(self.radio.frames)
        r = self.ask({"cmd": "prepare", "kind": "standing:routing", "service": SVC_A})
        self.assertEqual((r["ok"], r["token"]), (True, "T-1"))
        g = self.ask({"cmd": "grant", "mode": "routing", "token": "T-1", "world": SVC_A})
        self.assertTrue(g["ok"])
        self.assertEqual(self.keyer.orders("grant")[0]["service"], SVC_A, "service in place of world")
        self.assertNotIn(0x01, [f[4] for f in self.radio.frames[n:]], "no tune for a prepare or grant")

    def test_a_deferred_schedule_tune_is_applied_after_the_release(self):
        # Park (P1) at 00:00, the net slot (N1) at 00:01: the tune point falls during the claim.
        self.start(clock="2026-11-23T00:00:20Z,4", until=lambda: self.radio.freq == PARK_HZ)
        c = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 120})
        self.assertTrue(c["granted"], "a park yields at once")
        r = self.ask({"cmd": "tune", "claim": c["claim"], "service": SVC_A, "channel": "A"})
        self.assertEqual(r, {"ok": True, "channel": "A", "service": SVC_A})
        self.assertEqual(self.radio.freq, NET2_HZ)
        self.wait(lambda: self.ft897()["schedule"]["deferred"], "the slot's tune point")
        st = self.ft897()
        self.assertEqual((st["radioChannel"], st["source"]), ("A", "claim"))
        self.assertIn(f"claimed by a {SVC_A} operator claim", st["schedule"]["why"])
        self.assertEqual(self.radio.freq, NET2_HZ, "no schedule tune moves a claimed radio")
        self.ask({"cmd": "release", "claim": c["claim"]})
        self.wait(lambda: self.radio.freq == NET_HZ, "the deferred tune")
        st = self.ft897()
        self.assertEqual((st["radioChannel"], st["source"], st["schedule"]["deferred"]), ("N1", "schedule", False))

    def test_a_tune_never_uses_a_claim_under_a_send(self):
        self.keyer.key_s = 4
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.client(13).send()
        self.wait(lambda: (self.ft897()["claim"] or {}).get("keyed"), "the key")
        cid = self.ft897()["claim"]["claim"]
        r = self.ask({"cmd": "tune", "claim": cid, "service": SVC_A, "channel": "B"})
        self.assertEqual((r["ok"], r["reason"]), (False, "tune needs a claim"))
        self.assertNotEqual(self.radio.freq, NET2_HZ + 1000, "the radio never moved mid-key")

    def test_a_claim_is_never_released_by_hold_s_while_gale_key_is_keyed(self):
        # A root step keys under its own claim: gale-key is keyed, and the controller did not order it.
        self.start(until=lambda: self.radio.freq == NET_HZ)
        c = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 1})
        self.keyer.keyed = True
        time.sleep(3)
        self.assertEqual((self.ft897()["claim"] or {}).get("claim"), c["claim"], "held while keyed")
        self.keyer.keyed = False
        self.wait(lambda: self.ft897()["claim"] is None, "the release once unkeyed", timeout=10)

    def test_listen_only_without_a_call(self):
        # As gale-key: a service that listens only without a call is never keyed until its identity
        # file holds an address matching its call pattern (the fixture's TEST<n>).
        write(os.path.join(self.services, SVC_A + ".json"),
              json.dumps(service_table(SVC_A, listen_only=True, **SERVICES[SVC_A])), 0o644)
        ident = pathlib.Path(self.d, "station", "local", "test-svc", "own_address.txt")
        ident.unlink(missing_ok=True)  # ALE subclasses seed an identity during setUp.
        self.start(until=lambda: self.radio.freq == NET_HZ)
        c = self.client(13)
        c.send()
        self.assertEqual(c.read()["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn(f"service {SVC_A} listens only", self.status()["last"][0]["why"])
        write(ident, "# the call\nNOTACALL, test1\n")
        c.send()
        self.assertEqual(c.read(timeout=20)["type"], sis.S_MANAGEMENT_MSG_INDICATION)

    def test_no_back_door(self):
        # park.override is never read: the radio is never set to its dial.
        write(os.path.join(self.priv, "park.override"), f"hz = {NET2_HZ + 1000}\nmode = DIG\n")
        self.start(clock="2026-11-22T23:59:50Z,1", until=lambda: self.radio.freq == PARK_HZ and any(
            e["event"] == "park-override-ignored" for e in self.log_events()))
        sets = [gale_rx.bcd_freq(f[:4]) for f in self.radio.frames if f[4] == 0x01]
        self.assertNotIn(NET2_HZ + 1000, sets)
        self.assertEqual(gale_rx.read_park(self.priv)[2], "cat-03-first-start")
        src = pathlib.Path(TOOL).read_text()
        self.assertEqual(src.count('"park.override"'), 1, "named once, as the retired file")

    def test_the_key_waits_for_the_tuner(self):
        # The tuner moves relays only with RF off: no key is ordered while it is told the channel.
        # The radio rests on an svc-b channel whose slot (10) yields, so the send tunes svc-a's park.
        write(self.core_plan, plan_rows([("A", NET2_HZ, SVC_A), ("N1", NET_HZ, SVC_B), ("P1", PARK_HZ, SVC_A)]))
        self.table(SVC_A, park_channel="P1")
        write(os.path.join(self.services, SVC_B + ".json"),
              json.dumps(service_table(SVC_B, radio=10, operator=50, automatic=20)), 0o644)
        core = FakeCore(hold_s=3)
        self.addCleanup(core.close)
        self.start(until=lambda: self.radio.freq == NET_HZ and core.requests,
                   **{"core-port": str(core.port), "tuner-via-core": "yes"})
        time.sleep(3.5)  # the schedule's own tuner call is answered
        n = len(core.requests)
        self.client(13).send()
        self.wait(lambda: len(core.requests) > n, "the tuner told the send's channel")
        t_told = time.monotonic()
        self.assertEqual(json.loads(core.requests[n]), {"cmd": "tuner_channel", "channel": "P1"})
        self.wait(lambda: self.keyer.orders("key"), "the order")
        self.assertGreater(time.monotonic() - t_told, 2.0, "the order waited for the tuner's answer")

    def test_the_key_waits_for_the_tuner_daemon(self):
        # The same, told directly (docs/station-controller.md, "The tuner"): no key is ordered
        # until the daemon has answered for the send's channel.
        write(self.core_plan, plan_rows([("A", NET2_HZ, SVC_A), ("N1", NET_HZ, SVC_B), ("P1", PARK_HZ, SVC_A)]))
        self.table(SVC_A, park_channel="P1")
        write(os.path.join(self.services, SVC_B + ".json"),
              json.dumps(service_table(SVC_B, radio=10, operator=50, automatic=20)), 0o644)
        sock = os.path.join(self.d, "tuner.sock")
        tuner = FakeTuner(sock, hold_s=3)
        self.addCleanup(tuner.close)
        self.start(until=lambda: self.radio.freq == NET_HZ and tuner.requests, **{"tuner-socket": sock})
        time.sleep(3.5)  # the schedule's own tuner call is answered
        n = len(tuner.requests)
        self.client(13).send()
        self.wait(lambda: len(tuner.requests) > n, "the tuner told the send's channel")
        t_told = time.monotonic()
        self.assertEqual(tuner.requests[n]["args"], {"freq_hz": PARK_HZ, "ant_rx": 1, "ant_tx": 1})
        self.wait(lambda: self.keyer.orders("key"), "the order")
        self.assertGreater(time.monotonic() - t_told, 2.0, "the order waited for the daemon's answer")

    def test_the_order_s_sha256_is_of_the_wav_as_built(self):
        # The hash is taken once, right after the build. A WAV changed in the outbox afterwards
        # (here while the send waits for the tuner) no longer matches the order: gale-key refuses it.
        core = FakeCore(hold_s=3)
        self.addCleanup(core.close)
        self.start(until=lambda: self.radio.freq == NET_HZ and core.requests,
                   **{"core-port": str(core.port), "tuner-via-core": "yes"})
        time.sleep(3.5)  # the schedule's own tuner call is answered
        n = len(core.requests)
        c = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 60})
        self.client(13).send(b"built")
        self.wait(lambda: [x for x in self.spool() if x.endswith(".wav")] and not
                  [x for x in self.spool() if x.endswith(".bin")], "the burst built")
        wav = os.path.join(self.outbox, [x for x in self.spool() if x.endswith(".wav")][0])
        built = pathlib.Path(wav).read_bytes()
        self.assertEqual(built, b"RIFF fake burst built")
        time.sleep(1)  # the controller has taken the build up
        pathlib.Path(wav).write_bytes(b"RIFF another burst")
        self.ask({"cmd": "release", "claim": c["claim"]})
        self.wait(lambda: self.keyer.orders("key"), "the order")
        order = self.keyer.orders("key")[0]
        self.assertEqual(order["wav"], wav)
        self.assertEqual(order["wav_sha256"], hashlib.sha256(built).hexdigest())
        self.assertNotEqual(order["wav_sha256"], hashlib.sha256(b"RIFF another burst").hexdigest())

    def test_a_local_tune_answers_after_the_tuner(self):
        # A root step keys at once after its tune: the reply waits for the tuner's answer.
        core = FakeCore(hold_s=3)
        self.addCleanup(core.close)
        self.start(until=lambda: self.radio.freq == NET_HZ and core.requests,
                   **{"core-port": str(core.port), "tuner-via-core": "yes"})
        time.sleep(3.5)
        c = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 60})
        t0 = time.monotonic()
        r = ask_unix(self.sock, {"cmd": "tune", "claim": c["claim"], "service": SVC_A, "channel": "A"}, timeout=30)
        self.assertEqual(r, {"ok": True, "channel": "A", "service": SVC_A})
        self.assertGreater(time.monotonic() - t0, 2.0, "answered only once the tuner had answered")
        self.assertEqual(json.loads(core.requests[-1]), {"cmd": "tuner_channel", "channel": "A"})

    def test_status_names_every_radio(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        st = self.status()
        self.assertEqual([r["radio"] for r in st["radios"]], ["ft897d", "rsp2"])
        self.assertEqual(st["services"], [SVC_A, SVC_B])
        rsp2 = st["radios"][1]
        self.assertEqual((rsp2["transmit"], rsp2["driver"], rsp2["radioChannel"]), (False, "ale-scan", None))
        self.assertEqual((st["radios"][0]["radioChannel"], st["radios"][0]["service"], st["radios"][0]["radioKeyed"]),
                         ("N1", SVC_A, False))
        self.assertEqual(st["last"], [])
        # The default ARQ timeout has six digits. Validate it before removing
        # just that field from the frequency check.
        self.assertEqual(st["arq"].pop("link_timeout_ms"), 120000)
        self.assert_no_frequency([("status", json.dumps(st))])
        self.assertNotRegex(json.dumps(st), r"[0-9]{6,}", "no frequency crosses to the core")

    def test_status_radio_mode_is_the_mode_read_back_by_cat(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        st = self.status()
        ft, rsp2 = st["radios"]
        self.assertEqual(ft["radioMode"], gale_rx.DEFAULT_MODE, "the mode CAT read back after the tune")
        self.assertIsNone(rsp2["radioMode"], "no CAT on the RSP2: null")
        self.assertEqual(self.radio.mode, gale_rx.radio_mode.MODES[gale_rx.DEFAULT_MODE], "the radio is in that mode")
        # The default ARQ timeout has six digits. Validate it before removing
        # just that field from the frequency check.
        self.assertEqual(st["arq"].pop("link_timeout_ms"), 120000)
        self.assert_no_frequency([("status", json.dumps(st))])
        self.assertNotRegex(json.dumps(st), r"[0-9]{6,}", "no frequency crosses to the core")

    def test_status_radio_mode_is_null_when_the_read_back_differs(self):
        # The radio answers USB to a DIG order: the controller reports what was read back, never what
        # it asked for. A differing read back stops CAT (CAT-DESYNC), so no mode is known.
        self.radio.fault = "wrong-mode-readback"
        self.conf(**{"control-socket": self.sock, "core-unit": CORE_UNIT, "core-cgroup": CORE_CGROUP,
                     "gale-tx": self.gale_tx})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        self.proc = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK="2026-11-23T01:00:00Z,1"))
        # CAT stops on the read back, so the "radio" order (gale-key's) refuses: wait on the log.
        self.wait(lambda: os.path.exists(self.sock) and any(e["event"].startswith("CAT-DESYNC")
                                                            for e in self.log_events()), "CAT-DESYNC")
        ft = self.status()["radios"][0]
        self.assertIsNone(ft["radioMode"])
        self.assertNotEqual(ft["radioMode"], gale_rx.DEFAULT_MODE)


class StepsOnScreen(Controller):
    """The steps on the screen (docs/station-controller.md, "Local requests: the steps"): from the
    core's unit only; the two that key nothing go to gale-key as they are; bench and first on-air
    claim and tune the radio, prepare in gale-key, key on the act and release, whatever the result.
    gale-key is the fake: nothing keys."""

    def held(self):
        return self.ask({"cmd": "steps"})["held"]

    def test_steps_come_from_the_core_only(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.cgroup("other.service")  # this process is no longer the core
        for req in ({"cmd": "step_prepare", "step": "dummy_load"},
                    {"cmd": "step_prepare", "step": "bench", "service": SVC_A, "channel": "P1"},
                    {"cmd": "step", "step": "dummy_load", "token": "T", "phrase": "DUMMY LOAD"},
                    {"cmd": "step_cancel"}):
            r = self.ask(req)
            self.assertFalse(r["ok"], req)
            self.assertIn("steps come from the core's unit only: the peer does not run in core-unit", r["reason"])
        st = self.ask({"cmd": "steps"})  # read only: open
        self.assertEqual((st["ok"], st["held"]), (True, None))
        self.assertEqual(self.keyer.orders("prepare") + self.keyer.orders("step") + self.keyer.orders("key"), [])
        self.assertIsNone(self.ft897()["claim"])

    def test_with_no_core_control_group_no_step_is_taken(self):
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"core-cgroup": "", "core-unit": ""})
        r = self.ask({"cmd": "step_prepare", "step": "dummy_load"})
        self.assertIn("steps come from the core's unit only: no core-unit is set", r["reason"])

    def test_the_steps_that_key_nothing_go_to_gale_key_as_they_are(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        n = len(self.radio.frames)
        for step, phrase in (("dummy_load", "DUMMY LOAD"), ("dummy_load_clear", "CLEAR"), ("ptt_line", "IT KEYED"),
                             ("ptt_line_clear", "CLEAR")):
            r = self.ask({"cmd": "step_prepare", "step": step})
            self.assertTrue(r["ok"], r)
            self.assertEqual((r["step"], r["token"], r["question"], r["phrase"]), (step, "T-" + step, "Q " + step, phrase))
            r = self.ask({"cmd": "step", "step": step, "token": r["token"], "phrase": phrase})
            self.assertEqual((r["ok"], r["step"]), (True, step), r)
        self.assertEqual([json.loads(x) for x in self.keyer.requests if b'"step"' in x and b'"cmd": "step"' in x],
                         [{"cmd": "step", "step": "dummy_load", "token": "T-dummy_load", "phrase": "DUMMY LOAD"},
                          {"cmd": "step", "step": "dummy_load_clear", "token": "T-dummy_load_clear", "phrase": "CLEAR"},
                          {"cmd": "step", "step": "ptt_line", "token": "T-ptt_line", "phrase": "IT KEYED"},
                          {"cmd": "step", "step": "ptt_line_clear", "token": "T-ptt_line_clear", "phrase": "CLEAR"}])
        self.assertEqual([o["kind"] for o in self.keyer.orders("prepare")],
                         ["step:dummy_load", "step:dummy_load_clear", "step:ptt_line", "step:ptt_line_clear"])
        self.assertIsNone(self.ft897()["claim"])  # no claim, no tune
        self.assertEqual([f for f in self.radio.frames[n:] if f[4] in (0x01, 0x07)], [], "no tune")
        self.assertIn("the token of its prepare", self.ask({"cmd": "step", "step": "dummy_load"})["reason"])

    def test_bench_claims_tunes_prepares_keys_and_releases(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        r = self.ask({"cmd": "step_prepare", "step": "bench", "service": SVC_A, "channel": "P1"})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["step"], r["token"], r["phrase"], r["confirm"]["tone_hz"]), ("bench", "T-bench", "y", 1000))
        self.assertEqual(self.radio.freq, PARK_HZ, "tuned to the step's channel under its claim")
        prep = self.keyer.orders("prepare")[-1]
        claim = self.ft897()["claim"]
        self.assertEqual((claim["owner"], claim["service"], claim["kind"], claim["priority"]),
                         ("step", SVC_A, "operator", 70))
        self.assertEqual({k: prep[k] for k in ("kind", "service", "channel", "tone", "tone_s", "control", "final",
                                               "claim")},
                         {"kind": "bench", "service": SVC_A, "channel": "P1", "tone": 1000, "tone_s": 5,
                          "control": "local", "final": True, "claim": claim["claim"]})
        held = self.held()
        self.assertEqual((held["step"], held["claim"], held["channel"], held["state"]),
                         ("bench", claim["claim"], "P1", "prepared"))
        self.assertGreater(held["left_s"], 100)
        self.assertIn("a step is under way",
                      self.ask({"cmd": "step_prepare", "step": "first_on_air", "service": SVC_A})["reason"])
        self.assertIn("is not held", self.ask({"cmd": "release", "claim": claim["claim"]})["reason"])
        self.assertIn("tune needs a claim",
                      self.ask({"cmd": "tune", "claim": claim["claim"], "service": SVC_A, "channel": "A"})["reason"])
        self.assertIn("the step held is bench, not first_on_air",
                      self.ask({"cmd": "step", "step": "first_on_air", "token": "T", "phrase": "ON AIR"})["reason"])
        r = ask_unix(self.sock, {"cmd": "step", "step": "bench", "token": r["token"], "phrase": "y"}, timeout=30)
        self.assertEqual((r["ok"], r["keyed"], r["kind"]), (True, True, "bench"), r)
        key = self.keyer.orders("key")[-1]
        self.assertEqual((key["kind"], key["token"], key["confirm"], key["claim"], key["tone"], key["channel"]),
                         ("bench", "T-bench", "y", claim["claim"], 1000, "P1"))
        self.assertNotIn("wav", key)
        ra = self.keyer.radio_answers[-1]  # gale-key's check before PTT: the step's channel, service and claim
        self.assertEqual((ra["dial_hz"], ra["mode"], ra["channel"], ra["service"], ra["claim"]),
                         (PARK_HZ, "DIG", "P1", SVC_A, claim["claim"]))
        self.assertEqual(self.keyer.activity, [{"keyed": True, "unknown": False, "orders": 1}])
        self.wait(lambda: self.ft897()["claim"] is None and self.held() is None, "the step's claim released")
        self.wait(lambda: self.radio.freq == NET_HZ, "back to the schedule")
        self.assertIn("no step is held", self.ask({"cmd": "step", "step": "bench", "token": "T", "phrase": "y"})["reason"])
        self.assertNotIn(0x08, [f[4] for f in self.radio.frames], "no CAT PTT")

    def test_a_step_with_item_fields_is_refused_before_any_claim(self):
        """Alex, 2026-12-04: sweeps and stairs are the engineering kiosk's. A step_prepare carrying any item_*
        field is refused, on every step, before a claim, a tune or an order to gale-key."""
        self.start(until=lambda: self.radio.freq == NET_HZ)
        before = len(self.keyer.orders("prepare"))
        for step, extra in (("bench", {"item_shape": "sweep", "item_f0_hz": 300, "item_f1_hz": 3000, "item_s": 20,
                                       "item_level_dbfs": -10}),
                            ("bench", {"item_shape": "tone"}),
                            ("first_on_air", {"item_s": 5}),
                            ("dummy_load", {"item_shape": "stairs"})):
            with self.subTest(step=step, extra=extra):
                r = self.ask(dict({"cmd": "step_prepare", "step": step, "service": SVC_A, "channel": "P1"}, **extra))
                self.assertFalse(r["ok"], r)
                self.assertIn("item_* fields", r["reason"])
        self.assertEqual(len(self.keyer.orders("prepare")), before, "nothing ordered from gale-key")
        self.assertIsNone(self.held(), "no claim")

    def test_the_bench_step_is_todays_tone_byte_for_byte(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        r = self.ask({"cmd": "step_prepare", "step": "bench", "service": SVC_A, "channel": "P1"})
        self.assertTrue(r["ok"], r)
        prep = self.keyer.orders("prepare")[-1]
        self.assertEqual(sorted(prep), sorted(["cmd", "kind", "service", "channel", "tone", "tone_s", "control",
                                               "final", "claim"]))
        self.assertEqual((prep["tone"], prep["tone_s"]), (1000, 5))
        self.assertEqual(self.ask({"cmd": "step_cancel"}), {"ok": True, "released": True})

    def test_first_on_air_takes_the_services_send_channel_and_passes_on_air(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        r = self.ask({"cmd": "step_prepare", "step": "first_on_air", "service": SVC_A})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["phrase"], self.keyer.orders("prepare")[-1]["kind"], self.held()["channel"]),
                         ("ON AIR", "first", "N1"))
        r = ask_unix(self.sock, {"cmd": "step", "step": "first_on_air", "token": r["token"], "phrase": "ON AIR"},
                     timeout=30)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.keyer.orders("key")[-1]["confirm"], "ON AIR")
        self.wait(lambda: self.ft897()["claim"] is None, "the step's claim released")

    def test_a_refused_prepare_releases_the_claim(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.keyer.refuse_prepare = "the dummy load is not confirmed (the dummy-load step, on the STEPS screen)"
        r = self.ask({"cmd": "step_prepare", "step": "bench", "service": SVC_A, "channel": "P1"})
        self.assertEqual((r["ok"], r["reason"], r["step"]), (False, self.keyer.refuse_prepare, "bench"))
        self.wait(lambda: self.ft897()["claim"] is None and self.held() is None, "released")
        self.wait(lambda: self.radio.freq == NET_HZ, "back to the schedule")
        self.assertEqual(self.keyer.orders("key"), [])

    def test_cancel_releases_a_held_step(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.assertEqual(self.ask({"cmd": "step_cancel"}), {"ok": True, "released": False})
        self.assertTrue(self.ask({"cmd": "step_prepare", "step": "bench", "service": SVC_A, "channel": "P1"})["ok"])
        self.assertEqual(self.ask({"cmd": "step_cancel"}), {"ok": True, "released": True})
        self.assertIsNone(self.ft897()["claim"])
        self.assertIsNone(self.held())
        self.assertEqual(self.keyer.orders("key"), [])

    def test_refusals(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        for req, why in (({"cmd": "step_prepare", "step": "nope"}, "step is dummy_load, bench, ptt_line or first_on_air"),
                         ({"cmd": "step_prepare", "step": "bench", "service": "nope"}, "no table for service"),
                         ({"cmd": "step_prepare", "step": "bench", "service": SVC_B, "channel": "A"}, "svc-b"),
                         ({"cmd": "step_prepare", "step": "bench", "service": SVC_A, "channel": "ZZ"},
                          "is not in the channel table"),
                         ({"cmd": "step", "step": "bench", "token": "T", "phrase": "y"}, "no step is held")):
            r = self.ask(req)
            self.assertFalse(r["ok"], req)
            self.assertIn(why, r["reason"], req)
        self.assertIsNone(self.ft897()["claim"])
        self.assertEqual(self.keyer.orders("prepare"), [])

    def test_steps_is_gale_keys_state_with_the_held_step(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        st = self.ask({"cmd": "steps"})
        self.assertEqual((st["ok"], st["next"], st["ptt"], st["held"]), (True, "bench", "rts", None))
        self.assert_no_frequency([("steps", json.dumps(st))])


for _n in [n for n in vars(Controller) if n.startswith("test_")]:
    setattr(StepsOnScreen, _n, None)  # the controller's own tests run once, in Controller


class TxState(unittest.TestCase):
    """cpu_activity's tx block (the screen's TX indicator), on a runner with only what it reads."""

    def runner(self):
        r = object.__new__(gale_rx.Runner)
        r.unit_ale_t, r.claims, r.ale, r.mover = {}, {"ft897d": {"radio": "ft897d"}}, None, None
        return r

    def test_on_from_the_order_to_its_end_and_counted_after_it(self):
        r = self.runner()
        c = r.claims["ft897d"]
        self.assertEqual(r.tx_state(), {"keyed": False, "unknown": False, "orders": 0})
        r.key_on(c)
        self.assertEqual(r.tx_state(), {"keyed": True, "unknown": False, "orders": 1})
        r.key_off(c)
        self.assertEqual(r.tx_state(), {"keyed": False, "unknown": False, "orders": 1})

    def test_an_answer_frame_and_a_held_arq_frame_are_keys(self):
        r = self.runner()
        r.unit_ale_t[1] = (0.0, None)
        self.assertTrue(r.tx_state()["keyed"])
        r.unit_ale_t.clear()
        r.claims["ft897d"]["arq_held"] = 3
        self.assertTrue(r.tx_state()["keyed"])

    def test_a_radio_head_send_that_may_have_gone_out_is_unknown(self):
        r = self.runner()
        r.unit_halt = "may have been keyed"
        self.assertEqual(r.tx_state(), {"keyed": False, "unknown": True, "orders": 0})


class GrantsFollowGaleKey(unittest.TestCase):
    """gale-key ends a standing grant by itself (the core does not answer: the install step of choice 6's LQA step
    restarts the core), and no reply told the controller: steps and status read an ale grant that gale-key had
    revoked, and the station refused its own answer frames ("no standing grant for ale"), so a call went
    unanswered. The controller reads gale-key's grants every GRANTS_POLL_S."""

    def runner(self, unit=False):
        r = object.__new__(gale_rx.Runner)
        r.grants = {"amateur": {"ale"}}
        r.grants_changed = 0.0
        r.grants_due = 0.0
        r.lock = threading.Lock()
        r.done = []
        r.unit = lambda: unit
        r.asked = []
        r.ask_thread = lambda tag, ident, req, timeout: r.asked.append((tag, req))
        return r

    def run_poll(self, r, mono):
        gale_rx.Runner.poll_grants(r, mono)
        time.sleep(0.1)  # the ask runs in a thread

    def poll_reply(self, r, grants, before_reply=None):
        # Run the real worker inline and control when its status snapshot returns.
        def ask(sock, req, timeout):
            if req["cmd"] == "grant":
                return True, dict(ok=True, service=req["service"], mode=req["mode"]), None
            self.assertEqual(req, {"cmd": "status"})
            if before_reply:
                before_reply()
            return True, dict(ok=True, grants=grants), None

        r.gk_socket = lambda: None
        r.reply = unittest.mock.Mock()
        r.step = r.sis_ask_at = None
        r.sends = {}
        for name in ("poll_later", "poll_gate", "release_deferred", "release_held_past", "poll_link_waits", "grant"):
            setattr(r, name, unittest.mock.Mock())
        with unittest.mock.patch.object(gale_rx, "ask_socket", ask), \
                unittest.mock.patch.object(threading.Thread, "start", threading.Thread.run):
            r.poll_grants(time.monotonic())
            self.assertEqual(len(r.done), 1)
            r.poll_controller(time.monotonic())

    def test_stale_poll_preserves_ale_step_grant(self):
        r = self.runner()
        del r.ask_thread
        r.grants.clear()
        r.ale_tokens = {"prepared": "amateur"}

        def confirm():
            _, req, timeout, post = r.ale_step_act("prepared", gale_rx.ALE_STEP_PHRASE)
            r.relay(None, req, timeout, post)
            self.assertEqual(r.grants, {"amateur": {"ale"}})

        self.poll_reply(r, [], confirm)
        self.assertEqual(r.grants, {"amateur": {"ale"}})

    def test_newer_poll_reads_remote_revoke(self):
        r = self.runner()
        del r.ask_thread
        r.note_grants(dict(ok=True, service="amateur", mode="ale"))
        self.poll_reply(r, [])
        self.assertEqual(r.grants, {})

    def test_newer_poll_reads_remote_grant(self):
        r = self.runner()
        del r.ask_thread
        r.note_grants(dict(ok=True, grants=[]))
        self.poll_reply(r, [dict(service="amateur", mode="ale")])
        self.assertEqual(r.grants, {"amateur": {"ale"}})

    def test_a_revoked_grant_is_read_back_from_gale_key(self):
        r = self.runner()
        self.run_poll(r, 100.0)
        self.assertEqual(r.asked, [("grants", {"cmd": "status"})], "the controller asks gale-key for its grants")
        gale_rx.Runner.note_grants(r, {"ok": True, "grants": []})  # gale-key's status after GRANT-REVOKED
        self.assertEqual(r.grants, {}, "the controller no longer reports ale as granted")

    def test_the_keyer_state_is_gale_key_s_own(self):
        r = self.runner()
        r.keyer_seen = None
        for rep, seen in (
                (None, {"state": "not answering", "ready": False, "why_not": ["gale-key does not answer"]}),
                ({"ok": False}, {"state": "not answering", "ready": False, "why_not": ["gale-key does not answer"]}),
                ({"ok": True, "keyed": False, "ready": False, "why_not": ["EMCON is on"]},
                 {"state": "answering", "ready": False, "why_not": ["EMCON is on"]})):
            r.note_keyer(rep)
            self.assertEqual(r.keyer_seen, seen, rep)

    def test_a_poll_that_gets_no_answer_says_so(self):
        r = self.runner()
        del r.ask_thread
        r.keyer_seen = {"state": "answering", "ready": True, "why_not": []}
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(threading.Thread, "start", threading.Thread.run):
            r.gk_socket = lambda: os.path.join(d, "no-gale-key.sock")
            r.reply = unittest.mock.Mock()
            r.step = r.sis_ask_at = None
            r.sends = {}
            for name in ("poll_later", "poll_gate", "release_deferred", "release_held_past", "poll_link_waits", "grant"):
                setattr(r, name, unittest.mock.Mock())
            r.tuner_retry = unittest.mock.Mock()
            r.poll_grants(time.monotonic())
            r.poll_controller(time.monotonic())
        self.assertEqual(r.keyer_seen["state"], "not answering")
        self.assertEqual(r.grants, {"amateur": {"ale"}})

    def test_it_asks_again_after_the_interval_and_not_before(self):
        r = self.runner()
        self.run_poll(r, 100.0)
        self.run_poll(r, 100.0 + gale_rx.GRANTS_POLL_S - 0.1)
        self.assertEqual(len(r.asked), 1)
        self.run_poll(r, 100.0 + gale_rx.GRANTS_POLL_S)
        self.assertEqual(len(r.asked), 2)

    def test_a_radio_head_holds_its_own_grants_and_asks_nothing(self):
        r = self.runner(unit=True)
        self.run_poll(r, 100.0)
        self.assertEqual(r.asked, [])


class StepsOnARadioHead(unittest.TestCase):
    """A radio-head station (Har's 857Draws unit) keys itself and has no gale-key: the controller
    makes the dummy-load step in gale-key's place, and the other steps do not apply there, each with
    its why. Nothing is asked of a gale-key socket that is not there (docs/station-controller.md,
    "Local requests: the steps"). In process, with the real radio tables: Har's is a radio head,
    Gangleri's is not. The gate's orders to the Pi are tests/test_radio_head.py's."""

    def runner(self, table):
        d = tempfile.mkdtemp(prefix="gale-rx-head-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "radios.json")
        write(path, pathlib.Path(EXAMPLE, "plans", table).read_text(), 0o644)
        copy_radio_files(d)
        r = object.__new__(gale_rx.Runner)
        r.radios = gale_rx.load_radio_table(path, os.getuid())
        r.step = None
        r.held_view = lambda: self.fail("a radio head's steps asked for the held step")
        r.conf, r.gate, r.unit_tokens = {}, {"g": None, "err": None, "mono": None}, {}
        # The antenna setup the dummy-load step binds to: this table, no channel table of record.
        r.conf.update({"radio-table": path, "channels-dir": os.path.join(d, "no-channels")})
        r.owner_uid = os.getuid
        r.clock = types.SimpleNamespace(now=lambda: t("2026-11-30T12:00:00Z"))
        r.log = lambda *a, **k: None
        return r

    def test_steps_answers_from_the_interlock_and_asks_no_gale_key(self):
        r = self.runner("radios-har.json")
        self.assertTrue(r.unit())
        st = gale_rx.Runner.req_steps(r, {"cmd": "steps"})
        self.assertIsInstance(st, dict, "answered here, not relayed to gale-key")
        self.assertEqual((st["ok"], st["next"], st["held"], st["ptt"]), (True, "dummy_load", None, None))
        self.assertEqual((st["dummy_load"]["ok"], st["dummy_load"]["applies"]), (False, True))
        self.assertIn("not been read yet", st["dummy_load"]["why"])
        for step in ("bench", "ptt_line", "first_on_air"):
            self.assertEqual((st[step]["ok"], st[step]["applies"], st[step]["why"]),
                             (False, False, gale_rx.UNIT_STEP_WHY[step]), step)
        self.assertNotIn("note", st)
        # ALE ANSWER: not applicable, for the timing (docs/station-controller.md, "ALE on a radio head: the timing").
        self.assertEqual((st["ale_answer"]["ok"], st["ale_answer"]["applies"], st["ale_answer"]["why"]),
                         (False, False, "not applicable: draws-ssh-hold is not yes in gale-rx.conf: without the held-open connection the 857Draws unit cannot start an answer inside Twr"))
        r.conf["draws-dry-run"] = "yes"
        self.assertEqual(gale_rx.Runner.req_steps(r, {"cmd": "steps"})["note"], gale_rx.UNIT_DRY_NOTE)

    def test_only_the_dummy_load_step_is_made_on_a_radio_head(self):
        r = self.runner("radios-har.json")
        for step in ("bench", "ptt_line", "first_on_air"):
            with self.assertRaises(gale_rx.Refused) as cm:
                gale_rx.Runner.req_step_prepare(r, {"cmd": "step_prepare", "step": step, "service": SVC_A})
            self.assertEqual(str(cm.exception), gale_rx.UNIT_STEP_WHY[step])
            with self.assertRaises(gale_rx.Refused) as cm:
                gale_rx.Runner.req_step(r, {"cmd": "step", "step": step, "token": "T", "phrase": "y"})
            self.assertEqual(str(cm.exception), gale_rx.UNIT_STEP_WHY[step])
        p = gale_rx.Runner.req_step_prepare(r, {"cmd": "step_prepare", "step": "dummy_load"})
        self.assertEqual((p["ok"], p["step"], p["question"], p["phrase"]),
                         (True, "dummy_load", "The radio's antenna output goes to a dummy load, now.", "DUMMY LOAD"))
        self.assertIn(p["token"], r.unit_tokens, "the controller holds the token: there is no gale-key")
        with self.assertRaises(gale_rx.Refused) as cm:
            gale_rx.Runner.req_step(r, {"cmd": "step", "step": "dummy_load", "token": "not-it", "phrase": "DUMMY LOAD"})
        self.assertIn("no operator confirmation", str(cm.exception))
        p = gale_rx.Runner.req_step_prepare(r, {"cmd": "step_prepare", "step": "dummy_load_clear"})
        self.assertEqual((p["ok"], p["step"], p["question"], p["phrase"]),
                         (True, "dummy_load_clear", gale_rx.UNIT_CLEAR_QUESTION, "CLEAR"))
        os.unlink(r.conf["radio-table"])
        with self.assertRaises(gale_rx.Refused) as cm:
            gale_rx.Runner.req_step_prepare(r, {"cmd": "step_prepare", "step": "dummy_load"})
        self.assertIn("the antenna setup is not known", str(cm.exception))

    def test_ale_link_control_says_the_timing_on_a_radio_head(self):
        import ale_ctl
        r = self.runner("radios-har.json")
        r.conf["ale-link"] = "/usr/local/bin/ale-link"
        self.assertEqual(ale_ctl.Manager(r).radio(),
                         (None, "draws-ssh-hold is not yes in gale-rx.conf: without the held-open connection the 857Draws unit cannot start an answer inside Twr"))

    def test_a_station_with_gale_key_still_asks_it(self):
        r = self.runner("radios.json")
        self.assertFalse(r.unit())
        r.held_view = lambda: None
        out = gale_rx.Runner.req_steps(r, {"cmd": "steps"})
        self.assertEqual(out[:2], ("ask", {"cmd": "steps"}))


def fail_on_thread_errors(case):
    """An error that ends a thread is only printed, and the test still passes. Here it fails CASE."""
    errors, before, hook = [], set(threading.enumerate()), threading.excepthook
    threading.excepthook = errors.append

    def check():
        for thread in set(threading.enumerate()) - before:
            thread.join(1)
        threading.excepthook = hook
        case.assertEqual([repr(e.exc_value) for e in errors], [], "an error in a thread")
    case.addCleanup(check)


class UnitAleGrant(unittest.TestCase):
    """A radio head's grant of ale (Alex, 2026-12-01): the controller makes ALE ANSWER and holds the grant,
    gated by the operator's DUMMY LOAD attestation read back from the Pi, the held-open ssh connection, the
    table, EMCON; revoked by revoke, EMCON and the attestation; and only the
    station's own individual or selected, slotted answer keys (docs/station-controller.md, "The called
    station's answer on a radio head"). The answer frame reads nothing back (Alex, 2026-12-01: "Drop the DUMMY
    LOAD Attestetion READBACK and see if that works. Its a gimic anyway"): every other gate still refuses it."""

    OWN = "TESTOWN1"
    COLLECTIVES = ("@?@", "@A@", "@@?", "@@A", "@AB", "TEST1,TEST2", "@A@,@B@", "@@A,@AB")
    INVALID_TARGETS = ("TEST?", "test1", "A" * 16, "@@@", "?@?", "@A?", "TEST1,@A@", "@@A,@B@",
                       "@?@,@A@", "@@?,@AB")

    def setUp(self):
        fail_on_thread_errors(self)
        self.d = tempfile.mkdtemp(prefix="gale-rx-ale-unit-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.d, True)
        r = StepsOnARadioHead.runner(self, "radios-har.json")
        r.pdir = os.path.join(self.d, "private")
        os.makedirs(r.pdir, mode=0o700)
        r.lock = threading.Lock()
        r.grants, r.unit_tokens, r.unit_halt, r.unit_ale_t = {}, {}, None, {}
        r.unit_ale_call = {}
        r.emcon_busy, r.emcon_next = False, 0.0
        r.done, r.cat = [], None
        r.conf.update({"ale-link": "/usr/local/bin/ale-link", "ale-audio-source": "rtp:239.0.0.1:5004",
                       "draws-ssh-hold": "yes"})
        r.tables = {SVC_A: {"service": SVC_A, "transmit": True, "messages": {"automatic_modes": ["ale"]},
                            "keying": {}, "priority": {"automatic": 5}}}
        self.emcon, self.attest, self.events = None, None, []
        r.emcon_refusal = lambda short=False, limit=None: self.emcon
        self.reads = []
        r.gate_sync = lambda op, text=None: (self.reads.append(op), (None, None))[1]
        r.gate_why = lambda g=None, err=None, now=None: self.attest
        r.log = lambda ev, **kw: self.events.append((ev, kw))
        self.done_calls, self.done_times = [], []
        r.ale = types.SimpleNamespace(proc=types.SimpleNamespace(address=self.OWN), frames={},
                                      order_done=lambda n, sent, rep, why, unit_times=None: (
                                          self.done_calls.append((n, rep)), self.done_times.append(unit_times)))
        self.r = r

    def call(self, name, *a):
        return getattr(gale_rx.Runner, name)(self.r, *a)

    def grant(self):
        p = self.call("unit_ale_prepare", SVC_A)
        self.r.unit_tokens[p["token"]] = (time.monotonic() - 1.0,) + self.r.unit_tokens[p["token"]][1:]
        return self.call("unit_ale_act", p["token"])

    # ---- the row and the held-open path ----
    def test_the_row_applies_only_with_the_held_open_connection(self):
        self.assertIsNone(self.call("unit_ale_refusal"))
        self.r.conf["draws-ssh-hold"] = "no"
        self.assertEqual(self.call("unit_ale_refusal"), gale_rx.UNIT_ALE_UNHELD)
        self.assertEqual(gale_rx.UNIT_ALE_WHY, "not applicable: " + gale_rx.UNIT_ALE_UNHELD)
        self.assertIn("draws-ssh-hold", self.call("unit_ale_gate", SVC_A))

    # ---- each gate ----
    def test_long_frame_passes_unit_gate(self):
        # no quota counts frames together (greybeard-ale#254); only the Pi's fixed limit on one frame refuses
        for seconds in (9.0, 119.0, 119.0, 119.0, 119.0, 119.0):
            self.assertIsNone(self.call("unit_ale_gate", SVC_A, seconds))
        self.assertEqual(self.call("unit_ale_gate", SVC_A, 121.0),
                         "this frame is 121 s long; this radio sends at most 119 s. Make the message shorter "
                         "or use a faster mode.")

    def test_each_gate_refuses_with_its_reason(self):
        self.assertIsNone(self.call("unit_ale_gate", SVC_A))
        t = self.r.tables[SVC_A]
        t["transmit"] = False
        self.assertIn("only receives", self.call("unit_ale_gate", SVC_A))
        t["transmit"] = True
        t["messages"]["automatic_modes"] = []
        self.assertIn("allows no ale sends", self.call("unit_ale_gate", SVC_A))
        t["messages"]["automatic_modes"] = ["ale"]
        self.r.unit_halt = "the burst may have gone out"
        self.assertIn("This radio sends nothing", self.call("unit_ale_gate", SVC_A))
        self.r.unit_halt = None
        self.emcon = "EMCON is on: nothing is sent"
        self.assertEqual(self.call("unit_ale_gate", SVC_A), "EMCON is on: nothing is sent")
        self.emcon = None
        self.attest = "no tx-enabled file on the 857Draws unit"
        self.assertEqual(self.call("unit_ale_gate", SVC_A),
                         "the operator's DUMMY LOAD attestation, read back from the Pi does not hold "
                         "(no tx-enabled file on the 857Draws unit)")
        self.r.conf["draws-dry-run"] = "yes"
        self.assertIsNone(self.call("unit_ale_gate", SVC_A), "a dry run keys nothing and reads nothing back")
        self.assertIn("no table", self.call("unit_ale_gate", "svc-none"))

    # ---- the step ----
    def test_the_step_grants_ale_after_its_token_and_age(self):
        with self.assertRaises(gale_rx.Refused) as cm:
            self.call("unit_ale_act", "T-none")
        self.assertIn("no ALE ANSWER step is prepared", str(cm.exception))
        p = self.call("unit_ale_prepare", SVC_A)
        self.assertEqual((p["ok"], p["step"], p["phrase"], p["confirm"]["kind"]), (True, "ale_answer", "ALE ANSWER", "step"))
        with self.assertRaises(gale_rx.Refused) as cm:
            self.call("unit_ale_act", p["token"])
        self.assertIn("too soon", str(cm.exception))
        p = self.call("unit_ale_prepare", SVC_A)
        self.r.unit_tokens[p["token"]] = (time.monotonic() - gale_rx.UNIT_STEP_TTL_S - 1,) + self.r.unit_tokens[p["token"]][1:]
        with self.assertRaises(gale_rx.Refused) as cm:
            self.call("unit_ale_act", p["token"])
        self.assertIn("over 120 s old", str(cm.exception))
        self.assertEqual(self.r.grants, {})
        self.assertEqual(self.grant(), {"ok": True, "exit": 0, "step": "ale_answer", "mode": "ale", "service": SVC_A})
        self.assertEqual(self.r.grants, {SVC_A: {"ale"}})

    def test_the_step_checks_every_gate_again_at_the_act(self):
        p = self.call("unit_ale_prepare", SVC_A)
        self.r.unit_tokens[p["token"]] = (time.monotonic() - 1.0,) + self.r.unit_tokens[p["token"]][1:]
        self.emcon = "EMCON is on: nothing is sent"
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_ale_act", p["token"])
        self.assertEqual(self.r.grants, {})
        self.emcon, self.attest = None, "no tx-enabled file on the 857Draws unit"
        with self.assertRaises(gale_rx.Refused) as cm:
            self.call("unit_ale_prepare", SVC_A)
        self.assertIn("DUMMY LOAD attestation", str(cm.exception))

    # ---- each revocation ----
    def test_revoke_turns_it_off_and_grant_is_refused(self):
        self.grant()
        rep = self.call("unit_keyer", {"cmd": "revoke", "mode": "ale"})
        self.assertEqual((rep["ok"], rep["grants"], self.r.grants), (True, [], {}))
        self.grant()
        self.assertEqual(self.call("unit_keyer", {"cmd": "revoke", "mode": "all", "service": SVC_A})["grants"], [])
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_keyer", {"cmd": "revoke", "mode": "bogus"})
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_keyer", {"cmd": "grant", "mode": "ale", "service": SVC_A})

    def test_radio_head_standing_grant_requires_a_bound_single_use_confirmation(self):
        self.r.tables[SVC_A]["messages"]["automatic_modes"] += ["machine", "auto_qsl"]
        prepare = {"cmd": "prepare", "kind": "standing:machine", "service": SVC_A}
        grant = {"cmd": "grant", "mode": "machine", "service": SVC_A}
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_keyer", grant)
        prepared = self.call("unit_keyer", prepare)
        self.assertEqual(prepared["confirm"], {"kind": "standing", "mode": "machine", "service": SVC_A})
        self.assertEqual(self.r.grants, {})
        token = prepared["token"]
        self.r.unit_tokens[token] = (time.monotonic() - 1,) + self.r.unit_tokens[token][1:]
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_keyer", dict(grant, mode="auto_qsl", token=token))
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_keyer", dict(grant, token=token))
        prepared = self.call("unit_keyer", prepare)
        token = prepared["token"]
        self.r.unit_tokens[token] = (time.monotonic() - 1,) + self.r.unit_tokens[token][1:]
        self.assertTrue(self.call("unit_keyer", dict(grant, token=token))["ok"])
        self.assertEqual(self.r.grants, {SVC_A: {"machine"}})
        with self.assertRaises(gale_rx.Refused):
            self.call("unit_keyer", dict(grant, token=token))

    def test_the_attestation_failing_revokes_it(self):
        self.grant()
        self.attest = "the file is not believed"
        self.call("unit_grant_watch", 0.0)
        self.assertEqual(self.r.grants, {})
        self.assertIn(("grant-revoked", {"service": SVC_A, "kind": "ale",
                                         "why": "the operator's DUMMY LOAD attestation, read back from the Pi does not "
                                                "hold (the file is not believed)"}), self.events)

    def test_emcon_on_revokes_it(self):
        self.grant()
        self.emcon = "EMCON is on: nothing is sent"
        self.call("unit_grant_watch", 100.0)
        end = time.time() + 5
        while self.r.grants and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(self.r.grants, {})

    def test_attestation_loss_revokes_data_grants_without_an_ale_grant(self):
        self.r.grants[SVC_A] = {"machine", "auto_qsl"}
        self.attest = "attestation expired"
        self.call("unit_grant_watch", 0.0)
        self.assertEqual(self.r.grants, {})

    def test_emcon_revokes_data_grants_without_an_ale_grant(self):
        self.r.grants[SVC_A] = {"machine", "auto_qsl"}
        self.emcon = "EMCON is on"
        with unittest.mock.patch.object(gale_rx.threading, "Thread") as thread:
            thread.side_effect = lambda *, target, daemon: types.SimpleNamespace(start=target)
            self.call("unit_grant_watch", 100.0)
        self.assertEqual(self.r.grants, {})

    def test_unit_accepts_approved_automatic_sis_submission(self):
        r = self.r
        r.conf.update({"waveform-mode": "600S", "send-wait-s": "10"})
        r.tables[SVC_A]["messages"]["automatic_modes"] += ["machine", "auto_qsl"]
        r.grants[SVC_A] = {"machine", "auto_qsl"}
        r.send_channel = lambda svc: "test"
        row = {"label": "test"}
        r.channel_of = lambda svc, label: (row, None)
        r.pick_radio = lambda channel: ("test", None)
        r.table_refusal = unittest.mock.Mock(return_value=None)
        r.unit_spool = lambda: self.d
        r.new_id = lambda prefix: "K1"
        r.sends = {}
        updu = b"fixture"
        digest = hashlib.sha256(updu).hexdigest()
        for mode in ("machine", "auto_qsl"):
            with self.subTest(mode=mode), unittest.mock.patch.object(gale_rx.threading, "Thread"):
                req = {"updu": updu, "sha256": digest, "ttl": 0, "tx_mode": sis.TX_NON_ARQ,
                       "payload_metadata": (digest, "", time.monotonic() + 10, "", mode, "")}
                self.assertIsNone(self.call("sis_submit", 1, SVC_A, "automatic", req))
                self.assertEqual(r.sends["K1"]["c"]["standing"], mode)
                self.assertEqual(r.table_refusal.call_args.args[2]["control"], "automatic")

    def test_unit_order_refuses_a_data_grant_revoked_during_readback(self):
        r = self.r
        r.grants[SVC_A] = {"machine"}
        r.tables[SVC_A]["messages"]["automatic_modes"].append("machine")
        wav = self.frame()
        data = b"fixture"
        s = {"send": "K1", "c": {"service": SVC_A, "channel": "test", "control": "automatic",
                                "kind": "automatic", "standing": "machine"},
             "wav_s": 1.0, "wav": wav, "wav_sha256": gale_rx.sha256_file(wav)[0],
             "req": {"sha256": hashlib.sha256(data).hexdigest()}}
        c = {"radio": "test"}
        r.finish, r.after_send = unittest.mock.Mock(), unittest.mock.Mock()
        r.start_payload_copy, r.note_last = unittest.mock.Mock(), unittest.mock.Mock()
        r.key_on = unittest.mock.Mock()

        def readback(_operation):
            self.call("unit_revoke", "turned off", "machine", SVC_A)
            return None, None

        r.gate_sync = readback
        with unittest.mock.patch.object(gale_rx.threading, "Thread") as thread:
            self.call("unit_order", s, c)
        thread.assert_not_called()
        r.finish.assert_called_once_with(s, "refused", f"no standing grant for machine in service {SVC_A}")
        r.after_send.assert_called_once_with(c)

    # ---- the frame: the scope, the gates, the key ----
    def order(self, path, peer="TESTCALL1", to=None, standing="ale"):
        o = {"wav": path, "wav_sha256": gale_rx.sha256_file(path)[0], "standing": standing}
        if standing == "ale":
            o["ale_answer"] = {"to": to or self.OWN, "peer": peer}
        return o

    def frame(self):
        path = os.path.join(self.d, "f.wav")
        import wave as wave_
        with wave_.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\0\0" * 48000)
        return path

    def claim(self):
        return {"service": SVC_A, "kind": "automatic", "radio": "draws857"}

    def refused(self, order):
        self.done_calls.clear()
        self.call("unit_ale_order", 7, self.claim(), order)
        self.assertEqual(len(self.done_calls), 1)
        n, rep = self.done_calls[0]
        self.assertEqual((n, rep["keyed"]), (7, False))
        return rep["reason"]

    def test_only_the_answer_to_an_individual_call_to_the_own_address_keys(self):
        self.grant()
        f = self.frame()
        self.assertIn("keys only the answer", self.refused(self.order(f, standing=None)))
        for peer in ("@?@", "@@?", "TEST?"):  # AllCall, AnyCall, a wildcard: no individual caller
            self.assertIn("individual call to this station's own address", self.refused(self.order(f, peer=peer)), peer)
        self.assertIn("individual call to this station's own address",
                      self.refused(self.order(f, to="TESTGRP")), "a group call: not to this station's own address")

    @unittest.mock.patch.object(time, "time", new=lambda: 100.0)
    def test_collective_answer_requires_selection_and_an_open_slot(self):
        self.grant()
        f = self.frame()
        # With a one-word peer, the first group slot starts at tick 14 and AnyCall at 20.
        for kind, addresses, ticks in (("group", "ABC,TESTOWN1", 14), ("anycall", "@@?", 20),
                                       ("anycall", "@@1", 20), ("anycall", "@N1", 20)):
            order = self.order(f, peer="XYZ")
            answer = order["ale_answer"]
            answer.update(call=kind, addresses=addresses, slot=1, end=time.time() - ticks * .392 / 3 - .01, lqa=False)
            self.assertIn("driver is not open", self.refused(order), addresses)
            for bad in (dict(slot=2), dict(end=1), dict(addresses="ABC,DEF" if kind == "group" else "@@X"),
                        dict(call="allcall", addresses="@?@"), dict(call="allcall", addresses="@1@")):
                self.assertIn("invalid or missed ALE response slot",
                              self.refused(dict(order, ale_answer=dict(answer, **bad))), (addresses, bad))

    def test_a_frame_needs_the_grant_and_every_gate(self):
        f = self.frame()
        self.assertIn("no standing grant for ale", self.refused(self.order(f)))
        self.grant()
        o = self.order(f)
        o["wav_sha256"] = "0" * 64
        self.assertIn("not the one built", self.refused(o))
        self.assertIn("driver is not open", self.refused(self.order(f)))
        self.r.unit_halt = "the burst may have gone out"
        self.assertIn("This radio sends nothing", self.refused(self.order(f)))
        self.r.unit_halt = None
        self.r.conf["draws-ssh-hold"] = "no"
        self.assertIn("draws-ssh-hold", self.refused(self.order(f)))
        self.r.conf["draws-ssh-hold"] = "yes"
        self.emcon = "EMCON is on: nothing is sent"
        self.assertEqual(self.refused(self.order(f)), "EMCON is on: nothing is sent")
        self.assertEqual(self.r.grants, {}, "a frame refused for EMCON revokes the grant")

    def test_the_answer_frame_reads_no_attestation_back(self):
        """Alex, 2026-12-01: "Drop the DUMMY LOAD Attestetion READBACK and see if that works. Its a gimic anyway".
        The grant still reads it back; the frame does not, and an attestation that no longer reads true does not
        refuse it (the grant's watch revokes on the last read, as before)."""
        self.grant()
        self.assertEqual(self.reads, ["read", "read"], "the step's prepare and act each read it back")
        self.reads.clear()
        self.attest = "no tx-enabled file on the 857Draws unit"
        self.assertIn("driver is not open", self.refused(self.order(self.frame())), "past every gate, to the driver")
        self.assertEqual(self.reads, [], "the frame read nothing back")
        self.assertIsNone(self.call("unit_ale_gate", SVC_A, 1.0, True, False), "the frame's gates, no attestation")

    def test_the_grant_still_requires_the_dummy_load(self):
        self.attest = "no tx-enabled file on the 857Draws unit"
        with self.assertRaises(gale_rx.Refused) as cm:
            self.grant()
        self.assertIn("DUMMY LOAD attestation", str(cm.exception))
        self.assertEqual(self.r.grants, {})

    def test_the_answer_keys_through_draws_send(self):
        from ale_ctl import Manager

        self.grant()
        original = self.r.ale
        manager = Manager(self.r)
        manager.proc = original.proc
        commands = []
        manager.proc.connected = lambda: True
        manager.proc.send = commands.append
        manager.order_done = original.order_done
        self.r.ale = manager
        self.r.cat_radio = lambda: self.claim()["radio"]
        f = self.frame()
        sent = []

        during, runner = [], self.r
        class Drv(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
                during.append(runner.tx_state()["keyed"])
                sent.append(wav)
                flags.append(ale_answer)
                return gale_rx.radio_head.Outcome(True, 0, "", tx={
                    "ptt_on": "2026-12-01T01:00:00.100Z", "play_start": "2026-12-01T01:00:00.212Z",
                    "ptt_off": "2026-12-01T01:00:01.900Z", "audio_s": 1.568, "player": "held"})

            def hold_refusal(self):
                return None

            def hold_check(self):
                return True
        flags = []
        self.r.cat = Drv()
        self.call("unit_ale_order", 7, self.claim(), self.order(f))
        self.assertEqual(commands, ["LOCAL-TX ON"])
        end = time.time() + 5
        while not self.r.done and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(sent, [f])
        # an ALE answer frame: draws-send --ale-answer, the Pi's second DUMMY LOAD check skipped (Alex, 2026-12-01)
        self.assertEqual(flags, [True])
        self.assertEqual(during, [True] * len(flags), "the TX indicator's state while draws-send runs")
        tag, n, _sent, out, _why = self.r.done[0]
        self.assertEqual((tag, n), ("ale-unit", 7))
        self.call("unit_ale_done", n, out)
        self.assertEqual([k["service"] for e, k in self.events if e == "unit-send"], [SVC_A])
        self.assertEqual(commands, ["LOCAL-TX ON", "LOCAL-TX OFF"])
        self.assertEqual(self.done_calls, [(7, {"ok": True, "exit": 0, "keyed": True, "reason": ""})])
        # The answer's phase times, as a send's (unit_times), for T3's order to air: this host's order; no gates'
        # end, since the frame reads nothing back.
        ut = self.done_times[0]
        self.assertEqual(set(ut), {"order", "gate_end", "send_start", "send_end", "ptt_order", "ptt_on", "play_start",
                                   "ptt_off", "audio_s", "lead_set_ms", "player", "ssh"})
        self.assertEqual((ut["play_start"], ut["player"]), ("2026-12-01T01:00:00.212Z", "held"))
        self.assertRegex(ut["order"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertIsNone(ut["gate_end"])
        self.assertEqual(ut["ssh"], "held")
        self.assertEqual(self.r.unit_ale_t, {}, "the frame's times are taken once")
        self.call("unit_ale_done", 8, gale_rx.radio_head.Outcome(None, 11, "may have gone out"))
        self.assertEqual(self.r.unit_halt, "may have gone out", "a may-have-gone-out stops every later send")

    def test_a_frame_between_two_questions_is_counted_once(self):
        """The TX indicator's count, through ale-link's own order of a frame (Manager.order_frame), on a radio
        head: a frame that begins and ends between two questions shows as one more order, not two."""
        from ale_ctl import Manager

        self.grant()
        original = self.r.ale
        manager = Manager(self.r)
        manager.proc = original.proc
        manager.proc.connected = lambda: True
        manager.proc.send = lambda line: None
        manager.order_done = original.order_done
        self.r.ale = manager
        self.r.cat_radio = lambda: self.claim()["radio"]
        self.r.sha256_of = lambda path: gale_rx.sha256_file(path)[0]

        class Drv(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
                return gale_rx.radio_head.Outcome(True, 0, "", tx={
                    "ptt_on": "2026-12-01T01:00:00.100Z", "play_start": "2026-12-01T01:00:00.212Z",
                    "ptt_off": "2026-12-01T01:00:01.900Z", "audio_s": 1.568, "player": "held"})

            def hold_refusal(self):
                return None

            def hold_check(self):
                return True
        self.r.cat = Drv()
        c = dict(self.claim(), claim=1, ale_channel="A", owner="ale")
        self.r.claims = {c["radio"]: c}
        before = self.r.tx_state()
        manager.order_frame(7, c, "responding", "TESTCALL1", self.frame(), None, time.time())
        end = time.time() + 5
        while not self.r.done and time.time() < end:
            time.sleep(0.01)
        _tag, n, _sent, out, _why = self.r.done[0]
        self.call("unit_ale_done", n, out)
        self.assertTrue(self.done_calls[-1][1]["keyed"], self.done_calls)
        manager.key(c, False)  # order_done's part, replaced here
        after = self.r.tx_state()
        self.assertEqual((before["keyed"], after["keyed"]), (False, False))
        self.assertEqual(after["orders"] - before["orders"], 1)

    # ---- a prepared RLSU reply: draws-send holds draws-txwav's go? until the listen clears (2026-12-04) ----
    def prepared(self, ready, listen=None):
        """The answer ordered with an RLSU schedule (target 300 ms out, latest 392 ms), ale_ctl's rlsu_ready answered
        by ready() and its rlsu_listen by listen; a draws-send that reads the go file until it no longer says wait.
        (said, when, kwargs, sched)."""
        self.grant()
        f = self.frame()
        seen = {}

        class Drv(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
                seen["kw"] = {"go": go, "go_wait": go_wait, "ale_answer": ale_answer}
                end = time.time() + 2
                said = None
                while go and time.time() < end:
                    with open(go, encoding="utf-8") as fh:
                        said = fh.readline().strip()
                    if said != "wait":
                        break
                    time.sleep(0.001)
                seen["said"], seen["at"] = said, time.time()
                return gale_rx.radio_head.Outcome(said == "go", 0 if said == "go" else 4, "")

            def hold_refusal(self):
                return None

            def hold_check(self):
                return True
        self.r.cat = Drv()
        self.r.ale.rlsu_ready = lambda frame, claim: ready(frame, claim)
        self.r.ale.rlsu_listen = lambda frame: listen
        now = time.time()
        sched = {"frame": "7", "target": now + 0.300, "latest": now + 0.392}
        order = dict(self.order(f), rlsu_reply=sched)
        self.call("unit_ale_order", "7", dict(self.claim(), claim="C-1"), order)
        end = time.time() + 5
        while not self.r.done and time.time() < end:
            time.sleep(0.005)
        self.assertEqual(len(self.r.done), 1)
        self.assertFalse(os.path.exists(f + ".go"), "the go file goes with the send")
        return seen.get("said"), seen.get("at"), seen.get("kw"), sched

    def test_a_prepared_reply_is_held_and_goes_when_the_listen_clears_at_its_time(self):
        asked = []
        said, at, kw, sched = self.prepared(lambda frame, claim: asked.append((frame, claim)) or True)
        lead = gale_rx.UNIT_GO_LEAD_SET_MS / 1000 + gale_rx.UNIT_GO_PTT_S
        self.assertEqual((kw["go_wait"], kw["ale_answer"]), (True, True), "draws-send --ale-answer, the timed go")
        self.assertTrue(kw["go"] and kw["go"].endswith(".go"), kw)
        self.assertEqual(said, "go")
        self.assertEqual(asked[0], ("7", "C-1"), "ale_ctl's rlsu_ready, for this frame under this claim")
        self.assertGreaterEqual(at, sched["target"] - lead - 0.002, "not before the target less the go's lead")
        self.assertLess(at, sched["target"] - lead + 0.040)
        self.assertIn("ale-rlsu-go", [e for e, _ in self.events])

    def test_a_prepared_reply_whose_listen_never_clears_is_stopped_at_its_deadline(self):
        said, at, kw, sched = self.prepared(lambda frame, claim: False)
        lead = gale_rx.UNIT_GO_LEAD_SET_MS / 1000 + gale_rx.UNIT_GO_PTT_S
        self.assertEqual(said, "stop")
        self.assertGreaterEqual(at, sched["latest"] - lead - 0.002)
        self.assertEqual(self.done_calls, [])  # the result goes back through unit_ale_done, from the loop
        n, out = self.r.done[0][1], self.r.done[0][3]
        self.call("unit_ale_done", n, out)
        self.assertEqual(self.done_calls[0][1]["keyed"], False)

    def test_a_stopped_reply_s_log_carries_what_the_listen_read(self):
        listen = {"clear": False, "until_ms": None, "quiet_since_ms": 440.0, "quiet_end_ms": 880.0,
                  "max_dbfs": -45.5, "busy_dbfs": -46.0}
        said, _at, _kw, _sched = self.prepared(lambda frame, claim: False, listen=listen)
        self.assertEqual(said, "stop")
        go = [kw for e, kw in self.events if e == "ale-rlsu-go"]
        self.assertEqual(go[0]["listen"], listen)

    def test_a_go_s_log_carries_no_listen(self):
        said, _at, _kw, _sched = self.prepared(lambda frame, claim: True, listen={"rlsu_clear": "absent"})
        self.assertEqual(said, "go")
        go = [kw for e, kw in self.events if e == "ale-rlsu-go"]
        self.assertNotIn("listen", go[0], "ale_ctl logs the go's listen itself (ale-rlsu-ready)")

    def test_the_radio_request_for_a_prepared_reply_carries_the_listen(self):
        listen = {"rlsu_clear": "absent"}
        self.r.ale.rlsu_ready = lambda frame, claim: True
        self.r.ale.rlsu_listen = lambda frame: listen
        self.r.ale.rlsu_busy = lambda frame: False
        self.assertEqual(self.call("req_radio", {"cmd": "radio", "rlsu_reply": "7", "claim": "C-1"}),
                         {"ok": True, "ready": True, "listen": listen, "busy": False})
        self.r.ale.rlsu_busy = lambda frame: True   # the listen read occupied: gale-key plays CONTINUE, NO_TRAF_CHAN
        self.assertTrue(self.call("req_radio", {"cmd": "radio", "rlsu_reply": "7", "claim": "C-1"})["busy"])
        self.r.ale.rlsu_ready = lambda frame, claim: None
        self.r.ale.rlsu_listen = lambda frame: None
        self.assertEqual(self.call("req_radio", {"cmd": "radio", "rlsu_reply": "7", "claim": "C-1"}),
                         {"ok": False, "ready": None, "listen": None, "busy": False})

    def test_a_prepared_reply_cancelled_before_its_go_is_stopped_at_once(self):
        said, at, _kw, sched = self.prepared(lambda frame, claim: None)
        lead = gale_rx.UNIT_GO_LEAD_SET_MS / 1000 + gale_rx.UNIT_GO_PTT_S
        self.assertEqual(said, "stop")
        self.assertLess(at, sched["target"] - lead + 0.040, "stopped at its first ask, not held to the deadline")

    def test_the_go_s_lead_follows_the_pi_s_ptt_lead(self):
        self.assertAlmostEqual(self.call("unit_go_lead_s"), 0.130)
        self.r.unit_lead_set_ms = 150
        self.assertAlmostEqual(self.call("unit_go_lead_s"), 0.180)

    def test_ale_ctl_prepares_a_radio_head_s_rlsu_reply(self):
        import ale_ctl
        self.r.conf.update({"ale-rlsu-addresses": os.path.join(self.d, "a.json"), "ale-rlsu-generator": "g",
                            "ale-rlsu-decoder": "d", "ale-rlsu-channel": "0", "ale-rlsu-busy-dbfs": "-50",
                            "ale-rlsu-order-lead-ms": "352"})
        m = ale_ctl.Manager(self.r)
        started = []

        class Proc:
            def __init__(self, svc, addr, link, feed, log):
                started.append(link)

            def start(self, mono):
                pass
        real = ale_ctl.Proc
        ale_ctl.Proc = Proc
        try:
            m.start((SVC_A, self.OWN), time.monotonic())
        finally:
            ale_ctl.Proc = real
        self.assertIn("--prepare-reply", started[0], "a radio head's reply is prepared too")
        # The answer's order carries the schedule from the call's end, as gale-key's does.
        m.proc = types.SimpleNamespace(address=self.OWN, send=lambda line: None)
        m.called["TESTCALL1"] = ("x", time.monotonic(), 1000.0, time.time())
        m.control = lambda c: {"control": "automatic", "standing": "ale"}
        m.key = lambda c, on, start=None: None
        orders = []
        self.r.unit_ale_order = lambda n, c, order: orders.append(order)
        self.r.sha256_of = lambda path: "0" * 64
        c = dict(self.claim(), claim="C-1", ale_channel="C1", owner="ale")
        m.order_frame("7", c, "responding", "TESTCALL1", self.frame(), 100, time.time())
        self.assertEqual(orders[0]["rlsu_reply"], {"frame": "7", "target": 1000.920, "latest": 1001.012})
        self.assertEqual(m.frames["7"]["rlsu_latest"], 1001.012)

    # ---- an operator's call from the radio head (Alex, 2026-12-01: Har calls, Gangleri scans) ----
    def call_claim(self, to="TESTCALL2", kind="operator"):
        return {"service": SVC_A, "kind": kind, "radio": "draws857", "to": to, "owner": "core"}

    def call_order(self, path):
        return {"wav": path, "wav_sha256": gale_rx.sha256_file(path)[0], "standing": None, "control": "local"}

    def call_refused(self, claim, order, state="calling"):
        self.done_calls.clear()
        self.r.ale.frames = {7: {"state": state}}
        self.call("unit_ale_order", 7, claim, order)
        self.assertEqual(len(self.done_calls), 1)
        self.assertEqual(self.done_calls[0][1]["keyed"], False)
        return self.done_calls[0][1]["reason"]

    # ---- the follow-on channel on a radio head (#154): the caller's offer and the called station's reply ----
    FOLLOW = gale_rx.services.ALE_FOLLOW_ON_MODE

    def follow_on_table(self):
        self.r.tables[SVC_A]["messages"]["automatic_modes"] += [self.FOLLOW]

    def follow_on_grant(self):
        prepared = self.call("unit_keyer", {"cmd": "prepare", "kind": "standing:" + self.FOLLOW, "service": SVC_A})
        token = prepared["token"]
        self.r.unit_tokens[token] = (time.monotonic() - 1,) + self.r.unit_tokens[token][1:]
        return self.call("unit_keyer", {"cmd": "grant", "mode": self.FOLLOW, "service": SVC_A, "token": token})

    def reply_order(self, path, to="TOWN1", peer="TPEER1"):
        return {"wav": path, "wav_sha256": gale_rx.sha256_file(path)[0], "standing": self.FOLLOW,
                "control": "automatic", "ale_follow_on": {"to": to, "peer": peer}}

    def test_a_radio_head_holds_the_follow_on_reply_grant_by_its_own_y_alone(self):
        with self.assertRaises(gale_rx.Refused):  # the table must list it
            self.call("unit_keyer", {"cmd": "prepare", "kind": "standing:" + self.FOLLOW, "service": SVC_A})
        self.follow_on_table()
        self.grant()
        self.assertEqual(self.r.grants, {SVC_A: {"ale"}}, "ALE ANSWER grants ale alone, never the follow-on reply")
        with self.assertRaises(gale_rx.Refused):  # no operator's y, no grant
            self.call("unit_keyer", {"cmd": "grant", "mode": self.FOLLOW, "service": SVC_A})
        self.assertEqual(self.follow_on_grant(), {"ok": True, "exit": 0, "mode": self.FOLLOW, "service": SVC_A})
        self.assertEqual(self.r.grants, {SVC_A: {"ale", self.FOLLOW}})
        self.call("unit_keyer", {"cmd": "revoke", "mode": self.FOLLOW})
        self.assertEqual(self.r.grants, {SVC_A: {"ale"}})

    def test_the_called_radio_heads_follow_on_reply_keys_under_its_grant_alone(self):
        self.follow_on_table()
        self.r.ale.proc.address = "TOWN1"
        f = self.frame()
        claim = dict(self.claim(), owner="ale")

        def reason(order, state="channel-reply"):
            self.done_calls.clear()
            self.r.ale.frames = {7: {"state": state}}
            self.call("unit_ale_order", 7, claim, order)
            self.assertEqual(len(self.done_calls), 1)
            self.assertFalse(self.done_calls[0][1]["keyed"])
            return self.done_calls[0][1]["reason"]
        self.grant()
        self.assertIn(f"no standing grant for {self.FOLLOW}", reason(self.reply_order(f)), "ale is not the reply's grant")
        self.follow_on_grant()
        self.assertIn("driver is not open", reason(self.reply_order(f)), "every gate passed, to draws-send")
        self.assertIn(self.FOLLOW, reason(self.reply_order(f), state="responding"), "the reply's grant keys the reply alone")
        self.assertIn(self.FOLLOW, reason(self.reply_order(f, to="TOTHER")), "a link to this station's own address")
        self.assertIn(self.FOLLOW, reason(self.reply_order(f, peer="TOWN1")))
        self.assertIn(self.FOLLOW, reason(self.reply_order(f, peer="@?@")))
        self.assertIn(self.FOLLOW, reason(dict(self.reply_order(f), ale_follow_on=None)))
        self.attest = "no tx-enabled file on the 857Draws unit"   # the answer's path: no read-back
        self.assertIn("driver is not open", reason(self.reply_order(f)))
        self.attest, self.emcon = None, "EMCON is on: nothing is sent"
        self.assertEqual(reason(self.reply_order(f)), "EMCON is on: nothing is sent")

    def test_the_calling_radio_heads_follow_on_offer_keys_as_its_call(self):
        f = self.frame()
        self.assertIn("keys only the answer", self.call_refused(self.call_claim(), self.call_order(f), state="channel-offer"),
                      "an offer belongs to a call that asked for the follow-on channel")
        claim = dict(self.call_claim(), follow_on_role="data")
        self.assertIn("driver is not open", self.call_refused(claim, self.call_order(f), state="channel-offer"),
                      "no grant asked: the operator's call, past every gate, to draws-send")
        self.assertEqual(self.r.grants, {})
        self.assertIn("keys only the answer", self.call_refused(dict(claim, kind="automatic"), self.call_order(f),
                                                                state="channel-offer"))

    def test_an_operators_call_needs_no_grant_and_keeps_every_other_gate(self):
        f = self.frame()
        self.attest = "no tx-enabled file on the 857Draws unit"  # not on the call's path (Alex: "a dev only hook")
        self.assertIn("driver is not open", self.call_refused(self.call_claim(), self.call_order(f)),
                      "no ale grant and no attestation asked: past every gate, to the driver")
        self.assertEqual(self.reads, [], "the call read nothing back")
        self.r.unit_halt = "the burst may have gone out"
        self.assertIn("This radio sends nothing", self.call_refused(self.call_claim(), self.call_order(f)))
        self.r.unit_halt = None
        self.r.conf["draws-ssh-hold"] = "no"
        self.assertIn("draws-ssh-hold", self.call_refused(self.call_claim(), self.call_order(f)))
        self.r.conf["draws-ssh-hold"] = "yes"
        self.emcon = "EMCON is on: nothing is sent"
        self.assertEqual(self.call_refused(self.call_claim(), self.call_order(f)), "EMCON is on: nothing is sent")
        self.emcon = None
        self.r.tables[SVC_A]["transmit"] = False
        self.assertIn("only receives", self.call_refused(self.call_claim(), self.call_order(f)))

    def test_only_an_operators_call_to_an_individual_address_keys(self):
        f = self.frame()
        why = "keys only the answer to a call to this station, and the frames of an operator's call"
        self.assertIn(why, self.call_refused(self.call_claim(kind="automatic"), self.call_order(f)))
        for to in self.COLLECTIVES:
            self.assertIn("driver is not open", self.call_refused(self.call_claim(to=to), self.call_order(f)), to)
            self.assertIn(why, self.call_refused(self.call_claim(to=to, kind="automatic"), self.call_order(f)), to)
        for to in self.INVALID_TARGETS:
            self.assertIn(why, self.call_refused(self.call_claim(to=to), self.call_order(f)), to)
        self.assertIn(why, self.call_refused(self.call_claim(), self.call_order(f), state="responding"))
        o = self.call_order(f)
        o["standing"] = "routing"
        self.assertIn(why, self.call_refused(self.call_claim(), o))

    def test_a_calls_frames_key_through_draws_send_with_their_end(self):
        f = self.frame()
        sent, flags = [], []

        during, runner = [], self.r
        class Drv(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
                during.append(runner.tx_state()["keyed"])
                sent.append(wav)
                flags.append(ale_answer)
                return gale_rx.radio_head.Outcome(True, 0, "", tx={
                    "ptt_on": "2026-12-01T01:00:00.100Z", "play_start": "2026-12-01T01:00:00.200Z",
                    "ptt_off": "2026-12-01T01:00:10.000Z", "audio_s": 9.5, "player": "held"})

            def hold_refusal(self):
                return None

            def hold_check(self):
                return True
        self.r.cat = Drv()
        for n, state in enumerate(("calling", "acknowledging", "terminating"), 1):
            self.r.ale.frames = {n: {"state": state}}
            self.r.done.clear()
            self.call("unit_ale_order", n, self.call_claim(), self.call_order(f))
            end = time.time() + 5
            while not self.r.done and time.time() < end:
                time.sleep(0.01)
            tag, k, _sent, out, _why = self.r.done[0]
            self.call("unit_ale_done", k, out)
            rep = self.done_calls[-1][1]
            self.assertTrue(rep["keyed"], state)
            # The frame's end relayed to ale-link: the Pi's play start plus the audio (docs/ale-link.md).
            self.assertAlmostEqual(rep["played_end"],
                                   gale_rx.ale_ctl.utc_s("2026-12-01T01:00:00.200Z") + 9.5, places=3)
        self.assertEqual(len(sent), 3)
        self.assertEqual(flags, [True, True, True], "the answer's fast path: the acknowledgment has the same window")
        self.assertEqual(during, [True] * len(flags), "the TX indicator's state while draws-send runs")
        self.assertEqual(self.r.grants, {}, "no grant asked or made")
        self.assertIn(("send-ordered", {"kind": "operator", "radio": "draws857", "to": gale_rx.UNIT_PTT, "dry": False,
                                        "ale": "calling"}), self.events)

    def test_the_unit_s_stream_comes_from_its_rtp_env(self):
        env = os.path.join(self.d, "rtp.env")
        write(env, "# made-up values\nRTP_DEST=239.0.0.9\nRTP_PORT=5004\nRTP_IFACE=eth9\nRTP_TTL=1\n", 0o644)
        self.assertEqual(gale_rx.rtp_env_source(env), "rtp:239.0.0.9:5004:eth9")
        write(env, 'RTP_DEST="239.0.0.9"\nRTP_PORT=5004\nRTP_IFACE=\n', 0o644)
        self.assertEqual(gale_rx.rtp_env_source(env), "rtp:239.0.0.9:5004")
        for bad in ("RTP_DEST=10.0.0.9\nRTP_PORT=5004\n", "RTP_DEST=239.0.0.9\nRTP_PORT=x\n", "RTP_PORT=5004\n",
                    "RTP_DEST=239.0.0.9\nRTP_PORT=5004\nRTP_IFACE=a b\n"):
            write(env, bad, 0o644)
            self.assertEqual(gale_rx.rtp_env_source(env), "", bad)
        self.assertEqual(gale_rx.rtp_env_source(os.path.join(self.d, "none.env")), "")
        import ale_ctl
        write(env, "RTP_DEST=239.0.0.9\nRTP_PORT=5004\n", 0o644)
        self.r.conf.pop("ale-audio-source")
        self.r.conf["draws-rtp-env"] = env
        self.assertEqual(ale_ctl.Manager(self.r).source(), "rtp:239.0.0.9:5004")
        self.r.conf["ale-audio-source"] = "rtp:239.0.0.1:5006"
        self.assertEqual(ale_ctl.Manager(self.r).source(), "rtp:239.0.0.1:5006", "the setting wins")

    # ---- the core's contract for a step's prepare ----
    # phoenix_nest_mars, saga/feat/appliance-core, src/appliance-core/src/api_steps.cpp, step_prepare (the checks
    # after gale-key's reply, lines 220-241 at eaebf6b), and src/appliance-core/docs/api.md, "### step_prepare":
    # a reply the core holds is ok, has a token, a question and a typed answer (in the reply or its confirm),
    # names the step asked for if it names one, and in confirm.service the service asked for when the step is
    # bench, first_on_air or ale_answer (for_service); a step that keys (bench, first_on_air) names its channel.
    CORE_FOR_SERVICE = ("bench", "first_on_air", "ale_answer")
    CORE_KEYS = ("bench", "first_on_air")

    def core_holds(self, step, service, rep):
        """None when the core's step_prepare would hold this reply, else the core's own reason."""
        c = rep.get("confirm") if isinstance(rep.get("confirm"), dict) else {}
        got_step = rep.get("step") or c.get("step") or ""
        if rep.get("ok") is not True:
            return "not ok"
        if not rep.get("token"):
            return "the controller answered ok but gave no token: nothing to confirm"
        if not (rep.get("phrase") or c.get("phrase")) or not (rep.get("question") or c.get("question")):
            return "the controller gave no question or typed answer: nothing to confirm"
        if got_step and got_step != step:
            return "the controller's summary names another step than " + step
        if step in self.CORE_FOR_SERVICE and c.get("service") != service:
            return "the controller's summary names another service than " + service
        if step in self.CORE_KEYS and not c.get("channel"):
            return "the controller's summary names no channel"
        return None

    def test_every_step_prepare_on_a_radio_head_meets_the_core_s_contract(self):
        """Every step the controller prepares on a radio head (every step the core can ask for): either refused,
        or a reply the core holds. Choice 6, 2026-12-01: ALE ANSWER's confirm named no service, and the core
        refused it on Har ("the controller's summary names another service than amateur: not held")."""
        import ale_ctl
        self.r.ale = types.SimpleNamespace(proc=types.SimpleNamespace(address=self.OWN),
                                           radio=lambda: ("draws857", None), order_done=lambda *a: None)
        self.r.service_table = lambda req: self.r.tables[req["service"]]  # the fixture's table, not the loader's
        held = []
        for step in gale_rx.STEP_NAMES + (gale_rx.CLEAR_STEP, gale_rx.ALE_STEP):
            req = {"cmd": "step_prepare", "step": step}
            if step in self.CORE_FOR_SERVICE:
                req["service"] = SVC_A
            try:
                rep = gale_rx.Runner.req_step_prepare(self.r, req)
            except gale_rx.Refused:
                continue  # refused by the controller: the core passes the reason on, and holds nothing
            self.assertIsInstance(rep, dict, step)
            self.assertIsNone(self.core_holds(step, req.get("service", ""), rep), (step, rep))
            held.append(step)
        self.assertEqual(sorted(held), sorted(["dummy_load", "dummy_load_clear", "ale_answer"]),
                         "the steps a radio head prepares itself")

    def test_a_message_on_a_link_through_the_radio_head_ends_the_hold_and_the_link_ends_on_twas(self):
        """A message that rode a link on the radio head (draws-send): when its key is over, ale-link is told of the
        traffic and its hold ends (ACTIVITY, UNHOLD), as on gale-key's path, so the link's TWAS goes when the link is
        released, not when the claim's hold_s runs out (the second t1 run of 2026-12-01: the TWAS waited 53 s)."""
        import ale_ctl

        class Link:
            """ale-link's control socket, as far as the hold goes: a TWAS asked for while held waits for UNHOLD."""
            def __init__(self):
                self.lines, self.held, self.twas = [], False, []

            def send(self, line):
                self.lines.append(line)
                if line == "HOLD":
                    self.held = True
                elif line == "UNHOLD":
                    self.held = False
                    self.twas += [x for x in self.lines if x.startswith("RELEASE ")][len(self.twas):]
                elif line.startswith("RELEASE ") and not self.held:
                    self.twas.append(line)

            def connected(self):
                return True

        m = ale_ctl.Manager(self.r)
        m.proc = Link()
        m.proc.service, m.proc.address = SVC_A, self.OWN
        self.r.ale = m
        mono = time.monotonic()
        c = {"claim": "C-link", "radio": "draws857", "service": SVC_A, "kind": "operator", "caller": True, "granted": True,
             "to": "TESTCALL2", "ale": "linked", "ale_channel": "14BALE", "hold_s": 120.0, "since_mono": mono,
             "keyed": True, "send": "S-1"}
        self.r.claims, self.r.line = {"draws857": c}, []
        self.assertTrue(m.hold() is False and m.proc.held, "the message asked ale-link to hold the radio (HOLD)")
        m.held = True
        self.r.sends = {"S-1": {"send": "S-1", "claim": "C-link", "c": {"kind": "operator", "service": SVC_A,
                                                                        "channel": "14BALE"},
                                "req": {"sha256": "0" * 64}, "wav": os.path.join(self.d, "burst.wav")}}
        self.r.finish = lambda s, result, why, reason=None: self.r.sends.pop(s["send"], None)
        self.call("unit_done", "S-1", gale_rx.radio_head.Outcome(True, 0, ""))
        self.assertEqual([k["service"] for e, k in self.events if e == "unit-send"], [SVC_A])
        self.assertEqual(m.proc.lines[-2:], ["ACTIVITY TESTCALL2", "UNHOLD"], m.proc.lines)
        self.assertFalse(m.proc.held or m.holding or m.held, "the hold is over")
        self.assertIs(self.r.claims.get("draws857"), c, "the link keeps its claim after the message")
        self.assertIsNone(c["send"])
        # The operator ends the link now: its TWAS goes at once, long before the claim's hold_s.
        self.assertFalse(m.release(c, "released"))
        self.assertEqual(m.proc.twas, ["RELEASE TESTCALL2"], "the TWAS went with the release")
        self.assertLess(time.monotonic() - mono, c["hold_s"])

    # ---- a Twa end's courtesy TWAS keeps the link's claim until its key is over (choice 6, 2026-12-01) ----
    def twa_rig(self):
        """The real ALE link control (ale_ctl.Manager) over this radio head, a linked call claim on 03DALE that moved
        the radio, and a draws-send that keys until the test lets it end."""
        import ale_ctl
        self.r.radios["draws857"]["transmit"] = True
        m = ale_ctl.Manager(self.r)
        lines = []
        m.proc = types.SimpleNamespace(service=SVC_A, address=self.OWN, send=lines.append, connected=lambda: True,
                                       poll=lambda mono, port: None)
        m.frame_refusal = lambda c, path: None  # the frame's own checks are tested above
        self.r.ale = m
        mono = time.monotonic()
        c = {"claim": "C-call", "radio": "draws857", "service": SVC_A, "kind": "operator", "caller": True,
             "granted": True, "owner": "core", "to": "TESTCALL2", "ale": "linked", "ale_channel": "03DALE",
             "hold_s": 120.0, "since_mono": mono, "keyed": False, "moved": True, "priority": 60}
        self.r.claims, self.r.line = {"draws857": c}, []
        self.r.target = "03DALE under the claim"  # release() sets it to None: the loop then tunes the park
        self.r.sched_deferred = None
        release, sent = threading.Event(), []

        class Drv(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
                sent.append(wav)
                release.wait(10)
                return gale_rx.radio_head.Outcome(True, 0, "")

            def hold_refusal(self):
                return None

            def hold_check(self):
                return True
        self.r.cat = Drv()
        self.r.grant = lambda: None
        return m, c, lines, release, sent

    def test_idle_ends_and_failed_calls_reset_the_modem_even_without_a_local_hold(self):
        for event, path in (("UNLINKED {} no activity for Twa", "twa"),
                            ("UNLINKED {} terminated by peer", "peer"),
                            ("FAILED {} no response", "failed")):
            with self.subTest(path=path):
                m, c, lines, _, _ = self.twa_rig()
                if path == "failed":
                    c["ale"] = "linking"
                m.on_line(event.format(c["to"]))
                self.assertEqual(lines.count("UNHOLD"), 1)
                self.assertTrue(any(ev == "ale-unhold" and fields["path"] == path for ev, fields in self.events))

    def test_late_link_cannot_replace_a_keyed_ending_ride(self):
        m, c, lines, _, _ = self.twa_rig()
        m.hold()
        m.on_line("HELD")
        c.update(send="active", keyed=True)
        m.on_ended("UNLINKED", c["to"], "terminated by peer")
        m.on_linked(c["to"], "caller")
        self.assertFalse(m.links)
        self.assertEqual(c["ale"], "ending")
        self.assertTrue(m.held)
        c["keyed"] = False
        self.call("ride_over", c)
        self.assertEqual(lines.count("UNHOLD"), 1)
        self.assertFalse(self.r.claims)

    def test_end_cancels_pending_hold_before_a_late_grant(self):
        for event in ("UNLINKED {} no activity for Twa", "UNLINKED {} terminated by peer",
                      "FAILED {} no response"):
            with self.subTest(path=event.split()[-1]):
                m, c, lines, _, _ = self.twa_rig()
                c["send"] = "pending"
                self.r.sends = {"pending": {"send": "pending", "state": "ale-hold", "claim": c["claim"]}}
                self.r.finish = lambda s, *args: self.r.sends.pop(s["send"])
                m.hold()
                m.on_line(event.format(c["to"]))
                m.on_line("HELD")
                self.assertFalse(self.r.sends or m.holding or m.held)
                self.assertEqual(lines.count("UNHOLD"), 1)
                self.assertTrue(any(ev == "ale-unhold" for ev, _ in self.events))

    def test_abandoned_hold_ends_without_activity(self):
        for path in ("disconnect", "ttl", "timeout", "refusal", "stop"):
            with self.subTest(path=path):
                m, c, lines, _, _ = self.twa_rig()
                c["send"] = "pending"
                s = {"send": "pending", "cid": 1, "claim": c["claim"], "state": "ale-hold",
                     "c": {"kind": "operator"}, "wav": self.frame(), "ttd": 0}
                self.r.sends = {"pending": s}
                self.r.finish = lambda s, *args: self.r.sends.pop(s["send"])
                m.hold()
                if path == "disconnect":
                    self.call("sis_dropped", 1)
                elif path == "stop":
                    m.proc.stop = lambda: None
                    m.stop_all()
                    self.assertFalse(m.holding or self.r.claims or self.r.sends)
                elif path == "timeout":
                    m.on_status(f"STATUS available links={c['to']}(caller) hold-asked wait=audio")
                    self.assertIn(("ale-hold-wait", {"why": "audio"}), self.events)
                    s.update(hold_until=0, ttd=None)
                    self.r.poll_later = self.r.poll_gate = lambda mono: None
                    self.r.step = self.r.sis_ask_at = None
                    self.call("poll_controller", time.monotonic())
                else:
                    m.on_line("HELD")
                    if path == "refusal":
                        s["ttd"] = None
                        self.r.unit = lambda: False
                        self.r.keyer_order = unittest.mock.Mock(side_effect=gale_rx.BurstError("refused"))
                    self.call("order", s, c)
                self.assertTrue(lines == ["HOLD", "UNHOLD"])
                self.assertFalse(self.r.sends)
                if path == "stop":
                    continue
                self.assertFalse(m.hold())
                self.assertEqual(lines.count("HOLD"), 2)

    def twas_tx(self, m, n=9):
        f = self.frame()
        m.on_line(f"TX {n} terminating TESTCALL2 {f} 1568")
        return n

    def twas_done(self, n):
        end = time.time() + 5
        while not self.r.done and time.time() < end:
            time.sleep(0.01)
        tag, k, _sent, out, _why = self.r.done.pop(0)
        self.assertEqual((tag, k), ("ale-unit", str(n)))
        self.call("unit_ale_done", k, out)

    def released(self):
        return [kw.get("why") for ev, kw in self.events if ev == "claim-released"]

    def test_a_twa_end_with_its_twas_keying_keeps_the_claim_until_the_key_is_over(self):
        """Today's sequence on Har: the courtesy TWAS ordered (draws-send under way), then UNLINKED "no activity for
        Twa", then the claim's release: the release waits, so the radio is not tuned to its park under the TWAS."""
        m, c, lines, go, sent = self.twa_rig()
        n = self.twas_tx(m)
        self.assertTrue(c["keyed"], "the TWAS is keying through draws-send")
        m.on_line("UNLINKED TESTCALL2 no activity for Twa")
        self.assertIs(self.r.claims.get("draws857"), c, "the claim is kept while the TWAS keys")
        self.assertEqual(self.r.target, "03DALE under the claim", "no park retune under the TWAS")
        self.assertIn(("claim-release-deferred", {"kind": "operator",
                                                  "why": "a key under it is under way: ALE: unlinked (no activity for Twa)"}),
                      self.events)
        self.call("release_deferred", time.monotonic())
        self.assertIs(self.r.claims.get("draws857"), c, "a pass while the key is under way releases nothing")
        go.set()
        self.twas_done(n)
        self.assertIn(f"TXDONE {n}", lines)
        self.assertIs(self.r.claims.get("draws857"), c, "released on the controller's next pass")
        self.call("release_deferred", time.monotonic())
        self.assertNotIn("draws857", self.r.claims)
        self.assertIsNone(self.r.target, "the park tune comes only now")
        self.assertEqual(self.released(), ["ALE: unlinked (no activity for Twa)"])
        self.assertIsNone(self.r.unit_halt, "draws-send ended clean: no halt")
        self.assertEqual([x["result"] for x in m.view()["last"]], ["released"], "one outcome for the end")

    def test_a_twa_end_before_its_twas_waits_for_that_frame_then_releases(self):
        """ale-link's order: UNLINKED first, then the TWAS's TX. The claim is kept for the frame ("ending"), the
        frame keys under it, and the claim is released when the frame is done; ale-link's second UNLINKED on the
        TWAS adds nothing."""
        import ale_ctl
        m, c, lines, go, sent = self.twa_rig()
        m.on_line("UNLINKED TESTCALL2 no activity for Twa")
        self.assertEqual(c["ale"], "ending")
        m.endings(time.monotonic())
        self.assertIs(self.r.claims.get("draws857"), c, "kept for its TWAS")
        n = self.twas_tx(m)
        end = time.time() + 5
        while not sent and time.time() < end:  # the key is ordered from a thread
            time.sleep(0.01)
        self.assertEqual(len(sent), 1, "the TWAS keyed under the kept claim")
        go.set()
        self.twas_done(n)
        self.assertNotIn("draws857", self.r.claims, "released when the TWAS is done")
        self.assertEqual(self.released(), ["ALE: unlinked (no activity for Twa)"])
        m.on_line("UNLINKED TESTCALL2 TWAS sent after Twa")
        self.assertEqual([x["result"] for x in m.view()["last"]], ["released"], "the TWAS's word adds no outcome")
        self.assertLess(ale_ctl.TWAS_WAIT_S, 30)

    def test_a_twa_end_with_no_twas_releases_the_claim_after_the_wait(self):
        import ale_ctl
        m, c, lines, go, sent = self.twa_rig()
        m.on_line("UNLINKED TESTCALL2 no activity for Twa")
        m.endings(time.monotonic() + ale_ctl.TWAS_WAIT_S + 1)
        self.assertNotIn("draws857", self.r.claims)
        self.assertEqual(sent, [], "nothing keyed")

    def test_a_long_twas_keeps_the_claim(self):
        m, c, lines, go, sent = self.twa_rig()
        self.twas_tx(m)
        m.on_line("UNLINKED TESTCALL2 no activity for Twa")
        self.call("release_deferred", time.monotonic() + 3600)
        self.assertIs(self.r.claims.get("draws857"), c)
        go.set()

    def test_a_twas_refused_still_releases_the_claim(self):
        m, c, lines, go, sent = self.twa_rig()
        m.on_line("UNLINKED TESTCALL2 no activity for Twa")
        self.r.unit_halt = "the burst may have gone out"  # every gate refuses the frame
        self.twas_tx(m)
        self.assertTrue(any(x.startswith("TXFAIL 9 ") for x in lines), lines)
        self.assertNotIn("draws857", self.r.claims, "refused: done, and the claim goes")

    def test_answer_termination_requires_its_own_called_link(self):
        self.grant()
        m, c, lines, go, sent = self.twa_rig()
        c.update(owner="ale", caller=False, kind="automatic")
        peer = c["to"]
        self.twas_tx(m, 6)
        self.assertFalse(sent)
        m.links[peer] = {"role": "called", "claim": "another"}
        self.twas_tx(m, 7)
        self.assertFalse(sent)
        m.links[peer].update(claim=c["claim"], role="caller")
        self.twas_tx(m, 8)
        self.assertFalse(sent)
        m.links[peer]["role"] = "called"
        self.assertIsNotNone(m.answer_refusal(c, "terminating", "OTHER"))
        m.on_ended("UNLINKED", peer, "no activity for Twa")
        self.assertEqual(c["ale"], "ending")
        go.set()
        n = self.twas_tx(m)
        end = time.time() + 5
        while not sent and time.time() < end:  # the key is ordered from a thread
            time.sleep(0.01)
        self.assertEqual(len(sent), 1)
        self.twas_done(n)
        self.assertFalse(self.r.claims)

    # ---- a link lives as long as 141B keeps it: no bound on its age (Alex, 2026-12-01) ----
    def life_rig(self, answer=False):
        """twa_rig on a clock of the test's own: the controller's link bounds (ale_ctl claims, liveness and endings;
        gale_rx release_held_past) run at each pass, every second, with ale-link answering every STATUS with the
        links it holds. answer: the called station's answer claim (owner ale), as on Gangleri, else Har's call."""
        m, c, lines, go, sent = self.twa_rig()
        if answer:
            c.update(owner="ale", caller=False, kind="automatic")
        t0 = c["since_mono"]
        clock = [t0]
        m.clock = lambda: clock[0]
        held = {"TESTCALL2": "caller"}
        m.links = {"TESTCALL2": {"role": "caller", "since": "", "rx": None, "tx": None, "claim": c["claim"]}}
        self.r.gk_socket = lambda: os.path.join(self.d, "no-gale-key.sock")  # gale-key not answering: not keyed

        def run(until, traffic_every=None, answering=True):
            """Passes from now to t0 + until; traffic (a burst heard on the link) every traffic_every s."""
            while clock[0] < t0 + until:
                clock[0] += 1.0
                mono = clock[0]
                if traffic_every and int(mono - t0) % traffic_every == 0:
                    m.heard(SVC_A)
                m.claims(mono)
                m.endings(mono)
                n = len(lines)
                m.liveness(mono)
                self.call("release_held_past", mono)
                if answering and "STATUS" in lines[n:]:
                    m.heard_mono = mono
                    m.on_line("STATUS IDLE links=" + (",".join(f"{p}({r})" for p, r in held.items()) or "-"))
        return m, c, lines, go, sent, run, held

    def assert_up(self, m, c, lines, at):
        self.assertIs(self.r.claims.get("draws857"), c, f"the link's claim is held at {at} s")
        self.assertEqual(c["ale"], "linked", at)
        self.assertFalse([x for x in lines if x.startswith("RELEASE ")], f"nothing asked ale-link to end it by {at} s")
        self.assertNotIn("claim-released", [ev for ev, _ in self.events])

    def test_a_link_with_traffic_every_20_s_outlives_110_s_and_300_s_then_r_ends_it(self):
        """Har's call (the radio head's path): the claim's hold_s (claim-max-s, 120 s) does not end the link; traffic
        every 20 s keeps it, past the old bound (110 s) and past 300 s; then the operator's r ends it with its TWAS."""
        import ale_ctl
        self.assertFalse(hasattr(ale_ctl, "RELEASE_MARGIN_S"), "no release starts before hold_s: a link has no age bound")
        m, c, lines, go, sent, run, held = self.life_rig()
        run(115, traffic_every=20)
        self.assert_up(m, c, lines, 115)
        run(305, traffic_every=20)
        self.assert_up(m, c, lines, 305)
        self.assertGreater(lines.count("ACTIVITY TESTCALL2"), 14, "the traffic told ale-link (Twa starts over)")
        self.assertGreater(lines.count("STATUS"), 50, "ale-link asked for its state all along")
        # r: the release, its TWAS keyed under the claim, and the claim ends at UNLINKED
        self.assertFalse(m.release(c, "released"))
        self.assertEqual([x for x in lines if x.startswith("RELEASE ")], ["RELEASE TESTCALL2"])
        n = self.twas_tx(m)
        go.set()
        self.twas_done(n)
        m.on_line("UNLINKED TESTCALL2 released")
        self.call("release_deferred", time.monotonic())
        self.assertNotIn("draws857", self.r.claims)
        self.assertEqual(self.released(), ["ALE: unlinked (released)"])

    def test_the_answer_claim_outlives_its_hold_s_and_ends_on_the_peer_s_twas(self):
        """Gangleri's answer claim (owner ale): no hold_s ends it while the link holds; the caller's TWAS does."""
        m, c, lines, go, sent, run, held = self.life_rig(answer=True)
        held["TESTCALL2"] = "called"
        run(310, traffic_every=20)
        self.assert_up(m, c, lines, 310)
        m.on_line("UNLINKED TESTCALL2 terminated by peer (TWAS)")
        self.assertNotIn("draws857", self.r.claims)
        self.assertEqual(self.released(), ["ALE: unlinked (terminated by peer (TWAS))"])

    def test_an_idle_link_ends_on_twa_not_before(self):
        """No traffic: ale-link ends the link on Twa (30 s) and keys its courtesy TWAS; the controller ends nothing
        before that, and the claim goes when the TWAS is done."""
        m, c, lines, go, sent, run, held = self.life_rig()
        run(29)
        self.assert_up(m, c, lines, 29)
        held.clear()
        m.on_line("UNLINKED TESTCALL2 no activity for Twa")
        self.assertEqual(c["ale"], "ending")
        n = self.twas_tx(m)
        go.set()
        self.twas_done(n)
        self.assertNotIn("draws857", self.r.claims)
        self.assertEqual(self.released(), ["ALE: unlinked (no activity for Twa)"])

    def test_a_hung_ale_link_releases_the_link_within_the_safety_bound(self):
        """ale-link still running and stopped answering: no line from it for SILENT_MAX_S (3 Twa) while a claim
        holds a link stops it, and the claim is released (failed), at most a pass after the bound."""
        import ale_ctl
        m, c, lines, go, sent, run, held = self.life_rig()
        stopped = []
        m.proc.stop = lambda: stopped.append(True)
        run(60, traffic_every=20)
        self.assert_up(m, c, lines, 60)
        # the last reply came at the last STATUS (every 5 s), so at most 5 s before 60 s
        run(60 + ale_ctl.SILENT_MAX_S - 6, traffic_every=20, answering=False)
        self.assertIs(self.r.claims.get("draws857"), c, "inside the bound: held")
        run(60 + ale_ctl.SILENT_MAX_S + 2, traffic_every=20, answering=False)
        self.assertNotIn("draws857", self.r.claims, "past the bound: released")
        self.assertEqual(stopped, [True], "ale-link stopped, to be started again")
        self.assertEqual(self.released(), ["ALE: ale-link stopped"])
        self.assertIn("no state report", m.view()["last"][0]["why"])
        self.assertEqual(ale_ctl.SILENT_MAX_S, 3 * ale_ctl.TWA_S)

    def test_a_link_ale_link_no_longer_holds_is_ended(self):
        """ale-link answers STATUS and lists no link to the peer (its end lost): ended at the second such reply."""
        m, c, lines, go, sent, run, held = self.life_rig()
        run(40, traffic_every=20)
        held.clear()
        run(45)
        self.assertIs(self.r.claims.get("draws857"), c, "one reply is not enough")
        run(50)
        self.assertNotIn("draws857", self.r.claims)
        self.assertEqual(m.view()["last"][0]["result"], "failed")

    def test_a_claim_with_no_link_is_still_released_at_hold_s(self):
        """Only a link's claim is free of hold_s: a claim still being set up, or holding no link, ends at it."""
        self.assertEqual(gale_rx.CLAIM_MAX_CAP_S, 120)
        m, c, lines, go, sent, run, held = self.life_rig()
        c.update(ale="tuner", caller=False)  # a link not yet asked of ale-link (claims() leaves it be)
        run(c["hold_s"] - 1)
        self.assertIs(self.r.claims.get("draws857"), c)
        run(c["hold_s"] + 2)
        self.assertNotIn("draws857", self.r.claims)
        self.assertEqual(self.released(), ["held past hold_s"])

    def test_on_a_radio_head_messages_wait_their_turn_on_the_link_and_go_on_their_own_when_it_ends(self):
        """Har's path (the 857Draws unit): the same queue as gale-key's. Two messages waiting on the linked claim ride
        one at a time, in order; one still waiting when the link ends goes back to a claim of its own, logged."""
        m, c, lines, go, sent = self.twa_rig()
        self.r.conf["send-wait-s"] = "60"
        mono = time.monotonic()
        mk = lambda sid: {"send": sid, "cid": None, "req": {"sha256": "0" * 64, "priority": 0}, "wav": sid,
                          "c": {"kind": "operator", "service": SVC_A, "channel": "03DALE"}, "state": "link-wait",
                          "claim": None, "link": c["claim"], "ttd": None, "deadline": mono + 60}
        self.r.sends = {"K-1": mk("K-1"), "K-2": mk("K-2")}
        own = []
        self.r.channel_of = lambda svc, label: ({"label": label}, None)
        self.r.pick_radio = lambda row, receive=False: ("draws857", None)
        self.r.send_claim = lambda s, radio: (own.append(s["send"]), s.update(state="waiting", claim="C-own"))
        self.call("poll_link_waits", mono)
        self.assertEqual((c["send"], self.r.sends["K-1"]["state"], self.r.sends["K-2"]["state"]),
                         ("K-1", "waiting", "link-wait"), "the first rides; the second waits its turn")
        self.call("poll_link_waits", mono)
        self.assertEqual(self.r.sends["K-2"]["state"], "link-wait", "not while the first rides")
        c["send"] = None  # the first is over (after_send)
        self.call("poll_link_waits", mono)
        self.assertEqual((c["send"], self.r.sends["K-2"]["state"], self.r.sends["K-2"]["claim"]), ("K-2", "waiting", c["claim"]))
        # A third waits; the link ends before its turn: a claim of its own, never as if it had ridden.
        self.r.last = []
        self.r.remove_spool = lambda wav: None
        self.r.sends["K-3"] = mk("K-3")
        m.on_line("UNLINKED TESTCALL2 terminated by peer (TWAS)")
        self.call("poll_link_waits", mono)
        self.assertEqual(self.r.last[0]["result"], "refused")
        self.assertEqual((own, self.r.sends["K-3"]["claim"]), (["K-3"], "C-own"))
        # A message built before one taken earlier waits for it: each burst is built on a thread of its own.
        self.r.claims[c["radio"]] = c  # next link, after the previous claim was released
        self.r.sends = {"K-4": dict(mk("K-4"), state="building"), "K-5": mk("K-5")}
        c.update(ale="linked", send=None)
        self.call("poll_link_waits", mono)
        self.assertEqual((c["send"], self.r.sends["K-5"]["state"]), (None, "link-wait"), "not ahead of one still built")
        self.r.sends["K-4"].update(state="link-wait")
        self.call("poll_link_waits", mono)
        self.assertEqual((c["send"], self.r.sends["K-5"]["state"]), ("K-4", "link-wait"), "the one taken first rides first")
        self.assertIn(("send-link-ended", {"kind": "operator", "channel": "03DALE",
                                           "why": "the ALE link it waited for ended before its turn: it goes as a "
                                                  "send of its own, not on the link"}), self.events)

    def test_ale_link_control_on_a_radio_head(self):
        import ale_ctl
        m = ale_ctl.Manager(self.r)
        self.r.radios["draws857"]["transmit"] = True
        self.assertEqual(m.radio(), ("draws857", None))
        self.assertEqual(m.outbox(), os.path.join(self.r.pdir, "unit-tx"))
        # unit-spool (issue #98): on Har the map's key line puts the radio head's bursts in the RAM outbox
        ram = os.path.join(self.d, "ram-tx", "unit-tx")
        self.r.conf["unit-spool"] = ram
        self.assertEqual(m.outbox(), ram)
        self.assertEqual(os.stat(ram).st_mode & 0o777, 0o700)
        self.r.conf["unit-spool"] = ""
        # Har places the call while Gangleri scans (Alex, 2026-12-01): the operator's call is not refused for the
        # radio head; automatic calls and malformed destinations are refused.
        self.r.tables[SVC_A]["radio"] = {"waveforms": ["ale"]}
        self.r.tables[SVC_A]["keying"]["identity_file"] = None
        self.r.host = {"station-dir": self.d}
        why = m.claim_refusal(SVC_A, "operator", "TESTCALL1")
        self.assertNotIn("857Draws", why)
        self.assertIn("names no identity file", why, "refused for the table here, not for the radio head")
        self.assertIn("only the operator places a call", m.claim_refusal(SVC_A, "automatic", "TESTCALL1"))
        self.r.tables[SVC_A]["keying"].update(identity_file="identity", call_pattern=self.OWN)
        os.makedirs(self.r.local_dir(), exist_ok=True)
        with open(os.path.join(self.r.local_dir(), "identity"), "w") as identity:
            identity.write(self.OWN)
        for to in ("TESTCALL1", *self.COLLECTIVES):
            self.assertIsNone(m.claim_refusal(SVC_A, "operator", to), to)
            self.assertIn("only the operator places a call", m.claim_refusal(SVC_A, "automatic", to), to)
        for to in self.INVALID_TARGETS:
            self.assertIn("individual ALE address", m.claim_refusal(SVC_A, "operator", to), to)
        self.r.conf["draws-ssh-hold"] = "no"
        self.assertEqual(m.radio(), (None, gale_rx.UNIT_ALE_UNHELD))


class StatusRadioMode(unittest.TestCase):
    """radioMode in a radios[] row of status, without a radio: the row before the first tune, and
    the mode note_at keeps (docs/station-controller.md, status)."""

    def runner(self):
        r = object.__new__(gale_rx.Runner)
        r.lock, r.grants = threading.Lock(), {}
        r.radios = {"ft897d": {"transmit": True, "driver": "gale-rx"},
                    "rsp2": {"transmit": False, "driver": "ale-scan"}}
        r.claims, r.others, r.line, r.sends, r.tables, r.last = {}, {}, [], {}, {}, []
        r.alc = types.SimpleNamespace(status=lambda: {})
        r.cat, r.tuned = None, None
        r.at, r.target, r.sched_deferred, r.sis, r.sis_why, r.radios_why, r.scan = None, None, None, None, "", "", None
        r.clock = types.SimpleNamespace(now=lambda: 0.0)
        r.new_heard()  # what each start runs (Runner.__init__): status.heard since 20493ce
        r.cue, r.cue_last = None, []
        r.ale = None  # no ALE link control: what Runner.__init__ sets when tools/ale_ctl.py is not there
        return r

    def test_null_before_the_first_tune_and_for_a_non_cat_row(self):
        rows = {x["radio"]: x for x in self.runner().req_status()["radios"]}
        self.assertEqual((rows["ft897d"]["radioChannel"], rows["ft897d"]["radioMode"]), (None, None))
        self.assertIsNone(rows["rsp2"]["radioMode"])

    def test_the_row_carries_the_mode_note_at_was_given(self):
        r = self.runner()
        r.note_at({"kind": "net", "designator": "N1", "service": "S"}, "DIG")
        row = r.req_status()["radios"][0]
        self.assertEqual((row["radioChannel"], row["radioMode"]), ("N1", "DIG"))
        r.cat_drop()
        self.assertIsNone(r.req_status()["radios"][0]["radioMode"], "cleared with the channel")


class RxStatusRequest(unittest.TestCase):
    """{"cmd":"rx_status"} on the control socket (docs/ldg-tuner.md, "The RF path protocol"): one fresh E7
    read in the loop, the S-meter and squelch_open and the read's UTC; never a dial, never a key, a tune or
    a drop."""

    def runner(self, byte=0x05, fail=None, offers=True):
        r = StatusRadioMode.runner(self)
        r.unit = lambda: False
        r.cat_stopped = False
        r.cat_radio = lambda: "ft897d"
        r.clock = types.SimpleNamespace(now=lambda: t("2026-12-03T12:00:00Z"))
        self.reads, self.writes = [], []

        def read_rx_status():
            self.reads.append(1)
            if fail:
                raise fail
            return byte
        r.cat = types.SimpleNamespace(offers_rx_status=offers, read_rx_status=read_rx_status,
                                      read=lambda: self.fail("rx_status reads no dial"),
                                      set_freq=lambda *a: self.writes.append(a), close=lambda: self.writes.append("close"))
        r.tune = lambda *a, **k: self.fail("rx_status tunes nothing")
        r.cat_drop = lambda: self.fail("rx_status drops nothing")
        return r

    def test_answers_the_s_meter_and_squelch(self):
        r = self.runner(0x05)
        rep = r.control_answer({"cmd": "rx_status"})
        self.assertEqual(rep, {"ok": True, "radio": "ft897d", "smeter": 5, "squelch_open": True,
                               "at": "2026-12-03T12:00:00.000Z"})
        self.assertEqual(len(self.reads), 1, "one fresh E7 read per request")
        rep = r.control_answer({"cmd": "rx_status"})
        self.assertEqual(len(self.reads), 2)
        self.assertEqual(self.runner(0x8B).req_rx_status({}), dict(rep, smeter=11, squelch_open=False))
        self.assertEqual(self.writes, [])
        self.assertNotIn("dial_hz", rep)
        self.assertNotIn("channel", rep)

    def test_refused_when_cat_cannot_be_read(self):
        cases = (("closed", dict(), "CAT is not open"),
                 ("desync", dict(), "stopped after CAT-DESYNC"),
                 ("no driver read", dict(offers=False), "offers no S-meter read"),
                 ("fails", dict(fail=gale_rx.CatError("no answer to Read RX Status")), "CAT read failed"),
                 ("unit", dict(), "857Draws"))
        for name, kw, why in cases:
            with self.subTest(name):
                r = self.runner(**kw)
                if name == "closed":
                    r.cat = None
                elif name == "desync":
                    r.cat_stopped = True
                elif name == "unit":
                    r.unit = lambda: True
                rep = r.control_answer({"cmd": "rx_status"})
                self.assertFalse(rep["ok"])
                self.assertIn(why, rep["reason"])
                self.assertEqual(self.writes, [], "nothing is dropped, closed or written")


class ArqTxModeStartup(Base):
    def test_invalid_mode_is_refused_at_start(self):
        self.conf(**{"s5066-tx-mode": "4800S"})
        p = self.run_tool("run")
        self.assertEqual(p.returncode, gale_rx.EXIT_REFUSED, p.stderr)
        self.assertIn("s5066-tx-mode: mode must be empty or one of", p.stderr)
        for mode in gale_rx.arq_ctl.appa_tx.MODES:
            self.assertIn(mode, p.stderr)


class AlcFeedback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cat = unittest.mock.Mock(offers_tx_meter=True)
        self.r = types.SimpleNamespace(cat=self.cat, cat_stopped=False, conf={"terminal": "a"},
                                       pdir=tmp.name, log=unittest.mock.Mock(), host={})
        self.loop = gale_rx.AlcFeedback(self.r)

    def send(self, middle, family="110a", before=False, after=False, channel="N1"):
        # Four seconds of payload followed by an ID. Ignore both loud edges and the ID.
        rows = [{"ptt_tx": before, "hi_swr": True}]
        rows += [a if isinstance(a, Exception) else {"ptt_tx": a is not None, "alc": a}
                 for a in [15, *middle, 15, 15, 15]]
        rows.append({"ptt_tx": after})
        self.cat.read_tx_meter.side_effect = rows
        order = {"channel": channel}
        self.loop.begin(1, family, order)
        for i in range(1, 10):
            with unittest.mock.patch.object(time, "time", return_value=100 + i / 2):
                self.loop.poll(self.loop.start + i / 2)
        self.loop.finish(1, dict(exit=0, keyed=True, played_end=108, seconds=8, payload_s=4))
        return order["gain_db"]

    def test_dig_gain_step_is_radio_wide_but_trim_is_per_channel(self):
        rw = unittest.mock.Mock()
        rw.read.side_effect = [{0x7C: (42, n)} for n in (15, 15, 14, 14, 13)]
        self.loop.dig_start(rw)
        self.loop.gains["110a"].update(N1=-10, N2=gale_rx.ALC_FLOOR_DB)
        self.send([8] * 5)  # first reach the floor
        self.send([gale_rx.ALC_NEAR_ZERO] * 5)
        rw.write.assert_not_called()
        self.send([8] * 5, channel="N2")
        self.assertEqual(self.loop.gains["110a"], {"N1": -12, "N2": -6})
        self.r.log.assert_any_call("alc-dig-gain", channel="N2", old=15, new=14)
        self.send([8] * 5)
        self.assertEqual(rw.write.call_args_list, [unittest.mock.call(0x7C, 42, 14),
                                                  unittest.mock.call(0x7C, 42, 13)])
        self.r.log.assert_any_call("alc-dig-gain", channel="N1", old=14, new=13)

    def test_dig_gain_refuses_changed_cat_and_failed_startup(self):
        rw = unittest.mock.Mock()
        rw.read.return_value = {0x7C: (42, 15)}
        self.loop.dig_start(rw)
        self.r.cat = self.cat = unittest.mock.Mock(offers_tx_meter=True)
        self.loop.gains["110a"]["N1"] = gale_rx.ALC_FLOOR_DB
        self.send([8] * 5)
        rw.read.assert_called_once_with([0x7C])
        self.r.log.assert_any_call("alc-dig-gain", channel="N1", why="no startup reading for this CAT")
        rw.read.return_value = {0x7C: (42, 101)}
        self.loop.dig_start(rw)
        self.r.log.assert_any_call("alc-dig-gain", why="ReadFailed")
        self.send([8] * 5)
        rw.write.assert_not_called()
        self.assertEqual(self.loop.gain("110a", "N1"), gale_rx.ALC_FLOOR_DB)

    def test_channels_learn_independently_and_seed_nearest_after_restart(self):
        self.r.chans = {name: [{"dial_hz": hz}] for name, hz in
                        (("N1", 3000000), ("N2", 21000000), ("N3", 3200000))}
        self.send([8] * 5)
        self.assertEqual(self.send([7] * 5, channel="N2"), -2)
        self.assertEqual(self.send([0] * 5), -2)
        self.send([0] * 5, channel="N2")
        self.send([0] * 5)
        self.assertEqual(self.loop.status()["110a"], {"N1": {"gain_db": -2, "last_alc": 0},
                                                    "N2": {"gain_db": -4, "last_alc": 0}})
        self.loop = gale_rx.AlcFeedback(self.r)
        self.assertEqual(self.send([1] * 5, channel="N3"), -2)
        self.assertEqual(self.send([1] * 5, "110d", channel="N3"), 0)

    def test_old_family_gain_survives_channel_updates(self):
        pathlib.Path(self.loop.path).write_text(json.dumps({"110a": -5}))
        self.loop = gale_rx.AlcFeedback(self.r)
        self.assertEqual(self.send([8] * 5), -5)
        self.loop = gale_rx.AlcFeedback(self.r)
        self.assertEqual(self.send([1] * 5, channel="N2"), -5)
        self.assertEqual(self.send([1] * 5), -7)

    def test_unit_thread_samples_without_delaying_send_completion(self):
        sampled, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.r.alc, self.r.lock, self.r.done = self.loop, threading.Lock(), []
        self.r.unit_frame_end = lambda frame: None  # no radio head frame here

        def slow_sample():
            sampled.set()
            release.wait(3)
            return {"ptt_tx": True, "alc": 8, "sample_at": 102}

        rows = iter([lambda: {"ptt_tx": False, "sample_at": 99}, slow_sample, lambda: {"ptt_tx": False}])
        self.cat.read_tx_meter.side_effect = lambda: next(rows)()
        tx = dict(ptt_on=gale_rx.utc_ms_text(100), play_start=gale_rx.utc_ms_text(100), audio_s=4)
        out = gale_rx.radio_head.Outcome(True, 0, "", tx=tx)

        def send(*args, **kwargs):
            self.assertTrue(sampled.wait(2))
            return out

        self.cat.send.side_effect = send
        with unittest.mock.patch.object(gale_rx, "ALC_POLL_S", 0.01):
            gale_rx.Runner.unit_thread(self.r, 1, self.cat, "payload.wav", False, "600S", "N1")
            self.assertEqual(self.r.done, [("unit", 1, True, out, None)])
            self.assertTrue(self.loop.worker.is_alive())
            release.set()
            self.loop.worker.join(2)
        self.assertEqual(self.loop.gains["110a"]["N1"], -2)
        wav = os.path.join(self.r.pdir, "burst.wav")
        self.r.unit = lambda: True
        self.r.conf["gale-tx"] = "fake"
        with unittest.mock.patch.object(subprocess, "run", return_value=types.SimpleNamespace(returncode=0)) as run:
            pathlib.Path(wav).touch()
            gale_rx.Runner.build(self.r, 2, b"test", wav, "600S", "N1")
        self.assertEqual(run.call_args.args[0][-2:], ["--level-dbfs", "-8"])

    def test_steps_persist_by_station_and_family(self):
        self.assertEqual(self.send([0, 8, 9, 7, 0]), 0)
        self.assertEqual(self.loop.status()["110a"]["N1"], {"gain_db": -2, "last_alc": 7})
        self.assertEqual(self.send([1] * 5, "110d"), 0)
        self.loop = gale_rx.AlcFeedback(self.r)
        self.assertEqual(self.send([1] * 5), -2)
        self.r.conf["terminal"] = "b"
        self.assertEqual(gale_rx.AlcFeedback(self.r).gain("110a", "N1"), 0)
        for _ in range(8):
            self.send([8] * 5)
        self.assertEqual(self.loop.status()["110a"]["N1"]["gain_db"], gale_rx.ALC_FLOOR_DB)

    def test_zero_runs_only_and_never_above_unity(self):
        self.send([8] * 5)
        for _ in range(2):
            self.send([0] * 5)
        self.send([0, 0, 0, 0, 1])
        for gain in (-2, -1, 0):
            for _ in range(gale_rx.ALC_ZERO_RUN):
                self.assertEqual(self.send([0] * 5), gain)
        self.assertEqual(self.loop.status()["110a"]["N1"]["gain_db"], 0)

    def test_late_ptt_is_not_proof(self):
        self.cat.read_tx_meter.side_effect = [{"ptt_tx": False}, {"ptt_tx": True, "alc": 9}]
        self.loop.begin(1, "110a", {"channel": "N1"})
        self.loop.poll(self.loop.start + gale_rx.ALC_PROOF_S + 0.5)
        self.assertEqual(self.loop.why, "PTT not proven")
        self.assertEqual(self.loop.samples, [])

    def test_hi_swr_cuts_only_while_transmitting(self):
        self.cat.read_tx_meter.side_effect = [{"ptt_tx": ptt, "hi_swr": True} for ptt in (False, False, True)]
        self.r.host["unkey-socket"] = "fake-unkey"
        with unittest.mock.patch.object(socket, "socket") as sock:
            self.loop.begin(1, "110a", {"channel": "N1"})
            self.loop.poll(self.loop.start + 0.5)
            sock.assert_not_called()
            self.loop.poll(self.loop.start + 1)
            sock.return_value.__enter__.return_value.connect.assert_called_once_with("fake-unkey")

    def test_requires_ptt_and_working_meter(self):
        self.send([8] * 5)
        self.send([8] * 5, before=True)
        self.assertEqual(self.r.log.call_args.kwargs["why"], "PTT high before key")
        self.send([8] * 5, after=True)
        self.send([None] * 5)
        self.send([8, 8, 8, gale_rx.CatError("short"), 8])
        self.assertIn("failed", self.r.log.call_args.kwargs["why"])
        self.cat.offers_tx_meter = False
        self.cat.read_tx_meter.reset_mock()
        self.send([8] * 5)
        self.cat.read_tx_meter.assert_not_called()
        self.assertEqual(self.loop.status()["110a"]["N1"], {"gain_db": -2, "last_alc": None})
        self.assertEqual(self.r.log.call_args.kwargs["why"], "no TX meter")


class ArqRadio(unittest.TestCase):
    """The 5066 node's transmissions on the radio (tools/arq_ctl.py RadioAir), the controller's side: each one ordered
    as an ALE frame is, under the link's claim, through the frame checks; its end back to the air; and the D_PDUs
    live-110a hears go to the node, never to the core."""

    def runner(self, unit=False):
        r = object.__new__(gale_rx.Runner)
        r.conf, r.events, r.done = {"draws-dry-run": "no"}, [], []
        r.pdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, r.pdir)
        r.cat, r.cat_stopped = None, False
        r.alc = gale_rx.AlcFeedback(r)
        r.lock = threading.Lock()
        r.log = lambda ev, **kw: r.events.append((ev, kw))
        r.asked = []
        r.ask_thread = lambda tag, n, order, t: r.asked.append((tag, n, order))
        r.unit = lambda: unit
        r.order_timeout = lambda: 1

        class Ale:
            refusal = None
            proc = types.SimpleNamespace(address="TEST1")
            keyed = []

            def frame_refusal(self, c, path):
                return self.refusal

            def key(self, c, on, audio_start=None):
                self.keyed.append(on)

        r.ale = Ale()
        r.claims = {}
        r.emcon_refusal = lambda short=False, limit=None: None  # EMCON off; EmconEndsArq asks a core's status
        return r

    def test_build_wakes_controller(self):
        r = self.runner(unit=True)
        reader, r.build_wake = socket.socketpair()
        with reader, r.build_wake:
            r.arq_built(7, "burst", None, 0.04)
            self.assertEqual(select.select([reader], [], [], 0)[0], [reader])
            self.assertEqual(r.done, [("arq-built", 7, True, ("burst", 0.04), None)])

    def test_arq_refusal_in_journal(self):
        import contextlib
        import io

        r = self.runner(unit=True)
        table = {"service": "private-service"}
        why = "tuner unavailable for " + table["service"]
        journal = io.StringIO()
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stderr(journal):
            r.log = gale_rx.Log(os.path.join(root, "events"))
            m = gale_rx.arq_ctl.Manager(r)
            m.radio_done({"frames": []}, None, False, why)
        self.assertIn("arq-refused why_code=tuner", journal.getvalue())
        self.assertNotIn(table["service"], journal.getvalue())

    def test_whole_burst_ack_allowance(self):
        m = gale_rx.arq_ctl.Manager(self.runner())
        for mode, kind, extra in (("75L", "DATA-ONLY", 31000), ("75S", "DATA-ACK", 31000),
                                  ("75L", "FULL RESET CMD", 0), ("150L", "DATA-ONLY", 0)):
            entry = {"mode": mode, "mono": 2, "done_mono": 33, "frames": [{"type": kind}]}
            m.key_over(entry)
            self.assertEqual(entry.get("ack_extra_ms", 0), extra)
            m.on_air("C", b"")
            self.assertEqual(m.turnarounds[-1]["ack_extra_ms"], extra)

    def test_fixed_mode_request_and_readback(self):
        r = self.runner()
        r.scan = None
        r.conf["s5066-tx-mode"] = "1200S"
        r.arq = gale_rx.arq_ctl.Manager(r)

        def set_mode(mode):
            return r.control_answer({"cmd": "arq_tx_mode", "mode": mode})

        self.assertEqual(set_mode("600L"), {"ok": True, "tx_mode": {"setting": "600L", "from": "request"}})
        for mode in ("4800S", [], None):
            reply = set_mode(mode)
            self.assertFalse(reply["ok"])
            for allowed in gale_rx.arq_ctl.appa_tx.MODES:
                self.assertIn(allowed, reply["reason"])
            self.assertEqual(r.arq.tx_mode_view(), {"setting": "600L", "from": "request"})
        self.assertEqual(set_mode(""), {"ok": True, "tx_mode": {"setting": "1200S", "from": "conf"}})
        set_mode("300L")
        r.arq = gale_rx.arq_ctl.Manager(r)
        self.assertEqual(r.arq.tx_mode_view(), {"setting": "1200S", "from": "conf"})

    def test_ordered_under_the_link_claim_local_or_the_ale_grant(self):
        r = self.runner()
        c = {"claim": "C1", "service": SVC_A, "ale_channel": "N1", "kind": "operator"}
        self.assertIsNone(r.arq_order(1, c, "/o/arq-1-1.wav", "ab" * 32, 1.6, "local", None, "TEST2"))
        time.sleep(0.05)
        tag, n, o = r.asked[-1]
        self.assertEqual((tag, n), ("arq", 1))
        self.assertEqual(o["gain_db"], 0)
        self.assertEqual({k: o.get(k) for k in ("cmd", "kind", "wav", "service", "channel", "control", "final", "claim")},
                         {"cmd": "key", "kind": "air", "wav": "/o/arq-1-1.wav", "service": SVC_A, "channel": "N1",
                          "control": "local", "final": False, "claim": "C1"})
        self.assertNotIn("standing", o)
        self.assertNotIn("ale_answer", o)
        self.assertIsNone(r.arq_order(2, c, "/o/arq-1-2.wav", "ab" * 32, 1.6, "automatic", "ale", "TEST2"))
        time.sleep(0.05)
        o = r.asked[-1][2]
        self.assertEqual((o["standing"], o["ale_answer"]), ("ale", {"to": "TEST1", "peer": "TEST2"}))
        self.assertEqual(r.ale.keyed, [True, True], "the claim keyed: own-transmission and the busy check see it")
        r.ale.refusal = "the radio is keyed under the claim"
        self.assertEqual(r.arq_order(3, c, "/o/arq-1-3.wav", "ab" * 32, 1.6, "local", None, "TEST2"),
                         "the radio is keyed under the claim")
        self.assertEqual(len(r.asked), 2, "refused: nothing ordered")
        r.ale.proc = None
        self.assertIn("no ale-link runs", r.arq_order(4, c, "/o/a.wav", "ab" * 32, 1.6, "local", None, "TEST2"))

    def test_the_key_s_end_goes_to_the_air(self):
        r = self.runner()
        got = []
        air = types.SimpleNamespace(kind="radio", busy={"n": 7, "claim": "C1"},
                                    done=lambda n, keyed, why, key_at=None, lead=None:
                                    got.append((n, keyed, why, key_at, lead)))
        r.arq = types.SimpleNamespace(air=air)
        c = {"claim": "C1"}
        r.claim_by_id = lambda cid: c if cid == "C1" else None
        r.arq_key_done("arq", 7, True, {"exit": 0, "keyed": True, "played_end": 100.0, "seconds": 1.5}, None)
        r.arq_key_done("arq", 7, True, {"exit": 2, "keyed": False, "reason": "busy: keyed"}, None)
        self.assertEqual(got, [(7, True, "", 98.5, None), (7, False, "not keyed: busy: keyed", None, None)],
                         "a key carries its start (issue #95): gale-key's played_end less what it played")
        self.assertEqual(r.ale.keyed, [False, False])
        # gale-key's ptt_on and lead: the key's PTT lead goes to the air with its end (status.arq.tx), the audio's
        # start its player's start plus the player's start-up (docs/test-procedure.md, "The PTT lead")
        r.arq_key_done("arq", 7, True, {"exit": 0, "keyed": True, "played_end": 100.0, "seconds": 1.5,
                                        "ptt_on": 98.4475, "lead_set_ms": 50, "start_up_s": 0.0023}, None)
        lead = got[-1][4]
        self.assertEqual((lead["lead_ms"], lead["lead_set_ms"], lead["start_up_ms"], lead["stamp"], lead["what"]),
                         (54.8, 50, 2.3, "ptt_up", "arq"))

    def test_a_key_s_ptt_lead_from_gale_key_or_the_pi(self):
        """ale_ctl.key_lead: gale-key's ptt_on to its player's start plus start-up; the Pi's ptt_on to its play_start,
        stamped once PTT is up when the tx line carries ptt_order, else before it was asked (choice 6, 2026-12-02)."""
        import ale_ctl
        pi = {"ptt_order": "2026-12-02T04:13:16.441Z", "ptt_on": "2026-12-02T04:13:16.454Z",
              "play_start": "2026-12-02T04:13:16.555Z", "lead_set_ms": 100}
        lead = ale_ctl.key_lead(None, pi, "arq")
        self.assertEqual((lead["lead_ms"], lead["lead_set_ms"], lead["stamp"], lead["at"]),
                         (101.0, 100, "ptt_up", "2026-12-02T04:13:16.454Z"))
        old = dict(pi, ptt_order=None, lead_set_ms=None, play_start="2026-12-02T04:13:16.567Z")
        self.assertEqual((ale_ctl.key_lead(None, old)["lead_ms"], ale_ctl.key_lead(None, old)["stamp"]),
                         (113.0, "before_ptt"))
        gk = {"ptt_on": 1000.0, "played_end": 1003.0, "seconds": 2.95, "lead_set_ms": 50}
        self.assertEqual(ale_ctl.key_lead(gk)["lead_ms"], 50.0)
        self.assertIsNone(ale_ctl.key_lead(gk)["start_up_ms"])
        self.assertEqual(ale_ctl.key_lead(dict(gk, start_up_s=9.0))["lead_ms"], 50.0, "a start-up out of range")
        self.assertIsNone(ale_ctl.key_lead({"played_end": 1003.0, "seconds": 2.95}), "no ptt_on: an older gale-key")
        self.assertIsNone(ale_ctl.key_lead(None, dict(pi, play_start=None)))

    def test_a_frame_withdrawn_at_the_link_s_end_names_no_claim_to_gale_key(self):
        """Issue #95, Gangleri: gale-key asks the controller just before PTT on, and keys only under the order's
        claim. While the ARQ frame it holds is withdrawn (its ALE link ended), the radio report names no claim."""
        r = self.runner()
        r.cat = types.SimpleNamespace(read=lambda: (7100000, "DIG"))
        r.cat_stopped = False
        r.cat_radio = lambda: "r1"
        r.claims = {"r1": {"claim": "C1"}}
        r.at = {"channel": "N1", "service": SVC_A}
        withdrawn = set()
        r.arq = types.SimpleNamespace(held_cancelled=lambda claim: claim in withdrawn)
        self.assertEqual(r.req_radio({})["claim"], "C1")
        withdrawn.add("C1")
        rep = r.req_radio({})
        self.assertTrue(rep["ok"])
        self.assertIsNone(rep["claim"], "gale-key's check before PTT on refuses the order: another claim")

    def test_a_radio_head_s_frame_keys_only_while_its_go_file_is_there(self):
        """Issue #95, Har: draws-send has the Pi ask go? just before PTT on and answers go only while the order's
        go file is there. The ALE link's end removes it (arq_cancel), and so does the key's end."""
        root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, root)
        r = self.runner(unit=True)
        r.unit_arq_gate = lambda c, order, seconds: None
        sends = []
        gate = threading.Event()

        def send(wav, timeout_s, dry=False, ale_answer=False, go=None, frame=None):
            sends.append((wav, go, os.path.exists(go or "")))
            gate.wait(5)
            return types.SimpleNamespace(keyed=False, code=4, why="no go", dry=False, tx=None, started=0.0, ended=0.0)
        r.cat = types.SimpleNamespace(send=send, hold_refusal=lambda: None, hold_check=lambda: None)
        c = {"claim": "C1", "service": SVC_A, "ale_channel": "N1", "kind": "operator"}
        wav = os.path.join(root, "arq-1-5.wav")
        self.assertIsNone(r.arq_order(5, c, wav, "ab" * 32, 1.6, "local", None, "TEST2"))
        for _ in range(100):
            if sends:
                break
            time.sleep(0.01)
        self.assertEqual(sends, [(wav, wav + ".go", True)], "the go file is there when draws-send starts")
        r.arq_cancel(5)
        self.assertFalse(os.path.exists(wav + ".go"), "the link's end removes it")
        self.assertIn("arq-frame-withdrawn", [e for e, _ in r.events])
        gate.set()
        # the key's end removes it too, and a frame not withdrawn keeps it until then
        self.assertIsNone(r.arq_order(6, c, wav, "ab" * 32, 1.6, "local", None, "TEST2"))
        self.assertTrue(os.path.exists(wav + ".go"))
        r.arq = types.SimpleNamespace(air=None)
        r.claim_by_id = lambda cid: c
        r.arq_key_done("arq-unit", 6, True, (types.SimpleNamespace(keyed=False, code=4, why="no go", dry=False,
                                                                   tx=None, started=0.0, ended=0.0, held=True), 0.0, "origin"), None)
        self.assertEqual([k["service"] for e, k in r.events if e == "unit-send"], ["origin"])
        self.assertFalse(os.path.exists(wav + ".go"))

    # ---- ALE frames before a held ARQ frame (choice 6 on Har, 2026-12-02) ----
    def ale_first_rig(self):
        """A radio head's controller with the real ALE link control (ale_ctl.Manager) over a linked call claim, an ARQ
        air that holds one frame, and a draws-send that asks go? when the test says, then answers as the Pi would."""
        import ale_ctl
        root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, root)
        r = self.runner(unit=True)
        r.cat_radio = lambda: "r1"
        r.unit_arq_gate = lambda c, order, seconds: None
        r.remove_spool = lambda path: None
        r.sha256_of = lambda path: "ab" * 32
        r.at = {"channel": "N1", "service": SVC_A}
        r.tables = {SVC_A: {}}
        r.channel_of = lambda svc, label: ({"label": label}, None)
        r.table_refusal = lambda table, row, ctl: None
        r.tuner_busy = lambda: False
        ale_orders = []
        r.unit_ale_order = lambda n, c, order: ale_orders.append((n, order["claim"]))
        c = {"claim": "C1", "radio": "r1", "service": SVC_A, "ale_channel": "N1", "kind": "operator", "granted": True,
             "owner": "core", "to": "TEST2", "ale": "linked", "keyed": False}
        r.claims = {"r1": c}
        r.claim_by_id = lambda cid: c if cid == c["claim"] and r.claims.get("r1") is c else None
        m = ale_ctl.Manager(r)
        lines = []
        m.proc = types.SimpleNamespace(service=SVC_A, address="TEST1", send=lines.append, connected=lambda: True)
        m.radio = lambda: ("r1", None)
        m.outbox = lambda: root
        r.ale = m
        air_done = []

        class Air:
            kind = "radio"
            busy = None

            def withdraw(self, n, claim):
                b = self.busy
                if b is None or b["n"] != n or b["claim"] != claim:
                    return False
                b["cancel"] = "withdrawn"
                r.arq_cancel(n)
                return True

            def done(self, n, keyed, why, key_at=None, lead=None):
                air_done.append((n, keyed))
                self.busy = None
        r.arq = types.SimpleNamespace(air=Air())
        asked, answered, end = threading.Event(), threading.Event(), threading.Event()
        said = {}

        def send(wav, timeout_s, dry=False, ale_answer=False, go=None, frame=None):
            asked.wait(5)  # draws-txwav's go? just before PTT on: draws-send answers from the go file
            said["go"] = bool(go) and os.path.exists(go)
            answered.set()
            end.wait(5)
            return types.SimpleNamespace(keyed=said["go"], code=0 if said["go"] else 4, why="" if said["go"] else
                                         "no go before PTT on (draws-send exit 4): nothing was keyed",
                                         dry=False, tx=None, started=0.0, ended=0.0)
        r.cat = types.SimpleNamespace(send=send, hold_refusal=lambda: None, hold_check=lambda: None)

        def order_arq(n):
            r.arq.air.busy = {"n": n, "claim": "C1"}
            self.assertIsNone(r.arq_order(n, c, os.path.join(root, f"arq-1-{n}.wav"), "ab" * 32, 1.6, "local", None,
                                          "TEST2"))

        def arq_answer():
            end.set()
            stop = time.monotonic() + 5
            while not r.done and time.monotonic() < stop:
                time.sleep(0.01)
            tag, n, sent, rep, why = r.done.pop(0)
            r.arq_key_done(tag, n, sent, rep, why)
        return types.SimpleNamespace(r=r, m=m, c=c, root=root, lines=lines, ale_orders=ale_orders, air_done=air_done,
                                     asked=asked, answered=answered, order_arq=order_arq, arq_answer=arq_answer)

    def test_an_ale_frame_is_not_refused_by_an_arq_frame_only_ordered(self):
        """Choice 6 on Har, 2026-12-02: an ARQ frame ordered under the link's claim and not yet keyed, then an ALE frame
        on the same claim 174 ms later. The ALE frame is not refused: the ARQ frame is withdrawn (its go file goes, so
        the Pi's go? is answered stop), and the ALE frame is ordered once draws-send answers the ARQ frame, not keyed.
        Never two orders with the PTT owner at once."""
        x = self.ale_first_rig()
        x.order_arq(5)
        self.assertEqual(x.lines, ["LOCAL-TX ON"])
        go = os.path.join(x.root, "arq-1-5.wav.go")
        self.assertTrue(x.c["keyed"] and os.path.exists(go), "the claim keyed for the order, its go file there")
        wav = os.path.join(x.root, "ale-7.wav")
        x.m.on_tx(7, "acknowledging", "TEST2", wav, 500, time.time())
        self.assertEqual([ln for ln in x.lines if ln.startswith("TXFAIL")], [], "the ALE frame is not refused")
        self.assertFalse(os.path.exists(go), "the ARQ frame is withdrawn: its go file is gone before the Pi's go?")
        self.assertEqual(x.ale_orders, [], "not ordered while draws-send still holds the ARQ frame")
        self.assertIn("ale-frame-waits", [e for e, _ in x.r.events])
        # a second ALE frame meanwhile is refused as before: one waits at a time
        x.m.on_tx(8, "acknowledging", "TEST2", os.path.join(x.root, "ale-8.wav"), 500, time.time())
        self.assertEqual(x.lines[-1], "TXFAIL 8 the radio is keyed under the claim")
        x.asked.set()
        x.arq_answer()
        self.assertEqual(x.air_done, [(5, False)], "the ARQ frame was not keyed: told to the air")
        self.assertEqual(x.ale_orders, [(7, "C1")], "the ALE frame is ordered at the ARQ frame's answer")
        self.assertEqual([ln for ln in x.lines if ln.startswith("TXFAIL 7")], [])
        self.assertTrue(x.c["keyed"], "keyed now by the ALE frame")
        self.assertIsNone(x.c.get("arq_held"))
        self.assertEqual(x.m.after_arq, {})
        # an ARQ frame now is refused: the ALE frame is with the PTT owner
        self.assertEqual(x.r.arq_order(6, x.c, os.path.join(x.root, "arq-1-6.wav"), "ab" * 32, 1.6, "local", None,
                                       "TEST2"), "the radio is keyed under the claim")

    def test_an_ale_frame_is_refused_when_the_arq_frame_was_on_the_air(self):
        """The ARQ frame was past the Pi's go? when the ALE frame came: it was on the air, so the ALE frame is refused,
        as before, and never ordered while it keys."""
        x = self.ale_first_rig()
        x.order_arq(5)
        x.asked.set()
        self.assertTrue(x.answered.wait(5))  # draws-send answered go: PTT is on
        x.m.on_tx(7, "acknowledging", "TEST2", os.path.join(x.root, "ale-7.wav"), 500, time.time())
        self.assertEqual(x.ale_orders, [])
        x.arq_answer()
        self.assertEqual(x.air_done, [(5, True)])
        self.assertEqual(x.ale_orders, [], "never ordered: the ARQ frame was on the air")
        self.assertEqual(x.lines[-1], "TXFAIL 7 the radio is keyed under the claim: the ARQ frame was on the air "
                                      "before its withdrawal took")
        self.assertFalse(x.c["keyed"])

    def test_an_ale_frame_under_an_ale_frame_is_refused_at_once(self):
        """A claim keyed by an ALE frame (no ARQ frame held): the next frame is refused at once, as before."""
        x = self.ale_first_rig()
        x.m.on_tx(7, "calling", "TEST2", os.path.join(x.root, "ale-7.wav"), 500, time.time())
        self.assertEqual(x.ale_orders, [(7, "C1")])
        x.m.on_tx(8, "calling", "TEST2", os.path.join(x.root, "ale-8.wav"), 500, time.time())
        self.assertEqual(x.lines, ["LOCAL-TX ON", "TXFAIL 8 the radio is keyed under the claim"])
        self.assertEqual(x.ale_orders, [(7, "C1")])

    # ---- the key window of the station's own link frames (issue #90) ----
    # ale_ctl.Manager.key marks them through the controller's key_on and key_off, so these use the real Manager.
    def link_rig(self, unit):
        x = self.ale_first_rig()
        x.r.unit = lambda: unit
        return x

    def window_drops(self, x, start, end):
        """Whether a burst from start to its last data at end is taken as our own transmission."""
        return x.r.own_transmission("r1", {"carrier_sample_utc": start, "last_data_sample_utc": end},
                                    bool(x.c["keyed"]))

    def while_keyed(self, x):
        self.assertTrue(x.c["keyed"])
        at = x.r.key_state()["now"]["r1"]
        self.assertTrue(self.window_drops(x, at + 0.001, at + 0.002), "our own frame, on the air")
        self.assertFalse(self.window_drops(x, at - 2.0, at - 1.0), "a far burst that ended before our order")
        time.sleep(0.02)  # the key's length
        return at

    def after_key(self, x, at):
        """The window is closed at the key's end: our own frame decoded late is dropped, the far reply is kept."""
        self.assertFalse(x.c["keyed"])
        self.assertNotIn("r1", x.r.key_state()["now"], "no open window")
        began, end = x.r.key_state()["last"]["r1"]
        self.assertEqual(began, at)
        self.assertTrue(self.window_drops(x, at + 0.001, end - 0.001), "our own frame, decoded after the key")
        self.assertFalse(self.window_drops(x, end + 0.001, end + 1.0), "the far reply right after it")

    def ale_frame(self, x, n):
        x.m.on_tx(n, "acknowledging", "TEST2", os.path.join(x.root, f"ale-{n}.wav"), 500, time.time())
        self.assertIn(n, x.m.frames, "ordered")

    def ale_answer(self, x, n, keyed):
        x.m.order_done(n, True, {"exit": 0 if keyed else 1, "keyed": keyed}, None)

    def test_an_ale_frame_on_gale_key_marks_the_key_window(self):
        x = self.link_rig(unit=False)
        x.r.ask_thread = lambda tag, n, order, t: None
        for n, keyed in ((7, True), (8, False)):  # keyed, then refused by gale-key
            with self.subTest(keyed=keyed):
                self.ale_frame(x, n)
                self.after_key_of(x, n, keyed)

    def after_key_of(self, x, n, keyed):
        at = self.while_keyed(x)
        self.ale_answer(x, n, keyed)
        self.after_key(x, at)

    def test_an_ale_frame_on_a_radio_head_marks_the_key_window(self):
        x = self.link_rig(unit=True)
        self.ale_frame(x, 7)
        self.after_key_of(x, 7, True)
        # the next frame is refused by the radio head's own gates, inside the order: its window closes at once
        del x.r.unit_ale_order
        x.r.unit_call_gate = lambda svc, seconds: "refused by the test"
        x.m.on_tx(8, "calling", "TEST2", os.path.join(x.root, "ale-8.wav"), 500, time.time())
        self.assertIn("ale-frame-refused", [e for e, _ in x.r.events])
        self.assertFalse(x.c["keyed"])
        self.assertNotIn("r1", x.r.key_state()["now"], "no open window")
        end = x.r.key_state()["last"]["r1"][1]
        self.assertFalse(self.window_drops(x, end + 0.001, end + 1.0))

    def test_back_to_back_link_frames_each_have_a_key_window(self):
        x = self.link_rig(unit=False)
        x.r.ask_thread = lambda tag, n, order, t: None
        self.ale_frame(x, 7)
        self.after_key_of(x, 7, True)
        first_at, first_end = x.r.key_state()["last"]["r1"]
        time.sleep(0.02)
        self.ale_frame(x, 8)
        self.assertTrue(self.window_drops(x, first_at + 0.001, first_end - 0.001), "frame 7, decoded while 8 keys")
        self.assertFalse(self.window_drops(x, first_end + 0.001, first_end + 0.002), "a far burst between the two")
        self.after_key_of(x, 8, True)

    def test_an_arq_frame_on_gale_key_marks_the_key_window(self):
        x = self.link_rig(unit=False)
        x.r.ask_thread = lambda tag, n, order, t: None
        for n, sent, rep in ((5, True, {"exit": 0, "keyed": True}), (6, True, {"exit": 1, "keyed": False}),
                             (7, False, None)):  # keyed, refused, and an order gale-key did not take
            with self.subTest(n=n):
                x.order_arq(n)
                at = self.while_keyed(x)
                x.r.arq_key_done("arq", n, sent, rep, None if sent else "no socket")
                self.after_key(x, at)

    def test_an_arq_frame_on_a_radio_head_marks_the_key_window(self):
        x = self.link_rig(unit=True)
        x.order_arq(5)
        at = self.while_keyed(x)
        x.asked.set()
        x.arq_answer()
        self.assertEqual(x.air_done, [(5, True)])
        self.after_key(x, at)

    def test_a_failed_arq_order_on_a_radio_head_leaves_no_open_window(self):
        x = self.link_rig(unit=True)
        x.order_arq(5)
        at = self.while_keyed(x)
        x.r.arq_cancel(5)  # its go file goes: draws-send answers the Pi's go? with stop
        x.asked.set()
        x.arq_answer()
        self.assertEqual(x.air_done, [(5, False)])
        self.after_key(x, at)

    def test_d_pdus_heard_go_to_the_node_never_the_core(self):
        r = object.__new__(gale_rx.Runner)
        r.radios = {"r1": {"driver": "gale-rx", "transmit": True}}
        r.at = {"channel": "N1", "service": SVC_A}
        r.others, r.claims, r.events = {}, {}, []
        r.conf = {"sap-operator": "13"}
        r.tables = {SVC_A: {"radio": {}}}  # what Runner.__init__ loads; no voice_modes
        r.heard, r.heard_seq, r.boot = [], 0, "b00t"
        r.log = lambda ev, **kw: r.events.append((ev, kw))
        up = []
        r.sis = types.SimpleNamespace(why=None, services=lambda: [SVC_A], indicate=lambda *a: up.append(a) or 1)
        r.sis_why, r.ale = "", None
        heard = []
        r.arq = types.SimpleNamespace(heard_burst=lambda radio, data, t, rate, q: heard.append((radio, data, t, rate, q)) or
                                      data.startswith(b"\x90\xeb"))
        m = {"radio": "r1", "burst": 1, "waveform": "110A", "carrier_sample_utc": 1795993000.0,
             "rate": 600, "quality_db": 6.25}
        b64 = lambda d: base64.b64encode(d).decode()  # noqa: E731
        self.assertEqual(r.live_burst(dict(m, data_b64=b64(b"\x90\xeb5066"))), (True, None))
        self.assertEqual((up, heard[-1]), ([], ("r1", b"\x90\xeb5066", 1795993000.0, 600, 6.25)))
        self.assertEqual(r.events[-1][1].get("to"), "5066 node")
        self.assertEqual(r.live_burst(dict(m, data_b64=b64(b"ZCZC 1\r\nNNNN\r\n")))[0], True)
        self.assertEqual(len(up), 1, "an ordinary burst goes to the core as before")
        # issue #96: the controller withholds a burst with the sync that did not deframe: never the core's, and logged
        r.arq = types.SimpleNamespace(heard_burst=lambda radio, data, t, rate, q: "withheld")
        self.assertEqual(r.live_burst(dict(m, data_b64=b64(b"\x90\xebnot a header"))), (True, None))
        self.assertEqual(len(up), 1, "withheld from the core")
        ev, kw = r.events[-1]
        self.assertEqual((ev, kw.get("ok"), kw.get("to")), ("live-burst", False, "withheld"))
        self.assertIn("5066 sync", kw.get("why") or "")


class ArqRecipient(unittest.TestCase):
    """A made 5066 link takes an operator's message only for the station it reaches (mARScom-web #11). The core's
    metadata request and the submission are the controller's own; the 5066 node's connection keeps what it is given."""

    X, Y, X_ADDR, Y_ADDR = "AA1AAA", "BB2BBB", 0x0000101, 0x0000102

    def setUp(self):
        r = self.r = object.__new__(gale_rx.Runner)
        r.conf = {"s5066-node": "node", "sap-operator": "13", "sap-automatic": "14", "waveform-mode": "600S"}
        r.tables = {SVC_A: {"transmit": True, "radio": {}, "messages": {"automatic_modes": []}}}
        r.lock, r.grants, r.last, self.log = threading.Lock(), {}, [], []
        r.log = lambda event, **kw: self.log.append((event, kw))
        claim = {"claim": "C-1", "ale": "linked", "service": SVC_A, "ale_channel": "N1"}
        r.claim_by_id = lambda cid: claim if cid == "C-1" else None
        r.ale = types.SimpleNamespace(links={self.X: {"claim": "C-1", "role": "caller"}})
        m = r.arq = gale_rx.arq_ctl.Manager(r)
        m.proc_key = (SVC_A, 1, ((self.X, self.X_ADDR), (self.Y, self.Y_ADDR)))
        m.ready = lambda: True
        m.phys[self.X] = {"state": "made", "claim": "C-1"}
        self.node = []  # what the 5066 node is given to send
        m.sis[13] = {"conn": types.SimpleNamespace(send=self.node.append)}
        self.client = types.SimpleNamespace(service=SVC_A, sap=13, sock=None, payload_metadata=[])
        r.sis = types.SimpleNamespace(clients={1: self.client})
        r.send_channel = lambda svc: self.fail("the message reached the plain burst path")
        self.assertTrue(m.established(SVC_A))

    def submit(self, tx_mode=sis.TX_NON_ARQ, **told):
        """One operator's message, as the core hands it down: its metadata when it tells any, then the request."""
        data = b"operator message"
        digest, metadata = hashlib.sha256(data).hexdigest(), None
        if told:
            with unittest.mock.patch.object(gale_rx.sis, "peer_pid", return_value=1):
                rep = self.r.req_sis_payload_mode({"service": SVC_A, "sap": 13, "sha256": digest, "payload_mode": "",
                                                   **told}, None)
            self.assertTrue(rep["ok"], rep)
            metadata = self.client.payload_metadata.pop()
        return self.r.sis_submit(1, SVC_A, "operator", {
            "priority": 0, "dest_sap": 13, "dest_addr": 0, "ttl": 0, "updu": data, "sha256": digest,
            "tx_mode": tx_mode, "payload_metadata": metadata})

    def node_addresses(self):
        return [sis.decode(raw[5:])["dest_addr"] for raw in self.node]

    def test_a_message_for_another_station_is_not_given_to_the_linked_one(self):
        self.r.tables[SVC_A]["radio"]["payload_modes"] = ["600S"]  # the core sends metadata with every message
        for name, told, why in (
                ("another station", {"arq_peer": "", "recipient": self.Y}, f"this message is for {self.Y}"),
                ("all stations", {"arq_peer": "", "recipient": "ALL"}, "this message is for ALL"),
                ("a call that is not in the peer map", {"arq_peer": "", "recipient": "CC3CCC"},
                 f"this station does not know CC3CCC as an address of {self.X}"),
                ("a core that does not tell the recipient", {"arq_peer": ""},
                 "the core did not say who this message is for")):
            with self.subTest(name):
                out = self.submit(**told)
                self.assertEqual(self.node_addresses(), [], "given to the node for the linked station's address")
                self.assertEqual(out[0], sis.UD_REJ_UNKNOWN)
                self.assertIn(f"the link to {self.X} is up, and {why}. ", out[1])
                self.assertIn("End that link, then send the message again", out[1])

    def test_no_metadata_at_all_is_refused_on_a_made_link(self):
        out = self.submit()
        self.assertEqual(self.node_addresses(), [], "given to the node for the linked station's address")
        self.assertIn("End that link, then send the message again", out[1])

    def test_a_message_for_the_linked_station_goes_on_its_link(self):
        """The receipt on a link the other side made, and a message sent with transport non-arq: as before."""
        for role in ("caller", "called"):
            self.r.ale.links[self.X]["role"] = role
            self.assertIsNone(self.submit(arq_peer="", recipient=self.X.lower()))
            self.assertIsNone(self.submit(sis.TX_ARQ, arq_peer=self.X, recipient=self.X))
            self.assertEqual(self.node_addresses(), [self.X_ADDR, self.X_ADDR])
            self.node.clear()


class EmconEndsArq(unittest.TestCase):
    """EMCON on a station with gale-key (issue #160): it ends this station's 5066 link at once, with nothing on the air,
    and no further key order is made for it. The real arq_ctl and ale_ctl managers on the controller's own loop methods,
    a fake core's status, a fake ale-link pipe, and gale-key's socket recorded."""

    runner = ArqRadio.runner
    OWN, FAR = 1, 2
    PEER = "TEST2"
    ASKS = {"emcon"}  # gale-key's station: not the whole status

    def setUp(self):
        import ale_ctl
        import arq_ctl
        self.arq_ctl = arq_ctl
        self.root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.root)
        self.core, self.core_asked = {"ok": True, "emcon": False}, []
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        self.addCleanup(srv.close)

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                    with c:
                        self.core_asked.append(json.loads(c.recv(4096))["cmd"])
                        if self.core is not None:
                            c.sendall(json.dumps(self.core).encode() + b"\n")
                except OSError:
                    return
        threading.Thread(target=serve, daemon=True).start()
        self.orders, self.gk_hold = [], threading.Event()
        self.gk_hold.set()

        def gale_key(path, order, timeout):
            self.orders.append(order)
            self.gk_hold.wait(5)
            if (self.core or {}).get("emcon") is not False:
                return True, {"ok": False, "exit": 2, "keyed": False, "reason": "EMCON is on: nothing is keyed"}, None
            return True, {"ok": True, "exit": 0, "keyed": True, "played_end": time.time(), "seconds": 0.5}, None
        patch = unittest.mock.patch.object(gale_rx, "ask_socket", gale_key)
        patch.start()
        self.addCleanup(patch.stop)

        r = self.runner()
        del r.ask_thread, r.emcon_refusal  # the real ones
        r.host = {"core-api": f"127.0.0.1:{srv.getsockname()[1]}"}  # gale-key's host file
        r.conf.update({"s5066-node": "node", "sap-operator": "13", "sap-automatic": "14"})
        r.gk_socket = lambda: os.path.join(self.root, "gale-key.sock")
        r.sis_ask_at, r.step, r.scan, r.sends, r.line, r.last, r.grants = None, None, None, {}, [], [], {}
        for name in ("poll_later", "poll_gate", "tuner_retry", "release_deferred", "release_held_past",
                     "poll_link_waits"):
            setattr(r, name, lambda mono: None)
        r.grant = lambda: None
        r.release = lambda c, why: r.claims.pop("r1", None)
        r.cat_radio = lambda: "r1"
        r.now_text = lambda: "now"
        r.remove_spool = lambda path: None
        r.sha256_of = lambda path: "ab" * 32
        r.at = {"channel": "N1", "service": SVC_A}
        r.tables = {SVC_A: {}}
        r.channel_of = lambda svc, label: ({"label": label}, None)
        r.table_refusal = lambda table, row, ctl: None
        r.tuner_busy = lambda: False
        r.alc = types.SimpleNamespace(begin=lambda *a: None, finish=lambda *a: None)
        r.key_on = lambda c: c.update(keyed=True)
        r.key_off = lambda c, start=None: c.update(keyed=False)
        r.claim_by_id = lambda cid: next((c for c in r.claims.values() if c["claim"] == cid), None)
        self.answers = []
        r.sis = types.SimpleNamespace(answer=lambda cid, req, reject=None: self.answers.append((cid, reject)))

        self.ale_lines, self.twas_sent, self.twas_ended = [], False, False
        m = ale_ctl.Manager(r)
        m.proc = types.SimpleNamespace(service=SVC_A, address="TEST1", send=self.ale_lines.append,
                                       connected=lambda: True)
        m.radio = lambda: ("r1", None)
        m.outbox = m.tx_dir = lambda: self.root
        r.ale = m

        class Node:
            sent = []

            def send(node, data):
                node.sent.append(data)

            def close(node):
                pass

        a = arq_ctl.Manager(r)
        a.proc = types.SimpleNamespace(poll=lambda: 0)
        a.proc_key = (SVC_A, self.OWN, ((self.PEER, self.FAR),))
        a.node = self.node = Node()
        self.node.sent = []
        self.submitted = []
        a.sis = {sap: {"conn": types.SimpleNamespace(send=self.submitted.append, close=lambda: None), "bound": True}
                 for sap in (13, 14)}
        a.air = arq_ctl.RadioAir(a)
        r.arq = self.a = a
        self.r = r

    def link(self, role="caller"):
        """An ALE link up, and on it the node's 5066 link made: the operator's call, or one the far station started."""
        owner = "core" if role == "caller" else "ale"
        c = {"claim": "C1", "radio": "r1", "service": SVC_A, "ale_channel": "N1", "granted": True, "owner": owner,
             "kind": "operator" if role == "caller" else "automatic", "to": self.PEER, "ale": "linked",
             "keyed": False}
        self.r.claims = {"r1": c}
        self.r.ale.links = {self.PEER: {"role": role, "claim": "C1"}}
        self.a.phys = {self.PEER: {"state": "made", "claim": "C1", "since": "now"}}
        self.a.made = {self.PEER: True}
        return c

    def message(self):
        """A message with the node, as arq.submit takes it from the core."""
        req = {"arq_peer": self.PEER, "priority": 0, "dest_sap": 3, "ttl": 60, "updu": b"TEXT", "sha256": "cd" * 32}
        with unittest.mock.patch.object(self.arq_ctl.sis, "unidata_request", lambda *a: b"request"):
            self.assertIsNone(self.a.submit("cid", SVC_A, "operator", req))

    def transmission(self, n):
        """Transmission n of the node, built: ordered as RadioAir.built does. arq_order's answer."""
        c = self.r.claims["r1"]
        entry = {"state": "ordered", "frames": [{"type": "DATA-ONLY"}], "air_s": 0.5, "at": "now", "mono": 0.0,
                 "result": "taken", "why": ""}
        self.a.air.busy = {"n": n, "entry": entry, "claim": "C1", "peer": self.PEER, "wav": None}
        self.a.tx.append(entry)
        if self.a.pending:
            self.a.pending[0]["tx"].append(entry)
        why = self.r.arq_order(n, c, os.path.join(self.root, f"arq-1-{n}.wav"), "ab" * 32, 0.5, "local", None,
                               self.PEER)
        if why:
            self.a.air.done(n, False, why)
        return why, entry

    def twas(self):
        self.r.ale.on_tx(9, "terminating", self.PEER, os.path.join(self.root, "ale-9.wav"), 500, time.time())

    def turns(self, seconds=1.5, until=None):
        """The loop: what the threads finished, and the node's link watch. ale-link answers a RELEASE with its TWAS
        frame, and a TXFAIL of it with the link's end."""
        end = time.monotonic() + seconds
        while time.monotonic() < end and not (until and until()):
            self.r.poll_controller(time.monotonic())
            if self.r.claims and self.a.proc is not None:
                self.a.link_watch()
            if not self.twas_sent and f"RELEASE {self.PEER}" in self.ale_lines:
                self.twas_sent = True
                self.twas()
            failed = next((ln for ln in self.ale_lines if ln.startswith("TXFAIL 9 ")), None)
            if failed and not self.twas_ended:
                self.twas_ended = True
                self.r.ale.on_ended("UNLINKED", self.PEER, f"released (the end of the link was not "
                                              f"transmitted: {failed[9:]})")
            time.sleep(0.02)

    def emcon_order(self):
        """F11 as the core does it (host/emcon.inc): EMCON on in its status, then every standing grant revoked."""
        self.core["emcon"] = True
        self.r.control_answer({"cmd": "revoke", "mode": "all"})

    def assert_link_ended(self):
        self.assertIsNone(self.a.proc, "the node is stopped: nothing of the link is kept to send later")
        self.assertEqual(self.a.pending, [])
        self.assertIsNone(self.a.air.busy)
        self.assertIn(self.arq_ctl.put_record("L", struct.pack(">I", self.FAR)), self.node.sent)

    def assert_message_not_sent(self):
        self.assertEqual(len(self.answers), 1, self.answers)
        self.assertIsNotNone(self.answers[0][1], "rejected to the core: not shown as sent")
        self.assertIn("EMCON is on", self.answers[0][1][1])
        self.assertEqual(self.r.last[0]["result"], "refused")
        self.assertIn("EMCON is on", self.r.last[0]["why"])

    def test_emcon_ends_the_operator_s_link_at_once_with_a_message_part_sent(self):
        self.link()
        self.message()
        self.assertIsNone(self.transmission(1)[0])
        self.turns(until=lambda: self.a.air.busy is None)
        self.assertEqual([o["claim"] for o in self.orders], ["C1"], "part sent: one transmission keyed")
        self.assertEqual(set(self.core_asked), self.ASKS, "the watch asks the core's short request")
        self.emcon_order()
        self.turns(until=lambda: not self.r.claims)
        self.assert_link_ended()
        self.assert_message_not_sent()
        self.assertIn(f"RELEASE {self.PEER}", self.ale_lines, "the ALE link is ended too")
        self.assertIn("EMCON is on", next(ln for ln in self.ale_lines if ln.startswith("TXFAIL 9 ")))
        self.assertEqual(len(self.orders), 1, "no key order after EMCON, the TWAS neither")
        self.assertEqual(self.r.claims, {})
        self.core["emcon"] = False
        self.turns(0.6)
        self.assertEqual(len(self.orders), 1, "nothing goes out by itself after the release")
        self.assertEqual(len(self.submitted), 1, "the message is not handed to the node again")

    def test_emcon_is_found_without_the_core_s_revoke(self):
        self.link()
        self.message()
        self.core["emcon"] = True
        self.turns(3, until=lambda: not self.r.claims)
        self.assert_link_ended()
        self.assert_message_not_sent()
        self.assertEqual(self.orders, [])

    def test_a_transmission_under_emcon_is_never_ordered(self):
        self.link()
        self.message()
        self.core["emcon"] = True
        why, entry = self.transmission(1)
        self.assertIn("EMCON is on", why or "")
        self.assertNotEqual(entry["result"], "sent")
        self.turns(until=lambda: not self.r.claims)
        self.assert_link_ended()
        self.assertEqual(self.orders, [])

    def test_emcon_while_an_order_is_under_way(self):
        self.link()
        self.message()
        self.gk_hold.clear()
        self.assertIsNone(self.transmission(1)[0])
        self.turns(2, until=lambda: self.orders)
        entry = self.a.tx[-1]
        self.emcon_order()
        self.turns(until=lambda: "RELEASE " + self.PEER in self.ale_lines)
        self.assertTrue(self.r.arq.held_cancelled("C1"), "the order is withdrawn: req_radio names no claim for it")
        self.assert_message_not_sent()
        self.gk_hold.set()
        self.turns(until=lambda: not self.r.claims)
        self.assertNotEqual(entry["result"], "sent")
        self.assert_link_ended()
        self.assertEqual(len(self.orders), 1, "no further order: no repeat, no TWAS")

    def test_emcon_ends_an_idle_link_and_its_order_waiting_for_the_tuner(self):
        self.link()
        self.emcon_order()
        self.turns(until=lambda: self.a.proc is None)
        self.assertIn(f"RELEASE {self.PEER}", self.ale_lines, "an idle 5066 link is ended too")
        self.r.done.clear()
        self.r.ask_thread("arq", 5, {"cmd": "key", "claim": "C1", "service": SVC_A, "channel": "N1"}, 1)
        self.assertEqual(self.orders, [], "an order not yet with gale-key never reaches it")
        self.assertIn("EMCON is on", self.r.done[-1][3]["reason"])

    def test_a_link_the_far_station_started_goes_on_receiving_and_keys_nothing(self):
        self.link("called")
        self.r.grants = {SVC_A: {"ale"}}
        self.core["emcon"] = True
        self.assertIn("EMCON is on", self.transmission(1)[0] or "")
        self.turns(1.5)
        self.assertEqual(self.orders, [])
        self.assertIsNotNone(self.a.proc, "the node runs: what the far station sends is still received")
        self.assertNotIn(f"RELEASE {self.PEER}", self.ale_lines)

    def test_emcon_rejects_this_station_s_message_on_a_link_the_far_station_started(self):
        self.link("called")
        self.message()
        self.emcon_order()
        self.turns(until=lambda: self.a.proc is None)
        self.assert_link_ended()
        self.assert_message_not_sent()
        self.assertNotIn(f"RELEASE {self.PEER}", self.ale_lines)
        self.assertEqual(self.orders, [])

    def test_without_emcon_the_link_stays(self):
        self.link()
        self.message()
        self.r.control_answer({"cmd": "revoke", "mode": "all"})  # the operator turns the modes off
        self.turns(1.5)
        self.assertIsNotNone(self.a.proc)
        self.assertEqual(len(self.a.pending), 1)
        self.assertNotIn(f"RELEASE {self.PEER}", self.ale_lines)

    def test_a_silent_core_keys_nothing_and_does_not_end_the_link(self):
        self.link()
        self.message()
        self.core = None
        with unittest.mock.patch.object(gale_rx, "CORE_STATUS_TIMEOUT_S", 0.2):
            self.assertIn("does not answer", self.transmission(1)[0] or "")
            self.turns(1.5)
        self.assertEqual(self.orders, [])
        self.assertIsNotNone(self.a.proc)

    # -- after the release (issue #168)
    def test_nothing_goes_out_by_itself_after_the_release(self):
        self.link()
        self.message()
        self.core["emcon"] = True
        why, _ = self.transmission(1)
        self.assertIn("EMCON is on", why or "")
        self.turns(until=lambda: not self.r.claims)
        self.core["emcon"] = False
        if self.a.proc is not None:  # a link that stayed: the node's ARQ repeats the message
            self.transmission(2)
        self.turns(0.6)
        self.assertEqual(self.orders, [], "the message went out after the release, with no new order")
        self.assert_link_ended()
        self.assert_message_not_sent()

    def test_the_last_frame_of_an_ended_link_is_not_keyed_after_a_quick_release(self):
        self.link()
        self.message()
        self.twas_sent = True  # ale-link's TWAS comes only after EMCON is off again
        self.emcon_order()
        self.turns(until=lambda: f"RELEASE {self.PEER}" in self.ale_lines)
        self.core["emcon"] = False
        self.twas()
        self.turns(until=lambda: not self.r.claims)
        self.assertEqual(self.orders, [])
        self.assertIn("EMCON is on", next(ln for ln in self.ale_lines if ln.startswith("TXFAIL 9 ")))

    # -- an ALE link with no ARQ on it, on both radios (issue #168)
    def ale_link_only(self, role="caller", state="linked"):
        c = self.link(role)
        self.a.phys, self.a.made = {}, {}
        c["ale"] = state
        return c

    def assert_call_ended(self):
        self.assertIn(f"RELEASE {self.PEER}", self.ale_lines, "the ALE link is ended at EMCON")
        self.assertIn("EMCON is on", next(ln for ln in self.ale_lines if ln.startswith("TXFAIL 9 ")))
        self.assertEqual(self.orders, [], "no key order for its last frame")
        self.assertEqual(self.r.claims, {})

    def test_emcon_ends_an_ale_link_with_no_arq(self):
        self.ale_link_only()
        self.emcon_order()
        self.turns(until=lambda: not self.r.claims)
        self.assert_call_ended()
        self.assertIsNotNone(self.a.proc, "the node holds nothing of this link: it stays")

    def test_emcon_ends_an_ale_link_on_a_station_with_no_5066_node(self):
        self.ale_link_only()
        self.r.arq = None
        self.core["emcon"] = True
        self.turns(3, until=lambda: not self.r.claims)
        self.assert_call_ended()

    def test_emcon_ends_a_call_still_linking(self):
        self.ale_link_only(state="linking")
        self.r.ale.links = {}
        self.twas_sent = True  # a call that is released while it links has no TWAS
        self.emcon_order()
        self.turns(until=lambda: f"RELEASE {self.PEER}" in self.ale_lines)
        self.assertIn(f"RELEASE {self.PEER}", self.ale_lines)
        self.core["emcon"] = False
        self.r.ale.on_tx(8, "acknowledging", self.PEER, os.path.join(self.root, "ale-8.wav"), 500, time.time())
        self.turns(0.6)
        self.assertEqual(self.orders, [], "the acknowledgment of an ended call is not keyed after the release")
        self.assertIn("EMCON is on", next(ln for ln in self.ale_lines if ln.startswith("TXFAIL 8 ")))

    def test_a_link_already_being_released_keys_no_last_frame_after_the_release(self):
        self.ale_link_only(state="releasing")  # the operator released it; ale-link has not asked for the TWAS yet
        self.emcon_order()
        self.turns(0.6)
        self.core["emcon"] = False
        self.twas()
        self.turns(until=lambda: not self.r.claims)
        self.assertEqual(self.orders, [])
        self.assertIn("EMCON is on", next(ln for ln in self.ale_lines if ln.startswith("TXFAIL 9 ")))

    # -- a call that has not reached ale-link (issue #168): for the radio, the tuner, or ale-link itself
    def waiting_call(self, state, queued=False, holder=None, **extra):
        """A call of this station's, not yet asked of ale-link: queued behind a claim, or granted in `state`. The real
        claim line (grant, release) and ale-link's claim step run it."""
        r = self.r
        del r.release, r.grant, r.release_deferred, r.release_held_past
        r.line, r.sched_deferred, r.target = [], False, None
        r.slot_claim = lambda radio: None
        r.clock = types.SimpleNamespace(now=lambda: datetime.datetime.now(datetime.timezone.utc))
        r.claim_tune = lambda c, row: None
        r.send_channel = lambda svc: "N1"
        self.tuner = True
        r.tuner_busy = lambda: self.tuner
        m = r.ale
        m.channel_refusal = lambda row, generation: None
        m.lqa_channel = lambda c, table: None
        m.scan_call_ms = lambda svc: 0
        m.aqc_enabled = lambda svc: False
        c = {"claim": "C2", "radio": "r1", "service": SVC_A, "channel": None, "owner": "core", "kind": "operator",
             "to": self.PEER, "caller": True, "keyed": False, "moved": False, "why": "", "send": None, "priority": 5,
             "sub": 0, "seq": 2, "granted": not queued, "since_mono": time.monotonic(), "hold_s": 600.0, **extra}
        if state is not None:
            c.update(ale=state, ale_channel="N1")
        if queued:
            r.line = [c]
            r.claims = {"r1": holder}
        else:
            r.claims = {"r1": c}
        return c

    def release_and_go_on(self):
        """The operator releases EMCON: the tuner has answered, and ale-link's claim step runs."""
        self.core["emcon"] = False
        self.tuner = False
        for _ in range(3):
            self.r.ale.claims(time.monotonic())
            self.turns(0.2)

    def assert_call_never_placed(self):
        self.assertEqual([ln for ln in self.ale_lines if ln.split()[0] in ("LINK", "POLL")], [],
                         "the call went out after the release, with no new order")
        self.assertEqual(self.orders, [])
        self.assertNotIn("C2", [c["claim"] for c in list(self.r.claims.values()) + self.r.line])
        self.assertEqual((self.r.ale.last[0]["result"], self.r.ale.last[0]["why"]),
                         ("failed", "EMCON is on: the call is not sent"))

    def end_waiting_call(self):
        self.emcon_order()
        self.turns(until=lambda: self.r.ale.last)

    def test_emcon_ends_a_call_waiting_for_the_tuner(self):
        self.waiting_call("tuner")
        self.end_waiting_call()
        self.release_and_go_on()
        self.assert_call_never_placed()

    def test_emcon_ends_a_call_granted_and_not_yet_set_up(self):
        self.waiting_call(None)
        self.end_waiting_call()
        self.release_and_go_on()
        self.assert_call_never_placed()

    def test_emcon_ends_a_call_waiting_for_ale_link(self):
        self.waiting_call("start")
        self.end_waiting_call()
        self.release_and_go_on()
        self.assert_call_never_placed()

    def test_emcon_ends_an_lqa_poll_and_a_group_call_that_wait(self):
        for extra in ({"lqa_poll": True}, {"call": "group", "to": "TEST2,TEST3"}, {"kind": "automatic"}):
            with self.subTest(extra=extra):
                self.doCleanups()
                self.setUp()
                self.waiting_call("tuner", **extra)
                self.end_waiting_call()
                self.release_and_go_on()
                self.assert_call_never_placed()

    def holder(self, **kw):
        """A claim with no `to` that holds the radio while the call waits in line."""
        return {"claim": "C0", "radio": "r1", "service": SVC_A, "owner": "core", "kind": "operator", "to": None,
                "caller": True, "keyed": False, "moved": False, "send": None, "priority": 5, "sub": 0, "seq": 1,
                "granted": True, "hold_s": 600.0, "since_mono": time.monotonic(), **kw}

    def test_emcon_ends_a_queued_call_before_a_deferred_release_gives_it_the_radio(self):
        holder = self.holder(release_after_key="released")
        self.waiting_call(None, queued=True, holder=holder)
        holder["keyed"] = True  # its key is under way while EMCON comes
        self.end_waiting_call()
        holder["keyed"] = False
        self.r.release_deferred(time.monotonic())
        self.release_and_go_on()
        self.assert_call_never_placed()

    def test_emcon_ends_a_queued_call_before_a_claim_held_past_its_time_gives_it_the_radio(self):
        holder = self.holder()
        self.waiting_call(None, queued=True, holder=holder)
        self.end_waiting_call()
        holder["since_mono"] -= 1000
        with unittest.mock.patch.object(gale_rx, "keyer_guard", lambda path: None):
            self.r.release_held_past(time.monotonic())
        self.assertNotIn("r1", self.r.claims)
        self.release_and_go_on()
        self.assert_call_never_placed()

    def test_emcon_ends_a_queued_call_and_the_call_that_holds_the_radio(self):
        first = self.holder(to="TEST3", ale="linked", ale_channel="N1")
        self.waiting_call(None, queued=True, holder=first)
        self.emcon_order()
        self.turns(until=lambda: "RELEASE TEST3" in self.ale_lines)
        self.r.ale.on_ended("UNLINKED", "TEST3", "released")
        self.release_and_go_on()
        self.assertEqual([ln for ln in self.ale_lines if ln.split()[0] == "LINK"], [])
        self.assertEqual((self.r.claims, self.r.line), ({}, []))

    def test_a_call_that_waits_without_emcon_is_placed(self):
        self.waiting_call("tuner")
        self.release_and_go_on()
        self.assertEqual([ln for ln in self.ale_lines if ln.startswith("LINK")], [f"LINK {self.PEER}"])

    def test_an_ale_link_the_far_station_started_stays(self):
        self.ale_link_only("called")
        self.emcon_order()
        self.turns(1.5)
        self.assertNotIn(f"RELEASE {self.PEER}", self.ale_lines)
        self.assertEqual(self.orders, [])


class EmconEndsArqRadioHead(EmconEndsArq):
    """The same on a radio head (issue #168): the unit's own gates and order, draws-send recorded."""

    ASKS = {"emcon", "status"}  # the unit's gates read the whole status; the watch asks the short request
    def setUp(self):
        super().setUp()
        test = self

        class Unit(gale_rx.radio_head.DrawsUnit):
            def __init__(self):
                pass

            def send(self, path, sha, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
                test.orders.append({"claim": "C1", "wav": path})
                test.gk_hold.wait(5)
                if (go and not os.path.exists(go)) or (test.core or {}).get("emcon") is not False:
                    return gale_rx.radio_head.Outcome(False, 2, "not keyed")
                return gale_rx.radio_head.Outcome(True, 0, "", dry=dry)

            def hold_refusal(self):
                return None

        r = self.r
        r.unit = lambda: True
        r.cat = Unit()
        r.conf["draws-dry-run"] = "yes"
        r.unit_halt, r.unit_ale_t, r.unit_ale_call, r.unit_tokens, r.grants_changed = None, {}, {}, {}, 0.0
        r.unit_ale_refusal = lambda: None
        r.tables = {SVC_A: {"transmit": True, "messages": {"automatic_modes": ["ale"]}}}
        for target, name, value in ((gale_rx, "sha256_file", lambda path: ("ab" * 32, 1)),
                                    (gale_rx.radio_head, "wav_seconds", lambda path: 0.5)):
            patch = unittest.mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_emcon_ends_an_idle_link_and_its_order_waiting_for_the_tuner(self):
        self.link()
        self.emcon_order()
        self.turns(until=lambda: not self.r.claims)
        self.assertIsNone(self.a.proc)
        self.assertIn(f"RELEASE {self.PEER}", self.ale_lines, "an idle 5066 link is ended too")
        self.assertEqual(self.orders, [])


class LiveRxLog(unittest.TestCase):
    """#175: a far station's burst, decoded live, gets RX event lines from the live path: a "decoded" line as
    gale-rx takes it (mode, quality, byte count, sha256), then a "checked" line with the content check's verdict
    when the live decoder's check of the burst's own audio comes in (#15). One verdict path: the record is the
    one tools/content_check.py makes, put in words by burst_result, as for the recorder. Nothing is real that the
    check did not verify byte for byte."""

    MSG = {"radio": "r1", "burst": 7, "waveform": "110A", "rate": 600, "bf": 360, "complete": True,
           "quality_db": 13.9, "carrier_sample_utc": 1795993000.0, "last_data_sample_utc": 1795993001.25,
           "no_carrier_sample_utc": 1795993001.9}
    DATA = b"ZCZC 1\r\nfar station\r\nNNNN\r\n"

    def runner(self):
        return self.bare(lambda r, svc, sap, data: 1)

    def bare(self, indicate):
        r = Heard.runner(Heard(), indicate)
        r.recorded_evidence = gale_rx.deque(maxlen=gale_rx.HEARD_MAX)
        r.recent_payload_copies, r.sends = [], {}
        return r

    def lines(self, r):
        for ev in r.recorded_evidence:
            rx_events.validate(dict(ev, t="2026-11-29T22:56:40.000Z"))
        return list(r.recorded_evidence)

    def burst(self, r, data=DATA, **over):
        return r.live_burst(dict(self.MSG, data_b64=base64.b64encode(data).decode(), **over))

    def record(self, n, verdict="content ok", **kw):
        return dict({"verdict": verdict, "payload_bytes": n, "checked_bytes": n,
                     "verified_bytes": n if verdict == "content ok" else 0}, **kw)

    def test_far_burst_gets_a_decoded_line_at_decode_time(self):
        r = self.runner()
        self.assertEqual(self.burst(r), (True, None))
        digest = hashlib.sha256(self.DATA).hexdigest()
        [ev] = self.lines(r)
        self.assertEqual({k: ev.get(k) for k in ("src", "event", "stream", "waveform", "mode", "quality_db", "eom",
                                                  "bytes", "sha256", "result")},
                         {"src": "live", "event": "decoded", "stream": "r1:live", "waveform": "110A", "mode": "600S",
                          "quality_db": 13.9, "eom": True, "bytes": len(self.DATA), "sha256": digest[:16],
                          "result": "UNVERIFIED"})
        self.assertEqual((ev["payload_sha256"], ev["sample_utc"]), (digest, "2026-11-29T22:56:40.000Z"))
        self.assertIn("content check follows", ev["why"])

    def test_the_line_is_written_whether_or_not_the_core_takes_the_burst(self):
        r = self.bare(lambda r, svc, sap, data: 0)  # the core is not bound
        self.assertEqual(self.burst(r), (False, "the core is not bound on its SAP"))
        self.assertEqual([e["event"] for e in self.lines(r)], ["decoded"])

    def test_a_burst_without_its_end_is_a_prefix_and_says_so(self):
        r = self.runner()
        self.burst(r, complete=False)
        [ev] = self.lines(r)
        self.assertEqual((ev["eom"], ev["result"]), (False, "UNVERIFIED"))
        self.assertNotIn("payload_sha256", ev)
        self.assertIn("prefix", ev["why"])

    def test_own_transmission_gets_no_far_line(self):
        r = self.runner()
        r.claims = {"r1": {"radio": "r1", "keyed": True}}
        ok, why = self.burst(r)
        self.assertIn("our own transmission", why)
        self.assertEqual(self.lines(r), [])
        self.assertEqual(r.live_check({"radio": "r1", "burst": 7, "sha256": hashlib.sha256(self.DATA).hexdigest(),
                                       "check": self.record(len(self.DATA))})[0], False)
        self.assertEqual(self.lines(r), [])

    def check(self, r, record, data=DATA, burst=7):
        return r.live_check({"radio": "r1", "burst": burst, "sha256": hashlib.sha256(data).hexdigest(),
                             "check": record})

    def test_a_verified_check_is_real_in_the_recorder_s_words(self):
        r = self.runner()
        self.burst(r)
        rec = self.record(len(self.DATA))
        self.assertEqual(self.check(r, rec), (True, None))
        dec, chk = self.lines(r)
        self.assertEqual((chk["src"], chk["event"], chk["result"]), ("live", "checked", "real"))
        self.assertEqual((chk["result"], chk["why"]), gale_rx._cc.burst_result(1, rec))
        for k in ("stream", "waveform", "mode", "quality_db", "eom", "bytes", "sha256"):
            self.assertEqual(chk[k], dec[k], k)
        self.assertEqual(self.check(r, rec), (False, "no far station's burst with these bytes to check"),
                         "one checked line per burst")

    def test_not_verifiable_is_unverified_with_its_reason(self):
        r = self.runner()
        self.burst(r)
        why = "window check NOT VERIFIABLE in block 1"
        self.check(r, self.record(len(self.DATA), gale_rx.CONTENT_UNVERIFIABLE, why=why))
        chk = self.lines(r)[-1]
        self.assertEqual(chk["result"], "UNVERIFIED")
        self.assertEqual(chk["why"], f"content check: {gale_rx.CONTENT_UNVERIFIABLE} ({why})")

    def test_wrong_content_and_no_check_are_never_real(self):
        for rec, want in ((self.record(len(self.DATA), "content wrong", why="window check NOT REAL in block 1"),
                           "content wrong"),
                          ({"verdict": "not checked", "why": "re-encode check not installed"}, "UNVERIFIED"),
                          (None, "UNVERIFIED"),
                          (self.record(len(self.DATA) + 1), "UNVERIFIED"),  # a record for other bytes
                          (dict(self.record(len(self.DATA)), verified_bytes=3), "UNVERIFIED")):
            with self.subTest(rec=rec):
                r = self.runner()
                self.burst(r)
                self.check(r, rec)
                self.assertEqual(self.lines(r)[-1]["result"], want)

    def test_the_heard_entry_carries_the_check_s_state(self):
        n = len(self.DATA)
        unverifiable = self.record(n, gale_rx.CONTENT_UNVERIFIABLE, why="window check NOT VERIFIABLE in block 1")
        for rec, want in ((self.record(n), {"state": "good", "verified": n, "bytes": n}),
                          (self.record(n, "content wrong", why="window check NOT REAL in block 1"),
                           {"state": "wrong"}),
                          (self.record(n, verified_bytes=3), {"state": "part", "verified": 3, "bytes": n}),
                          (unverifiable, {"state": "part", "verified": 0, "bytes": n}),
                          ({"verdict": "not checked", "why": gale_rx._cc.OTHER_BYTES}, {"state": "other"}),
                          ({"verdict": "not checked", "why": "re-encode check not installed"}, {"state": "none"}),
                          (None, {"state": "none"}),
                          (self.record(n + 1), {"state": "none"})):  # a record for other bytes
            with self.subTest(want=want, rec=rec):
                r = self.runner()
                self.burst(r)
                [before] = r.heard
                self.assertEqual(before["check"], {"state": "waiting"})
                held = dict(before)  # as a status reply already made holds it
                self.check(r, rec)
                got = dict(r.heard[0]["check"])
                self.assertEqual(got.pop("why"), self.lines(r)[-1]["why"])
                self.assertEqual(got, want)
                self.assertEqual(held["check"], {"state": "waiting"})

    def test_each_reception_of_equal_bytes_gets_its_own_check_result(self):
        n = len(self.DATA)
        r = self.runner()
        self.burst(r)
        self.burst(r, burst=8)  # the same bytes again, before the first check ends
        second, first = r.heard  # newest first
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertTrue(self.check(r, self.record(n, "content wrong"), burst=7)[0])
        self.assertEqual((first["check"]["state"], second["check"]["state"]), ("wrong", "waiting"))
        self.assertTrue(self.check(r, self.record(n), burst=8)[0])
        self.assertEqual((first["check"]["state"], second["check"]["state"]), ("wrong", "good"))

    def test_a_waveform_with_no_check_says_so_in_its_heard_entry(self):
        r = self.runner()
        self.burst(r, waveform="110D", mode="D7S")
        self.assertEqual(r.heard[0]["check"], {"state": "none"})

    def test_a_check_for_other_bytes_or_an_unknown_burst_writes_nothing(self):
        r = self.runner()
        self.burst(r)
        self.assertFalse(self.check(r, self.record(len(self.DATA)), data=b"other bytes")[0])
        self.assertFalse(self.check(r, self.record(len(self.DATA)), burst=8)[0])
        self.assertEqual([e["event"] for e in self.lines(r)], ["decoded"])


class Heard(unittest.TestCase):
    """status.heard (docs/station-controller.md, "Heard"): the entry, its order around the
    indication, the cap of 20, and the boot and seq rules."""

    MSG = {"radio": "r1", "burst": 1, "waveform": "110A", "rate": 600, "bf": 360,
           "carrier_sample_utc": 1795993000.0, "last_data_sample_utc": 1795993031.25,
           "no_carrier_sample_utc": 1795993031.9}

    def runner(self, indicate):
        r = object.__new__(gale_rx.Runner)
        r.radios = {"r1": {"driver": "gale-rx", "transmit": True}}
        r.at = {"channel": "N1", "service": SVC_A}
        r.others, r.claims = {}, {}
        r.conf = {"sap-operator": "13"}
        r.tables = {SVC_A: {"radio": {}}}  # what Runner.__init__ loads; no voice_modes
        r.heard, r.heard_seq, r.boot = [], 0, "b00t"
        r.events = []
        r.log = lambda ev, **kw: r.events.append((ev, kw))

        class Sis:
            why = None

            def services(self):
                return [SVC_A]

            def indicate(self, svc, sap, data):
                return indicate(r, svc, sap, data)

        r.sis, r.sis_why = Sis(), ""
        r.ale = None  # no ALE link control: what Runner.__init__ sets when tools/ale_ctl.py is not there
        return r

    def test_a_segment_decode_sends_nothing_to_the_core(self):
        """The live path alone delivers: the end of a recording's decode, its results written, sends no indication
        and makes no heard entry. A burst a live decoder delivered, decoded again in its segment (a radio head's
        recording too), goes to the core once."""
        sent = []
        r = self.runner(lambda r, svc, sap, data: sent.append(data) or 1)
        self.assertEqual(r.live_burst(dict(self.MSG, data_b64=base64.b64encode(b"once").decode())), (True, None))
        with tempfile.TemporaryDirectory() as d:
            flac = os.path.join(d, "segment.flac")
            for path in (flac, flac[:-5] + ".results.json"):
                write(path, "{}", 0o600)
            r.decoding, r.tries, r.retry_at = (1, flac), {}, {}
            r.decode_ended()
        self.assertEqual((sent, len(r.heard), r.decoding), ([b"once"], 1, None))

    def send(self, r, data=b"ZCZC 1\r\nNNNN\r\n", **over):
        return r.live_burst(dict(self.MSG, data_b64=base64.b64encode(data).decode(), **over))

    def test_live_routes_and_rejections(self):
        for waveform in ("110A", "110D", "110B-AppC"):
            with self.subTest(waveform=waveform):
                sis_calls, node = [], []
                r = self.runner(lambda _, svc, sap, data: sis_calls.append((svc, sap, data)) or 1)
                r.recent_payload_copies, r.sends = [], {}
                r.arq = types.SimpleNamespace(heard_burst=lambda *args: node.append(args[1]) or False,
                                              live_carrier=lambda *a, **kw: None)
                good = dict(waveform=waveform, complete=True, modem_verdict="accepted")
                bad = [dict(good, modem_verdict="no-eom"), dict(good, success=False)]
                if waveform != "110A":
                    bad += [dict(good, complete=False), dict(good, complete=None),
                            dict(waveform=waveform, modem_verdict="accepted")]
                for fields in bad:
                    self.assertFalse(self.send(r, **fields)[0])
                r.claims = {"r1": {"keyed": True}}
                self.assertFalse(self.send(r, **good)[0])
                r.claims = {}
                self.assertEqual(node, [])
                limit = getattr(sis, "MAX_INDICATION_UPDU", sis.MTU)
                self.assertFalse(self.send(r, bytes(limit + 1), **good)[0])
                self.assertIn("indication capacity", r.events[-1][1]["why"])
                self.assertEqual((sis_calls, r.heard), ([], []))
                node.clear()
                payload = b"a" * limit
                self.assertTrue(self.send(r, payload, **good)[0])
                self.assertEqual(sis_calls, [(SVC_A, 13, payload)])
                self.assertEqual(node, [payload] if waveform == "110A" else [])

    def test_explicit_end_must_agree_with_complete_for_c_and_d(self):
        calls = []
        r = self.runner(lambda _, svc, sap, data: calls.append(data) or 1)
        r.recent_payload_copies, r.sends = [], {}
        r.arq = None
        for waveform in ("110B-AppC", "110D"):
            good = dict(waveform=waveform, modem_verdict="accepted", complete=True)
            for eom in (False, 0, None, "0", "1", 2, []):
                with self.subTest(waveform=waveform, eom=eom):
                    self.assertFalse(self.send(r, eom=eom, **good)[0])
                    if waveform == "110D":
                        self.assertIs(r.events[-1][1]["eom"], False)
            # Current live senders only provide complete. If EOM is also
            # supplied, accept the boolean and integer forms used on disk.
            for extra in ({}, {"eom": True}, {"eom": 1}):
                self.assertTrue(self.send(r, **good, **extra)[0])
        self.assertEqual(len(calls), 6)
        self.assertEqual(len(r.heard), 6)

    def test_waveform_spelling_cannot_bypass_completion(self):
        calls = []
        r = self.runner(lambda _, svc, sap, data: calls.append(data) or 1)
        r.recent_payload_copies, r.sends = [], {}
        r.arq = types.SimpleNamespace(heard_burst=lambda *args: self.fail("not Appendix A"))
        for name in ("110d", "110B-APPC", " 110b-appc "):
            self.assertFalse(self.send(r, waveform=name, complete=False, modem_verdict="accepted")[0])
            self.assertTrue(self.send(r, waveform=name, complete=True, modem_verdict="accepted")[0])
        for name in ("", "unknown", 110, []):
            self.assertFalse(self.send(r, waveform=name, complete=True, modem_verdict="accepted")[0])
        self.assertEqual(len(calls), 3)

    def test_padded_node_traffic_never_becomes_a_bare_indication_or_scanner_message(self):
        import modem_verdict
        # Link DATA-ONLY with a valid header, CPDU, SPDU and a PNA1 message.
        frame = bytes.fromhex("90eb0000012932e0370006160000dd8001504e4131204d534720445044552d302046"
                              "415253544e204141412052203420394539422031464133364232300a444154410478abd39d")
        calls = []
        r = self.runner(lambda _, svc, sap, data: calls.append(data) or 1)
        r.arq = None
        r.recent_payload_copies, r.sends = [], {}
        with tempfile.TemporaryDirectory() as tmp:
            for data in (frame, b"\0" + frame, b"\0" + frame[:-1] + bytes([frame[-1] ^ 1]), b"\x90\xebshort",
                         b"\0" + frame[:-1], b"\0" + frame[:-4], b"\x00\x90\xebnoise" + frame[:-4]):
                for wf in ("110A", None, "110a"):
                    self.assertTrue(self.send(r, data, waveform=wf, complete=False)[0])
                    self.assertEqual(r.events[-1][1]["to"], "withheld")
                self.assertTrue(self.send(r, data, complete=True)[0])
                self.assertEqual(r.events[-1][1]["to"], "withheld")
                rec = dict(waveform="110A", _payload=(data, "user data", None))
                wav = pathlib.Path(tmp) / "cap.wav"
                modem_verdict.write_payloads(wav, [rec])
                self.assertIn("withheld", rec)
                self.assertNotIn("payload_file", rec)
                self.assertEqual(wav.with_suffix(".m110a.1.bin").read_bytes(), data)
        plain = b"ordinary \x90\xeb bytes"
        self.assertTrue(self.send(r, plain)[0])
        self.assertEqual(calls, [plain])

    def test_node_consumption_or_refusal_never_falls_through_to_sis(self):
        for decision in (True, "withheld"):
            r = self.runner(lambda *args: self.fail("node traffic reached SIS"))
            r.recent_payload_copies, r.sends = [], {}
            r.arq = types.SimpleNamespace(heard_burst=lambda *args: decision)
            self.assertTrue(self.send(r, b"\x90\xebpayload", complete=True, modem_verdict="accepted")[0])
            self.assertEqual(r.heard, [])
            self.assertEqual(r.events[-1][1]["to"], "5066 node" if decision is True else "withheld")

    def test_invalid_base64_stays_on_live_socket(self):
        r = self.runner(lambda *args: self.fail("invalid bytes reached SIS"))
        sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with sender, receiver:
            sender.settimeout(2)
            r.live = None
            r.live_conns = {receiver.fileno(): receiver}
            sender.send(json.dumps(dict(self.MSG, data_b64="*")).encode())
            r.serve_live([receiver.fileno()])
            self.assertFalse(json.loads(sender.recv(1024))["ok"])
            self.assertEqual(r.heard, [])

    def test_appendix_d_reaches_sis_with_preamble_mode(self):
        data = b"X" * 26
        received = []
        r = self.runner(lambda _, svc, sap, payload: received.append((svc, sap, payload)) or 1)
        r.arq = types.SimpleNamespace(heard_burst=lambda *args: self.fail("Appendix D payload entered 5066"))
        msg = dict(self.MSG, waveform="110D", mode="D7M", rate=4800, bf=9216, complete=True,
                   snr_db=12.5, evm_db=-8,
                   modem_verdict="accepted", data_b64=base64.b64encode(data).decode())
        self.assertEqual(r.live_burst(msg), (True, None))
        self.assertEqual(received, [(SVC_A, 13, data)])
        event, record = r.events[-1]
        self.assertEqual((record["snr_db"], record["evm_db"], record["carrier_sample_utc"]),
                         (12.5, -8, msg["carrier_sample_utc"]))
        self.assertEqual((event, record["mode"], record["eom"], record["bytes"], record["sha256"], record["delivered"]),
                         ("live-burst", "D7M", True, 26, hashlib.sha256(data).hexdigest()[:16], 1))
        self.assertEqual((r.heard[0]["waveform"], r.heard[0]["mode"], r.heard[0]["interleave"]),
                         ("110D", "D7M", "M"))

    def test_appendix_c_reaches_sis_with_preamble_mode(self):
        data = b"Appendix C test"
        received = []
        r = self.runner(lambda _, svc, sap, payload: received.append((svc, sap, payload)) or 1)
        r.arq = types.SimpleNamespace(heard_burst=lambda *args: self.fail("Appendix C payload entered 5066"))
        msg = dict(self.MSG, waveform="110B-AppC", mode="C3200VL", rate=3200, bf=None, complete=True,
                   modem_verdict="accepted", data_b64=base64.b64encode(data).decode())
        self.assertEqual(r.live_burst(msg), (True, None))
        self.assertEqual(received, [(SVC_A, 13, data)])
        heard = r.heard[0]
        self.assertEqual((heard["waveform"], heard["mode"], heard["rate_bps"], heard["interleave"]),
                         ("110B-AppC", "C3200VL", 3200, "VL"))
        self.assertEqual(r.recorded_evidence[-1]["why"], "decoded live with Appendix C EOM")

    def test_harris_preamble_mode_reaches_heard_list(self):
        for rate in (600, 1200):
            with self.subTest(rate=rate):
                r = self.runner(lambda *args: 1)
                mode = f"{rate}H"
                self.assertEqual(self.send(r, rate=rate, bf=rate * 3 // 5, mode=mode), (True, None))
                self.assertEqual((r.heard[0]["mode"], r.heard[0]["interleave"]), (mode, "S"))

    def test_the_entry(self):
        r = self.runner(lambda r, svc, sap, data: 1)
        data = b"ZCZC 1\r\nNNNN\r\n"
        self.assertEqual(self.send(r, data), (True, None))
        self.assertEqual(r.heard, [{
            "seq": 1, "boot": "b00t", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
            "service": SVC_A, "channel": "N1", "radio": "r1", "waveform": "110A", "mode": "600S", "rate_bps": 600,
            "interleave": "S", "quality_db": None, "carrier_utc": "2026-11-29T22:56:40.000Z",
            "last_data_utc": "2026-11-29T22:57:11.250Z", "no_carrier_utc": "2026-11-29T22:57:11.900Z",
            "time_basis": "rtcp", "delivered": 1, "check": {"state": "waiting"}}])
        self.assertNotIn("data_b64", json.dumps(r.heard))

    def test_explicit_failure_overrides_data(self):
        for fields in (dict(success="0"), dict(success=False), dict(err="bytes not trusted"),
                       dict(modem_verdict=None)):
            r = self.runner(lambda *args: self.fail("failed decode reached SIS"))
            self.assertFalse(self.send(r, complete=True, **fields)[0])
            msg = dict({"payload_file": "bad.bin", "success": 1}, **fields)
            b = gale_rx.recording_bursts({"m110a": {"messages": [msg]}})[0]
            self.assertNotIn("payload_file", b)

    def test_untrusted_modem_result_cannot_enter_sis_or_arq(self):
        for verdict in ("quality-rejected", "decode-failed", "aborted", "missing-verdict"):
            with self.subTest(verdict=verdict):
                r = self.runner(lambda *args: self.fail("untrusted modem output reached SIS"))
                r.recent_payload_copies, r.sends = [], {}
                lost = []
                r.arq = types.SimpleNamespace(
                    heard_burst=lambda *args: self.fail("untrusted modem output reached ARQ"),
                    live_carrier=lambda *args, **kw: lost.append((args, kw)))
                ok, why = self.send(r, complete=True, modem_verdict=verdict)
                self.assertFalse(ok)
                self.assertIn(verdict, why)
                if verdict in ("quality-rejected", "decode-failed"):
                    self.assertEqual(lost, [(("r1", False), {"failed": True, "rate": 600})])
                else:
                    self.assertEqual(lost, [])
                self.assertEqual(r.heard, [])
                self.assertEqual(r.events[-1][0], "live-burst")
                self.assertEqual(r.events[-1][1]["why"], why)

    def test_mode_and_interleave_from_rate_and_blocking_factor(self):
        for rate, bf, want in ((600, 2880, ("600L", "L")), (75, 45, ("75S", "S")), (75, 360, ("75L", "L")),
                               (4800, 2880, ("4800S", "S")), (600, 100, (None, None)), (None, None, (None, None))):
            e = gale_rx.heard_entry(1, "b", b"x", SVC_A, "N1", "r1", dict(self.MSG, rate=rate, bf=bf))
            self.assertEqual((e["mode"], e["interleave"]), want, (rate, bf))
        e = gale_rx.heard_entry(1, "b", b"x", SVC_A, None, "r1", {"rate": 600, "bf": 360, "quality_db": 7.5})
        self.assertEqual((e["channel"], e["quality_db"], e["carrier_utc"], e["time_basis"]), (None, 7.5, None, None))

    def test_entry_written_before_the_indication_and_delivered_after(self):
        seen = []

        def indicate(r, svc, sap, data):
            seen.append(dict(r.heard[0]))
            return 0  # the core is not bound

        r = self.runner(indicate)
        self.assertEqual(self.send(r), (False, "the core is not bound on its SAP"))
        self.assertEqual((seen[0]["seq"], seen[0]["delivered"]), (1, 0), "in status before the indication")
        self.assertEqual(r.heard[0]["delivered"], 0)
        r2 = self.runner(lambda r, svc, sap, data: (seen.append(dict(r.heard[0])), 2)[1])
        self.send(r2)
        self.assertEqual((seen[-1]["delivered"], r2.heard[0]["delivered"]), (0, 2))

    def test_no_entry_for_a_burst_not_sent_up(self):
        r = self.runner(lambda r, svc, sap, data: 1)
        r.claims = {"r1": {"keyed": True}}
        self.assertFalse(self.send(r)[0])
        r.claims = {}
        self.assertFalse(self.send(r, bytes(getattr(sis, "MAX_INDICATION_UPDU", sis.MTU) + 1))[0])
        self.assertEqual((r.heard, r.heard_seq), ([], 0))

    def test_data_received_on_the_link_s_radio_is_activity_whether_or_not_the_core_takes_it(self):
        """MIL-STD-188-141B A.5.5.3.5.2: "If no voice, data, or control traffic is sent or received by a station
        within ... Twa": a burst decoded on the ALE link's radio tells ale-link (ACTIVITY, through ale_ctl heard),
        also when it is not sent up (over indication capacity, no SIS socket, the core not bound); never our own transmission,
        nor a burst on another radio."""
        heard = []
        r = self.runner(lambda r, svc, sap, data: 0)
        r.ale = types.SimpleNamespace(radio=lambda: ("r1", None), heard=heard.append)
        self.send(r)
        self.assertEqual(heard, [SVC_A], "sent up, the core not bound")
        self.send(r, bytes(getattr(sis, "MAX_INDICATION_UPDU", sis.MTU) + 1))
        self.assertEqual(len(heard), 2, "too large for one indication, still received")
        r.sis.services = lambda: []
        self.send(r)
        self.assertEqual(len(heard), 3, "no SIS socket for the service: still received")
        r.sis = None
        self.send(r)
        self.assertEqual(len(heard), 4, "no SIS server: still received")
        r.claims = {"r1": {"keyed": True}}
        self.send(r)
        self.assertEqual(len(heard), 4, "heard while keyed: our own transmission, counted when it ends (ride_done)")
        r.claims = {}
        r.ale = types.SimpleNamespace(radio=lambda: ("other", None), heard=heard.append)
        self.send(r)
        self.assertEqual(len(heard), 4, "a burst on a radio the link is not on")
        r.ale = types.SimpleNamespace(radio=lambda: ("r1", None), heard=heard.append)
        r.at = {"channel": None, "service": None}
        self.send(r)
        self.assertEqual(len(heard), 4, "the radio on no channel of a service")

    # ---- our own transmission is a burst whose air time overlaps our key's (choice 6, 2026-12-01) ----
    T = 1795993031.0  # an order of ours, wall clock

    def keyed_rig(self, startups=(0.287,)):
        """A runner whose radio r1 keys now, ordered at T, with the start-ups (order to audio) measured before."""
        heard = []
        r = self.runner(lambda r, svc, sap, data: 1)
        r.ale = types.SimpleNamespace(radio=lambda: ("r1", None), heard=heard.append)
        c = {"radio": "r1", "keyed": True, "key_at": self.T}
        r.claims = {"r1": c}
        st = r.key_state()
        st["now"]["r1"] = self.T
        if startups:
            st["startup"]["r1"] = list(startups)
        return r, c, heard

    def burst(self, r, start, end, last_data=None):
        """A burst whose decoder stamps are start (carrier), last_data and end (NO CARRIER), as the 2026-12-01 run's:
        last data 1.0 s before NO CARRIER unless given; None: no last data stamp."""
        extra = {} if last_data is False else {"last_data_sample_utc": end - 1.0 if last_data is None else last_data}
        msg = {k: v for k, v in self.MSG.items() if k != "last_data_sample_utc"}
        return r.live_burst(dict(msg, data_b64=base64.b64encode(b"ZCZC 1\r\nNNNN\r\n").decode(),
                                 carrier_sample_utc=start, no_carrier_sample_utc=end, **extra))

    def test_todays_sequence_a_burst_that_ended_before_our_audio_is_received(self):
        """Gangleri, 19:54:22: its receipt ordered at t (22.839); Har's message 2, whole: its decoder's stamps carrier
        t-7.304, last data t-0.754, NO CARRIER t+0.246 (Har's audio had ended at t-0.107); Gangleri's audio from
        t+0.287 (its measured start-up). The message is data received: sent up, and activity on the link."""
        r, c, heard = self.keyed_rig()
        self.assertEqual(self.burst(r, self.T - 7.304, self.T + 0.246, self.T - 0.754), (True, None))
        self.assertEqual(len(r.heard), 1, "sent up to the core")
        self.assertEqual(heard, [SVC_A], "activity on the link")

    def test_the_last_data_stamp_is_the_burst_s_end_and_no_carrier_only_without_it(self):
        """With a start-up of 0.15 s, NO CARRIER at t+0.246 would overlap our audio; the last data, 1 s before it, does
        not. Without a last data stamp, NO CARRIER is the end, and the burst reads as ours."""
        r, c, heard = self.keyed_rig(startups=(0.15,))
        self.assertTrue(self.burst(r, self.T - 7.304, self.T + 0.246)[0], "by its last data: received")
        self.assertFalse(self.burst(r, self.T - 7.304, self.T + 0.246, last_data=False)[0], "by NO CARRIER: ours")

    def test_our_own_burst_decoded_reads_as_ours_by_its_last_data(self):
        """Our own transmission heard back: the decoder's carrier is after our audio's start (0.49 to 0.54 s after a
        sender's audio on the 2026-12-01 run) and its data later still, so the last data is inside our key, never
        before it; with the least start-up of five keys taken, our audio is never placed later than it was."""
        r, c, heard = self.keyed_rig(startups=(0.287, 0.55, 0.40))
        audio = self.T + 0.287
        self.assertFalse(self.burst(r, audio + 0.49, audio + 8.1, audio + 7.1)[0], "keying now")
        r.key_off(c, audio)
        r.key_state()["last"]["r1"] = (self.T, audio + 7.73)
        self.assertFalse(self.burst(r, audio + 0.49, audio + 8.1, audio + 7.1)[0], "decoded after our key ended")
        self.assertEqual((r.heard, heard), ([], []))

    def test_a_far_burst_whose_data_ran_into_our_audio_reads_as_ours(self):
        """Two stations keyed over each other: a far burst whose last data is after our audio began is not taken as
        received (its data overlapped our key); one whose data ended before, its tail on the air over our start, is."""
        r, c, heard = self.keyed_rig()
        audio = self.T + 0.287
        self.assertFalse(self.burst(r, self.T - 7.0, audio + 1.2, audio + 0.2)[0], "its data ran into our audio")
        self.assertTrue(self.burst(r, self.T - 7.0, audio + 0.9, audio - 0.1)[0], "its data ended before our audio")

    def test_a_burst_on_the_air_with_our_audio_is_our_own(self):
        r, c, heard = self.keyed_rig()
        self.assertEqual(self.burst(r, self.T - 8.0, self.T + 1.40, self.T + 0.40),
                         (False, "heard while this radio was keyed: our own transmission"), "its data overlaps our audio")
        self.assertEqual(self.burst(r, self.T + 1.0, self.T + 9.0)[0], False, "within our audio")
        self.assertEqual((r.heard, heard), ([], []))

    def test_with_no_start_up_measured_our_audio_is_taken_from_the_order(self):
        r, c, heard = self.keyed_rig(startups=())
        self.assertFalse(self.burst(r, self.T - 8.0, self.T + 1.10, self.T + 0.10)[0],
                         "the strict window, while none is measured")
        self.assertTrue(self.burst(r, self.T - 8.0, self.T + 0.95, self.T - 0.05)[0], "its data ended before the order")

    def test_a_burst_decoded_after_our_key_ended_is_ours_only_if_it_overlapped_it(self):
        r, c, heard = self.keyed_rig()
        r.key_off(c, self.T + 0.30)
        st = r.key_state()
        st["last"]["r1"] = (self.T, self.T + 8.0)
        self.assertFalse(c["keyed"])
        self.assertFalse(self.burst(r, self.T + 1.0, self.T + 7.9)[0], "our own, decoded late")
        self.assertTrue(self.burst(r, self.T + 8.5, self.T + 12.0)[0], "after our key: received")

    def test_without_sample_times_keyed_decides_as_before(self):
        r, c, heard = self.keyed_rig()
        msg = {k: v for k, v in self.MSG.items() if not k.endswith("_sample_utc")}
        self.assertEqual(r.live_burst(dict(msg, data_b64=base64.b64encode(b"x").decode()))[0], False)
        c["keyed"] = False
        r.key_state()["now"].clear()
        self.assertEqual(r.live_burst(dict(msg, data_b64=base64.b64encode(b"x").decode()))[0], True)

    def test_the_start_up_is_the_least_of_the_last_measured_on_either_path(self):
        """gale-key's played_end less what it played, or the Pi's play_start (a radio head): each order to its audio,
        the least of the last five kept; one out of range is not taken."""
        import ale_ctl
        r = self.runner(lambda r, svc, sap, data: 1)
        for audio in (0.55, 0.30, 9.0, 0.40, 0.29, 0.35, 0.33, 0.31):
            c = {"radio": "r1"}
            r.key_on(c)
            r.key_off(c, c["key_at"] + audio)
        ups = r.key_state()["startup"]["r1"]
        self.assertEqual(len(ups), gale_rx.KEY_STARTUP_KEEP)
        self.assertAlmostEqual(min(ups), 0.29, places=2)
        self.assertNotIn(9.0, [round(x, 1) for x in ups])
        self.assertEqual(gale_rx.played_start({"played_end": 110.0, "seconds": 7.7}), 110.0 - 7.7)
        self.assertIsNone(gale_rx.played_start({"exit": 0}))
        self.assertEqual(ale_ctl.Manager.audio_start(None, {"play_start": "2026-12-01T19:54:15.002Z"}),
                         ale_ctl.utc_s("2026-12-01T19:54:15.002Z"))
        self.assertEqual(ale_ctl.Manager.audio_start({"played_end": 50.0, "seconds": 2.0}, None), 48.0)

    def test_twenty_newest_first_and_seq_from_one(self):
        r = self.runner(lambda r, svc, sap, data: 1)
        for i in range(25):
            self.send(r, b"burst %d" % i)
        self.assertEqual([e["seq"] for e in r.heard], list(range(25, 5, -1)))
        self.assertEqual(r.heard[0]["sha256"], hashlib.sha256(b"burst 24").hexdigest())

    def test_boot_is_new_at_each_start_and_seq_starts_again(self):
        r = self.runner(lambda r, svc, sap, data: 1)
        boots = set()
        for _ in range(3):
            r.new_heard()  # what each start runs (Runner.__init__)
            self.assertEqual(r.heard, [])
            self.send(r)
            self.send(r)
            boots.add(r.boot)
            self.assertEqual([(e["seq"], e["boot"]) for e in r.heard], [(2, r.boot), (1, r.boot)])
            self.assertRegex(r.boot, r"^[0-9a-f]{16}$")
        self.assertEqual(len(boots), 3)


class BurstSeam(unittest.TestCase):
    """The burst is one replaceable step (stage 4 puts the 5066 node there): a fake builder in
    BURST_BUILDER is what the controller's build step runs."""

    def runner(self):
        r = object.__new__(gale_rx.Runner)
        r.lock, r.done, r.conf = threading.Lock(), [], {"waveform-mode": "600S"}
        return r

    def test_a_fake_builder_replaces_the_burst(self):
        got = []
        saved = gale_rx.BURST_BUILDER
        gale_rx.BURST_BUILDER = lambda updu, wav, conf: got.append((updu, wav, conf["waveform-mode"]))
        try:
            d = tempfile.mkdtemp(prefix="seam-")
            self.addCleanup(shutil.rmtree, d, True)
            wav, two, none = (os.path.join(d, n) for n in ("sis.wav", "two.wav", "none.wav"))

            def builds(updu, wav, conf):
                got.append((updu, wav, conf["waveform-mode"]))
                if wav != none:
                    write(wav, "RIFF " + updu.decode())
            gale_rx.BURST_BUILDER = builds
            r = self.runner()
            r.build("K-0001", b"frame", wav)
            self.assertEqual(got, [(b"frame", wav, "600S")])
            # The WAV's sha256, taken right after the build, comes back with it.
            self.assertEqual(r.done, [("burst", "K-0001", True, (wav, hashlib.sha256(b"RIFF frame").hexdigest()), None)])
            # A builder that leaves no WAV to hash: the message is rejected, never ordered unhashed.
            r.build("K-0003", b"frame", none)
            self.assertEqual(r.done[-1], ("burst", "K-0003", False, (none, None),
                                          "the burst could not be read after it was built (FileNotFoundError)"))

            def fails(updu, wav, conf):
                raise gale_rx.BurstError("no burst today")
            gale_rx.BURST_BUILDER = fails
            r.build("K-0002", b"frame", two)
            self.assertEqual(r.done[-1], ("burst", "K-0002", False, (two, None), "no burst today"))
        finally:
            gale_rx.BURST_BUILDER = saved

    def test_the_order_carries_the_sha256_or_there_is_no_order(self):
        r = self.runner()
        s = {"wav": "/x/sis.wav", "wav_sha256": "ab" * 32,
             "c": {"service": "svc-a", "channel": "N1", "control": "local", "standing": None}}
        self.assertEqual(r.keyer_order(s, {"claim": "C-0001"}),
                         {"cmd": "key", "kind": "air", "wav": "/x/sis.wav", "wav_sha256": "ab" * 32, "service": "svc-a",
                          "channel": "N1", "control": "local", "final": True, "claim": "C-0001"})
        for bad in (None, "", "ab" * 31, "AB" * 32, "zz" * 32):
            with self.assertRaises(gale_rx.BurstError, msg=repr(bad)):
                r.keyer_order(dict(s, wav_sha256=bad), {"claim": "C-0001"})

    def test_appendix_d_builder_calls_gale_tx_with_110d(self):
        self.check_builder_waveform("110d", "D7S")

    def test_appendix_c_builder_calls_gale_tx_with_110b_appc(self):
        self.check_builder_waveform("110b-appc", "C3200L")

    def check_builder_waveform(self, waveform, mode):
        with tempfile.TemporaryDirectory() as d:
            tx = os.path.join(d, "tx.py")
            write(tx, f"""
import sys
assert sys.argv[1:5] == ["--waveform", {waveform!r}, "--mode", {mode!r}]
with open(sys.argv[-1], "wb") as out:
    out.write(b"RIFF")
""", 0o644)
            wav = os.path.join(d, "burst.wav")
            gale_rx.build_burst_110a(b"frame", wav, {"gale-tx": tx, "waveform-mode": mode})
            self.assertEqual(pathlib.Path(wav).read_bytes(), b"RIFF")

    def test_the_real_builder_runs_gale_tx(self):
        d = tempfile.mkdtemp(prefix="seam-")
        self.addCleanup(shutil.rmtree, d, True)
        tx = os.path.join(d, "tx.py")
        write(tx, FAKE_GALE_TX, 0o644)
        wav = os.path.join(d, "sis-0123456789abcdef-K-00aa.wav")
        gale_rx.build_burst_110a(b"frame", wav, {"gale-tx": tx, "waveform-mode": "1200S"})
        self.assertTrue(pathlib.Path(wav).read_bytes().startswith(b"RIFF"))
        self.assertEqual(sorted(os.listdir(d)), sorted(["tx.py", os.path.basename(wav)]), "the payload is removed")
        with self.assertRaisesRegex(gale_rx.BurstError, r"exit 2"):
            gale_rx.build_burst_110a(b"FAIL", os.path.join(d, "two.wav"), {"gale-tx": tx, "waveform-mode": "600S"})




class FakeScanner:
    """ale-scan's control socket for one test (src/control_socket.h): one text line, one JSON line
    back. status answers the plan it runs, its services (read from the plan's services line) and a
    field holding a frequency, which the controller must take out. Every line is kept."""

    def __init__(self, path, plan_dir, plan=""):
        import socketserver
        self.path, self.plan_dir, self.plan, self.lines = path, plan_dir, plan, []
        # defer: as ale-scan, a plan order is taken at once and swapped in between visits (swap());
        # until then status reports the plan it runs, with plan_pending.
        self.defer, self.pending = False, None
        self.refuse_plan = False  # True: a plan order is refused, as ale-scan refuses a bad plan
        self.cues = []      # the cues it holds, in order (src/scan_cue.h): their seq is their place, from 1
        self.cycle_s = None  # status's cycle_s, when set
        # launch: the services it was started with (ale-scan --services); None takes any. A plan naming another is
        # refused in ale-scan's words (src/ale_scan.cpp load_plan). restart_flag: a file the fake systemctl makes on
        # "--user restart ale-scan.service"; at its next request the scanner starts again, with restart_launch, on the
        # plan its launcher builds from the list (the built plan in plan_dir for the list in services-on).
        self.launch, self.restart_flag, self.restart_launch, self.restarts = None, None, None, 0
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline().decode().strip()
                outer.lines.append(line)
                outer.maybe_restart()
                t = line.split()
                lacks = outer.lacks(t[1]) if t[0] == "plan" and len(t) > 1 else None
                if lacks:
                    r = {"ok": False, "error": f"plan: service {lacks} is not one this scanner was started with "
                                              "(--services)"}
                elif t[0] == "status":
                    r = {"ok": True, "state": "scan", "plan": outer.plan, "services": outer.services(),
                         "channels_khz": [12345.0], "window": 1, "channel_labels": ["X"], "links": [],
                         "plan_pending": outer.pending is not None}
                    if outer.cycle_s is not None:
                        r["cycle_s"] = outer.cycle_s
                elif t[0] == "cues":
                    since = int(t[1])
                    r = {"ok": True, "seq": len(outer.cues),
                         "cues": [dict(c, seq=i) for i, c in enumerate(outer.cues, 1) if i > since]}
                elif t[0] == "plan" and outer.refuse_plan:
                    r = {"ok": False, "error": "a made-up refusal"}
                elif t[0] == "plan":
                    if outer.defer:
                        outer.pending = t[1]
                    else:
                        outer.plan = t[1]
                    r = {"ok": True, "order": line, "plan": t[1]}
                elif t[0] == "reload-identity":
                    r = {"ok": True, "own": ["T3ST"], "own_error": None, "listen_only": False}
                else:
                    r = {"ok": True, "order": line}
                self.wfile.write(json.dumps(r).encode() + b"\n")

        class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = S(path, H)
        threading.Thread(target=self.server.serve_forever, args=(SERVER_POLL_S,), daemon=True).start()

    def plan_services(self, name):
        try:
            with open(os.path.join(self.plan_dir, name)) as f:
                return next((ln.split()[1:] for ln in f if ln.startswith("services ")), [])
        except OSError:
            return []

    def lacks(self, name):
        """The first service of plan name this scanner was not started with, or None."""
        if self.launch is None:
            return None
        return next((s for s in self.plan_services(name) if s not in self.launch), None)

    def maybe_restart(self):
        if not self.restart_flag or not os.path.exists(self.restart_flag):
            return
        os.unlink(self.restart_flag)
        self.restarts += 1
        self.launch = set(self.restart_launch) if self.restart_launch is not None else None
        try:
            with open(os.path.join(self.plan_dir, "services-on")) as f:
                on = sorted(x.strip() for x in f if x.strip())
        except OSError:
            return
        built = sorted((p for p in os.listdir(self.plan_dir) if p.startswith("scan-") and p.endswith(".plan")),
                       key=lambda p: os.path.getmtime(os.path.join(self.plan_dir, p)), reverse=True)
        self.plan = next((p for p in built if sorted(self.plan_services(p)) == on), self.plan)
        self.pending = None

    def swap(self):
        """The visit ends: the pending plan is the one run."""
        if self.pending is not None:
            self.plan, self.pending = self.pending, None

    def services(self):
        try:
            with open(os.path.join(self.plan_dir, self.plan)) as f:
                return next((ln.split()[1:] for ln in f if ln.startswith("services ")), [])
        except OSError:
            return []

    def orders(self):
        return [ln for ln in self.lines if ln != "status" and not ln.startswith("cues ")]

    def cue(self, khz, service, chars="TES", age_s=0.2):
        """A call heard: a TO word with an own address's first word, on the channel at khz."""
        self.cues.append({"unix": time.time() - age_s, "khz": khz, "window": 1, "service": service, "chars": chars})

    def close(self):
        self.server.shutdown()
        self.server.server_close()


SCAN_A = "service svc-a\nrate 8000000\nbw_khz 7000\ndwell 2.0\nwindow 7100000 7050000 7060000\n" \
         "chan 7050000 SA1 svc-a auto\nchan 7060000 SA2 svc-a\n"
SCAN_B = "rate 8000000\nbw_khz 7000\ndwell 2.0\nwindow 9100000 9050000\nchan 9050000 SB1 svc-b\n"


class ScannerUnder(Controller):
    """The scanner as the RSP2's driver under the controller (docs/station-controller.md, "The
    scanner"): scan_status and the orders, services on and off, the trim. It takes Controller's
    set-up and helpers, not its tests."""

    def setUp(self):
        super().setUp()
        self.station = os.path.join(self.d, "station")
        write(os.path.join(self.station, "plans", "a.plan"), SCAN_A)
        write(os.path.join(self.station, "plans", "b.plan"), SCAN_B)
        self.table(SVC_A, scan_plan="plans/a.plan", trim="auto_only", overflow_engine=False)
        self.table(SVC_B, scan_plan="plans/b.plan")
        self.scan_dir = os.path.join(self.station, "local", "scan")
        self.scan_sock = os.path.join(self.d, "scan.sock")
        self.scanner = FakeScanner(self.scan_sock, self.scan_dir)

    def tearDown(self):
        self.scanner.close()
        super().tearDown()

    def go(self):
        self.start(**{"scanner-socket": self.scan_sock})

    def plan_text(self):
        return pathlib.Path(self.scan_dir, self.scanner.plan).read_text()

    def turn(self, *on):
        r = self.ask({"cmd": "services_on", "on": list(on)})
        self.assertTrue(r["ok"], r)
        return r

    def test_services_off_and_on_leave_and_rejoin_the_scan(self):
        self.go()
        r = self.turn(SVC_A, SVC_B)
        self.assertEqual((r["on"], r["scanned"], r["radio"]), ([SVC_A, SVC_B], [SVC_A, SVC_B], "rsp2"))
        self.assertIn("services svc-a svc-b", self.plan_text())
        self.assertIn("local-only svc-a", self.plan_text(), "overflow_engine false")
        self.assertIn("trimmable svc-a", self.plan_text())
        r = self.turn(SVC_B)
        self.assertEqual(r["scanned"], [SVC_B])
        self.assertNotIn("SA1", self.plan_text(), "svc-a's channels left the scan")
        self.assertEqual(pathlib.Path(self.scan_dir, "services-on").read_text(), SVC_B + "\n")
        self.wait(lambda: self.ask({"cmd": "scan_status"})["services"][SVC_A]["on"] is False, "svc-a off")
        r = self.turn(SVC_A, SVC_B)
        self.assertIn("SA1", self.plan_text(), "svc-a's channels rejoined the scan")
        plans = [ln for ln in self.scanner.orders() if ln.startswith("plan ")]
        self.assertEqual(len(plans), 3, plans)
        self.stop()

    def test_off_then_on_gives_back_the_same_plan(self):
        """The kiosk walk on Gangleri: off and on both answered, and the plan after on was not the
        plan before off. The plan is named by its text, so the same list builds the same plan; and
        an on that comes while the off's plan is still pending (the scanner swaps between visits)
        is ordered, not skipped because the scanner still reports the plan from before the off."""
        self.go()
        self.turn(SVC_A, SVC_B)
        before = self.scanner.plan
        self.wait(lambda: self.ask({"cmd": "scan_status"})["receivers"][0]["scanner"].get("plan") == before,
                  "the controller has polled the plan it runs")
        self.scanner.defer = True
        off = self.turn(SVC_B)["plan"]
        self.assertNotEqual(off, before)
        self.assertEqual((self.scanner.plan, self.scanner.pending), (before, off), "the off is pending")
        on = self.turn(SVC_A, SVC_B)
        self.assertEqual(on["plan"], before, "the same list builds the same plan")
        self.assertEqual(self.scanner.pending, before, "the on is ordered over the pending off")
        self.scanner.swap()
        self.assertEqual(self.scanner.plan, before)
        self.assertEqual(sorted(self.scanner.services()), [SVC_A, SVC_B])
        # Slow toggles give back the same plan too, by name.
        self.scanner.defer = False
        self.turn(SVC_B)
        self.assertEqual(self.turn(SVC_A, SVC_B)["plan"], before)
        self.assertEqual(self.scanner.plan, before)
        self.stop()

    def test_a_refused_rebuild_puts_the_list_back_as_it_was(self):
        """A services_on whose plan the scanner refuses leaves the list as it was: the file as it
        was, or no file when there was none, whether or not the list had been read yet."""
        on_file = os.path.join(self.scan_dir, "services-on")
        self.go()
        self.assertFalse(os.path.exists(on_file))
        self.scanner.refuse_plan = True
        r = self.ask({"cmd": "services_on", "on": [SVC_B]})
        self.assertEqual(r["ok"], False, r)
        self.assertFalse(os.path.exists(on_file), "no list was there: none is left")
        self.assertTrue(self.ask({"cmd": "scan_status"})["services"][SVC_A]["on"])
        self.scanner.refuse_plan = False
        self.turn(SVC_A, SVC_B)
        before = pathlib.Path(on_file).read_text()
        self.scanner.refuse_plan = True
        r = self.ask({"cmd": "services_on", "on": [SVC_B]})
        self.assertEqual(r["ok"], False, r)
        self.assertEqual(pathlib.Path(on_file).read_text(), before)
        self.assertTrue(self.ask({"cmd": "scan_status"})["services"][SVC_A]["on"])
        self.stop()

    def test_a_service_the_scanner_was_not_started_with_is_scanned_after_its_restart(self):
        """ale-scan scans only the services it was started with (--services), and refuses a plan naming another. A
        services_on with a service whose table came after the scanner started (choice 6, 2026-12-07T21:27Z: the
        scanner never named the service turned on at the kiosk, and nothing said why) logs the refusal with the
        scanner's reason, keeps the list, and restarts the scanner, which then scans it."""
        unit, words = "ale-scan.service", "is not one this scanner was started with"
        calls, flag = os.path.join(self.d, "systemctl-calls"), os.path.join(self.d, "scanner-restarted")
        ctl = os.path.join(self.d, "bin", "systemctl")
        write(ctl, f"#!/bin/sh\necho \"$*\" >> {calls}\n"
                   f"[ \"$*\" = \"--user restart {unit}\" ] && touch {flag}\nexit 0\n", 0o755)
        self.env["GALE_RX_SYSTEMCTL"] = ctl
        self.scanner.launch, self.scanner.restart_flag = {SVC_A}, flag
        self.scanner.restart_launch = {SVC_A, SVC_B}   # its launcher starts it with every worked table
        self.go()
        self.turn(SVC_A)
        self.assertEqual(self.scanner.services(), [SVC_A])
        r = self.turn(SVC_A, SVC_B)
        self.assertEqual(r["scanned"], [SVC_A, SVC_B], r)
        self.assertIn("restarted", r["why"])
        self.wait(lambda: sorted(self.scanner.services()) == [SVC_A, SVC_B], "the restarted scanner scans svc-b")
        self.assertEqual(self.scanner.restarts, 1)
        self.wait(lambda: sorted(self.ask({"cmd": "scan_status"})["receivers"][0]["scanner"].get("services") or [])
                  == [SVC_A, SVC_B], "scan_status names svc-b")
        self.assertEqual(pathlib.Path(self.scan_dir, "services-on").read_text(), f"{SVC_A}\n{SVC_B}\n",
                         "the list is kept, not put back")
        ev = self.log_events()
        refused = [e for e in ev if e["event"] == "scan-plan-refused"]
        self.assertEqual(len(refused), 1, refused)
        self.assertIn(words, refused[0]["error"])
        self.assertEqual([e["ok"] for e in ev if e["event"] == "scanner-restart"], [True])
        with open(calls) as f:
            self.assertIn(f"--user restart {unit}", f.read())
        out, err = self.stop()
        self.assertIn("scan-plan-refused error=plan: service svc-b is not one this scanner was started with", err)

    def test_a_refusal_that_a_restart_cannot_mend_is_logged_and_not_restarted(self):
        import scan_driver
        self.go()
        self.scanner.refuse_plan = True
        r = self.ask({"cmd": "services_on", "on": [SVC_B]})
        self.assertEqual((r["ok"], r["reason"]), (False, "a made-up refusal"))
        ev = self.log_events()
        self.assertEqual([e["error"] for e in ev if e["event"] == "scan-plan-refused"], ["a made-up refusal"])
        self.assertEqual([e for e in ev if e["event"] == "scanner-restart"], [])
        self.assertFalse(scan_driver.restarts_for("a made-up refusal"))
        self.stop()

    def test_the_scanner_s_refusal_words_are_ale_scan_s(self):
        """scan_driver.NOT_STARTED_WITH is matched against ale-scan's refusal: it must stay in its source."""
        import scan_driver
        with open(os.path.join(REPO, "src", "ale_scan.cpp")) as f:
            self.assertIn(scan_driver.NOT_STARTED_WITH + " (--services)", f.read())

    def test_services_on_refusals(self):
        self.go()
        for on, why in (([], "at least one service must be scanned"), (["nope"], "no table for service `nope`"),
                        ("svc-a", "on is a list of service names")):
            r = self.ask({"cmd": "services_on", "on": on})
            self.assertEqual((r["ok"], r["reason"]), (False, why), on)
        t = service_table(SVC_B, **SERVICES[SVC_B])
        self.assertTrue(t["worked"])
        self.assertEqual(self.scanner.orders(), [])
        self.stop()

    def test_status_names_the_receiver_and_carries_no_frequency(self):
        self.go()
        self.turn(SVC_A)
        self.wait(lambda: (self.ask({"cmd": "scan_status"})["receivers"][0]["scanner"] or {}).get("plan"), "a poll")
        st = self.ask({"cmd": "scan_status"})
        rx = st["receivers"][0]
        self.assertEqual((rx["radio"], rx["driver"], rx["reachable"], rx["services"]), ("rsp2", "ale-scan", True, [SVC_A]))
        self.assertNotIn("channels_khz", rx["scanner"])
        self.assertEqual(st["services"][SVC_A], {"worked": True, "on": True, "scanned": True, "why": "", "trim": "off"})
        self.assertEqual(st["services"][SVC_B]["on"], False)
        rsp2 = next(r for r in self.status()["radios"] if r["radio"] == "rsp2")
        self.assertEqual(rsp2["services"], [SVC_A])
        self.stop()

    def test_hold_release_record_by_plan_or_channel(self):
        self.go()
        self.turn(SVC_A, SVC_B)
        self.wait(lambda: SVC_B in self.ask({"cmd": "scan_status"})["receivers"][0]["services"], "a poll")
        plan = self.scanner.plan
        r = self.ask({"cmd": "scan_hold", "plan": "old.plan", "window": 1})
        self.assertEqual((r["ok"], r["reason"]), (False, "plan old.plan is not scanned now"))
        r = self.ask({"cmd": "scan_hold", "plan": plan, "window": 2, "seconds": 30})
        self.assertEqual((r["ok"], r["window"], r["radio"]), (True, 2, "rsp2"), r)
        r = self.ask({"cmd": "scan_hold", "channel": "SB1", "service": SVC_B})
        self.assertEqual((r["ok"], r["window"], r["seconds"]), (True, 2, 600), r)
        r = self.ask({"cmd": "scan_hold", "channel": "SB1", "service": SVC_A})
        self.assertEqual(r["reason"], "channel `SB1` is a svc-b channel, not svc-a")
        r = self.ask({"cmd": "scan_record", "channel": "SA2", "service": SVC_A, "seconds": 60})
        self.assertEqual((r["ok"], r["channel"]), (True, "SA2"), r)
        r = self.ask({"cmd": "scan_record", "channel": "SA2", "service": SVC_A, "seconds": 901})
        self.assertFalse(r["ok"])
        r = self.ask({"cmd": "scan_release"})
        self.assertEqual(r["released"], ["rsp2"])
        self.assertEqual([ln for ln in self.scanner.orders() if not ln.startswith("plan ")],
                         ["hold 2 30", "hold 2 600", "record SA2 60", "release"])
        self.stop()

    def test_trim_is_the_tables_and_built_into_the_plan(self):
        self.go()
        self.turn(SVC_A, SVC_B)
        r = self.ask({"cmd": "scan_trim", "service": SVC_B, "on": True})
        self.assertEqual((r["ok"], r["reason"]), (False, "service svc-b has no trim"))
        r = self.ask({"cmd": "scan_trim", "service": SVC_A, "on": True})
        self.assertEqual((r["ok"], r["trim_active"]), (True, True), r)
        self.assertIn("SA1", self.plan_text())
        self.assertNotIn("SA2", self.plan_text(), "only svc-a's auto channels")
        self.assertIn("SB1", self.plan_text(), "svc-b untouched")
        r = self.ask({"cmd": "scan_trim", "service": SVC_A, "on": False})
        self.assertIn("SA2", self.plan_text())
        self.stop()

    def test_identity_is_the_services(self):
        self.go()
        r = self.ask({"cmd": "scan_identity", "service": SVC_A})
        self.assertEqual((r["ok"], r["own"], r["service"]), (True, ["T3ST"], SVC_A), r)
        self.assertEqual(self.scanner.orders(), ["reload-identity"])
        self.stop()

    def test_scanner_not_answering_is_said(self):
        self.scanner.close()
        os.unlink(self.scan_sock)
        self.go()
        self.wait(lambda: self.ask({"cmd": "scan_status"})["receivers"][0]["polled_at"], "a poll")
        rx = self.ask({"cmd": "scan_status"})["receivers"][0]
        self.assertFalse(rx["reachable"])
        self.assertIn("no scanner socket", rx["why"])
        # The list is kept for the scanner's start (its launcher builds the same scan set), not refused:
        # the core says it at its own start, which may come before the scanner's.
        r = self.ask({"cmd": "services_on", "on": [SVC_A]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["scanned"], [])
        self.assertIn("did not answer", r["why"])
        self.assertIn("it scans this when it starts", r["why"])
        self.assertEqual(pathlib.Path(self.scan_dir, "services-on").read_text(), SVC_A + "\n")
        r = self.ask({"cmd": "services_on", "on": []})
        self.assertFalse(r["ok"])          # a list no table allows is still refused, scanner or not
        self.scanner = FakeScanner(self.scan_sock + ".x", self.scan_dir)
        self.stop()


class ServicesOnWithoutScanner(Controller):
    """services_on is the controller's own request (docs/station-controller.md, "The scanner"): a
    station with no row driven by ale-scan, as Har is, keeps the list and its receive schedule
    follows it. With a scanner the rescan is still handed on (ScannerUnder)."""

    def setUp(self):
        super().setUp()
        self.station = os.path.join(self.d, "station")
        self.scan_dir = os.path.join(self.station, "local", "scan")
        t = json.loads(pathlib.Path(self.radio_table).read_text())
        t["radios"] = [r for r in t["radios"] if r["driver"] != "ale-scan"]
        write(self.radio_table, json.dumps(t), 0o644)
        self.table(SVC_A)
        self.table(SVC_B)

    def test_a_station_with_no_scanner_keeps_the_list_and_the_schedule_follows_it(self):
        self.start()
        self.assertEqual([r["radio"] for r in self.status()["radios"]], ["ft897d"])
        r = self.ask({"cmd": "services_on", "on": [SVC_B]})
        self.assertEqual((r["ok"], r["on"], r["scanned"], r["radio"], r["plan"]), (True, [SVC_B], [], None, None), r)
        self.assertIn("no scanner is fitted", r["why"])
        self.assertEqual(pathlib.Path(self.scan_dir, "services-on").read_text(), SVC_B + "\n")
        st = self.ask({"cmd": "scan_status"})
        self.assertEqual((st["services"][SVC_A]["on"], st["services"][SVC_B]["on"]), (False, True))
        # The schedule's net of SVC_A is now refused: the radio is parked, not tuned to it.
        self.wait(lambda: self.ask({"cmd": "status"}).get("target", {}).get("kind") != "net"
                  or self.ask({"cmd": "status"}).get("target", {}).get("service") != SVC_A, "the list taken")
        self.turn_back = self.ask({"cmd": "services_on", "on": [SVC_A, SVC_B]})
        self.assertTrue(self.turn_back["ok"], self.turn_back)
        self.assertEqual(pathlib.Path(self.scan_dir, "services-on").read_text(), SVC_A + "\n" + SVC_B + "\n")
        self.stop()

    def test_a_service_with_no_schedule_sets_the_receive_dial_from_its_park_channel(self):
        """Station-controller.md, "Services on and off": no schedule, no claim: the park channel
        of the first service on, from the channel table of record, is where the radio is tuned,
        and it moves when the list does. park.txt is neither read nor written."""
        write(os.path.join(self.remote, "greybeard-ale/local/net_schedule.txt"), "")
        cdir = os.path.join(self.d, "channels")
        os.makedirs(cdir)
        os.chmod(cdir, 0o755)
        for svc, label, hz in ((SVC_A, "P1", PARK_HZ), (SVC_B, "Q1", NET2_HZ)):
            self.table(svc, schedule_source=None, park_channel=label)
            rows = [{"label": label, "dial_hz": hz, "mode": "USB"}]
            write(os.path.join(cdir, svc + ".json"), json.dumps({"version": 1, "service": svc, "channels": rows}), 0o644)
        self.start(until=lambda: self.radio.freq == PARK_HZ, **{"channels-dir": cdir})
        self.assertEqual(self.ask({"cmd": "services_on", "on": [SVC_B]})["ok"], True)
        self.wait(lambda: self.radio.freq == NET2_HZ, "the radio on the other service's park channel")
        self.assertEqual(self.ask({"cmd": "services_on", "on": [SVC_A, SVC_B]})["ok"], True)
        self.wait(lambda: self.radio.freq == PARK_HZ, "the radio back on the first service's park channel")
        self.stop()
        self.assertFalse(os.path.exists(os.path.join(self.priv, "park.txt")))

    def test_a_station_with_no_schedule_logs_it_once_and_never_calls_it_missing(self):
        """Station-controller.md, "A station with no schedule": every service has a null
        schedule_source, so no schedule copy is read or refreshed, and nothing says "missing"."""
        write(os.path.join(self.remote, "greybeard-ale/local/net_schedule.txt"), "")
        for svc in (SVC_A, SVC_B):
            self.table(svc, schedule_source=None)
        self.start()
        self.proc.send_signal(signal.SIGHUP)  # a refresh order is not taken either
        time.sleep(2)
        self.stop()
        names = [e["event"] for e in self.log_events()]
        self.assertEqual(names.count("schedule-not-used"), 1, names)
        for bad in ("schedule-missing", "SCHEDULE-REFUSED", "schedule-refresh-start", "schedule-refresh-done"):
            self.assertNotIn(bad, names)
        self.assertNotIn("schedule-loaded", names)

    def test_a_station_with_a_schedule_source_still_refreshes_it(self):
        self.start()
        self.proc.send_signal(signal.SIGHUP)
        self.wait(lambda: "schedule-refresh-done" in [e["event"] for e in self.log_events()], "a refresh")
        self.stop()
        names = [e["event"] for e in self.log_events()]
        self.assertNotIn("schedule-not-used", names)
        self.assertIn("schedule-loaded", names)

    def test_refusals_are_as_before(self):
        self.start()
        for on, why in (([], "at least one service must be scanned"), (["nope"], "no table for service `nope`"),
                        ("svc-a", "on is a list of service names")):
            r = self.ask({"cmd": "services_on", "on": on})
            self.assertEqual((r["ok"], r["reason"]), (False, why), on)
        self.assertFalse(os.path.exists(os.path.join(self.scan_dir, "services-on")))
        self.stop()


class ChannelTableOfRecord(Controller):
    """With a channels directory the controller reads the channel table of record (tools/channels.py)
    once at start and never the core's plan (docs/station-controller.md, "The channel table")."""

    def test_tuned_from_the_table_of_record(self):
        cdir = os.path.join(self.d, "channels")
        os.makedirs(cdir)
        os.chmod(cdir, 0o755)
        rows = [{"label": n, "dial_hz": hz, "mode": "USB"} for n, hz, svc in BASE_ROWS if svc == SVC_A]
        write(os.path.join(cdir, SVC_A + ".json"), json.dumps({"version": 1, "service": SVC_A, "channels": rows}), 0o644)
        write(self.core_plan, "PNA CHANNEL PLAN 1\n")          # the core's plan names no channel now
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"channels-dir": cdir})
        self.assertEqual(self.status()["send_channel"][SVC_A], "N1")
        self.stop()
        text = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assertIn("channel table of record", text)
        self.assertNotIn("CHANNEL-TABLE-FROM-CORE-PLAN", text)

    def test_without_it_the_core_plan_for_one_release(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        self.stop()
        self.assertIn("CHANNEL-TABLE-FROM-CORE-PLAN", pathlib.Path(self.priv, "gale-rx.log").read_text())


NEW_HZ = NET2_HZ + 2000  # a made-up dial a reload adds


class ChannelsReload(Controller):
    """The channel table's view and reload (docs/station-controller.md, "The view and the reload"):
    the operator's order through the core, no root step, no dial in any reply or log line."""

    def setUp(self):
        super().setUp()
        self.cdir = os.path.join(self.d, "channels")
        os.makedirs(self.cdir)
        os.chmod(self.cdir, 0o755)
        self.names = os.path.join(self.d, "names.plan")
        write(self.core_plan, "PNA CHANNEL PLAN 1\n")  # the core's plan names no channel now

    def rows(self, rows, svc=SVC_A, raw=None):
        write(os.path.join(self.cdir, svc + ".json"),
              raw if raw is not None else json.dumps({"version": 1, "service": svc, "channels": rows}), 0o644)

    def base(self):
        return [{"label": n, "dial_hz": hz, "mode": "USB"} for n, hz, svc in BASE_ROWS if svc == SVC_A]

    def start_record(self, **conf):
        self.start(until=lambda: self.radio.freq == NET_HZ,
                   **{"channels-dir": self.cdir, "names-file": self.names, **conf})

    def assert_no_dial(self, *replies):
        for r in replies:
            text = json.dumps(r)
            self.assertNotIn("dial_hz", text)
            self.assert_no_frequency([("reply", text)])
            self.assertNotIn(str(NEW_HZ), text)

    def test_view_is_every_row_by_label_service_and_mode(self):
        rows = self.base()
        rows[0]["use"], rows[0]["ant_tx"] = "NET", 2
        rows.append({"label": "L1", "dial_hz": NEW_HZ, "mode": "LSB"})
        self.rows(rows)
        self.start_record()
        v = self.ask({"cmd": "channels"})
        self.assertEqual((v["ok"], v["record"], v["from"], v["count"], v["refused"]),
                         (True, "table of record", "start", 6, []))
        self.assertEqual([(r["label"], r["service"], r["mode"], r["tuned"]) for r in v["channels"]],
                         [("A", SVC_A, "USB", True), ("B", SVC_A, "USB", True), ("N1", SVC_A, "USB", True),
                          ("N2", SVC_A, "USB", True), ("P1", SVC_A, "USB", True), ("L1", SVC_A, "LSB", False)])
        self.assertEqual((v["channels"][0]["use"], v["channels"][0]["ant_tx"]), ("NET", 2))
        self.assertEqual((v["names_file"]["rows"], v["names_file"]["left_out"]), (5, 0), "USB rows only")
        self.assert_no_dial(v)
        st = os.stat(self.names)
        self.assertEqual(st.st_mode & 0o777, 0o600)
        lines = pathlib.Path(self.names).read_text().splitlines()[1:]
        self.assertEqual(lines[2], f"chan {NET_HZ} N1 {SVC_A}", "the core's chan line form")
        self.stop()
        self.assert_no_frequency([("log", pathlib.Path(self.priv, "gale-rx.log").read_text())])

    def test_reload_puts_the_new_table_in_force_and_rewrites_the_names_file(self):
        self.rows(self.base())
        self.start_record()
        rows = [r for r in self.base() if r["label"] != "B"]
        rows[2]["use"] = "SCAN"  # N2
        rows.append({"label": "C", "dial_hz": NEW_HZ, "mode": "USB"})
        self.rows(rows)
        c = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 120})
        self.assertTrue(c["granted"], c)
        r = self.ask({"cmd": "channels_reload"})
        self.assertEqual(r, {"ok": False, "reason": "a claim is held or a send waits: reload when the radios are free"})
        self.assertEqual(self.ask({"cmd": "channels"})["count"], 5, "the table in force is kept")
        self.ask({"cmd": "release", "claim": c["claim"]})
        self.wait(lambda: self.ft897()["claim"] is None, "the release")
        r = self.ask({"cmd": "channels_reload"})
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["from"], r["count"]), ("reload", 5))
        self.assertEqual(r["changed"], {"added": [{"label": "C", "service": SVC_A}],
                                        "removed": [{"label": "B", "service": SVC_A}],
                                        "changed": [{"label": "N2", "service": SVC_A}]})
        self.assertIn("scan", r)
        self.assert_no_dial(r, self.ask({"cmd": "channels"}))
        text = pathlib.Path(self.names).read_text()
        self.assertIn(f"chan {NEW_HZ} C {SVC_A}", text)
        self.assertNotIn(" B ", text)
        # In force: the new row tunes, the removed one is not in the table.
        c = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 120})
        self.assertTrue(c["granted"], c)
        self.assertEqual(self.ask({"cmd": "tune", "claim": c["claim"], "service": SVC_A, "channel": "C"}),
                         {"ok": True, "channel": "C", "service": SVC_A})
        self.assertEqual(self.radio.freq, NEW_HZ)
        t = self.ask({"cmd": "tune", "claim": c["claim"], "service": SVC_A, "channel": "B"})
        self.assertEqual((t["ok"], t["reason"]), (False, "channel `B` is not in the channel table"))
        self.ask({"cmd": "release", "claim": c["claim"]})
        self.stop()
        log = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assertIn("CHANNEL-TABLE-RELOAD-REFUSED", log)
        self.assertNotIn(str(NEW_HZ), log)
        self.assert_no_frequency([("log", log)])

    def test_reload_reports_follow_on_metadata_changes_without_a_dial(self):
        self.rows(self.base())
        self.start_record()
        rows = self.base()
        rows[0].update(ale_net="bench", ale_role="calling")
        self.rows(rows)
        result = self.ask({"cmd": "channels_reload"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["changed"]["changed"], [{"label": rows[0]["label"], "service": SVC_A}])
        self.assert_no_dial(result)
        self.stop()

    def test_a_refused_file_refuses_the_reload_whole(self):
        self.rows(self.base())
        self.rows([], svc=SVC_B, raw=json.dumps({"version": 1, "service": SVC_B, "channels": []}))
        self.start_record()
        before = pathlib.Path(self.names).read_text()
        self.rows(None, svc=SVC_B, raw="{not json")
        self.rows([r for r in self.base() if r["label"] != "A"])
        r = self.ask({"cmd": "channels_reload"})
        self.assertEqual((r["ok"], r["reason"]),
                         (False, "the reload is refused whole: a file is refused; the table in force is kept"))
        self.assertEqual(r["refused"], [{"file": SVC_B + ".json", "why": "not a JSON object"}])
        v = self.ask({"cmd": "channels"})
        self.assertEqual((v["from"], v["count"]), ("start", 5), "the table in force is kept")
        self.assertEqual(pathlib.Path(self.names).read_text(), before, "the naming file is kept")
        self.stop()

    def test_a_file_only_root_may_write_is_still_the_rule_at_reload(self):
        self.rows(self.base())
        self.start_record()
        self.rows(self.base())
        os.chmod(os.path.join(self.cdir, SVC_A + ".json"), 0o666)
        r = self.ask({"cmd": "channels_reload"})
        self.assertFalse(r["ok"])
        self.assertEqual([x["file"] for x in r["refused"]], [SVC_A + ".json"])
        self.assertEqual(self.ask({"cmd": "channels"})["count"], 5)
        self.stop()

    def test_without_the_directory_nothing_to_reload(self):
        write(self.core_plan, plan_rows(BASE_ROWS))  # the stage 1 fallback tunes from the core's plan
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"channels-dir": os.path.join(self.d, "none"),
                                                              "names-file": self.names})
        v = self.ask({"cmd": "channels"})
        self.assertEqual((v["record"], v["channels"], v["names_file"]), ("none", [], None))
        r = self.ask({"cmd": "channels_reload"})
        self.assertEqual(r, {"ok": False, "reason": "no channel table of record (channels-dir): nothing to reload"})
        self.assertFalse(os.path.exists(self.names), "no naming file without the table of record")
        self.stop()

    def test_no_names_file_setting_writes_none(self):
        self.rows(self.base())
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"channels-dir": self.cdir})
        v = self.ask({"cmd": "channels"})
        self.assertEqual((v["names_file"], v["names_why"]), (None, "names-file is not set"))
        self.assertTrue(self.ask({"cmd": "channels_reload"})["ok"])
        self.assertFalse(os.path.exists(self.names))
        self.stop()


for _n in [n for n in vars(Controller) if n.startswith("test_")]:
    setattr(ChannelsReload, _n, None)
for _n in [n for n in vars(Controller) if n.startswith("test_")]:
    setattr(ChannelTableOfRecord, _n, None)
for _n in [n for n in vars(Controller) if n.startswith("test_")]:
    setattr(ServicesOnWithoutScanner, _n, None)
for _n in [n for n in vars(Controller) if n.startswith("test_")]:
    setattr(ScannerUnder, _n, None)  # Controller's own tests run once, under Controller

class ClaimRecovery(unittest.TestCase):
    """#204: the loop owns grants and the queue, workers only return completions."""

    def setUp(self):
        from unittest import mock
        self.mock = mock
        r = self.r = object.__new__(gale_rx.Runner)
        r.conf = dict(gale_rx.DEFAULTS, **{"claim-max-s": "10"})
        r.clock = types.SimpleNamespace(now=lambda: datetime.datetime(2026, 12, 12, tzinfo=datetime.timezone.utc))
        r.lock, r.done, r.later = threading.Lock(), [], []
        r.claims, r.line, r.sends, r.seq = {}, [], {}, 0
        r.dropped_builds = set()
        r.step = r.ale = r.sis_ask_at = r.sched_deferred = None
        r.log, r.reply, r.sis = mock.Mock(), mock.Mock(), mock.Mock()
        r.remove_spool, r.send_steps = mock.Mock(), mock.Mock()
        r.cat_radio, r.slot_claim = lambda: "rx", lambda radio: None
        r.radios = {"rx": {"driver": gale_rx.RADIO_DRIVER}}
        r.cat, r.cat_stopped, r.others = object(), False, {}
        r.service_table = lambda req: {"service": "svc", "transmit": True, "priority": {"operator": 1}}
        r.channel_of = lambda svc, label: ({"label": label, "mode": gale_rx.DEFAULT_MODE}, None)
        r.pick_radio = lambda row: ("rx", None)
        r.table_refusal = lambda *args: None
        r.claim_tune = lambda *args: None
        clock = mock.patch.object(gale_rx.time, "monotonic", return_value=100)
        self.mono = clock.start()
        self.addCleanup(clock.stop)
        guard = mock.patch.object(gale_rx, "keyer_guard", return_value=None)
        guard.start()
        self.addCleanup(guard.stop)

    def claim(self, owner, send=None):
        return self.r.add_claim("rx", owner, "svc", "operator", 1, 10, send is None, send=send)

    def prepare(self):
        return self.r.req_step_prepare({"step": next(iter(gale_rx.STEP_KEYS)), "channel": "A"})

    def test_completion_cannot_grant_an_expired_waiter(self):
        r = self.r
        tag, _, _, shape = self.prepare()
        c = self.claim("send", "K-old")
        r.sends["K-old"] = dict(send="K-old", claim=c["claim"], state="waiting", deadline=105, ttd=None,
                                entry={"send": "K-old"}, cid=1, req={}, c={"kind": "operator"}, wav="old.wav")
        next_owner = self.claim("next")
        rep, release = shape({"ok": False})
        r.done.append((tag, release, True, rep, None))
        self.mono.return_value = 106
        r.poll_controller(106)
        r.send_steps.assert_not_called()
        r.sis.answer.assert_called_once_with(1, {}, (gale_rx.sis.UD_REJ_UNKNOWN, "the radio was not free"))
        self.assertEqual((r.done, r.line, r.sends, r.step), ([], [], {}, None))
        self.assertIs(r.claims["rx"], next_owner)

    def test_expiry_then_late_prepare_cannot_release_reused_claim_id(self):
        r = self.r
        with self.mock.patch.object(os, "urandom", return_value=b"ab"):
            tag, _, _, shape = self.prepare()
            self.mono.return_value = 111
            r.poll_controller(111)
            self.assertEqual((r.claims, r.step), ({}, None))
            self.prepare()
        current, step = r.claims["rx"], r.step
        rep, release = shape({"ok": False})
        r.done.append((tag, release, True, rep, None))
        r.poll_controller(112)
        self.assertIs(r.claims.get("rx"), current)
        self.assertIs(r.step, step)
        self.assertEqual(r.req_step_cancel({}), {"ok": True, "released": True})
        self.assertEqual((r.claims, r.step), ({}, None))

    def test_cancelled_build_keeps_its_id_until_completion(self):
        r = self.r
        sid = r.new_id("K")
        r.sends[sid] = dict(send=sid, cid=1, claim=None, state="building", c={"kind": "operator"})
        r.sis_dropped(1)
        self.assertEqual((r.claims, r.sends), ({}, {}))
        old = bytes.fromhex(sid[2:])
        with self.mock.patch.object(os, "urandom", side_effect=[old, bytes(b ^ 1 for b in old)]):
            new = r.new_id("K")
        job = r.sends[new] = dict(send=new, cid=2, claim=None, state="building", c={"kind": "operator"},
                                  wav="new.wav", entry={"send": new}, req={})
        r.done.append(("burst", sid, False, ("old.wav", None), "cancelled"))
        r.poll_controller(101)
        self.assertIs(r.sends.get(new), job)
        r.sis.answer.assert_not_called()
        r.remove_spool.assert_called_once_with("old.wav")
        self.assertFalse(r.dropped_builds)
        self.assertEqual(r.claims, {})

    def test_tuner_child_exit_answers_only_the_current_owner(self):
        r = self.r
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                c = self.claim("first")
                r.tuner_child, r.tuner_pending = self.mock.Mock(), None
                r.tuner_child.poll.side_effect = [None, None, 0]
                tag, check, wait, late = r.req_tune({"claim": c["claim"], "channel": "A"})
                self.assertEqual(tag, "later")
                r.later.append(("client", check, 100 + wait, late))
                r.poll_controller(101)
                r.reply.assert_not_called()
                if cancel:
                    r.req_release(c)
                    c = self.claim("next")
                r.poll_controller(102)
                self.assertIsNone(r.tuner_child)
                self.assertEqual(r.later, [])
                r.reply.assert_called_once()
                self.assertIs(r.reply.call_args.args[1]["ok"], not cancel)
                self.assertIs(r.claims["rx"], c)
                r.req_release(c)
                r.reply.reset_mock()

    def test_adopted_unit_finishes_then_only_unfinished_recording_runs(self):
        r = self.r
        owner = self.claim("listener")
        r.pdir = r.buffer_root = tempfile.mkdtemp(prefix="gale-rx-recovery-")
        self.addCleanup(shutil.rmtree, r.pdir, True)
        r.tables, r.recover, r.gap_requeued = {}, set(), set()
        r.decode_q, r.tries, r.retry_at = [], {}, {}
        r.scan = r.frozen = r.decoder = r.decoder_unit = r.decoding = None
        r.unit_ok, r.backlog, r.unit_wait, r.queue_log_next = True, False, 0, 200
        r.defer = lambda mono: False
        r.start_unit = self.mock.Mock(return_value=True)
        unit = r.conf["decode-unit"] = "fake-decode"
        first, second = [os.path.join(r.pdir, "2026-12-12", name) for name in ("a.flac", "b.flac")]
        for path in (first, second):
            write(path, "F")
            write(path[:-5] + ".json", json.dumps({"closed": path == first, "kind": "net"}))
        with self.mock.patch.object(gale_rx, "unit_freezer", return_value="frozen"), \
                self.mock.patch.object(gale_rx, "unit_freeze", return_value=True) as thaw, \
                self.mock.patch.object(gale_rx, "unit_state", side_effect=["running", "running", "gone", "gone"]), \
                self.mock.patch.object(gale_rx, "systemd_bin", return_value="fake"):
            r.adopt_decoder()
            r.queue_undecoded()
            self.mono.return_value = r.unit_next
            r.poll_decoder()
            thaw.assert_called_once_with(unit, False)
            self.assertEqual((r.decoder_unit, r.decoding), (unit, None))
            self.assertEqual(r.decode_q, [(0, first), (0, second)])
            r.start_unit.assert_not_called()
            write(first[:-5] + ".results.json", "{}")
            self.mono.return_value = r.unit_next
            r.poll_decoder()
            self.assertEqual(r.start_unit.call_args.args[1][-2:], ["--recover", second])
            self.assertEqual((r.decoder_unit, r.decoding, r.decode_q), (unit, (0, second), []))
            write(second[:-5] + ".results.json", "{}")
            self.mono.return_value = r.unit_next
            r.poll_decoder()
            r.start_unit.assert_called_once()
            self.assertEqual((r.decoder_unit, r.decoding, r.decode_q), (None, None, []))
            self.assertIs(r.claims["rx"], owner)


class WwvHold(unittest.TestCase):
    """Gangleri 2026-11-29: a park decode running through the scanner's WWV clock block starved its
    reader, and the block dropped its ALE channels for 11 min. While the scanner's status says
    "wwv", no decode starts and a running decode unit is frozen; it is thawed when the block ends,
    after WWV_HOLD_MAX_S, and at gale-rx's own start (simulated scanner status, fake systemctl)."""

    class Scan:
        def __init__(self):
            self.last, self.reachable = {"ok": True, "state": "scan"}, True

        def snapshot(self):
            return dict(self.last), self.reachable, "", 0.0, 0.0

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="wwvhold.", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.state = os.path.join(self.d, "freezer")
        self.calls = os.path.join(self.d, "calls")
        write(self.state, "running\n")
        ctl = os.path.join(self.d, "systemctl")
        write(ctl, "#!/bin/sh\n"
                   f"echo \"$*\" >> {self.calls}\n"
                   "case \"$*\" in\n"
                   f"  *FreezerState*) cat {self.state};;\n"
                   "  *ActiveState*) echo active;;\n"
                   f"  *' freeze '*) echo frozen > {self.state};;\n"
                   f"  *' thaw '*) echo running > {self.state};;\n"
                   "  *) exit 1;;\n"
                   "esac\n", 0o755)
        old_fakes, old_env = gale_rx.FAKES, os.environ.get("GALE_RX_SYSTEMCTL")
        gale_rx.FAKES = True
        os.environ["GALE_RX_SYSTEMCTL"] = ctl

        def restore():
            gale_rx.FAKES = old_fakes
            os.environ.pop("GALE_RX_SYSTEMCTL") if old_env is None else os.environ.__setitem__("GALE_RX_SYSTEMCTL", old_env)
        self.addCleanup(restore)
        r = self.r = object.__new__(gale_rx.Runner)
        r.conf = dict(gale_rx.DEFAULTS)
        self.events = []
        r.log = lambda event, **kw: self.events.append(dict(kw, event=event))
        r.scan = self.Scan()
        r.decoder, r.decoder_unit = None, "gale-rx-decode"
        r.wwv_since, r.frozen, r.not_frozen_logged = None, None, False
        r.freeze_ok, r.freeze_next, r.thaw_next = False, 0.0, 0.0
        r.deferred, r.defer_next, r.lag_logged = None, 0.0, None
        r.unit_next = 0.0
        r.decode_q = []

    def ev(self, name):
        return [e for e in self.events if e["event"] == name]

    def freezer(self):
        with open(self.state) as f:
            return f.read().strip()

    def test_a_block_freezes_the_running_decode_and_holds_the_next_until_it_ends(self):
        r, mono = self.r, 1000.0
        r.wwv_hold(mono)
        self.assertFalse(r.defer(mono))
        self.assertEqual(self.events, [])
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono + 1)
        self.assertEqual(self.freezer(), "frozen")
        self.assertEqual(self.ev("decode-frozen"), [{"event": "decode-frozen", "decode_unit": "gale-rx-decode",
                                                     "why_code": "scanner-wwv", "ok": True}])
        self.assertTrue(r.defer(mono + 2))
        self.assertEqual(self.ev("decode-deferred")[0]["why_code"], "scanner-wwv")
        r.wwv_hold(mono + 3)  # frozen once, not again
        self.assertEqual(len(self.ev("decode-frozen")), 1)
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono + 600)
        self.assertEqual(self.freezer(), "running")
        self.assertEqual(self.ev("decode-thawed"), [{"event": "decode-thawed", "decode_unit": "gale-rx-decode",
                                                     "why_code": "block-ended", "ok": True}])
        self.assertFalse(r.defer(mono + 601))  # at once, not after defer-check-s
        self.assertEqual(len(self.ev("decode-resumed")), 1)

    def test_the_hold_ends_after_its_cap_and_never_for_a_silent_scanner(self):
        r, mono = self.r, 1000.0
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono)
        self.assertEqual(self.freezer(), "frozen")
        r.wwv_hold(mono + gale_rx.WWV_HOLD_MAX_S + 1)
        self.assertEqual(self.freezer(), "running")
        self.assertEqual(self.ev("decode-thawed")[0]["why_code"], "hold-max")
        self.assertFalse(r.defer(mono + gale_rx.WWV_HOLD_MAX_S + 2))
        r.wwv_hold(mono + gale_rx.WWV_HOLD_MAX_S + 3)
        self.assertEqual(len(self.ev("decode-frozen")), 1)  # not frozen again in the same block
        # A scanner that stops answering holds nothing: its last "wwv" is not believed.
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono + 4000)
        r.scan.last["state"], r.scan.reachable = "wwv", False
        r.wwv_hold(mono + 4001)
        self.assertFalse(r.defer(mono + 4002))
        self.assertEqual(self.freezer(), "running")

    def test_no_decode_running_freezes_nothing_but_the_start_still_waits(self):
        r, mono = self.r, 1000.0
        r.decoder_unit = None
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono)
        self.assertTrue(r.defer(mono))
        self.assertEqual(self.ev("decode-frozen"), [])
        self.assertFalse(os.path.exists(self.calls) and "freeze" in pathlib.Path(self.calls).read_text())

    def test_gale_rx_start_thaws_a_decode_left_frozen(self):
        r = self.r
        r.decoder_unit = None
        write(self.state, "frozen\n")
        r.adopt_decoder()
        self.assertEqual(self.freezer(), "running")
        self.assertEqual(self.ev("decode-thawed"), [{"event": "decode-thawed", "decode_unit": "gale-rx-decode",
                                                     "why_code": "gale-rx-start", "ok": True}])
        self.assertEqual(r.decoder_unit, "gale-rx-decode")  # and adopted, as before
        # One that is not frozen is left alone.
        self.events.clear()
        r.decoder_unit = None
        r.adopt_decoder()
        self.assertEqual(self.ev("decode-thawed"), [])

    # -- #41: a freeze or thaw that systemctl fails or does not answer in time
    def systemctl_case(self, *cases):
        """The fake systemctl with these shell case lines tried before its own."""
        ctl = os.path.join(self.d, "systemctl")
        text = pathlib.Path(ctl).read_text()
        write(ctl, text.replace('case "$*" in\n', 'case "$*" in\n' + "".join(f"  {c};;\n" for c in cases), 1), 0o755)

    def test_a_freeze_that_fails_but_takes_effect_is_thawed_at_the_block_end(self):
        r, mono = self.r, 1000.0
        self.systemctl_case(f"*' freeze '*) echo frozen > {self.state}; exit 1")
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono)
        self.assertEqual([e["ok"] for e in self.ev("decode-frozen")], [False])
        self.assertEqual(self.freezer(), "frozen")
        r.wwv_hold(mono + 1)  # not tried again on every pass of the loop
        self.assertEqual(len(self.ev("decode-frozen")), 1)
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono + 2)
        self.assertEqual(self.freezer(), "running")
        self.assertEqual([(e["why_code"], e["ok"]) for e in self.ev("decode-thawed")], [("block-ended", True)])
        self.assertIsNone(r.frozen)

    def test_a_freeze_that_times_out_but_takes_effect_is_thawed_at_the_block_end(self):
        r, mono = self.r, 1000.0
        self.systemctl_case(f"*' freeze '*) echo frozen > {self.state}; exec sleep 30")
        keep = gale_rx.unit_freeze
        gale_rx.unit_freeze = lambda unit, freeze: keep(unit, freeze, timeout=1)
        self.addCleanup(setattr, gale_rx, "unit_freeze", keep)
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono)
        self.assertEqual([e["ok"] for e in self.ev("decode-frozen")], [False])
        self.assertEqual(self.freezer(), "frozen")
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono + 2)
        self.assertEqual(self.freezer(), "running")
        self.assertIsNone(r.frozen)

    def test_a_failed_freeze_is_tried_again_in_the_block(self):
        r, mono = self.r, 1000.0
        once = os.path.join(self.d, "once")
        self.systemctl_case(f"*' freeze '*) if [ -e {once} ]; then echo frozen > {self.state}; "
                            f"else : > {once}; exit 1; fi")
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono)
        self.assertEqual(self.freezer(), "running")
        r.wwv_hold(mono + gale_rx.WWV_RETRY_S)
        self.assertEqual(self.freezer(), "frozen")
        r.wwv_hold(mono + 2 * gale_rx.WWV_RETRY_S)
        self.assertEqual([e["ok"] for e in self.ev("decode-frozen")], [False, True])

    def test_a_failed_thaw_is_retried_until_it_succeeds(self):
        r, mono, retry = self.r, 2000.0, gale_rx.WWV_RETRY_S
        self.freeze_for_a_block()
        bad = os.path.join(self.d, "bad")
        write(bad, "")
        self.systemctl_case(f"*' thaw '*) [ -e {bad} ] && exit 1; echo running > {self.state}")
        r.scan.last["state"] = "scan"
        for t in (0, 1, retry, 2 * retry):  # the second is too soon: no try
            r.wwv_hold(mono + t)
        self.assertEqual([e["ok"] for e in self.ev("decode-thawed")], [False] * 3)
        self.assertEqual((self.freezer(), r.frozen), ("frozen", "gale-rx-decode"))
        os.unlink(bad)
        r.wwv_hold(mono + 3 * retry)
        self.assertEqual((self.freezer(), r.frozen), ("running", None))
        r.wwv_hold(mono + 4 * retry)
        self.assertEqual([(e["why_code"], e["ok"]) for e in self.ev("decode-thawed")],
                         [("block-ended", False)] * 3 + [("block-ended", True)])

    def test_a_failed_thaw_is_dropped_only_when_the_unit_is_gone(self):
        r, mono, retry = self.r, 2000.0, gale_rx.WWV_RETRY_S
        self.freeze_for_a_block()
        active = os.path.join(self.d, "active")
        self.systemctl_case("*' thaw '*) exit 1", f"*ActiveState*) cat {active}")
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono)  # systemctl cannot say whether the unit runs: kept
        self.assertEqual(r.frozen, "gale-rx-decode")
        write(active, "inactive\n")
        r.wwv_hold(mono + retry)
        self.assertIsNone(r.frozen)
        r.wwv_hold(mono + 2 * retry)
        self.assertEqual(len(self.ev("decode-thawed")), 2)

    def test_a_new_block_after_a_failed_thaw_freezes_again_and_its_end_thaws(self):
        """The failed thaw may have taken effect, so the new block does not trust the old freeze."""
        r, mono = self.r, 2000.0
        self.freeze_for_a_block()
        once = os.path.join(self.d, "once")
        self.systemctl_case(f"*' thaw '*) echo running > {self.state}; [ -e {once} ] || {{ : > {once}; exit 1; }}")
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono)
        self.assertEqual((self.freezer(), r.frozen), ("running", "gale-rx-decode"))
        r.scan.last["state"] = "wwv"
        r.wwv_hold(mono + 1)
        self.assertEqual(self.freezer(), "frozen")
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono + 2)  # at once: the old thaw's retry time does not hold it
        self.assertEqual((self.freezer(), r.frozen), ("running", None))

    def test_a_gale_rx_restart_mid_block_thaws_freezes_again_and_thaws_at_the_end(self):
        """gale-rx died in the block and left the unit frozen. The new one adopts it, freezes it for
        what is left of the block, and thaws it when the block ends."""
        r = self.r
        r.decoder_unit = None
        write(self.state, "frozen\n")
        r.scan.last["state"] = "wwv"
        r.adopt_decoder()
        self.assertEqual((self.freezer(), r.decoder_unit), ("running", "gale-rx-decode"))
        mono = time.monotonic()
        r.wwv_hold(mono)
        self.assertEqual(self.freezer(), "frozen")
        r.scan.last["state"] = "scan"
        r.wwv_hold(mono + 2)
        self.assertEqual((self.freezer(), r.frozen), ("running", None))
        self.assertEqual([(e["event"], e.get("why_code")) for e in self.events],
                         [("decode-thawed", "gale-rx-start"), ("decode-adopted", None),
                          ("decode-frozen", "scanner-wwv"), ("decode-thawed", "block-ended")])

    def test_a_failed_thaw_at_gale_rx_start_is_retried(self):
        r = self.r
        r.decoder_unit = None
        write(self.state, "frozen\n")
        once = os.path.join(self.d, "once")
        self.systemctl_case(f"*' thaw '*) [ -e {once} ] || {{ : > {once}; exit 1; }}; echo running > {self.state}")
        r.adopt_decoder()
        self.assertEqual((self.freezer(), r.decoder_unit), ("frozen", "gale-rx-decode"))
        r.wwv_hold(time.monotonic() + gale_rx.WWV_RETRY_S)
        self.assertEqual((self.freezer(), r.frozen), ("running", None))

    def test_a_scanner_restart_mid_block_thaws(self):
        r = self.r
        self.freeze_for_a_block()
        r.scan.reachable = False  # its socket is gone; its last status still says "wwv"
        r.wwv_hold(1002.0)
        self.assertEqual(self.freezer(), "running")
        r.scan.last["state"], r.scan.reachable = "scan", True
        r.wwv_hold(1004.0)
        self.assertEqual((self.freezer(), r.frozen), ("running", None))

    def freeze_for_a_block(self):
        self.r.scan.last["state"] = "wwv"
        self.r.wwv_hold(1000.0)
        self.assertEqual(self.freezer(), "frozen")
        self.events.clear()

    def test_gale_rx_stop_thaws_the_decode_it_froze(self):
        """A take-over, restart or deploy stops gale-rx mid-block and leaves the decode running: it
        is thawed at the stop, not when gale-rx next starts."""
        r = self.r
        self.freeze_for_a_block()
        r.thaw_on_stop("gale-rx-stop")
        self.assertEqual(self.freezer(), "running")
        self.assertIsNone(r.frozen)
        self.assertEqual(self.ev("decode-thawed"), [{"event": "decode-thawed", "decode_unit": "gale-rx-decode",
                                                     "why_code": "gale-rx-stop", "ok": True}])
        r.thaw_on_stop("gale-rx-crash")  # once only
        self.assertEqual(len(self.ev("decode-thawed")), 1)

    def test_gale_rx_stop_with_nothing_frozen_asks_systemctl_nothing(self):
        self.r.thaw_on_stop("gale-rx-stop")
        self.assertEqual(self.events, [])
        self.assertFalse(os.path.exists(self.calls))

    def test_a_failed_thaw_is_logged_and_the_stop_goes_on(self):
        r = self.r
        self.freeze_for_a_block()
        write(os.path.join(self.d, "systemctl"), "#!/bin/sh\nexit 1\n", 0o755)
        r.thaw_on_stop("gale-rx-stop")
        self.assertEqual(self.ev("decode-thawed")[0]["ok"], False)
        self.assertIsNone(r.frozen)
        # Nothing the thaw does raises: not systemctl, not the log.
        r.frozen = "gale-rx-decode"
        keep = gale_rx.unit_freeze
        gale_rx.unit_freeze = lambda *a, **kw: 1 / 0
        self.addCleanup(setattr, gale_rx, "unit_freeze", keep)

        def bad_log(event, **kw):
            raise OSError("log gone")
        r.log = bad_log
        r.thaw_on_stop("gale-rx-stop")
        self.assertIsNone(r.frozen)

    def test_a_hung_systemctl_cannot_hold_the_stop(self):
        r = self.r
        self.freeze_for_a_block()
        write(os.path.join(self.d, "systemctl"), "#!/bin/sh\nexec sleep 30\n", 0o755)
        keep = gale_rx.STOP_THAW_S
        gale_rx.STOP_THAW_S = 0.5
        self.addCleanup(setattr, gale_rx, "STOP_THAW_S", keep)
        t0 = time.monotonic()
        r.thaw_on_stop("gale-rx-stop")
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(self.ev("decode-thawed")[0]["ok"], False)
        self.assertLess(keep, 20)  # the real bound stays under TimeoutStopSec

    def stop_only_runner(self, arq):
        """A Runner whose run_loop goes straight to its stop sequence, with every outside step a
        no-op, and the decode frozen for a block."""
        class StopOnly(gale_rx.Runner):
            def __init__(self):
                pass
        for name in ("sweep_spool", "open_control", "open_sis", "open_live", "probe_now", "adopt_decoder",
                     "queue_undecoded", "cat_open", "close_segment", "cat_drop", "ask_thread"):
            setattr(StopOnly, name, lambda self, *a, **kw: None)
        r = StopOnly()
        r.__dict__.update({k: v for k, v in vars(self.r).items()})
        r.stop, r.scan, r.arq, r.ale, r.sends, r.sis, r.live = True, None, arq, None, {}, None, None
        r.control, r.rec, r.others, r.refresher, r.mover, r.mover_paused = None, None, [], None, None, False
        r.frozen, r.audio = "gale-rx-decode", None  # a Runner without audio setup (#188: run_loop reads self.audio)
        if not getattr(r, "pdir", None):  # run_loop starts the burst metadata collector, which spools under pdir
            pdir = tempfile.TemporaryDirectory()
            self.addCleanup(pdir.cleanup)
            r.pdir = pdir.name
        write(self.state, "frozen\n")
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in handlers.items()])
        return r

    def test_the_stop_sequence_thaws_first_and_a_crash_after_it_cannot_undo_that(self):
        class Arq:
            def stop_all(self):
                raise RuntimeError("arq")
        r = self.stop_only_runner(Arq())
        with self.assertRaises(RuntimeError):
            r.run()
        self.assertEqual(self.freezer(), "running")
        self.assertEqual([(e["event"], e.get("why_code")) for e in self.events],
                         [("start", None), ("stop", None), ("decode-thawed", "gale-rx-stop")])

    def test_a_clean_stop_thaws_once(self):
        r = self.stop_only_runner(None)
        self.assertEqual(r.run(), gale_rx.EXIT_OK)
        self.assertEqual(self.freezer(), "running")
        self.assertEqual((r.frozen, r.decoder_unit), (None, "gale-rx-decode"))
        self.assertEqual([e["why_code"] for e in self.ev("decode-thawed")], ["gale-rx-stop"])

    def test_a_crash_before_the_stop_sequence_still_thaws(self):
        r = self.stop_only_runner(None)

        def boom(self):
            raise ValueError("crash")
        type(r).probe_now = boom
        with self.assertRaises(ValueError):
            r.run()
        self.assertEqual(self.freezer(), "running")
        self.assertEqual(self.ev("decode-thawed"), [{"event": "decode-thawed", "decode_unit": "gale-rx-decode",
                                                     "why_code": "gale-rx-crash", "ok": True}])


class TablesOnADevHost(unittest.TestCase):
    """Boot defect (Har): the controller trusts root's tables, or the running user's on a host that sets
    GREYBEARD_SERVICES_UNLOCKED=1, as the core's --services-unlocked does. Never any other uid."""

    def owner(self):
        return gale_rx.Runner.owner_uid(types.SimpleNamespace())

    def setUp(self):
        self.faked, gale_rx.FAKES = gale_rx.FAKES, False
        self.old = os.environ.pop("GREYBEARD_SERVICES_UNLOCKED", None)

    def tearDown(self):
        gale_rx.FAKES = self.faked
        os.environ.pop("GREYBEARD_SERVICES_UNLOCKED", None)
        if self.old is not None:
            os.environ["GREYBEARD_SERVICES_UNLOCKED"] = self.old

    def test_root_without_the_variable(self):
        self.assertEqual(self.owner(), 0)

    def test_the_running_user_with_it(self):
        os.environ["GREYBEARD_SERVICES_UNLOCKED"] = "1"
        self.assertEqual(self.owner(), os.getuid())

    def test_only_the_value_1(self):
        os.environ["GREYBEARD_SERVICES_UNLOCKED"] = "yes"
        self.assertEqual(self.owner(), 0)


# ---- ALE link control under the controller (docs/station-controller.md, "ALE link control") ----

# ale-link as the controller sees it: its control socket's protocol (src/ale_link.cpp, --tx-dir),
# with each frame a short WAV in the tx dir, keyed when the controller says TXDONE. The handshake is
# played, not decoded. Lines a test sends on its own connection: SIMCALL PEER TO (a call from PEER
# to TO arrives: CALLED, then the answer frame) and SIMTX STATE PEER (a frame of that state).
# Every line it receives is kept in FAKE_ALE_LOG.
FAKE_ALE_LINK = r"""import json, os, socket, sys, threading, time, wave
a = sys.argv[1:]
arg = lambda k: a[a.index(k) + 1]
me, port, txd = arg("--self"), int(arg("--control").rsplit(":", 1)[1]), arg("--tx-dir")
log = os.environ["FAKE_ALE_LOG"]
mode = os.environ.get("FAKE_ALE_MODE", "answer")
threading.Thread(target=lambda: [None for _ in iter(lambda: sys.stdin.buffer.read(4096), b"")], daemon=True).start()
clients, lock, n, waiting = [], threading.Lock(), [0], {}
links, mute = {}, [False]  # STATUS: the links as said; SIMMUTE: ale-link stops answering (hung, still running)
def note(d):
    with open(log, "a") as f:
        f.write(json.dumps(d) + "\n")
note({"start": me, "argv": a})
def say(line):
    w = line.split(" ")
    if w[0] == "LINKED":
        links[w[1]] = w[2]
    elif w[0] in ("UNLINKED", "FAILED"):
        links.pop(w[1], None)
    with lock:
        for c in list(clients):
            try:
                c.sendall((line + "\n").encode())
            except OSError:
                pass
def frame(state, peer, then):
    n[0] += 1
    k = str(n[0])
    path = os.path.join(txd, "ale-%d-%s.wav" % (os.getpid(), k))
    with wave.open(path + ".part", "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000); w.writeframes(b"\x00\x01" * 4800)
    os.replace(path + ".part", path)
    waiting[k] = (state, peer, then)
    say("TX %s %s %s %s 100 at=%.3f" % (k, state, peer, path, time.time()))
def done(k, ok, why=""):
    state, peer, then = waiting.pop(k, (None, None, None))
    if then:
        then(ok, why)
def after_call(peer):
    def f(ok, why):
        if not ok:
            say("FAILED %s not keyed: %s" % (peer, why))
        elif mode == "noanswer":
            say("FAILED %s no response (2 calls)" % peer)
        else:
            frame("acknowledging", peer, lambda ok2, why2: say("LINKED %s caller rx=0/11 tx=0/11 reply=1043.5 twr=1306.7 "
                                                                "early=4.0 unmeasured=rx_path,tx_start" % peer) if ok2
                  else say("FAILED %s not keyed: %s" % (peer, why2)))
    return f
def handle(c, line):
    note({"line": line})
    w = line.split(" ", 2)
    if w[0] == "LINK":
        threading.Timer(0.2, frame, ("calling", w[1], after_call(w[1]))).start()
    elif w[0] == "RELEASE":
        frame("terminating", w[1], lambda ok, why: say("UNLINKED %s released" % w[1]) if ok
              else say("UNLINKED %s released (the end of the link was not transmitted: %s)" % (w[1], why)))
    elif w[0] == "TXDONE":
        done(w[1], True)
    elif w[0] == "TXFAIL":
        done(w[1], False, w[2] if len(w) > 2 else "")
    elif w[0] == "HOLD":
        say("HELD")
    elif w[0] == "STATUS" and not mute[0]:
        c.sendall(("STATUS IDLE links=%s\n" % (",".join("%s(%s)" % kv for kv in sorted(links.items())) or "-")).encode())
    elif w[0] == "SIMMUTE":
        mute[0] = True
    elif w[0] == "SIMDROP":
        links.pop(w[1], None)
    elif w[0] == "SIMCALL":
        peer, to = w[1], w[2]
        say("CALLED %s to=%s end=%.3f" % (peer, to, time.time() - 0.5))
        frame("responding", peer, lambda ok, why: say("LINKED %s called rx=0/9 tx=0/9" % peer) if ok
              else say("FAILED %s not keyed: %s" % (peer, why)))
    elif w[0] == "SIMTWA":
        say("UNLINKED %s no activity for Twa" % w[1])
    elif w[0] == "SIMEND":
        say("UNLINKED %s terminated by peer (TWAS)" % w[1])
    elif w[0] == "SIMTX":
        st, peer = w[1], w[2].split()[0]
        frame(st, peer, lambda ok, why: note({"simtx": st, "ok": ok, "why": why}))
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port)); srv.listen(8)
def serve(c):
    buf = b""
    while True:
        try:
            b = c.recv(4096)
        except OSError:
            break
        if not b:
            break
        buf += b
        while b"\n" in buf:
            ln, buf = buf.split(b"\n", 1)
            handle(c, ln.decode().strip())
    with lock:
        if c in clients:
            clients.remove(c)
while True:
    c, _ = srv.accept()
    with lock:
        clients.append(c)
    threading.Thread(target=serve, args=(c,), daemon=True).start()
"""


def free_port():
    import socket as so
    with so.socket() as x:
        x.bind(("127.0.0.1", 0))
        return x.getsockname()[1]


class UnitArqGate(unittest.TestCase):
    """unit_arq_gate on the 857Draws unit: which 5066 transmissions key, and under which of the unit's gates. The
    station that answered a link keys its own operator's traffic on it (the receipt for a message it took) under
    that link's ale grant, as its answers; operator traffic with no link, or on a link another claim holds, does not
    key."""

    def rig(self, kind="automatic", role="called", link_claim="C1", ale="linked", grants=("ale",)):
        r = object.__new__(gale_rx.Runner)
        r.grants = {SVC_A: set(grants)}
        r.gates = []
        r.unit_call_gate = lambda svc, seconds: r.gates.append(("call", svc, seconds))
        r.unit_ale_gate = lambda svc, seconds=None, read=True, attest=True: r.gates.append(("ale", svc, seconds, attest))
        r.ale = types.SimpleNamespace(links={"TEST2": {"role": role, "claim": link_claim}} if role else {})
        r.cat = object.__new__(type("Drv", (gale_rx.radio_head.DrawsUnit,), {}))
        self.root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.root, True)
        wav = os.path.join(self.root, "arq-1-1.wav")
        with open(wav, "wb") as f:
            f.write(b"RIFF")
        c = {"claim": "C1", "service": SVC_A, "kind": kind, "ale": ale}
        return r, c, wav, gale_rx.sha256_file(wav)[0]

    def order(self, c, wav, digest, control="local", standing=None, claim="C1"):
        o = {"cmd": "key", "kind": "air", "wav": wav, "wav_sha256": digest, "service": c["service"], "control": control,
             "final": False, "claim": claim}
        if standing:
            o["standing"] = standing
        return o

    def test_the_answering_station_keys_its_operator_s_traffic_on_the_link_it_answered(self):
        r, c, wav, digest = self.rig()
        self.assertIsNone(r.unit_arq_gate(c, self.order(c, wav, digest), 1.6))
        self.assertEqual(r.gates, [("ale", SVC_A, 1.6, False)], "the link's ale grant's gates, no read-back")

    def test_its_operator_s_traffic_needs_the_ale_grant_held(self):
        r, c, wav, digest = self.rig(grants=())
        self.assertEqual(r.unit_arq_gate(c, self.order(c, wav, digest), 1.6),
                         f"no standing grant for ale in service {SVC_A}")

    def test_its_answers_still_key_under_the_grant(self):
        r, c, wav, digest = self.rig()
        self.assertIsNone(r.unit_arq_gate(c, self.order(c, wav, digest, control="automatic", standing="ale"), 1.6))
        self.assertEqual(r.gates, [("ale", SVC_A, 1.6, False)])

    def test_the_calling_station_s_operator_keys_under_its_call(self):
        r, c, wav, digest = self.rig(kind="operator", role="caller")
        self.assertIsNone(r.unit_arq_gate(c, self.order(c, wav, digest), 1.6))
        self.assertEqual(r.gates, [("call", SVC_A, 1.6)])

    def test_operator_traffic_with_no_link_is_refused(self):
        for how in ({"role": None}, {"ale": "ending"}, {"role": "caller"}):
            with self.subTest(how=how):
                r, c, wav, digest = self.rig(**how)
                self.assertEqual(r.unit_arq_gate(c, self.order(c, wav, digest), 1.6),
                                 "on the 857Draws unit the 5066 node keys only under the operator's link or the "
                                 "link's ale grant")
                self.assertEqual(r.gates, [])

    def test_operator_traffic_on_a_link_another_claim_holds_is_refused(self):
        for link_claim, order_claim in (("C2", "C1"), ("C1", "C2")):
            with self.subTest(link=link_claim, order=order_claim):
                r, c, wav, digest = self.rig(link_claim=link_claim)
                self.assertEqual(r.unit_arq_gate(c, self.order(c, wav, digest, claim=order_claim), 1.6),
                                 "on the 857Draws unit the 5066 node keys only under the operator's link or the "
                                 "link's ale grant")
                self.assertEqual(r.gates, [])

    def test_automatic_data_with_another_standing_is_still_refused(self):
        r, c, wav, digest = self.rig()
        self.assertIn("keys only under", r.unit_arq_gate(c, self.order(c, wav, digest, control="automatic",
                                                                       standing="other"), 1.6))

    def test_the_driver_and_the_wav_are_still_checked(self):
        r, c, wav, digest = self.rig()
        r.cat = None
        self.assertEqual(r.unit_arq_gate(c, self.order(c, wav, digest), 1.6), "the 857Draws unit's driver is not open")
        r, c, wav, digest = self.rig()
        self.assertEqual(r.unit_arq_gate(c, self.order(c, wav, "00" * 32), 1.6),
                         "the transmission is not the one built: not sent")


class AleOutcomes(unittest.TestCase):
    """status.ale.last's outcomes, from ale-link's lines, with no controller running (tools/ale_ctl.py Manager): a
    call this station placed carries where the response started (docs/ale-link.md, "The reply's start") on its
    linked outcome and every later one; a radio head's answer carries its frame's phase times (T3's order to air)."""

    @staticmethod
    def aqc_on(r):
        """AQC on for SVC_A as a station turns it on: its table lists aqc-ale beside ale among its waveforms."""
        r.tables = getattr(r, "tables", None) or {}
        r.tables.setdefault(SVC_A, {"service": SVC_A, "radio": {}})["radio"]["waveforms"] = ["ale", "aqc-ale"]

    def manager(self):
        import ale_ctl
        claims = {}
        r = types.SimpleNamespace(now_text=lambda: "2026-12-01T00:00:00Z", log=lambda *a, **k: None,
                                  claim_by_id=lambda cid: claims.get(cid), remove_spool=lambda p: None,
                                  release=lambda c, why: None, claims={}, radio_table=None, conf={})
        m = ale_ctl.Manager(r)
        m.proc = types.SimpleNamespace(service=SVC_A, address="TESTOWN1", sent=[], connected=lambda: True)
        m.proc.send = m.proc.sent.append
        m.radio = lambda: ("ft897d", None)
        return m, r, claims

    def dial_runner(self):
        m, r, _ = self.manager()
        r.ale, r.cat_stopped = m, False
        r.cat_radio = lambda: m.radio()[0]
        r.unit = lambda: True
        r.cat_open = lambda now: True
        r.cat = types.SimpleNamespace(tune=lambda hz, mode: (hz, mode), diag=lambda: {})
        r.clock = types.SimpleNamespace(now=lambda: datetime.datetime.now(datetime.timezone.utc))
        r.note_at = lambda *args: None
        r.tell_dial = lambda: gale_rx.Runner.tell_dial(r)
        return r

    def test_first_tune_without_previous_dial_sends_notice(self):
        r = self.dial_runner()
        result = gale_rx.Runner.tune(r, {"kind": "net", "hz": NET_HZ, "mode": gale_rx.DEFAULT_MODE})
        self.assertTrue(result["readback_ok"])
        self.assertEqual(r.ale.proc.sent, ["DIAL-CHANGED"])

    def test_dial_notice_only_on_changed_readback(self):
        r = self.dial_runner()
        r.tuned = None
        for hz in (NET_HZ, NET_HZ, NET2_HZ):
            gale_rx.Runner.tune(r, {"kind": "net", "hz": hz, "mode": gale_rx.DEFAULT_MODE})
        self.assertEqual(r.ale.proc.sent, ["DIAL-CHANGED", "DIAL-CHANGED"])

    def test_dial_notice_reaches_the_rlsu_modem(self):
        # App C C.5.2.4.5.1: a 3G call listens on its calling channel, so ale_rlsu.py is told as ale-link is.
        for generations in (("3g",), ("2g", "3g")):
            with self.subTest(generations=generations):
                r = self.dial_runner()
                procs = {g: types.SimpleNamespace(sent=[], connected=lambda: True) for g in generations}
                for p in procs.values():
                    p.send = p.sent.append
                r.ale.modems, r.ale.proc = procs, procs[generations[0]]
                r.ale.program = lambda: "ale-link" if "2g" in generations else ""
                r.ale.default_generation = lambda: "3g"
                gale_rx.Runner.tune(r, {"kind": "net", "hz": NET_HZ, "mode": gale_rx.DEFAULT_MODE})
                self.assertEqual({g: p.sent for g, p in procs.items()}, {g: ["DIAL-CHANGED"] for g in generations})

    def test_a_radio_head_dial_turned_by_hand_is_a_change(self):
        # The dial is read before the set: only a difference, or a read that fails, starts the listening again.
        row = {"dial_hz": NET_HZ, "label": "C1", "service": SVC_A}
        dig = gale_rx.radio_head.DATA_MODE
        for read, notices in (((NET_HZ, dig), 0), ((NET2_HZ, dig), 1), ((NET_HZ, "USB"), 1), (None, 1)):
            with self.subTest(read=read):
                r = self.dial_runner()

                def identify(read=read):
                    if read is None:
                        raise gale_rx.CatError("no answer")
                    return {"hz": read[0], "mode": read[1]}
                r.cat.identify, r.cat.read = identify, lambda: (NET_HZ, gale_rx.DEFAULT_MODE)
                r.tuned, r.tuner_follow = (NET_HZ, gale_rx.DEFAULT_MODE), lambda *a: None
                r.unit_dial_turned = lambda row, r=r: gale_rx.Runner.unit_dial_turned(r, row)
                r.tune = lambda target, claim=None, r=r: gale_rx.Runner.tune(r, target, claim=claim)
                r.claims, r.sched_deferred = {}, None
                r.log, r.note_at = lambda *a, **k: None, lambda *a: None
                self.assertIsNone(gale_rx.Runner.claim_tune(r, {"claim": 1}, row))
                self.assertEqual(r.ale.proc.sent, ["DIAL-CHANGED"] * notices)

    def test_dial_notice_reaches_a_modem_that_connects_after_the_tune(self):
        r = self.dial_runner()
        up = [False]
        r.ale.proc.connected = lambda: up[0]
        gale_rx.Runner.tune(r, {"kind": "net", "hz": NET_HZ, "mode": gale_rx.DEFAULT_MODE})
        self.assertEqual(r.ale.proc.sent, [])
        up[0] = True
        for _ in range(2):  # the loop's passes
            gale_rx.Runner.tell_dial(r)
        self.assertEqual(r.ale.proc.sent, ["DIAL-CHANGED"])

    def test_a_dial_turned_by_hand_is_set_again_as_a_change(self):
        # gale-key's radio: read back differs, then the operator turns it back.
        r = self.dial_runner()
        row = {"dial_hz": NET_HZ, "label": "C1", "service": SVC_A}
        r.tune, r.tuner_follow = lambda target, claim=None: {"readback_ok": True}, lambda *a: None
        r.cat.read = lambda: (NET2_HZ, gale_rx.DEFAULT_MODE)
        r.unit = lambda: False
        r.tuned = (NET_HZ, gale_rx.DEFAULT_MODE)
        self.assertEqual(gale_rx.Runner.claim_tune(r, {"claim": 1}, row), "read back differs")
        self.assertIsNone(r.tuned)

    def test_slotted_order_and_silent_allcall(self):
        m, r, _ = self.manager()
        m.on_line("LINKED XYZ called call=allcall")
        self.assertEqual(m.last[0]["result"], "received")
        self.assertEqual(m.proc.sent, [])
        m.on_line("UNLINKED XYZ expired")
        ordered = []
        m.answer_claim = lambda peer: (dict(owner="ale", to=peer, ale="answering"), None)
        m.frame_refusal = lambda *_: None
        m.order_frame = lambda n, c, *args: ordered.append(c["slotted"])
        end = time.time() - 2
        m.on_line(f"TX 1 responding slotted/XYZ/group/1/0/OTHER,TESTOWN1/{end:.6f} frame 1960")
        self.assertEqual(ordered[0]["slot"], 1)
        self.assertEqual(ordered[0]["peer"], "XYZ")
        m.on_line(f"TX 2 responding slotted/XYZ/group/2/0/OTHER,TESTOWN1/{end:.6f} frame 1960")
        self.assertEqual(len(ordered), 1)
        self.assertTrue(m.proc.sent[-1].startswith("TXFAIL 2"))

    def test_claim_preserves_individual_and_carries_collective_kind(self):
        m, r, claims = self.manager()
        r.conf = {"claim-max-s": 60, "ale-link": "ale-link", "ale-rlsu-addresses": "configured"}
        r.ale, r.unit = m, lambda: False
        r.service_table = lambda req: dict(service=SVC_A, transmit=True, priority={"operator": 1})
        r.pick_radio = lambda *a, **kw: ("radio", None)
        m.outbox, m.service_refusal = lambda: True, lambda svc: None
        def add(*args, **kw):
            claims["C"] = dict(claim="C", granted=True, **kw)
            return claims["C"]
        r.add_claim = add
        request = lambda **kw: gale_rx.Runner.req_claim(r, dict(kind="operator", confirmed=True, **kw))
        self.assertEqual(request(to="ABC"), dict(ok=True, claim="C", granted=True, radio="radio", linked=[]))
        self.assertEqual(claims["C"], dict(claim="C", granted=True, channel=None, to="ABC", generation="3g"))
        for to, kind in (("A,B", "group"), ("@?@", "allcall"), ("@@?", "anycall")):
            request(to=to, call=kind, amd="QST")
            self.assertEqual(claims["C"]["generation"], "2g")
            self.assertEqual(gale_rx.Runner.claim_view(r, claims["C"])["call"], kind)
            for bad in (dict(call="individual"), dict(follow_on="data"), dict(lqa_select=True),
                        dict(lqa_poll=True), dict(generation="3g")):
                with self.assertRaises(gale_rx.Refused):
                    request(to=to, **bad)

    def test_collective_addresses(self):
        import ale_ctl
        for kind, values in {
            "individual": ["A", "A" * 15],
            "group": ["A,B", "AAA1,AAA2,AAA3,AAA4,AAA5,AAA6"],
            "allcall": ["@?@", "@A@", "@1@,@B@"],
            "anycall": ["@@?", "@@A", "@AB", "@@1,@B2"],
            None: [None, [], "", "a", "A" * 16, "A?", "@@@", "?@?", "@A?", "@?B", "@??", "A,B,",
                   ",A", "A,,B", "A, B", "A,A", "@A@,@A@", "A,@A@", "@@A,@B@", "@?@,@A@", "@@?,@AB",
                   "A,B,C,D,E,F", "AAA1,AAA2,AAA3,AAA4,AAA5,AAA6,B"],
        }.items():
            for to in values:
                self.assertEqual(ale_ctl.call_kind(to), kind, to)

    def test_collective_claim_tracks_each_link(self):
        m, r, claims = self.manager()
        c = {"claim": "C", "to": "A,B", "service": SVC_A, "kind": "operator",
             "owner": "core", "ale": "linking", "call": "group"}
        r.claims["ft897d"] = claims["C"] = c
        for peer in "BA":
            m.on_line(f"LINKED {peer} caller")
        self.assertEqual(m.claim_linked(c), ["B", "A"])
        m.release(c, "done")
        self.assertEqual(m.proc.sent, ["RELEASE B", "RELEASE A"])
        m.on_line("UNLINKED B released")
        self.assertEqual(m.claim_linked(c), ["A"])

    def test_outgoing_follow_on_holds_link_until_channel_exchange(self):
        m, r, claims = self.manager()
        dial = NET_HZ + (100 - NET_HZ % 100) + 100
        r.tables = {SVC_A: {"service": SVC_A, "transmit": True, "radio": {
            "default_mode": "USB", "passband_hz": 500, "bands_hz": [[NET_HZ - 1000, dial + 2000]],
            "data_segments_hz": [[NET_HZ - 1000, dial + 2000]], "auto_segments_hz": [],
        }}}
        r.channel_tables = {SVC_A: [
            {"service": SVC_A, "label": "origin", "mode": "USB", "dial_hz": NET_HZ,
             "ale_role": "calling", "ale_net": "bench"},
            {"service": SVC_A, "label": "traffic", "mode": "USB", "dial_hz": dial,
             "ale_role": "data", "ale_net": "bench"},
        ]}
        c = {"claim": "C-7", "to": "BENCH2", "service": SVC_A, "kind": "operator",
             "owner": "core", "ale": "linking", "ale_channel": "origin", "follow_on_role": "data"}
        r.claims["ft897d"] = claims["C-7"] = c

        self.assertEqual(m.view()["follow_on"], [])
        self.aqc_on(r)
        self.assertEqual(m.view()["follow_on"], [{"service": SVC_A, "channel": "origin", "role": "data"}])
        m.on_line("LINKED BENCH2 caller rx=31/31 tx=31/31 aqc_resource=15")
        self.assertEqual(c["ale"], "moving")
        self.assertIsNone(m.ride(SVC_A, "ft897d", "origin"))
        self.assertEqual(m.claim_linked(c), [])
        self.assertEqual(m.proc.sent, [f"CHANNEL BENCH2 {dial // 100} {dial // 100} USB USB"])
        m.on_line("CHANNEL_RESULT BENCH2 rejected")
        self.assertEqual(c["ale"], "releasing")
        self.assertEqual(m.proc.sent[-1], "RELEASE BENCH2")

    def test_outgoing_follow_on_requires_readback_and_traffic_channel_confirmation(self):
        m, r, claims = self.manager()
        dial = NET_HZ + (100 - NET_HZ % 100) + 100
        r.tables = {SVC_A: {"service": SVC_A, "transmit": True, "radio": {
            "default_mode": "USB", "passband_hz": 500, "bands_hz": [[NET_HZ - 1000, dial + 2000]],
            "data_segments_hz": [[NET_HZ - 1000, dial + 2000]], "auto_segments_hz": [],
        }}}
        r.channel_tables = {SVC_A: [
            {"service": SVC_A, "label": "origin", "mode": "USB", "dial_hz": NET_HZ,
             "ale_role": "calling", "ale_net": "bench"},
            {"service": SVC_A, "label": "traffic", "mode": "USB", "dial_hz": dial,
             "ale_role": "data", "ale_net": "bench"},
        ]}
        r.channel_of = lambda svc, label: (r.channel_tables[svc][1], None)
        r.at = {"channel": "origin", "service": SVC_A}
        tuned = []
        def tune(claim, row):
            tuned.append(row["label"])
            r.at["channel"] = row["label"]
        r.claim_tune = tune
        r.tuner_busy = lambda: False
        c = {"claim": "C-7", "to": "BENCH2", "service": SVC_A, "kind": "operator",
             "owner": "core", "ale": "linking", "ale_channel": "origin", "follow_on_role": "data"}
        r.claims["ft897d"] = claims["C-7"] = c

        m.on_line("LINKED BENCH2 caller rx=31/31 tx=31/31 aqc_resource=15")
        self.assertEqual(c["ale"], "moving")
        self.assertIsNone(m.ride(SVC_A, "ft897d", "origin"))
        self.assertEqual(m.claim_linked(c), [])
        self.assertEqual(m.proc.sent, [f"CHANNEL BENCH2 {dial // 100} {dial // 100} USB USB"])
        c["follow_on"].pop("frame")
        m.on_line("CHANNEL_RESULT BENCH2 accepted")
        self.assertEqual(tuned, ["traffic"])
        self.assertEqual(c["ale_channel"], "traffic")
        self.assertIsNone(m.ride(SVC_A, "ft897d", "traffic"))
        m.poll_follow_on(c, m.clock())
        self.assertEqual(m.proc.sent[-1], f"CHANNEL BENCH2 {dial // 100} {dial // 100} USB USB")
        c["follow_on"].pop("frame")
        m.on_line("CHANNEL_RESULT BENCH2 accepted")
        self.assertIs(m.ride(SVC_A, "ft897d", "traffic"), c)
        self.assertIsNone(m.ride(SVC_A, "ft897d", "origin"))

    def follow_on_station(self):
        m, r, claims = self.manager()
        r.unit = lambda: False
        r.tuner_busy = lambda: False
        r.grants = {SVC_A: {"ale"}}
        dial = NET_HZ + (100 - NET_HZ % 100) + 100
        r.tables = {SVC_A: {"service": SVC_A, "transmit": True, "radio": {
            "default_mode": "USB", "passband_hz": 500, "bands_hz": [[NET_HZ - 1000, dial + 2000]],
            "data_segments_hz": [[NET_HZ - 1000, dial + 2000]],
            "auto_segments_hz": [[NET_HZ - 1000, dial + 2000]],
        }}}
        self.aqc_on(r)
        r.channel_tables = {SVC_A: [
            {"service": SVC_A, "label": "origin", "mode": "USB", "dial_hz": NET_HZ,
             "ale_role": "calling", "ale_net": "bench"},
            {"service": SVC_A, "label": "traffic", "mode": "USB", "dial_hz": dial,
             "ale_role": "data", "ale_net": "bench"},
        ]}
        return m, r, claims, dial

    def test_follow_on_two_identities_per_station(self):
        import ale_ctl
        import arq_ctl
        caller, called = self.follow_on_station()[:2], self.follow_on_station()[:2]
        for i, (m, r) in enumerate((caller, called)):
            short = chr(65 + i) * 3
            with tempfile.TemporaryDirectory() as root:
                with open(os.path.join(root, "identity"), "w") as f:
                    f.write(short + "\n" + short * 3 + "\n")
                table = r.tables[SVC_A]
                table["keying"] = {"identity_file": "identity", "call_pattern": "[A-Z]+"}
                m.proc.address, why = ale_ctl.address_of(table, root)
                self.assertIsNone(why)
                self.assertTrue(m.proc.address == short)
            r.grants[SVC_A].add("ale_follow_on")
            rows = r.channel_tables[SVC_A]
            r.channel_of = lambda svc, label, rows=rows: (next(x for x in rows if x["label"] == label), None)
            r.claim_tune = lambda claim, row, r=r: setattr(r, "at", {"service": SVC_A, "channel": row["label"]})
            r.claim_tune(None, rows[0])
            r.table_refusal = lambda *args: None
            m.tx_dir = lambda: "/spool"
            m.order_frame = lambda *args: None

        a, b = caller[0], called[0]
        for m, peer, role in ((b, a, "called"), (a, b, "caller")):
            c = {"claim": role, "to": peer.proc.address, "service": SVC_A, "granted": True,
                 "ale_channel": m.r.at["channel"], "ale": "linking", "owner": "core", "kind": "operator"}
            if m is b:
                c.update(owner="ale", kind="automatic", ale="answering")
            else:
                c.update(follow_on_role="data")
            m.r.claims[m.radio()[0]] = c
            m.on_line(f"LINKED {c['to']} {role} aqc_resource=15")

        for phase in ("offer", "verify"):
            if phase == "verify":
                a.poll_follow_on(a.claim_for(b.proc.address), a.clock())
            command, _, wire = a.proc.sent[-1].split(" ", 2)
            self.assertEqual(command, "CHANNEL")
            a.on_line(f"TX 1 channel-offer {b.proc.address} /spool/frame.wav 1")
            b.on_line(f"CHANNEL_OFFER {a.proc.address} {wire}")
            self.assertTrue(b.proc.sent[-1] == f"CHANNEL-REPLY {a.proc.address} ACK")
            b.on_line(f"TX 2 channel-reply {a.proc.address} /spool/frame.wav 1")
            b.on_line(f"CHANNEL_RESULT {a.proc.address} reply sent")
            a.on_line(f"CHANNEL_RESULT {b.proc.address} accepted")
        for m, r in (caller, called):
            self.assertTrue(r.at["channel"] == r.channel_tables[SVC_A][1]["label"])
            self.assertEqual(r.claims[m.radio()[0]]["ale"], "linked")

            short = r.claims[m.radio()[0]]["to"]
            station = short * 3
            r.arq = arq_ctl.Manager(r)
            r.arq.proc_key = (SVC_A, None, ((station, 1), (short, 1)))
            links = m.linked_view()
            self.assertEqual(len(links), 1)
            self.assertTrue(links[0]["to"] == station)
            self.assertTrue(links[0]["channel"] == r.at["channel"])

    def test_incoming_follow_on_needs_its_grant_and_a_unique_local_channel(self):
        m, r, claims, dial = self.follow_on_station()
        refused = []
        r.log = lambda event, **kw: refused.append(kw["why"]) if event == "ale-offer-refused" else None
        c = {"claim": "C-8", "to": "BENCH2", "service": SVC_A, "kind": "automatic",
             "owner": "ale", "ale": "answering", "ale_channel": "origin"}
        r.claims["ft897d"] = claims["C-8"] = c
        units = dial // 100
        offer = f"CHANNEL_OFFER BENCH2 {units} {units} USB USB"
        m.on_line("LINKED BENCH2 called rx=31/31 tx=31/31 aqc_resource=15")
        m.on_line(offer)
        self.assertEqual(m.proc.sent, [])
        self.assertEqual(refused, ["no standing grant for the follow-on reply"])
        r.grants[SVC_A].add("ale_follow_on")
        self.assertIsNone(m.link_mode(SVC_A))
        for invalid in ("invalid-command", f"{units} {units + 1} USB USB"):
            m.on_line(f"CHANNEL_OFFER BENCH2 {invalid}")
            self.assertEqual(m.proc.sent[-1], "CHANNEL-REPLY BENCH2 NAK")
            self.assertIsNone(c["follow_on"]["channel"])
            c["ale"] = "linked"
            c.pop("follow_on")
        self.assertEqual(refused[1:], ["invalid channel definition", "no unique eligible traffic channel"])
        m.on_line(offer)
        self.assertEqual(m.proc.sent[-1], "CHANNEL-REPLY BENCH2 ACK")
        self.assertEqual(c["follow_on"]["channel"], "traffic")
        self.assertEqual(m.control(c, state="channel-reply"),
                         {"control": "automatic", "standing": "ale_follow_on"})
        r.channel_of = lambda svc, label: (r.channel_tables[svc][1], None)
        def tune(claim, row):
            r.at = {"channel": row["label"], "service": claim["service"]}
        r.claim_tune = tune
        c["follow_on"].pop("frame")
        m.on_line("CHANNEL_RESULT BENCH2 reply sent")
        self.assertEqual(c["ale_channel"], "traffic")
        self.assertIsNone(m.ride(SVC_A, "ft897d", "traffic"))
        m.on_line(f"CHANNEL_OFFER BENCH2 {units} {units + 1} USB USB")
        self.assertNotIn("frame", c["follow_on"])
        m.on_line(offer)
        self.assertEqual(c["follow_on"]["frame"], "channel-reply")
        c["follow_on"].pop("frame")
        m.on_line("CHANNEL_RESULT BENCH2 reply sent")
        self.assertIs(m.ride(SVC_A, "ft897d", "traffic"), c)

    def test_every_frame_state_ale_link_reports_reaches_the_frame_path(self):
        """ale-link's TX line for each frame it keys, the follow-on channel's offer and reply among them (#154): an
        unparsed line is a frame no one answers, and ale-link gives it up as not keyed."""
        m, _r, _claims = self.manager()
        seen = []
        m.on_tx = lambda n, state, peer, path, ms=0, at=None: seen.append((n, state, peer, path, ms))
        states = ("calling", "acknowledging", "responding", "terminating", "channel-offer", "channel-reply")
        for i, state in enumerate(states, 1):
            m.on_line(f"TX {i} {state} BENCH2 /spool/ale-{i}.wav 3136")
        self.assertEqual([x[1] for x in seen], list(states))
        self.assertEqual(seen[4], (str(5), "channel-offer", "BENCH2", "/spool/ale-5.wav", 3136))

    def test_a_called_radio_head_takes_the_offer_and_tunes_through_its_claim(self):
        for mode in ("USB", "LSB"):
            with self.subTest(mode=mode):
                self.check_unit_offer(mode, stale=False)

    def test_calling_only_unit_list_prevents_verification_after_ack(self):
        self.check_unit_offer("USB", stale=True)

    def check_unit_offer(self, mode, stale):
        import channels
        m, r, claims = self.manager()
        r.unit = lambda: True          # a radio head: the reply keys through draws-send, the move tunes as a call does
        r.tuner_busy = lambda: False
        r.grants = {SVC_A: {"ale", "ale_follow_on"}}
        dial = NET_HZ + (100 - NET_HZ % 100) + 100
        r.tables = {SVC_A: {"service": SVC_A, "transmit": True, "radio": {
            "default_mode": "DIG", "passband_hz": 500, "bands_hz": [[NET_HZ - 1000, dial + 2000]],
            "data_segments_hz": [[NET_HZ - 1000, dial + 2000]],
            "auto_segments_hz": [[NET_HZ - 1000, dial + 2000]],
        }}}
        self.aqc_on(r)
        r.channel_tables = {SVC_A: [
            {"service": SVC_A, "label": "origin", "mode": "USB", "dial_hz": NET_HZ,
             "ale_role": "calling", "ale_net": "bench"},
            {"service": SVC_A, "label": "traffic", "mode": mode, "dial_hz": dial,
             "ale_role": "data", "ale_net": "bench"},
        ]}
        installed = {SVC_A: r.channel_tables[SVC_A][:1]} if stale else r.channel_tables
        text, _, _ = channels.draws_list(installed, r.tables)
        allowed = {int(line.split()[0]) for line in text.splitlines() if not line.startswith("#")}
        c = {"claim": "C-8", "to": "BENCH2", "service": SVC_A, "kind": "automatic",
             "owner": "ale", "ale": "answering", "ale_channel": "origin"}
        r.claims["ft897d"] = claims["C-8"] = c
        units = dial // 100
        m.on_line("LINKED BENCH2 called rx=31/31 tx=31/31 aqc_resource=15")
        m.on_line(f"CHANNEL_OFFER BENCH2 {units} {units} {mode} {mode}")
        self.assertEqual(m.proc.sent[-1], "CHANNEL-REPLY BENCH2 ACK")
        self.assertEqual(c["follow_on"]["channel"], "traffic")
        tuned = []
        r.channel_of = lambda svc, label: (r.channel_tables[svc][1], None)

        def tune(claim, row):
            if row["dial_hz"] not in allowed:
                return "unit refused follow-on data"
            tuned.append(row["label"])
            r.at = {"channel": row["label"], "service": SVC_A}
        r.claim_tune = tune
        c["follow_on"].pop("frame")
        m.on_line("CHANNEL_RESULT BENCH2 reply sent")
        if stale:
            self.assertEqual(c["ale"], "releasing")
            self.assertFalse(tuned)
            self.assertEqual(m.last[0]["why"], "unit refused follow-on data")
            return
        self.assertTrue(tuned == [c["ale_channel"]] == ["traffic"])
        m.on_line(f"CHANNEL_OFFER BENCH2 {units} {units} {mode} {mode}")
        self.assertEqual(c["follow_on"]["phase"], "verify")
        self.assertEqual(m.proc.sent[-1], "CHANNEL-REPLY BENCH2 ACK")
        c["follow_on"].pop("frame")
        m.on_line("CHANNEL_RESULT BENCH2 reply sent")
        self.assertEqual(c["ale"], "linked")

    def test_failed_follow_on_readback_releases_without_admitting_traffic(self):
        m, r, claims = self.manager()
        r.channel_of = lambda svc, label: ({"label": label, "mode": "DIG"}, None)
        r.claim_tune = lambda claim, row: "dial readback differs"
        c = {"claim": "C-9", "to": "BENCH2", "service": SVC_A, "kind": "operator",
             "owner": "core", "ale": "moving", "ale_channel": "origin",
             "follow_on": {"phase": "offer", "channel": "traffic"}}
        r.claims["ft897d"] = claims["C-9"] = c
        m.on_line("CHANNEL_RESULT BENCH2 accepted")
        self.assertEqual(m.proc.sent, ["RELEASE BENCH2"])
        self.assertEqual(c["ale_channel"], "origin")
        self.assertIsNone(m.ride(SVC_A, "ft897d", "traffic"))
        self.assertEqual(m.view()["last"][0]["why"], "dial readback differs")


    def test_follow_on_frames_need_matching_claim_authorization(self):
        m, r, _ = self.manager()
        c = {"claim": "C-6", "to": "BENCH2", "service": SVC_A, "kind": "operator",
             "owner": "core", "ale": "linked", "ale_channel": "bench"}
        r.claims["ft897d"] = c
        frames = []
        m.order_frame = lambda n, c, state, *args: frames.append(state)
        m.frame_refusal = lambda *args, **kwargs: None

        m.on_tx("1", "channel-offer", "BENCH2", "/tmp/fixture.wav")
        self.assertEqual(frames, [])
        self.assertIn("no authorized follow-on", m.proc.sent[-1])
        c["follow_on"] = {"channel": "traffic", "frame": "channel-offer"}
        m.on_tx("2", "channel-offer", "BENCH2", "/tmp/fixture.wav")
        self.assertEqual(frames, [])
        c["ale"] = "moving"
        m.on_tx("3", "channel-reply", "BENCH2", "/tmp/fixture.wav")
        self.assertEqual(frames, [])
        m.on_tx("4", "channel-offer", "BENCH2", "/tmp/fixture.wav")
        self.assertEqual(frames, ["channel-offer"])
        m.on_tx("5", "channel-offer", "BENCH2", "/tmp/fixture.wav")
        self.assertEqual(frames, ["channel-offer"])

    def test_aqc_calls_are_explicitly_enabled_per_service(self):
        m, r, _ = self.manager()
        m.scan_call_ms = lambda svc: 784
        claim = {"kind": "operator", "to": "BENCH2", "caller": True, "ale": "start",
                 "service": SVC_A, "ale_channel": "bench"}
        r.claims["ft897d"] = claim

        m.claims(0)
        self.assertEqual(m.proc.sent, ["LINK BENCH2 SCAN 784"])
        self.aqc_on(r)
        claim["ale"] = "start"
        m.claims(0)
        self.assertEqual(m.proc.sent[-1], "LINK BENCH2 SCAN 784 AQC 15")

        r.conf["ale-rlsu-addresses"] = "bench"
        claim["ale"] = "start"
        m.claims(0)
        self.assertEqual(m.proc.sent[-1], "LINK BENCH2 SCAN 784")

    def test_aqc_is_the_service_tables_option_beside_basic_ale(self):
        # MIL-STD-188-141B Appendix A, A.4.5.1: AQC-ALE is added to basic 2G ALE, never in place of it.
        m, r, _ = self.manager()
        r.tables = {SVC_A: {"service": SVC_A, "radio": {"waveforms": ["110a", "aqc-ale"]}},
                    SVC_B: {"service": SVC_B, "radio": {"waveforms": ["110a", "ale"]}}}
        self.assertFalse(m.aqc_enabled(SVC_A))
        self.assertFalse(m.aqc_enabled(SVC_B))
        self.assertFalse(m.aqc_enabled("unknown"))
        r.tables[SVC_A]["radio"]["waveforms"].append("ale")
        self.assertTrue(m.aqc_enabled(SVC_A))
        self.assertFalse(m.aqc_enabled(SVC_B))
        r.conf["ale-aqc-services"] = SVC_B   # the old station setting no longer turns AQC on
        self.assertFalse(m.aqc_enabled(SVC_B))

    def test_negotiated_aqc_resource_is_visible_in_controller_status(self):
        m, r, claims = self.manager()
        claim = {"claim": "C-5", "to": "BENCH2", "service": SVC_A, "ale_channel": "bench",
                 "kind": "operator", "owner": "core", "ale": "linking"}
        r.claims["ft897d"] = claims["C-5"] = claim

        m.on_line("LINKED BENCH2 caller rx=31/31 tx=31/31 aqc_resource=15")
        self.assertEqual(m.linked_view()[0]["aqc_resource"], 15)
        self.assertEqual(m.view()["last"][0]["aqc_resource"], 15)
    def test_poll_reports_measurements_and_releases_without_creating_a_traffic_link(self):
        m, r, claims = self.manager()
        r.conf["ale-lqa-poll"] = "yes"
        m.scan_call_ms = lambda svc: 0
        released = []
        r.release = lambda c, why: released.append(c["claim"])
        claim = {"claim": "C-8", "to": "PEER", "service": SVC_A, "kind": "operator", "owner": "core",
                 "ale": "start", "ale_channel": "bench", "caller": True, "lqa_poll": True}
        r.claims["ft897d"] = claims["C-8"] = claim
        m.claims(0)
        self.assertEqual(m.proc.sent, ["POLL PEER"])
        m.on_line("POLLED PEER caller rx=3/24 tx=2/25")
        self.assertEqual(released, ["C-8"])
        self.assertEqual(m.lqa_memory[SVC_A, "PEER", "bench"][1], ((3, 24), (2, 25)))
        stored = m.view()["lqa"]
        self.assertEqual([(e["service"], e["to"], e["channel"], e["rx"], e["tx"]) for e in stored],
                         [(SVC_A, "PEER", "bench", {"ber": 3, "sinad": 24}, {"ber": 2, "sinad": 25})])
        self.assertEqual(m.linked_view(), [])
        self.assertEqual(m.view()["last"][0]["result"], "polled")

    def test_recent_bilateral_lqa_selects_an_eligible_channel_and_honors_a_pick(self):
        m, r, claims = self.manager()
        now = [100.0]
        m.clock = lambda: now[0]
        r.conf["ale-lqa-max-age-s"] = "30"
        self.assertEqual(m.view()["lqa_max_age_s"], 30)
        records = {label: {"service": SVC_A, "label": label} for label in ("park", "better", "weak", "blocked")}
        r.chans = {label: [row] for label, row in records.items()}
        r.tables = {SVC_A: {}}
        r.send_channel = lambda svc: "park"
        r.channel_of = lambda svc, label: (records[label], None)
        r.table_refusal = lambda table, row, control: "outside service" if row["label"] == "blocked" else None
        r.pick_radio = lambda row: ("ft897d", None)
        r.tuner_busy = lambda: False
        tuned = []
        r.claim_tune = lambda claim, row: tuned.append(row["label"])
        claim = {"claim": "C-7", "to": "PEER", "service": SVC_A, "kind": "operator", "owner": "core",
                 "ale": "linking", "radio": "ft897d"}
        r.claims["ft897d"] = claims["C-7"] = claim

        for label, rx, tx in (("park", "0/29", "31/31"), ("weak", "9/20", "8/22"),
                              ("better", "3/24", "2/25"), ("blocked", "0/30", "0/30")):
            claim["ale_channel"] = label
            m.on_line(f"LINKED PEER caller rx={rx} tx={tx}")
        r.ale = m
        r.service_table = lambda req: r.tables[req["service"]]
        r.tables[SVC_A]["service"] = SVC_A
        m.claim_refusal = lambda *args: None
        query = {"service": SVC_A, "to": "PEER"}
        self.assertEqual(gale_rx.Runner.req_ale_lqa_channel(r, query),
                         {"ok": True, "channel": "better", "ranked": True})
        self.assertEqual(tuned, [])
        m.set_up(claim)
        self.assertEqual(tuned[-1], "better")

        claim["channel"] = "weak"
        m.set_up(claim)
        self.assertEqual(tuned[-1], "weak")
        claim.pop("channel")

        claim.update(ale_channel="better", ale="linking")
        m.on_line("FAILED PEER no response (2 calls)")
        self.assertIn({"service": SVC_A, "to": "PEER", "channel": "better", "age_s": 0, "failed": True}, m.view()["lqa"])
        m.set_up(claim)
        self.assertEqual(tuned[-1], "weak")
        now[0] += 31
        self.assertEqual(m.view()["lqa"], [])  # older than ale-lqa-max-age-s: the ranking ignores them, the view leaves them out
        m.set_up(claim)
        self.assertEqual(tuned[-1], "park")
        self.assertEqual(gale_rx.Runner.req_ale_lqa_channel(r, query),
                         {"ok": True, "channel": "park", "ranked": False})

    def test_radio_head_key_orders_mark_each_level_detector_until_completion(self):
        m, r, _ = self.manager()
        r.unit = lambda: True
        r.cat_radio = lambda: "bench-head"
        r.ale = m
        r.key_state = lambda: gale_rx.Runner.key_state(r)
        claim = {"radio": "bench-head"}
        first = m.proc
        gale_rx.Runner.key_on(r, claim)
        self.assertEqual(first.sent, ["LOCAL-TX ON"])
        m.proc = types.SimpleNamespace(connected=lambda: True, sent=[])
        m.proc.send = m.proc.sent.append
        m.sync_local_tx()
        gale_rx.Runner.key_off(r, claim)
        self.assertEqual(m.proc.sent, ["LOCAL-TX ON", "LOCAL-TX OFF"])
        r.conf["ale-rlsu-addresses"] = "bench"
        gale_rx.Runner.key_on(r, claim)
        gale_rx.Runner.key_off(r, claim)
        self.assertEqual(m.proc.sent, ["LOCAL-TX ON", "LOCAL-TX OFF"] * 2)

    def test_each_far_frame_s_level_over_the_floor_is_in_status_newest_first(self):
        """ale-link's LEVEL lines (docs/ale-link.md, "Listen before transmit and the floor"): status.ale.rx_level, for
        the ALE leg's check that the far station reads busy here; a malformed line is dropped; at most LEVEL_MAX kept."""
        import ale_ctl
        m, r, claims = self.manager()
        self.assertEqual(m.view()["rx_level"], [])
        m.on_line("LEVEL TESTPEER1 over=8.4 level=54.0 floor=45.6 busy_db=4.0 blocks=38 at=1796159138.632")
        m.on_line("LEVEL TESTPEER1 over=2.9 level=56.4 floor=53.5 busy_db=4.0 blocks=21 at=1796159248.632")
        m.on_line("LEVEL TESTPEER1 over=x")
        got = m.view()["rx_level"]
        self.assertEqual([x["over_db"] for x in got], [2.9, 8.4])
        self.assertEqual(got[1], {"from": "TESTPEER1", "over_db": 8.4, "level_db": 54.0, "floor_db": 45.6,
                                  "busy_db": 4.0, "blocks": 38, "at": 1796159138.632})
        for i in range(ale_ctl.LEVEL_MAX + 5):
            m.on_line(f"LEVEL TESTPEER1 over={i}.0 level=50.0 floor=45.0 busy_db=4.0 blocks=10 at=1796159300.{i:03d}")
        self.assertEqual(len(m.view()["rx_level"]), ale_ctl.LEVEL_MAX)

    def test_the_caller_s_outcomes_carry_the_reply_start(self):
        m, r, claims = self.manager()
        c = {"claim": "C-1", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "operator",
             "owner": "core", "ale": "linking"}
        r.claims["ft897d"] = claims["C-1"] = c
        m.on_line("LINKED TESTPEER1 caller rx=0/11 tx=0/12 reply=1043.5 twr=1306.7 early=unbounded "
                  "unmeasured=rx_path,tx_tail,first_word_lost")
        m.on_line("UNLINKED TESTPEER1 released")
        self.assertEqual([x["result"] for x in m.view()["last"]], ["released", "linked"])
        for x in m.view()["last"]:
            self.assertEqual((x["reply_ms"], x["twr_ms"], x["reply_early_ms"], x["reply_unmeasured"]),
                             (1043.5, 1306.7, None, ["rx_path", "tx_tail", "first_word_lost"]), x)

    def test_a_link_without_the_reply_start_carries_none(self):
        m, r, claims = self.manager()
        c = {"claim": "C-2", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "operator",
             "owner": "core", "ale": "linking"}
        r.claims["ft897d"] = claims["C-2"] = c
        m.on_line("LINKED TESTPEER1 caller rx=0/11 tx=0/12")
        self.assertNotIn("reply_ms", m.view()["last"][0], "an ale-link older than the reply start: nothing made up")

    def test_gale_key_s_played_end_goes_to_ale_link_as_the_frame_s_end(self):
        """gale-key's played_end (docs/ale-link.md, "The reply's start") is relayed on TXDONE as end=, as given; a
        reply without one, or with one that is not a number, gives TXDONE alone; a frame not keyed, TXFAIL."""
        m, r, claims = self.manager()
        logged = []
        r.log = lambda ev, **kw: logged.append((ev, kw))
        c = {"claim": "C-4", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "operator",
             "owner": "core", "ale": "linking", "keyed": True}
        r.claims["ft897d"] = claims["C-4"] = c
        for n, rep in (("1", {"exit": 0, "keyed": True, "played_end": 1764550000.125}),
                       ("2", {"exit": 0, "keyed": True, "played_end": "soon"}),
                       ("3", {"exit": 0, "keyed": True, "played_end": True}),
                       ("4", {"exit": 4, "keyed": True, "reason": "cut: EMCON", "played_end": 1764550000.5})):
            m.frames[n] = {"claim": "C-4", "file": "f.wav", "peer": "TESTPEER1", "state": "calling"}
            m.order_done(n, True, rep, None)
        self.assertEqual(m.proc.sent, ["TXDONE 1 end=1764550000.125", "TXDONE 2", "TXDONE 3", "TXFAIL 4 cut: EMCON"])
        self.assertEqual(logged[0], ("ale-frame-done", {"ok": True, "state": "calling", "played_end": 1764550000.125}))

    def test_each_keyed_ale_frame_s_ptt_lead_goes_on_status_ale(self):
        """status.ale.key_leads, newest first (docs/test-procedure.md, "The PTT lead"): gale-key's frames from its reply,
        a radio head's from its unit_times; a frame not keyed has none."""
        m, r, claims = self.manager()
        c = {"claim": "C-3", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "automatic",
             "owner": "ale", "ale": "answering", "keyed": True}
        r.claims["ft897d"] = claims["C-3"] = c
        for n in ("5", "6", "7"):
            m.frames[n] = {"claim": "C-3", "file": "f.wav", "peer": "TESTPEER1", "state": "responding"}
        m.order_done("5", True, {"exit": 0, "keyed": True, "ptt_on": 1000.0, "played_end": 1004.0, "seconds": 3.92,
                                 "start_up_s": 0.0024, "lead_set_ms": 50}, None)
        m.order_done("6", True, {"exit": 4, "keyed": True, "ptt_on": 1010.0, "reason": "cut: EMCON"}, None)
        m.order_done("7", True, {"exit": 0, "keyed": True}, None,
                     unit_times={"ptt_order": "2026-12-01T00:00:10.090Z", "ptt_on": "2026-12-01T00:00:10.100Z",
                                 "play_start": "2026-12-01T00:00:10.202Z", "lead_set_ms": 100})
        got = [(x["what"], x["lead_ms"], x["lead_set_ms"], x["start_up_ms"], x["stamp"]) for x in m.view()["key_leads"]]
        self.assertEqual(got, [("responding", 102.0, 100, None, "ptt_up"), ("responding", 82.4, 50, 2.4, "ptt_up")])

    def test_a_radio_head_s_answer_carries_its_phase_times(self):
        m, r, claims = self.manager()
        c = {"claim": "C-3", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "automatic",
             "owner": "ale", "ale": "answering", "keyed": True}
        r.claims["ft897d"] = claims["C-3"] = c
        m.frames["5"] = {"claim": "C-3", "file": "f.wav", "peer": "TESTPEER1", "state": "responding"}
        ut = {"order": "2026-12-01T00:00:00.000Z", "ptt_on": "2026-12-01T00:00:00.250Z"}
        m.order_done("5", True, {"exit": 0, "keyed": True}, None, unit_times=ut)
        self.assertEqual(m.proc.sent, ["TXDONE 5"], "no played_end: the key's end")
        self.assertEqual(m.view()["key_leads"], [], "no play start: no PTT lead")
        m.on_line("LINKED TESTPEER1 called rx=0/9 tx=0/9")
        last = m.view()["last"][0]
        self.assertEqual((last["role"], last["result"], last["unit_times"]), ("called", "linked", ut))
        self.assertNotIn("reply_ms", last)


class AleTiming(unittest.TestCase):
    """The reply start's measured late terms at the caller, and the called station's answer phase by phase
    (docs/ale-link.md, "The reply's start" and "The answer's timing"), from ale-link's lines, gale-key's replies, a radio
    head's unit_times and the feed's lag file, with no controller running (tools/ale_ctl.py Manager)."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ale-timing.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.d, True)

    def manager(self):
        m, r, claims = AleOutcomes.manager(self)
        m.proc.lag_path = os.path.join(self.d, "ale-rx-lag.json")
        return m, r, claims

    def lag(self, m, **kw):
        rec = dict({"at": time.time(), "since": time.time() - 15, "min_ms": 12.34, "max_ms": 30.0, "n": 900,
                    "same_host": True}, **kw)
        write(m.proc.lag_path, json.dumps(rec), 0o600)

    def caller(self, m, r, claims, start_up=0.0452):
        c = {"claim": "C-1", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "operator",
             "owner": "core", "ale": "linking", "keyed": True}
        r.claims["ft897d"] = claims["C-1"] = c
        m.frames["1"] = {"claim": "C-1", "file": "f.wav", "peer": "TESTPEER1", "state": "calling", "ms": 1568}
        rep = {"exit": 0, "keyed": True, "played_end": time.time() - 2}
        if start_up is not None:
            rep["start_up_s"] = start_up
        m.order_done("1", True, rep, None)
        return c

    def linked(self, m, terms="rx_path,tx_start"):
        m.on_line(f"LINKED TESTPEER1 caller rx=0/11 tx=0/12 reply=1353.4 twr=1306.7 early=4.0 unmeasured={terms}")
        x = m.view()["last"][0]
        return x.get("reply_tx_start_ms"), x.get("reply_rx_path_ms")

    def test_both_terms_measured(self):
        m, r, claims = self.manager()
        self.caller(m, r, claims)
        self.lag(m)
        self.assertEqual(self.linked(m), (45.2, 12.3))

    def test_a_term_ale_link_does_not_name_is_not_taken(self):
        m, r, claims = self.manager()
        self.caller(m, r, claims)
        self.lag(m)
        self.assertEqual(self.linked(m, "rx_path,tx_tail"), (None, 12.3), "the key's end: no player start-up in it")

    def test_the_receive_path_only_from_this_host_s_sender_fresh_and_reaching_back(self):
        for kw, why in (({"same_host": False}, "another host's clock"), ({"at": time.time() - 10}, "stale"),
                        ({"since": time.time() + 5}, "the window starts after the call's key ended"),
                        ({"min_ms": -3.0}, "below 0"), ({"min_ms": None, "n": 0}, "nothing measured")):
            with self.subTest(why=why):
                m, r, claims = self.manager()
                self.caller(m, r, claims)
                self.lag(m, **kw)
                self.assertEqual(self.linked(m), (45.2, None))
        m, r, claims = self.manager()
        self.caller(m, r, claims)
        self.assertEqual(self.linked(m), (45.2, None), "no lag file")

    def test_the_start_up_only_as_gale_key_measured_it(self):
        for su in (None, -0.01, 9.0, "0.05", True):
            with self.subTest(start_up=su):
                m, r, claims = self.manager()
                self.caller(m, r, claims, start_up=su)
                self.lag(m)
                self.assertEqual(self.linked(m), (None, 12.3))

    def test_called_and_tx_lines_carry_their_stamps(self):
        m, r, claims = self.manager()
        seen = []
        m.on_tx = lambda *a, **kw: seen.append((a, kw))
        m.on_line("CALLED TESTPEER1 to=TESTOWN1 end=1764550000.125")
        m.on_line("CALLED TESTPEER2 to=TESTOWN1")
        self.assertEqual(m.called["TESTPEER1"][0::2], ("TESTOWN1", 1764550000.125))
        self.assertEqual(m.called["TESTPEER2"][0::2], ("TESTOWN1", None), "an older ale-link: no end")
        m.on_line("TX 3 responding TESTPEER1 /o/ale-1-3.wav 1568 at=1764550000.927")
        m.on_line("TX 4 responding TESTPEER1 /o/ale-1-4.wav 1568")
        self.assertEqual(seen, [(("3", "responding", "TESTPEER1", "/o/ale-1-3.wav"), {"ms": 1568, "at": 1764550000.927}),
                                (("4", "responding", "TESTPEER1", "/o/ale-1-4.wav"), {"ms": 1568, "at": None})])

    def test_a_radio_head_s_answer_phase_by_phase(self):
        import ale_ctl
        t = 1764547200.0  # 2025-12-01T00:00:00Z
        at = {"call_end": t, "tx": t + 0.802, "order": t + 0.805}
        ut = {"order": "2025-12-01T00:00:00.806Z", "gate_end": "2025-12-01T00:00:00.869Z",
              "send_start": "2025-12-01T00:00:00.876Z", "ptt_on": "2025-12-01T00:00:01.051Z",
              "send_end": "2025-12-01T00:00:03.000Z"}
        got = ale_ctl.answer_times(at, ut, 104.9)
        self.assertEqual(got, {"answer_tx_ms": 802.0, "answer_order_ms": 4.0, "answer_gate_ms": 63.0,
                               "answer_send_ms": 7.0, "answer_ptt_ms": 175.0, "answer_play_ms": None,
                               "answer_sum_ms": 1051.0, "answer_rx_ms": 104.9})
        # A dry run (no read-back), an older ale-link (no decoded end, no TX): each phase from the stamp before it.
        got = ale_ctl.answer_times({"call_end": None, "tx": None, "order": t}, dict(ut, gate_end=None))
        self.assertEqual((got["answer_tx_ms"], got["answer_gate_ms"], got["answer_send_ms"], got["answer_sum_ms"]),
                         (None, None, 70.0, None))
        # The Pi's play start (draws-txwav's play_start, Alex 2026-12-01): PTT on to audio measured, and the sum runs to it.
        got = ale_ctl.answer_times(at, dict(ut, play_start="2025-12-01T00:00:01.163Z"), 104.9)
        self.assertEqual((got["answer_ptt_ms"], got["answer_play_ms"], got["answer_sum_ms"]), (175.0, 112.0, 1163.0))

    def test_the_answer_claim_s_outcomes_carry_its_phases(self):
        m, r, claims = self.manager()
        t = time.time() - 3
        c = {"claim": "C-3", "to": "TESTPEER1", "service": SVC_A, "ale_channel": "N1", "kind": "automatic",
             "owner": "ale", "ale": "answering", "keyed": True,
             "answer_at": {"call_end": t, "tx": t + 0.802, "order": t + 0.804}}
        r.claims["ft897d"] = claims["C-3"] = c
        self.lag(m, same_host=False, min_ms=104.9)
        m.frames["5"] = {"claim": "C-3", "file": "f.wav", "peer": "TESTPEER1", "state": "responding", "ms": 1568}
        # gale-key played 2.0 s (the frame and an ID): its player started played_end less that, not less the frame
        m.order_done("5", True, {"exit": 0, "keyed": True, "seconds": 2.0, "played_end": t + 0.804 + 0.250 + 2.0}, None)
        m.on_line("LINKED TESTPEER1 called rx=0/9 tx=0/9")
        os.unlink(m.proc.lag_path)  # kept on the claim: the later outcome carries the same times
        m.on_line("UNLINKED TESTPEER1 released")
        for x in m.view()["last"]:
            self.assertEqual({k: x[k] for k in ("answer_tx_ms", "answer_order_ms", "answer_play_ms", "answer_sum_ms",
                                                "answer_rx_ms")},
                             {"answer_tx_ms": 802.0, "answer_order_ms": 2.0, "answer_play_ms": 250.0,
                              "answer_sum_ms": 1054.0, "answer_rx_ms": 104.9}, x)


class AleLinkBase(Controller):
    """The set-up of the ALE link control tests: a fake ale-link under gale-rx and a fake gale-key."""

    PEER, SELF = "TEST2", "TEST1"

    def setUp(self):
        super().setUp()
        self.keyer.close()
        os.unlink(self.keyer_sock)
        self.keyer = FakeKeyer(self.keyer_sock, key_s=0.3, radio_sock=self.sock)
        t = service_table(SVC_A, **SERVICES[SVC_A])
        t["radio"]["waveforms"] = ["110a", "ale"]
        t["messages"]["automatic_modes"] = ["routing", "ale"]
        self.ale_table(t)
        write(os.path.join(self.d, "station", "local", "test-svc", "own_address.txt"), self.SELF + "\n", 0o644)
        self.fake = os.path.join(self.d, "fake_ale_link.py")
        write(self.fake, "#!" + sys.executable + "\n" + FAKE_ALE_LINK, 0o755)
        self.ale_log = os.path.join(self.d, "ale.jsonl")
        self.port = free_port()
        self.env.update(FAKE_ALE_LOG=self.ale_log)

    def ale_table(self, t):
        write(os.path.join(self.services, SVC_A + ".json"), json.dumps(t), 0o644)

    def go(self, **conf):
        self.start(until=lambda: self.radio.freq == NET_HZ, **{"ale-link": self.fake, "ale-port": str(self.port),
                                                               "ale-audio-source": "rtp:239.192.85.99:5990", **conf})
        self.wait(lambda: self.status()["ale"]["running"], "ale-link under the controller")

    def ale_lines(self):
        if not os.path.exists(self.ale_log):
            return []
        return [json.loads(x).get("line") for x in pathlib.Path(self.ale_log).read_text().splitlines()
                if '"line"' in x]

    def sim(self, line):
        import socket as so
        with so.create_connection(("127.0.0.1", self.port), timeout=5) as c:
            c.sendall((line + "\n").encode())
            time.sleep(0.3)

    def keys(self):
        return self.keyer.orders("key")

class AleLinkControl(AleLinkBase):
    """ALE link control under the controller: ale-link (a fake of its control socket) under gale-rx,
    each frame one order to gale-key under a claim of the controller's. A link asked for by claim
    with `to`, reported in status.linked, a SIS message on it, and its release; the called station's
    answer under the operator's grant of ale only (Alex, 2026-11-30), and every refusal."""

    def terminal(self):
        host = pathlib.Path(self.host_conf)
        host.write_text(host.read_text().replace(f"outbox = {self.outbox}\n", ""))
        os.rmdir(self.outbox)

    def test_terminal_operator_call(self):
        self.terminal()
        self.go()
        for amd in ("[TEST] 123" * 9, None):
            req = {"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "confirmed": True}
            if amd:
                req["amd"] = amd
            rep = self.ask(req)
            self.assertTrue(rep.get("granted"), rep)
            self.wait(lambda: self.status()["linked"], "operator link")
            self.assertIn(f"LINK {self.PEER}" + (" AMD " + amd if amd else ""), self.ale_lines())
            self.ask({"cmd": "release", "claim": rep["claim"]})
            self.wait(lambda: self.ft897()["claim"] is None, "release")
            orders = [o for o in self.keys() if o["claim"] == rep["claim"]]
            self.assertEqual(len(orders), 3)
            for o in orders:
                self.assertEqual((o["control"], os.path.dirname(o["wav"])), ("local", os.path.join(self.priv, "ale-tx")))
        self.assertFalse(os.path.exists(self.outbox))

    def test_terminal_refusals(self):
        self.terminal()
        self.go()
        req = {"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER}
        for extra in ({}, {"confirmed": 1}, {"confirmed": False, "amd": "TEST"}, {"amd": "TEST"}):
            self.assertIn("confirmation", self.ask(dict(req, **extra))["reason"])
        for amd in ("A" * 91, "lower", "X\nLINK Y", "A`", "É", "", 42):
            self.assertIn("AMD", self.ask(dict(req, confirmed=True, amd=amd))["reason"])
        self.assertFalse(self.keys())
        self.assertFalse(any(line.startswith("LINK ") for line in self.ale_lines()))

    def test_amd_requires_confirmed_operator_even_with_outbox(self):
        self.go()
        req = {"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "amd": "TEST"}
        for extra in ({}, {"kind": "automatic", "confirmed": True}, {"confirmed": True, "lqa_poll": True},
                      {"confirmed": True, "follow_on": "data"}, {"confirmed": True, "to": None}):
            self.assertFalse(self.ask(dict(req, **extra))["ok"])
        self.assertFalse(self.keys())

    def test_a_second_service_calls_by_ale_on_its_own_channel(self):
        """mARScom-station#144: an added service has its table, its address and its channels, and no more. The claim
        that the core sends for a call (a channel and `to`) is granted on a channel of that service; with no
        park_channel in its table and the radio elsewhere the controller names no send channel for it."""
        t = service_table(SVC_B, **SERVICES[SVC_B])
        t["radio"]["waveforms"] = ["110a", "ale"]
        write(os.path.join(self.services, SVC_B + ".json"), json.dumps(t), 0o644)
        write(self.core_plan, plan_rows(BASE_ROWS + (("C1", NET2_HZ + 2000, SVC_B),)))
        self.go()
        self.assertIsNone(self.status()["send_channel"].get(SVC_B))
        rep = self.ask({"cmd": "claim", "service": SVC_B, "kind": "operator", "to": self.PEER, "channel": "C1",
                        "confirmed": True})
        self.assertTrue(rep.get("granted"), rep)
        self.wait(lambda: [l["to"] for l in self.status()["linked"]] == [self.PEER], "status.linked")
        link = self.status()["linked"][0]
        self.assertEqual((link["service"], link["channel"]), (SVC_B, "C1"))
        self.assertEqual(len([o for o in self.keys() if o["claim"] == rep["claim"]]), 2)

    def test_a_link_by_claim_with_to_is_made_used_by_a_message_and_released(self):
        self.go()
        st = self.status()
        self.assertEqual((st["ale"]["service"], st["linked"]), (SVC_A, []))
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "hold_s": 100})
        self.assertTrue(rep["ok"] and rep["granted"], rep)
        cid = rep["claim"]
        self.wait(lambda: [l["to"] for l in self.status()["linked"]] == [self.PEER], "status.linked")
        link = self.status()["linked"][0]
        self.assertEqual({k: link[k] for k in ("radio", "service", "channel", "role", "claim")},
                         {"radio": "ft897d", "service": SVC_A, "channel": "N1", "role": "caller", "claim": cid})
        self.assertEqual(self.ask({"cmd": "claim", "service": SVC_A, "kind": "receive"})["granted"], False)
        frames = self.keys()
        self.assertEqual(len(frames), 2, "the call and the acknowledgment")
        for o in frames:
            self.assertEqual({k: o.get(k) for k in ("kind", "service", "channel", "control", "final", "claim", "standing")},
                             {"kind": "air", "service": SVC_A, "channel": "N1", "control": "local", "final": False,
                              "claim": cid, "standing": None})
            self.assertNotIn("ale_answer", o)
            self.assertEqual(os.path.dirname(o["wav"]), self.outbox)
            self.assertRegex(o["wav_sha256"], "^[0-9a-f]{64}$")
        self.assertEqual([a["claim"] for a in self.keyer.radio_answers], [cid, cid], "keyed under the link's claim")
        self.assertEqual(self.keyer.activity, [{"keyed": True, "unknown": False, "orders": n} for n in (1, 2)])
        self.assertIn("holds an ALE link", self.ask({"cmd": "tune", "claim": cid, "service": SVC_A, "channel": "A"})["reason"])
        # A message from the core goes on the link: no claim of its own, ale-link held around it.
        c = self.client(13)
        c.send(b"on the link", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        burst = self.keys()[2]
        self.assertEqual((burst["claim"], burst["channel"], burst["control"], burst["final"]), (cid, "N1", "local", True))
        self.wait(lambda: "UNHOLD" in self.ale_lines(), "the hold ends")
        lines = self.ale_lines()
        self.assertLess(lines.index("HOLD"), lines.index(f"ACTIVITY {self.PEER}"))
        self.assertEqual(self.ft897()["claim"]["claim"], cid, "the link keeps its claim after the message")
        # The release: a TWAS under the claim, then the claim ends.
        rel = self.ask({"cmd": "release", "claim": cid})
        self.assertEqual(rel["released"], False, rel)
        self.wait(lambda: self.ft897()["claim"] is None, "the claim ends with the link")
        self.assertIn(f"RELEASE {self.PEER}", self.ale_lines())
        self.assertEqual(len(self.keys()), 4, "the TWAS keyed")
        self.assertEqual(self.keys()[3]["claim"], cid)
        st = self.status()
        self.assertEqual(st["linked"], [])
        # Each keyed frame's end is gale-key's played_end, relayed to ale-link (docs/ale-link.md, "The reply's start").
        done = [l for l in self.ale_lines() if l.startswith("TXDONE")]
        self.assertTrue(done and all(re.fullmatch(r"TXDONE \d+ end=\d+\.\d{3}", l) for l in done), done)
        self.assertEqual([x["result"] for x in st["ale"]["last"]][:2], ["released", "linked"])
        self.assertEqual({x["role"] for x in st["ale"]["last"]}, {"caller"}, "a call this station placed")
        # Where the response started, as ale-link reported it on LINKED, on the linked outcome and the later one.
        for x in st["ale"]["last"][:2]:
            self.assertEqual({k: x.get(k) for k in ("reply_ms", "twr_ms", "reply_early_ms", "reply_unmeasured")},
                             {"reply_ms": 1043.5, "twr_ms": 1306.7, "reply_early_ms": 4.0,
                              "reply_unmeasured": ["rx_path", "tx_start"]}, x)
            # The measured late terms: the call's player start-up as gale-key gave it (start_up_s); the receive path is
            # not measured (no stream on this group, so no lag file reaches back to the call).
            self.assertEqual((x.get("reply_tx_start_ms"), x.get("reply_rx_path_ms")), (12.3, None), x)
        self.assertRegex(st["ale"]["last"][0]["at"], r"Z$")
        self.wait(lambda: not [n for n in self.spool() if n.startswith("ale-")], "the frames removed")
        self.stop()
        self.assert_no_frequency([("log", pathlib.Path(self.priv, "gale-rx.log").read_text())])

    def test_a_link_outlives_its_claim_s_hold_s_on_gale_key_s_path(self):
        """A link's claim is not ended by its hold_s (Alex, 2026-12-01: a link ends only on Twa, an end key or the
        peer's TWAS): here 2 s, and the link is still up past it, ale-link asked its state meanwhile; the release
        ends it with its TWAS."""
        self.go()
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "hold_s": 2})
        self.assertTrue(rep["ok"] and rep["granted"], rep)
        cid = rep["claim"]
        self.wait(lambda: [l["to"] for l in self.status()["linked"]] == [self.PEER], "status.linked")
        time.sleep(6)
        self.assertEqual([l["claim"] for l in self.status()["linked"]], [cid], "still linked past hold_s")
        self.assertEqual(self.ft897()["claim"]["claim"], cid)
        self.assertNotIn(f"RELEASE {self.PEER}", self.ale_lines(), "nothing asked ale-link to end it")
        self.assertIn("STATUS", self.ale_lines(), "ale-link's state asked while the link is held")
        rel = self.ask({"cmd": "release", "claim": cid})
        self.assertEqual(rel["released"], False, rel)
        self.wait(lambda: self.ft897()["claim"] is None, "the claim ends with the link")
        self.assertEqual(self.status()["ale"]["last"][0]["result"], "released")
        self.stop()

    def test_a_silent_ale_link_ends_no_link_within_seconds(self):
        """ale-link still running and silent (SIMMUTE): a few seconds end nothing. The bound itself (3 Twa) is checked
        on a clock of the test's own (UnitAleGrant, test_a_hung_ale_link_releases_the_link_within_the_safety_bound)."""
        import ale_ctl
        self.go()
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "hold_s": 2})
        cid = rep["claim"]
        self.wait(lambda: [l["to"] for l in self.status()["linked"]] == [self.PEER], "status.linked")
        self.sim("SIMMUTE")
        self.assertGreater(ale_ctl.SILENT_MAX_S, 60, "the bound is minutes of Twa, not seconds: a test checks the rig")
        time.sleep(3)
        self.assertEqual(self.ft897()["claim"]["claim"], cid, "a few seconds of silence ends nothing")
        self.stop()

    # ---- messages queue on the link (choice 6, 2026-12-01: a message accepted while another rode took a claim of its
    # own behind the link's, which is never granted while the link holds the radio, and was refused at send-wait-s) --
    def linked(self, **conf):
        self.go(**conf)
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER})
        self.assertTrue(rep["ok"] and rep["granted"], rep)
        self.wait(lambda: [l["to"] for l in self.status()["linked"]] == [self.PEER], "status.linked")
        return rep["claim"]

    def bursts(self):
        return [o for o in self.keys() if o.get("final")]

    def test_receipt_gets_a_fresh_hold_after_twa_during_a_send(self):
        self.go()
        self.grant("ale")

        def answer():
            self.sim(f"SIMCALL {self.PEER} {self.SELF}")
            self.wait(lambda: self.status()["linked"], "called link", timeout=10)
            return self.status()["linked"][0]["claim"]

        first = answer()
        self.keyer.key_s = 2.0
        client = self.client(13)
        client.send(b"first", ttl=30)
        self.wait(lambda: self.bursts(), "first key under HOLD")
        self.sim(f"SIMTWA {self.PEER}")
        self.assertEqual(client.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        self.wait(lambda: self.ft897()["claim"] is None, "first claim released")
        self.wait(lambda: "UNHOLD" in self.ale_lines(), "old hold released", timeout=3)
        self.keyer.key_s = 0.3
        second = answer()
        self.assertNotEqual(first, second)
        client.send(b"receipt", ttl=30)
        self.assertEqual(client.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        self.assertEqual(self.bursts()[-1]["claim"], second)
        self.wait(lambda: self.ale_lines().count("UNHOLD") == 2, "receipt hold released", timeout=3)
        self.assertEqual([line for line in self.ale_lines() if line in ("HOLD", "UNHOLD")],
                         ["HOLD", "UNHOLD"] * 2)
        self.stop()

    def test_two_messages_accepted_back_to_back_on_a_link_both_ride_in_order(self):
        cid = self.linked()
        self.keyer.key_s = 1.5  # the first is still keying when the second is built
        c = self.client(13)
        c.send(b"first on the link", ttl=30)
        c.send(b"second on the link", ttl=30)
        got = [c.read(timeout=30), c.read(timeout=30)]
        self.assertEqual([g["type"] for g in got], [sis.S_MANAGEMENT_MSG_INDICATION] * 2, got)
        b = self.bursts()
        self.assertEqual([o["claim"] for o in b], [cid, cid], "both rode the link's claim: no claim of their own")
        self.assertEqual([os.path.basename(o["wav"])[4:20] for o in b],
                         [hashlib.sha256(x).hexdigest()[:16] for x in (b"first on the link", b"second on the link")],
                         "in the order they were accepted")
        ev = [e["event"] for e in self.log_events()]
        self.assertEqual(ev.count("send-rides-link"), 2)
        self.assertIn("send-waits-link", ev)
        self.assertNotIn("claim-granted", [e["event"] for e in self.log_events() if e.get("kind") == "operator"][1:],
                         "no second claim granted")
        self.assertEqual(self.ft897()["claim"]["claim"], cid, "the link keeps its claim")
        self.assertEqual([l["to"] for l in self.status()["linked"]], [self.PEER])
        self.assertEqual(self.ask({"cmd": "release", "claim": cid})["released"], False)
        self.wait(lambda: self.ft897()["claim"] is None, "the claim ends with the link")
        self.stop()

    def test_a_message_waiting_when_the_link_ends_goes_as_a_send_of_its_own(self):
        cid = self.linked()
        self.keyer.key_s = 3.0
        c = self.client(13)
        c.send(b"rides", ttl=60)
        self.wait(lambda: any(e["event"] == "send-rides-link" for e in self.log_events()), "the first rides")
        c.send(b"waits", ttl=60)
        self.wait(lambda: any(e["event"] == "send-waits-link" for e in self.log_events()), "the second waits its turn")
        self.sim(f"SIMEND {self.PEER}")  # the peer's TWAS ends the link while the first still keys
        got = [c.read(timeout=30), c.read(timeout=30)]
        self.assertEqual([g["type"] for g in got], [sis.S_MANAGEMENT_MSG_INDICATION] * 2, got)
        ended = [e for e in self.log_events() if e["event"] == "send-link-ended"]
        self.assertEqual(len(ended), 1)
        self.assertIn("not on the link", ended[0]["why"])
        b = self.bursts()
        self.assertEqual(b[0]["claim"], cid, "the first rode the link")
        self.assertNotEqual(b[1]["claim"], cid, "the second went under a claim of its own, after the link")
        self.assertEqual(self.ale_lines().count("HOLD"), 1, "only the message that rode held ale-link")
        self.stop()

    def test_a_message_waiting_its_turn_is_refused_with_its_why_at_its_ttl_or_send_wait(self):
        cid = self.linked(**{"send-wait-s": "4"})
        self.keyer.key_s = 6.0  # the first keys longer than the second may wait
        c = self.client(13)
        c.send(b"rides", ttl=0)
        self.wait(lambda: any(e["event"] == "send-rides-link" for e in self.log_events()), "the first rides")
        c.send(b"ttl", ttl=1)       # 2 s
        c.send(b"waits", ttl=0)     # send-wait-s, 4 s
        got = {}
        for _ in range(3):
            r = c.read(timeout=30)
            got[r["data"] if r["type"] == sis.S_UNIDATA_REQUEST_REJECTED else b"confirm"] = r
        self.assertEqual(got[b"ttl"]["reason"], sis.UD_REJ_TTL_EXPIRED)
        self.assertEqual(got[b"waits"]["reason"], sis.UD_REJ_UNKNOWN)
        self.assertIn(b"confirm", got)
        whys = [e.get("why", "") for e in self.log_events() if e["event"] == "send-done" and not e["ok"]]
        self.assertEqual(sorted(whys), sorted(["the time to live ran out before the key: not keyed",
                                               "it waited send-wait-s (4 s) for its turn on the ALE link: not keyed"]))
        self.assertEqual([o["claim"] for o in self.bursts()], [cid], "neither waiting message was keyed")
        self.stop()

    def test_the_answer_keys_only_under_the_ale_grant(self):
        self.go()
        self.sim(f"SIMCALL {self.PEER} {self.SELF}")
        self.wait(lambda: any(l.startswith("TXFAIL") for l in self.ale_lines()), "the answer refused")
        fail = next(l for l in self.ale_lines() if l.startswith("TXFAIL"))
        self.assertIn("no standing grant for ale in service svc-a", fail)
        self.assertEqual(self.keys(), [], "nothing keyed without the grant")
        self.assertIsNone(self.ft897()["claim"], "the answer's claim is not kept")
        # The refused answer is in status.ale.last, for the kiosk: role called, result refused, with why.
        last = self.status()["ale"]["last"][0]
        self.assertEqual({k: last[k] for k in ("to", "service", "role", "result")},
                         {"to": self.PEER, "service": SVC_A, "role": "called", "result": "refused"})
        self.assertIn("no standing grant for ale in service svc-a", last["why"])
        self.grant("ale")
        self.sim(f"SIMCALL {self.PEER} {self.SELF}")
        self.wait(lambda: [l["role"] for l in self.status()["linked"]] == ["called"], "the called station linked")
        self.assertEqual({k: self.status()["ale"]["last"][0][k] for k in ("to", "role", "result")},
                         {"to": self.PEER, "role": "called", "result": "linked"})
        self.assertNotIn("reply_ms", self.status()["ale"]["last"][0], "the called station measures no reply")
        # The answer, phase by phase (docs/ale-link.md, "The answer's timing"): the call's decoded end (0.5 s before
        # CALLED) to ale-link's TX, the order, and gale-key's player start; their sum. No radio head: no gate, no
        # draws-send, no PTT on from a Pi; no stream: the receive path not measured.
        a = self.status()["ale"]["last"][0]
        self.assertTrue(400 <= a["answer_tx_ms"] <= 1500, a)
        self.assertTrue(0 <= a["answer_order_ms"] <= 1000, a)
        self.assertIsInstance(a["answer_play_ms"], float, a)
        self.assertEqual((a["answer_gate_ms"], a["answer_send_ms"], a["answer_ptt_ms"], a["answer_rx_ms"]),
                         (None, None, None, None), a)
        self.assertAlmostEqual(a["answer_sum_ms"], a["answer_tx_ms"] + a["answer_order_ms"] + a["answer_play_ms"],
                               delta=0.3)
        o = self.keys()[0]
        self.assertEqual({k: o.get(k) for k in ("kind", "control", "standing", "ale_answer", "channel", "final")},
                         {"kind": "air", "control": "automatic", "standing": "ale",
                          "ale_answer": {"to": self.SELF, "peer": self.PEER}, "channel": "N1", "final": False})
        claim = self.ft897()["claim"]
        self.assertEqual((claim["owner"], claim["kind"], claim["to"]), ("ale", "automatic", self.PEER))
        # The linked answer claim can only terminate this link.
        for state in ("calling", "acknowledging"):
            self.sim(f"SIMTX {state} {self.PEER}")
        self.wait(lambda: sum(l.startswith("TXFAIL") for l in self.ale_lines()) == 3, "two refusals")
        fails = [l for l in self.ale_lines() if l.startswith("TXFAIL")][1:]
        for f in fails:
            self.assertIn("covers only the answer to a call to this station's own address", f)
        self.assertEqual(len(self.keys()), 1)
        self.sim(f"SIMTX terminating {self.PEER}")
        self.wait(lambda: len(self.keys()) == 2, "called link termination")
        self.assertTrue(self.keys()[1]["ale_answer"] == o["ale_answer"])
        self.stop()

    def test_an_answer_to_a_call_not_to_our_own_address_is_refused(self):
        self.go()
        self.grant("ale")
        for line in (f"SIMCALL {self.PEER} TEST7", f"SIMCALL {self.PEER} @?@", f"SIMCALL QQ? {self.SELF}"):
            self.sim(line)
        self.wait(lambda: sum(l.startswith("TXFAIL") for l in self.ale_lines()) == 3, "three refusals")
        fails = [l for l in self.ale_lines() if l.startswith("TXFAIL")]
        self.assertIn("own svc-a address", fails[0])
        self.assertIn("own svc-a address", fails[1])
        self.assertIn("individual call", fails[2])
        self.assertEqual(self.keys(), [])
        self.stop()

    def test_refusals(self):
        # An ALE frame on a channel outside the service's table: the link is never asked for, nothing keys.
        t = service_table(SVC_A, **SERVICES[SVC_A])
        t["radio"].update(waveforms=["110a", "ale"], bands_hz=[[1_800_000, 2_000_000]],
                          data_segments_hz=[[1_800_000, 2_000_000]])
        t["messages"]["automatic_modes"] = ["routing", "ale"]
        self.ale_table(t)
        self.go()
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "hold_s": 60})
        self.assertTrue(rep["ok"], rep)
        self.wait(lambda: self.status()["ale"]["last"], "the link's refusal")
        last = self.status()["ale"]["last"][0]
        self.assertEqual(last["result"], "failed")
        self.assertIn("passband outside the bands of service svc-a", last["why"])
        self.assertIsNone(self.ft897()["claim"])
        self.assertNotIn(f"LINK {self.PEER}", self.ale_lines())
        # A frame no claim of the controller's asks for (another client of ale-link's port).
        self.sim(f"SIMTX calling {self.PEER}")
        self.wait(lambda: any(l.startswith("TXFAIL") for l in self.ale_lines()), "the frame refused")
        self.assertIn("no claim of this controller asks for a link", next(l for l in self.ale_lines() if l.startswith("TXFAIL")))
        self.assertEqual(self.keys(), [])
        # A claim's own refusals.
        for req, why in (({"to": "TEST2?"}, "individual ALE address"), ({"to": "@@@"}, "individual ALE address"),
                         ({"to": self.PEER, "kind": "receive"}, "an operator or automatic claim"),
                         ({"to": self.PEER, "kind": "automatic"}, "the ale grant covers only the answer")):
            r = self.ask(dict({"cmd": "claim", "service": SVC_A, "kind": "operator"}, **req))
            self.assertFalse(r["ok"], req)
            self.assertIn(why, r["reason"], req)
        # A message never keys under ale: an automatic send with only ale granted is rejected.
        # The send names its standing mode in its bound metadata; ale is never one.
        self.grant("ale")
        c = self.client(14)
        self.assertTrue(self.ask({"cmd": "sis_payload_mode", "service": SVC_A, "sap": 14,
                                  "sha256": hashlib.sha256(b"auto").hexdigest(),
                                  "payload_mode": "", "standing": "routing"})["ok"])
        c.send(b"auto", ttl=30)
        r = c.read(timeout=10)
        self.assertEqual(r["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("no standing grant for routing in service svc-a", self.status()["last"][0]["why"])
        self.assertEqual(self.keys(), [])
        self.stop()

    def test_the_ale_answer_step_grants_ale_and_steps_reads_it(self):
        """ALE ANSWER (docs/station-controller.md, "Local requests: the steps"): granted as DUMMY LOAD is
        confirmed, by the step's prepare and its typed answer; the steps row reads it back."""
        self.go()
        row = self.ask({"cmd": "steps"})["ale_answer"]
        self.assertEqual((row["ok"], row["applies"], row["services"], row["granted"]), (False, True, [SVC_A], []))
        self.assertIn("SETTINGS > STEPS > ALE ANSWER", row["why"])
        self.assertIn("service", self.ask({"cmd": "step_prepare", "step": "ale_answer"})["reason"])
        prep = self.ask({"cmd": "step_prepare", "step": "ale_answer", "service": SVC_A})
        self.assertTrue(prep["ok"], prep)
        self.assertEqual((prep["step"], prep["phrase"]), ("ale_answer", "ALE ANSWER"))
        self.assertIn("own address", prep["question"])
        self.assertEqual(self.keyer.orders("prepare")[-1]["kind"], "standing:ale")
        bad = self.ask({"cmd": "step", "step": "ale_answer", "token": prep["token"], "phrase": "y"})
        self.assertIn("not ALE ANSWER: nothing is granted", bad["reason"])
        self.assertIn("no ALE ANSWER step is prepared", self.ask({"cmd": "step", "step": "ale_answer", "token": "T-x",
                                                                  "phrase": "ALE ANSWER"})["reason"])
        self.assertEqual(self.keyer.orders("grant"), [], "nothing granted before the right answer")
        done = self.ask({"cmd": "step", "step": "ale_answer", "token": prep["token"], "phrase": "ALE ANSWER"})
        self.assertEqual((done["ok"], done["step"], done["mode"], done["service"]), (True, "ale_answer", "ale", SVC_A))
        self.assertEqual(self.keyer.grants, {(SVC_A, "ale")})
        self.wait(lambda: self.ask({"cmd": "steps"})["ale_answer"]["ok"], "the row reads it granted")
        self.assertEqual(self.ask({"cmd": "steps"})["ale_answer"]["granted"], [SVC_A])
        self.assertIn("no ALE ANSWER step is prepared", self.ask({"cmd": "step", "step": "ale_answer",
                                                                  "token": prep["token"], "phrase": "ALE ANSWER"})["reason"],
                      "a token is spent by its act")
        # The grant is used: an answer to a call to our own address keys under ale.
        self.sim(f"SIMCALL {self.PEER} {self.SELF}")
        self.wait(lambda: [l["role"] for l in self.status()["linked"]] == ["called"], "the answer")
        self.assertEqual(self.keys()[0]["standing"], "ale")
        self.stop()

    def test_without_the_program_no_link_is_made(self):
        self.start(until=lambda: self.radio.freq == NET_HZ)
        st = self.status()
        self.assertEqual((st["linked"], st["ale"]["running"]), ([], False))
        self.assertIn("ale-link is not set", st["ale"]["why"])
        r = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER})
        self.assertIn("ale-link is not set", r["reason"])
        row = self.ask({"cmd": "steps"})["ale_answer"]
        self.assertEqual((row["ok"], row["applies"]), (False, False))
        self.assertIn("not applicable: ale-link is not set", row["why"])
        r = self.ask({"cmd": "step_prepare", "step": "ale_answer", "service": SVC_A})
        self.assertIn("ALE ANSWER does not apply on this station", r["reason"])
        self.assertEqual(self.keyer.orders("prepare"), [])
        self.stop()


for _name in [n for n in dir(Controller) if n.startswith("test_")]:  # Controller's own run in Controller
    if _name not in AleLinkControl.__dict__:
        setattr(AleLinkControl, _name, None)



class ScanCue(AleLinkBase):
    """A call to this station heard on the scanner (MIL-STD-188-141B A.5.5.3.2; docs/station-controller.md,
    "A call heard on the scanner"): the controller moves the FT-897D to the channel, holds the scanner there,
    its ALE link control answers the call under the ale grant, and when the link ends the scanner is released
    and the schedule takes the radio back. Refused without the grant, while the radio is claimed, and on a
    dial no channel of the service holds; the cue ends after Twce when no call to this station follows."""

    def setUp(self):
        super().setUp()
        self.station = os.path.join(self.d, "station")
        write(os.path.join(self.station, "plans", "a.plan"),
              f"service {SVC_A}\nrate 8000000\nbw_khz 7000\ndwell 1.0\nscan_rate 2\n"
              f"window {NET2_HZ + 50000} {NET2_HZ} {NET_HZ}\nchan {NET2_HZ} A {SVC_A} auto\nchan {NET_HZ} N1 {SVC_A}\n")
        t = json.loads(pathlib.Path(self.services, SVC_A + ".json").read_text())
        t["receive"]["scan_plan"] = "plans/a.plan"
        self.ale_table(t)
        self.scan_dir = os.path.join(self.station, "local", "scan")
        self.scan_sock = os.path.join(self.d, "scan.sock")
        self.scanner = FakeScanner(self.scan_sock, self.scan_dir)
        self.scanner.cycle_s = 1.0  # Twce = 2 s

    def tearDown(self):
        self.scanner.close()
        super().tearDown()

    def go(self, **conf):
        super().go(**{"scanner-socket": self.scan_sock, **conf})
        r = self.ask({"cmd": "services_on", "on": [SVC_A]})
        self.assertTrue(r["ok"], r)
        self.wait(lambda: (self.ask({"cmd": "scan_status"})["receivers"][0]["scanner"] or {}).get("plan"), "a poll")
        time.sleep(0.6)  # the cue poll has its starting point

    def cue_status(self):
        return self.status()["scan_cue"]

    def unit_runner(self):
        r = StepsOnARadioHead.runner(self, "radios-har.json")
        r.host = {"station-dir": self.station}
        r.tables = {SVC_A: json.loads(pathlib.Path(self.services, SVC_A + ".json").read_text())}
        r.chans = {"A": [{"label": "A", "dial_hz": NET2_HZ, "mode": gale_rx.DEFAULT_MODE, "service": SVC_A}]}
        r.claims, r.grants = {}, {SVC_A: {"ale"}}
        r.ale = gale_rx.ale_ctl.Manager(r)
        r.ale.proc = object()
        r.cue, r.cue_last = None, []
        r.scan = gale_rx.scan_driver.ScanDriver(r)
        r.scan.cues.append({"khz": NET2_HZ / 1000.0, "service": SVC_A})
        r.conf["claim-max-s"] = 60
        r.cue_order = unittest.mock.Mock()
        return r

    def test_jitc_scan_release(self):
        # Table A-XV: Twce = 2 Ts. The scanner has already matched the TO word.
        for chps, cycle_s in ((2, 5), (5, 2)):
            for answered in (False, True):
                with self.subTest(chps=chps, answered=answered):
                    r = self.unit_runner()
                    r.scan.last = {"cycle_s": cycle_s}
                    r.poll_cues(10)
                    deadline = 10 + 2 * cycle_s
                    self.assertEqual(r.cue["until"], deadline)
                    r.cue_order.assert_called_once_with({"cmd": "scan_hold", "channel": "A",
                                                         "service": SVC_A, "seconds": 60 + 2 * cycle_s})
                    if answered:
                        r.claims[r.cat_radio()] = {"owner": "ale", "to": self.PEER}
                    r.poll_cues(deadline)
                    self.assertEqual(r.cue["answered"], answered)
                    self.assertEqual(r.cue_order.call_count, 1)
                    if answered:
                        r.poll_cues(deadline + 1)
                        self.assertEqual(r.cue_order.call_count, 1)
                        del r.claims[r.cat_radio()]
                    r.poll_cues(deadline + 2)
                    self.assertIsNone(r.cue)
                    self.assertEqual(r.cue_order.call_count, 2)
                    r.cue_order.assert_called_with({"cmd": "scan_release"})

    def test_unit_follows_cue_and_reads_back(self):
        r = self.unit_runner()
        r.ale.proc = unittest.mock.Mock()
        r.poll_cues(10)
        self.assertIsNotNone(r.cue, r.cue_last)
        r.park_file, r.park_file_refused, r.cat_stopped = None, False, False
        r.cat = unittest.mock.Mock()
        r.cat.tune.return_value = (NET2_HZ, gale_rx.DEFAULT_MODE)
        r.cat.diag.return_value = {}
        self.assertTrue(r.tune(r.current_target(r.clock.now()))["readback_ok"])
        r.cat.tune.assert_called_once_with(NET2_HZ, gale_rx.DEFAULT_MODE)
        self.assertEqual(r.at["source"], "scan cue")
        r.poll_cues(r.cue["until"] + 1)
        self.assertIsNone(r.cue)
        r.cue_order.assert_called_with({"cmd": "scan_release"})

    def test_unit_cue_refusals(self):
        r = self.unit_runner()
        row = r.chans["A"][0]
        r.claims[r.cat_radio()] = {}
        self.assertIn("claimed", r.cue_refusal(SVC_A, row))
        r.claims.clear()
        r.grants.clear()
        self.assertIn("no standing grant", r.cue_refusal(SVC_A, row))
        r.grants[SVC_A] = {"ale"}
        self.assertIn("2G ALE is disabled", r.cue_refusal(SVC_A, {**row, "ale_2g": False}))
        r.tables[SVC_A]["radio"]["auto_segments_hz"] = []
        self.assertIn("outside the automatic-control segments", r.cue_refusal(SVC_A, row))

    def test_a_call_heard_moves_the_transceiver_answers_and_resumes(self):
        self.go()
        self.grant("ale")
        self.assertEqual(self.radio.freq, NET_HZ)
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A)
        self.wait(lambda: self.radio.freq == NET2_HZ, "the FT-897D moved to the channel the call was heard on")
        st = self.cue_status()
        self.assertEqual({k: st["active"][k] for k in ("channel", "service", "answered")},
                         {"channel": "A", "service": SVC_A, "answered": False})
        self.assertEqual(self.ft897()["claim"], None, "a cue is not a claim: the answer takes the radio")
        self.wait(lambda: any(o.startswith("hold ") for o in self.scanner.orders()), "the scanner held on the channel")
        self.assertIn("hold 1 ", next(o for o in self.scanner.orders() if o.startswith("hold ")) + " ")
        # The call's words go on: the cue is kept, not taken twice.
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A)
        time.sleep(0.6)
        self.assertEqual(len([o for o in self.scanner.orders() if o.startswith("hold ")]), 1)
        # ale-link reads the whole call and answers it under the grant, on the channel.
        self.sim(f"SIMCALL {self.PEER} {self.SELF}")
        self.wait(lambda: [l["role"] for l in self.status()["linked"]] == ["called"], "linked as the called station")
        self.assertEqual(self.keys()[0]["channel"], "A")
        self.assertEqual(self.keys()[0]["standing"], "ale")
        self.wait(lambda: self.cue_status()["active"] and self.cue_status()["active"]["answered"], "the cue answered")
        time.sleep(2.5)  # past Twce: a cue that was answered waits for its link
        self.assertEqual(self.radio.freq, NET2_HZ)
        self.sim(f"SIMEND {self.PEER}")
        self.wait(lambda: self.cue_status()["active"] is None, "the cue ends with the link")
        self.wait(lambda: "release" in self.scanner.orders(), "the scanner released: it scans again")
        self.wait(lambda: self.radio.freq == NET_HZ, "the schedule has the radio back")
        self.assertEqual([x["result"] for x in self.cue_status()["last"][:2]], ["ended", "followed"])
        self.assertEqual(self.cue_status()["last"][0]["why"], "the link ended")
        # The cue's times, for the ALE leg's MEASURED lines: the word heard, the retune ordered, the tune finished.
        e = self.cue_status()["last"][0]
        for k in ("heard_at", "followed_at", "tuned_at"):
            self.assertRegex(e.get(k, ""), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", k)
        self.assertLessEqual(e["heard_at"], e["followed_at"])
        self.assertLessEqual(e["followed_at"], e["tuned_at"])
        self.stop()
        self.assert_no_frequency([("log", pathlib.Path(self.priv, "gale-rx.log").read_text())])

    def test_the_scanner_hold_is_asked_again_while_the_link_holds(self):
        """The cue's scanner hold (claim-max-s and Twce, here 2 s and 2 s) is asked again at half of it while the
        answer claim holds the link, so it never lapses under a link that outlives it; released at the link's end."""
        self.go(**{"claim-max-s": "2"})
        self.grant("ale")
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A)
        self.wait(lambda: self.radio.freq == NET2_HZ, "moved")
        self.sim(f"SIMCALL {self.PEER} {self.SELF}")
        self.wait(lambda: [l["role"] for l in self.status()["linked"]] == ["called"], "linked as the called station")
        time.sleep(7)
        holds = [o for o in self.scanner.orders() if o.startswith("hold ")]
        self.assertGreaterEqual(len(holds), 3, holds)
        self.assertTrue(all(o.split()[2] == "4" for o in holds), holds)
        self.assertEqual([l["role"] for l in self.status()["linked"]], ["called"], "the answer claim outlived hold_s")
        self.sim(f"SIMEND {self.PEER}")
        self.wait(lambda: self.cue_status()["active"] is None, "the cue ends with the link")
        self.wait(lambda: "release" in self.scanner.orders(), "the scanner released")
        self.stop()

    def test_a_call_opens_with_the_scanning_call(self):
        """A call to a station of a network that scans: LINK carries SCAN with Tsc = 2 Trw per channel of the
        service's scan plan (MIL-STD-188-141B A.5.5.3.1), and status.ale.last shows it."""
        self.go()
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "to": self.PEER, "hold_s": 100})
        self.assertTrue(rep["granted"], rep)
        self.wait(lambda: [l["to"] for l in self.status()["linked"]] == [self.PEER], "linked")
        self.assertIn(f"LINK {self.PEER} SCAN 1568", self.ale_lines(), "2 channels x 2 Trw")
        self.assertEqual(self.status()["ale"]["last"][0]["scan_call_ms"], 1568.0)
        self.stop()

    def test_no_call_to_this_station_ends_after_twce(self):
        self.go()
        self.grant("ale")
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A)
        self.wait(lambda: self.radio.freq == NET2_HZ, "moved")
        self.wait(lambda: self.cue_status()["active"] is None, "ended after Twce", timeout=10)
        self.assertEqual(self.cue_status()["last"][0]["why"], "no call to this station within Twce")
        self.wait(lambda: self.radio.freq == NET_HZ, "back to the schedule")
        self.wait(lambda: "release" in self.scanner.orders(), "the scanner released")
        self.assertEqual(self.keys(), [], "nothing keyed")
        self.stop()

    def test_cue_refusals(self):
        self.go()
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A)
        self.wait(lambda: self.cue_status()["last"], "the cue noted")
        self.assertIn("no standing grant for ale", self.cue_status()["last"][0]["why"])
        self.assertEqual(self.radio.freq, NET_HZ, "not moved without the grant")
        self.grant("ale")
        self.scanner.cue(PARK_HZ / 1000.0 + 3.0, SVC_A)  # a dial no channel of the service holds
        self.wait(lambda: len(self.cue_status()["last"]) == 2, "the second cue noted")
        self.assertIn("not a channel of svc-a", self.cue_status()["last"][0]["why"])
        rep = self.ask({"cmd": "claim", "service": SVC_A, "kind": "operator", "hold_s": 30})
        self.assertTrue(rep["granted"], rep)
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A)
        self.wait(lambda: len(self.cue_status()["last"]) == 3, "the third cue noted")
        self.assertEqual(self.cue_status()["last"][0]["why"], "the transceiver is claimed")
        self.ask({"cmd": "release", "claim": rep["claim"]})
        self.scanner.cue(NET2_HZ / 1000.0, SVC_A, age_s=30)  # a stale word: not acted on
        time.sleep(1.0)
        self.assertEqual(len(self.cue_status()["last"]), 3)
        self.assertEqual([o for o in self.scanner.orders() if o.startswith("hold")], [])
        self.stop()



class StatusFitsTheCoreRead(unittest.TestCase):
    """The controller's status, read as the core reads every controller reply (gale_key.cpp call_within: up to the
    first newline, at most 64 KiB; with no newline in that it reports "the controller didn't answer within 5000 ms (it
    answers when it accepts a send: stuck?)"). Choice 6 on 2026-12-03: after the reverse ARQ leg with its receipt,
    both stations' status had grown past 64 KiB, 52 KiB of it the 5066 node's records (status.arq tx, rx, bursts ...),
    and the core's ale_calls and MAIN read a controller that answered as one that did not. The plain status leaves the
    records out; {"cmd":"status","arq":"history"}, the walk's read, carries them."""

    CORE_READ = 64 * 1024  # gale_key.cpp call_within: buf.size() < 64 * 1024
    RECORDS = ("ack_timeouts", "requests", "tx", "rx", "refused", "resent", "turnarounds", "bursts", "breaks",
               "ale_ends", "link_ends")  # the node's records (arq_ctl.Manager's bounded deques)

    def setUp(self):
        import arq_ctl
        self.arq_ctl = arq_ctl
        self.root = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.root, True)
        r = object.__new__(gale_rx.Runner)
        r.lock, r.grants = threading.Lock(), {}
        r.conf, r.pdir, r.events = {}, self.root, []
        r.alc = gale_rx.AlcFeedback(r)
        r.log = lambda ev, **kw: r.events.append((ev, kw))
        r.radios, r.radios_why, r.claims, r.line, r.sends, r.tables = {}, None, {}, [], {}, {}
        r.last, r.heard, r.cue, r.cue_last, r.at, r.target, r.sched_deferred = [], [], None, [], None, None, None
        r.others, r.scan, r.sis, r.sis_why, r.ale = {}, None, None, "no SIS in this test", None
        r.arq = arq_ctl.Manager(r)
        self.fill(r.arq)
        self.r = r
        path = os.path.join(self.root, "c.sock")
        r.control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        r.control.bind(path)
        r.control.listen(4)
        self.addCleanup(r.control.close)
        self.path = path

    def fill(self, m):
        """Every record the node keeps, to its bound, each entry the size of choice 6's (Har, 2026-12-03: tx 680
        bytes, rx 242, requests 251, bursts 137, turnarounds 130)."""
        at = "2026-12-03T09:37:42.585Z"
        tx = {"at": at, "ordered_at": at, "done_at": at, "key_at": at, "ptt_on": at, "audio_start": at,
              "air_s": 2.4, "build_s": 0.08, "bytes": 1200, "control": "automatic", "standing": "ale",
              "result": "sent", "state": "data", "why": "", "lead_ms": 100.0, "lead_set_ms": 100,
              "lead_stamp": "ptt_up", "start_up_ms": 2.3,
              "frames": [{"type": "DATA-ONLY", "fsn": 2, "kind": "data", "bytes": 200, "sha256": "ab" * 32}],
              "mono": 1.0, "done_mono": 2.0}
        rx = {"at": at, "controller_utc": at, "fsn": 2, "result": "to the node", "sha256": "cd" * 32,
              "source": "live", "type": "DATA-ONLY"}
        req = {"submitted_at": at, "answered_at": at, "bytes": 956, "kind": "operator", "seconds": 50.3,
               "sha256": "ef" * 32, "state": "confirmed", "why": ""}
        burst = {"at": at, "carrier_at": at, "controller_utc": at, "source": "live"}
        turn = {"at": at, "basis": "carrier", "delivered_ms": 615.1, "key_end_at": at, "ms": 2603.0}
        small = {"at": at, "why": "the far station's node did not respond", "fsn": 2}
        for name in self.RECORDS:
            d = getattr(m, name)
            e = {"tx": tx, "rx": rx, "requests": req, "bursts": burst, "turnarounds": turn}.get(name, small)
            for _ in range(d.maxlen):
                d.append(dict(e))

    def core_read(self, req):
        """One request, read as the core reads it: (the reply object, None) or (None, the core's why)."""
        got = {}

        def client():
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(5.0)
            c.connect(self.path)
            c.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while b"\n" not in buf and len(buf) < self.CORE_READ:
                try:
                    n = c.recv(4096)
                except OSError:
                    break
                if not n:
                    break
                buf += n
            c.close()
            got["buf"] = buf

        t = threading.Thread(target=client)
        t.start()
        self.r.serve_control()
        t.join(10)
        buf = got.get("buf", b"")
        if b"\n" not in buf:
            return None, f"no answer within the core's read ({len(buf)} bytes read)"
        return json.loads(buf.split(b"\n", 1)[0]), None

    def test_the_records_kept_outgrow_the_core_s_read_whole(self):
        """The precondition of the stall: the node's records at their bounds are more than the core reads."""
        whole = json.dumps(self.r.arq.view())
        self.assertGreater(len(whole), self.CORE_READ)

    def test_controller_status_carries_power(self):
        import gale_power
        root = pathlib.Path(self.root)
        sim = gale_power.SimProvider(root / "ups")
        sim.write(sim.path, source="battery", charge_pct=84, runtime_s=1380)
        service = gale_power.PowerService(sim, unittest.mock.Mock(), root, self.fail)
        with unittest.mock.patch.object(gale_rx, "POWER_DIR", self.root):
            self.assertEqual(self.r.req_status()["power"]["state"], "unknown")
            service.tick()
            reply, why = self.core_read({"cmd": "status"})
            self.assertIsNone(why)
            self.assertEqual(reply["power"], json.loads(service.status.read_text()))
            self.assertEqual(reply["power"]["line"], "POWER: BATTERY 84 %, 23 MIN")

    def test_the_plain_status_answers_the_core_with_the_records_full(self):
        rep, why = self.core_read({"cmd": "status"})
        self.assertIsNone(why, "the core reads the status whole")
        self.assertTrue(rep["ok"])
        self.assertIs(rep["arq"]["history"], False)
        self.assertEqual(set(self.arq_ctl.HISTORY), set(self.RECORDS))
        self.assertFalse(set(self.RECORDS) & set(rep["arq"]), "no record of the node's in the plain status")
        for k in ("running", "ready", "why", "link", "air", "test_drop", "physical", "breaking", "test_hold"):
            self.assertIn(k, rep["arq"], "the node's state stays in the plain status")
        self.assertLess(len(json.dumps(rep["arq"])), 4096, "the node's part is small, however long it has run")

    def test_the_walk_s_read_carries_the_records(self):
        rep = self.r.control_answer({"cmd": "status", "arq": "history"})
        self.assertIs(rep["arq"]["history"], True)
        for k in self.RECORDS:
            self.assertEqual(len(rep["arq"][k]), getattr(self.r.arq, k).maxlen, k)
        self.assertNotIn("mono", rep["arq"]["tx"][0], "the monotonic stamps stay inside")
        for other in ({"cmd": "status", "arq": "all"}, {"cmd": "status", "arq": True}):
            self.assertIs(self.r.control_answer(other)["arq"]["history"], False, other)


# ScanCue runs its own tests only, not the Controller tests it takes its set-up from.
for _name in [n for n in dir(Controller) if n.startswith("test_") and n not in vars(ScanCue)]:
    setattr(ScanCue, _name, None)

class FlushCpuAccounting(unittest.TestCase):
    def test_service_mover_held_before_start_and_cpu_reported(self):
        # A launcher waiting for a different PID, like systemd-run --pipe.
        worker = "import os, sys; print(os.getpid(), flush=True); assert sys.stdin.read(1) == '1'; print(0.25)"
        launcher = "import subprocess, sys; sys.exit(subprocess.call([sys.executable, '-c', sys.argv[1]]))"
        totals = []
        p = gale_rx.FlushProcess([sys.executable, "-c", launcher, worker], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, account=totals.append)
        try:
            p.send_signal(signal.SIGSTOP)
            deadline = time.monotonic() + 5
            while p.worker_pid is None and time.monotonic() < deadline:
                self.assertIsNone(p.poll())
                time.sleep(0.01)
            self.assertIsNotNone(p.worker_fd)
            self.assertNotEqual(p.pid, p.worker_pid)
            self.assertIsNone(p.poll())
            p.send_signal(signal.SIGCONT)
            while p.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(p.poll(), 0)
            self.assertEqual(totals, [0.25])
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(5)


    def test_finished_mover_reports_cpu_before_reaping(self):
        totals = []
        p = gale_rx.FlushProcess(
            [sys.executable, "-c", "import time; end = time.process_time() + 0.15\nwhile time.process_time() < end: pass"],
            account=totals.append,
        )
        try:
            deadline = time.monotonic() + 5
            while p.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(p.poll(), 0)
            self.assertEqual(len(totals), 1)
            self.assertGreaterEqual(totals[0], 0.1)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()


class NoRadio(Base):
    """radio = none: the controller of a computer with no radio (docs/station-controller.md, "No radio")."""

    REFUSED = ({"cmd": "claim", "service": "svc-a"}, {"cmd": "tune", "service": "svc-a"}, {"cmd": "release"},
               {"cmd": "prepare", "kind": "standing:routing"}, {"cmd": "grant"}, {"cmd": "revoke"}, {"cmd": "key"},
               {"cmd": "step_prepare", "step": "bench"}, {"cmd": "step", "step": "dummy_load"}, {"cmd": "steps"},
               {"cmd": "frontend"}, {"cmd": "tx_read"}, {"cmd": "radio"}, {"cmd": "rx_status"},
               {"cmd": "eeprom_read"}, {"cmd": "scan_hold"}, {"cmd": "scan_record"}, {"cmd": "audio"},
               {"cmd": "audio_set"}, {"cmd": "voice_audio"}, {"cmd": "sis_payload_mode"}, {"cmd": "arq_tx_mode"},
               {"cmd": "arq_test_drop"}, {"cmd": "payload_test_park"}, {"cmd": "ale_lqa_channel"},
               {"cmd": "a-request-added-later"})

    def no_radio(self, **kw):
        kw.setdefault("radio", "none")
        kw.setdefault("scu17-serial", "")
        kw.setdefault("audio-card", "NOCARD")
        self.sock = os.path.join(self.d, "c.sock")
        self.conf(**{"control-socket": self.sock, "live-socket": os.path.join(self.d, "l.sock"), **kw})

    def test_serves_its_socket_opens_nothing_and_refuses_every_order(self):
        self.no_radio()
        p = self.start_tool("run")
        try:
            end = time.monotonic() + 30
            while not os.path.exists(self.sock):
                self.assertIsNone(p.poll(), "the controller stopped")
                self.assertLess(time.monotonic(), end, "no control socket")
                time.sleep(0.1)
            status = ask_unix(self.sock, {"cmd": "status"})
            self.assertTrue(status["ok"] and status["no_radio"], status)
            self.assertEqual(status["connected"], {"radio": False, "sound_card": False, "receiver": False})
            self.assertEqual(status["radios"], [])  # the radio table on this computer is not read
            self.assertIn("no radio is connected", status["why"])
            self.assertEqual(status["sis"]["sockets"], [])
            self.assertEqual(ask_unix(self.sock, {"cmd": "scan_status"})["receivers"], [])
            for req in self.REFUSED:
                out = ask_unix(self.sock, req)
                self.assertFalse(out["ok"], req)
                self.assertIn("no radio is connected", out["reason"], req)
            time.sleep(1.5)  # passes of the loop, in which a recorder or a tune would start
        finally:
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.bad_opens(), [])
        self.assertFalse(os.path.exists(self.env["FAKE_ARECORD_LOG"]), "a recorder ran")
        self.assertFalse(os.path.exists(os.path.join(self.d, "l.sock")))
        self.assertEqual(self.keyer.requests, [], "gale-key was asked")
        events = {e.get("event") for e in self.log_events()}
        self.assertNotIn("cat-open", events)
        self.assertNotIn("arecord-start", events)

    def test_an_unknown_value_is_a_stop_never_none(self):
        for value in ("None", "no", "off", "nonexistent"):
            self.no_radio(radio=value)
            self.assertEqual(self.run_tool("run").returncode, 2, value)
            self.assertFalse(os.path.exists(self.sock))
            p = self.run_tool("preflight")
            self.assertEqual(p.returncode, 2, value)
            self.assertFalse(json.loads(p.stdout)["ok"])
            self.assertEqual(self.run_tool("check").returncode, 2, value)

    def test_a_configured_radio_still_needs_its_serial_and_its_card(self):
        for missing in ({"scu17-serial": ""}, {"scu17-serial": "TEST", "audio-card": "NOCARD"}):
            self.no_radio(radio="", **missing)
            self.assertEqual(self.run_tool("run").returncode, 2, missing)
            self.assertFalse(os.path.exists(self.sock))

    def test_preflight_and_check_say_that_there_is_no_radio(self):
        self.no_radio()
        for cmd in ("preflight", "check"):
            p = self.run_tool(cmd)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("no radio is connected", json.loads(p.stdout)["radio"])


def core_words(why):
    """The words the core puts in front of a reason for a frame that did not go out whole: a copy of
    unsent_words(why, undelivered=false) in mARScom-network host/controller.inc (06652fc). Change it with that one."""
    if why.startswith(("cut on the air: ", "cut: ", "keyed, then cut short: ")):
        return "stopped on the air"
    if "may have gone out" in why or "may have partly transmitted" in why:
        return "may have gone out"
    if why.startswith("keyed, then: "):
        return "keyed with a fault"
    return "not keyed"


class CoreWords(unittest.TestCase):
    """Each reason of gale-key and gale-rx for a send that did not succeed reads true after the core's words."""

    def setUp(self):
        import gale_key
        self.gk = gale_key
        self.d = tempfile.mkdtemp(prefix="core-words-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.d, True)

    def key(self, player="exec sleep 5", seconds=0.2, rechecks=(), unkey_request=False, off_fails=False, **extra):
        """gale_key.key_and_play with a stand-in PTT line, player and watchdog: (exit, reason). rechecks: what each
        recheck gives (the first one runs before PTT on; an exception is raised), then None."""
        gk = self.gk
        exe = os.path.join(self.d, "player")
        write(exe, f"#!/bin/sh\n{player}\n", 0o755)
        answers = list(rechecks)

        def recheck(st=None):
            a = answers.pop(0) if answers else None
            if isinstance(a, Exception):
                raise a
            return a

        class Ptt:
            method = "rts"

            def ready(self):
                return None

            def ptt_on(self):
                pass

            def check(self):
                return None

            def ptt_off(self, budget=0):
                if off_fails:
                    raise OSError("the line stays high")

        rfd, wfd = os.pipe()  # key_and_play closes the watchdog's end
        self.addCleanup(os.close, rfd)
        wd = types.SimpleNamespace(pid=1, returncode=None, poll=lambda: None, wait=lambda timeout=None: 0)
        o = argparse.Namespace(device="plughw:CARD=FAKE,DEV=0", port=None, playback_s=seconds + 5, recheck=recheck,
                               unkey_poll=lambda: unkey_request, played_start=None, start_up=None, ptt_on=None, **extra)
        log = gk.KeyLog(os.path.join(self.d, "key.log"))
        with unittest.mock.patch.multiple(gk, player_path=lambda: exe, start_watchdog=lambda o, port: (wd, wfd),
                                          threads=lambda: 1, device_start_up=lambda *a: 0.0, RECHECK_S=0.05,
                                          UNKEY_BUDGET_S=0.1):
            code, reason, _, _ = gk.key_and_play(o, Ptt(), os.path.join(self.d, "burst.wav"), seconds, log, {})
        return code, reason

    def test_the_keyed_mark_is_set_at_ptt_on_only(self):
        """Service._key's error handlers read it (on_keyed): nothing before PTT on reads as keyed."""
        marks = []
        kw = {"on_keyed": lambda: marks.append(1)}
        self.assertEqual(self.key(rechecks=("EMCON is on",), **kw)[0], self.gk.EXIT_FAILED)
        with unittest.mock.patch.object(self.gk.services, "ale_slot_fits", lambda *a: False):
            self.assertEqual(self.key(slot_answer={"call": "x"}, **kw)[0], self.gk.EXIT_REFUSED)
        self.assertEqual(marks, [])
        self.assertEqual(self.key(**kw)[0], self.gk.EXIT_OK)
        self.assertEqual(marks, [1])

    def reply(self, code, reason):
        """The service's reply for what key_and_play returned (Service._key: EXIT_FAILED is not keyed)."""
        return {"exit": code, "keyed": code != self.gk.EXIT_FAILED, "reason": reason}

    def burst_why(self, rep):
        """BURST.key.json's why, as gale-key writes it for the core."""
        svc = object.__new__(self.gk.Service)
        svc.hc = types.SimpleNamespace(outbox=self.d)
        svc.log = types.SimpleNamespace(write=lambda *a, **kw: None)
        svc.write_result("B-1.wav", rep)
        with open(os.path.join(self.d, "B-1.key.json")) as f:
            return json.load(f)["why"]

    def runner(self):
        r = object.__new__(gale_rx.Runner)
        r.finished = []
        r.alc = types.SimpleNamespace(finish=lambda *a: None)
        r.claim_by_id = lambda c: None

        def finish(s, result, why, reason=None):
            r.sends.pop(s["send"])
            r.finished.append((result, why))
        r.finish = finish
        return r

    def answer_why(self, sent, rep, err=None):
        """The controller's why for gale-key's answer to its key order."""
        r = self.runner()
        r.sends = {1: {"send": 1, "claim": "C-1"}}
        r.order_done(1, sent, rep, err)
        return r.finished[0][1]

    def unanswered(self, result):
        """The controller's (result, why) for an order gale-key never answered; result: its result file, or None."""
        r = self.runner()
        wav = os.path.join(self.d, "U-1.wav")
        if result is not None:
            write(gale_rx.result_path(wav), json.dumps(result), 0o644)
        r.sends = {1: {"send": 1, "claim": "C-1", "state": "unknown", "until": 0.0, "wav": wav}}
        r.lock, r.done, r.sis_ask_at, r.step = threading.Lock(), [], None, None
        for name in ("poll_later", "poll_gate", "tuner_retry", "arq_emcon_watch", "release_deferred",
                     "release_held_past", "poll_link_waits"):
            setattr(r, name, lambda *a: None)
        r.grant = lambda: None
        r.poll_controller(1.0)
        return r.finished[0]

    def both(self, code, reason):
        """The reason by both ways to the core: gale-key's result file, and the controller's answer."""
        rep = self.reply(code, reason)
        return self.burst_why(rep), self.answer_why(True, rep)

    def assertPttWarning(self, code, reason):
        self.assertEqual(code, self.gk.EXIT_UNKEY)
        self.assertTrue(reason.startswith("PTT OFF COULD NOT BE SENT: switch the radio off, it may still transmit"),
                        reason)
        for why in self.both(code, reason):
            self.assertTrue(why.startswith("keyed, then: PTT OFF COULD NOT BE SENT: "), why)
            self.assertEqual(core_words(why), "keyed with a fault", why)

    def test_played_and_ptt_off_not_sent_warns_first(self):
        code, reason = self.key(off_fails=True)
        self.assertPttWarning(code, reason)
        self.assertTrue(reason.endswith("); played"), reason)

    def test_cut_and_ptt_off_not_sent_does_not_say_stopped(self):
        code, reason = self.key(seconds=5, rechecks=(None, "EMCON is on"), off_fails=True)
        self.assertPttWarning(code, reason)
        self.assertTrue(reason.endswith("); cut: EMCON is on"), reason)

    def test_a_player_that_exits_keyed_reads_stopped_on_the_air(self):
        code, reason = self.key(player="echo no card >&2; exit 1")
        self.assertEqual(reason, "player exited 1: no card")
        for why in self.both(code, reason):
            self.assertEqual(why, "keyed, then cut short: player exited 1: no card")
            self.assertEqual(core_words(why), "stopped on the air")

    def test_an_error_before_ptt_is_no_cut(self):
        code, reason = self.key(rechecks=(OSError("no table"),))
        self.assertEqual((code, reason), (self.gk.EXIT_FAILED, "OSError: no table; not keyed"))
        for why in self.both(code, reason):
            self.assertEqual(core_words(why), "not keyed", why)

    def test_no_answer_and_no_result_may_have_gone_out(self):
        result, why = self.unanswered(None)
        self.assertEqual((result, why),
                         ("refused", "gale-key did not answer and wrote no result: the frame may have gone out"))
        self.assertEqual(core_words(why), "may have gone out")

    def test_every_reason_of_both_tools(self):
        stopped, fault, not_keyed = "stopped on the air", "keyed with a fault", "not keyed"
        for kw, words in ((dict(rechecks=("EMCON is on",)), not_keyed),
                          (dict(rechecks=(ValueError("x" * 400),)), not_keyed),
                          (dict(seconds=5, rechecks=(None, "EMCON is on")), stopped),
                          (dict(seconds=5, rechecks=(None, OSError("gone"))), stopped),
                          (dict(seconds=5, unkey_request=True), stopped),
                          (dict(player="exit 1"), stopped),
                          (dict(player="exit 0", seconds=5), stopped),  # the sound card played too fast
                          (dict(off_fails=True), fault),
                          (dict(player="exit 1", off_fails=True), fault)):
            with self.subTest(**kw):
                code, reason = self.key(**kw)
                for why in self.both(code, reason):
                    self.assertEqual(core_words(why), words, why)
        restart = self.burst_why({"exit": 1, "keyed": False,
                                  "reason": "gale-key restarted mid-key; may have partly transmitted"})
        self.assertEqual(core_words(restart), "may have gone out")
        for sent, rep, err in ((False, None, "no socket"), (True, {"ok": False, "reason": "busy: keyed"}, None)):
            why = self.answer_why(sent, rep, err)
            self.assertEqual(core_words(why), not_keyed, why)
        self.assertEqual(self.unanswered({"result": "refused", "why": "keyed, then cut short: cut: EMCON is on"}),
                         ("refused", "keyed, then cut short: cut: EMCON is on"))
        self.assertEqual(self.unanswered({"result": "keyed", "why": ""}), ("keyed", ""))

    def arq_why(self, tag, sent, rep, err=None):
        """What the controller tells the 5066 node's air (RadioAir.done) for a frame that was not reported keyed."""
        r = object.__new__(gale_rx.Runner)
        told = []
        air = types.SimpleNamespace(kind="radio", busy={"n": 7, "claim": "C-1"},
                                    done=lambda n, keyed, why, **kw: told.append((keyed, why)))
        r.arq = types.SimpleNamespace(air=air)
        r.alc = types.SimpleNamespace(finish=lambda *a: None)
        r.ale, r.claim_by_id, r.log = None, lambda c: None, lambda *a, **kw: None
        r.arq_cancel_go = lambda n: None
        r.arq_key_done(tag, 7, sent, rep, err)
        self.assertIs(told[0][0], False)  # never counted as sent, so the node is told as before
        return told[0][1]

    def operator_reads(self, why):
        """arq_ctl's sentence for a request whose one transmission ended so (mARScom-link, tools/arq_ctl.py)."""
        text = gale_rx.arq_ctl.reject_text([{"result": "refused", "why": why}], "the node's why")
        return text.split(":", 1)[0]

    def test_arq_frames_of_gale_key(self):
        no, unsure = "this station did not transmit", "this station has no confirmed transmission"
        replies = [(self.reply(*self.key(**kw)), want) for kw, want in (
            (dict(seconds=5, rechecks=(None, "EMCON is on")), unsure),
            (dict(player="exit 1"), unsure),
            (dict(off_fails=True), unsure),
            (dict(rechecks=("EMCON is on",)), no),
            (dict(rechecks=(OSError("no table"),)), no))]
        replies.append(({"exit": 2, "keyed": False, "reason": "busy: keyed"}, no))
        for rep, want in replies:
            with self.subTest(rep=rep):
                why = self.arq_why("arq", True, rep)
                self.assertEqual(why.startswith("not keyed: "), want == no, why)
                self.assertEqual(self.operator_reads(why), want, why)
        why = self.arq_why("arq", True, None, "timed out")
        self.assertEqual(why, "gale-key did not answer (timed out): the frame may have gone out")
        self.assertEqual(self.operator_reads(why), unsure)
        why = self.arq_why("arq", False, None, "no socket")
        self.assertEqual(why, "not keyed: gale-key did not take the order (no socket)")
        self.assertEqual(self.operator_reads(why), no)

    def test_arq_frames_of_a_radio_head(self):
        no, unsure = "this station did not transmit", "this station has no confirmed transmission"
        head = gale_rx.radio_head
        halted = " " + head.HALTED_NOW
        cases = [(None, 11, head.MAY_HAVE_GONE.format(code=11), None, unsure),
                 (None, 0, head.WATCH_CUT + halted, "not known", unsure),
                 (None, 11, head.WATCH_NO_WORD + halted, None, unsure),
                 (None, 0, "EMCON is on: not known, may have gone out." + halted, "not known", unsure),
                 (False, 0, "cut on the air: EMCON is on. Part or all of the frame may have gone out.", "cut", unsure),
                 (False, None, "EMCON is on: the frame was stopped before PTT on, and nothing was keyed",
                  "not keyed", no),
                 (False, 2, "the radio is not where the order says: not keyed", None, no),
                 (False, None, head.WATCH_NOT_THERE, None, no)]
        cases += [(False, code, text, None, no) for code, text in head.SEND_NOT_KEYED_WHY.items()]
        for keyed, code, text, emcon, want in cases:
            with self.subTest(text=text):
                out = head.Outcome(keyed, code, text)
                out.emcon = emcon
                why = self.arq_why("arq-unit", True, (out, time.time(), SVC_A))
                self.assertEqual(why, f"not keyed: {text}" if want == no else text)
                self.assertEqual(self.operator_reads(why), want, why)


# Keep the cases and shared fixtures here. Each manifest entry runs its
# own classes so the long real-time fixtures can run in separate processes.
TEST_PARTS = {
    "ale_link": ("AleLinkBase", "AleLinkControl", "ScanCue", "AleOutcomes", "AleTiming"),
    "controller": ("ClaimRecovery", "Controller", "StepsOnScreen", "ScannerUnder", "ServicesOnWithoutScanner",
                   "ChannelTableOfRecord", "ChannelsReload", "WwvHold", "UnitArqGate", "UnitAleGrant"),
    "recorder": ("Recorder",),
    "store": ("Store", "Settled", "MoverHold", "CutEnd", "Overlap"),
}


def load_part(loader, part):
    return loader.loadTestsFromNames(TEST_PARTS[part], sys.modules[__name__])


def load_tests(loader, suite, pattern):
    moved = {name for group in TEST_PARTS.values() for name in group}
    return loader.suiteClass(test for cases in suite for test in cases if type(test).__name__ not in moved)


if __name__ == "__main__":
    unittest.main(verbosity=1)
