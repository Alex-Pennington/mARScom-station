#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""mARScom-station#182: the check of a station with no transmitter says that the station only receives.

  GALE_REHEARSE_CORE=/path/to/appliance-core python3 -I tests/test_no_transmitter_check.py

What runs for real: scripts/station_setup.py main() with the argument --check (the operator's check), station_review
and station_values, and the message core (appliance-core) that they ask through sv.api on a TCP port. The core takes
the station call and releases radio silence (EMCON) by its own API, as tools/emcon_start.py does for a stand; the check
then reads the core's answers. The core runs in its own practice mode, --loopback-pair (the mode that tools/agent_walk.py t1 starts first, and
docs/quick-start.md of the core names "practice stations"): two stations in one process with a simulated modem and air
between them, and nothing goes on the air. Station A answers on the API port. It runs in a temporary folder, on a free
port. LIMIT for the auditor: the modem is the core's own simulated link, not the modem program (m110 / greybeard-ale);
--check asks the core's API only, and reaches no modem.

What is not real, by name: the folders (sv.ETC, the values folder, the state folder and the file of the confirmation
are temporary ones, so that nothing of a station is read or written); and the three questions of problems() that ask
the service manager and the installer (systemctl is-active, install.sh --verify), which answer yes through its `run`
argument, because this host is not an installed station. The core answers for itself.

Without GALE_REHEARSE_CORE the test is skipped when a person runs it, and fails under the harness (HARNESS_UNIT_DIR):
a step that cannot run is a failure.
"""
import contextlib
import functools
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tools")]
import emcon_start  # noqa: E402
import station_review as review  # noqa: E402
import station_setup as op  # noqa: E402

gs, sv = op.gs, op.sv

# The line that the check prints, in scripts/station_setup.py problems(), when radio silence is off. The script gives
# this as text only: there is no tag, key or API field for it. Matched with the words wrapped by gs.wrap joined again.
RECEIVES_ONLY = "Radio silence (EMCON) is off. This station receives only: it has no transmitter."
CAN_SEND = "The station can send."
TRANSMITTER = {"radios": [{"radio": "FT897", "driver": "yaesu", "driver_file": "ft897.json", "transmit": True,
                           "cat_port": "/dev/serial/by-id/usb-X-if00-port0",
                           "ptt_port": "/dev/serial/by-id/usb-X-if01-port0", "ptt": "rts"}]}
NO_TRANSMITTER = {"radios": []}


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


class NoTransmitter(unittest.TestCase):
    def setUp(self):
        binary = core_binary()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for sub in ("state", "db", "gale", "etc", "values"):
            (self.home / sub).mkdir()
        # The core refuses a service table that is writable by others than its owner (a checkout made with umask 002
        # has group-writable files): the same tables, copied here with mode 0644.
        shutil.copytree(ROOT / "plans/services", self.home / "services")
        for table in (self.home / "services").iterdir():
            table.chmod(0o644)
        self.state, self.etc = self.home / "state", self.home / "etc"
        port = free_port()
        for edit in (patch.multiple(sv, GALE_DIR=str(self.home / "gale"), CONF=str(self.home / "appliance.conf"),
                                    ETC=str(self.etc), API_PORT=port),
                     patch.multiple(op, VALUES=self.home / "values", STATE=self.state,
                                    CONFIRMATION=self.home / "confirmed", LAST_CHECK=self.home / "last"),
                     # problems() asks systemctl and install.sh --verify through run: this host is no installed station.
                     patch.object(op, "problems", functools.partial(op.problems, run=lambda args: True))):
            edit.start()
            self.addCleanup(edit.stop)
        cmd = [binary, "--db-dir", str(self.home / "db"), "--api-port", str(port), "--web-port", str(free_port()),
               "--loopback-pair", "TESTA,TESTB", "--loopback-bps", "0", "--gale-dir", str(self.home / "gale"),
               "--services-dir", str(self.home / "services"), "--services-unlocked"]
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
        # The station files, applied to the real core as Station Setup does; then radio silence off.
        files = {"appliance.conf": "station = TESTA\n"}
        (self.home / "values" / "appliance.conf").write_text(files["appliance.conf"])
        # Station Setup applies the built values (they hold the channel plan that the check compares with the core).
        built = sv.built(str(self.home / "values"))[0]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sv.core(built, str(self.state)), 0)
        emcon_start.release(sv.api, lambda line: None, "test")
        self.assertIs(sv.api({"cmd": "status"}).get("emcon"), False)
        sv.write_private(str(self.home / "confirmed"), sv.State.h(sv.built(str(self.home / "values"))[0]))

    def stop_core(self):
        self.core.terminate()
        try:
            self.core.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.core.kill()
            self.core.wait()

    def check(self):
        """scripts/station_setup.py --check: its exit code and what it prints, with the wrapped words joined."""
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(sys, "argv", ["station_setup.py", "--check"]):
            code = op.main()
        return code, " ".join(out.getvalue().split())

    def test_a_station_with_no_transmitter_is_said_to_only_receive(self):
        (self.etc / "radios.json").write_text(json.dumps(NO_TRANSMITTER))
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn(RECEIVES_ONLY, out)
        self.assertNotIn(CAN_SEND, out)

    def test_a_station_with_a_transmitter_is_said_to_send(self):
        """The control: the same check on the same core names a transmitter when one is installed."""
        (self.etc / "radios.json").write_text(json.dumps(TRANSMITTER))
        with patch.object(op, "missing_radio", return_value=False):  # no USB radio is plugged into this host
            code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("Radio silence (EMCON) is off. " + CAN_SEND, out)
        self.assertNotIn("receives only", out)


if __name__ == "__main__":
    unittest.main()
