#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Station #148 on the real programs, in a throwaway VM: gale-key takes the order of a station controller
(gale-rx) that started after it, with no restart of gale-key.

  python3 -I integration/scripts/test_gale_key_late_controller_qemu.py --base IMAGE.qcow2 --work DIR [--red]
        [--red-ref REF] [--controller branch|installed] [--sender core-route|controller-cgroup|core-route-simradio]
        [--nbd /dev/nbdN]
        [--mem MB] [--smp N] [--keep-overlay]

IMAGE is a station as scripts/install.sh --guided leaves it (gale-rx.service, the user unit
appliance-core.service, no gale-key), with a shell on the serial console and a 9p mount tag "hostshare".
It is never written: the VM runs on DIR/overlay.qcow2 (qemu-img create -b IMAGE -F qcow2), and DIR holds
everything the run makes (overlay, share, console log, results). DIR must not exist yet.

Green (the default) installs this checkout's tools/gale_key.py (git HEAD); --red installs REF's
tools/gale_key.py instead (default d90913f^, the file before the repair of #148), and nothing else differs.
REF must be one the test has a red rule for (RED_CASES): d90913f^, or 1a59661^ with --sender controller-cgroup only.
Any other REF is CANNOT RUN.
That red file also lacks 9dbe3ec, a553bc0 and 093f115, which are off this path (the order of a late controller).
The green run passes (exit 0); the red run fails at "controller started: its next order is accepted"
(exit 1) and prints the named result line "RED: controller started, order still refused" when gale-key's
journal shows the refusal of that order. Exit 3: it could not run (a condition not met, the route missing,
no shell, a named host given as anything but NAME=ADDRESS): never a pass.

Steps, all on this host and on DIR only:
  1. FIXTURE, on the throwaway overlay only, never on IMAGE and never a change to a station: the overlay
     is attached read-write with qemu-nbd on one fixed, free /dev/nbdN (default /dev/nbd7), its root file
     system mounted under DIR, and one sudoers drop-in written, /etc/sudoers.d/90-lateproof-fixture,
     "USER ALL=(ALL) NOPASSWD: ALL" for the station user (checked with visudo), so the guest's
     sudo -n works with no password. The drop-in is written by a helper that walks the mounted tree one
     component at a time with O_NOFOLLOW from the mountpoint, so it cannot leave the mounted image, and
     USER is only text inside that file: no account of this host is granted anything, whatever the image's
     user is called. Then unmounted and disconnected; the device is checked free again (no pid, size 0)
     or the run is CANNOT RUN before the boot. This host needs sudo -n.
  2. The VM: qemu with -nodefaults and NO network device at all (-nic none), no sound device, no USB, no
     hostfwd or guestfwd, the serial console on DIR/serial.sock, and a 9p share DIR/share. The command line
     is checked against an allow list of options before it starts; anything else refuses the run.
  3. On the console: tools/, plans/ and scripts/ of git HEAD, the guest half
     (gale_key_late_controller_guest.py, beside this file) and, with --red, the old gale_key.py go in the
     share; the guest half runs and gives every check (its docstring lists them). The station hosts are
     named in MARSCOM_UNREACHABLE_HOSTS, from the test environment only, as space-separated NAME=ADDRESS
     with a literal IPv4 address, and must include har and gangleri. A bare name or a .local name is refused
     (exit 3): no name is ever resolved here, by any resolver (DNS, LLMNR, mDNS, /etc/hosts), so the test
     never asks anything about those hosts. The addresses go to the guest in DIR/share/hosts.addr only, which
     the guest deletes after reading and this half deletes again at the end; run.json, the result lines and
     all output carry the names only.
  4. The VM is powered off, and the overlay removed (unless --keep-overlay). The share keeps the records.

The image's identity goes in run.json: "qemu-img info --backing-chain" of IMAGE and of the overlay, and
the sha256 of IMAGE. The sha256 reads all of IMAGE (tens of GB at station size: minutes, at disk speed;
run under nice); the size is printed before it starts.

In the core-route and controller-cgroup modes the radio end is absent, not simulated: no radio, no sound device, gale-key holds no PTT port, and the
only order is the prepare of the PTT line's clear step, which keys nothing (the guest half says why that
is enough). Prints one line per check, then "test_gale_key_late_controller_qemu: PASS|FAIL|CANNOT RUN".

Three senders, chosen with --sender:
  core-route (the default): the order after the controller starts goes the core -> gale-rx -> gale-key, as above. On
     an image whose gale-rx runs with radio = none, gale-rx refuses every step from the core (step_peer_refusal,
     tools/gale_rx.py:5599-5603), so this mode ends CANNOT RUN there; it is kept as it is.
  controller-cgroup: the real installed gale-rx.service is started with systemctl and waited for until it is active
     with a ControlGroup. A sender process the test starts joins that running control group (as root in the VM, its
     pid written to /sys/fs/cgroup<ControlGroup>/cgroup.procs; gale-rx is not stopped, restarted or changed) and
     sends gale-key the order gale-rx builds (tools/gale_rx.py:6659) over gale-key's real socket. It never sends the
     act. Every check name starts "controller-cgroup mode: ", REQUIRED_CHECKS_CGROUP lists the ones a PASS needs, and
     the red result line is CGROUP_RED_LINE. The guest half's docstring gives the sequence.
     What this mode proves: gale-key's real lookup against the real systemd finds a controller unit
     (gale-rx.service) started after gale-key, with no restart of gale-key, and the check of who gives the order
     is no weaker: a plain process, a transient system unit and a user unit named gale-rx.service are still
     refused.
     What this mode does NOT prove: that gale-rx's own code sends the order (the sender is the test, in
     gale-rx.service's control group), nor the core -> gale-rx -> gale-key route, which needs a radio this VM
     cannot have without gale-rx's --test-fakes.
  The same two sentences go in run.json ("proves", "does_not_prove").
     The auditor's conditions, as the core-route-simradio mode meets them and with its helpers: C1, gale-key's
     /proc/<MainPID>/cmdline and environ NAMES are logged, with no --test-fakes and no GALE_KEY_* (nor GALE_RX_*, FAKE_*)
     name, and the installed gale_key.py's sha256; C2, "systemctl cat gale-rx.service" and "systemctl show -p
     ControlGroup --value gale-rx.service" before and after the late start; C3, 5 s after the late start, with no order
     sent, gale-key's status is resolved, no why_not entry equals no_cgroup_why()'s exact words, and controller-found is
     logged before any order (red: still unresolved, with exactly the old entry); C6, after gale-key found the
     controller, the other senders are each refused with exactly gale-key's peer refusal ("the peer does not run in
     gale-rx.service" as its cause). All are in REQUIRED_CHECKS_CGROUP.
     Red with d90913f^ (auditor condition 4): the order from the process in gale-rx.service's group is refused with the
     old words and CGROUP_RED_LINE is written; then systemctl restart gale-key.service, and the same order from the same
     sender must be accepted. A valid red has the RED line, nothing required missing, and exactly the two checks of that
     first order failed (the accept and gale-key's journal of the same refusal: CGROUP_RED_FAILS); else CANNOT RUN.
     Red with 1a59661^ (the auditor's verdict, item 2): 1a59661^:tools/gale_key.py:382-397 asks the system manager for
     gale-rx.service's ControlGroup and, when it names none (the system unit stopped), the user's manager, so a user unit
     named gale-rx.service becomes the controller; gale-key serves as the station user (scripts/install_gale_key.sh,
     User=$SUSER), so it reaches that user's manager. The run keeps the green expectations and must FAIL at
     "controller-cgroup mode: controller stopped: an order from a user unit named gale-rx.service is refused, gale-key
     stays unresolved", with the line "RED (1a59661): a user unit named gale-rx.service replaced the system controller".
     A valid red has that RED line, nothing required of a green run missing, and that check failed; the other checks
     that fail as a consequence are printed by name. Red and green differ only in tools/gale_key.py.
  core-route-simradio: the core -> gale-rx -> gale-key route, with the real installed gale-rx.service, the real core,
     the real gale-key and the real systemd, and ONE systemd drop-in for gale-rx, in the T1 stand's pattern
     (tests/rt_stand.py:704-705, :663-689, :692-694), which is how the accepted chain tests and the two-station stand
     get their simulated radio. The drop-in, /etc/systemd/system/gale-rx.service.d/90-lateproof-simradio.conf in the
     VM, resets ExecStart to the installed gale_rx.py with --test-fakes and --private FIXTURE before "run" (no
     rx_guard.py), and adds the stand's gale-rx env (GALE_RX_ASOUND, GALE_RX_AMIXER, FAKE_AMIXER_STATE, GALE_RX_ARECORD,
     GALE_RX_WORK, FAKE_ARECORD_STATE, FAKE_ARECORD_LOG). Nothing else in the unit changes. FIXTURE's gale-rx.conf is the
     installed one with its "radio = none" line left out (gale-rx reads radio from that file only), and the stand's
     keys cat-port (the simulator's pty), cat-baud, scu17-serial, audio-card, decode, decode-unit, mover-unit,
     schedule-host, schedule-path, store, terminal, min-free-gb, core-unit and core-port in place of any installed line
     of the same key. The installed file is not changed. The sockets stay the installed ones.
     THE WIDER FIXTURE (auditor, fourth answer; wider than the fixture accepted before): FIXTURE's gale-rx.conf also
     carries services-dir and radio-table, as tests/rt_stand.py:663 sets them. services-dir points at an UNCHANGED copy
     of tests/fixtures/test-services, radio-table at an unchanged copy of examples/plans/radios.json with plans/radios
     beside it (the table tests/rt_stand.py:563 and :611-613 use), all shipped in the tree. The sha256 of every file
     (from git HEAD) is in run.json "wider_fixture" and in the log, the guest checks its copies against that list, and
     the log names the two added conf lines (WIDER_CONF_LINES). Only gale-rx gets them; gale-key and the core stay as
     installed. Red and green use the same fixture. The simulated radio is
     the stand's FT-897D simulator (tests/test_gale_rx.py FakeFT897, started as tests/rt_stand.py:637 does), as its own
     process in the VM (gale_key_late_controller_simradio.py, beside this file). It is the far side only, writes no
     result and decides no check. gale-key gets no --test-fakes and no GALE_KEY_* name; its cmdline and environ names
     are checked. Red and green differ only in tools/gale_key.py. Every check name starts "core-route-simradio mode: ",
     and REQUIRED_CHECKS_SIMRADIO lists them (GREEN_ONLY_SIMRADIO and RED_ONLY_SIMRADIO are one mode's only). Green
     passes (exit 0). Red fails at the accept check (exit 1) only when it is a valid red: gale-key's status stays
     unresolved 5 s after the late start, the core's order is refused with the old words and SIMRADIO_RED_LINE is
     written, and after systemctl restart gale-key.service the same order is accepted. Anything else is CANNOT RUN.
     THE ORDER (auditor, fifth answer): the core's step_prepare of dummy_load_clear (the image's core is older than this
     tree's gale-rx and has no ptt_line_clear step). Green passes only when the order is TAKEN: ok, a prepare id or
     token, and the confirm shape of dummy_load_clear, OR (the auditor's verdict, sixth answer, item 1) when the reply
     is exactly "the dummy load is not confirmed: there is nothing to clear" (gale-key's NOTHING_TO_CLEAR,
     tools/gale_key.py:257), gale-key's status was resolved just before the order, and gale-key's journal shows no
     ORDER-REFUSED for it (SIMRADIO_TAKEN). The sentence ALSO exists in tools/gale_rx.py:2031; the red run shows the
     reply came from gale-key, because there the same order reached gale-key's journal. A valid red: the first order is
     refused with the old controller sentence, and after systemctl restart gale-key.service the reply is that same
     nothing-to-clear sentence (SIMRADIO_RED_RESTART_TAKEN) or an accept. Any other refusal in green is the named result
     "refused for: <exact words>" and the run ends CANNOT RUN, never PASS.
     CLOSING LIMITS (also the log header, SIMRADIO_CLOSING): the core is the image's: real, but older than the set's
     (sha256 4cac5cef..., no commit known); the radio is simulated and nothing was keyed; the order is a step that keys
     nothing, and a transmitting order meets the same controller check first (read in code,
     tools/gale_key.py:3438-3445, not run); no late start on a real station was run. Red counts only gale-key's refusal with the
     old file's exact sentence. gale-key's whole answer, as the core relays it, and its journal lines from the order
     on are logged in both; the dummy-load marker (gale-key's steps and status) is logged before the first order and at
     the end, and a required check says it is unchanged: the order is never confirmed. The results open with the
     identities of the core, gale-rx and gale-key (install record pins, source commits, path and sha256 of each), also
     in run.json "identities". The core-route and controller-cgroup modes keep the ptt_line_clear order. The guest half's docstring gives the sequence. Its limits: a VM, a
     simulated radio, gale-rx's identity checks partly off under --test-fakes (tools/gale_rx.py:11117), no reboot of
     the whole machine. Nothing transmits: no network device, no sound device and no USB in the VM, gale-key's PTT on
     a made-up serial, and the order never confirmed.
"""
import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
GUEST = os.path.join(HERE, "gale_key_late_controller_guest.py")
RED_REF = "d90913f^"  # the parent of "gale-key: find a station controller that starts after it (#148)"
# The red refs this test has a rule for, by the commit they name (run.json "red_case"). d90913f^: gale-key asks systemd
# for the controller's group only at its start. 1a59661^ (= d90913f's gale_key.py; only d90913f and 1a59661 change
# tools/gale_key.py between them): the late start is repaired, but controller_cgroup asks the system manager and then,
# when it names no group (the system unit stopped), the user's (1a59661^:tools/gale_key.py:382-397, the loop over
# (), ("--user",)), so a user unit named gale-rx.service becomes the controller. 1a59661 asks --user only when the system
# manager has no such unit (LoadState=not-found). Its red is defined for --sender controller-cgroup only.
RED_CASES = {"d90913f^": "d90913f", "1a59661^": "1a59661"}
REQUIRED_HOSTS = ("har", "gangleri")
HOSTS_FILE = "hosts.addr"  # the addresses, in the share, for the guest only; deleted after reading and again at the end
DROP_IN = "etc/sudoers.d/90-lateproof-fixture"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[=>()][0-9A-Za-z]?|\r")
TAG = "LP148"
EXIT_PASS, EXIT_FAIL, EXIT_CANNOT = 0, 1, 3


class CannotRun(Exception):
    pass


def say(text):
    print(f"test_gale_key_late_controller_qemu: {text}", flush=True)


class Interrupted(CannotRun):
    pass


_signalled = []


def _on_signal(signum, _frame):
    """SIGTERM and SIGHUP end the run like a condition not met: raised once, so every finally cleanup runs
    (hosts.addr removed, qemu stopped, the nbd device released); a later signal is ignored."""
    if _signalled:
        return
    _signalled.append(signum)
    raise Interrupted(f"the run was ended by signal {signal.Signals(signum).name}")


SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def hold_signals():
    return signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)


def release_signals(old):
    signal.pthread_sigmask(signal.SIG_SETMASK, old)


def sh(cmd, check=True, timeout=120, **kw):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, **kw)
    if check and r.returncode != 0:
        raise CannotRun(f"{' '.join(cmd)}: exit {r.returncode}: {r.stdout.decode(errors='replace')[-600:]}")
    return r


def git(*args):
    return sh(["git", "-C", REPO, *args]).stdout


# ---- 1. the fixture on the overlay ----------------------------------------------------------------

def nbd_name(dev):
    name = os.path.basename(dev)
    if not re.fullmatch(r"nbd\d+", name) or dev != f"/dev/{name}":
        raise CannotRun(f"--nbd {dev} is not /dev/nbdN")
    return name


def nbd_is_free(name):
    try:
        size = open(f"/sys/block/{name}/size").read().strip()
    except OSError:
        return False
    return not os.path.exists(f"/sys/block/{name}/pid") and size == "0"


def nbd_free(dev):
    name = nbd_name(dev)
    if not os.path.exists(f"/sys/block/{name}"):
        sh(["sudo", "-n", "modprobe", "nbd", "max_part=16"])
    if not nbd_is_free(name):
        raise CannotRun(f"{dev} is in use: give another --nbd")


def nbd_is_ours(dev, overlay):
    """After connect: the device's server is a qemu-nbd whose command line names this device and this overlay."""
    name = nbd_name(dev)
    t = time.monotonic()
    while time.monotonic() - t < 15:
        try:
            pid = int(open(f"/sys/block/{name}/pid").read())
            argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            size = open(f"/sys/block/{name}/size").read().strip()
        except (OSError, ValueError):
            time.sleep(0.5)
            continue
        args = [a.decode(errors="replace") for a in argv]
        if (args and os.path.basename(args[0]) == "qemu-nbd" and f"--connect={dev}" in args
                and os.path.realpath(overlay) in [os.path.realpath(a) for a in args[1:] if a and not a.startswith("-")]
                and size != "0"):
            return True
        time.sleep(0.5)
    return False


def nbd_pid_is_ours(dev, overlay, since):
    """True only when the device's server pid is the qemu-nbd this run started: its command line is exactly ours
    (name, --connect=dev, --format=qcow2, and this run's own overlay, a path no other job has) and it started at or
    after `since` (time.time() taken before our connect). Anything else, or anything unreadable, is not ours."""
    name = nbd_name(dev)
    try:
        pid = int(open(f"/sys/block/{name}/pid").read())
        argv = [a.decode(errors="replace") for a in open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0") if a]
        stat_f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        started = (float(stat_f[19]) / os.sysconf("SC_CLK_TCK")
                   + next(float(ln.split()[1]) for ln in open("/proc/stat") if ln.startswith("btime ")))
    except (OSError, ValueError, IndexError, StopIteration):
        return False
    return (len(argv) == 4 and os.path.basename(argv[0]) == "qemu-nbd"
            and argv[1:] == [f"--connect={dev}", "--format=qcow2", os.path.realpath(overlay)]
            and started >= since - 2.0)  # 2 s: the tick and btime round to whole seconds


def nbd_release(dev):
    """Disconnect and prove the device is free again: no pid, size 0. Otherwise CANNOT RUN, before any boot."""
    name = nbd_name(dev)
    sh(["sudo", "-n", "qemu-nbd", "--disconnect", dev], check=False)
    t = time.monotonic()
    while time.monotonic() - t < 15 and not nbd_is_free(name):
        time.sleep(0.5)
    if not nbd_is_free(name):
        raise CannotRun(f"{dev} is not free after qemu-nbd --disconnect (pid file or size left): the overlay may still "
                        "be attached; not booting")


def station_user(root):
    users = []
    for ln in open(inside(root, "etc", "passwd"), encoding="utf-8", errors="replace"):
        f = ln.rstrip("\n").split(":")
        if len(f) >= 7 and f[2].isdigit() and 1000 <= int(f[2]) < 60000 and f[5].startswith("/home/"):
            users.append((int(f[2]), f[0]))
    if not users:
        raise CannotRun("the image has no station user (uid 1000 and up, home under /home)")
    name = sorted(users)[0][1]
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", name):
        raise CannotRun("the image's station user has a name that is not a plain account name")
    return name


def inside(mnt, *parts):
    """The path mnt/parts, refused unless no component of it below the mountpoint is a symlink and its real path
    is under the mountpoint: the mounted image is not trusted, and an absolute link in it means this host's files."""
    top = os.path.realpath(mnt)
    path = mnt
    for part in parts:
        for piece in part.split("/"):
            path = os.path.join(path, piece)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue  # a component that is not there yet is no link
            if stat.S_ISLNK(st.st_mode):
                raise CannotRun(f"{path[len(mnt):]} in the mounted image is a symlink: not followed")
    real = os.path.realpath(path)
    if real != top and not real.startswith(top + os.sep):
        raise CannotRun(f"{path[len(mnt):]} in the mounted image leaves the mountpoint: refused")
    return path


# The one write into the image: run as root on a path below the mountpoint, each component opened with
# O_NOFOLLOW relative to the directory before it (a link anywhere fails the open, never followed), the file
# created with O_EXCL (nothing is overwritten) and O_NOFOLLOW. argv: mountpoint, relative path, text.
WRITE_HELPER = (
    "import os,sys\n"
    "mnt,rel,text=sys.argv[1:4]\n"
    "parts=rel.split('/')\n"
    "fd=os.open(mnt,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)\n"
    "for p in parts[:-1]:\n"
    "    nfd=os.open(p,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)\n"
    "    os.close(fd)\n"
    "    fd=nfd\n"
    "f=os.open(parts[-1],os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o440,dir_fd=fd)\n"
    "os.write(f,text.encode('ascii'))\n"
    "os.fchown(f,0,0)\n"
    "os.fchmod(f,0o440)\n"
    "os.fsync(f)\n"
    "os.close(f)\n")


def fixture(overlay, dev, work):
    """The sudoers drop-in, on the overlay only. Everything it attaches or mounts is undone in finally."""
    nbd_free(dev)
    mnt = os.path.join(work, "mnt")
    os.makedirs(mnt)
    connected = mounted = False
    try:
        since = time.time()
        sh(["sudo", "-n", "qemu-nbd", f"--connect={dev}", "--format=qcow2", os.path.realpath(overlay)])
        if not nbd_is_ours(dev, overlay):
            # Not confirmed ours. If the pid is our own qemu-nbd (exact command line, started after our connect),
            # it is ours to release: a hung or slow connect must not leave our overlay attached. Otherwise never
            # disconnect it, it may be another job's.
            connected = nbd_pid_is_ours(dev, overlay, since)
            raise CannotRun(f"{dev} is not served by our qemu-nbd on {overlay} after connect (another job took it?)")
        connected = True
        t = time.monotonic()
        while time.monotonic() - t < 15 and not [p for p in os.listdir("/dev") if p.startswith(os.path.basename(dev) + "p")]:
            time.sleep(0.5)
        parts = sorted(f"/dev/{p}" for p in os.listdir("/dev") if p.startswith(os.path.basename(dev) + "p"))
        for part in parts:
            fstype = sh(["sudo", "-n", "blkid", "-o", "value", "-s", "TYPE", part], check=False).stdout.decode().strip()
            if fstype not in ("ext4", "btrfs", "xfs"):
                continue
            sh(["sudo", "-n", "mount", "-o", "nosuid,nodev,noexec", part, mnt])
            mounted = True
            if sh(["findmnt", "-n", "-o", "SOURCE", "--mountpoint", mnt], check=False).stdout.decode().split("[")[0].strip() != part:
                raise CannotRun(f"{mnt} is not a mount of {part}")
            for sub in ("", "@"):
                root = os.path.join(mnt, sub) if sub else mnt
                if os.path.isdir(root) and not os.path.islink(root) and os.path.isdir(os.path.join(root, "etc", "sudoers.d")) \
                        and os.path.isfile(os.path.join(root, "etc", "passwd")):
                    drop = "/".join(x for x in (sub, DROP_IN) if x)
                    inside(mnt, *([sub] if sub else []), "etc", "sudoers.d")
                    user = station_user(root)
                    # USER is text in a file inside the image. Nothing here looks the name up on this host or
                    # touches this host's accounts, so an image user that is also called something on this host
                    # grants that host account nothing: the file exists only on the overlay.
                    text = (f"# The late-controller test's fixture (integration/scripts/test_gale_key_late_controller_qemu.py),\n"
                            f"# written into a throwaway overlay before its one boot: not a change to a station.\n"
                            f"{user} ALL=(ALL) NOPASSWD: ALL\n")
                    tmp = os.path.join(work, "sudoers.fixture")
                    with open(tmp, "w", encoding="ascii") as f:
                        f.write(text)
                    sh(["visudo", "-c", "-q", "-f", tmp])
                    target = inside(mnt, drop)  # refuses a link at any component of the target, and a way out
                    if os.path.lexists(target):
                        raise CannotRun(f"{drop} is in the image already: not a fresh station image")
                    sh(["sudo", "-n", "python3", "-I", "-c", WRITE_HELPER, mnt, drop, text])
                    return user, os.path.basename(part)
            sh(["sudo", "-n", "umount", mnt])
            mounted = False
        raise CannotRun(f"no root file system found on the overlay's partitions ({', '.join(parts) or 'none'})")
    finally:
        held = hold_signals()  # a TERM or HUP while unmounting waits until the cleanup is done
        try:
            if mounted:
                sh(["sudo", "-n", "umount", mnt], check=False)
            if connected:
                nbd_release(dev)
        finally:
            release_signals(held)


# ---- 2. the VM ---------------------------------------------------------------------------------------

def qemu_cmd(o, overlay, share, work):
    return ["qemu-system-x86_64", "-nodefaults", "-no-user-config", "-machine", "q35,accel=kvm", "-cpu", "host",
            "-smp", str(o.smp), "-m", str(o.mem), "-display", "none", "-vga", "std",
            "-drive", f"file={overlay},if=virtio,format=qcow2",
            "-virtfs", f"local,path={share},mount_tag=hostshare,security_model=none",
            "-nic", "none",
            "-serial", f"unix:{work}/serial.sock,server=on,wait=off",
            "-monitor", f"unix:{work}/mon.sock,server=on,wait=off",
            "-pidfile", f"{work}/qemu.pid", "-daemonize"]


def check_cmd(cmd, overlay, base, share, work):
    """The VM is closed: checked on the very command line that starts it, against an allow list. The test
    creates no -chardev and no -device; the one -serial is the console socket in DIR; the only -nic is none."""
    expect = {"-machine": "q35,accel=kvm", "-cpu": "host", "-display": "none", "-vga": "std",
              "-drive": f"file={overlay},if=virtio,format=qcow2",
              "-virtfs": f"local,path={share},mount_tag=hostshare,security_model=none",
              "-nic": "none",
              "-serial": f"unix:{work}/serial.sock,server=on,wait=off",
              "-monitor": f"unix:{work}/mon.sock,server=on,wait=off",
              "-pidfile": f"{work}/qemu.pid"}
    bad = []
    if cmd[:1] != ["qemu-system-x86_64"]:
        bad.append("not qemu-system-x86_64")
    seen, i = {}, 1
    while i < len(cmd):
        a = cmd[i]
        if a in ("-nodefaults", "-no-user-config", "-daemonize"):
            seen[a] = seen.get(a, 0) + 1
            i += 1
            continue
        if a in ("-smp", "-m"):
            ok = i + 1 < len(cmd) and cmd[i + 1].isdigit()
        elif a in expect:
            ok = i + 1 < len(cmd) and cmd[i + 1] == expect[a]
        else:
            bad.append(f"option {a} is not one the test uses")  # -net, -netdev, -device, -chardev, -usb*, -audio*, -soundhw ...
            i += 1
            continue
        if not ok:
            bad.append(f"{a} has a value the test does not use")
        seen[a] = seen.get(a, 0) + 1
        i += 2
    for a in list(expect) + ["-nodefaults", "-no-user-config", "-smp", "-m", "-daemonize"]:
        if seen.get(a, 0) != 1:
            bad.append(f"{a} appears {seen.get(a, 0)} times, not once")
    if re.search(r"guestfwd|hostfwd|netdev|audiodev|sound|usb|hda|ac97|sb16|virtio-net", " ".join(cmd), re.I):
        bad.append("a forward, network, sound or USB word on the command line")
    if os.path.realpath(overlay) == os.path.realpath(base):
        bad.append("a disk that is the base image")
    if bad:
        raise CannotRun("the VM would not be closed: " + "; ".join(bad))


class Console:
    def __init__(self, work):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.connect(os.path.join(work, "serial.sock"))
        self.s.settimeout(0.5)
        self.log = open(os.path.join(work, "console.log"), "ab")
        self.buf = b""

    def read(self):
        try:
            d = self.s.recv(65536)
        except socket.timeout:
            return b""
        if d:
            self.log.write(ANSI.sub(b"", d))
            self.log.flush()
            self.buf = (self.buf + ANSI.sub(b"", d))[-200000:]
        return d

    def send(self, text):
        self.s.sendall(text.encode())

    LOGIN_GRACE = 60  # s after a trailing "login: " for the image's autologin to bring up the shell

    def wait_shell(self, limit):
        """Until the shell answers the echo. A buffer ending in "login: " is a login prompt only when no shell
        answers within LOGIN_GRACE s of first seeing it: agetty's autologin prints "HOST login: " and then
        "USER (automatic login)" a moment later, and the shell comes up after that."""
        t = time.monotonic()
        login_seen = None
        while time.monotonic() - t < limit:
            self.buf = b""
            self.send(f'\x15echo {TAG}"_"RDY\r')
            u = time.monotonic()
            while time.monotonic() - u < 4:
                self.read()
                if f"{TAG}_RDY".encode() in self.buf:
                    time.sleep(0.5)
                    self.read()
                    return
                if re.search(rb"login: *$", self.buf):
                    if login_seen is None:
                        login_seen = time.monotonic()
                    if time.monotonic() - login_seen >= self.LOGIN_GRACE:
                        raise CannotRun(f"the serial console asks for a login and no shell came within {self.LOGIN_GRACE} s: "
                                        "this test needs the image's console shell")
            if login_seen is not None and time.monotonic() - login_seen >= self.LOGIN_GRACE:
                raise CannotRun(f"the serial console asked for a login and no shell came within {self.LOGIN_GRACE} s: "
                                "this test needs the image's console shell")
        raise CannotRun(f"no shell on the serial console within {limit} s")

    def command(self, cmd, name, limit):
        """Run one command line; its exit status."""
        self.buf = b""
        self.send(f'{cmd}; echo "{TAG}""_{name}" $?\r')
        t = time.monotonic()
        pat = re.compile(rf"{TAG}_{name} (\d+)".encode())
        while time.monotonic() - t < limit:
            self.read()
            m = pat.search(self.buf)
            if m:
                return int(m[1])
        raise CannotRun(f"{name}: no end within {limit} s")


def pid_alive(work):
    try:
        pid = int(open(os.path.join(work, "qemu.pid")).read())
    except (OSError, ValueError):
        return None
    return pid if os.path.exists(f"/proc/{pid}") else None


def power_off(con, work):
    if pid_alive(work) is None:
        return "not running"
    if con is not None:
        try:
            con.send("\x03\rsudo -n systemctl poweroff\r")
        except OSError:
            pass
        t = time.monotonic()
        while time.monotonic() - t < 120 and pid_alive(work):
            if con is not None:
                try:
                    con.read()
                except OSError:
                    con = None  # the console is gone: wait for the poweroff, then the monitor's quit
            time.sleep(1)
    if pid_alive(work):
        try:
            m = socket.socket(socket.AF_UNIX)
            m.settimeout(5)
            m.connect(os.path.join(work, "mon.sock"))
            try:
                m.recv(4096)  # the monitor's banner and prompt first: a quit sent before it can be lost
            except OSError:
                pass
            m.sendall(b"quit\n")
            time.sleep(1)
            m.close()
        except OSError:
            pass
        t = time.monotonic()
        while time.monotonic() - t < 15 and pid_alive(work):
            time.sleep(1)
    return "still running" if pid_alive(work) else "powered off"


# ---- the run ------------------------------------------------------------------------------------------

def parse_hosts(env):
    """MARSCOM_UNREACHABLE_HOSTS: space-separated NAME=ADDRESS, ADDRESS a literal IPv4 address. Nothing is resolved
    here, by any resolver. A bare name, a .local name, or an address that is not a routable-looking IPv4
    (loopback, unspecified, multicast) is refused. Only the names are ever printed: never the address."""
    if not env or not env.split():
        raise CannotRun("MARSCOM_UNREACHABLE_HOSTS is not set: give NAME=ADDRESS for " + " and ".join(REQUIRED_HOSTS)
                        + " in the test environment (no name is resolved by this test)")
    hosts = []
    for item in env.split():
        name, eq, addr = item.partition("=")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", name) or not eq:
            raise CannotRun("an entry of MARSCOM_UNREACHABLE_HOSTS is not NAME=ADDRESS (a bare name or a .local name is "
                            "refused: this test never resolves a station name)")
        try:
            ip = ipaddress.IPv4Address(addr)
        except ValueError:
            raise CannotRun(f"station host {name}: the address is not a literal IPv4 address (NAME=ADDRESS)") from None
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
            raise CannotRun(f"station host {name}: the address is loopback, unspecified or multicast")
        hosts.append({"name": name.lower(), "addr": str(ip)})
    names = [h["name"] for h in hosts]
    if len(set(names)) != len(names) or any(r not in names for r in REQUIRED_HOSTS):
        raise CannotRun("MARSCOM_UNREACHABLE_HOSTS must name " + " and ".join(REQUIRED_HOSTS) + ", each once")
    return hosts


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def wider_sha256():
    """{list name: {path relative to the source: sha256}} of the wider fixture's files, read from git HEAD (what is
    shipped). A single file is listed by its base name."""
    out = {}
    for name, src in WIDER_SOURCES:
        files = [f for f in git("ls-tree", "-r", "--name-only", "HEAD", "--", src).decode().split("\n") if f]
        if not files:
            raise CannotRun(f"{src} is not in git HEAD: the wider fixture cannot be shipped")
        out[name] = {(os.path.basename(f) if f == src else os.path.relpath(f, src)):
                     hashlib.sha256(git("show", f"HEAD:{f}")).hexdigest() for f in files}
    return out


def write_conf(share, conf):
    with open(os.path.join(share, "run.json"), "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=1)


def prepare(o, work, share):
    for exe in ("qemu-system-x86_64", "qemu-img", "qemu-nbd", "visudo", "git"):
        if shutil.which(exe) is None:
            raise CannotRun(f"{exe} is not installed on this host")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise CannotRun("/dev/kvm cannot be used")
    if sh(["sudo", "-n", "true"], check=False).returncode != 0:
        raise CannotRun("sudo -n does not work on this host (the fixture step needs it)")
    if not os.path.isfile(o.base):
        raise CannotRun(f"--base {o.base} is not a file")
    hosts = parse_hosts(os.environ.get("MARSCOM_UNREACHABLE_HOSTS"))
    size = os.path.getsize(o.base)
    say(f"the image's sha256 reads {size / 1e9:.1f} GB: it takes time")
    info_base = sh(["qemu-img", "info", "-U", "--backing-chain", o.base]).stdout.decode(errors="replace")
    base_sha = file_sha256(o.base)
    commit = git("rev-parse", "HEAD").decode().strip()
    with open(os.path.join(share, "tree.tar"), "wb") as f:
        f.write(git("archive", "--format=tar", "HEAD", "tools", "plans", "scripts",
                    *(SIMRADIO_TESTS if o.sender == SENDER_SIMRADIO else ())))
    if o.red:
        say(f"red case {o.red_case} (--red-ref {o.red_ref})")
        old = sh(["git", "-C", REPO, "show", f"{o.red_ref}:tools/gale_key.py"], check=False)
        if old.returncode != 0:
            raise CannotRun(f"{o.red_ref}:tools/gale_key.py is not in this clone's history: git fetch --deepen=50 origin")
        key = old.stdout
        with open(os.path.join(share, "gale_key_old.py"), "wb") as f:
            f.write(key)
    else:
        key = git("show", "HEAD:tools/gale_key.py")
    dirty = git("status", "--porcelain", "--", "tools", "plans", "scripts").decode().split("\n")
    shutil.copyfile(GUEST, os.path.join(share, os.path.basename(GUEST)))
    if o.sender == SENDER_SIMRADIO:
        shutil.copyfile(os.path.join(HERE, SIMRADIO), os.path.join(share, SIMRADIO))
    key_commit = sh(["git", "-C", REPO, "rev-parse", o.red_ref if o.red else "HEAD"], check=False).stdout.decode().strip()
    conf = {"mode": "red" if o.red else "green", "commit": commit, "red_ref": o.red_ref if o.red else None,
            "red_case": o.red_case, "gale_key_commit": key_commit or None,
            "gale_key_sha256": hashlib.sha256(key).hexdigest(), "controller": o.controller, "sender": o.sender,
            "hosts": [h["name"] for h in hosts],  # names only: the addresses are in HOSTS_FILE, for the guest
            "base_image": {"size_bytes": size, "sha256": base_sha, "qemu_img_info_backing_chain": info_base}}
    if o.sender == SENDER_CGROUP:
        conf["proves"] = CGROUP_PROVES
        conf["does_not_prove"] = CGROUP_NOT_PROVEN
    if o.sender == SENDER_SIMRADIO:
        conf["limits"] = SIMRADIO_LIMITS
        conf["drop_in"] = SIMRADIO_DROP_IN
        conf["simradio_sha256"] = file_sha256(os.path.join(HERE, SIMRADIO))
        conf["wider_fixture"] = wider_sha256()
        conf["wider_fixture_text"] = WIDER_FIXTURE
        conf["wider_conf_lines_added"] = list(WIDER_CONF_LINES)
        conf["closing_limits"] = SIMRADIO_CLOSING
    write_conf(share, conf)
    say(f"base image sha256 {base_sha}")
    say(f"mode {conf['mode']}{', sender ' + o.sender if o.sender != SENDER_CORE else ''}, commit {commit}, gale_key.py sha256 {conf['gale_key_sha256']} (commit {conf['gale_key_commit']}), controller {o.controller}"
        + (f", uncommitted changes under tools, plans or scripts not shipped: {len([d for d in dirty if d])}"
           if any(dirty) else ""))
    if o.sender == SENDER_SIMRADIO:
        say(f"core-route-simradio: limits: {SIMRADIO_LIMITS}")
        say(f"core-route-simradio: closing limits (auditor, sixth answer): {SIMRADIO_CLOSING}")
        say(f"core-route-simradio: gale-rx's one drop-in: {SIMRADIO_DROP_IN}; the simulated radio "
            f"{SIMRADIO} sha256 {conf['simradio_sha256']}; gale-key gets no --test-fakes and no GALE_KEY_* name")
        say(f"core-route-simradio: {WIDER_FIXTURE}")
        for ln in WIDER_CONF_LINES:
            say(f"core-route-simradio: wider fixture: conf line added to gale-rx's fixture conf: {ln}")
        for name, src in WIDER_SOURCES:
            for rel, digest in sorted(conf["wider_fixture"][name].items()):
                say(f"core-route-simradio: wider fixture: sha256 {digest}  {src if rel == os.path.basename(src) else src + '/' + rel}")
    return conf, hosts


def write_hosts(share, hosts):
    """hosts.addr, made 0600 (never wider, not even for an instant) and written as late as possible: after the
    fixture and the command line check, just before the VM boots. Removed in main's finally in every case."""
    fd = os.open(os.path.join(share, HOSTS_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        json.dump({h["name"]: h["addr"] for h in hosts}, f)


# The checks a PASS needs to have seen, by name: a guest that stopped early with exit 0 is never a pass.
REQUIRED_CHECKS = ("no network device: the guest's links are lo only",
                   "controller stopped: an order is refused with the status's reason",
                   "controller stopped: an order from a user unit named gale-rx.service is refused, gale-key stays unresolved",
                   "controller started: its next order is accepted",
                   "gale-key was not restarted (MainPID, InvocationID, NRestarts)",
                   "an order from a plain process is refused",
                   "controller started: gale-key logged controller-found after gale-rx started, before the accepted order's reply",
                   "nothing keyed")
GREEN_ONLY = ("controller started: gale-key logged controller-found after gale-rx started, before the accepted order's reply",)
# ^ the red file (d90913f^) has no controller-found event (tools/gale_key.py logs it from d90913f): not required in red
RED_LINE = "RED: controller started, order still refused"

# ---- the controller-cgroup mode (--sender controller-cgroup) ----
SENDER_CORE, SENDER_CGROUP = "core-route", "controller-cgroup"
CGROUP_PREFIX = "controller-cgroup mode: "  # before every check name of this mode (the guest half's Checks.prefix)
CGROUP_PROVES = ("gale-key's real lookup against the real systemd finds a controller unit (gale-rx.service) started after "
                 "gale-key, with no restart of gale-key, and the check of who gives the order is no weaker: a plain "
                 "process, a transient system unit and a user unit named gale-rx.service are still refused.")
CGROUP_NOT_PROVEN = ("that gale-rx's own code sends the order (the sender is the test, in gale-rx.service's control "
                     "group), nor the core -> gale-rx -> gale-key route, which needs a radio this VM cannot have without "
                     "gale-rx's --test-fakes.")
CGROUP_PEER_WORDS = "the peer does not run in gale-rx.service"
CGROUP_LATE_GREEN = ("5 s after gale-rx started, with no order sent: gale-key's status shows its control group resolved, "
                     "and why_not carries no reason about the controller",                                  # C3 (green)
                     "gale-key logged controller-found after gale-rx started, before any order")             # C3 (green)
CGROUP_LATE_RED = ("red: 5 s after gale-rx started, with no order sent: gale-key's status still shows its control group "
                   "unresolved, why_not still gives the old reason")                                          # C3 (red)
CGROUP_RESTART = CGROUP_PREFIX + ("red: after systemctl restart gale-key.service, the same order from the same sender in "
                                  "the running gale-rx.service's control group is accepted, with a confirm phrase, "
                                  "gale-key refused none")                                                     # C4 (red)
CGROUP_ACCEPT = CGROUP_PREFIX + ("a process in the running gale-rx.service's control group: its order is accepted, with a "
                                 "confirm phrase (the sender is the test, not gale-rx's code)")
CGROUP_REFUSED_NONE = CGROUP_PREFIX + "a process in the running gale-rx.service's control group: gale-key refused no order from it"
CGROUP_USER_UNIT = CGROUP_PREFIX + ("controller stopped: an order from a user unit named gale-rx.service is refused, "
                                    "gale-key stays unresolved")
REQUIRED_CHECKS_CGROUP = tuple(CGROUP_PREFIX + n for n in (
    "no network device: the guest's links are lo only",
    "the installed gale_key.py is the one this mode ships",                                  # C1 (sha256)
    "gale-key runs the installed gale_key.py without --test-fakes and without GALE_KEY_TEST_CONTROLLER_CGROUP "
    "(/proc/<MainPID>/cmdline and environ names)",                                          # C1
    "no name of gale-rx's fake environment reaches gale-key (no GALE_KEY_*, GALE_RX_* or FAKE_* name in its environ)",  # C1
    *CGROUP_LATE_GREEN, CGROUP_LATE_RED,                                                     # C3
    "after gale-key found the controller: an order from a plain process is refused, '" + CGROUP_PEER_WORDS + "'",  # C6
    "after gale-key found the controller: an order from a transient system unit is refused, '" + CGROUP_PEER_WORDS
    + "'",                                                                                   # C6
    "after gale-key found the controller: an order from a transient user unit named gale-rx.service is refused, '"
    + CGROUP_PEER_WORDS + "'",                                                               # C6
    "controller stopped: an order is refused with the status's reason",
    "controller stopped: an order from a user unit named gale-rx.service is refused, gale-key stays unresolved",
    "gale-rx.service started with systemctl: active, with a control group, its MainPID in it "
    "(the real installed unit, radio = none)",
    "the test's sender joined the running gale-rx.service's control group: /proc/<pid>/cgroup shows exactly "
    "its ControlGroup",
    "a process in the running gale-rx.service's control group: its order is accepted, with a confirm phrase "
    "(the sender is the test, not gale-rx's code)",
    "a process in the running gale-rx.service's control group: gale-key refused no order from it",
    "gale-key logged controller-found after gale-rx.service started, before the reply to the order from its "
    "control group",
    "gale-key was not restarted (MainPID, InvocationID, NRestarts)",
    "gale-rx.service was not stopped, restarted or altered by the sender's move (MainPID, InvocationID, NRestarts, "
    "ActiveState, ControlGroup; its MainPID still in its group)",
    "nothing keyed",
    "gale-key's journal has no key, held port, grant, step or marker event")) + (CGROUP_RESTART,)
# The C6 senders were "an order from <who> is refused" with the controller's unit in the reason; they are now the names
# above, asked only after gale-key found the controller, each refused with exactly gale-key's peer refusal (the guest's
# peer_refusal: CGROUP_PEER_WORDS as its cause).
GREEN_ONLY_CGROUP = (CGROUP_PREFIX + "gale-key logged controller-found after gale-rx.service started, before the reply "
                     "to the order from its control group",) + tuple(CGROUP_PREFIX + n for n in CGROUP_LATE_GREEN)
# ^ as GREEN_ONLY: the red file (d90913f^) has no controller-found event, and its status stays unresolved
RED_ONLY_CGROUP = (CGROUP_PREFIX + CGROUP_LATE_RED, CGROUP_RESTART)
# A valid d90913f^ red (auditor condition 4): the RED line, nothing required missing, and the failed checks exactly the
# accept of the order from gale-rx.service's group and its twin from gale-key's journal (both read the one refusal).
CGROUP_RED_FAILS = frozenset((CGROUP_ACCEPT, CGROUP_REFUSED_NONE))
# A valid 1a59661^ red: CGROUP_RED_LINE_1A, nothing required of a green run missing, and CGROUP_USER_UNIT failed. The
# run keeps the green expectations; the other checks that fail as a consequence are printed by name.
CGROUP_RED_LINE_1A = "RED (1a59661): a user unit named gale-rx.service replaced the system controller"
CGROUP_RED_LINE = ("RED (controller-cgroup mode): gale-rx.service started, the order from a process in its control group "
                   "still refused")
# ---- the core-route-simradio mode (--sender core-route-simradio) ----
# Each check name is the guest half's, with SIMRADIO_PREFIX; the auditor's condition each one serves is in the comment
# (C1-C6: the first answer; L1-L4: the limits of the second answer).
SENDER_SIMRADIO = "core-route-simradio"
SIMRADIO_PREFIX = "core-route-simradio mode: "
SIMRADIO = "gale_key_late_controller_simradio.py"  # the simulated radio's runner, beside this file (the far side only)
SIMRADIO_TESTS = ("tests/test_gale_rx.py", "tests/ft897_fake.py", "tests/rt_stand.py",  # read by their syntax tree only
                  "tests/fixtures/test-services", "examples/plans/radios.json")  # the wider fixture, copied unchanged
# The wider fixture (auditor, fourth answer): gale-rx's services-dir and radio-table, as tests/rt_stand.py:663 sets them,
# from unchanged copies of these shipped files (plans/radios is in the tree already). Every file's sha256, from git
# HEAD, goes in run.json "wider_fixture" and the log; the guest checks its copies against it.
WIDER_SOURCES = (("test_services_sha256", "tests/fixtures/test-services"),
                 ("radio_table_sha256", "examples/plans/radios.json"),
                 ("radio_files_sha256", "plans/radios"))
WIDER_CONF_LINES = ("services-dir = <fixture>/test-services/plans/services",
                    "radio-table = <fixture>/etc/radios.json")
WIDER_FIXTURE = ("the wider fixture (auditor, fourth answer; wider than the fixture accepted before): gale-rx's fixture "
                 "conf only also carries services-dir (an unchanged copy of tests/fixtures/test-services) and radio-table "
                 "(an unchanged copy of examples/plans/radios.json, with plans/radios beside it), as tests/rt_stand.py:663 "
                 "does; gale-key and the core stay as installed; the same fixture in red and green")
PASSED_CONTROLLER_LINE = "the order passed the controller check and was refused for: "  # the guest's named result line
REFUSED_FOR = "refused for: "  # the guest's named result of an order refused for words not the controller's (fifth answer)
IDENTITY_NOTE = "installed versions (after the install)"  # the guest's record of the core, gale-rx and gale-key
SIMRADIO_MARKER_CHECK = ("the dummy-load marker is unchanged: gale-key's steps dummy_load (ok, why, written, attested) and "
                         "status interlock.dummy_load at the end are as before the first order (the order never confirmed)")
SIMRADIO_LIMITS = ("a VM; a simulated radio (the far side of gale-rx only); gale-rx's identity checks partly off under "
                   "--test-fakes (tools/gale_rx.py:11117); no reboot of the whole machine")
SIMRADIO_DROP_IN = ("/etc/systemd/system/gale-rx.service.d/90-lateproof-simradio.conf: ExecStart reset to the installed "
                    "gale_rx.py with --test-fakes --private <fixture> before run, and the T1 stand's gale-rx env "
                    "(tests/rt_stand.py:692-694); nothing else in the unit")
_S = SIMRADIO_PREFIX
SIMRADIO_ACCEPT = _S + ("controller started: the core's order is accepted (a prepare id and gale-key's confirm phrase), "
                        "gale-key refused none")
SIMRADIO_RED_RESTART = _S + ("red: after systemctl restart gale-key.service, the same order from the core is accepted "
                             "(a prepare id and gale-key's confirm phrase)")
PEER_WORDS = "the peer does not run in gale-rx.service"
# The auditor's verdict (sixth answer), item 1: the expected result of the core's dummy_load_clear on this image. The
# sentence is gale-key's NOTHING_TO_CLEAR (tools/gale_key.py:257) and ALSO tools/gale_rx.py:2031; the red run shows the
# reply came from gale-key, because there the same order reached gale-key's journal.
NOTHING_TO_CLEAR = "the dummy load is not confirmed: there is nothing to clear"
SIMRADIO_TAKEN = _S + ("controller started: gale-key takes the core's order: the reply is exactly '" + NOTHING_TO_CLEAR
                       + "', gale-key's status resolved just before the order, no ORDER-REFUSED for it in gale-key's "
                       "journal")
SIMRADIO_RED_RESTART_TAKEN = _S + ("red: after systemctl restart gale-key.service, gale-key takes the same order from the "
                                   "core: the reply is exactly '" + NOTHING_TO_CLEAR + "', gale-key's status resolved just "
                                   "before the order, no ORDER-REFUSED for it in gale-key's journal")
SIMRADIO_CLOSING = ("the core is the image's: real, but older than the set's (sha256 4cac5cef..., no commit known); the "
                    "radio is simulated and nothing was keyed; the order is a step that keys nothing, and a transmitting "
                    "order meets the same controller check first (read in code, tools/gale_key.py:3438-3445, not run); no "
                    "late start on a real station was run; the reply sentence '" + NOTHING_TO_CLEAR + "' also exists in "
                    "tools/gale_rx.py:2031, and the red run shows the reply came from gale-key, because there the same "
                    "order reached gale-key's journal")
REQUIRED_CHECKS_SIMRADIO = tuple([_S + n for n in (
    "no network device: the guest's links are lo only",                                      # safety
    "the installed gale_key.py is the one this mode ships",                                  # C1, L4 (sha256)
    "gale-rx.service with the one drop-in: the installed gale_rx.py runs directly with --test-fakes and --private "
    "<fixture> before run, no guard; the unit file, User and every other unit setting unchanged, the environment only "
    "added to",                                                                              # C2, L1, L2
    "controller stopped: an order is refused with the status's reason",                     # kept (before the start)
    "controller stopped: an order from a user unit named gale-rx.service is refused, gale-key stays unresolved",  # kept
    "gale-key runs the installed gale_key.py without --test-fakes and without GALE_KEY_TEST_CONTROLLER_CGROUP "
    "(/proc/<MainPID>/cmdline and environ names)",                                          # C1
    "no name of gale-rx's fake environment reaches gale-key (no GALE_KEY_*, GALE_RX_* or FAKE_* name in its environ)",  # L3
    "gale-rx.service started with systemctl: active, with a control group, its MainPID in it",  # C2
    "5 s after gale-rx started, with no order sent: gale-key's status shows its control group resolved, and why_not "
    "carries no reason about the controller",                                                # C3 (green)
    "gale-key logged controller-found after gale-rx started, before any order",              # C3 (green)
    "red: 5 s after gale-rx started, with no order sent: gale-key's status still shows its control group unresolved, "
    "why_not still gives the old reason",                                                    # C4 (red)
    "gale-key was not restarted before the core's order (MainPID, InvocationID, NRestarts)",  # C3, C4
    "after gale-key found the controller: an order from a plain process is refused, '" + PEER_WORDS + "'",  # C6
    "after gale-key found the controller: an order from a transient system unit is refused, '" + PEER_WORDS + "'",  # C6
    "after gale-key found the controller: an order from a transient user unit named gale-rx.service is refused, '"
    + PEER_WORDS + "'",                                                                      # C6
    "nothing keyed",                                                                         # C5
    "gale-key's journal has no key, held port, grant, step or marker event",                 # C5
    "the wider fixture: gale-rx's services-dir and radio-table are unchanged copies of the shipped "
    "tests/fixtures/test-services and of the radio table tests/rt_stand.py uses (every sha256 as run.json lists "
    "it), and its fixture conf carries exactly those two added lines",                       # fourth answer, 1-4
    SIMRADIO_MARKER_CHECK)])                                                                 # fifth answer, 2
# One name of each pair must be there (the sixth answer's expected result, or the accept as before); the second pair is
# a red run's only. C5; C4 (red).
ANY_OF = {SENDER_SIMRADIO: (((SIMRADIO_ACCEPT, SIMRADIO_TAKEN), False),
                            ((SIMRADIO_RED_RESTART, SIMRADIO_RED_RESTART_TAKEN), True))}
GREEN_ONLY_SIMRADIO = (_S + "5 s after gale-rx started, with no order sent: gale-key's status shows its control group "
                       "resolved, and why_not carries no reason about the controller",
                       _S + "gale-key logged controller-found after gale-rx started, before any order")
RED_ONLY_SIMRADIO = (_S + "red: 5 s after gale-rx started, with no order sent: gale-key's status still shows its control "
                     "group unresolved, why_not still gives the old reason",)
SIMRADIO_RED_LINE = ("RED (core-route-simradio mode): gale-rx.service started, gale-key's status stays unresolved and "
                     "the core's order is refused with the old words")
MODES = {SENDER_CORE: (REQUIRED_CHECKS, GREEN_ONLY, RED_LINE),
         SENDER_CGROUP: (REQUIRED_CHECKS_CGROUP, GREEN_ONLY_CGROUP, CGROUP_RED_LINE),
         SENDER_SIMRADIO: (REQUIRED_CHECKS_SIMRADIO, GREEN_ONLY_SIMRADIO, SIMRADIO_RED_LINE)}
RED_ONLY = {SENDER_SIMRADIO: RED_ONLY_SIMRADIO, SENDER_CGROUP: RED_ONLY_CGROUP}  # checks only a red run records: not required in green


def names_seen(share):
    """The check names the guest recorded as passed."""
    out = set()
    path = os.path.join(share, "result.jsonl")
    for ln in open(path, encoding="utf-8") if os.path.exists(path) else []:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if "check" in r and r.get("pass"):
            out.add(r["check"])
    return out


def doc_states_cgroup_scope():
    """The docstring carries the two sentences run.json carries, word for word (spacing aside)."""
    flat = " ".join(__doc__.split())
    return CGROUP_PROVES in flat and CGROUP_NOT_PROVEN in flat


def identities(share):
    """The header of the results: the core, gale-rx and gale-key as the guest found them installed (the install record's
    pins, each source checkout's commit, each program's path and sha256), then every note the guest marks to show (gale-key's
    whole answers, the dummy-load marker). The identities go into run.json too ("identities")."""
    path = os.path.join(share, "result.jsonl")
    shown, ident = [], None
    for ln in open(path, encoding="utf-8") if os.path.exists(path) else []:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("note") == IDENTITY_NOTE:
            ident = r
        if r.get("show"):
            shown.append(r)
    conf_path = os.path.join(share, "run.json")
    try:
        conf = json.load(open(conf_path, encoding="utf-8"))
    except (OSError, ValueError):
        conf = None
    if ident is None:
        say("identity: CANNOT: the guest recorded no installed versions")
    else:
        ids = {"core": {"path": ident.get("core"), "sha256": ident.get("core_sha256"),
                        "execstart": ident.get("core_execstart")},
               "gale-rx": {"path": ident.get("gale_rx"), "sha256": ident.get("gale_rx_sha256"),
                           "execstart": ident.get("gale_rx_execstart")},
               "gale-key": {"path": ident.get("gale_key"), "sha256": ident.get("gale_key_sha256"),
                            "commit": (conf or {}).get("gale_key_commit")},
               "install_record_pins": ident.get("install_record_pins"), "source_heads": ident.get("source_heads")}
        for name in ("core", "gale-rx", "gale-key"):
            say(f"identity: {name}: " + json.dumps(ids[name], sort_keys=True))
        say("identity: install record pins: " + json.dumps(ids["install_record_pins"]))
        say("identity: source checkouts' commits: " + json.dumps(ids["source_heads"], sort_keys=True))
        if conf is not None:
            conf["identities"] = ids
            write_conf(share, conf)
    for r in shown:
        if r.get("note") != IDENTITY_NOTE:
            say(f"note: {r.get('note')}: " + json.dumps({k: v for k, v in r.items() if k not in ("note", "show")},
                                                        sort_keys=True, default=str))


def report(share, red_mode=False, sender=SENDER_CORE, red_case=None):
    required, green_only, red_line = MODES[sender]
    red_only = RED_ONLY.get(sender, ())
    # The 1a59661 red keeps the green expectations (its own RED line): a green run's required checks, no red-only one.
    expect_green = not red_mode or red_case == "1a59661"
    if red_mode and red_case == "1a59661":
        red_line = CGROUP_RED_LINE_1A
    checks = failed = 0
    cannot = None
    red = False
    names = set()
    failed_names = set()
    passed_other = []  # the guest's named result lines: the order refused for words not the controller's
    path = os.path.join(share, "result.jsonl")
    identities(share)
    for ln in open(path, encoding="utf-8") if os.path.exists(path) else []:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if "check" in r:
            checks += 1
            failed += not r["pass"]
            names.add(r["check"])
            if not r["pass"]:
                failed_names.add(r["check"])
            say(f"{'PASS' if r['pass'] else 'FAIL'} {r['check']}")
        elif r.get("result") == red_line:
            red = True
            say(red_line)
        elif REFUSED_FOR in str(r.get("result")):
            passed_other.append(r["result"])
            say(f"result: {r['result']}")
        elif r.get("note") == "cannot run":
            cannot = cannot or r.get("reason")
    missing = [n for n in required if n not in names and not (not expect_green and n in green_only)
               and not (expect_green and n in red_only)]
    for group, red_only_group in ANY_OF.get(sender, ()):
        if (not red_only_group or not expect_green) and not any(n in names for n in group):
            missing.append(" or ".join(group))
    return checks, failed, cannot, red, missing, failed_names, passed_other


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True, help="the station image (qcow2); never written")
    ap.add_argument("--work", required=True, help="a new directory for this run")
    ap.add_argument("--red", action="store_true", help="install the gale_key.py of --red-ref instead")
    ap.add_argument("--red-ref", default=RED_REF)
    ap.add_argument("--controller", choices=("branch", "installed"), default="branch",
                    help="branch: this checkout's controller files, placed as scripts/install.sh does (default)")
    ap.add_argument("--sender", choices=(SENDER_CORE, SENDER_CGROUP, SENDER_SIMRADIO), default=SENDER_CORE,
                    help="core-route: the core -> gale-rx -> gale-key route (default); controller-cgroup: a process the "
                         "test moves into the running gale-rx.service's control group sends the order; "
                         "core-route-simradio: the core -> gale-rx -> gale-key route with gale-rx's one drop-in "
                         "(--test-fakes, a fixture conf, the T1 stand's simulated radio; see above)")
    ap.add_argument("--nbd", default="/dev/nbd7", help="the fixed nbd device of the fixture step; must be free")
    ap.add_argument("--mem", type=int, default=4096)
    ap.add_argument("--smp", type=int, default=2)
    ap.add_argument("--boot-timeout", type=int, default=300)
    ap.add_argument("--keep-overlay", action="store_true")
    o = ap.parse_args(argv)
    o.red_case = None
    if o.red:
        got = sh(["git", "-C", REPO, "rev-parse", "--verify", "-q", o.red_ref + "^{commit}"], check=False).stdout.decode().strip()
        for ref, case in RED_CASES.items():
            if got and sh(["git", "-C", REPO, "rev-parse", "--verify", "-q", ref + "^{commit}"],
                          check=False).stdout.decode().strip() == got:
                o.red_case = case
        if o.red_case is None:
            say(f"CANNOT RUN: --red-ref {o.red_ref} names no red this test has a rule for ({', '.join(RED_CASES)})")
            return EXIT_CANNOT
        if o.red_case == "1a59661" and o.sender != SENDER_CGROUP:
            say("CANNOT RUN: the 1a59661 red is defined for --sender controller-cgroup only")
            return EXIT_CANNOT
    if o.sender == SENDER_CGROUP and not doc_states_cgroup_scope():
        say("CANNOT RUN: the docstring does not carry the controller-cgroup mode's two sentences that run.json carries")
        return EXIT_CANNOT
    o.base = os.path.realpath(o.base)
    work = os.path.realpath(o.work)
    if os.path.exists(work):
        say(f"CANNOT RUN: --work {work} exists: give a new directory")
        return EXIT_CANNOT
    if work == os.path.dirname(o.base) or work.startswith(os.path.dirname(o.base) + os.sep):
        say("CANNOT RUN: --work is inside the image's directory: keep the run apart from it")
        return EXIT_CANNOT
    share, overlay = os.path.join(work, "share"), os.path.join(work, "overlay.qcow2")
    # The share is 0700: only this host user (qemu's user, the owner of every file in it) can enter it. 9p
    # with security_model=none has the guest's operations done by qemu as that user, with the modes and owner the
    # host shows, so 0700 is the tightest mode the share can have and still serve the guest (which writes
    # result.jsonl there): the guest is asked only for what this user is. NOT DETERMINABLE without a boot: if the
    # guest's station user is not uid-equal to this host user and the mount checks modes on the guest side, the
    # guest cannot read the share and the run ends CANNOT RUN (never a pass); then the mode must be widened.
    os.makedirs(share, mode=0o700)
    os.chmod(share, 0o700)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGHUP, _on_signal)
    con, code, t0 = None, EXIT_CANNOT, time.monotonic()
    try:
        conf, hosts = prepare(o, work, share)
        sh(["qemu-img", "create", "-q", "-f", "qcow2", "-b", o.base, "-F", "qcow2", overlay])
        conf["overlay_qemu_img_info"] = sh(["qemu-img", "info", "-U", "--backing-chain", overlay]).stdout.decode(errors="replace")
        write_conf(share, conf)
        user, part = fixture(overlay, o.nbd, work)
        say(f"fixture: sudoers drop-in for {user} on the overlay's {part} (throwaway overlay only)")
        cmd = qemu_cmd(o, overlay, share, work)
        check_cmd(cmd, overlay, o.base, share, work)
        write_hosts(share, hosts)  # last thing before the boot
        sh(cmd)
        say(f"VM started ({o.mem} MB, {o.smp} CPUs); waiting for the console shell")
        con = Console(work)
        con.wait_shell(o.boot_timeout)
        say(f"shell after {time.monotonic() - t0:.0f} s")
        if con.command("mountpoint -q /mnt/share || { sudo -n mkdir -p /mnt/share && sudo -n mount -t 9p "
                       "-o trans=virtio,version=9p2000.L hostshare /mnt/share; }", "MNT", 60) != 0:
            raise CannotRun("the share did not mount in the guest")
        guest = "/mnt/share/" + os.path.basename(GUEST)
        code = con.command(f"python3 -I {guest} --share /mnt/share 2>/mnt/share/guest.stderr", "END", 900)
        if code not in (EXIT_PASS, EXIT_FAIL, EXIT_CANNOT):
            code = EXIT_CANNOT
    except CannotRun as e:
        say(f"CANNOT RUN: {e}")
        code = EXIT_CANNOT
    except OSError as e:
        # The serial console or the share failed (e.g. the console connection reset during the boot): the test's
        # own plumbing, never a check. CANNOT RUN (exit 3), and the VM is still powered off below.
        say(f"CANNOT RUN: {type(e).__name__}: {e}")
        code = EXIT_CANNOT
    finally:
        hold_signals()  # the cleanup below runs whole; a signal that came meanwhile is never delivered
        try:
            os.remove(os.path.join(share, HOSTS_FILE))  # the guest deleted it after reading; never left behind
        except OSError:
            pass
        state = power_off(con, work)
        say(f"VM {state}")
        if state == "still running":
            code = EXIT_CANNOT
        if os.path.exists(overlay) and not o.keep_overlay and state != "still running":
            os.remove(overlay)
    checks, failed, cannot, red, missing, failed_names, passed_other = report(share, o.red, o.sender, o.red_case)
    if cannot:
        say(f"CANNOT RUN: {cannot}")
        code = EXIT_CANNOT
    if passed_other and not o.red and code == EXIT_PASS:
        # The order was refused for another, named reason: never a pass until the auditor counts those words.
        say("CANNOT RUN: awaiting the auditor's word on: " + "; ".join(passed_other))
        code = EXIT_CANNOT
    if code == EXIT_PASS and missing:
        say("CANNOT RUN: the guest's record lacks required checks: " + "; ".join(missing))
        code = EXIT_CANNOT
    if o.red and red and code == EXIT_FAIL and o.sender == SENDER_CORE:
        say("red run: gale-key's journal shows the refusal of the controller's order; the exit is 1 at the accept check"
            if o.sender == SENDER_CORE else
            "red run: gale-key's journal shows the refusal of the order from gale-rx.service's control group; the exit is 1 "
            "at the accept check")
    if code == EXIT_PASS and (failed or not checks):
        code = EXIT_FAIL if failed else EXIT_CANNOT
    if code == EXIT_FAIL and not failed:
        code = EXIT_CANNOT
    if o.sender == SENDER_SIMRADIO and o.red and code == EXIT_FAIL:
        # A valid red (auditor condition 4): the RED line, every required check of a red run present, and the one failed
        # check the green accept check. If the accept after the restart of the old gale-key failed or is missing, or
        # anything else failed, the red could come from something else in the setup: never a valid red.
        if red and not missing and failed_names == {SIMRADIO_ACCEPT}:
            say("red run: gale-key's status stayed unresolved and the core's order was refused with the old words; after "
                "systemctl restart gale-key.service gale-key took the same order"
                + (" (the reply exactly '" + NOTHING_TO_CLEAR + "')" if SIMRADIO_RED_RESTART_TAKEN in names_seen(share)
                   else " (accepted)") + "; the exit is 1 at the accept check")
        else:
            say("CANNOT RUN: not a valid red: " + ("no RED line; " if not red else "")
                + (f"missing: {'; '.join(missing)}; " if missing else "")
                + f"failed: {'; '.join(sorted(failed_names)) or 'none'}")
            code = EXIT_CANNOT
    if o.sender == SENDER_CGROUP and o.red and code == EXIT_FAIL:
        if o.red_case == "d90913f":
            # A valid red (auditor condition 4): the RED line, nothing required missing, and the failed checks exactly
            # CGROUP_RED_FAILS; the accept after the restart of the old gale-key is required, so it passed.
            valid = red and not missing and failed_names == CGROUP_RED_FAILS
            ok_text = ("red run: the order from gale-rx.service's control group was refused with the old words; after "
                       "systemctl restart gale-key.service the same order from the same sender was accepted; the exit is "
                       "1 at the accept check")
        else:
            # A valid 1a59661 red: its RED line, nothing required of a green run missing, and the user-unit check failed.
            valid = red and not missing and CGROUP_USER_UNIT in failed_names
            ok_text = ("red run (1a59661): the user unit named gale-rx.service was taken for the controller; the exit is 1 "
                       "at the user-unit check; failed as a consequence: "
                       + ("; ".join(sorted(failed_names - {CGROUP_USER_UNIT})) or "none"))
        if valid:
            say(ok_text)
        else:
            say("CANNOT RUN: not a valid red: " + ("no RED line; " if not red else "")
                + (f"missing: {'; '.join(missing)}; " if missing else "")
                + f"failed: {'; '.join(sorted(failed_names)) or 'none'}")
            code = EXIT_CANNOT
    word = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_CANNOT: "CANNOT RUN"}[code]
    say(f"{word} ({checks} checks, {failed} failed, {time.monotonic() - t0:.0f} s; records in {share})")
    return code


if __name__ == "__main__":
    sys.exit(main())
