#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""M4 (docs/terminal-plan.md section 7): measure a terminal PC. scripts/m4_measure.sh drives it.

  m4_measure.py prepare --bundle DIR --build BUILD --wwv-live PATH --wwv-commit SHA --modem-bin MBIN [--tx-bin TXBIN] --t5 T5DIR
                        [--shape 6,5,5,5 | --plan FILE]
  m4_measure.py run     --bundle DIR --out DIR [--secs 30] [--modems-only [--modems 110a,110d]]
  m4_measure.py finish  --report DIR/m4-report.json [--noise-off OFF.cs16 --noise-on ON.cs16 --noise-dial-hz HZ]
  m4_measure.py facts
  m4_measure.py pc      [--out DIR] [--ppm-secs 600] [--max-ppm N] [--gps-status FILE] [--private DIR]

prepare (on the build host; needs numpy and scipy) fills a bundle that run needs and nothing
else: the five programs, a scan plan, a short ALE I/Q segment, a 110A test signal as cf32 I/Q
and one T5 110D recording; and for --modems-only, m110_lan, live_110a.py, rtp_send.py and the live
stream's cycle (prepare_live). run (on the machine measured; Python standard library only) reads
the host's facts and runs the whole chain at once for --secs seconds:

  ALE     ale-scan --replay --replay-realtime into ale-engine on 127.0.0.1, the engine's
          default full offset search (0, +-125 .. +-500 Hz), on the plan's windows and channels;
  110A    m110a_rx over the 110A test signal, back to back at the signal's own pace (one
          signal-second decoded per wall-second at most), as a continuous 110A stream would be;
  110D    m110d_rx over the T5 recording, paced the same way;
  WWV     an initial synthetic block through phoenix-wwv's wwv_live, counted in ale-scan.

CPU is each program's rusage (user + system, all threads) over the run. The chain's share
is the sum of CPU-seconds over (wall-seconds x logical CPUs). M4's pass line is 50 % or less,
and the replay must keep the radio's pace. The machine's other load over the same window is
read from /proc/stat and reported as the run's conditions; it is not in the chain's share. So is
the thermal state, read from sysfs every second through the run (the hottest thermal zone, each
CPU's clock against its highest, the fan from hwmon): a throttled run shows, and it is no verdict.

run --modems-only [--modems 110a,110d] measures the live receive modems alone, no ALE, on one radio's
receive audio: a cycle of band-limited noise with 110A 1200H, 2400S, 2400L and 4800S and two T5 110D
recordings in it, repeated to cover --secs (run_modems says how). 110A goes through the station's own
live path (rtp_send.py -> live_110a.py -> m110_lan), 110D through m110d_rx --stream at 8 kHz, at the
radio's pace, both at once. Per decoder: cores (rusage), its busiest thread's share of one core, how
many transmissions it decoded, and its lag (its last data less the transmission's end); a decoder kept
pace when nothing backed up (no queue drop or RTP loss; the 110D feed never more than
LIVE_FEED_LATE_S behind) and no lag passed LIVE_LAG_LIMIT_S. finish prints it as a modems report, not
an M4 verdict.

finish adds the noise-floor step: with two raw CS16 captures (PC off, PC on) it computes the
floors with tools/iq_floor.py and the verdict; without them it marks the step NOT MEASURED and
prints the procedure. It writes m4-report.json and m4-report.txt and prints the summary.
Exit 0 when every measured step passes, 1 when one fails, 2 on bad input.

pc is step 0's "the PC, with nothing keyed" on a station, with no bundle and no chain run: the host
facts and the platform (CPU model, board, logical CPUs, highest clock in GHz; on x86 and ARM alike),
headroom (tools/health_sample.py's own log), the temperature now (hwmon, else the thermal zones),
a Raspberry Pi's throttling (vcgencmd get_throttled, SKIP without it), free space on / and the data
store, time (the host clock synchronized, as
tools/rtp_send.py reads it), GPS time (the running tools/gps_pps.py's status.json where the UNO R4
board is fitted, PPS edge or NMEA mark; else the time source a radio head's stream announces, and
whether this host's chrony follows it), the sound card's rate error (tools/sound_card_ppm.py, on the
receive stream), the devices under their stable names (tools/station_devices.py), and WWV as a
marked hook (SKIP). It keys nothing and opens no sound card, serial port or PTT line; with --own-sender
(the engineering take-over's e1, where the station's sender is stopped) the sound card row sends the
card's stream itself for its window, and that is the one card it opens. The result is
PASS, FAIL or INCOMPLETE, as M4's is; exit 1 only on FAIL, and the last line gives the reason.

No frequency is printed or written to the report: plan windows and channels appear as counts.
"""
import argparse
import glob
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
PASS_PCT = 50.0
REALTIME_SLACK = 1.10          # the replay may take this much longer than its length
FULL_OFFSETS = "engine default: 0, +-125, +-250, +-375, +-500 Hz"
LIVE_SHAPE = [6, 5, 5, 5]      # 21 channels in 4 windows (docs/improvement-plan.md:35); split is Inference
PLAN_RATE, PLAN_BW_KHZ, PLAN_DWELL = 8000000, 7000, 2.0   # tools/qrg_plan.py:102-104 defaults
TEST_CENTER = 9_000_000        # made-up test tuning; never printed
PLAN_SERVICE = "ars"           # ale-scan refuses a plan that names no service; tests/fixtures/test-services uses ars
A110_RATE, A110_OFFSET = 96000, 10000.0                     # tools/m110a_check.py:38
T5_PICK = "28_WID07_4800bps_8PSK_USHORT.wav"                # tests/e2e_replay_test.py:56

# --modems-only: the station's live receive modems on one radio's audio (see run_modems).
LIVE_RATE = 48000              # the radio's receive stream: S16_LE 48 kHz mono (tools/rtp_send.py RATE)
LIVE_D_RATE = 8000             # m110d_rx's input as gale-rx makes it (tools/gale_rx.py to_8k_mono, 1:6)
LIVE_A110 = (("1200H", "m110a_tx"), ("2400S", "modem_tx_wav"), ("2400L", "modem_tx_wav"), ("4800S", "modem_tx_wav"))
LIVE_A110_BPS = {"1200H": 1200, "2400S": 2400, "2400L": 2400, "4800S": 4800}
LIVE_D110 = (T5_PICK, "51_WID12_16000bps_256QAM_LONG.wav")  # the run's 110D, and T5's densest and longest
LIVE_ORDER = ("1200H", 0, "2400S", "2400L", 1, "4800S")     # 110A modes and LIVE_D110 indexes, one cycle
LIVE_TX_S = 8                  # seconds of payload in each 110A transmission
LIVE_LEAD_S, LIVE_GAP_S, LIVE_TAIL_S = 4.0, 3.0, 4.0        # noise alone before, between and after them
LIVE_SIG_RMS = 0.2136          # every transmission's RMS: the MS-DMT reference level (m110a_tx --rms default)
LIVE_SNR_DB = 30.0             # signal to noise in the noise's band
LIVE_NOISE_BAND = (300.0, 3000.0)   # the noise is a receiver's audio passband (Inference: an SSB filter)
LIVE_LAG_LIMIT_S = 3.0         # a decoder keeping pace hands over a transmission's last data within this of its end
LIVE_FEED_LATE_S = 0.5         # the 110D feed may run this far behind its schedule before the decoder is behind
LIVE_DRAIN_S = 8.0             # after the stream ends, the decoders get this long to hand over what they hold


# ---------------------------------------------------------------- host facts (parsers are pure)

def parse_lscpu(text):
    kv = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip()] = v.strip()
    model = kv.get("Model name", "")
    m = re.search(r"i7-9700(T?)\b", model)
    variant = ("i7-9700T" if m.group(1) else "i7-9700") if m else "other"
    def num(k, f=float):
        try:
            return f(kv[k])
        except (KeyError, ValueError):
            return None
    return {"model": model, "variant": variant, "cpus": num("CPU(s)", int),
            "threads_per_core": num("Thread(s) per core", int),
            "max_mhz": num("CPU max MHz"), "min_mhz": num("CPU min MHz"), "arch": kv.get("Architecture") or None}


def parse_cpuinfo_model(text):
    """The CPU's name from /proc/cpuinfo when lscpu gives none: its "model name" (x86, 32-bit ARM), else an
    ARM board's "Hardware" (the SoC), else its "Model" line. "" when none."""
    kv = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv.setdefault(k.strip().lower(), v.strip())
    for k in ("model name", "hardware", "model"):
        v = kv.get(k, "")
        if v and not v.isdigit():
            return v
    return ""


def cpu_name(model):
    """The CPU model as a name, without the nominal clock some x86 names carry ("... CPU @ 2.00GHz")."""
    return re.sub(r"\s*@\s*[\d.]+\s*[GM]Hz\s*$", "", model or "", flags=re.I).strip()


def board_model(path="/proc/device-tree/model"):
    """The board's own name where the firmware gives one (a Raspberry Pi's "Raspberry Pi 4 Model B Rev 1.4"),
    else None."""
    return read(path).replace("\0", "").strip() or None


def cpu_facts(lscpu_text, cpuinfo_text, max_freq_khz_text="", board=None):
    """parse_lscpu with what it lacks on ARM filled in: the model from /proc/cpuinfo, the highest clock from
    cpufreq's cpuinfo_max_freq (kHz), and the board's name. Pure, for the tests."""
    cpu = parse_lscpu(lscpu_text)
    if not cpu["model"]:
        cpu["model"] = parse_cpuinfo_model(cpuinfo_text)
    if cpu["max_mhz"] is None:
        try:
            cpu["max_mhz"] = int(max_freq_khz_text.strip()) / 1000.0
        except ValueError:
            pass
    cpu["board"] = board
    return cpu


def parse_asound_cards(text):
    """/proc/asound/cards -> [{index, id, driver, name, usb}]"""
    cards = []
    for line in text.splitlines():
        m = re.match(r"\s*(\d+)\s+\[(\S+)\s*\]:\s*(\S+)\s+-\s+(.*)$", line)
        if m:
            cards.append({"index": int(m.group(1)), "id": m.group(2), "driver": m.group(3),
                          "name": m.group(4).strip(), "usb": m.group(3) == "USB-Audio"})
    return cards


def parse_codec(text):
    for line in text.splitlines():
        if line.startswith("Codec:"):
            return line.split(":", 1)[1].strip()
    return None


def parse_aplay_l(text):
    out = []
    for line in text.splitlines():
        m = re.match(r"card (\d+): (\S+) \[(.*?)\], device (\d+): (.*?) \[(.*?)\]", line)
        if m:
            out.append({"card": int(m.group(1)), "id": m.group(2), "card_name": m.group(3),
                        "device": int(m.group(4)), "name": m.group(6)})
    return out


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def sh(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def usb_audio_devices(root="/sys/bus/usb/devices"):
    """USB devices with an audio-class (01) interface: vendor:product, maker, product."""
    seen = {}
    for intf in glob.glob(os.path.join(root, "*:*")):
        if read(os.path.join(intf, "bInterfaceClass")).strip() != "01":
            continue
        dev = os.path.dirname(os.path.realpath(intf))
        r = lambda k: read(os.path.join(dev, k)).strip()
        seen[dev] = {"id": f"{r('idVendor')}:{r('idProduct')}", "maker": r("manufacturer"), "product": r("product")}
    return sorted(seen.values(), key=lambda d: d["id"])


def host_facts():
    codecs = {}
    for p in sorted(glob.glob("/proc/asound/card*/codec#*")):
        c = parse_codec(read(p))
        if c:
            codecs[p.split("/")[3] + "/" + os.path.basename(p)] = c
    turbo = read("/sys/devices/system/cpu/intel_pstate/no_turbo").strip()
    cpu = cpu_facts(sh(["lscpu"]), read("/proc/cpuinfo"),
                    read("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq"), board_model())
    if not cpu["arch"]:
        cpu["arch"] = os.uname().machine
    return {"hostname": socket.gethostname(), "kernel": os.uname().release,
            "cpu": cpu, "nproc": os.cpu_count(),
            "no_turbo": turbo or None, "loadavg_before": read("/proc/loadavg").split()[:3],
            "asound_cards": parse_asound_cards(read("/proc/asound/cards")), "codecs": codecs,
            "aplay": parse_aplay_l(sh(["aplay", "-l"])), "usb_audio": usb_audio_devices()}


# ---------------------------------------------------------------- plan (frequencies never leave the file)

def synthetic_plan(shape, center=TEST_CENTER, rate=PLAN_RATE):
    """Windows of the given channel counts, all tuned to one made-up center, distinct dials."""
    lines = [f"service {PLAN_SERVICE}", f"rate {rate}", f"bw_khz {PLAN_BW_KHZ}", f"dwell {PLAN_DWELL}"]
    dials, k = [], 0
    for n in shape:
        ds = []
        for _ in range(n):
            ds.append(center - 3_000_000 + 40_000 + k * 280_000)   # 21 fit in 6 MHz, clear of DC
            k += 1
        dials.append(ds)
        lines.append(f"window {center} " + " ".join(str(d) for d in ds))
    return "\n".join(lines) + "\n", dials


def plan_shape(text):
    """(rate, bw_khz, dwell, [channels per window], [window centers]) from a plan file."""
    rate, bw, dwell, shape, centers = PLAN_RATE, PLAN_BW_KHZ, PLAN_DWELL, [], []
    for line in text.splitlines():
        p = line.split()
        if not p or p[0].startswith("#"):
            continue
        if p[0] == "rate":
            rate = int(float(p[1]))
        elif p[0] == "bw_khz":
            bw = float(p[1])
        elif p[0] == "dwell":
            dwell = float(p[1])
        elif p[0] == "window":
            centers.append(int(float(p[1])))
            shape.append(len(p) - 2)
    return rate, bw, dwell, shape, centers


# ---------------------------------------------------------------- prepare (build host)

WWV_SECONDS = 3
WWV_SHIFT = 100_000  # ale-scan tunes below the band and passes this offset to wwv_live


def wwv_band(centers):
    for band in (5_000_000, 10_000_000, 15_000_000, 20_000_000, 25_000_000, 2_500_000):
        if band - WWV_SHIFT not in centers:
            return band
    raise SystemExit("m4_measure: no separate WWV tuning available in plan")


def wwv_plan(text):
    """Replace even an auto schedule with one short, fixed-band replay block."""
    band = wwv_band(plan_shape(text)[4])
    lines = [line for line in text.splitlines() if line.split()[:1] != ["wwv"]]
    lines.append(f"wwv {band} 60 {WWV_SECONDS / 60}")
    return "\n".join(lines) + "\n"


def prepare(a):
    b = Path(a.bundle)
    (b / "bin").mkdir(parents=True, exist_ok=True)
    (b / "data").mkdir(exist_ok=True)
    for name, src in (("wwv_live", a.wwv_live),
                      ("ale-scan", Path(a.build) / "ale-scan"), ("ale-engine", Path(a.build) / "ale-engine"),
                      ("m110a_rx", Path(a.modem_bin) / "m110a_rx"), ("m110d_rx", Path(a.modem_bin) / "m110d_rx")):
        shutil.copy2(src, b / "bin" / name)
    for name in ("m4_measure.py", "iq_floor.py"):
        shutil.copy2(HERE / name, b / name)

    if a.plan:
        text = Path(a.plan).read_text()
        source = "given plan file"
        dials = None
    else:
        shape = [int(x) for x in a.shape.split(",")]
        text, dials = synthetic_plan(shape)
        source = "synthetic, live shape" if shape == LIVE_SHAPE else "synthetic"
    text = wwv_plan(text)
    (b / "data" / "scan.plan").write_text(text)
    rate, _, _, shape, centers = plan_shape(text)

    # ALE segment: noise and ALE calls on some of the channels, at the plan's rate and first center.
    seg = b / "data" / "ale_segment.cs16"
    if not seg.exists() or a.remake:
        vec = HERE.parent / "sources" / "external" / "wave-owl__ale-core" / "vectors"
        if dials and not vec.exists() and not (HERE.parent / "sources").exists():
            raise SystemExit("m4_measure: sources/ not present: the ALE segment needs the wave-owl vectors under it")
        sigs = []
        if dials:
            flat = [d for w in dials for d in w]
            for i, d in enumerate(flat[::4]):
                sigs.append(f"{vec / ('allcall.wav' if i % 2 else 'anycall.wav')}:{d / 1e3}:-40:{0.3 + 0.1 * i}")
        r = subprocess.run([sys.executable, "-I", str(HERE.parent / "tests" / "make_iq.py"), str(seg),
                            "--rate", str(rate), "--center-khz", str(centers[0] / 1e3), "--secs", str(a.seg_secs),
                            "--noise-dbfs", "-55", *sigs], capture_output=True, text=True)
        if r.returncode:
            raise SystemExit(f"make_iq.py failed: {r.stderr.strip()[-400:]}")

    # 110A: the modem repo's m110a_tx (1200H, random bits), then audio -> cf32 as m110a_check does.
    wav = b / "data" / f"m110a_1200H_{a.a110_secs}s.wav"
    cf = wav.with_suffix(".cf32")
    if not cf.exists() or a.remake:
        rng = random.Random(4)
        bits = b / "data" / "m110a_bits.txt"
        bits.write_text("".join(rng.choice("01") for _ in range(1200 * a.a110_secs)))
        r = subprocess.run([str(Path(a.tx_bin or a.modem_bin) / "m110a_tx"), "--mode", "1200H", "--bits", str(bits),
                            "--lead", "1", "--tail", "1", str(wav)], capture_output=True, text=True)
        if r.returncode:
            raise SystemExit(f"m110a_tx failed: {(r.stderr or r.stdout).strip()[-400:]}")
        audio_to_cf32(wav, cf)

    t5 = Path(a.t5) / T5_PICK
    if not t5.exists():
        raise SystemExit(f"no T5 recording {T5_PICK} in {a.t5} (tools/fetch_testdata.py --sets T5)")
    shutil.copy2(t5, b / "data" / "m110d.wav")

    meta = {"plan_source": source, "plan_rate": rate, "shape": shape, "segment_secs": a.seg_secs,
            "a110": {"file": cf.name, "rate": A110_RATE, "offset_hz": A110_OFFSET,
                     "secs": wav_secs(wav) if wav.exists() else None, "mode": "1200H"},
            "d110": {"file": "m110d.wav", "source": "T5 " + T5_PICK, "secs": wav_secs(b / "data" / "m110d.wav")},
            "wwv_commit": a.wwv_commit, "modem_commit": a.modem_commit, "repo_commit": a.repo_commit}
    meta["live"] = prepare_live(b, Path(a.tx_bin or a.modem_bin), Path(a.modem_bin), Path(a.t5))
    (b / "bundle.json").write_text(json.dumps(meta, indent=1))
    print(f"prepare: bundle in {b}: plan {source}, {sum(shape)} channels in {len(shape)} windows")
    return 0


def audio_to_cf32(wav, out):
    """USB audio -> cf32 I/Q at A110_RATE, A110_OFFSET above 0, as tools/m110a_check.py:to_iq
    does for 8 kHz (m110a_tx writes 48 kHz)."""
    import math
    import numpy as np
    from scipy.io import wavfile
    from scipy.signal import hilbert, resample_poly
    sr, x = wavfile.read(wav)
    g = math.gcd(A110_RATE, sr)
    z = resample_poly(hilbert(x.astype(float) / 32768), A110_RATE // g, sr // g)
    z *= np.exp(2j * np.pi * A110_OFFSET * np.arange(len(z)) / A110_RATE)
    np.stack([z.real, z.imag], 1).astype("<f4").tofile(out)


def wav_secs(p):
    with wave.open(str(p)) as w:
        return round(w.getnframes() / w.getframerate(), 3)


def live_payload(mode, secs=LIVE_TX_S):
    """A 110A transmission's payload: a tag naming the mode, then printable filler, secs at the mode's rate.
    Pure and repeatable, so run checks the bytes it gets against the same ones."""
    n = LIVE_A110_BPS[mode] * secs // 8
    rng = random.Random(f"m4-live-{mode}")
    tag = f"M4LIVE {mode} ".encode()
    return (tag + bytes(rng.randrange(0x20, 0x7F) for _ in range(n)))[:n]


def t5_id(name):
    """A T5 file's self-identifying number as its message carries it: "28_WID07_..." -> "28/60"."""
    return f"{name.split('_', 1)[0]}/60"


def live_schedule(items):
    """[(kind, name, secs)] in order -> (schedule, cycle_s): each transmission's start and end in the
    cycle, with LIVE_LEAD_S of noise before the first, LIVE_GAP_S between and LIVE_TAIL_S after the last."""
    sched, t = [], LIVE_LEAD_S
    for i, (kind, name, secs) in enumerate(items):
        if i:
            t += LIVE_GAP_S
        sched.append({"kind": kind, "name": name, "start_s": round(t, 4), "end_s": round(t + secs, 4)})
        t += secs
    return sched, round(t + LIVE_TAIL_S, 4)


def streamed_wav_header(rate):
    """A 16-bit mono PCM WAV header with no length (0xFFFFFFFF), which m110d_rx --stream reads to EOF."""
    import struct
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE" + b"fmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", 0xFFFFFFFF))


def _active(x, rate):
    """x without the silence a file has around its signal: from the first to the last 10 ms block whose
    RMS is over a tenth of the loudest block's, 50 ms of margin each side."""
    import numpy as np
    blk = rate // 100
    n = len(x) // blk
    rms = np.sqrt((x[:n * blk].reshape(n, blk) ** 2).mean(1))
    on = np.nonzero(rms > 0.1 * rms.max())[0]
    m = rate // 20
    return x[max(0, on[0] * blk - m):min(len(x), (on[-1] + 1) * blk + m)]


def _read_wav48(p):
    import numpy as np
    from scipy.io import wavfile
    sr, x = wavfile.read(p)
    if sr != LIVE_RATE or x.ndim != 1:
        raise SystemExit(f"m4_measure: {p} is not mono {LIVE_RATE} Hz")
    return x.astype(np.float64) / 32768.0


def prepare_live(b, tx_bin, modem_bin, t5):
    """The --modems-only inputs (build host; numpy and scipy): m110_lan, live_110a.py and rtp_send.py, and
    one cycle of a radio's receive audio. In it, the 110A modes of LIVE_A110 (m110a_tx for 1200H, the modem
    repo's modem_tx_wav for the standard 2400S, 2400L and 4800S) and the T5 recordings of LIVE_D110, in
    LIVE_ORDER, each at LIVE_SIG_RMS, over band-limited noise LIVE_SNR_DB down that runs the whole cycle. The
    cycle is written twice: raw S16_LE 48 kHz (the stream live_110a.py joins) and raw S16_LE 8 kHz, made
    1:6 as gale-rx makes m110d_rx's input. Returns bundle.json's "live"."""
    import numpy as np
    from scipy.signal import butter, resample_poly, sosfilt
    shutil.copy2(modem_bin / "m110_lan", b / "bin" / "m110_lan")
    for name in ("live_110a.py", "rtp_send.py"):
        shutil.copy2(HERE / name, b / name)
    d = b / "data" / "live"
    d.mkdir(parents=True, exist_ok=True)
    work = b.parent / (b.name + "-live-work")      # transmitter output; not part of the bundle
    work.mkdir(exist_ok=True)

    sigs = {}
    for mode, tool in LIVE_A110:
        pay = d / f"{mode}.bin"
        pay.write_bytes(live_payload(mode))
        wav = work / f"{mode}.wav"
        if tool == "m110a_tx":
            argv = [str(tx_bin / "m110a_tx"), "--mode", mode, "--bytes", str(pay), "--lead", "0", "--tail", "0", str(wav)]
        else:
            argv = [str(tx_bin / "modem_tx_wav"), "--mode", mode, "--lead", "0", "--tail", "0", str(pay), str(wav)]
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode:
            raise SystemExit(f"{tool} {mode} failed: {(r.stderr or r.stdout).strip()[-400:]}")
        sigs[mode] = _read_wav48(wav)
    for i, name in enumerate(LIVE_D110):
        p = t5 / name
        if not p.exists():
            raise SystemExit(f"no T5 recording {name} in {t5} (tools/fetch_testdata.py --sets T5)")
        sigs[i] = _active(_read_wav48(p), LIVE_RATE)

    items = []
    for k in LIVE_ORDER:
        x = sigs[k]
        sigs[k] = x * (LIVE_SIG_RMS / np.sqrt((x ** 2).mean()))
        items.append(("110A", k, len(x) / LIVE_RATE) if isinstance(k, str) else ("110D", LIVE_D110[k], len(x) / LIVE_RATE))
    sched, cycle_s = live_schedule(items)
    n = int(round(cycle_s * LIVE_RATE))
    rng = np.random.default_rng(7)
    noise = sosfilt(butter(6, LIVE_NOISE_BAND, btype="band", fs=LIVE_RATE, output="sos"), rng.standard_normal(n + LIVE_RATE))
    noise = noise[LIVE_RATE:]                                       # past the filter's start
    y = noise * (LIVE_SIG_RMS / 10 ** (LIVE_SNR_DB / 20) / np.sqrt((noise ** 2).mean()))
    for k, s in zip(LIVE_ORDER, sched):
        i0 = int(round(s["start_s"] * LIVE_RATE))
        y[i0:i0 + len(sigs[k])] += sigs[k]
    y16 = np.clip(np.round(y * 32768), -32768, 32767).astype("<i2")
    y16.tofile(d / "cycle48.s16")
    y8 = resample_poly(y16.astype(float), 1, 6)
    np.clip(np.round(y8), -32768, 32767).astype("<i2").tofile(d / "cycle8.s16")
    return {"cycle_s": round(n / LIVE_RATE, 4), "rate": LIVE_RATE, "d_rate": LIVE_D_RATE,
            "file48": "live/cycle48.s16", "file8": "live/cycle8.s16", "schedule": sched,
            "snr_db": LIVE_SNR_DB, "noise_band_hz": list(LIVE_NOISE_BAND), "sig_rms": LIVE_SIG_RMS,
            "payloads": {m: f"live/{m}.bin" for m, _ in LIVE_A110},
            "d110_ids": {name: t5_id(name) for name in LIVE_D110}}


# ---------------------------------------------------------------- run (machine measured)

def cpu_jiffies():
    """(busy, total) jiffies over all CPUs, from /proc/stat."""
    f = read("/proc/stat").splitlines()[0].split()[1:]
    v = [int(x) for x in f]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return sum(v[:8]) - idle, sum(v[:8])


def wait_rusage(p):
    """Linux wait4 includes threads and reaped descendants (ale-scan pclose waits
    for wwv_live). This is the per-child contribution to RUSAGE_CHILDREN.
    A process-wide delta here would also count concurrent Pacer children.
    """
    _, status, ru = os.wait4(p.pid, 0)
    p.returncode = os.waitstatus_to_exitcode(status)
    return p.returncode, ru.ru_utime + ru.ru_stime


class Pacer(threading.Thread):
    """Run CMD again and again, no faster than SIGNAL_S per run, until stopped."""

    def __init__(self, name, cmd, signal_s, log, ok_re):
        super().__init__(daemon=True)
        self.name_, self.cmd, self.signal_s, self.log = name, cmd, signal_s, log
        self.ok_re, self.decoded = re.compile(ok_re, re.M), 0
        self.stop = threading.Event()
        self.runs, self.cpu, self.decode_s, self.exits, self.late = 0, 0.0, 0.0, [], 0
        self.t0 = self.t1 = None
        self.last_out = ""

    def run(self):
        self.t0 = time.monotonic()
        while not self.stop.is_set():
            start = time.monotonic()
            with open(self.log, "ab") as lg:
                p = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=lg)
                out = p.stdout.read()
                rc, cpu = wait_rusage(p)
            took = time.monotonic() - start
            self.runs += 1
            self.cpu += cpu
            self.decode_s += took
            self.exits.append(rc)
            self.last_out = out.decode(errors="replace")
            self.decoded += bool(self.ok_re.search(self.last_out))
            if took > self.signal_s:
                self.late += 1
            self.stop.wait(max(0.0, self.signal_s - took))
        self.t1 = time.monotonic()

    def row(self):
        wall = (self.t1 or time.monotonic()) - self.t0
        return {"runs": self.runs, "cpu_s": round(self.cpu, 2), "wall_s": round(wall, 2),
                "cores": round(self.cpu / wall, 3) if wall > 0 else None,
                "signal_s": self.signal_s, "decode_s_per_run": round(self.decode_s / max(self.runs, 1), 2),
                "slower_than_signal": self.late, "exits": sorted(set(self.exits)), "decoded": self.decoded}


def wwv_hook(live, out, rate, centers):
    """Replay a synthetic AM carrier for CPU load. No clock lock is expected."""
    if not os.access(live, os.X_OK):
        raise SystemExit("m4_measure: missing executable wwv_live, rebuild the bundle")
    # ReplaySource shares the ALE timeline. The first block starts at sample zero.
    # Repeat one 10 ms period, with a spare period for the last scanner read.
    replay = out / "wwv.cs16"
    period = bytearray()
    for i in range(rate // 100):
        t = 2 * math.pi * i / rate
        amp = 400 + 100 * math.cos(100 * t)
        period.extend(struct.pack("<hh", round(amp * math.cos(WWV_SHIFT * t)),
                                  round(amp * math.sin(WWV_SHIFT * t))))
    with replay.open("xb") as f:
        for _ in range(WWV_SECONDS * 100 + 1):
            f.write(period)
    # ale-scan uses popen. Quote the executable and keep its log paths relative to cwd.
    return ["--wwv-live", shlex.quote(str(live)), "--wwv-dir", "wwv", "--wwv-args", "-p 0",
            "--wwv-first-mins", "0", "--replay", f"{wwv_band(centers) - WWV_SHIFT}={replay}"]


def wwv_result(log, scan_rc):
    exits = re.findall(r"WWV block done .*exit (-?\d+)\)", log)
    if scan_rc or not exits or any(int(rc) for rc in exits):
        return {"status": "FAIL", "why": "WWV replay did not complete cleanly (see ale-scan.log)"}
    return {"status": "PASS", "why": "synthetic replay completed, wwv_live CPU included in ale-scan"}


def ensure_replay(segment, secs, rate, cache):
    """A CS16 file of at least SECS seconds: the segment repeated. Built once per length."""
    need = int(secs * rate) * 4
    seg_bytes = os.path.getsize(segment)
    reps = -(-need // seg_bytes)
    out = Path(cache) / f"replay_{reps}x.cs16"
    if not out.exists() or os.path.getsize(out) != reps * seg_bytes:
        tmp = out.with_suffix(".part")
        with open(tmp, "wb") as w:
            for _ in range(reps):
                with open(segment, "rb") as r:
                    shutil.copyfileobj(r, w, 1 << 24)
        os.replace(tmp, out)
    return out, reps * seg_bytes / 4 / rate


THERMAL_EVERY_S = 1.0          # the thermal sampler's period during run


def thermal_sample(sys_root="/sys"):
    """One reading of the machine's thermal state, sysfs only (no vcgencmd: a station's user cannot open
    /dev/vcio): {"zones": {name: C}, "cur_khz": {cpu: kHz}, "max_khz": {cpu: kHz}, "fan_rpm": [rpm, ...]}.
    A zone's name is its type (cpu-thermal on a Raspberry Pi); a name seen twice keeps the hotter."""
    zones = {}
    for d in sorted(glob.glob(os.path.join(sys_root, "class/thermal/thermal_zone*"))):
        try:
            c = int(read(os.path.join(d, "temp")).strip()) / 1000.0
        except ValueError:
            continue
        name = read(os.path.join(d, "type")).strip() or os.path.basename(d)
        zones[name] = max(c, zones.get(name, c))
    cur, top = {}, {}
    for d in sorted(glob.glob(os.path.join(sys_root, "devices/system/cpu/cpu[0-9]*/cpufreq"))):
        cpu = os.path.basename(os.path.dirname(d))
        for key, into in (("scaling_cur_freq", cur), ("cpuinfo_max_freq", top)):
            try:
                into[cpu] = int(read(os.path.join(d, key)).strip())
            except ValueError:
                pass
    fans = []
    for f in sorted(glob.glob(os.path.join(sys_root, "class/hwmon/hwmon*/fan*_input"))):
        try:
            fans.append(int(read(f).strip()))
        except ValueError:
            pass
    return {"zones": zones, "cur_khz": cur, "max_khz": top, "fan_rpm": fans}


def _ghz(khz):
    return round(khz / 1e6, 3)


def thermal_summary(samples, every_s=THERMAL_EVERY_S):
    """The run's thermal conditions from thermal_sample readings, in order: the hottest zone (its max and
    the last reading), each CPU's lowest clock seen against its cpuinfo_max_freq (GHz, so no value has a
    radio frequency's shape), the lowest as a share of the highest, and the fan (hwmon, the fastest fan
    each reading). A part that could not be read is None. Pure, for the tests."""
    out = {"samples": len(samples), "every_s": every_s, "hottest_zone": None, "temp_c_max": None,
           "temp_c_last": None, "cpu_clock": None, "clock_min_pct": None, "fan_rpm": None}
    hot = [(max(s["zones"].values()), max(s["zones"], key=s["zones"].get)) for s in samples if s["zones"]]
    if hot:
        peak = max(hot)
        out.update(temp_c_max=round(peak[0], 1), hottest_zone=peak[1], temp_c_last=round(hot[-1][0], 1))
    clocks = {}
    for s in samples:
        for cpu, khz in s["cur_khz"].items():
            c = clocks.setdefault(cpu, {"min": khz, "last": khz, "max": None})
            c["min"], c["last"] = min(c["min"], khz), khz
            if s["max_khz"].get(cpu):
                c["max"] = s["max_khz"][cpu]
    if clocks:
        key = lambda c: int(re.sub(r"\D", "", c) or 0)
        out["cpu_clock"] = {cpu: {"min_ghz": _ghz(c["min"]), "last_ghz": _ghz(c["last"]),
                                  "max_ghz": _ghz(c["max"]) if c["max"] else None}
                            for cpu, c in sorted(clocks.items(), key=lambda kv: key(kv[0]))}
        pct = [(100.0 * c["min"] / c["max"], cpu) for cpu, c in clocks.items() if c["max"]]
        if pct:
            low = min(pct)
            out["clock_min_pct"] = round(low[0], 1)
            out["clock_min_cpu"] = low[1]
    fans = [max(s["fan_rpm"]) for s in samples if s["fan_rpm"]]
    if fans:
        out["fan_rpm"] = {"min": min(fans), "max": max(fans), "last": fans[-1]}
    return out


class ThermalSampler(threading.Thread):
    """thermal_sample every EVERY seconds until stopped, the first at start. sample is for the tests."""

    def __init__(self, every=THERMAL_EVERY_S, sample=thermal_sample):
        super().__init__(daemon=True)
        self.every, self.sample, self.samples = every, sample, []
        self.stop = threading.Event()

    def run(self):
        while True:
            try:
                self.samples.append(self.sample())
            except OSError:
                pass
            if self.stop.wait(self.every):
                break
        try:
            self.samples.append(self.sample())   # the reading at the run's end: "last" is the end
        except OSError:
            pass

    def result(self):
        return thermal_summary(self.samples, self.every)


def thermal_line(t):
    """The summary's thermal line, from conditions["thermal"]."""
    parts = []
    if t.get("temp_c_max") is not None:
        parts.append(f"hottest zone {t['hottest_zone']}: max {t['temp_c_max']:.1f} C, last {t['temp_c_last']:.1f} C")
    else:
        parts.append("no thermal zone read")
    clk = t.get("cpu_clock") or {}
    cpu = t.get("clock_min_cpu")
    if cpu and clk.get(cpu, {}).get("max_ghz"):
        c = clk[cpu]
        parts.append(f"lowest clock {c['min_ghz']:.2f} of {c['max_ghz']:.2f} GHz ({t['clock_min_pct']:g} %, {cpu})")
    else:
        parts.append("no cpufreq read")
    f = t.get("fan_rpm")
    parts.append(f"fan max {f['max']} rpm, last {f['last']} rpm" if f else "no fan read")
    return f"{'; '.join(parts)}; {t.get('samples', 0)} readings"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def invalid_window(wall, scan_rc):
    # The run line displays tenths of a second. Never score a window shown as 0.0.
    if scan_rc or wall < 0.05:
        print(f"REFUSED: ale-scan exit {scan_rc} after {wall:.3f} s (see ale-scan.log)", file=sys.stderr)
        return True
    return False


def run(a):
    b = Path(a.bundle).resolve()
    meta = json.loads((b / "bundle.json").read_text())
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    rate, bw, dwell, shape, centers = plan_shape((b / "data" / "scan.plan").read_text())
    replay, replay_s = ensure_replay(b / "data" / "ale_segment.cs16", a.secs, rate, a.cache or b / "data")
    live = Path(a.wwv_live).resolve() if a.wwv_live else b / "bin" / "wwv_live"
    wwv_args = wwv_hook(live, out, rate, centers)
    facts = host_facts()
    ncpu = facts["nproc"]

    port = free_port()
    with (out / "words.jsonl").open("wb") as words, (out / "ale-engine.log").open("wb") as engine_log:
        eng = subprocess.Popen([str(b / "bin" / "ale-engine"), "--listen", f"127.0.0.1:{port}"],
                               stdout=words, stderr=engine_log)
    time.sleep(1.0)
    # Every window replays the same file: the chain's cost does not depend on what is tuned.
    scan_cmd = [str(b / "bin" / "ale-scan"), "--plan", str(b / "data" / "scan.plan"), "--engine", f"127.0.0.1:{port}",
                "--replay-realtime", *wwv_args]
    for c in sorted(set(centers)):
        scan_cmd += ["--replay", f"{c}={replay.resolve()}"]

    a110 = meta["a110"]
    p110a = Pacer("110A", [str(b / "bin" / "m110a_rx"), "--format", "cf32", "--rate", str(a110["rate"]),
                           "--offset", f"{a110['offset_hz']:.1f}", "--dial", "0", str(b / "data" / a110["file"])],
                  a110["secs"], out / "m110a_rx.log", r"\bsuccess=1\b")
    p110d = Pacer("110D", [str(b / "bin" / "m110d_rx"), str(b / "data" / meta["d110"]["file"])],
                  meta["d110"]["secs"], out / "m110d_rx.log", r"^payload=decoded$")

    thermal = ThermalSampler()
    thermal.start()
    busy0, tot0 = cpu_jiffies()
    t0 = time.monotonic()
    scan_cmd += ["--t0", str(time.time())]
    with (out / "ale-scan.words.jsonl").open("wb") as scan_words, (out / "ale-scan.log").open("wb") as scan_log:
        scan = subprocess.Popen(scan_cmd, cwd=out, stdout=scan_words, stderr=scan_log)
    if not a.no_modems:
        p110a.start()
        p110d.start()
    scan_rc, scan_cpu = wait_rusage(scan)
    t1 = time.monotonic()
    busy1, tot1 = cpu_jiffies()
    thermal.stop.set()
    thermal.join()
    for p in (p110a, p110d):
        p.stop.set()
    for p in (p110a, p110d):
        if p.is_alive():
            p.join()
    eng.send_signal(signal.SIGTERM)
    eng_rc, eng_cpu = wait_rusage(eng)
    (out / "wwv.cs16").unlink()

    wall = t1 - t0
    if invalid_window(wall, scan_rc):
        return 2
    with (out / "words.jsonl").open("rb") as words:
        nwords = sum(1 for _ in words)
    rows = {
        "ale_scan": {"cpu_s": round(scan_cpu, 2), "cores": round(scan_cpu / wall, 3), "exit": scan_rc},
        "ale_engine": {"cpu_s": round(eng_cpu, 2), "cores": round(eng_cpu / wall, 3), "exit": eng_rc,
                       "words": nwords, "offsets": FULL_OFFSETS},
        "m110a_rx": p110a.row() if not a.no_modems else {"status": "SKIP"},
        "m110d_rx": p110d.row() if not a.no_modems else {"status": "SKIP"},
        "wwv": wwv_result((out / "ale-scan.log").read_text(errors="replace"), scan_rc),
    }
    cores = rows["ale_scan"]["cores"] + rows["ale_engine"]["cores"]
    for k in ("m110a_rx", "m110d_rx"):
        cores += rows[k].get("cores") or 0.0
    jt = max(tot1 - tot0, 1)
    machine_cores = (busy1 - busy0) / jt * ncpu
    rep = {
        "m4": "docs/terminal-plan.md section 7",
        "when_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": facts, "bundle": meta,
        "plan": {"source": meta["plan_source"], "rate": rate, "bw_khz": bw, "dwell_s": dwell,
                 "windows": len(shape), "channels": sum(shape), "per_window": shape},
        "run": {"secs_asked": a.secs, "replay_s": round(replay_s, 2), "wall_s": round(wall, 2),
                "kept_pace": wall <= replay_s * REALTIME_SLACK,
                "pace_ratio": round(wall / replay_s, 3)},
        "rows": rows,
        "chain": {"cores": round(cores, 3), "pct_of_machine": round(100 * cores / ncpu, 1),
                  "pass_pct": PASS_PCT, "includes_wwv": rows["wwv"]["status"] == "PASS"},
        "conditions": {"machine_busy_cores": round(machine_cores, 2),
                       "other_load_cores": round(max(machine_cores - cores, 0.0), 2),
                       "loadavg_before": facts["loadavg_before"],
                       "loadavg_after": read("/proc/loadavg").split()[:3],
                       "thermal": thermal.result()},
    }
    (out / "m4-report.json").write_text(json.dumps(rep, indent=1))
    print(f"run: chain {rep['chain']['pct_of_machine']} % of {ncpu} CPUs over {wall:.1f} s; report {out / 'm4-report.json'}")
    return 0


# ---------------------------------------------------------------- run --modems-only (machine measured)

def free_base(n, kind=socket.SOCK_STREAM, lo=20000, hi=40000, tries=200):
    """A port P with P .. P+n-1 all free on 127.0.0.1 for kind (TCP or UDP)."""
    rng = random.Random()
    for _ in range(tries):
        p = rng.randrange(lo, hi - n)
        socks = []
        try:
            for i in range(n):
                s = socket.socket(socket.AF_INET, kind)
                socks.append(s)
                s.bind(("127.0.0.1", p + i))
            return p
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
    raise SystemExit(f"m4_measure: no {n} free ports in a row")


def proc_cpu_s(pid):
    """utime + stime of a live process, from /proc (live_110a.cpu_s's reading), or None."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return None


def busiest_thread_s(pid, proc="/proc"):
    """The CPU seconds of a process's busiest thread (/proc/PID/task/*/stat), or None. Over the wall time
    it is that thread's share of one core: a decoder whose decoding thread nears 1.0 cannot keep up."""
    best = None
    for st in glob.glob(os.path.join(proc, str(pid), "task", "*", "stat")):
        try:
            with open(st) as f:
                fields = f.read().rsplit(")", 1)[1].split()
            v = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        except (OSError, IndexError, ValueError):
            continue
        best = v if best is None else max(best, v)
    return best


def wait_rusage_by(p, deadline):
    """wait_rusage, but kill p at monotonic deadline: (exit code, CPU seconds, killed). Reaps with wait4
    only, so the rusage is never lost to a Popen.poll."""
    killed = False
    while True:
        pid, status, ru = os.wait4(p.pid, os.WNOHANG)
        if pid:
            p.returncode = os.waitstatus_to_exitcode(status)
            return p.returncode, ru.ru_utime + ru.ru_stime, killed
        if time.monotonic() >= deadline and not killed:
            p.kill()
            killed = True
        time.sleep(0.05)


class D110Feed(threading.Thread):
    """The 8 kHz cycle on m110d_rx's stdin as one streamed WAV, CYCLES times, in 0.1 s pieces at the
    radio's pace: a piece goes no sooner than its time. A decoder slower than the radio fills the pipe and
    the writes wait; late_max_s is the furthest a piece's write ended behind its time."""

    def __init__(self, stdin, cycle, rate, cycles):
        super().__init__(daemon=True)
        self.stdin, self.cycle, self.rate, self.cycles = stdin, cycle, rate, cycles
        self.t0 = None
        self.late_max_s, self.fed_s, self.broken = 0.0, 0.0, False

    def run(self):
        piece = (self.rate // 10) * 2
        self.t0 = time.time()
        try:
            self.stdin.write(streamed_wav_header(self.rate))
            done = 0
            for _ in range(self.cycles):
                for i in range(0, len(self.cycle), piece):
                    b = self.cycle[i:i + piece]
                    due = self.t0 + (done + len(b)) / 2 / self.rate
                    wait = due - time.time()
                    if wait > 0:
                        time.sleep(wait)
                    self.stdin.write(b)
                    self.stdin.flush()
                    done += len(b)
                    self.late_max_s = max(self.late_max_s, time.time() - due)
            self.fed_s = done / 2 / self.rate
        except (BrokenPipeError, ValueError):
            self.broken = True
        finally:
            try:
                self.stdin.close()
            except OSError:
                pass


class LineClock(threading.Thread):
    """Each line of a pipe with the wall time it arrived."""

    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe, self.lines = pipe, []

    def run(self):
        for ln in iter(self.pipe.readline, b""):
            self.lines.append((time.time(), ln.decode(errors="replace").rstrip("\n")))


def parse_110d_stream(lines):
    """m110d_rx --stream's output, [(wall, line)] -> one dict per message block (message=N ... blank line):
    its key=value fields and "wall", when the block's last line came."""
    out, cur = [], None
    for wall, ln in lines:
        k, sep, v = ln.strip().partition("=")
        if k == "message" and sep:
            cur = {"message": v}
            out.append(cur)
        elif cur is not None and sep:
            cur[k] = v
            cur["wall"] = wall
        elif cur is not None and not ln.strip():
            cur = None
    return out


def _cycle_of(t_rel, start_s, cycle_s, cycles):
    """The cycle whose copy of a transmission starting at start_s is the latest to start by t_rel."""
    return min(max(int((t_rel - start_s) // cycle_s), 0), cycles - 1)


def _lag_row(rows, expected):
    lags = [r["lag_s"] for r in rows]
    return {"expected": expected, "decoded": sum(1 for r in rows if r["ok"]),
            "lag_s": [round(x, 2) for x in lags], "max_lag_s": round(max(lags), 2) if lags else None}


def judge_110a(bursts, live, cycles, t0, payloads):
    """The live 110A decoder's bursts against the schedule. bursts: [{"data", "last_data_wall"}] in order;
    payloads: {mode: bytes}. A burst is a mode's when its first 64 bytes carry the mode's tag, decoded when
    the whole payload is in it, and its lag is its last data's wall time less the wall time the stream
    reached that transmission's end (t0 + cycle * cycle_s + end_s). Pure, for the tests."""
    sched = [s for s in live["schedule"] if s["kind"] == "110A"]
    seen, per, other = set(), {s["name"]: [] for s in sched}, 0
    for bu in bursts:
        data = bu.get("data") or b""
        s = next((s for s in sched if f"M4LIVE {s['name']} ".encode() in data[:64]), None)
        if s is None or bu.get("last_data_wall") is None:
            other += 1
            continue
        k = _cycle_of(bu["last_data_wall"] - t0, s["start_s"], live["cycle_s"], cycles)
        if (s["name"], k) in seen:
            other += 1
            continue
        seen.add((s["name"], k))
        per[s["name"]].append({"ok": payloads[s["name"]] in data,
                               "lag_s": bu["last_data_wall"] - (t0 + k * live["cycle_s"] + s["end_s"])})
    rows = [r for v in per.values() for r in v]
    out = _lag_row(rows, cycles * len(sched))
    out["per_mode"] = {m: _lag_row(v, cycles) for m, v in per.items()}
    out["other_bursts"] = other
    return out


def judge_110d(blocks, live, cycles, t0):
    """m110d_rx's messages against the schedule: a message is a T5 file's when its text carries the file's
    number ("28/60"); its cycle comes from stream_end_s (the feed's own time); its lag is the wall time the
    message came less the wall time the feed reached that transmission's end. Pure, for the tests."""
    sched = [s for s in live["schedule"] if s["kind"] == "110D"]
    ids = live["d110_ids"]
    seen, per, other = set(), {s["name"]: [] for s in sched}, 0
    for m in blocks:
        text = m.get("text", "")
        s = next((s for s in sched if f"interop {ids[s['name']]}" in text), None)
        try:
            end = float(m.get("stream_end_s"))
        except (TypeError, ValueError):
            end = None
        if s is None or end is None or "wall" not in m:
            other += 1
            continue
        k = _cycle_of(end, s["start_s"], live["cycle_s"], cycles)
        if (s["name"], k) in seen:
            other += 1
            continue
        seen.add((s["name"], k))
        per[s["name"]].append({"ok": True, "lag_s": m["wall"] - (t0 + k * live["cycle_s"] + s["end_s"])})
    rows = [r for v in per.values() for r in v]
    out = _lag_row(rows, cycles * len(sched))
    out["per_file"] = {n: _lag_row(v, cycles) for n, v in per.items()}
    out["other_messages"] = other
    return out


def kept_pace_110a(j, drops, lost):
    """True, False, or None when nothing came out to time."""
    if drops or lost:
        return False
    if j["max_lag_s"] is None:
        return None
    return j["max_lag_s"] <= LIVE_LAG_LIMIT_S


def kept_pace_110d(j, late_max_s, broken=False):
    if broken or late_max_s > LIVE_FEED_LATE_S:
        return False
    if j["max_lag_s"] is None:
        return None
    return j["max_lag_s"] <= LIVE_LAG_LIMIT_S


def ensure_cycles(src, cycles, cache):
    """src repeated CYCLES times, built once per count."""
    out = Path(cache) / f"live48_{cycles}x.s16"
    size = os.path.getsize(src)
    if not out.exists() or os.path.getsize(out) != cycles * size:
        tmp = out.with_suffix(".part")
        with open(tmp, "wb") as w:
            for _ in range(cycles):
                with open(src, "rb") as r:
                    shutil.copyfileobj(r, w, 1 << 24)
        os.replace(tmp, out)
    return out


def first_json(path, event):
    """The first JSON line of a log with this "event"."""
    try:
        with open(path, errors="replace") as f:
            for ln in f:
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if rec.get("event") == event:
                    return rec
    except OSError:
        pass
    return None


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def run_modems(a):
    """The station's live receive modems on one radio's audio, no ALE. The cycle (prepare_live), repeated to
    cover --secs, is the radio's receive stream, sent by the station's own sender and decoded by the
    station's own live path:
      110A  tools/rtp_send.py --input (the sender, reading the file at the radio's pace in place of the sound
            card) -> RTP L16 on 127.0.0.1 -> tools/live_110a.py run (the live decoder's front end, as its
            unit runs it, without --feed) -> m110_lan --rx-in - --rx-fast on its stdin, the DTE on its
            Appendix A socket;
      110D  m110d_rx --stream (gale-rx's 110D pass) on the same audio at 8 kHz, as one streamed WAV on its
            stdin at the radio's pace (D110Feed).
    Both run at once from the stream's start. CPU is rusage: rtp_send's and m110d_rx's from wait4,
    m110_lan's from /proc just before live_110a.py stops it, live_110a.py's as its wait4 less m110_lan's."""
    b = Path(a.bundle).resolve()
    meta = json.loads((b / "bundle.json").read_text())
    live = meta.get("live")
    if not live:
        print("m4_measure: the bundle has no live stream: rebuild it (prepare)", file=sys.stderr)
        return 2
    which = {m.strip().lower() for m in a.modems.split(",") if m.strip()}
    if not which or which - {"110a", "110d"}:
        print("m4_measure: --modems takes 110a, 110d or both", file=sys.stderr)
        return 2
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    facts = host_facts()
    ncpu = facts["nproc"]
    cycle_s = live["cycle_s"]
    cycles = max(1, math.ceil(a.secs / cycle_s - 1e-9))
    payloads = {m: (b / "data" / p).read_bytes() for m, p in live["payloads"].items()}

    thermal = ThermalSampler()
    thermal.start()
    busy0, tot0 = cpu_jiffies()
    t_start = time.monotonic()
    la = rtp = dproc = feed = clock = None
    la_dir = out / "live-110a"
    modem_pid = None
    if "110a" in which:
        replay = ensure_cycles(b / "data" / live["file48"], cycles, a.cache or b / "data")
        rport, mport = free_base(2, socket.SOCK_DGRAM), free_base(3)
        la = subprocess.Popen([sys.executable, "-I", str(b / "live_110a.py"), "run", "--modem", str(b / "bin" / "m110_lan"),
                               "--out-dir", str(la_dir), "--group", "127.0.0.1", "--port", str(rport),
                               "--modem-port", str(mport)],
                              stdout=subprocess.DEVNULL, stderr=open(out / "live_110a.log", "wb"))
        t_la = time.monotonic()
        deadline = t_la + 12.0
        while time.monotonic() < deadline:            # the DTE is up before the stream starts
            st = read_json(la_dir / "status.json") or {}
            if st.get("dte_up"):
                break
            time.sleep(0.2)
        start = first_json(la_dir / "events.jsonl", "start") or {}
        modem_pid = start.get("modem_pid")
        t_spawn = time.time()
        rtp = subprocess.Popen([sys.executable, "-I", str(b / "rtp_send.py"), "--input", str(replay),
                                "--group", "127.0.0.1", "--port", str(rport)],
                               stdout=subprocess.DEVNULL, stderr=open(out / "rtp_send.log", "wb"))
        t_rtp = time.monotonic()
    if "110d" in which:
        dproc = subprocess.Popen([str(b / "bin" / "m110d_rx"), "--stream"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=open(out / "m110d_rx.log", "wb"))
        t_d = time.monotonic()
        clock = LineClock(dproc.stdout)
        clock.start()
        feed = D110Feed(dproc.stdin, (b / "data" / live["file8"]).read_bytes(), live["d_rate"], cycles)
        feed.start()

    rows = {}
    stream_s = cycles * cycle_s
    if rtp is not None:
        rtp_rc, rtp_cpu, _ = wait_rusage_by(rtp, time.monotonic() + stream_s + 60)
        rows["rtp_send"] = {"cpu_s": round(rtp_cpu, 2), "cores": round(rtp_cpu / (time.monotonic() - t_rtp), 3),
                            "exit": rtp_rc}
    # Each decoder stops on its own: its stream's end, then LIVE_DRAIN_S. A slow 110D feed never stretches
    # the 110A row's wall time, nor the other way round.
    if la is not None:
        time.sleep(LIVE_DRAIN_S)
        m_cpu = proc_cpu_s(modem_pid) if modem_pid else None
        m_thread = busiest_thread_s(modem_pid) if modem_pid else None
        st = read_json(la_dir / "status.json") or {}
        la.send_signal(signal.SIGTERM)
        la_rc, la_cpu, la_killed = wait_rusage_by(la, time.monotonic() + 15)
        wall = time.monotonic() - t_la
        st = read_json(la_dir / "status.json") or st
        rec = first_json(out / "rtp_send.log", "rtp-send-start") or {}
        t0 = rec.get("utc") or t_spawn
        bursts = []
        try:
            evs = [json.loads(x) for x in open(la_dir / "events.jsonl")]
        except (OSError, ValueError):
            evs = []
        for e in evs:
            if e.get("event") == "burst":
                data = b""
                if e.get("file"):
                    try:
                        data = (la_dir / e["file"]).read_bytes()
                    except OSError:
                        pass
                bursts.append({"data": data, "last_data_wall": e.get("last_data_wall"),
                               "verdict": e.get("modem_verdict")})
        j = judge_110a(bursts, live, cycles, t0, payloads)
        drops, lost = st.get("modem_queue_drops", 0), st.get("lost", 0)
        rows["m110_lan"] = {"cpu_s": m_cpu, "cores": round(m_cpu / wall, 3) if m_cpu is not None else None,
                            "busiest_thread_core": round(m_thread / wall, 3) if m_thread is not None else None}
        fe = la_cpu - (m_cpu or 0.0)
        rows["live_110a_py"] = {"cpu_s": round(fe, 2), "cores": round(fe / wall, 3), "exit": la_rc,
                                "killed": la_killed}
        rows["a110"] = {**j, "wall_s": round(wall, 2), "kept_pace": kept_pace_110a(j, drops, lost),
                        "modem_queue_drops": drops, "rtp_lost": lost, "rtp_late": st.get("late"),
                        "fed_s": st.get("fed_s"), "dte_connects": st.get("dte_connects"),
                        "t0_uncertainty_s": round(t0 - t_spawn, 3) if rec.get("utc") else None,
                        "modes": [m for m, _ in LIVE_A110]}
    if dproc is not None:
        feed.join()
        d_thread = busiest_thread_s(dproc.pid)
        d_thread_wall = time.monotonic() - t_d
        d_rc, d_cpu, d_killed = wait_rusage_by(dproc, time.monotonic() + LIVE_DRAIN_S + 60)
        wall = time.monotonic() - t_d
        clock.join(5)
        j = judge_110d(parse_110d_stream(clock.lines), live, cycles, feed.t0)
        rows["m110d_rx"] = {**j, "cpu_s": round(d_cpu, 2), "cores": round(d_cpu / wall, 3), "exit": d_rc,
                            "killed": d_killed, "wall_s": round(wall, 2), "fed_s": round(feed.fed_s, 2),
                            "busiest_thread_core": (round(d_thread / d_thread_wall, 3) if d_thread is not None
                                                    else None),
                            "feed_late_max_s": round(feed.late_max_s, 3), "pipe_broken": feed.broken,
                            "kept_pace": kept_pace_110d(j, feed.late_max_s, feed.broken),
                            "files": list(LIVE_D110), "input": f"{live['d_rate']} Hz streamed WAV on stdin"}
    t1 = time.monotonic()
    busy1, tot1 = cpu_jiffies()
    thermal.stop.set()
    thermal.join()

    wall = t1 - t_start
    cores = sum(rows[k]["cores"] or 0.0 for k in ("m110_lan", "live_110a_py", "m110d_rx") if k in rows)
    jt = max(tot1 - tot0, 1)
    machine_cores = (busy1 - busy0) / jt * ncpu
    rep = {
        "m4": "docs/terminal-plan.md section 7", "kind": "modems-live",
        "when_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": facts, "bundle": {k: v for k, v in meta.items() if k != "live"},
        "stream": {"cycle_s": cycle_s, "cycles": cycles, "stream_s": round(stream_s, 2), "secs_asked": a.secs,
                   "snr_db": live["snr_db"], "noise_band_hz": live["noise_band_hz"], "modems": sorted(which),
                   "schedule": live["schedule"], "lag_limit_s": LIVE_LAG_LIMIT_S, "drain_s": LIVE_DRAIN_S},
        "rows": rows,
        "decoders": {"cores": round(cores, 3), "pct_of_machine": round(100 * cores / ncpu, 1)},
        "conditions": {"wall_s": round(wall, 2), "machine_busy_cores": round(machine_cores, 2),
                       "other_load_cores": round(max(machine_cores - cores - (rows.get("rtp_send", {}).get("cores") or 0), 0.0), 2),
                       "loadavg_before": facts["loadavg_before"], "loadavg_after": read("/proc/loadavg").split()[:3],
                       "thermal": thermal.result()},
    }
    (out / "m4-report.json").write_text(json.dumps(rep, indent=1))
    print(f"run: modems {rep['decoders']['pct_of_machine']} % of {ncpu} CPUs over {wall:.1f} s; report {out / 'm4-report.json'}")
    return 0


def _yn(v):
    return {True: "kept pace", False: "FELL BEHIND", None: "pace not shown (nothing decoded)"}[v]


def pace_why(r, limit):
    """What made a decoder's row fall behind: its lag (latency after a transmission's end) or its input
    backing up (throughput: the 110D feed late, 110A queue drops or RTP loss)."""
    why = []
    if r.get("max_lag_s") is not None and r["max_lag_s"] > limit:
        why.append(f"lag {r['max_lag_s']} s over {limit:g} s")
    if r.get("feed_late_max_s", 0) > LIVE_FEED_LATE_S:
        why.append(f"input backed up: feed {r['feed_late_max_s']} s behind")
    if r.get("pipe_broken"):
        why.append("its input pipe broke")
    if r.get("modem_queue_drops"):
        why.append(f"input backed up: {r['modem_queue_drops']} queue drops")
    if r.get("rtp_lost"):
        why.append(f"RTP lost {r['rtp_lost']}")
    return f" ({'; '.join(why)})" if why and r.get("kept_pace") is False else ""


def summarise_modems(rep):
    """(lines, overall) from a --modems-only report. overall: PASS when every decoder run kept pace and
    decoded every transmission, else FAIL. It is no M4 verdict: the chain's 50 % line is not applied."""
    h, s, rows = rep["host"], rep["stream"], rep["rows"]
    cpu = h["cpu"]
    clock = f", max {cpu['max_mhz'] / 1000.0:.2f} GHz" if isinstance(cpu.get("max_mhz"), (int, float)) else ""
    name = cpu_name(cpu.get("model")) or "unnamed CPU"
    if cpu.get("board"):
        name += f" on {cpu['board']}"
    lines = [f"M4 modems only (live style), {rep['when_utc']}, host {h['hostname']}",
             f"  CPU        {name}, {h['nproc']} logical CPUs{clock}",
             f"  stream     {s['stream_s']:g} s: {s['cycles']} x {s['cycle_s']:g} s cycle of one radio's receive audio, "
             f"noise throughout ({s['snr_db']:g} dB SNR in {s['noise_band_hz'][0]:g}-{s['noise_band_hz'][1]:g} Hz)"]
    names = [x["name"] for x in s["schedule"]]
    lines.append(f"  in it      {', '.join(n.split('.wav')[0] for n in names)}; noise alone before, between and after")
    bad = []
    a = rows.get("a110")
    if a:
        lines.append(f"  110A live  rtp_send.py -> live_110a.py -> m110_lan --rx-in - --rx-fast: "
                     f"{a['decoded']} of {a['expected']} decoded, max lag {a['max_lag_s']} s "
                     f"(limit {s['lag_limit_s']:g} s): {_yn(a['kept_pace'])}{pace_why(a, s['lag_limit_s'])}")
        lines.append(f"    m110_lan      {rows['m110_lan']['cores']} cores; busiest thread "
                     f"{rows['m110_lan'].get('busiest_thread_core')} of one core")
        lines.append(f"    live_110a.py  {rows['live_110a_py']['cores']} cores (front end)")
        if "rtp_send" in rows:
            lines.append(f"    rtp_send.py   {rows['rtp_send']['cores']} cores (the sender, reading a file in place of the card)")
        for m, r in a["per_mode"].items():
            lines.append(f"    {m:<13} {r['decoded']} of {r['expected']} decoded, lag {r['lag_s']} s")
        lines.append(f"    stream        RTP lost {a['rtp_lost']}, modem queue drops {a['modem_queue_drops']}, "
                     f"other bursts {a['other_bursts']}")
        if not a["kept_pace"]:
            bad.append("110A " + _yn(a["kept_pace"]))
        if a["decoded"] < a["expected"]:
            bad.append(f"110A {a['decoded']} of {a['expected']} decoded")
    d = rows.get("m110d_rx")
    if d:
        lines.append(f"  110D       m110d_rx --stream, {d['input']}: {d['cores']} cores (busiest thread "
                     f"{d.get('busiest_thread_core')} of one core), {d['decoded']} of {d['expected']} "
                     f"decoded, max lag {d['max_lag_s']} s, feed late at most {d['feed_late_max_s']} s: {_yn(d['kept_pace'])}"
                     f"{pace_why(d, s['lag_limit_s'])}")
        for n, r in d["per_file"].items():
            lines.append(f"    {n.split('.wav')[0]:<13} {r['decoded']} of {r['expected']} decoded, lag {r['lag_s']} s")
        if not d["kept_pace"]:
            bad.append("110D " + _yn(d["kept_pace"]))
        if d["decoded"] < d["expected"]:
            bad.append(f"110D {d['decoded']} of {d['expected']} decoded")
    dc = rep["decoders"]
    lines.append(f"  decoders   {dc['cores']:.2f} cores = {dc['pct_of_machine']} % of the machine (senders not included)")
    c = rep["conditions"]
    lines.append(f"  conditions other load {c['other_load_cores']} cores during the run, loadavg before "
                 f"{' '.join(c['loadavg_before'])}")
    if c.get("thermal"):
        lines.append(f"  thermal    {thermal_line(c['thermal'])}")
    overall = "FAIL" if bad else "PASS"
    lines.append(f"Modems: {overall}" + (": " + "; ".join(bad) if bad else ": every decoder kept pace and decoded every transmission"))
    return lines, overall


# ---------------------------------------------------------------- pc (step 0: the PC, with nothing keyed)

GPS_FRESH_S = 10.0      # a status.json older than this is a gps_pps that is not running
HEALTH_SINCE_S = 3600   # the headroom row reads the last hour of health_sample's log


def headroom_row(health_dir=None, since_s=HEALTH_SINCE_S, now=None):
    """From tools/health_sample.py's own log: samples in the last hour, CPUs busy, package temperature."""
    sys.path.insert(0, str(HERE))
    import health_sample
    d = health_dir or health_sample.DIR
    recs = health_sample.load(d, (now or time.time()) - since_s)
    if not recs:
        return {"status": "NOT MEASURED", "why": "no health_sample samples in the last hour (its timer is not running)"}
    cpu = [r["cpu"] for r in recs if "cpu" in r]
    temps = [t for t in (health_sample.pkg_temp(r) for r in recs) if t is not None]
    row = {"status": "PASS", "samples": len(recs), "ncpu": recs[-1].get("ncpu"),
           "cpu_mean": round(sum(cpu) / len(cpu), 2) if cpu else None, "cpu_peak": round(max(cpu), 2) if cpu else None,
           "pkg_temp_max": max(temps) if temps else None,
           "mem": recs[-1].get("mem")}
    row["why"] = (f"{len(recs)} samples: mean {row['cpu_mean']} CPUs busy, peak {row['cpu_peak']} of {row['ncpu']}, "
                  f"package max {row['pkg_temp_max']} C"
                  + (f", memory {row['mem']['used_mib']} of {row['mem']['total_mib']} MiB used" if row["mem"] else ""))
    return row


def time_row(source=None):
    """The host clock says it is synchronized (rtp_send.time_source: timedatectl NTPSynchronized)."""
    if source is None:
        sys.path.insert(0, str(HERE))
        import rtp_send
        source = rtp_send.time_source()
    if source == "NTP":
        return {"status": "PASS", "why": "the host clock says it is synchronized"}
    return {"status": "FAIL", "why": "the host clock does not say it is synchronized"}


def gps_status_path(proc="/proc", default=None):
    """status.json of the running gps_pps.py (its --out-dir, read from its command line), else default."""
    for c in sorted(glob.glob(os.path.join(proc, "[0-9]*", "cmdline"))):
        try:
            with open(c, "rb") as f:
                argv = [x.decode(errors="replace") for x in f.read().split(b"\0") if x]
        except OSError:
            continue
        if not any(x.endswith("gps_pps.py") for x in argv):
            continue
        out = None
        for i, x in enumerate(argv):
            if x == "--out-dir" and i + 1 < len(argv):
                out = argv[i + 1]
            elif x.startswith("--out-dir="):
                out = x.split("=", 1)[1]
        if out is None:
            out = str(HERE.parent / "local" / "gps")
        cwd = os.path.join(os.path.dirname(c), "cwd")
        if not os.path.isabs(out):
            try:
                out = os.path.join(os.readlink(cwd), out)
            except OSError:
                continue
        return os.path.join(out, "status.json")
    return default


NMEA_FRESH_S = 5.0      # an NMEA mark older than this is a GPS that stopped sending
HEAD_LISTEN_S = 15.0    # draws-rtp sends a sender report every few seconds


def board_row(st, age):
    """The row from a running gps_pps.py's status.json (st), age seconds old. A PPS edge gives the host's
    offset from UTC. Without one, the NMEA mark (docs/gps-pps.md, "Without PPS: the NMEA mark"): host minus
    the second each burst names, the receiver's NMEA delay included, so it is no UTC offset; its scatter
    says how steady the host clock is. Judged on the mark being there, fresh, with a fix."""
    if age > GPS_FRESH_S:
        return {"status": "FAIL", "why": f"gps_pps.py's status.json is {age:.0f} s old: it is not running"}
    row = {"source": st.get("source"), "fix": st.get("fix"), "sats": st.get("sats"),
           "host_minus_utc_ms": st.get("host_minus_utc_ms"), "uncertainty_ms": st.get("uncertainty_ms")}
    if st.get("source") == "pps":
        return {"status": "PASS", **row, "timing": "GPS PPS",
                "why": f"GPS PPS: host minus UTC {st.get('host_minus_utc_ms')} ms +- {st.get('uncertainty_ms')}"}
    n = st.get("nmea") or {}
    j = n.get("jitter_10min") or n.get("jitter_1min") or {}
    span = "10 min" if n.get("jitter_10min") else "1 min"
    row.update(timing="GPS NMEA mark", host_minus_nmea_ms=n.get("mean_10s_ms", n.get("host_minus_nmea_ms")),
               nmea_std_ms=j.get("std_ms"), nmea_n=j.get("n"), nmea_age_s=n.get("age_s"))
    if row["host_minus_nmea_ms"] is None or n.get("age_s") is None:
        return {**row, "status": "FAIL", "why": "the GPS gives neither a PPS edge nor an NMEA mark"}
    if n["age_s"] > NMEA_FRESH_S:
        return {**row, "status": "FAIL", "why": f"GPS NMEA mark: the last burst is {n['age_s']:.0f} s old"}
    if not st.get("fix"):
        return {**row, "status": "FAIL", "why": f"GPS NMEA mark: no fix ({st.get('sats')} satellites)"}
    why = (f"GPS NMEA mark (no PPS edge on the board): host minus NMEA {row['host_minus_nmea_ms']:.1f} ms, "
           f"the receiver's NMEA delay included (no UTC offset); scatter std {j.get('std_ms')} ms over {span}; "
           f"fix, {st.get('sats')} satellites")
    if st.get("source") == "nmea" and st.get("host_minus_utc_ms") is not None:
        why += f"; with the delay set, host minus UTC {st['host_minus_utc_ms']} ms +- {st.get('uncertainty_ms')}"
    return {**row, "status": "PASS", "why": why}


def sdes_items(pkt, kind):
    """{ssrc: text} of one SDES item kind (1 CNAME, 7 NOTE) from a compound RTCP packet (RFC 3550 6.5)."""
    import struct
    out, off = {}, 0
    while off + 4 <= len(pkt):
        b0, pt, length = struct.unpack_from("!BBH", pkt, off)
        end = off + 4 * (length + 1)
        if b0 >> 6 != 2 or end > len(pkt):
            break
        if pt == 202:
            p = off + 4
            for _ in range(b0 & 0x1F):
                if p + 4 > end:
                    break
                ssrc = struct.unpack_from("!I", pkt, p)[0]
                p += 4
                while p + 2 <= end and pkt[p] != 0:
                    k, ln = pkt[p], pkt[p + 1]
                    if k == kind:
                        out[ssrc] = pkt[p + 2:p + 2 + ln].decode("ascii", "replace")
                    p += 2 + ln
                p = (p + 4) & ~3
        off = end
    return out


def radio_head_stream(private=None, env=None):
    """(group, port, iface) of the radio head's stream (gale-rx's draws-rtp-env), or None."""
    sys.path.insert(0, str(HERE))
    import gale_rx
    conf = gale_rx.load_conf(gale_rx.private_dir(private))
    for k, v in (env or {}).items():
        if k in gale_rx.HOST_ENV:
            conf[k] = v
    src = gale_rx.rtp_env_source(os.path.expanduser(conf.get("draws-rtp-env") or ""))
    m = gale_rx.AUDIO_SOURCE_RE.match(src) if src else None
    return (m.group(1), int(m.group(2)), m.group(3) or "") if m else None


def radio_head_note(group, port, iface, seconds=HEAD_LISTEN_S):
    """{"note", "sender"} from the radio head's RTCP: the SDES NOTE of its sender report ("time=PPS" when the
    unit's chrony has its GPS PPS selected) and the address it comes from. Joins the group's RTCP port only,
    with SO_REUSEADDR (live_110a.open_rtp): every other listener keeps every packet. None when no NOTE comes."""
    sys.path.insert(0, str(HERE))
    import live_110a
    rtp, rtcp = live_110a.open_rtp(group, port, iface)
    rtp.close()
    import select
    end = time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            r, _, _ = select.select([rtcp], [], [], 0.5)
            if not r:
                continue
            while True:
                try:
                    pkt, addr = rtcp.recvfrom(2048)
                except BlockingIOError:
                    break
                notes = sdes_items(pkt, 7)
                if notes:
                    return {"note": next(iter(notes.values())), "sender": addr[0]}
    finally:
        rtcp.close()
    return None


def chrony_tracking():
    """chronyc -n -c tracking, read only: {ref, stratum, offset_s, root_delay_s, root_dispersion_s, leap}, or None."""
    try:
        p = subprocess.run(["chronyc", "-n", "-c", "tracking"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    f = p.stdout.strip().split(",")
    if p.returncode != 0 or len(f) < 14:
        return None
    try:
        return {"ref": f[1], "stratum": int(f[2]), "offset_s": float(f[4]), "root_delay_s": float(f[10]),
                "root_dispersion_s": float(f[11]), "leap": f[13].strip()}
    except ValueError:
        return None


def head_row(head, tracking):
    """The row from the radio head's announced time source and this host's chrony. No address is printed."""
    if head is None:
        return {"status": "NOT MEASURED", "why": "the radio head's stream sent no time source (no RTCP NOTE heard)"}
    note = head["note"]
    src = note.split("=", 1)[1] if note.startswith("time=") else note
    row = {"timing": "radio head", "head_time": src}
    follows = bool(tracking) and tracking["ref"] == head["sender"]
    if follows:
        row.update(host_stratum=tracking["stratum"], host_offset_us=round(tracking["offset_s"] * 1e6, 2),
                   root_dispersion_us=round(tracking["root_dispersion_s"] * 1e6, 1), leap=tracking["leap"])
        host = (f"this host's chrony follows it: stratum {tracking['stratum']}, offset {row['host_offset_us']} us, "
                f"root dispersion {row['root_dispersion_us']} us")
    else:
        host = "this host's chrony does not follow it"
    if src != "PPS":
        return {**row, "status": "FAIL", "why": f"the radio head's clock is on {src}, not its GPS PPS; {host}"}
    return {**row, "status": "PASS", "why": f"the radio head's clock is on its GPS PPS (time=PPS); {host}"}


def pps_row(status_path=None, board_glob=None, proc="/proc", now=None, private=None, env=None,
            hear=None, tracking=None):
    """GPS time, where the station has it. A GPS board on this host (the UNO R4): the running gps_pps.py's
    status.json, PPS edge or NMEA mark (board_row). Else a radio head with its own GPS (the 857Draws unit):
    the time source its stream announces, read from the stream already on this host, and whether this host's
    chrony follows it (head_row). Neither: SKIP. Reads only; tunes nothing and opens no serial port.
    hear and tracking are for the tests."""
    sys.path.insert(0, str(HERE))
    import gps_pps
    if glob.glob(board_glob or gps_pps.DEFAULT_PORT_GLOB):
        path = status_path or gps_status_path(proc)
        if path is None:
            return {"status": "FAIL", "why": "a GPS board is fitted and no gps_pps.py is running"}
        try:
            st = json.loads(Path(path).read_text())
            age = (now or time.time()) - os.stat(path).st_mtime
        except (OSError, ValueError):
            return {"status": "FAIL", "why": "gps_pps.py's status.json cannot be read"}
        return board_row(st, age)
    stream = radio_head_stream(private, env)
    if stream is None:
        return {"status": "SKIP", "why": "no GPS board and no radio head with its own clock"}
    try:
        head = (hear or radio_head_note)(*stream)
    except OSError as e:
        return {"status": "NOT MEASURED", "why": f"cannot join the radio head's stream: {e.strerror or e}"}
    return head_row(head, chrony_tracking() if tracking is None else tracking)


def wwv_pc_hook():
    """WWV HOOK for step 0. Not run: WWV is off on Gangleri's scanner while the rest is proofed (Alex,
    2026-12-01; ROADMAP.md, "After the roadmap: WWV clock"). To wire it: read the tick timing from
    existing WWV recordings (the tick against the UTC second, as the 857Draws unit's run measured it)
    and report it here. Never turn WWV on in the scanner from here."""
    return {"status": "SKIP", "why": "WWV is off while the rest of the system is proofed (Alex, 2026-12-01)"}


TEMP_FAIL_C = 85.0      # the hottest CPU sensor at or over this, measured with nothing running of ours, fails
MIN_FREE_GIB = 1.0      # less free space than this on / or the data store fails: no room for one run's scratch
STORE_DEFAULT = "/srv/greybeard-store"   # gale-rx's "store" default (tools/gale_rx.py), $GALE_STORE wins
# vcgencmd get_throttled's bits (Raspberry Pi firmware): now in 0-3, since boot in 16-19
THROTTLE_BITS = ((0, "under-voltage"), (1, "ARM clock capped"), (2, "throttled"), (3, "soft temperature limit"))


def platform_row(h):
    """The CPU and board, from the host facts: model, board, architecture, logical CPUs and highest clock (GHz,
    so that no value has a radio frequency's shape). NOT MEASURED when no CPU name can be read."""
    cpu = h.get("cpu") or {}
    model = cpu_name(cpu.get("model"))
    if not model:
        return {"status": "NOT MEASURED", "why": "neither lscpu nor /proc/cpuinfo names the CPU"}
    ghz = round(cpu["max_mhz"] / 1000.0, 2) if isinstance(cpu.get("max_mhz"), (int, float)) else None
    row = {"status": "PASS", "cpu_model": model, "board": cpu.get("board"), "arch": cpu.get("arch"),
           "logical_cpus": h.get("nproc"), "max_ghz": ghz}
    row["why"] = (f"{model}" + (f" on {row['board']}" if row["board"] else "")
                  + f", {h.get('nproc')} logical CPUs" + (f", max clock {ghz:.2f} GHz" if ghz is not None else ""))
    return row


def temperature_row(roots=None):
    """The hottest CPU temperature now (tools/health_sample.py's own pick: the package, else the hottest
    coretemp, else the hottest sensor), from hwmon, else from /sys/class/thermal (a Raspberry Pi's
    cpu-thermal zone). FAIL at TEMP_FAIL_C or over."""
    sys.path.insert(0, str(HERE))
    import health_sample
    r = roots or health_sample.Roots()
    t = health_sample.temps(r)
    if not t:
        for d in sorted(glob.glob(os.path.join(r.sys, "class/thermal/thermal_zone*"))):
            v = health_sample.read_num(os.path.join(d, "temp"))
            if v is not None:
                name = (health_sample.read(os.path.join(d, "type")) or os.path.basename(d)).strip()
                t[f"thermal/{name}"] = round(v / 1000.0, 1)
    if not t:
        return {"status": "NOT MEASURED", "why": "no temperature sensor can be read (hwmon or thermal zone)"}
    c = health_sample.pkg_temp({"temps": t})
    sensor = next(k for k, v in t.items() if v == c)
    if c >= TEMP_FAIL_C:
        return {"status": "FAIL", "temp_c": c, "sensor": sensor, "why": f"{c:.1f} C now, at or over {TEMP_FAIL_C:g} C"}
    return {"status": "PASS", "temp_c": c, "sensor": sensor, "why": f"{c:.1f} C now"}


def parse_throttled(text):
    """vcgencmd get_throttled's "throttled=0x50000" -> the flag word, or None."""
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", text or "")
    return int(m.group(1), 16) if m else None


def throttling_row(which=shutil.which, run=None):
    """A Raspberry Pi's throttling, from vcgencmd get_throttled (read only). FAIL when any condition holds now, or
    the supply has dipped under-voltage since boot; a past clock cap, throttle or soft limit is reported and
    passes. SKIP where there is no vcgencmd (not a Raspberry Pi). run is for the tests."""
    exe = which("vcgencmd")
    if not exe:
        return {"status": "SKIP", "why": "no vcgencmd: not a Raspberry Pi"}
    out = (run or (lambda argv: sh(argv)))([exe, "get_throttled"])
    flags = parse_throttled(out)
    if flags is None:
        return {"status": "NOT MEASURED", "why": "vcgencmd get_throttled gave no flag word"}
    now = [name for bit, name in THROTTLE_BITS if flags >> bit & 1]
    past = [name for bit, name in THROTTLE_BITS if flags >> (bit + 16) & 1]
    row = {"throttled": f"0x{flags:x}", "now": now, "since_boot": past}
    parts = (["now: " + ", ".join(now)] if now else []) + (["since boot: " + ", ".join(past)] if past else [])
    why = "; ".join(parts) or "none now or since boot"
    bad = bool(now) or "under-voltage" in past
    return {**row, "status": "FAIL" if bad else "PASS", "why": why}


def free_space(path):
    """(free GiB for an unprivileged writer, total GiB) of the filesystem holding path."""
    st = os.statvfs(path)
    return round(st.f_bavail * st.f_frsize / 2**30, 1), round(st.f_blocks * st.f_frsize / 2**30, 1)


def storage_row(root="/", store=None, ismount=os.path.ismount, space=free_space):
    """Free space on / and on the data store ($GALE_STORE, else STORE_DEFAULT) where one is mounted. FAIL under
    MIN_FREE_GIB on either. ismount and space are for the tests."""
    store = store or os.environ.get("GALE_STORE") or STORE_DEFAULT
    try:
        rf, rt = space(root)
    except OSError as e:
        return {"status": "NOT MEASURED", "why": f"cannot read the root filesystem's free space: {e.strerror or e}"}
    row = {"root_free_gib": rf, "root_total_gib": rt, "store": "not mounted"}
    low = [f"/ has {rf:g} GiB free"] if rf < MIN_FREE_GIB else []
    if ismount(store):
        try:
            sf, st = space(store)
        except OSError as e:
            return {**row, "status": "NOT MEASURED", "why": f"cannot read the data store's free space: {e.strerror or e}"}
        row.update(store="mounted", store_free_gib=sf, store_total_gib=st)
        if sf < MIN_FREE_GIB:
            low.append(f"the data store has {sf:g} GiB free")
    why = (f"/ {rf:g} of {rt:g} GiB free; "
           + (f"data store {row['store_free_gib']:g} of {row['store_total_gib']:g} GiB free"
              if row["store"] == "mounted" else "no data store mounted"))
    if low:
        return {**row, "status": "FAIL", "why": f"under {MIN_FREE_GIB:g} GiB free: " + "; ".join(low)}
    return {**row, "status": "PASS", "why": why}


PC_ROWS = (("platform", "platform"), ("headroom", "headroom"), ("temperature", "temperature"),
           ("throttling", "throttling"), ("storage", "storage"), ("time", "time"), ("gps_pps", "GPS time"),
           ("sound_card", "sound card"), ("devices", "devices"), ("wwv", "WWV"))


def pc_summarise(rep):
    """(lines, overall, reason) from a pc report dict. overall: PASS, FAIL or INCOMPLETE."""
    h, rows = rep["host"], {k: v for k, v in rep["rows"].items() if k in dict(PC_ROWS)}
    cpu = h["cpu"]
    name = cpu_name(cpu.get("model")) or "unnamed CPU"
    if cpu.get("variant") not in (None, "other"):
        name += f" ({cpu['variant']})"
    if cpu.get("board"):
        name += f" on {cpu['board']}"
    # The clock in GHz: "max 1800.0 MHz" has an HF frequency's shape, and every line here must be shareable.
    clock = f", max {cpu['max_mhz'] / 1000.0:.2f} GHz" if isinstance(cpu.get("max_mhz"), (int, float)) else ""
    lines = [f"Step 0, the PC with nothing keyed, {rep['when_utc']}, host {h['hostname']}",
             f"  {'CPU':<11}{name}, {h['nproc']} logical CPUs{clock}"]
    usb = [f"{d['id']} {d['maker']} {d['product']}".strip() for d in h["usb_audio"]] or ["none plugged in"]
    lines.append(f"  {'USB audio':<11}{'; '.join(usb)}")
    present = [(k, label) for k, label in PC_ROWS if k in rows]
    for k, label in present:
        r = rows[k]
        lines.append(f"  {label:<11}{r['status']}: {r['why']}")
        if k == "devices":
            for name, ok in r.get("devices", {}).items():
                lines.append(f"  {'':<11}  {name}: {'present' if ok else 'MISSING'}")
    fails = [label for k, label in present if rows[k]["status"] == "FAIL"]
    open_ = [label for k, label in present if rows[k]["status"] not in ("PASS", "FAIL")]
    if fails:
        overall, reason = "FAIL", "; ".join(f"{label}: {rows[k]['why']}" for k, label in present if label in fails)
    elif open_:
        overall, reason = "INCOMPLETE", "measured steps pass; not measured: " + ", ".join(open_)
    else:
        overall, reason = "PASS", "every step passes"
    lines.append(f"Step 0 PC: {overall}: {reason}")
    return lines, overall, reason


def pc(a, rows=None):
    """Step 0, the PC with nothing keyed. rows, when given (tests), replaces the measured rows."""
    if rows is None:
        sys.path.insert(0, str(HERE))
        import sound_card_ppm
        import station_devices
        env = sound_card_ppm.unit_env()
        dev = station_devices.check(private=a.private, env=env)
        dev.pop("exit", None)
        rows = {"platform": platform_row(host_facts()), "headroom": headroom_row(), "temperature": temperature_row(),
                "throttling": throttling_row(), "storage": storage_row(), "time": time_row(),
                "gps_pps": pps_row(a.gps_status, private=a.private, env=env),
                "sound_card": sound_card_ppm.check(a.private, a.ppm_secs, a.max_ppm, env=env,
                                                   own_sender=getattr(a, "own_sender", False)),
                "devices": dev, "wwv": wwv_pc_hook()}
    rep = {"step0": "the PC, with nothing keyed", "when_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "host": host_facts(), "rows": rows}
    lines, overall, _ = pc_summarise(rep)
    rep["overall"] = overall
    text = "\n".join(lines) + "\n"
    if a.out:
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "step0-pc.json").write_text(json.dumps(rep, indent=1))
        (out / "step0-pc.txt").write_text(text)
    sys.stdout.write(text)
    return 1 if overall == "FAIL" else 0


# ---------------------------------------------------------------- finish (noise step, summary)

NOISE_PROCEDURE = """\
Noise floor (needs hands; nothing is typed in, the figures come from the captures):
  1. Coordinator step: book a window with the owner of the scanner on Gangleri. ale-scan holds
     the RSP2 while it runs; the capture needs the RSP2 to itself.
  2. Put the PC under test beside the RSP2 where it will live, on its own power and network
     cables. Same antenna and band for both captures. Pick a quiet channel in that band.
  3. PC switched off at the wall: record at least 60 s of raw CS16 I/Q from the RSP2, gains
     fixed (no AGC), with the quiet channel inside the span, and the PREFIX.json beside it
     (rate_readback, tuner_hz_readback), as phoenix-wwv's rsp2_stream.py --record writes it.
     This repo has no raw I/Q recorder of its own (ale-scan writes channel audio after AGC).
  4. PC on, running this command's chain load: record again with the same settings.
  5. scripts/m4_measure.sh --report-only REPORT --noise-off OFF.cs16 --noise-on ON.cs16
     --noise-dial-hz HZ   (the dial is read from the command line and never printed)."""


def noise_step(a):
    if not (a.noise_off and a.noise_on):
        return {"status": "NOT MEASURED", "why": "no captures given; see the procedure"}
    sys.path.insert(0, str(HERE))
    import iq_floor
    ns = argparse.Namespace(rate=a.noise_rate, center_hz=a.noise_center_hz, dial_hz=a.noise_dial_hz,
                            lo_hz=300.0, hi_hz=3000.0, bin_hz=10.0, segments=8, max_secs=None)
    off, on = iq_floor.measure(a.noise_off, ns), iq_floor.measure(a.noise_on, ns)
    v, rise, limit, rule = iq_floor.verdict(off, on, a.noise_max_rise_db)
    return {"status": v, "off": off, "on": on, "rise_db": rise, "limit_db": limit, "rule": rule}


def summarise(rep):
    """(lines, overall) from a report dict. overall: PASS, FAIL or INCOMPLETE."""
    h, ch, run_, rows = rep["host"], rep["chain"], rep["run"], rep["rows"]
    cpu = h["cpu"]
    lines = [f"M4 measurement, {rep['when_utc']}, host {h['hostname']}",
             f"  CPU        {cpu['model']} ({cpu['variant']}), {h['nproc']} logical CPUs, max {cpu['max_mhz']} MHz, "
             f"no_turbo={h.get('no_turbo')}"]
    codecs = sorted(set(h["codecs"].values())) or ["none found"]
    lines.append(f"  codec      {', '.join(codecs)}")
    usb = [f"{d['id']} {d['maker']} {d['product']}".strip() for d in h["usb_audio"]] or ["none plugged in"]
    lines.append(f"  USB audio  {'; '.join(usb)}")
    p = rep["plan"]
    lines.append(f"  plan       {p['source']}: {p['channels']} channels in {p['windows']} windows "
                 f"{p['per_window']}, {p['rate'] / 1e6:g} MS/s, dwell {p['dwell_s']:g} s, ALE full search")
    lines.append(f"  run        {run_['wall_s']} s wall for {run_['replay_s']} s of replay "
                 f"(pace {run_['pace_ratio']}, {'kept' if run_['kept_pace'] else 'FELL BEHIND'})")
    for k, label in (("ale_scan", "ale-scan"), ("ale_engine", "ale-engine"), ("m110a_rx", "110A"), ("m110d_rx", "110D")):
        r = rows[k]
        if "cores" in r and r["cores"] is not None:
            extra = f", {r['words']} words" if "words" in r else ""
            if "runs" in r:
                extra = (f", {r['runs']} runs, {r.get('decoded', '?')} decoded, {r['decode_s_per_run']} s per "
                         f"{r['signal_s']} s signal, exits {r['exits']}")
            lines.append(f"  {label:<10} {r['cores']:.2f} cores{extra}")
        else:
            lines.append(f"  {label:<10} {r.get('status', 'SKIP')}")
    lines.append(f"  WWV        {rows['wwv']['status']}: {rows['wwv']['why']}")
    c = rep["conditions"]
    lines.append(f"  conditions other load {c['other_load_cores']} cores during the run, loadavg before "
                 f"{' '.join(c['loadavg_before'])}")
    if c.get("thermal"):
        lines.append(f"  thermal    {thermal_line(c['thermal'])}")

    # A chain that decodes nothing is not the chain being measured: its CPU figure does not count.
    dead = []
    if not rows["ale_engine"].get("words"):
        dead.append("ALE (no words)")
    for k, label in (("m110a_rx", "110A"), ("m110d_rx", "110D")):
        r = rows[k]
        if "runs" in r and r.get("decoded", 1) < r["runs"]:
            dead.append(f"{label} ({r.get('decoded')} of {r['runs']} decoded)")
    lines.append(f"  decodes    {'all parts decoded' if not dead else 'FAILED: ' + ', '.join(dead)}")
    wwv_label = "included" if ch.get("includes_wwv") else "not included"
    cpu_ok = rows["wwv"]["status"] != "FAIL" and ch["pct_of_machine"] <= ch["pass_pct"] and run_["kept_pace"] and not dead
    lines.append(f"  CPU        chain {ch['cores']:.2f} cores = {ch['pct_of_machine']} % of the machine "
                 f"(pass <= {ch['pass_pct']:g} %, WWV {wwv_label}): {'PASS' if cpu_ok else 'FAIL'}")
    n = rep.get("noise", {"status": "NOT MEASURED"})
    if n["status"] in ("PASS", "FAIL"):
        lines.append(f"  noise      off {n['off']['dbfs_per_hz']} on {n['on']['dbfs_per_hz']} dBFS/Hz, rise "
                     f"{n['rise_db']:+} dB, limit {n['limit_db']} dB: {n['status']}")
    else:
        lines.append(f"  noise      {n['status']}")
    if not cpu_ok or n["status"] == "FAIL":
        overall = "FAIL"
    elif n["status"] != "PASS" or rows["wwv"]["status"] != "PASS":
        overall = "INCOMPLETE"
    else:
        overall = "PASS"
    lines.append(f"M4: {overall}" + (" (measured steps pass; WWV and/or noise not measured)" if overall == "INCOMPLETE" else ""))
    return lines, overall


def finish(a):
    path = Path(a.report)
    rep = json.loads(path.read_text())
    if rep.get("kind") == "modems-live":
        lines, overall = summarise_modems(rep)
        rep["overall"] = overall
        path.write_text(json.dumps(rep, indent=1))
        text = "\n".join(lines) + "\n"
        path.with_suffix(".txt").write_text(text)
        sys.stdout.write(text)
        return 1 if overall == "FAIL" else 0
    if invalid_window(rep["run"]["wall_s"], rep["rows"]["ale_scan"].get("exit", 0)):
        return 2
    try:
        rep["noise"] = noise_step(a)
    except (OSError, ValueError, RuntimeError) as e:
        print(f"m4_measure: noise: {e}", file=sys.stderr)
        return 2
    lines, overall = summarise(rep)
    rep["overall"] = overall
    path.write_text(json.dumps(rep, indent=1))
    text = "\n".join(lines) + "\n"
    if rep["noise"]["status"] == "NOT MEASURED":
        text += "\n" + NOISE_PROCEDURE + "\n"
    path.with_suffix(".txt").write_text(text)
    sys.stdout.write(text)
    return 1 if overall == "FAIL" else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--bundle", required=True)
    p.add_argument("--build", required=True)
    p.add_argument("--wwv-live", required=True)
    p.add_argument("--wwv-commit", required=True)
    p.add_argument("--modem-bin", required=True)
    p.add_argument("--tx-bin", help="where m110a_tx is, run here (default --modem-bin); --arch aarch64 builds it native")
    p.add_argument("--t5", required=True)
    p.add_argument("--shape", default=",".join(map(str, LIVE_SHAPE)))
    p.add_argument("--plan")
    p.add_argument("--seg-secs", type=float, default=6.0)
    p.add_argument("--a110-secs", type=int, default=10)
    p.add_argument("--modem-commit", default="")
    p.add_argument("--repo-commit", default="")
    p.add_argument("--remake", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--bundle", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--secs", type=float, default=30.0)
    r.add_argument("--cache")
    r.add_argument("--no-modems", action="store_true")
    r.add_argument("--modems-only", action="store_true",
                   help="the live receive modems on one radio's stream, no ALE (run_modems); --secs is rounded up "
                        "to whole cycles")
    r.add_argument("--modems", default="110a,110d", help="with --modems-only: 110a, 110d or both (default)")
    r.add_argument("--wwv-live", help="override the bundled wwv_live executable")
    f = sub.add_parser("finish")
    f.add_argument("--report", required=True)
    f.add_argument("--noise-off")
    f.add_argument("--noise-on")
    f.add_argument("--noise-dial-hz", type=float)
    f.add_argument("--noise-rate", type=float)
    f.add_argument("--noise-center-hz", type=float)
    f.add_argument("--noise-max-rise-db", type=float)
    sub.add_parser("facts")
    c = sub.add_parser("pc")
    c.add_argument("--out", help="write step0-pc.json and step0-pc.txt here")
    c.add_argument("--ppm-secs", type=float, default=600.0, help="how long the sound card is measured")
    c.add_argument("--max-ppm", type=float, default=None, help="fail the sound card over this |ppm|")
    c.add_argument("--own-sender", action="store_true",
                   help="under the engineering take-over: send the card's stream for the sound card's window "
                        "(tools/sound_card_ppm.py --own-sender)")
    c.add_argument("--gps-status", help="gps_pps.py's status.json (default: the running one's)")
    c.add_argument("--private", help="gale-rx's private directory (default: gale-rx's own)")
    a = ap.parse_args(argv)
    if a.cmd == "prepare":
        return prepare(a)
    if a.cmd == "run":
        return run_modems(a) if a.modems_only else run(a)
    if a.cmd == "finish":
        if (a.noise_off or a.noise_on) and not (a.noise_off and a.noise_on and a.noise_dial_hz is not None):
            ap.error("the noise step needs --noise-off, --noise-on and --noise-dial-hz together")
        return finish(a)
    if a.cmd == "pc":
        return pc(a)
    print(json.dumps(host_facts(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
