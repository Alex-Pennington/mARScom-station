#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_install: the radio-side install of a member's station (greybeard-ale-public#93). It sets up gale-rx
(the station controller) and gale-key (the keying service) for ONE transceiver and, when one is fitted, ONE
SDRplay receiver. The radio is a data file in plans/radios/ (D16) and one row in the radio table.

  tools/radio_install.py --radio MODEL [--ptt-line rts|dtr] [options]
  tools/radio_install.py --list [--json]
  tools/radio_install.py --radio MODEL --dry-run [--json]

For an agent, a setup GUI or a person: no questions, flags in, an exit code and, with --json, one JSON object out.

  --radio MODEL      the data file's name in plans/radios/ (ft897d or ft897d.json). A radio is identified by
                     its own answer only where its family has an identity command (IDENTITY below: none has
                     one in the drivers' allow-list today), so the model is taken from this argument.
  --list             print the radio models the installer offers, and exit
  --dry-run          print every change it would make and make none. It reads the system and, unless
                     --no-radio-check, asks the radio for its frequency and mode (a read; it keys nothing)
  --json             the result as one JSON object on stdout (log lines go to stderr)
  --cat-port PATH    the radio's CAT port, a /dev/serial/by-id/ link. Found from the system when there is one
  --ptt-port PATH    the PTT port (a second by-id link, never the CAT port). Found when the CAT port's USB
                     device has an interface 01 beside its interface 00
  --ptt-line rts|dtr the PTT line on the PTT port. Required for a transmitting radio: there is no default
  --audio-card NAME  the radio's ALSA card id. Found when exactly one USB sound card has capture and playback
  --audio-group G    the group that may open the sound card (default audio). The service gets it
  --user USER        the station user (default: who runs this). Installs as that user, sudo -n for root steps
  --terminal NAME    the store folder name (default: this host's short name)
  --sdr-input A|B|C|H  the SDRplay input (default: the model's)
  --no-radio-check   do not ask the radio; the ports must then be given. With the CAT port and the PTT port on
                     two USB devices, an install of a transmitting radio is refused (the read is what shows which
                     adapter is which); a --dry-run only warns
  --build            also run scripts/install_rx_sched.sh to build the decoders into the rx-sched lib
  --core-port N      the message core's port on 127.0.0.1, written into gale-rx's unit
  --table FILE       install this radio table (the operator's radios.json), byte for byte, in place of the
                     generated one. A PTT port that it does not name goes into gale-key.conf. Its data files come
                     from radios/ beside FILE, else from plans/radios/
  --outbox DIR       the outbox gale-key keys from (default /var/lib/gale-rx/outbox); keyed-dir is DIR/keyed
  --no-keying-start  install gale-key and its approver but enable neither, and give the port rule no
                     gale-key start: nothing opens the PTT port until a person enables gale-key

Exit: 0 ready for the steps (warnings may be listed); 1 a change failed part way; 2 refused before any change
(a bad argument, an unknown model, a missing package); 3 not found or not answering (no radio, a radio that does
not answer at its data file's settings, no sound card, ports it cannot choose between): nothing changed.

It never keys a radio, never starts a service and writes no marker (DUMMY_LOAD_CONFIRMED, PTT_CONFIRMED,
ON_AIR_ENABLED). It ends at "ready for the steps" (docs/gale-tx.md). The SDRplay API stays a hand install: it
is detected and reported, never downloaded. A rerun with the same flags changes nothing.

Test options: --root DIR prefixes every path with DIR and writes without sudo, systemctl or udevadm; --home DIR
is the user's home then.
"""
import argparse
import getpass
import grp
import glob
import hashlib
import importlib.util
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
REPO = os.path.dirname(HERE)

import alsa_inventory  # noqa: E402
import audio_setup  # noqa: E402
import radio_drivers  # noqa: E402

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_NOTFOUND = 0, 1, 2, 3
# Two adapters in the wrong order: the controller would open the PTT adapter at each start and each retry.
READ_FIRST = ("the control port and the PTT port are on two different USB adapters. The station must read the radio one "
              "time, to know which adapter is which. Switch the radio on, connect it to a dummy load, and install again. "
              "If the radio still does not answer, the two ports can be in the wrong order")

BY_ID = "/dev/serial/by-id/"
BY_PATH = "/dev/serial/by-path/"
# The two-port bridge of the SCU-17 and others. gale-key takes only its interface 01 as a PTT port (gale_key.py
# check_by_id_ptt_port), so interface 00 of such a chip is never one, on the same device or on another.
CP2105 = ("10c4", "ea70")
SAME_IDENTITY = ("the two USB adapters cannot be told apart: they have the same USB identity and no serial "
                 "number of their own. This wiring is not supported. Use an interface with two ports, or two adapters "
                 "of different types")
KEY_LIB = "/usr/local/lib/greybeard-ale"
KEY_MODULES = ("gale_key.py", "cat_guard.py", "radio_mode.py", "gale_msg.py", "services.py")
RX_LIB = ".local/lib/greybeard-ale/rx-sched"
RX_MODULES = ("gale_rx.py", "burst_meta.py", "gale_flac.py", "m110a_check.py", "content_check.py", "rx_events.py",
              "daylog.py", "cat_guard.py", "radio_mode.py", "radio_drivers.py", "frontend_set.py", "radio_frontend.py",
              "services.py", "sis.py", "gale_tx.py", "scan_driver.py", "scan_set.py", "merge_plan.py", "channels.py",
              "qrg_plan.py", "ale_schedule.py", "audio_setup.py", "alsa_inventory.py", "ale_ctl.py", "ale_rlsu.py",
              "live_110a.py", "radio_head.py", "draws_ssh_held", "arq_ctl.py", "appa_tx.py")
RX_OPTIONAL = ("gale_voice.py", "gale_melpe.py")
RX_CONF = ".local/share/greybeard-ale/private/rx-sched/gale-rx.conf"  # under the station user's home
ETC = "/etc/greybeard-ale"
STATE = "/var/lib/gale-key"
SPOOL = "/var/lib/gale-rx/outbox"
RULES = "/etc/udev/rules.d/99-greybeard-radio-ports.rules"
UNITS = "/etc/systemd/system"
BACKUPS = "/var/backups/greybeard-radio-install"
SDRPLAY_USB_VENDOR = "1df7"
RADIO_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
CARD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
TERMINAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
BYID_NAME_RE = re.compile(r"^[A-Za-z0-9_.:+-]{1,200}$")
HOME_RE = re.compile(r"^/[A-Za-z0-9_./@+-]+$")
PROP_RE = re.compile(r"^[A-Za-z0-9_.:+/=-]{1,200}$")

# family -> function(driver) -> the model text the radio reports. A family goes in here only when the drivers'
# allow-list carries its identity command. None does today (the CI-V 19 00 is not allowed), so the model is
# always the --radio argument; when a family is listed, the radio's answer must match the data file's model.
IDENTITY = {}


class Refused(Exception):
    """Exit 2: nothing was changed."""


class NotFound(Exception):
    """Exit 3: nothing was changed."""


class Failed(Exception):
    """Exit 1: a change failed part way."""


def say(msg):
    print(f"radio_install: {msg}", file=sys.stderr)


# ---- the radio models ---------------------------------------------------------------------------------------

def radios_dir(repo=REPO):
    return os.path.join(repo, "plans", "radios")


def load_models(repo=REPO):
    """[{file, radio, model, family, tested, transmit_family}] for each data file that parses, by name. A family is
    walked for transmit when one of its files is tested (Recommendation 5 of the #93 plan)."""
    out, walked = [], set()
    for path in sorted(glob.glob(os.path.join(radios_dir(repo), "*.json"))):
        fname = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                spec = radio_drivers.parse_radio_file(f.read(), fname)
        except (OSError, radio_drivers.Refused):
            continue
        if spec["tested"]:
            walked.add(spec["family"])
        out.append({"file": fname, "radio": fname[:-5], "model": spec["model"], "family": spec["family"],
                    "tested": spec["tested"], "spec": spec})
    for m in out:
        fam = radio_drivers.FAMILIES[m["family"]]
        m["transmit"] = m["family"] in walked and not fam.set_only
    return out


def pick_model(models, name):
    key = name[:-5] if name.endswith(".json") else name
    for m in models:
        if m["radio"] == key:
            return m
    raise Refused(f"no radio model {name!r}: --list shows the {len(models)} offered "
                  f"({', '.join(m['radio'] for m in models) or 'none'})")


# ---- what the system has -------------------------------------------------------------------------------------

class System:
    """The live system, read under an optional root prefix (a test root). Every read goes through here."""

    def __init__(self, root="", udev_props=None, run=None):
        self.root = root
        self._props = udev_props or self._udev_props
        self._run = run or self._real_run

    def p(self, path):
        return self.root + path

    def _real_run(self, argv, **kw):
        return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, **kw)

    def _udev_props(self, path):
        r = self._run(["udevadm", "info", "-q", "property", "-n", os.path.realpath(path)])
        if r.returncode != 0:
            return {}
        return dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)

    def udev_props(self, path):
        return self._props(self.p(path))

    def by_id_ports(self):
        d = self.p(BY_ID)
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return []
        return [BY_ID + n for n in names if BYID_NAME_RE.match(n)]

    def usb_twin(self, port):
        """True when another USB serial tty has the identity of this port and no by-id link of its own: the two
        adapters have the same link name, and only one of them gets it. Reads names and udev properties."""
        d = self.p(BY_PATH)
        try:
            names = [n for n in os.listdir(d) if "usb" in n]
        except OSError:
            return False
        linked = {os.path.realpath(self.p(p)) for p in self.by_id_ports()}
        mine = usb_identity(self.udev_props(port))
        return mine is not None and any(os.path.realpath(d + n) not in linked
                                        and usb_identity(self.udev_props(BY_PATH + n)) == mine for n in names)

    def audio_cards(self):
        proc = self.p("/proc")
        both = audio_setup.both(alsa_inventory.audio_inventory(proc))
        return sorted(c for c in both if audio_setup.usb_card(c, proc))

    def sdrplay_device(self):
        for vf in glob.glob(self.p("/sys/bus/usb/devices/*/idVendor")):
            try:
                with open(vf) as f:
                    if f.read().strip().lower() == SDRPLAY_USB_VENDOR:
                        return True
            except OSError:
                continue
        return False

    def sdrplay_api(self):
        pats = ["/usr/local/lib/libsdrplay_api.so*", "/usr/lib/libsdrplay_api.so*", "/usr/lib/*/libsdrplay_api.so*",
                "/opt/sdrplay_api/libsdrplay_api.so*"]
        return any(glob.glob(self.p(p)) for p in pats)


def iface(path):
    m = re.search(r"-if([0-9a-fA-F]{2})(?:-|$)", path)  # a ttyACM link ends at the number
    return m.group(1) if m else None


def usb_identity(props):
    """(vendor, model, serial number or "") of a port's USB device, or None when udev does not give it."""
    if not props.get("ID_VENDOR_ID") or not props.get("ID_MODEL_ID"):
        return None
    return props["ID_VENDOR_ID"], props["ID_MODEL_ID"], props.get("ID_SERIAL_SHORT", "")


def usb_socket(props):
    """ID_PATH without the interface: the USB socket. Two ports of one device have the same one."""
    return re.sub(r":\d+\.\d+$", "", props.get("ID_PATH", ""))


def same_device(system, a, b):
    """False only when udev shows that the two ports are on different USB devices."""
    pa, pb = system.udev_props(a), system.udev_props(b)
    if usb_identity(pa) is None or usb_identity(pb) is None:
        return True  # not known: the checks for one device stay
    if usb_identity(pa) != usb_identity(pb):
        return False
    return not (usb_socket(pa) and usb_socket(pb) and usb_socket(pa) != usb_socket(pb))


def ptt_refusal(system, cat, ptt):
    """Why this port must not be the PTT port beside this CAT port, or None."""
    if ptt == cat:
        return "the PTT port is not the CAT port"
    one = same_device(system, cat, ptt)
    if iface(ptt) == "00" and one:
        return f"--ptt-port {ptt} is interface 00, the CAT interface: the ports look swapped"
    if iface(ptt) == "00" and (usb_identity(system.udev_props(ptt)) or ())[:2] == CP2105:
        return (f"--ptt-port {ptt} is interface 00 of a two-port CP2105 adapter, which the keying service never takes: "
                "use its interface 01")
    if not one and usb_identity(system.udev_props(cat)) == usb_identity(system.udev_props(ptt)):
        return SAME_IDENTITY
    return None


def cat_candidates(ports):
    """The ports that can be the radio's CAT port: each interface 00, else each device with no interface number."""
    return [p for p in ports if iface(p) == "00"] or [p for p in ports if iface(p) is None]


def choose_ports(system, cat, ptt, need_ptt):
    """(cat_port, ptt_port or None, notes). Given ports are checked, others found. Never guesses between devices."""
    ports = system.by_id_ports()
    for name, v in (("--cat-port", cat), ("--ptt-port", ptt)):
        if v is not None:
            if not v.startswith(BY_ID) or not BYID_NAME_RE.match(v[len(BY_ID):]):
                raise Refused(f"{name} is a {BY_ID} link, not {v!r}")
            if v not in ports:
                raise NotFound(f"{name} {v} is not on this system")
    if cat is not None and iface(cat) not in (None, "00"):
        raise Refused(f"--cat-port {cat} is not interface 00: only a CAT port (interface 00, or a device with no "
                      "interface number) is opened; opening the PTT interface can raise the keying line")
    if cat is None:
        if not ports:
            raise NotFound("no USB serial port found (nothing in /dev/serial/by-id): is the radio's cable plugged in?")
        cands = cat_candidates(ports)
        if len(cands) != 1:
            raise NotFound(f"{len(cands) or len(ports)} serial ports could be the radio's CAT port: give --cat-port "
                           f"(one of {', '.join(os.path.basename(p) for p in (cands or ports))})")
        cat = cands[0]
    if need_ptt and ptt is None:
        mate = re.sub(r"-if00-", "-if01-", cat)
        if mate != cat and mate in ports:
            ptt = mate
        else:
            raise NotFound("the PTT port is not obvious (no interface 01 beside the CAT port's interface 00): give --ptt-port")
    why = None if ptt is None else ptt_refusal(system, cat, ptt)
    if why:
        raise Refused(why)
    if any(system.usb_twin(p) for p in (cat, ptt) if p is not None):
        raise Refused(SAME_IDENTITY)
    return cat, (ptt if need_ptt else None)


def choose_card(system, wanted):
    cards = system.audio_cards()
    if wanted is not None:
        if not CARD_RE.match(wanted):
            raise Refused("--audio-card is the ALSA card id (letters, digits, _), never an index")
        if wanted not in cards:
            raise NotFound(f"no USB sound card {wanted} with capture and playback (found: {', '.join(cards) or 'none'})")
        return wanted
    if len(cards) != 1:
        raise NotFound("no USB sound card with capture and playback found" if not cards else
                       f"{len(cards)} USB sound cards could be the radio's ({', '.join(cards)}): give --audio-card")
    return cards[0]


def check_radio(model, cat_port, opener, identity=None):
    """The radio answers CAT at its data file's settings: one read of frequency and mode, never a write that
    changes it. Returns a result dict (no frequency in it). Set-only families cannot read back and are not asked."""
    spec = model["spec"]
    fam = radio_drivers.FAMILIES[spec["family"]]
    if fam.set_only:
        return {"checked": False, "why": "the family is set-only: the radio reports nothing to check"}
    try:
        drv = opener(spec, cat_port)
    except radio_drivers.CatError as e:
        raise NotFound(f"the radio's CAT port did not open: {e}")
    try:
        try:
            _hz, mode = drv.read()
        except (radio_drivers.CatError, radio_drivers.Refused) as e:
            raise NotFound(f"no radio answered at {spec['model']}'s settings (baud {spec['baud']}, "
                           f"{spec['stop_bits']} stop bits): {e}")
        if not isinstance(mode, str) or not mode or mode.startswith("RAW"):
            raise NotFound("the radio answered but its mode is not one its data file names: wrong model or settings?")
        reported = None
        fn = (identity if identity is not None else IDENTITY).get(spec["family"])
        if fn is not None:
            reported = fn(drv)
            if reported != spec["model"]:
                raise NotFound(f"the radio reports itself as {reported!r}, and --radio names {spec['model']!r}")
    finally:
        close = getattr(drv, "close", None)
        if close:
            close()
    return {"checked": True, "mode": mode, "identity": reported or "from the data file (the family has no identity command)"}


# ---- what is installed ---------------------------------------------------------------------------------------

def jdump(obj):
    return (json.dumps(obj, indent=2) + "\n").encode()


def build_table(model, name, cat_port, ptt_port, transmit, sdr, sdr_input, card):
    rows = [{"radio": name, "hfPortDescr": f"{model['model']} on its own CAT{' and PTT' if transmit else ''} port",
             "hfChannelType": "simplex", "transmit": transmit, "receive": True,
             "freq_range_hz": list(radio_drivers.FREQ_RANGE_HZ), "modes": ["DIG"], "driver": "gale-rx",
             "ptt": "gale-key" if transmit else None, "driver_file": model["file"],
             "recordings_dir": f"rx-{name}"[:32], "radioActiveAntenna": 1, "radioScanSet": None,
             "cat_port": cat_port}]
    if transmit:
        rows[0]["ptt_port"] = ptt_port
    antennas = [{"antennaIndex": 1, "antennaModel": f"the {model['model']}'s antenna",
                 "antennaMode": "RxTx" if transmit else "RxOnly"}]
    patch = [(f"{name}:data", f"audio:{card}"), (f"{name}:cat", "usb-serial:cat")]
    if transmit:
        patch.append((f"{name}:ptt", "usb-serial:ptt"))
    if sdr:
        row = {"radio": "sdr", "hfPortDescr": "SDRplay receiver, the ALE scanner", "hfChannelType": "listen",
               "transmit": False, "receive": True, "freq_range_hz": [1000, 2000000000], "modes": ["USB"],
               "driver": "ale-scan", "ptt": None, "driver_file": None, "radioActiveAntenna": 2,
               "radioScanSet": "each worked service's receive.scan_plan"}
        if sdr_input:
            row["sdrInput"] = sdr_input
        rows.append(row)
        antennas.append({"antennaIndex": 2, "antennaModel": "the SDRplay's receive antenna", "antennaMode": "RxOnly"})
        patch.append(("sdr:usb", "ale-scan"))
    return {"version": 1, "radios": rows, "antennaTable": antennas,
            "patchConnectionsTable": [{"patchPortA": a, "patchPortB": b, "patchConnectionStatus": "seized"}
                                      for a, b in patch]}


def validate_table(table, model, work, files=None):
    """The table as the controller reads it (gale_rx.load_radio_table), from a staged copy owned by this user."""
    try:
        import gale_rx
    except ImportError as e:
        raise Failed(f"installer fault: gale_rx cannot be imported ({e})")
    d = os.path.join(work, "table-check")
    os.makedirs(os.path.join(d, gale_rx.RADIO_FILES), exist_ok=True)
    with open(os.path.join(d, "radios.json"), "wb") as f:
        f.write(jdump(table))
    os.chmod(os.path.join(d, "radios.json"), 0o644)
    if files is None:
        with open(os.path.join(radios_dir(), model["file"]), "rb") as src:
            files = {model["file"]: src.read()}
    for n, data in files.items():
        dest = os.path.join(d, gale_rx.RADIO_FILES, n)
        with open(dest, "wb") as f:
            f.write(data)
        os.chmod(dest, 0o644)
    try:
        gale_rx.load_radio_table(os.path.join(d, "radios.json"), os.getuid())
    except gale_rx.Refused as e:
        raise Failed(f"installer fault: the radio table it would write is refused by the controller: {e}")


def udev_block(label, props, user, role):
    for k in ("ID_VENDOR_ID", "ID_MODEL_ID"):
        if not PROP_RE.match(props.get(k, "")):
            raise NotFound(f"cannot read the {role} port's USB identity ({k}): is udevadm there, and the cable in?")
    ident = "ID_SERIAL_SHORT" if PROP_RE.match(props.get("ID_SERIAL_SHORT", "")) else "ID_PATH"
    if not PROP_RE.match(props.get(ident, "")):
        raise NotFound(f"the {role} port has neither a USB serial number nor a path to match its rule on")
    ln = [f'# the {role} port', f'ACTION=="remove", GOTO="{label}"', f'SUBSYSTEM!="tty", GOTO="{label}"',
          f'KERNEL!="ttyUSB[0-9]*|ttyACM[0-9]*", GOTO="{label}"',
          f'ENV{{ID_VENDOR_ID}}!="{props["ID_VENDOR_ID"]}", GOTO="{label}"',
          f'ENV{{ID_MODEL_ID}}!="{props["ID_MODEL_ID"]}", GOTO="{label}"',
          f'ENV{{{ident}}}!="{props[ident]}", GOTO="{label}"']
    ifn = props.get("ID_USB_INTERFACE_NUM", "")
    if re.fullmatch(r"[0-9a-fA-F]{2}", ifn):
        ln.append(f'ENV{{ID_USB_INTERFACE_NUM}}!="{ifn}", GOTO="{label}"')
    ln.append('ENV{ID_MM_DEVICE_IGNORE}="1"')
    if role == "CAT":
        ln.append(f'RUN+="/usr/bin/setfacl -m u:{user}:rw $devnode"')
    else:
        ln.append('OWNER:="root", GROUP:="gale-ptt", MODE:="0660", TAG+="systemd"')
        ln.append('ACTION=="add", ENV{SYSTEMD_WANTS}+="gale-key.service"')
    ln.append(f'LABEL="{label}"')
    return "\n".join(ln) + "\n"


def match_key(props):
    ident = props.get("ID_SERIAL_SHORT") or props.get("ID_PATH")
    ifn = props.get("ID_USB_INTERFACE_NUM", "")
    return (props.get("ID_VENDOR_ID"), props.get("ID_MODEL_ID"), ident,
            ifn.lower() if re.fullmatch(r"[0-9a-fA-F]{2}", ifn) else None)


def load_table(path, model):
    """(table, its bytes, {data file name: bytes}) from an operator's radios.json: one transmitting gale-rx row
    of this model, keyed by gale-key. A port that the row names is a /dev/serial/by-id/ link."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        table = json.loads(raw.decode("utf-8"))
        mine = [r for r in table["radios"] if r.get("transmit")]
        if len(mine) != 1 or mine[0].get("driver") != "gale-rx" or mine[0].get("ptt") != "gale-key" \
                or mine[0].get("driver_file") != model["file"]:
            raise Refused("--table must hold one transmitting row, driver gale-rx, keyed by gale-key, with the "
                          "data file of --radio")
        if any(k in mine[0] and not str(mine[0][k]).startswith(BY_ID) for k in ("cat_port", "ptt_port")):
            raise Refused(f"--table names a port that is not a {BY_ID} link")
        names = sorted({r["driver_file"] for r in table["radios"] if r.get("driver_file")})
        if any(os.path.basename(n) != n for n in names):
            raise Refused("--table names a data file that is not a plain name")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Refused("--table is not a radio table") from None
    files = {}
    for n in names:
        own = os.path.join(os.path.dirname(path), "radios", n)
        try:
            with open(own if os.path.isfile(own) else os.path.join(radios_dir(), n), "rb") as f:
                files[n] = f.read()
        except OSError:
            raise Refused("--table names a data file that is in neither radios/ beside it nor plans/radios/") from None
    return table, raw, files


def render_rules(cat_props, ptt_props, user, start_keying=True):
    head = ("# SPDX-License-Identifier: GPL-3.0-or-later\n# The radio's own ports (tools/radio_install.py): ModemManager\n"
            "# off both, the CAT port open to the station user by ACL, the PTT port root:gale-ptt 0660 and held by\n"
            "# gale-key alone. Takes effect at the next plug-in of the cable or the next boot (never udevadm trigger).\n")
    out = head + udev_block("greybeard_radio_cat_end", cat_props, user, "CAT")
    if ptt_props is not None:
        a, b = match_key(cat_props), match_key(ptt_props)
        if a == b or (a[:3] == b[:3] and (a[3] is None or b[3] is None)):
            raise Refused(SAME_IDENTITY)
        out += udev_block("greybeard_radio_ptt_end", ptt_props, user, "PTT")
    if not start_keying:
        out = "".join(ln for ln in out.splitlines(True) if "SYSTEMD_WANTS" not in ln)
    return out.encode()


def render_key_conf(a):
    return (f"# gale-key host file (tools/radio_install.py): host plumbing. The radio table names the PTT port.\n"
            f"# The kiosk's settings take the place of ptt-line once written. docs/gale-tx.md.\n"
            f"ptt-line = {a['ptt_line']}\n" + (f"ptt-port = {a['ptt_port']}\n" if a.get("ptt_port") else "")
            + f"cat-ptt = off\naudio-card = {a['card']}\n"
            f"station-dir = {a['home']}/greybeard-ale\nstate-dir = {STATE}\nsocket = /run/gale-key/key.sock\n"
            f"unkey-socket = /run/gale-key/unkey.sock\nrx-socket = /run/gale-rx/control.sock\noutbox = {a.get('outbox') or SPOOL}\n"
            + (f"keyed-dir = {a['outbox']}/keyed\n" if a.get("outbox") else "")).encode()


def render_key_units(a):
    key = f"""# gale-key: the station's one keying service (tools/radio_install.py).
[Unit]
Description=gale-key, the station's keying service
After=local-fs.target gale-rx.service
StartLimitIntervalSec=0

[Service]
Type=simple
User={a['user']}
SupplementaryGroups=gale-ptt dialout {a['audio_group']}
RuntimeDirectory=gale-key
RuntimeDirectoryMode=0700
ExecStart=/usr/bin/python3 -I {KEY_LIB}/gale_key.py --serve --conf {ETC}/gale-key.conf
Restart=always
RestartSec=2
RestartSteps=10
RestartMaxDelaySec=60
KillMode=mixed
TimeoutStopSec=15
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
"""
    approver = f"""# gale-key's root approver (tools/radio_install.py): it writes the steps' markers on a step made on the
# kiosk's screen, asked only by gale-key.service. It opens no port and keys nothing.
[Unit]
Description=gale-key's root approver, the steps' markers
After=local-fs.target gale-key.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=root
Group=gale-ptt
RuntimeDirectory=gale-key-approver
RuntimeDirectoryMode=0750
ExecStart=/usr/bin/python3 -I {KEY_LIB}/gale_key.py --approver --conf {ETC}/gale-key.conf
Restart=always
RestartSec=2
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths={STATE}
ProtectHome=read-only
PrivateTmp=yes
RestrictAddressFamilies=AF_UNIX

[Install]
WantedBy=multi-user.target
"""
    return key.encode(), approver.encode()


def render_rx_conf(old, serial):
    """gale-rx.conf for the installed radio: no `radio =` line, so a controller installed with no radio
    (radio = none, scripts/install.sh) takes this one, and scu17-serial, the CAT port's USB serial number,
    without which `gale_rx.py run` stops. Every other line is kept."""
    drop = {"radio", "scu17-serial"} if serial else {"radio"}
    lines = [ln for ln in old.splitlines() if ln.split("#", 1)[0].partition("=")[0].strip().lower() not in drop]
    if serial:
        lines.append(f"scu17-serial = {serial}")
    return "".join(f"{ln}\n" for ln in lines).encode()


def render_rx_unit(a, card_wait=True):
    """card_wait=False: the unit as this file wrote it before the wait for the sound card (rx_unit_update)."""
    lib = f"{a['home']}/{RX_LIB}"
    env = [("GALE_RX_AUDIO_CARD", a["card"]), ("GALE_RX_TERMINAL", a["terminal"]),
           ("GALE_RX_CONTROL_SOCKET", "/run/gale-rx/control.sock"), ("XDG_RUNTIME_DIR", f"/run/user/{a['uid']}"),
           ("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{a['uid']}/bus"),
           ("GALE_M110A_TX_FILE", f"{lib}/bin/m110a_tx_file"), ("GALE_APPC_TX", f"{lib}/bin/appc_tx"),
           ("GALE_M110D_TX", f"{lib}/bin/m110d_tx")]
    if a["core_port"]:
        env.append(("GALE_RX_CORE_PORT", a["core_port"]))
    wait = f"""# At boot the radio's USB sound card can appear late, and gale-rx refuses to start without it (exit 2, never
# restarted). Wait for it, at most 60 s. gale-key (After=this unit) then starts after this unit's program.
ExecStartPre=-/bin/sh -c 'n=0; while [ ! -e /proc/asound/{a["card"]}/id ] && [ $$n -lt 60 ]; do n=$$((n+1)); sleep 1; done'
""" if card_wait else ""
    envs = "".join(f"Environment={k}={v}\n" for k, v in env)
    return f"""[Unit]
Description=gale-rx: the station controller (tools/radio_install.py; it keys through gale-key alone)
After=sound.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
User={a['user']}
Group={a['group']}
SupplementaryGroups={a['audio_group']}
RuntimeDirectory=gale-rx
RuntimeDirectoryMode=0700
{envs}{wait}ExecStart=/usr/bin/python3 -I {lib}/gale_rx.py run
Restart=on-failure
RestartSec=30
RestartPreventExitStatus=2
Nice=0
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
""".encode()


def rx_unit_update(installed):
    """The text an installed gale-rx.service gets: itself when it is the present unit, the present unit when it is,
    byte for byte, what this file wrote before the wait for the sound card, with the values it has. None for any
    other text (a person changed it): the caller keeps it."""
    def one(key):
        found = re.findall(rf"(?m)^{key}=(.*)$", installed)
        return found[0] if len(found) == 1 else None
    env = dict(re.findall(r"(?m)^Environment=([A-Z0-9_]+)=(.*)$", installed))
    try:
        tx, lib = env["GALE_M110A_TX_FILE"], f"/{RX_LIB}/bin/m110a_tx_file"
        if not tx.endswith(lib):
            return None
        a = {"home": tx[:-len(lib)], "card": env["GALE_RX_AUDIO_CARD"], "terminal": env["GALE_RX_TERMINAL"],
             "uid": env["XDG_RUNTIME_DIR"].rsplit("/", 1)[1], "core_port": env.get("GALE_RX_CORE_PORT"),
             "user": one("User"), "group": one("Group"), "audio_group": one("SupplementaryGroups")}
    except (KeyError, IndexError):
        return None
    new = render_rx_unit(a).decode()
    return new if installed in (new, render_rx_unit(a, card_wait=False).decode()) else None


def default_runner(argv):
    r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600)
    return r.returncode, r.stdout, r.stderr


def default_owner_of(path):
    st = os.stat(path)
    return pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name


class Plan:
    """The changes, in order. describe() reads and changes nothing; apply() makes them. A file is one change: its
    state is create, replace (the old copy is backed up first) or unchanged. root is a test root (direct writes,
    no sudo); rp is the prefix reads go through; runner runs every command, sudo -n in front for a root step."""

    def __init__(self, root, user, home, rp=None, runner=None, owner_of=None):
        self.root, self.user, self.home = root, user, home
        self.rp = root if rp is None else rp
        self.runner = runner or default_runner
        self.owner_of = owner_of or default_owner_of
        self.ops = []
        self.stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}"

    def file(self, dest, content, mode, root_owned=True):
        self.ops.append({"kind": "file", "dest": dest, "content": content, "mode": mode, "owned": root_owned,
                         "sudo": root_owned and not self.root})

    def dir(self, dest, mode, owner=None, group=None, root_owned=True):
        self.ops.append({"kind": "dir", "dest": dest, "mode": mode, "owner": owner, "group": group,
                         "sudo": root_owned and not self.root})

    def link(self, dest, target):
        self.ops.append({"kind": "link", "dest": dest, "target": target, "sudo": not self.root})

    def cmd(self, argv, unless=None):
        self.ops.append({"kind": "cmd", "argv": argv, "unless": unless, "sudo": not self.root})

    def state(self, op):
        if op["kind"] == "cmd":
            if op["unless"] and not self.root and self.runner(op["unless"])[0] == 0:
                return "unchanged"
            return "run"
        path = self.rp + op["dest"]
        if op["kind"] == "file":
            if not os.path.lexists(path):
                return "create"
            with open(path, "rb") as f:
                return "unchanged" if f.read() == op["content"] else "replace"
        if op["kind"] == "dir":
            if not os.path.exists(path):
                return "create"
            if (os.stat(path).st_mode & 0o7777) != op["mode"]:
                return "mismatch"
            if not self.root and (op["owner"] or op["group"]):
                o, g = self.owner_of(path)
                if (op["owner"] and o != op["owner"]) or (op["group"] and g != op["group"]):
                    return "mismatch"
            return "unchanged"
        return "unchanged" if os.path.islink(path) and os.readlink(path) == op["target"] else "create"

    def check(self):
        """Refuse what it would not silently change: a directory that exists with another mode or owner, and a
        /usr/local/bin entry that is not a link."""
        for op in self.ops:
            if op["kind"] == "dir" and self.state(op) == "mismatch":
                raise Refused(f"{op['dest']} exists with another mode or owner than {op['mode']:04o} "
                              f"{op['owner'] or ''}:{op['group'] or ''}: fix it by hand, nothing was changed")
            if op["kind"] == "link":
                path = self.rp + op["dest"]
                if os.path.lexists(path) and not os.path.islink(path):
                    raise Refused(f"{op['dest']} is not a link: refused to replace it")

    def describe(self):
        out = []
        for op in self.ops:
            e = {"action": self.state(op), "kind": op["kind"], "sudo": op["sudo"]}
            e["path"] = op["dest"] if op["kind"] != "cmd" else " ".join(op["argv"])
            if op["kind"] in ("file", "dir"):
                e["mode"] = f"{op['mode']:04o}"
            out.append(e)
        return out

    def _sudo(self, op, argv):
        full = (["sudo", "-n"] if op["sudo"] else []) + argv
        rc, _out, err = self.runner(full)
        if rc != 0:
            raise Failed(f"{' '.join(full)}: exit {rc}: {err.strip()[:300]}")

    def backup_dir(self, op):
        if op.get("owned", True):
            return f"{BACKUPS}/{self.stamp}"
        return f"{self.home}/.local/share/greybeard-ale/radio-install-backups/{self.stamp}"

    def apply(self, work):
        done = []
        for op in self.ops:
            st = self.state(op)
            dest = self.root + op.get("dest", "")
            if st == "unchanged":
                done.append({"action": st, "path": op["dest"] if op["kind"] != "cmd" else " ".join(op["argv"])})
                continue
            if op["kind"] == "file":
                stage = os.path.join(work, hashlib.sha1(op["dest"].encode()).hexdigest())
                with open(stage, "wb") as f:
                    f.write(op["content"])
                if st == "replace":
                    bdir = self.root + self.backup_dir(op)
                    self._sudo(op, ["mkdir", "-p", bdir])
                    self._sudo(op, ["cp", "-p", dest, f"{bdir}/{os.path.basename(dest)}"])
                self._sudo(op, ["install", "-D", "-m", f"{op['mode']:o}", stage, dest])
            elif op["kind"] == "dir":
                argv = ["install", "-d", "-m", f"{op['mode']:o}"]
                if op["owner"] and not self.root:
                    argv += ["-o", op["owner"]]
                if op["group"] and not self.root:
                    argv += ["-g", op["group"]]
                self._sudo(op, argv + [dest])
                if self.root:
                    os.chmod(dest, op["mode"])
            elif op["kind"] == "link":
                self._sudo(op, ["mkdir", "-p", os.path.dirname(dest)])
                self._sudo(op, ["ln", "-sfn", op["target"], dest])
            elif not self.root:
                self._sudo(op, op["argv"])
            done.append({"action": st, "path": op["dest"] if op["kind"] != "cmd" else " ".join(op["argv"])})
        return done


def getpw(user):
    pw = pwd.getpwnam(user)
    return pw.pw_dir, pw.pw_uid, grp.getgrgid(pw.pw_gid).gr_name


def missing_packages():
    return [m for m in ("serial", "numpy", "scipy") if importlib.util.find_spec(m) is None]


# ---- the run ---------------------------------------------------------------------------------------------------

def parser():
    p = argparse.ArgumentParser(prog="radio_install.py", description="Radio-side install of a member's station.")
    p.add_argument("--radio")
    p.add_argument("--list", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--cat-port")
    p.add_argument("--ptt-port")
    p.add_argument("--ptt-line", choices=("rts", "dtr"))
    p.add_argument("--audio-card")
    p.add_argument("--audio-group", default="audio")
    p.add_argument("--user")
    p.add_argument("--terminal")
    p.add_argument("--sdr-input", choices=("A", "B", "C", "H"))
    p.add_argument("--no-radio-check", action="store_true")
    p.add_argument("--build", action="store_true")
    p.add_argument("--core-port")
    p.add_argument("--table")
    p.add_argument("--outbox")
    p.add_argument("--no-keying-start", action="store_true")
    p.add_argument("--root", default="")
    p.add_argument("--home")
    return p


def run(args, hooks, work):
    """The result dict; raises Refused, NotFound or Failed."""
    models = load_models()
    if args.list:
        return {"ok": True, "exit": 0, "radios": [{k: m[k] for k in ("radio", "model", "family", "tested", "transmit")}
                                                  for m in models]}
    if not args.radio:
        raise Refused("--radio MODEL is required (--list shows the models): none of the radio families can report "
                      "its own model through the drivers' allow-list, so the model comes from this argument")
    model = pick_model(models, args.radio)
    name = model["radio"]
    if not RADIO_NAME_RE.match(name):
        raise Refused(f"{name} cannot be a radio name in the table")
    root = args.root
    if root and (not os.path.isdir(root) or os.path.realpath(root) == "/"):
        raise Refused("--root is a test directory, never /")
    if args.home and not root:
        raise Refused("--home is a test option and needs --root")
    user = args.user or os.environ.get("SUDO_USER") or getpass.getuser()
    if not USER_RE.match(user) or user == "root":
        raise Refused("the station user is a plain user name, never root: give --user")
    if args.terminal and not TERMINAL_RE.match(args.terminal):
        raise Refused("--terminal is a plain folder name")
    if args.core_port and not (args.core_port.isdigit() and 0 < int(args.core_port) < 65536):
        raise Refused("--core-port is a TCP port number")
    if not USER_RE.match(args.audio_group) or args.audio_group in ("gale-ptt", "dialout"):
        raise Refused("--audio-group is the sound card's group, never gale-ptt or dialout")
    transmit = model["transmit"]
    if transmit and not args.ptt_line:
        raise Refused("--ptt-line rts or dtr is required for a transmitting radio (there is no default)")
    if args.no_radio_check and not args.cat_port:
        raise Refused("--no-radio-check needs --cat-port: with no check there is nothing to find the port by")
    if not root and hooks.get("geteuid", os.geteuid)() == 0:
        raise Refused("run as the station user, not as root: sudo -n is used for the root steps")
    missing = hooks.get("missing_packages", missing_packages)()
    if missing:
        raise Refused("python3 packages not installed: " + ", ".join(missing) + ". A root step, for whoever routes it: "
                      "sudo apt-get install --no-upgrade python3-serial python3-numpy python3-scipy")
    rp = root or hooks.get("fs_root", "")  # reads go here; writes go to root (a test root) or the real path
    runner = hooks.get("runner") or default_runner
    system = System(rp, hooks.get("udev_props"), hooks.get("run"))
    if root:
        home = args.home or f"/home/{user}"
        uid, group = 1000, user
    else:
        try:
            home, uid, group = (hooks.get("getpw") or getpw)(user)
        except KeyError:
            raise Refused(f"no user {user}")
        if not args.dry_run and runner(["sudo", "-n", "true"])[0] != 0:
            raise Refused("sudo -n does not work for this user: the root steps need it")
        if transmit:
            rc, out, _ = runner(["getent", "group", "gale-ptt"])
            if rc == 0 and out.strip():
                f = out.strip().split(":")
                if len(f) > 3 and f[3].strip():
                    raise Refused(f"the group gale-ptt has members ({f[3].strip()}): no user may be in it; only the "
                                  "service opens the PTT port")
                prim = [ln.split(":")[0] for ln in runner(["getent", "passwd"])[1].splitlines()
                        if len(ln.split(":")) > 3 and ln.split(":")[3] == f[2]]
                if prim:
                    raise Refused(f"gale-ptt is the primary group of: {' '.join(prim)} (no user may be in it)")
        if runner(["getent", "group", args.audio_group])[0] != 0:
            raise Refused(f"no group {args.audio_group} (--audio-group)")
    if not HOME_RE.match(home):
        raise Refused("the station user's home has characters that break a unit file: use a plain path")

    result = {"ok": False, "exit": 0, "dry_run": bool(args.dry_run), "warnings": []}
    cat, ptt = choose_ports(system, args.cat_port, args.ptt_port, transmit)
    cat_props = system.udev_props(cat)
    ptt_props = system.udev_props(ptt) if ptt else None
    ifn = cat_props.get("ID_USB_INTERFACE_NUM")
    if ifn is not None and ifn not in ("", "00"):
        raise Refused(f"the CAT port {cat} is USB interface {ifn}, not 00: only the CAT interface is opened")
    unread = args.no_radio_check and transmit and not same_device(system, cat, ptt)
    if unread and not args.dry_run:
        raise Refused(READ_FIRST)
    card = choose_card(system, args.audio_card)
    gk_there = [d for d in (f"{UNITS}/gale-key.service", f"{ETC}/gale-key.conf") if os.path.lexists(rp + d)]
    if not transmit and gk_there:
        raise Refused("gale-key is installed here and this radio is receive-only: it would leave the keying service "
                      f"enabled ({gk_there[0]}). Nothing was changed; remove it first by hand")
    if args.no_radio_check:
        radio = {"checked": False, "why": "--no-radio-check"}
    else:
        radio = check_radio(model, cat, hooks.get("opener") or (lambda spec, p: radio_drivers.open_driver(spec, system.p(p))),
                            hooks.get("identity"))
    result["radio"] = {"radio": name, "model": model["model"], "family": model["family"], "transmit": transmit,
                       "file": model["file"], **radio}
    if unread:
        result["warnings"].append("an install with these values is refused: " + READ_FIRST)
    if not transmit:
        result["warnings"].append("receive-only row: " + (
            "the family is set-only" if radio_drivers.FAMILIES[model["family"]].set_only else
            f"no file of the {model['family']} family has been walked for transmit") + "; gale-key is not installed")
    sdr_dev, sdr_api = system.sdrplay_device(), system.sdrplay_api()
    sdr = sdr_dev and sdr_api
    if not sdr_dev:
        result["warnings"].append("no SDRplay receiver found: the table has no receiver row (add it by rerunning with the "
                                  "SDR plugged in)")
    elif not sdr_api:
        result["warnings"].append("an SDRplay is plugged in but its API is not installed: a hand install from SDRplay "
                                  "(this installer downloads nothing); the table has no receiver row until it is there")
    result["ports"] = {"cat": cat, "ptt": ptt}
    result["audio"] = {"card": card, "group": args.audio_group}
    result["sdr"] = {"device": sdr_dev, "api": sdr_api, "row": bool(sdr)}

    if args.table:
        if not transmit:
            raise Refused("--table is for a transmitting radio")
        table, table_bytes, data_files = load_table(args.table, model)
        key_port = None if any("ptt_port" in r for r in table["radios"] if r.get("transmit")) else ptt
    else:
        table = build_table(model, name, cat, ptt, transmit, bool(sdr), args.sdr_input, card)
        table_bytes, key_port = jdump(table), None
        with open(os.path.join(radios_dir(), model["file"]), "rb") as f:
            data_files = {model["file"]: f.read()}
    validate_table(table, model, work, data_files)
    a = {"user": user, "group": group, "uid": uid, "home": home, "card": card, "audio_group": args.audio_group,
         "ptt_line": args.ptt_line, "terminal": args.terminal or socket.gethostname().split(".")[0].lower(),
         "core_port": args.core_port, "outbox": args.outbox,
         "ptt_port": key_port}
    if not TERMINAL_RE.match(a["terminal"]):
        raise Refused("this host's name is not a store folder name: give --terminal")
    rules = render_rules(cat_props, ptt_props, user, not args.no_keying_start)

    plan = Plan(root, user, home, rp, runner, hooks.get("owner_of"))
    if transmit:
        plan.cmd(["groupadd", "--system", "gale-ptt"], unless=["getent", "group", "gale-ptt"])
        for m in KEY_MODULES:
            with open(os.path.join(HERE, m), "rb") as f:
                plan.file(f"{KEY_LIB}/{m}", f.read(), 0o755 if m == "gale_key.py" else 0o644)
        plan.link("/usr/local/bin/gale-key", f"{KEY_LIB}/gale_key.py")
        plan.dir(STATE, 0o3770, "root", "gale-ptt")
        plan.dir("/var/lib/gale-rx", 0o755, "root", "root")
        plan.dir(SPOOL, 0o700, user, group)
    plan.file(RULES, rules, 0o644)
    plan.file(f"{ETC}/radios.json", table_bytes, 0o644)
    for n, data in data_files.items():
        plan.file(f"{ETC}/radios/{n}", data, 0o644)
    for m in RX_MODULES + tuple(x for x in RX_OPTIONAL if os.path.exists(os.path.join(HERE, x))):
        with open(os.path.join(HERE, m), "rb") as f:
            plan.file(f"{home}/{RX_LIB}/{m}", f.read(), 0o644 if m.endswith(".py") else 0o755, root_owned=False)
    if transmit:
        key_unit, approver = render_key_units(a)
        plan.file(f"{ETC}/gale-key.conf", render_key_conf(a), 0o644)
        plan.file(f"{UNITS}/gale-key.service", key_unit, 0o644)
        plan.file(f"{UNITS}/gale-key-approver.service", approver, 0o644)
    plan.file(f"{UNITS}/gale-rx.service", render_rx_unit(a), 0o644)
    serial = cat_props.get("ID_SERIAL_SHORT", "")
    if not re.fullmatch(r"[A-Za-z0-9]{4,32}", serial):  # gale_rx.py check_serial's own form
        serial = ""
        # gale-rx opens a row's cat_port with no serial number (gale_rx.py cat_port_row).
        if not any(r.get("cat_port") for r in table["radios"] if r.get("transmit") or not transmit):
            result["warnings"].append("the CAT port's USB serial number cannot be read: set scu17-serial in "
                                      f"~/{RX_CONF} by hand, or the controller does not start")
    try:
        with open(f"{rp}{home}/{RX_CONF}", encoding="utf-8") as f:
            old = f.read()
    except FileNotFoundError:
        old = None
    if serial or old is not None:
        conf = render_rx_conf(old or "", serial)
        plan.file(f"{home}/{RX_CONF}", conf, 0o600, root_owned=False)
        if old is not None and re.search(r"(?m)^\s*radio\s*=\s*none\b", old):
            result["warnings"].append("the running controller has no radio until it is restarted: restart the "
                                      "computer, with the radio on a dummy load")
    plan.cmd(["udevadm", "control", "--reload"])
    plan.cmd(["systemctl", "daemon-reload"])
    keying = ["gale-key.service", "gale-key-approver.service"] if transmit and not args.no_keying_start else []
    for unit in keying + ["gale-rx.service"]:
        plan.cmd(["systemctl", "enable", unit])

    plan.check()
    result["changes"] = plan.describe()
    if args.build:
        script = hooks.get("rx_sched") or os.path.join(REPO, "scripts", "install_rx_sched.sh")
        result["build"] = {"command": [script, "--system-unit", args.audio_group]}
    if not args.dry_run:
        try:
            result["changes"] = plan.apply(work)
            if args.build:
                rc, _o, err = runner(result["build"]["command"])
                result["build"]["exit"] = rc
                if rc != 0:
                    raise Failed(f"--build: {script} exit {rc}: {err.strip()[-300:]}")
        except (OSError, subprocess.SubprocessError) as e:
            raise Failed(str(e))
        have = os.path.exists(f"{rp}{home}/{RX_LIB}/bin/m110a_rx")
        if not have:
            result["warnings"].append("the decoders are not built (no bin/ in the rx-sched lib): rerun with --build, or "
                                      "run scripts/install_rx_sched.sh --system-unit " + args.audio_group)
    result["ok"] = True
    result["next"] = ("ready for the steps (docs/gale-tx.md): services enabled, none started; they start at the next "
                      "plug-in of the radio's USB cable or the next boot, with the radio on a dummy load. Nothing was "
                      "keyed and no marker was written.") if transmit else \
        "ready: receive only; services enabled, none started."
    if transmit and args.no_keying_start:
        result["next"] = ("gale-rx enabled; gale-key and its approver installed, not enabled and not started. Nothing "
                          "was keyed and no marker was written.")
    return result


def render_human(res):
    if "radios" in res:
        return "\n".join(f"{m['radio']:12} {m['model']:24} {m['family']:14} " + ("transmit" if m["transmit"] else "receive only")
                         for m in res["radios"])
    lines = [f"{'dry run: would change' if res['dry_run'] else 'changed'}:"]
    lines += [f"  {c['action']:9} {c['path']}" + (" (sudo)" if c.get("sudo") else "") for c in res["changes"]]
    lines += [f"warning: {w}" for w in res["warnings"]]
    lines.append(res["next"] if not res["dry_run"] else "dry run: nothing changed")
    return "\n".join(lines)


def main(argv=None, hooks=None):
    args = parser().parse_args(argv)
    hooks = hooks or {}
    base = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
    os.makedirs(base, exist_ok=True)
    work = tempfile.mkdtemp(prefix="radio-install.", dir=base)
    try:
        try:
            res = run(args, hooks, work)
        except (OSError, ImportError) as e:
            code = EXIT_FAILED
            res = {"ok": False, "exit": code, "error": f"{type(e).__name__}: {e}"}
            print(json.dumps(res) if args.json else f"radio_install: {res['error']}", file=sys.stdout if args.json else sys.stderr)
            return code
        except (Refused, NotFound, Failed) as e:
            code = {Refused: EXIT_REFUSED, NotFound: EXIT_NOTFOUND, Failed: EXIT_FAILED}[type(e)]
            res = {"ok": False, "exit": code, "error": str(e)}
            print(json.dumps(res) if args.json else f"radio_install: {e}", file=sys.stdout if args.json else sys.stderr)
            return code
        print(json.dumps(res, indent=2) if args.json else render_human(res))
        return EXIT_OK
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
