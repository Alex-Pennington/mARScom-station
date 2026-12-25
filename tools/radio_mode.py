# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_mode: the FT-897D's operating mode on this station, shared by gale-key (keying) and gale-rx
(receive), so both set the radio the same way (design v1.9; docs/gale-tx.md, docs/rx-scheduler.md).

  from radio_mode import MODES, DIG, read_core_plan, host_dig_sideband, channel_mode

- MODES: the Set Operating Mode P1 bytes (FT-897D Operating Manual EH012M105, printed p.65). The
  station works in DIG only, which takes the DATA jack (p.38), where the SCU-17's audio is.
- A channel declares its sideband: in the core's channel plan, mode USB or LSB. It is worked in DIG
  with that sideband, never in SSB. Any other mode declares none, and such a channel is refused.
- DIG's sideband is the radio's DIG MODE menu (USER-U or USER-L). CAT can neither set nor read it,
  so the host file (gale-key's, HOST_CONF) records it as dig-sideband: usb (the default) or lsb.
  A channel declaring the other sideband is refused.

- The antenna setup the dummy-load confirmation is bound to (docs/gale-tx.md, "The dummy-load
  interlock"): antenna_setup, antenna_hash and current_antenna_hash, read the same way by gale-key
  (Gangleri's interlock) and gale-rx (a radio head's, the Pi's tx-enabled file).

Pure: importing it changes no environment, starts no thread, and opens no file.
"""
import hashlib
import json
import os
import re
import stat

MODES = {"LSB": 0x00, "USB": 0x01, "DIG": 0x0A}  # p.65 Operating Mode P1; DIG takes the DATA jack (p.38)
DIG = "DIG"
SIDEBANDS = ("usb", "lsb")
DEFAULT_DIG_SIDEBAND = "usb"  # the station's documented USER-U
HOST_CONF = "/etc/greybeard-ale/gale-key.conf"
CORE_PLAN_HEAD = "PNA CHANNEL PLAN 1"
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.+-]{0,31}$")
SETTINGS_MAX_BYTES = 1 << 20


def read_kv(path):
    """'key = value' lines; '#' starts a comment. Returns a dict, or raises OSError."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.split("#", 1)[0].strip()
            if not ln:
                continue
            k, sep, v = ln.partition("=")
            if not sep:
                raise ValueError(f"not 'key = value': {ln[:40]}")
            out[k.strip().lower()] = v.strip()
    return out


def parse_dig_sideband(value):
    """The host file's dig-sideband, lower case: usb (when absent) or lsb. Raises ValueError otherwise."""
    side = (value if value is not None else DEFAULT_DIG_SIDEBAND).lower()
    if side not in SIDEBANDS:
        raise ValueError("dig-sideband is usb or lsb (the radio's DIG MODE, USER-U or USER-L)")
    return side


def host_dig_sideband(path=HOST_CONF):
    """(sideband, None) from the host file's dig-sideband, or (None, why) when the file cannot be read
    or the value is not usb or lsb. Never raises."""
    try:
        kv = read_kv(path)
    except FileNotFoundError:
        return None, f"no host file {path} (scripts/install_gale_key.sh writes it)"
    except (OSError, ValueError, UnicodeDecodeError) as e:
        return None, f"host file {path}: {type(e).__name__}"
    try:
        return parse_dig_sideband(kv.get("dig-sideband")), None
    except ValueError as e:
        return None, f"host file {path}: {e}"


def host_channel_plan(path=HOST_CONF):
    """The host file's channel-plan (the core's plan file), or None."""
    try:
        return read_kv(path).get("channel-plan") or None
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def channel_mode(declared):
    """(mode, sideband) for a channel declaring mode `declared`: USB or LSB is worked in DIG with that
    sideband; anything else is (DIG, None), which no caller sets or keys."""
    m = (declared or "").strip().upper()
    return (DIG, m.lower()) if m in ("USB", "LSB") else (DIG, None)


def read_channel_table(path, refused=None):
    """The station controller's channel table (gale-rx), read from the core's channel plan, where
    stage 1 leaves it (docs/station-controller.md, "The channel table"). {label: [row, ...]}; a row
    is {"label", "dial_hz", "mode", "service"}, with "ant_rx" and "ant_tx" (the tuner ports, 1 or
    2) from the 6th and 7th fields when the line names them: a port left out is 1, as in the table
    of record. As there, a port that is neither refuses its whole service: none of that service's
    rows is returned, and (service, why) is appended to refused.

    All digital traffic is upper sideband (Alex, 2026-11-26, #18): a channel whose plan mode is USB
    has a USB dial and is worked in DIG; any other plan mode gives mode None, and the controller
    never tunes it. service is the 8th field exactly as written, "" when the row has none: the
    controller treats a channel as a service's only when tools/services.py has a table by that
    name, so a row with no service, or one no table defines, belongs to none. This reads no
    sideband: the radio's DIG/U menu is the operator's panel setting, and no program writes it.

    The one-release fallback when there is no channel table of record (docs/station-controller.md,
    "Stage 1 compatibility"). The core keeps labels only: a row it wrote before keeps its frequency,
    and a row it added since has 0 there. A row with no dial is not a channel here and is left out:
    only the table of record gives it one."""
    out, bad = {}, {}
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read(SETTINGS_MAX_BYTES).splitlines()
    except OSError:
        return out
    if not lines or lines[0] != CORE_PLAN_HEAD:
        return out
    for n, ln in enumerate(lines[1:], 2):
        p = ln.split("|")
        if len(p) < 5 or not LABEL_RE.fullmatch(p[0]):
            continue
        try:
            hz = int(p[1])
        except ValueError:
            continue
        if hz <= 0:  # a label-only row (the core's, since it keeps labels only): no dial here
            continue
        mode = DIG if p[2].strip().upper() == "USB" else None
        row = {"label": p[0], "dial_hz": hz, "mode": mode, "service": p[7] if len(p) > 7 else ""}
        for key, port in zip(("ant_rx", "ant_tx"), p[5:7]):
            if port in ("1", "2"):
                row[key] = int(port)
            elif port:
                bad.setdefault(row["service"], f"line {n} ({p[0]}): {key} must be 1 or 2")
        out.setdefault(p[0], []).append(row)
    if refused is not None:
        refused.extend(sorted(bad.items()))
    kept = {label: [r for r in rows if r["service"] not in bad] for label, rows in out.items()}
    return {label: rows for label, rows in kept.items() if rows}


# ---- the antenna setup the dummy-load confirmation is bound to -----------------------------------
# Alex, 2026-11-30: the dummy-load confirmation "stays in force until the operator clears it or the
# antenna setup changes". The antenna setup is what the station's own tables say about where the
# keyed radio's output goes, and nothing else (docs/gale-tx.md, "The dummy-load interlock"):
#   - the keyed radio's row of the radio table, its columns that name the radio and its RF path
#     (ANTENNA_ROW_FIELDS). Left out: modes, freq_range_hz, receive, radioScanSet and recordings_dir,
#     which say what it is tuned to, how it is scanned and where its recordings land, not where its
#     power goes;
#   - the antennaTable row its radioActiveAntenna names (the antenna, and the tuner in its model);
#   - the patchConnectionsTable rows naming one of its ports;
#   - the tuner ports channels transmit on: the channel table of record's ant_tx, as the set of
#     ports in use (1 where a row leaves it out). Adding a channel on a port already in use changes
#     nothing; the first channel on another port does. With no table of record, the same from the
#     fallback table (read_channel_table of the host file's channel-plan); None with neither.
# Any change to these voids the confirmation, until the dummy load is confirmed again.

RADIO_TABLE = "/etc/greybeard-ale/radios.json"
CHANNELS_DIR = "/etc/greybeard-ale/channels"
ANTENNA_ROW_FIELDS = ("radio", "hfPortDescr", "hfChannelType", "transmit", "driver", "ptt", "driver_file",
                      "radioActiveAntenna")
ANTENNA_CHANGED = "the antenna setup changed since the dummy load was confirmed: confirm it again"
ANTENNA_NONE = ("the dummy-load confirmation records no antenna setup (written before the setup was recorded): "
                "confirm it again")
TUNER_PORTS = (1, 2)
HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def owned_json(path, owner_uid):
    """A JSON value from a regular file owned by owner_uid (root on a station) that no one else can
    write. Raises ValueError with the reason, never with what the file holds."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ValueError("there is no such file")
    except OSError as e:
        raise ValueError(f"cannot be opened: {e.strerror}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        if st.st_uid != owner_uid:
            raise ValueError("not owned by root" if owner_uid == 0 else f"not owned by uid {owner_uid}")
        if st.st_mode & 0o022:
            raise ValueError("writable by group or others")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(SETTINGS_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > SETTINGS_MAX_BYTES:
        raise ValueError("too large")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("not JSON")


def tx_ports(channels_dir, owner_uid, plan=None):
    """{"ports": the tuner ports the channel table of record's rows transmit on, sorted, "unread":
    the files that could not be read}. With no table of record's directory: the same from the
    fallback table of the core's plan file (plan), "unread" the services it refuses, or None when
    there is no plan file either."""
    if not os.path.isdir(channels_dir):
        if not plan or not os.path.isfile(plan):
            return None
        refused = []
        table = read_channel_table(plan, refused)
        return {"ports": sorted({r.get("ant_tx", 1) for rows in table.values() for r in rows}),
                "unread": [service for service, _ in refused]}
    ports, unread = set(), []
    for name in sorted(os.listdir(channels_dir)):
        if not name.endswith(".json") or name.startswith("."):
            continue
        try:
            obj = owned_json(os.path.join(channels_dir, name), owner_uid)
            rows = obj.get("channels") if isinstance(obj, dict) else None
            if not isinstance(rows, list):
                raise ValueError("no channels list")
            found = set()
            for r in rows:
                p = r.get("ant_tx", 1) if isinstance(r, dict) else None
                if p not in TUNER_PORTS or isinstance(p, bool):
                    raise ValueError("a row's ant_tx is not 1 or 2")
                found.add(p)
        except ValueError:
            unread.append(name)
            continue
        ports |= found
    return {"ports": sorted(ports), "unread": unread}


def antenna_setup(table, radio=None, ptt=None, ports=None):
    """The antenna setup of one radio (above) from a radio table, as a plain value: the radio named,
    or the one radio that transmits keyed by ptt. Raises ValueError with why it cannot be made."""
    if not isinstance(table, dict) or not isinstance(table.get("radios"), list):
        raise ValueError("it has no radios list")
    rows = [r for r in table["radios"] if isinstance(r, dict) and (
        r.get("radio") == radio if radio is not None else (r.get("ptt") == ptt and r.get("transmit") is True))]
    if len(rows) != 1:
        who = f"radio {radio}" if radio is not None else f"a radio that transmits keyed by {ptt}"
        raise ValueError(f"it names {'no' if not rows else 'more than one'} {who}")
    r = rows[0]
    antennas = [a for a in table.get("antennaTable") or [] if isinstance(a, dict)
                and a.get("antennaIndex") == r.get("radioActiveAntenna")]
    mine = str(r.get("radio")) + ":"
    patches = sorted((p for p in table.get("patchConnectionsTable") or [] if isinstance(p, dict) and (
        str(p.get("patchPortA", "")).startswith(mine) or str(p.get("patchPortB", "")).startswith(mine))),
        key=lambda p: json.dumps(p, sort_keys=True))
    return {"radio": {k: r.get(k) for k in ANTENNA_ROW_FIELDS}, "antenna": antennas, "patches": patches,
            "tx_ports": ports}


def antenna_hash(setup):
    """The SHA-256, in hex, of an antenna setup as canonical JSON."""
    return hashlib.sha256(json.dumps(setup, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def current_antenna_hash(radio_table, channels_dir, owner_uid, radio=None, ptt=None, plan=None):
    """(hash, None) for the antenna setup the station's tables give now, or (None, why) when it is
    not known: the dummy load cannot be confirmed, and a confirmation does not hold."""
    try:
        table = owned_json(radio_table, owner_uid)
        setup = antenna_setup(table, radio=radio, ptt=ptt, ports=tx_ports(channels_dir, owner_uid, plan))
    except (ValueError, OSError) as e:
        return None, f"the radio table {radio_table}: {e}: the antenna setup is not known"
    return antenna_hash(setup), None
