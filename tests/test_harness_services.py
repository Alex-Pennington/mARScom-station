#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The harness of roadmap #18 stage 2, "All": traffic for every service end to end, the trim
included, on one host, with no radio (docs/services.md, "The harness").

  python3 -I -m unittest discover -s tests -p test_harness_services.py -v

Every service the station works is data. The harness installs each one from its files and names
none in code:

  - the public tables, channel tables and scan plans of the repo (plans/services, plans/channels,
    plans/<service>/);
  - the harness's own data fill, tests/fixtures/harness/: a third service (a table, its channels,
    its scan plan, its book and its call) and a made-up MARS table with made-up channels. Adding a
    service to the harness is adding its files there.

What is real: appliance-core (the message core), tools/gale_rx.py (the station controller),
tools/gale_key.py (the PTT gate), tools/gale_tx.py with its m110a_tx_file backend, each in a
transient unit of this user's systemd manager, as tests/test_rehearse_sis.py runs them; the
scanner's launcher scripts/ale_scan_gangleri.sh with build/ale-scan, tools/scan_set.py,
tools/merge_plan.py and tools/daylog.py; scripts/ale_records_station.sh lqa with tools/lqa_db.py.

What is not: the FT-897D is FakeFT897 on a pty (tests/test_gale_rx.py); the PTT port is a plain
file; arecord and aplay are the tests' fakes; the RSP2 is ale-scan's --replay, one CS16 file per
window of the plan the launcher builds, holding an ALE call (the ack_dl1abc vector of
sources/external/wave-owl__ale-core) on the dial of every channel of every service that falls in
the window's span, its first 1.25 s repeated every 1.3 s over the replay, so every visit is held to
ale-scan's --max-hold-secs 3 with a call on; sudo, systemctl and pgrep are stubs for the
launcher, so sdrplay.service is never touched; no station engine answers, so ale-scan decodes in
its own process. Nothing opens a device, keys anything or reaches another host.

The stand, then:

  1. every table loads in the core, the controller and the scanner's tools, and the core binds a
     SIS socket for every service that transmits;
  2. one message of every service, composed to that service's station in the book: the y names the
     service and the channel the controller chose (the service's park, a row of its channel
     table), gale-key keys it on that channel, the controller confirms, and the core marks it sent;
  3. a message of each service to a station of each other service is refused before the y, and
     nothing reaches the controller;
  4. receive: one scan cycle through the launcher. Each service's words land in its own word log
     under its own store folder, with its own channels only; the core's word_feed of each service
     gives only its own channels; each service's LQA database holds only its own rows;
  5. the trim, through the controller (scan_trim): refused for a service whose table has no trim,
     taken for each service whose table has one. The next cycle hears only the auto channels of a
     trimmed service and every channel of the others;
  6. a service the operator turns off (the core's settings row services, which the core says to the
     controller as services_on) leaves the scan: the next cycle writes nothing to its log.

Skipped when the core, gale-tx's backend or ale-scan is not built, numpy or scipy is missing, or no
user systemd manager answers:

  GALE_REHEARSE_BUILD   where the programs are (default ~/.cache/greybeard-ale/rehearse)
  GALE_REHEARSE_CORE    the appliance-core binary (default BUILD/appliance-core)
  GALE_M110A_TX_FILE    gale-tx's 110A backend (default BUILD/m110a_tx_file)
  GALE_ALE_SCAN         the scanner (default BUILD/ale-scan, else build/ale-scan)
  GALE_HARNESS_REPORT   where the evidence lines are also written (default: printed only)

scripts/rehearse_sis.sh builds the first two; cmake --build <dir> --target ale-scan the third. The
stand's directory is under TMPDIR (the repo's .tmp/ when unset) and is left for reading; the
replay files, which are large, are removed one by one after each cycle. Each call, call sign and
dial here is a made-up test value, or the public HFN list of plans/amateur.
"""
import csv
import glob
import io
import json
import math
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import channels  # noqa: E402
import emcon_start  # noqa: E402
import gale_key  # noqa: E402
import gale_rx  # noqa: E402
import merge_plan  # noqa: E402
import scan_set  # noqa: E402
import services  # noqa: E402
from test_gale_key import FAKE_APLAY, GUARD as KEY_GUARD  # noqa: E402
from test_gale_rx import FAKE_ARECORD, GUARD as RX_GUARD, FakeFT897, ask_unix, write  # noqa: E402
from test_rehearse_sis import SpoolWatch, free_port, jsonl, sha256_file  # noqa: E402

BUILD = os.environ.get("GALE_REHEARSE_BUILD") or os.path.expanduser("~/.cache/greybeard-ale/rehearse")
CORE = os.environ.get("GALE_REHEARSE_CORE") or os.path.join(BUILD, "appliance-core")
TX_FILE = os.environ.get("GALE_M110A_TX_FILE") or os.path.join(BUILD, "m110a_tx_file")
ALE_SCAN = os.environ.get("GALE_ALE_SCAN") or next(
    (p for p in (os.path.join(BUILD, "ale-scan"), os.path.join(REPO, "build", "ale-scan")) if os.access(p, os.X_OK)),
    os.path.join(REPO, "build", "ale-scan"))
TMP = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
FIX = os.path.join(HERE, "fixtures", "harness")
VECTOR = os.path.join(REPO, "sources", "external", "wave-owl__ale-core", "vectors", "ack_dl1abc.wav")
CALL = "N0CALL"  # the station's own address (--station), the placeholder call of tests/test_gale_key.py
UNIX_PATH_MAX = 107
RATE = 8_000_000
SEG_S = 1.3  # the replay repeats the call's first 1.25 s this often, so every 2 s visit hears a call begin
STAND_DWELL_S = 2.0  # a stand plan's dwell: longer than the call the replay repeats (SEG_S)
MAX_HOLD_S = 3  # ale-scan --max-hold-secs: a window with a call on is held, and this ends the visit
VISIT_S = 4.0  # a visit held MAX_HOLD_S, and the retune (0.8 s on saga)
# The launcher's stubs: no sdrplay.service, no systemd, no other program holding the radio.
LAUNCH_STUBS = {
    "sudo": '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n',
    "systemctl": ('#!/bin/sh\n[ "$1" = --user ] && { echo active; exit 0; }\n'
                  'case $1 in is-enabled) echo disabled ;; is-active) echo inactive ;; esac\nexit 0\n'),
    "pgrep": "#!/bin/sh\nexit 1\n",
}


def have_numpy():
    try:
        import numpy  # noqa: F401
        import scipy  # noqa: F401
    except ImportError:
        return False
    return True


def stand_plan(text):
    """A scan plan as the stand scans it: the visit is STAND_DWELL_S, with no scan_rate line. The repo's
    amateur plans scan at 2 channels per second (dwell about 1.1 s, MIL-STD-188-141B A.4.2.1), under the
    1.25 s call the replay repeats, so a visit that begins mid-call would not hear it begin; the fixtures'
    own plans (tests/fixtures/harness) say dwell 2.0 and carry no scan_rate."""
    out = []
    for ln in text.splitlines():
        k = ln.split()[0] if ln.split() else ""
        if k == "scan_rate":
            continue
        out.append(f"dwell {STAND_DWELL_S:g}" if k == "dwell" else ln)
    return "\n".join(out) + "\n"


def data_fill():
    """{service: {"table", "channels", "plan_src", "book"}} from the repo's public files and the
    harness's own: the station's services, found by their files, never by a name."""
    out = {}
    for root in (REPO, FIX):  # the fixtures mirror the repo: plans/services, plans/channels, plans/<service>/
        for path in sorted(glob.glob(os.path.join(root, "plans", "services", "*.json"))):
            s = os.path.basename(path)[:-len(".json")]
            out[s] = {"table": path, "channels": os.path.join(root, "plans", "channels", s + ".json"), "root": root}
    for s, f in out.items():
        with open(f["table"]) as fh:
            t = json.load(fh)
        f["t"] = t
        f["plan_src"] = os.path.join(f["root"], t["receive"]["scan_plan"])
        book = os.path.join(FIX, "book", s + ".csv")
        f["book"] = book if os.path.exists(book) else None
        idf = t["keying"]["identity_file"]
        own = os.path.join(FIX, "local", idf) if idf else None
        f["own"] = own if own and os.path.exists(own) else None
    return out


def chan_rows(path):
    with open(path) as f:
        return json.load(f)["channels"]


class Harness(unittest.TestCase):
    maxDiff = None
    evidence = []

    # ---- the stand ------------------------------------------------------------------------------
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(os.path.join(REPO, "sources")):  # the public tree has no sources/
            raise unittest.SkipTest("sources/ not present: the ALE vector is under it")
        cls.run_bin, cls.ctl_bin = shutil.which("systemd-run"), shutil.which("systemctl")
        for path, what in ((CORE, "the core (GALE_REHEARSE_CORE)"), (TX_FILE, "gale-tx's backend (GALE_M110A_TX_FILE)"),
                           (ALE_SCAN, "ale-scan (GALE_ALE_SCAN)")):
            if not os.access(path, os.X_OK):
                raise unittest.SkipTest(f"no {what} at {path}")
        if not have_numpy() or not os.path.exists(VECTOR):
            raise unittest.SkipTest("numpy, scipy or the ALE vector is not here")
        if not cls.run_bin or not cls.ctl_bin or subprocess.run(
                [cls.run_bin, "--user", "--collect", "--quiet", "--wait", "true"], capture_output=True,
                timeout=60).returncode != 0:
            raise unittest.SkipTest("no user systemd manager here to give each program a control group of its own")
        cls.units, cls.radio, cls.spool = [], None, None
        os.makedirs(TMP, exist_ok=True)
        cls.d = tempfile.mkdtemp(prefix="hs.", dir=TMP)
        try:
            cls.build_stand(cls.d)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def build_stand(cls, d):
        p = lambda *a: os.path.join(d, *a)  # noqa: E731
        cls.p = staticmethod(p)
        cls.fill = fill = data_fill()
        cls.services = sorted(fill)
        assert len(cls.services) >= 3, f"the harness wants three services or more, found {cls.services}"
        cls.st = p("st")  # the station directory: the greybeard-ale checkout the launchers run from
        cls.local = p("st", "local")
        cls.terminal = p("srv", "greybeard-ale", "harness")
        cls.run_dir = p("run")
        cls.ctl_sock, cls.key_sock, cls.scan_sock = p("run", "control.sock"), p("gk", "key.sock"), p("run", "ale-scan.sock")
        for s in [cls.ctl_sock, cls.key_sock, cls.scan_sock] + [p("run", f"sis-{x}.sock") for x in cls.services]:
            assert len(s) <= UNIX_PATH_MAX, f"{s}: too long for a Unix socket; set TMPDIR to a short directory"
        for sub in ("run", "xdg", "st/local", "st/scripts", "st/tools", "st/build", "db", "caps", "gk/state", "spool",
                    "priv", "etc/services", "etc/channels", "etc/radios", "bin", "lbin", "iq", "sched/net_plans",
                    "asound/CODEC", "asound/FAKECARD", "srv/greybeard-ale/harness"):
            os.makedirs(p(sub), exist_ok=True)
        for sub in ("priv", "run", "xdg"):
            os.chmod(p(sub), 0o700)
        cls.port = free_port()
        tag = f"{os.getpid()}-{cls.port}"
        cls.unit = {k: f"gale-harness-{k}-{tag}.service" for k in ("ctl", "key", "core")}

        # The data fill, as the installer writes it: each table and channel table beside the
        # others, writable by their owner alone; each scan plan under the station directory.
        for sub in ("etc/services", "etc/channels", "etc/radios"):
            os.chmod(p(sub), 0o755)
        cls.chans = {}
        cls.scan_labels = {}
        for s, f in fill.items():
            for src, dst in ((f["table"], p("etc/services", s + ".json")), (f["channels"], p("etc/channels", s + ".json"))):
                shutil.copyfile(src, dst)
                os.chmod(dst, 0o644)
            dst = os.path.join(cls.st, f["t"]["receive"]["scan_plan"])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            write(dst, stand_plan(pathlib.Path(f["plan_src"]).read_text()))
            rows = chan_rows(f["channels"])
            cls.chans[s] = {r["label"]: r["dial_hz"] for r in rows}
            # Follow-on targets stay in the core and replay, outside the calling scan.
            cls.scan_labels[s] = {r["label"] for r in rows if r.get("ale_role") not in ("voice", "data")}
        shutil.copyfile(os.path.join(EXAMPLE, "plans", "radios.json"), p("etc", "radios.json"))
        for n in os.listdir(os.path.join(REPO, "plans", "radios")):
            shutil.copyfile(os.path.join(REPO, "plans", "radios", n), p("etc", "radios", n))
        for f in glob.glob(p("etc", "radios*")) + glob.glob(p("etc", "radios", "*")):
            os.chmod(f, 0o644 if os.path.isfile(f) else 0o755)
        # The station's checkout: the launchers and the tools they run, and build/ale-scan, which
        # runs the real scanner on the replay files of the cycle in hand (build/replay.args).
        for n in ("ale_scan_gangleri.sh", "lib_store.sh", "ale_records_station.sh"):
            shutil.copy(os.path.join(EXAMPLE, "scripts", n), os.path.join(cls.st, "scripts"))
        for n in glob.glob(os.path.join(REPO, "tools", "*.py")):
            shutil.copy(n, os.path.join(cls.st, "tools"))
        write(os.path.join(cls.st, "build", "ale-scan"),
              f'#!/bin/sh\nexec "{ALE_SCAN}" "$@" $(cat "$(dirname "$0")/replay.args")\n', 0o755)
        for n, t in LAUNCH_STUBS.items():
            write(p("lbin", n), t, 0o755)

        # The fakes of tests/test_rehearse_sis.py: the sound card, arecord, aplay, the device guards.
        write(p("asound/CODEC/id"), "CODEC\n", 0o644)
        write(p("asound/FAKECARD/id"), "FAKECARD\n", 0o644)
        write(p("bin/arecord"), FAKE_ARECORD, 0o755)
        write(p("bin/aplay"), FAKE_APLAY, 0o755)
        write(p("rx_guard.py"), RX_GUARD, 0o644)
        write(p("key_guard.py"), KEY_GUARD, 0o644)
        # The FT-897D's own schedule: no net, every slot parks (made up).
        write(p("sched/net_schedule.txt"), "# DAY HHMM(Zulu) PLAN MODE -- harness\nMON 0001 local/net_plans/scan.plan scan\n")
        write(p("sched/net_plans/scan.plan"), "# scan plan\nrate 8000000\nbw_khz 7000\ndwell 30\nwindow 7000000 7100000\n")
        # The radio rests on the park channel of the first service.
        first = fill[cls.services[0]]["t"]["receive"]["park_channel"]
        cls.radio = FakeFT897(freq=cls.chans[cls.services[0]][first], mode=0x01)

        cls.plan = p("db", f"{CALL}.channels")  # the core's channel plan, which gale-key reads
        write(p("gk/gale-key.conf"), "".join(f"{k} = {v}\n" for k, v in {
            "ptt-port": p("gk/ptt.fake"), "ptt-line": "rts", "cat-ptt": "off", "audio-card": "FAKECARD",
            "station-dir": cls.st, "state-dir": p("gk/state"), "socket": cls.key_sock,
            "unkey-socket": p("gk/unkey.sock"), "channel-plan": cls.plan, "outbox": p("spool"),
            "core-api": f"127.0.0.1:{cls.port}", "rx-socket": cls.ctl_sock, "controller-unit": cls.unit["ctl"]}.items()),
              0o644)
        pathlib.Path(p("gk/ptt.fake")).touch()
        cls.spool = SpoolWatch(p("spool"))
        write(p("priv/gale-rx.conf"), "".join(f"{k} = {v}\n" for k, v in {
            "cat-port": cls.radio.path, "cat-baud": "4800", "scu17-serial": "TEST0000", "audio-card": "CODEC",
            "decode": "no", "decode-unit": "none", "mover-unit": "no", "schedule-host": "local", "schedule-path": p("sched"),
            "store": p("srv"), "terminal": "harness", "min-free-gb": "0", "host-conf": p("gk/gale-key.conf"),
            "gale-key-socket": cls.key_sock, "services-dir": p("etc/services"), "channels-dir": p("etc/channels"),
            "radio-table": p("etc/radios.json"), "scanner-socket": cls.scan_sock,
            "control-socket": cls.ctl_sock, "core-unit": cls.unit["core"], "core-port": str(cls.port)}.items()))

        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": d, "GALE_M110A_TX_FILE": TX_FILE,
               "GALE_RX_ASOUND": p("asound"), "GALE_RX_ARECORD": p("bin/arecord"), "GALE_RX_WORK": p("work"),
               "FAKE_ARECORD_STATE": p("arecord.state"), "FAKE_ARECORD_LOG": p("arecord.jsonl"),
               "GALE_KEY_ASOUND": p("asound"), "GALE_KEY_APLAY": p("bin/aplay"), "FAKE_APLAY_LOG": p("aplay.jsonl"),
               "FAKE_APLAY_SLEEP": "1.0", "GALE_KEY_TEST_MARKER_UID": str(os.getuid()),
               "GREYBEARD_SERVICES_DIR": p("etc/services"), "GREYBEARD_CHANNELS_DIR": p("etc/channels")}
        cls.env = env
        tools = os.path.join(REPO, "tools")
        cls.rx_argv = [sys.executable, "-I", p("rx_guard.py"), p("rx_guard.jsonl"), os.path.join(tools, "gale_rx.py"),
                       "--private", p("priv"), "--test-fakes"]
        cls.key_argv = [sys.executable, "-I", p("key_guard.py"), p("key_guard.jsonl"), os.path.join(tools, "gale_key.py"),
                        "--serve", "--conf", p("gk/gale-key.conf"), "--test-fakes"]
        cls.core_argv = [CORE, "--db-dir", p("db"), "--captures", p("caps"), "--outbox", p("db/outbox"),
                         "--api-port", str(cls.port), "--link-socket", p("run/scan.sock"),
                         "--link", "controller", "--controller-socket", cls.ctl_sock, "--controller-sis-dir", cls.run_dir,
                         "--station", CALL, "--gale-dir", cls.local, "--terminal-dir", cls.terminal,
                         "--services-dir", p("etc/services"), "--services-unlocked"]

        r = subprocess.run(cls.rx_argv + ["refresh-schedule"], env=dict(os.environ, **env), capture_output=True, text=True,
                           timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        cls.start_unit("ctl", cls.rx_argv + ["run"], d)
        cls.start_unit("key", cls.key_argv, d)
        cls.start_unit("core", cls.core_argv, cls.local)
        cls.ready("core")
        # The station as the kiosk sets it up, from the data fill: the PTT line; each service's
        # call (identity_set), channels (channel_put) and stations (book_import).
        rep = cls.api(cmd="settings_set", key="ptt-line", value="RTS")
        assert rep.get("ok"), rep
        cls.far = {}
        for s in cls.services:
            f = fill[s]
            if f["own"]:
                with open(f["own"]) as fh:
                    rep = cls.api(cmd="identity_set", service=s, addresses=" ".join(fh.read().split()))
                assert rep.get("ok"), (s, rep)
            # each channel by its label and service, as the core reads it (channel_put takes no dial or
            # mode: the controller reads them from the channel table of record in etc/channels)
            for label in cls.chans[s]:
                rep = cls.api(cmd="channel_put", name=label, service=s)
                assert rep.get("ok"), (s, label, rep)
            with open(f["book"]) as fh:
                text = fh.read()
            rep = cls.api(cmd="book_import", csv=text, source="harness", service=s)
            assert rep.get("ok") and rep.get("imported"), (s, rep)
            cls.far[s] = next(csv.DictReader(io.StringIO(text)))["name"]
        assert os.path.isfile(cls.plan), "the core wrote no channel plan"
        # The installer's restart, in its order: gale-rx, gale-key, the core.
        for kind in ("ctl", "key", "core"):
            r = subprocess.run([cls.ctl_bin, "--user", "try-restart", cls.unit[kind]], capture_output=True, text=True,
                               timeout=120)
            assert r.returncode == 0, r.stdout + r.stderr
            cls.ready(kind)

    @classmethod
    def ready(cls, kind):
        if kind == "ctl":
            cls.wait(lambda: os.path.exists(cls.ctl_sock) and cls.ctl({"cmd": "radio"}).get("ok"), "the controller's radio")
        elif kind == "key":
            cls.wait(lambda: os.path.exists(cls.key_sock) and cls.key({"cmd": "status"}).get("ok"), "gale-key")
        else:
            cls.wait(lambda: cls.api(cmd="status").get("ok"), "the core's API")

    @classmethod
    def start_unit(cls, kind, argv, cwd):
        name = cls.unit[kind]
        log = cls.p(f"{kind}.log")
        r = subprocess.run([cls.run_bin, "--user", "--collect", "--quiet", "--unit=" + name, "--working-directory=" + cwd,
                            "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}",
                            *[f"--setenv={k}={v}" for k, v in cls.env.items()], "--", *argv],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        cls.units.append(name)

    @classmethod
    def tearDownClass(cls):
        for name in reversed(getattr(cls, "units", [])):
            subprocess.run([cls.ctl_bin, "--user", "stop", name], capture_output=True, timeout=60)
        if getattr(cls, "spool", None):
            cls.spool.close()
        if getattr(cls, "radio", None):
            cls.radio.close()
        for f in glob.glob(os.path.join(getattr(cls, "d", "") or "/nonexistent", "iq", "*.cs16")):
            os.unlink(f)
        if cls.evidence:
            text = "".join(line + "\n" for line in cls.evidence)
            sys.stderr.write(f"\n---- harness evidence (stand {getattr(cls, 'd', '?')}) ----\n" + text)
            if os.environ.get("GALE_HARNESS_REPORT"):
                pathlib.Path(os.environ["GALE_HARNESS_REPORT"]).write_text(text)

    # ---- asking the programs ----------------------------------------------------------------------
    @classmethod
    def wait(cls, cond, what, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if cond():
                    return
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(0.2)
        logs = "".join(f"\n-- {k}.log --\n" + "".join(pathlib.Path(cls.p(f"{k}.log")).read_text().splitlines(True)[-25:])
                       for k in ("ctl", "key", "core") if os.path.exists(cls.p(f"{k}.log")))
        raise AssertionError(f"timed out waiting for {what}{logs}")

    @classmethod
    def ctl(cls, req, timeout=5.0):
        return ask_unix(cls.ctl_sock, req, timeout)

    @classmethod
    def key(cls, req):
        return ask_unix(cls.key_sock, req)

    @classmethod
    def api(cls, _conn=None, **req):
        s = _conn or socket.create_connection(("127.0.0.1", cls.port), timeout=15)
        try:
            s.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        finally:
            if _conn is None:
                s.close()
        return json.loads(buf.split(b"\n", 1)[0])

    @classmethod
    def note(cls, line):
        cls.evidence.append(line)

    def ctl_threaded(self, req):
        """A controller request answered from a thread (scan_trim, services_on): the reply may
        take the scanner's ask timeout."""
        return self.ctl(req, timeout=20.0)

    def message(self, mid):
        return self.api(cmd="get", id=mid)["messages"][0]

    def key_log(self):
        return jsonl(self.p("gk/state", gale_key.LOG_NAME))

    def tunes(self, since):
        """Every dial the controller set on the fake FT-897D from frame `since` on."""
        return [gale_rx.bcd_freq(f[:4]) for f in self.radio.frames[since:] if f[4] == 0x01]

    def compose(self, svc, to, text):
        return self.api(cmd="compose_send", template="PLAIN", to_station=to, text=text, service=svc)

    def y(self, mid):
        with socket.create_connection(("127.0.0.1", self.port), timeout=15) as c:
            prep = self.api(c, cmd="key_prepare", msg_id=mid)
            if not prep.get("ok"):
                return prep, None
            time.sleep(0.7)  # the core refuses a y sooner than 0.5 s after the question
            return prep, self.api(c, cmd="key_confirm", prepare_id=prep["prepare_id"], confirm="Y")

    # ---- receive: the scanner's launcher on replay files --------------------------------------------
    def tables(self):
        t = services.load_all(self.p("etc/services"), owner_uid=os.getuid(), caller="harness", quiet=True)
        self.assertEqual(services.refused(), [])
        return t

    def all_dials(self):
        """{dial Hz: (service, label)} for every channel of every service: what is on the air."""
        return {hz: (s, lab) for s, rows in self.chans.items() for lab, hz in rows.items()}

    def segment(self, center, dials):
        """One SEG_S stretch of the window at center: the call on each dial, as USB."""
        key = f"{center}-" + "-".join(str(x) for x in sorted(dials))
        out = self.p("iq", f"seg-{key}.cs16")
        if not os.path.exists(out):
            cmd = [sys.executable, os.path.join(HERE, "make_iq.py"), out, "--rate", str(RATE), "--center-khz",
                   f"{center / 1000:g}", "--secs", str(SEG_S)] + [f"{VECTOR}:{hz / 1000:g}:-30:0.05" for hz in sorted(dials)]
            subprocess.run(cmd, check=True, capture_output=True, timeout=600)
        return out

    def scan_cycle(self, tag):
        """One scan cycle through the launcher, as the station runs it, on replay files of the plan
        it builds. Returns the plan's lines, the launcher's result and {service: [words]} of this
        cycle, read from each service's word log."""
        tables = self.tables()
        chan_tables = channels.load_all(self.p("etc/channels"), owner_uid=os.getuid())
        # The plan the launcher will build: the same function, the same inputs, the same file.
        built = scan_set.build(tables, self.st, channel_tables=chan_tables)
        with open(built["plan"]) as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        bw = float(next(ln.split()[1] for ln in lines if ln.startswith("bw_khz "))) * 1000
        wins = [(int(ln.split()[1]), [int(x) for x in ln.split()[2:]]) for ln in lines if ln.startswith("window ")]
        secs = VISIT_S * len(wins) + 6
        air = self.all_dials()
        args, made = [], []
        for c, _ in wins:
            here = [hz for hz in air if abs(hz - c) < bw / 2 - merge_plan.EDGE_GUARD_HZ]
            f = self.p("iq", f"{tag}-w{c}.cs16")
            if here:
                seg = pathlib.Path(self.segment(c, here)).read_bytes()
                with open(f, "wb") as out:
                    for _ in range(math.ceil(secs / SEG_S)):
                        out.write(seg)
            else:
                with open(f, "wb") as out:
                    out.truncate(int(secs * RATE) * 4)
            made.append(f)
            args += ["--replay", f"{c}={f}"]
        # One cycle; each visit held at most MAX_HOLD_S, since every window has a call on all the
        # time; the replay's own clock; an engine port nothing answers on (decoded in ale-scan).
        args += ["--cycles", "1", "--max-hold-secs", str(MAX_HOLD_S), "--t0", str(int(time.time())),
                 "--engine", f"127.0.0.1:{free_port()}"]
        write(os.path.join(self.st, "build", "replay.args"), " ".join(args) + "\n")
        before = {s: len(self.words(s)) for s in self.services}
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GALE_", "GREYBEARD_"))}
        env.update(PATH=self.p("lbin") + os.pathsep + env.get("PATH", "/usr/bin:/bin"), HOME=self.d,
                   XDG_RUNTIME_DIR=self.p("xdg"), WWV_LIVE=self.p("no-wwv-live"), GALE_CONTROL=self.scan_sock,
                   GALE_STORE=self.p("no-store"), GALE_TERMINAL_DIR=self.terminal, GALE_OVERFLOW="",
                   GALE_RSP2_TRACE="", GREYBEARD_SERVICES_DIR=self.p("etc/services"),
                   GREYBEARD_CHANNELS_DIR=self.p("etc/channels"), GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()),
                   TMPDIR=self.d)
        try:
            r = subprocess.run(["bash", os.path.join(self.st, "scripts", "ale_scan_gangleri.sh")], env=env,
                               capture_output=True, text=True, timeout=900)
        finally:
            for f in made:
                os.unlink(f)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        new = {s: self.words(s)[before[s]:] for s in self.services}
        return lines, r, new, built

    def word_dir(self, s):
        return os.path.join(self.terminal, os.path.relpath(self.fill[s]["t"]["data"]["word_log"], "<terminal>"))

    def words(self, s):
        out = []
        for f in sorted(glob.glob(os.path.join(self.word_dir(s), "words-*.jsonl"))):
            out += jsonl(f)
        return out

    def heard(self, words):
        """{(service, label)} of the words, by their dial in the channel tables."""
        air = self.all_dials()
        return {air.get(int(round(w["khz"] * 1000)), (w.get("service"), "not a channel")) for w in words}

    # ---- the harness ------------------------------------------------------------------------------
    def test_1_every_service_is_loaded(self):
        listed = self.api(cmd="services_list")
        self.assertTrue(listed.get("ok"), listed)
        self.assertEqual(sorted(e["service"] for e in listed["services"]), self.services)
        self.assertEqual(sorted(listed["worked"]), self.services)
        for e in listed["services"]:
            self.assertTrue(e["keys"], e)
        self.wait(lambda: self.ctl({"cmd": "status"})["sis"] == {"sockets": self.services, "why": ""},
                  "SIS served to the core for every service")
        st = self.ctl({"cmd": "scan_status"})
        self.assertEqual(sorted(st["services"]), self.services)
        for s in self.services:
            e = st["services"][s]
            self.assertTrue(e["worked"] and e["on"], (s, e))
            self.assertEqual("trim" in e, bool(self.fill[s]["t"]["receive"]["trim"]), (s, e))
        self.note(f"1 core services_list: {self.services}, every one worked and keying")
        self.note(f"1 controller status.sis: {json.dumps(self.ctl({'cmd': 'status'})['sis'])}")
        self.note(f"1 controller scan_status.services: {json.dumps(st['services'], sort_keys=True)}")

    def release_emcon(self):
        """Each start of the core is in EMCON (the core's docs/api.md, "emcon"): prove it, then release with the two
        steps, as tests/rt_stand.py does, directly before the first send. release() raises when EMCON stays on."""
        st = self.api(cmd="status")
        self.assertEqual((st.get("emcon"), st.get("emcon_cause")), (True, "restart"), st)
        emcon_start.release(lambda req: self.api(**req), self.note, CALL)

    def test_2_a_send_in_every_service(self):
        self.release_emcon()
        for name in (gale_key.PTT_CONFIRMED_NAME, gale_key.ON_AIR_NAME):
            gale_key.write_marker(self.p("gk/state", name), {"marker": name, "host": gale_key.host_name(),
                                                             "written": "harness", "ptt": "rts"})
        for s in self.services:
            t = self.fill[s]["t"]
            park = t["receive"]["park_channel"]
            n_key, n_frames, dial_before = len(self.key_log()), len(self.radio.frames), self.radio.freq
            r = self.compose(s, self.far[s], f"HARNESS {s.upper()} ONE")
            self.assertTrue(r.get("ok"), (s, r))
            mid = r["id"]
            self.wait(lambda: self.message(mid)["state"] == "written", f"{mid} written")
            self.assertEqual(self.message(mid)["service"], s)
            prep, conf = self.y(mid)
            self.assertTrue(prep.get("ok"), (s, prep))
            self.assertEqual({k: prep["confirm"].get(k) for k in ("kind", "service", "channel", "id")},
                             {"kind": "air", "service": s, "channel": park, "id": t["keying"]["station_id"] is not None})
            self.assertTrue(conf.get("ok") and conf.get("asked"), (s, conf))
            self.wait(lambda: self.message(mid)["state"] in ("failed", "sent"), f"{mid} answered", timeout=120)
            m = self.message(mid)
            self.assertEqual(m["state"], "sent", (s, m))
            last = self.ctl({"cmd": "status"})["last"][0]
            self.assertEqual((last["service"], last["channel"], last["result"]), (s, park, "keyed"), last)
            klog = self.key_log()[n_key:]
            self.assertEqual([e["event"] for e in klog], ["key-up", "key-down", "outbox-result"], klog)
            for e in klog[:2]:
                self.assertEqual((e["service"], e["channel"]), (s, park), e)
            # On the channel's dial when it keyed: tuned there for the send, or resting there already.
            self.assertIn(self.chans[s][park], [dial_before] + self.tunes(n_frames), (s, park))
            self.note(f"2 {s}: core {mid} state={m['state']}; y channel={park} id={prep['confirm']['id']}; "
                      f"controller last={json.dumps(last)}")
            self.note(f"2 {s}: gale-key {[(e['event'], e['service'], e['channel']) for e in klog[:2]]}; radio tuned "
                      f"to {park}'s dial of the {s} channel table")
        self.wait(lambda: not list(pathlib.Path(self.p("spool")).rglob("sis-*")), "the spool emptied")
        keyed = [(e["service"], e["channel"]) for e in self.key_log() if e["event"] == "key-up"]
        self.assertEqual(sorted(keyed), sorted((s, self.fill[s]["t"]["receive"]["park_channel"]) for s in self.services))
        self.assertEqual(jsonl(self.p("rx_guard.jsonl")) + jsonl(self.p("key_guard.jsonl")), [])
        self.note("2 device guard: no real serial port or sound device was opened")

    def test_3_a_crossing_is_refused_before_the_y(self):
        before = self.ctl({"cmd": "status"})["last"]
        for s in self.services:
            for other in self.services:
                if other == s:
                    continue
                r = self.compose(s, self.far[other], f"HARNESS {s.upper()} TO {other.upper()}")
                self.assertFalse(r.get("ok"), (s, other, r))
                self.assertIn("crossing", r.get("error", ""), (s, other, r))
                self.note(f"3 {s} message to {other} station {self.far[other]}: refused: {r.get('error')!r}")
        self.assertEqual(self.ctl({"cmd": "status"})["last"], before, "nothing reached the controller")

    def check_own_logs(self, new, scanned):
        """Each service's words of this cycle are its own: their service, and its channels only."""
        for s in self.services:
            for w in new[s]:
                self.assertEqual(w.get("service"), s, w)
            heard = self.heard(new[s])
            self.assertTrue(all(svc == s for svc, _ in heard), (s, heard))
            self.assertEqual({lab for _, lab in heard}, scanned.get(s, set()), s)

    def scanned(self, lines):
        """{service: {label}} of the chan lines of a built plan."""
        out = {}
        for ln in lines:
            t = ln.split()
            if t[0] == "chan":
                out.setdefault(t[3], set()).add(t[2])
        return out

    def test_4_receive_each_service_into_its_own_logs(self):
        lines, r, new, built = self.scan_cycle("rx")
        scanned = self.scanned(lines)
        self.assertEqual(scanned, self.scan_labels)
        self.check_own_logs(new, scanned)
        for s in self.services:
            self.assertTrue(self.word_dir(s).startswith(os.path.join(self.terminal, "")))
            self.note(f"4 {s}: {len(new[s])} words in {os.path.relpath(self.word_dir(s), self.terminal)}/, "
                      f"channels {sorted(l for _, l in self.heard(new[s]))}")
        # No day log anywhere in the store but each service's own folder.
        logs = {os.path.dirname(f) for f in glob.glob(os.path.join(self.terminal, "**", "words-*.jsonl"), recursive=True)}
        self.assertEqual(logs, {self.word_dir(s) for s in self.services})
        self.note(f"4 launcher: {r.stderr.strip().splitlines()[1] if len(r.stderr.splitlines()) > 1 else r.stderr.strip()}")
        # The core reads each service's log for its own word feed, and no reply mixes two.
        for s in self.services:
            feed = self.api(cmd="word_feed", service=s, limit=200)
            self.assertTrue(feed.get("ok"), feed)
            got = {(x["service"], x["channel"]) for x in feed["transmissions"]}
            self.assertEqual(got, {(s, lab) for lab in self.scan_labels[s]}, s)
            self.note(f"4 core word_feed {s}: {len(feed['transmissions'])} transmissions, {sorted(got)}")
        # Each service's LQA database, kept by the records unit's launcher from its own log.
        self.lqa_follow()

    def lqa_follow(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GALE_", "GREYBEARD_"))}
        env.update(HOME=self.d, GALE_STORE=self.p("no-store"), GALE_TERMINAL_DIR=self.terminal,
                   GREYBEARD_SERVICES_DIR=self.p("etc/services"), GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()),
                   TMPDIR=self.d)
        dbs = {s: os.path.join(self.terminal, os.path.relpath(self.fill[s]["t"]["data"]["store"], "<terminal>"),
                               "lqa", "lqa.sqlite") for s in self.services}

        def rows(db):
            try:
                with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
                    return c.execute("SELECT world, khz FROM transmissions").fetchall()
            except sqlite3.Error:
                return []
        p = subprocess.Popen(["bash", os.path.join(self.st, "scripts", "ale_records_station.sh"), "lqa"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            self.wait(lambda: all(rows(db) for db in dbs.values()), "every service's LQA rows", timeout=120)
        finally:
            os.killpg(p.pid, 15)
            p.communicate(timeout=60)
        air = self.all_dials()
        for s, db in dbs.items():
            got = rows(db)
            self.assertEqual({w for w, _ in got}, {s}, s)
            self.assertTrue(all(air[int(round(k * 1000))][0] == s for _, k in got), s)
            self.note(f"4 {s} LQA {os.path.relpath(db, self.terminal)}: {len(got)} transmissions, all of {s}")

    def test_5_trim_through_the_controller(self):
        trims = [s for s in self.services if self.fill[s]["t"]["receive"]["trim"]]
        plain = [s for s in self.services if s not in trims]
        self.assertTrue(trims and plain, "the harness wants a service with a trim and one without")
        for s in plain:
            r = self.ctl_threaded({"cmd": "scan_trim", "service": s, "on": True})
            self.assertEqual(r, {"ok": False, "reason": f"service {s} has no trim"})
            self.note(f"5 scan_trim {s} on: {json.dumps(r)}")
        try:
            for s in trims:
                r = self.ctl_threaded({"cmd": "scan_trim", "service": s, "on": True})
                self.assertTrue(r.get("ok") and r.get("trim_active"), r)
                self.note(f"5 scan_trim {s} on: ok, trim_active, why={r.get('why')!r}")
            st = self.ctl({"cmd": "scan_status"})["services"]
            self.assertEqual({s: st[s].get("trim") for s in trims}, {s: "on" for s in trims})
            lines, _, new, _ = self.scan_cycle("trim")
            scanned = self.scanned(lines)
            for s in trims:
                with open(os.path.join(self.st, self.fill[s]["t"]["receive"]["scan_plan"])) as f:
                    auto = {t.split()[2] for t in f if t.startswith("chan ") and "auto" in t.split()[4:]}
                self.assertTrue(auto and auto != self.scan_labels[s], s)
                self.assertEqual(scanned[s], auto, s)
            for s in plain:
                self.assertEqual(scanned[s], self.scan_labels[s], s)
            self.check_own_logs(new, scanned)
            for s in self.services:
                gone = sorted(self.scan_labels[s] - scanned[s])
                self.note(f"5 {s} after the trim: heard {sorted(l for _, l in self.heard(new[s]))}"
                          + (f"; not scanned, not heard: {gone}" if gone else ""))
        finally:
            for s in trims:
                self.ctl_threaded({"cmd": "scan_trim", "service": s, "on": False})

    def test_6_a_service_turned_off_leaves_the_scan(self):
        # The operator's list belongs to the core (docs/station-controller.md, "Services on and
        # off"): it is set there, and the core says it to the controller.
        off = self.services[-1]
        on = [s for s in self.services if s != off]
        r = self.api(cmd="settings_set", key="services", value=" ".join(on))
        self.assertTrue(r.get("ok"), r)
        self.assertEqual((r.get("turned_off"), r.get("controller")), ([off], "told"), r)
        try:
            self.wait(lambda: self.ctl({"cmd": "scan_status"})["services"][off]["on"] is False, f"{off} off at the controller")
            lines, _, new, _ = self.scan_cycle("off")
            scanned = self.scanned(lines)
            self.assertNotIn(off, scanned)
            self.assertEqual(new[off], [])
            self.check_own_logs(new, scanned)
            self.note(f"6 core settings_set services {on!r}: turned_off {r['turned_off']}, controller {r['controller']}; "
                      f"{off} not scanned, no word in its log; "
                      + "; ".join(f"{s} heard {sorted(l for _, l in self.heard(new[s]))}" for s in on))
        finally:
            r = self.api(cmd="settings_set", key="services", value=" ".join(self.services))
            self.assertTrue(r.get("ok"), r)


if __name__ == "__main__":
    unittest.main()
