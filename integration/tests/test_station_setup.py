#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/station_setup.sh: its pure helpers on fixtures, and its guards.

  python3 -I tests/test_station_setup.py

The helper tests source the script in a bash of their own. Sourced, it defines its
functions and stops before the host checks, so nothing on this machine is read or changed.
The guard tests run the script for real on this machine. It is not the station terminal, so
the script must refuse at the host check, before it locks, logs or writes anything. Nothing
here needs root, and nothing writes outside the repo.
"""
import os
import re
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
SCRIPT = os.path.join(EXAMPLE, "scripts", "station_setup.sh")
BECOME = os.path.join(EXAMPLE, "scripts", "become_gangleri.sh")
STAGING = os.path.join(REPO, "docs", "station-build-voror", "store")


def sh(body, stdin=""):
    """Run BODY in bash after sourcing the script; return (exit code, stdout)."""
    r = subprocess.run(["bash", "-c", 'source "$0" || exit 99\n' + body, SCRIPT],
                       input=stdin, capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout


class Helpers(unittest.TestCase):
    def test_sourcing_stops_before_main(self):
        rc, out = sh('echo sourced')
        self.assertEqual((rc, out), (0, "sourced\n"))

    def test_answer_yes(self):
        cases = [("Y", "", 0), ("N", "", 1), ("Y", "y", 0), ("Y", " YES ", 0), ("N", "Yes", 0),
                 ("Y", "n", 1), ("Y", "No", 1), ("N", "no", 1), ("Y", "sure", 2), ("N", "ERASE", 2)]
        for d, reply, want in cases:
            with self.subTest(default=d, reply=reply):
                rc, _ = sh(f'answer_yes {d} "$1"; exit $?'.replace('"$1"', repr(reply)))
                self.assertEqual(rc, want)

    def test_route_on(self):
        routes = ("default via 198.51.100.1 dev eno1 proto dhcp src 198.51.100.40 metric 100\n"
                  "default via fe80::1 dev wlx00c0ca proto ra metric 600 pref medium\n")
        self.assertEqual(sh('route_on eno1', routes)[0], 0)
        self.assertEqual(sh('route_on wlx00c0ca', routes)[0], 0)
        self.assertEqual(sh('route_on wg0', routes)[0], 1)
        # A route by another device named like eno1 must not count.
        self.assertEqual(sh('route_on eno1', "default via 10.0.0.1 dev eno10 metric 5\n")[0], 1)
        self.assertEqual(sh('route_on eno1', "")[0], 1)

    def test_listen_only(self):
        one = "LISTEN 0 128 192.0.2.23:22 0.0.0.0:*\n"
        both = one + "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n"
        self.assertEqual(sh('listen_only 192.0.2.23:22', one)[0], 0)
        self.assertEqual(sh('listen_only 192.0.2.23:22', both)[0], 1)
        self.assertEqual(sh('listen_only 192.0.2.23:22', "")[0], 1)
        self.assertEqual(sh('listen_only 10.77.0.1:2049', "LISTEN 0 64 10.77.0.1:2049 0.0.0.0:*\n")[0], 0)

    def test_listen_set(self):
        wg = "LISTEN 0 4096 192.0.2.23:22 0.0.0.0:*\n"
        lan = "LISTEN 0 4096 198.51.100.197:22 0.0.0.0:*\n"
        call = 'listen_set 192.0.2.23:22 198.51.100.197:22'
        self.assertEqual(sh(call, wg + lan)[0], 0)
        self.assertEqual(sh(call, lan + wg)[0], 0)
        self.assertEqual(sh(call, wg)[0], 1)                       # the LAN address missing
        self.assertEqual(sh(call, lan)[0], 1)                      # the mesh address missing
        self.assertEqual(sh(call, wg + lan + "LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*\n")[0], 1)
        self.assertEqual(sh(call, wg + lan + "LISTEN 0 4096 [::]:22 [::]:*\n")[0], 1)
        self.assertEqual(sh(call, "")[0], 1)
        self.assertEqual(sh('listen_set', wg)[0], 1)

    def test_path_under(self):
        yes = [("/srv/greybeard-store", "/srv/greybeard-store"),
               ("/srv/greybeard-store/greybeard-ale/x", "/srv/greybeard-store"),
               ("/srv/greybeard-store/", "/srv/greybeard-store")]
        no = [("/srv/greybeard-store2", "/srv/greybeard-store"),
              ("/home/user/wwv-live", "/srv/greybeard-store"),
              ("/srv", "/srv/greybeard-store")]
        for p, r in yes:
            with self.subTest(p=p):
                self.assertEqual(sh(f'path_under {p} {r}')[0], 0)
        for p, r in no:
            with self.subTest(p=p):
                self.assertEqual(sh(f'path_under {p} {r}')[0], 1)

    def test_run_root_is_the_last_line(self):
        conf = ("# comment GANGLERI_RUN_ROOT=/nope\nGANGLERI_RUN_ROOT=/home/user/old\n"
                "GANGLERI_RUN_ROOT=/home/user/wwv-live\n")
        self.assertEqual(sh('run_root', conf)[1], "/home/user/wwv-live\n")

    def test_alpm_rule_content(self):
        with open(os.path.join(STAGING, "udev", "60-greybeard-sata-alpm-off.rules")) as f:
            self.assertEqual(f.read(), 'ACTION=="add", SUBSYSTEM=="scsi_host", KERNEL=="host*", '
                                       'ATTR{link_power_management_policy}="max_performance"\n')
        with open(SCRIPT) as f:
            src = f.read()
        self.assertIn("ALPM_RULE_DST=/etc/udev/rules.d/$ALPM_RULE_NAME", src)
        self.assertIn("ALPM_RULE_NAME=60-greybeard-sata-alpm-off.rules", src)

    def test_alpm_bad_hosts(self):
        import tempfile
        os.makedirs(TMP, exist_ok=True)
        root = tempfile.mkdtemp(prefix="scsi_host.", dir=TMP)
        def host(n, policy):
            d = os.path.join(root, f"host{n}")
            os.makedirs(d)
            if policy is not None:
                with open(os.path.join(d, "link_power_management_policy"), "w") as f:
                    f.write(policy + "\n")
        for n in range(4):
            host(n, "max_performance")
        host(4, None)                        # a USB host: no ALPM file, not a SATA port
        self.assertEqual(sh(f'alpm_bad_hosts {root}'), (0, ""))
        with open(os.path.join(root, "host1", "link_power_management_policy"), "w") as f:
            f.write("med_power_with_dipm\n")
        with open(os.path.join(root, "host3", "link_power_management_policy"), "w") as f:
            f.write("")
        self.assertEqual(sh(f'alpm_bad_hosts {root}')[1].split(),
                         ["host1=med_power_with_dipm", "host3=unreadable"])
        empty = tempfile.mkdtemp(prefix="scsi_host.", dir=TMP)
        self.assertEqual(sh(f'alpm_bad_hosts {empty}'), (0, ""))

    def test_ata_port_of(self):
        p = "/sys/devices/pci0000:00/0000:00:17.0/ata1/host0/target0:0:0/0:0:0:0/block/sda"
        self.assertEqual(sh(f'ata_port_of {p}')[1], "ata1\n")
        self.assertEqual(sh('ata_port_of /sys/devices/pci0000:00/0000:00:17.0/ata12/host11/x/block/sdb')[1], "ata12\n")
        self.assertEqual(sh('ata_port_of /sys/devices/pci0000:00/usb2/2-1/host6/block/sdc')[1], "")

    def test_kern_counts(self):
        log = "\n".join([
            "ata1.00: exception Emask 0x10 SAct 0x1 SErr 0x40d0000 action 0xe frozen",
            "ata1: SError: { PHYRdyChg CommWake }",
            "ata1.00: failed command: WRITE FPDMA QUEUED",
            "ata1: hard resetting link",
            "ata1: hard resetting link",
            "ata1: reset failed, giving up",
            "ata1.00: disable device",
            "I/O error, dev sda, sector 1050624 op 0x1:(WRITE) flags 0x800 phys_seg 1 prio class 2",
            "Buffer I/O error on dev sda1, logical block 0, lost sync page write",
            "I/O error, dev sdab, sector 1 op 0x0:(READ)",       # another disk
            "ata10: hard resetting link",                       # another port
            "EXT4-fs (sda1): Remounting filesystem read-only",
        ]) + "\n"
        self.assertEqual(sh('kern_counts sda ata1', log)[1], "2 3\n")
        self.assertEqual(sh('kern_counts sdb ata2', log)[1], "0 0\n")
        self.assertEqual(sh('kern_counts sda ""', log)[1], "2 0\n")

    def test_read_only_store_is_seen(self):
        for opts, want in (("ro,nosuid,nodev,noexec,noatime", 0), ("rw,nosuid,nodev,noexec,emergency_ro", 0),
                           ("rw,nosuid,nodev,noexec,noatime", 1)):
            with self.subTest(opts=opts):
                rc, _ = sh('opts_have ro || { printf "%s\\n" "$1" | opts_have emergency_ro; }'.replace('"$1"', repr(opts)), opts + "\n")
                self.assertEqual(rc, want)

    def test_opts_have(self):
        line = "rw,nosuid,nodev,noexec,noatime\n"
        self.assertEqual(sh('opts_have noexec nodev nosuid', line)[0], 0)
        self.assertEqual(sh('opts_have noexec', "rw,nosuid,nodev,noatime\n")[0], 1)
        self.assertEqual(sh('opts_have noexec', "rw,noexecx\n")[0], 1)
        self.assertEqual(sh('opts_have noexec', "")[0], 1)

    def test_points_at(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "points_at.conf")
            with open(f, "w") as fh:
                fh.write("# GANGLERI_RUN_ROOT=/srv/greybeard-store/greybeard-ale/gangleri/wwv-runs\n"
                         "ExecStart=/x --words /srv/greybeard-store/greybeard-ale/gangleri/words/w\n")
            base = "/srv/greybeard-store/greybeard-ale/gangleri"
            self.assertEqual(sh(f'points_at {base}/words {f} /no/such/file')[0], 0)
            self.assertEqual(sh(f'points_at {base}/wwv-runs {f}')[0], 1)   # only in a comment
            self.assertEqual(sh(f'points_at {base}/captures /no/such/file')[0], 1)


class Kiosk(unittest.TestCase):
    """tty1 belongs to the gale-web kiosk when its unit or user exists: both scripts leave it."""
    @classmethod
    def setUpClass(cls):
        import tempfile
        os.makedirs(TMP, exist_ok=True)
        base = tempfile.mkdtemp(prefix="kiosk.", dir=TMP)
        cls.roots = {}
        def root(name, unit_dir=None, user=False, link=False):
            r = os.path.join(base, name)
            os.makedirs(os.path.join(r, "etc"))
            with open(os.path.join(r, "etc", "passwd"), "w") as f:
                f.write("root:x:0:0::/root:/bin/bash\nuser:x:1001:1001::/home/user:/bin/bash\n")
                if user:
                    f.write("gale-kiosk:x:998:998::/var/lib/gale-kiosk:/usr/sbin/nologin\n")
            if unit_dir:
                d = os.path.join(r, unit_dir)
                os.makedirs(d, exist_ok=True)
                u = os.path.join(d, "gale-kiosk.service")
                if link:
                    os.symlink("/dev/null", u)
                else:
                    with open(u, "w") as f:
                        f.write("[Unit]\nDescription=gale-web kiosk on tty1\n")
            cls.roots[name] = r
        root("none")
        root("etc_unit", "etc/systemd/system")
        root("usr_lib_unit", "usr/lib/systemd/system")
        root("masked_unit", "etc/systemd/system", link=True)
        root("user_only", user=True)
        cls.want = {"none": 1, "etc_unit": 0, "usr_lib_unit": 0, "masked_unit": 0, "user_only": 0}

    def test_become_kiosk_present(self):
        for name, want in self.want.items():
            with self.subTest(root=name):
                r = subprocess.run(["bash", "-c", 'R=$1; set --; source "$0" || exit 99; kiosk_present "$R"',
                                    BECOME, self.roots[name]], capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, want, r.stdout + r.stderr)
                self.assertEqual(r.stdout + r.stderr, "", "sourcing become_gangleri.sh must run nothing")

    def test_station_setup_asks_become(self):
        for name, want in self.want.items():
            with self.subTest(root=name):
                self.assertEqual(sh(f'BECOME={BECOME}; kiosk_on {self.roots[name]}')[0], want)

    def test_become_leaves_tty1_alone(self):
        with open(BECOME) as f:
            src = f.read()
        units = src.split("step units", 1)[1].split("end_step", 1)[0]
        branch = units.split('if kiosk_present "$T"; then', 1)[1].split("\nfi\n", 1)[0]
        kiosk_side, term_side = branch.split("\nelse\n", 1)
        self.assertIn('say "tty1 belongs to the gale-web kiosk; left alone"', kiosk_side)
        self.assertNotIn("getty@tty1", kiosk_side)
        self.assertIn('say "no gale-web kiosk; tty1 left alone"', term_side)
        self.assertNotIn("getty@tty1", term_side)
        # No getty@tty1 drop-in is written anywhere, and getty@tty1 is never enabled or restarted.
        self.assertIsNone(re.search(r"put_text\s+\S*getty@tty1", src))
        self.assertNotIn("getty@tty1.service.d", src.split("set -euo pipefail", 1)[1])
        self.assertIsNone(re.search(r"systemctl\s+\S*\s*(enable|disable|start|stop|restart|mask)\S*\s+[^\n]*getty@tty1", src))

    def test_station_setup_never_touches_tty1(self):
        with open(SCRIPT) as f:
            src = f.read()
        self.assertIsNone(re.search(r"(enable|disable|start|stop|restart|mask|reset-failed)\b[^\n]*(getty@tty1|gale-kiosk)", src))
        self.assertIn("gale-kiosk active on tty1", src)


class CoreReaders(unittest.TestCase):
    LAUNCHER = "\n".join([
        "#!/bin/bash",
        "# The places are fixed on the command line, which wins over the settings file:",
        "#   --db-dir L/core           messages, station book, nets, logs (one SQLite file)",
        "#   --captures L/captures     where decoded bursts arrive (made here when missing)",
        "L=/srv/greybeard-store/greybeard-ale/gangleri",
        "LIB=/home/user/.local/lib/greybeard-ale",
        'FIXED=(--db-dir "$L/core" --captures "$L/captures" --outbox "$L/core/outbox" --api-port "$PORT"',
        '       --link-socket "$LINK" --tx-cmd "$TX")',
    ]) + "\n"

    def test_launcher_arg(self):
        base = "/srv/greybeard-store/greybeard-ale/gangleri"
        self.assertEqual(sh('launcher_arg --captures', self.LAUNCHER)[1], base + "/captures\n")
        self.assertEqual(sh('launcher_arg --db-dir', self.LAUNCHER)[1], base + "/core\n")
        self.assertEqual(sh('launcher_arg --outbox', self.LAUNCHER)[1], base + "/core/outbox\n")
        old = self.LAUNCHER.replace("L=/srv/greybeard-store/greybeard-ale/gangleri", "L=/home/user/greybeard-ale/local")
        self.assertEqual(sh('launcher_arg --captures', old)[1], "/home/user/greybeard-ale/local/captures\n")
        literal = 'FIXED=(--db-dir /x/core --captures /srv/greybeard-store/greybeard-ale/gangleri/captures)\n'
        self.assertEqual(sh('launcher_arg --captures', literal)[1], base + "/captures\n")
        self.assertEqual(sh('launcher_arg --nothing', self.LAUNCHER)[1], "")

    # install_core.sh's form (greybeard-ale main): plain assignments, then "$DB" and "$CAPS".
    NEW_LAUNCHER = "\n".join([
        "#!/bin/bash",
        "# The MARS message core (appliance-core) for gale-term on this host.",
        "L=/home/user/greybeard-ale/local",
        "DB=/srv/greybeard-store/greybeard-ale/gangleri/core",
        "OUTBOX=/srv/greybeard-store/greybeard-ale/gangleri/core/outbox",
        "CAPS=/srv/greybeard-store/greybeard-ale/gangleri/captures",
        "STORE_MOUNT=/srv/greybeard-store",
        "WEB=(--web-port 4101 --web-root /opt/gale/web)",
        "RADIO=()",
        "LIB=/home/user/.local/lib/greybeard-ale",
        "ID_GUARD=''",
        "PORT=4100",
        "LINK=/run/user/1001/ale-scan.sock",
        "TX=/home/user/.local/bin/gale-tx",
        "#   --db-dir DB               messages, station book, nets, logs (one SQLite file), and",
        "#   --captures CAPS           where decoded bursts arrive (made here when missing)",
        "set -u",
        "CONF=$L/appliance.conf",
        "CORE=$LIB/appliance-core",
        'FIXED=(--db-dir "$DB" --captures "$CAPS" --outbox "$OUTBOX" --api-port "$PORT"',
        '       --link-socket "$LINK" --tx-cmd "$TX" "${WEB[@]}" "${RADIO[@]}")',
        'cd "$L" || exit 1',
    ]) + "\n"

    def test_launcher_arg_install_core_form(self):
        base = "/srv/greybeard-store/greybeard-ale/gangleri"
        self.assertEqual(sh('launcher_arg --db-dir', self.NEW_LAUNCHER)[1], base + "/core\n")
        self.assertEqual(sh('launcher_arg --captures', self.NEW_LAUNCHER)[1], base + "/captures\n")
        self.assertEqual(sh('launcher_arg --outbox', self.NEW_LAUNCHER)[1], base + "/core/outbox\n")
        self.assertEqual(sh('launcher_arg --tx-cmd', self.NEW_LAUNCHER)[1], "/home/user/.local/bin/gale-tx\n")
        self.assertEqual(sh('launcher_arg --api-port', self.NEW_LAUNCHER)[1], "4100\n")
        quoted = self.NEW_LAUNCHER.replace("DB=/srv/greybeard-store/greybeard-ale/gangleri/core",
                                           "DB='/srv/greybeard-store/greybeard-ale/gangleri/core'")
        self.assertEqual(sh('launcher_arg --db-dir', quoted)[1], base + "/core\n")
        chained = self.NEW_LAUNCHER.replace("DB=/srv/greybeard-store/greybeard-ale/gangleri/core",
                                            "STORE_ROOT=/srv/greybeard-store\nDB=${STORE_ROOT}/greybeard-ale/gangleri/core")
        self.assertEqual(sh('launcher_arg --db-dir', chained)[1], base + "/core\n")
        # Set only after its use, as in a shell: not expanded, so read as unknown.
        late = self.NEW_LAUNCHER.replace("DB=/srv/greybeard-store/greybeard-ale/gangleri/core",
                                         "DB=${STORE_MOUNT}/greybeard-ale/gangleri/core")
        self.assertEqual(sh('launcher_arg --db-dir', late)[1], "${STORE_MOUNT}/greybeard-ale/gangleri/core\n")

    def test_launcher_arg_unknown_variable_stays_unexpanded(self):
        text = self.NEW_LAUNCHER.replace("DB=/srv/greybeard-store/greybeard-ale/gangleri/core\n", "")
        self.assertEqual(sh('launcher_arg --db-dir', text)[1], "$DB\n")
        self.assertEqual(sh('launcher_arg --db-dir', 'FIXED=(--db-dir "$(pick)/core")\n')[1].count("$"), 1)

    def make_proc(self, procs):
        import tempfile
        os.makedirs(TMP, exist_ok=True)
        root = tempfile.mkdtemp(prefix="proc.", dir=TMP)
        for pid, (comm, argv) in procs.items():
            d = os.path.join(root, str(pid))
            os.makedirs(d)
            with open(os.path.join(d, "comm"), "w") as f:
                f.write(comm + "\n")
            with open(os.path.join(d, "cmdline"), "wb") as f:
                f.write(b"\0".join(a.encode() for a in argv) + b"\0")
        return root

    def test_core_args_from_the_child_process(self):
        base = "/srv/greybeard-store/greybeard-ale/gangleri"
        launcher = ("bash", ["/bin/bash", "/home/user/.local/lib/greybeard-ale/appliance-core-launch"])
        core = ("appliance-core", ["/home/user/.local/lib/greybeard-ale/appliance-core", "--config",
                                   "/home/user/greybeard-ale/local/appliance.conf", "--db-dir", base + "/core",
                                   "--captures", base + "/captures", "--outbox", base + "/core/outbox",
                                   "--api-port", "4100", "--station", "TEST1"])
        root = self.make_proc({2100: launcher, 2117: core})
        # MainPID (the launcher) first, as systemd gives it: the launcher is passed over.
        rc, out = sh(f'core_args_from {root} 2100 2117 | arg_of --db-dir')
        self.assertEqual(out, base + "/core\n")
        self.assertEqual(sh(f'core_args_from {root} 2100 2117 | arg_of --captures')[1], base + "/captures\n")
        # The launcher alone (waiting, no core child): nothing, and a non-zero status.
        self.assertEqual(sh(f'core_args_from {root} 2100'), (1, ""))
        # A pid that is gone, or not a number, is skipped.
        self.assertEqual(sh(f'core_args_from {root} 9999 x 2117 | arg_of --outbox')[1], base + "/core/outbox\n")
        # A core whose cmdline has no --db-dir is still the core (comm appliance-core).
        root2 = self.make_proc({3000: ("appliance-core", ["/x/appliance-core", "--check"])})
        self.assertEqual(sh(f'core_args_from {root2} 3000')[1], "/x/appliance-core\n--check\n")

    def test_core_args_reads_the_cgroup_and_children(self):
        with open(SCRIPT) as f:
            src = f.read()
        body = src.split("\ncore_args() {", 1)[1].split("\n}\n", 1)[0]
        for want in ("ControlGroup", "cgroup.procs", "MainPID", "pgrep -P", "core_args_from /proc"):
            self.assertIn(want, body)
        self.assertNotIn("/exe", body)

    def test_unknown_is_never_ok(self):
        with open(SCRIPT) as f:
            src = f.read()
        self.assertNotRegex(src, r"ok\+=\(\"appliance-core's --db-dir is [^\n]*not on the store")
        self.assertIn("appliance-core's --db-dir: unknown", src)
        self.assertIn("unknown  $1", src)

    def test_launcher_arg_matches_the_installer(self):
        with open(os.path.join(EXAMPLE, "scripts", "install_core.sh")) as f:
            self.assertIn('FIXED=(--db-dir "$DB" --captures "$CAPS" --outbox "$OUTBOX"', f.read())

    def test_arg_of(self):
        args = "/home/user/.local/lib/greybeard-ale/appliance-core\n--config\n/x/appliance.conf\n" \
               "--db-dir\n/srv/greybeard-store/greybeard-ale/gangleri/core\n--captures=/c\n"
        self.assertEqual(sh('arg_of --db-dir', args)[1], "/srv/greybeard-store/greybeard-ale/gangleri/core\n")
        self.assertEqual(sh('arg_of --captures', args)[1], "/c\n")
        self.assertEqual(sh('arg_of --outbox', args)[1], "")

    def test_core_folder_is_not_made_by_station_setup(self):
        for path in (SCRIPT, os.path.join(EXAMPLE, "scripts", "store_first_run.sh")):
            with open(path) as f:
                dirs = f.read().split("HOST_DIRS=(", 1)[1].split(")", 1)[0].split()
            self.assertEqual(dirs, ["words", "scan-log", "captures", "wwv-runs"], path)


def bsh(body, stdin=""):
    """Run BODY in bash after sourcing become_gangleri.sh; return (exit code, stdout)."""
    r = subprocess.run(["bash", "-c", 'set --; source "$0" || exit 99\n' + body, BECOME],
                       input=stdin, capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout


class BecomeSshLan(unittest.TestCase):
    """become-gangleri puts ssh on the LAN as well as wg0 (Alex 2026-12-03: "USE THE LAN")."""
    SOCKET_OLD = ("# gangleri: sshd listens on the WireGuard address only.\n[Socket]\nListenStream=\n"
                  "ListenStream=192.0.2.23:22\nFreeBind=yes\n")
    SOCKET_LIVE = SOCKET_OLD + "ListenStream=198.51.100.197:22\n"
    SSHD_OLD = "PasswordAuthentication no\nAllowUsers user\nListenAddress 192.0.2.23\n"
    SSHD_LIVE = SSHD_OLD + "ListenAddress 198.51.100.197\n"

    def test_with_line_gives_the_live_files(self):
        self.assertEqual(bsh('with_line "ListenStream=198.51.100.197:22"', self.SOCKET_OLD), (0, self.SOCKET_LIVE))
        self.assertEqual(bsh('with_line "ListenStream=198.51.100.197:22"', self.SOCKET_LIVE), (0, self.SOCKET_LIVE))
        self.assertEqual(bsh('with_line "ListenAddress 198.51.100.197"', self.SSHD_OLD), (0, self.SSHD_LIVE))
        self.assertEqual(bsh('with_line "ListenAddress 198.51.100.197"', self.SSHD_LIVE), (0, self.SSHD_LIVE))

    KEYS_OLD = ('from="192.0.2.2" ssh-ed25519 AAAAsaga saga@host\n'
                'ssh-ed25519 AAAAmunin munin@host\n'
                'from="192.0.2.9,192.0.2.10" ssh-ed25519 AAAAother other@host\n')
    KEYS_LIVE = KEYS_OLD.replace('from="192.0.2.2"', 'from="192.0.2.2,198.51.100.241"')

    def test_from_add_extends_saga_only(self):
        call = 'from_add 192.0.2.2 198.51.100.241'
        self.assertEqual(bsh(call, self.KEYS_OLD), (0, self.KEYS_LIVE))
        self.assertEqual(bsh(call, self.KEYS_LIVE), (0, self.KEYS_LIVE))
        # 192.0.2.2 must be a whole entry: 192.0.2.20 is not saga.
        other = 'from="192.0.2.20" ssh-ed25519 AAAAx x@host\n'
        self.assertEqual(bsh(call, other), (0, other))

    def test_from_has(self):
        self.assertEqual(bsh('from_has 192.0.2.2 198.51.100.241', self.KEYS_LIVE)[0], 0)
        self.assertEqual(bsh('from_has 192.0.2.2 198.51.100.241', self.KEYS_OLD)[0], 1)
        self.assertEqual(bsh('from_has 192.0.2.2 198.51.100.241', "ssh-ed25519 AAAAsaga saga@host\n")[0], 1)

    def test_ufw_has_ssh_from(self):
        live = StoreShare.RULES_LIVE
        self.assertEqual(bsh('ufw_has_ssh_from 198.51.100.241 eno1', live)[0], 0)
        self.assertEqual(bsh('ufw_has_ssh_from 198.51.100.241 eno1', StoreShare.RULES_OLD)[0], 1)
        self.assertEqual(bsh('ufw_has_ssh_from 198.51.100.241 wlp2s0', live)[0], 1)

    def test_become_uses_them(self):
        with open(BECOME) as f:
            src = f.read()
        # the LAN values come from lan.conf, never from a literal in the script
        self.assertNotRegex(src, r"(?m)^(SAGA_)?LAN_ADDR=[0-9]")
        self.assertIn('SAGA_LAN_ADDR=$(lan_conf_get ssh-from-lan < "$LAN_CONF")', src)
        self.assertIn('LAN_CIDR=$(lan_conf_get lan-addr < "$LAN_CONF"); LAN_ADDR=${LAN_CIDR%/*}', src)
        self.assertRegex(src, r"(?m)^SAGA_WG_ADDR=192\.0\.2\.2 ")
        self.assertNotIn("copy_up etc/systemd/system/ssh.socket.d/addresses.conf", src)
        self.assertNotIn("copy_up etc/ssh/sshd_config.d/10-gangleri.conf", src)
        self.assertIn('with_line "ListenStream=$LAN_ADDR:22"', src)
        self.assertIn('with_line "ListenAddress $LAN_ADDR"', src)
        self.assertIn("host ufw allow in on \"$LAN_IF\" proto tcp from \"$SAGA_LAN_ADDR\" to any port 22 comment", src)
        self.assertIn('from_add "$SAGA_WG_ADDR" "$SAGA_LAN_ADDR"', src)


class OneTimeBootstrap(unittest.TestCase):
    """become-gangleri.sh runs once. A station that exists belongs to its lanes."""
    @classmethod
    def setUpClass(cls):
        import tempfile
        os.makedirs(TMP, exist_ok=True)
        cls.base = tempfile.mkdtemp(prefix="bootstrap.", dir=TMP)
        cls.roots = {}
        # The bootstrap guard still checks a literal passwd name. Keep its fixture
        # aligned with that check without embedding an installation account here.
        with open(BECOME) as f:
            guard = f.read().split("already_setup() {", 1)[1].split("\n}", 1)[0]
        account = re.search(r"grep -q '\^([a-z0-9_-]+):'", guard)[1]

        def root(name, hostname="fixture", wg=False, station_user=False, marker=False):
            r = os.path.join(cls.base, name)
            os.makedirs(os.path.join(r, "etc", "wireguard"))
            with open(os.path.join(r, "etc", "hostname"), "w") as f:
                f.write(hostname + "\n")
            with open(os.path.join(r, "etc", "passwd"), "w") as f:
                f.write("root:x:0:0::/root:/bin/bash\nalex:x:1000:1000::/home/alex:/bin/bash\n")
                if station_user:
                    f.write(f"{account}:x:1001:1001::/home/user:/bin/bash\n")
            if wg:
                open(os.path.join(r, "etc", "wireguard", "wg0.conf"), "w").close()
            if marker:
                os.makedirs(os.path.join(r, "var", "lib", "station-setup"))
                with open(os.path.join(r, "var", "lib", "station-setup", "become-done"), "w") as f:
                    f.write("become-gangleri done 2026-11-26T00:00:00Z\ncommit abc1234\n")
            cls.roots[name] = r
        root("fresh")                                            # a fresh install
        root("gangleri", "gangleri", wg=True, station_user=True)         # Gangleri today: no marker
        root("marker_only", marker=True)                         # marker, identity not visible
        root("partial", "gangleri", wg=True)                     # no station account
        cls.protected = {"fresh": False, "gangleri": True, "marker_only": True, "partial": False}

    def become(self, root, *extra):
        return subprocess.run(["bash", BECOME, "--target-root", self.roots[root], "--i-am-testing",
                               "--dry-run", *extra], capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL)

    def test_already_setup(self):
        for name, prot in self.protected.items():
            with self.subTest(root=name):
                r = subprocess.run(["bash", "-c", 'R=$1; set --; source "$0" || exit 99; already_setup "$R"',
                                    BECOME, self.roots[name]], capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0 if prot else 1)

    def test_become_refuses_a_station_that_exists(self):
        """The real flow, up to its root check: the guard comes first and changes nothing."""
        for name, prot in self.protected.items():
            with self.subTest(root=name):
                before = sorted(os.walk(self.roots[name]))
                r = self.become(name)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                if prot:
                    self.assertIn("this station is already set up; its files now belong to their lanes", r.stderr)
                    self.assertNotIn("run it as root", r.stderr)
                else:
                    self.assertNotIn("already set up", r.stdout + r.stderr)
                    self.assertIn("run it as root", r.stderr)    # past the guard
                self.assertEqual(sorted(os.walk(self.roots[name])), before)

    def test_force_rebootstrap_passes_the_guard(self):
        for name in ("gangleri", "marker_only"):
            with self.subTest(root=name):
                r = self.become(name, "--force-rebootstrap")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("--force-rebootstrap: this station is already set up", r.stdout)
                self.assertNotIn("already set up; its files", r.stderr)
                self.assertIn("run it as root", r.stderr)        # past the guard
        r = subprocess.run(["bash", BECOME, "--packages", "nfs-kernel-server", "--force-rebootstrap"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 1)

    def test_force_rebootstrap_is_documented_as_destructive(self):
        r = subprocess.run(["bash", BECOME, "--help"], capture_output=True, text=True, timeout=30)
        self.assertIn("--force-rebootstrap", r.stdout)
        self.assertIn("DESTRUCTIVE", r.stdout)

    def test_marker_written_by_write_marker(self):
        import tempfile
        r0 = tempfile.mkdtemp(prefix="marker.", dir=self.base)
        r = subprocess.run(["bash", "-c", 'R=$1; set --; source "$0" || exit 99; write_marker "$R" abc1234',
                            BECOME, r0], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(r0, "var", "lib", "station-setup", "become-done")) as f:
            text = f.read()
        self.assertRegex(text, r"^become-gangleri done \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\ncommit abc1234\n$")

    def test_marker_only_on_a_real_run(self):
        """Written only when REAL=1, and REAL is 0 in a dry run and in target-root mode."""
        with open(BECOME) as f:
            src = f.read()
        self.assertEqual(src.count("write_marker \"\""), 1)
        gate = src.split('write_marker ""', 1)[0].rsplit("\n", 4)
        self.assertIn('if [ "$REAL" = 1 ]; then', "\n".join(gate))
        self.assertIn('REAL=1; { [ "$DRY" = 1 ] || [ -n "$T" ]; } && REAL=0', src)
        # And a dry run on a fresh target root ends before any marker exists.
        self.become("fresh")
        self.assertFalse(os.path.exists(os.path.join(self.roots["fresh"], "var", "lib", "station-setup")))

    def test_station_setup_identity_present(self):
        for name, prot in self.protected.items():
            with self.subTest(root=name):
                self.assertEqual(sh(f'BECOME={BECOME}; identity_present {self.roots[name]}')[0], 0 if prot else 1)

    def stage1(self, identity, stick):
        """Run stage1's own text with stubs: does it call become (bash) at all?"""
        with open(SCRIPT) as f:
            src = f.read()
        body = "stage1() {" + src.split("\nstage1() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        stubs = f"""
say() {{ echo "SAY $*"; }}
set_stage() {{ echo "STAGE $1 $2"; }}
health() {{ echo HEALTH; }}
stage1_safety() {{ echo SAFETY_CHECKED; }}
stage1_lan() {{ echo LAN_CHECKED; }}
ask() {{ return 0; }}
identity_present() {{ return {0 if identity else 1}; }}
find_stick_become() {{ {'echo /fake/stick/greybeard/become-gangleri.sh' if stick else 'return 1'}; }}
bash() {{ echo "BECOME_CALLED $*" >> "$WORK/calls"; [ "$1" = /fake/stick/greybeard/become-gangleri.sh ] && [ "${{2:-}}" = --dry-run ] && echo '[become-gangleri] changes: 9'; return 0; }}
DRY=0 WORK=$(mktemp -d) STATION_HOSTNAME=gangleri STATION_USER=user REBOOT_PENDING=0
"""
        r = subprocess.run(["bash", "-c", stubs + body + 'stage1; cat "$WORK/calls" 2>/dev/null; command rm -rf "$WORK"'],
                           capture_output=True, text=True, timeout=30)
        return r.stdout

    def test_stage1_never_calls_become_on_a_station(self):
        for stick in (True, False):
            with self.subTest(stick=stick):
                out = self.stage1(identity=True, stick=stick)
                self.assertNotIn("BECOME_CALLED", out)
                self.assertIn("STAGE 1 DONE", out)
                self.assertIn("HEALTH", out)
                self.assertIn("SAFETY_CHECKED", out)
                self.assertIn("LAN_CHECKED", out)

    def test_stage1_calls_become_on_a_fresh_install(self):
        out = self.stage1(identity=False, stick=True)
        self.assertIn("BECOME_CALLED /fake/stick/greybeard/become-gangleri.sh --dry-run", out)
        self.assertIn("BECOME_CALLED /fake/stick/greybeard/become-gangleri.sh\n", out)
        out = self.stage1(identity=False, stick=False)
        self.assertNotIn("BECOME_CALLED", out)
        self.assertIn("STAGE 1 BLOCKED", out)


class ModemManagerSafety(unittest.TestCase):
    """A station never runs ModemManager: its probe can key the radio via the SCU-17 (Finding 10)."""

    def test_become_masks_it_first(self):
        with open(BECOME) as f:
            src = f.read()
        mm = src.index("\nstep modemmanager\n")
        self.assertLess(mm, src.index("\nstep firewall\n"))
        self.assertLess(mm, src.index("\nstep packages\n"))
        self.assertLess(mm, src.index("\nstep units\n"))
        block = src[mm:src.index("\nstep firewall\n")]
        self.assertIn("host systemctl mask --now ModemManager.service", block)
        self.assertIn('say "ModemManager: masking it', block)
        # In the bootstrap, nothing runs before it but the checks: no step comes earlier.
        self.assertEqual(src[:mm].count("\nstep "), 0)

    def test_mm_ok(self):
        for en, ac, want in (("masked", "inactive", 0), ("masked", "", 0), ("masked", "active", 1),
                             ("enabled", "active", 1), ("disabled", "inactive", 1), ("", "", 1),
                             ("masked", "activating", 1)):
            with self.subTest(enabled=en, active=ac):
                self.assertEqual(sh(f'mm_ok "{en}" "{ac}"')[0], want)

    def run_safety(self, state, answer, dry=0):
        """stage1_safety and act, as the script has them, with systemctl and ask stubbed."""
        with open(SCRIPT) as f:
            src = f.read()
        fn = lambda name: name + "() {" + src.split("\n" + name + "() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        stubs = f"""
W=$(mktemp -d); printf '%s\\n' '{state}' > "$W/state"
say() {{ echo "SAY $*"; }}
ask() {{ echo ASKED >> "$W/log"; return {0 if answer else 1}; }}
systemctl() {{
  echo "systemctl $*" >> "$W/log"
  case $1 in
    is-enabled) cut -d' ' -f1 "$W/state" ;;
    is-active) cut -d' ' -f2 "$W/state" ;;
    mask) echo "masked inactive" > "$W/state" ;;
  esac
}}
DRY={dry}; SAFETY=()
"""
        body = stubs + fn("act") + fn("stage1_safety") + \
            'stage1_safety; echo "RC $?"; echo "SAFETY ${#SAFETY[@]}"; cat "$W/log" 2>/dev/null; cat "$W/state"; command rm -rf "$W"'
        r = subprocess.run(["bash", "-c", 'source "$0" || exit 99\n' + body, SCRIPT],
                           capture_output=True, text=True, timeout=30)
        return r.stdout

    def test_masked_is_ok_and_asks_nothing(self):
        out = self.run_safety("masked inactive", answer=True)
        self.assertIn("ModemManager masked", out)
        self.assertNotIn("ASKED", out)
        self.assertNotIn("systemctl mask", out)
        self.assertIn("SAFETY 0", out)

    def test_unmasked_and_no_changes_nothing(self):
        out = self.run_safety("enabled active", answer=False)
        self.assertIn("SAY     SAFETY ModemManager is enabled and active", out)
        self.assertIn("ASKED", out)
        self.assertNotIn("systemctl mask", out)
        self.assertIn("SAFETY 1", out)
        self.assertTrue(out.rstrip().endswith("enabled active"))

    def test_unmasked_and_yes_masks_and_rechecks(self):
        out = self.run_safety("enabled active", answer=True)
        self.assertIn("systemctl mask --now ModemManager.service", out)
        log = out.split("SAFETY 0", 1)[1]
        self.assertLess(log.index("systemctl mask"), log.rindex("systemctl is-enabled"))   # re-checked
        self.assertIn("RC 0", out)
        self.assertTrue(out.rstrip().endswith("masked inactive"))

    def test_dry_run_changes_nothing(self):
        out = self.run_safety("enabled active", answer=True, dry=1)
        self.assertIn("would run: systemctl mask --now ModemManager.service", out)
        self.assertNotIn("systemctl mask --now", out.split("SAFETY", 2)[-1].split("\n", 1)[1])
        self.assertIn("SAFETY 1", out)
        self.assertTrue(out.rstrip().endswith("enabled active"))

    def test_safety_first_in_stage1_and_in_the_summary(self):
        with open(SCRIPT) as f:
            src = f.read()
        st1 = src.split("\nstage1() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(st1.index("stage1_safety"), st1.index("identity_present"))
        summary = src.split("stage 5: summary", 1)[1]
        self.assertLess(summary.index('"${#SAFETY[@]}" -gt 0'), summary.index('"${#NEXT[@]}" -gt 0'))


class DecodeChain(unittest.TestCase):
    """Stage 1 health: the decode chain runs on the station; munin is not in it."""
    NEW = ("ale-scan enabled active\nale-engine enabled active\nale-lqa enabled active\n"
           "ale-health.timer enabled active\nale-catchup.timer enabled active\n"
           "ale-engine-link disabled inactive\n")

    def lines(self, states, listen=1):
        rc, out = sh(f'decode_chain {listen}', states)
        self.assertEqual(rc, 0)
        return out.splitlines()

    def test_new_chain_all_ok(self):
        out = self.lines(self.NEW)
        for u in ("ale-scan", "ale-engine", "ale-lqa", "ale-health.timer", "ale-catchup.timer"):
            self.assertIn(f"ok {u} enabled and active", out)
        self.assertIn("ok ale-engine listening on 127.0.0.1:7373", out)
        self.assertIn("ok ale-engine-link not active", out)
        self.assertEqual([l for l in out if not l.startswith("ok ")], [])

    def test_a_unit_down_or_disabled_is_a_check(self):
        out = self.lines(self.NEW.replace("ale-lqa enabled active", "ale-lqa disabled inactive")
                         .replace("ale-catchup.timer enabled active", "ale-catchup.timer enabled inactive"))
        self.assertIn("check ale-lqa is disabled and inactive (want enabled and active)", out)
        self.assertIn("check ale-catchup.timer is enabled and inactive (want enabled and active)", out)
        out = self.lines(self.NEW.replace("ale-health.timer enabled active\n", ""))
        self.assertIn("check ale-health.timer is unknown and unknown (want enabled and active)", out)

    def test_7373_not_listening_is_a_check(self):
        self.assertIn("check nothing listens on 127.0.0.1:7373 alone (ale-engine)", self.lines(self.NEW, listen=0))

    def test_running_link_is_a_note_not_ok(self):
        out = self.lines(self.NEW.replace("ale-engine-link disabled inactive", "ale-engine-link enabled active"))
        self.assertIn("note ale-engine-link is running: the decode chain no longer needs it", out)
        self.assertFalse([l for l in out if l.startswith("ok ale-engine-link")])
        out = self.lines(self.NEW.replace("ale-engine-link disabled inactive", "ale-engine-link enabled inactive"))
        self.assertIn("note ale-engine-link is enabled (want disabled); not running", out)

    def test_old_chain_is_a_note_not_a_failure(self):
        old = ("ale-scan enabled active\nale-engine not-found inactive\nale-lqa not-found inactive\n"
               "ale-health.timer not-found inactive\nale-catchup.timer not-found inactive\n"
               "ale-engine-link enabled active\n")
        out = self.lines(old, listen=0)
        self.assertEqual(out, ["note decode chain still goes through munin (ale-engine-link active, no local ale-engine)",
                               "ok ale-scan active"])

    def test_no_munin_check_and_no_safety_in_health(self):
        with open(SCRIPT) as f:
            src = f.read()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"(ping|ssh|nc|curl|getent|host|nslookup)\b[^\n]*munin", code, re.I))
        health = src.split("\nhealth() {", 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("SAFETY", health)
        self.assertNotIn("ask ", health)
        self.assertNotIn("act ", health)
        self.assertIn("decode_chain", health)


class StoreShare(unittest.TestCase):
    """Stage 3: the store over the station LAN to BIG_BRAIN_ADDRS, firewalled (Finding 11)."""
    UPLINK_ROUTES = "default via 198.51.100.1 dev eno1 proto dhcp src 198.51.100.40 metric 50\n"

    def fn(self, name):
        with open(SCRIPT) as f:
            src = f.read()
        return name + "() {" + src.split("\n" + name + "() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"

    def test_variable_block(self):
        with open(SCRIPT) as f:
            src = f.read()
        block = src.split("# ---- this station: change these for another box", 1)[1].split("# ----", 1)[0]
        self.assertRegex(block, r"(?m)^BIG_BRAIN_ADDRS=\(198\.51\.100\.238\)")
        self.assertRegex(block, r"(?m)^WG_ADDR=192\.0\.2\.23 ")
        # the LAN values are in lan.conf (the bare network/lan.conf), never in the script
        self.assertNotRegex(src, r"(?m)^\s*(SAGA_)?LAN_ADDR=[0-9]")
        self.assertRegex(src, r"(?m)^LAN_CONF=/etc/greybeard-ale/lan\.conf ")
        self.assertNotRegex(src, r"(?m)^STORE_IF=")

    def test_valid_ipv4(self):
        for a, want in (("198.51.100.238", 0), ("10.0.0.1", 0), ("256.1.1.1", 1), ("192.168.5", 1),
                        ("198.51.100.0/24", 1), ("munin", 1), ("", 1), ("1.2.3.4 5.6.7.8", 1)):
            with self.subTest(addr=a):
                self.assertEqual(sh(f'valid_ipv4 "{a}"')[0], want)

    def test_export_line_one_and_two_addresses(self):
        opts = "(rw,sync,no_subtree_check,all_squash,anonuid=1001,anongid=1002,sec=sys)"
        rc, out = sh('store_exports 1001 1002 198.51.100.238')
        self.assertEqual(rc, 0)
        lines = [l for l in out.splitlines() if not l.startswith("#")]
        self.assertEqual(lines, ["/srv/greybeard-store 198.51.100.238" + opts])
        rc, out = sh('store_exports 1001 1002 198.51.100.238 198.51.100.40')
        lines = [l for l in out.splitlines() if not l.startswith("#")]
        self.assertEqual(lines, ["/srv/greybeard-store 198.51.100.238" + opts + " 198.51.100.40" + opts])
        for bad in ('store_exports 1001 1002', 'store_exports 1001 1002 198.51.100.0/24',
                    'store_exports x 1002 198.51.100.238', 'store_exports 1001 1002 munin'):
            with self.subTest(call=bad):
                self.assertNotEqual(sh(bad)[0], 0)

    def test_export_clients(self):
        out = ("/srv/greybeard-store\n\t\t198.51.100.238(sync,wdelay,hide,no_subtree_check,sec=sys,rw,secure,root_squash,all_squash)\n"
               "/srv/greybeard-store\n\t\t198.51.100.40(sync,rw,all_squash)\n"
               "/srv/other\t10.0.0.9(rw)\n")
        self.assertEqual(sh('export_clients /srv/greybeard-store', out)[1], "198.51.100.238\n198.51.100.40\n")
        self.assertEqual(sh('export_clients /srv/greybeard-store', "")[1], "")

    def test_uplink_if(self):
        routes = self.UPLINK_ROUTES + "default via 10.0.0.1 dev wlp2s0 proto dhcp metric 600\n"
        self.assertEqual(sh('uplink_if', routes)[1], "eno1\n")
        self.assertEqual(sh('uplink_if', "")[1], "")

    RULES_OLD = "\n".join([
        "*filter",
        "### tuple ### allow tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_wg0 comment=737368",
        "-A ufw-user-input -i wg0 -p tcp --dport 22 -j ACCEPT",
        "### tuple ### allow udp 67 0.0.0.0/0 68 0.0.0.0/0 in_eno1 comment=73746f72652044484350",
        "-A ufw-user-input -i eno1 -p udp --dport 67 --sport 68 -j ACCEPT",
        "### tuple ### allow tcp 2049 10.77.0.1 any 10.77.0.0/24 in_eno1 comment=73746f7265204e46537634",
        "-A ufw-user-input -i eno1 -p tcp -d 10.77.0.1 --dport 2049 -s 10.77.0.0/24 -j ACCEPT",
        "### tuple ### allow tcp 8080 0.0.0.0/0 any 198.51.100.0/24 in_eno1",
        "COMMIT",
    ]) + "\n"

    def test_ufw_audit_old_rules(self):
        out = sh('ufw_store_audit eno1 198.51.100.238', self.RULES_OLD)[1].splitlines()
        self.assertEqual(sorted(out), ["missing 198.51.100.238", "old dhcp", "old nfs"])

    def test_ufw_audit_wanted_rules_only_those_addresses_on_the_uplink(self):
        good = self.RULES_OLD.replace(
            "### tuple ### allow udp 67", "### tuple ### allow tcp 2049 0.0.0.0/0 any 198.51.100.238 in_eno1 comment=7374\n#x allow udp 67")
        good = "\n".join(l for l in good.splitlines() if "10.77.0" not in l and not l.startswith("#x")) + "\n"
        self.assertEqual(sh('ufw_store_audit eno1 198.51.100.238', good)[1], "")
        # Two big brains: the second one missing.
        self.assertEqual(sh('ufw_store_audit eno1 198.51.100.238 198.51.100.40', good)[1], "missing 198.51.100.40\n")
        # The rule on another interface is not the wanted one, and is an extra.
        wrong_if = good.replace("in_eno1 comment=7374", "in_wlp2s0 comment=7374")
        out = sh('ufw_store_audit eno1 198.51.100.238', wrong_if)[1].splitlines()
        self.assertIn("missing 198.51.100.238", out)
        self.assertIn("extra allow tcp 2049 0.0.0.0/0 any 198.51.100.238 in_wlp2s0", out)
        # A 2049 rule from a subnet is an extra, never accepted.
        subnet = good + "### tuple ### allow tcp 2049 0.0.0.0/0 any 198.51.100.0/24 in_eno1\n"
        self.assertIn("extra allow tcp 2049 0.0.0.0/0 any 198.51.100.0/24 in_eno1",
                      sh('ufw_store_audit eno1 198.51.100.238', subnet)[1].splitlines())

    # Gangleri's rules on 2026-12-03 (Alex: "USE THE LAN"), v4 then v6.
    RULES_LIVE = "\n".join([
        "### tuple ### allow tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_wg0 comment=737368",
        "### tuple ### allow tcp 2049 0.0.0.0/0 any 198.51.100.238 in_eno1 comment=7374",
        "### tuple ### allow tcp 22 0.0.0.0/0 any 198.51.100.241 in_eno1 comment=7373682066",
        "### tuple ### allow tcp 22 ::/0 any ::/0 in_wg0 comment=737368",
    ]) + "\n"
    SSH = 'ufw_ssh_audit eno1 198.51.100.241'

    def test_ufw_ssh_audit_live_rules(self):
        self.assertEqual(sh(self.SSH, self.RULES_LIVE), (0, ""))
        # The 2049 audit is not disturbed by the ssh rule.
        self.assertEqual(sh('ufw_store_audit eno1 198.51.100.238', self.RULES_LIVE)[1], "")

    def test_ufw_ssh_audit_missing(self):
        self.assertEqual(sh(self.SSH, self.RULES_OLD)[1], "missing saga\n")
        no_wg = "".join(l + "\n" for l in self.RULES_LIVE.splitlines() if "in_wg0" not in l)
        self.assertEqual(sh(self.SSH, no_wg)[1], "missing wg0\n")
        self.assertEqual(sh(self.SSH, "")[1], "missing wg0\nmissing saga\n")
        # Only the v6 twin on wg0 is not enough.
        v6 = "### tuple ### allow tcp 22 ::/0 any ::/0 in_wg0\n"
        self.assertEqual(sh(self.SSH, v6)[1], "missing wg0\nmissing saga\n")

    def test_ufw_ssh_audit_nothing_broader(self):
        extras = {
            "### tuple ### allow tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_eno1 comment=78": "allow tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_eno1",
            "### tuple ### allow tcp 22 0.0.0.0/0 any 198.51.100.0/24 in_eno1": "allow tcp 22 0.0.0.0/0 any 198.51.100.0/24 in_eno1",
            "### tuple ### allow tcp 22 0.0.0.0/0 any 198.51.100.241 in_wlp2s0": "allow tcp 22 0.0.0.0/0 any 198.51.100.241 in_wlp2s0",
            "### tuple ### allow tcp 22 0.0.0.0/0 any 198.51.100.40 in_eno1": "allow tcp 22 0.0.0.0/0 any 198.51.100.40 in_eno1",
            "### tuple ### allow tcp 22 0.0.0.0/0 any 0.0.0.0/0 in": "allow tcp 22 0.0.0.0/0 any 0.0.0.0/0 in",
            "### tuple ### allow any 22 0.0.0.0/0 any 198.51.100.241 in_eno1": "allow any 22 0.0.0.0/0 any 198.51.100.241 in_eno1",
            "### tuple ### allow tcp 22 ::/0 any ::/0 in_eno1": "allow tcp 22 ::/0 any ::/0 in_eno1",
            "### tuple ### limit tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_eno1": "limit tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_eno1",
            "### tuple ### allow tcp 20:30 0.0.0.0/0 any 0.0.0.0/0 in_eno1": "allow tcp 20:30 0.0.0.0/0 any 0.0.0.0/0 in_eno1",
            "### tuple ### allow tcp 80,22 0.0.0.0/0 any 0.0.0.0/0 in_eno1": "allow tcp 80,22 0.0.0.0/0 any 0.0.0.0/0 in_eno1",
            "### tuple ### allow any any 0.0.0.0/0 any 198.51.100.0/24 in_eno1": "allow any any 0.0.0.0/0 any 198.51.100.0/24 in_eno1",
        }
        for rule, want in extras.items():
            with self.subTest(rule=rule):
                self.assertEqual(sh(self.SSH, self.RULES_LIVE + rule + "\n")[1], "extra " + want + "\n")
        # Rules that do not take in 22 are not this audit's.
        for rule in ("### tuple ### allow tcp 8080 0.0.0.0/0 any 198.51.100.0/24 in_eno1",
                     "### tuple ### allow tcp 2200:2300 0.0.0.0/0 any 0.0.0.0/0 in_eno1",
                     "### tuple ### deny tcp 22 0.0.0.0/0 any 0.0.0.0/0 in_eno1"):
            with self.subTest(rule=rule):
                self.assertEqual(sh(self.SSH, self.RULES_LIVE + rule + "\n")[1], "")

    def run_stage3(self, todo_before, todo_after="", rules=None, dhcp_enabled="disabled", dry=0, answer=True, lan_bad=""):
        """stage3's own text, with the system stubbed: what does it run?"""
        rules = self.RULES_OLD if rules is None else rules
        body = f"""
W=$(mktemp -d); printf '%b' {repr(rules)} > "$W/user.rules"; N=0
S3_DHCP=greybeard-store-dhcp.service; S3_EXPORTS=/etc/exports.d/greybeard-store.exports
ip() {{ printf '%s' '{self.UPLINK_ROUTES}'; }}
act() {{ echo "ACT $*"; }}
ask() {{ echo "ASK $1 $2"; return {0 if answer else 1}; }}
put_file() {{ echo "PUT $2"; }}
say() {{ echo "SAY $*"; }}
set_stage() {{ echo "STAGE $1 $2 | $3"; }}
station_uid() {{ echo 1001; }}; station_gid() {{ echo 1001; }}
ufw_active() {{ return 0; }}
ufw() {{ echo "Status: active"; echo "Default: deny (incoming), allow (outgoing), deny (routed)"; }}
systemctl() {{ case $1 in is-enabled) [ "$2" = {repr("greybeard-store-dhcp.service")} ] && echo {dhcp_enabled} || echo enabled ;; is-active) echo inactive ;; esac; }}
s3_missing_pkgs() {{ :; }}
s3_link_autoconnect() {{ echo no; }}
s3_profile_delete() {{ :; }}
ufw_rules() {{ cat "$W/user.rules"; }}
s3_todo() {{ echo x >> "$W/n"; if [ "$(wc -l < "$W/n")" = 1 ]; then printf '%b' {repr(todo_before)}; else printf '%b' {repr(todo_after)}; fi; }}
declare -A ST; ST[2]=DONE; DRY={dry}; WORK=$W; STORE_MNT=/srv/greybeard-store; STAGING={STAGING}
BIG_BRAIN_ADDRS=(198.51.100.238); SAGA_LAN_ADDR=198.51.100.241; LAN_BAD={lan_bad!r}
""" + self.fn("s3_files") + self.fn("stage3").replace("/etc/ufw/user.rules", '"$W/user.rules"') + \
            'stage3; command rm -rf "$W"'
        return sh(body)[1]

    def test_stage3_blocked_without_lan_conf(self):
        """saga's LAN address comes from lan.conf's ssh-from-lan: without it, stage 3 changes nothing."""
        out = self.run_stage3(todo_before="ufw ssh missing saga\n", lan_bad="no lan.conf: not at /etc/greybeard-ale/lan.conf")
        self.assertIn("STAGE 3 BLOCKED | saga's LAN address (lan.conf's ssh-from-lan) is unknown: no lan.conf", out)
        for bad in ("ASK", "ACT", "PUT"):
            self.assertNotIn(bad + " ", out)

    def test_stage3_done_when_all_checks_pass_asks_and_changes_nothing(self):
        out = self.run_stage3(todo_before="")
        self.assertIn("STAGE 3 DONE", out)
        for bad in ("ASK", "ACT", "PUT"):
            self.assertNotIn(bad + " ", out)

    def test_stage3_not_done_while_any_check_fails(self):
        out = self.run_stage3(todo_before="ufw missing 198.51.100.238\n",
                              todo_after="a DHCP server listens on 0.0.0.0:67\n")
        self.assertIn("STAGE 3 BLOCKED | still not done: a DHCP server listens on 0.0.0.0:67", out)
        self.assertNotIn("STAGE 3 DONE", out)

    def test_stage3_one_question_then_the_changes(self):
        out = self.run_stage3(todo_before="ufw missing 198.51.100.238\nufw old nfs\nufw old dhcp\n")
        self.assertEqual(out.count("ASK "), 1)
        self.assertIn("ASK Y Share the store with 198.51.100.238 over the LAN (eno1)", out)
        acts = [l for l in out.splitlines() if l.startswith("ACT ")]
        self.assertIn("ACT ufw allow in on eno1 proto tcp from 198.51.100.238 to any port 2049 comment store NFSv4 to the big brain", acts)
        # ssh from saga on the LAN: added, because Gangleri's old rules lack it. wg0 is there already.
        ssh = [l for l in acts if l.startswith("ACT ufw allow") and "port 22 " in l + " "]
        self.assertEqual(ssh, ["ACT ufw allow in on eno1 proto tcp from 198.51.100.241 to any port 22 comment ssh from saga on the LAN"])
        # The old rules: exactly these two deletes, nothing else deleted.
        deletes = [l for l in acts if l.startswith("ACT ufw delete")]
        self.assertEqual(deletes, ["ACT ufw delete allow in on eno1 proto tcp from 10.77.0.0/24 to 10.77.0.1 port 2049",
                                   "ACT ufw delete allow in on eno1 proto udp from any port 68 to any port 67"])
        self.assertIn("PUT /etc/exports.d/greybeard-store.exports", out)
        self.assertIn("ACT systemctl restart nfs-server.service", acts)
        self.assertIn("STAGE 3 DONE", out)
        self.assertLess(out.index("ASK "), out.index("ACT "))

    def test_stage3_ssh_rules_only_when_missing(self):
        out = self.run_stage3(todo_before="ufw missing 198.51.100.238\n", rules=self.RULES_LIVE)
        self.assertEqual([l for l in out.splitlines() if l.startswith("ACT ufw allow") and " port 22 " in l], [])
        out = self.run_stage3(todo_before="ufw ssh missing wg0\nufw ssh missing saga\n", rules="")
        ssh = [l for l in out.splitlines() if l.startswith("ACT ufw allow") and " port 22 " in l]
        self.assertEqual(ssh, ["ACT ufw allow in on wg0 to any port 22 proto tcp comment ssh from the mesh only",
                               "ACT ufw allow in on eno1 proto tcp from 198.51.100.241 to any port 22 comment ssh from saga on the LAN"])

    def test_stage3_never_widens_ssh(self):
        with open(SCRIPT) as f:
            src = f.read()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        for line in code.splitlines():
            if re.search(r"\bufw (allow|limit)\b", line) and re.search(r"port 22\b", line):
                with self.subTest(line=line.strip()):
                    self.assertTrue("in on wg0" in line or 'from "$SAGA_LAN_ADDR"' in line, line)

    def test_old_rule_removal_only_when_present(self):
        rules = "\n".join(l for l in self.RULES_OLD.splitlines() if "10.77.0" not in l) + "\n"
        out = self.run_stage3(todo_before="ufw old dhcp\n", rules=rules)
        deletes = [l for l in out.splitlines() if l.startswith("ACT ufw delete")]
        self.assertEqual(deletes, ["ACT ufw delete allow in on eno1 proto udp from any port 68 to any port 67"])

    def test_no_without_a_yes(self):
        out = self.run_stage3(todo_before="ufw missing 198.51.100.238\n", answer=False)
        self.assertIn("STAGE 3 TODO | not done: you said no", out)
        for bad in ("ACT", "PUT"):
            self.assertNotIn(bad + " ", out)

    def test_dhcp_never_enabled(self):
        """SAFETY: the store DHCP is never installed, enabled, started or restarted."""
        with open(SCRIPT) as f:
            src = f.read()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"systemctl (enable|start|restart|reenable|unmask)[^\n]*(S3_DHCP|greybeard-store-dhcp)", code))
        self.assertNotIn("greybeard-store-dhcp.service|/etc", code)       # never installed
        self.assertNotIn("dnsmasq", code)
        # An enabled one is disabled, after the yes.
        out = self.run_stage3(todo_before="greybeard-store-dhcp.service is enabled (the retired link's DHCP)\n",
                              dhcp_enabled="enabled")
        self.assertIn("ACT systemctl disable --now greybeard-store-dhcp.service", out)
        for line in out.splitlines():
            if line.startswith("ACT systemctl") and "greybeard-store-dhcp" in line:
                self.assertRegex(line, r"systemctl (disable|stop)")

    def test_store_link_never_set_to_autoconnect(self):
        with open(SCRIPT) as f:
            src = f.read()
        self.assertIsNone(re.search(r"connection\.autoconnect (yes|true)", src))
        self.assertIn("ask N \"Delete the old store-link profile", src)

    def test_dry_run_changes_nothing(self):
        out = self.run_stage3(todo_before="ufw missing 198.51.100.238\nufw old nfs\n", dry=1)
        self.assertIn("STAGE 3 TODO", out)
        # act and put_file are stubs here; in the script they print and do nothing when DRY=1.
        with open(SCRIPT) as f:
            src = f.read()
        self.assertIn('if [ "$DRY" = 1 ]; then say "  would run:', src.split("\nact() {", 1)[1].split("\n}\n", 1)[0])

    def test_health_reports_uplink_and_wifi_fallback(self):
        with open(SCRIPT) as f:
            src = f.read()
        health = src.split("\nhealth() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("LAN uplink:", health)
        self.assertIn('note+=("gangleri-wifi-fallback', health)


class Scu17Holders(unittest.TestCase):
    """Stage 1 health: who holds the SCU-17's serial ports, read only (Finding 10)."""

    def setUp(self):
        import tempfile
        os.makedirs(TMP, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix="scu17.", dir=TMP)

    def sysfs(self, devices):
        """devices: {tty: (vendor, product)}. Builds class/tty/<tty>/device -> the USB interface."""
        sys_ = os.path.join(self.root, "sys")
        for i, (tty, (vid, pid)) in enumerate(devices.items()):
            usb = os.path.join(sys_, "devices", "pci0000:00", "usb1", f"1-{i + 1}")
            intf = os.path.join(usb, f"1-{i + 1}:1.0")
            os.makedirs(os.path.join(intf, tty), exist_ok=True)
            for name, val in (("idVendor", vid), ("idProduct", pid)):
                with open(os.path.join(usb, name), "w") as f:
                    f.write(val + "\n")
            cls = os.path.join(sys_, "class", "tty", tty)
            os.makedirs(cls, exist_ok=True)
            os.symlink(intf, os.path.join(cls, "device"))
        os.makedirs(os.path.join(sys_, "class", "tty", "ttyS0"), exist_ok=True)   # no device link
        return sys_

    def proc(self, procs):
        """procs: {pid: (comm, [fd targets])}."""
        pr = os.path.join(self.root, "proc")
        for pid, (comm, targets) in procs.items():
            d = os.path.join(pr, str(pid), "fd")
            os.makedirs(d)
            with open(os.path.join(pr, str(pid), "comm"), "w") as f:
                f.write(comm + "\n")
            for n, tgt in enumerate(targets):
                os.symlink(tgt, os.path.join(d, str(n)))
        os.makedirs(os.path.join(pr, "self"), exist_ok=True)
        return pr

    SCU = {"ttyUSB0": ("10c4", "ea70"), "ttyUSB1": ("10c4", "ea70"), "ttyACM0": ("2341", "0069")}

    def test_ttys_found_by_vendor_and_product(self):
        sys_ = self.sysfs(self.SCU)
        self.assertEqual(sh(f'scu17_ttys {sys_}')[1].split(), ["ttyUSB0", "ttyUSB1"])

    def test_no_scu17(self):
        sys_ = self.sysfs({"ttyACM0": ("2341", "0069"), "ttyUSB0": ("10c4", "ea60")})
        pr = self.proc({})
        self.assertEqual(sh(f'scu17_report {sys_} {pr} /dev')[1], "note no SCU-17 attached\n")

    def test_not_held(self):
        sys_ = self.sysfs(self.SCU)
        pr = self.proc({100: ("bash", ["/dev/pts/0", "/dev/ttyACM0"]), 200: ("python3", ["/dev/null"])})
        self.assertEqual(sh(f'scu17_report {sys_} {pr} /dev')[1], "ok SCU-17 serial ports not held (ttyUSB0 ttyUSB1)\n")

    def test_holders_reported(self):
        sys_ = self.sysfs(self.SCU)
        pr = self.proc({311: ("ModemManager", ["/dev/ttyUSB0", "/dev/ttyUSB1"]),
                        412: ("rigctld", ["socket:[1]", "/dev/ttyUSB0"]),
                        500: ("gps_pps.py", ["/dev/ttyACM0"])})
        out = sh(f'scu17_report {sys_} {pr} /dev')[1].splitlines()
        self.assertEqual(out, ["note SCU-17 port ttyUSB0 held by ModemManager(311)",
                               "note SCU-17 port ttyUSB0 held by rigctld(412)",
                               "note SCU-17 port ttyUSB1 held by ModemManager(311)"])

    def test_never_opens_the_tty(self):
        """The 'tty' here is a FIFO: opening it would block, and the test would time out."""
        sys_ = self.sysfs({"ttyUSB0": ("10c4", "ea70")})
        dev = os.path.join(self.root, "dev")
        os.makedirs(dev)
        os.mkfifo(os.path.join(dev, "ttyUSB0"))
        pr = self.proc({77: ("holder", [os.path.join(dev, "ttyUSB0")])})
        r = subprocess.run(["bash", "-c", 'source "$0" || exit 99; scu17_report "$1" "$2" "$3"', SCRIPT, sys_, pr, dev],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.stdout, "note SCU-17 port ttyUSB0 held by holder(77)\n")

    def test_no_tty_open_anywhere_in_the_script(self):
        with open(SCRIPT) as f:
            code = [l for l in f.read().splitlines() if not l.lstrip().startswith("#")]
        text = "\n".join(code)
        # /dev/tty (the console, for the questions) is allowed; no /dev/ttyUSB, ttyACM, ttyS...
        self.assertIsNone(re.search(r"/dev/tty[A-Za-z0-9]", text))
        body = text.split("\nscu17_ttys() {", 1)[1].split("\nscu17_report() {", 1)[0]
        for bad in ("<", ">", "exec ", "stty", "open(", "dd ", "cat \"$fd", "cat \"$dev", "head ", "fuser"):
            self.assertNotIn(bad, body.replace("2>/dev/null", "").replace("<<<", ""), bad)

    def test_health_uses_it(self):
        with open(SCRIPT) as f:
            src = f.read()
        health = src.split("\nhealth() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("scu17_report /sys /proc /dev", health)


class Guards(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run(["bash", SCRIPT, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60, start_new_session=True)

    def test_refuses_here_at_the_host_check(self):
        for args in (("--dry-run",), (), ("--install",), ("--install", "--dry-run")):
            with self.subTest(args=args):
                r = self.run_script(*args)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("REFUSED, nothing changed: not the installed station terminal", r.stderr)
                self.assertNotIn("stage", r.stdout + r.stderr)

    def test_unknown_option(self):
        self.assertEqual(self.run_script("--erase").returncode, 2)

    def test_help(self):
        r = self.run_script("--help")
        self.assertEqual(r.returncode, 0)
        for want in ("--dry-run", "--install", "stage", "never reboots"):
            self.assertIn(want, r.stdout)

    def test_host_check_variables_in_one_block(self):
        with open(SCRIPT) as f:
            src = f.read()
        block = src.split("# ---- this station: change these for another box", 1)[1].split("# ----", 1)[0]
        self.assertRegex(block, r"(?m)^NVME_SERIAL=\S+")
        self.assertRegex(block, r"(?m)^DMI_PRODUCT=")
        self.assertEqual(len(re.findall(r"(?m)^NVME_SERIAL=", src)), 1)
        self.assertIn('--nvme-serial "$NVME_SERIAL" --dmi-product "$DMI_PRODUCT"', src)

    def test_receive_only_and_no_reboot(self):
        """No line of the script runs a reboot, or enables or runs anything that transmits."""
        with open(SCRIPT) as f:
            code = [l for l in f.read().splitlines() if not l.lstrip().startswith("#")]
        text = "\n".join(code)
        for bad in (r"\bact (systemctl )?(reboot|poweroff|shutdown)\b", r"^\s*(reboot|shutdown|poweroff)\b",
                    r"systemctl (reboot|poweroff)", r"\bgale[-_]tx\b", r"m110a", r"rigctl", r"hamlib",
                    r"gale[-_]key", r"--global enable"):
            self.assertIsNone(re.search(bad, text, re.M | re.I), bad)

    def test_stage4_only_checks_and_reroutes_nothing(self):
        """Stage 4 changes nothing: no file written, no command run, no app rerouted."""
        with open(SCRIPT) as f:
            src = f.read()
        body = src.split("# ---- stage 4:", 1)[1].split("# ---- run ----", 1)[0]
        for bad in ("put_file", "put_text", "act ", "install ", "chown", "chmod", "systemctl",
                    "gangleri.conf >", "sed -i", "tee "):
            self.assertNotIn(bad, body, bad)
        for gone in ("GALE_RSP2_TRACE", "ReadOnlyPaths", "ReadWritePaths", "50-greybeard-store.conf",
                     "BLOCKED_ROUTES", "PRUNE_FILES"):
            self.assertNotIn(gone, src, gone)
        for folder in ("words", "scan-log", "captures", "wwv-runs"):
            self.assertIn(folder, src.split("HOST_DIRS=(", 1)[1].split(")", 1)[0])
        self.assertIn("mktemp", body)
        self.assertIn('sudo -n -u "$STATION_USER"', body)

    def test_staging_starts_without_a_cable(self):
        """dnsmasq and nfsd must start while eno1 has no address (Finding 8)."""
        with open(os.path.join(STAGING, "dhcp", "greybeard-store-dhcp.conf")) as f:
            dhcp = [l.strip() for l in f if l.strip() and not l.startswith("#")]
        self.assertIn("bind-dynamic", dhcp)
        self.assertNotIn("bind-interfaces", dhcp)
        for want in ("interface=eno1", "except-interface=lo", "port=0"):
            self.assertIn(want, dhcp)
        with open(os.path.join(STAGING, "nfs", "nfs.conf.d-greybeard-store.conf")) as f:
            nfs = [l.strip() for l in f if l.strip() and not l.startswith("#")]
        self.assertFalse([l for l in nfs if l.startswith("host=")], nfs)
        for want in ("vers3=n", "udp=n", "tcp=y"):
            self.assertIn(want, nfs)
        with open(os.path.join(STAGING, "systemd", "nfs-server-requires-store.conf")) as f:
            self.assertIn("RequiresMountsFor=/srv/greybeard-store", f.read())
        with open(os.path.join(STAGING, "nfs", "greybeard-store.exports")) as f:
            self.assertIn("/srv/greybeard-store  10.77.0.0/24(", f.read())

    def test_stage2_alpm_before_the_store_is_used(self):
        with open(SCRIPT) as f:
            src = f.read()
        body = src.split("\nstage2() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(body.index("store_alpm"), body.index("store_ready"))
        self.assertLess(body.index("store_alpm"), body.index('"$STORE_FR"'))
        self.assertLess(body.index("STORE_RO"), body.index("store_ready"))
        self.assertIn("power the machine off fully", body)
        self.assertIn("fsck", body)

    def test_no_uror(self):
        """Nothing in station-setup depends on, or names, uror."""
        with open(SCRIPT) as f:
            self.assertNotIn("uror", f.read().lower())

    def test_become_check_host_and_packages_modes(self):
        # Reach the serial guard even on overlay and non-NVMe development hosts.
        fixture = """
        findmnt() {
            case "$3" in FSTYPE) echo ext4 ;; SOURCE) echo /dev/nvme0n1p2 ;; *) return 1 ;; esac
        }
        lsblk() {
            case "$3" in
                /dev/nvme0n1p2) echo 'nvme0n1 disk' ;;
                /dev/nvme0n1) echo FIXTURE ;;
                *) return 1 ;;
            esac
        }
        export -f findmnt lsblk
        exec bash "$0" "$@"
        """
        r = subprocess.run(["bash", "-c", fixture, BECOME, "--check-host",
                            "--nvme-serial", "NOT-THIS", "--dmi-product", "X"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 1)
        self.assertIn("nvme0n1 with serial 'FIXTURE', not voror's NVMe NOT-THIS", r.stderr)
        self.assertNotIn("mode:", r.stdout)
        r = subprocess.run(["bash", BECOME, "--packages", "nfs-kernel-server;reboot"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not a package name", r.stderr)
        r = subprocess.run(["bash", BECOME, "--nvme-serial", "X"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 1)
        self.assertIn("work only with --check-host or --packages", r.stderr)


class LanFixed(unittest.TestCase):
    """The station's LAN address is fixed, from its lan.conf (the bare network/lan.conf), never a DHCP lease:
    become-gangleri writes it, station-setup's stage 1 sets and checks it. Fixture addresses are from the
    documentation ranges (RFC 5737); no station value is in this file."""
    GOOD = ("# the station's LAN\n"
            "lan-connection = lan-eno1\n"
            "lan-addr = 192.0.2.20/24\n"
            "lan-gateway = 192.0.2.1   # the router\n"
            "lan-dns = 192.0.2.1, 198.51.100.53\n"
            "ssh-from-lan = 192.0.2.30\n")
    # nmcli 1.46 -t output, as Gangleri prints it (read 2026-12-03): a lease, and the fixed connection
    LEASE = ("ipv4.method:auto\nipv4.addresses:\nipv4.gateway:\nipv4.dns:\nIP4.ADDRESS[1]:192.0.2.20/24\n")
    FIXED = ("ipv4.method:manual\nipv4.addresses:192.0.2.20/24\nipv4.gateway:192.0.2.1\n"
             "ipv4.dns:198.51.100.53,192.0.2.1\nIP4.ADDRESS[1]:192.0.2.20/24\n")
    AUDIT = 'lan_audit 192.0.2.20/24 192.0.2.1 "192.0.2.1 198.51.100.53"'

    def test_lan_conf_get(self):
        for key, want in (("lan-connection", "lan-eno1\n"), ("lan-addr", "192.0.2.20/24\n"),
                          ("lan-gateway", "192.0.2.1\n"), ("lan-dns", "192.0.2.1, 198.51.100.53\n"),
                          ("ssh-from-lan", "192.0.2.30\n"), ("lan-mtu", "")):
            with self.subTest(key=key):
                self.assertEqual(bsh(f"lan_conf_get {key}", self.GOOD), (0, want))
        self.assertEqual(bsh("lan_conf_get lan-addr", "lan-addr=192.0.2.9/24\nlan-addr = 192.0.2.20/24\n"),
                         (0, "192.0.2.20/24\n"))

    def test_lan_conf_check_takes_the_good_file(self):
        self.assertEqual(bsh("lan_conf_check", self.GOOD), (0, ""))
        # station-setup asks become-gangleri's own function (one implementation)
        self.assertEqual(sh(f"BECOME={BECOME}; from_become lan_conf_check", self.GOOD), (0, ""))
        self.assertEqual(sh(f"BECOME={BECOME}; from_become lan_conf_get lan-gateway", self.GOOD), (0, "192.0.2.1\n"))
        # and a bad file is refused through it (the call is not lost to the source's set --)
        self.assertEqual(sh(f"BECOME={BECOME}; from_become lan_conf_check", "lan-addr = x\n")[0], 1)
        self.assertEqual(sh("BECOME=/nonexistent; from_become lan_conf_check", self.GOOD)[0], 2)

    def test_lan_conf_check_names_each_problem_never_a_value(self):
        def swap(key, value):
            return re.sub(rf"(?m)^{re.escape(key)} = .*$", f"{key} = {value}", self.GOOD)
        cases = (
            (self.GOOD.replace("lan-dns = 192.0.2.1, 198.51.100.53\n", ""), "lan-dns names no server"),
            (self.GOOD + "lan-mtu = 1500\n", "unknown key lan-mtu"),
            (self.GOOD + "lan-addr = 192.0.2.21/24\n", "lan-addr is given 2 times"),
            (swap("lan-connection", "lan eno1"), "lan-connection is not a connection name"),
            (swap("lan-addr", "192.0.2.20"), "lan-addr is not ADDR/PREFIX (an IPv4 address, prefix 8 to 30)"),
            (swap("lan-addr", "192.0.2.20/31"), "lan-addr is not ADDR/PREFIX (an IPv4 address, prefix 8 to 30)"),
            (swap("lan-addr", "192.0.2.256/24"), "lan-addr is not ADDR/PREFIX (an IPv4 address, prefix 8 to 30)"),
            (swap("lan-gateway", "198.51.100.1"), "lan-gateway is not in lan-addr's network"),
            (swap("lan-gateway", "192.0.2.20"), "lan-gateway is lan-addr itself"),
            (swap("lan-gateway", "router"), "lan-gateway is not an IPv4 address"),
            (swap("lan-dns", "192.0.2.1 dns.example"), "lan-dns holds something that is not an IPv4 address"),
            (swap("ssh-from-lan", "saga"), "ssh-from-lan is not an IPv4 address"),
            (swap("ssh-from-lan", "192.0.2.20"), "ssh-from-lan is lan-addr itself"),
        )
        for text, want in cases:
            with self.subTest(want=want):
                rc, out = bsh("lan_conf_check", text)
                self.assertEqual(rc, 1, out)
                self.assertIn(want, out.splitlines())
                self.assertNotRegex(out, r"\d+\.\d+\.\d+\.\d+")
        # a /16 gateway outside the /24 is inside the /16
        self.assertEqual(bsh("lan_conf_check", swap("lan-addr", "192.0.2.20/16").replace(
            "lan-gateway = 192.0.2.1", "lan-gateway = 192.0.9.1")), (0, ""))

    def test_lan_audit_reads_a_lease_as_not_manual(self):
        rc, out = sh(self.AUDIT, self.LEASE)
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), [
            "not manual (ipv4.method auto)",
            "ipv4.addresses is empty, not 192.0.2.20/24",
            "ipv4.gateway is empty, not 192.0.2.1",
            "ipv4.dns is empty, not 192.0.2.1 198.51.100.53"])

    def test_lan_audit_takes_the_fixed_connection(self):
        self.assertEqual(sh(self.AUDIT, self.FIXED), (0, ""))
        self.assertEqual(sh(self.AUDIT, self.FIXED.replace("ipv4.dns:198.51.100.53,192.0.2.1", "ipv4.dns:192.0.2.1, 198.51.100.53")), (0, ""))

    def test_lan_audit_checks_the_live_address(self):
        moved = self.FIXED.replace("IP4.ADDRESS[1]:192.0.2.20/24", "IP4.ADDRESS[1]:192.0.2.77/24")
        self.assertEqual(sh(self.AUDIT, moved)[1], "live address 192.0.2.77/24, not 192.0.2.20/24\n")
        down = self.FIXED.replace("IP4.ADDRESS[1]:192.0.2.20/24\n", "")
        self.assertEqual(sh(self.AUDIT, down)[1], "live address none, not 192.0.2.20/24\n")
        two = self.FIXED + "IP4.ADDRESS[2]:192.0.2.78/24\n"
        self.assertEqual(sh(self.AUDIT, two)[1], "live address 192.0.2.20/24 192.0.2.78/24, not 192.0.2.20/24\n")
        other = self.FIXED.replace("ipv4.gateway:192.0.2.1", "ipv4.gateway:192.0.2.254")
        self.assertEqual(sh(self.AUDIT, other)[1], "ipv4.gateway is 192.0.2.254, not 192.0.2.1\n")

    def stage1_lan(self, live, reply=True, bad="", dry=0):
        """stage1_lan's own text with stubs: lan_live answers LIVE (a list, one per call), nmcli is recorded."""
        with open(SCRIPT) as f:
            src = f.read()
        body = "stage1_lan() {" + src.split("\nstage1_lan() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        lives = "\n".join(f"    {i}) printf '%b' {v!r} ;;" for i, v in enumerate(live, 1))
        stubs = f"""
say() {{ echo "SAY $*"; }}
set_stage() {{ echo "STAGE $1 $2 $3"; }}
ask() {{ echo "ASK $2"; return {0 if reply else 1}; }}
act() {{ echo "ACT $*"; [ "$DRY" = 1 ] || "$@"; }}
nmcli() {{ if [ "$1" = -g ]; then echo eno1; else echo "NMCLI $*"; fi; }}
LN=$(mktemp)
lan_live() {{ echo x >> "$LN"; echo "LIVE $*" >&2; case $(wc -l < "$LN") in
{lives}
  esac; }}
DRY={dry} LAN_BAD={bad!r} LAN_CONN=lan-eno1 LAN_CIDR=192.0.2.20/24 LAN_GW=192.0.2.1 LAN_DNS="192.0.2.1 198.51.100.53"
"""
        r = subprocess.run(["bash", "-c", stubs + body + 'stage1_lan; echo "RC $?"; command rm -f "$LN"'],
                           capture_output=True, text=True, timeout=30)
        return r.stdout, r.stderr

    def test_stage1_lan_leaves_a_fixed_connection_alone(self):
        out, err = self.stage1_lan([""])
        self.assertIn("LIVE lan-eno1 192.0.2.20/24 192.0.2.1 192.0.2.1 198.51.100.53", err)
        self.assertNotIn("ASK", out)
        self.assertNotIn("NMCLI", out)
        self.assertNotIn("STAGE", out)
        self.assertIn("RC 0", out)

    def test_stage1_lan_fixes_a_lease_on_a_yes(self):
        out, _ = self.stage1_lan(["not manual (ipv4.method auto)\nipv4.addresses is empty, not 192.0.2.20/24", ""])
        self.assertIn("ASK Fix the LAN address: lan-eno1 manual at 192.0.2.20/24, gateway 192.0.2.1, DNS 192.0.2.1 198.51.100.53 (from lan.conf)?", out)
        self.assertIn("NMCLI connection modify lan-eno1 ipv4.method manual ipv4.addresses 192.0.2.20/24 "
                      "ipv4.gateway 192.0.2.1 ipv4.dns 192.0.2.1,198.51.100.53", out)
        self.assertIn("NMCLI device reapply eno1", out)
        self.assertNotIn("STAGE", out)
        self.assertIn("RC 0", out)

    def test_stage1_lan_changes_nothing_on_a_no(self):
        out, _ = self.stage1_lan(["not manual (ipv4.method auto)"], reply=False)
        self.assertNotIn("NMCLI", out)
        self.assertIn("STAGE 1 TODO the LAN address is not fixed: not manual (ipv4.method auto)", out)
        self.assertIn("RC 1", out)

    def test_stage1_lan_dry_run_prints_and_changes_nothing(self):
        out, _ = self.stage1_lan(["not manual (ipv4.method auto)"], dry=1)
        self.assertIn("ACT nmcli connection modify lan-eno1 ipv4.method manual", out)
        self.assertNotIn("NMCLI connection modify", out)
        self.assertIn("STAGE 1 TODO the LAN address is not fixed yet", out)

    def test_stage1_lan_blocked_without_lan_conf_or_connection(self):
        out, err = self.stage1_lan([""], bad="no lan.conf: not at /etc/greybeard-ale/lan.conf")
        self.assertIn("STAGE 1 BLOCKED the LAN address cannot be fixed: no lan.conf", out)
        self.assertEqual(err, "")
        self.assertNotIn("NMCLI", out)
        out, _ = self.stage1_lan(["no connection lan-eno1"])
        self.assertIn("STAGE 1 BLOCKED no NetworkManager connection lan-eno1", out)
        self.assertNotIn("ASK", out)

    def test_stage1_lan_reports_what_is_still_wrong(self):
        out, _ = self.stage1_lan(["not manual (ipv4.method auto)", "live address 192.0.2.77/24, not 192.0.2.20/24"])
        self.assertIn("STAGE 1 BLOCKED the LAN address is still not fixed: live address 192.0.2.77/24, not 192.0.2.20/24", out)

    def test_scripts_take_the_lan_from_lan_conf(self):
        with open(SCRIPT) as f:
            src = f.read()
        self.assertIn('LAN_FILE=$(first_of "$LAN_CONF" "$SELF_DIR/lan.conf")', src)
        self.assertIn('SAGA_LAN_ADDR=$(from_become lan_conf_get ssh-from-lan < "$LAN_FILE")', src)
        self.assertEqual(src.count("\n    stage1_lan\n") + src.count("\n  stage1_lan\n"), 2)
        with open(BECOME) as f:
            bsrc = f.read()
        self.assertIn('for f in "$T/etc/greybeard-ale/lan.conf" "$SELF_DIR/lan.conf"', bsrc)
        net = bsrc.split("step network", 1)[1].split("step user", 1)[0]
        self.assertIn("method=manual\naddress1=$LAN_CIDR,$LAN_GW\ndns=${LAN_DNS// /;};\n", net)
        self.assertNotIn("method=auto\ndhcp", net)
        for text in (src, bsrc):
            self.assertNotRegex(text, r"(?m)^\s*(SAGA_)?LAN_ADDR=[0-9]")

    def test_become_refuses_without_lan_conf(self):
        """A run that would change the station stops, changing nothing, when lan.conf is missing or bad.
        Checked on the script's text: its stick and root checks come first on this machine."""
        with open(BECOME) as f:
            bsrc = f.read()
        self.assertIn('[ -n "$LAN_CONF" ] || refuse "no lan.conf:', bsrc)
        self.assertIn('LAN_BAD=$(lan_conf_check < "$LAN_CONF") || refuse', bsrc)
        # loaded before the first step changes anything
        self.assertLess(bsrc.index('LAN_BAD=$(lan_conf_check < "$LAN_CONF")'), bsrc.index("\nstep modemmanager"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
