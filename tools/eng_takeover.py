#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""eng-takeover: the engineering kiosk takes the station from the appliance, and gives it back.

Alex, 2026-12-04: "The engineering kiosk has control over the appliance. The terminal should not load at the
same time as the engineer kiosk", and "Full control, own gates". The approved design is design-v2, section A
(enter and leave) and the PTT and dial parts of section C.

Usage, on the station, from its checkout, as root (sudo -n):

  python3 -I tools/eng_takeover.py enter [--stdin] -- CMD [ARG...]
        Take the station over and run CMD as the session. The guard runs in the transient system unit
        greybeard-eng-guard.service (systemd-run --wait --pipe): it makes the entry, holds the PTT port,
        starts CMD as its child (the station user, with gale-ptt and the station's audio group, AUDIO_GROUPS, as
        supplementary groups), watches the heartbeat, the 60 min ceiling and the caller's connection, and gives
        the station back when CMD ends. Exit: CMD's own code when the station was given back and verified; 1 when the leave did not
        verify (the saved state is kept) or the guard ended the session; 2 refused, nothing changed;
        5 the PTT lines did not read low, so the leave is blocked and the marker stays. --stdin: the session
        reads the caller's standard input (tools/eng_pair.py, issue #133); without it, /dev/null.
        --ceiling-s N: the e17 held session only (needs --stdin; Alex, 2026-12-19): the ceiling is N seconds,
        60 min to 7 days, instead of 60 min. Every other caller keeps 60 min.
  python3 -I tools/eng_takeover.py leave
        Give the station back: stop the guard's unit when it runs (the guard then leaves), otherwise make the
        leave from the saved state. Exit 0 handed back and verified, 1 not verified (the saved state is kept),
        2 refused.
  python3 -I tools/eng_takeover.py leave --after-reboot
        After a reboot in take-over (/run is empty again, so the appliance came up): the dial only, set back
        through the station controller's claim and tune, then the saved state is removed. Exit 0, 1, 2.
  python3 -I tools/eng_takeover.py status
        One JSON line, the decode transient's state among it ("decode": active and freezer state). Exit 0: no take-over and nothing saved; 4: take-over active (the marker exists);
        5: a saved state waits (a leave that did not verify, or a reboot in take-over: leave --after-reboot).
  python3 -I tools/eng_takeover.py guard -- CMD [ARG...]
        The guard itself. Only greybeard-eng-guard.service runs it (enter starts it there).

What enter does, in order (the guard, as root):
  1. Refuses (exit 2, nothing changed) when: this host is not a station; a marker exists; a saved state
     exists (leave first); a round trip runs (gale-roundtrip, gale-roundtrip-preflight); gale-key does not
     answer while it runs, or reads keyed; the core does not answer, or EMCON is on.
  2. Waits, up to --wait-s, for ale-catchup.service to end (exit 2 when it does not). A gale-rx-decode
     transient is not waited for: it runs on untouched (The decode transient, below).
  3. Saves the state (the units that are active, the dummy-load interlock gale-key reads, the boot) in the
     station user's state dir, written as the station user (0700 dir, 0600 file). Then writes the marker
     /run/greybeard-eng/active (root, 0644: the session id and the start time only).
  4. Stops, in order, each unit that is active: the path units, the kiosk, the scanner, engine and LQA user
     units, the audio units, the core, gale-rx, gale-key's approver, and gale-key once it reads unkeyed with
     both lines low. Har: the kiosk, ale-engine, ale-lqa, live-110a, appa-tx, the core, gale-rx; draws-rtprecv
     and the Pi's units keep running.
     Gangleri, then: starts sdrplay.service again (reset-failed, start, never enabled) and confirms it reads
     active within SDRPLAY_WAIT_S. ale-scan's launcher stops it when ale-scan stops, and rsp2-record refuses
     without it. A station with no sdrplay.service starts nothing.
  5. Gangleri: opens the PTT port once (gale_key.PttPort.open: both lines cleared, TIOCEXCL, B0 and HUPCL) and
     holds it for the whole session. Nothing reopens it.
  6. Reads the dial (Gangleri: CAT, gale-rx is down; Har: rigctld on the Pi under its transmit lock) as the
     station user, with the channel it is on when it is on the channel table; saved with the state.
  7. Writes ENGINEERING MODE on tty1.
A failure in 4 to 7 makes the leave at once and exits 1.

Every unit the take-over stops carries the drop-in deploy/units/50-greybeard-eng.conf
(ConditionPathExists=!/run/greybeard-eng/active), which the station's map deploys. While the marker exists
systemd skips any start of those units: by hand, by a timer (ale-health, greybeard-health), by a .path
unit, by OnFailure= (gale-kiosk-fallback). It does not hold a unit that is running: an auto-restart
(Restart=always) of a running unit is not tested against the condition (systemd 255), so the take-over
stops each unit explicitly after the marker is written, and stops the .path units first (a .path unit that
watches while its service is held off fails with trigger-limit-hit).

What the leave does, in order:
  1. The guard clears both PTT lines on its held descriptor and reads them back; when they do not read low
     the leave is blocked (exit 5): the marker stays and nothing starts. Then it closes the port.
  2. Sets the dial back (Gangleri: CAT; Har: draws-setfreq) when it was read on a channel of the channel
     table; a dial that is not on the table is refused and logged, and nothing is sent.
  3. Clears tty1, removes the marker.
  4. Starts only the units that were active at entry: the system units in one transaction (systemd orders
     them by their After= lines: gale-rx before gale-key, gale-key before the approver), then the user
     units, then the path units, and the kiosk last. sdrplay.service is left running: ale-scan's start takes it
     over (its launcher starts it by name, a no-op when it runs, and stops it when ale-scan ends). Only when
     ale-scan was not active at entry and sdrplay.service was not running then is it stopped again.
  5. Verifies, waiting up to --verify-s: each of those units active; gale-key (Gangleri) ok, unkeyed, both
     lines low, its dummy-load interlock as it read at entry; the core answers its status; sdrplay.service
     down when it was stopped again in 4 (any state otherwise). A mismatch exits 1
     and keeps the saved state; leave again to retry. All good: the saved state is removed.

The guard ends the session, and then leaves, when: the session exits; no heartbeat came for 30 s; the 60 min
ceiling passed; the caller's connection (the guard's standard output) closed; or the unit is stopped. It
first clears the PTT lines on its held descriptor, then ends every other process in its unit (the session,
and the recorder it started), then closes the port. A session that exits 5 (PTT off not confirmed,
tools/eng_gates.py) blocks the leave as in step 1. If the guard itself dies, systemd ends its unit's
processes, the port's last close lowers both lines (HUPCL), and the unit's ExecStopPost makes the leave.

The decode transient (gale-rx-decode.service, the station user's): gale-rx starts it with systemd-run --user,
outside its own cgroup, and it runs `gale_rx.py --private DIR decode FILE` (tools/gale_rx.py poll_decoder,
unit_argv). It reads the closed recording and its sidecar, takes decode.lock and writes decoding.json in the
private dir, makes its 8 kHz copy in the work dir, runs the modem binaries (m110a_rx, ale-rx, m110d_rx, appc_rx)
on that file, and writes the results and payload files beside the recording and its event lines through
rx_events (the store, or its fallback). It opens no socket, serial port, CAT, PTT line, sound card or RTP
stream, and asks neither the core nor gale-rx (tools/gale_rx.py decode, _decode, _start_passes, _decode_all).
So the take-over neither waits for it nor stops it. gale-rx is stopped, so no new decode starts; at the leave
gale-rx adopts one still running (adopt_decoder) and skips a file whose results it wrote meanwhile. One
coupling: gale-rx freezes the unit during the scanner's WWV block and its stop does not thaw it, so a decode
frozen at entry stays frozen until gale-rx starts again (adopt_decoder thaws it). status reports its freezer
state.

The session's API (for tools/eng_gates.py, tools/rsp2_record and the e-choices). The guard gives the session
these, in its environment; session() below reads them:
  GREYBEARD_ENG_SESSION   the session id: the marker names it (marker_session())
  GREYBEARD_ENG_STATION   gangleri or har
  GREYBEARD_ENG_HB_FD     the heartbeat: write any byte at least every HEARTBEAT_EVERY_S (10 s). The guard
                          ends the session when none came for HEARTBEAT_STALE_S (30 s). Beat from the code
                          that does the work, not from a thread of its own, so a hung session goes stale.
  GREYBEARD_ENG_PTT_FD    Gangleri only: the PTT port's descriptor, open, held by the guard. Use it with
                          gale_key.PttPort.from_fd(fd) (and give that port to gale_key.start_watchdog);
                          never open the port by its path, and never close this descriptor.
  GREYBEARD_ENG_DEADLINE  the ceiling, Unix seconds: plan no key past it
  GREYBEARD_ENG_STATE_DIR the station user's take-over state dir (0700)
Every process the session starts stays in the guard's unit, and the guard ends them all when the session
ends. The session runs as the station user, with gale-ptt and Gangleri's scu17-audio (the CODEC's group: gale-key's
aplay and e1's own sender reach the card, gale-rx and gale-key being stopped) as supplementary groups, in the
station user's checkout. Root never creates a file in a results, store or private directory: the state is written by the
station user, and the marker is in /run/greybeard-eng.

Not proven live: two behaviours of systemd-run on systemd 255 are covered only by the fake in the tests
(the live check was not run): that --wait --pipe passes the guard's exit code through, and that a transient
unit takes ExecStopPost=. Neither is relied on for safety. The guard's own loop clears the PTT lines and
makes the leave on every way the session ends; ExecStopPost is a second try for a guard that died. And enter
believes the code systemd-run returns only when the station reads handed back afterwards (after_guard): a
marker or a saved state left behind makes it 1 (5 when the leave is blocked).

Proven live on saga (systemd 255.4, scratch user units, removed after): the drop-in holds an explicit start,
a .path trigger and an OnFailure= unit; it does not hold an auto-restart of a running Restart=always unit,
which is why each unit is stopped explicitly after the marker; a .path unit left watching fails with
trigger-limit-hit, which is why the path units stop first and the leave runs reset-failed.

Tests: tests/test_eng_takeover.py, with a fake systemd, fake ports and a fake dial (no station, no root).
"""
import argparse
import datetime
import json
import os
import pwd
import grp
import secrets
import select
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
SELF = os.path.realpath(__file__)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

RUN_DIR = "/run/greybeard-eng"
MARKER = os.path.join(RUN_DIR, "active")
DROPIN = "50-greybeard-eng.conf"
STATE_REL = ".local/state/greybeard-eng"  # under the station user's home
STATE_NAME = "takeover.json"
INSTALL_STATE_REL = ".local/state/marscom-install"  # under the station user's home: scripts/install.sh's STATE
GUARD_UNIT = "greybeard-eng-guard.service"
PTT_GROUP = "gale-ptt"
TTY = "/dev/tty1"
TTY_TEXT = "ENGINEERING MODE"
HEARTBEAT_EVERY_S = 10.0
HEARTBEAT_STALE_S = 30.0
CEILING_S = 3600.0
# Alex's ruling, 2026-12-19 (question dialog, "Lift it for e17"): the 60 min ceiling is lifted for the e17 held
# session only, so one take-over per station can run the whole soak. Only `enter --stdin --ceiling-s N` (the
# held session of tools/eng_pair.py) may ask for more; N is CEILING_S at least and CEILING_MAX_S at most. Every
# other caller and choice keeps CEILING_S. The heartbeat, its staleness and the caller-connection watch are
# unchanged.
CEILING_MAX_S = 7 * 86400.0
WAIT_S = 600.0  # ale-catchup at entry
VERIFY_S = 120.0  # the leave's verify
UNKEY_WAIT_S = 10.0  # gale-key reads unkeyed with both lines low within this, or the entry fails
END_GRACE_S = 5.0  # SIGTERM, then this, then SIGKILL, for the session's processes
CORE_API = ("127.0.0.1", 4100)
GALE_KEY_CONF = "/etc/greybeard-ale/gale-key.conf"
GALE_KEY_SOCKET = "/run/gale-key/key.sock"
BOOT_ID = "/proc/sys/kernel/random/boot_id"
DECODE_UNIT = "gale-rx-decode.service"  # never waited for or stopped: see "The decode transient" above
WAIT_UNITS = ("ale-catchup.service",)  # enter waits for these to end
ROUNDTRIP_UNITS = ("gale-roundtrip.service", "gale-roundtrip-preflight.service")
BUSY = ("active", "activating", "deactivating", "reloading")
DOWN = ("inactive", "failed")
EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_PTT = 0, 1, 2, 5
EXIT_ACTIVE, EXIT_SAVED = 4, 5  # status
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"

KIOSK = ("gale-kiosk.service", "gale-kiosk-state.service", "gale-kiosk-fallback.service")

# Each station's units in the order enter stops them (scope, unit). A unit a host does not have is skipped: Har's
# ale-scan exists once Har has its own SDR (a receive-only ale-scan row in its radio table, the scanner unit
# installed), and only then is it stopped and sdrplay.service started for the session (sdrplay_state).
PLAN = {
    "gangleri": (
        ("system", "gale-roundtrip-start.path"), ("user", "ale-world.path"),
        *(("system", u) for u in KIOSK),
        ("user", "ale-scan.service"), ("user", "ale-engine.service"), ("user", "ale-lqa.service"),
        ("system", "gale-live-110a-ft897d.service"), ("system", "gale-live-110d-ft897d.service"), ("system", "gale-appa-tx-ft897d.service"),
        ("system", "gale-rtp-send-ft897d.service"),
        ("system", "appliance-core.service"), ("system", "gale-rx.service"),
        ("system", "gale-key-approver.service"), ("system", "gale-key.service"),
    ),
    "har": (
        *(("system", u) for u in KIOSK),
        ("user", "ale-scan.service"), ("user", "ale-engine.service"), ("user", "ale-lqa.service"),
        ("system", "gale-live-110a.service"), ("system", "gale-live-110d.service"), ("system", "gale-appa-tx.service"),
        ("system", "appliance-core.service"), ("system", "gale-rx.service"),
    ),
}
# Every unit that carries the drop-in (deploy/stations/<station>.map copies it): the stopped ones, the round
# trip's, and those a timer or a failure starts (ale-catchup, ale-health, greybeard-health).
DROPINS = {
    "gangleri": {
        "system": ("gale-kiosk.service", "gale-kiosk-state.service", "gale-kiosk-fallback.service",
                   "appliance-core.service", "gale-rx.service", "gale-key.service", "gale-key-approver.service",
                   "gale-live-110a-ft897d.service", "gale-live-110d-ft897d.service", "gale-appa-tx-ft897d.service", "gale-rtp-send-ft897d.service",
                   "gale-roundtrip.service", "gale-roundtrip-preflight.service", "gale-roundtrip-start.path"),
        "user": ("ale-scan.service", "ale-engine.service", "ale-lqa.service", "ale-catchup.service",
                 "ale-health.service", "greybeard-health.service"),
    },
    "har": {
        "system": ("gale-kiosk.service", "gale-kiosk-state.service", "gale-kiosk-fallback.service",
                   "appliance-core.service", "gale-rx.service", "gale-live-110a.service", "gale-live-110d.service", "gale-appa-tx.service"),
        "user": ("ale-scan.service", "ale-engine.service", "ale-lqa.service", "ale-health.service",
                 "greybeard-health.service"),
    },
}
PTT_STATIONS = ("gangleri",)  # the stations whose PTT line this host holds (Har's is the Pi's)
# The group of the sound card the session's own audio reaches on this host (gale-key's aplay, the e1 sender): the
# CODEC is root:scu17-audio 0660 and nobody is in the group (scripts/install_rx_root_gangleri.sh); gale-rx's and
# gale-key's units take it by SupplementaryGroups=, and the take-over has stopped both.
# Har's cards are root:audio 0660 with ACLs (ls -l /dev/snd on Har), so its take-over joins the audio group.
# A station set up by scripts/install.sh has no scu17-audio group (its cards are root:audio), so on such a station,
# and only there, the audio group stands in where the station's own is not there.
AUDIO_GROUPS = {"gangleri": "scu17-audio", "har": "audio"}
# The SDRplay API service (the RSP2's or the RSPdx's). ale-scan's launcher starts it and stops it (scripts/ale_scan_gangleri.sh, stop_sdrplay
# and the start after the RSP2 lock); it is a system unit, never enabled, started by name. Stopping ale-scan stops
# it, and rsp2-record refuses without it (src/rsp2_record.cpp), so enter starts it again for the session.
SCANNER_UNIT = "ale-scan.service"
SDRPLAY_UNIT = "sdrplay.service"
SDRPLAY_WAIT_S = 10.0


class Refused(Exception):
    """Refused before anything changed: exit 2."""


class Failed(Exception):
    """A step failed after something changed."""


def utc(t=None):
    return datetime.datetime.fromtimestamp(time.time() if t is None else t, datetime.timezone.utc) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")


def say(*parts):
    try:
        print("eng-takeover:", *parts, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


# ---- the session's side --------------------------------------------------------------------------

class Session:
    """What the guard gave the session (its environment). The one session interface: tools/eng_gates.py uses
    id, state_dir, marker_ok(), heartbeat() and ptt_port()."""

    marker_path = MARKER

    def __init__(self, env):
        self.id = env["GREYBEARD_ENG_SESSION"]
        self.station = env.get("GREYBEARD_ENG_STATION")
        self.hb_fd = int(env["GREYBEARD_ENG_HB_FD"])
        p = env.get("GREYBEARD_ENG_PTT_FD")
        self.ptt_fd = int(p) if p not in (None, "") else None
        self.deadline = float(env["GREYBEARD_ENG_DEADLINE"])
        self.state_dir = env.get("GREYBEARD_ENG_STATE_DIR")

    def beat(self):
        """One heartbeat. False when the guard is gone (the pipe is closed)."""
        try:
            os.write(self.hb_fd, b".")
            return True
        except OSError:
            return False

    heartbeat = beat

    def marker_ok(self):
        """True while the take-over marker names this session (False when it cannot be read)."""
        try:
            return marker_session(self.marker_path) == self.id
        except (OSError, UnicodeError):
            return False

    def left_s(self, now=None):
        return self.deadline - (time.time() if now is None else now)

    def ptt_port(self):
        """gale_key.PttPort on the guard's held descriptor; None on a station whose PTT this host does not hold."""
        if self.ptt_fd is None:
            return None
        import gale_key
        return gale_key.PttPort.from_fd(self.ptt_fd)


def session(env=None):
    """The Session the guard started this process in, or None outside a take-over."""
    env = os.environ if env is None else env
    if not env.get("GREYBEARD_ENG_SESSION") or not env.get("GREYBEARD_ENG_HB_FD"):
        return None
    try:
        return Session(env)
    except (KeyError, ValueError):
        return None


def read_marker(path=MARKER):
    """{"session", "started"} from the marker, or None when there is none."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(4096)
    except FileNotFoundError:
        return None
    out = {}
    for ln in text.splitlines():
        k, sep, v = ln.partition("=")
        if sep and k.strip() in ("session", "started"):
            out[k.strip()] = v.strip()
    return out


def marker_session(path=MARKER):
    """The session id the marker names, or None."""
    m = read_marker(path)
    return (m or {}).get("session")


# ---- the host: systemd, sockets, files, the dial, the PTT port ----------------------------------

class Host:
    """Everything the take-over reaches outside itself. Tests give a fake with the same methods."""

    def __init__(self, station, user, marker=MARKER, tty=TTY):
        self.station = station
        self.user = user
        self.pw = pwd.getpwnam(user)
        self.marker = marker
        self.tty = tty
        self.state_dir = os.path.join(self.pw.pw_dir, STATE_REL)
        self.port = None
        self.session_stdin = False  # guard --stdin: the session reads the caller's standard input

    # systemd
    def _systemctl(self, scope, args, timeout=180):
        cmd = [SYSTEMCTL]
        if scope == "user":
            cmd += ["--user", f"--machine={self.user}@.host"]
        try:
            p = subprocess.run(cmd + list(args), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 255, "", str(e)
        return p.returncode, p.stdout, p.stderr.strip()

    def show(self, scope, unit):
        """{"LoadState", "ActiveState", "FreezerState"}; {} when systemd cannot be asked."""
        rc, out, _ = self._systemctl(scope, ["show", "-p", "LoadState", "-p", "ActiveState", "-p", "FreezerState",
                                             unit], timeout=20)
        if rc != 0:
            return {}
        return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)

    def stop(self, scope, unit):
        rc, _, err = self._systemctl(scope, ["stop", unit])
        return rc, err

    def start(self, scope, units):
        rc, _, err = self._systemctl(scope, ["start", *units])
        return rc, err

    def reset_failed(self, scope, units):
        self._systemctl(scope, ["reset-failed", *units], timeout=20)

    # sockets
    def _ask(self, connect, req, timeout):
        try:
            s = socket.socket(socket.AF_UNIX if isinstance(connect, str) else socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            try:
                s.connect(connect)
                s.sendall(json.dumps(req).encode() + b"\n")
                buf = b""
                while b"\n" not in buf and len(buf) < 1 << 20:
                    d = s.recv(65536)
                    if not d:
                        break
                    buf += d
            finally:
                s.close()
            rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            return rep if isinstance(rep, dict) else None
        except (OSError, ValueError, UnicodeDecodeError):
            return None

    def gale_key_status(self):
        return self._ask(GALE_KEY_SOCKET, {"cmd": "status"}, 10)

    def core_status(self):
        rep = self._ask(CORE_API, {"cmd": "status"}, 5)
        return rep if rep and rep.get("ok") is True else None

    # the station user's files, written by the station user
    def as_user(self, argv, stdin_text=None, timeout=120):
        """argv as the station user, in the checkout, with the user's own environment; (rc, stdout, stderr)."""
        env = {"HOME": self.pw.pw_dir, "USER": self.user, "LOGNAME": self.user, "LANG": "C.UTF-8",
               "PATH": "/usr/local/bin:/usr/bin:/bin", "XDG_RUNTIME_DIR": f"/run/user/{self.pw.pw_uid}"}
        kw = {}
        if os.geteuid() == 0:
            kw = {"user": self.pw.pw_uid, "group": self.pw.pw_gid,
                  "extra_groups": os.getgrouplist(self.user, self.pw.pw_gid)}
        try:
            p = subprocess.run(argv, input=stdin_text, capture_output=True, text=True, timeout=timeout, env=env,
                               cwd=self.pw.pw_dir, **kw)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 255, "", str(e)
        return p.returncode, p.stdout, p.stderr

    def state_read(self):
        try:
            with open(os.path.join(self.state_dir, STATE_NAME), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise Failed(f"the saved state cannot be read: {e}")

    def state_write(self, obj):
        rc, _, err = self.as_user([sys.executable, "-I", SELF, "_state", "write"], json.dumps(obj))
        if rc != 0:
            raise Failed(f"the saved state was not written: {err.strip()[:200]}")

    def state_remove(self):
        rc, _, err = self.as_user([sys.executable, "-I", SELF, "_state", "remove"])
        if rc != 0:
            raise Failed(f"the saved state was not removed: {err.strip()[:200]}")

    def boot_id(self):
        with open(BOOT_ID, encoding="ascii") as f:
            return f.read().strip()

    # the marker
    def marker_exists(self):
        return os.path.lexists(self.marker)

    def marker_write(self, sid, started):
        d = os.path.dirname(self.marker)
        os.makedirs(d, mode=0o755, exist_ok=True)
        tmp = self.marker + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"session={sid}\nstarted={started}\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.rename(tmp, self.marker)

    def marker_remove(self):
        try:
            os.unlink(self.marker)
        except FileNotFoundError:
            pass

    # tty1
    def tty_write(self, text):
        try:
            fd = os.open(self.tty, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            say(f"{self.tty}: {e.strerror}; no text written")
            return
        try:
            os.write(fd, b"\033c" + (f"\n\n    {text}\n".encode() if text else b""))
        except OSError as e:
            say(f"{self.tty}: {e.strerror}")
        finally:
            os.close(fd)

    # the PTT port (Gangleri)
    def ptt_open(self):
        import gale_key
        try:
            path = gale_key.HostConf(GALE_KEY_CONF).ptt_port
        except gale_key.Refused as e:
            raise Failed(f"gale-key's host file: {e}")
        try:
            self.port = gale_key.PttPort.open(path)
        except gale_key.Failed as e:
            raise Failed(str(e))
        return self.port

    # the dial, as the station user
    def dial_read(self):
        rc, out, err = self.as_user([sys.executable, "-I", SELF, "_dial", "read"])
        if rc != 0:
            raise Failed((err.strip().splitlines() or [f"exit {rc}"])[-1][:200])
        return json.loads(out)

    def dial_set(self, dial, via_controller):
        rc, out, err = self.as_user([sys.executable, "-I", SELF, "_dial",
                                     "set-via-controller" if via_controller else "set"], json.dumps(dial))
        if rc == EXIT_REFUSED:
            return "refused", (err.strip().splitlines() or ["refused"])[-1][:200]
        if rc != 0:
            return "failed", (err.strip().splitlines() or [f"exit {rc}"])[-1][:200]
        return "set", out.strip()[:200]

    # the session's unit and processes
    def guard_unit_state(self):
        return self.show("system", GUARD_UNIT).get("ActiveState", "unknown")

    def stop_guard_unit(self):
        return self.stop("system", GUARD_UNIT)

    def unit_procs(self):
        """The pids in this process's own cgroup (the guard's unit), this one left out."""
        try:
            with open("/proc/self/cgroup", encoding="ascii") as f:
                cg = [ln.split(":", 2)[2].strip() for ln in f if ln.startswith("0::")][0]
            with open(os.path.join("/sys/fs/cgroup", cg.lstrip("/"), "cgroup.procs"), encoding="ascii") as f:
                return [int(x) for x in f.read().split() if int(x) != os.getpid()]
        except (OSError, IndexError, ValueError):
            return []

    def spawn(self, cmd, env, pass_fds):
        kw = {}
        if os.geteuid() == 0:
            groups = os.getgrouplist(self.user, self.pw.pw_gid)
            try:
                groups.append(grp.getgrnam(PTT_GROUP).gr_gid)
            except KeyError:
                if self.station in PTT_STATIONS:
                    raise Failed(f"no group {PTT_GROUP} on this host")
            audio = AUDIO_GROUPS.get(self.station)
            if audio:
                installed = any(os.path.exists(os.path.join(self.pw.pw_dir, INSTALL_STATE_REL, f))
                                for f in ("installed.record", "owns-core"))
                for name in dict.fromkeys((audio, "audio") if installed else (audio,)):
                    try:
                        groups.append(grp.getgrnam(name).gr_gid)
                        break
                    except KeyError:
                        continue
                else:
                    raise Failed(f"no group {audio} on this host")
            kw = {"user": self.pw.pw_uid, "group": self.pw.pw_gid, "extra_groups": sorted(set(groups))}
        cwd = os.path.join(self.pw.pw_dir, "greybeard-ale")
        stdin = None if self.session_stdin else subprocess.DEVNULL
        return subprocess.Popen(cmd, env=env, pass_fds=pass_fds, start_new_session=True, stdin=stdin,
                                cwd=cwd if os.path.isdir(cwd) else self.pw.pw_dir, **kw)

    def now(self):
        return time.time()

    def sleep(self, s):
        time.sleep(s)


# ---- the take-over --------------------------------------------------------------------------------

class TakeOver:
    def __init__(self, host, wait_s=WAIT_S, verify_s=VERIFY_S, poll_s=1.0):
        self.h = host
        self.wait_s, self.verify_s, self.poll_s = wait_s, verify_s, poll_s
        self.ceiling_s = None  # the e17 held session's ceiling (guard --ceiling-s); None: CEILING_S

    # -- reads
    def plan(self):
        return PLAN[self.h.station]

    def keyed_or_high(self, st):
        """Why gale-key's status does not read unkeyed with both lines low, or None."""
        if not isinstance(st, dict) or st.get("ok") is not True:
            return "gale-key does not answer its status"
        if st.get("keyed") is not False:
            return "gale-key reads keyed"
        lines = st.get("lines")
        if isinstance(lines, dict) and (lines.get("rts") or lines.get("dtr")):
            return "a PTT line reads high at gale-key"
        return None

    def refusals(self):
        """Why enter must not start, or None. Read only."""
        h = self.h
        if h.marker_exists():
            m = read_marker(h.marker) or {}
            return f"the marker {h.marker} exists (session {m.get('session', '?')}): a take-over is active"
        if h.state_read() is not None:
            return ("a saved take-over state exists in the station user's state dir: run leave (or leave "
                    "--after-reboot after a reboot) first")
        for u in ROUNDTRIP_UNITS:
            s = h.show("system", u)
            if not s:
                return f"systemd cannot be asked about {u}"
            if s.get("ActiveState") in BUSY:
                return f"a round trip runs: {u} is {s['ActiveState']}"
        if self.h.station in PTT_STATIONS:
            gk = h.show("system", "gale-key.service")
            if not gk:
                return "systemd cannot be asked about gale-key.service"
            if gk.get("ActiveState") in BUSY:
                st = h.gale_key_status()
                if not isinstance(st, dict) or st.get("ok") is not True:
                    return "gale-key runs and does not answer its status: whether it is keyed is not known"
                if st.get("keyed") is not False:
                    return "gale-key reads keyed"
        core = h.core_status()
        if core is None:
            return "the core does not answer its status: EMCON cannot be checked"
        if core.get("emcon") is not False:
            return "EMCON is on"
        return None

    def wait_idle(self):
        """Wait for ale-catchup to end; Refused when it does not within wait_s. The decode transient is not
        waited for (decode_state)."""
        end = self.h.now() + self.wait_s
        while True:
            busy = [u for u in WAIT_UNITS if self.h.show("user", u).get("ActiveState") in BUSY]
            if not busy:
                return
            if self.h.now() >= end:
                raise Refused(f"{', '.join(busy)} still running after {self.wait_s:g} s")
            say(f"waiting for {', '.join(busy)} to end")
            self.h.sleep(self.poll_s * 5)

    # -- enter
    def enter(self, sid=None):
        """The entry; returns the saved state. Refused (nothing changed) or Failed (the leave was made)."""
        h = self.h
        why = self.refusals()
        if why:
            raise Refused(why)
        self.wait_idle()
        dec = self.decode_state()
        if dec["active"] in BUSY:
            say(f"{DECODE_UNIT} runs ({dec['active']}, {dec['freezer']}): it depends on nothing the take-over stops, "
                "and runs on untouched")
        why = self.refusals()  # again, right before the first change
        if why:
            raise Refused(why)
        gk = h.gale_key_status() if h.station in PTT_STATIONS else None
        active = []
        for scope, unit in self.plan():
            s = h.show(scope, unit)
            if not s:
                raise Refused(f"systemd cannot be asked about {scope} unit {unit}")
            if s.get("LoadState") == "loaded" and s.get("ActiveState") in BUSY:
                active.append({"scope": scope, "unit": unit})
        sdrplay = self.sdrplay_state()
        sid = sid or secrets.token_hex(8)
        started = utc(h.now())
        interlock = None
        if isinstance(gk, dict) and isinstance(gk.get("interlock"), dict):
            interlock = (gk["interlock"].get("dummy_load") or {}).get("ok")
        state = {"version": 1, "session": sid, "started": started, "boot_id": h.boot_id(), "station": h.station,
                 "phase": "entering", "units": active, "dummy_load_ok": interlock, "dial": None,
                 "sdrplay_at_entry": sdrplay}
        h.state_write(state)
        h.marker_write(sid, started)
        say(f"session {sid}: marker written; stopping {len(active)} unit(s)")
        try:
            for u in active:
                if u["unit"] == "gale-key.service":
                    self.await_unkeyed()
                rc, err = h.stop(u["scope"], u["unit"])
                after = h.show(u["scope"], u["unit"]).get("ActiveState")
                if rc != 0 or after not in DOWN:
                    raise Failed(f"{u['scope']} unit {u['unit']} did not stop (exit {rc}, {after}): {err[:120]}")
                say(f"stopped {u['scope']} unit {u['unit']}")
            if sdrplay is not None:
                self.start_sdrplay()
            if h.station in PTT_STATIONS:
                h.ptt_open()
                say("PTT port held: both lines low, TIOCEXCL, B0 and HUPCL")
            try:
                state["dial"] = h.dial_read()
                d = state["dial"]
                say("dial read" + (f" on channel {d['label']} ({d['service']})" if d.get("label")
                                   else ": not on the channel table, so it will not be set back"))
            except Failed as e:
                say(f"the dial was not read ({e}): it will not be set back")
            state["phase"] = "active"
            h.state_write(state)
            h.tty_write(TTY_TEXT)
        except (Failed, OSError) as e:
            say(f"entry failed: {e}; leaving")
            self.leave_from(state)
            raise Failed(f"entry failed: {e}")
        return state

    def await_unkeyed(self):
        end = self.h.now() + UNKEY_WAIT_S
        while True:
            why = self.keyed_or_high(self.h.gale_key_status())
            if why is None:
                return
            if self.h.now() >= end:
                raise Failed(f"{why} after {UNKEY_WAIT_S:g} s: gale-key not stopped")
            self.h.sleep(self.poll_s)

    def decode_state(self):
        """The station user's decode transient: {"active", "freezer"} as systemd reads them ("unknown" when it
        cannot be asked). Read only: the take-over never stops it."""
        s = self.h.show("user", DECODE_UNIT)
        return {"active": s.get("ActiveState") or "unknown", "freezer": s.get("FreezerState") or "unknown"}

    # -- the RSP2's API service
    def sdrplay_state(self):
        """sdrplay.service's ActiveState at entry, on a station whose plan stops ale-scan and that has the service;
        None otherwise (no RSP2 here: nothing is started). Read only."""
        if not any(u == SCANNER_UNIT for _, u in self.plan()):
            return None
        s = self.h.show("system", SDRPLAY_UNIT)
        if not s:
            raise Refused(f"systemd cannot be asked about {SDRPLAY_UNIT}")
        if s.get("LoadState") != "loaded":
            return None
        return s.get("ActiveState") or "unknown"

    def start_sdrplay(self):
        """After ale-scan is stopped (its launcher stops sdrplay.service on its way out): start it again, as the
        launcher does (reset-failed, start by name, never enable), and confirm it reads active. Failed otherwise."""
        h = self.h
        h.reset_failed("system", [SDRPLAY_UNIT])
        rc, err = h.start("system", [SDRPLAY_UNIT])
        end = h.now() + SDRPLAY_WAIT_S
        while True:
            st = h.show("system", SDRPLAY_UNIT).get("ActiveState")
            if rc == 0 and st == "active":
                say(f"started system unit {SDRPLAY_UNIT} for the session's RSP2 captures")
                return
            if rc != 0 or h.now() >= end:
                raise Failed(f"system unit {SDRPLAY_UNIT} did not start (exit {rc}, {st}): {err[:120]}")
            h.sleep(self.poll_s)

    def sdrplay_after_leave(self, state):
        """What sdrplay.service must read once the units are started again: "down" when the take-over started it and
        nothing given back runs it (ale-scan was not active at entry, and it was not running then); None when any
        state is right (ale-scan's start manages it)."""
        was = state.get("sdrplay_at_entry")
        if was is None or was in BUSY:
            return None
        if any(u["unit"] == SCANNER_UNIT for u in state.get("units") or []):
            return None
        return "down"

    # -- leave
    def ptt_release(self):
        """Clear both lines on the held port and read them back, then close it. True when they read low
        (or this host holds no port)."""
        port = self.h.port
        if port is None:
            return True
        ok = False
        for _ in range(3):
            try:
                port.clear_all()
                st = port.lines()
                ok = not (st["rts"] or st["dtr"])
            except OSError as e:
                say(f"PTT port: {e}")
            if ok:
                break
            self.h.sleep(0.02)
        port.close()
        self.h.port = None
        return ok

    def leave_from(self, state):
        """The leave from a saved state (the marker and the units); EXIT_OK or EXIT_FAIL."""
        h = self.h
        if not self.ptt_release():
            say("the PTT lines do not read low on the held port: the leave is blocked; the marker stays")
            state["phase"] = "leave-blocked"
            self.try_write(state)
            return EXIT_PTT
        dial = state.get("dial")
        if dial:
            self.set_dial(dial, via_controller=False)
        h.tty_write("")
        h.marker_remove()
        say("marker removed")
        units = state.get("units") or []
        groups = ([u for u in units if u["scope"] == "system" and not u["unit"].endswith(".path")
                   and u["unit"] not in KIOSK],
                  [u for u in units if u["scope"] == "user" and not u["unit"].endswith(".path")],
                  [u for u in units if u["unit"].endswith(".path")],
                  [u for u in units if u["unit"] in KIOSK])
        problems = []
        for g in groups:
            for scope in ("system", "user"):
                names = [u["unit"] for u in reversed(g) if u["scope"] == scope]
                if not names:
                    continue
                h.reset_failed(scope, names)
                rc, err = h.start(scope, names)
                say(f"started {scope} unit(s) {' '.join(names)}: exit {rc}")
                if rc != 0:
                    problems.append(f"systemctl start {' '.join(names)}: exit {rc} {err[:120]}")
        if self.sdrplay_after_leave(state) == "down":
            rc, err = h.stop("system", SDRPLAY_UNIT)
            if h.show("system", SDRPLAY_UNIT).get("ActiveState") == "failed":
                h.reset_failed("system", [SDRPLAY_UNIT])
            say(f"stopped system unit {SDRPLAY_UNIT}: it was not running at entry: exit {rc}")
        problems += self.verify(state)
        if problems:
            for p in problems:
                say(f"MISMATCH {p}")
            state["phase"] = "leave-failed"
            state["problems"] = problems
            self.try_write(state)
            return EXIT_FAIL
        try:
            h.state_remove()
        except Failed as e:
            say(str(e))
            return EXIT_FAIL
        say("station handed back and verified")
        return EXIT_OK

    def try_write(self, state):
        try:
            self.h.state_write(state)
        except Failed as e:
            say(str(e))

    def set_dial(self, dial, via_controller):
        if not dial.get("label"):
            say("dial set back: refused, the dial read at entry is not on the channel table; nothing was sent")
            return "refused"
        how, why = self.h.dial_set(dial, via_controller)
        if how == "set":
            say(f"dial set back to channel {dial['label']} ({dial['service']})")
        else:
            say(f"dial set back: {how}: {why}")
        return how

    def verify(self, state):
        """The leave's checks, waited for up to verify_s; the list of what does not match."""
        h = self.h
        end = h.now() + self.verify_s
        while True:
            problems = []
            for u in state.get("units") or []:
                if u["unit"] == "gale-kiosk-fallback.service":
                    continue  # OnFailure='s oneshot: it runs and ends
                s = h.show(u["scope"], u["unit"]).get("ActiveState")
                if s != "active":
                    problems.append(f"{u['scope']} unit {u['unit']} is {s}, it was active")
            if state.get("station") in PTT_STATIONS and any(u["unit"] == "gale-key.service"
                                                            for u in state.get("units") or []):
                st = h.gale_key_status()
                why = self.keyed_or_high(st)
                if why:
                    problems.append(why)
                elif not isinstance(st.get("lines"), dict):
                    problems.append("gale-key does not hold the PTT port")
                else:
                    il = ((st.get("interlock") or {}).get("dummy_load") or {}).get("ok")
                    if il != state.get("dummy_load_ok"):
                        problems.append(f"gale-key's dummy-load interlock reads {il}, it read "
                                        f"{state.get('dummy_load_ok')} at entry")
            if any(u["unit"] == "appliance-core.service" for u in state.get("units") or []) \
                    and h.core_status() is None:
                problems.append("the core does not answer its status")
            if self.sdrplay_after_leave(state) == "down":
                s = h.show("system", SDRPLAY_UNIT).get("ActiveState")
                if s not in DOWN:
                    problems.append(f"system unit {SDRPLAY_UNIT} is {s}, it was {state['sdrplay_at_entry']} at entry")
            if not problems or h.now() >= end:
                return problems
            h.sleep(self.poll_s)

    def leave(self):
        """The CLI's leave."""
        h = self.h
        if h.guard_unit_state() in BUSY:
            say(f"stopping {GUARD_UNIT}: its guard makes the leave")
            h.stop_guard_unit()
        state = h.state_read()
        if state is None:
            if h.marker_exists():
                h.marker_remove()
                say("a marker with no saved state: the marker is removed, and no unit was started")
                return EXIT_FAIL
            say("no take-over: nothing to leave")
            return EXIT_OK
        if state.get("boot_id") != h.boot_id() and not h.marker_exists():
            raise Refused("the saved state is from an earlier boot: run leave --after-reboot")
        return self.leave_from(state)

    def after_reboot(self):
        h = self.h
        if h.marker_exists():
            raise Refused("the marker exists: a take-over is active in this boot; run leave")
        state = h.state_read()
        if state is None:
            say("no saved state: nothing to set back")
            return EXIT_OK
        if state.get("boot_id") == h.boot_id():
            raise Refused("the saved state is from this boot: run leave")
        if state.get("dial"):
            how = self.set_dial(state["dial"], via_controller=True)
            if how == "failed":
                return EXIT_FAIL
        h.state_remove()
        say("the saved state from an earlier boot is removed")
        return EXIT_OK

    def after_guard(self, rc):
        """enter's own read once systemd-run returns: the exit code it passed through is believed only when the
        station reads handed back (no marker, no saved state). Whatever systemd-run returned, a marker or a
        saved state left behind makes the exit 1 (5 when the leave is blocked)."""
        h = self.h
        try:
            state = h.state_read()
        except Failed as e:
            say(str(e))
            return EXIT_FAIL
        if state is None and not h.marker_exists():
            return rc
        if state is not None and state.get("phase") == "leave-blocked":
            say("the leave is blocked (the PTT lines did not read low): the marker stays; leave once they read low")
            return EXIT_PTT
        if rc == EXIT_REFUSED and state is None:
            return rc
        say(f"after the guard (systemd-run exit {rc}): the station is not handed back "
            f"({'marker present' if h.marker_exists() else 'no marker'}, "
            f"{'saved state ' + str(state.get('phase')) if state else 'no saved state'}): run leave")
        return EXIT_FAIL

    def stop_post(self):
        """The guard unit's ExecStopPost: the leave when the guard did not make it."""
        h = self.h
        state = h.state_read()
        if not h.marker_exists() or state is None:
            return EXIT_OK
        if state.get("phase") == "leave-blocked":
            say("the leave is blocked (the PTT lines did not read low): nothing is started")
            return EXIT_PTT
        say("the guard ended without its leave: leaving")
        return self.leave_from(state)

    def status(self):
        h = self.h
        out = {"station": h.station, "marker": read_marker(h.marker) if h.marker_exists() else None,
               "guard": h.guard_unit_state(), "saved": None, "decode": self.decode_state()}
        try:
            state = h.state_read()
        except Failed as e:
            out["saved"] = {"error": str(e)}
            state = None
        if state is not None:
            out["saved"] = {"session": state.get("session"), "phase": state.get("phase"),
                            "boot": "this" if state.get("boot_id") == h.boot_id() else "earlier"}
        print(json.dumps(out), flush=True)
        if out["marker"] is not None:
            return EXIT_ACTIVE
        return EXIT_SAVED if out["saved"] is not None else EXIT_OK

    # -- the guard
    def guard(self, cmd, stop_flag, out_fd=1, sid=None):
        """Enter, run cmd as the session, end it, leave. Returns the exit code."""
        h = self.h
        try:
            state = self.enter(sid)
        except Refused as e:
            say(f"refused: {e}; nothing was changed")
            return EXIT_REFUSED
        except Failed as e:
            say(str(e))
            return EXIT_FAIL
        start = h.now()
        ceiling = self.ceiling_s or CEILING_S
        hb_r, hb_w = os.pipe()
        os.set_blocking(hb_r, False)
        env = {"HOME": h.pw.pw_dir, "USER": h.user, "LOGNAME": h.user, "LANG": "C.UTF-8",
               "PATH": "/usr/local/bin:/usr/bin:/bin", "XDG_RUNTIME_DIR": f"/run/user/{h.pw.pw_uid}",
               "GREYBEARD_ENG_SESSION": state["session"], "GREYBEARD_ENG_STATION": h.station,
               "GREYBEARD_ENG_HB_FD": str(hb_w), "GREYBEARD_ENG_DEADLINE": f"{start + ceiling:.0f}",
               "GREYBEARD_ENG_STATE_DIR": h.state_dir}
        fds = [hb_w]
        if h.port is not None and getattr(h.port, "fd", None) is not None:
            env["GREYBEARD_ENG_PTT_FD"] = str(h.port.fd)
            fds.append(h.port.fd)
        try:
            child = h.spawn(cmd, env, tuple(fds))
        except (OSError, Failed) as e:
            os.close(hb_w)
            os.close(hb_r)
            say(f"the session did not start: {e}; leaving")
            self.leave_from(state)
            return EXIT_FAIL
        os.close(hb_w)
        say(f"session {state['session']} started (pid {child.pid}); ceiling {utc(start + ceiling)}")
        why, rc = self.watch(child, hb_r, stop_flag, out_fd, start, ceiling)
        os.close(hb_r)
        say(f"session ends: {why}")
        self.end_session(child)
        if rc == EXIT_PTT:
            say("the session exited 5 (PTT off not confirmed): the leave is blocked")
            self.ptt_release()
            state["phase"] = "leave-blocked"
            self.try_write(state)
            return EXIT_PTT
        left = self.leave_from(state)
        if left != EXIT_OK:
            return left
        return rc if rc is not None else EXIT_FAIL

    def watch(self, child, hb_r, stop_flag, out_fd, start, ceiling=None):
        """Until the session must end: (why, the session's exit code or None)."""
        h = self.h
        last = h.now()
        poller = select.poll()
        poller.register(hb_r, select.POLLIN)
        watch_out = out_fd is not None and _is_stream(out_fd)
        if watch_out:
            poller.register(out_fd, 0)  # POLLHUP and POLLERR come whatever is asked
        hb_open = True
        while True:
            if stop_flag():
                return "the guard was told to stop", None
            rc = child.poll()
            if rc is not None:
                return f"the session exited {rc}", rc
            now = h.now()
            if now - last > HEARTBEAT_STALE_S:
                return f"no heartbeat for {HEARTBEAT_STALE_S:g} s", None
            if now - start >= (ceiling or CEILING_S):
                return f"the ceiling ({(ceiling or CEILING_S) / 60:g} min) passed", None
            for fd, ev in poller.poll(int(self.poll_s * 1000)):
                if fd == hb_r and hb_open:
                    try:
                        data = os.read(hb_r, 4096)
                    except BlockingIOError:
                        continue
                    if data:
                        last = h.now()
                    else:
                        hb_open = False
                        poller.unregister(hb_r)
                elif fd == out_fd and ev & (select.POLLHUP | select.POLLERR):
                    return "the caller's connection closed", None

    def end_session(self, child):
        """Lines low first, then every other process in the unit: TERM, the grace, KILL."""
        port = self.h.port
        if port is not None:
            try:
                port.clear_all()
            except OSError as e:
                say(f"PTT port: {e}")
        pids = set(self.h.unit_procs())
        if child.poll() is None:
            pids.add(child.pid)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            end = time.monotonic() + END_GRACE_S
            while time.monotonic() < end:
                child.poll()
                pids = {p for p in pids if _alive(p)}
                if not pids:
                    break
                time.sleep(0.05)
            if not pids:
                break
        try:
            child.wait(timeout=END_GRACE_S)
        except subprocess.TimeoutExpired:
            pass


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child is gone for this purpose
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def _is_stream(fd):
    import stat
    try:
        m = os.fstat(fd).st_mode
    except OSError:
        return False
    return stat.S_ISFIFO(m) or stat.S_ISSOCK(m) or stat.S_ISCHR(m) and os.isatty(fd)


# ---- the station user's helpers (_state, _dial) ---------------------------------------------------

def state_main(op):
    """_state write (JSON on stdin) or remove, as the station user: ~/.local/state/greybeard-eng, 0700; the file 0600."""
    d = os.path.join(os.path.expanduser("~"), STATE_REL)
    path = os.path.join(d, STATE_NAME)
    if op == "remove":
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return 0
    obj = json.loads(sys.stdin.read())
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, path)
    return 0


def _rx():
    """gale-rx's settings and radio table, as gale-rx reads them for this user."""
    import gale_rx
    conf = gale_rx.load_conf(gale_rx.private_dir())
    radios = gale_rx.load_radio_table(conf["radio-table"], gale_rx.table_owner_uid())
    name = gale_rx.cat_radio_of(radios)
    if name is None:
        raise SystemExit("the radio table names no radio the station controller drives")
    return gale_rx, conf, radios[name]


def _channel_of(gale_rx, conf, hz):
    """(label, service) of the channel table's USB row at this dial, or (None, None)."""
    import channels
    tables = channels.load_all(conf.get("channels-dir") or None, owner_uid=gale_rx.table_owner_uid())
    for svc in sorted(tables):
        r = channels.find(tables, svc, dial_hz=hz)
        if r is not None and r.get("mode") == "USB":
            return r["label"], svc, r["dial_hz"]
    return None, None, None


def dial_main(op):
    """_dial read | set | set-via-controller, as the station user. read prints {"hz", "mode", "label", "service"};
    set and set-via-controller take that on stdin. Exit 2: refused (nothing was sent); 1: failed."""
    gale_rx, conf, row = _rx()
    unit = row["driver"] == gale_rx.UNIT_DRIVER
    if op == "read":
        if unit:
            import radio_head
            got = radio_head.DrawsUnit(conf["draws-upstream-env"], setfreq=conf["draws-setfreq"]).identify()
            hz, mode = got["hz"], got["mode"]
        else:
            port = conf["cat-port"] or gale_rx.find_cat_port(gale_rx.check_serial(conf["scu17-serial"]))
            drv = gale_rx.open_cat_port(conf, port, conf["scu17-serial"], row["spec"])
            try:
                hz, mode = drv.read()
            finally:
                drv.close()
        label, svc, _ = _channel_of(gale_rx, conf, hz)
        print(json.dumps({"hz": hz, "mode": mode, "label": label, "service": svc}))
        return 0
    want = json.loads(sys.stdin.read())
    label, svc, dial_hz = _channel_of(gale_rx, conf, want["hz"])
    if label is None or label != want.get("label"):
        print("the dial is not on the channel table: nothing was sent", file=sys.stderr)
        return EXIT_REFUSED
    if op == "set-via-controller":
        sock = conf.get("control-socket")
        ask = gale_rx.ask_socket
        _, c, why = ask(sock, {"cmd": "claim", "service": svc, "channel": label, "kind": "operator",
                               "owner": "eng-takeover"}, 30)
        if not isinstance(c, dict) or not c.get("ok") or not c.get("granted"):
            print(f"the station controller gave no claim: {(c or {}).get('reason') or why}", file=sys.stderr)
            return EXIT_FAIL
        try:
            _, t, why = ask(sock, {"cmd": "tune", "claim": c["claim"], "service": svc, "channel": label}, 60)
        finally:
            ask(sock, {"cmd": "release", "claim": c["claim"]}, 30)
        if not isinstance(t, dict) or not t.get("ok"):
            print(f"the station controller did not tune: {(t or {}).get('reason') or why}", file=sys.stderr)
            return EXIT_FAIL
        print(f"tuned {label}")
        return 0
    import radio_mode
    if unit:
        import radio_head
        try:
            got = radio_head.DrawsUnit(conf["draws-upstream-env"], setfreq=conf["draws-setfreq"]) \
                .tune(dial_hz, radio_mode.DIG)
        except radio_head.Refused as e:
            print(str(e), file=sys.stderr)
            return EXIT_REFUSED
    else:
        port = conf["cat-port"] or gale_rx.find_cat_port(gale_rx.check_serial(conf["scu17-serial"]))
        drv = gale_rx.open_cat_port(conf, port, conf["scu17-serial"], row["spec"])
        try:
            got = drv.tune(dial_hz, radio_mode.DIG)
        finally:
            drv.close()
    if got[0] != dial_hz:
        print("the dial read back differs", file=sys.stderr)
        return EXIT_FAIL
    print(f"set {label}")
    return 0


# ---- main -----------------------------------------------------------------------------------------

def this_station():
    name = socket.gethostname().split(".", 1)[0].strip().lower()
    return name if name in PLAN else None


def station_user():
    """The checkout's owner: the station user."""
    return pwd.getpwuid(os.stat(REPO).st_uid).pw_name


def systemd_run_argv(cmd, wait_s, verify_s, stdin=False, ceiling_s=None):
    """The transient system unit the guard runs in. stdin: the session reads the caller's standard input."""
    py = [sys.executable, "-I", SELF]
    post = " ".join([*py, "leave", "--stop-post", "--verify-s", f"{verify_s:g}"])
    return [SYSTEMD_RUN, f"--unit={GUARD_UNIT}", "--description=greybeard-ale engineering take-over",
            "--service-type=exec", "--wait", "--pipe", "--collect", "--quiet",
            "-p", "KillMode=control-group", "-p", "TimeoutStopSec=600", "-p", f"ExecStopPost=-{post}",
            "--", *py, "guard", "--wait-s", f"{wait_s:g}", "--verify-s", f"{verify_s:g}",
            *(["--stdin"] if stdin else []), *(["--ceiling-s", f"{ceiling_s:g}"] if ceiling_s else []), "--", *cmd]


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="eng_takeover.py", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="op", required=True)
    for name in ("enter", "guard"):
        p = sub.add_parser(name)
        p.add_argument("--wait-s", type=float, default=WAIT_S)
        p.add_argument("--verify-s", type=float, default=VERIFY_S)
        p.add_argument("--stdin", action="store_true",
                       help="the session reads the caller's standard input (tools/eng_pair.py); default /dev/null")
        p.add_argument("--ceiling-s", type=float, default=None,
                       help="e17's held session only (needs --stdin): a ceiling past the 60 min default")
        p.add_argument("cmd", nargs=argparse.REMAINDER)
    p = sub.add_parser("leave")
    p.add_argument("--after-reboot", action="store_true")
    p.add_argument("--stop-post", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--verify-s", type=float, default=VERIFY_S)
    sub.add_parser("status")
    p = sub.add_parser("_state")
    p.add_argument("what", choices=("write", "remove"))
    p = sub.add_parser("_dial")
    p.add_argument("what", choices=("read", "set", "set-via-controller"))
    o = ap.parse_args(argv)
    if o.op in ("enter", "guard"):
        if o.cmd[:1] == ["--"]:
            o.cmd = o.cmd[1:]
        if not o.cmd:
            ap.error(f"{o.op} needs the session: -- CMD [ARG...]")
    return o


def main(argv=None):
    o = parse_args(sys.argv[1:] if argv is None else argv)
    if o.op == "_state":
        return state_main(o.what)
    if o.op == "_dial":
        try:
            return dial_main(o.what)
        except Exception as e:  # noqa: BLE001 - one line to the caller, exit 1
            print(f"{type(e).__name__}: {e}", file=sys.stderr)
            return EXIT_FAIL
    if o.op in ("enter", "guard") and o.ceiling_s is not None:
        if not o.stdin or not CEILING_S <= o.ceiling_s <= CEILING_MAX_S:
            say(f"refused: --ceiling-s is for the held --stdin session only, {CEILING_S:g} to {CEILING_MAX_S:g} s")
            return EXIT_REFUSED
    station = this_station()
    if station is None:
        say("refused: this host is not a station (gangleri or har)")
        return EXIT_REFUSED
    if os.geteuid() != 0 and o.op != "status":
        say("refused: run as root (sudo -n)")
        return EXIT_REFUSED
    t = TakeOver(Host(station, station_user()), wait_s=getattr(o, "wait_s", WAIT_S),
                 verify_s=getattr(o, "verify_s", VERIFY_S))
    try:
        if o.op == "status":
            return t.status()
        if o.op == "leave":
            if o.stop_post:
                return t.stop_post()
            return t.after_reboot() if o.after_reboot else t.leave()
        if o.op == "enter":
            why = t.refusals()
            if why is None and t.h.guard_unit_state() in BUSY:
                why = f"{GUARD_UNIT} runs"
            if why:
                say(f"refused: {why}; nothing was changed")
                return EXIT_REFUSED
            rc = subprocess.run(systemd_run_argv(o.cmd, o.wait_s, o.verify_s, o.stdin, o.ceiling_s)).returncode
            return t.after_guard(rc)
        if o.op == "guard":
            if os.environ.get("INVOCATION_ID") is None:
                say(f"refused: the guard runs only in {GUARD_UNIT} (enter starts it)")
                return EXIT_REFUSED
            flag = {"stop": False}

            def on_signal(sig, frame):
                flag["stop"] = True
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(s, on_signal)
            signal.signal(signal.SIGPIPE, signal.SIG_IGN)
            t.h.session_stdin = o.stdin
            t.ceiling_s = o.ceiling_s
            return t.guard(o.cmd, lambda: flag["stop"])
    except Refused as e:
        say(f"refused: {e}")
        return EXIT_REFUSED
    except Failed as e:
        say(str(e))
        return EXIT_FAIL
    return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
