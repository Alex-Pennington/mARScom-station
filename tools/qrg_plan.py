#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn MARS-ALE .qrg scan groups into an ale-scan tuning plan.

A .qrg file is a MARS-ALE database dump. The lines used here:
  SCANGROUP <n> LABEL "<name>"
  ADD CHANNEL <rx_hz> <rx_mode> <tx_hz> <tx_mode> <groups> ...
where <groups> is a bitmask: bit n-1 set means the channel is in scan group n.

The plan packs the chosen channels into as few RSP2 tuning windows as fit the
receiver's usable bandwidth, keeping each channel clear of the tuner's DC spot.
ale-scan decodes every channel of a window at once and hops between windows.

.qrg files and plans carry the same frequencies (CUI). Keep both out of git:
write plans under local/, which .gitignore covers.

The one exception is a public list: --hflink reads a file of HFLINK channel-matrix rows in
place of a .qrg, for the service whose table --service-table names (that service's own table,
checked by the loader's rules, tools/services.py), and the plan made from it may be in git.
Such a plan says "service S" and labels each channel with its HFLINK label on a "chan" line
(docs/services.md, receive.scan_plan):
  chan DIAL_HZ LABEL S [plus] [auto]
plus: HFLINK marks the channel NET+ ("important to scan in your area") in the column used;
auto: its whole 3 kHz USB passband lies in one of the service's automatic-control segments
(its table's radio.auto_segments_hz). The scanner shows labels, never frequencies, and
--auto-only keeps only the auto channels (the trimmed set). No service's name or rule is in
this code.

--audio-receiver: the plan of a receiver that gives one channel's audio, not wideband I/Q (an IC-PCR2500
tuned by CAT, ale-scan --source cat-audio; issue #172). Each channel is a window of its own, the window's
centre its dial (no DC guard: the audio has none), at 48000 S/s and bw_khz 3, and the plan says "receiver
audio". With --scan-rate the dwell is Td = 1 / CHPS (rate_dwell, one channel a window); a rate whose Td cannot
hold one whole word (Trw 392 ms, MIL-STD-188-141B) is refused. Without --audio-receiver nothing a plan holds
changes.

usage:
  qrg_plan.py FILE.qrg --list
  qrg_plan.py FILE.qrg --group N|LABEL [--group ...] [-o local/plan.txt]
              [--rate 8000000] [--bw-khz 7000] [--dwell 2.0]
              [--wwv-khz auto --wwv-every-min 240 --wwv-mins 25]
  qrg_plan.py --hflink ROWS.txt --service-table plans/services/S.json --net HFN [--column USA]
              [--auto-only] [--scan-rate CHPS] [-o PLAN] [same window and wwv options]
  either with --audio-receiver (no --rate, --bw-khz or wwv options)
"""
import argparse
import os
import re
import sys

AUDIO_HZ = 3000          # USB audio width above the dial
DC_GUARD_HZ = 15000      # keep the channel's audio centre this far from the LO
EDGE_GUARD_HZ = 50000    # stay inside the IF filter's flat part
# --audio-receiver: ale-scan --source cat-audio's input (arecord, 48 kHz S16 mono), one 3 kHz channel.
AUDIO_RATE = 48000
AUDIO_BW_KHZ = 3
AUDIO_RECEIVER_LINE = "receiver audio"
TRW_S = 0.392  # one ALE word, MIL-STD-188-141B (Trw): the least a scanning dwell must hold


def parse_qrg(path):
    labels, channels = {}, []
    with open(path, encoding="latin-1") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r'SCANGROUP\s+(\d+)\s+LABEL\s+"(.*)"', line)
            if m:
                labels[int(m.group(1))] = m.group(2)
                continue
            p = line.split()
            if len(p) >= 7 and p[0] == "ADD" and p[1] == "CHANNEL":
                try:
                    rx, mask = int(p[2]), int(p[6])
                except ValueError:
                    continue
                groups = {g for g in range(1, 17) if mask >> (g - 1) & 1}
                channels.append({"hz": rx, "mode": p[3], "groups": groups})
    return labels, channels


HFLINK_COLUMNS = ["KHZ", "MODE", "TYPE", "CHAN", "LABEL", "USA", "EUR", "UK", "JA", "AUS",
                  "ITU1", "ITU2", "ITU3", "TIME"]


def auto_control(dial_hz, segments):
    """True when the whole USB passband (dial to dial + AUDIO_HZ) lies in one of segments, a
    service's automatic-control segments ([[lo, hi], ...] Hz, inclusive; its table's
    radio.auto_segments_hz). None or empty: no channel is automatic."""
    return any(lo <= dial_hz and dial_hz + AUDIO_HZ <= hi for lo, hi in segments or ())


def read_service_table(path):
    """(service, auto segments) from one service's table file, checked by the loader's rules
    (tools/services.py). Raises SystemExit naming the file and the reason, never a value."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import services
    stem = os.path.basename(path)[:-len(".json")] if path.endswith(".json") else ""
    try:
        with open(path, "rb") as f:
            table = services._parse(f.read(), stem, "qrg-plan")
    except OSError as e:
        raise SystemExit(f"--service-table {path}: {e.strerror}")
    except services.Refused as e:
        raise SystemExit(f"--service-table {path}: refused: {e}")
    return table["service"], table["radio"]["auto_segments_hz"]


def parse_hflink(path, net, column="USA", auto_segments=()):
    """HFLINK channel-matrix rows (a file of them in plans/, kept by hand) whose COLUMN cell is
    NET or NET+. Returns (header comment lines, [{"hz", "label", "plus", "auto"}...]); auto by
    auto_segments (auto_control). Any malformed row is an error: the file is small and kept by
    hand."""
    if column not in HFLINK_COLUMNS[5:13]:
        raise SystemExit(f"--column must be one of {' '.join(HFLINK_COLUMNS[5:13])}")
    col = HFLINK_COLUMNS.index(column)
    header, chans = [], []
    with open(path, encoding="ascii") as f:
        for n, raw in enumerate(f, 1):
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#"):
                if not chans:
                    header.append(line)
                continue
            p = line.split()
            if len(p) != len(HFLINK_COLUMNS) or p[2] != "ALE" or p[1] != "USB" \
                    or not re.fullmatch(r"\d{5}\.\d", p[0]) or not re.fullmatch(r"[0-9A-Z]{1,15}", p[4]):
                raise SystemExit(f"{path}:{n}: not an HFLINK ALE USB row of {len(HFLINK_COLUMNS)} columns")
            cell = p[col]
            if cell.rstrip("+") != net:
                continue
            hz = int(round(float(p[0]) * 1000))
            chans.append({"hz": hz, "label": p[4], "plus": cell.endswith("+"), "auto": auto_control(hz, auto_segments)})
    if not chans:
        raise SystemExit(f"{path}: no {net} channel in the {column} column")
    return header, chans


def pick_groups(labels, wanted):
    out = set()
    for w in wanted:
        if w.isdigit():
            out.add(int(w))
            continue
        hits = [g for g, l in labels.items() if l.strip().lower() == w.strip().lower()]
        if not hits:
            raise SystemExit(f"no scan group labelled {w!r}; try --list")
        out.update(hits)
    return out


def plan_windows(freqs, half_width):
    """Greedy interval cover. Each window: (center_hz, [dial_hz...])."""
    windows = []
    freqs = sorted(set(freqs))
    i = 0
    while i < len(freqs):
        lo = freqs[i]
        j = i
        while j + 1 < len(freqs) and freqs[j + 1] + AUDIO_HZ - lo <= 2 * half_width:
            j += 1
        members = freqs[i:j + 1]
        center = (members[0] + members[-1] + AUDIO_HZ) // 2
        # Nudge the LO off any channel's audio centre, staying inside the window.
        for step in [0] + [s * k for k in range(1, 40) for s in (1, -1)]:
            c = center + step * 5000
            if all(abs(f + AUDIO_HZ // 2 - c) > DC_GUARD_HZ for f in members) and \
               members[0] >= c - half_width and members[-1] + AUDIO_HZ <= c + half_width:
                center = c
                break
        else:
            # Could not clear DC with all members: drop the last one into the next window.
            if j > i:
                j -= 1
                continue
        windows.append((center, members))
        i = j + 1
    return windows


def audio_windows(freqs):
    """One window per channel, its centre the dial: an audio receiver tuned to the dial gives that channel alone."""
    return [(f, [f]) for f in sorted(set(freqs))]


def audio_dwell(chps):
    """Td = 1 / chps for a single-channel receiver (rate_dwell with one channel a window), refused (ValueError) when
    it cannot hold one whole word: Td under Trw."""
    td = rate_dwell(1, 1, chps)
    if td < TRW_S:
        raise ValueError(f"{chps:g} channels per second gives Td {td * 1000:.0f} ms, under one word (Trw "
                         f"{TRW_S * 1000:.0f} ms): a single-channel receiver cannot hold a whole word at that rate")
    return td


def audio_receiver_args(a):
    """--audio-receiver: the rate and bandwidth are the audio's; the RSP2's options and WWV do not apply."""
    if a.rate is not None or a.bw_khz is not None or a.wwv_khz:
        raise SystemExit("--audio-receiver takes no --rate, --bw-khz or --wwv-khz: the input is 48 kHz audio of one "
                         "channel, and the receiver cannot be tuned to WWV for clock sync")
    a.rate, a.bw_khz = AUDIO_RATE, AUDIO_BW_KHZ
    if a.scan_rate:
        try:
            a.dwell = audio_dwell(a.scan_rate)
        except ValueError as e:
            raise SystemExit(str(e))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("qrg", nargs="?")
    ap.add_argument("--hflink", help="HFLINK matrix rows (a public list) instead of a .qrg")
    ap.add_argument("--service-table", metavar="FILE",
                    help="with --hflink: the service's table (plans/services/S.json): its name and its "
                         "automatic-control segments")
    ap.add_argument("--net", default="HFN", help="with --hflink: the net to take (default HFN)")
    ap.add_argument("--column", default="USA", help="with --hflink: the matrix column (default USA)")
    ap.add_argument("--auto-only", action="store_true",
                    help="with --hflink: only the channels in the service's automatic-control segments")
    ap.add_argument("--list", action="store_true", help="list scan groups and stop")
    ap.add_argument("--group", action="append", default=[], help="scan group number or label (repeatable)")
    ap.add_argument("-o", "--out", help="plan file (default stdout); put it under local/")
    ap.add_argument("--rate", type=int, default=None, help="RSP2 sample rate, S/s (default 8000000)")
    ap.add_argument("--bw-khz", type=int, default=None, help="RSP2 IF bandwidth, kHz (default 7000)")
    ap.add_argument("--audio-receiver", action="store_true",
                    help="a receiver of one channel's audio (ale-scan --source cat-audio): one channel a window, "
                         "centre = dial, 48000 S/s, bw_khz 3")
    ap.add_argument("--dwell", type=float, default=2.0, help="seconds on each window")
    ap.add_argument("--scan-rate", type=float, default=None, metavar="CHPS",
                    help="the scan rate in channels per second (MIL-STD-188-141B A.4.2.1: 2 or 5), with --hflink or "
                         "--audio-receiver; writes a scan_rate line, and the dwell that gives one scan cycle "
                         "Ts = C / CHPS")
    ap.add_argument("--wwv-khz", default=None,
                    help="WWV for clock sync: \"auto\" (scan the bands for the strongest each block) or kHz")
    ap.add_argument("--wwv-every-min", type=float, default=60.0)
    ap.add_argument("--wwv-mins", type=float, default=25.0, help="minutes on WWV per block; wwv_live needs 10-25 min to confirm time")
    a = ap.parse_args()
    if bool(a.qrg) == bool(a.hflink):
        raise SystemExit("give a .qrg file or --hflink FILE, not both")
    if a.audio_receiver:
        audio_receiver_args(a)
    else:
        a.rate = 8000000 if a.rate is None else a.rate
        a.bw_khz = 7000 if a.bw_khz is None else a.bw_khz
    if a.hflink:
        return hflink_main(a)

    labels, channels = parse_qrg(a.qrg)
    if a.list:
        for g in sorted(set(labels) | {g for c in channels for g in c["groups"]}):
            members = [c for c in channels if g in c["groups"] and c["hz"] >= 1_600_000]
            if not members:
                continue
            lo = min(c["hz"] for c in members) / 1e6
            hi = max(c["hz"] for c in members) / 1e6
            print(f"group {g:2d}  {labels.get(g, ''):20s} {len(members):4d} channels  span {hi - lo:5.1f} MHz")
        return
    if not a.group:
        raise SystemExit("give --group (see --list)")

    groups = pick_groups(labels, a.group)
    chosen = [c for c in channels if c["groups"] & groups and c["hz"] >= 1_600_000]
    skipped = [c for c in channels if c["groups"] & groups and c["hz"] < 1_600_000]
    if not chosen:
        raise SystemExit("no channels in those groups")
    if a.audio_receiver:
        windows = audio_windows([c["hz"] for c in chosen])
    else:
        usable = min(a.bw_khz * 1000, a.rate) / 2 - EDGE_GUARD_HZ
        windows = plan_windows([c["hz"] for c in chosen], usable)

    out = open(a.out, "w") if a.out else sys.stdout
    names = ", ".join(f"{g} {labels.get(g, '')}".strip() for g in sorted(groups))
    print(f"# ale-scan plan: {a.qrg}, scan groups {names}", file=out)
    print(f"# {len(set(c['hz'] for c in chosen))} channels in {len(windows)} windows; "
          f"cycle {len(windows) * a.dwell:.1f} s", file=out)
    print(f"rate {a.rate}", file=out)
    print(f"bw_khz {a.bw_khz}", file=out)
    print(f"dwell {a.dwell}", file=out)
    if a.audio_receiver:
        if a.scan_rate:
            print(f"scan_rate {a.scan_rate:g}", file=out)
        print(AUDIO_RECEIVER_LINE, file=out)
    if a.wwv_khz:
        band = "auto" if str(a.wwv_khz) == "auto" else str(int(float(a.wwv_khz) * 1000))
        print(f"wwv {band} {a.wwv_every_min} {a.wwv_mins}", file=out)
    for center, members in windows:
        print("window " + str(center) + " " + " ".join(str(f) for f in members), file=out)
    if a.out:
        out.close()
    print(f"{len(set(c['hz'] for c in chosen))} channels, {len(windows)} windows, "
          f"cycle {len(windows) * a.dwell:.1f} s"
          + (f"; {len(skipped)} channels below 1.6 MHz left out" if skipped else ""), file=sys.stderr)


def rate_dwell(channels, windows, chps):
    """The window dwell, in seconds to the millisecond, that makes one scan cycle over `windows` windows
    holding `channels` channels last Ts = C / chps (MIL-STD-188-141B Table A-XV, Ts = C x Td with Td =
    1 / chps). A wideband receiver decodes every channel of a window for the whole of its dwell, so each
    channel is watched at least Td: C is never under the number of windows."""
    if not chps or chps <= 0 or windows <= 0:
        raise ValueError("a scan rate above 0 and at least one window")
    return round(channels / (chps * windows), 3)


def write_plan(out, rate, bw_khz, dwell, wwv, windows, head=(), tail=(), scan_rate=None, audio_receiver=False):
    for h in head:
        print(h, file=out)
    print(f"rate {rate}", file=out)
    print(f"bw_khz {bw_khz}", file=out)
    print(f"dwell {dwell}", file=out)
    if scan_rate:
        print(f"scan_rate {scan_rate:g}", file=out)
    if audio_receiver:
        print(AUDIO_RECEIVER_LINE, file=out)
    if wwv:
        print(wwv, file=out)
    for center, members in windows:
        print("window " + str(center) + " " + " ".join(str(f) for f in members), file=out)
    for t in tail:
        print(t, file=out)


def wwv_line(a):
    if not a.wwv_khz:
        return None
    band = "auto" if str(a.wwv_khz) == "auto" else str(int(float(a.wwv_khz) * 1000))
    return f"wwv {band} {a.wwv_every_min} {a.wwv_mins}"


def hflink_main(a):
    if not a.service_table:
        raise SystemExit("--hflink needs --service-table FILE: the service whose plan this is")
    svc, segments = read_service_table(a.service_table)
    header, chans = parse_hflink(a.hflink, a.net, a.column, segments)
    if a.auto_only:
        chans = [c for c in chans if c["auto"]]
        if not chans:
            raise SystemExit("no channel left by --auto-only")
    if a.audio_receiver:
        windows = audio_windows([c["hz"] for c in chans])
    else:
        usable = min(a.bw_khz * 1000, a.rate) / 2 - EDGE_GUARD_HZ
        windows = plan_windows([c["hz"] for c in chans], usable)
        if a.scan_rate:
            a.dwell = rate_dwell(len(chans), len(windows), a.scan_rate)
    src = a.hflink.replace("\\", "/")
    head = [f"# ale-scan plan: {a.net}, {a.column} column{' (automatic-control channels only)' if a.auto_only else ''},"
            f" made by tools/qrg_plan.py --hflink {src}",
            f"# Public channels of service {svc}, receive only (docs/services.md). From the source file:"]
    head += ["#   " + h.lstrip("# ").rstrip() for h in header[:3]]
    head += [f"# {len(chans)} channels in {len(windows)} windows; cycle {len(windows) * a.dwell:.1f} s"
             + (f" ({a.scan_rate:g} channels per second)" if a.scan_rate else ""),
             f"service {svc}"]
    tail = [f"chan {c['hz']} {c['label']} {svc}" + (" plus" if c["plus"] else "") + (" auto" if c["auto"] else "")
            for c in chans]
    out = open(a.out, "w") if a.out else sys.stdout
    write_plan(out, a.rate, a.bw_khz, a.dwell, wwv_line(a), windows, head, tail, scan_rate=a.scan_rate,
               audio_receiver=a.audio_receiver)
    if a.out:
        out.close()
    print(f"{len(chans)} channels, {len(windows)} windows, cycle {len(windows) * a.dwell:.1f} s", file=sys.stderr)


if __name__ == "__main__":
    main()
