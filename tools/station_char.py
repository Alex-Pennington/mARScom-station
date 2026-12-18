#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""station_char: the templated step 0 characterization of a tester station, for the engineering kiosk.

  python3 -I tools/station_char.py [--private-root DIR] new LABEL [--tester]
  python3 -I tools/station_char.py [--private-root DIR] set LABEL FIELD VALUE
  python3 -I tools/station_char.py [--private-root DIR] plan LABEL
  python3 -I tools/station_char.py [--private-root DIR] show LABEL
  python3 -I tools/station_char.py [--private-root DIR] export LABEL [--out DIR]
  python3 -I tools/station_char.py [--private-root DIR] record LABEL pc [--from FILE | --ssh]
  python3 -I tools/station_char.py [--private-root DIR] record LABEL rx --ssh
  python3 -I tools/station_char.py [--private-root DIR] record LABEL eng --ssh [--leak-from ALIAS]
  python3 -I tools/station_char.py [--private-root DIR] record LABEL scan --ssh
  python3 -I tools/station_char.py [--private-root DIR] record LABEL walk --ssh [--ptt-port P] [--audio-device D] < HZ
  python3 -I tools/station_char.py [--private-root DIR] export LABEL --public --out DIR

The template is templates/station-characterization/ in this repo: the profile schema, the checklist (each item
of the alpha onboarding roadmap mapped to the engineering kiosk choice, scripts/test-menu.sh eN, or the script
that measures it today) and the results and export schemas. A station's instance is private and lives outside
the repo: DIR/LABEL/, mode 0700, its files 0600. In the repo a station is only its anonymous label. DIR is, for
every tool (this one, tools/tester_scan.py and tools/tester_card.py, by station_root): --private-root when given;
else the testers root (--testers-root, else $GALE_TESTERS_ROOT, else ~/greybeard-testers/stations: stations/ in the
saga-only testers repo's checkout) when it holds a directory LABEL; else the private root,
~/.local/share/greybeard-ale/private/stations, which keeps our own reference stations. The tools never run git; the
testers repo's .gitignore keeps out what they write that must not be committed: card-*/ (tester_card's rendered
files, which hold the tunnel key), record-*/ (record's scratch, which can hold captures) and *.new (a write in
flight). [--testers-root DIR] goes before the command, as --private-root does.

  new     makes the instance: profile.json with every value "unknown", and results.json with one row per
          checklist item, not run. It refuses an instance that exists. --tester makes it under the testers root
          (the checkout must be there already); plain new makes it under the private root. Each refuses a label
          the other root holds, so one never hides the other.
  set     records one known fact in the profile (FIELD is dotted, e.g. receiver.kind). The whole profile is
          validated against the schema before it is written. A free-text field's value is never printed.
  plan    for each roadmap item and each of its parts: applies, not applicable, no script, blocked on an unknown
          field, or waits on the owner's precondition; and the kiosk choice with the command the menu runs for it.
          Labels only: it prints no free-text value and no call.
  show    the profile's enum fields, which free-text fields are recorded, and the results' statuses.
  export  one JSON document for the marscom.app site (export.schema.json), named CALL-YYYYMMDDTHHMMZ.json, in
          --out DIR (default the instance dir), mode 0600. It refuses to overwrite: a new run is a new file. It
          prints the path and the file's sha256. The call is in the file and its name: keep both private.
          --public writes the copy for the repo instead: named LABEL-YYYYMMDDTHHMMZ.json, with call null.
  record  fills results rows from a script's own output; nobody types a status or a value. pc runs the PC checks,
          scripts/m4_measure.sh --pc (fixed here, never read from the menu's e1 text), on this host with --out in a scratch directory inside
          the instance, and reads the step0-pc.json it writes (tools/m4_measure.py pc). The exit code gates it: 0 or
          1 only, and 1 exactly when the report's overall is FAIL; anything else records nothing. Each of the rows
          headroom, time, sound_card_clock and devices takes the script's own verdict for it: PASS is pass, FAIL is
          fail, anything else (not measured) is not run. Its results are label and value strings picked from the
          report's numbers and labels; a value that looks like a frequency, a serial or a call, or holds the
          profile's call or a private free-text field, is dropped, and the label of each drop is printed. The date
          is the run's UTC date (the report's when_utc); the script is the kiosk choice and its command; the commit
          is this checkout's. The scratch directory is removed. --from FILE reads a step0-pc.json that a run of e1
          wrote on another host instead of running it here: with no exit code, the report's overall must follow its
          rows (FAIL exactly when a row fails), and the commit is "unknown", as the file does not carry it.
          --ssh runs e1 on a tester station over plain ssh instead, from this host (saga): the station is the
          profile's access.ssh_host, a Host alias in this host's own ssh config (the jump over the tester VPN is
          that entry's business; no address is in the repo or the instance). It makes a private scratch dir in the
          station's home with mktemp, copies e1's script and the tools it imports there with scp, runs e1 there with
          --out in that scratch, copies step0-pc.json back with scp into a scratch dir inside the instance, and
          records it as a run here (the same exit code gate; the commit is this checkout's, the files it copied).
          The station's scratch is removed with ssh afterwards, whatever happened. Every ssh and scp runs with
          BatchMode=yes, as the station's own user: nothing runs as root, and e1 keys nothing.
          rx --ssh measures a receive-only station's RTL-SDR (receiver.kind rtl-sdr) with the stock rtl-sdr tools
          on the station and the analysis here: devices (its SDR part) by rtl_test -t, which gives the tuner, and
          from it the HF path: an RTL-SDR Blog V4 tunes HF itself, an R820T (a V3) needs rtl_sdr's Q-branch direct
          sampling (osmocom 2.0.x's bare -D, which is mode 2, or -D 2 where rtl_sdr -h shows a mode value), any other
          has none, and then nothing is captured.
          sdr_overload by one short rtl_sdr capture at a fixed HF frequency: the share of samples at the rail, u8
          0 or 255, against RX_FULL_SCALE_MAX. time (its WWV part) by a short capture at each of WWV's three lower
          carriers, named low, mid and high: the carrier to noise, and the second ticks; heard on one or more
          passes, heard on none is not run ("no WWV heard": propagation is no fault of the station). Heard, the
          band with the best carrier to noise then gives the time code: rtl_fm's AM audio for RX_CODE_S, the
          station's UTC clock read just before and after it, decoded on the station by tools/wwv_timecode.py (copied
          there by scp, standard library only; NIST SP 250-67's 100 Hz code): the decoded UTC minute, DUT1, the DST
          and leap second bits, and the station's clock minus WWV with its uncertainty. That part passes when a frame
          decodes, its minute is the station's and the difference is within the uncertainty plus RX_CODE_MARGIN_MS,
          fails when the clock is further out, and is not run, with the reason, when no whole frame decodes. The
          captures go to a mktemp scratch in the station's home; the rtl_sdr ones come back by scp into a scratch
          inside the instance and are analysed and deleted there, the time code's audio stays on the station and only
          the decoder's JSON comes back; the station's scratch is removed with ssh whatever happened. An ssh or scp
          failure, or a decoder that fails, records nothing. rx and e1 share devices and time: each run keeps the other's part of the row, results and
          script, beside a verdict result per part, and the row fails when a part fails, else passes when a part
          passes (a part not run measured nothing), else is not run.
          eng --ssh records a reference station (one the engineering kiosk runs on) from the kiosk's own run records,
          read over one ssh at the profile's access.ssh_host, writing nothing there: every job dir's result.json
          under ~/greybeard-ale/local/eng/<UTC>/ (with its iq_leak.json and step0-pc.json), the lines of
          step0_keyed's results files (~/.local/share/greybeard-ale/step0/*.jsonl) and the checkout's reflog. A run
          is a record with a choice, a status and a time; a record without them is skipped and counted. Each choice's
          latest run fills the rows the checklist maps the choice to (e1 its four PC rows from its step0-pc.json, as
          record pc reads one): ok is pass, red is fail, refused is refused; a row of two choices fails when one
          fails, else passes when one passes. Its results are each choice's status, figures and offsets from the
          record, and the reason of a run that did not pass, through the same screen as pc; its date is the run's,
          its script the kiosk choice and its command, its commit the station checkout's HEAD at the run's time
          (from the reflog; unknown before it). A row it fills is replaced whole. --leak-from ALIAS also reads the
          station whose SDR recorded this one's e15 leak (#133, tools/eng_pair.py): there, only the e15 leak
          records, which stand for e8's part of tx_bandpass. On the recording station itself they are skipped. A
          station that keyed and recorded e15 on its own SDR ("e15 own leak") keeps that record as its own run, and
          needs no --leak-from.
          scan --ssh runs ale-scan on a receive-only station's RTL-SDR (receiver.kind rtl-sdr) for SCAN_SECONDS (10
          minutes), unprivileged, as the station's ssh user: uname -m selects ale-scan from GALE_PI_OUT
          (default .t/pi-scan) or GALE_X86_OUT (default .t/x86-scan). The matching binary,
          plans/amateur/hfn-rtlsdr and tools/scan_summary.py go by scp to a mktemp
          scratch in the station's home; ale-scan --source rtlsdr runs there under scan_summary.py, which reads its
          words through a pipe and writes only counts; that summary.json alone comes back by scp, and the scratch is
          removed with ssh whatever happened. Its results: words, frames and stations heard (stations as a count,
          never a call), the channels with a word, the SINAD spread, the RTL-SDR's HF path, samples at the rail per
          million, visits its gain rule stepped down on, timeline breaks, ale-scan's CPU and the load. They fill the checklist
          row ale_scan (Alex, 2026-12-05), whole, and the export carries it like any other. An older results.json
          may hold the same scan under extras.ale_scan: it is left as it is, shown by show, and not exported. pass: ale-scan ran its time to the end; fail: it did not (with its last line, digits masked).
          walk --ssh is the radio walk of a tester station (issue #169), which has no take-over: tools/radio_walk.py,
          the tools it imports and the radio's data file (radio.data_file) go by scp to a mktemp scratch in the
          station's home, the walk runs there with its job on stdin, and the scratch is removed with ssh whatever
          happened. The caller gives two different HF frequencies in Hz on stdin; none is printed or recorded. The
          job carries them, cat.port, ptt.port (--ptt-port overrides), ptt.method and sound_card.device
          (--audio-device overrides), and e9's tone. Before any ssh: the checklist's radio_cat and keyed conditions
          apply to the profile, the second frequency (the one keyed) is inside the Step 0 service table's segments
          (plans/services, services.key_refusal). On the station:
          identify, DIG set and read back on both frequencies, a key into the dummy load on the second, and the
          saved dial restored, always (tools/radio_walk.py). It fills radio_identify (identify, DIG, restore) and,
          when the key ran, ptt. Its exit code is the walk's: 0 passed, 1 a step failed, 5 PTT off not confirmed;
          2 refused, nothing recorded.
          A radio whose family is set-only (radio_drivers.is_set_only: icom-pcr), or a station with ptt.method
          none, walks receive-only (issue #172): nothing keys, so only the checklist's radio_cat conditions apply,
          and the job carries cat.port, sound_card.device (--audio-device overrides), the two frequencies and the
          measure's sizes. The station's ale-rx (GALE_PI_OUT or GALE_X86_OUT, by uname -m) goes into the scratch
          beside the walk. On the station: identify, set on both frequencies, a short recording decoded by ale-rx,
          the CAT and audio settle times, the route's scan step, and restore (for a set-only radio "not run:
          set-only, no saved dial"). It fills radio_identify alone, pass on the walk's exit 0, with each step's
          values; the words decoded are a count, never a pass condition.
          rx and scan need the dongle: before they open it, they stop the station's long-running scanner
          (tools/tester_scan.py stop) when one runs, and start it again afterwards, whatever happened; the output
          says both. A scanner that cannot be stopped refuses the run, with nothing recorded.

It reads the template, the menu and the private instance, and writes only the instance (or --out). record runs the
measuring script on this host, which must be the station measured, or with --ssh on the station over ssh (record
eng only reads there); nothing else reaches a station. Exit: 0 done; 2 refused or bad use; record walk: the walk's
code (1 a step failed, 5 PTT off not confirmed).
"""
import argparse
import ast
import contextlib
import datetime
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(REPO, "templates", "station-characterization")
MENU = os.path.join(REPO, "scripts", "test-menu.sh")
ENG_DIRECT = os.path.join(REPO, "tools", "eng_direct.py")
RADIOS_DIR = os.path.join(REPO, "plans", "radios")
PRIVATE_ROOT = os.path.expanduser("~/.local/share/greybeard-ale/private/stations")
# The testers' own stations: stations/ in the saga-only testers repo's checkout. The tools never run git there.
TESTERS_ROOT = os.path.expanduser("~/greybeard-testers/stations")
TESTERS_ENV = "GALE_TESTERS_ROOT"
LABEL_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
UNKNOWN = "unknown"
EXPORT_SCHEMA_VERSION = 1

# part outcomes, strongest first: the part's status is the strongest of its conditions'
ORDER = ("n/a", "no-script", "blocked", "waits", "applies")


class Refused(Exception):
    pass


# ---------------------------------------------------------------- the template

def load_json(path):
    with open(path) as f:
        return json.load(f)


def read_menu():
    with open(MENU) as f:
        return f.read()


def template(name):
    return load_json(os.path.join(TEMPLATE, name))


def validate(doc, schema, root=None, path="$"):
    """Errors of doc against schema, a JSON Schema subset: type (with null), const, enum, pattern, properties,
    required, additionalProperties (false or a schema), items, minItems and local $ref. Stdlib only."""
    root = root if root is not None else schema
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            return [f"{path}: unsupported $ref {ref}"]
        node = root
        for k in ref[2:].split("/"):
            node = node[k]
        return validate(doc, node, root, path)
    errs = []
    types = schema.get("type")
    if types is not None:
        types = [types] if isinstance(types, str) else types
        pytypes = {"object": dict, "array": list, "string": str, "null": type(None), "boolean": bool,
                   "integer": int, "number": (int, float)}
        if not any(isinstance(doc, pytypes[t]) for t in types):
            return [f"{path}: not {' or '.join(types)}"]
    if "const" in schema and doc != schema["const"]:
        errs.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and doc not in schema["enum"]:
        errs.append(f"{path}: not one of {', '.join(map(str, schema['enum']))}")
    if "pattern" in schema and isinstance(doc, str) and not re.search(schema["pattern"], doc):
        errs.append(f"{path}: does not match {schema['pattern']}")
    if isinstance(doc, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in doc:
                errs.append(f"{path}: {k} missing")
        extra = schema.get("additionalProperties", True)
        for k, v in doc.items():
            if k in props:
                errs += validate(v, props[k], root, f"{path}.{k}")
            elif extra is False:
                errs.append(f"{path}: {k} is not a field")
            elif isinstance(extra, dict):
                errs += validate(v, extra, root, f"{path}.{k}")
    if isinstance(doc, list):
        if len(doc) < schema.get("minItems", 0):
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "items" in schema:
            for i, v in enumerate(doc):
                errs += validate(v, schema["items"], root, f"{path}[{i}]")
    return errs


def field_schemas(schema, prefix=""):
    """{dotted field: its schema} for every leaf of the profile schema."""
    out = {}
    for k, s in schema.get("properties", {}).items():
        name = prefix + k
        if s.get("type") == "object":
            out.update(field_schemas(s, name + "."))
        else:
            out[name] = s
    return out


def blank_profile(schema, label):
    def fill(s):
        if s.get("type") == "object":
            return {k: fill(v) for k, v in s["properties"].items()}
        return UNKNOWN
    p = fill(schema)
    p["schema_version"] = schema["properties"]["schema_version"]["const"]
    p["label"] = label
    return p


def get(profile, field):
    node = profile
    for k in field.split("."):
        node = node[k]
    return node


def get_known(profile, field):
    """get, or "unknown" for a field of an optional group the profile does not hold (access: an instance made
    before it was in the schema)."""
    try:
        return get(profile, field)
    except KeyError:
        return UNKNOWN


def cpu_family(profile):
    """x86, arm, other or unknown: from pc.arch when known, else from pc.kind."""
    arch, kind = profile["pc"]["arch"], profile["pc"]["kind"]
    by_arch = {"x86_64": "x86", "aarch64": "arm", "armv7l": "arm", "other": "other"}
    if arch in by_arch:
        return by_arch[arch]
    return {"x86-pc": "x86", "raspberry-pi": "arm", "other-arm": "arm"}.get(kind, UNKNOWN)


def value_of(profile, field):
    if field == "pc.cpu_family":
        return cpu_family(profile)
    return get_known(profile, field)


def check_profile(profile, schema=None):
    """Schema errors, and a data file whose family the profile names otherwise."""
    errs = validate(profile, schema or template("profile.schema.json"))
    if errs:
        return errs
    df, fam = profile["radio"]["data_file"], profile["radio"]["family"]
    if df not in (UNKNOWN, "none") and fam != UNKNOWN:
        real = load_json(os.path.join(RADIOS_DIR, df)).get("family")
        if real != fam:
            errs.append(f"$.radio.family: {df} is family {real}, not {fam}")
    return errs


# ---------------------------------------------------------------- the menu

def eng_direct_choices(source=None):
    """{eN: the command tools/eng_direct.py runs for it}, read from eng_direct's own source (its CHOICES table and
    each choice's function) without importing it. A choice whose function is one run_tool(...) call is the tool it
    runs, its argv as written there (py("x.py", ...) is python3 -I tools/x.py ...; os.path.join(REPO, ...) is the
    path under the repo; a conditional argument is left out). Any other choice is measured by eng_direct itself:
    python3 -I tools/eng_direct.py eN."""
    if source is None:
        with open(ENG_DIRECT) as f:
            source = f.read()
    tree = ast.parse(source)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    table = {}
    for n in tree.body:
        if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CHOICES" for t in n.targets)
                and isinstance(n.value, ast.Dict)):
            for k, v in zip(n.value.keys, n.value.values):
                if isinstance(k, ast.Constant) and isinstance(v, ast.Name):
                    table[k.value] = v.id

    def word(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join"
                and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == "REPO"):
            parts = [word(a) for a in node.args[1:]]
            return "/".join(parts) if parts and None not in parts else None
        return None

    def argv(node):
        if isinstance(node, ast.List):
            ws = [word(e) for e in node.elts if not isinstance(e, ast.Starred)]
            return ws if ws and None not in ws else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "py":
            ws = [word(e) for e in node.args if not isinstance(e, ast.Starred)]
            return ["python3", "-I", "tools/" + ws[0], *ws[1:]] if ws and None not in ws else None
        return None

    out = {}
    for choice, fname in table.items():
        cmd = None
        fn = funcs.get(fname)
        body = [b for b in (fn.body if fn else []) if not (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant))]
        if (len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call)
                and isinstance(body[0].value.func, ast.Name) and body[0].value.func.id == "run_tool"
                and len(body[0].value.args) == 2):
            cmd = argv(body[0].value.args[1])
        out[choice] = " ".join(cmd) if cmd else f"python3 -I tools/eng_direct.py {choice}"
    return out


def menu_choices(text=None, direct=None):
    """{eN: the command the engineering kiosk runs}, read from scripts/test-menu.sh's c_eng. A choice the menu runs
    through eng_direct (or eng_direct_keyed) is resolved to the command tools/eng_direct.py runs for it."""
    text = read_menu() if text is None else text
    out = {}
    for m in re.finditer(r'^\s*(e\d+)\) (?:printf .*\| )?eng_(?:run|keyed) "\$st" (?:\S+ )?"([^"]+)" "([^"]+)"',
                         text, re.M):
        out[m.group(1)] = re.sub(r"\$\w+", "", m.group(3)).strip()  # the menu's own shell variables
    found = list(re.finditer(r'^\s*(e\d+)\) eng_direct(?:_keyed)? "\$st" "[^"]+" "?(e\d+)', text, re.M))
    if found:
        direct = eng_direct_choices() if direct is None else direct
        for m in found:
            if m.group(1) == m.group(2) and m.group(2) in direct:
                out[m.group(1)] = direct[m.group(2)]
    return out


def menu_stations(text=None):
    """The stations the engineering kiosk names (eng_station)."""
    text = read_menu() if text is None else text
    m = re.search(r"^eng_station\(\) \{(.*)\}$", text, re.M)
    return re.findall(r"echo (\w+)", m.group(1)) if m else []


# ---------------------------------------------------------------- the plan

def eval_condition(cond, profile):
    """(outcome, reason) of one condition."""
    field = cond["field"]
    v = value_of(profile, field)
    if v == UNKNOWN:
        return "blocked", f"{field} unknown"
    if v in cond.get("na", []):
        return "n/a", cond.get("na_why") or f"{field} {v}"
    if "in" in cond and v not in cond["in"]:
        return cond.get("else", "no-script"), f"{field} {v}: {cond.get('why', 'not supported')}"
    return "applies", None


def eval_part(part, profile, checklist):
    conds = []
    for name in part.get("use", []):
        conds += checklist["conditions"][name]
    conds += part.get("requires", [])
    found = [eval_condition(c, profile) for c in conds]
    if part.get("no_script"):
        found.append(("no-script", part["no_script"]))
    status = min((o for o, _ in found), key=ORDER.index, default="applies")
    reasons = []
    for o, r in found:
        if o == status and r and r not in reasons:
            reasons.append(r)
    if status in ("blocked", "waits"):  # what else stands in the way once the unknowns are known
        for o, r in found:
            if o in ("blocked", "waits") and r and r not in reasons:
                reasons.append(r)
    return status, reasons


def item_status(parts):
    statuses = [s for s, _ in parts]
    if all(s == "n/a" for s in statuses):
        return "n/a"
    if "applies" in statuses:
        return "applies" if all(s in ("applies", "n/a") for s in statuses) else "applies in part"
    return min((s for s in statuses if s != "n/a"), key=ORDER.index)


def profile_parts(item, profile):
    """The item's parts for this profile: a part whose only does not hold is left out, and a part's instead stands in
    its place when its field holds one of its values."""
    out = []
    for p in item["parts"]:
        only = p.get("only")
        if only and value_of(profile, only["field"]) not in only["in"]:
            continue
        for alt in p.get("instead", []):
            if value_of(profile, alt["field"]) in alt["in"]:
                p = alt["part"]
                break
        out.append(p)
    return out


def plan(profile, checklist=None, menu=None):
    """[(item, item status, [(part, status, reasons)])]"""
    checklist = checklist or template("checklist.json")
    out = []
    for it in checklist["items"]:
        parts = [(p, *eval_part(p, profile, checklist)) for p in profile_parts(it, profile)]
        out.append((it, item_status([(s, r) for _, s, r in parts]), parts))
    return out


def route(part, choices):
    if part.get("choice"):
        cmd = choices.get(part["choice"])
        return f"{part['choice']} ({cmd})" if cmd else f"{part['choice']} (NOT IN THE MENU)"
    if part.get("script"):
        return f"no kiosk choice; {part['script']}"
    return "no script"


def plan_lines(profile, checklist=None, menu_text=None):
    checklist = checklist or template("checklist.json")
    text = read_menu() if menu_text is None else menu_text
    choices, stations = menu_choices(text), menu_stations(text)
    label = profile["label"]
    lines = [f"plan for {label} (approval {profile['approval']['state']}, grant {profile['grant']['status']})",
             f"the engineering kiosk (scripts/test-menu.sh) runs on {', '.join(stations) or 'no station'}"
             + ("" if label in stations else f"; {label} is not one of them, so no choice reaches it yet")]
    group = None
    for it, st, parts in plan(profile, checklist):
        if it["group"] != group:
            group = it["group"]
            lines.append(f"== {checklist['groups'][group]}")
        lines.append(f"{it['id']}: {st} - {it['title']}")
        for p, s, reasons in parts:
            lines.append(f"  [{s}] {p['name']}: {route(p, choices)}")
            for r in reasons:
                lines.append(f"      {r}")
    return lines


# ---------------------------------------------------------------- the instance

def instance_dir(root, label):
    if not LABEL_RE.match(label or ""):
        raise Refused(f"the label must match {LABEL_RE.pattern}")
    return os.path.join(root, label)


def testers_root(option=None):
    """The testers root: --testers-root, else $GALE_TESTERS_ROOT, else ~/greybeard-testers/stations."""
    return option or os.environ.get(TESTERS_ENV) or TESTERS_ROOT


def station_root(label, private_root=None, testers=None, new=False, tester=False):
    """The root a station's instance lives under, for every tool (station_char, tester_scan, tester_card):
      - an explicit --private-root wins, whatever the label;
      - new --tester: the testers root (refused when the private root holds the label: it would hide that one);
      - plain new: the private root (refused when the testers root holds the label: this one would be hidden);
      - else the testers root when TESTERS/LABEL is a directory, else the private root.
    private_root and testers are the options as given (None when absent)."""
    instance_dir(PRIVATE_ROOT, label)  # the label is checked before any path is made of it
    if private_root is not None:
        if tester:
            raise Refused("--tester and --private-root name two places; give one")
        return private_root
    troot = testers_root(testers)
    in_testers = os.path.isdir(os.path.join(troot, label))
    in_private = os.path.isdir(os.path.join(PRIVATE_ROOT, label))
    if new and tester:
        if in_private:
            raise Refused(f"{label} is a station under the private root; a tester station of that label would hide it")
        return troot
    if new:
        if in_testers:
            raise Refused(f"{label} is a tester station under the testers root; a private one would be hidden by it")
        return PRIVATE_ROOT
    return troot if in_testers else PRIVATE_ROOT


def write_private(path, doc, exclusive=False):
    """doc as JSON at path, mode 0600. exclusive: refuse an existing file; else replace it atomically."""
    data = (json.dumps(doc, indent=1) + "\n").encode()
    if exclusive:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return data
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return data


def load_instance(root, label):
    d = instance_dir(root, label)
    try:
        profile = load_json(os.path.join(d, "profile.json"))
        results = load_json(os.path.join(d, "results.json"))
    except FileNotFoundError:
        raise Refused(f"no instance {label}; make it with: new {label}")
    errs = check_profile(profile) + validate(results, template("results.schema.json"))
    if errs:
        raise Refused(f"{label}'s instance does not validate: " + "; ".join(errs))
    return d, profile, results


def cmd_new(root, label, out=print, tester=False):
    """tester: root is the testers root, stations/ in the testers repo's checkout, which must be there already (the
    tools never make a checkout or run git); stations/ itself is made 0700 when missing."""
    d = instance_dir(root, label)
    if tester:
        parent = os.path.dirname(os.path.abspath(root))
        if not os.path.isdir(parent):
            raise Refused(f"no testers checkout at {parent}; clone the testers repo there first")
    elif root == PRIVATE_ROOT:
        os.makedirs(os.path.dirname(root), mode=0o700, exist_ok=True)
    os.makedirs(root, mode=0o700, exist_ok=True)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        raise Refused(f"{label} exists; nothing was overwritten")
    os.chmod(d, 0o700)
    schema = template("profile.schema.json")
    profile = blank_profile(schema, label)
    results = {"schema_version": 1, "label": label,
               "rows": {it["id"]: {"status": "not run", "results": [], "date": None, "script": None, "commit": None}
                        for it in template("checklist.json")["items"]}}
    errs = check_profile(profile, schema) + validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the template does not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "profile.json"), profile, exclusive=True)
    write_private(os.path.join(d, "results.json"), results, exclusive=True)
    out(f"{label}: instance made, every value unknown, every item not run")


def cmd_set(root, label, field, value, out=print):
    d, profile, _ = load_instance(root, label)
    fields = field_schemas(template("profile.schema.json"))
    if field not in fields or field in ("schema_version", "label"):
        raise Refused(f"no field {field}; fields: {', '.join(f for f in fields if f not in ('schema_version', 'label'))}")
    node = profile
    keys = field.split(".")
    for k in keys[:-1]:
        node = node.setdefault(k, {})  # an optional group (access) the instance does not hold yet
    node[keys[-1]] = value
    errs = check_profile(profile)
    if errs:
        raise Refused("; ".join(errs))  # the errors name the field and the rule, never the value
    write_private(os.path.join(d, "profile.json"), profile)
    shown = value if "enum" in fields[field] else ("unknown" if value == UNKNOWN else "recorded")
    out(f"{label}: {field} {shown}")


def cmd_plan(root, label, out=print):
    _, profile, _ = load_instance(root, label)
    for line in plan_lines(profile):
        out(line)


def cmd_show(root, label, out=print):
    _, profile, results = load_instance(root, label)
    fields = field_schemas(template("profile.schema.json"))
    out(f"{label}")
    for f, s in fields.items():
        if f in ("schema_version", "label"):
            continue
        v = get_known(profile, f)
        out(f"  {f}: {v if 'enum' in s or v == UNKNOWN else 'recorded'}")
    counts = {}
    for row in results["rows"].values():
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    out("results: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())))
    for name, row in sorted(results.get("extras", {}).items()):
        out(f"extra {name}: {row['status']} (not exported)")


# ---------------------------------------------------------------- the export

def repo_commit(paths=("templates/station-characterization", "tools/station_char.py")):
    """The commit the template and this tool (or paths) are read at, +dirty when one differs from it."""
    try:
        sha = subprocess.run(["git", "-C", REPO, "rev-parse", "--short=12", "HEAD"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", REPO, "status", "--porcelain", "--", *paths],
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN
    return (sha + ("+dirty" if dirty else "")) if sha else UNKNOWN


EXPORT_STATUS = {"n/a": "not applicable", "no-script": "blocked", "blocked": "blocked", "waits": "blocked"}
# who a blocked row waits on: the station, for a profile fact still unknown; us, for a script that does not exist
# yet (no-script, the power-management primitive among them). Any other status waits on nobody: null.
WAITS_ON = {"blocked": "station", "no-script": "us"}


def export_doc(profile, results, now, commit, checklist=None, menu_text=None, public=False):
    """The export (export.schema.json). public: the copy for the repo, with no call (null)."""
    checklist = checklist or template("checklist.json")
    text = read_menu() if menu_text is None else menu_text
    choices = menu_choices(text)
    rows = []
    for it, st, parts in plan(profile, checklist):
        rec = results["rows"].get(it["id"]) or {"status": "not run", "results": [], "date": None, "script": None,
                                                "commit": None}
        reason = waits_on = None
        if rec["status"] in ("pass", "fail"):
            status = rec["status"]
        elif st in ("applies", "applies in part"):
            status = "not run"
        else:
            status = EXPORT_STATUS[st]
            reason = "; ".join(f"{p['name']}: {', '.join(r)}" for p, s, r in parts if s != "applies" and r)
            waits_on = WAITS_ON.get(st)
        script = rec["script"] or ("; ".join(route(p, choices) for p, s, _ in parts if s == "applies") or None)
        rows.append({"id": it["id"], "title": it["title"], "group": checklist["groups"][it["group"]],
                     "status": status, "reason": reason, "waits_on": waits_on, "results": rec["results"],
                     "date": rec["date"], "script": script, "commit": rec["commit"]})
    return {"schema_version": EXPORT_SCHEMA_VERSION, "generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "template_version": commit, "label": profile["label"], "call": None if public else profile["call"],
            "approval_state": profile["approval"]["state"], "grant": dict(profile["grant"]), "rows": rows}


def export_name(call, now):
    return f"{call}-{now.strftime('%Y%m%dT%H%MZ')}.json"


def cmd_export(root, label, out_dir=None, out=print, now=None, commit=None, public=False):
    """public: the repo's copy, named LABEL-YYYYMMDDTHHMMZ.json, with call null; else the private one, named by the
    call."""
    d, profile, results = load_instance(root, label)
    if profile["call"] == UNKNOWN and not public:
        raise Refused(f"{label}'s call is unknown: the export is named by it; record it with set {label} call")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    doc = export_doc(profile, results, now, commit or repo_commit(), public=public)
    errs = validate(doc, template("export.schema.json"))
    if errs:
        raise Refused("the export does not validate: " + "; ".join(errs))
    target = out_dir or d
    if not os.path.isdir(target):
        raise Refused(f"--out {target} is not a directory")
    path = os.path.join(target, export_name(label if public else profile["call"], now))
    try:
        data = write_private(path, doc, exclusive=True)
    except FileExistsError:
        raise Refused(f"{path} exists; a new run is a new file, nothing was overwritten")
    out(path)
    out(f"sha256 {hashlib.sha256(data).hexdigest()}")
    return path


# ---------------------------------------------------------------- record

PC_CHOICE = "e1"
# The PC checks record pc runs, here or copied to a tester station with --ssh: the command the station runs, as it
# ships to the tester. Not read from the menu's e1 text, which runs it inside the take-over (tools/eng_direct.py e1)
# and may change without it.
PC_COMMAND = "scripts/m4_measure.sh --pc"
PC_SCRIPTS = ("scripts/m4_measure.sh", "tools/m4_measure.py", "tools/health_sample.py", "tools/rtp_send.py",
              "tools/gps_pps.py", "tools/sound_card_ppm.py", "tools/station_devices.py", "tools/station_char.py")
RECORD_TIMEOUT_S = 3600   # the sound card's measurement alone is 600 s by default

# what a result may never carry (results.schema.json: offsets and labels only)
UNSAFE = (
    ("a frequency", re.compile(r"\d\s*[kMG]?Hz\b|\b\d{7,}\b", re.I)),
    ("a serial", re.compile(r"\b(?=[0-9A-Za-z]*\d)(?=[0-9A-Za-z]*[A-Za-z])[0-9A-Za-z]{8,}\b")),
    ("a call", re.compile(r"\b[A-Z]{1,2}\d{1,4}[A-Z]{1,4}\b", re.I)),
)
PRIVATE_TEXT = ("call", "cat.port", "ptt.port", "sound_card.device", "radio.make", "radio.model", "antenna.kind",
                "access.ssh_host", "scan.extra_qrg_file", "scan.extra_qrg_groups")


def unsafe(text, profile):
    """Why text may not be a result (a frequency, a serial, a call, a private profile value), or None."""
    for why, rx in UNSAFE:
        if rx.search(text):
            return why
    for f in PRIVATE_TEXT:
        v = get_known(profile, f)
        if isinstance(v, str) and v != UNKNOWN and len(v) >= 3 and v.lower() in text.lower():
            return "a private profile value"
    return None


def num(v):
    """A number as a result string, in a form marscom.app's aggregation check clears (alphaapp/check.py's
    frequency shapes): a float keeps at most two decimals, and none from 1000 up, so no value reads as a bare
    MHz with three places or a bare kHz with decimals."""
    if isinstance(v, float):
        return str(int(round(v))) if abs(v) >= 1000 else f"{round(v, 2):g}"
    return str(v)


def pairs(row, fields):
    """[(label, value)] of the row's fields that are there and not None."""
    return [(label, num(row[k])) for k, label in fields if row.get(k) is not None]


def verdict(statuses):
    """A results status from the script's own row statuses: any FAIL fails; all PASS (or SKIP: nothing to
    measure) passes; else not run."""
    if "FAIL" in statuses:
        return "fail"
    if all(s in ("PASS", "SKIP") for s in statuses) and "PASS" in statuses:
        return "pass"
    return "not run"


def why_pair(row):
    return [] if row.get("status") == "PASS" else [("why", str(row.get("why", "")))]


def map_headroom(rows):
    """health_sample's idle baseline, and where the report has them (m4_measure.py pc since the ARM rows) the
    platform, the temperature now, a Raspberry Pi's throttling and free space. Any of them failing fails."""
    r = rows["headroom"]
    out = pairs(r, (("samples", "samples in the last hour"), ("ncpu", "CPUs"), ("cpu_mean", "CPUs busy, mean"),
                    ("cpu_peak", "CPUs busy, peak"), ("pkg_temp_max", "package temperature max, C")))
    mem = r.get("mem") or {}
    out += pairs(mem, (("used_mib", "memory used, MiB"), ("total_mib", "memory total, MiB")))
    out = [("idle baseline", r["status"])] + out + why_pair(r)
    statuses = [r["status"]]
    extra = (("platform", (("cpu_model", "CPU"), ("board", "board"), ("arch", "architecture"),
                           ("logical_cpus", "logical CPUs"), ("max_ghz", "CPU max clock, GHz"))),
             ("temperature", (("temp_c", "temperature now, C"),)),
             ("throttling", (("throttled", "throttling flags"),)),
             ("storage", (("root_free_gib", "root free, GiB"), ("root_total_gib", "root total, GiB"),
                          ("store", "data store"), ("store_free_gib", "data store free, GiB"),
                          ("store_total_gib", "data store total, GiB"))))
    for k, fields in extra:
        x = rows.get(k)
        if x is None:
            continue
        if x["status"] != "SKIP":
            statuses.append(x["status"])
        out += pairs(x, fields)
        if x["status"] not in ("PASS", "SKIP"):
            out.append((f"{k} why", str(x.get("why", ""))))
    return verdict(statuses), out


def map_time(rows):
    t, g = rows["time"], rows["gps_pps"]
    out = [("clock synchronized", "yes" if t["status"] == "PASS" else "no"),
           ("GPS time", "none fitted" if g["status"] == "SKIP" else g["status"])]
    out += pairs(g, (("timing", "GPS timing"), ("head_time", "radio head time source"), ("sats", "satellites"),
                     ("host_minus_utc_ms", "host minus UTC, ms"), ("uncertainty_ms", "uncertainty, ms"),
                     ("host_minus_nmea_ms", "host minus NMEA, ms"), ("nmea_std_ms", "NMEA scatter std, ms"),
                     ("host_offset_us", "host offset from the radio head, us")))
    out += [("clock why", t["why"])] if t["status"] != "PASS" else []
    out += [("GPS why", g["why"])] if g["status"] not in ("PASS", "SKIP") else []
    return verdict([t["status"], g["status"]]), out


def map_sound_card(rows):
    r = rows["sound_card"]
    ppm = [("rate error, ppm", f"{r['ppm']:+.2f}")] if isinstance(r.get("ppm"), (int, float)) else []
    out = ppm + pairs(r, (("se_ppm", "standard error, ppm"), ("blocks", "clean blocks"), ("runs", "runs"),
                          ("seconds", "seconds heard"), ("max_ppm", "limit, ppm")))
    return verdict([r["status"]]), out + why_pair(r)


def map_devices(rows):
    r = rows["devices"]
    out = [(label, "present" if ok else "missing") for label, ok in (r.get("devices") or {}).items()]
    out += pairs(r, (("baseline", "baseline"),))
    return verdict([r["status"]]), out + why_pair(r)


PC_MAP = (("headroom", map_headroom), ("time", map_time), ("sound_card_clock", map_sound_card),
          ("devices", map_devices))


def run_script(argv, cwd):
    """Runs a measuring script on this host; its exit code. Its output is not printed: it names the host."""
    return subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=RECORD_TIMEOUT_S).returncode


def pc_command():
    """The PC checks' command (PC_COMMAND) and its argv in this checkout."""
    argv = shlex.split(PC_COMMAND)
    if not os.path.isfile(os.path.join(REPO, argv[0])):
        raise Refused(f"{argv[0]} is not in this checkout; nothing was recorded")
    return PC_COMMAND, [os.path.join(REPO, argv[0]), *argv[1:]]


def follows(statuses):
    """The overall a set of row statuses gives, as tools/m4_measure.py pc_summarise judges it."""
    return "FAIL" if "FAIL" in statuses else "INCOMPLETE" if any(x != "PASS" for x in statuses) else "PASS"


def map_pc_report(rep, rc, source):
    """[(item, status, [(label, value)])] from a step0-pc.json (tools/m4_measure.py pc). rc is the run's exit code,
    or None when the report was read from a file (then the report's overall stands for it). Refused, naming source,
    when the report is unreadable or disagrees with itself or with rc."""
    try:
        rows, overall = rep["rows"], rep["overall"]
        statuses = [r["status"] for r in rows.values()]
    except (KeyError, TypeError, AttributeError):
        raise Refused(f"{source} is not a step0-pc.json; nothing was recorded")
    if overall != follows(statuses):
        raise Refused(f"{source}: its overall {overall} does not follow its rows; nothing was recorded")
    if rc is not None and (rc == 1) != (overall == "FAIL"):
        raise Refused(f"{source} exited {rc} and its report says {overall}; nothing was recorded")
    mapped = []
    for item, fn in PC_MAP:
        try:
            status, found = fn(rows)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Refused(f"{source}'s report has no readable {item} row; nothing was recorded")
        mapped.append((item, status, found))
    return mapped


def run_date(rep, now):
    """The UTC date of the run: the report's own when_utc, else now."""
    w = rep.get("when_utc") if isinstance(rep, dict) else None
    if isinstance(w, str) and re.match(r"^\d{4}-\d{2}-\d{2}T", w):
        return w[:10]
    return now.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- e1 on a tester station, over ssh

SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30")  # test-menu.sh's SSH
SSH_HOST_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")  # profile.schema.json access.ssh_host: an alias, not an address
REMOTE_SCRATCH_RE = re.compile(r"^/[A-Za-z0-9._/-]+/gale-e1\.[A-Za-z0-9]{6,}$")  # mktemp's path, nothing to quote
SSH_STEP_TIMEOUT_S = 120
REMOTE_MAKE = 'd=$(mktemp -d "$HOME/gale-e1.XXXXXX") && mkdir "$d/scripts" "$d/tools" "$d/out" && printf "%s\\n" "$d"'


def tool_closure(root, deep=True):
    """The tools/ modules root imports, root among them, followed through their own imports, as the source says.
    deep: every import anywhere in each module; else every import in root, and the module-level ones (a try
    block's too) in the modules it reaches."""
    tools = os.path.join(REPO, "tools")
    todo, seen = [root], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        with open(os.path.join(tools, name + ".py")) as f:
            tree = ast.parse(f.read())
        if deep or name == root:
            nodes = list(ast.walk(tree))
        else:
            nodes = [y for x in tree.body for y in (x.body if isinstance(x, ast.Try) else [x])]
        for n in nodes:
            mods = ([a.name for a in n.names] if isinstance(n, ast.Import)
                    else [n.module] if isinstance(n, ast.ImportFrom) and n.module and not n.level else [])
            todo += [m for m in mods if os.path.isfile(os.path.join(tools, m + ".py"))]
    return seen


def pc_files(script):
    """The repo paths e1 needs on the station: its script, and tools/m4_measure.py (which it runs) with every
    tools/ module it imports, followed through their own imports, as the source says."""
    return [script] + [f"tools/{m}.py" for m in sorted(tool_closure("m4_measure"))]


def ssh_step(argv, what, capture=False, timeout=None):
    """One ssh or scp run; its exit code (and stdout with capture). Its other output is not printed: it may name
    the station. timeout: seconds, for a step longer than SSH_STEP_TIMEOUT_S."""
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, text=True,
                           timeout=timeout or (RECORD_TIMEOUT_S if what == "run" else SSH_STEP_TIMEOUT_S))
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 127, ""
    return p.returncode, (p.stdout or "")


def ssh_runner(host):
    """A runner for cmd_record that runs e1 on the station host (a Host alias in this host's ssh config) over plain
    ssh and scp: a private scratch dir in the station's home, e1's files copied in, e1 run there, step0-pc.json
    copied back into the local --out dir, and the station's scratch removed whatever happened. Its exit code is
    e1's; a step that fails before e1 ran is refused."""
    if not SSH_HOST_RE.match(host or ""):
        raise Refused("access.ssh_host is not an ssh alias; nothing was recorded")
    ssh = ["ssh", *SSH_OPTS, host]
    scp = ["scp", "-q", "-p", *SSH_OPTS]

    def run(argv, cwd):
        if argv[-2] != "--out":
            raise Refused("the e1 command has no --out; nothing was recorded")
        rel = [os.path.relpath(argv[0], REPO), *argv[1:-2]]
        if rel[0] != "scripts/m4_measure.sh":  # pc_files follows the tools/m4_measure.py it runs
            raise Refused(f"e1 runs {rel[0]}, not scripts/m4_measure.sh: --ssh copies only the latter's files; "
                          "nothing was recorded")
        local_out = argv[-1]
        rc, said = ssh_step([*ssh, REMOTE_MAKE], "make", capture=True)
        remote = said.strip()
        if rc != 0:
            raise Refused(f"the station cannot be reached over ssh (exit {rc}); nothing was recorded")
        if not REMOTE_SCRATCH_RE.match(remote):
            raise Refused("the station's mktemp gave no scratch path; nothing was recorded, and nothing was removed")
        failed = None
        try:
            files = pc_files(rel[0])
            for sub in ("scripts", "tools"):
                got = [os.path.join(REPO, f) for f in files if f.startswith(sub + "/")]
                rc = ssh_step([*scp, *got, f"{host}:{remote}/{sub}/"], "copy")[0]
                if rc != 0:
                    raise Refused(f"copying e1's {sub} to the station failed (scp exit {rc}); nothing was recorded")
            rc = ssh_step([*ssh, f"cd {shlex.quote(remote)} && {shlex.join(rel)} --out {shlex.quote(remote + '/out')}"],
                          "run")[0]
            if rc == 255:
                raise Refused("the station dropped the ssh session running e1 (exit 255); nothing was recorded")
            if rc in (0, 1):  # else cmd_record refuses on the exit code; a missing file is refused there too
                ssh_step([*scp, f"{host}:{remote}/out/step0-pc.json", os.path.join(local_out, "step0-pc.json")],
                         "fetch")
            return rc
        except Refused as e:
            failed = e
            raise
        finally:
            gone = ssh_step([*ssh, f"rm -rf -- {shlex.quote(remote)}"], "remove")[0]
            if gone != 0:
                why = f"the station's scratch was not removed (ssh exit {gone}); nothing was recorded"
                raise Refused(f"{failed}; {why}" if failed else why)

    return run


# ---------------------------------------------------------------- rx: an RTL-SDR station over ssh, stock tools only

RX_SCRIPT = "tools/station_char.py record LABEL rx --ssh"
RX_ROWS = ("devices", "sdr_overload", "time")
RX_OWNS = ("RTL-SDR", "WWV")   # every result label rx writes starts with one of these; any other label is e1's
RX_VERDICT = {"devices": "RTL-SDR verdict", "time": "WWV verdict"}  # the rx part's own status, in a shared row
E1_VERDICT = "e1 verdict"      # e1's part's status, kept beside it once a row holds both
RX_REMOTE_MAKE = 'd=$(mktemp -d "$HOME/gale-rx.XXXXXX") && printf "%s\\n" "$d"'
RX_SCRATCH_RE = re.compile(r"^/[A-Za-z0-9._/-]+/gale-rx\.[A-Za-z0-9]{6,}$")
RX_TEST = "timeout 20 rtl_test -t 2>&1"
RX_USAGE = "rtl_sdr -h 2>&1 || true"     # usage only: rtl_sdr opens no device for it
RX_CAPTURE_TIMEOUT_S = 30
RX_SETTLE_S = 0.25                       # the first samples after the tuner settles are dropped
# sdr_overload: one capture at the dongle's usual full rate, at a fixed HF frequency in the 41 m broadcast band
# beside the 40 m band, where an evening's strongest signals sit. Fail when more than RX_FULL_SCALE_MAX of
# its complex samples have I or Q at the rail (u8 0 or 255). e3 fails an RSP2 on any sample at full scale: a 16-bit
# capture at a fixed gain into the dummy load's leakage. An RTL-SDR is 8 bits on a live antenna, where a static
# crash can touch the rail now and then; a real overload puts a whole signal there, far over 1 in 10000.
RX_OVERLOAD_HZ = 7_150_000
RX_OVERLOAD_RATE = 2_048_000
RX_OVERLOAD_S = 1.5
RX_FULL_SCALE_MAX = 1e-4
# time, WWV: a capture at each of WWV's three lower carriers, tuned RX_WWV_OFFSET_HZ above it, away from the
# dongle's DC spike. Heard: the carrier, within RX_WWV_SEARCH_HZ of where it should be (a dongle's crystal is good
# to 50 ppm and better), stands RX_WWV_MIN_SNR_DB over the median noise 6 to 10 kHz away, in the same bandwidth.
# Ticks: the 5 ms second tick (1000 Hz from WWV, 1200 Hz from WWVH) in the AM envelope, folded over the seconds
# captured, peaks RX_TICK_MIN_RATIO times over the fold's median.
RX_WWV = (("low", 5_000_000), ("mid", 10_000_000), ("high", 15_000_000))
RX_WWV_RATE = 250_000
RX_WWV_S = 7.0
RX_WWV_OFFSET_HZ = 20_000
RX_WWV_SEARCH_HZ = 2_000
RX_WWV_MIN_SNR_DB = 10.0
RX_TICK_BAND_HZ = (800.0, 1400.0)
RX_TICK_MIN_RATIO = 3.0
RX_SEGMENT = 1 << 14
# time, WWV, the time code: after the captures above, on the band heard with the best carrier to noise, one rtl_fm AM
# capture of RX_CODE_S (at least one whole minute's frame, with the marker before it, starts and ends inside it, as
# rtl_fm takes up to a second to start), the station's UTC clock read just before and just after it, and again the
# moment rtl_fm's first two output bytes arrive (dd reads exactly those, then cat passes the rest on). The decoder
# (tools/wwv_timecode.py, standard library only) is copied to the station's scratch and run there with its python3;
# only its JSON result comes back, and the audio is removed with the scratch. Pass: a frame decodes, its minute is
# the station's, and the station's clock is within RX_CODE_MARGIN_MS of WWV beyond the capture-start uncertainty.
# The uncertainty is the half-width of the bracket the clock reads put on the first sample: from the first-bytes stamp,
# RX_FIRST_LAG_S wide (rtl_fm's first buffer filling, RX_FM_BUF_BYTES of u8 I/Q at its capture rate, and the stamp's
# own scheduling and date's start-up, RX_FIRST_SLACK_S), so about 12 ms; when that stamp is missing or disagrees with
# the start and stop reads, from those (rtl_fm's start and stop, some tenths of a second). The result names which. The
# margin covers what makes WWV as received differ from UTC: the propagation delay, which a continental skywave path
# puts at about 10 to 40 ms (WWV arrives late, so a right clock reads ahead by it), and the tick timing, under 1 ms.
RX_CODE_S = 125
RX_CODE_RATE = 8000
RX_CODE_TIMEOUT_S = RX_CODE_S + 60      # the ssh step around the capture: rtl_fm's start and stop, and the session
RX_CODE_MARGIN_MS = 50.0
RX_CODE_TOOL = "tools/wwv_timecode.py"
# rtl_fm (osmocom rtl-sdr, src/rtl_fm.c): DEFAULT_BUF_LENGTH is 16384 bytes, and for an output rate under 1 MS/s it
# captures at rate * (1000000 // rate + 1) and decimates; the first output follows the first whole buffer.
RX_FM_BUF_BYTES = 16384
RX_FM_CAPTURE_RATE = RX_CODE_RATE * (1_000_000 // RX_CODE_RATE + 1)
RX_FIRST_SLACK_S = 0.015                # a thread wake, the pipe, dd, and date's fork and exec on a small Pi
RX_FIRST_LAG_S = RX_FM_BUF_BYTES / 2 / RX_FM_CAPTURE_RATE + RX_FIRST_SLACK_S
RX_CODE_BRACKET = {"first-bytes": "rtl_fm's first output", "start-stop": "rtl_fm's start and stop"}
RX_FM_USAGE = "rtl_fm -h 2>&1 || true"  # usage only: rtl_fm opens no device for it
RX_CODE_WHY = {
    "short": "time code not decoded: the capture came back short",
    "weak": "time code not decoded: signal too weak",
    "no-frame": "time code not decoded: no whole minute with its frame marker in the capture",
    "format": "time code not decoded: the frame failed the format check",
    "disagree": "time code not decoded: two frames in the capture disagree",
    "ticks": "time code decoded, but the second ticks were not found",
    "clock": "time code decoded, but the station's clock was not read around the capture"}
RX_CODE_CHECK = {
    "pulse": "a pulse unreadable", "hole": "no hole at second 0", "marker": "a position marker out of place",
    "unused": "an unused bit set", "bcd": "a digit out of range", "range": "a field out of range",
    "date": "no such day"}
TUNERS = {  # librtlsdr's "Found ... tuner" names; the values avoid a call's shape (letter, digits, letter)
    "Rafael Micro R820T": "Rafael Micro 820T", "Rafael Micro R828D": "Rafael Micro 828D",
    "Elonics E4000": "Elonics E4000", "Fitipower FC0012": "Fitipower FC0012", "Fitipower FC0013": "Fitipower FC0013",
    "FCI 2580": "FCI 2580"}


def rx_samples(seconds, rate):
    return int(round((seconds + RX_SETTLE_S) * rate))


def read_cu8(path, n):
    """The complex samples of an rtl_sdr capture of n samples, the settling samples dropped, as u8 pairs [n, 2]; None
    when the file is short."""
    import numpy as np
    raw = np.fromfile(path, dtype=np.uint8)
    if raw.size < 2 * n:
        return None
    return raw[:2 * n].reshape(-1, 2)


def full_scale_fraction(pairs_u8, rate):
    """The fraction of complex samples with I or Q at the rail (0 or 255), after the settling time."""
    import numpy as np
    v = pairs_u8[int(RX_SETTLE_S * rate):]
    return float(np.count_nonzero(((v == 0) | (v == 255)).any(axis=1))) / max(1, len(v))


def wwv_measure(pairs_u8, rate, offset_hz=RX_WWV_OFFSET_HZ):
    """(carrier to noise in dB, ticks present) of a capture tuned offset_hz above a WWV carrier."""
    import numpy as np
    x = (pairs_u8[int(RX_SETTLE_S * rate):].astype(np.float32) - 127.5) / 127.5
    iq = (x[:, 0] + 1j * x[:, 1]).astype(np.complex64)
    seg = RX_SEGMENT
    nseg = len(iq) // seg
    if nseg < 8:
        return None, False
    win = np.hanning(seg).astype(np.float32)
    p = np.fft.fftshift((np.abs(np.fft.fft(iq[:nseg * seg].reshape(nseg, seg) * win, axis=1)) ** 2).mean(axis=0))
    f = np.fft.fftshift(np.fft.fftfreq(seg, 1.0 / rate))
    want = -float(offset_hz)
    near = np.flatnonzero(np.abs(f - want) <= RX_WWV_SEARCH_HZ)
    k = int(near[np.argmax(p[near])])
    fc = float(f[k])
    carrier = float(p[max(0, k - 2):k + 3].sum())
    away = np.abs(f - fc)
    noise = float(np.median(p[(away >= 6000) & (away <= 10000)])) * min(5, len(p[max(0, k - 2):k + 3]))
    snr = 10.0 * np.log10(carrier / noise) if noise > 0 else float("inf")
    # the ticks: the carrier to 0, everything past 3 kHz out, the AM envelope at 10 kS/s, its tick band's energy
    t = np.arange(len(iq), dtype=np.float64) / rate
    base = np.fft.fft(iq * np.exp(-2j * np.pi * fc * t).astype(np.complex64))
    fb = np.fft.fftfreq(len(iq), 1.0 / rate)
    base[np.abs(fb) > 3000] = 0
    env = np.abs(np.fft.ifft(base))
    dec = rate // 10_000
    env = env[:len(env) // dec * dec].reshape(-1, dec).mean(axis=1)
    er = 10_000
    spec = np.fft.rfft(env - env.mean())
    fe = np.fft.rfftfreq(len(env), 1.0 / er)
    spec[(fe < RX_TICK_BAND_HZ[0]) | (fe > RX_TICK_BAND_HZ[1])] = 0
    energy = np.fft.irfft(spec, len(env)) ** 2
    ms = energy[:len(energy) // 10 * 10].reshape(-1, 10).mean(axis=1)   # 1 ms bins
    secs = len(ms) // 1000
    if secs < 4:
        return snr, False
    fold = ms[:secs * 1000].reshape(secs, 1000).mean(axis=0)
    fold = np.convolve(np.concatenate([fold[-2:], fold, fold[:2]]), np.ones(5) / 5, mode="valid")  # 5 ms, circular
    med = float(np.median(fold))
    return float(snr), bool(med > 0 and float(fold.max()) / med >= RX_TICK_MIN_RATIO)


def rx_tuner(text):
    """(tuner value or None, V4 or not, devices found) from rtl_test's output. Nothing else of it is kept: it names
    the dongle's serial."""
    m = re.search(r"Found (.+?) tuner", text)
    tuner = TUNERS.get(m.group(1).strip()) if m else None
    if m and tuner is None:
        tuner = "other"
    n = re.search(r"Found (\d+) device", text)
    return tuner, "RTL-SDR Blog V4 Detected" in text, int(n.group(1)) if n else 0


def rx_why_not(rc, text):
    if rc == 127:
        return "rtl_test is not installed (the rtl-sdr package)"
    if "No supported devices found" in text:
        return "no RTL-SDR found on USB"
    if "usb_claim_interface" in text or "Failed to open" in text:
        return "the dongle cannot be opened (marscom not in plugdev, or the DVB driver holds it until the reboot)"
    if rc == 124:
        return "rtl_test did not finish"
    return f"rtl_test exit {rc}, no tuner found"


# osmocom rtl-sdr 2.0.x (tag v2.0.2, Debian's 2.0.2-2 unpatched) prints "[-D enable direct sampling (default: off)]"
# (src/rtl_sdr.c:58): -D takes no value (getopt "d:f:g:s:b:n:p:SD", :127) and sets the Q branch,
# verbose_direct_sampling(dev, 2) (:154-155, :208-209; mode 2 is input 2/Q, convenience.c:167-180, librtlsdr.c:1188-1189).
# Given a value, its getopt would take the value for the file name (filename = argv[optind], :166).
RX_SDR_D_OSMOCOM = re.compile(r"\[-D enable direct sampling\b")
RX_SDR_D_MODE = re.compile(r"-D\b[^\n]*(?:\bQ\b|2\s*=)")   # a -D that takes a mode value, 2 = Q


def rx_hf_path(tuner, v4, usage):
    """(rtl_sdr's extra flags, the path's label) for HF on this dongle, or (None, why not)."""
    if tuner == "Rafael Micro 828D" and v4:
        return [], "the V4's own upconverter"
    if tuner == "Rafael Micro 820T":
        if RX_SDR_D_MODE.search(usage or ""):
            return ["-D", "2"], "direct sampling, Q branch"
        if RX_SDR_D_OSMOCOM.search(usage or ""):
            return ["-D"], "direct sampling, Q branch"
        return None, "the dongle's tuner needs direct sampling for HF, and this rtl_sdr has no Q-branch option"
    return None, f"no HF path is known for this tuner ({tuner})"


def rx_ssh(host):
    """The remote steps of record rx: functions that each run one ssh or scp against host."""
    if not SSH_HOST_RE.match(host or ""):
        raise Refused("access.ssh_host is not an ssh alias; nothing was recorded")
    ssh = ["ssh", *SSH_OPTS, host]
    scp = ["scp", "-q", "-p", *SSH_OPTS]
    return {"ssh": lambda cmd, what, capture=False, timeout=None: ssh_step([*ssh, cmd], what, capture=capture,
                                                                         timeout=timeout),
            "fetch": lambda remotes, local: ssh_step([*scp, *[f"{host}:{r}" for r in remotes], local + "/"],
                                                     "fetch")[0],
            "send": lambda path, remote: ssh_step([*scp, path, f"{host}:{remote}/"], "copy")[0]}


def rx_fm_flags(sdr_flags, usage):
    """rtl_fm's flags for the HF path rtl_sdr takes (sdr_flags), from rtl_fm -h's text; None when it has no such
    option. The V4 needs none; a V3's Q-branch direct sampling is -D 2 where rtl_fm offers it, else -E direct2."""
    if not sdr_flags:
        return []
    if RX_SDR_D_MODE.search(usage or ""):
        return ["-D", "2"]
    if re.search(r"\bdirect2\b", usage or ""):
        return ["-E", "direct2"]
    return None


def rx_code_command(remote, hz, flags):
    """The capture: the station's UTC clock, rtl_fm's AM audio for RX_CODE_S to stdout, the clock again when its first
    two bytes arrive, rtl_fm's exit code, the clock after it ended; the line "before rc after first" goes to stdout and
    to wwv-code.when beside the audio. POSIX sh and coreutils only: rtl_fm's exit code goes through a file, not
    bash's PIPESTATUS."""
    q = {k: shlex.quote(f"{remote}/wwv-code.{k}") for k in ("s16", "rc", "first", "when")}
    fm = shlex.join(["timeout", str(RX_CODE_S), "rtl_fm", *flags, "-M", "am", "-f", str(hz), "-s", str(RX_CODE_RATE),
                     "-"])
    return (f"t0=$(date -u +%s.%N); {{ {fm}; echo $? > {q['rc']}; }} 2>/dev/null | "
            f"{{ dd bs=1 count=2 status=none; date -u +%s.%N > {q['first']}; cat; }} > {q['s16']}; "
            f"t1=$(date -u +%s.%N); rc=$(cat {q['rc']}); tf=$(cat {q['first']}); "
            f'printf "%s %s %s %s\\n" "$t0" "$rc" "$t1" "$tf" | tee {q["when"]}')


def rx_code_decode_command(remote):
    return shlex.join(["python3", "-I", f"{remote}/wwv_timecode.py", "--audio", f"{remote}/wwv-code.s16", "--rate",
                       str(RX_CODE_RATE), "--when", f"{remote}/wwv-code.when", "--out", f"{remote}/wwv-code.json",
                       "--first-lag-ms", f"{1000 * RX_FIRST_LAG_S:.2f}"])


def rx_code_result(doc):
    """The decoder's JSON, checked field by field (tools/wwv_timecode.py RESULT_KEYS); None when anything is off. No
    string of it is ever written as a result: those are built here from its numbers and its codes."""
    def isnum(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    try:
        if not isinstance(doc, dict) or doc.get("format") != 1 or not isinstance(doc.get("decoded"), bool):
            return None
        if not isnum(doc["audio_s"]) or not (doc["contrast_db"] is None or isnum(doc["contrast_db"])):
            return None
        if doc["why"] not in (None, *RX_CODE_WHY) or doc["check"] not in (None, *RX_CODE_CHECK):
            return None
        if not all(isinstance(doc[k], int) and not isinstance(doc[k], bool) and doc[k] >= 0
                   for k in ("frames_decoded", "ticks")):
            return None
        fr = doc["frame"]
        if doc["decoded"]:
            if not isinstance(fr, dict) or set(fr) != {"year", "day", "hour", "minute", "dut1_tenths", "dst",
                                                       "leap_second_warning"}:
                return None
            if not (2000 <= fr["year"] <= 2099 and 1 <= fr["day"] <= 366 and 0 <= fr["hour"] <= 23
                    and 0 <= fr["minute"] <= 59 and -7 <= fr["dut1_tenths"] <= 7):
                return None
            if fr["dst"] not in ("standard time", "daylight time", "daylight time begins today",
                                 "daylight time ends today") or not isinstance(fr["leap_second_warning"], bool):
                return None
        elif fr is not None or doc["why"] is None:
            return None
        ck = doc["clock"]
        if ck is not None:
            if not isinstance(ck, dict) or set(ck) != {"station_minus_wwv_ms", "uncertainty_ms", "rate_ppm",
                                                       "bracket"} or ck["bracket"] not in RX_CODE_BRACKET:
                return None
            nums = [ck[k] for k in ("station_minus_wwv_ms", "uncertainty_ms", "rate_ppm")]
            if not all(isnum(v) for v in nums) or ck["uncertainty_ms"] < 0 or not doc["decoded"]:
                return None
        elif doc["decoded"] and doc["why"] is None:
            return None
    except (KeyError, TypeError):
        return None
    return doc


def rx_code_results(band, doc):
    """(status, [(label, value)]) of the time code part from the decoder's checked result."""
    res = [("WWV time band", band), ("WWV time decoded", "yes" if doc["decoded"] else "no")]
    if doc["contrast_db"] is not None:
        res.append(("WWV time code contrast, dB", num(float(doc["contrast_db"]))))
    if not doc["decoded"]:
        why = RX_CODE_WHY[doc["why"]]
        if doc["check"]:
            why += f" ({RX_CODE_CHECK[doc['check']]})"
        return "not run", res + [("WWV time why", why)]
    fr = doc["frame"]
    res += [("WWV time, UTC", f"{fr['year']:04d}-{fr['day']:03d} {fr['hour']:02d}:{fr['minute']:02d}"),
            ("WWV time frames decoded", str(doc["frames_decoded"])),
            ("WWV DUT1, s", f"{fr['dut1_tenths'] / 10:+.1f}"), ("WWV daylight saving", fr["dst"]),
            ("WWV leap second warning", "yes" if fr["leap_second_warning"] else "no")]
    ck = doc["clock"]
    if ck is None:
        return "not run", res + [("WWV time why", RX_CODE_WHY[doc["why"]])]
    diff, unc = float(ck["station_minus_wwv_ms"]), float(ck["uncertainty_ms"])
    limit = unc + RX_CODE_MARGIN_MS
    minute = abs(diff) < 30_000.0
    # a value of 7 digits reads as a frequency to the screen: a clock that far out is given in whole seconds
    res += [("WWV station clock minus WWV, ms", num(round(diff, 1))) if abs(diff) < 1e6
            else ("WWV station clock minus WWV, s", num(int(round(diff / 1000.0)))),
            ("WWV station clock uncertainty, ms", num(round(unc, 1))),
            ("WWV station clock timed from", RX_CODE_BRACKET[ck["bracket"]]),
            ("WWV station clock limit, ms", num(round(limit, 1))),
            ("WWV station minute matches", "yes" if minute else "no"),
            ("WWV time ticks used", str(doc["ticks"]))]
    return ("pass" if minute and abs(diff) <= limit else "fail"), res


def rx_code(r, remote, local, band, hz, sdr_flags):
    """The time code part on band (low, mid or high) at hz: the decoder copied to the station's scratch, the capture,
    the decode there, its JSON back. (status, [(label, value)]); Refused when ssh or scp fails or the decoder does."""
    usage = ""
    if sdr_flags:
        rc, usage = r["ssh"](RX_FM_USAGE, "usage", capture=True)
        if rc == 255:
            raise Refused("the station dropped the ssh session (exit 255); nothing was recorded")
    flags = rx_fm_flags(sdr_flags, usage)
    if flags is None:
        return "not run", [("WWV time band", band), ("WWV time decoded", "no"),
                           ("WWV time why", "time code not captured: this rtl_fm has no Q-branch direct sampling "
                                            "option")]
    if r["send"](os.path.join(REPO, RX_CODE_TOOL), remote) != 0:
        raise Refused("copying the time code decoder to the station failed (scp); nothing was recorded")
    rc, said = r["ssh"](rx_code_command(remote, hz, flags), "capture", capture=True, timeout=RX_CODE_TIMEOUT_S)
    if rc != 0:
        raise Refused(f"the time code capture's ssh step failed (exit {rc}); nothing was recorded")
    parts = said.split()
    fm = int(parts[1]) if len(parts) in (3, 4) and re.fullmatch(r"\d+", parts[1]) else None
    if fm not in (0, 124):  # 124: timeout ended it, as planned; 0: it ended by itself, the decoder judges the length
        return "not run", [("WWV time band", band), ("WWV time decoded", "no"),
                           ("WWV time why", f"time code not captured: rtl_fm exit {fm if fm is not None else 'unknown'}")]
    rc = r["ssh"](rx_code_decode_command(remote), "decode")[0]
    if rc != 0:
        raise Refused(f"the time code decoder on the station exited {rc}; nothing was recorded")
    if r["fetch"]([f"{remote}/wwv-code.json"], local) != 0:
        raise Refused("copying the time code result back failed (scp); nothing was recorded")
    try:
        doc = rx_code_result(load_json(os.path.join(local, "wwv-code.json")))
    except (OSError, ValueError):
        doc = None
    if doc is None:
        raise Refused("the time code decoder's result cannot be read; nothing was recorded")
    return rx_code_results(band, doc)


def rx_measure(host, local):
    """[(item, status, [(label, value)])] for devices, sdr_overload and time, measured on the station with its own
    rtl_test, rtl_sdr and rtl_fm over ssh. Captures come back by scp into local and are analysed here, but for the
    time code's audio, which is decoded on the station; the station's scratch is removed whatever happened. Refused,
    nothing measured, when ssh or scp fails."""
    r = rx_ssh(host)
    rc, said = r["ssh"](RX_TEST, "test", capture=True)
    if rc == 255:
        raise Refused("the station cannot be reached over ssh (exit 255); nothing was recorded")
    tuner, v4, found = rx_tuner(said)
    if rc == 0 and tuner:
        dev = ("pass", [("RTL-SDR answers", "yes"), ("RTL-SDR tuner", tuner + (", RTL-SDR Blog V4" if v4 else ""))])
    else:
        why = rx_why_not(rc, said)
        dev = ("fail", [("RTL-SDR answers", "no"), ("RTL-SDR why", why)])
        not_run = f"the dongle does not answer: {why}"
        return [("devices", *dev), ("sdr_overload", "not run", [("RTL-SDR why", not_run)]),
                ("time", "not run", [("WWV why", not_run)])]
    usage = ""
    if tuner == "Rafael Micro 820T":
        rc, usage = r["ssh"](RX_USAGE, "usage", capture=True)
        if rc == 255:
            raise Refused("the station dropped the ssh session (exit 255); nothing was recorded")
    flags, path = rx_hf_path(tuner, v4, usage)
    if flags is None:
        return [("devices", *dev), ("sdr_overload", "not run", [("RTL-SDR why", path)]),
                ("time", "not run", [("WWV why", path)])]
    dev[1].append(("RTL-SDR HF path", path))
    rc, said = r["ssh"](RX_REMOTE_MAKE, "make", capture=True)
    remote = said.strip()
    if rc != 0:
        raise Refused(f"the station's scratch could not be made (ssh exit {rc}); nothing was recorded")
    if not RX_SCRATCH_RE.match(remote):
        raise Refused("the station's mktemp gave no scratch path; nothing was recorded, and nothing was removed")

    def capture(name, rate, secs):
        if got[name] != 0:
            return None, f"rtl_sdr exit {got[name]}"
        x = read_cu8(os.path.join(local, f"{name}.cu8"), rx_samples(secs, rate))
        return (x, None) if x is not None else (None, "the capture came back short")

    failed = None
    try:
        plan = [("overload", RX_OVERLOAD_HZ, RX_OVERLOAD_RATE, RX_OVERLOAD_S, 0)]
        plan += [(f"wwv-{name}", hz + RX_WWV_OFFSET_HZ, RX_WWV_RATE, RX_WWV_S, hz) for name, hz in RX_WWV]
        got = {}
        for name, tune, rate, secs, _ in plan:
            n = rx_samples(secs, rate)
            f = f"{remote}/{name}.cu8"
            cmd = shlex.join(["timeout", str(RX_CAPTURE_TIMEOUT_S), "rtl_sdr", *flags, "-f", str(tune), "-s",
                              str(rate), "-n", str(n), f])
            rc = r["ssh"](cmd, "capture")[0]
            if rc == 255:
                raise Refused("the station dropped the ssh session during a capture (exit 255); nothing was recorded")
            got[name] = rc
        ok = [name for name, rc in got.items() if rc == 0]
        if ok and r["fetch"]([f"{remote}/{name}.cu8" for name in ok], local) != 0:
            raise Refused("copying the captures back failed (scp); nothing was recorded")
        heard, res, measured, best = 0, [], 0, None
        for name, hz in RX_WWV:
            x, why = capture(f"wwv-{name}", RX_WWV_RATE, RX_WWV_S)
            if x is None:
                res.append((f"WWV {name}", why))
                continue
            measured += 1
            snr, ticks = wwv_measure(x, RX_WWV_RATE)
            on = snr is not None and snr >= RX_WWV_MIN_SNR_DB
            heard += on
            if on and (best is None or snr > best[0]):
                best = (snr, name, hz)
            res += [(f"WWV {name} carrier to noise, dB", f"{snr:.1f}" if snr is not None else "none"),
                    (f"WWV {name} ticks", ("yes" if ticks else "no") if on else "not heard")]
        res = [("WWV heard", f"on {heard} of {len(RX_WWV)}")] + res
        if heard:
            status, code = rx_code(r, remote, local, best[1], best[2], flags)
            wwv = (status, res + code)
        else:
            wwv = ("not run", res + [("WWV why", "no WWV heard" if measured else "no capture came back")])
    except Refused as e:
        failed = e
        raise
    finally:
        gone = r["ssh"](f"rm -rf -- {shlex.quote(remote)}", "remove")[0]
        if gone != 0:
            why = f"the station's scratch was not removed (ssh exit {gone}); nothing was recorded"
            raise Refused(f"{failed}; {why}" if failed else why)

    x, why = capture("overload", RX_OVERLOAD_RATE, RX_OVERLOAD_S)
    if x is None:
        ovl = ("not run", [("RTL-SDR why", why)])
    else:
        frac = full_scale_fraction(x, RX_OVERLOAD_RATE)
        ovl = ("pass" if frac <= RX_FULL_SCALE_MAX else "fail",
               [("RTL-SDR HF path", path), ("RTL-SDR capture, s", num(RX_OVERLOAD_S)),
                ("RTL-SDR samples at full scale, per million", num(round(1e6 * frac, 2))),
                ("RTL-SDR limit, per million", num(round(1e6 * RX_FULL_SCALE_MAX)))])
    return [("devices", *dev), ("sdr_overload", *ovl), ("time", *wwv)]

# ---------------------------------------------------------------- scan: ale-scan on an RTL-SDR station, over ssh

SCAN_SCRIPT = "tools/station_char.py record LABEL scan --ssh"
SCAN_ROW = "ale_scan"             # its checklist row (Alex, 2026-12-05); older instances kept the scan in extras
SCAN_SECONDS = 600
SCAN_PLAN = "plans/amateur/hfn-rtlsdr"
SCAN_SUMMARY = "tools/scan_summary.py"
SCAN_PI_BUILD = "tools/build_pi_scan.sh"
SCAN_X86_BUILD = "tools/build_x86_scan.sh"
SCAN_ARCH_PROBE = "uname -m"
SCAN_REMOTE_MAKE = 'd=$(mktemp -d "$HOME/gale-scan.XXXXXX") && printf "%s\\n" "$d"'
SCAN_SCRATCH_RE = re.compile(r"^/[A-Za-z0-9._/-]+/gale-scan\.[A-Za-z0-9]{6,}$")
SCAN_RAN = {"to_the_end": "to the end", "early": "ended early", "stopped": "stopped after its time"}
SCAN_PATH = {0: "the tuner's own (an RTL-SDR Blog V4)", 1: "direct sampling, I branch", 2: "direct sampling, Q branch"}
SCAN_TARGETS = {
    "aarch64": (183, "AArch64", "GALE_PI_OUT", "pi-scan", SCAN_PI_BUILD),
    "x86_64": (62, "x86-64", "GALE_X86_OUT", "x86-scan", SCAN_X86_BUILD),
}


def scan_binary(host, name="ale-scan"):
    """Choose the matching scanner (or another binary of the same build output, name) using only a read-only SSH
    probe."""
    rc, said = rx_ssh(host)["ssh"](SCAN_ARCH_PROBE, "architecture", capture=True)
    if rc != 0:
        raise Refused(f"the station cannot be reached over ssh (exit {rc}); nothing was recorded")
    target = SCAN_TARGETS.get(said.strip())
    if target is None:
        raise Refused("unsupported station architecture; nothing was recorded")
    machine, title, output, directory, build = target
    path = os.path.join(os.environ.get(output) or os.path.join(REPO, ".t", directory), name)
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        raise Refused(f"no {title} {name} at {path}: build it with {build}; nothing was recorded") from None
    if len(head) != 20 or head[:6] != b"\x7fELF\x02\x01" or int.from_bytes(head[18:20], "little") != machine:
        raise Refused(f"{path} is not an {title} ELF: build it with {build}; nothing was recorded")
    return path


TESTER_SCAN = "tools/tester_scan.py"


def tester_scan():
    """tools/tester_scan.py, beside this file (python -I adds nothing to sys.path)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import tester_scan as ts
    return ts


@contextlib.contextmanager
def dongle_freed(host, label, out):
    """The station's RTL-SDR, free for one record run: the long-running scanner (tools/tester_scan.py), when it runs,
    is stopped first and started again afterwards, whatever happened. Refused, nothing recorded, when it cannot be
    stopped. Silent when no scanner was running."""
    ts = tester_scan()
    try:
        was = ts.stop(host)
    except ts.Refused as e:
        raise Refused(f"{e}; nothing was recorded")
    if was == "stopped":
        out(f"{label}: the station's long-running scanner was running: stopped it for this run ({TESTER_SCAN} stop)")
    try:
        yield
    finally:
        if was == "stopped":
            try:
                said = ts.start(host)
                out(f"{label}: " + ("restarted the station's long-running scanner" if said == "started" else
                                    "the station's long-running scanner was already running") + f" ({TESTER_SCAN} start)")
            except ts.Refused as e:
                out(f"{label}: the station's long-running scanner was NOT restarted: {e}; "
                    f"run {TESTER_SCAN} start {label}")


def scan_command(remote, seconds):
    """The command record scan runs in the station's scratch: ale-scan on the RTL-SDR for `seconds`, through the
    summarizer, which writes only counts."""
    return (f"cd {shlex.quote(remote)} && python3 -I {os.path.basename(SCAN_SUMMARY)} --seconds {seconds:g} "
            f"--out summary.json -- ./ale-scan --source rtlsdr --plan {os.path.basename(SCAN_PLAN)}")


def scan_measure(host, local, binary, seconds):
    """The summary.json of one ale-scan run on the station, read back into local. ale-scan, the plan and the
    summarizer go to a mktemp scratch in the station's home by scp; only summary.json comes back; the scratch is
    removed whatever happened. Refused, nothing recorded, when ssh or scp fails or no summary comes back."""
    r = rx_ssh(host)
    rc, said = r["ssh"](SCAN_REMOTE_MAKE, "make", capture=True)
    remote = said.strip()
    if rc != 0:
        raise Refused(f"the station cannot be reached over ssh (exit {rc}); nothing was recorded")
    if not SCAN_SCRATCH_RE.match(remote):
        raise Refused("the station's mktemp gave no scratch path; nothing was recorded, and nothing was removed")
    failed = None
    try:
        files = [binary, os.path.join(REPO, SCAN_PLAN), os.path.join(REPO, SCAN_SUMMARY)]
        rc = ssh_step(["scp", "-q", "-p", *SSH_OPTS, *files, f"{host}:{remote}/"], "copy")[0]
        if rc != 0:
            raise Refused(f"copying ale-scan to the station failed (scp exit {rc}); nothing was recorded")
        rc = r["ssh"](scan_command(remote, seconds), "run")[0]
        if rc == 255:
            raise Refused("the station dropped the ssh session running the scan (exit 255); nothing was recorded")
        if rc != 0:
            raise Refused(f"the scan's summarizer exited {rc}; nothing was recorded")
        if r["fetch"]([f"{remote}/summary.json"], local) != 0:
            raise Refused("copying the scan's summary back failed (scp); nothing was recorded")
    except Refused as e:
        failed = e
        raise
    finally:
        gone = r["ssh"](f"rm -rf -- {shlex.quote(remote)}", "remove")[0]
        if gone != 0:
            why = f"the station's scratch was not removed (ssh exit {gone}); nothing was recorded"
            raise Refused(f"{failed}; {why}" if failed else why)
    try:
        return load_json(os.path.join(local, "summary.json"))
    except (OSError, ValueError):
        raise Refused("the scan's summary cannot be read; nothing was recorded")


def count(v):
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise Refused("the scan's summary is not as scan_summary.py writes it; nothing was recorded")
    return str(v)


def map_scan(doc):
    """(status, [(label, value)]) from scan_summary.py's summary: pass when ale-scan ran its time to the end, else
    fail. Counts and figures only: the summary carries no call, and no frequency or serial is made here."""
    if not isinstance(doc, dict) or doc.get("ended") not in SCAN_RAN:
        raise Refused("the scan's summary is not as scan_summary.py writes it; nothing was recorded")
    status = "pass" if doc["ended"] == "to_the_end" and doc.get("exit") == 0 else "fail"
    found = [("ALE scan, minutes", num(round(num_or(doc.get("seconds")) / 60, 2))),
             ("ALE scan ran", SCAN_RAN[doc["ended"]] + ("" if doc.get("exit") == 0 else f", exit {doc.get('exit')}")),
             ("ALE words heard", count(doc.get("words"))), ("ALE frames heard", count(doc.get("frames"))),
             ("ALE stations heard", count(doc.get("stations"))),
             ("ALE channels with a word", count(doc.get("channels")))]
    sinad = doc.get("sinad_db")
    if sinad:
        found.append(("ALE SINAD, dB, min / median / max", " / ".join(num(x) for x in sinad)))
    if doc.get("direct") in SCAN_PATH:
        found.append(("RTL-SDR HF path", SCAN_PATH[doc["direct"]]))
    if doc.get("rail_samples") is not None:
        n = int(count(doc["rail_samples"]))
        total = (doc.get("rate") or 0) * num_or(doc.get("ran_s"))
        found.append(("RTL-SDR samples at the rail, per million",
                      num(round(1e6 * n / total, 2)) if total > 0 else "unknown"))
        found.append(("RTL-SDR timeline breaks", count(doc.get("breaks") or 0)))
    found.append(("RTL-SDR visits stepped down for overload", count(doc.get("overload_visits"))))
    for lab, key in (("ale-scan CPU, % of one core", "cpu_core_pct"), ("ale-scan CPU, % of the machine",
                                                                        "cpu_machine_pct"),
                     ("load average, 1 min", "load1")):
        if isinstance(doc.get(key), (int, float)) and not isinstance(doc.get(key), bool):
            found.append((lab, num(doc[key])))
    if isinstance(doc.get("cores"), int):
        found.append(("cores", count(doc["cores"])))
    if status == "fail" and isinstance(doc.get("said"), str) and doc["said"]:
        found.append(("ale-scan said", doc["said"]))
    return status, found


def num_or(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def cmd_record_scan(root, label, out=print, now=None, commit=None, seconds=SCAN_SECONDS):
    """ale-scan on a receive-only RTL-SDR station for a fixed time, over ssh; its summary fills the checklist row
    SCAN_ROW, counts only. An extras.ale_scan an older run left is not touched."""
    d, profile, results = load_instance(root, label)
    if profile["receiver"]["kind"] != "rtl-sdr":
        raise Refused(f"{label}'s receiver.kind is {profile['receiver']['kind']}, not rtl-sdr; nothing was recorded")
    host = get_known(profile, "access.ssh_host")
    if host == UNKNOWN:
        raise Refused(f"{label}'s access.ssh_host is unknown: record the station's ssh alias with "
                      f"set {label} access.ssh_host NAME; nothing was recorded")
    binary = scan_binary(host)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    commit = commit or repo_commit(("src", SCAN_PLAN, SCAN_SUMMARY, SCAN_PI_BUILD, SCAN_X86_BUILD, "tools/station_char.py"))
    scratch = tempfile.mkdtemp(prefix="record-scan-", dir=d)
    try:
        os.chmod(scratch, 0o700)
        with dongle_freed(host, label, out):
            summary = scan_measure(host, scratch, binary, seconds)
        status, found = map_scan(summary)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    kept = screened(SCAN_ROW, found, profile, out)
    results["rows"][SCAN_ROW] = {
        "status": status, "results": kept, "date": now.strftime("%Y-%m-%d"),
        "script": f"scan (python3 -I {SCAN_SCRIPT}: ale-scan --source rtlsdr --plan {SCAN_PLAN}, "
                  f"{seconds / 60:g} min)", "commit": commit}
    errs = validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the results do not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "results.json"), results)
    v = dict((r["label"], r["value"]) for r in kept)
    out(f"{label}: ale-scan on the station's RTL-SDR over ssh, {v.get('ALE scan, minutes')} min; {SCAN_ROW} "
        f"{status}: {v.get('ALE frames heard')} frames, {v.get('ALE stations heard')} stations")


def combine(statuses):
    """A row's status from its parts': any fail fails; else any pass passes (a part not run measured nothing);
    else not run."""
    return "fail" if "fail" in statuses else "pass" if "pass" in statuses else "not run"


def merge_row(prior, status, results, script, date, commit, rx):
    """The row one record run writes, keeping the other record's part of a row both fill (devices and time on an
    RTL-SDR station): its results, its status (kept as a verdict result beside it) and its script. rx: this run is
    record rx, whose result labels start with RX_OWNS; else it is e1's."""
    def theirs(label):
        return label.startswith(RX_OWNS) != rx and not (rx and label == E1_VERDICT)

    kept = [r for r in prior.get("results", []) if theirs(r["label"])]
    if not kept:
        return {"status": status, "results": results, "date": date, "script": script, "commit": commit}
    if rx:
        e1 = [r["value"] for r in prior["results"] if r["label"] == E1_VERDICT]
        other = e1[0] if e1 else prior["status"]
        kept = [r for r in kept if r["label"] != E1_VERDICT] + [{"label": E1_VERDICT, "value": other}]
        results = kept + results
    else:
        other = next((r["value"] for r in kept if r["label"] in RX_VERDICT.values()), "not run")
        results = results + [{"label": E1_VERDICT, "value": status}] + kept
    scripts = [s for s in (prior.get("script") or "").split("; ") if s and s.startswith("rx (") != rx]
    return {"status": combine([status, other]), "results": results, "date": date,
            "script": "; ".join(scripts + [script]), "commit": commit}


def screened(item, found, profile, out):
    """found as result dicts, every one that carries a frequency, a serial, a call or a private value dropped."""
    kept = []
    for lab, val in found:
        why = unsafe(lab, profile) or unsafe(val, profile)
        if why:
            out(f"{item}: dropped {'a result' if unsafe(lab, profile) else repr(lab)}: it carries {why}")
            continue
        kept.append({"label": lab, "value": val})
    return kept


def cmd_record_rx(root, label, out=print, now=None, commit=None):
    """Fills devices (the SDR part), sdr_overload and time (the WWV part) of an RTL-SDR station over ssh."""
    d, profile, results = load_instance(root, label)
    if profile["receiver"]["kind"] != "rtl-sdr":
        raise Refused(f"{label}'s receiver.kind is {profile['receiver']['kind']}, not rtl-sdr; nothing was recorded")
    host = get_known(profile, "access.ssh_host")
    if host == UNKNOWN:
        raise Refused(f"{label}'s access.ssh_host is unknown: record the station's ssh alias with "
                      f"set {label} access.ssh_host NAME; nothing was recorded")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    commit = commit or repo_commit(("tools/station_char.py",))
    scratch = tempfile.mkdtemp(prefix="record-rx-", dir=d)
    try:
        os.chmod(scratch, 0o700)
        with dongle_freed(host, label, out):
            mapped = rx_measure(host, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    date, script = now.strftime("%Y-%m-%d"), f"rx (python3 -I {RX_SCRIPT})"
    for item, status, found in mapped:
        kept = screened(item, found, profile, out)
        if item in RX_VERDICT:
            kept.append({"label": RX_VERDICT[item], "value": status})
        results["rows"][item] = merge_row(results["rows"].get(item, {}), status, kept, script, date, commit, rx=True)
    errs = validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the results do not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "results.json"), results)
    out(f"{label}: rtl_test, rtl_sdr on the station over ssh; "
        + ", ".join(f"{item} {status}" for item, status, _ in mapped))


def cmd_record(root, label, group, out=print, from_file=None, runner=None, now=None, commit=None, ssh=False):
    """Fills the PC group's rows from a step0-pc.json: one run of the PC checks (PC_COMMAND) on this host, or with ssh
    on the station the profile's access.ssh_host names, or the file from_file such a run wrote elsewhere. runner,
    now and commit are for the tests; a status or a value never comes from the caller."""
    if group == "rx":
        if from_file or not ssh:
            raise Refused("record rx runs on the station over ssh only: give --ssh; nothing was recorded")
        return cmd_record_rx(root, label, out, now=now, commit=commit)
    if group == "scan":
        if from_file or not ssh:
            raise Refused("record scan runs on the station over ssh only: give --ssh; nothing was recorded")
        return cmd_record_scan(root, label, out, now=now, commit=commit)
    if group != "pc":
        raise Refused(f"no record for {group}; groups: pc, rx, scan")
    if from_file and ssh:
        raise Refused("--from and --ssh are two ways to the same file: give one; nothing was recorded")
    d, profile, results = load_instance(root, label)
    cmd, argv = pc_command()
    now = now or datetime.datetime.now(datetime.timezone.utc)
    where = ""
    if ssh:
        host = get_known(profile, "access.ssh_host")
        if host == UNKNOWN:
            raise Refused(f"{label}'s access.ssh_host is unknown: record the station's ssh alias with "
                          f"set {label} access.ssh_host NAME; nothing was recorded")
        runner, where = runner or ssh_runner(host), " on the station over ssh"
        commit = commit or repo_commit(tuple(pc_files(shlex.split(cmd)[0])))
    if from_file:
        try:
            rep = load_json(from_file)
        except (OSError, ValueError):
            raise Refused(f"{from_file} cannot be read as JSON; nothing was recorded")
        mapped, rc = map_pc_report(rep, None, from_file), None
        commit = commit or UNKNOWN  # the file does not say which commit its run was at
    else:
        scratch = tempfile.mkdtemp(prefix="record-", dir=d)
        try:
            os.chmod(scratch, 0o700)
            rc = (runner or run_script)([*argv, "--out", scratch], REPO)
            if rc not in (0, 1):
                raise Refused(f"{cmd}{where} exited {rc}; nothing was recorded")
            try:
                rep = load_json(os.path.join(scratch, "step0-pc.json"))
            except (OSError, ValueError):
                raise Refused(f"{cmd}{where} exited {rc} and wrote no readable step0-pc.json; nothing was recorded")
            mapped = map_pc_report(rep, rc, cmd)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        commit = commit or repo_commit(PC_SCRIPTS)
    date = run_date(rep, now)
    for item, status, found in mapped:
        kept = screened(item, found, profile, out)
        results["rows"][item] = merge_row(results["rows"].get(item, {}), status, kept, f"{PC_CHOICE} ({cmd})", date,
                                          commit, rx=False)
    errs = validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the results do not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "results.json"), results)
    how = f"{cmd}{where} exited {rc}" if rc is not None else f"read {os.path.basename(from_file)}"
    out(f"{label}: {how}; " + ", ".join(f"{item} {status}" for item, status, _ in mapped))


# ---------------------------------------------------------------- walk: the radio walk of a tester station, over ssh

WALK_SCRIPT = "tools/station_char.py record LABEL walk --ssh"
WALK_TOOL = "radio_walk"  # tools/radio_walk.py, run on the station
WALK_REMOTE_MAKE = 'd=$(mktemp -d "$HOME/gale-walk.XXXXXX") && mkdir "$d/tools" "$d/radios" && printf "%s\\n" "$d"'
WALK_SCRATCH_RE = re.compile(r"^/[A-Za-z0-9._/-]+/gale-walk\.[A-Za-z0-9]{6,}$")
WALK_TIMEOUT_S = 300  # the walk's run: two tunes, one key of the test tone, the restore
WALK_STEPS = ("identify", "dig", "key", "restore")
WALK_STATUS = ("pass", "fail", "not run")
RX_WALK_STEPS = ("identify", "set", "audio", "measure", "scan", "restore")  # tools/radio_walk.py RX_STEPS
RX_WALK_AUDIO_S = 10   # the audio step's recording
RX_WALK_TUNES = 20     # the measure step's sets, alternating between the two frequencies
RX_WALK_DWELL_S = 1.0  # after each set, the audio the settle time is read from
RX_WALK_SCAN_S = 60    # route (b)'s scan step (issue #172): ale-scan --source cat-audio this long
ROUTE_B_PLAN = "walk-scan.plan"  # radio_walk.ROUTE_B_PLAN: the station's plan, made an audio receiver's


def tools_import(*names):
    """tools/ modules, beside this file (python -I adds nothing to sys.path)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import importlib
    return [importlib.import_module(n) for n in names]


def walk_files():
    """The repo paths the walk needs on the station: tools/radio_walk.py and the tools it imports."""
    return [f"tools/{m}.py" for m in sorted(tool_closure(WALK_TOOL, deep=False))]


def walk_command(remote, data_file):
    return f"cd {shlex.quote(remote)} && python3 -I tools/{WALK_TOOL}.py --data-file radios/{shlex.quote(data_file)}"


def ssh_input(argv, data, timeout):
    """One ssh run with data on its stdin: (exit code, stdout). Its stderr is not printed: it may name the station."""
    try:
        p = subprocess.run(argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 127, ""
    return p.returncode, (p.stdout or "")


def walk_ssh(host):
    """The remote steps of record walk, each one ssh or scp against host: make (the scratch path), send (local
    paths to a subdir of it), run (the walk, its job on stdin: exit code and stdout), remove."""
    if not SSH_HOST_RE.match(host or ""):
        raise Refused("access.ssh_host is not an ssh alias; nothing was recorded")
    ssh = ["ssh", *SSH_OPTS, host]
    scp = ["scp", "-q", "-p", *SSH_OPTS]

    def make():
        rc, said = ssh_step([*ssh, WALK_REMOTE_MAKE], "make", capture=True)
        if rc != 0:
            raise Refused(f"the station cannot be reached over ssh (exit {rc}); nothing was recorded")
        return said.strip()

    return {"make": make,
            "send": lambda paths, remote, sub: ssh_step([*scp, *paths, f"{host}:{remote}/{sub}/"], "copy")[0],
            "run": lambda remote, data_file, job: ssh_input([*ssh, walk_command(remote, data_file)], job,
                                                            WALK_TIMEOUT_S),
            "remove": lambda remote: ssh_step([*ssh, f"rm -rf -- {shlex.quote(remote)}"], "remove")[0]}


def walk_frequencies(text):
    """The two HF frequencies, Hz, from the caller's stdin. Refused naming the rule, never a value."""
    (rd,) = tools_import("radio_drivers")
    words = (text or "").split()
    if len(words) != 2 or not all(w.isdigit() for w in words):
        raise Refused("the walk reads two frequencies in Hz on stdin; nothing was recorded")
    hz = [int(w) for w in words]
    for h in hz:
        try:
            rd.check_hz(h)
        except rd.Refused:
            raise Refused("a frequency on stdin is not HF; nothing was recorded")
    if hz[0] == hz[1]:
        raise Refused("the walk's two frequencies must differ: a set that does nothing cannot pass; nothing was "
                      "recorded")
    return hz


def walk_service(scratch):
    """The Step 0 service table from this checkout's plans/services, read by services.step0_service from a private
    copy (the loader takes only files no one else can write)."""
    (services,) = tools_import("services")
    d = os.path.join(scratch, "services")
    os.mkdir(d, 0o700)
    src = os.path.join(REPO, "plans", "services")
    for n in sorted(os.listdir(src)):
        if n.endswith(".json"):
            shutil.copyfile(os.path.join(src, n), os.path.join(d, n))
            os.chmod(os.path.join(d, n), 0o600)
    try:
        return services.step0_service(d, owner_uid=os.getuid())
    except services.ServiceError as e:
        raise Refused(f"the service table: {e}; nothing was recorded")


def walk_preconditions(profile, ptt_port=None, audio_device=None):
    """(host, data file, cat port, ptt port, ptt line, audio device) from the profile, the PTT port and audio
    device overridable; Refused, nothing recorded, when the checklist's radio_cat and keyed conditions do not
    apply or a value the walk needs is unknown."""
    checklist = template("checklist.json")
    why = [r for c in checklist["conditions"]["radio_cat"] + checklist["conditions"]["keyed"]
           for o, r in [eval_condition(c, profile)] if o != "applies"]
    if why:
        raise Refused("the walk does not apply: " + "; ".join(why) + "; nothing was recorded")
    vals = {}
    for field, given in (("access.ssh_host", None), ("cat.port", None), ("ptt.port", ptt_port),
                         ("sound_card.device", audio_device)):
        v = given if given is not None else get_known(profile, field)
        if not isinstance(v, str) or v in (UNKNOWN, ""):
            raise Refused(f"{profile['label']}'s {field} is unknown: record it with set {profile['label']} {field} "
                          "VALUE; nothing was recorded")
        vals[field] = v
    return (vals["access.ssh_host"], profile["radio"]["data_file"], vals["cat.port"], vals["ptt.port"],
            profile["ptt"]["method"], vals["sound_card.device"])


def walk_receive_only(profile, data_file):
    """True when the walk is receive-only (issue #172): the data file's family is set-only, or the station does not
    transmit (ptt.method none)."""
    (rd,) = tools_import("radio_drivers")
    try:
        with open(os.path.join(RADIOS_DIR, data_file), "rb") as f:
            spec = rd.parse_radio_file(f.read(), data_file)
    except (OSError, rd.Refused) as e:
        raise Refused(f"the radio's data file: {e}; nothing was recorded")
    return rd.is_set_only(spec) or profile["ptt"]["method"] == "none"


def rx_walk_preconditions(profile, audio_device=None):
    """(host, data file, cat port, audio device) for the receive-only walk: the checklist's radio_cat conditions
    only (nothing keys). Refused, nothing recorded, otherwise or when a value the walk needs is unknown."""
    checklist = template("checklist.json")
    why = [r for c in checklist["conditions"]["radio_cat"] for o, r in [eval_condition(c, profile)] if o != "applies"]
    if why:
        raise Refused("the walk does not apply: " + "; ".join(why) + "; nothing was recorded")
    vals = {}
    for field, given in (("access.ssh_host", None), ("cat.port", None), ("sound_card.device", audio_device)):
        v = given if given is not None else get_known(profile, field)
        if not isinstance(v, str) or v in (UNKNOWN, ""):
            raise Refused(f"{profile['label']}'s {field} is unknown: record it with set {profile['label']} {field} "
                          "VALUE; nothing was recorded")
        vals[field] = v
    return vals["access.ssh_host"], profile["radio"]["data_file"], vals["cat.port"], vals["sound_card.device"]


def walk_result(text):
    """The walk's one JSON line: {"exit", "refused", "steps"}, and "receive_only": true for the receive-only walk,
    whose steps carry "values" too. Refused when it is not one."""
    try:
        doc = json.loads(text.strip().splitlines()[-1])
        steps = doc["steps"]
        rx = doc.get("receive_only") is True
        names = RX_WALK_STEPS if rx else WALK_STEPS
        ok = (doc["exit"] in (0, 1, 2, 5) and set(steps) == set(names)
              and all(steps[s]["status"] in WALK_STATUS and isinstance(steps[s]["why"], str) for s in names)
              and (not rx or all(isinstance(steps[s]["values"], list) and all(
                  isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) for x in v)
                  for v in steps[s]["values"]) for s in names)))
    except (ValueError, IndexError, KeyError, TypeError):
        ok = False
    if not ok:
        raise Refused("the walk gave no result line; nothing was recorded")
    return doc


def walk_rows(steps):
    """{row: (status, [(label, value)])}: radio_identify from identify, DIG and restore; ptt from the key, only when
    the key ran (a walk that stopped before it leaves the ptt row as it was)."""
    def part(step, label):
        st = steps[step]
        return [(f"walk {label}", st["status"])] + ([(f"walk {label} why", st["why"])] if st["status"] == "fail" else [])

    ident = [steps[s]["status"] for s in ("identify", "dig", "restore")]
    status = "fail" if "fail" in ident else "pass" if ident == ["pass"] * 3 else "not run"
    rows = {"radio_identify": (status, part("identify", "identify") + part("dig", "DIG set and read back")
                               + part("restore", "restore"))}
    if steps["key"]["status"] != "not run":
        rows["ptt"] = (steps["key"]["status"], part("key", "key into the dummy load"))
    return rows


def rx_walk_rows(steps, rc):
    """{row: (status, [(label, value)])}: radio_identify alone, pass on the walk's exit 0, fail otherwise; each step's
    status, its reason when it did not pass, and its values."""
    found = []
    for s in RX_WALK_STEPS:
        st = steps[s]
        found.append((f"walk {s}", st["status"]))
        if st["status"] != "pass" and st["why"]:
            found.append((f"walk {s} why", st["why"]))
        found += [(f"walk {s} {a}", b) for a, b in st["values"]]
    return {"radio_identify": ("pass" if rc == 0 else "fail", found)}


def cmd_record_walk(root, label, hz_text, out=print, ptt_port=None, audio_device=None, remote=None, now=None,
                    commit=None, ale_rx=None, route=None, ale_scan=None):
    """The radio walk on a tester station over ssh (issue #169): tools/radio_walk.py and the radio's data file copied
    to a scratch in the station's home, the walk run there with its job on stdin, the scratch removed whatever
    happened. Its result fills radio_identify (identify, DIG on two frequencies, restore) and ptt (the key). Returns
    the walk's exit code: 0 passed, 1 a step failed, 5 PTT off not confirmed. Refused (exit 2), nothing recorded,
    when a precondition fails before the walk, ssh or scp fails, or the walk refuses (exit 2)."""
    d, profile, results = load_instance(root, label)
    data_file = profile["radio"]["data_file"]
    if data_file in os.listdir(RADIOS_DIR) and walk_receive_only(profile, data_file):
        return cmd_record_rx_walk(root, label, hz_text, d, profile, results, out, audio_device, remote, now, commit,
                                  ale_rx, route, ale_scan)
    if route is not None:
        raise Refused("--route is for the receive-only walk (a set-only radio, or a station that does not transmit); "
                      "nothing was recorded")
    host, data_file, cat_port, ptt_p, line, device = walk_preconditions(profile, ptt_port, audio_device)
    if data_file not in os.listdir(RADIOS_DIR):
        raise Refused(f"{label}'s radio.data_file is not in plans/radios; nothing was recorded")
    hz = walk_frequencies(hz_text)
    (eng_direct,) = tools_import("eng_direct")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    files = walk_files()
    commit = commit or repo_commit(tuple(files + [f"plans/radios/{data_file}", "tools/station_char.py"]))
    scratch = tempfile.mkdtemp(prefix="record-walk-", dir=d)
    try:
        os.chmod(scratch, 0o700)
        table = walk_service(scratch)
        (services,) = tools_import("services")
        why = services.key_refusal(table, hz[1], data=True)
        if why:
            raise Refused(f"the key's frequency (the second): {why}; nothing was recorded")
        job = json.dumps({"cat_port": cat_port, "ptt_port": ptt_p, "ptt_line": line, "audio_device": device,
                          "hz": hz, "tone_hz": eng_direct.TONE_HZ, "tone_s": eng_direct.TONE_S,
                          "tone_dbfs": eng_direct.TONE_DBFS})
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    r = remote or walk_ssh(host)
    rdir = r["make"]()
    if not WALK_SCRATCH_RE.match(rdir):
        raise Refused("the station's mktemp gave no scratch path; nothing was recorded, and nothing was removed")
    failed = None
    try:
        for sub, paths in (("tools", [os.path.join(REPO, f) for f in files]),
                           ("radios", [os.path.join(RADIOS_DIR, data_file)])):
            rc = r["send"](paths, rdir, sub)
            if rc != 0:
                raise Refused(f"copying the walk's {sub} to the station failed (scp exit {rc}); nothing was recorded")
        rc, said = r["run"](rdir, data_file, job)
        if rc == 255:
            raise Refused("the station dropped the ssh session running the walk (exit 255); nothing was recorded")
        doc = walk_result(said)
        if doc["exit"] != rc:
            raise Refused(f"the walk exited {rc} and its result says {doc['exit']}; nothing was recorded")
        if rc == 2:
            raise Refused(f"the walk refused on the station: {doc['refused']}; nothing was recorded")
    except Refused as e:
        failed = e
        raise
    finally:
        gone = r["remove"](rdir)
        if gone != 0:
            why = f"the station's scratch was not removed (ssh exit {gone}); nothing was recorded"
            raise Refused(f"{failed}; {why}" if failed else why)
    date, script = now.strftime("%Y-%m-%d"), f"walk (python3 -I {WALK_SCRIPT})"
    rows = walk_rows(doc["steps"])
    for item, (status, found) in rows.items():
        results["rows"][item] = {"status": status, "results": screened(item, found, profile, out), "date": date,
                                 "script": script, "commit": commit}
    errs = validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the results do not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "results.json"), results)
    out(f"{label}: the radio walk on the station over ssh exited {rc}; "
        + ", ".join(f"{s} {doc['steps'][s]['status']}" for s in WALK_STEPS))
    return rc


def route_b_plan(scratch):
    """The station's scan plan (SCAN_PLAN, what tools/tester_scan.py installs) made an audio receiver's by
    tools/merge_plan.py --audio-receiver, written to scratch/ROUTE_B_PLAN. Its service is the plan's own service
    line. Refused when the plan does not read or merge."""
    (mp,) = tools_import("merge_plan")
    path = os.path.join(REPO, SCAN_PLAN)
    try:
        with open(path, encoding="utf-8") as f:
            svc = next((ln.split()[1] for ln in f if ln.split()[:1] == ["service"] and len(ln.split()) == 2), None)
        if svc is None:
            raise Refused(f"{SCAN_PLAN} names no service; nothing was recorded")
        lines, _ = mp.merge([mp.read_plan(path, svc)], audio_receiver=True)
    except (OSError, mp.PlanError) as e:
        raise Refused(f"route b: the station's plan does not make an audio receiver's plan: {e}; nothing was recorded")
    out = os.path.join(scratch, ROUTE_B_PLAN)
    mp.write_plan(lines, out)
    return out


def cmd_record_rx_walk(root, label, hz_text, d, profile, results, out, audio_device, remote, now, commit, ale_rx,
                       route=None, ale_scan=None):
    """The receive-only walk (issue #172), cmd_record_walk's for a set-only radio or a station that does not
    transmit: the walk, the tools it imports, the station's ale-rx and the data file copied to the scratch, the walk
    run with its job on stdin, the scratch removed whatever happened. Fills radio_identify. Returns the walk's exit
    code: 0 passed, 1 a step failed. Refused (exit 2), nothing recorded, as cmd_record_walk.
    route "b" (issue #172, route (b)): the scan step runs ale-scan --source cat-audio for RX_WALK_SCAN_S, so the
    station's ale-scan, tools/radio_cat.py and the station's plan made an audio receiver's (route_b_plan) are copied
    beside the walk too. Without a route the scan step is not run."""
    if route not in (None, "b"):
        raise Refused("--route is b; nothing was recorded")
    host, data_file, cat_port, device = rx_walk_preconditions(profile, audio_device)
    hz = walk_frequencies(hz_text)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    files = walk_files() + (["tools/radio_cat.py"] if route == "b" else [])
    commit = commit or repo_commit(tuple(files + [f"plans/radios/{data_file}", "tools/station_char.py"]
                                         + (["src", SCAN_PLAN, "tools/merge_plan.py"] if route == "b" else [])))
    rx_job = {"receive_only": True, "cat_port": cat_port, "audio_device": device, "hz": hz,
              "audio_s": RX_WALK_AUDIO_S, "tunes": RX_WALK_TUNES, "dwell_s": RX_WALK_DWELL_S}
    if route == "b":
        rx_job.update(route="b", scan_s=RX_WALK_SCAN_S)
    job = json.dumps(rx_job)
    binary = ale_rx or scan_binary(host, "ale-rx")
    extra, local = [], None
    if route == "b":
        extra = [ale_scan or scan_binary(host, "ale-scan")]
        local = tempfile.mkdtemp(prefix="record-walk-", dir=d)
        try:
            os.chmod(local, 0o700)
            extra.append(route_b_plan(local))
        except BaseException:
            shutil.rmtree(local, ignore_errors=True)
            raise
    try:
        return _record_rx_walk_run(label, d, profile, results, out, remote, host, data_file, files, binary, extra,
                                   job, now, commit, route)
    finally:
        if local:
            shutil.rmtree(local, ignore_errors=True)


def _record_rx_walk_run(label, d, profile, results, out, remote, host, data_file, files, binary, extra, job, now,
                        commit, route):
    """cmd_record_rx_walk's remote part: make, send, run, remove, then the results."""
    r = remote or walk_ssh(host)
    rdir = r["make"]()
    if not WALK_SCRATCH_RE.match(rdir):
        raise Refused("the station's mktemp gave no scratch path; nothing was recorded, and nothing was removed")
    failed = None
    try:
        for sub, paths in (("tools", [os.path.join(REPO, f) for f in files] + [binary] + extra),
                           ("radios", [os.path.join(RADIOS_DIR, data_file)])):
            rc = r["send"](paths, rdir, sub)
            if rc != 0:
                raise Refused(f"copying the walk's {sub} to the station failed (scp exit {rc}); nothing was recorded")
        rc, said = r["run"](rdir, data_file, job)
        if rc == 255:
            raise Refused("the station dropped the ssh session running the walk (exit 255); nothing was recorded")
        doc = walk_result(said)
        if doc.get("receive_only") is not True:
            raise Refused("the walk's result is not the receive-only walk's; nothing was recorded")
        if doc["exit"] != rc:
            raise Refused(f"the walk exited {rc} and its result says {doc['exit']}; nothing was recorded")
        if rc == 2:
            raise Refused(f"the walk refused on the station: {doc['refused']}; nothing was recorded")
    except Refused as e:
        failed = e
        raise
    finally:
        gone = r["remove"](rdir)
        if gone != 0:
            why = f"the station's scratch was not removed (ssh exit {gone}); nothing was recorded"
            raise Refused(f"{failed}; {why}" if failed else why)
    date, script = now.strftime("%Y-%m-%d"), f"walk (python3 -I {WALK_SCRIPT})"
    for item, (status, found) in rx_walk_rows(doc["steps"], rc).items():
        results["rows"][item] = {"status": status, "results": screened(item, found, profile, out), "date": date,
                                 "script": script, "commit": commit}
    errs = validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the results do not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "results.json"), results)
    out(f"{label}: the receive-only radio walk{' (route b)' if route == 'b' else ''} on the station over ssh exited {rc}; "
        + ", ".join(f"{s} {doc['steps'][s]['status']}" for s in RX_WALK_STEPS))
    return rc


# ---------------------------------------------------------------- eng: a reference station's own kiosk records

ENG_STATUS = {"ok": "pass", "red": "fail", "refused": "refused"}  # tools/eng_direct.py status_of
ENG_CHOICE_RE = re.compile(r"^(e\d+)\b")
ENG_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
# issue #133 (tools/eng_pair.py, the menu's e15): Har keys a 300-3000 Hz sweep and an SDR records it. On two
# stations, the recording station's record ("e15 Har's leak (#133)") measures the sending station, so it is the
# sender's run, read with --leak-from; the sender's own record ("e15 send (#133)") says only whether it sent. On a
# station with its own SDR, one record ("e15 own leak (#133)", tools/eng_direct.py E15_OWN) is the station's own run.
# It measures what e8 measures on a station with its own SDR, so it fills e8's checklist part.
LEAK_CHOICE = "e15"
LEAK_SEND_RE = re.compile(r"^e15 send\b")
LEAK_OWN_RE = re.compile(r"^e15 own\b")
LEAK_STANDS_FOR = "e8"
LEAK_MENU_RE = re.compile(r'^c_eng_pair\(\) \{.*?python3 -I "\$REPO/(tools/eng_pair\.py)"', re.M | re.S)
# Run on the station by ssh, read only: every job dir's result.json (with the iq_leak.json and step0-pc.json beside
# it), the lines of step0_keyed's results files, and the checkout's reflog (which commit HEAD was at, when).
ENG_READ = """
import glob, json, os, subprocess
h = os.path.expanduser("~")
def load(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
runs = []
for d in sorted(glob.glob(os.path.join(h, "greybeard-ale", "local", "eng", "*", ""))):
    runs.append(dict({n: load(os.path.join(d, n)) for n in ("result.json", "iq_leak.json", "step0-pc.json")},
                     dir=os.path.basename(os.path.dirname(d))))
files = {}
for p in sorted(glob.glob(os.path.join(h, ".local", "share", "greybeard-ale", "step0", "*.jsonl"))):
    try:
        with open(p, encoding="utf-8") as f:
            files[os.path.basename(p)] = f.read().splitlines()
    except OSError:
        pass
try:
    log = subprocess.run(["git", "-C", os.path.join(h, "greybeard-ale"), "reflog", "--date=unix", "--format=%H %gd"],
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30).stdout
except (OSError, subprocess.SubprocessError):
    log = ""
print(json.dumps({"runs": runs, "files": files, "reflog": log}))
"""


def eng_read(host):
    """The station's engineering kiosk records, read over ssh by ENG_READ: {runs, files, reflog}. Nothing is
    written on the station, and nothing is copied back but that one JSON document."""
    if not SSH_HOST_RE.match(host or ""):
        raise Refused("the ssh host is not an ssh alias; nothing was recorded")
    rc, said = ssh_step(["ssh", *SSH_OPTS, host, f"python3 -I -c {shlex.quote(ENG_READ)}"], "read", capture=True)
    if rc != 0:
        raise Refused(f"the station's records cannot be read over ssh (exit {rc}); nothing was recorded")
    try:
        b = json.loads(said)
    except ValueError:
        b = None
    if not (isinstance(b, dict) and isinstance(b.get("runs"), list) and isinstance(b.get("files"), dict)):
        raise Refused("the station's records did not come back as one JSON document; nothing was recorded")
    return b


def reflog_moves(text):
    """[(unix time, sha)] of the checkout's HEAD, oldest first, from git reflog --date=unix --format='%H %gd'."""
    out = []
    for ln in (text or "").splitlines():
        m = re.match(r"^([0-9a-f]{40}) \S*@\{(\d+)\}$", ln.strip())
        if m:
            out.append((int(m.group(2)), m.group(1)))
    return sorted(out)


def commit_at(moves, utc):
    """The commit the station's checkout was at, at utc (the last HEAD move before it), or unknown."""
    t = datetime.datetime.strptime(utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    at = [sha for when, sha in moves if when <= t]
    return at[-1][:12] if at else UNKNOWN


def eng_runs(bundle):
    """(runs, skipped). A run is one record with a choice, a status and a UTC time: {choice, what, status, utc, rec,
    iq, pc}, its status ok as pass, red as fail and refused as refused. A record in both a job dir and a results file
    is one run (the job dir's, with its reports). skipped: {why: count} of the records that are not runs."""
    seen, skipped = {}, {}

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    def add(rec, where, iq=None, pc=None):
        if not isinstance(rec, dict):
            return skip(f"{where}: not a record")
        what, utc = rec.get("choice"), rec.get("utc")
        m = ENG_CHOICE_RE.match(what) if isinstance(what, str) else None
        status = ENG_STATUS.get(rec.get("status"))
        if not m or status is None or not (isinstance(utc, str) and ENG_UTC_RE.match(utc)):
            return skip(f"{where}: no choice, status and time")
        key = (what, utc)
        if key not in seen:
            seen[key] = {"choice": m.group(1), "what": what, "status": status, "utc": utc, "rec": rec,
                         "iq": iq if isinstance(iq, dict) else None, "pc": pc if isinstance(pc, dict) else None}

    for r in bundle.get("runs") or []:
        if isinstance(r, dict) and r.get("result.json") is not None:
            add(r["result.json"], "a job dir", r.get("iq_leak.json"), r.get("step0-pc.json"))
    for name, lines in sorted((bundle.get("files") or {}).items()):
        for ln in lines if isinstance(lines, list) else []:
            try:
                rec = json.loads(ln)
            except (TypeError, ValueError):
                rec = None
            add(rec, name)
    return sorted(seen.values(), key=lambda r: r["utc"]), skipped


def choice_items(checklist):
    """{eN: [item ids]}: the rows whose parts (or a part standing instead) the kiosk choice measures."""
    out = {}
    for it in checklist["items"]:
        for p in it["parts"]:
            for q in [p] + [alt["part"] for alt in p.get("instead", [])]:
                c = q.get("choice")
                if c and it["id"] not in out.setdefault(c, []):
                    out[c].append(it["id"])
    return out


def iq_pairs(iq):
    """tools/iq_leak.py's report: the carrier, the opposite sideband, the passband and the noise. Audio offsets."""
    if not isinstance(iq, dict):
        return []
    out = pairs(iq.get("carrier") or {}, (("median_dbc", "carrier, median dBc"), ("offset_hz", "carrier offset, Hz")))
    opp = iq.get("opposite") or {}
    out += pairs(opp, (("worst_dbc", "opposite sideband, worst dBc"),))
    band = opp.get("worst_band_hz")
    if isinstance(band, list) and len(band) == 2:
        out.append(("opposite sideband, worst band, Hz", f"{num(band[0])}-{num(band[1])}"))
    pb = iq.get("passband") or {}
    for k, lab in (("minus3db_hz", "passband -3 dB, Hz"), ("minus6db_hz", "passband -6 dB, Hz")):
        if isinstance(pb.get(k), list) and len(pb[k]) == 2:
            out.append((lab, f"{num(pb[k][0])}-{num(pb[k][1])}"))
    out += pairs(iq.get("noise") or {}, (("dbfs_per_hz", "noise, dBFS/Hz"),))
    return out


def eng_e3(rec, iq):
    return pairs(rec, (("clipped", "samples at full scale"), ("overloads", "SDR overloads"), ("seconds", "capture, s")))


def eng_e7(rec, iq):
    return pairs(rec, (("mode", "burst mode"), ("lower_3db_hz", "lower -3 dB, Hz"), ("upper_3db_hz", "upper -3 dB, Hz"),
                       ("lower_6db_hz", "lower -6 dB, Hz"), ("upper_6db_hz", "upper -6 dB, Hz"),
                       ("top_transfer_db", "top-edge transfer, dB"), ("snr_db", "burst over the noise, dB")))


def eng_e8(rec, iq):
    sw = rec.get("sweep") or {}
    out = []
    if sw.get("f0_hz") is not None and sw.get("f1_hz") is not None:
        out.append(("sweep, Hz", f"{num(sw['f0_hz'])}-{num(sw['f1_hz'])}"))
    out += pairs(sw, (("level_dbfs", "sweep level, dBFS"), ("s", "sweep, s")))
    for e in rec.get("edges") or []:
        if e.get("from_hz") is None or e.get("to_hz") is None:
            continue
        ends = [w for w, k in (("the sweep's start", "from_is_sweep_start"), ("the sweep's end", "to_is_sweep_end"))
                if e.get(k)]
        out.append((f"band at {num(e['level_db'])} dB, Hz", f"{num(e['from_hz'])}-{num(e['to_hz'])}"
                    + (f" (reaches {' and '.join(ends)})" if ends else "")))
    out += pairs(rec, (("top_loss_db", "top-edge loss, dB"),))
    if isinstance(rec.get("fit_k_ratio"), (int, float)):
        out.append(("fit ratio", f"{rec['fit_k_ratio']:.4f}"))  # near 1 by design: two decimals would say 1
    return out + iq_pairs(iq)


def eng_e9(rec, iq):
    return pairs(rec, (("key_up_lead_ms", "key-up lead, ms"), ("key_down_tail_ms", "key-down tail, ms"),
                       ("rise_ms", "tone rise, ms"), ("fall_ms", "tone fall, ms"),
                       ("tone_db_over_floor", "tone over the floor, dB"), ("rf_lift_db", "RF lift, dB"),
                       ("keyed_s", "keyed, s")))


def eng_e10(rec, iq):
    out = [(lab, num(rec[k]) if rec.get(k) is not None else "none")
           for k, lab in (("sdr_onset_dbfs", "ALC onset by the SDR, dBFS"),
                          ("meter_onset_dbfs", "ALC onset by the meter, dBFS"))]
    out += pairs(rec, (("meter_why", "meter why"), ("follow_db_per_db", "received level follows the drive, dB per dB")))
    stairs = [s for s in rec.get("stairs") or [] if isinstance(s, dict)]
    if stairs:
        out.append(("stairs", str(len(stairs))))
        out += pairs(stairs[0], (("level_dbfs", "drive from, dBFS"),))
        out += pairs(stairs[-1], (("level_dbfs", "drive to, dBFS"), ("compression_db", "compression at the top, dB")))
    return out


def eng_e11(rec, iq):
    out = []
    for m in rec.get("modes") or []:
        if isinstance(m, dict) and m.get("mode"):
            out.append((f"{m['mode']}", str(m.get("verdict"))))
            out += pairs(m, (("quality_db", f"{m['mode']} quality, dB"),))
    return out + pairs(rec, (("left_out", "left out"),))


def eng_e15(rec, iq):
    out = iq_pairs(iq)
    out += pairs(rec.get("pi_tx") or {}, (("lead_ms", "sender PTT lead, ms"), ("audio_s", "sender audio, s")))
    if "window_from_ptt" in rec:
        out.append(("window from the sender's PTT times", "yes" if rec["window_from_ptt"] else "no"))
    for k, lab in (("gangleri_clock_s", "recording station's clock offset, us"),
                   ("har_clock_s", "sending station's clock offset, us")):
        if isinstance(rec.get(k), (int, float)):
            out.append((lab, num(round(rec[k] * 1e6, 2))))
    return out


ENG_MAP = {"e3": eng_e3, "e7": eng_e7, "e8": eng_e8, "e9": eng_e9, "e10": eng_e10, "e11": eng_e11, "e15": eng_e15}


def eng_e1(run):
    """{item: (status, pairs)} of an e1 run: its step0-pc.json beside the record, as record pc reads one; without the
    report, the record's own status on each of the PC rows."""
    rec = run["rec"]
    if run["pc"] is None:
        found = [("overall", str(rec.get("overall")))] if rec.get("overall") else []
        return {item: (run["status"], list(found)) for item, _ in PC_MAP}
    rc = rec.get("exit") if rec.get("exit") in (0, 1) else None
    return {item: (status, found) for item, status, found in map_pc_report(run["pc"], rc, f"e1 run at {run['utc']}")}


def eng_combine(statuses):
    """A row's status from its choices': any fail fails; else any pass passes; else any refused is refused."""
    for s in ("fail", "pass", "refused"):
        if s in statuses:
            return s
    return "not run"


def eng_map(runs, checklist, scripts, out):
    """[(item, row)] from the runs: the latest run of each choice, on the rows the checklist maps its choice to (e15
    on e8's). Each row's results are each choice's status, its figures and, for a run that did not pass, its reason,
    each label led by the choice; its date is the latest run's, its script and commit each choice's."""
    items_of = choice_items(checklist)
    latest = {}
    for r in runs:
        if r["choice"] not in latest or r["utc"] >= latest[r["choice"]]["utc"]:
            latest[r["choice"]] = r
    per = {}
    for c in sorted(latest, key=lambda c: int(c[1:])):
        r = latest[c]
        items = items_of.get(LEAK_STANDS_FOR if c == LEAK_CHOICE else c, [])
        if not items:
            out(f"{c}: no checklist row measures it; not recorded")
            continue
        try:
            if c == PC_CHOICE:
                by_item = eng_e1(r)
            else:
                found = ENG_MAP[c](r["rec"], r["iq"]) if c in ENG_MAP else []
                by_item = {item: (r["status"], found) for item in items}
        except (Refused, KeyError, TypeError, ValueError, AttributeError) as e:
            out(f"{c}: its latest record cannot be read ({e if isinstance(e, Refused) else type(e).__name__}); "
                "not recorded")
            continue
        why = [("why", str(r["rec"].get("reason", "")))] if r["status"] != "pass" else []
        for item in items:
            status, found = by_item[item]
            per.setdefault(item, []).append((c, status, [(f"{c} status", status)]
                                             + [(f"{c} {lab}", val) for lab, val in found + why],
                                             r["utc"][:10], f"{c} ({scripts.get(c) or 'not in the menu'})",
                                             r.get("commit") or UNKNOWN))
    order = [it["id"] for it in checklist["items"]]
    rows = []
    for item in sorted(per, key=order.index):
        got = per[item]
        commits = []
        for c, *_x, commit in got:
            if commit not in [x for _, x in commits]:
                commits.append((c, commit))
        rows.append((item, eng_combine([s for _, s, *_x in got]), [p for g in got for p in g[2]],
                     max(g[3] for g in got), "; ".join(g[4] for g in got),
                     commits[0][1] if len(commits) == 1 else "; ".join(f"{c} {x}" for c, x in commits)))
    return rows


def cmd_record_eng(root, label, out=print, leak_from=None, reader=None, menu_text=None, checklist=None):
    """Fills the rows the engineering kiosk measured on a reference station from its own records, read over ssh at
    the profile's access.ssh_host, and with leak_from (an ssh alias) the e15 leak records the recording station
    keeps for this one. reader and menu_text are for the tests; a status or a value never comes from the caller."""
    d, profile, results = load_instance(root, label)
    host = get_known(profile, "access.ssh_host")
    if host == UNKNOWN:
        raise Refused(f"{label}'s access.ssh_host is unknown: record the station's ssh alias with "
                      f"set {label} access.ssh_host NAME; nothing was recorded")
    if leak_from is not None and not SSH_HOST_RE.match(leak_from):
        raise Refused("--leak-from is not an ssh alias; nothing was recorded")
    read = reader or eng_read
    checklist = checklist or template("checklist.json")
    text = read_menu() if menu_text is None else menu_text
    scripts = menu_choices(text)
    m = LEAK_MENU_RE.search(text)
    if m:
        scripts[LEAK_CHOICE] = f"python3 -I {m.group(1)}"

    def take(bundle, mine):
        runs, skipped = eng_runs(bundle)
        moves = reflog_moves(bundle.get("reflog"))
        kept = []
        for r in runs:
            leak = (r["choice"] == LEAK_CHOICE and not LEAK_SEND_RE.match(r["what"])
                    and not LEAK_OWN_RE.match(r["what"]))
            if leak == mine:  # a leak record here measures the sender; only leak records are read at --leak-from
                if mine:
                    skipped["e15 records of a leak this station recorded for the sender"] = (
                        skipped.get("e15 records of a leak this station recorded for the sender", 0) + 1)
                continue
            r["commit"] = commit_at(moves, r["utc"])
            kept.append(r)
        for why, n in sorted(skipped.items()) if mine else ():  # at --leak-from, only its leak records matter
            out(f"skipped {n}: {why}")
        return kept

    runs = take(read(host), True)
    if leak_from is not None:
        runs += take(read(leak_from), False)
    rows = eng_map(runs, checklist, scripts, out)
    for item, status, found, date, script, commit in rows:
        results["rows"][item] = {"status": status, "results": screened(item, found, profile, out), "date": date,
                                 "script": script, "commit": commit}
    errs = validate(results, template("results.schema.json"))
    if errs:
        raise Refused("the results do not validate: " + "; ".join(errs))
    write_private(os.path.join(d, "results.json"), results)
    out(f"{label}: the engineering kiosk's records on the station over ssh"
        + (", and its leak records at the recording station" if leak_from else "") + "; "
        + (", ".join(f"{item} {status}" for item, status, *_x in rows) or "no row measured"))


# ---------------------------------------------------------------- main

def main(argv=None, out=print, stdin=None):
    ap = argparse.ArgumentParser(prog="station_char.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--private-root", default=None,
                    help="every label's root, overriding the resolution (default: see station_root)")
    ap.add_argument("--testers-root", default=None,
                    help=f"the testers root (default ${TESTERS_ENV}, else {TESTERS_ROOT})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new")
    n.add_argument("label")
    n.add_argument("--tester", action="store_true", help="make the station under the testers root")
    for c in ("plan", "show"):
        sub.add_parser(c).add_argument("label")
    s = sub.add_parser("set")
    s.add_argument("label")
    s.add_argument("field")
    s.add_argument("value")
    e = sub.add_parser("export")
    e.add_argument("label")
    e.add_argument("--out")
    e.add_argument("--public", action="store_true",
                   help="the copy for the repo: named LABEL-YYYYMMDDTHHMMZ.json, with no call")
    r = sub.add_parser("record")
    r.add_argument("label")
    r.add_argument("group", choices=("pc", "rx", "eng", "scan", "walk"))
    how = r.add_mutually_exclusive_group()
    how.add_argument("--from", dest="from_file", help="a step0-pc.json a run of e1 wrote, instead of running it here")
    how.add_argument("--ssh", action="store_true",
                     help="run e1 (pc), rtl_test and rtl_sdr (rx) or ale-scan (scan) on the station over ssh, at "
                          "the profile's access.ssh_host, instead of here")
    r.add_argument("--leak-from", metavar="ALIAS",
                   help="eng only: the ssh alias of the station whose SDR recorded this one's e15 leak (#133)")
    r.add_argument("--ptt-port", help="walk only: the PTT port's by-id path, over the profile's ptt.port")
    r.add_argument("--audio-device", help="walk only: the ALSA device, over the profile's sound_card.device")
    r.add_argument("--route", choices=("b",),
                   help="receive-only walk only: run route (b)'s scan step (issue #172): ale-scan --source cat-audio "
                        "on the station's plan, a test path in which ale-scan is a second CAT writer")
    try:
        a = ap.parse_args(argv)
    except SystemExit as x:
        return 0 if x.code == 0 else 2
    try:
        tester = a.cmd == "new" and a.tester
        root = station_root(a.label, a.private_root, a.testers_root, new=a.cmd == "new", tester=tester)
        if a.cmd == "new":
            cmd_new(root, a.label, out, tester=tester)
        elif a.cmd == "set":
            cmd_set(root, a.label, a.field, a.value, out)
        elif a.cmd == "plan":
            cmd_plan(root, a.label, out)
        elif a.cmd == "show":
            cmd_show(root, a.label, out)
        elif a.cmd == "record" and a.group == "eng":
            if a.from_file or not a.ssh:
                raise Refused("record eng reads the station's records over ssh only: give --ssh; nothing was recorded")
            cmd_record_eng(root, a.label, out, leak_from=a.leak_from)
        elif a.cmd == "record" and a.group == "walk":
            if a.from_file or not a.ssh or a.leak_from is not None:
                raise Refused("record walk runs on the station over ssh only: give --ssh; nothing was recorded")
            return cmd_record_walk(root, a.label, (stdin or sys.stdin).read(256), out, ptt_port=a.ptt_port,
                                   audio_device=a.audio_device, route=a.route)
        elif a.cmd == "record":
            if a.ptt_port is not None or a.audio_device is not None or a.route is not None:
                raise Refused("--ptt-port, --audio-device and --route are for record walk only; nothing was recorded")
            if a.leak_from is not None:
                raise Refused("--leak-from is for record eng only; nothing was recorded")
            cmd_record(root, a.label, a.group, out, from_file=a.from_file, ssh=a.ssh)
        else:
            cmd_export(root, a.label, a.out, out, public=a.public)
    except Refused as x:
        out(f"refused: {x}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
