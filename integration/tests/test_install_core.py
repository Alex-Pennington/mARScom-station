#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/install_core.sh against a fake host on this machine.

  python3 -I tests/test_install_core.py

Every run uses --local --root DIR, with DIR a new directory under the repo's .tmp/, as
tests/test_install_gale_term.py does: the host side runs with bash here and every host path
(the unit under /etc included) is under DIR. Runs that start a core use that file's
FakeSystemd (a fake systemctl that runs the unit's launcher); the others use --no-systemctl.

The core is a stand-in built from a throwaway repo (make_core_repo): --check passes, --help
names the web flags (or not), and a start writes its arguments to ./core-args (the launcher
runs it in --dir) and listens on its --api-port and --web-port until stopped, so a test can
tell which core serves the station. With STANDIN_ONESHOT=1 it writes its arguments and exits.
A "dead" stand-in exits at once without listening. So these run without a phoenix_nest_mars
checkout; the real core's tests are tests/test_install_gale_term.py's Core class.

The data store: STORE_REL under the root. "Mounted" is a stand-in mountpoint first on PATH,
which answers yes for a directory holding .fake-mounted. A stand-in rsync that damages one
copied file shows the copy's check at work.
"""
import grp
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from test_install_gale_term import (TMP, HOME, Fake, FakeSystemd, Reaped, free_port, make_core_repo,  # noqa: E402
                                    stop_popen, tearDownModule)  # noqa: F401 (tearDownModule: the module's sweep)

sys.path.insert(0, os.path.join(REPO, "tools"))
import gale_rx  # noqa: E402 (the station controller: how it reads its own settings)
import sis  # noqa: E402

SCRIPT = os.path.join(REPO, "scripts", "install_core.sh")
GT_SCRIPT = os.path.join(REPO, "scripts", "install_gale_term.sh")
UNIT = "etc/systemd/system/appliance-core.service"
WANTS = "etc/systemd/system/multi-user.target.wants/appliance-core.service"
DROPIN = "etc/systemd/system/getty@tty1.service.d/gale-term.conf"
MOUNT_REL = "srv/greybeard-store"
STORE_REL = MOUNT_REL + "/greybeard-ale/testhost"
LIBREL = "~/.local/lib/greybeard-ale"
STATION = "K9TEST"
CTL_RUN = "run/gale-rx"
CTL_CONF = "~/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
CORE_UNIT_LINE = "core-unit = appliance-core.service\n"
NOT_LIVE = "SEND PATH NOT LIVE until gale-rx is restarted"

FAKE_MOUNTPOINT = """#!/bin/sh
# mountpoint -q PATH: yes when PATH holds .fake-mounted. With .fake-hang there it never
# answers and ignores TERM, as a probe stuck on a dead drive ignores every signal.
for p; do :; done
if [ -e "$p/.fake-hang" ]; then trap '' TERM; exec sleep 30; fi
[ -e "$p/.fake-mounted" ]
"""
# rsync that copies, then damages one copied file: the copy must not verify.
BAD_RSYNC = """#!/bin/sh
for d; do :; done
/usr/bin/rsync "$@" || exit $?
f=$(find "$d" -type f -name '*.db' | head -n 1)
printf 'x' >> "$f"
"""


def mount_unit(path):
    """systemd's mount unit name for PATH (systemd-escape --path --suffix=mount)."""
    p = path.strip("/")
    out = []
    for i, c in enumerate(p):
        if c == "/":
            out.append("-")
        elif c.isascii() and (c.isalnum() or c in "_:") or (c == "." and i > 0):
            out.append(c)
        else:
            out.append("\\x%02x" % ord(c))
    return "".join(out) + ".mount"


SLOW_RSYNC = """#!/bin/sh
sleep 4
/usr/bin/rsync "$@" || exit $?
"""
# rsync that kills the switch running it with -9 (its parent): no trap, no status, the lock
# let go. The host lost power mid-move, as far as the installer can tell.
KILL_RSYNC = """#!/bin/sh
kill -9 $PPID
sleep 5
"""
# stat -f answers from the file FAKE_STATFS names, when it is there ("hang": never answers);
# every other stat call, and stat -f with no such file, is the real one.
FAKE_STAT = """#!/bin/sh
case " $* " in *" -f "*)
  if [ -n "$FAKE_STATFS" ] && [ -f "$FAKE_STATFS" ]; then
    read -r l < "$FAKE_STATFS"; if [ "$l" = hang ]; then trap '' TERM; exec sleep 30; fi; echo "$l"; exit 0
  fi ;;
esac
exec /usr/bin/stat "$@"
"""
# sync that never returns: a write that stalls on a dead drive.
HUNG_SYNC = """#!/bin/sh
trap '' TERM
exec sleep 30
"""
# systemctl that fails its FAIL_NTH call of FAIL_ON (counted in FAKE_STATE), else the fake one
# behind it on PATH.
FAIL_SYSTEMCTL = """#!/bin/sh
case "$1 $*" in "show "*LoadState*) echo "${FAKE_LOADSTATE:-loaded}"; exit 0 ;; esac
if [ "$1" = "$FAIL_ON" ]; then
  n=$(( $(cat "$FAKE_STATE/fail-count" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$FAKE_STATE/fail-count"
  if [ "$n" -ge "$FAIL_NTH" ]; then
    # A unit that is not loaded has no process left: stop it for real, then fail as such a stop does.
    [ "${FAKE_LOADSTATE:-loaded}" = loaded ] || PATH=${PATH#*:} systemctl "$@" > /dev/null 2>&1
    exit 1
  fi
fi
PATH=${PATH#*:} exec systemctl "$@"
"""
# cp that is slow (4 s) to restore from prev/: a rollback long enough to be signalled in.
SLOW_CP = """#!/bin/sh
for a; do case $a in -*) ;; */prev/*) sleep 4; break ;; *) break ;; esac; done
exec /bin/cp "$@"
"""
# mv that cannot set a store copy aside (a .prev- target); every other mv is the real one.
BAD_MV = """#!/bin/sh
case "$*" in *-T*.prev-*) exit 1 ;; esac
exec /bin/mv "$@"
"""
# mkdir that never returns for the captures directory (deaf to TERM); every other is real.
HUNG_MKDIR = """#!/bin/sh
case "$*" in *captures*) trap '' TERM; exec sleep 30 ;; esac
exec /bin/mkdir "$@"
"""
STATFS_EMPTY = "0 1000000 4096"         # nothing free
STATFS_LOW = "1000 100000000 4096"      # 3 MiB free of 381 GiB: under the 1% floor
# mountpoint that never answers: a store on a dead drive.
HUNG_MOUNTPOINT = """#!/bin/sh
trap '' TERM
exec sleep 30
"""


# What the real core says on stderr before its settings line, with no service table: one
# "services: ..." line (core main.cpp, at 9f65a97). The stand-ins say it as the real one does, so
# an installer that takes the first line of --check for the settings line fails on them too.
FIXTURES = os.path.join(HERE, "fixtures")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as fh:
        return fh.read()


SERVICES_LINE = "services: none: every send is refused (/etc/greybeard-ale/services)\n"


def stand_in(web=True, dead=False, lqa=False, modem=False, amateur=False, strict=False, sis=False, check_err=SERVICES_LINE):
    """A stand-in core. amateur: --help lists --amateur-words. strict: as 0fb6c5b, it reads
    --config's file before its arguments and refuses the whole file when it sets
    amateur-words, a key that core does not know. sis: --help lists the station controller's
    link (--link controller, --controller-socket, --controller-sis-dir), as the core's does
    from roadmap #18 stage 1 on. check_err: what --check says on stderr before the settings line
    on stdout (the real core's "services: ..." lines, or a fixture's text, or an error).

    Given --controller-sis-dir DIR, a stand-in that stays up connects to DIR/sis-standin.sock
    when something listens there, and keeps the connection: a SIS client, as the real core is
    of DIR/sis-<service>.sock. It goes into DIR first and connects by the bare name, because
    DIR under a test's root is longer than a Unix socket's path may be."""
    help_text = "--web-port N\\n--web-root DIR\\n--store-root DIR\\n" if web else "--db-dir DIR\\n"
    if sis:
        help_text += "--link controller\\n--controller-sis-dir DIR\\n--controller-socket PATH\\n"
    if lqa:
        help_text += "--lqa-db FILE\\n--health-file FILE\\n"
    if modem:
        help_text += "--modem-rx DIR\\n--modem-rx-fallback DIR\\n"
    if amateur:
        help_text += "--amateur-words PREFIX\\n"
    return r"""#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
static void listen_on(int port) {
    int s = socket(AF_INET, SOCK_STREAM, 0), one = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_port = htons(port);
    a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(s, (sockaddr*)&a, sizeof a) != 0) { std::cerr << "cannot bind " << port << "\n"; std::exit(1); }
    listen(s, 4);
}
static void knock(const std::string& dir) {
    if (dir.empty() || chdir(dir.c_str()) != 0) return;
    int s = socket(AF_UNIX, SOCK_STREAM, 0);
    sockaddr_un a{};
    a.sun_family = AF_UNIX;
    std::strcpy(a.sun_path, "sis-standin.sock");
    if (connect(s, (sockaddr*)&a, sizeof a) != 0) close(s);  // no one listens: nothing to do
}
int main(int argc, char **argv) {
    int api = 0, web = 0;
    for (int i = 1; STRICT && i + 1 < argc; i++) {
        if (std::strcmp(argv[i], "--config")) continue;
        std::ifstream in(argv[i + 1]);
        std::string line;
        for (int n = 1; std::getline(in, line); n++)
            if (line.rfind("amateur-words", 0) == 0) {
                std::cerr << "config: " << argv[i + 1] << ", line " << n << ": \"amateur-words\" isn't a setting\n";
                return 2;
            }
    }
    for (int i = 1; i < argc; i++) {
        if (!std::strcmp(argv[i], "--check")) {
            std::cerr << R"FIXTURE(CHECKERR)FIXTURE" << std::flush;
            std::cout << "appliance-core settings\n";
            return 0;
        }
        if (!std::strcmp(argv[i], "--help")) { std::cout << "HELP"; return 0; }
        if (!std::strcmp(argv[i], "--api-port") && i + 1 < argc) api = std::atoi(argv[i + 1]);
        if (!std::strcmp(argv[i], "--web-port") && i + 1 < argc) web = std::atoi(argv[i + 1]);
    }
    {
        std::ofstream out("core-args");
        for (int i = 1; i < argc; i++) out << argv[i] << "\n";
    }
    // As the real core: with STANDIN_MINT, a --db-dir holding no *.id gets a new identity,
    // STATION.id, and its STATION.db (STATION from --station).
    std::string db_dir, station, sis_dir;
    for (int i = 1; i + 1 < argc; i++) {
        if (!std::strcmp(argv[i], "--db-dir")) db_dir = argv[i + 1];
        if (!std::strcmp(argv[i], "--station")) station = argv[i + 1];
        if (!std::strcmp(argv[i], "--controller-sis-dir")) sis_dir = argv[i + 1];
    }
    if (std::getenv("STANDIN_MINT") && !db_dir.empty() && !station.empty()) {
        namespace fs = std::filesystem;
        fs::create_directories(db_dir);
        bool any = false;
        for (auto& e : fs::directory_iterator(db_dir)) any = any || e.path().extension() == ".id";
        if (!any) {
            std::ofstream(db_dir + "/" + station + ".id") << "new identity\n";
            std::ofstream(db_dir + "/" + station + ".db") << "SQLite format 3";
        }
    }
    if (DEAD || std::getenv("STANDIN_ONESHOT")) return DEAD;
    knock(sis_dir);
    if (api) listen_on(api);
    if (web) listen_on(web);
    for (;;) pause();
}
""".replace("CHECKERR", check_err).replace("HELP", help_text).replace("DEAD", "1" if dead else "0").replace("STRICT", "1" if strict else "0")


class Base(Reaped):
    @classmethod
    def setUpClass(cls):
        os.makedirs(TMP, exist_ok=True)
        # One build directory per stand-in: git archive gives each file its commit time.
        cls.repos, cls.builds = {}, {}
        for name, kw in (("good", {}), ("noweb", {"web": False}), ("dead", {"dead": True}), ("lqa", {"lqa": True}), ("modem", {"modem": True}),
                         ("amateur", {"amateur": True}), ("strict", {"strict": True}), ("sis", {"sis": True}),
                         ("deadsis", {"sis": True, "dead": True}),
                         ("svc_none", {"check_err": fixture("check-stderr-no-services.txt")}),
                         ("svc_amateur", {"check_err": fixture("check-stderr-amateur.txt")}),
                         ("errfirst", {"check_err": "config: /x/appliance.conf, line 3: \"nonsense\" isn't a setting\n"
                                                    + SERVICES_LINE})):
            cls.repos[name] = make_core_repo(stand_in(**kw))
            cls.builds[name] = tempfile.mkdtemp(prefix=f"install_core.build-{name}.", dir=TMP)
        cls.fakebin = tempfile.mkdtemp(prefix="install_core.fakebin.", dir=TMP)
        with open(os.path.join(cls.fakebin, "mountpoint"), "w") as fh:
            fh.write(FAKE_MOUNTPOINT)
        os.chmod(os.path.join(cls.fakebin, "mountpoint"), 0o755)
        cls.badrsync = cls.tool_dir("badrsync", "rsync", BAD_RSYNC)
        cls.slowrsync = cls.tool_dir("slowrsync", "rsync", SLOW_RSYNC)
        cls.killrsync = cls.tool_dir("killrsync", "rsync", KILL_RSYNC)
        cls.fakestat = cls.tool_dir("fakestat", "stat", FAKE_STAT)
        cls.failctl = cls.tool_dir("failctl", "systemctl", FAIL_SYSTEMCTL)
        cls.badmv = cls.tool_dir("badmv", "mv", BAD_MV)
        cls.slowcp = cls.tool_dir("slowcp", "cp", SLOW_CP)
        cls.hungmkdir = cls.tool_dir("hungmkdir", "mkdir", HUNG_MKDIR)
        cls.hungsync = cls.tool_dir("hungsync", "sync", HUNG_SYNC)
        cls.hungmountpoint = cls.tool_dir("hungmountpoint", "mountpoint", HUNG_MOUNTPOINT)
        cls.slowbadrsync = cls.tool_dir("slowbadrsync", "rsync", "#!/bin/sh\nsleep 4\n" + BAD_RSYNC.split("\n", 1)[1])
        # cp that cannot restore from prev/: a rollback step that fails.
        # The source is the first argument that is not an option.
        # awk that cannot take a line out of the controller's settings (-v want=...); else the real one.
        cls.badawk = cls.tool_dir("badawk", "awk", '#!/bin/sh\ncase "$*" in *want=*) exit 1 ;; esac\n'
                                                   'exec /usr/bin/awk "$@"\n')
        cls.badcp = cls.tool_dir("badcp", "cp", '#!/bin/sh\nfor a; do case $a in -*) ;; */prev/*) exit 1 ;; *) break ;; '
                                              'esac; done\nexec /bin/cp "$@"\n')

    @classmethod
    def tool_dir(cls, name, tool, text):
        d = tempfile.mkdtemp(prefix=f"install_core.{name}.", dir=TMP)
        with open(os.path.join(d, tool), "w") as fh:
            fh.write(text)
        os.chmod(os.path.join(d, tool), 0o755)
        return d

    def setUp(self):
        super().setUp()  # Reaped: every process under this test's Fake is stopped after it
        self.f = Fake()
        self.sd = None
        # Keep the API port bound so the kernel cannot pick it again for the web port.
        with socket.socket() as api:
            api.bind(("127.0.0.1", 0))
            self.api, self.web = api.getsockname()[1], free_port()

    def tearDown(self):
        if self.sd:
            self.sd.stop()

    # ---- running the installer ----------------------------------------------------------
    def env(self, extra_path=()):
        base = dict(self.sd.env) if self.sd else dict(os.environ)
        base["PATH"] = os.pathsep.join([*extra_path, self.fakestat, self.fakebin, base["PATH"]])
        base["FAKE_STATFS"] = self.statfs_file()
        return {k: v for k, v in base.items() if k != "NOTIFY_SOCKET"}

    def statfs_file(self):
        return os.path.join(self.f.root, "fake-statfs")

    def statfs(self, line=None):
        """What stat -f says from now on (None: the real filesystem)."""
        if line is None:
            if os.path.exists(self.statfs_file()):
                os.remove(self.statfs_file())
            return
        with open(self.statfs_file(), "w") as fh:
            fh.write(line + "\n")

    def run_core(self, *args, core="good", own=STATION, f=None, systemctl=False, extra_path=(), wait="5", deadline=None,
                 extra_env=None, repo=None, ref="HEAD"):
        f = f or self.f
        cmd = ["bash", SCRIPT, "testhost", "--local", "--root", f.root, "--build-dir", self.builds[core],
               "--core", repo or self.repos[core], "--core-port", str(self.api), "--web-port", str(self.web)]
        if ref:  # None: no --core-ref, the installed core's own commit
            cmd += ["--core-ref", ref]
        if not systemctl:
            cmd.append("--no-systemctl")
        if own:
            cmd += ["--own-address", own]
        env = self.env(extra_path)
        env["GALE_CORE_WAIT_S"] = wait
        if deadline:
            env["GALE_SWITCH_DEADLINE_S"] = deadline
        env.update(extra_env or {})
        return subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=600, env=env)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}")
        return r

    def refused(self, r, text):
        self.assertEqual(r.returncode, 1, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}")
        self.assertIn(text, r.stderr)
        return r

    # ---- paths ---------------------------------------------------------------------------
    def lib(self, rel=""):
        return os.path.join(self.f.p(LIBREL), rel)

    def data(self, rel=""):
        return os.path.join(self.f.p("~/greybeard-ale/local"), rel)

    def store(self, rel=""):
        return os.path.join(self.f.p(STORE_REL), rel)

    def make_store(self, mounted=True, identity=True):
        """The store; by default holding this station's identity already (STORE/core/*.id), as a
        station whose data is on the store has it."""
        os.makedirs(self.store(), exist_ok=True)
        if identity:
            os.makedirs(self.store("core"), exist_ok=True)
            with open(self.store(f"core/{STATION}.id"), "w") as fh:
                fh.write("identity on the store\n")
            with open(self.store(f"core/{STATION}.db"), "w") as fh:
                fh.write("SQLite format 3")
        if mounted:
            open(self.f.p(MOUNT_REL + "/.fake-mounted"), "w").close()

    def make_local_station(self):
        """The station's identity and database under --dir (DIR/core), as on a host without a
        data store whose core has run."""
        os.makedirs(self.data("core"), exist_ok=True)
        for ext, body in ((".id", "identity\n"), (".db", "SQLite format 3")):
            with open(self.data(f"core/{STATION}{ext}"), "w") as fh:
                fh.write(body)

    @staticmethod
    def read(path):
        with open(path) as fh:
            return fh.read()

    @staticmethod
    def snapshot(root):
        out = {}
        for d, _, fs in os.walk(root):
            for x in fs:
                p = os.path.join(d, x)
                with open(p, "rb") as fh:
                    out[os.path.relpath(p, root)] = fh.read()
        return out

    # ---- the launcher run here, and the running core ----------------------------------------
    def launch(self, expect_rc=0, extra_path=()):
        """Run the installed launcher once (the stand-in writes its arguments and exits)."""
        env = self.env(extra_path)
        env["STANDIN_ONESHOT"] = "1"
        if os.path.exists(self.data("core-args")):
            os.remove(self.data("core-args"))
        r = subprocess.run([self.lib("appliance-core-launch")], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
        args = self.read(self.data("core-args")).splitlines() if os.path.exists(self.data("core-args")) else None
        return r.stdout + r.stderr, args

    def running_args(self):
        """The arguments of the core serving the station now (fake systemd), after it listens."""
        for _ in range(50):
            if subprocess.run(["ss", "-Hltn", f"sport = :{self.api}"], capture_output=True, text=True).stdout.strip():
                break
            time.sleep(0.1)
        else:
            self.fail(f"nothing listens on {self.api}: the station has no core")
        st = subprocess.run(["systemctl", "is-active", "appliance-core.service"], env=self.sd.env,
                            capture_output=True, text=True).stdout.strip()
        self.assertEqual(st, "active")
        return self.read(self.data("core-args")).splitlines()

    @staticmethod
    def opt(args, name):
        return args[args.index(name) + 1]

    def untouched(self, f=None):
        f = f or self.f
        self.assertFalse(os.path.exists(f.p(LIBREL)), "nothing installed")
        self.assertFalse(os.path.exists(f.p(UNIT)))

    def two_commits(self):
        """A core repo with an older and a newer commit; HEAD is the newer. The two build to
        different binaries (the newer holds one more string)."""
        d = make_core_repo(stand_in())
        g = ["git", "-C", d, "-c", "user.name=test", "-c", "user.email=test@invalid"]
        head = lambda: subprocess.run(g + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        older = head()
        with open(os.path.join(d, "src", "appliance-core", "main.cpp"), "a") as fh:
            fh.write('extern const char newer_core[];\nconst char newer_core[] = "a newer core";\n')
        subprocess.run(g + ["commit", "-q", "-a", "-m", "newer"], check=True, capture_output=True)
        return d, g, older, head()

    def ctl_conf(self, text=None):
        """The controller's settings on the host: written (mode 600, in its 700 directory) or read."""
        path = self.f.p(CTL_CONF)
        if text is not None:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
            os.chmod(path, 0o600)
        return self.read(path) if os.path.exists(path) else None


class Refusals(Base):
    def setUp(self):
        super().setUp()
        self.make_local_station()

    def test_usage_refusals(self):
        root = ["--local", "--root", TMP, "--no-systemctl"]
        good = self.repos["good"]
        for args in ([], ["testhost", "--bogus"], ["testhost", "--local"],
                     ["testhost", "--local", "--root", "relative"],
                     ["testhost", *root],  # no --core
                     ["testhost", *root, "--core", os.path.join(TMP, "no-such-core")],
                     ["testhost", *root, "--core", REPO],
                     ["testhost", *root, "--core", good, "--core-ref", "no-such-ref"],
                     ["testhost", *root, "--core", good],  # no --core-ref, and no core installed to keep
                     ["testhost", *root, "--core", good, "--core-ref", "HEAD", "--web-port", "x1"],
                     ["testhost", *root, "--core", good, "--core-ref", "HEAD", "--core-port", "4101"],
                     ["testhost", *root, "--core", good, "--core-ref", "HEAD", "--web-root", "relative/web"],
                     ["testhost", *root, "--core", good, "--core-ref", "HEAD", "--store", "relative/store"],
                     ["testhost", *root, "--core", good, "--core-ref", "HEAD", "--own-address", "k9test"],
                     ["testhost", *root, "--remove", "--core", good]):
            r = subprocess.run(["bash", SCRIPT] + args, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))

    def test_own_address_takes_the_core_station_rule(self):
        # The core's rule: 1-16 of A-Z, 0-9 and -. A good one passes the check and the run stops
        # at the next one (a bad --web-port, before anything is built); a bad one stops here.
        root = ["--local", "--root", TMP, "--no-systemctl"]
        base = ["testhost", *root, "--core", self.repos["good"], "--core-ref", "HEAD", "--web-port", "x1"]
        why = "--own-address must be an ALE address"
        for own in ("ABCDEFGHIJKLMNOP", "K9-TEST", "1234", "-K9", "K9-", "A"):
            r = subprocess.run(["bash", SCRIPT] + base + ["--own-address", own], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, (own, r.stderr))
            self.assertNotIn(why, r.stderr, own)
            self.assertIn("must be numbers", r.stderr, own)
        for own in ("ABCDEFGHIJKLMNOPQ", "k9test", "K9 TEST", "K9@", "K9_A", ""):
            r = subprocess.run(["bash", SCRIPT] + base + ["--own-address", own], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, (own, r.stderr))
            self.assertIn(why, r.stderr, own)

    def test_help(self):
        r = subprocess.run(["bash", SCRIPT, "--help"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        for word in ("--web-port", "--web-root", "/opt/gale/web", "--store", "--no-store", "--remove",
                     "STORE NOT MOUNTED", "noexec", "uror", "d10c6d7", "CPUQuota=25%", "RequiresMountsFor",
                     "rsync -a", "SHA-256", "rolls back", "mountpoint -q", "--no-controller", NOT_LIVE,
                     "default: the commit the core installed on HOST was", "No commit is kept in this script as a default"):
            self.assertIn(word, r.stdout)
        # greybeard-ale#19 part 3: no commit is kept here as a default; one goes stale.
        self.assertNotIn("0fb6c5b,", r.stdout)
        self.assertNotRegex(self.read(SCRIPT), r"CORE_REF=[0-9a-f]{7}")

    def test_core_without_web_port_refused(self):
        r = self.refused(self.run_core(core="noweb"), "has no --web-port")
        self.untouched()
        self.ok(self.run_core("--no-web", core="noweb"))

    def test_no_station_refused(self):
        self.refused(self.run_core(own=None), "no station")
        self.untouched()

    def test_no_data_dir_refused(self):
        f = Fake(data=False)
        self.refused(self.run_core(f=f), "no data directory")
        self.untouched(f)


class CoreRef(Base):
    """greybeard-ale#19 part 3. --core-ref had a commit as its default, and that commit went
    stale: on 2026-11-26 an install without --core-ref would have put a core two releases old
    back on Gangleri. Now a run without --core-ref builds the commit the installed core was
    built from (appliance-core.DEPLOYED, core=), and with no core installed it is refused."""

    def setUp(self):
        super().setUp()
        self.make_local_station()

    def deployed_core(self):
        return self.read(self.lib("appliance-core.DEPLOYED")).splitlines()[1]

    def test_without_core_ref_the_installed_core_is_built_never_an_older_one(self):
        repo, g, older, newer = self.two_commits()
        self.ok(self.run_core(repo=repo, ref=newer))
        self.assertEqual(self.deployed_core(), f"core={newer}")
        # The checkout now stands on the older commit, as a stale checkout does.
        subprocess.run(g + ["checkout", "-q", older], check=True, capture_output=True)
        r = self.ok(self.run_core(repo=repo, ref=None))
        self.assertIn(f"no --core-ref: building the commit the installed core was built from, {newer}", r.stdout)
        self.assertEqual(self.deployed_core(), f"core={newer}", "not downgraded")
        # An older core only when it is asked for by name.
        self.ok(self.run_core(repo=repo, ref=older))
        self.assertEqual(self.deployed_core(), f"core={older}")

    def export_of(self, repo, commit, trailer=True):
        """A one-commit export of COMMIT, made as the deploys make one: git archive, git init, one
        commit, here with the Source-Commit: trailer unless TRAILER is false."""
        d = tempfile.mkdtemp(prefix="install_core.export.", dir=TMP)
        self.addCleanup(shutil.rmtree, d, True)
        arch = subprocess.run(["git", "-C", repo, "archive", commit], check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", d], input=arch, check=True)
        g = ["git", "-C", d, "-c", "user.name=export", "-c", "user.email=export@invalid"]
        msg = ["-m", "export"] + (["-m", f"Source-Commit: {commit}"] if trailer else [])
        for c in (["init", "-q"], ["add", "-A"], ["commit", "-q"] + msg):
            subprocess.run(g + c, check=True, capture_output=True)
        return d, subprocess.run(g + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def test_a_one_commit_export_is_recorded_by_its_source_commit(self):
        """The record's core= is the commit the export was made from (its Source-Commit:
        trailer), core-export= the export's own. A run with no --core-ref on the same export
        builds the export again and keeps the record."""
        repo, g, older, newer = self.two_commits()
        exp, exp_sha = self.export_of(repo, newer)
        r = self.ok(self.run_core(repo=exp, ref="HEAD"))
        self.assertIn(f"a one-commit export of {newer}", r.stdout + r.stderr)
        rec = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertEqual(rec[1], f"core={newer}", rec)
        self.assertIn(f"core-export={exp_sha}", rec)
        self.assertEqual(rec[3], "sha256=" + self.sha256(self.lib("appliance-core")), rec)
        r = self.ok(self.run_core(repo=exp, ref=None))
        self.assertIn(f"no --core-ref: building the commit the installed core was built from, {exp_sha}", r.stdout)
        rec = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertEqual((rec[1], rec[-1]), (f"core={newer}", f"core-export={exp_sha}"), rec)
        # In the source checkout the source commit itself is built, and the record has no export.
        r = self.ok(self.run_core(repo=repo, ref=None))
        self.assertIn(f"building the commit the installed core was built from, {newer}", r.stdout)
        rec = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertEqual(rec[1], f"core={newer}")
        self.assertFalse([ln for ln in rec if ln.startswith("core-export=")], rec)

    def test_an_export_without_the_trailer_is_recorded_by_its_own_commit(self):
        repo, g, older, newer = self.two_commits()
        exp, exp_sha = self.export_of(repo, newer, trailer=False)
        self.ok(self.run_core(repo=exp, ref="HEAD"))
        rec = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertEqual(rec[1], f"core={exp_sha}", rec)
        self.assertFalse([ln for ln in rec if ln.startswith("core-export=")], rec)

    # ---- the record is the installed binary's, or it is not used (review, minor) --------------
    def sha256(self, path):
        return subprocess.run(["sha256sum", path], check=True, capture_output=True, text=True).stdout.split()[0]

    def test_each_commit_is_built_from_its_own_objects(self):
        """git archive gives every file its commit's time, so in one build directory the
        sources of the next commit named can be older than the last build's objects. The
        binary installed is still that commit's own, never the last build's again."""
        repo, g, older, newer = self.two_commits()

        def newer_installed():
            with open(self.lib("appliance-core"), "rb") as fh:
                return b"a newer core" in fh.read()
        self.ok(self.run_core(repo=repo, ref=older))
        self.assertFalse(newer_installed())
        self.ok(self.run_core(repo=repo, ref=newer))
        self.assertTrue(newer_installed(), "the newer commit's binary, not the older build's again")
        self.ok(self.run_core(repo=repo, ref=older))
        self.assertFalse(newer_installed(), "the older commit's binary, not the newer build's again")
        self.assertEqual(self.read(self.lib("appliance-core.DEPLOYED")).splitlines()[1], f"core={older}")

    def test_record_carries_the_binarys_sha256(self):
        self.ok(self.run_core())
        rec = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertEqual(rec[3], "sha256=" + self.sha256(self.lib("appliance-core")), rec)
        self.assertTrue(rec[1].startswith("core=") and rec[2].startswith("installed="), rec)

    def test_record_that_is_not_the_installed_binarys_is_refused(self):
        """The record is written last. A kill or power loss after the new binary is in place
        leaves a record that names the old commit, and a run without --core-ref would build
        that one: a downgrade. The record's sha256 is not the binary's then, and the run is
        refused."""
        repo, g, older, newer = self.two_commits()
        self.ok(self.run_core(repo=repo, ref=older))
        old_record = self.read(self.lib("appliance-core.DEPLOYED"))
        self.ok(self.run_core(repo=repo, ref=newer))
        with open(self.lib("appliance-core.DEPLOYED"), "w") as fh:  # the newer binary, the older record
            fh.write(old_record)
        before = self.snapshot(self.f.root)
        r = self.run_core(repo=repo, ref=None)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--core-ref REF is needed", r.stderr)
        self.assertIn("is not the one", r.stderr)
        self.assertIn("sha256", r.stderr)
        self.assertNotIn("building the commit the installed core was built from", r.stdout)
        self.assertEqual(self.snapshot(self.f.root), before, "nothing was changed")
        # Named, the commit is installed, and the record is the binary's again.
        self.ok(self.run_core(repo=repo, ref=newer))
        self.ok(self.run_core(repo=repo, ref=None))

    def test_record_with_no_sha256_is_refused(self):
        """A record written before it carried one cannot be checked against the binary."""
        self.ok(self.run_core())
        rec = self.lib("appliance-core.DEPLOYED")
        lines = self.read(rec).splitlines()
        with open(rec, "w") as fh:
            fh.write("\n".join(lines[:3]) + "\n")
        before = self.snapshot(self.f.root)
        r = self.run_core(ref=None)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--core-ref REF is needed", r.stderr)
        self.assertIn("carries no sha256", r.stderr)
        self.assertEqual(self.snapshot(self.f.root), before, "nothing was changed")

    def test_without_core_ref_and_no_installed_core_refused(self):
        r = self.run_core(ref=None)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--core-ref REF is needed: testhost has no installed core", r.stderr)
        self.untouched()

    def test_installed_commit_not_in_the_checkout_refused(self):
        """The record names a commit this checkout does not have (not fetched), or is not a
        commit's name at all: refused, never a guess at another commit."""
        self.ok(self.run_core())
        rec = self.lib("appliance-core.DEPLOYED")
        lines = self.read(rec).splitlines()
        for core, why in (("core=" + "0123456789abcdef" * 2 + "01234567", "--core: no commit 0123456789abcdef"),
                          ("core=HEAD", "has no installed core"), ("", "has no installed core")):
            with open(rec, "w") as fh:
                fh.write("\n".join([lines[0], core, lines[2]]) + "\n")
            before = self.snapshot(self.f.root)
            r = self.run_core(ref=None)
            self.assertEqual(r.returncode, 2, (core, r.stdout, r.stderr))
            self.assertIn(why, r.stderr)
            self.assertEqual(self.snapshot(self.f.root), before, "nothing was changed")


class Controller(Base):
    """Roadmap #18 stage 1, decision D11 ("lean SIS now"): the core reaches the station
    controller (gale-rx) over STANAG 5066 SIS and nothing else, one Unix socket per service at
    /run/gale-rx/sis-<service>.sock, and reads its status on /run/gale-rx/control.sock (the
    core's docs/api.md, "Keying"; docs/station-controller.md). The controller serves SIS only
    to the control group of the unit its core-unit names. The core never talks to gale-key."""

    def setUp(self):
        super().setUp()
        self.make_local_station()

    def test_core_reaches_the_controller_over_sis(self):
        r = self.ok(self.run_core(core="sis"))
        self.assertIn("the core reaches the station controller over SIS: /run/gale-rx/sis-<service>.sock", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--link"), "controller")
        self.assertEqual(self.opt(args, "--controller-sis-dir"), self.f.p(CTL_RUN))
        self.assertEqual(self.opt(args, "--controller-socket"), self.f.p(CTL_RUN + "/control.sock"))
        # The controller runs gale-tx, and gale-key's socket is not the core's to know.
        for o in ("--tx-cmd", "--tx-arg", "--gale-key-socket"):
            self.assertNotIn(o, args)
        self.assertFalse(any("gale-key" in a for a in args), args)
        self.assertEqual(self.opt(args, "--outbox"), self.data("core/outbox"))
        self.assertEqual(self.opt(args, "--captures"), self.data("captures"))

    def test_switch_starts_the_core_on_the_controllers_link(self):
        """With systemd: the unit's launcher starts the core with the link, and it answers."""
        self.sd = FakeSystemd(self.f)
        self.ctl_conf("")
        r = self.ok(self.run_core(core="sis", systemctl=True))
        self.assertIn(f"appliance-core: active, answering on 127.0.0.1:{self.api}", r.stdout)
        args = self.running_args()
        self.assertEqual(self.opt(args, "--link"), "controller")
        self.assertEqual(self.opt(args, "--controller-sis-dir"), self.f.p(CTL_RUN))
        self.assertNotIn("--tx-cmd", args)
        self.assertEqual(self.ctl_conf(), CORE_UNIT_LINE)

    def test_controller_dir_option(self):
        self.ok(self.run_core("--controller-dir", "/run/elsewhere", core="sis"))
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--controller-sis-dir"), self.f.p("run/elsewhere"))
        self.assertEqual(self.opt(args, "--controller-socket"), self.f.p("run/elsewhere/control.sock"))
        r = subprocess.run(["bash", SCRIPT, "testhost", "--local", "--root", TMP, "--no-systemctl", "--core",
                            self.repos["sis"], "--core-ref", "HEAD", "--controller-dir", "run/x"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_core_without_the_link_keeps_its_burst_path(self):
        """A core from before stage 1 has no link to the controller: it is started as it was,
        and the controller's settings are left alone."""
        self.ctl_conf("scu17-serial = TEST0000\n")
        r = self.ok(self.run_core())
        self.assertIn("has no link to the station controller (--controller-sis-dir)", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--tx-cmd"), self.f.p("~/.local/bin/gale-tx"))
        for o in ("--link", "--controller-sis-dir", "--controller-socket"):
            self.assertNotIn(o, args)
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n")

    def test_unit_is_the_one_the_controller_serves(self):
        """The controller accepts a SIS peer only when its control group is, whole, the one
        systemd gives for core-unit. So the core is a unit of the system manager, the name the
        installer gives the controller is that unit's own, and nothing in the unit moves its
        processes to another control group.

        This test reads files only: where the unit is, its name against the controller's
        settings as gale-rx reads them, and its text. That the core such a unit starts does
        pass the controller's check is the next test's, with a real peer."""
        self.ctl_conf("")
        self.ok(self.run_core(core="sis"))
        conf = gale_rx.load_conf(os.path.dirname(self.f.p(CTL_CONF)))
        self.assertTrue(sis.UNIT_RE.match(conf["core-unit"]), conf["core-unit"])
        # The unit of that name is the system manager's: /etc/systemd/system, never a user unit.
        self.assertTrue(os.path.isfile(self.f.p("etc/systemd/system/" + conf["core-unit"])))
        self.assertEqual(self.f.p("etc/systemd/system/" + conf["core-unit"]), self.f.p(UNIT))
        self.assertFalse(os.path.exists(self.f.p("~/.config/systemd/user")), "no user unit is made")
        unit = self.read(self.f.p(UNIT))
        for key in ("Delegate=", "Slice="):
            self.assertNotIn("\n" + key, unit)
        # What the unit says of that check is what the design says of it (review, minor): the
        # launcher is the station user's file, and core-unit is in a file that user writes.
        self.assertIn("guards against mistakes only", unit)
        self.assertNotIn("to this unit alone", unit)

    def test_core_the_unit_starts_passes_the_controllers_peer_check(self):
        """A real peer through the controller's own check, tools/sis.py peer_refusal, with
        nothing faked: the core that the installed unit's ExecStart starts connects to a SIS
        socket, the check takes its pid by SO_PEERCRED, reads its control group from /proc and
        compares it with the one systemd gives for the unit. The core passes; a process outside
        the unit, on the same socket, is refused.

        What cannot be done here, and why. The unit under test is the system manager's
        appliance-core.service, and only root can start a system unit, so a process cannot be
        put in /system.slice/appliance-core.service on a test host. The installed unit's
        ExecStart is therefore run as a transient unit of this user's manager, under a name of
        its own (systemd-run --user). systemd gives it a control group of its own in the same
        way, and the controller's code finds it by the same call (sis.unit_cgroup asks the
        system manager, then the user's). So this shows that the launcher and the core it
        starts stay, whole, in the control group of the unit that started them, and that the
        check tells them from any other process. It does not show the system unit's own
        group: that is the previous test's reading of the unit (the system manager's
        directory, the name in core-unit, no Delegate or Slice), and status.sis on the station.
        Skipped where no user manager answers."""
        run, ctl = shutil.which("systemd-run"), shutil.which("systemctl")
        if not run or not ctl or subprocess.run([run, "--user", "--collect", "--quiet", "--wait", "true"],
                                                capture_output=True, timeout=60).returncode != 0:
            self.skipTest("no user systemd manager here to give a unit a control group of its own")
        os.makedirs(self.f.p(CTL_RUN))
        dfd = os.open(self.f.p(CTL_RUN), os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, dfd)
        srv = socket.socket(socket.AF_UNIX)
        self.addCleanup(srv.close)
        # By the directory's descriptor: its path is longer than a Unix socket's may be.
        srv.bind(f"/proc/self/fd/{dfd}/sis-standin.sock")
        srv.listen(4)
        srv.settimeout(30)
        self.ok(self.run_core(core="sis"))
        unit = self.read(self.f.p(UNIT))
        start = [line.split("=", 1)[1] for line in unit.splitlines() if line.startswith("ExecStart=")]
        self.assertEqual(start, [self.lib("appliance-core-launch")])
        name = f"gale-test-core-{os.getpid()}-{self.api}.service"
        self.assertTrue(sis.UNIT_RE.match(name), name)
        self.addCleanup(subprocess.run, [ctl, "--user", "stop", name], capture_output=True, timeout=60)
        r = subprocess.run([run, "--user", "--collect", "--quiet", "--unit=" + name,
                            "--setenv=PATH=" + self.env()["PATH"], start[0]], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            st = subprocess.run([ctl, "--user", "show", "-p", "ActiveState", "-p", "Result", "-p", "ExecMainStatus", name],
                                capture_output=True, text=True).stdout
            self.fail(f"the core the unit starts never connected: {st} {self.read(self.data('core.json')) if os.path.exists(self.data('core.json')) else ''}")
        self.addCleanup(conn.close)
        # The peer is the core itself, started by the unit's launcher.
        pid = sis.peer_pid(conn)
        self.assertEqual(os.path.realpath(f"/proc/{pid}/exe"), os.path.realpath(self.lib("appliance-core")))
        # The unit's control group, asked of systemd as the controller asks it.
        cgroup, why = sis.unit_cgroup(name)
        self.assertIsNone(why)
        self.assertTrue(cgroup.endswith("/" + name), cgroup)
        self.assertIsNone(sis.peer_refusal(conn, cgroup), "the core the unit started is served")
        # A process that is not in the unit: this test, on the same socket.
        mine = socket.socket(socket.AF_UNIX)
        self.addCleanup(mine.close)
        mine.connect(f"/proc/self/fd/{dfd}/sis-standin.sock")
        other, _ = srv.accept()
        self.addCleanup(other.close)
        self.assertEqual(sis.peer_pid(other), os.getpid())
        self.assertEqual(sis.peer_refusal(other, cgroup), "the peer does not run in core-unit")
        # With no control group known for core-unit (none set, or the unit not running), no one.
        self.assertEqual(sis.peer_refusal(conn, None), "core-unit's control group is not known: SIS is served to no one")

    def test_controller_is_told_the_cores_unit(self):
        for before in ("scu17-serial = TEST0000\n# core-unit = old.service\n", "modem-commit = 0123abc", ""):
            self.ctl_conf(before)
            r = self.ok(self.run_core(core="sis"))
            want = before + ("" if before.endswith("\n") or not before else "\n") + CORE_UNIT_LINE
            self.assertEqual(self.ctl_conf(), want)
            self.assertEqual(os.stat(self.f.p(CTL_CONF)).st_mode & 0o777, 0o600)
            self.assertIn("set core-unit = appliance-core.service in", r.stdout)
            # As the controller itself reads it, and a unit name it takes (tools/sis.py).
            conf = gale_rx.load_conf(os.path.dirname(self.f.p(CTL_CONF)))
            self.assertEqual(conf["core-unit"], "appliance-core.service")
            self.assertEqual(conf["core-cgroup"], "")
            self.assertTrue(sis.UNIT_RE.match(conf["core-unit"]))
            self.assertIn("gale-rx reads it at its next start", r.stdout)
            r = self.ok(self.run_core(core="sis"))  # again: said, not written twice
            self.assertEqual(self.ctl_conf(), want)
            self.assertIn("already names appliance-core.service", r.stdout)
            self.assertEqual([x for x in os.listdir(os.path.dirname(self.f.p(CTL_CONF))) if x != "gale-rx.conf"], [])

    # ---- core-unit is set inside the switch, and taken back by a rollback (review M4) ----------
    def test_core_unit_is_set_only_after_the_new_core_is_active(self):
        """The controller serves SIS to whatever unit core-unit names, so the line goes in only
        once the new core runs: after the switch's "active" line, never before the switch."""
        self.sd = FakeSystemd(self.f)
        self.ctl_conf("scu17-serial = TEST0000\n")
        r = self.ok(self.run_core(core="sis", systemctl=True))
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n" + CORE_UNIT_LINE)
        out = r.stdout
        self.assertLess(out.index("appliance-core: active, answering"), out.index("set core-unit = appliance-core.service in"))
        self.assertLess(out.index("the switch runs on testhost by itself"), out.index("set core-unit = "))

    def test_core_that_does_not_start_leaves_the_controller_untold(self):
        """A first install that fails and rolls back ("there was no core before this run"): with
        no system unit of that name the controller would look for a user unit of it, which any
        process of the station user can start. core-unit is not there afterwards."""
        self.sd = FakeSystemd(self.f)
        for before in ("scu17-serial = TEST0000\n", None):
            if before is None:
                os.remove(self.f.p(CTL_CONF))
            else:
                self.ctl_conf(before)
            r = self.refused(self.run_core(core="deadsis", systemctl=True, wait="2"), "nothing listened on")
            self.assertIn("failed and rolled back", r.stderr)
            if before is not None:  # the first of the two runs, on a host with no core at all
                self.assertIn("there was no core before this run, and none is installed now", r.stderr)
            self.assertFalse(os.path.exists(self.f.p(UNIT)))
            self.assertEqual(self.ctl_conf(), before)
            self.assertNotIn("set core-unit", r.stdout + r.stderr)

    def test_rollback_takes_core_unit_back_out(self):
        """A failure after the line went in (the DEPLOYED record cannot be written): the
        rollback removes the line this run added, and only that line."""
        self.sd = FakeSystemd(self.f)
        os.makedirs(self.lib("appliance-core.DEPLOYED"))  # the last step of the switch fails
        for before in ("scu17-serial = TEST0000\n# core-unit = old.service\n", None):
            if before is None:
                os.remove(self.f.p(CTL_CONF))
            else:
                self.ctl_conf(before)
            r = self.refused(self.run_core(core="sis", systemctl=True), "cannot write")
            self.assertIn("set core-unit = appliance-core.service in", r.stderr)
            self.assertIn("took core-unit = appliance-core.service back out of", r.stderr)
            self.assertEqual(self.ctl_conf(), before)
            self.assertEqual([x for x in os.listdir(os.path.dirname(self.f.p(CTL_CONF))) if x != "gale-rx.conf"], [])
        # A line that was there before this run is not this run's to remove.
        self.ctl_conf(CORE_UNIT_LINE)
        r = self.refused(self.run_core(core="sis", systemctl=True), "cannot write")
        self.assertEqual(self.ctl_conf(), CORE_UNIT_LINE)
        self.assertNotIn("back out of", r.stderr)

    def test_rollback_that_cannot_take_core_unit_back_is_mixed(self):
        self.sd = FakeSystemd(self.f)
        os.makedirs(self.lib("appliance-core.DEPLOYED"))
        self.ctl_conf("scu17-serial = TEST0000\n")
        r = self.run_core(core="sis", systemctl=True, extra_path=(self.badawk,))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("MIXED STATE: the rollback stopped at: take core-unit back out of the station controller's settings",
                      r.stderr)

    # ---- "done" is not "the station can send" (review M5) -------------------------------------
    def test_send_path_not_live_is_the_runs_last_line(self):
        """The run retires the core's old route and starts it on the controller's link, and
        gale-rx reads core-unit only when it starts. Until it is restarted it refuses the core
        on every SIS socket. The run says so, plainly, as its last line."""
        self.ctl_conf("scu17-serial = TEST0000\n")
        r = self.ok(self.run_core(core="sis"))
        last = r.stdout.splitlines()[-1]
        self.assertIn(NOT_LIVE, last)
        self.assertIn(self.f.p(CTL_CONF), last)
        self.assertIn("done: appliance-core at", r.stdout.splitlines()[-2])
        # Again: the line was there before this run, so this run changed nothing for gale-rx.
        r = self.ok(self.run_core(core="sis"))
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)
        self.assertIn("done: appliance-core at", r.stdout.splitlines()[-1])

    def test_send_path_not_live_without_a_controller(self):
        r = self.ok(self.run_core(core="sis"))
        last = r.stdout.splitlines()[-1]
        self.assertIn(NOT_LIVE, last)
        self.assertIn("no station controller", last)
        self.assertIn("--no-controller", last)

    def test_send_path_line_only_when_this_run_left_it_dead(self):
        self.ctl_conf("core-cgroup = /system.slice/appliance-core.service\n")
        r = self.ok(self.run_core(core="sis"))
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)
        r = self.ok(self.run_core())  # a core with no link sends as it did
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)

    def test_send_path_not_live_is_not_said_of_a_run_that_rolled_back(self):
        self.sd = FakeSystemd(self.f)
        self.ctl_conf("")
        r = self.refused(self.run_core(core="deadsis", systemctl=True, wait="2"), "nothing listened on")
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)

    def test_no_controller_keeps_the_burst_path(self):
        """The core's api.md keeps link = burst for practice and test stands: a host with no
        station controller is not moved onto a link that nothing answers."""
        self.ctl_conf("scu17-serial = TEST0000\n")
        r = self.ok(self.run_core("--no-controller", core="sis"))
        self.assertIn("--no-controller: ", r.stdout)
        self.assertIn("burst path", r.stdout)
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)
        self.assertNotIn("the core reaches the station controller over SIS", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--tx-cmd"), self.f.p("~/.local/bin/gale-tx"))
        for o in ("--link", "--controller-sis-dir", "--controller-socket"):
            self.assertNotIn(o, args)
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n", "the controller's settings are not touched")
        # Said only where it means something: a core with no link has no link to leave out.
        r = self.ok(self.run_core("--no-controller"))
        self.assertNotIn("--no-controller: ", r.stdout)
        r = subprocess.run(["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl", "--remove",
                            "--no-controller"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    # ---- gale-rx.conf is changed under a lock (review, minor) ---------------------------------
    def hold_ctl_lock(self):
        """Another installer at work on the controller's settings: it holds the lock on their
        directory. Returns the function that lets the lock go (flock and the sleep it runs both
        hold it, so both are stopped: the holder's whole process group)."""
        holder = subprocess.Popen(["flock", os.path.dirname(self.f.p(CTL_CONF)), "sleep", "120"],
                                  start_new_session=True)

        def let_go():
            try:
                os.killpg(holder.pid, signal.SIGKILL)
            except OSError:
                pass
            holder.wait()
        self.addCleanup(let_go)
        time.sleep(0.5)
        return let_go

    def test_controller_settings_are_changed_under_a_lock(self):
        """install_rx_sched.sh and this installer both rewrite gale-rx.conf by read, copy and
        rename; two at once lose a line. Each change is made under a lock on the file's
        directory. While another holds it, nothing is written; a lock not had in time fails
        the switch, which rolls back."""
        self.ctl_conf("scu17-serial = TEST0000\n")
        self.hold_ctl_lock()
        r = self.refused(self.run_core(core="sis", extra_env={"GALE_CTL_LOCK_WAIT_S": "1"}), "cannot set core-unit in")
        self.assertIn("the lock on", r.stderr)
        self.assertIn("failed and rolled back", r.stderr)
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n")
        self.assertEqual([x for x in os.listdir(os.path.dirname(self.f.p(CTL_CONF))) if x != "gale-rx.conf"], [])

    def test_controller_settings_wait_for_the_lock(self):
        self.ctl_conf("scu17-serial = TEST0000\n")
        let_go = self.hold_ctl_lock()
        released = []

        def release():
            released.append(time.time())
            let_go()
        timer = threading.Timer(6.0, release)
        timer.start()
        self.addCleanup(timer.cancel)
        r = self.ok(self.run_core(core="sis", extra_env={"GALE_CTL_LOCK_WAIT_S": "60"}))
        self.assertTrue(released, "the lock was still held when the run ended")
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n" + CORE_UNIT_LINE)
        self.assertGreaterEqual(os.stat(self.f.p(CTL_CONF)).st_mtime, released[0] - 0.05,
                                "written only once the lock was let go")
        self.assertIn("set core-unit = appliance-core.service in", r.stdout)

    # ---- --remove takes core-unit out again (final pass on the review, M4 by another way) -----
    def remove(self, extra_env=None):
        env = self.env()
        env.update(extra_env or {})
        return subprocess.run(["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl",
                               "--remove"], capture_output=True, text=True, timeout=120, env=env)

    def test_remove_takes_core_unit_out_of_the_controllers_settings(self):
        """With the core's unit removed, no unit of the system manager has the name core-unit
        gives. The controller would then look for a user unit of that name (tools/sis.py
        unit_cgroup), which any process of the station user can start. So --remove takes the
        line out, however it is written, and keeps every other line."""
        for line in (CORE_UNIT_LINE, "Core-Unit=appliance-core.service   # by hand\n"):
            self.ctl_conf("scu17-serial = TEST0000\n")
            self.ok(self.run_core(core="sis"))
            self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n" + CORE_UNIT_LINE)
            self.ctl_conf("scu17-serial = TEST0000\n" + line + "modem-commit = abc1234\n")
            r = self.remove()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse(os.path.exists(self.f.p(UNIT)))
            self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\nmodem-commit = abc1234\n")
            self.assertEqual(os.stat(self.f.p(CTL_CONF)).st_mode & 0o777, 0o600)
            self.assertIn("took core-unit = appliance-core.service out of", r.stdout)
            # As the controller itself reads it: no core-unit, so every SIS client is refused.
            self.assertEqual(gale_rx.load_conf(os.path.dirname(self.f.p(CTL_CONF)))["core-unit"], "")
            self.assertEqual([x for x in os.listdir(os.path.dirname(self.f.p(CTL_CONF))) if x != "gale-rx.conf"], [])

    def test_remove_with_the_unit_gone_already_still_takes_core_unit_out(self):
        self.ctl_conf(CORE_UNIT_LINE)
        r = self.remove()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no appliance-core unit at", r.stdout)
        self.assertIn("took core-unit = appliance-core.service out of", r.stdout)
        self.assertEqual(self.ctl_conf(), "")

    def test_remove_leaves_settings_that_do_not_name_this_core(self):
        """Another core-unit, a core-cgroup (systemd is not asked then) and a note are not this
        installer's to change; nor is a host with no controller given a file."""
        for text in ("core-unit = some-other.service\n",
                     "core-cgroup = /system.slice/appliance-core.service\ncore-unit = appliance-core.service\n",
                     "scu17-serial = TEST0000\n# core-unit = appliance-core.service\n"):
            self.ctl_conf(text)
            r = self.remove()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.ctl_conf(), text)
            self.assertNotIn("took core-unit", r.stdout + r.stderr)
        os.remove(self.f.p(CTL_CONF))
        os.rmdir(os.path.dirname(self.f.p(CTL_CONF)))
        r = self.remove()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.dirname(self.f.p(CTL_CONF))))

    def test_remove_that_cannot_take_core_unit_out_says_so_and_fails(self):
        """Under the same lock as every change to gale-rx.conf. A lock not had in time: the
        unit is removed all the same, the line is named as still there, and the run fails."""
        self.ctl_conf("")
        self.ok(self.run_core(core="sis"))
        self.assertEqual(self.ctl_conf(), CORE_UNIT_LINE)
        self.hold_ctl_lock()
        r = self.remove({"GALE_CTL_LOCK_WAIT_S": "1"})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.f.p(UNIT)))
        self.assertIn("could not be taken out of", r.stderr)
        self.assertIn("the lock on", r.stderr)
        self.assertIn("by hand", r.stderr)
        self.assertEqual(self.ctl_conf(), CORE_UNIT_LINE)

    def test_no_controller_settings_file_yet(self):
        """The controller's directory is there (gale-rx is installed) but it has no settings yet."""
        os.makedirs(os.path.dirname(self.f.p(CTL_CONF)), mode=0o700)
        self.ok(self.run_core(core="sis"))
        self.assertEqual(self.ctl_conf(), CORE_UNIT_LINE)
        self.assertEqual(os.stat(self.f.p(CTL_CONF)).st_mode & 0o777, 0o600)

    def test_no_controller_on_the_host(self):
        r = self.ok(self.run_core(core="sis"))
        self.assertIn("no station controller's settings on testhost", r.stdout)
        self.assertIn("core-unit = appliance-core.service", r.stdout)
        self.assertFalse(os.path.exists(self.f.p("~/.local/share")), "nothing made for a controller that is not there")

    def test_another_core_unit_refused(self):
        self.ctl_conf("core-unit = some-other.service\n")
        before = self.snapshot(self.f.root)
        r = self.refused(self.run_core(core="sis"), "names another core-unit")
        self.assertIn("Nothing was replaced", r.stderr)
        self.assertEqual(self.snapshot(self.f.root), before, "nothing changed, and no staged copy left behind")

    def test_core_cgroup_is_left_alone(self):
        """core-cgroup set: the controller does not ask systemd, and its settings are its own."""
        text = "core-cgroup = /system.slice/appliance-core.service\n"
        self.ctl_conf(text)
        r = self.ok(self.run_core(core="sis"))
        self.assertEqual(self.ctl_conf(), text)
        self.assertIn("sets core-cgroup", r.stdout)

    def test_gale_key_socket_retires_from_the_settings(self):
        """The settings file may not point the core at gale-key, or at another controller: the
        run stops before anything is replaced, and the launcher refuses such a file too."""
        self.ok(self.run_core(core="sis"))
        conf = self.data("appliance.conf")
        for key in ("gale-key-socket", "controller-socket"):
            with open(conf, "w") as fh:
                fh.write(f"station = {STATION}\ntx-mode = 600S\n {key} = /run/gale-key/key.sock\n")
            before = self.snapshot(self.f.root)
            r = self.refused(self.run_core(core="sis"), f"{key} is set in")
            self.assertIn("Nothing was replaced", r.stderr)
            self.assertEqual(self.snapshot(self.f.root), before, "nothing changed, and no staged copy left behind")
            env = self.env()
            p = subprocess.Popen([self.lib("appliance-core-launch")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env=env, start_new_session=True)
            self.addCleanup(stop_popen, p)
            line = p.stdout.readline()
            stop_popen(p)
            self.assertIn(f"appliance-core not started; bad settings: {key} is set in appliance.conf", line)
        # A note, or a core with no such link: the line is the old core's own, and stays.
        with open(conf, "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\n# gale-key-socket = /run/gale-key/key.sock\n")
        self.ok(self.run_core(core="sis"))
        with open(conf, "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\ngale-key-socket = /run/gale-key/key.sock\n")
        self.ok(self.run_core())

    def test_first_settings_file_says_where_the_route_is(self):
        self.ok(self.run_core(core="sis"))
        text = self.read(self.lib("appliance.conf.default"))
        self.assertIn("gale-key-socket", text)
        self.assertIn("station controller", text)
        self.assertNotIn("\ngale-key-socket", text)
        self.assertIn("\ntx-mode = 600S\n", text, "a core a rollback restarts still needs it")


class BothInstallers(Base):
    """Review M6. scripts/install_gale_term.sh --core installs the same core, with the same unit
    and launcher, from the functions it sources out of install_core.sh. It derived no link
    and ran none of the link's refusals, so run after install_core.sh it put a core that has
    the controller's link back on --tx-cmd, and the controller refuses that core's retired
    requests: every send died. It also recorded the core's commit only in
    ~/gale-term/DEPLOYED_COMMIT, so a later install_core.sh with no --core-ref had no record
    to keep. Now one function (core_link) gives both the route and its refusals, and both
    write LIB/appliance-core.DEPLOYED."""

    def setUp(self):
        super().setUp()
        self.make_local_station()

    def run_gt(self, *args, core="sis", own=STATION, systemctl=False, wait="5", repo=None, ref="HEAD"):
        """install_gale_term.sh --core against this test's fake host, with a stand-in core."""
        build = self.builds[core] + "-gt"
        os.makedirs(build, exist_ok=True)
        cmd = ["bash", GT_SCRIPT, "testhost", "--local", "--root", self.f.root, "--build-dir", build, "--no-tx",
               "--no-codec2", "--core", repo or self.repos[core], "--core-ref", ref, "--core-port", str(self.api)]
        if not systemctl:
            cmd.append("--no-systemctl")
        if own:
            cmd += ["--own-address", own]
        env = self.env()
        env["GALE_CORE_WAIT_S"] = wait
        return subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=600, env=env)

    def test_gale_term_core_takes_the_controllers_link(self):
        r = self.ok(self.run_gt())
        self.assertIn("the core reaches the station controller over SIS: /run/gale-rx/sis-<service>.sock", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--link"), "controller")
        self.assertEqual(self.opt(args, "--controller-sis-dir"), self.f.p(CTL_RUN))
        self.assertEqual(self.opt(args, "--controller-socket"), self.f.p(CTL_RUN + "/control.sock"))
        for o in ("--tx-cmd", "--tx-arg", "--gale-key-socket"):
            self.assertNotIn(o, args)
        # The same words on the launcher's command line as install_core.sh gives, on another host.
        route = lambda a: a[a.index("--link"):a.index("--link") + 6]
        mine = route(args)
        self.f = Fake()
        self.make_local_station()
        self.ok(self.run_core(core="sis"))
        _, args = self.launch()
        self.assertEqual([x.replace(self.f.root, "ROOT") for x in route(args)],
                         [x.replace(os.path.dirname(os.path.dirname(mine[5])), "ROOT") for x in mine])

    def test_gale_term_says_when_the_send_path_is_not_live(self):
        r = self.ok(self.run_gt())
        last = r.stdout.splitlines()[-1]
        self.assertIn(NOT_LIVE, last)
        self.assertIn("--no-controller", last)
        self.assertIn("done: testhost tty1 runs gale-term", r.stdout.splitlines()[-2])
        self.ctl_conf("")
        r = self.ok(self.run_gt())
        self.assertIn(NOT_LIVE, r.stdout.splitlines()[-1])
        self.assertIn(self.f.p(CTL_CONF), r.stdout.splitlines()[-1])
        r = self.ok(self.run_gt())
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)

    def test_gale_term_no_controller_keeps_the_burst_path(self):
        self.ctl_conf("")
        r = self.ok(self.run_gt("--no-controller"))
        self.assertIn("--no-controller: ", r.stdout)
        self.assertNotIn("SEND PATH NOT LIVE", r.stdout + r.stderr)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--tx-cmd"), self.f.p("~/.local/bin/gale-tx"))
        self.assertNotIn("--link", args)
        self.assertEqual(self.ctl_conf(), "")
        # It is an option of --core: alone, or with --uninstall, it is a usage error.
        for args in (["--no-controller"], ["--uninstall", "--no-controller"]):
            r = subprocess.run(["bash", GT_SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl",
                                *args], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))

    def test_gale_term_remove_core_takes_core_unit_out(self):
        """--remove-core and --uninstall remove the same unit, by the same function."""
        for mode in ("--remove-core", "--uninstall"):
            self.ctl_conf("scu17-serial = TEST0000\n")
            self.ok(self.run_gt())
            self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n" + CORE_UNIT_LINE)
            r = subprocess.run(["bash", GT_SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl", mode],
                               capture_output=True, text=True, timeout=120, env=self.env())
            self.assertEqual(r.returncode, 0, (mode, r.stdout, r.stderr))
            self.assertFalse(os.path.exists(self.f.p(UNIT)), mode)
            self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n", mode)
            self.assertIn("took core-unit = appliance-core.service out of", r.stdout)

    def test_gale_term_core_without_the_link_keeps_the_burst_path(self):
        r = self.ok(self.run_gt(core="good"))
        self.assertIn("has no link to the station controller (--controller-sis-dir)", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--tx-cmd"), self.f.p("~/.local/bin/gale-tx"))
        self.assertNotIn("--link", args)

    def test_gale_term_core_runs_the_links_refusals(self):
        """Each stops the run before anything on the host is changed."""
        self.ctl_conf("core-unit = some-other.service\n")
        before = self.snapshot(self.f.root)
        r = self.refused(self.run_gt(), "names another core-unit")
        self.assertIn("Nothing was replaced", r.stderr)
        self.assertEqual(self.snapshot(self.f.root), before)
        self.assertFalse(os.path.exists(self.f.p("~/gale-term")))
        os.remove(self.f.p(CTL_CONF))
        with open(self.data("appliance.conf"), "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\ngale-key-socket = /run/gale-key/key.sock\n")
        before = self.snapshot(self.f.root)
        self.refused(self.run_gt(), "gale-key-socket is set in")
        self.assertEqual(self.snapshot(self.f.root), before)
        self.assertFalse(os.path.exists(self.f.p("~/gale-term")))
        # A core with no link has no such route to refuse: the line is the old core's own.
        self.ok(self.run_gt(core="good"))

    def test_gale_term_core_checks_the_installed_core_takes_the_settings(self):
        self.ok(self.run_gt(core="strict"))
        with open(self.data("appliance.conf"), "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\namateur-words = /somewhere/words\n")
        before = self.snapshot(self.f.root)
        r = self.refused(self.run_gt(core="amateur"), "the installed appliance-core refuses")
        self.assertIn("amateur-words", r.stderr)
        self.assertEqual(self.snapshot(self.f.root), before)

    def test_gale_term_core_tells_the_controller_once_the_core_is_active(self):
        self.sd = FakeSystemd(self.f)
        self.ctl_conf("scu17-serial = TEST0000\n")
        r = self.run_gt(core="deadsis", systemctl=True, wait="2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("nothing listened on", r.stderr)
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n", "a core that never started is not named")
        r = self.ok(self.run_gt(systemctl=True))
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n" + CORE_UNIT_LINE)
        self.assertEqual(os.stat(self.f.p(CTL_CONF)).st_mode & 0o777, 0o600)
        self.assertLess(r.stdout.index("appliance-core: active, answering"),
                        r.stdout.index("set core-unit = appliance-core.service in"))
        self.assertEqual(self.opt(self.running_args(), "--link"), "controller")
        r = self.ok(self.run_gt(systemctl=True))
        self.assertIn("already names appliance-core.service", r.stdout)
        self.assertEqual(self.ctl_conf(), "scu17-serial = TEST0000\n" + CORE_UNIT_LINE)

    def test_both_record_the_deployed_commit(self):
        """install_core.sh with no --core-ref builds the commit the installed core was built
        from, whichever of the two installed it: never an older one."""
        repo, g, older, newer = self.two_commits()
        self.ok(self.run_gt(core="good", repo=repo, ref=newer))
        rec = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertEqual(rec[1], f"core={newer}", rec)
        self.assertIn(f"core={newer}", self.read(self.f.p("~/gale-term/DEPLOYED_COMMIT")).splitlines())
        subprocess.run(g + ["checkout", "-q", older], check=True, capture_output=True)
        r = self.ok(self.run_core(repo=repo, ref=None))
        self.assertIn(f"no --core-ref: building the commit the installed core was built from, {newer}", r.stdout)
        self.assertEqual(self.read(self.lib("appliance-core.DEPLOYED")).splitlines()[1], f"core={newer}", "not downgraded")

    def test_gale_term_backs_up_the_record_it_replaces(self):
        self.ok(self.run_gt(core="good"))
        rec = self.read(self.lib("appliance-core.DEPLOYED"))
        self.ok(self.run_gt(core="good"))
        self.assertEqual(self.read(os.path.join(self.f.backups()[-1], "appliance-core.DEPLOYED")), rec)


class Install(Base):
    def setUp(self):
        super().setUp()
        self.make_local_station()

    def test_install_other_host(self):
        """No data store: the core's data under --dir, gale-web's port on; no tty touched."""
        r = self.ok(self.run_core())
        self.assertNotIn("data store", r.stdout)
        for f in ("appliance-core", "appliance-core-launch"):
            self.assertTrue(os.access(self.lib(f), os.X_OK), f)
        deployed = self.read(self.lib("appliance-core.DEPLOYED")).splitlines()
        self.assertTrue(deployed[1].startswith("core="), deployed)
        unit = self.read(self.f.p(UNIT))
        for line in ("User=%s" % os.environ.get("USER", ""), "CPUQuota=25%", "Restart=on-failure",
                     "ExecStart=%s" % self.lib("appliance-core-launch"), "Environment=HOME=%s LANG=C.UTF-8" % HOME,
                     "# install_core.sh HOST --remove stops it and removes this file."):
            self.assertIn(line + "\n", unit)
        for key in ("After=", "Wants=", "Requires=", "BindsTo=", "PartOf=", "RequiresMountsFor="):
            self.assertNotIn("\n" + key, unit)
        self.assertFalse(os.path.exists(self.f.p(DROPIN)), "no gale-term on any tty")
        self.assertFalse(os.path.exists(self.f.p("~/gale-term")))
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--db-dir"), self.data("core"))
        self.assertEqual(self.opt(args, "--outbox"), self.data("core/outbox"))
        self.assertEqual(self.opt(args, "--captures"), self.data("captures"))
        self.assertEqual(self.opt(args, "--api-port"), str(self.api))
        self.assertEqual(self.opt(args, "--web-port"), str(self.web))
        self.assertEqual(self.opt(args, "--web-root"), "/opt/gale/web")
        self.assertEqual(self.opt(args, "--station"), STATION)
        for o in ("--store-root", "--words", "--scan-log", "--wwv-dir"):
            self.assertNotIn(o, args, "no radio-side places off the store")
        self.assertFalse(any(".incoming." in x for x in self.f.files()))

    def test_no_web(self):
        self.ok(self.run_core("--no-web"))
        _, args = self.launch()
        self.assertNotIn("--web-port", args)

    def test_reinstall_keeps_settings_and_backs_up(self):
        self.ok(self.run_core())
        with open(self.data("appliance.conf"), "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\n")
        self.ok(self.run_core())
        self.assertEqual(self.read(self.data("appliance.conf")), f"station = {STATION}\ntx-mode = 600S\n")
        bk = sorted(os.listdir(self.lib("prev")))
        self.assertEqual(len(bk), 1, bk)
        for f in ("appliance-core", "appliance-core-launch", "appliance.conf.default", "appliance-core.service",
                  "appliance-core.DEPLOYED"):
            self.assertTrue(os.path.exists(os.path.join(self.lib("prev"), bk[0], f)), f)

    def new_core_refuses_the_settings(self, run):
        """The new core no longer takes a line of the station's own appliance.conf (a key it
        dropped). Its launcher would not start it: the old core stopped, a failed start, a
        rollback. The run stops before anything is replaced, and leaves no staged copy."""
        self.ok(run(core="good"))
        with open(self.data("appliance.conf"), "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\namateur-words = /somewhere/words\n")
        before = self.snapshot(self.f.root)
        r = self.refused(run(core="strict"), "the new appliance-core refuses")
        self.assertIn("amateur-words", r.stderr)
        self.assertIn("Nothing was replaced", r.stderr)
        self.assertFalse([x for x in os.listdir(self.lib()) if x.startswith(".incoming.")])
        return before

    def test_new_core_must_take_the_stations_settings(self):
        before = self.new_core_refuses_the_settings(self.run_core)
        self.assertEqual(self.snapshot(self.f.root), before, "nothing changed, and no staged copy left behind")
        with open(self.data("appliance.conf"), "w") as fh:
            fh.write(f"station = {STATION}\ntx-mode = 600S\n")
        r = self.ok(self.run_core(core="strict"))
        self.assertIn("staged copy: appliance-core takes", r.stdout)

    def test_new_core_must_take_the_stations_settings_gale_term(self):
        """The same check, from the same function, in install_gale_term.sh --core."""
        before = self.new_core_refuses_the_settings(BothInstallers.run_gt.__get__(self))
        after = self.snapshot(self.f.root)
        self.assertEqual({k: v for k, v in after.items() if "/gale-term/.incoming." not in k}, before,
                         "nothing installed is changed (gale-term's own staged files stay, as on its other refusals)")

    def test_check_after_the_services_lines(self):
        """The core says its "services: ..." lines on stderr before the settings line, as in the
        fixtures captured from the real core's --check (9f65a97), with no service table and with
        the amateur table. The staged check and the launcher both skip them."""
        for core in ("good", "svc_none", "svc_amateur"):
            f = self.f
            r = self.ok(self.run_core(core=core, f=f))
            self.assertIn("staged copy: appliance-core --check runs", r.stdout)
            out, args = self.launch()
            self.assertIsNotNone(args, f"{core}: the launcher started the core:\n{out}")
        self.assertIn("services: amateur", fixture("check-stderr-amateur.txt"))

    def test_check_that_says_an_error_first_is_refused(self):
        """An error before the settings line is refused, by the staged check (nothing replaced)
        and by the launcher (it stays up, not started: bad settings)."""
        r = self.refused(self.run_core(core="errfirst"), "the staged appliance-core --check failed")
        self.assertIn("nothing replaced", r.stderr)
        self.assertFalse(os.path.exists(self.lib("appliance-core")), "no core was installed")
        # The launcher: the settings line is there, but not first. It is refused, and says why.
        self.ok(self.run_core(core="good"))
        shutil.copy(os.path.join(self.builds["errfirst"], "core-build", "appliance-core"), self.lib("appliance-core"))
        p = subprocess.Popen([self.lib("appliance-core-launch")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, env=self.env(), start_new_session=True)
        self.addCleanup(stop_popen, p)
        line = p.stdout.readline()
        stop_popen(p)
        self.assertIn("appliance-core not started; bad settings: config: ", line)

    def test_systemctl_and_both_ports(self):
        """With systemd: the core is started and both its ports are waited for (ss, no /dev/tcp)."""
        self.sd = FakeSystemd(self.f)
        r = self.ok(self.run_core(systemctl=True))
        self.assertIn(f"appliance-core: active, answering on 127.0.0.1:{self.api}", r.stdout)
        args = self.running_args()
        self.assertEqual(self.opt(args, "--web-port"), str(self.web))
        with open(SCRIPT) as fh:
            self.assertNotIn("/dev/tcp/", fh.read())

    def test_remove(self):
        self.ok(self.run_core())
        unit = self.read(self.f.p(UNIT))
        r = self.ok(subprocess.run(["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl",
                                    "--remove"], capture_output=True, text=True, timeout=60))
        self.assertIn("removed", r.stdout)
        self.assertFalse(os.path.exists(self.f.p(UNIT)))
        self.assertFalse(os.path.lexists(self.f.p(WANTS)))
        self.assertTrue(os.path.exists(self.lib("appliance-core")), "the program stays")
        bk = sorted(os.listdir(self.lib("prev")))[-1]
        self.assertEqual(self.read(os.path.join(self.lib("prev"), bk, "appliance-core.service")), unit)
        r = self.ok(subprocess.run(["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl",
                                    "--remove"], capture_output=True, text=True, timeout=60))
        self.assertIn("no appliance-core unit", r.stdout)

    def test_build_dir_guard(self):
        """The build directory's core-src/ is emptied each build: never /, $HOME, the repo, or
        anywhere outside the installer's build roots."""
        for bad in ("/", HOME, REPO, os.path.dirname(REPO), "/var/tmp/x"):
            r = self.run_core("--build-dir", bad)
            self.refused(r, "not a build directory this installer empties")
            self.untouched()

    def test_ssh_has_timeouts(self):
        with open(SCRIPT) as fh:
            text = fh.read()
        for o in ("ConnectTimeout=10", "ServerAliveInterval=10", "ServerAliveCountMax=3", "BatchMode=yes"):
            self.assertIn(o, text)

    def test_build_starts_from_a_fresh_source_tree(self):
        self.ok(self.run_core())
        stray = os.path.join(self.builds["good"], "core-src", "src", "appliance-core", "stray.cpp")
        with open(stray, "w") as fh:
            fh.write("left from another build\n")
        self.ok(self.run_core())
        self.assertFalse(os.path.exists(stray))


class Store(Base):
    """A station with a data store (greybeard-ale#8), and no old core: the core's data on the
    store, the only copy, with no uror anywhere."""

    def test_store_host(self):
        self.make_store()
        r = self.ok(self.run_core())
        self.assertIn("testhost has a data store: the core's data on /srv/greybeard-store/greybeard-ale/testhost",
                      r.stdout)
        self.assertEqual(sorted(x for x in self.f.files() if x.startswith(STORE_REL)),
                         [STORE_REL + f"/core/{STATION}.db", STORE_REL + f"/core/{STATION}.id"],
                         "the install writes nothing there (the identity was there before)")
        self.assertIn(f"RequiresMountsFor={self.f.p(MOUNT_REL)}\n", self.read(self.f.p(UNIT)))
        out, args = self.launch()
        self.assertNotIn("STORE NOT MOUNTED", out)
        for o, rel in (("--db-dir", "core"), ("--outbox", "core/outbox"), ("--captures", "captures")):
            self.assertEqual(self.opt(args, o), self.store(rel))
        self.assertTrue(os.path.isdir(self.store("captures")), "the launcher makes it")
        self.assertFalse(os.path.exists(self.data("captures")))
        for d, _, fs in os.walk(self.store()):  # the store is mounted noexec
            for x in fs:
                self.assertFalse(os.access(os.path.join(d, x), os.X_OK), x)

    def test_radio_side_reads_the_store(self):
        """80f5721's radio side (gale-web): the scanner's words, ale-scan.log and wwv/ where the
        scanner writes them on the store, and --store-root; none off the store."""
        self.make_store()
        r = self.ok(self.run_core())
        self.assertIn("radio side reads the scanner's words", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--store-root"), self.f.p(MOUNT_REL))
        self.assertEqual(self.opt(args, "--words"), self.store("words/words"))
        self.assertEqual(self.opt(args, "--scan-log"), self.store("scan-log/ale-scan.log"))
        self.assertEqual(self.opt(args, "--wwv-dir"), self.store("wwv"))

    def test_lqa_and_health_on_the_store(self):
        """LQA's database and the health file where ale-lqa and ale-health write them on the
        store; the engine status is not routed there."""
        self.make_store()
        r = self.ok(self.run_core(core="lqa"))
        self.assertIn("LQA's database on the store", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--lqa-db"), self.store("lqa/lqa.sqlite"))
        self.assertEqual(self.opt(args, "--health-file"), self.store("health/health.json"))
        self.assertNotIn("--engine-status", args)

    def test_modem_rx_on_the_store_with_the_local_fallback(self):
        """The receive event log: the store's greybeard-ale/<host>/modem-rx, and the writer's
        fallback under --dir (local/modem-rx), so rx_log finds the log; not off the store, and
        not for a core without the flags."""
        self.make_store()
        r = self.ok(self.run_core(core="modem"))
        self.assertIn("receive event log", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--modem-rx"), self.store("modem-rx"))
        self.assertEqual(self.opt(args, "--modem-rx-fallback"), self.data("modem-rx"))
        self.ok(self.run_core())
        _, args = self.launch()
        self.assertNotIn("--modem-rx", args)
        self.assertNotIn("--modem-rx-fallback", args)

    def test_amateur_words_on_the_store(self):
        """The scanner's amateur words (world both) where it writes them on the store, on the
        command line, never in appliance.conf; only for a core with --amateur-words."""
        self.make_store()
        r = self.ok(self.run_core(core="amateur"))
        self.assertIn("service amateur's words on the store (amateur/words/words)", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--amateur-words"), self.store("amateur/words/words"))
        conf = self.data("appliance.conf")
        self.assertNotIn("amateur-words", self.read(conf) if os.path.exists(conf) else "")

    def tables(self, word_log=None, service=None):
        """A directory of service tables for the installer to read in place of plans/services:
        the public table as it ships, with its word_log, or its service's name, changed."""
        d = tempfile.mkdtemp(prefix="install_core.tables.", dir=TMP)
        with open(os.path.join(REPO, "plans", "services", "amateur.json")) as fh:
            table = json.load(fh)
        if word_log:
            table["data"]["word_log"] = word_log
        if service:
            table["service"] = service
        with open(os.path.join(d, table["service"] + ".json"), "w") as fh:
            json.dump(table, fh)
        return d

    def test_a_services_words_are_where_its_table_says(self):
        """Which services there are, and where each keeps its words on the store, is read from
        the service tables (data.word_log, through tools/services.py), never from the
        installer: another place in the table is another place on the core's command line."""
        self.make_store()
        tables = self.tables(word_log="<terminal>/elsewhere/log")
        r = self.ok(self.run_core(core="amateur", extra_env={"GALE_SERVICE_TABLES": tables}))
        self.assertIn("service amateur's words on the store (elsewhere/log/words)", r.stdout)
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--amateur-words"), self.store("elsewhere/log/words"))

    def test_a_words_flag_of_the_core_is_given_only_for_a_service_with_a_table(self):
        """Valid means "has a table" (docs/services.md): the core's --amateur-words is not
        given when the tables hold no service of that name."""
        self.make_store()
        tables = self.tables(service="test-svc")
        r = self.ok(self.run_core(core="amateur", extra_env={"GALE_SERVICE_TABLES": tables}))
        self.assertNotIn("words on the store (", r.stdout)
        _, args = self.launch()
        self.assertNotIn("--amateur-words", args)

    def test_a_table_that_does_not_load_names_no_place_for_the_words(self):
        """A table the loader refuses is named, with the loader's reason, and gives nothing."""
        self.make_store()
        tables = self.tables()
        with open(os.path.join(tables, "amateur.json"), "a") as fh:
            fh.write("not json")
        r = self.ok(self.run_core(core="amateur", extra_env={"GALE_SERVICE_TABLES": tables}))
        self.assertIn("note: service table amateur.json refused", r.stdout + r.stderr)
        _, args = self.launch()
        self.assertNotIn("--amateur-words", args)

    def test_amateur_words_need_the_flag(self):
        self.make_store()
        r = self.ok(self.run_core())
        self.assertNotIn("words on the store (", r.stdout)
        _, args = self.launch()
        self.assertNotIn("--amateur-words", args)

    def test_amateur_words_only_on_a_store_host(self):
        self.make_local_station()
        self.ok(self.run_core(core="amateur"))
        _, args = self.launch()
        self.assertNotIn("--amateur-words", args)

    def test_old_core_must_take_the_settings(self):
        """Gangleri, 2026-11-26: appliance.conf carried a key only the new core knew; the new
        core failed to start, and the rollback's old core refused the whole file: MIXED
        STATE, no core. Now the run stops before anything is replaced, and goes on once the
        line is gone."""
        self.make_store()
        self.ok(self.run_core(core="strict"))
        with open(self.data("appliance.conf"), "a") as fh:
            fh.write("amateur-words = /somewhere/words\n")
        before = self.snapshot(self.f.root)
        r = self.refused(self.run_core(core="amateur"), "the installed appliance-core refuses")
        self.assertIn("amateur-words", r.stderr)
        self.assertIn("Nothing was replaced", r.stderr)
        self.assertEqual(self.snapshot(self.f.root), before, "nothing changed, and no staged copy left behind")
        self.assertFalse([x for x in os.listdir(self.lib()) if x.startswith(".incoming.")])
        with open(self.data("appliance.conf")) as fh:
            kept = [x for x in fh if not x.startswith("amateur-words")]
        with open(self.data("appliance.conf"), "w") as fh:
            fh.writelines(kept)
        self.ok(self.run_core(core="amateur"))

    def test_lqa_and_health_need_the_flags(self):
        """A core without --lqa-db and --health-file is not given them."""
        self.make_store()
        self.ok(self.run_core())
        _, args = self.launch()
        self.assertIn("--store-root", args)
        self.assertNotIn("--lqa-db", args)
        self.assertNotIn("--health-file", args)

    def test_lqa_and_health_only_on_a_store_host(self):
        self.make_local_station()
        self.ok(self.run_core(core="lqa"))
        _, args = self.launch()
        self.assertNotIn("--lqa-db", args)
        self.assertNotIn("--health-file", args)

    def test_radio_side_needs_the_flags(self):
        self.make_store()
        r = self.ok(self.run_core("--no-web", core="noweb"))
        self.assertIn("has no radio side", r.stdout)
        _, args = self.launch()
        self.assertNotIn("--store-root", args)

    def test_station_runs_clean_without_uror(self):
        self.make_store()
        r = self.ok(self.run_core())
        texts = [r.stdout, r.stderr, self.read(self.f.p(UNIT)), self.read(self.lib("appliance-core-launch")),
                 self.read(self.lib("appliance.conf.default"))]
        for t in texts:
            for word in ("uror", "smb", "cifs"):
                self.assertNotIn(word, t)
        # The only ordering is on the store's own mount unit.
        afters = [l for l in texts[2].splitlines() if l.startswith(("After=", "Wants=", "Requires="))]
        self.assertEqual(afters, ["After=" + mount_unit(self.f.p(MOUNT_REL))])
        _, args = self.launch()
        self.assertTrue(all(self.opt(args, o).startswith(self.store()) for o in ("--db-dir", "--outbox", "--captures")))

    def test_not_mounted_at_install_refused(self):
        """The mountpoint is asked (mountpoint -q), not whether a directory is there."""
        self.make_store(mounted=False)
        self.refused(self.run_core(), "it is not mounted (mountpoint -q)")
        self.untouched()
        self.refused(self.run_core("--no-store"), "--force-no-store")
        self.make_local_station()
        self.ok(self.run_core("--no-store", "--force-no-store"))

    def test_not_mounted_at_start_refuses_no_split_brain(self):
        """A later start with the store not mounted: the core does not start, one clear line, and
        no second copy of the data appears under --dir."""
        self.make_store()
        self.ok(self.run_core())
        os.remove(self.f.p(MOUNT_REL + "/.fake-mounted"))
        out, args = self.launch(expect_rc=1)
        self.assertIsNone(args, "the core was not started")
        self.assertEqual(out.count("STORE NOT MOUNTED"), 1, out)
        self.assertIn("the core does not start", out)
        self.assertIn('"core": "store not mounted"', self.read(self.data("core.json")))
        self.assertFalse(os.path.exists(self.data("core")))
        self.assertFalse(os.path.exists(self.data("captures")))

    def test_unit_binds_to_the_store_mount(self):
        """BindsTo= and After= the store's mount unit (stopped with the store), with
        RequiresMountsFor=. Not run on a real systemd here."""
        self.make_store()
        self.ok(self.run_core())
        unit = self.read(self.f.p(UNIT))
        mu = mount_unit(self.f.p(MOUNT_REL))
        r = subprocess.run(["systemd-escape", "--path", "--suffix=mount", self.f.p(MOUNT_REL)], capture_output=True,
                           text=True)
        if r.returncode == 0:
            self.assertEqual(r.stdout.strip(), mu)
        for line in (f"RequiresMountsFor={self.f.p(MOUNT_REL)}", f"BindsTo={mu}", f"After={mu}",
                     f"WantedBy=multi-user.target {mu}"):
            self.assertIn("\n" + line + "\n", unit)
        # Enabled for the mount too: a store mounted after boot starts the core then.
        link = self.f.p(f"etc/systemd/system/{mu}.wants/appliance-core.service")
        self.assertEqual(os.readlink(link), "../appliance-core.service")
        self.assertTrue(os.path.islink(self.f.p(WANTS)))

    @unittest.skipIf(os.geteuid() == 0, "root writes through a read-only mode")
    def test_store_not_writable_at_install_refused(self):
        """Mounted but read-only (emergency_ro): the write probe refuses before anything changes."""
        self.make_store()
        os.chmod(self.store(), 0o555)
        try:
            self.refused(self.run_core(), "STORE NOT WRITABLE")
        finally:
            os.chmod(self.store(), 0o755)
        self.untouched()

    @unittest.skipIf(os.geteuid() == 0, "root writes through a read-only mode")
    def test_store_not_writable_at_start_refuses(self):
        self.make_store()
        self.ok(self.run_core())
        os.makedirs(self.store(".probe"), exist_ok=True)
        os.chmod(self.store(".probe"), 0o555)
        try:
            out, args = self.launch(expect_rc=1)
        finally:
            os.chmod(self.store(".probe"), 0o755)
        self.assertIsNone(args, "the core was not started")
        self.assertEqual(out.count("STORE NOT WRITABLE"), 1, out)
        self.assertIn('"core": "store not writable"', self.read(self.data("core.json")))
        self.assertFalse(os.path.exists(self.data("core")), "no second copy under --dir")

    def watched_launch(self):
        """Start the installed launcher (the stand-in listens) with a 1 s store watch."""
        env = self.env()
        env["GALE_STORE_WATCH_S"] = "1"
        p = subprocess.Popen([self.lib("appliance-core-launch")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, env=env, start_new_session=True)
        self.addCleanup(stop_popen, p)  # the launcher and the core it runs, if the test ends first
        for _ in range(100):
            if subprocess.run(["ss", "-Hltn", f"sport = :{self.api}"], capture_output=True, text=True).stdout.strip():
                return p
            time.sleep(0.1)
        self.fail("the core did not start")

    def stopped_by_watch(self, p, why):
        try:
            out, _ = p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            self.fail("the watch did not stop the core")
        self.assertEqual(p.returncode, 1, out)
        self.assertIn(f"{why}", out)
        self.assertIn("(check 2 of 3)", out)
        self.assertIn("stopping the core", out)
        self.assertFalse(subprocess.run(["ss", "-Hltn", f"sport = :{self.api}"], capture_output=True,
                                        text=True).stdout.strip(), "the core is down")
        self.assertFalse(os.path.exists(self.data("core")), "no second copy under --dir")

    def test_watch_store_vanishes_while_running(self):
        """The store goes away under a running core (unmounted): the watch stops the core."""
        self.make_store()
        self.ok(self.run_core())
        p = self.watched_launch()
        os.remove(self.f.p(MOUNT_REL + "/.fake-mounted"))
        self.stopped_by_watch(p, "STORE NOT MOUNTED")
        self.assertIn('"core": "store not mounted"', self.read(self.data("core.json")))

    @unittest.skipIf(os.geteuid() == 0, "root writes through a read-only mode")
    def test_watch_store_turns_read_only_while_mounted(self):
        """Still mounted, but writes refused (the 22:42Z case): the watch stops the core."""
        self.make_store()
        self.ok(self.run_core())
        p = self.watched_launch()
        os.makedirs(self.store(".probe"), exist_ok=True)
        os.chmod(self.store(".probe"), 0o555)
        try:
            self.stopped_by_watch(p, "STORE NOT WRITABLE")
        finally:
            os.chmod(self.store(".probe"), 0o755)

    def test_store_not_answering_at_start_refuses(self):
        """A store whose mountpoint check hangs (a dead drive) counts as gone, within 5 s."""
        self.make_store()
        self.ok(self.run_core())
        t = time.monotonic()
        out, args = self.launch(expect_rc=1, extra_path=(self.hungmountpoint,))
        self.assertLess(time.monotonic() - t, 12, "the probe deaf to TERM is not waited on")
        self.assertIsNone(args, "the core was not started")
        self.assertEqual(out.count("STORE NOT ANSWERING"), 1, out)
        self.assertIn('"core": "store not answering"', self.read(self.data("core.json")))

    def test_store_full_at_start_refuses(self):
        """Nothing free (statfs) is STORE FULL at start, whatever a shell would say for ENOSPC
        (dash's printf says "I/O error")."""
        self.make_store()
        self.ok(self.run_core())
        self.statfs(STATFS_EMPTY)
        out, args = self.launch(expect_rc=1)
        self.assertIsNone(args, "the core was not started")
        self.assertEqual(out.count("STORE FULL"), 1, out)
        self.assertIn('"core": "store full"', self.read(self.data("core.json")))

    def test_store_under_the_floor_at_start_refuses(self):
        """A store that would still take a small write, but has less than max(1 GiB, 1%) free,
        is FULL: the core does not start."""
        self.make_store()
        self.ok(self.run_core())
        self.statfs(STATFS_LOW)
        out, args = self.launch(expect_rc=1)
        self.assertIsNone(args, "the core was not started")
        self.assertIn("STORE FULL: ", out)
        self.assertIn("has 3 MiB free, under the floor of 3906 MiB", out)
        self.assertFalse([n for n in os.listdir(self.store("core")) if n.startswith(".write-probe")]
                         if os.path.isdir(self.store("core")) else [], "no probe left")

    def test_watch_store_under_the_floor_stops_and_stays_down(self):
        """The store drops under the floor while the core runs: stopped after 3 checks, and a
        new start refuses while it stays under (no cycling)."""
        self.make_store()
        self.ok(self.run_core())
        p = self.watched_launch()
        self.statfs(STATFS_LOW)
        self.stopped_by_watch(p, "STORE FULL")
        self.assertIn('"core": "store full"', self.read(self.data("core.json")))
        out, args = self.launch(expect_rc=1)
        self.assertIsNone(args, "a new start does not start the core")
        self.assertIn("under the floor", out)
        self.statfs(None)
        out, args = self.launch()
        self.assertIsNotNone(args, "space back: the core starts")

    def test_store_write_that_stalls_at_start_refuses(self):
        """A probe write whose sync never returns is STORE NOT ANSWERING within 5 s."""
        self.make_store()
        self.ok(self.run_core())
        t = time.monotonic()
        out, args = self.launch(expect_rc=1, extra_path=(self.hungsync,))
        self.assertLess(time.monotonic() - t, 20)
        self.assertIsNone(args)
        self.assertIn("STORE NOT ANSWERING: a write to", out)

    def test_install_refuses_store_under_the_floor(self):
        self.make_store()
        self.statfs(STATFS_LOW)
        r = self.refused(self.run_core(), "STORE FULL: ")
        self.assertIn("has 3 MiB free, under the floor of 3906 MiB, on testhost; nothing was changed", r.stderr)
        self.untouched()

    def test_install_probe_times_out(self):
        """The installer's own store probe has the launcher's 5 s timeouts: a write that stalls,
        and a statfs that never answers."""
        self.make_store()
        t = time.monotonic()
        r = self.refused(self.run_core(extra_path=(self.hungsync,)), "STORE NOT ANSWERING: a write to ")
        self.assertIn("did not finish within 5 s, on testhost; nothing was changed", r.stderr)
        self.statfs("hang")
        self.refused(self.run_core(), "STORE NOT ANSWERING: ")
        self.statfs(None)
        open(self.f.p(MOUNT_REL + "/.fake-hang"), "w").close()  # mountpoint deaf to TERM
        self.refused(self.run_core(), "STORE NOT ANSWERING: ")
        self.assertLess(time.monotonic() - t, 120)
        self.untouched()

    def test_stopped_writer(self):
        """ExecStopPost: the launcher --stopped turns a "running" core.json into "stopped", with
        the store gone; a state the launcher wrote on its way out is kept."""
        self.make_store()
        self.ok(self.run_core())
        unit = self.read(self.f.p(UNIT))
        self.assertIn("\nExecStopPost=-" + self.lib("appliance-core-launch") + " --stopped\n", unit)
        os.remove(self.f.p(MOUNT_REL + "/.fake-mounted"))  # no dependency on the store
        env = self.env()
        env.update(SERVICE_RESULT="exit-code", EXIT_STATUS="143")
        with open(self.data("core.json"), "w") as fh:
            fh.write('{"t": 1, "core": "running", "why": "ready"}\n')
        r = subprocess.run([self.lib("appliance-core-launch"), "--stopped"], capture_output=True, text=True,
                           env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        js = self.read(self.data("core.json"))
        self.assertIn('"core": "stopped"', js)
        self.assertIn("the core stopped (exit-code, exit status 143)", js)
        kept = '{"t": 1, "core": "store full", "why": "STORE FULL: x"}\n'
        with open(self.data("core.json"), "w") as fh:
            fh.write(kept)
        subprocess.run([self.lib("appliance-core-launch"), "--stopped"], env=env, timeout=30, check=True)
        self.assertEqual(self.read(self.data("core.json")), kept)
        self.assertFalse(os.path.exists(self.store("core")) and
                         [n for n in os.listdir(self.store("core")) if n.startswith(".write-probe")])

    def test_data_nobody_names_refused(self):
        self.make_store()
        os.makedirs(self.data("core"))
        with open(self.data(f"core/{STATION}.db"), "wb") as fh:
            fh.write(b"x")
        self.refused(self.run_core(), "no installed or running core names it")
        self.untouched()

    def test_no_previous_core_rollback_message(self):
        self.make_store()
        self.sd = FakeSystemd(self.f)
        r = self.refused(self.run_core(systemctl=True, core="dead", wait="2"), "nothing listened on")
        self.assertIn("there was no core before this run, and none is installed now", r.stderr)
        self.assertNotIn("the core that was there before serves", r.stderr)
        self.assertFalse(os.path.exists(self.f.p(UNIT)))

    def test_launcher_lock(self):
        """A second launcher against the same db refuses: a lock beside the db, not in it."""
        self.make_store()
        self.ok(self.run_core())
        os.makedirs(self.store("core"), exist_ok=True)
        holder = subprocess.Popen(["flock", self.store("core.lock"), "sleep", "60"])
        try:
            time.sleep(0.5)
            out, args = self.launch(expect_rc=1)
        finally:
            holder.kill()
            holder.wait()
        self.assertIsNone(args)
        self.assertIn("another launcher runs the core on", out)
        self.assertFalse(os.path.exists(self.store("core/core.lock")))
        if os.path.exists(self.data("core.json")):
            self.assertNotIn('"locked"', self.read(self.data("core.json")), "core.json is the first launcher's")

    def test_core_child_does_not_hold_the_lock(self):
        """On the store the launcher holds the lock; the core it runs gets it closed."""
        self.make_store()
        self.ok(self.run_core())
        p = self.watched_launch()
        try:
            lock = os.path.realpath(self.store("core.lock"))
            holders = {}
            for pid in filter(str.isdigit, os.listdir("/proc")):
                try:
                    fds = [os.path.realpath(os.path.join(f"/proc/{pid}/fd", x)) for x in os.listdir(f"/proc/{pid}/fd")]
                    cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
                except OSError:
                    continue
                if lock in fds:
                    holders[pid] = cmd
            self.assertEqual([str(p.pid)], list(holders), holders)
        finally:
            os.killpg(p.pid, 15)
            p.communicate(timeout=30)

    def test_empty_store_needs_new_station(self):
        """No identity on the store and no old data to move: the run refuses, naming --new-station."""
        self.make_store(identity=False)
        self.refused(self.run_core(), "--new-station")
        self.untouched()

    def test_new_station_permit_only_from_its_running_switch(self):
        """A permit is taken only from the switch that runs now (its run id, its lock held), and
        is removed at every start, used or not."""
        self.make_store(identity=False)
        self.ok(self.run_core("--new-station"))  # --no-systemctl: the switch ends, its permit with it
        self.assertFalse(os.path.exists(self.data("new-station")))
        self.assertFalse(os.path.exists(self.lib("switch.run")))
        for permit, run, hold in (("run=old\n", None, False), ("run=R1\n", "R1\n", False), ("run=R1\n", "R2\n", True)):
            with open(self.data("new-station"), "w") as fh:
                fh.write(permit)
            if run:
                with open(self.lib("switch.run"), "w") as fh:
                    fh.write(run)
            holder = subprocess.Popen(["flock", self.lib("switch.lock"), "sleep", "30"]) if hold else None
            try:
                time.sleep(0.3)
                out, args = self.launch(expect_rc=78)
            finally:
                if holder:
                    holder.kill()
                    holder.wait()
            self.assertIsNone(args, permit)
            self.assertIn("NO STATION IDENTITY ON THE STORE: refusing, so a new one is not minted", out)
            self.assertFalse(os.path.exists(self.data("new-station")), "removed at the start, unused")
        # The right run id while its lock is held: one start, then the permit is gone.
        with open(self.data("new-station"), "w") as fh:
            fh.write("run=R2\n")
        holder = subprocess.Popen(["flock", self.lib("switch.lock"), "sleep", "30"])
        try:
            time.sleep(0.3)
            out, args = self.launch()
        finally:
            holder.kill()
            holder.wait()
        self.assertIsNotNone(args)
        self.assertIn("NEW STATION", out)
        self.assertFalse(os.path.exists(self.data("new-station")))

    def test_new_station_with_systemd_checks_the_identity(self):
        self.make_store(identity=False)
        self.sd = FakeSystemd(self.f)
        r = self.ok(self.run_core("--new-station", systemctl=True, extra_env={"STANDIN_MINT": "1"}))
        self.assertIn("the new station's identity is on the store", r.stdout)
        self.assertEqual(sorted(os.listdir(self.store("core"))), [f"{STATION}.db", f"{STATION}.id"])
        self.assertFalse(os.path.exists(self.data("new-station")))

    def test_new_station_that_makes_no_identity_rolls_back(self):
        self.make_store(identity=False)
        self.sd = FakeSystemd(self.f)
        r = self.refused(self.run_core("--new-station", systemctl=True), "no single station identity")
        self.assertFalse(os.path.exists(self.data("new-station")), "the permission is taken back")
        self.assertFalse(os.path.exists(self.f.p(UNIT)))

    def test_launcher_refuses_store_without_identity(self):
        """The store's core directory gone (or emptied): no start, no identity minted, and the
        store probe does not make STORE/core."""
        self.make_store()
        self.ok(self.run_core())
        shutil.rmtree(self.store("core"))
        out, args = self.launch(expect_rc=78)
        self.assertIsNone(args)
        self.assertEqual(out.count("NO STATION IDENTITY ON THE STORE"), 1, out)
        self.assertIn('"core": "no station identity on the store"', self.read(self.data("core.json")))
        self.assertFalse(os.path.exists(self.store("core")), "the probe writes in STORE/.probe only")

    def test_launcher_refuses_two_identities(self):
        self.make_store()
        self.ok(self.run_core())
        with open(self.store("core/OTHER.id"), "w") as fh:
            fh.write("x\n")
        out, args = self.launch(expect_rc=78)
        self.assertIsNone(args)
        self.assertIn("MORE THAN ONE STATION IDENTITY ON THE STORE", out)

    def test_launcher_identity_must_be_the_call(self):
        """The store holds X.id while the settings give another call: no start. X.id without
        X.db: no start. Neither names the call."""
        self.make_store()
        self.ok(self.run_core())
        os.rename(self.store(f"core/{STATION}.id"), self.store("core/OTHER.id"))
        out, args = self.launch(expect_rc=78)
        self.assertIsNone(args)
        self.assertIn("STATION IDENTITY MISMATCH ON THE STORE: refusing", out)
        os.rename(self.store("core/OTHER.id"), self.store(f"core/{STATION}.id"))
        with open(self.data("appliance.conf"), "a") as fh:
            fh.write("station = OTHER\n")
        out, args = self.launch(expect_rc=78)
        self.assertIsNone(args)
        self.assertIn("STATION IDENTITY MISMATCH ON THE STORE", out)
        with open(self.data("appliance.conf"), "a") as fh:
            fh.write(f"station = \"{STATION}\"  # the last one wins\n")
        out, args = self.launch()
        self.assertEqual(self.opt(args, "--station"), STATION, "the call always on the command line")
        os.remove(self.store(f"core/{STATION}.db"))
        out, args = self.launch(expect_rc=78)
        self.assertIsNone(args)
        self.assertIn("NO STATION DATABASE ON THE STORE: refusing", out)
        self.assertNotIn(STATION, out.split("appliance-core starting")[0].replace(self.f.root, ""))

    def test_blank_station_line_is_not_set(self):
        """`station = K9TEST`, then a bare `station =` and a `station = ""`: the call is K9TEST,
        as config.cpp skips a blank value; own_address.txt (another call here) does not win."""
        self.make_store()
        self.ok(self.run_core())
        with open(self.data("appliance.conf"), "a") as fh:
            fh.write(f"station = {STATION}\nstation =\nstation = \"\"\n")
        with open(self.data("own_address.txt"), "w") as fh:
            fh.write("OTHER\n")
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--station"), STATION)

    def test_station_call_file_is_the_last_fallback(self):
        """No call in the settings and no own_address.txt: STORE/core/station-call (the core's
        first-start call); with none of the three, no start and no --station guessed."""
        self.make_store()
        self.ok(self.run_core())
        os.remove(self.data("own_address.txt"))
        with open(self.store("core/station-call"), "w") as fh:
            fh.write(f"{STATION} \r\n")
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--station"), STATION)
        os.remove(self.store("core/station-call"))
        env = self.env()
        env["STANDIN_ONESHOT"] = "1"
        os.remove(self.data("core-args"))
        p = subprocess.Popen([self.lib("appliance-core-launch")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, env=env, start_new_session=True)
        try:
            for _ in range(100):
                if os.path.exists(self.data("core.json")) and '"no station"' in self.read(self.data("core.json")):
                    break
                time.sleep(0.1)
            self.assertIn('"core": "no station"', self.read(self.data("core.json")))
            self.assertFalse(os.path.exists(self.data("core-args")), "the core was not started")
        finally:
            os.killpg(p.pid, 9)
            p.communicate(timeout=10)

    def test_probe_that_cannot_run_is_not_answering(self):
        """bgrun that cannot even run (no probe file in DIR): STORE NOT ANSWERING, never a
        verdict on the identity."""
        self.make_store()
        self.ok(self.run_core())
        os.chmod(self.data(), 0o555)
        try:
            out, args = self.launch(expect_rc=1)
        finally:
            os.chmod(self.data(), 0o755)
        self.assertIsNone(args)
        self.assertIn("STORE NOT ANSWERING", out)
        self.assertNotIn("IDENTITY", out)

    def test_identity_refusals_are_not_retried(self):
        self.make_store()
        self.ok(self.run_core())
        self.assertIn("\nRestartPreventExitStatus=78\n", self.read(self.f.p(UNIT)))
        os.remove(self.store(f"core/{STATION}.db"))
        self.launch(expect_rc=78)
        os.remove(self.f.p(MOUNT_REL + "/.fake-mounted"))
        self.launch(expect_rc=1)  # a store not ready is tried again

    def test_install_identity_must_be_the_call(self):
        self.make_store()
        os.rename(self.store(f"core/{STATION}.id"), self.store("core/OTHER.id"))
        self.refused(self.run_core(), "is not the one the station's data at")
        os.rename(self.store("core/OTHER.id"), self.store(f"core/{STATION}.id"))
        os.remove(self.store(f"core/{STATION}.db"))
        self.refused(self.run_core(), "holds the station's identity but not its .db")
        self.untouched()

    def test_no_store_on_a_store_host_needs_force(self):
        """--no-store where /srv/greybeard-store exists: refused unless --force-no-store; and
        even then nothing is minted under --dir without --new-station."""
        self.make_store()
        self.refused(self.run_core("--no-store"), "--no-store there needs --force-no-store")
        self.refused(self.run_core("--no-store", "--force-no-store"), "--new-station")
        self.untouched()
        self.ok(self.run_core("--no-store", "--force-no-store", "--new-station"))
        self.assertNotIn("RequiresMountsFor", self.read(self.f.p(UNIT)))

    def test_store_dir_not_mounted_never_falls_back(self):
        self.make_store(mounted=False)
        self.refused(self.run_core(), "it is not mounted (mountpoint -q)")
        self.refused(self.run_core("--no-store"), "--force-no-store")
        self.untouched()

    def test_no_stuck_probe_pile_up(self):
        """A probe stuck from one start: the next start refuses at once and starts none."""
        self.make_store()
        self.ok(self.run_core())
        open(self.f.p(MOUNT_REL + "/.fake-hang"), "w").close()
        out, _ = self.launch(expect_rc=1)
        self.assertIn("STORE NOT ANSWERING", out)
        stuck = self.read(self.data(".store-probe-stuck")).split()
        pid = int(stuck[0])
        os.kill(pid, 0)
        before = sorted(p for p in os.listdir("/proc") if p.isdigit())
        t = time.monotonic()
        out, _ = self.launch(expect_rc=1)
        self.assertLess(time.monotonic() - t, 3, "refused at once")
        self.assertIn(f"a probe from an earlier check (pid {pid}) is still stuck; no new one is started", out)
        new = [p for p in os.listdir("/proc") if p.isdigit() and p not in before]
        hung = []
        for p_ in new:
            try:
                if b"sleep\x0030" in open(f"/proc/{p_}/cmdline", "rb").read():
                    hung.append(p_)
            except OSError:
                pass
        self.assertEqual(hung, [], "no second stuck probe")
        os.kill(pid, 9)
        os.remove(self.f.p(MOUNT_REL + "/.fake-hang"))
        time.sleep(0.3)
        _, args = self.launch()
        self.assertIsNotNone(args, "the stuck probe gone: a normal start")

    def test_store_touch_before_the_start_is_bounded(self):
        """Making CAPS on the store, deaf to TERM: refused within the bound, never waited on."""
        self.make_store()
        self.ok(self.run_core())
        t = time.monotonic()
        out, args = self.launch(expect_rc=1, extra_path=(self.hungmkdir,))
        self.assertLess(time.monotonic() - t, 12)
        self.assertIsNone(args)
        self.assertIn("STORE NOT ANSWERING: making", out)

    def test_unit_restart_settings(self):
        self.make_store()
        self.ok(self.run_core())
        unit = self.read(self.f.p(UNIT))
        for line in ("StartLimitIntervalSec=0", "RestartSec=10", "TimeoutStopSec=30", "Restart=on-failure"):
            self.assertIn("\n" + line + "\n", unit)
        self.assertLess(unit.index("StartLimitIntervalSec=0"), unit.index("[Service]"), "in [Unit]")

    def test_remove_takes_only_its_own_links(self):
        self.make_store()
        self.ok(self.run_core())
        mu = mount_unit(self.f.p(MOUNT_REL))
        other = self.f.p("etc/systemd/system/other.target.wants")
        os.makedirs(other)
        os.symlink("../appliance-core.service", os.path.join(other, "appliance-core.service"))
        r = self.ok(subprocess.run(["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--no-systemctl",
                                    "--remove"], capture_output=True, text=True, timeout=60, env=self.env()))
        self.assertIn("removed", r.stdout)
        self.assertFalse(os.path.lexists(self.f.p(WANTS)))
        self.assertFalse(os.path.lexists(self.f.p(f"etc/systemd/system/{mu}.wants/appliance-core.service")))
        self.assertTrue(os.path.islink(os.path.join(other, "appliance-core.service")), "not its link: left")

    def test_statfs_not_three_numbers_fails_closed(self):
        self.make_store()
        self.ok(self.run_core())
        for line in ("1000 2000", "a b c", ""):
            self.statfs(line)
            out, args = self.launch(expect_rc=1)
            self.assertIsNone(args, line)
            self.assertIn("STORE NOT ANSWERING:", out)
            self.assertIn("(statfs)", out)

    def test_watch_store_hangs_reaches_the_stop(self):
        """A probe deaf to TERM (as one stuck in D state is to every signal) never holds the watch
        up: each check gives up after 5 s, and the third stops the core."""
        self.make_store()
        self.ok(self.run_core())
        p = self.watched_launch()
        t = time.monotonic()
        open(self.f.p(MOUNT_REL + "/.fake-hang"), "w").close()
        self.stopped_by_watch(p, "STORE NOT ANSWERING")
        self.assertLess(time.monotonic() - t, 45)

    def test_watch_one_failed_check_is_not_enough(self):
        """A check that fails once or twice, then passes, leaves the core running."""
        self.make_store()
        self.ok(self.run_core())
        p = self.watched_launch()
        try:
            os.remove(self.f.p(MOUNT_REL + "/.fake-mounted"))
            time.sleep(1.5)
            open(self.f.p(MOUNT_REL + "/.fake-mounted"), "w").close()
            time.sleep(4)
            self.assertIsNone(p.poll(), "the core still runs")
            self.assertTrue(subprocess.run(["ss", "-Hltn", f"sport = :{self.api}"], capture_output=True,
                                           text=True).stdout.strip())
        finally:
            os.killpg(p.pid, 15)
            out = p.communicate(timeout=20)[0]
        self.assertIn("(check 1 of 3)", out)
        self.assertNotIn("stopping the core", out)

    def test_store_option(self):
        self.make_store()
        os.makedirs(self.f.p(MOUNT_REL + "/greybeard-ale/other/core"))
        for ext in (".id", ".db"):
            with open(self.f.p(MOUNT_REL + f"/greybeard-ale/other/core/{STATION}{ext}"), "w") as fh:
                fh.write("identity\n")
        self.ok(self.run_core("--store", "/srv/greybeard-store/greybeard-ale/other"))
        _, args = self.launch()
        self.assertEqual(self.opt(args, "--captures"), self.f.p(MOUNT_REL + "/greybeard-ale/other/captures"))


# The layout to move from: a core from before the data store, whose launcher has L= and no DB=,
# with its data in L/core. setUp writes that layout itself; no old installer is run.
#
# Where each part comes from. The installer that made this layout is not in this repository
# or in the public history of greybeard-ale-public, which begins with a later installer.
#   From public code:
#     - the launcher names its data as L=, then L/core, with no DB=: scripts/install_core.sh,
#       installed_db() and its comment "a launcher from before DB=";
#     - the launcher's header lines, PORT=, CONF=, CORE=, FIXED=(--db-dir ... and cd "$L":
#       core_launch() in the same script, with L/core where it now writes DB;
#     - the system unit, its User=, Nice=, CPUQuota= and Restart= lines, mode 644, and the
#       relative link in multi-user.target.wants: core_unit() and the switch, the same script;
#       the store's lines are left out, as on a host without a store;
#     - launcher and core mode 755, appliance.conf.default and appliance.conf mode 644.
#   Not knowable from public code, so a station of that age may differ:
#     - the old launcher's body and options beyond the lines above, and the old unit's other
#       lines and its comments;
#     - the modes of the directories, of own_address.txt and of the data files (made here with
#       the umask; rsync -a keeps whatever they are);
#     - the database version and the contents of every data file. The bytes here are stand-ins:
#       the installer copies and compares bytes and reads no schema.
OLD_LAUNCHER = """#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The MARS message core (appliance-core) for gale-term on this host: unit
# appliance-core.service, as {user}. Written by greybeard-ale
# scripts/install_gale_term.sh (test fixture).
L={data}
PORT={port}
CONF=$L/appliance.conf
CORE={lib}/appliance-core
FIXED=(--db-dir "$L/core" --captures "$L/captures" --outbox "$L/core/outbox" --api-port "$PORT")
cd "$L" || exit 1
mkdir -p "$L/core" "$L/captures"
OWN=$(awk 'NF {{print toupper($1); exit}}' "$L/own_address.txt")
ARGS=(--config "$CONF" "${{FIXED[@]}}" --station "$OWN")
exec "$CORE" "${{ARGS[@]}}"
"""
OLD_UNIT = """[Unit]
Description=MARS message core (queue, acks, station book, nets, log)
ConditionPathExists={lib}/appliance-core

[Service]
User={user}
Group={group}
Environment=HOME={home} LANG=C.UTF-8
ExecStart={lib}/appliance-core-launch
NotifyAccess=all
Nice=10
CPUQuota=25%
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


class Migration(Base):
    """An old core as OLD_LAUNCHER and OLD_UNIT lay it out (see above): a system unit
    appliance-core.service with User=, enabled; a launcher with L= and no DB= that execs the
    core, so the core is MainPID, running on its data under --dir. Then the install that moves
    it to the store. Fake systemd runs the cores; the stand-in listens on its ports."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        build = tempfile.mkdtemp(prefix="install_core.build-old.", dir=TMP)
        cls.oldbin = os.path.join(build, "appliance-core")
        with open(cls.oldbin + ".cpp", "w") as fh:
            fh.write(stand_in())
        subprocess.run(["g++", "-std=c++17", "-o", cls.oldbin, cls.oldbin + ".cpp"], check=True, capture_output=True)

    def put(self, path, text, mode=None):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        if mode:
            os.chmod(path, mode)

    def make_old_core(self):
        """The old layout on the fake host, enabled and started."""
        lib = self.f.p(LIBREL)
        who = dict(user=os.environ.get("USER", ""), group=grp.getgrgid(os.getgid()).gr_name, home=HOME, lib=lib)
        os.makedirs(lib, exist_ok=True)
        shutil.copy(self.oldbin, os.path.join(lib, "appliance-core"))
        os.chmod(os.path.join(lib, "appliance-core"), 0o755)
        self.put(os.path.join(lib, "appliance-core-launch"),
                 OLD_LAUNCHER.format(data=shlex.quote(self.data().rstrip("/")), port=self.api, **who), 0o755)
        self.put(os.path.join(lib, "appliance.conf.default"), "# settings\n", 0o644)
        self.put(self.data("appliance.conf"), "# settings\n", 0o644)
        self.put(self.data("own_address.txt"), STATION + "\n")
        self.put(self.f.p(UNIT), OLD_UNIT.format(**who), 0o644)
        os.makedirs(os.path.dirname(self.f.p(WANTS)), exist_ok=True)
        os.symlink("../appliance-core.service", self.f.p(WANTS))
        subprocess.run(["systemctl", "restart", "appliance-core.service"], env=self.sd.env, check=True)

    def setUp(self):
        super().setUp()
        self.sd = FakeSystemd(self.f)
        self.make_old_core()
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.data("core"))
        d = self.data("core")
        for rel, body in ((f"{STATION}.db", b"SQLite format 3\0messages"), (f"{STATION}.db-wal", b"wal"),
                          (f"{STATION}.id", b"identity one"), (f"{STATION}.keys", b"keys"),
                          (f"{STATION}-captures-seen.txt", b"a.wav\n"), (f"{STATION}.training/state.json", b"{}"),
                          (f"{STATION}.forms/f.json", b"{}"), ("outbox/burst.wav", b"RIFF"),
                          (f"{STATION}.cipher/.keep", b"")):
            os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
            with open(os.path.join(d, rel), "wb") as fh:
                fh.write(body)
        os.makedirs(os.path.join(d, f"{STATION}-work"), exist_ok=True)
        self.old_data = self.snapshot(d)
        self.old_launcher = self.read(self.lib("appliance-core-launch"))
        self.old_unit = self.read(self.f.p(UNIT))
        self.make_store(identity=False)

    def calls_since(self, n):
        return [c for c in self.sd.calls()[n:] if c.split()[0] not in ("is-active", "show", "--user")]

    def assert_old_core_serves(self):
        """The station still has its old core, on its old data, and that data is as it was."""
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.data("core"))
        self.assertEqual(self.read(self.lib("appliance-core-launch")), self.old_launcher)
        self.assertEqual(self.snapshot(self.data("core")), self.old_data)
        self.assertNotIn("RequiresMountsFor", self.read(self.f.p(UNIT)))

    def test_fixture_is_gangleris_layout(self):
        """The fixture itself: a system unit with User=, enabled; a launcher with L= and no DB=;
        the core exec'd as MainPID with --db-dir L/core."""
        unit = self.read(self.f.p(UNIT))
        self.assertIn("ExecStart=" + self.lib("appliance-core-launch") + "\n", unit)
        self.assertIn("User=%s\n" % os.environ.get("USER", ""), unit)
        self.assertTrue(os.path.islink(self.f.p(WANTS)))
        lines = self.old_launcher.splitlines()
        self.assertIn("L=" + self.data().rstrip("/"), lines)
        self.assertFalse([l for l in lines if l.startswith("DB=")])
        self.assertIn('exec "$CORE" "${ARGS[@]}"', lines)
        self.assertIn("scripts/install_gale_term.sh", lines[5])
        st = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "appliance-core.service"],
                            env=self.sd.env, capture_output=True, text=True).stdout.strip()
        with open(f"/proc/{st}/cmdline", "rb") as fh:
            argv = fh.read().split(b"\0")
        self.assertEqual(argv[argv.index(b"--db-dir") + 1].decode(), self.data("core"))

    def test_copy(self):
        n = len(self.sd.calls())
        r = self.ok(self.run_core(systemctl=True))
        self.assertIn("the core's data moves from", r.stdout)
        self.assertIn("every file verified by SHA-256", r.stdout)
        self.assertIn("the station identity on the store is the old core's", r.stdout)
        self.assertNotIn(STATION + ".", r.stdout + r.stderr, "no data file is named")
        self.assertEqual(self.snapshot(self.store("core")), self.old_data, "the store holds the whole set")
        self.assertEqual(self.snapshot(self.data("core")), self.old_data, "the old copy is kept, unchanged")
        changes = self.calls_since(n)
        self.assertEqual(changes[0], "stop appliance-core.service", changes)
        self.assertFalse([c for c in changes if c.startswith("disable")], "the old unit is never disabled")
        self.assertIn("restart appliance-core.service", changes)
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.store("core"))
        self.assertIn("RequiresMountsFor=", self.read(self.f.p(UNIT)))
        # Again: the core is on the store now; nothing is moved.
        r = self.ok(self.run_core(systemctl=True))
        self.assertNotIn("moves from", r.stdout)
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.store("core"))

    def test_same_identity_same_files_skips(self):
        shutil.copytree(self.data("core"), self.store("core"))
        r = self.ok(self.run_core(systemctl=True))
        self.assertIn("same station identity", r.stdout)
        self.assertIn("not copied again", r.stdout)
        self.assertEqual(self.snapshot(self.store("core")), self.old_data)
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.store("core"))

    def test_same_identity_older_files_kept_aside_and_copied(self):
        """An earlier move rolled back while the old core went on: the store's copy is stale. It
        is moved aside, never deleted, and the old core's current data is copied."""
        shutil.copytree(self.data("core"), self.store("core"))
        with open(self.store(f"core/{STATION}.db"), "wb") as fh:
            fh.write(b"SQLite format 3\0older")
        r = self.ok(self.run_core(systemctl=True))
        self.assertIn("older or unfinished copy of this station's data is kept beside it", r.stdout)
        self.assertEqual(self.snapshot(self.store("core")), self.old_data)
        aside = [x for x in os.listdir(self.store()) if x.startswith("core.prev-")]
        self.assertEqual(len(aside), 1, os.listdir(self.store()))
        with open(self.store(f"{aside[0]}/{STATION}.db"), "rb") as fh:
            self.assertEqual(fh.read(), b"SQLite format 3\0older")

    def test_other_identity_refused_old_core_untouched(self):
        os.makedirs(self.store("core"))
        with open(self.store(f"core/{STATION}.id"), "wb") as fh:
            fh.write(b"identity two")
        n = len(self.sd.calls())
        r = self.refused(self.run_core(systemctl=True), "the store already holds another core")
        self.assertIn("nothing was changed", r.stderr)
        self.assertEqual(self.calls_since(n), [], "the old core is not even stopped")
        self.assert_old_core_serves()

    def test_files_without_identity_on_store_refused(self):
        os.makedirs(self.store("core"))
        with open(self.store("core/stray.db"), "wb") as fh:
            fh.write(b"x")
        self.refused(self.run_core(systemctl=True), "the store already holds another core")
        self.assert_old_core_serves()

    def test_old_data_without_identity_refused(self):
        os.remove(self.data(f"core/{STATION}.id"))
        self.old_data = self.snapshot(self.data("core"))
        self.refused(self.run_core(systemctl=True), "no single station identity")
        self.assert_old_core_serves()

    def test_copy_that_does_not_verify_rolls_back(self):
        n = len(self.sd.calls())
        r = self.refused(self.run_core(systemctl=True, extra_path=(self.badrsync,)), "did not verify")
        self.assertIn("rolling back", r.stderr)
        self.assertIn("the old core is running again", r.stderr)
        self.assertEqual(self.calls_since(n)[0], "stop appliance-core.service")
        self.assert_old_core_serves()
        self.assertTrue(os.path.islink(self.f.p(WANTS)), "enabled again, as it was")
        mu = mount_unit(self.f.p(MOUNT_REL))
        self.assertFalse(os.path.lexists(self.f.p(f"etc/systemd/system/{mu}.wants/appliance-core.service")),
                         "the store mount's link taken back")

    def test_call_not_the_old_data_refused_before_anything_stops(self):
        n = len(self.sd.calls())
        with open(self.data("appliance.conf"), "a") as fh:
            fh.write("station = OTHER\n")
        self.refused(self.run_core(systemctl=True), "is not the one the old core's data is for")
        self.assertEqual(self.calls_since(n), [], "nothing stopped")
        self.assertFalse(os.path.exists(self.store("core")))

    def late_failure(self):
        if os.path.exists(self.lib("appliance-core.DEPLOYED")):
            os.remove(self.lib("appliance-core.DEPLOYED"))
        os.makedirs(self.lib("appliance-core.DEPLOYED"))

    def assert_mixed_at(self, r, step):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"MIXED STATE: the rollback stopped at: {step}", r.stderr)
        if step != "daemon-reload":  # the aside comes before the daemon-reload, in order
            self.assertNotIn("it is set aside, kept", r.stderr)
        self.assertNotIn("running again", r.stderr)

    def test_rollback_stop_that_fails_is_mixed(self):
        self.late_failure()
        r = self.run_core(systemctl=True, extra_path=(self.failctl,), extra_env={"FAIL_ON": "stop", "FAIL_NTH": "2"})
        self.assert_mixed_at(r, "stop the new core")
        self.assertTrue(os.path.isdir(self.store("core")), "nothing set aside")

    def test_rollback_stop_of_an_unloaded_unit_counts_as_stopped(self):
        self.late_failure()
        r = self.run_core(systemctl=True, extra_path=(self.failctl,),
                          extra_env={"FAIL_ON": "stop", "FAIL_NTH": "2", "FAKE_LOADSTATE": "not-found"})
        self.refused(r, "failed and rolled back")
        self.assertNotIn("MIXED", r.stderr)
        self.assert_old_core_serves()

    def test_rollback_finishes_through_signals(self):
        """TERM, HUP and INT sent to the switch while it rolls back: it still finishes and
        writes its status."""
        self.late_failure()
        env = self.env((self.slowcp,))
        env["GALE_CORE_WAIT_S"] = "5"
        cmd = ["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--build-dir", self.builds["good"],
               "--core", self.repos["good"], "--core-ref", "HEAD", "--core-port", str(self.api), "--web-port", str(self.web)]
        before = set(os.listdir(self.lib()))
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env=env, start_new_session=True)
        sw = None
        for _ in range(3000):
            logs = [x for x in set(os.listdir(self.lib())) - before if x.startswith("switch-") and x.endswith(".log")]
            if logs and "rolling back" in self.read(self.lib(logs[0])):
                for pid in filter(str.isdigit, os.listdir("/proc")):
                    try:
                        argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
                    except OSError:
                        continue
                    if len(argv) > 1 and argv[0] == b"bash" and argv[1].endswith(b"/switch.sh") \
                            and self.f.root.encode() in argv[1]:
                        sw = int(pid)
                break
            time.sleep(0.1)
        self.assertIsNotNone(sw, "the switch, rolling back")
        for sig in (15, 1, 2):
            os.kill(sw, sig)
        out = p.communicate(timeout=300)[0]
        self.assertEqual(p.returncode, 1, out)
        self.assertEqual(self.read(self.lib(logs[0][:-4] + ".status")).strip(), "rolled-back", out)
        self.assert_old_core_serves()

    def test_rollback_aside_that_fails_is_mixed(self):
        self.late_failure()
        r = self.run_core(systemctl=True, extra_path=(self.badmv,))
        self.assert_mixed_at(r, "set the store copy aside")
        st = subprocess.run(["systemctl", "is-active", "appliance-core.service"], env=self.sd.env,
                            capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(st, "active", "no core started")

    def test_rollback_daemon_reload_that_fails_is_mixed(self):
        self.late_failure()
        r = self.run_core(systemctl=True, extra_path=(self.failctl,),
                          extra_env={"FAIL_ON": "daemon-reload", "FAIL_NTH": "2"})
        self.assert_mixed_at(r, "daemon-reload")

    def test_new_station_refused_with_data(self):
        self.refused(self.run_core("--new-station", systemctl=True), "it is not a new station")
        self.assert_old_core_serves()

    def test_new_core_that_does_not_start_rolls_back(self):
        """The station never ends without a core: a new core that never listens is replaced by the
        old one again, on its old data."""
        r = self.refused(self.run_core(systemctl=True, core="dead", wait="2"), "nothing listened on 127.0.0.1:")
        self.assertIn("restored the core's files and unit", r.stderr)
        self.assertIn("the old core is running again", r.stderr)
        self.assertIn("so the store copy may hold newer writes than the old data; it is set aside, kept, at", r.stderr)
        self.assert_old_core_serves()
        self.assertFalse(os.path.exists(self.store("core")))
        aside = [x for x in os.listdir(self.store()) if x.startswith("core.prev-")]
        self.assertEqual(len(aside), 1, os.listdir(self.store()))
        self.assertEqual(self.snapshot(self.store(aside[0])), self.old_data, "set aside, not deleted")

    def test_late_failure_rolls_back(self):
        """A failure at the last step (the DEPLOYED record cannot be written) rolls back too."""
        if os.path.exists(self.lib("appliance-core.DEPLOYED")):  # Gangleri's installer writes none
            os.remove(self.lib("appliance-core.DEPLOYED"))
        os.makedirs(self.lib("appliance-core.DEPLOYED"))
        r = self.refused(self.run_core(systemctl=True), "cannot write")
        self.assertIn("rolling back", r.stderr)
        self.assert_old_core_serves()

    def test_disabled_old_core_stays_disabled_on_rollback(self):
        os.remove(self.f.p(WANTS))
        self.refused(self.run_core(systemctl=True, extra_path=(self.badrsync,)), "did not verify")
        self.assert_old_core_serves()
        self.assertFalse(os.path.lexists(self.f.p(WANTS)), "disabled before, disabled after")

    def test_running_core_without_data_refused(self):
        """A core runs on L/core but holds nothing there: never a quiet "nothing to move"."""
        for n in os.listdir(self.data("core")):
            p = self.data(f"core/{n}")
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
        self.refused(self.run_core(systemctl=True), "holds no data to move")
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.data("core"))

    def test_switch_lock_refuses_a_second(self):
        holder = subprocess.Popen(["flock", self.lib("switch.lock"), "sleep", "60"])
        try:
            time.sleep(0.5)
            r = self.refused(self.run_core(systemctl=True), "another install's switch is running")
            self.assertIn("nothing was changed", r.stderr)
        finally:
            holder.kill()
            holder.wait()
        self.assert_old_core_serves()

    def test_running_core_db_dir_unreadable_refused(self):
        """An appliance-core runs but no --db-dir can be read from it: the run stops."""
        text = self.read(self.lib("appliance-core-launch"))
        self.assertIn('FIXED=(--db-dir "$L/core" ', text)
        with open(self.lib("appliance-core-launch"), "w") as fh:
            fh.write(text.replace('FIXED=(--db-dir "$L/core" ', 'FIXED=('))
        subprocess.run(["systemctl", "restart", "appliance-core.service"], env=self.sd.env, check=True)
        time.sleep(1)
        self.refused(self.run_core(systemctl=True), "its --db-dir cannot be read")
        self.assertFalse(os.path.exists(self.store("core")))
        self.assertEqual(self.snapshot(self.data("core")), self.old_data)

    def test_empty_place_with_data_at_default_refused(self):
        """The launcher names an empty place, no core runs, and data sits at DIR/core: the run
        stops rather than start an empty core and leave the station's data behind."""
        self.sd.stop()
        subprocess.run(["systemctl", "stop", "appliance-core.service"], env=self.sd.env, check=True)
        empty = self.data("elsewhere")
        os.makedirs(empty)
        text = self.read(self.lib("appliance-core-launch"))
        with open(self.lib("appliance-core-launch"), "w") as fh:
            fh.write(text.replace("\nL=", f"\nDB={empty}\nL=", 1))
        self.refused(self.run_core(systemctl=True), "is empty but a core's data is at")
        self.assertFalse(os.path.exists(self.store("core")))

    def test_switch_dies_without_result(self):
        """The switch is killed with -9 mid-move: no status, its lock free. Exit 3, the state
        named as unknown, never "nothing changed" or "rolled back"."""
        r = self.run_core(systemctl=True, extra_path=(self.killrsync,))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("the switch ended on testhost without a result", r.stderr)
        self.assertIn("check ", r.stderr)
        self.assertNotIn("nothing was", r.stderr)
        self.assertNotIn("rolled back", r.stderr)
        self.assertEqual(self.snapshot(self.data("core")), self.old_data, "the old copy is untouched")
        # Never disabled: the old unit is still the one there, enabled, and boots the old core.
        self.assertTrue(os.path.islink(self.f.p(WANTS)), "the old core is still enabled")
        self.assertEqual(self.read(self.f.p(UNIT)), self.old_unit, "the old unit, as it was")
        self.assertEqual(self.read(self.lib("appliance-core-launch")), self.old_launcher)
        self.sd.stop()
        subprocess.run(["systemctl", "restart", "appliance-core.service"], env=self.sd.env, check=True)
        self.assert_old_core_serves()

    def test_poll_deadline(self):
        """No result within the deadline: exit 3, the state on the host named as unknown, never
        "nothing changed"; the switch on the host finishes by itself."""
        env_extra = (self.slowrsync,)
        r = self.run_core(systemctl=True, extra_path=env_extra, deadline="2")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("no result from the switch within 2 s", r.stderr)
        self.assertIn("may be running on testhost or may have died", r.stderr)
        self.assertNotIn("nothing was", r.stderr)
        st = [x for x in os.listdir(self.lib()) if x.startswith("switch-") and x.endswith(".log")]
        for _ in range(300):
            if any(os.path.exists(self.lib(x[:-4] + ".status")) and self.read(self.lib(x[:-4] + ".status")).strip() == "ok"
                   for x in st):
                break
            time.sleep(0.1)
        else:
            self.fail("the switch did not finish on the host")
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.store("core"))

    def test_partial_copy_set_aside_and_copied(self):
        """An interrupted copy (no .id yet, files a strict subset of the old set) is set aside,
        kept, and copied again."""
        os.makedirs(self.store("core/outbox"))
        with open(self.store(f"core/{STATION}.db"), "wb") as fh:
            fh.write(b"SQLite format 3\0half")
        with open(self.store(f"core/.{STATION}.keys.Ab12Cd"), "wb") as fh:  # rsync's own temporary file
            fh.write(b"ke")
        r = self.ok(self.run_core(systemctl=True))
        self.assertIn("unfinished copy of this station's data (no identity yet)", r.stdout)
        self.assertEqual(self.snapshot(self.store("core")), self.old_data)
        self.assertEqual(len([x for x in os.listdir(self.store()) if x.startswith("core.prev-")]), 1)
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.store("core"))

    def test_rollback_step_that_fails_is_mixed_state(self):
        if os.path.exists(self.lib("appliance-core.DEPLOYED")):  # Gangleri's installer writes none
            os.remove(self.lib("appliance-core.DEPLOYED"))
        os.makedirs(self.lib("appliance-core.DEPLOYED"))
        r = self.run_core(systemctl=True, extra_path=(self.badcp,))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("MIXED STATE", r.stderr)
        self.assertIn("restore appliance-core", r.stderr)
        # A restore that fails stops the rollback there: no copy set aside, no core started.
        self.assertNotIn("it is set aside, kept", r.stderr)
        self.assertNotIn("running again", r.stderr)
        self.assertTrue(os.path.isdir(self.store("core")), "the store copy is where it was")
        self.assertFalse([n for n in os.listdir(self.store()) if n.startswith("core.prev-")])
        st = subprocess.run(["systemctl", "is-active", "appliance-core.service"], env=self.sd.env,
                            capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(st, "active", "the core is left stopped")
        self.assertFalse(subprocess.run(["ss", "-Hltn", f"sport = :{self.api}"], capture_output=True,
                                        text=True).stdout.strip(), "nothing serves")
        self.assertEqual(len([n for n in os.listdir(self.store("core")) if n.endswith(".id")]), 1,
                         "no new identity")

    def kill_mid_move(self, rsync_dir):
        """Start the install, kill it (the ssh side) while the switch copies, and wait for the
        switch on the host to finish by itself."""
        env = self.env((rsync_dir,))
        env["GALE_CORE_WAIT_S"] = "5"
        cmd = ["bash", SCRIPT, "testhost", "--local", "--root", self.f.root, "--build-dir", self.builds["good"],
               "--core", self.repos["good"], "--core-ref", "HEAD", "--core-port", str(self.api), "--web-port", str(self.web)]
        before = set(os.listdir(self.lib()))  # setUp's own install left a switch log too
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env=env, start_new_session=True)
        # The build comes first and can take minutes under a CPU quota; the copy then takes 4 s
        # (the slow rsync), the window to drop the link in.
        for _ in range(3000):
            logs = [x for x in set(os.listdir(self.lib())) - before if x.startswith("switch-") and x.endswith(".log")]
            if logs and "stopped the old core" in self.read(self.lib(logs[0])):
                break
            if p.poll() is not None:
                self.fail("the installer ended before the copy: " + p.communicate()[0])
            time.sleep(0.1)
        else:
            try:
                os.killpg(p.pid, 9)
            except ProcessLookupError:
                pass
            out = p.communicate()[0]
            self.fail(f"the switch did not reach the copy (installer exit {p.returncode}): {out}")
        os.killpg(p.pid, 9)  # the link drops mid-move
        p.communicate()
        status = self.lib(logs[0][:-4] + ".status")
        for _ in range(600):
            if os.path.exists(status):
                break
            time.sleep(0.1)
        else:
            self.fail("the switch on the host did not finish by itself")
        return self.read(status).strip(), self.read(self.lib(logs[0]))

    def test_link_dropped_mid_move_failed_copy_old_core_back(self):
        """The ssh link dies while the data moves and the move then fails: the old core comes
        back on the host by itself."""
        st, log = self.kill_mid_move(self.slowbadrsync)
        self.assertEqual(st, "rolled-back", log)
        self.assertIn("the old core is running again", log)
        self.assert_old_core_serves()

    def test_link_dropped_mid_move_good_copy_finishes(self):
        st, log = self.kill_mid_move(self.slowrsync)
        self.assertEqual(st, "ok", log)
        self.assertEqual(self.opt(self.running_args(), "--db-dir"), self.store("core"))
        self.assertEqual(self.snapshot(self.data("core")), self.old_data)

    def test_launcher_without_db_line(self):
        """A launcher from before DB=, with no core running: the old data is L/core."""
        self.sd.stop()
        text = self.read(self.lib("appliance-core-launch"))
        with open(self.lib("appliance-core-launch"), "w") as fh:
            fh.write("".join(l + "\n" for l in text.splitlines() if not l.startswith("DB=")))
        r = self.ok(self.run_core("--no-systemctl"))
        self.assertIn("the core's data moves from", r.stdout)
        self.assertEqual(self.snapshot(self.store("core")), self.old_data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
