#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the step 0 radio checks, read only: the 857Draws unit's identity read
(tools/radio_head.py, IDENT_PI_PROG and DrawsUnit.identify), the radio check (tools/radio_identify.py) and the SDR
overload check (tools/sdr_overload.py).

  PYTHONDONTWRITEBYTECODE=1 TMPDIR=<the worktree's .t> python3 -I tests/test_step0_radio.py

No radio, no Pi, no rigctld and no gale-rx are reached: a fake CAT driver, a fake ssh and a loopback fake rigctld.
"""
import fcntl
import io
import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import gale_rx  # noqa: E402
import radio_drivers  # noqa: E402
import radio_head  # noqa: E402
import radio_identify  # noqa: E402
import sdr_overload  # noqa: E402
import test_gale_rx as T  # noqa: E402

DIAL = 7_102_500  # a dial the fakes read back; never in any output
NO_DIAL = re.compile(r"\d{6,}")


class FakeRigctld:
    """Loopback rigctld: one request line per connection, answered in the Extended Response Protocol."""

    def __init__(self, answers):
        self.answers, self.lines = answers, []
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with c:
                buf = b""
                while True:
                    d = c.recv(256)
                    if not d:
                        break
                    buf += d
                self.lines.append(buf)
                c.sendall(self.answers.get(buf, b"RPRT -1\n"))

    def close(self):
        self.srv.close()


CAPS = (b"dump_caps:\nCaps dump for model: 1022\nModel name:\tFT-857\nMfg name:\tYaesu\n"
        b"Backend status:\tStable\nRPRT 0\n")
FREQ = b"get_freq:\nFrequency: %d\nRPRT 0\n" % DIAL
MODE = b"get_mode:\nMode: PKTUSB\nPassband: 3000\nRPRT 0\n"

# ssh as radio_head runs it; the Pi's station.env, rigctld port and transmit lock replaced by the test's.
FAKE_SSH = r'''#!/usr/bin/env python3
import os, sys
if os.environ.get("FAKE_SSH_FAIL"):
    sys.exit(int(os.environ["FAKE_SSH_FAIL"]))
remote = sys.argv[-1]
remote = remote.replace("4532", os.environ["FAKE_RIGCTLD_PORT"]).replace("/run/lock/draws-tx.lock", os.environ["FAKE_LOCK"])
remote = remote.replace("/etc/draws-station/station.env", os.environ["FAKE_STATION_ENV"])
remote = remote.replace("/usr/bin/python3", sys.executable)
os.execvp("sh", ["sh", "-c", remote])
'''


class UnitIdentify(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="step0-")
        self.addCleanup(shutil.rmtree, self.d)
        self.ssh = os.path.join(self.d, "ssh")
        with open(self.ssh, "w") as f:
            f.write(FAKE_SSH)
        os.chmod(self.ssh, os.stat(self.ssh).st_mode | stat.S_IXUSR)
        self.envfile = os.path.join(self.d, "upstream.env")
        with open(self.envfile, "w") as f:
            f.write("DRAWS_PI_HOST=pi.test\nDRAWS_PI_SSH_OPTS=\n")
        self.station_env = os.path.join(self.d, "station.env")
        with open(self.station_env, "w") as f:
            f.write("RIG_MODEL=1022\nRIG_BAUD=38400\n")
        self.lock = os.path.join(self.d, "draws-tx.lock")
        self.rig = FakeRigctld({b"+\\dump_caps\n": CAPS, b"+\\get_freq\n": FREQ, b"+\\get_mode\n": MODE})
        self.addCleanup(self.rig.close)
        self.unit = radio_head.DrawsUnit(self.envfile, env={
            "DRAWS_SSH": self.ssh, "FAKE_RIGCTLD_PORT": str(self.rig.port), "FAKE_LOCK": self.lock,
            "FAKE_STATION_ENV": self.station_env})

    def test_reads_the_three_facts_and_nothing_else(self):
        got = self.unit.identify()
        self.assertEqual(got, {"env_model": 1022, "caps_model": 1022, "caps_name": "FT-857", "hz": DIAL,
                               "mode": "PKTUSB"})
        self.assertEqual(self.rig.lines, [b"+\\dump_caps\n", b"+\\get_freq\n", b"+\\get_mode\n"])

    def test_a_held_transmit_lock_sends_nothing(self):
        with open(self.lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(radio_drivers.CatError) as e:
                self.unit.identify()
        self.assertIn("transmission", str(e.exception))
        self.assertEqual(self.rig.lines, [])

    def test_an_error_answer_is_a_cat_error(self):
        self.rig.answers[b"+\\get_freq\n"] = b"get_freq:\nRPRT -5\n"
        with self.assertRaises(radio_drivers.CatError) as e:
            self.unit.identify()
        self.assertIn("frequency", str(e.exception))
        self.assertNotRegex(str(e.exception), NO_DIAL)

    def test_no_rig_model_in_station_env(self):
        with open(self.station_env, "w") as f:
            f.write("RIG_BAUD=38400\n")
        self.assertIsNone(self.unit.identify()["env_model"])

    def test_ssh_failure(self):
        self.unit.env["FAKE_SSH_FAIL"] = "255"
        with self.assertRaises(radio_drivers.CatError) as e:
            self.unit.identify()
        self.assertIn("ssh", str(e.exception))


ROW = {"radio": "ft897d", "driver": "gale-rx", "driver_file": "ft897d.json", "freq_range_hz": [1_800_000, 29_700_000],
       "spec": T.FT897D}
UNIT_ROW = {"radio": "draws857", "driver": "draws-unit", "driver_file": None, "freq_range_hz": [1_800_000, 29_700_000]}


class IdentifyCheck(unittest.TestCase):
    def unit(self, **kw):
        got = dict({"env_model": 1022, "caps_model": 1022, "caps_name": "FT-857", "hz": DIAL, "mode": "PKTUSB"}, **kw)
        return types.SimpleNamespace(identify=lambda: got)

    def test_unit_pass_and_fails(self):
        out = radio_identify.check_unit("draws857", UNIT_ROW, None, unit=self.unit())
        self.assertEqual(out, "PASS draws857: FT-857 (Hamlib model 1022, as station.env names) answers CAT; mode DIG")
        for kw, why in ((dict(env_model=None), "RIG_MODEL"), (dict(caps_model=1021), "station.env names 1022"),
                        (dict(env_model=1021, caps_model=1021, caps_name="FT-817"), "FT-857"),
                        (dict(hz=50_125_000), "outside")):
            with self.subTest(kw):
                with self.assertRaises(radio_identify.Fail) as e:
                    radio_identify.check_unit("draws857", UNIT_ROW, None, unit=self.unit(**kw))
                self.assertIn(why, str(e.exception))
                self.assertNotRegex(str(e.exception), NO_DIAL)

    def test_unit_env(self):
        def run(argv, **kw):
            self.assertEqual(argv[:2], ["systemctl", "show"])
            return types.SimpleNamespace(returncode=0, stdout='GALE_RX_CONTROL_SOCKET=/run/gale-rx/control.sock '
                                                              '"GALE_RX_TERMINAL=a b"\n')
        self.assertEqual(radio_identify.unit_env(run=run), {"GALE_RX_CONTROL_SOCKET": "/run/gale-rx/control.sock",
                                                            "GALE_RX_TERMINAL": "a b"})
        self.assertEqual(radio_identify.unit_env(run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="")), {})


class IdentifyMain(unittest.TestCase):
    """main(): the station's table, the CAT radio in it, one line and the exit code."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="step0-")
        self.addCleanup(shutil.rmtree, self.d)
        os.mkdir(os.path.join(self.d, "radios"))
        shutil.copy(os.path.join(REPO, "plans", "radios", "ft897d.json"), os.path.join(self.d, "radios"))
        os.chmod(self.d, 0o755)
        os.chmod(os.path.join(self.d, "radios"), 0o755)
        os.chmod(os.path.join(self.d, "radios", "ft897d.json"), 0o644)
        self.table = os.path.join(self.d, "radios.json")
        rows = [dict(radio="ft897d", hfPortDescr="the FT-897D", hfChannelType="simplex", transmit=True, receive=True,
                     freq_range_hz=[1_800_000, 29_700_000], modes=["DIG"], driver="gale-rx", ptt="gale-key",
                     driver_file="ft897d.json", radioActiveAntenna=1, radioScanSet=None),
                dict(radio="rsp2", hfPortDescr="the SDR", hfChannelType="listen", transmit=False, receive=True,
                     freq_range_hz=[1_800_000, 29_700_000], modes=["DIG"], driver="ale-scan", ptt=None,
                     driver_file=None, radioActiveAntenna=1, radioScanSet=None)]
        with open(self.table, "w") as f:
            json.dump({"version": 1, "radios": rows,
                       "antennaTable": [{"antennaIndex": 1, "antennaModel": "dipole", "antennaMode": "RxTx"}],
                       "patchConnectionsTable": []}, f)
        os.chmod(self.table, 0o644)
        self.uid = gale_rx.table_owner_uid
        gale_rx.table_owner_uid = os.getuid
        self.addCleanup(setattr, gale_rx, "table_owner_uid", self.uid)
        import eng_direct
        self.closed = []
        self.read = lambda: (DIAL, "DIG")
        drv = types.SimpleNamespace(read=lambda: self.read(), close=lambda: self.closed.append(1))
        opened = eng_direct.open_cat
        eng_direct.open_cat = lambda conf, row: drv
        self.addCleanup(setattr, eng_direct, "open_cat", opened)

    def main(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = radio_identify.main(["--radio-table", self.table, *args], env={})
        return code, buf.getvalue()

    def test_pass(self):
        code, out = self.main("--cat")
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("PASS ft897d: Yaesu FT-897D"), out)
        self.assertEqual(out.count("\n"), 1)
        self.assertEqual(self.closed, [1])
        self.assertNotRegex(out, NO_DIAL)

    def test_fail(self):
        def boom():
            raise radio_drivers.CatError("no answer to Read Frequency & Mode (0 of 5 bytes)")
        self.read = boom
        code, out = self.main("--cat")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("FAIL the radio did not answer CAT"), out)
        self.assertEqual(out.count("\n"), 1)

    def test_without_cat_it_fails(self):
        code, out = self.main()
        self.assertEqual(code, 1)
        self.assertIn("only in the engineering take-over: --cat", out)
        self.assertEqual(self.closed, [])

    def test_refused_table(self):
        with open(self.table, "w") as f:
            f.write("{")
        os.chmod(self.table, 0o644)
        code, out = self.main("--cat")
        self.assertEqual(code, 1)
        self.assertIn("radio table is refused", out)


class Overload(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="step0-")
        self.addCleanup(shutil.rmtree, self.d)
        self.status = os.path.join(self.d, "engine_status.json")
        self.now = 1_000_000.0

    def write(self, total, visits, t=None):
        with open(self.status, "w") as f:
            json.dump({"t": self.now, "front_end": {"t": self.now if t is None else t, "overloads_total": total,
                                                    "visits": visits, "lna_extra": [0, 0, 0, 0]}}, f)

    def count(self, before, after):
        self.write(*before)
        slept = []

        def sleep(s):
            slept.append(s)
            self.now += s
            self.write(*after)
        n = sdr_overload.count(self.status, 300, sleep=sleep, clock=lambda: self.now)
        self.assertEqual(slept, [300])
        return n

    def test_counts_the_difference(self):
        self.assertEqual(self.count((2846, 49402), (2849, 49660)), (3, 258))
        self.assertEqual(self.count((10, 5), (10, 9)), (0, 4))

    def test_restart_and_stale_and_missing_fail(self):
        with self.assertRaises(sdr_overload.Fail) as e:
            self.count((2846, 49402), (2, 30))
        self.assertIn("restarted", str(e.exception))
        self.write(1, 1, t=self.now - 120)
        with self.assertRaises(sdr_overload.Fail) as e:
            sdr_overload.count(self.status, 1, sleep=lambda s: None, clock=lambda: self.now)
        self.assertIn("not reported", str(e.exception))
        os.unlink(self.status)
        with self.assertRaises(sdr_overload.Fail):
            sdr_overload.count(self.status, 1, sleep=lambda s: None, clock=lambda: self.now)
        with open(self.status, "w") as f:
            json.dump({"t": self.now}, f)
        with self.assertRaises(sdr_overload.Fail):
            sdr_overload.count(self.status, 1, sleep=lambda s: None, clock=lambda: self.now)

    def run_main(self, sdrs, before, after, extra=()):
        self.write(*before)
        orig = sdr_overload.sdr_rows
        sdr_overload.sdr_rows = lambda path: sdrs
        self.addCleanup(setattr, sdr_overload, "sdr_rows", orig)

        def sleep(s):
            self.now += s
            self.write(*after)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = sdr_overload.main(["--status", self.status, "--radio-table", "/x", "--period-s", "300", *extra],
                                     sleep=sleep, clock=lambda: self.now)
        return code, buf.getvalue()

    def test_main_threshold(self):
        code, out = self.run_main(["rsp2"], (5, 100), (5, 350))
        self.assertEqual((code, out), (0, "PASS 0 ADC overload(s) in 300 s over 250 visit(s) (rsp2)\n"))
        code, out = self.run_main(["rsp2"], (5, 100), (8, 350))
        self.assertEqual(code, 1)
        self.assertEqual(out, "FAIL 3 ADC overload(s) in 300 s over 250 visit(s) (rsp2): more than 0\n")
        code, out = self.run_main(["rsp2"], (5, 100), (8, 350), ("--max", "3"))
        self.assertEqual(code, 0)

    def test_no_sdr_passes_as_not_applying(self):
        code, out = self.run_main([], (5, 100), (8, 350))
        self.assertEqual((code, out), (0, "PASS n/a: the radio table names no SDR (no ale-scan row)\n"))

    def test_sdr_rows_reads_the_table(self):
        IdentifyMain.setUp(self)
        self.assertEqual(sdr_overload.sdr_rows(self.table), ["rsp2"])


if __name__ == "__main__":
    unittest.main()
