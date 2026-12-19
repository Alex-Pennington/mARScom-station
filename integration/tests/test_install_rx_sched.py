#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install_rx_sched.sh, the station controller's install (roadmap #18 stage 1 item 7),
run into a temporary home. Nothing is installed on this host: HOME, the build directory and every
path the installer writes are under one temporary directory, and cmake, g++ and systemctl are
stand-ins on PATH that log what they were asked. The modem is a stand-in tree. Every value is a placeholder: no call sign, frequency or serial number is real.

  python3 -I -m unittest discover -s tests -p 'test_install*.py'
"""
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(REPO, "scripts", "install_rx_sched.sh")

CMAKE = r"""#!/bin/bash
# Stand-in for cmake: configure makes the build directory; --build makes an empty file per target.
echo "cmake $*" >> "$FAKE_LOG"
if [ "$1" = -S ]; then mkdir -p "$4"; exit 0; fi
[ "$1" = --build ] || exit 0
B=$2; shift 2
while [ $# -gt 0 ]; do
  if [ "$1" != --target ]; then shift; continue; fi
  shift
  while [ $# -gt 0 ] && [[ $1 != -* ]]; do
    case $1 in
      m110a_modem) : > "$B/libm110a_modem.a" ;;
      gale_melpe_stream) : > "$B/libgale_melpe_stream.so" ;;
      ale-rx|appc_rx|appc_tx) printf '#!/bin/sh\n' > "$B/$1"; chmod 755 "$B/$1" ;;
      *) mkdir -p "$B/bin"; printf '#!/bin/sh\n' > "$B/bin/$1"; chmod 755 "$B/bin/$1" ;;
    esac
    shift
  done
done
"""

GXX = r"""#!/bin/bash
# Stand-in for g++: every .cpp and .a it is given must exist; its output is a stand-in for
# m110a_tx_file (--ending answers eom+flush; MODE IN OUT writes a 1 s tone at 48 kHz).
echo "g++ $*" >> "$FAKE_LOG"
out=
for a in "$@"; do
  case $a in *.cpp|*.a) [ -f "$a" ] || { echo "g++: no $a" >&2; exit 1; } ;; esac
done
while [ $# -gt 0 ]; do [ "$1" != -o ] || out=$2; shift; done
[ -n "$out" ] || exit 1
cat > "$out" <<'EOF'
#!/usr/bin/env python3
import math, struct, sys
if sys.argv[1:] == ["--ending"]:
    print("eom+flush")
    sys.exit(0)
with open(sys.argv[3], "wb") as f:
    f.write(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 1800 * n / 48000))) for n in range(48000)))
EOF
chmod 755 "$out"
"""

LOGGER = '#!/bin/bash\necho "{name} $*" >> "$FAKE_LOG"\n'
# Stand-in for git where there must be no git: it logs the call and fails as git does outside a repo.
NO_GIT = '#!/bin/bash\necho "git $*" >> "$FAKE_LOG"\necho "fatal: not a git repository" >&2\nexit 128\n'
PIN = "0123456789abcdef0123456789abcdef01234567"  # a placeholder modem commit, no commit of any repo


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, mode)


def git(cwd, *args):
    p = subprocess.run(["git", "-C", cwd, "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError(p.stderr)
    return p.stdout.strip()


class Base(unittest.TestCase):
    """A temporary home, a build directory, stand-ins on PATH and a made-up modem repo."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="irx-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.home = os.path.join(self.d, "home")
        os.makedirs(self.home)
        self.fakes = os.path.join(self.d, "fakes")
        self.log = os.path.join(self.d, "fake.log")
        write(self.log, "")
        write(os.path.join(self.fakes, "cmake"), CMAKE, 0o755)
        write(os.path.join(self.fakes, "g++"), GXX, 0o755)
        write(os.path.join(self.fakes, "systemctl"), LOGGER.format(name="systemctl"), 0o755)
        self.lib = os.path.join(self.home, ".local", "lib", "greybeard-ale", "rx-sched")
        self.priv = os.path.join(self.home, ".local", "share", "greybeard-ale", "private", "rx-sched")
        self.staged = os.path.join(self.home, ".local", "share", "greybeard-ale", "rx-sched", "gale-rx.service")
        self.env = dict(os.environ, HOME=self.home, GALE_RX_BUILD=os.path.join(self.d, "build"),
                        PATH=f"{self.fakes}:{os.environ['PATH']}", FAKE_LOG=self.log)
        for k in ("GALE_RX_WORK", "GALE_RX_LIB", "GALE_RX_REF", "SUDO_USER", "CLAUDE_JOB_DIR"):
            self.env.pop(k, None)

    def modem_tree_id(self):
        """The git tree hash of third_party/m110-modem at HEAD of this checkout, 12 digits: what
        BUILD.json's modem_commit is for a git checkout."""
        return git(REPO, "rev-parse", "--short=12", "HEAD:third_party/m110-modem")

    def install(self, *args, env=None):
        return subprocess.run(["bash", INSTALL, *args], capture_output=True, text=True, env=env or self.env)

    def fake_log(self):
        return pathlib.Path(self.log).read_text().splitlines()

    def unit_env(self, unit):
        """The Environment= lines of a rendered unit, as a dict."""
        out = {}
        for ln in pathlib.Path(unit).read_text().splitlines():
            if ln.startswith("Environment="):
                k, _, v = ln[len("Environment="):].partition("=")
                out[k] = v
        return out


class ControllerModules(Base):
    """Item 7, part 1: tools/services.py, tools/sis.py, gale-tx and m110a_tx_file are installed
    beside gale-rx, so the installed controller imports and runs them
    (docs/station-controller.md, "Known consequences")."""

    def test_private_parent_permissions(self):
        parent = pathlib.Path(self.priv).parent
        result = self.install("--no-build", "--system-unit", "testgroup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
        parent.chmod(0o750)
        result = self.install("--no-build", "--system-unit", "testgroup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(parent.stat().st_mode & 0o777, 0o750)

    def test_the_installed_controller_imports_the_loader_and_the_sis_codec(self):
        p = self.install("--no-build", "--system-unit", "testgroup")
        self.assertEqual(p.returncode, 0, p.stderr)
        for n in ("gale_rx.py", "services.py", "sis.py", "gale_tx.py"):
            self.assertTrue(os.path.isfile(os.path.join(self.lib, n)), n)
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); import gale_rx\n"
                "assert gale_rx.services is not None, 'the installed gale-rx has no services loader'\n"
                "assert gale_rx.sis is not None, 'the installed gale-rx has no SIS codec'\n"
                "print(gale_rx.services.__file__); print(gale_rx.sis.__file__)\n"
                "print(gale_rx.DEFAULTS['gale-tx']); assert os.path.isfile(gale_rx.DEFAULTS['gale-tx'])\n")
        q = subprocess.run([sys.executable, "-I", "-c", code, self.lib], capture_output=True, text=True,
                           env=self.env, cwd=self.d)
        self.assertEqual(q.returncode, 0, q.stderr)
        self.assertEqual([os.path.dirname(x) for x in q.stdout.split()], [self.lib] * 3, "loaded from the installed set")
        h = subprocess.run([sys.executable, "-I", os.path.join(self.lib, "gale_tx.py"), "--help"],
                           capture_output=True, text=True, env=self.env, cwd=self.d)
        self.assertEqual(h.returncode, 0, h.stderr)

    # MARS members side-load third_party/melpe (Alex, 2026-12-05); without it the installer skips the library
    @unittest.skipUnless(os.path.isfile(os.path.join(REPO, "third_party", "melpe", "CMakeLists.txt")),
                         "MELPe not installed: no third_party/melpe")
    def test_melpe_library_is_built_and_the_live_voice_modules_are_installed(self):
        result = self.install("--system-unit", "testgroup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("--target gale_melpe_stream" in line for line in self.fake_log()))
        for name in ("gale_voice.py", "gale_melpe.py", "libgale_melpe_stream.so"):
            self.assertTrue(pathlib.Path(self.lib, name).is_file(), name)

    def test_m110a_tx_file_is_built_from_the_in_tree_modem_and_installed_with_the_decoders(self):
        tree = self.modem_tree_id()
        p = self.install("--system-unit", "testgroup")
        self.assertEqual(p.returncode, 0, p.stderr)
        tx = os.path.join(self.lib, "bin", "m110a_tx_file")
        self.assertTrue(os.access(tx, os.X_OK), "m110a_tx_file is installed beside gale-rx's decoders")
        log = self.fake_log()
        built = [ln for ln in log if ln.startswith("cmake --build") and "m110a_rx" in ln]
        self.assertEqual(len(built), 1, log)
        self.assertIn(" m110a_modem", built[0], "the modem library m110a_tx_file links")
        gxx = [ln for ln in log if ln.startswith("g++ ")]
        self.assertEqual(len(gxx), 1, log)
        build = self.env["GALE_RX_BUILD"]
        # Its source is this repo's, from the same archive as gale_rx.py; the library and the
        # headers are the modem's, third_party/m110-modem of that same archive.
        self.assertRegex(gxx[0], rf" {build}/src/[0-9a-f]{{12}}/tools/m110a_tx/m110a_tx_file\.cpp ")
        self.assertIn(f" {build}/modem-build/{tree}/libm110a_modem.a ", gxx[0])
        self.assertRegex(gxx[0], rf" -I{build}/src/[0-9a-f]{{12}}/third_party/m110-modem ")
        b = json.loads(pathlib.Path(self.lib, "BUILD.json").read_text())
        self.assertEqual((b["modem_commit"], b["modem_source"]), (tree, "in-tree"))

    def test_the_unit_points_gale_tx_at_its_backend_and_the_controller_builds_a_burst(self):
        p = self.install("--system-unit", "testgroup")
        self.assertEqual(p.returncode, 0, p.stderr)
        tx = os.path.join(self.lib, "bin", "m110a_tx_file")
        env = self.unit_env(self.staged)
        self.assertEqual(env.get("GALE_M110A_TX_FILE"), tx)
        appd_tx = os.path.join(self.lib, "bin", "m110d_tx")
        self.assertEqual(env.get("GALE_M110D_TX"), appd_tx)
        self.assertTrue(os.access(appd_tx, os.X_OK))
        appc_tx = os.path.join(self.lib, "bin", "appc_tx")
        self.assertEqual(env.get("GALE_APPC_TX"), appc_tx)
        self.assertTrue(os.access(appc_tx, os.X_OK))
        # The controller's own burst step (docs/station-controller.md, "The burst"), from the
        # installed set, with the unit's environment: gale-tx beside gale-rx runs its backend.
        wav = os.path.join(self.d, "burst.wav")
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import gale_rx\n"
                "gale_rx.build_burst_110a(b'a placeholder U_PDU', sys.argv[2], dict(gale_rx.DEFAULTS))\n")
        q = subprocess.run([sys.executable, "-I", "-c", code, self.lib, wav], capture_output=True, text=True,
                           env=dict(self.env, **env), cwd=self.d)
        self.assertEqual(q.returncode, 0, q.stderr)
        self.assertGreater(os.path.getsize(wav), 8000)

    def test_a_user_unit_names_the_backend_under_the_home(self):
        out = os.path.join(self.d, "render")
        p = self.install("--render", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.unit_env(os.path.join(out, "gale-rx.service")),
                         {"GALE_M110A_TX_FILE": "%h/.local/lib/greybeard-ale/rx-sched/bin/m110a_tx_file",
                          "GALE_APPC_TX": "%h/.local/lib/greybeard-ale/rx-sched/bin/appc_tx",
                          "GALE_M110D_TX": "%h/.local/lib/greybeard-ale/rx-sched/bin/m110d_tx"})

    def test_a_user_unit_is_said_to_have_no_control_socket(self):
        """A user unit (no --system-unit) is given no control socket: gale-rx then serves no SIS
        and no core can send through it, while scripts/install_core.sh looks for the
        controller at /run/gale-rx. The install says so (review, minor); a system unit names
        the socket and is told nothing."""
        p = self.install("--no-build")
        self.assertEqual(p.returncode, 0, p.stderr)
        unit = os.path.join(self.home, ".config", "systemd", "user", "gale-rx.service")
        self.assertNotIn("GALE_RX_CONTROL_SOCKET", self.unit_env(unit))
        self.assertIn("no control socket", p.stderr)
        self.assertIn("--system-unit", p.stderr)
        self.assertIn("/run/gale-rx", p.stderr)
        p = self.install("--no-build", "--system-unit", "testgroup")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.unit_env(self.staged)["GALE_RX_CONTROL_SOCKET"], "/run/gale-rx/control.sock")
        self.assertNotIn("no control socket", p.stderr)

    def test_the_unit_is_described_as_the_controller_it_is(self):
        """gale-rx orders every key now (through gale-key): a unit that calls itself RECEIVE ONLY
        tells whoever reads systemctl status the wrong thing."""
        for args in (("--render", os.path.join(self.d, "user")), ("--system-unit", "testgroup", "--render", os.path.join(self.d, "system"))):
            p = self.install(*args)
            self.assertEqual(p.returncode, 0, p.stderr)
            unit = pathlib.Path(args[-1], "gale-rx.service").read_text()
            desc = [ln for ln in unit.splitlines() if ln.startswith("Description=")]
            self.assertEqual(len(desc), 1)
            self.assertNotRegex(unit, r"(?i)receive[ -]only")
            self.assertIn("station controller", desc[0])
            self.assertIn("gale-key", desc[0])

    def test_the_system_unit_is_the_one_gale_key_starts_after_and_names_no_order_on_gale_key(self):
        """gale-key resolves the controller's control group once, at its start, so its unit orders
        itself After=gale-rx.service and nothing stronger (scripts/install_gale_key.sh). This unit
        is that one, under that name, and orders itself after nothing of gale-key's: a gale-key
        name in it would make a cycle with those lines."""
        out = os.path.join(self.d, "system")
        p = self.install("--system-unit", "testgroup", "--render", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.isfile(os.path.join(out, "gale-rx.service")))
        unit = pathlib.Path(out, "gale-rx.service").read_text()
        head = unit.split("[Service]")[0]
        self.assertIn("After=sound.target\n", head)
        self.assertNotRegex(head, r"(?m)^(After|Before|Wants|Requires|BindsTo|PartOf|Requisite)=.*gale-key")
        self.assertIn("WantedBy=multi-user.target", unit)

    def test_gale_tx_s_numpy_and_scipy_are_checked_before_anything_is_installed(self):
        """gale_tx.py, beside gale-rx, imports numpy and scipy: without them every burst fails.
        The installer refuses first, names the root step, and never installs a package."""
        # A stand-in python3 with neither: the installer's own check fails, the rest runs.
        write(os.path.join(self.fakes, "python3"), '#!/bin/bash\necho "python3 $*" >> "$FAKE_LOG"\n'
              'case "$*" in *"import numpy"*) echo "ModuleNotFoundError: No module named numpy" >&2; exit 1 ;; esac\n'
              f'exec {sys.executable} "$@"\n', 0o755)
        write(os.path.join(self.fakes, "sudo"), LOGGER.format(name="sudo"), 0o755)
        write(os.path.join(self.fakes, "apt-get"), LOGGER.format(name="apt-get"), 0o755)
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("sudo apt-get install python3-numpy python3-scipy", p.stderr)
        self.assertIn("gale-tx", p.stderr)
        self.assertFalse(os.path.exists(self.lib), "nothing installed")
        self.assertFalse(os.path.exists(self.priv), "nothing written")
        self.assertFalse(os.path.exists(self.staged))
        log = self.fake_log()
        self.assertEqual([ln for ln in log if ln.startswith(("sudo", "apt-get"))], [], "it never installs a package")
        self.assertTrue(any("import numpy" in ln and "scipy.signal" in ln and ln.startswith("python3 -I ") for ln in log),
                        "asked of the isolated interpreter, as the unit runs gale-rx")
        # --render builds and installs nothing: it needs neither.
        self.assertEqual(self.install("--render", os.path.join(self.d, "render")).returncode, 0)

    def test_no_build_leaves_the_binaries_alone(self):
        p = self.install("--no-build", "--system-unit", "testgroup")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in self.fake_log() if ln.startswith(("cmake", "g++"))], [])
        self.assertFalse(os.path.exists(os.path.join(self.lib, "bin")))


class NoGit(Base):
    """Issue 21, part 1: scripts/deploy_gangleri.sh ships a tree with no .git, and the installer
    built only from `git archive` of its own checkout and of the modem repo. It now installs from
    a plain tree: its own (--source DIR, or the tree it is in when that has no .git), whose
    third_party/m110-modem is the modem; --modem-source DIR names another modem tree."""

    def setUp(self):
        super().setUp()
        # The shipped tree: what the installer reads, a commit marker as deploy_gangleri.sh writes
        # it, and no .git.
        self.tree = os.path.join(self.d, "greybeard-ale")
        for sub in ("scripts", "tools"):
            shutil.copytree(os.path.join(REPO, sub), os.path.join(self.tree, sub),
                            ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(self.tree, "tests"))
        shutil.copy(os.path.join(REPO, "tests", "baseline.json"), os.path.join(self.tree, "tests"))
        shutil.copy(os.path.join(REPO, "CMakeLists.txt"), self.tree)
        write(os.path.join(self.tree, "DEPLOYED_COMMIT"), "abc1234\n")
        # The modem source the tree carries, third_party/m110-modem: a stand-in.
        self.in_tree_modem = os.path.join(self.tree, "third_party", "m110-modem")
        write(os.path.join(self.in_tree_modem, "CMakeLists.txt"), "# a stand-in, never configured by a real cmake\n")
        write(os.path.join(self.in_tree_modem, "test", "rx", "reencode_check.py"), "# a stand-in\n")
        with open(os.path.join(self.tree, "tools", "daylog.py"), "a", encoding="utf-8") as f:
            f.write("# this line marks the shipped tree\n")
        self.script = os.path.join(self.tree, "scripts", "install_rx_sched.sh")
        # The modem as a plain tree: no .git either.
        self.modem = os.path.join(self.d, "modem-tree")
        write(os.path.join(self.modem, "CMakeLists.txt"), "# a stand-in, never configured by a real cmake\n")
        write(os.path.join(self.modem, "test", "rx", "reencode_check.py"), "# a stand-in\n")
        write(os.path.join(self.fakes, "git"), NO_GIT, 0o755)

    def run_tree(self, *args, script=None):
        return subprocess.run(["bash", script or self.script, "--system-unit", "testgroup", *args],
                              capture_output=True, text=True, env=self.env)

    def build_json(self):
        return json.loads(pathlib.Path(self.lib, "BUILD.json").read_text())

    def test_the_shipped_tree_installs_itself_with_no_git(self):
        """The issue's repro: cd ~/greybeard-ale && scripts/install_rx_sched.sh ... The modem is the
        tree's own third_party/m110-modem."""
        p = self.run_tree()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in self.fake_log() if ln.startswith("git ")], [], "git is never asked")
        for n in ("m110a_rx", "m110d_rx", "m110d_tx", "modem_tx_wav", "m110a_tx_file", "ale-rx", "appc_rx", "appc_tx", "reencode_check.py"):
            self.assertTrue(os.path.isfile(os.path.join(self.lib, "bin", n)), n)
        self.assertEqual(self.build_json(), {
            "repo_commit": "abc1234", "repo_source": "tree", "modem_commit": "abc1234",
            "modem_source": "in-tree, tree", "installed_utc": self.build_json()["installed_utc"]})
        log = self.fake_log()
        self.assertIn(f"cmake -S {self.tree} -B", " ".join(log), "built from the tree in place")
        self.assertIn(f"cmake -S {self.in_tree_modem} -B", " ".join(log))
        self.assertNotIn("--clean-first", next(ln for ln in log if ln.startswith("cmake --build") and "m110a_rx" in ln),
                         "the tree is marked with its commit, so its builds are reused")
        self.assertEqual(sorted(os.listdir(self.in_tree_modem)), ["CMakeLists.txt", "test"], "nothing written into it")
        self.assertEqual(sorted(os.listdir(self.tree)),
                         ["CMakeLists.txt", "DEPLOYED_COMMIT", "scripts", "tests", "third_party", "tools"])

    def test_a_modem_commit_with_no_modem_source_selects_nothing(self):
        p = self.run_tree("--modem-commit", PIN, "--fetch-modem")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("selects nothing", p.stderr)
        self.assertEqual((self.build_json()["modem_commit"], self.build_json()["modem_source"]),
                         ("abc1234", "in-tree, tree"))

    def test_a_modem_source_tree_is_built_in_place_of_the_in_tree_modem(self):
        p = self.run_tree("--modem-commit", PIN, "--modem-source", self.modem)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in self.fake_log() if ln.startswith("git ")], [], "git is never asked")
        for n in ("m110a_rx", "m110d_rx", "m110d_tx", "modem_tx_wav", "m110a_tx_file", "ale-rx", "appc_rx", "appc_tx", "reencode_check.py"):
            self.assertTrue(os.path.isfile(os.path.join(self.lib, "bin", n)), n)
        self.assertIn("marks the shipped tree", pathlib.Path(self.lib, "daylog.py").read_text())
        self.assertEqual(self.build_json(), {
            "repo_commit": "abc1234", "repo_source": "tree", "modem_commit": PIN[:12],
            "modem_source": "tree, commit as stated", "installed_utc": self.build_json()["installed_utc"]})
        log = self.fake_log()
        self.assertIn(f"cmake -S {self.tree} -B", " ".join(log), "built from the tree in place")
        self.assertIn(f"cmake -S {self.modem} -B", " ".join(log))
        # An unmarked modem tree is built clean: nothing says it is what it was at the last build.
        self.assertIn("--clean-first", next(ln for ln in log if ln.startswith("cmake --build") and "m110a_rx" in ln))
        self.assertTrue(os.path.isfile(self.staged))
        # Nothing is written into either tree.
        self.assertEqual(sorted(os.listdir(self.modem)), ["CMakeLists.txt", "test"])
        self.assertEqual(sorted(os.listdir(self.tree)),
                         ["CMakeLists.txt", "DEPLOYED_COMMIT", "scripts", "tests", "third_party", "tools"])

    def test_source_names_another_tree(self):
        """--source DIR from a checkout that has a .git: DIR is installed, not the checkout."""
        os.unlink(os.path.join(self.fakes, "git"))
        p = self.run_tree("--no-build", "--source", self.tree, script=INSTALL)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("marks the shipped tree", pathlib.Path(self.lib, "daylog.py").read_text())
        b = self.build_json()
        self.assertEqual((b["repo_commit"], b["repo_source"]), ("abc1234", "tree"))

    def test_the_baseline_pin_does_not_choose_the_modem(self):
        """tests/baseline.json's modem pin once picked the commit; the modem is now the tree's own."""
        path = os.path.join(self.tree, "tests", "baseline.json")
        base = json.loads(pathlib.Path(path).read_text())
        base["modem"] = PIN
        write(path, json.dumps(base))
        p = self.run_tree("--source", self.tree, script=INSTALL)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.build_json()["modem_commit"], "abc1234")
        self.assertEqual(self.build_json()["repo_source"], "tree")

    def test_a_tree_with_no_commit_marker_is_unknown_and_is_built_clean(self):
        os.unlink(os.path.join(self.tree, "DEPLOYED_COMMIT"))
        p = self.run_tree()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.build_json()["repo_commit"], "unknown")
        mod = [ln for ln in self.fake_log() if ln.startswith("cmake --build") and "m110a_rx" in ln]
        self.assertIn("--clean-first", mod[0], "the modem is the tree's, and the tree is unmarked")
        ale = [ln for ln in self.fake_log() if ln.startswith("cmake --build") and "ale-rx" in ln]
        self.assertEqual(len(ale), 1)
        self.assertIn("--clean-first", ale[0], "no commit names the build, so no older build is reused")

    def test_a_modem_tree_marked_as_another_commit_is_refused(self):
        write(os.path.join(self.modem, "DEPLOYED_COMMIT"), "fedcba9\n")
        p = self.run_tree("--modem-commit", PIN, "--modem-source", self.modem)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("fedcba9", p.stderr)
        self.assertFalse(os.path.exists(self.lib), "nothing installed")
        self.assertEqual([ln for ln in self.fake_log() if ln.startswith(("cmake", "g++"))], [])
        write(os.path.join(self.modem, "DEPLOYED_COMMIT"), PIN[:9] + "\n")
        p = self.run_tree("--modem-commit", PIN, "--modem-source", self.modem)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.build_json()["modem_source"], "tree, marked " + PIN[:9])
        self.assertNotIn("--clean-first", next(ln for ln in self.fake_log() if ln.startswith("cmake --build") and "m110a_rx" in ln))

    def test_a_modem_tree_still_needs_the_content_check(self):
        os.unlink(os.path.join(self.modem, "test", "rx", "reencode_check.py"))
        p = self.run_tree("--modem-commit", PIN, "--modem-source", self.modem)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("reencode_check.py", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.lib, "bin")))

    def test_what_is_not_a_tree_is_refused(self):
        empty = os.path.join(self.d, "empty")
        os.makedirs(empty)
        for args in (("--source", empty), ("--source", os.path.join(self.d, "absent")),
                     ("--modem-commit", PIN, "--modem-source", empty),
                     ("--modem-commit", PIN, "--modem-source", self.modem, "--fetch-modem")):
            p = self.run_tree(*args)
            self.assertEqual(p.returncode, 2, (args, p.stderr))
            self.assertFalse(os.path.exists(self.lib), args)

    def test_a_tree_with_no_in_tree_modem_installs_nothing(self):
        shutil.rmtree(os.path.join(self.tree, "third_party"))
        p = self.run_tree()
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("third_party/m110-modem", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.lib, "bin")))

    def test_a_checkout_with_git_is_still_archived(self):
        os.unlink(os.path.join(self.fakes, "git"))
        p = subprocess.run(["bash", INSTALL, "--system-unit", "testgroup"], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        b = self.build_json()
        self.assertEqual((b["repo_source"], b["modem_source"], b["modem_commit"]), ("git", "in-tree", self.modem_tree_id()))
        self.assertEqual(b["repo_commit"], git(REPO, "rev-parse", "--short=12", "HEAD"))


class Scu17Serial(Base):
    """Issue 21, part 2: `gale_rx.py preflight` refuses until scu17-serial is in the private
    gale-rx.conf, and no installer wrote it. --scu17-serial SER writes it. TEST0000 and FAKE1234
    are placeholders, the serial of no device."""

    def conf(self):
        return os.path.join(self.priv, "gale-rx.conf")

    def loaded(self):
        """gale-rx.conf as the installed gale-rx reads it."""
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import gale_rx\n"
                "print(json.dumps(gale_rx.load_conf(gale_rx.private_dir())))\n")
        p = subprocess.run([sys.executable, "-I", "-c", code, self.lib], capture_output=True, text=True,
                           env=self.env, cwd=self.d)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def preflight(self):
        """The installed gale-rx's preflight, against an empty stand-in for sysfs: it opens nothing."""
        sysfs = os.path.join(self.d, "sys")
        os.makedirs(os.path.join(sysfs, "class", "tty"), exist_ok=True)
        p = subprocess.run([sys.executable, "-I", os.path.join(self.lib, "gale_rx.py"), "--test-fakes", "preflight"],
                           capture_output=True, text=True, env=dict(self.env, GALE_RX_SYSFS=sysfs), cwd=self.d)
        return json.loads(p.stdout)

    def test_the_serial_is_written_and_gale_rx_reads_it(self):
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pathlib.Path(self.conf()).read_text(), "scu17-serial = TEST0000\n")
        self.assertEqual(os.stat(self.conf()).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.priv).st_mode & 0o777, 0o700)
        self.assertEqual(self.loaded()["scu17-serial"], "TEST0000")
        # preflight is past "scu17-serial is not set": what it refuses now is that no such
        # device is plugged in here (tests/test_gale_rx.py, Preflight, has the whole pass).
        self.assertIn("is not plugged in", self.preflight()["scu17"])

    def test_without_it_preflight_refuses_as_the_issue_says(self):
        p = self.install("--no-build", "--system-unit", "testgroup")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(self.conf()), "no option, no file written")
        self.assertIn("scu17-serial is not set", self.preflight()["scu17"])

    def test_the_other_settings_are_kept(self):
        write(self.conf(), "# the station's own settings\nmodem-commit = abc1234\nscu17-serial = FAKE1234\n"
              "core-unit = appliance-core.service\nSCU17-Serial=FAKE1234\n", 0o600)
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pathlib.Path(self.conf()).read_text(),
                         "# the station's own settings\nmodem-commit = abc1234\n"
                         "core-unit = appliance-core.service\nscu17-serial = TEST0000\n")
        self.assertEqual(os.stat(self.conf()).st_mode & 0o777, 0o600)
        c = self.loaded()
        self.assertEqual((c["scu17-serial"], c["core-unit"], c["modem-commit"]), ("TEST0000", "appliance-core.service", "abc1234"))

    def test_the_same_serial_again_leaves_the_file_alone(self):
        text = "scu17-serial = TEST0000   # as read from udev\ncore-unit = appliance-core.service\n"
        write(self.conf(), text, 0o600)
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pathlib.Path(self.conf()).read_text(), text)

    def test_a_write_that_fails_leaves_no_temporary_file_and_the_settings_as_they_were(self):
        text = "modem-commit = abc1234\nscu17-serial = FAKE1234\n"
        write(self.conf(), text, 0o600)
        # A stand-in mv that fails for the settings file: a full disk, at the last step.
        write(os.path.join(self.fakes, "mv"), '#!/bin/bash\ncase ${@: -1} in */gale-rx.conf) echo "mv: no space" >&2; exit 1 ;; esac\n'
              'exec /bin/mv "$@"\n', 0o755)
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000")
        self.assertNotEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(os.listdir(self.priv)), ["gale-rx.conf"], "no .gale-rx.conf.XXXXXX left behind")
        self.assertEqual(pathlib.Path(self.conf()).read_text(), text)
        self.assertFalse(os.path.exists(self.lib), "nothing installed")

    # ---- gale-rx.conf is changed under the lock install_core.sh takes (review, minor) ------------
    def test_the_settings_are_not_written_while_another_installer_holds_their_lock(self):
        """scripts/install_core.sh changes gale-rx.conf under a lock on the file's directory
        (flock, waited for up to GALE_CTL_LOCK_WAIT_S). This installer takes the same lock:
        while another holds it nothing is written, and a lock not had in time stops the run
        before anything is installed."""
        text = "modem-commit = abc1234\n"
        write(self.conf(), text, 0o600)
        holder = subprocess.Popen(["flock", self.priv, "sleep", "120"], start_new_session=True)

        def let_go():
            try:
                os.killpg(holder.pid, signal.SIGKILL)
            except OSError:
                pass
            holder.wait()
        self.addCleanup(let_go)
        time.sleep(0.5)
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000",
                         env=dict(self.env, GALE_CTL_LOCK_WAIT_S="1"))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("the lock on", p.stderr)
        self.assertIn("another installer", p.stderr)
        self.assertEqual(pathlib.Path(self.conf()).read_text(), text)
        self.assertEqual(sorted(os.listdir(self.priv)), ["gale-rx.conf"], "no .gale-rx.conf.XXXXXX left behind")
        self.assertFalse(os.path.exists(self.lib), "nothing installed")
        # Let go, it is written.
        let_go()
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000",
                         env=dict(self.env, GALE_CTL_LOCK_WAIT_S="1"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(pathlib.Path(self.conf()).read_text(), text + "scu17-serial = TEST0000\n")

    def test_a_line_the_core_s_installer_is_adding_is_not_lost(self):
        """The two installers at once, each with its own code: install_core.sh's ctl_set has read
        gale-rx.conf and not yet renamed its copy over it (a stand-in chmod holds it there for
        2 s) when this installer comes to write the serial. Both lines are there afterwards:
        this installer waited for the lock, then read the file the other had finished."""
        write(self.conf(), "modem-commit = abc1234\n", 0o600)
        slow = os.path.join(self.d, "slow")
        write(os.path.join(slow, "chmod"), '#!/bin/sh\ncase "$*" in *gale-rx.conf.*) sleep 2 ;; esac\n'
              'exec /bin/chmod "$@"\n', 0o755)
        core = subprocess.Popen(
            ["bash", "-c", 'source "$1"; eval "$(ctl_fns)"; ctl_set "$2" appliance-core.service 30', "bash",
             os.path.join(REPO, "scripts", "install_core.sh"), self.conf()],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(self.env, PATH=f"{slow}:{self.env['PATH']}"))
        self.addCleanup(core.wait)
        self.addCleanup(core.kill)
        # ctl_set holds the lock and has made its copy once that copy is in the directory.
        for _ in range(100):
            if any(x.startswith("gale-rx.conf.") for x in os.listdir(self.priv)):
                break
            time.sleep(0.05)
        else:
            self.fail("install_core.sh's ctl_set never made its copy: " + core.communicate()[1])
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000",
                         env=dict(self.env, GALE_CTL_LOCK_WAIT_S="30"))
        self.assertEqual(p.returncode, 0, p.stderr)
        out, err = core.communicate(timeout=60)
        self.assertEqual((core.returncode, out.strip()), (0, "added"), err)
        self.assertEqual(pathlib.Path(self.conf()).read_text(),
                         "modem-commit = abc1234\ncore-unit = appliance-core.service\nscu17-serial = TEST0000\n")
        self.assertEqual(sorted(os.listdir(self.priv)), ["gale-rx.conf"])
        c = self.loaded()
        self.assertEqual((c["scu17-serial"], c["core-unit"]), ("TEST0000", "appliance-core.service"))

    def test_the_lock_s_wait_is_a_number_of_seconds(self):
        p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", "TEST0000",
                         env=dict(self.env, GALE_CTL_LOCK_WAIT_S="soon"))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("GALE_CTL_LOCK_WAIT_S", p.stderr)
        self.assertFalse(os.path.exists(self.conf()))

    def test_a_serial_is_letters_and_digits(self):
        for bad in ('a"b', "TEST 0000", "x" * 33, "../x", "a=b"):
            p = self.install("--no-build", "--system-unit", "testgroup", "--scu17-serial", bad)
            self.assertEqual(p.returncode, 2, (bad, p.stderr))
            self.assertFalse(os.path.exists(self.conf()), bad)
            self.assertFalse(os.path.exists(self.lib), bad)

    def test_a_unit_with_the_preflight_is_not_installed_without_the_serial(self):
        """--profile gangleri sets --preflight: without the serial the unit could never start."""
        write(os.path.join(self.fakes, "wireplumber"), '#!/bin/sh\necho "libwireplumber 0.5.0"\n', 0o755)
        for args in (("--preflight", "--system-unit", "testgroup"), ("--profile", "gangleri")):
            p = self.install("--no-build", *args)
            self.assertEqual(p.returncode, 2, (args, p.stderr))
            self.assertIn("--scu17-serial", p.stderr)
            self.assertFalse(os.path.exists(self.lib), "refused before anything is installed")
            self.assertFalse(os.path.exists(self.staged))
        p = self.install("--no-build", "--profile", "gangleri", "--scu17-serial", "TEST0000")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.unit_env(self.staged)["GALE_RX_PREFLIGHT"], "yes")
        self.assertEqual(self.loaded()["scu17-serial"], "TEST0000")
        # Once it is in the file, a later install needs no option.
        p = self.install("--no-build", "--profile", "gangleri")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.loaded()["scu17-serial"], "TEST0000")

    def test_render_writes_no_serial(self):
        out = os.path.join(self.d, "render")
        p = self.install("--profile", "gangleri", "--scu17-serial", "TEST0000", "--render", out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.listdir(self.home), [])
        self.assertNotIn("TEST0000", pathlib.Path(out, "gale-rx.service").read_text())

    def test_no_serial_number_is_in_the_installer(self):
        src = pathlib.Path(INSTALL).read_text()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        self.assertNotRegex(code, r"SCU17_SERIAL=[A-Za-z0-9]", "the profile carries no serial: it is the station's to give")


def user_manager():
    """True when this user's systemd manager answers (systemctl --user)."""
    try:
        return subprocess.run(["/usr/bin/systemctl", "--user", "show-environment"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@unittest.skipUnless(user_manager(), "no systemd user manager (systemctl --user)")
class UnitRestart(Base):
    """Item 8 of #18, fault 1, under real systemd (this user's manager): the installed unit, with
    --preflight, on a host with no SCU-17. The preflight's refusal (exit 2) must stop the unit with
    no restart: systemd.service(5) says RestartPreventExitStatus= "has no effect on processes
    configured via ExecStartPre=", and the Gangleri dry run measured NRestarts=5, then failed,
    with the preflight as an ExecStartPre=. A crash of the main process (exit 1) must still restart.
    The unit is the installed one with three changes only: %h is the test's home, the name is this
    run's own (galerxt-PID-CASE, a runtime link, gone at the end), and RestartSec=1, not 30, so a
    restart shows within seconds. The real gale_rx.py runs, without --test-fakes, against the real
    /sys: TEST0000 is the serial of no device, so the preflight finds no SCU-17. Nothing opens a port."""

    SC = ("/usr/bin/systemctl", "--user")

    def setUp(self):
        super().setUp()
        p = self.install("--no-build", "--preflight", "--scu17-serial", "TEST0000")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.unit_text = pathlib.Path(self.home, ".config", "systemd", "user", "gale-rx.service").read_text()
        self.units = os.path.join(self.d, "units")
        os.makedirs(self.units)

    def sc(self, *args):
        return subprocess.run([*self.SC, *args], capture_output=True, text=True, timeout=30)

    def run_unit(self, case, home):
        """Start the unit as galerxt-PID-CASE.service with HOME=home; wait until it has failed
        and stayed failed for 4 s (4 restart intervals), or 30 s. Returns its properties."""
        name = f"galerxt-{os.getpid()}-{case}.service"
        text = self.unit_text.replace("%h", self.home).replace("RestartSec=30\n", "RestartSec=1\n")
        self.assertIn("RestartSec=1\n", text)
        text = text.replace("[Service]\n", f"[Service]\nEnvironment=HOME={home}\n", 1)
        path = os.path.join(self.units, name)
        write(path, text)
        self.assertEqual(self.sc("link", "--runtime", path).returncode, 0)
        self.addCleanup(self.sc, "daemon-reload")
        self.addCleanup(self.sc, "disable", "--runtime", "-q", name)
        self.addCleanup(self.sc, "reset-failed", name)
        self.addCleanup(self.sc, "stop", name)
        self.assertEqual(self.sc("start", "--no-block", name).returncode, 0)
        keys = ("ActiveState", "SubState", "Result", "NRestarts", "ExecMainStatus", "ExecMainCode")
        props, failed_at, end = {}, None, time.monotonic() + 30
        while time.monotonic() < end:
            out = self.sc("show", "-p", ",".join(keys), name).stdout
            props = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
            if props.get("ActiveState") == "failed":
                failed_at = failed_at or time.monotonic()
                if time.monotonic() - failed_at >= 4:
                    break
            else:
                failed_at = None
            time.sleep(0.25)
        props["unit"] = text
        return props

    def test_the_unit_has_no_execstartpre(self):
        self.assertNotIn("ExecStartPre=", self.unit_text)
        self.assertEqual(self.unit_env(os.path.join(self.home, ".config", "systemd", "user", "gale-rx.service"))
                         .get("GALE_RX_PREFLIGHT"), "yes")
        self.assertIn("RestartPreventExitStatus=2\n", self.unit_text)
        self.assertIn("Restart=on-failure\n", self.unit_text)

    def test_a_preflight_refusal_stops_the_unit_with_no_restart(self):
        p = self.run_unit("refuse", self.home)
        self.assertEqual(p.get("ActiveState"), "failed", p)
        self.assertEqual(p.get("NRestarts"), "0", p)
        self.assertEqual(p.get("Result"), "exit-code", p)
        self.assertEqual(p.get("ExecMainStatus"), "2", p)
        # It refused for the preflight's reason, and logged it in its private store.
        log = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assertIn("is not plugged in", log)

    def test_a_crash_of_the_main_process_is_still_restarted(self):
        """HOME's .local/share is a file: gale-rx cannot make its private store, and its main
        process dies with a traceback, exit 1. That is a crash: systemd restarts it."""
        crash = os.path.join(self.d, "crash-home")
        write(os.path.join(crash, ".local", "share"), "not a directory\n")
        p = self.run_unit("crash", crash)
        self.assertGreaterEqual(int(p.get("NRestarts") or 0), 1, p)
        self.assertEqual(p.get("ExecMainStatus"), "1", p)


if __name__ == "__main__":
    unittest.main()
