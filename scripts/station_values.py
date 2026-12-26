#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The operator's station values for scripts/install.sh (--station-files DIR; docs/install-from-scratch.md).

  station_values.py check  DIR          validate every file; change nothing
  station_values.py tables DIR STATE    install the service and channel tables, the 5066 files and gale-dir
  station_values.py core   DIR STATE    call, identity, book, channel plan and settings, through the core's calls
  station_values.py locked              read only: is a station with a radio still locked
  station_values.py head-table          exit 0 when the installed radio table's transmitter is on a Pi, else 3

A setup tool calls read_values(DIR), then check(files): check returns the notes to show and raises Refused.
A folder that passes is taken by the later steps; the loaders that read it at run time do the checking.

It prints kinds and counts only, never a value, a call or a file's content. Exit 2: refused, nothing changed.
tables exits 10 when the core and the controller must restart."""
import csv
import hashlib
import io
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
HOME = os.path.expanduser("~")
ETC = "/etc/greybeard-ale"
CONF = os.path.join(HOME, ".config/phoenix-nest-mars/appliance.conf")
GALE_DIR = os.path.join(HOME, "greybeard-ale/local")  # where gale-rx and gale-key read identity files
API_PORT = 4100
KEY_SOCKET = "/run/gale-key/key.sock"
CONTROL_SOCKET = "/run/gale-rx/control.sock"
RX_CONF = os.path.join(HOME, ".local/share/greybeard-ale/private/rx-sched/gale-rx.conf")
UPSTREAM_ENV = os.path.join(HOME, ".config/draws-station/upstream.env")
UPSTREAM_NAMES = ("DRAWS_PI_HOST", "PI_TX_SPOOL", "PI_TXWAV")  # draws-send stops without one of these
MAX_BYTES, MAX_FILES = 256 * 1024, 200
SVC = r"[a-z][a-z0-9-]{0,15}"  # tools/services.py NAME_RE, for appliance.conf's SERVICE-words
DIR = r"[^/]{1,64}"  # a service's file or folder name in the values: check() holds it to tools/services.py
TX_MOUNT = "ram/run-greybeard-tx.mount"
CALL = re.compile(r"[A-Z0-9-]{1,16}")
ADDRESS = re.compile(r"[A-Z0-9@]{1,15}")
ADDR_5066 = re.compile(r"0x[0-9A-Fa-f]{1,7}")
LABEL = re.compile(r"[A-Za-z0-9./_-]{1,16}")
POLL = r"(-[1-7]|1?[0-9]|2[0-4])"  # chrony.conf(5): minpoll and maxpoll, -7 to 24
TIME_SERVER = re.compile(rf"server [A-Za-z0-9.:-]+( iburst| prefer| (min|max)poll {POLL})*")
BOOK_COLUMNS = ("name", "kind", "call", "ri", "ale", "members", "note", "service")
CHANNEL_COLUMNS = ("name", "label", "service", "ant_rx", "ant_tx")
# appliance.conf: only `station` is used. The rest is the old installation's plumbing: the script sets its own.
# The names are those of the message core (mARScom-apps appliance/src/config.cpp, config_keys).
CONF_KEYS = set("""station tx-mode tx-level-dbfs tx-cmd tx-arg captures captures-fallback outbox db-dir api-port web-port
web-root loopback-pair loopback-bps no-acks max-attempts advisor advisor-arg link-socket link-poll-ms link-gate link
s5066-peers s5066-port s5066-sap s5066-ttl s5066-confirm s5066-broadcast appa-port ack-timeout ack-retries tx-gap
link-wait expire-h handling raw-rx-log parts-hold-h tuner-socket gale-key-socket gale-key-timeout-ms controller-socket
controller-timeout-ms services-dir rx-service gale-dir words scan-log wwv-dir gps-status health-file idle-cpu-file
engine-status lqa-db favourites own-address scan-plan radio-file radio-recordings radio-table store-root terminal-dir
scan-via modem-rx modem-rx-fallback keying-file world tx-world services ptt-line cat-ptt engineering-readouts
screen-profile book-auto-add-heard rx-schedule-dir roundtrip-dir roundtrip-trigger lock help-unit help-runner
help-timeout-s""".split())
# And per service: SERVICE-words and SERVICE-own-address (service_path_key there).
SERVICE_KEY = re.compile(rf"{SVC}-(words|own-address)")
PLACES = {
    "appliance.conf": "conf", "book.csv": "book", "core-channels.csv": "plan", "core-settings.conf": "settings",
    rf"services/{DIR}\.json": "service", rf"channels/{DIR}\.json": "channel",
    rf"identity/{DIR}/own_address\.txt": "identity", rf"identity/{DIR}/own_5066_address\.txt": "address5066",
    rf"peer/{DIR}/peer_5066_addresses\.txt": "peers",
    r"chrony/timesync\.conf": "time",  # stage 9 installs it
    # The radio side and the tuner: installed by station_radio.py. Other chrony files: not installed.
    r"radios\.json": "radio", r"radios/[A-Za-z0-9_.-]{1,64}\.json": "radio", r"gale-key\.conf": "radio",
    r"ram/[A-Za-z0-9_.-]{1,64}\.mount": "radio", r"chrony/[A-Za-z0-9_.-]{1,64}": "radio",
    r"health/[A-Za-z0-9_.-]{1,64}": "radio", r"ldg-tuner\.conf": "tuner",
    # Files of an existing station folder that this script does not install: checked for form, then reported.
    # draws/ is installed by station_radio.py when the radio table's transmitter is on a Pi.
    r"core\.argv": "unused", r"test/[A-Za-z0-9_.-]{1,64}\.env": "unused",
    r"network/lan\.conf": "manual", r"plans/[A-Za-z0-9_.-]{1,64}\.plan": "manual",
    r"draws/upstream\.env": "manual", r"draws/pi_known_hosts": "manual", r"pi/chrony-allow\.conf": "manual",
}


class Refused(Exception):
    pass


def kind_of(rel):
    return next((k for p, k in PLACES.items() if re.fullmatch(p, rel)), None)


def read_values(top):
    if not os.path.isdir(top):
        raise Refused("the station values are not a directory")
    out = {}
    for dp, dns, fns in os.walk(top):
        for n in dns + fns:
            if os.path.islink(os.path.join(dp, n)):
                raise Refused("the values directory holds a symbolic link")
        dns[:] = sorted(d for d in dns if d != ".git")
        for fn in sorted(fns):
            path = os.path.join(dp, fn)
            rel = os.path.relpath(path, top)
            if fn.endswith((".orig", ".MISSING")) or rel == "README.md":
                continue
            if not kind_of(rel):
                where = rel.split("/")[0] if rel.split("/")[0] in ("services", "channels", "identity", "peer") else "the top folder"
                raise Refused(f"a file in {where} has no place: see docs/install-from-scratch.md, section 8")
            if not os.path.isfile(path) or os.path.getsize(path) > MAX_BYTES or len(out) >= MAX_FILES:
                raise Refused("the values directory holds a file that is too large, too many, or not a plain file")
            with open(path, "rb") as f:
                data = f.read()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise Refused("a values file is not UTF-8 text") from None
            if "\0" in text:
                raise Refused("a values file is not text")
            out[rel] = text
    return out


def lines(text):
    return [s for s in (ln.split("#", 1)[0].strip() for ln in text.splitlines()) if s]


def key_values(text, name):
    out = {}
    for ln in lines(text):
        k, sep, v = ln.partition("=")
        if not sep:
            raise Refused(f"{name} has a line that is not key = value")
        v = v.strip()
        if len(v) > 1 and v[0] == v[-1] == '"':
            v = v[1:-1]
        out[k.strip().lower()] = v
    return out


def rows(text, name, columns, need):
    try:
        reader = csv.DictReader(io.StringIO(text), strict=True)
        head, out = reader.fieldnames or [], list(reader)
    except csv.Error:
        raise Refused(f"{name} does not parse") from None
    if not set(need) <= set(head) or not set(head) <= set(columns):
        raise Refused(f"{name} must have the columns {', '.join(need)}, and only {', '.join(columns)}")
    for r in out:
        if None in r or any(v is None for v in r.values()) or any(not r[c].strip() for c in need):
            raise Refused(f"{name} has a row with a missing or an extra field")
        if any(not v.isprintable() for v in r.values()):
            raise Refused(f"{name} has a control character in a field")
    return out


def station_of(files):
    if "appliance.conf" not in files:
        return None
    kv = key_values(files["appliance.conf"], "appliance.conf")
    if any(k not in CONF_KEYS and not SERVICE_KEY.fullmatch(k) for k in kv):
        raise Refused("appliance.conf holds a setting that the message core does not have")
    call = kv.get("station", "")
    if call and (not CALL.fullmatch(call) or call == "ALL"):
        raise Refused("appliance.conf: station is not a call (A-Z, 0-9 and -, at most 16)")
    return call or None


def tools(name):
    """A module of this checkout's tools/: the loader that reads the file at run time."""
    path = os.path.join(REPO, "tools")
    if path not in sys.path:
        sys.path.insert(0, path)
    return __import__(name)


def check_services(files):
    """The service tables, read by the controller's own loader from a private copy. {name: table}: those of the
    values over those shipped in plans/services."""
    out, shipped = {}, os.path.join(REPO, "plans", "services")
    for fn in sorted(os.listdir(shipped)):
        if fn.endswith(".json"):
            with open(os.path.join(shipped, fn), encoding="utf-8") as f:
                out[fn[:-5]] = json.load(f)
    tables = {r: t for r, t in files.items() if kind_of(r) == "service"}
    if not tables:
        return out
    services = tools("services")
    with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
        for rel, text in tables.items():
            with open(os.path.join(d, os.path.basename(rel)), "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(os.path.join(d, os.path.basename(rel)), 0o600)
        loaded = services.load_all(d, owner_uid=os.getuid(), quiet=True)
    for rel in tables:
        name = os.path.basename(rel)[:-5]
        if name not in loaded:
            raise Refused(f"services/{name}.json is not a service table that the controller accepts (docs/services.md)")
        idf = loaded[name]["keying"]["identity_file"]
        if idf is not None and idf != f"{name}/own_address.txt":
            raise Refused(f"services/{name}.json: identity_file must be {name}/own_address.txt or null")
        out[name] = loaded[name]
    return out


def service_name(name, where):
    services = tools("services")
    if not services.NAME_RE.fullmatch(name) or name in services.NOT_NAMES:
        raise Refused(f"{where}: not a service name (a-z, then a-z, 0-9 or -, at most 16; not 'both')")


def need_table(name, tables, where):
    service_name(name, where)
    if name not in tables:
        raise Refused(f"{where}: its service has no table, in services/ here or in plans/services")


def check_channel_table(rel, text):
    channels = tools("channels")
    try:
        channels.check_bytes(text.encode(), os.path.basename(rel)[:-5])
    except channels.Refused as e:
        why = re.sub(r"(channel \d+) \([^)]*\)", r"\1", str(e))  # a label is the operator's
        why = re.sub(r"^label .* is in the file twice$", "a label is in the file twice", why)
        why = re.sub(r"^unknown key .*", "unknown key", why)
        raise Refused(f"{rel}: {why}") from None


def check_form(rel, text):
    """The form of a file that is not installed, where its form is public: a command line, an environment file or a
    known_hosts file. The other files are only read as text."""
    live = [s for s in (ln.strip() for ln in text.splitlines()) if s and not s.startswith("#")]
    if rel == "core.argv":
        try:
            ok = bool(shlex.split(text.replace("\\\n", " "), comments=True))
        except ValueError:
            ok = False
        if not ok:
            raise Refused("core.argv does not parse as a command line")
    elif rel.endswith(".env"):
        if any("=" not in s for s in live):
            raise Refused(f"{rel.split('/')[0]}: an environment file has a line that is not KEY=VALUE")
    elif rel == "draws/pi_known_hosts":
        if any(len(s.split()) < 3 for s in live):
            raise Refused("draws/pi_known_hosts has a line that is not a host, a key type and a key")


TUNER_KEYS = set("""port usb-vendor usb-product usb-serial cat-port rx-argv tx-unlocked socket log memories poll-s
gale-key-socket""".split())


def head_row(table_text):
    """The radio table's one transmitter when it is on a Raspberry Pi (driver draws-unit, ptt draws-send), or
    None."""
    try:
        rows = [r for r in json.loads(table_text)["radios"] if r.get("transmit")]
        if len(rows) == 1 and rows[0]["driver"] == "draws-unit" and rows[0]["ptt"] == "draws-send":
            return rows[0]
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def check_head(files):
    """A transmitter on a Pi needs the login settings and the Pi's host key: never trust on first use."""
    names = {s.split("=", 1)[0].removeprefix("export ").strip() for s in lines(files.get("draws/upstream.env", ""))}
    if not set(UPSTREAM_NAMES) <= names:
        raise Refused(f"a transmitter on a Pi needs draws/upstream.env with {', '.join(UPSTREAM_NAMES)}")
    if not lines(files.get("draws/pi_known_hosts", "")):
        raise Refused("a transmitter on a Pi needs draws/pi_known_hosts with the Pi's host key")


def check_radio(files):
    """What stage 8 reads of the radio side and the tuner, so that a wrong value is refused before any change."""
    key_line = settings_line = ""
    if "gale-key.conf" in files:
        key_line = key_values(files["gale-key.conf"], "gale-key.conf").get("ptt-line", "").lower()
        if key_line not in ("", "rts", "dtr"):
            raise Refused("gale-key.conf: ptt-line is rts or dtr")
    if "core-settings.conf" in files:
        settings_line = key_values(files["core-settings.conf"], "core-settings.conf").get("ptt-line", "").lower()
    if key_line and settings_line and key_line != settings_line:
        raise Refused("ptt-line in gale-key.conf and in core-settings.conf disagree")
    if "health/idle-cpu.json" in files:
        try:
            json.loads(files["health/idle-cpu.json"])
        except ValueError:
            raise Refused("health file is not JSON") from None
    if "ldg-tuner.conf" in files:
        kv = key_values(files["ldg-tuner.conf"], "ldg-tuner.conf")
        forms = (("port", r"/dev/serial/by-(id|path)/[A-Za-z0-9_.:+-]+"), ("usb-vendor", r"[0-9a-f]{4}"),
                 ("usb-product", r"[0-9a-f]{4}"), ("usb-serial", r"([A-Za-z0-9]{4,32})?"), ("poll-s", r"[0-9.]{1,6}"))
        if set(kv) - TUNER_KEYS or kv.get("tx-unlocked", "no") != "no" \
                or any(k in kv and not re.fullmatch(p, kv[k]) for k, p in forms) \
                or not all(kv.get(k) for k in ("port", "usb-vendor", "usb-product")):
            raise Refused("ldg-tuner.conf is not a tuner configuration (docs/ldg-tuner.md section 6)")
        if (kv["usb-vendor"], kv["usb-product"]) == ("10c4", "ea70"):
            raise Refused("ldg-tuner.conf: the tuner's port is the SCU-17, which keys the radio on RTS")
        if "/by-id/" in kv["port"] and not kv.get("usb-serial"):
            # station_radio.tuner_rule matches such a port by its serial number: without one the rule matches nothing.
            raise Refused("ldg-tuner.conf: a /dev/serial/by-id/ port needs usb-serial (or name the by-path port)")
    run_loaders(files)
    if head_row(files.get("radios.json", "{}")):
        check_head(files)
    try:
        rows = json.loads(files.get("radios.json", "{}")).get("radios") or []
        keyed = any(r.get("transmit") and r.get("driver") == "gale-rx" and r.get("ptt") == "gale-key" for r in rows)
    except (ValueError, TypeError, AttributeError):
        return
    if keyed:
        line = key_values(files.get("gale-key.conf", ""), "gale-key.conf").get("ptt-line") or key_values(
            files.get("core-settings.conf", ""), "core-settings.conf").get("ptt-line")
        if str(line).lower() not in ("rts", "dtr"):
            raise Refused("a transmitter needs ptt-line = rts or dtr in gale-key.conf or core-settings.conf")


def data_files(files):
    """{name: text or None} of the radio data files that radios.json names, from radios/ beside it, else
    plans/radios; and the number of the first row that names each."""
    try:
        rows = list(json.loads(files["radios.json"])["radios"])
    except (ValueError, KeyError, TypeError):
        return {}
    out = {}
    for i, r in enumerate(rows, 1):
        n = r.get("driver_file") if isinstance(r, dict) else None
        if isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", n) and n not in (".", ".."):
            text = files.get(f"radios/{n}")
            if text is None:
                text = read_text(os.path.join(REPO, "plans", "radios", n))
            out.setdefault(n, (text, i))
    return out


def no_table(files):
    """Why radios.json is no radio table and nothing installs it as one, or None when it is to be one.
    {}: there is no table. The receiver's row alone, under "radios": stage 9 takes sdrInput from it
    (scripts/install_receiver.sh); its value is checked by that reader, tools/sdr_input.py."""
    try:
        table = json.loads(files.get("radios.json", "null"))
    except ValueError:
        return None
    if table == {}:
        return "radios.json is empty: there is no radio table"
    if not isinstance(table, dict) or set(table) != {"radios"} or not isinstance(table["radios"], list):
        return None
    sdr = tools("sdr_input")
    if len(table["radios"]) != 1 or sdr.sdr_rows(table) != table["radios"]:
        return None
    if table["radios"][0].get(sdr.COLUMN) not in sdr.LETTERS:
        raise Refused(f"radios.json: radio row 1: {sdr.COLUMN} is not one of {', '.join(sdr.LETTERS)}")
    return "radios.json names only the receiver's input: no radio table is installed from it"


def run_loaders(files):
    """radios.json by the controller's and the installer's loaders, and gale-key.conf's setting names by
    gale-key's. In a child process: those modules stay out of this one, which station_radio.py also uses."""
    if no_table(files):
        files = {r: t for r, t in files.items() if r != "radios.json"}
    if "radios.json" not in files and "gale-key.conf" not in files:
        return
    with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as d:
        os.mkdir(os.path.join(d, "radios"))
        staged = {r: files[r] for r in ("radios.json", "gale-key.conf") if r in files}
        for n, (text, row) in (data_files(files) if "radios.json" in files else {}).items():
            if text is None:
                raise Refused(f"radios.json: radio row {row}: its data file is in neither radios/ nor plans/radios/")
            staged[f"radios/{n}"] = text
        for rel, text in staged.items():
            with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(os.path.join(d, rel), 0o644)
        p = subprocess.run([sys.executable, "-IB", os.path.abspath(__file__), "loaders", d], capture_output=True,
                           text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=60)
    if p.returncode == 2:
        raise Refused(p.stdout.strip())
    if p.returncode != 0:
        raise Refused("the radio files could not be checked: this checkout's loaders do not run")


def loaders(d):
    """The child of run_loaders, on its private copy."""
    try:
        tools("content_check")
    except ImportError:
        # The controller imports the modem repository's content check, which this checkout alone does not have.
        # The table loader uses none of it.
        stand_in = types.ModuleType("content_check")
        stand_in.__getattr__ = lambda name: None
        sys.modules["content_check"] = stand_in
    gale_key, gale_rx, radio_install = tools("gale_key"), tools("gale_rx"), tools("radio_install")
    conf = read_text(os.path.join(d, "gale-key.conf"))
    if conf is not None:
        unknown = set(key_values(conf, "gale-key.conf")) - gale_key.HostConf.KNOWN - gale_key.HostConf.RETIRED
        if unknown:
            named = sorted(k if re.fullmatch(r"[a-z0-9_-]{1,32}", k) else "(not a setting name)" for k in unknown)
            raise Refused(f"gale-key.conf: not a setting of gale-key: {', '.join(named)}")
    path = os.path.join(d, "radios.json")
    text = read_text(path)
    if text is None:
        return
    try:
        radios = gale_rx.load_radio_table(path, os.getuid())
    except gale_rx.Refused as e:
        raise Refused(f"radios.json: {without_names(str(e), text)}") from None
    offered = {m["file"]: m for m in radio_install.load_models(REPO)}
    for i, r in enumerate(radios.values(), 1):
        # What scripts/station_radio.py gives to radio_install.py: the model is the data file's name.
        if r["transmit"] and r["driver"] == "gale-rx" and r["ptt"] == "gale-key" \
                and not offered.get(r["driver_file"], {}).get("transmit"):
            raise Refused(f"radios.json: radio row {i}: the installer offers no transmitting radio of this "
                          "data file's name (tools/radio_install.py --list)")


def without_names(why, table_text):
    """A loader's reason with the operator's radio and file names replaced by row numbers."""
    try:
        rows = [r for r in json.loads(table_text)["radios"] if isinstance(r, dict)]
    except (ValueError, KeyError, TypeError):
        return why
    number = {r.get("radio"): i for i, r in enumerate(rows, 1) if isinstance(r.get("radio"), str)}
    why = re.sub(r"\bradios \S+ and \S+ name", "two radio rows name", why)
    why = re.sub(r"\bradio ([a-z][a-z0-9-]{0,15})(:| is listed twice)",
                 lambda m: f"radio row {number.get(m[1], '?')}{m[2]}", why)
    for n in sorted({r["driver_file"] for r in rows if isinstance(r.get("driver_file"), str)}, key=len, reverse=True):
        if n:
            why = why.replace(n, "its data file")
    return why


def notes_of(files):
    """Plain notes on what is accepted and not used: folder names and counts only."""
    used = set(data_files(files)) if "radios.json" in files else set()
    spare = [r.split("/")[0] for r in files
             if (r.startswith("ram/") and r != TX_MOUNT) or (r.startswith("health/") and r != "health/idle-cpu.json")
             or (r.startswith("chrony/") and kind_of(r) != "time")
             or (r.startswith("radios/") and r[len("radios/"):] not in used)]
    out = []
    why = no_table(files)
    if why:
        out.append(why)
    if spare:
        out.append(f"not used: {', '.join(f'{d} ({spare.count(d)})' for d in sorted(set(spare)))}")
    head = next(csv.reader(io.StringIO(files.get("core-channels.csv", ""))), [])
    if {"ant_rx", "ant_tx"} & set(head):
        out.append("core-channels.csv: ant_rx and ant_tx are not used: the station channel table alone sets the "
                   "tuner ports")
    return out


def check(files):
    """The one rule for the station values. Returns the notes to show; raises Refused."""
    station_of(files)
    tables = check_services(files)
    for rel in sorted(files):
        top, _, rest = rel.partition("/")
        if top in ("identity", "peer"):
            need_table(rest.split("/")[0], tables, f"{top}/")
        elif top == "channels":
            need_table(rest[:-5], tables, "channels/")
    for rel, text in files.items():
        kind = kind_of(rel)
        if kind in ("unused", "manual"):
            check_form(rel, text)
        elif kind == "channel":
            check_channel_table(rel, text)
        elif kind == "identity":
            calls = [w for ln in lines(text) for w in re.split(r"[\s,]+", ln) if w]
            if not calls or len(calls) > 32 or any(not ADDRESS.fullmatch(c.upper()) for c in calls):
                raise Refused(f"{rel} must hold calls (1 to 15 of A-Z, 0-9 and @)")
            keying = tables[rel.split("/")[1]]["keying"]
            if keying["identity_file"] is None:
                raise Refused(f"{rel}: the service's table names no identity file")
            if not any(re.fullmatch(keying["call_pattern"], c.upper()) for c in calls):
                raise Refused(f"{rel}: no call in it matches the service's call_pattern (an ALE address has no '-')")
        elif kind == "address5066":
            v = lines(text)
            if len(v) != 1 or not ADDR_5066.fullmatch(v[0]) or not 1 <= int(v[0], 16) <= 0x0FFFFFFE:
                raise Refused(f"{rel} must hold one 5066 node address, 0x and 1 to 7 hex digits (STANAG 5066 Annex A)")
        elif kind == "peers":
            for ln in lines(text):
                w = ln.split()
                if len(w) != 2 or not ADDRESS.fullmatch(w[0]) or not ADDR_5066.fullmatch(w[1]):
                    raise Refused(f"{rel} must hold one 'CALL 0xADDRESS' pair on each line")
        elif kind == "time":
            # chrony reads this file: a server line only, no other directive.
            if any(not TIME_SERVER.fullmatch(ln) for ln in lines(text)):
                raise Refused(f"{rel} may hold only 'server HOST [iburst] [prefer] [minpoll N] [maxpoll N]' lines")
        elif kind == "radio" and rel.endswith(".json"):
            try:
                json.loads(text)
            except ValueError:
                raise Refused(f"{rel.split('/')[0]} file is not JSON") from None
    check_radio(files)
    if "book.csv" in files:
        for i, r in enumerate(rows(files["book.csv"], "book.csv", BOOK_COLUMNS, ("name", "service")), 1):
            need_table(r["service"], tables, f"book.csv row {i}")
    if "core-channels.csv" in files:
        plan = rows(files["core-channels.csv"], "core-channels.csv", CHANNEL_COLUMNS, ("name", "service"))
        for i, r in enumerate(plan, 1):
            if not CALL.fullmatch(r["name"].upper()) or (r.get("label") and not LABEL.fullmatch(r["label"])):
                raise Refused(f"core-channels.csv row {i}: a name or label has a wrong form")
            need_table(r["service"], tables, f"core-channels.csv row {i}")
    if "core-settings.conf" in files:
        for k, v in key_values(files["core-settings.conf"], "core-settings.conf").items():
            if k != "ptt-line" or v not in ("RTS", "DTR"):
                raise Refused("core-settings.conf may set only ptt-line = RTS or DTR")
    return notes_of(files)


# ---- apply: never over a value that the operator changed later ----------------------------------------------

class State:
    """What this script last set, as hashes: a value that differs from both is the operator's."""

    def __init__(self, path):
        self.path = os.path.join(path, "values.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                self.old = json.load(f)
        except (OSError, ValueError):
            self.old = {}
        self.new = dict(self.old)
        self.count = {}

    @staticmethod
    def h(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def apply(self, kind, key, read, write, wanted, default=None):
        """Set wanted with write() unless it is there (by read()) or the operator changed it. The state holds
        what was asked and what read back after it, so a core that rewrites a value does not look changed."""
        key, current = self.h([kind, key]), read()
        old = self.old.get(key) or [None, None]
        mine = current is not None and old[1] == self.h(current)
        if current == wanted or (mine and old[0] == self.h(wanted)):
            what = "already"
        elif current is None or current == default or mine:
            what = "set"
            write()
        else:
            what = "kept"
        if what != "kept":
            self.new[key] = [self.h(wanted), self.h(read())]
        self.count.setdefault(kind, {"set": 0, "already": 0, "kept": 0})[what] += 1
        return what

    def done(self):
        if self.new != self.old:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.new, f, sort_keys=True)
        for kind, c in self.count.items():
            print(f"  {kind}: set {c['set']}, already there {c['already']}, kept as you changed it {c['kept']}")


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read(MAX_BYTES)
    except FileNotFoundError:
        return None


def write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def install_table(state_dir, dest, text):
    stage = os.path.join(state_dir, "table.new")
    write_private(stage, text)
    subprocess.run(["sudo", "install", "-D", "-m", "644", stage, dest], check=True)
    os.unlink(stage)


def tables(files, state_dir):
    state, restart = State(state_dir), False
    for rel, text in sorted(files.items()):
        kind = kind_of(rel)
        if kind in ("service", "channel"):
            dest = os.path.join(ETC, rel)
            # The public table that stage 8 installed counts as not changed by the operator.
            what = state.apply(f"{kind} tables", rel, lambda: read_text(dest),
                               lambda: install_table(state_dir, dest, text), text,
                               read_text(os.path.join(REPO, "plans", rel)))
        elif kind in ("address5066", "peers"):
            dest = os.path.join(GALE_DIR, rel.split("/", 1)[1])
            what = state.apply("5066 node address" if kind == "address5066" else "5066 peer list", rel,
                               lambda: read_text(dest), lambda: write_private(dest, text), text)
        else:
            continue
        restart = restart or what == "set"
    if any(kind_of(r) == "identity" for r in files):
        conf = read_text(CONF) or ""
        kv = key_values(conf, "appliance.conf")
        if not kv.get("gale-dir"):
            # The core reads identity files where the controller reads them.
            os.makedirs(GALE_DIR, mode=0o700, exist_ok=True)
            with open(CONF, "a", encoding="utf-8") as f:
                f.write(f"gale-dir = {GALE_DIR}\n")
            restart = True
        elif kv["gale-dir"] != GALE_DIR:
            print("  note: appliance.conf names another gale-dir: the controller does not read identity files there")
    state.done()
    return 10 if restart else 0


def api(req):
    with socket.create_connection(("127.0.0.1", API_PORT), timeout=20) as s:
        s.sendall(json.dumps(req).encode() + b"\n")
        r = json.loads(s.makefile("r", encoding="utf-8").readline())
    if r.get("ok") is not True:
        raise Refused(f"the message core refused the call {req['cmd']} (see: journalctl --user -u appliance-core)")
    return r


def wait_core():
    for _ in range(60):
        try:
            return api({"cmd": "setup_status"})
        except (OSError, ValueError):
            time.sleep(1)
    raise Refused("the message core does not answer")


def book_entry(want):
    """The book's entry for want's name and service, as the fields want names; None when there is none."""
    for e in api({"cmd": "book_list"}).get("entries") or []:
        if str(e.get("name", "")).upper() == want["name"] and e.get("service") == want["service"]:
            out = {k: (" ".join(e[k]) if isinstance(e.get(k), list) else str(e.get(k) or "")).upper() for k in want}
            out["service"] = want["service"]
            return out
    return None


def book_import(row):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(row))
    w.writeheader()
    w.writerow(row)
    if api({"cmd": "book_import", "csv": buf.getvalue(), "source": "install"}).get("imported") != 1:
        raise Refused("the message core did not take an address book row")


def channel(want):
    for c in api({"cmd": "channels_list"}).get("channels") or []:
        if str(c.get("name", "")).upper() == want["name"] and c.get("held") is not False:
            return {k: str(c.get(k) or "") if k == "service" else str(c.get(k) or "").upper() for k in want}
    return None


def wait_station():
    """The running station, after the call was given: setup mode answers only the setup calls."""
    for _ in range(60):
        time.sleep(1)
        if not wait_core().get("setup_needed"):
            return
    raise Refused("the message core did not start the station")


def report_not_installed(files):
    """Folder names and counts only: a file name can be the operator's own."""
    if head_row(files.get("radios.json", "{}")):
        files = [r for r in files if not r.startswith("draws/")]
    for kind, what in (("manual", "not installed by this version (manual)"), ("unused", "not used")):
        found = [r.split("/")[0] for r in files if kind_of(r) == kind]
        if found:
            print(f"  {what}: {', '.join(f'{d} ({found.count(d)})' for d in sorted(set(found)))}")


def core(files, state_dir):
    report_not_installed(files)
    state = State(state_dir)
    status, call = wait_core(), station_of(files)
    if not call:
        print("  the station call is missing from the station values: put 'station = CALL' in appliance.conf in that\n"
              "  folder (core.argv is not read), or give it on the screen")
    if call and status.get("setup_needed"):
        api({"cmd": "setup_station", "call": call})
        wait_station()
        print("  station call: set")
    elif status.get("setup_needed"):
        print("  no station call yet: the other core values are not set. Give it, then run again")
        return 0
    elif call:  # a call is never replaced
        same = str(status.get("call", "")).upper() == call
        print(f"  station call: {'already there' if same else 'kept as you changed it'}")
    for rel, text in sorted(files.items()):
        if kind_of(rel) != "identity":
            continue
        svc = rel.split("/")[1]
        want = list(dict.fromkeys(w.upper() for ln in lines(text) for w in re.split(r"[\s,]+", ln) if w))
        state.apply("own address", svc,
                    lambda: [a.upper() for a in api({"cmd": "identity_get", "service": svc}).get("addresses") or []] or None,
                    lambda: api({"cmd": "identity_set", "service": svc, "addresses": " ".join(want)}), want)
    if "book.csv" in files:
        for r in rows(files["book.csv"], "book.csv", BOOK_COLUMNS, ("name", "service")):
            want = {k: v.strip().upper() for k, v in r.items() if v.strip()}
            want["service"] = r["service"]
            state.apply("address book", [r["service"], want["name"]], lambda: book_entry(want),
                        lambda: book_import(r), want)
    if "core-channels.csv" in files:
        for r in rows(files["core-channels.csv"], "core-channels.csv", CHANNEL_COLUMNS, ("name", "service")):
            want = {"name": r["name"].upper(), "service": r["service"]}
            if r.get("label"):
                want["label"] = r["label"].upper()
            state.apply("channel plan", want["name"], lambda: channel(want),
                        lambda: api({"cmd": "channel_put", **want}), want)
    if "core-settings.conf" in files:
        want = key_values(files["core-settings.conf"], "core-settings.conf").get("ptt-line")
        if want:
            state.apply("core settings", "ptt-line",
                        lambda: str((api({"cmd": "keying_settings"}).get("keying") or {}).get("ptt_line") or "").upper() or None,
                        lambda: api({"cmd": "settings_set", "key": "ptt-line", "value": want}), want)
    state.done()
    chrony = sum(1 for r in files if r.startswith("chrony/") and kind_of(r) != "time")
    if chrony:
        print(f"  not installed by this version (manual): chrony ({chrony})")
    return 0


# ---- the lock on a station with a radio (read only) ---------------------------------------------------------

def installed_table():
    return read_text(os.path.join(ETC, "radios.json")) or ""


def unit_active(unit):
    return subprocess.run(["systemctl", "is-active", "-q", unit]).returncode == 0


def controller_status(path):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(30)  # an order to a Pi that is off holds the controller for up to 9 s
        s.connect(path)
        s.sendall(b'{"cmd":"status"}\n')
        return json.loads(s.makefile("r", encoding="utf-8").readline())


def draws_send_runs(proc="/proc"):
    """True when any process runs draws-send, the order that makes the Pi key."""
    for pid in filter(str.isdigit, os.listdir(proc)):
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                argv = f.read(4096).split(b"\0")
        except OSError:
            continue
        if any(os.path.basename(a) == b"draws-send" for a in argv[:3]):
            return True
    return False


def upstream_env():
    """The Pi's settings file as the running controller names it."""
    try:
        named = key_values(read_text(RX_CONF) or "", "gale-rx.conf").get("draws-upstream-env")
    except Refused:
        named = None
    return os.path.expanduser(named) if named else UPSTREAM_ENV


def ssh_unit(upstream, command, env=None):
    """One order to the Pi over ssh, as the controller reaches it: (exit code, stdout, stderr). Exit 255: ssh
    did not get there. None: no answer in time, or no settings file."""
    sys.path.insert(0, os.path.join(REPO, "tools"))
    import radio_head
    if env is None:  # tests give a stand-in as DRAWS_SSH; a run takes the real ssh
        env = {k: v for k, v in os.environ.items() if k not in ("DRAWS_SSH", "DRAWS_DRY_RUN")}
    if not os.access(upstream, os.R_OK):
        return None, "", ""
    try:
        p = subprocess.run(["bash", "-c", radio_head.SSH_SCRIPT, "draws-unit", upstream, command], input="",
                           capture_output=True, text=True, errors="replace", timeout=radio_head.GATE_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        return None, "", ""
    return p.returncode, p.stdout, p.stderr


GALE_KEY_LOCKED = "  A radio is configured. Transmit is locked: no step, no grant, keying is refused."


def locked_head(upstream=None, env=None, active=unit_active, ask=controller_status, proc="/proc"):
    """(why, note) for a station whose transmitter is on a Pi. why is None when this computer holds no grant and
    runs no send, and the Pi's tx-enabled file is absent or could not be asked; note says which. Reads only."""
    if active("gale-key"):
        return "gale-key runs, and the transmitter is on a Pi", None
    if draws_send_runs(proc):
        return "draws-send is running", None
    if active("gale-rx"):
        try:
            r = ask(CONTROL_SOCKET)
            if r["ok"] is not True:
                return "the controller does not answer its status", None
            if r["grants"] != []:
                return "the controller holds a standing grant", None
        except (OSError, ValueError, KeyError, TypeError):
            return "the controller does not answer its status", None
    code, out, _err = ssh_unit(upstream or upstream_env(), gate_script(), env)
    if code is None or code == 255:
        return None, "The Pi does not answer this computer: its lock was NOT CHECKED."
    if code != 0:
        return "the Pi answers, but its tx-enabled file cannot be read", None
    import radio_head
    try:
        gate = radio_head.parse_gate(out)
    except radio_head.GateError:
        return "the Pi answers, but its tx-enabled file cannot be read", None
    if gate.kind != "absent":
        return "the Pi has a tx-enabled file: it takes an order to transmit", None
    return None, "The Pi's tx-enabled file is absent."


def gate_script():
    sys.path.insert(0, os.path.join(REPO, "tools"))
    import radio_head
    return radio_head.GATE_SCRIPTS["read"]


def locked():
    """None when nothing on this computer can key: else why. A transmitter on a Pi has its own rule."""
    if head_row(installed_table()):
        why, note = locked_head()
        if not why:
            print("  The transmitter is on a Pi. Transmit is locked here: no grant, no send is running.")
            print(f"  {note}")
        return why
    try:
        with open(os.path.join(ETC, "radios.json"), encoding="utf-8") as f:
            table = json.load(f)
        if any(r.get("transmit") and r.get("ptt") != "gale-key" for r in table["radios"]):
            return "a transmitter in the radio table is not keyed by gale-key"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "the radio table cannot be read"
    if not unit_active("gale-key"):
        print(GALE_KEY_LOCKED)
        return None  # nothing keys without it, and it holds standing grants in memory only
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(10)
            s.connect(KEY_SOCKET)
            s.sendall(b'{"cmd":"status"}\n')
            r = json.loads(s.makefile("r", encoding="utf-8").readline())
        if r["ok"] is not True or r["service"] != "gale-key":
            return "gale-key does not answer its status"
        if r["keyed"] is not False or r["ready"] is not False:
            return "gale-key says that it can key"
        if r["grants"] != []:
            return "gale-key holds a standing grant"
        if any(r["interlock"][k]["ok"] is not False for k in ("dummy_load", "ptt_line", "on_air")):
            return "a gale-key step is confirmed"
    except (OSError, ValueError, KeyError, TypeError):
        return "gale-key does not answer its status"
    print(GALE_KEY_LOCKED)
    return None


def main(argv):
    try:
        if argv[:1] == ["locked"] and len(argv) == 1:
            why = locked()
            if why:
                print(f"  {why}")
            return 1 if why else 0
        if argv == ["head-table"]:
            return 0 if head_row(installed_table()) else 3
        if len(argv) == 2 and argv[0] == "check":
            for note in check(read_values(argv[1])):
                print(f"  note: {note}")
            return 0
        if len(argv) == 2 and argv[0] == "loaders":
            loaders(argv[1])
            return 0
        if len(argv) == 3 and argv[0] in ("tables", "core"):
            files = read_values(argv[1])
            check(files)
            return (tables if argv[0] == "tables" else core)(files, argv[2])
        print("usage: station_values.py check DIR | tables DIR STATE | core DIR STATE | locked", file=sys.stderr)
        return 2
    except Refused as e:
        print(f"  {e}")
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"  station values failed: {type(e).__name__}")  # never the message: it can hold a value
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
