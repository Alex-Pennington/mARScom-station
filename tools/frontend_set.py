#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""frontend_set: set the receiver front end (IPO, ATT, NB, AGC on) of an FT-857D or FT-897D by the radio's
EEPROM write (BC), and read it back (issue #116, the set step; Alex, 2026-12-03: "Read, and set by BC").
The map is in docs/yaesu-cat-undocumented.md, "The front end".

  import frontend_set
  res = frontend_set.apply(rw)       # rw: Cat(driver) or Unit(unit): read(addrs) and write(addr, d1, d2)

apply reads the global bytes (0068, 006A, 006C, 00A8), then the IPO/ATT byte of each band record of the VFO in
use that the station works (HF_RECORDS), compares each with FRONT_END, and writes only the pair that differs:
the byte read there with just its front-end bits changed and the neighbour byte exactly as read (no checksum:
docs/yaesu-cat-undocumented.md, "Rules for BC"). It then reads every written pair again; a pair that still
differs is a failure (NotApplied). A pair that is right is never written (EEPROM wear). It refuses (Refused)
while the radio is in memory mode, and writes nothing at an address outside radio_drivers.FRONTEND_MASKS
whatever it is told: the driver's allow-list refuses first. BE is in no frame this module builds.

The values (FRONT_END) are the same on both radios by construction: one table, in code, not per radio.
AGC mode (006A bits 1-0) is not written: the sources disagree on its codes (the doc) and the radios read 01
today; a panel look settles which table is right. AGC on (00A8 bit 5) is set on; it is single-sourced.

  frontend_set.py --cat | --draws-unit UPSTREAM_ENV [--check]
        the engineering take-over (gale-rx stopped): the same read and set on the CAT port or on the unit.
        --check reads and prints what would be written, and writes nothing. Exit 0 set (or already right),
        1 not applied after the write, 2 a read failed or the set was refused (nothing written).
  frontend_set.py --liveness --cat | --draws-unit UPSTREAM_ENV
        the measurement (issue #116, "Step 1"): whether a BC write is taken live, witnessed by the S-meter.
        Receive only, on whatever the radio is connected to (the dummy load). It restores what it wrote.
        Prints samples and verdicts, never a dial.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import radio_frontend as rf  # noqa: E402
from radio_drivers import CatError, DIG_MASK, DIG_PAIR, FRONTEND_MASKS, Refused  # noqa: E402

# The records the station works: 1.8, 3.5, 5, 7, 10, 14, 18, 21, 24 and 28 MHz, and the general-coverage HF
# record the radio uses for a frequency outside the HF band records (rf.BANDS order). Not 50 MHz, FM, air, 144, 430.
HF_RECORDS = tuple(range(0, 10)) + (15,)
# What the station sets, the same for both radios. ATT off: an attenuator costs sensitivity on weak data
# signals. NB off: a noise blanker distorts data modems. AGC on. IPO (1 = preamp bypassed): set by what the
# measurement found (docs/yaesu-cat-undocumented.md, "The front end").
FRONT_END = {"ipo": 0, "att": 0, "nb": 0, "agc_on": 1}
# Per address: (name, {bit: key of FRONT_END}).
GLOBAL_BITS = {rf.A_PANEL: ("NB", {5: "nb"}), rf.A_AGC_ON: ("AGC on", {5: "agc_on"})}
RECORD_BITS = {5: "ipo", 4: "att"}
SMETER_N, SMETER_S = 20, 2.0  # the liveness test's S-meter sample: 20 reads over 2 s
AUDIO_N, AUDIO_S = 6, 0.0  # the audio witness: six 1 s captures a phase (the capture is the wait)
AUDIO_MIN_DROP_DB, AUDIO_BACK_DB = 3.0, 1.5  # ATT must take the floor down by this, and the restore bring it back to within


class ReadFailed(Exception):
    """A read did not answer: nothing was written (exit 2)."""


class NotApplied(Exception):
    """A pair still differs after its write (exit 1)."""


def _read(rw, addrs):
    try:
        got = rw.read(list(addrs))
    except Refused:
        raise
    except Exception as e:  # noqa: BLE001  CatError and the unit's errors
        raise ReadFailed(f"{type(e).__name__}: {e}")
    for a in addrs:
        if a not in got or got[a][0] is None or got[a][1] is None:
            raise ReadFailed(f"no usable answer at {a:04X}")
    return got


def dig_gain(rw, value=None, *, step_from=None):
    """Menu 037. A controller step uses the same fresh read for the decrement and the merge."""
    pair = _read(rw, [DIG_PAIR])[DIG_PAIR]
    old = pair[1] & DIG_MASK
    if old > 100:
        raise ReadFailed("invalid DIG GAIN")
    if step_from is not None:
        if not old or old > step_from:
            raise Refused("DIG GAIN at zero or above last verified limit")
        value = old - 1
    if value is None:
        return old
    if type(value) is not int or not 0 <= value <= 100:
        raise Refused("DIG GAIN must be 0 to 100")
    if value != old:
        want = (pair[0], (pair[1] & ~DIG_MASK) | value)
        if 0x08 in want or 0xBE in want:
            raise Refused("DIG GAIN pair contains 08 or BE")
        rw.write(DIG_PAIR, *want)
        if _read(rw, [DIG_PAIR])[DIG_PAIR] != want:
            raise NotApplied("DIG GAIN pair differs after write")
    return value


def plan(want, vfo_records, globals_pairs, record_pairs):
    """[(addr, name, bits, current pair)] for every pair whose front-end bits differ from want, in address
    order. bits: {bit: 0 or 1}."""
    out = []
    for a, (name, bits) in GLOBAL_BITS.items():
        b = {n: want[k] for n, k in bits.items()}
        if any((globals_pairs[a][0] >> n & 1) != v for n, v in b.items()):
            out.append((a, name, b, globals_pairs[a]))
    for i, a in vfo_records:
        b = {n: want[k] for n, k in RECORD_BITS.items()}
        if any((record_pairs[a][0] >> n & 1) != v for n, v in b.items()):
            out.append((a, f"{rf.BANDS[i]} IPO/ATT", b, record_pairs[a]))
    return sorted(out)


# The setting each bit is, and the panel key that sets it by hand.
BIT_NAMES = {5: "IPO", 4: "ATT"}
PANEL_KEY = {"IPO": "IPO", "ATT": "ATT", "NB": "NB", "AGC on": "AGC"}


def warn_text(addr, name, bits, pair):
    """The WARN for a pair BC may not write: the band, each setting that differs (with its wanted state), the panel key."""
    rec = name.endswith("IPO/ATT")
    band = name.split()[0] if rec else "global"
    sets = []
    for n, v in sorted(bits.items(), reverse=True):
        if (pair[0] >> n & 1) == v:
            continue
        sets.append(BIT_NAMES[n] if rec else name)
    sets = sets or [name]
    keys = " and ".join(sorted({PANEL_KEY.get(x, x) for x in sets}))
    return (f"WARN {band} {'/'.join(sets)} ({addr:04X}): the pair {hexpair(pair)} holds byte 08 (PTT on), which no frame "
            f"carries, so it is not written; set it with the radio's panel {keys} key")


def hexpair(p):
    return "".join(f"{x:02X}" for x in p)


def apply(rw, want=None, records=HF_RECORDS, check=False):
    """Read, set what differs, read again. Returns {"ok", "vfo", "written": [...], "left": [...], ...}
    (check: the writes are listed and none is made). Raises ReadFailed (nothing written), Refused (memory
    mode, or an address no allow-list takes), NotApplied (a pair still differs after its write)."""
    from radio_drivers import merge_frontend
    want = dict(FRONT_END if want is None else want)
    g = _read(rw, [rf.A_VFO, rf.A_PANEL, rf.A_BANDS, rf.A_AGC_ON])
    if not g[rf.A_VFO][0] >> 7 & 1:
        raise Refused("the radio is in memory mode (0068 bit 7 clear): the VFO's band records are not in use")
    vfo = "B" if g[rf.A_VFO][0] & 1 else "A"
    recs = [(i, rf.ipo_addr(vfo, i)) for i in records]
    skipped = [f"{rf.BANDS[i]}" for i, a in recs if not rf.sendable(a)]
    recs = [(i, a) for i, a in recs if rf.sendable(a)]
    rp = _read(rw, [a for _i, a in recs])
    todo = plan(want, recs, g, rp)
    res = {"ok": True, "vfo": vfo, "checked": len(recs) + len(GLOBAL_BITS), "skipped_unsendable": skipped,
           "written": [], "check": bool(check)}
    before = {**g, **rp}
    blocked = []
    for a, name, bits, pair in list(todo):
        d1, d2 = merge_frontend(a, pair, bits)
        if 0x08 in (a >> 8, a & 0xFF, d1, d2):
            # The no-08 rule (radio_drivers.PTT_ON: byte 08, PTT on, is in no frame, in any position, so it holds even if the
            # radio and the controller lose frame alignment) leaves this pair unwritable by BC: its neighbour byte is 08.
            # That is a WARN, not a failure (Tyr, 2026-12-09): it names the band, the setting and the panel key.
            blocked.append(warn_text(a, name, bits, pair))
            todo.remove((a, name, bits, pair))
            continue
        res["written"].append({"addr": f"{a:04X}", "what": name, "before": hexpair(pair),
                               "after_wanted": hexpair((d1, d2))})
        if not check:
            rw.write(a, d1, d2)
    res["blocked"] = blocked   # WARN lines: pairs no BC frame may carry; the run still passes
    if check or not todo:
        return res
    after = _read(rw, [a for a, *_ in todo])
    bad = []
    for w, (a, name, bits, pair) in zip(res["written"], todo):
        w["after"] = hexpair(after[a])
        d1, d2 = merge_frontend(a, before[a], bits)
        if after[a] != (d1, d2):
            bad.append(f"{a:04X} {name}: read {hexpair(after[a])}, wanted {hexpair((d1, d2))}")
    if bad:
        res["ok"] = False
        res["left"] = bad
        raise NotApplied("; ".join(bad))
    return res


# ---- the liveness measurement -------------------------------------------------------------------------------

def sample(smeter, n=SMETER_N, seconds=SMETER_S, sleep=time.sleep):
    """n S-meter reads (0-15) spread over seconds; smeter() gives one."""
    out = []
    for _ in range(n):
        v = smeter()
        out.append(v & 0x0F if isinstance(v, int) else v)
        sleep(seconds / n)
    return out


def liveness(rw, smeter, hop=None, sleep=time.sleep, n=SMETER_N, seconds=SMETER_S, audio_db=False, settle=1.0):
    """Whether a BC write of ATT on the active band's record is taken live, witnessed by the S-meter: read
    the pair, sample, write with ATT set, read it back, sample, write the original back, read, sample. ATT is
    the witness because it always lowers the reading. hop: (away, back) callables that move the radio off the
    band and back, run around the write (the band-hop route); None for the live route. Writes only the
    active record's own IPO/ATT byte, and restores it, even when a step fails."""
    from radio_drivers import merge_frontend
    g = _read(rw, [rf.A_VFO, rf.A_BANDS])
    vfo = "B" if g[rf.A_VFO][0] & 1 else "A"
    band = (g[rf.A_BANDS][0] >> 4) if vfo == "B" else (g[rf.A_BANDS][0] & 15)
    a = rf.ipo_addr(vfo, band)
    orig = _read(rw, [a])[a]
    out = {"vfo": vfo, "band": rf.BANDS[band], "addr": f"{a:04X}", "pair_before": hexpair(orig), "route": "hop" if hop else "live"}
    s0 = sample(smeter, n=n, seconds=seconds, sleep=sleep)
    out["s_before"] = s0
    try:
        if hop:
            hop[0]()
        att = merge_frontend(a, orig, {4: 1})
        rw.write(a, *att)
        out["pair_att_read"] = hexpair(_read(rw, [a])[a])
        if hop:
            hop[1]()
        time.sleep(settle)   # the radio's time to act on a write, if it does
        s1 = sample(smeter, n=n, seconds=seconds, sleep=sleep)
    finally:
        try:
            if hop:
                hop[0]()
            rw.write(a, *orig)
            out["pair_restored_read"] = hexpair(_read(rw, [a])[a])
        finally:
            if hop:
                hop[1]()
    time.sleep(settle)
    s2 = sample(smeter, n=n, seconds=seconds, sleep=sleep)
    out["s_att"], out["s_restored"] = s1, s2
    m0, m1, m2 = (statistics.median(x) for x in (s0, s1, s2))
    out["medians"] = [m0, m1, m2]
    if audio_db:
        # the receive audio's level in dBFS (no signal: the noise floor at the AGC's full gain): ATT takes the front end's
        # gain down by some dB, so the floor falls by about that and comes back with the restore
        out["witness"] = "receive audio, dBFS"
        if m0 - m1 >= AUDIO_MIN_DROP_DB and abs(m2 - m0) <= AUDIO_BACK_DB:
            out["verdict"] = "live: the audio floor fell with ATT and came back with the restore"
        elif abs(m1 - m0) < AUDIO_BACK_DB:
            out["verdict"] = "not live: the audio floor did not follow the write"
        else:
            out["verdict"] = "not determinable: the audio floor moved, but not as ATT and the restore do"
    elif max(s0 + s1 + s2) == 0:
        out["witness"] = "S-meter"
        out["verdict"] = "not determinable: the S-meter reads 0 throughout"
    elif m1 < m0 and abs(m2 - m0) < abs(m2 - m1):
        out["witness"] = "S-meter"
        out["verdict"] = "live: the S-meter fell with ATT and came back with the restore"
    else:
        out["witness"] = "S-meter"
        out["verdict"] = "not live: the S-meter did not follow the write"
    out["restored_ok"] = out.get("pair_restored_read") == hexpair(orig)
    return out


def audio_floor_db(card, seconds=1.0, run=subprocess.run):
    """The receive audio's level over `seconds`, in dBFS of a 16-bit sample: arecord from the card as gale-rx records
    (hw:CARD=<card>,DEV=0, 48 kHz S16_LE; stereo, or mono where the card has one channel, as the unit's loopback has).
    Read only; nothing is kept."""
    import array
    import math
    p = None
    for ch in ("2", "1"):
        p = run(["arecord", "-q", "-D", f"hw:CARD={card},DEV=0", "-f", "S16_LE", "-r", "48000", "-c", ch, "-t", "raw",
                 "-d", str(max(1, int(seconds)))], stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds + 15)
        if p.returncode == 0 and len(p.stdout) >= 4800:
            break
    if p.returncode != 0 or len(p.stdout) < 4800:
        raise ReadFailed("the receive audio could not be recorded for the liveness measurement")
    a = array.array("h")
    a.frombytes(p.stdout[:len(p.stdout) // 2 * 2])
    rms = math.sqrt(sum(x * x for x in a) / len(a))
    return 20 * math.log10(max(rms, 1.0) / 32768)


# A dial inside each band's record for a CAT radio (receive only: a tune is not a key). A unit hops between its channel table's.
BAND_DIAL_HZ = {0: 1_850_000, 1: 3_700_000, 3: 7_100_000, 4: 10_120_000, 5: 14_100_000, 6: 18_100_000, 7: 21_100_000,
                9: 28_100_000}

# Each band record's span in Hz (rf.BANDS order), to pick a dial for it from the station's channel table.
BAND_SPAN_HZ = {0: (1_800_000, 2_000_000), 1: (3_500_000, 4_000_000), 2: (5_250_000, 5_450_000), 3: (7_000_000, 7_300_000),
                4: (10_100_000, 10_150_000), 5: (14_000_000, 14_350_000), 6: (18_068_000, 18_168_000),
                7: (21_000_000, 21_450_000), 8: (24_890_000, 24_990_000), 9: (28_000_000, 29_700_000)}


def band_of_hz(hz):
    for i, (lo, hi) in BAND_SPAN_HZ.items():
        if lo <= hz <= hi:
            return i
    return None


def channel_dials(channels_dir):
    """{band index: a dial of the station's channel table in that band}. The unit's draws-setfreq takes only these (its authorised
    channel list is installed from the table), so the liveness measurement hops between them. Nothing is printed."""
    out = {}
    try:
        names = sorted(os.listdir(channels_dir))
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(channels_dir, n)) as f:
                rows = json.load(f).get("channels", [])
        except (OSError, ValueError, AttributeError):
            continue
        for r in rows:
            hz = r.get("dial_hz") if isinstance(r, dict) else None
            if isinstance(hz, int) and band_of_hz(hz) is not None:
                out.setdefault(band_of_hz(hz), hz)
    return out


LIVE_CYCLES = 3   # ATT/original alternations in each route, and baselines/hops in the controls


def liveness_bands(rw, read, drv, dials=None, settle=2.0, n=AUDIO_N, audio_db=True, cycles=LIVE_CYCLES):
    """Whether a BC write of ATT is taken by the radio, and when, from the receive level (the witness). The target band T is
    chosen so the frame is clean (no byte 08 in its pair, its merged pair or its address); Y is another band to hop to.
    The protocol repeats its baseline and alternates, so a floor that drifts cannot pass for a result:
      control: LIVE_CYCLES baselines on T, and LIVE_CYCLES hops (to Y and back, no write) each measured on T. The largest
               change between two no-write levels is the noise; the threshold is twice it, and at least the witness's step.
      live:    LIVE_CYCLES times: write ATT into T's record while the radio sits on T, measure; write the original back,
               measure. Live when every ATT level is under the level next to it by the threshold.
      hop:     LIVE_CYCLES times: hop to Y, write ATT into T's record, hop to T, measure; hop to Y, write the original,
               hop to T, measure. By a hop when every pair differs by the threshold.
    Receive only; the pair and the dial are restored whatever happens. read(): one level; drv: set_freq, read_freq_mode;
    dials: {band index: Hz} (the channel table's), default BAND_DIAL_HZ (CAT radios only: a unit refuses any other)."""
    from radio_drivers import merge_frontend
    dials = dict(dials or BAND_DIAL_HZ)
    g = _read(rw, [rf.A_VFO])
    vfo = "B" if g[rf.A_VFO][0] & 1 else "A"
    pairs = _read(rw, [rf.ipo_addr(vfo, i) for i in dials if rf.sendable(rf.ipo_addr(vfo, i))])
    clean = [i for i in dials if rf.ipo_addr(vfo, i) in pairs
             and 0x08 not in (rf.ipo_addr(vfo, i) >> 8, rf.ipo_addr(vfo, i) & 0xFF, *merge_frontend(
                 rf.ipo_addr(vfo, i), pairs[rf.ipo_addr(vfo, i)], {4: 1}), *pairs[rf.ipo_addr(vfo, i)])]
    if not clean or len(dials) < 2:
        return {"verdict": "not determinable: no band with a clean pair and a second band to hop to", "restored_ok": True}
    t = 5 if 5 in clean else clean[0]
    y = next(i for i in dials if i != t)
    a = rf.ipo_addr(vfo, t)
    orig = pairs[a]
    att = merge_frontend(a, orig, {4: 1})
    hz0, _mode = drv.read_freq_mode()
    out = {"vfo": vfo, "target": rf.BANDS[t], "away": rf.BANDS[y], "addr": f"{a:04X}", "pair_before": hexpair(orig),
           "cycles": cycles, "settle_s": settle}
    wrote = []

    def go(i):
        drv.set_freq(dials[i])
        time.sleep(settle)

    def level():
        v = statistics.median([read() for _ in range(n)])
        return v

    def put(pair):
        rw.write(a, *pair)
        wrote.append(hexpair(_read(rw, [a])[a]))
        time.sleep(settle)
    base, ctl_hop, live_att, live_orig, hop_att, hop_orig = [], [], [], [], [], []
    try:
        go(t)
        for _ in range(cycles):
            base.append(level())
        for _ in range(cycles):
            go(y)
            go(t)
            ctl_hop.append(level())
        for _ in range(cycles):
            put(att)
            live_att.append(level())
            put(orig)
            live_orig.append(level())
        for _ in range(cycles):
            go(y)
            put(att)
            go(t)
            hop_att.append(level())
            go(y)
            put(orig)
            go(t)
            hop_orig.append(level())
    finally:
        try:
            try:
                go(y)   # the pair goes back whether or not the radio can hop (a unit refuses a dial not on its list)
            except Exception:  # noqa: BLE001
                pass
            if wrote:
                rw.write(a, *orig)
                out["pair_restored_read"] = hexpair(_read(rw, [a])[a])
        finally:
            try:
                drv.set_freq(hz0)
            except Exception:  # noqa: BLE001
                pass
    r = lambda xs: [round(x, 2) for x in xs]   # noqa: E731
    out["levels"] = {"baseline": r(base), "hop_no_write": r(ctl_hop), "live_att": r(live_att), "live_orig": r(live_orig),
                     "hop_att": r(hop_att), "hop_orig": r(hop_orig)}
    quiet = base + ctl_hop
    noise = max(quiet) - min(quiet)
    step = AUDIO_MIN_DROP_DB if audio_db else 1
    thr = max(step, 2 * noise)
    out["noise"], out["threshold"] = round(noise, 2), round(thr, 2)
    out["restored_ok"] = out.get("pair_restored_read") == hexpair(orig)
    out["pair_att_read"] = wrote[0] if wrote else None
    live = all(o - x >= thr for x, o in zip(live_att, live_orig))
    hop = all(o - x >= thr for x, o in zip(hop_att, hop_orig))
    if not audio_db and max(quiet + live_att + live_orig + hop_att + hop_orig) == 0:
        out["verdict"] = "not determinable: the S-meter reads 0 throughout"
    elif live:
        out["verdict"] = "live: every ATT level was under the original beside it, the radio on the band"
    elif hop:
        out["verdict"] = "band-hop: every ATT level was under the original beside it after a hop away and back"
    else:
        out["verdict"] = "not live and not by a hop: the levels did not follow the write beyond the noise"
    return out


# ---- the take-over's two adapters and the command line ----------------------------------------------------------

class Cat:
    """The CAT port, opened by the take-over (gale-rx stopped), through the family driver."""

    def __init__(self, drv):
        self.drv = drv

    def read(self, addrs):
        import radio_drivers
        return {a: tuple(self.drv.read_eeprom(radio_drivers.check_eeprom_addr(a))) for a in addrs}

    def write(self, a, d1, d2):
        self.drv.write_eeprom(a, d1, d2)

    def smeter(self):
        return self.drv.read_rx_status()

    def close(self):
        self.drv.close()


class Unit:
    """The 857Draws unit: rigctld on the Pi (radio_head.DrawsUnit)."""

    def __init__(self, unit_or_env):
        if isinstance(unit_or_env, str):
            import radio_head
            unit_or_env = radio_head.DrawsUnit(unit_or_env)
        self.unit = unit_or_env

    def read(self, addrs):
        out = {}
        a = list(addrs)
        for i in range(0, len(a), rf.MAX_PER_READ):
            out.update(self.unit.read_eeprom(a[i:i + rf.MAX_PER_READ]))
        return out

    def write(self, a, d1, d2):
        self.unit.write_eeprom(a, d1, d2)

    def smeter(self):
        return self.unit.read_smeter()


class UnitDrv:
    """The 857Draws unit's dial as the liveness measurement needs it: read the dial through rigctld on the Pi, set it
    through draws-setfreq (DrawsUnit.tune), in DIG as the station does."""

    def __init__(self, unit):
        self.unit = unit

    def read_freq_mode(self):
        r = self.unit.identify()
        return int(r["hz"]), 0

    def set_freq(self, hz):
        self.unit.tune(hz, "DIG")


def main(argv=None):
    with rf.beating():   # inside the take-over a read or a set that takes long is not ended for want of a beat
        return _main(argv)


def _main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--draws-unit", metavar="UPSTREAM_ENV")
    g.add_argument("--cat", action="store_true")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dig-gain", type=int, metavar="N", help="set menu 037 (0 to 100)")
    mode.add_argument("--dig-gain-read", action="store_true", help="read menu 037")
    mode.add_argument("--check", action="store_true", help="read and print the writes; write nothing")
    mode.add_argument("--liveness", action="store_true", help="measure whether a BC write is taken live (receive only)")
    ap.add_argument("--hop", action="store_true", help="with --liveness: the band-hop route (CAT only)")
    ap.add_argument("--bands", action="store_true", help="with --liveness --audio: the band-record measurement (live and by a hop)")
    ap.add_argument("--audio", metavar="CARD", help="with --liveness: witness by the receive audio's level from this sound card "
                    "(CAT only), where the S-meter reads 0 on the dummy load")
    a = ap.parse_args(argv)
    conf = {}
    try:
        if a.cat:
            import eng_direct
            conf, _radios, _name, row = eng_direct.station_cat()
            if eng_direct.is_unit(row):
                rw = Unit(os.path.expanduser(conf["draws-upstream-env"]))
            else:
                rw = Cat(eng_direct.open_cat(conf, row))
        else:
            rw = Unit(os.path.expanduser(a.draws_unit))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "why": f"{type(e).__name__}: {e}"}))
        return 2
    try:
        if a.dig_gain_read or a.dig_gain is not None:
            print(json.dumps({"ok": True, "dig_gain": dig_gain(rw, a.dig_gain)}))
            return 0
        if a.liveness:
            hop = None
            if a.hop:
                hop = hop_callables(rw)
            if a.bands and a.audio:
                card = a.audio if a.audio != "auto" else conf.get("audio-card")
                out = liveness_bands(rw, lambda: audio_floor_db(card), rw.drv if hasattr(rw, "drv") else UnitDrv(rw.unit),
                                     dials=channel_dials(conf.get("channels-dir", "")) or None)
            elif a.bands:   # the S-meter as the witness
                out = liveness_bands(rw, rw.smeter, rw.drv if hasattr(rw, "drv") else UnitDrv(rw.unit), audio_db=False,
                                     n=SMETER_N // 4, dials=channel_dials(conf.get("channels-dir", "")) or None)
            elif a.audio:
                card = a.audio if a.audio != "auto" else conf.get("audio-card")
                out = liveness(rw, lambda: audio_floor_db(card), hop=hop, n=AUDIO_N, seconds=AUDIO_S, audio_db=True,
                               sleep=lambda _s: None)
            else:
                out = liveness(rw, rw.smeter, hop=hop)
            print(json.dumps(out))
            return 0 if out["restored_ok"] else 1
        out = apply(rw, check=a.check)
        print(json.dumps(out))
        return 0
    except (ReadFailed, Refused, CatError, OSError) as e:
        print(json.dumps({"ok": False, "why": f"{type(e).__name__}: {e}"}))
        return 2
    except NotApplied as e:
        print(json.dumps({"ok": False, "why": f"NotApplied: {e}"}))
        return 1
    finally:
        if hasattr(rw, "close"):
            rw.close()


def hop_callables(rw):
    """(away, back): tune the CAT radio to a frequency in another band record and back to the dial it had.
    Receive only: a tune is not a key. The dial is never printed."""
    drv = rw.drv
    hz, _mode = drv.read_freq_mode()
    away_hz = 7_100_000 if not 6_900_000 < hz < 7_300_000 else 14_100_000

    def away():
        drv.set_freq(away_hz)
        time.sleep(0.5)

    def back():
        drv.set_freq(hz)
        time.sleep(0.5)
    return away, back


if __name__ == "__main__":
    sys.exit(main())
