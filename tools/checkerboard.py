#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read a MARS region frequency matrix ("checkerboard") into a schedule and plans.

Input: the checkerboard PDF as text (pdftotext -layout). It is CUI: run this only
on local copies, write only under local/ (git-ignored), and never print its
frequencies. Output:
  local/checkerboard.json   channel designators -> dial Hz; hourly slots (Zulu) with
                            the R4 primary and traffic channels and each day's nets;
                            the ALE channel list (ALE SOUTH)
  local/net_plans/*.plan    one ale-scan plan per distinct channel set
  local/net_schedule.txt    "DAY HHMM PLAN" lines, Zulu, for ale_schedule.py

What each slot listens to:
  net slot   that day's net channels with the hour's R4 PRIMARY and R4 TRAFFIC: held
             (one window: no hopping) and recorded whole by ale-engine; ALE SOUTH
             channels inside the same window are decoded too
  free slot  the hour's R4 PRIMARY and R4 TRAFFIC plus ALE SOUTH (ALE is authorised on
             ALE channels only), scanned window by window as tools/qrg_plan.py does

  checkerboard.py local/checkerboard.txt [--out local] [--rate 8000000] [--bw-khz 7000]
  checkerboard.py local/checkerboard.txt --summary      # counts only, no frequencies
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qrg_plan import EDGE_GUARD_HZ, plan_windows  # noqa: E402

DESIG = re.compile(r"\b(M\d{3}|S\d{3}|R\d{2}|AH2|TV[EG]|P[BCEH]|KILO|XRAY)\b")
FREQ = re.compile(r"(?<![\d.])(\d{4,5}(?:\.\d+)?)\s*kHz")
INLINE = re.compile(r"\b(M\d{3}|S\d{3}|R\d{2}|AH2)\s+(\d{4,5}(?:\.\d+)?)\s*(kHz|USB)")
SLOT = re.compile(r"^\s*(\d{4})Z\s+(.+?)\s{2,}(M\d{3})\s+(M\d{3})\s+(.*)$")
DAYS = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"]
CHANNEL_CENTER_HZ = 1800  # audio centre of a channel (src/channelizer.h Channel::CENTER_HZ)


def designators(lines):
    """designator -> dial Hz, from table rows and inline 'designator + frequency + USB' forms."""
    hz = {}
    ale = []
    for i, line in enumerate(lines):
        for d, f, unit in INLINE.findall(line):
            hz.setdefault(d, int(round(float(f) * 1000)))
            if unit == "USB":
                ale.append(d)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if not FREQ.search(nxt) or "Dial" not in nxt and "Sundays" not in nxt:
            continue
        ds = [(m.start(), m.group(1)) for m in DESIG.finditer(line)
              if not INLINE.match(line[m.start():])]
        fs = [(m.start(), m.group(1)) for m in FREQ.finditer(nxt)
              if not INLINE.search(nxt[max(0, m.start() - 6):m.end()])]
        if not ds or not fs:
            continue
        if len(ds) == len(fs):
            pairs = zip(ds, fs)
        else:  # nearest column, in order
            pairs, j = [], 0
            for fpos, f in fs:
                while j + 1 < len(ds) and abs(ds[j + 1][0] - fpos) < abs(ds[j][0] - fpos):
                    j += 1
                pairs.append((ds[j], (fpos, f)))
                j = min(j + 1, len(ds) - 1)
        for (_, d), (_, f) in pairs:
            hz.setdefault(d, int(round(float(f) * 1000)))
    return hz, list(dict.fromkeys(ale))


def slots(lines):
    out = []
    for line in lines:
        m = SLOT.match(line)
        if not m:
            continue
        zulu, _local, pri, trf, rest = m.groups()
        cells = [c.strip() for c in re.split(r"\s{2,}", rest.strip()) if c.strip()]
        if len(cells) != 7:  # cells ran together: the same net every day
            ds = list(dict.fromkeys(DESIG.findall(rest)))
            day_nets = {d: ds for d in DAYS}
        else:
            day_nets = {d: [x for x in DESIG.findall(c)] for d, c in zip(DAYS, cells)}
        prev = next((o for o in out if o["zulu"] == zulu), None)
        if prev:  # the matrix repeats a Zulu hour on more than one row: merge them
            for d in DAYS:
                prev["nets"][d] = list(dict.fromkeys(prev["nets"][d] + day_nets[d]))
            continue
        out.append({"zulu": zulu, "primary": pri, "traffic": trf, "nets": day_nets})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text")
    ap.add_argument("--out", default="local")
    ap.add_argument("--rate", type=int, default=8000000)
    ap.add_argument("--bw-khz", type=int, default=7000)
    ap.add_argument("--dwell", type=float, default=2.0)
    ap.add_argument("--summary", action="store_true")
    a = ap.parse_args()
    lines = open(a.text, encoding="utf-8", errors="replace").read().splitlines()
    hz, ale = designators(lines)
    sl = slots(lines)
    missing = sorted({d for s in sl for d in [s["primary"], s["traffic"]] + [x for v in s["nets"].values() for x in v]
                      if d not in hz})
    if a.summary:
        print(f"{len(hz)} channel designators with frequencies, {len(ale)} ALE SOUTH channels, "
              f"{len(sl)} hourly slots; designators used in slots without a frequency: {missing or 'none'}")
        return
    usable = min(a.bw_khz * 1000, a.rate) / 2 - EDGE_GUARD_HZ
    plans, sched = {}, []
    os.makedirs(os.path.join(a.out, "net_plans"), exist_ok=True)
    ok = lambda f: 1_600_000 <= f < 30_000_000
    for s in sl:
        for day in DAYS:
            nets = s["nets"][day]
            watch = [s["primary"], s["traffic"]]
            if nets:
                # A scheduled net: hold the net channels' window(s) and record them
                # whole; ALE SOUTH channels inside those windows are decoded for free.
                mode = "net"
                rec = {d: hz[d] for d in dict.fromkeys(watch + nets) if d in hz and ok(hz[d])}
                windows = plan_windows(sorted(set(rec.values())), usable)
                windows = [(c, sorted(set(m) | {hz[d] for d in ale if d in hz and ok(hz[d])
                                                 and abs(hz[d] + CHANNEL_CENTER_HZ - c) <= usable - 1500}))
                           for c, m in windows]
                dwell = 3600 if len(windows) == 1 else 30
            else:
                # Free hour: scan the hour's watch channels and ALE SOUTH.
                mode = "scan"
                rec = {}
                freqs = sorted({hz[d] for d in watch + ale if d in hz and ok(hz[d])})
                windows = plan_windows(freqs, usable)
                dwell = a.dwell
            key = (mode, tuple((c, tuple(m)) for c, m in windows), tuple(sorted(rec.items())))
            if key not in plans:
                name = f"net{len(plans) + 1:02d}"
                with open(os.path.join(a.out, "net_plans", name + ".plan"), "w") as f:
                    f.write(f"# from the region checkerboard (CUI): {mode} plan\n"
                            f"rate {a.rate}\nbw_khz {a.bw_khz}\ndwell {dwell}\nwwv auto 240 25\n")
                    if rec:
                        f.write("record " + " ".join(f"{v}:{d}" for d, v in rec.items()) + "\n")
                    for c, members in windows:
                        f.write(f"window {c} " + " ".join(map(str, members)) + "\n")
                os.chmod(os.path.join(a.out, "net_plans", name + ".plan"), 0o600)
                plans[key] = (name, len(windows), sum(len(m) for _, m in windows))
            # The day columns are local (US Eastern) days: the 00-02Z rows are that
            # day's evening, which is already the next day in UTC.
            uday = DAYS[(DAYS.index(day) + 1) % 7] if int(s["zulu"]) < 1000 else day
            sched.append(f"{uday} {s['zulu']} {os.path.join(a.out, 'net_plans', plans[key][0] + '.plan')} {mode}"
                         f"  # {s['primary']}/{s['traffic']} + {'/'.join(nets) or 'FREE'}")
    with open(os.path.join(a.out, "net_schedule.txt"), "w") as f:
        f.write("# DAY HHMM(Zulu) PLAN MODE -- from the region checkerboard (CUI); a slot runs until the next\n")
        f.write("\n".join(sched) + "\n")
    with open(os.path.join(a.out, "checkerboard.json"), "w") as f:
        json.dump({"designators": hz, "ale_south": ale, "slots": sl}, f, indent=1)
    for p in (os.path.join(a.out, "net_schedule.txt"), os.path.join(a.out, "checkerboard.json")):
        os.chmod(p, 0o600)
    print(f"{len(sl)} slots x 7 days -> {len(plans)} distinct plans "
          f"(windows per plan {min(v[1] for v in plans.values())}-{max(v[1] for v in plans.values())}, "
          f"channels {min(v[2] for v in plans.values())}-{max(v[2] for v in plans.values())}); "
          f"missing designators: {missing or 'none'}")


if __name__ == "__main__":
    main()
