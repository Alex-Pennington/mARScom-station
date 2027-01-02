#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""mARScom-station#144: the repaired parts of the guided setup and the installer's values step, on the real core.

  GALE_REHEARSE_CORE=/path/to/appliance-core python3 -I tests/test_setup_144.py -v
  (a single test: add the class and test name, for example  Hyphen.test_...)

What runs for real: scripts/guided_setup.py main() (the operator's guided setup, typed answers on its own Screen),
scripts/station_values.py core() and main() ("not-in-use"), and the message core (appliance-core --loopback-pair, two
practice stations in one process with a simulated modem and air between them; nothing goes on the air). The setup
asks the core on a free TCP port through sv.api; no answer of the core is made up and no function that asks it is
replaced. Before each case the station call is applied to the core as Station Setup does (sv.core).

What is not real, by name (limits for the auditor):
- the folders (values, state, ETC, GALE_DIR) are temporary ones, so that nothing of a station is read or written;
- the devices of the computer: the guided setup is given an empty fake root (no serial port, no sound card), as
  tests/test_guided_setup.py gives it. It stands for "a computer with no radio plugged in", the computer of the first
  clean run of the issue;
- systemctl and the controller's socket are given to the setup as functions that say "no unit" and "no answer": this
  host is no installed station. A verb other than `show` is a failure, so no service is started or stopped;
- the installer (scripts/install.sh) is given as a function that fails the test if it is called: no case reaches it;
- the radio tool is named (radio_install.py), as tests/test_guided_setup.py names it; no case runs it.
The text of the screen is read as text only where the script gives no tag or API field: the issue's own fault is a
text on the screen. No screen word is copied from the issue; the words matched are those of scripts/guided_setup.py
and scripts/station_values.py at the tip.

Without GALE_REHEARSE_CORE the core cases are skipped when a person runs them, and fail under the harness
(HARNESS_UNIT_DIR): a step that cannot run is a failure. The class Docs needs no core.
"""
import contextlib
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tools")]
import guided_setup as gs  # noqa: E402
import radio_install as ri  # noqa: E402
import station_values as sv  # noqa: E402

CALL = "TESTA"                                   # the call of station A of the core's practice pair
SERVICE = ["1", "1", "Y", "testa", "0x0000101"]  # the answers of tests/test_guided_setup.py: ARS, off, Y, address, node


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def core_binary():
    path = os.environ.get("GALE_REHEARSE_CORE")
    if path and os.access(path, os.X_OK):
        return str(Path(path).resolve())
    if os.environ.get("HARNESS_UNIT_DIR"):
        raise AssertionError("GALE_REHEARSE_CORE names no built appliance-core: this step cannot run")
    raise unittest.SkipTest("set GALE_REHEARSE_CORE to a built appliance-core")


def no_unit(verb, *names, root=False):
    """systemctl of this host is not asked: every unit is 'not found', and nothing is started, stopped or enabled."""
    if verb != "show":
        raise AssertionError(f"the setup changed a unit: {verb} {names}")
    return 0, "LoadState=not-found\nActiveState=inactive\n"


def no_controller(path):
    raise ConnectionRefusedError


def no_install(argv):
    raise AssertionError(f"the installer was started: {argv}")


class RealCore(unittest.TestCase):
    """A real appliance-core in its practice mode, a temporary station, and the call applied to it."""

    def setUp(self):
        binary = core_binary()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for sub in ("state", "db", "gale", "etc", "guided", "fake/dev/serial/by-id", "fake/home/member"):
            (self.home / sub).mkdir(parents=True)
        self.state = self.home / "state"
        port = free_port()
        for edit in (patch.multiple(sv, GALE_DIR=str(self.home / "gale"), CONF=str(self.home / "appliance.conf"),
                                    ETC=str(self.home / "etc"), API_PORT=port),
                     patch.object(gs, "INSTALL", "/nonexistent/no-installer-in-tests.sh"),
                     patch.object(gs, "UDEV_RULES", (str(self.home / "rules.d"),)),
                     patch.object(gs, "ENG_MARKER", str(self.home / "eng"))):
            edit.start()
            self.addCleanup(edit.stop)
        cmd = [binary, "--db-dir", str(self.home / "db"), "--api-port", str(port), "--web-port", str(free_port()),
               "--loopback-pair", f"{CALL},TESTB", "--loopback-bps", "0", "--gale-dir", str(self.home / "gale"),
               "--services-dir", str(ROOT / "plans/services"), "--services-unlocked"]
        self.core = subprocess.Popen(cmd, cwd=self.home, env={**os.environ, "HOME": str(self.home)},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_core)
        for _ in range(100):
            self.assertIsNone(self.core.poll(), "the test core stopped")
            try:
                sv.api({"cmd": "setup_status"})
                break
            except (OSError, sv.Refused):
                time.sleep(0.1)
        else:
            self.fail("the test core did not start")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sv.core({"appliance.conf": f"station = {CALL}\n"}, str(self.state)), 0)
        status = sv.api({"cmd": "setup_status"})
        self.assertEqual((status.get("setup_needed"), str(status.get("call")).upper()), (False, CALL), status)

    def stop_core(self):
        self.core.terminate()
        try:
            self.core.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.core.kill()
            self.core.wait()


class Guided(RealCore):
    """scripts/guided_setup.py main(), the first run on a computer with no radio, against the real core."""

    def play(self, *answers):
        """(exit code, text of the screen as one line of words, the files of the values folder by name).
        No answer left is a stop (exit 3), as in the guided setup itself."""
        left, shown = list(answers), []

        def read(prompt):
            shown.append(prompt)
            if not left:
                raise EOFError
            return left.pop(0)

        system = ri.System(str(self.home / "fake"), lambda path: {})
        with patch.object(gs, "WIDTH", 10_000, create=True):  # create: the name is absent before the repairs
            code = gs.main(["--dir", str(self.home / "guided")], gs.Screen(read, shown.append), install=no_install,
                           system=system, check=lambda argv: self.fail("the radio check was started"),
                           tool=lambda: "radio_install.py", systemctl=no_unit, ask=no_controller,
                           installed=lambda: "{}", key_conf=lambda: "", core=sv.api, state=str(self.home))
        files = {p.name: p.read_text(encoding="utf-8") for p in (self.home / "guided").iterdir() if p.is_file()}
        return code, "\n".join(shown), files

    def book_names(self, files):
        return [r["name"] for r in gs.book_rows(files)]

    def test_a_call_with_a_hyphen_is_refused_before_it_is_saved(self):
        """Issue, comment of 29 Dec: TEST-B for a service that runs ARQ showed "Saved." and then "cannot have a node
        address", and the row stayed. Repair 5ed5382 (scripts/guided_setup.py add_station(): can_have_node() before
        save_book()). The screen between the question of the address and the refusal must not say "Saved.", and the
        book must hold only the second, good address."""
        number = str(len(ri.load_models()) + 1)  # "No transmitter"
        code, text, files = self.play(*SERVICE, number, "One", "test-b", "Four", "testb", "", "")
        self.assertEqual(code, 3, text)  # the answers end at the list of values: a stop, as no answer is left
        flat = " ".join(text.split())
        refusal = flat.index("TEST-B cannot have a node address")
        asked = flat.rindex("Type its address in the service", 0, refusal)
        self.assertNotIn("Saved.", flat[asked:refusal])
        self.assertIn("Nothing was saved. Add the station again.", flat[refusal:])
        self.assertEqual([r["call"] for r in gs.book_rows(files)], ["TESTB"])
        self.assertNotIn("TEST-B", files.get("book.csv", ""))

    def test_go_back_at_the_radio_question_asks_it_again_and_no_number_becomes_a_name(self):
        """Issue, comment of 29 Dec: on a first run "Go back" at the radio question went on to the address book and
        left the radio empty; a 9 typed for "No transmitter" then became a station name. Repair 5ed5382
        (scripts/guided_setup.py radio(): `except Leave: ... return self.radio()`). Here the computer has no radio
        plugged in, so the radio's control port is not found and the person selects "Go back"; then the radio question
        comes again and the person types the number of "No transmitter"."""
        models = ri.load_models()
        radio = str(1 + [m["radio"] for m in models].index("ft897d"))
        number = str(len(models) + 1)
        code, text, files = self.play(*SERVICE, radio, "2", number, "Four", "testb", "", "")
        self.assertEqual(code, 3, text)
        flat = " ".join(text.split())
        self.assertIn("The radio values are not changed.", flat)
        # The radio question is asked again, and only then the address book.
        self.assertGreaterEqual(flat.count("Select your radio."), 2, "Go back: the radio question is not asked again")
        first = flat.index("Select your radio.")
        again = flat.index("Select your radio.", first + 1)
        self.assertLess(again, flat.index("ADDRESS BOOK"))
        self.assertIn("radios.json", files)
        self.assertIn("The files name no transmitter.", flat)
        self.assertEqual(self.book_names(files), ["Four"])
        self.assertNotIn(number, self.book_names(files))


class Calls(RealCore):
    """scripts/station_values.py core() and "not-in-use", against the real core."""

    def test_not_in_use_lines_are_within_80_columns(self):
        """Issue, comment of 29 Dec: lines over 80 columns. Repair 4eca95b (scripts/station_values.py main(): the lines of
        "not-in-use" are wrapped at 80 columns). The station keeps the call TESTA; the files name TESTZ; the real core
        answers. This test proves only the width of the lines of "not-in-use". It does NOT prove that the text for a
        changed call is explained one time: 02d5062 put the old words back (core() and call_is_kept()), see notes-144."""
        with contextlib.redirect_stdout(io.StringIO()):
            sv.core({"appliance.conf": "station = TESTZ\n"}, str(self.state))
        later = io.StringIO()
        with contextlib.redirect_stdout(later):
            self.assertEqual(sv.main(["not-in-use", str(self.state)]), 1)
        lines = later.getvalue().split("\n")
        self.assertTrue(later.getvalue().strip(), "not-in-use printed nothing, so no width was measured")
        self.assertEqual([ln for ln in lines if len(ln) > 80], [])


class Docs(unittest.TestCase):
    """The README and the installation guide name the way in (issue, "Texts that a new operator does not understand").
    Repairs: README 6803ce8 (names the guided setup; 915a130 made the command `--guided`), guide 915a130. No core is involved: the two files are read as they are."""

    def test_the_readme_names_the_installer_and_the_guided_setup(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("scripts/install.sh --guided", readme)
        self.assertIn("starts guided setup after installation", readme)

    def test_the_guide_has_a_download_step_before_the_installer(self):
        lines = (ROOT / "docs/install-from-scratch.md").read_text(encoding="utf-8").splitlines()
        first = next(i for i, ln in enumerate(lines) if ln.startswith("git clone "))
        self.assertLess(first, 20)
        self.assertTrue(any(ln.startswith("scripts/install.sh") for ln in lines[first + 1:first + 6]))


if __name__ == "__main__":
    unittest.main()
