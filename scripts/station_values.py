#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The operator's station values for scripts/install.sh (--station-files DIR; docs/install-from-scratch.md).

  station_values.py check  DIR [PEER...]        validate every file; change nothing
  station_values.py tables DIR STATE [PEER...]  install the service and channel tables, the 5066 files and gale-dir
  station_values.py core   DIR STATE            call, identity, book, channel plan and settings, by the core's calls
  station_values.py peer-notes                  name each service that runs ARQ and has no 5066 peer map
  station_values.py locked              read only: is a station with a radio still locked
  station_values.py head-table          exit 0 when the installed radio table's transmitter is on a Pi, else 3

PEER is the station values directory of another station: the 5066 peer map is built from it. The channel plan gets
the calling, data and voice rows of each worked service that it lacks. tools/fresh_station.py uses the same two
builders.

A setup tool calls read_values(DIR), then check(files): check returns the notes to show and raises Refused.
A folder that passes is taken by the later steps; the loaders that read it at run time do the checking.

It prints kinds and counts only, never a value, a call or a file's content. Exit 2: refused, nothing changed.
tables exits 10 when the core and the controller must restart."""
import contextlib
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
import textwrap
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


def book_row(row, where):
    """Refuse a row that the message core refuses: the rule is Ops::book_put, mARScom-network host/addresses.inc."""
    def key(text):  # the core's book_key: white space becomes one space, capitals
        return re.sub(r"[ \t\n\v\f\r]+", " ", text).strip(" ").upper()
    if any(not (row.get(k) or "").isascii() for k in ("name", "kind", "call", "ri", "ale")):
        raise Refused(f"{where}: only the note and the members can have other than A-Z, 0-9 and simple signs")
    name, kind, call, ri, ale = (key(row.get(k) or "") for k in ("name", "kind", "call", "ri", "ale"))
    members = [m for m in map(key, re.split("[;|]", row.get("members") or "")) if m]
    kind = kind.lower() or ("collective" if members else "station")
    if not re.fullmatch(r"[A-Z0-9 /.-]{1,64}", name):
        raise Refused(f"{where}: name has letters, digits, spaces, '-', '/' or '.', at most 64")
    if len((row.get("note") or "").encode()) > 80:
        raise Refused(f"{where}: note has at most 80 characters")
    if kind == "station":
        if not re.fullmatch(r"[A-Z0-9-]{2,12}", call or name):
            raise Refused(f"{where}: call has 2 to 12 letters, digits or '-' (with no call, the name is the call)")
        if members:
            raise Refused(f"{where}: only a collective has members")
    elif kind == "collective":
        if not members or name in members:
            raise Refused(f"{where}: a collective needs one member or more, and not itself")
    else:
        raise Refused(f"{where}: kind is station or collective")
    if ri and not re.fullmatch(r"[A-Z0-9-]{3,12}", ri):
        raise Refused(f"{where}: ri has 3 to 12 letters, digits or '-'")
    if ale and not re.fullmatch(r"[A-Z0-9@?]{1,15}", ale):
        raise Refused(f"{where}: ale has at most 15 letters, digits, '@' or '?'")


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


# A new station's own call: what the message core takes (mARScom-apps first_start_core.cpp). 3 to 12 is the program's own
# rule, with no quoted source. A station that has another call keeps it (station_of takes up to 16).
OWN_CALL_WORDS = "3 to 12 of A-Z, 0-9 and -, with at least one letter, no - first or last, not ALL"


def own_call_ok(call):
    return bool(re.fullmatch(r"(?=.*[A-Z])[A-Z0-9][A-Z0-9-]{1,10}[A-Z0-9]", call)) and call != "ALL"


MESSAGE_CALL = "3 to 12 of A-Z, 0-9 and '-', with one letter or more, no '-' first or last, not ALL"


def no_message_call(row, had=""):
    """The call of a new book row that the core refuses, else "": messages do not take it, the row gives no
    ALE address, and the entry does not have it now (`had`). The rule is Ops::book_put."""
    members = (row.get("members") or "").strip()
    if (row.get("kind") or "").strip().lower() == "collective" or members or (row.get("ale") or "").strip():
        return ""
    call = " ".join(str(row.get("call") or row.get("name") or "").split()).upper()
    return "" if own_call_ok(call) or call == str(had or "").upper() else call


def computer_has_call(call):
    """Whether the station on this computer has this call now: the core answers it, or its files hold it."""
    try:
        if str(api({"cmd": "setup_status"}).get("call") or "").upper() == call:
            return True
    except (OSError, ValueError, Refused):
        pass
    kv = key_values(read_text(CONF) or "", "appliance.conf")
    # With no db-dir: the folder of appliance.conf.example, named as CONF's folder is.
    db = kv.get("db-dir") or os.path.join(".local/share", os.path.basename(os.path.dirname(CONF)))
    kept = read_text(os.path.join(HOME, db.removeprefix("~/"), "station-call")) or ""
    return call in (kv.get("station", "").upper(), kept.strip())


def refuse_new_call(files):
    """Refuse, before the first change, a call that the message core does not take as a new one."""
    call = station_of(files)
    if call and not own_call_ok(call) and not computer_has_call(call):
        raise Refused(f"appliance.conf: a station call is {OWN_CALL_WORDS}")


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
        why = why.replace("dial_hz must be whole Hz within HF", "the frequency (dial_hz) is not correct. Give it in Hz, "
                          "as a whole number in the HF band, for example 7100000")
        raise Refused(f"the channel file is not correct ({rel}): {why}") from None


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
        return "the station has no transmitter, as your files say"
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


def address_form(pattern):
    """(the form of an address in words, an example that the pattern accepts or None), from a service's call_pattern."""
    signs = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    part = r"(\[[^\]]+\]|[A-Z0-9])(?:\{(\d+)(,?)(\d*)\}|([+*?]))?"
    body = pattern.removeprefix("^").removesuffix("$")
    words, example = [], ""
    if not re.fullmatch(f"(?:{part})+", body):
        return "ask the person who manages the service for the form", None
    for m in re.finditer(part, body):
        sign, low, comma, high, short = m.groups()
        if short:
            low, high = {"+": (1, 15), "*": (0, 15), "?": (0, 1)}[short]
        else:
            low, high = int(low or 1), int(high or (15 if comma else low or 1))
        may = [c for c in signs if re.fullmatch(sign, c)]
        if len(may) == 1 and low == high:
            fixed = may[0] * low
            if words and words[-1][0]:
                words[-1] = (True, words[-1][1] + fixed)
            else:
                words.append((True, fixed))
            example += fixed
            continue
        kind = {signs: "letters or digits", signs[:26]: "letters", signs[26:]: "digits"}.get("".join(may), "of " + " ".join(may))
        words.append((False, f"{low} {kind}" if low == high else f"{low} to {high} {kind}"))
        example += "".join(next((c for c in ("TESTA"[i % 5], "1", *may) if c in may), "") for i in range(min(max(5, low), high)))
    good = ADDRESS.fullmatch(example) and re.fullmatch(pattern, example)
    return ", then ".join(re.sub(r"^1 (letter|digit)s$", r"1 \1", w) for _, w in words), example if good else None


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
                raise Refused(f"an address has 1 to 15 letters, digits or '@', and no other sign ({rel})")
            keying = tables[rel.split("/")[1]]["keying"]
            if keying["identity_file"] is None:
                raise Refused(f"{rel}: the service's table names no identity file")
            if not any(re.fullmatch(keying["call_pattern"], c.upper()) for c in calls):
                raise Refused(f"the address does not have the form that this service uses: "
                              f"{address_form(keying['call_pattern'])[0]} ({rel})")
        elif kind == "address5066":
            v = lines(text)
            if len(v) != 1 or not ADDR_5066.fullmatch(v[0]) or not 1 <= int(v[0], 16) <= 0x0FFFFFFE:
                raise Refused(f"a node address is one number from 0x1 to 0xFFFFFFE: 0x, then 1 to 7 of 0-9 and A-F "
                              f"(STANAG 5066 Annex A, {rel})")
        elif kind == "peers":
            for ln in lines(text):
                w = ln.split()
                if len(w) != 2 or not ADDRESS.fullmatch(w[0]) or not ADDR_5066.fullmatch(w[1]):
                    raise Refused("each line has the address of a station (1 to 15 letters or digits), a space, and its "
                                  f"node address (0x, then 1 to 7 of 0-9 and A-F) ({rel})")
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
            book_row(r, f"book.csv row {i}")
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


# ---- what the station files imply: the role channel rows and the 5066 peer map --------------------------------
# One implementation: tools/fresh_station.py (a setup from saga) and built() below (scripts/install.sh) both use it.
# The files here are {relative path: bytes}.

ALE_MODE = "ale"

def identity_addresses(data):
    """Valid calls in order in an own-address file, as the core reads it (core.cpp:278-293): one per
    line, # starts a comment, the first word upper-cased with @ dropped."""
    for ln in data.decode(errors="replace").splitlines():
        w = ln.split("#", 1)[0].split()
        if w:
            a = w[0].upper().replace("@", "")
            if CALL.fullmatch(a) and a != "ALL":
                yield a


def identities(files):
    """{service: (identity file relative to gale-dir, its addresses in file order)} for each worked table
    that names an identity file; and the list of table problems."""
    out, probs = {}, []
    for rel, data in sorted(files.items()):
        mt = re.fullmatch(r"services/([a-z0-9_-]+)\.json", rel)
        if not mt:
            continue
        try:
            t = json.loads(data)
        except ValueError as ex:
            probs.append(f"{rel} is not JSON: {ex}")
            continue
        if t.get("service") != mt.group(1):
            probs.append(f"{rel}: its service is not its file's stem")
            continue
        idf = (t.get("keying") or {}).get("identity_file")
        if t.get("worked") is True and idf:
            data = files.get(os.path.join("identity", idf))
            out[mt.group(1)] = (idf, list(identity_addresses(data or b"")))
    return out, probs


# ---- the 5066 node address (docs/deploy-station.md, "The 5066 node address") -------------------------------
# One value per station per service, set in the bare files only: identity/<service>/own_5066_address.txt, beside
# own_address.txt. STANAG 5066 node addresses are 28 bits (Annex A, A.2.2.28.1); 0 and 0x0FFFFFFF (all stations)
# are not a node's. The peer map is never typed: --fresh builds peer/<service>/peer_5066_addresses.txt for each
# station from the other station's identity address and 5066 address in that service. No value is ever printed.
S5066_OWN = "own_5066_address.txt"
S5066_PEERS = "peer_5066_addresses.txt"
S5066_RE = ADDR_5066
S5066_MAX = 0x0FFFFFFE


S5066_MAX = 0x0FFFFFFE


def s5066_value(data):
    """(the address as an int, None), (None, None) for a file with no value, or (None, why) for one that does not
    parse. One value line; # starts a comment."""
    vals = [ln.split("#", 1)[0].strip() for ln in data.decode(errors="replace").splitlines()]
    vals = [v for v in vals if v]
    if not vals:
        return None, None
    if len(vals) > 1 or not S5066_RE.fullmatch(vals[0]):
        return None, "it is not one value, 0x and 1 to 7 hex digits (28 bits, STANAG 5066 Annex A)"
    a = int(vals[0], 16)
    if not 1 <= a <= S5066_MAX:
        return None, "0 and 0x0FFFFFFF (all stations) are not a node's address"
    return a, None


def arq_services(files):
    """The services a station runs ARQ in: each worked table that transmits and lists the ale waveform (the 5066
    node rides an ALE link, docs/station-controller.md, "The 5066 node")."""
    out = []
    for rel, data in sorted(files.items()):
        mt = re.fullmatch(r"services/([a-z0-9_-]+)\.json", rel)
        if not mt:
            continue
        try:
            t = json.loads(data)
        except ValueError:
            continue
        if t.get("worked") is True and t.get("transmit") is True and ALE_MODE in ((t.get("radio") or {}).get("waveforms") or []):
            out.append(mt.group(1))
    return out


def s5066_own(files, svc):
    """(address or None, why or None) of a station's own 5066 node address in svc; why says what is missing."""
    data = files.get(os.path.join("identity", svc, S5066_OWN))
    if data is None:
        return None, f"identity/{svc}/{S5066_OWN} is missing"
    a, why = s5066_value(data)
    if a is None:
        return None, f"identity/{svc}/{S5066_OWN} " + (why or "holds no value")
    return a, None


def add_peer_files(sets, name=str):
    """Each station's peer/<service>/peer_5066_addresses.txt, built from the other stations' identity address and
    5066 address in each service it runs ARQ in: one line per self address (141B A.4.3.2), book call first.
    A peer with either missing is left out (T2 names it). Refused when the bare files hold a peer/ file of their own,
    as it is generated here."""
    for st, files in sets.items():
        if any(r.startswith("peer/") for r in files):
            raise Refused(f"{name(st)}'s bare files hold a peer/ file: --fresh builds the peer map, it is never "
                          "typed")
    for st, files in sets.items():
        try:
            book = list(csv.DictReader(io.StringIO(files.get("book.csv", b"").decode())))
        except (UnicodeDecodeError, csv.Error):
            raise Refused(f"{name(st)}'s book.csv does not parse") from None
        for svc in arq_services(files):
            lines = []
            for o, ofiles in sorted(sets.items()):
                if o == st:
                    continue
                addresses = identities(ofiles)[0].get(svc, (None, []))[1]
                a, _ = s5066_own(ofiles, svc)
                if addresses and a is not None:
                    # Only identity data establishes membership. The book chooses the display label.
                    call = next((r["call"] for r in book if r.get("service") == svc
                                 and r.get("call") in addresses), addresses[0])
                    lines.extend(f"{addr} 0x{a:07X}" for addr in dict.fromkeys([call, *addresses]))
            files[os.path.join("peer", svc, S5066_PEERS)] = (
                "# built by --fresh from the other station's bare files: ALE-ADDRESS 5066-ADDRESS\n"
                + "".join(x + "\n" for x in lines)).encode()
    return sets


def with_shipped_tables(files, shipped):
    """files with each service table of shipped (a plans/services directory) that files does not replace: the tables
    that an installed station runs."""
    out = dict(files)
    for fn in sorted(os.listdir(shipped)) if os.path.isdir(shipped) else ():
        if fn.endswith(".json"):
            with open(os.path.join(shipped, fn), "rb") as fh:
                out.setdefault(f"services/{fn}", fh.read())
    return out


def peer_lines(data):
    """The 'ALE-ADDRESS 5066-ADDRESS' lines of a peer map that the controller takes."""
    out = []
    for ln in data.decode(errors="replace").splitlines():
        w = ln.split("#", 1)[0].split()
        if len(w) == 2 and S5066_RE.fullmatch(w[1]) and 1 <= int(w[1], 16) <= S5066_MAX:
            out.append(w)
    return out


def peer_maps(sets, station, stations, shipped, name=str):
    """The peer maps of station, {relative path: bytes}, from the station files sets {station: files} of the stations
    (none holds a peer/ file) and the service tables shipped. Refused when a service that the station runs ARQ in gets
    no peer: the reason names stations (by name()), services and files, never a value."""
    sets = {st: with_shipped_tables(f, shipped) for st, f in sets.items()}
    maps = {r: d for r, d in add_peer_files(sets, name)[station].items() if r.startswith("peer/")}
    for svc in arq_services(sets[station]):
        if peer_lines(maps[os.path.join("peer", svc, S5066_PEERS)]):
            continue
        why = []
        for o in stations:
            if o == station:
                continue
            if o not in sets:
                why.append(f"there is no station-files folder for {name(o)}")
                continue
            if not identities(sets[o])[0].get(svc, (None, []))[1]:
                why.append(f"{name(o)} has no identity address in {svc}")
            missing = s5066_own(sets[o], svc)[1]
            if missing:
                why.append(f"{name(o)}: {missing}")
        raise Refused(f"{name(station)} {svc}: the 5066 peer map would hold no peer: " + "; ".join(why))
    return maps


ROLES = ("calling", "data", "voice")


def add_role_rows(svc, table, planned, chan_rows, causes):
    """The calling, data and voice rows of a service's channel table ({LABEL: channel}) that planned, {(service, NAME):
    row}, lacks, added to both; each row of the plan that the table gives a role gets it. A row already there wins."""
    # channels.follow_on selects traffic by ale_role. Keep the role local for readback.
    for name, channel in table.items():
        role = channel.get("ale_role")
        if role not in ROLES:
            continue
        if not CALL.fullmatch(name):
            causes.append(f"the {svc} {role} channel is not a designator")
            continue
        if (svc, name) not in planned:
            row = {"name": channel["label"], "service": svc}
            planned[svc, name] = row
            chan_rows.append(row)
        planned[svc, name]["ale_role"] = role


def worked_channel_tables(files, plans):
    """{service: {LABEL: channel}} of each service that an installed station works: the station files' tables over
    those shipped in plans (the checkout's plans directory)."""
    out = {}
    for rel, data in sorted(with_shipped_tables(files, os.path.join(plans, "services")).items()):
        mt = re.fullmatch(r"services/([a-z0-9_-]+)\.json", rel)
        if not mt:
            continue
        svc = mt.group(1)
        try:
            table = json.loads(data)
        except ValueError:
            continue  # install.sh refuses it
        if not isinstance(table, dict) or table.get("worked") is not True:
            continue
        channels = files.get(f"channels/{svc}.json")
        if channels is None:
            path = os.path.join(plans, "channels", f"{svc}.json")
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                channels = fh.read()
        try:
            out[svc] = {c["label"].upper(): c for c in json.loads(channels)["channels"]}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Refused(f"channels/{svc}.json has no readable channel list") from None
    return out


def install_channel_plan(files, plans):
    """(core-channels.csv of an installed station, rows added): the operator's file as typed, then the calling, data and
    voice rows of each worked service that it lacks. With nothing to add, the operator's file as it is (or None)."""
    data = files.get("core-channels.csv")
    text, head, typed = "", ["name", "service"], []
    if data is not None:
        try:
            text = data.decode()
            reader = csv.DictReader(io.StringIO(text), strict=True)
            head, typed = reader.fieldnames or [], list(reader)
        except (UnicodeDecodeError, csv.Error):
            raise Refused("core-channels.csv does not parse") from None
        if not {"name", "service"} <= set(head):
            raise Refused("core-channels.csv must have the columns name and service")
    planned = {(r.get("service"), (r.get("name") or "").strip().upper()): {} for r in typed}
    added, causes = [], []
    for svc, table in worked_channel_tables(files, plans).items():
        add_role_rows(svc, table, planned, added, causes)
    if causes:
        raise Refused("; ".join(causes))
    if not added:
        return data, 0
    buf = io.StringIO(text or "name,service\n")
    buf.seek(0, io.SEEK_END)
    if text and not text.endswith("\n"):
        buf.write("\n")
    csv.DictWriter(buf, fieldnames=head, lineterminator="\n", extrasaction="ignore").writerows(added)
    return buf.getvalue().encode(), len(added)


def built(top, peers=()):
    """The station values of the directory top, with what they imply: the 5066 peer map, from the other stations'
    directories peers, and the calling, data and voice rows of each worked service after the operator's channel rows.
    Every directory is checked first. Returns (files, rows added); raises Refused. A setup from saga gives files that
    hold both already, and they are unchanged."""
    files = read_values(top)
    notes = check(files)
    if peers:
        if any(kind_of(r) == "peers" for r in files):
            raise Refused("the station values hold a peer/ file: give it or --peer-station-files, not both")
        # Keys sort as the folders' names do, as the stations sort in a setup from saga.
        dirs = [os.path.realpath(d) for d in (top, *peers)]
        if len(set(dirs)) != len(dirs):
            raise Refused("--peer-station-files names a directory twice, or the --station-files directory")
        keys = [f"{os.path.basename(d)}\0{i:03d}" for i, d in enumerate(dirs)]
        label = lambda k: "this station" if k == keys[0] else f"peer folder {int(k[-3:])}"
        sets = {}
        for k, d in zip(keys, dirs):
            try:
                other = files if k == keys[0] else read_values(d)
                if any(kind_of(r) == "peers" for r in other if k != keys[0]):
                    raise Refused("it holds a peer/ file: the peer map is built from its identity/ files")
            except Refused as e:
                raise Refused(f"{label(k)}: {e}") from None
            sets[k] = {r: t.encode() for r, t in other.items()}
        maps = peer_maps(sets, keys[0], keys, os.path.join(REPO, "plans", "services"), label)
        files = dict(files, **{r: d.decode() for r, d in maps.items()})
    plan, added = install_channel_plan({r: t.encode() for r, t in files.items()}, os.path.join(REPO, "plans"))
    if plan is not None:
        files = dict(files, **{"core-channels.csv": plan.decode()})
    return files, added, notes


def peer_notes():
    """One line for each installed service that runs ARQ and has no peer in the peer map that the controller reads."""
    tables = {}
    for d in (os.path.join(REPO, "plans", "services"), os.path.join(ETC, "services")):
        for fn in sorted(os.listdir(d)) if os.path.isdir(d) else ():
            if fn.endswith(".json"):
                with open(os.path.join(d, fn), "rb") as f:
                    tables[f"services/{fn}"] = f.read()
    for svc in arq_services(tables):
        try:
            title = json.loads(tables[f"services/{svc}.json"])["display_name"]
        except (ValueError, KeyError, TypeError):
            title = svc
        try:
            with open(os.path.join(GALE_DIR, svc, S5066_PEERS), "rb") as f:
                data = f.read()
        except FileNotFoundError:
            data = b""
        if not peer_lines(data):
            print(f"      manual: {title}: the station has no node address (STANAG 5066) of another station, so it cannot"
                  "\n        confirm data with another station. To add one, open mARScom Station Setup and select\n"
                  f"        \"{title}: node addresses of the other stations\".")


# ---- apply: never over a value that the operator changed later ----------------------------------------------

# The values of the station files that are not in use: {kind: [names]}. "station call": the call that the files gave.
KEPT = "kept.json"


def record_units(state, units):
    """The install record's `unit NAME STATE` lines say the states that the person chose after the installation
    (ready to transmit, or its undo), so that install.sh --verify compares with them. units: {name: STATE}."""
    path = os.path.join(state, "installed.record")
    if not units or not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        lines = f.read().split("\n")
    for i, line in enumerate(lines):
        words = line.split(" ")
        if words[0] == "unit" and len(words) > 1 and words[1] in units:
            lines[i] = f"unit {words[1]} {units[words[1]]}"
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def record_file(state, path, text):
    """The install record's `file SHA  PATH` line of a file that a reviewed change wrote, so that install.sh --verify
    compares with the new file."""
    record = os.path.join(state, "installed.record")
    if not os.path.isfile(record):
        return
    with open(record, encoding="utf-8") as f:
        lines = f.read().split("\n")
    for i, line in enumerate(lines):
        if line.startswith("file ") and line.endswith(f"  {path}"):
            lines[i] = f"file {hashlib.sha256(text.encode()).hexdigest()}  {path}"
    replace_private(record, "\n".join(lines))


# The sound cards of a change that is not complete, one on each line. The change makes this file before its first
# write and removes it after it read back that each place names the new card.
CARD_CHANGE = "sound-card.change"
CARD_OPEN = ("The change of the sound card is not complete. The station can be on two sound cards.",
             "Open Station Setup, finish and install again. Until then do not transmit, also not into a dummy load.")


def open_card_change(state_dir):
    """The cards of a change of the sound card that is not complete, or None."""
    text = read_text(os.path.join(state_dir, CARD_CHANGE))
    return None if text is None else text.split()


def read_kept(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def call_is_kept(now, want):
    """What a person must know when the files name another call than the station has."""
    return [f"The station keeps its call, {now}. This is correct: a station in use does not change its call.",
            f"Your files name another call, {want}. It is not in use.",
            f"WHAT TO DO: start the guided setup again and let it write {now} in your files.",
            f"Only if {now} is a wrong call: SETTINGS, Station call, on the station screen sets a new call.",
            "This is not a normal step. The station then makes new keys. After the next restart it uses the new call",
            "with a new, empty message store. The old store is kept, but the station does not show its messages.",
            "Then start the guided setup again and install: the new store needs your address book and channels."]


def not_in_use(state_dir):
    """(the station has another call than the files gave, or a change of the sound card is not complete; lines for a
    person): what the last installation left out.
    The call is asked again now. The lines hold calls: they go to the terminal, not to a log."""
    kept = read_kept(os.path.join(state_dir, KEPT))
    out, want, other = [], (kept.pop("station call", None) or [""])[0], False
    if want:
        try:
            now = str(api({"cmd": "setup_status"}).get("call") or "").upper()
        except (OSError, ValueError, Refused):
            now = None
        other = now != want
        if now is None:
            out += ["The station does not answer, so its call was not compared with your files."]
        elif other:
            out += call_is_kept(now or "(empty)", want)
            out += ["The call is the reason if this run ends with an error."]
    for kind, names in sorted(kept.items()):
        out += [f"{kind[:1].upper()}{kind[1:]}, {n}: the station keeps the value that was changed on it." for n in names]
    if open_card_change(state_dir) is not None:
        other = True
        out += CARD_OPEN
    return other, out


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
        self.count, self.kept = {}, {}
        self.kept_path = os.path.join(path, KEPT)

    @staticmethod
    def h(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def apply(self, kind, key, read, write, wanted, default=None):
        """Set wanted with write() unless it is there (by read()) or the operator changed it. The state holds
        what was asked and what read back after it, so a core that rewrites a value does not look changed."""
        label = key if isinstance(key, str) else " ".join(key)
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
        self.kept.setdefault(kind, [])
        if what == "kept":
            self.kept[kind].append(label)
        else:
            self.new[key] = [self.h(wanted), self.h(read())]
        self.count.setdefault(kind, {"set": 0, "already": 0, "kept": 0})[what] += 1
        return what

    def done(self):
        kept = {**read_kept(self.kept_path), **self.kept}
        write_private(self.kept_path, json.dumps({k: v for k, v in kept.items() if v}, sort_keys=True))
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


def replace_private(path, text):
    """write_private in one step: a stop leaves the earlier file or the new one, never a part."""
    write_private(path + ".new", text)
    os.replace(path + ".new", path)


def published_module(data, name):
    """The module of a service table published without messages.module, by its bytes and file name
    (plans/services-before-module.txt); None for any other file."""
    digest = hashlib.sha256(data).hexdigest()
    with open(os.path.join(REPO, "plans", "services-before-module.txt"), encoding="utf-8") as f:
        for line in f:
            row = line.split()
            if len(row) == 3 and row[:2] == [digest, name]:
                return row[2]
    return None


def named_table(data, name):
    """data with that module, when it is such a table; else data as it is."""
    module = published_module(data, name)
    if module is None:
        return data
    line = b'"module": ' + json.dumps(module).encode() + b","
    text, n = re.subn(rb'(\n([ \t]*)"encryption": *(?:true|false),)', lambda m: m[1] + b"\n" + m[2] + line, data,
                      count=1)
    if n != 1:
        raise Refused(f"{name}: no messages.encryption line")
    return text


def before_naming(data, name):
    """The published table that data is, as it was or as named_table made it; None for any other file."""
    if published_module(data, name):
        return data
    m = re.search(rb'(\n[ \t]*"encryption": *(?:true|false),)\n[ \t]*"module": "[^"\\\n]*",', data)
    old = data[:m.end(1)] + data[m.end():] if m else data
    return old if m and named_table(old, name) == data else None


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
            default = read_text(os.path.join(REPO, "plans", rel))
            if kind == "service":
                # So does a table published before messages.module. From the values it is set with its module.
                name = os.path.basename(rel)
                text = named_table(text.encode(), name).decode()
                with contextlib.suppress(FileNotFoundError), open(dest, "rb") as f:
                    data = f.read(MAX_BYTES)
                    if before_naming(data, name) is not None:
                        default = data.decode()
            what = state.apply(f"{kind} tables", rel, lambda: read_text(dest),
                               lambda: install_table(state_dir, dest, text), text, default)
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
    for kind, what in (("manual", "not installed by this version (by hand)"), ("unused", "not used")):
        found = [r.split("/")[0] for r in files if kind_of(r) == kind]
        if found:
            print(f"  {what}: {', '.join(f'{d} ({found.count(d)})' for d in sorted(set(found)))}")


def core(files, state_dir):
    report_not_installed(files)
    state = State(state_dir)
    write_private(state.kept_path, "{}")  # a new run: core() and this step make the list again
    status, call = wait_core(), station_of(files)
    if not call:
        print("  the station call is missing from the station values: put 'station = CALL' in appliance.conf in that\n"
              "  folder (core.argv is not read), or give it on the screen")
    state.kept["station call"] = [call] if call else []  # not_in_use() compares it each time
    if call and status.get("setup_needed"):
        api({"cmd": "setup_station", "call": call})
        wait_station()
        print("  station call: set")
    elif status.get("setup_needed"):
        print("  no station call yet: the other core values are not set. Give it, then run again")
        return 0
    elif call:  # a call is never replaced
        same = str(status.get("call", "")).upper() == call
        print("  station call: " + ("already there" if same else "the station keeps its call. Your files name another "
                                                                 "one,\n                and it is not in use"))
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
        print(f"  not installed by this version (by hand): chrony ({chrony})")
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
        if len(argv) >= 2 and argv[0] == "check":
            files, _, notes = built(argv[1], argv[2:])
            refuse_new_call(files)
            for note in notes:
                print(f"  note: {note}")
            return 0
        if len(argv) == 2 and argv[0] == "loaders":
            loaders(argv[1])
            return 0
        if len(argv) >= 3 and argv[0] == "tables":
            return tables(built(argv[1], argv[3:])[0], argv[2])
        if len(argv) == 3 and argv[0] == "core":
            files, added, _ = built(argv[1])
            if added:
                print(f"  channel rows from the service channel tables, after yours: {added}")
            return core(files, argv[2])
        if len(argv) == 2 and argv[0] == "not-in-use":
            other, text = not_in_use(argv[1])
            for line in text:
                print(textwrap.fill(line, 80, break_long_words=False, break_on_hyphens=False))
            return 1 if other else 0
        if argv == ["peer-notes"]:
            peer_notes()
            return 0
        print("usage: station_values.py check DIR [PEER...] | tables DIR STATE [PEER...] | core DIR STATE | "
              "peer-notes | locked", file=sys.stderr)
        return 2
    except Refused as e:
        print(f"  {e}")
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"  station values failed: {type(e).__name__}")  # never the message: it can hold a value
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
