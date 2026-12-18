#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Merge the scan plans of any number of services into one ale-scan plan (Data link: the scan
set; docs/station-controller.md, "The scanner").

  merge_plan.py --plan S PATH [--plan S PATH ...] -o OUT
                [--local-only S ...] [--trimmable S ...] [--auto-only S ...]

Each --plan names a service S and its scan plan. A plan's own "service" line (or "world", read as
it for one release) must name S; a plan without one is S's. Each chan line ("chan HZ LABEL SERVICE
[plus] [auto]") must name S too. Each service's channels are packed into windows of their own, as
tools/qrg_plan.py packs them: no window holds channels of two services, because the station never
forwards between networks. One scan cycle visits the services in the order given.

The merged plan says "services S1 S2 ..." and carries a chan line for every dial, so ale-scan tags
each word with its channel's service: a dial its plan names no label for gets the label "-" (ale-scan
then names it by its place). Everything a plan says about its own channels stays: its record and
voice lines, and the first plan's wwv line.

--local-only S: S's windows never go to the overflow engine or the spool (the table's
overflow_engine false). --trimmable S: ale-scan's "trim on" may drop S's channels not marked auto
(the table's trim auto_only). --auto-only S: take only S's channels marked auto.

A plan's "scan_rate CHPS" line is its scan rate in channels per second (MIL-STD-188-141B A.4.2.1:
2 or 5). When any plan has one, the merged plan's dwell is made from it, not taken from the plans: one
scan cycle over the merged windows lasts Ts = C / CHPS (Table A-XV, Ts = C x Td), C the channels
scanned, with the highest rate any plan gives; the merged plan carries that scan_rate line.

A plan's "receiver audio" line marks the plan of a receiver of one channel's audio (tools/qrg_plan.py
--audio-receiver; ale-scan --source cat-audio): its windows are one channel each, centred on the dial. Plans
merge only with plans of the same receiver; the merged plan of audio plans is one too, its windows one channel
each, 48000 S/s and bw_khz 3. --audio-receiver makes the merged plan an audio plan from any service plans (their
dials and labels; their rate and bandwidth do not apply): with a scan rate its dwell is Td = 1 / CHPS, refused
when Td cannot hold one whole word (qrg_plan.audio_dwell). Without either, nothing changes.

Refused: two plans of one service, a plan or chan line of another service, "both", a rate,
bandwidth, scan rate, or (with no scan rate) dwell that differs between plans, a plan with no windows. A dial two services' plans
both hold stays with the service given first and is left out of the later one. OUT may hold
restricted frequencies: it is written mode 0600 and belongs under local/, never in git. Nothing
printed carries a frequency. No service's name is in this code: the tables say which there are.
"""
import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qrg_plan import (AUDIO_BW_KHZ, AUDIO_HZ, AUDIO_RATE, AUDIO_RECEIVER_LINE, EDGE_GUARD_HZ,  # noqa: E402,F401
                      audio_dwell, audio_windows, plan_windows, rate_dwell)

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
NOT_NAMES = ("both",)
DEFAULTS = (("rate", 8e6), ("bw_khz", 7000.0), ("dwell", 2.0))
NO_LABEL = "-"


class PlanError(Exception):
    """A plan or a merge that is refused; the message carries no frequency."""


def is_service(s):
    return isinstance(s, str) and bool(NAME_RE.match(s)) and s not in NOT_NAMES


def read_plan(path, service):
    """The plan at path, as a plan of service. Raises PlanError."""
    if not is_service(service):
        raise PlanError(f"{service!r} is not a service name")
    name = os.path.basename(path)
    p = {"service": service, "path": path, "rate": None, "bw_khz": None, "dwell": None, "scan_rate": None, "dials": [],
         "keep": [], "chan": {}, "audio": False}
    try:
        f = open(path, encoding="utf-8")
    except OSError as e:
        raise PlanError(f"{name}: cannot be read ({e.strerror})") from None
    with f:
        for n, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            t = line.split()
            k = t[0]
            try:
                if k in ("rate", "bw_khz", "dwell"):
                    p[k] = float(t[1])
                elif k == "scan_rate":
                    p[k] = float(t[1])
                    if not 0 < p[k] <= 10:
                        raise PlanError(f"{name}:{n}: scan_rate is above 0 and at most 10 channels per second")
                elif k in ("service", "world"):
                    if t[1] != service:
                        raise PlanError(f"{name}:{n}: the plan says {k} {t[1]}, not {service}")
                elif k == "services":
                    raise PlanError(f"{name}:{n}: a merged plan is not a service's scan plan")
                elif k == "window":
                    p["dials"] += [int(round(float(x))) for x in t[2:]]
                elif k == "chan":
                    if len(t) < 4 or t[3] != service:
                        raise PlanError(f"{name}:{n}: chan line not of service {service}")
                    flags = [x for x in t[4:] if x in ("plus", "auto")]
                    p["chan"][int(round(float(t[1])))] = (t[2], flags)
                elif k in ("record", "voice", "wwv"):
                    p["keep"].append(line)
                elif k in ("local-only", "trimmable"):
                    pass  # the merge sets these from the tables
                elif k == "receiver":
                    if line != AUDIO_RECEIVER_LINE:
                        raise PlanError(f"{name}:{n}: the receiver line is \"{AUDIO_RECEIVER_LINE}\"")
                    p["audio"] = True
                else:
                    raise PlanError(f"{name}:{n}: unknown key {k}")
            except (IndexError, ValueError):
                raise PlanError(f"{name}:{n}: malformed {k} line") from None
    if not p["dials"]:
        raise PlanError(f"{name}: no windows")
    return p


def num(v):
    return str(int(v)) if float(v).is_integer() else str(v)


def merge(plans, local_only=(), trimmable=(), auto_only=(), audio_receiver=False):
    """plans: read_plan() results, in scan order. audio_receiver: make an audio receiver's plan of them whatever
    they are. Returns (lines, summary without frequencies)."""
    if not plans:
        raise PlanError("no plan to merge")
    seen = [p["service"] for p in plans]
    if len(set(seen)) != len(seen):
        raise PlanError("two plans of one service")
    for opt, names in (("--local-only", local_only), ("--trimmable", trimmable), ("--auto-only", auto_only)):
        for s in names:
            if s not in seen:
                raise PlanError(f"{opt} {s}: no plan of that service")
    if not audio_receiver and len({p["audio"] for p in plans}) != 1:
        raise PlanError("an audio receiver's plan merges only with audio receivers' plans")
    audio = audio_receiver or plans[0]["audio"]
    chps = [p["scan_rate"] for p in plans if p["scan_rate"]]
    for k, default in DEFAULTS:
        if k == "dwell" and chps:
            continue  # made from the scan rate below
        if k != "dwell" and audio_receiver:
            continue  # the audio's own
        if len({p[k] or default for p in plans}) != 1:
            raise PlanError(f"{k} differs between the plans")
    rate, bw, dwell = (plans[0][k] or d for k, d in DEFAULTS)
    if audio_receiver:
        rate, bw = AUDIO_RATE, AUDIO_BW_KHZ
    chps = max(chps) if chps else None
    usable = min(bw * 1000, rate) / 2 - EDGE_GUARD_HZ
    taken, windows, chans, counts, clash = set(), [], [], [], 0
    for p in plans:
        s = p["service"]
        dials = []
        for hz in sorted(set(p["dials"])):
            label, flags = p["chan"].get(hz, (NO_LABEL, []))
            if s in auto_only and "auto" not in flags:
                continue
            if hz in taken:
                clash += 1
                continue
            dials.append(hz)
            chans.append(" ".join(["chan", str(hz), label, s] + flags))
        taken.update(dials)
        windows += audio_windows(dials) if audio else plan_windows(dials, usable)
        counts.append(f"{s} {len(dials)}")
    if not windows:
        raise PlanError("no channel left to scan")
    if chps and audio:
        try:
            dwell = audio_dwell(chps)
        except ValueError as e:
            raise PlanError(str(e)) from None
    elif chps:
        dwell = rate_dwell(len(chans), len(windows), chps)
    out = ["# ale-scan plan: merged by tools/merge_plan.py. May hold restricted frequencies: local/ only.",
           "services " + " ".join(seen), f"rate {num(rate)}", f"bw_khz {num(bw)}", f"dwell {num(dwell)}"]
    if chps:
        out.append(f"scan_rate {num(chps)}")
    if audio:
        out.append(AUDIO_RECEIVER_LINE)
    else:  # an audio receiver cannot be tuned to WWV for its clock: no wwv line
        out += [ln for pl in plans for ln in pl["keep"] if ln.startswith("wwv")][:1]
    out += ["window " + str(c) + " " + " ".join(str(f) for f in m) for c, m in windows]
    out += [ln for p in plans for ln in p["keep"] if not ln.startswith("wwv")]
    out += [f"local-only {s}" for s in seen if s in local_only]
    out += [f"trimmable {s}" for s in seen if s in trimmable]
    out += chans
    summary = (f"{len(chans)} channels in {len(windows)} windows ({', '.join(counts)}), "
               f"cycle {len(windows) * dwell:.1f} s" + (f" ({num(chps)} channels per second)" if chps else "")
               + (f"; {clash} channel(s) on another service's dial left out" if clash else ""))
    return out, summary


def write_plan(lines, out):
    """Write the plan whole, mode 0600, by a rename."""
    tmp = out + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", nargs=2, action="append", default=[], metavar=("SERVICE", "PATH"), required=True)
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--local-only", action="append", default=[], metavar="SERVICE")
    ap.add_argument("--trimmable", action="append", default=[], metavar="SERVICE")
    ap.add_argument("--auto-only", action="append", default=[], metavar="SERVICE")
    ap.add_argument("--audio-receiver", action="store_true",
                    help="the plan of a receiver of one channel's audio (ale-scan --source cat-audio)")
    a = ap.parse_args(argv)
    try:
        lines, summary = merge([read_plan(path, s) for s, path in a.plan], a.local_only, a.trimmable, a.auto_only,
                               a.audio_receiver)
        write_plan(lines, a.out)
    except PlanError as e:
        print(f"merge_plan: refused: {e}", file=sys.stderr)
        return 2
    print(summary, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
