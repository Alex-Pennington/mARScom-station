#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Station-only idle CPU check. Choice 10 of scripts/test-menu.sh runs it, after it turns EMCON, ALE answers and standing grants off.

The notice is measured only on an idle station: ROADMAP's done-when says "on a station with no key, send,
decode or recording move in progress", and the sampler voids any interval with a send, batch decode or
station test (tools/health_sample.py, idle_cpu_notice). So each station's check first waits for a quiet
window and for any existing notice to clear under the deployed sampler's rule, then starts the probe.
When activity voids the hold, or drops the notice before the clear rule does, it waits for quiet again
and retries.

Each station is measured on its own: one station not measured does not skip the other.
Exit: 0 both measured and passed; 1 a station failed; 2 a station was not measured (no quiet window within
QUIET_WAIT_S, an existing notice did not clear, or activity voided every try), and none failed.
"""
import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agent_walk as aw  # noqa: E402

PROBE = "gale-idle-cpu-probe"
NOTICE = f"High CPU while idle · {PROBE}"
POLL_S = 2
# A minute sampler can need a partial interval before timing begins, then another to round up.
SAMPLE_ALLOWANCE_S = 125
# Every activity source stays quiet this long before the probe starts.
QUIET_S = 120
# A station's whole wait for quiet windows, across its tries. Gangleri's batch decodes ran in stretches of up
# to 66-80 minutes in the week to 2026-12-05 (gale-rx.log, decode-start to decode-done).
QUIET_WAIT_S = 90 * 60
ATTEMPTS = 4
PROGRESS_S = 60
REMOTE_CAP_S = 3 * 3600
# health_sample.idle_cpu_notice voids an interval for any activity but a recording move.
UNVOIDING = {"recording_move"}
LABELS = {"batch_decode": "batch decode", "send": "a send", "station_test_run": "a station test"}

# This starts one expendable, low-priority process, only on "begin". "stop", EOF, the coordinator's
# stop signal and the probe's own deadline all stop it. No station settings are changed. Between
# commands it reports, read only, the activity the deployed sampler would see (every 5 s) and each new
# sample's notice state.
REMOTE_PROBE = r"""
import json, os, pathlib, select, subprocess, sys, time
def say(o):
    print(json.dumps(o), flush=True)
home = pathlib.Path.home()
state_dir = home / ".local/state/greybeard-health"
try:
    policy = json.loads((home / ".config/greybeard-ale/idle-cpu.json").read_text())
    snapshot = json.loads((state_dir / "idle-cpu.json").read_text())
    hold, clear = (float(policy[k]) for k in ("hold_s", "clear_s"))
    sys.path.insert(0, str(home / "greybeard-ale/tools"))
    import health_sample  # the deployed sampler: activity is judged by its own rule
except (OSError, ValueError, KeyError, TypeError, ImportError) as e:
    say({"error": f"{type(e).__name__}: {e}"})
    sys.exit(1)
if not 0 < hold <= 86400 or not 0 < clear <= 86400:
    say({"error": "invalid CPU notice dwell times"})
    sys.exit(1)
if not 0 <= time.time() - snapshot["t"] < 120:
    say({"error": "the CPU notice sampler is stale"})
    sys.exit(1)
say([hold, clear])
cap = time.monotonic() + float(sys.argv[1])
def read_state():
    try:
        return json.loads((state_dir / "state.json").read_text())
    except (OSError, ValueError):
        return {}
def stamp():
    try:
        return json.loads((state_dir / "idle-cpu.json").read_text())["t"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
def found(before, after):
    kinds = health_sample.sample_activities(before, after)
    return None if kinds is None else sorted(kinds)
last_t, prev_sample = stamp(), read_state().get("cpu_activity")
prev_poll, next_poll = health_sample.read_activity(policy), time.monotonic() + 5
worker, began, buf = None, 0.0, b""
def stop():
    global worker
    if worker is not None:
        worker.terminate()
        try:
            worker.wait(timeout=5)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait(timeout=5)
        worker = None
try:
    while time.monotonic() < cap:
        if select.select([0], [], [], 1)[0]:
            chunk = os.read(0, 4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                cmd = line.decode().strip()
                if cmd == "begin" and worker is None:
                    worker = subprocess.Popen(["gale-idle-cpu-probe"], executable="/usr/bin/yes",
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                              preexec_fn=lambda: os.nice(19))
                    began = time.monotonic()
                elif cmd == "stop":
                    stop()
                    say({"stopped": True})
        if worker is not None and time.monotonic() - began > hold + 145:
            stop()
            say({"probe_deadline": True})
        if time.monotonic() >= next_poll:
            now = health_sample.read_activity(policy)
            say({"activity": found(prev_poll, now)})
            prev_poll, next_poll = now, time.monotonic() + 5
        t = stamp()
        if t is not None and t != last_t:
            state = read_state()
            say({"sample": t, "notice": state.get("idle_cpu_notice") or {},
                 "activities": found(prev_sample, state.get("cpu_activity"))})
            last_t, prev_sample = t, state.get("cpu_activity")
finally:
    stop()
"""


class NotMeasured(Exception):
    """The station was not idle long enough to measure the notice: exit 2, neither a pass nor a fail."""


def voiding(kinds):
    return sorted(set(kinds) - UNVOIDING)


def describe(kinds):
    """What kept the interval from counting, in words: 'batch decode', or the missing evidence."""
    if kinds is None:
        return "activity evidence missing or restarted"
    return ", ".join(LABELS.get(k, k.replace("_", " ")) for k in voiding(kinds)) or "a broken streak"


def is_void(notice):
    """health_sample.idle_cpu_notice's reset state: neither a high nor a low interval was counted."""
    return notice.get("candidate") is None and not notice.get("high_s") and not notice.get("low_s")


def current(io):
    reply = io.api({"cmd": "station_health"})
    if not reply.get("ok"):
        raise RuntimeError("station health did not answer")
    report = reply.get("idle_cpu") or {}
    if not isinstance(report.get("sampled_at"), (int, float)):
        raise RuntimeError("the core has no current CPU sample")
    return report


def wait_quiet(st, deadline, clear, pending, clock=time.monotonic, out=print):
    """Wait for QUIET_S of quiet and sampler evidence that any existing notice cleared."""
    started = clock()
    waiting = f"existing CPU notice needs {clear:.0f} s of quiet low CPU to clear"
    if pending:
        out(f"{st.station}: {waiting}")
    since, busy = None, "no activity reading yet"
    next_note = started + PROGRESS_S
    while True:
        now = clock()
        if not pending and since is not None and now - since >= QUIET_S:
            out(f"{st.station}: quiet for {QUIET_S} s after {(now - started) / 60:.0f} min")
            return
        if now >= deadline:
            if pending:
                raise NotMeasured(f"existing CPU notice did not clear within {QUIET_WAIT_S // 60} min "
                                  f"({clear:.0f} s of quiet low CPU required)")
            raise NotMeasured(f"no {QUIET_S} s quiet window within {QUIET_WAIT_S // 60} min: {busy}")
        if now >= next_note:
            state = busy if since is None else f"quiet for {now - since:.0f} of {QUIET_S} s"
            if pending:
                state = waiting
            out(f"{st.station}: waiting for a quiet window: {state}, {(now - started) / 60:.0f} min so far")
            next_note += PROGRESS_S
        for m in st.poll():
            if "sample" in m:
                notice = m["notice"]
                if notice.get("process"):
                    pending = True
                elif notice.get("low_s", 0) >= clear:
                    pending = False
            if "activity" not in m:
                continue
            kinds = m["activity"]
            if kinds is None or voiding(kinds):
                since, busy = None, f"{describe(kinds)} in progress"
            elif since is None:
                since = clock()


def watch(st, expected, seconds, need, clock=time.monotonic, out=print):
    """Wait for the notice to raise (expected PROBE) or clear (None) in the core and on the kiosk.
    Return None when it did, or why the try does not count: an interval the sampler voided. A clear counts
    only when the sampler cleared it by the clear rule (low_s of at least need), not by a void.

    While the notice shows, an interval with activity holds it and pauses the clear count (Alex,
    2026-12-05, "Hold it"): the wait for the clear is extended by a sampler minute for each such interval,
    up to QUIET_WAIT_S in all, and NotMeasured past that."""
    deadline = clock() + seconds
    last, held = None, 0
    while clock() < deadline:
        for m in st.poll():
            if "sample" not in m:
                continue
            before, last = last, m["notice"]
            if (not expected and last.get("process") and last.get("candidate") is None and not last.get("high_s")
                    and last.get("low_s", 0) == ((before or {}).get("low_s", 0))):
                held += 60
                if held > QUIET_WAIT_S:
                    raise NotMeasured(f"activity held the notice for {held // 60} min: the clear was not measured")
                deadline += 60
                out(f"{st.station}: sampled, {describe(m.get('activities'))}: the notice holds and the clear "
                    f"count pauses at {last.get('low_s', 0):.0f} of {need:.0f} s")
                continue
            if is_void(last):
                what = describe(m.get("activities"))
                return (f"{what} in a sampled interval: the sampler did not count it "
                        + ("toward the hold" if expected else "and dropped the notice without the clear rule"))
            if expected:
                cand = (last.get("candidate") or [None])[0]
                out(f"{st.station}: sampled, {cand or 'nothing'} high for {last.get('high_s', 0):.0f} of {need:.0f} s")
            else:
                out(f"{st.station}: sampled, low for {last.get('low_s', 0):.0f} of {need:.0f} s")
        name = st.core()
        if name not in (None, PROBE):
            raise RuntimeError("an unrelated CPU notice is active")
        shown = NOTICE in st.screen()
        if expected and name == PROBE and shown:
            return None
        if (not expected and name is None and not shown and last is not None
                and last.get("process") is None and last.get("low_s", 0) >= need):
            return None
    if expected:
        where = "the core names the probe but the kiosk does not show it" if st.core() == PROBE else (
            f"the sampler's last interval: {json.dumps(last)}" if last else "no sample arrived")
        raise RuntimeError(f"the notice did not appear on the kiosk ({where})")
    raise RuntimeError("the notice did not clear on the kiosk "
                       f"({'the sampler last showed ' + json.dumps(last) if last else 'no sample arrived'})")


def cycle(st, hold, clear, clock=time.monotonic, out=print):
    """One try on the kiosk: raise, then clear. None when both passed, else why the try did not count."""
    st.begin()
    started = clock()
    why = watch(st, PROBE, hold + SAMPLE_ALLOWANCE_S, hold, clock, out)
    if why:
        st.stop()
        return why
    out(f"PASS {st.station}: notice named the probe in {clock() - started:.1f} s")
    st.stop()
    stopped = clock()
    why = watch(st, None, clear + SAMPLE_ALLOWANCE_S, clear, clock, out)
    if why:
        return why
    out(f"PASS {st.station}: notice cleared in {clock() - stopped:.1f} s")
    return None


def measure(st, hold, clear, clock=time.monotonic, out=print):
    """Quiet window, then a try, up to ATTEMPTS tries within QUIET_WAIT_S. NotMeasured when activity wins."""
    deadline = clock() + QUIET_WAIT_S
    # Release the kiosk while waiting. A notice at probe start costs time, never a measurement try.
    existing = object()

    def try_cycle():
        if st.core() or "High CPU while idle" in st.screen():
            return existing
        return cycle(st, hold, clear, clock, out)

    for _ in range(ATTEMPTS):
        pending = bool(st.core())
        while True:
            wait_quiet(st, deadline, clear, pending, clock, out)
            why = st.on_kiosk(try_cycle)
            if why is not existing:
                break
            pending = True
        if why is None:
            return
        out(f"{st.station}: {why}; waiting for a quiet window again")
    raise NotMeasured(f"activity voided the measurement in all {ATTEMPTS} tries")


class StationLink:
    """The station's probe over ssh, its core and its kiosk, for measure()."""

    def __init__(self, io):
        self.io, self.station = io, io.station
        self.driver, self.pending, self.lines = None, [], queue.Queue()
        argv = ["python3", "-I", "-c", REMOTE_PROBE, str(REMOTE_CAP_S)]
        if not io.local:
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", io.station, shlex.join(argv)]
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            try:
                self.lines.put(json.loads(line))
            except ValueError:
                continue
        self.lines.put(None)

    def _get(self, timeout):
        m = self.lines.get(timeout=timeout)
        if m is None:
            raise RuntimeError("the station probe ended")
        return m

    def start(self):
        try:
            first = self._get(15)
        except queue.Empty:
            raise RuntimeError("the probe did not read the station CPU policy") from None
        if isinstance(first, dict):
            raise RuntimeError(f"the station CPU policy or fresh sampler output is unavailable: {first.get('error')}")
        return first

    def poll(self):
        out, self.pending = self.pending, []
        try:
            if not out:
                out.append(self._get(POLL_S))
            while True:
                out.append(self._get(0))
        except queue.Empty:
            pass
        return out

    def send(self, cmd):
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()

    def begin(self):
        self.send("begin")

    def stop(self):
        self.send("stop")
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                m = self._get(max(0.1, end - time.monotonic()))
            except queue.Empty:
                break
            if m.get("stopped"):
                return
            self.pending.append(m)
        raise RuntimeError("the CPU probe did not stop cleanly")

    def core(self):
        return current(self.io).get("process")

    def screen(self):
        return self.driver.text()

    def on_kiosk(self, fn):
        def walk(driver):
            self.driver = driver
            try:
                return fn()
            finally:
                self.driver = None
        return aw.on_kiosk(self.io, walk)

    def close(self):
        if not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


def check(io):
    link = StationLink(io)
    try:
        hold, clear = link.start()
        measure(link, hold, clear)
    finally:
        link.close()


def main():
    import station_read
    import tempfile

    failed = unmeasured = False
    with tempfile.TemporaryDirectory(prefix="idle-cpu-walk.") as directory:
        for station in aw.RT_PAIR:
            io = aw.StationIO(station, directory, ctl=False, **station_read.install_of(aw, station))
            try:
                check(io)
            except NotMeasured as why:
                print(aw.mask(f"NOT MEASURED {station}: {why}"), flush=True)
                unmeasured = True
            except (aw.DriverError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                print(aw.mask(f"FAIL {station}: {error}"), file=sys.stderr, flush=True)
                failed = True
            finally:
                io.close()
    return 1 if failed else 2 if unmeasured else 0


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    sys.exit(main())
