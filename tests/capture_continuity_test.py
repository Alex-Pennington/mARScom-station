#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A held net capture through engine stalls: gapless, sample-exact, and on time. Off-air.

The defect it reproduces (Gangleri, 2026-11-25): one net visit held for half an hour, the
engine host fell behind, the link was declared lost, and the scanner decoded the held audio
here, in the loop that drains the radio. The reader stalled, the radio's queue turned real
samples into zero fill and skipped what was past its bound. Every capture after the first
began with 70 s or more of zeros, ran late of its name by about 25 s more per capture, and
the audio between the loss and the return never reached the engine.

Here: a noise-only channel (so every 0.5 s of audio is unique) is replayed through
ale-scan --replay-live, which delivers it on the wall clock through the RSP2's own sample
queue, so a reader that stalls loses samples exactly as on air. Local decoding is slowed
to LOCAL_PACE x real time (--local-pace), standing in for Gangleri's CPU. One window is
held for the whole replay and its channel recorded (a net slot). Twice the engine is
stopped (SIGSTOP), the tunnel then drops the connection (the scanner's send deadline, on
air), and the engine is continued and taken back.

The reference is the same channel cut from the same file by the scanner's own channel
path (tests/channel_cut.cpp). Every 0.5 s of every capture is located in it by correlation.

Checks:
  - the captures together cover the held visit with no hole, from its start to its end;
  - inside each capture, audio sample k is reference sample j0 + k (no step: no skipped
    samples left out of the count);
  - each capture's stated start is its first sample's time, to 1 ms;
  - the radio's own losses (RADIO_LOSSES) are in the capture as zeros, where they
    happened, and the sidecar records them as lost; no other zero run of 50 ms or more;
  - the reader never fell behind the radio far enough to lose samples (reader trace:
    nothing skipped, no fill read beyond the radio's losses).

It also prints the reader's drain rate (real samples read per wall second, as a multiple
of the radio's rate) while the engine was stalled and the visit was decoded here.

  capture_continuity_test.py [BUILD_DIR]      (default build/; needs ale-scan, ale-engine, channel_cut)

Exit 0 when every check passes, 1 otherwise. About two and a half minutes (real time).
Test-only frequencies.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
RATE, CENTER_KHZ, DIAL_KHZ, SECS = 80000, 5000, 5010, 120
T0 = 1700000000
LOCAL_PACE = 0.5
# (stop engine, cut the link, continue engine): seconds after the scanner starts.
STALLS = [(25, 27, 40), (70, 72, 85)]
# Spans the radio itself loses (GALE_REPLAY_LOSE), seconds of the file: one while the
# visit is decoded here (its audio reaches the engine on the return), one on the engine.
RADIO_LOSSES = [(33.0, 2.0), (100.0, 3.0)]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tunnel:
    """Always listening, as `ssh -L`; cut() drops every connection in hand (the link lost)."""

    def __init__(self, engine_port):
        self.engine_port = engine_port
        self.pairs = []
        self.lock = threading.Lock()
        self.ls = socket.socket()
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(4)
        self.port = self.ls.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            try:
                e = socket.create_connection(("127.0.0.1", self.engine_port), timeout=2)
                e.settimeout(None)
            except OSError:
                c.close()
                continue
            with self.lock:
                self.pairs.append((c, e))
            threading.Thread(target=self.pump, args=(c, e), daemon=True).start()
            threading.Thread(target=self.pump, args=(e, c), daemon=True).start()

    @staticmethod
    def pump(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cut(self):
        with self.lock:
            pairs, self.pairs = self.pairs, []
        for c, e in pairs:
            for s in (c, e):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def read_wav(p):
    with wave.open(str(p)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64)


def locate(seg, ref, ref_fft, nfft, cum):
    """Reference index where seg (nonzero audio) sits, and the normalised peak."""
    s = seg - seg.mean()
    s /= np.linalg.norm(s) + 1e-12
    c = np.fft.irfft(ref_fft * np.conj(np.fft.rfft(s, nfft)), nfft)[: len(ref) - len(seg)]
    # Normalise by the reference energy in each window (cum: cumulative sum of ref ** 2).
    e = np.sqrt(np.maximum(cum[len(seg):len(seg) + len(c)] - cum[: len(c)], 0)) + 1e-12
    c = c / e
    k = int(np.argmax(c))
    return k, float(c[k])


def zero_runs(a, min_len):
    z = np.concatenate(([0], (a == 0).astype(np.int8), [0]))
    d = np.diff(z)
    starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
    return [(int(s), int(e - s)) for s, e in zip(starts, ends) if e - s >= min_len]


def main():
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    for b in ("ale-scan", "ale-engine", "channel_cut"):
        if not (build / b).exists():
            print(f"capture_continuity_test: {build / b} not built (tests/run_all.sh builds channel_cut)")
            return 1
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        iq, plan, refw = d / "x.cs16", d / "held.plan", d / "ref.wav"
        subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), str(iq), "--rate", str(RATE),
                        "--center-khz", str(CENTER_KHZ), "--secs", str(SECS)],
                       capture_output=True, text=True, check=True)
        subprocess.run([build / "channel_cut", iq, str(RATE), str(CENTER_KHZ * 1000), str(DIAL_KHZ * 1000), refw,
                        str(RATE // 50)], capture_output=True, text=True, check=True)
        ref = read_wav(refw)
        nfft = 1 << int(np.ceil(np.log2(len(ref) + 8000)))
        ref_fft = np.fft.rfft(ref, nfft)
        cum = np.concatenate(([0.0], np.cumsum(ref ** 2)))
        plan.write_text(f"rate {RATE}\nbw_khz 60\ndwell {SECS + 10}\nrecord {DIAL_KHZ * 1000}:NET\n"
                        f"window {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        caps, trace = d / "caps", d / "reader.trace"
        caps.mkdir()

        eport = free_port()
        tun = Tunnel(eport)
        engine = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{eport}", "--threads", "1",
                                   "--captures", caps], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", eport), timeout=1).close()
                break
            except OSError:
                time.sleep(0.05)
        env = dict(os.environ, GALE_READER_TRACE=str(trace),
                   GALE_REPLAY_LOSE=",".join(f"{a}:{b}" for a, b in RADIO_LOSSES))
        wall0 = time.time()
        t_start = time.monotonic()
        scan = subprocess.Popen([build / "ale-scan", "--plan", plan, "--replay", f"{CENTER_KHZ * 1000}={iq}",
                                 "--replay-live", "--t0", str(T0), "--cycles", "1", "--offsets", "0",
                                 "--threads", "2", "--max-hold-secs", "3600", "--local-pace", str(LOCAL_PACE),
                                 "--engine", f"127.0.0.1:{tun.port}"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
        log = {}
        rd = threading.Thread(target=lambda: log.__setitem__("scan", scan.stderr.read()), daemon=True)
        rd.start()
        marks = []
        for stop_at, cut_at, cont_at in STALLS:
            for at, what in ((stop_at, "stop"), (cut_at, "cut"), (cont_at, "cont")):
                time.sleep(max(0.0, at - (time.monotonic() - t_start)))
                if what == "stop":
                    engine.send_signal(signal.SIGSTOP)
                elif what == "cut":
                    tun.cut()
                else:
                    engine.send_signal(signal.SIGCONT)
                marks.append((what, time.time()))
        try:
            scan.wait(timeout=SECS + 180)
        except subprocess.TimeoutExpired:
            scan.kill()
            scan.wait()
        rd.join()
        engine.send_signal(signal.SIGCONT)
        engine.send_signal(signal.SIGTERM)
        try:
            _, elog = engine.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            engine.kill()
            _, elog = engine.communicate()
        tun.ls.close()
        slog = log.get("scan", "")

        # The reader: drain rate while each stall lasted (cut to continue + 20 s).
        tr = np.loadtxt(trace, ndmin=2) if trace.exists() and trace.stat().st_size else np.zeros((0, 6))
        skipped = float(tr[-1, 4]) / RATE if len(tr) else 0.0
        fill = float(tr[:, 3].sum()) / RATE if len(tr) else 0.0
        cuts = [t for w, t in marks if w == "cut"]
        for i, tc in enumerate(cuts):
            sel = (tr[:, 0] >= tc) & (tr[:, 0] < tc + 30)
            if sel.sum() > 1:
                span = tr[sel, 0][-1] - tr[sel, 0][0]
                real = float((tr[sel, 2] - tr[sel, 3]).sum()) / RATE
                every = float(tr[sel, 2].sum()) / RATE
                lag = tr[sel, 5].max() / RATE
                print(f"     reader, 30 s from link cut {i + 1}: drained {every / span:.2f} x the radio's rate "
                      f"({real / span:.2f} x in real samples, the rest the radio's own losses), queue up to {lag:.1f} s")
        print(f"     reader, whole run: {fill:.1f} s of zero fill read, {skipped:.1f} s skipped by the radio queue")

        # The captures.
        nets = []
        for j in sorted(caps.glob("*.json")):
            c = json.loads(j.read_text())
            if c.get("trigger") != "net":
                continue
            a = read_wav(j.with_suffix(".wav"))
            nets.append((c, a, j.name.split("_")[0]))
        nets.sort(key=lambda x: x[0]["utc_start_unix"])
        check(f"net captures written ({len(nets)})", len(nets) >= 1)
        spans, bad_steps, bad_zero, resid = [], [], [], []
        for idx, (c, a, opened) in enumerate(nets, 1):
            seg_n = 4000
            offs = []
            for k in range(0, len(a) - seg_n, 4000):
                seg = a[k:k + seg_n]
                if np.count_nonzero(seg) < seg_n * 0.99 or np.std(seg) < 1:
                    continue
                j, peak = locate(seg, ref, ref_fft, nfft, cum)
                if peak > 0.5:
                    offs.append((k, j - k))
            steps = sorted({o for _, o in offs})
            j0 = offs[0][1] if offs else None
            lost = c.get("lost", [])
            runs = zero_runs(a, 400)
            print(f"     capture {idx} (opened {opened}): {len(a) / 8000:.2f} s, stated start "
                  f"{c['utc_start_unix'] - T0:.4f} s, content at reference {j0 / 8000 if j0 is not None else -1:.4f} s, "
                  f"offset steps {len(steps)}, zero runs {[(round(s / 8000, 2), round(n / 8000, 2)) for s, n in runs][:4]}, "
                  f"lost {lost[:4]}")
            if j0 is None:
                bad_steps.append(idx)
                continue
            if max(steps) - min(steps) > 1:
                bad_steps.append(idx)
            # Stated start against the content: sample 0 sits at reference index j0. Both
            # carry the channel's filter delay, so the residual is that delay (a few ms),
            # the same for every capture.
            resid.append(c["utc_start_unix"] - (T0 + j0 / 8000))
            for s, n in runs:
                if not any(l[0] * 8000 - 8 <= s and s + n <= (l[0] + l[1]) * 8000 + 8 for l in lost):
                    bad_zero.append((idx, round(s / 8000, 2), round(n / 8000, 2)))
            spans.append((j0, j0 + len(a)))
        check(f"inside each capture, sample k is reference sample j0 + k (captures with a step: {bad_steps})",
              not bad_steps)
        rms = [round(r * 1e3, 2) for r in resid]
        check(f"each capture's stated start is its first sample's time, to 1 ms (stated - content, ms: {rms})",
              resid and max(resid) - min(resid) <= 0.001 and all(-0.010 < r <= 0.0005 for r in resid))
        check(f"no zero run of 50 ms or more that the sidecar does not record as lost ({bad_zero[:6]})", not bad_zero)
        holes = []
        spans.sort()
        for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
            if b0 > a1 + 1:
                holes.append((round(a1 / 8000, 2), round(b0 / 8000, 2)))
        covered_to = max((e for _, e in spans), default=0) / 8000
        covered_from = min((s for s, _ in spans), default=0) / 8000
        check(f"the captures cover the visit with no hole (holes, s: {holes})", spans and not holes)
        check(f"the captures run from the visit's start to its end ({covered_from:.1f} to {covered_to:.1f} s of "
              f"{SECS} s)", spans and covered_to >= SECS - 3)
        radio = sum(b for _, b in RADIO_LOSSES)
        check(f"the reader never lost samples to the radio queue ({fill:.2f} s fill read for {radio:.2f} s the radio "
              f"lost, {skipped:.1f} s skipped)", abs(fill - radio) < 0.05 and skipped == 0)
        # The radio's losses, in the sidecar, where they happened: capture time + its
        # content offset is file time.
        found = []
        for c, a, _ in nets:
            for off, dur in c.get("lost", []):
                found.append((off + (c["utc_start_unix"] - T0) - min(resid or [0]), dur))
        miss = [(a, b) for a, b in RADIO_LOSSES
                if not any(abs(fa - a) < 0.05 and abs(fd - b) < 0.05 for fa, fd in found)]
        extra = [(round(fa, 3), round(fd, 3)) for fa, fd in found
                 if not any(abs(fa - a) < 0.05 and abs(fd - b) < 0.05 for a, b in RADIO_LOSSES)]
        check(f"the sidecar records the radio's losses where they happened (missing {miss}, others {extra})",
              not miss and not extra)
        print("\n".join("       | " + l for l in slog.splitlines() if "visit" in l or "rsp2" in l or "lost" in l
                        or "behind" in l)[:6000])
        print("\n".join("       e " + l for l in elog.splitlines() if "visit" in l or "kept" in l)[:3000])
        print(f"     run took {time.time() - wall0:.0f} s")
    print("capture_continuity_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
