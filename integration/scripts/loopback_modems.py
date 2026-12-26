#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Software loopback with the programs that scripts/install.sh installed, at their installed paths.
It writes files and runs programs: no radio, no serial port and no sound device.

  loopback_modems.py WORK            110A, 110B App. C and 110D bursts by gale-tx, each decoded by the
                                     verdict hook to the same bytes; a 2G ALE call by two ale-link
                                     programs, linked, and the call decoded by ale-rx
  loopback_modems.py WORK raw48 OUT  one 110A burst as raw 48 kHz audio into OUT, for tools/rtp_send.py --input
"""
import json
import os
import re
import select
import socket
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import resample_poly

HOME = Path.home()
TOOLS = HOME / ".local/share/marscom-install/station/tools"
BIN = HOME / ".local/lib/greybeard-ale/rx-sched/bin"
ENGINE = HOME / "greybeard-ale/bin"
PAYLOAD = b"LOOPBACK 0123456789 " + bytes(range(256)) * 1
RATE = 8000
BLOCK = 80  # 10 ms


def fail(message):
    print("FAIL:", message)
    raise SystemExit(1)


def burst(work, waveform, mode, name):
    """gale-tx's WAV, with the environment of the controller's unit (tools/radio_install.py)."""
    payload, out = work / f"{name}.bin", work / f"{name}.tx.wav"
    payload.write_bytes(PAYLOAD)
    env = {**os.environ, "GALE_M110A_TX_FILE": str(BIN / "m110a_tx_file"), "GALE_APPC_TX": str(BIN / "appc_tx"),
           "GALE_M110D_TX": str(BIN / "m110d_tx")}
    p = subprocess.run([sys.executable, "-I", str(TOOLS / "gale_tx.py"), "--waveform", waveform, "--mode", mode,
                        "--in", str(payload), "--out", str(out)], env=env, capture_output=True, text=True)
    if p.returncode:
        fail(f"gale-tx {waveform} {mode}: {p.stderr.strip()}")
    return out


def capture(work, tx, name):
    """The burst as a recording: a second of faint noise each side."""
    sr, x = wavfile.read(tx)
    if sr != RATE:
        fail(f"gale-tx wrote {sr} Hz")
    noise = np.random.default_rng(1)
    pad = lambda: np.round(noise.normal(0, 3, 2 * RATE)).astype(np.int16)
    out = work / f"20000101T000000Z_{name}.wav"
    wavfile.write(out, sr, np.concatenate([pad(), x.astype(np.int16), pad()]))
    return out


def modem(work, waveform, mode, name):
    wav = capture(work, burst(work, waveform, mode, name), name)
    env = {**os.environ, "GALE_M110A_RX": str(ENGINE / "m110a_rx"), "GALE_M110D_RX": str(ENGINE / "m110d_rx")}
    p = subprocess.run([sys.executable, "-I", str(TOOLS / "modem_verdict.py"), str(wav)], env=env,
                       capture_output=True, text=True, timeout=1200)
    listing = wav.with_suffix(".modems.json")
    if p.returncode or not listing.is_file():
        fail(f"{name}: the verdict hook: exit {p.returncode}: {(p.stderr or p.stdout)[-2000:]}")
    verdicts = json.loads(listing.read_text())["verdicts"]
    good = [v for v in verdicts if v.get("payload_file") and (work / v["payload_file"]).read_bytes() == PAYLOAD]
    if not good:
        fail(f"{name}: the payload did not come back: {json.dumps(verdicts)[:3000]}")
    v = good[0]
    print(f"PASS: {name} {mode}: {len(PAYLOAD)} bytes back bit-exact as {v['waveform']}, result {v['result']}")
    return v


class Station:
    """One ale-link: its audio on stdin, its orders on the control socket, its frames as WAV files."""

    def __init__(self, work, name, port):
        self.name, self.tx = name, work / f"tx-{name}"
        self.tx.mkdir()
        self.log = open(work / f"ale-link-{name}.log", "w+")
        self.p = subprocess.Popen([str(BIN / "ale-link"), "--self", name, "--control", f"127.0.0.1:{port}",
                                   "--tx-dir", str(self.tx), "--rate", str(RATE)],
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.log)
        for _ in range(50):
            try:
                self.s = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            fail(f"ale-link {name} has no control socket")
        self.buf, self.said, self.heard = b"", [], np.zeros(0, np.int16)

    def lines(self):
        while select.select([self.s], [], [], 0)[0]:
            got = self.s.recv(4096)
            if not got:
                fail(f"ale-link {self.name} closed its control socket")
            self.buf += got
        *full, self.buf = self.buf.split(b"\n")
        return [x.decode().strip() for x in full]


def ale(work):
    a, b = Station(work, "TSA", 47911), Station(work, "TSB", 47912)
    noise = np.random.default_rng(2)
    calls, sending, ordered = [], [], False  # sending: [end sample, sender, frame number]
    n, start = 0, time.monotonic()
    try:
        while n < 90 * RATE:
            if not ordered and n >= 3 * RATE:
                a.s.sendall(b"LINK TSB\n")
                ordered = True
            for st, other in ((a, b), (b, a)):
                for line in st.lines():
                    st.said.append(line)
                    m = re.match(r"TX (\d+) (\S+) (\S+) (\S+) (\d+)", line)
                    if m:
                        sr, x = wavfile.read(m[4])
                        if sr != RATE:
                            fail(f"ale-link wrote {sr} Hz")
                        if st is a and m[2] == "calling":
                            calls.append(Path(m[4]))
                        other.heard = np.concatenate([other.heard, x.astype(np.int16)])
                        sending.append([n + len(x), st, m[1]])
            for st in (a, b):
                block = np.round(noise.normal(0, 3, BLOCK)).astype(np.int16)
                take = st.heard[:BLOCK]
                block[:len(take)] += take
                st.heard = st.heard[BLOCK:]
                st.p.stdin.write(block.tobytes())
                st.p.stdin.flush()
            n += BLOCK
            for item in [i for i in sending if i[0] <= n]:
                sending.remove(item)
                item[1].s.sendall(f"TXDONE {item[2]} end={time.time():.3f}\n".encode())
            if all(any(x.startswith("LINKED ") for x in st.said) for st in (a, b)):
                break
            time.sleep(max(0.0, start + n / RATE - time.monotonic()))
        said = {st.name: st.said for st in (a, b)}
        if not all(any(x.startswith("LINKED ") for x in v) for v in said.values()):
            fail(f"no ALE link: {said}")
        if not any(x.startswith("CALLED TSA ") for x in b.said):
            fail(f"the call was not reported: {said}")
        # A frame file ends at its last tone: the decoder gives the last word on the audio after it.
        p = subprocess.run([str(BIN / "ale-rx"), str(capture(work, calls[0], "ale-call"))], capture_output=True,
                           text=True, timeout=120)
        words = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
        chars = [w.get("chars") for w in words]
        if "TSA" not in chars or "TSB" not in chars:
            fail(f"ale-rx did not decode the call: {p.stdout[-2000:]} {p.stderr[-500:]}")
        print("PASS: ALE call: TSA and TSB linked by ale-link, and ale-rx decodes both addresses of the call")
    finally:
        for st in (a, b):
            st.p.kill()
            st.p.wait()


def main():
    work = Path(sys.argv[1])
    work.mkdir(parents=True, exist_ok=True)
    if sys.argv[2:3] == ["raw48"]:
        sr, x = wavfile.read(burst(work, "110a", "600S", "live"))
        y = resample_poly(x.astype(float), 6, 1)
        quiet = np.zeros(3 * 48000)
        np.clip(np.concatenate([quiet, y, quiet]), -32768, 32767).astype("<i2").tofile(sys.argv[3])
        return
    for waveform, mode, name in (("110a", "600S", "m110a"), ("110b-appc", "C3200S", "appc"), ("110d", "D6S", "m110d")):
        v = modem(work, waveform, mode, name)
        if v["result"] != "real":
            fail(f"the content check did not verify the {name} burst: {v}")
    burst(work, "110a", "600H", "harris")
    print("PASS: gale-tx 600H (m110a_tx)")
    ale(work)


if __name__ == "__main__":
    main()
