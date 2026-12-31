#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""health_sample: light, read-only system health sampling on a dev box, once a minute.

  python3 -I tools/health_sample.py sample  [--dir DIR] [--keep-days N]
  python3 -I tools/health_sample.py summary [--dir DIR] [--since 60m|3h|2d] [--top N] [--timeline]

sample is what greybeard-health.timer runs (deploy/units/greybeard-health.{service,timer}). It reads
/proc, /sys/class/hwmon, /sys/class/thermal, cpufreq and the cgroup tree, and nothing else. It writes
only under DIR (default ~/.local/state/greybeard-health/): a small state file holding the previous
counters, and one JSON line per sample in health-<UTC date>.jsonl. A past day's file is gzipped, and
files older than --keep-days (14) are deleted. It signals, restarts and changes nothing.

Each sample gives, for the interval since the previous one:
  - cpu: the whole machine's busy time, in CPUs (2.0 is two CPUs busy for the whole interval);
  - units: CPU seconds per systemd unit cgroup (cpu.stat usage_usec deltas), with the part spent by
    processes that started and ended inside the interval (gone_s), which no per-process view sees;
  - procs: CPU seconds and RSS per process, for each process that used at least PROC_MIN_S, and the
    largest by RSS;
  - temps: every hwmon temperature, in degrees C; fans: every hwmon fan*_input (rpm) and every ACPI
    fan cooling device (state/max); cpufreq: mean and highest MHz; the load average and memory.
Only process and unit names are kept, never a command line's arguments.

summary reads a window of the log back: the units and processes that took the most CPU, the
temperatures over the window, and with --timeline one line per sample.

Exit: 0, or 2 on bad arguments or an empty window.
"""

import argparse
import datetime
import glob
import gzip
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time

DIR = os.path.expanduser("~/.local/state/greybeard-health")
KEEP_DAYS = 14
PROC_MIN_S = 0.1     # a process enters a sample when it used at least this much CPU in the interval
UNIT_MIN_S = 0.05    # a unit cgroup enters a sample when it used at least this much
TOP_RSS = 5          # and the largest processes by RSS always do
MAX_GAP_S = 600      # a previous sample older than this gives no deltas (the box slept or the timer stopped)
FORMAT = 1


class Roots:
    """Where the readings come from; tests point these at fixture trees."""

    def __init__(self, proc="/proc", sys_="/sys", cgroup="/sys/fs/cgroup"):
        self.proc, self.sys, self.cgroup = proc, sys_, cgroup


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode(errors="replace")
    except OSError:
        return None


def read_num(path, conv=int):
    s = read(path)
    if s is None:
        return None
    try:
        return conv(s.strip())
    except ValueError:
        return None


# ---- the machine -------------------------------------------------------------------------------

def cpu_ticks(r):
    """(busy, total) jiffies across all CPUs, from /proc/stat's cpu line."""
    s = read(os.path.join(r.proc, "stat")) or ""
    for ln in s.splitlines():
        if ln.startswith("cpu "):
            v = [int(x) for x in ln.split()[1:]]
            idle = v[3] + (v[4] if len(v) > 4 else 0)  # idle + iowait
            total = sum(v[:8])                          # guest time is already in user
            return total - idle, total
    return None, None


def ncpu(r):
    s = read(os.path.join(r.proc, "stat")) or ""
    return sum(1 for ln in s.splitlines() if re.match(r"cpu\d+ ", ln)) or 1


def loadavg(r):
    s = read(os.path.join(r.proc, "loadavg"))
    try:
        return [float(x) for x in s.split()[:3]]
    except (AttributeError, ValueError):
        return None


def meminfo(r):
    out = {}
    for ln in (read(os.path.join(r.proc, "meminfo")) or "").splitlines():
        k, _, v = ln.partition(":")
        if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            try:
                out[k] = int(v.split()[0]) // 1024  # MiB
            except (IndexError, ValueError):
                pass
    if "MemTotal" in out and "MemAvailable" in out:
        return {"total_mib": out["MemTotal"], "used_mib": out["MemTotal"] - out["MemAvailable"],
                "swap_used_mib": out.get("SwapTotal", 0) - out.get("SwapFree", 0)}
    return None


def temps(r):
    """{'<hwmon name>/<label or tempN>': degrees C} for every hwmon temperature."""
    out = {}
    for d in sorted(glob.glob(os.path.join(r.sys, "class/hwmon/hwmon*"))):
        name = (read(os.path.join(d, "name")) or os.path.basename(d)).strip()
        for f in sorted(glob.glob(os.path.join(d, "temp*_input"))):
            v = read_num(f)
            if v is None:
                continue
            n = os.path.basename(f)[:-len("_input")]
            label = (read(os.path.join(d, n + "_label")) or n).strip()
            key = f"{name}/{label}"
            if key in out:
                key = f"{name}:{os.path.basename(d)}/{label}"
            out[key] = round(v / 1000.0, 1)
    return out


def fans(r):
    """hwmon fan*_input in rpm, and ACPI fan cooling devices as 'state/max'."""
    out = {}
    for d in sorted(glob.glob(os.path.join(r.sys, "class/hwmon/hwmon*"))):
        name = (read(os.path.join(d, "name")) or os.path.basename(d)).strip()
        for f in sorted(glob.glob(os.path.join(d, "fan*_input"))):
            v = read_num(f)
            if v is not None:
                out[f"{name}/{os.path.basename(f)[:-len('_input')]}"] = v
    for d in sorted(glob.glob(os.path.join(r.sys, "class/thermal/cooling_device*"))):
        if (read(os.path.join(d, "type")) or "").strip() != "Fan":
            continue
        cur, mx = read_num(os.path.join(d, "cur_state")), read_num(os.path.join(d, "max_state"))
        if cur is not None:
            out[f"acpi/{os.path.basename(d)}"] = f"{cur}/{mx}"
    return out


def cpufreq(r):
    mhz = [v / 1000.0 for v in (read_num(f) for f in
           glob.glob(os.path.join(r.sys, "devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")))
           if v is not None]
    if not mhz:
        return None
    return {"mean_mhz": round(sum(mhz) / len(mhz)), "max_mhz": round(max(mhz))}


# ---- processes ---------------------------------------------------------------------------------

# Exact code passed by fresh_station.py to python3 -I -c. The sampler is
# installed as a standalone script. The fixture test checks this fingerprint
# against the real BOOT constant so a bootstrap edit cannot silently drift.
FRESH_BOOT_SHA256 = "a781de5d2ced8e9d28326cfcc748ff7e40de220ba6f11a549077a1ee6afc93e1"
FRESH_BOOT_PROCESS = "python3:fresh-station-bootstrap"
DEPLOY_BOOT_SHA256 = "cbf8120c0ccde8c81c9155e05afafb06fd36ca0075c8a942dd4e8e1083c797db"
DEPLOY_BOOT_PROCESS = "python3:station-deploy-bootstrap"


def proc_identity(r, pid, comm):
    """Return a display name and whether argv identifies a deployment bootstrap."""
    raw = read(os.path.join(r.proc, pid, "cmdline"))
    if not raw:
        return comm, False
    argv = [a for a in raw.split("\0") if a]
    if not argv:
        return comm, False
    prog = os.path.basename(argv[0].split()[0])
    if prog == "python3" and len(argv) >= 4 and argv[1:3] == ["-I", "-c"]:
        boot = hashlib.sha256(argv[3].encode()).hexdigest()
        if boot == FRESH_BOOT_SHA256 and len(argv) == 4:
            return FRESH_BOOT_PROCESS, True
        if boot == DEPLOY_BOOT_SHA256 and argv[4:6] == ["deploy", "--map-b64"] and "--runtime-stdin" in argv[6:]:
            return DEPLOY_BOOT_PROCESS, True
    if re.match(r"(python[\d.]*|perl|node|bash|sh)$", prog):
        for a in argv[1:]:
            if a.startswith("-"):
                continue
            return f"{prog}:{os.path.basename(a)}"[:64], False
        return prog, False
    return prog[:64] or comm, False



def proc_name(r, pid, comm):
    return proc_identity(r, pid, comm)[0]

def proc_cgroup(r, pid):
    for ln in (read(os.path.join(r.proc, pid, "cgroup")) or "").splitlines():
        if ln.startswith("0::"):
            return ln[3:].strip()
    return ""


def procs(r, *, with_parents=False):
    """Process snapshots, with parent PIDs for callers that need ancestry."""
    out = {}
    for pid in os.listdir(r.proc):
        if not pid.isdigit():
            continue
        s = read(os.path.join(r.proc, pid, "stat"))
        if not s:
            continue
        lp, rp = s.find("("), s.rfind(")")
        if lp < 0 or rp < 0:
            continue
        comm = s[lp + 1:rp]
        f = s[rp + 2:].split()
        try:
            # fields after ')' start at field 3 (state); utime 14, stime 15, starttime 22, rss 24
            stats = (int(f[19]), int(f[11]) + int(f[12]), int(f[21]), comm)
            # with parents: also the parent PID and cutime+cstime, the CPU of children it has reaped
            out[pid] = (*stats, f[1], int(f[13]) + int(f[14])) if with_parents else stats
        except (IndexError, ValueError):
            continue
    return out


def deployment_process(pid, ps, identity):
    """Follow sampled ancestry to an identified deploy root, checking PID age."""
    seen = set()
    while pid in ps and pid not in seen:
        seen.add(pid)
        if identity(pid)[1]:
            return True
        parent = ps[pid][4]
        if parent not in ps or ps[parent][0] > ps[pid][0]:
            break
        pid = parent
    return False


def deployment_ticks(ps, pprev, prev_tree, tree):
    """CPU ticks the deployment trees used in the interval, including children that ended in it.

    A process's own ticks plus its cutime and cstime hold its own CPU and that of every child it
    has reaped, so their sum over a tree's running processes is all the tree's CPU so far. A child
    that ended since the last sample moves from its own count into its reaper's, so its earlier
    count comes off once. Time a tree loses to a reaper outside it (the deploy's own exit, an
    orphan) is not counted, so the deduction can fall short and never runs over."""
    used = 0
    for pid in tree:
        start, ticks, cticks = ps[pid][0], ps[pid][1], ps[pid][5]
        old = pprev.get(pid)
        if old and old[0] == start:
            used += ticks - old[1] + (cticks - old[2] if len(old) > 3 else 0)
        else:
            used += ticks + cticks
    for pid in prev_tree:
        old = pprev.get(pid)
        if not old or len(old) <= 3 or (pid in ps and ps[pid][0] == old[0]):
            continue  # still running, in a tree or orphaned: its count has not moved
        # It ended. Its count moved to the first running process up its earlier parents.
        parent, seen = old[3], {pid}
        while parent in pprev and parent not in seen and not (parent in ps and ps[parent][0] == pprev[parent][0]):
            seen.add(parent)
            parent = pprev[parent][3] if len(pprev[parent]) > 3 else None
        if parent in tree:
            used -= old[1] + old[2]
    return max(0, used)


# ---- cgroups -----------------------------------------------------------------------------------

UNIT_RE = re.compile(r"\.(service|scope)$")


def unit_label(rel):
    """system.slice/gale-rx.service -> gale-rx.service; a user manager's units get 'user:'."""
    parts = rel.split("/")
    base = parts[-1]
    if any(p.startswith("user@") for p in parts[:-1]):
        return "user:" + base
    return base


def unit_cgroups(r):
    """{relative cgroup path: usage_usec} for each top-most .service/.scope cgroup."""
    out = {}
    for dirpath, dirnames, _ in os.walk(r.cgroup):
        rel = os.path.relpath(dirpath, r.cgroup)
        base = os.path.basename(dirpath)
        if rel != "." and UNIT_RE.search(base) and not base.startswith("user@"):
            dirnames[:] = []  # a unit's own sub-cgroups are counted in its cpu.stat
            for ln in (read(os.path.join(dirpath, "cpu.stat")) or "").splitlines():
                if ln.startswith("usage_usec "):
                    out[rel] = int(ln.split()[1])
                    break
    return out


def cgroup_mem(r, rel):
    v = read_num(os.path.join(r.cgroup, rel, "memory.current"))
    return None if v is None else v // (1024 * 1024)


# ---- one sample --------------------------------------------------------------------------------

def owning_unit(cg, units):
    """The unit cgroup a process's cgroup is in (itself or an ancestor), or ''."""
    p = cg.lstrip("/")
    while p:
        if p in units:
            return p
        p = os.path.dirname(p)
    return ""


def take(r, prev, now, clk_tck=None, page=None):
    """(record, state): this sample, against the previous state (or None)."""
    clk_tck = clk_tck or os.sysconf("SC_CLK_TCK")
    page = page or os.sysconf("SC_PAGE_SIZE")
    busy, total = cpu_ticks(r)
    ps = procs(r, with_parents=True)
    units = unit_cgroups(r)
    n = ncpu(r)
    identities, in_tree = {}, {}

    def identity(pid):
        if pid not in identities:
            identities[pid] = proc_identity(r, pid, ps[pid][3])
        return identities[pid]

    def deployment(pid):
        if pid not in in_tree:
            in_tree[pid] = deployment_process(pid, ps, identity)
        return in_tree[pid]

    tree = {pid for pid in ps if deployment(pid)}
    state = {"format": FORMAT, "t": now, "busy": busy, "total": total,
             "procs": {pid: [v[0], v[1], v[5], v[4]] for pid, v in ps.items()}, "units": units,
             "deployment": sorted(tree)}
    rec = {"t": datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "ncpu": n, "load": loadavg(r), "mem": meminfo(r), "temps": temps(r), "fans": fans(r),
           "cpufreq": cpufreq(r)}
    usable = (prev and prev.get("format") == FORMAT and 0 < now - prev.get("t", 0) <= MAX_GAP_S)
    if not usable:
        rec["first"] = True  # no deltas: the first sample, or the one after a gap
        return rec, state
    dt = now - prev["t"]
    rec["interval_s"] = round(dt, 1)
    if busy is not None and prev.get("total") and total > prev["total"]:
        rec["cpu"] = round((busy - prev["busy"]) / (total - prev["total"]) * n, 3)

    pprev = prev.get("procs", {})
    prev_tree = prev.get("deployment", [])
    if tree or prev_tree:
        rec["deployment_cpu_s"] = round(deployment_ticks(ps, pprev, prev_tree, tree) / clk_tck, 2)
    used = {}
    for pid, (start, ticks, rss, comm, ppid, cticks) in ps.items():
        old = pprev.get(pid)
        d = ticks - old[1] if old and old[0] == start else ticks  # a new process: all its time is new
        if d > 0:
            used[pid] = d / clk_tck
    uprev = prev.get("units", {})
    udelta = {}
    for rel, usec in units.items():
        d = usec - uprev[rel] if rel in uprev else usec  # a unit started in the interval: all of it is new
        if d > 0:
            udelta[rel] = d / 1e6
    # CPU of processes seen now, per unit: what is left of a unit's delta was spent by processes
    # that ended inside the interval (a decode, a mover run)
    seen = {}
    cg_of = {}
    for pid, s in used.items():
        u = owning_unit(proc_cgroup(r, pid), units)
        cg_of[pid] = u
        seen[u] = seen.get(u, 0.0) + s
    rec["units"] = []
    for rel, s in sorted(udelta.items(), key=lambda kv: -kv[1]):
        if s < UNIT_MIN_S:
            continue
        rec["units"].append({"unit": unit_label(rel), "cpu_s": round(s, 2),
                             "gone_s": round(max(0.0, s - seen.get(rel, 0.0)), 2),
                             "mem_mib": cgroup_mem(r, rel)})
    keep = {pid for pid, s in used.items() if s >= PROC_MIN_S}
    keep |= set(sorted(ps, key=lambda p: -ps[p][2])[:TOP_RSS])
    rec["procs"] = []
    for pid in sorted(keep, key=lambda p: (-used.get(p, 0.0), -ps[p][2])):
        rss = ps[pid][2]
        if pid not in cg_of:
            cg_of[pid] = owning_unit(proc_cgroup(r, pid), units)
        name, _ = identity(pid)
        rec["procs"].append({"pid": int(pid), "name": name,
                             "unit": unit_label(cg_of[pid]) if cg_of[pid] else "",
                             "cpu_s": round(used.get(pid, 0.0), 2), "rss_mib": rss * page // (1024 * 1024)})
        if deployment(pid):
            rec["procs"][-1]["deployment"] = True
    return rec, state


def interval_activities(previous, current):
    """An activity counts if active at either sample or started between them."""
    if not previous or not current or previous["instance"] != current["instance"]:
        return None
    old, new = previous["counts"], current["counts"]
    if any(new.get(kind, 0) < count for kind, count in old.items()):
        return None
    return (set(previous["active"]) | set(current["active"])
            | {kind for kind, count in new.items() if count != old.get(kind, 0)})


def socket_activity(path):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(0.5)
            conn.connect(path)
            conn.sendall(b'{"cmd":"cpu_activity"}\n')
            with conn.makefile("rb") as reply:
                report = json.loads(reply.readline(4096))
        if (report.get("ok") is True and type(report.get("instance")) is int
                and isinstance(report.get("active"), list) and isinstance(report.get("counts"), dict)):
            return report
    except (AttributeError, OSError, ValueError):
        pass
    return None


def system_test_activity(units):
    """A start timestamp also catches a test that runs entirely between samples. A unit that systemd does
    not know ("not-found") runs no test: a station file names the test units of its old install too."""
    active, counts, absent = [], {}, []
    try:
        for unit in units:
            out = subprocess.check_output(
                ["systemctl", "show", "-p", "ActiveState", "-p", "LoadState",
                 "-p", "InactiveExitTimestampMonotonic", unit],
                text=True, stderr=subprocess.DEVNULL, timeout=1,
            )
            fields = dict(line.split("=", 1) for line in out.splitlines())
            if fields["LoadState"] not in ("loaded", "not-found"):
                return None
            if fields["LoadState"] == "not-found":
                absent.append(unit)
            if fields["ActiveState"] not in ("inactive", "failed"):
                active.append("station_test_run")
            counts[unit] = int(fields["InactiveExitTimestampMonotonic"])
        return {"instance": 0, "active": active, "counts": counts, "absent": absent}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def read_activity(config):
    sources = {"controller": socket_activity(config["controller_socket"]),
               "tests": system_test_activity(config["test_units"])}
    if config.get("key_socket"):
        sources["keyer"] = socket_activity(config["key_socket"])
    return sources


def absent_line(unit):
    """For the sampler's own output and scripts/install.sh."""
    return f"idle CPU notice: the test unit {unit} is not on this computer and counts as not running."


def sample_activities(previous, current):
    if not previous or not current or previous.keys() != current.keys():
        return None
    activities = set()
    for source, report in current.items():
        found = interval_activities(previous[source], report)
        if found is None:
            return None
        if source == "tests" and found:
            found = {"station_test_run"}
        activities.update(found)
    return activities


def notice_settings(path):
    """Read the station's CPU policy. An incomplete policy cannot raise a notice."""
    with open(path) as f:
        config = json.load(f)
    if not isinstance(config, dict):
        raise ValueError("idle CPU settings must be an object")
    for key, lower, upper in (
        ("quiet_cpu_pct", 0, 100), ("excess_cpu_pct", 0, 100),
        ("process_cpu_pct", 0, 10000), ("hold_s", 0, 86400), ("clear_s", 0, 86400),
    ):
        value = config.get(key)
        if type(value) not in (int, float) or not lower < value <= upper:
            raise ValueError(f"invalid idle CPU setting: {key}")
    if config["quiet_cpu_pct"] + config["excess_cpu_pct"] > 100:
        raise ValueError("idle CPU threshold exceeds total machine capacity")
    for key, upper in (("baseline_follow_s", 7 * 86400), ("baseline_max_pct", 100)):
        value = config.get(key, upper)  # optional: follow_baseline has a default
        if type(value) not in (int, float) or not 0 < value <= upper:
            raise ValueError(f"invalid idle CPU setting: {key}")
    for key in ("expected_units", "expected_names"):
        values = config.get(key, [] if key == "expected_names" else None)
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"invalid idle CPU setting: {key}")
    return config


def station_settings(path):
    """notice_settings, with where a station's sampler reads its activity. scripts/install.sh checks with it too."""
    config = notice_settings(path)
    if not isinstance(config.get("controller_socket"), str) or not config["controller_socket"]:
        raise ValueError("controller_socket is required")
    if not isinstance(config.get("test_units"), list) or any(
        not isinstance(unit, str) or re.fullmatch(r"[a-zA-Z0-9_.@-]+[.]service", unit) is None
        or unit.startswith("-") for unit in config["test_units"]
    ):
        raise ValueError("test_units must list configured system service names")
    if "key_socket" in config and not isinstance(config["key_socket"], str):
        raise ValueError("key_socket must be a socket path")
    return config


# Units that scripts/install.sh installs under another name than the old install, which station files name.
RENAMED_UNITS = {"appliance-core.service": "user:appliance-core.service",  # a system unit then
                 "user:ale-health.service": "user:marscom-health.service"}
RADIO_UNIT = re.compile(r"(gale-(?:rtp-send|live-110a|live-110d|appa-tx))-[A-Za-z0-9_]+[.]service")  # per radio then


def expected_units(config):
    """The station file's expected_units, each also under the name the unit has now."""
    units = set(config["expected_units"])
    for unit in config["expected_units"]:
        radio = RADIO_UNIT.fullmatch(unit)
        units.add(f"{radio[1]}.service" if radio else RENAMED_UNITS.get(unit, unit))
    return units


def idle_cpu_notice(rec, previous, config, activities, *, mover_cpu_s=0, mover_pids=()):
    """Advance the notice by one interval with known activity coverage."""
    elapsed = rec.get("interval_s", 0)
    state = {"process": None, "candidate": None, "high_s": 0, "low_s": 0}
    if (not 0 < elapsed <= 120 or "cpu" not in rec or activities is None
            or set(activities) - {"recording_move"}):
        # An interval that cannot count resets the raise count. Alex, 2026-12-05 ("Hold it"): "Activity
        # pauses the count but doesn't wipe a notice already showing. It clears only after 2 quiet low-CPU
        # minutes. A runaway process stays visible through decodes." So a notice showing keeps its process
        # and its clear count, which this interval neither adds to nor resets.
        if previous.get("process"):
            state["process"] = previous["process"]
            state["low_s"] = previous.get("low_s", 0)
        return state

    by_process, unexpected = {}, {}
    expected = expected_units(config)
    deployment_cpu_s = 0
    for proc in rec["procs"]:
        name, unit, seconds = proc["name"], proc["unit"], proc["cpu_s"]
        if proc.get("pid") in mover_pids:
            continue
        if proc.get("deployment") or proc.get("fresh_boot"):
            deployment_cpu_s += seconds
            continue
        key = (name, unit)
        by_process[key] = by_process.get(key, 0) + seconds
        if unit not in expected and name not in config.get("expected_names", ()):
            unexpected[key] = unexpected.get(key, 0) + seconds
    # The sampler measures the whole deployment tree, children that ended in the interval included.
    deployment_cpu_s = rec.get("deployment_cpu_s", deployment_cpu_s)
    # CPU is in busy cores. Deduct only measured mover and deployment process CPU.
    cores = max(0, rec["cpu"] - (mover_cpu_s + deployment_cpu_s) / elapsed)
    adjusted_pct = 100 * cores / rec["ncpu"]
    key = max(unexpected, key=unexpected.get, default=None)
    unexpected_high = key is not None and 100 * sum(unexpected.values()) / elapsed >= config["process_cpu_pct"]
    total_high = adjusted_pct >= config["quiet_cpu_pct"] + config["excess_cpu_pct"]
    if not unexpected_high:
        key = max(by_process, key=by_process.get, default=None) if total_high else None
    high = key is not None and by_process[key] > 0
    # What follow_baseline reads: the machine load this interval judged, and whether load outside the
    # expected roles reached its floor.
    state["load_pct"], state["unexpected"] = round(adjusted_pct, 2), unexpected_high

    state["process"] = previous.get("process")
    if high:
        state["candidate"] = list(key)
        state["high_s"] = elapsed
        if state["candidate"] == previous.get("candidate"):
            state["high_s"] += previous["high_s"]
        if state["high_s"] >= config["hold_s"]:
            state["process"] = key[0]
    else:
        state["low_s"] = previous.get("low_s", 0) + elapsed
        if state["low_s"] >= config["clear_s"]:
            state["process"] = None
    return state


# The baseline follows a sustained step in expected load (docs/idle-cpu-notice.md, "Baseline"). The station
# policy may set both; these are the defaults.
BASELINE_FOLLOW_S = 1800  # seconds of counted intervals outside the baseline's band before a new one is taken
BASELINE_MAX_PCT = 50     # the highest quiet baseline the sampler takes on its own, in % of all CPUs


def follow_baseline(notice, elapsed, config, previous):
    """(state, change): the quiet baseline in force after one interval, and {'from', 'to', 'held_s'} when it moved.

    Only an interval the notice counted, with load outside the expected roles under its floor, adds to the run.
    Activity, a gap or unexpected load pauses the run and neither adds to it nor resets it. A counted interval
    inside the band (the baseline plus or minus the headroom), or past it on the other side, restarts it. When
    the run covers baseline_follow_s, its lower decile becomes the baseline, up to baseline_max_pct. So
    the station's own services settle at a new steady level, and anything outside them still raises."""
    base = previous.get("pct", config["quiet_cpu_pct"])
    state = {"pct": base, "dir": previous.get("dir", 0), "run": list(previous.get("run", []))}
    load = notice.get("load_pct")
    if load is None or notice.get("unexpected"):
        return state, None
    excess = config["excess_cpu_pct"]
    side = 1 if load >= base + excess else -1 if load <= base - excess else 0
    if side != state["dir"]:
        state["dir"], state["run"] = side, []
    if not side:
        return state, None
    state["run"].append([elapsed, load])
    follow_s = config.get("baseline_follow_s", BASELINE_FOLLOW_S)
    while sum(s for s, _ in state["run"][1:]) >= follow_s:
        state["run"].pop(0)  # the run slides: the latest follow_s of it decides
    held_s = sum(s for s, _ in state["run"])
    if held_s < follow_s:
        return state, None
    loads = sorted(p for _, p in state["run"])
    new = round(loads[(len(loads) - 1) // 10], 1)
    if new > min(config.get("baseline_max_pct", BASELINE_MAX_PCT), 100 - excess):
        return state, None  # past the ceiling: the notice stays up and names the process
    return {"pct": new, "dir": 0, "run": []}, {"from": base, "to": new, "held_s": round(held_s)}


# ---- files -------------------------------------------------------------------------------------

def day_file(d, t):
    return os.path.join(d, "health-" + time.strftime("%Y-%m-%d", time.gmtime(t)) + ".jsonl")


def rotate(d, now, keep_days):
    """gzip a past day's log; delete this tool's logs older than keep_days. Touches nothing else."""
    today = os.path.basename(day_file(d, now))
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(now - keep_days * 86400))
    for f in sorted(os.listdir(d)):
        m = re.fullmatch(r"health-(\d{4}-\d{2}-\d{2})\.jsonl(\.gz)?", f)
        if not m:
            continue
        p = os.path.join(d, f)
        if m.group(1) < cutoff:
            os.remove(p)
        elif not m.group(2) and f != today:
            if os.path.exists(p + ".gz"):
                continue
            with open(p, "rb") as src, gzip.open(p + ".gz.part", "wb") as dst:
                dst.write(src.read())
            os.replace(p + ".gz.part", p + ".gz")
            os.remove(p)


def do_sample(r, d, keep_days, now=None, *, config=None, activity=None):
    now = time.time() if now is None else now
    os.makedirs(d, mode=0o700, exist_ok=True)
    sp = os.path.join(d, "state.json")
    try:
        with open(sp) as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = None
    rec, state = take(r, prev, now)
    if config is not None:
        last = prev or {}
        if last.get("notice_config") != config:
            last = {}
        activities = sample_activities(last.get("cpu_activity"), activity)
        absent, before = (((a or {}).get("tests") or {}).get("absent") for a in (activity, last.get("cpu_activity")))
        if absent != before:  # once for a policy, not once a minute
            for unit in absent or ():
                print(absent_line(unit), file=sys.stderr)
        mover_cpu_s, mover_pids = 0, set()
        if activities is not None:
            before = last["cpu_activity"]["controller"]
            after = activity["controller"]
            if before.get("mover_cpu_s") is None or after.get("mover_cpu_s") is None:
                activities = None
            else:
                mover_cpu_s = after["mover_cpu_s"] - before["mover_cpu_s"]
                mover_pids = set(before["mover_pids"]) | set(after["mover_pids"])
                if mover_cpu_s < -1e-6:
                    activities = None
        # A policy the deploy writes anew resets the followed baseline with the rest (last = {} above).
        baseline = last.get("idle_cpu_baseline", {})
        in_force = dict(config, quiet_cpu_pct=baseline.get("pct", config["quiet_cpu_pct"]))
        notice = idle_cpu_notice(rec, last.get("idle_cpu_notice", {}), in_force, activities,
                                 mover_cpu_s=max(0, mover_cpu_s), mover_pids=mover_pids)
        baseline, change = follow_baseline(notice, rec.get("interval_s", 0), config, baseline)
        state.update(notice_config=config, cpu_activity=activity, idle_cpu_notice=notice,
                     idle_cpu_baseline=baseline)
        rec["idle_cpu_process"] = notice["process"]
        rec["idle_cpu_quiet_pct"] = in_force["quiet_cpu_pct"]
        if change:
            rec["idle_cpu_baseline_change"] = change
            print(f"idle CPU quiet baseline followed a steady change in expected load: {change['from']}% -> "
                  f"{change['to']}% of all CPUs, held {change['held_s']} s", file=sys.stderr)
    with open(day_file(d, now), "a") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    with open(sp + ".part", "w") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(sp + ".part", sp)
    rotate(d, now, keep_days)
    return rec


def parse_span(s):
    m = re.fullmatch(r"(\d+)([mhd])", s or "")
    if not m:
        raise argparse.ArgumentTypeError(f"{s!r}: give a span like 60m, 3h or 2d")
    return int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


def load(d, since_t):
    out = []
    day0 = time.strftime("%Y-%m-%d", time.gmtime(since_t))
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        m = re.fullmatch(r"health-(\d{4}-\d{2}-\d{2})\.jsonl(\.gz)?", f)
        if not m or m.group(1) < day0:
            continue
        op = gzip.open if m.group(2) else open
        with op(os.path.join(d, f), "rt") as fh:
            for ln in fh:
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                t = datetime.datetime.strptime(rec["t"], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc).timestamp()
                if t >= since_t:
                    out.append(rec)
    return out


def pkg_temp(rec):
    """The CPU package temperature, else the hottest coretemp, else the hottest of any."""
    t = rec.get("temps") or {}
    for k, v in t.items():
        if k.startswith("coretemp") and "Package" in k:
            return v
    core = [v for k, v in t.items() if k.startswith("coretemp")]
    return max(core or t.values() or [None], key=lambda x: -1e9 if x is None else x)


def summary(recs, top, timeline, out=sys.stdout):
    w = out.write
    w(f"window {recs[0]['t']} .. {recs[-1]['t']}, {len(recs)} samples\n")
    span = sum(r.get("interval_s", 0) for r in recs) or 1
    units, procs_ = {}, {}
    for r in recs:
        for u in r.get("units", []):
            a = units.setdefault(u["unit"], [0.0, 0.0, 0.0])
            a[0] += u["cpu_s"]
            a[1] += u.get("gone_s", 0.0)
            a[2] = max(a[2], u["cpu_s"] / (r.get("interval_s") or 60))
        here = {}  # processes of one name and unit, summed within the sample
        for p in r.get("procs", []):
            h = here.setdefault((p["name"], p["unit"]), [0.0, 0])
            h[0] += p["cpu_s"]
            h[1] = max(h[1], p["rss_mib"])
        for key, (s, rss) in here.items():
            a = procs_.setdefault(key, [0.0, 0.0, 0])
            a[0] += s
            a[1] = max(a[1], s / (r.get("interval_s") or 60))
            a[2] = max(a[2], rss)
    cpu = [r["cpu"] for r in recs if "cpu" in r]
    if cpu:
        w(f"machine: mean {sum(cpu) / len(cpu):.2f} CPUs busy, peak {max(cpu):.2f} of {recs[-1].get('ncpu')}\n")
    w(f"\ntop units by CPU (mean and peak minute in % of one CPU; gone = processes that ended in the interval)\n")
    for name, (s, g, pk) in sorted(units.items(), key=lambda kv: -kv[1][0])[:top]:
        w(f"  {s / span * 100:7.1f}%  peak {pk * 100:6.1f}%  gone {g / span * 100:6.1f}%  {name}\n")
    w(f"\ntop processes by CPU (mean, peak minute, highest RSS)\n")
    for (name, unit), (s, pk, rss) in sorted(procs_.items(), key=lambda kv: -kv[1][0])[:top]:
        w(f"  {s / span * 100:7.1f}%  peak {pk * 100:6.1f}%  {rss:6d} MiB  {name}  [{unit or '-'}]\n")
    w("\ntemperatures, degrees C (min / mean / max, and the time of the max)\n")
    keys = sorted({k for r in recs for k in (r.get("temps") or {})})
    for k in keys:
        vals = [(r["temps"][k], r["t"]) for r in recs if k in (r.get("temps") or {})]
        mx = max(vals)
        w(f"  {min(vals)[0]:5.1f} / {sum(v for v, _ in vals) / len(vals):5.1f} / {mx[0]:5.1f}  {mx[1]}  {k}\n")
    fan_keys = sorted({k for r in recs for k in (r.get("fans") or {})})
    w("\nfans: " + (", ".join(f"{k} last {recs[-1].get('fans', {}).get(k)}" for k in fan_keys)
                    if fan_keys else "no fan reading on this box") + "\n")
    if timeline:
        w("\ntimeline (UTC; package temp; CPUs busy; the units that took most)\n")
        for r in recs:
            tops = ", ".join(f"{u['unit']} {u['cpu_s'] / (r.get('interval_s') or 60) * 100:.0f}%"
                             for u in (r.get("units") or [])[:3])
            pt = pkg_temp(r)
            busy = format(r["cpu"], "5.2f") if "cpu" in r else "    -"
            w(f"  {r['t']}  {'    -' if pt is None else format(pt, '5.1f')}  {busy}  {tops}\n")


def main(argv=None, roots=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("--dir", default=DIR)
    s.add_argument("--keep-days", type=int, default=KEEP_DAYS)
    s.add_argument("--idle-cpu-settings", help="optional station CPU notice settings in JSON")
    s.add_argument("--idle-cpu-output", help="write only the current CPU notice and its timestamp")
    q = sub.add_parser("summary")
    q.add_argument("--dir", default=DIR)
    q.add_argument("--since", type=parse_span, default=3600)
    q.add_argument("--top", type=int, default=10)
    q.add_argument("--timeline", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "sample":
        os.umask(0o077)
        config = activity = None
        if a.idle_cpu_settings:
            try:
                config = station_settings(a.idle_cpu_settings)
                activity = read_activity(config)
            except FileNotFoundError:
                config = None
            except (OSError, ValueError) as e:
                config = None
                print(f"idle CPU notice unavailable: {e}", file=sys.stderr)
        now = time.time()
        record = do_sample(roots or Roots(), a.dir, a.keep_days, now, config=config, activity=activity)
        if a.idle_cpu_output:
            path = a.idle_cpu_output
            with open(path + ".part", "w") as f:
                json.dump({"t": now, "process": record.get("idle_cpu_process")}, f)
            os.replace(path + ".part", path)
        return 0
    recs = load(a.dir, time.time() - a.since)
    if not recs:
        print(f"no samples in {a.dir} in that window", file=sys.stderr)
        return 2
    summary(recs, a.top, a.timeline)
    return 0


if __name__ == "__main__":
    sys.exit(main())
