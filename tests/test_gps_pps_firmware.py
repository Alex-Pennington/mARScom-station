#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the GPS PPS firmware's portable code, run on a host with no board.

  python3 -I tests/test_gps_pps_firmware.py

1. Builds tests/gps_pps_core_harness.cpp with g++ against
   firmware/gps_pps_r4/nmea.h and pps_core.h, and checks NMEA parsing
   (RMC, GGA, ZDA, checksums, no-fix), PPS pairing and the NMEA burst mark.
2. Compiles the sketch for the UNO R4 Minima with arduino-cli, when
   arduino-cli and the arduino:renesas_uno core are installed (else skipped).

Build output goes to a temporary directory under TMPDIR.
"""
import calendar
import os
import shutil
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FW = os.path.join(REPO, "firmware", "gps_pps_r4")

RMC, GGA, ZDA, OTHER, BAD = 1, 2, 3, 4, 5


def nmea(body):
    """Wrap a sentence body (no $ or *) with its checksum."""
    cs = 0
    for ch in body.encode("ascii"):
        cs ^= ch
    return "$%s*%02X" % (body, cs)


def unix(y, mo, d, h, mi, s):
    return calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0))


def run_harness(cmds):
    out = subprocess.run([HARNESS], input="\n".join(cmds) + "\n",
                         capture_output=True, text=True, check=True).stdout
    return [ln.split() for ln in out.splitlines()]


def setUpModule():
    global BUILD, HARNESS
    gxx = shutil.which("g++")
    if not gxx:
        raise unittest.SkipTest("g++ not found")
    scratch = tempfile.TemporaryDirectory(prefix="gps-pps-firmware-")
    unittest.addModuleCleanup(scratch.cleanup)
    BUILD = scratch.name
    HARNESS = os.path.join(BUILD, "gps_pps_core_harness")
    subprocess.run([gxx, "-std=c++17", "-O1", "-Wall", "-Wextra", "-Werror",
                    "-I", FW, "-o", HARNESS,
                    os.path.join(HERE, "gps_pps_core_harness.cpp")], check=True)


class NmeaParsing(unittest.TestCase):
    def kinds(self, sentences):
        rows = run_harness(["N 0 " + s for s in sentences])
        return [r for r in rows if r[0] == "K"], rows[-1]

    def test_textbook_rmc_checksum(self):
        # The widely published NMEA example sentence, checksum 6A.
        k, _ = self.kinds(["$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"])
        self.assertEqual(k[0][1], str(RMC))
        # Two-digit years decode as 20yy.
        self.assertEqual(int(k[0][2]), unix(2094, 3, 23, 12, 35, 19))
        self.assertEqual(k[0][3], "1")

    def test_rmc_valid(self):
        s = nmea("GNRMC,215959.00,A,0000.00000,N,00000.00000,E,0.01,,221126,,,A,V")
        k, _ = self.kinds([s])
        self.assertEqual(k[0][1:4], [str(RMC), str(unix(2026, 11, 22, 21, 59, 59)), "1"])

    def test_rmc_no_fix_empty(self):
        k, _ = self.kinds([nmea("GPRMC,,V,,,,,,,,,,N")])
        self.assertEqual(k[0][1:4], [str(RMC), "-1", "0"])

    def test_rmc_no_fix_with_time(self):
        k, _ = self.kinds([nmea("GPRMC,000001.00,V,,,,,,,010125,,,N")])
        self.assertEqual(k[0][1:4], [str(RMC), str(unix(2025, 1, 1, 0, 0, 1)), "0"])

    def test_bad_checksum(self):
        s = nmea("GPRMC,215959.00,A,,,,,,,221126,,,A")
        bad = s[:-2] + ("00" if s[-2:] != "00" else "01")
        k, x = self.kinds([bad])
        self.assertEqual(k[0][1], str(BAD))
        self.assertEqual(x, ["X", "bad=1"])

    def test_missing_checksum(self):
        k, _ = self.kinds(["$GPRMC,215959.00,A,,,,,,,221126,,,A"])
        self.assertEqual(k[0][1], str(BAD))

    def test_gga_sats_and_fix(self):
        k, _ = self.kinds([
            nmea("GPGGA,215959.00,0000.00000,N,00000.00000,E,1,09,0.9,100.0,M,0.0,M,,"),
            nmea("GPGGA,215959.00,,,,,0,00,99.99,,,,,,"),
        ])
        self.assertEqual(k[0][1], str(GGA))
        self.assertEqual(k[0][3:5], ["1", "9"])
        self.assertEqual(k[1][3:5], ["0", "0"])

    def test_zda(self):
        k, _ = self.kinds([nmea("GPZDA,201530.00,04,07,2002,00,00")])
        self.assertEqual(k[0][1:3], [str(ZDA), str(unix(2002, 7, 4, 20, 15, 30))])

    def test_other_and_junk(self):
        rows = run_harness([
            "N 0 " + nmea("GPGSV,1,1,00"),
            "B 0 AT\r\nnoise without dollar\r\n",
            "N 0 $" + "A" * 200,
        ])
        k = [r for r in rows if r[0] == "K"]
        self.assertEqual([r[1] for r in k], [str(OTHER), str(BAD)])

    def test_split_feed(self):
        s = nmea("GPRMC,010203.00,A,,,,,,,020304,,,A")
        rows = run_harness(["B 0 " + s[:10], "B 0 " + s[10:], "N 0 "])
        k = [r for r in rows if r[0] == "K"]
        self.assertEqual(k[0][1:4], [str(RMC), str(unix(2004, 3, 2, 1, 2, 3)), "1"])


def rmc(sec, valid=True):
    g = time.gmtime(sec)
    body = "GPRMC,%02d%02d%02d.00,%s,,,,,,,%02d%02d%02d,,,%s" % (
        g.tm_hour, g.tm_min, g.tm_sec, "A" if valid else "V",
        g.tm_mday, g.tm_mon, g.tm_year % 100, "A" if valid else "N")
    return nmea(body)


def gga(sats):
    return nmea("GPGGA,000000.00,,,,,1,%02d,1.0,,,,,," % sats)


class PpsPairing(unittest.TestCase):
    T0 = unix(2026, 11, 22, 12, 0, 0)

    def test_edge_named_by_following_rmc(self):
        rows = run_harness([
            "N 0 " + gga(8),
            "E 5000000",
            "N 5250000 " + rmc(self.T0),
            "E 6003000",
            "N 6200000 " + rmc(self.T0 + 1),
        ])
        p = [r for r in rows if r[0] == "P"]
        self.assertEqual(p[0], ["P", str(self.T0), "5000000", "1", "8", "0"])
        self.assertEqual(p[1], ["P", str(self.T0 + 1), "6003000", "1", "8", "1003000"])

    def test_no_fix_rmc_gives_unknown_second(self):
        rows = run_harness(["E 1000000", "N 1300000 " + rmc(self.T0, valid=False)])
        p = [r for r in rows if r[0] == "P"]
        self.assertEqual(p[0][1:4], ["0", "1000000", "0"])

    def test_pps_without_nmea(self):
        rows = run_harness(["E 1000000", "E 2000000", "Q 3000000", "Q 3100001"])
        p = [r for r in rows if r[0] == "P"]
        self.assertEqual(len(p), 2)
        self.assertEqual(p[0][1:4], ["0", "1000000", "0"])
        self.assertEqual(p[1][1:4], ["0", "2000000", "0"])
        self.assertEqual(p[1][5], "1000000")

    def test_glitch_ignored(self):
        rows = run_harness(["E 1000000", "E 1000100", "N 1200000 " + rmc(self.T0)])
        p = [r for r in rows if r[0] == "P"]
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0][2], "1000000")

    def test_late_rmc_not_paired(self):
        rows = run_harness(["E 1000000", "N 2000001 " + rmc(self.T0)])
        self.assertEqual([r for r in rows if r[0] == "P"], [])

    def test_fractional_rmc_not_paired(self):
        s = nmea("GPRMC,120000.50,A,,,,,,,221126,,,A")
        rows = run_harness(["E 1000000", "N 1100000 " + s])
        self.assertEqual([r for r in rows if r[0] == "P"], [])

    def test_counter_beyond_32_bits(self):
        big = 5 * (1 << 32) + 123
        rows = run_harness(["E %d" % big, "N %d %s" % (big + 100000, rmc(self.T0))])
        p = [r for r in rows if r[0] == "P"]
        self.assertEqual(p[0][2], str(big))


class NmeaBurstMark(unittest.TestCase):
    T0 = unix(2026, 11, 22, 12, 0, 0)

    def marks(self, cmds):
        rows = run_harness(cmds)
        return [r for r in rows if r[0] == "M"], [r for r in rows if r[0] == "O"]

    def test_mark_is_first_start_bit(self):
        m, _ = self.marks(["L 5000000", "L 5000500", "N 5001042 " + rmc(self.T0)])
        self.assertEqual(m, [["M", str(self.T0), "5000000", "5001042", "1", "-1"]])

    def test_two_bursts_and_shape(self):
        m, o = self.marks([
            "L 5000000", "N 5001042 " + rmc(self.T0), "N 5080000 " + gga(7),
            "L 6000000", "N 6001042 " + rmc(self.T0 + 1),
        ])
        self.assertEqual([r[1:3] for r in m],
                         [[str(self.T0), "5000000"], [str(self.T0 + 1), "6000000"]])
        self.assertEqual(m[1][5], "7")          # sats from the GGA before it
        self.assertEqual(o[0][3:], ["GPRMC", "GPGGA"])
        self.assertEqual(o[0][2], str(5080000 - 5000000))

    def test_quiet_gap_needed(self):
        # A low 50 ms after the last one is the same burst.
        m, _ = self.marks(["L 5000000", "L 5050000", "N 5060000 " + rmc(self.T0)])
        self.assertEqual(m[0][2], "5000000")

    def test_rmc_not_first(self):
        m, o = self.marks(["L 5000000", "N 5070000 " + gga(9),
                           "N 5150000 " + rmc(self.T0), "L 6000000",
                           "N 6001000 " + rmc(self.T0 + 1)])
        self.assertEqual(m[0][1:3], [str(self.T0), "5000000"])
        self.assertEqual(o[0][3:], ["GPGGA", "GPRMC"])

    def test_no_fix_burst(self):
        m, _ = self.marks(["L 5000000", "N 5001042 " + rmc(self.T0, valid=False)])
        self.assertEqual(m[0][1], "0")
        self.assertEqual(m[0][4], "0")

    def test_one_mark_per_burst(self):
        m, _ = self.marks(["L 5000000", "N 5001042 " + rmc(self.T0),
                           "N 5090000 " + rmc(self.T0)])
        self.assertEqual(len(m), 1)

    def test_byte_without_level_seen(self):
        m, _ = self.marks(["N 5001042 " + rmc(self.T0)])
        self.assertEqual(m[0][2:4], ["0", "5001042"])


class FirmwareCompiles(unittest.TestCase):
    def test_compile_r4_minima(self):
        cli = shutil.which("arduino-cli")
        if not cli:
            self.skipTest("arduino-cli not found")
        cores = subprocess.run([cli, "core", "list"], capture_output=True, text=True).stdout
        if "arduino:renesas_uno" not in cores:
            self.skipTest("arduino:renesas_uno core not installed")
        out = os.path.join(BUILD, "gps_pps_r4")
        r = subprocess.run([cli, "compile", "--fqbn", "arduino:renesas_uno:minima",
                            "--warnings", "all", "--build-path", out, FW],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-3000:])
        own = [ln for ln in (r.stdout + r.stderr).splitlines()
               if "gps_pps_r4/" in ln and "warning" in ln]
        self.assertEqual(own, [], "\n".join(own))
        self.assertTrue(os.path.exists(os.path.join(out, "gps_pps_r4.ino.bin")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
