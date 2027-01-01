#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_head: the station controller's driver for a radio head, the 857Draws unit
(docs/station-controller.md, "A radio head: the 857Draws unit").

The 857Draws unit is the Pi 4, the DRAWS hat and the FT-857D (Alex, 2026-11-29). It is the radio
head below the modem: the edge of the Physical layer (roadmap, D17). It takes two orders, through
its own helpers, whose command lines and exit codes are frozen (phoenix_nest_mars
stations/draws-pi/README.md):

  draws-setfreq HZ DIG on the Pi: set the dial, the mode DIG by CAT (Hamlib PKTUSB, the radio's
                       one set-mode frame), the dial again, and read both back. Only a dial on
                       the unit's authorised channel list (exit 8 off it). DIG MODE USER-U stays
                       the operator's panel setting. (draws-setfreq HZ alone sets no mode.)
  draws-send WAV       on this host: copy the burst whole to the Pi, verify it there, and have the
                       Pi play exactly that file on its DRAWS hardware PTT line (draws-txwav).
  draws-send --ale-answer WAV
                       the same, for an ALE answer frame: the Pi's PTT on skips the second run of
                       the operator's DUMMY LOAD attestation check (Alex, 2026-12-01). Every other
                       send keeps both runs.

The controller orders; only the Pi writes to the radio. This module never writes CAT, never
keys, and never reads or plays the radio's audio. Read EEPROM (BB) and the TX meter (F7, BD)
go through rigctld on the Pi. Receive is the unit's RTP stream, played into
this host's Draws857 loopback, which gale-rx records like any card.

  import radio_head
  unit = radio_head.DrawsUnit(upstream_env, setfreq="/usr/local/bin/draws-setfreq")
  hz, mode = unit.tune(hz, "DIG")      # draws-setfreq over ssh; what the Pi read back
  out = unit.send(wav, timeout_s)      # draws-send; an Outcome
  out = unit.send(wav, timeout_s, ale_answer=True)   # draws-send --ale-answer

Frequencies: a dial goes to the Pi on ssh's standard input, never on this host's command line,
and nothing here logs, prints or returns a helper's own words (draws-setfreq's messages name the
dial). Every reason is a fixed sentence chosen by exit code. The one thing read from a helper's
output is draws-txwav's tx line, which draws-send passes on: its PTT on, play start and PTT off
times, the audio's length and the player (held or aplay), each checked against its form, for T3's
order-to-air measurement.

The settings file is the unit's own, upstream.env (DRAWS_PI_HOST, DRAWS_PI_SSH_OPTS), as the
helpers read it: bash sources it, as draws-send does, so the controller and the helpers reach the
Pi the same way.

Held-open ssh (Alex, 2026-12-01): with a Hold, every order runs ssh through tools/draws_ssh_held
(DRAWS_SSH), so the tune, the DUMMY LOAD marker's orders and draws-send's copy and send all ride one master
connection (OpenSSH ControlMaster=auto, ControlPath, ControlPersist). Where the master's directory
cannot be used, the orders go over plain ssh, and hold_view() says why.

Pure on import: no environment change, no thread, no file.
"""
import json
import os
import queue
import re
import secrets
import shlex
import signal
import stat
import subprocess
import threading
import time
import wave

import radio_drivers
import radio_mode
from radio_drivers import CatError, Refused

UNIT_DRIVER = "draws-unit"  # the radio table's driver for a radio head driven through its helpers
UNIT_PTT = "draws-send"  # the radio table's ptt for it: the Pi keys, on the DRAWS hardware line
DATA_MODE = "PKTUSB"  # what Hamlib reads for DIG with DIG MODE USER-U (the unit's README)
STEP_HZ = 10  # draws-setfreq takes whole 10 Hz steps (the FT-857D's CAT frame)
SETFREQ_TIMEOUT_S = 9.0  # the whole ssh order; the loop's audio pipe holds about 10.9 s of mono
CONNECT_TIMEOUT_S = 5
DEFAULT_SETFREQ = "/usr/local/bin/draws-setfreq"  # where the unit's checklist installs it, on the Pi
DEFAULT_UPSTREAM_ENV = "~/.config/draws-station/upstream.env"
DEFAULT_SEND = "~/.local/bin/draws-send"
HELD_SSH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "draws_ssh_held")  # DRAWS_SSH, held open
HOLD_PERSIST_S = 900  # ControlPersist: sends minutes apart, and the gate's reads (30 s or 300 s apart), reuse it
SUN_PATH_MAX = 107  # sockaddr_un's sun_path less its NUL
SSH_BIND_SUFFIX = 17  # ssh binds the socket as PATH.XXXXXXXXXXXXXXXX, then renames it to PATH
HOLD_CHECK_TIMEOUT_S = 3.0
_HELD_ENV = ("DRAWS_SSH_REAL", "DRAWS_SSH_CONTROL", "DRAWS_SSH_PERSIST")

# ssh -O check on the master's socket: is a master running? Local only (the socket), nothing reaches
# the Pi. $1 the settings file (for the host and the options, as the orders name them).
HOLD_CHECK_SCRIPT = r'''set -euo pipefail
source "$1"
[[ -n "${DRAWS_PI_HOST:-}" ]] || exit 2
read -r -a extra <<<"${DRAWS_PI_SSH_OPTS:-}"
exec "${DRAWS_SSH_REAL:-ssh}" -o BatchMode=yes -o "ControlPath=$DRAWS_SSH_CONTROL" -O check "${extra[@]}" "$DRAWS_PI_HOST"
'''

# The one ssh order for draws-setfreq: source the unit's settings as the helpers do, then ssh to
# the Pi with the dial on standard input. $1 the settings file, $2 the command the Pi runs.
SSH_SCRIPT = r'''set -euo pipefail
source "$1"
[[ -n "${DRAWS_PI_HOST:-}" ]] || { echo "DRAWS_PI_HOST is not set" >&2; exit 2; }
read -r -a extra <<<"${DRAWS_PI_SSH_OPTS:-}"
exec "${DRAWS_SSH:-ssh}" -T -o BatchMode=yes -o ConnectTimeout=%d "${extra[@]}" "$DRAWS_PI_HOST" "$2"
''' % CONNECT_TIMEOUT_S

# draws-setfreq's exit codes (frozen), as the controller reads them. 0 set and read back.
SETFREQ_WHY = {
    1: "rigctld on the unit did not answer or refused (draws-setfreq exit 1)",
    2: "the unit refused the order as malformed (draws-setfreq exit 2)",
    4: "the dial the unit read back differs (draws-setfreq exit 4)",
    5: "the unit's radio did not read back DIG with DIG MODE USER-U (draws-setfreq exit 5)",
    6: "a transmission is running on the unit (draws-setfreq exit 6)",
    7: "the unit's PTT line is high or could not be read (draws-setfreq exit 7)",
    8: "the channel is not on the unit's authorised channel list, or the list is missing "
       "(draws-setfreq exit 8): the dial was not changed",
    255: "ssh to the unit failed (draws-setfreq not run, or cut off)",
}

# draws-send's exit codes (frozen). 0: the Pi sent the burst. 2, 3 and 10 come before any key:
# usage or settings, keying off on the Pi (no tx-enabled), the copy failed or did not verify.
# Every other code may come after the Pi keyed (11: ssh failed during the send order; 1:
# draws-txwav failed, which can be while keyed): the burst may have gone out.
SEND_KEYED = 0
SEND_NOT_KEYED_WHY = {
    2: "draws-send refused its order or its settings (exit 2): nothing was keyed",
    3: "keying is off on the 857Draws unit (no tx-enabled on the Pi; draws-send exit 3): nothing was keyed",
    # draws-txwav's go? before PTT on, asked only with draws-send's go file (DRAWS_SEND_GO): answered stop, or not
    # at all within its GO_WAIT_S (issue #95)
    4: "no go before PTT on (draws-send exit 4): nothing was keyed; the go was refused (EMCON, or the link had "
       "ended) or did not reach the Pi in time",
    10: "the copy of the burst to the 857Draws unit failed or did not verify (draws-send exit 10): "
        "nothing was keyed",
}
# What the operator reads: a person can turn the computer off and on, which starts gale-rx. Each result that halts
# the unit ends with HALTED_NOW, each later refusal is HALTED_LATER; both stay inside the 200 characters that the
# status and the ALE outcomes keep.
HALTED_NOW = ("This radio sends nothing now. Check that the radio does not transmit. Then turn the station computer "
              "off and on.")
HALTED_LATER = ("This radio sends nothing: an earlier frame ended without proof. Check that the radio does not "
                "transmit. Then turn the station computer off and on.")
MAY_HAVE_GONE = "may have gone out (draws-send exit {code}): not known, never sent again. " + HALTED_NOW


# The unit's transmit gate (docs/station-controller.md, "The dummy-load interlock"): the Pi's own
# TX_ENABLE_FILE, named by its station.env, which draws-txwav reads. Three orders over the same
# ssh as the tune, each a POSIX script for the Pi's login shell, run with sudo -n (passwordless,
# BatchMode), as draws-chanload writes the channel list. Each ends by reporting the file: a first
# line "GATE absent", "GATE link", "GATE notfile" or "GATE present UID MODE", then, when present,
# the file's first 4 KiB. The first line of each script names the order, for the tests' fake ssh.
GATE_PI_ENV = "/etc/draws-station/station.env"
GATE_TIMEOUT_S = 8.0  # inside the 10.9 s the recorder's pipe holds, as the tune's 9 s
GATE_MAX_BYTES = 4096
_GATE_HEAD = '''# gale-rx gate: %s
set -eu
. ''' + GATE_PI_ENV + '''
f="${TX_ENABLE_FILE:?TX_ENABLE_FILE is not set in station.env}"
'''
_GATE_REPORT = '''if [ -L "$f" ]; then echo "GATE link"; exit 0; fi
if [ ! -e "$f" ]; then echo "GATE absent"; exit 0; fi
if [ ! -f "$f" ]; then echo "GATE notfile"; exit 0; fi
echo "GATE present $(sudo -n stat -c '%u %a' -- "$f")"
sudo -n head -c ''' + str(GATE_MAX_BYTES) + ''' -- "$f"
'''
GATE_SCRIPTS = {
    "read": _GATE_HEAD % "read" + _GATE_REPORT,
    # The lines on standard input; a root-only temporary file beside the name, made 0644 (mktemp
    # makes 0600, and draws-txwav runs as the station user), then renamed onto it in one step.
    "write": _GATE_HEAD % "write" + '''t="$(sudo -n mktemp "$(dirname -- "$f")/.tx-enabled.XXXXXX")"
if ! sudo -n tee -- "$t" >/dev/null; then sudo -n rm -f -- "$t"; exit 1; fi
sudo -n chmod 0644 -- "$t"
sudo -n mv -f -- "$t" "$f"
''' + _GATE_REPORT,
    "remove": _GATE_HEAD % "remove" + '''sudo -n rm -f -- "$f"
''' + _GATE_REPORT,
}


# The unit's EEPROM read (issue #116), read only. rigctld on the Pi holds the FT-857D's CAT port, so
# the read goes through rigctld's own loop: one \send_raw per address, whose command is the 5-byte
# Read EEPROM frame MSB LSB 00 00 BB and nothing else, and which reads the radio's 2-byte answer and
# prints each byte as 0x%02x (Hamlib 4.6.2 tests/rigctl_parse.c send_raw, src/rig.c rig_send_raw).
# rigctld's w and W print a reply with every byte below 0x80 as raw text, which a 00 byte cuts
# short, so they are not used. The program checks each address again on the Pi (even, 0004-1FFE,
# no 08 or BE byte), builds the frame with the literal BB, and holds the transmit lock draws-txwav
# and draws-setfreq take (draws-setfreq's DRAWS_LOCK default), so it never runs while the unit
# transmits. It prints "ADDR HEX" per address, HEX being rigctld's answer as sent, for
# parse_send_raw. Exit 2: an address refused (nothing sent); 6: the transmit lock is held; 1: the
# lock cannot be opened.
EEPROM_TIMEOUT_S = 9.0  # the whole ssh order; at most 16 addresses
EEPROM_READ_MAX = 16
EEPROM_PI_PROG = r'''
import fcntl, re, socket, sys
addrs = []
for w in sys.stdin.read().split():
    if not re.fullmatch(r"[0-9A-F]{4}", w):
        sys.exit(2)
    a = int(w, 16)
    hi, lo = a >> 8, a & 0xFF
    if not 0x0004 <= a <= 0x1FFE or a % 2 or 0x08 in (hi, lo) or 0xBE in (hi, lo):
        sys.exit(2)
    addrs.append(a)
if not 1 <= len(addrs) <= 16:
    sys.exit(2)
try:
    lock = open("/run/lock/draws-tx.lock", "a")
except OSError:
    sys.exit(1)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(6)
for a in addrs:
    cmd = "\\send_raw 2 0x%02X:0x%02X:0x00:0x00:0xBB\n" % (a >> 8, a & 0xFF)
    out = b""
    try:
        s = socket.create_connection(("127.0.0.1", 4532), timeout=3)
        try:
            s.sendall(cmd.encode())
            s.shutdown(socket.SHUT_WR)
            while len(out) < 256:
                d = s.recv(256)
                if not d:
                    break
                out += d
        finally:
            s.close()
    except OSError:
        print("%04X -" % a, flush=True)
        continue
    print("%04X %s" % (a, out.hex() or "-"), flush=True)
'''
# The unit's EEPROM write (issue #116, the set step; Alex 2026-12-03: "Read, and set by BC"): one pair, BC, at a
# front-end address only. The same shape as the read: one \send_raw to rigctld on the Pi, under the transmit lock,
# the frame built there with the literal BC from four hex bytes on standard input (ADDR D1 D2). The Pi checks
# again, so a caller that is wrong writes nothing: the address must be NB (006A), DIG GAIN (007C pair), AGC on (00A8) or a band record's
# IPO/ATT byte of VFO A or B (radio_drivers.FRONTEND_MASKS, built here from the same figures), and no byte of the
# frame is 08 (PTT on) or BE (the factory reset). The FT-857D answers a BC with one byte (0x00, measured on Har
# 2026-12-09), so the frame is sent as \send_raw 1 and rigctld reads that byte: with \send_raw 0 it stays in the radio's
# line and the next BB read comes back one byte off, until a read takes it. It prints "WROTE ADDR HEX" (HEX: rigctld's
# reply, "0x00 " as hex) or "NOANSWER ADDR"; the caller reads the pair back to know. Exit 2: refused (nothing sent);
# 6: the transmit lock is held; 1: the lock cannot be opened.
EEPROM_WRITE_PI_PROG = r'''
import fcntl, re, socket, sys
w = sys.stdin.read().split()
if len(w) != 3 or not (re.fullmatch(r"[0-9A-F]{4}", w[0]) and re.fullmatch(r"[0-9A-F]{2}", w[1])
                       and re.fullmatch(r"[0-9A-F]{2}", w[2])):
    sys.exit(2)
a, d1, d2 = int(w[0], 16), int(w[1], 16), int(w[2], 16)
ok = {0x006A, 0x00A8}
if a == 0x007C and d2 & 0x7F <= 100:
    ok.add(a)
for base in (0x00BA, 0x027A):
    for i in range(16):
        ok.add(base + 28 * i + 2)
if a not in ok or {0x08, 0xBE} & {a >> 8, a & 0xFF, d1, d2}:
    sys.exit(2)
try:
    lock = open("/run/lock/draws-tx.lock", "a")
except OSError:
    sys.exit(1)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(6)
cmd = "\\send_raw 1 0x%02X:0x%02X:0x%02X:0x%02X:0xBC\n" % (a >> 8, a & 0xFF, d1, d2)
try:
    s = socket.create_connection(("127.0.0.1", 4532), timeout=3)
    try:
        s.sendall(cmd.encode())
        s.shutdown(socket.SHUT_WR)
        out = b""
        while len(out) < 256:
            d = s.recv(256)
            if not d:
                break
            out += d
    finally:
        s.close()
except OSError:
    print("NOANSWER %04X" % a, flush=True)
    sys.exit(0)
print("WROTE %04X %s" % (a, out.hex()), flush=True)
'''
# The unit's S-meter, one raw Read RX Status (E7: 00 00 00 00 E7, one byte back), for the front-end liveness
# measurement. Receive only, under the transmit lock, as the reads above. Prints "S HEX" (rigctld's answer).
SMETER_PI_PROG = r'''
import fcntl, socket, sys
try:
    lock = open("/run/lock/draws-tx.lock", "a")
except OSError:
    sys.exit(1)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(6)
out = b""
try:
    s = socket.create_connection(("127.0.0.1", 4532), timeout=3)
    try:
        s.sendall(b"\\send_raw 1 0x00:0x00:0x00:0x00:0xE7\n")
        s.shutdown(socket.SHUT_WR)
        while len(out) < 256:
            d = s.recv(256)
            if not d:
                break
            out += d
    finally:
        s.close()
except OSError:
    print("S -", flush=True)
    sys.exit(0)
print("S %s" % (out.hex() or "-"), flush=True)
'''
SEND_RAW_RE = re.compile(r"^((?:0x[0-9a-f]{2} )+)$")

# The unit's identity and its frequency and mode, read only, for the station's radio check
# (tools/radio_identify.py). The Pi's station.env names the Hamlib model rigctld runs (RIG_MODEL; the
# rigctld-draws unit starts "rigctld -m ${RIG_MODEL}"). Three requests to rigctld, each on its own
# connection as EEPROM_PI_PROG sends, in the Extended Response Protocol (a leading "+": rigctld(1),
# Hamlib 4.6.2, "Extended Response Protocol"): \dump_caps (the model rigctld runs: no CAT), \get_freq
# and \get_mode (rigctld(1): "f, get_freq", "m, get_mode"). Under the transmit lock, as the EEPROM read.
# It prints one "KEY VALUE" line per fact: ENV_MODEL, CAPS_MODEL, CAPS_NAME, FREQ, MODE. Exit 6: the
# transmit lock is held; 1: the lock cannot be opened.
UNIT_MODEL = "FT-857"  # Hamlib's name for model 1022 (rigctl -l, 4.6.2): the unit's FT-857D
IDENT_TIMEOUT_S = 9.0
IDENT_PI_PROG = r'''
import fcntl, re, socket, sys
env_model = "-"
try:
    with open("/etc/draws-station/station.env") as f:
        for ln in f:
            m = re.fullmatch(r"\s*RIG_MODEL=[\"']?([0-9]{1,6})[\"']?\s*", ln)
            if m:
                env_model = m.group(1)
except OSError:
    pass
print("ENV_MODEL %s" % env_model, flush=True)
try:
    lock = open("/run/lock/draws-tx.lock", "a")
except OSError:
    sys.exit(1)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(6)
def ask(cmd):
    out = b""
    try:
        s = socket.create_connection(("127.0.0.1", 4532), timeout=3)
        try:
            s.sendall(cmd.encode())
            s.shutdown(socket.SHUT_WR)
            while len(out) < 65536:
                d = s.recv(4096)
                if not d:
                    break
                out += d
        finally:
            s.close()
    except OSError:
        return []
    return out.decode("ascii", "replace").splitlines()
def field(lines, key, pat):
    if "RPRT 0" not in [x.strip() for x in lines]:
        return "-"
    for x in lines:
        k, _, v = x.partition(":")
        if k.strip() == key and re.fullmatch(pat, v.strip()):
            return v.strip()
    return "-"
caps = ask("+\\dump_caps\n")
print("CAPS_MODEL %s" % field(caps, "Caps dump for model", r"[0-9]{1,6}"), flush=True)
print("CAPS_NAME %s" % field(caps, "Model name", r"[A-Za-z0-9 ._/-]{1,32}").replace(" ", "_"), flush=True)
print("FREQ %s" % field(ask("+\\get_freq\n"), "Frequency", r"[0-9]{1,12}"), flush=True)
print("MODE %s" % field(ask("+\\get_mode\n"), "Mode", r"[A-Z]{1,8}"), flush=True)
'''


# rigctld owns the only CAT port. Unlike EEPROM reads these two fixed reads must
# run while draws-txwav holds the transmit lock. No arbitrary frames on stdin.
TX_METER_PI_PROG = r'''
import re, socket, sys, time
def ask(cmd):
    with socket.create_connection(("127.0.0.1", 4532), timeout=1) as s:
        s.sendall((cmd + "\n").encode())
        s.shutdown(socket.SHUT_WR)
        return s.makefile("rb").read(65536).decode("ascii").strip()
if sys.stdin.read() == "model":
    caps = ask("+\\dump_caps").splitlines()
    if "RPRT 0" in caps:
        for line in caps:
            k, _, v = line.partition(":")
            if k.strip() == "Model name":
                print(v.strip())
    sys.exit()
def read(n, frame):
    line = ask("\\send_raw %d %s" % (n, frame))
    w = line.split()
    if len(w) != n or not all(re.fullmatch(r"0x[0-9a-fA-F]{2}", x) for x in w):
        sys.exit(1)
    return bytes(int(x, 16) for x in w)
status = read(1, "STATUS_FRAME")
print(status.hex())
if not status[0] & 0x80:
    print(read(2, "METER_FRAME").hex())
print(time.time_ns())
'''


def parse_send_raw(out):
    """rigctld's answer to one \\send_raw 2 (bytes), as (b1, b2): the byte at the address and the
    next one. b2 is None when it cannot be known. Raises CatError for an error or no answer.
    Hamlib's read_string drops a leading ';' (0x3B) from a reply of more than one byte
    (src/iofunc.c, read_string_generic), so one byte printed means the first was 0x3B; the second
    is then the byte printed, except that a printed 0x3b may stand for 3B or for 00."""
    try:
        text = out.decode("ascii")
    except UnicodeDecodeError:
        raise CatError("rigctld's answer to the EEPROM read is not text")
    line = text[:-1] if text.endswith("\n") else text
    if line.startswith("RPRT "):
        raise CatError(f"rigctld refused or failed the EEPROM read ({line[:16]})")
    if line in ("", "No answer"):
        raise CatError("no answer to Read EEPROM")
    m = SEND_RAW_RE.match(line)
    if not m:
        raise CatError("rigctld's answer to the EEPROM read is not in its form")
    vals = [int(t, 16) for t in m.group(1).split()]
    if len(vals) == 2:
        return vals[0], vals[1]
    if len(vals) == 1:
        return 0x3B, (None if vals[0] == 0x3B else vals[0])
    raise CatError(f"rigctld answered {len(vals)} bytes to the EEPROM read, not 2")


class Hold:
    """The held-open connection's settings: the master's socket (control) and ControlPersist (persist,
    seconds). Only the settings: ssh opens and keeps the master."""

    def __init__(self, control, persist=HOLD_PERSIST_S):
        self.control, self.persist = os.path.expanduser(control), int(persist)

    def refusal(self):
        """None when the master's socket can be made where control names it, else why not (the orders
        then go over plain ssh). The directory must be this user's, not writable by group or other, and
        the path short enough for a Unix socket with ssh's bind suffix."""
        d = os.path.dirname(self.control) or "."
        if len(os.fsencode(self.control)) + SSH_BIND_SUFFIX > SUN_PATH_MAX:
            return "the held-open connection's socket path is too long for a Unix socket"
        try:
            st = os.stat(d)
        except OSError:
            return "the held-open connection's directory does not exist"
        if not os.path.isdir(d) or st.st_uid != os.getuid() or st.st_mode & 0o022 or not os.access(d, os.W_OK | os.X_OK):
            return "the held-open connection's directory is not this user's alone"
        return None


def hold_path(runtime_dir, private_dir, name="gale-rx-draws.ssh"):
    """The master's socket: under the service user's XDG_RUNTIME_DIR when it is set and a directory,
    else in gale-rx's private directory. Never under /tmp, /var/tmp or /dev/shm."""
    base = runtime_dir if runtime_dir and os.path.isdir(runtime_dir) else private_dir
    path = os.path.join(base, name)
    if path.startswith(("/tmp/", "/var/tmp/", "/dev/shm/")):
        path = os.path.join(private_dir, name)
    return path


class GateError(Exception):
    """An order to the unit's gate failed, or its outcome is not known. A fixed sentence."""


class Gate:
    """The unit's gate file as read back: kind absent, link, notfile or present; for present the
    owner's uid, the mode bits and the text."""

    def __init__(self, kind, uid=None, mode=None, text=None):
        self.kind, self.uid, self.mode, self.text = kind, uid, mode, text


def parse_gate(stdout):
    """The report every gate order ends with, as a Gate; GateError when it is not one."""
    first, _, rest = stdout.partition("\n")
    w = first.strip().split()
    if w[:1] != ["GATE"] or len(w) < 2:
        raise GateError("the 857Draws unit's gate gave no report the controller can use")
    if w[1] in ("absent", "link", "notfile") and len(w) == 2:
        return Gate(w[1])
    if w[1] == "present" and len(w) == 4 and w[2].isdigit() and all(c in "01234567" for c in w[3]):
        return Gate("present", int(w[2]), int(w[3], 8), rest[:GATE_MAX_BYTES])
    raise GateError("the 857Draws unit's gate gave no report the controller can use")


# THE CUT (EMCON on a radio head, mARScom-station#178; docs/station-controller.md, "EMCON on a radio head").
# One order to the Pi for one frame, over the same ssh as the tune: a script of the controller's own, so
# nothing is installed on the Pi. PTT off comes first and waits for nothing. Then the frame's own send
# program and its player are stopped. PTT off comes again after each step, and the pin is read last.
#
# Which processes: the controller gives the frame's WAV a name with a token that is used once
# (frame_name). draws-send keeps it in the name on the Pi. The send program is the process of this user
# whose arguments hold that name and the send program (PI_TXWAV). Its player and its other children are
# its descendants in its own ssh session, and what holds the transmit lock in that session. The watchdog
# has a session of its own (setsid) and is never signalled, nor is a draws-ptt off. The held player's
# service (draws-txplay) is no child of a send: it drops the file when the send's client ends.
CUT_EVERY_S = 1.0  # a cut that is not proven is ordered again this long after
CUT_EARLY_S = 0.02  # and this long after, while a frame with no go file can still start on the Pi
CUT_LIMIT_S = 130.0  # and until then: the Pi's own limit (TX_MAX_SECONDS, 120 s) has ended the frame
CUT_ORDER_TIMEOUT_S = 12.0  # one cut order, the whole of it
CUT_HEDGE_S = 1.0  # the first order has no answer by then: a second runs beside it, over its own connection
CUT_END_S = 2.0  # draws-send still runs this long after the last cut order: it is ended here
CUT_PTT_S, CUT_PROG_S = 2, 6  # the limits in the cut script: each draws-ptt, and the stop program
# A cut script that was not heard out cannot run longer than this (three draws-ptt and the program), and a margin.
CUT_LOST_S = CUT_PROG_S + 3 * CUT_PTT_S + 2
# The watch of the connection (a script of the controller's own, on the Pi beside each frame).
WATCH_BEAT_S = 0.5  # this host sends a line this often
WATCH_SILENCE_S = 5.0  # no line for this long: the watch cuts the frame (a network gap of 2.5 s never does)
WATCH_LIMIT_S = 135.0  # the watch ends by itself: TX_MAX_SECONDS (120) and a margin
WATCH_END_S = WATCH_SILENCE_S + 2.0  # the answer to "end" is waited for this long: a gap the watch itself bears
WATCH_NOT_THERE = "the watch of the connection did not start on the Pi: nothing was keyed"
WATCH_ENDED = "the watch of the connection on the Pi ended before PTT on: nothing was keyed"
PI_ASKS = set()  # the units (their settings file) whose Pi has asked go? since gale-rx started
PI_SILENT = set()  # and those known not to ask: a frame ran to exit 0 with no question, and none was asked since
WATCH_CUT = "The Pi had no word; its watch stopped the frame: how much went out is not known."
WATCH_NO_WORD = "Connection to the Pi lost: the watch stops the frame about 5 s after; amount unknown."
WATCH_LAST_S = 1.0  # a "cut" the watch has said already is waited for this long when draws-send ends not known
LOST_EXITS = (None, 11, 143, 255, -9)  # draws-send's ends that a lost connection gives
CUT_PI_PROG = r'''
import fcntl, os, re, signal, subprocess, sys, time
ptt, lock, token, txwav = sys.argv[1:5]
NAME = re.compile(r"send-[0-9]{8}T[0-9]{6}Z-[0-9]+-tx-" + re.escape(token) + r"\.wav")
ME = os.getuid()
TERM_S = KILL_S = LOCK_S = 1.0
ends, sids, family = {}, set(), {}  # pid -> start time: the send program's processes; their sessions; the rest
def stat(pid):
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            w = f.read().rsplit(b")", 1)[1].split()
        if w[0] in (b"Z", b"X") or os.stat("/proc/%d" % pid).st_uid != ME:
            return None
        return int(w[1]), int(w[3]), int(w[19])  # parent, session, start time
    except (OSError, ValueError, IndexError):
        return None
def argv(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return [os.fsdecode(a) for a in f.read().split(b"\0") if a]
    except OSError:
        return []
def locked(pid, key):
    try:
        for fd in os.listdir("/proc/%d/fd" % pid):
            try:
                st = os.stat("/proc/%d/fd/%s" % (pid, fd))
            except OSError:
                continue
            if (st.st_dev, st.st_ino) == key:
                return True
    except OSError:
        pass
    return False
def find():
    table = {}
    for n in os.listdir("/proc"):
        if n.isdigit() and int(n) != os.getpid():
            got = stat(int(n))
            if got:
                table[int(n)] = got
    args = {p: argv(p) for p in table}
    spared = set()  # a draws-ptt off and its children: never signalled
    for p, a in args.items():
        if "off" in a and any(os.path.basename(x) == os.path.basename(ptt) for x in a):
            spared.add(p)
    for p, (parent, sid, start) in table.items():
        a = args[p]
        if any(NAME.fullmatch(x) for x in a) and any(os.path.basename(x) == os.path.basename(txwav) for x in a):
            ends[p] = start
            sids.add(sid)
    try:
        st = os.stat(lock)
        key = (st.st_dev, st.st_ino)
    except OSError:
        key = None
    more = True
    while more:
        more = False
        for p, (parent, sid, start) in table.items():
            if parent in spared and p not in spared:
                spared.add(p)
                more = True
            if p in ends or p in family or sid not in sids:
                continue
            if (table.get(parent) and (ends.get(parent) == table[parent][2] or family.get(parent) == table[parent][2])) \
                    or (key and locked(p, key)):
                family[p] = start
                more = True
    return table, spared
def alive():
    table, spared = find()
    return [p for group in (ends, family) for p, start in list(group.items())
            if p in table and table[p][2] == start and p not in spared]
def send(pids, sig):
    for p in pids:
        start = ends.get(p, family.get(p))
        got = stat(p)
        if got and got[2] == start:
            try:
                os.kill(p, sig)
            except OSError:
                pass
def off():
    try:
        subprocess.run([ptt, "off"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass
def wait(seconds):
    end = time.monotonic() + seconds
    while alive() and time.monotonic() < end:
        time.sleep(0.02)
def say(line):
    # unbuffered, and an output that is closed (a lost connection) never ends the program
    try:
        os.write(1, (line + "\n").encode())
    except OSError:
        pass
dogs = {}  # the send program's watchdog (sleep, then PTT off): pid -> start time
for x in sys.argv[5:]:  # those an earlier script of this frame noted: its send program may be gone
    p, start = map(int, x.split(":"))
    got = stat(p)
    if got and got[1:] == (p, start):
        dogs[p] = start
first = alive()
if first:
    # A child of the send program with a session of its own. A program that is stopped can leave it, whatever
    # the signal, and it would take PTT from a later frame. Noted before the first signal, ended after the proof.
    table = find()[0]
    for p, (parent, sid, start) in table.items():
        if sid == p and parent in table and ends.get(parent) == table[parent][2]:
            dogs[p] = start
    for p, start in dogs.items():
        say("CUT dog %d:%d" % (p, start))  # the controller gives them to its next script
    # The send program first: bash holds its TERM trap while a child runs, then the children end.
    send([p for p in first if p in ends], signal.SIGTERM)
    send([p for p in alive() if p not in ends], signal.SIGTERM)
    wait(TERM_S)
    off()
    left = alive()
    if left:
        send(sorted(left, key=lambda p: p not in ends), signal.SIGKILL)
        wait(KILL_S)
        off()
say("CUT found %d" % len([p for p in first if p in ends]))  # said after the signals
say("CUT gone %s" % ("no" if alive() else "yes"))
state = "unknown"
end = time.monotonic() + LOCK_S
try:
    with open(lock, "a") as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
                state = "free"
                break
            except BlockingIOError:
                state = "held"
                if time.monotonic() >= end:
                    break
                time.sleep(0.02)
except OSError:
    pass
# The watchdog goes only with the proof: our processes gone and the pin read low. Else it is still a guard.
if dogs and not alive():
    try:
        pin = subprocess.run([ptt, "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        pin = ""
    if re.search(r"\|\s*lo\b", pin):
        for p, start in dogs.items():
            got = stat(p)
            if got and got[2] == start and got[1] == p:
                try:
                    os.killpg(p, signal.SIGKILL)
                except OSError:
                    pass
say("CUT lock %s" % state)
'''
# The Pi's shell part: $1 the token, $2 PI_TXWAV, then the watchdogs of CutReport.dogs. It gives PTT off
# itself, before and after the program above, so a stop that fails or hangs does not keep the PTT on. A lost
# connection does not end it.
CUT_PI_SCRIPT = r'''trap '' PIPE
ptt="$(dirname -- "$2")/draws-ptt"
at="$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)"
off() { timeout -s KILL ''' + str(CUT_PTT_S) + r''' "$ptt" off </dev/null >/dev/null 2>&1; }
off
echo "CUT at $at"
lock="$(. ''' + GATE_PI_ENV + ''' >/dev/null 2>&1; printf %s "${DRAWS_LOCK:-}")"
timeout -s KILL ''' + str(CUT_PROG_S) + r''' /usr/bin/python3 -I -c ''' + shlex.quote(CUT_PI_PROG) + ''' "$ptt" "${lock:-/run/lock/draws-tx.lock}" "$@" </dev/null
off
echo "CUT pin $(timeout -s KILL ''' + str(CUT_PTT_S) + r''' "$ptt" status </dev/null 2>/dev/null)"
echo "CUT end"
'''
# This host's part: $1 the settings file, $2 the Pi's script, $3 the token.
CUT_SSH_SCRIPT = r'''set -euo pipefail
source "$1"
[[ -n "${DRAWS_PI_HOST:-}" && -n "${PI_TXWAV:-}" ]] || exit 2
read -r -a extra <<<"${DRAWS_PI_SSH_OPTS:-}"
printf -v args 'set -- %%q %%q' "$3" "$PI_TXWAV"
for x in "${@:5}"; do printf -v x ' %%q' "$x"; args+="$x"; done
exec "${DRAWS_SSH:-ssh}" -T -o BatchMode=yes -o ConnectTimeout=%d "${extra[@]}" "$DRAWS_PI_HOST" "# gale-rx ${4:-cut}
$args
$2"
''' % CONNECT_TIMEOUT_S


# The watch's program: argv token, PI_TXWAV, the cut script above, the silence and the limit in seconds.
# It reads lines of this host from stdin. "end": it ends with no cut. No line for the silence, and the end of
# stdin is silence too (the controller ended, ssh closed): while a process of this frame is there, it runs
# the cut script, once. It touches nothing while no process has this frame's token, so it never reaches the
# next frame. Neither HUP nor a closed output ends it.
WATCH_PI_PROG = r'''
import os, select, signal, subprocess, sys, time
token, txwav, cut = sys.argv[1:4]
silence, limit = float(sys.argv[4]), float(sys.argv[5])
signal.signal(signal.SIGHUP, signal.SIG_IGN)
end_of_name = ("-tx-%s.wav" % token).encode()
def say(line):
    try:
        os.write(1, (line + "\n").encode())
    except OSError:
        pass
def ours():
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open("/proc/%s/cmdline" % d, "rb") as f:
                    argv = f.read().split(b"\0")
            except OSError:
                continue
            if any(a.startswith(b"send-") and a.endswith(end_of_name) for a in argv):
                return True
    return False
say("WATCH ready")
heard, closed, rest = time.monotonic(), False, b""
while time.monotonic() < heard + limit:  # from the last line: a long copy and frame do not use it up
    left = heard + silence - time.monotonic()
    if closed:
        time.sleep(min(max(left, 0), 0.1))
    elif select.select([0], [], [], min(max(left, 0), 0.2))[0]:
        got = os.read(0, 4096)
        if not got:
            closed = True
            continue
        heard = time.monotonic()
        lines = (rest + got).split(b"\n")
        rest = lines.pop()
        if b"end" in lines:
            say("WATCH end")
            break
        continue
    if time.monotonic() < heard + silence:
        continue
    if ours():
        say("WATCH cut")
        subprocess.run(["bash", "-c", cut, "cut", token, txwav], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        break
    time.sleep(0.2)
else:
    say("WATCH limit")  # no line for that long, and nothing of ours was there to cut
'''


GO_POLL_S = 0.002  # the go FIFO is tried this often until draws-send reads it
GO_WATCH_S = 1.0  # a go waits this long for the watch; draws-send holds 1.5 s and the Pi 2 s
GO_IN_TIME_S = 1.2  # "go" is written within this of draws-send's read, inside its hold; later the word is "stop"
LOST_AT_GO = "the connection to the Pi was lost at the question before PTT on: nothing was keyed"


def make_go(path):
    """A frame's go file as a FIFO. draws-send, in its timed go, reads it when the Pi asks go?, and that read
    waits until the controller writes: so the question is answered at the moment it is asked."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    os.mkfifo(path, 0o600)


def is_fifo(path):
    try:
        return stat.S_ISFIFO(os.stat(path).st_mode)
    except (OSError, TypeError):
        return False


class GoAnswer:
    """Answers draws-send's read of one frame's go FIFO, from a thread of its own, once. "go" only when the
    file is not removed (EMCON, or the link's end), no cut is ordered, the watch runs (not waited for by an
    answer or an acknowledgment) and frame.may_go says that EMCON is off now. Else "stop".

    It holds the FIFO by an O_PATH descriptor and opens it through that, so a reader that already waits in
    open when the file is removed still gets its "stop": draws-send has no limit of its own there."""

    def __init__(self, go, frame, watch):
        self.frame, self.watch, self.go = frame, watch, go
        self.done = threading.Event()
        self.spoke = False
        self.fifo = os.open(go, os.O_PATH)
        self.thread = threading.Thread(target=self._run, daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            os.close(self.fifo)
            raise

    def _run(self):
        try:
            while not self.done.is_set():
                try:
                    fd = os.open(f"/proc/self/fd/{self.fifo}", os.O_WRONLY | os.O_NONBLOCK)
                except OSError:  # no reader yet
                    self.done.wait(GO_POLL_S)
                    continue
                word = b"stop\n"
                read_at = time.monotonic()
                self.frame.asked = True  # the Pi asks go?, and draws-send reads the answer
                try:
                    if self._go() and time.monotonic() - read_at <= GO_IN_TIME_S:
                        self.frame.go_written = True  # marked before the write: from here on the Pi may key
                        word = b"go\n"
                finally:
                    try:
                        os.write(fd, word)
                        self.spoke = True
                    except OSError:
                        pass
                    os.close(fd)
                    # A short frame's watch starts only now, beside the Pi's PTT on: never before "go" is out.
                    if word == b"go\n" and getattr(self.watch, "later", False):
                        try:
                            threading.Thread(target=self.watch.start, daemon=True).start()
                        except RuntimeError:  # the frame goes with no watch
                            pass
                break
        finally:
            if not self.spoke and not self.done.is_set():
                self._release()  # this thread failed: no read of draws-send may wait for ever
            os.close(self.fifo)

    def _release(self):
        """The file is removed, and a reader that waits in open already gets "stop", held until draws-send ends."""
        try:
            os.unlink(self.go)
        except OSError:
            pass
        try:
            fd = os.open(f"/proc/self/fd/{self.fifo}", os.O_RDWR | os.O_NONBLOCK)  # never waits
        except OSError:
            return
        try:
            os.write(fd, b"stop\n")
            self.done.wait()
        finally:
            os.close(fd)

    def _standing(self):
        return os.fstat(self.fifo).st_nlink > 0 and not self.frame.ordered.is_set()

    def _go(self):
        frame, watch = self.frame, self.watch
        if not self._standing():
            return False
        if not frame.quick:
            end = time.monotonic() + GO_WATCH_S
            while not watch.ready.wait(0.005) and not watch.answered.is_set() and time.monotonic() < end:
                pass
            if not watch.ready.is_set() or self._watch_ended():
                return False
        if frame.may_go is not None:
            cause = frame.may_go(frame.quick)
            if cause:
                frame.refuse(cause)
                return False
        return self._standing() and not self._watch_ended()  # asked again just before the write

    def _watch_ended(self):
        """A watch that was ready and is gone since gives no "go". Not asked for a quick frame: its watch starts
        after "go"."""
        if self.frame.quick or not self.watch.answered.is_set():
            return False
        self.watch.ended_early = True
        return True

    def stop(self):
        """draws-send has ended."""
        self.done.set()
        self.thread.join()


def watch_pi_script():
    return ("trap '' PIPE HUP\nexec /usr/bin/python3 -I -c " + shlex.quote(WATCH_PI_PROG) + ' "$1" "$2" '
            + shlex.quote(CUT_PI_SCRIPT) + f" {WATCH_SILENCE_S:g} {WATCH_LIMIT_S:g}\n")


class Watch:
    """This host's end of one frame's watch: a thread of its own sends the lines, so a slow loop, core or log
    does not stop them. ready: the watch runs on the Pi. cut: it says that it cut the frame. quiet: it says
    that it ended with no cut.

    later: nothing runs until start(). An answer, an acknowledgment and a channel reply: their reply window has
    no room for a second order to the Pi before PTT on (mARScom-station#25)."""

    def __init__(self, unit, token, later=False):
        self.unit, self.token, self.later = unit, token, later
        self.ready, self.answered, self.stop = threading.Event(), threading.Event(), threading.Event()
        self.cut, self.quiet = False, False
        self.ended_early = False  # ready, and gone before the go (GoAnswer)
        self.lock = threading.Lock()
        self.p, self.farewell = None, None  # farewell: the last line owed to a watch that starts after the end
        self.started = None
        if not later:
            self.start()

    def start(self):
        """The order to the Pi. After the frame's end: nothing is started."""
        if self.stop.is_set():
            return
        unit, token = self.unit, self.token
        try:
            self.p = subprocess.Popen(["bash", "-c", CUT_SSH_SCRIPT, "draws-unit-watch", unit.upstream_env,
                                       watch_pi_script(), token, "watch"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=unit.child_env())
        except OSError:
            self.answered.set()
            return
        self.started = time.monotonic()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._beat, daemon=True).start()
        if self.stop.is_set():  # the frame ended while this started
            self._close(self.farewell)

    def _read(self):
        try:
            for line in self.p.stdout:
                said = line.decode(errors="replace").strip()
                if said == "WATCH ready":
                    self.ready.set()
                elif said == "WATCH cut":
                    self.cut = True
                    self.answered.set()
                elif said in ("WATCH end", "WATCH limit"):
                    self.quiet = True
                    self.answered.set()
        finally:
            self.answered.set()
            self.p.wait()

    def _line(self, data):
        with self.lock:
            try:
                self.p.stdin.write(data)
                self.p.stdin.flush()
            except (OSError, ValueError):
                pass

    def _beat(self):
        while not self.stop.wait(WATCH_BEAT_S):
            self._line(b"beat\n")

    def drop(self):
        """No more lines, and no "end": the watch cuts what is left of the frame after its silence."""
        self.stop.set()
        self._close(None)

    def _close(self, line):
        if self.p is not None:
            if line:
                self._line(line)
            with self.lock:
                try:
                    self.p.stdin.close()
                except (OSError, ValueError):
                    pass

    def end(self):
        """The frame is over: "end". The answer is waited for from a watch that was ready, or that was started
        longer ago than its silence (it may have cut, with its lines held up by a gap). True when what it says
        is judged: a short frame's watch that says "ready" only now is not."""
        ready = self.ready.is_set()
        waits = ready or (self.started is not None and time.monotonic() - self.started > WATCH_SILENCE_S)
        self.farewell = b"end\n"
        self.stop.set()
        if self.p is not None:
            self._line(b"end\n")
            if waits:
                self.answered.wait(WATCH_END_S)
        self._close(None)
        return ready or (waits and (self.ready.is_set() or self.cut))


def kill_tree(pid):
    """SIGKILL this host's process pid and every process under it."""
    under = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open(f"/proc/{d}/stat", "rb") as f:
                    parent = int(f.read().rsplit(b")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            under.setdefault(parent, []).append(int(d))
    family = [pid]
    for one in family:
        family.extend(under.get(one, []))
    for one in family:
        try:
            os.kill(one, signal.SIGKILL)
        except OSError:
            pass


def run_unless(give_up, argv, timeout_s, env):
    """subprocess.run as _send uses it, and ended as well when give_up is set: draws-send then did not end
    by itself after a cut order, and its result is that of a program that was killed."""
    end = float("inf") if timeout_s is None else time.monotonic() + timeout_s  # None: as subprocess.run, no limit
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, env=env) as p:
        while True:
            try:
                out, err = p.communicate(timeout=max(0.0, min(0.2, end - time.monotonic())))
                return subprocess.CompletedProcess(argv, p.returncode, out, err)
            except subprocess.TimeoutExpired:
                if give_up.is_set():
                    kill_tree(p.pid)
                    return subprocess.CompletedProcess(argv, -signal.SIGKILL, "", "")
                if time.monotonic() >= end:
                    p.kill()
                    raise


class CutReport:
    """One cut order's answer. proven: our processes are gone, the transmit lock is free and the PTT pin
    was read low, each said by the Pi. at: the Pi's time just before the first PTT off, or None when no
    answer came. found: the send program's processes found, gone, lock, pin: as said, or None."""

    def __init__(self, stdout="", code=None, limit=False):
        said = {}
        for line in (stdout or "").splitlines():
            w = line.split(None, 2)
            if len(w) >= 2 and w[0] == "CUT":
                said[w[1]] = w[2] if len(w) == 3 else ""
        self.code = code
        self.dogs = set(re.findall(r"^CUT dog ([0-9]{1,9}:[0-9]{1,20})$", stdout or "", re.MULTILINE))
        at = said.get("at", "")
        self.at = at if TX_TIME_RE.fullmatch(at) else None
        found = said.get("found", "")
        self.found = int(found) if found.isdigit() else None
        self.gone = said.get("gone") if said.get("gone") in ("yes", "no") else None
        self.lock = said.get("lock") if said.get("lock") in ("free", "held", "unknown") else None
        level = re.search(r"\|\s*(lo|hi)\b", said.get("pin", ""))
        self.pin = level[1] if level else None
        self.proven = (code == 0 and "end" in said and self.gone == "yes" and self.lock == "free"
                       and self.pin == "lo")
        # The script may still run on the Pi: it reached the order's limit, or began and was not heard out.
        self.open = "end" not in said and (limit or self.at is not None)


class Frame:
    """One frame of the unit that is ordered and not ended, as EMCON stops it. Made by the controller when
    it orders the frame, and given to DrawsUnit.send. cut() may come from any thread, at any time. It waits
    for no thread and no lock that the send holds: self.lock guards two flags only.

    go: the frame's go file; cut() removes it, so a Pi that has not keyed gets no go. None: the Pi asks
    no go? for this frame (an ALE answer or acknowledgment), so it can still start after a cut order that
    found nothing. live: draws-send runs, or ended with no word from the Pi (the connection was lost), so
    the frame may still be on the air."""

    def __init__(self, unit, go=None, log=None):
        self.unit, self.go, self.log = unit, go, log
        self.token = secrets.token_hex(16)
        self.lock = threading.Lock()
        self.ordered = threading.Event()  # a cut is ordered
        self.tried = threading.Event()  # the first cut order is answered, or none is made
        self.settled = threading.Event()  # no more cut orders are made
        self.stop = threading.Event()  # no more cut orders are needed: the Pi said not keyed
        self.over = threading.Event()  # the frame is ended: the controller's watch ends
        self.wake = threading.Event()  # the controller's watch asks at once
        self.ended = threading.Event()  # draws-send has ended
        self.lost = False  # and with no word from the Pi
        self.found = False  # a cut order found the frame's send program
        self.dogs = set()  # its watchdogs that a cut order noted, "pid:start time"
        self.open = False  # a cut order's script may still run on the Pi
        self.open_until = 0.0  # and cannot any more from then on (time.monotonic())
        self.sure = False  # draws-send says that nothing was keyed
        self.ats = []  # the Pi's times before the first PTT off of each answered cut order
        self.unheard = False  # an order gave no such time: it may have given PTT off at any moment
        self.give_up = threading.Event()  # draws-send did not end after the cut orders: it is ended here
        self.live = False  # draws-send runs, or ended without the Pi's word
        self.until = None  # the watch of a live frame ends then (time.monotonic())
        self.cause = None
        self.proven = False
        # For GoAnswer. may_go(quick): None while EMCON is off now, else the cause, in the operator's words.
        # quick: an answer or an acknowledgment, whose reply window is short.
        self.may_go, self.quick = None, False
        self.had_go = False  # draws-send got a go file, so the Pi asks go?
        self.asks = False  # and it is a FIFO: "go" is written only by GoAnswer
        self.go_written = False
        self.asked = False  # and draws-send has asked for the answer

    def unasked_code(self, out):
        """Exit 2 or 3 after a confirmed copy, this frame not asked, and no go? from this Pi since gale-rx started:
        a Pi that does not ask can have keyed, as bash's false 2 after PTT off says."""
        return (out.code in (2, 3) and out.verified and not self.asked
                and (self.unit is None or self.unit.upstream_env not in PI_ASKS))

    def refuse(self, cause):
        """EMCON found at go?: no go, so nothing is keyed and there is nothing to cut."""
        with self.lock:
            if self.ordered.is_set():
                return
            self.cause = cause
            self.tried.set()
            self.settled.set()
            self.ordered.set()

    def cut(self, cause):
        """Stop this frame: no start, and a cut of what is on the Pi. cause: the words the operator reads.
        Only the first call does anything."""
        with self.lock:
            if self.ordered.is_set():
                return
            self.cause = cause
            self.ordered.set()
            live = self.live
        if self.go:
            try:
                os.unlink(self.go)
            except FileNotFoundError:
                pass
            except OSError:
                self.go = None  # it is still there: the Pi can still get a go
        if live:
            threading.Thread(target=self._orders, daemon=True).start()
        else:
            self.tried.set()
            self.settled.set()

    def begin(self):
        """Just before draws-send: False when a cut is ordered already, and nothing is sent."""
        with self.lock:
            if self.ordered.is_set():
                return False
            self.live = True
            return True

    def _orders(self):
        end, n, out, plain, hung = time.monotonic() + CUT_LIMIT_S, 0, 0, False, False
        done = queue.Queue()

        def order(plain):
            nonlocal n, out
            n, out = n + 1, out + 1
            # after: this order starts after draws-send ended
            threading.Thread(target=lambda k=n, after=self.ended.is_set(), dogs=sorted(self.dogs):
                             done.put((k, after, self.unit.cut_order(self.token, plain=plain, dogs=dogs))),
                             daemon=True).start()

        def heard():
            nonlocal out
            got = done.get()
            out -= 1
            self._heard(*got)
            return got
        try:
            while not self.stop.is_set():
                order(plain)
                if n == 1:
                    try:
                        done.put(done.get(timeout=CUT_HEDGE_S))
                    except queue.Empty:  # the held connection may hang: a second order beside the first
                        hung = True
                        order(True)
                _k, after, rep = heard()
                if self.proven or time.monotonic() >= end:
                    break
                if after and rep.proven and not (self.lost and self.go is None):
                    break  # nothing is left to stop, and nothing was found: "not known"
                if (rep.lock == "held" and rep.pin == "lo" and rep.gone == "yes"
                        and (self.found or (after and not (self.lost and self.go is None)))):
                    break  # another program holds the lock: each further PTT off would cut it. "not known"
                # After an order that got no answer, one goes over a connection of its own: the held one
                # may be the lost one.
                answered = rep.code == 0
                plain = hung or (not answered and not plain)
                early = answered and not self.found and not after and self.go is None
                self.stop.wait(CUT_EARLY_S if early else CUT_EVERY_S)
            while out:  # no frame is ended while an order runs
                heard()
            # With a proof from another order, or nothing keyed, a lost script is waited out: no halt.
            if self.open and (self.proven or self.sure):
                time.sleep(max(0.0, self.open_until - time.monotonic()))
                self.open = False
            # A local draws-send that still does not end is ended here, so the frame gets its result.
            if not self.stop.is_set() and not self.ended.wait(CUT_END_S):
                self.give_up.set()
        finally:
            self.tried.set()
            self.settled.set()

    def _heard(self, n, after, rep):
        """One cut order's answer."""
        # Orders run side by side: any one may have given the first PTT off.
        if rep.at:
            self.ats.append(rep.at)
        else:
            self.unheard = True
        self.found = self.found or bool(rep.found)
        self.dogs |= rep.dogs
        if rep.open:
            self.open, self.open_until = True, time.monotonic() + CUT_LOST_S
        # "cut" only when an order found the frame's send program: finding nothing shows nothing, as the frame
        # may have gone to its end, or not have started yet.
        proven = rep.proven and self.found
        self.proven = self.proven or proven
        if self.log:
            self.log("unit-cut", ok=proven, why_code="cut" if proven else "not-known", attempt=n, exit=rep.code,
                     found=rep.found, gone=rep.gone, lock=rep.lock, pin=rep.pin)
        self.tried.set()

    def settle(self, out):
        """draws-send has ended with out: the Outcome as it stands when a cut was ordered."""
        with self.lock:
            ordered = self.ordered.is_set()
            # After a cut order an exit code alone is no proof of "not keyed": a program that is cut can end
            # with a code from before PTT on. Proof: draws-send never ran, or keyed nothing by design (dry run),
            # or the copy failed (10), or the go? was answered stop (4), or no "go" was written to it.
            if ordered and out.keyed is False and not (
                    out.dry or out.unkeyed or out.code is None or out.code == 10 or (out.code == 4 and self.had_go)
                    # an unconfirmed copy proves nothing once "go" may have been written (a plain go file: maybe)
                    or (out.code == 2 and not out.verified and not (self.go_written or (self.had_go and not self.asks)))
                    or (self.asks and not self.go_written and not self.unasked_code(out))):
                out = Outcome(None, out.code, MAY_HAVE_GONE.format(code=out.code), started=out.started,
                              ended=out.ended, tx=out.tx, copy_end=out.copy_end)
            self.live = self.lost = out.keyed is None  # every end that is not known
        self.sure = out.keyed is False
        self.ended.set()
        if not ordered:
            return out

        unknown = ": not known, may have gone out. " + HALTED_NOW

        def orders_ended():
            """No result before the cut orders have stopped, so none reaches the next frame's PTT."""
            return self.settled.wait(CUT_LIMIT_S + 2 * CUT_ORDER_TIMEOUT_S + CUT_END_S + CUT_LOST_S) and not self.open

        def said(keyed, state, why):
            if state != "not known" and not orders_ended():
                keyed, state, why = None, "not known", unknown
            # The core puts "not keyed by the station controller: " before a refused send: a cut says so first.
            fact = "cut on the air: " if state == "cut" else ""
            got = Outcome(keyed, out.code, f"{fact}{self.cause}{why}", started=out.started, ended=out.ended,
                          tx=out.tx, copy_end=out.copy_end)
            got.emcon = state
            return got
        if out.keyed is False:  # the Pi said so, or draws-send never ran
            self.stop.set()
            return said(False, "not keyed", ": the frame was stopped before PTT on, and nothing was keyed")
        self.tried.wait(CUT_ORDER_TIMEOUT_S + 2)
        # Exit 0 alone says nothing after a cut order: PTT off leaves the program to run on and end well.
        ptt_off = (out.tx or {}).get("ptt_off")
        if ptt_off and self.ats and ptt_off < min(self.ats):
            self.stop.set()  # no further order: its PTT off could reach the next frame
        orders_ended()
        # "run to its end" only when the program's PTT off came before the earliest that any order can have
        # given, and each order was heard. Whatever ended the program after its PTT off.
        if ptt_off and self.settled.is_set() and not self.unheard and self.ats and ptt_off < min(self.ats):
            return said(True, "run to its end", ", after the Pi's PTT off: the frame ran to its end")
        if self.proven:
            # No "go" was written, so the Pi never raised PTT: no transmit line and no "may have gone out" say
            # otherwise. It needs a Pi that asks go?, as the other such proofs.
            seen = self.asked or (self.unit is not None and self.unit.upstream_env in PI_ASKS)
            if self.asks and not self.go_written and out.tx is None and not out.pi_may and seen:
                self.live = self.lost = False
                return said(False, "not keyed", ": the frame was stopped before PTT on, and nothing was keyed")
            return said(False, "cut",
                        ". Part or all of the frame may have gone out. PTT is off (the Pi's pin reads low).")
        return said(None, "not known", unknown)


class Outcome:
    """draws-send's result as the controller reads it: keyed (True, False, or None for may have
    gone out), the exit code, a fixed sentence, and for a dry run the sha256 draws-send said it
    would compare the Pi's copy with. started and ended: this host's wall clock (time.time()) when
    draws-send was started and when it ended, None when it was not run. tx: draws-txwav's tx line
    as parse_tx reads it, or None."""

    def __init__(self, keyed, code, why, dry=False, dry_sha=None, started=None, ended=None, tx=None, copy_end=None,
                 verified=False, said="", pi_may=False):
        self.copy_end = copy_end
        # draws-send's copy was confirmed; the programs' own last words; draws-txwav said "may have gone out"
        self.verified, self.said, self.pi_may = verified, said, pi_may
        self.unkeyed = False  # proven here: no "go" reached the Pi
        self.keyed, self.code, self.why, self.dry, self.dry_sha = keyed, code, why, dry, dry_sha
        self.started, self.ended, self.tx = started, ended, tx
        self.emcon = None  # after a cut order: "not keyed", "cut", "run to its end" or "not known"
        self.held = False  # set by the caller: the order rode the held-open connection's settings


TX_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")  # draws-txwav's date +%...%3NZ
TX_PLAYERS = ("held", "aplay")  # draws-txwav's player: the held-open device (draws-txplay), or aplay


def parse_tx(stdout):
    """draws-txwav's tx line in draws-send's output (phoenix_nest_mars stations/draws-pi/bin/draws-txwav:
    {"event":"tx","port","file","audio_s","ptt_order","ptt_on","play_start","ptt_off","lead_ms","player"}), the
    last one: {"ptt_order", "ptt_on", "play_start", "ptt_off", "audio_s", "lead_ms", "player"}, the Pi's UTC times to
    the millisecond, the audio's length in seconds, the PTT lead set (PTT_LEAD_MS, whole ms, 0 to 1000), and the
    player, "held" (play_start is when its first frame reached the DAC) or "aplay" (play_start is when aplay was
    started), each None when it is not in its form or not in the line (a draws-txwav before the held player gives no
    play_start; one before the PTT lead's stamps gives no ptt_order or lead_ms, and its ptt_on is taken before PTT is
    asked on, where ptt_order is now). None when there is no tx line. Nothing else of the line is kept."""
    for line in reversed((stdout or "").splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("event") != "tx":
            continue
        out = {}
        for k in ("ptt_order", "ptt_on", "play_start", "ptt_off", "go_at"):
            v = rec.get(k)
            out[k] = v if isinstance(v, str) and TX_TIME_RE.fullmatch(v) else None
        if out["go_at"] is None:
            del out["go_at"]  # go_at: when draws-txwav read go, before PTT on (asked only with a go file)
        lead = rec.get("lead_ms")
        out["lead_ms"] = lead if isinstance(lead, int) and not isinstance(lead, bool) and 0 <= lead <= 1000 else None
        out["player"] = rec.get("player") if rec.get("player") in TX_PLAYERS else None
        a = rec.get("audio_s")
        if isinstance(a, str):
            try:
                a = float(a)
            except ValueError:
                a = None
        out["audio_s"] = float(a) if isinstance(a, (int, float)) and not isinstance(a, bool) and 0 <= a < 1e6 else None
        return out
    return None


def settable(hz, mode, row=None):
    """None when (hz, mode) may be ordered to the unit; the reason otherwise. Orders nothing. The
    unit's own check is its authorised channel list, on the Pi; this one is the controller's: HF
    (radio_drivers.FREQ_RANGE_HZ) inside the row's range, whole 10 Hz steps, mode DIG."""
    if mode not in radio_drivers.STATION_MODES:
        return f"mode {mode} is not set on the 857Draws unit: DIG only (the operator's panel setting)"
    if not isinstance(hz, int) or isinstance(hz, bool):
        return "the dial is not a whole number of hertz"
    lo, hi = radio_drivers.FREQ_RANGE_HZ
    if row is not None:
        lo, hi = max(lo, row["freq_range_hz"][0]), min(hi, row["freq_range_hz"][1])
    if not lo <= hz <= hi:
        return "the dial is outside the 857Draws unit's range"
    if hz % STEP_HZ:
        return f"the dial is not a whole {STEP_HZ} Hz step (draws-setfreq takes no other)"
    return None


def read_env_names(path):
    """The names the unit's settings file sets (KEY=...), for the preflight. Values are not kept."""
    names = set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                names.add(s.split("=", 1)[0].strip())
    return names


def wav_seconds(path):
    """The WAV's length in seconds (header only)."""
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


class DrawsUnit:
    """The 857Draws unit, driven through its helpers. tune() and read() stand where a CAT
    family's driver stands in gale-rx (radio_drivers.Driver); send() stands where the order to
    gale-key stands. No port is opened here."""

    offers_rx_status = False  # no S-meter read: the Pi's helpers offer none

    def __init__(self, upstream_env, setfreq=DEFAULT_SETFREQ, send_bin=DEFAULT_SEND, env=None,
                 setfreq_timeout_s=SETFREQ_TIMEOUT_S, hold=None):
        self.upstream_env = os.path.expanduser(upstream_env)
        self.setfreq = setfreq
        self.send_bin = os.path.expanduser(send_bin)
        self.env = env  # the helpers' environment (tests: DRAWS_SSH); None: this process's
        self.setfreq_timeout_s = setfreq_timeout_s
        self.hold = hold  # a Hold: every order rides one held-open connection; None: plain ssh
        self.master = None  # the master as last checked (hold_check): True, False, or None before a check
        self.master_at = None  # when (time.time()) it was last checked
        self.last = None  # (hz, mode) the unit last read back after a set by this controller
        self.orders = 0

    def hold_refusal(self):
        """None when the orders ride the held-open connection; else why they go over plain ssh."""
        if self.hold is None:
            return "draws-ssh-hold is not yes in gale-rx.conf"
        return self.hold.refusal()

    def child_env(self, dry=False):
        """The helpers' environment: this process's, without a DRAWS_DRY_RUN, DRAWS_SSH or held-open
        setting that this driver did not set (tests set DRAWS_SSH through env). With a Hold whose
        directory can be used, DRAWS_SSH is draws_ssh_held, which runs the ssh DRAWS_SSH named."""
        e = {k: v for k, v in os.environ.items()
             if k not in ("DRAWS_DRY_RUN", "DRAWS_SSH", "DRAWS_UPSTREAM_ENV") + _HELD_ENV}
        e.update(self.env or {})
        e["DRAWS_UPSTREAM_ENV"] = self.upstream_env
        if self.hold is not None and self.hold.refusal() is None:
            e["DRAWS_SSH_REAL"] = e.get("DRAWS_SSH") or "ssh"
            e["DRAWS_SSH"] = HELD_SSH
            e["DRAWS_SSH_CONTROL"] = self.hold.control
            e["DRAWS_SSH_PERSIST"] = str(self.hold.persist)
        if dry:
            e["DRAWS_DRY_RUN"] = "1"
        return e

    def hold_check(self):
        """ssh -O check on the master's socket (local: nothing reaches the Pi). Sets and returns master:
        True when a master runs, False when none does or the check failed, None without a usable Hold."""
        if self.hold_refusal() is not None:
            self.master, self.master_at = None, time.time()
            return None
        try:
            p = subprocess.run(["bash", "-c", HOLD_CHECK_SCRIPT, "draws-unit-hold", self.upstream_env],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=HOLD_CHECK_TIMEOUT_S, env=self.child_env())
            self.master = p.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            self.master = False
        self.master_at = time.time()
        return self.master

    def hold_view(self):
        """For status: {"configured", "held", "why"}. held: True when a master was running at the last
        check, False when the orders go over plain ssh, None before the first check. why says why the
        orders are not held ("" when they are)."""
        why = self.hold_refusal()
        if why is not None:
            return {"configured": self.hold is not None, "held": False, "why": why}
        if self.master is None:
            return {"configured": True, "held": None, "why": "not checked yet: the first order opens the held-open connection"}
        if not self.master:
            return {"configured": True, "held": False,
                    "why": "no held-open connection at the last check: the next order opens one, else it goes over plain ssh"}
        return {"configured": True, "held": True, "why": ""}

    def audio_inventory(self):
        """Read the Pi's PCM metadata through the existing SSH transport."""
        if not os.access(self.upstream_env, os.R_OK):
            raise CatError("the radio head's settings file cannot be read")
        command = "exec /usr/bin/python3 -I /usr/local/lib/greybeard-ale/alsa_inventory.py"
        try:
            reply = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, command],
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   timeout=self.setfreq_timeout_s, env=self.child_env())
        except (subprocess.TimeoutExpired, OSError):
            raise CatError("the radio head did not answer the audio inventory request") from None
        if reply.returncode != 0:
            raise CatError(f"the radio-head audio inventory exited {reply.returncode}")
        try:
            rows = json.loads(reply.stdout)["audio"]
            if not isinstance(rows, list):
                raise ValueError
            endpoints = {}
            for row in rows:
                card, device = row["card"], row["device"]
                capture, playback = row["capture"], row["playback"]
                if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", card)
                        or type(device) is not int or device < 0
                        or type(capture) is not bool or type(playback) is not bool
                        or not (capture or playback) or (card, device) in endpoints):
                    raise ValueError
                endpoints[card, device] = dict(card=card, device=device, capture=capture, playback=playback)
        except (KeyError, TypeError, ValueError):
            raise CatError("the radio head returned an invalid audio inventory") from None
        return [endpoints[key] for key in sorted(endpoints)]

    def audio_run(self, args):
        """The Pi's mixer, through the same transport and the same helper as the inventory: args is
        ["levels", CARD] or ["set", CARD, CONTROL, DIRECTION, PERCENT]. Returns the helper's JSON object
        ({"ok", "why", "controls", ...}); a helper that answers exit 1 has answered, with its why."""
        if not os.access(self.upstream_env, os.R_OK):
            raise CatError("the radio head's settings file cannot be read")
        if not args or args[0] not in ("levels", "set") or not all(isinstance(a, str) for a in args):
            raise CatError("the radio head's mixer takes levels CARD or set CARD CONTROL DIRECTION PERCENT")
        command = "exec /usr/bin/python3 -I /usr/local/lib/greybeard-ale/alsa_inventory.py " + " ".join(shlex.quote(a) for a in args)
        try:
            reply = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, command],
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   timeout=self.setfreq_timeout_s, env=self.child_env())
        except (subprocess.TimeoutExpired, OSError):
            raise CatError("the radio head did not answer the mixer request") from None
        if reply.returncode not in (0, 1):
            raise CatError(f"the radio-head mixer helper exited {reply.returncode}")
        try:
            out = json.loads(reply.stdout)
            if not isinstance(out, dict) or type(out.get("ok")) is not bool or not isinstance(out.get("controls"), list):
                raise ValueError
        except ValueError:
            raise CatError("the radio head returned an invalid mixer answer") from None
        return out

    def power_down(self):
        """Har UPS stop only. Use the same bounded SSH link as other unit orders."""
        subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env,
                        "sudo -n /usr/bin/systemctl poweroff"], env=self.child_env(),
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=9, check=True)

    def tune(self, hz, mode):
        """draws-setfreq HZ DIG on the Pi, over ssh, the dial on standard input. Returns what the
        unit read back, (hz, "DIG") for PKTUSB, else (hz, the mode as Hamlib names it), for the
        caller to compare. Raises Refused for a dial the unit or this check refuses (the dial is
        not changed), CatError when the order failed or its outcome is not known."""
        why = settable(hz, mode)
        if why:
            raise Refused(why)
        if not os.access(self.upstream_env, os.R_OK):
            raise CatError("the 857Draws unit's settings file (upstream.env) cannot be read")
        # Mode is part of each channel's setup, set by CAT (roadmap D12; Alex, 2026-11-29): the
        # unit's helper sets DIG with the dial when given DIG, its addition to draws-setfreq HZ.
        remote = f"read -r hz && exec {shlex.quote(self.setfreq)} \"$hz\" DIG"
        self.orders += 1
        try:
            p = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, remote],
                               input=f"{hz}\n", capture_output=True, text=True, timeout=self.setfreq_timeout_s,
                               env=self.child_env())
        except subprocess.TimeoutExpired:
            self.last = None
            raise CatError(f"draws-setfreq did not answer within {self.setfreq_timeout_s:g} s: "
                           "the unit's dial is not known")
        except OSError as e:
            raise CatError(f"draws-setfreq could not be run ({type(e).__name__})")
        if p.returncode == 8:
            raise Refused(SETFREQ_WHY[8])
        if p.returncode == 2:
            raise Refused(SETFREQ_WHY[2])
        rec = None
        for line in reversed(p.stdout.strip().splitlines()):
            try:
                rec = json.loads(line)
                break
            except ValueError:
                continue
        if p.returncode in (0, 4, 5) and isinstance(rec, dict) and rec.get("event") == "freq" \
                and isinstance(rec.get("read_hz"), int) and isinstance(rec.get("mode"), str) \
                and rec.get("set_hz") == hz and rec.get("ok") is (p.returncode == 0):
            got = (rec["read_hz"], radio_mode.DIG if rec["mode"] == DATA_MODE else rec["mode"][:16])
            self.last = got if p.returncode == 0 else None
            return got
        self.last = None
        if p.returncode in (0, 4, 5):
            raise CatError(f"draws-setfreq exit {p.returncode} gave no read back the controller can use")
        raise CatError(SETFREQ_WHY.get(p.returncode, f"draws-setfreq ended with exit {p.returncode}"))

    def read(self):
        """What the unit read back after this controller's last set (draws-setfreq reads the dial
        and the mode back inside the Pi's transmit lock). The unit's helpers have no read-only
        order: CatError before the first set."""
        if self.last is None:
            raise CatError("the 857Draws unit has not been set by this controller since it started")
        return self.last

    def gate(self, op, text=None):
        """One order to the unit's gate, the Pi's tx-enabled file: read, write (text, the lines to
        write) or remove. Returns the file as read back afterwards, a Gate. Raises GateError when
        the order failed or its outcome is not known. Nothing here keys."""
        if op not in GATE_SCRIPTS or (op == "write") != (text is not None):
            raise ValueError("gate: read, write with text, or remove")
        if not os.access(self.upstream_env, os.R_OK):
            raise GateError("the 857Draws unit's settings file (upstream.env) cannot be read")
        try:
            p = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, GATE_SCRIPTS[op]],
                               input=text or "", capture_output=True, text=True, timeout=GATE_TIMEOUT_S,
                               env=self.child_env())
        except subprocess.TimeoutExpired:
            raise GateError(f"the 857Draws unit's gate did not answer within {GATE_TIMEOUT_S:g} s: its state is not known")
        except OSError as e:
            raise GateError(f"the order to the 857Draws unit's gate could not be run ({type(e).__name__})")
        if p.returncode == 255:
            raise GateError("ssh to the unit failed: the gate's state is not known")
        if p.returncode != 0:
            raise GateError(f"the order to the 857Draws unit's gate failed (exit {p.returncode}: ssh, sudo -n or "
                            "station.env on the Pi)")
        return parse_gate(p.stdout)

    def read_eeprom(self, addrs):
        """Read EEPROM (BB) of the unit's radio at each address, through rigctld on the Pi
        (EEPROM_PI_PROG), over the same ssh as the tune. Returns {addr: (b1, b2)}, b2 None when
        rigctld's answer cannot give it (parse_send_raw). Read only. Raises Refused for an address
        this check or the Pi refuses (nothing sent), CatError when the read failed or a
        transmission held the lock."""
        self._dig_pair = None
        if not isinstance(addrs, (list, tuple)) or not 1 <= len(addrs) <= EEPROM_READ_MAX:
            raise Refused(f"read EEPROM: 1 to {EEPROM_READ_MAX} addresses")
        for a in addrs:
            radio_drivers.check_eeprom_addr(a)
            if 0x08 in (a >> 8, a & 0xFF) or 0xBE in (a >> 8, a & 0xFF):
                raise Refused("read EEPROM: an address holding byte 08 or BE is never sent")
        if not os.access(self.upstream_env, os.R_OK):
            raise CatError("the 857Draws unit's settings file (upstream.env) cannot be read")
        remote = "exec /usr/bin/python3 -I -c " + shlex.quote(EEPROM_PI_PROG)
        try:
            p = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, remote],
                               input="".join(f"{a:04X}\n" for a in addrs), capture_output=True, text=True,
                               timeout=EEPROM_TIMEOUT_S, env=self.child_env())
        except subprocess.TimeoutExpired:
            raise CatError(f"the unit's EEPROM read did not answer within {EEPROM_TIMEOUT_S:g} s")
        except OSError as e:
            raise CatError(f"the unit's EEPROM read could not be run ({type(e).__name__})")
        if p.returncode == 2:
            raise Refused("the 857Draws unit refused the EEPROM read's addresses: nothing was sent")
        if p.returncode == 6:
            raise CatError("a transmission is running on the unit (its transmit lock is held): nothing was sent")
        if p.returncode == 255:
            raise CatError("ssh to the unit failed: the EEPROM was not read")
        if p.returncode != 0:
            raise CatError(f"the unit's EEPROM read ended with exit {p.returncode}")
        got = {}
        for line in p.stdout.splitlines():
            w = line.split()
            if len(w) == 2 and re.fullmatch(r"[0-9A-F]{4}", w[0]) and int(w[0], 16) in addrs:
                a = int(w[0], 16)
                if w[1] == "-":
                    raise CatError(f"rigctld on the unit did not answer the EEPROM read at {a:04X}")
                try:
                    got[a] = parse_send_raw(bytes.fromhex(w[1]))
                except ValueError:
                    raise CatError("the unit's EEPROM read gave a line not in its form")
        missing = [a for a in addrs if a not in got]
        if missing:
            raise CatError(f"the unit's EEPROM read gave no answer for {missing[0]:04X}")
        self._dig_pair = got.get(radio_drivers.DIG_PAIR)
        return got

    def _pi_run(self, prog, stdin, what):
        """One program on the Pi over the unit's ssh (TX meter alone runs during TX): its stdout, or CatError
        (the lock held, ssh failed, a timeout) or Refused (the Pi's own check refused: nothing was sent)."""
        if not os.access(self.upstream_env, os.R_OK):
            raise CatError("the 857Draws unit's settings file (upstream.env) cannot be read")
        remote = "exec /usr/bin/python3 -I -c " + shlex.quote(prog)
        try:
            p = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, remote], input=stdin,
                               capture_output=True, text=True, timeout=EEPROM_TIMEOUT_S, env=self.child_env())
        except subprocess.TimeoutExpired:
            raise CatError(f"the unit's {what} did not answer within {EEPROM_TIMEOUT_S:g} s")
        except OSError as e:
            raise CatError(f"the unit's {what} could not be run ({type(e).__name__})")
        if p.returncode == 2:
            raise Refused(f"the 857Draws unit refused the {what}: nothing was sent")
        if p.returncode == 6:
            raise CatError("a transmission is running on the unit (its transmit lock is held): nothing was sent")
        if p.returncode == 255:
            raise CatError(f"ssh to the unit failed: the {what} was not made")
        if p.returncode != 0:
            raise CatError(f"the unit's {what} ended with exit {p.returncode}")
        return p.stdout

    def write_eeprom(self, addr, d1, d2):
        """THE UNIT'S EEPROM WRITE (BC), for the front end only (radio_drivers.FRONTEND_MASKS): d1 to addr, d2
        to the next byte, through rigctld on the Pi (EEPROM_WRITE_PI_PROG). Refused here for any other address
        (nothing sent), and again on the Pi. The radio's one-byte acknowledgement is read; the caller reads the pair back."""
        radio_drivers.frame_write_eeprom(addr, d1, d2)  # the allow-list's own check, and BE
        if addr == radio_drivers.DIG_PAIR:
            radio_drivers.check_dig_write(self, d1, d2)
        if 0x08 in (addr >> 8, addr & 0xFF, d1, d2) or 0xBE in (addr >> 8, addr & 0xFF, d1, d2):
            raise Refused("write EEPROM: a frame holding byte 08 or BE is never sent")
        out = self._pi_run(EEPROM_WRITE_PI_PROG, f"{addr:04X} {d1:02X} {d2:02X}\n", "EEPROM write")
        if not out.startswith("WROTE "):
            raise CatError("the unit's EEPROM write did not reach rigctld")
        try:
            ack = bytes.fromhex(out.split()[2]).decode("ascii", "replace")
        except (IndexError, ValueError):
            ack = ""
        if not re.fullmatch(r"0x[0-9a-f]{2} ?\n?", ack):
            # no acknowledgement byte was read: one may still come, and the next read would be one byte off
            raise CatError("the unit's EEPROM write got no acknowledgement byte from the radio")
        return out.strip()

    meter_model_ok = False

    @property
    def offers_tx_meter(self):
        return self.meter_model_ok and self.hold_refusal() is None and os.access(self.upstream_env, os.R_OK)

    def check_tx_meter(self):
        """Check the held path and rigctld's model. Return the refusal for the controller's log."""
        self.meter_model_ok = False
        why = self.hold_refusal()
        if why:
            return why
        try:
            model = self._pi_run(TX_METER_PI_PROG, "model", "TX meter model").strip()
        except (CatError, Refused) as e:
            return str(e)
        if not re.fullmatch(r"FT-8[59]7D?", model):
            return "rigctld did not identify an FT-857 or FT-897"
        self.meter_model_ok = True
        return None

    def read_tx_meter(self):
        """F7, then BD only while keyed, in one held SSH order."""
        if not self.offers_tx_meter:
            raise Refused("no held FT-857/897 TX meter")
        prog = TX_METER_PI_PROG
        for name, frame in (("STATUS_FRAME", radio_drivers.FRAME_READ_TX_STATUS),
                            ("METER_FRAME", radio_drivers.FRAME_READ_TX_METER)):
            checked = radio_drivers.yaesu5_check_frame(radio_drivers.guard(frame), set(), tx_meter=True)
            prog = prog.replace(name, ":".join(f"0x{b:02X}" for b in checked))
        try:
            raw = self._pi_run(prog, "", "TX meter read").split()
        except (CatError, Refused):
            self.meter_model_ok = False
            raise
        if len(raw) < 2 or not re.fullmatch("[0-9]{19}", raw[-1]) or not re.fullmatch("[0-9a-f]{2}", raw[0]):
            raise CatError("invalid TX status")
        sample_at = int(raw.pop()) / 1e9
        row = dict(radio_drivers.decode_tx_status(int(raw[0], 16)), pwr=None, alc=None, swr=None, mod=None,
                   hex=" ".join(raw), sample_at=sample_at)
        if row["ptt_tx"]:
            if len(raw) != 2 or not re.fullmatch("[0-9a-f]{4}", raw[1]):
                raise CatError("invalid TX meter")
            row.update(radio_drivers.decode_tx_meter(*bytes.fromhex(raw[1])))
        elif len(raw) != 1:
            raise CatError("unexpected TX meter while receiving")
        return row

    def read_smeter(self):
        """One raw Read RX Status (E7) of the unit's radio: the S-meter, bits 3-0 (the same byte gale-rx reads on
        a CAT radio). Receive only, read only; CatError when rigctld gave no byte."""
        out = self._pi_run(SMETER_PI_PROG, "", "S-meter read")
        w = out.split()
        if len(w) != 2 or w[0] != "S" or w[1] == "-":
            raise CatError("the unit's S-meter read gave no answer")
        txt = bytes.fromhex(w[1]).decode("ascii", "replace").strip()
        m = re.fullmatch(r"0x([0-9a-f]{2})", txt) or re.fullmatch(r"0x([0-9a-f]{2}) ", txt)
        if not m:
            raise CatError("the unit's S-meter read is not in rigctld's form")
        return int(m.group(1), 16)

    def identify(self):
        """The unit's identity and a fresh frequency and mode read, through rigctld on the Pi (IDENT_PI_PROG),
        over the same ssh as the tune. Returns {"env_model": the Pi station.env's RIG_MODEL or None,
        "caps_model": the model rigctld runs, "caps_name": its Hamlib name, "hz", "mode": Hamlib's token}.
        Read only. Raises CatError when the read failed, a transmission held the lock, or a fact is missing.
        Nothing here prints or logs the dial."""
        if not os.access(self.upstream_env, os.R_OK):
            raise CatError("the 857Draws unit's settings file (upstream.env) cannot be read")
        remote = "exec /usr/bin/python3 -I -c " + shlex.quote(IDENT_PI_PROG)
        try:
            p = subprocess.run(["bash", "-c", SSH_SCRIPT, "draws-unit", self.upstream_env, remote],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=IDENT_TIMEOUT_S, env=self.child_env())
        except subprocess.TimeoutExpired:
            raise CatError(f"the unit's identity read did not answer within {IDENT_TIMEOUT_S:g} s")
        except OSError as e:
            raise CatError(f"the unit's identity read could not be run ({type(e).__name__})")
        if p.returncode == 6:
            raise CatError("a transmission is running on the unit (its transmit lock is held): nothing was sent")
        if p.returncode == 255:
            raise CatError("ssh to the unit failed: the radio was not read")
        if p.returncode != 0:
            raise CatError(f"the unit's identity read ended with exit {p.returncode}")
        kv = {}
        for line in p.stdout.splitlines():
            w = line.split()
            if len(w) == 2 and w[0] in ("ENV_MODEL", "CAPS_MODEL", "CAPS_NAME", "FREQ", "MODE"):
                kv[w[0]] = w[1]
        what = {"CAPS_MODEL": "the model rigctld runs", "CAPS_NAME": "the model's name",
                "FREQ": "the frequency", "MODE": "the mode"}
        for k, why in what.items():
            if kv.get(k, "-") == "-":
                raise CatError(f"rigctld on the unit did not answer {why}")
        if not kv["CAPS_MODEL"].isdigit() or not kv["FREQ"].isdigit():
            raise CatError("the unit's identity read gave a line not in its form")
        env = kv.get("ENV_MODEL", "-")
        return {"env_model": int(env) if env.isdigit() else None, "caps_model": int(kv["CAPS_MODEL"]),
                "caps_name": kv["CAPS_NAME"].replace("_", " "), "hz": int(kv["FREQ"]), "mode": kv["MODE"]}

    def diag(self):
        return {"orders": self.orders}

    def close(self):
        self.last = None

    def cut_order(self, token, plain=False, dogs=()):
        """One cut order to the Pi for the frame named by token (CUT_PI_SCRIPT). A CutReport, never an
        exception. plain: over a connection of its own, not the held-open one."""
        env = self.child_env()
        if plain:
            env["DRAWS_SSH_CONTROL"] = ""
        try:
            p = subprocess.run(["bash", "-c", CUT_SSH_SCRIPT, "draws-unit-cut", self.upstream_env, CUT_PI_SCRIPT,
                                token, "cut", *dogs], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace", timeout=CUT_ORDER_TIMEOUT_S, env=env)
        except subprocess.TimeoutExpired as e:
            got = e.stdout or ""
            return CutReport(got.decode(errors="replace") if isinstance(got, bytes) else got, limit=True)
        except OSError:
            return CutReport()
        return CutReport(p.stdout, p.returncode)

    def send(self, wav, timeout_s, dry=False, ale_answer=False, go=None, go_wait=False, frame=None):
        """draws-send WAV: one order for one file. An Outcome, never an exception. Never retried
        here or by the caller. With dry, draws-send runs with DRAWS_DRY_RUN=1: it prints the ssh
        orders it would give and contacts nothing; the Outcome's dry_sha is the sha256 it says it
        would compare the Pi's copy with. ale_answer: draws-send --ale-answer, for an ALE answer
        frame only (its PTT on skips the Pi's second DUMMY LOAD attestation check). go: a file on this host;
        draws-send then has draws-txwav ask go? just before PTT on, and answers go only while the file is there
        (DRAWS_SEND_GO; issue #95: a 5066 frame whose ALE link ended is not keyed). go_wait, with go: the timed go
        (DRAWS_SEND_GO_WAIT=1): draws-send holds its answer until the file's first line is go; stop, the file gone,
        or its hold (1.5 s) without a go is stop (exit 4), never a key. A radio head's prepared RLSU reply.
        frame: this order's Frame, for EMCON's cut. draws-send then gets the WAV under the frame's own name
        (a link beside it), and the Outcome says what a cut order came to (Outcome.emcon)."""
        if frame is None:
            return self._send(wav, timeout_s, dry, ale_answer, go, go_wait, None)
        named = os.path.join(os.path.dirname(os.path.abspath(wav)), f"tx-{frame.token}.wav")
        try:
            os.symlink(os.path.abspath(wav), named)
        except OSError as e:
            return Outcome(False, None, f"the frame could not be given its own name ({type(e).__name__}): "
                                        "nothing was keyed")
        try:
            if not frame.begin():
                out = Outcome(False, None, f"{frame.cause}: nothing was ordered to the 857Draws unit, and nothing "
                                           "was keyed")
                out.emcon = "not keyed"
                return out
            return frame.settle(self._watched(named, timeout_s, dry, ale_answer, go, go_wait, frame))
        finally:
            try:
                os.unlink(named)
            except OSError:
                pass

    def _watched(self, wav, timeout_s, dry, ale_answer, go, go_wait, frame):
        """_send with the watch of the connection beside it, and, for a go FIFO (make_go), the answer to the
        Pi's go? (GoAnswer). An answer, an acknowledgment and a prepared reply do not wait for the watch."""
        if dry:
            return self._send(wav, timeout_s, dry, ale_answer, go, go_wait, frame)
        gated = is_fifo(go)
        watch = Watch(self, frame.token, later=gated and frame.quick)
        answer = None
        frame.had_go, frame.asks = bool(go), gated
        if gated:
            try:
                answer = GoAnswer(go, frame, watch)
            except (OSError, RuntimeError):  # nothing would write: draws-send has no limit in its open of a FIFO
                try:
                    os.unlink(go)  # it reads no file, and answers stop
                except OSError:
                    pass
        out = self._send(wav, timeout_s, dry, ale_answer, go, go_wait or gated, frame)
        if answer is not None:
            answer.stop()
        if frame.asked:
            PI_ASKS.add(self.upstream_env)
            PI_SILENT.discard(self.upstream_env)
        elif gated and (out.code == 0 or out.tx is not None or out.pi_may):  # it keyed with no go?
            PI_ASKS.discard(self.upstream_env)
            PI_SILENT.add(self.upstream_env)
            if frame.log:
                frame.log("unit-go", ok=False, why_code="pi-does-not-ask-go")
        # Not keyed, with no halt: no "go" can have reached the Pi. After the copy, draws-send's only write to its
        # ssh is the answer to go?. So its own end by SIGPIPE says that this write failed. That needs two things:
        # this program keeps draws-send's stdout and stderr open to its end (run_unless; its own kill gives -9),
        # and the child has the default SIGPIPE (Popen's restore_signals).
        if gated and out.keyed is None and out.tx is None and not out.pi_may:
            why = None
            if frame.asked and out.code == -signal.SIGPIPE:
                why = LOST_AT_GO
            # "ended by itself" says nothing on a Pi known not to ask: it can have keyed
            elif not frame.go_written and (frame.asked or (out.code is not None and 0 < out.code < 128
                                                           and out.code != 11 and self.upstream_env not in PI_SILENT)):
                code = "none" if out.code is None else out.code
                why = (f"{out.said}: nothing was keyed" if out.said else
                       f"draws-send ended before any go (exit {code}): nothing was keyed")
            if why:
                out = Outcome(False, out.code, why, started=out.started, ended=out.ended, copy_end=out.copy_end,
                              verified=out.verified)
                out.unkeyed = True
        if out.keyed is None:
            watch.drop()  # the connection may be lost: the watch cuts after its silence
            if watch.ready.is_set():
                watch.answered.wait(WATCH_LAST_S)
            ready = watch.ready.is_set()
        else:
            ready = watch.end()
        # 2 and 3 are codes from before PTT on. But TERM (a cut, the watch's, a shutdown of the Pi) in a $( ) after
        # PTT off ends draws-txwav with 2. So once "go" may have reached the Pi, 2 proves nothing; 3 is also
        # draws-ptt refusing PTT on, and proves nothing only after a cut (F11's cut: Frame.settle).
        # A 2 with no confirmed copy is draws-send's own, from before any key, when no "go" can have been written.
        past_go = (out.keyed is False and not out.dry and not out.unkeyed and out.code in (2, 3)
                   and (out.code != 2 or out.verified or frame.go_written or (frame.had_go and not frame.asks))
                   and (not frame.asks or frame.go_written or frame.unasked_code(out)))
        if frame.log:
            frame.log("unit-watch", ok=ready, why_code="cut" if watch.cut else "ran" if watch.quiet
                      else "no-answer" if ready else "not-there")
        why, state = None, None
        if out.keyed is True and (watch.cut or (ready and not watch.quiet)):
            why, keyed, state = WATCH_CUT if watch.cut else WATCH_NO_WORD, None, "not known"
        elif (out.keyed is None or past_go) and watch.cut:
            why, keyed, state = WATCH_CUT, None, "not known"
        elif out.keyed is None and ready and not watch.quiet and out.code in LOST_EXITS:
            why, keyed, state = WATCH_NO_WORD, None, None  # no cut order and no cut said
        elif out.keyed is False and gated and watch.ended_early and out.code == 4:
            why, keyed = WATCH_ENDED, False
        elif out.keyed is False and gated and not frame.quick and not ready and out.code == 4:
            why, keyed = WATCH_NOT_THERE, False
        if why is None and past_go and (out.code == 2 or frame.unasked_code(out)):
            return Outcome(None, out.code, MAY_HAVE_GONE.format(code=out.code), started=out.started, ended=out.ended,
                           copy_end=out.copy_end, verified=True, pi_may=out.pi_may)
        if why is None:
            return out
        if keyed is None:
            why = f"{why} {HALTED_NOW}"
        got = Outcome(keyed, out.code, why, started=out.started, ended=out.ended, tx=out.tx, copy_end=out.copy_end,
                      verified=out.verified, pi_may=out.pi_may)
        got.emcon = state
        return got

    def _send(self, wav, timeout_s, dry, ale_answer, go, go_wait, frame):
        started = time.time()
        argv = [self.send_bin] + (["--ale-answer"] if ale_answer else []) + [wav]
        env = self.child_env(dry)
        env.pop("DRAWS_SEND_GO", None)
        env.pop("DRAWS_SEND_GO_WAIT", None)
        if go:
            env["DRAWS_SEND_GO"] = go
            if go_wait:
                env["DRAWS_SEND_GO_WAIT"] = "1"
        try:
            if frame is None:
                p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   timeout=timeout_s, env=env)
            else:
                p = run_unless(frame.give_up, argv, timeout_s, env)
        except subprocess.TimeoutExpired:
            return Outcome(None, None, MAY_HAVE_GONE.format(code=f"none within {timeout_s:g} s"),
                           started=started, ended=time.time())
        except OSError as e:
            return Outcome(False, None, f"draws-send could not be run ({type(e).__name__}): nothing was keyed")
        when = {"started": started, "ended": time.time()}
        if dry:
            if p.returncode != 0:
                return Outcome(False, p.returncode, f"dry run: draws-send exit {p.returncode}: nothing was keyed",
                               dry=True, **when)
            return Outcome(False, 0, "dry run (draws-dry-run = yes): draws-send printed its orders and keyed nothing",
                           dry=True, dry_sha=_dry_sha(p.stdout), **when)
        # Anywhere in its line: ssh's stderr is the same pipe, and a banner with no newline at its end joins it.
        mark = re.search(r"draws-copy-end (\d{10}\.\d{6})$", p.stderr or "", re.MULTILINE)
        if mark and started <= float(mark[1]) <= when["ended"]:
            when["copy_end"] = float(mark[1])
        lines = (p.stderr or "").splitlines()
        # the line's presence, whatever this host's clock or number format made of its time
        when["verified"] = any("draws-copy-end " in x for x in lines)
        # The programs' own words, for a refusal's cause. A "may have gone out" of draws-txwav is a sign of PTT on.
        own = [x for x in lines if x.startswith(("draws-send: ", "draws-txwav: "))]
        when["said"] = next((x[:100] for x in reversed(own) if "may have gone out" not in x.lower()), "")
        when["pi_may"] = any(x.startswith("draws-txwav: ") and "may have gone out" in x.lower() for x in own)
        tx = parse_tx(p.stdout)
        if p.returncode == SEND_KEYED:
            return Outcome(True, 0, "", tx=tx, **when)
        if p.returncode in SEND_NOT_KEYED_WHY and tx is None:  # a tx line: it went through PTT, whatever the code
            return Outcome(False, p.returncode, SEND_NOT_KEYED_WHY[p.returncode], **when)
        return Outcome(None, p.returncode, MAY_HAVE_GONE.format(code=p.returncode), tx=tx, **when)


def _dry_sha(stdout):
    """The sha256 draws-send's dry run says it would compare the Pi's copy with, or None."""
    for line in stdout.splitlines():
        m = line.split("compare the Pi's SHA-256 with ", 1)
        if len(m) == 2:
            return m[1].split(";", 1)[0].strip()
    return None
