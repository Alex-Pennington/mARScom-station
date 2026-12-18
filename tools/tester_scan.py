#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The long-running HFN scanner on a receive-only tester station, and the owner's page beside it.

  python3 -I tools/tester_scan.py [--private-root DIR | --testers-root DIR] install [--dry-run] LABEL
  python3 -I tools/tester_scan.py [--private-root DIR | --testers-root DIR] status LABEL
  python3 -I tools/tester_scan.py [--private-root DIR | --testers-root DIR] stop LABEL
  python3 -I tools/tester_scan.py [--private-root DIR | --testers-root DIR] start LABEL

Run on saga. The station is the profile's access.ssh_host, read with tools/station_char.py's own loader from the
private instance, found as station_char finds it (its station_root: --private-root when given, else the testers root
when it holds LABEL, --testers-root or $GALE_TESTERS_ROOT or ~/greybeard-testers/stations, else the private root), a
Host alias in this host's ssh config. Every ssh and scp
runs with station_char's options (BatchMode=yes), as the station's own user, with the alias as its own argv element.
Nothing runs as root.

The receiver, chosen by the profile at install:
  icom-pcr  radio.family icom-pcr (the IC-PCR2500, receive-only and set-only; issue #172, route (b)): ale-scan
            --source cat-audio tunes the radio through radio_cat.py (CAT on cat.port, only the family's allow-listed
            commands: tools/radio_drivers.py) and decodes its audio from sound_card.device. The plan is the RTL
            plan's channels (station_char.SCAN_PLAN, plans/amateur/hfn-rtlsdr), those in the driver's HF range
            only, made an audio receiver's by tools/merge_plan.py --audio-receiver as the walk's route (b) makes it:
            its scan_rate kept (2 channels per second, Td 500 ms). Refused when the data file's CAT p95 and settle
            leave under one word in Td (ale-scan's own 141B check), never loosened. Nothing keys: the radio has no
            transmitter, and the data file is parsed as a receive-only row's.
            Extra scan groups, per station and opt-in: the profile's scan.extra_qrg_file (a .qrg on saga, outside
            git), scan.extra_qrg_groups (scan group labels, comma-separated) and scan.extra_qrg_service (the
            service whose channels they are) add those groups' channels, read with tools/qrg_plan.py's parser,
            those in the driver's HF range only, on chan lines of that service, labelled from the group's label, so
            ale-scan tags their words with it. They are merged after the HFN channels by merge_plan as above, at
            the same scan rate: one cycle is channels / 2 s. A label the .qrg does not hold, a group with no channel
            in range, the scan plan's own service, or the fields set in part is refused. No service's name is in
            this code: the profile names it. The plan
            goes only to the station, over ssh's stdin: nothing here writes it to a file. What is printed (the dry
            run, install, status) names the sets and their counts, never a frequency:
                plan: 9 HFN + 6 TAS NVIS SOUTH = 15 channels, 2 ch/s
            A plan that carries extra scan groups is marked CUI (the station's logs and its local page say CUI,
            Alex 2026-12-08). A .qrg's channels are CUI (tools/qrg_plan.py's docstring; docs/integration-plan.md,
            "Rules that hold in every stage"), so marking follows the extra sets, never a service's name: hfn-pcr
            and receiver.conf start with the comment "# CUI" (ale-scan's plan parser and run.sh's receiver.conf
            readers skip it), receiver.conf gets "marking CUI", run.sh starts each log it writes with a "CUI"
            banner line, rotate_log.py keeps it at the top of every log, view.py shows it at the top and bottom
            of the page, and status prints "marking CUI". A station with no extra set has none of these.
  rtl-sdr   otherwise, receiver.kind rtl-sdr: ale-scan --source rtlsdr on hfn-rtlsdr, as before.
  A profile with neither is refused. The radio wins when a profile names both, so a station whose dongle gave way to
  the radio runs the radio.

On the station it keeps ~/ale-scan/: the matching ale-scan (uname -m selects tools/build_pi_scan.sh output
or tools/build_x86_scan.sh output), the runner, rotating log writer and local page from deploy/tester-scan/, and
receiver.conf (mode 0600, written over ssh's stdin: it holds the station's own CAT port and audio device, which go
nowhere else). For the RTL-SDR: the plan hfn-rtlsdr. For the radio: the plan hfn-pcr (written over ssh's stdin),
radio_cat.py and the tools/ modules it imports, and the radio's data file. receiver.conf's plan_sets line is the
plan's count summary above (counts and labels only), which status prints and the page names; its marking line,
"marking CUI", is there only when the plan carries extra scan groups.
run.sh reads receiver.conf, keeps ale-scan scanning and logging to ale-scan.log, and serves view.py's page on port
8731 to the station's home LAN, naming the receiver: http://<the station's LAN address>:8731/ or
http://<hostname>.local:8731/ from any machine on the tester's home network, and http://127.0.0.1:8731/ on the station
itself (never to the marscom tunnel). All of it runs under one lock, run.lock, which every process it starts holds
open (ale-scan's CAT helper and arecord among them).

  install  refused unless the profile names a receiver above with what it needs, and the ale-scan ELF matches the
           target. Stops a scanner that is running (as stop does), copies the files with scp, writes the plan and
           receiver.conf, sets one crontab line,
               @reboot $HOME/ale-scan/run.sh >/dev/null 2>&1
           (kept when it is the only line naming ale-scan/run.sh; else every such line is replaced by it, and every
           other line is left as it is), and starts run.sh with setsid nohup. --dry-run: the read-only
           architecture probe only, then the payload it would copy and write; nothing on the station changes.
  status   installed, running (a process holds run.lock), scanner (ale-scan among them), listening (view.py's rule,
           run on the station: "yes", or "no: WHY, since UTC" and exit 3; issue #177, a scanner deaf for 7 hours
           showed "scanner yes"), receiver (receiver.conf's name), plan (its plan_sets: counts and labels, or
           unknown for an install made before it), the log's size in bytes, and the page's /healthz
           read on the station, and "marking CUI" when receiver.conf carries it. No log line is printed: the log
           holds calls.
  stop     TERM to every process of the station's user that holds run.lock (runner, page, scanner, its CAT helper
           and their sleeps), then KILL to any left after 12 s. It finds them by the lock, not by name, so a runner
           started by hand stops the same way.
  start    starts run.sh with setsid nohup unless a process holds run.lock, and waits for it to take the lock.

station_char's record rx and record scan call stop before they open the dongle and start after, when a scanner was
running. Exit: 0 done; 2 refused, or a step on the station failed; 3 status: installed, and the scanner is not
listening.
"""
import argparse
import os
import re
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # station_char sits beside this file (python -I adds nothing)
import station_char as sc  # noqa: E402

Refused = sc.Refused
REPO = sc.REPO
DEPLOY = os.path.join(REPO, "deploy", "tester-scan")
RUNNER = os.path.join(DEPLOY, "run.sh")
LOG_WRITER = os.path.join(DEPLOY, "rotate_log.py")
VIEW = os.path.join(DEPLOY, "view.py")
PLAN = os.path.join(REPO, sc.SCAN_PLAN)
REMOTE_DIR = "ale-scan"  # in the station user's home
PORT = 8731              # deploy/tester-scan/view.py's PORT
CRON_LINE = "@reboot $HOME/ale-scan/run.sh >/dev/null 2>&1"

# Every process of this user that holds ~/ale-scan/run.lock open, one pid a line.
_HELD = ('held() { find /proc/[0-9]*/fd -lname "$d/run.lock" 2>/dev/null | cut -d/ -f3 | sort -u; }; ')
_DIR = 'd="$HOME/ale-scan"; '

STOP = (_DIR + 'if [ ! -d "$d" ]; then echo "not installed"; exit 0; fi; ' + _HELD +
        'if [ -z "$(held)" ]; then echo "not running"; exit 0; fi; '
        'i=0; while [ "$i" -lt 30 ]; do i=$((i + 1)); p=$(held); '
        'if [ -z "$p" ]; then echo stopped; exit 0; fi; '
        'if [ "$i" -le 24 ]; then s=TERM; else s=KILL; fi; '
        'kill -s "$s" $p 2>/dev/null; sleep 0.5; done; '
        'if [ -z "$(held)" ]; then echo stopped; exit 0; fi; echo "still running"; exit 3')

START = (_DIR + 'if [ ! -x "$d/run.sh" ] || [ ! -x "$d/ale-scan" ]; then echo "not installed"; exit 4; fi; ' + _HELD +
         'if [ -n "$(held)" ]; then echo "already running"; exit 0; fi; '
         'cd "$d" && setsid -f nohup ./run.sh </dev/null >/dev/null 2>&1; '
         'i=0; while [ "$i" -lt 20 ]; do i=$((i + 1)); sleep 0.5; '
         'if [ -n "$(held)" ]; then echo started; exit 0; fi; done; echo "did not start"; exit 3')

PREP = 'mkdir -p "$HOME/ale-scan" && echo ready'

# The receiver (chosen by the profile at install) and what run.sh reads of it.
PCR_FAMILY = "icom-pcr"            # radio.family of a receive-only, set-only radio this scanner drives (issue #172)
PCR_PLAN = "hfn-pcr"               # the plan's name on the station
PCR_HELPER = "radio_cat"           # tools/radio_cat.py, ale-scan's CAT helper, and the tools/ modules it imports
RECEIVER_CONF = "receiver.conf"    # mode 0600 on the station: holds the station's CAT port and audio device
RTL_NAME = "RTL-SDR"
CAT_PORT_RE = re.compile(r"^/dev/[A-Za-z0-9._:+@/-]{1,200}$")
AUDIO_DEVICE_RE = re.compile(r"^[A-Za-z0-9._:=,-]{1,120}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,59}$")
DATA_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\.json$")
BASE_SET = "HFN"                   # the set name of the scan plan's own channels (station_char.SCAN_PLAN)
EXTRA_FILE = "scan.extra_qrg_file"      # profile: the .qrg on saga the extra scan groups are read from
EXTRA_GROUPS = "scan.extra_qrg_groups"  # profile: their labels, comma-separated (profile.schema.json)
EXTRA_SERVICE = "scan.extra_qrg_service"  # profile: the service of the extra groups' channels (their chan lines)
QRG_MIN_HZ = 1_600_000             # tools/qrg_plan.py leaves out a .qrg's channels below 1.6 MHz
SET_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 ._()-]{0,39}$")  # profile.schema.json's scan group label
PLAN_SETS_RE = re.compile(r"^\d{1,4} [A-Za-z0-9 ._()+=,/-]{1,300}$")  # receiver.conf's plan_sets: counts and labels
MARKING = "CUI"                    # receiver.conf's marking line, and the banner run.sh, rotate_log.py and view.py show
MARK_LINE = f"# {MARKING}\n"       # first line of a marked hfn-pcr and receiver.conf: a comment ale-scan's load_plan
                                   # and run.sh's receiver.conf readers skip


def put_cmd(name):
    """Writes stdin to ~/ale-scan/NAME, mode 0600, by a rename; its last line "written"."""
    q = shlex.quote(name)
    return ('d="$HOME/ale-scan"; umask 077; '
            f'cat > "$d/.{name}.tmp" && mv -f "$d/.{name}.tmp" "$d/"{q} && echo written')

CRON = (f'chmod 0755 "$HOME/ale-scan/run.sh" "$HOME/ale-scan/ale-scan" || exit 5; line={shlex.quote(CRON_LINE)}; '
        'cur=$(crontab -l 2>/dev/null); '
        'n=$(printf "%s\\n" "$cur" | grep -cF "ale-scan/run.sh"); '
        'if [ "$n" = 1 ] && printf "%s\\n" "$cur" | grep -qxF "$line"; then echo "cron kept"; exit 0; fi; '
        '{ if [ -n "$cur" ]; then printf "%s\\n" "$cur" | grep -vF "ale-scan/run.sh"; fi; printf "%s\\n" "$line"; } '
        '| crontab - && echo "cron set"')

# view.py's listening rule, read on the station from the log beside it: "yes" or "no: WHY, since UTC" (issue #177).
LISTENING = 'import sys; sys.path.insert(0, "."); import view; print(view.listening_line())'
LISTENING_RE = re.compile(r"^(yes|no: [ -~]{1,400})$")

HEALTHZ = ("import urllib.request as u; "
           f"print(u.urlopen('http://127.0.0.1:{PORT}/healthz', timeout=5).read().decode().strip())")
STATUS = (_DIR + 'if [ ! -d "$d" ]; then echo "installed no"; exit 0; fi; echo "installed yes"; ' + _HELD +
          'p=$(held); if [ -n "$p" ]; then echo "running yes"; else echo "running no"; fi; '
          's=no; for i in $p; do if [ "$(cat "/proc/$i/comm" 2>/dev/null)" = ale-scan ]; then s=yes; fi; done; '
          'echo "scanner $s"; '
          f'l=$(cd "$d" && python3 -I -c {shlex.quote(LISTENING)} 2>/dev/null) || l="no: its listening check did not run"; '
          'echo "listening $l"; '
          'r=$(sed -n "s/^name \\([A-Za-z0-9][A-Za-z0-9 ._()-]*\\)$/\\1/p" "$d/receiver.conf" 2>/dev/null | head -n 1); '
          'echo "receiver ${r:-unknown}"; '
          'ps=$(LC_ALL=C sed -n "s|^plan_sets \\([A-Za-z0-9 ._()+=,/-]*\\)$|\\1|p" "$d/receiver.conf" 2>/dev/null '
          '| head -n 1); '
          'echo "plan_sets ${ps:-unknown}"; '
          'm=$(sed -n "s/^marking \\(CUI\\)$/\\1/p" "$d/receiver.conf" 2>/dev/null | head -n 1); '
          'echo "marking ${m:-none}"; '
          'echo "log $(stat -c %s "$d/ale-scan.log" 2>/dev/null || echo 0)"; '
          f'h=$(python3 -I -c {shlex.quote(HEALTHZ)} 2>/dev/null) || h=unreachable; echo "page $h"')


def check_host(host):
    """An ssh alias, as station_char takes it: never an address, nothing for a shell to expand."""
    if not sc.SSH_HOST_RE.match(host or ""):
        raise Refused("access.ssh_host is not an ssh alias")
    return host


def station(root, label):
    """(ssh alias, profile) from the station's private instance, by station_char's loader."""
    _, profile, _ = sc.load_instance(root, label)
    host = sc.get_known(profile, "access.ssh_host")
    if host == sc.UNKNOWN:
        raise Refused(f"{label}'s access.ssh_host is unknown: record it with "
                      f"tools/station_char.py set {label} access.ssh_host NAME")
    return check_host(host), profile


def host_of(root, label):
    """The station's ssh alias from its private instance, by station_char's loader."""
    return station(root, label)[0]


def known(profile, field, pattern):
    """A profile value run.sh is given; refused, without the value, when it is unknown or not of its shape."""
    v = sc.get_known(profile, field)
    if not isinstance(v, str) or v in (sc.UNKNOWN, ""):
        raise Refused(f"{profile['label']}'s {field} is unknown: record it with "
                      f"tools/station_char.py set {profile['label']} {field} VALUE")
    if not pattern.match(v):
        raise Refused(f"{profile['label']}'s {field} is not of a shape run.sh takes ({pattern.pattern})")
    return v


def radio_spec(data_file):
    """The radio's data file, parsed as a receive-only row's (transmit=False). Refused unless it is a set-only radio
    of the icom-pcr family whose CAT time has been measured."""
    (rd,) = sc.tools_import("radio_drivers")
    if not DATA_FILE_RE.match(data_file or ""):
        raise Refused("radio.data_file is not a data file in plans/radios")
    try:
        with open(os.path.join(sc.RADIOS_DIR, data_file), "rb") as f:
            spec = rd.parse_radio_file(f.read(), data_file, transmit=False)
    except OSError as e:
        raise Refused(f"plans/radios/{data_file} cannot be read ({e.strerror})") from None
    except rd.Refused as e:
        raise Refused(f"plans/radios/{data_file}: {e}") from None
    if spec["family"] != PCR_FAMILY or not rd.is_set_only(spec):
        raise Refused(f"plans/radios/{data_file} is not a set-only {PCR_FAMILY} radio")
    if spec["settle_s"].get("cat") is None:
        raise Refused(f"plans/radios/{data_file}'s settle_s.cat is not measured: run the receive-only walk first")
    if not NAME_RE.match(spec["model"]):
        raise Refused(f"plans/radios/{data_file}'s model is not a plain name")
    return spec


def set_token(name):
    """A chan line's label stem from a set's label: "TAS NVIS SOUTH" gives TAS-NVIS-SOUTH (ale-scan's token)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "SET"


EXTRA_FIELDS = (EXTRA_FILE, EXTRA_GROUPS, EXTRA_SERVICE)
OFF = (sc.UNKNOWN, "none")


def extra_named(profile):
    """True when the profile names any of the extra scan set's fields."""
    return any(sc.get_known(profile, f) not in OFF for f in EXTRA_FIELDS)


def extra_sets(profile):
    """(service, [(set label, [dial Hz, ...])]): the profile's opt-in extra scan groups (EXTRA_FILE, EXTRA_GROUPS,
    EXTRA_SERVICE), each group's channels read from the .qrg with tools/qrg_plan.py's parser, those of 1.6 MHz and
    up (qrg_plan's rule) within the driver's HF range, a dial an earlier set holds left to it. (None, []) when the
    profile names none (every field unknown or none). Refused, naming the field and never a frequency, when the
    fields are set in part, the service is not a service name, the file is not an absolute path or cannot be read,
    a label is not one of the .qrg's scan groups, or a group has no channel."""
    label = profile["label"]
    path, groups, service = (sc.get_known(profile, f) for f in EXTRA_FIELDS)
    if not extra_named(profile):
        return None, []
    if any(v in OFF for v in (path, groups, service)):
        raise Refused(f"{label}'s {', '.join(EXTRA_FIELDS)} are set together or not at all: record each with "
                      f"tools/station_char.py set {label} FIELD VALUE, or set every one to none")
    mp, rd, qp = sc.tools_import("merge_plan", "radio_drivers", "qrg_plan")
    if not mp.is_service(service):
        raise Refused(f"{label}'s {EXTRA_SERVICE} is not a service name")
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.normpath(path) != path:
        raise Refused(f"{label}'s {EXTRA_FILE} is not an absolute path")
    wanted = [w.strip() for w in groups.split(",")]
    if not all(SET_LABEL_RE.match(w) for w in wanted) or len({w.lower() for w in wanted}) != len(wanted):
        raise Refused(f"{label}'s {EXTRA_GROUPS} is not a list of distinct scan group labels, comma-separated")
    lo, hi = rd.FREQ_RANGE_HZ
    try:
        labels, channels = qp.parse_qrg(path)
    except OSError as e:
        raise Refused(f"{label}'s {EXTRA_FILE} cannot be read ({e.strerror})") from None
    sets, taken = [], set()
    for w in wanted:
        try:
            nums = qp.pick_groups(labels, [w])
        except SystemExit:
            raise Refused(f"{label}'s {EXTRA_GROUPS}: the .qrg has no scan group labelled {w!r}") from None
        name = labels[min(nums)].strip()
        if not SET_LABEL_RE.match(name):
            raise Refused(f"{label}'s {EXTRA_GROUPS}: the .qrg's label for {w!r} is not a plain label")
        dials = sorted({c["hz"] for c in channels if c["groups"] & nums and c["hz"] >= QRG_MIN_HZ
                        and lo <= c["hz"] <= hi} - taken)
        if not dials:
            raise Refused(f"{label}'s {EXTRA_GROUPS}: scan group {name!r} has no channel in the radio's HF range")
        taken.update(dials)
        sets.append((name, dials))
    return service, sets


def plan_sets_line(counts, chps):
    """"9 HFN + 6 TAS NVIS SOUTH = 15 channels, 2 ch/s": counts and labels only."""
    return (" + ".join(f"{n} {name}" for name, n in counts) + f" = {sum(n for _, n in counts)} channels, "
            f"{chps:g} ch/s")


def pcr_plan(spec, extra=(None, [])):
    """(plan lines, channels, scan rate, Td s, [(set label, channels)], listen s): the RTL plan's channels within the
    driver's HF range, and after them each extra set's channels (extra_sets: its service and sets), made an audio
    receiver's by merge_plan --audio-receiver as the walk's route (b) makes it, at the RTL plan's scan rate.
    Refused when CAT p95, settle and audio hand-over leave less than one 141B word in Td, or the plan does not merge."""
    mp, rd, qp = sc.tools_import("merge_plan", "radio_drivers", "qrg_plan")
    path = os.path.join(REPO, sc.SCAN_PLAN)
    lo, hi = rd.FREQ_RANGE_HZ
    try:
        with open(path, encoding="utf-8") as f:
            svc = next((ln.split()[1] for ln in f if ln.split()[:1] == ["service"] and len(ln.split()) == 2), None)
        if svc is None:
            raise Refused(f"{sc.SCAN_PLAN} names no service")
        plan = mp.read_plan(path, svc)
        plan["dials"] = [hz for hz in plan["dials"] if lo <= hz <= hi]
        plan["chan"] = {hz: v for hz, v in plan["chan"].items() if lo <= hz <= hi}
        if not plan["scan_rate"]:
            raise Refused(f"{sc.SCAN_PLAN} has no scan_rate line")
        plans, set_of = [plan], {}
        xsvc, extras = extra
        if extras:
            if xsvc == svc:
                raise Refused(f"{EXTRA_SERVICE} is the scan plan's own service: the extra scan groups are another "
                              "service's")
            more = {"service": xsvc, "path": EXTRA_FILE, "rate": None, "bw_khz": None, "dwell": None,
                    "scan_rate": None, "dials": [], "keep": [], "chan": {}, "audio": False}
            for name, dials in extras:
                stem = set_token(name)
                for i, hz in enumerate(dials, 1):
                    more["dials"].append(hz)
                    more["chan"][hz] = (f"{stem}-{i}", [])
                    set_of[hz] = name
            plans.append(more)
        lines, _ = mp.merge(plans, audio_receiver=True)
    except (OSError, mp.PlanError) as e:
        raise Refused(f"the scan plan does not make an audio receiver's plan: {e}") from None
    td = 1.0 / plan["scan_rate"]
    settle = spec["settle_s"]
    listen = td - (max(settle["cat"], 0.0) + settle["after_set"] + settle["handover"])
    if listen < qp.TRW_S:
        raise Refused(f"Td {td * 1e3:.0f} ms - (CAT p95 {settle['cat'] * 1e3:.0f} ms + settle "
                      f"{settle['after_set'] * 1e3:.0f} ms + audio hand-over {settle['handover'] * 1e3:g} ms) = "
                      f"{listen * 1e3:.0f} ms of audio, under one word (Trw "
                      f"{qp.TRW_S * 1e3:.0f} ms): this scan rate cannot be kept on this radio")
    lines[0] = (f"# ale-scan plan: {sc.SCAN_PLAN}'s channels"
                + (f" and the station's extra scan groups (service {xsvc})" if extras else "")
                + " for an audio receiver (tools/tester_scan.py, tools/merge_plan.py --audio-receiver)")
    chan = [ln.split() for ln in lines if ln.startswith("chan ")]
    counts = [(BASE_SET, sum(1 for c in chan if c[3] == svc))]
    counts += [(name, sum(1 for c in chan if c[3] == xsvc and set_of.get(int(c[1])) == name))
               for name, _ in extras]
    return lines, len(chan), plan["scan_rate"], td, counts, listen


def rtl_sets():
    """The RTL-SDR plan's plan_sets line, from its chan and scan_rate lines."""
    try:
        with open(PLAN, encoding="utf-8") as f:
            words = [ln.split() for ln in f]
    except OSError as e:
        raise Refused(f"{sc.SCAN_PLAN} cannot be read ({e.strerror})") from None
    rate = next((w[1] for w in words if w[:1] == ["scan_rate"] and len(w) == 2), None)
    try:
        chps = float(rate)
    except (TypeError, ValueError):
        raise Refused(f"{sc.SCAN_PLAN} has no scan_rate line") from None
    return plan_sets_line([(BASE_SET, sum(1 for w in words if w[:1] == ["chan"]))], chps)


def receiver(profile):
    """What install puts on the station for the profile's receiver: a dict with kind ("icom-pcr" or "rtl-sdr"),
    name, files (repo paths besides ale-scan and deploy/tester-scan), writes ({station name: text}), conf (the
    receiver.conf text, which may hold the station's CAT port and audio device) and plan (a summary line). The
    radio wins over an RTL-SDR. Refused when the profile names neither, or the radio lacks what run.sh needs."""
    label = profile["label"]
    if profile["radio"]["family"] == PCR_FAMILY:
        spec = radio_spec(profile["radio"]["data_file"])
        port = known(profile, "cat.port", CAT_PORT_RE)
        device = known(profile, "sound_card.device", AUDIO_DEVICE_RE)
        extra = extra_sets(profile)
        lines, chans, rate, td, counts, listen = pcr_plan(spec, extra)
        sets = plan_sets_line(counts, rate)
        marking = MARKING if extra[1] else None  # the .qrg's channels are CUI
        data_file = profile["radio"]["data_file"]
        helper = [os.path.join(REPO, "tools", f"{m}.py") for m in sorted(sc.tool_closure(PCR_HELPER, deep=True))]
        conf = "".join(f"{k} {v}\n" for k, v in (
            ("source", "cat-audio"), ("name", spec["model"]), ("plan", PCR_PLAN), ("plan_sets", sets),
            ("data_file", data_file), ("cat_port", port), ("audio_device", device))
            + ((("marking", marking),) if marking else ()))
        mark = MARK_LINE if marking else ""  # the plan holds the .qrg's frequencies: it needs the mark most
        return {"kind": PCR_FAMILY, "name": spec["model"], "marking": marking,
                "files": helper + [os.path.join(sc.RADIOS_DIR, data_file)],
                "writes": {PCR_PLAN: mark + "\n".join(lines) + "\n"}, "conf": mark + conf, "sets": sets,
                "plan": f"{PCR_PLAN}: {sets} (Td {td * 1e3:.0f} ms, "
                        f"listen {listen * 1e3:.0f} ms, cycle {chans * td:g} s)"}
    if profile["receiver"]["kind"] == "rtl-sdr":
        if extra_named(profile):
            raise Refused(f"{label}'s {', '.join(EXTRA_FIELDS)} are for the {PCR_FAMILY} receiver only: set every "
                          "one to none for an RTL-SDR")
        sets = rtl_sets()
        conf = "".join(f"{k} {v}\n" for k, v in (
            ("source", "rtlsdr"), ("name", RTL_NAME), ("plan", os.path.basename(sc.SCAN_PLAN)), ("plan_sets", sets)))
        return {"kind": "rtl-sdr", "name": RTL_NAME, "marking": None, "files": [PLAN], "writes": {}, "conf": conf,
                "sets": sets,
                "plan": f"{os.path.basename(sc.SCAN_PLAN)}: {sets} (the RTL-SDR's plan)"}
    raise Refused(f"{label}'s radio.family is {profile['radio']['family']} and its receiver.kind is "
                  f"{profile['receiver']['kind']}: neither {PCR_FAMILY} nor rtl-sdr")


def ssh_argv(host, cmd):
    return ["ssh", *sc.SSH_OPTS, check_host(host), cmd]


def scp_argv(host, files):
    return ["scp", "-q", "-p", *sc.SSH_OPTS, *files, f"{check_host(host)}:{REMOTE_DIR}/"]


def remote(host, cmd, what):
    """One ssh step; its exit code and its last line of output. Its other output is not printed."""
    rc, said = sc.ssh_step(ssh_argv(host, cmd), what, capture=True)
    lines = said.strip().splitlines()
    return rc, (lines[-1].strip() if lines else "")


def unreachable(rc, doing):
    if rc == 255:
        return Refused(f"the station cannot be reached over ssh (exit {rc})")
    return Refused(f"{doing} failed (ssh exit {rc})")


def stop(host):
    """Stops the long-running scanner, its runner and its page. Returns "stopped", "not running" or "not
    installed"; refused when ssh fails or something still holds the lock."""
    rc, said = remote(host, STOP, "stop")
    if rc == 0 and said in ("stopped", "not running", "not installed"):
        return said
    if rc == 3:
        raise Refused("the station's long-running scanner did not stop")
    raise unreachable(rc, "stopping the long-running scanner")


def start(host):
    """Starts run.sh unless it is running. Returns "started" or "already running"; refused otherwise."""
    rc, said = remote(host, START, "start")
    if rc == 0 and said in ("started", "already running"):
        return said
    if rc == 4:
        raise Refused("the long-running scanner is not installed on the station")
    if rc == 3:
        raise Refused("run.sh did not take its lock on the station")
    raise unreachable(rc, "starting the long-running scanner")


def status(host):
    """installed, running, scanner (yes or no), listening ("yes" or "no: WHY, since UTC"), receiver
    (receiver.conf's name, or unknown), plan (receiver.conf's plan_sets, or unknown), log (bytes), page (ok,
    unreachable or not ok) and marking ("CUI", or None when receiver.conf carries no marking line)."""
    rc, said = sc.ssh_step(ssh_argv(host, STATUS), "status", capture=True)
    if rc != 0:
        raise unreachable(rc, "reading the scanner's status")
    got = {}
    for line in said.splitlines():
        key, _, val = line.strip().partition(" ")
        got[key] = val
    out = {"installed": got.get("installed") if got.get("installed") in ("yes", "no") else "unknown"}
    if out["installed"] != "yes":
        return out
    for key in ("running", "scanner"):
        out[key] = got.get(key) if got.get(key) in ("yes", "no") else "unknown"
    said = got.get("listening", "")
    out["listening"] = said if LISTENING_RE.match(said) else "no: the station's answer was not readable"
    out["receiver"] = got.get("receiver") if NAME_RE.match(got.get("receiver", "")) else "unknown"
    out["plan"] = got.get("plan_sets") if PLAN_SETS_RE.match(got.get("plan_sets", "")) else "unknown"
    out["log"] = got.get("log") if re.fullmatch(r"\d{1,15}", got.get("log", "")) else "unknown"
    page = got.get("page", "")
    out["page"] = page if page in ("ok", "unreachable") else "not ok"
    out["marking"] = MARKING if got.get("marking") == MARKING else None
    return out


def remote_input(host, cmd, data, what):
    """One ssh step with data on its stdin; its exit code and its last line of output."""
    rc, said = sc.ssh_input(ssh_argv(host, cmd), data, sc.SSH_STEP_TIMEOUT_S)
    lines = said.strip().splitlines()
    return rc, (lines[-1].strip() if lines else "")


def payload(host, rx):
    """(files copied with scp, {station name: text} written over ssh's stdin), in install's order."""
    files = [sc.scan_binary(host)] + rx["files"] + [RUNNER, LOG_WRITER, VIEW]
    for f in files[1:]:
        if not os.path.isfile(f):
            raise Refused(f"{os.path.relpath(f, REPO)} is missing")
    return files, {**rx["writes"], RECEIVER_CONF: rx["conf"]}


def install(host, out=print, label="station", rx=None, dry_run=False):
    """Copies ale-scan, the receiver's files, runner, log writer and local page to ~/ale-scan, writes the plan and
    receiver.conf, sets the @reboot line, and (re)starts run.sh. rx: receiver(profile). dry_run: the payload only."""
    check_host(host)
    if rx is None:
        raise Refused("no receiver was chosen")
    files, writes = payload(host, rx)
    names = [os.path.basename(f) for f in files]
    if dry_run:
        out(f"{label}: dry run: receiver {rx['name']} ({rx['kind']}); nothing on the station changes")
        for f in files:
            out(f"{label}: would copy {os.path.basename(f)} from {f}")
        for name in writes:
            out(f"{label}: would write {name}" + (f" ({rx['plan']})" if name == PCR_PLAN else
                                                 " (mode 0600: source, name, plan, plan_sets" +
                                                 (", data_file, cat_port, audio_device" if rx["kind"] == PCR_FAMILY
                                                  else "") + (", marking" if rx.get("marking") else "") + ")"))
        if rx.get("marking"):
            out(f"{label}: marking {rx['marking']}")
        out(f"{label}: plan {rx['plan']}")
        return
    was = stop(host)
    out(f"{label}: {'stopped the running scanner' if was == 'stopped' else was}")
    rc, said = remote(host, PREP, "prep")
    if rc != 0 or said != "ready":
        raise unreachable(rc, "making ~/ale-scan")
    rc = sc.ssh_step(scp_argv(host, files), "copy")[0]
    if rc != 0:
        raise Refused(f"copying the scanner's files to the station failed (scp exit {rc})")
    out(f"{label}: copied {', '.join(names[:-1])} and {names[-1]} to ~/{REMOTE_DIR}")
    for name, text in writes.items():
        rc, said = remote_input(host, put_cmd(name), text, "write")
        if rc != 0 or said != "written":
            raise unreachable(rc, f"writing {name}")
    out(f"{label}: wrote {' and '.join(writes)}; receiver {rx['name']}; plan {rx['plan']}"
        + (f"; marking {rx['marking']}" if rx.get("marking") else ""))
    rc, said = remote(host, CRON, "cron")
    if rc != 0 or said not in ("cron kept", "cron set"):
        raise unreachable(rc, "setting the @reboot crontab line")
    out(f"{label}: {said.replace('cron', 'crontab @reboot line')}")
    out(f"{label}: {start(host)}; the page is http://<the station's LAN address>:{PORT}/ or "
        f"http://<hostname>.local:{PORT}/ from the tester's home network, http://127.0.0.1:{PORT}/ on the station")


def main(argv=None, out=print):
    ap = argparse.ArgumentParser(prog="tester_scan.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--private-root", default=None)
    ap.add_argument("--testers-root", default=None)
    ap.add_argument("cmd", choices=("install", "status", "stop", "start"))
    ap.add_argument("--dry-run", action="store_true", help="install only: show the payload; change nothing")
    ap.add_argument("label")
    try:
        a = ap.parse_args(argv)
    except SystemExit as x:
        return 0 if x.code == 0 else 2
    try:
        if a.dry_run and a.cmd != "install":
            raise Refused("--dry-run is for install only")
        host, profile = station(sc.station_root(a.label, a.private_root, a.testers_root), a.label)
        if a.cmd == "install":
            install(host, out, a.label, receiver(profile), a.dry_run)
        elif a.cmd == "stop":
            out(f"{a.label}: {stop(host)}")
        elif a.cmd == "start":
            out(f"{a.label}: {start(host)}")
        else:
            got = status(host)
            out(f"{a.label}: installed {got['installed']}")
            if got["installed"] == "yes":
                out(f"{a.label}: running {got['running']}")
                out(f"{a.label}: scanner {got['scanner']}")
                out(f"{a.label}: listening {got['listening']}")
                out(f"{a.label}: receiver {got['receiver']}")
                out(f"{a.label}: plan {got['plan']}")
                out(f"{a.label}: log {got['log']} bytes")
                out(f"{a.label}: page /healthz {got['page']}")
                if got["marking"]:
                    out(f"{a.label}: marking {got['marking']}")
                if got["listening"] != "yes":
                    return 3
    except Refused as x:
        out(f"refused: {x}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
