#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install_rx_root_gangleri.sh, the tables step (roadmap #18 stage 1 item 7): the service
tables and the radio table, written for root, checked by their loaders, and the programs that
read them restarted (docs/services.md, "Where the tables live"; docs/station-controller.md, "The
radio table").

Every run is --tables-only --root DIR: every path is under a temporary directory, and sudo and
systemctl are stand-ins that log what they were asked. The commands are the ones a host is given. The script that runs
is a copy, in a tree of its own with scripts/, tools/ and plans/ and no .git: as scripts/
deploy_gangleri.sh ships it, and so that the station's private file (beside that tree, never in
it) is outside the checkout wherever TMPDIR is. The restricted table here is the public table
under another name (`testnet`): no restricted value is in this repo.

  python3 -I -m unittest discover -s tests -p 'test_install*.py'
"""
import grp
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
SCRIPT = os.path.join(EXAMPLE, "scripts", "install_rx_root_gangleri.sh")
TREE = None  # setUpModule: a copy of this checkout's scripts, tools and plans, with no .git
GROUP = grp.getgrgid(os.getgid()).gr_name  # the station user's own group, in a test: this user's
PUBLIC = sorted(n for n in os.listdir(os.path.join(REPO, "plans", "services")) if n.endswith(".json"))

SYSTEMCTL = r"""#!/bin/bash
# Stand-in for systemctl; everything is logged. is-active answers from FAKE_ACTIVE. Once a unit's
# restart was asked: one named in FAKE_DEAD_AFTER_RESTART is not active again; one in
# FAKE_SLOW_START is active from the third time it is asked; one in FAKE_DIES_LATER is active the
# first time it is asked and never after. A restart of a unit in FAKE_RESTART_FAILS fails.
echo "systemctl $*" >> "$FAKE_LOG"
named() { case " $1 " in *" $2 "*) return 0 ;; esac; return 1; }
asked_since_restart() {  # UNIT: how often is-active was asked since its restart; nothing when none was
  awk -v u="$1" '$0 == "systemctl try-restart " u { n = 0; r = 1; next }
                 $0 == "systemctl is-active --quiet " u { n++ }
                 END { if (r) print n }' "$FAKE_LOG"
}
case $1 in
  is-enabled)
    named "${FAKE_ENABLED:-}" "${@: -1}" || exit 1
    exit 0 ;;
  is-active)
    u=${@: -1}
    named "${FAKE_ACTIVE:-}" "$u" || exit 3
    n=$(asked_since_restart "$u")
    [ -n "$n" ] || exit 0
    ! named "${FAKE_DEAD_AFTER_RESTART:-}" "$u" || exit 3
    ! named "${FAKE_SLOW_START:-}" "$u" || [ "$n" -ge 3 ] || exit 3
    ! named "${FAKE_DIES_LATER:-}" "$u" || [ "$n" -le 1 ] || exit 3
    exit 0 ;;
  restart|try-restart)
    for u in "$@"; do ! named "${FAKE_RESTART_FAILS:-}" "$u" || { echo "Job for $u failed." >&2; exit 1; }; done ;;
esac
exit 0
"""

# Stand-in for gale-key --status: one line of JSON, as the service answers. FAKE_CGROUP none: no
# answer; absent: a gale-key from before controller_cgroup, whose status has no such field.
GALE_KEY = r"""#!/bin/bash
echo "gale-key $*" >> "$FAKE_LOG"
[ "${FAKE_CGROUP:-resolved}" != none ] || { echo "gale-key: the service does not answer" >&2; exit 1; }
[ "${FAKE_CGROUP:-resolved}" != absent ] || { echo '{"ok": true, "service": "gale-key", "keyed": false}'; exit 0; }
echo "{\"ok\": true, \"service\": \"gale-key\", \"controller_cgroup\": \"${FAKE_CGROUP:-resolved}\"}"
"""

SUDO = r"""#!/bin/bash
# Stand-in for sudo: it logs what it was asked, then runs it as this user. No test can chown, so
# install's owner and group options are logged and taken out. It writes nowhere but the test root.
echo "sudo $*" >> "$FAKE_LOG"
args=()
if [ "$1" = install ]; then
  while [ $# -gt 0 ]; do
    case $1 in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
  done
else
  args=("$@")
fi
case ${args[0]} in
  install|rm|rmdir|mv|cp)
    [[ ${args[-1]} == "$FAKE_ROOT"/* ]] || { echo "sudo REFUSED outside the test root: $*" >> "$FAKE_LOG"; exit 1; } ;;
esac
exec "${args[@]}"
"""


def copy_tree(dest):
    for sub in ("scripts", "plans", "tools"):
        shutil.copytree(os.path.join(EXAMPLE, sub), os.path.join(dest, sub), ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def setUpModule():
    global TREE
    TREE = copy_tree(os.path.join(tempfile.mkdtemp(prefix="irr-tree-"), "greybeard-ale"))


def tearDownModule():
    shutil.rmtree(os.path.dirname(TREE), True)


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, mode)


class Base(unittest.TestCase):
    def setUp(self):
        self.tree = TREE
        self.d = tempfile.mkdtemp(prefix="irr-", dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.root = os.path.join(self.d, "root")
        os.makedirs(self.root)
        self.fakes = os.path.join(self.d, "fakes")
        self.log = os.path.join(self.d, "fake.log")
        write(self.log, "")
        write(os.path.join(self.fakes, "systemctl"), SYSTEMCTL, 0o755)
        write(os.path.join(self.fakes, "sudo"), SUDO, 0o755)
        write(os.path.join(self.fakes, "gale-key"), GALE_KEY, 0o755)
        write(os.path.join(self.fakes, "sleep"), '#!/bin/bash\necho "sleep $*" >> "$FAKE_LOG"\n', 0o755)
        self.env = dict(os.environ, TMPDIR=self.d, HOME=os.path.join(self.d, "home"),
                        PATH=f"{self.fakes}:{os.environ['PATH']}",
                        FAKE_LOG=self.log, FAKE_ROOT=self.root, GALE_RX_FAKE_BIN=self.fakes,
                        FAKE_ACTIVE="gale-rx.service")
        os.makedirs(self.env["HOME"])
        self.env.pop("SUDO_USER", None)
        self.services = os.path.join(self.root, "etc", "greybeard-ale", "services")
        self.radios = os.path.join(self.root, "etc", "greybeard-ale", "radios.json")
        self.pending = os.path.join(self.root, "var", "lib", "greybeard-ale", "tables-restart-pending")

    def run_tables(self, *args, **env):
        script = os.path.join(self.tree, "scripts", "install_rx_root_gangleri.sh")
        return subprocess.run(["bash", script, "--tables-only", "--root", self.root, *args],
                              capture_output=True, text=True, env=dict(self.env, **env))

    def fake_log(self):
        return pathlib.Path(self.log).read_text().splitlines()

    def systemctl_log(self):
        """What systemctl was asked, the is-active questions apart."""
        return [ln for ln in self.fake_log() if ln.startswith("systemctl ") and not ln.startswith("systemctl is-active")]

    def restricted(self, name="testnet", edit=None):
        """A station's private table file: the public table under another name."""
        public = json.loads(pathlib.Path(REPO, "plans", "services", PUBLIC[0]).read_text())
        public["service"] = name
        if edit:
            edit(public)
        path = os.path.join(self.d, "station-private", name + ".json")
        write(path, json.dumps(public), 0o600)
        return path

    def loaded(self):
        """What the loader itself loads from the installed directory: (names, refused)."""
        code = ("import json, os, sys; sys.path.insert(0, sys.argv[1]); import services\n"
                "t = services.load_all(sys.argv[2], owner_uid=os.getuid(), quiet=True)\n"
                "print(json.dumps([sorted(t), services.refused()]))\n")
        p = subprocess.run([sys.executable, "-I", "-c", code, os.path.join(REPO, "tools"), self.services],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)


class Tables(Base):
    def test_the_public_tables_and_the_radio_table_are_written_and_load(self):
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(self.services)), PUBLIC, "the public tables, and nothing invented")
        for n in PUBLIC:
            self.assertEqual(pathlib.Path(self.services, n).read_bytes(),
                             pathlib.Path(REPO, "plans", "services", n).read_bytes())
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.services, n)).st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(os.stat(self.services).st_mode), 0o755)
        self.assertEqual(pathlib.Path(self.radios).read_bytes(), pathlib.Path(EXAMPLE, "plans", "radios.json").read_bytes())
        self.assertEqual(stat.S_IMODE(os.stat(self.radios).st_mode), 0o644)
        self.assertEqual(self.loaded(), [[n[:-5] for n in PUBLIC], []])
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); import gale_rx\n"
                "print(sorted(gale_rx.load_radio_table(sys.argv[2], os.getuid())))\n")
        q = subprocess.run([sys.executable, "-I", "-c", code, os.path.join(REPO, "tools"), self.radios],
                           capture_output=True, text=True)
        self.assertEqual(q.returncode, 0, q.stderr)
        for n in PUBLIC:
            self.assertIn(f"ok {n[:-5]}", p.stderr)

    def test_they_are_written_by_sudo_as_root_s_and_no_one_else_s_to_write(self):
        """The run under --root asks sudo for what a host is asked: the stand-in logs each command
        whole, owner and group included, before it runs it in the test root."""
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        asked = [ln for ln in self.fake_log() if ln.startswith("sudo install ")]
        self.assertIn(f"sudo install -d -o root -g root -m 755 {self.services}", asked)
        radio_files = os.path.join(os.path.dirname(self.radios), "radios")
        self.assertIn(f"sudo install -d -o root -g root -m 755 {radio_files}", asked)
        dests = {}
        for ln in asked:
            m = re.fullmatch(r"sudo install -o root -g root -m 644 (\S+) (\S+)", ln)
            if m:
                dests[m.group(2)] = m.group(1)
        self.assertEqual(sorted(dests), sorted([os.path.join(self.services, n) for n in PUBLIC] + [self.radios]
                                               + [os.path.join(radio_files, n)
                                                  for n in os.listdir(os.path.join(REPO, "plans", "radios"))]),
                         "each table and each radio's data file, root:root 0644, and nothing else")
        self.assertEqual([ln for ln in self.fake_log() if "REFUSED" in ln], [])
        # Nothing reaches the tables but through sudo: a sudo that does nothing leaves none.
        write(os.path.join(self.fakes, "sudo"), '#!/bin/bash\necho "sudo $*" >> "$FAKE_LOG"\n', 0o755)
        shutil.rmtree(os.path.join(self.root, "etc"))
        self.run_tables()
        self.assertFalse(os.path.exists(self.radios), "written without sudo")
        self.assertFalse(os.path.exists(os.path.join(self.services, PUBLIC[0])), "written without sudo")

    def test_a_restricted_table_comes_only_from_the_station_s_own_file(self):
        mine = self.restricted()
        p = self.run_tables("--service-table", mine)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(self.services)), sorted(PUBLIC + ["testnet.json"]))
        self.assertEqual(pathlib.Path(self.services, "testnet.json").read_bytes(), pathlib.Path(mine).read_bytes())
        self.assertEqual(self.loaded(), [sorted([n[:-5] for n in PUBLIC] + ["testnet"]), []])
        self.assertIn("ok testnet", p.stderr)


    def test_no_value_of_a_table_is_printed(self):
        mine = self.restricted()
        p = self.run_tables("--service-table", mine)
        self.assertEqual(p.returncode, 0, p.stderr)

        def numbers(v):
            if isinstance(v, dict):
                v = list(v.values())
            if isinstance(v, list):
                return {n for x in v for n in numbers(x)}
            return {v} if isinstance(v, int) and not isinstance(v, bool) and v >= 100000 else set()
        hz = numbers(json.loads(pathlib.Path(mine).read_text()))
        self.assertGreater(len(hz), 10, "the table holds frequencies")
        for n in sorted(hz):
            self.assertNotIn(str(n), p.stdout + p.stderr, "no frequency, and no range, in the output")

    def test_a_table_from_the_repo_is_never_a_restricted_table(self):
        inside = os.path.join(self.tree, "somewhere", "testnet.json")
        os.makedirs(os.path.dirname(inside), exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(inside), True)
        shutil.copy(self.restricted(), inside)
        link = os.path.join(self.d, "station-private", "linked.json")
        os.symlink(inside, link)
        for path, why in ((os.path.join(self.tree, "plans", "services", PUBLIC[0]), "inside this checkout"),
                          (inside, "inside this checkout"), (link, "inside this checkout"),
                          (self.restricted(PUBLIC[0][:-5]), "public table")):
            p = self.run_tables("--service-table", path)
            self.assertEqual(p.returncode, 2, (path, p.stderr))
            self.assertIn(why, p.stderr)
            self.assertFalse(os.path.exists(os.path.join(self.root, "etc")), "nothing written")
        for bad in (os.path.join(self.d, "absent", "testnet.json"), self.restricted("Bad_Name")):
            p = self.run_tables("--service-table", bad)
            self.assertEqual(p.returncode, 2, (bad, p.stderr))
            self.assertFalse(os.path.exists(os.path.join(self.root, "etc")), "nothing written")
        self.assertEqual(self.fake_log(), [])

    def test_a_table_any_git_repo_tracks_is_never_a_restricted_table(self):
        """Another clone or worktree of the repo is not this checkout, but a table there is the
        repo's all the same: a file git tracks is refused, wherever it is."""
        clone = os.path.join(self.d, "another-clone")
        tracked = os.path.join(clone, "tables", "testnet.json")
        os.makedirs(os.path.dirname(tracked))
        shutil.copy(self.restricted(), tracked)
        subprocess.run(["git", "init", "-q", clone], check=True, capture_output=True)
        subprocess.run(["git", "-C", clone, "add", "tables/testnet.json"], check=True, capture_output=True)
        link = os.path.join(self.d, "station-private", "linked.json")
        os.symlink(tracked, link)
        for path in (tracked, link):
            p = self.run_tables("--service-table", path)
            self.assertEqual(p.returncode, 2, (path, p.stderr))
            self.assertIn("tracked by a git repository", p.stderr)
            self.assertFalse(os.path.exists(os.path.join(self.root, "etc")), "nothing written")
        self.assertEqual(self.fake_log(), [])
        # A file in a repo's directory that git does not track (its ignored local/) is the station's.
        subprocess.run(["git", "-C", clone, "rm", "-q", "--cached", "tables/testnet.json"], check=True, capture_output=True)
        p = self.run_tables("--service-table", tracked)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_the_station_s_local_directory_is_not_the_repo(self):
        """~/greybeard-ale is both the shipped tree and the station's directory: its local/ is the
        station's own, never sent and never in a repo (scripts/deploy_gangleri.sh)."""
        mine = os.path.join(self.tree, "local", "private", "testnet.json")
        os.makedirs(os.path.dirname(mine), exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.join(self.tree, "local"), True)
        shutil.copy(self.restricted(), mine)
        p = self.run_tables("--service-table", mine)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("testnet.json", os.listdir(self.services))

    def test_a_table_the_loader_refuses_stops_the_install_with_its_reason(self):
        bad = self.restricted(edit=lambda t: t.update(colour="blue"))
        p = self.run_tables("--service-table", bad)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertRegex(p.stderr, r"refused testnet\.json: .*unknown")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc")), "refused before anything is written")
        self.assertEqual([ln for ln in self.fake_log() if "restart" in ln], [])

    def test_an_installed_table_the_loader_refuses_stops_the_install_before_anything_is_written(self):
        """A table already in the directory, not given again, is loaded with the new ones by every
        reader: it is checked with them, before the first write (review M2)."""
        write(os.path.join(self.services, "leftover.json"), "{}\n")
        os.chmod(self.services, 0o755)
        p = self.run_tables()
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertRegex(p.stderr, r"refused leftover\.json: ")
        self.assertIn("nothing written", p.stderr)
        self.assertEqual(os.listdir(self.services), ["leftover.json"], "no table written, and it is never deleted")
        self.assertFalse(os.path.exists(self.radios))
        self.assertEqual(self.fake_log(), [], "nothing asked of sudo or systemctl")

    def test_an_installed_table_is_checked_as_it_is_installed(self):
        """What a copy would lose: the loader refuses a table others can write, and a link."""
        self.assertEqual(self.run_tables("--service-table", self.restricted()).returncode, 0)
        before = pathlib.Path(self.services, PUBLIC[0]).stat().st_mtime_ns
        kept = os.path.join(self.services, "testnet.json")
        os.chmod(kept, 0o664)
        write(self.log, "")
        p = self.run_tables()
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertRegex(p.stderr, r"refused testnet\.json: writable by group or others")
        self.assertEqual(self.fake_log(), [])
        os.unlink(kept)
        os.symlink(self.restricted(), kept)
        p = self.run_tables()
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertRegex(p.stderr, r"refused testnet\.json: a symbolic link")
        self.assertEqual(self.fake_log(), [])
        self.assertEqual(pathlib.Path(self.services, PUBLIC[0]).stat().st_mtime_ns, before)

    def test_a_table_left_in_place_is_checked_with_the_new_ones_and_kept(self):
        mine = self.restricted()
        self.assertEqual(self.run_tables("--service-table", mine).returncode, 0)
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("ok testnet", p.stderr)
        self.assertEqual(pathlib.Path(self.services, "testnet.json").read_bytes(), pathlib.Path(mine).read_bytes())
        self.assertEqual(self.loaded(), [sorted([n[:-5] for n in PUBLIC] + ["testnet"]), []])

    def test_a_directory_others_can_write_is_set_right_before_it_is_checked(self):
        """The step sets the directory's mode itself (install -d -m 755), so what is checked after
        the write is a directory no one else can write. That the loader refuses one others can
        write is tests/test_services.py's."""
        os.makedirs(self.services)
        os.chmod(self.services, 0o777)
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(self.services).st_mode), 0o755)
        self.assertEqual(self.loaded(), [[n[:-5] for n in PUBLIC], []])


INSTALL = r"""#!/bin/bash
# Stand-in for install: the real one. Under the test root's /etc, FAKE_SPOIL's destination is
# spoiled after it is written (a write that went wrong), and FAKE_FAIL's is not written at all:
# the first time only, unless FAKE_EVERY_TIME is set.
dest=${@: -1}
once() { [ -n "${FAKE_EVERY_TIME:-}" ] || [ ! -e "$FAKE_LOG.once" ] || return 1; : > "$FAKE_LOG.once"; }
case $dest in "$FAKE_ROOT"/etc/*/"${FAKE_FAIL:-//}") ! once || { echo "install: cannot write $dest" >&2; exit 1; } ;; esac
/usr/bin/install "$@" || exit
case $dest in "$FAKE_ROOT"/etc/*/"${FAKE_SPOIL:-//}") ! once || echo "spoiled" >> "$dest" ;; esac
exit 0
"""


class ChannelTables(Base):
    """The channel table of record (plans/channels/; docs/station-controller.md, "The channel
    table", "The installer"). Its directory's presence switches it on, so it is written only with
    --channel-tables; otherwise its files are checked and nothing is written there."""
    CHANNEL_FILES = sorted(n for n in os.listdir(os.path.join(REPO, "plans", "channels")) if n.endswith(".json"))

    def setUp(self):
        super().setUp()
        self.channels = os.path.join(self.root, "etc", "greybeard-ale", "channels")

    def test_off_without_the_flag_and_nothing_written(self):
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(self.channels), "the table of record is not switched on")
        self.assertIn("the channel table of record is off", p.stderr)
        for n in self.CHANNEL_FILES:
            self.assertIn(f"channel table: ok {n[:-5]}", p.stderr)

    def test_written_root_s_with_the_flag_and_loads(self):
        self.assertTrue(self.CHANNEL_FILES)
        p = self.run_tables("--channel-tables")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(self.channels)), self.CHANNEL_FILES)
        self.assertEqual(stat.S_IMODE(os.stat(self.channels).st_mode), 0o755)
        for n in self.CHANNEL_FILES:
            self.assertEqual(pathlib.Path(self.channels, n).read_bytes(),
                             pathlib.Path(REPO, "plans", "channels", n).read_bytes())
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.channels, n)).st_mode), 0o644)
        asked = [ln for ln in self.fake_log() if ln.startswith("sudo install ")]
        self.assertIn(f"sudo install -d -o root -g root -m 755 {self.channels}", asked)
        self.assertNotRegex(p.stderr, r"\d{6,}", "no dial is printed")
        code = ("import json, os, sys; sys.path.insert(0, sys.argv[1]); import channels\n"
                "t = channels.load_all(sys.argv[2], owner_uid=os.getuid())\n"
                "print(json.dumps([sorted(t), channels.refused()]))\n")
        q = subprocess.run([sys.executable, "-I", "-c", code, os.path.join(REPO, "tools"), self.channels],
                           capture_output=True, text=True)
        self.assertEqual(q.returncode, 0, q.stderr)
        self.assertEqual(json.loads(q.stdout), [[n[:-5] for n in self.CHANNEL_FILES], []])

    def test_a_replaced_channel_file_is_backed_up(self):
        self.assertEqual(self.run_tables("--channel-tables").returncode, 0)
        name = self.CHANNEL_FILES[0]
        path = os.path.join(self.channels, name)
        old = json.loads(pathlib.Path(path).read_text())
        old["channels"] = old["channels"][:1]
        write(path, json.dumps(old))
        p = self.run_tables("--channel-tables")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pathlib.Path(path).read_bytes(), pathlib.Path(REPO, "plans", "channels", name).read_bytes())
        kept = list(pathlib.Path(self.root, "var", "backups", "greybeard-ale").glob(f"tables-*/channels/{name}"))
        self.assertEqual(len(kept), 1, "the file it replaced is kept")
        self.assertEqual(json.loads(kept[0].read_text()), old)
        self.assertEqual(stat.S_IMODE(kept[0].stat().st_mode), 0o600)

    def test_a_restricted_channel_file_left_in_place_is_checked_and_kept_for_the_group(self):
        os.makedirs(self.channels, mode=0o755)
        rows = [{"label": "TEST1", "dial_hz": 4100000, "mode": "USB"}]
        write(os.path.join(self.channels, "testnet.json"),
              json.dumps({"version": 1, "service": "testnet", "channels": rows}))
        p = self.run_tables("--channel-tables")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(self.channels)), sorted(self.CHANNEL_FILES + ["testnet.json"]))
        group = grp.getgrgid(os.getgid()).gr_name  # the station user's own group
        self.assertIn(f"-o root -g {group} -m 640", "\n".join(ln for ln in self.fake_log() if "testnet.json" in ln))
        self.assertNotIn("4100000", p.stderr)

    def test_a_channel_file_the_loader_refuses_stops_the_install(self):
        os.makedirs(self.channels, mode=0o755)
        write(os.path.join(self.channels, "testnet.json"), json.dumps({"version": 9, "service": "testnet",
                                                                        "channels": []}))
        p = self.run_tables("--channel-tables")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("version must be 1", p.stderr)
        self.assertFalse(os.path.exists(self.services), "nothing written")


class Readers(Base):
    """Review, minor: a restricted table is not for every local user. It is root's, 0640, with the
    station user's own group as its readers: the three units run as that user. A public table and
    the radio table stay root:root 0644. A replaced copy is kept 0600 in a 0700 directory."""

    UNITS = ("gale-rx.service", "gale-key.service", "appliance-core.service")

    def mode(self, *path):
        return stat.S_IMODE(os.stat(os.path.join(*path)).st_mode)

    def installs(self, dest):
        return [ln for ln in self.fake_log() if ln.startswith("sudo install ") and ln.endswith(" " + dest)]

    def unit(self, name, *lines):
        write(os.path.join(self.root, "etc", "systemd", "system", name), "[Service]\n" + "".join(ln + "\n" for ln in lines))

    def test_a_restricted_table_is_for_root_and_the_station_user_s_group_alone(self):
        p = self.run_tables("--service-table", self.restricted())
        self.assertEqual(p.returncode, 0, p.stderr)
        dest = os.path.join(self.services, "testnet.json")
        self.assertEqual(self.mode(dest), 0o640)
        self.assertRegex(self.installs(dest)[-1], rf"^sudo install -o root -g {GROUP} -m 640 \S+ {re.escape(dest)}$")
        for n in PUBLIC:
            self.assertEqual(self.mode(self.services, n), 0o644, "a public table is public")
            self.assertRegex(self.installs(os.path.join(self.services, n))[-1], r"^sudo install -o root -g root -m 644 ")
        self.assertEqual(self.mode(self.radios), 0o644)
        self.assertEqual(self.loaded(), [sorted([n[:-5] for n in PUBLIC] + ["testnet"]), []], "the loader takes it")

    def test_one_an_earlier_install_left_readable_by_all_is_closed(self):
        mine = self.restricted()
        self.assertEqual(self.run_tables("--service-table", mine).returncode, 0)
        dest = os.path.join(self.services, "testnet.json")
        os.chmod(dest, 0o644)
        write(self.log, "")
        p = self.run_tables()  # not given again: left in place, and still closed
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.mode(dest), 0o640)
        self.assertEqual(pathlib.Path(dest).read_bytes(), pathlib.Path(mine).read_bytes())
        self.assertEqual(self.systemctl_log(), ["systemctl try-restart gale-rx.service"])

    def test_a_replaced_copy_is_kept_for_root_alone(self):
        self.assertEqual(self.run_tables("--service-table", self.restricted()).returncode, 0)
        old = os.path.join(self.root, "var", "backups", "greybeard-ale", "tables-0-0")
        write(os.path.join(old, "testnet.json"), "{}\n")  # as the installer before this kept one
        os.chmod(old, 0o755)
        write(self.log, "")
        p = self.run_tables("--service-table", self.restricted(edit=lambda t: t.update(display_name="A placeholder name")))
        self.assertEqual(p.returncode, 0, p.stderr)
        backups = pathlib.Path(self.root, "var", "backups", "greybeard-ale")
        kept = list(backups.glob("tables-*/services/testnet.json"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(self.mode(kept[0]), 0o600)
        self.assertEqual(self.mode(kept[0].parent), 0o700)
        self.assertEqual(self.mode(kept[0].parent.parent), 0o700)
        self.assertEqual(self.mode(backups), 0o700, "which closes the copies an earlier install kept readable")
        self.assertRegex(self.installs(str(kept[0]))[-1], r"^sudo install -o root -g root -m 600 ")
        self.assertIn(f"sudo install -d -o root -g root -m 700 {backups} {kept[0].parent.parent} {kept[0].parent} "
                      f"{kept[0].parent.parent}/radios {kept[0].parent.parent}/channels", self.fake_log())

    def test_a_unit_whose_user_could_not_read_it_stops_the_install(self):
        """The readers are checked from the unit files, before anything is written."""
        mine = self.restricted()
        for name in self.UNITS:
            for bad in (("User=nobody",), ("User=nobody", "Group=nogroup"), ("User=%s" % os.environ.get("USER", "x"), "Group=nogroup", "User=nobody")):
                shutil.rmtree(os.path.join(self.root, "etc"), True)
                self.unit(name, *bad)
                p = self.run_tables("--service-table", mine)
                self.assertEqual(p.returncode, 2, (name, bad, p.stderr))
                self.assertRegex(p.stderr, rf"(?s){re.escape(name)} runs as nobody, .*{GROUP}.*nothing written")
                self.assertFalse(os.path.exists(self.services), "nothing written")
                self.assertEqual(self.fake_log(), [])
        # With public tables alone there is nothing such a unit could not read.
        self.assertEqual(self.run_tables().returncode, 0)

    def test_units_that_run_as_the_station_user_or_take_its_group_read_it(self):
        me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        self.unit("gale-rx.service", f"User={me}", f"Group={GROUP}", "SupplementaryGroups=scu17-audio")
        self.unit("gale-key.service", f"User={me}", "SupplementaryGroups=gale-ptt dialout scu17-audio")
        self.unit("appliance-core.service", "User=nobody", f"SupplementaryGroups=audio {GROUP}")
        p = self.run_tables("--service-table", self.restricted())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.mode(self.services, "testnet.json"), 0o640)


class Rollback(Base):
    """Review M2: when what is installed is not what was checked, or a write fails, the tables go
    back to what they were, from the backup, and nothing is restarted."""

    def setUp(self):
        super().setUp()
        self.old = self.restricted()
        self.assertEqual(self.run_tables("--service-table", self.old).returncode, 0)
        self.before = self.snapshot()
        write(os.path.join(self.fakes, "install"), INSTALL, 0o755)
        write(self.log, "")

    def snapshot(self):
        etc = pathlib.Path(self.root, "etc", "greybeard-ale")
        return {str(f.relative_to(etc)): f.read_bytes() for f in sorted(etc.rglob("*")) if f.is_file()}

    def change(self):
        """A run that replaces testnet.json and the radio table and adds a table, othernet.json."""
        tree = copy_tree(os.path.join(self.d, "tree"))
        path = os.path.join(tree, "plans", "radios.json")
        table = json.loads(pathlib.Path(path).read_text())
        table["radios"] = table["radios"][:1]
        write(path, json.dumps(table))
        self.tree = tree
        new = self.restricted(edit=lambda t: t.update(display_name="A placeholder name"))
        return ["--service-table", new, "--service-table", self.restricted("othernet")]

    def test_what_is_installed_differs_from_what_was_checked(self):
        p = self.run_tables(*self.change(), FAKE_SPOIL="radios.json")
        self.assertNotEqual(p.returncode, 0, p.stderr)
        self.assertIn("radios.json as installed is not the checked copy", p.stderr)
        self.assertIn("restored", p.stderr)
        self.assertEqual(self.snapshot(), self.before, "every table is what it was, and the added one is gone")
        self.assertEqual(self.systemctl_log(), [], "nothing restarted")
        self.assertFalse(os.path.exists(self.pending), "the tables are what the readers hold: no restart is owed")
        self.assertEqual(self.loaded(), [sorted([n[:-5] for n in PUBLIC] + ["testnet"]), []])

    def test_a_write_that_fails_part_way(self):
        write(self.pending, "")  # a restart an earlier run still owes stays owed
        p = self.run_tables(*self.change(), FAKE_FAIL="radios.json")
        self.assertNotEqual(p.returncode, 0, p.stderr)
        self.assertIn("restored", p.stderr)
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue(os.path.isfile(self.pending))
        self.assertEqual(self.systemctl_log(), [], "nothing restarted")

    def test_tables_that_cannot_be_put_back_are_named_with_the_backup(self):
        p = self.run_tables(*self.change(), FAKE_FAIL="radios.json", FAKE_EVERY_TIME="1")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"COULD NOT BE PUT BACK.*/var/backups/greybeard-ale/tables-\S+\. Nothing restarted")
        self.assertNotIn("restored as they were", p.stderr)
        self.assertEqual(self.systemctl_log(), [], "nothing restarted")
        kept = list(pathlib.Path(self.root, "var", "backups", "greybeard-ale").glob("tables-*/radios.json"))
        self.assertEqual([k.read_bytes() for k in kept], [self.before["radios.json"]])

    def test_the_same_change_goes_in_when_nothing_goes_wrong(self):
        p = self.run_tables(*self.change())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotEqual(self.snapshot(), self.before)
        self.assertIn("othernet.json", os.listdir(self.services))


class Restart(Base):
    def test_only_the_running_readers_are_restarted_and_none_is_started(self):
        p = self.run_tables(FAKE_ACTIVE="gale-rx.service gale-key.service")
        self.assertEqual(p.returncode, 0, p.stderr)
        log = self.fake_log()
        self.assertEqual(self.systemctl_log(), ["systemctl try-restart gale-rx.service", "systemctl try-restart gale-key.service"],
                         "nothing else is asked")
        self.assertNotIn("systemctl try-restart appliance-core.service", log)
        self.assertRegex(p.stderr, r"appliance-core\.service is not running: not started")

    def test_nothing_running_nothing_restarted(self):
        p = self.run_tables(FAKE_ACTIVE="")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), [])

    def test_tables_already_current_nothing_restarted(self):
        self.assertEqual(self.run_tables().returncode, 0)
        write(self.log, "")
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in self.fake_log() if ln.startswith("systemctl")], [])
        self.assertIn("already current", p.stderr)
        self.assertIn("nothing restarted", p.stderr)

    def test_a_changed_table_is_backed_up_then_replaced_and_the_readers_restarted(self):
        self.assertEqual(self.run_tables("--service-table", self.restricted()).returncode, 0)
        old = pathlib.Path(self.services, "testnet.json").read_bytes()
        write(self.log, "")
        new = self.restricted(edit=lambda t: t.update(display_name="A placeholder name"))
        p = self.run_tables("--service-table", new)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pathlib.Path(self.services, "testnet.json").read_bytes(), pathlib.Path(new).read_bytes())
        kept = list(pathlib.Path(self.root, "var", "backups", "greybeard-ale").glob("tables-*/services/testnet.json"))
        self.assertEqual(len(kept), 1, "the table it replaced is kept")
        self.assertEqual(kept[0].read_bytes(), old)
        self.assertIn("systemctl try-restart gale-rx.service", self.fake_log())

    def test_no_restart(self):
        p = self.run_tables("--no-restart")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in self.fake_log() if ln.startswith("systemctl")], [])
        self.assertIn("--no-restart", p.stderr)

    def test_a_test_root_never_reaches_this_host_s_systemctl(self):
        env = dict(self.env)
        env.pop("GALE_RX_FAKE_BIN")
        p = subprocess.run(["bash", SCRIPT, "--tables-only", "--root", self.root], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("GALE_RX_FAKE_BIN", p.stderr)
        self.assertEqual(self.fake_log(), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc")))
        p = subprocess.run(["bash", SCRIPT, "--root", self.root], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 2, "--root is for --tables-only")


class DryRun(Base):
    def test_dry_run_checks_the_tables_and_writes_nothing(self):
        p = self.run_tables("--dry-run", "--service-table", self.restricted())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.listdir(self.root), [])
        self.assertIn("ok testnet", p.stderr)
        self.assertRegex(p.stderr, rf"would run \(9\. [^)]*\): sudo install -o root -g {GROUP} -m 640 \S+ \S+/etc/greybeard-ale/services/testnet\.json")
        self.assertRegex(p.stderr, r"would run \(9\. [^)]*\): sudo install .*-m 644 \S+ \S+/etc/greybeard-ale/radios\.json")
        self.assertRegex(p.stderr, r"would run \(10\. [^)]*\): sudo systemctl try-restart gale-rx\.service")
        self.assertEqual([ln for ln in self.fake_log() if not ln.startswith("systemctl is-active")], [])

    def test_a_dry_run_names_each_step_with_sudo_for_root(self):
        p = self.run_tables("--dry-run", "--no-restart")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.fake_log(), [], "a dry run runs nothing")
        self.assertEqual(os.listdir(self.root), [])
        self.assertRegex(p.stderr, rf"would run \(9\. [^)]*\): sudo install -d -o root -g root -m 755 {re.escape(self.services)}\n")
        self.assertRegex(p.stderr, rf"sudo install -o root -g root -m 644 \S+ {re.escape(self.radios)}\n")


class Enable(Base):
    """gale-rx.service is enabled by the root steps (step 5), so that it starts at boot, and
    never started by them. Run as a dry run of the whole script: each step is named with the
    command it would run (the unit's staged copy is a stand-in)."""

    UNIT = ("[Unit]\nAfter=sound.target\n[Service]\nSupplementaryGroups=scu17-audio\n"
            "ExecStart=/usr/bin/python3 -I /x/gale_rx.py run\n[Install]\nWantedBy=multi-user.target\n")

    def run_all(self, staged=True, **env):
        script = os.path.join(self.tree, "scripts", "install_rx_root_gangleri.sh")
        unit = os.path.join(self.d, "staged-gale-rx.service")
        if staged:
            write(unit, self.UNIT)
        return subprocess.run(["bash", script, "--dry-run", "--no-restart"], capture_output=True, text=True,
                              env=dict(self.env, GALE_RX_STAGED_UNIT=unit, **env))

    def test_gale_rx_is_enabled_and_not_started(self):
        p = self.run_all()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("would run (5. gale-rx enabled, to start at boot (not started now)): sudo systemctl enable gale-rx.service\n",
                      p.stderr)
        for ln in p.stderr.splitlines():
            self.assertNotRegex(ln, r"systemctl (--now|start|restart|try-restart|enable --now)|enable .*--now", ln)
        self.assertEqual(self.fake_log(), [ln for ln in self.fake_log() if not ln.startswith("systemctl ")
                                           or ln.startswith("systemctl is-")], "a dry run runs no systemctl action")

    def test_it_comes_after_the_unit_is_installed_and_systemd_has_read_it(self):
        p = self.run_all()
        steps = [ln for ln in p.stderr.splitlines() if ln.startswith("install_rx_root_gangleri: would run")]
        want = [i for i, ln in enumerate(steps) if "systemctl enable gale-rx.service" in ln]
        inst = [i for i, ln in enumerate(steps) if "(4. gale-rx's system unit)" in ln]
        reload_ = [i for i, ln in enumerate(steps) if "systemctl daemon-reload" in ln]
        self.assertEqual(len(want), 1, p.stderr)
        self.assertTrue(inst and reload_ and inst[0] < reload_[0] < want[0], steps)

    def test_an_enabled_unit_is_not_enabled_again(self):
        p = self.run_all(FAKE_ENABLED="gale-rx.service")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("5. gale-rx.service already enabled", p.stderr)
        self.assertNotIn("systemctl enable", p.stderr)

    def test_no_unit_nothing_to_enable(self):
        p = self.run_all(staged=False)
        self.assertIn("no gale-rx unit to enable", p.stderr)
        self.assertNotIn("systemctl enable", p.stderr)

    def test_no_approval_is_given(self):
        p = self.run_all()
        for word in ("confirm-ptt-line", "DUMMY_LOAD_CONFIRMED", "PTT_CONFIRMED", "ON_AIR_ENABLED", "bench"):
            self.assertNotIn(word, "\n".join(ln for ln in p.stderr.splitlines() if "would run" in ln))

    def test_the_script_enables_gale_rx_only_and_by_name(self):
        text = pathlib.Path(self.tree, "scripts", "install_rx_root_gangleri.sh").read_text()
        enables = [ln.strip() for ln in text.splitlines() if re.search(r"systemctl enable", ln) and not ln.lstrip().startswith("#")]
        self.assertEqual(enables, ['step "5. gale-rx enabled, to start at boot (not started now)" sudo systemctl enable gale-rx.service'])


class RestartOrder(Base):
    """Review M3: gale-key asks systemd for the controller's control group once, when it starts
    (docs/gale-tx.md), so the controller is restarted first and is active before gale-key's
    restart is asked; then the core. Each is checked, and a run that leaves one down fails."""

    ALL = "gale-rx.service gale-key.service appliance-core.service"
    RESTARTS = ["systemctl try-restart gale-rx.service", "systemctl try-restart gale-key.service",
                "systemctl try-restart appliance-core.service"]

    def between(self, first, second):
        log = self.fake_log()
        return log[log.index(first) + 1:log.index(second)]

    def test_the_controller_first_and_active_before_gale_key_then_the_core(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), self.RESTARTS, "one at a time, in this order")
        self.assertIn("systemctl is-active --quiet gale-rx.service", self.between(*self.RESTARTS[:2]))
        self.assertIn("gale-key --status", self.fake_log())
        self.assertFalse(os.path.exists(self.pending))
        self.assertIn("in force", p.stderr)

    def test_gale_key_waits_for_a_controller_that_is_slow_to_start(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_SLOW_START="gale-rx.service")
        self.assertEqual(p.returncode, 0, p.stderr)
        waited = self.between(*self.RESTARTS[:2])
        self.assertEqual(waited.count("systemctl is-active --quiet gale-rx.service"), 3, waited)
        self.assertEqual(self.systemctl_log(), self.RESTARTS)

    def test_a_controller_that_does_not_come_back_fails_the_run_and_gale_key_is_left(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_DEAD_AFTER_RESTART="gale-rx.service", GALE_RX_TEST_WAIT_S="4")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"10\. THE RESTART FAILED.*NOT in force")
        self.assertRegex(p.stderr, r"gale-rx\.service is not active")
        self.assertRegex(p.stderr, r"not restarted.*gale-key\.service appliance-core\.service")
        self.assertEqual(self.systemctl_log(), self.RESTARTS[:1], "gale-key is not restarted without its controller")
        self.assertEqual(self.fake_log().count("sleep 1"), 4, "it waited, as long as it was told")
        self.assertTrue(os.path.isfile(self.pending), "the restart is still owed")
        self.assertNotIn("done", p.stderr)

    def test_a_unit_that_starts_and_stops_again_is_named(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_DIES_LATER="gale-rx.service")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"gale-rx\.service is not active")
        self.assertNotRegex(p.stderr, r"(gale-key|appliance-core)\.service is not active")
        self.assertTrue(os.path.isfile(self.pending))

    def test_gale_key_s_unresolved_controller_is_named(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_CGROUP="unresolved")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"gale-key\.service .*controller_cgroup: unresolved")
        self.assertTrue(os.path.isfile(self.pending))
        self.assertNotIn("done", p.stderr)

    def test_a_gale_key_whose_status_cannot_be_read_is_named(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_CGROUP="none", GALE_RX_TEST_WAIT_S="2")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"gale-key\.service.* status could not be read")
        self.assertTrue(os.path.isfile(self.pending))

    def test_a_gale_key_older_than_controller_cgroup_is_refused_before_any_restart(self):
        """An upgrade with gale-key from before controller_cgroup still installed: refused, exit 2,
        nothing restarted, the fix named, the restart still owed. After gale-key's install the
        same run goes through."""
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_CGROUP="absent")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(self.systemctl_log(), [], "nothing is restarted")
        self.assertRegex(p.stderr, r"10\. REFUSED, nothing restarted: the running gale-key is older")
        self.assertIn("scripts/install_gale_key.sh", p.stderr)
        self.assertIn("RESTART PENDING", p.stderr)
        self.assertTrue(os.path.isfile(self.pending), "the restart is still owed")
        self.assertNotIn("done", p.stderr)
        p = self.run_tables(FAKE_ACTIVE=self.ALL)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), self.RESTARTS)
        self.assertFalse(os.path.exists(self.pending))

    def test_an_older_gale_key_without_a_running_controller_is_restarted_as_before(self):
        p = self.run_tables(FAKE_ACTIVE="gale-key.service", FAKE_CGROUP="absent")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), self.RESTARTS[1:2])
        self.assertNotIn("REFUSED", p.stderr)

    def test_a_restart_that_fails_stops_the_sequence(self):
        p = self.run_tables(FAKE_ACTIVE=self.ALL, FAKE_RESTART_FAILS="gale-key.service")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"gale-key\.service: the restart failed")
        self.assertRegex(p.stderr, r"not restarted.*appliance-core\.service")
        self.assertEqual(self.systemctl_log(), self.RESTARTS[:2])
        self.assertTrue(os.path.isfile(self.pending))

    def test_gale_key_without_a_running_controller_is_told_not_failed(self):
        """A station whose controller is not started yet: gale-key has nothing to resolve, as
        before the run. It is said; it is not this run's failure."""
        p = self.run_tables(FAKE_ACTIVE="gale-key.service", FAKE_CGROUP="unresolved")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), self.RESTARTS[1:2])
        self.assertRegex(p.stderr, r"gale-rx\.service is not running.*gale-key.*refuses every order")
        self.assertFalse(os.path.exists(self.pending))

    def test_a_test_root_asks_nothing_of_this_host_s_gale_key(self):
        os.unlink(os.path.join(self.fakes, "gale-key"))
        p = self.run_tables(FAKE_ACTIVE=self.ALL)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("gale-key does not resolve into GALE_RX_FAKE_BIN", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc")))


class RestartPending(Base):
    """Review M1: a table that was written is put into force by a restart. When the restart did
    not happen (it failed, or --no-restart), a stamp says so, and only a restart that succeeded
    removes it: the next run restarts, though it finds every table current."""

    def test_a_failed_restart_is_said_plainly_and_the_rerun_restarts(self):
        p = self.run_tables(FAKE_RESTART_FAILS="gale-rx.service")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertRegex(p.stderr, r"10\. THE RESTART FAILED.*NOT in force")
        self.assertNotIn("done", p.stderr)
        self.assertTrue(os.path.isfile(self.pending), "the restart is still owed")
        self.assertTrue(os.path.isfile(self.radios), "the tables stay written")
        write(self.log, "")
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("already current", p.stderr)
        self.assertRegex(p.stderr, r"10\. .*never put into force")
        self.assertEqual(self.systemctl_log(), ["systemctl try-restart gale-rx.service"])
        self.assertFalse(os.path.exists(self.pending))
        write(self.log, "")
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), [], "in force: nothing more to restart")

    def test_no_restart_leaves_the_restart_owed_and_says_so(self):
        for _ in range(2):
            p = self.run_tables("--no-restart")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertRegex(p.stderr, r"10\. --no-restart: RESTART PENDING.*NOT in force")
            self.assertRegex(p.stderr, r"done: .*RESTART PENDING")
            self.assertTrue(os.path.isfile(self.pending))
            self.assertEqual(self.systemctl_log(), [])
        p = self.run_tables()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), ["systemctl try-restart gale-rx.service"])
        self.assertFalse(os.path.exists(self.pending))
        self.assertNotIn("PENDING", p.stderr)

    def test_with_no_reader_running_nothing_is_owed(self):
        """Each reader takes the tables when it starts: with none running there is nothing to
        put into force."""
        self.assertEqual(self.run_tables("--no-restart").returncode, 0)
        p = self.run_tables(FAKE_ACTIVE="")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.systemctl_log(), [])
        self.assertFalse(os.path.exists(self.pending))

    def test_the_stamp_is_written_by_sudo_before_the_first_table(self):
        self.assertEqual(self.run_tables("--no-restart").returncode, 0)
        asked = [ln for ln in self.fake_log() if ln.startswith("sudo install ") and " -d " not in ln]
        self.assertRegex(asked[0], rf"^sudo install -D -o root -g root -m 644 /dev/null {re.escape(self.pending)}$")

    def test_a_dry_run_leaves_the_stamp_alone(self):
        self.assertEqual(self.run_tables("--no-restart").returncode, 0)
        write(self.log, "")
        p = self.run_tables("--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertRegex(p.stderr, r"would run \(10\. [^)]*\): sudo systemctl try-restart gale-rx\.service")
        self.assertTrue(os.path.isfile(self.pending))
        self.assertEqual([ln for ln in self.fake_log() if not ln.startswith("systemctl is-active")], [])


class BadMaster(Base):
    """A tree of its own, with its radio table spoiled: the radio table's loader refuses it, and
    nothing is written."""

    def setUp(self):
        super().setUp()
        self.tree = copy_tree(os.path.join(self.d, "tree"))

    def test_a_radio_table_its_loader_refuses_stops_the_install(self):
        path = os.path.join(self.tree, "plans", "radios.json")
        table = json.loads(pathlib.Path(path).read_text())
        table["radios"].append(dict(table["radios"][0]))  # the same radio twice
        write(path, json.dumps(table))
        p = self.run_tables()
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertRegex(p.stderr, r"refused radios\.json: .*listed twice")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc")), "refused before anything is written")
        self.assertEqual([ln for ln in self.fake_log() if "restart" in ln], [])


if __name__ == "__main__":
    unittest.main()
