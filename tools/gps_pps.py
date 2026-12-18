#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Measure this host's clock against GPS UTC through the UNO R4 PPS timer.

The Arduino (firmware/gps_pps_r4) timestamps each GPS PPS edge, and the
start of each one-second NMEA burst, on its own microsecond counter, and
answers time-transfer requests. This tool:

  1. sends `T <id>` about 20 times a second and reads `R <id> <rx_us> <tx_us>`;
  2. keeps the exchanges with the smallest round trip (USB polling makes most
     of them late by up to a millisecond or so);
  3. fits device counter -> host clock over a few seconds around each mark;
  4. maps each PPS edge (`P` line) to the host clock: host_minus_utc;
  5. maps each NMEA burst start (`N` line) the same way: host_minus_nmea.

It writes, under --out-dir (default local/gps in this repo):
  status.json    replaced atomically once a second
  offsets.jsonl  one line a minute, appended

It never changes the system clock. Standard library only.

  python3 -I tools/gps_pps.py [--port /dev/ttyACM0] [--out-dir DIR]
                              [--rate 20] [--duration S]
                              [--nmea-latency-ms MS [--nmea-latency-unc-ms MS]]

status.json fields:
  host_minus_utc_ms   host clock minus UTC. From PPS (source "pps"): median
                      over the PPS edges of the last 10 s. Without PPS, only
                      when --nmea-latency-ms is set (source "nmea"):
                      nmea.mean_10s_ms minus that latency. Otherwise null.
  source              "pps", "nmea" or null
  uncertainty_ms      pps: scatter of the edges about the median.
                      nmea: 3 x the 10-minute mark jitter + asym_bound_ms +
                      --nmea-latency-unc-ms. Never small: the latency is
                      a setting, not a measurement.
  asym_bound_ms       half the smallest round trip: the worst case if the
                      USB delay were all on one side.
  utc                 corrected UTC now, when host_minus_utc_ms is known
  fix, sats           from the GPS (RMC status A, GGA satellite count)
  pps_age_s           seconds since the last good PPS edge
  device_ppm          the Arduino clock rate error, against GPS when PPS
                      periods are known (device_ppm_ref "gps"), else the host
  nmea.host_minus_nmea_ms   host clock at the burst start minus the second
                      the burst names. Nothing subtracted: it is
                      (host - UTC) + (the receiver's NMEA latency).
  nmea.jitter_1min, nmea.jitter_10min   residual scatter of that value about
                      a fitted line (std, peak to peak, slope): how steady
                      the NMEA mark is as a relative clock.
  nmea.latency_measured   when PPS and NMEA both arrive: burst start minus
                      PPS edge, for the same second, on the same host clock.
"""
import argparse
import collections
import glob
import json
import os
import select
import statistics
import sys
import termios
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PORT_GLOB = "/dev/serial/by-id/usb-Arduino_UNO_R4_Minima_*-if00"

FIT_WINDOW_S = 2.0       # device seconds each side of an edge
BIN_S = 0.25             # one best exchange per bin
EVAL_DELAY_S = 1.0       # wait this long after a P line so the fit brackets it
KEEP_S = 8.0             # exchange history kept
MEDIAN_S = 10.0          # host_minus_utc_ms is the median over this many s
BEST_K = 5               # lowest-delay exchanges used for the offset


def now_ns():
    return time.clock_gettime_ns(time.CLOCK_REALTIME)


def iso(ns):
    s, frac = divmod(int(ns), 1_000_000_000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(s)) + ".%06dZ" % (frac // 1000)


class Exchanges:
    """Time-transfer samples and the device -> host clock fit."""

    def __init__(self):
        self.s = collections.deque()  # (dev_mid_us, host_mid_ns, delay_ns)

    def add(self, t1_ns, rx_us, tx_us, t4_ns):
        if tx_us < rx_us or t4_ns < t1_ns:
            return
        delay = (t4_ns - t1_ns) - (tx_us - rx_us) * 1000
        if delay < 0:
            return
        self.s.append(((rx_us + tx_us) / 2.0, (t1_ns + t4_ns) // 2, delay))
        while self.s and self.s[-1][0] - self.s[0][0] > KEEP_S * 1e6:
            self.s.popleft()

    def count(self):
        return len(self.s)

    def slope_fit(self, dev_us, half_window_s):
        """Line through the best exchange in each bin near dev_us.

        Returns (slope, intercept_host_ns, rms_ns) or None. slope is host
        seconds per device second, the intercept is at dev_us.
        """
        lo = dev_us - half_window_s * 1e6
        hi = dev_us + half_window_s * 1e6
        bins = {}
        for d, h, dl in self.s:
            if lo <= d <= hi:
                k = int((d - lo) // (BIN_S * 1e6))
                if k not in bins or dl < bins[k][2]:
                    bins[k] = (d, h, dl)
        pts = list(bins.values())
        if len(pts) < 3:
            return None
        # Keep the better half of the bins by round trip.
        pts.sort(key=lambda p: p[2])
        pts = pts[: max(3, (len(pts) + 1) // 2)]
        href = pts[0][1]
        xs = [(p[0] - dev_us) / 1e6 for p in pts]   # device s from dev_us
        ys = [(p[1] - href) / 1e9 for p in pts]     # host s from href
        n = len(xs)
        mx = sum(xs) / n
        my = sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx <= 0:
            return None
        b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        a = my - b * mx
        res = [y - (a + b * x) for x, y in zip(xs, ys)]
        rms = (sum(r * r for r in res) / max(1, n - 2)) ** 0.5
        return b, href + int(round(a * 1e9)), rms * 1e9

    def fit(self, dev_us, half_window_s=FIT_WINDOW_S):
        """Host time (ns) at device time dev_us.

        The rate comes from a line through the best exchanges over the whole
        history. The offset at dev_us comes from the BEST_K exchanges with the
        smallest round trip within half_window_s, each carried to dev_us along
        that rate: the median of those is the answer. A small round trip
        leaves little room for the out and back delays to differ.

        Returns dict(host_ns, slope, rms_ns, min_delay_ns, n) or None.
        """
        sf = self.slope_fit(dev_us, KEEP_S)
        if sf is None:
            return None
        b, _, _ = sf
        near = [p for p in self.s if abs(p[0] - dev_us) <= half_window_s * 1e6]
        if len(near) < BEST_K:
            return None
        near.sort(key=lambda p: p[2])
        best = near[:BEST_K]
        est = sorted(h - (d - dev_us) * 1000.0 * b for d, h, _ in best)
        mid = est[len(est) // 2]
        spread = (est[-1] - est[0]) / 2.0
        return {
            "host_ns": int(round(mid)),
            "slope": b,
            "rms_ns": spread,
            "min_delay_ns": best[0][2],
            "n": len(best),
        }


class Port:
    """Raw serial port with termios; no pyserial needed."""

    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            a = termios.tcgetattr(self.fd)
            a[0] = 0                                  # iflag
            a[1] = 0                                  # oflag
            a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL | termios.HUPCL
            a[3] = 0                                  # lflag
            a[4] = a[5] = termios.B115200
            a[6][termios.VMIN] = 0
            a[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, a)
        except termios.error:
            pass  # not a tty (tests may use a pipe); carry on
        self.buf = b""

    def write(self, data):
        try:
            return os.write(self.fd, data)
        except BlockingIOError:
            return 0

    def read_lines(self):
        """Read what is there; return complete lines (bytes)."""
        try:
            chunk = os.read(self.fd, 4096)
        except BlockingIOError:
            return []
        if not chunk:
            raise OSError("port closed")
        self.buf += chunk
        if len(self.buf) > 8192:          # junk with no newline: drop it
            self.buf = self.buf[-1024:]
        *lines, self.buf = self.buf.split(b"\n")
        return lines

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def parse_ints(parts, n):
    if len(parts) != n:
        return None
    try:
        return [int(p) for p in parts]
    except ValueError:
        return None


def line_stats(points, window_s):
    """Linear fit of (second, value_ms) over the last window_s seconds.

    Returns dict(n, mean_ms, std_ms, pp_ms, slope_ms_per_min) or None.
    std and pp are of the residuals about the fitted line: the jitter of the
    mark once the slow drift of the host clock is taken out.
    """
    if not points:
        return None
    newest = points[-1][0]
    pts = [(s, v) for s, v in points if newest - s < window_s]
    n = len(pts)
    if n < 5:
        return None
    x0 = pts[0][0]
    xs = [s - x0 for s, _ in pts]
    ys = [v for _, v in pts]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx > 0 else 0.0
    res = [y - (my + b * (x - mx)) for x, y in zip(xs, ys)]
    std = (sum(r * r for r in res) / max(1, n - 2)) ** 0.5
    return {
        "n": n,
        "mean_ms": round(my, 4),
        "std_ms": round(std, 4),
        "pp_ms": round(max(res) - min(res), 4),
        "slope_ms_per_min": round(b * 60, 4),
    }


def median(vals):
    v = sorted(vals)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


CHAR_US = 1042           # one 10-bit character at 9600 baud
NMEA_KEEP_S = 660        # history for the 10-minute statistics
FRESH_S = 5.0            # a PPS or NMEA value older than this is not used


class Tracker:
    def __init__(self, out_dir, port_name, nmea_latency_ms=None,
                 nmea_latency_unc_ms=10.0):
        self.out_dir = out_dir
        self.port_name = port_name
        self.nmea_latency_ms = nmea_latency_ms
        self.nmea_latency_unc_ms = nmea_latency_unc_ms
        self.ex = Exchanges()
        self.pending = []            # (host_ns_received, "P"|"N", fields)
        self.offset = None           # last good PPS edge
        self.minute = []             # PPS offsets (ms) this minute
        self.minute_nmea = []        # host_minus_nmea (ms) this minute
        self.minute_lat = []         # measured NMEA latency (ms) this minute
        self.minute_start = None
        self.periods = collections.deque(maxlen=10)
        self.recent = collections.deque()   # (edge_host_ns, offset_ns, rms_ns)
        self.pps_host = {}           # gps_unix -> host ns of the edge
        self.nmea_host = {}          # gps_unix -> host ns of the burst mark
        self.nmea = collections.deque()     # (gps_unix, host_minus_nmea_ms)
        self.nmea_last = None        # dict for the last burst mark
        self.latency = collections.deque()  # (gps_unix, nmea - pps in ms)
        self.burst_shape = None
        self.fix = False
        self.sats = None
        self.version = None
        self.last_status_line = None
        self.connected = False
        self.junk_lines = 0

    # -- input lines --
    def on_line(self, raw, t4_ns, sent):
        try:
            line = raw.decode("ascii").strip()
        except UnicodeDecodeError:
            self.junk_lines += 1
            return
        if not line:
            return
        parts = line.split()
        tag = parts[0]
        if tag == "R":
            v = parse_ints(parts[1:], 3)
            if v is None:
                self.junk_lines += 1
                return
            t1 = sent.pop(v[0], None)
            if t1 is not None:
                self.ex.add(t1, v[1], v[2], t4_ns)
        elif tag == "P":
            v = parse_ints(parts[1:], 5)
            if v is None:
                self.junk_lines += 1
                return
            self.pending.append((t4_ns, "P", v))
            gps_unix, edge_us, fix, sats, period = v
            self.fix = bool(fix)
            self.sats = sats if sats >= 0 else None
            if fix and 900_000 < period < 1_100_000:
                self.periods.append(period)
            elif not fix:
                self.periods.clear()
        elif tag == "N":
            v = parse_ints(parts[1:], 5)
            if v is None:
                self.junk_lines += 1
                return
            self.pending.append((t4_ns, "N", v))
        elif tag == "S":
            # Firmware 1 sends 8 fields, 2 adds the D2 pin check, 3 the loop gap.
            n = len(parts) - 1
            v = parse_ints(parts[1:], n) if n in (8, 10, 11) else None
            if v is None:
                self.junk_lines += 1
                return
            self.last_status_line = v
            self.fix = bool(v[1])
            self.sats = v[2] if v[2] >= 0 else None
        elif tag == "O":
            v = parse_ints(parts[1:3], 2)
            if v is None:
                self.junk_lines += 1
                return
            self.burst_shape = {"bytes": v[0], "dur_ms": round(v[1] / 1000, 1),
                                "order": parts[3:]}
        elif tag == "I":
            self.version = " ".join(parts[1:])
        else:
            self.junk_lines += 1

    # -- evaluation, once a second --
    def evaluate(self, now):
        keep = []
        for t_rx, kind, v in self.pending:
            if now - t_rx < EVAL_DELAY_S * 1e9:
                keep.append((t_rx, kind, v))
                continue
            if kind == "P":
                self.eval_pps(v)
            else:
                self.eval_nmea(v)
        self.pending = keep
        # Measured NMEA latency: the same second seen both ways, on the same
        # host clock, so the host's own offset cancels.
        for sec in [s for s in self.nmea_host if s in self.pps_host]:
            lat = (self.nmea_host.pop(sec) - self.pps_host[sec]) / 1e6
            self.latency.append((sec, lat))
            self.minute_lat.append(lat)
        oldest = now // 1_000_000_000 - NMEA_KEEP_S
        for d in (self.pps_host, self.nmea_host):
            for s in [s for s in d if s < oldest]:
                del d[s]
        for q in (self.nmea, self.latency):
            while q and q[0][0] < oldest:
                q.popleft()

    def eval_pps(self, v):
        gps_unix, edge_us, fix, sats, period = v
        if not fix or gps_unix <= 0:
            return
        f = self.ex.fit(edge_us)
        if f is None:
            return
        off_ns = f["host_ns"] - gps_unix * 1_000_000_000
        self.offset = {
            "host_minus_utc_ns": off_ns,
            "edge_host_ns": f["host_ns"],
            "gps_unix": gps_unix,
            "rms_ns": f["rms_ns"],
            "min_delay_ns": f["min_delay_ns"],
            "n": f["n"],
            "slope": f["slope"],
        }
        self.pps_host[gps_unix] = f["host_ns"]
        self.minute.append(off_ns / 1e6)
        self.recent.append((f["host_ns"], off_ns, f["rms_ns"]))
        while self.recent and f["host_ns"] - self.recent[0][0] > MEDIAN_S * 1e9:
            self.recent.popleft()

    def eval_nmea(self, v):
        gps_unix, start_us, byte_us, fix, sats = v
        if not fix or gps_unix <= 0:
            return
        if start_us > 0:
            mark_us, mark = start_us, "start_bit"
        elif byte_us > 0:
            mark_us, mark = byte_us - CHAR_US, "first_byte"
        else:
            return
        f = self.ex.fit(mark_us)
        if f is None:
            return
        hmn = (f["host_ns"] - gps_unix * 1_000_000_000) / 1e6
        self.nmea_host[gps_unix] = f["host_ns"]
        self.nmea.append((gps_unix, hmn))
        self.minute_nmea.append(hmn)
        self.nmea_last = {
            "gps_unix": gps_unix,
            "host_ns": f["host_ns"],
            "host_minus_nmea_ms": hmn,
            "mark": mark,
            "byte_minus_start_us": (byte_us - start_us) if start_us and byte_us else None,
            "min_delay_ns": f["min_delay_ns"],
        }

    def device_ppm(self, now):
        if self.fix and self.periods:
            return statistics.mean(self.periods) - 1e6, "gps"
        if self.ex.count() >= 10:
            last = self.ex.s[-1][0]
            f = self.ex.fit(last, half_window_s=KEEP_S / 2)
            if f and f["slope"] > 0:
                return (1.0 / f["slope"] - 1.0) * 1e6, "host"
        return None, None

    # -- outputs --
    def nmea_block(self, now):
        nl = self.nmea_last
        lat = [v for _, v in self.latency]
        blk = {
            "host_minus_nmea_ms": None,
            "mean_10s_ms": None,
            "age_s": None,
            "mark": None,
            "byte_minus_start_us": None,
            "jitter_1min": line_stats(list(self.nmea), 60),
            "jitter_10min": line_stats(list(self.nmea), 600),
            "latency_ms_assumed": self.nmea_latency_ms,
            "latency_measured": None,
            "burst": self.burst_shape,
        }
        if nl:
            recent = [v for s, v in self.nmea if nl["gps_unix"] - s < MEDIAN_S]
            blk.update({
                "host_minus_nmea_ms": round(nl["host_minus_nmea_ms"], 4),
                "mean_10s_ms": round(statistics.mean(recent), 4) if recent else None,
                "age_s": round((now - nl["host_ns"]) / 1e9, 3),
                "mark": nl["mark"],
                "byte_minus_start_us": nl["byte_minus_start_us"],
            })
        if len(lat) >= 5:
            blk["latency_measured"] = {
                "n": len(lat),
                "mean_ms": round(statistics.mean(lat), 4),
                "std_ms": round(statistics.pstdev(lat), 4),
                "min_ms": round(min(lat), 4),
                "max_ms": round(max(lat), 4),
                "over_s": round(self.latency[-1][0] - self.latency[0][0] + 1),
            }
        return blk

    def status(self, now):
        o = self.offset
        ppm, ref = self.device_ppm(now)
        st = {
            "utc": None,
            "host_minus_utc_ms": None,
            "uncertainty_ms": None,
            "asym_bound_ms": None,
            "source": None,
            "fix": self.fix,
            "sats": self.sats,
            "pps_age_s": None,
            "device_ppm": None if ppm is None else round(ppm, 2),
            "device_ppm_ref": ref,
            "host_ns": now,
            "host": iso(now),
            "nmea": self.nmea_block(now),
            "device": {
                "port": self.port_name,
                "connected": self.connected,
                "version": self.version,
                "exchanges": self.ex.count(),
                "junk_lines": self.junk_lines,
            },
        }
        if self.last_status_line:
            v = self.last_status_line
            st["device"].update({"nmea_age_ms": v[3], "pps_count": v[4],
                                 "pps_glitches": v[5], "nmea_bad": v[6],
                                 "lines_dropped": v[7]})
            if len(v) >= 10:
                st["device"].update({"d2_rises_last_s": v[8], "d2_high_pct": v[9]})
            if len(v) >= 11:
                st["device"]["loop_max_us"] = v[10]
        if o:
            st["pps_age_s"] = round((now - o["edge_host_ns"]) / 1e9, 3)
        nb = st["nmea"]
        if o and st["pps_age_s"] < FRESH_S:
            offs = [r[1] for r in self.recent] or [o["host_minus_utc_ns"]]
            med = median(offs)
            # Scatter of the per-edge values about their median, or the last
            # edge's own spread when there is only one.
            if len(offs) >= 3:
                mad = median([abs(x - med) for x in offs])
                unc = 1.4826 * mad / (len(offs) ** 0.5) + 0.001e6
            else:
                unc = o["rms_ns"] + 0.001e6
            st.update({
                "source": "pps",
                "host_minus_utc_ms": round(med / 1e6, 4),
                "last_edge_ms": round(o["host_minus_utc_ns"] / 1e6, 4),
                "edges_used": len(offs),
                "uncertainty_ms": round(unc / 1e6, 4),
                "asym_bound_ms": round(o["min_delay_ns"] / 2e6, 4),
                "utc": iso(now - med),
                "fit_points": o["n"],
            })
        elif (self.nmea_latency_ms is not None and nb["mean_10s_ms"] is not None
              and nb["age_s"] < FRESH_S):
            # NMEA stand-in: only with a latency set, and with an honest
            # uncertainty: the mark's jitter, the USB bound, and the error of
            # the assumed latency itself (a setting, not a measurement).
            j = nb["jitter_10min"] or nb["jitter_1min"]
            jit = 3 * j["std_ms"] if j else None
            off = nb["mean_10s_ms"] - self.nmea_latency_ms
            asym = self.nmea_last["min_delay_ns"] / 2e6
            st.update({
                "source": "nmea",
                "host_minus_utc_ms": round(off, 4),
                "uncertainty_ms": None if jit is None else
                round(jit + asym + self.nmea_latency_unc_ms, 4),
                "asym_bound_ms": round(asym, 4),
                "utc": iso(now - int(off * 1e6)),
            })
        return st

    def write_status(self, now):
        os.makedirs(self.out_dir, exist_ok=True)
        st = self.status(now)
        path = os.path.join(self.out_dir, "status.json")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1)
            f.write("\n")
        os.replace(tmp, path)
        return st

    def maybe_minute(self, now, st):
        m = now // 60_000_000_000
        if self.minute_start is None:
            self.minute_start = m
            return
        if m == self.minute_start:
            return
        vals, nv, lv = self.minute, self.minute_nmea, self.minute_lat
        nb = st["nmea"]
        rec = {
            "host": iso(now),
            "n": len(vals),
            "host_minus_utc_ms": round(statistics.median(vals), 4) if vals else None,
            "min_ms": round(min(vals), 4) if vals else None,
            "max_ms": round(max(vals), 4) if vals else None,
            "source": st["source"],
            "uncertainty_ms": st["uncertainty_ms"],
            "asym_bound_ms": st["asym_bound_ms"],
            "fix": st["fix"],
            "sats": st["sats"],
            "device_ppm": st["device_ppm"],
            "nmea_n": len(nv),
            "host_minus_nmea_ms": round(statistics.median(nv), 4) if nv else None,
            "nmea_jitter_1min": nb["jitter_1min"],
            "nmea_latency_n": len(lv),
            "nmea_latency_mean_ms": round(statistics.mean(lv), 4) if lv else None,
            "nmea_latency_std_ms": round(statistics.pstdev(lv), 4) if len(lv) > 1 else None,
            "loop_max_us": st["device"].get("loop_max_us"),
            "burst": nb["burst"],
        }
        os.makedirs(self.out_dir, exist_ok=True)
        with open(os.path.join(self.out_dir, "offsets.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        self.minute, self.minute_nmea, self.minute_lat = [], [], []
        self.minute_start = m


def find_port(arg):
    if arg:
        return arg
    hits = sorted(glob.glob(DEFAULT_PORT_GLOB))
    return hits[0] if hits else "/dev/ttyACM0"


def run(args):
    tr = Tracker(args.out_dir, None, args.nmea_latency_ms, args.nmea_latency_unc_ms)
    period_ns = int(1e9 / args.rate)
    end = now_ns() + int(args.duration * 1e9) if args.duration else None
    next_status = (now_ns() // 1_000_000_000 + 1) * 1_000_000_000
    port = None
    sent = {}
    next_id = 1
    next_t = 0
    retry_at = 0
    while end is None or now_ns() < end:
        now = now_ns()
        if port is None and now >= retry_at:
            path = find_port(args.port)
            tr.port_name = path
            try:
                port = Port(path)
                tr.connected = True
                # ModemManager or an old session may have left bytes queued:
                # drain them, then ask for the version.
                t_end = now_ns() + 300_000_000
                while now_ns() < t_end:
                    r, _, _ = select.select([port.fd], [], [], 0.05)
                    if r:
                        try:
                            os.read(port.fd, 4096)
                        except BlockingIOError:
                            pass
                port.write(b"\nV\n")
                sent.clear()
            except OSError as e:
                port = None
                tr.connected = False
                retry_at = now + 2_000_000_000
                if not args.quiet:
                    print("gps_pps: cannot open %s: %s" % (path, e), file=sys.stderr)
        now = now_ns()
        if port is not None and now >= next_t:
            t1 = now_ns()
            if port.write(b"T %d\n" % next_id) > 0:
                sent[next_id] = t1
            next_id += 1
            next_t = t1 + period_ns
            # Forget requests with no answer after a second.
            for k in [k for k, v in sent.items() if t1 - v > 1_000_000_000]:
                del sent[k]
        wait_until = min(next_t if port is not None else retry_at, next_status)
        timeout = max(0.0, (wait_until - now_ns()) / 1e9)
        if port is not None:
            r, _, _ = select.select([port.fd], [], [], timeout)
            if r:
                t4 = now_ns()
                try:
                    lines = port.read_lines()
                except OSError:
                    port.close()
                    port = None
                    tr.connected = False
                    retry_at = now_ns() + 2_000_000_000
                    lines = []
                for ln in lines:
                    tr.on_line(ln, t4, sent)
        else:
            time.sleep(min(timeout, 0.5))
        now = now_ns()
        if now >= next_status:
            tr.evaluate(now)
            st = tr.write_status(now)
            tr.maybe_minute(now, st)
            next_status += 1_000_000_000
            if next_status <= now:
                next_status = (now // 1_000_000_000 + 1) * 1_000_000_000
    if port is not None:
        port.close()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", default=None,
                    help="serial device (default: the UNO R4 Minima by-id link)")
    ap.add_argument("--out-dir", default=os.path.join(REPO, "local", "gps"))
    ap.add_argument("--rate", type=float, default=20.0,
                    help="time-transfer requests per second")
    ap.add_argument("--duration", type=float, default=None,
                    help="stop after this many seconds (default: run forever)")
    ap.add_argument("--nmea-latency-ms", type=float, default=None,
                    help="assumed delay from the top of the second to the "
                         "NMEA burst start. Unset (default): no UTC offset is "
                         "claimed from NMEA, only host_minus_nmea_ms")
    ap.add_argument("--nmea-latency-unc-ms", type=float, default=10.0,
                    help="how wrong the assumed latency may be, added to the "
                         "uncertainty of an NMEA-based offset (default 10)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    try:
        return run(args)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
