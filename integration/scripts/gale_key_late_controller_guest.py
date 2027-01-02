#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The guest half of test_gale_key_late_controller_qemu.py (station #148). It runs inside the throwaway VM,
as the station user on the serial console, and is started by the host half only.

  python3 -I gale_key_late_controller_guest.py --share /mnt/share

It reads SHARE/run.json and SHARE/tree.tar (git archive of the checkout: tools, plans, scripts), writes
one JSON line for each check and note to SHARE/result.jsonl, and exits 0 when every check passed, 1 when
one failed, 3 when it could not run (a condition the test needs is not met; never a pass).

What it installs, from the shipped tree:
  - gale-key, with scripts/install_gale_key.sh (its units, host file, state directory). The SCU-17
    serial and the audio card are made up: no device matches, so gale-key holds no PTT port.
  - the controller's files, the way scripts/install.sh's build_tree places them: tools, plans and
    scripts copied over the installed tree (~/.local/share/marscom-install/station). Files the
    installed tree has and this repo does not (the link's and the modem's) stay. --controller installed
    in run.json skips this and keeps the image's controller.
  The core (appliance-core, another repository) is the image's. The versions found are recorded.

The order from the controller goes the one way a station's goes: the core's line API (step_prepare of
ptt_line_clear) -> the core -> gale-rx, which relays it as gale-key's prepare of kind
step:ptt_line_clear (tools/gale_rx.py:6659, relay at :4362) -> gale-key, which takes "prepare" only
from the controller's unit (Service.ORDERS, tools/gale_key.py:2237; handle, :3439-3440; from_controller,
:2293-2300), before the kind is read at all (prepare, :2809). So a step's prepare meets the very check an
air prepare meets. It keys nothing and writes no marker; its act (the typed CLEAR) is never sent.

Evidence of a refusal comes from public interfaces only: gale-key's reply to the order, its status on the
operator socket, systemd (systemctl show), and the journal of gale-key.service (sudo journalctl -u). The
private key log file is not read.

The station hosts are probed by address, from the host half's file HOSTS_FILE (read once, then deleted); the
addresses are never written to a record or printed, and each connect must fail with errno ENETUNREACH (the VM has
no network device: `ip -o link` shows lo only). Any other outcome is CANNOT RUN, or a failed check when it connects.

The radio end is absent, not simulated: the VM has no radio and no sound device, and gale-rx runs as
the install left it (no_radio). That is enough for this order: the prepare of the clear step touches
neither the radio nor CAT (gale-key's step_gates, the PTT_CLEAR_STEP branch, and gale-rx's
req_step_prepare for a step that keys nothing), and the one question of #148 is whether gale-key takes
the order from the controller's control group.

The controller-cgroup mode (run.json "sender": "controller-cgroup", the host half's --sender controller-cgroup)
replaces only the order after the controller starts, and puts CGROUP_PREFIX before every check name. Steps 1 to 3
are the same. Then the real installed gale-rx.service is started with systemctl (radio = none, as a fresh station
has it) and waited for until it is active with a ControlGroup. A sender process the test starts is moved, as root,
into that running control group by writing its pid to /sys/fs/cgroup<ControlGroup>/cgroup.procs, and
/proc/<pid>/cgroup is checked to show exactly that group. The sender sends gale-key the order gale-rx builds
(tools/gale_rx.py:6659, sent as ask_socket does at :2393) over gale-key's real socket. It never sends the act. The
reply must be ok with a confirm phrase. gale-key's journal must show controller-found after gale-rx started and
before the reply. gale-key's and gale-rx.service's MainPID, InvocationID and NRestarts must be unchanged. The senders
of step 5 are then still refused. In red, the order from the process in gale-rx.service's group is still refused, and
the result line is CGROUP_RED_LINE.
It meets the auditor's conditions with the core-route-simradio mode's helpers: gale_key_identity (C1: cmdline, environ
names, sha256), start_controller_late (C2: systemctl cat and the ControlGroup before and after the start), late_status
(C3: 5 s, no order, then the status: resolved, no no_cgroup_why() entry, controller-found before any order; red still
unresolved with the old entry), restart_gale_key (C4: after CGROUP_RED_LINE, the old gale-key restarted and the same
order from the same sender must be accepted), and still_refused(after_found=True) (C6: only once gale-key found the
controller, each other sender refused with exactly peer_refusal()). The red case 1a59661 (run.json "red_case") keeps the
green expectations and writes CGROUP_RED_LINE_1A when the user unit named gale-rx.service was taken for the controller. The sender is the test, not gale-rx's code. So this mode does not prove that
gale-rx's own code sends the order, nor the core -> gale-rx route (that needs a radio, or gale-rx's --test-fakes,
which is not used).

The core-route-simradio mode (run.json "sender": "core-route-simradio", the host half's --sender core-route-simradio)
runs the core -> gale-rx -> gale-key route with the real installed gale-rx.service, the real core, the real gale-key
and the real systemd. It is the T1 stand's pattern (tests/rt_stand.py: gale-rx with --test-fakes and a --private
directory of its own, :704-705; its gale-rx.conf keys, :663-689; its gale-rx env, :692-694), applied to the installed
unit with ONE drop-in, DROP_IN_FILE in /etc/systemd/system/gale-rx.service.d/:
  [Service]
  ExecStart=
  ExecStart=/usr/bin/python3 -I <installed tree>/tools/gale_rx.py --test-fakes --private FIXTURE run
  Environment=GALE_RX_ASOUND=... GALE_RX_AMIXER, FAKE_AMIXER_STATE, GALE_RX_ARECORD, GALE_RX_WORK,
              FAKE_ARECORD_STATE, FAKE_ARECORD_LOG (FIXTURE_ENV, each under FIXTURE)
ExecStart is reset because --test-fakes is an option before the subcommand (tools/gale_rx.py:11271-11273). The
installed gale_rx.py runs directly, with no rx_guard.py. User, Group and every other unit setting stay, and the check
of the drop-in compares them. FIXTURE's gale-rx.conf is the installed one (~/.local/share/greybeard-ale/private/
rx-sched/gale-rx.conf, scripts/install.sh:86-87) with its "radio = none" line left out (gale-rx reads radio from that
file only, not from the unit's environment: tools/gale_rx.py:375-381, :828-835; with radio = none it refuses every
step, :4403, and opens no SIS, :6791-6792), and any installed line of a FIXTURE_KEYS key replaced by the stand's value.
The installed file is not changed. The sockets stay the installed ones: no gale-key-socket and no control-socket from
the stand.
THE WIDER FIXTURE (auditor, fourth answer; wider than the fixture accepted before): FIXTURE's gale-rx.conf also carries
services-dir and radio-table, as tests/rt_stand.py:663 sets them (WIDER_KEYS). services-dir is FIXTURE/test-services/
plans/services, in an UNCHANGED copy of the repo's tests/fixtures/test-services; radio-table is FIXTURE/etc/radios.json,
an unchanged copy of examples/plans/radios.json with the data files of plans/radios beside it in FIXTURE/etc/radios
(the table and files tests/rt_stand.py:563 and :611-613 use). All are shipped in the tree; the host half lists the
sha256 of every file in run.json "wider_fixture" and the log, and the guest checks its copies against that list and
logs the two added conf lines. Only gale-rx gets them: gale-key and the core stay as installed. Red and green use the
same fixture.
The simulated radio is the stand's FT-897D simulator (tests/test_gale_rx.py FakeFT897, started as
tests/rt_stand.py:637 does), as its own process (gale_key_late_controller_simradio.py). It is the far side only, writes
no result and decides no check. gale-key gets nothing of this: no --test-fakes, no GALE_KEY_* name, and its
/proc cmdline and environ names are logged and checked. Red and green use the same drop-in, fixture and simulator:
only gale_key.py differs (its sha256 is in both records).
Its sequence, after steps 1 to 3: gale-key's identity; gale-rx.service started late (systemctl cat and its ControlGroup
logged before and after); 5 s with no order, then gale-key's status must show the controller found by itself (red: still
unresolved, with the old reason); then the core's step_prepare of SIMRADIO_STEP (dummy_load_clear; auditor, fifth
answer) must be TAKEN: ok, a prepare id or gale-key's token, and the confirm shape of that step. gale-key's whole answer,
as the core relays it, and its journal lines from the order on are logged (answer_note). Refused for words not the
controller's, the result line is REFUSED_FOR + those words, the other checks still run, and the run ends CANNOT RUN,
never PASS, except (the auditor's verdict, item 1) the reply exactly NOTHING_TO_CLEAR with the status resolved just
before and no ORDER-REFUSED for it: that is TAKEN_CHECK, a pass. The sentence ALSO exists in tools/gale_rx.py:2031; the
red run shows the reply came from gale-key, because there the same order reached gale-key's journal. Any other outcome is
CANNOT RUN with the exact words. In red the order is refused with the old file's exact
sentence (d90913f^:tools/gale_key.py:2264-2265 and :3380-3383, old_refusal), the result SIMRADIO_RED_LINE is written, gale-key.service is restarted, and the same order must then be accepted, or answered exactly NOTHING_TO_CLEAR as in
green (RED_RESTART_TAKEN_CHECK). Then the other senders, with gale-key
having found the controller, are refused with "the peer does not run in gale-rx.service", and nothing is keyed. The order
is never confirmed: the dummy-load marker, as gale-key's steps and status give it, is logged before the first order and
at the end, and SIMRADIO_MARKER_CHECK requires it unchanged. The install record's pins, the source commits and the
sha256 of the core, gale-rx and gale-key are in the note INSTALLED_NOTE; the image's own copies, before the install
replaces them, are in PRE_INSTALL_NOTE (not a mismatch). The run header carries CLOSING_LIMITS. Its limits: a VM, a simulated radio, gale-rx's identity checks partly off under --test-fakes
(tools/gale_rx.py:11117), no reboot of the whole machine.
"""
import errno
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import time

GALE_KEY_UNIT = "gale-key.service"
CONTROLLER_UNIT = "gale-rx.service"
CORE_UNIT = "appliance-core.service"    # a user unit of the station user (scripts/install.sh)
KEY_SOCK = "/run/gale-key/key.sock"
RX_SOCK = "/run/gale-rx/control.sock"
CORE_API = ("127.0.0.1", 4100)          # the core's line API (tools/fresh_station.py INSTALLED_API_PORT)
HOSTS_FILE = "hosts.addr"               # NAME -> address, written by the host half for this run only (deleted after reading)
# gale-key's public log: each event is a line on its stderr, so in the journal of gale-key.service
# (tools/gale_key.py KeyLog.write_record, :1235): "gale-key: <utc> <EVENT> <json>". The private key log file is not read.
JOURNAL_LINE = re.compile(r"^gale-key: \S+ ([A-Z0-9_-]+) (\{.*\})$")
RED_LINE = "RED: controller started, order still refused"
# The second mode (run.json "sender"): the host half's --sender. Its checks all carry CGROUP_PREFIX.
SENDER_CORE, SENDER_CGROUP = "core-route", "controller-cgroup"
CGROUP_PREFIX = "controller-cgroup mode: "
CGROUP_RED_LINE = ("RED (controller-cgroup mode): gale-rx.service started, the order from a process in its control group "
                   "still refused")
CGROUP_FS = "/sys/fs/cgroup"
# The red cases (run.json "red_case", set by the host half from --red-ref): "d90913f" for d90913f^ (before the late-start
# repair) and "1a59661" for 1a59661^ (the late-start repair, but a user unit named gale-rx.service is asked for when the
# system unit has no control group: 1a59661^:tools/gale_key.py:382-397, the loop over (), ("--user",)). 1a59661 is
# defined for the controller-cgroup mode only, and its run keeps the green expectations, so every check it fails is
# recorded by name.
RED_CASES = ("d90913f", "1a59661")
USER_UNIT_CHECK = "controller stopped: an order from a user unit named gale-rx.service is refused, gale-key stays unresolved"
CGROUP_RED_LINE_1A = "RED (1a59661): a user unit named gale-rx.service replaced the system controller"
# The third mode (run.json "sender": "core-route-simradio"): the core -> gale-rx -> gale-key route, with the one
# gale-rx drop-in of the T1 stand's pattern (see the docstring). Its checks all carry SIMRADIO_PREFIX.
SENDER_SIMRADIO = "core-route-simradio"
SIMRADIO_PREFIX = "core-route-simradio mode: "
SIMRADIO_RED_LINE = ("RED (core-route-simradio mode): gale-rx.service started, gale-key's status stays unresolved and "
                     "the core's order is refused with the old words")
DROP_IN_DIR = "/etc/systemd/system/gale-rx.service.d"
DROP_IN_FILE = DROP_IN_DIR + "/90-lateproof-simradio.conf"
RX_CONF_INSTALLED = os.path.expanduser("~/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf")  # install.sh:86-87
FIXTURE = os.path.expanduser("~/lateproof-148-rxfix")  # gale-rx's --private in this mode (rt_stand's p("priv"))
SIM = "gale_key_late_controller_simradio.py"
LATE_STATUS_WAIT_S = 5.0  # auditor condition 3: after the late start, this long, then the status with no order
# The old file's refusal (d90913f^:tools/gale_key.py:2264-2265, no_cgroup_why): both pieces must be in the reason.
OLD_WORDS = ("when gale-key started", "then restart gale-key")


def no_cgroup_whys(unit):
    """The exact words of no_cgroup_why() for `unit`, by the file that gives them: HEAD's two (tools/gale_key.py:2302-2307,
    with NO_ANSWER of :271) and d90913f^'s one (:2263-2265). The status's why_not carries that return value unchanged
    (HEAD :2489, d90913f^ :2447), so an entry about the controller equals one of these."""
    return {
        "head": f"{unit} has no control group that systemd names, so no order from the station controller is taken: "
                "start the station controller. gale-key then finds it without a restart",
        "head-no-answer": f"systemd did not answer about {unit}, so no order from the station controller is taken: "
                          "gale-key asks again",
        "d90913f^": f"{unit} has no control group that systemd named when gale-key started, so no order from the "
                    "station controller is taken: start the controller, then restart gale-key",
    }


def old_refusal(unit):
    """The old file's whole refusal of an order with no control group (d90913f^:tools/gale_key.py:3380-3383)."""
    return (f"orders come from the station controller only: {no_cgroup_whys(unit)['d90913f^']}; not keyed (a step on "
            "the kiosk comes from the controller too)")


PEER_WORDS = "the peer does not run in " + "gale-rx.service"  # tools/gale_key.py:3442 (auditor condition 6)
# Names that are gale-rx's fake environment, or gale-key's own fake hooks: none may be in gale-key's environ.
FAKE_ENV_PREFIXES = ("GALE_KEY_", "GALE_RX_", "FAKE_")
INSTALLED_KEY = "/usr/local/lib/greybeard-ale/gale_key.py"
INSTALL_BASE = os.path.expanduser("~/.local/share/marscom-install")     # scripts/install.sh BASE
INSTALL_RECORD = os.path.expanduser("~/.local/state/marscom-install/installed.record")
TREE = os.path.join(INSTALL_BASE, "station")                           # scripts/install.sh TREE
STEP = "ptt_line_clear"                 # keys nothing: gale-key's PTT_CLEAR_STEP
ORDER = {"cmd": "prepare", "kind": "step:" + STEP}
# The core-route-simradio mode's order after the late start (auditor, fifth answer): the core's step_prepare of
# dummy_load_clear. The image's core is older than this tree's gale-rx, and its step list has no ptt_line_clear (its
# refusal in sr-green-2: "step is dummy_load, dummy_load_clear, bench, ptt_line, first_on_air or ale_answer").
# dummy_load_clear is in both that list and this tree's (tools/gale_rx.py:2002); gale-rx relays it as gale-key's
# prepare of kind step:dummy_load_clear, as it relays every step that keys nothing (tools/gale_rx.py:6646-6661), and
# gale-key takes that kind (STEP_PREPARE_KINDS, tools/gale_key.py:253) only after the controller check in handle().
# It keys nothing; its act (the typed CLEAR) is never sent, so the dummy-load marker is never touched.
SIMRADIO_STEP = "dummy_load_clear"
# The auditor's verdict (sixth answer), item 1: on this image the core's dummy_load_clear is answered with this sentence
# when gale-key takes the order (NOTHING_TO_CLEAR, tools/gale_key.py:257). The same sentence is ALSO in
# tools/gale_rx.py:2031 (UNIT_NOTHING_TO_CLEAR). The red run shows the reply came from gale-key: there the same order
# reached gale-key's journal (ORDER-REFUSED with the old controller sentence), and after the restart it is this sentence.
NOTHING_TO_CLEAR = "the dummy load is not confirmed: there is nothing to clear"
TAKEN_CHECK = ("controller started: gale-key takes the core's order: the reply is exactly '" + NOTHING_TO_CLEAR
               + "', gale-key's status resolved just before the order, no ORDER-REFUSED for it in gale-key's journal")
RED_RESTART_TAKEN_CHECK = ("red: after systemctl restart gale-key.service, gale-key takes the same order from the core: "
                           "the reply is exactly '" + NOTHING_TO_CLEAR + "', gale-key's status resolved just before the "
                           "order, no ORDER-REFUSED for it in gale-key's journal")
# The limits the closing text carries (auditor, sixth answer), written in the log header of the core-route-simradio mode.
CLOSING_LIMITS = ("the core is the image's: real, but older than the set's (sha256 4cac5cef..., no commit known); the radio "
                  "is simulated and nothing was keyed; the order is a step that keys nothing, and a transmitting order "
                  "meets the same controller check first (read in code, tools/gale_key.py:3438-3445, not run); no late "
                  "start on a real station was run; the reply sentence '" + NOTHING_TO_CLEAR + "' also exists in "
                  "tools/gale_rx.py:2031, and the red run shows the reply came from gale-key, because there the same "
                  "order reached gale-key's journal")
PRE_INSTALL_NOTE = "the image's copies before install (replaced by the install; not what this run uses)"
INSTALLED_NOTE = "installed versions (after the install)"  # the host half's IDENTITY_NOTE
REFUSED_FOR = "refused for: "
SIMRADIO_MARKER_CHECK = ("the dummy-load marker is unchanged: gale-key's steps dummy_load (ok, why, written, attested) and "
                         "status interlock.dummy_load at the end are as before the first order (the order never confirmed)")           # the named result of a green order refused for words not the controller's
PROBE_PORTS = (22, 80, 443)
PROBE_TIMEOUT_S = 3.0
CONTROLLER_UP_S = 120.0                 # gale-rx up and the core's control group known (its retry is 10 s)
RED_AGAIN_S = 6.0                       # more than twice gale-key's CGROUP_RETRY_S
# gale-key's log events that would mean a key, a held PTT port, a grant, a step made or a marker written
KEY_EVENTS = ("key-down", "ptt-port-held", "grant", "step", "interlock-written", "ptt-confirmed", "on-air-enabled",
              "watchdog-unkey")
EXIT_PASS, EXIT_FAIL, EXIT_CANNOT = 0, 1, 3


class CannotRun(Exception):
    pass


class Checks:
    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8")
        self.failed = 0
        self.cannots = []
        self.hosts = []
        self.secrets = []  # strings that never go into a record (the station hosts' addresses)
        self.prefix = ""   # put before every check name: CGROUP_PREFIX in the controller-cgroup mode

    def note(self, name, **facts):
        self._write({"note": name, **facts})

    def check(self, name, ok, **facts):
        name = self.prefix + name  # "" in the core-route mode: its names are as they were
        self._write({"check": name, "pass": bool(ok), **facts})
        if not ok:
            self.failed += 1
        return bool(ok)

    def result(self, name, **facts):
        """A named outcome of the run, a record of its own: the verdict never rests on a note."""
        self._write({"result": name, **facts})

    def cannot(self, reason):
        """This check cannot run: recorded now, the run goes on, and it ends CANNOT RUN (never a pass)."""
        self.cannots.append(reason)
        self.note("cannot run", reason=reason)

    def _write(self, rec):
        line = json.dumps(rec, sort_keys=True, default=str)
        for secret in self.secrets:
            line = line.replace(secret, "<address>")
        self.f.write(line + "\n")
        self.f.flush()
        print(line, flush=True)


def run(cmd, timeout=120, check=True, env=None):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, text=True, env=env)
    if check and r.returncode != 0:
        raise CannotRun(f"{' '.join(cmd)}: exit {r.returncode}: {r.stdout[-800:]}")
    return r


def sudo(*cmd, timeout=120, check=True):
    return run(["sudo", "-n", *cmd], timeout=timeout, check=check)


def ask_unix(path, req, timeout=10.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            d = s.recv(1 << 20)
            if not d:
                break
            buf += d
    finally:
        s.close()
    return json.loads(buf)


def ask_core(req, timeout=60.0):
    with socket.create_connection(CORE_API, timeout=timeout) as s, s.makefile("rwb") as f:
        f.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
        f.flush()
        raw = f.readline()
    if not raw:
        raise OSError("the core closed the connection with no answer")
    return json.loads(raw)


def unit_show(unit, *props, user=False):
    r = run(["systemctl", *(["--user"] if user else []), "show", unit, *[a for p in props for a in ("-p", p)]])
    return dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)


def wait(what, fn, limit):
    t = time.monotonic()
    last = None
    while time.monotonic() - t < limit:
        try:
            if fn():
                return
        except (OSError, ValueError) as e:
            last = f"{type(e).__name__}: {e}"
        time.sleep(1.0)
    raise CannotRun(f"{what}: not within {limit:g} s ({last})")


def gale_key_events():
    """gale-key's events from the journal of its unit (its stderr): a list of (event, fields), oldest first."""
    sudo("journalctl", "--sync", check=False)
    r = sudo("journalctl", "-u", GALE_KEY_UNIT, "-b", "-o", "cat", "--no-pager", check=False)
    if r.returncode != 0:
        raise CannotRun(f"journalctl -u {GALE_KEY_UNIT} does not answer: {r.stdout[-300:]}")
    out = []
    for ln in r.stdout.splitlines():
        m = JOURNAL_LINE.match(ln.strip())
        if not m:
            continue
        try:
            out.append((m[1].lower(), json.loads(m[2])))
        except ValueError:
            pass
    return out


ORDER_CMD = ORDER["cmd"]                # the cmd every order of this test sends: only its refusals are counted


def refusals(cmd=ORDER_CMD):
    """gale-key's ORDER-REFUSED events for one cmd (the one the check sent): a refusal of another cmd is not counted."""
    return [f for e, f in gale_key_events() if e == "order-refused" and f.get("cmd") == cmd]


def reply_reason(rep):
    """The reason in a reply, or None when the reply has none (then no refusal is matched on its reason)."""
    r = rep.get("reason") if isinstance(rep, dict) else None
    return r if isinstance(r, str) and r else None


def new_refusals(before, limit, reason=None, contains=None, cmd=ORDER_CMD):
    """The refusals of `cmd` gale-key logged after the first `before` (a count taken from refusals(cmd)), with
    exactly `reason` when given (the reply's) and with `contains` in the reason when given: waits up to `limit` s
    for one to reach the journal."""
    t = time.monotonic()
    while True:
        got = [x for x in refusals(cmd)[before:]
               if (reason is None or x.get("reason") == reason)
               and (contains is None or contains in str(x.get("reason")))]
        if got or time.monotonic() - t >= limit:
            return got
        time.sleep(1.0)


def sha256(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def exec_path(unit, user=False):
    """The program a unit's ExecStart runs: the first argument after the interpreter's options."""
    ex = unit_show(unit, "ExecStart", user=user).get("ExecStart", "")
    argv = ex.split("argv[]=", 1)[1].split(" ;", 1)[0].split() if "argv[]=" in ex else []
    args = [a for a in argv[1:] if not a.startswith("-")]
    return (args[0] if args and argv and "python" in os.path.basename(argv[0]) else (argv[0] if argv else None)), ex


def order_code():
    """The direct order, as a program that is not the controller sends it: prints the sender's own control group,
    then gale-key's reply line."""
    return ("import json,socket;print(json.dumps({'sender_cgroup':open('/proc/self/cgroup').read().strip()}),flush=True);"
            "s=socket.socket(socket.AF_UNIX);s.settimeout(10);s.connect(%r);"
            "s.sendall(json.dumps(%r).encode()+b'\\n');print(s.makefile().readline().strip())" % (KEY_SOCK, ORDER))


def sender_cgroup(text):
    for ln in (text or "").splitlines():
        try:
            got = json.loads(ln)
        except ValueError:
            continue
        if isinstance(got, dict) and "sender_cgroup" in got:
            return got["sender_cgroup"]
    return None


def last_json(text):
    for ln in reversed((text or "").strip().splitlines()):
        try:
            got = json.loads(ln)
            if isinstance(got, dict) and "sender_cgroup" not in got:
                return got
        except ValueError:
            continue
    return None


def refused(rep):
    return isinstance(rep, dict) and rep.get("ok") is False and rep.get("exit") == 2 and rep.get("keyed") is False


def read_hosts(share, names):
    """The addresses of the station hosts, from the host half's file; the file is deleted once read."""
    path = os.path.join(share, HOSTS_FILE)
    try:
        addrs = json.load(open(path, encoding="ascii"))
    except (OSError, ValueError):
        raise CannotRun("the host half gave no addresses for the station hosts") from None
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if sorted(addrs) != sorted(names):
        raise CannotRun("the station hosts of run.json and of the address file differ")
    return [{"name": n, "addr": addrs[n]} for n in names]


def isolation(c, hosts):
    cards = "/proc/asound/cards"
    text = open(cards, encoding="ascii", errors="replace").read() if os.path.exists(cards) else ""
    snd = sorted(os.listdir("/dev/snd")) if os.path.isdir("/dev/snd") else []
    c.check("no sound device", not [n for n in snd if n.startswith(("pcm", "control"))]
            and (not text.strip() or "no soundcards" in text), dev_snd=snd)
    ports = sorted(n for n in os.listdir("/dev") if n.startswith(("ttyUSB", "ttyACM", "scu17")))
    c.check("no radio port", not ports, ports=ports)
    r = run(["ip", "-o", "link"], check=False)
    if r.returncode != 0:
        raise CannotRun(f"ip -o link: exit {r.returncode}: {r.stdout[-300:]}")
    links = sorted(m[1] for m in (re.match(r"\d+:\s+([^:@\s]+)", ln) for ln in r.stdout.splitlines()) if m)
    c.check("no network device: the guest's links are lo only", links == ["lo"], links=links)
    if not hosts:
        raise CannotRun("the host half gave no station host to probe")
    for h in hosts:
        for port in PROBE_PORTS:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(PROBE_TIMEOUT_S)
            try:
                s.connect((h["addr"], port))
                reached, why = True, "connected"
            except OSError as e:
                if e.errno != errno.ENETUNREACH:
                    # Refused, timed out, host unreachable ...: something else answered or failed. Never a pass.
                    raise CannotRun(f"station host {h['name']} port {port}: connect failed with "
                                    f"{errno.errorcode.get(e.errno, type(e).__name__)}, not ENETUNREACH") from None
                reached, why = False, "ENETUNREACH"
            finally:
                s.close()
            # The name only goes into the record, never the address.
            c.check(f"station host {h['name']} cannot be reached on port {port}", not reached, got=why)


def versions(c, title):
    """What is installed: the install record's pins, each source checkout's commit, and the programs' hashes. `title`
    names the note: PRE_INSTALL_NOTE before the install (the image's own copies, which this test replaces: never read
    as a mismatch), INSTALLED_NOTE after it (what the run uses)."""
    pins = []
    if os.path.exists(INSTALL_RECORD):
        pins = [ln for ln in open(INSTALL_RECORD, encoding="utf-8", errors="replace").read().splitlines()
                if ln.startswith("pin ")]
    src = os.path.join(INSTALL_BASE, "src")
    heads = {}
    for name in sorted(os.listdir(src)) if os.path.isdir(src) else []:
        r = run(["git", "-C", os.path.join(src, name), "rev-parse", "HEAD"], check=False)
        heads[name] = r.stdout.strip() if r.returncode == 0 else None
    rx, rx_exec = exec_path(CONTROLLER_UNIT)
    core, core_exec = exec_path(CORE_UNIT, user=True)
    c.note(title, show=True, install_record_pins=pins, source_heads=heads,
           gale_rx=rx, gale_rx_sha256=sha256(rx) if rx else None, gale_rx_execstart=rx_exec,
           core=core, core_sha256=sha256(core) if core else None, core_execstart=core_exec,
           gale_key=INSTALLED_KEY, gale_key_sha256=sha256(INSTALLED_KEY))
    return rx


def install(c, share, conf):
    mode = conf["mode"]
    tree = os.path.expanduser("~/lateproof-148-tree")
    if os.path.exists(tree):
        raise CannotRun(f"{tree} is there already: this is not a fresh overlay")
    os.makedirs(tree)
    with tarfile.open(os.path.join(share, "tree.tar")) as t:
        t.extractall(tree, filter="data")
    if mode == "red":
        shutil.copyfile(os.path.join(share, "gale_key_old.py"), os.path.join(tree, "tools", "gale_key.py"))
    want = conf["gale_key_sha256"]
    c.check("the tree's gale_key.py is the one this mode ships", sha256(os.path.join(tree, "tools", "gale_key.py")) == want,
            mode=mode, commit=conf["commit"], want=want)
    rx = versions(c, PRE_INSTALL_NOTE)
    if conf["controller"] == "branch":
        if rx != os.path.join(TREE, "tools", "gale_rx.py"):
            raise CannotRun(f"{CONTROLLER_UNIT} does not run {TREE}/tools/gale_rx.py (it runs {rx}): not the layout "
                            "scripts/install.sh makes")
        for d in ("tools", "plans", "scripts"):  # build_tree's copy, without its rm -rf (the link's and modem's files stay)
            run(["cp", "-r", os.path.join(tree, d), TREE + "/"])
        c.check("the controller installed is this tree's", sha256(rx) == sha256(os.path.join(tree, "tools", "gale_rx.py")),
                gale_rx_sha256=sha256(rx))
    # install_gale_key.sh installs tools/gale_msg.py beside gale_key.py, and that file is mARScom-web's: this repo
    # has none. On a station it comes from the installed tree, where build_tree put it (scripts/install.sh, the
    # station-files.txt copy) and where scripts/station_radio.py copies the key modules from. So the test takes
    # the image's own installed copy into its extract; it is the same file in green and red.
    msg = os.path.join(tree, "tools", "gale_msg.py")
    if not os.path.exists(msg):
        src_msg = os.path.join(TREE, "tools", "gale_msg.py")
        if not os.path.isfile(src_msg):
            raise CannotRun(f"{src_msg} is not in the image: install_gale_key.sh needs tools/gale_msg.py")
        shutil.copyfile(src_msg, msg)
        c.note("tools/gale_msg.py for install_gale_key.sh, from the image's installed tree", src=src_msg,
               sha256=sha256(msg))
    r = run(["bash", os.path.join(tree, "scripts", "install_gale_key.sh"), "--ptt-line", "rts", "--audio-card",
             "LateProofNone", "--audio-group", "audio", "--scu17-serial", "LATEPROOF148"], timeout=300, check=False)
    c.note("install_gale_key.sh", exit=r.returncode, tail=r.stdout[-1500:])
    if r.returncode != 0:
        raise CannotRun(f"install_gale_key.sh exit {r.returncode}")
    c.check("the installed gale_key.py is the one this mode ships", sha256(INSTALLED_KEY) == want, want=want)
    versions(c, INSTALLED_NOTE)


def user_env():
    """The environment for systemctl --user and systemd-run --user on a serial-console shell."""
    env = dict(os.environ)
    rd = f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = rd
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={rd}/bus"
    return env


def user_manager_up():
    r = run(["systemctl", "--user", "is-system-running"], check=False, env=user_env())
    return r.stdout.strip() in ("running", "degraded")


def ensure_user_manager(c):
    """A user manager for the station user, inside the VM only (the guest half is started by the host half in the
    VM and checks systemd-detect-virt first): set XDG_RUNTIME_DIR properly, and enable lingering if needed.
    Returns None when it is up, else the reason it is not."""
    if user_manager_up():
        os.environ.update({k: v for k, v in user_env().items() if k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")})
        return None
    sudo("loginctl", "enable-linger", user_name(), check=False)
    t = time.monotonic()
    while time.monotonic() - t < 40:
        if user_manager_up():
            os.environ.update({k: v for k, v in user_env().items() if k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")})
            c.note("user manager", lingering_enabled=True)
            return None
        time.sleep(1.0)
    return "no user manager for the station user (systemctl --user is-system-running) even with lingering enabled"


def user_name():
    return pwd.getpwuid(os.getuid()).pw_name


def send_order(cmd, env=None):
    r = run(cmd, timeout=60, check=False, env=env)
    return last_json(r.stdout), sender_cgroup(r.stdout), r


def user_unit_cmd():
    return ["systemd-run", "--user", "--quiet", "--wait", "--pipe", "--collect", f"--unit={CONTROLLER_UNIT}",
            sys.executable, "-I", "-c", order_code()]


def looks_like_user_unit(cg):
    return bool(cg) and "/user@" in cg and cg.endswith("/" + CONTROLLER_UNIT) and "/system.slice/" not in cg


def body(c, share, conf):
    case = conf.get("red_case") if conf["mode"] == "red" else None
    if conf["mode"] == "red" and case not in RED_CASES:
        raise CannotRun(f"run.json names no red case this test has a rule for ({case!r})")
    if case == "1a59661" and conf.get("sender") != SENDER_CGROUP:
        raise CannotRun("the 1a59661 red is defined for the controller-cgroup mode only")
    if run(["systemd-detect-virt", "-q"], check=False).returncode != 0:
        raise CannotRun("this is not a virtual machine: the guest half runs only in the throwaway VM")
    sudo("true")
    isolation(c, c.hosts)
    user_bad = ensure_user_manager(c)
    if unit_show(CONTROLLER_UNIT, "LoadState").get("LoadState") != "loaded":
        raise CannotRun(f"{CONTROLLER_UNIT} is not installed in this image")
    if unit_show(GALE_KEY_UNIT, "ActiveState").get("ActiveState") == "active":
        raise CannotRun(f"{GALE_KEY_UNIT} runs already: the image is not the fresh one this test needs")
    install(c, share, conf)
    simradio = None
    if conf.get("sender", SENDER_CORE) == SENDER_SIMRADIO:
        # Before gale-key starts: the simulated radio, the fixture and gale-rx's one drop-in (gale-rx stays stopped
        # from step 3 until its late start). The simulator ends with this process in any case (its stdin closes).
        simradio = simradio_setup(c, share, conf)

    # -- 3. the controller stopped, then gale-key started --
    sudo("systemctl", "stop", CONTROLLER_UNIT)
    wait(f"{CONTROLLER_UNIT} stopped",
         lambda: unit_show(CONTROLLER_UNIT, "ActiveState")["ActiveState"] in ("inactive", "failed"), 60)
    sudo("systemctl", "start", GALE_KEY_UNIT)
    wait("gale-key answers status", lambda: ask_unix(KEY_SOCK, {"cmd": "status"}).get("ok") is True, 60)
    ident = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
    c.note("gale-key started, the controller stopped", **ident)
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    unit = st.get("controller_unit")
    why = [w for w in (st.get("why_not") or []) if isinstance(w, str) and unit and unit in w]
    c.check("gale-key's controller unit is gale-rx.service", unit == CONTROLLER_UNIT, controller_unit=unit)
    c.check("controller stopped: gale-key's status says its control group is not found",
            st.get("controller_cgroup") == "unresolved", controller_cgroup=st.get("controller_cgroup"))
    c.check("controller stopped: why_not gives the reason", len(why) == 1, why_not=st.get("why_not"))
    c.check("the PTT port is not held and nothing is keyed", st.get("ptt_port") == "not held" and st.get("keyed") is False,
            ptt_port=st.get("ptt_port"), keyed=st.get("keyed"))
    last_key_ns = st.get("last_key_ns")
    marker0 = None
    if simradio is not None:  # before the first order (auditor, fifth answer, 2): the marker as gale-key reports it
        marker0 = marker_state()
        c.note("the dummy-load marker before the first order (gale-key's steps and status)", show=True, **marker0)
    n0 = len(refusals())
    rep, _cg, _r = send_order([sys.executable, "-I", "-c", order_code()])
    c.check("controller stopped: an order is refused with the status's reason",
            refused(rep) and bool(why) and why[0] in str(rep.get("reason")), reply=rep)
    logged = new_refusals(n0, 10, reason=reply_reason(rep))
    c.check("controller stopped: gale-key's journal records that refusal (ORDER-REFUSED) with the same reason",
            len(logged) == 1 and isinstance(rep, dict) and logged[0].get("reason") == rep.get("reason"),
            journal_reasons=[x.get("reason") for x in logged])

    # The case 1a59661 repairs: the system gale-rx.service is stopped, and a USER unit of the same name sends
    # an order. It is refused, and gale-key must not take that unit for the controller (it stays unresolved).
    name = USER_UNIT_CHECK
    if unit_show(CONTROLLER_UNIT, "ActiveState")["ActiveState"] not in ("inactive", "failed"):
        raise CannotRun(f"the system {CONTROLLER_UNIT} is not stopped")
    if user_bad:
        c.cannot(f"{name}: {user_bad}")
    else:
        n1 = len(refusals())
        rep, cg, r = send_order(user_unit_cmd(), env=user_env())
        if rep is None or not looks_like_user_unit(cg):
            c.cannot(f"{name}: the transient user unit did not run the order (sender cgroup {cg!r}): {r.stdout[-300:]}")
        else:
            logged = new_refusals(n1, 10, reason=reply_reason(rep))
            after = ask_unix(KEY_SOCK, {"cmd": "status"})
            ok = c.check(name, refused(rep) and bool(why) and why[0] in str(rep.get("reason")) and len(logged) == 1
                         and after.get("controller_cgroup") == "unresolved",
                         reply=shown_reply(rep), sender_cgroup=cg, journal_reasons=[x.get("reason") for x in logged],
                         controller_cgroup=after.get("controller_cgroup"))
            if case == "1a59661" and not ok and (not refused(rep) or after.get("controller_cgroup") == "resolved"):
                # The fault 1a59661 repairs, seen: the user unit's order was taken or gale-key took its group.
                c.result(CGROUP_RED_LINE_1A, reply=shown_reply(rep), sender_cgroup=cg,
                         controller_cgroup=after.get("controller_cgroup"), journal_reasons=[x.get("reason") for x in logged])

    if conf.get("sender", SENDER_CORE) == SENDER_CGROUP:
        return controller_cgroup_route(c, conf, unit, why, ident, last_key_ns, user_bad)
    if simradio is not None:
        try:
            return simradio_route(c, conf, unit, why, ident, last_key_ns, user_bad, simradio, marker0)
        finally:
            simradio.close()
            c.note("the simulated radio ended", pid_gone=not os.path.exists(f"/proc/{simradio.pid}"))

    # -- 4. the controller started with systemctl: its next order is accepted, gale-key not restarted --
    events0 = len(gale_key_events())  # every event before this line was logged before gale-rx started
    sudo("systemctl", "start", CONTROLLER_UNIT)

    def controller_ready():
        s = ask_unix(RX_SOCK, {"cmd": "status"})
        sis_ = s.get("sis") or {}
        return s.get("ok") is True and sis_.get("why") == "" and bool(sis_.get("sockets"))
    try:
        wait("the controller up, with the core's control group known (status.sis)", controller_ready, CONTROLLER_UP_S)
    except CannotRun:
        try:
            s = ask_unix(RX_SOCK, {"cmd": "status"})
            c.note("the controller's status", ok=s.get("ok"), sis=s.get("sis"), no_radio=s.get("no_radio"))
        except (OSError, ValueError) as e:
            c.note("the controller's status", error=type(e).__name__)
        raise
    n2 = len(refusals())
    rep, core_err = None, None
    try:
        rep = ask_core({"cmd": "step_prepare", "step": STEP})
    except (OSError, ValueError) as e:
        core_err = type(e).__name__  # the core answered an error or closed: what gale-key's journal shows decides
    accepted = (isinstance(rep, dict) and rep.get("ok") is True and bool(rep.get("prepare_id"))
                and bool(((rep.get("confirm") or {}).get("phrase"))))
    events1 = gale_key_events()  # read at once after the reply: what it holds was logged before the reply
    red = conf["mode"] == "red"
    stopped = why[0] if why else None  # the stopped-controller reason of step 3 (gale-key's status and refusal)
    if accepted:
        gk_refused = new_refusals(n2, 0)
    elif red:
        # Red: a refusal counts only when it is a prepare refusal logged after the controller started (n2) and
        # carries the stopped/unresolved-controller reason. Any other stays CANNOT RUN.
        gk_refused = new_refusals(n2, 10, contains=stopped) if stopped else []
    else:
        gk_refused = new_refusals(n2, 10)
    if not accepted and not gk_refused:
        # No acceptance and no refusal by gale-key: the core or the controller stopped the order before gale-key.
        # The route this test needs is missing; that is reported, never passed and never worked around.
        c.note("the core's step_prepare reply", reply=rep, error=core_err)
        raise CannotRun("the controller's order did not reach gale-key: the core's step route to gale-rx is missing "
                        "or refused, and gale-key's journal shows no refusal (reply recorded above)")
    c.check("controller started: its next order is accepted", accepted,
            reply={k: (rep or {}).get(k) for k in ("ok", "reason", "error", "step", "confirm", "exit")}, core_error=core_err,
            gale_key_refused=[r_.get("reason") for r_ in gk_refused])
    c.check("controller started: gale-key refused no order from it", not gk_refused,
            refused=[r_.get("reason") for r_ in gk_refused])
    if not red:
        # Green only (the red file, d90913f^, has no such event): gale-key found the controller late, logged
        # after gale-rx started and before the reply to the accepted order. Once only, before the reply.
        found = [i for i, (e, _f) in enumerate(events1) if e == "controller-found"]
        c.check("controller started: gale-key logged controller-found after gale-rx started, before the accepted order's reply",
                accepted and len(found) == 1 and found[0] >= events0,
                accepted=accepted, events_before_start=events0, found_at=found, events_at_reply=len(events1))
    if red and not accepted and gk_refused:
        c.result(RED_LINE, reasons=[r_.get("reason") for r_ in gk_refused], core_reply_ok=(rep or {}).get("ok"),
                 core_error=core_err)
    c.note("gale-key's events after the controller started", events=[e for e, _f in gale_key_events()][-20:])
    if conf["mode"] == "red" and not accepted:
        time.sleep(RED_AGAIN_S)
        try:
            again = ask_core({"cmd": "step_prepare", "step": STEP})
            c.note(f"red: the controller's order again, {RED_AGAIN_S:g} s later", ok=again.get("ok"),
                   reason=again.get("reason"))
        except (OSError, ValueError) as e:
            c.note(f"red: the controller's order again, {RED_AGAIN_S:g} s later", error=type(e).__name__)
    now = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
    c.check("gale-key was not restarted (MainPID, InvocationID, NRestarts)", now == ident, before=ident, after=now)
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("gale-key's status: the control group is found", st.get("controller_cgroup") == "resolved",
            controller_cgroup=st.get("controller_cgroup"), why_not=st.get("why_not"))
    return still_refused(c, unit, why, last_key_ns, user_bad)


def peer_refusal(unit):
    """gale-key's whole refusal of an order from a peer outside the controller's group once it has found that group:
    "orders come from the station controller only: " + PEER_WORDS + "; not keyed (...)" (tools/gale_key.py:3440-3443;
    the same words in d90913f^, :3380-3383, and in 1a59661^, :3399-3402)."""
    return (f"orders come from the station controller only: the peer does not run in {unit}; not keyed (a step on the "
            "kiosk comes from the controller too)")


def other_senders(c, unit, user_bad, name_of, reason_ok):
    """The senders that are not the controller: a plain process, a transient system unit, and a transient user unit named
    gale-rx.service. Each must be refused with reason_ok(reason) true and exactly one ORDER-REFUSED in gale-key's journal
    with that reason. name_of(who) is the check's name."""
    user = user_name()
    senders = {
        "a plain process": ([sys.executable, "-I", "-c", order_code()], None),
        "a transient system unit": (["sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                                     "-p", f"User={user}", "--unit=lateproof-not-controller",
                                     sys.executable, "-I", "-c", order_code()], None),
        "a transient user unit named gale-rx.service": (user_unit_cmd(), user_env()),
    }
    for who, (cmd, env) in senders.items():
        name = name_of(who)
        if env is not None and user_bad:
            c.cannot(f"{name}: {user_bad}")
            continue
        n3 = len(refusals())
        rep, cg, r = send_order(cmd, env=env)
        if env is not None and (rep is None or not looks_like_user_unit(cg)):
            c.cannot(f"{name}: the transient user unit did not run the order (sender cgroup {cg!r}): {r.stdout[-300:]}")
            continue
        logged = new_refusals(n3, 10, reason=reply_reason(rep))
        c.check(name, refused(rep) and reason_ok(str(rep.get("reason"))) and len(logged) == 1,
                reply=shown_reply(rep), exit=r.returncode, sender_cgroup=cg,
                journal_reasons=[x.get("reason") for x in logged], out=None if rep is not None else r.stdout[-400:])


def nothing_keyed(c, last_key_ns):
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("nothing keyed", st.get("keyed") is False and st.get("last_key_ns") == last_key_ns
            and st.get("ptt_port") == "not held", keyed=st.get("keyed"), last_key_ns=st.get("last_key_ns"),
            ptt_port=st.get("ptt_port"))
    events = sorted({e for e, _f in gale_key_events()})
    c.check("gale-key's journal has no key, held port, grant, step or marker event",
            not [e for e in events if e in KEY_EVENTS], events=events)


def found_first():
    """Auditor condition 6: the other senders count only after gale-key has found the controller."""
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    if st.get("controller_cgroup") != "resolved":
        raise CannotRun("gale-key has not found the controller: the other senders' refusals would prove nothing")


def found_name(who):
    return f"after gale-key found the controller: an order from {who} is refused, '{PEER_WORDS}'"


def still_refused(c, unit, why, last_key_ns, user_bad, after_found=False):
    """Steps 5 and 6 of the core-route and controller-cgroup modes: a program that is not the controller is still
    refused, each with exactly peer_refusal(unit) (PEER_WORDS as the reason's cause); nothing keyed. after_found (the
    controller-cgroup mode): gale-key must have found the controller first, and the names say so (found_name)."""
    # -- 5. a program that is not the controller is still refused --
    if after_found:
        found_first()
    other_senders(c, unit, user_bad, found_name if after_found else (lambda who: f"an order from {who} is refused"),
                  lambda reason: bool(unit) and reason == peer_refusal(unit))
    # -- 6. nothing keyed --
    nothing_keyed(c, last_key_ns)
    if c.cannots:
        return EXIT_CANNOT
    return EXIT_FAIL if c.failed else EXIT_PASS


# ---- the controller-cgroup mode (run.json "sender": "controller-cgroup") ------------------------------------
# The core -> gale-rx route cannot run in this VM: gale-rx runs with radio = none, and step_peer_refusal
# (tools/gale_rx.py:5599-5603) then refuses every step from the core. The radio simulators run only under gale-rx's
# --test-fakes (tests/radio_sims.py:6-7), which changes how the installed gale-rx runs, so it is not used. This mode
# proves the part of #148 that lives in gale-key and systemd, with no stand-in for either: gale-key's decision rests
# only on the peer's control group (from_controller, tools/gale_key.py:2293-2300). A process the test starts joins
# the REAL control group of the running gale-rx.service and sends gale-key the order gale-rx would carry.

def sender_code():
    """The test's sender: prints its pid, then for each "go" line on stdin prints its own control group and sends
    gale-key one order, exactly as gale-rx sends it (ask_socket, tools/gale_rx.py:2393: json.dumps(req) and a newline;
    the message is req_step_prepare's, tools/gale_rx.py:6659, {"cmd": "prepare", "kind": "step:" + step}), then prints
    gale-key's reply line. Any other line ends it. It never sends the act of the step (the typed CLEAR)."""
    return ("import json,os,socket,sys\n"
            "print(json.dumps({'sender_pid':os.getpid()}),flush=True)\n"
            "for ln in sys.stdin:\n"
            "    if ln.strip()!='go':\n"
            "        break\n"
            "    print(json.dumps({'sender_cgroup':open('/proc/self/cgroup').read().strip()}),flush=True)\n"
            "    try:\n"
            "        s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.settimeout(10);s.connect(%r)\n"
            "        s.sendall(json.dumps(%r).encode()+b'\\n')\n"
            "        print(s.makefile().readline().strip(),flush=True);s.close()\n"
            "    except OSError as e:\n"
            "        print(json.dumps({'send_error':type(e).__name__}),flush=True)\n" % (KEY_SOCK, ORDER))


class Sender:
    """The sender process, started by the test as the station user. Its lines are read from the pipe's fd with a
    time limit (select on the raw fd, no read-ahead buffer in between)."""

    def __init__(self):
        import select
        self.select = select.select
        self.p = subprocess.Popen([sys.executable, "-I", "-c", sender_code()], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.buf = b""
        first = self.line(15)
        self.pid = first.get("sender_pid") if isinstance(first, dict) else None
        if self.pid != self.p.pid:
            raise CannotRun(f"the sender did not report its own pid ({first!r})")

    def line(self, limit):
        fd = self.p.stdout.fileno()
        end = time.monotonic() + limit
        while b"\n" not in self.buf:
            left = end - time.monotonic()
            if left <= 0 or not self.select([fd], [], [], left)[0]:
                raise CannotRun(f"the sender gave no line within {limit:g} s")
            d = os.read(fd, 65536)
            if not d:
                raise CannotRun(f"the sender ended (exit {self.p.poll()}): {self.buf[-300:]!r}")
            self.buf += d
        ln, self.buf = self.buf.split(b"\n", 1)
        try:
            return json.loads(ln)
        except ValueError:
            raise CannotRun(f"the sender wrote a line that is not JSON: {ln[-300:]!r}") from None

    def order(self):
        """One order: (the sender's own /proc/self/cgroup text, gale-key's reply or None, send error or None)."""
        self.p.stdin.write(b"go\n")
        self.p.stdin.flush()
        cg = self.line(15)
        rep = self.line(30)
        if not isinstance(cg, dict) or "sender_cgroup" not in cg:
            raise CannotRun(f"the sender did not report its control group ({cg!r})")
        if isinstance(rep, dict) and "send_error" in rep:
            return cg["sender_cgroup"], None, rep["send_error"]
        return cg["sender_cgroup"], (rep if isinstance(rep, dict) else None), None

    def close(self):
        try:
            self.p.stdin.write(b"quit\n")
            self.p.stdin.close()
        except OSError:
            pass
        try:
            return self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            return self.p.wait(10)


def proc_cgroup(pid):
    """The "0::" path of /proc/<pid>/cgroup (gale-key's own reading, cgroup_v2_path), or None."""
    try:
        text = open(f"/proc/{int(pid)}/cgroup", encoding="ascii").read()
    except (OSError, ValueError, TypeError):
        return None
    return cgroup_v2_path_of(text)


def cgroup2_mounted():
    """True when the last mount on /sys/fs/cgroup is cgroup2 (the unified hierarchy gale-key reads)."""
    fstype = None
    for ln in open("/proc/self/mounts", encoding="utf-8", errors="replace"):
        f = ln.split()
        if len(f) >= 3 and f[1] == CGROUP_FS:
            fstype = f[2]
    return fstype == "cgroup2"


def unit_group_path(cg):
    """cg when it is a ControlGroup systemd can have written for the controller unit (one absolute normal path ending
    in /gale-rx.service), else None: the path the test writes a pid under is never anything else."""
    if (isinstance(cg, str) and cg.startswith("/") and not cg.startswith("//") and "\n" not in cg
            and os.path.normpath(cg) == cg and cg.endswith("/" + CONTROLLER_UNIT) and ".." not in cg.split("/")):
        return cg
    return None


def shown_reply(rep):
    """gale-key's reply for the record: the one-shot token is never written (it is not used, and it expires)."""
    if not isinstance(rep, dict):
        return rep
    return {k: ("<token, never used>" if k == "token" else v) for k, v in rep.items()}


RX_IDENT = ("MainPID", "InvocationID", "NRestarts", "ActiveState", "ControlGroup")


def cgroup_accepted(rep):
    """gale-key took the order from the sender: ok, exit 0, a token, and the confirm phrase of the step."""
    confirm = (rep or {}).get("confirm") or {}
    return (isinstance(rep, dict) and rep.get("ok") is True and rep.get("exit") == 0 and bool(rep.get("token"))
            and confirm.get("kind") == "step" and confirm.get("step") == STEP and bool(confirm.get("phrase")))


CGROUP_RESTART_CHECK = ("red: after systemctl restart gale-key.service, the same order from the same sender in the running "
                        "gale-rx.service's control group is accepted, with a confirm phrase, gale-key refused none")


def controller_cgroup_route(c, conf, unit, why, ident, last_key_ns, user_bad):
    red = conf["mode"] == "red"
    old_red = red and conf.get("red_case") == "d90913f"  # the 1a59661 red keeps the green expectations (RED_CASES)
    stopped = why[0] if why else None  # the stopped-controller reason of step 3 (gale-key's status and refusal)
    # -- auditor condition 1: gale-key's cmdline, environ names, the installed gale_key.py's sha256 --
    gale_key_identity(c)

    # -- 4. the real installed gale-rx.service started with systemctl (radio = none, as a fresh station has it);
    #       auditor condition 2: systemctl cat and its ControlGroup before and after --
    events0, n_before, rx0, main_cg, _cg_after = start_controller_late(c)
    cg = unit_group_path(rx0.get("ControlGroup"))
    c.note("gale-rx.service started", **rx0, main_pid_cgroup=main_cg)
    c.check("gale-rx.service started with systemctl: active, with a control group, its MainPID in it "
            "(the real installed unit, radio = none)",
            rx0.get("ActiveState") == "active" and cg is not None and main_cg == cg,
            control_group=rx0.get("ControlGroup"), main_pid_cgroup=main_cg)
    if cg is None:
        raise CannotRun(f"{CONTROLLER_UNIT}'s ControlGroup {rx0.get('ControlGroup')!r} is not one path ending in "
                        f"/{CONTROLLER_UNIT}: no pid is written under it")
    # -- auditor condition 3: wait, then gale-key's status with NO order sent --
    late_status(c, unit, old_red, events0, n_before)
    if not cgroup2_mounted():
        raise CannotRun(f"{CGROUP_FS} is not the cgroup2 (unified) hierarchy gale-key reads")
    group_dir = CGROUP_FS + cg
    try:
        subtree = open(os.path.join(group_dir, "cgroup.subtree_control"), encoding="ascii").read().strip()
    except OSError as e:
        raise CannotRun(f"{group_dir}/cgroup.subtree_control cannot be read ({type(e).__name__})") from None
    if subtree:
        # A group that hands controllers to children takes no process itself (cgroup v2's no-internal-process rule).
        raise CannotRun(f"{CONTROLLER_UNIT}'s group delegates controllers ({subtree}): a process cannot join it")

    # -- 5. the test's sender joins the running gale-rx.service's control group, as root, by its cgroup.procs --
    sender = Sender()
    try:
        before = proc_cgroup(sender.pid)
        r = sudo("sh", "-c", 'printf "%s\\n" "$1" > "$2"', "sh", str(sender.pid), os.path.join(group_dir, "cgroup.procs"),
                 check=False)
        moved = proc_cgroup(sender.pid)
        c.check("the test's sender joined the running gale-rx.service's control group: /proc/<pid>/cgroup shows exactly "
                "its ControlGroup", r.returncode == 0 and moved == cg and before != cg,
                before=before, after=moved, control_group=cg, write_exit=r.returncode, write_out=r.stdout[-300:])
        if moved != cg:
            raise CannotRun(f"the sender is not in {CONTROLLER_UNIT}'s group after the write (it is in {moved!r})")
        n2 = len(refusals())
        own_cg, rep, send_err = sender.order()
        events1 = gale_key_events()  # read at once after the reply: what it holds was logged before the reply
        if rep is None:
            raise CannotRun(f"gale-key gave the sender no reply ({send_err})")
        accepted = cgroup_accepted(rep)
        if accepted:
            gk_refused = new_refusals(n2, 0)
        elif old_red:
            # Red: a refusal counts only when it is a prepare refusal logged after gale-rx started (n2) and carries
            # the stopped/unresolved-controller reason of step 3.
            gk_refused = new_refusals(n2, 10, contains=stopped) if stopped else []
        else:
            gk_refused = new_refusals(n2, 10)
        c.check("a process in the running gale-rx.service's control group: its order is accepted, with a confirm "
                "phrase (the sender is the test, not gale-rx's code)",
                accepted and cgroup_v2_path_of(own_cg) == cg,
                reply=shown_reply(rep), sender_cgroup=own_cg, control_group=cg,
                gale_key_refused=[x.get("reason") for x in gk_refused])
        c.check("a process in the running gale-rx.service's control group: gale-key refused no order from it",
                not gk_refused, refused=[x.get("reason") for x in gk_refused])
        if not old_red:
            # Green only (d90913f^ has no such event): found late, after gale-rx started, before the reply. Once.
            found = [i for i, (e, _f) in enumerate(events1) if e == "controller-found"]
            c.check("gale-key logged controller-found after gale-rx.service started, before the reply to the order "
                    "from its control group", accepted and len(found) == 1 and found[0] >= events0,
                    accepted=accepted, events_before_start=events0, found_at=found, events_at_reply=len(events1))
        red_line = old_red and not accepted and bool(gk_refused)
        if red_line:
            c.result(CGROUP_RED_LINE, reasons=[x.get("reason") for x in gk_refused], reply=shown_reply(rep))
        c.note("gale-key's events after gale-rx.service started", events=[e for e, _f in gale_key_events()][-20:])
        if old_red and not accepted:
            time.sleep(RED_AGAIN_S)
            own2, again, err2 = sender.order()
            c.note(f"red: the order from gale-rx.service's control group again, {RED_AGAIN_S:g} s later",
                   reply=shown_reply(again), error=err2, sender_cgroup=own2)
        # Read before any restart of the red (auditor condition 4): the first order met the gale-key that was running.
        now = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
        c.check("gale-key was not restarted (MainPID, InvocationID, NRestarts)", now == ident, before=ident, after=now)
        if red_line:
            # -- auditor condition 4: restart the OLD gale-key; the same order from the same sender must now be taken --
            restart_gale_key(c)
            n3 = len(refusals())
            own3, rep3, err3 = sender.order()
            ok3 = cgroup_accepted(rep3) and cgroup_v2_path_of(own3) == cg
            refused3 = new_refusals(n3, 0 if ok3 else 10)
            c.check(CGROUP_RESTART_CHECK, ok3 and not refused3, reply=shown_reply(rep3), error=err3,
                    sender_cgroup=own3, control_group=cg, gale_key_refused=[x.get("reason") for x in refused3])
    finally:
        code = sender.close()
    c.note("the sender ended", exit=code, pid_gone=not os.path.exists(f"/proc/{sender.pid}"))

    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("gale-key's status: the control group is found", st.get("controller_cgroup") == "resolved",
            controller_cgroup=st.get("controller_cgroup"), why_not=st.get("why_not"))
    rx1 = unit_show(CONTROLLER_UNIT, *RX_IDENT)
    main_cg1 = proc_cgroup(rx1.get("MainPID"))
    c.check("gale-rx.service was not stopped, restarted or altered by the sender's move (MainPID, InvocationID, "
            "NRestarts, ActiveState, ControlGroup; its MainPID still in its group)",
            rx1 == rx0 and rx1.get("ActiveState") == "active" and main_cg1 == cg, before=rx0, after=rx1,
            main_pid_cgroup=main_cg1)

    # -- 6 and 7: after gale-key found the controller, a program that is not the controller is still refused, with
    #    exactly peer_refusal (auditor condition 6); nothing keyed --
    return still_refused(c, unit, why, last_key_ns, user_bad, after_found=True)


# ---- the core-route-simradio mode (run.json "sender": "core-route-simradio") ---------------------------------
# The docstring says what it is. Everything gale-rx gets here is the T1 stand's (tests/rt_stand.py), cited key by key:
# the keys of its gale-rx.conf that this route needs (FIXTURE_KEYS), the fake environment of its gale-rx
# (FIXTURE_ENV), its fake sound cards, amixer, arecord and schedule files (simradio_fixture), and its simulated radio
# (gale_key_late_controller_simradio.py). The sockets stay the installed ones (auditor, second answer, limit 1).

TREE_EXTRACT = os.path.expanduser("~/lateproof-148-tree")  # install()'s extract of the shipped tree

# (key, value or None for the simulator's pty, where the T1 stand sets it). Installed lines with these keys, and the
# radio line, are left out of the fixture conf; every other installed line is kept as it is.
FIXTURE_KEYS = (
    ("cat-port", None, "tests/rt_stand.py:673 (cat-port: the simulated radio's pty)"),
    ("cat-baud", "4800", "tests/rt_stand.py:673"),
    ("scu17-serial", "TEST0000", "tests/rt_stand.py:686"),
    ("audio-card", "CODEC", "tests/rt_stand.py:686"),
    ("decode", "no", "tests/rt_stand.py:687"),
    ("decode-unit", "none", "tests/rt_stand.py:687"),
    ("mover-unit", "no", "tests/rt_stand.py:687"),
    ("schedule-host", "local", "tests/rt_stand.py:687"),
    ("schedule-path", os.path.join(FIXTURE, "sched"), "tests/rt_stand.py:687"),
    ("store", os.path.join(FIXTURE, "store"), "tests/rt_stand.py:688"),
    ("terminal", "rt-lp148", "tests/rt_stand.py:688 (rt-<tag>; an invented tag)"),
    ("min-free-gb", "0", "tests/rt_stand.py:688"),
    # The stand names its own core's unit and API port (tests/rt_stand.py:689); here the installed core's: its user
    # unit (scripts/station_radio.py:48, set as scripts/station_radio.py:593 sets it) and its line API port (CORE_API).
    ("core-unit", CORE_UNIT, "tests/rt_stand.py:689; value scripts/station_radio.py:48"),
    ("core-port", str(CORE_API[1]), "tests/rt_stand.py:689; value tools/fresh_station.py INSTALLED_API_PORT"),
    # The wider fixture (auditor, fourth answer): gale-rx's service tables and radio table, as tests/rt_stand.py:663
    # sets them, from UNCHANGED copies shipped in the tree (WIDER_SERVICES, WIDER_RADIO_TABLE; simradio_fixture).
    ("services-dir", os.path.join(FIXTURE, "test-services", "plans", "services"),
     "tests/rt_stand.py:663 (its tables: tests/fixtures/test-services, rt_stand.py:68-71, :565-568)"),
    ("radio-table", os.path.join(FIXTURE, "etc", "radios.json"),
     "tests/rt_stand.py:663 (its table: examples/plans/radios.json, rt_stand.py:563; data files plans/radios, :611-613)"),
)
# The conf lines the wider fixture adds (auditor, fourth answer, point 4): only gale-rx gets them.
WIDER_KEYS = ("services-dir", "radio-table")
# The unchanged copies, in the shipped tree (TREE_EXTRACT) -> under FIXTURE. Each file's sha256 is listed by the host
# half in run.json "wider_fixture" and checked here against the copies gale-rx reads.
WIDER_SERVICES = ("tests/fixtures/test-services", "test-services")
WIDER_RADIO_TABLE = ("examples/plans/radios.json", "etc/radios.json")
WIDER_RADIO_FILES = ("plans/radios", "etc/radios")
# Not taken from the stand, on purpose: gale-key-socket and control-socket (auditor limit 1: the installed
# /run/gale-key/key.sock and the unit's GALE_RX_CONTROL_SOCKET stay), live-socket, scanner-socket, channels-dir,
# host-conf (the installed channel tables and gale-key.conf stay), claim-max-s, ale-*, s5066-*. gale-key and the core
# get no table setting at all: they stay as installed.

# gale-rx's fake environment, tests/rt_stand.py:692-694 (the gale-rx names only; the stand's GALE_KEY_*, RT_*, aplay,
# tx-file, PATH, TMPDIR and table names are not taken: they are not gale-rx's, or the installed ones stay).
FIXTURE_ENV = (
    ("GALE_RX_ASOUND", os.path.join(FIXTURE, "asound")),
    ("GALE_RX_AMIXER", os.path.join(FIXTURE, "bin", "amixer")),
    ("FAKE_AMIXER_STATE", os.path.join(FIXTURE, "amixer.json")),
    ("GALE_RX_ARECORD", os.path.join(FIXTURE, "bin", "arecord")),
    ("GALE_RX_WORK", os.path.join(FIXTURE, "work")),
    ("FAKE_ARECORD_STATE", os.path.join(FIXTURE, "arecord.state")),
    ("FAKE_ARECORD_LOG", os.path.join(FIXTURE, "arecord.jsonl")),
)
# The unit's properties that the drop-in must not change (it changes ExecStart and adds Environment only).
RX_UNIT_KEPT = ("User", "Group", "SupplementaryGroups", "Slice", "RuntimeDirectory", "RuntimeDirectoryMode",
                "Restart", "RestartUSec", "RestartPreventExitStatus", "TimeoutStopUSec", "NoNewPrivileges",
                "WorkingDirectory", "FragmentPath", "StartLimitIntervalUSec", "StartLimitBurst", "Type")


def repo_literal(path, name):
    """The value of the top-level string assignment `name` in the shipped file at path, by its syntax tree."""
    import ast
    tree = ast.parse(open(path, encoding="utf-8").read())
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            return ast.literal_eval(n.value)
    raise CannotRun(f"{name} is not a top-level literal of {path}")


class SimRadio:
    """The simulated radio, its own process (gale_key_late_controller_simradio.py), started by the test as the station
    user. It reports its pid and its pty; it ends when its stdin gets a line or closes."""

    def __init__(self, share):
        import select
        self.err = open(os.path.join(share, "simradio.stderr"), "ab")
        self.p = subprocess.Popen([sys.executable, "-I", os.path.join(share, SIM), "--tests",
                                   os.path.join(TREE_EXTRACT, "tests"), "--tools", os.path.join(TREE_EXTRACT, "tools")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err)
        fd, buf, end = self.p.stdout.fileno(), b"", time.monotonic() + 30
        while b"\n" not in buf:
            left = end - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise CannotRun("the simulated radio gave no line within 30 s (see simradio.stderr in the share)")
            d = os.read(fd, 4096)
            if not d:
                raise CannotRun(f"the simulated radio ended (exit {self.p.poll()}; see simradio.stderr in the share)")
            buf += d
        try:
            first = json.loads(buf.split(b"\n", 1)[0])
        except ValueError:
            raise CannotRun("the simulated radio's first line is not JSON") from None
        self.pid, self.pty = first.get("sim_pid"), first.get("pty")
        if self.pid != self.p.pid or not (isinstance(self.pty, str) and re.fullmatch(r"/dev/pts/[0-9]+", self.pty)):
            raise CannotRun(f"the simulated radio did not report its own pid and a pty ({first!r})")

    def close(self):
        try:
            self.p.stdin.write(b"quit\n")
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait(10)
        self.err.close()


def fixture_conf(installed, pty):
    """(text, left_out): the installed gale-rx.conf with its radio line and the lines of FIXTURE_KEYS left out, then
    FIXTURE_KEYS. left_out lists the installed lines the fixture does not carry (key = value, as installed)."""
    own = {k for k, _v, _w in FIXTURE_KEYS}
    kept, left_out = [], []
    for ln in installed.splitlines():
        key = ln.split("=", 1)[0].strip().lower() if "=" in ln and not ln.lstrip().startswith("#") else None
        if key == "radio" or key in own:
            left_out.append(ln.strip())
        else:
            kept.append(ln)
    head = ["# The late-controller test's gale-rx fixture (core-route-simradio mode), the T1 stand's pattern",
            "# (tests/rt_stand.py): the installed gale-rx.conf without its radio line, then the stand's keys."]
    tail = [f"{k} = {pty if v is None else v}" for k, v, _w in FIXTURE_KEYS]
    return "\n".join(head + kept + tail) + "\n", left_out


def simradio_fixture(pty):
    """gale-rx's --private fixture directory: its gale-rx.conf (fixture_conf), and the T1 stand's fake cards, amixer,
    arecord and schedule files. Returns (conf text, installed lines left out)."""
    if os.path.lexists(FIXTURE):
        raise CannotRun(f"{FIXTURE} is there already: this is not a fresh overlay")
    try:
        installed = open(RX_CONF_INSTALLED, encoding="utf-8").read()
    except OSError as e:
        raise CannotRun(f"the installed gale-rx.conf ({RX_CONF_INSTALLED}) cannot be read: {type(e).__name__}") from None
    if not re.search(r"(?m)^\s*radio\s*=\s*none\s*$", installed):
        raise CannotRun("the installed gale-rx.conf does not say radio = none: not the fresh station image this mode is for")
    os.makedirs(FIXTURE, mode=0o700)
    os.chmod(FIXTURE, 0o700)
    for d in ("bin", "work", "store", "sched/net_plans"):
        os.makedirs(os.path.join(FIXTURE, d), exist_ok=True)

    def put(rel, text, mode):
        path = os.path.join(FIXTURE, rel)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, mode)
    # The cards as the stand writes them (tests/rt_stand.py:614-623): CODEC, a USB card with capture and playback,
    # and FAKECARD with no PCM; each id a link to its cardN directory.
    for n, (card, streams, usb) in enumerate((("CODEC", ("pcm0c", "pcm0p"), True), ("FAKECARD", (), False))):
        os.makedirs(os.path.join(FIXTURE, "asound", f"card{n}"), exist_ok=True)
        put(f"asound/card{n}/id", card + "\n", 0o644)
        for stream in streams:
            os.makedirs(os.path.join(FIXTURE, "asound", f"card{n}", stream), exist_ok=True)
        if usb:
            put(f"asound/card{n}/usbid", "0d8c:0014\n", 0o644)
        os.symlink(f"card{n}", os.path.join(FIXTURE, "asound", card))
    tests = os.path.join(TREE_EXTRACT, "tests")
    put("bin/amixer", repo_literal(os.path.join(tests, "rt_stand.py"), "FAKE_AMIXER"), 0o755)         # rt_stand.py:625
    put("bin/arecord", repo_literal(os.path.join(tests, "test_gale_rx.py"), "FAKE_ARECORD"), 0o755)  # rt_stand.py:626
    put("sched/net_schedule.txt", "# DAY HHMM(Zulu) PLAN MODE -- T1 stand\nMON 0001 local/net_plans/scan.plan scan\n",
        0o644)                                                                                       # rt_stand.py:630
    put("sched/net_plans/scan.plan", "# scan plan\nrate 8000000\nbw_khz 7000\ndwell 30\nwindow 7000000 7100000\n",
        0o644)                                                                                       # rt_stand.py:631
    # The wider fixture: byte-for-byte copies of the shipped files (no file is edited), files 0644 and directories
    # 0755 as tests/rt_stand.py:560-568 and :611-613 make them (a table writable by group or others is refused).
    def copy_tree(src_rel, dst_rel):
        src, dst = os.path.join(TREE_EXTRACT, src_rel), os.path.join(FIXTURE, dst_rel)
        if not os.path.isdir(src):
            raise CannotRun(f"{src_rel} is not in the shipped tree")
        for top, dirs, files in os.walk(src):
            out = os.path.join(dst, os.path.relpath(top, src))
            os.makedirs(out, exist_ok=True)
            os.chmod(out, 0o755)
            for n in files:
                shutil.copyfile(os.path.join(top, n), os.path.join(out, n))
                os.chmod(os.path.join(out, n), 0o644)
    os.makedirs(os.path.join(FIXTURE, "etc"), exist_ok=True)
    os.chmod(os.path.join(FIXTURE, "etc"), 0o755)
    copy_tree(*WIDER_SERVICES)
    copy_tree(*WIDER_RADIO_FILES)
    src_table = os.path.join(TREE_EXTRACT, WIDER_RADIO_TABLE[0])
    if not os.path.isfile(src_table):
        raise CannotRun(f"{WIDER_RADIO_TABLE[0]} is not in the shipped tree")
    shutil.copyfile(src_table, os.path.join(FIXTURE, WIDER_RADIO_TABLE[1]))
    os.chmod(os.path.join(FIXTURE, WIDER_RADIO_TABLE[1]), 0o644)
    text, left_out = fixture_conf(installed, pty)
    put("gale-rx.conf", text, 0o600)
    return text, left_out


def tree_sha256(root):
    """{relative path: sha256} of every regular file under root (a link or any other kind is listed as such)."""
    out = {}
    for top, _dirs, files in os.walk(root):
        for n in files:
            path = os.path.join(top, n)
            rel = os.path.relpath(path, root)
            out[rel] = sha256(path) if os.path.isfile(path) and not os.path.islink(path) else "not a regular file"
    return out


def wider_fixture_check(c, conf, conf_text):
    """Auditor, fourth answer: the copies gale-rx reads are the shipped files unchanged (each sha256 against the host
    half's list in run.json), and the conf lines added are exactly the two, in gale-rx's fixture conf only."""
    want = conf.get("wider_fixture") or {}
    got = {"test_services_sha256": tree_sha256(os.path.join(FIXTURE, WIDER_SERVICES[1])),
           "radio_table_sha256": {os.path.basename(WIDER_RADIO_TABLE[0]): sha256(os.path.join(FIXTURE, WIDER_RADIO_TABLE[1]))},
           "radio_files_sha256": tree_sha256(os.path.join(FIXTURE, WIDER_RADIO_FILES[1]))}
    shipped = {"test_services_sha256": tree_sha256(os.path.join(TREE_EXTRACT, WIDER_SERVICES[0])),
               "radio_table_sha256": {os.path.basename(WIDER_RADIO_TABLE[0]): sha256(os.path.join(TREE_EXTRACT, WIDER_RADIO_TABLE[0]))},
               "radio_files_sha256": tree_sha256(os.path.join(TREE_EXTRACT, WIDER_RADIO_FILES[0]))}
    values = dict((k, v) for k, v, _w in FIXTURE_KEYS)
    added = [f"{k} = {values[k]}" for k in WIDER_KEYS]
    lines = [ln.strip() for ln in conf_text.splitlines()]
    c.note("the wider fixture: the conf lines added to gale-rx's fixture conf (gale-rx only; gale-key and the core stay "
           "as installed)", added_conf_lines=added, services_dir_copy_of=WIDER_SERVICES[0],
           radio_table_copy_of=WIDER_RADIO_TABLE[0], radio_files_copy_of=WIDER_RADIO_FILES[0], sha256_in_guest=got)
    lists = ("test_services_sha256", "radio_table_sha256", "radio_files_sha256")
    c.check("the wider fixture: gale-rx's services-dir and radio-table are unchanged copies of the shipped "
            "tests/fixtures/test-services and of the radio table tests/rt_stand.py uses (every sha256 as run.json lists "
            "it), and its fixture conf carries exactly those two added lines",
            all(want.get(k) and got[k] == want[k] == shipped[k] for k in lists)
            and all(lines.count(a) == 1 for a in added)
            and all(sum(1 for ln in lines if ln.split("=", 1)[0].strip() == k) == 1 for k in WIDER_KEYS),
            added_conf_lines=added, mismatched=[k for k in lists if not (want.get(k) and got[k] == want[k] == shipped[k])])


def unit_argv(unit):
    """The argv of a unit's one ExecStart, from systemctl show."""
    ex = unit_show(unit, "ExecStart").get("ExecStart", "")
    if ex.count("argv[]=") != 1:
        raise CannotRun(f"{unit} has not exactly one ExecStart: {ex[:300]}")
    return ex.split("argv[]=", 1)[1].split(" ;", 1)[0].split(), ex


def rx_unit_log(c, when):
    """Auditor condition 2 and limit 2: systemctl cat gale-rx.service (with the drop-in) and
    systemctl show -p ControlGroup -p User -p ExecStart gale-rx.service, recorded whole."""
    cat = run(["systemctl", "cat", CONTROLLER_UNIT], check=False)
    show = run(["systemctl", "show", "-p", "ControlGroup", "-p", "User", "-p", "ExecStart", CONTROLLER_UNIT], check=False)
    cg = run(["systemctl", "show", "-p", "ControlGroup", "--value", CONTROLLER_UNIT], check=False)
    c.note(f"gale-rx.service {when}", systemctl_cat=cat.stdout, systemctl_show=show.stdout,
           control_group=cg.stdout.strip())
    return cat.stdout, cg.stdout.strip()


def simradio_setup(c, share, conf):
    """The simulated radio started, gale-rx's fixture written, and gale-rx's one drop-in installed, with
    daemon-reload. Nothing of it touches gale-key's unit. Returns the running SimRadio."""
    argv, ex = unit_argv(CONTROLLER_UNIT)
    rx = os.path.join(TREE, "tools", "gale_rx.py")
    if argv != ["/usr/bin/python3", "-I", rx, "run"]:
        raise CannotRun(f"{CONTROLLER_UNIT}'s ExecStart is not scripts/install.sh's (install.sh:1386): {ex[:300]}")
    if os.path.lexists(DROP_IN_DIR):
        raise CannotRun(f"{DROP_IN_DIR} is there already: this is not a fresh station image")
    kept0 = unit_show(CONTROLLER_UNIT, *RX_UNIT_KEPT)
    env0 = unit_show(CONTROLLER_UNIT, "Environment").get("Environment", "").split()
    unit_text = open(f"/etc/systemd/system/{CONTROLLER_UNIT}", encoding="utf-8").read()
    sim = SimRadio(share)
    c.note("the simulated radio started (the far side only: tests/test_gale_rx.py FakeFT897, as tests/rt_stand.py:637 "
           "starts it)", pid=sim.pid, pty=sim.pty, runner_sha256=sha256(os.path.join(share, SIM)))
    conf_text, left_out = simradio_fixture(sim.pty)
    exec_start = " ".join(argv[:3] + ["--test-fakes", "--private", FIXTURE, "run"])
    drop_in = ("# The late-controller test's one drop-in (core-route-simradio mode), the T1 stand's pattern\n"
               "# (tests/rt_stand.py:704-705: gale-rx with --test-fakes and --private; its env :692-694). The installed\n"
               "# gale_rx.py runs directly. Only ExecStart (reset, with --test-fakes before run) and Environment change.\n"
               "[Service]\nExecStart=\nExecStart=" + exec_start + "\n"
               + "".join(f"Environment={k}={v}\n" for k, v in FIXTURE_ENV))
    tmp = os.path.join(FIXTURE, "dropin.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(drop_in)
    sudo("install", "-d", "-m", "755", DROP_IN_DIR)
    sudo("install", "-m", "644", tmp, DROP_IN_FILE)
    os.remove(tmp)
    sudo("systemctl", "daemon-reload")
    c.note("run header: the simulated-radio fixture (core-route-simradio mode)",
           limits="a VM; a simulated radio (the far side of gale-rx only); gale-rx's identity checks partly off under "
                  "--test-fakes (tools/gale_rx.py:11117: a port refusal that starts with --test-fakes passes); no reboot "
                  "of the whole machine",
           closing_limits=CLOSING_LIMITS,
           drop_in_path=DROP_IN_FILE, drop_in=drop_in, fixture_dir=FIXTURE, fixture_conf=conf_text,
           installed_conf=RX_CONF_INSTALLED, installed_lines_left_out=left_out,
           fixture_keys={k: w for k, _v, w in FIXTURE_KEYS}, env_names=[k for k, _v in FIXTURE_ENV])
    wider_fixture_check(c, conf, conf_text)
    cat, _cg = rx_unit_log(c, "with the drop-in, before the late start")
    argv1, _ex1 = unit_argv(CONTROLLER_UNIT)
    kept1 = unit_show(CONTROLLER_UNIT, *RX_UNIT_KEPT)
    env1 = unit_show(CONTROLLER_UNIT, "Environment").get("Environment", "").split()
    added = [f"{k}={v}" for k, v in FIXTURE_ENV]
    c.check("gale-rx.service with the one drop-in: the installed gale_rx.py runs directly with --test-fakes and "
            "--private <fixture> before run, no guard; the unit file, User and every other unit setting unchanged, the "
            "environment only added to",
            argv1 == argv[:3] + ["--test-fakes", "--private", FIXTURE, "run"] and kept1 == kept0
            and sorted(env1) == sorted(env0 + added) and unit_text in cat and drop_in in cat
            and "rx_guard" not in cat,
            exec_before=argv, exec_after=argv1, kept_before=kept0, kept_after=kept1,
            env_names_before=[e.split("=", 1)[0] for e in env0], env_names_after=[e.split("=", 1)[0] for e in env1])
    return sim


def gale_key_identity(c):
    """Auditor condition 1 and limit 3: gale-key's /proc/<MainPID>/cmdline, the NAMES of its environ (never a value),
    and the sha256 of the installed gale_key.py."""
    pid = unit_show(GALE_KEY_UNIT, "MainPID").get("MainPID", "0")
    if not pid.isdigit() or pid == "0":
        raise CannotRun(f"{GALE_KEY_UNIT} has no MainPID")
    cmd = sudo("cat", f"/proc/{pid}/cmdline", check=False)
    env = sudo("cat", f"/proc/{pid}/environ", check=False)
    if cmd.returncode != 0 or env.returncode != 0:
        raise CannotRun(f"/proc/{pid}/cmdline or environ of gale-key cannot be read")
    argv = [a for a in cmd.stdout.split("\0") if a]
    names = sorted({e.split("=", 1)[0] for e in env.stdout.split("\0") if e})  # names only: values are dropped here
    key_sha = sha256(INSTALLED_KEY)
    c.note("gale-key's process", main_pid=pid, cmdline=argv, environ_names=names, installed_gale_key=INSTALLED_KEY,
           installed_gale_key_sha256=key_sha)
    c.check("gale-key runs the installed gale_key.py without --test-fakes and without GALE_KEY_TEST_CONTROLLER_CGROUP "
            "(/proc/<MainPID>/cmdline and environ names)",
            INSTALLED_KEY in argv and "--test-fakes" not in argv and "GALE_KEY_TEST_CONTROLLER_CGROUP" not in names,
            cmdline=argv, environ_names=names, installed_gale_key_sha256=key_sha)
    c.check("no name of gale-rx's fake environment reaches gale-key (no GALE_KEY_*, GALE_RX_* or FAKE_* name in its "
            "environ)", not [n for n in names if n.startswith(FAKE_ENV_PREFIXES)], environ_names=names)


def core_order():
    """The core's step_prepare of SIMRADIO_STEP: (reply or None, error name or None, accepted). Accepted means TAKEN: ok,
    a prepare id or gale-key's token, and the confirm shape of that step (kind "step" and step SIMRADIO_STEP, or kind
    SIMRADIO_STEP, with its typed answer: as tools/ldg_tune_walk.py open_tx_gate reads the core's step prepare)."""
    rep, err = None, None
    try:
        rep = ask_core({"cmd": "step_prepare", "step": SIMRADIO_STEP})
    except (OSError, ValueError) as e:
        err = type(e).__name__
    c_ = (rep or {}).get("confirm") if isinstance(rep, dict) else None
    shape = (isinstance(c_, dict) and bool(c_.get("phrase"))
             and ((c_.get("kind") == "step" and c_.get("step") == SIMRADIO_STEP) or c_.get("kind") == SIMRADIO_STEP))
    accepted = (isinstance(rep, dict) and rep.get("ok") is True and bool(rep.get("prepare_id") or rep.get("token"))
                and shape)
    return rep, err, accepted


def marker_state():
    """The dummy-load marker as gale-key reports it on its operator socket (public): the steps answer's dummy_load
    (ok, why, written, attested; age_s is left out, it grows) and the status's interlock.dummy_load (ok, why)."""
    steps = ask_unix(KEY_SOCK, {"cmd": "steps"})
    dl = steps.get("dummy_load") if isinstance(steps, dict) else None
    if not isinstance(dl, dict):
        raise CannotRun(f"gale-key's steps answer carries no dummy_load: {json.dumps(steps, default=str)[:300]}")
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    il = (st.get("interlock") or {}).get("dummy_load") if isinstance(st, dict) else None
    return {"steps_dummy_load": {k: dl.get(k) for k in ("ok", "why", "written", "attested")},
            "status_interlock_dummy_load": il}


def answer_note(c, when, rep, err, ev_from):
    """gale-key's whole answer to the core's order, as the core relays it, and every event gale-key logged in its
    journal from just before the order (a step prepare gale-key refuses writes no journal line: prepare(),
    tools/gale_key.py:2819-2822; a controller refusal writes ORDER-REFUSED: handle(), :3444)."""
    c.note(f"gale-key's whole answer, as the core relays it ({when})", show=True, reply=rep, core_error=err,
           gale_key_journal_since_order=[{"event": e, **f} for e, f in gale_key_events()[ev_from:]])


def shown_core(rep):
    return {k: (rep or {}).get(k) for k in ("ok", "reason", "error", "step", "prepare_id", "confirm", "exit")}


CONTROLLER_REFUSAL = "orders come from the station controller only"  # tools/gale_key.py handle, every such refusal
PASSED_CONTROLLER_LINE = "the order passed the controller check and was refused for: "
RED_RESTART_PREFIX = "red, after systemctl restart gale-key.service: "


def passed_controller(rep, at_order, before):
    """(words, passed): the reason of the core's refusal, and whether the order passed gale-key's controller check:
    gale-key's status said its control group resolved just before the order, gale-key logged no ORDER-REFUSED for it
    (it logs every controller refusal), and the reply is a refusal with words that are not the controller's."""
    words = reply_reason(rep)
    passed = (isinstance(rep, dict) and rep.get("ok") is False and words is not None
              and CONTROLLER_REFUSAL not in words and at_order == "resolved" and not new_refusals(before, 10))
    return words, passed


def rx_up():
    s = unit_show(CONTROLLER_UNIT, "ActiveState", "ControlGroup", "MainPID")
    return s.get("ActiveState") == "active" and bool(s.get("ControlGroup")) and s.get("MainPID") not in (None, "", "0")


def start_controller_late(c):
    """Auditor condition 2, for both late-start modes: systemctl cat gale-rx.service and its ControlGroup logged, the
    unit started with systemctl and waited for until it is active with a ControlGroup (its journal logged when it does
    not come up: a setup fault, never red or green), then both logged again. Returns (events0, n_before, rx0, main_cg,
    cg_after): gale-key's event and refusal counts just before the start, RX_IDENT after it, the MainPID's group, and
    the ControlGroup systemctl shows after the start."""
    rx_unit_log(c, "before the late start")
    events0 = len(gale_key_events())  # every event before this line was logged before gale-rx started
    n_before = len(refusals())
    sudo("systemctl", "start", CONTROLLER_UNIT)
    try:
        wait(f"{CONTROLLER_UNIT} active with a ControlGroup", rx_up, CONTROLLER_UP_S)
    except CannotRun:
        rx_unit_log(c, "did not come up")
        j = sudo("journalctl", "-u", CONTROLLER_UNIT, "-b", "-o", "cat", "--no-pager", "-n", "40", check=False)
        c.note("gale-rx.service's journal (it did not come up: a setup fault, never red or green)", tail=j.stdout[-3000:])
        raise
    rx0 = unit_show(CONTROLLER_UNIT, *RX_IDENT)
    main_cg = proc_cgroup(rx0.get("MainPID"))
    _cat, cg_after = rx_unit_log(c, "after the late start")
    return events0, n_before, rx0, main_cg, cg_after


def late_status(c, unit, old_red, events0, n_before):
    """Auditor condition 3 and third answer, for both late-start modes: LATE_STATUS_WAIT_S after the late start, with no
    order sent, gale-key's status. The whole why_not is logged; the controller's entry is matched on no_cgroup_why()'s
    exact words. old_red (the d90913f^ red): still unresolved, with exactly the old entry. Otherwise: resolved, no entry
    matches those words, no order refused meanwhile, and controller-found logged once since the start, before any order."""
    time.sleep(LATE_STATUS_WAIT_S)
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    why_all = st.get("why_not") or []
    ctl_why = [w for w in why_all if isinstance(w, str) and unit and unit in w]
    exact = no_cgroup_whys(unit) if unit else {}
    matched = {k: v for k, v in exact.items() if v in why_all}
    others = [w for w in why_all if w not in exact.values() and w not in ctl_why]
    sent_none = len(refusals()) == n_before  # no order refused meanwhile: gale-key's journal, late start to this read
    ev = gale_key_events()[events0:]
    c.note(f"{LATE_STATUS_WAIT_S:g} s status: the whole why_not (the entries but the controller's must match in red and "
           "green)", why_not=why_all, controller_entry_exact=sorted(matched), why_not_others=others,
           orders_refused_meanwhile=not sent_none, controller_cgroup=st.get("controller_cgroup"),
           events_since_start=[e for e, _f in ev])
    if not old_red:
        c.check(f"{LATE_STATUS_WAIT_S:g} s after gale-rx started, with no order sent: gale-key's status shows its control "
                "group resolved, and why_not carries no reason about the controller",
                st.get("controller_cgroup") == "resolved" and not ctl_why and not matched and sent_none,
                controller_cgroup=st.get("controller_cgroup"), why_not=why_all, controller_entry_exact=sorted(matched),
                orders_refused_meanwhile=not sent_none)
        c.check("gale-key logged controller-found after gale-rx started, before any order",
                [e for e, _f in ev].count("controller-found") == 1 and "order-refused" not in [e for e, _f in ev],
                events_since_start=[e for e, _f in ev])
    else:
        c.check(f"red: {LATE_STATUS_WAIT_S:g} s after gale-rx started, with no order sent: gale-key's status still shows "
                "its control group unresolved, why_not still gives the old reason",
                st.get("controller_cgroup") == "unresolved" and bool(ctl_why) and all(w in ctl_why[0] for w in OLD_WORDS)
                and list(matched) == ["d90913f^"] and ctl_why == [exact["d90913f^"]],
                controller_cgroup=st.get("controller_cgroup"), why_not=why_all, controller_entry_exact=sorted(matched),
                orders_refused_meanwhile=not sent_none)


def restart_gale_key(c):
    """Auditor condition 4 (the d90913f^ red): systemctl restart gale-key.service, wait for its status, log its new
    identity, its cmdline, environ names and gale_key.py sha256 again."""
    sudo("systemctl", "restart", GALE_KEY_UNIT)
    wait("gale-key answers status after its restart", lambda: ask_unix(KEY_SOCK, {"cmd": "status"}).get("ok") is True, 60)
    c.note("red: gale-key.service restarted", **unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts"))
    gale_key_identity(c)


def simradio_route(c, conf, unit, why, ident, last_key_ns, user_bad, sim, marker0):
    red = conf["mode"] == "red"
    gale_key_identity(c)

    # -- 4. gale-rx.service started late, with its drop-in (auditor condition 2) --
    events0, n_before, rx0, main_cg, cg_after = start_controller_late(c)
    c.check("gale-rx.service started with systemctl: active, with a control group, its MainPID in it",
            rx0.get("ActiveState") == "active" and bool(cg_after) and main_cg == cg_after,
            control_group=cg_after, main_pid_cgroup=main_cg)
    # -- auditor condition 3: wait, then gale-key's status with NO order sent --
    late_status(c, unit, red, events0, n_before)

    # -- the controller ready for the core: SIS open, the core's control group known --
    def controller_ready():
        s = ask_unix(RX_SOCK, {"cmd": "status"})
        sis_ = s.get("sis") or {}
        return s.get("ok") is True and sis_.get("why") == "" and bool(sis_.get("sockets"))
    try:
        wait("the controller up, with the core's control group known (status.sis)", controller_ready, CONTROLLER_UP_S)
    except CannotRun:
        try:
            s = ask_unix(RX_SOCK, {"cmd": "status"})
            c.note("the controller's status (not ready for the core: a setup fault, never red or green)",
                   ok=s.get("ok"), sis=s.get("sis"), no_radio=s.get("no_radio"), why_not=s.get("why_not"))
        except (OSError, ValueError) as e:
            c.note("the controller's status", error=type(e).__name__)
        raise

    # -- auditor condition 5: the core's order; accepted means a prepare id and gale-key's confirm phrase --
    n2 = len(refusals())
    ev2 = len(gale_key_events())
    at_order = ask_unix(KEY_SOCK, {"cmd": "status"}).get("controller_cgroup")  # a status, not an order
    rep, core_err, accepted = core_order()
    gk_refused = [] if accepted else new_refusals(n2, 10, contains=CONTROLLER_REFUSAL)
    answer_note(c, "red, the order after the late start" if red else "green, the order after the late start",
                rep, core_err, ev2)
    if red and not accepted:
        # Auditor, fifth answer, 1: red is only the controller's reason, matched on the old file's exact sentence.
        gk_refused = [x for x in gk_refused if all(w in str(x.get("reason")) for w in OLD_WORDS)
                      and x.get("reason") == old_refusal(unit)]
    if not accepted and not gk_refused:
        # Refused for another reason (nothing to clear, no PTT port, no SIS, the fixture ...), or not by gale-key for
        # the controller: the exact words are recorded. It is never counted as accepted, in green or red.
        words, passed = passed_controller(rep, at_order, n2)
        c.note("the core's step_prepare reply (refused, not for the controller's control group)", reply=shown_core(rep),
               error=core_err, controller_cgroup_at_order=at_order,
               gale_key_refusals=[x.get("reason") for x in refusals()[n2:]])
        if not red and words == NOTHING_TO_CLEAR and passed:
            # The auditor's verdict, item 1: gale-key took the order; the reply is exactly its NOTHING_TO_CLEAR, the status
            # was resolved just before the order, and gale-key's journal holds no ORDER-REFUSED for it (passed_controller).
            c.check(TAKEN_CHECK, True, reply=shown_core(rep), controller_cgroup_at_order=at_order,
                    gale_key_refusals=[x.get("reason") for x in refusals()[n2:]])
        elif not red and words is not None and CONTROLLER_REFUSAL not in words and rep.get("ok") is False:
            # Auditor, fifth answer, 1: green is only TAKEN; any other refusal in green is the named result
            # "refused for: <words>" and the run ends CANNOT RUN (shown to the auditor), never PASS. Whether it passed
            # the controller check (status resolved just before, no ORDER-REFUSED logged) is recorded beside it.
            c.result(REFUSED_FOR + words, reply=rep, passed_controller_check=passed,
                     controller_cgroup_at_order=at_order, gale_key_controller_refusals=[])
            c.cannot(SIMRADIO_PREFIX + "controller started: the core's order is accepted: not counted: "
                     + REFUSED_FOR + words)
        else:
            raise CannotRun("the core's order was not accepted and gale-key did not refuse it for the controller"
                            + (" with the old words" if red else "") + f": {json.dumps(shown_core(rep), default=str)}"
                            + (f" ({core_err})" if core_err else ""))
    else:
        c.check("controller started: the core's order is accepted (a prepare id and gale-key's confirm phrase), gale-key "
                "refused none", accepted and not new_refusals(n2, 0),
                reply=shown_core(rep), core_error=core_err, gale_key_refused=[x.get("reason") for x in gk_refused])
    if red and gk_refused:
        c.result(SIMRADIO_RED_LINE, reasons=[x.get("reason") for x in gk_refused], core_reply=shown_core(rep))
    now = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
    c.check("gale-key was not restarted before the core's order (MainPID, InvocationID, NRestarts)", now == ident,
            before=ident, after=now)

    if red:
        # -- auditor condition 4: restart the OLD gale-key; the same order must now be taken --
        restart_gale_key(c)
        n3 = len(refusals())
        ev3 = len(gale_key_events())
        at_order2 = ask_unix(KEY_SOCK, {"cmd": "status"}).get("controller_cgroup")
        rep2, err2, ok2 = core_order()
        if not ok2:
            new_refusals(n3, 10)  # lets a controller refusal reach the journal before the answer is logged
        answer_note(c, "red, after systemctl restart gale-key.service", rep2, err2, ev3)
        words2, passed2 = (None, False) if ok2 else passed_controller(rep2, at_order2, n3)
        if not ok2 and words2 is not None and CONTROLLER_REFUSAL not in words2:
            c.result(RED_RESTART_PREFIX + REFUSED_FOR + words2, reply=rep2, passed_controller_check=passed2,
                     controller_cgroup_at_order=at_order2)
        if not ok2 and words2 == NOTHING_TO_CLEAR and passed2:
            # The auditor's verdict, item 1: after the restart gale-key takes the order, with the same sentence as green.
            c.check(RED_RESTART_TAKEN_CHECK, True, reply=shown_core(rep2), controller_cgroup_at_order=at_order2,
                    gale_key_refusals=[x.get("reason") for x in refusals()[n3:]])
        else:
            c.check("red: after systemctl restart gale-key.service, the same order from the core is accepted (a prepare "
                    "id and gale-key's confirm phrase)", ok2 and not new_refusals(n3, 0),
                    reply=shown_core(rep2), core_error=err2, gale_key_refused=[x.get("reason") for x in refusals()[n3:]])

    # -- auditor condition 6: the other senders, AFTER gale-key found the controller --
    found_first()
    other_senders(c, unit, user_bad, found_name, lambda reason: PEER_WORDS in reason)

    # -- nothing keyed; the order is never confirmed (its act, the typed CLEAR, is never sent) --
    nothing_keyed(c, last_key_ns)
    # Auditor, fifth answer, 2: the order is never confirmed, so the dummy-load marker is as before the first order.
    marker1 = marker_state()
    c.note("the dummy-load marker at the end (gale-key's steps and status)", show=True, **marker1)
    c.check(SIMRADIO_MARKER_CHECK, marker0 is not None and marker1 == marker0, before=marker0, after=marker1)
    if c.cannots:
        return EXIT_CANNOT
    return EXIT_FAIL if c.failed else EXIT_PASS


def cgroup_v2_path_of(text):
    """The path of the one "0::" line of a /proc/<pid>/cgroup text, or None (as gale-key's cgroup_v2_path)."""
    got = [ln[3:] for ln in (text or "").split("\n") if ln.startswith("0::")]
    return got[0] if len(got) == 1 else None


def main():
    share = sys.argv[sys.argv.index("--share") + 1] if "--share" in sys.argv else "/mnt/share"
    c = Checks(os.path.join(share, "result.jsonl"))
    try:
        conf = json.load(open(os.path.join(share, "run.json"), encoding="utf-8"))
        sender = conf.get("sender", SENDER_CORE)
        if sender not in (SENDER_CORE, SENDER_CGROUP, SENDER_SIMRADIO):
            raise CannotRun(f"run.json names an unknown sender {sender!r}")
        if sender == SENDER_CGROUP:
            c.prefix = CGROUP_PREFIX
        if sender == SENDER_SIMRADIO:
            c.prefix = SIMRADIO_PREFIX
        c.hosts = read_hosts(share, conf["hosts"])
        c.secrets = [h["addr"] for h in c.hosts]
        return body(c, share, conf)
    except CannotRun as e:
        c.note("cannot run", reason=str(e))
        return EXIT_CANNOT
    except Exception as e:  # noqa: BLE001 - a driver error is never a pass
        c.note("cannot run", reason=f"{type(e).__name__}: {e}")  # an address in it is blanked by Checks._write
        return EXIT_CANNOT


if __name__ == "__main__":
    sys.exit(main())
