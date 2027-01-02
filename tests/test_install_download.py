#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/install.sh: a fresh run downloads everything before it removes anything, and a failed download (npm,
Git or apt) is tried again (docs/install-from-scratch.md, "A download that fails").

  python3 -I tests/test_install_download.py

Real git and npm, against invented repositories and a package registry on this computer (127.0.0.1). The functions
and the main flow are those of install.sh and install_fresh.sh, with a test HOME. Stand-ins take the place of sudo,
systemctl, the stages other than 3 and 5, and the waits, so nothing of this computer changes. The class Version also
holds the comparison of the installer's folder with the version list. No standard governs an installer."""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SCRATCH = os.path.join(REPO, ".t", "tmp")
REPOS = ("mARScom-apps", "mARScom-network", "mARScom-contracts", "mARScom-web", "mARScom-modem", "mARScom-link",
         "mARScom-harness")
BROKE = "The internet connection broke."
KEPT = "The old installation was not changed."

# After the functions of install.sh.
STAND_INS = r'''
wrap() { printf '%s\n' "$1"; }  # each text whole; test_install_gaps.py (Columns) judges the wrapping
DRY=0
mkdir -p "$STATE"
LOG=$STATE/run-test.log
: >>"$LOG"
TX_START='' SCREEN=none VALUES=$HOME/values
sleep() { :; }
sudo() { echo "sudo $*" >>"$T/calls"; }
systemctl() { return 1; }
station_py() { return 3; }  # no transmitter on a Pi
missing_packages() { :; }
installed() { true; }
store_kind() { echo external; }
'''
# After install_fresh.sh, before the lines of the main flow of install.sh.
FLOW_STAND_INS = r'''
fresh_busy() { :; }
fresh_py() { echo "stand-in $1"; }
fresh_resume() { :; }
fresh_end() { :; }
stage() { case $1 in 3 | 5) "work_$1" ;; esac; }
'''


def sh_text(name):
    with open(os.path.join(REPO, "scripts", name), encoding="utf-8") as f:
        return f.read()


def package():
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        body = b'{"name": "invented", "version": "1.0.0"}'
        info = tarfile.TarInfo("package/package.json")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return data.getvalue()


class Registry:
    """One package. reset: the first N requests end with a connection reset (-1: each one). body: what it sends."""

    def __init__(self):
        self.body = package()
        self.reset = 0
        self.requests = 0
        registry = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                registry.requests += 1
                if registry.reset:
                    registry.reset -= registry.reset > 0
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    self.connection.close()
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(registry.body)))
                self.end_headers()
                self.wfile.write(registry.body)

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass  # the reset that the test made

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.t = tempfile.mkdtemp(prefix="dl.", dir=SCRATCH)
        self.addCleanup(shutil.rmtree, self.t, True)
        self.registry = Registry()
        self.addCleanup(self.registry.close)
        self.home = os.path.join(self.t, "home")
        self.base = os.path.join(self.home, ".local/share/marscom-install")
        self.state = os.path.join(self.home, ".local/state/marscom-install")
        os.makedirs(os.path.join(self.home, "values"))
        self.put("checkout/tools/gale_rx.py", "")  # install.sh: this is a whole Station checkout
        for part in ("install_fresh.sh", "install_receiver.sh", "install_modems.sh"):
            self.put("checkout/scripts/" + part, sh_text(part))
        self.origins = os.path.join(self.t, "origins")
        self.make_origins()

    def put(self, rel, text):
        path = os.path.join(self.t, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c",
                               "init.defaultBranch=main", *args], capture_output=True, text=True, check=True,
                              env={"HOME": self.home, "PATH": "/usr/bin:/bin"}).stdout.strip()

    def origin(self, name, files):
        work = os.path.join(self.t, "work", name)
        for rel, text in files.items():
            self.put(f"work/{name}/{rel}", text)
        self.git("init", "-q", work)
        self.git("-C", work, "add", "--", *files)
        self.git("-C", work, "commit", "-q", "-m", "invented")
        self.git("clone", "-q", "--bare", work, os.path.join(self.origins, name + ".git"))
        return self.git("-C", work, "rev-parse", "HEAD")

    def make_origins(self):
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(self.registry.body).digest()).decode()
        root = {"name": "web", "version": "1.0.0", "dependencies": {"invented": "1.0.0"}}
        web = {
            "package.json": json.dumps(dict(root, scripts={"build": "mkdir -p dist && echo new >dist/index.html"})),
            "package-lock.json": json.dumps({"name": "web", "version": "1.0.0", "lockfileVersion": 3, "packages": {
                "": root, "node_modules/invented": {
                    "version": "1.0.0", "resolved": f"{self.registry.url}/invented/-/invented-1.0.0.tgz",
                    "integrity": integrity}}}),
        }
        for name in ("NIFOG-2.02-2025-01.pdf", "AUXFOG-1.1.pdf"):  # stage 5 copies the field guides
            web["docs/references/cisa/" + name] = "invented\n"
        pins = [f"{r} {self.origin(r, web if r == 'mARScom-web' else {'file': r})}" for r in REPOS]
        helper = 'download_source() { git "$@" || git "$@"; }\n'
        self.origin("mARScom", {"station-pins.txt": "\n".join(pins) + "\n", "station-files.txt": "\n",
                                "download-source.sh": helper})

    def install_old(self):
        """An installation that works, and its snapshot."""
        for rel in ("src/mARScom-web/old", "core/old", "web/index.html", "station/tools/gale_rx.py",
                    "web/references/NIFOG-2.02-2025-01.pdf", "web/references/AUXFOG-1.1.pdf"):
            self.put(os.path.join("home/.local/share/marscom-install", rel), "old\n")
        self.put("home/.local/state/marscom-install/web.pin", "old\n")
        return self.snapshot()

    def snapshot(self):
        found = {}
        for top in (self.base, self.state):
            for folder, dirs, files in os.walk(top):
                if folder == self.base:
                    dirs[:] = [d for d in dirs if d != "download"]
                for name in files:
                    if not name.startswith("run-") and name != "fresh.lock":
                        with open(os.path.join(folder, name), "rb") as f:
                            found[os.path.relpath(os.path.join(folder, name), self.t)] = f.read()
        return found

    def run_install(self, body, fresh=False, extra="", argv=()):
        """BODY after the functions of install.sh; returns the exit code and what was on the screen."""
        functions, _, main = sh_text("install.sh").partition("\n# ---- Run ----\n")
        script = functions + "\n" + STAND_INS
        if fresh:
            script += '. "$STATION_SRC/scripts/install_fresh.sh"\n'
            script += FLOW_STAND_INS
        self.put("checkout/scripts/run.sh", script + extra + "\n" + body + "\n")
        r = subprocess.run(
            ["bash", os.path.join(self.t, "checkout/scripts/run.sh"), *(["--fresh"] if fresh else []), *argv],
            capture_output=True, text=True, timeout=300,
            env={"T": self.t, "HOME": self.home, "MARSCOM_GIT_BASE": self.origins, "TMPDIR": self.t,
                 "npm_config_fetch_retries": "0", "npm_config_update_notifier": "false"})
        self.assertNotIn("command not found", r.stderr)
        self.assertNotIn("unbound variable", r.stderr)
        return r.returncode, r.stdout + r.stderr

    def fresh(self, extra=""):
        """The lines of install.sh from the start of the fresh run to its end."""
        main = sh_text("install.sh").partition("\n# ---- Run ----\n")[2]
        flow = main[re.search(r"^\(\(!FRESH\)\) \|\| fresh_", main, re.M).start():]
        return self.run_install(flow, fresh=True, extra=extra)

    def stage_5(self):
        """Stage 5 of a normal install, its sources already there."""
        src = os.path.join(self.base, "src")
        os.makedirs(src, exist_ok=True)
        for name in ("mARScom", "mARScom-web"):
            self.git("clone", "-q", os.path.join(self.origins, name + ".git"), os.path.join(src, name))
        return self.run_install("work_5")

    def tries(self):
        with open(os.path.join(self.state, "run-test.log"), encoding="utf-8") as f:
            return re.findall(r"npm packages: try (\d)", f.read())

    def web(self):
        with open(os.path.join(self.base, "web/index.html"), encoding="utf-8") as f:
            return f.read()


class Fresh(Base):
    def assert_kept(self, before, code, out):
        self.assertEqual(code, 2, out)
        self.assertEqual(self.snapshot(), before, out)

    def test_npm_download_fails_before_the_removal(self):
        before = self.install_old()
        self.registry.reset = -1
        code, out = self.fresh()
        self.assert_kept(before, code, out)
        self.assertIn("REFUSED: " + BROKE, out)
        self.assertIn("You can start the setup again. " + KEPT, out)
        self.assertEqual(self.tries(), [str(n) for n in range(1, 7)])

    def test_source_download_fails_before_the_removal(self):
        before = self.install_old()
        code, out = self.fresh(extra="GIT_BASE=http://127.0.0.1:1")
        self.assert_kept(before, code, out)
        self.assertIn(BROKE, out)
        self.assertIn(KEPT, out)

    def test_package_download_fails_before_the_removal(self):
        before = self.install_old()
        code, out = self.fresh(extra=r'''
missing_packages() { echo invented; }
sudo() { case " $* " in *" --download-only "*) echo "E: Failed to fetch x  Temporary failure resolving 'x'"; return 100 ;; esac; }
''')
        self.assert_kept(before, code, out)
        self.assertIn(BROKE, out)
        self.assertIn(KEPT, out)

    def test_an_absent_pin_is_not_a_network_failure(self):
        before = self.install_old()
        shutil.rmtree(os.path.join(self.origins, "mARScom-link.git"))
        code, out = self.fresh()
        self.assert_kept(before, code, out)
        self.assertIn("This is not a network failure.", out)
        self.assertNotIn(BROKE, out)

    def test_after_a_run_that_did_not_end_well_nothing_is_said_of_the_old_installation(self):
        self.install_old()
        self.put("home/.local/state/marscom-install/fresh.units", "")
        self.registry.reset = -1
        code, out = self.fresh()
        self.assertEqual(code, 2, out)
        self.assertIn(BROKE, out)
        self.assertNotIn(KEPT, out)

    def test_the_stages_take_nothing_from_the_network(self):
        self.install_old()
        # After the removal the registry and the sources are gone.
        code, out = self.fresh(extra=r'''
eval "real_$(declare -f fresh_begin)"
fresh_begin() { real_fresh_begin; mv "$T/origins" "$T/origins.gone"; }
''')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.web(), "new\n")
        self.assertEqual(self.registry.requests, 1, out)  # the download before the removal


class Refusal(Base):
    def test_no_sdrplay_driver_names_the_file_and_the_command(self):
        self.put("checkout/scripts/fresh_records.py", "")
        self.put("checkout/docs/install-programs.md", "")
        code, out = self.run_install(
            "fresh_preflight", fresh=True, argv=("--station-files", "my values", "--screen", "none"),
            extra='check_0() { :; }; driver_there() { false; }; sudo() { :; }; RX_UNIT=$T/no-unit; STATION_SRC=$OWN')
        self.assertEqual(code, 2, out)
        self.assertIn("REFUSED: ", out)
        self.assertIn("SDRplay_RSP_API-Linux-3.15.2.run", out)
        self.assertIn("version 3.15.2", out)
        self.assertIn("SDRplay, the maker: https://www.sdrplay.com/api/\n", out)
        self.assertIn("Nothing was changed.", out)
        self.assertIn(r"run.sh --fresh --station-files my\ values --screen none "
                      "--sdrplay-run FILE --accept-sdrplay-licence\n", out)


class Update(Base):
    """A normal update of an installation to new pins: the loop of the stages of install.sh."""

    # Stages 3 and 5 as install.sh runs them: a check, and the work when it does not pass.
    STAGES = 'stage() { case $1 in 3 | 5) "check_$1" || "work_$1" ;; esac; }\n'

    def setUp(self):
        super().setUp()
        self.install_old()
        shutil.rmtree(os.path.join(self.base, "src"))
        for name in ("mARScom", *REPOS):
            self.git("clone", "-q", os.path.join(self.origins, name + ".git"), os.path.join(self.base, "src", name))
        self.put("home/.local/state/marscom-install/web.pin", self.head("mARScom-web") + "\n")
        self.old = self.heads()

    def head(self, name):
        return self.git("-C", os.path.join(self.base, "src", name), "rev-parse", "HEAD")

    def heads(self):
        return {name: self.head(name) for name in ("mARScom", *REPOS)}

    def new_pins(self):
        """A new commit of each repository, and the index that pins them."""
        pins = {}
        for name in (*REPOS, "mARScom"):
            work = os.path.join(self.t, "work", name)
            self.put(f"work/{name}/new", "new\n")
            if name == "mARScom":
                self.put("work/mARScom/station-pins.txt", "".join(f"{r} {pins[r]}\n" for r in REPOS))
            self.git("-C", work, "add", "--", ".")
            self.git("-C", work, "commit", "-q", "-m", "invented new")
            self.git("-C", work, "push", "-q", os.path.join(self.origins, name + ".git"), "HEAD:main")
            pins[name] = self.git("-C", work, "rev-parse", "HEAD")
        return pins

    def update(self, extra="", ref="main"):
        main = sh_text("install.sh").partition("\n# ---- Run ----\n")[2]
        flow = main[main.index("\nfor n in {1..9}; do"):]
        return self.run_install(flow, extra=self.STAGES + (f"export MARSCOM_INDEX_REF={ref}\n" if ref else "") + extra)

    def assert_not_moved(self, code, out):
        self.assertEqual(code, 1, out)
        self.assertIn(BROKE, out)
        self.assertEqual(self.heads(), self.old, out)
        self.assertEqual(self.web(), "old\n")

    def test_a_run_with_no_station_files_does_not_read_them(self):
        """A repeated installation has no --station-files: nothing asks for a folder of values that is not there."""
        self.new_pins()
        code, out = self.update(extra=r'''
VALUES=
station_py() { echo "station_py $2" >>"$T/heads"; echo "  the station values are not a directory"; return 2; }
''')
        self.assertEqual(code, 0, out)
        self.assertNotIn("not a directory", out)

    def test_a_source_download_breaks(self):
        self.new_pins()
        code, out = self.update(extra=r'''
git() {
    [[ " $* " == *" fetch "*mARScom-link.git* ]] || { command git "$@"; return; }
    echo "fatal: unable to access 'x': Could not resolve host: x" >&2
    return 128
}
''')
        self.assert_not_moved(code, out)

    def test_the_npm_download_breaks(self):
        self.new_pins()
        self.registry.reset = -1
        code, out = self.update()
        self.assert_not_moved(code, out)

    def test_a_package_download_breaks(self):
        self.new_pins()
        code, out = self.update(extra=r'''
installed() { [[ $1 != chrony ]]; }
sudo() { case " $* " in *" --download-only "*) echo "E: x  Temporary failure resolving 'x'"; return 100 ;; esac; }
''')
        self.assert_not_moved(code, out)

    def test_an_update_takes_nothing_from_the_network_after_its_download(self):
        pins = self.new_pins()
        code, out = self.update(extra=r'''
eval "real_$(declare -f work_3)"
work_3() { mv "$T/origins" "$T/origins.gone"; real_work_3; }
''')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.heads(), pins, out)
        self.assertEqual(self.web(), "new\n")
        self.assertEqual(self.registry.requests, 1, out)

    # The fetches from the origins, one line each in $T/fetches.
    FETCHES = r'''
git() { [[ " $* " != *" fetch "*"$T/origins"* ]] || echo "$*" >>"$T/fetches"; command git "$@"; }
'''

    def fetches(self):
        path = os.path.join(self.t, "fetches")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return f.read().splitlines()

    def test_a_run_with_the_pins_it_has_takes_nothing_from_the_network(self):
        code, out = self.update(ref="", extra=self.FETCHES)
        self.assertEqual(code, 0, out)
        self.assertEqual((self.fetches(), self.registry.requests), ([], 0), out)
        self.assertNotIn("Update: download", out)

    def test_the_same_index_again_is_one_fetch(self):
        code, out = self.update(extra=self.FETCHES)
        self.assertEqual(code, 0, out)
        self.assertEqual((len(self.fetches()), self.registry.requests), (1, 0), out)


class Version(Base):
    """The installer's folder and the version list must be of one version (issue #170). The main lines of
    install.sh run with stand-ins for the stages other than 3, so "no stage ran" means nothing was changed."""

    FILES = {"tools/gale_rx.py": "one\n", "plans/p.txt": "p\n", "integration/tools/health_sample.py": "h\n",
             "tools/harness_targets.json": "{}\n", "docs/d.md": "d\n", "tests/t.py": "t\n"}
    MAIN_STUBS = r'''
stage() { echo "$1" >>"$T/stages"; case $1 in 3) check_3 || work_3 ;; esac; }
finish() { :; }
screen_plan() { :; }
'''

    def setUp(self):
        super().setUp()
        work = os.path.join(self.t, "work/mARScom-station")
        files = dict(self.FILES, **{"scripts/install_fresh.sh": sh_text("install_fresh.sh")})
        self.a = self.origin("mARScom-station", files)
        self.b = self.commit("mARScom-station", {"tools/gale_rx.py": "two\n"})
        self.work = work
        pins = self.git("-C", os.path.join(self.origins, "mARScom.git"), "show", "main:station-pins.txt") + "\n"
        self.pins = pins
        self.index_a = self.commit("mARScom", {"station-pins.txt": pins + f"mARScom-station {self.a}\n",
                                               "station-files.txt": "harness x tools/harness_targets.json\n"})
        self.index_b = self.commit("mARScom", {"station-pins.txt": pins + f"mARScom-station {self.b}\n"})
        self.checkout = os.path.join(self.t, "checkout")

    def commit(self, name, files):
        work = os.path.join(self.t, "work", name)
        for rel, text in files.items():
            self.put(f"work/{name}/{rel}", text)
        self.git("-C", work, "add", "--", *files)
        self.git("-C", work, "commit", "-q", "-m", "invented")
        self.git("-C", work, "push", "-q", os.path.join(self.origins, name + ".git"), "HEAD:main")
        return self.git("-C", work, "rev-parse", "HEAD")

    def folder(self, commit):
        """The installer's folder: a clone of the station repository at COMMIT."""
        shutil.rmtree(self.checkout)
        self.git("clone", "-q", os.path.join(self.origins, "mARScom-station.git"), self.checkout)
        self.git("-C", self.checkout, "checkout", "-q", "--detach", commit)

    def installed(self, index):
        """An installation whose version list is that of INDEX."""
        self.install_old()
        src = os.path.join(self.base, "src/mARScom")
        shutil.rmtree(os.path.join(self.base, "src"))
        self.git("clone", "-q", os.path.join(self.origins, "mARScom.git"), src)
        self.git("-C", src, "checkout", "-q", "--detach", index)
        return self.snapshot()

    def start(self, *argv, ref="", extra=""):
        main = sh_text("install.sh").partition("\n# ---- Run ----\n")[2]
        self.put("stages", "")
        export = f"export MARSCOM_INDEX_REF={ref}\nINDEX_GIVEN={ref}\n" if ref else ""
        gate = "\n((FRESH)) || version_gate"
        main = main.replace(gate, "\n" + self.MAIN_STUBS + export + extra + gate)
        code, out = self.run_install(main, argv=argv)
        with open(os.path.join(self.t, "stages"), encoding="utf-8") as f:
            return code, out, f.read().split()

    def listed(self):
        return self.git("-C", os.path.join(self.base, "src/mARScom"), "rev-parse", "HEAD")

    def assert_refused(self, got, folder, listed, before=None):
        code, out, stages = got
        self.assertEqual((code, stages), (2, []), out)
        self.assertIn("REFUSED: This folder and the version list are not of the same version.\n  Nothing was changed.", out)
        # A command, and a line that ends in a folder's name, stay whole.
        long = [x for x in out.splitlines() if len(x) > 80 and self.t not in x and not x.lstrip().startswith(
            ("export ", "git ", "cd ", "MARSCOM_INDEX_REF=", "scripts/"))]
        self.assertEqual(long, [], out)
        self.assertIn(f"version {folder[:12]} of mARScom-station: {self.checkout}", out)
        self.assertIn(f"The version list names version {listed[:12]}.", out)
        if before is not None:
            self.assertEqual(self.snapshot(), before, out)

    def test_the_forgotten_line_is_refused_and_names_the_line(self):
        before = self.installed(self.index_a)
        self.folder(self.b)
        got = self.start()
        self.assert_refused(got, self.b, self.a, before)
        self.assertEqual(self.listed(), self.index_a)
        self.assertIn(f"To install the version of this folder, type:\n  cd {self.checkout}\n"
                      f"  export MARSCOM_INDEX_REF={self.index_b}\n  scripts/install.sh\n", got[1])
        self.assertIn(f"To install the version that the list names, type:\n  cd {self.checkout}\n  git fetch\n"
                      f"  git checkout {self.a[:12]}\n  scripts/install.sh\n", got[1])

    def test_a_folder_version_with_no_index_version_gets_a_placeholder(self):
        self.installed(self.index_a)
        self.folder(self.b)
        self.commit("mARScom-station", {"tools/gale_rx.py": "three\n"})
        self.folder(self.commit("mARScom-station", {"tools/gale_rx.py": "four\n"}))
        code, out, _ = self.start()
        self.assertEqual(code, 2, out)
        self.assertIn("in place of INDEX_VERSION:", out)
        self.assertIn("  export MARSCOM_INDEX_REF=INDEX_VERSION\n", out)

    def test_the_command_of_the_guided_setup_is_named(self):
        self.installed(self.index_a)
        self.folder(self.b)
        _, out, _ = self.start(extra="MARSCOM_GUIDED_RUN='scripts/install.sh --guided '\n")
        self.assertIn(f"  export MARSCOM_INDEX_REF={self.index_b}\n  scripts/install.sh --guided\n", out)

    def test_a_correct_update_goes_on(self):
        self.installed(self.index_a)
        self.folder(self.b)
        code, out, stages = self.start(ref=self.index_b)
        self.assertEqual(code, 0, out)
        self.assertEqual(stages, [str(n) for n in range(10)], out)
        self.assertEqual(self.listed(), self.index_b)
        self.assertNotIn("Version:", out)
        self.assertFalse(os.path.exists(os.path.join(self.state, "version-check")))

    def test_a_line_with_no_checkout_is_refused(self):
        before = self.installed(self.index_a)
        self.folder(self.a)
        got = self.start(ref=self.index_b)
        self.assert_refused(got, self.a, self.b, before)
        self.assertIn(f"  git fetch\n  git checkout {self.b[:12]}\n  export MARSCOM_INDEX_REF={self.index_b}\n", got[1])
        self.assertNotIn("To install the version of this folder", got[1])

    def test_a_first_installation_goes_on(self):
        self.folder(self.b)
        code, out, stages = self.start()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(stages), 10, out)
        self.assertEqual(self.listed(), self.index_b)

    def test_a_first_installation_of_another_version_is_refused_before_any_change(self):
        self.folder(self.a)
        got = self.start()
        self.assert_refused(got, self.a, self.b)
        self.assertFalse(os.path.exists(os.path.join(self.base, "src")))
        self.assertIn(f"  export MARSCOM_INDEX_REF={self.index_a}\n", got[1])

    def test_a_clone_of_the_main_line_with_the_same_files_goes_on(self):
        merge = self.commit("mARScom-station", {"docs/d.md": "more\n", "tests/t.py": "more\n",
                                                "tools/harness_targets.json": "[]\n"})
        self.folder(merge)
        code, out, stages = self.start()
        self.assertEqual(code, 0, out)
        self.assertIn(f"this folder is version {merge[:12]}. The version list names version {self.b[:12]}", out)
        self.assertIn("The files that the installer uses are the same. The run goes on.", out)

    def test_each_file_that_the_installer_uses_counts(self):
        for rel in ("tools/gale_rx.py", "plans/p.txt", "integration/tools/health_sample.py",
                    "scripts/install_fresh.sh"):
            with self.subTest(rel=rel):
                self.folder(self.commit("mARScom-station", {rel: "# changed\n"}))
                code, out, stages = self.start()
                self.assertEqual((code, stages), (2, []), out)
                self.commit("mARScom-station", {rel: self.git("-C", self.work, "show", f"{self.b}:{rel}") + "\n"})

    def test_a_script_alone_has_no_version_and_says_so(self):
        os.remove(os.path.join(self.checkout, "tools/gale_rx.py"))
        self.commit("mARScom", {"station-pins.txt": self.pins + f"mARScom-station {self.a}\n"})
        code, out, stages = self.start()
        self.assertEqual(code, 0, out)
        self.assertIn("this script is alone, with no mARScom-station folder, so it has no version of its own.", out)
        self.assertEqual(self.git("-C", os.path.join(self.base, "src/mARScom-station"), "rev-parse", "HEAD"), self.a)

    def assembled(self):
        """A tree put together from the station files of version A: its commit is not in the station repository."""
        shutil.rmtree(self.checkout)
        for rel, text in dict(self.FILES, **{"scripts/install_fresh.sh": sh_text("install_fresh.sh"),
                                             "tools/of_another_repository.py": "x\n"}).items():
            self.put("checkout/" + rel, text)

    def test_an_assembled_tree_is_compared_by_its_files(self):
        self.assembled()
        self.git("init", "-q", self.checkout)
        self.git("-C", self.checkout, "add", "--", "tools")
        self.git("-C", self.checkout, "commit", "-q", "-m", "assembled")
        head = self.git("-C", self.checkout, "rev-parse", "HEAD")
        code, out, _ = self.start(ref=self.index_a)
        self.assertEqual(code, 0, out)
        self.assertIn(f"this folder is version {head[:12]}.", out)
        self.assertIn("The files that the installer uses are the same.", out)
        shutil.rmtree(os.path.join(self.base, "src"))
        code, out, stages = self.start(ref=self.index_b)
        self.assertEqual((code, stages), (2, []), out)
        self.assertIn("  git clone ", out)
        self.assertNotIn("git fetch", out)

    def test_a_folder_that_is_not_a_git_folder_says_so(self):
        self.assembled()
        code, out, _ = self.start(ref=self.index_a)
        self.assertEqual(code, 0, out)
        self.assertIn("this folder is a folder with no version (it is not a git folder).", out)
        shutil.rmtree(os.path.join(self.base, "src"))
        code, out, stages = self.start(ref=self.index_b)
        self.assertEqual((code, stages), (2, []), out)
        self.assertIn(f"  git checkout {self.b[:12]}\n", out)
        self.assertNotIn("INDEX_VERSION", out)

    def test_with_no_git_the_folder_is_compared_after_stage_3(self):
        self.folder(self.a)
        code, out, stages = self.start(extra='''
command() { [[ "$*" != "-v git" ]] && builtin command "$@"; }
''')
        self.assertEqual((code, stages), (2, ["0", "1", "2", "3"]), out)
        self.assertIn("git is not installed. This folder is compared with the version list after stage 3.", out)
        self.assertIn("The programs were not built.", out)

    def test_a_late_refusal_of_a_folder_with_no_version_gives_both_choices(self):
        """No .git and no git on the computer: the folder has no version, and the person has the index version."""
        self.assembled()
        code, out, stages = self.start(extra='''
command() { [[ "$*" != "-v git" ]] && builtin command "$@"; }
finish() { end_report "" 0; }
''')
        self.assertEqual((code, stages), (2, ["0", "1", "2", "3"]), out)
        self.assertIn("To install the version that the list names, type:", out)
        self.assertIn("  export MARSCOM_INDEX_REF=INDEX_VERSION\n", out)
        self.assertIn("The same command alone is refused again.", out)
        self.assertNotIn("Start the same command again", out)

    def test_a_dry_run_says_it_and_changes_nothing(self):
        before = self.installed(self.index_a)
        self.folder(self.b)
        code, out, _ = self.start(extra="DRY=1\n")
        self.assertEqual(code, 0, out)
        self.assertIn(f"A run stops here: this folder is version {self.b[:12]}", out)
        self.assertNotIn("REFUSED", out)
        self.assertEqual(self.snapshot(), before)

    def test_the_stages_that_take_nothing_of_the_folder_are_not_compared(self):
        self.installed(self.index_a)
        self.folder(self.b)
        code, out, stages = self.start("--stage", "1")
        self.assertEqual((code, stages), (0, ["0", "1"]), out)
        code, out, stages = self.start("--to", "2")
        self.assertEqual((code, stages), (0, ["0", "1", "2"]), out)
        # A later stage uses the installed list, whatever MARSCOM_INDEX_REF says.
        self.assert_refused(self.start("--stage", "8", ref=self.index_b), self.b, self.a)

    def test_a_list_that_cannot_be_read_stops_before_any_change(self):
        before = self.installed(self.index_a)
        self.folder(self.b)
        code, out, stages = self.start(ref=self.index_b, extra="GIT_BASE=http://127.0.0.1:1\n")
        self.assertEqual((code, stages), (1, []), out)
        self.assertIn(BROKE, out)
        self.assertEqual(self.snapshot(), before)

    def test_a_fresh_run_is_refused_before_any_change(self):
        before = self.installed(self.index_a)
        self.folder(self.a)
        code, out = self.run_install("fresh_pins; echo GOES ON", fresh=True)
        self.assertEqual(code, 2, out)
        self.assertNotIn("GOES ON", out)
        self.assertIn(f"The version list names version {self.b[:12]}.", out)
        self.assertEqual(self.snapshot(), before)
        self.folder(self.b)
        code, out = self.run_install("fresh_pins; echo GOES ON", fresh=True)
        self.assertEqual((code, "GOES ON" in out), (0, True), out)

    def test_verify_names_the_cause(self):
        self.installed(self.index_a)
        self.put("home/.local/state/marscom-install/installed.record", "same\n")
        stubs = "not_in_use() { :; }; installed_record() { echo same; }\n"
        cause = os.path.join(self.state, "version.cause")
        self.folder(self.b)
        code, out = self.run_install("verify", extra=stubs)
        self.assertEqual(code, 1, out)
        said = (f"The versions do not agree. This folder is version {self.b[:12]}.\n"
                f"The installed version list names version {self.a[:12]}.")
        self.assertIn(said, out)
        self.assertEqual([ln for ln in out.split("\n") if len(ln) > 80], [])
        with open(cause, encoding="utf-8") as f:
            self.assertIn(said, f.read())
        self.assertIn("Verify: FAILED. The cause is above.", out)
        self.assertNotIn("match the record", out)  # one result
        self.folder(self.a)
        code, out = self.run_install("verify", extra=stubs)
        self.assertEqual((code, os.path.exists(cause)), (0, False), out)


class Retry(Base):
    def test_a_try_that_fails_and_one_that_does_not(self):
        self.registry.reset = 1
        code, out = self.stage_5()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tries(), ["1", "2"])
        self.assertEqual(self.web(), "new\n")

    def test_all_tries_fail(self):
        self.registry.reset = -1
        code, out = self.stage_5()
        self.assertEqual(code, 1, out)
        self.assertIn(f"STOP: {BROKE} The download of the npm packages did not finish. "
                      "You can start the setup again.", out)
        self.assertNotIn(KEPT, out)
        self.assertEqual(self.tries(), [str(n) for n in range(1, 7)])

    def test_a_hash_fault_is_not_tried_again(self):
        self.registry.body = self.registry.body + b"changed"
        code, out = self.stage_5()
        self.assertEqual(code, 1, out)
        self.assertIn("This is not a network failure.", out)
        self.assertNotIn(BROKE, out)
        self.assertEqual(self.tries(), ["1"])

    def test_a_bad_lock_file_is_not_tried_again(self):
        code, out = self.run_install('mkdir -p "$T/bad" && echo "{}" >"$T/bad/package.json" && npm_ci "$T/bad"')
        self.assertEqual(code, 1, out)
        self.assertIn("This is not a network failure.", out)
        self.assertEqual(self.tries(), ["1"])


# git: the first $T/fail fetches end as a fetch with no line does.
GIT_FAILS = r'''
git() {
    local n
    if [[ " $* " == *" fetch "* && -f $T/fail ]] && n=$(<"$T/fail") && ((n)); then
        echo $((n - 1)) >"$T/fail"
        echo "fatal: unable to access 'x': Could not resolve host: x" >&2
        return 128
    fi
    command git "$@"
}
'''
# apt-get: a call is one line in $T/calls. LOST names the step that loses the line, $T/fail how many times.
APT = r'''
missing_packages() { echo invented; }
sudo() {
    local step=install n
    case " $* " in *" update "*) step=update ;; *" --download-only "*) step=download ;; esac
    echo "$step" >>"$T/calls"
    [[ $step == "$LOST" ]] && n=$(<"$T/fail") && ((n)) || return 0
    echo $((n - 1)) >"$T/fail"
    echo "Err: http://x x  Temporary failure resolving 'x'"
    [[ $step == update ]] || return 100
}
'''


class Breaks(Base):
    """A line that breaks in the other downloads of a normal install."""

    def lose(self, times):
        self.put("fail", f"{times}\n")

    def calls(self):
        with open(os.path.join(self.t, "calls"), encoding="utf-8") as f:
            return f.read().split()

    def test_the_line_comes_back_during_the_index_download(self):
        self.lose(2)
        code, out = self.run_install("work_3", extra=GIT_FAILS)
        self.assertEqual(code, 0, out)
        self.assertIn("The download of the sources of mARScom failed. The next try starts in 20 seconds.", out)

    def test_the_line_stays_away_during_the_index_download(self):
        self.lose(6)
        code, out = self.run_install("work_3", extra=GIT_FAILS)
        self.assertEqual(code, 1, out)
        self.assertIn(f"STOP: {BROKE} The download of the sources of mARScom did not finish. "
                      "You can start the setup again.", out)

    def test_a_download_that_sends_nothing_ends(self):
        server = socket.socket()
        self.addCleanup(server.close)
        server.bind(("127.0.0.1", 0))
        server.listen(8)  # the connection opens, and nothing is ever sent
        code, out = self.run_install("work_3", extra=f"GIT_BASE=http://127.0.0.1:{server.getsockname()[1]}\n"
                                     'echo "limit $GIT_HTTP_LOW_SPEED_LIMIT time $GIT_HTTP_LOW_SPEED_TIME"\n'
                                     "export GIT_HTTP_LOW_SPEED_TIME=2")
        self.assertIn("limit 1000 time 60", out)
        self.assertEqual(code, 1, out)
        self.assertIn(BROKE, out)

    def tries_of_a_source(self, lasts):
        """The tries of one source whose every try lasts LASTS seconds and ends as a network failure."""
        code, out = self.run_install("work_3", extra=r'''
git() {
    [[ " $* " == *" fetch "*mARScom-apps.git* ]] || { command git "$@"; return; }
    echo try >>"$T/calls"
    SECONDS=$((SECONDS + LASTS))
    echo "fatal: unable to access 'x': Failed to connect to x port 443" >&2
    return 128
}
''' + f"LASTS={lasts}")
        self.assertEqual(code, 1, out)
        self.assertIn(f"STOP: {BROKE} The download of the sources of mARScom-apps did not finish.", out)
        return len(self.calls())

    def test_a_stalled_source_has_three_tries(self):
        self.assertEqual(self.tries_of_a_source(134), 3)

    def test_a_source_that_fails_at_once_has_six_tries(self):
        self.assertEqual(self.tries_of_a_source(0), 6)

    def test_apt_does_not_wait_or_retry_by_itself(self):
        code, out = self.run_install("work_2", extra="LOST=none" + APT.replace('echo "$step"', 'echo "$*"'))
        self.assertEqual(code, 0, out)
        with open(os.path.join(self.t, "calls"), encoding="utf-8") as f:
            downloads = [line for line in f if " update" in line or "--download-only" in line]
        self.assertEqual(len(downloads), 2, downloads)
        for line in downloads:
            for setting in ("Acquire::Retries=0", "Acquire::http::Timeout=30", "Acquire::https::Timeout=30"):
                self.assertIn(setting, line)

    def test_a_package_download_that_breaks_installs_nothing(self):
        self.lose(6)
        code, out = self.run_install("work_2", extra="LOST=download" + APT)
        self.assertEqual(code, 1, out)
        self.assertIn(f"STOP: {BROKE} The download of the packages did not finish.", out)
        self.assertNotIn("install", self.calls())

    def test_the_line_comes_back_during_the_package_download(self):
        self.lose(1)
        code, out = self.run_install("work_2", extra="LOST=download" + APT)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls(), ["update", "download", "update", "download", "install"])

    def test_the_line_comes_back_during_the_package_lists(self):
        self.lose(1)  # "apt-get update" exits 0 with no line
        code, out = self.run_install("work_2", extra="LOST=update" + APT)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls(), ["update", "update", "download", "install"])

    def test_one_dead_package_source_does_not_stop_the_run(self):
        self.lose(9)
        code, out = self.run_install("work_2", extra="LOST=update" + APT)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls(), ["update"] * 3 + ["download", "install"])

    def tries_of_npm(self, lasts):
        """The tries of the npm packages when every try lasts LASTS seconds and ends as a network failure."""
        code, out = self.run_install('download_try() { echo "$*" >>"$T/calls"; SECONDS=$((SECONDS + LASTS)); '
                                     'DOWNLOAD_OUT="npm ERR! code ERR_SOCKET_TIMEOUT"; return 1; }; npm_ci "$T/x"',
                                     extra=f"LASTS={lasts}")
        self.assertEqual(code, 1, out)
        self.assertIn(f"STOP: {BROKE} The download of the npm packages did not finish.", out)
        calls = self.calls()
        for setting in ("--maxsockets=3", "--fetch-retries=0"):
            self.assertEqual(calls.count(setting), calls.count("ci"))
        return calls.count("ci")

    def test_a_stalled_npm_download_has_three_tries(self):
        self.assertEqual(self.tries_of_npm(236), 3)

    def test_an_npm_download_that_fails_soon_has_six_tries(self):
        self.assertEqual(self.tries_of_npm(16), 6)

    def test_the_version_list_of_a_fresh_run(self):
        self.lose(9)
        code, out = self.run_install("fresh_pins", fresh=True, extra=GIT_FAILS)
        self.assertEqual(code, 2, out)
        self.assertIn(f"REFUSED: {BROKE} The download of the version list did not finish. "
                      "You can start the setup again. Nothing was changed.", out)


if __name__ == "__main__":
    unittest.main()
