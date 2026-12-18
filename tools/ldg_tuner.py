#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ldg-tuner: driver and control daemon for the LDG AT-200PC antenna tuner on munin.
docs/ldg-tuner.md is the contract; this docstring summarises it.

  ldg_tuner.py serve [--conf FILE] [--simulate [--sim KEY=VALUE ...]]
                                  the daemon: the tuner's port and the JSON-lines control socket
  ldg_tuner.py check [--conf FILE]   configuration and port identity (sysfs). Opens nothing.
  ldg_tuner.py probe [--conf FILE]   the keyed probe's verdict. Opens nothing.
  ldg_tuner.py ctl [--socket PATH] CMD [JSON-ARGS]   one request to a running daemon

The tuner: DB-9, 9600 8N1, no flow control. Before every command RTS is held high 5 ms, then low
2 ms (the manual's minimum is 3 ms and 1 ms); after every command the driver waits Timing.settle
(default 50 ms) before anything else goes out, so each command gets its own wake. Frames are 4
bytes: A5, command, p1, p2 (unused = 0); replies use the same frame.

What this tool does, and nothing else:
  * Opens the tuner's port only, by a /dev/serial/by-id/ link whose sysfs USB vendor, product
    and serial match the configured ones, or, for an adapter with no USB serial, by a
    /dev/serial/by-path/ link whose sysfs vendor and product match and which shows no serial
    (check_tuner_port). A raw /dev/tty* path is refused,
    and so is the SCU-17 (USB 10c4:ea70) on either interface: its interface 01 keys the radio
    on RTS, and this tool pulses RTS before every command.
  * Never opens the SCU-17 CAT port. Whether the radio is keyed is read from /proc/locks,
    /proc/<pid>/cmdline and gale-key's status on its service socket (KeyedProbe), which open
    nothing on the port.
  * Every byte to the tuner goes through Tuner._send, THE ONLY WRITE. It accepts only the
    opcodes in ALLOWED with the parameters each takes (check_command), refuses 58 (auto tune
    on), 63 (live on), 52, 44 and 45 outright, runs the keyed check immediately before every
    relay command (RELAY_OPS), and sends 5 and 6 (tune) only from Tuner.tune with the TX gate open.
  * 40 (update setting data) is a read: the tuner sends its relays' state (Tuner.settings).
  * At every open: 59 (auto tune off), then 64 (live updates off), then 41 (version). Rule 1, 6.
  * A relay command (57, 65, 66, 8, 9, 10, 11, 67) is refused while the radio is keyed, or
    when that cannot be told. Rule 2.
  * Tune (5, 6) is a transmit event. It is refused while the TX gate is shut, and without
    confirm "Y". Rule 3. On a real port the daemon's gate is always shut, and a configuration
    with tx-unlocked = yes is refused: on hardware the gate opens only in
    tools/ldg_tune_walk.py's open_tx_gate, after the bench step's prepare passes with DUMMY LOAD
    confirmed (Alex, 2026-12-03). Only serve --simulate reads tx-unlocked.
  * Recall: 67 with the frequency's period, then 65, 66 and 8 or 9. Rule 4.
  * A failed tune sends 57 (bypass), under the rule 2 check, and reports why. Rule 5.
  * Meters are polled (60, 61, 62); live updates stay off. Rule 6.
  * Per-channel antennas: tuner_channel names the channel's ant_rx and ant_tx (default 1 each)
    and selects ant_rx, then recalls on it; tuner_pre_tx selects ant_tx and recalls before a
    transmit; tuner_post_tx goes back to ant_rx after it. All with RF off, under rule 2. With a
    channel named, a tune and a store are refused unless the tuner is on ant_tx (memories are
    per port). A tune is refused when the tuner reads more than 25 W forward just before it.
  * No frequency is logged or returned. The 67 frame's parameters are never logged.

Command and reply numbers here are decimal, as the AT-200PC operating manual lists them
(pp. 13-18) and as the MARS-ALE 2019 source and the bench agree (docs/ldg-tuner.md section 2).

UNVERIFIED, for the bench (every one is marked where it is used): RS-232 or TTL levels; the live
frame; the byte order of 16-bit values; the HiLo reply
value; whether sets are acknowledged; what 67 answers and whether it switches relays itself; the
tune timeouts; rounding of the 67 period.
"""
import argparse
import datetime
import json
import math
import os
import re
import socket
import socketserver
import stat
import sys
import threading
import time
import types

PROTOCOL = "ldg-tuner/1"  # the socket contract version (docs/ldg-tuner.md section 5)

# ---- the tuner protocol: the AT-200PC operating manual, pp. 13-18 (docs/ldg-tuner.md section 2) ----
SYNC = 0xA5  # the preamble, "always 165 decimal ($A5 hex)" (manual p. 13)
FRAME_LEN = 4
BAUD = 9600
# Command numbers, decimal as the manual lists them (its own example sends 67 as 0x43) and as the
# MARS-ALE 2019 source's ldg.h defines them. The bench agrees: 59 sent as 0x3B was answered with
# reply 17 (0x11), auto status.
OPS = types.MappingProxyType({
    "version": 41, "bypass": 57, "auto_on": 58, "auto_off": 59, "memory_tune": 5,
    "full_tune": 6, "store": 46, "swr_threshold_1_5": 52, "fwd": 60, "ref": 61, "swr": 62,
    "live_on": 63, "live_off": 64, "set_l": 65, "set_c": 66, "hi_z": 8, "lo_z": 9,
    "ant1": 10, "ant2": 11, "freq": 67, "standby": 44, "active": 45, "settings": 40})
OP_NAMES = types.MappingProxyType({v: k for k, v in OPS.items()})
# Replies, decimal, every response code the manual lists (pp. 17-18). They are a separate number
# space: commands and replies share numbers (ant1 and tune_fail are both 10, ant2 and version both
# 11, memory_tune and fwd both 5, full_tune and swr both 6). OPS is only ever written and REPLY only
# ever parsed, and nothing compares one with the other.
REPLY = types.MappingProxyType({
    "woken": 0, "L": 1, "C": 2, "hilo": 3, "antenna": 4, "fwd": 5, "swr": 6, "freq": 7,
    "tune_ok": 9, "tune_fail": 10, "version": 11, "clear_done": 12, "standby": 13, "active": 14,
    "store": 15, "threshold": 16, "auto": 17, "ref": 18, "live": 19})
REPLY_NAMES = types.MappingProxyType({v: k for k, v in REPLY.items()})
# Reply 0, "No operation ... Also sent to indicate AT200PC has woken up" (manual p. 17): never an
# answer to a command. The readers drop it without counting it.
WOKEN = REPLY["woken"]
# The antenna reply's parameter 1: "0 indicates port 1, 1 indicates port 2" (manual p. 17).
ANTENNA_PORT = types.MappingProxyType({0: 1, 1: 2})
LIVE_REPLIES = frozenset({REPLY["fwd"], REPLY["ref"], REPLY["swr"]})
TUNE_FAIL_REASONS = types.MappingProxyType({0: "no-rf", 1: "rf-lost", 2: "above-threshold"})
LC_MAX = 127
# relays.port_by: who sent the port the tuner is on. unknown: none sent since open (the
# power-up port is UNVERIFIED, question 15), or the tuner reported a port nobody here sent.
# recall: tuner_recall's memories-table fallback, with no port sent since open, selected the
# entry's port.
PORT_BY = ("channel", "pre_tx", "post_tx", "operator", "recall", "unknown")

# The allow-list: opcode -> parameter rule. Nothing else is ever written to the tuner.
_NONE, _LC, _PERIOD = "none", "0-127", "period"
ALLOWED = types.MappingProxyType({
    OPS["version"]: _NONE, OPS["bypass"]: _NONE, OPS["auto_off"]: _NONE,
    OPS["memory_tune"]: _NONE, OPS["full_tune"]: _NONE, OPS["store"]: _NONE,
    OPS["fwd"]: _NONE, OPS["ref"]: _NONE, OPS["swr"]: _NONE, OPS["live_off"]: _NONE,
    OPS["set_l"]: _LC, OPS["set_c"]: _LC, OPS["hi_z"]: _NONE, OPS["lo_z"]: _NONE,
    OPS["ant1"]: _NONE, OPS["ant2"]: _NONE, OPS["freq"]: _PERIOD, OPS["settings"]: _NONE})
# Never sent: auto tune on would let the tuner switch relays itself while keyed (rule 1); live on
# is rule 6; 52, 44 and 45 are not in the API.
NEVER = frozenset({OPS["auto_on"], OPS["live_on"], OPS["swr_threshold_1_5"], OPS["standby"], OPS["active"]})
# Commands that change (or, UNVERIFIED for 67, may change) relays: rule 2 applies to each.
RELAY_OPS = frozenset({OPS["bypass"], OPS["set_l"], OPS["set_c"], OPS["hi_z"], OPS["lo_z"], OPS["ant1"],
                       OPS["ant2"], OPS["freq"]})
TUNE_OPS = frozenset({OPS["memory_tune"], OPS["full_tune"]})
assert not (NEVER & set(ALLOWED))

# HF and 6 m, the AT-200PC's range (1.8 to 54 MHz).
FREQ_RANGE_HZ = (1_800_000, 54_000_000)
# RTS pulse before every command. The manual (p. 13): asserted for 3 ms, then de-asserted for 1 ms,
# before each command. MARS-ALE 2019 (ldg.cpp, ldg_send_message) holds 5 ms and 2 ms, which this
# copies: the margin covers a USB serial adapter's control-transfer delay on each RTS edge.
# time.sleep sleeps at least this long; the simulator records what was sent.
RTS_HIGH_S = 0.005
RTS_LOW_S = 0.002
# Power at or above this (centi-W) counts as RF on: rule 2's forward check before each relay command,
# and ldg_tuner_walk's step 4 idle check (forward and reflected). 1.00 W, Alex 2026-12-03: unkeyed, the
# Gangleri bench read up to 0.12 W reflected (docs/ldg-tuner.md section 3, rule 2).
RF_ON_CW = 100  # 1.00 W
MAX_TUNE_W = 25  # rule 3: 25 W max unless the FT-897D roll-back is confirmed; set by the keying side
# The least forward power a tune runs on (W): below it the tune walk counts no carrier, and sends no 6.
MIN_TUNE_W = 5
SCU17_USB = ("10c4", "ea70")
BY_ID = "/dev/serial/by-id/"
BY_PATH = "/dev/serial/by-path/"  # the adapter's physical USB socket, for one with no USB serial
SCU17_CAT_FIXED = "scu17-cat"  # tools/udev/99-greybeard-scu17-ports.rules: interface 00 by a fixed name
SCU17_CAT_NAME_RE = re.compile(r"^usb-Silicon_Labs_CP2105_[A-Za-z0-9_]*-if00-port0$")
# gale-key is a long-running service (docs/gale-tx.md): a live gale_key.py process is not a key.
# Its watchdog lives only around a key, so a live watchdog still counts as keyed.
GALE_KEY_NAMES = frozenset({"gale-key-watchdog"})
# The kernel's comm is cut to 15 characters: gale-key's PR_SET_NAME of its watchdog reads back so.
GALE_KEY_COMMS = frozenset(n[:15] for n in GALE_KEY_NAMES)
DEFAULT_GALE_KEY_SOCKET = "/run/gale-key/key.sock"  # gale-key's DEFAULT_SOCKET
GALE_KEY_STATUS_TIMEOUT_S = 1.0  # the service answers one request at a time: a key in progress waits


def gale_key_status(path, timeout=GALE_KEY_STATUS_TIMEOUT_S):
    """gale-key's {"cmd": "status"} reply (a dict), or None when the service does not answer in
    time or answers with anything but one JSON object. Opens only the service's socket."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(b'{"cmd": "status"}\n')
        buf = b""
        while b"\n" not in buf and len(buf) < 65536:
            d = s.recv(4096)
            if not d:
                break
            buf += d
        rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        return rep if isinstance(rep, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        s.close()
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_RX_ARGV = ("/usr/bin/python3", "-I",
                   os.path.expanduser("~/.local/lib/greybeard-ale/rx-sched/gale_rx.py"), "run")
MAX_LINE = 4096


class Timing:
    """Every wait, in seconds. UNVERIFIED: the tune timeouts and the quiet windows."""

    def __init__(self, **kw):
        self.reply = 0.5  # a reply that is expected
        self.quiet = 0.1  # after a command with no known reply: frames read, none required
        self.recall = 0.4  # after 67: L, C and HiLo frames, if the tuner has a memory
        self.memory_tune = 6.0
        self.full_tune = 20.0  # the tune walk sets it from the carrier's budget before each tune
        self.settings = 0.3  # after 40: the L, C, HiLo and antenna frames
        self.resync = 0.2  # quiet before a retry
        self.after_quiet = 0.05  # after a reply: anything here must be whole frames
        # After every command write, before the next RTS pulse. The tuner acts on one command and
        # goes back to sleep (MARS-ALE app note, 2006); a wake that arrives while it is still acting
        # can be missed. MARS-ALE waits 20 ms after each write; 50 ms adds room for a USB adapter.
        self.settle = 0.05
        self.bypass_wait = 5.0  # after a failed tune: how long 57 waits for RF off
        self.read_tries = 3
        for k, v in kw.items():
            if not hasattr(self, k):
                raise ValueError(f"no timing {k}")
            setattr(self, k, v)


class TunerError(Exception):
    """code is the socket error code (docs/ldg-tuner.md section 7). Never carries a frequency."""
    code = "failed"

    def __init__(self, reason, code=None):
        super().__init__(reason)
        if code:
            self.code = code


class Refused(TunerError):
    code = "refused"


class Timeout(TunerError):
    code = "timeout"


class Malformed(TunerError):
    code = "malformed"


# ---- frames ----------------------------------------------------------------------------------

def check_command(op, p1=0, p2=0):
    """The 4-byte frame when op and its parameters are in the allow-list; Refused otherwise."""
    for v in (op, p1, p2):
        if type(v) is not int or not 0 <= v <= 0xFF:
            raise Refused("a frame byte is an int 0-255", "refused-args")
    if op in NEVER:
        raise Refused(f"command {op} ({OP_NAMES.get(op, '?')}) is never sent", "refused-opcode")
    rule = ALLOWED.get(op)
    if rule is None:
        raise Refused(f"command {op} is not in the allow-list", "refused-opcode")
    if rule == _NONE and (p1 or p2):
        raise Refused(f"command {op} takes no parameters (both 0)", "refused-args")
    if rule == _LC and not (0 <= p1 <= LC_MAX and p2 == 0):
        raise Refused(f"command {op}: value 0-{LC_MAX}, p2 0", "refused-args")
    if rule == _PERIOD and not (p1 << 8 | p2):
        raise Refused("command 67: period 0", "refused-args")
    return bytes([SYNC, op, p1, p2])


def parse_reply(frame):
    """(type, p1, p2) of a 4-byte reply; Malformed when it is not one the protocol has."""
    if len(frame) != FRAME_LEN:
        raise Malformed(f"reply of {len(frame)} bytes, not 4")
    s, t, p1, p2 = frame
    if s != SYNC:
        raise Malformed("reply does not start with A5")
    if t not in REPLY_NAMES:
        raise Malformed(f"reply type {t} is not in the protocol")
    if t in (REPLY["L"], REPLY["C"]) and not (p1 <= LC_MAX and p2 == 0):
        raise Malformed(f"{REPLY_NAMES[t]} reply out of range")
    if t == REPLY["hilo"] and not (p1 in (0, 1) and p2 == 0):  # UNVERIFIED: 1 = Hi Z
        raise Malformed("HiLo reply out of range")
    if t == REPLY["antenna"] and not (p1 in ANTENNA_PORT and p2 == 0):  # 0 port 1, 1 port 2 (manual)
        raise Malformed("antenna reply out of range")
    if t in (REPLY["auto"], REPLY["live"]) and p1 not in (0, 1):
        raise Malformed(f"{REPLY_NAMES[t]} status reply out of range")
    if t == REPLY["threshold"] and not 0 <= p1 <= 6:
        raise Malformed("SWR threshold reply out of range")
    if t == REPLY["tune_fail"] and not (p1 in TUNE_FAIL_REASONS and p2 == 0):
        raise Malformed("tune-fail reason out of range")
    if t in (REPLY["tune_ok"], REPLY["store"]) and (p1 or p2):
        raise Malformed(f"{REPLY_NAMES[t]} reply carries nonzero parameters")
    return t, p1, p2


def u16(p1, p2):
    """A 16-bit reply value. UNVERIFIED: MSB first, as Alex gave it for 67."""
    return p1 << 8 | p2


def period_of(hz):
    """67's parameter: 20480 / MHz, rounded (UNVERIFIED: round or truncate), as (MSB, LSB)."""
    if type(hz) is not int or not FREQ_RANGE_HZ[0] <= hz <= FREQ_RANGE_HZ[1]:
        raise Refused("freq_hz is an integer from 1800000 to 54000000", "refused-args")
    p = int(round(20480e6 / hz))
    return p >> 8, p & 0xFF


def swr_from_reply(p1, p2):
    """SWR from the 6 reply, by the manual's formula (verified against the manual, p. 17):
    parameter 2 is 256 * rho^2, so rho = sqrt(p2 / 256) and SWR = (1 + rho) / (1 - rho).
    Parameter 1 is unused. None when rho is 1 or more."""
    g = math.sqrt(p2 / 256)
    return None if g >= 1 else round((1 + g) / (1 - g), 2)


def swr_from_fwd_ref(fwd_cw, ref_cw):
    """SWR from forward and reflected power; None when there is no forward power."""
    if not fwd_cw or fwd_cw <= 0:
        return None
    g = math.sqrt(min(ref_cw, fwd_cw) / fwd_cw)
    return None if g >= 1 else round((1 + g) / (1 - g), 2)


# ---- the keyed probe ---------------------------------------------------------------------------

def usb_identity(tty, sysfs="/sys"):
    """(idVendor, idProduct, bInterfaceNumber, serial) of a USB serial tty, from sysfs only."""
    d = os.path.realpath(os.path.join(sysfs, "class", "tty", tty, "device"))
    ifnum = None
    for _ in range(8):
        if not d or d == "/":
            break
        if ifnum is None and os.path.isfile(os.path.join(d, "bInterfaceNumber")):
            ifnum = _read1(os.path.join(d, "bInterfaceNumber"))
        if os.path.isfile(os.path.join(d, "idVendor")):
            return (_read1(os.path.join(d, "idVendor")), _read1(os.path.join(d, "idProduct")), ifnum,
                    _read1(os.path.join(d, "serial")))
        d = os.path.dirname(d)
    return None


def _read1(path):
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


class KeyedProbe:
    """Is the FT-897D keyed? (keyed, why). Opens nothing on the SCU-17: it stats the CAT port's
    by-id link, reads sysfs, /proc/locks and /proc/<pid>/{cmdline,comm}. docs/ldg-tuner.md
    section 4.

      * the CAT port is not the SCU-17's interface 00, or anything cannot be read: keyed
      * a gale-key-watchdog process is alive: keyed
      * gale-key's service does not answer its status on its socket, or answers anything but
        "keyed": false: keyed
      * a lock on the CAT port held by any program but gale-rx (its argv exactly rx_argv), or
        by a process that cannot be identified: keyed
      * otherwise (no lock, or gale-rx's): not keyed

    It relies on two things. gale-key alone asserts PTT, on the hardware line and on the station
    controller's order, and its status says when it is keyed. gale-rx, the station controller, is
    the only CAT writer, and no frame it writes keys the radio (tools/gale_rx.py check_frame, the
    Yaesu family's allow-list). So a lock on the CAT port held by anything else is a writer the
    station does not know, and it counts as keyed."""

    def __init__(self, cat_port, rx_argv=DEFAULT_RX_ARGV, proc="/proc", sysfs="/sys", by_id=BY_ID,
                 own_pid=None, gale_key_socket=DEFAULT_GALE_KEY_SOCKET, ask=None, dev="/dev"):
        self.cat_port = cat_port
        self.dev = dev
        self.gale_key_socket = gale_key_socket
        self.ask = ask or (lambda: gale_key_status(self.gale_key_socket))
        self.rx_argv = tuple(rx_argv)
        self.proc, self.sysfs, self.by_id = proc, sysfs, by_id
        self.own_pid = os.getpid() if own_pid is None else own_pid

    def check(self):
        try:
            return self._check()
        except Exception as e:  # noqa: BLE001 - anything unexpected: cannot tell, so keyed
            return True, f"keyed probe failed ({type(e).__name__}): treated as keyed"

    def _check(self):
        p = self.cat_port
        fixed = bool(p) and p == os.path.join(self.dev, SCU17_CAT_FIXED)
        if not fixed and (not p or not p.startswith(self.by_id) or "/" in p[len(self.by_id):]):
            return True, "cat-port is not the SCU-17's /dev/scu17-cat or by-id link: treated as keyed"
        if not fixed and not SCU17_CAT_NAME_RE.match(p[len(self.by_id):]):
            return True, "cat-port does not name the SCU-17's interface 00: treated as keyed"
        try:
            st = os.stat(p)
        except OSError:
            return True, "the SCU-17 CAT port is not there: treated as keyed"
        ident = usb_identity(os.path.basename(os.path.realpath(p)), self.sysfs)
        if ident is None or ident[:3] != (*SCU17_USB, "00"):
            return True, "sysfs does not show the SCU-17's interface 00 at cat-port: treated as keyed"
        try:
            with open(os.path.join(self.proc, "locks"), encoding="ascii") as f:
                locks = f.read().splitlines()
        except (OSError, UnicodeDecodeError):
            return True, "/proc/locks unreadable: treated as keyed"
        key = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        holders = []
        for ln in locks:
            tok = ln.split()
            dev = next((t for t in tok if re.fullmatch(r"[0-9a-f]+:[0-9a-f]+:[0-9]+", t)), None)
            if dev is None:
                return True, "/proc/locks has a line it cannot parse: treated as keyed"
            a, b, c = dev.split(":")
            if (int(a, 16), int(b, 16), int(c)) != key:
                continue
            i = tok.index(dev)
            try:
                holders.append(int(tok[i - 1]))
            except (ValueError, IndexError):
                return True, "a lock on the CAT port has no readable holder: treated as keyed"
        keyer = self._gale_key_alive() or self._gale_key_service()
        if keyer:
            return True, keyer
        for pid in holders:
            if pid <= 0:
                return True, "the CAT port's lock holder cannot be identified: treated as keyed"
            argv = self._argv(pid)
            if argv is None:
                return True, "the CAT port's lock holder cannot be read: treated as keyed"
            if tuple(argv) != self.rx_argv:
                return True, "the CAT port is held by a program other than gale-rx: treated as keyed"
        if holders:
            return False, "the CAT port is held by gale-rx (receive only)"
        return False, "the CAT port is free and gale-key is not keyed"

    def _argv(self, pid):
        try:
            with open(os.path.join(self.proc, str(pid), "cmdline"), "rb") as f:
                raw = f.read()
        except OSError:
            return None
        return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x] if raw else []

    def _gale_key_service(self):
        """A reason string unless gale-key's service answers its status with "keyed": false."""
        st = self.ask()
        if not isinstance(st, dict):
            return "gale-key's service does not answer its status: treated as keyed"
        if st.get("keyed") is not False:
            return "gale-key's service says it is keyed" if st.get("keyed") is True else \
                "gale-key's status does not say it is unkeyed: treated as keyed"
        return None

    def _gale_key_alive(self):
        """A reason string when gale-key's watchdog is alive; None otherwise."""
        try:
            pids = [n for n in os.listdir(self.proc) if n.isdigit()]
        except OSError:
            return "/proc unreadable: treated as keyed"
        for n in pids:
            if int(n) == self.own_pid:
                continue
            try:
                with open(os.path.join(self.proc, n, "cmdline"), "rb") as f:
                    raw = f.read()
                with open(os.path.join(self.proc, n, "comm"), "rb") as f:
                    comm = f.read().strip().decode("utf-8", "replace")
            except (FileNotFoundError, ProcessLookupError):
                continue  # gone since the listing
            except OSError:
                return f"process {n} cannot be read: treated as keyed"
            names = {os.path.basename(x.decode("utf-8", "replace")) for x in raw.split(b"\0") if x}
            if comm in GALE_KEY_COMMS or names & GALE_KEY_NAMES:
                return "gale-key's watchdog is running: keyed"
        return None


class TxGate:
    """Rule 3. On hardware, open only from the station's own gates: tools/ldg_tune_walk.py's
    open_tx_gate, after the bench step's prepare passes with DUMMY LOAD confirmed (Alex,
    2026-12-03). The daemon opens it only under serve --simulate, from tx-unlocked. Nothing in
    this tool writes the configuration, and the socket has no command that opens the gate."""

    def __init__(self, unlocked=False):
        self._unlocked = unlocked is True

    @property
    def unlocked(self):
        return self._unlocked

    def why(self):
        return ("TX is unlocked in the configuration" if self._unlocked else
                "TX is locked: transmit is pinned to gale-tx/WAV, and a tune is a transmit")


# ---- the tuner's port --------------------------------------------------------------------------

def check_tuner_port(path, vendor, product, serial, by_id=BY_ID, sysfs="/sys",
                     dev_re=r"/dev/tty(USB|ACM)[0-9]+", need_chr=True, by_path=BY_PATH):
    """path when it is the configured tuner adapter's link; Refused otherwise. Reads the name, the
    link and sysfs. Opens nothing.

    With usb-serial set: a by-id link carrying that serial (or a by-path link), and sysfs shows that
    serial. With no usb-serial (absent or empty): a by-path link only, pinning the physical USB
    socket, and sysfs must show no serial for the device; an adapter with one is pinned by serial."""
    if not path:
        raise Refused("no tuner port: set port in the configuration", "no-port")
    if path.startswith(by_id):
        name, kind = path[len(by_id):], "by-id"
    elif path.startswith(by_path):
        name, kind = path[len(by_path):], "by-path"
    else:
        raise Refused(f"the tuner port must be a {BY_ID} or {BY_PATH} link, never a raw device path",
                      "no-port")
    if not name or "/" in name:
        raise Refused(f"the tuner port is not a {kind} link", "no-port")
    serial = serial or None
    for what, v, rx in (("usb-vendor", vendor, r"[0-9a-f]{4}"), ("usb-product", product, r"[0-9a-f]{4}")):
        if not v or not re.fullmatch(rx, v):
            raise Refused(f"{what} is not set (or not valid) in the configuration", "no-port")
    if serial is not None and not re.fullmatch(r"[A-Za-z0-9]{4,32}", serial):
        raise Refused("usb-serial is not valid in the configuration", "no-port")
    if serial is None and kind == "by-id":
        raise Refused("usb-serial is not set in the configuration: a by-id port needs it. An adapter "
                      f"with no USB serial is pinned by its {BY_PATH} link", "no-port")
    if (vendor, product) == SCU17_USB:
        raise Refused("the tuner port is configured as the SCU-17 (10c4:ea70): refused, its "
                      "interface 01 keys the radio on RTS", "no-port")
    if kind == "by-id" and f"_{serial}-if" not in name and not name.endswith(f"_{serial}"):
        raise Refused("the tuner port's by-id name does not carry the configured serial", "no-port")
    target = os.path.realpath(path)
    if not re.fullmatch(dev_re, target):
        raise Refused("the tuner port does not resolve to a USB serial tty", "no-port")
    ident = usb_identity(os.path.basename(target), sysfs)
    if ident is None:
        raise Refused("the tuner port's tty has no USB device in sysfs", "no-port")
    if ident[:2] == SCU17_USB:
        raise Refused("sysfs shows the SCU-17 (10c4:ea70) at the tuner port: refused", "no-port")
    if ident[:2] != (vendor, product):
        raise Refused("sysfs shows another USB vendor or product than the configured ones", "no-port")
    if serial is None:
        if ident[3]:
            raise Refused("sysfs shows a USB serial for the tuner adapter: pin its port by serial (a "
                          f"{BY_ID} link and usb-serial), not by {BY_PATH}", "no-port")
    elif ident[3] != serial:
        raise Refused("sysfs shows another USB serial than the configured one", "no-port")
    try:
        st = os.stat(target)
    except OSError as e:
        raise Refused(f"the tuner port: {e.strerror}", "no-port")
    if need_chr and not stat.S_ISCHR(st.st_mode):
        raise Refused("the tuner port is not a character device", "no-port")
    return path


class SerialLine:
    """The tuner's port through pyserial: 9600 8N1, no flow control, RTS and DTR low before open,
    an exclusive lock. Built only by open_line(), after check_tuner_port()."""

    def __init__(self, path):
        import serial  # pyserial
        s = serial.Serial()
        s.port, s.baudrate = path, BAUD
        s.bytesize, s.parity, s.stopbits = serial.EIGHTBITS, serial.PARITY_NONE, serial.STOPBITS_ONE
        s.xonxoff = s.rtscts = s.dsrdtr = False
        s.rts = s.dtr = False
        s.timeout, s.write_timeout = 0.5, 0.5
        s.exclusive = True
        try:
            s.open()
        except (serial.SerialException, OSError, ValueError) as e:
            raise TunerError(f"tuner port open failed: {type(e).__name__}", "tuner-absent")
        self._s = s

    def set_rts(self, level):
        self._s.rts = bool(level)

    def write(self, data):
        n = self._s.write(data)
        self._s.flush()
        return n

    def read(self, n, timeout):
        self._s.timeout = timeout
        return self._s.read(n)

    def reset_input(self):
        self._s.reset_input_buffer()

    def close(self):
        self._s.close()


# ---- the driver ----------------------------------------------------------------------------

class Tuner:
    """One tuner on one line. Not thread-safe: the daemon serialises every call."""

    def __init__(self, line, probe, gate, timing=None, log=None, memories=None, sleep=time.sleep):
        self.__line = line
        self.probe = probe
        self.gate = gate
        self.t = timing or Timing()
        self.log = log or (lambda event, **kw: None)
        self.memories = memories or {}
        self._sleep = sleep
        self._tune_armed = False
        self.state = {
            "auto_tune": "unknown", "live": "unknown", "version": None,
            "relays": {"L": None, "C": None, "hilo": None, "antenna": None, "bypass": None, "source": "unknown",
                       "port_by": "unknown"},
            "meter": None, "last_tune": None, "live_frames_discarded": 0, "stray_frames": 0,
        }

    def close(self):
        try:
            self.__line.close()
        except Exception:  # noqa: BLE001
            pass

    # -- THE ONLY WRITE
    def _send(self, op, p1=0, p2=0):
        frame = check_command(op, p1, p2)
        if op in TUNE_OPS and not (self._tune_armed and self.gate.unlocked):
            raise Refused("tune is sent only by tune(), with the TX gate open", "refused-tx-locked")
        if op in RELAY_OPS:
            self._require_unkeyed(op)
        line = self.__line
        line.set_rts(True)
        self._sleep(RTS_HIGH_S)
        line.set_rts(False)
        self._sleep(RTS_LOW_S)
        try:
            n = line.write(frame)
        except Exception as e:  # noqa: BLE001
            raise TunerError(f"write failed: {type(e).__name__}", "io")
        if n != FRAME_LEN:
            raise TunerError("short write", "io")
        self._sleep(self.t.settle)
        self.log("sent", cmd=OP_NAMES[op])  # by name only: never the parameters (67 is a frequency)

    def _require_unkeyed(self, op):
        """Rule 2, immediately before each relay command: the tuner reads no forward power and
        the probe says the radio is not keyed. Either unknown: refused."""
        try:
            fwd = self._read_value(OPS["fwd"], REPLY["fwd"])
        except TunerError as e:
            raise Refused(f"RF state unknown (forward power not read: {e}); {OP_NAMES[op]} refused",
                          "refused-keyed")
        if fwd >= RF_ON_CW:
            raise Refused(f"the tuner reads forward power ({fwd / 100:.2f} W): RF is on; "
                          f"{OP_NAMES[op]} refused", "refused-keyed")
        keyed, why = self.probe.check()
        if keyed:
            raise Refused(f"{why}; {OP_NAMES[op]} refused", "refused-keyed")

    # -- reading
    def _read_frame(self, deadline):
        line = self.__line
        skipped = 0
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Timeout("no reply" + (" (bytes arrived but none was A5: check RS-232 or TTL levels, "
                                            "UNVERIFIED)" if skipped else ""))
            b = line.read(1, left)
            if not b:
                continue
            if b[0] == SYNC:
                break
            skipped += 1
            if skipped > 16:
                raise Malformed("16 bytes with no A5: no frame (check RS-232 or TTL levels, UNVERIFIED)")
        rest = line.read(3, max(0.0, deadline - time.monotonic()) + 0.05)
        if len(rest) != 3:
            raise Malformed(f"truncated reply ({1 + len(rest)} of 4 bytes)")
        if skipped:
            self.state["stray_frames"] += 1
        return parse_reply(bytes([SYNC]) + rest)

    def _note(self, t, p1, p2):
        """Apply an echo or a meter frame that arrived alongside."""
        r = self.state["relays"]
        if t == REPLY["L"]:
            r["L"] = p1
        elif t == REPLY["C"]:
            r["C"] = p1
        elif t == REPLY["hilo"]:
            r["hilo"] = "hi" if p1 else "lo"
        elif t == REPLY["antenna"]:
            port = ANTENNA_PORT[p1]
            if r["antenna"] != port:
                r["port_by"] = "unknown"  # the tuner reports a port nobody here sent
            r["antenna"] = port

    def _expect(self, types_, timeout):
        deadline = time.monotonic() + timeout
        while True:
            t, p1, p2 = self._read_frame(deadline)
            if t in types_:
                return t, p1, p2
            if t == WOKEN:
                continue
            if t in LIVE_REPLIES:
                self.state["live_frames_discarded"] += 1
            else:
                self.state["stray_frames"] += 1
                self._note(t, p1, p2)

    def _collect(self, window):
        """Every frame within window; none is required."""
        out = []
        deadline = time.monotonic() + window
        while True:
            try:
                f = self._read_frame(deadline)
            except Timeout:
                return out
            if f[0] == WOKEN:
                continue
            if f[0] in LIVE_REPLIES:
                self.state["live_frames_discarded"] += 1
            out.append(f)

    def _check_after(self):
        """After an expected reply: whatever follows within after_quiet must be whole, valid
        frames (a live frame, an echo). Anything else means the reply was misaligned, as gale-rx
        checks after the FT-897D's 03 (tools/gale_rx.py, CatPort._check_quiet): there is no
        checksum, so a truncated frame followed by another reads as a plausible value."""
        extra = self.__line.read(64, self.t.after_quiet)
        for i in range(0, len(extra), FRAME_LEN):
            chunk = extra[i:i + FRAME_LEN]
            try:
                f = parse_reply(chunk)
            except Malformed:
                raise Malformed("reply misaligned: bytes that are not a frame followed it")
            if f[0] == WOKEN:
                continue
            if f[0] in LIVE_REPLIES:
                self.state["live_frames_discarded"] += 1
            else:
                self.state["stray_frames"] += 1

    def _resync(self):
        self._sleep(self.t.resync)
        self.__line.reset_input()

    def _exchange(self, op, want, timeout=None):
        """A read-only command and its reply, tried read_tries times."""
        last = None
        for _ in range(self.t.read_tries):
            self.__line.reset_input()
            self._send(op)
            try:
                f = self._expect({want}, timeout or self.t.reply)
                self._check_after()
                return f
            except (Timeout, Malformed) as e:
                last = e
                self.log("retry", cmd=OP_NAMES[op], why=e.code)
                self._resync()
        raise last

    def _read_value(self, op, want):
        _, p1, p2 = self._exchange(op, want)
        return u16(p1, p2)

    # -- the operations
    def start(self):
        """Rules 1 and 6 at every open: 59 (auto tune off), 64 (live off), then 41 (version)."""
        self.__line.reset_input()
        self._send(OPS["auto_off"])
        self.state["auto_tune"] = "off-sent"
        self._send(OPS["live_off"])
        self.state["live"] = "off-sent"
        self._collect(self.t.quiet)
        self.__line.reset_input()
        return self.version()

    def version(self):
        _, p1, p2 = self._exchange(OPS["version"], REPLY["version"])
        self.state["version"] = [p1, p2]
        return [p1, p2]

    def poll(self):
        """Rule 6: forward, reflected and SWR by command."""
        fwd = self._read_value(OPS["fwd"], REPLY["fwd"])
        ref = self._read_value(OPS["ref"], REPLY["ref"])
        _, s1, s2 = self._exchange(OPS["swr"], REPLY["swr"])
        m = {"fwd_w": fwd / 100, "ref_w": ref / 100, "swr_raw": [s1, s2], "swr": swr_from_reply(s1, s2),
             "swr_from_fwd_ref": swr_from_fwd_ref(fwd, ref), "at": utc_text()}
        self.state["meter"] = m
        return m

    def settings(self):
        """40, a read: the tuner sends the state of all its tuning relays (manual p. 14). Every
        frame within Timing.settings is read and applied as an echo. Returns what came: L, C,
        hilo (None when absent) and antenna_ports, every antenna reply's port, in order.
        UNVERIFIED: which frames the unit sends for 40."""
        self.__line.reset_input()
        self._send(OPS["settings"])
        out = {"L": None, "C": None, "hilo": None, "antenna_ports": []}
        for t, p1, p2 in self._collect(self.t.settings):
            self._note(t, p1, p2)
            if t == REPLY["L"]:
                out["L"] = p1
            elif t == REPLY["C"]:
                out["C"] = p1
            elif t == REPLY["hilo"]:
                out["hilo"] = "hi" if p1 else "lo"
            elif t == REPLY["antenna"]:
                out["antenna_ports"].append(ANTENNA_PORT[p1])
        return out

    def _set_one(self, op, p1=0):
        self._send(op, p1)
        for f in self._collect(self.t.quiet):
            self._note(*f)

    def bypass(self):
        self._set_one(OPS["bypass"])
        self.state["relays"].update(L=0, C=0, bypass=True, source="set")  # UNVERIFIED: L and C zero

    def antenna(self, port, by="operator"):
        """10 or 11. by is who asked, for relays.port_by: PORT_BY's values."""
        if type(port) is not int or port not in (1, 2):
            raise Refused("port is 1 or 2", "refused-args")
        assert by in PORT_BY
        self._set_one(OPS["ant1"] if port == 1 else OPS["ant2"])
        self.state["relays"].update(antenna=port, source="set", port_by=by)

    def set_relays(self, L, C, hilo):
        for name, v in (("L", L), ("C", C)):
            if type(v) is not int or not 0 <= v <= LC_MAX:
                raise Refused(f"{name} is an integer 0-{LC_MAX}", "refused-args")
        if hilo not in ("hi", "lo"):
            raise Refused('hilo is "hi" or "lo"', "refused-args")
        r = self.state["relays"]
        self._set_one(OPS["set_l"], L)
        r.update(L=L, bypass=False, source="set")
        self._set_one(OPS["set_c"], C)
        r.update(C=C)
        self._set_one(OPS["hi_z"] if hilo == "hi" else OPS["lo_z"])
        r.update(hilo=hilo)

    def recall(self, freq_hz):
        """Rule 4: 67 for the frequency, then 65, 66 and 8 or 9 from the tuner's answer, else
        from the memories table (P3). Nothing changes when neither has the frequency.

        Memories are per antenna port, in the tuner and in the table. The tuner answers 67 from
        the port it is on. The table is looked up for the port last sent (relays.antenna). When
        no port has been sent since open, the table's entry for port 1, else port 2, is used,
        and its port is selected first, so the L and C go on the port they were stored for."""
        p1, p2 = period_of(freq_hz)
        self._send(OPS["freq"], p1, p2)
        got = {}
        for t, a, _ in self._collect(self.t.recall):
            if t in (REPLY["L"], REPLY["C"], REPLY["hilo"]):
                got[REPLY_NAMES[t]] = a
        if len(got) == 3:
            src, L, C, hilo = "tuner", got["L"], got["C"], "hi" if got["hilo"] else "lo"
        else:
            port = self.state["relays"]["antenna"]
            ports = (port,) if port in (1, 2) else (1, 2)
            mem = next((self.memories[(freq_hz, p)] for p in ports if (freq_hz, p) in self.memories), None)
            if not mem:
                self.log("recall", source="none")
                return {"source": "none", "applied": False}
            src, L, C, hilo = "memories", mem["L"], mem["C"], mem["hilo"]
            if port not in (1, 2):
                self.antenna(mem["antenna"], by="recall")
        self.set_relays(L, C, hilo)
        self.log("recall", source=src)
        return {"source": src, "applied": True, "L": L, "C": C, "hilo": hilo}

    def select_and_recall(self, port, freq_hz, by):
        """A channel's antenna: the port (10 or 11), then the recall on that port. Each relay
        command under rule 2. Returns (switched, the recall's result)."""
        switched = self.state["relays"]["antenna"] != port
        if switched:
            self.antenna(port, by)
        return switched, self.recall(freq_hz)

    def store(self):
        self._exchange(OPS["store"], REPLY["store"])
        return {"stored": True}

    def tune(self, kind, bypass_on_fail=True):
        """Rule 3 and rule 5. The caller (the daemon) has checked confirm "Y". bypass_on_fail
        False: a failed tune sends no 57 here; the caller (the tune walk) sends it after the unkey,
        once PTT-off is confirmed."""
        if kind not in ("memory", "full"):
            raise Refused('kind is "memory" or "full"', "refused-args")
        if not self.gate.unlocked:
            raise Refused(self.gate.why(), "refused-tx-locked")
        op = OPS["memory_tune"] if kind == "memory" else OPS["full_tune"]
        self._require_tune_power()
        self.__line.reset_input()
        self._tune_armed = True
        try:
            self._send(op)
        finally:
            self._tune_armed = False
        timeout = self.t.memory_tune if kind == "memory" else self.t.full_tune
        try:
            t, p1, _ = self._expect({REPLY["tune_ok"], REPLY["tune_fail"]}, timeout)
            self._check_after()
            reason = None if t == REPLY["tune_ok"] else TUNE_FAIL_REASONS[p1]
        except Timeout:
            reason = "timeout"
        except Malformed:
            reason = "malformed-reply"
        res = {"kind": kind, "ok": reason is None, "reason": reason, "at": utc_text()}
        if reason is not None and bypass_on_fail:
            res["bypass"] = self._bypass_after_fail()
        self.state["last_tune"] = res
        self.log("tune", kind=kind, ok=res["ok"], reason=reason, bypass=res.get("bypass"))
        return res

    def _require_tune_power(self):
        """Rule 3's 25 W cap, as far as the tune path can see power: the tuner's own forward
        power read (60) immediately before the tune frame. Above MAX_TUNE_W, or not read: the
        tune is refused and nothing is sent. The carrier is the keying side's, and its power is
        set there; this read is the tuner's check of it, not a substitute (section 5.7). A
        carrier that rises after this read is not seen. UNVERIFIED: the 05 reply's scale and
        byte order (section 9)."""
        try:
            fwd = self._read_value(OPS["fwd"], REPLY["fwd"])
        except TunerError as e:
            raise Refused(f"forward power not read ({e}): the 25 W cap cannot be checked; tune refused",
                          "refused-power")
        if fwd > MAX_TUNE_W * 100:
            raise Refused(f"the tuner reads {fwd / 100:.2f} W forward: a tune runs at {MAX_TUNE_W} W or less "
                          "(FT-897D roll-back unconfirmed); tune refused", "refused-power")

    def _bypass_after_fail(self):
        """Rule 5 under rule 2: 57 once RF is off, waiting up to bypass_wait."""
        deadline = time.monotonic() + self.t.bypass_wait
        why = None
        while True:
            try:
                self.bypass()
                return "sent"
            except Refused as e:
                why = str(e)
            except TunerError as e:
                return f"failed: {e}"
            if time.monotonic() >= deadline:
                return f"refused: {why}"
            self._sleep(0.25)


# ---- logging and configuration -------------------------------------------------------------------

def utc_text(t=None):
    t = t or datetime.datetime.now(datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class Log:
    """JSON lines, and stderr. Never given a frequency."""

    def __init__(self, path=None, quiet=False):
        self.path, self.quiet = path, quiet
        self._lock = threading.Lock()

    def __call__(self, event, **kw):
        rec = {"utc": utc_text(), "event": event, **kw}
        line = json.dumps(rec)
        with self._lock:
            if not self.quiet:
                try:
                    print(f"ldg-tuner: {line}", file=sys.stderr, flush=True)
                except (OSError, ValueError):
                    pass
            if self.path:
                try:
                    os.makedirs(os.path.dirname(self.path), exist_ok=True)
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass


def read_kv(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.split("#", 1)[0].strip()
            if not ln:
                continue
            k, sep, v = ln.partition("=")
            if not sep:
                raise ValueError("not 'key = value'")
            out[k.strip().lower()] = v.strip()
    return out


CONF_KEYS = ("port", "usb-vendor", "usb-product", "usb-serial", "cat-port", "rx-argv", "tx-unlocked",
             "socket", "log", "memories", "poll-s", "gale-key-socket")


def default_socket():
    run = os.environ.get("XDG_RUNTIME_DIR") or os.path.join(REPO, "local", "tuner")
    return os.path.join(run, "ldg-tuner", "control.sock")


def load_conf(path):
    conf = {"tx-unlocked": "no", "poll-s": "2", "socket": default_socket(),
            "log": os.path.join(REPO, "local", "tuner", "ldg-tuner.jsonl"),
            "memories": os.path.join(REPO, "local", "tuner", "memories.json")}
    if path and os.path.exists(path):
        kv = read_kv(path)
        bad = set(kv) - set(CONF_KEYS)
        if bad:
            raise Refused(f"unknown configuration keys: {sorted(bad)}", "bad-config")
        conf.update(kv)
    if conf["tx-unlocked"] not in ("yes", "no"):
        raise Refused("tx-unlocked is yes or no", "bad-config")
    return conf


def rx_argv(conf):
    """gale-rx's exact argv as its unit runs it: a JSON list of strings in the configuration."""
    v = conf.get("rx-argv")
    if not v:
        return DEFAULT_RX_ARGV
    try:
        a = json.loads(v)
    except ValueError:
        a = None
    if not (isinstance(a, list) and a and all(isinstance(x, str) and x for x in a)):
        raise Refused("rx-argv is a JSON list of strings", "bad-config")
    return tuple(a)


def load_memories(path):
    """The P3 table: {"channels": [{"name", "freq_hz", "L", "C", "hilo", "antenna"}]}, private,
    not yet populated. "antenna" is the port the L and C were stored on (memories are per port);
    an entry without it is port 1. Returns {(freq_hz, port): entry}; a missing file is an empty
    table. An entry with a value out of range, or an antenna other than 1 or 2, is ignored."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {}
    out = {}
    for e in doc.get("channels", []):
        port = e.get("antenna", 1)
        if (type(e.get("freq_hz")) is int and type(e.get("L")) is int and type(e.get("C")) is int
                and 0 <= e["L"] <= LC_MAX and 0 <= e["C"] <= LC_MAX and e.get("hilo") in ("hi", "lo")
                and type(port) is int and port in (1, 2)):
            out[(e["freq_hz"], port)] = dict(e, antenna=port)
    return out


# ---- the daemon ----------------------------------------------------------------------------------

# Each command's arguments: name -> type. Exactly these keys, plus any of OPTIONAL_ARGS, no others.
COMMANDS = types.MappingProxyType({
    "tuner_status": {}, "tuner_recall": {"freq_hz": int}, "tuner_bypass": {},
    "tuner_antenna": {"port": int}, "tuner_set": {"L": int, "C": int, "hilo": str},
    "tuner_tune": {"kind": str, "confirm": str}, "tuner_store": {},
    "tuner_channel": {"freq_hz": int}, "tuner_pre_tx": {}, "tuner_post_tx": {}})
# Optional arguments and their defaults. A channel record without ant_rx and ant_tx (a table
# from before per-channel antennas) is antenna 1 for both.
OPTIONAL_ARGS = types.MappingProxyType({
    "tuner_channel": {"ant_rx": (int, 1), "ant_tx": (int, 1)}})
# The contract's revision inside ldg-tuner/1: 1 is P0's seven commands; 2 adds tuner_channel,
# tuner_pre_tx, tuner_post_tx, the status block's channel, and the refused-antenna,
# refused-power and refused-no-channel codes; 3 adds relays.port_by and the channel's
# post_tx_pending and post_tx_pending_since. Every change from 1 is compatible (section 5.2).
CONTRACT_REV = 3
# Commands that move the relays outside the channel's own sequence: after one, the next
# tuner_pre_tx or tuner_post_tx recalls again, whatever port the tuner is on.
MANUAL_RELAY_CMDS = frozenset({"tuner_recall", "tuner_bypass", "tuner_antenna", "tuner_set"})


class Daemon:
    """The tuner behind a JSON-lines socket. One lock serialises every tuner exchange."""

    def __init__(self, conf, open_line, probe, log, timing=None, simulate=False):
        """simulate True only for serve --simulate (the simulator's line): the one case where
        tx-unlocked opens the gate. A real port's gate is always shut."""
        self.conf = conf
        self.open_line = open_line
        self.probe = probe
        self.log = log
        self.timing = timing or Timing()
        self.gate = TxGate(simulate is True and conf.get("tx-unlocked") == "yes")
        self.lock = threading.Lock()
        self.tuner = None
        self.port_state, self.port_error = "closed", None
        self.last_error = None
        self.busy = None
        # The channel the core last named (tuner_channel): freq_hz (never reported or logged),
        # ant_rx, ant_tx, and recalled_on, the port whose recall for this channel last applied
        # (None until one has). Kept across a reconnect; None until the first tuner_channel.
        self.channel = None
        self._stop = threading.Event()

    def connect(self):
        """Open the line and run start(); on failure the daemon serves with tuner absent. A line
        already open is closed first: its exclusive lock would refuse the new open."""
        if self.tuner is not None:
            self.tuner.close()
            self.tuner = None
        try:
            line = self.open_line()
        except TunerError as e:
            self.port_state, self.port_error = "absent", str(e)
            return False
        try:
            mem = load_memories(self.conf["memories"])
        except (OSError, ValueError):
            mem = {}
        t = Tuner(line, self.probe, self.gate, self.timing, self.log, mem)
        try:
            t.start()
        except TunerError as e:
            self.port_state, self.port_error = "no-answer", str(e)
            self.tuner = t  # the port is open; 59 and 64 were sent
            return False
        self.tuner, self.port_state, self.port_error = t, "ok", None
        self.log("connected", version=t.state["version"])
        return True

    def status(self):
        keyed, why = self.probe.check()
        st = self.tuner.state if self.tuner else {}
        ch = self.channel
        return {
            "protocol": PROTOCOL, "contract_rev": CONTRACT_REV,
            "channel": None if ch is None else {"ant_rx": ch["ant_rx"], "ant_tx": ch["ant_tx"],
                                                "recalled_on": ch["recalled_on"],
                                                "post_tx_pending": ch["post_tx_pending"],
                                                "post_tx_pending_since": ch["post_tx_pending_since"]},
            "present": self.port_state == "ok",
            "port": self.port_state, "port_error": self.port_error,
            "version": st.get("version"),
            "auto_tune": st.get("auto_tune", "unknown"), "live": st.get("live", "unknown"),
            "keyed": keyed, "keyed_why": why,
            "tx_locked": not self.gate.unlocked, "tx_why": self.gate.why(),
            "relays": dict(st.get("relays") or {}), "meter": st.get("meter"),
            "last_tune": st.get("last_tune"), "last_error": self.last_error, "busy": self.busy,
            "live_frames_discarded": st.get("live_frames_discarded", 0),
            "stray_frames": st.get("stray_frames", 0),
            "unverified": UNVERIFIED,
        }

    def handle_line(self, raw):
        """One request line (bytes) to one reply dict."""
        rid, req = None, None
        try:
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise Refused("the request is not one JSON object in UTF-8", "bad-request")
            if not isinstance(req, dict):
                raise Refused("the request is not a JSON object", "bad-request")
            rid = req.get("id")
            if rid is not None and not (isinstance(rid, str) and len(rid) <= 64 or
                                        type(rid) is int and abs(rid) < 2 ** 53):
                rid = None
                raise Refused("id is a string of at most 64 characters or an integer", "bad-request")
            extra = set(req) - {"id", "cmd", "args"}
            if extra:
                raise Refused(f"unknown request keys: {sorted(extra)}", "bad-request")
            cmd = req.get("cmd")
            if cmd not in COMMANDS:
                raise Refused("unknown cmd", "unknown-cmd")
            args = req.get("args", {})
            if not isinstance(args, dict):
                raise Refused("args is an object", "bad-request")
            spec, opt = COMMANDS[cmd], OPTIONAL_ARGS.get(cmd, {})
            if not set(spec) <= set(args) <= set(spec) | set(opt):
                raise Refused(f"{cmd} takes exactly: {sorted(spec) or 'no arguments'}"
                              + (f", and optionally {sorted(opt)}" if opt else ""), "refused-args")
            for k, ty in list(spec.items()) + [(k, v[0]) for k, v in opt.items() if k in args]:
                if type(args[k]) is not ty:
                    raise Refused(f"{k} must be {ty.__name__}", "refused-args")
            args = dict({k: v[1] for k, v in opt.items()}, **args)
            result = self.dispatch(cmd, args)
            return {"protocol": PROTOCOL, "id": rid, "ok": True, "cmd": cmd, "result": result,
                    "tuner": self.status()}
        except TunerError as e:
            code = e.code
            if code not in ("bad-request", "unknown-cmd", "refused-args"):
                self.last_error = {"code": code, "reason": str(e), "at": utc_text()}
            self.log("error", code=code)
            return {"protocol": PROTOCOL, "id": rid, "ok": False,
                    "cmd": req.get("cmd") if isinstance(req, dict) else None,
                    "error": {"code": code, "reason": str(e)}, "tuner": self.status()}
        except Exception as e:  # noqa: BLE001 - a defect here must not drop the connection silently
            self.last_error = {"code": "internal", "reason": type(e).__name__, "at": utc_text()}
            self.log("error", code="internal", why=type(e).__name__)
            return {"protocol": PROTOCOL, "id": rid, "ok": False,
                    "cmd": req.get("cmd") if isinstance(req, dict) else None,
                    "error": {"code": "internal", "reason": f"internal error ({type(e).__name__})"},
                    "tuner": self.status()}

    def dispatch(self, cmd, a):
        """_dispatch, with the post-TX bookkeeping: a tuner_post_tx that does not complete leaves
        the return to ant_rx owed (channel.post_tx_pending, since its first try), until a
        tuner_post_tx or tuner_channel completes and the receive port is selected."""
        try:
            r = self._dispatch(cmd, a)
        except TunerError:
            if cmd == "tuner_post_tx" and self.channel is not None and not self.channel["post_tx_pending"]:
                self.channel.update(post_tx_pending=True, post_tx_pending_since=utc_text())
            raise
        if cmd in ("tuner_post_tx", "tuner_channel") and self.channel is not None:
            self.channel.update(post_tx_pending=False, post_tx_pending_since=None)
        return r

    def _dispatch(self, cmd, a):
        if cmd == "tuner_status":
            return {}
        if cmd == "tuner_tune":
            if a["confirm"] != "Y":
                raise Refused('tuner_tune needs confirm "Y" (the operator\'s keyboard y)', "refused-confirm")
            if a["kind"] not in ("memory", "full"):
                raise Refused('kind is "memory" or "full"', "refused-args")
            if not self.gate.unlocked:
                raise Refused(self.gate.why(), "refused-tx-locked")
        if cmd == "tuner_channel":
            period_of(a["freq_hz"])  # the range check, before anything is kept
            for k in ("ant_rx", "ant_tx"):
                if a[k] not in (1, 2):
                    raise Refused(f"{k} is 1 or 2", "refused-args")
        if cmd in ("tuner_pre_tx", "tuner_post_tx") and self.channel is None:
            raise Refused(f"{cmd} needs a channel: send tuner_channel first", "refused-no-channel")
        if not self.lock.acquire(timeout=self.timing.full_tune + 5):
            raise TunerError("the tuner is busy with another request", "busy")
        try:
            if cmd == "tuner_channel":
                # Kept before any I/O: a refused or failed switch leaves the channel known, and the
                # next tuner_pre_tx or tuner_post_tx selects and recalls for it.
                old = self.channel or {}
                self.channel = {"freq_hz": a["freq_hz"], "ant_rx": a["ant_rx"], "ant_tx": a["ant_tx"],
                                "recalled_on": None,
                                # A post-TX return still owed stays owed until a receive port is selected.
                                "post_tx_pending": old.get("post_tx_pending", False),
                                "post_tx_pending_since": old.get("post_tx_pending_since")}
                self.log("channel", ant_rx=a["ant_rx"], ant_tx=a["ant_tx"])  # never the frequency
            elif cmd in MANUAL_RELAY_CMDS and self.channel is not None:
                self.channel["recalled_on"] = None
            if self.tuner is None or self.port_state != "ok":
                if not self.connect():
                    raise TunerError(f"the tuner is absent ({self.port_error})", "tuner-absent")
            t = self.tuner
            self.busy = cmd
            try:
                if cmd in ("tuner_channel", "tuner_pre_tx", "tuner_post_tx"):
                    return self._channel_port(t, "ant_tx" if cmd == "tuner_pre_tx" else "ant_rx", cmd[6:])
                if cmd in ("tuner_tune", "tuner_store"):
                    self._require_ant_tx(t, cmd)
                if cmd == "tuner_recall":
                    return t.recall(a["freq_hz"])
                if cmd == "tuner_bypass":
                    t.bypass()
                    return {"bypass": True}
                if cmd == "tuner_antenna":
                    t.antenna(a["port"])
                    return {"antenna": a["port"]}
                if cmd == "tuner_set":
                    t.set_relays(a["L"], a["C"], a["hilo"])
                    return {"L": a["L"], "C": a["C"], "hilo": a["hilo"]}
                if cmd == "tuner_store":
                    return t.store()
                if cmd == "tuner_tune":
                    r = t.tune(a["kind"])
                    if not r["ok"]:
                        if self.channel is not None:
                            self.channel["recalled_on"] = None  # the bypass moved the relays
                        raise TunerError(f"tune failed: {r['reason']}; bypass {r['bypass']}", "tune-failed")
                    return r
            except TunerError as e:
                if e.code in ("timeout", "malformed", "io"):
                    self.port_state = "no-answer" if e.code != "io" else "absent"
                    self.port_error = str(e)
                raise
            finally:
                self.busy = None
        finally:
            self.lock.release()

    def _channel_port(self, t, role, by):
        """The channel's ant_rx or ant_tx, with RF off: 10 or 11 when the tuner is on another port,
        then the recall on that port, unless this channel's recall already applied there. Every
        relay command is under rule 2, so while keyed or reading RF the reply is refused-keyed
        and the port is not switched. The caller holds the lock."""
        ch = self.channel
        port = ch[role]
        if t.state["relays"]["antenna"] == port and ch["recalled_on"] == port:
            return {"antenna": port, "role": role, "switched": False, "recall": None}
        ch["recalled_on"] = None
        switched, rec = t.select_and_recall(port, ch["freq_hz"], by)
        ch["recalled_on"] = port
        if by == "pre_tx":
            # The tuner was already on ant_tx (put there by someone else) and only the recall ran:
            # the core's pre-TX step owns the port for this transmit now.
            t.state["relays"]["port_by"] = "pre_tx"
        self.log("antenna", role=role, port=port, switched=switched, source=rec["source"])
        return {"antenna": port, "role": role, "switched": switched, "recall": rec}

    def _require_ant_tx(self, t, cmd):
        """A tune and a store go on the channel's ant_tx: the tuner's memories are per port. With
        no channel named, P0's behaviour: the port the tuner is on."""
        ch = self.channel
        if ch is None:
            return
        on = t.state["relays"]["antenna"]
        if on != ch["ant_tx"]:
            raise Refused(f"{cmd[6:]} goes on the channel's ant_tx ({ch['ant_tx']}), and the tuner is on "
                          f"antenna {on if on else 'unknown'}: send tuner_pre_tx with RF off first",
                          "refused-antenna")

    def poll_loop(self, every_s):
        """Rule 6: 60, 61, 62 every every_s; reconnects an absent tuner every 10 polls."""
        n = 0
        while not self._stop.wait(every_s):
            if not self.lock.acquire(blocking=False):
                continue
            try:
                if self.port_state != "ok":
                    n += 1
                    if n % 10 == 1:
                        self.connect()
                    continue
                try:
                    self.tuner.poll()
                except TunerError as e:
                    self.last_error = {"code": e.code, "reason": str(e), "at": utc_text()}
            finally:
                self.lock.release()

    def stop(self):
        self._stop.set()


UNVERIFIED = ("RS-232 or TTL levels",
              "live frame form", "16-bit byte order (MSB first)", "HiLo reply 1 = hi",
              "set commands acknowledged or not", "67 reply and whether 67 switches relays",
              "tune timeouts", "67 period rounding", "bypass leaves L and C at 0")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        d = self.server.daemon_obj
        while True:
            raw = self.rfile.readline(MAX_LINE + 1)
            if not raw:
                return
            if len(raw) > MAX_LINE or not raw.endswith(b"\n"):
                rep = {"protocol": PROTOCOL, "id": None, "ok": False, "cmd": None,
                       "error": {"code": "bad-request", "reason": f"a request line is at most {MAX_LINE} bytes"},
                       "tuner": d.status()}
                self._reply(rep)
                return
            if not raw.strip():
                continue
            self._reply(d.handle_line(raw.rstrip(b"\r\n")))

    def _reply(self, rep):
        try:
            self.wfile.write(json.dumps(rep, separators=(",", ":")).encode("utf-8") + b"\n")
            self.wfile.flush()
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


def serve_socket(daemon, path):
    """The control socket: its directory made 0700, the socket 0600. Returns the server."""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    if os.path.exists(path):
        try:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(0.5)
            c.connect(path)
            c.close()
            raise Refused("another ldg-tuner is serving that socket", "busy")
        except OSError:
            os.unlink(path)  # a stale socket from a dead daemon
    old = os.umask(0o177)
    try:
        srv = Server(path, _Handler)
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    srv.daemon_obj = daemon
    return srv


def request(path, cmd, args=None, rid=1, timeout=30.0):
    """One request to a running daemon; the reply dict."""
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(timeout)
    try:
        c.connect(path)
        c.sendall(json.dumps({"id": rid, "cmd": cmd, "args": args or {}}).encode("utf-8") + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            got = c.recv(65536)
            if not got:
                break
            buf += got
    finally:
        c.close()
    return json.loads(buf)


# ---- command line --------------------------------------------------------------------------------

def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--conf", default=os.path.join(REPO, "local", "tuner", "ldg-tuner.conf"))
    sub = ap.add_subparsers(dest="what", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--socket")
    s.add_argument("--simulate", action="store_true", help="the simulator, in process: no port is opened")
    s.add_argument("--sim", action="append", default=[], metavar="KEY=VALUE",
                   help="a simulator behaviour (tools/ldg_tuner_sim.py BEHAVIOURS)")
    s.add_argument("--sim-keyed", choices=("no", "yes"), default="no",
                   help="--simulate only: what the simulated keyed probe answers")
    sub.add_parser("check")
    sub.add_parser("probe")
    c = sub.add_parser("ctl")
    c.add_argument("--socket")
    c.add_argument("cmd", choices=sorted(COMMANDS))
    c.add_argument("args", nargs="?", default="{}")
    return ap.parse_args(argv)


class SimProbe:
    """--simulate only: a fixed answer, since there is no radio behind the simulator."""

    def __init__(self, keyed=False):
        self.keyed = keyed

    def check(self):
        return (True, "simulated: keyed") if self.keyed else (False, "simulated: not keyed")


def _sim_value(v):
    if v in ("true", "false"):
        return v == "true"
    try:
        return float(v) if "." in v else int(v)
    except ValueError:
        return v


def main(argv=None):
    o = parse_args(argv)
    try:
        conf = load_conf(o.conf)
    except (TunerError, OSError, ValueError) as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 2
    if conf["tx-unlocked"] == "yes" and o.what != "ctl" and not (o.what == "serve" and o.simulate):
        print(json.dumps({"ok": False, "error": "tx-unlocked = yes is taken only by serve --simulate: on a "
                          "real port the gate opens only in tools/ldg_tune_walk.py, after the bench step's "
                          "prepare passes with DUMMY LOAD confirmed (bad-config)"}))
        return 2
    if o.what == "ctl":
        print(json.dumps(request(o.socket or conf["socket"], o.cmd, json.loads(o.args))))
        return 0
    probe = KeyedProbe(conf.get("cat-port"), rx_argv(conf),
                       gale_key_socket=conf.get("gale-key-socket") or DEFAULT_GALE_KEY_SOCKET)
    if o.what == "probe":
        keyed, why = probe.check()
        print(json.dumps({"keyed": keyed, "why": why}))
        return 0 if not keyed else 1
    if o.what == "check":
        try:
            check_tuner_port(conf.get("port"), conf.get("usb-vendor"), conf.get("usb-product"),
                             conf.get("usb-serial"))
        except TunerError as e:
            print(json.dumps({"ok": False, "error": str(e)}))
            return 2
        print(json.dumps({"ok": True, "tx_locked": True}))
        return 0
    log = Log(conf["log"])
    if o.simulate:
        import ldg_tuner_sim
        beh = {k: _sim_value(v) for k, _, v in (x.partition("=") for x in o.sim)}
        line = ldg_tuner_sim.SimLine(**beh)
        open_line = lambda: line  # noqa: E731
        probe = SimProbe(o.sim_keyed == "yes")
    else:
        def open_line():
            check_tuner_port(conf.get("port"), conf.get("usb-vendor"), conf.get("usb-product"),
                             conf.get("usb-serial"))
            return SerialLine(conf["port"])
    d = Daemon(conf, open_line, probe, log, simulate=o.simulate)
    d.connect()
    srv = serve_socket(d, o.socket or conf["socket"])
    threading.Thread(target=d.poll_loop, args=(float(conf["poll-s"]),), daemon=True).start()
    log("serving", simulate=o.simulate, tx_locked=not d.gate.unlocked)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        d.stop()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    sys.exit(main())
