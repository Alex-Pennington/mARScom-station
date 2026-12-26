#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 6's station step, fixed-channel RLSU and 5066 ARQ both ways, a walk on the stations' kiosks into the dummy
loads (docs/ale3g.md, "The choice 6 RLSU step"). scripts/test-menu.sh runs it in choice 6 after the stage 5 step.

  python3 -I tools/rlsu_leg.py [--bare-from DIR] [--state-dir DIR]

Alex, 2026-12-03, in the question dialog: stages 5 and 6 are scripted steps of choice 6 ("Script both"). A station runs
RLSU alongside ale-link (2G) only while gale-rx.conf sets ale-rlsu-addresses (tools/ale_ctl.py), and gale-rx reads
its conf at start, so the step switches both stations to RLSU and back. No value is typed by anyone: each is derived
from what the stations already hold, and written on saga to the step's own folder (STATE_DIR/<station>/), never to the
bare files: the step pushes its values to the station itself, the deploy ships none of them, and --fresh refuses any
bare file the station map gives no place (choice 6, 2026-12-04: the step's files there refused the next --fresh). In
order:
  1. Derived before the RLSU switch (a value whose source cannot be read refuses, exit 2, naming it):
     - the RLSU address map: each station's address in the run's service (the bare files' T2 env, as the ALE leg reads
       them) to its Appendix C address. Neither 141B Appendix C nor ale_rlsu.py gives a rule from an operator address,
       so it is assigned in sorted station order from 1 (gangleri 1, har 2: each station's own station digit too);
     - the channel: both stations' transmitters' channel now (the controllers' status; the channel T3 parks both on and
       the ALE leg's reverse call is made on), which must be the same at both; its index is its place in the service's
       channel table of record in the bare files (channels/<service>.json), which must be the same at both;
     - busy-dbfs: each station's receive noise, measured now with ale_rlsu.py's own measure: its decoder's 40 ms block
       levels (ale3g-decode --bw0-levels) on the station's live stream for NOISE_S, the NOISE_PERCENTILE-th percentile,
       with ALE answers off on both stations first so that neither keys; plus the busy margin ale-link's level detector
       uses (its busy_db in status.ale.rx_level, ale-link --busy-db). If either station lacks a margin or order lead,
       walk the ALE leg's call and end key both ways for levels and answer timings, then read status again.
       No audio leaves the station. Not ale-link's floor: on a radio head that follows the receive audio during the
       station's own key, 10 dB under the channel's noise on Har (choice 6, 2026-12-04), and the threshold it gave
       read Har's channel busy throughout, so neither RLSU call could link;
     - order-lead-ms: each station's measured time from the controller's order to the start of its audio, the median
       over the ALE answers it made this run (status.ale.last, the answer's gate, send, PTT and play phases), rounded
       up to the next ms. Every controller runs ale_rlsu.py with --prepare-reply (ale_ctl.py start): the reply is
       ordered at once and keyed at its time, by gale-key (rlsu_gate) or, on a radio head, by the controller's answer to
       draws-txwav's go? (gale_rx.py unit_rlsu_release). So the lead is unused, and no bound applies to it;
     - ale-rlsu-generator and -decoder: where the station's deploy map installs ale3g-gen and ale3g-decode.
  2. The step's files written (mode 600): STATE_DIR/<station>/ale-rlsu.conf (the six keys) and
     STATE_DIR/<station>/ale-rlsu-addresses.json, a record of what this run sent; nothing reads them back.
  3. Each station switched on: its gale-rx.conf copied to gale-rx.conf.pre-rlsu (kept as the original when an earlier
     run left one), the six keys merged in, the address map beside it, gale-rx restarted; ale_rlsu.py must run within
     60 s, and the controller answer with its 5066 node ready.
  4. For each direction (Gangleri calls Har, then Har calls Gangleri): the called station's ALE answers turned off and
     granted again from its kiosk, SETTINGS > STEPS > ALE ANSWER (the restarted controller holds no grant).
     Gangleri first places and releases a 2G link to Har with both modems connected. Then the RLSU call
     from the caller's BOOK, which must link; on both controllers a new linked outcome with protocol rlsu, and the
     responder's measured reply_ms within 828-1,012 ms (141B Notice 1 C.5.2.4.2.10: 920 ms +-10%), a missing outcome or
     timing value failing; one message from the caller's kiosk with 5066 ARQ and its receipt from the other's, both to
     Delivered by 5066 ARQ (roundtrip.spec.ts, "ALE leg: a message by ARQ on the link", SIS delivery); then BOOK r, y on
     the caller, and both controllers' links clear within 45 s before the next direction.
  5. Whatever happened: ALE answers off on both stations and read back off (standing_off, steps); then each station's
     gale-rx.conf put back from its copy, the address map removed, gale-rx restarted, and the conf read back byte for
     byte as before (its sha256), ale_rlsu.py not running and ale-link running again. Anything not back fails the step.
Every call and address is masked in every line.

Exit 0 pass, 1 fail (any check, or anything not restored), 2 refused before anything was changed, 3 driver error. It
asks nothing (ROADMAP 4.1 rule 13).
"""
import argparse
import base64
import datetime
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from test_service import LEG_SCAN_PY  # noqa: E402
import ale_off  # noqa: E402
import mode_table  # noqa: E402

PAIR = ("gangleri", "har")
PROTOCOL = "rlsu"
REPLY_MIN_MS, REPLY_MAX_MS = 828, 1012          # 141B Notice 1 C.5.2.4.2.10 and .10.2: 920 ms +-10%
LSB_DBFS = 20 * math.log10(32768)               # ale-link's level is dB over one LSB squared (src/ale_link.h Level)
ORDER_LEAD_MAX_MS = 252.0                       # ale_rlsu.py ORDER_LEAD_MAX_MS, pinned by the test
BUSY_RANGE = (-120.0, 0.0)                      # ale_rlsu.py's range for --busy-dbfs
CHANNEL_MAX = 127                               # ale_rlsu.py's range for --channel
ADDRESS = re.compile(r"[A-Z0-9]{1,15}")         # ale_rlsu.py ADDRESS
ADDRESS_MAX = 60 * 32                           # ale_rlsu.py: an Appendix C address is below this
SCAN_DIR = "~/greybeard-ale/local/scan"   # the scanner's switches (wwv-off, wwv-defer-once)
PRIVATE = "~/.local/share/greybeard-ale/private/rx-sched"   # gale-rx.conf's folder on both stations (the maps)
CONF, BACKUP, ADDR_FILE = "gale-rx.conf", "gale-rx.conf.pre-rlsu", "ale-rlsu-addresses.json"
STATE_DIR = os.path.expanduser("~/.local/share/greybeard-ale/rlsu-leg")   # the step's own files, never bare files
KEYS = ("ale-rlsu-addresses", "ale-rlsu-generator", "ale-rlsu-decoder", "ale-rlsu-channel", "ale-rlsu-busy-dbfs",
        "ale-rlsu-order-lead-ms")
PROGRAMS = {"ale-rlsu-generator": "ale3g-gen", "ale-rlsu-decoder": "ale3g-decode"}
SWITCH_S = 60          # gale-rx's restart until ale_rlsu.py (or ale-link) runs and the controller answers (rule 5)
CLEAR_S = 45           # both links clear before the next direction (fixed-channel release is local; the peer ages out)
NOISE_S = 5            # seconds of the live stream read for the receive noise (measure_noise)
NOISE_PERCENTILE = 10  # the low percentile of its 40 ms blocks taken as the noise: a far burst in the window is ignored
NOISE_BLOCKS_MIN = 50  # 2 s of 40 ms blocks, at least, or the measure is refused
NOISE_LAG_FILE = "ale-rx-lag.json"  # ale_ctl.py LAG_FILE: the --lag-file that marks ale-link's own feed


class Refused(Exception):
    """Refused before anything was changed (exit 2)."""


# ---- the values, derived -----------------------------------------------------------------------------------------

def address_map(addrs):
    """{address: Appendix C address}: sorted station order from 1. Refused when an address is not one ale_rlsu.py
    takes, or two stations share one."""
    out = {}
    for i, st in enumerate(sorted(addrs), 1):
        a = addrs[st]
        if not a or not ADDRESS.fullmatch(a):
            raise Refused(f"{st}: its address in the bare files' T2 env is not an RLSU address (A-Z, 0-9, 1 to 15)")
        if a in out:
            raise Refused("two stations share one address in the bare files' T2 env")
        out[a] = i
    if max(out.values()) >= ADDRESS_MAX:
        raise Refused("too many stations for the RLSU address space")
    return out


def channel_index(sets, service, labels):
    """The Appendix C traffic channel index: the place of the stations' common channel (labels: {station: its
    transmitter's channel now}) in the service's channel table of record in the bare files. Refused with which."""
    got = {st: v for st, v in labels.items() if v}
    if len(got) != len(labels):
        raise Refused(f"{', '.join(st for st in labels if not labels[st])}: its controller's status names no channel "
                      f"for its transmitter")
    if len(set(got.values())) != 1:
        raise Refused("the stations' transmitters are not on one channel now (each controller's status)")
    label = next(iter(got.values()))
    idx = {}
    for st in labels:
        name = f"channels/{service}.json"
        raw = (sets.get(st) or {}).get(name)
        if raw is None:
            raise Refused(f"{st}: no bare file {name}")
        try:
            rows = json.loads(raw).get("channels") or []
        except (ValueError, AttributeError):
            raise Refused(f"{st}: the bare file {name} does not read as a channel table") from None
        names = [r.get("label") for r in rows if isinstance(r, dict)]
        if label not in names:
            raise Refused(f"{st}: the transmitter's channel is not in the bare file {name}")
        row = next(r for r in rows if isinstance(r, dict) and r.get("label") == label)
        if any(row.get(flag, True) is not True for flag in ("ale_2g", "ale_3g")):
            raise Refused(f"{st}: the common channel must allow both 2G and 3G ALE")
        idx[st] = names.index(label)
    if len(set(idx.values())) != 1:
        raise Refused("the channel's place differs between the stations' channel tables")
    n = next(iter(idx.values()))
    if n > CHANNEL_MAX:
        raise Refused(f"the channel's index {n} is past {CHANNEL_MAX}")
    return n


def noise_dbfs(levels):
    """The channel's receive noise in dBFS: the NOISE_PERCENTILE-th percentile of the 40 ms block levels ale3g-decode
    --bw0-levels read on the station's live stream (measure_noise), the measure ale_rlsu.py compares with --busy-dbfs.
    Refused when too few blocks were read."""
    got = sorted(x for x in levels or [] if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x))
    if len(got) < NOISE_BLOCKS_MIN:
        raise Refused(f"the receive noise could not be measured: {len(got)} blocks of 40 ms read from the live stream, "
                      f"under {NOISE_BLOCKS_MIN}")
    return got[min(len(got) - 1, len(got) * NOISE_PERCENTILE // 100)]


def busy_margins(rx_level):
    return sorted(x["busy_db"] for x in rx_level or [] if isinstance(x, dict)
                  and isinstance(x.get("busy_db"), (int, float)) and not isinstance(x.get("busy_db"), bool))


def busy_dbfs(noise, rx_level):
    """The channel-busy threshold in dBFS: the measured receive noise (noise_dbfs) plus the median busy margin
    ale-link's level detector uses (its busy_db in status.ale.rx_level, ale-link --busy-db). Not ale-link's floor: on a
    radio head the floor follows the receive audio during the station's own key, about 10 dB under the channel's noise
    on Har (2026-12-04), and a threshold under the noise reads the channel busy for ever. Refused when no margin is
    known."""
    margins = busy_margins(rx_level)
    if not margins:
        raise Refused("no busy margin known: status.ale.rx_level has no numeric busy_db")
    v = round(noise + margins[len(margins) // 2], 1)
    if not BUSY_RANGE[0] <= v <= BUSY_RANGE[1]:
        raise Refused(f"the busy threshold works out to {v} dBFS, outside {BUSY_RANGE[0]:g}..{BUSY_RANGE[1]:g}")
    return v


ORDER_PHASES = ("answer_gate_ms", "answer_send_ms", "answer_ptt_ms", "answer_play_ms")


def order_leads(last):
    leads = []
    for e in last or []:
        if not isinstance(e, dict) or e.get("role") != "called":
            continue
        terms = [e.get(k) for k in ORDER_PHASES]
        if not isinstance(e.get("answer_play_ms"), (int, float)) and not isinstance(e.get("answer_ptt_ms"), (int, float)):
            continue
        leads.append(sum(t for t in terms if isinstance(t, (int, float))))
    return leads


def order_lead_ms(last, head=True):
    """The order lead from a controller's status.ale.last: the median over its answers of the order to the audio's
    start (the gate, send, PTT and play phases it measured), rounded up. Refused when none was measured, or, with head
    (a reply ordered after the traffic listen: ale_rlsu.py without --prepare-reply), when it is over ale_rlsu.py's
    ORDER_LEAD_MAX_MS. derive passes head=False: every controller prepares its reply and never uses the lead."""
    leads = order_leads(last)
    if not leads:
        raise Refused("no order lead measured: status.ale.last holds no answer with play or PTT timing")
    leads.sort()
    v = math.ceil(leads[len(leads) // 2])
    if v < 0 or (head and v > ORDER_LEAD_MAX_MS):
        raise Refused(f"the measured order lead {v} ms is over ale_rlsu.py's {ORDER_LEAD_MAX_MS:g} ms for a radio head: "
                      f"ordered after the traffic listen, its RLSU reply could never start inside "
                      f"{REPLY_MIN_MS}-{REPLY_MAX_MS:,} ms")
    return v


def map_programs(station, repo=REPO):
    """Require all three modem programs and return the two RLSU configuration paths."""
    import deploy_station as ds
    path = os.path.join(repo, "deploy", "stations", f"{station}.map")
    try:
        lines = ds.load_map(path, ds.station_config(repo)).splitlines()
    except ds.MapError as ex:
        raise Refused(str(ex)) from ex
    except OSError as ex:
        raise Refused(str(ex)) from None
    out = {}
    for key, prog in dict(PROGRAMS, link="ale-link").items():
        dest = next((x.split()[1] for x in lines if x.split()[:1] == ["build"] and len(x.split()) > 2
                     and x.split()[2] == f"greybeard-ale:build/{prog}"), None)
        if not dest:
            raise Refused(f"{station}: its deploy map installs no {prog}")
        if key != "link":
            out[key] = dest
    return out


# Run on an installed station in bash, with the program names as its arguments: each one's path as the controller's
# settings name it, else beside the ale-link the settings name, else in ~/greybeard-ale's bin or build.
INSTALLED_PROGRAMS_SH = r"""
C=$HOME/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf
set_in_conf() { sed -n "s/^$1[[:space:]]*=[[:space:]]*//p" "$C" 2>/dev/null | tail -n 1; }
link=$(set_in_conf ale-link)
link=${link/#\~/$HOME}
for pair in "$@"; do
    key=${pair%%:*} prog=${pair#*:}
    p=$(set_in_conf "$key")
    p=${p/#\~/$HOME}
    if [ -z "$p" ]; then
        for d in ${link:+"$(dirname "$link")"} "$HOME/greybeard-ale/bin" "$HOME/greybeard-ale/build"; do
            [ -x "$d/$prog" ] && { p=$d/$prog; break; }
        done
    fi
    if [ -n "$p" ] && [ -x "$p" ]; then echo "$key=${p/#$HOME/\~}"; else echo "missing=$prog"; fi
done
"""


def installed_programs(station, run=None):
    """map_programs for a station set up by scripts/install.sh: the modem paths from its installed layout."""
    import station_read
    wanted = dict(PROGRAMS, **{"ale-link": "ale-link"})
    cmd = "bash -c " + shlex.quote(INSTALLED_PROGRAMS_SH) + " programs " + " ".join(f"{k}:{v}" for k, v in wanted.items())
    rc, out = (run or station_read.on)(station, cmd)
    got = [ln.split("=", 1) for ln in out.splitlines() if "=" in ln]
    missing = [v for k, v in got if k == "missing"]
    found = {k: v for k, v in got if k in PROGRAMS}
    if rc != 0 or len(found) + len(missing) < len(PROGRAMS):
        raise Refused(f"NOT RUN: the installed layout on {station} cannot be read")
    if missing:
        raise Refused(f"NOT RUN: the installation on {station} has no {', '.join(missing)}")
    return found


def transmit_channel(status):
    return next((r.get("radioChannel") for r in status.get("radios") or [] if isinstance(r, dict) and r.get("transmit")),
                None)


def derive(sets, service, addrs, statuses, noise, repo=REPO, programs=None):
    """{station: {key: value}} and the address map, from the bare files, the controllers' status, each station's
    measured receive noise in dBFS (noise: {station: noise_dbfs}) and the maps."""
    amap = address_map(addrs)
    chan = channel_index(sets, service, {st: transmit_channel(statuses[st]) for st in addrs})
    out = {}
    for st in addrs:
        ale = statuses[st].get("ale") or {}
        try:
            busy = busy_dbfs(noise[st], ale.get("rx_level"))
            # Every controller prepares its reply (ale_ctl.py start passes --prepare-reply, a radio head's too), so
            # ale_rlsu.py never uses the lead and the radio head's bound does not apply.
            lead = order_lead_ms(ale.get("last"), head=False)
        except Refused as e:
            raise Refused(f"{st}: {e}") from None
        out[st] = dict((programs or {}).get(st) or map_programs(st, repo), **{"ale-rlsu-addresses": f"{PRIVATE}/{ADDR_FILE}",
                                                  "ale-rlsu-channel": str(chan), "ale-rlsu-busy-dbfs": f"{busy:g}",
                                                  "ale-rlsu-order-lead-ms": str(lead)})
    return out, amap


def conf_text(values):
    return "# RLSU for choice 6's stage 6 step (tools/rlsu_leg.py): derived, never typed; merged into gale-rx.conf\n" + \
        "".join(f"{k} = {values[k]}\n" for k in KEYS)


def write_state(state, station, values, amap):
    """The station's derived RLSU files under STATE/<station>/ (mode 600), the step's own folder and not the bare
    files, which --fresh checks against the station map; their paths."""
    if re.fullmatch(r"[A-Za-z0-9_.-]+:.+", state):
        raise Refused(f"the step's folder is not a local folder ({state}): the derived RLSU files cannot be written")
    d = os.path.join(state, station)
    os.makedirs(d, mode=0o700, exist_ok=True)
    paths = []
    for name, text in (("ale-rlsu.conf", conf_text(values)), (ADDR_FILE, json.dumps(amap, sort_keys=True) + "\n")):
        p = os.path.join(d, name)
        tmp = p + ".part"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
        paths.append(p)
    return paths


# ---- the switch, on the station -----------------------------------------------------------------------------------

# Run on the station (python3 -I -), with its data in the script's own text, never in a process's arguments.
SWITCH_PY = LEG_SCAN_PY + r'''
import base64, hashlib, json, os, re, shutil, subprocess, sys, time
ARGS = json.loads(base64.b64decode("__ARGS__"))
X = os.path.expanduser
P = X(ARGS["private"])
conf, bak, amap = (os.path.join(P, n) for n in (ARGS["conf"], ARGS["backup"], ARGS["addr_file"]))
def say(**k):
    print(json.dumps(k)); sys.exit(0 if k.get("ok") else 1)
def running(pat):
    return subprocess.run(["pgrep", "-f", pat], capture_output=True).returncode == 0
def restart_wait(want):
    why = leg_scan(X(ARGS["scan_dir"]))
    if why:
        return why
    # reset-failed first: the run's earlier restarts of gale-rx must not trip its start limit (#202)
    subprocess.run(["sudo", "-n", "systemctl", "reset-failed", "gale-rx"], capture_output=True, text=True, timeout=60)
    r = subprocess.run(["sudo", "-n", "systemctl", "restart", "gale-rx"], capture_output=True, text=True, timeout=60)
    if r.returncode:
        held = subprocess.run(["sudo", "-n", "systemctl", "show", "-p", "Result", "-p", "ActiveState", "gale-rx"],
                              capture_output=True, text=True, timeout=60).stdout.split()
        return "gale-rx did not restart: " + (r.stderr or r.stdout).strip()[-200:] + "; systemd holds " + " ".join(held)
    end = time.time() + ARGS["wait_s"]
    while time.time() < end:
        if want():
            return ""
        time.sleep(1)
    return "not within %d s of gale-rx's restart" % ARGS["wait_s"]
def sha(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()
if ARGS["op"] == "on":
    if not os.path.isfile(conf):
        say(ok=False, why="no gale-rx.conf")
    kept = os.path.exists(bak)
    if not kept:
        shutil.copy2(conf, bak)
    with open(bak, encoding="utf-8") as f:
        text = f.read()
    keep = [x for x in text.splitlines() if not re.match(r"\s*ale-rlsu-[a-z-]+\s*=", x)]
    vals = {k: os.path.expanduser(v) if v.startswith("~") else v for k, v in ARGS["values"].items()}
    new = "\n".join(keep).rstrip("\n") + "\n" + "".join("%s = %s\n" % (k, vals[k]) for k in ARGS["keys"])
    for path, body in ((amap, ARGS["amap"]), (conf, new)):
        tmp = path + ".part"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)
    why = restart_wait(lambda: running("ale_rlsu\\.py"))
    say(ok=not why, why=why or "ale_rlsu.py runs", original_sha=sha(bak), kept_backup=kept)
else:
    if not os.path.exists(bak):
        with open(conf, encoding="utf-8") as f:
            has = any(re.match(r"\s*ale-rlsu-[a-z-]+\s*=", x) for x in f)
        say(ok=not has, why="no copy to put back" + ("; gale-rx.conf still sets RLSU" if has else ", and none is needed"),
            sha=sha(conf), restarted=False)
    os.replace(bak, conf)
    if os.path.exists(amap):
        os.remove(amap)
    why = restart_wait(lambda: not running("ale_rlsu\\.py") and running("ale-link --self"))
    say(ok=not why, why=why or "ale-link runs, ale_rlsu.py does not", sha=sha(conf), restarted=True)
'''


def switch(station, op, values=None, amap=None, run=subprocess.run):
    """The station's switch, on (op "on") or back (op "off"), over ssh; its JSON answer ({"ok": ...})."""
    args = {"op": op, "private": PRIVATE, "conf": CONF, "backup": BACKUP, "addr_file": ADDR_FILE, "keys": list(KEYS),
            "scan_dir": SCAN_DIR, "values": values or {}, "amap": json.dumps(amap or {}, sort_keys=True) + "\n", "wait_s": SWITCH_S}
    script = SWITCH_PY.replace("__ARGS__", base64.b64encode(json.dumps(args).encode()).decode())
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station, "python3", "-I", "-"]
    p = run(argv, input=script, capture_output=True, text=True, timeout=SWITCH_S + 180)
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "why": f"no answer (ssh exit {p.returncode}: {(p.stderr or '').strip()[-200:]})"}


# ---- the receive noise, read on the station -----------------------------------------------------------------------

# Run on the station (python3 -I -), read only: ale-link's own feed (live_110a.py cat with the controller's
# --lag-file) names the live stream; a second live_110a.py cat joins the same group with no lag or clock file, into
# the decoder ale_rlsu.py runs (--bw0-stream 48000 --bw0-levels), for wait_s seconds. Nothing is written to disk, and
# no audio leaves the station: only the block levels are printed. The stream's group, port and interface are never.
MEASURE_PY = r'''
import base64, json, os, select, subprocess, sys, time
ARGS = json.loads(base64.b64decode("__ARGS__"))
def say(**k):
    print(json.dumps(k)); sys.exit(0 if k.get("ok") else 1)
feed = None
try:
    pids = sorted(os.listdir(ARGS["proc"]))
except OSError:
    pids = []
for pid in pids:
    try:
        with open(os.path.join(ARGS["proc"], pid, "cmdline"), "rb") as f:
            argv = [x.decode() for x in f.read().split(b"\0") if x]
    except (OSError, UnicodeDecodeError):
        continue
    at = next((i for i, x in enumerate(argv[:-1]) if x.endswith("/live_110a.py") and argv[i + 1] == "cat"), None)
    if at is None or "--lag-file" not in argv[:-1]:
        continue
    if os.path.basename(argv[argv.index("--lag-file") + 1]) != ARGS["lag_file"]:
        continue
    opt = {k: argv[argv.index(k) + 1] for k in ("--group", "--port", "--iface") if k in argv[:-1]}
    if "--group" in opt and "--port" in opt:
        feed = [argv[at]] + ["cat"] + [x for k in ("--group", "--port", "--iface") if k in opt for x in (k, opt[k])]
        break
if feed is None:
    say(ok=False, why="ale-link's live stream feed is not running (no live_110a.py cat with the controller's lag file)")
dec = os.path.expanduser(ARGS["decoder"])
if not os.access(dec, os.X_OK):
    say(ok=False, why="the RLSU decoder is not installed where the deploy map puts it")
cat = subprocess.Popen([sys.executable, "-I"] + feed, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
d = subprocess.Popen([dec, "--bw0-stream", "48000", "--bw0-levels"], stdin=cat.stdout, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL)
cat.stdout.close()
levels, buf, end = [], b"", time.time() + ARGS["wait_s"]
try:
    while time.time() < end and d.poll() is None:
        r, _, _ = select.select([d.stdout], [], [], max(0.0, min(0.5, end - time.time())))
        if not r:
            continue
        b = os.read(d.stdout.fileno(), 65536)
        if not b:
            break
        buf += b
        while b"\n" in buf:
            ln, buf = buf.split(b"\n", 1)
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("level_dbfs"), (int, float)):
                levels.append(rec["level_dbfs"])
finally:
    for p in (d, cat):
        if p.poll() is None:
            p.terminate()
    for p in (d, cat):
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
say(ok=bool(levels), why="" if levels else "the decoder read no level from the live stream", levels=levels)
'''


def measure_noise(station, decoder, run=subprocess.run, proc="/proc"):
    """The station's receive noise in dBFS (noise_dbfs), read on its live stream over ssh with MEASURE_PY for
    NOISE_S. Refused with why when it cannot be read."""
    args = {"proc": proc, "lag_file": NOISE_LAG_FILE, "decoder": decoder, "wait_s": NOISE_S}
    script = MEASURE_PY.replace("__ARGS__", base64.b64encode(json.dumps(args).encode()).decode())
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station, "python3", "-I", "-"]
    try:
        p = run(argv, input=script, capture_output=True, text=True, timeout=NOISE_S + 60)
        r = json.loads((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError, OSError, subprocess.SubprocessError):
        raise Refused("the receive noise could not be read: no answer from the station") from None
    if not isinstance(r, dict) or not r.get("ok"):
        why = r.get("why") if isinstance(r, dict) else None
        raise Refused(f"the receive noise could not be read: {why or 'no answer from the station'}")
    return noise_dbfs(r.get("levels"))


def quiet_noise(ios, decoders, out, measure=measure_noise):
    """{station: noise dBFS}, measured while neither station keys: ALE answers off on both first (read back), and
    before the switch. Refused with the station's name when either cannot be read."""
    for st in PAIR:
        ok, said = ale_off_verify(ios[st])
        if not ok:
            raise Refused(f"{st}: ALE answers could not be set off before the noise was measured: {said}")
    noise = {}
    for st in PAIR:
        try:
            noise[st] = measure(st, decoders[st])
        except Refused as e:
            raise Refused(f"{st}: {e}") from None
    return noise


# ---- the verdicts --------------------------------------------------------------------------------------------------

def rlsu_verdict(caller_last, called_last, since):
    """(ok, evidence): a new linked outcome at both controllers (status.ale.last at or after since), each with protocol
    rlsu, and the responder's reply_ms within REPLY_MIN_MS..REPLY_MAX_MS. Missing anything fails."""
    def newest(last, role):
        return next((e for e in last or [] if isinstance(e, dict) and e.get("result") == "linked"
                     and e.get("role") == role and str(e.get("at") or "") >= since), None)
    a, b = newest(caller_last, "caller"), newest(called_last, "called")
    bad, ev = [], []
    for who, e in (("the caller", a), ("the responder", b)):
        if e is None:
            bad.append(f"{who}'s controller has no new linked outcome")
        elif e.get("protocol") != PROTOCOL:
            bad.append(f"{who}'s link protocol is {e.get('protocol') or 'none'}, not rlsu")
    ev.append(f"controller link protocols: caller {(a or {}).get('protocol')}, responder {(b or {}).get('protocol')}")
    ms = (b or {}).get("reply_ms")
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        bad.append("the responder's controller gives no reply_ms")
        ev.append("responding controller measured no reply time")
    else:
        ev.append(f"responding controller measured {ms:.1f} ms against {REPLY_MIN_MS}-{REPLY_MAX_MS} ms")
        if not REPLY_MIN_MS <= ms <= REPLY_MAX_MS:
            bad.append(f"the reply started {ms:.1f} ms after the call's end, outside {REPLY_MIN_MS}-{REPLY_MAX_MS} ms")
    return not bad, bad + ev if bad else ev


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh c_rlsu reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


# ---- the walk ------------------------------------------------------------------------------------------------------

def ale_off_verify(io):
    """ALE answers off through the core (standing_off ale), read back from steps' ALE ANSWER row: (ok, words)."""
    code, words = ale_off.verify(io.api)
    return code == 0, words


def links_clear(ios, stations, cap_s=CLEAR_S, sleep=time.sleep):
    import ale_leg
    end = time.time() + cap_s
    while time.time() < end:
        try:
            if all(not ale_leg.ctl(ios[st], {"cmd": "status"}).get("linked") for st in stations):
                return True
        except ale_leg.FAILURES:
            pass
        sleep(1)
    return False


# Each BOOK call already includes 141B retries. Allow two more full calls for transient misses, bounding setup time.
ALE_PRECONDITION_ATTEMPTS = 3


def ale_precondition_call(caller, called, ios, addrs, out):
    """One full exchange. Only end_key_link's logged LINK QUALITY result (0, None) permits a retry."""
    import agent_walk as aw
    import ale_leg as al
    try:
        if al.grant_answer(called, ios, aw.on_kiosk, out, "off"):
            raise Refused(f"{called}: cannot grant ALE answers for the RLSU precondition")
        rc, linked = al.end_key_link(caller, called, ios, addrs, None, aw.on_kiosk, out)
    finally:
        ok, said = ale_off_verify(ios[called])
        if not ok:
            raise Refused(f"{called}: cannot turn off ALE answers after the RLSU precondition: {said}")
    if linked and not links_clear(ios, PAIR):
        raise Refused(f"{caller}: ALE link did not clear after the RLSU precondition")
    if rc or linked is False:
        step = "end key" if linked else "call"
        raise Refused(f"{caller}: ALE {step} failed during the RLSU precondition")
    return linked


def missing_measurements(statuses):
    missing = []
    for st in PAIR:
        ale = statuses[st].get("ale") or {}
        if not busy_margins(ale.get("rx_level")):
            why = "has no numeric busy_db" if ale.get("rx_level") else "is empty"
            missing.append(f"{st}: no busy margin known: status.ale.rx_level {why} after the ALE precondition")
        if not order_leads(ale.get("last")):
            missing.append(f"{st}: no order lead measured: status.ale.last holds no answer with play or PTT timing")
    return missing


def ale_precondition(ios, addrs, out):
    """After quiet_noise verified answers off, get a measured answer at each station as well as frame levels."""
    import ale_leg as al
    out("== RLSU precondition: ALE calls both ways for busy margins and answer timings")
    misses = []
    for caller, called in (PAIR[::-1], PAIR):
        for attempt in range(1, ALE_PRECONDITION_ATTEMPTS + 1):
            if ale_precondition_call(caller, called, ios, addrs, out) is not None:
                break
            misses.append(f"{caller} to {called} attempt {attempt}/{ALE_PRECONDITION_ATTEMPTS}")
    statuses = {st: al.ctl(ios[st], {"cmd": "status"}) for st in PAIR}
    missing = missing_measurements(statuses)
    if missing:
        if misses:
            missing.append("LINK QUALITY: " + ", ".join(misses))
        raise Refused("; ".join(missing))
    return statuses


def prove_2g(caller, called, ios, addrs, out, cap_s=SWITCH_S):
    """Hold both modems up. Prove a new 2G link and release it before BOOK places the 3G call."""
    import ale_leg as al

    def status(st):
        rep = al.ctl(ios[st], {"cmd": "status"})
        ale = rep.get("ale") or {}
        if set(ale.get("generations") or []) != {"2g", "3g"}:
            raise Refused(f"{st}: both ALE modems must be connected")
        return rep, ale

    before, ale = status(caller)
    _, responder = status(called)
    if not ale.get("service") or ale["service"] != responder.get("service"):
        raise Refused("both ALE modems must serve the same service on both stations")
    channel = transmit_channel(before)
    if not channel or not links_clear(ios, (caller, called)):
        raise Refused("no idle calling channel for the 2G call")
    rep = al.ctl(ios[caller], {"cmd": "claim", "service": ale["service"], "channel": channel,
                               "kind": "operator", "generation": "2g", "to": addrs[called], "confirmed": True})
    cid = rep.get("claim")
    if not cid:
        out(f"FAIL {caller}: 2G claim refused")
        return False
    linked = False
    try:
        end = time.monotonic() + cap_s
        while rep.get("granted") and time.monotonic() < end:
            a, b = status(caller)[1], status(called)[1]
            if (any(e.get("claim") == cid and e.get("generation") == "2g" and e.get("result") == "linked"
                    for e in a.get("last", [])) and
                    any(e.get("role") == "called" and e.get("to") == addrs[caller] and e.get("generation") == "2g"
                        and e.get("result") == "linked" and e not in responder.get("last", [])
                        for e in b.get("last", []))):
                linked = True
                break
            time.sleep(0.5)
    finally:
        release = al.ctl(ios[caller], {"cmd": "release", "claim": cid})
    ok = linked and release.get("ok") and links_clear(ios, (caller, called))
    out(f"{'PASS' if ok else 'FAIL'} {caller} to {called}: 2G link and release with both modems running")
    return ok


class SetupVerdict(mode_table.Verdict):
    """Save one setup result even if the direction stops before BOOK returns."""

    def __init__(self, out, caller):
        super().__init__(out)
        self.caller = caller
        self.saved = False

    def setup(self, ok, error=None, miss=None):
        mode_table.record(PROTOCOL, self.caller, ok, error, miss)
        self.saved = True


def one_way(caller, called, ios, addrs, base, out, on_kiosk=None):
    """One direction (step 4); 0 or 1."""
    import agent_walk as aw
    import ale_leg as al
    on_kiosk = on_kiosk or aw.on_kiosk
    if not isinstance(out, SetupVerdict):
        out = SetupVerdict(out, caller)
    rc = 0
    ok, said = ale_off_verify(ios[called])
    if not ok:
        out(f"FAIL {called}: ALE answers could not be set off before the grant: {said}")
        return 1
    try:
        got, keys = on_kiosk(ios[called], lambda d: aw.ale_steps_walk(ios[called], d))
    except (aw.NotApplicable,) + al.FAILURES as e:
        out(f"FAIL {called}: STEPS: ALE ANSWER: {al.why(e)}{al.screen_note(ios[called], 'steps', e)}")
        return 1
    out(f"PASS {called}: STEPS granted ALE ANSWER; steps confirms it (pressed {' '.join(keys)})")
    coexist = (caller, called) == tuple(PAIR)
    if coexist and not prove_2g(caller, called, ios, addrs, out):
        return 1
    d = os.path.join(base, f"{caller}-calls-{called}")
    os.makedirs(d, exist_ok=True)
    arq = al.LinkSend(ios, caller, called, addrs, d, arq=True, sis_delivery=True)
    try:
        ready = al.traffic_ready(arq, caller, out, what="the message by ARQ")
        since = al.utc(al.now() - 2)
        w = al.watch_call(caller, called)
        try:
            (state, line), keys = on_kiosk(ios[caller], lambda dr: aw.ale_call_walk(ios[caller], dr, addrs[called]))
        except (aw.NotApplicable,) + al.FAILURES as e:
            arq.stop()
            out(f"FAIL {caller}: the RLSU call: {al.why(e)}{al.screen_note(ios[caller], 'book call rlsu', e)}")
            return 1
        if state != "linked":
            arq.stop()
            miss = al.call_miss(w, caller, called, "the RLSU call did not link and the called station logged no call")
            out.setup(False, line, miss if not coexist else None)
            if miss:   # nothing after the call can run without the link: logged, not failed (#190)
                out(miss)
                if coexist:
                    out("FAIL missing 3G answer after 2G release")
                    return 1
                return 0
            out(f"FAIL {caller}: the RLSU call: BOOK: {aw.mask(line)}")
            return 1
        arq.go()
        t_up = al.now()
        out(f"PASS {caller}: the RLSU call: BOOK: {aw.mask(line)} (pressed {' '.join(keys)})")
        try:
            live = {st: al.ctl(ios[st], {"cmd": "status"}).get("ale") or {} for st in (caller, called)}
            last = {st: state.get("last") or [] for st, state in live.items()}
            good, ev = rlsu_verdict(last[caller], last[called], since)
            if coexist and any(set(state.get("generations") or []) != {"2g", "3g"} for state in live.values()):
                good = False
                ev.append("both modems must remain connected")
        except al.FAILURES as e:
            good, ev = False, [f"the controllers' status could not be read: {al.why(e)}"]
        out(f"{'PASS' if good else 'FAIL'} {caller} to {called}: both controllers establish the link using RLSU within "
            f"its reply window: {'; '.join(ev)}")
        out.setup(good, "; ".join(ev))
        rc = 0 if good else 1
        if ready:
            res, code, log = arq.result()
            verdict = mode_table.Verdict(out)
            result = al.arq_steps(res, code, log, caller, called, t_up, verdict, require=al.SIS_STEP_DELIVERED)
            verdict.save("ARQ 600S", caller, result)
            rc = result or rc
        else:
            rc = 1
        try:
            said, keys = on_kiosk(ios[caller], lambda dr: aw.ale_end_walk(ios[caller], dr, addrs[called]))
            out(f"PASS {caller}: the RLSU link ended with r: BOOK: {aw.mask(said)} (pressed {' '.join(keys)})")
        except al.FAILURES as e:
            out(f"FAIL {caller}: BOOK r did not end the RLSU link: {al.why(e)}")
            rc = 1
        clear = links_clear(ios, (caller, called))
        out(f"{'PASS' if clear else 'FAIL'} {caller} and {called}: both controllers' links clear within {CLEAR_S} s")
        return rc if clear else 1
    finally:
        arq.close()


def nodes_ready(ios, cap_s=SWITCH_S, sleep=time.sleep):
    """Both controllers' 5066 nodes ready on the radio after the restart, waited for up to cap_s."""
    import ale_leg as al
    end = time.time() + cap_s
    while time.time() < end:
        try:
            if all(al.arq_status(ios[st]).get("ready") and (al.arq_status(ios[st]).get("air") or {}).get("ready")
                   for st in PAIR):
                return True
        except al.FAILURES:
            pass
        sleep(1)
    return False


def switch_on(st, values, amap, out, switcher):
    """One station to RLSU; (ok, its original conf's sha256 or None)."""
    r = switcher(st, "on", values, amap)
    out(f"{'PASS' if r.get('ok') else 'FAIL'} {st}: switched to RLSU: {r.get('why')}"
        + (" (an earlier run's copy of gale-rx.conf kept as the original)" if r.get("kept_backup") else ""))
    return bool(r.get("ok")), r.get("original_sha")


def switch_back(st, sha, out, switcher):
    """One station back to 2G, its conf read back against sha; 0 or 1."""
    r = switcher(st, "off")
    same = sha is not None and r.get("sha") == sha
    back = bool(r.get("ok")) and (same or sha is None)
    out(f"{'PASS' if back else 'FAIL'} {st}: back on 2G ALE: {r.get('why')}; gale-rx.conf "
        f"{'as before, byte for byte' if same else 'NOT as before' if sha else 'not compared (no original read)'}")
    if not back:
        out(f"FAIL {st}: ITS GALE-RX MAY STILL RUN RLSU: put {PRIVATE}/{BACKUP} back as {CONF} and restart gale-rx")
    return 0 if back else 1


def walk(ios, addrs, values, amap, base, out=print, switcher=switch, way=None):
    """Steps 3 to 5 on the stations; the exit code. A driver error still restores both stations, then raises."""
    import ale_leg as al
    way = way or one_way
    rc, touched = 1, {}
    try:
        rc = 0
        for st in PAIR:
            touched[st] = None   # from here the station may be changed: it is put back whatever happens
            ok, touched[st] = switch_on(st, values[st], amap, out, switcher)
            if not ok:
                rc = 1
                break
        if not rc:
            nodes_ready(ios)
            if not al.arq_ready_line(PAIR[0], PAIR[1], ios, out):
                rc = 1
        if not rc:
            for caller, called in (PAIR, PAIR[::-1]):
                if not mode_table.selected(PROTOCOL, caller):
                    continue
                out(f"== {caller} calls {called} by RLSU")
                verdict = SetupVerdict(out, caller)
                result = 1
                try:
                    result = way(caller, called, ios, addrs, base, verdict)
                finally:
                    if not verdict.saved:
                        verdict.save(PROTOCOL, caller, result)
                rc = result or rc
    finally:
        for st in PAIR:
            try:
                ok, said = ale_off_verify(ios[st])
            except al.FAILURES as e:
                ok, said = False, al.why(e)
            out(f"{'PASS' if ok else 'FAIL'} {st}: {said}")
            rc = rc or (0 if ok else 1)
        for st, sha in touched.items():
            rc = switch_back(st, sha, out, switcher) or rc
    return rc


def main(argv=None):
    import station_read
    import agent_walk as aw
    import ale_leg as al
    import link_quality as lq
    import fresh_station
    ap = argparse.ArgumentParser(prog="rlsu_leg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    ap.add_argument("--state-dir", default=STATE_DIR)
    a = ap.parse_args(argv)
    try:
        sets = fresh_station.read_bare(a.bare_from)
        env = fresh_station.t2_env(sets)
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    addrs = {st: env.get(f"GALE_RT_{st.upper()}_ADDR") for st in PAIR}
    if not all(addrs.values()):
        print(f"refused: no address for {', '.join(st for st, v in addrs.items() if not v)} in the bare files' T2 env")
        return 2
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    out = lambda s: print(aw.mask(str(s)))  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(REPO, "local", "rlsu-leg", utc)
    ios, rc = {}, 3
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
        service = env.get("GALE_RT_SERVICE") or aw.rt_service(ios, {})
        out(f"== Stage 6, fixed-channel RLSU and 5066 ARQ: {PAIR[0]} calls {PAIR[1]}, then back, in {service}")
        statuses = {st: al.ctl(ios[st], {"cmd": "status"}) for st in PAIR}
        address_map(addrs)
        channel_index(sets, service, {st: transmit_channel(statuses[st]) for st in PAIR})
        import station_read
        programs = {st: installed_programs(st) for st in PAIR if station_read.record_state(st)}
        decoders = {}
        for st in PAIR:
            try:
                if "2g" not in (statuses[st].get("ale") or {}).get("generations", []):
                    raise Refused("2G ale-link must already be connected")
                decoders[st] = (programs.get(st) or map_programs(st))["ale-rlsu-decoder"]
            except Refused as e:
                raise Refused(f"{st}: {e}") from None
        noise = quiet_noise(ios, decoders, out)
        al.WATCH = lq.Watch
        if missing_measurements(statuses):
            statuses = ale_precondition(ios, addrs, out)
        values, amap = derive(sets, service, addrs, statuses, noise, programs=programs)
        for st in PAIR:
            v = values[st]
            out(f"{st}: RLSU values derived: channel index {v['ale-rlsu-channel']}, busy {v['ale-rlsu-busy-dbfs']} dBFS, "
                f"order lead {v['ale-rlsu-order-lead-ms']} ms, address {amap[addrs[st]]}; written to the step's folder "
                f"(rlsu-leg/{st}/)")
            out(f"MEASURED {st}: receive noise {noise[st]:g} dBFS ({NOISE_PERCENTILE}th percentile of {NOISE_S} s of "
                f"40 ms blocks on its live stream, ALE answers off, before the switch), busy threshold "
                f"{v['ale-rlsu-busy-dbfs']} dBFS; order lead {v['ale-rlsu-order-lead-ms']} ms, from this run's ALE leg")
            write_state(a.state_dir, st, v, amap)
        rc = walk(ios, addrs, values, amap, base, out=out)
    except Refused as e:
        out(f"refused: {e}")
        rc = 2
    except aw._NoService as e:
        out(f"refused: {e}")
        rc = 2
    except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        out(f"driver error: {type(e).__name__}: {e}")
        rc = 3
    finally:
        for io in ios.values():
            io.close()
        if os.path.isdir(base):
            aw.mask_tree(base)
    out(f"the RLSU step: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    import agent_walk
    with mode_table.recording(agent_walk.mask):
        sys.exit(main())
