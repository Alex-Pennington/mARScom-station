#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""gale-key: the station's PTT gate under the station controller (Physical layer).

  gale-key --serve [--conf /etc/greybeard-ale/gale-key.conf]      the service (gale-key.service)
  gale-key --status                                                ask the service how it stands
  gale-key --steps                                                 each step's state (the kiosk's step screen)
  gale-key --wav BURST.wav --service S --channel LABEL --claim C [--control automatic|local] [--final]
                                                                   order one key (the controller's order)
  gale-key --grant MODE --service S | --revoke MODE|all [--service S]   standing y for automatic sends
  gale-key --unkey                   unkeys now, a key in progress too
  gale-key --approver [--conf ...]   the root approver (gale-key-approver.service): writes the markers

The confirm-dummy-load and first on-air steps are on the operator kiosk's screen, and the bench and
confirm-PTT steps are made in the engineering kiosk (test-menu choice e12) (attested by an agent,
by walk; docs/gale-tx.md, "The steps on the screen"). The root
CLI steps --bench, --confirm-dummy-load, --confirm-ptt-line and --first-on-air are retired: each is
refused, naming where its step is made.

The design is docs/station-controller.md, "What gale-key keeps": gale-rx, the station controller
(the link controller), owns the radio. It sets the dial and mode by CAT, holds the claim on the
radio and decides whether a send is allowed. gale-key asserts PTT, only on its order.

Orders come from the controller only. A prepare, key or grant is accepted only when the peer on
the socket (SO_PEERCRED) runs in the controller's systemd unit (controller-unit in the host file,
default gale-rx.service): the "0::" line of /proc/<pid>/cgroup must be, whole, the unit's control
group, which the service asks systemd for (systemctl show -p LoadState -p ControlGroup: the system
manager, and --user only when the system manager has no such unit) at start and, until it has one,
again (Service.find_controller): never while keyed. It keeps the group it finds. A unit of the same
name anywhere else is not the controller,
and with no control group found no controller order is taken. There is no exception for root: a
step's prepare, act and key come from the controller too, which claims and tunes the radio for a
step that keys. Everything else is refused with the reason. status, steps, revoke and unkey stay
open to the station user.

The service owns the PTT port, the interface's second port (on the SCU-17 the Standard COM port,
USB interface 01), by the fixed name /dev/scu17-ptt that tools/udev/99-greybeard-scu17-ports.rules
gives it. A radio without the SCU-17 names its PTT port in its radio table row instead (ptt_port, a
/dev/serial/by-id/ link to a USB serial tty, never the SCU-17's interface 00: check_by_id_ptt_port); the
SCU-17's fixed name stays the default when the row names none. It opens that port ONCE, when it starts,
and holds it open for its whole life:

  - Opening a Linux tty raises DTR and RTS inside open(2). The service clears both as its first
    act, then sets TIOCEXCL, so no later open by anyone but root can reach the driver and raise
    them again. It never closes and reopens the port while it runs; the CLI never opens it.
  - Both lines are held low (deasserted) at all times. Keying asserts one line, the PTT line
    (ptt-line rts or dtr; it must match switch S1001 inside the SCU-17); the other line is never
    asserted, and is checked low before PTT on, while keyed and after PTT off.
  - HUPCL is left set: if the service and its watchdog both die, the last close lowers both lines.
  - Nothing is ever written to the PTT port. Only modem-control ioctls touch it.

PTT is the hardware line only. CAT PTT is retired: the service refuses to start with cat-ptt on in
the host file, and refuses every key while the keying file asks for it. gale-key never opens the
CAT port, never writes CAT and never tunes. VOX is never used.

The service comes with each order: no transmit world. Every rule that differs between services
(bands, data and automatic-control segments, mode, station ID, identity file, call pattern and automatic modes)
comes from its service table. Unknown services are refused.
The playback deadline follows the measured audio length plus KEY_MARGIN_S.

The operator's y is checked in the kiosk and the core (Alex, lean SIS, #18 D11 and D13): the
controller orders an operator's air key (kind air, control local) with no token, and gale-key runs
every other gate on it. A token-less order from anyone else is refused.

Every key order from the controller carries wav_sha256, the sha256 of the WAV it built, in hex.
The service reads the WAV once, refuses the order unless those bytes' sha256 is the order's, and
makes the audio it keys from the bytes it hashed: the file is never read a second time. An order
without wav_sha256 is refused.

The bench step keys its plain tone only. An order carrying any item_* field is refused: sweeps and
stairs are the engineering kiosk's (Alex, 2026-12-04).

The bench and first on-air root steps carry none and keep their own prepare and token: a prepare
runs every gate and gives a one-shot token bound to the item (its audio's SHA-256, service,
channel, frequency, mode, PTT method, kind, control and final mark). The key carries that token,
after the operator's y. The service spends the token on use, and refuses a key with no token, a
token used before, one over 120 s old, one used under 0.5 s after the prompt, or one given for
another item. Automatic sends key under a standing grant per service and mode (a mode the
service's table lists in automatic_modes), made the same way (prepare kind standing:<mode>, the
operator's y, grant), held in memory only, and revoked on the mode off or EMCON on.

Before any key the service checks, and refuses with the reason (exit 2, or 3 for an interlock or
marker): the PTT port is held with both lines low; the keying file (the core's keying.json) names
a PTT line; the core's status says EMCON is off (a silent core: nothing keys); the service may transmit and has an ID call if its table
needs one; the markers (below); the channel: gale-key holds no channel table and reads no channel
plan (the core keeps labels only), so it asks the controller (rx-socket, {"cmd":"radio"}), which
reports the label and service of the row of its own channel table it tuned, and the dial and mode
from a fresh CAT read. The reported channel and service must be the order's (and the claim, when
the order names one); the dial inside HF; the mode DIG and the table's default mode; the passband
inside the table's bands and data segments, and for an automatic key its automatic-control
segments; the audio: mono 16-bit, at most -6 dBFS (refused, never scaled), including the ID.
Just before PTT on it asks the controller again and keys only
when the dial, mode, channel, service and claim it reports are the ones it checked. A root step
claims the radio and has the controller tune it before its prepare, so its y is bound to the dial
the radio is on. Then it
starts the watchdog, keys, plays and unkeys. EMCON, the keying file and the call are checked again
just before PTT on and every second while keyed; a change cuts the key. An unkey request on the
unkey socket cuts a key in progress.

The station ID: when the service's table sets station_id, the call from its identity file is sent
in CW at the end of each key because the next key has no known length.

The watchdog and bounded unkey are those of stage 6a: while keyed every
catchable signal is blocked and taken in the wait loop, which unkeys; PTT off has a 1 s budget. The watchdog is
a separate process in its own session, started before PTT on, holding a duplicate of the PTT
port's file descriptor (it never opens the port: an open would raise both lines). If the service
ends without telling it "unkeyed", or the playback deadline plus 2 s passes, it clears both lines.

Markers, in the state directory (state-dir, default /var/lib/gale-key, root:gale-ptt 3770: the
station user cannot write it). Only the root approver (--approver, gale-key-approver.service)
writes them, asked by the service on a step the core orders: DUMMY LOAD and first on air from the
operator kiosk's screen, bench and PTT LINE from the engineering kiosk (test-menu e12). It takes
the ask only from the service's own unit, and checks the key log itself before it writes. The
service only reads them, and believes a marker only when it is a plain file owned by root and writable by no one else:
  DUMMY_LOAD_CONFIRMED  the dummy-load step (typed DUMMY LOAD): the radio feeds a dummy load. It
                        holds until it is cleared (the clear step, typed CLEAR) or the antenna
                        setup changes, never by time (Alex, 2026-11-30). It records the antenna
                        setup's hash (radio_mode.antenna_setup; docs/gale-tx.md, "The dummy-load
                        interlock"). Bench keys need it.
  PTT_CONFIRMED         the confirm-PTT step (typed IT KEYED): the PTT line (rts or dtr) of the last
                        bench key in the service's key log, within the hour, ended with PTT off
                        sent, and an agent saw the station report it. An on-air key needs it to
                        name the line in use. The clear step of the PTT line (ptt_line_clear,
                        typed CLEAR) removes it, after an answer that the TX light did not show.
  ON_AIR_ENABLED        the first on-air step (typed ON AIR): written when its key ends with PTT
                        off sent. Until it is there, no on-air key is made but that one.
The approver's markers carry attested = agent (Alex, 2026-11-29).
The key log (keylog.jsonl) is in the same directory, written by the service through its
supplementary group gale-ptt.

Settings. Host plumbing is the host file (--conf, default /etc/greybeard-ale/gale-key.conf,
written by scripts/install_gale_key.sh). The operator's PTT line is the core's keying file
(GALE-DIR/keying.json: ptt_line, cat_ptt), read again on every request; missing or bad, nothing
keys. EMCON comes from the core's status on its local API (core-api, default 127.0.0.1:4100).
Channels come from the station controller's radio report (rx-socket); the host file's channel-plan
is retired, accepted and never read. docs/gale-tx.md gives every format, and the core's outbox,
which the service keys from (outbox).

Exit status (client and service replies): 0 keyed and unkeyed (or asked and done); 1 failed
before keying; 2 refused; 3 interlock or marker refused; 4 keyed, then cut short, PTT off sent;
5 PTT OFF COULD NOT BE SENT: switch the radio off; 6 the service did not answer.

--test-fakes, for tests only, allows a plain file as a fake PTT port, and honours GALE_KEY_APLAY,
GALE_KEY_ASOUND, GALE_KEY_SYSFS, GALE_KEY_DEV, GALE_KEY_TEST_ROOT_UID,
GALE_KEY_TEST_MARKER_UID, GALE_KEY_TEST_CONFIRM_MIN_S, GALE_KEY_TEST_PEER_CGROUP,
GALE_KEY_TEST_CONTROLLER_CGROUP, GALE_KEY_TEST_KEYER_CGROUP and GALE_KEY_TEST_HOOK.
"""
import os

# numpy and scipy are imported later, inside functions. Their BLAS and OpenMP pools must not
# start threads: the signal mask that guards keying is per thread (key_and_play).
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
           "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS"):
    os.environ[_v] = "1"

import argparse  # noqa: E402
import secrets
import datetime
import fcntl
import hashlib
import json
import math
import pwd
import re
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import termios
import time
import wave

RADIO = "FT-897D"
# Beside the real path: /usr/local/bin/gale-key is a link to the library copy.
if os.path.dirname(os.path.realpath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
# The settings reader, the label rule and the DIG mode name, shared with gale-rx.
import radio_mode  # noqa: E402
# The service tables (Network management): the one loader, docs/services.md.
import services  # noqa: E402
FREQ_RANGE_HZ = (1_800_000, 29_999_990)  # HF only, the FT-897D's (OM p.65)
KEY_MARGIN_S = 1.0  # slack for the player to finish
PTT_SETTLE_S = 0.05  # PTT on, then this, then the audio starts (gale-tx adds 200 ms lead silence); the PTT lead
SEND_BUDGET_S = 1.0
UNKEY_BUDGET_S = 1.0  # PTT off: tries within this, then exit 5
WATCHDOG_MARGIN_S = 2.0
WATCHDOG_READY_S = 5.0
WATCHDOG_TRIES = 3
MAX_PEAK_DBFS = -6.0  # gale-tx's default level; louder is refused
PEAK_TOLERANCE_DB = 0.02  # int16 rounding of a -6.00 dBFS peak
# The dummy-load confirmation is never compared to the clock: it holds until cleared or the antenna
# setup changes (Alex, 2026-11-30; docs/gale-tx.md, "The dummy-load interlock"). Its date and written
# lines must still be well formed, and are written for the Pi's draws-txwav, which reads them.
BENCH_CONFIRM_MAX_AGE_S = 3600  # the confirm-PTT step: the bench key it confirms, at most this old
FIRST_RECORD_MAX_AGE_S = 300  # the approver records the first on-air key only this soon after it ends
OUT_RATE = 48000  # the SCU-17's CODEC plays 32000, 44100 and 48000 only
IN_RATES = (8000, 48000)
INTERLOCK_NAME = "DUMMY_LOAD_CONFIRMED"
PTT_CONFIRMED_NAME = "PTT_CONFIRMED"
ON_AIR_NAME = "ON_AIR_ENABLED"
CONF_NAME = "gale-key.conf"
LOG_NAME = "keylog.jsonl"
SCU17_USB = ("10c4", "ea70")
PTT_INTERFACE = "01"  # the SCU-17's Standard COM Port: TX control (PTT on RTS or DTR, switch S1001)
PTT_PORT = "/dev/scu17-ptt"  # interface 01: the fixed name tools/udev/99-greybeard-scu17-ports.rules gives it
BY_ID = "/dev/serial/by-id/"  # a radio table row's ptt_port is a link here (row_ptt_port)
PTT_LINES = ("rts", "dtr")
TIOCM = {"rts": termios.TIOCM_RTS, "dtr": termios.TIOCM_DTR}
HOST_CONF = "/etc/greybeard-ale/gale-key.conf"
DEFAULT_SOCKET = "/run/gale-key/key.sock"
CARD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
LABEL_RE = radio_mode.LABEL_RE
# The identity file's addresses, as the core's identity_set accepts them (appliance-core
# docs/api.md, identity_get, identity_set): 1 to 15 of A-Z, 0-9 and @. '#' starts a comment. The ID
# call is the first of them that matches the service's call_pattern.
ADDRESS_RE = re.compile(r"^[A-Z0-9@]{1,15}$")
CONTROLS = ("automatic", "local")
ID_FORMS = ("cw",)  # the station ID forms gale-key can make
# The operator's y, enforced where the send happens: a key needs a one-shot token from "prepare",
# bound to the item, spent on use, good for CONFIRM_TTL_S and not before CONFIRM_MIN_S.
CONFIRM_TTL_S = 120.0
CONFIRM_MIN_S = 0.5  # sooner than this after the prompt, no person answered it
CONFIRM_MAX_TOKENS = 64
# Standing y per service and mode (Alex, 2026-11-26): the operator's y when turning a mode on grants
# standing permission for that mode's automatic sends in that service, when the service's table
# lists the mode. Held in memory only (a restart drops every grant), revoked on the mode turned off,
# EMCON on.
STANDING_MODES = services.AUTOMATIC_MODES
ALE_INDIVIDUAL_RE = re.compile(r"[A-Z0-9]{1,15}")  # an individual ALE address, no wildcard (141B A.5.2.4.4)
SETTINGS_MAX_BYTES = radio_mode.SETTINGS_MAX_BYTES
ITEM_MAX_BYTES = 32 << 20  # a burst WAV, read once: hashed and played from the same bytes
RECHECK_S = 1.0  # while keyed: EMCON, the keying settings and the call, this often
CORE_TIMEOUT_S = 0.5  # the core's status call (127.0.0.1:4100)
DEFAULT_STATE_DIR = "/var/lib/gale-key"  # root:gale-ptt 3770 (setgid, sticky): markers and the key log
DEFAULT_UNKEY_SOCKET = "/run/gale-key/unkey.sock"  # polled while keyed, so an unkey cuts a key
DEFAULT_CORE_API = "127.0.0.1:4100"
# The station controller (docs/station-controller.md, "Local requests: tune, radio"). gale-key takes
# orders only from a peer in this systemd unit, and asks it where the radio is just before PTT on.
DEFAULT_CONTROLLER_UNIT = "gale-rx.service"
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_.@-]{0,250}\.service$")
DEFAULT_RX_SOCKET = "/run/gale-rx/control.sock"
# The root approver (docs/gale-tx.md, "The approver"): the one root process, which writes the markers
# on a step, asked only by the service's own unit.
DEFAULT_APPROVER_SOCKET = "/run/gale-key-approver/approve.sock"
DEFAULT_KEYER_UNIT = "gale-key.service"
APPROVER_TIMEOUT_S = 10.0
# The steps on the screen (docs/gale-tx.md): the two that key nothing are prepare kinds of their own;
# bench and first are key kinds. The tone a step keys is fixed (install step 6's).
STEP_PREPARE_KINDS = {"step:dummy_load": "dummy_load", "step:dummy_load_clear": "dummy_load_clear",
                      "step:ptt_line": "ptt_line", "step:ptt_line_clear": "ptt_line_clear"}
CLEAR_STEP = "dummy_load_clear"  # clears DUMMY_LOAD_CONFIRMED (docs/gale-tx.md, "The dummy-load interlock")
CLEAR_QUESTION = "Clear the dummy-load confirmation: nothing keys into the dummy load until it is confirmed again."
NOTHING_TO_CLEAR = "the dummy load is not confirmed: there is nothing to clear"
# Clears PTT_CONFIRMED, for both lines: the answer to "did the TX light come on" was not yes. It is taken
# when no step is recorded too (it only takes a permission away).
PTT_CLEAR_STEP = "ptt_line_clear"
PTT_CLEAR_QUESTION = "Clear the PTT line step: nothing is sent on a PTT line until the step is made again."
STEP_KEY_KINDS = ("bench", "first")
# The bench step's item shapes (flat fields, the bench key only): each field, its default and its
# limits. "tone" is the bench tone itself (tone, tone_s), and carries no item field.
STEPS = ("dummy_load", "bench", "ptt_line", "first_on_air")
RX_TIMEOUT_S = 1.0
RX_REQUEST = {"cmd": "radio"}
SYSTEMCTL = ("/usr/bin/systemctl", "/bin/systemctl")  # asked for a unit's ControlGroup
SYSTEMCTL_TIMEOUT_S = 5.0
CGROUP_RETRY_S = 2.0  # the controller's control group not found: ask again this often (an order asks at once)
NO_ANSWER = "systemd did not answer"  # controller_cgroup's cause: systemctl failed or ran out of time
CLAIM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
SHA256_RE = re.compile(r"[0-9a-f]{64}")  # wav_sha256 in a key order: hashlib's hexdigest, matched whole
BUSY_IO_S = 0.05  # while keyed, a key-socket request is read and answered within this, or dropped


def rlsu_listen_text(listen):
    """A prepared RLSU reply's refusal suffix: what the controller said its traffic listen read (ale_ctl rlsu_listen),
    times in ms after the call's end. "RLSU_CLEAR absent" when ale_rlsu.py sent none; empty when the controller was
    never asked or gave no listen."""
    if not isinstance(listen, dict):
        return ""
    if listen.get("rlsu_clear") == "absent":
        return " (listen: RLSU_CLEAR absent)"

    def v(key, unit=""):
        x = listen.get(key)
        return "-" if x is None else f"{x:g}{unit}"
    return (f" (listen: clear={'yes' if listen.get('clear') else 'no'} until={v('until_ms', ' ms')} "
            f"quiet_since={v('quiet_since_ms', ' ms')} quiet_end={v('quiet_end_ms', ' ms')} "
            f"max 0-0.9 s={v('max_dbfs', ' dBFS')} busy={v('busy_dbfs', ' dBFS')})")


def rx_radio(path, timeout=RX_TIMEOUT_S, rlsu_reply=None):
    """The controller's answer to RX_REQUEST: {"dial_hz", "mode", "channel", "service", "claim"}
    (docs/station-controller.md, `radio`); None when it does not answer in time or answers
    something else. claim is None when the reply carries none."""
    deadline = time.monotonic() + timeout
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(path)
        request = RX_REQUEST if rlsu_reply is None else dict(RX_REQUEST, **rlsu_reply)
        s.sendall(json.dumps(request).encode() + b"\n")
        buf = b""
        while b"\n" not in buf and len(buf) < 65536:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            s.settimeout(left)
            d = s.recv(4096)
            if not d:
                break
            buf += d
        rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        s.close()
    if not isinstance(rep, dict) or rep.get("ok") is not True:
        return None
    if rlsu_reply is not None:
        return rep
    hz, mode = rep.get("dial_hz"), rep.get("mode")
    if not isinstance(hz, int) or isinstance(hz, bool) or not isinstance(mode, str):
        return None
    out = {"dial_hz": hz, "mode": mode.upper()}
    for k in ("channel", "service", "claim"):
        v = rep.get(k)
        out[k] = v if isinstance(v, str) else None
    return out


def peer_cgroup(pid):
    """The text of /proc/<pid>/cgroup, or None. Under --test-fakes, GALE_KEY_TEST_PEER_CGROUP
    stands in for every peer's."""
    if FAKES and os.environ.get("GALE_KEY_TEST_PEER_CGROUP") is not None:
        return os.environ["GALE_KEY_TEST_PEER_CGROUP"]
    try:
        with open(f"/proc/{int(pid)}/cgroup", encoding="ascii") as f:
            return f.read(65536)
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return None


def cgroup_v2_path(text):
    """The peer's control group: the path of the one "0::" line of a /proc/<pid>/cgroup text (cgroup
    v2, the unified hierarchy), whole and as written. None when there is no such line, or more than
    one. A v1 hierarchy line ("1:name=systemd:/...") is never read."""
    if not isinstance(text, str):
        return None
    got = [ln[3:] for ln in text.split("\n") if ln.startswith("0::")]
    return got[0] if len(got) == 1 else None


def unit_cgroup(path, unit):
    """path when it can be the unit's ControlGroup as systemd writes it, else None: one absolute,
    normal path (no //, . or .. part, no / at the end) whose last part is the unit."""
    if (isinstance(path, str) and path.startswith("/") and not path.startswith("//") and "\n" not in path
            and os.path.normpath(path) == path and path.rsplit("/", 1)[1] == unit):
        return path
    return None


def systemctl_path():
    for p in SYSTEMCTL:
        if os.access(p, os.X_OK):
            return p
    return SYSTEMCTL[0]


def controller_cgroup(unit, run=None, test_env="GALE_KEY_TEST_CONTROLLER_CGROUP", cause=None):
    """The controller unit's control group: what `systemctl show -p LoadState -p ControlGroup UNIT` says,
    asked of the system manager, and of the user's (--user) only when the system manager has no such unit
    (LoadState=not-found): a system unit that is stopped, or that systemd gave no answer about, is never
    replaced by a user unit of its name. None when there is no group that can be believed (the unit is not
    running or not installed); also when systemctl fails or does not answer in time, and then NO_ANSWER
    is added to the list cause.
    The service asks when it starts and again until it has an answer (Service.find_controller); the
    approver asks for gale-key's unit on each request.
    Under --test-fakes, the environment variable test_env (GALE_KEY_TEST_CONTROLLER_CGROUP, or
    GALE_KEY_TEST_KEYER_CGROUP for the approver) stands in for the answer."""
    if FAKES and os.environ.get(test_env) is not None:
        return unit_cgroup(os.environ[test_env], unit)
    run = run or subprocess.run
    exe = systemctl_path()
    for scope in ((), ("--user",)):
        env = dict(os.environ)
        if scope:  # a system service has no XDG_RUNTIME_DIR: the user manager's bus is found by it
            env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        try:
            r = run([exe, *scope, "show", "-p", "LoadState", "-p", "ControlGroup", unit], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=SYSTEMCTL_TIMEOUT_S, env=env)
            out = r.stdout.decode("utf-8") if isinstance(r.stdout, bytes) else r.stdout
        except (OSError, subprocess.SubprocessError, ValueError):
            out = None
        shown = None
        if out is not None and r.returncode == 0:
            lines = (out[:-1] if out.endswith("\n") else out).split("\n")
            got = dict(ln.split("=", 1) for ln in lines if "=" in ln)
            if len(lines) == 2 and set(got) == {"LoadState", "ControlGroup"}:
                shown = got
        if shown is None:
            if cause is not None:
                cause.append(NO_ANSWER)
            return None
        if shown["LoadState"] != "not-found":
            return unit_cgroup(shown["ControlGroup"], unit)
    return None


REQUEST_MAX_BYTES = 1 << 16
PORT_RETRY_S = 2.0  # the PTT port missing or lost: try to open it again this often
HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
SELF = os.path.abspath(__file__)

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_INTERLOCK, EXIT_CUT, EXIT_UNKEY, EXIT_NO_SERVICE = 0, 1, 2, 3, 4, 5, 6

FAKES = False  # --test-fakes: set by main() only
SERVING = False  # set by main() for --serve, once the host file is read

# Signals while keyed. Stop signals are ignored. Synchronous faults (SEGV, BUS, ILL, FPE, TRAP,
# SYS) cannot be blocked meaningfully: the watchdog covers them. SIGKILL and SIGSTOP cannot be
# caught: the watchdog covers them. Default-ignored signals need nothing.
_STOPS = (signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU)
_LEAVE = {signal.SIGKILL, signal.SIGSTOP, signal.SIGCHLD, signal.SIGCONT, signal.SIGWINCH, signal.SIGURG,
          signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGTRAP, signal.SIGSYS} | set(_STOPS)
BLOCKED = frozenset(s for s in signal.valid_signals() if s not in _LEAVE)


def sig_name(s):
    try:
        return signal.Signals(s).name
    except ValueError:
        return f"SIG{int(s)}"


class Refused(Exception):
    """A request gale-key will not carry out (exit 2)."""


class Interlock(Exception):
    """The dummy-load interlock is not satisfied (exit 3)."""


class Failed(Exception):
    """Failed before keying (exit 1)."""


# ---- checks that open nothing -----------------------------------------------------------

def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def utc_text(t=None):
    t = t or utc_now()
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


read_kv = radio_mode.read_kv


def host_name():
    """This host's short name, lower case (socket.gethostname, up to the first dot)."""
    return socket.gethostname().split(".", 1)[0].strip().lower()


def host_allowed():
    """A host that may key is one gale-key is installed on: the service runs (its host file read),
    or the installer's host file is there. No host is named in code: the station (Gangleri) and a
    bench rig are installs of the same service."""
    return SERVING or os.path.isfile(HOST_CONF)


def check_host():
    """None on a host that may key (host_allowed); raises Interlock elsewhere."""
    h = host_name()
    if not host_allowed():
        raise Interlock(f"this host is {h!r}: gale-key is not installed here (scripts/install_gale_key.sh)")


def interlock_text(now=None, extra=None, antenna=None):
    """The interlock's lines. antenna: the antenna setup's hash, as the confirmation is bound to
    (radio_mode.current_antenna_hash); the date line is kept for the record and is not read."""
    now = now or utc_now()
    return (f"marker = {INTERLOCK_NAME}\nradio = {RADIO}\nhost = {host_name()}\ndate = {now.date().isoformat()}\n"
            f"written = {now.strftime('%Y-%m-%dT%H:%M:%SZ')}\n" + "".join(f"{k} = {v}\n" for k, v in (extra or {}).items())
            + (f"antenna = {antenna}\n" if antenna else ""))


def antenna_now(radio_table=None, channels_dir=None):
    """(hash, None) for the antenna setup of the radio gale-key keys (the radio table's row that
    transmits with ptt gale-key), as the station's tables give it now; (None, why) when it is not
    known. Read on every check: an edit voids the confirmation at once."""
    return radio_mode.current_antenna_hash(radio_table or radio_mode.RADIO_TABLE,
                                           channels_dir or radio_mode.CHANNELS_DIR, marker_uid(), ptt="gale-key")


def check_interlock(path, dummy_load_flag, now=None, radio_table=None, channels_dir=None):
    """None when the dummy-load interlock holds; raises Interlock with the reason otherwise. It
    holds until it is cleared or the antenna setup changes: no age limit, no day limit."""
    if not dummy_load_flag:
        raise Interlock("not a bench key: the interlock covers dummy-load bench keys only")
    check_host()
    why = marker_trust(path)
    if why:
        raise Interlock(why)
    try:
        kv = read_kv(path)
    except FileNotFoundError:
        raise Interlock(f"no interlock file {path}: the dummy load has not been confirmed")
    except (OSError, ValueError, UnicodeDecodeError) as e:
        raise Interlock(f"interlock file {path} unreadable: {e}")
    if kv.get("marker") != INTERLOCK_NAME:
        raise Interlock(f"interlock file names marker {kv.get('marker')!r}, not {INTERLOCK_NAME}: not believed (a "
                        "marker renamed from another)")
    if kv.get("radio") != RADIO:
        raise Interlock(f"interlock file names radio {kv.get('radio')!r}, not {RADIO!r}")
    if kv.get("host") != host_name():
        raise Interlock("interlock file names another host, not this one: confirm "
                        "the dummy load again here (the dummy-load step, on the STEPS screen)")
    try:
        datetime.datetime.strptime(kv.get("written", ""), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise Interlock("interlock file has no 'written = YYYY-MM-DDTHH:MM:SSZ' line: write it with "
                        "the dummy-load step, on the STEPS screen")
    try:
        datetime.date.fromisoformat(kv.get("date", ""))
    except ValueError:
        raise Interlock("interlock file has no 'date = YYYY-MM-DD' line: write it with the dummy-load step, on the "
                        "STEPS screen")
    recorded = kv.get("antenna", "")
    if not radio_mode.HASH_RE.fullmatch(recorded):
        raise Interlock(radio_mode.ANTENNA_NONE)
    current, why = antenna_now(radio_table, channels_dir)
    if why:
        raise Interlock(why)
    if current != recorded:
        raise Interlock(radio_mode.ANTENNA_CHANGED)


def marker_uid():
    """The owner a marker must have: root, whose CLI steps alone write markers. Tests stand in a uid
    of their own (GALE_KEY_TEST_MARKER_UID, honoured only with --test-fakes)."""
    if FAKES and os.environ.get("GALE_KEY_TEST_MARKER_UID"):
        return int(os.environ["GALE_KEY_TEST_MARKER_UID"])
    return 0


def marker_trust(path):
    """None when a marker file may be believed; else why not. A marker counts only when it is a
    plain file (not a link) owned by root and writable by nobody else: the station user cannot
    write the state directory, and a file it could have made is not one root made."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None  # absence is judged by the caller
    except OSError as e:
        return f"marker {os.path.basename(path)}: {e.strerror}"
    if not stat.S_ISREG(st.st_mode):
        return f"marker {os.path.basename(path)} is not a plain file: not believed"
    if st.st_uid != marker_uid():
        return f"marker {os.path.basename(path)} is not root's: not believed (only the root CLI steps write markers)"
    if st.st_mode & 0o022:
        return f"marker {os.path.basename(path)} is writable by others: not believed"
    return None


def interlock_state(tx_dir, now=None):
    """For the terminal: (present, ok, why). present means the file exists at all."""
    path = os.path.join(tx_dir, INTERLOCK_NAME)
    if not os.path.isfile(path):
        return False, False, "no interlock file"
    try:
        check_interlock(path, True, now)
    except Interlock as e:
        return True, False, str(e)
    return True, True, "interlock holds"


def sysfs_root():
    return (os.environ.get("GALE_KEY_SYSFS") if FAKES else None) or "/sys"


def usb_identity(tty, sysfs="/sys"):
    """(idVendor, idProduct, bInterfaceNumber) of a USB serial tty, read from sysfs only;
    None when the chain is not there."""
    d = os.path.realpath(os.path.join(sysfs, "class", "tty", tty, "device"))
    ifnum = None
    for _ in range(8):
        if not d or d == "/":
            break
        if ifnum is None and os.path.isfile(os.path.join(d, "bInterfaceNumber")):
            ifnum = _read1(os.path.join(d, "bInterfaceNumber"))
        if os.path.isfile(os.path.join(d, "idVendor")):
            return _read1(os.path.join(d, "idVendor")), _read1(os.path.join(d, "idProduct")), ifnum
        d = os.path.dirname(d)
    return None


def _read1(path):
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return None


PTY_SLAVE_MAJORS = range(136, 144)  # Unix98 pty slaves (Documentation/admin-guide/devices.txt)
SERIAL_MAJORS = (4, 188, 166)  # ttyS, ttyUSB, ttyACM


def check_fake_target(path):
    """Under --test-fakes: the resolved target must not be a real serial device, nor anything
    under /dev but a pty slave. Reads the link and stat only."""
    target = os.path.realpath(path)
    try:
        st = os.stat(target)
    except OSError:
        st = None
    if st is not None and stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) in SERIAL_MAJORS:
        raise Refused(f"--test-fakes: {path} resolves to a real serial device; refused")
    if target.startswith("/dev/"):
        if not target.startswith("/dev/pts/"):
            raise Refused(f"--test-fakes: {path} resolves under /dev but not to a pty; refused")
        if st is None or not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) not in PTY_SLAVE_MAJORS:
            raise Refused(f"--test-fakes: {path} is not a pty slave; refused")


# ---- the PTT port -------------------------------------------------------------------------

def dev_dir():
    return (os.environ.get("GALE_KEY_DEV") if FAKES else None) or "/dev"


def by_id_dir():
    return (os.environ.get("GALE_KEY_BYID") if FAKES else None) or BY_ID


def check_by_id_ptt_port(path):
    """("real", path) for a PTT port the radio table's row names (ptt_port): a /dev/serial/by-id/ link to a USB
    serial tty, as gale-rx checks a row's port (gale_rx.check_other_port), and never the SCU-17's interface 00
    (its CAT port). Raises Refused otherwise. Nothing is opened."""
    name = path[len(by_id_dir()):]
    if not name or "/" in name or not os.path.islink(path):
        raise Refused(f"PTT port {path}: not a {BY_ID} link")
    target = os.path.realpath(path)
    if not re.fullmatch(r"/dev/tty(USB|ACM)[0-9]+", target):
        raise Refused(f"PTT port {path} does not resolve to a USB serial tty")
    ident = usb_identity(os.path.basename(target), sysfs_root())
    if ident is None:
        raise Refused(f"PTT port {path}: no USB device for {os.path.basename(target)} in sysfs")
    if ident[:2] == SCU17_USB and ident[2] != PTT_INTERFACE:
        raise Refused(f"PTT port {path}: sysfs shows the SCU-17's interface {ident[2]}, not its interface "
                      f"{PTT_INTERFACE} (Standard COM Port): interface 00 is its CAT port")
    if FAKES:
        check_fake_target(path)
    try:
        st = os.stat(target)
    except OSError as e:
        raise Refused(f"PTT port {path}: {e.strerror}")
    if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) not in SERIAL_MAJORS:
        raise Refused(f"PTT port {path} is not a serial tty")
    return "real", path


def row_ptt_port(radio_table, owner_uid=None):
    """The ptt_port the radio table's one transmitting gale-key row names, or None: none named, or the table not
    read (then the default, the SCU-17's fixed name, stands and is checked as before)."""
    try:
        table = radio_mode.owned_json(radio_table, root_uid() if owner_uid is None else owner_uid)
    except (ValueError, OSError):
        return None
    rows = [r for r in (table.get("radios") if isinstance(table, dict) else None) or []
            if isinstance(r, dict) and r.get("ptt") == "gale-key" and r.get("transmit") is True]
    port = rows[0].get("ptt_port") if len(rows) == 1 else None
    return port if isinstance(port, str) and port else None


def check_ptt_port(path):
    """("real", path) for the SCU-17's Standard COM port by its fixed name, or for a /dev/serial/by-id/ link the
    radio table's row names (check_by_id_ptt_port), or ("fake", path) for a test file under --test-fakes; raises
    Refused otherwise. Nothing is opened: the name, the link target and sysfs are read."""
    if not path:
        raise Refused("no PTT port: give ptt-port in the host file")
    if FAKES and not os.path.realpath(path).startswith("/dev/") and os.path.isfile(path):
        return "fake", path
    if path.startswith(by_id_dir()):
        return check_by_id_ptt_port(path)
    if path != os.path.join(dev_dir(), os.path.basename(PTT_PORT)):
        raise Refused(f"PTT port {path}: only the fixed name {PTT_PORT} (tools/udev/99-greybeard-scu17-ports.rules)")
    target = os.path.realpath(path)
    if not re.fullmatch(r"/dev/ttyUSB[0-9]+", target):
        raise Refused(f"PTT port {path} does not resolve to a USB serial tty")
    ident = usb_identity(os.path.basename(target), sysfs_root())
    if ident is None:
        raise Refused(f"PTT port {path}: no USB device for {os.path.basename(target)} in sysfs")
    if ident[:2] != SCU17_USB or ident[2] != PTT_INTERFACE:
        raise Refused(f"PTT port {path}: sysfs shows USB {ident[0]}:{ident[1]} interface {ident[2]}, not the "
                      f"SCU-17's {SCU17_USB[0]}:{SCU17_USB[1]} interface {PTT_INTERFACE} (Standard COM Port)")
    if FAKES:
        check_fake_target(path)
    return "real", path


class PttPort:
    """The PTT port, held open. Only modem-control ioctls touch it; nothing is written to it.

    open() is the one open(2) the service makes: the kernel raises DTR and RTS inside it, and the
    next act clears both, then TIOCEXCL keeps any later open (not root's) from reaching the driver.
    A fake port (tests) is a plain file of JSON lines, one per change of state; it records the
    open's raise the same way, so a test sees what the kernel would do."""

    def __init__(self, kind, path, fd=None):
        self.kind, self.path, self.fd = kind, path, fd

    @classmethod
    def open(cls, path):
        """Open, clear both lines, TIOCEXCL, then B0 with HUPCL (hold_termios). The kernel raises
        both lines inside open(2) only when the tty's saved termios has a nonzero baud
        (tty_port_block_til_ready: "if (C_BAUD(tty)) tty_port_raise_dtr_rts(port)"), and usb-serial
        keeps a tty's termios per index from close to the next open (tty_save_termios,
        tty_init_termios; no TTY_DRIVER_RESET_TERMIOS). So after the first open, which the
        kernel's default termios (B9600) makes raise, a re-open of the same tty (a restart) does not
        raise them. Read in Linux 7.4-rc4; docs/gale-tx.md, PTT."""
        kind, path = check_ptt_port(path)
        if kind == "fake":
            p = cls("fake", path)
            st = p._fake_termios()
            raised = st is None or st["baud"] != 0  # the kernel raises unless the saved baud is B0
            p._fake_write("open", raised, raised)
            p.clear_all()
            p._fake_set_termios(hupcl=True, baud=0)
        else:
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError as e:
                raise Failed(f"PTT port {path}: {e.strerror}")
            p = cls("real", path, fd)
            try:
                p.clear_all()
                fcntl.ioctl(fd, termios.TIOCEXCL)
                p.hold_termios()
            except OSError as e:
                p.close()
                raise Failed(f"PTT port {path}: {e.strerror}")
        t = p.termios_state()
        if not (t["hupcl"] and t["baud"] == 0):
            p.close()
            raise Failed(f"PTT port {path}: HUPCL and B0 did not take; not held")
        st = p.lines()
        if st["rts"] or st["dtr"]:
            p.close()
            raise Failed(f"PTT port {path}: a line reads high after clearing both; not held")
        return p

    @classmethod
    def from_fd(cls, fd):
        """The watchdog's handle: the service's descriptor, passed down, never opened again."""
        return cls("real", f"fd {fd}", fd)

    @classmethod
    def from_fake(cls, path):
        return cls("fake", path)

    def hold_termios(self):
        """B0 and HUPCL, set now and checked: B0 lowers both lines on the CP2105 (cp210x
        set_flow_control: c_ospeed 0 drops DTR and RTS) and is saved for the next open; HUPCL makes
        the last close lower both lines (tty_port_shutdown)."""
        a = termios.tcgetattr(self.fd)
        a[2] = (a[2] & ~termios.CBAUD) | termios.B0 | termios.HUPCL
        a[4] = a[5] = termios.B0
        termios.tcsetattr(self.fd, termios.TCSANOW, a)

    def termios_state(self):
        """{"hupcl": bool, "baud": the output speed constant (0 for B0)}."""
        if self.kind == "fake":
            return self._fake_termios() or {"hupcl": False, "baud": 9600}
        a = termios.tcgetattr(self.fd)
        return {"hupcl": bool(a[2] & termios.HUPCL), "baud": a[2] & termios.CBAUD}

    # -- fake --
    def _fake_termios(self):
        """The termios a fake port keeps across opens, as the kernel keeps a tty's: a side file."""
        try:
            with open(self.path + ".termios", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _fake_set_termios(self, hupcl, baud):
        with open(self.path + ".termios", "w", encoding="utf-8") as f:
            json.dump({"hupcl": hupcl, "baud": baud}, f)
        self._fake_write("termios", *[v for v in (self._fake_state().values())])

    def _fake_state(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                last = None
                for ln in f:
                    if ln.strip():
                        last = ln
            d = json.loads(last) if last else {}
        except (OSError, ValueError) as e:
            raise OSError(f"fake PTT port: {e}")
        return {"rts": bool(d.get("rts")), "dtr": bool(d.get("dtr"))}

    def _fake_write(self, ev, rts, dtr):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "ev": ev, "rts": int(rts), "dtr": int(dtr), "pid": os.getpid()})
                    + "\n")

    # -- both --
    def lines(self):
        """{"rts": bool, "dtr": bool}: asserted or not. Raises OSError when the port is gone."""
        if self.kind == "fake":
            return self._fake_state()
        v = struct.unpack("I", fcntl.ioctl(self.fd, termios.TIOCMGET, struct.pack("I", 0)))[0]
        return {k: bool(v & bit) for k, bit in TIOCM.items()}

    def clear_all(self):
        if self.kind == "fake":
            self._fake_write("clear", False, False)
            return
        fcntl.ioctl(self.fd, termios.TIOCMBIC, struct.pack("I", TIOCM["rts"] | TIOCM["dtr"]))

    def assert_line(self, line):
        if line not in PTT_LINES:
            raise ValueError(line)
        if self.kind == "fake":
            st = self._fake_state()
            st[line] = True
            if FAKES and os.environ.get("GALE_KEY_TEST_HOOK") == "other-line-follows":
                st = {"rts": True, "dtr": True}  # a fault: the other line comes up with the PTT line
            self._fake_write("assert-" + line, st["rts"], st["dtr"])
            return
        fcntl.ioctl(self.fd, termios.TIOCMBIS, struct.pack("I", TIOCM[line]))

    def close(self):
        if self.kind == "fake":
            try:
                self._fake_write("close", False, False)  # HUPCL: the last close lowers both
            except OSError:
                pass
            return
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class LinePtt:
    """PTT on one hardware line of the held PTT port; the other line is never asserted."""

    def __init__(self, port, line):
        self.port, self.line = port, line
        self.other = "dtr" if line == "rts" else "rts"
        self.method = line

    def ready(self):
        st = self.port.lines()
        if st["rts"] or st["dtr"]:
            return f"a PTT port line reads high before PTT on ({', '.join(k for k in PTT_LINES if st[k])})"
        return None

    def ptt_on(self):
        self.port.assert_line(self.line)
        st = self.port.lines()
        if st[self.other]:
            raise OSError(f"the other line ({self.other}) reads high after PTT on")
        if not st[self.line]:
            raise OSError(f"the PTT line ({self.line}) does not read high after PTT on")

    def check(self):
        """While keyed: None, or why to cut."""
        try:
            st = self.port.lines()
        except OSError as e:
            return f"the PTT port: {e}"
        if st[self.other]:
            return f"the other line ({self.other}) reads high"
        return None

    def ptt_off(self, budget=SEND_BUDGET_S):
        self.port.clear_all()
        st = self.port.lines()
        if st["rts"] or st["dtr"]:
            raise OSError("a line still reads high after clearing both")


# ---- CW ID --------------------------------------------------------------------------------

MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....",
    "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.",
    "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.", "-": "-....-", "/": "-..-.",
}


def morse_units(text):
    """[(on, units)] for text: dot 1, dash 3, gap in a letter 1, between letters 3, words 7."""
    out = []
    for wi, word in enumerate(text.upper().split()):
        if wi:
            out.append((False, 7))
        for li, ch in enumerate(word):
            if ch not in MORSE:
                raise Refused("the ID call holds a character with no Morse code")
            if li:
                out.append((False, 3))
            for si, sym in enumerate(MORSE[ch]):
                if si:
                    out.append((False, 1))
                out.append((True, 1 if sym == "." else 3))
    return out


def morse_audio(text, wpm, hz, dbfs, rate=OUT_RATE):
    """The CW ID as int16 audio at rate: PARIS timing (a dot is 1.2/wpm s), 5 ms raised-cosine
    edges on every element."""
    import numpy as np
    unit = 1.2 / wpm
    amp = (10 ** (dbfs / 20.0)) * 32767.0
    r = int(0.005 * rate)
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r)
    parts, t0 = [], 0
    for on, n in morse_units(text):
        k = int(round(n * unit * rate))
        if on:
            t = (t0 + np.arange(k)) / rate
            y = np.sin(2 * np.pi * hz * t) * amp
            y[:r] *= ramp
            y[-r:] *= ramp[::-1]
        else:
            y = np.zeros(k)
        parts.append(y)
        t0 += k
    return np.round(np.concatenate(parts)).astype(np.int16)


def morse_seconds(text, wpm):
    return sum(n for _, n in morse_units(text)) * 1.2 / wpm

def asound_dir():
    return (os.environ.get("GALE_KEY_ASOUND") if FAKES else None) or "/proc/asound"


def check_card(card):
    """hw:CARD=<card>,DEV=0 for an ALSA card given by name; raises Refused otherwise. Reads only
    /proc/asound/<card>/id (no PCM, no control device is opened)."""
    if not card:
        raise Refused("no audio card: give audio-card in gale-key.conf or --audio-card")
    if not CARD_RE.match(card):
        raise Refused(f"audio card {card!r}: give the ALSA card name (CODEC), never an index")
    try:
        with open(os.path.join(asound_dir(), card, "id"), encoding="ascii") as f:
            got = f.read().strip()
    except OSError:
        raise Refused(f"no ALSA card named {card} ({asound_dir()}/{card}/id)")
    if got != card:
        raise Refused(f"ALSA card {card} reports id {got!r}")
    return f"hw:CARD={card},DEV=0"


def player_path():
    return (os.environ.get("GALE_KEY_APLAY") if FAKES else None) or shutil.which("aplay")


DEVICE_START_WAIT_S = 2.0  # the player's sound card start is looked for this long after the player is started


def device_start_up(device, pid, played_wall, played_mono):
    """The player's start-up, measured: from the moment gale-key read the clock before starting the player to its
    sound card's start, in seconds; None when it is not read. The start is ALSA's trigger_time for the playback
    substream of `device` (hw:CARD=<card>,DEV=<n>) that the player (pid) owns and runs, in
    /proc/asound/<card>/pcm<n>p/sub*/status: the kernel's time stamp of the stream's start, on the monotonic or the
    wall clock (alsa-lib asks for monotonic). A stamp that lies outside the player's start to now on both clocks is not
    used. The audio leaves the card at or after it (docs/ale-link.md, "The reply's start", tx_start). Reads only;
    never raises."""
    try:
        m = re.fullmatch(r"hw:CARD=([A-Za-z0-9_]{1,32}),DEV=(\d{1,2})", device or "")
        if not m or not isinstance(pid, int) or played_wall is None or played_mono is None:
            return None
        base = os.path.join(asound_dir(), m.group(1), f"pcm{m.group(2)}p")
        for sub in sorted(x for x in os.listdir(base) if re.fullmatch(r"sub\d{1,2}", x)):
            try:
                with open(os.path.join(base, sub, "status"), encoding="ascii", errors="replace") as f:
                    text = f.read(4096)
            except OSError:
                continue
            kv = {}
            for ln in text.splitlines():
                k, sep, v = ln.partition(":")
                if sep:
                    kv[k.strip()] = v.strip()
            if kv.get("owner_pid") != str(pid) or kv.get("state") not in ("RUNNING", "DRAINING"):
                continue
            v = float(kv.get("trigger_time", "nan"))
            now_w, now_m = time.time(), time.monotonic()
            if played_mono <= v <= now_m:
                return v - played_mono
            if played_wall <= v <= now_w:
                return v - played_wall
            return None
    except (OSError, ValueError, TypeError):
        return None
    return None


# ---- audio ------------------------------------------------------------------------------

def load_wav(path):
    """(rate, int16 numpy array) for a mono 16-bit PCM WAV at 8000 or 48000 Hz."""
    import numpy as np
    try:
        with wave.open(path, "rb") as w:
            ch, sw, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            if ch != 1 or sw != 2:
                raise Refused(f"{os.path.basename(path)}: {ch} channels, {8 * sw} bit; need mono 16-bit PCM")
            if rate not in IN_RATES:
                raise Refused(f"{os.path.basename(path)}: {rate} Hz; need 8000 (gale-tx) or 48000")
            x = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.int16)
    except (OSError, EOFError, wave.Error) as e:
        raise Refused(f"WAV {path}: {e}")
    if x.size == 0:
        raise Refused(f"WAV {path} is empty")
    return rate, x


def to_out_rate(rate, x):
    """8 kHz -> 48 kHz by 6:1 polyphase interpolation (scipy's Kaiser FIR); 48 kHz unchanged.
    Peaks are kept at or below the input's peak."""
    import numpy as np
    if rate == OUT_RATE:
        return x
    from scipy.signal import resample_poly
    y = resample_poly(x.astype(np.float64), OUT_RATE // rate, 1)
    peak_in = float(np.max(np.abs(x.astype(np.float64))))
    peak_out = float(np.max(np.abs(y))) if y.size else 0.0
    if peak_out > peak_in > 0:
        y *= peak_in / peak_out
    return np.clip(np.round(y), -32768, 32767).astype(np.int16)


def make_tone(hz, seconds, dbfs, lead_s=0.2, tail_s=0.2):
    """A sine at 48 kHz: lead silence, the tone with 10 ms raised-cosine ramps, tail silence."""
    import numpy as np
    n = int(round(seconds * OUT_RATE))
    t = np.arange(n) / OUT_RATE
    y = np.sin(2 * np.pi * hz * t) * (10 ** (dbfs / 20.0)) * 32767.0
    r = min(n // 2, int(0.010 * OUT_RATE))
    if r:
        ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r)
        y[:r] *= ramp
        y[-r:] *= ramp[::-1]
    pad = lambda s: np.zeros(int(round(s * OUT_RATE)))  # noqa: E731
    return np.round(np.concatenate([pad(lead_s), y, pad(tail_s)])).astype(np.int16)


def _ramped(y, lead_s=0.2, tail_s=0.2):
    """y with make_tone's 10 ms raised-cosine ramps at both ends, between lead and tail silence."""
    import numpy as np
    n = y.size
    r = min(n // 2, int(0.010 * OUT_RATE))
    if r:
        ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r)
        y[:r] *= ramp
        y[-r:] *= ramp[::-1]
    pad = lambda s: np.zeros(int(round(s * OUT_RATE)))  # noqa: E731
    return np.round(np.concatenate([pad(lead_s), y, pad(tail_s)])).astype(np.int16)


def make_sweep(f0, f1, seconds, dbfs, lead_s=0.2, tail_s=0.2):
    """An exponential sweep at 48 kHz, sox's `synth SECONDS sine F0-F1` law, from zero phase:
    f(t) = f0*e^(kt), k = ln(f1/f0)/SECONDS, phase 2*pi*f0*(e^(kt) - 1)/k. make_tone's ramps and
    silences (tools/tx_passband.py sweep_levels reads it unchanged)."""
    import numpy as np
    n = int(round(seconds * OUT_RATE))
    t = np.arange(n) / OUT_RATE
    k = np.log(f1 / f0) / seconds
    y = np.sin(2 * np.pi * f0 * np.expm1(k * t) / k) * (10 ** (dbfs / 20.0)) * 32767.0
    return _ramped(y, lead_s, tail_s)


def stairs_levels(from_dbfs, to_dbfs, step_db):
    """The stairs' levels, from_dbfs up by step_db, none above to_dbfs."""
    n = int(math.floor((to_dbfs - from_dbfs) / step_db + 1e-9)) + 1
    return [round(from_dbfs + i * step_db, 6) for i in range(n)]


def make_stairs(hz, from_dbfs, to_dbfs, step_db, stair_s, lead_s=0.2, tail_s=0.2):
    """One tone at 48 kHz, its phase unbroken, held stair_s at each level of stairs_levels, with a
    10 ms raised-cosine crossfade between stairs and make_tone's ramps and silences."""
    import numpy as np
    levels = stairs_levels(from_dbfs, to_dbfs, step_db)
    per = int(round(stair_s * OUT_RATE))
    n = per * len(levels)
    amp = np.repeat([10 ** (lv / 20.0) for lv in levels], per)
    h = int(0.005 * OUT_RATE)  # the crossfade: 10 ms, centred on the stair's edge
    if h and per > 2 * h:
        w = 0.5 - 0.5 * np.cos(np.pi * np.arange(2 * h) / (2 * h))
        for i in range(1, len(levels)):
            a, b = 10 ** (levels[i - 1] / 20.0), 10 ** (levels[i] / 20.0)
            amp[i * per - h:i * per + h] = a + (b - a) * w
    t = np.arange(n) / OUT_RATE
    y = np.sin(2 * np.pi * hz * t) * amp * 32767.0
    return _ramped(y, lead_s, tail_s)


def write_wav(path, x, rate=OUT_RATE):
    tmp = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".tmp")
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(x.astype("<i2").tobytes())
    os.replace(tmp, path)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()


def peak_dbfs(x):
    import numpy as np
    p = float(np.max(np.abs(x.astype(np.float64)))) if x.size else 0.0
    return round(20 * np.log10(p / 32767.0), 3) if p > 0 else None


def unkey(ptt, budget=UNKEY_BUDGET_S):
    """PTT off on the line; tries within budget seconds. Returns (ok, tries, last error or ""). It logs
    nothing and does nothing slow: the caller tells the watchdog first, then logs (a log fsync
    can take seconds on a loaded disk)."""
    end = time.monotonic() + budget
    tries, last = 0, ""
    while True:
        tries += 1
        left = end - time.monotonic()
        try:
            ptt.ptt_off(budget=max(0.05, left))
            return True, tries, last
        except Exception as e:  # noqa: BLE001 - every failure is retried, then reported
            last = f"{type(e).__name__}: {e}"[:200]
        if time.monotonic() + 0.05 >= end:
            return False, tries, last
        time.sleep(0.05)


def log_unkey(log, ok, tries, last):
    """One record for the tries that failed, after the fact."""
    if tries > 1 or not ok:
        log.write("unkey-retries", tries=tries, ok=ok, last_error=last)


# ---- the log ------------------------------------------------------------------------------

class KeyLog:
    """keylog.jsonl and stderr. Never given a frequency."""

    def __init__(self, path, who="gale-key"):
        self.path, self.who = path, who
        self.writer = self.writer_socket = None

    def start_key_up_writer(self):
        """Start the writer once. It holds the directory lock until it drains and exits."""
        if self.writer is not None and self.writer.poll() is None:
            return self.writer
        self.close_writer()
        directory = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                self.writer = subprocess.Popen([sys.executable, "-I", SELF, "--write-key-up", self.path],
                                               stdin=child, pass_fds=(directory,), start_new_session=True)
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
            self.writer_socket = parent
            return self.writer
        finally:
            os.close(directory)

    def queue_key_up(self, record):
        raw = json.dumps(record).encode()
        if self.writer_socket.send(raw, socket.MSG_DONTWAIT) != len(raw):
            raise Failed("the key-up record did not fit the log socket")

    def finish_key_up(self):
        try:
            return self.writer_socket.recv(1) == b"1"
        except OSError:
            return False

    def close_writer(self):
        if self.writer is not None:
            self.writer_socket.close()
            self.writer.wait()
            self.writer = self.writer_socket = None

    def read_for_restart(self):
        """Wait for a previous keyer's queued record before rebuilding restart state."""
        try:
            directory = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            return []
        try:
            fcntl.flock(directory, fcntl.LOCK_SH)
            return read_keylog(self.path)
        finally:
            os.close(directory)

    def record(self, event, **fields):
        return {"utc": utc_text(), "event": event, "radio": RADIO, "by": self.who, **fields}

    def write(self, event, **fields):
        return self.write_record(self.record(event, **fields))

    def write_record(self, rec):
        event = rec["event"]
        rest = {k: v for k, v in rec.items() if k not in ("utc", "event", "radio", "by")}
        try:
            print(f"{self.who}: {rec['utc']} {event.upper()} {json.dumps(rest)}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            # O_NONBLOCK: a FIFO at the name fails at once (no reader) instead of hanging.
            flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                # Made 0660 whoever makes it (a root step may write the first line), so the
                # service, by the state directory's setgid group gale-ptt, can always append.
                fd = os.open(self.path, flags | os.O_CREAT | os.O_EXCL, 0o660)
                os.fchmod(fd, 0o660)
            except FileExistsError:
                fd = os.open(self.path, flags)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise OSError(f"{self.path} is not a plain file")
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return True
        except OSError as e:
            try:
                print(f"{self.who}: key log {self.path}: {e}", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
            return False


def key_up_writer(path):
    """Persist the queued key-up independently of the player and of the watchdog."""
    for sig in _STOPS:
        signal.signal(sig, signal.SIG_IGN)
    with socket.socket(fileno=os.dup(sys.stdin.fileno())) as channel:
        log = KeyLog(path)
        while raw := channel.recv(65536):
            saved = log.write_record(json.loads(raw))
            try:
                channel.send(b"1" if saved else b"0")
            except BrokenPipeError:
                break  # the keyer died; this record has already been handled
    return EXIT_OK


# ---- the watchdog -------------------------------------------------------------------------

WATCHDOG_NAME = "gale-key-watchdog"
WATCHDOG_BOOT = ("import os,sys,runpy;sys.argv[0]=os.environ['GKWD_SCRIPT'];"
                 "runpy.run_path(sys.argv[0],run_name='__main__')")


def set_process_title(name):
    """The kernel's comm for this process (ps, top, pkill without -f): PR_SET_NAME."""
    try:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(15, name.encode()[:15], 0, 0, 0)
    except (OSError, AttributeError):
        pass


def start_watchdog(o, port):
    """Start the watchdog in its own session; returns (Popen, write fd). Raises Failed when it
    does not report ready. It gets the PTT port's descriptor (never its path: it must not open it)."""
    r, w = os.pipe()
    # argv[0] is WATCHDOG_NAME and the script path travels in the environment, so no pattern
    # for gale-key's own command line (pkill -f gale_key) matches the watchdog's.
    cmd = [WATCHDOG_NAME, "-I", "-c", WATCHDOG_BOOT, "--watchdog", "--wd-fd", str(r),
           "--wd-deadline-s", f"{o.playback_s + WATCHDOG_MARGIN_S:g}", "--tx-dir", o.tx_dir]
    fds = [r]
    if port.kind == "fake":
        cmd += ["--wd-ptt-fake", port.path]
    else:
        cmd += ["--wd-ptt-fd", str(port.fd)]
        fds.append(port.fd)
    if FAKES:
        cmd.append("--test-fakes")
    try:
        p = subprocess.Popen(cmd, executable=sys.executable, pass_fds=tuple(fds), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=dict(os.environ, GKWD_SCRIPT=SELF))
    except OSError as e:
        os.close(r)
        os.close(w)
        raise Failed(f"watchdog: {e}; not keyed")
    os.close(r)
    ok = False
    rr, _, _ = select.select([p.stdout], [], [], WATCHDOG_READY_S)
    if rr:
        ok = p.stdout.readline().strip() == b"ready"
    p.stdout.close()
    if not ok:
        try:
            p.kill()
        except OSError:
            pass
        os.close(w)
        raise Failed("the watchdog did not report ready; not keyed")
    return p, w


def watchdog_clear_lines(port, log):
    """Clear both lines WATCHDOG_TRIES times; True when they read low after."""
    ok, errors = False, []
    for _ in range(WATCHDOG_TRIES):
        try:
            port.clear_all()
            st = port.lines()
            ok = not (st["rts"] or st["dtr"])
        except OSError as e:
            errors.append(f"{type(e).__name__}: {e}"[:200])
        time.sleep(0.02)
    for error in errors:
        log.write("watchdog-clear-retry", error=error)
    return ok


def watchdog_main(o):
    """The watchdog process: wait for "unkeyed" on the pipe; on EOF without it, or at the
    deadline, clear both PTT lines."""
    for s in BLOCKED | set(_STOPS):
        try:
            signal.signal(s, signal.SIG_IGN)
        except (OSError, ValueError):
            pass
    set_process_title(WATCHDOG_NAME)
    log = KeyLog(os.path.join(o.tx_dir, LOG_NAME), who="gale-key-watchdog")
    deadline = time.monotonic() + o.wd_deadline_s
    if o.wd_ptt_fake:
        if not FAKES:
            log.write("watchdog-failed", reason="a fake PTT port without --test-fakes")
            return EXIT_FAILED
        port = PttPort.from_fake(o.wd_ptt_fake)
    elif o.wd_ptt_fd is not None:
        port = PttPort.from_fd(o.wd_ptt_fd)
    else:
        log.write("watchdog-failed", reason="no PTT port handle")
        return EXIT_FAILED
    try:
        port.lines()  # before "ready": a watchdog that cannot read the port never lets gale-key key
    except OSError as e:
        log.write("watchdog-failed", reason=f"PTT port: {e}")
        return EXIT_FAILED
    try:
        sys.stdout.write("ready\n")
        sys.stdout.flush()
        sys.stdout.close()
    except (OSError, ValueError):
        pass
    fd = o.wd_fd
    buf, why = b"", None
    while why is None:
        left = deadline - time.monotonic()
        if left <= 0:
            why = f"the playback deadline plus {WATCHDOG_MARGIN_S:g} s passed"
            break
        r, _, _ = select.select([fd], [], [], left)
        if not r:
            continue
        data = os.read(fd, 64)
        if not data:
            why = "gale-key ended without reporting PTT off"
            break
        buf += data
        if b"unkeyed" in buf:
            return EXIT_OK
    lines_ok = watchdog_clear_lines(port, log)
    log.write("watchdog-unkey", reason=why)
    log.write("watchdog-unkey-done", lines_low=lines_ok)
    if port.kind == "real":
        port.close()
    return EXIT_OK if lines_ok else EXIT_UNKEY


# ---- keying -------------------------------------------------------------------------------

def threads():
    try:
        return len(os.listdir("/proc/self/task"))
    except OSError:
        return 0


def _test_hook(where, wd):
    """--test-fakes only: GALE_KEY_TEST_HOOK=kill-watchdog-before-ptt, or thread-before-ptt."""
    if not FAKES:
        return
    hook = os.environ.get("GALE_KEY_TEST_HOOK", "")
    if hook == f"kill-watchdog-{where}":
        wd.kill()
        wd.wait(timeout=5)
    elif hook == f"thread-{where}":
        import threading
        threading.Thread(target=time.sleep, args=(5,), daemon=True).start()


class StepTimes:
    """The time of each step of a key, in ms, on the monotonic clock (issue #98): each mark is the time since the
    one before, kept in memory and written with the key log record that is written anyway (key-up, key-down,
    refused or failed), so a slow key shows where its time went at no cost of its own: no extra write, no fsync.
    A name marked twice adds up."""

    def __init__(self, t0=None):
        self.t0 = self.last = time.monotonic() if t0 is None else t0
        self.ms = {}

    def mark(self, name):
        now = time.monotonic()
        self.ms[name] = round(self.ms.get(name, 0.0) + (now - self.last) * 1000.0, 1)
        self.last = now

    def total(self):
        return round((self.last - self.t0) * 1000.0, 1)

    def fields(self, key="t_ms"):
        """The marks so far, for a key log record: {key: {step: ms}, key_total: ms from the first to the last}."""
        return {key: dict(self.ms), f"{key[:-3]}_total_ms": self.total()} if self.ms else {}


def key_and_play(o, ptt, wav48, seconds, log, fields):
    """Watchdog, PTT on, play, PTT off. Returns (exit code, reason, keyed seconds, the signals taken
    while keyed: the one that cut it, if any, then any that came after).

    o.recheck() (None, or why not to key) runs immediately before PTT on and every RECHECK_S while
    keyed: EMCON, the keying settings and the call can change after the gates ran.
    o.unkey_poll() (True when an unkey request came in) runs on every turn of the wait loop.
    o.played_start: set to the wall clock (time.time()) just before the player is started, so the audio
    starts at or after it, and a burst played in full has left the air at or after o.played_start plus
    its seconds (the station controller's ALE timing: docs/ale-link.md, "The reply's start").
    o.start_up: the player's start-up to its sound card's start, in seconds, when it was read (device_start_up).
    o.ptt_on: set to the wall clock just after PTT on read back high; the player starts PTT_SETTLE_S after it.
    o.steps: a StepTimes begun at the order, or None. Its marks run on here: the watchdog's start, PTT ready, the
    recheck's parts (o.recheck(steps)), the process checks and PTT on, written with the key-up record (t_ms); after
    PTT on, queuing the key-up record, the lead and the player's start, written with the key-down record
    (t_post_ms)."""
    player_exe = player_path()
    if not player_exe or not (os.path.isfile(player_exe) and os.access(player_exe, os.X_OK)):
        raise Failed(f"audio player not found ({player_exe or 'aplay, alsa-utils'}); not keyed")
    cmd = [player_exe, "-q", "-D", o.device, "-t", "wav", "--", wav48]
    st = getattr(o, "steps", None)
    wd, wd_fd = start_watchdog(o, o.port)
    if st is not None:
        st.mark("watchdog")
    old_stops = {s: signal.signal(s, signal.SIG_IGN) for s in _STOPS}
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, BLOCKED)
    player, reason, code, t0, ok, keyed = None, "played", EXIT_OK, None, False, False
    played_mono, audio_done, audio_end, unkeyed_at = None, False, None, None
    previous_writer, writer, record, queued = log.writer, None, None, False
    cut_by = []  # the signal that cut the key, if one did: the service stops after it
    try:
        # The service starts the writer before accepting orders. Its socket has room for
        # one atomic key-up record, independently of the disk.
        writer = log.start_key_up_writer()
        if st is not None:
            st.mark("keylog_writer")
        t0 = time.monotonic()  # the key time counts from here, before the checks, PTT ON and the log
        _test_hook("before-ptt", wd)
        gate = getattr(o, "rlsu_gate", None)
        not_ready = gate() if gate is not None else None
        if not not_ready and getattr(o, "alt_taken", False):
            cmd[-1] = o.alt_wav   # the traffic listen read occupied: CONTINUE, NO_TRAF_CHAN, the same length
        not_ready = not_ready or ptt.ready()
        if st is not None:
            st.mark("ptt_ready")
        not_ready = not_ready or (o.recheck(st) if st is not None else o.recheck())
        if wd.poll() is not None:
            reason, code = f"the watchdog is not running (exit {wd.returncode}); not keyed", EXIT_FAILED
        elif threads() != 1:
            reason, code = f"{threads()} threads in this process, need 1; not keyed", EXIT_FAILED
        elif not_ready:
            reason, code = f"{not_ready}; not keyed", EXIT_FAILED
        elif getattr(o, "slot_answer", None) and not services.ale_slot_fits(
                o.slot_answer, time.time(), PTT_SETTLE_S + seconds):
            reason, code = "missed ALE response slot; not keyed", EXIT_REFUSED
        else:
            if st is not None:
                st.mark("proc_checks")  # the watchdog's poll and the thread count, just above
            keyed = True  # set before the act: a partial PTT ON is unkeyed too
            if getattr(o, "on_keyed", None):
                o.on_keyed()
            ptt.ptt_on()
            # The PTT lead starts when the line has read back high.
            edge = time.monotonic()
            o.ptt_on = time.time()
            times = {}
            if st is not None:
                st.mark("ptt_on")
                times = st.fields()
                post = StepTimes(edge)
                o.steps_post = post
            record = log.record("key-up", ptt=ptt.method, seconds=round(seconds, 3), playback_s=o.playback_s,
                                watchdog_pid=wd.pid, **times, **fields)
            log.queue_key_up(record)
            queued = True
            if st is not None:
                post.mark("keyup_queue")
            if FAKES and os.environ.get("GALE_KEY_TEST_HOOK") == "exit-while-keyed":
                os._exit(9)  # the service dies keyed: the watchdog must clear the line
            time.sleep(max(0.0, edge + PTT_SETTLE_S - time.monotonic()))
            played_mono = time.monotonic()
            o.played_start = time.time()
            if st is not None:
                post.mark("lead")
            player = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE)
            if st is not None:
                post.mark("player_start")
            deadline = t0 + o.playback_s
            next_check = time.monotonic() + RECHECK_S
            while player.poll() is None:
                if getattr(o, "start_up", None) is None and time.monotonic() - played_mono < DEVICE_START_WAIT_S:
                    o.start_up = device_start_up(o.device, player.pid, o.played_start, played_mono)
                # The last sample has left the card at the card's start plus the audio's length (the player
                # drains ~100 ms after it, and the key must not): the player's start stands in when the card's
                # start was not read, but only once the wait for it is over (MIL-STD-188-141B 5.3.5.2).
                su = getattr(o, "start_up", None)
                if isinstance(su, float) or time.monotonic() - played_mono >= DEVICE_START_WAIT_S:
                    audio_end = played_mono + (su if isinstance(su, float) else 0.0) + seconds
                    if time.monotonic() >= audio_end:
                        audio_done = True
                        break
                if o.unkey_poll():
                    # UPS shutdown can request an immediate unkey before the next recheck.
                    why = SHUTDOWN_REASON if shutting_down() else "an unkey request"
                    reason, code = f"cut: {why}", EXIT_CUT
                    break
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + RECHECK_S
                    bad = o.recheck()
                    if bad:
                        reason, code = f"cut: {bad}", EXIT_CUT
                        break
                if time.monotonic() >= deadline:
                    reason, code = f"cut: playback deadline {o.playback_s:g} s", EXIT_CUT
                    break
                if wd.poll() is not None:
                    reason, code = f"cut: the watchdog died (exit {wd.returncode})", EXIT_CUT
                    break
                bad = ptt.check()
                if bad:
                    reason, code = f"cut: {bad}", EXIT_CUT
                    break
                wait_s = 0.01 if audio_end is None else max(0.0, min(0.01, audio_end - time.monotonic()))
                got = signal.sigtimedwait(BLOCKED, wait_s)
                if got is not None:
                    reason, code = f"cut: {sig_name(got.si_signo)}", EXIT_CUT
                    cut_by.append(got.si_signo)
                    break
            if code == EXIT_OK and not audio_done and player.returncode != 0:
                tail = (player.stderr.read().decode("utf-8", "replace").strip().splitlines() or ["no message"])[-1]
                reason, code = f"player exited {player.returncode}: {tail[:160]}", EXIT_CUT
            elif code == EXIT_OK and not audio_done and time.monotonic() - played_mono < seconds - KEY_MARGIN_S:
                # A card cannot take the audio faster than its own length. KEY_MARGIN_S is the slack that the playback
                # deadline gives a slow player; a fast one gets the same.
                card = re.search(r"CARD=(\w+)", o.device)
                reason, code = (f"cut: the sound card {card[1] if card else o.device} played too fast: it ended after "
                                f"{time.monotonic() - played_mono:.1f} s of {seconds:.1f} s of audio. Examine the sound "
                                "card."), EXIT_CUT
    except BaseException as e:  # noqa: BLE001 - anything while keyed ends in the unkey below
        # "cut:" only when keyed: the core reads it as "stopped on the air".
        if keyed:
            reason, code = f"cut: {type(e).__name__}: {e}"[:200], EXIT_CUT
        else:
            reason, code = f"{type(e).__name__}: {e}"[:189] + "; not keyed", EXIT_FAILED
    # Cleanup. Signals are blocked, so nothing is raised into it; each step is guarded anyway.
    if player is not None:
        try:
            if player.poll() is None:
                player.kill()
                player.wait(timeout=2)
        except BaseException:  # noqa: BLE001
            pass
    tries, last = 0, ""
    if keyed:
        try:
            ok, tries, last = unkey(ptt)
        except BaseException:  # noqa: BLE001
            ok = False
        unkeyed_at = time.monotonic()
    keyed_s = round(time.monotonic() - t0, 3) if (t0 is not None and keyed) else 0.0
    try:
        if ok or not keyed:
            os.write(wd_fd, b"unkeyed\n")  # not keyed at all: the watchdog stands down too
    except OSError:
        pass
    try:
        os.close(wd_fd)  # without "unkeyed" first, the watchdog unkeys now
    except OSError:
        pass
    if keyed and not ok:
        # First in the reason: a reader that cuts it, or reads only its start, still has the warning. No "cut:" in
        # front: the key may not have stopped.
        reason, code = ("PTT OFF COULD NOT BE SENT: switch the radio off, it may still transmit "
                        f"(the watchdog is trying); {reason}"), EXIT_UNKEY
    try:
        # The line is low or the watchdog has taken over. Keep key-up before key-down.
        if queued and not log.finish_key_up():
            log.write("key-log-failed", reason="the key-up writer did not sync the record")
        if writer is not None and writer is not previous_writer:
            log.close_writer()
        if record is not None and not queued:
            log.write_record(record)
        if keyed:
            log_unkey(log, ok, tries, last)  # after the watchdog was told, never before
            post = getattr(o, "steps_post", None)
            # unkey_after_audio_s: the unkey's end after the audio's end at the card (negative: before it, a cut).
            after = round(unkeyed_at - audio_end, 3) if (audio_end is not None and unkeyed_at is not None) else None
            log.write("key-down", reason=reason, keyed_s=keyed_s, unkey="sent" if ok else "FAILED",
                      exit=code, ptt=ptt.method, unkey_after_audio_s=after, **(post.fields("t_post_ms") if post is not None else {}), **fields)
        else:
            log.write("failed", reason=reason, **(st.fields() if st is not None else {}), **fields)
    except BaseException:  # noqa: BLE001
        pass
    late = []
    while True:  # signals that came while keyed: taken here, so none is delivered after
        try:
            got = signal.sigtimedwait(BLOCKED, 0)
        except BaseException:  # noqa: BLE001
            break
        if got is None:
            break
        late.append(got.si_signo)
    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    for s_, h in old_stops.items():
        signal.signal(s_, h)
    try:
        wd.wait(timeout=0.5 if ok else 3.0)  # it exits by itself: on "unkeyed", or after unkeying
    except subprocess.TimeoutExpired:
        pass
    if late and code == EXIT_OK:
        reason = f"played; signals taken while keyed: {', '.join(sig_name(s) for s in late)}"
    return code, reason, keyed_s, cut_by + late


# ---- settings -----------------------------------------------------------------------------

def station_home():
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return os.path.expanduser("~")


def expand(p):
    if p == "~" or p.startswith("~/"):
        return station_home() + p[1:]
    return p


def on_off(v, what):
    v = str(v).strip().lower()
    if v in ("on", "yes", "true", "1"):
        return True
    if v in ("off", "no", "false", "0", ""):
        return False
    raise Refused(f"{what}: on or off, not {v[:20]!r}")


def root_uid():
    """The uid that counts as root for the CLI steps and the first on-air key (0; a test uid with
    --test-fakes and GALE_KEY_TEST_ROOT_UID)."""
    if FAKES and os.environ.get("GALE_KEY_TEST_ROOT_UID"):
        return int(os.environ["GALE_KEY_TEST_ROOT_UID"])
    return 0


class HostConf:
    """The host file: plumbing, written by the installer. Read once, at start."""

    KNOWN = {"ptt-port", "ptt-line", "cat-ptt", "audio-card", "station-dir",
             "state-dir", "keying", "outbox", "core-api", "socket", "unkey-socket", "rx-socket",
             "controller-unit", "approver-socket", "keyer-unit", "radio-table", "channels-dir", "keyed-dir"}
    # Keys an older installer writes, which gale-key no longer reads (stage 1, item 4: no channel
    # plan overlay, no sideband, identity per service, no CAT; stage 2: no channel plan, the
    # controller reports the channel). Accepted, so such a host file still loads, and listed in
    # status and the start record.
    RETIRED = {"amateur-plan", "dig-sideband", "identity", "mode", "cat-port", "cat-baud", "cat-backend",
               "channel-plan", "key-per-hour", "max-key-s"}  # caps retired by #254

    def __init__(self, path):
        self.path = path
        try:
            kv = read_kv(path)
        except FileNotFoundError:
            raise Refused(f"no host file {path} (scripts/install_gale_key.sh writes it)")
        except (OSError, ValueError, UnicodeDecodeError) as e:
            raise Refused(f"host file {path}: {e}")
        extra = sorted(set(kv) - self.KNOWN - self.RETIRED)
        if extra:
            raise Refused(f"host file {path}: unknown key {extra[0]!r}")
        self.retired = sorted(set(kv) & self.RETIRED)
        g = kv.get
        # The radio table's transmitting gale-key row may name its PTT port (ptt_port, a by-id link); else the host
        # file's, else the SCU-17's fixed name.
        self.radio_table = expand(g("radio-table", radio_mode.RADIO_TABLE))
        self.ptt_port = row_ptt_port(self.radio_table) or g("ptt-port", PTT_PORT)
        # The installer's record of the PTT line. The kiosk's value in keying.json is the one used;
        # status says when the two differ.
        self.ptt_line = g("ptt-line", "").lower() or None
        if self.ptt_line is not None and self.ptt_line not in PTT_LINES:
            raise Refused(f"host file {path}: ptt-line is rts or dtr")
        # CAT PTT is retired: read only so that --serve refuses to start with it on.
        self.cat_ptt = on_off(g("cat-ptt", "off"), f"host file {path}: cat-ptt")
        self.rx_socket = expand(g("rx-socket", DEFAULT_RX_SOCKET))
        self.controller_unit = g("controller-unit", DEFAULT_CONTROLLER_UNIT)
        if not UNIT_RE.fullmatch(self.controller_unit):
            raise Refused(f"host file {path}: controller-unit is a systemd unit name ending .service")
        self.audio_card = g("audio-card")
        self.station_dir = expand(g("station-dir", "~/greybeard-ale"))
        self.local_dir = os.path.join(self.station_dir, "local")
        self.state_dir = expand(g("state-dir", DEFAULT_STATE_DIR))
        self.keying = expand(g("keying", os.path.join(self.local_dir, "keying.json")))
        self.outbox = expand(g("outbox", "")) or None
        # Where the 48 kHz copy each key plays is written, and removed after the key (issue #98): on the stations, a
        # folder in the RAM outbox (/run/greybeard/tx, docs/gale-tx.md "Outgoing audio in RAM"), so a key reads and
        # writes no disk. Default: STATE-DIR/keyed, as before.
        self.keyed_dir = expand(g("keyed-dir", "")) or os.path.join(self.state_dir, "keyed")
        if not os.path.isabs(self.keyed_dir):
            raise Refused(f"host file {path}: keyed-dir is an absolute path")
        api = g("core-api", DEFAULT_CORE_API)
        host, _, port = api.rpartition(":")
        if host not in ("127.0.0.1", "localhost", "::1") or not port.isdigit():
            raise Refused(f"host file {path}: core-api is 127.0.0.1:PORT (the core's local API)")
        self.core_api = ("127.0.0.1" if host == "localhost" else host, int(port))
        self.socket = expand(g("socket", DEFAULT_SOCKET))
        self.unkey_socket = expand(g("unkey-socket", DEFAULT_UNKEY_SOCKET))
        self.approver_socket = expand(g("approver-socket", DEFAULT_APPROVER_SOCKET))
        self.keyer_unit = g("keyer-unit", DEFAULT_KEYER_UNIT)
        if not UNIT_RE.fullmatch(self.keyer_unit):
            raise Refused(f"host file {path}: keyer-unit is a systemd unit name ending .service")
        # Where the antenna setup the dummy-load confirmation is bound to is read from (docs/gale-tx.md,
        # "The dummy-load interlock"): the root installer's paths by default (radio_table: above, with the PTT port).
        self.channels_dir = expand(g("channels-dir", radio_mode.CHANNELS_DIR))


def read_identity(path, pattern):
    """(call or None, why). The ID call is the first address in the service's identity file (one
    address per line, or several on a line apart by spaces or commas, as identity_set takes them;
    '#' comments) that fully matches the service's call_pattern. None when there is no such
    address, or the file is empty, missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(65536)
    except FileNotFoundError:
        return None, "no identity file"
    except (OSError, UnicodeDecodeError) as e:
        return None, f"identity file unreadable ({type(e).__name__})"
    try:
        call_re = re.compile(pattern)
    except (re.error, TypeError):
        return None, "the service's call_pattern does not compile"
    seen = 0
    for ln in text.splitlines():
        for word in ln.split("#", 1)[0].replace(",", " ").split():
            word = word.upper()
            seen += 1
            if ADDRESS_RE.fullmatch(word) and call_re.fullmatch(word):
                return word, "set"
    return None, ("the identity file has no address that matches the service's call pattern"
                  if seen else "the identity file is empty")


def identity_path(hc, table):
    """The service's identity file, under the station's local/ (docs/services.md, identity_file);
    None when the service keys without a call. Raises Refused for a path that leaves local/."""
    rel = table["keying"]["identity_file"]
    if rel is None:
        return None
    if os.path.isabs(rel) or ".." in rel.split("/"):
        raise Refused(f"service {table['service']}: identity_file is a path under the station's local/")
    return os.path.join(hc.local_dir, rel)


def service_call(hc, table):
    """(call or None, why) for a service, from its own identity file and call pattern."""
    path = identity_path(hc, table)
    if path is None:
        return None, "the service names no identity file"
    return read_identity(path, table["keying"]["call_pattern"])


class Keying:
    """The core's keying file (GALE-DIR/keying.json, phoenix_nest_mars appliance-core docs/api.md,
    "The keying file"): {"version":1, "ptt_line":"RTS"|"DTR"|null, "cat_ptt":bool, ...}. Read again
    on every request. Missing or bad: nothing keys. gale-key reads ptt_line and cat_ptt only."""

    def __init__(self, hc):
        try:
            with open(hc.keying, "rb") as f:
                raw = f.read(SETTINGS_MAX_BYTES + 1)
        except FileNotFoundError:
            raise Refused("no keying file (keying.json): the core has not written one, so nothing keys")
        except OSError as e:
            raise Refused(f"keying file: {e.strerror}")
        if len(raw) > SETTINGS_MAX_BYTES:
            raise Refused("keying file is too large")
        try:
            d = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise Refused("keying file is not JSON")
        if not isinstance(d, dict) or d.get("version") != 1:
            raise Refused("keying file: version 1 expected")
        line, cat_ptt = d.get("ptt_line"), d.get("cat_ptt")
        if line is not None and line not in ("RTS", "DTR"):
            raise Refused("keying file: ptt_line is RTS, DTR or null")
        if not isinstance(cat_ptt, bool):
            raise Refused("keying file: cat_ptt is true or false")
        if cat_ptt:
            raise Refused("the keying file asks for CAT PTT, which is retired: PTT is the hardware line only "
                          "(ptt_line RTS or DTR)")
        if line is None:
            raise Refused("no PTT line chosen (ptt_line RTS or DTR, matching switch S1001 in the SCU-17)")
        self.ptt_line = line.lower()
        self.method = self.ptt_line


def core_status(hc, timeout=CORE_TIMEOUT_S, *, emcon_only=False):
    """Read EMCON from the short or full core reply."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(hc.core_api)
        s.sendall(b'{"cmd":"emcon"}\n' if emcon_only else b'{"cmd":"status"}\n')
        buf = b""
        while b"\n" not in buf and len(buf) < 1 << 20:
            d = s.recv(65536)
            if not d:
                break
            buf += d
        rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        return rep if isinstance(rep, dict) and rep.get("ok") is True else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        s.close()


def read_marker(path):
    """A marker's 'key = value' lines when it may be believed (marker_trust); None when there is
    none; {} when there is one that is not believed or not readable."""
    if not os.path.lexists(path):
        return None
    if marker_trust(path):
        return {}
    try:
        return read_kv(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def write_whole(path, text):
    """The root CLI steps' write: a plain file, 0644, renamed into place. The state directory is
    group-writable for the service (gale-ptt), so whatever lies at the temp name (a link, or a file
    the service made) is removed first and the temp file is made new (O_EXCL, O_NOFOLLOW): never
    followed, never reused, so the file renamed into place is the writer's own."""
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_marker(path, kv):
    """A marker: 'key = value' lines, written whole by write_whole."""
    write_whole(path, "".join(f"{k} = {v}\n" for k, v in kv.items()))


def parse_utc(s):
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def read_keylog(path, max_bytes=8 << 20):
    """keylog.jsonl's records, the newest max_bytes of it. Not a plain file (a FIFO, a link): none,
    at once."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return []
        with os.fdopen(fd, "rb") as f:
            f.seek(0, os.SEEK_END)
            n = f.tell()
            f.seek(max(0, n - max_bytes))
            data = f.read()
    except OSError:
        return []
    out = []
    for ln in data.splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def keylog_refusal(path):
    """None when the key log is a plain file or not there yet; else why a root step refuses it."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"the key log {path}: {e.strerror}: refused"
    if not stat.S_ISREG(st.st_mode):
        return f"the key log {path} is not a plain file: refused"
    return None


def wav_from_bytes(data):
    """(rate, int16 numpy array) from a WAV held in memory: mono 16-bit PCM at 8000 or 48000 Hz."""
    import io
    import numpy as np
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            ch, sw, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            if ch != 1 or sw != 2:
                raise Refused(f"the WAV is {ch} channel(s), {8 * sw} bit; need mono 16-bit PCM")
            if rate not in IN_RATES:
                raise Refused(f"the WAV is {rate} Hz; need 8000 (gale-tx) or 48000")
            x = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.int16)
    except (EOFError, wave.Error) as e:
        raise Refused(f"the WAV: {e}")
    if x.size == 0:
        raise Refused("the WAV is empty")
    return rate, x


# The typed answer each step's question wants (docs/gale-tx.md, "One act per step").
PHRASES = {"dummy": "DUMMY LOAD", "clear": "CLEAR", "ptt": "IT KEYED", "first": "ON AIR", "bench": "y"}
ATTESTED = {"attested": "agent", "by": "kiosk step"}  # Alex, 2026-11-29: "An agent, by walk"


# ---- the steps on the screen: what the key log and the markers say -----------------------------

def written_time(kv):
    """A marker's written time as a UNIX time, or None. The interlock is written to the second, the
    other markers to the millisecond."""
    w = (kv or {}).get("written")
    if not isinstance(w, str):
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.datetime.strptime(w, fmt).replace(tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def attested_by(kv):
    """agent for a marker the approver wrote on a step, root for one an older root CLI step wrote,
    None with no marker that may be believed."""
    if not kv:
        return None
    return "agent" if kv.get("attested") == "agent" else "root"


def last_key_down(log_path, kinds=None):
    """The key log's last key-down by the service (by gale-key), of one of kinds when given; None."""
    last = None
    for r in read_keylog(log_path):
        if r.get("event") == "key-down" and r.get("by") == "gale-key" and (kinds is None or r.get("kind") in kinds):
            last = r
    return last


def ended_clean(r):
    return r.get("exit") == EXIT_OK and r.get("unkey") == "sent"


def bench_fact(log_path, method, now=None):
    """(record, why): the key log's last bench key, and why the confirm-PTT step may not confirm it
    (None when it may): by the service, on the PTT method in use, within the hour, ended with PTT
    off sent. The check the root step made; the approver makes it again before it writes."""
    now = time.time() if now is None else now
    last = last_key_down(log_path, ("bench",))
    if last is None:
        why = "no bench key in the key log"
    elif method is None:
        why = "the keying file names no PTT method"
    elif last.get("ptt") != method:
        why = f"the last bench key used {last.get('ptt')}, not the method in use ({method}): bench it again"
    elif not ended_clean(last):
        why = "the last bench key did not end cleanly with PTT off sent"
    elif now - (parse_utc(last.get("utc")) or 0) > BENCH_CONFIRM_MAX_AGE_S:
        why = "the last bench key is over an hour old: bench it again"
    else:
        why = None
    return last, why


def first_fact(log_path, now=None):
    """None when the key log's last key by the service is a first on-air key that ended with PTT off
    sent within FIRST_RECORD_MAX_AGE_S; else why the approver records nothing."""
    now = time.time() if now is None else now
    last = last_key_down(log_path)
    if last is None or last.get("kind") != "first":
        return "the last key in the key log is not a first on-air key"
    if not ended_clean(last):
        return "the first on-air key did not end cleanly with PTT off sent"
    if now - (parse_utc(last.get("utc")) or 0) > FIRST_RECORD_MAX_AGE_S:
        return f"the first on-air key ended over {FIRST_RECORD_MAX_AGE_S // 60} min ago: make the step again"
    return None


def approver_ask(hc, step):
    """The service's one request to the root approver: write the marker of step (dummy_load,
    ptt_line, on_air). Its reply, or a refusal when it does not answer."""
    rep = ask(hc.approver_socket, {"cmd": "approve", "step": step}, APPROVER_TIMEOUT_S)
    if not isinstance(rep, dict):
        return {"ok": False, "reason": "the approver (gale-key-approver.service) did not answer: nothing is written"}
    return rep


class Approver:
    """The root approver (docs/gale-tx.md, "The approver"): writes the three markers on a step, asked
    only by a peer in gale-key's own unit (keyer-unit), and only after its own check of the files.
    It opens no port, plays nothing and asks no other program anything."""

    STEPS = ("dummy_load", CLEAR_STEP, "ptt_line", PTT_CLEAR_STEP, "on_air")

    def __init__(self, hc):
        self.hc = hc
        self.log_path = os.path.join(hc.state_dir, LOG_NAME)
        self.log = KeyLog(self.log_path, who="gale-key-approver")
        self.stop = False

    def peer_refusal(self, pid):
        """None when the peer runs in gale-key's unit: its "0::" control group, whole, is the one
        systemd names for keyer-unit, asked now. Else why not."""
        want = controller_cgroup(self.hc.keyer_unit, test_env="GALE_KEY_TEST_KEYER_CGROUP")
        if want is None:
            return f"{self.hc.keyer_unit} has no control group that systemd names: no approval is taken"
        if pid is None or cgroup_v2_path(peer_cgroup(pid)) != want:
            return f"approvals come from {self.hc.keyer_unit} only: the peer does not run in it"
        return None

    def handle(self, req, pid):
        why = self.peer_refusal(pid)
        if why is None and (not isinstance(req, dict) or req.get("cmd") != "approve"
                            or req.get("step") not in self.STEPS):
            why = "one request: approve, with step dummy_load, dummy_load_clear, ptt_line, ptt_line_clear or on_air"
        if why is None:
            why = keylog_refusal(self.log_path)
        if why is None:
            try:
                return self.approve(req["step"])
            except (Refused, Interlock) as e:
                why = str(e)
            except OSError as e:
                why = f"the marker could not be written: {e.strerror}"
        self.log.write("approval-refused", step=str((req or {}).get("step") if isinstance(req, dict) else None)[:20],
                       reason=why)
        return {"ok": False, "reason": why}

    def approve(self, step):
        d = self.hc.state_dir
        if step == "dummy_load":
            # The antenna setup, read here, from the files: the confirmation is bound to it.
            antenna, why = antenna_now(self.hc.radio_table, self.hc.channels_dir)
            if why:
                raise Interlock(why)
            now = utc_now()
            write_whole(os.path.join(d, INTERLOCK_NAME), interlock_text(now, ATTESTED, antenna))
            self.log.write("interlock-written", attested="agent", antenna=antenna[:12])
            return {"ok": True, "marker": {"name": INTERLOCK_NAME, "written": now.strftime("%Y-%m-%dT%H:%M:%SZ")}}
        if step == CLEAR_STEP:
            path = os.path.join(d, INTERLOCK_NAME)
            was = os.path.lexists(path)
            if was:
                os.unlink(path)
            w = utc_text()
            self.log.write("interlock-cleared", was=was, attested="agent")
            return {"ok": True, "cleared": {"name": INTERLOCK_NAME, "at": w, "was": was}}
        if step == PTT_CLEAR_STEP:  # before Keying: a bad keying file does not keep the step
            path = os.path.join(d, PTT_CONFIRMED_NAME)
            was = os.path.lexists(path)
            if was:
                os.unlink(path)
            w = utc_text()
            self.log.write("ptt-cleared", was=was, attested="agent")
            return {"ok": True, "cleared": {"name": PTT_CONFIRMED_NAME, "at": w, "was": was}}
        method = Keying(self.hc).method
        if step == "ptt_line":
            last, why = bench_fact(self.log_path, method)
            if why:
                raise Interlock(why)
            w = utc_text()
            write_marker(os.path.join(d, PTT_CONFIRMED_NAME), {"marker": PTT_CONFIRMED_NAME, "host": host_name(),
                                                                "ptt": method, "written": w, "bench": last.get("utc"),
                                                                **ATTESTED})
            self.log.write("ptt-confirmed", ptt=method, attested="agent")
            return {"ok": True, "marker": {"name": PTT_CONFIRMED_NAME, "written": w}}
        if os.path.lexists(os.path.join(d, ON_AIR_NAME)):
            raise Refused("the first on-air key is already recorded on this station")
        m = read_marker(os.path.join(d, PTT_CONFIRMED_NAME))
        if not (m and m.get("marker") == PTT_CONFIRMED_NAME and m.get("host") == host_name()
                and m.get("ptt") == method):
            raise Interlock(f"the PTT method in use ({method}) is not confirmed: the first on-air key is not recorded")
        why = first_fact(self.log_path)
        if why:
            raise Interlock(why)
        w = utc_text()
        write_marker(os.path.join(d, ON_AIR_NAME), {"marker": ON_AIR_NAME, "host": host_name(), "ptt": method,
                                                     "written": w, **ATTESTED})
        self.log.write("on-air-enabled", ptt=method, attested="agent")
        return {"ok": True, "marker": {"name": ON_AIR_NAME, "written": w}}

    def _stop(self, signo, frame_):
        self.stop = True

    def serve(self):
        """One request per connection, one JSON object on one line. The socket is 0660: its group
        (the unit's, gale-ptt) is the service's alone."""
        for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sg, self._stop)
        path = self.hc.approver_socket
        srv = Service.listen(path)
        os.chmod(path, 0o660)
        self.log.write("approver-start", keyer_unit=self.hc.keyer_unit)
        try:
            while not self.stop:
                try:
                    r, _, _ = select.select([srv], [], [], 1.0)
                except InterruptedError:
                    continue
                if srv not in r:
                    continue
                conn, _ = srv.accept()
                try:
                    self.one(conn)
                finally:
                    conn.close()
        finally:
            srv.close()
            try:
                os.unlink(path)
            except OSError:
                pass
            self.log.write("approver-stop")
        return EXIT_OK

    def one(self, conn):
        try:
            pid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        except OSError:
            return
        conn.settimeout(2.0)
        buf = b""
        try:
            while b"\n" not in buf and len(buf) <= REQUEST_MAX_BYTES:
                d = conn.recv(4096)
                if not d:
                    break
                buf += d
            try:
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                req = None
            try:
                rep = self.handle(req, pid if pid > 0 else None)
            except Exception as e:  # noqa: BLE001 - one bad request never ends the approver
                rep = {"ok": False, "reason": f"{type(e).__name__}"}
            conn.sendall(json.dumps(rep).encode() + b"\n")
        except (OSError, socket.timeout):
            pass


# ---- the service --------------------------------------------------------------------------

SHUTDOWN_REASON = "the station is shutting down"


def shutting_down():
    path = "/run/gale-power/shutdown"
    if FAKES:
        path = os.environ.get("GALE_KEY_TEST_SHUTDOWN", "")
    return os.path.exists(path)


class Service:
    ORDERS = ("prepare", "key", "grant", "step")  # taken from the station controller only

    def __init__(self, hc, peer_cgroup_fn=None):
        self.hc = hc
        self.log_path = os.path.join(hc.state_dir, LOG_NAME)
        self.log = KeyLog(self.log_path)
        self.peer_cgroup = peer_cgroup_fn or peer_cgroup  # injectable: tests stand in a peer's cgroup
        self.keyed = False
        # The controller unit's control group, as systemd names it. None: no controller order is taken;
        # find_controller asks again. A group that was found is kept.
        self.controller_cgroup, self.cgroup_asked = None, None
        self.cgroup_cause = []  # why the last question gave none: NO_ANSWER, or nothing
        self.find_controller()
        # The service tables, read once at start (docs/services.md, the loader's contract, rule 1).
        self.tables = services.load_all(owner_uid=marker_uid(), caller="gale-key", quiet=True)
        self.tables_refused = services.refused()
        self.port, self.port_why = None, "not opened yet"
        self.stop = False
        self.cpu_activity_instance = time.monotonic_ns()
        self.cpu_activity_keys = 0
        self.last_id = {}  # service -> time.monotonic() of its last counted ID
        self.tokens = {}  # token -> (binding, monotonic time of the prompt); memory only, never on disk
        self.last_key_ns = 0  # completion marker for station diagnostics
        self.grants = {}  # (service, standing mode) -> {"utc": when granted}; memory only
        self.unkey_srv = None
        self.key_srv = None  # the key socket, polled while keyed (busy_poll)
        self.unkey_conns = []  # unkey requests taken while keyed, answered after the unkey
        for r in self.log.read_for_restart():  # the ID survives a restart
            t = parse_utc(r.get("utc"))
            if t is None:
                continue
            svc = r.get("service")
            if (r.get("event") == "key-down" and r.get("id_sent") and r.get("exit") == EXIT_OK
                  and svc in self.tables):
                sid = self.tables[svc]["keying"]["station_id"]
                if sid is not None and r.get("kind") in sid["counts"]:
                    # last_id is monotonic: a wall-clock step within a run never moves the ID.
                    self.last_id[svc] = time.monotonic() - max(0.0, time.time() - t)

    def core_status(self, *, emcon_only=False):
        return core_status(self.hc, emcon_only=emcon_only)

    def find_controller(self, for_order=False):
        """Ask systemd for the controller's control group while it is not found: controller_cgroup, as at
        start. Never while keyed. Without an order, not within CGROUP_RETRY_S of the last answer."""
        if self.controller_cgroup is not None or self.keyed:
            return
        again = self.cgroup_asked is not None
        if again and not for_order and time.monotonic() - self.cgroup_asked < CGROUP_RETRY_S:
            return
        self.cgroup_cause = []
        self.controller_cgroup = controller_cgroup(self.hc.controller_unit, cause=self.cgroup_cause)
        self.cgroup_asked = time.monotonic()  # from the answer: a hung systemctl is not asked back to back
        if again and self.controller_cgroup is not None:
            self.log.write("controller-found", controller_unit=self.hc.controller_unit)

    def from_controller(self, pid):
        """True when the peer process runs in the station controller's systemd unit: its control
        group (the "0::" line of /proc/<pid>/cgroup) is the unit's, the whole path. A unit of the
        same name elsewhere (a user unit, another slice) is not the controller. With the unit's
        control group not found, no peer is."""
        if pid is None or self.controller_cgroup is None:
            return False
        return cgroup_v2_path(self.peer_cgroup(pid)) == self.controller_cgroup

    def no_cgroup_why(self):
        if self.cgroup_cause:
            return (f"{NO_ANSWER} about {self.hc.controller_unit}, so no order from the station controller is "
                    "taken: gale-key asks again")
        return (f"{self.hc.controller_unit} has no control group that systemd names, so no order from the station "
                "controller is taken: start the station controller. gale-key then finds it without a restart")

    def order_allowed(self, cmd, req, peer_uid, peer_pid):
        """An order from the controller, and from nowhere else: the steps on the screen too (Alex,
        2026-11-29), whose orders the controller carries from the core. The root peer exception of
        the retired CLI steps is gone."""
        return self.from_controller(peer_pid)

    # -- the port --
    def ensure_port(self):
        if self.port is not None:
            try:
                st = self.port.lines()
            except OSError as e:
                self.log.write("ptt-port-lost", reason=str(e)[:160])
                self.port.close()
                self.port, self.port_why = None, "the PTT port was lost"
                return
            if (st["rts"] or st["dtr"]) and not self.keyed:
                self.log.write("ptt-line-found-high", rts=st["rts"], dtr=st["dtr"])
                try:
                    self.port.clear_all()
                except OSError:
                    pass
            return
        if not os.path.lexists(self.hc.ptt_port):
            self.port_why = "the PTT port is not there (is the SCU-17 plugged in?)"
            return
        try:
            self.port = PttPort.open(self.hc.ptt_port)
            self.port_why = None
            self.log.write("ptt-port-held", port=os.path.basename(self.hc.ptt_port))
        except (Refused, Failed) as e:
            self.port_why = str(e)
            self.log.write("ptt-port-refused", reason=str(e)[:200])

    # -- the service tables --
    def table_of(self, req):
        """The table of the service the request names. Refused when it names none, or one with no
        loaded table (never a default)."""
        name = req.get("service")
        if name is None:
            raise Refused("the order names no service")
        if not isinstance(name, str):
            raise Refused("no table for service `(not a service name)`")
        try:
            return services.get(name)
        except services.ServiceError as e:
            raise Refused(str(e))

    def identity(self, table):
        """(call or None, station_id or None) for a key in this service. Refused when the service
        needs a call it does not have, or asks for an ID gale-key cannot make."""
        kt, svc = table["keying"], table["service"]
        sid = kt["station_id"]
        call, why = service_call(self.hc, table)
        if call is None:
            if sid is not None or kt["listen_only_without_call"]:
                raise Refused(f"no ID call for service {services.shown(svc)} ({why}): it listens only, and gale-key never keys it")
            return None, None
        if sid is not None:
            if sid["form"] not in ID_FORMS:
                raise Refused(f"service {svc}: its station ID form is not one gale-key makes ({', '.join(ID_FORMS)})")
            if sid["level_dbfs"] > MAX_PEAK_DBFS:
                raise Refused(f"service {svc}: its station ID level is over the {MAX_PEAK_DBFS:g} dBFS cap")
        return call, sid

    def channel(self, service, label, claim=None):
        """The order's channel as the station controller reports it (docs/station-controller.md,
        "What gale-key keeps"): {"label", "dial_hz", "mode"}, the label and service of the row of
        the controller's channel table it tuned, the dial and mode from its fresh CAT read. gale-key
        holds no channel table of its own. Refused unless the reported channel and service are the
        order's, and the claim too when the order names one."""
        if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
            raise Refused("channel is the channel's label")
        t = time.monotonic()
        rx = rx_radio(self.hc.rx_socket)
        self.channel_ms = round((time.monotonic() - t) * 1000.0, 1)
        if rx is None:
            raise Refused("the station controller isn't answering: the channel can't be checked; not keyed")
        if rx["channel"] != label:
            raise Refused(f"the radio is not on channel {label} (the station controller reports another channel): "
                          "not keyed")
        if rx["service"] != service:
            raise Refused(f"channel {label} is a {rx['service'] or 'no-service'} channel, not {service}")
        if claim is not None and rx["claim"] != claim:
            raise Refused("the radio is not under the order's claim (the station controller reports another claim): "
                          "not keyed")
        return {"label": label, "dial_hz": rx["dial_hz"], "mode": rx["mode"]}

    def markers(self):
        d = self.hc.state_dir
        return {n: read_marker(os.path.join(d, n)) for n in (INTERLOCK_NAME, PTT_CONFIRMED_NAME, ON_AIR_NAME)}

    def marker_ok(self, kv, name, method=None):
        """A marker is good only when it names itself (so one cannot be renamed into another), names
        this host, and, for PTT_CONFIRMED, the PTT method in use."""
        return (bool(kv) and kv.get("marker") == name and kv.get("host") == host_name()
                and (method is None or kv.get("ptt") == method))

    # -- the three interlocks: one code path for plan() and status --
    def check_dummy_load(self, m, now):
        """Raises Interlock unless the dummy-load interlock holds (this host, its name, the antenna
        setup it was confirmed on; no age limit)."""
        if m[INTERLOCK_NAME] is None:
            raise Interlock("the dummy load is not confirmed (the dummy-load step, on the STEPS screen)")
        check_interlock(os.path.join(self.hc.state_dir, INTERLOCK_NAME), True,
                        datetime.datetime.fromtimestamp(now, datetime.timezone.utc),
                        self.hc.radio_table, self.hc.channels_dir)

    def check_ptt_line(self, m, method):
        """Raises Interlock unless PTT_CONFIRMED holds for the PTT method in use."""
        if not self.marker_ok(m[PTT_CONFIRMED_NAME], PTT_CONFIRMED_NAME, method):
            raise Interlock(f"the PTT method in use ({method}) has not been confirmed on the dummy-load bench "
                            "(the bench step, then the PTT line step: in mARScom Station Setup, "
                            "\"Test the transmitter into the dummy load\")")

    def check_on_air(self, m):
        """Raises Interlock unless ON_AIR_ENABLED holds."""
        if not self.marker_ok(m[ON_AIR_NAME], ON_AIR_NAME):
            raise Interlock("on-air keying is not enabled: the first on-air key is not recorded on this station "
                            "(the first on-air step, on the STEPS screen)")

    def interlocks(self, method, method_why=None):
        """For status: {"dummy_load", "ptt_line", "on_air"}, each {"ok", "why"} (why "" when ok), from
        the very checks plan() makes. method None: the keying file is bad, and method_why says why."""
        m = self.markers()
        now = time.time()

        def one(check):
            try:
                check()
            except (Interlock, Refused) as e:
                return {"ok": False, "why": str(e)}
            return {"ok": True, "why": ""}

        def ptt():
            if method is None:
                raise Refused(method_why or "no PTT method")
            self.check_ptt_line(m, method)
        return {"dummy_load": one(lambda: self.check_dummy_load(m, now)), "ptt_line": one(ptt),
                "on_air": one(lambda: self.check_on_air(m))}

    # -- status --
    def service_status(self, now):
        """Per loaded service: whether it may key here, its ID call set. No
        value from a table, no call and no frequency."""
        out = {}
        for name, table in sorted(self.tables.items()):
            try:
                call, why = service_call(self.hc, table)
            except Refused as e:
                call, why = None, str(e)
            needs = table["keying"]["station_id"] is not None or table["keying"]["listen_only_without_call"]
            last = self.last_id.get(name)
            out[name] = {"transmit": table["transmit"], "id_call_set": call is not None,
                         "listen_only": table["transmit"] is False or (needs and call is None),
                         "why": None if call is not None or not needs else why,
                         "id_last_s_ago": None if last is None else round(time.monotonic() - last, 1)}
        return out

    def status(self):
        now = time.time()
        out = {"ok": True, "service": "gale-key", "keyed": self.keyed, "last_key_ns": self.last_key_ns,
               "ptt_port": "held" if self.port else "not held", "ptt_port_why": self.port_why,
               "grants": [{"service": s, "mode": m} for s, m in sorted(self.grants)],
               "controller_unit": self.hc.controller_unit,
               "controller_cgroup": "resolved" if self.controller_cgroup is not None else "unresolved",
               "services": self.service_status(now),
               "tables_refused": [name for name, _ in self.tables_refused],
               "retired_host_keys": self.hc.retired}
        if self.port:
            try:
                out["lines"] = self.port.lines()
            except OSError:
                out["lines"] = None
        why = [] if self.port else [self.port_why]
        if shutting_down():
            why.append(SHUTDOWN_REASON)
        if not self.tables:
            why.append("no service table is loaded: nothing keys")
        if self.controller_cgroup is None:
            why.append(self.no_cgroup_why())
        try:
            k = Keying(self.hc)
        except Refused as e:
            out.update(keying=str(e), ready=False, why_not=why + [str(e)], interlock=self.interlocks(None, str(e)))
            return out
        out["interlock"] = self.interlocks(k.method)
        m = self.markers()
        core = self.core_status()
        out.update(ptt=k.method, emcon=None if core is None else core.get("emcon"),
                   bench_confirmed=self.marker_ok(m[PTT_CONFIRMED_NAME], PTT_CONFIRMED_NAME, k.method),
                   on_air_enabled=self.marker_ok(m[ON_AIR_NAME], ON_AIR_NAME),
                   installed_ptt_line=self.hc.ptt_line)
        if core is None:
            why.append("the core does not answer: EMCON cannot be checked")
        elif core.get("emcon") is not False:
            why.append("EMCON is on")
        if not out["bench_confirmed"]:
            why.append(f"the PTT method {k.method} is not confirmed on the bench")
        if not out["on_air_enabled"]:
            why.append("the first on-air key (the first on-air step) is not recorded")
        out.update(ready=not why, why_not=why)
        return out

    # -- the gates --
    def emcon_check(self):
        if shutting_down():
            raise Refused(SHUTDOWN_REASON)
        core = self.core_status()
        if core is None:
            raise Refused("the core does not answer its status: EMCON cannot be checked, so nothing keys")
        if core.get("emcon") is not False:
            raise Refused("EMCON is on: nothing is keyed")
        return core

    def plan(self, req, now, peer_uid, for_key=True):
        """Check a key order; returns the plan, or raises Refused or Interlock with the reason."""
        kind = req.get("kind", "air")
        if kind not in ("air", "bench", "first"):
            raise Refused("kind is air, bench or first")
        if any(isinstance(k, str) and k.startswith("item_") for k in req):
            raise Refused("the order carries item_* fields: the bench step keys its plain tone only, and a sweep or "
                          "the stairs is the engineering kiosk's; not keyed")
        if self.port is None:
            raise Refused(f"the PTT port is not held: {self.port_why}")
        try:
            st = self.port.lines()
        except OSError as e:
            raise Refused(f"the PTT port: {e}")
        if st["rts"] or st["dtr"]:
            raise Refused("a PTT port line reads high while not keyed")
        k = Keying(self.hc)
        self.emcon_check()
        table = self.table_of(req)
        svc = table["service"]
        if not table["transmit"]:
            raise Refused(f"service {services.shown(svc)} only receives on this station")
        call, sid = self.identity(table)
        m = self.markers()
        method = k.method
        if kind == "bench":
            self.check_dummy_load(m, now)
            if for_key and req.get("confirm") != PHRASES["bench"]:
                raise Refused("the bench key needs the operator's typed answer to its question")
        else:
            self.check_ptt_line(m, method)
            if kind == "air":
                self.check_on_air(m)
            if kind == "first":
                if m[ON_AIR_NAME] is not None:
                    raise Refused("the first on-air key is already recorded on this station")
                if for_key and req.get("confirm") != PHRASES["first"]:
                    raise Refused("the first on-air key needs the operator's typed answer to its question (ON AIR)")
        claim = req.get("claim")
        if claim is not None and not (isinstance(claim, str) and CLAIM_RE.fullmatch(claim)):
            raise Refused("claim is the station controller's claim on the radio")
        label = req.get("channel")
        ch = self.channel(svc, label, claim)
        if not FREQ_RANGE_HZ[0] <= ch["dial_hz"] <= FREQ_RANGE_HZ[1]:
            raise Refused(f"channel {label} is outside HF")
        if ch["mode"] != radio_mode.DIG:
            raise Refused(f"channel {label} is not worked in DIG (all digital traffic is USB, in DIG): not keyed")
        if ch["mode"] != table["radio"]["default_mode"]:
            raise Refused(f"channel {label}: its mode is not service {svc}'s mode")
        control = req.get("control", "automatic")
        if kind in ("bench", "first"):
            control = "local"
        if control not in CONTROLS:
            raise Refused("control is automatic or local")
        why = services.key_refusal(table, ch["dial_hz"], data=True, automatic=control == "automatic")
        if why:
            raise Refused(f"channel {label}: {why}: not keyed")
        if for_key and claim is None:
            raise Refused("the order names no claim: gale-key keys only under the station controller's claim on "
                          "the radio")
        id_due = req.get("id_due", False)
        if not isinstance(id_due, bool):
            raise Refused("id_due is true or false")
        src = {}
        if req.get("wav"):
            if not isinstance(req["wav"], str) or not os.path.isabs(req["wav"]):
                raise Refused("wav is an absolute path")
            src["wav"] = req["wav"]
        elif req.get("tone") is not None and kind in ("bench", "first"):
            try:
                hz, secs = float(req["tone"]), float(req.get("tone_s", 5.0))
            except (TypeError, ValueError):
                raise Refused("tone and tone_s are numbers")
            if not 300 <= hz <= 3000 or not 0.5 <= secs <= 20:
                raise Refused("tone 300 to 3000 Hz, tone_s 0.5 to 20 s")
            src.update(tone=hz, tone_s=secs)
        else:
            raise Refused("give wav (or, on the bench and for the first on-air key, tone)")
        return {"kind": kind, "method": method, "channel": ch, "service": svc, "table": table, "control": control,
                "call": call, "station_id": sid, "src": src, "claim": claim,
                "id_due": id_due,
                "final": bool(req.get("final")) or kind == "first"}

    def recheck(self, p, steps=None):
        """While keyed, and just before PTT on: None, or why to stop. steps: a StepTimes, marked after the keying
        file's read (recheck_keying), the core's status (recheck_core) and the ID call's read (recheck_call)."""
        if shutting_down():
            return SHUTDOWN_REASON
        mark = steps.mark if steps is not None else (lambda name: None)
        try:
            k = Keying(self.hc)
        except Refused as e:
            return str(e)
        finally:
            mark("recheck_keying")
        if k.method != p["method"]:
            return "the PTT method changed"
        core = self.core_status(emcon_only=True)
        mark("recheck_core")
        if core is None:
            return "the core does not answer: EMCON cannot be checked"
        if core.get("emcon") is not False:
            return "EMCON is on"
        if p["call"] is not None:
            try:
                call = service_call(self.hc, p["table"])[0]
            except Refused:
                call = None
            mark("recheck_call")
            if call is None:
                return "the ID call is gone"
            if call != p["call"]:
                return "the ID call changed"
        return None

    def rlsu_gate(self, schedule, claim, o=None):
        """After waveform and watchdog preparation, wait for the controller's go before PTT: from the reply's target
        less the PTT lead, ask (rx_radio, rlsu_reply) until it answers ready or the latest start less the lead has
        passed. The controller's go holds the frame, its claim and the ale grant; the traffic listen is reported with
        it, not waited on (141B Notice 1 C.5.2.4.2.3). A refusal carries what the listen read (rlsu_listen_text)."""
        start = schedule["target"] - PTT_SETTLE_S - 0.010
        stop = schedule["latest"] - PTT_SETTLE_S - 0.010
        monotonic_stop = time.monotonic() + max(0, stop - time.time())
        listen = None
        while time.time() < stop and time.monotonic() < monotonic_stop:
            if self.unkey_poll() or signal.sigpending().intersection(BLOCKED):
                return "RLSU reply cancelled before PTT" + rlsu_listen_text(listen)
            if time.time() < start:
                time.sleep(min(0.01, max(0, start - time.time())))
                continue
            reply = rx_radio(self.hc.rx_socket, min(0.04, max(0.001, stop - time.time())),
                             {"rlsu_reply": schedule["frame"], "claim": claim})
            if reply is None:
                return "RLSU reply clearance is unavailable" + rlsu_listen_text(listen)
            if isinstance(reply.get("listen"), dict):
                listen = reply["listen"]
            if reply.get("ready") is True and time.time() < stop:
                if o is not None:
                    o.alt_taken = bool(reply.get("busy")) and o.alt_wav is not None
                return None
            time.sleep(0.01)
        return "RLSU reply missed its PTT deadline" + rlsu_listen_text(listen)

    @staticmethod
    def made(p):
        """True when gale-key makes the audio itself: a step's tone."""
        return "tone" in p["src"]

    def item(self, p):
        """(bytes or None, digest): the WAV read once, its sha256; for a tone, its parameters."""
        if "tone" in p["src"]:
            return None, f"tone:{p['src']['tone']:g}:{p['src']['tone_s']:g}"
        try:
            with open(p["src"]["wav"], "rb") as f:
                data = f.read(ITEM_MAX_BYTES + 1)
        except OSError as e:
            raise Refused(f"WAV: {e.strerror}")
        if len(data) > ITEM_MAX_BYTES:
            raise Refused("the WAV is too large")
        return data, hashlib.sha256(data).hexdigest()

    def order_sha256(self, req, p, peer_uid):
        """The wav_sha256 a key order must carry: the sha256, in hex, of the WAV the station
        controller built, taken by the controller when it built it. Refused without one, or with a
        tone in place of a WAV. None for a step's tone alone (a bench or first on-air key of a tone). A
        step's WAV names its bytes like any key."""
        if p["kind"] in STEP_KEY_KINDS and self.made(p) and req.get("standing") is None:
            if req.get("wav_sha256") is not None:
                raise Refused("an order with wav_sha256 keys a WAV: a tone is a step's, bound by its token; not keyed")
            return None
        want = req.get("wav_sha256")
        if not isinstance(want, str) or not SHA256_RE.fullmatch(want):
            raise Refused("the order carries no wav_sha256 (the sha256 of its WAV, 64 hex digits): every key order "
                          "from the station controller names the bytes it keys; not keyed")
        if "wav" not in p["src"]:
            raise Refused("an order with wav_sha256 keys a WAV: a tone is the root bench step's; not keyed")
        return want

    @staticmethod
    def binding(p, req, digest):
        """What a confirmation token is bound to: the item's bytes (sha256) and every choice that
        decides what goes on air: service, channel, frequency, mode, PTT method, kind, control and
        the final mark."""
        ch = p["channel"]
        b = {"kind": p["kind"], "service": p["service"], "channel": ch["label"], "dial_hz": ch["dial_hz"],
             "mode": ch["mode"], "method": p["method"], "control": p["control"],
             "final": bool(req.get("final")), "item": digest}
        return hashlib.sha256(json.dumps(b, sort_keys=True).encode()).hexdigest()

    def confirm_min_s(self):
        if FAKES and os.environ.get("GALE_KEY_TEST_CONFIRM_MIN_S"):
            return float(os.environ["GALE_KEY_TEST_CONFIRM_MIN_S"])
        return CONFIRM_MIN_S

    # -- standing grants --
    def standing_check(self, mode, table):
        """The gates a standing grant needs now; returns the service, or raises."""
        if mode not in STANDING_MODES:
            raise Refused(f"standing mode is one of {', '.join(STANDING_MODES)}")
        svc = table["service"]
        if not table["transmit"]:
            raise Refused(f"service {svc} only receives on this station")
        if mode not in table["messages"]["automatic_modes"]:
            raise Refused(f"service {services.shown(svc)} allows no {mode} sends (its table's automatic_modes)")
        if self.port is None:
            raise Refused(f"the PTT port is not held: {self.port_why}")
        k = Keying(self.hc)
        self.emcon_check()
        self.identity(table)
        m = self.markers()
        if not self.marker_ok(m[PTT_CONFIRMED_NAME], PTT_CONFIRMED_NAME, k.method):
            raise Interlock(f"the PTT method in use ({k.method}) has not been confirmed on the dummy-load bench")
        if not self.marker_ok(m[ON_AIR_NAME], ON_AIR_NAME):
            raise Interlock("on-air keying is not enabled: the first on-air key is not recorded")
        return svc

    @staticmethod
    def standing_binding(mode, service):
        return hashlib.sha256(json.dumps({"kind": "standing", "mode": mode, "service": service},
                                         sort_keys=True).encode()).hexdigest()

    def revoke(self, why, keys=None):
        """Revoke grants: keys is a list of (service, mode), or None for every grant."""
        for key in list(keys if keys is not None else self.grants):
            if self.grants.pop(key, None) is not None:
                self.log.write("grant-revoked", service=key[0], mode=key[1], reason=why)

    def refresh_grants(self):
        """Revoke what no longer holds: EMCON on, core silent or keying file bad."""
        if not self.grants:
            return
        try:
            Keying(self.hc)
        except Refused:
            self.revoke("the keying file is unreadable")
            return
        core = self.core_status()
        if core is None or core.get("emcon") is not False:
            self.revoke("EMCON on" if core is not None else "the core does not answer")
            return
        self.revoke("service is no longer loaded", [key for key in self.grants if key[0] not in self.tables])

    def grant(self, req):
        """{"cmd": "grant", "mode": M, "service": S, "token": T}: after the operator's y to a
        standing:M prepare for S."""
        mode = req.get("mode")
        tok = req.get("token")
        entry = self.tokens.pop(tok, None) if isinstance(tok, str) else None
        svc = None
        try:
            if entry is None:
                raise Refused("no operator confirmation: prepare kind standing:<mode>, show the operator the y "
                              "prompt, and grant with its token only after y")
            svc = self.standing_check(mode, self.table_of(req))
            age = time.monotonic() - entry[1]
            if age > CONFIRM_TTL_S:
                raise Refused(f"the operator's confirmation is over {CONFIRM_TTL_S:g} s old: ask again")
            if age < self.confirm_min_s():
                raise Refused("the grant came too soon after the y prompt for a person to have answered it")
            if self.standing_binding(mode, svc) != entry[0]:
                raise Refused("the operator's confirmation was for another mode or service")
        except Interlock as e:
            return {"ok": False, "exit": EXIT_INTERLOCK, "reason": str(e)}
        except Refused as e:
            self.log.write("grant-refused", mode=mode if mode in STANDING_MODES else None, service=svc, reason=str(e))
            return {"ok": False, "exit": EXIT_REFUSED, "reason": str(e)}
        self.grants[(svc, mode)] = {"utc": utc_text()}
        self.log.write("grant", mode=mode, service=svc)
        return {"ok": True, "exit": EXIT_OK, "mode": mode, "service": svc}

    def new_token(self, binding, now):
        if len(self.tokens) >= CONFIRM_MAX_TOKENS:
            self.tokens.pop(min(self.tokens, key=lambda t: self.tokens[t][1]))
        tok = secrets.token_hex(16)
        self.tokens[tok] = (binding, now)
        return tok

    def prepare(self, req, peer_uid):
        """Every gate, as for the key; then a one-shot token for exactly this item. The caller shows
        the operator the y prompt when it asks for this, and keys with the token only after y.
        kind standing:<mode> prepares a standing grant instead (grant)."""
        now = time.monotonic()
        self.tokens = {t: v for t, v in self.tokens.items() if now - v[1] <= CONFIRM_TTL_S}
        kind = req.get("kind", "air")
        try:
            if kind in STEP_PREPARE_KINDS:
                return self.step_prepare(STEP_PREPARE_KINDS[kind], now)
            if isinstance(kind, str) and kind.startswith("standing:"):
                mode = kind.split(":", 1)[1]
                svc = self.standing_check(mode, self.table_of(req))
                return {"ok": True, "exit": EXIT_OK, "token": self.new_token(self.standing_binding(mode, svc), now),
                        "expires_s": CONFIRM_TTL_S, "confirm": {"kind": "standing", "mode": mode, "service": svc}}
            p = self.plan(req, time.time(), peer_uid, for_key=False)
            _, digest = self.item(p)
            b = self.binding(p, req, digest)
        except Interlock as e:
            return {"ok": False, "exit": EXIT_INTERLOCK, "reason": str(e)}
        except Refused as e:
            return {"ok": False, "exit": EXIT_REFUSED, "reason": str(e)}
        confirm = {"kind": p["kind"], "service": p["service"], "channel": p["channel"]["label"],
                   "control": p["control"], "id": p["station_id"] is not None, "ptt": p["method"]}
        if p["kind"] in STEP_KEY_KINDS:  # a step on the screen: its question and the answer it wants
            what = self.item_text(p)
            if p["kind"] == "bench":
                q = (f"This keys the radio into the dummy load: {what} on {confirm['channel']} ({confirm['service']}), "
                     f"PTT {p['method']}.")
            else:
                q = (f"This keys the radio ON AIR on {confirm['channel']} ({confirm['service']}), PTT {p['method']}, "
                     "the first time on this station.")
            confirm.update(question=q, phrase=PHRASES[p["kind"]])
            if "tone" in p["src"]:
                confirm.update(tone_hz=p["src"]["tone"], tone_s=p["src"]["tone_s"])
        return {"ok": True, "exit": EXIT_OK, "token": self.new_token(b, now), "expires_s": CONFIRM_TTL_S,
                "confirm": confirm}

    @staticmethod
    def item_text(p):
        """What the step keys, as its question names it."""
        src = p["src"]
        if "tone" in src:
            return f"a {src['tone']:g} Hz tone for {src['tone_s']:g} s"
        return "the WAV"

    # -- the steps on the screen that key nothing (docs/gale-tx.md, "The steps on the screen") --
    @staticmethod
    def step_binding(step, method, bench_utc=None):
        return hashlib.sha256(json.dumps({"step": step, "method": method, "bench": bench_utc},
                                         sort_keys=True).encode()).hexdigest()

    def step_gates(self, step):
        """(binding, question, phrase) for the dummy-load, clear or confirm-PTT step now; raises
        Refused or Interlock with why it cannot be made."""
        check_host()
        if step == CLEAR_STEP:
            if not os.path.lexists(os.path.join(self.hc.state_dir, INTERLOCK_NAME)):
                raise Refused(NOTHING_TO_CLEAR)
            return self.step_binding(step, None), CLEAR_QUESTION, PHRASES["clear"]
        if step == PTT_CLEAR_STEP:
            return self.step_binding(step, None), PTT_CLEAR_QUESTION, PHRASES["clear"]
        k = Keying(self.hc)
        if step == "dummy_load":
            _, why = antenna_now(self.hc.radio_table, self.hc.channels_dir)
            if why:
                raise Interlock(why)
            return (self.step_binding(step, k.method),
                    "The radio's antenna output goes to a dummy load, now.", PHRASES["dummy"])
        last, why = bench_fact(self.log_path, k.method)
        if why:
            raise Interlock(why)
        return (self.step_binding(step, k.method, last.get("utc")),
                f"On the bench key at {last.get('utc')} ({k.method}), the radio went to transmit and back.",
                PHRASES["ptt"])

    def step_prepare(self, step, now):
        b, question, phrase = self.step_gates(step)
        return {"ok": True, "exit": EXIT_OK, "token": self.new_token(b, now), "expires_s": CONFIRM_TTL_S,
                "confirm": {"kind": "step", "step": step, "question": question, "phrase": phrase}}

    def step_act(self, req):
        """The act of the dummy-load, clear or confirm-PTT step: the prepare's token, spent here, made
        or refused, and the typed answer. Then the root approver writes the marker, or removes it."""
        tok = req.get("token")
        entry = self.tokens.pop(tok, None) if isinstance(tok, str) else None
        step = req.get("step")
        try:
            if step not in ("dummy_load", CLEAR_STEP, "ptt_line", PTT_CLEAR_STEP):
                raise Refused("step is dummy_load, dummy_load_clear, ptt_line or ptt_line_clear (the bench and "
                              "first on-air steps are keys)")
            if entry is None:
                raise Refused("no operator confirmation: prepare the step, show its question, and act with its "
                              "token only after the answer")
            age = time.monotonic() - entry[1]
            if age > CONFIRM_TTL_S:
                raise Refused(f"the step's question is over {CONFIRM_TTL_S:g} s old: ask again")
            if age < self.confirm_min_s():
                raise Refused("the answer came too soon after the question for a person to have given it")
            b, _, phrase = self.step_gates(step)
            if b != entry[0]:
                raise Refused("the answer was for another question (the step, the PTT method or the bench key "
                              "differ): ask again")
            if req.get("phrase") != phrase:
                raise Refused(f"the typed answer is not {phrase}: nothing is written")
        except Interlock as e:
            self.log.write("step-refused", step=str(step)[:20], reason=str(e))
            return {"ok": False, "exit": EXIT_INTERLOCK, "reason": str(e)}
        except Refused as e:
            self.log.write("step-refused", step=str(step)[:20], reason=str(e))
            return {"ok": False, "exit": EXIT_REFUSED, "reason": str(e)}
        if step == PTT_CLEAR_STEP:  # first, so a grant ends even when the approver fails
            self.revoke("the PTT line step is cleared")
        rep = approver_ask(self.hc, step)
        self.log.write("step", step=step, ok=bool(rep.get("ok")), **({} if rep.get("ok") else
                                                                    {"reason": str(rep.get("reason"))[:200]}))
        if not rep.get("ok"):
            return {"ok": False, "exit": EXIT_FAILED, "reason": str(rep.get("reason") or "the approver refused")}
        if step in (CLEAR_STEP, PTT_CLEAR_STEP):  # ok, exit and step only: the core passes no other member on (core docs/api.md)
            return {"ok": True, "exit": EXIT_OK, "step": step}
        return {"ok": True, "exit": EXIT_OK, "step": step, "marker": rep.get("marker")}

    def steps(self):
        """What the kiosk's step screen shows (docs/gale-tx.md, "The state reported up"). No call, no
        frequency."""
        now = time.time()
        try:
            method, mwhy = Keying(self.hc).method, None
        except Refused as e:
            method, mwhy = None, str(e)
        il = self.interlocks(method, mwhy)
        m = self.markers()
        dl, ptt, air = m[INTERLOCK_NAME], m[PTT_CONFIRMED_NAME], m[ON_AIR_NAME]
        t = written_time(dl)
        dummy = {"ok": il["dummy_load"]["ok"], "why": il["dummy_load"]["why"],
                 "written": (dl or {}).get("written"), "age_s": None if t is None else max(0, round(now - t)),
                 "left_s": None,  # no time limit: it holds until cleared or the antenna setup changes
                 "attested": attested_by(dl)}
        last, bwhy = bench_fact(self.log_path, method, now)
        bt = parse_utc((last or {}).get("utc"))
        bench = {"ok": bwhy is None, "why": bwhy or "", "at": (last or {}).get("utc"),
                 "age_s": None if bt is None else max(0, round(now - bt)),
                 "ptt": (last or {}).get("ptt"), "service": (last or {}).get("service"),
                 "channel": (last or {}).get("channel"),
                 "result": None if last is None else "keyed" if ended_clean(last) else "cut",
                 "keyed_s": (last or {}).get("keyed_s"), "unkey": (last or {}).get("unkey")}
        ptt_line = {"ok": il["ptt_line"]["ok"], "why": il["ptt_line"]["why"], "written": (ptt or {}).get("written"),
                    "ptt": (ptt or {}).get("ptt"), "attested": attested_by(ptt)}
        first = {"ok": il["on_air"]["ok"], "why": il["on_air"]["why"], "written": (air or {}).get("written"),
                 "attested": attested_by(air)}
        # docs/gale-tx.md, "The state reported up": the first step not done, in the order of the
        # table, or None when all are. On air (first_on_air holds), the dummy-load and bench steps
        # are bench work only, and next skips them while the PTT line is confirmed; when it is not,
        # confirming it again is bench work, and the table order stands.
        order = (("dummy_load", dummy), ("bench", bench), ("ptt_line", ptt_line), ("first_on_air", first))
        if first["ok"] and ptt_line["ok"]:
            order = order[2:]
        nxt = next((name for name, st in order if not st["ok"]), None)
        return {"ok": True, "exit": EXIT_OK, "ptt": method, "dummy_load": dummy, "bench": bench,
                "ptt_line": ptt_line, "first_on_air": first, "next": nxt}

    def audio(self, p, data, now):
        """(48 kHz WAV path, seconds, peak, id_sent): from the bytes read once, with the ID after the
        burst when one is due."""
        import numpy as np
        if data is None:
            x = make_tone(p["src"]["tone"], p["src"]["tone_s"], -10.0)
            stem = f"tone-{p['src']['tone']:g}Hz"
        else:
            rate, x = wav_from_bytes(data)
            x = to_out_rate(rate, x)
            stem = os.path.splitext(os.path.basename(p["src"]["wav"]))[0][:60]
        peak = peak_dbfs(x)
        if peak is not None and peak > MAX_PEAK_DBFS + PEAK_TOLERANCE_DB:
            raise Refused(f"the audio peaks at {peak:.2f} dBFS, over the {MAX_PEAK_DBFS:g} dBFS cap; refused, not "
                          "scaled (gale-tx writes -6 dBFS)")
        if "gain_db" in p:
            p["payload_s"] = x.size / OUT_RATE  # before any station ID
            if p["gain_db"]:
                x = np.rint(x * 10 ** (p["gain_db"] / 20)).astype(np.int16)
                peak = peak_dbfs(x)
        id_audio = None
        sid = p["station_id"]
        if sid is not None and p["call"] is not None:
            id_audio = np.concatenate([np.zeros(int(sid["gap_s"] * OUT_RATE), dtype=np.int16),
                                       morse_audio(p["call"], sid["wpm"], sid["tone_hz"], sid["level_dbfs"]),
                                       np.zeros(int(0.2 * OUT_RATE), dtype=np.int16)])
        if id_audio is not None:
            x = np.concatenate([x, id_audio])
        seconds = x.size / OUT_RATE
        d = self.hc.keyed_dir
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{stem}.48k.wav")
        write_wav(path, x)
        self.made_wav = path
        return path, seconds, peak, id_audio is not None

    def key(self, req, peer_uid, peer_pid=None):
        """_key, then the 48 kHz copy it played is removed, keyed or not."""
        self.made_wav = self.made_alt = None
        try:
            rep = self._key(req, peer_uid, peer_pid)
            if req.get("kind") == "first" and rep.get("kind") == "first":
                # The first on-air step: the root approver records it when the key ended clean.
                if rep.get("exit") == EXIT_OK and rep.get("keyed") and rep.get("unkey") == "sent":
                    a = approver_ask(self.hc, "on_air")
                    rep["marker"] = a.get("marker") if a.get("ok") else None
                    if not a.get("ok"):
                        rep["marker_why"] = str(a.get("reason") or "the approver refused")
                    self.log.write("step", step="first_on_air", ok=bool(a.get("ok")),
                                   **({} if a.get("ok") else {"reason": rep["marker_why"][:200]}))
                else:
                    rep.update(marker=None, marker_why="the key did not end cleanly with PTT off sent: nothing is "
                                                       "recorded")
            return rep
        finally:
            for made in (self.made_wav, self.made_alt):
                if made:
                    try:
                        os.unlink(made)
                    except OSError:
                        pass
            self.made_wav = self.made_alt = None

    def ale_answer_check(self, req, standing, table):
        """Individual answers and link termination identify both stations. A collective
        response also proves selection and slot against the decoded call (A.5.5.4).
        AllCall has no response. The controller checks termination against the link."""
        a = req.get("ale_answer")
        if standing != "ale":
            if a is not None:
                raise Refused("ale_answer belongs to a key under the standing grant of ale alone")
            return
        if not isinstance(a, dict) or (set(a) != {"to", "peer"} and "call" not in a):
            raise Refused("a key under the ale grant requires a station answer: the order names "
                          "ale_answer {to, peer}; nothing else keys under it")
        to, peer = a.get("to"), a.get("peer")
        if not all(isinstance(x, str) and ALE_INDIVIDUAL_RE.fullmatch(x) for x in (to, peer)) or to == peer:
            raise Refused("ale answers require distinct individual station identities")
        if "call" in a:
            # Check the minimum response length now and the actual audio just before keying.
            words = 2 * ((len(peer) + 2) // 3) + (len(to) + 2) // 3 + int(a.get("lqa") is True)
            if req.get("rlsu_reply") is not None or not services.ale_slot_fits(a, time.time(), words * .392):
                raise Refused("invalid or missed ale response slot")
        own = service_call(self.hc, table)[0]
        if own is None or to != own:
            raise Refused(f"the ale grant covers an answer to a call to this station's own {table['service']} "
                          "address only")

    def ale_follow_on_check(self, req, standing, table):
        """Confine the follow-on grant to an individual in-link reply."""
        reply = req.get("ale_follow_on")
        if standing != services.ALE_FOLLOW_ON_MODE:
            if reply is not None:
                raise Refused("ale_follow_on belongs to the follow-on reply grant alone")
            return
        if not isinstance(reply, dict) or set(reply) != {"to", "peer"} or req.get("final") is not False:
            raise Refused("the follow-on reply grant requires an individual reply under an active claim")
        own = service_call(self.hc, table)[0]
        to, peer = reply["to"], reply["peer"]
        if (not all(isinstance(x, str) and len(x) <= 6 and ALE_INDIVIDUAL_RE.fullmatch(x) for x in (to, peer)) or
                to != own or peer == to):
            raise Refused("the follow-on reply grant requires an individual AQC link to this station")

    @staticmethod
    def radio_mismatch(rx, p):
        """None when the controller's report of the radio is the order's: dial, mode, channel,
        service and claim. Else the names of what differs (never a value)."""
        ch = p["channel"]
        bad = [name for name, got, want in (("dial", rx["dial_hz"], ch["dial_hz"]), ("mode", rx["mode"], ch["mode"]),
                                            ("channel", rx["channel"], ch["label"]),
                                            ("service", rx["service"], p["service"]),
                                            ("claim", rx["claim"], p["claim"])) if got != want]
        return ", ".join(bad) or None

    def _key(self, req, peer_uid, peer_pid=None):
        now = time.time()
        # Each step's ms from the order's connection, written with the record (issue #98): "handle" is the
        # request's read and what handle() runs before this (refresh_grants, the order's source, a pending result).
        steps = StepTimes(getattr(self, "order_t0", None))
        self.order_t0 = None
        steps.mark("handle")
        self.channel_ms = None
        fields = {"kind": req.get("kind", "air")}
        tok = req.get("token")
        entry = self.tokens.pop(tok, None) if isinstance(tok, str) else None  # spent here, used or not
        standing = req.get("standing")
        digest = alt48 = None
        schedule = req.get("rlsu_reply")
        try:
            if schedule is not None:
                if (standing != "ale" or not isinstance(schedule, dict) or
                        not isinstance(schedule.get("frame"), str) or not schedule["frame"].isdecimal() or
                        any(type(schedule.get(k)) not in (int, float) for k in ("target", "latest")) or
                        not time.time() < schedule["latest"] < time.time() + 2 or
                        not 0 < schedule["latest"] - schedule["target"] < 0.1):
                    raise Refused("invalid RLSU reply schedule")
                alt = schedule.get("alt")
                if alt is not None and (not isinstance(alt, dict) or set(alt) != {"wav", "wav_sha256"}
                                        or not isinstance(alt["wav"], str)
                                        or not isinstance(alt["wav_sha256"], str)
                                        or not SHA256_RE.fullmatch(alt["wav_sha256"])
                                        or os.path.dirname(alt["wav"]) != os.path.dirname(str(req.get("wav")))):
                    raise Refused("invalid RLSU reply alternative")
            if standing is not None:
                if tok is not None:
                    raise Refused("a key carries a token or names a standing grant, not both")
                if standing not in STANDING_MODES:
                    raise Refused(f"standing mode is one of {', '.join(STANDING_MODES)}")
                if req.get("kind", "air") != "air":
                    raise Refused("a standing grant covers on-air keys only")
                if req.get("control", "automatic") != "automatic":
                    raise Refused("a key under a standing grant is under automatic control")
                self.refresh_grants()
                table = self.table_of(req)
                svc = table["service"]
                self.ale_answer_check(req, standing, table)
                self.ale_follow_on_check(req, standing, table)
                if (svc, standing) not in self.grants:
                    raise Refused(f"no standing grant for {standing} in service {services.shown(svc)}: the operator's y when turning "
                                  "it on grants it")
                p = self.plan(req, now, peer_uid)
            elif req.get("ale_follow_on") is not None:
                raise Refused("ale_follow_on belongs to the follow-on reply grant alone")
            elif req.get("ale_answer") is not None:
                raise Refused("ale_answer belongs to a key under the standing grant of ale alone")
            elif tok is None and self.from_controller(peer_pid):
                # The operator's y is checked in the kiosk and the core (Alex, lean SIS, #18 D11, D13):
                # the controller orders an operator's air key with no token. Every other gate holds.
                if req.get("kind", "air") != "air" or req.get("control") != "local":
                    raise Refused("an order with no token is the controller's operator air key, under local "
                                  "control; an automatic key names its standing grant")
                p = self.plan(req, now, peer_uid)
            else:
                if entry is None:
                    raise Refused("no operator confirmation: ask the service to prepare the send, show the operator "
                                  "the y prompt, and key with its token only after y")
                p = self.plan(req, now, peer_uid)
                age = time.monotonic() - entry[1]
                if age > CONFIRM_TTL_S:
                    raise Refused(f"the operator's confirmation is over {CONFIRM_TTL_S:g} s old: ask again")
                if age < self.confirm_min_s():
                    raise Refused("the send came too soon after the y prompt for a person to have answered it")
            steps.mark("gates")  # the order's gates: grant or token, plan (keying file, EMCON, markers, channel)
            if self.channel_ms is not None:
                steps.ms["gates_controller"] = self.channel_ms  # the controller's channel report, inside gates
            want = self.order_sha256(req, p, peer_uid)
            data, digest = self.item(p)  # read once: these bytes are hashed, checked and played
            steps.mark("wav_read")
            if want is not None and digest != want:
                raise Refused("the WAV is not the one the order names: its sha256 is not the order's wav_sha256; "
                              "not keyed")
            if entry is not None and self.binding(p, req, digest) != entry[0]:
                raise Refused("the operator's confirmation was for another item (audio, service, channel, "
                              "frequency, mode, PTT method, kind, control or final differ)")
            fields.update(kind=p["kind"], service=p["service"], channel=p["channel"]["label"], control=p["control"],
                          standing=standing, claim=p["claim"])
            burst = self.outbox_burst(req.get("wav"))
            if burst:
                fields["burst"] = burst  # key-up carries it: a restart mid-key is reconciled (reconcile_outbox)
            steps.mark("checks")  # the order's sha256, its binding, the outbox burst
            device = check_card(self.hc.audio_card)
            steps.mark("card")
            if "gain_db" in req:
                gain = req["gain_db"]
                if p["kind"] != "air" or data is None or type(gain) is not int or not -12 <= gain <= 0:
                    raise Refused("payload gain must be a whole number from -12 to 0 dB")
                p["gain_db"] = gain
            wav48, seconds, peak, id_sent = self.audio(p, data, now)
            steps.mark("wav_write")  # the 48 kHz audio, with the ID when due, written for the player
            fields["id_sent"] = id_sent
            if schedule is not None and schedule.get("alt"):
                # The reply the traffic listen selects when it reads occupied (CONTINUE, NO_TRAF_CHAN): bound by its own
                # sha256 like the order's WAV, converted now, played in place of it if the go says busy.
                alt = schedule["alt"]
                p_alt = dict(p, src=dict(p["src"], wav=alt["wav"]))
                data_alt, digest_alt = self.item(p_alt)
                if digest_alt != alt["wav_sha256"]:
                    raise Refused("the alternative WAV is not the one the order names: its sha256 is not the "
                                  "alternative's wav_sha256; not keyed")
                main48 = self.made_wav
                alt48, seconds_alt, _peak, _id = self.audio(p_alt, data_alt, now)
                self.made_alt, self.made_wav = alt48, main48
                if abs(seconds_alt - seconds) > 0.05:
                    raise Refused("the alternative reply is not as long as the reply: not keyed")
        except Interlock as e:
            self.log.write("refused", reason=str(e), **steps.fields(), **fields)
            return {"ok": False, "exit": EXIT_INTERLOCK, "reason": str(e), "keyed": False, "sha256": digest}
        except Refused as e:
            self.log.write("refused", reason=str(e), **steps.fields(), **fields)
            return {"ok": False, "exit": EXIT_REFUSED, "reason": str(e), "keyed": False, "sha256": digest}
        out = {"kind": p["kind"], "ptt": p["method"], "seconds": round(seconds, 3), "peak_dbfs": peak,
               "id_sent": False, "keyed": False, "sha256": digest}
        # The one check before PTT on: the station controller, which owns CAT and the claim, says where
        # the radio is. gale-key keys only when that is the order's dial, mode, channel, service and claim.
        rx = rx_radio(self.hc.rx_socket)
        steps.mark("controller")  # the station controller's radio report, just before PTT on (rx_radio)
        if rx is None:
            why = "the station controller isn't answering: the radio can't be checked; not keyed"
        else:
            bad = self.radio_mismatch(rx, p)
            why = f"the radio is not where the order says (the station controller reports another {bad}): " \
                  "not keyed" if bad else None
        answer = req.get("ale_answer") or {}
        if not why and "call" in answer and not services.ale_slot_fits(answer, time.time(), seconds):
            why = "missed ALE response slot"
        if why:
            self.log.write("refused", reason=why, **steps.fields(), **fields)
            return dict(out, ok=False, exit=EXIT_REFUSED, reason=why)
        ptt = LinePtt(self.port, p["method"])
        o = argparse.Namespace(playback_s=seconds + KEY_MARGIN_S, device=device, tx_dir=self.hc.state_dir, port=self.port,
                               alt_wav=alt48, alt_taken=False,
                               slot_answer=answer if "call" in answer else None,
                               recheck=lambda st=None: self.recheck(p, st), unkey_poll=self.unkey_poll,
                               played_start=None, start_up=None, ptt_on=None, steps=steps,
                               rlsu_gate=(lambda: self.rlsu_gate(schedule, p["claim"], o)) if schedule else None)
        self.cpu_activity_keys += 1
        self.keyed = True
        # From PTT on, an error no gate caught cannot say "not keyed" (error_reply).
        o.on_keyed = lambda: setattr(self, "key_ran", (EXIT_FAILED, None))
        try:
            code, reason, keyed_s, late = key_and_play(o, ptt, wav48, seconds, self.log, fields)
            if self.key_ran and code != EXIT_OK:
                self.key_ran = (code, reason)  # a cut, or PTT off not sent: its own words stay
        except Failed as e:
            self.log.write("failed", reason=str(e), **steps.fields(), **fields)
            return dict(out, ok=False, exit=EXIT_FAILED, reason=str(e))
        finally:
            self.keyed = False
        self.answer_unkeys()
        if {signal.SIGTERM, signal.SIGINT, signal.SIGHUP} & set(late):
            self.stop = True
        if code in (EXIT_FAILED, EXIT_REFUSED):  # refused before PTT on: a missed slot
            return dict(out, ok=False, exit=code, reason=reason)
        self.last_key_ns = time.time_ns()
        id_sent = id_sent and code == EXIT_OK
        sid = p["station_id"]
        if id_sent and sid is not None and p["kind"] in sid["counts"]:  # a bench ID (a dummy load) is no on-air ID
            self.last_id[p["service"]] = time.monotonic()  # the ID ends the audio: it went out as the key ended
        self.refresh_grants()
        # played_end: a burst played in full had left the air no earlier than its player's start plus its
        # length, in Unix seconds; the station controller hands it to ale-link as the frame's end. start_up_s: the
        # player's start-up to its sound card's start, measured (device_start_up), when it was read. ptt_on: the wall
        # clock just after PTT on read back high, and lead_set_ms the lead it waited before the player (PTT_SETTLE_S):
        # the station controller measures the PTT lead from them (docs/test-procedure.md, "The PTT lead").
        played = {"played_end": round(o.played_start + seconds, 3)} \
            if code == EXIT_OK and isinstance(o.played_start, float) else {}
        if played and "payload_s" in p:
            played["payload_s"] = p["payload_s"]
        if played and isinstance(getattr(o, "start_up", None), float):
            played["start_up_s"] = round(o.start_up, 4)
        if played and isinstance(getattr(o, "ptt_on", None), float):
            played.update(ptt_on=round(o.ptt_on, 4), lead_set_ms=round(PTT_SETTLE_S * 1000))
        return dict(out, ok=code == EXIT_OK, exit=code, reason=reason, keyed=True, keyed_s=keyed_s, id_sent=id_sent,
                    unkey="FAILED" if code == EXIT_UNKEY else "sent", **played)

    # -- unkey --
    def unkey_poll(self):
        """While keyed: True when an unkey request has come in on the unkey socket. Each call also
        answers one waiting request on the key socket (busy_poll)."""
        self.busy_poll()
        if self.unkey_srv is None:
            return False
        try:
            r, _, _ = select.select([self.unkey_srv], [], [], 0)
        except (OSError, ValueError):
            return False
        if not r:
            return False
        try:
            conn, _ = self.unkey_srv.accept()
        except OSError:
            return False
        self.unkey_conns.append(conn)
        return True

    def busy_poll(self):
        """While keyed: answer one waiting key-socket request at once, so gale-rx sees "keyed" and
        defers its tune (Alex: "Keep the guard"). status gets {"ok", "service", "keyed": true}; any
        other cmd {"ok": false, "reason": "busy: keyed"}. Reads and sends are bounded (BUSY_IO_S)."""
        if self.key_srv is None:
            return
        try:
            r, _, _ = select.select([self.key_srv], [], [], 0)
            if not r:
                return
            conn, _ = self.key_srv.accept()
        except (OSError, ValueError):
            return
        try:
            self.one(conn, busy=True)
        finally:
            conn.close()

    def answer_unkeys(self):
        for conn in self.unkey_conns:
            try:
                conn.settimeout(2.0)
                conn.sendall(json.dumps(dict(self.unkey_now(), cut=True)).encode() + b"\n")
            except OSError:
                pass
            conn.close()
        self.unkey_conns = []

    def unkey_now(self):
        """Clear both lines of the PTT port. Nothing is sent on CAT: gale-key never writes it."""
        lines_ok = False
        if self.port is not None:
            try:
                self.port.clear_all()
                st = self.port.lines()
                lines_ok = not (st["rts"] or st["dtr"])
            except OSError:
                pass
        ok = lines_ok or self.port is None
        self.log.write("unkey-command", lines_low=lines_ok if self.port else None)
        return {"ok": ok, "exit": EXIT_OK if ok else EXIT_UNKEY, "lines_low": lines_ok if self.port else None}

    # -- the outbox --
    # appliance-core docs/api.md, "Transmit: written, then sent": the core writes each burst to its
    # outbox as BURST.wav and marks the message written. The core hands it to the station
    # controller, which orders the key over this socket (docs/station-controller.md, the send
    # sequence, step 6). gale-key reads no request file and keys nothing by itself. For every key
    # it is ordered for a WAV in the outbox, it writes one result beside it, BURST.key.json, whole
    # (.BURST.key.json.tmp renamed):
    #   {"version":1,"burst":"BURST.wav","result":"keyed"|"refused","why":"...","at":"...Z"}
    # keyed only for a clean key (exit 0); a key cut short, failed or not unkeyed is refused with
    # why, so the core never marks a message sent that did not go out whole. The WAV then leaves
    # the outbox, to sent/ or refused/, so it is never keyed a second time.
    def outbox_burst(self, wav):
        """BURST.wav when wav is a burst in the core's outbox, else None."""
        d = self.hc.outbox
        if not d or not isinstance(wav, str) or not os.path.isabs(wav):
            return None
        name = os.path.basename(wav)
        if not name.endswith(".wav") or name.startswith(".") or len(name) <= 4:
            return None
        try:
            if os.path.realpath(os.path.dirname(wav)) != os.path.realpath(d):
                return None
        except OSError:
            return None
        return name

    def result_path(self, name):
        return os.path.join(self.hc.outbox, name[:-4] + ".key.json")

    def result_pending(self, wav):
        """Refused when the core has not yet read the result for this outbox burst."""
        name = self.outbox_burst(wav)
        if name and os.path.lexists(self.result_path(name)):
            raise Refused(f"{name} has a result the core has not read yet: not keyed again")

    def reconcile_outbox(self):
        """At start: a key that started on an outbox WAV (key-up with its burst) and has no result
        (no outbox-result since) was cut by the service ending mid-key. It gets a refused result, so
        the core never marks it sent and never waits for it."""
        if not self.hc.outbox:
            return
        open_ = {}
        for r in self.log.read_for_restart():
            b = r.get("burst")
            if not isinstance(b, str):
                continue
            if r.get("event") == "key-up":
                open_[b] = r
            elif r.get("event") == "outbox-result":
                open_.pop(b, None)
        for name in sorted(open_):
            if not name.endswith(".wav") or "/" in name or name.startswith("."):
                continue
            if os.path.lexists(self.result_path(name)):
                continue
            self.write_result(name, {"exit": EXIT_FAILED, "keyed": False,
                                     "reason": "gale-key restarted mid-key; may have partly transmitted"})

    def write_result(self, name, rep):
        """BURST.key.json for the core, then the WAV out of the outbox."""
        keyed = rep.get("exit") == EXIT_OK and bool(rep.get("keyed"))
        why = ""
        if not keyed:
            why = str(rep.get("reason") or "not keyed")
            if rep.get("keyed"):
                why = ("keyed, then cut short: " if rep.get("exit") == EXIT_CUT else "keyed, then: ") + why
        res = {"version": 1, "burst": name, "result": "keyed" if keyed else "refused", "why": why[:300],
               "at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")}
        d = self.hc.outbox
        final = self.result_path(name)
        tmp = os.path.join(d, "." + os.path.basename(final) + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(res) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, final)
        except OSError as e:
            self.log.write("outbox-result-failed", burst=name, error=e.strerror)
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return
        moved = None
        sub = os.path.join(d, "sent" if keyed else "refused")
        try:
            os.makedirs(sub, exist_ok=True)
            os.replace(os.path.join(d, name), os.path.join(sub, name))
            moved = os.path.basename(sub)
        except OSError:
            pass
        self.log.write("outbox-result", burst=name, result=res["result"], moved_to=moved)

    # -- requests --
    def cpu_activity(self):
        return {"ok": True, "instance": self.cpu_activity_instance,
                "counts": {"send": self.cpu_activity_keys},
                "active": ["send"] if self.keyed else []}

    # This request's key, once it has started: (exit, reason or None); None: nothing was keyed.
    key_ran = None

    def error_reply(self, e):
        """The reply for an error that no gate caught; None when the request keyed nothing. Once the key has
        started it says keyed, so that no reader says "not keyed" for a frame that may have gone out."""
        if self.key_ran is None:
            return None
        code, reason = self.key_ran
        return {"ok": False, "exit": code, "keyed": True,
                "reason": reason or f"{type(e).__name__} after the key"}

    def handle(self, req, peer_uid, peer_pid=None):
        self.key_ran = None
        if req.get("cmd") == "cpu_activity":
            return self.cpu_activity()
        cmd = req.get("cmd")
        self.refresh_grants()
        if cmd in self.ORDERS:
            self.find_controller(for_order=True)  # not found yet: the answer is true for this order
        if cmd in self.ORDERS and not self.order_allowed(cmd, req, peer_uid, peer_pid):
            where = (self.no_cgroup_why() if self.controller_cgroup is None
                     else f"the peer does not run in {self.hc.controller_unit}")
            why = (f"orders come from the station controller only: {where}; not keyed (a step on the "
                   "kiosk comes from the controller too)")
            self.log.write("order-refused", cmd=cmd, reason=why)
            return {"ok": False, "exit": EXIT_REFUSED, "reason": why, "keyed": False}
        if cmd in self.ORDERS and shutting_down():
            return {"ok": False, "exit": EXIT_REFUSED, "reason": SHUTDOWN_REASON, "keyed": False}
        if cmd == "grant":
            return self.grant(req)
        if cmd == "revoke":
            mode, svc = req.get("mode"), req.get("service")
            if mode != "all" and mode not in STANDING_MODES:
                return {"ok": False, "exit": EXIT_REFUSED, "reason": "mode is a standing mode or all"}
            if svc is not None and not isinstance(svc, str):
                return {"ok": False, "exit": EXIT_REFUSED, "reason": "service is a service name"}
            self.revoke("turned off", [(s_, m) for s_, m in self.grants
                                       if (mode == "all" or m == mode) and (svc is None or s_ == svc)])
            return {"ok": True, "exit": EXIT_OK, "grants": [{"service": s_, "mode": m} for s_, m in sorted(self.grants)]}
        if cmd == "status":
            return self.status()
        if cmd == "steps":
            return self.steps()
        if cmd == "step":
            return self.step_act(req)
        if cmd in ("prepare", "key"):
            name = self.outbox_burst(req.get("wav"))
            try:
                self.result_pending(req.get("wav"))
            except Refused as e:  # a result is already there: never overwritten
                return {"ok": False, "exit": EXIT_REFUSED, "reason": str(e), "keyed": False}
            try:
                rep = self.prepare(req, peer_uid) if cmd == "prepare" else self.key(req, peer_uid, peer_pid)
            except Exception as e:  # noqa: BLE001 - the core still gets a result, never the result "keyed"
                self.log.write("request-error", error=f"{type(e).__name__}: {e}"[:200])
                rep = self.error_reply(e) or {"ok": False, "exit": EXIT_FAILED, "reason": f"{type(e).__name__}",
                                              "keyed": False}
            if name and cmd == "key":  # a refused prepare writes none: it does not fail the message
                self.write_result(name, rep)
            return rep
        if cmd == "unkey":
            return self.unkey_now()
        return {"ok": False, "exit": EXIT_REFUSED, "reason": "unknown cmd"}

    # -- the loop --
    def _stop(self, signo, frame_):
        self.stop = True

    @staticmethod
    def listen(path):
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            srv.bind(path)
        finally:
            os.umask(old)
        srv.listen(8)
        return srv

    def serve(self):
        # Load the playback DSP before accepting a key order. Importing it
        # on the first 8 kHz frame consumes the ALE response window.
        __import__("scipy.signal")
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, self._stop)
        self.ensure_port()
        self.log.write("service-start", ptt_port="held" if self.port else "not held", services=sorted(self.tables),
                       controller_unit=self.hc.controller_unit,
                       controller_cgroup="resolved" if self.controller_cgroup is not None else "unresolved",
                       retired_host_keys=self.hc.retired)
        for name, why in self.tables_refused:  # the loader's reasons name a column, never a value
            self.log.write("service-table-refused", table=name, reason=why)
        # Reconciled before either socket exists: a socket there means the service is reconciled
        # and serving, so no caller sees it up with a mid-key restart's result still unwritten
        # (issue #16).
        self.reconcile_outbox()
        srv = self.key_srv = self.listen(self.hc.socket)
        self.unkey_srv = self.listen(self.hc.unkey_socket)
        try:
            self.log.start_key_up_writer()
            while not self.stop:
                try:
                    r, _, _ = select.select([srv, self.unkey_srv], [], [], PORT_RETRY_S)
                except InterruptedError:
                    continue
                self.ensure_port()
                self.refresh_grants()
                if self.stop:
                    break
                if self.unkey_srv in r:
                    self.unkey_poll()
                    self.answer_unkeys()
                self.find_controller()  # a controller that started after gale-key: status shows it with no order
                if srv in r:
                    conn, _ = srv.accept()
                    try:
                        self.one(conn)
                    finally:
                        conn.close()
        finally:
            for x, path in ((srv, self.hc.socket), (self.unkey_srv, self.hc.unkey_socket)):
                x.close()
                try:
                    os.unlink(path)
                except OSError:
                    pass
            if self.port is not None:
                try:
                    self.port.clear_all()
                except OSError:
                    pass
                self.port.close()
            self.log.close_writer()
            self.log.write("service-stop")
        return EXIT_OK

    def one(self, conn, busy=False):
        self.order_t0 = time.monotonic()  # a key's step times count from here, the order's connection (StepTimes)
        try:
            pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        except OSError:
            return
        if uid not in (os.getuid(), 0, root_uid()):
            conn.sendall(json.dumps({"ok": False, "exit": EXIT_REFUSED, "reason": "not this station's user"}).encode()
                         + b"\n")
            return
        conn.settimeout(BUSY_IO_S if busy else 2.0)
        buf = b""
        try:
            while b"\n" not in buf and len(buf) <= REQUEST_MAX_BYTES:
                d = conn.recv(4096)
                if not d:
                    break
                buf += d
        except (OSError, socket.timeout):
            return
        try:
            req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            rep = {"ok": False, "exit": EXIT_REFUSED, "reason": "one JSON object on one line"}
        else:
            if busy:  # a key is in progress: answer read-only status at once
                if req.get("cmd") == "cpu_activity":
                    rep = self.cpu_activity()
                elif req.get("cmd") == "status":
                    rep = {"ok": True, "exit": EXIT_OK, "service": "gale-key", "keyed": True}
                elif req.get("cmd") in self.ORDERS and shutting_down():
                    rep = {"ok": False, "exit": EXIT_REFUSED, "reason": SHUTDOWN_REASON}
                else:
                    rep = {"ok": False, "exit": EXIT_REFUSED, "reason": "busy: keyed"}
            else:
                try:
                    rep = self.handle(req, uid, pid)
                except Exception as e:  # noqa: BLE001 - one bad request never ends the service
                    self.log.write("request-error", error=f"{type(e).__name__}: {e}"[:200])
                    rep = self.error_reply(e) or {"ok": False, "exit": EXIT_FAILED, "reason": f"{type(e).__name__}"}
        try:
            conn.settimeout(BUSY_IO_S if busy else 5.0)
            conn.sendall(json.dumps(rep).encode() + b"\n")
        except OSError:
            pass


# ---- the client ---------------------------------------------------------------------------

def ask(sock_path, req, timeout):
    """Send one request to the service; its reply, or None when it does not answer."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock_path)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            d = s.recv(65536)
            if not d:
                break
            buf += d
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8")) if buf else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    finally:
        s.close()


def read_line(prompt):
    try:
        print(prompt, end="", file=sys.stderr, flush=True)
        return sys.stdin.readline().strip()
    except (OSError, ValueError):
        return ""


def done(rep):
    print(json.dumps(rep), flush=True)
    code = rep.get("exit", EXIT_OK if rep.get("ok") else EXIT_FAILED)
    if code:
        print(f"gale-key: {rep.get('reason')}", file=sys.stderr, flush=True)
    return code


NO_SERVICE = {"ok": False, "exit": EXIT_NO_SERVICE, "reason": "the gale-key service did not answer"}
RETIRED_STEP = {
    "operator": "is retired: the step is on the operator kiosk's screen (docs/gale-tx.md, \"The steps on the screen\")",
    "engineering": "is retired: the step is made in the engineering kiosk, test-menu choice e12 "
                   "(docs/gale-tx.md, \"The steps on the screen\")"}


def client_main(o):
    for flag, on, where in (("--bench", o.bench or o.dummy_load, "engineering"),
                            ("--confirm-dummy-load", o.confirm_dummy_load, "operator"),
                            ("--confirm-ptt-line", o.confirm_ptt_line, "engineering"),
                            ("--first-on-air", o.first_on_air, "operator")):
        if on:  # nothing is asked of the service, and no marker is written
            return done({"ok": False, "exit": EXIT_REFUSED, "reason": f"{flag} {RETIRED_STEP[where]}"})
    try:
        hc = HostConf(o.conf or HOST_CONF)
    except Refused:
        hc = None
    sock_path = o.socket or (hc.socket if hc else DEFAULT_SOCKET)
    if o.unkey:
        upath = o.unkey_socket or (hc.unkey_socket if hc else DEFAULT_UNKEY_SOCKET)
        rep = ask(upath, {"cmd": "unkey"}, 10)
        if rep is None:
            return unkey_fallback(hc)
        return done(rep)
    if o.grant:
        prep = ask(sock_path, {"cmd": "prepare", "kind": "standing:" + o.grant, "service": o.service}, 30)
        if prep is None or not prep.get("ok"):
            return done(prep or {"ok": False, "exit": EXIT_NO_SERVICE, "reason": "the gale-key service did not answer"})
        if read_line(f"Standing permission for {o.grant} sends in service {prep['confirm']['service']}, until the "
                     "mode is turned off or EMCON is on. Grant it? Type y: ") != "y":
            return done({"ok": False, "exit": EXIT_REFUSED, "reason": "not confirmed by the operator"})
        req, t = {"cmd": "grant", "mode": o.grant, "service": o.service, "token": prep["token"]}, 15
    elif o.revoke:
        req, t = {"cmd": "revoke", "mode": o.revoke}, 15
        if o.service:
            req["service"] = o.service
    elif o.status:
        req, t = {"cmd": "status"}, 10
    elif o.steps:
        req, t = {"cmd": "steps"}, 10
    else:
        req = {"cmd": "key", "kind": "air", "channel": o.channel, "service": o.service, "control": o.control,
               "final": bool(o.final), "id_due": bool(o.id_due)}
        if o.claim:
            req["claim"] = o.claim
        req["wav"] = os.path.abspath(o.wav)
        try:  # the controller's order names the bytes it keys: hashed once, before the prompt
            req["wav_sha256"] = sha256(req["wav"])
        except OSError as e:
            return done({"ok": False, "exit": EXIT_REFUSED, "reason": f"WAV: {e.strerror}"})
        prep = ask(sock_path, dict(req, cmd="prepare"), 30)
        if prep is None or not prep.get("ok"):
            return done(prep or dict(NO_SERVICE))
        c = prep["confirm"]
        print(f"gale-key: {c['kind']} key on {c['channel']}, service {c['service']}, {c['control']} control, "
              f"PTT {c['ptt']}" + (", with the ID if due" if c["id"] else ""), file=sys.stderr, flush=True)
        if read_line("Key it? Type y: ") != "y":
            return done({"ok": False, "exit": EXIT_REFUSED, "reason": "not confirmed by the operator; not keyed"})
        req["token"] = prep["token"]
        return done(ask(sock_path, req, None) or dict(NO_SERVICE))
    rep = ask(sock_path, req, t)
    if rep is None:
        rep = {"ok": False, "exit": EXIT_NO_SERVICE, "reason": "the gale-key service did not answer"}
    return done(rep)


def unkey_fallback(hc):
    """--unkey with no service answering. The PTT port is then closed, so HUPCL has left both its
    lines low (and the watchdog clears them if it still runs). Nothing else is sent: gale-key never
    writes CAT, and never opens the PTT port here (an open could raise both lines)."""
    return done({"ok": False, "exit": EXIT_NO_SERVICE, "service": None,
                 "reason": "the gale-key service did not answer: with it down the PTT port is closed and HUPCL "
                           "holds both lines low; nothing else is sent"})


# ---- main ---------------------------------------------------------------------------------

def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    act = ap.add_mutually_exclusive_group()
    act.add_argument("--serve", action="store_true", help="run the service (gale-key.service)")
    act.add_argument("--status", action="store_true", help="ask the service how it stands")
    act.add_argument("--steps", action="store_true", help="ask the service how each step on the screen stands")
    act.add_argument("--approver", action="store_true", help="run the root approver (gale-key-approver.service)")
    act.add_argument("--unkey", action="store_true", help="unkey now, even mid-key")
    act.add_argument("--confirm-dummy-load", action="store_true", help="retired: the step is on the operator kiosk")
    act.add_argument("--confirm-ptt-line", action="store_true", help="retired: the step is made in the engineering kiosk (e12)")
    act.add_argument("--bench", action="store_true", help="retired: the step is made in the engineering kiosk (e12)")
    act.add_argument("--dummy-load", action="store_true", help="retired: the old name for --bench")
    act.add_argument("--first-on-air", action="store_true", help="retired: the step is on the operator kiosk")
    act.add_argument("--grant", choices=STANDING_MODES, help="the operator's standing y for a mode's automatic sends "
                     "in --service")
    act.add_argument("--revoke", choices=STANDING_MODES + ("all",), help="revoke a standing grant (the mode off)")
    act.add_argument("--watchdog", action="store_true", help=argparse.SUPPRESS)
    act.add_argument("--write-key-up", help=argparse.SUPPRESS)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--wav", help="the burst: mono 16-bit PCM, 8000 Hz (gale-tx) or 48000 Hz")
    src.add_argument("--tone", type=float, metavar="HZ", help=argparse.SUPPRESS)  # the retired steps' only
    ap.add_argument("--tone-s", type=float, default=5.0, help=argparse.SUPPRESS)
    ap.add_argument("--channel", help="the channel by its label (designator)")
    ap.add_argument("--service", help="the order's service (it must have a table)")
    ap.add_argument("--claim", help="the station controller's claim on the radio")
    ap.add_argument("--id-due", action="store_true", help="the order says the station ID is due")
    ap.add_argument("--control", choices=CONTROLS, default="automatic",
                    help="automatic (default; the table's automatic-control segments) or local (an operator is at "
                         "the station)")
    ap.add_argument("--final", action="store_true", help="the last key of a communication: the ID goes out")
    ap.add_argument("--conf", help=f"the host file (default {HOST_CONF})")
    ap.add_argument("--socket", help=f"the service's socket (default: the host file's, else {DEFAULT_SOCKET})")
    ap.add_argument("--unkey-socket", help=f"the unkey socket (default: the host file's, else {DEFAULT_UNKEY_SOCKET})")
    ap.add_argument("--wd-fd", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--wd-deadline-s", type=float, help=argparse.SUPPRESS)
    ap.add_argument("--wd-ptt-fd", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--wd-ptt-fake", help=argparse.SUPPRESS)
    ap.add_argument("--tx-dir", help=argparse.SUPPRESS)
    ap.add_argument("--test-fakes", action="store_true", help=argparse.SUPPRESS)
    o = ap.parse_args(argv)
    retired = o.bench or o.dummy_load or o.first_on_air or o.confirm_dummy_load or o.confirm_ptt_line
    if not (o.grant or o.revoke or o.serve or o.status or o.steps or o.approver or o.unkey or retired
            or o.watchdog or o.write_key_up or o.wav):
        ap.error("one of --serve, --status, --steps, --wav, --unkey, --grant, --revoke, --approver")
    if o.watchdog and (o.wd_fd is None or o.wd_deadline_s is None or not o.tx_dir):
        ap.error("--watchdog needs --wd-fd, --wd-deadline-s and --tx-dir")
    if o.wav and not retired and not (o.channel and o.service):
        ap.error("a key needs --channel and --service")
    if o.grant and not o.service:
        ap.error("--grant needs --service")
    return o


def main(argv=None):
    global FAKES, SERVING
    o = parse_args(sys.argv[1:] if argv is None else argv)
    FAKES = bool(o.test_fakes)
    if o.watchdog:
        return watchdog_main(o)
    if o.write_key_up:
        return key_up_writer(o.write_key_up)
    if o.serve:
        try:
            hc = HostConf(o.conf or HOST_CONF)
        except Refused as e:
            print(f"gale-key: {e}", file=sys.stderr, flush=True)
            return EXIT_REFUSED
        if hc.cat_ptt:
            print(f"gale-key: host file {hc.path}: cat-ptt is on, and CAT PTT is retired (PTT is the hardware line "
                  "only): not started", file=sys.stderr, flush=True)
            return EXIT_REFUSED
        SERVING = True  # read by host_allowed
        return Service(hc).serve()
    if o.approver:
        try:
            hc = HostConf(o.conf or HOST_CONF)
        except Refused as e:
            print(f"gale-key: {e}", file=sys.stderr, flush=True)
            return EXIT_REFUSED
        if os.geteuid() != root_uid():
            print("gale-key: the approver runs as root (gale-key-approver.service): not started", file=sys.stderr,
                  flush=True)
            return EXIT_REFUSED
        SERVING = True
        return Approver(hc).serve()
    return client_main(o)


if __name__ == "__main__":
    raise SystemExit(main())
