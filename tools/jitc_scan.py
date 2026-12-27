#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Engineering choice e19: the JITC ALE scan test on a station (docs/test-procedure.md, "e19").

Two phases. scripts/test-menu.sh runs both; neither is run by hand. The call phase is tools/jitc_call.py.

The rate phase (this module's rate_test, run by tools/eng_direct.py e19 inside the engineering take-over, receive
only, never a key): build/ale-scan on the station's SDR input, on a plan made at run time of ten channels, one channel in each
tuning window, at 2 and then at 5 channels per second. Each visit is read from ale-scan's own line and stamped on
the wall clock as it arrives.

The call phase (tools/jitc_call.py, from saga, only with --with-call har): both stations in normal operation. Har
places the station controller's normal ALE call from its kiosk (tools/ale_leg.py's walk); the called station's
scanner must hold the channel, and scan again after the link ends by the end key and after Twa.

Each line is PASS, FAIL or NOT MEASURED. A number the standard gives no tolerance for is a REPORT line: it has no
verdict. No line carries a frequency or a station call.

The limits (MIL-STD-188-141B Appendix A):
  Td, the minimum dwell: 500 ms at 2 channels per second, 200 ms at 5 (Table A-XV).
  Scan rates of 2 and 5 channels per second, with no tolerance (A.4.2.1; JITC 141B conformance procedure, table
  C-28.1 steps 17 and 18, measures the time and gives no tolerance either).
  A scanner stops scanning on a call to it (A.5.5.3.2); a link ends by its TWAS (A.5.5.3.5.1) or after Twa, 30 s
  with no traffic (A.5.5.3.5.2, Table A-XV), and the station returns to the available state (A.5.5.3.5).
"""
import os
import re
import select
import signal
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

CHANNELS = 10
RATES = (2, 5)                          # channels per second (A.4.2.1)
TD_MIN_S = {2: 0.500, 5: 0.200}         # Table A-XV
TDRW_S = 0.784                          # Table A-XV: the probable maximum dwell for Ts computations
TWA_S = 30.0                            # Table A-XV
CYCLES = 100                            # whole scans at each rate; the first is start-up and is not counted
PRINT_S = 0.005                         # ale-scan prints a visit to 0.01 s
START_S = 60.0                          # ale-scan's start to its first visit
STALL_S = 30.0                          # no visit for this long: the receiver has stopped
PASS, FAIL, NM = "PASS", "FAIL", "NOT MEASURED"
EXIT = {PASS: 0, FAIL: 1, NM: 2}
# ale-scan's visit line (src/ale_scan.cpp, -v). The frequency in it is matched and dropped.
VISIT_RE = re.compile(r"^ale-scan: window (\d+) \([0-9.]+ MHz\) ([0-9.]+) s( \((?:held|operator hold)\))?, ")
LOST_RE = re.compile(r"^ale-scan: visit \d+: [0-9.]+ s of audio lost")
FREQ_RE = re.compile(r"\b\d+(?:\.\d+)?\s*[kKmM]?Hz\b|\b\d{6,8}\b")


def scrub(text):
    return FREQ_RE.sub("<freq>", str(text))


def verdict(out, v, what, why=""):
    out(scrub(f"{v}: {what}" + (f": {why}" if why else "")))
    return v


def overall(verdicts):
    if FAIL in verdicts:
        return FAIL
    return NM if NM in verdicts or not verdicts else PASS


# ---- the ten-channel plan -----------------------------------------------------------------------

def plan_values(path):
    """{"rate", "bw_khz", "chans": [(dial_hz, service)]} of a scan plan, chans in plan order."""
    out = {"rate": 8e6, "bw_khz": 7000.0, "chans": []}
    with open(path, encoding="utf-8") as f:
        for line in f:
            t = line.split()
            if len(t) >= 2 and t[0] in ("rate", "bw_khz"):
                out[t[0]] = float(t[1])
            elif len(t) >= 4 and t[0] == "chan":
                out["chans"].append((int(round(float(t[1]))), t[3]))
    return out


def test_channels(current, installed, n=CHANNELS):
    """n (dial_hz, service) pairs: the current scan set's first, then the other installed receive tables' ({dial:
    {service}}), in dial order. Fewer than n when the station has fewer."""
    seen, out = set(), []
    for hz, svc in list(current) + [(hz, sorted(installed[hz])[0]) for hz in sorted(installed)]:
        if hz not in seen:
            seen.add(hz)
            out.append((hz, svc))
    return out[:n]


def plan_text(channels, chps, rate=8e6, bw_khz=7000.0):
    """The plan: one channel in each window, so each visit is one channel and every visit retunes."""
    import qrg_plan
    half = min(bw_khz * 1000, rate) / 2 - qrg_plan.EDGE_GUARD_HZ
    services = sorted({s for _, s in channels})
    lines = ["# e19 JITC scan test list, made at run time. May hold restricted frequencies: local/ only.",
             "services " + " ".join(services), f"rate {rate:.0f}", f"bw_khz {bw_khz:g}",
             f"dwell {1.0 / chps:g}", f"scan_rate {chps:g}"]
    lines += [f"chan {hz} - {svc}" for hz, svc in channels]
    for hz, _ in channels:
        centre, members = qrg_plan.plan_windows([hz], half)[0]
        lines.append(f"window {centre} {members[0]}")
    return "\n".join(lines) + "\n"


def installed_channels(station_dir=REPO):
    """{dial Hz: {service}} of every worked service's receive plans on this station."""
    import scan_set
    import services
    tables = services.load_all(None, owner_uid=0, caller="e19", quiet=True)
    return scan_set.dial_services(tables, station_dir)


# ---- the rate phase -----------------------------------------------------------------------------

class Scan:
    """build/ale-scan as this process's child, its stderr read a line at a time and stamped on arrival."""

    def __init__(self, argv, cwd=REPO, popen=subprocess.Popen, clock=time.monotonic):
        self.argv, self.cwd, self.popen, self.clock = argv, cwd, popen, clock
        self.proc, self.buf, self.ready = None, b"", []

    def start(self):
        self.proc = self.popen(self.argv, cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)

    def line(self, timeout):
        """(stamp, line), or ("wait", None) after timeout with none, or ("end", exit code)."""
        end = self.clock() + timeout
        while not self.ready:
            left = max(0.0, end - self.clock())
            if not select.select([self.proc.stderr], [], [], left)[0]:
                return "wait", None
            got = os.read(self.proc.stderr.fileno(), 65536)
            at = self.clock()
            if not got:
                return "end", self.proc.wait(timeout=10)
            self.buf += got
            *lines, self.buf = self.buf.split(b"\n")
            self.ready = [(at, ln.decode("utf-8", "replace")) for ln in lines]
        return self.ready.pop(0)

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.proc = None


def read_visits(scan, want, got, beat, clock=time.monotonic):
    """Append ale-scan's visits to got["visits"] as (stamp, window, seconds, held) until there are `want`; why it
    ended early, or None."""
    last = clock()
    limit = START_S
    while len(got["visits"]) < want:
        beat()
        at, line = scan.line(2.0)
        if at == "end":
            # ale-scan prints the visit its end cut short: that one is no measure of a dwell.
            del got["visits"][-1:]
            return f"the scanner ended (exit {line})"
        if at == "wait":
            if clock() - last > limit:
                return f"no visit for {limit:g} s: the receiver has stopped"
            continue
        m = VISIT_RE.match(line)
        if m:
            got["visits"].append((at, int(m.group(1)), float(m.group(2)), bool(m.group(3))))
            last, limit = clock(), STALL_S
        elif LOST_RE.match(line):
            got["lost"] += 1
    return None


def _mm(values):
    return f"least {min(values):.3f}, median {statistics.median(values):.3f}, most {max(values):.3f} s"


def judge_rate(chps, visits, lost, cycles, why, out, n=CHANNELS):
    """The lines for one rate; its verdicts. why: what ended the reading early, or None."""
    want = cycles * n
    head = f"{chps} channels/s"
    wrong = [i for i, v in enumerate(visits) if v[1] != i % n + 1]
    complete = not why and len(visits) >= want
    short = why or f"{len(visits)} of {want} visits"
    res = []
    what = f"{head}: {n} channels, each visited in plan order, {cycles} scans"
    if wrong:
        i = wrong[0]
        res.append(verdict(out, FAIL, what, f"visit {i + 1} was channel {visits[i][1]}, not channel {i % n + 1}"))
    elif not complete:
        res.append(verdict(out, NM, what, short))
    else:
        res.append(verdict(out, PASS, what, f"{len(visits)} visits"))
    td = TD_MIN_S[chps]
    under = [v[2] for v in visits if v[2] < td - PRINT_S]
    what = f"{head}: each dwell at least Td {td * 1000:.0f} ms (MIL-STD-188-141B Table A-XV)"
    if under:
        res.append(verdict(out, FAIL, what, f"{len(under)} of {len(visits)} visits under it, least {min(under):.2f} s"))
    elif not complete:
        res.append(verdict(out, NM, what, short))
    else:
        res.append(verdict(out, PASS, what, f"scanner's own report: {_mm([v[2] for v in visits])}"))
    # The first scan holds the receiver's start; a scan is timed from the end of the visit before it.
    scans = [(visits[k * n + n - 1][0] - visits[k * n - 1][0], sum(v[2] for v in visits[k * n:k * n + n]))
             for k in range(1, len(visits) // n)]
    what = f"{head}: the scan rate and the time of one scan"
    if not complete or not scans:
        res.append(verdict(out, NM, what, short))
        return res
    wall = [s[0] for s in scans]
    rate = n * len(wall) / sum(wall)
    periods = [b[0] - a[0] for a, b in zip(visits[n - 1:], visits[n:])]
    out(f"REPORT: {what}: {rate:.3f} channels/s over {len(wall)} scans (nominal {chps}); one scan on the wall clock "
        f"{_mm(wall)} (nominal Ts = C x Td = {n / chps:g} s); the sum of the scanner's own dwells in a scan "
        f"{_mm([s[1] for s in scans])}. A.4.2.1 and JITC table C-28.1 give no tolerance: no verdict.")
    out(f"REPORT: {head}: one visit on the wall clock, retune included: {_mm(periods)}; {sum(p > TDRW_S for p in periods)}"
        f" of {len(periods)} over Tdrw {TDRW_S * 1000:.0f} ms; {sum(v[3] for v in visits)} visits held past the dwell; "
        f"{lost} visits lost audio")
    return res


def rate_test(scratch, current_plan, installed, antenna, beat, out, exe=None, cycles=CYCLES, scan_cls=Scan,
              clock=time.monotonic):
    """Both rates on the ten-channel list. (verdict, record, files to remove). Never raises for an interrupt: what
    was not measured is NOT MEASURED, and the scanner is stopped in every path."""
    exe = exe or os.path.join(REPO, "build", "ale-scan")
    values = plan_values(current_plan)
    channels = test_channels(values["chans"], installed)
    verdicts, record, trash = [], {"channels": len(channels), "cycles": cycles, "rates": {}}, []
    not_there = None
    if len(channels) < CHANNELS:
        not_there = f"the installed receive tables hold {len(channels)} channels, not {CHANNELS}"
    elif not os.access(exe, os.X_OK):
        not_there = "ale-scan is not built in this checkout (build/ale-scan)"
    interrupted = False
    for chps in RATES:
        got = {"visits": [], "lost": 0}
        why = not_there or ("interrupted" if interrupted else None)
        if not why:
            plan = os.path.join(scratch, f"jitc-{chps}.plan")
            trash.append(plan)
            fd = os.open(plan, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(plan_text(channels, chps, values["rate"], values["bw_khz"]))
            services = sorted({s for _, s in channels})
            argv = [exe, "--plan", plan, "--services", ",".join(services), "--default-service", services[0],
                    "--no-wwv", "--wwv-dir", os.path.join(scratch, "wwv"), "--cycles", str(cycles), "-v"]
            if antenna:
                argv += ["--antenna", antenna]
            scan = scan_cls(argv)
            out(f"e19: {chps} channels/s: {cycles} scans of {CHANNELS} channels, about "
                f"{cycles * CHANNELS / chps / 60:.0f} min at the nominal rate")
            try:
                scan.start()
                why = read_visits(scan, cycles * CHANNELS, got, beat, clock)
            except KeyboardInterrupt:
                why, interrupted = "interrupted", True
            except OSError as e:
                why = f"the scanner could not be run ({e.strerror})"
            finally:
                scan.stop()
        verdicts += judge_rate(chps, got["visits"], got["lost"], cycles, why, out)
        record["rates"][str(chps)] = {"visits": len(got["visits"]), "why": why,
                                      "dwell_s": [v[2] for v in got["visits"]],
                                      "stamp_s": [round(v[0] - got["visits"][0][0], 4) for v in got["visits"]]}
    return overall(verdicts), record, trash
