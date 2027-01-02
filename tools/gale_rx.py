#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""gale-rx: the station controller (docs/station-controller.md), the link controller for the
station's radios. It puts the FT-897D (through the SCU-17) on the scheduled net, or parks it
between nets, and records its audio continuously (docs/rx-scheduler.md). It holds the claim on
the radio, tunes a send's channel from the channel table after the service's table allows it, and
orders gale-key, the PTT gate, to key. It never keys itself.

  gale-rx run                 the scheduler and recorder (the systemd user unit runs this)
  gale-rx check               checks only: configuration, port identity (sysfs), card (procfs),
                              schedule copy, decoders. Opens no device.
  gale-rx now                 what the scheduler would do now: net or park, channel index. No
                              frequency is printed.
  gale-rx refresh-schedule    copy Gangleri's net schedule and plans into the private store
                              (by scp, or by file with schedule-host = local on Gangleri)
  gale-rx decode WAV          decode one closed recording (run by `run` at nice 19)
  gale-rx flush-buffer        move buffered recordings to the data store (run by `run` at nice 19)

gale-rx asserts no PTT, by construction. Keying is gale-key's alone, on gale-rx's order over
gale-key's socket:
  * This tool never imports gale_key, the stage 6a keying tool.
  * Every CAT byte goes through radio_drivers.Driver._write_frame (tools/radio_drivers.py), the
    only place that writes to a radio's port. Each radio is driven by its family's driver, from
    the data file its radio table row names (D16). Every frame first passes cat_guard.check_frame
    (tools/cat_guard.py, gale-key's), which refuses 0xBE in any position, then the family's
    allow-list, which refuses every keying command in code. For the FT-897D (the Yaesu 5-byte
    family) that allow-list is opcodes 01 (set frequency), 07 (set mode), 03 (read frequency
    and mode), E7 (read RX status) or BB (read EEPROM, even address 0004-1FFE: the control
    socket's eeprom_read), 10, F7 or BD (TX keyed state and meters: the control
    socket's tx_read, FT-857 and FT-897 only), the exact parameters those opcodes take, and no byte in any position
    08 (PTT on), which holds even if the radio and this tool lose frame alignment. BC (EEPROM
    write) and BE (factory reset) are in no allow-list.
  * The one mode gale-rx sets is DIG (the DATA jack, where the SCU-17's audio is), never USB or
    LSB: gale-key works only in DIG. All digital traffic is upper sideband: a channel is tuned
    only when the channel table (the core's channel plan) holds it as a USB channel of a service
    that has a table (tools/services.py); otherwise the slot parks, with a CHANNEL-REFUSED line.
    The radio's DIG/U menu is the operator's panel setting, and no program writes it.
  * Only the SCU-17's interface 00 (Enhanced COM Port, CAT) is opened, by its udev name
    /dev/scu17-cat or its by-id name, after sysfs shows USB 10c4:ea70 interface 00 and the
    pinned serial number. Interface 01, the Standard COM Port (PTT on RTS as shipped,
    /dev/scu17-ptt), is never opened. RTS and DTR are set low before open().
  * The CODEC is opened only for capture, by arecord. No player is ever run.
  * Native CAT only: cat-backend = hamlib is refused, because Hamlib writes its own frames and
    cat_guard cannot see them (gale-key refuses it for the same reason).

Schedule: a private copy of Gangleri's local/net_schedule.txt and local/net_plans/*.plan,
"DAY HHMM(Zulu) PLAN MODE  # PRIMARY/TRAFFIC + NETS". A slot runs until the next one, round
the week. A slot is a net slot when its plan holds channels ("record" or "voice" lines);
otherwise the radio parks. The copy is re-read at start, every schedule-refresh-h hours and
on SIGHUP.

Channel per net slot, in this order:
  1. slot-channels.txt in the private store: "DAY HHMM INDEX [MODE]" or "DAY HHMM park";
  2. the plan channel labelled with the first net designator after "+" in the slot's comment;
  3. the plan's first channel.
INDEX counts the plan's channels from 0 in file order ("record" then "voice" tokens as
they appear). MODE, when given, must be DIG: gale-rx sets DIG only.

Park: read once by CAT 03 at first start (before anything is set) and kept in
PRIVATE/park.txt. A park is tuned only as a channel of the channel table, named in its own
service; there is no override file.

Recording: 48 kHz stereo S16_LE from hw:CARD=CODEC,DEV=0, split at every slot boundary and
at each UTC hour. Names carry the slot or "park" and the UTC time, never a frequency. A
sidecar JSON names the channel by plan and index. Overruns are logged. Recording is local-first:
every recording, its results and payloads are written in the buffer (buffer-dir) and decoded
there; once closed, decoded and settled, the mover (flush-buffer, a child) lands each set on the
data store, STORE/greybeard-ale/TERMINAL/rx897/rec/ (private: 700 and 600), sha256-verified, and
publishes its CAPTURE.modems.json to rx897/captures/. The recorder's loop never touches the
store. Each recording's bursts go to the RX event log (docs/rx-scheduler.md section 7a).

No frequency is written to any log, file name, sidecar, store file, event or output; only
park.txt, slot-channels.txt and the schedule copy hold frequencies, all in the private store
(mode 700). The control socket's `radio` reply, for gale-key alone, is the one reply with a dial.
"""
import argparse
import base64
import binascii
import datetime
import fcntl
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import wave
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import nullcontext
from itertools import islice

# ---- CAT: the radio's protocol is its family's, in tools/radio_drivers.py, with the settings
# (baud, settle delays, mode codes, quirks) in the radio's data file (plans/radios/). What stays
# here is this host's port: the SCU-17's identity.
# Menu 019 CAT RATE offers 4800, 9600 and 38400; 4800 is the default (FT-897D OM p.54, p.57). The
# FT-897D's data file sets 4800, and gale-rx.conf's cat-baud must agree: a host faster than the
# radio can put a 08 byte on the radio's input.
BAUD = 4800
BY_ID = "/dev/serial/by-id/"
SCU17_USB = ("10c4", "ea70")
CAT_INTERFACE = "00"
PORT_NAME_RE = re.compile(r"^usb-Silicon_Labs_CP2105_[A-Za-z0-9_]*-if00-port0$")
# The fixed names tools/udev/99-greybeard-scu17*.rules gives the SCU-17's two ports by its CP2105
# serial (ID_SERIAL_SHORT): scu17-cat is interface 00 (Enhanced COM Port, CAT), scu17-ptt is
# interface 01 (Standard COM Port, PTT on RTS). gale-rx opens scu17-cat and never scu17-ptt.
UDEV_CAT, UDEV_PTT = "scu17-cat", "scu17-ptt"
# The control socket's eeprom_read (issue #116): addresses as four hex digits, at most this many per
# request, so one request holds this loop well under a second at 4800 baud.
EEPROM_ADDR_RE = re.compile(r"^[0-9A-Fa-f]{4}$")
EEPROM_READ_MAX = 16
# The front-end set (issue #116) runs once after the first CAT open, and again this often until it holds.
FRONTEND_RETRY_S = 60.0
PTY_SLAVE_MAJORS = range(136, 144)
SERIAL_MAJORS = (4, 188, 166)  # ttyS, ttyUSB, ttyACM

# ---- audio -------------------------------------------------------------------------------------
RATE, CHANNELS, SAMPLE_BYTES = 48000, 1, 2  # mono by default; "channels = 2" records stereo
READ_BYTES = RATE * CHANNELS * SAMPLE_BYTES // 10  # 0.1 s of stereo
PIPE_BYTES = 1 << 20  # 1 MB: about 10.9 s of mono (5.5 s stereo), so a slow CAT call cannot back arecord up
ALSA_BUFFER_US = 2_000_000  # arecord --buffer-time: 2 s in the driver before an overrun
LOW_NICE = 19  # decoders and the schedule copy, set explicitly; the capture runs at the unit's Nice=0
# Where an overrun falls in the recording is known only roughly: arecord reports it when it next
# reads, and up to one ALSA period (a quarter of the buffer, 0.5 s) may lie between. The estimate
# is the audio written so far plus what is still in the pipe; the window is OVERRUN_SLACK_S each
# side, plus the overrun's own length.
OVERRUN_SLACK_S = 1.0
CARD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")

# ---- paths and settings ------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
SELF = os.path.abspath(__file__)
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # gale_flac and m110a_check sit beside this file (python -I adds nothing)
# The 110A content check, shared with tools/modem_verdict.py: one verdict in the same words for
# every 110A burst from either radio.
from content_check import (  # noqa: E402,F401
    CHECK_FAILED, CONTENT_FIT, CONTENT_MATCH_S, CONTENT_PART, CONTENT_PREFIX, CONTENT_TIMEOUT_S,
    CONTENT_UNVERIFIABLE, OTHER_BYTES, bin_path, block_bytes, content_check, errno_name, is_real,
    run_content_check)
import content_check as _cc  # noqa: E402  (RESULTS, burst_result: the result words of every burst)
import burst_meta  # noqa: E402
# gale-key's 0xBE guard: every CAT frame gale-rx writes passes cat_guard.check_frame.
import cat_guard  # noqa: E402
# The radio drivers (D16): the protocol families, the one port write, and the data file parser.
import radio_drivers  # noqa: E402
from radio_drivers import (  # noqa: E402,F401
    FRAME_READ_FREQ_MODE, FRAME_READ_RX_STATUS, FREQ_RANGE_HZ, PTT_ON, CatError, Refused, bcd_freq, frame_set_freq,
    freq_bcd)
# The radio's mode, shared with gale-key (DIG), and the channel table, read from the core's plan.
import radio_mode  # noqa: E402
# The front-end set (issue #116): read, set by BC, read again.
import frontend_set  # noqa: E402
# The service tables' one loader (docs/services.md): valid means "has a table". Without it no table
# loads, so no channel is tuned and every claim and send is refused (the installer ships it from
# roadmap #18 stage 1 item 7).
try:
    import services  # noqa: E402
except ImportError:
    services = None
# The channel table of record (tools/channels.py). Without it, or without its directory, the core's
# channel plan is read, as in stage 1, for one release.
try:
    import channels  # noqa: E402
except ImportError:
    channels = None
# The scanner, the RSP2's driver under this controller (tools/scan_driver.py; docs/station-controller.md,
# "The scanner"). Without it the scan_* requests are refused and the schedule follows every worked service.
try:
    import audio_setup  # noqa: E402  (#122, #123: the sound card of each radio, and its levels)
except ImportError:
    audio_setup = None
try:
    import scan_driver  # noqa: E402
except ImportError:
    scan_driver = None
try:
    import gale_voice  # noqa: E402
except ImportError:
    gale_voice = None
# The STANAG 5066 SIS codec and server (tools/sis.py): the only link from the core (D11). Without
# it no SIS socket is opened, and a log line says why.
try:
    import sis  # noqa: E402
except ImportError:
    sis = None
# ALE link control (tools/ale_ctl.py; docs/station-controller.md, "ALE link control"): ale-link under
# this controller. Without it no ALE link is made, and a claim with `to` is refused.
try:
    import ale_ctl  # noqa: E402
except ImportError:
    ale_ctl = None
# The station's STANAG 5066 node (tools/arq_ctl.py; docs/station-controller.md, "The 5066 node"): ARQ behind the
# controller, on the ALE link. Without it a request with ARQ (transmission mode 1) is rejected.
try:
    import arq_ctl  # noqa: E402
except ImportError:
    arq_ctl = None
# A radio head (tools/radio_head.py; docs/station-controller.md, "A radio head: the 857Draws unit"):
# a radio the controller orders through the unit's own helpers, draws-setfreq and draws-send. Without
# it a radio table row with driver draws-unit is refused.
try:
    import radio_head  # noqa: E402
except ImportError:
    radio_head = None
# Set Mode P1 (p.65). gale-rx sets one mode, DIG: the DATA jack, where the SCU-17's audio is, with
# the radio's DIG/U menu as the operator set it (all digital traffic is USB). Never USB or LSB, which gale-key refuses to key in,
# so a key never follows a receive that left the radio in SSB. FM (08) would put the PTT-on byte in
# the frame.
MODES = {radio_mode.DIG: radio_mode.MODES[radio_mode.DIG]}
MODE_NAMES = {v: k for k, v in MODES.items()}
DEFAULT_MODE = radio_mode.DIG
# The RX event log (tools/rx_events.py, docs/rx-events.md). gale-rx runs without it: then no event
# line is written, and a log line says why once.
try:
    import rx_events  # noqa: E402
except ImportError:
    rx_events = None
PRIVATE_ROOT = os.path.expanduser("~/.local/share/greybeard-ale/private")
LIB = os.path.expanduser("~/.local/lib/greybeard-ale/rx-sched")
ANSWER_MODE = "ale"  # the grant for an ALE answer and its link termination (tools/ale_ctl.py)
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]  # Python weekday() order
WEEK_MIN = 7 * 1440
HOUR_SPLIT_GRACE_S = 300  # no hour split when a slot boundary follows within this
DEFAULTS = {
    # radio = none: no radio is connected (docs/station-controller.md, "No radio"). The controller serves its
    # control socket and opens no serial port and no sound card; every request that would key, tune or order a
    # transmission is refused. Empty: the radio the other settings name. Any other value is refused.
    "radio": "",
    "cat-port": "", "cat-baud": "4800", "scu17-serial": "", "audio-card": "CODEC",
    # The recorder's source (docs/station-controller.md, "The recorder on a stream"): empty records
    # audio-card by arecord; rtp:GROUP:PORT[:IFACE] records that RTP L16 stream (tools/rtp_send.py on
    # this host sends the card's audio there), through tools/live_110a.py cat.
    "audio-source": "",
    "schedule-host": "gangleri", "schedule-path": "greybeard-ale/local", "schedule-refresh-h": "6",
    "modem-commit": "", "bin-dir": os.path.join(LIB, "bin"), "decode": "yes",
    "recorded-decode-worker": "no",
    # Services whose recordings go to the worker whatever their table's overflow_engine says (docs/recorded-decode-worker.md,
    # "Which recordings go"): space or comma separated names; empty: the tables alone decide.
    "recorded-decode-services": "",
    "m110a-offsets": "0,-50,50,-100,100", "m110a-offset-jobs": "1", "m110a-max-message-s": "300",
    "min-free-gb": "10", "disk-check-s": "60", "health-every-s": "3600", "rx-status-every-s": "60", "cat-retry-s": "30", "channels": "1", "work-dir": "",
    # The front-end set at start (issue #116): "yes" sets IPO, ATT, NB and AGC on by BC (tools/frontend_set.py); "no" only for the unit tests
    "frontend-set": "yes",
    # ale-rx offset search: empty means ale-rx's own (the net-rx pass, about 1 CPU-s per audio s for
    # hard + soft); "0" is about 10x cheaper. Net recordings get the full pass, park recordings "0".
    "ale-offsets-net": "", "ale-offsets-park": "0", "backlog-h": "12",
    "cat-backend": "native",  # native only: hamlib is refused (check_backend)
    # gale-key's host file: channel-plan (the core's plan: the channel table, stage 1), outbox (where
    # a send's WAV and its result file are) and station-dir. gale-rx reads them there, never a copy.
    "host-conf": radio_mode.HOST_CONF,
    # The station controller (docs/station-controller.md): the service tables (empty: the loader's
    # default, /etc/greybeard-ale/services), the radio table, the longest claim on a radio, and the
    # longest a standing send waits for one.
    "services-dir": "", "radio-table": "/etc/greybeard-ale/radios.json", "claim-max-s": "120",
    "send-wait-s": "60",
    # ALE link control (docs/station-controller.md, "ALE link control"): ale-link's program (empty: no
    # ALE link is made), its control port on 127.0.0.1, and its receive stream (empty: audio-source).
    "ale-link": "", "ale-port": "4790", "ale-2g-port": "", "ale-audio-source": "",
    "ale-rlsu-addresses": "", "ale-rlsu-generator": "", "ale-rlsu-decoder": "",
    "ale-rlsu-channel": "", "ale-rlsu-busy-dbfs": "", "ale-rlsu-order-lead-ms": "",
    # The 5066 node (docs/station-controller.md, "The 5066 node"): its program (empty: none, and no ARQ), its SIS
    # port and the controller's record port on 127.0.0.1, the air it transmits on (radio: the Appendix A transmitter
    # below, on the stations; channel:127.0.0.1:PORT, a side of s5066-channel, on the T1 stand), and the test drop (choice 6 and the T1 stand only; T2 fails it on). Any
    # node timer as s5066-<key> (tools/arq_ctl.py NODE_DEFAULTS).
    "s5066-clients": "",  # additional SIS clients by IPv4 address, separated by spaces
    "s5066-node": "", "s5066-port": "4791", "s5066-channel-port": "4792", "s5066-air": "", "s5066-tx-mode": "", "arq-test-drop": "",
    # The Appendix A transmitter (docs/appa-tx.md): its TCP data socket (127.0.0.1:PORT; the port its units give,
    # scripts/units/gale-appa-tx*.service) and its --tx-out file. With s5066-air = radio the node's transmissions go
    # on the radio through it (arq_ctl RadioAir).
    "appa-tx": "127.0.0.1:3400", "appa-tx-spool": "",
    # The decoder runs in its own systemd user unit (systemd-run --user), so a gale-rx restart does
    # not kill it; "none" runs it as gale-rx's child, which a stop or restart kills.
    "decode-unit": "gale-rx-decode",
    # The recordings mover (flush-buffer) runs in its own transient user unit, gale-rx-mover (issue #14),
    # outside the live receiver's cgroup: nice 19, I/O idle, CPUQuota=50% (MOVER_UNIT_PROPS). "no" runs
    # it as gale-rx's child at nice 19 and I/O idle, inside the live unit's cgroup and any CPUQuota on it.
    "mover-unit": "yes",
    # appc_rx (110B Appendix C) holds the whole file in memory: longer recordings go in pieces of
    # appc-piece-s seconds overlapping by appc-overlap-s (see APPC_* below).
    "appc-piece-s": "1800", "appc-overlap-s": "600",
    # The decode unit's MemoryHigh and MemoryMax (see DECODE_UNIT_PROPS).
    "decode-memory-high": "4G", "decode-memory-max": "6G",
    # The data store (docs/rx-scheduler.md, "The store"): recordings and results go to
    # STORE/greybeard-ale/TERMINAL/RADIODIR/rec/ (the radio table row's recordings_dir), each decoded
    # recording's CAPTURE.modems.json to .../RADIODIR/captures/. terminal empty: this host's short name. buffer-dir empty: PRIVATE/rec,
    # where a recording goes while the store is not usable, until the buffer is moved to the store.
    # events-fallback empty: PRIVATE/modem-rx, the RX event log's fallback (tools/rx_events.py).
    "store": "/srv/greybeard-store", "terminal": "", "buffer-dir": "", "store-check-s": "60",
    "events": "yes", "events-fallback": "",
    # The decode unit's CPUQuota (systemd's, e.g. 150%): empty sets none.
    "decode-cpu-quota": "",
    # Decode defer (docs/rx-scheduler.md section 4a): no decode starts while the 1-minute load average
    # is over defer-load, or while the scanner's decode lag, read from scanner-lag-file, is over
    # defer-lag-s. Empty turns each off. Checked every defer-check-s while a decode waits.
    "defer-load": "", "defer-lag-s": "", "scanner-lag-file": "", "defer-check-s": "60",
    # preflight = yes: `run` refuses to start (exit 2) unless `gale_rx.py preflight` passes. It runs
    # first, in the main process; the unit on Gangleri sets it with GALE_RX_PREFLIGHT=yes and has no
    # ExecStartPre. docs/rx-scheduler.md section 5a.
    "preflight": "no",
    # The message core's API port on 127.0.0.1 (appliance-core, docs/api.md "Tuner"): with
    # tuner-via-core = yes, after each tune that sets the radio, gale-rx sends it tuner_channel
    # {channel} with the channel's designator (core ask C, one release). Empty: none sent.
    "core-port": "",
    # The LDG tuner daemon's socket (docs/ldg-tuner.md section 5; docs/station-controller.md, "The
    # tuner"): after each tune, tuner_channel {freq_hz, ant_rx, ant_tx} from the channel table.
    # Empty: the daemon's own default, $XDG_RUNTIME_DIR/ldg-tuner/control.sock. None there: none sent.
    "tuner-socket": "",
    # yes: tell the tuner through the core instead (stage 1's forward), for one release.
    "tuner-via-core": "no",
    # SIS (docs/station-controller.md, D11): the core's systemd unit (NAME.service), the only peer
    # served on sis-<service>.sock beside the control socket; the two client SAPs; the 110A mode of
    # every burst, built by gale-tx (its m110a_tx_file backend). A peer is served when its control
    # group is, whole and exactly, the one systemd gives for core-unit. core-cgroup, when set, is
    # that control group's path, and systemd is not asked: for the tests, and for a host whose
    # systemd cannot be asked.
    "core-unit": "", "core-cgroup": "", "sap-operator": "13", "sap-automatic": "14", "waveform-mode": "600S",
    "gale-tx": os.path.join(HERE, "gale_tx.py"),
    # gale-key's socket: the controller's orders (key, grant, revoke, a standing prepare, the steps on the
    # screen) go there. And the
    # guard (Alex: "Keep the guard"): before each tune gale-rx asks {"cmd":"status"} and defers the
    # tune when it answers keyed, does not answer within GUARD_TIMEOUT_S, or errs.
    "gale-key-socket": "/run/gale-key/key.sock",
    # gale-rx's control socket: the controller's requests (docs/station-controller.md). Empty: none.
    # The Gangleri unit sets /run/gale-rx/control.sock (RuntimeDirectory).
    "control-socket": "",
    # The live decoders' socket (docs/live-110a.md): each live 110A decoder (tools/live_110a.py
    # --feed) hands its bursts up here, and gale-rx sends each to the core as S_UNIDATA_INDICATION on
    # the SIS socket of the service its radio is on. A Unix SOCK_SEQPACKET socket, mode 0600, served to
    # this user alone. Empty: none.
    "live-socket": "",
    # The scanner's socket, the RSP2's driver (docs/station-controller.md, "The scanner"): the controller
    # polls its status and gives it its orders there. Empty: /run/user/UID/ale-scan.sock.
    "scanner-socket": "",
    # The channel table of record's directory (docs/station-controller.md, "The channel table"). Empty:
    # /etc/greybeard-ale/channels. With no such directory the core's channel plan is read (stage 1).
    "channels-dir": "",
    # The core's naming file (docs/station-controller.md, "The core's naming file"): written from the
    # channel table of record at start and on every channels_reload, mode 0600. Empty: none written.
    "names-file": "",
    # A radio head, the 857Draws unit (docs/station-controller.md, "A radio head"): its settings
    # file on this host (how ssh reaches the Pi, as its helpers read it), draws-send here,
    # draws-setfreq on the Pi, and draws-dry-run = yes to run draws-send with DRAWS_DRY_RUN=1 (it
    # contacts nothing and keys nothing; the send is answered as not keyed). Read only when the
    # radio table's transmitter has driver draws-unit.
    "draws-upstream-env": "~/.config/draws-station/upstream.env", "draws-send": "~/.local/bin/draws-send",
    "draws-setfreq": "/usr/local/bin/draws-setfreq", "draws-dry-run": "no",
    # Held-open ssh (Alex, 2026-12-01): yes, and every order to the unit rides one master connection
    # (tools/draws_ssh_held), kept this many seconds after its last session (ControlPersist). The
    # master's socket is under XDG_RUNTIME_DIR, else the private store (radio_head.hold_path).
    "draws-ssh-hold": "no", "draws-ssh-persist": "900",  # radio_head.HOLD_PERSIST_S (radio_head may be absent)
    # Where the controller writes a radio head's bursts for draws-send (unit_spool): empty, PRIVATE/unit-tx. On Har the
    # map's key line puts it in the RAM outbox, /run/greybeard/tx/unit-tx (issue #98; docs/gale-tx.md, "Outgoing
    # audio in RAM"), so a burst is written and read without touching a disk.
    "unit-spool": "",
    # The unit's RTP settings on this host (draws-rtp recv's own file): its ale-link reads that stream
    # when neither ale-audio-source nor audio-source names one (ale_ctl.Manager.source).
    "draws-rtp-env": "/etc/draws-station/rtp.env",
}
# Settings the unit fixes for its host (scripts/install_rx_sched.sh --profile): its Environment=
# lines win over gale-rx.conf, so the device names, the store folder and the decode limits are the
# ones the install rendered, and every child (the decode unit too) gets the same.
HOST_ENV = {"cat-port": "GALE_RX_CAT_PORT", "audio-card": "GALE_RX_AUDIO_CARD", "terminal": "GALE_RX_TERMINAL",
            "schedule-host": "GALE_RX_SCHEDULE_HOST", "schedule-path": "GALE_RX_SCHEDULE_PATH",
            "decode-cpu-quota": "GALE_RX_DECODE_CPU_QUOTA", "defer-load": "GALE_RX_DEFER_LOAD",
            "defer-lag-s": "GALE_RX_DEFER_LAG_S", "scanner-lag-file": "GALE_RX_SCANNER_LAG_FILE",
            "preflight": "GALE_RX_PREFLIGHT", "core-port": "GALE_RX_CORE_PORT",
            "control-socket": "GALE_RX_CONTROL_SOCKET", "scanner-socket": "GALE_RX_SCANNER_SOCKET",
            "mover-unit": "GALE_RX_MOVER_UNIT"}
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
UNIT_POLL_S = 10  # how often gale-rx asks systemd whether the decode unit still runs
# The scanner's WWV clock block (its status state "wwv"): no decode starts, and a running decode
# unit is frozen (cgroup freezer, nothing killed) until the block ends. A block runs at most 25 min
# (ale-scan's wwv_mins); past this, a decode goes on whatever the scanner says (docs/station-controller.md,
# "The scanner's WWV clock block").
WWV_STATE = "wwv"
WWV_HOLD_MAX_S = 30 * 60
# A freeze or thaw that systemctl did not answer 0 is tried again after this long. It is over the
# 20 s a failed try itself can take (two systemctl calls), so the main loop runs in between.
WWV_RETRY_S = 30
# gale-rx's stop thaws a decode it froze for that block. The thaw waits at most this long for
# systemctl, so it cannot hold the stop past the unit's TimeoutStopSec (20 s).
STOP_THAW_S = 5
UNIT_RETRY_S = 300  # after systemd-run fails twice (once after reset-failed), the wait before trying again
LIVE_MAX_CONNS = 8  # live decoders connected at once (one per radio and waveform)
LIVE_MSG_MAX = 1 << 20  # one burst message: its bytes in base64 and its times, as JSON
HEARD_MAX = 20  # status.heard: the last bursts sent up, newest first (docs/station-controller.md, "Heard")


def iso_ms(t):
    """A Unix time as ISO UTC with milliseconds, or None."""
    if not isinstance(t, (int, float)) or isinstance(t, bool):
        return None
    return utc_text(datetime.datetime.fromtimestamp(t, datetime.timezone.utc))


def recorded_live_evidence(radio, message, size, digest):
    """The live provenance a recording worker can join to its result."""
    return dict(src="live", event="decoded", stream=f"{radio}:live", waveform=message.get("waveform"),
                mode=message.get("mode"), eom=True, bytes=size, sha256=digest[:16], payload_sha256=digest,
                sample_utc=iso_ms(message.get("carrier_sample_utc")), result=_cc.UNVERIFIED,
                why="complete live decode")


LIVE_FAR_KEEP = 32  # far-station bursts whose content check may still come (live_check)


def live_decoded_event(radio, message, data, digest):
    """The RX event line of a far station's burst, decoded live, written as gale-rx takes it (#175): its mode,
    quality, byte count and sha256, result UNVERIFIED until the content check's "checked" line follows
    (live_check). A complete burst with a sample time carries the recording worker's provenance as well
    (recorded_live_evidence: payload_sha256, sample_utc), so one line serves both."""
    complete = message.get("complete") is True
    sample = message.get("carrier_sample_utc")
    if complete and type(sample) in (int, float) and 0 < sample < 253402300799:
        ev = recorded_live_evidence(radio, message, len(data), digest)
    else:
        ev = dict(src="live", event="decoded", stream=f"{radio}:live", waveform=message.get("waveform"),
                  mode=message.get("mode"), eom=complete, bytes=len(data), sha256=digest[:16], result=_cc.UNVERIFIED)
    ev["mode"] = heard_entry(0, "", b"", None, None, radio, message)["mode"]
    q = message.get("quality_db")
    if isinstance(q, (int, float)) and not isinstance(q, bool):
        ev["quality_db"] = q
    ev["why"] = ("decoded live with Appendix D EOM" if complete and message.get("waveform") == "110D" else
                 "decoded live with Appendix C EOM" if complete and message.get("waveform") == APPC_WAVEFORM else
                 "decoded live; the content check follows" if complete
                 else "decoded live, no end of message: its bytes are a prefix, not checked")
    return {k: v for k, v in ev.items() if v is not None}


def live_checked_event(far, record):
    """The "checked" line for a far station's burst: the content check's record (tools/content_check.py, run by
    the live decoder over the burst's own audio) in the words every view uses (burst_result), the same verdict
    path as the recorder's. A record that does not cover exactly this burst's bytes is never real."""
    if not isinstance(record, dict):
        record = {"verdict": "not checked", "why": "the check sent no record"}
    elif record.get("payload_bytes") not in (None, far["bytes"]):
        record = {"verdict": "not checked", "why": "the check's record is for other bytes"}
    result, why = _cc.burst_result(1, record)
    ev = {k: far.get(k) for k in ("stream", "waveform", "mode", "quality_db", "eom", "bytes", "sha256")}
    ev.update(src="live", event="checked", result=result, why=plain_why(why))
    return {k: v for k, v in ev.items() if v is not None}


def heard_check(result, record):
    """The check object of a live burst's status.heard entry (docs/station-controller.md, "Heard"), from
    the content check's result word and record. state: good (every byte verified), wrong, part (part of
    the bytes verified, or none, though the check ran), other (the check decoded other bytes) or none (the
    check was not possible). verified and bytes are counts, for good and part only. why is plain words."""
    record = record if isinstance(record, dict) else {}
    verdict = record.get("verdict")
    if result == _cc.REAL:
        state = "good"
    elif result == _cc.CONTENT_WRONG:
        state = "wrong"
    elif verdict in ("content ok", _cc.CONTENT_PART, _cc.CONTENT_PREFIX, _cc.CONTENT_UNVERIFIABLE):
        state = "part"
    elif record.get("why") == _cc.OTHER_BYTES:
        state = "other"
    else:
        state = "none"
    out = {"state": state}
    if state in ("good", "part"):
        for name, key in (("verified", "verified_bytes"), ("bytes", "payload_bytes")):
            v = record.get(key)
            if type(v) is int and v >= 0:
                out[name] = v
    return out


def node_payload(data):
    """Reserve leading sync and padded D_PDU headers for the link."""
    sync = b"\x90\xeb"
    if data.startswith(sync):
        return True
    # Match Link's arq_ctl.Deframer up to its header check, even without
    # that optional module. Waiting for the segment/trailer would expose
    # the inner message of a truncated frame to the bare-burst path.
    i = data.find(sync, 1)
    while i >= 0 and i + 6 <= len(data):
        m, h = data[i + 5] >> 5, data[i + 5] & 31
        end = i + 2 + m + h
        if m and h >= 6 and end <= len(data):
            crc = 0
            for byte in data[i + 2:end - 2]:
                crc ^= byte
                for _ in range(8):
                    crc = (crc >> 1) ^ (0x9299 if crc & 1 else 0)
            if crc == int.from_bytes(data[end - 2:end], "little"):
                return True
        i = data.find(sync, i + 1)
    return False


def heard_entry(seq, boot, data, service, channel, radio, m):
    """One status.heard entry (docs/station-controller.md, "Heard"): what was heard, on which
    channel, by which radio, with the modem's mode and the rate and interleave from its carrier detect
    (110D Appendix A, A.5.1.1.8) as live-110a reported them. Times are upper bounds. No payload."""
    def num(k):
        v = m.get(k)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    times = {k: iso_ms(num(src)) for k, src in (("carrier_utc", "carrier_sample_utc"),
                                                ("last_data_utc", "last_data_sample_utc"),
                                                ("no_carrier_utc", "no_carrier_sample_utc"))}
    # Rx rate and blocking factor from Carrier Detect (A.5.1.1.8); the interleave is bf / rate, 0.6 s
    # short and 4.8 s long, as tools/live_110a.py mode_of reads them.
    rate, bf = num("rate"), num("bf")
    span = bf / rate if rate and bf else None
    il = None if span is None else "S" if abs(span - 0.6) < 0.01 else "L" if abs(span - 4.8) < 0.01 else None
    mode = f"{int(rate)}{il}" if il else None
    if m.get("waveform") == "110D":
        mode = m.get("mode")
        if isinstance(mode, str) and re.fullmatch(r"D(?:0[SML]|(?:[1-9]|1[0-3])[USML])", mode):
            il = mode[-1]
        else:
            mode = il = None
    elif m.get("waveform") == APPC_WAVEFORM:
        appc_mode = re.fullmatch(r"C(3200|4800|6400|8000|9600|12800)(US|VS|S|M|L|VL)",
                                 str(m.get("mode")))
        if appc_mode and int(appc_mode[1]) == rate and (rate != 12800 or appc_mode[2] == "US"):
            mode, il = appc_mode[0], appc_mode[2]
    elif m.get("waveform") == "110A" and mode in ("600S", "1200S"):
        preamble_mode = mode[:-1] + "H"
        if m.get("mode") == preamble_mode:
            mode = preamble_mode
    return {"seq": seq, "boot": boot, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
            "service": service, "channel": channel, "radio": radio,
            "waveform": m.get("waveform") if isinstance(m.get("waveform"), str) else None,
            "mode": mode, "rate_bps": int(rate) if rate is not None else None, "interleave": il,
            "quality_db": num("quality_db"), **times,
            "time_basis": "rtcp" if any(times.values()) else None, "delivered": 0}
CORE_CGROUP_RETRY_S = 10.0  # while systemd gives no control group for core-unit: asked again this often
DECODE_RETRY_S, DECODE_TRIES = 60, 3  # a decode that ends without results: queued again after 60 s x try, 3 tries
BACKENDS = ("native",)

FAKES = False  # --test-fakes, tests only: set by main()

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
EXIT_CUT = 4  # gale-key's: keyed, then cut short


class ParseError(ValueError):
    """A private file that does not parse. The message names the file, line and field, never the
    value, because the value may be a frequency."""


# ---- frames: the CAT radio's driver -----------------------------------------------------------
# The CAT radio's data file (its radio table row's driver_file), once the radio table is read
# (Runner.load_tables, check): the schedule's channel checks below use its driver's rules. Until
# then they use the Yaesu 5-byte family's rules with gale-key's DIG byte (radio_mode), which are
# the FT-897D's; Runner.tune checks every tune again with the driver's own before it sends.
CAT_SPEC = None
CAT_UNIT = None  # the radio table's row of the transmitter when it is a radio head (draws-unit)


def check_frame(frame):
    """The Yaesu 5-byte family's allow-list with gale-key's DIG byte (radio_drivers)."""
    return radio_drivers.yaesu5_check_frame(radio_drivers.guard(frame), set(MODES.values()))


def frame_set_mode(mode):
    return radio_drivers.yaesu5_frame_set_mode(mode, MODES)


def settable(hz, mode, spec=None):
    """None when (hz, mode) can be sent to the CAT radio; the reason otherwise. Sends nothing. For a
    radio head, the unit's own rule (radio_head.settable)."""
    if spec is None and CAT_UNIT is not None:
        return radio_head.settable(hz, mode, CAT_UNIT)
    spec = spec or CAT_SPEC
    if spec is not None:
        return radio_drivers.settable(spec, hz, mode)
    try:
        check_frame(frame_set_freq(hz))
        check_frame(frame_set_mode(mode))
    except Refused as e:
        return str(e)
    return None


# ---- the port ----------------------------------------------------------------------------------

def by_id_dir():
    return (os.environ.get("GALE_RX_BYID") if FAKES else None) or BY_ID


def dev_dir():
    """/dev/, where the udev rule puts scu17-cat; under --test-fakes GALE_RX_DEVDIR may name a fixture."""
    return (os.environ.get("GALE_RX_DEVDIR") if FAKES else None) or "/dev/"


def sysfs_root():
    return (os.environ.get("GALE_RX_SYSFS") if FAKES else None) or "/sys"


def _read1(path):
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return None


def usb_identity(tty, sysfs="/sys"):
    """(idVendor, idProduct, bInterfaceNumber, serial) of a USB serial tty, from sysfs only."""
    d = os.path.realpath(os.path.join(sysfs, "class", "tty", tty, "device"))
    ifnum = None
    for _ in range(8):
        if not d or d == "/":
            break
        if ifnum is None and os.path.isfile(os.path.join(d, "bInterfaceNumber")):
            ifnum = _read1(os.path.join(d, "bInterfaceNumber"))
        if os.path.isfile(os.path.join(d, "idVendor")):
            return (_read1(os.path.join(d, "idVendor")), _read1(os.path.join(d, "idProduct")), ifnum,
                    _read1(os.path.join(d, "serial")))
        d = os.path.dirname(d)
    return None


def check_fake_target(path):
    """Under --test-fakes the port must resolve to a pty slave, never a real serial device."""
    target = os.path.realpath(path)
    try:
        st = os.stat(target)
    except OSError:
        st = None
    if st is not None and stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) in SERIAL_MAJORS:
        raise Refused("--test-fakes: the port resolves to a real serial device")
    if target.startswith("/dev/"):
        if not target.startswith("/dev/pts/") or st is None or not stat.S_ISCHR(st.st_mode) \
                or os.major(st.st_rdev) not in PTY_SLAVE_MAJORS:
            raise Refused("--test-fakes: the port is not a pty slave")


def find_cat_port(serial):
    """The by-id link naming the SCU-17 with this serial number, interface 00. Lists the
    directory only."""
    root = by_id_dir()
    try:
        names = sorted(n for n in os.listdir(root) if PORT_NAME_RE.match(n) and n.endswith(f"_{serial}-if00-port0"))
    except OSError:
        names = []
    if len(names) != 1:
        raise Refused(f"found {len(names)} SCU-17 interface 00 links in {BY_ID}: set cat-port")
    return os.path.join(root, names[0])


def check_serial(serial):
    if not serial or not re.fullmatch(r"[A-Za-z0-9]{4,32}", serial):
        raise Refused("scu17-serial is not set in gale-rx.conf: give the SCU-17's USB serial number")
    return serial


def check_cat_port(path, serial=None):
    """path when it is the SCU-17's CAT port (interface 00) with the pinned serial number; raises
    Refused otherwise. Reads the name, the link and sysfs. Opens nothing."""
    if not path:
        raise Refused("no CAT port")
    if path.startswith("/dev/pts/"):
        if FAKES and re.fullmatch(r"/dev/pts/[0-9]+", path):
            check_fake_target(path)
            return path
        raise Refused("a pty is allowed as the CAT port only with --test-fakes")
    if "scu17" in os.path.basename(path).lower():
        # The udev rule's name: scu17-cat in /dev only. The link is checked as a by-id link is.
        if path != dev_dir() + UDEV_CAT:
            raise Refused(f"only /dev/{UDEV_CAT} (USB interface 00, the SCU-17's Enhanced COM Port, CAT) is "
                          f"opened; /dev/{UDEV_PTT} (interface 01, Standard COM Port: PTT on RTS) and any other "
                          "scu17 name are never opened")
        if not os.path.islink(path):
            raise Refused(f"/dev/{UDEV_CAT} is not the udev rule's symlink")
        check_serial(serial)
        return _check_cat_tty(path, serial)
    root = by_id_dir()
    if not path.startswith(root):
        raise Refused(f"the CAT port must be /dev/{UDEV_CAT} or a {BY_ID} link")
    name = path[len(root):]
    if not name or "/" in name:
        raise Refused("the CAT port is not a by-id link")
    if "-if01-" in name or f"-if{CAT_INTERFACE}-" not in name:
        raise Refused("only USB interface 00 (the SCU-17's Enhanced COM Port, CAT) is opened; interface 01 "
                      "(Standard COM Port: PTT on RTS) is never opened")
    check_serial(serial)
    if not name.endswith(f"_{serial}-if00-port0"):
        raise Refused("the CAT port's by-id name does not carry the pinned SCU-17 serial number")
    return _check_cat_tty(path, serial)


def _check_cat_tty(path, serial):
    """The link's target: a USB serial tty that sysfs shows as the SCU-17 (10c4:ea70), interface 00,
    with the pinned serial number. path when it is; raises Refused otherwise."""
    target = os.path.realpath(path)
    if not re.fullmatch(r"/dev/ttyUSB[0-9]+", target):
        raise Refused("the CAT port does not resolve to a USB serial tty")
    ident = usb_identity(os.path.basename(target), sysfs_root())
    if ident is None:
        raise Refused("the CAT port's tty has no USB device in sysfs")
    if ident[:2] != SCU17_USB or ident[2] != CAT_INTERFACE:
        raise Refused(f"sysfs shows USB {ident[0]}:{ident[1]} interface {ident[2]}, not the SCU-17's "
                      f"{SCU17_USB[0]}:{SCU17_USB[1]} interface {CAT_INTERFACE}")
    if ident[3] != serial:
        raise Refused("sysfs shows another USB serial number than the pinned SCU-17's")
    if FAKES:
        check_fake_target(path)
    try:
        st = os.stat(target)
    except OSError as e:
        raise Refused(f"the CAT port: {e.strerror}")
    if not stat.S_ISCHR(st.st_mode):
        raise Refused("the CAT port is not a character device")
    return path


NO_RADIO_WHY = "no radio is connected (radio = none in gale-rx.conf)"
# The only requests answered with no radio: none of them keys, tunes or orders a transmission, and none opens a
# device. Every other request, a new one too, is refused.
NO_RADIO_REQUESTS = ("status", "cpu_activity", "channels", "channels_reload", "scan_status", "services_on",
                     "step_cancel")


def no_radio(conf):
    """True for radio = none. Refused for any value but empty and none: a mistyped value is never "none"."""
    v = conf.get("radio", "")
    if v not in ("", "none"):
        raise Refused("radio must be none (no radio is connected) or left out")
    return v == "none"


def check_backend(conf):
    """The CAT backend from gale-rx.conf: native only. Hamlib writes its own frames, which
    cat_guard's 0xBE check cannot see, and its receive role sets no DIG (gale-key refuses it too)."""
    b = conf.get("cat-backend", "native")
    if b == "hamlib":
        raise Refused("cat-backend hamlib is refused: Hamlib writes its own CAT frames, which cat_guard's 0xBE "
                      "check cannot see, and gale-rx sets DIG only; use native")
    if b not in BACKENDS:
        raise Refused("cat-backend must be native")
    return b


def open_cat_port(conf, path, serial_number, spec):
    """The SCU-17's CAT port, checked (check_cat_port), with the radio's family driver on it."""
    check_backend(conf)
    check_cat_port(path, serial_number)
    return radio_drivers.open_driver(spec, path)


def check_row_cat_port(path):
    """The CAT port a radio table row names (cat_port): a /dev/serial/by-id/ link to a serial tty, checked as
    check_other_port checks one, and never the SCU-17's interface 01 (its PTT port). path when it is; Refused
    otherwise. Opens nothing."""
    check_other_port(path)
    if not FAKES:
        ident = usb_identity(os.path.basename(os.path.realpath(path)), sysfs_root())
        if ident is not None and ident[:2] == SCU17_USB and ident[2] != CAT_INTERFACE:
            raise Refused(f"the row's cat_port is the SCU-17's interface {ident[2]}: only interface "
                          f"{CAT_INTERFACE} (CAT) is opened; interface 01 (PTT on RTS) is never opened")
    return path


def open_row_cat(conf, row, serial_number):
    """The CAT radio's family driver on its port: the row's cat_port when it names one (check_row_cat_port), else
    the SCU-17's (gale-rx.conf's cat-port, or the pinned serial's by-id link; check_cat_port)."""
    if row.get("cat_port"):
        check_backend(conf)
        return radio_drivers.open_driver(row["spec"], check_row_cat_port(row["cat_port"]))
    port = conf["cat-port"] or find_cat_port(check_serial(serial_number))
    return open_cat_port(conf, port, serial_number, row["spec"])


def check_other_port(path):
    """The port of a CAT radio other than the SCU-17's: under --test-fakes a pty slave; otherwise a
    /dev/serial/by-id/ link to a USB serial tty. path when it is; Refused otherwise."""
    if FAKES:
        check_fake_target(path)
        return path
    if not path.startswith(BY_ID) or not os.path.islink(path):
        raise Refused(f"a radio's port must be a {BY_ID} link")
    target = os.path.realpath(path)
    try:
        st = os.stat(target)
    except OSError as e:
        raise Refused(f"the radio's port: {e.strerror}")
    if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev) not in SERIAL_MAJORS:
        raise Refused("the radio's port is not a serial tty")
    return path


# ---- settings and private files ----------------------------------------------------------------

def read_kv(path):
    out = {}
    name = os.path.basename(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, ln in enumerate(f, 1):
            ln = ln.split("#", 1)[0].strip()
            if not ln:
                continue
            k, sep, v = ln.partition("=")
            if not sep:
                raise ParseError(f"{name} line {n}: not 'key = value'")
            out[k.strip().lower()] = v.strip()
    return out


def private_dir(conf_dir=None):
    return conf_dir or os.path.join(PRIVATE_ROOT, "rx-sched")


def ensure_private(d):
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)


def load_conf(pdir):
    conf = dict(DEFAULTS)
    path = os.path.join(pdir, "gale-rx.conf")
    if os.path.exists(path):
        conf.update(read_kv(path))
    for key, env in HOST_ENV.items():  # the unit's own settings win (HOST_ENV)
        if env in os.environ:
            conf[key] = os.environ[env].strip()
    if background_units() and conf["decode-unit"] == "none":
        conf["decode-unit"] = DEFAULTS["decode-unit"]
    if background_units():
        conf["mover-unit"] = "yes"  # the station units never run the mover in the live cgroup
    return conf


def write_private(path, text):
    """text to path (mode 600): a temporary file beside it, fsynced, then renamed into place."""
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path, obj):
    write_private(path, json.dumps(obj, indent=1) + "\n")


PARK_OVERRIDE = "park.override"  # retired: no file moves the radio past the table (station-controller.md)


def read_park(pdir):
    """(hz, mode, source) from park.txt, or None. There is no override file: a park.override left
    on disk is never read (Runner.reload logs it once)."""
    name = "park.txt"
    p = os.path.join(pdir, name)
    if not os.path.exists(p):
        return None
    kv = read_kv(p)
    if not re.fullmatch(r"[0-9]{6,9}", kv.get("hz", "")):
        raise ParseError(f"{name}: field hz is missing or not a whole number of Hz")
    mode = kv.get("mode", DEFAULT_MODE).upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9]{0,7}", mode):
        raise ParseError(f"{name}: field mode is not a mode name")
    return int(kv["hz"]), mode, "cat-03-first-start"


def store_park(pdir, hz, mode):
    write_private(os.path.join(pdir, "park.txt"),
                  "# read by CAT 03 at gale-rx's first start (private; never commit)\n"
                  f"hz = {hz}\nmode = {mode}\n")


# ---- the data store ----------------------------------------------------------------------------
# Recordings and results: STORE/greybeard-ale/TERMINAL/RADIODIR/rec/YYYY-MM-DD/, RADIODIR being the
# recordings_dir of the radio table's row for the radio the schedule drives (rx897 on Gangleri; see
# recordings_folder). Each decoded
# recording's CAPTURE.modems.json, with the payload files it lists beside it:
# STORE/greybeard-ale/TERMINAL/RADIODIR/captures/. Private: every directory from RADIODIR down is 0700
# and every file 0600, owned by the user gale-rx runs as.
#
# Recording is local-first: the recorder writes only the buffer (buffer-dir, default PRIVATE/rec),
# and the mover (flush_buffer, a child) lands closed, decoded, settled sets on the store. The store
# is written only while it is usable (probe_store): a mount point, not mounted read-only
# (rx_events.store_usable, the scanner launcher's own test), its greybeard-ale/TERMINAL folder
# there on the same file system (gale-rx never makes a folder above RADIODIR), and at least
# min-free-gb free. Every folder the mover makes or writes on the store must carry the st_dev the
# store's root had when it was found usable (its pin): a store unmounted under it leaves an empty
# mount point on the root file system, and a write there is refused (StoreGone), never
# "verified".
# The folder of a row with no recordings_dir, and of a station with no radio table: the one every
# station used before the column existed. Every table the repo installs names its folder.
LEGACY_RECORDINGS_DIR = "rx897"
RECORDINGS_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TERMINAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STORE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A temporary file: copy_verified's (.NAME.tmpPID) or write_private's (NAME.tmpPID). Never part of
# a set; swept from the store's folders once older than TMP_STALE_S and held open by no process.
TMP_RE = re.compile(r"^\.?[A-Za-z0-9][A-Za-z0-9._-]*\.tmp\d+$")
TMP_STALE_S = 3600
# A buffered FLAC written within this is not moved (a recording that is still being written,
# whatever its sidecar says).
FLUSH_SETTLE_S = 300
# The store probe (a child: an answer from a dead network store can take minutes) must answer
# within this, else the store counts as unusable ("not answering") and the probe is left behind;
# no new probe starts while it still runs.
PROBE_TIMEOUT_S = 10
# A set with no results moves anyway once its FLAC is this old: past gale-rx's start-up requeue
# (today and yesterday) and a day's margin, so a decode that gave up never strands audio.
STALE_UNDECODED_S = 3 * 86400
# Each flush retries the listing of a store set from the last this many days that has none.
PUBLISH_RETRY_DAYS = 7
# An emit-event child that has not written its line within this is stopped.
EVENT_WRITER_S = 30
# The mover never lands on a key (issue #98): while a frame is ordered or keyed (a claim's keyed, an ARQ frame
# held), a due mover is not started and a running one is stopped (SIGSTOP) and continued (SIGCONT) once the
# frame is over. One mover run is held for at most this many seconds in all (its deferred start and its
# pauses); past it, the run goes on unheld to its end, so a busy radio never keeps the buffer from draining.
MOVER_HOLD_MAX_S = 180.0


class StoreGone(OSError):
    """The store is not the file system it was when found usable (unmounted under gale-rx)."""


def terminal_of(conf):
    """The terminal's name: terminal in gale-rx.conf, else this host's short name."""
    t = conf.get("terminal") or socket.gethostname().split(".")[0]
    if not TERMINAL_RE.match(t):
        raise Refused("terminal must be a host name (letters, digits, _ . -)")
    return t


def store_root(conf):
    return (conf.get("store") or DEFAULTS["store"]).rstrip("/") or "/"


_FOLDER_CACHE = {}


def recordings_radio(conf):
    """(radio, folder) for the recordings: the radio table's row for the radio the schedule drives
    (cat_radio_of) and its recordings_dir (a row with no column reads as the legacy folder). With no
    radio table at all, the legacy Gangleri case: (None, legacy folder). A table that is there and
    refused raises Refused with the reason: nothing is written to the store then, and recordings
    wait in the buffer. Read from the table, so the mover, the probe and the recorder, which are
    separate processes, agree. docs/station-controller.md, "Each radio's recordings folder"."""
    path = conf.get("radio-table") or DEFAULTS["radio-table"]
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None, LEGACY_RECORDINGS_DIR
    except OSError as e:
        raise Refused(f"the radio table cannot be read ({errno_name(e)}): the recordings folder is not known")
    key = (path, st.st_mtime_ns, st.st_ino, st.st_size, FAKES)
    if key not in _FOLDER_CACHE:
        try:
            radios = load_radio_table(path, table_owner_uid())
            name = cat_radio_of(radios)
            res = (name, radios[name].get("recordings_dir") or LEGACY_RECORDINGS_DIR) if name else (None, LEGACY_RECORDINGS_DIR)
        except Refused as e:
            res = Refused(f"the radio table is refused ({e}): the recordings folder is not known")
        _FOLDER_CACHE.clear()
        _FOLDER_CACHE[key] = res
    if isinstance(_FOLDER_CACHE[key], Refused):
        raise _FOLDER_CACHE[key]
    return _FOLDER_CACHE[key]


def recordings_folder(conf):
    return recordings_radio(conf)[1]


def recordings_dir(conf, sub=None):
    d = os.path.join(store_root(conf), "greybeard-ale", terminal_of(conf), recordings_folder(conf))
    return os.path.join(d, sub) if sub else d


def buffer_root(pdir, conf):
    return conf.get("buffer-dir") or os.path.join(pdir, "rec")


def events_fallback(pdir, conf):
    return conf.get("events-fallback") or os.path.join(pdir, "modem-rx")


def _under(p, root):
    return p == root or p.startswith(root.rstrip("/") + "/")


def check_store_conf(pdir, conf):
    """Refused unless: store is absolute and not "/"; buffer-dir and events-fallback, when set,
    are absolute; neither the buffer nor the event fallback lies inside the store or holds it (a
    buffer on the store would be moved onto itself, and its only copy unlinked); store-check-s is
    a finite number of seconds over 0."""
    import math
    worker = conf.get("recorded-decode-worker", "no")
    if worker not in ("yes", "no"):
        raise Refused("recorded-decode-worker must be yes or no")
    if worker == "yes" and (conf.get("events", "yes") != "yes" or rx_events is None):
        raise Refused("recorded-decode-worker needs the RX event writer")
    if not re.fullmatch(r"[a-z0-9_-]*(?:[ ,]+[a-z0-9_-]+)*", conf.get("recorded-decode-services", "").strip()):
        raise Refused("recorded-decode-services must be service names (lower case, digits, _ and -) separated by spaces or commas")
    s = conf.get("store") or DEFAULTS["store"]
    if not os.path.isabs(s) or os.path.realpath(s) == "/":
        raise Refused("store must be an absolute path, and not /")
    for k in ("buffer-dir", "events-fallback"):
        if conf.get(k) and not os.path.isabs(conf[k]):
            raise Refused(f"{k} must be an absolute path")
    sr = os.path.realpath(s)
    for k, p in (("buffer-dir", buffer_root(pdir, conf)), ("events-fallback", events_fallback(pdir, conf))):
        rp = os.path.realpath(p)
        if _under(rp, sr) or _under(sr, rp):
            raise Refused(f"{k} must not lie inside the store or hold it")
    try:
        v = float(conf.get("store-check-s", DEFAULTS["store-check-s"]))
    except ValueError:
        v = float("nan")
    if not (math.isfinite(v) and v > 0):
        raise Refused("store-check-s must be a finite number of seconds over 0")


def _store_check(root):
    """rx_events.store_usable's test, for a host without rx_events.py."""
    try:
        if not os.path.ismount(root):
            return False, "is not mounted (not a mount point)"
        if os.statvfs(root).f_flag & os.ST_RDONLY:
            return False, "is mounted read-only"
    except OSError as e:
        return False, f"is not readable: {e.strerror or e}"
    return True, None


def _fake_mounted():
    """Under --test-fakes: GALE_RX_TEST_STORE_USABLE=1 or 0, or file:PATH (mounted while PATH
    exists), stands in for the mount-point test only. None when not set."""
    v = os.environ.get("GALE_RX_TEST_STORE_USABLE") if FAKES else None
    if v is None:
        return None
    return os.path.exists(v[5:]) if v.startswith("file:") else v == "1"


def store_usable(conf):
    """(True, None), or (False, why): the store is used only while it is a mount point and not
    mounted read-only."""
    fake = _fake_mounted()
    if fake is not None:
        return (True, None) if fake else (False, "is not mounted (test)")
    root = store_root(conf)
    return rx_events.store_usable(root) if rx_events is not None else _store_check(root)


def store_free_gb(path):
    if FAKES and os.environ.get("GALE_RX_TEST_STORE_FREE_GB"):
        return float(os.environ["GALE_RX_TEST_STORE_FREE_GB"])
    return free_gb(path)


def probe_store(conf):
    """The store as gale-rx may write it now: {"ok": True, "dev", "free_gb"}, or {"ok": False,
    "why"} (and "full" when it is only short of space). This touches the store (stat, statvfs):
    the recorder runs it in a child with a timeout (store-probe), never in its loop."""
    ok, why = store_usable(conf)
    if not ok:
        return {"ok": False, "why": f"store {why}"}
    try:
        root, term = store_root(conf), os.path.dirname(recordings_dir(conf))
    except Refused as e:
        return {"ok": False, "why": str(e)}
    try:
        dev = os.stat(root).st_dev
        st = os.stat(term)
    except FileNotFoundError:
        return {"ok": False, "why": "the store has no greybeard-ale/TERMINAL folder (gale-rx never makes it)"}
    except OSError as e:
        return {"ok": False, "why": f"the store is not readable ({errno_name(e)})"}
    if not stat.S_ISDIR(st.st_mode) or st.st_dev != dev:
        return {"ok": False, "why": "the store's TERMINAL folder is not on the store's file system"}
    try:
        free = store_free_gb(term)
    except OSError as e:
        return {"ok": False, "why": f"the store is not readable ({errno_name(e)})"}
    if free < float(conf.get("min-free-gb", DEFAULTS["min-free-gb"])):
        return {"ok": False, "full": True, "dev": dev, "free_gb": round(free, 1), "why": "store below min-free-gb"}
    return {"ok": True, "dev": dev, "free_gb": round(free, 1)}


def store_same(conf, dev):
    """True while the store is still usable and its root and TERMINAL folder carry dev."""
    ok, _ = store_usable(conf)
    if not ok:
        return False
    try:
        return (os.stat(store_root(conf)).st_dev == dev
                and os.stat(os.path.dirname(recordings_dir(conf))).st_dev == dev)
    except (OSError, Refused):
        return False


def store_dir(conf, sub, dev):
    """STORE/greybeard-ale/TERMINAL/RADIODIR/SUB, made from RADIODIR down (0700), never above it: a
    missing TERMINAL folder raises. Every folder made or found must be a real folder on the
    store's file system (st_dev dev, the root's when found usable), else StoreGone."""
    top = recordings_dir(conf)
    if os.stat(os.path.dirname(top)).st_dev != dev:
        raise StoreGone("the store's TERMINAL folder is not on the store")
    d, parts = top, [p for p in (sub or "").split("/") if p]
    for i in range(len(parts) + 1):
        if i:
            d = os.path.join(d, parts[i - 1])
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_dev != dev:
            raise StoreGone("a store folder is not on the store")
        if st.st_mode & 0o777 != 0o700:
            os.chmod(d, 0o700)
    return d


def prepare_buffer(pdir, conf, day=None):
    """The buffer, and its day folder when given. A buffer-dir gale-rx makes is 0700; one that was
    there before and is not gale-rx's own (a buffer-dir set in gale-rx.conf) is never chmod'ed.
    Day folders are gale-rx's own: 0700."""
    b = buffer_root(pdir, conf)
    os.makedirs(os.path.dirname(b), exist_ok=True)
    try:
        os.mkdir(b, 0o700)
    except FileExistsError:
        if not conf.get("buffer-dir"):
            os.chmod(b, 0o700)
    if day is None:
        return b
    d = os.path.join(b, day)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    os.chmod(d, 0o700)
    return d


def sha256_file(path):
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
            n += len(b)
    return h.hexdigest(), n


def fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_verified(dst, data, dev=None):
    """data to dst (mode 600): a hidden temporary file beside it, on the store's file system when
    dev is given, fsynced, renamed into place, the folder fsynced."""
    tmp = os.path.join(os.path.dirname(dst), f".{os.path.basename(dst)}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            if dev is not None and os.fstat(out.fileno()).st_dev != dev:
                raise StoreGone("the file is not on the store")
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(os.path.dirname(dst))


def copy_verified(src, dst, dev=None):
    """Copy src to dst (mode 600): a hidden temporary file beside dst (on the store's file system
    when dev is given), fsynced, read back and its sha256 compared with src's, then renamed into
    place. Returns (sha256, bytes). Raises OSError (StoreGone off the store), or ValueError when
    the copy does not read back as the source; nothing is left at dst then."""
    want, n = sha256_file(src)
    tmp = os.path.join(os.path.dirname(dst), f".{os.path.basename(dst)}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            if dev is not None and os.fstat(out.fileno()).st_dev != dev:
                raise StoreGone("the copy is not on the store")
            for b in iter(lambda: f.read(1 << 20), b""):
                out.write(b)
            out.flush()
            os.fsync(out.fileno())
        got, m = sha256_file(tmp)
        if got != want or m != n:
            raise ValueError("the copy does not read back as the source")
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(os.path.dirname(dst))
    return want, n


def move_set(src_dir, names, dst_dir, log=None, dev=None, still=None):
    """Move one recording's files (a set: its FLAC, sidecar, results and extras) from the buffer to
    the store, whole or not at all.
    - Every file is first copied and verified (copy_verified: sha256 of the store copy read back
      against the buffered file, on the store's file system dev). A file already on the store with
      the same sha256 counts as copied, unless it is the buffered file itself (the same file by
      two paths: then nothing is done, since an unlink would remove the only copy).
    - Before any buffered file is unlinked, the store is checked again (still(): usable, the same
      file system) and every copy must be on dev.
    - Only then are the buffered copies unlinked (a real unlink, never a trash), the FLAC last.
      A stop between two unlinks leaves part of the set in the buffer, every file of it verified
      on the store: the next flush finds them all there (already_on_store) and unlinks the rest.
    - When any step before the unlinks fails, the copies made by this call are removed and the
      whole set stays in the buffer.
    Each step is logged by count, size and sha256 prefix, never by file name (a name carries the
    slot). Returns the number of files moved (0 when the set stayed)."""
    order = sorted(n for n in names if not n.endswith(".flac")) + sorted(n for n in names if n.endswith(".flac"))
    made, total = [], 0
    try:
        for n in order:
            src, dst = os.path.join(src_dir, n), os.path.join(dst_dir, n)
            if os.path.lexists(dst):
                if os.path.samefile(src, dst):
                    raise FileExistsError("the buffer and the store are the same file")
                if os.path.islink(dst) or sha256_file(dst) != sha256_file(src):
                    raise FileExistsError("another file of that name is on the store")
                digest, size = sha256_file(src)
            else:
                digest, size = copy_verified(src, dst, dev)
                made.append(dst)
            total += size
            if log:
                log("buffer-copy-verified", bytes=size, sha256=digest[:16])
        if still is not None and not still():
            raise StoreGone("the store changed before the buffered copies were removed")
        for n in order:
            dst = os.path.join(dst_dir, n)
            if dev is not None and os.stat(dst).st_dev != dev:
                raise StoreGone("a copy is not on the store")
            if os.path.samefile(os.path.join(src_dir, n), dst):
                raise FileExistsError("the buffer and the store are the same file")
    except (OSError, ValueError) as e:
        for p in made:  # only what this call made: the buffered set is untouched
            try:
                os.unlink(p)
            except OSError:
                pass
        if log:
            log("buffer-set-kept", count=len(order), error=type(e).__name__,
                why="a file did not copy and verify on the store: the whole set stays in the buffer")
        return 0
    gone = 0
    for n in order:  # every file verified on the store: now the buffered copies go
        try:
            os.unlink(os.path.join(src_dir, n))
            gone += 1
        except FileNotFoundError:
            gone += 1
        except OSError as e:
            if log:
                log("buffer-unlink-failed", error=type(e).__name__)
    if log:
        log("buffer-set-moved", count=gone, bytes=total)
    return gone


def open_paths():
    """Every path some process of this user holds open (/proc/*/fd), for the temporary sweep."""
    held = set()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return held
    for p in pids:
        fd = os.path.join("/proc", p, "fd")
        try:
            for n in os.listdir(fd):
                try:
                    held.add(os.readlink(os.path.join(fd, n)))
                except OSError:
                    pass
        except OSError:
            pass
    return held


def sweep_tmps(d, held, log=None, now=None):
    """Remove the temporary files (TMP_RE) a killed writer left in d: regular files older than
    TMP_STALE_S that no process holds open. Logged by count only."""
    now = time.time() if now is None else now
    n = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for x in names:
        p = os.path.join(d, x)
        if not TMP_RE.match(x):
            continue
        try:
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode) and now - st.st_mtime > TMP_STALE_S and os.path.realpath(p) not in held:
                os.unlink(p)
                n += 1
        except OSError:
            pass
    if n and log:
        log("store-tmp-swept", count=n)
    return n


def decoding_now(pdir):
    """The recording a decoder is decoding now, or None, or "?" when a decoder holds decode.lock
    and its PRIVATE/decoding.json cannot be read (then every set waits). The decoder writes
    decoding.json once it holds decode.lock, and removes it when done."""
    try:
        fd = os.open(os.path.join(pdir, "decode.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError:
        return "?"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    except BlockingIOError:
        pass
    finally:
        os.close(fd)
    try:
        with open(os.path.join(pdir, "decoding.json"), encoding="utf-8") as f:
            p = json.load(f).get("path")
        return os.path.realpath(p) if isinstance(p, str) else "?"
    except (OSError, ValueError, AttributeError):
        return "?"


def flush_settle_s():
    if FAKES and os.environ.get("GALE_RX_TEST_FLUSH_SETTLE_S"):
        return float(os.environ["GALE_RX_TEST_FLUSH_SETTLE_S"])
    return FLUSH_SETTLE_S


def already_on_store(d, names, dd, dev):
    """True when every one of these buffered files has a copy on the store (dd, on dev) with the
    same sha256: a set whose earlier move was cut short between its unlinks."""
    try:
        for n in names:
            dst = os.path.join(dd, n)
            if (not os.path.isfile(dst) or os.path.islink(dst) or os.stat(dst).st_dev != dev
                    or os.path.samefile(os.path.join(d, n), dst) or sha256_file(dst) != sha256_file(os.path.join(d, n))):
                return False
        return bool(names)
    except OSError:
        return False


def worker_eligible(conf, tables, side):
    """A closed recording goes to the worker when its service's table allows the overflow engine, or the service is
    named in recorded-decode-services (the station's own opt-in, for a table that keeps its scan windows local)."""
    table = tables.get(side.get("service"), {})
    named = re.split(r"[ ,]+", conf.get("recorded-decode-services", "").strip())
    return (conf.get("recorded-decode-worker") == "yes" and conf.get("decode", "yes") == "yes"
            and side.get("closed") is True
            and (table.get("receive", {}).get("overflow_engine") is True or side.get("service") in named))


def prepare_recorded_decode(base, side, fallback):
    """Attach the exact recording digest and fallback provenance before moving the set."""
    side["decode_pending"] = sha256_file(base + ".flac")[0]
    side["fallback_live"] = rx_events.live_recording_observations(fallback, side)
    write_json(base + ".json", side)


def set_ready(d, stem, names, conf, now, worker=False):
    """None when the set may move, else the reason it waits: open (its sidecar is not closed),
    recent (its FLAC was written within FLUSH_SETTLE_S), undecoded (no results yet, or results
    that ask for the gap re-decode), unless decode = no or the FLAC is past STALE_UNDECODED_S
    (gale-rx no longer requeues it: a decode that gave up)."""
    if read_side(os.path.join(d, stem)).get("closed") is not True:
        return "open"
    flac = os.path.join(d, stem + ".flac")
    age = now - os.path.getmtime(flac) if os.path.exists(flac) else float("inf")
    if age < flush_settle_s():
        return "recent"
    if not worker and conf.get("decode", "yes") == "yes" and age < STALE_UNDECODED_S:
        if stem + ".results.json" not in names:
            return "undecoded"
        res, _ = read_results(os.path.join(d, stem))
        if res is not None and res.get("gap_redecode") == GAP_PENDING:
            return "undecoded"
    return None


def has_listing(cap, stem):
    pat = re.compile(rf"^{re.escape(stem)}(?:\.r\d+)?\.modems\.json$")
    try:
        return any(pat.match(n) for n in os.listdir(cap))
    except OSError:
        return False


def flush_buffer(pdir, conf, exclude=(), log=None):
    """Move the buffer's recording sets to the store's rx897/rec/, then publish each moved set's
    CAPTURE.modems.json from the store copy. A set moves when it is closed, decoded and settled
    (set_ready), is not in exclude (the open recording, the queued ones, the one in decode) and is
    not the one a decoder holds (decoding_now). A set whose files all have verified copies on the
    store already (an earlier move cut short between its unlinks) is finished: its remaining
    buffered files are unlinked. Every pass also publishes, from the store, any set of the last
    PUBLISH_RETRY_DAYS that has results and no listing yet (a publish that failed before). The
    store is checked before each set and again before its buffered copies are unlinked (move_set),
    against the st_dev it had when found usable. Stale temporaries are swept from each buffer day
    folder, each store day folder written and captures/. Empty buffer day folders are removed,
    except today's and those of a kept recording. Returns the number of files moved, or None when
    the store is not usable."""
    st = probe_store(conf)
    if not st["ok"]:
        if log:
            log("buffer-flush-skipped", why=st["why"])
        return None
    dev = st["dev"]

    def still():
        return store_same(conf, dev)
    buf = buffer_root(pdir, conf)
    keep = [os.path.realpath(p) for p in exclude]
    skip = {os.path.basename(p)[:-5] if p.endswith(".flac") else os.path.basename(p) for p in keep}
    keep_days = {os.path.dirname(p) for p in keep}
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    held, swept = open_paths(), set()
    moved, counts = 0, {"open": 0, "recent": 0, "undecoded": 0, "kept": 0, "decoding": 0}
    published = 0
    tables = {}
    if conf.get("recorded-decode-worker") == "yes" and services is not None:
        tables = services.load_all(conf.get("services-dir") or None, owner_uid=table_owner_uid(),
                                   caller="gale-rx", quiet=True)
    days = sorted(os.listdir(buf)) if os.path.isdir(buf) and not os.path.islink(buf) else []
    for day in days:
        d = os.path.join(buf, day)
        if not DAY_RE.match(day) or os.path.islink(d) or not os.path.isdir(d):
            continue
        sweep_tmps(d, held, log)
        names = [n for n in os.listdir(d) if STORE_NAME_RE.match(n) and not TMP_RE.match(n)
                 and not os.path.islink(os.path.join(d, n)) and os.path.isfile(os.path.join(d, n))]
        sets = {}
        for n in names:
            sets.setdefault(n.split(".", 1)[0], []).append(n)
        for stem in sorted(sets):
            if stem in skip:
                counts["kept"] += 1
                continue
            busy = decoding_now(pdir)
            if busy == "?" or (busy and os.path.dirname(busy) == os.path.realpath(d)
                               and os.path.basename(busy).split(".", 1)[0] == stem):
                counts["decoding"] += 1
                continue
            if not still():
                if log:
                    log("buffer-flush-stopped", why="the store is not the one found usable: nothing more moves")
                return moved
            dd_path = os.path.join(recordings_dir(conf, "rec"), day)
            finish = os.path.isdir(dd_path) and already_on_store(d, sets[stem], dd_path, dev)
            if not finish:
                base = os.path.join(d, stem)
                side = read_side(base)
                worker = (worker_eligible(conf, tables, side) and stem + ".flac" in sets[stem]
                          and stem + ".results.json" not in sets[stem])
                why = set_ready(d, stem, sets[stem], conf, time.time(), worker)
                if why:
                    counts[why] += 1
                    continue
                if worker != ("decode_pending" in side):
                    try:
                        if worker:
                            prepare_recorded_decode(base, side, events_fallback(pdir, conf))
                        else:
                            side.pop("decode_pending")
                            side.pop("fallback_live", None)
                            write_json(base + ".json", side)
                    except OSError:
                        if log:
                            log("buffer-flush-deferred", why="could not update recorded decode state")
                        continue
            try:
                dd = store_dir(conf, f"rec/{day}", dev)
            except OSError as e:
                if log:
                    log("buffer-flush-stopped", error=type(e).__name__, why="cannot use the store's rec folder")
                return moved
            if dd not in swept:
                swept.add(dd)
                sweep_tmps(dd, held, log)
            n = move_set(d, sets[stem], dd, log, dev, still)
            moved += n
            if n and os.path.exists(os.path.join(dd, stem + ".results.json")):
                published += try_publish(os.path.join(dd, stem), conf, dev, log)
        if day != today and d not in keep_days:
            try:
                os.rmdir(d)  # only when empty
            except OSError:
                pass
    # A listing not written before (the store went, a publish failed): retried from the store copy.
    if still():
        cap = recordings_dir(conf, "captures")
        recent = {(datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=k)).strftime("%Y-%m-%d")
                  for k in range(PUBLISH_RETRY_DAYS)}
        rec = recordings_dir(conf, "rec")
        for day in sorted(recent):
            dd = os.path.join(rec, day)
            if not os.path.isdir(dd) or os.stat(dd).st_dev != dev:
                continue
            for n in sorted(os.listdir(dd)):
                if n.endswith(".results.json") and not TMP_RE.match(n):
                    stem = n[:-len(".results.json")]
                    if not has_listing(cap, stem):
                        published += try_publish(os.path.join(dd, stem), conf, dev, log)
        if os.path.isdir(cap) and os.stat(cap).st_dev == dev:
            sweep_tmps(cap, held, log)
    if log:
        log("buffer-flush-done", count=moved, published=published, **{f"left_{k}": v for k, v in counts.items()})
    return moved


WORD_BACKLOG = 512 * 1024  # the core reads this much of a word log's tail (kWordsBacklog)
WORD_ENGINE = "gale-rx"


def word_folder(conf, service):
    """The folder of a service's day word logs, from its table's data.word_log by the core's rule
    (docs/station-controller.md, "The words the controller hears"): "<terminal>/x" is
    STORE/greybeard-ale/TERMINAL/x, an absolute path is itself. None for a relative one."""
    if services is None:
        return None
    tables = services.load_all(conf.get("services-dir") or None, owner_uid=table_owner_uid(),
                               caller="gale-rx", quiet=True)
    place = ((tables.get(service) or {}).get("data") or {}).get("word_log")
    if not isinstance(place, str) or not place:
        return None
    base = os.path.join(store_root(conf), "greybeard-ale", terminal_of(conf))
    if place == "<terminal>":
        return base
    if place.startswith("<terminal>/"):
        return os.path.join(base, place[len("<terminal>/"):])
    return place if os.path.isabs(place) else None


def channel_khz(conf, service, label):
    """The dial of a service's channel in kHz, from the channel table of record (channels-dir) or,
    with none, the core's plan; None when it is not there."""
    cdir = conf.get("channels-dir") or "/etc/greybeard-ale/channels"
    if channels is not None and os.path.isdir(cdir):
        row = channels.find(channels.load_all(cdir, owner_uid=table_owner_uid()), service, label=label)
        return row["dial_hz"] / 1000.0 if row else None
    plan = radio_mode.host_channel_plan(conf.get("host-conf") or radio_mode.HOST_CONF)
    rows = [r for r in (radio_mode.read_channel_table(plan) if plan else {}).get(label, [])
            if r.get("service") == service and r.get("dial_hz")]
    return rows[0]["dial_hz"] / 1000.0 if len(rows) == 1 else None


def word_rows(side, words):
    """The scanner's row for each of ale-rx's words of one recording (those not uncorrectable),
    each with its channel's label from the sidecar (the channel table's, never a dial: issue #29)."""
    start = datetime.datetime.strptime(side["start_utc"][:19], "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=datetime.timezone.utc).timestamp()
    out = []
    for w in words:
        if not isinstance(w, dict) or w.get("uncorrectable") or not isinstance(w.get("t"), (int, float)) \
                or not isinstance(w.get("chars"), str) or not w.get("word"):
            continue
        unix = round(start + w["t"], 3)
        score = w.get("signal_sinad_score")
        valid = w.get("signal_sinad_valid") is True and type(score) is int and 0 <= score <= 30
        utc = datetime.datetime.fromtimestamp(unix, datetime.timezone.utc)
        out.append({"utc": utc_text(utc), "unix": unix, "clock": "host", "khz": side["khz"], "window": 0,
                    "type": w.get("type", "?"), "chars": w["chars"], "word": str(w["word"]),
                    "offset_hz": w.get("offset_hz", 0), "fec": w.get("fec", 0), "votes": w.get("votes", 0),
                    "sinad": w.get("sinad", 0.0), "signal_sinad_score": score if valid else 31,
                    "signal_sinad_valid": valid, "engine": WORD_ENGINE, "service": side["service"],
                    "radio": side["radio"], "label": side["designator"]})
    return out


def publish_words(base, conf, dev, log=None):
    """Append the recording's words (BASE.ale-hard.jsonl, on the store with the set) to its service's
    day word log, on the store pinned to dev. Returns the number written. Nothing for a recording
    with no service or dial in its sidecar, or no words."""
    side = read_side(base)
    if not (side.get("service") and side.get("radio") and side.get("designator")
            and isinstance(side.get("start_utc"), str)):
        return 0
    try:
        with open(base + ".ale-hard.jsonl", encoding="utf-8") as f:
            words = []
            for ln in f:
                try:
                    words.append(json.loads(ln))
                except ValueError:
                    pass
    except FileNotFoundError:
        return 0
    if not any(isinstance(w, dict) and not w.get("uncorrectable") for w in words):
        return 0
    khz = channel_khz(conf, side["service"], side["designator"])
    if khz is None:
        if log:
            log("word-log-not-written", why="the recording's channel is not in the channel table")
        return 0
    rows = word_rows(dict(side, khz=khz), words)
    if not rows:
        return 0
    folder = word_folder(conf, side["service"])
    if folder is None:
        if log and not getattr(publish_words, "said", False):
            publish_words.said = True
            log("word-log-not-written", why="the service's word_log is not a <terminal> or absolute path")
        return 0
    term = os.path.join(store_root(conf), "greybeard-ale", terminal_of(conf))
    if _under(folder, term) and folder != term:  # the folders below TERMINAL, each on the store
        d = term
        for part in os.path.relpath(folder, term).split(os.sep):
            d = os.path.join(d, part)
            try:
                os.mkdir(d, 0o755)
            except FileExistsError:
                pass
            st = os.lstat(d)
            if not stat.S_ISDIR(st.st_mode) or st.st_dev != dev:
                raise StoreGone("a word log folder is not on the store")
    elif not os.path.isdir(folder):
        raise FileNotFoundError("the word log folder is not there")
    by_day = {}
    for r in rows:
        by_day.setdefault(r["utc"][:10].replace("-", ""), []).append(json.dumps(r))
    n = 0
    for day, lines in sorted(by_day.items()):
        fd = os.open(os.path.join(folder, f"words-{day}.jsonl"), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.fstat(fd).st_size
            tail = os.pread(fd, min(size, WORD_BACKLOG), max(0, size - WORD_BACKLOG)).decode("utf-8", "replace")
            have = set(tail.splitlines())
            new = [ln for ln in lines if ln not in have]
            if new:
                head = b"\n" if size and os.pread(fd, 1, size - 1) != b"\n" else b""
                os.write(fd, head + ("\n".join(new) + "\n").encode("utf-8"))
                os.fsync(fd)
            n += len(new)
        finally:
            os.close(fd)
    if log and n:
        log("word-log-appended", count=n, service=side["service"], radio=side["radio"])
    return n


def try_publish(base, conf, dev, log=None):
    try:
        publish_words(base, conf, dev, log)
    except (OSError, ValueError, Refused) as e:
        if log:
            log("word-log-failed", error=type(e).__name__)
    try:
        return 1 if publish_capture(base, conf, log, dev) is not None else 0
    except (OSError, ValueError, Refused) as e:
        if log:
            log("publish-failed", error=type(e).__name__)
        return 0


# ---- schedule ----------------------------------------------------------------------------------

class Slot:
    __slots__ = ("minute", "day", "hhmm", "plan", "mode_col", "nets", "line")

    def __init__(self, minute, day, hhmm, plan, mode_col, nets, line):
        self.minute, self.day, self.hhmm, self.plan = minute, day, hhmm, plan
        self.mode_col, self.nets, self.line = mode_col, nets, line

    @property
    def label(self):
        return f"{self.day}{self.hhmm}Z"


def parse_schedule(text):
    slots = []
    for n, raw in enumerate(text.splitlines(), 1):
        body, _, comment = raw.partition("#")
        f = body.split()
        if not f:
            continue
        if len(f) < 3:
            raise ValueError(f"schedule line {n}: want DAY HHMM PLAN [MODE]")
        day, hhmm, plan = f[0].upper(), f[1], f[2]
        if day not in DAYS or not re.fullmatch(r"[0-2][0-9][0-5][0-9]", hhmm) or int(hhmm[:2]) > 23:
            raise ValueError(f"schedule line {n}: bad DAY or HHMM")
        nets = []
        if "+" in comment:
            nets = [x for x in re.split(r"[/\s]+", comment.split("+", 1)[1].strip()) if x]
        minute = DAYS.index(day) * 1440 + int(hhmm[:2]) * 60 + int(hhmm[2:])
        slots.append(Slot(minute, day, hhmm, os.path.basename(plan), f[3] if len(f) > 3 else "", nets, n))
    slots.sort(key=lambda s: s.minute)
    for a, b in zip(slots, slots[1:]):
        if a.minute == b.minute:
            raise ValueError(f"schedule lines {a.line} and {b.line} start at the same time")
    return slots


def parse_plan(text):
    """The plan's held channels, [(hz, label)], in file order: the tokens of "record" and
    "voice" lines. A plan with none is a scanning plan: the radio parks."""
    chans = []
    for n, raw in enumerate(text.splitlines(), 1):
        f = raw.split("#", 1)[0].split()
        if f and f[0] in ("record", "voice"):
            for tok in f[1:]:
                hz, _, label = tok.partition(":")
                if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", hz):
                    raise ParseError(f"plan line {n}: a channel is not a number")
                chans.append((int(round(float(hz))), label))
    return chans


def week_minute(t):
    return t.weekday() * 1440 + t.hour * 60 + t.minute


def current_slot(slots, t):
    """(slot, start, end) for UTC time t; a slot runs until the next one, round the week."""
    if not slots:
        return None, None, None
    wm = week_minute(t)
    idx = max((i for i, s in enumerate(slots) if s.minute <= wm), default=len(slots) - 1)
    s, nxt = slots[idx], slots[(idx + 1) % len(slots)]
    base = t.replace(second=0, microsecond=0)
    back = (wm - s.minute) % WEEK_MIN
    fwd = (nxt.minute - wm) % WEEK_MIN or WEEK_MIN
    if len(slots) == 1:
        fwd = WEEK_MIN - back
    return s, base - datetime.timedelta(minutes=back), base + datetime.timedelta(minutes=fwd)


def read_overrides(pdir):
    """{(DAY, HHMM): ("park", None) | (INDEX, MODE)} from slot-channels.txt."""
    out = {}
    p = os.path.join(pdir, "slot-channels.txt")
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8", errors="replace") as f:
        for n, raw in enumerate(f, 1):
            x = raw.split("#", 1)[0].split()
            if not x:
                continue
            where = f"slot-channels.txt line {n}"
            if len(x) < 3 or len(x) > 4:
                raise ParseError(f"{where}: want DAY HHMM INDEX [MODE] or DAY HHMM park")
            if x[0].upper() not in DAYS:
                raise ParseError(f"{where}: field DAY is not MON..SUN")
            if not re.fullmatch(r"[0-2][0-9][0-5][0-9]", x[1]):
                raise ParseError(f"{where}: field HHMM is not a time")
            key = (x[0].upper(), x[1])
            if x[2].lower() == "park":
                if len(x) > 3:
                    raise ParseError(f"{where}: park takes no MODE")
                out[key] = ("park", None)
                continue
            if not re.fullmatch(r"[0-9]{1,3}", x[2]):
                raise ParseError(f"{where}: field INDEX is not a channel index")
            mode = x[3].upper() if len(x) > 3 else DEFAULT_MODE
            if mode not in MODES:
                raise ParseError(f"{where}: field MODE must be DIG (gale-rx sets DIG only), or left out; "
                                 "the sideband is the channel's, in the core's channel plan")
            out[key] = (int(x[2]), mode)
    return out


class Schedule:
    """The private copy: slots, plans, overrides. Loaded whole or not at all."""

    def __init__(self, sched_dir, pdir, overrides=True):
        self.dir = sched_dir
        with open(os.path.join(sched_dir, "net_schedule.txt"), encoding="utf-8") as f:
            text = f.read()
        self.slots = parse_schedule(text)
        self.plans = {}
        for s in self.slots:
            if s.plan not in self.plans:
                with open(os.path.join(sched_dir, "net_plans", s.plan), encoding="utf-8") as f:
                    self.plans[s.plan] = parse_plan(f.read())
        self.overrides = read_overrides(pdir) if overrides else {}
        h = hashlib.sha256(text.encode())
        for name in sorted(self.plans):
            with open(os.path.join(sched_dir, "net_plans", name), "rb") as f:
                h.update(f.read())
        self.sha = h.hexdigest()[:12]

    def target(self, t, park):
        """What the radio should do at UTC time t: a dict with kind ("net" or "park"), the
        segment key, label and, privately, hz and mode. park: (hz, mode, source) or None."""
        s, start, end = current_slot(self.slots, t)
        if s is None:
            return park_target(park, None, None, "no schedule")
        chans = self.plans.get(s.plan, [])
        ov = self.overrides.get((s.day, s.hhmm))
        if ov and ov[0] == "park":
            return park_target(park, start, end, "override park", s)
        idx, mode, rule = None, DEFAULT_MODE, None
        if ov:
            idx, mode, rule = ov[0], ov[1], "override"
            if not 0 <= idx < len(chans):
                return park_target(park, start, end, "override index outside the plan", s)
        elif chans:
            labels = [c[1] for c in chans]
            for net in s.nets:
                if net in labels:
                    idx, rule = labels.index(net), "first net named in the slot"
                    break
            if idx is None:
                idx, rule = 0, "plan's first channel"
        if idx is None:
            return park_target(park, start, end, "scanning slot", s)
        if park is not None and settable(park[0], DEFAULT_MODE):
            return park_target(park, start, end, "park cannot be set (08 byte): nothing is ever tuned", s)
        if settable(chans[idx][0], mode):
            return park_target(park, start, end, "channel cannot be set (08 byte)", s)
        return {"kind": "net", "key": ("net", start), "slot": s.label, "plan": os.path.splitext(s.plan)[0],
                "index": idx, "rule": rule, "mode": mode, "hz": chans[idx][0], "start": start, "end": end,
                "designator": chans[idx][1] or None}


def park_target(park, start, end, why, s=None):
    """Park. When park itself cannot be set, the target carries no frequency, so nothing is
    sent and the radio stays where it was read at first start."""
    if park is not None and settable(park[0], DEFAULT_MODE):
        park = None
        why = "park cannot be set (08 byte): nothing is ever tuned"
    d = {"kind": "park", "key": ("park", start), "slot": s.label if s else None, "why": why,
         "start": start, "end": end}
    if park:
        # The park frequency is the one read or overridden; its mode is DIG, as every tune's.
        d.update(hz=park[0], mode=DEFAULT_MODE, source=park[2])
    else:
        d.update(hz=None, mode=None, source=None)
    return d


def park_designator(target, chans, tables):
    """The park target's channel: the one row of the channel table, in any service with a table,
    whose dial is the park dial; None when there is no park frequency, no such row, or more than
    one. A park is named in its own service (docs/station-controller.md, "No back door")."""
    hz = target.get("hz")
    if not hz:
        return None
    rows = [r for rs in chans.values() for r in rs if r.get("dial_hz") == hz and r.get("service") in tables]
    return rows[0] if len(rows) == 1 else None


def channel_refusal(target, chans, tables):
    """(row, None) when the net target's channel may be tuned, else (None, (why_code, why)). chans:
    the channel table (radio_mode.read_channel_table); tables: the loaded service tables. The why
    names neither the channel nor its frequency."""
    name = target.get("designator")
    rows = chans.get(name, []) if name else []
    if not rows:
        return None, ("no-channel", "the channel is not in the channel table (the core's channel plan): not tuned")
    rows = [r for r in rows if r.get("dial_hz") == target.get("hz")]
    if not rows:
        return None, ("plan-mismatch", "the net plan and the channel table name this channel with different "
                                       "frequencies: not tuned")
    rows = [r for r in rows if r.get("service") in tables]
    if len(rows) != 1:
        return None, ("no-table", "the channel's service has no service table: not tuned" if not rows else
                      "the channel table holds this channel in more than one service: not tuned")
    if rows[0].get("mode") != DEFAULT_MODE:
        return None, ("not-usb", "the channel is not a USB channel in the channel table (all digital traffic "
                                 "is USB, worked in DIG): not tuned")
    return rows[0], None


GUARD_TIMEOUT_S = 1.0  # gale-key answers status within 200 ms, even during a key
GUARD_SILENT = "gale-key not answering"
# A tune deferred because gale-key did not answer (it is restarting, or not yet up) is asked again this often, each time
# by the same one question; a tune deferred because gale-key said "keyed" still waits for the next scheduled tune point.
# Choice 6, 2026-12-10: gale-rx and then gale-key were restarted, the park tune met the stopping gale-key, and the
# radio stayed untuned (status radioChannel null) for 30 minutes, until T3's setup check failed on it.
GUARD_RETRY_S = 2.0


def keyer_guard(path):
    """None when gale-key says it is not keyed; else why the tune is deferred: "tune deferred:
    keyed", or "gale-key not answering" for no socket, no answer within GUARD_TIMEOUT_S, or any
    error. One question, no retry (/run/gale-key/key.sock: {"cmd":"status"} ->
    {"ok":true,"service":"gale-key","keyed":true|false})."""
    buf = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(GUARD_TIMEOUT_S)
            t0 = time.monotonic()
            c.connect(path)
            c.sendall(b'{"cmd":"status"}\n')
            while b"\n" not in buf and len(buf) < 65536:
                c.settimeout(max(0.01, GUARD_TIMEOUT_S - (time.monotonic() - t0)))
                chunk = c.recv(4096)
                if not chunk:
                    break
                buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
    except (OSError, ValueError):
        return GUARD_SILENT
    if not isinstance(r, dict) or r.get("ok") is not True or not isinstance(r.get("keyed"), bool):
        return GUARD_SILENT
    return "tune deferred: keyed" if r["keyed"] else None


# ---- the station controller (docs/station-controller.md) ---------------------------------------
# The link controller for the station's radios: the radio table, the claim on a radio and its
# priority (Data link), and the order to gale-key (Physical). Only gale-rx writes CAT; only
# gale-key asserts PTT, on gale-rx's order.

# An ALE link claim lasts for the link's lifetime (tools/ale_ctl.py LINK_STATES: Twa, the end key, the peer's TWAS, or ale-link's liveness).
CLAIM_MAX_CAP_S = 120
SEND_WAIT_CAP_S = 600
ORDER_TIMEOUT_S = 150  # transport recovery and stale spool cleanup only
# The tuner around a key (TunerKey; docs/ldg-tuner.md 5.7).
TUNER_PRE_TIMEOUT_S = 30.0  # docs/ldg-tuner.md 5.6: a client reads for at least 30 s
TUNER_LOCK_S = 60.0  # how long a key waits for the one before it to give the tuner back
TUNER_POST_TRIES, TUNER_POST_FIRST_S, TUNER_POST_MAX_S = 8, 0.25, 4.0  # as the core's TunerKeying
TUNER_POST_RETRY = ("refused-keyed", "busy")
TUNER_POST_AGAIN_S = 10.0  # an owed tuner_post_tx is asked again this often
TUNER_STOP_WAIT_S = 10.0  # at a stop: how long a key under way is waited for
TUNER_RX_ON_TX = "the receiver may still be on the transmit antenna"
TUNER_STOPPED = "the station controller stopped before the key: not keyed"
TUNER_CLAIM_GONE = "the claim was released before the key: not keyed"
TUNER_NO_PORT = ("the station's channel table does not give this channel's antenna port, and the old entry names "
                 "another one: give the station its channel table of record with this channel's ports: not keyed")
# A claim is never released while a key under it is under way: the release waits for the key to end, so the radio is
# never retuned to the schedule under a burst (choice 6, 2026-12-01: Har's courtesy TWAS after Twa was keying through
# draws-send when the claim was released at UNLINKED, the 857Draws unit was tuned to its park under it, draws-send
# exited 1, and every send to the unit stopped until a restart).
KEY_STARTUP_KEEP = 5  # the start-ups (order to audio) a radio's own-transmission window is taken from: the least
CLAIM_KINDS = ("operator", "automatic")  # the service table's priority columns for a send
# A receive claim (a station tool's, or the controller's own) competes at the table's receive
# column, priority.radio, and takes a radio that receives, a receive-only one first.
RECEIVE_KIND = "receive"
# The steps on the screen (docs/station-controller.md, "Local requests: the steps"): taken from the
# core's unit only. The two that key nothing go to gale-key as they are; bench and first on-air run
# under a claim of the controller's own, with the fixed tone of install step 6.
STEP_ORDERS = ("step_prepare", "step", "step_cancel")
STEP_NAMES = ("dummy_load", "bench", "ptt_line", "first_on_air")
# The clear step: not a row of steps, a step of its own that keys nothing (gale-key's CLEAR_STEP;
# docs/gale-tx.md, "The dummy-load interlock").
CLEAR_STEP = "dummy_load_clear"
PTT_CLEAR_STEP = "ptt_line_clear"  # gale-key's PTT_CLEAR_STEP: keys nothing
# ALE ANSWER (docs/station-controller.md, "Local requests: the steps"): grants ale, as DUMMY LOAD confirms
# the dummy load. Its prepare is gale-key's standing prepare of ale for the service; its act, the grant.
ALE_STEP = "ale_answer"
GRANTS_POLL_S = 2.0  # how often gale-rx reads gale-key's grants (poll_grants)
# A radio head keys an ALE answer in time only over the held-open ssh connection (Alex, 2026-12-01; docs/
# station-controller.md, "ALE on a radio head: the timing").
UNIT_ALE_UNHELD = ("draws-ssh-hold is not yes in gale-rx.conf: without the held-open connection the 857Draws "
                   "unit cannot start an answer inside Twr")
UNIT_ALE_WHY = "not applicable: " + UNIT_ALE_UNHELD
UNIT_TRAFFIC_MODES = ("machine", "auto_qsl")
# What gates a radio head's answers in place of gale-key's markers (Alex, 2026-12-01): the operator's word,
# never a sensor, read back from the marker the DUMMY LOAD step wrote on the Pi.
UNIT_ATTESTATION = "the operator's DUMMY LOAD attestation, read back from the Pi"
CUE_TS_DEFAULT_S = 5.0  # the scan cycle Ts taken for Twce while the scanner has not reported its own
CUE_LAST_MAX = 10
UNIT_EMCON_EVERY_S = 5.0  # a radio head's ale grant: EMCON asked this often while one is held
ALE_STEP_PHRASE = "ALE ANSWER"
ALE_STEP_QUESTION = ("Answer ALE calls to this station's own address, under automatic control, until the run ends "
                     "or it is turned off.")
STEP_ACTS = STEP_NAMES + (CLEAR_STEP, PTT_CLEAR_STEP, ALE_STEP)
STEP_ACTS_TEXT = ("step is dummy_load, dummy_load_clear, bench, ptt_line, ptt_line_clear, first_on_air or "
                  "ale_answer")
STEP_KEYS = {"bench": "bench", "first_on_air": "first"}  # the step -> gale-key's key kind
STEP_TONE_HZ, STEP_TONE_S = 1000, 5
STEP_ASK_S = 30.0  # a step's prepare or act that keys nothing: gale-key answers at once
# A radio head keys itself, and the station has no gale-key. The controller makes the dummy-load
# step in gale-key's place, and its interlock is the unit's transmit gate, the Pi's tx-enabled file
# (docs/station-controller.md, "Local requests: the steps" and "The dummy-load interlock"). The
# other steps do not apply there, each with its why.
UNIT_STEP_WHY = {
    "bench": "not on the 857Draws unit: every key on it needs the dummy-load interlock, and a send from COMPOSE "
             "is its bench key",
    "ptt_line": "not on the 857Draws unit: its PTT is the Pi's DRAWS hardware line, keyed by draws-send, and no "
                "gale-key keys it",
    "first_on_air": "not on the 857Draws unit: it is tested on the dummy load only, so every "
                    "key on it needs the dummy-load interlock",
}
UNIT_STEP_WHY[PTT_CLEAR_STEP] = UNIT_STEP_WHY["ptt_line"]
UNIT_INTERLOCK = "DUMMY_LOAD_CONFIRMED"  # gale-key's marker name, kept on the Pi as its tx-enabled file
# No age limit and no day limit: the interlock holds until it is cleared or the antenna setup
# changes (Alex, 2026-11-30). The date and written lines are still written, well formed, for the Pi.
UNIT_ANTENNA_CACHE_S = 1.0  # the antenna setup is read again at most this often (the loop asks each pass)
UNIT_GATE_FRESH_S = 30  # read the Pi's file again this often while one is there
UNIT_GATE_IDLE_S = 300  # and this often while none is
UNIT_STEP_TTL_S = 120.0  # gale-key's CONFIRM_TTL_S: a step's question holds this long
UNIT_STEP_MIN_S = 0.5  # gale-key's CONFIRM_MIN_S: sooner than this, no person answered it
UNIT_DUMMY_QUESTION = "The radio's antenna output goes to a dummy load, now."  # gale-key's, word for word
UNIT_DUMMY_PHRASE = "DUMMY LOAD"
# gale-key's clear step, word for word (CLEAR_QUESTION, PHRASES["clear"], NOTHING_TO_CLEAR).
UNIT_CLEAR_QUESTION = "Clear the dummy-load confirmation: nothing keys into the dummy load until it is confirmed again."
UNIT_CLEAR_PHRASE = "CLEAR"
UNIT_NOTHING_TO_CLEAR = "the dummy load is not confirmed: there is nothing to clear"
UNIT_ATTESTED = (("attested", "agent"), ("by", "kiosk step"))  # gale-key's ATTESTED (Alex, 2026-11-29)
UNIT_DRY_NOTE = "draws-dry-run = yes in gale-rx.conf: the unit keys nothing, whatever the interlock"
PRIORITY_COLUMN = {"operator": "operator", "automatic": "automatic", RECEIVE_KIND: "radio"}
LAST_SENDS = 20  # status.last


def line_order(e):
    """A radio's line: the table's priority, then a message's SIS priority (0 to 15, A.2.1.6),
    then arrival."""
    return -e["priority"], -e.get("sub", 0), e["seq"]
RADIO_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
RADIO_DRIVER = "gale-rx"  # the radio table's driver for a radio this program drives by CAT
# The radio table's driver for a radio head this program orders through the unit's helpers
# (draws-setfreq, draws-send): the 857Draws unit. Its ptt is draws-send: the Pi keys it.
UNIT_DRIVER = "draws-unit"
UNIT_PTT = "draws-send"
# A radio head's prepared RLSU reply (ale_rlsu.py --prepare-reply): draws-send is ordered as soon as the frame is built,
# so its copy, draws-txwav's checks, conversion and the held player's hand-over (231 ms on Har, 2026-12-04) run during the
# traffic listen, and draws-txwav waits at its go? before PTT on. The controller answers go through the go file
# (DRAWS_SEND_GO_WAIT=1) when ale_ctl's rlsu_ready says ready, at the reply's target less the go's lead to the audio:
# the PTT lead the Pi last reported (PTT_LEAD_MS, 100 ms by Alex's ruling of 2026-12-01, until a tx line says) and
# UNIT_GO_PTT_S, the go's ssh crossing (half the held connection's 19-20 ms round trip), draws-txwav's read of it,
# draws-ptt on (15 ms) and draws-send's 2 ms read of the file, measured on Har 2026-12-04.
UNIT_GO_PTT_S = 0.030
UNIT_GO_LEAD_SET_MS = 100
UNIT_GO_POLL_S = 0.005
DEFAULT_CORE_API = "127.0.0.1:4100"  # the core's local API, for EMCON, as gale-key's core-api
ARQ_EMCON_EVERY_S = 1.0  # EMCON asked this often while EMCON has a link or a 5066 request to end (arq_emcon_watch)
UNIT_CUT_EVERY_S = 1.0  # a radio head's frame is out: EMCON asked this often, as gale-key's RECHECK_S while keyed
UNIT_GO_QUICK_S = 0.05  # at an answer's or an acknowledgment's go?, the core has this long to say "EMCON off"
UNIT_GO_ASK_S = 0.5  # at each other go?; both are a limit on the whole question, not on each step of the socket
# The longest frame the Pi plays: its TX_MAX_SECONDS (120) less PTT lead (0.15) and tail (0.1), as delivered.
UNIT_TX_MAX_S = 119.75
# The 5066 node's longest transmission on a radio head. Its max_tx_ms counts the D_PDU bytes at the data rate
# alone; the 110A waveform adds, at 75 bps long, about 4.8 s of preamble, 4.8 s to fill the last interleaver block
# and 2.4 s of EOM and flush: 12 s, by the standard's figures and not measured. 100 s leaves more than that.
UNIT_NODE_MAX_TX_MS = 100000
ANSWER_ASKS_GO = True  # whether an ALE answer, an acknowledgment and a channel reply ask go? (mARScom-station#25)
UNIT_CUT_ON = "EMCON is on"  # the words a cut's Outcome begins with
UNIT_CUT_UNKNOWN = "EMCON could not be checked (the core does not answer)"
EMCON_ON_WHY = "EMCON is on: nothing is sent"
EMCON_LINK_WHY = "EMCON is on: the link is ended"
EMCON_CALL_WHY = "EMCON is on: the call is not sent"  # a call that ale-link does not have yet
# What the operator reads for a message the node held when EMCON ended its link.
EMCON_MESSAGE_WHY = ("EMCON is on, and this station ended the link. It has no confirmation that the far station "
                     "got the message")
CORE_STATUS_TIMEOUT_S = 0.5  # gale-key's CORE_TIMEOUT_S
DRIVEN = (RADIO_DRIVER, UNIT_DRIVER)  # the rows this program drives
RADIO_FILES = "radios"  # the radios' data files: this directory, beside the radio table


def _text(v):
    return isinstance(v, str) and v != ""


def _whole(v):
    return isinstance(v, int) and not isinstance(v, bool)


RADIO_ROW = {
    "radio": lambda v: isinstance(v, str) and bool(RADIO_NAME_RE.match(v)),
    "hfPortDescr": _text,
    "hfChannelType": lambda v: v in ("simplex", "duplex", "listen"),
    "transmit": lambda v: isinstance(v, bool), "receive": lambda v: isinstance(v, bool),
    "freq_range_hz": lambda v: isinstance(v, list) and len(v) == 2 and all(_whole(x) for x in v) and 0 < v[0] <= v[1],
    "modes": lambda v: isinstance(v, list) and bool(v) and all(_text(x) for x in v),
    "driver": _text, "ptt": lambda v: v is None or _text(v),
    "driver_file": lambda v: v is None or (isinstance(v, str) and bool(radio_drivers.FILE_NAME_RE.match(v))),
    "radioActiveAntenna": _whole, "radioScanSet": lambda v: v is None or _text(v),
    "recordings_dir": lambda v: isinstance(v, str) and bool(RECORDINGS_DIR_RE.match(v)),
    # The SDR's input (tools/sdr_input.py): RSP2 H, A or B; RSPdx A, B or C. Absent: the model's default.
    "sdrInput": lambda v: v in ("H", "A", "B", "C"),
    # The CAT and PTT ports of a radio without the SCU-17: /dev/serial/by-id/ links (check_row_cat_port; the keying
    # service's check_by_id_ptt_port). Absent: the SCU-17's, as before.
    "cat_port": lambda v: _by_id(v), "ptt_port": lambda v: _by_id(v),
}
RADIO_ROW_OPTIONAL = ("recordings_dir", "sdrInput", "cat_port", "ptt_port")


def _by_id(v):
    return isinstance(v, str) and v.startswith(BY_ID) and bool(re.fullmatch(r"[A-Za-z0-9_.:+-]{1,200}", v[len(BY_ID):]))
ANTENNA_ROW = {"antennaIndex": _whole, "antennaModel": _text,
               "antennaMode": lambda v: v in ("RxOnly", "TxOnly", "RxTx")}
PATCH_ROW = {"patchPortA": _text, "patchPortB": _text, "patchConnectionStatus": lambda v: v == "seized"}


def table_owner_uid():
    """Who must own the radio and service tables (Station.owner_uid)."""
    if FAKES:
        return os.getuid()
    return services.trusted_uid(0) if services is not None else 0


def owned_bytes(path, owner_uid):
    """The bytes of a regular file owned by owner_uid (root on a station) that no one else can
    write. Raises Refused with the reason, never with what the file holds."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise Refused(f"cannot be opened: {e.strerror}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("not a regular file")
        if st.st_uid != owner_uid:
            raise Refused("not owned by root" if owner_uid == 0 else f"not owned by uid {owner_uid}")
        if st.st_mode & 0o022:
            raise Refused("writable by group or others")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(1 << 16)
    finally:
        os.close(fd)


def _rows(obj, key, schema, optional=()):
    rows = obj[key]
    if not isinstance(rows, list):
        raise Refused(f"{key} is not a list")
    for i, r in enumerate(rows):
        need = set(schema) - set(optional)
        if not isinstance(r, dict) or not need <= set(r) <= set(schema):
            raise Refused(f"{key}[{i}] must have exactly the columns {', '.join(sorted(need))}"
                          + (f", and may have {', '.join(sorted(optional))}" if optional else ""))
        for col, ok in schema.items():
            if col in r and not ok(r[col]):
                raise Refused(f"{key}[{i}].{col} is not valid")
    return rows


def load_radio_table(path, owner_uid=0):
    """{radio name: row} from the radio table (docs/station-controller.md, "The radio table"): one
    JSON object, root-owned like the service tables, refused whole on any error. Each row with
    driver gale-rx names its data file (driver_file), read from radios/ beside the table, root-owned
    too, and parsed by radio_drivers.parse_radio_file; the row carries it as "spec". At most one
    of those rows transmits: gale-key keys one radio."""
    try:
        obj = json.loads(owned_bytes(path, owner_uid).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("not JSON")
    if not isinstance(obj, dict) or set(obj) != {"version", "radios", "antennaTable", "patchConnectionsTable"} \
            or obj["version"] != 1:
        raise Refused("must be version 1 with exactly radios, antennaTable and patchConnectionsTable")
    antennas = {a["antennaIndex"] for a in _rows(obj, "antennaTable", ANTENNA_ROW)}
    _rows(obj, "patchConnectionsTable", PATCH_ROW)
    radios, folders = {}, {}
    for r in _rows(obj, "radios", RADIO_ROW, RADIO_ROW_OPTIONAL):
        if r["radio"] in radios:
            raise Refused(f"radio {r['radio']} is listed twice")
        if "recordings_dir" in r:
            if r["recordings_dir"] in folders:
                raise Refused(f"radios {folders[r['recordings_dir']]} and {r['radio']} name the same recordings_dir")
            folders[r["recordings_dir"]] = r["radio"]
        if r["radioActiveAntenna"] not in antennas:
            raise Refused(f"radio {r['radio']}: radioActiveAntenna is not in antennaTable")
        if r["transmit"] and (r["hfChannelType"] == "listen" or not r["ptt"]):
            raise Refused(f"radio {r['radio']}: a radio that transmits is simplex or duplex and names its ptt")
        if (r["driver"] == RADIO_DRIVER) != (r["driver_file"] is not None):
            raise Refused(f"radio {r['radio']}: driver_file names the data file of a radio with driver "
                          f"{RADIO_DRIVER}, and only of one")
        if "cat_port" in r and r["driver"] != RADIO_DRIVER:
            raise Refused(f"radio {r['radio']}: cat_port is for a radio with driver {RADIO_DRIVER}")
        if "ptt_port" in r and (r["ptt"] != "gale-key" or r.get("cat_port") == r["ptt_port"]):
            raise Refused(f"radio {r['radio']}: ptt_port is for a radio keyed by gale-key, and is not its cat_port")
        if "sdrInput" in r and (r["driver"] != "ale-scan" or r["transmit"] or not r["receive"]):
            raise Refused(f"radio {r['radio']}: sdrInput is for the receive-only ale-scan row only")
        if r["driver"] == UNIT_DRIVER:
            if radio_head is None:
                raise Refused(f"radio {r['radio']}: driver {UNIT_DRIVER} needs tools/radio_head.py, which is not installed")
            if r["ptt"] != UNIT_PTT or r["hfChannelType"] != "simplex" or not r["transmit"] or not r["receive"]:
                raise Refused(f"radio {r['radio']}: a radio with driver {UNIT_DRIVER} is simplex, transmits and "
                              f"receives, and names ptt {UNIT_PTT}: the unit keys itself")
            if not set(r["modes"]) <= set(radio_drivers.STATION_MODES):
                raise Refused(f"radio {r['radio']}: a radio with driver {UNIT_DRIVER} works in DIG only")
        if r["driver_file"] is not None:
            fpath = os.path.join(os.path.dirname(path), RADIO_FILES, r["driver_file"])
            try:
                data = owned_bytes(fpath, owner_uid)
            except Refused as e:
                raise Refused(f"radio {r['radio']}: data file {r['driver_file']}: {e}")
            try:
                spec = radio_drivers.parse_radio_file(data, r["driver_file"], transmit=r["transmit"])  # #172: set-only, receive-only rows
            except Refused as e:
                raise Refused(f"radio {r['radio']}: {e}")
            if not set(r["modes"]) <= set(spec["modes"]):
                raise Refused(f"radio {r['radio']}: its modes are not all in its data file")
            r = dict(r, spec=spec)
        radios[r["radio"]] = r
    if not radios:
        raise Refused("names no radio")
    if sum(1 for r in radios.values() if r["driver"] in DRIVEN and r["transmit"]) > 1:
        raise Refused(f"more than one radio with driver {RADIO_DRIVER} transmits (a {UNIT_DRIVER} row counts too): "
                      "the controller keys one radio")
    return radios


def cat_radio_of(radios):
    """The radio the receive schedule drives: the one with driver gale-rx or draws-unit that
    transmits, else the first with driver gale-rx; None with none. Every other gale-rx row is a
    receiver driven by claims (docs/station-controller.md, "Radio drivers")."""
    mine = sorted(n for n, r in radios.items() if r["driver"] in DRIVEN)
    return next((n for n in mine if radios[n]["transmit"]), mine[0] if mine else None)


def gate_host():
    """The attesting terminal's short name, as gale-key's host_name gives it: socket.gethostname()
    up to the first dot, lower case. The interlock names it, and is believed only on this host."""
    return socket.gethostname().split(".", 1)[0].strip().lower()


def rtp_env_source(path):
    """rtp:GROUP:PORT[:IFACE] from a draws-rtp settings file (KEY=VALUE lines), or "": RTP_DEST must be an
    IPv4 multicast group (224 to 239), RTP_PORT a port, RTP_IFACE an interface name or empty."""
    kv = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f.read(65536).splitlines():
                s = ln.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    kv[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return ""
    dest, port, iface = kv.get("RTP_DEST", ""), kv.get("RTP_PORT", ""), kv.get("RTP_IFACE", "")
    parts = dest.split(".")
    if len(parts) != 4 or not all(p.isdigit() and int(p) <= 255 for p in parts) or not 224 <= int(parts[0]) <= 239:
        return ""
    if not port.isdigit() or not 0 < int(port) < 65536 or (iface and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", iface)):
        return ""
    return f"rtp:{dest}:{port}" + (f":{iface}" if iface else "")


def check_ssh_hold(conf):
    """draws-ssh-hold is yes or no; draws-ssh-persist a whole number of seconds, 60 to 86400."""
    if conf.get("draws-ssh-hold", "no") not in ("yes", "no"):
        raise Refused("draws-ssh-hold must be yes or no")
    p = str(conf.get("draws-ssh-persist", "900"))
    if not p.isdigit() or not 60 <= int(p) <= 86400:
        raise Refused("draws-ssh-persist must be a whole number of seconds, 60 to 86400")


def played_start(rep):
    """When gale-key's player started a key's audio (Unix seconds): its played_end less what it played; None when its
    reply gives neither."""
    if not isinstance(rep, dict):
        return None
    end, secs = rep.get("played_end"), rep.get("seconds")
    if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (end, secs)):
        return end - secs
    return None


def unit_why_code(out):
    """One send's why_code on a radio head: keyed, not-keyed or unknown; after EMCON's cut order,
    not-keyed, cut, run-to-end or not-known."""
    if getattr(out, "emcon", None):
        return {"run to its end": "run-to-end"}.get(out.emcon, out.emcon.replace(" ", "-"))
    return "keyed" if out.keyed else "unknown" if out.keyed is None else "not-keyed"


def unit_times(order, gate_end, out):
    """One send's phase times on a radio head, for status.last (docs/station-controller.md, "What the
    controller does in gale-key's place"): this host's order (unit_order begins), gate_end (the DUMMY
    LOAD attestation read back; None for a dry run), send_start and send_end (draws-send), each from
    time.time(); then the Pi's ptt_order (before PTT is asked on), ptt_on (once it is on), play_start and
    ptt_off, the audio's length, the PTT lead set (lead_set_ms, draws-txwav's lead_ms) and the player
    ("held" or "aplay"), from draws-txwav's tx line (radio_head.parse_tx). Each a UTC time to the
    millisecond, or None where it was not read."""
    def at(x):
        return utc_text(datetime.datetime.fromtimestamp(x, datetime.timezone.utc)) if isinstance(x, (int, float)) else None
    tx = out.tx or {}
    return {"order": at(order), "gate_end": at(gate_end), "send_start": at(out.started), "send_end": at(out.ended),
            **({"copy_end": at(out.copy_end)} if getattr(out, "copy_end", None) is not None else {}),
            "ptt_order": tx.get("ptt_order"), "ptt_on": tx.get("ptt_on"), "play_start": tx.get("play_start"),
            "ptt_off": tx.get("ptt_off"), "audio_s": tx.get("audio_s"), "lead_set_ms": tx.get("lead_ms"),
            "player": tx.get("player"), "ssh": "held" if out.held else "plain",
            **({"go_at": tx["go_at"]} if tx.get("go_at") else {})}  # a 5066 frame's go, read before PTT on (#95)


def unit_interlock_text(radio, host, now, antenna):
    """The lines of the unit's interlock, gale-key's interlock_text with its ATTESTED fields and the
    antenna setup's hash, in order (tests/fixtures/draws-tx-enabled.txt). No call, no frequency."""
    lines = [("marker", UNIT_INTERLOCK), ("radio", radio), ("host", host), ("date", now.date().isoformat()),
             ("written", now.strftime("%Y-%m-%dT%H:%M:%SZ")), *UNIT_ATTESTED, ("antenna", antenna)]
    return "".join(f"{k} = {v}\n" for k, v in lines)


def interlock_kv(text):
    """KEY = VALUE lines as a dict (gale-key's read_kv); other lines are skipped."""
    kv = {}
    for line in (text or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and k.strip():
            kv[k.strip()] = v.strip()
    return kv


def interlock_written(kv):
    try:
        return datetime.datetime.strptime(kv.get("written", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def unit_interlock_why(g, radio, host, antenna):
    """None when the unit's interlock, as read back from the Pi (a radio_head.Gate), holds; else why
    not. gale-key's marker_trust and check_interlock, word for word where they apply. antenna is
    (hash, None) for the antenna setup the station's tables give now, or (None, why): the file must
    name that hash. No age limit and no day limit."""
    if g is None:
        return "the 857Draws unit's tx-enabled file has not been read yet"
    if g.kind == "absent":
        return "no tx-enabled file on the 857Draws unit: the dummy load has not been confirmed"
    if g.kind == "link":
        return "the unit's tx-enabled file is a link: not believed"
    if g.kind == "notfile":
        return "the unit's tx-enabled file is not a plain file: not believed"
    if g.uid != 0:
        return "the unit's tx-enabled file is not root's: not believed (only the dummy-load step writes it)"
    if g.mode & 0o022:
        return "the unit's tx-enabled file is writable by others: not believed"
    kv = interlock_kv(g.text)
    if kv.get("marker") != UNIT_INTERLOCK:
        return (f"the unit's tx-enabled file names no {UNIT_INTERLOCK} marker: not believed (it was not written by "
                "the dummy-load step)")
    if kv.get("radio") != radio:
        return f"the unit's tx-enabled file names another radio, not {radio}"
    if kv.get("host") != host:
        return "the unit's tx-enabled file names another host, not this one: confirm the dummy load again here"
    if interlock_written(kv) is None:
        return "the unit's tx-enabled file has no 'written = YYYY-MM-DDTHH:MM:SSZ' line: not believed"
    try:
        datetime.date.fromisoformat(kv.get("date", ""))
    except ValueError:
        return "the unit's tx-enabled file has no 'date = YYYY-MM-DD' line: not believed"
    if not radio_mode.HASH_RE.fullmatch(kv.get("antenna", "")):
        return radio_mode.ANTENNA_NONE
    current, why = antenna
    if why:
        return why
    if current != kv["antenna"]:
        return radio_mode.ANTENNA_CHANGED
    return None


def unit_test_env():
    """A radio head's helpers' extra environment: under --test-fakes only, GALE_RX_DRAWS_SSH stands
    in for ssh (draws-send's own DRAWS_SSH). None otherwise: the helpers reach the real Pi."""
    if FAKES and os.environ.get("GALE_RX_DRAWS_SSH"):
        return {"DRAWS_SSH": os.environ["GALE_RX_DRAWS_SSH"]}
    return None


def ask_socket(path, req, timeout):
    """One JSON line to a Unix socket and one line back: (sent, reply, why). sent is False when the
    request never reached the socket; reply is None when no answer came within timeout."""
    sent, buf = False, b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(5.0 if timeout is None else min(timeout, 5.0))
            c.connect(path)
            c.sendall(json.dumps(req).encode() + b"\n")
            sent = True
            end = None if timeout is None else time.monotonic() + timeout
            while b"\n" not in buf and len(buf) < 65536:
                c.settimeout(None if end is None else max(0.01, end - time.monotonic()))
                chunk = c.recv(4096)
                if not chunk:
                    break
                buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
    except OSError as e:
        return sent, None, f"{type(e).__name__}"
    except ValueError:
        return sent, None, "the answer is not JSON"
    if not isinstance(r, dict):
        return sent, None, "the answer is not an object"
    return sent, r, None


def result_path(wav):
    """gale-key's result file for an outbox burst: BURST.key.json beside it (docs/gale-tx.md)."""
    return wav[:-4] + ".key.json"


def read_result(wav):
    """gale-key's result for the burst ("keyed", "refused"), or None while there is none."""
    try:
        with open(result_path(wav), encoding="utf-8") as f:
            r = json.loads(f.read(65536))
    except (OSError, ValueError):
        return None
    return r if isinstance(r, dict) and r.get("result") in ("keyed", "refused") else None


# ---- the burst (Physical) ------------------------------------------------------------------------
# One replaceable step: the controller hands the U_PDU, unopened, to BURST_BUILDER and keys the WAV
# it writes. Stage 4 puts the 5066 node here (docs/station-controller.md, "The burst").

BURST_TIMEOUT_S = 120
# A send's burst files, and ale-link's frames (ale-<pid>-<n>.wav, tools/ale_ctl.py), with their results.
# The 5066 node's transmissions (arq-<pid>-<n>.wav, tools/arq_ctl.py RadioAir) too.
SPOOL_RE = re.compile(r"^\.?(sis-[0-9a-f]{16}-K-[0-9a-f]{4}|ale-[0-9]+-[0-9]+|arq-[0-9]+-[0-9]+|tx-[0-9a-f]{32})"
                      r"(\.wav|\.wav\.go|\.key\.json|\.bin|\.wav\.part)$")


class BurstError(Exception):
    """The burst could not be built; str() is the reason sentence."""


# FT-897D/857D BD ALC is the low nibble (0..15), not dB. Allow one
# division, back off one drive-level stair, recover slowly after quiet sends.
ALC_FAMILIES = ("110a", "110d", "110b-appc")
ALC_NEAR_ZERO = 1
ALC_DOWN_DB, ALC_UP_DB, ALC_FLOOR_DB = 2, 1, -12
ALC_ZERO_RUN = 3
ALC_POLL_S, ALC_PROOF_S = 0.5, 3.0  # drive_level.Meter cadence and PTT proof


def payload_waveform(mode):
    return ("110b-appc" if mode.startswith("C") else
            "110d" if re.fullmatch(r"D[0-9]+[USML]", mode) else "110a")


class AlcFeedback:
    """One payload at a time, sampled by the CAT loop or the unit meter thread."""

    def __init__(self, runner):
        self.r = runner
        self.active = self.worker = None
        self.path = os.path.join(runner.pdir, f"alc-{terminal_of(runner.conf)}.json")
        self.defaults, self.zeros = {}, {}
        self.dig_limit = None
        self.gains = {k: {} for k in ALC_FAMILIES}
        self.last = {k: {} for k in ALC_FAMILIES}
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                # Old files held one integer per family. Keep those starts across rewrites.
                defaults = saved.get("defaults", saved)
                for family in ALC_FAMILIES:
                    start = defaults.get(family) if isinstance(defaults, dict) else None
                    if type(start) is int and ALC_FLOOR_DB <= start <= 0:
                        self.defaults[family] = start
                    gains = saved.get(family)
                    if isinstance(gains, dict):
                        self.gains[family] = {k: v for k, v in gains.items()
                                              if type(v) is int and ALC_FLOOR_DB <= v <= 0}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            runner.log("alc-state-unreadable")

    def dig_start(self, rw):
        self.dig_limit = None
        cat = self.r.cat
        try:
            self.dig_limit = frontend_set.dig_gain(rw)
            self.dig_rw, self.dig_cat = rw, cat
        except (frontend_set.ReadFailed, Refused) as e:
            self.r.log("alc-dig-gain", why=type(e).__name__)

    def dig_down(self):
        if self.dig_limit is None or self.cat is not self.dig_cat or self.r.cat is not self.dig_cat:
            self.r.log("alc-dig-gain", channel=self.channel, why="no startup reading for this CAT")
            return False
        try:
            new = frontend_set.dig_gain(self.dig_rw, step_from=self.dig_limit)
        except (frontend_set.ReadFailed, frontend_set.NotApplied, Refused, CatError, OSError) as e:
            self.r.log("alc-dig-gain", channel=self.channel,
                       why=str(e) if isinstance(e, Refused) else type(e).__name__)
            return False
        self.dig_limit = new
        self.r.log("alc-dig-gain", channel=self.channel, old=new + 1, new=new)
        return True

    def gain(self, family, channel):
        gains = self.gains[family]
        if channel in gains:
            return gains[channel]
        if family in self.defaults:
            return self.defaults[family]
        chans = getattr(self.r, "chans", {})
        rows = chans.get(channel, ())
        if not gains or len(rows) != 1:
            return 0
        hz = rows[0]["dial_hz"]
        nearest = min(((abs(chans[name][0]["dial_hz"] - hz), name) for name in gains
                       if len(chans.get(name, ())) == 1), default=None)
        return gains[nearest[1]] if nearest else 0

    def status(self):
        return {k: {name: {"gain_db": self.gain(k, name), "last_alc": self.last[k].get(name)}
                    for name in self.gains[k].keys() | self.last[k].keys()} for k in ALC_FAMILIES}

    def read(self):
        if self.r.cat is not self.cat or self.r.cat_stopped or not getattr(self.cat, "offers_tx_meter", False):
            self.why = "no TX meter"
            return {}
        try:
            row = self.cat.read_tx_meter()
            if isinstance(row, dict) and row.get("ok", True) is True and type(row.get("ptt_tx")) is bool:
                return row
        except (CatError, Refused, OSError):
            pass
        self.why = "TX meter read failed"
        return {}

    def unit_start(self, ident, family, drv, channel):
        """Run unit CAT separately. Neither upload nor the controller waits for SSH."""
        if not hasattr(drv, "check_tx_meter"):
            self.r.log("alc-skipped", why="no TX meter")
            return None
        if self.worker is not None and self.worker.is_alive():
            self.r.log("alc-skipped", why="previous unit meter read still running")
            return None
        done = Future()
        self.worker = threading.Thread(target=self.unit_sample, args=(ident, family, drv, channel, done), daemon=True)
        self.worker.start()
        return done

    def unit_sample(self, ident, family, drv, channel, done):
        why = None if drv.offers_tx_meter else drv.check_tx_meter()
        if why or self.r.cat is not drv:
            self.r.log("alc-skipped", why=why or "CAT changed")
            return
        before = self.begin(ident, family, {"channel": channel})
        while not done.done() and not self.why:
            try:
                done.result(timeout=max(0, self.due - time.monotonic()))
            except FutureTimeout:
                started = time.monotonic()
                self.poll(started)
                elapsed = time.monotonic() - started
                if elapsed > ALC_POLL_S:
                    self.r.log("alc-slow-read", seconds=round(elapsed, 3))
        out = done.result()
        tx = out.tx or {}
        start = ale_ctl.utc_s(tx.get("play_start")) if ale_ctl else None
        seconds = tx.get("audio_s")
        # The first read races the upload. Require proof it preceded PTT.
        if start is None or before is None or before >= (ale_ctl.utc_s(tx.get("ptt_on")) or 0):
            self.why = self.why or "no meter proof before unit PTT"
        self.finish(ident, dict(exit=out.code, keyed=out.keyed, seconds=seconds, payload_s=seconds,
                                played_end=start + seconds if start and seconds else None))

    def begin(self, ident, family, order):
        self.active, self.family, self.cat = ident, family, self.r.cat
        self.channel = order["channel"]
        order["gain_db"] = self.old = self.gain(family, self.channel)
        self.samples, self.why = [], None
        first = self.read()
        if first.get("ptt_tx"):
            self.why = "PTT high before key"
        self.start = time.monotonic()
        self.due = self.start + ALC_POLL_S
        return first.get("sample_at")

    def poll(self, mono):
        if self.active is None or self.why or mono < self.due:
            return
        self.due = mono + ALC_POLL_S
        meta = getattr(self.r, "metadata", None)
        job = meta.active.get(("data", self.active)) if meta else None
        row = self.read()
        if job is not None:
            if self.why:
                job["reason"] = self.why
            elif row.get("ptt_tx"):
                job["samples"].append(row)
        if self.why:
            return
        if row["ptt_tx"] and row.get("hi_swr") is True:
            self.why = "HI SWR while transmitting"
            # gale-key cuts the key on connection to its unkey socket.
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.setblocking(False)
                    sock.connect(os.path.expanduser(self.r.host.get("unkey-socket") or "/run/gale-key/unkey.sock"))
            except OSError:
                self.r.log("alc-unkey-failed")
        elif not self.samples and mono - self.start > ALC_PROOF_S:
            self.why = "PTT not proven"
        elif row["ptt_tx"]:
            alc = row.get("alc")
            if type(alc) is int and 0 <= alc <= 15:
                # Unit playback stamps and meter samples use the same Pi clock.
                self.samples.append((row.get("sample_at", time.time()), alc))
            else:
                self.why = "invalid ALC"

    def finish(self, ident, rep):
        if self.active != ident:
            return
        self.active = None
        family, channel = key = self.family, self.channel
        old = gain = self.old
        start = played_start(rep)
        values = []
        if start is None or rep.get("exit") != EXIT_OK or rep.get("keyed") is not True:
            self.why = self.why or "payload not played"
        elif not self.why:
            if self.read().get("ptt_tx"):
                self.why = "PTT high after key"
            # played_end includes the ID. Only the payload, measured from
            # the player's start plus the sound card delay when known, counts.
            payload = rep.get("payload_s")
            if type(payload) in (int, float) and payload > 0:
                start += rep.get("start_up_s", 0)
                quarter = payload / 4
                values = [a for t, a in self.samples if start + quarter <= t <= start + 3 * quarter]
        if not values:
            self.why = self.why or "no proven middle-half ALC"
        alc = self.last[family][channel] = None if self.why else statistics.median(values)
        self.zeros[key] = self.zeros.get(key, 0) + 1 if alc == 0 and not any(values) else 0
        if alc is not None and alc > ALC_NEAR_ZERO:
            gain = max(ALC_FLOOR_DB, old - ALC_DOWN_DB)
            if old == ALC_FLOOR_DB and self.dig_down():
                gain += 6
        elif self.zeros[key] >= ALC_ZERO_RUN:
            gain = min(0, old + ALC_UP_DB)
            self.zeros[key] = 0
        if alc is not None and self.gains[family].get(channel) != gain:
            self.gains[family] = {**self.gains[family], channel: gain}
            try:
                write_json(self.path, {**self.gains, "defaults": self.defaults})
            except OSError:
                self.r.log("alc-state-not-written")
        self.r.log("alc-feedback", family=family, alc=alc, old_db=old, gain_db=gain, changed=gain != old, why=self.why)


def build_burst_110a(updu, wav, conf):
    """Render the U_PDU with gale-tx into wav. Raises BurstError."""
    d, name = os.path.split(wav)
    payload = os.path.join(d, "." + name[:-4] + ".bin")
    try:
        fd = os.open(payload, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(updu)
        try:
            mode = conf["waveform-mode"]
            waveform = payload_waveform(mode)
            args = [sys.executable, "-I", conf["gale-tx"], "--waveform", waveform,
                    "--mode", mode, "--in", payload, "--out", wav]
            if conf.get("unit-gain-db"):
                args.extend(["--level-dbfs", str(-6 + conf["unit-gain-db"])])
            if gale_voice is not None and gale_voice.melpe_mode_profile(mode):
                args.append("--digital-voice")
            p = subprocess.run(args, capture_output=True, text=True, timeout=BURST_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise BurstError(f"gale-tx did not build the burst within {BURST_TIMEOUT_S} s")
        if p.returncode != 0 or not os.path.isfile(wav):
            last = (p.stderr.strip().splitlines() or [""])[-1][:200]
            raise BurstError(f"gale-tx could not build the burst (exit {p.returncode})" + (f": {last}" if last else ""))
    except OSError as e:
        raise BurstError(f"the burst could not be written ({errno_name(e)})")
    finally:
        try:
            os.unlink(payload)
        except OSError:
            pass


BURST_BUILDER = build_burst_110a  # the seam: build(updu, wav, conf), raising BurstError
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def identity_refusal(table, local_dir):
    """None when the service may key as far as its call goes, else the reason (it names neither
    the call nor the file's content). As gale-key decides it: a service that needs a station ID,
    or that listens only without a call (listen_only_without_call), needs a call, the first
    address in its identity file (under the station's local/; one or more per line, apart by
    spaces or commas, '#' comments) that fully matches its call_pattern."""
    k, svc = table["keying"], table["service"]
    if k["station_id"] is None and not k["listen_only_without_call"]:
        return None
    rel = k["identity_file"]
    if not rel or not local_dir or os.path.isabs(rel) or ".." in rel.split("/"):
        return f"no ID call for service {services.shown(svc)} (no identity file under local/): service {services.shown(svc)} listens only"
    try:
        with open(os.path.join(local_dir, rel), encoding="utf-8") as f:
            text = f.read(65536)
    except (OSError, UnicodeDecodeError):
        return f"no ID call for service {services.shown(svc)} (its identity file cannot be read): service {services.shown(svc)} listens only"
    try:
        call_re = re.compile(k["call_pattern"])
    except re.error:
        return f"service {svc}: its call_pattern does not compile"
    for ln in text.splitlines():
        for word in ln.split("#", 1)[0].replace(",", " ").split():
            if call_re.fullmatch(word.upper()):
                return None
    return f"no ID call for service {services.shown(svc)} (no address in its identity file matches its call pattern): service {services.shown(svc)} listens only"


def unsettable_net_slots(sched):
    """How many net slots park because their channel's frame would carry byte 08 (a count only)."""
    n = 0
    for x in sched.slots:
        chans = sched.plans.get(x.plan)
        if not chans:
            continue
        t = MONDAY + datetime.timedelta(minutes=x.minute)
        tgt = sched.target(t, None)
        if tgt["kind"] == "park" and "08" in (tgt.get("why") or ""):
            n += 1
    return n


MONDAY = datetime.datetime(2026, 1, 5, tzinfo=datetime.timezone.utc)  # any Monday, 00:00 UTC


def schedule_dir(pdir):
    return os.path.join(pdir, "schedule")


def load_schedule(pdir):
    return Schedule(schedule_dir(pdir), pdir)


def scp_bin():
    return (os.environ.get("GALE_RX_SCP") if FAKES else None) or shutil.which("scp") or "scp"


def refresh_schedule(pdir, conf, log=None):
    """Copy the schedule and plans from Gangleri, read only, into a new directory in the private
    store, check that it loads, and point PRIVATE/schedule at it. Returns (changed, summary).
    The old copy is kept. Nothing on Gangleri is changed."""
    ensure_private(pdir)
    store = os.path.join(pdir, "schedule.d")
    ensure_private(store)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stage = os.path.join(store, f"{stamp}.{os.getpid()}")
    os.makedirs(os.path.join(stage, "net_plans"), mode=0o700)
    host, rpath = conf["schedule-host"], conf["schedule-path"].rstrip("/")
    if host == "local":
        # gale-rx runs on the host that holds the schedule (Gangleri): the same copy, by file, read
        # only. schedule-path is absolute, or relative to the home directory as scp reads it.
        src = rpath if os.path.isabs(rpath) else os.path.join(os.path.expanduser("~"), rpath)
        try:
            shutil.copyfile(os.path.join(src, "net_schedule.txt"), os.path.join(stage, "net_schedule.txt"))
            plans = sorted(n for n in os.listdir(os.path.join(src, "net_plans")) if n.endswith(".plan"))
            if not plans:
                raise FileNotFoundError("no plan")
            for n in plans:
                shutil.copyfile(os.path.join(src, "net_plans", n), os.path.join(stage, "net_plans", n))
        except OSError as e:
            shutil.rmtree(stage, ignore_errors=True)
            raise CatError(f"schedule copy failed (local: {type(e).__name__})")
    else:
        ssh_opts = ["-q", "-p", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        for src, dst in ((f"{host}:{rpath}/net_schedule.txt", stage + "/"),
                         (f"{host}:{rpath}/net_plans/*.plan", os.path.join(stage, "net_plans") + "/")):
            p = subprocess.run([scp_bin(), *ssh_opts, src, dst], capture_output=True, timeout=120)
            if p.returncode:
                shutil.rmtree(stage, ignore_errors=True)
                raise CatError(f"schedule copy failed (scp exit {p.returncode})")
    for root, _, files in os.walk(stage):
        for fn in files:
            os.chmod(os.path.join(root, fn), 0o600)
    try:
        new = Schedule(stage, pdir, overrides=False)
    except (OSError, ValueError) as e:
        shutil.rmtree(stage, ignore_errors=True)
        raise CatError(f"the new schedule copy does not load ({type(e).__name__}); the old copy stands")
    link = schedule_dir(pdir)
    old_sha = None
    try:
        old_sha = Schedule(link, pdir, overrides=False).sha
    except (OSError, ValueError):
        pass
    if old_sha == new.sha:
        shutil.rmtree(stage, ignore_errors=True)  # our own staging copy, identical to the current one
        return False, {"slots": len(new.slots), "plans": len(new.plans), "sha": new.sha}
    tmp = f"{link}.new{os.getpid()}"
    os.symlink(os.path.join("schedule.d", os.path.basename(stage)), tmp)
    os.replace(tmp, link)
    return True, {"slots": len(new.slots), "plans": len(new.plans), "sha": new.sha}


# ---- logging (never a frequency) ---------------------------------------------------------------

class Log:
    """Private JSON lines with the detail; stderr (the journal) gets the event name and kind
    only: no slot, plan or channel, since the journal is outside the private store."""

    PUBLIC = ("kind", "ok", "error", "exit", "count", "ms", "free_gb", "backoff_s", "changed", "why_code",
              "oldest_h", "ale", "freq_ok", "mode_ok", "mode_flag_bit7", "acks", "overruns_1h", "recording",
              "paused", "cat", "queue", "unreliable", "load", "lag_s", "checks_failed", "decode_unit")

    def __init__(self, path):
        self.path = path

    def __call__(self, event, **kw):
        t = utc_text()
        rec = {"t": t, "event": event, **kw}
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        except OSError:
            pass
        pub = " ".join(f"{k}={kw[k]}" for k in self.PUBLIC if k in kw)
        print(f"gale-rx {t} {event} {pub}".rstrip(), file=sys.stderr, flush=True)


CHANGE_KEYS = ("dial_hz", "mode", "use", "ant_rx", "ant_tx", "ale_net", "ale_role")


def channel_changes(old, new):
    """What a reload changes, by label and service only: {"added", "removed", "changed"}, each a
    list of {label, service}. A row whose dial, mode, use, ports or ALE metadata differ is
    "changed". The response reports only the labels and services."""
    def rows(t):
        return {(svc, r["label"]): r for svc, rs in (t or {}).items() for r in rs}
    a, b = rows(old), rows(new)
    view = lambda ks: [{"label": k[1], "service": k[0]} for k in sorted(ks)]  # noqa: E731
    diff = [k for k in set(a) & set(b) if any(a[k].get(c) != b[k].get(c) for c in CHANGE_KEYS)]
    return {"added": view(set(b) - set(a)), "removed": view(set(a) - set(b)), "changed": view(diff)}


def utc_text(t=None):
    t = t or datetime.datetime.now(datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def utc_ms_text(unix):
    """Unix seconds (the host's wall clock, or a scanner word's sample time) as UTC to the millisecond."""
    return utc_text(datetime.datetime.fromtimestamp(unix, datetime.timezone.utc))


class Clock:
    """UTC now. Under --test-fakes, GALE_RX_TEST_CLOCK="ISO,SPEED" starts the clock at ISO and
    runs it SPEED times faster, so a test can cross a slot or a day in seconds."""

    def __init__(self):
        self.base, self.speed, self.t0 = None, 1.0, time.monotonic()
        spec = os.environ.get("GALE_RX_TEST_CLOCK") if FAKES else None
        if spec:
            iso, _, speed = spec.partition(",")
            self.base = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
            self.speed = float(speed or 1)

    def now(self):
        if self.base is None:
            return datetime.datetime.now(datetime.timezone.utc)
        return self.base + datetime.timedelta(seconds=(time.monotonic() - self.t0) * self.speed)


# ---- audio -------------------------------------------------------------------------------------

def asound_dir():
    return (os.environ.get("GALE_RX_ASOUND") if FAKES else None) or "/proc/asound"


def check_card(card):
    """hw:CARD=<card>,DEV=0 for a card given by name; reads /proc/asound/<card>/id only."""
    if not card or not CARD_RE.match(card):
        raise Refused("give the ALSA card by name (CODEC), never by index")
    got = _read1(os.path.join(asound_dir(), card, "id"))
    if got != card:
        raise Refused(f"no ALSA card named {card}")
    return f"hw:CARD={card},DEV=0"


def arecord_bin():
    b = (os.environ.get("GALE_RX_ARECORD") if FAKES else None) or shutil.which("arecord")
    if not b:
        raise Refused("arecord not found")
    if os.path.basename(b) in ("aplay", "speaker-test"):
        raise Refused("the recorder must be a capture program")
    return b


AUDIO_SOURCE_RE = re.compile(r"^rtp:(2(?:2[4-9]|3[0-9])(?:\.[0-9]{1,3}){3}):([0-9]{1,5})(?::([A-Za-z0-9_.-]{1,15}))?$")


def audio_source(text):
    """audio-source in gale-rx.conf: "" (the card, by arecord) or rtp:GROUP:PORT[:IFACE], a
    multicast RTP L16 stream (docs/station-controller.md, "The recorder on a stream"). None for
    the card, else (group, port, iface)."""
    if not text:
        return None
    m = AUDIO_SOURCE_RE.match(text)
    if not m or not 1024 <= int(m.group(2)) <= 65534:
        raise Refused("audio-source is empty or rtp:GROUP:PORT[:IFACE], a multicast group and a port")
    return m.group(1), int(m.group(2)), m.group(3) or ""


def recorder_argv(card, channels=CHANNELS, source=""):
    """Capture only: arecord, 48 kHz S16_LE, raw to stdout, a 2 s ALSA buffer. With audio-source
    rtp:..., `live_110a.py cat` on the stream instead: the same raw audio on stdout, each gap
    filled with silence and reported on stderr as an overrun (scan_stderr)."""
    if channels not in (1, 2):
        raise Refused("channels must be 1 or 2")
    src = audio_source(source)
    if src is not None:
        if channels != 1:
            raise Refused("a stream carries one channel: channels must be 1 with audio-source rtp")
        tool = os.path.join(HERE, "live_110a.py")
        if not os.path.isfile(tool):
            raise Refused("tools/live_110a.py is not installed: audio-source rtp cannot be read")
        return [sys.executable, "-I", tool, "cat", "--group", src[0], "--port", str(src[1])] + (
            ["--iface", src[2]] if src[2] else [])
    return [arecord_bin(), "-D", check_card(card), "-f", "S16_LE", "-r", str(RATE), "-c", str(channels),
            f"--buffer-time={ALSA_BUFFER_US}", "-t", "raw"]


def background_argv(argv):
    """argv for work that must never compete with the capture: I/O class idle (ionice -c3) when
    ionice exists; the CPU nice is set by background_preexec."""
    io = shutil.which("ionice")
    return [io, "-c3", *argv] if io else argv


def background_preexec():
    os.setpriority(os.PRIO_PROCESS, 0, LOW_NICE)


def background_units():
    return os.environ.get("GALE_RX_BACKGROUND_UNITS") == "yes"


# The mover's transient user unit (mover-unit = yes, issue #14). gale_power.py stops it by this name.
MOVER_UNIT = "gale-rx-mover"
MOVER_UNIT_PROPS = ("Nice=19", "IOSchedulingClass=idle", "CPUQuota=50%")


def mover_unit_argv(sr, argv, env):
    """systemd-run argv for flush-buffer in its own user unit, outside gale-rx's cgroup. --pipe and
    --wait keep systemd-run as gale-rx's child: the worker reports its PID and CPU time on the pipe
    (GALE_RX_MOVER_PIPE), so the key hold stops the worker itself (FlushProcess)."""
    props = [a for p in MOVER_UNIT_PROPS for a in ("-p", p)]
    return [sr, "--user", "--quiet", "--collect", "--pipe", "--wait", f"--unit={MOVER_UNIT}",
            "--description=gale-rx mover", *props, "--setenv=GALE_RX_MOVER_PIPE=yes",
            *[f"--setenv={k}={v}" for k, v in env.items()], "--", *argv]


class FlushProcess(subprocess.Popen):
    """Collect the mover's CPU before reaping, including runs shorter than a sample."""

    def __init__(self, *args, account, **kwargs):
        self.account = account
        super().__init__(*args, **kwargs)
        self.worker_pid = self.pid if self.stdout is None else None
        self.worker_fd = None
        self.pending = None
        if self.stdout is not None:
            os.set_blocking(self.stdout.fileno(), False)

    def send_signal(self, sig):
        if self.stdout is None:
            return super().send_signal(sig)
        # A key or store loss can arrive before the service reports its PID.
        if self.worker_fd is None:
            if self.pending != signal.SIGTERM:
                self.pending = sig
        else:
            try:
                signal.pidfd_send_signal(self.worker_fd, sig)
            except ProcessLookupError:
                pass  # systemd-run is still collecting the exit status

    def accept_worker(self):
        # --pipe carries the PID and final CPU time. Keep the actual mover under
        # the key hold, not systemd-run. Never wait for the user manager here.
        line = self.stdout.readline()
        if not line:
            return
        try:
            self.worker_pid = int(line)
            self.worker_fd = os.pidfd_open(self.worker_pid)
            if self.pending:
                self.send_signal(self.pending)
            os.write(self.stdin.fileno(), b"1")
        except (OSError, ValueError):
            pass  # without the acknowledgement the worker exits
        finally:
            self.stdin.close()

    def cpu_seconds(self):
        if self.worker_pid is None:
            return 0.0
        try:
            with open(f"/proc/{self.worker_pid}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            return sum(int(v) for v in fields[11:15]) / os.sysconf("SC_CLK_TCK")
        except (OSError, IndexError, ValueError):
            return None

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if self.worker_pid is None:
            self.accept_worker()
        try:
            ended = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            self.account(None)
            return super().poll()
        if ended is None:
            return None
        if self.stdout is None:
            self.account(self.cpu_seconds())
        else:
            try:
                self.account(float(self.stdout.readline()))
            except ValueError:
                self.account(None)
            self.stdout.close()
            self.stdin.close()
            if self.worker_fd is not None:
                os.close(self.worker_fd)
        return super().poll()


# The decode unit's settings; its memory limits come from decode-memory-high and decode-memory-max
# (decode_unit_props). Measured (memory.peak of the decode's unit, page cache included): a 53 min
# net recording peaked at 2.9 GB on munin, at the 48 kHz to 8 kHz conversion; a 65 min recording
# (the longest the hour split makes) peaked at 3.43 GB, with Appendix C in pieces, under
# MemoryHigh=4G and MemoryMax=6G without reaching MemoryHigh (docs/rx-scheduler.md section 4,
# check 9). A host with less memory sets its own limits in gale-rx.conf.
DECODE_UNIT_PROPS = ("Nice=19", "IOSchedulingClass=idle", "CPUWeight=idle",
                     "OOMScoreAdjust=500", "StandardOutput=null", "StandardError=null")
# decode-memory-high and decode-memory-max: a whole number with an optional K, M, G or T suffix
# (1024-based, as systemd reads them), at least DECODE_MEMORY_MIN bytes.
DECODE_MEMORY_RE = re.compile(r"^([1-9][0-9]{0,12})([KMGT]?)$")
DECODE_MEMORY_MIN = 1 << 30


def memory_bytes(text):
    """Bytes for a decode-memory-* value, or None when it is not one."""
    m = DECODE_MEMORY_RE.match(text)
    if not m:
        return None
    return int(m.group(1)) << (10 * " KMGT".index(m.group(2) or " "))


def check_decode_memory(conf):
    """decode-memory-high and decode-memory-max: each a size systemd reads (bytes, or K, M, G, T),
    at least 1G, and high no more than max."""
    high, mx = memory_bytes(conf["decode-memory-high"]), memory_bytes(conf["decode-memory-max"])
    if high is None or mx is None or high < DECODE_MEMORY_MIN or mx < DECODE_MEMORY_MIN or high > mx:
        raise Refused("decode-memory-high and decode-memory-max must be sizes such as 4G or 6144M "
                      "(a whole number, optional K, M, G or T), each at least 1G, "
                      "with decode-memory-high no more than decode-memory-max")


def decode_unit_props(conf):
    quota = conf.get("decode-cpu-quota", "")
    return DECODE_UNIT_PROPS + (f"MemoryHigh={conf['decode-memory-high']}",
                                f"MemoryMax={conf['decode-memory-max']}") + ((f"CPUQuota={quota}",) if quota else ())


CPU_QUOTA_RE = re.compile(r"^[1-9][0-9]{0,3}%$")


def check_decode_limits(conf):
    """decode-cpu-quota (empty, or a percentage systemd reads: 1% to 9999%), defer-load and
    defer-lag-s (empty, or a finite number over 0), scanner-lag-file (empty, or absolute) and
    defer-check-s (a finite number of seconds, at least 1)."""
    import math
    if conf.get("decode-cpu-quota", "") and not CPU_QUOTA_RE.match(conf["decode-cpu-quota"]):
        raise Refused("decode-cpu-quota must be empty or a percentage such as 150%")
    for k in ("defer-load", "defer-lag-s"):
        v = conf.get(k, "")
        if v:
            try:
                f = float(v)
            except ValueError:
                f = float("nan")
            if not (math.isfinite(f) and f > 0):
                raise Refused(f"{k} must be empty or a number over 0")
    lag = conf.get("scanner-lag-file", "")
    if lag and not os.path.isabs(lag):
        raise Refused("scanner-lag-file must be empty or an absolute path")
    try:
        c = float(conf.get("defer-check-s", "60"))
    except ValueError:
        c = float("nan")
    if not (math.isfinite(c) and c >= 1):
        raise Refused("defer-check-s must be a number of seconds, at least 1")


# ---- decode defer: the scanner comes first -----------------------------------------------------
# A scanner lag sample older than this is no evidence either way: the decode is not held for it.
LAG_MAX_AGE_S = 120


def loadavg_path():
    return (os.environ.get("GALE_RX_LOADAVG") if FAKES else None) or "/proc/loadavg"


def read_load1():
    """The 1-minute load average, or None when /proc/loadavg cannot be read."""
    try:
        with open(loadavg_path(), encoding="ascii") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def read_scanner_lag(path, now=None):
    """(lag_s, None) from the scanner's lag file, JSON {"t": UNIX, "lag_s": S}; (None, why) when it
    is missing, unreadable, malformed or older than LAG_MAX_AGE_S."""
    now = time.time() if now is None else now
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        t, lag = float(d["t"]), float(d["lag_s"])
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError, KeyError, TypeError):
        return None, "unreadable"
    if not (lag == lag and t == t) or now - t > LAG_MAX_AGE_S:
        return None, "stale"
    return lag, None


def defer_reason(conf, now=None):
    """(why, detail) when no decode may start now, (None, detail) when one may. why is "load" (the
    1-minute load average over defer-load) or "scanner-lag" (the scanner's decode lag over
    defer-lag-s). A lag that cannot be read holds nothing back: detail["lag"] says why."""
    detail = {}
    lim = conf.get("defer-load", "")
    if lim:
        load = read_load1()
        detail["load"] = load
        if load is not None and load > float(lim):
            return "load", detail
    lim, path = conf.get("defer-lag-s", ""), conf.get("scanner-lag-file", "")
    if lim and path:
        lag, why = read_scanner_lag(path, now)
        detail["lag_s"] = lag
        if why:
            detail["lag"] = why
        elif lag > float(lim):
            return "scanner-lag", detail
    return None, detail


def systemd_bin(name):
    """systemd-run or systemctl; under --test-fakes, GALE_RX_SYSTEMD_RUN or GALE_RX_SYSTEMCTL may
    name a fake."""
    env = {"systemd-run": "GALE_RX_SYSTEMD_RUN", "systemctl": "GALE_RX_SYSTEMCTL"}[name]
    return (os.environ.get(env) if FAKES else None) or shutil.which(name)


def unit_argv(unit, argv, env, conf=None):
    """systemd-run argv for the decoder in its own transient user unit, outside gale-rx's cgroup,
    with decode_unit_props(conf): below everything else for CPU and I/O, memory-capped and the OOM
    killer's first choice, so the capture is never the one starved or killed. Its output goes
    nowhere and its description is fixed, so the journal never sees a file name. systemd refuses
    a second unit of the same name, so at most one decoder runs; --collect unloads the unit when it
    ends, failed or not, so the name is free again."""
    sr = systemd_bin("systemd-run")
    if not sr:
        return None
    props = [a for p in decode_unit_props(conf or DEFAULTS) for a in ("-p", p)]
    return [sr, "--user", "--quiet", "--collect", f"--unit={unit}", "--description=gale-rx decode", *props,
            *[f"--setenv={k}={v}" for k, v in sorted(env.items())], "--", *argv]


def unit_freezer(unit):
    """The decode unit's FreezerState ("running", "frozen", "freezing", "thawing"), or None when
    systemctl cannot say."""
    sc = systemd_bin("systemctl")
    try:
        p = subprocess.run([sc or "systemctl", "--user", "show", "-p", "FreezerState", "--value", f"{unit}.service"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    st = p.stdout.strip()
    return st if p.returncode == 0 and st else None


def unit_freeze(unit, freeze, timeout=10):
    """systemctl --user freeze (or thaw) the decode unit; True when systemctl answered 0 within
    timeout seconds."""
    sc = systemd_bin("systemctl")
    try:
        p = subprocess.run([sc or "systemctl", "--user", "freeze" if freeze else "thaw", f"{unit}.service"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


def unit_state(unit):
    """"running", "gone" (inactive, failed or not loaded) or "error" (systemctl could not say)."""
    sc = systemd_bin("systemctl")
    try:
        p = subprocess.run([sc or "systemctl", "--user", "show", "-p", "ActiveState", "--value", f"{unit}.service"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "error"
    st = p.stdout.strip()
    if p.returncode != 0 or not st:
        return "error"
    return "gone" if st in ("inactive", "failed") else "running"


def unit_reset_failed(unit):
    try:
        subprocess.run([systemd_bin("systemctl") or "systemctl", "--user", "reset-failed", f"{unit}.service"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def free_gb(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / 1e9


_TEST_WRITE_FAIL = [None]  # set by main() from GALE_RX_TEST_WRITE_FAIL_AFTER, under --test-fakes only


class Segment:
    """One recording: lossless FLAC plus sidecar JSON, both in the private store."""

    def __init__(self, rec_root, target, t, sched_sha, channels=CHANNELS):
        import gale_flac
        day = t.strftime("%Y-%m-%d")
        d = os.path.join(rec_root, day)
        os.makedirs(d, mode=0o700, exist_ok=True)
        tag = f"net-{target['slot']}" if target["kind"] == "net" else "park"
        stem = f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tag}"
        self.path = os.path.join(d, stem + ".flac")
        n = 1
        while os.path.exists(self.path):
            n += 1
            self.path = os.path.join(d, f"{stem}-{n}.flac")
        self.side = self.path[:-5] + ".json"
        self.channels = channels
        self.w = gale_flac.FlacWriter(self.path, RATE, channels)
        self.frames = 0
        self.meta = {"file": os.path.basename(self.path), "kind": target["kind"], "slot": target.get("slot"),
                     "start_utc": utc_text(t), "end_utc": None, "closed": False, "rate": RATE,
                     "channels": channels, "format": "FLAC 16-bit", "schedule_sha": sched_sha,
                     "overruns": [], "overrun_count": 0, "rx_status": [], "tune": None, "end_reason": None}
        if target["kind"] == "net":
            self.meta.update(plan=target["plan"], channel_index=target["index"], channel_rule=target["rule"],
                             mode=target["mode"])
        else:
            self.meta.update(channel="park", park_source=target.get("source"), park_why=target.get("why"),
                             mode=target.get("mode"))
        self.save()

    def write(self, data):
        if FAKES and _TEST_WRITE_FAIL[0] is not None:  # tests only: a disk that fills up
            _TEST_WRITE_FAIL[0] -= 1
            if _TEST_WRITE_FAIL[0] < 0:
                _TEST_WRITE_FAIL[0] = None
                raise OSError(28, "No space left on device")
        self.w.write(data)
        self.frames += len(data) // (SAMPLE_BYTES * self.channels)

    def save(self):
        try:
            self.w.sync()
        except (OSError, AttributeError):
            pass
        self.meta["frames"] = self.frames
        self.meta["seconds"] = round(self.frames / RATE, 3)
        write_json(self.side, self.meta)

    def close(self, t, reason):
        try:
            self.w.close()
        except OSError:
            pass
        self.w.sync = lambda: None
        end_utc = utc_text(t)
        wall = (datetime.datetime.fromisoformat(end_utc) -
                datetime.datetime.fromisoformat(self.meta["start_utc"])).total_seconds()
        self.meta.update(end_utc=end_utc, closed=True, end_reason=reason, wall_seconds=wall,
                         wall_minus_audio_seconds=round(wall - self.frames / RATE, 3))
        self.save()


# ---- the scheduler -----------------------------------------------------------------------------

POWER_DIR = "/run/gale-power"


class Runner:
    """The scheduler. The capture (arecord, and this loop writing the FLAC) comes first; CAT,
    the schedule copy and decoding fit round it."""

    no_radio = False  # radio = none, set in __init__
    keyer_seen = None  # gale-key's own status at the last poll_grants, as status.keyer; None: not asked yet
    tuner_lock = threading.Lock()  # one key's tuner sequence at a time (TunerKey)
    tuner_told = None  # the channel the tuner daemon last accepted (tuner_channel's args), or None
    tuner_child_order = None  # the order the tuner-channel child carries
    tuner_owed = None  # {"since", "why_code"}: a return to the receive antenna that has not happened
    tuner_retry_at = 0.0

    def __init__(self, pdir, conf, log, clock):
        self.pdir, self.conf, self.clock = pdir, conf, clock
        self.no_radio = no_radio(conf)
        self.cpu_activity_instance = time.monotonic_ns()
        self.cpu_activity_counts = {}
        self.completed_mover_cpu_s = 0.0

        def log_activity(event, **fields):
            kind = {"send-ordered": "send", "arq-frame-ordered": "send", "decode-start": "batch_decode",
                    "buffer-flush-start": "recording_move"}.get(event)
            if kind:
                self.cpu_activity_counts[kind] = self.cpu_activity_counts.get(kind, 0) + 1
            log(event, **fields)

        self.log = log_activity
        # Where recordings go: the store's rx897/rec/ while the store is usable, else the buffer
        # Recording is local-first: every recording, its sidecar, results and payloads are
        # written in the buffer (buffer-dir); the mover lands decoded sets on the store.
        self.buffer_root = prepare_buffer(pdir, conf)
        self.rec_root = self.buffer_root
        # The store as the last probe found it (probe_store, run in a child with a timeout:
        # nothing in this loop waits on the store's mount, statvfs or free space).
        self.store = {"ok": False, "why": "not probed yet"}
        self.store_logged = None  # the last state logged (ok, why)
        self.store_next = 0.0
        self.probe = None  # (Popen, output path, start) while a probe runs
        self.stuck = []  # children sent TERM, reaped once they end (a stuck probe blocks a new one)
        self.mover = None  # the flush-buffer child while it runs
        self.mover_in_unit = False  # that child is systemd-run for the mover unit (mover-unit = yes)
        self.mover_unit_wait = 0.0  # the mover runs as a child until this, after its unit failed to start
        self.mover_reset()
        self.event_writers = []  # (Popen, start) of emit-event children
        self.recorded_evidence = deque(maxlen=HEARD_MAX)
        self.control = None  # the control socket (control-socket), listening
        self.live = None  # the live decoders' socket (live-socket), listening
        self.live_conns = {}  # fd: socket, one per connected live decoder
        self.new_heard()
        self.tuner_child = None  # the tuner-channel child while it runs
        self.tuner_pending = None  # the tuner order to send next (the latest tune's), or None
        self.tuner_lock = threading.Lock()
        self.recover = set()  # leftovers found open at start: their decode closes them (--recover)
        self.following = None  # the net target key gale-rx is following (a "follow" line written)
        self.channels = int(conf["channels"])
        self.frame_bytes = SAMPLE_BYTES * self.channels
        self.serial = conf["scu17-serial"]
        self.disk_logged = 0.0
        self.disk_next = 0.0
        self.overruns = 0
        self.overrun_times = []
        self.health_next = time.monotonic() + float(conf["health-every-s"])
        self.backlog = False
        self.queue_log_next = 0.0
        self.cat = None
        self.alc = AlcFeedback(self)
        self.cat_next = 0.0
        self.cat_stopped = False  # CAT-DESYNC: no CAT until a restart
        self.frontend_state = None  # "set" once the front-end set held (issue #116)
        self.frontend_next = 0.0
        # A radio head (the 857Draws unit): a send that may have gone out stops every send to it
        # until a restart (draws-send's README: never retried; a person checks the radio first).
        self.unit_halt = None
        self.emcon_busy, self.emcon_next = False, 0.0  # a radio head's ale grant: its EMCON watch (unit_grant_watch)
        # A radio head's transmit gate, the Pi's tx-enabled file (docs/station-controller.md, "The
        # dummy-load interlock"): as last read back (a radio_head.Gate, or None before the first
        # read), the read's error, and when (monotonic). One gate order runs at a time.
        self.gate = {"g": None, "err": None, "mono": None}
        self.gate_busy = False
        self.gate_drv = None
        self.arq_go = {}       # a 5066 transmission's go file on a radio head, while draws-send holds it: n -> path
        self.unit_ale_t = {}   # an answer frame's order and gate end on a radio head: n -> (time.time(), time.time() or None)
        self.unit_ale_call = {}  # n -> (operator call, service at order time)
        self.unit_tokens = {}  # the dummy-load and clear steps' one-shot tokens: token -> (monotonic time, step)
        self.antenna_cache = None  # (monotonic time, (hash, why)): the antenna setup as last read
        # The other radios this program drives by CAT, receivers under claims (radio name: state).
        self.others = {}
        self.tune_failures = 0
        self.tuned = None  # (hz, mode) last set and read back
        self.tune_result = None
        self.park, self.park_refused = None, False
        self.park_file, self.park_file_refused = None, False
        self.sched = None
        self.sched_stamp = None
        self.seg = None
        self.target = None
        self.next_split = None
        self.rec = None  # arecord Popen
        self.rec_fd = None
        self.rec_backoff = 1.0
        self.rec_next = 0.0
        self.buf = b""
        self.err_buf = b""
        self.rec_frames = 0
        self.rtp_gaps = []
        self.paused = False  # disk low or a write error: recording stops, CAT goes on
        self.decode_q = []
        self.decoder = None  # the decoder as gale-rx's child (decode-unit = none)
        self.decoder_unit = None  # the decode unit's name while it runs (started here or found at start)
        self.unit_next = 0.0
        self.unit_ok = True  # False once systemctl could not say: decoders then run as children
        self.decoding = None  # (kind, path) the running decoder was started on; None when found at start
        self.tries = {}  # path: decodes that ended without results
        self.retry_at = {}  # path: monotonic time before which it is not started again
        self.gap_requeued = set()  # paths given their one automatic re-decode for an appc gap
        self.unit_wait = 0.0  # no systemd-run before this, after it failed twice
        self.defer_next = 0.0  # no defer check before this (defer-check-s)
        self.chans = {}  # the channel table (radio_mode.read_channel_table), refresh_mode()
        self.host = {}  # gale-key's host file, refresh_mode(): channel-plan, outbox, station-dir
        self.mode_stamp = None
        # The station controller (docs/station-controller.md). The tables are read once, at start.
        self.tables = {}  # the service tables (services.load_all)
        self.radios, self.radios_why = {}, "not read yet"  # the radio table (load_radio_table)
        self.cat_spec_logged = False
        self.claims = {}  # radio name: its granted claim
        self.line = []  # the claims and sends waiting for a radio, in arrival order
        self.sends = {}  # send id: a message taken on SIS and not yet answered
        self.dropped_builds = set()  # keep each send id until its builder returns
        self.last = []  # status.last: the last LAST_SENDS sends, newest first
        self.grants = {}  # service: the standing modes gale-key granted it, as the grant and revoke replies say
        self.grants_changed = 0.0  # last local grant or revoke, on the monotonic clock
        self.grants_due = 0.0  # when gale-key's grants are next read (poll_grants)
        self.cue = None      # a call to this station heard on the scanner, while the transceiver is on its channel
        self.cue_last = []   # the last cues and what became of each, newest first (status.scan_cue.last)
        self.sis = None  # the SIS server (tools/sis.py), once open_sis has run
        self.sis_why = "the station controller is starting"  # why there is no SIS server, for status
        self.sis_ask_at = None  # when systemd is next asked for core-unit's control group; None: not again
        self.done = []  # (tag, ident, sent, reply, why) from the gale-key and burst threads
        # ALE link control, or None; the 5066 node, or None. With no radio neither is made.
        self.ale = ale_ctl.Manager(self) if ale_ctl is not None and not self.no_radio else None
        self.arq = arq_ctl.Manager(self) if arq_ctl is not None and not self.no_radio else None
        self.ale_tokens = {}  # ALE ANSWER: gale-key's standing token -> its service, until the act
        self.later = []  # (conn, check, until, why): requests answered once check() gives the reply
        self.step = None  # the step on the screen this controller holds a claim for (req_step_prepare)
        self.lock = threading.Lock()
        self.seq = 0
        self.guard_retry_next = 0.0  # monotonic time of the next question to a gale-key that did not answer
        self.sched_deferred = None  # why a schedule tune point fell during a claim, until it is applied
        self.payload_test_park = None
        self.at = None  # where the FT-897D is: {"channel", "service", "since", "source", "mode"}, or None
        self.park_override_logged = False
        self.refused_logged = None  # the slot key a CHANNEL-REFUSED line was last written for
        self.deferred = None  # why the next decode waits (defer_reason), while it does
        self.wwv_since = None  # monotonic time the scanner's WWV block was first seen, while it lasts
        self.frozen = None  # the decode unit frozen for that block, or that a failed freeze may have frozen
        self.freeze_ok = False  # systemctl answered 0 for that freeze
        self.freeze_next = self.thaw_next = 0.0  # monotonic: when a failed freeze or thaw is tried again
        self.not_frozen_logged = False
        self.lag_logged = None  # the last reason the scanner's lag could not be read, logged once
        self.refresher = None
        self.refresh_next = 0.0
        self.refresh_now = False
        self.no_sched_logged = False
        self.status_next = 0.0
        self.stop = False
        self.chans_record, self.chans_from_core_logged, self.channel_tables = None, False, None
        # The table of record in force: when and how it was read, and the files refused then
        # (the channels request); the naming file last written, or why none was.
        self.chans_meta = None
        self.names_info, self.names_why = None, "names-file is not set"
        self.load_tables()
        self.scan = scan_driver.ScanDriver(self) if scan_driver is not None else None
        self.audio = None
        if audio_setup is not None and not self.no_radio:
            self.audio = audio_setup.AudioSetup(
                pdir, conf, radios=lambda: self.radios, cat_radio=self.cat_radio, unit=self.unit,
                head=self.unit_driver, keyed=self.radio_keyed, proc=audio_proc(),
                amixer=(os.environ.get("GALE_RX_AMIXER") if FAKES else None), log=self.log)
        if self.scan is not None:
            self.scan.load_on()
            if self.no_radio:
                self.scan.why = NO_RADIO_WHY
        self.reload(force=True)

    # -- private files
    def reload_park(self):
        try:
            self.park_file, self.park_file_refused = read_park(self.pdir), False
        except (OSError, ParseError) as e:
            # Nothing is tuned and park is not re-read by CAT while a park file is refused.
            self.park_file, self.park_file_refused = None, True
            self.log("PARK-FILE-REFUSED", error=str(e) if isinstance(e, ParseError) else type(e).__name__)
        self.apply_park()

    def table_park(self):
        """(hz, mode, source) of the park the tables name, or None: the receive.park_channel of the
        first service that is on and has one, taken as a USB row of its own channel table (services
        with a schedule first, then name order). The dial comes from the channel table of record
        and is held nowhere else (docs/station-controller.md, "Services on and off")."""
        if self.scan is None:
            return None
        names = sorted(self.tables, key=lambda n: (not self.tables[n]["receive"].get("schedule_source"), n))
        for svc in names:
            label = self.tables[svc]["receive"].get("park_channel")
            if not label or not self.scan.service_on(svc):
                continue
            rows = [r for r in self.chans.get(label, []) if r.get("service") == svc and r.get("mode") == DEFAULT_MODE]
            if len(rows) == 1:
                return rows[0]["dial_hz"], DEFAULT_MODE, "park_channel"
        return None

    def apply_park(self):
        """The park in force: the table's, else the legacy park.txt (read for one release)."""
        tp = self.table_park()
        if tp is not None:
            self.park, self.park_refused = tp, False
        else:
            self.park, self.park_refused = self.park_file, self.park_file_refused

    def stamp(self):
        out = []
        for name in ("schedule", "slot-channels.txt", "park.txt"):
            p = os.path.join(self.pdir, name)
            try:
                out.append((name, os.stat(p).st_mtime_ns, os.path.realpath(p)))
            except OSError:
                out.append((name, None, None))
        return out

    def refresh_mode(self):
        """gale-key's host file and the channel table it names (the core's channel plan, stage 1),
        read again when either file changes."""
        host = self.conf.get("host-conf") or radio_mode.HOST_CONF
        plan = radio_mode.host_channel_plan(host)
        st = []
        for path in (host, plan):
            try:
                st.append((path, os.stat(path).st_mtime_ns) if path else None)
            except OSError:
                st.append((path, None))
        if st == self.mode_stamp:
            return
        self.mode_stamp = st
        try:
            self.host = radio_mode.read_kv(host)
        except (OSError, ValueError, UnicodeDecodeError):
            self.host = {}
        if self.chans_record is not None:  # the table of record, read once at start (load_tables)
            self.chans = {k: [dict(r) for r in v] for k, v in self.chans_record.items()}
            self.log("channel-table", ok=bool(self.chans), count=sum(len(v) for v in self.chans.values()),
                     source="channel table of record")
            return
        self.chans = radio_mode.read_channel_table(plan) if plan else {}
        if not self.chans_from_core_logged:  # stage 1's place, for one release
            self.chans_from_core_logged = True
            self.log("CHANNEL-TABLE-FROM-CORE-PLAN", why="no channel table of record (channels-dir): the core's plan is read")
        self.log("channel-table", ok=bool(self.chans), count=sum(len(v) for v in self.chans.values()))

    def reload(self, force=False):
        """Re-read the schedule copy, slot-channels.txt and the park files: at start, after every
        schedule copy (every schedule-refresh-h hours and on SIGHUP), and when one changes."""
        self.refresh_mode()
        st = self.stamp()
        if st == self.sched_stamp and not force:
            return
        self.sched_stamp = st
        self.reload_park()
        if self.no_schedule_expected():
            return
        if os.path.exists(os.path.join(self.pdir, PARK_OVERRIDE)) and not self.park_override_logged:
            self.park_override_logged = True
            self.log("park-override-ignored", why="park.override is retired: every tune passes the table")
        try:
            self.sched = Schedule(schedule_dir(self.pdir), self.pdir)
            self.log("schedule-loaded", count=len(self.sched.slots), sha=self.sched.sha)
        except (OSError, ValueError) as e:
            err = str(e) if isinstance(e, ParseError) else type(e).__name__
            self.log("SCHEDULE-REFUSED" if isinstance(e, ParseError) else "schedule-missing", error=err,
                     ok=self.sched is not None)

    def no_schedule_expected(self):
        """True on a station whose service tables are loaded and none names a schedule_source: no
        receive schedule is expected there (docs/station-controller.md, "A station with no
        schedule"). Said once, plainly; no schedule copy is read or refreshed. So with no radio."""
        if self.no_radio:
            return True
        if not self.tables or any(t["receive"].get("schedule_source") for t in self.tables.values()):
            return False
        if not self.no_sched_logged:
            self.no_sched_logged = True
            self.log("schedule-not-used", why="no service names a schedule source: this station has no receive "
                     "schedule and none is expected")
        return True

    def poll_refresh(self, mono):
        if self.no_schedule_expected():
            self.refresh_now = False
            self.refresh_next = mono + float(self.conf["schedule-refresh-h"]) * 3600
            return
        if self.refresher is None and (self.refresh_now or mono >= self.refresh_next):
            self.refresh_now = False
            self.refresh_next = mono + float(self.conf["schedule-refresh-h"]) * 3600
            argv = [sys.executable, "-I", SELF, "--private", self.pdir] + (["--test-fakes"] if FAKES else []) \
                + ["refresh-schedule"]
            self.refresher = subprocess.Popen(background_argv(argv), stdin=subprocess.DEVNULL,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                              preexec_fn=background_preexec)
            self.log("schedule-refresh-start")
        if self.refresher is not None and self.refresher.poll() is not None:
            self.log("schedule-refresh-done", exit=self.refresher.returncode)
            self.refresher = None
            self.reload(force=True)

    def current_target(self, now):
        """The schedule's target, its channel checked against the channel table and the service
        tables: a net channel or a park is tuned only as a USB channel of a service with a table
        (docs/station-controller.md, "No back door"). The target carries its channel's label and
        service for the claim's priority, the status and the tuner."""
        self.apply_park()
        if self.cue is not None:  # a call to this station heard on the scanner: the transceiver goes there
            c = self.cue
            return {"kind": "cue", "key": ("cue", c["label"], c["since"]), "hz": c["dial_hz"], "mode": DEFAULT_MODE,
                    "designator": c["label"], "service": c["service"], "start": None, "end": None, "slot": None,
                    "why": "a call to this station heard on the scanner", "source": None}
        if self.park_refused:
            return park_target(None, None, None, "a park file is refused: nothing is tuned")
        t = park_target(self.park, None, None, "no schedule") if self.sched is None else self.sched.target(now, self.park)
        if t["kind"] != "net":
            # Choice 6 temporarily changes only the idle park. Scheduled nets,
            # scan cues, claims and the normal tune/readback guards still win.
            if self.payload_test_park:
                svc, label, until = self.payload_test_park
                row, why = self.channel_of(svc, label)
                if (time.monotonic() < until and not why and row["mode"] == DEFAULT_MODE
                        and self.scan is not None and self.scan.service_on(svc)):
                    t.update(key=("payload", svc, label), hz=row["dial_hz"], mode=DEFAULT_MODE,
                             designator=label, service=svc, why="payload mode walk")
                    return t
                self.payload_test_park = None
            return self.named_park(t)
        row, bad = channel_refusal(t, self.chans, self.tables)
        if bad is None and self.scan is not None and not self.scan.service_on(row["service"]):
            bad = ("service-off", f"service {services.shown(row['service'])} is turned off")
        if bad is None:
            t["service"] = row["service"]
            return t
        if self.refused_logged != t["key"]:  # once per slot; never the channel's name or frequency
            self.refused_logged = t["key"]
            self.log("CHANNEL-REFUSED", why_code=bad[0], why=bad[1], kind="net")
        p = self.named_park(park_target(self.park, t["start"], t["end"], f"channel refused: {bad[1]}"))
        p["slot"] = t["slot"]
        return p

    def named_park(self, t):
        """A park target named as its channel in its own service, or, when its dial names no USB
        channel of a service with a table, a park that tunes nothing: the radio is left where it is."""
        if t.get("hz") is None:
            return t
        row = park_designator(t, self.chans, self.tables)
        if row is None or row.get("mode") != DEFAULT_MODE:
            t.update(hz=None, mode=None, source=None,
                     why=f"{t.get('why')}; the park names no USB channel of a service with a table: "
                         "the radio is left where it is")
            return t
        if self.scan is not None and not self.scan.service_on(row["service"]):
            t.update(hz=None, mode=None, source=None,
                     why=f"{t.get('why')}; the park's service {services.shown(row['service'])} is turned off: the radio is left where it is")
            return t
        t.update(designator=row["label"], service=row["service"])
        return t

    # -- CAT
    def cat_open(self, mono):
        if self.cat is not None:
            return True
        if self.no_radio or self.cat_stopped or self.park_refused or mono < self.cat_next:
            return False
        self.cat_next = mono + float(self.conf["cat-retry-s"])
        if self.unit():
            # Check the model off the loop, before the first upload if possible.
            self.cat = self.unit_driver()
            if self.conf.get("draws-dry-run") != "yes":
                def probe(drv):
                    why = drv.check_tx_meter()
                    if why:
                        self.log("alc-skipped", why=why)
                threading.Thread(target=probe, args=(self.cat,), daemon=True).start()
            self.log("cat-open", ok=True, radio=self.cat_radio(), driver=UNIT_DRIVER)
            return True
        spec = self.cat_spec()
        if spec is None:
            if not self.cat_spec_logged:
                self.cat_spec_logged = True
                self.log("cat-open", ok=False, error="no radio with driver gale-rx in the radio table: nothing is tuned")
            return False
        try:
            self.cat = open_row_cat(self.conf, dict(self.radios.get(self.cat_radio()) or {}, spec=spec), self.serial)
            self.log("cat-open", ok=True)
        except (CatError, Refused) as e:
            self.log("cat-open", ok=False, error=str(e))
            self.cat = None
            return False
        if self.park is None:
            try:
                hz, name = self.cat.read()
            except CatError as e:
                self.log("park-read", ok=False, error=str(e))
                self.cat_drop()
                return False
            # The mode it was read in is stored as read and never restored: the park is set in DIG,
            # as every tune is.
            if self.table_park() is None:  # a table's park needs no file
                store_park(self.pdir, hz, name)
            self.reload_park()
            self.sched_stamp = self.stamp()
            self.log("park-read", ok=self.park is not None)
        return True

    def cat_drop(self):
        if self.cat is not None:
            self.cat.close()
        self.cat, self.tuned, self.at = None, None, None

    def desync(self, why):
        self.log("CAT-DESYNC-CAT-STOPPED-UNTIL-RESTART", why_code=why)
        self.lost(f"CAT failure ({why}): CAT stopped until restart")
        self.cat_stopped = True
        self.cat_drop()

    def tune(self, target, claim=None):
        """Set the target's frequency, its mode, its frequency again, and read both back. A dict
        for the sidecar. While a claim holds the radio, only that claim's tune (claim given) moves
        it: a schedule tune is deferred, and retried once the claim is released (retune_wanted)."""
        hz, mode = target.get("hz"), target.get("mode")
        held = self.claims.get(self.cat_radio())
        if claim is None and held is not None and hz is not None:
            why = f"the radio is claimed by a {services.shown(held['service'])} {held['kind']} claim (priority {held['priority']})"
            if self.sched_deferred is None:
                self.log("tune-deferred", kind=target["kind"], why_code="claimed")
            self.sched_deferred = why
            return {"set": False, "deferred": why, "claimed": True}
        if claim is None:
            self.sched_deferred = None
        if self.cat_stopped:
            return {"set": False, "why": "CAT stopped after CAT-DESYNC: restart to resume"}
        if hz is None:
            return {"set": False, "why": target.get("why") or "no park: the radio is left where it is"}
        unit = self.unit()
        if not unit and self.park is None:
            return {"set": False, "why": "park not read yet: nothing is set before it is"}
        if not unit and settable(self.park[0], DEFAULT_MODE):
            return {"set": False, "refused": "park cannot be set: nothing is ever tuned"}
        # A radio head is set and read back on every tune: its helpers have no read-only order, so
        # "already there" would take the controller's memory for the unit's dial.
        if not unit and self.tuned == (hz, mode):
            self.note_at(target, self.tuned[1])
            return {"set": False, "why": "already there", "readback_ok": True}
        why = settable(hz, mode)
        if why:
            self.log("tune-refused", kind=target["kind"], error=why)
            return {"set": False, "refused": why}
        # Alex: "Keep the guard". One question to gale-key; a deferred tune waits for the next
        # scheduled tune point (retune_wanted does not retry it). A radio head has no gale-key: its
        # guard is draws-setfreq's own, on the Pi (the transmit lock, exit 6, and the PTT line, exit 7).
        guard = None if unit else keyer_guard(self.conf.get("gale-key-socket") or "/run/gale-key/key.sock")
        if guard:
            if not (guard == GUARD_SILENT and (self.tune_result or {}).get("deferred") == GUARD_SILENT):  # logged once per silence
                self.log("tune-deferred", kind=target["kind"], why=guard)
            self.guard_retry_next = time.monotonic() + GUARD_RETRY_S
            return {"set": False, "deferred": guard}
        if not self.cat_open(time.monotonic()):
            return {"set": False, "why": "CAT port not open"}
        try:
            # The radio's tune order, from its data file, then a read back (radio_drivers,
            # Driver.tune). The FT-897D's is frequency, mode, frequency again: a set frequency onto
            # another band loads that band's stored mode (inference, 6a run 4), so the mode is set
            # after it, and a mode change between DIG and USB moves the dial when menu 038 is not
            # USER-U (2120 Hz on munin, 2026-11-23), so the frequency is set again after it. Either
            # order alone can read back wrong and end in CAT-DESYNC. docs/rx-scheduler.md, "Tune order".
            rb_hz, rb_mode = self.cat.tune(hz, mode)
        except CatError as e:
            self.tune_failures += 1
            self.log("tune", kind=target["kind"], ok=False, error=str(e), count=self.tune_failures)
            self.cat_drop()
            if self.tune_failures >= 2:
                self.desync("two consecutive tune failures")
            return {"set": False, "error": str(e)}
        except Refused as e:
            self.log("tune-refused", kind=target["kind"], error=str(e))
            return {"set": False, "refused": str(e)}
        freq_ok, mode_ok = rb_hz == hz, rb_mode == mode
        ok = freq_ok and mode_ok
        # Diagnostics without values: which field differed, and the driver's own (for the FT-897D,
        # whether bit 7 of the mode byte was set and how many acknowledgements came since open).
        diag = {"freq_ok": freq_ok, "mode_ok": mode_ok, **self.cat.diag()}
        self.log("tune", kind=target["kind"], ok=ok, **diag)
        if not ok:
            self.desync("readback mismatch")
            return {"set": True, "readback_ok": False, "at": utc_text(self.clock.now()), **diag}
        self.tune_failures = 0
        if getattr(self, "tuned", None) != (hz, mode):
            self.dial_changes = getattr(self, "dial_changes", 0) + 1
            self.tell_dial()
        self.tuned = (hz, mode)
        self.at = None
        self.note_at(target, rb_mode)
        return {"set": True, "readback_ok": True, "at": utc_text(self.clock.now()), **diag}

    def tell_dial(self):
        """DIAL-CHANGED to each ALE modem, 2G and RLSU, that does not know of the last change: at the tune,
        and from the loop when a modem's control connection comes up after it."""
        n = getattr(self, "dial_changes", 0)
        if not n or self.ale is None:
            return
        for proc in list(self.ale.modems.values()) or [self.ale.proc]:
            if proc is not None and proc.connected() and getattr(proc, "dial_told", 0) != n:
                proc.send("DIAL-CHANGED")
                proc.dial_told = n

    def note_at(self, target, mode):
        """Where the radio now is, by channel label and service, and the mode CAT read back, for
        status (never the dial). Only a read-back value comes here, never the requested mode."""
        src = {"net": "schedule", "park": "park", "cue": "scan cue"}.get(target.get("kind"), "claim")
        if self.at and (self.at["channel"], self.at["source"]) == (target.get("designator"), src):
            return
        self.at = {"channel": target.get("designator"), "service": target.get("service"),
                   "since": utc_text(self.clock.now()), "source": src, "mode": mode}

    def retune_wanted(self, target):
        """A tune that did not set the radio is tried again: one that failed, and one deferred by a
        claim once no claim holds the radio (send sequence, step 10). One deferred by gale-key's
        keyed guard waits for the next tune point."""
        r = self.tune_result or {}
        if r.get("deferred") == GUARD_SILENT:
            return (not self.claims and target.get("hz") is not None and not self.cat_stopped
                    and time.monotonic() >= self.guard_retry_next)
        if r.get("claimed"):
            return not self.claims and target.get("hz") is not None and not self.cat_stopped
        return (r.get("set") is False and "refused" not in r and "deferred" not in r and target.get("hz") is not None
                and not self.cat_stopped and self.park is not None and self.tuned is None)

    def poll_status(self, mono):
        if mono < self.status_next or self.cat is None or self.seg is None or not self.cat.offers_rx_status:
            return
        lock = getattr(self.cat, "cat_lock", None)
        if lock and not lock.acquire(blocking=False):
            return  # sampler owns this exchange, try again on the next pass
        self.status_next = mono + float(self.conf["rx-status-every-s"])
        try:
            b = self.cat.read_rx_status()
        except (CatError, Refused) as e:
            self.log("rx-status", ok=False, error=str(e))
            self.cat_drop()
            return
        finally:
            if lock:
                lock.release()
        self.seg.meta["rx_status"].append({"s": round(self.seg.frames / RATE, 1), "smeter": b & 0x0F,
                                           "squelch_open": not b >> 7})
        if getattr(self, "metadata", None):
            self.metadata.smeter(self.cat_radio(), b & 0x0F)  # this read, kept for a burst heard now

    # -- recording
    def rec_start(self, mono):
        if self.no_radio or self.rec is not None or mono < self.rec_next or self.paused:
            return
        try:
            argv = recorder_argv(self.conf["audio-card"], self.channels, self.conf.get("audio-source", ""))
        except Refused as e:
            self.log("arecord-start", ok=False, error=str(e))
            self.rec_fail(mono)
            return
        r, w = os.pipe()
        try:
            fcntl.fcntl(r, 1031, PIPE_BYTES)  # F_SETPIPE_SZ
        except OSError:
            pass
        try:
            self.rec = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=w, stderr=subprocess.PIPE)
        except OSError as e:
            os.close(r)
            os.close(w)
            self.log("arecord-start", ok=False, error=type(e).__name__)
            self.rec_fail(mono)
            return
        os.close(w)
        self.rec_fd = r
        os.set_blocking(r, False)
        os.set_blocking(self.rec.stderr.fileno(), False)
        self.buf = b""
        self.rec_frames = 0
        self.rtp_gaps.clear()
        self.log("arecord-start", ok=True)

    def rec_fail(self, mono):
        self.rec_next = mono + self.rec_backoff
        self.log("arecord-retry", backoff_s=self.rec_backoff)
        self.rec_backoff = min(self.rec_backoff * 2, 60.0)

    def rec_reap(self, mono, why):
        """Stop or reap arecord and close the segment."""
        p, self.rec = self.rec, None
        try:
            os.close(self.rec_fd)
        except OSError:
            pass
        code = p.poll()
        if code is None:
            p.terminate()
            try:
                code = p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
                code = p.wait()
        self.drain_stderr(p)
        self.log("arecord-ended", exit=code, why_code=why)
        if why == "exit":
            self.lost(f"audio capture ended (arecord exit {code})")
        elif why == "disk low":
            self.lost("disk below min-free-gb: recording paused")
        self.close_segment("arecord ended" if why == "exit" else why)
        if why == "exit":
            self.rec_fail(mono)

    def drain_stderr(self, p, final=True):
        try:
            data = p.stderr.read() or b""
        except (OSError, ValueError, TypeError):
            data = b""
        self.err_buf += data
        self.scan_stderr(final=final)

    def scan_stderr(self, final=False):
        lines = self.err_buf.split(b"\n")
        self.err_buf = b"" if final else lines.pop()
        for ln in lines:
            s = ln.decode("utf-8", "replace")
            if "overrun" in s.lower():
                m = re.search(r"([0-9]+(?:\.[0-9]+)?) ms", s)
                ms = float(m.group(1)) if m else None
                self.overruns += 1
                self.overrun_times.append(time.monotonic())
                self.log("overrun", ms=ms, count=self.overruns)
                exact = re.fullmatch(r"rtp overrun: .* at source frame (\d+), (\d+) frames", s)
                if exact:
                    start, count = map(int, exact.groups())
                    self.rtp_gaps.append((start, start + count, utc_text(self.clock.now())))
                    continue
                if self.seg is not None:
                    est = (self.seg.frames + self.pending_frames()) / RATE
                    self.seg.meta["overruns"].append({
                        "utc": utc_text(self.clock.now()), "s": round(est, 3), "ms": ms,
                        "window_s": [round(max(0.0, est - OVERRUN_SLACK_S), 3),
                                     round(est + OVERRUN_SLACK_S + (ms or 0) / 1000, 3)]})
                    self.seg.meta["overrun_count"] = len(self.seg.meta["overruns"])

    def pending_frames(self):
        """Audio arecord has written that this process has not yet: in the pipe and in self.buf."""
        n = len(self.buf)
        try:
            import array
            a = array.array("i", [0])
            fcntl.ioctl(self.rec_fd, termios.FIONREAD, a, True)
            n += a[0]
        except (OSError, TypeError, ValueError):
            pass
        return n // self.frame_bytes

    def health(self, mono):
        """Once an hour: overruns in the last hour, and the state of each part. No frequency."""
        if mono < self.health_next:
            return
        every = float(self.conf["health-every-s"])
        self.health_next = mono + every
        self.overrun_times = [t for t in self.overrun_times if mono - t <= 3600]
        try:
            gb = round(free_gb(self.buffer_root), 1)
        except OSError:
            gb = None
        self.log("health-hourly", overruns_1h=len(self.overrun_times), count=self.overruns,
                 recording=self.rec is not None and not self.paused, paused=self.paused,
                 cat=("stopped" if self.cat_stopped else "open" if self.cat is not None else "closed"),
                 queue=len(self.decode_q), free_gb=gb)

    def write_error(self, mono, e):
        """A recording write failed (a full disk, an I/O error): pause, never crash."""
        self.log("RECORDER-WRITE-ERROR-PAUSED", error=errno_name(e))
        self.lost(f"recording write failed ({errno_name(e)}): recording paused")
        self.paused = True
        self.disk_next = mono + float(self.conf["disk-check-s"])
        if self.rec is not None:
            self.rec_reap(mono, "write error")
        else:
            self.close_segment("write error")

    # -- the store and the buffer
    def child_argv(self, *cmd):
        return [sys.executable, "-I", SELF, "--private", self.pdir] + (["--test-fakes"] if FAKES else []) + list(cmd)

    def start_probe(self, mono):
        """The store probe in a child (store-probe): its answer through a private file. The loop
        never touches the store itself: not its mount, its folders or its files."""
        out = os.path.join(self.pdir, ".store-probe.json")
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            p = subprocess.Popen(background_argv(self.child_argv("store-probe")), stdin=subprocess.DEVNULL,
                                 stdout=fd, stderr=subprocess.DEVNULL, preexec_fn=background_preexec)
        finally:
            os.close(fd)
        self.probe = (p, out, mono)

    def probe_now(self):
        """At start: one probe, waited for up to PROBE_TIMEOUT_S."""
        self.start_probe(time.monotonic())
        try:
            self.probe[0].wait(PROBE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        self.poll_probe(time.monotonic(), timeout=0.0)

    def reap(self):
        """Reap every child gale-rx sent TERM (probes, a mover, event writers) once it ends: no
        zombie is left. A probe still running counts as stuck (Popen.poll)."""
        self.stuck = [p for p in self.stuck if p.poll() is None]
        live = []
        for p, t0 in self.event_writers:
            if p.poll() is not None:
                continue
            if time.monotonic() - t0 > EVENT_WRITER_S:
                p.terminate()
                self.stuck.append(p)
                self.log("rx-event-not-written", why="the event writer did not end in time")
                continue
            live.append((p, t0))
        self.event_writers = live
        if self.recorded_evidence and not self.event_writers:
            self.emit_live(**self.recorded_evidence.popleft())

    def stuck_probe(self):
        return any(" store-probe" in " ".join(map(str, p.args)) for p in self.stuck if p.poll() is None)

    def poll_probe(self, mono, timeout=PROBE_TIMEOUT_S):
        """Read a finished probe's answer; a probe past timeout is sent TERM, kept to be reaped,
        and the store counts as not answering."""
        if self.probe is None:
            return
        p, out, t0 = self.probe
        if p.poll() is None:
            if mono - t0 < timeout:
                return
            p.terminate()
            self.stuck.append(p)
            self.probe = None
            self.set_store({"ok": False, "why": "store not answering: the probe did not end in time"})
            return
        self.probe = None
        try:
            with open(out, encoding="utf-8") as f:
                st = json.load(f)
            if not isinstance(st, dict) or "ok" not in st:
                raise ValueError
        except (OSError, ValueError):
            st = {"ok": False, "why": "the store probe gave no answer"}
        self.set_store(st)

    def set_store(self, st):
        """The probe's answer. A store found unusable while the mover runs stops the mover (TERM:
        it is safe at any point, since nothing in the buffer is unlinked before its set is
        verified on the store)."""
        self.store = st
        key = (bool(st.get("ok")), st.get("why"))
        if key != self.store_logged:
            self.store_logged = key
            if st.get("ok"):
                self.log("store-usable", free_gb=st.get("free_gb"))
            else:
                self.log("STORE-UNUSABLE", why=f"{st.get('why')}: recordings wait in the buffer")
        if not st.get("ok") and self.mover is not None and self.mover.poll() is None:
            self.mover.terminate()
            if self.mover_paused:
                self.mover_signal(signal.SIGCONT)  # a stopped mover takes its TERM only once it runs
            self.stuck.append(self.mover)
            self.mover = None
            self.mover_reset()
            self.log("buffer-flush-stopped", why="the store is not usable: the mover was stopped")

    def store_ok(self):
        return bool(self.store.get("ok"))

    # -- the mover's hold: never while a frame is ordered or keyed (MOVER_HOLD_MAX_S)
    def mover_reset(self):
        """A mover run's hold state, cleared when the run ends or is stopped."""
        self.mover_due = False  # a run is due and held back, not started
        self.mover_paused = False  # the running mover is stopped (SIGSTOP)
        self.mover_held_s = 0.0  # what this run was held so far, its deferred start and its pauses
        self.mover_hold_since = None  # when the hold under way began (monotonic), or None
        self.mover_unbound = False  # this run reached MOVER_HOLD_MAX_S: it is held no more

    def frame_busy(self):
        """True while a frame is ordered or keyed on any radio: a claim is keyed (key_on, from the order to the key's
        end) or holds an ARQ frame for the PTT owner (arq_held)."""
        return any(c.get("keyed") or c.get("arq_held") is not None for c in getattr(self, "claims", {}).values())

    def mover_signal(self, sig):
        try:
            self.mover.send_signal(sig)
            return True
        except (OSError, ValueError):
            return False

    def mover_hold(self, mono=None):
        """Each pass, and at once when a frame is ordered (key_on): while a frame is ordered or keyed, a running mover
        is stopped and a due one waits; once it is over, the mover is continued (or the due one may start). A run held
        MOVER_HOLD_MAX_S in all goes on unheld to its end (logged)."""
        mono = time.monotonic() if mono is None else mono
        running = self.mover is not None and self.mover.poll() is None
        hold = self.frame_busy() and not self.mover_unbound and (running or self.mover_due)
        if hold:
            if self.mover_hold_since is None:
                self.mover_hold_since = mono
            if self.mover_held_s + (mono - self.mover_hold_since) > MOVER_HOLD_MAX_S:
                self.mover_unbound = True
                hold = False
                self.log("buffer-flush-hold-bound", held_s=round(self.mover_held_s + mono - self.mover_hold_since, 1),
                         why=f"held {MOVER_HOLD_MAX_S:g} s for keys: the run goes on to its end")
            elif running and not self.mover_paused and self.mover_signal(signal.SIGSTOP):
                self.mover_paused = True
                self.log("buffer-flush-paused", why="a frame is ordered or keyed")
        if not hold:
            if self.mover_hold_since is not None:
                self.mover_held_s += mono - self.mover_hold_since
                self.mover_hold_since = None
            if self.mover_paused:
                self.mover_paused = False
                if running and self.mover_signal(signal.SIGCONT):
                    self.log("buffer-flush-resumed", held_s=round(self.mover_held_s, 1))
        return hold

    def buffer_files(self):
        try:
            return any(DAY_RE.match(d) and os.listdir(os.path.join(self.buffer_root, d))
                       for d in os.listdir(self.buffer_root))
        except OSError:
            return False

    def poll_store(self, mono):
        """Every store-check-s: a store probe (a child, PROBE_TIMEOUT_S at most), also while the
        mover runs. When the store is usable and the buffer holds recordings, the mover
        (flush-buffer) runs at nice 19 and I/O class idle, in its own user unit (mover-unit) or else
        as gale-rx's child (the fallbacks are below). It takes only sets that are
        closed, decoded and settled; the open recording, the queued ones and the one in decode
        stay, and it publishes each moved set's listing from the store copy."""
        self.reap()
        self.poll_probe(mono)
        if self.mover is not None and self.mover.poll() is not None:
            self.log("buffer-flush-ended", exit=self.mover.returncode,
                     **({"held_s": round(self.mover_held_s, 1)} if self.mover_held_s else {}))
            if self.mover_in_unit and self.mover.returncode and getattr(self.mover, "worker_pid", 0) is None \
                    and not background_units():
                # systemd-run failed before the worker reported (no user manager, say): back off.
                self.mover_unit_wait = mono + UNIT_RETRY_S
                self.log("mover-unit-failed", exit=self.mover.returncode, retry_s=UNIT_RETRY_S)
            self.mover = None
            self.mover_reset()
        held = self.mover_hold(mono)
        if mono >= self.store_next:
            self.store_next = mono + float(self.conf["store-check-s"])
            if self.probe is None and not self.stuck_probe():
                self.start_probe(mono)
            if self.store_ok() and self.mover is None and self.buffer_files():
                self.mover_due = True
                held = self.mover_hold(mono)
                if held:
                    self.log("buffer-flush-deferred", why="a frame is ordered or keyed")
        if not self.mover_due or held or self.mover is not None:
            return
        if not self.store_ok():
            self.mover_reset()  # the store went while the run waited: the next check finds it again
            return
        self.mover_due = False
        keep = [p for _, p in self.decode_q]
        if self.decoding:
            keep.append(self.decoding[1])
        if self.seg is not None:
            keep.append(self.seg.path)
        argv = self.child_argv("flush-buffer", *[a for p in keep for a in ("--keep", p)])
        # The mover unit is the default (mover-unit = yes, issue #14): the station units (GALE_RX_BACKGROUND_UNITS)
        # never run it otherwise and defer without systemd-run; elsewhere it falls back to gale-rx's child.
        want_unit = background_units() or self.conf.get("mover-unit", DEFAULTS["mover-unit"]) == "yes"
        sr = systemd_bin("systemd-run") if want_unit else None
        if background_units():
            if not sr:
                self.log("buffer-flush-deferred", why="no systemd-run")
                return
        elif want_unit:
            if not sr:
                self.log("mover-unit-unavailable", why="no systemd-run: the mover runs as gale-rx's child")
            elif mono < self.mover_unit_wait:
                sr = None
                self.log("mover-unit-unavailable", why="the mover unit failed: the mover runs as gale-rx's child",
                         retry_in_s=round(self.mover_unit_wait - mono))
        self.mover_in_unit = bool(sr)
        if sr:
            try:
                self.mover = FlushProcess(mover_unit_argv(sr, argv, self.unit_env()), stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                          account=self.account_mover_cpu)
            except OSError as e:
                self.mover = None
                if not background_units():
                    self.mover_unit_wait = mono + UNIT_RETRY_S  # the next run goes as a child
                self.log("buffer-flush-deferred", why=type(e).__name__)
                return
        else:
            self.mover = FlushProcess(background_argv(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, preexec_fn=background_preexec,
                                      account=self.account_mover_cpu)
        self.log("buffer-flush-start", count=len(keep), unit=self.mover_in_unit)

    # -- live events: follow and lost (src live), written by a child (emit-event), so the loop
    # never waits on the store the event log is on
    def live_stream(self, target):
        return stream_of(self.conf, target.get("kind"), target.get("plan"), target.get("index"))

    def emit_live(self, **ev):
        if self.conf.get("events", "yes") != "yes":
            return
        argv = self.child_argv("emit-event", "--store-usable", "1" if self.store_ok() else "0",
                               "--json", json.dumps(dict(ev, t=rx_events.utc_ms() if rx_events else None)))
        try:
            p = subprocess.Popen(background_argv(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, preexec_fn=background_preexec)
            self.event_writers.append((p, time.monotonic()))
        except OSError as e:
            self.log("rx-event-not-written", error=type(e).__name__)

    def open_control(self):
        """The control socket: a Unix stream socket, mode 0600, in a directory of this user's
        (on Gangleri /run/gale-rx, RuntimeDirectory=gale-rx, 0700). A stale socket file is
        replaced; anything else at the path is left and the socket is not opened."""
        path = self.conf.get("control-socket", "")
        if not path:
            return
        try:
            if os.path.lexists(path):
                if not stat.S_ISSOCK(os.lstat(path).st_mode):
                    self.log("control-socket", ok=False, why="the path is not a socket: left as it is")
                    return
                os.unlink(path)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                srv.bind(path)
            finally:
                os.umask(old)
            os.chmod(path, 0o600)
            srv.listen(4)
            srv.setblocking(False)
            self.control = srv
            self.log("control-socket", ok=True)
        except OSError as e:
            self.log("control-socket", ok=False, error=type(e).__name__)

    def serve_control(self):
        """One request per connection, newline-terminated JSON (docs/station-controller.md). Read and
        answered in this loop at once, except a request gale-key must answer (prepare, grant,
        revoke): that connection is handed to a thread that asks gale-key and replies, because
        gale-key serves one request at a time and may be keying. No CAT write happens off this loop."""
        try:
            conn, _ = self.control.accept()
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return
        try:
            conn.settimeout(0.3)
            buf = b""
            while b"\n" not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            try:
                req = json.loads(buf.split(b"\n", 1)[0])
            except ValueError:
                req = None
            out = self.control_answer(req, conn)
        except OSError:
            conn.close()
            return
        if isinstance(out, tuple) and out[0] == "thread":  # asks the scanner: answered by a thread
            threading.Thread(target=self.reply_from, args=(conn, out[1]), daemon=True).start()
            return
        if isinstance(out, tuple) and out[0] == "step":  # a step's order to gale-key: a thread asks and answers
            threading.Thread(target=self.step_relay, args=(conn,) + out[1:], daemon=True).start()
            return
        if isinstance(out, tuple) and out[0] == "later":  # answered by this loop once out[1]() says
            self.later.append((conn, out[1], time.monotonic() + out[2], out[3]))
            return
        if isinstance(out, tuple):  # ("ask", gale-key request, timeout, post): answered by a thread
            threading.Thread(target=self.relay, args=(conn,) + out[1:], daemon=True).start()
            return
        self.reply(conn, out, 0.3)

    def poll_later(self, mono):
        """Answer each request held for a condition (a tune waiting for the tuner): once its check
        gives the reply, or with the refusal when its time runs out."""
        keep = []
        for conn, check, until, late in self.later:
            out = check()
            if out is None and mono < until:
                keep.append((conn, check, until, late))
                continue
            self.reply(conn, out if out is not None else {"ok": False, "reason": late}, 0.3)
        self.later = keep

    def tuner_busy(self):
        """True while the tuner is still being told a channel (the tuner-channel child runs, or one
        is pending): the tuner moves its relays only with RF off, so nothing keys meanwhile."""
        self.poll_tuner()
        return self.tuner_child is not None or self.tuner_pending is not None

    @staticmethod
    def reply(conn, out, timeout):
        try:
            conn.settimeout(timeout)
            conn.sendall(json.dumps(out).encode() + b"\n")
        except OSError:
            pass
        finally:
            conn.close()

    def reply_from(self, conn, fn):
        """In a thread: run fn (an order to the scanner) and answer the caller. Touches no CAT."""
        try:
            out = fn()
        except Exception as e:  # noqa: BLE001  a scanner order that fails is a refusal, never a dead thread
            out = {"ok": False, "reason": f"the order failed ({type(e).__name__})"}
        self.reply(conn, out, 2.0)

    def gk_socket(self):
        return self.conf.get("gale-key-socket") or "/run/gale-key/key.sock"

    def relay(self, conn, req, timeout, post):
        """In a thread: ask gale-key, then answer the caller with gale-key's reply. Touches no CAT."""
        sent, rep, why = ask_socket(self.gk_socket(), req, timeout)
        if rep is None:
            rep = {"ok": False, "reason": f"gale-key did not answer ({why})"}
        elif post is not None:
            post(rep)
        self.reply(conn, rep, 2.0)

    def ask_thread(self, tag, ident, req, timeout):
        """In a thread: one order to gale-key; the result is picked up by poll_controller."""
        if tag == "grants":
            ident = time.monotonic()  # when this status was requested, including the startup poll
        if req.get("cmd") != "key":
            sent, rep, why = ask_socket(self.gk_socket(), req, timeout)
            with self.lock:
                self.done.append((tag, ident, sent, rep, why))
            return
        tuner = TunerKey(self, req.get("service"), req.get("channel"))
        try:
            refusal = self.emcon_ended_why(tag, req) or tuner.before()
            expired = None
            if refusal is None and tag == "key" and tuner.fitted:  # the TTL again: the tuner took time
                ttd = (self.sends.get(ident) or {}).get("ttd")
                if ttd is not None and time.monotonic() >= ttd:
                    expired = "the time to live ran out before the key: not keyed"
            if refusal is None and expired is None:
                refusal = tuner.stopped() or self.emcon_ended_why(tag, req)  # EMCON during the tuner's wait
            if refusal or expired:
                sent, rep, why = True, key_refused(refusal or expired), None
                if expired:
                    rep["ttl"] = True
            else:
                tuner.ordering(req.get("claim"), ident if tag in ("key", "arq") else None)
                sent, rep, why = ask_socket(self.gk_socket(), req, timeout)
            with self.lock:
                self.done.append((tag, ident, sent, rep, why))
        finally:
            tuner.after()

    def control_answer(self, req, conn=None):
        if not isinstance(req, dict):
            return {"ok": False, "reason": "a request is one JSON object on one line", "error": "unknown request"}
        if self.no_radio and req.get("cmd") not in NO_RADIO_REQUESTS:
            why = f"{NO_RADIO_WHY}: nothing keys, tunes or transmits"
            return {"ok": False, "reason": why, "error": why}
        handlers = {"radio": self.req_radio, "rx_status": self.req_rx_status, "eeprom_read": self.req_eeprom_read,
                    "frontend": self.req_frontend, "tx_read": self.req_tx_read,
                    "status": self.req_status, "cpu_activity": self.req_cpu_activity, "claim": self.req_claim,
                    "release": self.req_release, "tune": self.req_tune, "prepare": self.req_prepare,
                    "grant": self.req_keyer, "revoke": self.req_keyer,
                    "channels": self.req_channels, "channels_reload": self.req_channels_reload, "steps": self.req_steps,
                    "ale_lqa_channel": self.req_ale_lqa_channel,
                    "step_prepare": self.req_step_prepare, "step": self.req_step, "step_cancel": self.req_step_cancel}
        if req.get("cmd") == "voice_audio":
            why = self.step_peer_refusal(conn, "voice audio requests")
            return {"ok": False, "reason": why} if why else self.req_voice_audio(req)
        if req.get("cmd") == "audio":
            if self.audio is None:
                return {"ok": False, "reason": "tools/audio_setup.py is not installed", "error": "unknown request"}
            return ("thread", self.audio.status)
        if req.get("cmd") == "audio_set":
            why = self.step_peer_refusal(conn, "audio level changes")
            if why:
                return {"ok": False, "reason": why}
            if self.audio is None:
                return {"ok": False, "reason": "tools/audio_setup.py is not installed", "error": "unknown request"}
            return ("thread", lambda: self.audio.set(req))
        if req.get("cmd") == "sis_payload_mode":
            why = self.step_peer_refusal(conn, "payload mode metadata")
            return {"ok": False, "reason": why} if why else self.req_sis_payload_mode(req, conn)
        if req.get("cmd") in STEP_ORDERS:
            why = self.step_peer_refusal(conn)
            if why:
                return {"ok": False, "reason": why}
        if self.scan is not None:
            for c in ("scan_status", "scan_hold", "scan_release", "scan_record", "scan_trim", "scan_identity"):
                handlers[c] = self.req_scan
        handlers["services_on"] = self.req_services_on
        handlers["arq_tx_mode"] = self.req_arq_tx_mode
        handlers["payload_test_park"] = self.req_payload_test_park
        handlers["arq_test_drop"] = self.req_arq_test_drop
        if FAKES:  # the T1 stand only: a burst of D_PDUs heard on the air, as a third station would send it
            handlers["arq_air_inject"] = self.req_arq_air_inject
            handlers["arq_test_hold"] = self.req_arq_test_hold
        h = handlers.get(req.get("cmd"))
        if h is None:
            return {"ok": False, "reason": "unknown request", "error": "unknown request"}
        try:
            return h(req)
        except Refused as e:
            return {"ok": False, "reason": str(e)}

    # -- the station controller: tables, radios, channels
    def owner_uid(self):
        """Who must own the service and radio tables: root; under --test-fakes, the test's own uid. A dev
        host sets GREYBEARD_SERVICES_UNLOCKED=1 (as it runs the core with --services-unlocked) and the
        running user's own uid stands for root (tools/services.py trusted_uid)."""
        return table_owner_uid()

    def load_tables(self):
        """The service tables and the radio table, once, at start (docs/services.md, the loader's
        rule 1): a change is taken at the next restart."""
        if services is None:
            self.tables = {}
            self.log("SERVICE-LOADER-MISSING", why="tools/services.py is not installed: no channel is tuned")
        else:
            self.tables = services.load_all(self.conf.get("services-dir") or None, owner_uid=self.owner_uid(),
                                            caller="gale-rx", quiet=True)
            for name, why in services.refused():
                self.log("SERVICE-TABLE-REFUSED", file=name, why=why)
        self.log("service-tables", ok=bool(self.tables), count=len(self.tables))
        # A voice profile a table enables but this host cannot decode is named at start (issue #118); status
        # voice_decoders carries the same words and T2's voice-decoders check reads them.
        for profile in sorted({p for t in self.tables.values() for p in t.get("radio", {}).get("voice_modes", ())}):
            problem = gale_voice.decoder_problem(profile) if gale_voice else "voice decoder unavailable"
            if problem is not None:
                self.log("VOICE-DECODER-MISSING", error=f"{profile}: {problem}")
        # The channel table of record (tools/channels.py; docs/station-controller.md, "The channel
        # table"): with its directory there, it is the only channel list read, at start and on
        # channels_reload.
        cdir = self.channels_dir()
        if channels is not None and os.path.isdir(cdir):
            tables, refused = self.read_channel_record(cdir)
            for name, why in refused:
                self.log("CHANNEL-TABLE-REFUSED", file=name, why=why)
            self.put_channel_record(tables, refused, "start")
        try:
            if self.no_radio:  # a radio table left on this computer is not read
                self.radios, self.radios_why = {}, NO_RADIO_WHY
            else:
                self.radios, self.radios_why = load_radio_table(self.conf["radio-table"], self.owner_uid()), None
        except Refused as e:
            self.radios, self.radios_why = {}, f"the radio table is refused: {e}"
        global CAT_SPEC, CAT_UNIT
        CAT_SPEC = self.cat_spec()
        cat = self.cat_radio()
        CAT_UNIT = self.radios[cat] if self.unit() else None
        if CAT_UNIT is not None:  # before the 5066 node is started
            unit_node_max_tx(self.conf)
        for name in list(self.others):
            self.other_drop(name)
        self.others = {n: {"drv": None, "next": 0.0, "at": None, "stopped": False, "why": "not opened yet"}
                       for n, r in sorted(self.radios.items()) if r["driver"] == RADIO_DRIVER and n != cat}
        self.log("radio-table", ok=bool(self.radios), count=len(self.radios),
                 **({"why": self.radios_why} if self.radios_why else {}))

    # -- the channel table of record: the view and the reload (docs/station-controller.md, "The
    # view and the reload"). Nothing here writes the table; no reply or log line carries a dial.
    def channels_dir(self):
        return self.conf.get("channels-dir") or "/etc/greybeard-ale/channels"

    def read_channel_record(self, cdir):
        """({service: rows}, [(file, why), ...]) through the one loader, under its owner rules."""
        tables = channels.load_all(cdir, owner_uid=self.owner_uid())
        return tables, channels.refused()

    def put_channel_record(self, tables, refused, source):
        """Put a table of record in force: the controller's channel table, then the naming file.
        Runs in the loop (at start, or from channels_reload), so no tune sees half of it."""
        self.channel_tables = tables
        # A USB row has a USB dial and is worked in DIG; any other mode is never tuned.
        self.chans_record = {lab: [dict(r, mode=DEFAULT_MODE if r["mode"] == "USB" else None) for r in rows]
                             for lab, rows in channels.by_label(tables).items()}
        self.chans_meta = {"loaded_at": utc_text(self.clock.now()), "from": source,
                           "refused": [{"file": f, "why": w} for f, w in refused]}
        if source != "start":
            self.mode_stamp = None  # refresh_mode copies the new table into self.chans
            self.refresh_mode()
        self.write_names(tables, refused)

    def write_names(self, tables, refused):
        """The core's naming file (names-file), from the table in force; only when no channel file
        is refused, since a refused file would drop that service's names."""
        path = (self.conf.get("names-file") or "").strip()
        if not path:
            self.names_info, self.names_why = None, "names-file is not set"
            return
        if refused:
            self.names_why = "not written: a channel file is refused (the last one written is kept)"
            self.log("NAMES-FILE-NOT-WRITTEN", why="a channel file is refused")
            return
        if not tables:
            self.names_why = "not written: no channel table loads"
            self.log("NAMES-FILE-NOT-WRITTEN", why="no channel table loads")
            return
        text, n, left = channels.names_plan(tables)
        try:
            channels.write_private(os.path.expanduser(path), text)
        except OSError as e:
            self.names_why = f"not written: {e.strerror or type(e).__name__}"
            self.log("NAMES-FILE-NOT-WRITTEN", why=e.strerror or type(e).__name__)
            return
        self.names_info = {"written_at": utc_text(self.clock.now()), "rows": n, "left_out": left}
        self.names_why = ""
        self.log("names-file", rows=n, left_out=left)

    def channels_view(self):
        """The channels reply: the table of record in force by label, service and mode."""
        if self.chans_meta is None or self.channel_tables is None:
            why = ("tools/channels.py is not installed" if channels is None else
                   "no channel table of record (channels-dir): the core's plan is read for one release")
            return {"ok": True, "record": "none", "why": why, "count": 0, "channels": [], "refused": [],
                    "names_file": None, "names_why": why}
        rows = []
        for svc in sorted(self.channel_tables):
            for r in self.channel_tables[svc]:
                o = {"label": r["label"], "service": svc, "mode": r["mode"],
                     "tuned": r["mode"] == "USB" and svc in self.tables}
                for k in ("use", "ant_rx", "ant_tx", "ale_2g", "ale_3g"):
                    if k in r:
                        o[k] = r[k]
                rows.append(o)
        out = {"ok": True, "record": "table of record", "loaded_at": self.chans_meta["loaded_at"],
               "from": self.chans_meta["from"], "count": len(rows), "channels": rows,
               "refused": [dict(x) for x in self.chans_meta["refused"]], "names_file": self.names_info}
        if self.names_info is None:
            out["names_why"] = self.names_why
        return out

    def req_channels(self, req):
        """Network management, from the core: the table of record in force. Read only."""
        return self.channels_view()

    def req_channels_reload(self, req):
        """Network management, the operator's order through the core: read the table of record again,
        put it in force between tunes, rewrite the naming file, then build the scan set again in a
        thread. Refused whole, the table in force kept, on any refusal."""
        def refuse(why, **more):
            self.log("CHANNEL-TABLE-RELOAD-REFUSED", why=why)
            return dict({"ok": False, "reason": why}, **more)
        cdir = self.channels_dir()
        if channels is None or self.channel_tables is None or not os.path.isdir(cdir):
            return refuse("no channel table of record (channels-dir): nothing to reload")
        if self.claims or self.line or self.sends:
            return refuse("a claim is held or a send waits: reload when the radios are free")
        tables, refused = self.read_channel_record(cdir)
        if refused:
            for name, why in refused:
                self.log("CHANNEL-TABLE-REFUSED", file=name, why=why)
            return refuse("the reload is refused whole: a file is refused; the table in force is kept",
                          refused=[{"file": f, "why": w} for f, w in refused])
        if not any(tables.values()):
            return refuse("no channel loads: the table in force is kept")
        changed = channel_changes(self.channel_tables, tables)
        self.put_channel_record(tables, refused, "reload")
        self.log("channel-table", ok=True, source="reload", count=sum(len(v) for v in tables.values()),
                 added=len(changed["added"]), removed=len(changed["removed"]), changed=len(changed["changed"]))
        out = dict(self.channels_view(), changed=changed, scan=None)
        if self.scan is None or self.scan.radio() is None:
            return out
        run = self.scan.rebuild()

        def done():
            r = run()
            return dict(out, scan={"ok": r.get("ok", True) is not False, "plan": r.get("plan"),
                                   "scanned": r.get("scanned", []), "why": r.get("why") or r.get("reason") or ""})
        return ("thread", done)

    def service_table(self, req):
        """The table of the service a request names (service, or world for this release); Refused
        for a service with no table, as the loader says it."""
        if services is None:
            raise Refused("tools/services.py is not installed: no service has a table")
        try:
            return services.service_of(req, "gale-rx")
        except services.ServiceError as e:
            raise Refused(str(e))

    def radio_keyed(self, name):
        """True while a claim on the radio is keyed."""
        held = self.claims.get(name)
        return bool(held and held.get("keyed"))

    def cat_radio(self):
        """The radio table's name for the radio the receive schedule drives by CAT, or None."""
        return cat_radio_of(self.radios)

    def cat_spec(self):
        """The data file of the radio the receive schedule drives by CAT, or None (a radio head has none)."""
        name = self.cat_radio()
        return self.radios[name].get("spec") if name else None

    def unit(self):
        """True when the radio the controller drives and keys is a radio head (driver draws-unit)."""
        name = self.cat_radio()
        return bool(name) and self.radios[name]["driver"] == UNIT_DRIVER

    def unit_spool(self):
        """A radio head's bursts: the controller's own spool (0700), since no gale-key reads an outbox for it:
        unit-spool in gale-rx.conf (on Har, in the RAM outbox), else PRIVATE/unit-tx."""
        d = os.path.expanduser(self.conf.get("unit-spool") or "") or os.path.join(self.pdir, "unit-tx")
        ensure_private(d)
        return d

    # -- the other CAT radios: receivers under claims (docs/station-controller.md, "Radio drivers")
    def other_open(self, name, mono):
        """The driver of the other CAT radio `name`, opened on its port (cat-port.NAME in
        gale-rx.conf) and read once; None while it cannot be. Nothing is set until a claim tunes it."""
        o = self.others[name]
        if o["drv"] is not None:
            return o["drv"]
        if o["stopped"] or mono < o["next"]:
            return None
        o["next"] = mono + float(self.conf["cat-retry-s"])
        try:
            port = check_other_port(self.conf.get(f"cat-port.{name}") or "")
            o["drv"] = radio_drivers.open_driver(self.radios[name]["spec"], port)
            o["drv"].read()
            o["why"] = ""
            self.log("cat-open", radio=name, ok=True)
        except (CatError, Refused) as e:
            o["why"] = f"CAT is not open: {e}"
            self.log("cat-open", radio=name, ok=False, error=str(e))
            self.other_drop(name)
        return o["drv"]

    def other_drop(self, name):
        o = self.others[name]
        if o["drv"] is not None:
            o["drv"].close()
        o["drv"], o["at"] = None, None

    def other_tune(self, name, c, row):
        """Tune the other CAT radio `name` under claim c from the channel table, and read back. None
        when there, else the reason. A read back that differs stops CAT on that radio until a restart."""
        o = self.others[name]
        if o["stopped"]:
            return "CAT stopped after CAT-DESYNC: restart to resume"
        why = settable(row["dial_hz"], DEFAULT_MODE, self.radios[name]["spec"])
        if why:
            return f"the radio was not tuned: {why}"
        drv = self.other_open(name, time.monotonic())
        if drv is None:
            return o["why"] or "CAT is not open"
        try:
            rb_hz, rb_mode = drv.tune(row["dial_hz"], DEFAULT_MODE)
        except CatError as e:
            self.log("tune", radio=name, kind="claim", ok=False, error=str(e))
            self.other_drop(name)
            return f"the radio was not tuned: {e}"
        freq_ok, mode_ok = rb_hz == row["dial_hz"], rb_mode == DEFAULT_MODE
        self.log("tune", radio=name, kind="claim", ok=freq_ok and mode_ok, freq_ok=freq_ok, mode_ok=mode_ok,
                 **drv.diag())
        if not (freq_ok and mode_ok):
            self.log("CAT-DESYNC-CAT-STOPPED-UNTIL-RESTART", radio=name, why_code="readback mismatch")
            o["stopped"] = True
            self.other_drop(name)
            return "read back differs"
        o["at"] = {"channel": row["label"], "service": row["service"], "since": utc_text(self.clock.now()),
                   "source": "claim", "mode": rb_mode}
        c["moved"] = True
        return None

    def local_dir(self):
        return os.path.join(os.path.expanduser(self.host.get("station-dir") or "~/greybeard-ale"), "local")

    def systemctl_bin(self):
        """systemctl, as the decode unit's (a fake under --test-fakes): the scanner's restart (scan_driver)."""
        return systemd_bin("systemctl")

    def new_id(self, prefix):
        used = {c["claim"] for c in self.all_claims()} | set(self.sends) | self.dropped_builds
        while True:
            i = f"{prefix}-{os.urandom(2).hex()}"
            if i not in used:
                return i

    def all_claims(self):
        return list(self.claims.values()) + [e for e in self.line if "claim" in e]

    def claim_by_id(self, cid):
        return next((c for c in self.all_claims() if c["claim"] == cid), None) if cid else None

    def channel_of(self, svc, label):
        """(row, None), or (None, why): channel `label` of service svc in the channel table."""
        if not isinstance(label, str) or not label:
            return None, "a send names its channel"
        rows = self.chans.get(label, [])
        if not rows:
            return None, f"channel `{label}` is not in the channel table"
        mine = [r for r in rows if r["service"] == svc]
        if not mine:
            return None, f"channel `{label}` is a {services.shown(rows[0]['service']) or '(no service)'} channel, not {services.shown(svc)}"
        if len(mine) > 1:
            return None, f"channel `{label}` is in the channel table twice"
        return mine[0], None

    def pick_radio(self, row=None, receive=False):
        """(radio name, None) or (None, why). A request names no radio: the controller picks one that
        this program drives and whose range and modes hold the channel, and that transmits, or for a
        receive claim, that receives (a receive-only radio first, so the transmitter stays free)."""
        if not self.radios:
            return None, self.radios_why or "no radio table"
        for name, r in sorted(self.radios.items(), key=lambda kv: (kv[1]["transmit"], kv[0]) if receive else kv[0]):
            if r["driver"] not in DRIVEN or not (r["receive"] if receive else r["transmit"]):
                continue
            if row is not None and not (r["freq_range_hz"][0] <= row["dial_hz"] <= r["freq_range_hz"][1]
                                        and row["mode"] in r["modes"]):
                continue
            return name, None
        if receive:
            return None, "no radio on this station can receive " + ("that channel" if row is not None else "for a claim")
        return None, "no radio on this station can key " + ("that channel" if row is not None else "a send")

    def table_refusal(self, table, row, c, dial=None):
        """Send sequence, step 1: None when the service's table allows the key on this channel, else
        the reason, naming the rule. dial: the dial read back (step 5); else the channel's."""
        svc, label = table["service"], row["label"]
        if row["service"] != svc:
            return f"channel `{label}` is a {services.shown(row['service'])} channel, not {services.shown(svc)}"
        if row["mode"] != table["radio"]["default_mode"]:
            return f"refused: channel `{label}` is not in mode {table['radio']['default_mode']}, the {services.shown(svc)} mode"
        why = services.key_refusal(table, row["dial_hz"] if dial is None else dial, data=True,
                                   automatic=c["control"] == "automatic")
        if why:
            return f"refused: channel `{label}`: {why}"
        if c.get("standing") is not None and c["standing"] not in table["messages"]["automatic_modes"]:
            return f"refused: service {services.shown(svc)} allows no automatic mode {c['standing']}"
        return identity_refusal(table, self.local_dir())

    # -- the scanner's cue: a call to this station heard while scanning (MIL-STD-188-141B A.5.5.3.2;
    # docs/station-controller.md, "A call heard on the scanner")
    def cue_twce_s(self):
        """Twce, the wait for the calling cycle to end: 2 x own Ts (Table A-XV), Ts the scanner's cycle."""
        ts = self.scan.cycle_s() if self.scan is not None else None
        return 2.0 * (ts or CUE_TS_DEFAULT_S)

    def cue_hold_s(self):
        """The scanner's hold on a cue's channel, each time it is asked: claim-max-s and Twce, at most the scanner's
        cap. While the answer claim holds the link the hold is asked again at half of it (poll_cues)."""
        return min(scan_driver.MAX_SECONDS, float(self.conf["claim-max-s"]) + self.cue_twce_s())

    def cue_note(self, cue, result, why):
        e = {"channel": cue.get("label"), "service": cue.get("service"), "result": result, "why": why,
             "at": self.now_text()}
        # The cue's times (UTC to the ms): the first word heard (the scanner's sample time), the retune ordered
        # (the cue followed), and the tune finished (read back) on the cue's channel; for the ALE leg's MEASURED lines.
        for k in ("heard_at", "followed_at", "tuned_at"):
            if cue.get(k) is not None:
                e[k] = utc_ms_text(cue[k])
        self.cue_last.insert(0, e)
        del self.cue_last[CUE_LAST_MAX:]

    def cue_refusal(self, svc, row):
        """None when a cue on channel row of service svc may move the transceiver there, else why. It moves
        only a radio this controller keys directly or through gale-key, with no claim on it and nothing of ALE on the air,
        for a service whose answer is granted (ale) on a channel where the table allows that answer."""
        name = self.cat_radio()
        if name is None or (not self.unit() and self.radios[name].get("ptt") != "gale-key"):
            return "no transceiver of this station answers a call heard on the scanner"
        if self.claims.get(name) is not None:
            return "the transceiver is claimed"
        if self.ale is None or self.ale.proc is None:
            return "no ALE link control runs"
        if self.ale.frames or self.ale.links:
            return "an ALE handshake or link of this station is under way"
        table = self.tables.get(svc)
        if table is None:
            return f"no table for service {svc}"
        if ale_ctl.ANSWER_MODE not in self.grants.get(svc, ()):
            return f"no standing grant for {ale_ctl.ANSWER_MODE} in service {services.shown(svc)}: the station does not answer"
        if row is None:
            return f"the scanner's channel is not a channel of {services.shown(svc)} in the channel table"
        return self.ale.channel_refusal(row, "2g") or self.table_refusal(
            table, row, {"control": "automatic", "standing": ale_ctl.ANSWER_MODE})

    def cue_row(self, svc, khz):
        """The channel table's row of service svc at the scanner's dial (kHz), within 50 Hz, or None."""
        hz = khz * 1000.0
        rows = [r for rs in self.chans.values() for r in rs
                if r["service"] == svc and abs(r["dial_hz"] - hz) <= 50 and r["mode"] == DEFAULT_MODE]
        return rows[0] if len(rows) == 1 else None

    def poll_cues(self, mono):
        """The scanner's cues (scan_driver.take_cues): a fresh call to this station's first address word moves
        the transceiver to that channel (current_target) and holds the scanner there; its ALE link control
        reads the whole call and answers it under the ale grant. The cue ends when the link it led to ends,
        or after Twce with no answer claim; then the scanner is released and the schedule takes the radio back."""
        if self.scan is None:
            return
        name = self.cat_radio()
        for c in self.scan.take_cues():
            svc = c.get("service")
            if self.cue is not None and self.cue["service"] == svc and abs(self.cue["khz"] - c.get("khz", 0)) < 0.05:
                self.cue["until"] = max(self.cue["until"], mono + self.cue_twce_s())  # the same call, still on
                continue
            if self.cue is not None:
                continue  # one call at a time
            row = self.cue_row(svc, float(c.get("khz") or 0)) if isinstance(svc, str) else None
            why = self.cue_refusal(svc, row)
            cue = {"service": svc, "label": row["label"] if row else None}
            if why:
                self.log("scan-cue", ok=False, service=svc if isinstance(svc, str) else None, why=why[:200])
                self.cue_note(cue, "not followed", why)
                continue
            heard = c.get("unix") if isinstance(c.get("unix"), (int, float)) else None
            self.cue = dict(cue, dial_hz=row["dial_hz"], khz=float(c["khz"]), since=self.now_text(), since_mono=mono,
                            until=mono + self.cue_twce_s(), answered=False, heard_at=heard, followed_at=time.time(),
                            tuned_at=None)
            self.log("scan-cue", ok=True, service=svc, channel=row["label"])
            self.cue_note(self.cue, "followed", "")
            hold_s = self.cue_hold_s()
            self.cue["renew_at"] = mono + hold_s / 2
            self.cue_order({"cmd": "scan_hold", "channel": row["label"], "service": svc, "seconds": hold_s})
        if self.cue is None:
            return
        held = self.claims.get(name) if name else None
        if held is not None and held.get("owner") == "ale" and held.get("to"):
            self.cue["answered"] = True
            if mono >= self.cue.get("renew_at", 0.0):
                # The link the cue led to lives as long as 141B keeps it (ale_ctl.LINK_STATES): the scanner's hold on
                # its channel is asked again, so it never lapses under the link; it lapses on its own if this stops.
                hold_s = self.cue_hold_s()
                self.cue["renew_at"] = mono + hold_s / 2
                self.cue_order({"cmd": "scan_hold", "channel": self.cue["label"], "service": self.cue["service"],
                                "seconds": hold_s})
            return
        if held is not None:
            return  # a claim holds the radio: the cue waits for it
        if self.cue["answered"]:
            self.cue_end("the link ended")
        elif mono > self.cue["until"]:
            self.cue_end("no call to this station within Twce")

    def cue_end(self, why):
        cue, self.cue = self.cue, None
        self.log("scan-cue-ended", channel=cue["label"], why=why)
        self.cue_note(cue, "ended", why)
        self.cue_order({"cmd": "scan_release"})

    def cue_order(self, req):
        """An order to the scanner for the cue, from a thread: the loop never waits on the scanner."""
        try:
            fn = self.scan.handle(req)
        except scan_driver.Refused as e:
            self.log("scan-cue-order", ok=False, why=str(e)[:200])
            return
        if isinstance(fn, tuple) and fn[0] == "thread":
            def run():
                try:
                    out = fn[1]()
                except Exception as e:  # noqa: BLE001  a scanner order that fails is logged, never a dead thread
                    out = {"ok": False, "reason": type(e).__name__}
                if not out.get("ok", True):
                    self.log("scan-cue-order", ok=False, why=str(out.get("reason"))[:200])
            threading.Thread(target=run, daemon=True).start()

    def cue_view(self):
        c = self.cue
        return {"active": None if c is None else {"channel": c["label"], "service": c["service"], "since": c["since"],
                                                  "answered": c["answered"],
                                                  **{k: utc_ms_text(c[k]) for k in ("heard_at", "followed_at", "tuned_at")
                                                     if c.get(k) is not None}},
                "last": list(self.cue_last)}

    def send_channel(self, svc):
        """The channel the controller would key service svc's message on now [D.4.2.8.2]: the
        radio's current channel when it is a channel of svc, else svc's park_channel when that is
        a channel of svc; None with neither."""
        at = self.at or {}
        if at.get("service") == svc and self.channel_of(svc, at.get("channel"))[1] is None:
            return at["channel"]
        park = ((self.tables.get(svc) or {}).get("receive") or {}).get("park_channel")
        if park and self.channel_of(svc, park)[1] is None:
            return park
        return None

    def sha256_of(self, path):
        """The sha256 of a file, in hex, or None when it cannot be read (an ALE frame's WAV)."""
        try:
            return sha256_file(path)[0]
        except OSError:
            return None

    @staticmethod
    def order_timeout():
        return None  # key completion follows playback

    def now_text(self):
        return utc_text(self.clock.now())

    def keyer_order(self, s, c):
        """Step 6, gale-key's order for a SIS message: kind air, every send final, no y token. An
        operator send (SAP 13) is local control; an automatic one (SAP 14) is automatic control
        and names the standing mode it keys under. wav_sha256 is the sha256 of the WAV as it was
        built (build): gale-key keys those bytes or refuses. Raises BurstError with none to give."""
        digest = s.get("wav_sha256")
        if not isinstance(digest, str) or not SHA256_RE.match(digest):
            raise BurstError("the burst has no sha256: not ordered")
        o = {"cmd": "key", "kind": "air", "wav": s["wav"], "wav_sha256": digest, "service": s["c"]["service"],
             "channel": s["c"]["channel"], "control": s["c"]["control"], "final": True, "claim": c["claim"]}
        if s["c"]["standing"] is not None:
            o["standing"] = s["c"]["standing"]
        return o

    # -- the station controller: requests
    def req_radio(self, req):
        """For gale-key alone, at its gates (each prepare and key: the channel's label, service, dial
        and mode come from here) and again just before PTT: a fresh CAT read of the dial and mode,
        with the channel, service and claim the controller put the radio there for. The only reply
        with a dial. A radio head is keyed by its own helper, never by gale-key: refused."""
        if "rlsu_reply" in req:
            frame, claim = req["rlsu_reply"], req.get("claim")
            ready = listen = None
            if (self.ale is not None and isinstance(frame, str) and frame.isdecimal()
                    and isinstance(claim, str)):
                ready = self.ale.rlsu_ready(frame, claim)
                listen = self.ale.rlsu_listen(frame)  # what the traffic listen read, for gale-key's refusal
            busy = bool(ready) and self.ale.rlsu_busy(frame)  # the listen read occupied: CONTINUE, NO_TRAF_CHAN
            return {"ok": ready is not None, "ready": ready, "listen": listen, "busy": busy}
        if self.unit():
            why = "the radio is the 857Draws unit: it keys itself through draws-send, and no gale-key asks for it"
            return {"ok": False, "reason": why, "error": why}
        if self.cat is None or self.cat_stopped:
            why = "CAT is not open" + (" (stopped after CAT-DESYNC)" if self.cat_stopped else "")
            return {"ok": False, "reason": why, "error": why}
        try:
            hz, name = self.cat.read()
        except CatError as e:
            return {"ok": False, "reason": f"CAT read failed: {e}", "error": f"CAT read failed: {e}"}
        if name not in ("DIG", "USB", "LSB"):
            return {"ok": False, "reason": f"the radio is in {name}", "error": f"the radio is in {name}"}
        radio = self.cat_radio()
        held = self.claims.get(radio)
        at = self.at or {}
        claim = held["claim"] if held else None
        arq = getattr(self, "arq", None)
        if claim is not None and arq is not None and arq.held_cancelled(claim):
            # An ARQ frame gale-key holds under the claim was withdrawn, when its ALE link ended (issue #95) or for an
            # ALE frame on the link: no claim is named for it, so gale-key's check before PTT on refuses it. While it
            # is held the claim is keyed, so no other frame is ordered under it: an ALE frame waits for its answer.
            claim = None
        if getattr(self, "metadata", None):
            self.metadata.radio_report(claim)
        return {"ok": True, "dial_hz": int(hz), "mode": name, "radio": radio, "channel": at.get("channel"),
                "service": at.get("service"), "claim": claim}

    def req_rx_status(self, req):
        """Read only: a fresh Read RX Status (E7) of the radio the controller drives by CAT, for the
        LDG RF path protocol's S-meter reads (docs/ldg-tuner.md, "The RF path protocol"). It runs
        in this loop, as poll_status does, so it never meets another CAT exchange. It answers the S-meter
        (bits 3-0) and squelch_open (bit 7 clear), and the UTC of the read: never a dial. It keys,
        tunes and drops nothing: a failed read is answered as a refusal, and poll_status's next read
        handles the port as it always does."""
        def no(why):
            return {"ok": False, "reason": why, "error": why}
        if self.unit():
            return no("the radio is the 857Draws unit: it offers no S-meter read")
        if self.cat is None or self.cat_stopped:
            return no("CAT is not open" + (" (stopped after CAT-DESYNC)" if self.cat_stopped else ""))
        if not getattr(self.cat, "offers_rx_status", False):
            return no("the radio's CAT driver offers no S-meter read")
        try:
            b = self.cat.read_rx_status()
        except (CatError, Refused) as e:
            return no(f"CAT read failed: {e}")
        return {"ok": True, "radio": self.cat_radio(), "smeter": b & 0x0F, "squelch_open": not b >> 7,
                "at": utc_text(self.clock.now())}

    def req_eeprom_read(self, req):
        """Read only: Read EEPROM (BB) of the radio the controller drives by CAT, at each address in
        req["addrs"] (hex strings, even, 0004-1FFE, at most EEPROM_READ_MAX), for the front-end read
        of issue #116 (docs/yaesu-cat-undocumented.md, "The front end"). It runs in this loop, as
        rx_status does, so it never meets another CAT exchange. It answers each pair as hex: never a
        dial. It writes nothing to the EEPROM (BC is in no allow-list), keys, tunes and drops nothing;
        a failed read is answered as a refusal, and poll_status's next read handles the port."""
        def no(why):
            return {"ok": False, "reason": why, "error": why}
        addrs = req.get("addrs")
        if (not isinstance(addrs, list) or not 1 <= len(addrs) <= EEPROM_READ_MAX
                or not all(isinstance(a, str) and EEPROM_ADDR_RE.match(a) for a in addrs)):
            return no(f"addrs is a list of 1 to {EEPROM_READ_MAX} addresses, each four hex digits")
        try:
            want = [radio_drivers.check_eeprom_addr(int(a, 16)) for a in addrs]
        except Refused as e:
            return no(str(e))
        if self.unit():
            return no("the radio is the 857Draws unit: its EEPROM is read through rigctld on the unit "
                      "(tools/radio_frontend.py --draws-unit)")
        if self.cat is None or self.cat_stopped:
            return no("CAT is not open" + (" (stopped after CAT-DESYNC)" if self.cat_stopped else ""))
        if not getattr(self.cat, "offers_eeprom_read", False):
            return no("the radio's CAT driver offers no EEPROM read")
        out = []
        for a in want:
            try:
                b = self.cat.read_eeprom(a)
            except (CatError, Refused) as e:
                return no(f"CAT read failed at {a:04X}: {e}")
            out.append({"addr": f"{a:04X}", "bytes": b.hex().upper()})
        return {"ok": True, "radio": self.cat_radio(), "reads": out, "at": utc_text(self.clock.now())}

    def frontend_run(self, check=False):
        """The front-end set (issue #116, tools/frontend_set.py) on the radio the controller drives: read, set what
        differs by BC (only the front-end bits, the neighbour byte kept), read again. A dict, never a dial:
        {"ok": True, ...} or {"ok": False, "code": "read" | "refused" | "not-applied", "reason": ...}. It runs in
        this loop, so it never meets another CAT exchange, and not while a frame is ordered or keyed."""
        def no(code, why):
            return {"ok": False, "code": code, "reason": why, "error": why}
        if self.cat is None or self.cat_stopped:
            return no("read", "CAT is not open" + (" (stopped after CAT-DESYNC)" if self.cat_stopped else ""))
        if self.frame_busy():
            return no("refused", "a frame is ordered or keyed: the front end is not touched")
        if self.unit():
            rw = frontend_set.Unit(self.cat)
        elif getattr(self.cat, "offers_frontend_set", False):
            rw = frontend_set.Cat(self.cat)
        else:
            return no("refused", "the radio's CAT driver offers no front-end set (an FT-857 or FT-897 only)")
        try:
            res = frontend_set.apply(rw, check=check)
        except frontend_set.ReadFailed as e:
            return no("read", str(e))
        except Refused as e:
            return no("refused", str(e))
        except frontend_set.NotApplied as e:
            return no("not-applied", str(e))
        except (CatError, OSError) as e:
            return no("read", f"{type(e).__name__}: {e}")
        res["radio"] = self.cat_radio()
        res["at"] = utc_text(self.clock.now())
        return res

    def req_frontend(self, req):
        """Read, set and read again the radio's front end (IPO, ATT, NB, AGC on; issue #116, Alex 2026-12-03: "Read,
        and set by BC"). {"cmd":"frontend"} sets; {"cmd":"frontend","check":true} reads and says what it would write."""
        res = self.frontend_run(check=req.get("check") is True)
        if res.get("ok") and not req.get("check"):
            self.frontend_state = "set"
        if not res.get("ok"):
            self.log("frontend", ok=False, code=res.get("code"), error=res.get("reason"))
        elif res.get("written"):
            self.log("frontend", ok=True, written=[w["addr"] for w in res["written"]])
        return res

    def frontend_start(self, mono):
        """At start, once the radio's CAT is open: set the front end (issue #116). A failure is logged and tried again
        every FRONTEND_RETRY_S; it never stops the schedule, since the legs and --fresh/T2 read the answer and fail
        on it (exit 2 for a read that failed)."""
        if (self.cat is None or self.frontend_state == "set" or mono < self.frontend_next
                or self.conf.get("frontend-set") != "yes"):
            return
        self.frontend_next = mono + FRONTEND_RETRY_S
        res = self.req_frontend({})
        if res.get("ok"):
            self.alc.dig_start(frontend_set.Unit(self.cat) if self.unit() else frontend_set.Cat(self.cat))
        if not res.get("ok") and res.get("code") == "refused" and "offers no front-end set" in str(res.get("reason")):
            self.frontend_state = "set"  # a radio with no set: nothing to try again

    def req_tx_read(self, req):
        """Read only: one read each of opcode 10 (TX keyed state), F7 (TX status) and BD (TX metering)
        of the radio the controller drives by CAT, for the characterisation of issue #88
        (docs/yaesu-cat-undocumented.md, "Opcode 10 and BD on the FT-897D"). The FT-857 and FT-897
        only. It runs in this loop, as rx_status does, so it never meets another CAT exchange. It
        answers each reply as hex with its decode, and never a dial. It keys, tunes and drops
        nothing; a failed read is answered as a refusal, and poll_status's next read handles the port.
        BE is in no allow-list, BC only at the front end's addresses, and BD is a literal in tools/radio_drivers.py."""
        def no(why):
            return {"ok": False, "reason": why, "error": why}
        if self.unit():
            return no("the radio is the 857Draws unit: it offers no TX read")
        if self.cat is None or self.cat_stopped:
            return no("CAT is not open" + (" (stopped after CAT-DESYNC)" if self.cat_stopped else ""))
        if not getattr(self.cat, "offers_tx_meter", False):
            return no("the radio's CAT driver offers no TX read (an FT-857 or FT-897 only)")
        try:
            r = self.cat.read_tx_probe()
        except (CatError, Refused) as e:
            return no(f"CAT read failed: {e}")
        return {"ok": True, "radio": self.cat_radio(), **r, "at": utc_text(self.clock.now())}

    def req_scan(self, req):
        """The scanner's work (docs/station-controller.md, "The scanner"): scan_status at once, and
        the orders from a thread."""
        try:
            return self.scan.handle(req)
        except scan_driver.Refused as e:
            raise Refused(str(e)) from None

    def req_services_on(self, req):
        """The operator's list of services worked (docs/station-controller.md, "Services on and off"):
        the controller's own, whether or not a scanner is fitted. It keeps the list and the receive
        schedule follows it; with a scanner the rescan is ordered from a thread."""
        if self.scan is None:
            raise Refused("the list of services worked cannot be kept: tools/scan_driver.py is not installed")
        try:
            names, undo = self.scan.set_on(req)
        except scan_driver.Refused as e:
            raise Refused(str(e)) from None
        if self.scan.radio() is None:
            return {"ok": True, "on": names, "scanned": [], "radio": None, "plan": None,
                    "why": "no scanner is fitted to this station: the list is kept and the receive schedule follows it"}
        return ("thread", self.scan.rescan(names, undo))

    def claim_view(self, c):
        if c is None:
            return None
        view = {k: c.get(k) for k in ("claim", "owner", "service", "kind", "priority", "since", "keyed", "to")}
        if c.get("call"):
            view["call"] = c["call"]
        return view

    def account_mover_cpu(self, seconds):
        if seconds is None:
            # An unreadable total breaks continuity without affecting the mover.
            self.cpu_activity_instance = time.monotonic_ns()
            self.completed_mover_cpu_s = 0.0
        else:
            self.completed_mover_cpu_s += seconds

    def req_cpu_activity(self, req=None):
        active = []
        if self.unit_ale_t or self.frame_busy():
            active.append("send")
        if self.decoder is not None or self.decoder_unit is not None:
            active.append("batch_decode")
        if self.mover is not None and not self.mover_paused:
            active.append("recording_move")
        # Include an active mover and one terminating after a store loss.
        movers = [p for p in [self.mover, *self.stuck] if isinstance(p, FlushProcess)]
        running = [p for p in movers if p.poll() is None]
        live_cpu = [p.cpu_seconds() for p in running]
        mover_cpu = (None if None in live_cpu else self.completed_mover_cpu_s + sum(live_cpu))
        return {"ok": True, "instance": self.cpu_activity_instance,
                "counts": dict(self.cpu_activity_counts), "active": active,
                "tx": self.tx_state(),
                "mover_cpu_s": mover_cpu, "mover_pids": [p.worker_pid for p in running if p.worker_pid]}

    def tx_state(self):
        """cpu_activity's tx block, for a screen's TX indicator (read only, from memory): keyed, a key order is
        open (from the order to its end; not the PTT line itself); unknown, an order got no usable answer, so the
        transmitter's state is not known; orders, how many key orders were made since this start, so that a key
        that began and ended between two questions still shows."""
        held = self.__dict__
        unknown = bool(held.get("unit_halt")) or time.monotonic() < held.get("tx_unknown_until", 0.0)
        return {"keyed": bool(self.unit_ale_t or self.frame_busy()), "unknown": unknown,
                "orders": held.get("tx_orders", 0)}

    def req_status(self, req=None):
        """Where each radio is, by label and service; its claim; what waits and why; the last send."""
        radios = []
        for name, r in sorted(self.radios.items()):
            held = self.claims.get(name)
            if name == self.cat_radio():
                at = self.at or {}
                radios.append({"radio": name, "transmit": r["transmit"], "radioChannel": at.get("channel"),
                               "service": at.get("service"), "since": at.get("since"), "source": at.get("source"),
                               "radioMode": at.get("mode"), "radioKeyed": bool(held and held.get("keyed")), "claim": self.claim_view(held),
                               "schedule": {"service": (self.target or {}).get("service"),
                                            "deferred": self.sched_deferred is not None,
                                            "why": self.sched_deferred or ""}})
            elif name in self.others:
                o = self.others[name]
                at = o["at"] or {}
                why = ("CAT stopped after CAT-DESYNC: restart to resume" if o["stopped"]
                       else "" if o["drv"] is not None else o["why"])
                radios.append({"radio": name, "transmit": r["transmit"], "radioChannel": at.get("channel"),
                               "service": at.get("service"), "since": at.get("since"), "source": at.get("source"),
                               "radioMode": at.get("mode"), "radioKeyed": False, "claim": self.claim_view(held), "driver": r["driver"],
                               "why": why})
            else:
                why = f"driven by {r['driver']}"
                svcs = []
                if self.scan is not None and r["driver"] == scan_driver.SCAN_DRIVER:
                    svcs = self.scan.scanned()
                    why = f"driven by {r['driver']} under this controller: scan_status"
                radios.append({"radio": name, "transmit": r["transmit"], "radioChannel": None, "service": None,
                               "radioMode": None, "radioKeyed": False, "claim": None, "driver": r["driver"], "services": svcs,
                               "why": why})
        waiting = []
        for e in sorted(self.line, key=line_order):
            s = self.sends.get(e.get("send"))
            waiting.append({("send" if s else "claim"): s["send"] if s else e["claim"], "radio": e["radio"],
                            "service": e["service"], "channel": s["c"]["channel"] if s else e.get("channel"),
                            "priority": e["priority"], "why": e.get("why", "")})
        voice_profiles = {profile for table in self.tables.values()
                          for profile in table.get("radio", {}).get("voice_modes", ())}
        voice_decoders = {profile: gale_voice.decoder_problem(profile) if gale_voice else "voice decoder unavailable"
                          for profile in sorted(voice_profiles)}
        out = {"ok": True, "alc": self.alc.status(), "radios": radios, "waiting": waiting, "voice_decoders": voice_decoders,
               "send_channel": {svc: self.send_channel(svc) for svc in sorted(self.tables) if self.tables[svc]["transmit"]},
               "last": self.last, "services": sorted(self.tables), "heard": [dict(e) for e in self.heard],
               "sis": {"sockets": self.sis.services() if self.sis is not None else [],
                       "why": (self.sis.why or "") if self.sis is not None else self.sis_why},
               # ALE link control (D.4.2.8.1: who is linked; labels and LQA only, never a dial).
               "linked": [dict(e, arq=self.arq.view_linked(e) if getattr(self, "arq", None) is not None else False)
                          for e in (self.ale.linked_view() if self.ale is not None else [])],
               # The 5066 node's records only when asked ("arq": "history", the walk's reads): whole, they outgrow the
               # 64 KiB the core reads of a reply, and the core's own status read then sees no answer at all.
               "arq": self.arq.view(history=isinstance(req, dict) and req.get("arq") == "history")
               if getattr(self, "arq", None) is not None else {"running": False, "ready": False,
                                                                   "why": "tools/arq_ctl.py is not installed"},
               "ale": self.ale.view() if self.ale is not None else {"radio": None, "running": False, "service": None,
                                                                    "why": "tools/ale_ctl.py is not installed",
                                                                    "last": []}}
        with self.lock:
            out["grants"] = [{"service": service, "mode": mode}
                             for service, modes in sorted(self.grants.items()) for mode in sorted(modes)]
        # gale-key's own state, so that the core does not take this controller's answer for the keyer's. A station with
        # no radio, or with its transmitter on a Raspberry Pi, has no gale-key and no `keyer`.
        if not self.no_radio and not self.unit():
            out["keyer"] = self.keyer_seen or {"state": "not known", "ready": False, "why_not": []}
        try:
            with open(os.path.join(POWER_DIR, "public/status.json"), encoding="utf-8") as stream:
                out["power"] = json.load(stream)
        except (OSError, ValueError):
            out["power"] = {"state": "unknown", "source": "unknown"}
        out["scan_cue"] = self.cue_view()
        if self.tuner_owed is not None:
            out["tuner"] = dict(self.tuner_owed, why=TUNER_RX_ON_TX)
        if self.unit():
            out["unit_ssh"] = self.unit_ssh_view()
        if self.radios_why:
            out["why"] = self.radios_why
        if self.no_radio:
            out["no_radio"] = True
            out["connected"] = {"radio": False, "sound_card": False, "receiver": False}
            out["ale"]["why"] = out["arq"]["why"] = NO_RADIO_WHY
        return out

    def add_claim(self, radio, owner, svc, kind, priority, hold_s, caller, channel=None, to=None, send=None, sub=0):
        self.seq += 1
        c = {"claim": self.new_id("C"), "radio": radio, "owner": owner, "service": svc, "kind": kind,
             "priority": priority, "sub": sub, "hold_s": hold_s, "caller": caller, "channel": channel, "to": to,
             "send": send, "seq": self.seq, "granted": False, "since": None, "since_mono": None,
             "keyed": False, "moved": False, "why": ""}
        self.line.append(c)
        self.grant()
        return c

    def req_ale_lqa_channel(self, req):
        """Resolve an eligible label before the operator's ALE confirmation. Read only."""
        table = self.service_table(req)
        svc, peer = table["service"], req.get("to")
        if self.ale is None or not self.ale.lqa_max_age():
            raise Refused("LQA channel selection is not enabled")
        if ale_ctl.call_kind(peer) != "individual":
            raise Refused("LQA selection requires an individual address")
        why = self.ale.claim_refusal(svc, "operator", peer)
        if why:
            raise Refused(why)
        radio = self.ale.radio()[0]
        c = {"service": svc, "to": peer, "radio": radio, "kind": "operator"}
        ranked = self.ale.lqa_channel(c, table)
        label = ranked or self.send_channel(svc)
        row, why = self.channel_of(svc, label)
        if why is None and self.pick_radio(row)[0] != radio:
            why = "the ALE radio cannot key this channel"
        if why is None:
            why = self.table_refusal(table, row, self.ale.control(c))
        if why:
            raise Refused(why)
        return {"ok": True, "channel": label, "ranked": ranked is not None}

    def req_claim(self, req):
        """Link control (D.4.2.8.1): a claim on the radio at the service's priority."""
        table = self.service_table(req)
        svc = table["service"]
        kind = req.get("kind", "operator")
        if kind not in CLAIM_KINDS + (RECEIVE_KIND,):
            raise Refused("kind is operator, automatic or receive")
        if not table["transmit"] and kind != RECEIVE_KIND:
            raise Refused(f"{services.shown(svc)} does not transmit on this station")
        cap = float(self.conf["claim-max-s"])
        hold = req.get("hold_s", cap)
        if not _whole(hold) and not isinstance(hold, float) or isinstance(hold, bool) or not 1 <= hold <= cap:
            raise Refused(f"hold_s is 1 to claim-max-s ({cap:g})")
        row = None
        if req.get("channel") is not None:
            row, why = self.channel_of(svc, req["channel"])
            if why:
                raise Refused(why if "not in the" in why else f"channel `{req['channel']}` is not an {services.shown(svc)} channel")
        radio, why = self.pick_radio(row, receive=kind == RECEIVE_KIND)
        if why:
            raise Refused(why)
        generation = req.get("generation", "3g" if self.conf.get("ale-rlsu-addresses") else "2g")
        if "generation" in req and (not req.get("to") or self.ale is None or generation not in self.ale.generations()):
            raise Refused("generation must name a configured ALE modem (2g or 3g) for a link")
        call = None
        if "call" in req and not req.get("to"):
            raise Refused("call requires to")
        if req.get("to") is not None:  # a link to a station: ALE link control (docs/station-controller.md)
            why = "this controller has no ALE link control (tools/ale_ctl.py)" if self.ale is None else \
                self.ale.claim_refusal(svc, kind, req.get("to"))
            if why:
                raise Refused(why)
            address = ale_ctl.call_kind(req["to"])
            call = None if address == "individual" else address
            if call and "generation" not in req and self.ale.has_2g():
                generation = "2g"
            if "call" in req and (not call or req["call"] != call):
                raise Refused("call does not match the ALE address")
            if call and (generation != "2g" or "follow_on" in req or req.get("lqa_poll") or req.get("lqa_select")):
                raise Refused("collective calls require 2G without follow_on, lqa_poll or lqa_select")
            if row:
                why = self.ale.channel_refusal(row, generation)
                if why:
                    raise Refused(why)
            if kind == "operator" and (not self.ale.outbox() or "amd" in req or "confirmed" in req):
                if req.get("confirmed") is not True:
                    raise Refused("an operator confirmation is required for this ALE call")
        if "amd" in req:
            if (not req.get("to") or kind != "operator" or generation != "2g"
                    or req.get("lqa_poll") or req.get("follow_on") is not None):
                raise Refused("AMD requires an operator 2G call without polling or follow-on")
            # MIL-STD-188-141B A.5.7.2.3, Table A-XV: Expanded-64, at most 30 three-character words.
            if not isinstance(req["amd"], str) or not re.fullmatch(r"[ -_]{1,90}", req["amd"]):
                raise Refused("AMD requires 1 to 90 Expanded-64 characters (141B A.5.7.2.3)")
        follow_on_role = req.get("follow_on")
        if follow_on_role is not None:
            if (follow_on_role not in ("data", "voice") or not req.get("to") or
                    generation != "2g" or self.ale is None or not self.ale.aqc_enabled(svc)):
                raise Refused("follow_on requires an AQC ALE peer and a data or voice role")
            if kind == "automatic" and follow_on_role == "voice":
                raise Refused("automatic voice follow-on is unavailable")
        lqa_poll = req.get("lqa_poll", False)
        if type(lqa_poll) is not bool:
            raise Refused("lqa_poll is true or false")
        if lqa_poll and (kind != "operator" or not req.get("to") or
                         generation != "2g" or self.ale is None or not self.ale.lqa_poll_enabled()):
            raise Refused("an LQA poll requires an operator's ALE claim with polling enabled")
        owner = req.get("owner") if _text(req.get("owner")) else "core"
        c = self.add_claim(radio, owner[:32], svc, kind, table["priority"][PRIORITY_COLUMN[kind]], float(hold), True,
                           channel=row["label"] if row else None, to=req.get("to"))
        if req.get("to"):
            c["generation"] = generation
        if call:
            c["call"] = call
        if "amd" in req:
            c["amd"] = req["amd"]
        if follow_on_role is not None:
            c["follow_on_role"] = follow_on_role
        if lqa_poll:
            c["lqa_poll"] = True
        self.log("claim", kind=kind, ok=c["granted"])
        out = {"ok": True, "claim": c["claim"], "granted": c["granted"], "radio": radio,
               "linked": self.ale.claim_linked(c) if self.ale is not None else []}
        if not c["granted"]:
            mine = sorted((e for e in self.line if e["radio"] == radio), key=line_order)
            out.update(waiting=c["why"], position=mine.index(c) + 1)
        return out

    def req_release(self, req):
        c = self.claim_by_id(req.get("claim"))
        answered = (c and c.get("owner") == "ale" and c.get("ale") == "linked"
                    and self.ale is not None and self.ale.called_link(c, c.get("to")))
        if c is None or not (c["caller"] or answered):
            raise Refused(f"claim {req.get('claim')} is not held")
        if c.get("send"):
            c["release_pending"] = True
            return {"ok": True, "released": False, "why": "its send is under way: released when the send ends"}
        if c.get("to") and self.ale is not None and not self.ale.release(c, "released", break_first=True):
            return {"ok": True, "released": False, "why": "the link is being released (TWAS): the claim ends with it"}
        if c.get("to") and self.ale is not None:
            return {"ok": True, "released": True}
        self.release(c, "released")
        return {"ok": True, "released": True}

    def release(self, c, why):
        """The claim ends: the radio returns to the schedule (send sequence, steps 9 and 10). A claim with a key under
        way under it is not released yet: the release is kept (release_after_key) and made once the key is over
        (release_deferred), so nothing retunes the radio under a burst."""
        if c.get("keyed") and self.claims.get(c["radio"]) is c:
            if c.get("release_after_key") is None:
                c["release_after_key"], c["release_asked_mono"] = why, time.monotonic()
                self.log("claim-release-deferred", kind=c["kind"], why=f"a key under it is under way: {why}"[:200])
            return
        c.pop("release_after_key", None)
        if self.claims.get(c["radio"]) is c:
            del self.claims[c["radio"]]
            if c["radio"] == self.cat_radio() and (c.get("moved") or self.sched_deferred):
                self.target = None  # the loop tunes the schedule's current target, or the park
        elif c in self.line:
            self.line.remove(c)
        self.log("claim-released", kind=c["kind"], why=why)
        self.grant()

    def release_held_past(self, mono):
        """Each pass: a claim held past its hold_s is released, but a claim that holds an ALE link, whose lifetime is
        the link's (141B ends it: Twa, the end key, the peer's TWAS; or ale_ctl's liveness bound), a send's, and one
        under a key. A key the controller did not order (a root step's, under its own claim) is never cut: while
        gale-key's status says keyed, the claim stays, asked again each second."""
        for c in list(self.claims.values()):
            if self.ale is not None and self.ale.holds_link(c):
                continue
            if not c["keyed"] and not c.get("send") and mono - c["since_mono"] > c["hold_s"] \
                    and mono >= c.get("hold_check", 0.0):
                c["hold_check"] = mono + 1.0
                if keyer_guard(self.gk_socket()) == "tune deferred: keyed":
                    if not c.get("hold_logged"):
                        c["hold_logged"] = True
                        self.log("claim-held-keyed", kind=c["kind"], why="past hold_s, gale-key keyed")
                    continue
                self.release(c, "held past hold_s")

    def release_deferred(self, mono):
        """Each pass: a release kept while a key was under way is made once the key is over."""
        for c in list(self.claims.values()):
            why = c.get("release_after_key")
            if why is None:
                continue
            if not c.get("keyed"):
                self.release(c, why)

    def req_tune(self, req):
        """A local request (station tools, bench steps): move the radio under a claim."""
        c = self.claim_by_id(req.get("claim"))
        if c is None or not c["granted"] or not c["caller"]:  # never a send's own claim
            raise Refused("tune needs a claim")
        if c["keyed"] or c.get("send"):
            raise Refused(f"claim {c['claim']} is under a send: no tune")
        if c.get("to"):
            raise Refused(f"claim {c['claim']} holds an ALE link: nothing retunes the radio while it holds it")
        table = self.service_table(req)
        svc = table["service"]
        if c["service"] != svc:
            raise Refused(f"claim {c['claim']} is a {c['service']} claim, not {svc}")
        row, why = self.channel_of(svc, req.get("channel"))
        if why:
            raise Refused(why)
        if row["mode"] != DEFAULT_MODE:
            raise Refused(f"channel `{row['label']}` is not a USB channel (all digital traffic is USB)")
        if c["radio"] in self.others:
            why = self.other_tune(c["radio"], c, row)
            if why:
                raise Refused(why)
            return {"ok": True, "channel": row["label"], "service": svc}
        if self.cat is None or self.cat_stopped:
            raise Refused("CAT is not open")
        why = self.claim_tune(c, row)
        if why:
            raise Refused(why)
        done = {"ok": True, "channel": row["label"], "service": svc}
        if self.tuner_busy():  # a key may follow at once: answer only once the tuner has answered
            def tuned():
                busy = self.tuner_busy()
                if self.claims.get(c["radio"]) is not c:
                    return {"ok": False, "reason": "the claim ended while waiting for the tuner"}
                return None if busy else done
            return ("later", tuned, CORE_TIMEOUT_S + 5,
                    "the tuner did not answer: the radio is tuned, and nothing may key yet")
        return done

    def unit_dial_turned(self, row):
        """True unless a radio head's dial, read before the set, is the channel's in DIG: it may have been
        turned by hand. A read that fails counts as turned. Nothing here logs the dial."""
        if self.cat is None:
            return True
        try:
            got = self.cat.identify()
        except CatError:
            return True
        return (got["hz"], got["mode"]) != (row["dial_hz"], radio_head.DATA_MODE)

    def claim_tune(self, c, row):
        """Send sequence, steps 3 and 4: tune from the channel table under the claim (frequency, mode
        DIG, frequency again, read back), tell the tuner, then a fresh read: dial and mode must be
        the channel's. None when there, else the reason."""
        target = {"kind": "claim", "hz": row["dial_hz"], "mode": DEFAULT_MODE, "designator": row["label"],
                  "service": row["service"]}
        if self.unit() and self.unit_dial_turned(row):
            self.tuned = None  # the set below counts as a change
        r = self.tune(target, claim=c)
        if not r.get("readback_ok"):
            return "the radio was not tuned: " + str(r.get("refused") or r.get("deferred") or r.get("error")
                                                     or r.get("why") or "read back differs")
        c["moved"] = True
        self.tuner_follow(target, r)
        if self.cat is None:
            return "CAT is not open"
        try:
            hz, name = self.cat.read()
        except CatError as e:
            self.cat_drop()
            return f"read back failed: {e}"
        if hz != row["dial_hz"] or name != DEFAULT_MODE:
            self.tuned = None  # turned by hand: the next tune sets it again, as a change
            return "read back differs"
        return None

    def req_prepare(self, req):
        """A standing prepare (kind standing:MODE) goes to gale-key as it is: its token is what
        grant carries (network management). Every other prepare is retired with D11: the core
        sends on SIS."""
        kind = req.get("kind") or ""
        if isinstance(kind, str) and kind.startswith("standing:"):
            return self.req_keyer(dict(req, kind=kind))
        raise Refused("prepare is for a standing grant only (kind standing:MODE): messages go on SIS")

    def req_keyer(self, req):
        """Network management (grant, revoke) and a standing prepare: to gale-key unchanged, with
        service in place of world. The modes granted per service are kept from the replies."""
        fwd = dict(req)
        if "world" in fwd:
            w = fwd.pop("world")
            if fwd.setdefault("service", w) != w:
                raise Refused("request carries `service` and `world` with different values")
        if fwd.get("cmd") == "revoke" and fwd.get("mode") == "all":
            self.arq_emcon_next = 0.0  # the core's EMCON order revokes every grant: EMCON is asked at once
            for frame in list(self.unit_frames or ()):
                frame.wake.set()  # and for each frame of a radio head on its way
        if self.unit():
            return self.unit_keyer(fwd)
        return ("ask", fwd, None if fwd.get("cmd") == "key" else ORDER_TIMEOUT_S, self.note_grants if fwd.get("cmd") in ("grant", "revoke") else None)

    def note_keyer(self, rep):
        """gale-key's answer to the status poll (None: no answer), for status.keyer."""
        if not (isinstance(rep, dict) and rep.get("ok") is True and isinstance(rep.get("keyed"), bool)):
            self.keyer_seen = {"state": "not answering", "ready": False, "why_not": ["gale-key does not answer"]}
            return
        why = rep.get("why_not")
        self.keyer_seen = {"state": "answering", "ready": rep.get("ready") is True,
                           "why_not": [w for w in why if isinstance(w, str)] if isinstance(why, list) else []}

    def note_grants(self, rep, requested=None):
        """From a thread: a grant reply names the mode and service granted; a revoke reply (and
        gale-key's status) lists every grant left."""
        if not rep.get("ok"):
            return
        with self.lock:
            if requested is not None and requested <= self.grants_changed:
                return  # the snapshot may predate a local grant or revoke
            if isinstance(rep.get("grants"), list):
                g = {}
                for e in rep["grants"]:
                    if isinstance(e, dict) and isinstance(e.get("service"), str) and isinstance(e.get("mode"), str):
                        g.setdefault(e["service"], set()).add(e["mode"])
                self.grants = g
                if requested is None:  # local revoke reply
                    self.grants_changed = time.monotonic()
            elif isinstance(rep.get("service"), str) and isinstance(rep.get("mode"), str):
                self.grants.setdefault(rep["service"], set()).add(rep["mode"])
                self.grants_changed = time.monotonic()

    # -- the station controller: the steps on the screen (docs/station-controller.md, "Local requests:
    # the steps"): from the core's unit only, carried down to gale-key
    def step_peer_refusal(self, conn, request="steps"):
        """None when the peer is the core's unit, by the SIS sockets' own check; else why not."""
        lead = f"{request} come from the core's unit only: "
        if conn is None:
            return lead + "the peer cannot be read"
        if self.sis is None:
            return lead + (self.sis_why or "no SIS socket is open, so the core's control group is not known")
        if self.sis.cgroup is None:
            return lead + (self.sis.why or "the core's control group is not known yet")
        why = sis.peer_refusal(conn, self.sis.cgroup, proc_root())
        return lead + why if why else None

    def held_view(self):
        h = self.step
        c = self.claim_by_id(h["claim"]) if h else None
        if c is None:
            return None
        left = c["hold_s"] - (time.monotonic() - c["since_mono"]) if c.get("since_mono") is not None else c["hold_s"]
        return {"step": h["step"], "claim": c["claim"], "service": c["service"], "channel": c["channel"],
                "state": h["state"], "left_s": max(0, round(left))}

    @staticmethod
    def step_shape(step, rep):
        """A step's prepare reply, passed up as gale-key gives it, with the step, its question and the
        answer it wants beside it."""
        if isinstance(rep, dict):
            rep["step"] = step
            c = rep.get("confirm") if isinstance(rep.get("confirm"), dict) else {}
            if rep.get("ok") and "question" in c:
                rep["question"], rep["phrase"] = c["question"], c.get("phrase")
        return rep

    # -- a radio head's dummy-load step and its interlock, the Pi's tx-enabled file, in gale-key's
    # place (docs/station-controller.md, "Local requests: the steps", "The dummy-load interlock")
    def gate_unit(self):
        """The driver for the gate's orders: its own, so a CAT-DESYNC does not stop a void file's removal."""
        if self.gate_drv is None:
            self.gate_drv = self.unit_driver()
        return self.gate_drv

    def unit_hold(self):
        """The held-open connection's settings (radio_head.Hold) when draws-ssh-hold is yes, else None."""
        if self.conf.get("draws-ssh-hold") != "yes":
            return None
        return radio_head.Hold(radio_head.hold_path(os.environ.get("XDG_RUNTIME_DIR"), self.pdir),
                               int(self.conf.get("draws-ssh-persist") or radio_head.HOLD_PERSIST_S))

    def unit_driver(self):
        """A driver for the unit's orders. The tune's and the gate's drivers share the one master."""
        return radio_head.DrawsUnit(self.conf["draws-upstream-env"], setfreq=self.conf["draws-setfreq"],
                                    send_bin=self.conf["draws-send"], env=unit_test_env(), hold=self.unit_hold())

    def unit_ssh_view(self):
        """status.unit_ssh on a radio head: the held-open connection as the send driver last saw it."""
        drv = self.cat if isinstance(self.cat, radio_head.DrawsUnit) else self.gate_drv
        return (drv or self.unit_driver()).hold_view()

    def gate_order(self, op, text=None):
        """One order to the gate, from the loop or a thread: the file as read back is kept, or the
        error. Returns (Gate or None, error or None)."""
        try:
            g, err = self.gate_unit().gate(op, text), None
        except radio_head.GateError as e:
            g, err = None, str(e)
        with self.lock:
            self.gate = {"g": g, "err": err, "mono": time.monotonic()}
        return g, err

    def gate_sync(self, op, text=None):
        """One gate order from the loop or a key's thread, never beside another: a removal still
        running in its thread is waited for first (at most its own timeout), so it cannot remove a
        file written after it."""
        until = time.monotonic() + radio_head.GATE_TIMEOUT_S + 2
        while True:
            with self.lock:
                if not self.gate_busy:
                    self.gate_busy = True
                    break
            if time.monotonic() > until:
                return None, "the unit's gate is busy with another order: its state is not known"
            time.sleep(0.05)
        try:
            return self.gate_order(op, text)
        finally:
            with self.lock:
                self.gate_busy = False

    def unit_antenna(self, fresh=False):
        """(hash, None) for the antenna setup of the radio the controller drives, from the radio table
        and the channel table of record as they are now (radio_mode.current_antenna_hash), or (None,
        why). Read again at most every UNIT_ANTENNA_CACHE_S, and always when fresh."""
        mono = time.monotonic()
        c = getattr(self, "antenna_cache", None)
        if fresh or c is None or mono - c[0] >= UNIT_ANTENNA_CACHE_S:
            c = self.antenna_cache = (mono, radio_mode.current_antenna_hash(
                self.conf.get("radio-table") or DEFAULTS["radio-table"], self.channels_dir(), self.owner_uid(),
                radio=self.cat_radio()))
        return c[1]

    def gate_why(self, g=None, err=None, now=None):
        """None when the interlock holds, from the read given or the last one; else why not. now is
        not read: the interlock has no time limit."""
        if g is None and err is None:
            g, err = self.gate["g"], self.gate["err"]
        if err:
            return err
        return unit_interlock_why(g, self.cat_radio(), gate_host(), self.unit_antenna())

    def gate_thread(self, op, why):
        try:
            g, err = self.gate_order(op)
            if op == "remove":
                self.log("unit-gate-closed", ok=err is None and g is not None and g.kind == "absent",
                         why=why[:200], **({"error": err[:200]} if err else {}))
        finally:
            with self.lock:
                self.gate_busy = False

    def poll_gate(self, mono):
        """Each pass of the loop on a radio head: remove the Pi's file as soon as it no longer holds
        (a changed antenna setup, a file not believed, a file found at start), and read it again, every
        UNIT_GATE_FRESH_S while one is there and every UNIT_GATE_IDLE_S while none is. In a thread:
        the loop never waits on the Pi for this."""
        if not self.unit():
            return
        self.unit_grant_watch(mono)
        if self.gate_busy:
            return
        g, err, at = self.gate["g"], self.gate["err"], self.gate["mono"]
        op = why = None
        if g is not None and g.kind != "absent":
            why = self.gate_why(g, None)
            if why:
                op = "remove"
            elif mono - at >= UNIT_GATE_FRESH_S:
                op = "read"
        elif at is None or mono - at >= (UNIT_GATE_FRESH_S if err else UNIT_GATE_IDLE_S):
            op = "read"
        if op is None:
            return
        with self.lock:
            if self.gate_busy:  # a key's thread is reading it (unit_send_gates)
                return
            self.gate_busy = True
        threading.Thread(target=self.gate_thread, args=(op, why or ""), daemon=True).start()

    # -- a radio head's standing grant of ale (Alex, 2026-12-01; docs/station-controller.md, "The called
    # station's answer on a radio head"): the controller holds it, in memory only, in gale-key's place. The
    # operator's DUMMY LOAD attestation, read back from the Pi's marker, stands in for gale-key's PTT-confirmed
    # and on-air markers. There is no dummy-load sensor: the attestation is the operator's word.
    def unit_rtp_source(self):
        """A radio head's receive stream as rtp:GROUP:PORT[:IFACE], from the unit's rtp.env on this host
        (draws-rtp recv's file: RTP_DEST, RTP_PORT, RTP_IFACE); "" when it cannot be read or names no
        multicast group. The group stays on this host: nothing in the repo names it."""
        return rtp_env_source(os.path.expanduser(self.conf.get("draws-rtp-env") or ""))

    def unit_ale_refusal(self):
        """None when a radio head can answer ALE calls (the held-open connection is configured), else why."""
        return None if self.unit_hold() is not None else UNIT_ALE_UNHELD

    def unit_ale_gate(self, svc, seconds=None, read=True, attest=True, mode=ANSWER_MODE):
        """None when a standing mode may be granted on a radio head, or an answer frame of `seconds` keyed;
        else why not. The gates: the held-open path configured; the table transmits and lists the mode; EMCON
        off; no send halted; and, with attest (the grant), the operator's DUMMY
        LOAD attestation, read back from the Pi's marker (read, on the loop; else the last read). An answer
        frame passes attest False: it reads nothing back (Alex, 2026-12-01: "Drop the DUMMY LOAD Attestetion
        READBACK and see if that works. Its a gimic anyway")."""
        why = self.unit_ale_refusal()
        table = self.tables.get(svc)
        if why is None and table is None:
            why = f"no table for service {svc}"
        if why is None and not table["transmit"]:
            why = f"service {services.shown(svc)} only receives on this station"
        if why is None and mode not in table["messages"]["automatic_modes"]:
            why = f"service {services.shown(svc)} allows no {mode} sends (its table's automatic_modes)"
        if why is None and self.unit_halt:
            why = radio_head.HALTED_LATER
        if why is None and seconds is not None:
            why = self.unit_key_refusal(table, seconds)
        if why is None:
            why = self.emcon_refusal()
        if why is None and attest and self.conf.get("draws-dry-run") != "yes":
            gwhy = self.gate_why(*self.gate_sync("read")) if read else self.gate_why()
            if gwhy:
                why = f"{UNIT_ATTESTATION} does not hold ({gwhy})"
        return why

    def unit_ale_prepare(self, svc):
        """ALE ANSWER's prepare on a radio head: every gate now, then a one-shot token the controller holds,
        bound to the step and the service, and the question."""
        why = self.unit_ale_gate(svc)
        if why:
            self.log("step-refused", step=ALE_STEP, reason=why[:200])
            raise Refused(f"ALE ANSWER cannot be granted: {why}")
        mono = time.monotonic()
        self.unit_tokens = {t: v for t, v in self.unit_tokens.items() if mono - v[0] <= UNIT_STEP_TTL_S}
        tok = secrets.token_urlsafe(24)
        self.unit_tokens[tok] = (mono, ALE_STEP, svc)
        self.log("step-prepared", step=ALE_STEP, service=svc)
        # The core holds a step only when its summary names the step and, for ale_answer, the service it asked
        # for (phoenix_nest_mars src/appliance-core/src/api_steps.cpp, step_prepare; its docs/api.md).
        confirm = {"kind": "step", "step": ALE_STEP, "question": ALE_STEP_QUESTION, "phrase": ALE_STEP_PHRASE,
                   "service": svc}
        return {"ok": True, "exit": 0, "step": ALE_STEP, "token": tok, "expires_s": UNIT_STEP_TTL_S,
                "question": ALE_STEP_QUESTION, "phrase": ALE_STEP_PHRASE, "confirm": confirm}

    def unit_ale_act(self, token):
        """ALE ANSWER's act on a radio head, after the typed answer: the token spent, made or refused, its age
        (gale-key's too-soon and time-to-live rules), every gate again, then the grant, in memory."""
        held = self.unit_tokens.pop(token, None)
        why = None
        if held is None or held[1] != ALE_STEP:
            why = "no ALE ANSWER step is prepared with that token: prepare it again"
        elif time.monotonic() - held[0] > UNIT_STEP_TTL_S:
            why = f"the step's question is over {UNIT_STEP_TTL_S:g} s old: ask again"
        elif time.monotonic() - held[0] < UNIT_STEP_MIN_S:
            why = "the answer came too soon after the question for a person to have given it"
        else:
            why = self.unit_ale_gate(held[2])
        if why:
            self.log("step-refused", step=ALE_STEP, reason=why[:200])
            raise Refused(why)
        svc = held[2]
        with self.lock:
            self.grants.setdefault(svc, set()).add(ANSWER_MODE)
            self.grants_changed = time.monotonic()
        self.log("grant", ok=True, kind=ANSWER_MODE, service=svc, attested="agent")
        return {"ok": True, "exit": 0, "step": ALE_STEP, "mode": ANSWER_MODE, "service": svc}

    def unit_revoke(self, why, mode=None, svc=None):
        """Revoke a radio head's grants: of mode (None: every mode) for svc (None: every service)."""
        with self.lock:
            gone = []
            for s in list(self.grants):
                if svc is not None and s != svc:
                    continue
                for m in sorted(self.grants[s]):
                    if mode is None or m == mode:
                        self.grants[s].discard(m)
                        gone.append((s, m))
                if not self.grants[s]:
                    del self.grants[s]
            if gone:
                self.grants_changed = time.monotonic()
        for s, m in gone:
            self.log("grant-revoked", service=s, kind=m, why=why[:200])
        return gone

    def unit_keyer(self, req):
        """Prepare, grant and revoke a radio head's standing modes."""
        cmd = req.get("cmd")
        if cmd in ("prepare", "grant"):
            if os.path.exists(os.path.join(POWER_DIR, "shutdown")):
                raise Refused("the station is shutting down")
            kind = req.get("kind", "")
            mode = req.get("mode")
            if cmd == "prepare":
                if not isinstance(kind, str) or not kind.startswith("standing:"):
                    raise Refused("a standing prepare names its mode")
                mode = kind.split(":", 1)[1]
            svc = req.get("service")
            now = time.monotonic()
            if cmd == "grant":
                token = req.get("token")
                held = self.unit_tokens.pop(token, None) if isinstance(token, str) else None
                if held is None or not UNIT_STEP_MIN_S <= now - held[0] <= UNIT_STEP_TTL_S:
                    raise Refused("no valid operator confirmation: prepare the standing grant again")
                if held[1:] != (mode, svc):
                    raise Refused("the operator's confirmation was for another mode or service")
            if mode not in UNIT_TRAFFIC_MODES + (services.ALE_FOLLOW_ON_MODE,):
                raise Refused("radio-head standing grants are machine, auto_qsl and the ALE follow-on reply "
                              f"({services.ALE_FOLLOW_ON_MODE}); use ALE ANSWER for ale")
            if not isinstance(svc, str):
                raise Refused("service is a service name")
            why = self.unit_ale_gate(svc, mode=mode)
            if why:
                raise Refused(why)
            if cmd == "prepare":
                self.unit_tokens = {t: v for t, v in self.unit_tokens.items() if now - v[0] <= UNIT_STEP_TTL_S}
                if len(self.unit_tokens) >= 64:
                    self.unit_tokens.pop(min(self.unit_tokens, key=lambda t: self.unit_tokens[t][0]))
                tok = secrets.token_urlsafe(24)
                self.unit_tokens[tok] = (now, mode, svc)
                return {"ok": True, "exit": 0, "token": tok, "expires_s": UNIT_STEP_TTL_S,
                        "confirm": {"kind": "standing", "mode": mode, "service": svc}}
            with self.lock:
                self.grants.setdefault(svc, set()).add(mode)
                self.grants_changed = time.monotonic()
            self.log("grant", ok=True, kind=mode, service=svc, attested="agent")
            return {"ok": True, "exit": 0, "mode": mode, "service": svc}
        mode, svc = req.get("mode"), req.get("service")
        if mode != "all" and mode not in services.AUTOMATIC_MODES:
            raise Refused("mode is a standing mode or all")
        if svc is not None and not isinstance(svc, str):
            raise Refused("service is a service name")
        self.unit_revoke("turned off", None if mode == "all" else mode, svc)
        with self.lock:
            grants = [{"service": s, "mode": m} for s in sorted(self.grants) for m in sorted(self.grants[s])]
        return {"ok": True, "exit": 0, "grants": grants}

    def unit_grant_watch(self, mono):
        """Revoke radio-head grants on attestation loss or when EMCON is on or unavailable."""
        with self.lock:
            has_grants = bool(self.grants)
        if not has_grants:
            return
        if self.conf.get("draws-dry-run") != "yes":
            why = self.gate_why()
            if why:
                self.unit_revoke(f"{UNIT_ATTESTATION} does not hold ({why})")
                return
        if self.emcon_busy or mono < self.emcon_next:
            return
        self.emcon_busy, self.emcon_next = True, mono + UNIT_EMCON_EVERY_S

        def ask():
            try:
                why = self.emcon_refusal()
                if why:
                    self.unit_revoke(why)
            finally:
                self.emcon_busy = False
        threading.Thread(target=ask, daemon=True).start()

    def unit_call_gate(self, svc, seconds):
        """None when a frame of an operator's ALE call (the call, its acknowledgment, its TWAS), `seconds` long,
        may key on a radio head, else why not: the held-open path configured, the table transmits, no send
        halted, EMCON off. The operator's y is the claim's; no ale grant is asked,
        and no DUMMY LOAD attestation (Alex, 2026-12-01: "it is a dev only hook")."""
        why = self.unit_ale_refusal()
        table = self.tables.get(svc)
        if why is None and table is None:
            why = f"no table for service {svc}"
        if why is None and not table["transmit"]:
            why = f"service {services.shown(svc)} only receives on this station"
        if why is None and self.unit_halt:
            why = radio_head.HALTED_LATER
        if why is None:
            why = self.unit_key_refusal(table, seconds)
        if why is None:
            why = self.emcon_refusal()
        return why

    def unit_ale_order(self, n, c, order):
        """One ALE frame's order on a radio head (ale_ctl.Manager.on_tx). Two kinds key there:
        - the answer and termination of that link under ale, every gate of unit_ale_gate except the DUMMY LOAD
          attestation's read-back, which the grant made (Alex, 2026-12-01: "Drop the DUMMY LOAD Attestetion
          READBACK and see if that works. Its a gimic anyway"), the grant still held;
        - a frame of an operator's call to an individual address (calling, acknowledging, terminating),
          under unit_call_gate (Alex, 2026-12-01: Har places the call while Gangleri scans).
        Then the frame the one built, and draws-send from a thread, as a send's (unit_order). Refused or done:
        ale_ctl's order_done."""
        svc, path = c["service"], order["wav"]
        # this host's wall clock, for the frame's unit_times (T3's measurement); no read-back, so no gate_end
        t_order, t_gate = time.time(), None
        a = order.get("ale_answer") or {}
        state = ((self.ale.frames.get(n) or {}) if self.ale is not None else {}).get("state")
        # the follow-on channel (#154): the caller's offer is a frame of its call when the call asked for the
        # follow-on channel; the called station's reply keys under the follow-on reply grant alone
        call = (order.get("standing") is None and order.get("control") == "local" and c.get("kind") == "operator"
                and c.get("owner") != "ale" and isinstance(c.get("to"), str)
                and ale_ctl.call_kind(c["to"]) is not None
                and (state in ("calling", "acknowledging", "terminating")
                     or (state == "channel-offer" and c.get("follow_on_role") is not None)))
        mode = services.ALE_FOLLOW_ON_MODE if order.get("standing") == services.ALE_FOLLOW_ON_MODE else ANSWER_MODE
        reply = order.get("ale_follow_on") or {}

        def gates():
            why = self.emcon_ended_why("ale", order)
            if why:
                return why
            if call:
                try:
                    seconds = radio_head.wav_seconds(path)
                except (OSError, EOFError, wave.Error):
                    seconds = None
                why = self.unit_call_gate(svc, seconds)
            elif mode == services.ALE_FOLLOW_ON_MODE:
                own = self.ale.proc.address if self.ale is not None and self.ale.proc is not None else None
                to, peer = reply.get("to"), reply.get("peer")
                if state != "channel-reply" or c.get("owner") != "ale":
                    why = f"the {mode} grant covers only the called station's reply to a follow-on channel offer"
                elif (not all(isinstance(x, str) and len(x) <= 6 and ale_ctl.INDIVIDUAL_RE.fullmatch(x) for x in (to, peer))
                      or to != own or peer == to):
                    why = f"the {mode} grant covers only the reply on an individual AQC link to this station's own address"
                elif mode not in self.grants.get(svc, ()):
                    why = f"no standing grant for {mode} in service {services.shown(svc)}"
            elif order.get("standing") != ANSWER_MODE or not a:
                why = ("on the 857Draws unit ALE keys only the answer to a call to this station, and the frames of an "
                       "operator's call to an individual address")
            elif self.ale is None or self.ale.proc is None or a.get("to") != self.ale.proc.address \
                    or not isinstance(a.get("peer"), str) or not ale_ctl.INDIVIDUAL_RE.fullmatch(a["peer"]):
                why = f"the {ANSWER_MODE} grant covers only the answer to an individual call to this station's own address"
            elif state == "terminating":
                why = self.ale.answer_refusal(c, state, a["peer"])
            elif ANSWER_MODE not in self.grants.get(svc, ()):
                why = f"no standing grant for {ANSWER_MODE} in service {services.shown(svc)}"
            if why is None and not call:
                try:
                    seconds = radio_head.wav_seconds(path)
                except (OSError, EOFError, wave.Error):
                    seconds = None
                why = self.unit_ale_gate(svc, seconds, attest=False, mode=mode)
                if "call" in a and not services.ale_slot_fits(a, time.time(), seconds):
                    why = "invalid or missed ALE response slot"
                if why and "EMCON" in why:
                    self.unit_revoke(why, mode)
            if why is None:
                try:
                    if sha256_file(path)[0] != order.get("wav_sha256"):
                        why = "the frame is not the one built: not sent"
                except OSError as e:
                    why = f"the frame could not be read ({type(e).__name__}): not sent"
            drv = self.cat if isinstance(self.cat, radio_head.DrawsUnit) else None
            if why is None and drv is None:
                why = "the 857Draws unit's driver is not open"
            return why

        why = gates()
        drv = self.cat if isinstance(self.cat, radio_head.DrawsUnit) else None
        dry = self.conf.get("draws-dry-run") == "yes"
        sched = order.get("rlsu_reply") if not call else None
        go = None
        # An answer, an acknowledgment and a channel reply have a short reply window: at their go? the core has
        # UNIT_GO_QUICK_S, and no watch is waited for (mARScom-station#25). ANSWER_ASKS_GO off: they ask no go?.
        quick = sched is None and state in (None, "responding", "acknowledging", "channel-reply")
        if why is None and not dry and (ANSWER_ASKS_GO or not quick):
            go, why = self.unit_rlsu_go(path) if sched is not None else self.unit_go(path)
        if why:
            self.log("ale-frame-refused", ok=False, why=why[:200], state=state or "responding")
            self.ale.order_done(n, True, {"ok": False, "exit": EXIT_REFUSED, "keyed": False, "reason": why}, None)
            return
        self.unit_ale_t[n] = (t_order, t_gate)
        self.unit_ale_call[n] = (call, svc)
        if isinstance(self.ale, ale_ctl.Manager):
            self.ale.radio_tx(c["radio"], True)
        self.log("send-ordered", kind=c["kind"], radio=c["radio"], to=UNIT_PTT, dry=dry,
                 ale=state if call else mode)
        frame = None if dry else self.unit_frame(drv, go, quick)

        def again():
            why = gates() or self.unit_ale_again(n, c, order, state)  # the gates run: they revoke at EMCON
            return unit_cut_why(frame) or why

        def run():
            # an ALE frame, the answer or a call's: the Pi's PTT on skips its second DUMMY LOAD attestation check
            # (Alex, 2026-12-01). A call's acknowledgment has the answer's window (Twr), so it takes the same path.
            tuner = None
            try:
                tuner, why = unit_tuner(self, svc, order.get("channel"), c.get("claim"), dry, again)
                if why:
                    out = radio_head.Outcome(False, EXIT_REFUSED, why)
                elif dry:
                    out = drv.send(path, None, dry=dry, ale_answer=True)
                elif sched is not None:
                    # A prepared RLSU reply: draws-send holds draws-txwav's go? until the release says go or stop.
                    threading.Thread(target=self.unit_rlsu_release, args=(sched, c["claim"], go),
                                     daemon=True).start()
                    out = drv.send(path, None, dry=dry, ale_answer=True, go=go, go_wait=True, frame=frame)
                else:
                    out = drv.send(path, None, dry=dry, ale_answer=True, go=go, frame=frame)
                if go:
                    try:
                        os.unlink(go)
                    except OSError:
                        pass
                if not why:
                    out.held = drv.hold_refusal() is None
                    if not dry:
                        drv.hold_check()
                with self.lock:
                    self.done.append(("ale-unit", n, True, out, None))
            finally:
                self.unit_frame_end(frame)
                if tuner is not None:
                    tuner.after()
        threading.Thread(target=run, daemon=True).start()

    def unit_ale_again(self, n, c, order, state):
        """An ALE frame's own refusals (ale_ctl.Manager.on_tx) once more, after the tuner's waits."""
        cid = c.get("claim")
        # A link's TWAS keys under a claim whose release waits for it.
        if cid and (self.claim_by_id(cid) is None
                    or (state != "terminating" and c.get("release_after_key") is not None)):
            return TUNER_CLAIM_GONE
        if self.ale is None:
            return "no ale-link runs: not keyed"
        frame = self.ale.frames.get(n) or {}
        peer = frame.get("peer") or (order.get("ale_answer") or {}).get("peer")
        if c.get("owner") == "ale" and state is not None and state != "channel-reply":
            why = self.ale.answer_refusal(c, state, peer)
            if why:
                return why
        follow_on = {"state": state} if state in ("channel-offer", "channel-reply") else {}
        # The claim is keyed for this order itself: the frame's own check is asked as before it.
        return self.ale.frame_refusal(dict(c, keyed=False), order["wav"], **follow_on)

    def unit_rlsu_go(self, path):
        """A prepared RLSU reply's go file beside its frame, holding wait: (path, None), or (None, why)."""
        go = path + ".go"
        try:
            with open(go, "w", encoding="utf-8") as f:
                f.write("wait\n")
        except OSError as e:
            return None, f"the go file for draws-send could not be written ({type(e).__name__}): not sent"
        return go, None

    # -- EMCON and a radio head's frame on its way (docs/station-controller.md, "EMCON on a radio head")
    unit_frames = None  # the frames ordered and not ended (radio_head.Frame)

    def unit_go(self, wav):
        """A frame's go file beside its WAV, a FIFO (radio_head.make_go): (path, None), or (None, why)."""
        go = wav + ".go"
        try:
            radio_head.make_go(go)
        except OSError as e:
            return None, f"the go file for draws-send could not be written ({type(e).__name__}): not sent"
        return go, None

    def unit_may_go(self, quick):
        """At a frame's go?, from its thread: None while the core says now that EMCON is off, else the cause.
        quick (an answer, an acknowledgment): the core has UNIT_GO_QUICK_S to say it."""
        limit = UNIT_GO_QUICK_S if quick else UNIT_GO_ASK_S
        got = []  # a core that sends its answer byte by byte would hold a socket's own timeout for ever
        asking = threading.Thread(target=lambda: got.append(self.emcon_refusal(short=True, limit=limit)), daemon=True)
        asking.start()
        asking.join(limit)
        why = got[0] if got else "the core does not answer"
        if why == EMCON_ON_WHY:
            self.arq_emcon_on = True  # the link ends on the loop's next pass
            return UNIT_CUT_ON
        return None if why is None else UNIT_CUT_UNKNOWN

    def unit_frame(self, drv, go, quick=False):
        """A frame of the unit, from its order to its end: EMCON asked at once, then each second, from a
        thread of its own (neither the loop nor the send's thread is waited for), and again at its go?."""
        frame = radio_head.Frame(drv, go, log=self.log)
        frame.may_go, frame.quick = self.unit_may_go, quick
        if self.unit_frames is None:
            self.unit_frames = set()
        self.unit_frames.add(frame)
        threading.Thread(target=self.unit_cut_watch, args=(frame,), daemon=True).start()
        return frame

    def unit_cut_watch(self, frame):
        """As gale-key's recheck while keyed: EMCON on, or a core that does not answer, cuts."""
        while not frame.over.is_set() and (frame.until is None or time.monotonic() < frame.until):
            why = self.emcon_refusal(short=True)
            if why and not frame.over.is_set():
                frame.cut(UNIT_CUT_ON if why == EMCON_ON_WHY else UNIT_CUT_UNKNOWN)
                if why == EMCON_ON_WHY:
                    # The loop ends the links on its next pass (arq_emcon_watch). Its own question would read
                    # "off" after F11 pressed twice, and the 5066 node would send the cut frame again. With no
                    # answer from the core the link stays, as with gale-key.
                    self.arq_emcon_on = True
                break
            frame.wake.wait(UNIT_CUT_EVERY_S)
            frame.wake.clear()
        if frame.until is not None:
            self.unit_frames.discard(frame)

    def unit_frame_end(self, frame):
        """draws-send has ended. A frame whose connection was lost may still be on the air: EMCON is
        watched, and may cut it, until the Pi's own limit has ended it."""
        if frame is None:
            return
        if frame.live and not frame.ordered.is_set():
            frame.until = time.monotonic() + radio_head.CUT_LIMIT_S
            return
        frame.over.set()
        frame.wake.set()
        self.unit_frames.discard(frame)

    def unit_cut_all(self, cause):
        for frame in list(self.unit_frames or ()):
            frame.cut(cause)

    def unit_go_lead_s(self):
        """A prepared reply's go to its audio's start on the radio head: the Pi's PTT lead and UNIT_GO_PTT_S."""
        lead = getattr(self, "unit_lead_set_ms", None)
        return (lead if isinstance(lead, int) else UNIT_GO_LEAD_SET_MS) / 1000 + UNIT_GO_PTT_S

    def unit_rlsu_release(self, sched, claim, go):
        """From a thread, while draws-send holds draws-txwav's go?: gale-key's rlsu_gate on a radio head. From the
        reply's target less the go's lead, ask ale_ctl's rlsu_ready (the frame, the claim and the ale grant held; the
        traffic listen is logged, not waited on) every UNIT_GO_POLL_S; go when it is ready, stop when it never is by
        its latest less the lead, or when the frame, the claim or the grant is gone. The go file is written in place,
        never made again: once draws-send has ended and removed it, nothing is written."""
        lead = self.unit_go_lead_s()
        start, stop = sched["target"] - lead, sched["latest"] - lead
        said, why = "stop", "the RLSU reply missed its go deadline"
        while os.path.exists(go) and time.time() < stop:
            now = time.time()
            if now < start:
                time.sleep(min(UNIT_GO_POLL_S, start - now))
                continue
            try:
                ready = self.ale.rlsu_ready(sched["frame"], claim) if self.ale is not None else None
            except RuntimeError:  # a claim list changed under the read: asked again next poll
                ready = False
            if ready is None:
                why = "the RLSU reply was cancelled before its go"
                break
            if ready and time.time() < stop:
                cause = self.unit_may_go(True)  # EMCON, asked just before the go
                said, why = ("go", "") if cause is None else ("stop", f"{cause}: no go for the RLSU reply")
                break
            time.sleep(UNIT_GO_POLL_S)
        try:
            with open(go, "r+", encoding="utf-8") as f:
                f.write(said + "\n")
                f.truncate()
        except OSError:
            return  # draws-send has ended: nothing to answer
        listen = None
        if said != "go" and self.ale is not None:
            listen = self.ale.rlsu_listen(sched["frame"])
        self.log("ale-rlsu-go", ok=said == "go", go=said, lead_ms=round(lead * 1000),
                 **({"why": why} if why else {}), **({"listen": listen} if listen else {}))

    # -- the 5066 node's transmissions on the radio (tools/arq_ctl.py RadioAir)
    def arq_outbox(self):
        """Where the node's transmissions are written for the PTT owner: ale-link's outbox (gale-key's, or a radio
        head's unit spool)."""
        return self.ale.outbox() if self.ale is not None else None

    def arq_built(self, n, t, why, build_s):
        """From RadioAir's build thread: to the loop (poll_controller, arq-built)."""
        with self.lock:
            self.done.append(("arq-built", n, t is not None, (t, build_s), why))
        # A finished build must not wait for recorder input or the loop's 200 ms timeout.
        try:
            self.build_wake.send(b"x")
        except OSError:
            pass  # already readable, or the loop has stopped

    def arq_order(self, n, c, wav, digest, seconds, control, standing, peer):
        """One transmission of the 5066 node on the radio, under the ALE link's claim c, as ale-link's frames go
        (ale_ctl on_tx): the controller's frame checks (the claim granted and not keyed, the radio on its channel,
        the table, the tuner, the outbox), then the one PTT owner: gale-key's order (kind air; local, or automatic
        under standing, the ale grant naming the link's peer as ale_answer), or draws-send on a radio head. None
        when ordered (its end comes back as arq or arq-unit), else why it was not."""
        if self.ale is None or self.ale.proc is None:
            return "no ale-link runs: the 5066 node rides an ALE link"
        why = self.ale.frame_refusal(c, wav)
        if why:
            return why
        order = {"cmd": "key", "kind": "air", "wav": wav, "wav_sha256": digest, "service": c["service"],
                 "channel": c["ale_channel"], "control": control, "final": False, "claim": c["claim"]}
        if standing:
            order["standing"] = standing
        if standing == ANSWER_MODE:
            # The link's grant at the called station (Alex, 2026-12-01: scoped to the ALE link): the station that
            # answered the link's call keys its answers to the linked station under it.
            order["ale_answer"] = {"to": self.ale.proc.address, "peer": peer}
        # The same rule on both radios: under EMCON no key is ordered at all (gale-key refuses one too).
        why = self.unit_arq_gate(c, order, seconds) if self.unit() else self.emcon_refusal(short=True)
        if why:
            if why == EMCON_ON_WHY:
                self.arq_emcon_on = True  # the link ends on the loop's next pass
            return why
        go = None
        if self.unit():
            # The go file (issue #95): the Pi's "go?" just before PTT on is answered go only while it is there; the
            # link's end removes it (arq_cancel), and so does the key's end (arq_key_done).
            go, why = self.unit_go(wav)
            if why:
                return why
            if getattr(self, "arq_go", None) is None:
                self.arq_go = {}
            self.arq_go[n] = go
        self.ale.key(c, True)
        if getattr(self, "metadata", None):
            entry = (self.arq.air.busy or {}).get("entry", {})
            self.metadata.start(("data", n), entry.get("mode") or "110A", c["service"], wav,
                                channel=c["ale_channel"])
        # The claim is keyed for the order, as for an ALE frame, but this frame is only held by the PTT owner: until
        # its answer, an ALE frame on the link withdraws it and goes first (ale_ctl on_tx, arq_withdraw).
        c["arq_held"] = n
        self.log("arq-frame-ordered", kind=c["kind"], control=control, channel=c["ale_channel"],
                 to=UNIT_PTT if self.unit() else "gale-key")
        if self.unit():
            dry = self.conf.get("draws-dry-run") == "yes"
            drv = self.cat
            t_order = time.time()
            frame = None if dry else self.unit_frame(drv, go)

            def again():
                gone = not os.path.exists(go)
                cut = unit_cut_why(frame)  # read after: a cut is marked before it removes the file
                if cut:
                    return cut
                if gone:
                    # EMCON can end the link, which removes the file, before this frame's cut is ordered
                    emcon = self.emcon_ended_why("arq", order) or self.emcon_refusal()
                    return emcon if emcon == EMCON_ON_WHY else "the transmission was withdrawn before the key: not keyed"
                why = self.key_claim_refusal(c["claim"])
                if why is None and self.ale is None:
                    why = "no ale-link runs: the 5066 node rides an ALE link"
                # The claim is keyed for this order itself: the frame's own check is asked as before it.
                return why or self.ale.frame_refusal(dict(c, keyed=False), wav) or self.unit_arq_gate(c, order, seconds)

            def run():
                tuner = None
                try:
                    tuner, why = unit_tuner(self, order["service"], order["channel"], order["claim"], dry, again)
                    if why:
                        out = radio_head.Outcome(False, EXIT_REFUSED, why)
                    else:
                        meter = None if dry else self.alc.unit_start(n, "110a", drv, order["channel"])
                        out = drv.send(wav, None, dry=dry, ale_answer=True, go=go,
                                       **({"frame": frame} if frame else {}))
                        if meter:
                            meter.set_result(out)
                        out.held = drv.hold_refusal() is None
                        if not dry:
                            drv.hold_check()
                    with self.lock:
                        self.done.append(("arq-unit", n, True, (out, t_order, order["service"]), None))
                finally:
                    self.unit_frame_end(frame)
                    if tuner is not None:
                        tuner.after()
            threading.Thread(target=run, daemon=True).start()
        else:
            self.alc.begin(n, "110a", order)  # Appendix A sends 110A
            threading.Thread(target=self.ask_thread, args=("arq", n, order, self.order_timeout()), daemon=True).start()
        return None

    def answered_link(self, c):
        """The peer of the ALE link this station answered under claim c (ale-link's linked line named its role
        called, and the link holds c), or None."""
        if self.ale is None or c.get("ale") != "linked":
            return None
        return next((peer for peer, l in sorted((getattr(self.ale, "links", None) or {}).items())
                     if l.get("role") == "called" and l.get("claim") == c.get("claim")), None)

    def unit_arq_gate(self, c, order, seconds):
        """A 5066 transmission on a radio head: the gates an ALE frame of the same control passes (unit_ale_order).
        Under the operator's claim (the station that called), unit_call_gate; under the link's ale grant (the station
        that answered), unit_ale_gate with no read-back, the grant held: its answers (standing ale), and its own
        operator's traffic on that link, such as the receipt for a message it took (arq_ctl gate: local, no
        standing). Nothing else keys there."""
        svc = c["service"]
        local = order.get("standing") is None and order.get("control") == "local"
        if local and c.get("kind") == "operator":
            why = self.unit_call_gate(svc, seconds)
        elif order.get("standing") == ANSWER_MODE or (local and order.get("claim") == c.get("claim")
                                                      and self.answered_link(c) is not None):
            why = None if ANSWER_MODE in self.grants.get(svc, ()) else \
                f"no standing grant for {ANSWER_MODE} in service {services.shown(svc)}"
            why = why or self.unit_ale_gate(svc, seconds, attest=False)
        else:
            why = "on the 857Draws unit the 5066 node keys only under the operator's link or the link's ale grant"
        if why is None and not isinstance(self.cat, radio_head.DrawsUnit):
            why = "the 857Draws unit's driver is not open"
        if why is None:
            try:
                if sha256_file(order["wav"])[0] != order["wav_sha256"]:
                    why = "the transmission is not the one built: not sent"
            except OSError as e:
                why = f"the transmission could not be read ({type(e).__name__}): not sent"
        return why

    def arq_cancel(self, n):
        """From RadioAir.cancel or RadioAir.withdraw: the ALE link ended, or an ALE frame on it goes first, while the PTT
        owner holds transmission n. On a radio head its go
        file goes, so draws-send answers the Pi's go? with stop and nothing is keyed. gale-key asks the controller
        before PTT on, and req_radio names no claim for a withdrawn frame (Manager.held_cancelled)."""
        self.arq_cancel_go(n)
        self.log("arq-frame-withdrawn", to=UNIT_PTT if self.unit() else "gale-key")

    def arq_withdraw(self, c):
        """From ale_ctl on_tx: an ALE frame on the link while the ARQ frame the PTT owner holds under claim c is not
        on the air (docs/station-controller.md, "ALE frames before a held ARQ frame"). That frame is withdrawn as at
        its link's end (RadioAir.withdraw, arq_cancel), so the owner's check before PTT on refuses it. Its number,
        whose answer (arq_key_done) the ALE frame waits for, or None when no such frame is held."""
        air = self.arq.air if getattr(self, "arq", None) is not None else None
        n = c.get("arq_held")
        if n is None or air is None or air.kind != "radio":
            return None
        return n if air.withdraw(n, c["claim"]) else None

    def arq_key_done(self, tag, n, sent, rep, why):
        """A 5066 transmission's key is over (gale-key's reply, or draws-send's end): the claim unkeyed, the result to
        the node's air (RadioAir.done)."""
        air = self.arq.air if getattr(self, "arq", None) is not None else None
        c = None
        b = air.busy if air is not None and air.kind == "radio" else None
        if b is not None and b["n"] == n:
            c = self.claim_by_id(b["claim"])
        if tag == "arq-unit":
            out, t_order, svc = rep
            times = unit_times(t_order, None, out)
            self.log("unit-send", why_code=unit_why_code(out),
                     exit=out.code, dry=out.dry, service=svc, arq=True, unit_times=times)
            if out.keyed is None:
                self.unit_halt = out.why
                self.log("UNIT-SEND-UNKNOWN-SENDS-STOPPED-UNTIL-RESTART", exit=out.code)
            keyed, said = out.keyed is True, out.why
            # a cut frame was keyed in part, and one with no proof may have gone out: "not keyed" would not be true
            went = out.keyed is None or getattr(out, "emcon", None) in ("cut", "not known")
            start = ale_ctl.utc_s(times.get("play_start"))
            lead = ale_ctl.key_lead(None, times, "arq") if keyed else None
            key_at = ale_ctl.utc_s(times.get("ptt_on")) or start  # the Pi's PTT on: the key's start
            self.arq_cancel_go(n)
        else:
            self.alc.finish(n, rep)
            keyed = sent and rep is not None and rep.get("exit") == 0 and rep.get("keyed") is True
            # went: it keyed and failed, or took the order and gave no answer. arq_ctl reads the words (UNCONFIRMED).
            went = sent and (rep is None or rep.get("keyed") is True)
            if rep is None:
                said = (f"gale-key did not answer ({why}): the frame may have gone out" if sent
                        else f"gale-key did not take the order ({why})")
            else:
                said = str(rep.get("reason") or "not keyed")
                if not keyed and rep.get("keyed") is True:  # the prefixes of order_done
                    said = ("keyed, then cut short: " if rep.get("exit") == EXIT_CUT else "keyed, then: ") + said
            start = ale_ctl.Manager.audio_start(rep, None)
            lead = ale_ctl.key_lead(rep, None, "arq") if keyed else None
            key_at = start
        if getattr(self, "metadata", None):
            self.metadata.finish(("data", n), {"keyed": keyed} if tag == "arq-unit" else rep,
                                 times if tag == "arq-unit" else None)
        if c is not None and self.ale is not None:
            self.ale.key(c, False, start)
        if c is not None and c.get("arq_held") == n:
            c.pop("arq_held", None)
        self.log("arq-frame-done", ok=keyed, **({} if keyed else {"why": str(said)[:200]}),
                 **({"ptt_on": lead["ptt_on"], "audio_start": lead["audio_start"], "lead_ms": lead["lead_ms"]}
                    if lead else {}))
        if air is not None and air.kind == "radio":
            air.done(n, keyed, "" if keyed else said if went else f"not keyed: {said}", key_at=key_at, lead=lead)
        if self.ale is not None and getattr(self.ale, "after_arq", None):
            self.ale.arq_over(n, keyed)  # an ALE frame waiting on this one: ordered now, or refused if it keyed

    def arq_cancel_go(self, n):
        go = self.arq_go.pop(n, None) if getattr(self, "arq_go", None) is not None else None
        if go:
            try:
                os.unlink(go)
            except OSError:
                pass

    def unit_ale_done(self, n, out):
        """A radio head's answer frame, sent or not: keyed (exit 0), not keyed (2, 3, 10, a dry run), or may
        have gone out, which stops every send to the unit until a restart, as a send's (unit_done). Its phase
        times, as a send's (unit_times), go on the answer claim's status.ale.last outcomes, for T3's order to air."""
        times = unit_times(*self.unit_ale_t.pop(n, (None, None)), out)
        call, svc = self.unit_ale_call.pop(n, (False, None))
        if isinstance(self.ale, ale_ctl.Manager):
            radio = self.cat_radio()
            self.ale.radio_tx(radio, bool(self.unit_ale_t) or radio in self.key_state()["now"])
        if isinstance(times.get("lead_set_ms"), int):
            self.unit_lead_set_ms = times["lead_set_ms"]  # the Pi's PTT lead, for a prepared reply's go (unit_go_lead_s)
        self.log("unit-send", why_code=unit_why_code(out),
                 exit=out.code, dry=out.dry, service=svc, ale="call" if call else ANSWER_MODE, unit_times=times)
        if out.keyed is None:
            self.unit_halt = out.why
            self.log("UNIT-SEND-UNKNOWN-SENDS-STOPPED-UNTIL-RESTART", exit=out.code)
        rep = {"ok": out.keyed is True, "exit": 0 if out.keyed else EXIT_REFUSED, "keyed": out.keyed is True,
               "reason": out.why}
        if call and out.keyed and times:
            # A call's frame: its end, the Pi's play start plus the audio's length (the Pi's clock, within
            # about 20 ms of this host's), is relayed to ale-link as end= so its reply window counts from the
            # audio's end, as gale-key's played_end does (docs/ale-link.md, "The reply's start").
            ps, secs = ale_ctl.utc_s(times.get("play_start")), times.get("audio_s")
            if ps is not None and isinstance(secs, (int, float)) and not isinstance(secs, bool):
                rep["played_end"] = ps + float(secs)
        if self.ale is not None:
            self.ale.order_done(n, True, rep, None, unit_times=times)

    def unit_steps(self):
        """steps on a radio-head station: gale-key's shape. dummy_load from the interlock as last read
        from the Pi; the steps that do not apply there, each with applies false and its why."""
        now = self.clock.now()
        why = self.gate_why(now=now)
        g = self.gate["g"]
        kv = interlock_kv(g.text) if g is not None and g.kind == "present" else {}
        w = interlock_written(kv) if kv.get("marker") == UNIT_INTERLOCK else None
        age = None if w is None else max(0, round((now - w).total_seconds()))
        dummy = {"ok": why is None, "why": why or "", "applies": True, "written": kv.get("written") if w else None,
                 "age_s": age, "left_s": None,  # no time limit: until cleared or the antenna setup changes
                 "attested": (kv.get("attested") or "root") if w else None}

        def no(step, **kw):
            return dict({"ok": False, "why": UNIT_STEP_WHY[step], "applies": False}, **kw)
        rep = {"ok": True, "ptt": None, "dummy_load": dummy,
               "bench": no("bench", at=None, age_s=None, ptt=None, service=None, channel=None, result=None,
                           keyed_s=None, unkey=None),
               "ptt_line": no("ptt_line", written=None, ptt=None, attested=None),
               "first_on_air": no("first_on_air", written=None, attested=None),
               "next": None if why is None else "dummy_load", "held": None}
        if self.conf.get("draws-dry-run") == "yes":
            rep["note"] = UNIT_DRY_NOTE
        return rep

    def unit_step_prepare(self, step):
        """The dummy-load or clear step's prepare on a radio head: gale-key's step reply, with a
        one-shot token the controller holds, bound to the step."""
        if step == CLEAR_STEP:
            g = self.gate["g"]
            if g is not None and g.kind == "absent":
                raise Refused(UNIT_NOTHING_TO_CLEAR)
            question, phrase = UNIT_CLEAR_QUESTION, UNIT_CLEAR_PHRASE
        elif step == "dummy_load":
            _, why = self.unit_antenna(fresh=True)
            if why:
                raise Refused(why)
            question, phrase = UNIT_DUMMY_QUESTION, UNIT_DUMMY_PHRASE
        else:
            raise Refused(UNIT_STEP_WHY[step])
        mono = time.monotonic()
        self.unit_tokens = {t: v for t, v in self.unit_tokens.items() if mono - v[0] <= UNIT_STEP_TTL_S}
        tok = secrets.token_urlsafe(24)
        self.unit_tokens[tok] = (mono, step)
        self.log("step-prepared", step=step, radio=self.cat_radio())
        return self.step_shape(step, {"ok": True, "exit": 0, "token": tok, "expires_s": UNIT_STEP_TTL_S,
                                      "confirm": {"kind": "step", "step": step, "question": question,
                                                  "phrase": phrase}})

    def unit_step_act(self, step, token, phrase):
        """The dummy-load or clear step's act on a radio head: the token, spent here, made or refused,
        and the typed answer. Then the interlock is written on the Pi, as root, and read back, and it
        must hold; or, for the clear, removed and read back absent."""
        if step not in ("dummy_load", CLEAR_STEP):
            raise Refused(UNIT_STEP_WHY[step])
        want = UNIT_CLEAR_PHRASE if step == CLEAR_STEP else UNIT_DUMMY_PHRASE
        held = self.unit_tokens.pop(token, None)
        why = None
        if held is None:
            why = ("no operator confirmation: prepare the step, show its question, and act with its token only "
                   "after the answer")
        elif held[1] != step:
            why = "the answer was for another question (the step differs): ask again"
        elif time.monotonic() - held[0] > UNIT_STEP_TTL_S:
            why = f"the step's question is over {UNIT_STEP_TTL_S:g} s old: ask again"
        elif time.monotonic() - held[0] < UNIT_STEP_MIN_S:
            why = "the answer came too soon after the question for a person to have given it"
        elif phrase != want:
            why = f"the typed answer is not {want}: nothing is written"
        if why:
            self.log("step-refused", step=step, reason=why)
            raise Refused(why)
        if step == CLEAR_STEP:
            return self.unit_clear(step)
        antenna, why = self.unit_antenna(fresh=True)
        if why:
            self.log("step-refused", step=step, reason=why[:200])
            raise Refused(why)
        now = self.clock.now()
        g, err = self.gate_sync("write", unit_interlock_text(self.cat_radio(), gate_host(), now, antenna))
        why = self.gate_why(g, err, now)
        if why:
            self.log("step-refused", step=step, reason=f"the interlock was not written: {why}"[:200])
            if g is not None and g.kind != "absent":
                self.gate_sync("remove")  # a file that does not hold is never left on the Pi
            raise Refused(f"the interlock was not written: {why}")
        written = interlock_kv(g.text).get("written")
        self.log("unit-gate-opened", step=step, written=written, attested="agent")
        return {"ok": True, "exit": 0, "step": step, "marker": {"name": UNIT_INTERLOCK, "written": written}}

    def unit_clear(self, step):
        """The clear step's act, after its token and answer: the Pi's file removed, as root, and read
        back absent."""
        prior = self.gate["g"]
        g, err = self.gate_sync("remove")
        if err or g is None or g.kind != "absent":
            why = f"the interlock was not cleared: {err or 'the file is still on the unit'}"
            self.log("step-refused", step=step, reason=why[:200])
            raise Refused(why)
        was = prior is None or prior.kind != "absent"
        self.log("unit-gate-closed", ok=True, why="cleared on the clear step", was=was, attested="agent")
        # ok, exit and step only: the core passes no other member on (core docs/api.md, "Steps").
        return {"ok": True, "exit": 0, "step": step}

    def req_steps(self, req):
        """Each step's state, from gale-key, with the step this controller holds (read only). On a
        radio head, from here, with the interlock as last read from the Pi."""
        if self.unit():
            # A radio head: ALE ANSWER applies over the held-open connection, and the controller holds
            # the grant, gated by the operator's DUMMY LOAD attestation (Alex, 2026-12-01).
            if self.unit_ale_refusal():
                return dict(self.unit_steps(), ale_answer={"ok": False, "applies": False, "why": UNIT_ALE_WHY,
                                                           "services": [], "granted": []})
            return dict(self.unit_steps(), ale_answer=self.ale_answer_row())
        held = self.held_view()

        def post(rep):
            rep["held"] = held
            rep["ale_answer"] = self.ale_answer_row()
        return ("ask", {"cmd": "steps"}, STEP_ASK_S, post)

    def ale_step_why(self):
        """None where the ALE ANSWER step applies (the radio keys ALE frames), else why not."""
        if self.ale is None:
            return "this controller has no ALE link control (tools/ale_ctl.py)"
        return self.ale.radio()[1]

    def ale_answer_row(self):
        """steps' ale_answer row: ok when ale is granted for every service whose table lists it."""
        svcs = sorted(s for s, t in self.tables.items() if t["transmit"] and ANSWER_MODE in t["messages"]["automatic_modes"])
        na = self.ale_step_why() or (None if svcs else "no service's table on this station lists ale")
        if na:
            return {"ok": False, "applies": False, "why": f"not applicable: {na}", "services": svcs, "granted": []}
        with self.lock:
            granted = sorted(s for s in svcs if ANSWER_MODE in self.grants.get(s, ()))
        ok = granted == svcs
        return {"ok": ok, "applies": True, "why": "" if ok else "not granted: SETTINGS > STEPS > ALE ANSWER grants it",
                "services": svcs, "granted": granted}

    def ale_step_prepare(self, req):
        """ALE ANSWER's prepare: gale-key's standing prepare of ale for the service, its question beside it.
        On a radio head, the controller's own (unit_ale_prepare)."""
        why = self.ale_step_why()
        if why:
            raise Refused(f"ALE ANSWER does not apply on this station: {why}")
        svc = self.service_table(req)["service"]
        if self.unit():
            return self.unit_ale_prepare(svc)

        def shape(rep):
            if isinstance(rep, dict):
                rep["step"] = ALE_STEP
                if rep.get("ok") and isinstance(rep.get("token"), str):
                    with self.lock:
                        self.ale_tokens[rep["token"]] = svc
                    rep.update(question=ALE_STEP_QUESTION, phrase=ALE_STEP_PHRASE)
                    if isinstance(rep.get("confirm"), dict):
                        rep["confirm"].update(question=ALE_STEP_QUESTION, phrase=ALE_STEP_PHRASE)
        return ("ask", {"cmd": "prepare", "kind": "standing:" + ANSWER_MODE, "service": svc}, STEP_ASK_S, shape)

    def ale_step_act(self, token, phrase):
        """ALE ANSWER's act: the typed answer, then gale-key's grant of ale with the prepare's token. On a
        radio head, the controller's own grant (unit_ale_act)."""
        if phrase != ALE_STEP_PHRASE:
            raise Refused(f"the typed answer is not {ALE_STEP_PHRASE}: nothing is granted")
        if self.unit():
            return self.unit_ale_act(token)
        with self.lock:
            svc = self.ale_tokens.pop(token, None)
        if svc is None:
            raise Refused("no ALE ANSWER step is prepared with that token: prepare it again")

        def post(rep):
            self.note_grants(rep)
            if isinstance(rep, dict):
                rep["step"] = ALE_STEP
        return ("ask", {"cmd": "grant", "mode": ANSWER_MODE, "service": svc, "token": token}, STEP_ASK_S, post)

    def req_step_prepare(self, req):
        step = req.get("step")
        if step not in STEP_ACTS:
            raise Refused(STEP_ACTS_TEXT)
        if any(isinstance(k, str) and k.startswith("item_") for k in req):
            raise Refused("the step carries item_* fields: the bench step keys its plain tone only, and a sweep or "
                          "the stairs is the engineering kiosk's")
        if step == ALE_STEP:
            return self.ale_step_prepare(req)
        if self.unit():
            return self.unit_step_prepare(step)
        if step not in STEP_KEYS:  # keys nothing: gale-key holds the token, the controller nothing
            return ("ask", {"cmd": "prepare", "kind": "step:" + step}, STEP_ASK_S,
                    lambda rep: self.step_shape(step, rep))
        if self.step is not None and self.claim_by_id(self.step["claim"]) is not None:
            raise Refused("a step is under way")
        self.step = None
        table = self.service_table(req)
        svc = table["service"]
        if not table["transmit"]:
            raise Refused(f"{services.shown(svc)} does not transmit on this station")
        label = req.get("channel") if req.get("channel") is not None else self.send_channel(svc)
        if label is None:
            raise Refused(f"no channel for service {services.shown(svc)}")
        row, why = self.channel_of(svc, label)
        if why:
            raise Refused(why)
        if row["mode"] != DEFAULT_MODE:
            raise Refused(f"channel `{row['label']}` is not a USB channel (all digital traffic is USB)")
        why = self.table_refusal(table, row, {"control": "local", "standing": None})
        if why:
            raise Refused(why)
        radio, why = self.pick_radio(row)
        if why:
            raise Refused(why)
        if radio != self.cat_radio():
            raise Refused("a step keys the radio gale-key keys, and that radio cannot key that channel")
        if self.cat is None or self.cat_stopped:
            raise Refused("CAT is not open")
        c = self.add_claim(radio, "step", svc, "operator", table["priority"]["operator"],
                           float(self.conf["claim-max-s"]), False, channel=row["label"])
        if not c["granted"]:
            why = c["why"]
            self.release(c, "step: the radio is not free")
            raise Refused(f"the radio is not free ({why})")
        why = self.claim_tune(c, row)
        if why:
            self.release(c, "step: not tuned")
            raise Refused(why)
        fields = {"kind": STEP_KEYS[step], "service": svc, "channel": row["label"], "tone": STEP_TONE_HZ,
                  "tone_s": STEP_TONE_S, "control": "local", "final": True, "claim": c["claim"]}
        self.step = {"step": step, "claim": c["claim"], "fields": fields, "state": "prepared"}
        self.log("step-prepared", step=step)

        def shape(rep):
            rep = self.step_shape(step, rep)
            return rep, (None if isinstance(rep, dict) and rep.get("ok") else c)
        return ("step", dict(fields, cmd="prepare"), STEP_ASK_S, shape)

    def req_step(self, req):
        step = req.get("step")
        if step not in STEP_ACTS:
            raise Refused(STEP_ACTS_TEXT)
        token, phrase = req.get("token"), req.get("phrase")
        if not isinstance(token, str) or not isinstance(phrase, str):
            raise Refused("a step's act carries the token of its prepare and the typed answer")
        if step == ALE_STEP:
            return self.ale_step_act(token, phrase)
        if self.unit():
            return self.unit_step_act(step, token, phrase)
        if step not in STEP_KEYS:
            return ("ask", {"cmd": "step", "step": step, "token": token, "phrase": phrase}, STEP_ASK_S, None)
        h = self.step
        if h is None:
            raise Refused("no step is held")
        if h["step"] != step:
            raise Refused(f"the step held is {h['step']}, not {step}")
        if h["state"] != "prepared":
            raise Refused("a step is under way")
        c = self.claim_by_id(h["claim"])
        if c is None or not c["granted"]:
            self.step = None
            raise Refused("the step's claim has ended: prepare the step again")
        if self.tuner_busy():
            raise Refused("the tuner has not answered: nothing keys yet")
        h["state"] = "ordered"
        self.key_on(c)
        self.log("step-ordered", step=step)
        return ("step", dict(h["fields"], cmd="key", token=token, confirm=phrase), None,
                lambda rep: (rep, c))

    def req_step_cancel(self, req):
        h = self.step
        c = self.claim_by_id(h["claim"]) if h else None
        if c is None:
            self.step = None
            return {"ok": True, "released": False}
        if h["state"] != "prepared":
            raise Refused("the step's key is under way: it is released when the key ends")
        self.step = None
        self.release(c, "step cancelled")
        return {"ok": True, "released": True}

    def step_relay(self, conn, req, timeout, shape):
        """In a thread: a step's prepare or key to gale-key, then the answer to the core. A claim to
        release (a refused prepare, or any key's end) goes to the loop, which owns the claims."""
        tuner = refusal = None
        if req.get("cmd") == "key":  # bench and first_on_air
            tuner = TunerKey(self, req.get("service"), req.get("channel"), bench=req.get("kind") == STEP_KEYS["bench"])
        try:
            if tuner is not None:
                refusal = tuner.before()
            if refusal:
                sent, rep, why = True, key_refused(refusal), None
            else:
                if tuner is not None:
                    tuner.ordering(req.get("claim"))
                sent, rep, why = ask_socket(self.gk_socket(), req, timeout)
            if rep is None:
                rep = {"ok": False, "reason": f"gale-key did not answer ({why})"}
            rep, release = shape(rep)
            if release is not None:
                with self.lock:
                    self.done.append(("step", release, sent, rep, why))
            self.reply(conn, rep, 2.0)
        finally:
            if tuner is not None:
                tuner.after()

    def step_done(self, c):
        """A late prepare can outlive its claim and even the reuse of its short id."""
        if self.claims.get(c["radio"]) is not c:
            return
        self.key_off(c)
        self.release(c, "step ended")
        if self.step is not None and self.step["claim"] == c["claim"]:
            self.step = None

    # -- the station controller: SIS (network messages, D.4.2.8.3)
    def open_sis(self):
        """One SIS socket per service table with transmit true, sis-<service>.sock beside the
        control socket, served to core-unit's control group alone. status.sis says why when no
        socket is open, and why when every client is refused."""
        ctl = self.conf.get("control-socket", "")
        if self.no_radio:  # SIS carries the core's messages to be sent: none can be
            self.sis_why = f"{NO_RADIO_WHY}: no SIS socket is opened"
            return
        if not ctl:
            self.sis_why = "no control-socket is set: no SIS socket is opened"
            return
        if sis is None:
            self.sis_why = "tools/sis.py is not installed: no SIS socket is opened"
            self.log("SIS-MISSING", why=self.sis_why)
            return
        try:
            saps = {int(self.conf["sap-operator"]): "operator", int(self.conf["sap-automatic"]): "automatic"}
        except ValueError:
            saps = {}
        if len(saps) != 2 or not all(0 <= s <= 15 for s in saps):
            self.sis_why = "sap-operator and sap-automatic are two SAPs, 0 to 15: no SIS socket is opened"
            self.log("sis-socket", ok=False, why=self.sis_why)
            return
        self.sis = sis.Server(None, saps, self.sis_submit, self.sis_note, self.sis_dropped, self.log, proc=proc_root())
        self.sis_peer(*self.core_cgroup(), first=True)
        for svc in sorted(self.tables):
            if self.tables[svc]["transmit"]:
                self.sis.open(svc, os.path.join(os.path.dirname(ctl), f"sis-{svc}.sock"))

    # -- the live decoders (docs/live-110a.md): received bursts up to the core over SIS
    def open_live(self):
        """The live decoders' socket: SOCK_SEQPACKET, mode 0600, one message per burst. A stale
        socket file is replaced; anything else at the path is left and the socket is not opened."""
        path = self.conf.get("live-socket", "")
        if not path or self.no_radio:
            return
        try:
            if os.path.lexists(path):
                if not stat.S_ISSOCK(os.lstat(path).st_mode):
                    self.log("live-socket", ok=False, why="the path is not a socket: left as it is")
                    return
                os.unlink(path)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            old = os.umask(0o177)
            try:
                srv.bind(path)
            finally:
                os.umask(old)
            os.chmod(path, 0o600)
            srv.listen(4)
            srv.setblocking(False)
            self.live = srv
            self.log("live-socket", ok=True)
        except OSError as e:
            self.log("live-socket", ok=False, error=type(e).__name__)

    def live_fds(self):
        return ([self.live.fileno()] if self.live is not None else []) + list(self.live_conns)

    def serve_live(self, r):
        """Accept live decoders (this user's processes only, by SO_PEERCRED) and take each burst
        message they send. Nothing here waits."""
        if self.live is not None and self.live.fileno() in r:
            try:
                conn, _ = self.live.accept()
            except OSError:
                conn = None
            if conn is not None:
                cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                uid = struct.unpack("3i", cred)[1]
                if uid != os.getuid() or len(self.live_conns) >= LIVE_MAX_CONNS:
                    self.log("live-refused", why="another user's process" if uid != os.getuid()
                             else f"{LIVE_MAX_CONNS} live decoders are connected already")
                    conn.close()
                else:
                    conn.setblocking(False)
                    self.live_conns[conn.fileno()] = conn
        for fd in [fd for fd in r if fd in self.live_conns]:
            conn = self.live_conns[fd]
            try:
                msg = conn.recv(LIVE_MSG_MAX)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                msg = b""
            if not msg:
                del self.live_conns[fd]
                conn.close()
                continue
            try:
                m = json.loads(msg)
                if not isinstance(m, dict):
                    raise ValueError("not an object")
                if m.get("appa_activity") in ("tx", "rx"):
                    self.appa_activity(m.get("radio"), m["appa_activity"])
                    ok, why = True, None
                elif m.get("metadata_only") is True:
                    self.observe_rx(m, m.get("decoded") is True)
                    ok, why = True, None
                elif type(m.get("carrier")) is bool:
                    if m.get("failed") and not m["carrier"]:
                        self.observe_rx(m, False)
                    self.live_carrier(m)
                    ok, why = True, None
                elif "check" in m:
                    ok, why = self.live_check(m)
                else:
                    ok, why = self.live_burst(m)
            except (ValueError, TypeError, binascii.Error) as e:
                ok, why = False, f"not a burst message: {type(e).__name__}"
                self.log("live-burst", ok=False, why=why)
            try:
                conn.send(json.dumps({"ok": ok, "why": why}).encode(), socket.MSG_DONTWAIT)
            except OSError:
                pass

    def appa_activity(self, radio, direction):
        """141B A.5.5.3.5.2: data sent or received on this link, including a direct Appendix A DTE."""
        if self.ale is None or self.arq is None or not isinstance(radio, str) or radio != self.ale.radio()[0]:
            return
        c = self.claims.get(radio)
        if not c or c.get("ale") != "linked" or (direction == "rx" and c.get("keyed")):
            return
        for peer, link in self.ale.links.items():
            if link["claim"] == c["claim"]:
                self.arq.activity(peer, time.monotonic())

    def live_carrier(self, m):
        arq = getattr(self, "arq", None)
        radio = m.get("radio")
        if arq is None or not isinstance(radio, str) or radio not in self.radios:
            return
        active = m["carrier"]
        if active:
            _, keyed = self.radio_at(radio)
            sample = m.get("carrier_sample_utc")
            if self.own_transmission(radio, {"carrier_sample_utc": sample, "last_data_sample_utc": sample}, keyed):
                return
        arq.live_carrier(radio, active, failed=m.get("failed") is True, rate=m.get("rate"))

    def new_heard(self):
        """status.heard starts empty at each start, seq counts from 1 again, and boot is new: an
        entry is named by (boot, seq) across restarts."""
        self.recent_payload_copies = []
        self.heard = []  # the last HEARD_MAX bursts sent up, newest first
        self.voice_payloads = deque(maxlen=HEARD_MAX)
        self.voice_decode = threading.BoundedSemaphore(1)
        self.heard_seq = 0
        self.boot = secrets.token_hex(8)

    # -- our own key's air time, for telling our own transmission from data received (live_burst)
    def key_state(self):
        return self.__dict__.setdefault("key_air", {"now": {}, "last": {}, "startup": {}})

    def key_on(self, c):
        """A key ordered under claim c: its order time (wall clock), for the air time of our own transmission. A
        running mover is stopped at once (mover_hold), before the order reaches the PTT owner."""
        c["keyed"] = True
        c["key_at"] = time.time()
        self.tx_orders = self.__dict__.get("tx_orders", 0) + 1  # cpu_activity's tx.orders
        self.key_state()["now"][c["radio"]] = c["key_at"]
        ale = getattr(self, "ale", None)
        if isinstance(ale, ale_ctl.Manager):
            ale.radio_tx(c["radio"], True)
        if getattr(self, "mover", None) is not None:
            self.mover_hold()

    def key_off(self, c, audio_start=None):
        """The key under claim c is over. audio_start: when its audio began (wall clock), where the key path told it
        (gale-key's played_end less what it played; the Pi's play_start): each such gives the radio's start-up, the
        order to its audio, kept as the least of the last KEY_STARTUP_KEEP."""
        c["keyed"] = False
        st = self.key_state()
        at = c.pop("key_at", None)
        st["now"].pop(c["radio"], None)
        if at is None:
            return
        ale = getattr(self, "ale", None)
        if isinstance(ale, ale_ctl.Manager):
            ale.radio_tx(c["radio"], bool(getattr(self, "unit_ale_t", {})))
        st["last"][c["radio"]] = (at, time.time())
        if isinstance(audio_start, (int, float)) and not isinstance(audio_start, bool) \
                and 0 <= audio_start - at <= ale_ctl.START_UP_MAX_S:
            ups = st["startup"].setdefault(c["radio"], [])
            ups.append(audio_start - at)
            del ups[:-KEY_STARTUP_KEEP]

    def own_transmission(self, radio, m, keyed):
        """Whether a burst decoded on radio was our own transmission: its air time overlaps this radio's key as it was
        on the air, from its audio's start (the order plus the radio's least measured start-up; the order itself while
        none is measured) to the key's end (now, while it keys). The burst's air time runs from the decoder's carrier
        sample time to its last data's, else its no-carrier's. The last data is the burst's data, decoded whole: on
        the 2026-12-01 run its stamp was 0.61 to 0.65 s before the sender's audio ended (the EOM and flush after it),
        while NO CARRIER's was 0.32 to 0.39 s after, the decoder's carrier timeout. A burst whose data ended before
        our audio began is data received (choice 6, 2026-12-01: Gangleri dropped Har's message, whole, as its own:
        its last data at t-0.75 s, NO CARRIER at t+0.25, Gangleri's audio from t+0.29, t its receipt's order).
        Without the burst's sample times, or a key's order time, keyed decides, as before."""
        b0 = m.get("carrier_sample_utc")
        b1 = m.get("last_data_sample_utc")
        if not isinstance(b1, (int, float)) or isinstance(b1, bool):
            b1 = m.get("no_carrier_sample_utc")
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (b0, b1)):
            return keyed
        st = self.key_state()
        up = min(st["startup"].get(radio) or [0.0])
        windows = []
        if radio in st["now"]:
            windows.append((st["now"][radio] + up, float("inf")))
        elif keyed:
            return True  # keyed with no order time of ours (a key this controller did not time)
        if radio in st["last"]:
            at, end = st["last"][radio]
            windows.append((at + up, end))
        return any(b1 > w0 and b0 < w1 for w0, w1 in windows)

    def radio_at(self, name):
        """Where radio name is ({"channel", "service", "since", ...}) and whether it is keyed now."""
        held = self.claims.get(name)
        keyed = bool(held and held.get("keyed"))
        if name == self.cat_radio():
            return self.at, keyed
        o = self.others.get(name)
        return (o or {}).get("at"), keyed

    def live_copy_check(self, m, data, radio, at):
        """Only a complete decode of a known local transmission earns the mark."""
        if m.get("complete") is not True or m.get("waveform") != "110A" or not at:
            return
        sample = m.get("carrier_sample_utc")
        if type(sample) not in (int, float):
            return
        entry = heard_entry(0, self.boot, data, at.get("service"), at.get("channel"), radio, m)
        mode, channel = entry["mode"], entry["channel"]
        if not mode or not channel:
            return
        expected = (entry["service"], channel, mode, entry["sha256"])
        event = dict(src="live", event="checked", stream=f"{radio}:live", waveform="110A", mode=mode,
                     bytes=len(data), sha256=entry["sha256"][:16], result=_cc.REAL,
                     why="full decoded payload matches the confirmed local transmission")
        now = time.time()
        # Appendix A reports Carrier Detect after processing the samples. Allow
        # a small delay around the confirmed key interval, and retain only
        # a short history for a receiver whose decode completes after unkey.
        slack = 5
        for copy in reversed(self.recent_payload_copies):
            if now - copy["ended"] <= 60 and copy["start"] - slack <= sample <= copy["ended"] + slack:
                if copy["expected"] == expected and radio not in copy["events"]:
                    copy["events"][radio] = event
                    self.emit_live(**event)
                    return
        for send in self.sends.values():
            copy = send.get("payload_copy")
            if copy and copy["start"] - slack <= sample <= now + slack and copy["expected"] == expected:
                copy["events"].setdefault(radio, event)
                return

    def queue_live_event(self, ev):
        """An RX event line of the live path, in order (reap writes one at a time)."""
        q = self.__dict__.setdefault("recorded_evidence", deque(maxlen=HEARD_MAX))
        if len(q) == q.maxlen:
            self.log("rx-event-not-written", why="recorded evidence queue full")
        q.append(ev)

    def live_far(self):
        return self.__dict__.setdefault("live_far_bursts", {})

    def live_heard_far(self, radio, m, data, digest):
        """A far station's burst, decoded live: its "decoded" line now, and kept for its content check."""
        ev = live_decoded_event(radio, m, data, digest)
        self.queue_live_event(ev)
        far = self.live_far()
        far[(radio, m.get("burst"))] = dict(ev, sha256_full=digest)
        while len(far) > LIVE_FAR_KEEP:
            del far[next(iter(far))]

    def live_check(self, m):
        """The live decoder's content check of a burst it delivered (tools/live_110a.py Checker): the
        "checked" line, for a far station's burst only (our own copy is live_copy_check's). (ok, why)."""
        far = self.live_far().pop((m.get("radio"), m.get("burst")), None)
        if far is None or far["sha256_full"] != m.get("sha256"):
            why = "no far station's burst with these bytes to check"
            self.log("live-check", ok=False, radio=m.get("radio"), burst=m.get("burst"), why=why)
            return False, why
        ev = live_checked_event(far, m.get("check"))
        self.queue_live_event(ev)
        entry = far.get("entry")
        if entry is not None:
            # The core reads it from status. A new dict: a status reply already made keeps the old one.
            record = m.get("check")
            if isinstance(record, dict) and record.get("payload_bytes") not in (None, far["bytes"]):
                record = None  # for other bytes, as live_checked_event says
            entry["check"] = dict(heard_check(ev["result"], record), why=ev.get("why") or "")
        self.log("live-check", ok=True, radio=m.get("radio"), burst=m.get("burst"), result=ev["result"])
        return True, None

    def start_payload_copy(self, send):
        if send["req"].get("payload_metadata") is None:
            return
        send["payload_copy"] = {
            "expected": (send["c"]["service"], send["c"]["channel"], send["payload_mode"], send["req"]["sha256"]),
            "start": time.time(), "events": {},
        }

    def observe_rx(self, m, decoded):
        radio = m.get("radio")
        if getattr(self, "metadata", None) and isinstance(radio, str) and radio in self.radios:
            at, keyed = self.radio_at(radio)
            if not self.own_transmission(radio, m, keyed):
                dial = self.tuned[0] if radio == self.cat_radio() and self.tuned else None
                self.metadata.heard(m, decoded, (at or {}).get("service"), (at or {}).get("channel"), dial,
                                    receiver=radio)

    def live_burst(self, m):
        """One burst from a live decoder: up to the core as one S_UNIDATA_INDICATION on the SIS
        socket of the current service, within the installed SIS encoder capacity. (ok, why)."""
        radio = str(m.get("radio") or "")
        data = base64.b64decode(m.get("data_b64") or "", validate=True)
        # Legacy Appendix A senders may omit the waveform. Normalize
        # explicit names before selecting completion and node policy.
        waveform = m.get("waveform")
        if waveform is not None:
            forms = {"110A": "110A", "110D": "110D", APPC_WAVEFORM.upper(): APPC_WAVEFORM}
            canonical = forms.get(waveform.strip().upper()) if isinstance(waveform, str) else None
            if canonical is None:
                why = "unknown live waveform"
                self.log("live-burst", ok=False, radio=radio, why=why)
                return False, why
            if canonical != waveform:
                m = dict(m, waveform=canonical)
        lag = None
        if isinstance(m.get("no_carrier_sample_utc"), (int, float)):
            lag = round(time.time() - m["no_carrier_sample_utc"], 3)
        digest = hashlib.sha256(data).hexdigest()
        info = {"radio": radio, "burst": m.get("burst"), "waveform": m.get("waveform"), "bytes": len(data),
                "sha256": digest[:16], "lag_s": lag}
        # The live senders use complete alone. If EOM is also supplied,
        # require agreement for C/D, including the value logged for D.
        eom = m.get("eom", True)
        complete = m.get("complete") is True and (eom is True or (type(eom) is int and eom == 1))
        if m.get("waveform") == "110D":
            info.update(mode=m.get("mode"), eom=complete)
            for field in ("carrier_sample_utc", "snr_db", "evm_db", "input_level_dbfs", "wid",
                          "modem_lines_skipped", "rate", "bf"):
                if type(m.get(field)) in (int, float):
                    info[field] = m[field]
        verdict = m.get("modem_verdict")
        if verdict is None and "modem_verdict" in m:
            verdict = "missing-verdict"
        if m.get("err") or ("success" in m and not modem_success(m) and verdict in (None, "accepted")):
            verdict = "decode-failed"
        # These two burst receivers deliver only whole messages. The 110A
        # Appendix A feed also carries prefixes, including voice evidence.
        if (m.get("waveform") in ("110D", APPC_WAVEFORM) and not complete
                and verdict in (None, "accepted")):
            verdict = "no-eom"
        self.observe_rx(m, bool(data) and verdict in (None, "accepted") and m.get("complete", True) is True)
        if verdict is not None and verdict != "accepted":
            if verdict not in ("quality-rejected", "decode-failed", "aborted", "missing-verdict", "no-eom"):
                verdict = "unknown"
            why = f"live modem did not verify the burst ({verdict})"
            arq = getattr(self, "arq", None)
            if arq is not None and verdict in ("quality-rejected", "decode-failed"):
                arq.live_carrier(radio, False, failed=True, rate=m.get("rate"))
            self.log("live-burst", ok=False, why=why, **info)
            return False, why
        if radio in self.radios and data:
            at, keyed = self.radio_at(radio)
            self.live_copy_check(m, data, radio, at)
        if radio not in self.radios:
            why = "no such radio in the radio table"
        elif not data:
            why = "the burst carries no bytes"
        else:
            keyed = self.own_transmission(radio, m, keyed)  # our own transmission: its air time overlaps our key's
            svc = (at or {}).get("service")
            if not keyed:
                self.live_heard_far(radio, m, data, digest)
            if svc and not keyed and self.ale is not None and radio == self.ale.radio()[0]:
                # Data received on the radio of an ALE link is activity on the link, whether or not the core takes
                # it up: MIL-STD-188-141B A.5.5.3.5.2, "If no voice, data, or control traffic is sent or received
                # by a station within ... Twa". ale-link is told (ACTIVITY), so its Twa starts over.
                self.ale.heard(svc)
            node_waveform = m.get("waveform") not in ("110D", APPC_WAVEFORM)
            took = not keyed and node_waveform and getattr(self, "arq", None) is not None and \
                self.arq.heard_burst(radio, data, m.get("carrier_sample_utc"), m.get("rate"), m.get("quality_db"))
            if took == "withheld":
                # the 5066 sync, and no D_PDU deframes: never to the core, and said so (issue #96)
                self.log("live-burst", ok=False, service=svc, to="withheld", why=arq_ctl.WITHHELD_WHY, **info)
                return True, None
            if took:
                # 5066 D_PDUs: to the node, never to the core (tools/arq_ctl.py heard_burst)
                self.log("live-burst", ok=True, service=svc, to="5066 node", **info)
                return True, None
            if not keyed and node_waveform and node_payload(data):
                # A stopped/unbound node cannot turn a D_PDU into a U_PDU.
                self.log("live-burst", ok=False, service=svc, to="withheld",
                         why="5066 framing on a radio without an accepting node", **info)
                return True, None
            if self.sis is None:
                why = self.sis_why or "no SIS server"
            elif keyed:
                why = "heard while this radio was keyed: our own transmission"
            elif not svc:
                why = "the radio is on no channel of a service"
            elif svc not in self.sis.services():
                why = f"{svc} has no SIS socket on this station"
            elif len(data) > getattr(sis, "MAX_INDICATION_UPDU", sis.MTU):
                # A.2.1.3(6) excludes received traffic from the request MTU.
                # Older Link servers still refuse larger indications. Keep a
                # burst whole and report their limit instead of splitting it.
                limit = getattr(sis, "MAX_INDICATION_UPDU", sis.MTU)
                why = f"the burst is {len(data)} bytes, over the SIS indication capacity of {limit}: kept for debug"
            else:
                # The entry is written first, then the indication, then its result: the core reads
                # the details from status by the U_PDU's sha256. The indication never waits on it.
                self.heard_seq += 1
                entry = heard_entry(self.heard_seq, self.boot, data, svc, (at or {}).get("channel"), radio, m)
                voice_modes = self.tables[svc]["radio"].get("voice_modes", ())
                if gale_voice is not None and m.get("complete") is True and voice_modes:
                    voice = gale_voice.live_profile(data, entry["waveform"], entry["mode"], voice_modes)
                    if voice is not None:
                        entry["voice"] = voice
                        self.voice_payloads.append((entry, data))
                # The content check (110A only) reports seconds later, on this same entry (live_check).
                entry["check"] = {"state": "waiting" if m.get("waveform") in (None, "110A") else "none"}
                far = self.live_far().get((radio, m.get("burst")))
                if far is not None:
                    far["entry"] = entry
                self.heard.insert(0, entry)
                del self.heard[HEARD_MAX:]
                sent = self.sis.indicate(svc, int(self.conf["sap-operator"]), data)
                entry["delivered"] = sent
                ok = sent > 0
                self.log("live-burst", ok=ok, service=svc, channel=(at or {}).get("channel"), delivered=sent,
                         **info, **({} if ok else {"why": "the core is not bound on its SAP"}))
                return ok, None if ok else "the core is not bound on its SAP"
        self.log("live-burst", ok=False, why=why, **info)
        return False, why

    def req_voice_audio(self, req):
        service, boot, seq = req.get("service"), req.get("boot"), req.get("seq")
        start, limit = req.get("from_sample"), req.get("max_samples")
        if (type(seq) is not int or type(start) is not int or start < 0 or
                type(limit) is not int or not 1 <= limit <= 16_000):
            return {"ok": False, "reason": "invalid voice audio sample range or sequence"}
        clip = next(((entry, data) for entry, data in self.voice_payloads
                     if (entry["service"], entry["boot"], entry["seq"]) == (service, boot, seq)), None)
        if clip is None or gale_voice is None:
            return {"ok": False, "reason": "live voice audio is no longer available"}
        entry, payload = clip
        problem = gale_voice.decoder_problem(entry["voice"]["profile"])
        if problem is not None:
            return {"ok": False, "reason": problem}

        def decode():
            if not self.voice_decode.acquire(blocking=False):
                return {"ok": False, "reason": "the voice decoder is busy"}
            try:
                with tempfile.TemporaryDirectory(prefix="gale-voice-") as directory:
                    output = os.path.join(directory, "speech.wav")
                    gale_voice.decode_live(payload, output)
                    with wave.open(output, "rb") as source:
                        total = source.getnframes()
                        offset = min(start, total)
                        source.setpos(offset)
                        pcm = source.readframes(limit)
                        count = len(pcm) // 2
                        rate = source.getframerate()
                return {"ok": True, "pcm": base64.b64encode(pcm).decode("ascii"),
                        "rate": rate, "channels": 1, "seconds": count / rate,
                        "next_sample": offset + count, "done": offset + count == total}
            except (gale_voice.Refused, gale_voice.Failed, OSError, wave.Error):
                return {"ok": False, "reason": "the live speech decoder could not decode this clip"}
            finally:
                self.voice_decode.release()
        return ("thread", decode)

    def core_cgroup(self):
        """(path, None): the one control group SIS is served to. core-cgroup when gale-rx.conf sets
        it, else what systemd gives for core-unit (sis.unit_cgroup). (None, why) with neither."""
        over, unit = self.conf.get("core-cgroup", ""), self.conf.get("core-unit", "")
        if over:
            if sis.valid_cgroup(over):
                return over, None
            return None, "core-cgroup in gale-rx.conf is not a control group's path: every SIS client is refused"
        if not unit:
            return None, "no core-unit is set: every SIS client is refused"
        return sis.unit_cgroup(unit, systemd_bin("systemctl") or "systemctl")

    def sis_peer(self, path, why, first=False):
        """The control group found for the core, or why there is none: with none every SIS client
        is refused, status.sis says why, and systemd is asked again every CORE_CGROUP_RETRY_S (the
        core's unit has no control group until it runs, and may start after the controller). Once
        found it is kept until the controller stops: never asked again."""
        if self.sis is None or self.sis.cgroup is not None:
            return
        before = self.sis.why
        self.sis.set_peer(path, why)
        if first or self.sis.why != before:
            self.log("sis-peer", ok=self.sis.cgroup is not None,
                     **({"cgroup": self.sis.cgroup} if self.sis.cgroup else {"why": self.sis.why}))
        again = self.sis.cgroup is None and self.conf.get("core-unit") and not self.conf.get("core-cgroup")
        self.sis_ask_at = time.monotonic() + core_cgroup_retry_s() if again else None

    def cgroup_thread(self):
        """In a thread: ask systemd again; the answer is picked up by poll_controller."""
        path, why = self.core_cgroup()
        with self.lock:
            self.done.append(("cgroup", None, path is not None, path, why))

    def req_arq_tx_mode(self, req):
        """Set the 5066 radio transmit override in memory. An empty mode restores the configuration."""
        if self.arq is None:
            return {"ok": False, "reason": "tools/arq_ctl.py is not installed"}
        ok, why = self.arq.set_tx_mode(req.get("mode"))
        return {"ok": ok, **({"tx_mode": self.arq.tx_mode_view()} if ok else {"reason": why})}

    def req_payload_test_park(self, req):
        """Choice 6 only. Clear explicitly, or expire after one browser walk if the driver dies."""
        label = req.get("channel")
        if label is None:
            self.payload_test_park = None
            return {"ok": True}
        table = self.service_table(req)
        svc = table["service"]
        row, why = self.channel_of(svc, label)
        if (not table["keying"].get("step0_bench") or not table["transmit"] or why
                or row["mode"] != DEFAULT_MODE or self.scan is None or not self.scan.service_on(svc)
                or self.table_refusal(table, row, {"control": "local"})
                or self.cat_radio() is None or self.pick_radio(row)[0] != self.cat_radio()):
            raise Refused("no eligible Step 0 payload park")
        self.payload_test_park = (svc, label, time.monotonic() + 31 * 60)
        return {"ok": True}

    def req_arq_test_drop(self, req):
        """The 5066 test drop, set by choice 6 for its ARQ leg and cleared after it (tools/arq_ctl.py): in memory, so a
        restart or a deploy clears it, and T2 fails while it is on."""
        if self.arq is None:
            return {"ok": False, "reason": "tools/arq_ctl.py is not installed"}
        ok, why = self.arq.set_test_drop(req.get("spec"))
        return {"ok": ok, **({"test_drop": self.arq.drop_setting() or None} if ok else {"reason": why})}

    def req_arq_test_hold(self, req):
        """--test-fakes only (the T1 stand): the next transmission the gate passes on the channel air is held spec
        seconds, as a PTT owner holds an order, so T1 can end the link under it (issue #95). T2 fails while it is set."""
        if self.arq is None:
            return {"ok": False, "reason": "tools/arq_ctl.py is not installed"}
        ok, why = self.arq.set_test_hold(req.get("spec"))
        return {"ok": ok, **({"test_hold": self.arq.view()["test_hold"]} if ok else {"reason": why})}

    def req_arq_air_inject(self, req):
        """--test-fakes only (the T1 stand): D_PDUs (hex) heard on the 5066 node's air, carrier on and off around them,
        so a frame from a third station, or one with no link, goes through the receive filter as heard."""
        if self.arq is None:
            return {"ok": False, "reason": "tools/arq_ctl.py is not installed"}
        try:
            raw = bytes.fromhex(str(req.get("hex") or ""))
        except ValueError:
            return {"ok": False, "reason": "arq_air_inject: hex"}
        n = len(self.arq.rx)
        for t, p in (("C", b""), ("F", raw), ("c", b"")):
            self.arq.on_air(t, p)
        return {"ok": True, "heard": list(self.arq.rx)[n:] if len(self.arq.rx) > n else list(self.arq.rx)[-1:]}

    def arq_indicate(self, svc, p):
        """A message the 5066 node delivered (with ARQ), up to the core's client on its SAP, with the node's own
        addresses (tools/arq_ctl.py)."""
        if self.sis is None or svc is None:
            return 0
        return self.sis.indicate(svc, p["dest_sap"], p["updu"], p["priority"], p["dest_addr"], p["src_addr"],
                                 p["src_sap"], p["tx_mode"])

    def note_last(self, entry):
        self.last.insert(0, entry)
        del self.last[LAST_SENDS:]
        return entry

    def sis_note(self, svc, req, result, why):
        """A message answered without a send: status.last keeps the sentence under its sha256."""
        self.note_last({"send": None, "sha256": req["sha256"], "service": svc, "channel": None,
                        "result": result, "why": why})
        self.log("send-done", ok=result == "keyed", why_code=result)

    def req_sis_payload_mode(self, req, conn):
        service, sap = req.get("service"), req.get("sap")
        digest, mode = req.get("sha256"), req.get("payload_mode")
        peer = req.get("arq_peer", "")
        recipient = req.get("recipient", "")
        required_channel = req.get("required_channel", "")
        if not isinstance(service, str) or type(sap) is not int or not isinstance(mode, str) or not isinstance(peer, str) \
                or not isinstance(recipient, str):
            return {"ok": False, "reason": "invalid SIS submission metadata"}
        if not isinstance(required_channel, str):
            return {"ok": False, "reason": "invalid SIS channel requirement"}
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            return {"ok": False, "reason": "invalid payload digest"}
        radio = (self.tables.get(service) or {}).get("radio", {})
        modes = radio.get("payload_modes", ())
        standing = req.get("standing")
        automatic = sap == int(self.conf["sap-automatic"])
        if required_channel:
            _, why = self.channel_of(service, required_channel)
            if why or automatic or peer:
                return {"ok": False, "reason": "invalid SIS channel requirement"}
        if automatic:
            if standing not in ("machine", "routing", "auto_qsl"):
                return {"ok": False, "reason": "automatic metadata must name its standing mode"}
        elif standing is not None:
            return {"ok": False, "reason": "operator metadata must not name a standing mode"}
        voice = gale_voice.melpe_mode_profile(mode) if gale_voice is not None else None
        voice_allowed = voice and voice in radio.get("voice_modes", ()) and not peer and not automatic
        if not voice_allowed and ((mode and mode not in modes) or
                                  (not modes and not peer and not recipient and not automatic and
                                   not required_channel)):
            return {"ok": False, "reason": "payload mode is not configured for this service"}
        pid = sis.peer_pid(conn)
        bound = [client for client in self.sis.clients.values()
                 if pid is not None and client.service == service and client.sap == sap
                 and sis.peer_pid(client.sock) == pid]
        if len(bound) != 1:
            return {"ok": False, "reason": "no unique bound SIS connection for payload mode metadata"}
        queue = bound[0].payload_metadata
        if len(queue) >= 16:
            return {"ok": False, "reason": "too many outstanding payload mode registrations"}
        queue.append((digest, mode, time.monotonic() + 10, peer or recipient, standing, required_channel))
        # The reply repeats the recipient: the core knows by it that this controller checks it (arq_recipient_refusal).
        return {"ok": True, **({"required_channel": required_channel} if required_channel else {}),
                **({"recipient": recipient} if recipient else {})}

    def arq_recipient_refusal(self, svc, recipient):
        """Why a message may not go to the 5066 node, or None. The node sends to the linked station alone, so a message
        for another station, for all stations or for no named recipient is refused (mARScom-web #11). With no link up
        the node gives its own reason."""
        peer, addr, _, _ = self.arq.link()
        if peer is None or (recipient and self.arq.node_addr(recipient) == addr):
            return None
        label = self.arq.peer_label(svc, peer)
        if not recipient:
            said = "the core did not say who this message is for"
        elif recipient.upper() == "ALL" or self.arq.node_addr(recipient) is not None:
            said = f"this message is for {recipient}"
        else:
            said = f"this station does not know {recipient} as an address of {label}"
        return f"the link to {label} is up, and {said}. End that link, then send the message again"

    def sis_submit(self, cid, svc, kind, req):
        """Send sequence, step 1, for a message on svc's socket; then the burst is built (from a
        thread) and the send waits for a radio. None when taken; (reason, why) to reject now. A
        message with ARQ goes to the 5066 node instead (tools/arq_ctl.py)."""
        table = self.tables.get(svc)
        if table is None or not table["transmit"]:
            return sis.UD_REJ_UNKNOWN, f"{services.shown(svc)} does not transmit on this station"
        modes = table.get("radio", {}).get("payload_modes", ())
        metadata = req.get("payload_metadata")
        automatic = kind == "automatic"
        mode, peer, standing, required_channel = self.conf["waveform-mode"], "", None, ""
        clip = gale_voice.melpe_clip(req["updu"]) if gale_voice is not None else None
        if metadata is None:
            if modes or automatic or clip is not None:
                return sis.UD_REJ_UNKNOWN, "submission metadata missing"
        else:
            digest, override, deadline, peer, approved_mode, required_channel = metadata
            voice = gale_voice.melpe_mode_profile(override) if gale_voice is not None else None
            if digest != req["sha256"] or time.monotonic() >= deadline:
                return sis.UD_REJ_UNKNOWN, "submission metadata does not match this submission"
            if voice or clip is not None:
                if req.get("tx_mode") == sis.TX_ARQ:
                    return sis.UD_REJ_UNKNOWN, "voice clips use non-ARQ"
                if (clip is None or voice != clip[0] or kind != "operator" or
                        voice not in table.get("radio", {}).get("voice_modes", ())):
                    return sis.UD_REJ_UNKNOWN, "digital voice mode requires a matching authorized MELPe clip"
            elif override and override not in modes:
                return sis.UD_REJ_UNKNOWN, "submission metadata does not match this submission"
            mode = override or mode
            standing = approved_mode
        if automatic:
            if standing not in table["messages"]["automatic_modes"]:
                return sis.UD_REJ_UNKNOWN, f"standing mode is not configured for service {svc}"
            with self.lock:
                granted = standing in self.grants.get(svc, ())
            if not granted:
                return sis.UD_REJ_UNKNOWN, f"no standing grant for {standing} in service {services.shown(svc)}"
        # Transport is decided before either radio builds a plain burst. An operator
        # receipt can arrive with the non-ARQ SIS default even on a made link.
        requested = req.get("tx_mode") == sis.TX_ARQ
        linked = (kind == "operator" and getattr(self, "arq", None) is not None
                  and self.arq.established(svc))
        self.log("sis-route", kind=kind, requested_arq=requested, established=linked,
                 why_code="requested-arq" if requested else "link-arq" if linked else "plain",
                 bytes=len(req["updu"]))
        if requested or linked:
            if clip is not None:
                return sis.UD_REJ_UNKNOWN, "voice clips use non-ARQ"
            if required_channel:
                return sis.UD_REJ_UNKNOWN, "a required channel is only supported for non-ARQ submissions"
            if getattr(self, "arq", None) is None:
                return sis.UD_REJ_UNKNOWN, "tools/arq_ctl.py is not installed: no ARQ"
            why = self.arq_recipient_refusal(svc, peer)
            if why:
                return sis.UD_REJ_UNKNOWN, why
            # The node always requests ARQ delivery confirmation. Keep the core's
            # mode so SIS answers a promoted receipt with LOCAL_SENT only then.
            return self.arq.submit(cid, svc, kind, dict(req, arq_peer=peer, standing=standing))
        label = self.send_channel(svc)
        if label is None:
            return sis.UD_REJ_UNKNOWN, f"no channel for service {services.shown(svc)}"
        if required_channel and label != required_channel:
            return sis.UD_REJ_UNKNOWN, f"this submission requires channel {required_channel}"
        row, why = self.channel_of(svc, label)
        if why:
            return sis.UD_REJ_UNKNOWN, why
        c = {"service": svc, "channel": label, "kind": kind, "control": "local" if kind == "operator" else "automatic",
             "standing": standing}
        why = self.table_refusal(table, row, c)
        if why is None:
            why = self.pick_radio(row)[1]
        if self.unit():
            outbox = self.unit_spool()
            if why is None and self.unit_halt:
                why = radio_head.HALTED_LATER
            if why is None and kind != "operator":
                if not automatic or standing not in UNIT_TRAFFIC_MODES:
                    why = "the radio head takes automatic traffic only under machine or auto_qsl"
                else:
                    why = self.unit_ale_refusal()
        else:
            outbox = self.host.get("outbox")
        if why is None and not outbox:
            why = "no outbox in gale-key's host file: the controller takes no send"
        if why:
            return sis.UD_REJ_UNKNOWN, why
        mono = time.monotonic()
        ttd = mono + req["ttl"] * sis.TTL_UNIT_S if req["ttl"] else None  # 0: no TTL of its own (A.2.1.6)
        sid = self.new_id("K")
        wav = os.path.join(os.path.expanduser(outbox), f"sis-{req['sha256'][:16]}-{sid}.wav")
        s = {"send": sid, "cid": cid, "req": req, "c": c, "wav": wav, "wav_sha256": None, "state": "building", "claim": None,
             "payload_mode": mode,
             "ttd": ttd, "deadline": min(x for x in (mono + float(self.conf["send-wait-s"]), ttd) if x is not None),
             "entry": None}
        self.sends[sid] = s
        threading.Thread(target=self.build, args=(sid, req["updu"], wav, mode, label), daemon=True).start()
        self.log("send-accepted", kind=kind, ok=True)
        return None

    def build(self, sid, updu, wav, mode=None, channel=None):
        """In a thread: the burst, through the one replaceable step (BURST_BUILDER), then the
        WAV's sha256, taken at once: the order to gale-key carries it (keyer_order), so what is
        keyed is the WAV as it was built. A WAV that cannot be read then rejects the message."""
        digest = None
        try:
            conf = self.conf if mode is None else {**self.conf, "waveform-mode": mode}
            if getattr(self, "alc", None) and self.unit():
                conf = {**conf, "unit-gain-db": self.alc.gain(payload_waveform(conf["waveform-mode"]), channel)}
            BURST_BUILDER(updu, wav, conf)
            why = None
        except BurstError as e:
            why = str(e)
        except Exception as e:  # noqa: BLE001 - a builder that fails rejects the message, never keys it
            why = f"the burst could not be built ({type(e).__name__})"
        if why is None:
            try:
                digest = sha256_file(wav)[0]
            except OSError as e:
                why = f"the burst could not be read after it was built ({type(e).__name__})"
        with self.lock:
            self.done.append(("burst", sid, why is None, (wav, digest), why))

    def burst_done(self, sid, ok, built, why):
        wav, digest = built
        s = self.sends.get(sid)
        if s is None:  # dropped while it was built
            self.dropped_builds.discard(sid)
            self.remove_spool(wav)
            return
        if not ok:
            self.finish(s, "refused", why)
            return
        s["wav_sha256"] = digest
        if self.ttl_out(s, time.monotonic()):
            return
        table = self.tables[s["c"]["service"]]
        if self.unit():  # check the WAV and shutdown state before tuning
            try:
                s["wav_s"] = radio_head.wav_seconds(wav)  # the WAV's header only
            except (OSError, EOFError, radio_head.wave.Error):
                s["wav_s"] = None
            why = self.unit_key_refusal(table, s["wav_s"])
            if why:
                self.finish(s, "refused", why)
                return
        row, why = self.channel_of(s["c"]["service"], s["c"]["channel"])
        radio, why = self.pick_radio(row) if why is None else (None, why)
        if why:
            self.finish(s, "refused", why)
            return
        held = self.claims.get(radio)
        if held is not None and held.get("ale") == "moving" and held["service"] == s["c"]["service"]:
            self.finish(s, "refused", "the ALE follow-on channel is not ready")
            return
        link = self.ale.link_for(s["c"]["service"], radio, s["c"]["channel"]) if self.ale is not None else None
        if link is not None:
            # The message goes on the link that holds the channel: now, when the link is free and no message waits for
            # it, else in its turn, after those before it (poll_link_waits). It takes no claim of its own behind the
            # link's: that claim is never granted while the link holds the radio (choice 6, 2026-12-01: a message
            # accepted while another rode was refused at send-wait-s).
            s["link"] = link["claim"]
            if self.ale.ride(s["c"]["service"], radio, s["c"]["channel"]) is link and not self.ahead_on_link(s, link):
                self.ride_link(s, link)
            else:
                s["state"] = "link-wait"
                self.log("send-waits-link", kind=s["c"]["kind"], channel=s["c"]["channel"],
                         ahead=len(self.link_waiters(link)) - 1)
            return
        self.send_claim(s, radio)

    def send_claim(self, s, radio):
        """The send sequence's own claim for a message no link carries (step 2)."""
        table = self.tables[s["c"]["service"]]
        cl = self.add_claim(radio, "send", s["c"]["service"], s["c"]["kind"], table["priority"][s["c"]["kind"]],
                            float(self.conf["claim-max-s"]), False, channel=s["c"]["channel"], send=s["send"],
                            sub=s["req"]["priority"])
        s["claim"], s["state"] = cl["claim"], "waiting"

    def ride_link(self, s, link):
        """The message rides the link's claim now (no claim of its own, no retune of its own)."""
        link["send"] = s["send"]
        s["claim"], s["state"] = link["claim"], "waiting"
        self.log("send-rides-link", kind=s["c"]["kind"], channel=s["c"]["channel"])

    def ahead_on_link(self, s, link):
        """True while a message taken before s, for the same service and channel, has not yet had its turn on link: one
        still waiting there, or one still being built (each burst is built on a thread of its own, so a later message
        can be built first; it must not ride ahead of the earlier)."""
        for x in self.sends.values():
            if x is s:
                return False
            if x["c"]["service"] != s["c"]["service"] or x["c"]["channel"] != s["c"]["channel"]:
                continue
            if x.get("state") == "building" or (x.get("state") == "link-wait" and x.get("link") == link["claim"]):
                return True
        return False

    def link_waiters(self, link):
        """The messages waiting their turn on link's claim, in the order they were accepted."""
        return [x for x in self.sends.values() if x.get("state") == "link-wait" and x.get("link") == link["claim"]]

    def poll_link_waits(self, mono):
        """Each pass: messages waiting their turn on an ALE link, in the order they were accepted. The first rides as
        soon as the link is free; one whose TTL or send-wait-s runs out first is refused with its why; and when the link
        ends before its turn, it goes back to the send sequence's own claim, as any message no link carries: it is
        never keyed as if it had ridden."""
        for s in list(self.sends.values()):
            if s.get("state") != "link-wait":
                continue
            c = self.claim_by_id(s["link"])
            if mono > s["deadline"]:
                if not self.ttl_out(s, mono):
                    self.finish(s, "refused", f"it waited send-wait-s ({float(self.conf['send-wait-s']):g} s) for its "
                                              "turn on the ALE link: not keyed")
                continue
            if c is None or c.get("ale") != "linked" or self.claims.get(c["radio"]) is not c:
                self.log("send-link-ended", kind=s["c"]["kind"], channel=s["c"]["channel"],
                         why="the ALE link it waited for ended before its turn: it goes as a send of its own, not on "
                             "the link")
                s.pop("link", None)
                row, why = self.channel_of(s["c"]["service"], s["c"]["channel"])
                radio, why = self.pick_radio(row) if why is None else (None, why)
                if why:
                    self.finish(s, "refused", why)
                else:
                    self.send_claim(s, radio)
                continue
            if not self.ahead_on_link(s, c) and self.ale.ride(s["c"]["service"], c["radio"], s["c"]["channel"]) is c:
                self.ride_link(s, c)

    def ttl_out(self, s, mono):
        """True, and the message rejected with reason 1, when its TTL has run out before the key."""
        if s["ttd"] is None or mono < s["ttd"]:
            return False
        self.finish(s, "refused", "the time to live ran out before the key: not keyed", sis.UD_REJ_TTL_EXPIRED)
        return True

    def sis_dropped(self, cid):
        """The client unbound or its connection closed: every message held and not yet keyed is
        dropped; a key under way runs to its end and is logged."""
        for s in list(self.sends.values()):
            if s["cid"] != cid:
                continue
            s["cid"] = None
            if s["state"] in ("ordered", "unknown"):
                continue
            self.sends.pop(s["send"], None)
            c = self.claim_by_id(s["claim"])
            if c is not None:
                self.after_send(c, "sis-disconnect") if c["granted"] else self.release(c, "dropped")
            if s["state"] == "building":
                self.dropped_builds.add(s["send"])
            else:
                self.remove_spool(s["wav"])
            self.log("send-dropped", kind=s["c"]["kind"], why="the client unbound")

    # -- the station controller: the claim line and the send sequence
    def slot_claim(self, radio):
        """(priority, service) of the schedule slot the radio is on, or None (a park yields at once)."""
        t = self.target
        if t is None and self.sched is not None:  # just released: the schedule's target now
            t = self.current_target(self.clock.now())
        t = t or {}
        if radio != self.cat_radio() or t.get("kind") != "net" or t.get("service") not in self.tables:
            return None
        return self.tables[t["service"]]["priority"]["radio"], t["service"]

    def grant(self):
        """One line of claims per radio: the highest number first, equal numbers by the SIS
        priority of their message, then in arrival order. A granted claim is never taken back. A
        schedule slot at an equal or higher number than the first waiting claim keeps the radio
        until the slot ends; a lower one yields at once."""
        for radio in sorted({e["radio"] for e in self.line}):
            waiting = sorted((e for e in self.line if e["radio"] == radio), key=line_order)
            held = self.claims.get(radio)
            if held is None:
                slot = self.slot_claim(radio)
                if slot is not None and slot[0] >= waiting[0]["priority"]:
                    for e in waiting:
                        e["why"] = f"waiting for the {slot[1]} schedule slot to end (priority {slot[0]})"
                    continue
                # A completion can release the radio before poll_controller expires waiters.
                send = self.sends.get(waiting[0].get("send"))
                if send is not None and time.monotonic() > send["deadline"]:
                    continue
                held = waiting.pop(0)
                self.line.remove(held)
                held.update(granted=True, since=utc_text(self.clock.now()), since_mono=time.monotonic(), why="")
                self.claims[radio] = held
                self.log("claim-granted", kind=held["kind"], count=len(waiting))
            for e in waiting:
                e["why"] = (f"the radio is claimed by a {services.shown(held['service'])} {held['kind']} claim "
                            f"(priority {held['priority']})")

    def poll_grants(self, mono):
        """Read gale-key's grants every GRANTS_POLL_S. gale-key ends a grant by itself (the core does not answer, EMCON,
        a cap), and no reply carries that to the controller: the steps' ALE ANSWER row and the status said
        granted for a grant gale-key had revoked, and the station refused its answer frames. A radio head holds
        its own grants, so it asks nothing."""
        if self.no_radio or mono < self.grants_due or self.unit():
            return
        self.grants_due = mono + GRANTS_POLL_S
        threading.Thread(target=self.ask_thread, args=("grants", None, {"cmd": "status"}, 5.0), daemon=True).start()

    def poll_controller(self, mono):
        """Each pass of the loop: what the gale-key and burst threads finished, claims held past
        hold_s (never a claim that holds an ALE link), sends that waited too long, the line, and the send sequence for each send whose
        claim is granted."""
        self.poll_later(mono)
        self.poll_gate(mono)
        self.tuner_retry(mono)
        if self.sis_ask_at is not None and mono >= self.sis_ask_at:
            self.sis_ask_at = None  # set again by sis_peer, when the answer is still none
            threading.Thread(target=self.cgroup_thread, daemon=True).start()
        with self.lock:
            done, self.done = self.done, []
        for tag, ident, sent, rep, why in done:
            if tag in ("key", "ale", "arq", "step") and sent and why is not None:
                # gale-key took a key order and gave no answer: the transmitter may still be keyed.
                self.tx_unknown_until = time.monotonic() + ORDER_TIMEOUT_S
            if tag == "burst":
                self.burst_done(ident, sent, rep, why)
            elif tag == "cgroup":
                self.sis_peer(rep, why)
            elif tag == "grants":
                self.note_keyer(rep)
                if rep is not None:
                    self.note_grants(rep, requested=ident)
            elif tag == "unit":
                self.unit_done(ident, rep)
            elif tag == "step":
                self.step_done(ident)
            elif tag == "ale":
                if self.ale is not None:
                    self.ale.order_done(ident, sent, rep, why)
            elif tag == "ale-unit":
                self.unit_ale_done(ident, rep)
            elif tag == "arq-built":
                air = self.arq.air if getattr(self, "arq", None) is not None else None
                if air is not None and air.kind == "radio":
                    air.built(ident, rep[0], why, rep[1])
                elif rep[0] is not None:
                    self.remove_spool(rep[0].wav)
            elif tag in ("arq", "arq-unit"):
                self.arq_key_done(tag, ident, sent, rep, why)
            else:
                self.order_done(ident, sent, rep, why)
        self.arq_emcon_watch(mono)
        self.release_deferred(mono)
        self.release_held_past(mono)
        if self.step is not None and self.claim_by_id(self.step["claim"]) is None:
            self.step = None  # its claim ended at hold_s with no act: nothing is held
        for s in list(self.sends.values()):
            c = self.claim_by_id(s["claim"])
            if s["state"] == "waiting" and c is not None and not c["granted"] and mono > s["deadline"]:
                self.line.remove(c)
                if not self.ttl_out(s, mono):
                    self.finish(s, "refused", "the radio was not free")
            elif s["state"] == "unknown":  # gale-key did not answer: its result file decides
                res = read_result(s["wav"])
                if res is not None or mono > s["until"]:
                    if getattr(self, "metadata", None):
                        self.metadata.finish(("data", s["send"]), {"keyed": (res or {}).get("result") == "keyed"})
                    self.finish(s, "keyed" if res and res["result"] == "keyed" else "refused",
                                str(res.get("why") or "") if res else
                                "gale-key did not answer and wrote no result: the frame may have gone out")
        self.poll_link_waits(mono)
        self.grant()
        for s in list(self.sends.values()):
            c = self.claim_by_id(s["claim"])
            if s["state"] == "waiting" and c is not None and c["granted"]:
                self.send_steps(s, c)
            elif s["state"] == "ale-hold" and c is not None:
                if self.ale is None or self.ale.hold():
                    self.order(s, c)
                elif mono > s["hold_until"]:
                    self.finish(s, "refused", "ale-link did not give the radio for the message (HOLD): not keyed")
                    self.after_send(c, "hold-timeout")
            elif s["state"] == "tuner" and c is not None:
                if not self.tuner_busy():
                    self.ride_hold(s, c)
                elif mono > s["tuner_until"]:
                    self.finish(s, "refused", "the tuner did not answer: not keyed")
                    self.after_send(c)

    def send_steps(self, s, c):
        """Send sequence, steps 3 to 5: tune, read back, check again. Then step 6, the order to
        gale-key, once the tuner has been told the channel and has answered: the tuner moves its
        relays only with RF off, so no key is ordered while its recall may still run."""
        table = self.tables.get(s["c"]["service"])
        row, why = self.channel_of(s["c"]["service"], s["c"]["channel"])
        if why is None:
            why = self.table_refusal(table, row, s["c"])
        if why is None:
            why = self.claim_tune(c, row)
        if why is None:  # step 5, against what was read back (claim_tune: the dial is the channel's)
            why = self.table_refusal(table, row, s["c"], dial=row["dial_hz"])
        if why:
            self.finish(s, "refused", why)
            self.after_send(c)
            return
        if self.tuner_busy():
            s["state"], s["tuner_until"] = "tuner", time.monotonic() + CORE_TIMEOUT_S + 5
            return
        self.ride_hold(s, c)

    def ride_hold(self, s, c):
        """A message riding an ALE link: ale-link holds the radio for it (HOLD, HELD), so nothing of
        its keys over the burst; then step 6. Any other send: step 6 at once."""
        if c.get("ale") and self.ale is not None and not self.ale.hold():
            s["state"], s["hold_until"] = "ale-hold", time.monotonic() + ale_ctl.HELD_WAIT_S
            return
        self.order(s, c)

    def ride_over(self, c):
        """A message on a link is over: ale-link is told of the traffic and the hold ends; the claim
        stays the link's. Any other send: step 8."""
        if c.get("ale") and self.ale is not None:
            self.ale.ride_done(c)
        self.after_send(c)

    def order(self, s, c):
        """Step 6: order gale-key to key, from a thread (gale-key answers when the key is over).
        Not once the message's TTL has run out: the key must start before it does."""
        if self.ttl_out(s, time.monotonic()):
            self.after_send(c, "ttl")
            return
        # A plain burst may have waited through CAS setup. Do not key it on
        # the newly established link or silently resubmit an old queued send.
        if (s["c"]["kind"] == "operator" and getattr(self, "arq", None) is not None
                and self.arq.established(s["c"]["service"])):
            self.finish(s, "refused", "5066 link established while waiting: submit again with ARQ")
            self.after_send(c)
            return
        if self.unit():
            self.unit_order(s, c)
            return
        try:
            order = self.keyer_order(s, c)
        except BurstError as e:
            self.finish(s, "refused", str(e))
            self.after_send(c)
            return
        s["state"] = "ordered"
        self.start_payload_copy(s)
        s["entry"] = self.note_last({"send": s["send"], "sha256": s["req"]["sha256"], "service": s["c"]["service"],
                                     "channel": s["c"]["channel"], "result": "unknown", "why": ""})
        self.key_on(c)
        if getattr(self, "metadata", None):
            self.metadata.start(("data", s["send"]), s["payload_mode"], s["c"]["service"], s["wav"],
                                channel=s["c"]["channel"])
        self.alc.begin(s["send"], payload_waveform(s["payload_mode"]), order)
        self.log("send-ordered", kind=s["c"]["kind"])
        threading.Thread(target=self.ask_thread, args=("key", s["send"], order, self.order_timeout()), daemon=True).start()

    def order_done(self, sid, sent, rep, why):
        """Step 7: gale-key's answer to a key order, which comes when the key is over."""
        if getattr(self, "metadata", None) and (rep is not None or not sent):
            self.metadata.finish(("data", sid), rep)
        self.alc.finish(sid, rep)
        s = self.sends.get(sid)
        if s is None:
            return
        c = self.claim_by_id(s["claim"])
        if not sent:
            self.finish(s, "refused", f"gale-key did not take the order ({why})")
        elif rep is None:
            s["state"], s["until"] = "unknown", time.monotonic() + ORDER_TIMEOUT_S
            s["why"] = f"gale-key did not answer ({why})"
        else:
            keyed = rep.get("exit") == EXIT_OK and rep.get("keyed") is True
            why = "" if keyed else str(rep.get("reason") or "not keyed")
            if not keyed and rep.get("keyed") is True:  # as gale-key's write_result: the core reads the start
                why = ("keyed, then cut short: " if rep.get("exit") == EXIT_CUT else "keyed, then: ") + why
            self.finish(s, "keyed" if keyed else "refused", why,
                        sis.UD_REJ_TTL_EXPIRED if rep.get("ttl") else None)
        if c is not None:
            self.key_off(c, played_start(rep))
            self.ride_over(c)

    # -- a radio head: the order to draws-send in place of gale-key (docs/station-controller.md,
    # "A radio head: the 857Draws unit")
    def core_api(self):
        """(host, port) of the core's local API: gale-key's host file's core-api, else the default."""
        api = self.host.get("core-api") or DEFAULT_CORE_API
        host, _, port = api.rpartition(":")
        if host not in ("127.0.0.1", "localhost") or not port.isdigit():
            return None
        return "127.0.0.1", int(port)

    # -- EMCON and this station's links (issues #160 and #168). A radio head's grants also end in unit_grant_watch.
    arq_emcon_busy, arq_emcon_next, arq_emcon_on = False, 0.0, False
    emcon_ended = frozenset()  # the ALE link claims EMCON ended: nothing more is ordered under one

    def arq_link_held(self):
        """True while the 5066 node holds what an EMCON order may have to end: a physical link, a request, or a
        transmission."""
        arq = getattr(self, "arq", None)
        if arq is None:
            return False
        air = arq.air if arq.air is not None and arq.air.kind == "radio" else None
        return bool(arq.pending or (air is not None and (air.busy or air.queue))
                    or any(ph["state"] != "idle" and not ph.get("ended") for ph in arq.phys.values()))

    def emcon_own_links(self):
        """The claims of the ALE links and calls this station started that EMCON has not ended yet, on both radios:
        a link with or without ARQ, and a call that waits for the radio, the tuner or ale-link. Calls still in the
        line come first, so that no release on the way gives one the radio."""
        if getattr(self, "ale", None) is None:
            return []
        waiting = [e for e in getattr(self, "line", ()) if "claim" in e]
        return [c for c in waiting + list(getattr(self, "claims", {}).values())
                if c.get("to") and c.get("owner") != "ale" and c["claim"] not in self.emcon_ended]

    def arq_emcon_watch(self, mono):
        """Each pass of the loop: end what EMCON ends once the core says it is on. Asked while there is something to
        end, and at once when the core's EMCON order revokes every grant (req_keyer). A core that does not answer ends
        nothing: nothing is keyed meanwhile."""
        if self.arq_emcon_on:
            self.arq_emcon_on = False
            self.arq_emcon_end()
            return
        if not (self.arq_link_held() or self.emcon_own_links()) or self.arq_emcon_busy or mono < self.arq_emcon_next:
            return
        self.arq_emcon_busy, self.arq_emcon_next = True, mono + ARQ_EMCON_EVERY_S

        def ask():
            try:
                if self.emcon_refusal(short=True) == EMCON_ON_WHY:
                    self.arq_emcon_on = True
            finally:
                self.arq_emcon_busy = False
        threading.Thread(target=ask, daemon=True).start()

    def emcon_end_link(self, c):
        """End the ALE link or call of claim c at EMCON. Nothing of it is keyed from here on, also when EMCON is off
        again (emcon_ended_why). A call that ale-link does not have yet ends here; one that is being released already
        ends as it does."""
        self.emcon_ended = self.emcon_ended | {c["claim"]}
        c.pop("arq_break", None)  # the end key's BREAK would key: no longer waited for
        if c.get("ale") in ("releasing", "ending"):
            return
        if c.get("ale") not in ("linking", "linked", "moving"):
            self.ale.note(c, "failed", EMCON_CALL_WHY)
        self.ale.release(c, EMCON_LINK_WHY)

    def arq_emcon_end(self):
        """EMCON is on: end this station's links with nothing on the air, and with a 5066 link the node and what it
        holds, so that nothing of it goes out by itself later. A link the far station started stays: it goes on
        receiving, and nothing is keyed on it. A request of this station's on such a link is rejected."""
        self.unit_cut_all(UNIT_CUT_ON)
        links = self.emcon_own_links()
        arq = getattr(self, "arq", None)
        if self.arq_link_held():
            peer, _, c, role = arq.link()
            ours = peer is not None and role != "called"
            if ours and c not in links:
                links.append(c)
            node = ours or bool(arq.pending)
        else:
            node = False
        if not links and not node:
            return
        self.log("arq-emcon", why=EMCON_LINK_WHY)
        for c in links:
            self.emcon_end_link(c)
        if not node:
            return
        # Answered here, with EMCON as the reason: the node's own answers then match no request.
        pending, arq.pending = arq.pending, []
        for q in pending:
            q["tx"] = []
            arq.answer(q, False, sis.UD_REJ_NODE_NOT_RESPONDING, EMCON_MESSAGE_WHY)
        arq.cancel_held(lambda peer, claim: False)
        for p, ph in list(arq.phys.items()):
            if ph["state"] != "idle" and not ph.get("ended"):
                arq.local_break(p, ph)
        arq.stop(EMCON_LINK_WHY)  # it starts again with nothing queued

    def emcon_ended_why(self, tag, order):
        """Why ale-link's or the node's frame is not keyed, on either radio: EMCON ended its link."""
        return EMCON_ON_WHY if tag in ("ale", "arq") and order.get("claim") in self.emcon_ended else None

    def emcon_refusal(self, short=False, limit=None):
        """None when the core says EMCON is off now, else the reason. As gale-key's emcon_check: a
        core that does not answer its status means EMCON cannot be checked, so nothing keys. short: the
        core's emcon request, as gale-key asks while keyed, not the whole status."""
        api = self.core_api()
        if api is None:
            return "core-api is 127.0.0.1:PORT (the core's local API): EMCON cannot be checked, so nothing is sent"
        rep = None
        try:
            wait = CORE_STATUS_TIMEOUT_S if limit is None else limit
            with socket.create_connection(api, timeout=wait) as c:
                c.settimeout(wait)
                c.sendall(b'{"cmd":"emcon"}\n' if short else b'{"cmd":"status"}\n')
                buf, end = b"", time.monotonic() + wait  # wait bounds the whole answer, not each step of it
                while b"\n" not in buf and len(buf) < 1 << 20 and time.monotonic() < end:
                    d = c.recv(65536)
                    if not d:
                        break
                    buf += d
            rep = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            rep = None
        if not isinstance(rep, dict) or rep.get("ok") is not True:
            return "the core does not answer its status: EMCON cannot be checked, so nothing is sent"
        if rep.get("emcon") is not False:
            return EMCON_ON_WHY
        return None

    def unit_key_refusal(self, table, seconds):
        """None when a burst of `seconds` may be ordered to the unit now, else the reason."""
        if os.path.exists(os.path.join(POWER_DIR, "shutdown")):
            return "the station is shutting down"
        # PTT off works on the pin, not on a frame: no next frame while a cut of the one before is ordered.
        if any(f.ordered.is_set() and not f.settled.is_set() for f in list(self.unit_frames or ())):
            return "the cut of the frame before has not ended: not sent"
        if seconds is None:
            return "the burst's length could not be read: not sent"
        if seconds > UNIT_TX_MAX_S:
            return (f"this frame is {int(seconds) + (seconds > int(seconds))} s long; this radio sends at "
                    f"most {int(UNIT_TX_MAX_S)} s. Make the message shorter or use a faster mode.")
        return None

    def unit_send_gates(self, s):
        """Every gate of a message's key on a radio head: None, else why not."""
        table = self.tables[s["c"]["service"]]
        why = self.unit_key_refusal(table, s.get("wav_s"))
        if why is None and self.unit_halt:
            why = radio_head.HALTED_LATER
        if why is None:
            # EMCON, checked again at the moment of the send: no gale-key checks it for this radio.
            why = self.emcon_refusal()
        dry = self.conf.get("draws-dry-run") == "yes"
        if why is None and not dry:
            # The dummy-load interlock, read back from the Pi just before the order: every key on the
            # unit needs it (docs/station-controller.md, "The dummy-load interlock"). A dry run
            # contacts nothing and does not ask.
            gwhy = self.gate_why(*self.gate_sync("read"))
            s["t_gate"] = time.time()
            if gwhy:
                why = f"the dummy-load interlock does not hold ({gwhy}): nothing was keyed"
        if why is None:
            try:
                if sha256_file(s["wav"])[0] != s.get("wav_sha256"):
                    why = "the burst is not the one built: not sent"
            except OSError as e:
                why = f"the burst could not be read ({type(e).__name__}): not sent"
        if why is None and s["c"].get("control") == "automatic":
            svc, mode = s["c"]["service"], s["c"].get("standing")
            with self.lock:
                granted = mode in self.grants.get(svc, ())
            if not granted:
                why = f"no standing grant for {mode} in service {services.shown(svc)}"
        return why

    def key_claim_refusal(self, cid):
        """None while claim cid is held and no release of it waits, else why nothing may key under it."""
        c = self.claim_by_id(cid)
        return TUNER_CLAIM_GONE if c is None or c.get("release_after_key") is not None else None

    def unit_send_again(self, s):
        """A message's gates once more, after the tuner's waits (unit_tuner)."""
        why = self.key_claim_refusal(s["claim"])
        if why is None and s.get("ttd") is not None and time.monotonic() >= s["ttd"]:
            s["ttl_refused"] = True
            why = "the time to live ran out before the key: not keyed"
        return why or self.unit_send_gates(s)

    def unit_order(self, s, c):
        """Step 6 for a radio head: draws-send on the burst, from a thread (it answers when the Pi
        has sent it). The WAV is checked against the sha256 taken when it was built, and draws-send
        checks the Pi's copy against the file; the Pi keys and plays it. Never retried."""
        s["t_order"] = time.time()  # this host's wall clock, for status.last's unit_times (T3's measurement)
        why = self.unit_send_gates(s)
        dry = self.conf.get("draws-dry-run") == "yes"
        if why:
            self.finish(s, "refused", why)
            self.after_send(c)
            return
        drv = self.cat
        go = frame = None
        if not dry:
            go, why = self.unit_go(s["wav"])
            if why:
                self.finish(s, "refused", why)
                self.after_send(c)
                return
        s["state"] = "ordered"
        self.start_payload_copy(s)
        s["entry"] = self.note_last({"send": s["send"], "sha256": s["req"]["sha256"], "service": s["c"]["service"],
                                     "channel": s["c"]["channel"], "result": "unknown", "why": ""})
        self.key_on(c)
        if getattr(self, "metadata", None):
            self.metadata.start(("data", s["send"]), s["payload_mode"], s["c"]["service"], s["wav"],
                                channel=s["c"]["channel"])
        self.log("send-ordered", kind=s["c"]["kind"], radio=c["radio"], to=UNIT_PTT, dry=dry)
        if go:
            frame = self.unit_frame(drv, go)
        threading.Thread(target=self.unit_thread, args=(s["send"], drv, s["wav"], dry, s["payload_mode"],
                                                        s["c"]["channel"], s["c"]["service"], s["claim"],
                                                        # the gates first: they note an ended time to live
                                                        lambda: (lambda why: unit_cut_why(frame) or why)(
                                                            self.unit_send_again(s)), frame),
                         daemon=True).start()

    def unit_thread(self, sid, drv, wav, dry, mode, channel, service=None, claim=None, again=None, frame=None):
        tuner = None
        try:
            tuner, why = unit_tuner(self, service, channel, claim, dry, again)
            if why:
                out = radio_head.Outcome(False, EXIT_REFUSED, why)
            else:
                meter = None if dry else self.alc.unit_start(sid, payload_waveform(mode), drv, channel)
                out = drv.send(wav, None, dry=dry, **({"go": frame.go, "frame": frame} if frame else {}))
                if meter:
                    meter.set_result(out)
                out.held = drv.hold_refusal() is None
                if not dry:
                    drv.hold_check()  # for status.unit_ssh: did the send leave a master running?
            with self.lock:
                self.done.append(("unit", sid, True, out, None))
        finally:
            self.unit_frame_end(frame)
            if frame is not None and frame.go:  # None: a cut could not remove it
                try:
                    os.unlink(frame.go)
                except OSError:
                    pass
            if tuner is not None:
                tuner.after()

    def unit_done(self, sid, out):
        """Step 7 for a radio head. Keyed: the confirm. Not keyed (draws-send 2, 3, 10, or a dry
        run): the reject, with the sentence. May have gone out (11, or any other exit): no SIS
        answer, status.last says unknown, and no send goes to the unit until a restart. The core
        then settles the message as "result unknown: check the log before resending"."""
        s = self.sends.get(sid)
        if s is None:
            return
        c = self.claim_by_id(s["claim"])
        fields = {"why_code": unit_why_code(out), "exit": out.code, "dry": out.dry}
        if out.dry:
            fields["dry_sha_ok"] = out.dry_sha == s.get("wav_sha256")
        times = unit_times(s.get("t_order"), s.get("t_gate"), out)
        if getattr(self, "metadata", None):
            self.metadata.finish(("data", sid), {"keyed": out.keyed}, times)
        if s.get("entry") is not None:
            s["entry"]["unit_times"] = times
        self.log("unit-send", service=s["c"]["service"], unit_times=times, **fields)
        if out.keyed is None:
            self.unit_halt = out.why
            self.log("UNIT-SEND-UNKNOWN-SENDS-STOPPED-UNTIL-RESTART", exit=out.code)
            self.sends.pop(sid, None)
            entry = s.get("entry") or self.note_last({"send": sid, "sha256": s["req"]["sha256"],
                                                      "service": s["c"]["service"], "channel": s["c"]["channel"]})
            entry.update(result="unknown", why=out.why)
            self.remove_spool(s["wav"])
            self.log("send-done", kind=s["c"]["kind"], ok=False, why_code="unknown",
                     why="no SIS answer: the core settles it from status.last")
        else:
            self.finish(s, "keyed" if out.keyed else "refused", out.why,
                        sis.UD_REJ_TTL_EXPIRED if s.get("ttl_refused") else None)
        if c is not None:
            self.key_off(c, ale_ctl.utc_s(times.get("play_start")))
            # A message that rode a link: ale-link is told of the traffic and its hold ends (ACTIVITY, UNHOLD), as on
            # gale-key's path; any other send: step 8.
            self.ride_over(c)

    def after_send(self, c, path="pre-key-refusal"):
        """Step 8: release the send's claim. A link's claim, which the message rode, stays the link's."""
        if c.get("ale") and self.ale is not None and self.ale.holding:
            self.ale.unhold(path)
        c["send"] = None
        if c.get("ale") == "linked" and c.get("release_pending") and self.ale is not None:
            self.ale.release(c, "released", break_first=True)
            return
        if c.get("ale") and not c.get("release_pending"):
            return
        if not c["caller"] or c.get("release_pending"):
            self.release(c, "send over")

    def finish(self, s, result, why, reason=None):
        """Report local non-ARQ transmission, or reject with the reason recorded in status.last."""
        self.sends.pop(s["send"], None)
        if result == "keyed":
            answer = None
            if copy := s.get("payload_copy"):
                copy["ended"] = time.time()
                self.recent_payload_copies.append(copy)
                del self.recent_payload_copies[:-32]
                for event in copy["events"].values():
                    self.emit_live(**event)
        else:
            answer = (sis.UD_REJ_UNKNOWN if reason is None else reason, why)
        entry = s.get("entry") or self.note_last({"send": s["send"], "sha256": s["req"]["sha256"],
                                                  "service": s["c"]["service"], "channel": s["c"]["channel"]})
        entry.update(result=result, why=why)
        answered = s["cid"] is not None and self.sis is not None and self.sis.answer(s["cid"], s["req"], answer)
        self.remove_spool(s["wav"])
        # A refused send says why in the log too (choice 6, 2026-12-01: two refusals logged none).
        said = [] if result == "keyed" else [str(why)]
        if not answered:
            said.append("the client is gone: no answer sent")
        self.log("send-done", kind=s["c"]["kind"], ok=result == "keyed", why_code=result,
                 **({"why": "; ".join(said)[:300]} if said else {}))

    def remove_spool(self, wav):
        """The burst's files in the outbox, once its send is over: the WAV (where gale-key left
        it, sent/ or refused/), its result file and its payload."""
        d, name = os.path.split(wav)
        for p in (wav, os.path.join(d, "sent", name), os.path.join(d, "refused", name), result_path(wav),
                  os.path.join(d, "." + name[:-4] + ".bin")):
            try:
                os.unlink(p)
            except OSError:
                pass

    def sweep_spool(self):
        """At start: the controller's burst files older than ORDER_TIMEOUT_S, left by a
        stop mid-send. Nothing else in the outbox is touched."""
        outbox = self.unit_spool() if self.unit() else self.host.get("outbox")
        if not outbox:
            return
        d0, n = os.path.expanduser(outbox), 0
        now = time.time()
        for d in (d0, os.path.join(d0, "sent"), os.path.join(d0, "refused")):
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for name in names:
                p = os.path.join(d, name)
                try:
                    if SPOOL_RE.match(name) and now - os.lstat(p).st_mtime > ORDER_TIMEOUT_S:
                        os.unlink(p)
                        n += 1
                except OSError:
                    pass
        self.log("spool-swept", count=n)

    def tuner_follow(self, target, result):
        """After each tune that set the radio and read it back, for any service, the tuner daemon is
        told the channel by this controller (docs/station-controller.md, "The tuner"): tuner_channel
        {freq_hz, ant_rx, ant_tx} on its socket, the dial the tune set and the row's ports from the
        channel table (else 1 and 1). With tuner-via-core = yes (one release), tuner_channel
        {channel} to the message core instead, which forwards it (core ask C): the channel named by
        its label, a net channel by its plan label, a park by its own channel (named_park). Sent by
        a child (poll_tuner), up to 40 s, and nothing here waits for it. Neither the dial nor the
        label is ever logged."""
        if not result.get("set") or not result.get("readback_ok"):
            return
        self.tuner_told = None  # the radio moved: what the daemon holds is the old channel
        if self.conf.get("tuner-via-core") != "yes":
            if not os.path.exists(tuner_socket_path(self.conf)):
                return  # no tuner daemon on this station: nothing to tell
            hz = target.get("hz")
            if not isinstance(hz, (int, float)) or isinstance(hz, bool):
                self.log("tuner-channel-skipped", kind=target.get("kind"), why_code="no-dial")
                return
            hz = int(round(hz))  # whole Hz, as the daemon takes it
            if not TUNER_HZ[0] <= hz <= TUNER_HZ[1]:
                self.log("tuner-channel-skipped", kind=target.get("kind"), why_code="outside-tuner-range")
                return
            ant_rx, ant_tx = self.tuner_ports(target)
            self.tuner_pending = {"tuner": {"freq_hz": hz, "ant_rx": ant_rx, "ant_tx": ant_tx}}
            self.poll_tuner()
            return
        if not self.conf.get("core-port"):
            return
        name = target.get("designator")
        if not name:
            self.log("tuner-channel-skipped", kind=target.get("kind"),
                     why_code="park-no-designator" if target.get("kind") == "park" else "no-designator")
            return
        self.tuner_pending = {"channel": name}
        self.poll_tuner()

    def tuner_ports(self, target):
        """(ant_rx, ant_tx) of the tuned channel's row of the channel table, by its label and service
        and its dial within 50 Hz; 1 and 1 when the row gives none (the daemon's default)."""
        name, svc, hz = target.get("designator"), target.get("service"), target.get("hz")
        for r in (self.chans_record or {}).get(name, []) if name else []:
            if svc and r.get("service") not in (None, svc):
                continue
            if isinstance(r.get("dial_hz"), (int, float)) and isinstance(hz, (int, float)) and abs(r["dial_hz"] - hz) >= 50:
                continue
            return (r.get("ant_rx") if r.get("ant_rx") in (1, 2) else 1,
                    r.get("ant_tx") if r.get("ant_tx") in (1, 2) else 1)
        return 1, 1

    def poll_tuner(self):
        """Reap the tuner-channel child; start one for the latest pending designator. One at a
        time: a tune while one runs replaces what is pending, so the core gets the latest."""
        if self.tuner_child is not None:
            if self.tuner_child.poll() is None:
                return
            if self.tuner_child.returncode == EXIT_OK and self.tuner_child_order:
                self.tuner_told = self.tuner_child_order.get("tuner")
                self.tuner_owed = None  # a channel change selects the receive antenna
            self.tuner_child = None
        if self.tuner_pending is None:
            return
        order, self.tuner_pending = self.tuner_pending, None
        try:
            # On stdin, never argv: a dial is CUI, and a command line is any local user's to read.
            p = subprocess.Popen(background_argv(self.child_argv("tuner-channel")), stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=background_preexec)
            p.stdin.write(json.dumps(order).encode())
            p.stdin.close()
            self.tuner_child, self.tuner_child_order = p, order
        except OSError as e:
            self.log("tuner-channel", ok=False, error=type(e).__name__)

    def tuner_owe(self, code):
        since = (self.tuner_owed or {}).get("since") or utc_text(self.clock.now())
        self.tuner_owed = {"since": since, "why_code": code}
        self.tuner_retry_at = time.monotonic() + TUNER_POST_AGAIN_S

    def tuner_return(self, path, tries=TUNER_POST_TRIES):
        """tuner_post_tx, with a bounded backoff on refused-keyed and busy. True once the daemon
        answered ok; else the return is owed (status.tuner) and logged. The caller holds tuner_lock."""
        delay, already = TUNER_POST_FIRST_S, self.tuner_owed is not None
        for n in range(1, tries + 1):
            t0 = time.monotonic()
            ok, code, reason, _ = tuner_request(path, "tuner_post_tx", None, TUNER_PRE_TIMEOUT_S)
            if ok:
                self.tuner_owed = None
                self.log("tuner-post-tx", ok=True, tries=n, ms=round((time.monotonic() - t0) * 1000.0, 1))
                return True
            if code not in TUNER_POST_RETRY or n == tries:
                break
            time.sleep(delay)
            delay = min(delay * 2, TUNER_POST_MAX_S)
        if not already:  # logged once, not at each later try
            self.log("tuner-post-tx", ok=False, tries=n, why_code=code,
                     why=f"{reason + ': ' if reason else ''}{TUNER_RX_ON_TX}")
        self.tuner_owe(code)
        return False

    def tuner_retry(self, mono):
        """Each pass: an owed tuner_post_tx is asked again, from a thread, while no key holds the tuner."""
        if self.tuner_owed is None or mono < self.tuner_retry_at or self.tuner_lock.locked():
            return
        self.tuner_retry_at = mono + TUNER_POST_AGAIN_S

        def run():
            if not self.tuner_lock.acquire(blocking=False):
                return
            try:
                if self.tuner_owed is not None:
                    self.tuner_return(tuner_socket_path(self.conf), tries=1)
            finally:
                self.tuner_lock.release()
        threading.Thread(target=run, daemon=True).start()

    def tuner_stop(self):
        """At a stop: a key under way is waited for, so that its own tuner_post_tx runs. Else one
        try here: the daemon refuses it while the radio is keyed, and the next tune selects ant_rx."""
        if self.tuner_lock.acquire(timeout=TUNER_STOP_WAIT_S):
            try:
                if self.tuner_owed is not None:
                    self.tuner_return(tuner_socket_path(self.conf), tries=1)
            finally:
                self.tuner_lock.release()
            return
        ok, code, _, _ = tuner_request(tuner_socket_path(self.conf), "tuner_post_tx", None, 2.0)
        self.log("tuner-post-tx", ok=ok, at="stop", **({} if ok else {"why_code": code, "why": TUNER_RX_ON_TX}))

    def maybe_follow(self):
        """"follow" once gale-rx has tuned onto a net slot's target (read back) and records it."""
        t = self.target
        if (self.seg is None or t is None or t.get("kind") != "net" or self.following == t["key"]
                or not (self.tune_result or {}).get("readback_ok")):
            return
        self.following = t["key"]
        self.emit_live(stream=self.live_stream(t), src="live", event="follow", result=_cc.NOT_CHECKED,
                       why="tuned to the slot's channel and recording")

    def lost(self, why):
        """"lost": the recording of a followed target stopped unexpectedly."""
        if self.following is None or self.target is None:
            return
        self.following = None
        self.emit_live(stream=self.live_stream(self.target), src="live", event="lost", result=_cc.NOT_CHECKED,
                       why=why)

    def open_segment(self, mono, target, t):
        """A new recording, always in the local buffer: the loop never writes the store."""
        try:
            prepare_buffer(self.pdir, self.conf, t.strftime("%Y-%m-%d"))
            self.seg = Segment(self.rec_root, target, t, self.sched.sha if self.sched else None, self.channels)
            self.seg.meta["tune"] = dict(self.tune_result or {})
            # What the words of this recording are filed under (publish_words): the radio's row and the
            # channel's service and label, never its dial (the dial is read from the channel table
            # when the words are written). A target with no service table's channel names none.
            if target.get("service") and target.get("hz"):
                self.seg.meta.update(radio=self.cat_radio(), service=target["service"],
                                     designator=target.get("designator"))
            self.seg.save()
        except OSError as e:
            self.seg = None
            self.write_error(mono, e)
            return
        self.log("segment-open", kind=target["kind"], file=self.seg.meta["file"])
        self.maybe_follow()

    def close_segment(self, reason):
        if self.seg is None:
            return
        # The capture child announces each RTP gap before writing its silence.
        # Drain those reports before committing a segment, even at a split.
        if self.rec is not None:
            self.drain_stderr(self.rec, final=False)
        seg, self.seg = self.seg, None
        begin = self.rec_frames - seg.frames
        for start, end, utc in self.rtp_gaps:
            lo, hi = max(begin, start), min(self.rec_frames, end)
            if lo < hi:
                offset, count = lo - begin, hi - lo
                seg.meta["overruns"].append({
                    "utc": utc, "s": round(offset / RATE, 3), "ms": round(count * 1000 / RATE, 3),
                    "sample_frame": offset, "filled_frames": count,
                    "window_s": [offset / RATE, (offset + count) / RATE],
                })
        self.rtp_gaps = [gap for gap in self.rtp_gaps if gap[1] > self.rec_frames]
        seg.meta["overrun_count"] = len(seg.meta["overruns"])
        try:
            seg.close(self.clock.now(), reason)
        except OSError as e:
            self.log("segment-close-failed", file=seg.meta["file"], error=errno_name(e))
        self.log("segment-closed", kind=seg.meta["kind"], file=seg.meta["file"], count=seg.frames,
                 wall_minus_audio_seconds=seg.meta.get("wall_minus_audio_seconds"))
        if (seg.frames and self.conf.get("decode", "yes") == "yes"
                and not worker_eligible(self.conf, self.tables, seg.meta)):
            self.enqueue(seg.path, seg.meta["kind"])

    def enqueue(self, path, kind):
        """Net recordings are decoded before park recordings; within a kind, oldest first."""
        if any(p == path for _, p in self.decode_q):
            return
        self.decode_q.append((0 if kind == "net" else 1, path))
        self.decode_q.sort()
        if len(self.decode_q) > 1:
            self.log("decode-queue", count=len(self.decode_q))

    def check_disk(self, mono):
        """Every minute: pause below min-free-gb, resume above it."""
        if mono < self.disk_next:
            return
        self.disk_next = mono + float(self.conf["disk-check-s"])
        try:
            gb = free_gb(self.buffer_root)  # where every recording is written
        except OSError:
            return
        low = gb < float(self.conf["min-free-gb"])
        if low and (not self.paused or mono - self.disk_logged > 900):
            self.disk_logged = mono
            self.log("DISK-LOW-RECORDING-PAUSED", free_gb=round(gb, 1), why_code="min-free-gb")
            self.paused = True
            if self.rec is not None:
                self.rec_reap(mono, "disk low")
        elif not low and self.paused:
            self.log("recording-resumed", free_gb=round(gb, 1))
            self.paused = False
            self.rec_next = mono

    def boundary(self, target, t):
        """The next split time: the slot end, or the next UTC hour unless the slot ends within
        HOUR_SPLIT_GRACE_S after it."""
        hour = t.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
        end = target.get("end")
        if end is None:
            return hour
        if end <= hour + datetime.timedelta(seconds=HOUR_SPLIT_GRACE_S):
            return end
        return hour

    def pump_audio(self, mono):
        """Read what arecord wrote and append it to the recording. False when arecord's pipe
        ended or a write failed."""
        try:
            data = os.read(self.rec_fd, 4 * READ_BYTES)
        except BlockingIOError:
            return True
        except OSError:
            return False
        if not data:
            return False
        data = self.buf + data
        cut = len(data) - len(data) % self.frame_bytes
        self.buf = data[cut:]
        if self.seg is not None:
            try:
                self.seg.write(data[:cut])
            except OSError as e:
                self.write_error(mono, e)
                return None
        if cut and getattr(self, "metadata", None):
            self.metadata.pcm(data[:cut], time.time())
        self.rec_frames += cut // self.frame_bytes
        return True

    # -- decoders
    def decoder_busy(self):
        """True while a decoder runs: gale-rx's child, or the decode unit (asked every UNIT_POLL_S)."""
        if self.decoder is not None:
            if self.decoder.poll() is None:
                return True
            self.log("decode-done", exit=self.decoder.returncode)
            self.decoder = None
            self.decode_ended()
        if self.decoder_unit is not None:
            if time.monotonic() < self.unit_next:
                return True
            self.unit_next = time.monotonic() + UNIT_POLL_S
            st = unit_state(self.decoder_unit)
            if st == "running":
                return True
            if st == "error":
                self.unit_unreadable()
            self.log("decode-done", unit=True)  # its exit is in its own decode-ok / decode-failed line
            self.decoder_unit = None
            self.decode_ended()
        return False

    def unit_unreadable(self):
        """systemctl could not say whether the decode unit runs. gale-rx stops using units until it
        restarts, rather than wait for ever; the decode lock still keeps one decoder at a time."""
        if background_units():
            self.unit_wait = time.monotonic() + UNIT_RETRY_S
            self.log("DECODE-UNIT-UNREADABLE", retry_s=UNIT_RETRY_S)
            return
        if self.unit_ok:
            self.log("DECODE-UNIT-UNREADABLE", why="systemctl failed: decoders run as gale-rx's child from now on")
        self.unit_ok = False

    def decode_ended(self):
        """A decode that ended without results (failed, killed, refused while another ran) is queued
        again, after DECODE_RETRY_S x its tries, up to DECODE_TRIES; then at gale-rx's next start.
        A recording whose FLAC has gone (archived meanwhile) is not: the decoder logged it.
        A decode whose results ask for the one re-decode an appc gap gets (results_state "gap") is
        queued again once, at once and with no try counted (`decode-gap-requeued`); when that
        re-decode in turn ends with the results still asking (it was killed before writing its own),
        it counts as a try like a decode without results."""
        if self.decoding is None:
            return
        kind, path = self.decoding
        self.decoding = None
        st = results_state(path)
        if st == "done" or not os.path.exists(path):
            self.tries.pop(path, None)
            self.retry_at.pop(path, None)
            return
        if st == "gap" and path not in self.gap_requeued:
            self.gap_requeued.add(path)
            self.tries.pop(path, None)
            self.retry_at.pop(path, None)
            self.log("decode-gap-requeued", file=os.path.basename(path))
            self.enqueue(path, "net" if kind == 0 else "park")
            return
        n = self.tries[path] = self.tries.get(path, 0) + 1
        if n >= DECODE_TRIES:
            self.log("decode-gave-up", file=os.path.basename(path), tries=n)
            return
        self.retry_at[path] = time.monotonic() + DECODE_RETRY_S * n
        self.log("decode-requeued", file=os.path.basename(path), tries=n)
        self.enqueue(path, "net" if kind == 0 else "park")

    def adopt_decoder(self):
        """At start: a decode unit left running by the gale-rx before this one is waited for, not
        started again (the file it decodes is skipped once its results exist)."""
        unit = self.conf["decode-unit"]
        if unit == "none":
            return
        # A decode frozen for a WWV block by the gale-rx before this one is thawed first: no unit
        # is ever left frozen.
        if unit_freezer(unit) in ("frozen", "freezing"):
            ok = unit_freeze(unit, False)
            self.log("decode-thawed", decode_unit=unit, why_code="gale-rx-start", ok=ok)
            if not ok:  # wwv_hold tries again
                self.frozen, self.freeze_ok = unit, False
                self.thaw_next = time.monotonic() + WWV_RETRY_S
        if self.conf.get("decode", "yes") != "yes":
            return
        st = unit_state(unit)
        if st == "running":
            self.decoder_unit = unit
            self.unit_next = time.monotonic() + UNIT_POLL_S
            self.log("decode-adopted", unit=True)
        elif st == "error":
            self.unit_unreadable()

    def start_unit(self, unit, argv):
        """True when the decode unit started; None when a unit of that name already runs (waited
        for); False when systemd-run failed twice (once after reset-failed) or systemctl failed."""
        uargv = unit_argv(unit, argv, self.unit_env(), self.conf)
        for attempt in (1, 2):
            try:
                rc = subprocess.run(uargv, stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode
            except (OSError, subprocess.TimeoutExpired) as e:
                rc = type(e).__name__
            if rc == 0:
                return True
            st = unit_state(unit)
            if st == "running":
                return None
            if st == "error":
                self.unit_unreadable()
                return False
            if attempt == 1:  # a failed unit that was not collected holds the name
                self.log("decode-unit-reset", exit=rc)
                unit_reset_failed(unit)
        self.log("decode-unit-failed", exit=rc, retry_s=UNIT_RETRY_S)
        self.unit_wait = time.monotonic() + UNIT_RETRY_S
        return False

    def scanner_wwv(self, mono):
        """True while the scanner's status (the driver's last poll, answered) says it is in a WWV
        clock block, for at most WWV_HOLD_MAX_S from when it was first seen."""
        st = None
        if self.scan is not None:
            last, reachable = self.scan.snapshot()[:2]
            st = last.get("state") if reachable and isinstance(last, dict) else None
        if st != WWV_STATE:
            self.wwv_since = None
            return False
        if self.wwv_since is None:
            self.wwv_since = mono
        return mono - self.wwv_since < WWV_HOLD_MAX_S

    def wwv_hold(self, mono):
        """Freeze the running decode unit while the scanner is in a WWV block; thaw it when the
        block ends (or WWV_HOLD_MAX_S passes, or the scanner stops answering). Recording is never
        touched: only the decoder waits. Each freeze and thaw is logged with the unit and why.
        A freeze that failed or timed out may still have taken effect, so its unit is thawed too.
        A failed freeze (in the block) or thaw (after it) is tried again every WWV_RETRY_S; a thaw,
        until it succeeds or the unit is gone."""
        wwv = self.scanner_wwv(mono)
        if self.frozen is not None and (not wwv or self.decoder_unit != self.frozen) and mono >= self.thaw_next:
            why = ("block-ended" if self.wwv_since is None else "hold-max") if self.decoder_unit == self.frozen \
                else "decode-ended"
            ok = unit_freeze(self.frozen, False)
            self.log("decode-thawed", decode_unit=self.frozen, why_code=why, ok=ok)
            self.freeze_ok = False  # a failed thaw may have taken effect: a new block freezes it again
            if ok or unit_state(self.frozen) == "gone":
                self.frozen = None
            else:
                self.thaw_next = mono + WWV_RETRY_S
        if not wwv:
            self.not_frozen_logged = False
            self.freeze_next = 0.0
            return
        if self.decoder_unit is not None and self.frozen in (None, self.decoder_unit):
            if not self.freeze_ok and mono >= self.freeze_next:
                self.frozen = self.decoder_unit
                self.freeze_ok = unit_freeze(self.frozen, True)
                self.log("decode-frozen", decode_unit=self.frozen, why_code="scanner-wwv", ok=self.freeze_ok)
                self.freeze_next, self.thaw_next = mono + WWV_RETRY_S, 0.0
        elif self.decoder is not None and not self.not_frozen_logged:
            self.not_frozen_logged = True
            self.log("decode-not-frozen", why_code="scanner-wwv", why="the decoder runs as gale-rx's child, not a unit")

    def thaw_on_stop(self, why):
        """At gale-rx's stop: thaw the decode unit it froze for a WWV block. A take-over, restart or
        deploy leaves the decode running, and it must not stay frozen until gale-rx next starts.
        Best effort: systemctl is given STOP_THAW_S, the result is logged, and nothing here raises."""
        unit = getattr(self, "frozen", None)
        if unit is None:
            return
        self.frozen = None
        try:
            ok = unit_freeze(unit, False, timeout=STOP_THAW_S)
        except Exception:  # noqa: BLE001 - the stop goes on whatever the thaw does
            ok = False
        try:
            self.log("decode-thawed", decode_unit=unit, why_code=why, ok=ok)
        except Exception:  # noqa: BLE001
            pass

    def poll_decoder(self):
        self.wwv_hold(time.monotonic())
        busy = self.decoder_busy()
        mono = time.monotonic()
        if mono >= self.queue_log_next:
            self.queue_log_next = mono + 3600
            self.log("decode-queue-status", count=len(self.decode_q), oldest_h=round(self.oldest_h(), 1))
        self.drop_settled()
        ready = [q for q in self.decode_q if self.retry_at.get(q[1], 0.0) <= mono]
        if busy or not ready or self.conf.get("decode", "yes") != "yes":
            return
        unit = self.conf["decode-unit"]
        use_unit = unit != "none" and self.unit_ok and systemd_bin("systemd-run")
        if background_units() and not use_unit:
            if mono >= self.unit_wait:
                self.log("decode-unit-unavailable", retry_s=UNIT_RETRY_S)
                self.unit_wait = mono + UNIT_RETRY_S
            return
        if use_unit and mono < self.unit_wait:
            return
        if self.defer(mono):
            return
        old = self.oldest_h()
        if old > float(self.conf["backlog-h"]):
            if not self.backlog:
                self.log("DECODE-BACKLOG-ALE-SKIPPED-ON-PARK", count=len(self.decode_q), oldest_h=round(old, 1))
            self.backlog = True
        kind, wav = ready[0]
        self.decode_q.remove(ready[0])
        extra = ["--no-ale"] if self.backlog and kind == 1 else []
        if wav in self.recover:
            extra.append("--recover")
        if self.backlog and not self.decode_q:
            self.backlog = False
            self.log("decode-backlog-drained", count=0)
        argv = [sys.executable, "-I", SELF, "--private", self.pdir] + (["--test-fakes"] if FAKES else []) \
            + ["decode", *extra, wav]
        # One decoder at a time, at nice 19 and I/O class idle: the capture comes first.
        if use_unit:
            started = self.start_unit(unit, argv)
            if started is None or (started is False and self.unit_ok):
                self.decode_q.insert(0, (kind, wav))  # not tried: no count against it
                if started is None:
                    self.decoder_unit = unit
                    self.unit_next = time.monotonic() + UNIT_POLL_S
                    self.log("decode-unit-busy", unit=True)
                return
            if started:
                self.decoder_unit = unit
                self.unit_next = time.monotonic() + UNIT_POLL_S
        if not (use_unit and self.decoder_unit):
            if unit != "none" and self.unit_ok and not use_unit:
                self.log("decode-unit-unavailable", why="no systemd-run: the decoder runs as gale-rx's child")
            self.decoder = subprocess.Popen(background_argv(argv), stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            preexec_fn=background_preexec)
        self.decoding = (kind, wav)
        self.log("decode-start", count=len(self.decode_q), ale=not extra, file=os.path.basename(wav),
                 unit=self.decoder is None)

    def defer(self, mono):
        """True while the next decode waits for the scanner (defer_reason): the load average over
        defer-load, or the scanner's decode lag over defer-lag-s. Asked every defer-check-s; a
        decode already running is not stopped (its unit runs at CPUWeight=idle under its quota).
        The scanner's WWV block is asked on every call (scanner-wwv; wwv_hold freezes a running
        decode for it)."""
        wwv = self.scanner_wwv(mono)
        if not wwv and mono < self.defer_next and self.deferred != "scanner-wwv":
            return self.deferred is not None
        if wwv:
            why, detail = "scanner-wwv", {}
        else:
            self.defer_next = mono + float(self.conf.get("defer-check-s", "60"))
            why, detail = defer_reason(self.conf)
            if detail.get("lag") != self.lag_logged:
                self.lag_logged = detail.get("lag")
                if self.lag_logged:
                    self.log("scanner-lag-unknown", why_code=self.lag_logged)
        if why != self.deferred:
            if why:
                self.log("decode-deferred", why_code=why, count=len(self.decode_q), **detail)
            else:
                self.log("decode-resumed", count=len(self.decode_q), **detail)
            self.deferred = why
        return why is not None

    def drop_settled(self):
        """Drop from the queue, just before a decode is chosen, every recording that no longer
        needs one. The queue lives in memory from the moment a file is queued (at close, or by
        queue_undecoded at start) and the disk can change under it:
        - its results now exist (another decoder finished it: the unit this gale-rx adopted, or
          a decode run by hand): `decode-skip-done`;
        - its FLAC has gone (the archive took the set once its results were 30 min old):
          `decode-skip-gone`. Without this, such a file was decoded anyway and failed
          (FileNotFoundError), then was queued again up to DECODE_TRIES times.
        Results that ask for the gap re-decode (results_state "gap") do not settle a file."""
        for item in list(self.decode_q):
            path = item[1]
            if results_state(path) == "done":
                event = "decode-skip-done"
            elif not os.path.exists(path):
                event = "decode-skip-gone"
            else:
                continue
            self.decode_q.remove(item)
            self.tries.pop(path, None)
            self.retry_at.pop(path, None)
            self.log(event, file=os.path.basename(path))

    def unit_env(self):
        """The environment the decode unit needs from gale-rx's own: the work dir; under
        --test-fakes, the fakes' settings too. A transient unit gets systemd's, not gale-rx's."""
        keep = ("GALE_RX_WORK", *HOST_ENV.values()) if not FAKES \
            else tuple(k for k in os.environ if k.startswith(("GALE_RX_", "FAKE_")))
        return {k: os.environ[k] for k in keep if os.environ.get(k)}

    def oldest_h(self):
        """Age in hours of the oldest undecoded recording (by its file time)."""
        ages = []
        for _, p in self.decode_q:
            try:
                ages.append((time.time() - os.path.getmtime(p)) / 3600)
            except OSError:
                pass
        return max(ages, default=0.0)

    def recover_leftovers(self):
        """At start, before anything is recorded, every recording in the buffer still open is a
        leftover (a crash, a power loss, SIGKILL, a close that failed). One that will not be
        decoded (it has results already, decode = no, or it is older than the start-up requeue
        reaches) is closed now, closed_by "recovered", so the mover takes it; the rest are closed
        by their decode (--recover)."""
        today = self.clock.now()
        reach = {(today - datetime.timedelta(days=k)).strftime("%Y-%m-%d") for k in (0, 1)}
        try:
            days = sorted(x for x in os.listdir(self.buffer_root) if DAY_RE.match(x))
        except OSError:
            return
        for day in days:
            d = os.path.join(self.buffer_root, day)
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for fn in sorted(names):
                if not fn.endswith(".flac"):
                    continue
                base = os.path.join(d, fn[:-5])
                side = read_side(base)
                if not side or side.get("closed") is True:
                    continue
                if (results_state(base + ".flac") == "done" or self.conf.get("decode", "yes") != "yes"
                        or day not in reach):
                    recover_close(base, self.log, force=True)

    def queue_undecoded(self):
        """At start: recordings from the last two days with no results yet, including any left
        closed:false by a crash (decoded as found, with a note in the results), and those whose
        results still ask for the gap re-decode (results_state "gap": queued for it, once).
        None with decode = no."""
        self.recover_leftovers()
        if self.conf.get("decode", "yes") != "yes":
            return
        now = self.clock.now()
        roots = [self.buffer_root]  # decoding is on the buffered copy; the store holds decoded sets
        for root, days in ((r, n) for r in roots for n in (1, 0)):
            d = os.path.join(root, (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d"))
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".flac"):
                    p = os.path.join(d, fn)
                    st = results_state(p)
                    if st == "done":
                        continue
                    if st == "gap":
                        self.gap_requeued.add(p)
                        self.log("decode-gap-requeued", file=fn)
                    try:
                        with open(p[:-5] + ".json", encoding="utf-8") as f:
                            m = json.load(f)
                    except (OSError, ValueError):
                        continue
                    if st != "gap" and worker_eligible(self.conf, self.tables, m):
                        continue
                    if not m.get("closed"):
                        self.log("requeued-unclosed", file=fn)
                        self.recover.add(p)
                    self.enqueue(p, m.get("kind"))

    # -- main loop
    def run(self):
        """run_loop, and on every way out of it (a stop, a crash) a decode frozen for a WWV block is
        thawed."""
        try:
            reader, self.build_wake = socket.socketpair()
            with reader, self.build_wake:
                self.build_reader = reader
                self.build_wake.setblocking(False)
                return self.run_loop()
        finally:
            self.thaw_on_stop("gale-rx-crash")  # nothing left to thaw after a clean stop
            if getattr(self, "metadata", None):
                self.metadata.meters.put(None)
                self.metadata.jobs.put(None)
                self.metadata.worker.join(timeout=2)

    def stop_head(self):
        if (os.path.exists(os.path.join(POWER_DIR, "shutdown"))
                and terminal_of(self.conf).lower() == "har" and self.unit()
                and not os.path.exists(os.path.join(POWER_DIR, "rehearsal.json"))):
            try:
                self.unit_driver().power_down()
            except (OSError, subprocess.SubprocessError):
                self.log("radio-head-shutdown", ok=False)

    def run_loop(self):
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: setattr(self, "stop", True))
        signal.signal(signal.SIGHUP, lambda *_: setattr(self, "refresh_now", True))
        self.log("start", ok=True)
        self.metadata = burst_meta.Collector(sys.modules[__name__], self)
        self.sweep_spool()
        self.open_control()
        self.open_sis()
        self.open_live()
        if self.audio is not None:  # the held audio levels are set again (a thread: a radio head's card is read over ssh)
            threading.Thread(target=self.audio.restore, daemon=True).start()
        if self.scan is not None and self.conf.get("control-socket") and not self.no_radio:
            threading.Thread(target=self.scan.poll_thread, daemon=True).start()
            threading.Thread(target=self.scan.cue_thread, daemon=True).start()
        if not self.no_radio:  # no gale-key is asked
            threading.Thread(target=self.ask_thread, args=("grants", None, {"cmd": "status"}, 5.0), daemon=True).start()
        self.probe_now()
        self.adopt_decoder()
        self.queue_undecoded()
        self.cat_open(time.monotonic())
        last_reload = last_save = time.monotonic()
        while not self.stop:
            mono = time.monotonic()
            now = self.clock.now()
            self.poll_grants(mono)
            self.poll_refresh(mono)
            if mono - last_reload > 60:
                last_reload = mono
                self.reload()
            if self.cat is None:
                self.cat_open(mono)
            self.frontend_start(mono)
            for name in self.others:  # the other CAT radios: opened, and nothing set until a claim
                self.other_open(name, mono)
            self.poll_cues(mono)
            # Tuning follows the schedule whether or not recording is paused.
            target = None if self.no_radio else self.current_target(now)  # no radio: nothing is tuned
            split = False
            if target is None:
                pass
            elif self.target is None or target["key"] != self.target["key"] or target.get("hz") != self.target.get("hz"):
                self.following = None  # the slot ended as planned: not lost
                self.target = target
                self.tune_result = self.tune(target)
                self.tuner_follow(target, self.tune_result)
                if target.get("kind") == "cue" and self.cue is not None and self.tune_result.get("readback_ok"):
                    self.cue["tuned_at"] = time.time()  # the radio is on the cue's channel, read back
                    self.log("scan-cue-tuned", channel=self.cue["label"])
                split = True
            elif self.retune_wanted(target):
                self.tune_result = self.tune(target)
                self.tuner_follow(target, self.tune_result)
                if self.seg is not None:
                    self.seg.meta["tune"] = dict(self.tune_result)
                    self.maybe_follow()
            self.poll_controller(mono)
            if not self.unit():
                self.alc.poll(mono)
            if self.ale is not None:
                self.ale.poll(mono)
                self.tell_dial()
            if getattr(self, "arq", None) is not None:
                self.arq.poll(mono)
            self.check_disk(mono)
            if self.rec is None:
                self.rec_start(mono)
            if self.rec is not None and not self.paused:
                if self.seg is None or split or (self.next_split is not None and now >= self.next_split):
                    self.close_segment("boundary" if self.seg else None)
                    self.open_segment(mono, self.target, now)
                    self.next_split = self.boundary(self.target, now)
            fds = []
            if self.rec is not None:
                fds = [self.rec_fd, self.rec.stderr.fileno()]
            if self.control is not None:
                fds.append(self.control.fileno())
            if self.sis is not None:
                fds += self.sis.fds()
            fds.append(self.build_reader.fileno())
            fds += self.live_fds()
            if self.ale is not None:
                fds += self.ale.fds()
            if getattr(self, "arq", None) is not None:
                fds += self.arq.fds()
            # SIS answers a client's socket did not take at once are written when it can take them:
            # the loop never waits on a client (tools/sis.py).
            wfds = self.sis.wfds() if self.sis is not None else []
            try:
                r, w, _ = select.select(fds, wfds, [], 0.2)
            except InterruptedError:
                r, w = [], []
            if self.build_reader.fileno() in r:
                self.build_reader.recv(4096)  # poll_controller takes the results after ready link events
            if self.control is not None and self.control.fileno() in r:
                self.serve_control()
            if self.sis is not None:
                self.sis.handle(r, w)
            if self.live is not None:
                self.serve_live(r)
            if self.ale is not None:
                self.ale.handle(r)
            if getattr(self, "arq", None) is not None:
                self.arq.handle(r)
            if self.rec is not None:
                if self.rec.stderr.fileno() in r:
                    try:
                        self.err_buf += os.read(self.rec.stderr.fileno(), 4096)
                    except OSError:
                        pass
                    self.scan_stderr()
                ok = True
                if self.rec_fd in r:
                    ok = self.pump_audio(mono)
                if ok is None:  # write error: already paused and reaped
                    continue
                if not ok or self.rec.poll() is not None:
                    for _ in range(200):  # what arecord wrote before it ended
                        try:
                            if not ok or not select.select([self.rec_fd], [], [], 0)[0]:
                                break
                        except OSError:
                            break
                        ok = self.pump_audio(mono)
                    if self.rec is not None:
                        self.rec_reap(mono, "exit")
                    continue
                if self.seg is not None and self.seg.frames >= RATE * 5:
                    self.rec_backoff = 1.0
            self.poll_status(mono)
            self.health(mono)
            if self.seg is not None and mono - last_save >= 30:
                last_save = mono
                try:
                    self.seg.save()
                except OSError as e:
                    self.write_error(mono, e)
            self.poll_decoder()
            self.poll_store(mono)
            self.poll_tuner()
        self.log("stop", ok=True)
        self.thaw_on_stop("gale-rx-stop")  # first: a later step that hangs or raises cannot keep it frozen
        if getattr(self, "arq", None) is not None:
            self.arq.stop_all()
        if self.ale is not None:
            self.ale.stop_all()
        for snd in list(self.sends.values()):  # taken and never ordered: rejected now
            if snd["state"] in ("building", "waiting", "tuner", "link-wait"):
                self.finish(snd, "refused", "the station controller stopped before the key: not keyed")
        self.tuner_stop()
        if self.sis is not None:
            self.sis.close_all()
        if self.live is not None:
            for c in self.live_conns.values():
                c.close()
            self.live.close()
            try:
                os.unlink(self.conf["live-socket"])
            except OSError:
                pass
        if self.control is not None:
            self.control.close()
            try:
                os.unlink(self.conf["control-socket"])
            except OSError:
                pass
        if self.rec is not None:
            self.rec_reap(time.monotonic(), "stop")
        self.close_segment("stop")
        self.stop_head()
        self.cat_drop()
        for name in self.others:
            self.other_drop(name)
        if self.refresher is not None and self.refresher.poll() is None:
            self.refresher.terminate()
        # A flush-buffer child still running is not waited for: it unlinks nothing until a set is
        # verified on the store, and the next one finishes a set it left half unlinked. One stopped for a key is
        # continued first: stopped, it would hold flush.lock and every later mover would give up (buffer-flush-busy).
        if self.mover is not None and self.mover_paused and self.mover.poll() is None:
            self.mover_signal(signal.SIGCONT)
            self.mover_paused = False
        return EXIT_OK


# ---- decoding ----------------------------------------------------------------------------------

def sha_prefix(b):
    return hashlib.sha256(b).hexdigest()[:16]


def to_8k_mono(flac48, out, *, strict=False, expected_frames=None):
    """The recording as 8 kHz mono S16 WAV at out (the decoders' input): channels averaged,
    then resampled 1:6."""
    import numpy as np
    from scipy.io import wavfile
    from scipy.signal import resample_poly
    import gale_flac
    if strict:
        sr, x = gale_flac.read_flac(flac48, strict=True, expected_frames=expected_frames)
    else:
        sr, x = gale_flac.read_flac(flac48)
    if sr != RATE:
        raise ValueError("not a 48 kHz recording")
    x = x.astype(float).mean(axis=1)
    y = resample_poly(x, 1, 6)
    y16 = np.clip(np.round(y), -32768, 32767).astype("<i2")
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    wavfile.write(out, 8000, y16)
    return y16


def burst_onsets(x, sr=8000, min_s=1.0):
    """Start times (s) of bursts in the 300-3000 Hz band at least min_s long: 0.5 s windows
    against the 20th-percentile floor, the onset refined to 50 ms."""
    return [a for a, _ in bursts(x, sr, min_s)]


def bursts(x, sr=8000, min_s=1.0):
    """(start, end) in s of each burst burst_onsets finds."""
    import numpy as np
    from scipy.signal import butter, sosfiltfilt
    if len(x) < sr:
        return []
    xb = sosfiltfilt(butter(6, [300, 3000], "bandpass", fs=sr, output="sos"), x.astype(float))
    H = sr // 2
    P = np.array([np.mean(xb[i:i + H] ** 2) for i in range(0, len(xb) - H + 1, H)])
    if not len(P):
        return []
    floor = np.percentile(P, 20) + 1e-12
    act = P > floor * 10 ** 0.3
    out, i = [], 0
    h = sr // 20
    while i < len(act):
        if act[i]:
            j = i
            while j < len(act) and act[j]:
                j += 1
            if (j - i) * 0.5 >= min_s:
                lo = max(0, (i - 1) * H)
                fine = [k for k in range(lo, i * H + H, h) if np.mean(xb[k:k + h] ** 2) > floor * 10 ** 0.3]
                out.append(((fine[0] if fine else i * H) / sr, j * H / sr))
            i = j
        else:
            i += 1
    return out


def work_dir(pdir, conf):
    """Where decoders' temporary WAVs go: work-dir, else $GALE_RX_WORK, else PRIVATE/work. Made
    mode 700. Never a session's job dir by default: the live service outlives the session."""
    d = conf.get("work-dir") or os.environ.get("GALE_RX_WORK") or os.path.join(pdir, "work")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d


# The files decode() makes in the work dir, by name: the 8 kHz WAV (mkstemp's gale-rx-XXXXXXXX.8k.wav),
# each pass's output (WAV.TAG.out), appc_rx's payload directory (WAV.appc.d) and appc piece WAVs
# with theirs (WAV.appc-N.wav, .out, .appc.d). A decoder killed hard leaves them; the next one
# removes them before it starts (one decoder per store: decode.lock is held).
WORK_WAV = r"gale-rx-[A-Za-z0-9_]{8}\.8k\.wav"
WORK_FILE_RE = re.compile(rf"^{WORK_WAV}(\.(hard|soft|m110d|appc)\.out|\.appc-\d+\.wav(\.out)?)?$")
WORK_DIR_RE = re.compile(rf"^{WORK_WAV}(\.appc-\d+\.wav)?{re.escape('.appc.d')}$")


def sweep_work(wd, log=None):
    """Remove a dead decoder's leftovers from the work dir: only files and directories named as
    decode() names its own (WORK_FILE_RE, WORK_DIR_RE), files by exact path, a directory only
    when it then is empty (a directory inside one is left, never entered). Symlinks are removed,
    never followed (lstat). An entry that cannot be removed is logged by its class, never its
    name, and skipped: this never raises, and the decode goes on."""
    def skipped(what, e):
        if log:
            log("work-sweep-skipped", what=what, error=type(e).__name__)
    try:
        names = os.listdir(wd)
    except OSError as e:
        skipped("work dir", e)
        return
    for n in names:
        p = os.path.join(wd, n)
        is_dir = bool(WORK_DIR_RE.match(n))
        if not is_dir and not WORK_FILE_RE.match(n):
            continue
        try:
            st = os.lstat(p)
            if is_dir and stat.S_ISDIR(st.st_mode):
                for f in os.listdir(p):
                    q = os.path.join(p, f)
                    try:
                        if not stat.S_ISDIR(os.lstat(q).st_mode):
                            os.unlink(q)
                    except OSError as e:
                        skipped("payload dir file", e)
                try:
                    os.rmdir(p)
                except OSError:
                    pass  # something not ours inside: left
            elif not stat.S_ISDIR(st.st_mode):
                os.unlink(p)
        except Exception as e:  # noqa: BLE001  (by class only: a path could carry a value)
            skipped("payload dir" if is_dir else "decoder file", e)


# A decode's payload files beside the recording: STEM.KIND.N.bin, numbered in the order kept.
PAYLOAD_RE = r"\.(m110a|m110d|appc)\.\d+\.bin"


def referenced_payloads(obj):
    """Every payload_file named anywhere in a results record."""
    if isinstance(obj, dict):
        out = {obj["payload_file"]} if isinstance(obj.get("payload_file"), str) else set()
        for v in obj.values():
            out |= referenced_payloads(v)
        return out
    if isinstance(obj, list):
        return set().union(*(referenced_payloads(v) for v in obj)) if obj else set()
    return set()


def clear_payloads(base, keep):
    """Before a decode numbers its payloads: remove STEM.KIND.N.bin beside the recording that are
    not in keep (the names the current results give), by exact path. A decode killed before its
    results leaves numbers a new decode does not rewrite."""
    d, stem = os.path.split(base)
    pat = re.compile(rf"^{re.escape(stem)}{PAYLOAD_RE}$")
    for n in os.listdir(d or "."):
        p = os.path.join(d, n)
        if pat.match(n) and n not in keep and not os.path.isdir(p):
            os.unlink(p)


# A decode whose Appendix C pass left spans uncovered (a piece or a whole-file run that did not
# exit 0: appc.not_covered_s) gets ONE automatic re-decode. Its results say so in gap_redecode:
#   "pending"  the re-decode has not run: gale-rx queues the file again (results_state "gap");
#   "done"     a decode ran after a "pending" one (or after a "done" one): settled. A gap it still
#              leaves is logged once, `decode-gap-kept` with the spans in seconds, and kept.
# Absent when no decode of the file left a gap. Never a loop: a decode that finds "pending" or
# "done" in the results it replaces always writes "done".
GAP_PENDING, GAP_DONE = "pending", "done"


def read_results(base):
    """(STEM.results.json as a dict, or None when there is none or it cannot be read; True when
    the file exists)."""
    try:
        with open(base + ".results.json", encoding="utf-8") as f:
            res = json.load(f)
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError):
        return None, True
    return (res if isinstance(res, dict) else None), True


def results_state(flac):
    """"none" (no results: decode it), "gap" (results that ask for the gap re-decode) or "done".
    Results that exist but cannot be read count as done, as before: never a loop on them."""
    res, there = read_results(flac[:-5])
    if not there:
        return "none"
    return "gap" if res is not None and res.get("gap_redecode") == GAP_PENDING else "done"


def gap_spans(res):
    """appc.not_covered_s of a results record: the spans the Appendix C pass did not cover."""
    a = res.get("appc")
    return [list(s) for s in a.get("not_covered_s") or []] if isinstance(a, dict) else []


def current_payloads(base):
    """The payload names STEM.results.json gives, set() when there is no results file, or None
    when one exists and cannot be read: then nothing may be cleared."""
    try:
        with open(base + ".results.json", encoding="utf-8") as f:
            res = json.load(f)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    return referenced_payloads(res) if isinstance(res, dict) else None


def drop_unnamed(payloads, res):
    """After results are written: remove the payloads this decode wrote (payloads, full paths)
    that its results do not name, such as a 110A message dropped as a duplicate after it was
    kept. Nothing this decode did not write is touched."""
    named = referenced_payloads(res)
    for p in payloads:
        if os.path.basename(p) not in named:
            try:
                os.unlink(p)
            except OSError:
                pass


# ---- results to the station: CAPTURE.modems.json and the RX event log --------------------------
# A recording's bursts, in the words every view uses (tools/content_check.py RESULTS, burst_result),
# go two ways once it is decoded:
#   - rx897/captures/CAPTURE.modems.json on the store, in the format tools/modem_verdict.py writes
#     for the RSP2's captures and the core reads (phoenix_nest_mars greybeard_modem.cpp): one
#     verdict per burst, each decoded burst's payload file beside it with its size and sha256. Each
#     verdict carries "content": {"verdict": RESULT, "why"}. A "content wrong" burst keeps its
#     verdict and is never sent on: its payload is not listed (the core takes every listed payload
#     file) and stays beside the recording in rec/; the verdict says so in "withheld".
#   - the RX event log (tools/rx_events.py): src "recording", one "failed" or "decoded" line per
#     burst, and for a decoded 110A burst (110D and Appendix C: one the check ran on) a "checked" line with the content check's result, as
#     modem_verdict writes for capture bursts. ref is the recording's UTC start and the burst,
#     never a file name.
HARRIS_MODES = ("600H", "1200H", "2400V")  # m110a_check.HARRIS_MODES: voice, not data frames
APPC_WAVEFORM = "110B-AppC"
LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,31}$")
FREQ_TEXT = re.compile(r"\d\s*[kKmM]?Hz", re.I)  # rx_events.FREQ_RE: a value with a frequency unit
COMMIT_RE = re.compile(r"^[0-9a-f]{6,40}$")


def plain_why(text):
    """why fit for the event log and modems.json: one line, at most 200 characters, no frequency."""
    if rx_events is not None:
        return rx_events.plain(text)
    w = re.sub(r"[-+]?[\d.,]*\d\s*[kKmM]?Hz", "(frequency removed)", " ".join(str(text).split()), flags=re.I)
    return (w[:197] + "...") if len(w) > 200 else (w or None)


def stream_label(plan):
    return plan if isinstance(plan, str) and LABEL_RE.match(plan) and not FREQ_TEXT.search(plan) else "net"


LEGACY_STREAM_HEAD = "ft897"


def stream_head(conf):
    """The head of this station's recording streams: the name of the radio table's row for the radio
    the schedule drives (recordings_radio), so a station's streams carry its own radio's name and
    never another's. With no radio table at all, or a table that is refused (nothing is written to
    the store then), the legacy head. docs/rx-scheduler.md, "The RX event log"."""
    try:
        name = recordings_radio(conf)[0]
    except Refused:
        name = None
    return name or LEGACY_STREAM_HEAD


def stream_of(conf, kind, plan=None, index=None, head=None):
    """HEAD:LABEL[:INDEX]: a net by its plan label and channel index, else HEAD:park. HEAD is
    stream_head(conf): the radio's name in the radio table."""
    head = head or stream_head(conf)
    if kind != "net":
        return f"{head}:park"
    ok = isinstance(index, int) and not isinstance(index, bool) and 0 <= index < 10000
    return f"{head}:{stream_label(plan)}" + (f":{index}" if ok else "")


def recording_ref(stem):
    """The recording as the event log names it: its UTC start (with the -N a second recording
    of the same second carries), never its file name."""
    m = re.match(r"^(\d{8}T\d{6}Z)", stem)
    if not m:
        return "rec-" + hashlib.sha256(stem.encode()).hexdigest()[:12]
    n = re.search(r"-(\d{1,4})$", stem)
    return m.group(1) + (f"-{n.group(1)}" if n else "")


def decoder_ids(res, conf):
    """program@commit per waveform: the modem commit (BUILD.json, else modem-commit) for m110a_rx
    and m110d_rx, the repo commit (BUILD.json) for appc_rx; program@unknown when not known."""
    build = res.get("build") if isinstance(res.get("build"), dict) else {}

    def c(v):
        v = str(v or "").lower()
        return v if COMMIT_RE.match(v) else "unknown"
    modem = c(build.get("modem_commit") or res.get("modem_commit") or conf.get("modem-commit"))
    return {"110A": f"m110a_rx@{modem}", "110D": f"m110d_rx@{modem}", APPC_WAVEFORM: f"appc_rx@{c(build.get('repo_commit'))}"}


def _num(v, f=float):
    try:
        return f(v)
    except (TypeError, ValueError):
        return None


def modem_success(m):
    """Only explicit success admits an offline decode. A refusal always wins."""
    value = m.get("success")
    return (value is True or (type(value) is int and value == 1)) and not m.get("err") and (
        m.get("modem_verdict", "accepted") == "accepted")


def recording_bursts(res):
    """Every burst found in a recording's results, in order (110A, 110D, Appendix C): waveform,
    mode, times, quality_db, eom, bytes, success, result and why, and the payload kept for it."""
    out = []
    for m in (res.get("m110a") or {}).get("messages") or []:
        b = {"waveform": "110A", "mode": m.get("mode"), "start_s": m.get("start_s"), "end_s": m.get("end_s"),
             "quality_db": m.get("quality_db"), "eom": m.get("eom"), "bytes": m.get("bytes") or 0,
             "success": int(modem_success(m))}
        content = m.get("content") if isinstance(m.get("content"), dict) else None
        if not b["success"]:
            b["result"] = _cc.NO_DECODE
            b["why"] = "preamble found, not decoded" + (f": {m['err']}" if m.get("err") else "")
        elif content is None:
            b["result"], b["why"] = _cc.UNVERIFIED, "content check not run: no payload bytes to check"
        else:
            b["result"], b["why"] = _cc.burst_result(1, content)
        if b["success"] and m.get("payload_file"):
            b.update(payload_file=m["payload_file"], payload_bytes=m.get("payload_bytes"),
                     payload_kind="harris stream" if m.get("mode") in HARRIS_MODES else "user data",
                     sha_prefix=m.get("payload_sha256"))
        out.append((b, m))
    for m in (res.get("m110d") or {}).get("messages") or []:
        if m.get("acquired") not in ("1", "yes", "true"):
            continue
        ok = bool(m.get("payload_file"))
        b = {"waveform": "110D", "mode": f"WID{m['wid']} {m.get('interleaver', '')}".strip() if m.get("wid") else None,
             "start_s": _num(m.get("stream_start_s", m.get("acq_time_s"))), "end_s": _num(m.get("stream_end_s")),
             "quality_db": _num(m.get("eq_snr_db")), "eom": _num(m.get("eom"), int),
             "bytes": _num(m.get("bytes"), int) or m.get("payload_bytes") or 0, "success": int(ok)}
        content = m.get("content") if isinstance(m.get("content"), dict) else None
        b["result"], b["why"] = _cc.burst_result(b["success"], content)
        if content is not None and "blocks" in content:  # it ran to a verdict: a "checked" line
            b["checked"] = True
        if not ok:
            b["why"] = m.get("payload_note") or "acquired, payload not decoded"
        else:
            b.update(payload_file=m["payload_file"], payload_bytes=m.get("payload_bytes"), payload_kind="user data",
                     sha_prefix=m.get("payload_sha256"))
        out.append((b, m))
    for m in (res.get("appc") or {}).get("bursts") or []:
        snr = m.get("block_snr_db")
        q = (round(sum(snr) / len(snr), 1) if isinstance(snr, list) and snr
             and all(isinstance(s, (int, float)) and not isinstance(s, bool) for s in snr) else None)
        b = {"waveform": APPC_WAVEFORM, "mode": m.get("mode"), "start_s": m.get("start_s"), "end_s": m.get("end_s"),
             "quality_db": q, "eom": m.get("eom"), "bytes": m.get("payload_bytes") or 0,
             "success": int(m.get("received") is True)}
        content = m.get("content") if isinstance(m.get("content"), dict) else None
        b["result"], b["why"] = _cc.burst_result(b["success"], content)
        if content is not None and "blocks" in content:  # it ran to a verdict: a "checked" line
            b["checked"] = True
        if not b["success"]:
            b["why"] = ("not clean: " + str(m.get("end_reason") or "outside appc_rx's SNR and BER limits")
                        if not m.get("clean") else m.get("payload_note") or "payload not written")
        elif m.get("payload_file"):
            b.update(payload_file=m["payload_file"], payload_bytes=m.get("payload_bytes"), payload_kind="user data",
                     sha_prefix=m.get("payload_sha256"))
        out.append((b, m))
    for b, m in out:
        if m.get("unreliable"):
            b["why"] = f"{b['why']}; an audio overrun overlaps it"
        b["why"] = plain_why(b["why"])
    return [b for b, _ in out]


def read_side(base):
    try:
        with open(base + ".json", encoding="utf-8") as f:
            side = json.load(f)
        return side if isinstance(side, dict) else {}
    except (OSError, ValueError):
        return {}


def recorded_utc(side, stem):
    """The recording's UTC start: the sidecar's start_utc, else the time its name starts with."""
    if isinstance(side.get("start_utc"), str) and re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", side["start_utc"]):
        return side["start_utc"]
    m = re.match(r"^(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)Z", stem)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}T{m.group(4)}:{m.group(5)}:{m.group(6)}.000Z" if m else None


def listing_prefix(cap, stem):
    """STEM for a recording's first listing; STEM.rN for a later one (a re-decode), N one more than
    the last, so the core (which reads each *.modems.json name once) picks up the new payloads."""
    pat = re.compile(rf"^{re.escape(stem)}(?:\.r(\d+))?\.modems\.json$")
    revs = [int(m.group(1) or 1) for m in (pat.match(n) for n in os.listdir(cap)) if m]
    return stem if not revs else f"{stem}.r{max(revs) + 1}"


def publish_capture(base, conf, log=None, dev=None):
    """Write rx897/captures/STEM.modems.json (STEM.rN.modems.json for a re-decode) for the decoded
    recording at base (in the store's rec/), with a sha256-verified copy of each listed payload
    file beside it under the same prefix: the payloads first, the listing last (a hidden temporary
    file, fsynced, renamed), as the core expects. Only while the store is usable and on the file
    system it had when found usable (dev, the caller's pin; StoreGone otherwise). An earlier listing and its payloads are left as they
    are. Returns the listing."""
    res, _ = read_results(base)
    if res is None:
        return None
    if dev is None:  # the caller's pin is the st_dev the store had when found usable
        st = probe_store(conf)
        if not st["ok"]:
            raise StoreGone(st["why"])
        dev = st["dev"]
    if not store_same(conf, dev) or os.stat(os.path.dirname(base)).st_dev != dev:
        raise StoreGone("the recording is not on the store found usable")
    side = read_side(base)
    stem = os.path.basename(base)
    cap = store_dir(conf, "captures", dev)
    prefix = listing_prefix(cap, stem)
    source = recordings_radio(conf)[0] or LEGACY_STREAM_HEAD
    listing = capture_listing(base, res, side, conf, cap, prefix, source, os.path.basename(os.path.dirname(base)), dev)
    write_verified(os.path.join(cap, prefix + ".modems.json"), (json.dumps(listing, indent=1) + "\n").encode(), dev)
    if log:
        log("capture-published", count=len(listing["verdicts"]), revision=prefix != stem)
    return listing


def capture_listing(base, res, side, conf, cap, prefix, source, day, dev, *, stream_radio=None):
    """Build a capture listing and transfer its payload files before publishing the listing."""
    stem, src_dir = os.path.basename(base), os.path.dirname(base)
    verdicts = []
    for b in recording_bursts(res):
        v = {k: b[k] for k in ("waveform", "mode", "start_s", "end_s", "quality_db", "eom", "bytes", "success",
                               "result", "why")}
        v["content"] = {"verdict": b["result"], "why": b["why"]}
        pf = b.get("payload_file")
        if pf and b["result"] == _cc.CONTENT_WRONG:
            v["withheld"] = {"payload_bytes": b.get("payload_bytes"), "why": WITHHELD_WHY}
        elif pf and STORE_NAME_RE.match(pf) and pf.startswith(stem + ".") and os.path.isfile(os.path.join(src_dir, pf)):
            name = prefix + pf[len(stem):]
            digest, n = copy_verified(os.path.join(src_dir, pf), os.path.join(cap, name), dev)
            v.update(payload_file=name, payload_bytes=n, sha256=digest, payload_kind=b["payload_kind"])
        elif pf:
            v["payload_note"] = "payload file missing beside the recording"
        verdicts.append(v)
    return {"capture": stem + ".flac", "source": source, "recording": f"rec/{day}/{stem}.flac",
            "recorded_utc": recorded_utc(side, stem),
            "stream": stream_of(conf, side.get("kind"), side.get("plan"), side.get("channel_index"), stream_radio),
            "seconds": side.get("seconds"), "verdicts": verdicts, "programs": decoder_ids(res, conf),
            "decoded_utc": res.get("decoded_utc")}


WITHHELD_WHY = "content wrong: marked, never sent on; the payload stays beside the recording"


def test_store_patch(conf):
    """Under --test-fakes with GALE_RX_TEST_STORE_USABLE set, the event writer's mount test follows
    it for the configured store only; any other path gets the real test."""
    if FAKES and rx_events is not None and _fake_mounted() is not None:
        real, root0 = rx_events.store_usable, os.path.realpath(store_root(conf))

        def fake(root):
            if os.path.realpath(root) != root0:
                return real(root)
            return (True, None) if _fake_mounted() else (False, "is not mounted (test)")
        rx_events.store_usable = fake


def open_events(pdir, conf, log=None, usable=False):
    """The RX event writer (tools/rx_events.py), or None: events = no, rx_events.py missing, or a
    bad setting. Its terminal is gale-rx's; its fallback events-fallback, else PRIVATE/modem-rx.
    It is given the store only when gale-rx's own probe found it usable (usable: probe_store, the
    TERMINAL folder included); otherwise its store is the fallback folder, which is no mount
    point, so it writes the fallback and never makes a folder on the store."""
    if conf.get("events", "yes") != "yes":
        return None
    if rx_events is None:
        if log:
            log("rx-events-off", why="rx_events.py is not beside gale_rx.py: no RX event lines")
        return None
    try:
        fb = events_fallback(pdir, conf)
        return rx_events.RxEvents(store=store_root(conf) if usable else fb, terminal=terminal_of(conf), fallback=fb)
    except (Refused, ValueError) as e:
        if log:
            log("rx-events-off", error=type(e).__name__)
        return None


def emit_event(writer, log, **ev):
    """One event line. A failed write is logged (by type) and never raised: it fails nothing."""
    if writer is None:
        return False
    try:
        writer.emit(**ev)
        return True
    except (OSError, ValueError) as e:
        if log:
            log("rx-event-not-written", error=type(e).__name__, event_name=ev.get("event"))
        return False


def recording_events(writer, res, base, conf, log=None):
    """The src "recording" lines for every burst of a decoded recording. Returns lines written."""
    if writer is None:
        return 0
    side = read_side(base)
    stream = stream_of(conf, side.get("kind"), side.get("plan"), side.get("channel_index"))
    ref, dec = recording_ref(os.path.basename(base)), decoder_ids(res, conf)
    count, n = {}, 0
    for b in recording_bursts(res):
        wf = b["waveform"]
        count[wf] = i = count.get(wf, 0) + 1
        eom = b.get("eom")
        # no hash of a withheld payload in the log (modem_verdict's lines are the same)
        sha = (b.get("sha_prefix") if isinstance(b.get("sha_prefix"), str) and b["result"] != _cc.CONTENT_WRONG
               else None)
        q = b.get("quality_db")
        base_ev = {"stream": stream, "src": "recording", "waveform": wf, "mode": b.get("mode"),
                   "quality_db": q if isinstance(q, (int, float)) and not isinstance(q, bool) else None,
                   "eom": None if eom is None else bool(eom),
                   "bytes": b.get("bytes") if isinstance(b.get("bytes"), int) else None,
                   "sha256": sha[:16] if sha and re.fullmatch(r"[0-9a-f]{8,}", sha) else None,
                   "ref": f"{ref}#{wf}.{i}", "decoder": dec.get(wf, "unknown@unknown")}
        if not b["success"]:
            n += emit_event(writer, log, event="failed", result=_cc.NO_DECODE, why=b["why"], **base_ev)
        elif wf == "110A" or b.get("checked"):
            n += emit_event(writer, log, event="decoded", result=_cc.UNVERIFIED,
                            why="modem quality only, before the content check", **base_ev)
            n += emit_event(writer, log, event="checked", result=b["result"], why=b["why"], **base_ev)
        else:
            n += emit_event(writer, log, event="decoded", result=b["result"], why=b["why"], **base_ev)
    return n


# A recording whose FLAC has not been written for this long is not one the recorder holds open.
RECOVER_IDLE_S = 120


def recover_close(base, log=None, force=False):
    """After a decode of a recording left open (gale-rx crashed, lost power, was killed, or its
    close failed): mark its sidecar closed, closed_by "recovered", so the mover takes it. Only
    when the recorder named it a leftover at its start (force), or its FLAC has not been written
    for RECOVER_IDLE_S (never the recording gale-rx is writing)."""
    side = read_side(base)
    if not side or side.get("closed") is True:
        return False
    try:
        if not force and time.time() - os.path.getmtime(base + ".flac") < RECOVER_IDLE_S:
            return False
    except OSError:
        return False
    side.update(closed=True, closed_by="recovered", end_reason=side.get("end_reason") or "recovered after decode")
    try:
        write_json(base + ".json", side)
    except OSError as e:
        if log:
            log("recover-close-failed", error=type(e).__name__)
        return False
    if log:
        log("recording-recovered", file=os.path.basename(base) + ".flac")
    return True


def decode(flac48, pdir, conf, ale=True, log=None, recover=False):
    """Decode one closed recording: a temporary 8 kHz WAV in the work dir, made and removed
    here by its exact path; results beside the recording, private only. Payload bytes go to
    .bin files (mode 600) and are reported by size and sha256 prefix only."""
    wd = work_dir(pdir, conf)
    sweep_work(wd, log)
    os.environ["TMPDIR"] = wd  # m110a_check's cf32 temporaries
    import tempfile
    tempfile.tempdir = wd
    fd, wav8 = tempfile.mkstemp(prefix="gale-rx-", suffix=".8k.wav", dir=wd)
    os.close(fd)
    try:
        res = _decode(flac48, wav8, conf, ale, log)
    finally:
        try:
            os.unlink(wav8)
        except OSError:
            pass
    # The recording's event lines. They never fail the decode: its results are written. Its
    # listing is published from the store copy, once the mover has landed the set (flush_buffer).
    base = flac48[:-5]
    recover_close(base, log, force=recover)
    try:
        w = open_events(pdir, conf, log, probe_store(conf)["ok"])
        recording_events(w, res, base, conf, log)
        if w is not None:
            w.close()
    except Exception as e:  # noqa: BLE001  (an event write never fails a decode)
        if log:
            log("rx-event-not-written", error=type(e).__name__)
    return res


def _decode(flac48, wav8, conf, run_ale=True, log=None):
    return decode_audio(flac48, wav8, conf, to_8k_mono(flac48, wav8), run_ale, log)


def decode_audio(source, wav8, conf, x, run_ale=True, log=None):
    """Common passes. The private WAV and the sample array must contain identical mono S16 audio."""
    base = os.path.splitext(source)[0]
    try:
        with open(base + ".json", encoding="utf-8") as f:
            side = json.load(f)
    except (OSError, ValueError):
        side = {}
    kind = side.get("kind", "park")
    overruns = [o for o in side.get("overruns", []) if isinstance(o, dict) and "s" in o]
    res = {"file": os.path.basename(source), "kind": kind, "overruns": len(overruns), "modem_commit": conf.get("modem-commit") or None,
           "decoded_utc": utc_text()}
    if not side.get("closed"):
        res["note"] = ("recording not closed cleanly (gale-rx stopped or crashed while it was open): "
                       "decoded as found, up to the last 30 s sync")
    build = os.path.join(conf["bin-dir"], "..", "BUILD.json")
    try:
        with open(build, encoding="utf-8") as f:
            res["build"] = json.load(f)
    except (OSError, ValueError):
        pass
    prev, _ = read_results(base)
    prev_gap = prev.get("gap_redecode") if prev is not None else None
    current = current_payloads(base)
    if current is None:  # results there but unreadable: what they name is unknown, so nothing goes
        if log:
            log("payload-clear-skipped", file=os.path.basename(source), why="results unreadable")
    else:
        clear_payloads(base, current)  # before this decode numbers its own
    payloads = []
    passes = {}
    try:
        _start_passes(conf, kind, wav8, run_ale, passes)
        _decode_all(source, wav8, conf, run_ale, res, side, overruns, payloads, passes, base, kind, x)
    finally:
        for _, (p, out, err) in passes.items():  # anything left after a failure: stopped, its file removed
            if p.poll() is None:
                p.kill()
                p.wait()
            if err:
                err.close()
            try:
                os.unlink(out)
            except OSError:
                pass
        remove_appc_dir(wav8)  # appc_rx's payload files never outlive the decode in the work dir
    if not os.path.exists(source):
        # The input left during the decode: results beside it would be an orphan nothing reads.
        raise FileNotFoundError("recording gone during decode")
    gap = gap_spans(res)
    redecoded = prev_gap in (GAP_PENDING, GAP_DONE)
    if redecoded:
        res["gap_redecode"] = GAP_DONE
    elif gap:
        res["gap_redecode"] = GAP_PENDING
    write_json(base + ".results.json", res)
    drop_unnamed(payloads, res)
    if redecoded and gap and log:
        log("decode-gap-kept", file=os.path.basename(source), spans=gap)
    return res


# appc_rx's payload directory: wav8 plus this, in the work dir, mode 700; emptied and removed by
# _decode, whatever happens.
APPC_DIR_SUFFIX = ".appc.d"
# appc_rx holds the whole recording in memory, about 0.4 GB per 1000 s of 8 kHz audio (measured on
# saga: 830 MB and 36 CPU-s for 2036 s). A recording longer than appc-piece-s is decoded in pieces of
# that length that overlap by appc-overlap-s, one at a time; a burst is taken from the piece it
# starts in, unless it starts in the overlap, where the next piece (which holds more of it) has it.
# A piece keeps bursts that start up to APPC_EDGE_S past its step too, so one starting on the
# boundary is never left to a piece that starts on its first sample; the two copies are one burst
# (APPC_DUP_S) and the better one is kept. A burst longer than the overlap that starts near a
# piece's end is cut short.
APPC_EDGE_S = 0.5
# Bursts starting closer than this are one burst seen twice (as 110A's messages): the better kept.
APPC_DUP_S = 1.0
# appc_rx stops looking for bursts once it has this many in one run: RxConfig.max_bursts's default
# (third_party/m110b-appc/src/appc_rx.h:47; the loop's break at src/appc_rx.cpp:872), not settable
# from its command line. Its summary line's burst count at this value means the cap was reached.
APPC_MAX_BURSTS = 1000
# What results.json keeps of each appc_rx burst line (never the payload: that goes to a .bin).
APPC_KEYS = ("mode", "start_s", "end_s", "freq_offset_hz", "detect_metric", "frames", "probe_sign_errors",
             "block_snr_db", "block_raw_ber", "block_soft_ber", "eom", "end_reason", "variant", "variant_name",
             "clean", "slips", "block_erased", "variant_settled")


def wav_seconds(path, sr=8000):
    """Length of to_8k_mono's 16-bit mono WAV, from its size."""
    return max(0, os.path.getsize(path) - 44) / (2 * sr)


def appc_lines(stdout, pd, offset, overruns, until=None, *, require_summary=False):
    """One appc_rx run's output: (burst records, lines not JSON, burst cap reached). Times are moved
    by offset s; with until, only bursts that start before it. A clean burst's payload (a file
    appc_rx wrote into pd, and nowhere else) is read into the record's "_data", for appc_result to
    keep. A clean burst is received unless its payload write failed."""
    out, bad, summary, count, clean = [], 0, None, 0, 0
    for ln in stdout.splitlines():
        if not ln.strip():
            continue
        try:
            b = json.loads(ln)
        except ValueError:
            b = None
        if not isinstance(b, dict):
            bad += 1
            continue
        if require_summary and summary is not None:
            raise ValueError("unexpected data after Appendix C summary")
        if b.get("type") == "summary":
            summary = b
            continue
        if b.get("type") != "burst":
            if require_summary:
                raise ValueError("unrecognized Appendix C output")
            continue
        count += 1  # include the overlap even if the next piece owns this burst
        if require_summary and (type(b.get("clean")) is not bool or type(b.get("eom")) is not bool
                                or type(b.get("bytes")) is not int or b["bytes"] < 0
                                or (b["clean"] and (not b["eom"] or not b["bytes"]))):
            raise ValueError("invalid Appendix C burst report")
        clean += b.get("clean") is True
        rec = {k: b[k] for k in APPC_KEYS if k in b}
        for k in ("start_s", "end_s"):
            if isinstance(rec.get(k), (int, float)):
                rec[k] = round(rec[k] + offset, 3)
        in_overlap = until is not None and isinstance(rec.get("start_s"), (int, float)) and rec["start_s"] >= until
        if in_overlap and not require_summary:
            continue
        rec["clean"] = b.get("clean") is True
        rec["payload_bytes"] = b.get("bytes")
        rec["received"] = rec["clean"]
        src = b.get("payload_file")
        if rec["clean"]:
            data = None
            if not isinstance(src, str) or not src:
                pass  # appc_rx names no file when it could not write one (tools/appc_rx.cpp: path = "")
            elif os.path.dirname(os.path.abspath(src)) != os.path.abspath(pd):
                rec["payload_note"] = "payload file not in appc_rx's directory: not read"
            else:
                try:
                    with open(src, "rb") as f:
                        data = f.read()
                except OSError:
                    pass
            if "payload_note" not in rec:
                if data is None or (isinstance(b.get("bytes"), int) and len(data) != b["bytes"]):
                    rec["payload_note"] = "payload write failed"
                    rec["received"] = False
                elif data:
                    rec["_data"] = data
                else:
                    rec["payload_note"] = "payload empty"
                    rec["received"] = False
            if require_summary and "_data" not in rec:
                raise ValueError("missing or inconsistent Appendix C payload")
        if in_overlap:
            continue
        mark_overruns(rec, rec.get("start_s", 0.0), rec.get("end_s", rec.get("start_s", 0.0) + 1.0), overruns)
        out.append(rec)
    if require_summary and (bad or not summary or type(summary.get("bursts")) is not int or summary["bursts"] != count
                            or type(summary.get("clean")) is not int or summary["clean"] != clean):
        raise ValueError("missing or inconsistent Appendix C summary")
    cap = isinstance(summary, dict) and isinstance(summary.get("bursts"), int) and summary["bursts"] >= APPC_MAX_BURSTS
    return out, bad, cap


def appc_exit_rank(rc):
    """How bad an exit is: 0, then a nonzero exit, then a signal (Popen's negative returncode)."""
    return (0 if rc == 0 else 1 if rc > 0 else 2, abs(rc))


def appc_quality(rec):
    snr = rec.get("block_snr_db")
    m = (sum(snr) / len(snr) if isinstance(snr, list) and snr and all(isinstance(v, (int, float)) for v in snr)
         else float("-inf"))
    return (rec.get("received") is True, rec.get("clean") is True, rec.get("eom") is True, m)


def appc_dedup(recs):
    """A burst from one appc_rx run that starts within APPC_DUP_S of a burst kept from another run
    is that burst seen by two pieces: the one received, else clean, else with EOM, else with the
    higher mean block SNR is kept. Bursts of one run are never merged, and each is compared with
    the start the kept burst first had (its anchor never moves). Records carry their run as
    "_run". (kept, dropped)"""
    timed = sorted((r for r in recs if isinstance(r.get("start_s"), (int, float))), key=lambda r: r["start_s"])
    groups, dropped = [], 0  # [anchor start, kept record, runs seen]
    for r in timed:
        g = next((g for g in reversed(groups) if r["start_s"] - g[0] < APPC_DUP_S and r.get("_run") not in g[2]),
                 None)
        if g is None:
            groups.append([r["start_s"], r, {r.get("_run")}])
            continue
        dropped += 1
        g[2].add(r.get("_run"))
        if appc_quality(r) > appc_quality(g[1]):
            g[1] = r
    return [g[1] for g in groups] + [r for r in recs if not isinstance(r.get("start_s"), (int, float))], dropped


def appc_result(runs, keep):
    """results.json's appc record from appc_rx's runs, each (lo_s, hi_s, exit, records, lines not
    JSON, cap reached): the whole file is one run, a long recording one per piece. The pass is ok
    only when every run exited 0, no output line failed to parse, no run reached the burst cap and
    no clean burst's payload write failed; exit is the worst of the exits (a signal is worse than a nonzero
    exit), exits each run's, and not_covered_s the spans of runs that were not ok, where detected
    and received may undercount. Payloads are kept here, after duplicates are dropped."""
    exits = [rc for _, _, rc, _, _, _ in runs]
    recs = [dict(r, _run=i) for i, run in enumerate(runs) for r in run[3]]
    kept, dropped = appc_dedup(recs)
    for r in kept:
        r.pop("_run", None)
        data = r.pop("_data", None)
        if data:
            r.update(keep("appc", data))
    notes = []
    not_covered = [[round(lo, 3), round(hi, 3)] for lo, hi, rc, _, _, _ in runs if rc != 0]
    if not_covered:
        notes.append("appc_rx did not exit 0 over the spans in not_covered_s (see exits): "
                     "bursts there may be missing, and detected and received may undercount")
    bad = sum(run[4] for run in runs)
    if bad:
        notes.append(f"{bad} appc_rx output line(s) not JSON: counted, not read")
    for lo, hi, _, _, _, cap in runs:
        if cap:
            notes.append(f"appc_rx reached its cap of {APPC_MAX_BURSTS} bursts over {round(lo, 3)}-{round(hi, 3)} s: "
                         "bursts after the last one it listed there were not looked for")
    failed = sum(1 for r in kept if r.get("payload_note") == "payload write failed")
    if failed:
        notes.append(f"{failed} clean burst(s) whose payload write failed: not counted as received")
    capped = any(run[5] for run in runs)
    return {"exit": max(exits, key=appc_exit_rank) if exits else None, "exits": exits,
            "ok": bool(exits) and all(rc == 0 for rc in exits) and not (bad or capped or failed),
            "not_covered_s": not_covered, "notes": notes,
            "bursts": kept, "duplicates_dropped": dropped, "lines_not_json": bad,
            "detected": len(kept), "received": sum(1 for r in kept if r.get("received"))}


def _wait_pass(p, err, t0):
    p.wait(timeout=max(1.0, t0 + PASS_TIMEOUT_S - time.monotonic()))
    if err and p.returncode:
        err.seek(0)
        raise subprocess.CalledProcessError(p.returncode, p.args, stderr=err.readline())


def appc_in_pieces(rx, wav8, x, overruns, t0, piece_s, overlap_s, sr=8000, strict=False, *, require_summary=False):
    """appc_rx over a long recording in pieces of piece_s overlapping by overlap_s: each piece a
    private WAV in the work dir, removed by exact path after its run, as is appc_rx's payload
    directory. Returns the runs for appc_result. A timeout or any other failure removes the piece's
    files and is raised: the decode fails, as for a whole-file pass."""
    from scipy.io import wavfile
    if not 0 < overlap_s < piece_s:
        raise ValueError("appc piece and overlap")  # refused at start (check_appc); never a 1 s step
    total = len(x) / sr
    step = piece_s - overlap_s
    runs, start = [], 0.0
    while start < total:
        last = start + piece_s >= total
        piece = f"{wav8}.appc-{int(start)}.wav"
        out = f"{piece}.out"
        fd = os.open(piece, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        err = tempfile.TemporaryFile() if strict else None
        try:
            wavfile.write(piece, sr, x[int(start * sr):int((start + piece_s) * sr)])
            pd = piece + APPC_DIR_SUFFIX
            os.mkdir(pd, 0o700)
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                p = subprocess.Popen([rx, "--out-dir", pd, piece], stdin=subprocess.DEVNULL, stdout=fd,
                                     stderr=err or subprocess.DEVNULL)
            finally:
                os.close(fd)
            try:
                _wait_pass(p, err, t0)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise
            with open(out, encoding="utf-8", errors="replace") as f:
                text = f.read()
            # a burst starting in the overlap belongs to the next piece, which holds more of it
            recs, bad, cap = appc_lines(text, pd, start, overruns,
                                        until=None if last else start + step + APPC_EDGE_S,
                                        require_summary=require_summary)
            runs.append((start, min(start + piece_s, total), p.returncode, recs, bad, cap))
        finally:
            if err:
                err.close()
            remove_appc_dir(piece)
            for f in (out, piece):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        if last:
            break
        start += step
    return runs


def remove_appc_dir(wav8):
    """Remove appc_rx's payload directory for wav8: its files by exact path, then the directory."""
    pd = wav8 + APPC_DIR_SUFFIX
    if not os.path.isdir(pd):
        return
    for f in os.listdir(pd):
        os.unlink(os.path.join(pd, f))
    os.rmdir(pd)


# Each whole-file pass must end within this of the decode's start. The three run at once beside the
# 110A work at nice 19, so each gets a share of the idle CPU; measured on munin, about 0.5 CPU-s per
# audio s for ALE soft (section 4 of docs/rx-scheduler.md).
PASS_TIMEOUT_S = 6 * 3600


def _start_passes(conf, kind, wav8, run_ale, passes):
    """ALE hard, ALE soft, 110D and 110B Appendix C read the whole 8 kHz file and nothing of each
    other: they run at once, beside the 110A work, as children of this decoder (so at its nice 19
    and I/O class idle). Each one's output goes to a private file beside wav8 in the work dir;
    appc_rx writes its payload files into a private directory there too (APPC_DIR_SUFFIX)."""
    ale = bin_path(conf, "ale-rx")
    ale_offs = conf.get("ale-offsets-net" if kind == "net" else "ale-offsets-park", "")
    runs = []
    if run_ale and os.access(ale, os.X_OK):
        offs = ["--offsets", ale_offs] if ale_offs else []
        runs += [("hard", [ale, *offs, wav8], None), ("soft", [ale, "--soft", *offs, wav8], None)]
    m110d = bin_path(conf, "m110d_rx")
    if os.access(m110d, os.X_OK):
        opts = ["--phase-retry"] if conf.get("m110d-phase-retry") else []
        runs.append(("m110d", m110d_offline_args(m110d, *opts), wav8))
    appc = bin_path(conf, "appc_rx")
    if os.access(appc, os.X_OK) and wav_seconds(wav8) <= float(conf["appc-piece-s"]):  # longer: in pieces
        pd = wav8 + APPC_DIR_SUFFIX
        os.mkdir(pd, 0o700)
        runs.append(("appc", [appc, "--out-dir", pd, wav8], None))
    for tag, argv, stdin in runs:
        out = f"{wav8}.{tag}.out"
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with open(stdin, "rb") if stdin else open(os.devnull, "rb") as f:
                # A pipe could fill before the concurrent passes are collected.
                err = tempfile.TemporaryFile() if conf.get("strict-decoders") else None
                try:
                    passes[tag] = (subprocess.Popen(argv, stdin=f, stdout=fd, stderr=err or subprocess.DEVNULL), out, err)
                except OSError:
                    if err:
                        err.close()
                    raise
        finally:
            os.close(fd)
    return passes


def _pass_output(passes, tag, t0):
    """(exit, stdout) of a pass started by _start_passes, waited for within PASS_TIMEOUT_S of t0."""
    p, out, err = passes[tag]
    _wait_pass(p, err, t0)
    with open(out, encoding="utf-8", errors="replace") as f:
        text = f.read()
    os.unlink(out)
    return p.returncode, text


def serial_check(conf, x, waveform, rec, data, sr=8000):
    """The modem's 110D or Appendix C content check (content_check.serial_content_check) over the audio the
    burst was decoded from, or None where the modem checkout has none. A verdict on a closed recording:
    it never holds back live delivery."""
    check = getattr(_cc, "serial_content_check", None)
    return check(conf, x, waveform, rec, data, sr) if check else None


def _decode_all(source, wav8, conf, run_ale, res, side, overruns, payloads, passes, base, kind, x):
    import m110a_check as mc  # noqa: E402  (the repo's 110A wrapper: run_rx, parse)
    t0 = time.monotonic()

    def keep(kind, data):
        n = len(payloads) + 1
        p = f"{base}.{kind}.{n}.bin"
        write_bytes_private(p, data)
        payloads.append(p)
        return {"payload_bytes": len(data), "payload_sha256": sha_prefix(data), "payload_file": os.path.basename(p)}

    # 110A: find preambles, then decode a copy cut 0.1 s before each (m110a_rx AUTO fails when
    # the preamble starts more than about 0.2 s into its buffer), with the offset search.
    strict = conf.get("strict-decoders", False)
    reports = conf.get("require-pass-reports", False)
    rx = bin_path(conf, "m110a_rx")
    a = {"rx": "m110a_rx", "candidates": [], "messages": []}
    if os.access(rx, os.X_OK):
        sr = 8000
        found = []
        step = (mc.CHUNK_S - mc.OVERLAP_S) * sr
        for start in range(0, max(1, len(x) - mc.OVERLAP_S * sr), step):
            piece = x[start:start + mc.CHUNK_S * sr]
            if len(piece) < sr:
                break
            _, text = mc.run_rx(rx, piece, sr, 0.0, strict=strict)
            parsed = mc.parse(text)
            if reports:
                check_110a_report(text, parsed)
            found += [(m["start_s"] + start / sr, m.get("end_s", m["start_s"] + 1.0) + start / sr)
                      for m in parsed if "start_s" in m]
        spans = bursts(x, sr)
        cands = []
        for t, e, src in sorted([(t, e, "preamble") for t, e in found] + [(t, e, "burst") for t, e in spans]):
            if not cands or t - cands[-1][0] >= 1.0:
                cands.append((t, src, e))
        offsets = [float(v) for v in conf["m110a-offsets"].split(",") if v.strip()]
        offset_jobs = int(conf.get("m110a-offset-jobs", 1))
        max_s = float(conf["m110a-max-message-s"])
        decoded_until = -1.0
        checked = {}  # the content check's run per copy and offset, shared by the copy's messages
        silent = []  # copies [a0, end) in which m110a_rx reported no message at any offset
        a["skipped_in_silent_copy"] = 0
        for i, (t, src, t_end) in enumerate(cands):
            if t < decoded_until:
                continue
            a0 = max(0.0, t - 0.1)
            if in_silent_copy(t, a0, silent):
                a["skipped_in_silent_copy"] += 1
                continue
            full = min(len(x) / sr, t + max_s)
            end = cut_end(t, spans, max_s, len(x) / sr)
            best = decode_cut(mc, rx, x, sr, a0, end, offsets, offset_jobs, strict, require_summary=reports)
            recut = end < full and best and not complete(best, end)
            if recut:
                # m110a_rx saw 110A in the shorter copy but did not decode it whole: the copy may
                # have cut the message short, so the full copy decides. A copy in which it saw
                # nothing at any offset is not cut again: the full copy starts on the same samples.
                end = full
                best = decode_cut(mc, rx, x, sr, a0, end, offsets, offset_jobs, strict, require_summary=reports)
            if best is None:
                silent.append((a0, end))
            span_end = max([t_end] + [m.get("end_s", t) for m in best or []])
            cand = {"t_s": round(t, 2), "from": src, "span_s": [round(t, 2), round(span_end, 2)], "cut_s": round(end - a0, 1),
                    **({"recut": True} if recut else {}),
                    "decoded": bool(best and any(m.get("success") for m in best))}
            mark_overruns(cand, t, span_end, overruns)
            a["candidates"].append(cand)
            for m in best or []:
                rec = {k: m[k] for k in ("start_s", "end_s", "mode", "success", "bytes", "snr_db", "quality_db", "eom",
                                         "offset_hz", "err") if k in m}
                if modem_success(m) and m.get("hex"):
                    data = None
                    try:
                        data = bytes.fromhex(m["hex"])
                        rec.update(keep("m110a", data))
                    except ValueError:
                        rec["payload_note"] = "hex not parsed"
                    decoded_until = max(decoded_until, m.get("end_s", t))
                    if data is not None:
                        # on the copy this message was decoded from: [a0, end) at its offset
                        rec["content"] = content_check(conf, x, rec, data, a0, end, checked)
                # m110a_rx's success=1 comes from probe quality, not from the bytes (110A has no CRC):
                # a decode is called real only when the re-encode check verified every byte of it
                # ("content ok"). A pass that leaves bytes unchecked (CONTENT_PART: a last block that
                # is not whole; CONTENT_PREFIX: the check decoded fewer bytes) is not real, and
                # verified_bytes says how many from the first it vouches for.
                rec["real"] = is_real(rec.get("content", {}))
                mark_overruns(rec, rec.get("start_s", t), rec.get("end_s", rec.get("start_s", t) + 1.0), overruns)
                if not any(abs(rec.get("start_s", -9) - o.get("start_s", -99)) < 1 for o in a["messages"]):
                    a["messages"].append(rec)
        a["preambles_found"] = len(found)
        a["decoded"] = sum(1 for m in a["messages"] if m.get("success"))
        a["real"] = sum(1 for m in a["messages"] if m.get("real"))
        verdicts = {}
        for m in a["messages"]:
            if "content" in m:
                verdicts[m["content"]["verdict"]] = verdicts.get(m["content"]["verdict"], 0) + 1
        a["content_verdicts"] = verdicts
        # A check that crashed, timed out or could not start: the message stays "not checked" with
        # its why (check failed: ...), and the count goes in the results and the decode-ok line.
        a["checks_failed"] = sum(1 for m in a["messages"]
                                 if str(m.get("content", {}).get("why", "")).startswith(CHECK_FAILED))
    else:
        a["missing"] = True
    res["m110a"] = a

    # ALE: ale-rx, hard then soft decisions (started by _start_passes). The words go to a private
    # .jsonl beside the file.
    ale_offs = conf.get("ale-offsets-net" if kind == "net" else "ale-offsets-park", "")
    res["ale"] = {"offsets": ale_offs or "ale-rx default"}
    for tag in ("hard", "soft"):
        if not run_ale:
            res["ale"][tag] = {"skipped": "decode backlog over backlog-h: ALE skipped on park recordings"}
            continue
        if tag not in passes:
            res["ale"][tag] = {"missing": True}
            continue
        rc, stdout = _pass_output(passes, tag, t0)
        if reports and any(ln.strip() and not ln.startswith("{") for ln in stdout.splitlines()):
            raise ValueError("unrecognized ALE output")
        words = [ln for ln in stdout.splitlines() if ln.startswith("{")]
        out = f"{base}.ale-{tag}.jsonl"
        write_private(out, "\n".join(words) + ("\n" if words else ""))
        types, in_overrun = {}, 0
        for ln in words:
            try:
                w = json.loads(ln)
            except ValueError:
                w = {}
            ty = w.get("type", "?")
            types[ty] = types.get(ty, 0) + 1
            # ale-rx timestamps the END of an ALE word. Each word spans 49
            # symbols of 64 samples. Prefer the exact sample to the rounded t.
            sample, t = w.get("sample"), w.get("t")
            if reports and not (type(sample) is int and 0 <= sample <= len(x)
                                and type(t) in (int, float) and abs(t - sample / 8000) <= .000501
                                and isinstance(ty, str) and ty and ty != "?"
                                and re.fullmatch(r"[0-9a-fA-F]{6}", w.get("word", ""))):
                raise ValueError("incomplete or inconsistent ALE word")
            if type(sample) is int:
                lo, hi = (sample - 3136) / 8000, sample / 8000
            elif type(t) in (int, float):  # legacy word records without sample
                lo, hi = t - .392, t
            else:
                continue
            if overlapping(lo, hi, overruns, half_open=True):
                in_overrun += 1
        res["ale"][tag] = {"exit": rc, "words": len(words), "types": types, "file": os.path.basename(out),
                           "words_in_overrun": in_overrun}

    # 110D: m110d_rx --stream over the whole file (started by _start_passes).
    if "m110d" in passes:
        rc, stdout = _pass_output(passes, "m110d", t0)
        msgs = []
        for msg in m110d_reports(stdout) if rc == 0 else ():
            data, why = m110d_payload(msg)
            lo, hi = _num(msg.get("stream_start_s")), _num(msg.get("stream_end_s"))
            if lo is not None and hi is not None and 0 <= lo < hi:
                mark_overruns(msg, lo, hi, overruns, half_open=True)
            # text= is escaped binary, never metadata for the results or logs.
            msg.pop("text", None)
            if data:
                msg.update(keep("m110d", data))
                rec = {"mode": f"WID{msg.get('wid')} {msg.get('interleaver')}", "start_s": lo, "end_s": hi,
                       "offset_hz": _num(msg.get("freq_offset_hz")) or 0.0, "eom": _num(msg.get("eom"), int)}
                content = serial_check(conf, x, "110D", rec, data)
                if content:
                    msg.update(content=content, real=is_real(content))
            elif why:
                msg["payload_note"] = why
            msgs.append(msg)
        res["m110d"] = {"exit": rc, "messages": msgs, "max_message_s": M110D_OFFLINE_MAX_S,
                        "cuts": sum(m.get("stream_note") == "cut" for m in msgs),
                        "acquired": sum(1 for m in msgs if m.get("acquired") in ("1", "yes", "true"))}
    else:
        res["m110d"] = {"missing": True}
    # 110B Appendix C: appc_rx over the whole file (started by _start_passes), or in pieces when the
    # file is longer than appc-piece-s. One JSON line per burst. A burst is received only when
    # appc_rx calls it clean (EOM found and every interleaver block inside the calibrated SNR and
    # BER limits; the waveform has no CRC) and its payload was written. Only a received burst's
    # payload is kept, as STEM.appc.N.bin; results report it by size and sha256 prefix.
    if "appc" in passes:
        rc, stdout = _pass_output(passes, "appc", t0)
        recs, bad, cap = appc_lines(stdout, wav8 + APPC_DIR_SUFFIX, 0.0, overruns,
                                   require_summary=reports)
        remove_appc_dir(wav8)
        res["appc"] = appc_result([(0.0, len(x) / 8000, rc, recs, bad, cap)], keep)
    elif os.access(bin_path(conf, "appc_rx"), os.X_OK):
        piece_s, overlap_s = float(conf["appc-piece-s"]), float(conf["appc-overlap-s"])
        runs = appc_in_pieces(bin_path(conf, "appc_rx"), wav8, x, overruns, t0, piece_s, overlap_s,
                              strict=strict, require_summary=reports)
        res["appc"] = {**appc_result(runs, keep), "pieces": len(runs), "piece_s": piece_s, "overlap_s": overlap_s}
    else:
        res["appc"] = {"missing": True}
    for b in res["appc"].get("bursts", []):
        if b.get("received") is not True or not b.get("payload_file"):
            continue
        with open(os.path.join(os.path.dirname(base), b["payload_file"]), "rb") as f:
            data = f.read()
        content = serial_check(conf, x, APPC_WAVEFORM, {**b, "offset_hz": b.get("freq_offset_hz")}, data)
        if content:
            b.update(content=content, real=is_real(content))
    res["unreliable"] = sum(1 for m in res["m110a"].get("messages", []) + res["m110a"].get("candidates", [])
                            + res["m110d"].get("messages", []) + res["appc"].get("bursts", [])
                            if m.get("unreliable"))


# A 110A candidate inside a burst is cut at the end of its burst plus CUT_PAD_S (bursts closer than
# that are one span: a fade inside a message), and at least CUT_MIN_S long. One the burst finder did
# not see (a preamble too weak for it) keeps the m110a-max-message-s cut.
CUT_PAD_S, CUT_MIN_S = 10.0, 20.0
# A success ending this close to the copy's end without EOM may have been cut short.
CUT_EDGE_S = 1.0
# A candidate this far or more before the end of a silent copy has its preamble inside that copy.
SILENT_GUARD_S = 10.0


def in_silent_copy(t, a0, silent):
    """True when the candidate at t s, whose copy would start at a0, lies inside a silent copy
    (a0 at or after the silent copy's start, t at least SILENT_GUARD_S before its end): m110a_rx
    scans its whole input for preambles, so one starting at t would have shown there."""
    return any(s0 <= a0 and t + SILENT_GUARD_S <= s1 for s0, s1 in silent)


def check_110a_report(text, messages):
    summary = re.search(r"(?m)^m110a_rx: (\d+) preamble\(s\) found, (\d+) decoded with success\n?\Z", text)
    # AUTO can acquire a final preamble without enough samples to try a
    # 0.5 s decode. Such a preamble counts but emits no message row.
    if (not summary or int(summary[1]) < len(messages)
            or int(summary[2]) != sum(m.get("success") == 1 for m in messages)):
        raise ValueError("missing or inconsistent 110A pass summary")
    for m in messages:
        if type(m.get("success")) is not int or m["success"] not in (0, 1) or "start_s" not in m:
            raise ValueError("invalid 110A message report")
        if m["success"] and (not m.get("hex") or type(m.get("bytes")) is not int or m["bytes"] <= 0
                             or m["bytes"] != len(bytes.fromhex(m["hex"]))):
            raise ValueError("invalid successful 110A report")


def decode_cut(mc, rx, x, sr, a0, end, offsets, offset_jobs=1, strict=False, *, require_summary=False):
    """m110a_rx over the copy [a0, end) s with the offset search: the first offset's successes, else
    the first offset's messages, else None. Times are in the recording's seconds."""
    piece = x[int(a0 * sr):int(end * sr)]

    def run_offset(off):
        _, text = mc.run_rx(rx, piece, sr, off, strict=strict)
        ms = mc.parse(text)
        if require_summary:
            check_110a_report(text, ms)
        for m in ms:
            for k in ("start_s", "end_s"):
                if k in m:
                    m[k] = round(m[k] + a0, 3)
            m["offset_hz"] = off
        return ms

    best = None
    offsets = iter(offsets)
    jobs = max(1, offset_jobs)
    with (ThreadPoolExecutor(max_workers=jobs) if jobs > 1 else nullcontext()) as pool:
        run_batch = pool.map if pool else map
        # Submit only one batch ahead of the decision; map yields in offset order.
        while batch := list(islice(offsets, jobs)):
            results = run_batch(run_offset, batch)
            # A winning offset must not hide a failed sibling in the same batch.
            for ms in (list(results) if strict else results):
                good = [m for m in ms if m.get("success")]
                if good:
                    return good
                if best is None and ms:
                    best = ms
    return best


def complete(msgs, end):
    """True when the copy ending at end s gave a whole decode: a success, and every success either
    reached its EOM or ended more than CUT_EDGE_S before the copy's end."""
    good = [m for m in msgs if m.get("success")]
    return bool(good) and all(m.get("eom") == 1 or m.get("end_s", end) < end - CUT_EDGE_S for m in good)


def cut_end(t, intervals, max_s, total_s):
    """Where the copy for a candidate at t s ends: the end of the chained span of intervals
    (start, end) that covers t, plus CUT_PAD_S, at least CUT_MIN_S after t; t + max_s when no
    interval covers t; never past max_s or the recording."""
    iv = sorted(intervals)
    if not any(a <= t + 1.0 and b >= t for a, b in iv):
        return min(total_s, t + max_s)
    e = t
    for a, b in iv:
        if b < t - 1.0:
            continue
        if a > e + CUT_PAD_S:
            break
        e = max(e, b)
    return min(total_s, t + max_s, max(t + CUT_MIN_S, e + CUT_PAD_S))


def overlapping(lo, hi, overruns, *, half_open=False):
    """Windows crossing [lo, hi] s (or [lo, hi) for exact sample spans) as {offset_s, ms}. An older
    sidecar without a window gets OVERRUN_SLACK_S each side of its offset."""
    out = []
    for o in overruns:
        w = o.get("window_s") or [o["s"] - OVERRUN_SLACK_S, o["s"] + OVERRUN_SLACK_S + (o.get("ms") or 0) / 1000]
        hit = w[0] < hi and lo < w[1] if half_open else w[0] <= hi and lo <= w[1]
        if hit:
            out.append({"offset_s": o["s"], "ms": o.get("ms")})
    return out


def mark_overruns(rec, lo, hi, overruns, *, half_open=False):
    """Mark a burst, preamble or message whose time span overlaps an overrun as unreliable."""
    hit = overlapping(lo, hi, overruns, half_open=half_open)
    if hit:
        rec["unreliable"] = "overrun"
        rec["overruns"] = hit


def unescape_110d(text):
    out, i = bytearray(), 0
    while i < len(text):
        if text[i] == "\\" and text[i + 1:i + 2] == "x":
            try:
                out.append(int(text[i + 2:i + 4], 16))
                i += 4
                continue
            except ValueError:
                pass
        out.extend(text[i].encode("utf-8", "replace"))
        i += 1
    return bytes(out)


# DataCapture::MAX_S is 600 s plus 2 s of pre-roll. Allow a small
# margin for the stream decoder's retry boundary, even on a forced net
# recording. The live decoder has its own latency and memory policy.
M110D_OFFLINE_MAX_S = 610


def m110d_offline_args(rx, *opts):
    return [rx, "--stream", *opts, "--max-message", str(M110D_OFFLINE_MAX_S)]


def m110d_reports(stdout):
    """Parse the numbered, blank-line-terminated blocks from m110d_rx --stream.

    An incomplete report (or a binary that ignores --stream) is a failed pass.
    Parse the whole output before writing anything. Only text= can carry bytes.
    """
    import math
    fields = {"acquired", "wid", "interleaver", "wid_checksum", "dcd", "payload", "payload_note",
              "eom", "bytes", "acq_time_s", "acq_metric", "stream_start_s", "stream_end_s",
              "freq_offset_hz", "eq_snr_db", "stream_note", "text"}
    msgs, cur, intervals = [], None, {}
    for line in stdout.splitlines():
        if not line:
            if cur is not None:
                if cur.get("acquired") not in ("0", "1") or "stream_end_s" not in cur:
                    raise ValueError("incomplete 110D report")
                # A bad measurement must not poison JSON for the following bursts.
                for k in ("stream_start_s", "stream_end_s", "acq_time_s", "freq_offset_hz", "eq_snr_db"):
                    if k in cur:
                        value = _num(cur[k])
                        if value is None or not math.isfinite(value):
                            cur[k] = None
                if "bytes" in cur and not re.fullmatch(r"[0-9]{1,20}", cur["bytes"]):
                    cur["bytes"] = None
                window = (_num(cur.get("stream_start_s")), _num(cur["stream_end_s"]))
                # Repeated bytes at another time are a real retransmission. Only a
                # previously admissible burst can claim this exact stream interval.
                if None not in window and window in intervals and m110d_payload(intervals[window])[0]:
                    cur.update(payload="skipped", payload_note="duplicate stream interval")
                elif None not in window:
                    intervals[window] = cur
                msgs.append(cur)
                cur = None
            continue
        key, sep, value = line.partition("=")  # quotes, spaces and further '=' are data
        if not sep:
            raise ValueError("invalid 110D report")
        if key == "message":
            if cur is not None or value != str(len(msgs) + 1):
                raise ValueError("invalid 110D message sequence")
            cur = {"message": value}
        elif cur is None or key in cur:
            raise ValueError("unexpected 110D field")
        elif key in fields:
            cur[key] = value
    if cur is not None:
        raise ValueError("unterminated 110D report")
    return msgs


def m110d_payload(msg):
    """The same admission gate for scanner WAVs and recorded radio audio."""
    if msg.get("stream_note") == "cut":
        return None, "stream cut at the offline message limit"
    if msg.get("acquired") != "1" or msg.get("payload") != "decoded":
        return None, msg.get("payload_note") or "payload not decoded"
    if msg.get("wid_checksum") != "ok" or msg.get("dcd") != "1":
        return None, "invalid WID or carrier indication"
    if msg.get("eom") != "1":
        return None, "missing end of message"
    # Match the stream writer's interleaver_params and Table D-XVI names.
    wid, il = msg.get("wid", ""), msg.get("interleaver")
    if (not re.fullmatch(r"[0-9]|1[0-3]", wid) or il not in ("ultra-short", "short", "medium", "long")
            or (wid == "0" and il == "ultra-short")):
        return None, "invalid waveform or interleaver"
    start, end = _num(msg.get("stream_start_s")), _num(msg.get("stream_end_s"))
    if start is None or end is None or not 0 <= start < end < float("inf"):
        return None, "invalid stream interval"
    text = msg.get("text", "")
    if re.search(r"[^\x20-\x7e]|\\(?!x[0-9a-fA-F]{2})", text):
        return None, "invalid payload escape"
    data = unescape_110d(text)
    if not data or len(data) != _num(msg.get("bytes"), int):
        return None, "empty payload or byte count mismatch"
    return data, None


def write_bytes_private(path, data):
    """data to path (mode 600): a temporary file beside it, fsynced, then renamed into place."""
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---- commands ----------------------------------------------------------------------------------

# ---- the core's tuner_channel (core ask C) -------------------------------------------------------
DESIGNATOR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
CORE_TIMEOUT_S = 40.0  # the core forwards to the tuner daemon, which may take 30 s (ldg-tuner 5.6)


TUNER_HZ = (1_800_000, 54_000_000)  # the tuner daemon's tuner_channel range (docs/ldg-tuner.md 5.3)
TUNER_PROTOCOL = "ldg-tuner/1"


def tuner_socket_path(conf):
    """The tuner daemon's socket: tuner-socket, else the daemon's own default (docs/ldg-tuner.md 5.1),
    $XDG_RUNTIME_DIR/ldg-tuner/control.sock; "" with neither."""
    if conf.get("tuner-socket"):
        return conf["tuner-socket"]
    run = os.environ.get("XDG_RUNTIME_DIR")
    return os.path.join(run, "ldg-tuner", "control.sock") if run else ""


def tuner_daemon_channel(path, args, timeout=CORE_TIMEOUT_S):
    """{"cmd": "tuner_channel", "args": {freq_hz, ant_rx, ant_tx}} to the tuner daemon on its socket,
    one JSON line each way (docs/ldg-tuner.md section 5). (ok, code): code is the daemon's refusal
    code, or why it could not be asked. Never raises; the frequency is never in a code."""
    want = {"freq_hz", "ant_rx", "ant_tx"}
    if (not isinstance(args, dict) or set(args) != want
            or any(not isinstance(args[k], int) or isinstance(args[k], bool) for k in want)
            or not TUNER_HZ[0] <= args["freq_hz"] <= TUNER_HZ[1] or args["ant_rx"] not in (1, 2)
            or args["ant_tx"] not in (1, 2)):
        return False, "bad-channel"
    ok, code, _, _ = tuner_request(path, "tuner_channel", args, timeout)
    return ok, code


def tuner_request(path, cmd, args=None, timeout=CORE_TIMEOUT_S):
    """One command to the tuner daemon on its socket (docs/ldg-tuner.md section 5): (ok, code, reason,
    reply). code is the daemon's refusal code, or why it could not be asked; reason is the daemon's own
    sentence, or ""; reply is the daemon's reply, or None. Never raises."""
    if not path:
        return False, "no-tuner-socket", "", None
    req = {"id": 1, "cmd": cmd, **({"args": args} if args is not None else {})}
    line = json.dumps(req, separators=(",", ":")).encode() + b"\n"
    buf = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(path)
            s.sendall(line)
            while b"\n" not in buf and len(buf) < 1 << 20:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except (FileNotFoundError, ConnectionRefusedError):
        return False, "tuner-down", "", None
    except socket.timeout:
        return False, "tuner-timeout", "", None
    except (OSError, ValueError):
        return False, "tuner-unreachable", "", None
    try:
        r = json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        return False, "tuner-bad-reply", "", None
    if not isinstance(r, dict) or r.get("protocol") != TUNER_PROTOCOL:
        return False, "tuner-bad-reply", "", None
    if r.get("ok") is True:
        return True, None, "", r
    err = r.get("error") if isinstance(r.get("error"), dict) else {}
    code, reason = err.get("code"), err.get("reason")
    code = (str(code) if isinstance(code, str) and DESIGNATOR_RE.fullmatch(code) else "refused")[:40]
    return False, code, " ".join(reason.split())[:200] if isinstance(reason, str) else "", r


class TunerKey:
    """The tuner's part of one key (docs/ldg-tuner.md 5.7; docs/station-controller.md, "The tuner"):
    tuner_pre_tx before it, tuner_post_tx after it, one key at a time under the Runner's tuner_lock.
    It runs in the thread that orders the key, never in the loop. With no tuner fitted (no socket
    there) it does nothing. before() gives None to key, else why nothing may key; after() is called on
    every way out. bench: the bench step keys on the port the channel receives on, so neither command
    is sent for it, and it is refused only while an earlier return to that port is still owed."""

    def __init__(self, runner, service, channel, bench=False):
        self.r, self.service, self.channel, self.bench = runner, service, channel, bench
        self.path = tuner_socket_path(runner.conf)
        self.fitted = bool(self.path) and os.path.exists(self.path)
        self.locked = self.switched = False

    def refused(self, cmd, code, reason):
        self.r.log("tuner-pre-tx", ok=False, cmd=cmd, why_code=code, **({"why": reason} if reason else {}))
        return (f"the tuner did not confirm the transmit antenna ({cmd}: {code}"
                f"{': ' + reason if reason else ''}): not keyed")

    def stopped(self):
        """Why nothing may key once the controller is stopping (a tuner fitted), else None."""
        return TUNER_STOPPED if self.fitted and getattr(self.r, "stop", False) else None

    def before(self):
        if not self.fitted:
            return None
        t0 = time.monotonic()
        try:
            row = self.r.channel_of(self.service, self.channel)[0]
            if row is not None and row.get("other_port"):  # a row of the fallback table: the tuner is not asked
                self.r.log("tuner-pre-tx", ok=False, why_code="port-not-in-table", why=TUNER_NO_PORT)
                return TUNER_NO_PORT
            if not self.r.tuner_lock.acquire(timeout=TUNER_LOCK_S):
                return self.refused("tuner_pre_tx", "busy", "an earlier key's tuner sequence has not ended")
            self.locked = True
            why = self.stopped()
            if why is None:
                why = self.bench_check() if self.bench else self.select()
            why = why or self.stopped()
        except Exception as e:  # noqa: BLE001  anything unexpected: the port is unknown
            return self.refused("tuner_pre_tx", "internal", type(e).__name__)
        if why is None and not self.bench:
            self.r.log("tuner-pre-tx", ok=True, ms=round((time.monotonic() - t0) * 1000.0, 1))
        return why

    def bench_check(self):
        if self.r.tuner_owed is None or self.r.tuner_return(self.path, tries=1):
            return None
        return self.refused("tuner_post_tx", self.r.tuner_owed["why_code"], TUNER_RX_ON_TX)

    def want(self):
        """The key's channel as tuner_channel takes it, from the table in force. Raises Refused for a
        channel the table does not give. With tuner-via-core it is not sent: tuner_pre_tx's answer is
        checked against it."""
        row, why = self.r.channel_of(self.service, self.channel)
        if row is None:
            raise Refused(why)
        hz = int(round(row["dial_hz"]))
        ant_rx, ant_tx = self.r.tuner_ports({"designator": self.channel, "service": self.service, "hz": hz})
        return {"freq_hz": hz, "ant_rx": ant_rx, "ant_tx": ant_tx}

    def tell(self, want):
        ok, code, reason, _ = tuner_request(self.path, "tuner_channel", want, TUNER_PRE_TIMEOUT_S)
        self.r.tuner_told = want if ok else None
        return None if ok else self.refused("tuner_channel", code, reason)

    def select(self):
        try:
            want = self.want()
        except Refused as e:
            return self.refused("tuner_channel", "no-channel", str(e))
        # The daemon switches to the port of the channel it was last told: tell it again unless it
        # accepted this one. With tuner-via-core the core tells it, and nothing is sent from here.
        direct = self.r.conf.get("tuner-via-core") != "yes"
        if direct and self.r.tuner_told != want:
            why = self.tell(want) or self.stopped()
            if why:
                return why
        ok, code, reason, rep = tuner_request(self.path, "tuner_pre_tx", None, TUNER_PRE_TIMEOUT_S)
        if code == "refused-no-channel" and direct:  # the daemon was restarted
            why = self.tell(want) or self.stopped()
            if why:
                return why
            ok, code, reason, rep = tuner_request(self.path, "tuner_pre_tx", None, TUNER_PRE_TIMEOUT_S)
        # A refused recall can leave the port switched, and a late answer can follow a switch.
        self.switched = code not in ("tuner-down", "no-tuner-socket")
        if not ok:
            return self.refused("tuner_pre_tx", code, reason)
        result = rep.get("result") if isinstance(rep.get("result"), dict) else {}
        if result.get("antenna") != want["ant_tx"]:
            return self.refused("tuner_pre_tx", "wrong-antenna", "the tuner answered another port than the channel's")
        return None

    def ordering(self, claim, ident=None):
        """The order goes to the PTT owner now: our own air time and the ALC's PTT proof count from here."""
        if not self.fitted:
            return
        c = next((c for c in list(self.r.claims.values()) if c["claim"] == claim), None)
        if c is not None and "key_at" in c:
            c["key_at"] = self.r.key_state()["now"][c["radio"]] = time.time()
        if ident is not None and self.r.alc.active == ident:
            self.r.alc.start = time.monotonic()

    def after(self):
        if not self.locked:
            return
        try:
            if self.switched:
                self.r.tuner_return(self.path)
        except Exception as e:  # noqa: BLE001
            self.r.tuner_owe("internal")
            self.r.log("tuner-post-tx", ok=False, error=type(e).__name__, why=TUNER_RX_ON_TX)
        finally:
            self.locked = False
            self.r.tuner_lock.release()


def unit_node_max_tx(conf):
    """On a radio head the node's s5066-max-tx-ms is at most UNIT_NODE_MAX_TX_MS; a smaller value set stays."""
    try:
        value = int(conf.get("s5066-max-tx-ms") or 0)
    except ValueError:
        value = 0
    if not 0 < value <= UNIT_NODE_MAX_TX_MS:
        conf["s5066-max-tx-ms"] = str(UNIT_NODE_MAX_TX_MS)


def unit_cut_why(frame):
    """The refusal of a radio head's frame that has a cut ordered, for the gates that run again after the tuner's
    waits: the cut removed the go file, and another gate may have another reason by now, or none. Else None. The
    cause alone: the core and the node put "not keyed" in front."""
    return frame.cause if frame is not None and frame.ordered.is_set() else None


def unit_tuner(runner, service, channel, claim, dry, again=None):
    """(the tuner's part of a radio head's key, its refusal). A dry run keys nothing and asks nothing.
    No gale-key checks a radio head's key, so with a tuner fitted `again` makes the path's own gates
    once more after the tuner's waits, just before the order."""
    if dry:
        return None, None
    tuner = TunerKey(runner, service, channel)
    why = tuner.before()
    if why is None and tuner.fitted:
        try:
            why = again() if again is not None else None
        except Exception as e:  # noqa: BLE001
            why = f"the gates could not be checked again ({type(e).__name__}): not keyed"
        why = why or tuner.stopped()
        if why:
            runner.log("tuner-key-refused", ok=False, why=why[:200])
    if why is None:
        tuner.ordering(claim)
    return tuner, why


def key_refused(why):
    """A key refused before it reached gale-key, in gale-key's reply shape."""
    return {"ok": False, "exit": EXIT_REFUSED, "keyed": False, "reason": why}


def core_tuner_channel(port, name, timeout=CORE_TIMEOUT_S, *, log_fields=None):
    """{"cmd": "tuner_channel", "channel": NAME} to the core on 127.0.0.1:PORT, one JSON line each
    way (phoenix_nest_mars src/appliance-core/docs/api.md, "Tuner", at 18d33ed). (ok, code): code is
    the core's refusal code, or why the core could not be asked. When supplied, log_fields
    receives any refusal text. Never raises."""
    if not isinstance(name, str) or not DESIGNATOR_RE.fullmatch(name):
        return False, "bad-designator"
    line = json.dumps({"cmd": "tuner_channel", "channel": name}, separators=(",", ":")).encode() + b"\n"
    buf = b""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(line)
            while b"\n" not in buf and len(buf) < 1 << 20:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except ConnectionRefusedError:
        return False, "core-down"
    except (OSError, ValueError):
        return False, "core-unreachable"
    try:
        r = json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        return False, "core-bad-reply"
    if not isinstance(r, dict):
        return False, "core-bad-reply"
    if r.get("ok") is True:
        return True, None
    err = r.get("error")
    code = r.get("code") or (err.get("code") if isinstance(err, dict) else None)
    if log_fields is not None:
        why = r.get("why") or (err.get("why") or err.get("message") if isinstance(err, dict) else err)
        if isinstance(why, str) and why:
            log_fields["why"] = why
    return False, str(code or "refused")[:40]


# ---- preflight: the safety checks before a start -------------------------------------------------

def udevadm_bin():
    return (os.environ.get("GALE_RX_UDEVADM") if FAKES else None) or shutil.which("udevadm") or "udevadm"


def scu17_ttys(serial):
    """{interface: [tty, ...]} for every USB tty sysfs shows as the SCU-17 (10c4:ea70) with this
    serial number. Reads sysfs only."""
    out = {}
    root = os.path.join(sysfs_root(), "class", "tty")
    try:
        names = sorted(n for n in os.listdir(root) if re.fullmatch(r"ttyUSB[0-9]+", n))
    except OSError:
        names = []
    for n in names:
        ident = usb_identity(n, sysfs_root())
        if ident and ident[:2] == SCU17_USB and ident[3] == serial:
            out.setdefault(ident[2], []).append(n)
    return out


def modemmanager_state():
    """systemctl is-enabled ModemManager.service: "masked", "absent" (not installed) or what it says."""
    try:
        p = subprocess.run([systemd_bin("systemctl") or "systemctl", "is-enabled", "ModemManager.service"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    st = p.stdout.strip()
    if st in ("masked", "masked-runtime"):
        return "masked"
    if not st and "No such file" in p.stderr or st == "not-found":
        return "absent"
    return st or "unknown"


def mm_ignored(tty):
    """True when udev marks this tty ID_MM_DEVICE_IGNORE=1 (tools/udev/99-greybeard-scu17.rules)."""
    try:
        p = subprocess.run([udevadm_bin(), "info", "-q", "property", "-n", os.path.join(dev_dir(), tty)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and "ID_MM_DEVICE_IGNORE=1" in p.stdout.split()


PTT_GROUP = "gale-ptt"  # /dev/scu17-ptt's group (gale-key's ports rule): never gale-rx's
# The CODEC is root:scu17-audio 0660 with no ACL (tools/udev/71-greybeard-scu17-audio.rules), and
# every session's WirePlumber disables it (tools/wireplumber/51-greybeard-scu17-off.lua, installed
# system-wide by scripts/install_rx_root_gangleri.sh). Alex, 2026-11-26: the default audio route to
# it was a design flaw. A process of a seat or session holding a CODEC node fails the preflight.
AUDIO_GROUP = "scu17-audio"
WP_SYSTEM_RULE = "/etc/wireplumber/main.lua.d/51-greybeard-scu17-off.lua"
SESSION_AUDIO = ("wireplumber", "pipewire", "pipewire-pulse", "pulseaudio", "chromium", "chrome", "firefox")


def audio_proc():
    """The tree holding asound/ for the audio setup: /proc; under --test-fakes the one above the test's GALE_RX_ASOUND."""
    fake = os.environ.get("GALE_RX_ASOUND") if FAKES else None
    return os.path.dirname(fake.rstrip("/")) if fake else "/proc"


def proc_root():
    return (os.environ.get("GALE_RX_PROC") if FAKES else None) or "/proc"


def core_cgroup_retry_s():
    """CORE_CGROUP_RETRY_S; under --test-fakes, GALE_RX_TEST_CORE_CGROUP_RETRY_S may shorten it."""
    return float((os.environ.get("GALE_RX_TEST_CORE_CGROUP_RETRY_S") if FAKES else None) or CORE_CGROUP_RETRY_S)


def codec_nodes(card):
    """The /dev/snd nodes of ALSA card `card` (by id): controlCN, pcmCND*, hwCND*. [] when the card
    is not there. The index is read from /proc/asound/<id> and never reported."""
    m = re.fullmatch(r"card([0-9]+)", os.path.basename(os.path.realpath(os.path.join(asound_dir(), card))))
    if not m:
        return []
    n, d = m.group(1), os.path.join(dev_dir(), "snd")
    try:
        names = os.listdir(d)
    except OSError:
        return []
    pat = re.compile(rf"^(controlC{n}|pcmC{n}D[0-9]+[cp]|hwC{n}D[0-9]+)$")
    return sorted(os.path.join(d, x) for x in names if pat.match(x))


def has_acl(path):
    """True when the node carries an extended ACL (an entry beyond owner, group and other)."""
    try:
        raw = os.getxattr(path, "system.posix_acl_access")
    except OSError:
        return False
    # posix_acl xattr: 4-byte header, then 8-byte entries; owner, group, other alone make 3.
    return (len(raw) - 4) // 8 > 3


def codec_holders(nodes):
    """(names of processes holding a node, count of processes whose fds could not be read). Reads
    /proc/PID/fd links only; another user's are unreadable without root, and the node permissions
    (codec_sessions) cover those."""
    want = {os.path.realpath(x) for x in nodes}
    held, hidden = [], 0
    root = proc_root()
    try:
        pids = [x for x in os.listdir(root) if x.isdigit()]
    except OSError:
        return held, hidden
    for pid in pids:
        fdd = os.path.join(root, pid, "fd")
        try:
            fds = os.listdir(fdd)
        except OSError:
            hidden += 1
            continue
        for fd in fds:
            try:
                target = os.path.realpath(os.path.join(fdd, fd))
            except OSError:
                continue
            if target in want:
                held.append((_read1(os.path.join(root, pid, "comm")) or "?").strip())
                break
    return held, hidden


def codec_sessions(conf):
    """"ok: ..." when no seat or session can reach the CODEC; "REFUSED: ..." otherwise. Never names a
    node or a card index."""
    import grp
    nodes = codec_nodes(conf.get("audio-card", ""))
    if not nodes:
        return f"REFUSED: no nodes for card {conf.get('audio-card', '')}"
    group = (os.environ.get("GALE_RX_TEST_AUDIO_GROUP") if FAKES else None) or AUDIO_GROUP
    root_uid = int((os.environ.get("GALE_RX_TEST_ROOT_UID") if FAKES else None) or 0)
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        return f"REFUSED: no group {group} (scripts/install_rx_root_gangleri.sh makes it)"
    for x in nodes:
        st = os.stat(x)
        if st.st_uid != root_uid or st.st_gid != gid or stat.S_IMODE(st.st_mode) != 0o660:
            return (f"REFUSED: a CODEC node is not root:{group} 0660 (71-greybeard-scu17-audio.rules takes effect at "
                    "the next plug-in of the SCU-17)")
        if has_acl(x):
            return "REFUSED: a CODEC node carries an ACL (a seat's uaccess): a session can open it"
    rule = (os.environ.get("GALE_RX_TEST_WP_RULE") if FAKES else None) or WP_SYSTEM_RULE
    try:
        with open(rule, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return "REFUSED: the system-wide WirePlumber rule that disables the CODEC is not installed"
    if '["device.disabled"] = true' not in text or "0x29b3" not in text:
        return "REFUSED: the system-wide WirePlumber rule does not disable the CODEC"
    held, hidden = codec_holders(nodes)
    bad = sorted({h for h in held if h in SESSION_AUDIO})
    if bad:
        return f"REFUSED: a session process holds the CODEC ({', '.join(bad)})"
    return (f"ok: root:{group} 0660, no ACL, WirePlumber disables it, no session process holds it"
            + (f" ({hidden} processes not readable: the node permissions cover them)" if hidden else ""))


def capture_node_check(card):
    """"ok: ..." when the capture node of ALSA card `card` (by id) is readable by this process;
    "REFUSED: ..." otherwise. The card's index is read from /proc/asound/<id> and never reported."""
    try:
        check_card(card)
    except Refused as e:
        return f"REFUSED: {e}"
    m = re.fullmatch(r"card([0-9]+)", os.path.basename(os.path.realpath(os.path.join(asound_dir(), card))))
    if not m:
        return f"REFUSED: /proc/asound/{card} does not name a card"
    node = os.path.join(dev_dir(), "snd", f"pcmC{m.group(1)}D0c")
    if not os.path.exists(node):
        return f"REFUSED: card {card} has no capture device 0"
    if not os.access(node, os.R_OK):
        return f"REFUSED: card {card}'s capture device is not readable by this process (its group?)"
    return f"ok: card {card} capture readable"


def unit_row(conf):
    """The radio table's transmitter row when it is a radio head (driver draws-unit), else None,
    also when the table is refused (the run says why). Reads the table; opens no device."""
    try:
        radios = load_radio_table(conf["radio-table"], os.getuid() if FAKES else 0)
    except Refused:
        return None
    name = cat_radio_of(radios)
    return radios[name] if name and radios[name]["driver"] == UNIT_DRIVER else None


def cat_port_row(conf):
    """The radio table's row of the CAT radio when it names its cat_port, else None (also when the table is
    refused: then the checks by the pinned serial stay). Such a radio is opened by that link (open_row_cat), and
    needs no scu17-serial: its adapter need not have a serial number. Reads the table; opens no device."""
    try:
        radios = load_radio_table(conf["radio-table"], os.getuid() if FAKES else 0)
    except Refused:
        return None
    name = cat_radio_of(radios)
    return radios[name] if name and radios[name].get("cat_port") else None


def unit_preflight(conf):
    """The preflight for a radio head, the 857Draws unit: (ok, {check: result}). Opens nothing and
    contacts nothing. There is no SCU-17, no CAT port and no PTT line on this host: the Pi writes
    CAT and keys, behind its own guards.
      groups    this process holds no gale-ptt group, as for any controller;
      audio     the capture node of audio-card (the unit's loopback, Draws857) is readable;
      unit      the unit's settings file is readable and sets DRAWS_PI_HOST, draws-send is
                executable, and ssh and bash are found;
      dry_run   draws-dry-run is yes or no."""
    res, ok = {}, True
    import grp
    try:
        ptt_gid = grp.getgrnam(PTT_GROUP).gr_gid
    except KeyError:
        ptt_gid = None
    if ptt_gid is not None and (ptt_gid in os.getgroups() or ptt_gid in (os.getgid(), os.getegid())):
        ok, res["groups"] = False, f"REFUSED: this process holds the {PTT_GROUP} group; gale-rx's unit must not"
    else:
        res["groups"] = f"ok: no {PTT_GROUP} group"
    res["audio"] = capture_node_check(conf.get("audio-card", ""))
    ok = ok and res["audio"].startswith("ok")
    env = os.path.expanduser(conf.get("draws-upstream-env") or "")
    send = os.path.expanduser(conf.get("draws-send") or "")
    try:
        names = radio_head.read_env_names(env)
        if "DRAWS_PI_HOST" not in names:
            raise Refused("the unit's settings file sets no DRAWS_PI_HOST")
        if not (os.path.isfile(send) and os.access(send, os.X_OK)):
            raise Refused("draws-send is not an executable file")
        missing = [b for b in ("ssh", "bash") if shutil.which(b) is None]
        if missing:
            raise Refused(f"{' and '.join(missing)} not found")
        res["unit"] = "ok: the unit's settings file names the Pi, draws-send is here"
    except (OSError, Refused) as e:
        ok, res["unit"] = False, f"REFUSED: {e if isinstance(e, Refused) else 'the unit settings file cannot be read'}"
    if conf.get("draws-dry-run", "no") in ("yes", "no"):
        res["dry_run"] = f"ok: {conf.get('draws-dry-run', 'no')}"
    else:
        ok, res["dry_run"] = False, "REFUSED: draws-dry-run must be yes or no"
    try:
        check_ssh_hold(conf)
        if conf.get("draws-ssh-hold", "no") == "yes":
            if not os.access(radio_head.HELD_SSH, os.X_OK):
                raise Refused("tools/draws_ssh_held is not executable")
            res["ssh_hold"] = "ok: yes, every order rides one held-open connection"
        else:
            res["ssh_hold"] = "ok: no, every order opens its own ssh session"
    except Refused as e:
        ok, res["ssh_hold"] = False, f"REFUSED: {e}"
    return ok, res


def preflight(conf):
    """The checks a start needs, with the radio on a live antenna: (ok, {check: result}). Opens
    nothing and names no device number in its results.
      modemmanager  ModemManager is masked or not installed, or udev tells it to ignore every
                    SCU-17 tty (a probe opens a port, and opening interface 01 can key the radio);
      ptt           no SCU-17 interface 01 tty, and not /dev/scu17-ptt, is openable by this user
                    (read or write, by mode, group or ACL: os.access);
      groups        this process holds no gale-ptt group (PTT_GROUP): gale-key's unit takes it,
                    gale-rx's never does;
      audio         the capture node of the card named audio-card is readable (through the unit's
                    scu17-audio group on Gangleri);
      codec_sessions  no seat or session can reach the CODEC: its nodes root:scu17-audio 0660 with
                    no ACL, the system-wide WirePlumber rule disabling it installed, and no session
                    process this user can see (SESSION_AUDIO) holding a node;
      cat_port      the CAT port gale-rx would open passes check_cat_port: interface 00 by sysfs,
                    the pinned serial, never interface 01;
      pyserial      the native backend's pyserial imports.
    For a radio whose table row names its cat_port, scu17-serial is not needed: cat_port passes
    check_row_cat_port, and ptt and modemmanager look at the row's cat_port and ptt_port (and at an SCU-17 with the
    pinned serial, when one is set).
    For a radio head (the radio table's transmitter has driver draws-unit): unit_preflight.
    With radio = none there is nothing to check."""
    try:
        if no_radio(conf):
            return True, {"radio": f"ok: {NO_RADIO_WHY}: nothing is opened"}
    except Refused as e:
        return False, {"radio": f"REFUSED: {e}"}
    if unit_row(conf) is not None:
        return unit_preflight(conf)
    res, ok = {}, True
    serial = conf.get("scu17-serial", "")
    row = cat_port_row(conf)
    if row is None:
        try:
            check_serial(serial)
            ttys = scu17_ttys(serial)
        except Refused as e:
            return False, {"scu17": f"REFUSED: {e}"}
        if not ttys.get(CAT_INTERFACE) or not ttys.get("01"):
            return False, {"scu17": "REFUSED: the SCU-17 with the pinned serial is not plugged in (both ports)"}
        mine, what = [t for ts in ttys.values() for t in ts], "SCU-17"
        row_ptt = []
    else:
        ttys = scu17_ttys(serial) if serial else {}
        ports = [row[k] for k in ("cat_port", "ptt_port") if row.get(k)]
        if not all(os.path.exists(p) for p in ports):
            return False, {"ports": "REFUSED: a port that the radio table names is not plugged in"}
        mine = [os.path.basename(os.path.realpath(p)) for p in ports] + [t for ts in ttys.values() for t in ts]
        what, row_ptt = "radio's ports", ports[1:]
    mm = modemmanager_state()
    if mm in ("masked", "absent"):
        res["modemmanager"] = f"ok: {mm}"
    elif all(mm_ignored(t) for t in mine):
        res["modemmanager"] = f"ok: {mm}, every {'SCU-17 tty' if row is None else 'radio tty'} ID_MM_DEVICE_IGNORE=1"
    else:
        ok, res["modemmanager"] = False, f"REFUSED: ModemManager is {mm} and does not ignore the {what}"
    ptt = row_ptt + [os.path.join(dev_dir(), t) for t in ttys.get("01", [])]
    if os.path.lexists(os.path.join(dev_dir(), UDEV_PTT)):
        ptt.append(os.path.join(dev_dir(), UDEV_PTT))
    openable = [p for p in ptt if os.access(p, os.R_OK) or os.access(p, os.W_OK)]
    if openable and row is not None:
        ok, res["ptt"] = False, f"REFUSED: this user can open the PTT port ({len(openable)} name(s))"
    elif openable:
        ok, res["ptt"] = False, (f"REFUSED: this user can open the SCU-17's interface 01 ({len(openable)} "
                                 f"name(s)); /dev/{UDEV_PTT} must be a group or mode this user is not in")
    else:
        res["ptt"] = f"ok: {'interface 01' if row is None else 'the PTT port'} not openable by this user"
    try:
        if row is not None:
            check_row_cat_port(row["cat_port"])
            res["cat_port"] = "ok: the radio table's cat_port"
        else:
            port = conf.get("cat-port") or find_cat_port(serial)
            try:
                check_cat_port(port, serial)
            except Refused as e:
                if not (FAKES and str(e).startswith("--test-fakes")):  # under the fakes: identity passed
                    raise
            res["cat_port"] = "ok: interface 00, serial pinned (sysfs identity ok)"
    except Refused as e:
        ok, res["cat_port"] = False, f"REFUSED: {e}"
    import grp
    try:
        ptt_gid = grp.getgrnam(PTT_GROUP).gr_gid
    except KeyError:
        ptt_gid = None
    if ptt_gid is not None and (ptt_gid in os.getgroups() or ptt_gid in (os.getgid(), os.getegid())):
        ok, res["groups"] = False, f"REFUSED: this process holds the {PTT_GROUP} group; gale-rx's unit must not"
    else:
        res["groups"] = f"ok: no {PTT_GROUP} group"
    res["audio"] = capture_node_check(conf.get("audio-card", ""))
    ok = ok and res["audio"].startswith("ok")
    res["codec_sessions"] = codec_sessions(conf)
    ok = ok and res["codec_sessions"].startswith("ok")
    if conf.get("cat-backend", "native") == "native":
        try:
            import serial as _pyserial  # noqa: F401
            res["pyserial"] = "ok"
        except ImportError:
            ok, res["pyserial"] = False, "REFUSED: pyserial is not installed (python3-serial)"
    return ok, res


def cmd_check(pdir, conf):
    """Opens nothing. Prints one JSON line with no frequency."""
    out = {"private": pdir}
    try:
        if no_radio(conf):
            print(json.dumps(dict(out, radio=NO_RADIO_WHY)))
            return EXIT_OK
    except Refused as e:
        print(json.dumps(dict(out, radio=f"REFUSED: {e}")))
        return EXIT_REFUSED
    head = unit_row(conf)
    if head is not None:
        ok_u, res_u = unit_preflight(conf)
        out["cat_port"] = (f"none: radio {head['radio']} is a radio head (driver {UNIT_DRIVER}); the Pi writes CAT"
                           if ok_u or not res_u["unit"].startswith("REFUSED") else res_u["unit"])
        out["unit"] = res_u["unit"]
    else:
        try:
            check_baud(conf)
            row = cat_port_row(conf)
            if row is not None:
                check_row_cat_port(row["cat_port"])
                out["cat_port"] = "the radio table's cat_port"
            else:
                serial = check_serial(conf["scu17-serial"])
                port = conf["cat-port"] or find_cat_port(serial)
                check_cat_port(port, serial)
                out["cat_port"] = "SCU-17 interface 00, serial pinned (sysfs identity ok)"
        except Refused as e:
            out["cat_port"] = f"REFUSED: {e}"
    try:
        out["cat_backend"] = check_backend(conf)
    except Refused as e:
        out["cat_backend"] = f"REFUSED: {e}"
    try:
        out["audio"] = check_card(conf["audio-card"])
    except Refused as e:
        out["audio"] = f"REFUSED: {e}"
    try:
        s = load_schedule(pdir)
        nets = sum(1 for x in s.slots if s.plans.get(x.plan))
        out["schedule"] = {"slots": len(s.slots), "net_slots": nets, "plans": len(s.plans), "sha": s.sha}
        out["schedule"]["net_slots_parked_08"] = unsettable_net_slots(s)
    except (OSError, ValueError) as e:
        out["schedule"] = f"not loaded: {e if isinstance(e, ParseError) else type(e).__name__}"
    try:
        park = read_park(pdir)
        out["park"] = park[2] if park else "not read yet: read by CAT 03 at first start"
        if park:
            out["park_settable"] = settable(park[0], DEFAULT_MODE) is None
    except ParseError as e:
        out["park"] = f"REFUSED: {e}"
    out["decoders"] = {b: os.access(bin_path(conf, b), os.X_OK) for b in ("m110a_rx", "m110d_rx", "ale-rx", "appc_rx")}
    out["modem_commit"] = conf.get("modem-commit") or "baseline pin"
    host = conf.get("host-conf") or radio_mode.HOST_CONF
    uid = os.getuid() if FAKES else 0
    # The table of record is what the controller counts when its directory is there (load_tables);
    # the retired channel-plan fallback only when it is not. Say which one was counted.
    cdir = conf.get("channels-dir") or "/etc/greybeard-ale/channels"
    if channels is not None and os.path.isdir(cdir):
        record = channels.load_all(cdir, owner_uid=uid)
        chans = {lab: [dict(r, mode=DEFAULT_MODE if r["mode"] == "USB" else None) for r in rs]
                 for lab, rs in channels.by_label(record).items()}
        counted = "channel table of record"
    else:
        plan_path = radio_mode.host_channel_plan(host)
        chans = radio_mode.read_channel_table(plan_path) if plan_path else {}
        counted = "retired channel-plan fallback" if plan_path else "none: no table of record, no channel-plan"
    tables = services.load_all(conf.get("services-dir") or None, owner_uid=uid, caller="gale-rx",
                               quiet=True) if services else {}
    rows = [r for rs in chans.values() for r in rs]
    out["radio_mode"] = {"mode": DEFAULT_MODE, "channel_table_rows": len(rows), "channel_table_counted": counted,
                         "usb_rows_with_a_table": sum(1 for r in rows if r["mode"] == DEFAULT_MODE
                                                      and r["service"] in tables)}
    out["services"] = {"loaded": sorted(tables), "refused": [f for f, _ in services.refused()]} if services \
        else "REFUSED: tools/services.py is not installed"
    try:
        radios = load_radio_table(conf["radio-table"], uid)
        cat = cat_radio_of(radios)
        out["radio_table"] = {"radios": sorted(radios), "cat_radio": cat,
                              "drivers": {n: {"file": r["driver_file"], "family": r["spec"]["family"],
                                              "tested": r["spec"]["tested"]}
                                          for n, r in sorted(radios.items()) if r["driver_file"]}}
        heads = sorted(n for n, r in radios.items() if r["driver"] == UNIT_DRIVER)
        if heads:
            out["radio_table"]["radio_heads"] = heads
    except Refused as e:
        out["radio_table"] = f"REFUSED: {e}"
    try:
        check_decode_limits(conf)
        why, detail = defer_reason(conf)
        out["decode_limits"] = {"cpu_quota": conf.get("decode-cpu-quota") or "none",
                                "defer_load": conf.get("defer-load") or "off",
                                "defer_lag_s": conf.get("defer-lag-s") or "off",
                                "deferred_now": why or "no", **detail}
    except Refused as e:
        out["decode_limits"] = f"REFUSED: {e}"
    try:
        check_store_conf(pdir, conf)
        st = probe_store(conf)
        out["store"] = {"terminal": terminal_of(conf), "usable": st["ok"], **({"why": st["why"]} if "why" in st else {}),
                        "events": "off" if conf.get("events", "yes") != "yes" or rx_events is None else "on"}
    except Refused as e:
        out["store"] = f"REFUSED: {e}"
    try:
        out["free_gb"] = round(free_gb(pdir), 1)
    except OSError:
        pass
    print(json.dumps(out))
    ok = (out["cat_port"].startswith("SCU-17") or (head is not None and out["unit"].startswith("ok"))) \
        and str(out["audio"]).startswith("hw:") and out["cat_backend"] in BACKENDS
    return EXIT_OK if ok else EXIT_REFUSED


def cmd_now(pdir, clock):
    try:
        park = read_park(pdir)
        s = load_schedule(pdir)
    except (OSError, ValueError) as e:
        print(json.dumps({"kind": "park", "why": str(e) if isinstance(e, ParseError) else "no schedule copy"}))
        return EXIT_OK
    t = s.target(clock.now(), park)
    print(json.dumps({k: t.get(k) for k in ("kind", "slot", "plan", "index", "rule", "mode", "why")}))
    return EXIT_OK


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="gale-rx", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--private", help="private store (default ~/.local/share/greybeard-ale/private/rx-sched)")
    ap.add_argument("--test-fakes", action="store_true", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check")
    sub.add_parser("tuner-channel", help="tell the core the channel just tuned (run by `run`; the designator on stdin)")
    sub.add_parser("preflight", help="the safety checks before a start; exit 2 when one fails (opens nothing)")
    sub.add_parser("now")
    sub.add_parser("refresh-schedule")
    d = sub.add_parser("decode")
    d.add_argument("--no-ale", action="store_true", help="skip ALE (decode backlog, park recordings)")
    d.add_argument("--recover", action="store_true", help="a recording left open by a stopped gale-rx: closed after")
    d.add_argument("wav")
    sub.add_parser("store-probe", help="print whether the store may be written now, as JSON (run by `run`)")
    ev = sub.add_parser("emit-event", help="write one RX event line (run by `run`)")
    ev.add_argument("--store-usable", choices=("0", "1"), default="0")
    ev.add_argument("--json", required=True)
    f = sub.add_parser("flush-buffer", help="move the buffered recordings to the store (run by `run`)")
    f.add_argument("--keep", action="append", default=[], help="a recording left in the buffer (repeatable)")
    return ap.parse_args(argv)


def main(argv=None):
    global FAKES
    o = parse_args(sys.argv[1:] if argv is None else argv)
    FAKES = bool(o.test_fakes)
    if background_units():
        # System service running as the station user, with that user's manager.
        os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=" + os.environ["XDG_RUNTIME_DIR"] + "/bus"
    if not o.private:
        os.makedirs(PRIVATE_ROOT, mode=0o700, exist_ok=True)
    pdir = private_dir(o.private)
    ensure_private(pdir)
    conf = load_conf(pdir)
    log = Log(os.path.join(pdir, "gale-rx.log"))
    test_store_patch(conf)
    if o.cmd == "emit-event":
        try:
            w = open_events(pdir, conf, log, o.store_usable == "1")
            ok = emit_event(w, log, **{k: v for k, v in json.loads(o.json).items() if v is not None})
            if w is not None:
                w.close()
        except (ValueError, Refused, OSError, TypeError) as e:
            log("rx-event-not-written", error=type(e).__name__)
            return EXIT_FAILED
        return EXIT_OK if ok else EXIT_FAILED
    if o.cmd == "store-probe":
        if FAKES and os.environ.get("GALE_RX_TEST_PROBE_LOG"):  # tests only: count the probes
            with open(os.environ["GALE_RX_TEST_PROBE_LOG"], "a") as f:
                f.write(f"{os.getpid()}\n")
        if FAKES and os.environ.get("GALE_RX_TEST_PROBE_SLEEP"):  # tests only: a store that does not answer,
            signal.signal(signal.SIGTERM, signal.SIG_IGN)  # stuck as a probe in D state is, deaf to TERM
            time.sleep(float(os.environ["GALE_RX_TEST_PROBE_SLEEP"]))
        try:
            print(json.dumps(probe_store(conf)))
        except Refused as e:
            print(json.dumps({"ok": False, "why": str(e)}))
        return EXIT_OK
    if o.cmd == "flush-buffer":
        pipe = os.environ.get("GALE_RX_MOVER_PIPE") == "yes"
        if pipe:
            print(os.getpid(), flush=True)
            if sys.stdin.buffer.read(1) != b"1":
                return EXIT_FAILED
        try:
            terminal_of(conf)
            check_store_conf(pdir, conf)
            recordings_folder(conf)
        except Refused as e:
            log("refused", error=str(e))
            return EXIT_REFUSED
        # One mover per private store: a second one waits for nothing and stops.
        lk = os.open(os.path.join(pdir, "flush.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("buffer-flush-busy")
            return EXIT_REFUSED
        result = flush_buffer(pdir, conf, o.keep, log)
        if pipe:
            print(time.process_time(), flush=True)
        return EXIT_OK if result is not None else EXIT_FAILED
    if o.cmd == "check":
        return cmd_check(pdir, conf)
    if o.cmd == "tuner-channel":
        try:
            order = json.loads(sys.stdin.read(4096))
            name = order.get("channel")
        except (ValueError, AttributeError):
            order, name = {}, None
        if isinstance(order, dict) and isinstance(order.get("tuner"), dict):
            ok, code = tuner_daemon_channel(tuner_socket_path(conf), order["tuner"])
            log("tuner-channel", ok=ok, to="tuner", **({"why_code": code} if code else {}))
            return EXIT_OK if ok else EXIT_FAILED
        if not conf.get("core-port"):
            return EXIT_OK
        fields = {}
        ok, code = core_tuner_channel(conf["core-port"], name, log_fields=fields)
        if code:
            fields["why_code"] = code
        log("tuner-channel", ok=ok, **fields)
        return EXIT_OK if ok else EXIT_FAILED
    if o.cmd == "preflight":
        ok, res = preflight(conf)
        print(json.dumps({"ok": ok, **res}))
        log("preflight", ok=ok, **res)
        return EXIT_OK if ok else EXIT_REFUSED
    if o.cmd == "now":
        return cmd_now(pdir, Clock())
    if o.cmd == "refresh-schedule":
        try:
            changed, summ = refresh_schedule(pdir, conf, log)
        except (CatError, OSError, subprocess.TimeoutExpired) as e:
            log("schedule-refresh", ok=False, error=str(e) if isinstance(e, CatError) else type(e).__name__)
            return EXIT_FAILED
        log("schedule-refresh", ok=True, changed=changed, count=summ["slots"], sha=summ["sha"])
        return EXIT_OK
    if o.cmd == "decode":
        wav = os.path.realpath(o.wav)
        roots = [os.path.realpath(pdir), os.path.realpath(buffer_root(pdir, conf))]
        if not any(wav.startswith(r + os.sep) for r in roots) or not wav.endswith(".flac"):
            print("gale-rx: decode takes a .flac recording in the private store or the buffer", file=sys.stderr)
            return EXIT_REFUSED
        # One decoder per private store, however started: the lock is held until this process ends.
        lk = os.open(os.path.join(pdir, "decode.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("decode-refused-busy", file=os.path.basename(wav))
            return EXIT_REFUSED
        # Which recording this decoder holds, for the mover (decoding_now): it skips only that set.
        marker = os.path.join(pdir, "decoding.json")
        try:
            write_private(marker, json.dumps({"path": wav, "pid": os.getpid()}))
        except OSError:
            pass
        import atexit
        atexit.register(lambda: os.path.exists(marker) and os.unlink(marker))
        # A recording that has gone (archived since it was queued) is skipped with one line, before
        # or during its decode: not a decode-failed, and gale-rx does not queue it again.
        if not os.path.exists(wav):
            log("decode-skip-gone", file=os.path.basename(wav))
            return EXIT_OK
        try:
            check_appc(conf)
        except Refused as e:
            log("refused", error=str(e))
            return EXIT_REFUSED
        try:
            decode(wav, pdir, conf, ale=not o.no_ale, log=log, recover=o.recover)
        except Exception as e:  # noqa: BLE001  (logged by type only: no payload, no frequency)
            if not os.path.exists(wav):
                log("decode-skip-gone", file=os.path.basename(wav))
                return EXIT_OK
            log("decode-failed", file=os.path.basename(wav), error=type(e).__name__)
            side = read_side(wav[:-5])
            if side.get("kind") == "net":
                try:
                    w = open_events(pdir, conf, log, probe_store(conf)["ok"])
                    emit_event(w, log, stream=stream_of(conf, "net", side.get("plan"), side.get("channel_index")),
                               src="live", event="lost", result=_cc.NOT_CHECKED,
                               why=f"decode failed ({type(e).__name__})", ref=recording_ref(os.path.basename(wav)[:-5]))
                    if w is not None:
                        w.close()
                except Exception:  # noqa: BLE001  (an event write never changes the decode's exit)
                    pass
            return EXIT_FAILED
        try:
            failed = (read_results(wav[:-5])[0] or {}).get("m110a", {}).get("checks_failed", 0)
        except (OSError, ValueError, AttributeError):
            failed = None
        log("decode-ok", file=os.path.basename(wav), checks_failed=failed)
        return EXIT_OK
    try:
        # The safety checks first, before any other check reads the port (docs/rx-scheduler.md 5a).
        if conf["s5066-tx-mode"]:
            why = arq_ctl.tx_mode_error(conf["s5066-tx-mode"]) if arq_ctl is not None else "tools/arq_ctl.py is not installed"
            if why:
                raise Refused(f"s5066-tx-mode: {why}")
        none = no_radio(conf)
        if conf["preflight"] not in ("yes", "no"):
            raise Refused("preflight must be yes or no")
        if conf["tuner-via-core"] not in ("yes", "no"):
            raise Refused("tuner-via-core must be yes or no")
        if conf["preflight"] == "yes":
            ok, res = preflight(conf)
            if not ok:
                raise Refused("preflight: " + "; ".join(f"{k} {v}" for k, v in res.items() if "REFUSED" in v))
        check_baud(conf)
        check_appc(conf)
        head = None if none else unit_row(conf)
        row = None if none or head else cat_port_row(conf)
        if row is not None:
            # An adapter that is not there yet is no reason to stop for good: each CAT open checks again.
            if os.path.lexists(row["cat_port"]):
                check_row_cat_port(row["cat_port"])
        else:
            if not none and head is None and not (FAKES and conf["cat-port"].startswith("/dev/pts/")):
                check_serial(conf["scu17-serial"])
            if not none and head is None and conf["cat-port"]:
                check_cat_port(conf["cat-port"], conf["scu17-serial"])
        if conf["draws-dry-run"] not in ("yes", "no"):
            raise Refused("draws-dry-run must be yes or no")
        check_ssh_hold(conf)
        if not none:
            check_card(conf["audio-card"])
        if conf["channels"] not in ("1", "2"):
            raise Refused("channels must be 1 or 2")
        if conf["decode-unit"] != "none" and not UNIT_RE.match(conf["decode-unit"]):
            raise Refused("decode-unit must be a unit name (letters, digits, _ . @ -) or none")
        if conf["mover-unit"] not in ("yes", "no"):
            raise Refused("mover-unit must be yes or no")
        check_backend(conf)
        check_decode_memory(conf)
        check_decode_limits(conf)
        terminal_of(conf)
        check_store_conf(pdir, conf)
        if conf["events"] not in ("yes", "no"):
            raise Refused("events must be yes or no")
        if conf["core-port"] and not (conf["core-port"].isdigit() and 0 < int(conf["core-port"]) < 65536):
            raise Refused("core-port must be empty or a TCP port number")
        check_controller(conf)
    except Refused as e:
        log("refused", error=str(e))
        return EXIT_REFUSED
    if FAKES and os.environ.get("GALE_RX_TEST_WRITE_FAIL_AFTER"):
        _TEST_WRITE_FAIL[0] = int(os.environ["GALE_RX_TEST_WRITE_FAIL_AFTER"])
    try:
        return Runner(pdir, conf, log, Clock()).run()
    except Exception as e:  # noqa: BLE001
        # Logged by type and place only: an exception's message could carry a value.
        tb = e.__traceback__
        while tb.tb_next:
            tb = tb.tb_next
        log("CRASH", error=type(e).__name__, where=f"line {tb.tb_lineno}")
        return EXIT_FAILED


# Pieces step by appc-piece-s minus appc-overlap-s; a smaller step is refused, so a long recording
# is never cut into thousands of runs. Under --test-fakes GALE_RX_TEST_APPC_MIN_STEP_S lowers it, so
# the tests can cut a 20 s recording.
APPC_MIN_STEP_S = 60.0


def check_appc(conf):
    """appc-piece-s and appc-overlap-s: seconds, overlap over 0 and the step (piece minus overlap)
    at least APPC_MIN_STEP_S."""
    import math
    least = APPC_MIN_STEP_S
    if FAKES and os.environ.get("GALE_RX_TEST_APPC_MIN_STEP_S"):
        least = float(os.environ["GALE_RX_TEST_APPC_MIN_STEP_S"])
    try:
        piece, overlap = float(conf["appc-piece-s"]), float(conf["appc-overlap-s"])
    except (KeyError, ValueError):
        piece = overlap = float("nan")
    if not (math.isfinite(piece) and math.isfinite(overlap) and overlap > 0 and piece - overlap >= least):
        raise Refused(f"appc-piece-s and appc-overlap-s must be seconds with appc-overlap-s over 0 and "
                      f"appc-piece-s at least {least:g} s more than appc-overlap-s")


def check_controller(conf):
    """claim-max-s: 1 to 120 s for the initial reservation; send-wait-s: 1 to SEND_WAIT_CAP_S."""
    for key, cap in (("claim-max-s", CLAIM_MAX_CAP_S), ("send-wait-s", SEND_WAIT_CAP_S)):
        try:
            v = float(conf[key])
        except (KeyError, ValueError):
            v = float("nan")
        if not 1 <= v <= cap:
            raise Refused(f"{key} must be seconds, 1 to {cap}")


def check_baud(conf):
    if conf["cat-baud"] != str(BAUD):
        raise Refused("cat-baud must be 4800 (menu 019's default; any other rate is refused)")


if __name__ == "__main__":
    sys.exit(main())
