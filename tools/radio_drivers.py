#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_drivers: the station controller's radio drivers (docs/station-controller.md, "Radio
drivers"). Physical layer, under the Data link: set a radio's frequency and mode by CAT, read
them back, and parse the radio's replies. Roadmap #18 decision D16: protocol families in the
controller's own code, and one data file per radio (plans/radios/<file>.json, installed as
/etc/greybeard-ale/radios/<file>.json beside the radio table).

  import radio_drivers
  spec = radio_drivers.parse_radio_file(data, "ft897d.json")
  drv = radio_drivers.open_driver(spec, path)          # or port=<an open port>, for tests
  hz, mode = drv.tune(hz, "DIG")                       # set, then read back; the caller compares

Families:
  yaesu-5byte    FT-817, FT-857, FT-897: 5-byte frames. gale-rx's FT-897D CAT code, moved here
                 unchanged in what it sends (FT-897D Operating Manual EH012M105, printed p.64-65).
  icom-civ       Icom CI-V: FE FE <radio> <controller> <cmd> [<sub>] <data> FD.
  kenwood-ascii  Kenwood and compatible Elecraft models: "FA<11 digits>;", "MD<n>;", optional "DA<n>;".
  kenwood-om     TS-890S and TS-990S: "FA<11 digits>;", "OM0D;" (upper sideband data on the main band).
  yaesu-ascii    FT-991, FT-991A, FTDX10, FT-891, FT-710: "FA<9 digits>;", "MD0<c>;".
  icom-pcr       Icom IC-PCR1500/PCR2500 (issue #172): ASCII lines ending in LF. SET-ONLY: the radio cannot
                 report its frequency, so its own G000 (accepted) or G001 (rejected) answer stands in for a
                 read back; read() and tune() refuse. Receive-only rows only: parse_radio_file refuses it on
                 a row that transmits. Command shapes from Icom's IC-PCR1500/PCR2500 Instruction Manual
                 pp.136-137, and Hamlib rigs/pcr (LGPL), as reference only and not as code.

The CI-V and Kenwood framing (preamble, addresses, end byte, BCD order, ACK and NAK bytes;
FA and MD command shapes) is taken, as reference only and not as code, from PC-ALE-PAL,
include/pal/radios/icom_civ.h and kenwood.h, Alex Pennington, MIT,
https://github.com/Alex-Pennington/PC-ALE-PAL. Nothing of it is imported or vendored. The
per-radio files record hardware test status and sources.

Safety, for every family:
  * Driver._write_frame is the only code that writes to a port. Its first act is guard(), the
    0xBE guard of tools/cat_guard.py, and then the family's allow-list (check_frame). No frame
    either refuses is written.
  * A family's allow-list is built from what the data file names, and the keying commands are
    refused in code whatever a data file says: Yaesu 5-byte opcode 08 (PTT on) in any byte
    position; CI-V command 1C (transmit); ASCII TX, RX and VX (VOX). The controller never keys.
    PTT is gale-key's hardware line.
  * Every tune is set, read back and compared: tune() returns what the radio reads back, and
    the controller compares it with what it set (tools/gale_rx.py, Runner.tune). A set-only family
    (set_only True) has no read back: its tune() and read() raise Refused, never a value.

Pure on import: no environment change, no thread, no file. pyserial is imported only when a
port is opened by path.
"""
import json
import re
import time
import threading
from functools import wraps

import cat_guard
import radio_mode


class Refused(Exception):
    """A frame or a request the driver will not send (gale-rx's Refused, exit 2)."""


class CatError(Exception):
    """The radio did not answer, answered wrong, or the port failed."""


# The controller tunes HF only, as gale-key does. Every family checks it.
FREQ_RANGE_HZ = (1_800_000, 29_999_990)
STATION_MODES = (radio_mode.DIG,)  # the controller works in DIG only: all digital traffic is USB
FILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\.json$")
BAUDS = (1200, 4800, 9600, 19200, 38400, 57600, 115200)
SETTLE_KEYS = ("resync_idle", "ack", "reply_quiet", "reply", "write", "after_set")
# A set-only family's settle_s also carries "cat": the CAT time from the set to its confirmation, p95 in seconds, as the
# receive-only walk's measure step gives it (issue #172), or null until the walk has measured it. Null means after_set
# is not measured either: the walk measures both together.
# The fixed scan slot also pays for the previous period's audio hand-over (p50 seconds, issue #180).
SET_ONLY_SETTLE_KEYS = SETTLE_KEYS + ("cat", "handover")
TUNE_STEPS = ("freq", "mode", "data")
FILE_KEYS = {"version", "model", "family", "tested", "tested_on", "address", "baud", "stop_bits", "modes",
             "read_modes", "tune_order", "settle_s", "quirks", "sources"}


def guard(frame):
    """THE ONE GUARD for every byte any family sends: bytes, with no 0xBE in any position
    (cat_guard.check_frame). Refused otherwise."""
    if not isinstance(frame, (bytes, bytearray)):
        raise Refused("a CAT frame is bytes")
    try:
        return cat_guard.check_frame(frame)
    except cat_guard.ForbiddenFrame as e:
        raise Refused(f"cat_guard: {e}")


def check_hz(hz, step=1):
    if not isinstance(hz, int) or isinstance(hz, bool):
        raise Refused("frequency must be an integer number of Hz")
    if not FREQ_RANGE_HZ[0] <= hz <= FREQ_RANGE_HZ[1]:
        raise Refused("frequency outside HF (1.8 to 29.99999 MHz): gale-rx tunes HF only")
    if hz % step:
        raise Refused(f"this radio sets frequency in {step} Hz steps")
    return hz


# ---- the port ----------------------------------------------------------------------------------

def open_serial(path, spec):
    """A pyserial port on path, opened as gale-rx has always opened the FT-897D's: RTS and DTR set
    False before open() (pyserial lowers them as its first act after open(2); the kernel raises
    them inside open(2) for a few ms, which user space cannot prevent), 8 data bits, no parity,
    the data file's stop bits and baud, no flow control, an advisory exclusive lock. HUPCL is
    left set, so the last close lowers both lines. Neither line is ever raised: no radio is keyed
    through them."""
    import serial  # pyserial
    s = serial.Serial()
    s.port = path
    s.baudrate = spec["baud"]
    s.bytesize = serial.EIGHTBITS
    s.parity = serial.PARITY_NONE
    s.stopbits = serial.STOPBITS_TWO if spec["stop_bits"] == 2 else serial.STOPBITS_ONE
    s.timeout = spec["settle_s"]["reply"]
    s.write_timeout = spec["settle_s"]["write"]
    s.xonxoff = s.rtscts = s.dsrdtr = False
    s.rts = False
    s.dtr = False
    s.exclusive = True
    try:
        s.open()
    except (serial.SerialException, OSError, ValueError) as e:
        raise CatError(f"CAT port open failed: {type(e).__name__}")
    return s


class Driver:
    """One radio's driver. _write_frame is the only code that writes to the port, and it sends
    nothing guard() or the family's check_frame refuses. A family sets set_freq, set_mode,
    data_setup and read; tune is the data file's order of those, then a read back."""

    family = None
    set_only = False  # True: the radio cannot report its dial; read() and tune() refuse (issue #172)
    offers_rx_status = False
    offers_eeprom_read = False
    offers_frontend_set = False
    offers_tx_meter = False

    def __init__(self, spec, path=None, port=None):
        self.spec = spec
        st = spec["settle_s"]
        self.resync_idle_s, self.ack_timeout_s = st["resync_idle"], st["ack"]
        self.reply_quiet_s, self.reply_timeout_s, self.after_set_s = st["reply_quiet"], st["reply"], st["after_set"]
        self.__port = port if port is not None else open_serial(path, spec)
        self._idle_until = time.monotonic() + self.resync_idle_s  # quiet line before the first block
        self.acks = 0  # acknowledgements received after set commands since open

    # -- the one write
    def _write_frame(self, frame):
        """THE ONLY WRITE, for every family. The 0xBE guard, then the allow-list, on every frame."""
        frame = self.check_frame(guard(frame))
        wait = getattr(self, "_idle_until", 0.0) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            n = self.__port.write(frame)
            self.__port.flush()
        except Exception as e:  # noqa: BLE001
            self._idle_until = time.monotonic() + self.resync_idle_s
            raise CatError(f"CAT write failed: {type(e).__name__}")
        if n != len(frame):
            self._idle_until = time.monotonic() + self.resync_idle_s
            raise CatError("CAT short write")

    def check_frame(self, frame):
        raise Refused("no family")

    # -- reads
    def _read(self, n, timeout=None, idle_on_short=True):
        try:
            self.__port.timeout = self.reply_timeout_s if timeout is None else timeout
            r = self.__port.read(n)
        except Exception as e:  # noqa: BLE001
            self._idle_until = time.monotonic() + self.resync_idle_s
            raise CatError(f"CAT read failed: {type(e).__name__}")
        if len(r) != n and idle_on_short:  # a timeout: idle before the next block
            self._idle_until = time.monotonic() + self.resync_idle_s
        return r

    def _read_until(self, end, limit, what):
        """Bytes up to and including the end byte, within the reply timeout; CatError otherwise."""
        out = bytearray()
        deadline = time.monotonic() + self.reply_timeout_s
        while len(out) < limit:
            left = deadline - time.monotonic()
            b = self._read(1, max(0.01, left), idle_on_short=False) if left > 0 else b""
            if not b:
                self._idle_until = time.monotonic() + self.resync_idle_s
                raise CatError(f"no answer to {what}")
            out += b
            if b[0] == end:
                return bytes(out)
        self._idle_until = time.monotonic() + self.resync_idle_s
        self._flush_input()
        raise CatError(f"{what} reply too long")

    def _check_quiet(self, what, timeout=None):
        """After a reply: nothing more may follow. A further byte means the reply was shifted."""
        extra = self._read(16, self.reply_quiet_s if timeout is None else timeout, idle_on_short=False)
        if extra:
            self._idle_until = time.monotonic() + self.resync_idle_s
            self._flush_input()
            raise CatError(f"{what} reply misaligned: {len(extra)} byte(s) followed it")

    def _flush_input(self):
        try:
            self.__port.reset_input_buffer()
        except Exception as e:  # noqa: BLE001
            raise CatError(f"CAT port failed: {type(e).__name__}")

    def close(self):
        try:
            self.__port.close()
        except Exception:  # noqa: BLE001
            pass

    # -- the generic driver
    def mode_entry(self, mode):
        m = self.spec["modes"].get(mode)
        if m is None:
            raise Refused(f"gale-rx sets {', '.join(sorted(self.spec['modes']))} only: never {mode}")
        return m

    def data_setup(self, mode):
        """The data file's data-mode set-up for mode, in order (none for a family whose data mode is
        a mode of its own)."""
        for e in self.mode_entry(mode)["data"]:
            self.send_data(e)

    def tune(self, hz, mode):
        """The data file's tune order (frequency, mode, data set-up, in the order the radio needs),
        then a read back: (hz, mode name) as the radio reports them. The caller compares."""
        self.mode_entry(mode)
        for step in self.spec["tune_order"]:
            if step == "freq":
                self.set_freq(hz)
            elif step == "mode":
                self.set_mode(mode)
            else:
                self.data_setup(mode)
        return self.read()

    def mode_name(self, code):
        """The station mode a read-back code stands for: a station mode whose code it is and whose
        data set-up reads back as set, else the data file's read_modes name, else RAW<code>."""
        for m, e in sorted(self.spec["modes"].items()):
            if e["code"] == code and all(self.data_ok(d) for d in e["data"]):
                return m
        return self.spec["read_modes"].get(code, f"RAW{code}")

    def settable(self, hz, mode):
        """None when (hz, mode) can be sent; the reason otherwise. Builds frames, sends nothing."""
        try:
            for f in self.frames_for(hz, mode):
                self.check_frame(guard(f))
        except Refused as e:
            return str(e)
        return None

    def diag(self):
        return {"acks": self.acks}


# ---- Yaesu 5-byte CAT (FT-817, FT-857, FT-897) -----------------------------------------------
# FT-897D Operating Manual EH012M105, printed p.64 (CAT Data Protocol, PDF p.66) and p.65 (Opcode
# Command Chart, Notes 1-5, PDF p.67), by the page footers (printed N is PDF N+2). Moved from
# tools/gale_rx.py; what it sends is unchanged.
OP_SET_FREQ = 0x01
OP_SET_MODE = 0x07
OP_READ_FREQ_MODE = 0x03
OP_READ_RX_STATUS = 0xE7
# The EEPROM read, BB: MSB LSB 00 00 BB, two bytes back (the addressed byte and the next). Not in
# the manual's chart (p.65); docs/yaesu-cat-undocumented.md, and Hamlib's FT-857/897 backends send
# it with the address's low bit cleared (rigs/yaesu/ft857.c ft857_read_eeprom, ft897.c
# ft897_read_eeprom). A literal, never computed: BC (the EEPROM write) is one above it, and BE (the
# factory reset) three. BE is in no allow-list and no code here builds it; BC is below.
OP_READ_EEPROM = 0xBB
# The addresses a read may name: even, as Hamlib reads, and never 0000-0003 (a disturbed value
# there makes the CPU reinitialise the EEPROM: docs/yaesu-cat-undocumented.md, "Rules for BC").
EEPROM_READ_RANGE = (0x0004, 0x1FFE)
# The EEPROM write, BC: MSB LSB D1 D2 BC writes D1 to the address and D2 to the next one; no reply
# (docs/yaesu-cat-undocumented.md, "Rules for BC"). A literal, never computed: BE (the factory reset) is
# one above it. Allowed only for an FT-857 or FT-897, and only at the front-end addresses below (issue
# #116, Alex 2026-12-03: "Read, and set by BC"): every other address is refused, 0000-0003 among them.
OP_WRITE_EEPROM = 0xBC
WRITE_EEPROM_SETTLE_S = 0.3  # the radio's time to store the pair before the next frame
# The front end's own bits, by the even address of the pair they sit in (the byte at that address; its
# neighbour is never changed): NB (006A bit 5), AGC on (00A8 bit 5) and the IPO and ATT bits (5 and 4) of
# the third byte of each of the 16 band records of VFO A and of VFO B. AGC mode (006A bits 1-0) is not
# here: its codes are in dispute between the sources until a panel look proves them.
_VFO_RECORD_BASE = {"A": 0x00BA, "B": 0x027A}
_RECORD_BYTES = 28
# Menu 037 is in the SECOND byte. No bits of 007C may change.
DIG_PAIR, DIG_MASK = 0x007C, 0x7F
FRONTEND_MASKS = {0x006A: 0x20, 0x00A8: 0x20, DIG_PAIR: 0}
for _vfo, _base in _VFO_RECORD_BASE.items():
    for _i in range(16):
        FRONTEND_MASKS[_base + _RECORD_BYTES * _i + 2] = 0x30
FRONTEND_MODEL_RE = re.compile(r"\bFT-8[59]7")  # the data file's model: FT-857 or FT-897, never the FT-817
# The transmit meters, FT-857 and FT-897 only (docs/yaesu-cat-undocumented.md, "The TX meters"). F7,
# Read TX Status, is documented: FT-857D Operating Manual, chart p.117 and Note 4 p.118; FT-897D
# Operating Manual, chart and Note 4 p.64. One byte: bits 3-0 PO, bit 6 HI SWR, bit 7 PTT (FT-857D
# Note 4: 0 = transmitting). BD, Read TX metering, is undocumented: two bytes of nibbles while the
# radio transmits, one byte otherwise. Both literals, never computed: BE (the factory reset) is BD + 1.
OP_READ_TX_STATUS = 0xF7
OP_READ_TX_METER = 0xBD
# Opcode 10, Read TX keyed state (issue #88): one byte, 00 unkeyed and F0 keyed on the FT-817 (the paste
# in docs/yaesu-cat-undocumented.md). Undocumented, read only, a literal. Taken like F7 and BD.
OP_READ_TX_KEYED = 0x10
TX_KEYED_UNKEYED, TX_KEYED_KEYED = 0x00, 0xF0
TX_METER_MODEL_RE = re.compile(r"\bFT-8[59]7")  # the data file's model: FT-857 or FT-897, never the FT-817
ALLOWED_OPCODES = frozenset({OP_SET_FREQ, OP_SET_MODE, OP_READ_FREQ_MODE, OP_READ_RX_STATUS, OP_READ_EEPROM,
                             OP_READ_TX_STATUS, OP_READ_TX_METER, OP_READ_TX_KEYED, OP_WRITE_EEPROM})
TX_METER_OPCODES = frozenset({OP_READ_TX_STATUS, OP_READ_TX_METER, OP_READ_TX_KEYED})
PTT_ON = 0x08  # never sent, in any byte position
FRAME_READ_FREQ_MODE = bytes([0, 0, 0, 0, OP_READ_FREQ_MODE])
FRAME_READ_RX_STATUS = bytes([0, 0, 0, 0, OP_READ_RX_STATUS])
FRAME_READ_TX_STATUS = bytes([0, 0, 0, 0, OP_READ_TX_STATUS])
FRAME_READ_TX_METER = bytes([0, 0, 0, 0, OP_READ_TX_METER])
FRAME_READ_TX_KEYED = bytes([0, 0, 0, 0, OP_READ_TX_KEYED])


def offers_tx_meter(spec):
    """True when the radio's data file names a yaesu-5byte FT-857 or FT-897: the radios whose TX
    meter frames (F7, BD) the allow-list takes."""
    return (isinstance(spec, dict) and spec.get("family") == "yaesu-5byte"
            and bool(TX_METER_MODEL_RE.search(str(spec.get("model") or ""))))


def decode_tx_status(b):
    """F7's one byte, by FT-857D Note 4: po (bits 3-0), hi_swr (bit 6), ptt_tx (bit 7 clear). hi_swr
    is None unless ptt_tx: the radio reads every bit set when it is not transmitting."""
    ptt_tx = not b & 0x80
    return {"ptt_tx": ptt_tx, "po": b & 0x0F, "hi_swr": bool(b & 0x40) if ptt_tx else None}


def decode_tx_keyed(b):
    """Opcode 10's one byte: True for F0 (keyed), False for 00 (unkeyed), None for any other value (the
    reply is not in the documented form on this radio: it is recorded, never taken as a state)."""
    if b == TX_KEYED_KEYED:
        return True
    if b == TX_KEYED_UNKEYED:
        return False
    return None


def decode_tx_meter(b0, b1):
    """BD's two bytes under Hamlib 4.6.2's ft897.c names: b0 PWR (high) and ALC (low), b1 SWR (high)
    and MOD (low). The layout measured on Har's FT-857D (docs/yaesu-cat-undocumented.md)."""
    return {"pwr": b0 >> 4, "alc": b0 & 0x0F, "swr": b1 >> 4, "mod": b1 & 0x0F}


def freq_bcd(hz):
    """Hz as Set Frequency's 4 packed-BCD bytes, 10 Hz units, most significant first
    (OM p.65: 01 42 34 56 = 14.23456 MHz)."""
    check_hz(hz)
    if hz % 10:
        raise Refused("the FT-897D sets frequency in 10 Hz steps")
    d = f"{hz // 10:08d}"
    return bytes(int(d[i]) << 4 | int(d[i + 1]) for i in range(0, 8, 2))


def bcd_freq(b):
    digits = ""
    for x in b:
        hi, lo = x >> 4, x & 0x0F
        if hi > 9 or lo > 9:
            raise ValueError("not BCD")
        digits += f"{hi}{lo}"
    return int(digits) * 10


def yaesu5_check_frame(frame, set_codes, tx_meter=False, frontend_set=False):
    """The frame as bytes when gale-rx may send it; raises Refused otherwise. The 5-byte family's
    allow-list: opcodes 01, 07, 03, E7 and BB with exactly the parameters they take; BC (the EEPROM write) only
    with frontend_set (an FT-857 or FT-897) and only at an address of FRONTEND_MASKS; F7 and BD as
    the exact frames 00 00 00 00 F7, 00 00 00 00 BD and 00 00 00 00 10, and only with tx_meter (an FT-857 or FT-897
    data file); set mode only
    to a code the data file names, read EEPROM (BB) only at an even address in EEPROM_READ_RANGE,
    and no byte 08 (PTT on) in any position, which holds even if the radio and the controller lose
    frame alignment. FM (P1 = 08) and frequencies whose packed BCD holds a 08 byte are refused for
    the same reason. The caller has run guard() first."""
    frame = bytes(frame)
    if len(frame) != 5:
        raise Refused(f"a CAT frame is 5 bytes, not {len(frame)}")
    op, p = frame[4], frame[:4]
    if op not in ALLOWED_OPCODES:
        raise Refused(f"opcode {op:02X} is not in the receive allow-list (01, 07, 03, E7, BB, F7, BD, 10, BC)")
    if op == OP_WRITE_EEPROM and not frontend_set:
        raise Refused("opcode BC (EEPROM write) is taken for an FT-857 or FT-897 only")
    if op in TX_METER_OPCODES and not tx_meter:
        raise Refused(f"opcode {op:02X} (a TX meter read) is taken for an FT-857 or FT-897 only")
    if PTT_ON in frame:
        raise Refused("frame carries byte 08 (PTT on) and is refused in any position")
    if op in (OP_READ_FREQ_MODE, OP_READ_RX_STATUS, OP_READ_TX_STATUS, OP_READ_TX_METER, OP_READ_TX_KEYED):
        if p != b"\x00\x00\x00\x00":
            raise Refused(f"opcode {op:02X} takes four zero parameter bytes")
    elif op == OP_READ_EEPROM:
        check_eeprom_addr(p[0] << 8 | p[1])
        if p[2:] != b"\x00\x00":
            raise Refused("read EEPROM (BB): P3 and P4 must be zero")
    elif op == OP_WRITE_EEPROM:
        addr = p[0] << 8 | p[1]
        if addr == DIG_PAIR and p[3] & DIG_MASK > 100:
            raise Refused("DIG GAIN must be 0 to 100")
        if addr not in FRONTEND_MASKS:
            raise Refused("write EEPROM (BC): the address is not one of the front end's (issue #116)")
    elif op == OP_SET_MODE:
        if p[0] not in set_codes or p[1:] != b"\x00\x00\x00":
            raise Refused("set mode: P1 must be DIG (0A), P2-P4 zero: gale-rx never sets SSB")
    elif op == OP_SET_FREQ:
        try:
            hz = bcd_freq(p)
        except ValueError:
            raise Refused("set frequency: parameters are not packed BCD")
        if not FREQ_RANGE_HZ[0] <= hz <= FREQ_RANGE_HZ[1]:
            raise Refused("set frequency: outside HF")
    return frame


def check_eeprom_addr(addr):
    """addr when a read of it may be sent: an int, even, inside EEPROM_READ_RANGE. Refused otherwise."""
    if not isinstance(addr, int) or isinstance(addr, bool):
        raise Refused("read EEPROM: the address is an integer")
    if not EEPROM_READ_RANGE[0] <= addr <= EEPROM_READ_RANGE[1]:
        raise Refused(f"read EEPROM: the address must be {EEPROM_READ_RANGE[0]:04X} to {EEPROM_READ_RANGE[1]:04X} "
                      "(0000-0003 are never touched)")
    if addr % 2:
        raise Refused("read EEPROM: the address must be even (the radio answers the pair from it)")
    return addr


def frame_read_eeprom(addr):
    """MSB LSB 00 00 BB, for an address check_eeprom_addr allows."""
    check_eeprom_addr(addr)
    return bytes([addr >> 8, addr & 0xFF, 0, 0, OP_READ_EEPROM])


def frame_write_eeprom(addr, d1, d2):
    """MSB LSB D1 D2 BC, for a front-end address (FRONTEND_MASKS) only. The caller has merged the
    front-end bits into the byte it read there and passes the neighbour byte as it read it."""
    if addr not in FRONTEND_MASKS:
        raise Refused("write EEPROM (BC): the address is not one of the front end's (issue #116)")
    if not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in (d1, d2)):
        raise Refused("write EEPROM (BC): the data are two bytes")
    if addr == DIG_PAIR and d2 & DIG_MASK > 100:
        raise Refused("DIG GAIN must be 0 to 100")
    return bytes([addr >> 8, addr & 0xFF, d1, d2, OP_WRITE_EEPROM])


def check_dig_write(driver, d1, d2):
    """Consume the preceding BB read. Preserve FM MIC GAIN and the unnamed high bit."""
    pair = getattr(driver, "_dig_pair", None)
    driver._dig_pair = None
    if not pair or pair[1] is None or d1 != pair[0] or (d2 ^ pair[1]) & ~DIG_MASK:
        raise Refused("DIG GAIN requires a matching read of 007C and unchanged neighbour bits")


def merge_frontend(addr, pair, bits):
    """The pair to write to addr: the byte read there with only its front-end bits (FRONTEND_MASKS[addr])
    set from bits, and the neighbour byte exactly as read. bits: {bit number: 0 or 1}; a bit outside the
    mask is refused. Returns (d1, d2)."""
    mask = FRONTEND_MASKS.get(addr)
    if mask is None:
        raise Refused("write EEPROM (BC): the address is not one of the front end's (issue #116)")
    d1, d2 = pair
    for n, v in bits.items():
        if not isinstance(n, int) or not 0 <= n <= 7 or not mask >> n & 1 or v not in (0, 1):
            raise Refused(f"write EEPROM (BC): bit {n} of {addr:04X} is not a front-end bit")
        d1 = (d1 & ~(1 << n) & 0xFF) | (v << n)
    return d1, d2


def offers_frontend_set(spec):
    """True when the radio's data file names a yaesu-5byte FT-857 or FT-897: the radios whose EEPROM
    front-end bits the allow-list lets BC write."""
    return (isinstance(spec, dict) and spec.get("family") == "yaesu-5byte"
            and bool(FRONTEND_MODEL_RE.search(str(spec.get("model") or ""))))


def frame_set_freq(hz):
    return bytes(freq_bcd(hz)) + bytes([OP_SET_FREQ])


def yaesu5_frame_set_mode(mode, modes):
    """modes: {station mode: P1 byte}, from the data file."""
    if mode not in modes:
        raise Refused("gale-rx sets DIG only: never USB or LSB")
    return bytes([modes[mode], 0, 0, 0, OP_SET_MODE])


def cat_transaction(method):
    """Keep complete request/reply sequences indivisible against the passive meter."""
    @wraps(method)
    def run(self, *args, **kwargs):
        with self.cat_lock:
            return method(self, *args, **kwargs)
    return run


class Yaesu5(Driver):
    """The FT-817/857/897 5-byte CAT: gale-rx's CatPort, moved. Receive commands only."""

    family = "yaesu-5byte"
    offers_rx_status = True
    offers_eeprom_read = True

    def __init__(self, spec, path=None, port=None):
        super().__init__(spec, path, port)
        self.cat_lock = threading.RLock()
        self.offers_tx_meter = offers_tx_meter(spec)
        self.offers_frontend_set = offers_frontend_set(spec)
        self.set_codes = {m: int(e["code"], 16) for m, e in spec["modes"].items()}
        self.mode_mask = int(spec["quirks"]["mode_mask"], 16)
        self.ack_byte = spec["quirks"]["ack_byte"]
        self.last_mode_byte = 0

    def check_frame(self, frame):
        return yaesu5_check_frame(frame, set(self.set_codes.values()), self.offers_tx_meter, self.offers_frontend_set)

    def frame_set_mode(self, mode):
        return yaesu5_frame_set_mode(mode, self.set_codes)

    def frames_for(self, hz, mode):
        return [frame_set_freq(hz), self.frame_set_mode(mode)]

    def _read_ack(self):
        """The one acknowledgement byte the radio sends after a set command, if it comes. The manual
        does not say so; Hamlib's FT-897 backend reads one byte after every command it sends
        (rigs/yaesu/ft897.c, ft897_send_cmd and ft897_send_icmd call ft817_read_ack), and munin's
        first live start showed the effect: a late acknowledgement sat ahead of the 03 reply and
        shifted it by one byte. None arriving is not an error."""
        if not self.ack_byte:
            return
        if self._read(1, self.ack_timeout_s, idle_on_short=False):
            self.acks += 1

    @cat_transaction
    def set_freq(self, hz):
        self._write_frame(frame_set_freq(hz))
        self._read_ack()

    @cat_transaction
    def set_mode(self, mode):
        self._write_frame(self.frame_set_mode(mode))
        self._read_ack()

    @cat_transaction
    def read_freq_mode(self):
        """(hz, mode byte as received) from Read Frequency & Mode (03, p.65 Note 5): four packed-BCD
        bytes, most significant first, then the mode. Never reports the reply bytes."""
        self._flush_input()
        self._write_frame(FRAME_READ_FREQ_MODE)
        r = self._read(5)
        if len(r) != 5:
            raise CatError(f"no answer to Read Frequency & Mode ({len(r)} of 5 bytes)")
        self._check_quiet("Read Frequency & Mode")
        try:
            return bcd_freq(r[:4]), r[4]
        except ValueError:
            raise CatError("Read Frequency & Mode answer is not BCD")

    @cat_transaction
    def read_rx_status(self):
        """The one-byte Read RX Status (E7) answer (p.65 Note 3): bits 3-0 the S-meter, bit 7 the
        squelch status, 0 = squelch off (signal present), 1 = squelch on (no signal)."""
        self._flush_input()
        self._write_frame(FRAME_READ_RX_STATUS)
        r = self._read(1)
        if len(r) != 1:
            raise CatError("no answer to Read RX Status")
        self._check_quiet("Read RX Status")
        return r[0]

    @cat_transaction
    def read_eeprom(self, addr):
        """The two bytes the radio answers to Read EEPROM (BB) at addr: the byte at addr, then the
        one at addr + 1. Read only: the frame passes the guard and the allow-list like every other."""
        self._dig_pair = None
        frame = frame_read_eeprom(addr)
        self._flush_input()
        self._write_frame(frame)
        r = self._read(2)
        if len(r) != 2:
            raise CatError(f"no answer to Read EEPROM ({len(r)} of 2 bytes)")
        self._check_quiet("Read EEPROM")
        if addr == DIG_PAIR:
            self._dig_pair = bytes(r)
        return bytes(r)

    @cat_transaction
    def write_eeprom(self, addr, d1, d2):
        """THE EEPROM WRITE (BC), for the front end only: d1 to addr, d2 to the next byte. The frame passes
        guard() (no BE) and the allow-list (an FT-857 or FT-897, a front-end address). No reply comes; an
        acknowledgement byte, when the radio sends one, is read and dropped. The caller read the pair first
        and re-reads it after (tools/frontend_set.py)."""
        frame = frame_write_eeprom(addr, d1, d2)
        if addr == DIG_PAIR:
            check_dig_write(self, d1, d2)
        self._flush_input()
        self._write_frame(frame)
        time.sleep(WRITE_EEPROM_SETTLE_S)
        self._read(1, self.ack_timeout_s, idle_on_short=False)
        self._flush_input()

    @cat_transaction
    def read_tx_meter(self):
        """One read of the TX meters, read only: F7, then BD only while F7 says the radio transmits
        (BD's reply is two bytes then, one otherwise, and the count is fixed before the read, as
        Hamlib reads the FT-817 and draws-txmeter reads the FT-857D). Returns decode_tx_status's
        fields, BD's (None when not read) and the reply bytes as hex. A short reply raises CatError."""
        if not self.offers_tx_meter:
            raise Refused("this radio's data file names no FT-857 or FT-897: no TX meter read")
        self._flush_input()
        self._write_frame(FRAME_READ_TX_STATUS)
        r = self._read(1)
        if len(r) != 1:
            raise CatError("no answer to Read TX Status")
        self._check_quiet("Read TX Status")
        out = dict(decode_tx_status(r[0]), pwr=None, alc=None, swr=None, mod=None, hex=r.hex())
        if not out["ptt_tx"]:
            return out
        self._flush_input()
        self._write_frame(FRAME_READ_TX_METER)
        m = self._read(2)
        if len(m) != 2:
            raise CatError(f"no answer to Read TX metering ({len(m)} of 2 bytes)")
        self._check_quiet("Read TX metering")
        out.update(decode_tx_meter(m[0], m[1]), hex=r.hex() + " " + m.hex())
        return out

    @cat_transaction
    def read_tx_probe(self):
        """One read each of opcode 10 (keyed state), F7 (TX status) and BD (TX metering), read only,
        for the characterisation of issue #88 (docs/yaesu-cat-undocumented.md, "Opcode 10 and BD on
        the FT-897D"). Each read is its own: a radio that does not answer 10 (the FT-897D does not)
        still has F7 and BD read, and the silence is the record. BD's reply length is fixed before
        the read, by F7's PTT bit as in read_tx_meter: two bytes when F7 says transmitting, one
        otherwise. Returns {"keyed": 10's decode (True, False, or None for no answer or another
        value), "keyed_hex": the bytes that came, "" for none, "f7": decode_tx_status's fields plus
        "hex" (None and "" when F7 did not answer), "bd": {"hex", and decode_tx_meter's fields when
        two bytes came}}. Only a reply left unread behind a read raises CatError (the port is not
        quiet)."""
        if not self.offers_tx_meter:
            raise Refused("this radio's data file names no FT-857 or FT-897: no TX read")
        self._flush_input()
        self._write_frame(FRAME_READ_TX_KEYED)
        k = self._read(1)
        self._check_quiet("Read TX keyed state")
        self._flush_input()
        self._write_frame(FRAME_READ_TX_STATUS)
        f = self._read(1)
        self._check_quiet("Read TX Status")
        f7 = dict(decode_tx_status(f[0]), hex=f.hex()) if len(f) == 1 else {"ptt_tx": None, "po": None,
                                                                              "hi_swr": None, "hex": ""}
        n = 2 if f7["ptt_tx"] else 1
        self._flush_input()
        self._write_frame(FRAME_READ_TX_METER)
        m = self._read(n)
        self._check_quiet("Read TX metering")
        bd = {"hex": m.hex()}
        if len(m) == 2:
            bd.update(decode_tx_meter(m[0], m[1]))
        return {"keyed": decode_tx_keyed(k[0]) if len(k) == 1 else None, "keyed_hex": k.hex(), "f7": f7, "bd": bd}

    def send_data(self, e):
        raise Refused("the 5-byte family has no data-mode command: DIG is a mode")

    def data_ok(self, e):
        return False

    def read(self):
        """(hz, mode name). The mode byte may carry a flag in bit 7 (p.65 Note 5); Hamlib's FT-897
        backend masks it off (ft897_get_mode: fm_status[4] & 0x7f), and so does this, by the data
        file's mode_mask."""
        hz, mb = self.read_freq_mode()
        self.last_mode_byte = mb
        return hz, self.mode_name(f"{mb & self.mode_mask:02X}")

    def diag(self):
        return {"mode_flag_bit7": bool(self.last_mode_byte & 0x80), "acks": self.acks}


# ---- Icom CI-V --------------------------------------------------------------------------------
CIV_PRE, CIV_END, CIV_ACK, CIV_NAK = 0xFE, 0xFD, 0xFB, 0xFA
CIV_SET_FREQ, CIV_SET_MODE, CIV_READ_FREQ, CIV_READ_MODE = 0x05, 0x06, 0x03, 0x04
CIV_DATA = (0x1A, 0x06)  # the data mode command (command 1A, sub-command 06): the only 1A allowed
CIV_TRANSMIT = 0x1C  # never sent


def civ_bcd(hz, n):
    """Hz as n BCD bytes, least significant pair first (14.250 MHz -> 00 00 25 14 00)."""
    d = f"{hz:0{2 * n}d}"
    if len(d) != 2 * n:
        raise Refused("frequency too large for the radio's CI-V field")
    pairs = [d[i:i + 2] for i in range(0, 2 * n, 2)][::-1]
    return bytes(int(p[0]) << 4 | int(p[1]) for p in pairs)


def civ_freq(b):
    hz = 0
    for x in reversed(b):
        hi, lo = x >> 4, x & 0x0F
        if hi > 9 or lo > 9:
            raise ValueError("not BCD")
        hz = hz * 100 + hi * 10 + lo
    return hz


class IcomCIV(Driver):
    family = "icom-civ"

    def __init__(self, spec, path=None, port=None):
        super().__init__(spec, path, port)
        self.addr = int(spec["address"], 16)
        self.ctrl = int(spec["quirks"]["controller_address"], 16)
        self.freq_bytes = spec["quirks"]["freq_bytes"]
        self.set_payloads = {bytes.fromhex(e["code"]) for e in spec["modes"].values()}
        self.data_sets = {bytes.fromhex(d["set"]) for e in spec["modes"].values() for d in e["data"]}
        self.data_reads = {bytes.fromhex(d["read"]) for e in spec["modes"].values() for d in e["data"]}

    def frame(self, body):
        return bytes([CIV_PRE, CIV_PRE, self.addr, self.ctrl]) + bytes(body) + bytes([CIV_END])

    def check_frame(self, frame):
        frame = bytes(frame)  # guard() has run: Driver._write_frame, settable
        if len(frame) < 6 or frame[:2] != b"\xfe\xfe" or frame[-1] != CIV_END:
            raise Refused("a CI-V frame is FE FE <radio> <controller> <command> ... FD")
        if frame[2] != self.addr or frame[3] != self.ctrl:
            raise Refused("a CI-V frame names this radio and this controller only")
        body = frame[4:-1]
        if CIV_PRE in body or CIV_END in body:
            raise Refused("FE or FD inside a CI-V frame")
        cmd, data = body[0], body[1:]
        if cmd == CIV_TRANSMIT:
            raise Refused("CI-V command 1C (transmit) is refused: the controller never keys")
        if cmd in (CIV_READ_FREQ, CIV_READ_MODE):
            if data:
                raise Refused(f"CI-V command {cmd:02X} takes no data")
        elif cmd == CIV_SET_FREQ:
            if len(data) != self.freq_bytes:
                raise Refused("set frequency: wrong length")
            try:
                hz = civ_freq(data)
            except ValueError:
                raise Refused("set frequency: not BCD")
            if not FREQ_RANGE_HZ[0] <= hz <= FREQ_RANGE_HZ[1]:
                raise Refused("set frequency: outside HF")
        elif cmd == CIV_SET_MODE:
            if bytes(data) not in self.set_payloads:
                raise Refused("set mode: only a mode the data file names")
        elif tuple(body[:2]) == CIV_DATA:
            if bytes(body) not in self.data_sets | self.data_reads:
                raise Refused("data mode: only the data file's set-up")
        else:
            raise Refused(f"CI-V command {cmd:02X} is not in the allow-list (03, 04, 05, 06, 1A 06)")
        return frame

    def frames_for(self, hz, mode):
        e = self.mode_entry(mode)
        check_hz(hz)
        out = [self.frame(bytes([CIV_SET_FREQ]) + civ_bcd(hz, self.freq_bytes)),
               self.frame(bytes([CIV_SET_MODE]) + bytes.fromhex(e["code"]))]
        return out + [self.frame(bytes.fromhex(d["set"])) for d in e["data"]]

    def reply(self, what):
        """The radio's next frame to the controller, skipping the echo of what was sent (the CI-V
        bus echoes every frame; USB echo is a menu setting) and any other station's frame."""
        for _ in range(8):
            f = self._read_until(CIV_END, 64, what)
            i = f.rfind(b"\xfe\xfe")
            if i < 0 or len(f) - i < 6:
                continue
            f = f[i:]
            if f[2] == self.ctrl and f[3] == self.addr:
                return f[4:-1]
        raise CatError(f"no answer to {what}")

    def _ask(self, body, what):
        self._flush_input()
        self._write_frame(self.frame(body))
        r = self.reply(what)
        if r[:1] == bytes([CIV_NAK]):
            raise CatError(f"the radio refused {what} (NAK)")
        return r

    def _set(self, body, what):
        r = self._ask(body, what)
        if r != bytes([CIV_ACK]):
            raise CatError(f"{what}: no acknowledgement")
        self.acks += 1
        if self.after_set_s:
            time.sleep(self.after_set_s)

    def set_freq(self, hz):
        check_hz(hz)
        self._set(bytes([CIV_SET_FREQ]) + civ_bcd(hz, self.freq_bytes), "set frequency")

    def set_mode(self, mode):
        self._set(bytes([CIV_SET_MODE]) + bytes.fromhex(self.mode_entry(mode)["code"]), "set mode")

    def send_data(self, e):
        self._set(bytes.fromhex(e["set"]), "data mode set-up")

    def data_ok(self, e):
        r = self._ask(bytes.fromhex(e["read"]), "read data mode")
        return r == bytes.fromhex(e["expect"])

    def read(self):
        r = self._ask(bytes([CIV_READ_FREQ]), "read frequency")
        if r[:1] != bytes([CIV_READ_FREQ]) or len(r) != 1 + self.freq_bytes:
            raise CatError("read frequency: answer misshapen")
        try:
            hz = civ_freq(r[1:])
        except ValueError:
            raise CatError("read frequency: answer is not BCD")
        m = self._ask(bytes([CIV_READ_MODE]), "read mode")
        if m[:1] != bytes([CIV_READ_MODE]) or len(m) < 2:
            raise CatError("read mode: answer misshapen")
        return hz, self.mode_name(f"{m[1]:02X}")


# ---- ASCII CAT: Kenwood and Yaesu (newer) -----------------------------------------------------
ASCII_RE = re.compile(rb"^[A-Z]{2}[A-Z0-9]{0,16};$")
ASCII_KEYING = ("TX", "RX", "VX")  # transmit, receive (unkey) and VOX: never sent


class Ascii(Driver):
    """Commands "XX<params>;". Sets have no answer; reads answer "XX<params>;"; "?;" is an error."""

    mode_set = mode_read = None

    def __init__(self, spec, path=None, port=None):
        super().__init__(spec, path, port)
        self.digits = spec["quirks"]["freq_digits"]
        self.exact = {f"{self.mode_read};".encode(), b"FA;"}
        for e in spec["modes"].values():
            self.exact.add(f"{self.mode_set}{e['code']};".encode())
            for d in e["data"]:
                self.exact |= {d["set"].encode() + b";", d["read"].encode() + b";"}

    def check_frame(self, frame):
        frame = bytes(frame)  # guard() has run: Driver._write_frame, settable
        if not ASCII_RE.match(frame):
            raise Refused("an ASCII CAT frame is one command: two letters, parameters, ';'")
        if frame[:2].decode() in ASCII_KEYING:
            raise Refused(f"{frame[:2].decode()} is refused: the controller never keys")
        if frame in self.exact:
            return frame
        if frame[:2] == b"FA" and len(frame) == 3 + self.digits and frame[2:-1].isdigit():
            if not FREQ_RANGE_HZ[0] <= int(frame[2:-1]) <= FREQ_RANGE_HZ[1]:
                raise Refused("set frequency: outside HF")
            return frame
        raise Refused(f"command {frame[:2].decode()} is not in the allow-list")

    def frames_for(self, hz, mode):
        e = self.mode_entry(mode)
        check_hz(hz)
        return ([self.fa(hz), f"{self.mode_set}{e['code']};".encode()]
                + [d["set"].encode() + b";" for d in e["data"]])

    def fa(self, hz):
        check_hz(hz)
        s = f"{hz:0{self.digits}d}"
        if len(s) != self.digits:
            raise Refused("frequency too large for the radio's field")
        return f"FA{s};".encode()

    def _set(self, frame):
        self._write_frame(frame)
        # No answer is due. Anything that comes within after_set is the radio's "?;" or a shift.
        extra = self._read(16, max(self.after_set_s, self.reply_quiet_s), idle_on_short=False)
        if extra:
            self._idle_until = time.monotonic() + self.resync_idle_s
            self._flush_input()
            raise CatError("the radio refused a command" if extra.startswith(b"?") else "set answered: misaligned")

    def _ask(self, frame, what):
        self._flush_input()
        self._write_frame(frame)
        r = self._read_until(ord(";"), 32, what)
        if r == b"?;":
            raise CatError(f"the radio refused {what}")
        if not r.startswith(frame[:-1]) and not r.startswith(frame[:2]):
            raise CatError(f"{what}: answer misshapen")
        self._check_quiet(what)
        return r[:-1].decode("ascii", "replace")

    def set_freq(self, hz):
        self._set(self.fa(hz))

    def set_mode(self, mode):
        self._set(f"{self.mode_set}{self.mode_entry(mode)['code']};".encode())

    def send_data(self, e):
        self._set(e["set"].encode() + b";")

    def data_ok(self, e):
        return self._ask(e["read"].encode() + b";", "read data mode") == e["expect"]

    def read(self):
        r = self._ask(b"FA;", "read frequency")
        if len(r) != 2 + self.digits or not r[2:].isdigit():
            raise CatError("read frequency: answer misshapen")
        m = self._ask(f"{self.mode_read};".encode(), "read mode")
        if not m.startswith(self.mode_read) or len(m) != len(self.mode_read) + 1:
            raise CatError("read mode: answer misshapen")
        return int(r[2:]), self.mode_name(m[len(self.mode_read):])


class KenwoodASCII(Ascii):
    family = "kenwood-ascii"
    mode_set = mode_read = "MD"


class KenwoodOM(Ascii):
    """Main band only. OM0 reads the data selection in the mode byte itself."""
    family = "kenwood-om"
    mode_set = mode_read = "OM0"


class YaesuASCII(Ascii):
    family = "yaesu-ascii"
    mode_set = mode_read = "MD0"  # P1 0: the main receiver


# ---- Icom IC-PCR1500/PCR2500: set-only (issue #172) ------------------------------------------
# Icom IC-PCR1500/PCR2500 Instruction Manual pp.136-137; Hamlib rigs/pcr/pcr.c (LGPL), reference
# only. Every command is one ASCII line ending in LF. The radio answers a set with G000 (accepted)
# or G001 (rejected); it cannot report its frequency. K0 is the main receiver; K1 (the sub
# receiver) and every other command are refused.
PCR_END = b"\n"
PCR_OK, PCR_REJECTED = "G000", "G001"
PCR_EXACT = frozenset({b"H101\n", b"H1?\n", b"G300\n", b"G0?\n", b"I0?\n", b"I1?\n"})
PCR_MODE_USB, PCR_FILTER, PCR_K0_TAIL = "01", "00", "00"  # USB, the 2.8 kHz filter, then 00
PCR_K0_RE = re.compile(rb"^K0(\d{10})(\d{2})(\d{2})(\d{2})\n$")
PCR_J41_RE = re.compile(rb"^J41[0-9A-F]{2}\n$")
PCR_SQUELCH = {"04": "closed", "07": "open"}  # I0's answer (Hamlib rigs/pcr/pcr.c)
PCR_SQUELCH_OPEN = b"J4100\n"  # squelch level 00: fully open, so the audio always carries the band (issue #172)
# The radio's answers and status are frames: I, G or H and three hex digits (G000, H101, I004), or NE and a run of hex
# digits (the band scope's NE1 frames). With auto update off each ends in CR LF; with auto update on (G301, which other
# software can leave set) the radio streams status frames of its own with no CR LF between them, and its answers come
# in that stream. So the reader takes frames, never lines: CR and LF are skipped wherever they come, and a frame's end
# is its fixed length, or for NE the first byte that is not a hex digit. No frame starts with a hex digit, so after a
# flush cuts a frame the reader resyncs by skipping hex digits (PCR_RESYNC_MAX at most) to the next I, G, H or N.
PCR_FRAME_RE = re.compile(r"^[GHI][0-9A-F]{3}$")
PCR_HEX = frozenset(b"0123456789ABCDEF")
PCR_SCOPE_MAX = 64  # hex digits after NE; more is a misshapen frame
PCR_RESYNC_MAX = 2 * PCR_SCOPE_MAX
# Status frames (I0xx, I1xx, ..., NE...) that may come ahead of the answer asked for: _ask skips at most this many.
PCR_UNSOLICITED_MAX = 64
PCR_UNSOLICITED_RE = re.compile(r"^I[0-9A-F]{3}$|^NE$")
# After the first G300: the line must fall quiet (no byte for reply_quiet) within this many seconds, or auto update
# did not stop and identify fails.
PCR_RESYNC_S = 2.0


def pcr_k0(hz):
    """The one K0 frame: K0, 10-digit Hz, USB 01, filter 00, 00, LF. HF only (check_hz)."""
    check_hz(hz)
    return f"K0{hz:010d}{PCR_MODE_USB}{PCR_FILTER}{PCR_K0_TAIL}".encode() + PCR_END


def pcr_check_frame(frame):
    """The frame as bytes when it may be sent to an icom-pcr radio; Refused otherwise. The allow-list:
    H101, H1?, G300, G0?, I0?, I1?, J41xx, and K0 with 10-digit Hz on HF, USB 01, filter 00, 00. The
    caller has run guard() first."""
    frame = bytes(frame)
    if frame in PCR_EXACT or PCR_J41_RE.match(frame):
        return frame
    m = PCR_K0_RE.match(frame)
    if m:
        hz = int(m.group(1))
        if not FREQ_RANGE_HZ[0] <= hz <= FREQ_RANGE_HZ[1]:
            raise Refused("K0: outside HF")
        if m.group(2).decode() != PCR_MODE_USB or m.group(3).decode() != PCR_FILTER or m.group(4).decode() != PCR_K0_TAIL:
            raise Refused("K0: USB (01), filter 00 and 00 only")
        return frame
    if frame.startswith(b"K1"):
        raise Refused("K1 (the sub receiver) is refused")
    raise Refused("command is not in the icom-pcr allow-list (H101, H1?, G300, G0?, K0, J41xx, I0?, I1?)")


class IcomPCR(Driver):
    """Icom IC-PCR1500/PCR2500. SET-ONLY: set() sends one K0 frame and returns when the radio answers
    G000 (G001 raises CatError); identify() turns auto update off whatever state the radio was left in, powers it
    on, checks it and opens the squelch; confirm() asks G0? and reads squelch (I0?) and signal (I1?) as status, never
    as a read back. read() and tune() raise Refused: no caller can claim a read back."""

    family = "icom-pcr"
    set_only = True
    SET_ONLY_WHY = ("icom-pcr is set-only: the radio cannot report its frequency or mode, so there is no "
                    "read back; its G000 answer is the confirmation")

    def __init__(self, spec, path=None, port=None):
        super().__init__(spec, path, port)
        self.unsolicited = 0  # status frames skipped ahead of an answer since open
        self.resynced = 0  # bytes skipped to find a frame's start, or drained after the first G300, since open
        self._held = b""  # one byte read past an NE frame: the next frame's first

    def check_frame(self, frame):
        return pcr_check_frame(frame)

    def frames_for(self, hz, mode):
        self.mode_entry(mode)
        return [pcr_k0(hz)]

    def _flush_input(self):
        self._held = b""
        super()._flush_input()

    def _byte(self, deadline):
        if self._held:
            b, self._held = self._held, b""
            return b
        left = deadline - time.monotonic()
        return self._read(1, max(0.01, left), idle_on_short=False) if left > 0 else b""

    def _frame(self, what):
        """The next frame from the radio, with or without CR LF around it: "G000", "I004", ..., or "NE" for a band
        scope frame (its data is not kept). None when nothing whole comes within the reply timeout. CatError when
        the bytes are no frame."""
        deadline = time.monotonic() + self.reply_timeout_s
        skipped = 0
        while True:
            b = self._byte(deadline)
            if not b:
                return None
            if b in (b"\r", b"\n"):
                continue
            if b in (b"G", b"H", b"I"):
                rest = b""
                while len(rest) < 3:
                    c = self._byte(deadline)
                    if not c:
                        return None
                    rest += c
                f = (b + rest).decode("ascii", "replace")
                if not PCR_FRAME_RE.match(f):
                    break
                return f
            if b == b"N":
                if self._byte(deadline) != b"E":
                    break
                for _ in range(PCR_SCOPE_MAX + 1):
                    c = self._byte(deadline)
                    if not c or c[0] not in PCR_HEX:
                        self._held = c
                        return "NE"
                break
            if b[0] not in PCR_HEX or skipped >= PCR_RESYNC_MAX:
                break
            skipped += 1  # the tail of a frame a flush cut
            self.resynced += 1
        self._idle_until = time.monotonic() + self.resync_idle_s
        self._flush_input()
        raise CatError(f"{what}: answer misshapen")

    def _answer(self, want, what):
        """The first frame starting with want, skipping status frames (I and NE, PCR_UNSOLICITED_MAX at most). None
        when no frame comes within the reply timeout; CatError when another frame comes, or too many status ones."""
        for _ in range(PCR_UNSOLICITED_MAX + 1):
            r = self._frame(what)
            if r is None or r.startswith(want):
                return r
            if not PCR_UNSOLICITED_RE.match(r):
                self._idle_until = time.monotonic() + self.resync_idle_s
                raise CatError(f"{what}: answer misshapen")
            self.unsolicited += 1
        self._idle_until = time.monotonic() + self.resync_idle_s
        raise CatError(f"{what}: answer misshapen: over {PCR_UNSOLICITED_MAX} status frames and no answer")

    def _ask(self, frame, what):
        """One command and its answer: the first frame whose first two characters are the command's (I0 for I0?, I1
        for I1?, H1 for H1?) or, for every other command, a G answer. Status frames ahead of it are skipped
        (_answer). CatError when none comes."""
        self._flush_input()
        self._write_frame(frame)
        want = frame[:2].decode() if frame in (b"I0?\n", b"I1?\n", b"H1?\n") else "G0"
        r = self._answer(want, what)
        if r is None:
            self._idle_until = time.monotonic() + self.resync_idle_s
            raise CatError(f"no answer to {what}")
        return r

    def _accepted(self, frame, what):
        r = self._ask(frame, what)
        if r == PCR_REJECTED:
            raise CatError(f"the radio rejected {what} (G001)")
        if r != PCR_OK:
            raise CatError(f"{what}: no G000")
        self.acks += 1
        return r

    def _drain(self, what):
        """Read and drop what the radio still sends until the line is quiet for reply_quiet; CatError when it is not
        quiet within PCR_RESYNC_S (auto update did not stop)."""
        self._held = b""
        end = time.monotonic() + PCR_RESYNC_S
        while True:
            got = self._read(64, self.reply_quiet_s, idle_on_short=False)
            if not got:
                return
            self.resynced += len(got.replace(b"\r", b"").replace(b"\n", b""))  # CR LF is no resync
            if time.monotonic() > end:
                self._idle_until = time.monotonic() + self.resync_idle_s
                self._flush_input()
                raise CatError(f"{what}: the radio kept sending for {PCR_RESYNC_S:g} s: auto update did not stop")

    def identify(self):
        """From either auto update state: G300 (auto update off), with its answer read from the radio's status stream
        and allowed to be missing (a radio that is off may not answer), then the line drained until quiet; H101
        (power on), G300 again (a radio that was off is now on, so auto update is surely off), G0? (the check), and
        J4100 (squelch fully open, so the audio carries the band and a receive walk never hears a closed squelch's
        silence): each answered G000. CatError otherwise."""
        what = "auto update off (G300)"
        self._flush_input()
        self._write_frame(b"G300\n")
        r = self._answer("G0", what)
        if r == PCR_REJECTED:
            raise CatError(f"the radio rejected {what} (G001)")
        if r is not None and r != PCR_OK:
            raise CatError(f"{what}: no G000")
        self._drain(what)
        self._accepted(b"H101\n", "power on (H101)")
        self._accepted(b"G300\n", what)
        self._accepted(b"G0?\n", "the check (G0?)")
        self._accepted(PCR_SQUELCH_OPEN, "squelch open (J4100)")

    def set(self, hz, mode):
        """One K0 frame for (hz, mode), confirmed by G000: the seconds from the write to the G000. A set,
        not a tune: nothing is read back. after_set is slept after the G000, outside the seconds."""
        frame = self.frames_for(hz, mode)[0]
        t0 = time.monotonic()
        self._accepted(frame, "set frequency (K0)")
        took = time.monotonic() - t0
        if self.after_set_s:
            time.sleep(self.after_set_s)
        return took

    def confirm(self):
        """{"confirm": "G000", "squelch": "open"|"closed"|"code XX", "signal": 0-255}: G0? answered G000,
        then squelch and signal as status. Never a read back of the dial."""
        out = {"confirm": self._accepted(b"G0?\n", "the check (G0?)")}
        sq = self._ask(b"I0?\n", "squelch (I0?)")
        sig = self._ask(b"I1?\n", "signal (I1?)")
        if not sq.startswith("I0") or not sig.startswith("I1"):
            raise CatError("squelch or signal: answer misshapen")
        try:
            out["signal"] = int(sig[2:], 16)
        except ValueError:
            raise CatError("signal (I1?): answer misshapen")
        out["squelch"] = PCR_SQUELCH.get(sq[2:], f"code {sq[2:]}")
        return out

    def read(self):
        raise Refused(self.SET_ONLY_WHY)

    def tune(self, hz, mode):
        raise Refused(self.SET_ONLY_WHY)

    def send_data(self, e):
        raise Refused("icom-pcr has no data-mode command")

    def data_ok(self, e):
        return False


def is_set_only(spec):
    """True when spec's family cannot read back (a set-only family: icom-pcr)."""
    fam = FAMILIES.get(spec.get("family")) if isinstance(spec, dict) else None
    return bool(fam is not None and fam.set_only)


FAMILIES = {c.family: c for c in (Yaesu5, IcomCIV, KenwoodASCII, KenwoodOM, YaesuASCII, IcomPCR)}
QUIRKS = {
    "yaesu-5byte": {"ack_byte": lambda v: isinstance(v, bool), "mode_mask": lambda v: _hex(v, 1)},
    "icom-civ": {"controller_address": lambda v: _hex(v, 1) and v.upper() not in ("FE", "FD", "BE"),
                 "freq_bytes": lambda v: v in (4, 5)},
    "kenwood-ascii": {"freq_digits": lambda v: v in (11,)},
    "kenwood-om": {"freq_digits": lambda v: isinstance(v, int) and v == 11},
    "yaesu-ascii": {"freq_digits": lambda v: v in (8, 9)},
    "icom-pcr": {},
}


def _hex(v, n=None):
    return isinstance(v, str) and bool(re.fullmatch(r"([0-9A-Fa-f]{2})+", v)) and (n is None or len(v) == 2 * n)


def _text(v, n=200):
    return isinstance(v, str) and 0 < len(v) <= n


def _code(family, v):
    if family in ("yaesu-5byte", "icom-civ"):
        return _hex(v) and (family == "icom-civ" or len(v) == 2)
    return isinstance(v, str) and bool(re.fullmatch(r"[0-9A-Z]{1,2}", v))


def _data_entry(family, d):
    if not isinstance(d, dict) or set(d) != {"set", "read", "expect"}:
        return False
    if family == "icom-civ":
        return all(_hex(d[k]) for k in d) and d["set"][:4].upper() == "1A06" and d["read"].upper() == "1A06"
    if family == "kenwood-ascii":
        return all(isinstance(d[k], str) and re.fullmatch(r"DA[0-9]?", d[k]) for k in d)
    return False  # no separate data-mode command for the other families


def parse_radio_file(data, name, transmit=False):
    """The data file's contents as a spec dict, or Refused naming the field (never a value). One
    JSON object with exactly FILE_KEYS. No frequency, call or serial has a field here. transmit: the
    radio table row transmits; a set-only family is refused on such a row (issue #172)."""
    def bad(field):
        raise Refused(f"{name}: {field} is not valid")
    try:
        obj = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
    except (UnicodeDecodeError, ValueError):
        raise Refused(f"{name}: not JSON")
    if not isinstance(obj, dict) or set(obj) != FILE_KEYS:
        raise Refused(f"{name}: must have exactly the fields {', '.join(sorted(FILE_KEYS))}")
    if obj["version"] != 1:
        bad("version")
    fam = obj["family"]
    if fam not in FAMILIES:
        raise Refused(f"{name}: family must be one of {', '.join(sorted(FAMILIES))}")
    if not _text(obj["model"]):
        bad("model")
    if not isinstance(obj["tested"], bool):
        bad("tested")
    if not (obj["tested_on"] is None or _text(obj["tested_on"])) or (obj["tested"] != (obj["tested_on"] is not None)):
        bad("tested_on (text when tested, null when untested)")
    if fam == "icom-civ":
        if not _hex(obj["address"], 1) or obj["address"].upper() in ("FE", "FD", "E0", "00", "BE"):
            bad("address")
    elif obj["address"] is not None:
        bad("address (null for this family)")
    if fam == "kenwood-om" and obj["modes"] != {"DIG": {"code": "D", "data": []}}:
        bad("modes (kenwood-om: DIG as USB data D, with no data set-up)")
    if fam == "icom-pcr":
        if obj["modes"] != {"DIG": {"code": PCR_MODE_USB, "data": []}}:
            bad("modes (icom-pcr: DIG as USB 01, with no data set-up)")
        if obj["read_modes"] != {}:
            bad("read_modes (icom-pcr is set-only: it reads nothing back)")
    if transmit and FAMILIES[fam].set_only:
        raise Refused(f"{name}: family {fam} is set-only (no read back): it is allowed on a receive-only row "
                      "only, never on a row that transmits")
    if obj["baud"] not in BAUDS:
        bad("baud")
    if obj["stop_bits"] not in (1, 2):
        bad("stop_bits")
    modes = obj["modes"]
    if not isinstance(modes, dict) or not modes or not set(modes) <= set(STATION_MODES):
        bad(f"modes (the station modes: {', '.join(STATION_MODES)})")
    for m, e in modes.items():
        if not isinstance(e, dict) or set(e) != {"code", "data"} or not _code(fam, e["code"]) \
                or not isinstance(e["data"], list) or not all(_data_entry(fam, d) for d in e["data"]):
            bad(f"modes.{m}")
        if fam == "yaesu-5byte" and int(e["code"], 16) == PTT_ON:
            bad(f"modes.{m} (08 is PTT on)")
    rm = obj["read_modes"]
    if not isinstance(rm, dict) or not all(_code(fam, k) and isinstance(v, str) and re.fullmatch(r"[A-Z0-9-]{1,8}", v)
                                           for k, v in rm.items()):
        bad("read_modes")
    order = obj["tune_order"]
    has_data = any(e["data"] for e in modes.values())
    if not isinstance(order, list) or not all(s in TUNE_STEPS for s in order) or "freq" not in order \
            or "mode" not in order or ("data" in order) != has_data \
            or (has_data and order.index("data") < order.index("mode")):
        bad("tune_order (freq and mode, and data after mode when a mode has a data set-up)")
    st = obj["settle_s"]
    keys = SET_ONLY_SETTLE_KEYS if FAMILIES[fam].set_only else SETTLE_KEYS
    if not isinstance(st, dict) or set(st) != set(keys) or not all(
            (k == "cat" and v is None) or (isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 5)
            for k, v in st.items()):
        bad(f"settle_s (exactly {', '.join(keys)}, 0 to 5 s" + ("; cat null until measured)" if "cat" in keys else ")"))
    q, schema = obj["quirks"], QUIRKS[fam]
    if not isinstance(q, dict) or set(q) != set(schema) or not all(ok(q[k]) for k, ok in schema.items()):
        bad(f"quirks (exactly {', '.join(sorted(schema))})")
    if not isinstance(obj["sources"], list) or not obj["sources"] or not all(_text(s, 400) for s in obj["sources"]):
        bad("sources")
    return obj


def open_driver(spec, path=None, port=None):
    """The family's driver for spec, on path (opened by pyserial) or on an open port."""
    return FAMILIES[spec["family"]](spec, path=path, port=port)


class _NoPort:
    """For checks that build frames and send nothing: any write is a defect."""
    timeout = None

    def write(self, b):
        raise CatError("a check never writes")

    flush = reset_input_buffer = close = lambda self: None

    def read(self, n):
        return b""


def settable(spec, hz, mode):
    """None when spec's radio can be set to (hz, mode); the reason otherwise. Opens nothing."""
    return open_driver(spec, port=_NoPort()).settable(hz, mode)
