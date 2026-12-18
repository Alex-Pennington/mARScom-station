#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""station_devices: the station's devices are present under their stable names, and the same
physical devices as last time. Opens no device.

  python3 -I tools/station_devices.py [--private DIR] [--state DIR] [--reset-baseline]
  python3 -I tools/station_devices.py --audio-inventory [--radio-head-env FILE]

Which devices are expected comes from the station's own files:
  gale-key.conf (radio_mode.HOST_CONF)  cat-port, ptt-port and audio-card, when the host keys a radio
  gale-rx.conf and gale-rx's unit        cat-port, audio-card and scu17-serial (gale_rx.load_conf,
                                         with the unit's Environment= winning, as gale-rx reads them)
  the radio table (radio-table)          each row driven by ale-scan is an SDR on this host's USB
A radio head on the LAN (Har's 857Draws unit) puts no serial port here, so none is expected.

Each device is resolved by its stable name only, through links and sysfs: a serial port by its
udev name (/dev/scu17-cat, /dev/scu17-ptt) to its tty and USB interface; an ALSA card by its card
id (/proc/asound/ID) to its device; an SDR by its USB ids (an SDRplay RSP2, RSPdx or RSPdxR2, or an RTL-SDR under either RTL2832U id). Its identity is where it sits (the USB
port path, or the device path for a card that is not USB), its USB ids and interface, and a hash of
its USB serial number. The serial itself is never printed or written; scu17-serial is only compared.
The CAT and PTT ports must be interfaces 00 and 01 of one SCU-17.

The first run writes the baseline (the identities and this boot's id) in --state (default
~/.local/state/greybeard-step0/devices.json) and passes on presence. Each later run compares: a
device that is missing, or is another physical device under the same name, fails. A run on a later
boot than the baseline's says the names held across a reboot. Nothing is reset or rebooted here;
--reset-baseline writes a new baseline when the hardware was changed on purpose.

A host with no station files at all (a fresh alpha unit: no gale-rx.conf, no gale-key.conf, no radio
table and no gale-rx unit settings) names no device, so nothing is measured: the row is NOT MEASURED,
not FAIL, and gale-rx's built-in defaults are not taken as a device the host must have. Station files
that name no device are NOT MEASURED too. A device the station files do name and that is missing
fails.

The audio inventory lists local PCM endpoints by stable ALSA card name and
PCM device number, with capture and playback capabilities. It reads kernel
metadata and leaves the device baseline alone.

Exit (device baseline): 0 every device present and (after the first run) the same; 1 one is missing or changed; 2 bad
station files, or none (NOT MEASURED).
"""
import argparse
import glob
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from alsa_inventory import audio_inventory  # noqa: E402

STATE = os.path.expanduser("~/.local/state/greybeard-step0")
# The USB ids of the SDRs a radio table row can name (the hardware's ids, not a station value). A model may ship
# under more than one id: the RTL-SDR's RTL2832U dongles enumerate as 0bda:2838 (most, the RTL-SDR Blog V3 and V4
# among them) or 0bda:2832. The row named rsp2 is the station's SDRplay scanner (ale-scan --source rsp2), which
# drives an RSP2, an RSPdx or an RSPdxR2 (src/sdr_model.h); their ids are the SDRplay API 3.15 installer's
# (install_lib.sh's 66-sdrplay.rules and usb.ids lines): 3010 RSP2/RSP2pro, 3030 RSPdx, 3060 RSPdxR2.
SDRPLAY_USB = (("1df7", "3010"), ("1df7", "3030"), ("1df7", "3060"))
SDR_USB = {"rsp2": SDRPLAY_USB, "rtl-sdr": (("0bda", "2838"), ("0bda", "2832"))}
SCU17_USB = ("10c4", "ea70")


class Roots:
    """Where the readings come from; tests point these at a fake tree."""

    def __init__(self, dev="/dev", sys_="/sys", proc="/proc"):
        self.dev, self.sys, self.proc = dev, sys_, proc


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def serial_hash(s):
    return hashlib.sha256(s.encode()).hexdigest()[:16] if s else None


def usb_device_dir(path):
    """The USB device directory at or above a sysfs path (the one with idVendor), or None."""
    p = os.path.realpath(path)
    while p and p != "/":
        if os.path.isfile(os.path.join(p, "idVendor")):
            return p
        p = os.path.dirname(p)
    return None


def usb_identity(ddir):
    return {"bus": "usb", "port": os.path.basename(ddir),
            "id": f"{read(os.path.join(ddir, 'idVendor'))}:{read(os.path.join(ddir, 'idProduct'))}",
            "serial": serial_hash(read(os.path.join(ddir, "serial")))}


def tty_identity(r, name):
    """A serial port's identity, by its stable name under /dev. None when it does not resolve."""
    link = os.path.join(r.dev, name)
    if not os.path.lexists(link):
        return None
    node = os.path.basename(os.path.realpath(link))
    sysdev = os.path.join(r.sys, "class", "tty", node, "device")
    if not os.path.exists(sysdev):
        return None
    intf = os.path.realpath(sysdev)
    while intf != "/" and not os.path.isfile(os.path.join(intf, "bInterfaceNumber")):
        intf = os.path.dirname(intf)
    ddir = usb_device_dir(sysdev)
    if ddir is None:
        return {"bus": "other", "path": os.path.relpath(os.path.realpath(sysdev), os.path.join(r.sys, "devices"))}
    ident = usb_identity(ddir)
    ident["interface"] = read(os.path.join(intf, "bInterfaceNumber")) if intf != "/" else None
    return ident


def card_identity(r, card_id):
    """An ALSA card's identity, by its card id. None when no card has that id."""
    link = os.path.join(r.proc, "asound", card_id)
    if not os.path.lexists(link):
        return None
    num = os.path.basename(os.path.realpath(link))  # cardN
    sysdev = os.path.join(r.sys, "class", "sound", num, "device")
    ddir = usb_device_dir(sysdev)
    if ddir is not None:
        return usb_identity(ddir)
    real = os.path.realpath(sysdev)
    return {"bus": "other", "path": os.path.relpath(real, os.path.realpath(os.path.join(r.sys, "devices")))}


def usb_by_ids(r, vid, pid):
    """Identities of every USB device with these ids."""
    out = []
    for d in sorted(glob.glob(os.path.join(r.sys, "bus", "usb", "devices", "*"))):
        if ":" in os.path.basename(d):
            continue
        if read(os.path.join(d, "idVendor")) == vid and read(os.path.join(d, "idProduct")) == pid:
            out.append(usb_identity(os.path.realpath(d)))
    return out


def dev_name(path):
    """A /dev path as the name under /dev, or None when it is not under /dev."""
    if not path or not path.startswith("/dev/"):
        return None
    return path[len("/dev/"):]


def expected(private=None, env=None, host_conf=None):
    """[(label, kind, name)] and the pinned SCU-17 serial (or None), from the station's files.
    kind: tty, card or sdr. Labels are anonymous."""
    import gale_rx
    import radio_mode
    pdir = gale_rx.private_dir(private)
    conf = gale_rx.load_conf(pdir)
    for k, v in (env or {}).items():
        if k in gale_rx.HOST_ENV:
            conf[k] = v
    key = {}
    hc = host_conf or radio_mode.HOST_CONF
    if os.path.exists(hc):
        key = radio_mode.read_kv(hc)
    want = []

    def add(label, kind, name):
        if name and (label, kind, name) not in want:
            want.append((label, kind, name))

    if conf.get("cat-port") or conf.get("scu17-serial") or key.get("cat-port"):
        add("CAT port", "tty", dev_name(key.get("cat-port") or conf.get("cat-port")) or "scu17-cat")
    if key.get("ptt-port"):
        add("PTT port", "tty", dev_name(key["ptt-port"]))
    add("radio audio", "card", conf.get("audio-card"))
    if key.get("audio-card") and key["audio-card"] != conf.get("audio-card"):
        add("keying audio", "card", key["audio-card"])
    table = conf.get("radio-table") or gale_rx.DEFAULTS["radio-table"]
    try:
        with open(table, encoding="utf-8") as f:
            radios = json.load(f).get("radios", [])
    except FileNotFoundError:
        radios = []
    except (OSError, ValueError) as e:
        raise ValueError(f"the radio table cannot be read: {e.__class__.__name__}")
    n = 0
    for row in radios:
        if isinstance(row, dict) and row.get("driver") == "ale-scan":
            n += 1
            add(f"SDR {n}", "sdr", str(row.get("radio") or ""))
    return want, (conf.get("scu17-serial") or None)


def has_station_files(private=None, env=None, host_conf=None):
    """True when the host has any station file a device can come from: gale-rx.conf, gale-key.conf, the radio
    table, or a device setting in gale-rx's unit environment. False on a fresh unit."""
    import gale_rx
    import radio_mode
    pdir = gale_rx.private_dir(private)
    if os.path.exists(os.path.join(pdir, "gale-rx.conf")):
        return True
    if os.path.exists(host_conf or radio_mode.HOST_CONF):
        return True
    if any((env or {}).get(k) for k in gale_rx.HOST_ENV):
        return True
    return os.path.exists(gale_rx.DEFAULTS["radio-table"])


def resolve(r, want, pinned=None):
    """{label: identity or None} and [problems] (each one line, no station value)."""
    found, problems = {}, []
    for label, kind, name in want:
        if kind == "tty":
            ident = tty_identity(r, name)
        elif kind == "card":
            ident = card_identity(r, name)
        else:
            ids = SDR_USB.get(name.lower())
            if ids is None:
                found[label] = None
                problems.append(f"{label}: no USB id is known for this SDR model")
                continue
            hits = [h for vid, pid in ids for h in usb_by_ids(r, vid, pid)]
            if len(hits) > 1:
                problems.append(f"{label}: {len(hits)} devices of this model on USB, one expected")
            ident = hits[0] if len(hits) == 1 else None
        found[label] = ident
        if ident is None and not any(p.startswith(label + ":") for p in problems):
            problems.append(f"{label}: not present under its stable name")
    cat, ptt = found.get("CAT port"), found.get("PTT port")
    if cat:
        if cat.get("bus") == "usb" and cat.get("id") == ":".join(SCU17_USB) and cat.get("interface") != "00":
            problems.append("CAT port: not the SCU-17's interface 00")
        if pinned and cat.get("serial") != serial_hash(pinned):
            problems.append("CAT port: not the SCU-17 with the serial number gale-rx.conf pins")
    if ptt and ptt.get("bus") == "usb" and ptt.get("id") == ":".join(SCU17_USB):
        if ptt.get("interface") != "01":
            problems.append("PTT port: not the SCU-17's interface 01")
        if cat and (cat.get("port"), cat.get("serial")) != (ptt.get("port"), ptt.get("serial")):
            problems.append("PTT port: not on the same SCU-17 as the CAT port")
    return found, problems


def boot_id(r):
    return read(os.path.join(r.proc, "sys", "kernel", "random", "boot_id")) or None


def check(r=None, private=None, state=STATE, env=None, host_conf=None, reset=False):
    """The row: {"status", "why", "devices": {label: present}, "baseline": written|same boot|held across a reboot}."""
    r = r or Roots()
    if not has_station_files(private, env, host_conf):
        return {"status": "NOT MEASURED", "why": "no station files on this host yet, so no device is named", "exit": 2}
    try:
        want, pinned = expected(private, env, host_conf)
    except (ValueError, OSError) as e:
        return {"status": "FAIL", "why": f"station files: {e}", "exit": 2}
    if not want:
        return {"status": "NOT MEASURED", "why": "the station files name no device", "exit": 2}
    found, problems = resolve(r, want, pinned)
    row = {"devices": {label: found[label] is not None for label, _, _ in want}}
    path = os.path.join(state, "devices.json")
    now_boot = boot_id(r)
    base = None
    if not reset:
        try:
            with open(path, encoding="utf-8") as f:
                base = json.load(f)
        except FileNotFoundError:
            base = None
        except (OSError, ValueError):
            return {**row, "status": "FAIL", "why": "the baseline cannot be read: --reset-baseline writes a new one",
                    "exit": 2}
    if base is not None:
        old = base.get("devices", {})
        for label, _, _ in want:
            if label not in old:
                problems.append(f"{label}: not in the baseline (--reset-baseline after a hardware change)")
            elif found[label] is not None and found[label] != old[label]:
                problems.append(f"{label}: another physical device under the stable name than the baseline's")
        for label in old:
            if label not in found:
                problems.append(f"{label}: in the baseline, no longer in the station files")
        row["baseline"] = "same boot" if base.get("boot_id") == now_boot else "held across a reboot"
    if problems:
        return {**row, "status": "FAIL", "why": "; ".join(problems), "exit": 1}
    if base is None:
        os.makedirs(state, mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"boot_id": now_boot, "devices": found}, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
        row["baseline"] = "written"
    n = len(want)
    why = {"written": f"{n} devices present; baseline written, a run after a reboot proves the names hold",
           "same boot": f"{n} devices present and the same as the baseline (same boot: no reboot proven yet)",
           "held across a reboot": f"{n} devices present and the same as the baseline, across a reboot"}[row["baseline"]]
    return {**row, "status": "PASS", "why": why, "exit": 0}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--private", help="gale-rx's private directory (default: gale-rx's own)")
    ap.add_argument("--state", default=STATE)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--reset-baseline", action="store_true")
    mode.add_argument("--audio-inventory", action="store_true", help="list local capture and playback endpoints")
    ap.add_argument("--radio-head-env", help="include the radio head's endpoints using this upstream settings file")
    a = ap.parse_args(argv)
    if a.radio_head_env and not a.audio_inventory:
        ap.error("--radio-head-env requires --audio-inventory")
    if a.audio_inventory:
        try:
            result = {"audio": audio_inventory(Roots().proc)}
        except OSError as exc:
            print(f"audio inventory: could not read ALSA metadata ({exc.strerror})", file=sys.stderr)
            return 2
        if a.radio_head_env:
            from radio_head import CatError, DrawsUnit
            try:
                result["radio_head_audio"] = DrawsUnit(a.radio_head_env).audio_inventory()
            except CatError as exc:
                print(f"audio inventory: {exc}", file=sys.stderr)
                return 2
        print(json.dumps(result))
        return 0
    import sound_card_ppm
    row = check(private=a.private, state=a.state, env=sound_card_ppm.unit_env(), reset=a.reset_baseline)
    for label, ok in row.get("devices", {}).items():
        print(f"  {label:<14} {'present' if ok else 'MISSING'}")
    print(f"devices: {row['status']}: {row['why']}")
    return row["exit"]


if __name__ == "__main__":
    sys.exit(main())
