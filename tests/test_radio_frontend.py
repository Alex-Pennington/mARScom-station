#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the front-end read of issue #116: Read EEPROM (BB) in the 5-byte family's allow-list
(tools/radio_drivers.py), gale-rx's eeprom_read request, the 857Draws unit's read through rigctld
(tools/radio_head.py, EEPROM_PI_PROG and parse_send_raw), and the decode (tools/radio_frontend.py).

  PYTHONDONTWRITEBYTECODE=1 TMPDIR=<the worktree's .tmp> python3 -I tests/test_radio_frontend.py

No radio, no Pi and no rigctld are reached. The unit's read runs EEPROM_PI_PROG itself, through a
fake ssh, against a fake rigctld on a loopback port of this host that answers only the exact
\\send_raw line of a BB frame.
"""
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import gale_rx  # noqa: E402
import radio_drivers  # noqa: E402
import radio_frontend  # noqa: E402
import radio_head  # noqa: E402
import test_gale_rx as T  # noqa: E402

Refused = radio_drivers.Refused


class EepromAllowList(unittest.TestCase):
    """BB, the EEPROM read, is in the 5-byte family's allow-list at an even address 0004-1FFE with
    P3 = P4 = 0, and nowhere else. BC (write) and BE (factory reset) stay refused in every form."""

    def check(self, f):
        return gale_rx.check_frame(f)

    def test_bb_read_is_allowed(self):
        for a in (0x0004, 0x0068, 0x006A, 0x00BC, 0x0148, 0x0260, 0x027C, 0x1FFE):
            f = bytes([a >> 8, a & 0xFF, 0, 0, 0xBB])
            self.assertEqual(self.check(f), f, f"{a:04X}")

    def test_frame_read_eeprom_builds_the_frame(self):
        for a in (0x0004, 0x0068, 0x00BC, 0x1FFE):
            self.assertEqual(radio_drivers.frame_read_eeprom(a), bytes([a >> 8, a & 0xFF, 0, 0, 0xBB]))

    def test_bb_refused_outside_its_shape(self):
        bad = [bytes([0, a, 0, 0, 0xBB]) for a in (0x00, 0x01, 0x02, 0x03)]  # 0000-0003: never touched
        bad += [bytes([0, 0x69, 0, 0, 0xBB]), bytes([0, 0xBD, 0, 0, 0xBB])]  # odd
        bad += [bytes([0x20, 0x00, 0, 0, 0xBB]), bytes([0xFF, 0xFE, 0, 0, 0xBB])]  # past 1FFE
        bad += [bytes([0, 0x6A, 1, 0, 0xBB]), bytes([0, 0x6A, 0, 1, 0xBB]), bytes([0, 0x6A, 0xFF, 0xFF, 0xBB])]
        bad += [bytes([0, 0x08, 0, 0, 0xBB]), bytes([0x03, 0x08, 0, 0, 0xBB]), bytes([0x08, 0x00, 0, 0, 0xBB])]
        bad += [bytes([0, 0xBE, 0, 0, 0xBB]), bytes([0x01, 0xBE, 0, 0, 0xBB])]
        for f in bad:
            with self.assertRaises(Refused, msg=f.hex()):
                self.check(f)
        for a in (0, 2, 3, 0x69, 0x2000, -2, "006A", None, True, 0x6A + 0.0):
            with self.assertRaises(Refused, msg=repr(a)):
                radio_drivers.frame_read_eeprom(a)

    def test_write_and_reset_never_pass(self):
        for op in (0xBC, 0xBE, 0xBA, 0xBD, 0xA7, 0x10):
            for p in (b"\x00\x00\x00\x00", b"\x00\x6a\x00\x00", b"\x00\x6a\x20\x41", b"\x00\x94\x00\x00"):
                with self.assertRaises(Refused, msg=f"{op:02X} {p.hex()}"):
                    self.check(p + bytes([op]))

    def test_read_eeprom_writes_the_frame_and_returns_the_pair(self):
        port = T.RecordingPort()
        port.write = lambda b, _w=port.write: (_w(b), port.pending.extend(b"\x20\x41") if b[4] == 0xBB else None)[0]
        c = radio_drivers.open_driver(T.FT897D, port=port)
        c._idle_until = 0.0
        self.assertEqual(c.read_eeprom(0x00BC), b"\x20\x41")
        self.assertEqual(bytes(port.written), bytes.fromhex("00BC0000BB"))
        for a in (0x0000, 0x0002, 0x00BD, 0x0308):
            with self.assertRaises(Refused):
                c.read_eeprom(a)
        self.assertEqual(bytes(port.written), bytes.fromhex("00BC0000BB"), "a refused read writes nothing")

    def test_short_answer_is_a_cat_error(self):
        port = T.RecordingPort()
        c = radio_drivers.open_driver(T.FT897D, port=port)
        c._idle_until = 0.0
        with self.assertRaises(radio_drivers.CatError):
            c.read_eeprom(0x0068)

    def test_only_the_5byte_family_offers_it(self):
        self.assertTrue(radio_drivers.Yaesu5.offers_eeprom_read)
        for cls in (radio_drivers.IcomCIV, radio_drivers.KenwoodASCII, radio_drivers.YaesuASCII, radio_head.DrawsUnit):
            self.assertFalse(getattr(cls, "offers_eeprom_read", False), cls.__name__)


class EepromReadRequest(unittest.TestCase):
    """{"cmd":"eeprom_read","addrs":[...]} on gale-rx's control socket: each pair read in the loop, as hex;
    never a dial, a key, a tune or a drop."""

    def runner(self, fail=None, offers=True):
        r = T.StatusRadioMode.runner(self)
        r.unit = lambda: False
        r.cat_stopped = False
        r.cat_radio = lambda: "ft897d"
        r.clock = types.SimpleNamespace(now=lambda: T.t("2026-12-04T12:00:00Z"))
        self.reads, self.writes = [], []

        def read_eeprom(a):
            self.reads.append(a)
            if fail:
                raise fail
            return bytes([a & 0xFF, 0x41])
        r.cat = types.SimpleNamespace(offers_eeprom_read=offers, read_eeprom=read_eeprom,
                                      read=lambda: self.fail("eeprom_read reads no dial"),
                                      set_freq=lambda *a: self.writes.append(a), close=lambda: self.writes.append("close"))
        r.tune = lambda *a, **k: self.fail("eeprom_read tunes nothing")
        r.cat_drop = lambda: self.fail("eeprom_read drops nothing")
        return r

    def test_answers_each_pair(self):
        r = self.runner()
        rep = r.control_answer({"cmd": "eeprom_read", "addrs": ["0068", "00bc"]})
        self.assertEqual(rep, {"ok": True, "radio": "ft897d", "at": "2026-12-04T12:00:00.000Z",
                               "reads": [{"addr": "0068", "bytes": "6841"}, {"addr": "00BC", "bytes": "BC41"}]})
        self.assertEqual(self.reads, [0x68, 0xBC])
        self.assertEqual(self.writes, [])

    def test_bad_addresses_are_refused_before_any_read(self):
        for addrs in (None, [], "0068", ["0068"] * 17, ["68"], ["0x68"], [104], ["0000"], ["0002"], ["0069"],
                      ["2000"], ["0068", "0003"]):
            with self.subTest(addrs=addrs):
                rep = self.runner().control_answer({"cmd": "eeprom_read", "addrs": addrs})
                self.assertFalse(rep["ok"])
                self.assertEqual(self.reads, [])

    def test_refused_when_cat_cannot_be_read(self):
        cases = (("closed", dict(), "CAT is not open"),
                 ("desync", dict(), "stopped after CAT-DESYNC"),
                 ("no driver read", dict(offers=False), "offers no EEPROM read"),
                 ("fails", dict(fail=gale_rx.CatError("no answer to Read EEPROM")), "CAT read failed at 0068"),
                 ("unit", dict(), "857Draws"))
        for name, kw, why in cases:
            with self.subTest(name):
                r = self.runner(**kw)
                if name == "closed":
                    r.cat = None
                elif name == "desync":
                    r.cat_stopped = True
                elif name == "unit":
                    r.unit = lambda: True
                rep = r.control_answer({"cmd": "eeprom_read", "addrs": ["0068"]})
                self.assertFalse(rep["ok"])
                self.assertIn(why, rep["reason"])
                self.assertEqual(self.writes, [])

    def test_through_the_real_driver_only_bb_reaches_the_port(self):
        port = T.RecordingPort()
        port.write = lambda b, _w=port.write: (_w(b), port.pending.extend(b"\x00\x20") if b[4] == 0xBB else None)[0]
        c = radio_drivers.open_driver(T.FT897D, port=port)
        c._idle_until = 0.0
        r = self.runner()
        r.cat = c
        rep = r.control_answer({"cmd": "eeprom_read", "addrs": ["006A", "0148"]})
        self.assertTrue(rep["ok"], rep)
        self.assertEqual([x["bytes"] for x in rep["reads"]], ["0020", "0020"])
        self.assertEqual(bytes(port.written), bytes.fromhex("006A0000BB" "01480000BB"))


class TxReadRequest(unittest.TestCase):
    """{"cmd":"tx_read"} on gale-rx's control socket (issue #88): opcode 10, F7 and BD read in the loop;
    never a dial, a key, a tune or a drop."""

    def runner(self, fail=None, offers=True):
        r = T.StatusRadioMode.runner(self)
        r.unit = lambda: False
        r.cat_stopped = False
        r.cat_radio = lambda: "ft897d"
        r.clock = types.SimpleNamespace(now=lambda: T.t("2026-12-09T12:00:00Z"))
        self.calls = []

        def probe():
            self.calls.append("probe")
            if fail:
                raise fail
            return {"keyed": False, "keyed_hex": "00", "f7": {"ptt_tx": False, "po": 15, "hi_swr": None, "hex": "ff"},
                    "bd": {"hex": "00"}}
        r.cat = types.SimpleNamespace(offers_tx_meter=offers, read_tx_probe=probe,
                                      read=lambda: self.fail("tx_read reads no dial"))
        r.tune = lambda *a, **k: self.fail("tx_read tunes nothing")
        r.cat_drop = lambda: self.fail("tx_read drops nothing")
        return r

    def test_answers_the_three_reads(self):
        rep = self.runner().control_answer({"cmd": "tx_read"})
        self.assertTrue(rep["ok"], rep)
        self.assertEqual((rep["radio"], rep["keyed"], rep["keyed_hex"], rep["bd"]), ("ft897d", False, "00", {"hex": "00"}))
        self.assertEqual(rep["at"], "2026-12-09T12:00:00.000Z")
        self.assertEqual(self.calls, ["probe"])

    def test_refused_when_it_cannot_be_read(self):
        cases = (("closed", dict(), "CAT is not open"), ("desync", dict(), "stopped after CAT-DESYNC"),
                 ("no meter", dict(offers=False), "offers no TX read"),
                 ("fails", dict(fail=gale_rx.CatError("Read TX metering: a reply byte was left unread")), "CAT read failed"),
                 ("unit", dict(), "857Draws"))
        for name, kw, why in cases:
            with self.subTest(name):
                r = self.runner(**kw)
                if name == "closed":
                    r.cat = None
                elif name == "desync":
                    r.cat_stopped = True
                elif name == "unit":
                    r.unit = lambda: True
                rep = r.control_answer({"cmd": "tx_read"})
                self.assertFalse(rep["ok"])
                self.assertIn(why, rep["reason"])

    def test_through_the_real_driver_only_10_f7_bd_reach_the_port(self):
        port = T.RecordingPort()
        replies = {0x10: b"\x00", 0xF7: b"\xff", 0xBD: b"\x00"}
        port.write = lambda b, _w=port.write: (_w(b), port.pending.extend(replies.get(b[4], b"")))[0]
        c = radio_drivers.open_driver(T.FT897D, port=port)
        c._idle_until = 0.0
        r = self.runner()
        r.cat = c
        rep = r.control_answer({"cmd": "tx_read"})
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(bytes(port.written), bytes.fromhex("0000000010" "00000000F7" "00000000BD"))
        self.assertFalse(any(b in port.written for b in (0xBE, 0xBC)))


class SendRaw(unittest.TestCase):
    """rigctld's answer to \\send_raw 2 (Hamlib 4.6.2): each byte as 0x%02x and a space, then a newline."""

    def test_decodes(self):
        P = radio_head.parse_send_raw
        self.assertEqual(P(b"0x20 0x41 \n"), (0x20, 0x41))
        self.assertEqual(P(b"0x00 0x00 \n"), (0, 0))
        self.assertEqual(P(b"0xff 0x0a \n"), (0xFF, 0x0A))
        self.assertEqual(P(b"0x41 \n"), (0x3B, 0x41), "read_string dropped a leading ';'")
        self.assertEqual(P(b"0x3b \n"), (0x3B, None), "3B then 00, or 3B then 3B")
        for bad in (b"", b"\n", b"No answer\n", b"RPRT -5\n", b"0x20 0x41 0x42 \n", b"0x2 0x41 \n", b"\xff\n",
                    b"0X20 0X41 \n"):
            with self.assertRaises(radio_drivers.CatError, msg=bad):
                P(bad)


class FakeRigctld:
    """A loopback TCP server answering, per connection, one line that must be exactly the \\send_raw of a
    BB frame. answers: {addr: bytes to send back}. Anything else is recorded as a bad line, and answered
    RPRT -1."""

    LINE = re.compile(rb"^\\send_raw 2 0x([0-9A-F]{2}):0x([0-9A-F]{2}):0x00:0x00:0xBB\n$")

    def __init__(self, answers):
        self.answers, self.lines, self.bad = answers, [], []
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
                if buf in self.answers:
                    c.sendall(self.answers[buf])
                    continue
                m = self.LINE.match(buf)
                if not m:
                    self.bad.append(buf)
                    c.sendall(b"RPRT -1\n")
                    continue
                a = int(m.group(1), 16) << 8 | int(m.group(2), 16)
                c.sendall(self.answers.get(a, b""))

    def close(self):
        self.srv.close()


# ssh as radio_head runs it: "-T -o ... HOST REMOTE", the addresses on stdin. REMOTE is
# "exec /usr/bin/python3 -I -c '<EEPROM_PI_PROG>'": run by sh here, with the Pi's rigctld port and
# transmit lock replaced by the test's. FAKE_SSH_FAIL: an exit code to give instead.
FAKE_SSH = r'''#!/usr/bin/env python3
import os, sys
if os.environ.get("FAKE_SSH_FAIL"):
    sys.exit(int(os.environ["FAKE_SSH_FAIL"]))
remote = sys.argv[-1]
if "send_raw" in remote and "dump_caps" in remote and "ControlMaster=auto" not in sys.argv:
    sys.exit(1)
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(remote.split(" -c ", 1)[0] + "\n")
remote = remote.replace("4532", os.environ["FAKE_RIGCTLD_PORT"]).replace("/run/lock/draws-tx.lock", os.environ["FAKE_LOCK"])
remote = remote.replace("/usr/bin/python3", sys.executable)
os.execvp("sh", ["sh", "-c", remote])
'''


class UnitRead(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="frontend-")
        self.ssh = os.path.join(self.d, "ssh")
        with open(self.ssh, "w") as f:
            f.write(FAKE_SSH)
        os.chmod(self.ssh, os.stat(self.ssh).st_mode | stat.S_IXUSR)
        self.envfile = os.path.join(self.d, "upstream.env")
        with open(self.envfile, "w") as f:
            f.write("DRAWS_PI_HOST=pi.test\nDRAWS_PI_SSH_OPTS=\n")
        self.lock = os.path.join(self.d, "draws-tx.lock")
        self.log = os.path.join(self.d, "ssh.log")
        self.rig = FakeRigctld({0x0068: b"0x00 0x00 \n", 0x006A: b"0x20 0x05 \n", 0x0078: b"0xa1 \n",
                                0x00BC: b"0x00 0x00 \n"})
        self.addCleanup(self.rig.close)
        self.unit = radio_head.DrawsUnit(self.envfile, env={
            "DRAWS_SSH": self.ssh, "FAKE_RIGCTLD_PORT": str(self.rig.port), "FAKE_LOCK": self.lock,
            "FAKE_SSH_LOG": self.log})

    def tearDown(self):
        for root, dirs, files in os.walk(self.d, topdown=False):
            for n in files:
                os.unlink(os.path.join(root, n))
            for n in dirs:
                os.rmdir(os.path.join(root, n))
        os.rmdir(self.d)

    CAPS = b"+\\dump_caps\n"
    STATUS = b"\\send_raw 1 0x00:0x00:0x00:0x00:0xF7\n"
    METER = b"\\send_raw 2 0x00:0x00:0x00:0x00:0xBD\n"

    def meter(self, model=b"FT-857D"):
        fd = os.open(self.d, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        self.unit.hold = radio_head.Hold(f"/proc/{os.getpid()}/fd/{fd}/m")
        self.rig.answers.update({self.CAPS: b"Model name: " + model + b"\nRPRT 0\n",
                                 self.STATUS: b"0xff \n", self.METER: b"0xa7 0x23 \n"})
        self.unit.check_tx_meter()

    def test_unit_meter(self):
        self.assertTrue(self.unit.check_tx_meter())
        self.assertFalse(self.unit.offers_tx_meter)
        self.meter(b"FT-817")
        self.assertFalse(self.unit.offers_tx_meter)
        with self.assertRaises(Refused):
            self.unit.read_tx_meter()
        self.meter(b"FT-897D")
        self.assertTrue(self.unit.offers_tx_meter)
        self.assertIsNone(self.unit.read_tx_meter()["alc"])
        self.rig.answers[self.STATUS] = b"0x04 \n"
        self.assertEqual(self.unit.read_tx_meter(), dict(ptt_tx=True, po=4, hi_swr=False, pwr=10,
                                                        alc=7, swr=2, mod=3, hex="04 a723",
                                                        sample_at=unittest.mock.ANY))
        self.assertEqual(self.rig.lines, [self.CAPS, self.CAPS, self.STATUS, self.STATUS, self.METER])
        self.assertFalse(os.path.exists(self.lock))
        self.rig.answers[self.METER] = b"0xa7 \n"
        with self.assertRaises(radio_head.CatError):
            self.unit.read_tx_meter()

    def test_meter_frames_use_the_read_only_allow_list(self):
        self.meter()
        for op in (0x08, 0xBC, 0xBE):
            with unittest.mock.patch.object(radio_drivers, "FRAME_READ_TX_STATUS", bytes([0, 0, 0, 0, op])):
                with self.assertRaises(Refused):
                    self.unit.read_tx_meter()
        self.assertEqual(self.rig.lines, [self.CAPS])
        self.unit.hold = None
        self.assertFalse(self.unit.offers_tx_meter)

    def test_unit_feedback(self):
        self.meter()
        runner = types.SimpleNamespace(cat=self.unit, cat_stopped=False, conf={"terminal": "a"},
                                       pdir=self.d, log=unittest.mock.Mock(), host={})
        loop = gale_rx.AlcFeedback(runner)
        for reply in (b"0xa7 0x23 \n", b"RPRT -1\n"):
            loop.begin(1, "110a", {"channel": "N1"})
            self.rig.answers.update({self.STATUS: b"0x04 \n", self.METER: reply})
            loop.poll(loop.start + 2)
            self.rig.answers[self.STATUS] = b"0xff \n"
            loop.finish(1, dict(exit=0, keyed=True, played_end=time.time() + 2, seconds=4, payload_s=4))
            self.assertEqual(loop.gains["110a"]["N1"], -2)
        self.assertEqual(loop.why, "TX meter read failed")

    def test_reads_through_rigctld_with_bb_only(self):
        got = self.unit.read_eeprom([0x0068, 0x006A, 0x0078, 0x00BC])
        self.assertEqual(got, {0x0068: (0, 0), 0x006A: (0x20, 0x05), 0x0078: (0x3B, 0xA1), 0x00BC: (0, 0)})
        self.assertEqual(self.rig.bad, [])
        self.assertEqual(self.rig.lines, [b"\\send_raw 2 0x00:0x%02X:0x00:0x00:0xBB\n" % a for a in (0x68, 0x6A, 0x78, 0xBC)])

    def test_refused_addresses_send_nothing(self):
        for addrs in ([0x0000], [0x0002], [0x0069], [0x0308], [0x01BE], [0x2000], [], [0x68] * 17, "0068"):
            with self.subTest(addrs=addrs):
                with self.assertRaises(Refused):
                    self.unit.read_eeprom(addrs)
        self.assertFalse(os.path.exists(self.log), "no ssh was run")
        self.assertEqual(self.rig.lines, [])

    def test_the_pi_program_checks_the_addresses_itself(self):
        for text in ("0000\n", "0003\n", "0069\n", "0308\n", "01BE\n", "2000\n", "006a\n", "zz\n", "",
                     "0068\n" * 17):
            with self.subTest(text=text):
                p = subprocess.run([sys.executable, "-I", "-c", radio_head.EEPROM_PI_PROG.replace(
                    "/run/lock/draws-tx.lock", self.lock).replace("4532", str(self.rig.port))],
                    input=text, capture_output=True, text=True, timeout=10)
                self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(self.rig.lines, [], "nothing reached rigctld")

    def test_a_held_transmit_lock_sends_nothing(self):
        import fcntl
        with open(self.lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(radio_drivers.CatError) as e:
                self.unit.read_eeprom([0x0068])
        self.assertIn("transmission", str(e.exception))
        self.assertEqual(self.rig.lines, [])

    def test_no_answer_and_ssh_failure(self):
        with self.assertRaises(radio_drivers.CatError):
            self.unit.read_eeprom([0x0094])  # the fake answers nothing
        self.unit.env["FAKE_SSH_FAIL"] = "255"
        with self.assertRaises(radio_drivers.CatError) as e:
            self.unit.read_eeprom([0x0068])
        self.assertIn("ssh", str(e.exception))


class Decode(unittest.TestCase):
    """radio_frontend: the addresses it reads and how it reads the bytes back."""

    class Reader:
        def __init__(self, mem):
            self.mem, self.asked = mem, []

        def read(self, addrs):
            self.asked.append(list(addrs))
            for a in addrs:
                radio_drivers.frame_read_eeprom(a)  # every address passes the allow-list
                gale_rx.check_frame(radio_drivers.frame_read_eeprom(a))
            return {a: (self.mem.get(a, 0), self.mem.get(a + 1, 0)) for a in addrs}

    def test_vfo_a_band_record(self):
        # VFO A (0068 bit 0 clear), VFO A's band 5 (14M: 006C low nibble), NB on, AGC bits 01, AGC on (00A8 bit 5),
        # DIG USER-U (0078 bits 7-5 = 5), IPO on and ATT off on 14M (0148 = 0x20).
        mem = {0x0068: 0x80, 0x006A: 0x21, 0x006C: 0x35, 0x0078: 0xA0, 0x00A8: 0x20, 0x0148: 0x20, 0x0110: 0x10,
               0x0146: 0x06}
        r = self.Reader(mem)
        out = radio_frontend.front_end(r)
        self.assertEqual(r.asked[0], [0x68, 0x6A, 0x6C, 0x78, 0xA8])
        self.assertEqual(r.asked[1], [radio_frontend.ipo_addr("A", i) for i in range(16)])
        self.assertEqual(r.asked[1][:2] + r.asked[1][3:11] + r.asked[1][15:],
                         [0x00BC, 0x00D8, 0x0110, 0x012C, 0x0148, 0x0164, 0x0180, 0x019C, 0x01B8, 0x01D4, 0x0260],
                         "YO3GGX's IPO/ATT addresses for 160 m to 6 m and 60 m")
        g = out["global"]
        self.assertEqual((g["vfo"], g["band"], g["nb"], g["agc_bits_1_0"], g["agc_yo3ggx"], g["agc_chirp"]),
                         ("A", "14M", True, 1, "AUTO", "FAST"))
        self.assertTrue(g["agc_on_yo3ggx_00A8_bit5"])
        self.assertTrue(g["dig_mode_user_u"])
        self.assertEqual(out["active_record_ipo_att_addr"], "0148")
        self.assertEqual(out["active"], {"ipo": True, "att": False, "addr": "0148"})
        self.assertEqual(out["bands"]["7M"], {"ipo": False, "att": True, "addr": "0110"})
        self.assertEqual(out["reads"]["0148"], "2000")
        self.assertEqual(r.asked[2], [0x0146], "the active record's mode byte")
        self.assertEqual(out["active_record_mode"], "DIG")
        self.assertTrue(g["vfo_not_memory_ka7oei_bit7"])

    def test_vfo_b_skips_the_record_whose_address_holds_08(self):
        mem = {0x0068: 0x01, 0x006C: 0x50, 0x0078: 0xA0}
        r = self.Reader(mem)
        out = radio_frontend.front_end(r)
        self.assertNotIn(0x0308, r.asked[1])
        self.assertEqual(len(r.asked[1]), 15)
        self.assertEqual(out["global"]["band"], "14M")
        self.assertIn("unreadable", out["active"])
        self.assertEqual(out["active"]["addr"], "0308")

    def test_prints_no_frequency(self):
        out = json.dumps(radio_frontend.front_end(self.Reader({0x0078: 0xA0})))
        self.assertNotRegex(out, r"\d{6,}")

    FILTER_MEM = {
        0x0068: 0x80, 0x006C: 0x05, 0x0078: 0xA0,
        0x00A8: 0x2E,  # AGC on (bit 5), DBF 11, DNR on, DNF off
        0x0093: 0x5A,  # NR bits 7-4 = 5 (level 6), BPF bits 3-2 = 2 (240 Hz), MIC EQ 2
        0x0094: 0x0B,  # LPF 11: 2770 Hz
        0x0095: 0x22,  # meter select 1, HPF 2: 220 Hz
        0x00A3: 0x05,  # op_filter1 on, bits 2-1 = 2
        0x00A4: 0x01,  # TX IF FIL1
        0x0146: 0x06, 0x0147: 0x10, 0x0148: 0x0A,  # DIG; CW/DIG narrow; IPO/ATT off, low nibble A
    }

    def test_filters(self):
        mem = dict(self.FILTER_MEM)
        for i, c in enumerate(b"23\x00\x00"):  # slot 1 named as text, slot 2 as CHIRP charset indexes (5, 0, 0)
            mem[0x1CE3 + i] = c
        for i, c in enumerate((5, 0, 0, 36)):
            mem[0x1CE7 + i] = c
        r = self.Reader(mem)
        out = radio_frontend.front_end(r)
        self.assertEqual(r.asked[3], [0x0092, 0x0094, 0x00A2, 0x00A4, 0x1CE2, 0x1CE4, 0x1CE6, 0x1CE8, 0x1CEA])
        f = out["filters"]
        self.assertEqual((f["dsp_dbf_on_yo3ggx"], f["dsp_dnr_on_yo3ggx"], f["dsp_dnf_on_yo3ggx"]), (True, True, False))
        self.assertEqual((f["dsp_lpf_cutoff_chirp"], f["dsp_hpf_cutoff_chirp"], f["dsp_bpf_width_cw_chirp"]),
                         ("2770 Hz", "220 Hz", "240 Hz"))
        self.assertEqual(f["dsp_nr_level_chirp"], 6)
        self.assertEqual((f["op_filter1_chirp_00A3_bit0"], f["unnamed_00A3_bits_2_1"]), (True, 2))
        self.assertEqual((f["tx_if_filter_chirp"], f["tx_if_bits_1_0"]), ("FIL1", 1))
        self.assertEqual(f["filter1_name"], {"hex": "32 33 00 00", "as_ascii": "23..", "as_chirp_index": "..00"})
        self.assertEqual(f["filter2_name"]["as_chirp_index"], "500 ")
        h = out["active_record_head"]
        self.assertEqual(h, {"mode": "DIG", "cwdig_narrow": True, "fm_narrow": False, "byte0_bits_5_3_unnamed": 0,
                             "byte2_bits_3_0_unnamed": 0xA, "addr": "0146"})

    def test_filters_all_clear(self):
        f = radio_frontend.front_end(self.Reader({0x0078: 0xA0}))["filters"]
        self.assertEqual((f["dsp_dbf_on_yo3ggx"], f["op_filter1_chirp_00A3_bit0"], f["tx_if_filter_chirp"],
                          f["dsp_lpf_cutoff_chirp"], f["dsp_hpf_cutoff_chirp"]), (False, False, "CFIL", "1000 Hz", "100 Hz"))

    def test_filter_addresses_land_on_chirp_fields(self):
        """CHIRP's settings struct, counted byte by byte from image 00 (EEPROM 0066): dsp_nr/bpf at 2D, dsp_lpf at
        2E, dsp_hpf at 2F (the byte YO3GGX's meter select confirms at 0095), op_filter1 at 3D, tx_if_filter at 3E."""
        base = radio_frontend.IMAGE_BASE
        self.assertEqual((base + 0x2D, base + 0x2E, base + 0x2F, base + 0x3D, base + 0x3E),
                         (0x0093, 0x0094, 0x0095, 0x00A3, 0x00A4))
        self.assertEqual(radio_frontend.A_FILTER_NAMES, 0x1CE3)
        for a in radio_frontend.FILTER_READS:
            gale_rx.check_frame(radio_drivers.frame_read_eeprom(a))

    def test_raw_reads_the_settings_block_and_record_but_never_the_frequency(self):
        r = self.Reader(self.FILTER_MEM)
        out = radio_frontend.front_end(r, raw=True)
        self.assertTrue(all(len(x) <= 16 for x in r.asked), "every request holds at most 16 addresses")
        self.assertEqual(list(out["raw_settings_block"]), [f"{a:04X}" for a in range(0x0066, 0x00BA, 2)])
        self.assertEqual(out["raw_settings_block"]["00A2"], "0005")
        rec = [int(a, 16) - 0x0146 for a in out["raw_active_record"]]
        self.assertEqual(rec, [0, 2, 4, 6, 8, 10, 20, 22, 24, 26])
        asked = {a for req in r.asked for a in req}
        for off in (12, 14, 16, 18):
            self.assertNotIn(0x0146 + off, asked, "the record's freq and offset are never read")
        self.assertNotIn("raw_settings_block", radio_frontend.front_end(self.Reader(self.FILTER_MEM)))


class Dump(unittest.TestCase):
    """radio_frontend --dump: every sendable even address 0004-1FFE, BB only, at most 16 per request, paced,
    into a 0600 file that is never written over; only a count and a checksum are printed."""

    SECRET = 0x5A  # a made-up byte at every address: never printed

    class Reader(Decode.Reader):
        def __init__(self, mem, fail=()):
            super().__init__(mem)
            self.fail = list(fail)  # exceptions raised by the first requests, in order

        def read(self, addrs):
            assert 1 <= len(addrs) <= radio_frontend.MAX_PER_READ
            if self.fail:
                self.asked.append(list(addrs))
                raise self.fail.pop(0)
            return super().read(addrs)

    def setUp(self):
        base = os.environ.get("TMPDIR") or HERE
        self.dir = tempfile.mkdtemp(prefix="test_radio_frontend.", dir=base)
        self.mem = {a: self.SECRET for a in range(0x2000)}
        self.mem[0x0078] = 0xA0
        self.sleeps = []

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_dump(self, reader, path=None):
        return radio_frontend.dump(reader, path or os.path.join(self.dir, "d.json"), "test", sleep=self.sleeps.append)

    def test_reads_every_sendable_address_once(self):
        r = self.Reader(self.mem)
        path, count, digest, missing = self.run_dump(r)
        self.assertEqual(missing, [])
        asked = [a for req in r.asked for a in req]
        self.assertEqual(len(asked), len(set(asked)))
        every = set(range(0x0004, 0x2000, 2))
        never = {a for a in every if {a >> 8, a & 0xFF} & {0x08, 0xBE}}
        self.assertEqual(set(asked), every - never)
        self.assertEqual((count, len(never)), (3904, 190))
        self.assertNotIn(0x0000, asked)
        self.assertNotIn(0x0002, asked)
        with open(path) as f:
            doc = json.load(f)
        self.assertEqual(doc["count"], 3904)
        self.assertEqual(doc["pairs"]["0078"], "A05A")
        self.assertEqual(doc["never_sent"], [f"{a:04X}" for a in sorted(never)])
        self.assertEqual(doc["sha256"], digest)
        self.assertEqual(digest, radio_frontend.pairs_sha256(doc["pairs"]))
        self.assertEqual(doc["range"], "0004-1FFE")
        self.assertRegex(doc["started_utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_paced_between_requests(self):
        r = self.Reader(self.mem)
        self.run_dump(r)
        self.assertEqual(self.sleeps, [radio_frontend.DUMP_PACE_S] * (len(r.asked) - 1))
        self.assertGreater(radio_frontend.DUMP_PACE_S, 0)

    def test_never_writes_over_a_file(self):
        path = os.path.join(self.dir, "d.json")
        with open(path, "w") as f:
            f.write("before")
        r = self.Reader(self.mem)
        with self.assertRaises(FileExistsError):
            self.run_dump(r, path)
        self.assertEqual(r.asked, [], "nothing is read when the file is there")
        with open(path) as f:
            self.assertEqual(f.read(), "before")

    def test_a_directory_names_the_file(self):
        path, _count, _digest, _missing = self.run_dump(self.Reader(self.mem), self.dir)
        self.assertRegex(os.path.basename(path), r"^radio-eeprom-\d{8}T\d{6}Z\.json$")
        self.assertEqual(os.path.dirname(path), self.dir)

    def test_a_held_lock_is_tried_again(self):
        held = radio_drivers.CatError("a transmission is running on the unit (its transmit lock is held): nothing was sent")
        r = self.Reader(self.mem, fail=[held, held])
        _path, count, _digest, _missing = self.run_dump(r)
        self.assertEqual(count, 3904)
        self.assertEqual(self.sleeps[:2], [radio_frontend.DUMP_RETRY_WAIT_S] * 2)
        self.assertEqual(r.asked[0], r.asked[2], "the same request, sent again")

    def test_a_request_failing_every_try_is_read_one_address_at_a_time(self):
        r = self.Reader(self.mem, fail=[RuntimeError("gale-rx refused: CAT is not open")] * (radio_frontend.DUMP_TRIES + 1))
        path, count, _digest, missing = self.run_dump(r)
        self.assertEqual(r.asked[radio_frontend.DUMP_TRIES], [0x0004], "then one address at a time")
        self.assertEqual(missing, [0x0004], "the one read that failed once")
        self.assertEqual(count, 3903)
        with open(path) as f:
            doc = json.load(f)
        self.assertEqual((doc["no_answer"], doc["not_read"]), (["0004"], []))

    class EndsAt(Reader):
        """A radio that answers nothing from END on, as both stations' radios do from 1CF2."""
        END = 0x1CF2

        def read(self, addrs):
            if any(a >= self.END for a in addrs):
                self.asked.append(list(addrs))
                raise radio_drivers.CatError("no answer to Read EEPROM (1 of 2 bytes)")
            return super().read(addrs)

    def test_the_read_stops_where_the_radio_stops_answering(self):
        r = self.EndsAt(self.mem)
        path, count, digest, missing = self.run_dump(r)
        sent, _never = radio_frontend.dump_addrs()
        before = [a for a in sent if a < self.EndsAt.END]
        after = [a for a in sent if a >= self.EndsAt.END]
        self.assertEqual(count, len(before))
        self.assertEqual(missing, after)
        with open(path) as f:
            doc = json.load(f)
        self.assertEqual(doc["no_answer"], [f"{a:04X}" for a in after[:radio_frontend.DUMP_END_RUN]])
        self.assertEqual(doc["not_read"], [f"{a:04X}" for a in after[radio_frontend.DUMP_END_RUN:]])
        self.assertEqual(sorted(doc["pairs"]), [f"{a:04X}" for a in before])
        asked_after = {a for req in r.asked for a in req if a >= self.EndsAt.END}
        self.assertLessEqual(max(asked_after), after[radio_frontend.DUMP_END_RUN - 1] + 2 * radio_frontend.MAX_PER_READ,
                             "nothing is asked past the run that ends the read but its own requests")
        self.assertEqual(digest, radio_frontend.pairs_sha256(doc["pairs"]))

    def test_a_refused_address_is_not_tried_again(self):
        r = self.Reader(self.mem, fail=[Refused("no")])
        with self.assertRaises(Refused):
            self.run_dump(r)
        self.assertEqual(len(r.asked), 1)
        self.assertEqual(os.listdir(self.dir), [])

    def test_main_prints_only_count_and_checksum(self):
        import contextlib
        import io
        r = self.Reader(self.mem)
        saved = (radio_frontend.Unit, radio_frontend.DUMP_PACE_S)
        radio_frontend.Unit = lambda _env: r
        radio_frontend.DUMP_PACE_S = 0
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = radio_frontend.main(["--draws-unit", "/nonexistent.env", "--dump", self.dir])
        finally:
            radio_frontend.Unit, radio_frontend.DUMP_PACE_S = saved
        self.assertEqual(rc, 0)
        rep = json.loads(out.getvalue())
        self.assertEqual(sorted(rep), ["count", "file", "first_no_answer", "no_answer", "ok", "sha256"])
        self.assertEqual((rep["no_answer"], rep["first_no_answer"]), (0, None))
        self.assertEqual(rep["count"], 3904)
        self.assertNotIn("5A", out.getvalue().upper().replace(rep["sha256"].upper(), ""))
        with open(rep["file"]) as f:
            self.assertEqual(json.load(f)["via"], "draws-unit")

    def test_dump_and_raw_are_separate(self):
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            radio_frontend.main(["--draws-unit", "/nonexistent.env", "--dump", self.dir, "--raw"])


if __name__ == "__main__":
    unittest.main()
