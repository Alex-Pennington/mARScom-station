# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated radios for the radio drivers' tests (tools/radio_drivers.py), one per family.

A simulator takes the bytes a driver writes (feed) and returns the radio's answer. It keeps the
radio's state (frequency, mode code, data mode) and every frame it received. SimPort puts one in
memory behind the driver's port interface; PtyRadio puts one on a pty, for gale-rx run as a
process under --test-fakes. The frequencies the tests use are made-up test values.
"""
import os
import select
import threading
import time
import tty


class Sim:
    def __init__(self, freq=5_432_100, mode=None, mute=False, fault=None):
        self.freq, self.mute, self.fault = freq, mute, fault
        self.mode = mode if mode is not None else self.DEFAULT_MODE
        self.data = False
        self.frames = []
        self.wire = bytearray()
        self._buf = b""
        self.sets = 0

    def feed(self, b):
        self.wire += b
        self._buf += b
        out = b""
        while True:
            f = self.split()
            if f is None:
                return out
            self.frames.append(f)
            r = self.handle(f)
            if not self.mute and r:
                out += r

    def readback_hz(self):
        return self.freq + (1000 if self.fault == "wrong-readback" and self.sets else 0)


class SimYaesu5(Sim):
    """FT-817/857/897: 5-byte frames; 00 after each set; 03 answers 4 BCD bytes and the mode."""
    DEFAULT_MODE = 0x01

    def split(self):
        if len(self._buf) < 5:
            return None
        f, self._buf = self._buf[:5], self._buf[5:]
        return f

    def handle(self, f):
        op = f[4]
        if op == 0x01:
            d = "".join(f"{x >> 4}{x & 15}" for x in f[:4])
            self.freq, self.sets = int(d) * 10, self.sets + 1
            return b"\x00"
        if op == 0x07:
            self.mode, self.sets = f[0], self.sets + 1
            return b"\x00"
        if op == 0x03:
            d = f"{self.readback_hz() // 10:08d}"
            return bytes(int(d[i]) << 4 | int(d[i + 1]) for i in range(0, 8, 2)) + bytes([self.mode])
        if op == 0xE7:
            return b"\x05"
        if op == 0xF7:  # Read TX Status: one byte (FT-857D Note 4); ff unkeyed, as Har's FT-857D read
            st = getattr(self, "tx_status", 0xFF)  # None: silent
            return b"" if st is None else bytes([st])
        if op == 0x10:  # Read TX keyed state (issue #88): 00 unkeyed, F0 keyed
            k = getattr(self, "tx_keyed", 0x00)  # None: the radio is silent, as the FT-897D is
            return b"" if k is None else bytes([k])
        if op == 0xBD:  # Read TX metering: two bytes keyed, one (ff on Har's FT-857D) unkeyed
            return getattr(self, "tx_meter", b"\xff")
        return b""


class SimCIV(Sim):
    """Icom CI-V: echoes each frame (as the CI-V bus does), answers FB or FA, 03, 04 and 1A 06.
    Setting a mode turns data mode off, so data mode is set after the mode. At any address (addr: 94
    the IC-7300's, 66 the IC-746PRO's, 04 the four-byte IC-735's). fault "nak-data" NAKs a data mode set; "nak-1a06" NAKs every
    1A 06, read or set, as a radio with no data mode command would."""
    DEFAULT_MODE = 0x01

    def __init__(self, addr=0x94, ctrl=0xE0, echo=True, **kw):
        super().__init__(**kw)
        self.addr, self.ctrl, self.echo = addr, ctrl, echo

    def split(self):
        i = self._buf.find(b"\xfd")
        if i < 0:
            return None
        f, self._buf = self._buf[:i + 1], self._buf[i + 1:]
        return f

    def answer(self, body):
        return bytes([0xFE, 0xFE, self.ctrl, self.addr]) + bytes(body) + b"\xfd"

    def handle(self, f):
        out = f if self.echo else b""
        if len(f) < 6 or f[:2] != b"\xfe\xfe" or f[2] != self.addr:
            return out
        cmd, data = f[4], f[5:-1]
        size = 4 if self.addr == 0x04 else 5
        if cmd == 0x05 and len(data) == size:
            hz = 0
            for x in reversed(data):
                hz = hz * 100 + (x >> 4) * 10 + (x & 15)
            self.freq, self.sets = hz, self.sets + 1
            return out + self.answer([0xFB])
        if cmd == 0x06 and data:
            self.mode, self.data, self.sets = data[0], False, self.sets + 1
            return out + self.answer([0xFB])
        if cmd == 0x03 and not data:
            d = f"{self.readback_hz():0{2 * size}d}"
            pairs = [d[i:i + 2] for i in range(0, len(d), 2)][::-1]
            return out + self.answer([0x03] + [int(p[0]) << 4 | int(p[1]) for p in pairs])
        if cmd == 0x04 and not data:
            return out + self.answer([0x04, self.mode, 0x01])
        if cmd == 0x1A and data[:1] == b"\x06":
            if self.fault == "nak-1a06":
                return out + self.answer([0xFA])
            if len(data) == 1:
                return out + self.answer([0x1A, 0x06, 0x01 if self.data else 0x00, 0x01 if self.data else 0x00])
            if self.fault == "nak-data":
                return out + self.answer([0xFA])
            self.data = data[1] == 0x01
            return out + self.answer([0xFB])
        return out + self.answer([0xFA])


class SimAscii(Sim):
    """Kenwood or Yaesu ASCII CAT: sets answer nothing; reads answer "XX...;"; anything else "?;"."""
    DIGITS, MODE_CMD, DEFAULT_MODE = 11, "MD", "2"

    def split(self):
        i = self._buf.find(b";")
        if i < 0:
            return None
        f, self._buf = self._buf[:i + 1], self._buf[i + 1:]
        return f

    def handle(self, f):
        s = f.decode("ascii", "replace")[:-1]
        if s == "FA":
            return f"FA{self.readback_hz():0{self.DIGITS}d};".encode()
        if s.startswith("FA") and s[2:].isdigit() and len(s) == 2 + self.DIGITS:
            self.freq, self.sets = int(s[2:]), self.sets + 1
            return b""
        if s == self.MODE_CMD:
            return f"{self.MODE_CMD}{self.mode};".encode()
        if s.startswith(self.MODE_CMD) and len(s) == len(self.MODE_CMD) + 1:
            self.mode, self.sets = s[-1], self.sets + 1
            return b""
        if self.MODE_CMD == "MD" and s == "DA":
            return f"DA{int(self.data)};".encode()
        if self.MODE_CMD == "MD" and s in ("DA0", "DA1"):
            self.data = s == "DA1"
            return b""
        return b"?;"


class SimKenwood(SimAscii):
    DIGITS, MODE_CMD, DEFAULT_MODE = 11, "MD", "2"


class SimKenwoodOM(SimAscii):
    DIGITS, MODE_CMD, DEFAULT_MODE = 11, "OM0", "2"


class SimYaesuAscii(SimAscii):
    DIGITS, MODE_CMD, DEFAULT_MODE = 9, "MD0", "2"


class SimPCR(Sim):
    """Icom IC-PCR1500/PCR2500 (issue #172): ASCII lines ending in LF, answers ending in CR LF. H101 powers on
    (G000), H1? answers H101 or H100, G300 and G0? answer G000, K0 sets the frequency (G000), J41xx sets the
    squelch level (G000; J4100 opens it), I0? answers the squelch (I007 open, I004 closed) and I1? the signal (I1xx).
    Anything else answers G001. It cannot report its frequency. settle_s: a delay before each K0's answer (the radio's
    CAT time). fault "reject" answers every K0 with G001; "reject-identify" answers G0? with G001.

    auto_update: the radio was left in auto update (G301), as found on the radio on 2026-12-08: it streams status
    frames with no CR LF between them, and its answers come in that stream unterminated too. Ahead of every answer
    comes AUTO_STATUS (I0, I4, I1, I5, I2 and I6 frames, then two band scope NE1 frames); the first burst starts with
    the tail of a frame, as a flush cuts the stream. H101 gets no answer at all. G300 answers G000, one more status
    frame follows it (in flight), and auto update is off from then on. unsolicited counts the status frames sent."""
    DEFAULT_MODE = "01"
    AUTO_STATUS = "I080I480I1{sig:02X}I5{sig:02X}I280I680NE100" + "0" * 32 + "NE110" + "0" * 32
    AUTO_STATUS_FRAMES = 8
    AUTO_CUT_TAIL = "80"

    def __init__(self, settle_s=0.0, signal=0x20, squelch_open=False, auto_update=False, **kw):
        super().__init__(**kw)
        self.settle_s, self.signal, self.squelch_open = settle_s, signal, squelch_open
        self.auto_update, self.unsolicited = auto_update, 0
        self.power = False
        self.k0s = 0
        self.squelch_level = None  # the last J41xx's level, as two hex digits
        self._cut = True

    def split(self):
        i = self._buf.find(b"\n")
        if i < 0:
            return None
        f, self._buf = self._buf[:i + 1], self._buf[i + 1:]
        return f

    def handle(self, f):
        if not self.auto_update:
            return self.answer(f)
        status = (self.AUTO_CUT_TAIL if self._cut else "") + self.AUTO_STATUS.format(sig=self.signal)
        self._cut = False
        self.unsolicited += self.AUTO_STATUS_FRAMES
        s = f.decode("ascii", "replace").rstrip("\r\n")
        if s == "H101":
            return status.encode()  # no answer in auto update, as found
        r = self.answer(f).rstrip(b"\r\n")  # answers come unterminated in the stream
        if s == "G300":
            self.unsolicited += 1
            return status.encode() + r + f"I1{self.signal:02X}".encode()  # one more frame was in flight
        return status.encode() + r

    def answer(self, f):
        s = f.decode("ascii", "replace").rstrip("\r\n")

        def say(r):
            return r.encode() + b"\r\n"
        if s == "H101":
            self.power = True
            return say("G000")
        if s == "H1?":
            return say("H101" if self.power else "H100")
        if s == "G300":
            self.auto_update = False
            return say("G000")
        if s == "G0?":
            return say("G001" if self.fault == "reject-identify" else "G000")
        if s.startswith("K0") and len(s) == 18 and s[2:].isdigit():
            self.k0s += 1
            if self.settle_s:
                time.sleep(self.settle_s)
            if self.fault == "reject":
                return say("G001")
            self.freq, self.mode, self.sets = int(s[2:12]), s[12:14], self.sets + 1
            return say("G000")
        if s.startswith("J41") and len(s) == 5:
            self.squelch_level = s[3:]
            self.squelch_open = s[3:] == "00" or self.squelch_open
            return say("G000")
        if s == "I0?":
            return say("I007" if self.squelch_open else "I004")
        if s == "I1?":
            return say(f"I1{self.signal:02X}")
        return say("G001")


SIMS = {"yaesu-5byte": SimYaesu5, "icom-civ": SimCIV, "kenwood-ascii": SimKenwood, "kenwood-om": SimKenwoodOM,
        "yaesu-ascii": SimYaesuAscii, "icom-pcr": SimPCR}


class SimPort:
    """The driver's port interface (write, flush, read, reset_input_buffer, timeout, close) on a
    simulator in memory. read returns at once with what the radio has answered."""

    def __init__(self, sim):
        self.sim, self.pending, self.timeout, self.written = sim, bytearray(), None, bytearray()

    def write(self, b):
        self.written += b
        self.pending += self.sim.feed(bytes(b))
        return len(b)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.pending.clear()

    def read(self, n):
        r, self.pending = bytes(self.pending[:n]), self.pending[n:]
        return r

    def close(self):
        pass


class PtyRadio:
    """A simulator on a pty: gale-rx opens .path (the slave) as the radio's port."""

    def __init__(self, sim, delay=0.005):
        self.sim, self.delay = sim, delay
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self._stop = False
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while not self._stop:
            try:
                r, _, _ = select.select([self.master], [], [], 0.05)
                if not r:
                    continue
                b = os.read(self.master, 256)
            except OSError:
                time.sleep(0.05)
                continue
            out = self.sim.feed(b)
            if out:
                time.sleep(self.delay)
                try:
                    os.write(self.master, out)
                except OSError:
                    pass

    def close(self):
        self._stop = True
        self.t.join(1)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass
