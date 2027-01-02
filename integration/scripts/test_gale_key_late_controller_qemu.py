#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Station #148 on the real programs, in a throwaway VM: gale-key takes the order of a station controller
(gale-rx) that started after it, with no restart of gale-key.

  python3 -I integration/scripts/test_gale_key_late_controller_qemu.py --base IMAGE.qcow2 --work DIR [--red]
        [--red-ref REF] [--controller branch|installed] [--nbd /dev/nbdN] [--mem MB] [--smp N] [--keep-overlay]

IMAGE is a station as scripts/install.sh --guided leaves it (gale-rx.service, the user unit
appliance-core.service, no gale-key), with a shell on the serial console and a 9p mount tag "hostshare".
It is never written: the VM runs on DIR/overlay.qcow2 (qemu-img create -b IMAGE -F qcow2), and DIR holds
everything the run makes (overlay, share, console log, results). DIR must not exist yet.

Green (the default) installs this checkout's tools/gale_key.py (git HEAD); --red installs REF's
tools/gale_key.py instead (default d90913f^, the file before the repair of #148), and nothing else differs.
The green run passes (exit 0); the red run fails at "controller started: its next order is accepted"
(exit 1). Exit 3: it could not run (a condition not met, the route missing, no shell): never a pass.

Steps, all on this host and on DIR only:
  1. FIXTURE, on the throwaway overlay only, never on IMAGE and never a change to a station: the overlay
     is attached read-write with qemu-nbd on one fixed, free /dev/nbdN (default /dev/nbd7), its root file
     system mounted under DIR, and one sudoers drop-in written, /etc/sudoers.d/90-lateproof-fixture,
     "USER ALL=(ALL) NOPASSWD: ALL" for the station user (checked with visudo), so the guest's
     sudo -n works with no password. Then unmounted and disconnected. This host needs sudo -n.
  2. The VM: qemu with -nodefaults, no sound device, no USB, one NIC on QEMU user-mode networking with
     restrict=on and no hostfwd (nothing leaves QEMU), the serial console on DIR/serial.sock, and a 9p share
     DIR/share. The command line is checked for all of that before it starts.
  3. On the console: tools/, plans/ and scripts/ of git HEAD, the guest half
     (gale_key_late_controller_guest.py, beside this file) and, with --red, the old gale_key.py go in the
     share; the guest half runs and gives every check (its docstring lists them). The station hosts named
     in MARSCOM_UNREACHABLE_HOSTS (default "har gangleri"; an entry may be NAME=ADDRESS, from the test
     environment) are resolved here by unicast DNS or /etc/hosts (a .local name is refused: over mDNS the
     host itself answers) and handed to the guest, which must fail to reach each; no address is written to
     the repo or to the output.
  4. The VM is powered off, and the overlay removed (unless --keep-overlay). The share keeps the records.

The radio end is absent, not simulated: no radio, no sound device, gale-key holds no PTT port, and the
only order is the prepare of the PTT line's clear step, which keys nothing (the guest half says why that
is enough). Prints one line per check, then "test_gale_key_late_controller_qemu: PASS|FAIL|CANNOT RUN".
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
GUEST = os.path.join(HERE, "gale_key_late_controller_guest.py")
RED_REF = "d90913f^"  # the parent of "gale-key: find a station controller that starts after it (#148)"
DEFAULT_HOSTS = "har gangleri"
DROP_IN = "etc/sudoers.d/90-lateproof-fixture"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[=>()][0-9A-Za-z]?|\r")
TAG = "LP148"
EXIT_PASS, EXIT_FAIL, EXIT_CANNOT = 0, 1, 3


class CannotRun(Exception):
    pass


def say(text):
    print(f"test_gale_key_late_controller_qemu: {text}", flush=True)


def sh(cmd, check=True, timeout=120, **kw):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, **kw)
    if check and r.returncode != 0:
        raise CannotRun(f"{' '.join(cmd)}: exit {r.returncode}: {r.stdout.decode(errors='replace')[-600:]}")
    return r


def git(*args):
    return sh(["git", "-C", REPO, *args]).stdout


# ---- 1. the fixture on the overlay ----------------------------------------------------------------

def nbd_free(dev):
    name = os.path.basename(dev)
    if not re.fullmatch(r"nbd\d+", name):
        raise CannotRun(f"--nbd {dev} is not /dev/nbdN")
    if not os.path.exists(f"/sys/block/{name}"):
        sh(["sudo", "-n", "modprobe", "nbd", "max_part=16"])
    size = open(f"/sys/block/{name}/size").read().strip()
    if os.path.exists(f"/sys/block/{name}/pid") or size != "0":
        raise CannotRun(f"{dev} is in use: give another --nbd")


def station_user(root):
    users = []
    for ln in open(os.path.join(root, "etc", "passwd"), encoding="utf-8", errors="replace"):
        f = ln.rstrip("\n").split(":")
        if len(f) >= 7 and f[2].isdigit() and 1000 <= int(f[2]) < 60000 and f[5].startswith("/home/"):
            users.append((int(f[2]), f[0]))
    if not users:
        raise CannotRun("the image has no station user (uid 1000 and up, home under /home)")
    return sorted(users)[0][1]


def fixture(overlay, dev, work):
    """The sudoers drop-in, on the overlay only. Everything it attaches or mounts is undone in finally."""
    nbd_free(dev)
    mnt = os.path.join(work, "mnt")
    os.makedirs(mnt)
    connected = mounted = False
    try:
        sh(["sudo", "-n", "qemu-nbd", f"--connect={dev}", "--format=qcow2", overlay])
        connected = True
        t = time.monotonic()
        while time.monotonic() - t < 15 and not [p for p in os.listdir("/dev") if p.startswith(os.path.basename(dev) + "p")]:
            time.sleep(0.5)
        parts = sorted(f"/dev/{p}" for p in os.listdir("/dev") if p.startswith(os.path.basename(dev) + "p"))
        for part in parts:
            fstype = sh(["sudo", "-n", "blkid", "-o", "value", "-s", "TYPE", part], check=False).stdout.decode().strip()
            if fstype not in ("ext4", "btrfs", "xfs"):
                continue
            sh(["sudo", "-n", "mount", part, mnt])
            mounted = True
            for root in (mnt, os.path.join(mnt, "@")):
                if os.path.isdir(os.path.join(root, "etc", "sudoers.d")) and os.path.isfile(os.path.join(root, "etc", "passwd")):
                    user = station_user(root)
                    text = (f"# The late-controller test's fixture (integration/scripts/test_gale_key_late_controller_qemu.py),\n"
                            f"# written into a throwaway overlay before its one boot: not a change to a station.\n"
                            f"{user} ALL=(ALL) NOPASSWD: ALL\n")
                    tmp = os.path.join(work, "sudoers.fixture")
                    with open(tmp, "w", encoding="ascii") as f:
                        f.write(text)
                    sh(["visudo", "-c", "-q", "-f", tmp])
                    sh(["sudo", "-n", "install", "-m", "0440", "-o", "root", "-g", "root", tmp,
                        os.path.join(root, DROP_IN)])
                    return user, os.path.basename(part)
            sh(["sudo", "-n", "umount", mnt])
            mounted = False
        raise CannotRun(f"no root file system found on the overlay's partitions ({', '.join(parts) or 'none'})")
    finally:
        if mounted:
            sh(["sudo", "-n", "umount", mnt], check=False)
        if connected:
            sh(["sudo", "-n", "qemu-nbd", "--disconnect", dev], check=False)
            t = time.monotonic()
            while time.monotonic() - t < 15 and os.path.exists(f"/sys/block/{os.path.basename(dev)}/pid"):
                time.sleep(0.5)


# ---- 2. the VM ---------------------------------------------------------------------------------------

def qemu_cmd(o, overlay, share, work):
    return ["qemu-system-x86_64", "-nodefaults", "-machine", "q35,accel=kvm", "-cpu", "host",
            "-smp", str(o.smp), "-m", str(o.mem), "-display", "none", "-vga", "std",
            "-drive", f"file={overlay},if=virtio,format=qcow2",
            "-virtfs", f"local,path={share},mount_tag=hostshare,security_model=none",
            "-netdev", "user,id=n0,ipv6=off,restrict=on", "-device", "virtio-net-pci,netdev=n0",
            "-serial", f"unix:{work}/serial.sock,server=on,wait=off",
            "-monitor", f"unix:{work}/mon.sock,server=on,wait=off",
            "-pidfile", f"{work}/qemu.pid", "-daemonize"]


def check_cmd(cmd, overlay, base):
    """The VM is closed: checked on the very command line that starts it."""
    text = " ".join(cmd)
    netdevs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-netdev"]
    drives = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-drive"]
    bad = []
    if "-nodefaults" not in cmd:
        bad.append("no -nodefaults")
    if not netdevs or any("restrict=on" not in n or "hostfwd" in n or not n.startswith("user,") for n in netdevs):
        bad.append("a NIC that is not user-mode with restrict=on and no hostfwd")
    if re.search(r"audiodev|sound|hda|ac97|sb16|usb|-soundhw", text, re.I):
        bad.append("a sound or USB device")
    if drives != [f"file={overlay},if=virtio,format=qcow2"] or os.path.realpath(overlay) == os.path.realpath(base):
        bad.append("a disk that is not the overlay alone")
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

    def wait_shell(self, limit):
        t = time.monotonic()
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
                    raise CannotRun("the serial console asks for a login: this test needs the image's console shell")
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
                con.read()
            time.sleep(1)
    if pid_alive(work):
        try:
            m = socket.socket(socket.AF_UNIX)
            m.connect(os.path.join(work, "mon.sock"))
            m.sendall(b"quit\n")
            m.close()
        except OSError:
            pass
        time.sleep(3)
    return "still running" if pid_alive(work) else "powered off"


# ---- the run ------------------------------------------------------------------------------------------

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
    hosts = []
    for item in (os.environ.get("MARSCOM_UNREACHABLE_HOSTS") or DEFAULT_HOSTS).split():
        name, _, addr = item.partition("=")
        if name.lower().endswith(".local"):  # multicast DNS: the station host itself would answer the question
            raise CannotRun(f"station host {name}: a .local name is answered by that host over mDNS; give NAME=ADDRESS "
                            "in MARSCOM_UNREACHABLE_HOSTS, or a name that unicast DNS or /etc/hosts gives")
        if not addr:
            try:
                addr = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            except (OSError, IndexError):
                raise CannotRun(f"station host {name} does not resolve here: give NAME=ADDRESS in "
                                "MARSCOM_UNREACHABLE_HOSTS") from None
        try:
            socket.inet_pton(socket.AF_INET, addr)
        except OSError:
            raise CannotRun(f"station host {name}: {item!r} does not give an IPv4 address") from None
        hosts.append({"name": name, "addr": addr})
    commit = git("rev-parse", "HEAD").decode().strip()
    with open(os.path.join(share, "tree.tar"), "wb") as f:
        f.write(git("archive", "--format=tar", "HEAD", "tools", "plans", "scripts"))
    if o.red:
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
    conf = {"mode": "red" if o.red else "green", "commit": commit, "red_ref": o.red_ref if o.red else None,
            "gale_key_sha256": hashlib.sha256(key).hexdigest(), "controller": o.controller, "hosts": hosts}
    with open(os.path.join(share, "run.json"), "w", encoding="utf-8") as f:
        json.dump(conf, f)
    os.chmod(share, 0o777)
    say(f"mode {conf['mode']}, commit {commit}, gale_key.py sha256 {conf['gale_key_sha256']}, controller {o.controller}"
        + (f", uncommitted changes under tools, plans or scripts not shipped: {len([d for d in dirty if d])}"
           if any(dirty) else ""))


def report(share):
    checks = failed = 0
    cannot = None
    path = os.path.join(share, "result.jsonl")
    for ln in open(path, encoding="utf-8") if os.path.exists(path) else []:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if "check" in r:
            checks += 1
            failed += not r["pass"]
            say(f"{'PASS' if r['pass'] else 'FAIL'} {r['check']}")
        elif r.get("note") == "cannot run":
            cannot = r.get("reason")
    return checks, failed, cannot


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True, help="the station image (qcow2); never written")
    ap.add_argument("--work", required=True, help="a new directory for this run")
    ap.add_argument("--red", action="store_true", help="install the gale_key.py of --red-ref instead")
    ap.add_argument("--red-ref", default=RED_REF)
    ap.add_argument("--controller", choices=("branch", "installed"), default="branch",
                    help="branch: this checkout's controller files, placed as scripts/install.sh does (default)")
    ap.add_argument("--nbd", default="/dev/nbd7", help="the fixed nbd device of the fixture step; must be free")
    ap.add_argument("--mem", type=int, default=4096)
    ap.add_argument("--smp", type=int, default=2)
    ap.add_argument("--boot-timeout", type=int, default=300)
    ap.add_argument("--keep-overlay", action="store_true")
    o = ap.parse_args(argv)
    o.base = os.path.realpath(o.base)
    work = os.path.realpath(o.work)
    if os.path.exists(work):
        say(f"CANNOT RUN: --work {work} exists: give a new directory")
        return EXIT_CANNOT
    if work == os.path.dirname(o.base) or work.startswith(os.path.dirname(o.base) + os.sep):
        say("CANNOT RUN: --work is inside the image's directory: keep the run apart from it")
        return EXIT_CANNOT
    share, overlay = os.path.join(work, "share"), os.path.join(work, "overlay.qcow2")
    os.makedirs(share)
    con, code, t0 = None, EXIT_CANNOT, time.monotonic()
    try:
        prepare(o, work, share)
        sh(["qemu-img", "create", "-q", "-f", "qcow2", "-b", o.base, "-F", "qcow2", overlay])
        user, part = fixture(overlay, o.nbd, work)
        say(f"fixture: sudoers drop-in for {user} on the overlay's {part} (throwaway overlay only)")
        cmd = qemu_cmd(o, overlay, share, work)
        check_cmd(cmd, overlay, o.base)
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
    finally:
        state = power_off(con, work)
        say(f"VM {state}")
        if state == "still running":
            code = EXIT_CANNOT
        if os.path.exists(overlay) and not o.keep_overlay and state != "still running":
            os.remove(overlay)
    checks, failed, cannot = report(share)
    if cannot:
        say(f"CANNOT RUN: {cannot}")
        code = EXIT_CANNOT
    if code == EXIT_PASS and (failed or not checks):
        code = EXIT_FAIL if failed else EXIT_CANNOT
    if code == EXIT_FAIL and not failed:
        code = EXIT_CANNOT
    word = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_CANNOT: "CANNOT RUN"}[code]
    say(f"{word} ({checks} checks, {failed} failed, {time.monotonic() - t0:.0f} s; records in {share})")
    return code


if __name__ == "__main__":
    sys.exit(main())
