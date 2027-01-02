#!/usr/bin/python3 -I
"""Tests of draws-setfreq HZ DIG, the mode set by CAT, with no Pi and no radio.

    TMPDIR=<scratch> python3 -I -B tests/setmode-test.py

draws-setfreq HZ stays as it was: F, f, m, and never the mode. draws-setfreq HZ DIG sends F,
M PKTUSB 0, F again, then f and m, against tests/fake-rigctld.py. It is refused like HZ alone:
off the list (exit 8), the PTT line not low (exit 7), during a transmission (exit 6), all before
rigctld. A radio that does not take the mode reads back other than PKTUSB: exit 5. The rigctld
client sends M with no other argument than PKTUSB 0. No frequency is in any message. Every dial
here is made up.
"""

import fcntl
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SETFREQ = os.path.join(os.path.dirname(HERE), "bin", "draws-setfreq")
FAKE = os.path.join(HERE, "fake-rigctld.py")
ON, OFF = 7_123_450, 7_123_460


class SetMode(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="setmode.")
        self.list = os.path.join(self.d, "channels")
        with open(self.list, "w") as f:
            f.write(f"{ON} TEST1 test-svc\n")
        self.station = os.path.join(self.d, "station.env")
        with open(self.station, "w") as f:
            f.write("DRAWS_PORT=left\nPTT_GPIO_LEFT=12\nPTT_GPIO_RIGHT=23\n")
        self.level = os.path.join(self.d, "level")
        self.set_level("lo")
        self.pinctrl = os.path.join(self.d, "fake-pinctrl")
        with open(self.pinctrl, "w") as f:
            f.write(f'#!/bin/bash\n[[ "$1" == get ]] || exit 9\n'
                    f'printf "%2d: op dl pd | %s // GPIO%d = output\\n" "$2" "$(cat {self.level})" "$2"\n')
        os.chmod(self.pinctrl, 0o755)
        self.rigs = []

    def tearDown(self):
        for p in self.rigs:
            p.kill()
            p.wait()
        for root, dirs, files in os.walk(self.d, topdown=False):
            for n in files:
                os.unlink(os.path.join(root, n))
            for n in dirs:
                os.rmdir(os.path.join(root, n))
        os.rmdir(self.d)

    def set_level(self, lvl):
        with open(self.level, "w") as f:
            f.write(lvl)

    def rig(self, **env):
        """A fake rigctld: (port, its log)."""
        n = len(self.rigs)
        portfile, log = os.path.join(self.d, f"rig{n}.port"), os.path.join(self.d, f"rig{n}.log")
        self.rigs.append(subprocess.Popen([sys.executable, "-I", "-B", FAKE, portfile, log],
                                          env=dict(os.environ, **env)))
        for _ in range(100):
            if os.path.exists(portfile):
                break
            time.sleep(0.05)
        with open(portfile) as f:
            return f.read().strip(), log

    def sent(self, log):
        if not os.path.exists(log):
            return []
        with open(log) as f:
            return f.read().splitlines()

    def run_setfreq(self, *args, port="1", dry=False):
        env = dict(os.environ, DRAWS_CHANNELS=self.list, DRAWS_ENV=self.station,
                   DRAWS_LOCK=os.path.join(self.d, "tx.lock"), DRAWS_PINCTRL=self.pinctrl,
                   DRAWS_DRY_RUN="1" if dry else "0", DRAWS_RIGCTLD_PORT=port, DRAWS_READBACK_WAIT="0")
        p = subprocess.run([sys.executable, "-I", "-B", SETFREQ, *map(str, args)], env=env,
                           capture_output=True, text=True, timeout=20)
        return p.returncode, p.stdout, p.stderr

    def test_dig_sets_the_mode_in_the_tune_order_and_reads_it_back(self):
        port, log = self.rig(FAKE_MODE="USB")
        rc, out, err = self.run_setfreq(ON, "DIG", port=port)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), f'{{"event":"freq","set_hz":{ON},"read_hz":{ON},"mode":"PKTUSB","ok":true}}')
        self.assertEqual(self.sent(log), [f"F {ON}", "M PKTUSB 0", f"F {ON}", "f", "m"])

    def test_hz_alone_is_unchanged_and_never_sets_the_mode(self):
        port, log = self.rig(FAKE_MODE="USB")
        rc, out, err = self.run_setfreq(ON, port=port)
        self.assertEqual(rc, 5, err)
        self.assertNotIn(str(ON), err)
        self.assertEqual(self.sent(log), [f"F {ON}", "f", "m"])

    def test_a_radio_that_does_not_take_the_mode_is_exit_5(self):
        port, log = self.rig(FAKE_MODE="USB", FAKE_IGNORE_M="1")
        rc, out, err = self.run_setfreq(ON, "DIG", port=port)
        self.assertEqual(rc, 5, err)
        self.assertIn('"mode":"USB","ok":false', out)

    def test_dry_run_lists_the_orders_and_connects_to_nothing(self):
        port, log = self.rig()
        rc, out, err = self.run_setfreq(ON, "DIG", port=port, dry=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[1:], [f"DRY: rigctld 127.0.0.1:{port} <- {c}" for c in
                                                (f"F {ON}", "M PKTUSB 0", f"F {ON}", "f", "m")])
        self.assertEqual(self.sent(log), [])

    def test_refused_before_rigctld_off_the_list_ptt_high_or_transmitting(self):
        port, log = self.rig(FAKE_MODE="USB")
        rc, _, err = self.run_setfreq(OFF, "DIG", port=port)
        self.assertEqual(rc, 8, err)
        self.assertNotIn(str(OFF), err)
        for lvl in ("hi", "garbage"):
            self.set_level(lvl)
            rc, _, err = self.run_setfreq(ON, "DIG", port=port)
            self.assertEqual(rc, 7, err)
        self.set_level("lo")
        with open(os.path.join(self.d, "tx.lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            rc, _, err = self.run_setfreq(ON, "DIG", port=port)
        self.assertEqual(rc, 6, err)
        self.assertEqual(self.sent(log), [], "nothing reached rigctld")

    def test_only_dig_is_taken_as_a_second_argument(self):
        for args in ((ON, "USB"), (ON, "dig"), (ON, "DIG", "x"), (ON, "PKTUSB")):
            rc, _, err = self.run_setfreq(*args)
            self.assertEqual(rc, 2, (args, err))

    def test_the_client_sends_m_with_pktusb_0_only(self):
        port, log = self.rig()
        os.environ["DRAWS_RIGCTLD_PORT"] = port
        try:
            loader = importlib.machinery.SourceFileLoader("setfreq", SETFREQ)
            m = importlib.util.module_from_spec(importlib.util.spec_from_loader("setfreq", loader))
            loader.exec_module(m)
            rig = m.Rigctld()
            for arg in ("USB 0", "PKTUSB 3000", "FM 0", None, "PKTUSB 0 x"):
                with self.assertRaises(RuntimeError, msg=arg):
                    rig.ask("M", arg)
            self.assertEqual(rig.ask("M", "PKTUSB 0"), ["RPRT 0"])
            rig.close()
        finally:
            os.environ.pop("DRAWS_RIGCTLD_PORT")
        self.assertEqual(self.sent(log), ["M PKTUSB 0"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
