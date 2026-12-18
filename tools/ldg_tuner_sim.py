#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ldg-tuner-sim: an LDG AT-200PC simulator for tools/ldg_tuner.py. docs/ldg-tuner.md.

No serial port is opened. SimLine stands where ldg_tuner.SerialLine stands (set_rts, write,
read, reset_input, close); behind it SimTuner answers the protocol as Alex gave it from the
manual (2026-11-25), in the same process.

Every write and every RTS edge is recorded with time.monotonic() in SimLine.events, and every
command the tuner saw in SimTuner.commands, with the RTS pulse that preceded it:
rts_high_s (RTS high, then low) and rts_low_s (RTS low, then the first byte).

The points the manual leaves open are behaviours, each switchable (BEHAVIOURS below), so the
driver can be tested against every reading. None of them is a claim about the real unit; each
is UNVERIFIED until the bench (docs/ldg-tuner.md section 9).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ldg_tuner as lt  # noqa: E402

SYNC = lt.SYNC

# Every behaviour and its default. The defaults are one reading of the manual, not a fact.
BEHAVIOURS = {
    # The RTS pulse (high >= 3 ms, then low >= 1 ms) must precede a command, or the command is
    # ignored. False: the tuner takes commands without it.
    "require_rts_pulse": True,
    # How replies come back. normal; silent (none: wrong levels or wiring); inverted (every
    # bit flipped: RS-232 into a TTL input or the reverse, UNVERIFIED); garbage_prefix (noise
    # bytes ahead of each frame); truncated (3 of 4 bytes); bad_sync (first byte not A5);
    # bad_type (a reply type the protocol does not have); out_of_range (L reply of 200).
    "reply_mode": "normal",
    # 64 (live off) is ignored: the tuner keeps sending 5/18/6 frames after every command.
    # (Numbers in these notes are decimal, as in ldg_tuner.OPS and REPLY.)
    # UNVERIFIED: whether live frames exist in this form.
    "ignore_live_off": False,
    # After a set (65, 66, 8, 9, 10, 11) the tuner echoes the new value (1, 2, 3, 4). The antenna
    # echo carries the manual's value: 0 for port 1, 1 for port 2 (manual p. 17).
    # UNVERIFIED: whether sets are acknowledged at all.
    "echo_sets": False,
    # Ahead of each accepted command's replies the tuner sends reply 0, "sent to indicate AT200PC
    # has woken up" (manual p. 17). Whether and when the unit sends it is UNVERIFIED.
    "announce_wake": False,
    # 59 and 58 are answered with reply 17 (auto status), 64 and 63 with reply 19 (live status).
    # The bench answered 59 with reply 17 (2026-12-03); 19 after 64 is UNVERIFIED.
    "status_replies": False,
    # A tune ends in: ok (09), no_rf (10 00), rf_lost (10 01), above (10 02), timeout (no reply).
    "tune_result": "ok",
    "tune_delay_s": 0.01,
    # 67 answers with the stored L, C and HiLo for that period, when it has a memory (else 07
    # with the period). recall_applies: 67 also switches the relays itself. UNVERIFIED both.
    "recall_applies": False,
    # Byte order of 16-bit values (fwd, ref, freq period). UNVERIFIED.
    "byte_order": "msb",
    # Seconds from a command to its reply.
    "reply_delay_s": 0.002,
    # Seconds after an accepted command during which the tuner is still acting on it and does not
    # see a wake: a command whose RTS pulse starts inside this window is ignored. 0: no such window.
    # The app note says the tuner acts on one command and then sleeps; how long that takes is
    # UNVERIFIED. Timing.settle is the driver's answer to it.
    "busy_s": 0.0,
    # Forward power the tuner reads, W (the 05 reply, as centi-watts): a carrier at the tuner.
    # At ldg_tuner.RF_ON_CW (1.00 W) or more rule 2 refuses relay commands; above 25 W rule 3 refuses a tune. For testing
    # the daemon out of process: serve --simulate --sim fwd_w=40.
    "fwd_w": 0.0,
    # Reflected power the tuner reads, W (the 18 reply), with no carrier timeline (SimTuner.rf).
    "ref_w": 0.0,
    # 40 (update setting data) is answered with the L, C, HiLo and antenna replies (1, 2, 3, 4),
    # as the manual reads (p. 14). UNVERIFIED: which frames the unit sends.
    "settings_replies": True,
    # What every antenna reply says: actual (the selected port); port2 (always port 2, as from a
    # tuner whose relay stuck); port2_on_settings (only 40's antenna reply says port 2).
    "antenna_report": "actual",
}
ANTENNA_REPORTS = ("actual", "port2", "port2_on_settings")

# Command and reply numbers: ldg_tuner's OPS and REPLY, the one table (decimal, the manual's
# numbers). tests/test_ldg_tuner.py pins that table to the manual.
O, R = lt.OPS, lt.REPLY
C_VERSION, C_BYPASS, C_AUTO_ON, C_AUTO_OFF = O["version"], O["bypass"], O["auto_on"], O["auto_off"]
C_MEMORY_TUNE, C_FULL_TUNE, C_STORE, C_THRESHOLD = O["memory_tune"], O["full_tune"], O["store"], O["swr_threshold_1_5"]
C_FWD, C_REF, C_SWR, C_LIVE_ON, C_LIVE_OFF = O["fwd"], O["ref"], O["swr"], O["live_on"], O["live_off"]
C_SET_L, C_SET_C, C_HIZ, C_LOZ, C_ANT1, C_ANT2 = O["set_l"], O["set_c"], O["hi_z"], O["lo_z"], O["ant1"], O["ant2"]
C_FREQ, C_STANDBY, C_ACTIVE, C_SETTINGS = O["freq"], O["standby"], O["active"], O["settings"]
R_L, R_C, R_HILO, R_ANT, R_FWD, R_SWR, R_FREQ = R["L"], R["C"], R["hilo"], R["antenna"], R["fwd"], R["swr"], R["freq"]
R_TUNE_OK, R_TUNE_FAIL, R_VERSION, R_STORE, R_REF = R["tune_ok"], R["tune_fail"], R["version"], R["store"], R["ref"]
R_WOKEN, R_AUTO, R_LIVE = R["woken"], R["auto"], R["live"]
# The antenna reply's parameter 1 for each port (manual p. 17): the inverse of ldg_tuner.ANTENNA_PORT.
ANT_REPLY = {port: p1 for p1, port in lt.ANTENNA_PORT.items()}

RTS_HIGH_MIN_S = 0.003
RTS_LOW_MIN_S = 0.001


class Carrier:
    """A fake PTT timeline: the forward and reflected power the tuner reads while a fake key is
    down. key() starts a carrier of fwd_w, with ref_w reflected (in bypass), for tone_s, after
    delay_s; unkey() ends it at once, unless stuck (an unkey that does not drop RF). After a
    successful tune (09), reflected power is tuned_ref_w. Thread-safe: the fake key's side calls
    key and unkey, the simulator reads."""

    def __init__(self, clock=time.monotonic):
        import threading
        self.clock = clock
        self._lock = threading.Lock()
        self.start = self.end = None
        self.fwd_w = self.ref_w = 0.0
        self.tuned_ref_w = 0.0
        self.tuned = False
        self.stuck = False
        self.unkeyed_at = None

    def key(self, fwd_w, ref_w=0.0, tone_s=5.0, delay_s=0.0, tuned_ref_w=0.0):
        with self._lock:
            now = self.clock()
            self.start, self.end = now + delay_s, now + delay_s + tone_s
            self.fwd_w, self.ref_w, self.tuned_ref_w, self.tuned = fwd_w, ref_w, tuned_ref_w, False

    def unkey(self):
        with self._lock:
            self.unkeyed_at = self.clock()
            if not self.stuck and self.end is not None:
                self.end = min(self.end, self.unkeyed_at)

    def release(self):
        """Ends a stuck carrier (the test's cleanup)."""
        with self._lock:
            self.stuck = False
            self.end = self.clock()

    def on(self, at=None):
        at = self.clock() if at is None else at
        with self._lock:
            return self.start is not None and self.start <= at < self.end

    def until(self):
        with self._lock:
            return self.end

    def power_cw(self):
        """(forward, reflected), centi-watts, now."""
        if not self.on():
            return 0, 0
        ref = self.tuned_ref_w if self.tuned else self.ref_w
        return int(round(self.fwd_w * 100)), int(round(ref * 100))


class SimTuner:
    """The tuner's state and its answers. Nothing here touches a device."""

    def __init__(self, **behaviour):
        unknown = set(behaviour) - set(BEHAVIOURS)
        if unknown:
            raise ValueError(f"unknown simulator behaviour: {sorted(unknown)}")
        self.b = dict(BEHAVIOURS, **behaviour)
        self.L, self.C, self.hilo, self.antenna = 0, 0, 1, 1
        self.bypass = True
        self.auto = True  # the unit's own state at power-up is UNVERIFIED; assume the worst
        self.live = True
        self.active = True
        self.version = (1, 2)
        fwd_w = self.b["fwd_w"]
        if type(fwd_w) not in (int, float) or not 0 <= fwd_w <= 655.35:
            raise ValueError("fwd_w is a number of watts, 0 to 655.35")
        ref_w = self.b["ref_w"]
        if type(ref_w) not in (int, float) or not 0 <= ref_w <= 655.35:
            raise ValueError("ref_w is a number of watts, 0 to 655.35")
        if self.b["antenna_report"] not in ANTENNA_REPORTS:
            raise ValueError(f"antenna_report is one of {ANTENNA_REPORTS}")
        self.fwd_cw, self.ref_cw, self.swr_raw = int(round(fwd_w * 100)), int(round(ref_w * 100)), (0, 0)
        self.rf = None  # a Carrier: forward and reflected power follow its timeline
        # The tuner's memories are per antenna port: port -> {period: (L, C, hilo)}. A store
        # writes the selected port's memory and 67 answers from it. UNVERIFIED: the manual is read
        # so; the bench confirms it (docs/ldg-tuner.md section 9).
        self.port_memories = {1: {}, 2: {}}
        self.tuned_to = None  # (L, C, hilo) a successful tune lands on
        self.tunes = []  # the antenna port selected at each tune command, in order
        self.period = None
        self.commands = []  # what the tuner saw: dicts, in order
        self.last_accepted_at = None  # monotonic s of the last accepted command
        self.stored = 0

    @property
    def memories(self):
        """The selected port's memories (period -> (L, C, hilo))."""
        return self.port_memories[self.antenna]

    def _u16(self, v):
        v = max(0, min(0xFFFF, int(v)))
        hi, lo = v >> 8, v & 0xFF
        return (hi, lo) if self.b["byte_order"] == "msb" else (lo, hi)

    def _from_u16(self, a, b):
        return (a << 8 | b) if self.b["byte_order"] == "msb" else (b << 8 | a)

    def power(self):
        """(forward, reflected, SWR raw) now: the Carrier's when there is one, else the fixed
        values. With a Carrier the 6 reply is the manual's 256 * rho^2 in parameter 2."""
        if self.rf is None:
            return self.fwd_cw, self.ref_cw, self.swr_raw
        f, r = self.rf.power_cw()
        p2 = min(255, int(round(256 * r / f))) if f > 0 else 0
        return f, r, (0, p2)

    def _ant(self, settings=False):
        mode = self.b["antenna_report"]
        if mode == "port2" or (mode == "port2_on_settings" and settings):
            return ANT_REPLY[2]
        return ANT_REPLY[self.antenna]

    def handle(self, cmd, p1, p2):
        """The reply frames, as (type, p1, p2, extra delay s), for one accepted command."""
        out = [(R_WOKEN, 0, 0, 0)] if self.b["announce_wake"] else []
        if cmd == C_VERSION:
            out.append((R_VERSION, *self.version, 0))
        elif cmd == C_BYPASS:
            self.bypass, self.L, self.C = True, 0, 0
        elif cmd in (C_AUTO_ON, C_AUTO_OFF):
            self.auto = cmd == C_AUTO_ON
            if self.b["status_replies"]:
                out.append((R_AUTO, int(self.auto), 0, 0))
        elif cmd == C_LIVE_ON:
            self.live = True
            if self.b["status_replies"]:
                out.append((R_LIVE, 1, 0, 0))
        elif cmd == C_LIVE_OFF:
            if not self.b["ignore_live_off"]:
                self.live = False
            if self.b["status_replies"]:
                out.append((R_LIVE, int(self.live), 0, 0))
        elif cmd in (C_MEMORY_TUNE, C_FULL_TUNE):
            self.tunes.append(self.antenna)
            r, d = self.b["tune_result"], self.b["tune_delay_s"]
            if self.rf is not None and r == "ok":
                now = time.monotonic()
                if not self.rf.on(now):
                    r = "no_rf"
                elif not self.rf.on(now + d):
                    r, d = "rf_lost", max(0.0, (self.rf.until() or now) - now)
                else:
                    self.rf.tuned = True
            if r == "ok":
                if self.tuned_to:
                    self.L, self.C, self.hilo = self.tuned_to
                self.bypass = False
                out.append((R_TUNE_OK, 0, 0, d))
            elif r in ("no_rf", "rf_lost", "above"):
                out.append((R_TUNE_FAIL, {"no_rf": 0, "rf_lost": 1, "above": 2}[r], 0, d))
        elif cmd == C_STORE:
            if self.period is not None:
                self.memories[self.period] = (self.L, self.C, self.hilo)
            self.stored += 1
            out.append((R_STORE, 0, 0, 0))
        elif cmd == C_FWD:
            out.append((R_FWD, *self._u16(self.power()[0]), 0))
        elif cmd == C_REF:
            out.append((R_REF, *self._u16(self.power()[1]), 0))
        elif cmd == C_SWR:
            out.append((R_SWR, *self.power()[2], 0))
        elif cmd == C_SETTINGS:
            if self.b["settings_replies"]:
                out += [(R_L, self.L, 0, 0), (R_C, self.C, 0, 0), (R_HILO, self.hilo, 0, 0),
                        (R_ANT, self._ant(settings=True), 0, 0)]
        elif cmd == C_SET_L:
            self.L, self.bypass = p1, False
            if self.b["echo_sets"]:
                out.append((R_L, p1, 0, 0))
        elif cmd == C_SET_C:
            self.C, self.bypass = p1, False
            if self.b["echo_sets"]:
                out.append((R_C, p1, 0, 0))
        elif cmd in (C_HIZ, C_LOZ):
            self.hilo = 1 if cmd == C_HIZ else 0
            if self.b["echo_sets"]:
                out.append((R_HILO, self.hilo, 0, 0))
        elif cmd in (C_ANT1, C_ANT2):
            self.antenna = 1 if cmd == C_ANT1 else 2
            if self.b["echo_sets"]:
                out.append((R_ANT, self._ant(), 0, 0))
        elif cmd == C_FREQ:
            self.period = self._from_u16(p1, p2)
            mem = self.memories.get(self.period)
            if mem:
                if self.b["recall_applies"]:
                    self.L, self.C, self.hilo = mem
                    self.bypass = False
                out += [(R_L, mem[0], 0, 0), (R_C, mem[1], 0, 0), (R_HILO, mem[2], 0, 0)]
            else:
                out.append((R_FREQ, p1, p2, 0))
        elif cmd == C_STANDBY:
            self.active = False
        elif cmd == C_ACTIVE:
            self.active = True
        if self.live and cmd != C_LIVE_ON:
            f, rf, sw = self.power()
            out += [(R_FWD, *self._u16(f), 0), (R_REF, *self._u16(rf), 0), (R_SWR, *sw, 0)]
        return out

    def encode(self, t, p1, p2):
        """One reply as bytes, after reply_mode has had its way with it."""
        mode = self.b["reply_mode"]
        f = bytes([SYNC, t, p1, p2])
        if mode == "silent":
            return b""
        if mode == "inverted":
            return bytes(x ^ 0xFF for x in f)
        if mode == "garbage_prefix":
            return b"\x00\x13\x37" + f
        if mode == "truncated":
            return f[:3]
        if mode == "bad_sync":
            return bytes([0x5A, t, p1, p2])
        if mode == "bad_type":
            return bytes([SYNC, 0x77, p1, p2])
        if mode == "out_of_range" and t == R_L:
            return bytes([SYNC, R_L, 200, 0])
        return f


class SimLine:
    """ldg_tuner's line interface, with SimTuner behind it. Records RTS edges and writes."""

    def __init__(self, tuner=None, **behaviour):
        self.tuner = tuner or SimTuner(**behaviour)
        self.events = []  # (monotonic s, "rts", level) or (monotonic s, "write", bytes)
        self._rx = []  # (ready at, byte)
        self._buf = b""
        self._rts = False
        self._rts_high_at = None
        self._rts_low_at = None
        self._pulse = None  # (high s, low s) of the last complete pulse, not yet used by a command
        self.closed = False

    # -- the line interface
    def set_rts(self, level):
        now = time.monotonic()
        level = bool(level)
        self.events.append((now, "rts", level))
        if level and not self._rts:
            self._rts_high_at, self._pulse = now, None
        elif not level and self._rts and self._rts_high_at is not None:
            self._rts_low_at = now
        self._rts = level

    def write(self, data):
        now = time.monotonic()
        data = bytes(data)
        self.events.append((now, "write", data))
        if self._buf == b"" and self._rts_low_at is not None and self._rts_high_at is not None \
                and not self._rts:
            self._pulse = (self._rts_low_at - self._rts_high_at, now - self._rts_low_at)
            self._rts_high_at = self._rts_low_at = None
        self._buf += data
        while len(self._buf) >= 4:
            frame, self._buf = self._buf[:4], self._buf[4:]
            self._take(frame, now)
        return len(data)

    def read(self, n, timeout):
        deadline = time.monotonic() + max(0.0, timeout)
        out = b""
        while True:
            now = time.monotonic()
            while self._rx and self._rx[0][0] <= now and len(out) < n:
                out += bytes([self._rx.pop(0)[1]])
            if len(out) >= n or now >= deadline:
                return out
            nxt = self._rx[0][0] if self._rx else deadline
            time.sleep(max(0.0, min(nxt, deadline) - now) + 0.0002)

    def reset_input(self):
        now = time.monotonic()
        self._rx = [x for x in self._rx if x[0] > now]

    def close(self):
        self.closed = True

    # -- the tuner side
    def _take(self, frame, now):
        t = self.tuner
        pulse, self._pulse = self._pulse, None
        rec = {"cmd": frame[1], "p1": frame[2], "p2": frame[3], "t": now,
               "rts_high_s": pulse[0] if pulse else None, "rts_low_s": pulse[1] if pulse else None,
               "accepted": False}
        t.commands.append(rec)
        if frame[0] != SYNC:
            return
        if t.b["require_rts_pulse"] and (pulse is None or pulse[0] < RTS_HIGH_MIN_S or pulse[1] < RTS_LOW_MIN_S):
            return
        if t.b["busy_s"] and t.last_accepted_at is not None and pulse is not None \
                and now - pulse[1] - pulse[0] - t.last_accepted_at < t.b["busy_s"]:
            rec["missed_wake"] = True  # the pulse came while the tuner was still busy
            return
        rec["accepted"] = True
        t.last_accepted_at = now
        at = now + t.b["reply_delay_s"]
        for typ, p1, p2, extra in t.handle(frame[1], frame[2], frame[3]):
            at += extra
            for b in t.encode(typ, p1, p2):
                self._rx.append((at, b))
        self._rx.sort(key=lambda x: x[0])

    # -- for tests
    def sent(self, accepted_only=False):
        """The command numbers the tuner saw, in order."""
        return [c["cmd"] for c in self.tuner.commands if c["accepted"] or not accepted_only]
