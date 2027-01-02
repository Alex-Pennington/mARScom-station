#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1's controller stand: two stations of the station's own modules on this host, with only the air
faked (ROADMAP 4.1 rule 2: "use the actual modules as a unit test style"; the harness fakes only the
boundary the station crosses, the core's line API and the air). tools/agent_walk.py t1 runs the
round trip on it, as its second phase, after the loopback pair.

  python3 -I tests/rt_stand.py build DIR      builds m110_lan and m110a_tx_file into DIR/bin

What is real, on each station: appliance-core (--link controller, as scripts/install_core.sh's
launcher starts it, serving this tree's gale-web), tools/gale_rx.py (the station controller),
tools/gale_key.py (the PTT gate), tools/gale_tx.py with its m110a_tx_file backend (the burst), and
tools/live_110a.py with m110_lan (the live receive path: RTP in, S_UNIDATA_INDICATION up through
gale-rx), and ale-link under each gale-rx (ALE link control, hearing the same stream). Each runs in a transient unit of this user's systemd manager, so the peer checks on the
controller's and gale-key's sockets are real, as in tests/test_rehearse_sis.py, which this follows.

What is not: the air (tests/rt_air.py: each station's keyed bursts, as its aplay plays them, sent as
RTP to the other station's live decoder); and the fakes of tests/test_rehearse_sis.py: the FT-897D's
CAT side on a pty (FakeFT897), the PTT port a plain file, arecord a fake. gale-rx and gale-key run
with --test-fakes for those, and so that the tables and gale-key's markers may be this user's.

gale-key's PTT_CONFIRMED and ON_AIR_ENABLED markers are written into this stand's own state
directory (STAND/<station>/gk/state), as tests/test_rehearse_sis.py and tests/test_harness_services.py
write them: a test gale-key's test markers, believed under --test-fakes only. Nothing here reads or
writes a station's markers, and the dummy-load step is not touched (an air key does not ask for it).

Every unit is named gale-rt-<tag>-<station>-<program>.service, carries RuntimeMaxSec, and is stopped
by Stand.close(), which agent_walk runs in t1's finally, on SIGINT and on SIGTERM. Ports: the web and
API ports of tools/agent_walk.py RT_PORTS, the RTP groups and m110_lan's ports below; agent_walk t1
runs under the t1 ports lock, which covers all of them. Each station works the three test services, AFMARS, AMARS
and ARS (tests/make_test_services.py writes them into tests/fixtures/test-services: one template, three sets of
made-up values), each from a made-up address of its own; calls, addresses, labels and dials are all made up.
"""
import contextlib
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
TOOLS = os.path.join(REPO, "tools")
sys.path.insert(0, TOOLS)
sys.path.insert(0, HERE)

import appa_tx  # noqa: E402
import gale_key  # noqa: E402
from socket_scratch import socket_scratch  # noqa: E402
from test_slot import active_rt_units as active_units  # noqa: E402
from test_gale_key import GUARD as KEY_GUARD  # noqa: E402
from test_gale_rx import FAKE_ARECORD, GUARD as RX_GUARD, FakeFT897, ask_unix, write  # noqa: E402

# The stand's services, the test services of tests/make_test_services.py (Alex, 2026-12-07: "tests needing several
# services use AMARS, AFMARS, ARS"). tools/agent_walk.py names none of them: it takes them from here by role.
SERVICE = "afmars"         # the round trip's: gale-rx parks on it with every service on (the first by name, table_park)
SECOND = "amars"           # the multi-service case sends and receipts in it from the screens (tests/rt_services.py)
THIRD = "ars"              # and checks one message and its receipt in it too
SERVICES = (SERVICE, SECOND, THIRD)
FIX = os.path.join(HERE, "fixtures", "test-services")
# Each service's files: its table, its channel table of record, and the root its scan plan's path is under.
SERVICE_FILES = {sv: (os.path.join(FIX, "plans", "services", f"{sv}.json"), os.path.join(FIX, "plans", "channels", f"{sv}.json"), FIX)
                 for sv in SERVICES}
SERVICE_TABLE, CHANNEL_TABLE = SERVICE_FILES[SERVICE][:2]
RADIO = "ft897d"           # plans/radios.json's name for the FT-897D
UNIT_PREFIX = "gale-rt-"
UNIT_MAX_S = 3600          # a unit outlives a killed runner by at most this

# The two stations: made-up calls, their ports and their receive streams. A station has a call (--station: the
# frame's name, its message ids) and an address in each service it works: a service whose table names an identity
# file sends from that file's first address, any other from the call (the core's service_address, core.cpp:305-327;
# ROADMAP 4.1 rule 11; MIL-STD-188-141B Appendix A, A.4.3.2, p. 59). Both stations are shaped as Gangleri and Har are
# set up by deploy_station.sh --fresh (ROADMAP 4.1 rules 10 and 12): the core given --station, and the station call
# equal to its address in the round trip's service. A call that differs from its address is the core lane's own case
# (its parked PR 13), not the stand's. Each station works every test service, from an address of its own in each,
# fitting that service's call_pattern. Every value is made up with a Q prefix, which is never issued (the repo's
# fixture convention).
STATIONS = (
    {"key": "a", "call": "QQ9AAA1", "services": SERVICES, "identity": {SERVICE: "QQ9AAA1", SECOND: "QQMAA1", THIRD: "QQRAA1"},
     "api": 4110, "web": 4101, "group": "239.192.85.41", "rtp": 5140, "modem": 3340, "ale": 4791,
     # the 5066 node (docs/station-controller.md, "The 5066 node"): its SIS port, gale-rx's record port, its side of
     # s5066-channel, and its node address, made up from the node docs' test range
     "s5066": 4793, "s5066rec": 4794, "chan": 4797, "node": 0x0000101},
    {"key": "b", "call": "QQ9BBB2", "services": SERVICES, "identity": {SERVICE: "QQ9BBB2", SECOND: "QQMBB2", THIRD: "QQRBB2"},
     "api": 4111, "web": 4102, "group": "239.192.85.42", "rtp": 5142, "modem": 3350, "ale": 4792,
     "s5066": 4795, "s5066rec": 4796, "chan": 4798, "node": 0x0000102,
     # B is shaped as Har: its radio is a radio head, the 857Draws unit (plans/radios-har.json), on a fake Pi
     # (FAKE_PI_SSH, FAKE_DRAWS_SEND); it runs no gale-key (docs/station-controller.md, "A radio head").
     "head": True},
)
HEAD_RADIO = "draws857"    # plans/radios-har.json's name for the 857Draws unit
# The stand's claim-max-s, under the stations' 120 s so the ALE case's link outlives its claims' hold_s within the
# case's own time (Alex, 2026-12-01: a link ends only on Twa, the end key or the peer's TWAS): the message on the link
# keeps it up well past 30 s, which the old bound (a release 10 s before hold_s, and hold_s itself) would have cut.
CLAIM_MAX_S = 30
# B sends to A. C hears A's multicast just as B does, but has its own
# decoder, controller, identity, core and inbox. No air sender runs for C.
RELAY_DEST = {
    "key": "c", "call": "QQ9CCC3", "services": SERVICES,
    "identity": {SERVICE: "QQ9CCC3", SECOND: "QQMCC3", THIRD: "QQRCC3"},
    "api": 4112, "web": 4103, "group": STATIONS[1]["group"], "rtp": STATIONS[1]["rtp"],
    "modem": 3360, "ale": 4801, "s5066": 4803, "s5066rec": 4804, "chan": 4807, "node": 0x0000103,
}
# Every port the stand uses, for the lock's doc and the busy check (RTCP is rtp + 1; m110_lan modem..+2;
# ale: ale-link's control port, under each station's controller).
def station_ports(s):
    return {s["api"], s["web"], s["rtp"], s["rtp"] + 1, s["modem"], s["modem"] + 1,
            s["modem"] + 2, s["ale"], s["s5066"], s["s5066rec"], s["chan"]}


PORTS = sorted(set().union(*(station_ports(s) for s in STATIONS)))
THIRD_NODE = RELAY_DEST["node"]  # outside the pair linked in the ARQ case
# The stand's 5066 node (tools/arq_ctl.py NODE_DEFAULTS, shortened for the stand's air): segments of 64 bytes, so the
# round trip's message is at least 3 data frames; no idle break of the node's own, as on the stations (link_idle_ms 0:
# the ALE link owns the physical link's life, issue #90), so the receipt rides the 5066 link the caller's node made.
S5066_STAND = {"s5066-data-rate": "1200", "s5066-max-segment": "64", "s5066-ack-wait-ms": "3000",
               "s5066-max-tx-ms": "8000", "s5066-rx-guard-ms": "500", "s5066-link-idle-ms": "0",
               "s5066-confirm-wait-ms": "60000", "s5066-link-timeout-ms": "60000"}
# s5066-channel's air: 1200 bit/s, as a 110A burst at 1200 bps; the radio's turnarounds.
CHANNEL_ARGS = ["--rate", "1200", "--delay-ms", "20", "--turnaround-ms", "200", "--rx-turnaround-ms", "200"]
# LQA (docs/ale-link.md, "Individual LQA polling"): each controller polls when asked and ranks channels by measurements
# this recent; on the stand that runs T1's LQA case (Stand(lqa=True)).
LQA_STAND = {"ale-lqa-poll": "yes", "ale-lqa-max-age-s": "3600"}
AIR_NOISE = "air-noise.json"  # the stand's noisy channels, {dial: noise peak} (tests/rt_air.py --noise-file)

# The stand's aplay: tests/test_gale_key.py's fake, which also drops the burst into this station's air
# spool (tests/rt_air.py sends it to the far station) and lasts as long as the burst, as a player does.
AIR_APLAY = r'''#!/usr/bin/env python3
import json, os, shutil, sys, time, wave
rec = os.environ["FAKE_APLAY_LOG"]
spool = os.environ["RT_AIR_SPOOL"]
def log(d):
    try:
        with open(rec, "a") as f:
            f.write(json.dumps(d) + "\n")
    except OSError:
        pass
args = sys.argv[1:]
t_start = time.time()
dur = 0.0
try:  # its length goes with its start: gale-key kills the player at the audio's end, before "end" below is written
    with wave.open(args[-1], "rb") as w:
        dur = w.getnframes() / float(w.getframerate())
except Exception:
    pass
log({"start": t_start, "args": args, "seconds": round(dur, 3)})
try:
    wav = args[-1]
    n = time.time_ns()
    try:  # the dial this station's radio is on, in the burst's name: the air is channel-aware (rt_air.py)
        dial = "-" + open(os.environ["RT_AIR_DIAL"]).read().strip()
    except (KeyError, OSError):
        dial = ""
    tmp = os.path.join(spool, ".%d.wav" % n)
    shutil.copyfile(wav, tmp)
    if "RT_PLAYED_SIS" in os.environ and "-sis-" in os.path.basename(wav):
        shutil.copyfile(wav, os.environ["RT_PLAYED_SIS"])
    os.replace(tmp, os.path.join(spool, "%d%s.wav" % (n, dial if dial[1:].isdigit() else "")))
except Exception as e:
    log({"error": repr(e)})
time.sleep(dur)
log({"end": time.time(), "seconds": round(dur, 2)})
'''


# The fake Pi of the radio head (B), reached as the controller reaches the 857Draws unit: ssh, the dial on its
# standard input for draws-setfreq, and the gate's own script for the DUMMY LOAD marker (tests/test_radio_head.py
# FAKE_SSH, which this follows). The dial it sets is kept in RT_PI_DIAL, the file the air reads.
FAKE_PI_SSH = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
if "-O" in a:
    sys.exit(0)  # ssh -O check: the held-open master runs
if a and a[-1].startswith("# gale-rx gate: "):
    script = a[-1].replace("/etc/draws-station/station.env", os.environ["RT_PI_ENV"])
    os.execvpe("sh", ["sh", "-c", script], dict(os.environ, PATH=os.environ["RT_PI_BIN"] + ":" + os.environ["PATH"]))
hz = sys.stdin.readline().strip()
if not hz.isdigit():
    sys.exit(2)
time.sleep(float(os.environ.get("RT_PI_TUNE_S", "0.3")))  # the Pi's set and read back (draws-setfreq waits 0.6 s)
tmp = os.environ["RT_PI_DIAL"] + ".tmp"
with open(tmp, "w") as f:
    f.write(hz + "\n")
os.replace(tmp, os.environ["RT_PI_DIAL"])
print(json.dumps({"event": "freq", "set_hz": int(hz), "read_hz": int(hz), "mode": "PKTUSB", "ok": True}, separators=(",", ":")))
'''

# sudo on the fake Pi (tests/test_radio_head.py FAKE_SUDO): -n dropped and the command run as the stand's user,
# except that stat reports the owner as root, since a test cannot make a file root's.
FAKE_PI_SUDO = r'''#!/bin/sh
[ "$1" = -n ] && shift
if [ "$1" = stat ]; then
    echo "0 $(stat -c %a -- "$5")"
    exit 0
fi
exec "$@"
'''

# draws-send on the radio head's host, as the controller runs it ("draws-send [--ale-answer] WAV"): the Pi raises
# PTT, starts the audio PTT_LEAD_MS later, plays the burst into the air (with the dial the unit is on), and prints
# draws-txwav's tx line (ptt_order before PTT is asked on, ptt_on once it is up, lead_ms the setting). It keeps an aplay record of its own, as the stand's aplay does, for the walks' timing.
# The controller gives it the WAV under a one-use name, a link beside it (tools/radio_head.py); "of" is the name of the
# file linked to, which says what the frame is (tools/agent_walk.py ale_frames).
FAKE_DRAWS_SEND = r'''#!/usr/bin/env python3
import datetime, json, os, shutil, sys, time, wave
def utc(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
def log(d):
    with open(os.environ["FAKE_APLAY_LOG"], "a") as f:
        f.write(json.dumps(d) + "\n")
wav = sys.argv[-1]
with wave.open(wav, "rb") as w:
    dur = w.getnframes() / float(w.getframerate())
ptt_order = time.time()
time.sleep(0.014)  # draws-ptt on, from its order to PTT up
ptt_on = time.time()
time.sleep(0.1)  # PTT_LEAD_MS on the Pi
play = time.time()
log({"start": play, "args": [wav], "of": os.path.basename(os.path.realpath(wav))})
try:
    dial = "-" + open(os.environ["RT_PI_DIAL"]).read().strip()
except OSError:
    dial = ""
n = time.time_ns()
spool = os.environ["RT_AIR_SPOOL"]
shutil.copyfile(wav, os.path.join(spool, ".%d.wav" % n))
os.replace(os.path.join(spool, ".%d.wav" % n), os.path.join(spool, "%d%s.wav" % (n, dial if dial[1:].isdigit() else "")))
time.sleep(dur)
end = time.time()
log({"end": end, "seconds": round(dur, 2)})
print(json.dumps({"event": "tx", "port": "left", "file": os.path.basename(wav), "audio_s": round(dur, 6),
                  "ptt_order": utc(ptt_order), "ptt_on": utc(ptt_on), "play_start": utc(play),
                  "ptt_off": utc(end + 0.02), "lead_ms": 100, "player": "held"}))
'''


# The AQC stand (issues #155 and #154; tools/agent_walk.py run_aqc_phase): the same two stations, with addresses that
# fit AQC-ALE's six characters (MIL-STD-188-141B Appendix A, A.4.5.2), made up with the Q prefix as above.
AQC_CALLS = {"a": "QQ9AA1", "b": "QQ9BB2"}
# The follow-on net the stand's copy of the channel table declares (docs/ale-follow-on-channel.md, "Channel table"):
# the park channel calls, and the first other row of the table that is an eligible data channel carries the traffic.
FOLLOW_ON_NET = "T1"
FOLLOW_ON_ROLE = "data"


def aqc_stations():
    """STATIONS with AQC addresses: each station's call and every address it sends from."""
    return tuple(dict(s, call=AQC_CALLS[s["key"]], identity={sv: AQC_CALLS[s["key"]] for sv in s["identity"]})
                 for s in STATIONS)


def groundzero_stations():
    """STATIONS for the Ground Zero stand (issue #125): each station's call is its address in the MARS test service
    (SECOND), so the station's keys, which are made for its call, sign what it sends in SECOND: a MARS station's
    card, tape and traffic name one station. Its addresses in the other services stay as they are."""
    return tuple(dict(s, call=s["identity"][SECOND]) for s in STATIONS)


def follow_on_marked(rows, calling, traffic):
    """The channel rows with the follow-on net marked: calling on `calling`, FOLLOW_ON_ROLE on `traffic`."""
    out = []
    for r in rows:
        r = dict(r)
        if r["label"] == calling:
            r.update(ale_net=FOLLOW_ON_NET, ale_role="calling")
        elif r["label"] == traffic:
            r.update(ale_net=FOLLOW_ON_NET, ale_role=FOLLOW_ON_ROLE)
        out.append(r)
    return out


def follow_on_pick(table, rows):
    """(calling, traffic): the park channel calls, and traffic is the first other row of the table that
    channels.follow_on finds eligible for an automatic data follow-on (the called station's reply) and for an
    operator's (the caller's). Labels only. StandError when no row of the table is."""
    import channels
    calling = table["receive"]["park_channel"]
    for r in rows:
        if r["label"] == calling:
            continue
        marked = [dict(x, service=table["service"]) for x in follow_on_marked(rows, calling, r["label"])]
        if all([x["label"] for x in channels.follow_on(marked, table, calling, FOLLOW_ON_ROLE, automatic=auto)]
               == [r["label"]] for auto in (True, False)):
            return calling, r["label"]
    raise StandError(f"no row of the {table['service']} channel table is an eligible follow-on {FOLLOW_ON_ROLE} "
                     f"channel for its park channel {calling}")


def follow_on_labels(service=SERVICE):
    """(calling, traffic) labels of the AQC stand's follow-on net in service."""
    table = json.load(open(SERVICE_FILES[service][0], encoding="utf-8"))
    return follow_on_pick(table, json.load(open(SERVICE_FILES[service][1], encoding="utf-8"))["channels"])


def park_channel(service=SERVICE):
    return json.load(open(SERVICE_FILES[service][0], encoding="utf-8"))["receive"]["park_channel"]


def park_dial_hz(service=SERVICE):
    rows = json.load(open(SERVICE_FILES[service][1], encoding="utf-8"))["channels"]
    return next(r["dial_hz"] for r in rows if r["label"] == park_channel(service))


def channel_labels(service):
    return [r["label"] for r in json.load(open(SERVICE_FILES[service][1], encoding="utf-8"))["channels"]]


def display_name(service):
    """A service's name as its table gives it (display_name), else the table's service name."""
    with open(SERVICE_FILES[service][0], encoding="utf-8") as f:
        t = json.load(f)
    return t.get("display_name") or t.get("service") or service


def multi_service_case(stand, env, rundir, web, line, address_of):
    """The stand's multi-service case (tests/rt_services.py run_case), for tools/agent_walk.py t1."""
    import rt_services
    return rt_services.run_case(stand, env, rundir, web, line, address_of)


def address(spec, service=SERVICE):
    """The address a stand station sends from in a service, as the core chooses it."""
    return spec["identity"].get(service) or spec["call"]


# amixer on the stand's CODEC (card 0): the two level controls of a USB codec, their percents kept in
# $FAKE_AMIXER_STATE ({"Speaker": 49, "Mic": 47}), as `amixer -c N scontents` prints them and `sset NAME,0 P% DIRECTION`
# sets them (tools/alsa_inventory.py reads and sets through it). The tests change the file to make the card forget.
FAKE_AMIXER = """#!/usr/bin/env python3
import json, os, sys
state = os.environ["FAKE_AMIXER_STATE"]
try:
    lv = json.load(open(state))
except (OSError, ValueError):
    lv = {"Speaker": 49, "Mic": 47}
a = sys.argv[1:]
if a[:1] == ["-c"] and a[1] != "0":
    sys.exit(1)
if a[2:3] == ["scontents"]:
    print("Simple mixer control 'Speaker',0")
    print("  Capabilities: pvolume pswitch pswitch-joined")
    print("  Playback channels: Front Left - Front Right")
    print("  Limits: Playback 0 - 100")
    for ch in ("Front Left", "Front Right"):
        print(f"  {ch}: Playback {lv['Speaker']} [{lv['Speaker']}%] [on]")
    print("Simple mixer control 'Mic',0")
    print("  Capabilities: cvolume cswitch cswitch-joined")
    print("  Capture channels: Mono")
    print("  Limits: Capture 0 - 100")
    print(f"  Mono: Capture {lv['Mic']} [{lv['Mic']}%] [on]")
elif a[2:3] == ["sset"]:
    name = a[3].split(",")[0]
    lv[name] = int(a[4].rstrip("%"))
    json.dump(lv, open(state, "w"))
else:
    sys.exit(1)
"""


class StandError(RuntimeError):
    """The stand did not come up; the message names what, with the tail of its logs."""


def systemd_user_ok():
    run = shutil.which("systemd-run")
    if not run or not shutil.which("systemctl"):
        return False
    try:
        return subprocess.run([run, "--user", "--collect", "--quiet", "--wait", "true"], capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@contextlib.contextmanager
def defer_interrupts():
    """Finish a systemd transaction before agent_walk unwinds the stand."""
    pending = []

    def defer(signum, frame):
        pending.append(signum)

    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, defer)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if pending:
            signal.raise_signal(pending[0])


class Units:
    """Transient units of this user's systemd manager, each stopped by stop_all (in reverse)."""

    def __init__(self, tag, env, logdir, max_s=UNIT_MAX_S):
        self.prefix = f"{UNIT_PREFIX}{tag}-"
        self.env, self.logdir, self.max_s = env, logdir, max_s
        self.names = []
        self.closed = False

    def name(self, kind):
        return f"{self.prefix}{kind}.service"

    @defer_interrupts()
    def start(self, kind, argv, cwd, env=None):
        if self.closed:
            raise StandError(f"stand {self.prefix} is closed")
        name = self.name(kind)
        log = os.path.join(self.logdir, f"{kind}.log")
        e = dict(self.env, **(env or {}))
        self.names.append(name)  # before the start: a unit that half started is stopped too
        r = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "--unit=" + name, "--working-directory=" + cwd,
                            "-p", f"RuntimeMaxSec={self.max_s}", "-p", f"StandardOutput=append:{log}",
                            "-p", f"StandardError=append:{log}", *[f"--setenv={k}={v}" for k, v in e.items()], "--", *argv],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise StandError(f"systemd-run {name}: {(r.stderr or r.stdout).strip()}")
        return name

    @defer_interrupts()
    def restart(self, kind):
        r = subprocess.run(["systemctl", "--user", "try-restart", self.name(kind)], capture_output=True, text=True,
                           timeout=60)
        if r.returncode != 0:
            raise StandError(f"try-restart {self.name(kind)}: {(r.stderr or r.stdout).strip()}")

    @defer_interrupts()
    def stop_all(self):
        """Stop every unit started here, then any other of this tag still up. Never raises."""
        self.closed = True
        for name in reversed(self.names):
            try:
                subprocess.run(["systemctl", "--user", "stop", name], capture_output=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            for name in active_units(self.prefix):
                subprocess.run(["systemctl", "--user", "stop", name], capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def active(self):
        return active_units(self.prefix)


def api_call(port, req, timeout=15):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.split(b"\n", 1)[0])


class Line:
    """One held connection to a core's line API: a y dialog (standing_prepare, step_prepare, ale_call_prepare) is
    confirmed only on the connection that prepared it (the core's docs/api.md)."""

    def __init__(self, port, timeout=60):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.buf = b""

    def __call__(self, **req):
        self.sock.sendall(json.dumps(req).encode() + b"\n")
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("the core closed the line connection")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def tail(path, n=25):
    try:
        return "".join(pathlib.Path(path).read_text(errors="replace").splitlines(True)[-n:])
    except OSError:
        return ""


class Station:
    """One station's directories, files and programs, under root/<key>/."""

    def __init__(self, spec, root, peer, core_bin, modem_bin, web_root, units, arq_audio=False, rlsu_modems=None,
                 aqc=None, lqa=False, encrypt_second=False):
        self.s, self.peer = spec, peer
        # The Ground Zero stand: SECOND's table in this station's copy has messages.encryption on (codress allowed).
        self.encrypt_second = encrypt_second
        # The AQC stand: None off; else whether this station works the service with AQC at start (its service
        # table's copy lists aqc-ale among its waveforms), its tables carrying the follow-on net and the follow-on
        # reply mode either way.
        self.aqc = aqc
        self.lqa = lqa
        self.noise_file = os.path.join(root, AIR_NOISE)
        self.k, self.call = spec["key"], spec["call"]
        self.d = os.path.join(root, self.k)
        self.core_bin, self.web_root, self.units = core_bin, web_root, units
        self.arq_audio = arq_audio
        self.rlsu_modems = rlsu_modems
        self.appa_port = spec["modem"] + 3
        self.tx_file = os.path.join(modem_bin, "m110a_tx_file")
        self.m110_lan = os.path.join(modem_bin, "m110_lan")
        self.ale_link = os.path.join(modem_bin, "ale-link")
        self.s5066_node = os.path.join(modem_bin, "s5066-node")
        # Keep the stand's data and programs under its root even when sun_path is too short.
        self.run_dir, self.key_dir = self.p("run"), self.p("gk")
        longest = max(spec["services"], key=len)
        self.socket_dir = socket_scratch(self.p("run", f"sis-{longest}.sock"))
        if self.socket_dir:
            self.run_dir = self.key_dir = self.socket_dir.name
        self.ctl_sock = os.path.join(self.run_dir, "control.sock")
        self.key_sock = os.path.join(self.key_dir, "key.sock")
        self.live_sock = os.path.join(self.run_dir, "live.sock")
        # gale-rx's SIS socket for each service the station works (one per transmitting table), beside its control socket
        self.sis_socks = {sv: os.path.join(self.run_dir, f"sis-{sv}.sock") for sv in spec["services"]}
        self.sis_sock = self.sis_socks[SERVICE]
        self.radio = None
        # Both Stage 6 peers use the real gated keyer. The usual radio-head
        # fixture substitutes a draws-send shell program for the hardware walk.
        self.head = bool(spec.get("head")) and rlsu_modems is None
        self.progs = ("rx", "core") if self.head else ("rx", "key", "core")
        self._dial_stop = None
        self.voice_modes = ()

    def p(self, *a):
        return os.path.join(self.d, *a)

    def kind(self, prog):
        return f"{self.k}-{prog}"

    def build(self):
        p = self.p
        for sub in ("run", "st/local", "db", "caps", "gk/state", "spool", "priv", "etc/services", "etc/channels", "etc/radios", "bin",
                    "sched/net_plans", "air", "live", "logs"):
            os.makedirs(p(sub), exist_ok=True)
        for sub in ("priv", "run"):
            os.chmod(p(sub), 0o700)
        # The tables as the installer writes them (tests/test_harness_services.py): the service's table,
        # its channel table of record (the core keeps no dial: channel_put takes none), the radio table,
        # each writable by its owner alone; the service's scan plan under the station directory.
        for sub in ("etc/services", "etc/channels"):
            os.chmod(p(sub), 0o755)
        shutil.copyfile(os.path.join(EXAMPLE, "plans", "radios-har.json" if self.head else "radios.json"), p("etc", "radios.json"))
        os.chmod(p("etc", "radios.json"), 0o644)
        for sv in self.s["services"]:
            table, chans, root = SERVICE_FILES[sv]
            for src, dst in ((table, p("etc/services", f"{sv}.json")), (chans, p("etc/channels", f"{sv}.json"))):
                shutil.copyfile(src, dst)
                os.chmod(dst, 0o644)
            if sv == SERVICE and self.aqc is not None:
                # The follow-on net in the copies (docs/ale-follow-on-channel.md): the channel table's calling and
                # traffic rows, and the follow-on reply mode in the service table's automatic modes.
                import services as service_rules
                service_path, chan_path = pathlib.Path(p("etc/services", f"{sv}.json")), pathlib.Path(p("etc/channels", f"{sv}.json"))
                service_table, chan_table = json.loads(service_path.read_text()), json.loads(chan_path.read_text())
                chan_table["channels"] = follow_on_marked(chan_table["channels"], *follow_on_pick(service_table, chan_table["channels"]))
                modes = service_table["messages"]["automatic_modes"]
                if service_rules.ALE_FOLLOW_ON_MODE not in modes:
                    modes.append(service_rules.ALE_FOLLOW_ON_MODE)
                # The stand's calls here are AQC-ALE's six characters (AQC_CALLS), which the template's seven-character
                # call pattern does not match: the copy's pattern is the made-up prefix, a digit, two letters, a digit.
                service_table["keying"]["call_pattern"] = "^QQ[0-9][A-Z]{2}[0-9]$"
                service_path.write_text(json.dumps(service_table))
                chan_path.write_text(json.dumps(chan_table))
                self.write_aqc_table()
            if sv == SECOND and self.encrypt_second:
                service_path = pathlib.Path(p("etc/services", f"{sv}.json"))
                service_table = json.loads(service_path.read_text())
                service_table["messages"]["encryption"] = True
                service_path.write_text(json.dumps(service_table))
            if sv == SERVICE and self.peer is self.s:
                # Only the self-receive stand needs the uncoded 4800S Compose case.
                service_path = pathlib.Path(p("etc/services", f"{sv}.json"))
                service_table = json.loads(service_path.read_text())
                modes = service_table["radio"]["payload_modes"]
                if "4800S" not in modes:
                    modes.append("4800S")
                service_path.write_text(json.dumps(service_table))
            if sv == SERVICE and self.voice_modes:
                service_path = pathlib.Path(p("etc/services", f"{sv}.json"))
                service_table = json.loads(service_path.read_text())
                radio = service_table["radio"]
                radio["voice_modes"] = list(self.voice_modes)
                modes = radio.setdefault("payload_modes", [])
                if "1200S" not in modes:
                    modes.append("1200S")
                service_path.write_text(json.dumps(service_table))
            plan = json.load(open(table, encoding="utf-8"))["receive"]["scan_plan"]
            os.makedirs(os.path.dirname(p("st", plan)), exist_ok=True)
            shutil.copyfile(os.path.join(root, plan), p("st", plan))
        for n in os.listdir(os.path.join(REPO, "plans", "radios")):
            shutil.copyfile(os.path.join(REPO, "plans", "radios", n), p("etc", "radios", n))
            os.chmod(p("etc", "radios", n), 0o644)
        # The cards as /proc/asound holds them: cardN directories (id, the PCM streams, usbid for a USB card) and each
        # card's id a link to its directory. CODEC is a USB sound card with capture and playback; FAKECARD has no PCM.
        for n, (card, streams, usb) in enumerate((("CODEC", ("pcm0c", "pcm0p"), True), ("FAKECARD", (), False))):
            os.makedirs(p(f"asound/card{n}"), exist_ok=True)
            write(p(f"asound/card{n}/id"), card + "\n", 0o644)
            for stream in streams:
                os.makedirs(p(f"asound/card{n}/{stream}"), exist_ok=True)
            if usb:
                write(p(f"asound/card{n}/usbid"), "0d8c:0014\n", 0o644)
            if not os.path.lexists(p("asound", card)):
                os.symlink(f"card{n}", p("asound", card))
        write(p("bin/amixer"), FAKE_AMIXER, 0o755)
        write(p("bin/arecord"), FAKE_ARECORD, 0o755)
        write(p("bin/aplay"), AIR_APLAY, 0o755)
        write(p("rx_guard.py"), RX_GUARD, 0o644)
        write(p("key_guard.py"), KEY_GUARD, 0o644)
        write(p("sched/net_schedule.txt"), "# DAY HHMM(Zulu) PLAN MODE -- T1 stand\nMON 0001 local/net_plans/scan.plan scan\n")
        write(p("sched/net_plans/scan.plan"), "# scan plan\nrate 8000000\nbw_khz 7000\ndwell 30\nwindow 7000000 7100000\n")
        # The radio rests on the service's park channel: the controller reads it as its park. A radio head
        # is tuned there by the controller through the fake Pi, which keeps its dial in the dial file.
        if self.head:
            self.build_pi()
        else:
            self.radio = FakeFT897(freq=park_dial_hz(), mode=0x01, eeprom=front_end_image())
            self.keep_dial()
        self.plan = p("db", f"{self.call}.channels")
        write(p("gk/gale-key.conf"), "".join(f"{k} = {v}\n" for k, v in {
            "ptt-port": p("gk/ptt.fake"), "ptt-line": "rts", "cat-ptt": "off", "audio-card": "FAKECARD",
            "station-dir": p("st"), "state-dir": p("gk/state"), "socket": self.key_sock,
            "unkey-socket": os.path.join(self.key_dir, "unkey.sock"), "channel-plan": self.plan, "outbox": p("spool"),
            "core-api": f"127.0.0.1:{self.s['api']}", "rx-socket": self.ctl_sock,
            "controller-unit": self.units.name(self.kind("rx")), "approver-socket": os.path.join(self.key_dir, "approve.sock")}.items()), 0o644)
        pathlib.Path(p("gk/ptt.fake")).touch()
        head = {"draws-upstream-env": p("pi/upstream.env"), "draws-send": p("bin/draws-send"),
                "draws-ssh-hold": "yes", "frontend-set": "no"} if self.head else {"cat-port": self.radio.path, "cat-baud": "4800"}
        rlsu = {}
        if self.rlsu_modems:
            addresses = {address(station): index * 32 for index, station in enumerate(STATIONS)}
            write(p("priv/rlsu-addresses.json"), json.dumps(addresses))
            rlsu = {"ale-rlsu-addresses": p("priv/rlsu-addresses.json"),
                    "ale-rlsu-generator": os.path.join(self.rlsu_modems, "ale3g-gen"),
                    "ale-rlsu-decoder": os.path.join(self.rlsu_modems, "ale3g-decode"),
                    "ale-rlsu-channel": "0", "ale-rlsu-busy-dbfs": "-50",
                    "ale-rlsu-order-lead-ms": "155" if self.head else "115"}
        self.rx_conf = {
            **head, **rlsu, "scu17-serial": "TEST0000", "audio-card": "CODEC",
            "decode": "no", "decode-unit": "none", "mover-unit": "no", "schedule-host": "local", "schedule-path": p("sched"),
            "store": p("store"), "terminal": f"rt-{self.k}", "min-free-gb": "0", "host-conf": p("gk/gale-key.conf"),
            "claim-max-s": str(CLAIM_MAX_S),
            "gale-key-socket": self.key_sock, "services-dir": p("etc/services"), "radio-table": p("etc/radios.json"),
            "control-socket": self.ctl_sock, "live-socket": self.live_sock,
            # Inside the stand, never the host's: no scanner here; the channel table of record above.
            "scanner-socket": os.path.join(self.run_dir, "ale-scan.sock"), "channels-dir": p("etc/channels"),
            "core-unit": self.units.name(self.kind("core")), "core-port": str(self.s["api"]),
            # ALE link control (docs/station-controller.md): ale-link under this controller, hearing
            # the station's own receive stream (the far station's air), as live-110a does.
            "ale-link": self.ale_link, "ale-port": str(self.s["ale"]),
            "ale-audio-source": f"rtp:{self.s['group']}:{self.s['rtp']}",
            # The 5066 node (tools/arq_ctl.py), its air the stand's s5066-channel (Alex, 2026-12-01: step 1 on the T1
            # stand, the node on s5066-channel for every case, all through gale-rx's gate)
            "s5066-node": self.s5066_node, "s5066-port": str(self.s["s5066"]),
            "s5066-channel-port": str(self.s["s5066rec"]), "s5066-air": f"channel:127.0.0.1:{self.s['chan']}",
            **S5066_STAND,
            **(LQA_STAND if self.lqa else {}),
            **({"s5066-air": "radio", "s5066-data-rate": str(appa_tx.MODES["600S"][0]),
                "appa-tx": f"127.0.0.1:{self.appa_port}", "appa-tx-spool": p("run", "appa.wav")}
               if self.arq_audio else {})}
        self.write_rx_conf()
        # Its node address and the other station's, in each service it works, as --fresh deploys them
        # (docs/deploy-station.md, "The 5066 node address"; one value per station per service), made up
        for sv in self.s["services"]:
            write(p("st/local", sv, "own_5066_address.txt"), f"# made up (T1 stand)\n0x{self.s['node']:07X}\n")
            write(p("st/local", sv, "peer_5066_addresses.txt"),
                  f"# made up (T1 stand)\n{address(self.peer, sv)} 0x{self.peer['node']:07X}\n")
        if self.head:
            self.seed_markers()
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": self.d, "GALE_M110A_TX_FILE": self.tx_file,
            "GALE_RX_ASOUND": p("asound"), "GALE_RX_AMIXER": p("bin/amixer"), "FAKE_AMIXER_STATE": p("amixer.json"),
            "GALE_RX_ARECORD": p("bin/arecord"), "GALE_RX_WORK": p("work"),
            "FAKE_ARECORD_STATE": p("arecord.state"), "FAKE_ARECORD_LOG": p("arecord.jsonl"),
            "GALE_KEY_ASOUND": p("asound"), "GALE_KEY_APLAY": p("bin/aplay"), "FAKE_APLAY_LOG": p("aplay.jsonl"),
            "RT_AIR_SPOOL": p("air"), "RT_AIR_DIAL": p("dial"), "GALE_KEY_TEST_MARKER_UID": str(os.getuid()),
            **({"GALE_RX_DRAWS_SSH": p("bin/pi-ssh"), "RT_PI_ENV": p("pi/station.env"), "RT_PI_BIN": p("pi/bin"),
                "RT_PI_DIAL": p("dial")} if self.head else {}),
            "GREYBEARD_SERVICES_DIR": p("etc/services"), "GREYBEARD_CHANNELS_DIR": p("etc/channels")}
        if self.voice_modes:
            for key in ("GALE_C2DEC", "GALE_MELPE_STREAM"):
                if key in os.environ:
                    self.env[key] = os.environ[key]
        self.rx_argv = [sys.executable, "-I", p("rx_guard.py"), p("rx_guard.jsonl"), os.path.join(TOOLS, "gale_rx.py"),
                        "--private", p("priv"), "--test-fakes"]
        self.key_argv = [sys.executable, "-I", p("key_guard.py"), p("key_guard.jsonl"), os.path.join(TOOLS, "gale_key.py"),
                         "--serve", "--conf", p("gk/gale-key.conf"), "--test-fakes"]
        # The launcher's arguments (tests/test_rehearse_sis.py core_argv), and the web this tree built.
        self.core_argv = [self.core_bin, "--db-dir", p("db"), "--captures", p("caps"), "--outbox", p("db/outbox"),
                          "--api-port", str(self.s["api"]), "--web-port", str(self.s["web"]), "--web-root", self.web_root,
                          "--link-socket", os.path.join(self.run_dir, "scan.sock"), "--link", "controller",
                          "--controller-socket", self.ctl_sock, "--controller-sis-dir", self.run_dir,
                          *([] if self.s.get("first_start") else ["--station", self.call]),
                          "--services-dir", p("etc/services"), "--services-unlocked",
                          "--radio-table", p("etc/radios.json"), "--modem-rx-fallback", p("priv/modem-rx"),
                          *getattr(self, "extra_core_args", ())]
        self.appa_argv = appa_tx.modem_argv(self.m110_lan, self.appa_port, p("run", "appa.wav"))
        self.live_argv = [sys.executable, "-I", os.path.join(TOOLS, "live_110a.py"), "run", "--modem", self.m110_lan,
                          "--out-dir", p("live"), "--group", self.s["group"], "--port", str(self.s["rtp"]),
                          "--modem-port", str(self.s["modem"]), "--feed", self.live_sock,
                          "--radio", HEAD_RADIO if self.head else RADIO]
        # Air goes to the other receiver, or to this one for the payload-mode walk.
        self.air_argv = [sys.executable, "-I", os.path.join(HERE, "rt_air.py"), "--spool", p("air"),
                         "--group", self.peer["group"], "--port", str(self.peer["rtp"]), "--status", p("air-status.json"),
                         "--dial-file", os.path.join(os.path.dirname(self.d), self.peer["key"], "dial"),
                         "--noise-file", self.noise_file]

    def write_rx_conf(self):
        """gale-rx.conf from rx_conf."""
        write(self.p("priv/gale-rx.conf"), "".join(f"{k} = {v}\n" for k, v in self.rx_conf.items()))

    def write_aqc_table(self):
        """The service table's copy with aqc-ale among its waveforms while the station works the service with AQC,
        and without it otherwise (the per-service AQC option, docs/ale-aqc.md); ale stays listed either way."""
        import services as service_rules
        path = pathlib.Path(self.p("etc/services", f"{SERVICE}.json"))
        table = json.loads(path.read_text())
        waveforms = [w for w in table["radio"]["waveforms"] if w != service_rules.AQC_ALE_WAVEFORM]
        if self.aqc:
            waveforms.append(service_rules.AQC_ALE_WAVEFORM)
        table["radio"]["waveforms"] = waveforms
        path.write_text(json.dumps(table))
        os.chmod(path, 0o644)

    def set_aqc(self, on):
        """AQC on or off for the service (the AQC stand): the service table's copy rewritten, the controller
        restarted to load it, and ready again with ale-link (started with or without --aqc-resource) and SIS
        served to the core. The core keeps the table it loaded at its start: it takes nothing from aqc-ale."""
        self.aqc = bool(on)
        self.write_aqc_table()
        self.units.restart(self.kind("rx"))
        self.ready("rx")
        self.wait(lambda: self.ctl({"cmd": "status"})["ale"]["running"], "ale-link under the controller")
        self.wait(lambda: SERVICE in ((self.ctl({"cmd": "status"}).get("sis") or {}).get("sockets") or []),
                  "SIS served to the core")
        self.wait(lambda: self.ctl({"cmd": "status"})["send_channel"].get(SERVICE) == park_channel(), "the send channel")

    def build_pi(self):
        """The radio head's fake Pi: its ssh, sudo, station.env and tx-enabled file, and draws-send here."""
        p = self.p
        for sub in ("pi/bin", "pi/etc"):
            os.makedirs(p(sub), exist_ok=True)
        write(p("bin/pi-ssh"), FAKE_PI_SSH, 0o755)
        write(p("bin/draws-send"), FAKE_DRAWS_SEND, 0o755)
        write(p("pi/bin/sudo"), FAKE_PI_SUDO, 0o755)
        write(p("pi/station.env"), f"TX_ENABLE_FILE={p('pi/etc/tx-enabled')}\n", 0o644)
        write(p("pi/upstream.env"), 'DRAWS_PI_HOST=stand@pi\n', 0o644)

    def keep_dial(self):
        """The FT-897D's dial, kept in the dial file the far station's air reads (rt_air.py --dial-file)."""
        import threading
        self._dial_stop = threading.Event()

        def run():
            last = None
            while not self._dial_stop.is_set():
                f = self.radio.freq if self.radio else None
                if f is not None and f != last:
                    tmp = self.p("dial.tmp")
                    with open(tmp, "w") as fh:
                        fh.write(f"{f}\n")
                    os.replace(tmp, self.p("dial"))
                    last = f
                self._dial_stop.wait(0.05)
        threading.Thread(target=run, daemon=True).start()

    def start(self, prog):
        argv = {"rx": self.rx_argv + ["run"], "key": self.key_argv, "core": self.core_argv, "live": self.live_argv,
                "air": self.air_argv, "appa": self.appa_argv}[prog]
        cwd = self.p("st", "local") if prog == "core" else self.d
        self.units.start(self.kind(prog), argv, cwd, self.env)

    def logs(self):
        return "".join(f"\n-- {self.k} {k}.log --\n{tail(os.path.join(self.units.logdir, f'{self.kind(k)}.log'))}"
                       for k in ("rx", "key", "core", "live", "air"))

    def wait(self, cond, what, timeout=60):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            try:
                if cond():
                    return
            except (OSError, ValueError, KeyError, TypeError) as e:
                last = e
            time.sleep(0.3)
        raise StandError(f"{self.call}: timed out waiting for {what}{f' ({last})' if last else ''}{self.logs()}")

    def ready(self, prog):
        if prog == "rx":
            # A radio head answers no "radio" (gale-key's request; none keys it): its status, with its radio row.
            ask = {"cmd": "status"} if self.head else {"cmd": "radio"}
            self.wait(lambda: os.path.exists(self.ctl_sock) and ask_unix(self.ctl_sock, ask).get("ok"),
                      "the controller's radio")
        elif prog == "key":
            self.wait(lambda: os.path.exists(self.key_sock) and ask_unix(self.key_sock, {"cmd": "status"}).get("ok"),
                      "gale-key")
        elif prog == "core":
            self.wait(lambda: api_call(self.s["api"], {"cmd": "status"}).get("ok"), "the core's API")

    def api(self, **req):
        return api_call(self.s["api"], req)

    def set_park(self, label, service=SERVICE):
        """The station parks on channel `label` of service: its service table's receive.park_channel, as the installer
        writes the table, then its controller restarted (the tables are read at start) and ready again, ALE link
        control running, the radio on that channel, and SIS served to the core. A stand without a scanner parks the
        called station where the caller calls (docs/test-procedure.md, 4a)."""
        path = self.p("etc/services", f"{service}.json")
        table = json.load(open(path, encoding="utf-8"))
        table["receive"]["park_channel"] = label
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(table, f, indent=2)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        self.units.restart(self.kind("rx"))
        self.ready("rx")
        self.wait(lambda: self.ctl({"cmd": "status"})["send_channel"].get(service) == label, f"the park {label}")
        self.wait(lambda: service in ((self.ctl({"cmd": "status"}).get("sis") or {}).get("sockets") or []),
                  "SIS served to the core")
        self.wait(lambda: self.ctl({"cmd": "status"})["ale"]["running"], "ale-link under the controller")

    def ctl(self, req):
        return ask_unix(self.ctl_sock, req)

    def live_status(self):
        with open(self.p("live", "status.json"), encoding="utf-8") as f:
            return json.load(f)

    def seed_markers(self):
        """gale-key's PTT and on-air approvals, in this stand's own test state, as
        tests/test_rehearse_sis.py writes them (believed under --test-fakes only). A radio head: the operator's
        DUMMY LOAD attestation on its fake Pi, as the DUMMY LOAD step writes it (gale_rx.unit_interlock_text), before
        its controller first starts (build), so the controller's start finds it there and believes it."""
        if self.head:
            if os.path.exists(self.p("pi/etc/tx-enabled")):
                return
            import datetime
            import gale_rx
            import radio_mode
            ant, why = radio_mode.current_antenna_hash(self.p("etc", "radios.json"), self.p("etc", "channels"),
                                                       os.getuid(), radio=HEAD_RADIO)
            if ant is None:
                raise StandError(f"{self.call}: the radio head's antenna setup: {why}")
            write(self.p("pi/etc/tx-enabled"), gale_rx.unit_interlock_text(
                HEAD_RADIO, gale_rx.gate_host(), datetime.datetime.now(datetime.timezone.utc), ant), 0o644)
            return
        for name in (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME):
            gale_key.write_marker(self.p("gk/state", name), {"marker": name, "host": gale_key.host_name(),
                                                             "written": "t1-stand", "ptt": "rts"})

    def close(self):
        if self._dial_stop is not None:
            self._dial_stop.set()
        if self.radio:
            self.radio.close()
            self.radio = None
        if self.socket_dir:
            self.socket_dir.cleanup()


def front_end_image():
    """The stand radio's EEPROM, as an FT-897D reads on its panel after someone pressed IPO and ATT: VFO A in VFO mode on the
    14 MHz record, NB on, AGC off, and IPO and ATT on in the 1.8 MHz and 14 MHz records, each with a neighbour byte that the
    set must keep (issue #116; tools/frontend_set.py). {address: byte}."""
    img = {0x0068: 0x80, 0x006A: 0x21, 0x006C: 0x05, 0x00A8: 0x00}
    for i in range(16):
        img[0x00BA + 28 * i + 3] = 0x41 + i   # the byte after each record's IPO/ATT byte
    img[0x00BA + 2] = 0x30
    img[0x00BA + 28 * 5 + 2] = 0x30 | 0x06
    return img


class Stand:
    """The pair and optional relay destination, brought up in the installer's order, each as the kiosk sets it up."""

    def __init__(self, core_bin, modem_bin, web_root, root=None, tag=None, out=print, self_copy=False, arq_audio=False, rlsu_modems=None,
                 aqc=False, lqa=False, groundzero=False, relay=False):
        """groundzero: the Ground Zero stand (issue #125): each call is its address in SECOND, whose table has encryption on.
        aqc: the AQC stand (AQC_CALLS, the follow-on net in the tables): B works the service with AQC from its start,
        A without it until Station.set_aqc, so A's first call to B is a baseline 2G call."""
        self.out = out
        self.check_gain = False
        self.specs = aqc_stations() if aqc else groundzero_stations() if groundzero else STATIONS
        self.arq_audio = arq_audio
        base = os.environ.get("TMPDIR") or os.path.join(REPO, ".t")
        os.makedirs(base, exist_ok=True)
        self.root = root or tempfile.mkdtemp(prefix="rs.", dir=base)
        self.tag = tag or f"{os.getpid()}-{int(time.time()) % 100000}"
        self.logdir = os.path.join(self.root, "logs")
        os.makedirs(self.logdir, exist_ok=True)
        self.units = Units(self.tag, {}, self.logdir)
        for f, what in ((core_bin, "the appliance-core binary"), (os.path.join(modem_bin, "m110_lan"), "m110_lan"),
                        (os.path.join(modem_bin, "m110a_tx_file"), "m110a_tx_file"),
                        (os.path.join(modem_bin, "ale-link"), "ale-link")):
            if not os.access(f, os.X_OK):
                raise StandError(f"no {what} at {f}")
        for f, what in ((os.path.join(modem_bin, "s5066-node"), "s5066-node"),
                        (os.path.join(modem_bin, "s5066-channel"), "s5066-channel")):
            if not os.access(f, os.X_OK):
                raise StandError(f"no {what} at {f}")
        if rlsu_modems:
            for program in ("ale3g-gen", "ale3g-decode"):
                if not os.access(os.path.join(rlsu_modems, program), os.X_OK):
                    raise StandError(f"no built {program} in the RLSU modem directory")
        self.channel = os.path.join(modem_bin, "s5066-channel")
        if not os.path.isfile(os.path.join(web_root, "index.html")):
            raise StandError(f"no built gale-web at {web_root}")
        a, b = self.specs
        self.st = [Station(a, self.root, a if self_copy else b, core_bin, modem_bin, web_root, self.units, arq_audio, rlsu_modems,
                           aqc=False if aqc else None, encrypt_second=groundzero, lqa=lqa),
                   Station(b, self.root, b if self_copy else a, core_bin, modem_bin, web_root, self.units, arq_audio, rlsu_modems,
                           aqc=True if aqc else None, encrypt_second=groundzero, lqa=lqa)]
        self.receiver = Station(RELAY_DEST, self.root, a, core_bin, modem_bin, web_root, self.units,
                                arq_audio=True) if relay else None
        self.noise_file = os.path.join(self.root, AIR_NOISE)

    @property
    def calls(self):
        return [x.call for x in self.st]

    def participants(self):
        return [*self.st, self.receiver] if self.receiver else self.st

    def up(self):
        if not systemd_user_ok():
            raise StandError("no user systemd manager answers: the stand gives each program a unit of its own")
        ports = PORTS + ([x.appa_port + offset for x in self.st for offset in range(3)] if self.arq_audio else [])
        if self.receiver:
            ports += sorted(station_ports(self.receiver.s) - set(PORTS))
        busy = [p for p in ports if not _port_free(p)]
        if busy:
            raise StandError(f"port(s) {busy} already in use: run t1 under the t1 ports lock, with nothing else on them")
        for x in self.participants():
            x.build()
            if self.check_gain and x is self.st[0]:
                write(x.p("priv/alc-rt-a.json"), json.dumps({"110a": -4}))
                x.env["RT_PLAYED_SIS"] = x.p("played-sis.wav")
            r = subprocess.run(x.rx_argv + ["refresh-schedule"], env=dict(os.environ, **x.env), capture_output=True,
                               text=True, timeout=60)
            if r.returncode != 0:
                raise StandError(f"{x.call}: gale-rx refresh-schedule: {(r.stdout + r.stderr).strip()[-600:]}")
        a, b = self.specs
        # the 5066 nodes' air (docs/s5066-node.md, "The simulated channel"): each station's gale-rx connects its side
        if not self.arq_audio:
            self.units.start("s5066-channel", [self.channel, "--a", f"127.0.0.1:{a['chan']}", "--b",
                                               f"127.0.0.1:{b['chan']}", *CHANNEL_ARGS], self.root)
        for x in self.participants():
            for prog in x.progs:
                x.start(prog)
            if x.s.get("first_start"):
                # No call yet: the core answers only setup calls until it is given one, as the kiosk's
                # first-start form gives it (setup_station), then starts the station.
                x.wait(lambda x=x: api_call(x.s["api"], {"cmd": "status"}).get("setup_needed") is True,
                       "the core's first-start setup")
                rep = x.api(cmd="setup_station", call=x.call)
                if not rep.get("ok"):
                    raise StandError(f"{x.call}: setup_station: {rep.get('error')}")
                x.wait(lambda x=x: api_call(x.s["api"], {"cmd": "status"}).get("station") == x.call,
                       "status.station to report the call set at first start")
            x.ready("core")
            # As the kiosk sets a station up (tests/test_harness_services.py): its call, the PTT line, and
            # each channel of the table of record by its label and service (channel_put takes no dial).
            # Each station is put in the other's book by the round trip itself.
            for req in (*({"cmd": "identity_set", "service": sv, "addresses": a} for sv, a in x.s["identity"].items()),
                        {"cmd": "settings_set", "key": "ptt-line", "value": "RTS"},
                        *({"cmd": "channel_put", "name": n, "service": sv} for sv in x.s["services"] for n in channel_labels(sv))):
                rep = x.api(**req)
                if not rep.get("ok"):
                    raise StandError(f"{x.call}: {req['cmd']}: {rep.get('error')}")
            # The installer's restart order (docs/station-controller.md, "The restart order").
            for prog in x.progs:
                self.units.restart(x.kind(prog))
                x.ready(prog)
            if x is not self.receiver:
                x.seed_markers()
            if self.arq_audio and x is not self.receiver:
                x.start("appa")
            x.start("live")
        for x in self.st:
            x.start("air")
        for x in self.participants():
            for sv in x.s["services"]:  # each service's send channel (its park) and its SIS socket served to the core
                x.wait(lambda x=x, sv=sv: x.ctl({"cmd": "status"})["send_channel"].get(sv) == park_channel(sv),
                       f"the {sv} send channel")
                x.wait(lambda x=x, sv=sv: sv in ((x.ctl({"cmd": "status"}).get("sis") or {}).get("sockets") or []),
                       f"{sv} SIS served to the core")
            x.wait(lambda x=x: x.live_status().get("dte_up") and x.live_status().get("modem_alive"), "the live decoder's modem")
        for x in self.st:
            x.wait(lambda x=x: x.ctl({"cmd": "status"})["ale"]["running"], "ale-link under the controller")
        for x in self.st:
            x.wait(lambda x=x: (x.ctl({"cmd": "status"}).get("arq") or {}).get("ready")
                   and x.ctl({"cmd": "status"})["arq"]["air"]["ready"], "the 5066 node under the controller, on its air")
        for x in self.participants():
            # The far station's air reaches this station's live decoder: multicast loops back on this host.
            x.wait(lambda x=x: x.live_status().get("received", 0) > 0,
                   f"RTP from the air on {x.s['group']}:{x.s['rtp']} (multicast on this host, TTL 0)", timeout=30)
        self.release_emcon()
        self.out(f"stand up: {self.calls[0]} web {self.specs[0]['web']} api {self.specs[0]['api']}, "
                 f"{self.calls[1]} web {self.specs[1]['web']} api {self.specs[1]['api']}; units {self.units.prefix}*")

    def release_emcon(self):
        """Every station's core has started: each one proved in EMCON, then released (release_station)."""
        for x in self.participants():
            self.release_station(x)

    def prove_emcon(self, x):
        """Each start of a core is in EMCON, with the cause "restart". It releases nothing. A case that starts a core
        again calls this after each start."""
        st = x.api(cmd="status")
        if st.get("emcon") is not True or st.get("emcon_cause") != "restart":
            raise StandError(f"{x.call}: its core started and is not in EMCON")

    def release_station(self, x):
        """Station x proved in EMCON since its start, then released by the two API calls, as the stand has no screen
        yet: the log names the count and the modes that it accepts (tools/emcon_start.py). A case that started a core
        again calls this directly before the part that must send, never as part of the start."""
        import emcon_start
        self.prove_emcon(x)
        try:
            emcon_start.release(lambda req: x.api(**req), self.out, x.call)
        except emcon_start.NotReleased as e:
            raise StandError(f"{x.call}: {e}") from None

    def set_noise(self, labels, peak, service=SERVICE):
        """The channels `labels` of service made noisy on the stand's air (rt_air.py --noise-file): every burst keyed
        on one of them is heard with uniform noise of that peak. No labels: the air is quiet again. The dials are read
        from the channel table of record here, and kept only in the stand's own file."""
        rows = json.load(open(SERVICE_FILES[service][1], encoding="utf-8"))["channels"]
        dials = {str(r["dial_hz"]): int(peak) for r in rows if r["label"] in labels}
        if len(dials) != len(set(labels)):
            raise StandError(f"no channel of {service} for some of {sorted(labels)}")
        if not dials:
            try:
                os.unlink(self.noise_file)
            except FileNotFoundError:
                pass
            return
        tmp = self.noise_file + ".tmp"
        with open(tmp, "w", encoding="ascii") as f:
            json.dump(dials, f)
        os.replace(tmp, self.noise_file)

    def close(self):
        """Every unit stopped, the fake radios closed. Never raises; safe to call twice."""
        self.units.stop_all()
        for x in self.participants():
            x.close()

    def remove(self):
        shutil.rmtree(self.root, ignore_errors=True)


def _port_free(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def build_modem(out_dir, jobs=None):
    """m110_lan, m110a_tx_file and the 110D m110d_tx, m110d_chan and m110d_rx into out_dir/bin, from this tree's third_party/m110-modem (the way
    scripts/rehearse_sis.sh builds m110a_tx_file), and the ALE and 5066 programs from this tree. Returns the bin directory."""
    src = os.path.join(REPO, "third_party", "m110-modem")
    b = os.path.join(out_dir, "modem")
    binp = os.path.join(out_dir, "bin")
    os.makedirs(binp, exist_ok=True)
    j = str(jobs or os.environ.get("GALE_JOBS") or 2)
    log = os.path.join(out_dir, "modem-build.log")

    def find(name):
        return next((os.path.join(dp, name) for dp, _, fs in os.walk(b) if name in fs), None)

    with open(log, "a") as f:
        def run(argv):
            f.write("$ " + " ".join(argv) + "\n")
            f.flush()
            if subprocess.run(argv, stdout=f, stderr=subprocess.STDOUT).returncode != 0:
                raise StandError(f"the modem build failed: {log}")
        run(["cmake", "-S", src, "-B", b, "-DCMAKE_BUILD_TYPE=Release"])
        # m110d_tx, m110d_chan and m110d_rx: T1's 110D WID 0 Poor gate (tests/test_m110d_wid0_poor.py, #23).
        appd = ("m110d_tx", "m110d_chan", "m110d_rx")
        run(["cmake", "--build", b, "--target", "m110a_modem", "m110_lan", *appd, "-j" + j])
        lib, lan = find("libm110a_modem.a"), find("m110_lan")
        if not lib or not lan:
            raise StandError(f"no {'libm110a_modem.a' if not lib else 'm110_lan'} after the build: {log}")
        for n in appd:
            built = find(n)
            if not built:
                raise StandError(f"no {n} after the build: {log}")
            shutil.copy2(built, os.path.join(binp, n))
        run(["g++", "-std=c++17", "-O2", "-D_USE_MATH_DEFINES", "-I" + src, "-I" + os.path.join(src, "src"),
             os.path.join(TOOLS, "m110a_tx", "m110a_tx_file.cpp"), lib, "-lpthread", "-o", os.path.join(binp, "m110a_tx_file")])
    shutil.copy2(lan, os.path.join(binp, "m110_lan"))
    # ale-link, the stand controllers' ALE link control (docs/station-controller.md, "ALE link control").
    ale = os.path.join(out_dir, "ale")
    with open(log, "a") as f:
        def run2(argv):
            f.write("$ " + " ".join(argv) + "\n")
            f.flush()
            if subprocess.run(argv, stdout=f, stderr=subprocess.STDOUT).returncode != 0:
                raise StandError(f"the ale-link build failed: {log}")
        run2(["cmake", "-S", REPO, "-B", ale, "-DCMAKE_BUILD_TYPE=Release"])
        targets = ("ale-link", "s5066-node", "s5066-channel", "ale3g-gen", "ale3g-decode")
        run2(["cmake", "--build", ale, "--target", *targets, "-j" + j])
    for n in targets:
        if not os.access(os.path.join(ale, n), os.X_OK):
            raise StandError(f"no {n} after the build: {log}")
        shutil.copy2(os.path.join(ale, n), os.path.join(binp, n))
    return binp


def main(argv):
    if len(argv) == 2 and argv[0] == "build":
        print(build_modem(os.path.abspath(argv[1])))
        return 0
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
