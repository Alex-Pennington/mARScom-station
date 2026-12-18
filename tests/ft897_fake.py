#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A fake FT-897D CAT side on a pty, for tests that run Hamlib against it.

It runs in a forked child process. Hamlib's Python binding keeps the GIL while it waits on the
port, so a fake thread in the same process could never answer an in-process Hamlib; a child
process always can. The child appends every byte it receives to a file and writes its state
after every frame; the parent reads them back. It answers the FT-897D's 5-byte CAT frames
(FT-897D Operating Manual EH012M105, printed p.64-65):

  01 set frequency, 07 set mode, 08 PTT on, 88 PTT off, and every other opcode it does not read
  from: one acknowledgement byte 00, as the live FT-897D does after 01 and 07 (docs/m8-dummy-load.md
  section 2) and as Hamlib's FT-897 backend expects after every command (ft817_read_ack);
  03 read frequency and mode: 4 packed-BCD bytes, then the mode byte (p.65 Note 5);
  E7 read RX status: one byte (p.65 Note 3), squelch closed, S0;
  F7 read TX status: one byte (p.65 Note 4). The manual gives no polarity for bit 7 (PTT); this
  fake follows Hamlib's reading (ft897_get_ptt: PTT on when bit 7 is 0), so 80 means unkeyed;
  BB read EEPROM: not in the manual's opcode chart. Hamlib's FT-897 backend sends it (P1 P2 the
  address, even) and reads two bytes (ft897_read_eeprom), so this fake answers two bytes, 00.
  The real radio's contents are not known here.

resync_s: a partial frame followed by this much quiet is dropped, and counted in `dropped`.
The manual allows up to 200 ms between the bytes of a frame (p.64) and does not say the radio
drops a partial one after a longer gap; that is what this models (an inference, which the live
check must confirm). None keeps every byte in the frame stream, as a radio that never resyncs.

ptt is True between an 08 frame and the next 88 frame; keyed_ever records any 08 frame.

dig_shift: on a mode change into DIG (07, P1 0A) the frequency it reports drops by this many Hz,
and on a change out of DIG it rises by the same. munin's FT-897D did that on 2026-11-23, first run,
at the 6a channel: a set frequency followed by set mode USB from DIG read back 2120 Hz high; from
USB, set mode DIG read back 2120 Hz low; with the radio already in DIG it read back exactly. Menu
038 was reported as USER-U then, but the radio behaved as if it was not; once 038 was saved as
USER-U a DIG to USB change moved the dial 0 Hz (docs/m8-dummy-load.md section 7, Run 2). So a
non-zero dig_shift models 038 not at USER-U. 0, the default, models a radio whose dial never moves.

band_stack: None, the default, models no band stack: a set frequency never changes the mode.
A dict {Hz: mode byte} turns the model on, each key naming the band that holds it (band_of) and
each value the mode that band has stored. Then a set frequency onto another band first stores the
current mode for the band it leaves, then loads the new band's stored mode (if it has none the mode
is kept), then sets the frequency exactly. The manual says each operating band "has its own pre-set
frequency steps and operating modes" ([OM] p.19 (PDF 21)). That a CAT set frequency loads the band's
mode is inference, from 6a run 4 (PROGRESS.md, "Run 4"): set mode DIG, then set frequency onto
another band, read back USB. The band edges (BAND_EDGES_HZ) are this model's choice, not measured:
the lower ends of the HF amateur bands, which the BAND keys step through ([OM] p.12 (PDF 14)).
Where the radio puts a frequency between two amateur bands is not known here.
"""
import bisect
import json
import os
import select
import shutil
import signal
import tempfile
import time
import tty

OP_SET_FREQ, OP_SET_MODE, OP_READ_FREQ_MODE = 0x01, 0x07, 0x03
OP_PTT_ON, OP_PTT_OFF = 0x08, 0x88
OP_READ_RX_STATUS, OP_READ_TX_STATUS = 0xE7, 0xF7
OP_READ_EEPROM = 0xBB
READS = {OP_READ_FREQ_MODE, OP_READ_RX_STATUS, OP_READ_TX_STATUS, OP_READ_EEPROM}
MODE_DIG = 0x0A
# The band stack model's band edges, Hz: band_of(hz) counts the edges at or below hz.
BAND_EDGES_HZ = (1_800_000, 3_500_000, 7_000_000, 10_000_000, 14_000_000, 18_000_000, 21_000_000,
                 24_000_000, 28_000_000, 50_000_000)


def shifted(freq, old_mode, new_mode, dig_shift):
    """The frequency the radio reports after a mode change from old_mode to new_mode."""
    was, now = (old_mode & 0x7F) == MODE_DIG, (new_mode & 0x7F) == MODE_DIG
    if now and not was:
        return freq - dig_shift
    if was and not now:
        return freq + dig_shift
    return freq


def band_of(hz):
    """The band stack model's band for hz: an index into BAND_EDGES_HZ, plus one."""
    return bisect.bisect_right(BAND_EDGES_HZ, hz)


def band_stack_model(band_stack):
    """The constructor's band_stack ({Hz: mode byte}) as {band: mode byte}; None stays None."""
    if band_stack is None:
        return None
    return {band_of(hz): mode for hz, mode in band_stack.items()}


def band_change(old_freq, new_freq, mode, stack):
    """The mode the radio is in after a set frequency from old_freq to new_freq. stack is
    {band: mode byte} (band_stack_model), updated in place: leaving a band stores the current
    mode for it, and entering a band loads the mode it has stored. None: no band stack."""
    if stack is None:
        return mode
    old, new = band_of(old_freq), band_of(new_freq)
    if old == new:
        return mode
    stack[old] = mode
    return stack.get(new, mode)


def bcd(hz):
    d = f"{hz // 10:08d}"
    return bytes(int(d[i]) << 4 | int(d[i + 1]) for i in range(0, 8, 2))


def unbcd(b):
    return int("".join(f"{x >> 4}{x & 15}" for x in b)) * 10


class FakeFT897D:
    def __init__(self, freq=7_000_000, mode=0x01, ack=True, ptt=False, resync_s=0.2, dig_shift=0,
                 band_stack=None, dig_pair=b"\x00\x00"):
        self.dig_pair = dig_pair
        self.dig_shift = dig_shift
        self._stack = band_stack_model(band_stack)
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.dir = tempfile.mkdtemp(prefix="ft897fake.")
        self.raw_path = os.path.join(self.dir, "raw")
        self.state_path = os.path.join(self.dir, "state.json")
        open(self.raw_path, "wb").close()
        self._init = {"freq": freq, "mode": mode, "ptt": ptt, "keyed_ever": False, "frames": [], "dropped": 0}
        self._write_state(self._init)
        stop_r, self._stop_w = os.pipe()
        self.pid = os.fork()
        if self.pid == 0:
            try:
                os.close(self._stop_w)
                os.close(self.slave)
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                self._child(stop_r, ack, resync_s)
            finally:
                os._exit(0)
        os.close(stop_r)
        os.close(self.master)

    # -- the child
    def _write_state(self, st):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, self.state_path)

    def _child(self, stop_r, ack, resync_s):
        st = dict(self._init)
        st["frames"] = []
        buf, last = b"", 0.0
        raw = open(self.raw_path, "ab", buffering=0)

        def reply(b):
            try:
                os.write(self.master, b)
            except OSError:
                pass

        while True:
            try:
                r, _, _ = select.select([self.master, stop_r], [], [], 0.05)
            except OSError:
                return
            if stop_r in r:
                return
            if self.master not in r:
                continue
            try:
                data = os.read(self.master, 256)
            except OSError:
                time.sleep(0.01)
                continue
            now = time.monotonic()
            raw.write(data)
            if buf and resync_s is not None and now - last > resync_s:
                buf = b""
                st["dropped"] += 1
            last = now
            buf += data
            while len(buf) >= 5:
                f, buf = buf[:5], buf[5:]
                st["frames"].append(f.hex())
                op = f[4]
                if op == OP_READ_FREQ_MODE:
                    reply(bcd(st["freq"]) + bytes([st["mode"]]))
                elif op == OP_READ_RX_STATUS:
                    reply(b"\x80")
                elif op == OP_READ_TX_STATUS:
                    reply(b"\x00" if st["ptt"] else b"\x80")
                elif op == OP_READ_EEPROM:
                    reply(self.dig_pair if f[:2] == b"\x00\x7c" else b"\x00\x00")
                else:
                    if op == 0xBC and f[:2] == b"\x00\x7c":
                        self.dig_pair = f[2:4]
                    elif op == OP_SET_FREQ:
                        try:
                            hz = unbcd(f[:4])
                        except ValueError:
                            pass
                        else:
                            st["mode"] = band_change(st["freq"], hz, st["mode"], self._stack)
                            st["freq"] = hz
                    elif op == OP_SET_MODE:
                        st["freq"] = shifted(st["freq"], st["mode"], f[0], self.dig_shift)
                        st["mode"] = f[0]
                    elif op == OP_PTT_ON:
                        st["ptt"] = st["keyed_ever"] = True
                    elif op == OP_PTT_OFF:
                        st["ptt"] = False
                    if ack:
                        reply(b"\x00")
            self._write_state(st)

    # -- the parent
    def state(self):
        for _ in range(20):
            try:
                with open(self.state_path) as f:
                    return json.load(f)
            except (OSError, ValueError):
                time.sleep(0.01)
        return dict(self._init)

    @property
    def freq(self):
        return self.state()["freq"]

    @property
    def mode(self):
        return self.state()["mode"]

    @property
    def ptt(self):
        return self.state()["ptt"]

    @property
    def keyed_ever(self):
        return self.state()["keyed_ever"]

    @property
    def dropped(self):
        return self.state()["dropped"]

    def raw_bytes(self):
        try:
            with open(self.raw_path, "rb") as f:
                return f.read()
        except OSError:
            return b""

    def frame_list(self):
        """The frames as the fake parsed them (after any partial frame it dropped)."""
        return [bytes.fromhex(x) for x in self.state()["frames"]]

    def mark(self):
        return len(self.raw_bytes())

    def since(self, mark):
        return self.raw_bytes()[mark:]

    def close(self):
        if self.pid:
            try:
                os.close(self._stop_w)
            except OSError:
                pass
            try:
                os.waitpid(self.pid, 0)
            except ChildProcessError:
                pass
            self.pid = 0
        try:
            os.close(self.slave)
        except OSError:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)
