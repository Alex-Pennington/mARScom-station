#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The channel table of record, owned by the link controller (Data link; docs/station-controller.md,
"The channel table").

  python3 -I tools/channels.py list  [dir]            each service's labels and modes (no frequency)
  python3 -I tools/channels.py check [dir]            exits 1 on any refusal or when nothing loads
  python3 -I tools/channels.py from-plan PLAN SERVICE  a service's channel file from a scan plan's
                                                       chan lines, on stdout (for the installer)
  python3 -I tools/channels.py names-plan --out PATH [dir]
                                                       the core's naming file: one chan line per USB
                                                       row, mode 0600 (a written departure, below)
  python3 -I tools/channels.py draws-install          refresh the unit from installed tables
  python3 -I tools/channels.py draws-list --out PATH|- [--services DIR] [dir]
                                                       the 857Draws unit's authorised channel list,
                                                       for draws-chanload (below), mode 0600 or stdout

names-plan is an interim, a written departure from labels only (docs/station-controller.md, "The
channel table"): the core gets dials, for naming a heard dial only, in the scan-plan form it reads
(chan DIAL_HZ LABEL SERVICE). The file stays on the station; it is never in the repo. The lasting
fix is the scanner writing the label into each word row and the core naming from that.

draws-list makes the list draws-setfreq on the 857Draws unit takes a frequency from
(the core repository's stations/draws-pi, README "The authorised channel list"): one "HZ LABEL
SERVICE" line for every row that is a USB channel of a service with a table, whose passband
that service's table allows a data key on (services.key_refusal, gale-key's own check), on a
10 Hz step (the radio's). Also include eligible ALE follow-on targets, using their role's
service policy and wire sideband. All labels must fit one field. The list permits tuning only.
Only counts are printed, never a frequency. Put it on the Pi with
  python3 -I tools/channels.py draws-install

One file per service, <service>.json, in the directory given, else $GREYBEARD_CHANNELS_DIR, else
/etc/greybeard-ale/channels. The files together are one table: label, frequency, mode and service
for every channel. The directory and every file must be owned by the trusted uid (root; tests pass
their own) and writable by no one else. A file that fails a rule is refused whole, with the reason,
and the other files still load. No message here carries a frequency: a table may hold restricted
values. No service's name is in this code.

  {"version": 1, "service": "S", "channels": [{"label": "L", "dial_hz": N, "mode": "USB"}, ...]}

A row may also carry "use" (what it is for, never a frequency) and "ant_rx"/"ant_tx" (the tuner
ports, 1 or 2). Optional booleans "ale_2g" and "ale_3g" allow link establishment (default true).
An ALE follow-on row declares both "ale_net" and "ale_role".
"""
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import services  # noqa: E402  (the same file rules, and the service name rule)

DEFAULT_DIR = "/etc/greybeard-ale/channels"
DIR_ENV = "GREYBEARD_CHANNELS_DIR"
VERSION = 1
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.+-]{0,31}$")
MODES = ("USB", "LSB", "AM", "FM", "CW")
ROW_KEYS = ("label", "dial_hz", "mode")
OPTIONAL_KEYS = ("use", "ant_rx", "ant_tx", "ale_net", "ale_role", "ale_2g", "ale_3g")
ALE_NET_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
ALE_ROLES = ("calling", "voice", "data")
ALE_DIAL_UNIT_HZ = 100  # MIL-STD-188-141B Appendix A Figure A-61
USE_RE = re.compile(r"^[ -~]{0,40}$")
FOUR_DIGITS = re.compile(r"\d{4}")  # a use is never a frequency
MATCH_HZ = 50  # the core's match: two dials closer than this are one channel


class Refused(Exception):
    """One file refused; the message never carries a frequency."""


_refused = []


def _check(obj, stem):
    if not isinstance(obj, dict):
        raise Refused("not a JSON object")
    for k in obj:
        if k not in ("version", "service", "channels"):
            raise Refused("unknown key %s" % json.dumps(k if isinstance(k, str) else "?"))
    if obj.get("version") != VERSION or isinstance(obj.get("version"), bool):
        raise Refused("version must be %d" % VERSION)
    if obj.get("service") != stem:
        raise Refused("`service` does not equal the file name")
    rows = obj.get("channels")
    if not isinstance(rows, list):
        raise Refused("channels must be a list")
    seen = set()
    for i, r in enumerate(rows, 1):
        where = "channel %d" % i
        if not isinstance(r, dict) or not set(ROW_KEYS) <= set(r) or not set(r) <= set(ROW_KEYS + OPTIONAL_KEYS):
            raise Refused("%s must have %s, and may have %s" % (where, ", ".join(ROW_KEYS), ", ".join(OPTIONAL_KEYS)))
        if not isinstance(r["label"], str) or not LABEL_RE.match(r["label"]):
            raise Refused("%s: label must be 1 to 32 of A-Za-z0-9 _.+-, starting with a letter or digit" % where)
        hz = r["dial_hz"]
        if isinstance(hz, bool) or not isinstance(hz, int) or not services.HF_HZ[0] <= hz <= services.HF_HZ[1]:
            raise Refused("%s (%s): dial_hz must be whole Hz within HF" % (where, r["label"]))
        if r["mode"] not in MODES:
            raise Refused("%s (%s): mode must be one of %s" % (where, r["label"], ", ".join(MODES)))
        if "use" in r and (not isinstance(r["use"], str) or not USE_RE.match(r["use"]) or FOUR_DIGITS.search(r["use"])):
            raise Refused("%s (%s): use must be 0 to 40 printable characters, never a frequency" % (where, r["label"]))
        for k in ("ant_rx", "ant_tx"):
            if k in r and (isinstance(r[k], bool) or r[k] not in (1, 2)):
                raise Refused("%s (%s): %s must be 1 or 2" % (where, r["label"], k))
        for flag in ("ale_2g", "ale_3g"):
            if flag in r and type(r[flag]) is not bool:
                raise Refused(f"{where}: {flag} must be true or false")
        if "ale_net" in r or "ale_role" in r:
            net, role = r.get("ale_net"), r.get("ale_role")
            if not isinstance(net, str) or not ALE_NET_RE.fullmatch(net) or role not in ALE_ROLES:
                raise Refused("%s: ALE follow-on needs ale_net and ale_role (calling, voice or data)" % where)
        if r["label"] in seen:
            raise Refused("label %s is in the file twice" % r["label"])
        seen.add(r["label"])
    return [dict(r, service=stem) for r in rows]


def check_bytes(data, stem):
    """One channel file's bytes, checked by the rules load_all applies to them (not the owner and mode
    of the file): its rows, or Refused."""
    if len(data) > services.MAX_BYTES:
        raise Refused("larger than %d bytes" % services.MAX_BYTES)
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=services._pairs,
                         parse_constant=services._no_constant)
    except (UnicodeDecodeError, ValueError, services.Refused):
        raise Refused("not a JSON object") from None
    return _check(obj, stem)


def load_all(directory=None, owner_uid=0):
    """{service: [row, ...]}; each row {label, dial_hz, mode, service}, with use, ant_rx and ant_tx
    when the file gives them. refused() lists the files
    refused, with the reason."""
    global _refused
    directory = directory or os.environ.get(DIR_ENV) or DEFAULT_DIR
    out, _refused = {}, []
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        _refused = [(directory, "directory cannot be opened: %s" % e.strerror)]
        return out
    try:
        problem = services._owner_problem(os.fstat(dir_fd), owner_uid)
        if problem:
            _refused = [(directory, "directory " + problem)]
            return out
        for entry in sorted(os.listdir(dir_fd)):
            if entry.startswith(".") or not entry.endswith(".json"):
                continue
            stem = entry[:-len(".json")]
            try:
                if not services.NAME_RE.match(stem) or stem in services.NOT_NAMES:
                    raise Refused("the file name is not a service name")
                try:
                    data = services._read(entry, dir_fd, owner_uid)
                except services.Refused as e:
                    raise Refused(str(e)) from None
                out[stem] = check_bytes(data, stem)
            except Refused as e:
                _refused.append((entry, str(e)))
    finally:
        os.close(dir_fd)
    return out


def refused():
    return list(_refused)


def by_label(tables):
    """{label: [row, ...]}: the shape gale-rx's channel table has (radio_mode.read_channel_table)."""
    out = {}
    for rows in tables.values():
        for r in rows:
            out.setdefault(r["label"], []).append(dict(r))
    return out


def follow_on(rows, table, calling_label, role, *, automatic, wire=None):
    """Eligible rows in table order, or one local match to an incoming wire offer.

    This station's channel record declares one dial and one sideband per row.
    A split offer therefore has no matching row.
    """
    if role not in ("voice", "data") or (automatic and role == "voice"):
        return []
    svc = table["service"]
    calling = [r for r in rows if r["service"] == svc and r["label"] == calling_label]
    if len(calling) != 1 or calling[0].get("ale_role") != "calling":
        return []
    net = calling[0]["ale_net"]
    traffic = [r for r in rows if r["service"] == svc and r.get("ale_net") == net
               and r.get("ale_role") in ("data", "voice")]
    dial_counts = Counter((r["dial_hz"], r["mode"]) for r in traffic)
    matches = []
    for row in traffic:
        dial, mode = row["dial_hz"], row["mode"]
        if row["ale_role"] != role or dial_counts[dial, mode] != 1:
            continue
        units, remainder = divmod(dial, ALE_DIAL_UNIT_HZ)
        # The row's sideband goes on the wire (Figure A-61); the radio tunes every claim's channel in its own
        # data mode (the table's default_mode, never a sideband), so the two are not compared.
        if remainder or mode not in ("USB", "LSB"):
            continue
        if dial == calling[0]["dial_hz"]:
            continue
        if wire is not None and wire != (units, units, mode, mode):
            continue
        if services.key_refusal(table, dial, data=role == "data", automatic=automatic) is None:
            matches.append(row)
    return [] if wire is not None and len(matches) != 1 else matches


def find(tables, service, label=None, dial_hz=None):
    """The row of service with this label (and, when given, a dial within MATCH_HZ), or None."""
    for r in tables.get(service, []):
        if label is not None and r["label"] != label:
            continue
        if dial_hz is not None and abs(r["dial_hz"] - dial_hz) >= MATCH_HZ:
            continue
        return r
    return None


def from_plan(path, service):
    """A channel file for service from a scan plan's chan lines naming it: every one USB (all
    digital traffic is upper sideband). Unlabelled ("-") lines are left out."""
    rows = []
    with open(path, encoding="utf-8") as f:
        for ln in f:
            t = ln.split()
            if len(t) >= 4 and t[0] == "chan" and t[3] == service and t[2] != "-":
                rows.append({"label": t[2], "dial_hz": int(round(float(t[1]))), "mode": "USB"})
    obj = {"version": VERSION, "service": service, "channels": rows}
    _check(obj, service)
    return obj


def names_plan(tables):
    """The core's naming lines: "chan DIAL_HZ LABEL SERVICE" for each USB row, services in name
    order, rows in file order; a label with a space is left out (the core splits on spaces).
    Returns (text, rows written, rows left out)."""
    lines, left = ["# the core's channel names, from the channel table of record (tools/channels.py names-plan)"], 0
    for s in sorted(tables):
        for r in tables[s]:
            if r["mode"] != "USB":
                continue
            if any(c.isspace() for c in r["label"]):
                left += 1
                continue
            lines.append("chan %d %s %s" % (r["dial_hz"], r["label"], s))
    return "\n".join(lines) + "\n", len(lines) - 1, left


def draws_list(tables, service_tables):
    """The 857Draws unit's authorised channel list: (text, rows written, rows left out)."""
    lines, left = ["# the 857Draws unit's authorised channels, from the channel table of record "
                   "(tools/channels.py draws-list); never edit it on the Pi"], 0
    for s in sorted(tables):
        table = service_tables.get(s)
        # Manual eligibility covers outgoing targets and includes the stricter automatic
        # data subset. The controller still checks grants and the incoming wire offer.
        targets = {target["label"]
                   for calling in tables[s] if table and calling.get("ale_role") == "calling"
                   for role in ("data", "voice")
                   for target in follow_on(tables[s], table, calling["label"], role, automatic=False)}
        for r in tables[s]:
            ordinary = (table is not None and r["mode"] == "USB"
                        and services.key_refusal(table, r["dial_hz"], data=True) is None)
            if (r["dial_hz"] % 10 or any(c.isspace() for c in r["label"])
                    or (not ordinary and r["label"] not in targets)):
                left += 1
                continue
            lines.append("%d %s %s" % (r["dial_hz"], r["label"], s))
    return "\n".join(lines) + "\n", len(lines) - 1, left


def write_private(path, text):
    """text to path, mode 0600, through a hidden temporary file beside it, fsynced and renamed."""
    d, base = os.path.split(os.path.abspath(path))
    tmp = os.path.join(d, ".%s.tmp%d" % (base, os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def draws_install(owner_uid=0):
    """Refresh the Pi only from complete, trusted station tables. Keep loader output private."""
    import subprocess
    tables = load_all(DEFAULT_DIR, owner_uid=owner_uid)
    st = services.load_all(services.DEFAULT_DIR, owner_uid=owner_uid, quiet=True)
    if refused() or services.refused() or tables.keys() - st.keys():
        print("refused: incomplete channel or service tables", file=sys.stderr)
        return 1
    text, n, _ = draws_list(tables, st)
    if not n:
        print("refused: no authorised channels", file=sys.stderr)
        return 1
    try:
        result = subprocess.run([os.path.expanduser("~/.local/bin/draws-chanload"), "-"],
                                input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=30)
        if result.returncode == 0:
            return 0
    except (OSError, subprocess.TimeoutExpired):
        pass
    print("draws-chanload failed to install the authorised channel list", file=sys.stderr)
    return 1


def main(argv=None, owner_uid=0, out=None):
    import argparse
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="gale-channels", description="The channel table of record.")
    sub = ap.add_subparsers(dest="command", required=True)
    for c in ("list", "check"):
        p = sub.add_parser(c)
        p.add_argument("dir", nargs="?")
    p = sub.add_parser("from-plan")
    p.add_argument("plan")
    p.add_argument("service")
    p = sub.add_parser("names-plan")
    p.add_argument("--out", required=True)
    p.add_argument("dir", nargs="?")
    p = sub.add_parser("draws-list")
    p.add_argument("--out", required=True)
    p.add_argument("--services")
    p.add_argument("dir", nargs="?")
    sub.add_parser("draws-install")
    a = ap.parse_args(argv)
    if a.command == "draws-install":
        return draws_install(owner_uid)
    if a.command == "draws-list":
        tables = load_all(a.dir, owner_uid=owner_uid)
        st = services.load_all(a.services, owner_uid=owner_uid, quiet=True)
        log = sys.stderr if a.out == "-" else out
        for name, why in _refused + [("service " + n, w) for n, w in services.refused()]:
            print("refused %s: %s" % (name, why), file=log)
        text, n, left = draws_list(tables, st)
        if not n:
            print("refused: no authorised channel: nothing written", file=sys.stderr)
            return 1
        if a.out == "-":
            out.write(text)
            out.flush()
        else:
            try:
                write_private(a.out, text)
            except OSError as e:
                print("not written: %s" % e.strerror, file=sys.stderr)
                return 2
        print("wrote %d authorised channel(s)%s" % (n, ", %d row(s) left out" % left if left else ""),
              file=log)
        return 1 if _refused or services.refused() else 0
    if a.command == "names-plan":
        tables = load_all(a.dir, owner_uid=owner_uid)
        for name, why in _refused:
            print("refused %s: %s" % (name, why), file=out)
        if not tables:
            print("refused: no channel table loads: nothing written", file=sys.stderr)
            return 1
        text, n, left = names_plan(tables)
        try:
            write_private(a.out, text)
        except OSError as e:
            print("not written: %s" % e.strerror, file=sys.stderr)
            return 2
        print("wrote %d channel name(s)%s" % (n, ", %d label(s) with a space left out" % left if left else ""), file=out)
        return 1 if _refused else 0
    if a.command == "from-plan":
        try:
            print(json.dumps(from_plan(a.plan, a.service), indent=1), file=out)
        except (OSError, Refused) as e:
            print("refused: %s" % e, file=sys.stderr)
            return 2
        return 0
    tables = load_all(a.dir, owner_uid=owner_uid)
    for s in sorted(tables):
        if a.command == "check":
            print("ok %s: %d channels" % (s, len(tables[s])), file=out)
        else:
            print(s, file=out)
            for r in tables[s]:
                print("  %s %s" % (r["label"], r["mode"]), file=out)
    for name, why in _refused:
        print("refused %s: %s" % (name, why), file=out)
    if a.command == "check" and (_refused or not tables):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
