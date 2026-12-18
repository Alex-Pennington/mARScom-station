#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scan_summary: run ale-scan for a fixed time and keep only a summary of it: counts, never a call.

  python3 -I scan_summary.py --seconds S --out FILE -- ALE-SCAN-ARGV...

It runs on the station (station_char record LABEL scan --ssh copies it there with ale-scan and the plan). ale-scan
gets --stop-at S seconds from now, ends at the first visit end after it, and is stopped (TERM, then KILL) if it is
still running STOP_GRACE_S later. Its stdout (one JSON line per ALE word, with the calls in it) and its stderr are
read through pipes and never written anywhere; FILE gets only:

  ran_s, exit, ended          how long it ran, its exit code, and to_the_end | early | stopped
  words, frames, stations     ALE words heard; frames (a channel's words with no gap over FRAME_GAP_S); the
                              stations, as a count of distinct TIS/TWAS addresses (the addresses are not kept)
  channels                    how many plan channels had a word
  sinad_db                    the words' SINAD: min, median, max (null with no word)
  rate, direct, rail_samples, overload_visits, breaks
                              from ale-scan's own lines: its rate, the RTL-SDR's direct sampling mode, samples at
                              the rail, visits its gain rule stepped down on (more than 100 per million at the
                              rail), timeline breaks
  cpu_s, cpu_core_pct, cpu_machine_pct, cores, load1
                              ale-scan's CPU time (user and system, its threads together); as a share of one core
                              and of the machine over the run; the machine's cores; the 1-minute load at the end
  said                        when it did not run to the end: its last line, every run of digits as N

Exit: 0 summary written (whatever ale-scan did); 2 bad use.
"""
import argparse
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import threading
import time

FRAME_GAP_S = 2.0      # a new frame when a channel's next word comes later than this
STOP_GRACE_S = 120     # past the stop time, ale-scan is stopped
END_FRACTION = 0.9     # ran to the end: at least this share of the time asked
CONCLUSIONS = ("TIS", "TWAS")


class Summary:
    def __init__(self):
        self.words = 0
        self.by_channel = {}   # khz -> last word time and the frames counted
        self.frames = 0
        self.addrs = set()     # in memory only, for the count
        self.sinad = []
        self.rate = None
        self.direct = None
        self.rail = None
        self.breaks = None
        self.overload_visits = 0
        self.last_line = ""
        self.lock = threading.Lock()

    def word(self, line):
        try:
            w = json.loads(line)
        except ValueError:
            return
        if not isinstance(w, dict) or "type" not in w:
            return
        with self.lock:
            self.words += 1
            khz, t = w.get("khz"), w.get("unix")
            if isinstance(t, (int, float)):
                last = self.by_channel.get(khz)
                if last is None or t - last > FRAME_GAP_S:
                    self.frames += 1
                self.by_channel[khz] = t
            if w.get("type") in CONCLUSIONS and isinstance(w.get("chars"), str) and w["chars"].strip():
                self.addrs.add(w["chars"].strip())
            if isinstance(w.get("sinad"), (int, float)):
                self.sinad.append(float(w["sinad"]))

    def said(self, line):
        line = line.rstrip("\n")
        with self.lock:
            if line.startswith("ale-scan: "):
                self.last_line = line
            m = re.search(r"channels in \d+ windows, (\d+) S/s", line)
            if m:
                self.rate = int(m.group(1))
            m = re.search(r"ale-scan: rtlsdr: direct sampling (\d)", line)
            if m:
                self.direct = int(m.group(1))
            m = re.search(r"ale-scan: rtlsdr: (\d+) samples at the rail, (\d+) timeline breaks", line)
            if m:
                self.rail, self.breaks = int(m.group(1)), int(m.group(2))
            if ": ADC overload" in line or ": rtlsdr overload" in line:  # a visit its gain rule stepped down on
                self.overload_visits += 1


def pump(stream, fn):
    for raw in iter(stream.readline, b""):
        fn(raw.decode("utf-8", "replace"))
    stream.close()


def run(seconds, argv, now=time.time):
    s = Summary()
    start = now()
    t0 = time.monotonic()
    p = subprocess.Popen([*argv, "--stop-at", f"{start + seconds:.0f}"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    threads = [threading.Thread(target=pump, args=(p.stdout, s.word), daemon=True),
               threading.Thread(target=pump, args=(p.stderr, s.said), daemon=True)]
    for t in threads:
        t.start()
    stopped = False
    deadline = t0 + seconds + STOP_GRACE_S
    while True:
        pid, status, usage = os.wait4(p.pid, os.WNOHANG)
        if pid:
            break
        if time.monotonic() > deadline and not stopped:
            stopped = True
            p.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 30
        elif time.monotonic() > deadline:
            p.kill()
            pid, status, usage = os.wait4(p.pid, 0)
            break
        time.sleep(0.2)
    p.returncode = os.waitstatus_to_exitcode(status)
    for t in threads:
        t.join(10)
    ran = time.monotonic() - t0
    cpu = usage.ru_utime + usage.ru_stime
    cores = os.cpu_count() or 1
    try:
        load1 = float(open("/proc/loadavg").read().split()[0])
    except (OSError, ValueError, IndexError):
        load1 = None
    if stopped:
        ended = "stopped"
    elif p.returncode == 0 and ran >= END_FRACTION * seconds:
        ended = "to_the_end"
    else:
        ended = "early"
    sinad = sorted(s.sinad)
    return {
        "seconds": seconds, "ran_s": round(ran, 1), "exit": p.returncode, "ended": ended,
        "words": s.words, "frames": s.frames, "stations": len(s.addrs), "channels": len(s.by_channel),
        "sinad_db": [round(sinad[0], 1), round(statistics.median(sinad), 1), round(sinad[-1], 1)] if sinad else None,
        "rate": s.rate, "direct": s.direct, "rail_samples": s.rail, "overload_visits": s.overload_visits,
        "breaks": s.breaks, "cpu_s": round(cpu, 1), "cpu_core_pct": round(100.0 * cpu / max(ran, 1e-9), 1),
        "cpu_machine_pct": round(100.0 * cpu / max(ran, 1e-9) / cores, 1), "cores": cores, "load1": load1,
        "said": None if ended == "to_the_end" else re.sub(r"\d+", "N", s.last_line)[:200],
    }


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--" not in argv:
        print("scan_summary: give -- and ale-scan's command after the options", file=sys.stderr)
        return 2
    cut = argv.index("--")
    ap = argparse.ArgumentParser(prog="scan_summary.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--seconds", type=float, required=True)
    ap.add_argument("--out", required=True)
    try:
        a = ap.parse_args(argv[:cut])
    except SystemExit as x:
        return 0 if x.code == 0 else 2
    cmd = argv[cut + 1:]
    if not cmd or not a.seconds > 0:
        print("scan_summary: a command and --seconds above 0", file=sys.stderr)
        return 2
    doc = run(a.seconds, cmd)
    tmp = a.out + ".part"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
