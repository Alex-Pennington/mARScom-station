#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The guest half of test_gale_key_late_controller_qemu.py (station #148). It runs inside the throwaway VM,
as the station user on the serial console, and is started by the host half only.

  python3 -I gale_key_late_controller_guest.py --share /mnt/share

It reads SHARE/run.json and SHARE/tree.tar (git archive of the checkout: tools, plans, scripts), writes
one JSON line for each check and note to SHARE/result.jsonl, and exits 0 when every check passed, 1 when
one failed, 3 when it could not run (a condition the test needs is not met; never a pass).

What it installs, from the shipped tree:
  - gale-key, with scripts/install_gale_key.sh (its units, host file, state directory). The SCU-17
    serial and the audio card are made up: no device matches, so gale-key holds no PTT port.
  - the controller's files, the way scripts/install.sh's build_tree places them: tools, plans and
    scripts copied over the installed tree (~/.local/share/marscom-install/station). Files the
    installed tree has and this repo does not (the link's and the modem's) stay. --controller installed
    in run.json skips this and keeps the image's controller.
  The core (appliance-core, another repository) is the image's. The versions found are recorded.

The order from the controller goes the one way a station's goes: the core's line API (step_prepare of
ptt_line_clear) -> the core -> gale-rx, which relays it as gale-key's prepare of kind
step:ptt_line_clear (tools/gale_rx.py:6659, relay at :4362) -> gale-key, which takes "prepare" only
from the controller's unit (Service.ORDERS, tools/gale_key.py:2237; handle, :3439-3440; from_controller,
:2293-2300), before the kind is read at all (prepare, :2809). So a step's prepare meets the very check an
air prepare meets. It keys nothing and writes no marker; its act (the typed CLEAR) is never sent.

The radio end is absent, not simulated: the VM has no radio and no sound device, and gale-rx runs as
the install left it (no_radio). That is enough for this order: the prepare of the clear step touches
neither the radio nor CAT (gale-key's step_gates, the PTT_CLEAR_STEP branch, and gale-rx's
req_step_prepare for a step that keys nothing), and the one question of #148 is whether gale-key takes
the order from the controller's control group.
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time

GALE_KEY_UNIT = "gale-key.service"
CONTROLLER_UNIT = "gale-rx.service"
CORE_UNIT = "appliance-core.service"    # a user unit of the station user (scripts/install.sh)
KEY_SOCK = "/run/gale-key/key.sock"
RX_SOCK = "/run/gale-rx/control.sock"
CORE_API = ("127.0.0.1", 4100)          # the core's line API (tools/fresh_station.py INSTALLED_API_PORT)
KEYLOG = "/var/lib/gale-key/keylog.jsonl"
INSTALLED_KEY = "/usr/local/lib/greybeard-ale/gale_key.py"
INSTALL_BASE = os.path.expanduser("~/.local/share/marscom-install")     # scripts/install.sh BASE
INSTALL_RECORD = os.path.expanduser("~/.local/state/marscom-install/installed.record")
TREE = os.path.join(INSTALL_BASE, "station")                           # scripts/install.sh TREE
STEP = "ptt_line_clear"                 # keys nothing: gale-key's PTT_CLEAR_STEP
ORDER = {"cmd": "prepare", "kind": "step:" + STEP}
PROBE_PORTS = (22, 80, 443)
PROBE_TIMEOUT_S = 3.0
CONTROLLER_UP_S = 120.0                 # gale-rx up and the core's control group known (its retry is 10 s)
RED_AGAIN_S = 6.0                       # more than twice gale-key's CGROUP_RETRY_S
# gale-key's log events that would mean a key, a held PTT port, a grant, a step made or a marker written
KEY_EVENTS = ("key-down", "ptt-port-held", "grant", "step", "interlock-written", "ptt-confirmed", "on-air-enabled",
              "watchdog-unkey")
EXIT_PASS, EXIT_FAIL, EXIT_CANNOT = 0, 1, 3


class CannotRun(Exception):
    pass


class Checks:
    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8")
        self.failed = 0

    def note(self, name, **facts):
        self._write({"note": name, **facts})

    def check(self, name, ok, **facts):
        self._write({"check": name, "pass": bool(ok), **facts})
        if not ok:
            self.failed += 1
        return bool(ok)

    def _write(self, rec):
        line = json.dumps(rec, sort_keys=True, default=str)
        self.f.write(line + "\n")
        self.f.flush()
        print(line, flush=True)


def run(cmd, timeout=120, check=True):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, text=True)
    if check and r.returncode != 0:
        raise CannotRun(f"{' '.join(cmd)}: exit {r.returncode}: {r.stdout[-800:]}")
    return r


def sudo(*cmd, timeout=120, check=True):
    return run(["sudo", "-n", *cmd], timeout=timeout, check=check)


def ask_unix(path, req, timeout=10.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            d = s.recv(1 << 20)
            if not d:
                break
            buf += d
    finally:
        s.close()
    return json.loads(buf)


def ask_core(req, timeout=60.0):
    with socket.create_connection(CORE_API, timeout=timeout) as s, s.makefile("rwb") as f:
        f.write(json.dumps(req, separators=(",", ":")).encode() + b"\n")
        f.flush()
        raw = f.readline()
    if not raw:
        raise OSError("the core closed the connection with no answer")
    return json.loads(raw)


def unit_show(unit, *props, user=False):
    r = run(["systemctl", *(["--user"] if user else []), "show", unit, *[a for p in props for a in ("-p", p)]])
    return dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)


def wait(what, fn, limit):
    t = time.monotonic()
    last = None
    while time.monotonic() - t < limit:
        try:
            if fn():
                return
        except (OSError, ValueError) as e:
            last = f"{type(e).__name__}: {e}"
        time.sleep(1.0)
    raise CannotRun(f"{what}: not within {limit:g} s ({last})")


def keylog():
    r = sudo("cat", KEYLOG, check=False)
    out = []
    for ln in (r.stdout.splitlines() if r.returncode == 0 else []):
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def sha256(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def exec_path(unit, user=False):
    """The program a unit's ExecStart runs: the first argument after the interpreter's options."""
    ex = unit_show(unit, "ExecStart", user=user).get("ExecStart", "")
    argv = ex.split("argv[]=", 1)[1].split(" ;", 1)[0].split() if "argv[]=" in ex else []
    args = [a for a in argv[1:] if not a.startswith("-")]
    return (args[0] if args and argv and "python" in os.path.basename(argv[0]) else (argv[0] if argv else None)), ex


def order_code():
    """The direct order, as a program that is not the controller sends it: prints gale-key's reply line."""
    return ("import json,socket;s=socket.socket(socket.AF_UNIX);s.settimeout(10);s.connect(%r);"
            "s.sendall(json.dumps(%r).encode()+b'\\n');print(s.makefile().readline().strip())" % (KEY_SOCK, ORDER))


def last_json(text):
    for ln in reversed((text or "").strip().splitlines()):
        try:
            got = json.loads(ln)
            if isinstance(got, dict):
                return got
        except ValueError:
            continue
    return None


def refused(rep):
    return isinstance(rep, dict) and rep.get("ok") is False and rep.get("exit") == 2 and rep.get("keyed") is False


def isolation(c, hosts):
    cards = "/proc/asound/cards"
    text = open(cards, encoding="ascii", errors="replace").read() if os.path.exists(cards) else ""
    snd = sorted(os.listdir("/dev/snd")) if os.path.isdir("/dev/snd") else []
    c.check("no sound device", not [n for n in snd if n.startswith(("pcm", "control"))]
            and (not text.strip() or "no soundcards" in text), dev_snd=snd)
    ports = sorted(n for n in os.listdir("/dev") if n.startswith(("ttyUSB", "ttyACM", "scu17")))
    c.check("no radio port", not ports, ports=ports)
    if not hosts:
        raise CannotRun("the host half gave no station host to probe")
    for h in hosts:
        for port in PROBE_PORTS:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(PROBE_TIMEOUT_S)
            try:
                s.connect((h["addr"], port))
                reached, why = True, "connected"
            except OSError as e:
                reached, why = False, type(e).__name__
            finally:
                s.close()
            # The name only goes into the record, never the address.
            c.check(f"station host {h['name']} cannot be reached on port {port}", not reached, got=why)


def versions(c, when):
    """What is installed: the install record's pins, each source checkout's commit, and the programs' hashes."""
    pins = []
    if os.path.exists(INSTALL_RECORD):
        pins = [ln for ln in open(INSTALL_RECORD, encoding="utf-8", errors="replace").read().splitlines()
                if ln.startswith("pin ")]
    src = os.path.join(INSTALL_BASE, "src")
    heads = {}
    for name in sorted(os.listdir(src)) if os.path.isdir(src) else []:
        r = run(["git", "-C", os.path.join(src, name), "rev-parse", "HEAD"], check=False)
        heads[name] = r.stdout.strip() if r.returncode == 0 else None
    rx, rx_exec = exec_path(CONTROLLER_UNIT)
    core, core_exec = exec_path(CORE_UNIT, user=True)
    c.note(f"installed versions ({when})", install_record_pins=pins, source_heads=heads,
           gale_rx=rx, gale_rx_sha256=sha256(rx) if rx else None, gale_rx_execstart=rx_exec,
           core=core, core_sha256=sha256(core) if core else None,
           gale_key=INSTALLED_KEY, gale_key_sha256=sha256(INSTALLED_KEY))
    return rx


def install(c, share, conf):
    mode = conf["mode"]
    tree = os.path.expanduser("~/lateproof-148-tree")
    if os.path.exists(tree):
        raise CannotRun(f"{tree} is there already: this is not a fresh overlay")
    os.makedirs(tree)
    with tarfile.open(os.path.join(share, "tree.tar")) as t:
        t.extractall(tree, filter="data")
    if mode == "red":
        shutil.copyfile(os.path.join(share, "gale_key_old.py"), os.path.join(tree, "tools", "gale_key.py"))
    want = conf["gale_key_sha256"]
    c.check("the tree's gale_key.py is the one this mode ships", sha256(os.path.join(tree, "tools", "gale_key.py")) == want,
            mode=mode, commit=conf["commit"], want=want)
    rx = versions(c, "as the image has them")
    if conf["controller"] == "branch":
        if rx != os.path.join(TREE, "tools", "gale_rx.py"):
            raise CannotRun(f"{CONTROLLER_UNIT} does not run {TREE}/tools/gale_rx.py (it runs {rx}): not the layout "
                            "scripts/install.sh makes")
        for d in ("tools", "plans", "scripts"):  # build_tree's copy, without its rm -rf (the link's and modem's files stay)
            run(["cp", "-r", os.path.join(tree, d), TREE + "/"])
        c.check("the controller installed is this tree's", sha256(rx) == sha256(os.path.join(tree, "tools", "gale_rx.py")),
                gale_rx_sha256=sha256(rx))
    r = run(["bash", os.path.join(tree, "scripts", "install_gale_key.sh"), "--ptt-line", "rts", "--audio-card",
             "LateProofNone", "--audio-group", "audio", "--scu17-serial", "LATEPROOF148"], timeout=300, check=False)
    c.note("install_gale_key.sh", exit=r.returncode, tail=r.stdout[-1500:])
    if r.returncode != 0:
        raise CannotRun(f"install_gale_key.sh exit {r.returncode}")
    c.check("the installed gale_key.py is the one this mode ships", sha256(INSTALLED_KEY) == want, want=want)
    versions(c, "after the install")


def body(c, share, conf):
    sudo("true")
    isolation(c, conf["hosts"])
    if unit_show(CONTROLLER_UNIT, "LoadState").get("LoadState") != "loaded":
        raise CannotRun(f"{CONTROLLER_UNIT} is not installed in this image")
    if unit_show(GALE_KEY_UNIT, "ActiveState").get("ActiveState") == "active":
        raise CannotRun(f"{GALE_KEY_UNIT} runs already: the image is not the fresh one this test needs")
    install(c, share, conf)

    # -- 3. the controller stopped, then gale-key started --
    sudo("systemctl", "stop", CONTROLLER_UNIT)
    wait(f"{CONTROLLER_UNIT} stopped",
         lambda: unit_show(CONTROLLER_UNIT, "ActiveState")["ActiveState"] in ("inactive", "failed"), 60)
    sudo("systemctl", "start", GALE_KEY_UNIT)
    wait("gale-key answers status", lambda: ask_unix(KEY_SOCK, {"cmd": "status"}).get("ok") is True, 60)
    ident = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
    c.note("gale-key started, the controller stopped", **ident)
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    unit = st.get("controller_unit")
    why = [w for w in (st.get("why_not") or []) if isinstance(w, str) and unit and unit in w]
    c.check("gale-key's controller unit is gale-rx.service", unit == CONTROLLER_UNIT, controller_unit=unit)
    c.check("controller stopped: gale-key's status says its control group is not found",
            st.get("controller_cgroup") == "unresolved", controller_cgroup=st.get("controller_cgroup"))
    c.check("controller stopped: why_not gives the reason", len(why) == 1, why_not=st.get("why_not"))
    c.check("the PTT port is not held and nothing is keyed", st.get("ptt_port") == "not held" and st.get("keyed") is False,
            ptt_port=st.get("ptt_port"), keyed=st.get("keyed"))
    last_key_ns = st.get("last_key_ns")
    rep = last_json(run([sys.executable, "-I", "-c", order_code()], check=False).stdout)
    c.check("controller stopped: an order is refused with the status's reason",
            refused(rep) and bool(why) and why[0] in str(rep.get("reason")), reply=rep)

    # -- 4. the controller started with systemctl: its next order is accepted, gale-key not restarted --
    sudo("systemctl", "start", CONTROLLER_UNIT)

    def controller_ready():
        s = ask_unix(RX_SOCK, {"cmd": "status"})
        sis_ = s.get("sis") or {}
        return s.get("ok") is True and sis_.get("why") == "" and bool(sis_.get("sockets"))
    try:
        wait("the controller up, with the core's control group known (status.sis)", controller_ready, CONTROLLER_UP_S)
    except CannotRun:
        try:
            s = ask_unix(RX_SOCK, {"cmd": "status"})
            c.note("the controller's status", ok=s.get("ok"), sis=s.get("sis"), no_radio=s.get("no_radio"))
        except (OSError, ValueError) as e:
            c.note("the controller's status", error=type(e).__name__)
        raise
    seen = len(keylog())
    try:
        rep = ask_core({"cmd": "step_prepare", "step": STEP})
    except (OSError, ValueError) as e:
        raise CannotRun(f"the core's line API did not answer step_prepare ({type(e).__name__}: {e})") from None
    accepted = (rep.get("ok") is True and bool(rep.get("prepare_id"))
                and bool((rep.get("confirm") or {}).get("phrase")))
    after = keylog()[seen:]
    gk_refused = [r for r in after if r.get("event") == "order-refused"]
    if not accepted and not gk_refused:
        # Neither accepted nor refused by gale-key: the core or the controller stopped it. The route this test
        # needs is missing; that is reported, never passed and never worked around.
        c.note("the core's step_prepare reply", reply=rep)
        raise CannotRun("the controller's order did not reach gale-key: the core's step route to gale-rx is missing "
                        "or refused (reply recorded above)")
    c.check("controller started: its next order is accepted", accepted,
            reply={k: rep.get(k) for k in ("ok", "reason", "error", "step", "confirm", "exit")})
    c.check("controller started: gale-key refused no order from it", not gk_refused,
            refused=[r.get("reason") for r in gk_refused])
    c.note("gale-key's log after the controller started", events=[r.get("event") for r in after])
    if conf["mode"] == "red" and not accepted:
        time.sleep(RED_AGAIN_S)
        try:
            again = ask_core({"cmd": "step_prepare", "step": STEP})
            c.note(f"red: the controller's order again, {RED_AGAIN_S:g} s later", ok=again.get("ok"),
                   reason=again.get("reason"))
        except (OSError, ValueError) as e:
            c.note(f"red: the controller's order again, {RED_AGAIN_S:g} s later", error=type(e).__name__)
    now = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
    c.check("gale-key was not restarted (MainPID, InvocationID, NRestarts)", now == ident, before=ident, after=now)
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("gale-key's status: the control group is found", st.get("controller_cgroup") == "resolved",
            controller_cgroup=st.get("controller_cgroup"), why_not=st.get("why_not"))

    # -- 5. a program that is not the controller is still refused --
    user = os.environ.get("USER") or os.getlogin()
    senders = {
        "a plain process": [sys.executable, "-I", "-c", order_code()],
        "a transient system unit": ["sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                                    "-p", f"User={user}", "--unit=lateproof-not-controller",
                                    sys.executable, "-I", "-c", order_code()],
        "a transient user unit named gale-rx.service": ["systemd-run", "--user", "--quiet", "--wait", "--pipe",
                                                        "--collect", f"--unit={CONTROLLER_UNIT}",
                                                        sys.executable, "-I", "-c", order_code()],
    }
    for who, cmd in senders.items():
        r = run(cmd, timeout=60, check=False)
        rep = last_json(r.stdout)
        c.check(f"an order from {who} is refused", refused(rep) and bool(unit) and unit in str(rep.get("reason"))
                and not (why and why[0] in str(rep.get("reason"))), reply=rep, exit=r.returncode,
                out=None if rep is not None else r.stdout[-400:])

    # -- 6. nothing keyed --
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("nothing keyed", st.get("keyed") is False and st.get("last_key_ns") == last_key_ns
            and st.get("ptt_port") == "not held", keyed=st.get("keyed"), last_key_ns=st.get("last_key_ns"),
            ptt_port=st.get("ptt_port"))
    events = sorted({r.get("event") for r in keylog() if isinstance(r.get("event"), str)})
    c.check("gale-key's log has no key, held port, grant, step or marker event",
            not [e for e in events if e in KEY_EVENTS], events=events)
    return EXIT_FAIL if c.failed else EXIT_PASS


def main():
    share = sys.argv[sys.argv.index("--share") + 1] if "--share" in sys.argv else "/mnt/share"
    c = Checks(os.path.join(share, "result.jsonl"))
    try:
        conf = json.load(open(os.path.join(share, "run.json"), encoding="utf-8"))
        return body(c, share, conf)
    except CannotRun as e:
        c.note("cannot run", reason=str(e))
        return EXIT_CANNOT
    except Exception as e:  # noqa: BLE001 - a driver error is never a pass
        c.note("cannot run", reason=f"{type(e).__name__}: {e}")
        return EXIT_CANNOT


if __name__ == "__main__":
    sys.exit(main())
