#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_frontend: read the receiver front end (IPO, ATT, AGC, NB) of an FT-857D or FT-897D from
its EEPROM, read only (issue #116, first step). The map, its sources and where they disagree are
in docs/yaesu-cat-undocumented.md, "The front end".

  radio_frontend.py --draws-unit ~/.config/draws-station/upstream.env
        through rigctld on the 857Draws unit (radio_head.DrawsUnit.read_eeprom), on its upstream host
  radio_frontend.py --cat
        in the engineering take-over (gale-rx stopped): Read EEPROM on the CAT port, opened here
        (tools/eng_direct.py open_cat), or on the unit for a radio head

It reads the global bytes first (0068, 006A, 006C, 0078, 00A8), then, from the VFO and band they
name, the IPO/ATT byte of every band record of the VFO in use, and the active record's mode byte. It prints one JSON object: every
pair read, as hex, and the decode. It writes nothing to the radio, and prints no frequency.

It also reads the receive filters ("The receive filters" in the doc): the DSP bandpass on/off, its HPF and LPF
cutoffs, OP FILTER 1, the TX IF filter, the two optional-filter slot names, and the active record's CW/DIG narrow
flag. --raw adds every pair of the settings block and of the active band record, to compare two radios on the
bits no source names.

--dump PATH reads the whole EEPROM the read allows (every even address 0004-1FFE whose frame carries no
byte 08 or BE, BB only, through the same paths), so every value is recorded before any change to the
radio, the service-menu items whose addresses no source gives among them. It writes one JSON file, mode
0600, never over an existing one ({"pairs": {addr: hex}, the UTC times it started and finished, the path,
the addresses never sent}); PATH a directory names the file radio-eeprom-<UTC>.json in it. The file holds
the station's own values, its memory channels' frequencies among them: it is private and stays on the
station, in the private directory (~/.local/share/greybeard-ale/private). Only the count of pairs, the
file's path and a SHA-256 of the pairs are printed, never a value. It reads at most 16 addresses per
request, as --raw does, and waits DUMP_PACE_S between requests, so the unit's rigctld serves other work
between them. The unit's read holds the transmit lock for each request and sends nothing
while a transmission holds it; such a request, or any failed one, is tried again after DUMP_RETRY_WAIT_S,
DUMP_TRIES times in all. A request that fails every try is read again one address at a time, once each: an
address with no answer is listed in "no_answer", and after DUMP_END_RUN addresses in a row with no answer the
read stops and every address left is listed in "not_read" (both FT-897D and FT-857D at the stations answer one
byte of two, or nothing, from 1CF2 on). The printed line adds the number of addresses with no answer and the
first of them.
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# EEPROM addresses (CAT BB). CHIRP's FT-857/897 image is the EEPROM from 0066 on (CHIRP offset 0 =
# EEPROM 0066): its vfo_ab at image 02 is YO3GGX's 0068 bit 0, its nb at image 04 is YO3GGX's 006A
# bit 5, its mtr_atx_sel at image 2F is YO3GGX's 0095 bits 7-5, and its rf_power_hf at image 35 is
# YO3GGX's 009B.
IMAGE_BASE = 0x0066
A_VFO = 0x0068  # bit 0 VFO A/B (YO3GGX; CHIRP vfo_ab). Bits 7-6 CHIRP mem_vfo, not decoded by either
A_PANEL = 0x006A  # bit 5 NB; bits 1-0 AGC (YO3GGX and CHIRP disagree on the codes)
A_BANDS = 0x006C  # bits 3-0 VFO A's band, bits 7-4 VFO B's (CHIRP vfo_a_freq_range, vfo_b_freq_range)
A_DIG = 0x0078  # bits 7-5 DIG MODE: 5 is USER-U (Hamlib rigs/yaesu/ft857.c, ft857_get_status, enum ft857_digi)
A_AGC_ON = 0x00A8  # bit 5 AGC on/off (YO3GGX only; CHIRP leaves the byte unknown)
GLOBAL = (A_VFO, A_PANEL, A_BANDS, A_DIG, A_AGC_ON)
VFO_BASE = {"A": IMAGE_BASE + 0x54, "B": IMAGE_BASE + 0x54 + 16 * 28}  # CHIRP vfoa[16], vfob[16]
RECORD = 28  # CHIRP mem_struct
IPO_OFFSET = 2  # CHIRP mem_struct byte 2: skip, unknown, ipo (bit 5), att (bit 4)
# CHIRP's order of the 16 band records (ft857.py SPECIAL_MEMORIES, VFOa-1.8M .. VFOa-HF). YO3GGX
# names record 15 (0260 for VFO A) 60 m, and lists no record 2.
BANDS = ("1.8M", "3.5M", "5M", "7M", "10M", "14M", "18M", "21M", "24M", "28M", "50M", "FM", "AIR", "144M",
         "430M", "HF")
# The record's first byte: CHIRP mem_struct mode, bits 2-0, in CHIRP ft817.py MODES order.
RECORD_MODES = ("LSB", "USB", "CW", "CWR", "AM", "FM", "DIG", "PKT")
AGC_YO3GGX = {0b00: "SLOW", 0b10: "FAST", 0b01: "AUTO"}
AGC_CHIRP = {0: "AUTO", 1: "FAST", 2: "SLOW", 3: "OFF"}

# The receive filters (docs/yaesu-cat-undocumented.md, "The receive filters"). Each address is the even one of
# the pair that holds the field.
A_DSP_NR_BPF = 0x0092  # 0093: CHIRP dsp_nr bits 7-4, dsp_bpf bits 3-2 (menu 045), dsp_mic_eq bits 1-0
A_DSP_CUT = 0x0094  # 0094: CHIRP dsp_lpf bits 4-0 (menu 047); 0095: dsp_hpf bits 3-0 (menu 046), mtr_atx_sel 7-5
A_OP_FILTER = 0x00A2  # 00A3: CHIRP op_filter1 bit 0 (menu 064 OP FILTER 1), unknown33_1 bits 2-1, xvtr_sel 4-3
A_TX_IF = 0x00A4  # 00A4: CHIRP tx_if_filter bits 1-0 (menu 086 TX IF FILTER)
# CHIRP's op_filter1_name and op_filter2_name, 4 bytes each, at image 1C7D: EEPROM 1CE3-1CEA.
A_FILTER_NAMES = IMAGE_BASE + 0x1C7D
NAME_PAIRS = tuple(range(A_FILTER_NAMES - 1, A_FILTER_NAMES + 8, 2))  # 1CE2 .. 1CEA
FILTER_READS = (A_DSP_NR_BPF, A_DSP_CUT, A_OP_FILTER, A_TX_IF) + NAME_PAIRS
TX_IF = ("CFIL", "FIL1", "FIL2")  # CHIRP FILTERS; menu 086's values
DSP_BPF = ("60 Hz", "120 Hz", "240 Hz")  # CHIRP's list; the FT-897D manual's menu 045 says 60/120/240 Hz
DSP_HPF = tuple(f"{f} Hz" for f in (100, 160, 220, 280, 340, 400, 460, 520, 580, 640, 720, 760, 820, 880, 940,
                                    1000))
DSP_LPF = tuple(f"{f} Hz" for f in (1000, 1160, 1320, 1480, 1650, 1800, 1970, 2130, 2290, 2450, 2610, 2770,
                                    2940, 3100, 3260, 3420, 3580, 3740, 3900, 4060, 4230, 4390, 4550, 4710,
                                    4870, 5030, 5190, 5390, 5520, 5680, 5840, 6000))
# CHIRP ft857.py _CALLSIGN_CHARSET: the index it writes for each character of a filter name.
NAME_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ /"
# --raw: the settings block CHIRP lays out (image 00-53, EEPROM 0066-00B9), as pairs.
SETTINGS_BLOCK = tuple(range(IMAGE_BASE, VFO_BASE["A"], 2))
# CHIRP mem_struct bytes 12-19 are freq and offset: --raw never reads them, so it prints no frequency.
FREQ_OFFSETS = (12, 14, 16, 18)
MAX_PER_READ = 16  # gale-rx's eeprom_read and the unit's read take at most 16 addresses
# --dump: the whole range the read allows (radio_drivers.EEPROM_READ_RANGE, the Pi program's own check).
DUMP_RANGE = (0x0004, 0x1FFE)
DUMP_PACE_S = 0.5  # between two requests
DUMP_TRIES = 3  # per request
DUMP_RETRY_WAIT_S = 10.0
DUMP_END_RUN = 16  # addresses in a row with no answer: the radio's EEPROM read ends there


BEAT_S = 2.0  # the take-over's heartbeat (tools/eng_direct.py BEAT_S): the guard ends a session silent for 30 s


@contextlib.contextmanager
def beating():
    """Inside the engineering take-over (the guard's environment), beat its heartbeat from a thread while the body
    runs, as tools/eng_direct.py run_tool does for a tool it starts: a read or a set that takes longer than the guard's
    30 s without a beat is ended. Outside a take-over, nothing."""
    sess = None
    try:
        import eng_takeover
        sess = eng_takeover.session()
    except Exception:  # noqa: BLE001  no guard: nothing to beat
        sess = None
    if sess is None:
        yield
        return
    stop = threading.Event()

    def run():
        while not stop.is_set():
            if not sess.beat():
                return
            stop.wait(BEAT_S)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join(BEAT_S + 1)


def ipo_addr(vfo, band):
    """The IPO/ATT byte of VFO vfo's band record: even for every record."""
    return VFO_BASE[vfo] + RECORD * band + IPO_OFFSET


def sendable(a):
    """True when the read's frame carries no byte 08 or BE (the allow-list refuses those in any position)."""
    return not ({a >> 8, a & 0xFF} & {0x08, 0xBE})


def bit(b, n):
    return None if b is None else (b >> n) & 1


def decode_global(pairs):
    """pairs: {addr: (b1, b2)}. The VFO, its band and the global settings, with each source's reading."""
    vfo_b = pairs[A_VFO][0]
    panel = pairs[A_PANEL][0]
    bands = pairs[A_BANDS][0]
    dig = pairs[A_DIG][0]
    agc_on = pairs[A_AGC_ON][0]
    vfo = "B" if vfo_b & 1 else "A"
    band = (bands >> 4) if vfo == "B" else (bands & 0x0F)
    return {
        "vfo": vfo, "mem_vfo_bits_7_6": (vfo_b >> 6) & 3,
        "vfo_not_memory_ka7oei_bit7": bool(bit(vfo_b, 7)),
        "band_index": band, "band": BANDS[band],
        "nb": bool(bit(panel, 5)),
        "agc_bits_1_0": panel & 3,
        "agc_yo3ggx": AGC_YO3GGX.get(panel & 3, "not in YO3GGX's table"),
        "agc_chirp": AGC_CHIRP[panel & 3],
        "agc_on_yo3ggx_00A8_bit5": bool(bit(agc_on, 5)),
        "dig_mode_bits_7_5": dig >> 5, "dig_mode_user_u": dig >> 5 == 5,
    }


def decode_record(b):
    return {"ipo": bool(bit(b, 5)), "att": bool(bit(b, 4))}


def decode_record_head(b0, b1, b2):
    """A band record's first three bytes: the mode, the two narrow flags, and the bits no source names."""
    return {
        "mode": RECORD_MODES[b0 & 7],
        "cwdig_narrow": bool(bit(b1, 4)),  # CHIRP is_cwdig_narrow; KA7OEI's FT-817 "NAR (CW, CWN, DIG)"
        "fm_narrow": bool(bit(b1, 3)),  # CHIRP is_fm_narrow; YO3GGX "NAR (MFm) 0=FM, 1=FM-N"
        "byte0_bits_5_3_unnamed": (b0 >> 3) & 7,  # CHIRP unknown1
        "byte2_bits_3_0_unnamed": b2 & 0x0F,  # CHIRP unknown2
    }


def name_text(bs):
    """A filter name's 4 bytes, read both ways CHIRP treats them (as text and as charset indexes)."""
    ascii_ = "".join(chr(x) if 0x20 <= x < 0x7F else "." for x in bs)
    index = "".join(NAME_CHARSET[x] if x < len(NAME_CHARSET) else "." for x in bs)
    return {"hex": " ".join(f"{x:02X}" for x in bs), "as_ascii": ascii_, "as_chirp_index": index}


def decode_filters(pairs, agc_on):
    """pairs: {addr: (b1, b2)} for FILTER_READS. agc_on: the byte 00A8 (YO3GGX's DSP bits)."""
    nr_bpf = pairs[A_DSP_NR_BPF][1]  # 0093
    lpf, hpf = pairs[A_DSP_CUT]  # 0094, 0095
    opf = pairs[A_OP_FILTER][1]  # 00A3
    txif = pairs[A_TX_IF][0]  # 00A4
    mem = {}
    for a in NAME_PAIRS:
        mem[a], mem[a + 1] = pairs[a]
    n1 = [mem[A_FILTER_NAMES + i] for i in range(4)]
    n2 = [mem[A_FILTER_NAMES + 4 + i] for i in range(4)]
    bpf = (nr_bpf >> 2) & 3
    return {
        "dsp_dbf_bits_3_2_yo3ggx": (agc_on >> 2) & 3, "dsp_dbf_on_yo3ggx": (agc_on >> 2) & 3 == 3,
        "dsp_dnr_on_yo3ggx": bool(bit(agc_on, 1)), "dsp_dnf_on_yo3ggx": bool(bit(agc_on, 0)),
        "dsp_lpf_cutoff_chirp": DSP_LPF[lpf & 0x1F], "dsp_lpf_bits_4_0": lpf & 0x1F,
        "dsp_hpf_cutoff_chirp": DSP_HPF[hpf & 0x0F], "dsp_hpf_bits_3_0": hpf & 0x0F,
        "dsp_bpf_width_cw_chirp": DSP_BPF[bpf] if bpf < len(DSP_BPF) else f"code {bpf}",
        "dsp_nr_level_chirp": (nr_bpf >> 4) + 1,
        "op_filter1_chirp_00A3_bit0": bool(bit(opf, 0)), "unnamed_00A3_bits_2_1": (opf >> 1) & 3,
        "tx_if_filter_chirp": TX_IF[txif & 3] if (txif & 3) < 3 else "code 3", "tx_if_bits_1_0": txif & 3,
        "filter1_name": name_text(n1), "filter2_name": name_text(n2),
    }


def read_chunked(reader, addrs):
    out = {}
    addrs = list(addrs)
    for i in range(0, len(addrs), MAX_PER_READ):
        out.update(reader.read(addrs[i:i + MAX_PER_READ]))
    return out


def pair_hex(p):
    return "".join("??" if x is None else f"{x:02X}" for x in p)


class Unit:
    """radio_head.DrawsUnit.read_eeprom."""

    def __init__(self, upstream_env):
        import radio_head
        self.unit = radio_head.DrawsUnit(upstream_env)

    def read(self, addrs):
        return self.unit.read_eeprom(list(addrs))


def front_end(reader, raw=False):
    """The whole read: the global bytes, the VFO in use's 16 band records, the active record's head and the
    receive filters. raw: also every pair of the settings block and of the active record. One dict."""
    pairs = reader.read(list(GLOBAL))
    g = decode_global(pairs)
    recs = [ipo_addr(g["vfo"], i) for i in range(len(BANDS))]
    rp = reader.read([a for a in recs if sendable(a)])
    pairs.update(rp)
    active = ipo_addr(g["vfo"], g["band_index"])
    base = active - IPO_OFFSET
    mode = None
    unreadable = {"unreadable": "the address holds byte 08 or BE, which no frame carries"}
    head = dict(unreadable)
    if sendable(base):
        pairs.update(reader.read([base]))
        mode = RECORD_MODES[pairs[base][0] & 7]
        if active in pairs:
            head = decode_record_head(pairs[base][0], pairs[base][1], pairs[active][0])
    fp = reader.read(list(FILTER_READS))
    pairs.update(fp)
    filters = decode_filters(fp, pairs[A_AGC_ON][0])

    def rec(a):
        return dict(decode_record(rp[a][0]), addr=f"{a:04X}") if a in rp else dict(unreadable, addr=f"{a:04X}")
    out = {
        "reads": {f"{a:04X}": pair_hex(pairs[a]) for a in sorted(pairs)},
        "global": g,
        "active_record_ipo_att_addr": f"{active:04X}",
        "active": rec(active),
        "active_record_mode": mode,
        "active_record_head": dict(head, addr=f"{base:04X}"),
        "filters": filters,
        "bands": {BANDS[i]: rec(a) for i, a in enumerate(recs)},
    }
    if raw:
        rec_pairs = [a for a in range(base, base + RECORD, 2) if sendable(a) and a - base not in FREQ_OFFSETS]
        rawp = read_chunked(reader, [a for a in SETTINGS_BLOCK if sendable(a)] + rec_pairs)
        out["raw_settings_block"] = {f"{a:04X}": pair_hex(rawp[a]) for a in SETTINGS_BLOCK if a in rawp}
        out["raw_active_record"] = {f"{a:04X}": pair_hex(rawp[a]) for a in rec_pairs}
    return out


def dump_addrs():
    """(sent, never_sent): every even address of DUMP_RANGE, split on whether its frame may be sent."""
    every = range(DUMP_RANGE[0], DUMP_RANGE[1] + 1, 2)
    return [a for a in every if sendable(a)], [a for a in every if not sendable(a)]


def pairs_sha256(pairs):
    """SHA-256 of the pairs as "ADDR HEX\\n" lines in address order: the same dump gives the same sum."""
    return hashlib.sha256("".join(f"{a} {pairs[a]}\n" for a in sorted(pairs)).encode()).hexdigest()


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def dump_path(path, now):
    path = os.path.expanduser(path)
    if os.path.isdir(path):
        return os.path.join(path, now.strftime("radio-eeprom-%Y%m%dT%H%M%SZ.json"))
    return path


def dump(reader, path, via, sleep=time.sleep, now=utc_now):
    """Read every sendable pair of DUMP_RANGE and write the file (0600, never over one). Returns
    (path, count, sha256, no_answer): no_answer, the addresses that gave no answer, then every one not read
    after DUMP_END_RUN in a row gave none. Raises on a refused address; then nothing is written."""
    from radio_drivers import Refused  # an address refused is never tried again
    started = now()
    path = dump_path(path, started)
    if os.path.lexists(path):
        raise FileExistsError(f"{path} is there already: a dump never writes over one")
    sent, never = dump_addrs()
    got, no_answer, run = {}, [], 0
    stop = None
    for i in range(0, len(sent), MAX_PER_READ):
        if i:
            sleep(DUMP_PACE_S)
        chunk = sent[i:i + MAX_PER_READ]
        for attempt in range(1, DUMP_TRIES + 1):
            try:
                rep = reader.read(chunk)
                if not all(a in rep for a in chunk):
                    raise RuntimeError("the read gave no answer for every address")
                got.update(rep)
                run = 0
                break
            except Refused:
                raise
            except Exception:  # noqa: BLE001  CatError, RuntimeError, OSError: tried again
                if attempt < DUMP_TRIES:
                    sleep(DUMP_RETRY_WAIT_S)
        else:
            for a in chunk:  # one address at a time, once each
                sleep(DUMP_PACE_S)
                try:
                    one = reader.read([a])
                except Refused:
                    raise
                except Exception:  # noqa: BLE001
                    one = {}
                if a in one:
                    got[a] = one[a]
                    run = 0
                    continue
                no_answer.append(a)
                run += 1
                if run >= DUMP_END_RUN:
                    stop = sent.index(a) + 1
                    break
        if stop is not None:
            break
    not_read = sent[stop:] if stop is not None else []
    pairs = {f"{a:04X}": pair_hex(got[a]) for a in sent if a in got}
    digest = pairs_sha256(pairs)
    doc = {"what": "radio EEPROM dump, read only (Read EEPROM, BB)", "via": via,
           "started_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "finished_utc": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
           "range": f"{DUMP_RANGE[0]:04X}-{DUMP_RANGE[1]:04X}", "count": len(pairs), "sha256": digest,
           "never_sent": [f"{a:04X}" for a in never], "no_answer": [f"{a:04X}" for a in no_answer],
           "not_read": [f"{a:04X}" for a in not_read], "pairs": pairs}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=0)
            f.write("\n")
    except BaseException:
        os.unlink(path)
        raise
    os.chmod(path, 0o600)
    return path, len(pairs), digest, no_answer + not_read


class Cat:
    """Read EEPROM (BB) on the CAT port, opened here (the engineering take-over: gale-rx is stopped); every frame
    passes radio_drivers' guard and allow-list. A radio head is read on its unit (Unit)."""

    def __init__(self, drv):
        if not getattr(drv, "offers_eeprom_read", False):
            raise RuntimeError("the radio's CAT driver offers no EEPROM read")
        self.drv = drv

    def read(self, addrs):
        import radio_drivers
        out = {}
        for a in addrs:
            b = self.drv.read_eeprom(radio_drivers.check_eeprom_addr(a))
            out[a] = (b[0], b[1])
        return out

    def close(self):
        self.drv.close()


def cat_reader():
    """The take-over's reader: Cat on the CAT port, or Unit for a radio head, from the station's files."""
    import eng_direct
    conf, _radios, _name, row = eng_direct.station_cat()
    if eng_direct.is_unit(row):
        return Unit(os.path.expanduser(conf["draws-upstream-env"])), "draws-unit"
    return Cat(eng_direct.open_cat(conf, row)), "cat"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--draws-unit", metavar="UPSTREAM_ENV")
    g.add_argument("--cat", action="store_true",
                   help="the CAT port directly, or the unit for a radio head (the engineering take-over)")
    ap.add_argument("--raw", action="store_true",
                    help="also print every pair of the settings block (0066-00B9) and of the active band record")
    ap.add_argument("--dump", metavar="PATH",
                    help="read every pair 0004-1FFE into PATH (0600, private: it stays on the station); "
                         "prints only the count and a checksum")
    a = ap.parse_args(argv)
    if a.dump and a.raw:
        ap.error("--dump and --raw are separate reads")
    via = "draws-unit"
    if a.cat:
        try:
            reader, via = cat_reader()
        except Exception as e:  # noqa: BLE001  one line, exit 1
            print(json.dumps({"ok": False, "why": f"{type(e).__name__}: {e}"}))
            return 1
    else:
        reader = Unit(os.path.expanduser(a.draws_unit))
    try:
        with beating():
            return _run(a, reader, via)
    finally:
        if hasattr(reader, "close"):
            reader.close()


def _run(a, reader, via):
    if a.dump:
        try:
            path, count, digest, missing = dump(reader, a.dump, via)
        except Exception as e:  # noqa: BLE001  one line, exit 1
            print(json.dumps({"ok": False, "why": f"{type(e).__name__}: {e}"}))
            return 1
        print(json.dumps({"ok": True, "file": path, "count": count, "sha256": digest, "no_answer": len(missing),
                          "first_no_answer": f"{missing[0]:04X}" if missing else None}))
        return 0
    try:
        out = front_end(reader, raw=a.raw)
    except Exception as e:  # noqa: BLE001  one line, exit 1
        print(json.dumps({"ok": False, "why": f"{type(e).__name__}: {e}"}))
        return 1
    print(json.dumps(dict(ok=True, **out), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
