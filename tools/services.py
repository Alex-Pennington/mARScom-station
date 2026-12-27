#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The one loader of the service tables (Network management). Design: docs/services.md.

  python3 -I tools/services.py list  [dir]    the gale-services command line
  python3 -I tools/services.py check [dir]    exits 1 on any refusal or when nothing loads

A program calls load_all() once at start (contract rule 1), then get(name) and names(). The
directory is the argument, else $GREYBEARD_SERVICES_DIR, else /etc/greybeard-ale/services. Every
file and the directory itself must be owned by the trusted uid (root; tests pass their own) and
writable by no one else, whichever directory is read. A dev host sets GREYBEARD_SERVICES_UNLOCKED=1
in the unit's environment, as it runs the core with --services-unlocked: the trusted uid is then the
running user's own (trusted_uid()), so the checkout's tables load without a copy in /etc.

A file that fails a rule is refused whole and the reason is logged; the other services still
load. No message here carries a value from a table: tables may hold restricted values, so a
refusal names the file and the column, never what was in it.
"""
import errno
import json
import logging
import math
import os
import re
import stat
import sys

DEFAULT_DIR = "/etc/greybeard-ale/services"
DIR_ENV = "GREYBEARD_SERVICES_DIR"
VERSION = 1
MAX_BYTES = 1 << 16
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
NOT_NAMES = ("both",)
# The station's HF coverage for a range. The tables start at 1.8 MHz, below the 3 MHz edge of
# HF proper, so the bound is the transceiver's, not the ITU band's.
HF_HZ = (1_500_000, 30_000_000)
# ale: answering a 2G ALE call (MIL-STD-188-141B Appendix A, A.5.5.3.3), granted by the operator's y
# like the others (Alex, 2026-11-30, docs/station-controller.md, "The called station's answer").
ALE_FOLLOW_ON_MODE = "ale_follow_on"
# radio.waveforms: "ale" is 2G ALE; "aqc-ale" beside it is the service's opt-in to AQC-ALE (MIL-STD-188-141B
# Appendix A, A.4.5 and A.5.8), which an AQC station adds to basic 2G and never replaces (A.4.5.1).
ALE_WAVEFORM = "ale"
AQC_ALE_WAVEFORM = "aqc-ale"
AUTOMATIC_MODES = ("routing", "machine", "auto_qsl", "ale", ALE_FOLLOW_ON_MODE)
TRIMS = ("auto_only",)


def ale_slot_fits(answer, now, seconds):
    """Check ale-link's decoded TIS and selected response slot at both keying paths.
    Appendix A A.5.5.4.3.4 and .5, matching slot_edges in ale_link.h.
    """
    if set(answer) != {"to", "peer", "call", "slot", "addresses", "end", "lqa"}:
        return False
    own, peer, slot = answer["to"], answer["peer"], answer["slot"]
    end, lqa, addresses = answer["end"], answer["lqa"], answer["addresses"]
    if (type(slot) is not int or type(lqa) is not bool or type(end) not in (int, float)
            or not 0 < end <= now or seconds is None or seconds <= 0
            or not isinstance(addresses, str) or not 1 <= len(addresses) <= 47
            or own == peer or not all(isinstance(a, str) and re.fullmatch("[A-Z0-9]{1,15}", a)
                                      for a in (own, peer))):
        return False
    members = addresses.split(",")
    def words(a):
        return (len(a) + 2) // 3
    if sum(map(words, members)) > 12 or len({a[:3] for a in members}) > 5:
        return False
    if answer["call"] == "group":
        # Late acquisition can leave only the suffix. Last occurrence wins.
        reverse = members[::-1]
        if (not all(re.fullmatch("[A-Z0-9]{1,15}", a) for a in members)
                or own not in reverse or slot != reverse.index(own) + 1):
            return False
        base = 5 + 6 * words(peer) + 3 * lqa
        start = slot * base + 3 * (words(peer) + sum(map(words, reverse[:slot-1])))
        stop = start + base + 3 * words(own)
    elif answer["call"] == "anycall":
        if not 1 <= slot <= 16 or 2 * words(peer) + words(own) > 5:
            return False
        if addresses != "@@?" and not (
                all(re.fullmatch("@[@A-Z0-9][A-Z0-9]", a) for a in members)
                and any(own.endswith(a.lstrip("@")) for a in members)):
            return False
        width = 23 if lqa else 20
        start, stop = slot * width, (slot + 1) * width
    else:
        return False
    tw = 0.392 / 3
    return end + start * tw <= now and now + seconds <= end + stop * tw


log = logging.getLogger("greybeard.services")

# Column -> kind. A trailing "?" allows null. A dict is a group whose keys are all required and
# all that is allowed.
STATION_ID = {
    "interval_s": "posnum", "margin_s": "num", "form": "text", "wpm": "posint",
    "tone_hz": "posnum", "level_dbfs": "num", "gap_s": "num", "counts": "texts",
}
SCHEMA = {
    "version": "version", "service": "name", "display_name": "text",
    "worked": "bool", "transmit": "bool",
    "radio": {
        "bands_hz": "ranges?", "data_segments_hz": "ranges?", "auto_segments_hz": "ranges?",
        "default_mode": "text", "passband_hz": "posint",
        "waveforms": "texts", "payload_modes": "payload_modes", "voice_modes": "voice_modes",
    },
    "keying": {
        "step0_bench": "bool", "station_id": "station_id?", "identity_file": "text?", "call_pattern": "regex",
        "listen_only_without_call": "bool",
    },
    "priority": {"radio": "int", "operator": "int", "automatic": "int"},
    "messages": {
        "formats": "ignored", "encryption": "bool", "module": "module?", "key_source": "text?", "acks": "text",
        "automatic_modes": "automatic_modes", "reference_old_s": "posint", "names_private": "bool",
        "originator_prefix": "prefix", "channel_designator": "designator",
    },
    "receive": {
        "scan_plan": "text", "schedule_source": "text?", "park_channel": "text?",
        "overflow_engine": "bool", "trim": "trim?",
    },
    "data": {"word_log": "text", "captures": "text", "spool": "text", "store": "text",
             "fallback": "text"},
}


# Columns a table may leave out. A value present is checked; null is not a value, except for
# messages.module, where null is ACP as written.
OPTIONAL = ("originator_prefix", "channel_designator", "module", "payload_modes", "voice_modes", "step0_bench")
VOICE_MODES = ("codec2-700c", "melpe-600", "melpe-1200", "melpe-2400")
_PAYLOAD_MODE_RE = re.compile(r"(?:75|150|300|600|1200|2400)[SL]|4800S|D(?:0[SML]|(?:[1-9]|1[0-3])[USML])"
                              r"|C(?:(?:3200|4800|6400|8000|9600)(?:US|VS|S|M|L|VL)|12800US)")
_PREFIX_RE = re.compile(r"[A-Z0-9-]+( [A-Z0-9-]+)*\Z")
_DESIGNATOR_RE = re.compile(r"[A-Z]{3}\Z")


class ServiceError(Exception):
    """A service that cannot be used: unknown, or a request that names it wrongly."""


class Refused(Exception):
    """One file refused; the message is the reason, and never carries a table's value."""


_tables = {}
_refused = []
_loaded = False
_aliased = set()


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v):
    return (_is_int(v) or isinstance(v, float)) and math.isfinite(v)


def _is_text(v):
    return isinstance(v, str) and v != ""


def _is_range(r):
    return (isinstance(r, list) and len(r) == 2 and all(_is_int(x) for x in r)
            and HF_HZ[0] <= r[0] <= r[1] <= HF_HZ[1])


def _regex_ok(v):
    if not _is_text(v):
        return False
    try:
        re.compile(v)
    except re.error:
        return False
    return True


def _payload_modes(v):
    return (isinstance(v, list)
            and all(isinstance(mode, str) and _PAYLOAD_MODE_RE.fullmatch(mode) for mode in v)
            and len(v) == len(set(v)))


KINDS = {
    "version": (lambda v: _is_int(v) and v == VERSION, "version %d" % VERSION),
    "name": (lambda v: isinstance(v, str) and bool(NAME_RE.match(v)) and v not in NOT_NAMES,
             "a service name"),
    "text": (_is_text, "a non-empty string"),
    "bool": (lambda v: isinstance(v, bool), "true or false"),
    "int": (_is_int, "a whole number"),
    "posint": (lambda v: _is_int(v) and v > 0, "a whole number above 0"),
    "num": (_is_num, "a number"),
    "posnum": (lambda v: _is_num(v) and v > 0, "a number above 0"),
    "texts": (lambda v: isinstance(v, list) and all(_is_text(x) for x in v),
              "a list of non-empty strings"),
    "payload_modes": (_payload_modes, "a list of distinct serial-tone data modes"),
    "voice_modes": (lambda v: isinstance(v, list) and all(mode in VOICE_MODES for mode in v)
                    and len(v) == len(set(v)), "a list of distinct voice profiles"),
    "regex": (_regex_ok, "a regular expression"),
    "ranges": (lambda v: isinstance(v, list) and all(_is_range(r) for r in v),
               "a list of whole-Hz [low, high] ranges within HF, low not above high"),
    "automatic_modes": (lambda v: isinstance(v, list) and all(x in AUTOMATIC_MODES for x in v),
                        "a list of " + ", ".join(AUTOMATIC_MODES)),
    "prefix": (lambda v: isinstance(v, str) and len(v) <= 32 and bool(_PREFIX_RE.match(v)),
               "capital words of A-Z, 0-9 and -, one space between them, at most 32 characters"),
    "designator": (lambda v: isinstance(v, str) and bool(_DESIGNATOR_RE.match(v)),
                   "three capital letters A-Z"),
    "trim": (lambda v: v in TRIMS, " or ".join(TRIMS)),
    "module": (lambda v: isinstance(v, str) and re.fullmatch(r"[a-z0-9-]{1,32}", v) is not None,
               "null, or 1 to 32 of a-z, 0-9 and -"),
}


def _check(obj, schema, where):
    if not isinstance(obj, dict):
        raise Refused("%s is not an object" % (where.rstrip(".") or "the file"))
    for key in obj:
        if key not in schema:
            raise Refused("unknown key %s" % json.dumps(where + key if isinstance(key, str) else "?"))
    for key, kind in schema.items():
        if key not in obj:
            if kind == "ignored" or key in OPTIONAL:
                continue
            raise Refused("missing column %s" % (where + key))
        v = obj[key]
        if isinstance(kind, dict):
            _check(v, kind, where + key + ".")
            continue
        if kind == "ignored":
            continue
        if kind.endswith("?"):
            if v is None:
                continue
            kind = kind[:-1]
        if kind == "station_id":
            _check(v, STATION_ID, where + key + ".")
            continue
        ok, want = KINDS[kind]
        if not ok(v):
            raise Refused("%s must be %s" % (where + key, want))


def _note_alias(caller):
    caller = caller or os.path.basename(sys.argv[0] or "") or "unknown"
    if caller not in _aliased:
        _aliased.add(caller)
        log.warning("%s: `world` read as `service` (alias for this release only)", caller)


def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise Refused("duplicate key")
        out[k] = v
    return out


def _no_constant(_):
    raise Refused("not JSON: NaN or Infinity")


def _parse(data, stem, caller):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError):
        raise Refused("not a JSON object") from None
    if not isinstance(obj, dict):
        raise Refused("not a JSON object")
    if "world" in obj:
        world = obj.pop("world")
        if "service" in obj and obj["service"] != world:
            raise Refused("carries `service` and `world` with different values")
        obj.setdefault("service", world)
        _note_alias(caller)
    # Older installed tables still carry the caps retired by #254.
    if isinstance(obj.get("keying"), dict):
        obj["keying"].pop("max_key_s", None)
        obj["keying"].pop("keys_per_hour", None)
    _check(obj, SCHEMA, "")
    if obj["service"] != stem:
        raise Refused("`service` does not equal the file name")
    return obj


UNLOCKED_ENV = "GREYBEARD_SERVICES_UNLOCKED"


def trusted_uid(owner_uid=0):
    """Who must own the tables. Root (0) unless GREYBEARD_SERVICES_UNLOCKED=1 is in the process's own
    environment: then root's stands for the running user, as the core's --services-unlocked does for a
    dev host (docs/services.md, "Tables on a dev host"). Only ever the uid the process runs as, so a
    process already running as root trusts what it trusted before. A uid other than 0 (the tests')
    is returned as given."""
    if owner_uid == 0 and os.environ.get(UNLOCKED_ENV) == "1":
        return os.getuid()
    return owner_uid


def _owner_problem(st, owner_uid):
    owner_uid = trusted_uid(owner_uid)
    if st.st_uid != owner_uid:
        return "not owned by root" if owner_uid == 0 else "not owned by uid %d" % owner_uid
    if st.st_mode & 0o022:
        return "writable by group or others"
    return None


def _read(name, dir_fd, owner_uid):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise Refused("a symbolic link, not a regular file") from None
        raise Refused("cannot be opened: %s" % e.strerror) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("not a regular file")
        problem = _owner_problem(st, owner_uid)
        if problem:
            raise Refused(problem)
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise Refused("larger than %d bytes" % MAX_BYTES)
    return data


def _load(directory, owner_uid, caller):
    tables, refused = {}, []
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        return tables, [(directory, "directory cannot be opened: %s" % e.strerror)]
    try:
        problem = _owner_problem(os.fstat(dir_fd), owner_uid)
        if problem:
            return tables, [(directory, "directory " + problem)]
        for entry in sorted(os.listdir(dir_fd)):
            if entry.startswith(".") or not entry.endswith(".json"):
                continue
            stem = entry[:-len(".json")]
            try:
                if not NAME_RE.match(stem) or stem in NOT_NAMES:
                    raise Refused("the file name is not a service name")
                tables[stem] = _parse(_read(entry, dir_fd, owner_uid), stem, caller)
            except Refused as e:
                refused.append((entry, str(e)))
    finally:
        os.close(dir_fd)
    return tables, refused


def load_all(directory=None, owner_uid=0, caller=None, quiet=False):
    """Read every <service>.json in the directory once; {name: table}. Replaces what was loaded.
    Each refused file is logged with its reason unless quiet; refused() lists them."""
    global _tables, _refused, _loaded
    directory = directory or os.environ.get(DIR_ENV) or DEFAULT_DIR
    _tables, _refused = _load(directory, owner_uid, caller)
    _loaded = True
    if not quiet:
        for name, why in _refused:
            log.error("service table %s refused: %s", name, why)
    return dict(_tables)


def step0_service(directory=None, owner_uid=0):
    """Return the single trusted service explicitly enabled for Step 0."""
    tables = load_all(directory, owner_uid=owner_uid, caller="step0", quiet=True)
    return _select_step0(tables.values())


def step0_plan(directory):
    """Select the Step 0 service from checkout plans for local mode selection."""
    try:
        tables = [_parse(path.read_bytes(), path.stem, "step0")
                  for path in directory.glob("*.json") if not path.name.startswith(".")]
    except (OSError, Refused) as e:
        raise ServiceError(f"cannot read Step 0 planning tables: {e}") from None
    return _select_step0(tables)


def _select_step0(tables):
    selected = [table for table in tables if table["keying"].get("step0_bench") is True]
    if len(selected) != 1:
        raise ServiceError("Step 0 requires exactly one service table with keying.step0_bench enabled")
    table = selected[0]
    if not table["transmit"]:
        raise ServiceError("the Step 0 service table does not transmit on this station")
    return table


def refused():
    """[(file, reason)] from the last load_all()."""
    return list(_refused)


def names():
    """The services with a loaded table, sorted. Valid means "has a table" (contract rule 4)."""
    if not _loaded:
        raise ServiceError("service tables not loaded")
    return sorted(_tables)


def get(name):
    """The table of a loaded service. Any other name is an error, never a default."""
    if not _loaded:
        raise ServiceError("service tables not loaded")
    if name not in _tables:
        shown = name if isinstance(name, str) and NAME_RE.match(name) else "(not a service name)"
        raise ServiceError("no table for service `%s`" % shown)
    return _tables[name]


def shown(name):
    """The name a sentence for a person gives a service: the display_name of its loaded table when that is
    another word than the id, else the id as it is. Never for a field, a key, a file name or anything on the air."""
    table = _tables.get(name)
    display = table.get("display_name") if table else None
    return display if display and display.lower() != name.lower() else name


def service_of(request, caller=None):
    """The table of the service a request names by `service` or, this release only, `world`."""
    if "world" in request:
        if "service" in request and request["service"] != request["world"]:
            raise ServiceError("request carries `service` and `world` with different values")
        _note_alias(caller)
        return get(request.get("service", request["world"]))
    if "service" not in request:
        raise ServiceError("request names no service")
    return get(request["service"])


def passband(dial_hz, width_hz):
    """(low, high) Hz of the passband above the dial: all digital traffic is upper sideband."""
    return dial_hz, dial_hz + width_hz


def inside(low, high, ranges):
    """True when [low, high] lies wholly inside one range. null (no rule) is True; [] is False."""
    if ranges is None:
        return True
    return any(lo <= low and high <= hi for lo, hi in ranges)


def key_refusal(table, dial_hz, data=True, automatic=False):
    """None when the service's table allows a key on this dial, else the reason.
    The reason carries no frequency."""
    radio = table["radio"]
    if not table["transmit"]:
        return "service %s only receives" % table["service"]
    low, high = passband(dial_hz, radio["passband_hz"])
    if not inside(low, high, radio["bands_hz"]):
        return "passband outside the bands of service %s" % table["service"]
    if data and not inside(low, high, radio["data_segments_hz"]):
        return "passband outside the data segments of service %s" % table["service"]
    if automatic and not inside(low, high, radio["auto_segments_hz"]):
        return "passband outside the automatic-control segments of service %s" % table["service"]
    return None


def _columns(obj, where=""):
    """(column, value) for printing, leaving out every *_hz column: ranges and frequencies."""
    for key, v in obj.items():
        if key.endswith("_hz"):
            continue
        if isinstance(v, dict):
            yield from _columns(v, where + key + ".")
        else:
            yield where + key, v


def main(argv=None, owner_uid=0, out=None):
    import argparse
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="gale-services", description="List or check the service tables.")
    ap.add_argument("command", choices=("list", "check"))
    ap.add_argument("dir", nargs="?", help="default $%s, else %s" % (DIR_ENV, DEFAULT_DIR))
    a = ap.parse_args(argv)
    tables = load_all(a.dir, owner_uid=owner_uid, caller="gale-services", quiet=True)
    for name in sorted(tables):
        if a.command == "check":
            print("ok %s" % name, file=out)
            continue
        print(name, file=out)
        for col, v in _columns(tables[name]):
            if col not in ("version", "service"):
                print("  %s: %s" % (col, json.dumps(v)), file=out)
    for name, why in _refused:
        print("refused %s: %s" % (name, why), file=out)
    if a.command == "check" and (_refused or not tables):
        if not tables and not _refused:
            print("no service table loaded", file=out)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
