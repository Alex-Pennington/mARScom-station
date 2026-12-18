#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""CPU cost of gale-rx's decoders, per decoder and mode, and of its whole post-net decode, on
synthetic audio only (no recording of the air). docs/rx-scheduler.md section 4a.

  python3 -I tests/bench_gale_rx_cpu.py BIN WORK [--net-s 3600] [--only modes|net]

BIN holds m110a_rx, m110d_rx, modem_tx_wav (modem repo) and ale-rx, appc_rx, appc_tx,
make_ale_wav (this repo). WORK is a scratch directory (made). CPU is user+sys of the children,
from getrusage, so it holds at any nice level and any load: it is CPU time, not wall time.

modes: one file per decoder and mode, a burst in white noise, decoded as gale-rx runs that
       decoder; prints CPU-s per audio-s.
net:   one synthetic net recording of --net-s seconds (48 kHz mono FLAC, a sidecar saying
       kind net, closed): white noise with ALE calls, 110A messages in every rate, 110D and
       110B Appendix C bursts mixed in, then `gale_rx.py decode` on it with the real decoders;
       prints the decode's CPU-s, wall s and CPU-s per audio-s. That is the budget figure: it
       includes the 110A offset search on every burst candidate and the content check.
"""
import argparse
import glob
import json
import os
import resource
import subprocess
import sys
import time
import wave

import numpy as np
from scipy.signal import resample_poly

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOLS = os.path.join(REPO, "tools")
sys.path.insert(0, TOOLS)
import gale_flac  # noqa: E402
import m110a_check as mc  # noqa: E402

M110A_MODES = ("75S", "75L", "150S", "150L", "300S", "300L", "600S", "600L", "1200S", "1200L", "2400S", "2400L")
APPC_MODES = ("3200S", "3200L", "4800S", "6400S")
INTEROP = os.path.expanduser("~/pennington_m110a_demod/excluded_from_git/interop-110D-AppD-2026-09-08")
M110D_FILES = ("05_WID01_150bps_BPSK_SHORT", "13_WID03_600bps_BPSK_SHORT", "53_WID13_2400bps_QPSK_SHORT",
               "29_WID07_4800bps_8PSK_SHORT", "41_WID10_9600bps_64QAM_SHORT")
NOISE_RMS = 300.0  # int16 counts: the noise floor of the synthetic band


def child_cpu():
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def run_timed(argv, **kw):
    c0, t0 = child_cpu(), time.monotonic()
    p = subprocess.run(argv, capture_output=True, **kw)
    return p, child_cpu() - c0, time.monotonic() - t0


def read_wav(path):
    with wave.open(path) as w:
        sr, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        x = np.frombuffer(w.readframes(n), "<i2").astype(np.float64)
    if ch > 1:
        x = x.reshape(-1, ch)[:, 0]
    return x, sr


def write_wav(path, x, sr):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes())


def to_rate(x, sr, want):
    if sr == want:
        return x
    g = np.gcd(sr, want)
    return resample_poly(x, want // g, sr // g)


def scaled(sig, snr_db):
    """sig scaled to snr_db over NOISE_RMS (power in the band the noise fills)."""
    act = sig[np.abs(sig) > 1e-3 * np.max(np.abs(sig))]
    rms = np.sqrt(np.mean(act ** 2)) if act.size else 1.0
    return sig * (NOISE_RMS * 10 ** (snr_db / 20) / rms)


def gen_110a(b, work, mode, nbytes, seed):
    rng = np.random.default_rng(seed)
    src = os.path.join(work, f"p_{mode}_{seed}.bin")
    with open(src, "wb") as f:
        f.write(rng.integers(0, 256, nbytes, dtype=np.uint8).tobytes())
    out = os.path.join(work, f"a_{mode}_{seed}.wav")
    subprocess.run([os.path.join(b, "modem_tx_wav"), "--mode", mode, src, out], check=True, capture_output=True)
    return read_wav(out)


def gen_appc(b, work, mode, nbytes, seed):
    out = os.path.join(work, f"c_{mode}_{seed}.wav")
    subprocess.run([os.path.join(b, "appc_tx"), "--mode", mode, "--out", out, "--random", str(nbytes), "--seed",
                    str(seed), "--out-rate", "48000"], check=True, capture_output=True)
    return read_wav(out)


def gen_ale(b, work, ntx, seed):
    """ALE calls at 8 kHz (make_ale_wav, at a high SNR so its own noise is far under ours)."""
    out = os.path.join(work, f"ale_{ntx}_{seed}.wav")
    subprocess.run([os.path.join(b, "make_ale_wav"), out, "40", str(ntx), str(seed)], check=True,
                   capture_output=True)
    return out


def noise(n, rng):
    return rng.normal(0.0, NOISE_RMS, n)


def bench_modes(b, work):
    rows = []
    rng = np.random.default_rng(1)

    def m110a_cost(x48, label):
        x8 = to_rate(x48, 48000, 8000)
        pad = noise(len(x8) + 8000 * 10, rng)
        pad[8000 * 5:8000 * 5 + len(x8)] += x8
        audio_s = len(pad) / 8000
        c0 = child_cpu()
        t0 = time.process_time()
        code, text = mc.run_rx(os.path.join(b, "m110a_rx"), pad.astype(np.float32), 8000, 0.0)
        cpu_rx = child_cpu() - c0
        cpu_py = time.process_time() - t0
        ok = sum(1 for m in mc.parse(text) if m.get("success"))
        rows.append(("110A m110a_rx (AUTO, 1 offset)", label, audio_s, cpu_rx, cpu_py, f"success {ok}"))

    for mode in M110A_MODES:
        x, _ = gen_110a(b, work, mode, 300 if mode.startswith(("75", "150")) else 600, 7)
        m110a_cost(scaled(x, 15), mode)
    # the noise-only case: what a candidate that is not 110A costs (the offset search runs all 5)
    m110a_cost(np.zeros(48000 * 30), "noise 30 s")

    for name in M110D_FILES:
        p = os.path.join(INTEROP, name + ".wav")
        if not os.path.exists(p):
            continue
        x, sr = read_wav(p)
        x8 = to_rate(scaled(to_rate(x, sr, 48000), 15), 48000, 8000)
        pad = noise(len(x8) + 8000 * 10, rng)
        pad[8000 * 5:8000 * 5 + len(x8)] += x8
        f = os.path.join(work, f"d_{name}.8k.wav")
        write_wav(f, pad, 8000)
        with open(f, "rb") as fin:
            c0, t0 = child_cpu(), time.monotonic()
            p2 = subprocess.run([os.path.join(b, "m110d_rx"), "--stream"], stdin=fin, capture_output=True)
            cpu = child_cpu() - c0
        rows.append(("110D m110d_rx --stream", name.split("_", 1)[1], len(pad) / 8000, cpu, 0.0,
                     f"exit {p2.returncode}"))

    for mode in APPC_MODES:
        x, _ = gen_appc(b, work, mode, 900, 5)
        x8 = to_rate(scaled(x, 20), 48000, 8000)
        pad = noise(len(x8) + 8000 * 10, rng)
        pad[8000 * 5:8000 * 5 + len(x8)] += x8
        f = os.path.join(work, f"c_{mode}.8k.wav")
        write_wav(f, pad, 8000)
        pd = f + ".d"
        os.makedirs(pd, exist_ok=True)
        p2, cpu, _ = run_timed([os.path.join(b, "appc_rx"), "--out-dir", pd, f])
        n = sum(1 for ln in p2.stdout.decode(errors="replace").splitlines() if '"clean":true' in ln.replace(" ", ""))
        rows.append(("110B App C appc_rx", mode, len(pad) / 8000, cpu, 0.0, f"clean {n}"))

    # ALE: 120 s of calls in noise, hard and soft, net offsets (ale-rx's own 9) and park ("0")
    out = os.path.join(work, "ale_bench.wav")
    subprocess.run([os.path.join(b, "make_ale_wav"), out, "10", "25", "3"], check=True, capture_output=True)
    x, sr = read_wav(out)
    for label, argv in (("hard, net (ale-rx's own 9 offsets)", []), ("soft, net (9 offsets)", ["--soft"]),
                        ("hard, park (--offsets 0)", ["--offsets", "0"]),
                        ("soft, park (--offsets 0)", ["--soft", "--offsets", "0"])):
        p2, cpu, _ = run_timed([os.path.join(b, "ale-rx"), *argv, out])
        words = sum(1 for ln in p2.stdout.decode(errors="replace").splitlines() if ln.strip())
        rows.append(("ALE ale-rx", label, len(x) / sr, cpu, 0.0, f"words {words}"))

    # the 48 kHz to 8 kHz conversion gale-rx does first, per audio s (in-process)
    x48 = noise(48000 * 300, rng)
    t0 = time.process_time()
    to_rate(x48, 48000, 8000)
    rows.append(("48k->8k conversion", "300 s", 300.0, 0.0, time.process_time() - t0, ""))

    print(f"{'decoder':34} {'mode':36} {'audio_s':>8} {'cpu_s':>8} {'cpu/audio':>9}  note")
    for dec, mode, a, c, py, note in rows:
        tot = c + py
        print(f"{dec:34} {mode:36} {a:8.1f} {tot:8.2f} {tot / a:9.3f}  {note}")
    return rows


def build_net(b, work, net_s, seed=11):
    """A synthetic net recording: noise, with 110A in every rate, ALE calls, 110D and App C."""
    rng = np.random.default_rng(seed)
    n = int(net_s * 48000)
    x = noise(n, rng)
    placed = []

    def put(sig, at_s, what):
        i = int(at_s * 48000)
        j = min(n, i + len(sig))
        x[i:j] += sig[:j - i]
        placed.append({"what": what, "start_s": round(at_s, 2), "len_s": round(len(sig) / 48000, 2)})

    events = []
    for k, mode in enumerate(M110A_MODES):
        events.append(("110A " + mode, lambda m=mode, k=k: scaled(
            gen_110a(b, work, m, 300 if m.startswith(("75", "150")) else 900, 100 + k)[0], 15)))
    for k, name in enumerate(M110D_FILES[:3]):
        p = os.path.join(INTEROP, name + ".wav")
        if os.path.exists(p):
            events.append(("110D " + name.split("_")[1], lambda p=p: scaled(to_rate(*read_wav(p), 48000), 15)))
    for k, mode in enumerate(APPC_MODES[:2]):
        events.append(("AppC " + mode, lambda m=mode, k=k: scaled(gen_appc(b, work, m, 900, 200 + k)[0], 20)))
    for k in range(10):  # ALE call exchanges, 4 transmissions each
        def ale(k=k):
            s, sr = read_wav(gen_ale(b, work, 4, 300 + k))
            return scaled(to_rate(s, sr, 48000), 12)
        events.append(("ALE x4", ale))
    order = rng.permutation(len(events))
    slot = (net_s - 60) / len(events)
    for i, e in enumerate(order):
        what, make = events[e]
        put(make(), 30 + i * slot + rng.uniform(0, slot * 0.3), what)
    return x, placed


def bench_net(b, work, net_s):
    x, placed = build_net(b, work, net_s)
    pdir = os.path.join(work, "private")
    day = os.path.join(pdir, "rec", "2026-11-26")
    os.makedirs(day, exist_ok=True)
    os.chmod(pdir, 0o700)
    stem = os.path.join(day, "20261126T010000Z_net-THU0100Z")
    for ext in (".results.json",):
        if os.path.exists(stem + ext):
            os.unlink(stem + ext)
    if os.path.exists(stem + ".flac"):
        os.unlink(stem + ".flac")
    w = gale_flac.FlacWriter(stem + ".flac", 48000, 1)
    w.write(np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes())
    w.close()
    with open(stem + ".json", "w") as f:
        json.dump({"kind": "net", "closed": True, "plan": "bench", "channel_index": 0}, f)
    with open(os.path.join(pdir, "gale-rx.conf"), "w") as f:
        f.write(f"bin-dir = {b}\nevents = no\nstore = {work}/no-store\n")
    p, cpu, wall = run_timed([sys.executable, "-I", os.path.join(TOOLS, "gale_rx.py"), "--private", pdir, "decode",
                              stem + ".flac"], env={**os.environ, "GALE_RX_WORK": os.path.join(work, "wd")})
    with open(stem + ".results.json") as f:
        res = json.load(f)
    print(json.dumps({"net_s": net_s, "exit": p.returncode, "cpu_s": round(cpu, 1), "wall_s": round(wall, 1),
                      "cpu_per_audio_s": round(cpu / net_s, 3), "placed": len(placed),
                      "summary": summarise(res)}, indent=1))
    with open(os.path.join(work, "net_placed.json"), "w") as f:
        json.dump(placed, f, indent=1)
    return res


def summarise(res):
    a, d, c, ale = (res.get(k) or {} for k in ("m110a", "m110d", "appc", "ale"))
    out = {"110a_candidates": len(a.get("candidates", []) or []),
           "110a_messages": len(a.get("messages", []) or []),
           "110a_success": sum(1 for m in a.get("messages", []) or [] if m.get("success")),
           "110a_real": sum(1 for m in a.get("messages", []) or [] if m.get("real")),
           "110d_messages": len(d.get("messages", []) or []), "110d_acquired": d.get("acquired"),
           "appc_detected": c.get("detected"), "appc_received": c.get("received")}
    for tag in ("hard", "soft"):
        v = ale.get(tag) or {}
        out[f"ale_{tag}_words"] = v.get("words") if isinstance(v, dict) else None
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("bin")
    ap.add_argument("work")
    ap.add_argument("--net-s", type=float, default=3600.0)
    ap.add_argument("--only", choices=("modes", "net"))
    a = ap.parse_args()
    os.makedirs(a.work, exist_ok=True)
    if a.only != "net":
        bench_modes(a.bin, a.work)
    if a.only != "modes":
        bench_net(a.bin, a.work, a.net_s)


if __name__ == "__main__":
    main()
